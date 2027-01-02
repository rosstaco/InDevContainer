"""``idc orca``: run an Orca headless server inside a devcontainer and bridge it to the host.

Installs Orca's official Linux headless server tarball (``orca-server-linux-{x64,arm64}.tar.gz``)
into ``$HOME/.local/share/orca-server`` inside the project's running devcontainer, starts (or
reattaches to) ``orca-ide serve`` bound to container loopback, bridges its TCP port to host
``127.0.0.1`` over ``docker exec -i``, registers the workspace repo, and pairs the host Orca
desktop app automatically via ``orca environment add``.

No ``devcontainer.json`` port publishing, SSH daemon, or host-path rewriting is required.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from indevcontainer import devcontainer_cli
from indevcontainer.core import find_devcontainer, resolve_worktree, run_code
from indevcontainer.shell import ContainerExec, find_container, prepare_container_exec

OrcaLauncher = Literal["cli", "vscode"]
ORCA_LAUNCHERS: tuple[OrcaLauncher, ...] = ("cli", "vscode")
_DEFAULT_VSCODE_WAIT_TIMEOUT = 180.0

ORCA_RELEASE_BASE = "https://github.com/stablyai/orca/releases"
ORCA_SERVER_DIR = "$HOME/.local/share/orca-server"
ORCA_IDE_BIN = "$HOME/.local/share/orca-server/bin/orca-ide"

# Deterministic high unprivileged port range per project so reconnects reuse
# the same localhost port and multiple projects do not collide.
_PREFERRED_PORT_BASE = 38000
_PREFERRED_PORT_SPAN = 10000

_VERSION_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\b")

_ARCH_MAP = {
    "x86_64": "x64",
    "amd64": "x64",
    "aarch64": "arm64",
    "arm64": "arm64",
}

_MACOS_ORCA_CLI = Path("/Applications/Orca.app/Contents/Resources/bin/orca")


@dataclass(frozen=True, slots=True)
class OrcaServerSession:
    """Running ``orca-ide serve`` session inside a devcontainer."""

    pairing_code: str
    container_port: int
    project_root: str
    reused: bool


# ---------------------------------------------------------------------------
# Host Orca CLI discovery & version helpers
# ---------------------------------------------------------------------------


def find_host_orca_cli() -> str | None:
    """Locate the host ``orca`` CLI executable, or return ``None``."""
    found = shutil.which("orca")
    if found:
        return found
    if platform.system() == "Darwin" and _MACOS_ORCA_CLI.is_file() and os.access(_MACOS_ORCA_CLI, os.X_OK):
        return str(_MACOS_ORCA_CLI)
    return None


def parse_version(text: str) -> str | None:
    """Extract a semver string from ``orca --version`` output."""
    match = _VERSION_RE.search(text.strip())
    return match.group(1) if match else None


def normalize_orca_version(version: str) -> str:
    """Normalize a user-supplied Orca version string (strip optional leading ``v``)."""
    cleaned = version.strip()
    if cleaned.startswith("v") and len(cleaned) > 1 and cleaned[1].isdigit():
        return cleaned[1:]
    return cleaned


def get_host_orca_version(orca_bin: str) -> str | None:
    """Return the host ``orca`` CLI semver string, or ``None``."""
    try:
        proc = subprocess.run(
            [orca_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return parse_version(proc.stdout) or parse_version(proc.stderr)


# ---------------------------------------------------------------------------
# Container docker-exec helpers
# ---------------------------------------------------------------------------


def _docker_exec_argv(
    ctx: ContainerExec,
    sh_command: str,
    *,
    interactive: bool = False,
    with_workdir: bool = False,
    with_ssh: bool = False,
) -> list[str]:
    """Build a ``docker exec`` argv running *sh_command* via ``sh -c``."""
    argv: list[str] = ["docker", "exec"]
    if interactive:
        argv.append("-i")
    if ctx.exec_user:
        argv.extend(["-u", ctx.exec_user])
    if with_workdir and ctx.workdir:
        argv.extend(["-w", ctx.workdir])
    if with_ssh and ctx.ssh_sock:
        argv.extend(["-e", f"SSH_AUTH_SOCK={ctx.ssh_sock}"])
    argv.extend([ctx.container_id, "sh", "-c", sh_command])
    return argv


def _run_in_container(
    ctx: ContainerExec,
    sh_command: str,
    *,
    with_workdir: bool = False,
    with_ssh: bool = False,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str] | None:
    """Run *sh_command* inside *ctx*'s container and return the completed process."""
    argv = _docker_exec_argv(
        ctx,
        sh_command,
        with_workdir=with_workdir,
        with_ssh=with_ssh,
    )
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"idc: docker exec failed: {exc}", file=sys.stderr)
        return None


