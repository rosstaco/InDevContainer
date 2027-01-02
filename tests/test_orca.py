"""Tests for ``idc orca``."""

from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from indevcontainer import orca
from indevcontainer.shell import ContainerExec


def _make_ctx(tmp_path: Path) -> ContainerExec:
    return ContainerExec(
        container_id="abc123def4567890",
        exec_user="vscode",
        workdir="/workspaces/demo",
        ssh_sock="/tmp/vscode-ssh-auth-1.sock",
        workspace_folder="/workspaces/demo",
        devcontainer_cfg={},
        main_repo=tmp_path / "demo",
        rel_path=None,
    )


def _make_pairing_code(port: int, *, token: str = "tok123") -> str:
    payload = {
        "v": 2,
        "endpoint": f"ws://127.0.0.1:{port}",
        "deviceToken": token,
        "publicKeyB64": "pk==",
        "pairedDeviceId": "dev-1",
        "scope": "runtime",
    }
    encoded = base64.b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    return f"orca://pair?code={encoded}"


def _cp(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["docker"], returncode=rc, stdout=stdout, stderr=stderr)


class TestVersionAndUrls:
    def test_parse_version(self):
        assert orca.parse_version("1.4.327\n") == "1.4.327"
        assert orca.parse_version("orca 1.4.327-beta.1") == "1.4.327-beta.1"
        assert orca.parse_version("no version here") is None

    def test_normalize_orca_version(self):
        assert orca.normalize_orca_version("v1.4.327") == "1.4.327"
        assert orca.normalize_orca_version("1.4.327") == "1.4.327"

    def test_build_download_urls_pinned_and_latest(self):
        name, url, sums = orca.build_download_urls("arm64", "v1.4.327")
        assert name == "orca-server-linux-arm64.tar.gz"
        assert url == (
            "https://github.com/stablyai/orca/releases/download/"
            "v1.4.327/orca-server-linux-arm64.tar.gz"
        )
        assert sums.endswith("/download/v1.4.327/orca-server-sha256sums.txt")

        name2, url2, sums2 = orca.build_download_urls("x64", None)
        assert name2 == "orca-server-linux-x64.tar.gz"
        assert url2.endswith("/latest/download/orca-server-linux-x64.tar.gz")
        assert sums2.endswith("/latest/download/orca-server-sha256sums.txt")


class TestPairingCodeRewrite:
    def test_rewrites_endpoint_port_preserving_payload(self):
        code = _make_pairing_code(45123, token="secret-tok")
        rewritten = orca.rewrite_pairing_code_port(code, 55999)
        assert rewritten.startswith("orca://pair?code=")
        b64 = rewritten.split("code=", 1)[1]
        assert "%3D" not in b64
        payload = json.loads(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)).decode("utf-8"))
        assert payload["endpoint"] == "ws://127.0.0.1:55999"
        assert payload["deviceToken"] == "secret-tok"
        assert payload["pairedDeviceId"] == "dev-1"

    def test_non_orca_code_returned_unchanged(self):
        assert orca.rewrite_pairing_code_port("https://example.com", 1234) == "https://example.com"


