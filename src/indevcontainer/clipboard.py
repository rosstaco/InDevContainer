"""Host-to-container clipboard bridge for interactive ``docker exec`` sessions.

Containers have no direct access to the host clipboard (no X11/Wayland
server or macOS pasteboard). When an interactive session starts on a
supported host (macOS, WSL2, or Linux with ``IDC_CLIPBOARD_HOST`` set),
:func:`start_clipboard_bridge` launches a short-lived loopback HTTP server
authenticated with a per-session 256-bit bearer token.

Inside the container, :func:`clipboard_shim_setup` drops ``wl-paste``,
``wl-copy``, and ``xclip`` shims ahead of ``PATH`` (alongside the existing
``xdg-open`` shim) and sets ``WAYLAND_DISPLAY=idc-clipboard``. That enables
clipboard image paste (``Ctrl+V`` / ``Alt+V``) and clipboard copy (``/copy``)
in both GitHub Copilot CLI and Claude Code without faking ``DISPLAY`` (which
would interfere with ``ssh`` / ``gpg`` terminal prompts).

Set ``IDC_NO_CLIPBOARD=1`` to opt out, or ``IDC_CLIPBOARD_HOST=<addr>`` to
override ``host.docker.internal``.
"""

from __future__ import annotations

import base64
import hmac
import http.server
import ipaddress
import os
import secrets
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import Protocol

from indevcontainer.wsl import is_wsl
from indevcontainer.x11_clipboard import X11ClipboardServer

_MAX_WRITE_BYTES = 10 * 1024 * 1024  # 10 MiB cap for POST /text

_MACOS_TARGETS_JXA = """\
ObjC.import("AppKit");
const pb = $.NSPasteboard.generalPasteboard;
const out = ["TARGETS"];
const hasPng = pb.dataForType($.NSPasteboardTypePNG);
const hasTiff = pb.dataForType($.NSPasteboardTypeTIFF);
if ((hasPng && !hasPng.isNil()) || (hasTiff && !hasTiff.isNil())) {
  out.push("image/png");
}
const hasStr = pb.stringForType($.NSPasteboardTypeString);
if (hasStr && !hasStr.isNil()) {
  out.push("text/plain;charset=utf-8", "text/plain", "UTF8_STRING");
}
out.join("\\n");
"""

_MACOS_IMAGE_PNG_JXA = """\
ObjC.import("AppKit");
ObjC.import("Foundation");
const pb = $.NSPasteboard.generalPasteboard;
let data = pb.dataForType($.NSPasteboardTypePNG);
if (!data || data.isNil()) {
  const tiff = pb.dataForType($.NSPasteboardTypeTIFF);
  if (tiff && !tiff.isNil()) {
    const rep = $.NSBitmapImageRep.imageRepWithData(tiff);
    if (rep && !rep.isNil()) {
      data = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
    }
  }
}
data && !data.isNil() ? ObjC.unwrap(data.base64EncodedStringWithOptions(0)) : "";
"""

_WSL_TARGETS_PS = (
    "Add-Type -AssemblyName System.Windows.Forms; "
    "$out = @('TARGETS'); "
    "if ([System.Windows.Forms.Clipboard]::ContainsImage()) { $out += 'image/png' }; "
    "if ([System.Windows.Forms.Clipboard]::ContainsText()) { "
    "$out += @('text/plain;charset=utf-8', 'text/plain', 'UTF8_STRING') }; "
    "$out -join \"`n\""
)

_WSL_IMAGE_PNG_PS = (
    "Add-Type -AssemblyName System.Windows.Forms; "
    "Add-Type -AssemblyName System.Drawing; "
    "$img = [System.Windows.Forms.Clipboard]::GetImage(); "
    "if ($null -ne $img) { "
    "$ms = New-Object System.IO.MemoryStream; "
    "$img.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png); "
    "[Convert]::ToBase64String($ms.ToArray()) }"
)

