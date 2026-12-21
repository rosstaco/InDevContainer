"""Generic container command passthrough (``idc <command> [args...]``).

Executes any non-reserved command directly inside the current directory's
running devcontainer via ``docker exec``, sharing container discovery,
auto-build/start, user/workdir resolution, SSH agent forwarding, and
host-browser passthrough with ``idc shell`` and ``idc copilot``.
"""

from __future__ import annotations

import os
import sys

from indevcontainer.shell import (
    ContainerExec,
    _path_wrapper_argv,
    prepare_container_exec,
)


def build_docker_exec_argv(
    ctx: ContainerExec,
    command: list[str],
    *,
    interactive_tty: bool,
    include_remote_cli: bool = False,
) -> list[str]:
    """Assemble the ``docker exec`` argv for running *command* in *ctx*."""
    argv: list[str] = ["docker", "exec", "-it" if interactive_tty else "-i"]
    if ctx.exec_user:
        argv.extend(["-u", ctx.exec_user])
    if ctx.workdir:
        argv.extend(["-w", ctx.workdir])
    if ctx.ssh_sock:
        argv.extend(["-e", f"SSH_AUTH_SOCK={ctx.ssh_sock}"])
    if ctx.vscode_ipc:
        argv.extend(["-e", f"VSCODE_IPC_HOOK_CLI={ctx.vscode_ipc}"])
    if ctx.browser_helper:
        argv.extend(["-e", f"BROWSER={ctx.browser_helper}"])
    argv.append(ctx.container_id)

    wrapper = _path_wrapper_argv(
        command,
        browser_helper=ctx.browser_helper,
        remote_cli_dir=ctx.remote_cli_dir if include_remote_cli else None,
    )
    argv.extend(wrapper if wrapper is not None else command)
    return argv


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
    argv = build_docker_exec_argv(ctx, command, interactive_tty=interactive_tty)

    try:
        os.execvp("docker", argv)
    except OSError as exc:
        print(f"idc: failed to exec docker: {exc}", file=sys.stderr)
        return 127

    return 0  # only reached when os.execvp is mocked in tests