class TestContainerInstall:
    def test_detect_container_arch_mappings(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        with patch("indevcontainer.orca._run_in_container", return_value=_cp(0, "aarch64\n")):
            assert orca.detect_container_arch(ctx) == "arm64"
        with patch("indevcontainer.orca._run_in_container", return_value=_cp(0, "x86_64\n")):
            assert orca.detect_container_arch(ctx) == "x64"
        with patch("indevcontainer.orca._run_in_container", return_value=_cp(0, "riscv64\n")):
            assert orca.detect_container_arch(ctx) is None

    def test_skips_download_when_already_installed(self, tmp_path, capsys):
        ctx = _make_ctx(tmp_path)
        with (
            patch("indevcontainer.orca.get_container_orca_version", return_value="1.4.320"),
            patch("indevcontainer.orca._download_and_install") as m_dl,
        ):
            ver = orca.ensure_orca_server_installed(ctx, host_version="1.4.327")
        assert ver == "1.4.320"
        m_dl.assert_not_called()
        assert "--upgrade" in capsys.readouterr().err

    def test_falls_back_to_latest_when_host_version_missing(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        with (
            patch("indevcontainer.orca.get_container_orca_version", return_value=None),
            patch("indevcontainer.orca.detect_container_arch", return_value="arm64"),
            patch(
                "indevcontainer.orca._download_and_install",
                side_effect=[(None, "404 Not Found"), ("1.4.327", "")],
            ) as m_dl,
        ):
            ver = orca.ensure_orca_server_installed(ctx, host_version="1.4.999")
        assert ver == "1.4.327"
        assert m_dl.call_count == 2
        assert m_dl.call_args_list[0].args == (ctx, "arm64", "1.4.999")
        assert m_dl.call_args_list[1].args == (ctx, "arm64", None)

    def test_does_not_fallback_when_user_pinned_version_fails(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        with (
            patch("indevcontainer.orca.get_container_orca_version", return_value=None),
            patch("indevcontainer.orca.detect_container_arch", return_value="x64"),
            patch(
                "indevcontainer.orca._download_and_install",
                return_value=(None, "404 Not Found"),
            ) as m_dl,
        ):
            ver = orca.ensure_orca_server_installed(ctx, requested_version="9.9.9")
        assert ver is None
        m_dl.assert_called_once_with(ctx, "x64", "9.9.9")


class TestServerLifecycle:
    def test_probe_running_server_parses_pair_json(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        code = _make_pairing_code(41234)
        payload = json.dumps(
            {
                "ok": True,
                "result": {
                    "pairingUrl": code,
                    "endpoint": "ws://127.0.0.1:41234",
                },
            }
        )
        with patch("indevcontainer.orca._run_in_container", return_value=_cp(0, payload)):
            res = orca.probe_running_server(ctx)
        assert res == (code, 41234)

    def test_probe_running_server_returns_none_when_stopped(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        with patch("indevcontainer.orca._run_in_container", return_value=_cp(1, "", "not running")):
            assert orca.probe_running_server(ctx) is None

    def test_start_orca_server_parses_recipe_json(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        code = _make_pairing_code(41234)
        out = json.dumps(
            {"schemaVersion": 1, "pairingCode": code, "projectRoot": "/workspaces/demo"}
        )
        with patch("indevcontainer.orca._run_in_container", return_value=_cp(0, out)) as m_run:
            session, rc, err = orca.start_orca_server(ctx, 41234, "/workspaces/demo")
        assert rc == 0
        assert err == ""
        assert session is not None
        assert session.pairing_code == code
        assert session.container_port == 41234
        assert session.reused is False
        assert m_run.call_args.kwargs["with_ssh"] is True

    def test_acquire_reuses_running_server_and_rewrites_port_if_host_port_differs(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        code = _make_pairing_code(45123)
        real_bind = orca.bind_local_port
        with (
            patch("indevcontainer.orca.probe_running_server", return_value=(code, 45123)),
            patch(
                "indevcontainer.orca.bind_local_port",
                side_effect=lambda p, preferred_port=None: real_bind(None),
            ),
        ):
            acquired = orca._acquire_session_and_socket(ctx, port=None, project_root="/workspaces/demo")
        assert acquired is not None
        session, sock = acquired
        try:
            host_port = sock.getsockname()[1]
            assert session.reused is True
            assert session.container_port == 45123
            if host_port != 45123:
                b64 = session.pairing_code.split("code=", 1)[1]
                decoded = json.loads(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)))
                assert decoded["endpoint"] == f"ws://127.0.0.1:{host_port}"
        finally:
            sock.close()

    def test_acquire_retries_stale_lock(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        code = _make_pairing_code(41000)
        ok_session = orca.OrcaServerSession(
            pairing_code=code,
            container_port=41000,
            project_root="/workspaces/demo",
            reused=False,
        )
        with (
            patch("indevcontainer.orca.probe_running_server", return_value=None),
            patch(
                "indevcontainer.orca.start_orca_server",
                side_effect=[(None, 1, "stale lock held"), (ok_session, 0, "")],
            ) as m_start,
        ):
            acquired = orca._acquire_session_and_socket(ctx, port=None, project_root="/workspaces/demo")
        assert acquired is not None
        session, sock = acquired
        sock.close()
        assert session == ok_session
        assert m_start.call_count == 2
        assert m_start.call_args_list[1].kwargs["reclaim_stale_lock"] is True

    def test_ensure_repo_registered_skips_when_present(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        list_out = json.dumps({"ok": True, "result": {"repos": [{"path": "/workspaces/demo"}]}})
        with patch("indevcontainer.orca._run_in_container", return_value=_cp(0, list_out)) as m_run:
            orca.ensure_repo_registered(ctx, "/workspaces/demo")
        m_run.assert_called_once()

    def test_ensure_repo_registered_falls_back_to_folder(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        list_out = json.dumps({"ok": True, "result": {"repos": []}})
        with patch(
            "indevcontainer.orca._run_in_container",
            side_effect=[_cp(0, list_out), _cp(1, "", "not a git repo"), _cp(0, "{}")],
        ) as m_run:
            orca.ensure_repo_registered(ctx, "/workspaces/demo")
        assert m_run.call_count == 3
        assert "--kind folder" in m_run.call_args_list[2].args[1]

    def test_stop_orca_server(self, tmp_path, capsys):
        ctx = _make_ctx(tmp_path)
        with patch("indevcontainer.orca._run_in_container", return_value=_cp(0, "stopped:1234\n")):
            assert orca.stop_orca_server(ctx) == 0
        assert "stopped:1234" in capsys.readouterr().err


class TestTcpTunnel:
    def test_tunnel_forwards_bytes_bidirectionally(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        sock, host_port = orca.bind_local_port(None)

        # Replace docker exec bridge with a real Python echo subprocess so we exercise
        # the full socket accept + bidirectional pipe pump + clean shutdown.
        echo_argv = [
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stdout.buffer.flush()",
        ]
        real_popen = subprocess.Popen

        def fake_popen(_argv, **kwargs):
            return real_popen(echo_argv, **kwargs)

        with (
            patch("indevcontainer.orca.subprocess.Popen", side_effect=fake_popen),
            orca.OrcaTcpTunnel(sock, ctx, 45123) as tunnel,
        ):
            assert tunnel.host_port == host_port
            with socket.create_connection(("127.0.0.1", host_port), timeout=5) as client:
                client.sendall(b"hello orca tunnel")
                client.shutdown(socket.SHUT_WR)
                chunks: list[bytes] = []
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                assert b"".join(chunks) == b"hello orca tunnel"


class TestHostPairing:
    def test_pair_host_orca_success(self, capsys):
        with patch("indevcontainer.orca.subprocess.run", return_value=_cp(0, "{}")) as m_run:
            ok = orca.pair_host_orca("/usr/local/bin/orca", "demo", "orca://pair?code=abc")
        assert ok is True
        assert m_run.call_args.args[0][:5] == [
            "/usr/local/bin/orca",
            "environment",
            "add",
            "--name",
            "demo",
        ]
        assert "paired with host Orca as 'demo'" in capsys.readouterr().err

    def test_pair_host_orca_failure_prints_pairing_link(self, capsys):
        with patch("indevcontainer.orca.subprocess.run", return_value=_cp(1, "", "app not running")):
            ok = orca.pair_host_orca("/usr/local/bin/orca", "demo", "orca://pair?code=abc")
        assert ok is False
        err = capsys.readouterr().err
        assert "orca://pair?code=abc" in err


class TestRunOrca:
    def test_returns_one_when_container_prep_fails(self):
        with patch("indevcontainer.orca.prepare_container_exec", return_value=None):
            assert orca.run_orca(".") == 1

    def test_stop_mode_stops_tunnel_and_container_server(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        with (
            patch("indevcontainer.orca.prepare_container_exec", return_value=ctx),
            patch("indevcontainer.orca.stop_tunnel_daemon", return_value=True) as m_tun,
            patch("indevcontainer.orca.stop_orca_server", return_value=0) as m_stop,
        ):
            assert orca.run_orca(".", stop=True) == 0
        m_tun.assert_called_once_with(ctx.container_id)
        m_stop.assert_called_once_with(ctx)

    def test_recipe_json_outputs_single_json_object_on_stdout(self, tmp_path, capsys):
        ctx = _make_ctx(tmp_path)
        code = _make_pairing_code(42111)
        session = orca.OrcaServerSession(
            pairing_code=code,
            container_port=42111,
            project_root="/workspaces/demo",
            reused=False,
        )
        with (
            patch("indevcontainer.orca.prepare_container_exec", return_value=ctx),
            patch("indevcontainer.orca.find_host_orca_cli", return_value="/usr/local/bin/orca"),
            patch("indevcontainer.orca.get_host_orca_version", return_value="1.4.327"),
            patch("indevcontainer.orca.ensure_orca_server_installed", return_value="1.4.327"),
            patch("indevcontainer.orca._acquire_detached_session", return_value=(session, 42111, 9999)),
            patch("indevcontainer.orca.ensure_repo_registered"),
            patch("indevcontainer.orca.pair_host_orca") as m_pair,
        ):
            rc = orca.run_orca(".", recipe_json=True)
        assert rc == 0
        m_pair.assert_not_called()
        captured = capsys.readouterr()
        parsed = json.loads(captured.out.strip())
        assert parsed == {
            "schemaVersion": 1,
            "pairingCode": code,
            "projectRoot": "/workspaces/demo",
        }

    def test_detached_default_pairs_and_exits(self, tmp_path, capsys):
        ctx = _make_ctx(tmp_path)
        code = _make_pairing_code(42111)
        session = orca.OrcaServerSession(
            pairing_code=code,
            container_port=42111,
            project_root="/workspaces/demo",
            reused=False,
        )
        with (
            patch("indevcontainer.orca.prepare_container_exec", return_value=ctx),
            patch("indevcontainer.orca.find_host_orca_cli", return_value="/usr/local/bin/orca"),
            patch("indevcontainer.orca.get_host_orca_version", return_value="1.4.327"),
            patch("indevcontainer.orca.ensure_orca_server_installed", return_value="1.4.327"),
            patch("indevcontainer.orca._acquire_detached_session", return_value=(session, 42111, 9999)),
            patch("indevcontainer.orca.ensure_repo_registered"),
            patch("indevcontainer.orca.pair_host_orca", return_value=True) as m_pair,
            patch("indevcontainer.orca._maybe_provision_fleet") as m_fleet,
        ):
            rc = orca.run_orca(".")
        assert rc == 0
        m_pair.assert_called_once_with("/usr/local/bin/orca", "demo", code)
        m_fleet.assert_called_once_with(ctx, "demo")
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "pid 9999" in captured.err

    def test_status_mode_reports_up_and_down(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        state = {"pid": 123, "host_port": 42111, "container_port": 42111}
        with (
            patch("indevcontainer.orca.prepare_container_exec", return_value=ctx),
            patch("indevcontainer.orca.read_tunnel_state", return_value=state),
            patch("indevcontainer.orca.is_tunnel_alive", return_value=True),
            patch("indevcontainer.orca.probe_running_server", return_value=("orca://pair?code=x", 42111)),
        ):
            assert orca.run_orca(".", status=True) == 0

        with (
            patch("indevcontainer.orca.prepare_container_exec", return_value=ctx),
            patch("indevcontainer.orca.read_tunnel_state", return_value=None),
            patch("indevcontainer.orca.is_tunnel_alive", return_value=False),
            patch("indevcontainer.orca.probe_running_server", return_value=None),
        ):
            assert orca.run_orca(".", status=True) == 1

    def test_auto_start_stopped_only_when_starting(self, tmp_path):
        with patch("indevcontainer.orca.prepare_container_exec", return_value=None) as prep:
            orca.run_orca(str(tmp_path))
            assert prep.call_args.kwargs["auto_start_stopped"] is True

        with patch("indevcontainer.orca.prepare_container_exec", return_value=None) as prep:
            orca.run_orca(str(tmp_path), stop=True)
            assert prep.call_args.kwargs["auto_start_stopped"] is False

        with patch("indevcontainer.orca.prepare_container_exec", return_value=None) as prep:
            orca.run_orca(str(tmp_path), status=True)
            assert prep.call_args.kwargs["auto_start_stopped"] is False


class TestInstallScriptExtraction:
    def test_unwraps_versioned_top_level_tarball_dir(self, tmp_path):
        import hashlib
        import tarfile

        # Build a realistic tarball wrapping files in a versioned top-level dir.
        src_root = tmp_path / "orca-server-1.4.327-linux-arm64"
        bin_dir = src_root / "bin"
        bin_dir.mkdir(parents=True)
        fake_bin = bin_dir / "orca-ide"
        fake_bin.write_text("#!/bin/sh\necho 'orca-ide 1.4.327'\n", encoding="utf-8")
        fake_bin.chmod(0o755)

        tar_path = tmp_path / "orca-server-linux-arm64.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tf:
            tf.add(src_root, arcname=src_root.name)

        digest = hashlib.sha256(tar_path.read_bytes()).hexdigest()
        sums_path = tmp_path / "orca-server-sha256sums.txt"
        sums_path.write_text(f"{digest}  orca-server-linux-arm64.tar.gz\n", encoding="utf-8")

        fake_home = tmp_path / "home"
        fake_home.mkdir()
        script = orca._build_install_script(
            "orca-server-linux-arm64.tar.gz",
            f"file://{tar_path}",
            f"file://{sums_path}",
        )
        proc = subprocess.run(
            ["sh", "-c", script],
            env={**os.environ, "HOME": str(fake_home)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "1.4.327" in proc.stdout
        assert (fake_home / ".local" / "share" / "orca-server" / "bin" / "orca-ide").is_file()


class TestAutoStartStoppedContainer:
    def test_prepare_container_exec_auto_starts_stopped_without_tty(self, tmp_path, monkeypatch):
        from indevcontainer import shell as shell_mod

        (tmp_path / ".devcontainer").mkdir()
        (tmp_path / ".devcontainer" / "devcontainer.json").write_text("{}", encoding="utf-8")
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
        monkeypatch.setattr(sys.stdout, "isatty", lambda: False)

        lookup = shell_mod.ContainerLookup(state="stopped", id="stopped123456", ids=("stopped123456",))
        with (
            patch("indevcontainer.shell.find_container", return_value=lookup),
            patch("indevcontainer.shell._start_stopped_container", return_value=True) as start_mock,
            patch("indevcontainer.shell._inspect_container_metadata", return_value=[]),
            patch(
                "indevcontainer.shell._docker_exec_capture",
                return_value=subprocess.CompletedProcess(["docker"], 0, "", ""),
            ),
            patch("indevcontainer.shell.find_ssh_socket", return_value=None),
            patch("indevcontainer.shell.find_vscode_bridges", return_value=shell_mod.VSCodeBridges()),
        ):
            ctx = shell_mod.prepare_container_exec(
                str(tmp_path),
                require_tty=False,
                auto_start_stopped=True,
            )

        assert ctx is not None
        assert ctx.container_id == "stopped123456"
        start_mock.assert_called_once_with("stopped123456")


class TestLauncherPreferenceAndStartup:
    def test_launcher_preference_defaults_to_cli_and_persists_per_repo(self, tmp_path):
        cfg_path = tmp_path / "orca.json"
        repo_a = tmp_path / "repo_a"
        repo_b = tmp_path / "repo_b"
        repo_a.mkdir()
        repo_b.mkdir()

        assert orca.get_launcher_preference(repo_a, config_path=cfg_path) == "cli"
        assert orca.get_launcher_preference(repo_b, config_path=cfg_path) == "cli"

        orca.set_launcher_preference(repo_a, "vscode", config_path=cfg_path)
        assert orca.get_launcher_preference(repo_a, config_path=cfg_path) == "vscode"
        assert orca.get_launcher_preference(repo_b, config_path=cfg_path) == "cli"

        orca.set_launcher_preference(repo_a, "cli", config_path=cfg_path)
        assert orca.get_launcher_preference(repo_a, config_path=cfg_path) == "cli"

    def test_run_orca_set_launcher_saves_without_starting(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
        repo = tmp_path / "3D_Printing"
        repo.mkdir()
        with patch("indevcontainer.orca.prepare_container_exec") as prep:
            rc = orca.run_orca(str(repo), set_launcher="vscode")
        assert rc == 0
        prep.assert_not_called()
        assert orca.get_launcher_preference(repo) == "vscode"

    def test_ensure_container_up_cli_runs_devcontainer_up(self, tmp_path):
        (tmp_path / ".devcontainer").mkdir()
        cfg = tmp_path / ".devcontainer" / "devcontainer.json"
        cfg.write_text("{}", encoding="utf-8")

        fake_cli = tmp_path / "devcontainer"
        with (
            patch("indevcontainer.orca.devcontainer_cli.find_cli", return_value=fake_cli),
            patch(
                "indevcontainer.orca.devcontainer_cli.up",
                return_value=("abc123def456", ""),
            ) as m_up,
        ):
            ok = orca._ensure_container_up(str(tmp_path), launcher="cli")
        assert ok is True
        m_up.assert_called_once_with(fake_cli, tmp_path.resolve(), cfg.resolve())

    def test_ensure_container_up_cli_falls_back_when_cli_missing(self, tmp_path, capsys):
        (tmp_path / ".devcontainer").mkdir()
        (tmp_path / ".devcontainer" / "devcontainer.json").write_text("{}", encoding="utf-8")

        with patch("indevcontainer.orca.devcontainer_cli.find_cli", return_value=None):
            ok = orca._ensure_container_up(str(tmp_path), launcher="cli")
        assert ok is True
        assert "devcontainer CLI not found" in capsys.readouterr().err

    def test_ensure_container_up_vscode_runs_idc_code_and_waits(self, tmp_path):
        from indevcontainer.shell import ContainerLookup

        (tmp_path / ".devcontainer").mkdir()
        (tmp_path / ".devcontainer" / "devcontainer.json").write_text("{}", encoding="utf-8")

        lookups = [
            ContainerLookup(state="stopped", id="cid123", ids=("cid123",)),
            ContainerLookup(state="running", id="cid123"),
        ]
        with (
            patch("indevcontainer.orca.run_code") as m_code,
            patch("indevcontainer.orca.find_container", side_effect=lookups),
            patch("indevcontainer.orca.time.sleep"),
        ):
            ok = orca._ensure_container_up(str(tmp_path), launcher="vscode", wait_timeout=10.0)
        assert ok is True
        m_code.assert_called_once_with(str(tmp_path.resolve()), insiders=False)

    def test_ensure_container_up_rebuild_stops_tunnel_and_passes_remove_existing(self, tmp_path):
        from indevcontainer.shell import ContainerLookup

        (tmp_path / ".devcontainer").mkdir()
        cfg = tmp_path / ".devcontainer" / "devcontainer.json"
        cfg.write_text("{}", encoding="utf-8")

        fake_cli = tmp_path / "devcontainer"
        with (
            patch(
                "indevcontainer.orca.find_container",
                return_value=ContainerLookup(state="running", id="oldcid123456"),
            ),
            patch("indevcontainer.orca.stop_tunnel_daemon", return_value=True) as m_stop_tun,
            patch("indevcontainer.orca.devcontainer_cli.find_cli", return_value=fake_cli),
            patch(
                "indevcontainer.orca.devcontainer_cli.up",
                return_value=("newcid654321", ""),
            ) as m_up,
        ):
            ok = orca._ensure_container_up(
                str(tmp_path),
                launcher="cli",
                rebuild=True,
                no_cache=True,
            )
        assert ok is True
        m_stop_tun.assert_called_once_with("oldcid123456")
        m_up.assert_called_once_with(
            fake_cli,
            tmp_path.resolve(),
            cfg.resolve(),
            remove_existing=True,
            build_no_cache=True,
        )

    def test_upgrade_restarts_running_server_and_skips_container_up_when_running(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        code = _make_pairing_code(42111)
        session = orca.OrcaServerSession(
            pairing_code=code,
            container_port=42111,
            project_root="/workspaces/demo",
            reused=False,
        )
        with (
            patch("indevcontainer.orca._is_repo_container_running", return_value=True),
            patch("indevcontainer.orca._ensure_container_up") as m_up,
            patch("indevcontainer.orca.prepare_container_exec", return_value=ctx),
            patch("indevcontainer.orca.find_host_orca_cli", return_value="/usr/local/bin/orca"),
            patch("indevcontainer.orca.get_host_orca_version", return_value="1.4.329"),
            patch("indevcontainer.orca.get_container_orca_version", return_value="1.4.327"),
            patch("indevcontainer.orca.ensure_orca_server_installed", return_value="1.4.329"),
            patch("indevcontainer.orca.stop_tunnel_daemon", return_value=True) as m_stop_tun,
            patch("indevcontainer.orca.stop_orca_server", return_value=0) as m_stop_srv,
            patch("indevcontainer.orca._acquire_detached_session", return_value=(session, 42111, 9999)) as m_acq,
            patch("indevcontainer.orca.ensure_repo_registered"),
            patch("indevcontainer.orca.pair_host_orca", return_value=True),
            patch("indevcontainer.orca._maybe_provision_fleet"),
        ):
            rc = orca.run_orca(str(tmp_path), upgrade=True)

        assert rc == 0
        m_up.assert_not_called()
        m_stop_tun.assert_called_once_with(ctx.container_id)
        m_stop_srv.assert_called_once_with(ctx)
        assert m_acq.call_args.kwargs["server_version"] == "1.4.329"


class TestTunnelDaemonLifecycle:
    def test_start_and_stop_real_detached_daemon(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        state = orca.start_tunnel_daemon(
            ctx,
            host_port=None,
            preferred_port=None,
            container_port=45123,
            project_root="/workspaces/demo",
            env_name="demo",
            state_dir=tmp_path,
        )
        assert state is not None
        try:
            assert state["ready"] is True
            assert state["container_port"] == 45123
            assert orca.is_tunnel_alive(state) is True
            # Verify state file persisted and readable
            persisted = orca.read_tunnel_state(ctx.container_id, state_dir=tmp_path)
            assert persisted == state
        finally:
            stopped = orca.stop_tunnel_daemon(ctx.container_id, state_dir=tmp_path)
        assert stopped is True
        assert orca.is_tunnel_alive(state) is False
        assert orca.read_tunnel_state(ctx.container_id, state_dir=tmp_path) is None