def _parse_json_output(text: str) -> dict | None:
    """Parse the last JSON object emitted on stdout (tolerating leading noise)."""
    stripped = text.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        pass
    for line in reversed(stripped.splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
# In-container Orca server installation
# ---------------------------------------------------------------------------


def detect_container_arch(ctx: ContainerExec) -> str | None:
    """Detect the container CPU arch and map it to Orca's release naming (``x64``/``arm64``)."""
    proc = _run_in_container(ctx, "uname -m", timeout=10)
    if proc is None or proc.returncode != 0:
        detail = (proc.stderr.strip() if proc else "") or "unable to run uname -m"
        print(f"idc: failed to detect container architecture ({detail})", file=sys.stderr)
        return None
    raw = proc.stdout.strip()
    mapped = _ARCH_MAP.get(raw)
    if mapped is None:
        print(
            f"idc: unsupported container architecture '{raw}' for Orca headless server "
            "(supported: x86_64, aarch64)",
            file=sys.stderr,
        )
    return mapped


def get_container_orca_version(ctx: ContainerExec) -> str | None:
    """Return installed ``orca-ide`` version inside the container, or ``None``."""
    proc = _run_in_container(
        ctx,
        f'if [ -x "{ORCA_IDE_BIN}" ]; then "{ORCA_IDE_BIN}" --version; else exit 127; fi',
        timeout=15,
    )
    if proc is None or proc.returncode != 0:
        return None
    return parse_version(proc.stdout) or parse_version(proc.stderr)


def build_download_urls(arch: str, version: str | None) -> tuple[str, str, str]:
    """Return ``(tarball_name, tarball_url, checksums_url)`` for *arch* and *version*."""
    tarball_name = f"orca-server-linux-{arch}.tar.gz"
    if version:
        norm = normalize_orca_version(version)
        prefix = f"{ORCA_RELEASE_BASE}/download/v{norm}"
    else:
        prefix = f"{ORCA_RELEASE_BASE}/latest/download"
    return (
        tarball_name,
        f"{prefix}/{tarball_name}",
        f"{prefix}/orca-server-sha256sums.txt",
    )


def _build_install_script(tarball_name: str, tarball_url: str, checksums_url: str) -> str:
    """Build a POSIX ``sh`` script that downloads, verifies, and atomically installs ``orca-server``."""
    q_name = shlex.quote(tarball_name)
    q_url = shlex.quote(tarball_url)
    q_sums = shlex.quote(checksums_url)
    return f"""set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
download() {{
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$1" -o "$2"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "$2" "$1"
  else
    echo "neither curl nor wget is installed in container" >&2
    exit 1
  fi
}}
download {q_url} "$tmp"/{q_name}
download {q_sums} "$tmp/sha256sums.txt"
expected=$(awk -v f={q_name} '$2 == f || $2 == ("*" f) {{ print $1; exit }}' "$tmp/sha256sums.txt")
if [ -z "$expected" ]; then
  echo "checksum entry for {tarball_name} not found in orca-server-sha256sums.txt" >&2
  exit 1
fi
if command -v sha256sum >/dev/null 2>&1; then
  actual=$(sha256sum "$tmp"/{q_name} | awk '{{ print $1 }}')
elif command -v shasum >/dev/null 2>&1; then
  actual=$(shasum -a 256 "$tmp"/{q_name} | awk '{{ print $1 }}')
else
  echo "neither sha256sum nor shasum is installed in container" >&2
  exit 1
fi
if [ "$actual" != "$expected" ]; then
  echo "sha256 mismatch for {tarball_name}: expected $expected, got $actual" >&2
  exit 1
fi
dest="{ORCA_SERVER_DIR}"
mkdir -p "$(dirname "$dest")"
stage="${{dest}}.staging.$$"
rm -rf "$stage"
mkdir -p "$stage"
tar -xzf "$tmp"/{q_name} -C "$stage"
stage_root=""
if [ -x "$stage/bin/orca-ide" ]; then
  stage_root="$stage"
else
  for candidate in "$stage"/*; do
    if [ -d "$candidate" ] && [ -x "$candidate/bin/orca-ide" ]; then
      stage_root="$candidate"
      break
    fi
  done
fi
if [ -z "$stage_root" ]; then
  rm -rf "$stage"
  echo "extracted archive is missing bin/orca-ide" >&2
  exit 1
fi
backup="${{dest}}.old.$$"
rm -rf "$backup"
if [ -d "$dest" ]; then
  mv "$dest" "$backup"
fi
mv "$stage_root" "$dest"
rm -rf "$stage" "$backup"
"$dest/bin/orca-ide" --version
"""


def _download_and_install(
    ctx: ContainerExec,
    arch: str,
    version: str | None,
) -> tuple[str | None, str]:
    """Download and install ``orca-server`` for *arch* and *version*.

    Returns ``(installed_version, error_detail)``.
    """
    tarball_name, tarball_url, checksums_url = build_download_urls(arch, version)
    label = f"v{normalize_orca_version(version)}" if version else "latest"
    print(
        f"idc: installing Orca headless server ({label}, linux-{arch}) into container...",
        file=sys.stderr,
    )
    script = _build_install_script(tarball_name, tarball_url, checksums_url)
    proc = _run_in_container(ctx, script, timeout=180)
    if proc is None:
        return (None, "docker exec failed or timed out")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        return (None, detail or f"installer exited with code {proc.returncode}")
    installed = parse_version(proc.stdout) or parse_version(proc.stderr) or label
    return (installed, "")


def ensure_orca_server_installed(
    ctx: ContainerExec,
    *,
    requested_version: str | None = None,
    host_version: str | None = None,
    upgrade: bool = False,
) -> str | None:
    """Ensure ``orca-ide`` is installed in *ctx*'s container and return its version."""
    existing = get_container_orca_version(ctx)
    req_norm = normalize_orca_version(requested_version) if requested_version else None
    host_norm = normalize_orca_version(host_version) if host_version else None

    if existing and not upgrade and (req_norm is None or req_norm == existing):
        if req_norm is None and host_norm and host_norm != existing:
            print(
                f"idc: container has orca-ide {existing} (host has {host_norm}); "
                "pass --upgrade to update",
                file=sys.stderr,
            )
        return existing

    arch = detect_container_arch(ctx)
    if arch is None:
        return None

    target_version = req_norm or host_norm
    installed, err = _download_and_install(ctx, arch, target_version)

    # If auto-detected host version isn't published as a GitHub release (e.g. dev build),
    # fall back once to the latest published release.
    if installed is None and req_norm is None and target_version is not None:
        print(
            f"idc: release v{target_version} unavailable ({err}); falling back to latest release",
            file=sys.stderr,
        )
        installed, err = _download_and_install(ctx, arch, None)

    if installed is None:
        print(f"idc: failed to install Orca headless server: {err}", file=sys.stderr)
        return None

    print(f"idc: installed orca-ide {installed} in container", file=sys.stderr)
    return installed


# ---------------------------------------------------------------------------
# Port allocation & host TCP <-> docker exec tunnel
# ---------------------------------------------------------------------------


def preferred_port_for_repo(main_repo: Path) -> int:
    """Return a deterministic high localhost port for *main_repo*."""
    digest = hashlib.sha256(str(main_repo).encode("utf-8")).digest()
    offset = int.from_bytes(digest[:4], "big") % _PREFERRED_PORT_SPAN
    return _PREFERRED_PORT_BASE + offset


def bind_local_port(
    port: int | None,
    *,
    preferred_port: int | None = None,
) -> tuple[socket.socket, int]:
    """Bind a listening TCP socket on ``127.0.0.1`` and return ``(sock, actual_port)``.

    If *port* is explicitly provided (> 0), binds strictly to that port and raises
    ``OSError`` if unavailable. Otherwise tries *preferred_port* first (if given) and
    falls back to an OS-assigned ephemeral port.
    """
    if port is not None and port > 0:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
            sock.listen(64)
            return (sock, sock.getsockname()[1])
        except OSError:
            sock.close()
            raise

    candidates = [preferred_port, 0] if preferred_port else [0]
    last_err: OSError | None = None
    for candidate in candidates:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", candidate))
            sock.listen(64)
            return (sock, sock.getsockname()[1])
        except OSError as exc:
            sock.close()
            last_err = exc
    assert last_err is not None
    raise last_err


def build_container_bridge_script(container_port: int) -> str:
    """Build a container-side stdio-to-TCP bridge script targeting ``127.0.0.1:<port>``.

    Uses ``socat`` when available, and otherwise falls back to the Node.js runtime
    bundled inside ``$HOME/.local/share/orca-server`` so the bridge requires zero
    extra packages inside the devcontainer.
    """
    node_code = (
        'const net=require("net");'
        f'const c=net.connect({container_port},"127.0.0.1");'
        "process.stdin.pipe(c);c.pipe(process.stdout);"
        'c.on("error",()=>process.exit(1));'
        'c.on("close",()=>process.exit(0));'
        'process.stdin.on("error",()=>c.destroy());'
        'process.stdout.on("error",()=>c.destroy());'
    )
    q_node_code = shlex.quote(node_code)
    return (
        "if command -v socat >/dev/null 2>&1; then "
        f"exec socat STDIO TCP:127.0.0.1:{container_port}; "
        "else "
        f'n="{ORCA_SERVER_DIR}/runtimes/node-$(cat "{ORCA_SERVER_DIR}/orcad/.runtime-node")/bin/node"; '
        f'exec "$n" -e {q_node_code}; '
        "fi"
    )


class OrcaTcpTunnel:
    """Host ``127.0.0.1`` TCP listener forwarding each connection over ``docker exec -i``."""

    def __init__(
        self,
        listen_sock: socket.socket,
        ctx: ContainerExec,
        container_port: int,
    ) -> None:
        self._sock = listen_sock
        self.host_port: int = listen_sock.getsockname()[1]
        self.container_port = container_port
        self._ctx = ctx
        self._bridge_argv = _docker_exec_argv(
            ctx,
            build_container_bridge_script(container_port),
            interactive=True,
        )
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._clients: set[socket.socket] = set()
        self._procs: set[subprocess.Popen[bytes]] = set()
        self._accept_thread: threading.Thread | None = None

    def start(self) -> None:
        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            name=f"idc-orca-tunnel-{self.host_port}",
            daemon=True,
        )
        self._accept_thread.start()

    def _accept_loop(self) -> None:
        self._sock.settimeout(0.5)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            if self._stop.is_set():
                with contextlib.suppress(OSError):
                    conn.close()
                break
            threading.Thread(
                target=self._handle_client,
                args=(conn,),
                daemon=True,
            ).start()

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            proc = subprocess.Popen(
                self._bridge_argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            with contextlib.suppress(OSError):
                conn.close()
            return

        with self._lock:
            self._clients.add(conn)
            self._procs.add(proc)

        assert proc.stdin is not None and proc.stdout is not None
        stdin = proc.stdin
        stdout_fd = proc.stdout.fileno()

        def _sock_to_proc() -> None:
            try:
                while not self._stop.is_set():
                    data = conn.recv(65536)
                    if not data:
                        break
                    stdin.write(data)
                    stdin.flush()
            except OSError:
                pass
            finally:
                with contextlib.suppress(OSError):
                    stdin.close()

        def _proc_to_sock() -> None:
            try:
                while not self._stop.is_set():
                    data = os.read(stdout_fd, 65536)
                    if not data:
                        break
                    conn.sendall(data)
            except OSError:
                pass
            finally:
                with contextlib.suppress(OSError):
                    conn.shutdown(socket.SHUT_WR)

        t_in = threading.Thread(target=_sock_to_proc, daemon=True)
        t_out = threading.Thread(target=_proc_to_sock, daemon=True)
        t_in.start()
        t_out.start()
        t_in.join()
        t_out.join()

        with contextlib.suppress(OSError):
            proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=1)
        with contextlib.suppress(OSError):
            conn.close()

        with self._lock:
            self._clients.discard(conn)
            self._procs.discard(proc)

    def close(self) -> None:
        self._stop.set()
        with contextlib.suppress(OSError):
            self._sock.close()
        with self._lock:
            clients = list(self._clients)
            procs = list(self._procs)
        for conn in clients:
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                conn.close()
        for proc in procs:
            with contextlib.suppress(OSError):
                proc.terminate()
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)

    def __enter__(self) -> OrcaTcpTunnel:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


