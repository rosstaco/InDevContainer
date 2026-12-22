"""Tests for the host-to-container clipboard bridge (``indevcontainer.clipboard``)."""

from __future__ import annotations

import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import pytest

from indevcontainer import clipboard


class _FakeBackend:
    """In-memory clipboard backend for deterministic HTTP bridge tests."""

    def __init__(
        self,
        *,
        targets: list[str] | None = None,
        png: bytes | None = None,
        text: bytes | None = None,
    ) -> None:
        self.targets = targets if targets is not None else []
        self.png = png
        self.text = text
        self.written: list[bytes] = []

    def read_targets(self) -> list[str]:
        return list(self.targets)

    def read_image_png(self) -> bytes | None:
        return self.png

    def read_text(self) -> bytes | None:
        return self.text

    def write_text(self, data: bytes) -> bool:
        self.written.append(data)
        self.text = data
        return True


def _http_request(
    url: str,
    *,
    token: str | None = None,
    method: str = "GET",
    data: bytes | None = None,
) -> tuple[int, bytes]:
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return (resp.status, resp.read())
    except urllib.error.HTTPError as exc:
        return (exc.code, exc.read())


class TestClipboardBridgeHTTP:
    def test_rejects_missing_or_wrong_bearer_token(self):
        backend = _FakeBackend(targets=["image/png"], png=b"\x89PNGdata", text=b"hi")
        with clipboard.ClipboardBridge(backend, container_host="127.0.0.1") as bridge:
            status_no_auth, _ = _http_request(f"{bridge.info.url}/targets")
            status_bad_auth, _ = _http_request(
                f"{bridge.info.url}/targets", token="wrong-token"
            )
            status_post_bad, _ = _http_request(
                f"{bridge.info.url}/text",
                token="wrong-token",
                method="POST",
                data=b"nope",
            )

        assert status_no_auth == 403
        assert status_bad_auth == 403
        assert status_post_bad == 403
        assert backend.written == []

    def test_serves_targets_image_and_text_with_valid_token(self):
        png_bytes = b"\x89PNG\r\n\x1a\nfake-png"
        backend = _FakeBackend(
            targets=["TARGETS", "image/png", "text/plain;charset=utf-8"],
            png=png_bytes,
            text=b"hello clipboard",
        )
        with clipboard.ClipboardBridge(backend, container_host="127.0.0.1") as bridge:
            tok = bridge.info.token
            s_t, b_t = _http_request(f"{bridge.info.url}/targets", token=tok)
            s_i, b_i = _http_request(f"{bridge.info.url}/image", token=tok)
            s_x, b_x = _http_request(f"{bridge.info.url}/text", token=tok)
            s_w, _ = _http_request(
                f"{bridge.info.url}/text",
                token=tok,
                method="POST",
                data=b"copied from container",
            )
            s_x2, b_x2 = _http_request(f"{bridge.info.url}/text", token=tok)

        assert s_t == 200
        assert b_t == b"TARGETS\nimage/png\ntext/plain;charset=utf-8\n"
        assert s_i == 200
        assert b_i == png_bytes
        assert s_x == 200
        assert b_x == b"hello clipboard"
        assert s_w == 204
        assert s_x2 == 200
        assert b_x2 == b"copied from container"

    def test_returns_404_when_no_image_or_text(self):
        backend = _FakeBackend(targets=[], png=None, text=None)
        with clipboard.ClipboardBridge(backend, container_host="127.0.0.1") as bridge:
            tok = bridge.info.token
            s_i, _ = _http_request(f"{bridge.info.url}/image", token=tok)
            s_x, _ = _http_request(f"{bridge.info.url}/text", token=tok)
            s_u, _ = _http_request(f"{bridge.info.url}/unknown", token=tok)

        assert s_i == 404
        assert s_x == 404
        assert s_u == 404

    def test_env_vars_include_url_token_display_and_askpass(self):
        info = clipboard.ClipboardBridgeInfo(
            url="http://host.docker.internal:12345",
            token="secret-tok",
            display="host.docker.internal:42",
        )
        assert dict(info.env_vars()) == {
            "IDC_CLIPBOARD_URL": "http://host.docker.internal:12345",
            "IDC_CLIPBOARD_TOKEN": "secret-tok",
            "DISPLAY": "host.docker.internal:42",
            "SSH_ASKPASS_REQUIRE": "never",
        }


