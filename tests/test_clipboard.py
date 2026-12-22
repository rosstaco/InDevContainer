"""Tests for the host-to-container X11 clipboard bridge (``indevcontainer.clipboard``)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

from indevcontainer import clipboard


class _FakeBackend:
    """In-memory clipboard backend for deterministic bridge tests."""

    def read_targets(self) -> list[str]:
        return ["TARGETS", "image/png"]

    def read_image_png(self) -> bytes | None:
        return b"\x89PNG"

    def read_text(self) -> bytes | None:
        return b"hello"

    def write_text(self, data: bytes) -> bool:
        return True


class TestClipboardBridgeInfo:
    def test_public_and_secret_env_vars_keep_secrets_separate(self):
        info = clipboard.ClipboardBridgeInfo(
            display="host.docker.internal:42",
            xauth_octal="\\377\\377",
        )
        assert dict(info.public_env_vars()) == {
            "DISPLAY": "host.docker.internal:42",
            "SSH_ASKPASS_REQUIRE": "never",
        }
        assert info.secret_env_vars() == {
            "IDC_XAUTH_OCTAL": "\\377\\377",
        }

    def test_xauth_setup_snippet_creates_private_dir_and_unsets_secret(self, tmp_path: Path):
        setup_script = (
            clipboard.xauth_setup_snippet()
            + 'printf "%s\\n%s\\n" "$XAUTHORITY" "${IDC_XAUTH_OCTAL:-UNSET}"'
        )
        with clipboard.ClipboardBridge(_FakeBackend(), container_host="127.0.0.1") as bridge:
            proc = subprocess.run(
                ["sh", "-c", setup_script],
                capture_output=True,
                text=True,
                env={
                    "TMPDIR": str(tmp_path),
                    "PATH": "/usr/bin:/bin",
                    "IDC_XAUTH_OCTAL": bridge.info.xauth_octal,
                },
                check=False,
            )
            assert proc.returncode == 0
            lines = proc.stdout.splitlines()
            xauth_path = Path(lines[0])
            assert lines[1] == "UNSET"
            assert (xauth_path.parent.stat().st_mode & 0o777) == 0o700
            assert (xauth_path.stat().st_mode & 0o777) == 0o600
            assert b"MIT-MAGIC-COOKIE-1" in xauth_path.read_bytes()


class TestStartClipboardBridge:
    def test_returns_none_when_non_interactive(self, monkeypatch):
        monkeypatch.delenv("IDC_NO_CLIPBOARD", raising=False)
        assert clipboard.start_clipboard_bridge(interactive_tty=False) is None

    def test_returns_none_when_opted_out(self, monkeypatch):
        monkeypatch.setenv("IDC_NO_CLIPBOARD", "1")
        assert clipboard.start_clipboard_bridge(interactive_tty=True) is None

    def test_detect_backend_darwin_uses_host_docker_internal(self, monkeypatch):
        monkeypatch.delenv("IDC_NO_CLIPBOARD", raising=False)
        with (
            patch("indevcontainer.clipboard.sys.platform", "darwin"),
            patch("indevcontainer.clipboard.shutil.which", return_value="/usr/bin/osascript"),
        ):
            detected = clipboard._detect_backend()
        assert detected is not None
        backend, host, bind_host = detected
        assert isinstance(backend, clipboard.MacOSClipboardBackend)
        assert host == "host.docker.internal"
        assert bind_host == "127.0.0.1"

    def test_detect_backend_linux_requires_explicit_host_override_and_binds_it(self, monkeypatch):
        monkeypatch.delenv("IDC_NO_CLIPBOARD", raising=False)
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
        with (
            patch("indevcontainer.clipboard.sys.platform", "linux"),
            patch("indevcontainer.clipboard.is_wsl", return_value=False),
            patch("indevcontainer.clipboard.shutil.which", return_value="/usr/bin/wl-paste"),
        ):
            assert clipboard._detect_backend() is None
            monkeypatch.setenv("IDC_CLIPBOARD_HOST", "172.17.0.1")
            detected_ip = clipboard._detect_backend()
            monkeypatch.setenv("IDC_CLIPBOARD_HOST", "host.docker.internal")
            detected_name = clipboard._detect_backend()
        assert detected_ip is not None
        backend, host, bind_host = detected_ip
        assert isinstance(backend, clipboard.LinuxClipboardBackend)
        assert host == "172.17.0.1"
        assert bind_host == "172.17.0.1"
        assert detected_name is not None
        assert detected_name[1] == "host.docker.internal"
        assert detected_name[2] == "0.0.0.0"


class TestWSLClipboardEncoding:
    def test_read_text_decodes_base64_utf8_without_extra_newline(self):
        import base64

        expected = "café 🚀 no-trailing-newline".encode()
        fake_proc = type(
            "P",
            (),
            {"returncode": 0, "stdout": base64.b64encode(expected).decode("ascii") + "\r\n"},
        )()
        with patch("indevcontainer.clipboard.subprocess.run", return_value=fake_proc):
            result = clipboard.WSLClipboardBackend().read_text()
        assert result == expected

    def test_write_text_encodes_bom_utf16le_for_clip_exe(self):
        text = "héllo 日本語 🚀"
        fake_proc = type("P", (), {"returncode": 0})()
        with patch("indevcontainer.clipboard.subprocess.run", return_value=fake_proc) as m_run:
            ok = clipboard.WSLClipboardBackend().write_text(text.encode("utf-8"))
        assert ok is True
        sent = m_run.call_args.kwargs["input"]
        assert sent == b"\xff\xfe" + text.encode("utf-16-le")


class TestLinuxWaylandTargets:
    def test_adds_utf8_string_alias_for_wayland_text_mime(self):
        fake_proc = type(
            "P", (), {"returncode": 0, "stdout": "text/plain;charset=utf-8\nimage/png\n"}
        )()
        with patch("indevcontainer.clipboard.subprocess.run", return_value=fake_proc):
            targets = clipboard.LinuxClipboardBackend(use_wayland=True).read_targets()
        assert "UTF8_STRING" in targets
        assert "image/png" in targets
