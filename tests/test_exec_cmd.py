"""Tests for generic container command passthrough (``indevcontainer.exec_cmd``)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from indevcontainer.clipboard import ClipboardBridgeInfo
from indevcontainer.exec_cmd import (
    build_docker_exec_argv,
    forwarded_terminal_env,
    run_docker_with_bridge,
    run_exec,
)
from indevcontainer.shell import ContainerExec, ContainerLookup, prepare_container_exec


def _make_ctx(
    *,
    container_id: str = "abc123",
    exec_user: str | None = "vscode",
    workdir: str | None = "/workspaces/proj",
    ssh_sock: str | None = "/tmp/vscode-ssh-auth.sock",
    vscode_ipc: str | None = None,
    browser_helper: str | None = None,
    remote_cli_dir: str | None = None,
) -> ContainerExec:
    return ContainerExec(
        container_id=container_id,
        exec_user=exec_user,
        workdir=workdir,
        ssh_sock=ssh_sock,
        workspace_folder="/workspaces/proj",
        devcontainer_cfg={},
        main_repo=Path("/tmp/proj"),
        rel_path=None,
        vscode_ipc=vscode_ipc,
        browser_helper=browser_helper,
        remote_cli_dir=remote_cli_dir,
    )


class TestBuildDockerExecArgv:
    def test_uses_it_when_interactive_and_i_when_piped(self):
        ctx = _make_ctx(exec_user=None, workdir=None, ssh_sock=None)

        tty_argv = build_docker_exec_argv(ctx, ["claude", "--resume"], interactive_tty=True)
        assert tty_argv == ["docker", "exec", "-it", "abc123", "claude", "--resume"]

        pipe_argv = build_docker_exec_argv(ctx, ["rg", "TODO"], interactive_tty=False)
        assert pipe_argv == ["docker", "exec", "-i", "abc123", "rg", "TODO"]

    def test_wraps_with_browser_shim_when_browser_helper_present(self):
        ctx = _make_ctx(
            exec_user=None,
            workdir=None,
            ssh_sock=None,
            vscode_ipc="/tmp/vscode-ipc.sock",
            browser_helper="/srv/browser-linux.sh",
            remote_cli_dir="/srv/remote-cli",
        )
        argv = build_docker_exec_argv(
            ctx, ["claude", "--login"], interactive_tty=True
        )
        assert "VSCODE_IPC_HOOK_CLI=/tmp/vscode-ipc.sock" in argv
        assert "BROWSER=/srv/browser-linux.sh" in argv
        assert argv[-3] == "sh"
        assert argv[-2] == "-c"
        assert argv[-1].endswith("exec claude --login")
        assert "/srv/remote-cli" not in argv[-1]

    def test_forwards_terminal_capability_env_vars_on_tty_only(self):
        ctx = _make_ctx(exec_user=None, workdir=None, ssh_sock=None)
        host_env = {
            "TERM": "xterm-ghostty",
            "COLORTERM": "truecolor",
            "TERM_PROGRAM": "ghostty",
            "TERM_PROGRAM_VERSION": "1.1.0",
            "KITTY_WINDOW_ID": "42",
            "WT_SESSION": "wt-1",
            "NO_COLOR": "1",
            "UNRELATED_SECRET": "nope",
        }

        tty_argv = build_docker_exec_argv(
            ctx, ["copilot"], interactive_tty=True, environ=host_env
        )
        for pair in (
            "TERM=xterm-ghostty",
            "COLORTERM=truecolor",
            "TERM_PROGRAM=ghostty",
            "TERM_PROGRAM_VERSION=1.1.0",
            "KITTY_WINDOW_ID=42",
            "WT_SESSION=wt-1",
            "NO_COLOR=1",
        ):
            assert pair in tty_argv
        assert not any("UNRELATED_SECRET" in a for a in tty_argv)

        pipe_argv = build_docker_exec_argv(
            ctx, ["rg", "foo"], interactive_tty=False, environ=host_env
        )
        assert "NO_COLOR=1" in pipe_argv
        assert not any(a.startswith("COLORTERM=") for a in pipe_argv)
        assert not any(a.startswith("TERM_PROGRAM=") for a in pipe_argv)

    def test_clipboard_info_keeps_secrets_out_of_argv_and_uses_private_dir(self):
        ctx = _make_ctx(exec_user=None, workdir=None, ssh_sock=None)
        clip = ClipboardBridgeInfo(
            display="host.docker.internal:42",
            xauth_octal="\\377\\377\\001\\002",
        )
        argv = build_docker_exec_argv(
            ctx, ["copilot"], interactive_tty=True, clipboard_info=clip, environ={}
        )
        assert "DISPLAY=host.docker.internal:42" in argv
        assert "SSH_ASKPASS_REQUIRE=never" in argv
        # Secret must be passed as name-only `-e VAR`, NEVER as a value in argv.
        assert "IDC_XAUTH_OCTAL" in argv
        assert not any("\\377\\377\\001\\002" in a for a in argv)
        assert argv[-3] == "sh"
        assert argv[-2] == "-c"
        assert "mktemp -d" in argv[-1]
        assert "XAUTHORITY" in argv[-1]
        assert "unset IDC_XAUTH_OCTAL" in argv[-1]
        assert argv[-1].endswith("exec copilot")


class TestForwardedTerminalEnv:
    def test_skips_empty_values(self):
        assert (
            forwarded_terminal_env(
                interactive_tty=True,
                environ={"TERM": "", "COLORTERM": "truecolor"},
            )
            == [("COLORTERM", "truecolor")]
        )


class TestRunDockerWithBridge:
    def test_runs_subprocess_with_secret_env_and_closes_bridge(self):
        closed = []

        class _FakeBridge:
            info = ClipboardBridgeInfo(
                display="host.docker.internal:42",
                xauth_octal="\\377\\377",
            )

            def close(self):
                closed.append(True)

        class _FakeProc:
            def wait(self):
                return 0

            def poll(self):
                return 0

        with patch("indevcontainer.exec_cmd.subprocess.Popen", return_value=_FakeProc()) as m_popen:
            rc = run_docker_with_bridge(["docker", "exec", "-it", "cid", "copilot"], _FakeBridge())

        assert rc == 0
        m_popen.assert_called_once()
        assert m_popen.call_args.args == (["docker", "exec", "-it", "cid", "copilot"],)
        child_env = m_popen.call_args.kwargs["env"]
        assert child_env["IDC_XAUTH_OCTAL"] == "\\377\\377"
        assert closed == [True]

    def test_forwards_sigterm_to_docker_child(self):
        import os
        import signal

        sent_signals: list[int] = []
        closed: list[bool] = []

        class _FakeBridge:
            info = ClipboardBridgeInfo(
                display="host.docker.internal:42",
                xauth_octal="\\377\\377",
            )

            def close(self):
                closed.append(True)

        class _FakeProc:
            def poll(self):
                return None

            def send_signal(self, sig):
                sent_signals.append(sig)

            def wait(self):
                os.kill(os.getpid(), signal.SIGTERM)
                return 143

        with patch("indevcontainer.exec_cmd.subprocess.Popen", return_value=_FakeProc()):
            rc = run_docker_with_bridge(["docker", "exec", "-it", "cid", "copilot"], _FakeBridge())

        assert rc == 143
        assert sent_signals == [signal.SIGTERM]
        assert closed == [True]


class TestRunExec:
    def test_empty_command_returns_2(self, capsys):
        assert run_exec(".", []) == 2
        assert "no command specified" in capsys.readouterr().err

    def test_returns_1_when_prepare_fails(self):
        with patch(
            "indevcontainer.exec_cmd.prepare_container_exec", return_value=None
        ) as m_prep:
            assert run_exec(".", ["claude"]) == 1
        m_prep.assert_called_once_with(".", require_tty=False)

    def test_execs_with_tty_when_interactive(self, monkeypatch):
        ctx = _make_ctx()
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("sys.stdout.isatty", lambda: True)
        with (
            patch("indevcontainer.exec_cmd.prepare_container_exec", return_value=ctx),
            patch("indevcontainer.exec_cmd.os.execvp") as execvp,
        ):
            rc = run_exec(".", ["claude", "--resume"])
        assert rc == 0
        prog, argv = execvp.call_args[0]
        assert prog == "docker"
        assert argv[:3] == ["docker", "exec", "-it"]
        assert argv[-2:] == ["claude", "--resume"]

    def test_execs_without_t_flag_when_piped(self, monkeypatch):
        ctx = _make_ctx(exec_user=None, workdir=None, ssh_sock=None)
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)
        with (
            patch("indevcontainer.exec_cmd.prepare_container_exec", return_value=ctx),
            patch("indevcontainer.exec_cmd.os.execvp") as execvp,
        ):
            rc = run_exec(".", ["rg", "TODO"])
        assert rc == 0
        _, argv = execvp.call_args[0]
        assert argv == ["docker", "exec", "-i", "abc123", "rg", "TODO"]

    def test_returns_127_on_execvp_oserror(self, monkeypatch, capsys):
        ctx = _make_ctx()
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("sys.stdout.isatty", lambda: True)
        with (
            patch("indevcontainer.exec_cmd.prepare_container_exec", return_value=ctx),
            patch(
                "indevcontainer.exec_cmd.os.execvp",
                side_effect=OSError("docker missing"),
            ),
        ):
            rc = run_exec(".", ["claude"])
        assert rc == 127
        assert "failed to exec docker" in capsys.readouterr().err


class TestPrepareContainerExecNonTty:
    def test_allows_running_container_when_require_tty_false(self, tmp_path, monkeypatch):
        dc_dir = tmp_path / ".devcontainer"
        dc_dir.mkdir()
        (dc_dir / "devcontainer.json").write_text('{"image": "ubuntu"}\n')
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)

        running = ContainerLookup(state="running", id="deadbeef1234")
        with (
            patch("indevcontainer.shell.find_container", return_value=running),
            patch("indevcontainer.shell._inspect_container_metadata", return_value=[]),
            patch("indevcontainer.shell.find_ssh_socket", return_value=None),
            patch(
                "indevcontainer.shell.find_vscode_bridges",
                return_value=type("B", (), {"ipc_sock": None, "browser_helper": None, "remote_cli_dir": None})(),
            ),
            patch("indevcontainer.shell.probe_workdir", return_value="/workspaces/proj"),
        ):
            ctx = prepare_container_exec(str(tmp_path), require_tty=False)

        assert ctx is not None
        assert ctx.container_id == "deadbeef1234"

    def test_still_blocks_stopped_container_in_non_tty_even_when_require_tty_false(
        self, tmp_path, monkeypatch, capsys
    ):
        dc_dir = tmp_path / ".devcontainer"
        dc_dir.mkdir()
        (dc_dir / "devcontainer.json").write_text('{"image": "ubuntu"}\n')
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)

        stopped = ContainerLookup(state="stopped", id="deadbeef1234")
        with patch("indevcontainer.shell.find_container", return_value=stopped):
            ctx = prepare_container_exec(str(tmp_path), require_tty=False)

        assert ctx is None
        assert "stopped" in capsys.readouterr().err