class TestClipboardShimsEndToEnd:
    @pytest.mark.skipif(shutil.which("curl") is None, reason="curl required")
    def test_generated_wl_paste_wl_copy_and_xclip_shims_talk_to_bridge(
        self, tmp_path: Path
    ):
        png_bytes = b"\x89PNG\r\n\x1a\n12345"
        backend = _FakeBackend(
            targets=["TARGETS", "image/png", "text/plain;charset=utf-8"],
            png=png_bytes,
            text=b"initial text",
        )
        shim_dir = tmp_path / "shims"
        shim_dir.mkdir()
        setup_script = f'__idc_d="{shim_dir}"; ' + clipboard.clipboard_shim_setup()
        proc = subprocess.run(["sh", "-c", setup_script], check=False)
        assert proc.returncode == 0

        with clipboard.ClipboardBridge(backend, container_host="127.0.0.1") as bridge:
            env = {
                "PATH": f"{shim_dir}:/usr/bin:/bin",
                "IDC_CLIPBOARD_URL": bridge.info.url,
                "IDC_CLIPBOARD_TOKEN": bridge.info.token,
            }

            r_wl_list = subprocess.run(
                [str(shim_dir / "wl-paste"), "--list-types"],
                capture_output=True,
                env=env,
                check=False,
            )
            assert r_wl_list.returncode == 0
            assert b"image/png" in r_wl_list.stdout

            r_wl_img = subprocess.run(
                [str(shim_dir / "wl-paste"), "--type", "image/png"],
                capture_output=True,
                env=env,
                check=False,
            )
            assert r_wl_img.returncode == 0
            assert r_wl_img.stdout == png_bytes

            r_wl_img_eq = subprocess.run(
                [str(shim_dir / "wl-paste"), "--type=image/png"],
                capture_output=True,
                env=env,
                check=False,
            )
            assert r_wl_img_eq.returncode == 0
            assert r_wl_img_eq.stdout == png_bytes

            r_xclip_targets = subprocess.run(
                [str(shim_dir / "xclip"), "-selection", "clipboard", "-t", "TARGETS", "-o"],
                capture_output=True,
                env=env,
                check=False,
            )
            assert r_xclip_targets.returncode == 0
            assert b"image/png" in r_xclip_targets.stdout

            r_xclip_img = subprocess.run(
                [str(shim_dir / "xclip"), "-selection", "clipboard", "-t", "image/png", "-o"],
                capture_output=True,
                env=env,
                check=False,
            )
            assert r_xclip_img.returncode == 0
            assert r_xclip_img.stdout == png_bytes

            r_wl_copy = subprocess.run(
                [str(shim_dir / "wl-copy")],
                input=b"copied via wl-copy",
                capture_output=True,
                env=env,
                check=False,
            )
            assert r_wl_copy.returncode == 0
            assert backend.text == b"copied via wl-copy"

            r_xclip_copy = subprocess.run(
                [str(shim_dir / "xclip"), "-selection", "clipboard", "-i"],
                input=b"copied via xclip",
                capture_output=True,
                env=env,
                check=False,
            )
            assert r_xclip_copy.returncode == 0
            assert backend.text == b"copied via xclip"

            r_xclip_text = subprocess.run(
                [str(shim_dir / "xclip"), "-selection", "clipboard", "-o"],
                capture_output=True,
                env=env,
                check=False,
            )
            assert r_xclip_text.returncode == 0
            assert r_xclip_text.stdout == b"copied via xclip"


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
