"""Host-to-container X11 clipboard bridge for interactive ``docker exec`` sessions.

Containers have no direct access to the host clipboard. When an interactive
session starts on a supported host (macOS, WSL2, or native Linux with
``IDC_CLIPBOARD_HOST`` set), :func:`start_clipboard_bridge` launches a
short-lived, ``MIT-MAGIC-COOKIE-1``-authenticated X11 TCP clipboard server
(:class:`indevcontainer.x11_clipboard.X11ClipboardServer`).

Inside the container, :func:`xauth_setup_snippet` writes ``.Xauthority`` into
a fresh private ``0700`` directory (via ``mktemp -d``) from ``$IDC_XAUTH_OCTAL``
(passed with Docker's name-only ``-e`` so the cookie never appears in host
``argv``), exports ``XAUTHORITY``, and immediately unsets ``IDC_XAUTH_OCTAL``.

This enables clipboard image paste (``Ctrl+V`` / ``Alt+V``) and ``/copy`` in
GitHub Copilot CLI out of the box (and in tools like Claude Code when ``xclip``
is installed inside the container), while setting ``SSH_ASKPASS_REQUIRE=never``
so ``DISPLAY`` does not interfere with OpenSSH terminal prompts.

Set ``IDC_NO_CLIPBOARD=1`` to opt out, or ``IDC_CLIPBOARD_HOST=<addr>`` to
override ``host.docker.internal``.
"""

from __future__ import annotations

import base64
import ipaddress
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Protocol

from indevcontainer.wsl import is_wsl
from indevcontainer.x11_clipboard import X11ClipboardServer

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
        targets = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        # Wayland clipboards often advertise only `text/plain;charset=utf-8`,
        # whereas X11 clients like clipboard-rs check for `UTF8_STRING`.
        if "UTF8_STRING" not in targets and any(
            t.startswith("text/plain") or t in ("STRING", "TEXT") for t in targets
        ):
            targets.append("UTF8_STRING")
        return targets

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
    """Container-visible connection details for a running X11 clipboard bridge.

    Non-secret variables (``DISPLAY``, ``SSH_ASKPASS_REQUIRE``) go in
    ``public_env_vars()``; the Xauthority secret goes in ``secret_env_vars()``
    so callers pass it via Docker's name-only ``-e VAR`` flag and a private
    child environment instead of exposing it in host ``argv``.
    """

    display: str
    xauth_octal: str

    def public_env_vars(self) -> tuple[tuple[str, str], ...]:
        return (
            ("DISPLAY", self.display),
            # Prevent OpenSSH from trying to spawn an X11 ssh-askpass dialog
            # just because DISPLAY is set for clipboard access.
            ("SSH_ASKPASS_REQUIRE", "never"),
        )

    def secret_env_vars(self) -> dict[str, str]:
        return {"IDC_XAUTH_OCTAL": self.xauth_octal}


class ClipboardBridge:
    """Per-session authenticated X11 TCP server exposing the host clipboard."""

    def __init__(
        self,
        backend: ClipboardBackend,
        *,
        container_host: str = "host.docker.internal",
        bind_host: str = "127.0.0.1",
    ) -> None:
        self._x11 = X11ClipboardServer(backend, bind_host=bind_host)
        self._info = ClipboardBridgeInfo(
            display=f"{container_host}:{self._x11.display_num}",
            xauth_octal=self._x11.xauthority_octal(),
        )

    @property
    def info(self) -> ClipboardBridgeInfo:
        return self._info

    @property
    def port(self) -> int:
        return self._x11.port

    def start(self) -> ClipboardBridge:
        self._x11.start()
        return self

    def close(self) -> None:
        self._x11.close()

    def __enter__(self) -> ClipboardBridge:
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.close()


def start_clipboard_bridge(*, interactive_tty: bool) -> ClipboardBridge | None:
    """Start a host X11 clipboard bridge for interactive sessions, or return ``None``."""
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


def xauth_setup_snippet() -> str:
    """Return a POSIX ``sh`` snippet writing ``.Xauthority`` into a private ``0700`` dir."""
    return (
        '__idc_x=$(mktemp -d "${TMPDIR:-/tmp}/.idc-xauth.XXXXXX") && '
        'chmod 700 "$__idc_x" && '
        '(umask 077 && printf "$IDC_XAUTH_OCTAL" > "$__idc_x/.Xauthority") && '
        'export XAUTHORITY="$__idc_x/.Xauthority"; '
        "unset IDC_XAUTH_OCTAL; "
    )
