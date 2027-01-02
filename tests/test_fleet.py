"""Tests for ``idc fleet`` / ``pir`` cross-devcontainer agent messaging relay."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import pytest

from indevcontainer import cli, fleet
from indevcontainer.shell import ContainerExec


def _make_ctx(tmp_path: Path, container_id: str = "abcdef1234567890") -> ContainerExec:
    return ContainerExec(
        container_id=container_id,
        exec_user="vscode",
        workdir="/workspaces/demo",
        ssh_sock=None,
        workspace_folder="/workspaces/demo",
        devcontainer_cfg={},
        main_repo=tmp_path / "demo",
        rel_path=None,
    )


def _fake_orca_dispatch(args: list[str], *, allow_envs: list[str] | None = None):
    envs = allow_envs if allow_envs is not None else ["3D_Printing", "bhyve-watering-iq"]
    if args[:2] == ["environment", "list"]:
        return (
            0,
            {"ok": True, "result": {"environments": [{"id": f"id-{n}", "name": n} for n in envs]}},
            "",
        )
    if args[:2] == ["--environment", "3D_Printing"] and args[2:4] == ["agent", "list"]:
        return (
            0,
            {
                "ok": True,
                "result": {
                    "agents": [
                        {
                            "orcaSessionId": "sess-3d-1",
                            "kind": "chat",
                            "agent": "copilot",
                            "state": "done",
                            "title": "Bambu Filament",
                            "repo": "3D_Printing",
                            "workspace": "main",
                            "updatedAt": 1000,
                            "lastAssistantMessage": "PETG is food-safe-adjacent.",
                        }
                    ]
                },
            },
            "",
        )
    if args[:2] == ["--environment", "bhyve-watering-iq"] and args[2:4] == ["agent", "list"]:
        return (0, {"ok": True, "result": {"agents": []}}, "")
    if args[:4] == ["--environment", "3D_Printing", "agent", "send"]:
        return (
            0,
            {
                "ok": True,
                "result": {
                    "status": "accepted",
                    "receipt": {
                        "orcaSessionId": "sess-3d-1",
                        "requestId": "req-123",
                        "delivery": "handed_to_agent",
                    },
                },
            },
            "",
        )
    if args[:4] == ["--environment", "3D_Printing", "agent", "wait"]:
        return (
            0,
            {
                "ok": True,
                "result": {
                    "status": "done",
                    "outcome": "success",
                    "orcaSessionId": "sess-3d-1",
                },
            },
            "",
        )
    if args[:4] == ["--environment", "3D_Printing", "agent", "read"]:
        return (
            0,
            {
                "ok": True,
                "result": {
                    "orcaSessionId": "sess-3d-1",
                    "state": "done",
                    "entries": [
                        {"kind": "message", "role": "user", "text": "[from bhyve-watering-iq] hi"},
                        {"kind": "message", "role": "assistant", "text": "Use Bambu PLA Basic."},
                    ],
                },
            },
            "",
        )
    return (1, None, f"unhandled mock args: {args}")


class TestFleetHttpServer:
    def _start_server(
        self,
        *,
        allow_local: bool = False,
        config_path: Path | None = None,
        caller_env: str = "bhyve-watering-iq",
    ):
        boot_secret = "test-boot-secret"
        service = fleet.OrcaFleetService(
            "/fake/orca",
            allow_local=allow_local,
            config_path=config_path,
        )
        server = fleet.build_fleet_server(service, boot_secret, port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        token = fleet.make_container_token(boot_secret, caller_env)
        return server, port, token

    def test_requires_bearer_token_and_blocks_local_by_default(self):
        server, port, token = self._start_server(allow_local=False)
        try:
            # /health is unauthenticated
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as resp:
                assert json.loads(resp.read())["ok"] is True

            # Missing token -> 401
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/agents", timeout=3)
            assert exc.value.code == 401

            # Wrong token -> 401
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/agents",
                headers={"Authorization": "Bearer wrong"},
            )
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(req, timeout=3)
            assert exc.value.code == 401

            # Raw boot secret without per-container HMAC binding -> 401
            req_raw = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/agents",
                headers={"Authorization": "Bearer test-boot-secret"},
            )
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(req_raw, timeout=3)
            assert exc.value.code == 401

            # Valid token targeting `local` -> 403 Forbidden
            with patch(
                "indevcontainer.fleet._run_orca_json",
                side_effect=lambda _b, a, **_kw: _fake_orca_dispatch(a),
            ):
                req_local = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/send",
                    data=json.dumps({"env": "local", "message": "hi"}).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                with pytest.raises(urllib.error.HTTPError) as exc:
                    urllib.request.urlopen(req_local, timeout=3)
                assert exc.value.code == 403
        finally:
            server.shutdown()
            server.server_close()

    def test_sender_is_derived_from_token_and_acls_block_denied_peers(self, tmp_path):
        cfg_path = tmp_path / "orca.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "fleet_deny": ["ai_finance_advisor"],
                    "fleet_allow": {"bhyve-watering-iq": ["3D_Printing"]},
                }
            ),
            encoding="utf-8",
        )
        server, port, token = self._start_server(
            allow_local=False,
            config_path=cfg_path,
            caller_env="bhyve-watering-iq",
        )
        sent_commands: list[list[str]] = []

        def fake_run(_bin: str, args: list[str], **_kw):
            sent_commands.append(args)
            return _fake_orca_dispatch(
                args,
                allow_envs=["3D_Printing", "bhyve-watering-iq", "ai_finance_advisor", "mazda"],
            )

        try:
            with patch("indevcontainer.fleet._run_orca_json", side_effect=fake_run):
                # Denied / non-allowlisted peers are hidden from GET /v1/agents
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/agents",
                    headers={"Authorization": f"Bearer {token}"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    listed = json.loads(resp.read())
                assert set(listed["environments"]) == {"3D_Printing", "bhyve-watering-iq"}

                # Direct access to denied peer -> 403 Forbidden
                req_fin = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/read?env=ai_finance_advisor",
                    headers={"Authorization": f"Bearer {token}"},
                )
                with pytest.raises(urllib.error.HTTPError) as exc:
                    urllib.request.urlopen(req_fin, timeout=5)
                assert exc.value.code == 403

                # Spoofed `from` is ignored — sender comes from the authenticated token
                send_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/send",
                    data=json.dumps(
                        {
                            "env": "3D_Printing",
                            "message": "Hello",
                            "from": "spoofed-admin",
                            "wait": False,
                        }
                    ).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(send_req, timeout=5) as resp:
                    assert json.loads(resp.read())["ok"] is True

                send_calls = [c for c in sent_commands if "send" in c]
                assert len(send_calls) == 1
                assert "[from bhyve-watering-iq] Hello" in send_calls[0]
                assert "spoofed-admin" not in " ".join(send_calls[0])
        finally:
            server.shutdown()
            server.server_close()

    def test_list_send_wait_read_end_to_end(self):
        server, port, token = self._start_server(allow_local=False)
        sent_commands: list[list[str]] = []

        def fake_run(_bin: str, args: list[str], **_kw):
            sent_commands.append(args)
            return _fake_orca_dispatch(args)

        try:
            with patch("indevcontainer.fleet._run_orca_json", side_effect=fake_run):
                # GET /v1/agents
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/agents",
                    headers={"Authorization": f"Bearer {token}"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    body = json.loads(resp.read())
                assert body["ok"] is True
                assert body["environments"] == ["3D_Printing", "bhyve-watering-iq"]
                assert len(body["agents"]) == 1
                assert body["agents"][0]["sessionId"] == "orca_session_id:sess-3d-1"

                # POST /v1/send with wait=True returns assistant reply
                send_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/send",
                    data=json.dumps(
                        {
                            "env": "3D_Printing",
                            "message": "Which filament?",
                            "from": "bhyve-watering-iq",
                            "wait": True,
                        }
                    ).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(send_req, timeout=5) as resp:
                    send_body = json.loads(resp.read())
                assert send_body["ok"] is True
                assert send_body["waitStatus"] == "done"
                assert send_body["reply"] == "Use Bambu PLA Basic."

                # Confirm message was prefixed with sender tag
                send_calls = [c for c in sent_commands if "send" in c]
                assert len(send_calls) == 1
                assert "[from bhyve-watering-iq] Which filament?" in send_calls[0]
        finally:
            server.shutdown()
            server.server_close()

    @pytest.mark.skipif(
        shutil.which("bash") is None or shutil.which("curl") is None or shutil.which("jq") is None,
        reason="bash/curl/jq required to exercise pir CLI script",
    )
    def test_pir_cli_script_against_live_loopback_relay(self, tmp_path):
        server, port, token = self._start_server(allow_local=False)
        pir_bin = tmp_path / "pir"
        pir_bin.write_text(fleet.PIR_CLI_SCRIPT, encoding="utf-8")
        pir_bin.chmod(0o755)
        env_file = tmp_path / "env"
        env_file.write_text(
            f"PIR_URL='http://127.0.0.1:{port}'\nPIR_TOKEN='{token}'\nPIR_ENV='bhyve-watering-iq'\n",
            encoding="utf-8",
        )
        run_env = {**os.environ, "PIR_ENV_FILE": str(env_file)}

        try:
            with patch(
                "indevcontainer.fleet._run_orca_json",
                side_effect=lambda _b, a, **_kw: _fake_orca_dispatch(a),
            ):
                p_who = subprocess.run([str(pir_bin), "whoami"], env=run_env, capture_output=True, text=True, check=False)
                assert p_who.returncode == 0
                assert "env=bhyve-watering-iq" in p_who.stdout

                p_list = subprocess.run([str(pir_bin), "list"], env=run_env, capture_output=True, text=True, check=False)
                assert p_list.returncode == 0
                assert "3D_Printing" in p_list.stdout
                assert "orca_session_id:sess-3d-1" in p_list.stdout

                p_send = subprocess.run(
                    [str(pir_bin), "send", "3D_Printing", "Which filament?"],
                    env=run_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert p_send.returncode == 0
                assert "Use Bambu PLA Basic." in p_send.stdout

                p_read = subprocess.run(
                    [str(pir_bin), "read", "3D_Printing", "--limit", "5"],
                    env=run_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert p_read.returncode == 0
                assert "[assistant] Use Bambu PLA Basic." in p_read.stdout
        finally:
            server.shutdown()
            server.server_close()


    def test_terminal_agent_read_and_send_routes_via_terminal_send(self):
        service = fleet.OrcaFleetService("/fake/orca", allow_local=False)
        calls: list[list[str]] = []
        poll_count = {"n": 0}

        def fake_run(_bin: str, args: list[str], **_kw):
            calls.append(args)
            if args[:2] == ["environment", "list"]:
                return (
                    0,
                    {"ok": True, "result": {"environments": [{"id": "id-3d", "name": "3D_Printing"}]}},
                    "",
                )
            if args[:4] == ["--environment", "3D_Printing", "agent", "list"]:
                poll_count["n"] += 1
                state = "working" if poll_count["n"] == 2 else "done"
                updated = 2000 if poll_count["n"] >= 3 else 1000
                return (
                    0,
                    {
                        "ok": True,
                        "result": {
                            "agents": [
                                {
                                    "orcaSessionId": "sess-term-1",
                                    "terminalHandle": "term_abc",
                                    "kind": "terminal",
                                    "agent": "copilot",
                                    "state": state,
                                    "updatedAt": updated,
                                    "title": "3D Print CLI",
                                }
                            ]
                        },
                    },
                    "",
                )
            if args[:4] == ["--environment", "3D_Printing", "terminal", "send"]:
                return (0, {"ok": True, "result": {"stage": "turn_started"}}, "")
            if args[:4] == ["--environment", "3D_Printing", "agent", "read"]:
                text = "Old reply" if poll_count["n"] < 3 else "Fresh enclosure dimensions."
                return (
                    0,
                    {
                        "ok": True,
                        "result": {
                            "orcaSessionId": "sess-term-1",
                            "state": "done",
                            "entries": [{"kind": "message", "role": "assistant", "text": text}],
                        },
                    },
                    "",
                )
            return (1, None, f"unexpected {args}")

        with (
            patch("indevcontainer.fleet._run_orca_json", side_effect=fake_run),
            patch("indevcontainer.fleet.time.sleep"),
        ):
            res = service.send_message(
                "3D_Printing",
                "Send specs",
                sender="bhyve-watering-iq",
                wait=True,
                timeout=30,
            )

        assert res["ok"] is True
        assert res["kind"] == "terminal"
        assert res["waitStatus"] == "done"
        assert res["reply"] == "Fresh enclosure dimensions."
        term_sends = [c for c in calls if "terminal" in c and "send" in c]
        assert len(term_sends) == 1
        assert "term_abc" in term_sends[0]
        assert "[from bhyve-watering-iq] Send specs" in term_sends[0]

    def test_terminal_send_sanitizes_control_chars_blocks_interrupt_and_caps_length(self):
        service = fleet.OrcaFleetService("/fake/orca", allow_local=False)
        calls: list[list[str]] = []

        def fake_run(_bin: str, args: list[str], **_kw):
            calls.append(args)
            if args[:2] == ["environment", "list"]:
                return (
                    0,
                    {"ok": True, "result": {"environments": [{"id": "id-3d", "name": "3D_Printing"}]}},
                    "",
                )
            if args[:4] == ["--environment", "3D_Printing", "agent", "list"]:
                return (
                    0,
                    {
                        "ok": True,
                        "result": {
                            "agents": [
                                {
                                    "orcaSessionId": "sess-term-1",
                                    "terminalHandle": "term_abc",
                                    "kind": "terminal",
                                    "agent": "copilot",
                                    "state": "done",
                                    "updatedAt": 1000,
                                }
                            ]
                        },
                    },
                    "",
                )
            if args[:4] == ["--environment", "3D_Printing", "terminal", "send"]:
                return (0, {"ok": True, "result": {"stage": "turn_started"}}, "")
            return (0, {"ok": True, "result": {"entries": []}}, "")

        with patch("indevcontainer.fleet._run_orca_json", side_effect=fake_run):
            # Interrupting a peer terminal agent is refused
            with pytest.raises(PermissionError):
                service.send_message("3D_Printing", "stop", caller_env="bhyve", now=True, wait=False)

            # Oversized message is rejected
            with pytest.raises(ValueError, match="maximum length"):
                service.send_message("3D_Printing", "x" * 20_000, caller_env="bhyve", wait=False)

            # ANSI escapes and control bytes are stripped before terminal send
            res = service.send_message(
                "3D_Printing",
                "\x1b[31mhi\x03\x00\nworld\x1b]0;evil\x07",
                caller_env="bhyve",
                wait=False,
            )

        assert res["ok"] is True
        term_sends = [c for c in calls if "terminal" in c and "send" in c]
        assert len(term_sends) == 1
        text_idx = term_sends[0].index("--text") + 1
        assert term_sends[0][text_idx] == "[from bhyve] hi world"
        assert "--interrupt" not in term_sends[0]


class TestContainerProvisioning:
    def test_provision_fleet_installs_cli_env_and_copilot_skill(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        calls: list[tuple[str | None, str, bytes | None]] = []

        def fake_exec(_cid: str, script: str, *, user: str | None = None, stdin_bytes: bytes | None = None, **_kw):
            calls.append((user, script, stdin_bytes))
            return subprocess.CompletedProcess(["docker"], 0, b"", b"")

        with patch("indevcontainer.fleet._exec_container_script", side_effect=fake_exec):
            ok = fleet.provision_fleet_in_container(
                ctx,
                "bhyve-watering-iq",
                {"port": 47461, "token": "boot-secret-abc"},
            )
        assert ok is True
        assert len(calls) == 3
        assert calls[0][0] == "0"
        assert "mktemp" in calls[0][1]
        assert 'mv -f "$tmp" "$dir/pir"' in calls[0][1]
        assert calls[1][0] == "vscode"
        env_bytes = calls[1][2] or b""
        expected_tok = fleet.make_container_token("boot-secret-abc", "bhyve-watering-iq").encode()
        assert b"PIR_URL=http://host.docker.internal:47461" in env_bytes
        assert b"PIR_TOKEN=" + expected_tok in env_bytes
        assert b"boot-secret-abc" not in env_bytes
        assert b"PIR_ENV=bhyve-watering-iq" in env_bytes
        assert "skills/pir-fleet" in calls[2][1]
        assert b"name: pir-fleet" in (calls[2][2] or b"")

    def test_provision_fleet_for_orca_syncs_other_containers_on_fresh_relay(self, tmp_path):
        ctx = _make_ctx(tmp_path, container_id="aaa111bbb222")
        fresh_relay = {"pid": 999, "port": 47461, "token": "new-token"}

        with (
            patch("indevcontainer.fleet.read_relay_state", return_value=None),
            patch("indevcontainer.fleet.is_relay_alive", return_value=False),
            patch("indevcontainer.fleet.ensure_fleet_relay", return_value=fresh_relay),
            patch("indevcontainer.fleet.provision_fleet_in_container", return_value=True) as m_prov,
            patch("indevcontainer.fleet._sync_active_containers", return_value=0) as m_sync,
        ):
            assert fleet.provision_fleet_for_orca(ctx, "demo") is True

        m_prov.assert_called_once_with(ctx, "demo", fresh_relay)
        m_sync.assert_called_once_with(fresh_relay, None, exclude_container_id="aaa111bbb222")

    def test_provision_fleet_for_orca_skips_peer_sync_when_relay_unchanged(self, tmp_path):
        ctx = _make_ctx(tmp_path, container_id="aaa111bbb222")
        existing_relay = {"pid": 999, "port": 47461, "token": "same-token"}

        with (
            patch("indevcontainer.fleet.read_relay_state", return_value=existing_relay),
            patch("indevcontainer.fleet.is_relay_alive", return_value=True),
            patch("indevcontainer.fleet.ensure_fleet_relay", return_value=existing_relay),
            patch("indevcontainer.fleet.provision_fleet_in_container", return_value=True) as m_prov,
            patch("indevcontainer.fleet._sync_active_containers", return_value=0) as m_sync,
        ):
            assert fleet.provision_fleet_for_orca(ctx, "demo") is True

        m_prov.assert_called_once_with(ctx, "demo", existing_relay)
        m_sync.assert_not_called()


class TestFleetCliDispatch:
    def test_fleet_start_dispatches_flags(self, monkeypatch):
        monkeypatch.setattr("sys.argv", ["idc", "fleet", "start", "--port", "48000", "--allow-local"])
        with (
            patch("indevcontainer.fleet.run_fleet", return_value=0) as m_run,
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()
        assert exc.value.code == 0
        m_run.assert_called_once_with(
            "start",
            path=None,
            port=48000,
            allow_local=True,
        )