# ---------------------------------------------------------------------------
# In-container Orca server lifecycle (probe, start, repo registration, stop)
# ---------------------------------------------------------------------------


def extract_port_from_endpoint(endpoint: str) -> int | None:
    """Extract the TCP port from a ``ws://127.0.0.1:<port>`` endpoint string."""
    try:
        parsed = urlparse(endpoint)
        return parsed.port
    except ValueError:
        return None


def rewrite_pairing_code_port(pairing_code: str, host_port: int) -> str:
    """Return *pairing_code* with its embedded loopback endpoint port updated to *host_port*.

    Only needed when reattaching to an already-running container server whose port is
    busy on the host so the host tunnel listens on a different localhost port.
    """
    parsed = urlparse(pairing_code)
    if parsed.scheme != "orca" or parsed.netloc != "pair":
        return pairing_code
    params = parse_qs(parsed.query, keep_blank_values=True)
    raw_codes = params.get("code")
    if not raw_codes:
        return pairing_code
    encoded = raw_codes[0]
    padded = encoded + "=" * (-len(encoded) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return pairing_code
    if not isinstance(payload, dict) or not isinstance(payload.get("endpoint"), str):
        return pairing_code

    ep = urlparse(payload["endpoint"])
    scheme = ep.scheme or "ws"
    host = ep.hostname or "127.0.0.1"
    payload["endpoint"] = f"{scheme}://{host}:{host_port}"
    new_b64 = (
        base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        .decode("ascii")
        .rstrip("=")
    )
    params["code"] = [new_b64]
    new_query = urlencode(params, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


def probe_running_server(ctx: ContainerExec) -> tuple[str, int] | None:
    """Check if ``orca-ide serve`` is already running inside the container.

    Returns ``(pairing_code, container_port)`` if reachable, or ``None``.
    """
    cmd = f'"{ORCA_IDE_BIN}" pair --address 127.0.0.1 --json'
    proc = _run_in_container(ctx, cmd, timeout=15)
    if proc is None or proc.returncode != 0:
        return None
    data = _parse_json_output(proc.stdout)
    if not data or not data.get("ok"):
        return None
    result = data.get("result")
    if not isinstance(result, dict):
        return None
    pairing_url = result.get("pairingUrl")
    endpoint = result.get("endpoint")
    if not isinstance(pairing_url, str) or not isinstance(endpoint, str):
        return None
    port = extract_port_from_endpoint(endpoint)
    if port is None:
        return None
    return (pairing_url, port)


def start_orca_server(
    ctx: ContainerExec,
    port: int,
    project_root: str,
    *,
    reclaim_stale_lock: bool = False,
) -> tuple[OrcaServerSession | None, int, str]:
    """Start ``orca-ide serve`` detached inside the container via ``--recipe-json``.

    Returns ``(session, returncode, error_detail)``.
    """
    q_root = shlex.quote(project_root)
    extra = " --reclaim-stale-lock --yes" if reclaim_stale_lock else ""
    cmd = (
        f'"{ORCA_IDE_BIN}" serve '
        f"--bind 127.0.0.1 --port {port} "
        f"--pairing-address 127.0.0.1 "
        f"--project-root {q_root} --recipe-json{extra}"
    )
    proc = _run_in_container(ctx, cmd, with_workdir=True, with_ssh=True, timeout=60)
    if proc is None:
        return (None, 1, "docker exec failed or timed out")

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        return (None, proc.returncode, detail)

    data = _parse_json_output(proc.stdout)
    pairing_code = data.get("pairingCode") if isinstance(data, dict) else None
    if not isinstance(pairing_code, str) or not pairing_code:
        return (None, 1, f"unexpected output from orca-ide serve: {proc.stdout.strip()}")

    return (
        OrcaServerSession(
            pairing_code=pairing_code,
            container_port=port,
            project_root=project_root,
            reused=False,
        ),
        0,
        "",
    )


def ensure_repo_registered(ctx: ContainerExec, project_root: str) -> None:
    """Register *project_root* in the in-container Orca server if not already present."""
    list_proc = _run_in_container(ctx, f'"{ORCA_IDE_BIN}" repo list --json', timeout=15)
    if list_proc is not None and list_proc.returncode == 0:
        data = _parse_json_output(list_proc.stdout)
        repos = (
            data.get("result", {}).get("repos", [])
            if isinstance(data, dict) and isinstance(data.get("result"), dict)
            else []
        )
        for repo in repos:
            if isinstance(repo, dict) and repo.get("path") == project_root:
                return

    q_root = shlex.quote(project_root)
    add_proc = _run_in_container(
        ctx,
        f'"{ORCA_IDE_BIN}" repo add --path {q_root} --json',
        timeout=15,
    )
    if add_proc is not None and add_proc.returncode == 0:
        return

    # Fall back to folder kind when the workspace is not a git repository.
    _run_in_container(
        ctx,
        f'"{ORCA_IDE_BIN}" repo add --path {q_root} --kind folder --json',
        timeout=15,
    )


def stop_orca_server(ctx: ContainerExec) -> int:
    """Stop any running ``orca-ide`` headless server inside *ctx*'s container."""
    script = """set -eu
cfg_dir="${ORCA_USER_DATA_PATH:-${XDG_CONFIG_HOME:-$HOME/.config}/orca}"
runtime_file="$cfg_dir/orca-runtime.json"
if [ ! -f "$runtime_file" ]; then
  echo "not_running"
  exit 0
fi
pid=$(sed -n 's/.*"pid"[[:space:]]*:[[:space:]]*\\([0-9][0-9]*\\).*/\\1/p' "$runtime_file" | head -n 1)
if [ -z "$pid" ]; then
  echo "not_running"
  exit 0
fi
if ! kill -0 "$pid" 2>/dev/null; then
  echo "not_running"
  exit 0
fi
kill -TERM "$pid" 2>/dev/null || true
i=0
while [ "$i" -lt 20 ]; do
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "stopped:$pid"
    exit 0
  fi
  sleep 0.2
  i=$((i + 1))
done
kill -KILL "$pid" 2>/dev/null || true
echo "killed:$pid"
"""
    proc = _run_in_container(ctx, script, timeout=15)
    if proc is None or proc.returncode != 0:
        detail = (proc.stderr if proc else "") or "docker exec failed"
        print(f"idc: failed to stop Orca server in container: {detail.strip()}", file=sys.stderr)
        return 1
    status = proc.stdout.strip()
    if status == "not_running":
        print("idc: no running Orca server found in container", file=sys.stderr)
    else:
        print(f"idc: stopped Orca server in container ({status})", file=sys.stderr)
    return 0


# ---------------------------------------------------------------------------
# Host Orca pairing
# ---------------------------------------------------------------------------


def pair_host_orca(orca_bin: str, env_name: str, pairing_code: str) -> bool:
    """Register or update the container Orca server in the host Orca app."""
    try:
        proc = subprocess.run(
            [
                orca_bin,
                "environment",
                "add",
                "--name",
                env_name,
                "--pairing-code",
                pairing_code,
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"idc: failed to pair with host Orca: {exc}", file=sys.stderr)
        return False

    if proc.returncode == 0:
        print(f"idc: paired with host Orca as '{env_name}'", file=sys.stderr)
        return True

    detail = (proc.stderr or proc.stdout).strip()
    print(f"idc: could not auto-pair with host Orca: {detail}", file=sys.stderr)
    print(f"idc: pairing link (paste in Orca → Settings → Remote Orca Servers): {pairing_code}", file=sys.stderr)
    return False


# ---------------------------------------------------------------------------
# Background tunnel daemon state & lifecycle
# ---------------------------------------------------------------------------


def get_orca_state_dir() -> Path:
    """Return the host cache directory storing background ``idc orca`` tunnel state."""
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg_cache) if xdg_cache else (Path.home() / ".cache")
    state_dir = base / "idc" / "orca"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        return state_dir
    except OSError:
        fallback = Path(tempfile.gettempdir()) / "idc-orca"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def state_file_for_container(container_id: str, *, state_dir: Path | None = None) -> Path:
    """Return the JSON state path for *container_id*'s background tunnel daemon."""
    root = state_dir if state_dir is not None else get_orca_state_dir()
    return root / f"{container_id[:12]}.json"


def log_file_for_container(container_id: str, *, state_dir: Path | None = None) -> Path:
    """Return the log file path for *container_id*'s background tunnel daemon."""
    root = state_dir if state_dir is not None else get_orca_state_dir()
    return root / f"{container_id[:12]}.log"


def read_tunnel_state(container_id: str, *, state_dir: Path | None = None) -> dict | None:
    """Read a persisted background tunnel state dict, or ``None`` if absent/invalid."""
    path = state_file_for_container(container_id, state_dir=state_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _port_accepts_tcp(port: int, *, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def is_tunnel_alive(state: dict | None) -> bool:
    """Return True if *state* describes a live tunnel process accepting local TCP."""
    if not isinstance(state, dict):
        return False
    pid = state.get("pid")
    host_port = state.get("host_port")
    if not isinstance(pid, int) or not isinstance(host_port, int):
        return False
    return _pid_is_alive(pid) and _port_accepts_tcp(host_port)


def stop_tunnel_daemon(container_id: str, *, state_dir: Path | None = None) -> bool:
    """Stop any background host TCP tunnel recorded for *container_id*.

    Returns True if a running tunnel process was stopped.
    """
    path = state_file_for_container(container_id, state_dir=state_dir)
    state = read_tunnel_state(container_id, state_dir=state_dir)
    stopped = False
    if state is not None:
        pid = state.get("pid")
        if isinstance(pid, int) and _pid_is_alive(pid):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and _pid_is_alive(pid):
                time.sleep(0.1)
            if _pid_is_alive(pid):
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
            stopped = True
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
    return stopped


def start_tunnel_daemon(
    ctx: ContainerExec,
    *,
    host_port: int | None,
    preferred_port: int | None,
    container_port: int | None,
    project_root: str,
    env_name: str,
    server_version: str | None = None,
    state_dir: Path | None = None,
) -> dict | None:
    """Spawn a detached background ``OrcaTcpTunnel`` process and wait until it is listening.

    If *container_port* is ``None``, the daemon uses its bound ``host_port`` as
    ``container_port`` so the caller can immediately launch ``orca-ide serve`` on
    that exact port with zero race window.
    """
    root = state_dir if state_dir is not None else get_orca_state_dir()
    state_path = state_file_for_container(ctx.container_id, state_dir=root)
    log_path = log_file_for_container(ctx.container_id, state_dir=root)
    with contextlib.suppress(OSError):
        state_path.unlink(missing_ok=True)

    argv: list[str] = [
        sys.executable,
        "-m",
        "indevcontainer.orca",
        "--_tunnel",
        "--container-id",
        ctx.container_id,
        "--state-file",
        str(state_path),
        "--project-root",
        project_root,
        "--repo-path",
        str(ctx.main_repo),
        "--env-name",
        env_name,
    ]
    if ctx.exec_user:
        argv.extend(["--exec-user", ctx.exec_user])
    if host_port is not None:
        argv.extend(["--host-port", str(host_port)])
    if preferred_port is not None:
        argv.extend(["--preferred-port", str(preferred_port)])
    if container_port is not None:
        argv.extend(["--container-port", str(container_port)])
    if server_version:
        argv.extend(["--server-version", server_version])

    # Redirect stdin/stdout to DEVNULL and stderr to a log file so the detached
    # daemon never holds parent stdout/stderr pipes open (critical for --recipe-json).
    try:
        log_fh = log_path.open("wb")
    except OSError as exc:
        print(f"idc: failed to open tunnel log {log_path}: {exc}", file=sys.stderr)
        return None

    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log_fh,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as exc:
        log_fh.close()
        print(f"idc: failed to spawn background tunnel daemon: {exc}", file=sys.stderr)
        return None
    finally:
        log_fh.close()

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        state = read_tunnel_state(ctx.container_id, state_dir=root)
        if state is not None and state.get("ready") is True and state.get("pid") == proc.pid:
            return state
        if proc.poll() is not None:
            err_tail = ""
            with contextlib.suppress(OSError):
                err_tail = log_path.read_text(encoding="utf-8", errors="replace").strip()
            print(
                f"idc: background tunnel daemon exited early (code {proc.returncode})"
                + (f": {err_tail}" if err_tail else ""),
                file=sys.stderr,
            )
            return None
        time.sleep(0.05)

    with contextlib.suppress(OSError):
        proc.terminate()
    print("idc: timed out waiting for background tunnel daemon to start", file=sys.stderr)
    return None


def _run_tunnel_daemon_entry(argv: list[str]) -> int:
    """Internal entrypoint run by detached ``python -m indevcontainer.orca --_tunnel``."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--_tunnel", action="store_true")
    parser.add_argument("--container-id", required=True)
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--repo-path", required=True)
    parser.add_argument("--env-name", required=True)
    parser.add_argument("--exec-user", default=None)
    parser.add_argument("--host-port", type=int, default=None)
    parser.add_argument("--preferred-port", type=int, default=None)
    parser.add_argument("--container-port", type=int, default=None)
    parser.add_argument("--server-version", default=None)
    args = parser.parse_args(argv)

    try:
        sock, actual_host_port = bind_local_port(
            args.host_port,
            preferred_port=args.preferred_port,
        )
    except OSError as exc:
        print(f"idc: tunnel failed to bind local port: {exc}", file=sys.stderr)
        return 1

    actual_container_port = (
        args.container_port if args.container_port is not None else actual_host_port
    )
    ctx = ContainerExec(
        container_id=args.container_id,
        exec_user=args.exec_user,
        workdir=args.project_root,
        ssh_sock=None,
        workspace_folder=args.project_root,
        devcontainer_cfg={},
        main_repo=Path(args.repo_path),
        rel_path=None,
    )

    state_path = Path(args.state_file)
    state_payload: dict[str, object] = {
        "pid": os.getpid(),
        "ready": True,
        "container_id": args.container_id,
        "host_port": actual_host_port,
        "container_port": actual_container_port,
        "project_root": args.project_root,
        "repo_path": args.repo_path,
        "env_name": args.env_name,
    }
    if args.server_version:
        state_payload["server_version"] = args.server_version

    shutdown = threading.Event()
    handled_sigs = [
        sig
        for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None))
        if sig is not None
    ]

    def _on_signal(_signum: int, _frame: object) -> None:
        shutdown.set()

    for sig in handled_sigs:
        signal.signal(sig, _on_signal)

    try:
        with OrcaTcpTunnel(sock, ctx, actual_container_port):
            tmp_path = state_path.with_suffix(".tmp")
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(state_payload))
            tmp_path.replace(state_path)
            while not shutdown.is_set():
                shutdown.wait(timeout=0.5)
    finally:
        # Remove our own state file if it still belongs to this PID.
        with contextlib.suppress(OSError, ValueError):
            if state_path.is_file():
                current = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(current, dict) and current.get("pid") == os.getpid():
                    state_path.unlink(missing_ok=True)
    return 0


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def _acquire_session_and_socket(
    ctx: ContainerExec,
    *,
    port: int | None,
    project_root: str,
) -> tuple[OrcaServerSession, socket.socket] | None:
    """Reuse a running container server or start a fresh one, returning ``(session, listen_sock)``."""
    existing = probe_running_server(ctx)
    if existing is not None:
        pairing_code, container_port = existing
        try:
            sock, host_port = bind_local_port(port, preferred_port=container_port)
        except OSError as exc:
            print(f"idc: could not bind host port {port}: {exc}", file=sys.stderr)
            return None
        if host_port != container_port:
            pairing_code = rewrite_pairing_code_port(pairing_code, host_port)
        return (
            OrcaServerSession(
                pairing_code=pairing_code,
                container_port=container_port,
                project_root=project_root,
                reused=True,
            ),
            sock,
        )

    preferred = preferred_port_for_repo(ctx.main_repo)
    try:
        sock, host_port = bind_local_port(port, preferred_port=preferred)
    except OSError as exc:
        print(f"idc: could not bind host port {port}: {exc}", file=sys.stderr)
        return None

    session, rc, err = start_orca_server(ctx, host_port, project_root)

    # Retry once reclaiming a stale lock if the previous container died uncleanly.
    if session is None and rc != 3 and "lock" in err.lower():
        session, rc, err = start_orca_server(
            ctx,
            host_port,
            project_root,
            reclaim_stale_lock=True,
        )

    # Race: another caller started the server concurrently (exit code 3).
    if session is None and rc == 3:
        sock.close()
        existing = probe_running_server(ctx)
        if existing is not None:
            pairing_code, container_port = existing
            try:
                sock, host_port = bind_local_port(port, preferred_port=container_port)
            except OSError as exc:
                print(f"idc: could not bind host port {port}: {exc}", file=sys.stderr)
                return None
            if host_port != container_port:
                pairing_code = rewrite_pairing_code_port(pairing_code, host_port)
            return (
                OrcaServerSession(
                    pairing_code=pairing_code,
                    container_port=container_port,
                    project_root=project_root,
                    reused=True,
                ),
                sock,
            )

    # If the deterministic port happened to be taken inside the container, retry on an ephemeral port.
    if session is None and port is None and ("eaddrinuse" in err.lower() or "in use" in err.lower()):
        sock.close()
        try:
            sock, host_port = bind_local_port(None, preferred_port=None)
        except OSError as exc:
            print(f"idc: could not bind ephemeral host port: {exc}", file=sys.stderr)
            return None
        session, rc, err = start_orca_server(ctx, host_port, project_root)

    if session is None:
        sock.close()
        print(f"idc: failed to start orca-ide serve in container: {err}", file=sys.stderr)
        return None

    return (session, sock)


def _acquire_detached_session(
    ctx: ContainerExec,
    *,
    port: int | None,
    project_root: str,
    env_name: str,
    server_version: str | None = None,
) -> tuple[OrcaServerSession, int, int] | None:
    """Ensure both in-container ``orca-ide serve`` and a detached host tunnel are running.

    Returns ``(session, host_port, daemon_pid)`` or ``None`` on failure.
    """
    existing_state = read_tunnel_state(ctx.container_id)
    existing_server = probe_running_server(ctx)

    # Fast path: both the container server and our detached host tunnel are already healthy.
    if (
        existing_server is not None
        and existing_state is not None
        and is_tunnel_alive(existing_state)
    ):
        pairing_code, container_port = existing_server
        tunnel_host_port = existing_state["host_port"]
        tunnel_container_port = existing_state.get("container_port")
        if tunnel_container_port == container_port and (port is None or port == tunnel_host_port):
            if tunnel_host_port != container_port:
                pairing_code = rewrite_pairing_code_port(pairing_code, tunnel_host_port)
            return (
                OrcaServerSession(
                    pairing_code=pairing_code,
                    container_port=container_port,
                    project_root=project_root,
                    reused=True,
                ),
                tunnel_host_port,
                existing_state["pid"],
            )

    # Replace any stale or mismatched host tunnel before starting a fresh one.
    if existing_state is not None:
        stop_tunnel_daemon(ctx.container_id)

    # Case A: container server already running; spawn host tunnel pointing at its port.
    if existing_server is not None:
        pairing_code, container_port = existing_server
        state = start_tunnel_daemon(
            ctx,
            host_port=port,
            preferred_port=container_port,
            container_port=container_port,
            project_root=project_root,
            env_name=env_name,
            server_version=server_version,
        )
        if state is None:
            return None
        host_port = int(state["host_port"])
        if host_port != container_port:
            pairing_code = rewrite_pairing_code_port(pairing_code, host_port)
        return (
            OrcaServerSession(
                pairing_code=pairing_code,
                container_port=container_port,
                project_root=project_root,
                reused=True,
            ),
            host_port,
            int(state["pid"]),
        )

    # Case B: no container server running yet; spawn daemon first so it owns the host port,
    # then launch orca-ide serve on that exact port.
    preferred = preferred_port_for_repo(ctx.main_repo)
    state = start_tunnel_daemon(
        ctx,
        host_port=port,
        preferred_port=preferred,
        container_port=None,
        project_root=project_root,
        env_name=env_name,
        server_version=server_version,
    )
    if state is None:
        return None
    host_port = int(state["host_port"])
    daemon_pid = int(state["pid"])

    session, rc, err = start_orca_server(ctx, host_port, project_root)
    if session is None and rc != 3 and "lock" in err.lower():
        session, rc, err = start_orca_server(
            ctx,
            host_port,
            project_root,
            reclaim_stale_lock=True,
        )

    if session is None and rc == 3:
        stop_tunnel_daemon(ctx.container_id)
        existing_server = probe_running_server(ctx)
        if existing_server is not None:
            pairing_code, container_port = existing_server
            state = start_tunnel_daemon(
                ctx,
                host_port=port,
                preferred_port=container_port,
                container_port=container_port,
                project_root=project_root,
                env_name=env_name,
                server_version=server_version,
            )
            if state is None:
                return None
            host_port = int(state["host_port"])
            if host_port != container_port:
                pairing_code = rewrite_pairing_code_port(pairing_code, host_port)
            return (
                OrcaServerSession(
                    pairing_code=pairing_code,
                    container_port=container_port,
                    project_root=project_root,
                    reused=True,
                ),
                host_port,
                int(state["pid"]),
            )

    if session is None and port is None and ("eaddrinuse" in err.lower() or "in use" in err.lower()):
        stop_tunnel_daemon(ctx.container_id)
        state = start_tunnel_daemon(
            ctx,
            host_port=None,
            preferred_port=None,
            container_port=None,
            project_root=project_root,
            env_name=env_name,
            server_version=server_version,
        )
        if state is None:
            return None
        host_port = int(state["host_port"])
        daemon_pid = int(state["pid"])
        session, rc, err = start_orca_server(ctx, host_port, project_root)

    if session is None:
        stop_tunnel_daemon(ctx.container_id)
        print(f"idc: failed to start orca-ide serve in container: {err}", file=sys.stderr)
        return None

    return (session, host_port, daemon_pid)


def _print_orca_status(ctx: ContainerExec) -> int:
    """Print status of the host tunnel and in-container Orca server for *ctx*."""
    short_cid = ctx.container_id[:12]
    state = read_tunnel_state(ctx.container_id)
    tunnel_up = is_tunnel_alive(state)
    server = probe_running_server(ctx)

    if tunnel_up and state is not None:
        print(
            f"idc: host tunnel running (pid {state['pid']}) on "
            f"127.0.0.1:{state['host_port']} -> container {short_cid}:127.0.0.1:{state['container_port']}",
            file=sys.stderr,
        )
    else:
        print(f"idc: host tunnel not running for container {short_cid}", file=sys.stderr)

    if server is not None:
        _code, container_port = server
        print(
            f"idc: container Orca server running on 127.0.0.1:{container_port}",
            file=sys.stderr,
        )
    else:
        print(f"idc: container Orca server not running in {short_cid}", file=sys.stderr)

    return 0 if (tunnel_up and server is not None) else 1


def _handle_pairing(
    host_orca: str | None,
    env_name: str,
    pairing_code: str,
    *,
    no_pair: bool,
) -> None:
    if no_pair:
        print(f"idc: pairing link: {pairing_code}", file=sys.stderr)
    elif host_orca is None:
        print(
            "idc: host `orca` CLI not found on PATH; paste this link in "
            "Orca → Settings → Remote Orca Servers:",
            file=sys.stderr,
        )
        print(f"idc: {pairing_code}", file=sys.stderr)
    else:
        pair_host_orca(host_orca, env_name, pairing_code)


# ---------------------------------------------------------------------------
# Per-repository launcher preference (~/.config/idc/orca.json)
# ---------------------------------------------------------------------------


def get_orca_config_path() -> Path:
    """Return the path to the shared ``idc orca`` preferences JSON file."""
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "idc" / "orca.json"


def resolve_repo_key(path: str | Path) -> Path:
    """Return the canonical main-repo path for *path* (resolving git worktrees)."""
    target = Path(path).resolve()
    worktree = resolve_worktree(target)
    return worktree[0].resolve() if worktree is not None else target


def _load_orca_config(config_path: Path) -> dict:
    if not config_path.is_file():
        return {}
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def get_launcher_preference(
    path: str | Path,
    *,
    config_path: Path | None = None,
) -> OrcaLauncher:
    """Return the saved launcher preference (``'cli'`` or ``'vscode'``) for *path*."""
    cfg_path = config_path if config_path is not None else get_orca_config_path()
    data = _load_orca_config(cfg_path)
    launchers = data.get("launchers")
    if not isinstance(launchers, dict):
        return "cli"
    repo_key = str(resolve_repo_key(path))
    value = launchers.get(repo_key)
    if value == "vscode":
        return "vscode"
    return "cli"


def set_launcher_preference(
    path: str | Path,
    launcher: OrcaLauncher,
    *,
    config_path: Path | None = None,
) -> Path:
    """Persist the launcher preference (``'cli'`` or ``'vscode'``) for *path*."""
    if launcher not in ORCA_LAUNCHERS:
        raise ValueError(f"unsupported launcher: {launcher!r}")
    cfg_path = config_path if config_path is not None else get_orca_config_path()
    data = _load_orca_config(cfg_path)
    launchers = data.get("launchers")
    if not isinstance(launchers, dict):
        launchers = {}
    repo_key = str(resolve_repo_key(path))
    launchers[repo_key] = launcher
    data["launchers"] = launchers
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cfg_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp_path.replace(cfg_path)
    return cfg_path


def _teardown_existing_for_rebuild(
    main_repo: Path,
    devcontainer_path: Path,
    *,
    remove_container: bool,
) -> bool:
    """Stop any active host tunnel for *main_repo*'s container before rebuilding.

    When *remove_container* is True (``launcher == 'vscode'``), also removes
    the existing Docker container via ``docker rm -f`` so VS Code recreates it
    from scratch.
    """
    lookup = find_container(str(main_repo), str(devcontainer_path))
    if lookup.state not in ("running", "stopped") or not lookup.id:
        return True
    cid = lookup.id
    if stop_tunnel_daemon(cid):
        print(f"idc: stopped background Orca tunnel for {cid[:12]}", file=sys.stderr)
    if remove_container:
        print(f"idc: removing existing container {cid[:12]} for rebuild...", file=sys.stderr)
        try:
            proc = subprocess.run(
                ["docker", "rm", "-f", cid],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"idc: failed to remove container {cid[:12]}: {exc}", file=sys.stderr)
            return False
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
            print(f"idc: failed to remove container {cid[:12]}: {detail}", file=sys.stderr)
            return False
    return True


def _ensure_container_up(
    path: str,
    *,
    launcher: OrcaLauncher,
    insiders: bool = False,
    rebuild: bool = False,
    no_cache: bool = False,
    wait_timeout: float = _DEFAULT_VSCODE_WAIT_TIMEOUT,
) -> bool:
    """Bring up the devcontainer for *path* using the selected *launcher*.

    * ``'cli'`` runs ``devcontainer up`` so host ``initializeCommand`` (e.g.
      local bridges), container build/start, and ``postStartCommand`` /
      ``postAttachCommand`` all execute cleanly without opening VS Code.
    * ``'vscode'`` launches VS Code via ``idc code`` and waits until the
      devcontainer is running.

    Returns ``True`` when the caller should proceed to ``prepare_container_exec``,
    or ``False`` if startup failed (after printing an error to stderr).
    """
    target = Path(path).resolve()
    worktree = resolve_worktree(target)
    main_repo = worktree[0] if worktree is not None else target
    devcontainer_path = find_devcontainer(main_repo)
    if devcontainer_path is None:
        # Let prepare_container_exec emit its standard missing-config diagnostic.
        return True

    effective_rebuild = rebuild or no_cache
    if effective_rebuild and not _teardown_existing_for_rebuild(
        main_repo,
        devcontainer_path,
        remove_container=(launcher == "vscode"),
    ):
        return False

    if launcher == "vscode":
        print(f"idc: launching VS Code for {main_repo}...", file=sys.stderr)
        try:
            run_code(str(target), insiders=insiders)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            if code != 0:
                print(f"idc: VS Code launch failed (exit {code})", file=sys.stderr)
                return False

        deadline = time.monotonic() + wait_timeout
        while True:
            lookup = find_container(str(main_repo), str(devcontainer_path))
            if lookup.state == "running":
                return True
            if lookup.state in ("docker_unavailable", "ambiguous"):
                # Let prepare_container_exec report the detailed docker error.
                return True
            if time.monotonic() >= deadline:
                print(
                    f"idc: timed out waiting for VS Code to start devcontainer for {main_repo}",
                    file=sys.stderr,
                )
                return False
            time.sleep(1.0)

    # Default: launcher == "cli" (`devcontainer up`)
    cli = devcontainer_cli.find_cli()
    if cli is None:
        if effective_rebuild:
            print(
                "idc: --rebuild requires the Dev Containers CLI (`devcontainer`), which is not installed",
                file=sys.stderr,
            )
            return False
        print(
            "idc: devcontainer CLI not found; falling back to docker start "
            "(initializeCommand/postStartCommand hooks will not run)",
            file=sys.stderr,
        )
        return True

    verb = "rebuilding" if effective_rebuild else "ensuring devcontainer is up for"
    print(f"idc: {verb} {main_repo} via {cli}...", file=sys.stderr)
    up_kwargs: dict[str, bool] = {}
    if effective_rebuild:
        up_kwargs["remove_existing"] = True
    if no_cache:
        up_kwargs["build_no_cache"] = True
    container_id, error_detail = devcontainer_cli.up(
        cli,
        main_repo,
        devcontainer_path,
        **up_kwargs,
    )
    if container_id is None:
        print(
            f"idc: devcontainer up failed: {error_detail}",
            file=sys.stderr,
        )
        return False
    return True


def _maybe_provision_fleet(ctx: ContainerExec, env_name: str) -> None:
    """Best-effort setup of the ``pir`` fleet relay CLI & Copilot skill inside *ctx*."""
    try:
        from indevcontainer.fleet import provision_fleet_for_orca

        provision_fleet_for_orca(ctx, env_name)
    except Exception:  # noqa: BLE001
        pass


def _is_repo_container_running(path: str) -> bool:
    """Return True if *path*'s devcontainer is already running."""
    target = Path(path).resolve()
    worktree = resolve_worktree(target)
    main_repo = worktree[0] if worktree is not None else target
    devcontainer_path = find_devcontainer(main_repo)
    if devcontainer_path is None:
        return False
    return find_container(str(main_repo), str(devcontainer_path)).state == "running"


def run_orca(
    path: str = ".",
    *,
    port: int | None = None,
    name: str | None = None,
    no_pair: bool = False,
    orca_version: str | None = None,
    upgrade: bool = False,
    stop: bool = False,
    foreground: bool = False,
    recipe_json: bool = False,
    status: bool = False,
    launcher: OrcaLauncher | None = None,
    set_launcher: OrcaLauncher | None = None,
    insiders: bool = False,
    rebuild: bool = False,
    no_cache: bool = False,
) -> int:
    """Install/start Orca's headless server in *path*'s devcontainer and bridge it to host."""
    if set_launcher is not None:
        repo_key = resolve_repo_key(path)
        set_launcher_preference(repo_key, set_launcher)
        print(
            f"idc: saved Orca launcher preference for {repo_key.name}: {set_launcher}",
            file=sys.stderr,
        )
        return 0

    starting = not (stop or status)
    skip_up_for_running_upgrade = (
        upgrade and not rebuild and not no_cache and _is_repo_container_running(path)
    )
    if starting and not skip_up_for_running_upgrade:
        effective_launcher: OrcaLauncher = (
            launcher if launcher is not None else get_launcher_preference(path)
        )
        if not _ensure_container_up(
            path,
            launcher=effective_launcher,
            insiders=insiders,
            rebuild=rebuild,
            no_cache=no_cache,
        ):
            return 1

    ctx = prepare_container_exec(
        path,
        require_tty=False,
        auto_start_stopped=starting,
    )
    if ctx is None:
        return 1

    if status:
        return _print_orca_status(ctx)

    if stop:
        tunnel_stopped = stop_tunnel_daemon(ctx.container_id)
        if tunnel_stopped:
            print("idc: stopped background Orca tunnel", file=sys.stderr)
        return stop_orca_server(ctx)

    host_orca = find_host_orca_cli()
    host_ver = get_host_orca_version(host_orca) if host_orca else None
    previous_ver = get_container_orca_version(ctx)

    installed = ensure_orca_server_installed(
        ctx,
        requested_version=orca_version,
        host_version=host_ver,
        upgrade=upgrade,
    )
    if installed is None:
        return 1

    # Restart any running container server & host tunnel when the binary was upgraded
    # so the live daemon runs the newly installed version.
    if upgrade or (previous_ver is not None and previous_ver != installed):
        stop_tunnel_daemon(ctx.container_id)
        stop_orca_server(ctx)

    project_root = ctx.workdir or ctx.workspace_folder
    env_name = name or ctx.main_repo.name
    short_cid = ctx.container_id[:12]

    # Default (and --recipe-json) runs the host TCP forwarder detached in the background
    # so no terminal stays occupied.
    if not foreground or recipe_json:
        acquired_detached = _acquire_detached_session(
            ctx,
            port=port,
            project_root=project_root,
            env_name=env_name,
            server_version=installed,
        )
        if acquired_detached is None:
            return 1
        session, host_port, daemon_pid = acquired_detached

        action = "reconnected to" if session.reused else "started"
        print(
            f"idc: {action} Orca server ({installed}) in container {short_cid} "
            f"for {project_root}",
            file=sys.stderr,
        )
        ensure_repo_registered(ctx, project_root)

        if recipe_json:
            payload = {
                "schemaVersion": 1,
                "pairingCode": session.pairing_code,
                "projectRoot": project_root,
            }
            print(json.dumps(payload, separators=(",", ":")))
            return 0

        _handle_pairing(host_orca, env_name, session.pairing_code, no_pair=no_pair)
        if host_orca is not None and not no_pair:
            _maybe_provision_fleet(ctx, env_name)
        print(
            f"idc: tunnel running in background (pid {daemon_pid}) on "
            f"127.0.0.1:{host_port} -> container {short_cid}:127.0.0.1:{session.container_port} "
            "(use `idc orca --stop` to stop)",
            file=sys.stderr,
        )
        return 0

    # Foreground mode (--foreground): stop any detached tunnel first so this process owns the port.
    if read_tunnel_state(ctx.container_id) is not None:
        stop_tunnel_daemon(ctx.container_id)

    acquired = _acquire_session_and_socket(ctx, port=port, project_root=project_root)
    if acquired is None:
        return 1
    session, sock = acquired

    action = "reconnected to" if session.reused else "started"
    print(
        f"idc: {action} Orca server ({installed}) in container {short_cid} "
        f"for {project_root}",
        file=sys.stderr,
    )

    with OrcaTcpTunnel(sock, ctx, session.container_port) as tunnel:
        ensure_repo_registered(ctx, project_root)
        _handle_pairing(host_orca, env_name, session.pairing_code, no_pair=no_pair)
        if host_orca is not None and not no_pair:
            _maybe_provision_fleet(ctx, env_name)

        print(
            f"idc: forwarding 127.0.0.1:{tunnel.host_port} -> "
            f"container {short_cid}:127.0.0.1:{session.container_port} "
            "(Press Ctrl+C to disconnect; `idc orca --stop` stops the container server)",
            file=sys.stderr,
        )

        shutdown = threading.Event()
        handled_sigs = [
            sig
            for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None))
            if sig is not None
        ]
        prev_handlers = {sig: signal.getsignal(sig) for sig in handled_sigs}

        def _on_signal(_signum: int, _frame: object) -> None:
            shutdown.set()

        try:
            for sig in handled_sigs:
                signal.signal(sig, _on_signal)
            while not shutdown.is_set():
                shutdown.wait(timeout=0.5)
        finally:
            for sig, handler in prev_handlers.items():
                signal.signal(sig, handler)  # type: ignore[arg-type]

    print("idc: Orca tunnel closed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    if "--_tunnel" in sys.argv[1:]:
        sys.exit(_run_tunnel_daemon_entry(sys.argv[1:]))
    sys.exit(2)
