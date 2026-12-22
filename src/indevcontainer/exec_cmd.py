"""Generic container command passthrough (``idc <command> [args...]``).

Executes any non-reserved command directly inside the current directory's
running devcontainer via ``docker exec``, sharing container discovery,
auto-build/start, user/workdir resolution, terminal capability forwarding,
SSH agent forwarding, host-browser passthrough, and host clipboard bridging
with ``idc shell`` and ``idc copilot``.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
from collections.abc import Mapping

from indevcontainer.clipboard import (
    ClipboardBridge,
    ClipboardBridgeInfo,
    start_clipboard_bridge,
)
from indevcontainer.shell import (
    ContainerExec,
    _path_wrapper_argv,
    prepare_container_exec,
)

# Host terminal capability env vars that `docker exec -it` does not forward
# automatically (Docker only forwards `TERM`). Copilot CLI and similar TUIs
# inspect these for truecolor, inline Kitty/Sixel images, Kitty keyboard
# protocol shortcuts (Shift+Enter / Ctrl+Enter), and OSC 777 notifications.
FORWARDED_TTY_ENV_VARS: tuple[str, ...] = (
    "TERM",
    "COLORTERM",
    "TERM_PROGRAM",
    "TERM_PROGRAM_VERSION",
    "KITTY_WINDOW_ID",
    "WT_SESSION",
)


def forwarded_terminal_env(
    *,
    interactive_tty: bool,
    environ: Mapping[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Return host terminal capability ``(key, value)`` pairs to pass via ``-e``."""
    env = os.environ if environ is None else environ
    keys = (*FORWARDED_TTY_ENV_VARS, "NO_COLOR") if interactive_tty else ("NO_COLOR",)
    result: list[tuple[str, str]] = []
    for key in keys:
        val = env.get(key)
        if val:
            result.append((key, val))
    return result


def build_docker_exec_argv(
    ctx: ContainerExec,
    command: list[str],
    *,
    interactive_tty: bool,
    include_remote_cli: bool = False,
    clipboard_info: ClipboardBridgeInfo | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Assemble the ``docker exec`` argv for running *command* in *ctx*."""
    argv: list[str] = ["docker", "exec", "-it" if interactive_tty else "-i"]
    if ctx.exec_user:
        argv.extend(["-u", ctx.exec_user])
    if ctx.workdir:
        argv.extend(["-w", ctx.workdir])
    for key, val in forwarded_terminal_env(
        interactive_tty=interactive_tty, environ=environ
    ):
        argv.extend(["-e", f"{key}={val}"])
    if ctx.ssh_sock:
        argv.extend(["-e", f"SSH_AUTH_SOCK={ctx.ssh_sock}"])
    if ctx.vscode_ipc:
        argv.extend(["-e", f"VSCODE_IPC_HOOK_CLI={ctx.vscode_ipc}"])
    if ctx.browser_helper:
        argv.extend(["-e", f"BROWSER={ctx.browser_helper}"])
    if clipboard_info is not None:
        for key, val in clipboard_info.public_env_vars():
            argv.extend(["-e", f"{key}={val}"])
        # Pass secrets via Docker's name-only `-e VAR` so values stay in the
        # private child environment and never appear in host argv.
        for key in clipboard_info.secret_env_vars():
            argv.extend(["-e", key])
    argv.append(ctx.container_id)

    wrapper = _path_wrapper_argv(
        command,
        browser_helper=ctx.browser_helper,
        remote_cli_dir=ctx.remote_cli_dir if include_remote_cli else None,
        xauth_setup=clipboard_info is not None,
    )
    argv.extend(wrapper if wrapper is not None else command)
    return argv


def run_docker_with_bridge(argv: list[str], bridge: ClipboardBridge) -> int:
    """Run ``docker exec`` while keeping *bridge* alive, then shut it down."""
    child_env = {**os.environ, **bridge.info.secret_env_vars()}
    forwarded_sigs = [
        sig for sig in (signal.SIGTERM, getattr(signal, "SIGHUP", None)) if sig is not None
    ]
    prev_handlers: dict[int, object] = {
        signal.SIGINT: signal.getsignal(signal.SIGINT),
        **{sig: signal.getsignal(sig) for sig in forwarded_sigs},
    }
    proc: subprocess.Popen[bytes] | None = None

    def _forward_termination(signum: int, _frame: object) -> None:
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.send_signal(signum)

    try:
        # Let the foreground `docker exec` child receive Ctrl-C directly
        # without terminating this parent process and its clipboard server.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        for sig in forwarded_sigs:
            signal.signal(sig, _forward_termination)
        proc = subprocess.Popen(argv, env=child_env)
        return proc.wait()
    except OSError as exc:
        print(f"idc: failed to exec docker: {exc}", file=sys.stderr)
        return 127
    finally:
        for sig, handler in prev_handlers.items():
            signal.signal(sig, handler)  # type: ignore[arg-type]
        bridge.close()


def run_exec(path: str, command: list[str]) -> int:
    """Exec *command* inside the devcontainer for *path*.

    Allocates a TTY (``docker exec -it``) when both stdin and stdout are
    TTYs, and falls back to ``docker exec -i`` for piped or scripted calls.
    """
    if not command:
        print("idc: no command specified to run in container", file=sys.stderr)
        return 2

    ctx = prepare_container_exec(path, require_tty=False)
    if ctx is None:
        return 1

    interactive_tty = sys.stdin.isatty() and sys.stdout.isatty()
    bridge = start_clipboard_bridge(interactive_tty=interactive_tty)
    argv = build_docker_exec_argv(
        ctx,
        command,
        interactive_tty=interactive_tty,
        clipboard_info=bridge.info if bridge is not None else None,
    )

    if bridge is not None:
        return run_docker_with_bridge(argv, bridge)

    try:
        os.execvp("docker", argv)
    except OSError as exc:
        print(f"idc: failed to exec docker: {exc}", file=sys.stderr)
        return 127

    return 0  # only reached when os.execvp is mocked in tests