_WSL_TEXT_UTF8_PS = (
    "$t = Get-Clipboard -Raw; "
    "if ($null -ne $t) { "
    "[Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($t)) }"
)


class ClipboardBackend(Protocol):
    """Host-OS clipboard operations used by :class:`ClipboardBridge`."""

    def read_targets(self) -> list[str]: ...
    def read_image_png(self) -> bytes | None: ...
    def read_text(self) -> bytes | None: ...
    def write_text(self, data: bytes) -> bool: ...


class MacOSClipboardBackend:
    """macOS clipboard via built-in ``osascript`` (JXA/AppKit) + ``pbpaste``/``pbcopy``."""

    def read_targets(self) -> list[str]:
        try:
            proc = subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", _MACOS_TARGETS_JXA],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if proc.returncode != 0:
            return []
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    def read_image_png(self) -> bytes | None:
        try:
            proc = subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", _MACOS_IMAGE_PNG_JXA],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        b64 = (proc.stdout or "").strip()
        if proc.returncode != 0 or not b64:
            return None
        try:
            return base64.b64decode(b64)
        except ValueError:
            return None

    def read_text(self) -> bytes | None:
        try:
            proc = subprocess.run(
                ["pbpaste"],
                capture_output=True,
                timeout=3,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0 or not proc.stdout:
            return None
        return proc.stdout

    def write_text(self, data: bytes) -> bool:
        try:
            proc = subprocess.run(
                ["pbcopy"],
                input=data,
                capture_output=True,
                timeout=3,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return proc.returncode == 0


class WSLClipboardBackend:
    """WSL2 clipboard via Windows ``powershell.exe`` and ``clip.exe``."""

    def read_targets(self) -> list[str]:
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Sta", "-Command", _WSL_TARGETS_PS],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if proc.returncode != 0:
            return []
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    def read_image_png(self) -> bytes | None:
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Sta", "-Command", _WSL_IMAGE_PNG_PS],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        b64 = (proc.stdout or "").strip()
        if proc.returncode != 0 or not b64:
            return None
        try:
            return base64.b64decode(b64)
        except ValueError:
            return None

    def read_text(self) -> bytes | None:
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", _WSL_TEXT_UTF8_PS],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        b64 = (proc.stdout or "").strip()
        if proc.returncode != 0 or not b64:
            return None
        try:
            return base64.b64decode(b64)
        except ValueError:
            return None

    def write_text(self, data: bytes) -> bool:
        # clip.exe reads non-BOM stdin using the legacy Windows code page;
        # BOM-marked UTF-16LE preserves Unicode (accents, CJK, emoji).
        utf16le = b"\xff\xfe" + data.decode("utf-8", errors="replace").encode("utf-16-le")
        try:
            proc = subprocess.run(
                ["clip.exe"],
                input=utf16le,
                capture_output=True,
                timeout=3,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return proc.returncode == 0


class LinuxClipboardBackend:
    """Linux host clipboard via ``wl-paste``/``wl-copy`` or ``xclip``."""

    def __init__(self, *, use_wayland: bool) -> None:
        self._use_wayland = use_wayland

    def read_targets(self) -> list[str]:
        cmd = (
            ["wl-paste", "--list-types"]
            if self._use_wayland
            else ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"]
        )
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=3, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if proc.returncode != 0:
            return []
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    def read_image_png(self) -> bytes | None:
        cmd = (
            ["wl-paste", "--type", "image/png"]
            if self._use_wayland
            else ["xclip", "-selection", "clipboard", "-t", "image/png", "-o"]
        )
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0 or not proc.stdout:
            return None
        return proc.stdout

    def read_text(self) -> bytes | None:
        cmd = (
            ["wl-paste", "--no-newline"]
            if self._use_wayland
            else ["xclip", "-selection", "clipboard", "-o"]
        )
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=3, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0 or not proc.stdout:
            return None
        return proc.stdout

    def write_text(self, data: bytes) -> bool:
        cmd = (
            ["wl-copy"]
            if self._use_wayland
            else ["xclip", "-selection", "clipboard", "-i"]
        )
        try:
            proc = subprocess.run(
                cmd, input=data, capture_output=True, timeout=3, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return proc.returncode == 0


def _linux_bind_host(container_host: str) -> str:
    """Choose the listener bind address for an explicit Linux ``IDC_CLIPBOARD_HOST``."""
    try:
        ipaddress.ip_address(container_host)
    except ValueError:
        # Hostname (e.g. host.docker.internal mapped via --add-host): bind all
        # interfaces; both HTTP and X11 listeners enforce per-session secrets.
        return "0.0.0.0"
    return container_host


def _detect_backend() -> tuple[ClipboardBackend, str, str] | None:
    """Return ``(backend, container_host, bind_host)`` if bridging is supported."""
    if os.environ.get("IDC_NO_CLIPBOARD", "").strip().lower() in ("1", "true", "yes"):
        return None

    host_override = os.environ.get("IDC_CLIPBOARD_HOST", "").strip()

    if sys.platform == "darwin":
        if shutil.which("osascript"):
            return (
                MacOSClipboardBackend(),
                host_override or "host.docker.internal",
                "127.0.0.1",
            )
        return None

    if is_wsl():
        if shutil.which("powershell.exe"):
            return (
                WSLClipboardBackend(),
                host_override or "host.docker.internal",
                "127.0.0.1",
            )
        return None

    # Native Linux Docker containers do not resolve host.docker.internal by
    # default without --add-host, so require explicit IDC_CLIPBOARD_HOST opt-in
    # and bind to the corresponding container-reachable interface.
    if sys.platform.startswith("linux") and host_override:
        bind_host = _linux_bind_host(host_override)
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
            return (LinuxClipboardBackend(use_wayland=True), host_override, bind_host)
        if os.environ.get("DISPLAY") and shutil.which("xclip"):
            return (LinuxClipboardBackend(use_wayland=False), host_override, bind_host)

    return None


@dataclass(frozen=True, slots=True)
class ClipboardBridgeInfo:
    """Container-visible connection details for a running clipboard bridge.

    Non-secret variables (URL, ``DISPLAY``, ``SSH_ASKPASS_REQUIRE``) go in
    ``public_env_vars()``; secrets (bearer token, Xauthority octal payload) go
    in ``secret_env_vars()`` so callers pass them with Docker's name-only
    ``-e VAR`` flag via a private child environment instead of exposing them
    in host ``argv``.
    """

    url: str
    token: str
    display: str | None = None
    xauth_octal: str = ""

    def public_env_vars(self) -> tuple[tuple[str, str], ...]:
        pairs: list[tuple[str, str]] = [
            ("IDC_CLIPBOARD_URL", self.url),
        ]
        if self.display:
            pairs.append(("DISPLAY", self.display))
            # Prevent OpenSSH from trying to spawn an X11 ssh-askpass dialog
            # just because DISPLAY is set for clipboard access.
            pairs.append(("SSH_ASKPASS_REQUIRE", "never"))
        return tuple(pairs)

    def secret_env_vars(self) -> dict[str, str]:
        secrets_map = {"IDC_CLIPBOARD_TOKEN": self.token}
        if self.xauth_octal:
            secrets_map["IDC_XAUTH_OCTAL"] = self.xauth_octal
        return secrets_map


_MAX_HTTP_CONCURRENCY = 16
_HTTP_SOCKET_TIMEOUT = 5.0


class _BoundedHTTPServer(http.server.ThreadingHTTPServer):
    """``ThreadingHTTPServer`` with a concurrency cap to prevent thread exhaustion."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type) -> None:
        self._conn_sem = threading.BoundedSemaphore(_MAX_HTTP_CONCURRENCY)
        super().__init__(server_address, handler_cls)

    def process_request(self, request: object, client_address: object) -> None:
        if not self._conn_sem.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_sem.release()
            raise

    def process_request_thread(self, request: object, client_address: object) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()


class ClipboardBridge:
    """Token-authenticated loopback HTTP + X11 server exposing host clipboard."""

    def __init__(
        self,
        backend: ClipboardBackend,
        *,
        container_host: str = "host.docker.internal",
        bind_host: str = "127.0.0.1",
        enable_x11: bool = True,
    ) -> None:
        self._backend = backend
        self._token = secrets.token_urlsafe(32)
        self._server = self._create_server(bind_host)
        self._port = self._server.server_address[1]
        self._x11: X11ClipboardServer | None = None
        display: str | None = None
        xauth_octal = ""
        if enable_x11:
            try:
                self._x11 = X11ClipboardServer(backend, bind_host=bind_host)
                display = f"{container_host}:{self._x11.display_num}"
                xauth_octal = self._x11.xauthority_octal()
            except OSError:
                self._x11 = None
        self._info = ClipboardBridgeInfo(
            url=f"http://{container_host}:{self._port}",
            token=self._token,
            display=display,
            xauth_octal=xauth_octal,
        )
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.2},
            daemon=True,
            name="idc-clipboard-bridge",
        )

    @property
    def info(self) -> ClipboardBridgeInfo:
        return self._info

    @property
    def port(self) -> int:
        return self._port

    def _create_server(self, bind_host: str) -> _BoundedHTTPServer:
        backend = self._backend
        expected_auth = f"Bearer {self._token}"

        class _Handler(http.server.BaseHTTPRequestHandler):
            def setup(self) -> None:
                self.timeout = _HTTP_SOCKET_TIMEOUT
                super().setup()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return  # Keep terminal output clean.

            def _authorized(self) -> bool:
                provided = self.headers.get("Authorization", "")
                if hmac.compare_digest(provided, expected_auth):
                    return True
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False

            def do_GET(self) -> None:
                if not self._authorized():
                    return
                if self.path == "/targets":
                    targets = backend.read_targets()
                    body = ("\n".join(targets) + ("\n" if targets else "")).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path in ("/image", "/image/png"):
                    png = backend.read_image_png()
                    if not png:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(png)))
                    self.end_headers()
                    self.wfile.write(png)
                    return

                if self.path == "/text":
                    text = backend.read_text()
                    if not text:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(text)))
                    self.end_headers()
                    self.wfile.write(text)
                    return

                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                if not self._authorized():
                    return
                if self.path != "/text":
                    self.send_response(404)
                    self.end_headers()
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self.send_response(400)
                    self.end_headers()
                    return
                if length < 0 or length > _MAX_WRITE_BYTES:
                    self.send_response(413)
                    self.end_headers()
                    return
                payload = self.rfile.read(length) if length else b""
                ok = backend.write_text(payload)
                self.send_response(204 if ok else 500)
                self.end_headers()

        return _BoundedHTTPServer((bind_host, 0), _Handler)

    def start(self) -> ClipboardBridge:
        self._thread.start()
        if self._x11 is not None:
            self._x11.start()
        return self

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._x11 is not None:
            self._x11.close()

    def __enter__(self) -> ClipboardBridge:
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.close()


def start_clipboard_bridge(*, interactive_tty: bool) -> ClipboardBridge | None:
    """Start a host clipboard bridge for interactive sessions, or return ``None``."""
    if not interactive_tty:
        return None
    detected = _detect_backend()
    if detected is None:
        return None
    backend, container_host, bind_host = detected
    try:
        return ClipboardBridge(
            backend,
            container_host=container_host,
            bind_host=bind_host,
        ).start()
    except OSError:
        return None


def clipboard_shim_setup(*, has_xauth: bool = False) -> str:
    """Return a POSIX ``sh`` snippet creating clipboard shims in private ``$__idc_c``."""
    xauth_part = ""
    if has_xauth:
        xauth_part = (
            '(umask 077 && printf "$IDC_XAUTH_OCTAL" > "$__idc_c/.Xauthority") && '
            'export XAUTHORITY="$__idc_c/.Xauthority"; '
            "unset IDC_XAUTH_OCTAL; "
        )
    return (
        '__idc_c=$(mktemp -d "${TMPDIR:-/tmp}/.idc-clip.XXXXXX"); '
        'chmod 700 "$__idc_c"; '
        + xauth_part
        + "cat <<'__IDC_WL_PASTE__' > \"$__idc_c/wl-paste\"\n"
        "#!/bin/sh\n"
        'mode="text"\n'
        'while [ $# -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    -l|--list-types) mode="targets" ;;\n'
        '    -t|--type)\n'
        '      if [ $# -gt 1 ]; then shift; case "$1" in image/*) mode="image" ;; esac; fi ;;\n'
        '    --type=image/*) mode="image" ;;\n'
        "  esac\n"
        "  shift\n"
        "done\n"
        'exec curl -fsS --max-time 5 -H "Authorization: Bearer $IDC_CLIPBOARD_TOKEN" "$IDC_CLIPBOARD_URL/$mode"\n'
        "__IDC_WL_PASTE__\n"
        "cat <<'__IDC_WL_COPY__' > \"$__idc_c/wl-copy\"\n"
        "#!/bin/sh\n"
        'text=""\n'
        'while [ $# -gt 0 ]; do\n'
        '  case "$1" in\n'
        "    -t|--type|-s|--seat) if [ $# -gt 1 ]; then shift; fi ;;\n"
        "    --type=*|--seat=*) ;;\n"
        '    --) shift; while [ $# -gt 0 ]; do text="${text:+$text }$1"; shift; done; break ;;\n'
        "    -*) ;;\n"
        '    *) text="${text:+$text }$1" ;;\n'
        "  esac\n"
        "  shift\n"
        "done\n"
        'if [ -n "$text" ]; then\n'
        '  printf \'%s\' "$text" | curl -fsS --max-time 3 -X POST -H "Authorization: Bearer $IDC_CLIPBOARD_TOKEN" --data-binary @- "$IDC_CLIPBOARD_URL/text"\n'
        "  exit $?\n"
        "fi\n"
        'exec curl -fsS --max-time 3 -X POST -H "Authorization: Bearer $IDC_CLIPBOARD_TOKEN" --data-binary @- "$IDC_CLIPBOARD_URL/text"\n'
        "__IDC_WL_COPY__\n"
        "cat <<'__IDC_XCLIP__' > \"$__idc_c/xclip\"\n"
        "#!/bin/sh\n"
        "out=0\n"
        'target=""\n'
        'while [ $# -gt 0 ]; do\n'
        '  case "$1" in\n'
        "    -o|-out) out=1 ;;\n"
        "    -i|-in) out=0 ;;\n"
        '    -t|-target) if [ $# -gt 1 ]; then shift; target="$1"; fi ;;\n'
        "    -selection|-sel) if [ $# -gt 1 ]; then shift; fi ;;\n"
        "  esac\n"
        "  shift\n"
        "done\n"
        'if [ "$out" -eq 1 ]; then\n'
        '  case "$target" in\n'
        '    TARGETS) path="targets" ;;\n'
        '    image/*) path="image" ;;\n'
        '    *) path="text" ;;\n'
        "  esac\n"
        '  exec curl -fsS --max-time 5 -H "Authorization: Bearer $IDC_CLIPBOARD_TOKEN" "$IDC_CLIPBOARD_URL/$path"\n'
        "fi\n"
        'exec curl -fsS --max-time 3 -X POST -H "Authorization: Bearer $IDC_CLIPBOARD_TOKEN" --data-binary @- "$IDC_CLIPBOARD_URL/text"\n'
        "__IDC_XCLIP__\n"
        'chmod +x "$__idc_c/wl-paste" "$__idc_c/wl-copy" "$__idc_c/xclip"; '
    )
