"""idc shell: exec into a running devcontainer.

Locates the container by the Docker labels that ``devcontainers/cli`` sets
(``devcontainer.local_folder`` and ``devcontainer.config_file``), resolves a
shell using VS Code's settings priority chain, forwards the SSH agent socket
when available, then ``os.execvp``s into ``docker exec -it [...] <shell>``.
"""

from __future__ import annotations

import json
import os
import platform
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import json5

from indevcontainer import devcontainer_cli
from indevcontainer.core import find_devcontainer, get_workspace_folder, resolve_worktree
from indevcontainer.wsl import _wsl_to_windows_path, get_windows_vscode_settings_path, is_wsl

_ContainerState = Literal[
    "running", "stopped", "missing", "ambiguous", "docker_unavailable"
]


@dataclass(frozen=True, slots=True)
class ContainerLookup:
    """Result of looking up a devcontainer by its Docker labels."""

    state: _ContainerState
    id: str | None = None
    ids: tuple[str, ...] = ()
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedShell:
    """A shell resolved from a VS Code terminal profile."""

    path: str
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()


# ---------------------------------------------------------------------------
# JSONC loading
# ---------------------------------------------------------------------------


def _load_jsonc(path: Path) -> dict:
    """Load a JSONC file as a dict.

    Returns ``{}`` for missing files (silently), or for malformed / non-dict
    contents (with a stderr warning).
    """
    if not path.is_file():
        return {}
    try:
        text = path.read_text()
    except OSError as exc:
        print(f"idc: failed to read {path}: {exc}", file=sys.stderr)
        return {}
    if not text.strip():
        return {}
    try:
        parsed = json5.loads(text)
    except ValueError as exc:
        print(f"idc: failed to parse {path}: {exc}", file=sys.stderr)
        return {}
    if not isinstance(parsed, dict):
        print(
            f"idc: ignoring {path}: top-level value is not an object",
            file=sys.stderr,
        )
        return {}
    return parsed


# ---------------------------------------------------------------------------
# Container discovery
# ---------------------------------------------------------------------------


def _docker_ps(filters: list[str], *, all_states: bool = False) -> tuple[int, str, str]:
    """Run ``docker ps [-a] -q --filter ...`` and return (rc, stdout, stderr)."""
    argv = ["docker", "ps"]
    if all_states:
        argv.append("-a")
    argv.append("-q")
    for f in filters:
        argv.extend(["--filter", f])
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        return (-1, "", str(exc))
    except OSError as exc:
        return (-1, "", str(exc))
    return (proc.returncode, proc.stdout, proc.stderr)


def find_container(host_path: str, config_path: str) -> ContainerLookup:
    """Locate the devcontainer for a project.

    Tries ``devcontainer.local_folder`` + ``devcontainer.config_file`` first;
    falls back to the single-label query, then probes ``docker ps -a`` to
    detect a stopped-but-existing container. Distinguishes running, stopped,
    missing, ambiguous, and ``docker_unavailable`` states.

    On WSL, both ``host_path`` and ``config_path`` are converted to Windows
    paths before being used as label values, since VS Code on Windows stores
    the labels in Windows-path format.
    """
    if is_wsl():
        host_label_value = _wsl_to_windows_path(host_path)
        config_label_value = _wsl_to_windows_path(config_path)
    else:
        host_label_value = host_path
        config_label_value = config_path

    two_label = [
        f"label=devcontainer.local_folder={host_label_value}",
        f"label=devcontainer.config_file={config_label_value}",
    ]
    one_label = [f"label=devcontainer.local_folder={host_label_value}"]

    rc, out, err = _docker_ps(two_label)
    if rc != 0:
        return ContainerLookup(state="docker_unavailable", detail=err.strip() or None)
    ids = out.split()
    if len(ids) > 1:
        return ContainerLookup(state="ambiguous", ids=tuple(ids))
    if len(ids) == 1:
        return ContainerLookup(state="running", id=ids[0])

    # Fallback: single-label lookup (legacy containers, moved configs).
    rc, out, err = _docker_ps(one_label)
    if rc != 0:
        return ContainerLookup(state="docker_unavailable", detail=err.strip() or None)
    ids = out.split()
    if len(ids) > 1:
        return ContainerLookup(state="ambiguous", ids=tuple(ids))
    if len(ids) == 1:
        return ContainerLookup(state="running", id=ids[0])

    # Nothing running — check for a stopped container.
    rc, out, err = _docker_ps(one_label, all_states=True)
    if rc != 0:
        return ContainerLookup(state="docker_unavailable", detail=err.strip() or None)
    ids = out.split()
    if ids:
        # Could be 1 or many; report state=stopped either way.
        return ContainerLookup(state="stopped", id=ids[0], ids=tuple(ids))

    return ContainerLookup(state="missing")


# ---------------------------------------------------------------------------
# User-level VS Code settings
# ---------------------------------------------------------------------------


def get_user_settings_path(insiders: bool) -> Path | None:
    """Return the host user's VS Code ``settings.json`` path (or ``None``)."""
    code_dir = "Code - Insiders" if insiders else "Code"

    if is_wsl():
        return get_windows_vscode_settings_path(insiders)

    system = platform.system()
    if system == "Darwin":
        base = Path.home() / "Library" / "Application Support"
        return base / code_dir / "User" / "settings.json"
    if system == "Linux":
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
        return base / code_dir / "User" / "settings.json"
    return None


# ---------------------------------------------------------------------------
# Profile resolution
# ---------------------------------------------------------------------------


def _extract_profiles_layer(settings: dict) -> tuple[str | None, dict]:
    """Pull (defaultProfile.linux, profiles.linux) from a settings dict.

    Accepts both flat keys (``terminal.integrated.profiles.linux``) and the
    nested form (``terminal: {integrated: {profiles: {linux: ...}}}``).
    """
    default_name: str | None = None
    profiles: dict = {}

    flat_default = settings.get("terminal.integrated.defaultProfile.linux")
    if isinstance(flat_default, str):
        default_name = flat_default
    flat_profiles = settings.get("terminal.integrated.profiles.linux")
    if isinstance(flat_profiles, dict):
        profiles = flat_profiles

    nested = settings.get("terminal")
    if isinstance(nested, dict):
        integrated = nested.get("integrated")
        if isinstance(integrated, dict):
            n_default = integrated.get("defaultProfile")
            if isinstance(n_default, dict):
                v = n_default.get("linux")
                if isinstance(v, str):
                    default_name = v
            n_profiles = integrated.get("profiles")
            if isinstance(n_profiles, dict):
                v = n_profiles.get("linux")
                if isinstance(v, dict):
                    # Nested form fully replaces the flat form for this layer.
                    profiles = v
    return default_name, profiles


def _merge_profiles(layers: list[dict]) -> dict:
    """Deep-merge ``profiles.linux`` dicts across layers (lower → higher).

    A ``null`` value at any layer DELETES that profile entry from the merged
    dict (matches VS Code's documented mechanism for disabling built-ins).
    """
    merged: dict = {}
    for layer in layers:
        for name, value in layer.items():
            if value is None:
                merged.pop(name, None)
            else:
                merged[name] = value
    return merged


def _profile_to_resolved(
    profile: dict,
    *,
    warn_substitution: list[bool],
) -> ResolvedShell | None:
    """Convert a profile dict to a ResolvedShell, or None if unusable."""
    raw_path = profile.get("path")
    if isinstance(raw_path, list):
        raw_path = raw_path[0] if raw_path else None
    if not isinstance(raw_path, str) or not raw_path:
        return None

    raw_args = profile.get("args") or []
    args: list[str] = []
    if isinstance(raw_args, list):
        for a in raw_args:
            if isinstance(a, str):
                if "${" in a and not warn_substitution[0]:
                    print(
                        "idc: terminal profile contains ${...} substitution; "
                        "passing through unchanged (variable substitution is not "
                        "yet implemented)",
                        file=sys.stderr,
                    )
                    warn_substitution[0] = True
                args.append(a)

    raw_env = profile.get("env") or {}
    env_pairs: list[tuple[str, str]] = []
    if isinstance(raw_env, dict):
        for k, v in raw_env.items():
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            if "${" in v and not warn_substitution[0]:
                print(
                    "idc: terminal profile contains ${...} substitution; "
                    "passing through unchanged (variable substitution is not "
                    "yet implemented)",
                    file=sys.stderr,
                )
                warn_substitution[0] = True
            env_pairs.append((k, v))

    return ResolvedShell(path=raw_path, args=tuple(args), env=tuple(env_pairs))


def resolve_terminal_profile(
    workspace_root: Path,
    devcontainer_cfg: dict,
    insiders: bool,
) -> ResolvedShell | None:
    """Resolve a shell from VS Code settings, walking the priority chain.

    Order (lower → higher precedence): user → devcontainer remote → workspace.
    The merged ``profiles.linux`` is then used to look up the highest-scope
    ``defaultProfile.linux``. If that profile name is missing or unusable,
    falls through to lower-scope default names. Returns ``None`` if no scope
    yields a usable profile (caller should fall back to the login shell).
    """
    # Load layers. User scope is lowest precedence, workspace is highest.
    user_settings: dict = {}
    user_path = get_user_settings_path(insiders)
    if user_path is not None:
        user_settings = _load_jsonc(user_path)

    dc_customizations = devcontainer_cfg.get("customizations") or {}
    dc_vscode = (
        dc_customizations.get("vscode") if isinstance(dc_customizations, dict) else None
    )
    dc_settings: dict = {}
    if isinstance(dc_vscode, dict):
        s = dc_vscode.get("settings")
        if isinstance(s, dict):
            dc_settings = s

    workspace_settings = _load_jsonc(workspace_root / ".vscode" / "settings.json")

    # Extract per-layer (defaultProfile, profiles) tuples.
    layers_in_order = [user_settings, dc_settings, workspace_settings]
    layer_data = [_extract_profiles_layer(s) for s in layers_in_order]

    merged_profiles = _merge_profiles([profiles for _, profiles in layer_data])

    # Try defaultProfile.linux from highest scope down.
    warn_state = [False]
    for default_name, _ in reversed(layer_data):
        if not default_name:
            continue
        profile = merged_profiles.get(default_name)
        if not isinstance(profile, dict):
            # Strict resolution: never treat a profile name as an executable.
            continue
        resolved = _profile_to_resolved(profile, warn_substitution=warn_state)
        if resolved is not None:
            return resolved

    return None


# ---------------------------------------------------------------------------
# Login-shell detection
# ---------------------------------------------------------------------------


def _docker_exec_capture(container_id: str, argv: list[str]) -> subprocess.CompletedProcess:
    """Run ``docker exec <id> <argv>`` and capture output."""
    full = ["docker", "exec", container_id, *argv]
    return subprocess.run(full, capture_output=True, text=True, check=False)


def detect_login_shell(container_id: str, exec_user: str | None) -> str:
    """Detect the login shell for ``exec_user`` inside the container.

    If ``exec_user`` is None, probes ``id -un`` to discover the effective
    container user. Falls back through ``getent passwd`` → ``/bin/bash`` →
    ``/bin/sh``. Rejects ``nologin``/``false`` shells.
    """
    user = exec_user
    if user is None:
        proc = _docker_exec_capture(container_id, ["id", "-un"])
        if proc.returncode == 0:
            user = proc.stdout.strip() or None

    if user:
        proc = _docker_exec_capture(container_id, ["getent", "passwd", user])
        if proc.returncode == 0:
            line = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
            fields = line.split(":")
            if len(fields) >= 7:
                shell_path = fields[6].strip()
                if shell_path:
                    base = os.path.basename(shell_path)
                    if base not in ("nologin", "false"):
                        return shell_path

    # Fallback: probe /bin/bash, then /bin/sh.
    for candidate in ("/bin/bash", "/bin/sh"):
        proc = _docker_exec_capture(container_id, ["test", "-x", candidate])
        if proc.returncode == 0:
            return candidate

    # Last-ditch: return /bin/sh and let docker exec fail with a clear error.
    return "/bin/sh"


# ---------------------------------------------------------------------------
# SSH socket discovery
# ---------------------------------------------------------------------------


def find_ssh_socket(container_id: str) -> str | None:
    """Find the SSH agent socket path inside the container, or None."""
    # Step 1: inspect Config.Env for SSH_AUTH_SOCK.
    try:
        proc = subprocess.run(
            [
                "docker",
                "inspect",
                container_id,
                "--format",
                "{{json .Config.Env}}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        proc = None

    if proc is not None and proc.returncode == 0 and proc.stdout.strip():
        try:
            env_list = json.loads(proc.stdout.strip())
        except ValueError:
            env_list = None
        if isinstance(env_list, list):
            for entry in env_list:
                if isinstance(entry, str) and entry.startswith("SSH_AUTH_SOCK="):
                    value = entry.split("=", 1)[1]
                    if value:
                        return value

    # Step 2: probe /tmp/vscode-ssh-auth-*.sock (newest first).
    proc = _docker_exec_capture(
        container_id,
        ["sh", "-c", "ls -t /tmp/vscode-ssh-auth*.sock 2>/dev/null | head -1"],
    )
    candidate = proc.stdout.strip() if proc.returncode == 0 else ""
    if candidate:
        check = _docker_exec_capture(container_id, ["test", "-S", candidate])
        if check.returncode == 0:
            return candidate

    return None


# ---------------------------------------------------------------------------
# VS Code remote bridge discovery (host-browser passthrough + `code` shim)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VSCodeBridges:
    """VS Code remote-server bridges discovered inside a running container.

    These are the artefacts a *connected* VS Code window leaves in the
    container, mirroring how ``find_ssh_socket`` finds the SSH relay: they all
    exist only while VS Code is attached and disappear on disconnect.

    * ``ipc_sock`` → injected as ``VSCODE_IPC_HOOK_CLI``; the unix socket the
      ``code`` shim and the ``BROWSER`` helper talk to.
    * ``browser_helper`` → injected as ``BROWSER``; the ``helpers/browser-*.sh``
      script that forwards ``--openExternal <url>`` to the host browser.
    * ``remote_cli_dir`` → prepended to ``PATH`` so ``code`` resolves.
    """

    ipc_sock: str | None = None
    browser_helper: str | None = None
    remote_cli_dir: str | None = None


# One probe, three lines out. Resolves $HOME first (often unset under
# `docker exec -u`), then prints the newest *validated* IPC socket, browser
# helper, and remote-cli dir — an empty line for any bridge that's absent, so
# the three slots always parse positionally.
_VSCODE_BRIDGE_PROBE = (
    'h="${HOME:-$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6)}"\n'
    's=$(ls -t /tmp/vscode-ipc-*.sock 2>/dev/null | head -1); '
    '[ -S "$s" ] && echo "$s" || echo\n'
    'b=$(ls -t "$h"/.vscode-server*/bin/*/bin/helpers/browser-linux.sh '
    '"$h"/.vscode-server*/bin/*/bin/helpers/browser.sh 2>/dev/null | head -1); '
    '[ -x "$b" ] && echo "$b" || echo\n'
    'c=$(ls -td "$h"/.vscode-server*/bin/*/bin/remote-cli 2>/dev/null | head -1); '
    '[ -d "$c" ] && echo "$c" || echo\n'
)


def find_vscode_bridges(container_id: str, exec_user: str | None) -> VSCodeBridges:
    """Discover VS Code remote-server bridges inside a running container.

    Runs a single ``docker exec [-u <user>] sh -c`` probe (as the same user the
    real exec will use, so ``$HOME`` and the server install path resolve
    correctly). Every field is ``None`` unless a VS Code window is currently
    connected. Never raises — returns an empty :class:`VSCodeBridges` on any
    docker/parse failure.
    """
    argv = ["docker", "exec"]
    if exec_user:
        argv.extend(["-u", exec_user])
    argv.extend([container_id, "sh", "-c", _VSCODE_BRIDGE_PROBE])
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    except (FileNotFoundError, OSError):
        return VSCodeBridges()
    if proc.returncode != 0:
        return VSCodeBridges()

    lines = proc.stdout.splitlines()
    lines += [""] * (3 - len(lines))  # pad so missing trailing slots parse as ""
    ipc, browser, remote_cli = lines[0].strip(), lines[1].strip(), lines[2].strip()
    return VSCodeBridges(
        ipc_sock=ipc or None,
        browser_helper=browser or None,
        remote_cli_dir=remote_cli or None,
    )


# ---------------------------------------------------------------------------
# Working-directory probe
# ---------------------------------------------------------------------------


def probe_workdir(container_id: str, candidate: str, fallback: str) -> str | None:
    """Return the best-existing working dir, or ``None`` if neither exists."""
    proc = _docker_exec_capture(container_id, ["test", "-d", candidate])
    if proc.returncode == 0:
        return candidate
    if fallback and fallback != candidate:
        print(
            f"idc: working directory {candidate} not found in container; "
            f"falling back to {fallback}",
            file=sys.stderr,
        )
        proc = _docker_exec_capture(container_id, ["test", "-d", fallback])
        if proc.returncode == 0:
            return fallback
    return None


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _inspect_container_metadata(container_id: str) -> list[dict]:
    """Read and parse the ``devcontainer.metadata`` label from a container.

    devcontainers/cli writes the merged metadata layers (base image →
    features → devcontainer.json) onto this label as a JSON array (or, for
    older/custom images, a single JSON object). This is where ``remoteUser``
    lives when it comes from a base image like
    ``mcr.microsoft.com/devcontainers/javascript-node`` rather than the
    project's ``devcontainer.json``.

    Returns a list of metadata entry dicts (in source-array order). Returns
    ``[]`` on any failure: missing label, docker error, malformed JSON, or
    unexpected shape.
    """
    try:
        proc = subprocess.run(
            [
                "docker",
                "inspect",
                container_id,
                "--format",
                '{{ index .Config.Labels "devcontainer.metadata" }}',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except (FileNotFoundError, OSError):
        return []
    if proc.returncode != 0:
        return []
    raw = proc.stdout.strip()
    if not raw or raw == "<no value>":
        return []
    try:
        # The label is generated with JSON.stringify on the devcontainers/cli
        # side, so strict json is sufficient and more faithful than json5.
        data = json.loads(raw)
    except ValueError:
        return []
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return [e for e in data if isinstance(e, dict)]
    return []


def _resolve_exec_user(
    devcontainer_cfg: dict,
    metadata_entries: list[dict] | None = None,
) -> str | None:
    """Resolve the user to ``docker exec -u`` as.

    Mirrors devcontainers/cli's ``mergeConfiguration`` semantics: ``remoteUser``
    and ``containerUser`` are each resolved independently with "last entry
    wins" across the metadata layers, then ``remoteUser`` is preferred over
    ``containerUser`` (since ``remoteUser`` is what VS Code passes to
    ``docker exec -u``).

    The local ``devcontainer.json`` is appended as the highest-precedence
    layer. It is normally already present as the last metadata entry, but
    this defensive duplication ensures we still pick up an explicit
    ``remoteUser`` when the container predates the metadata label or the
    label was stripped.
    """
    layers: list[dict] = list(metadata_entries or [])
    layers.append(devcontainer_cfg or {})
    for key in ("remoteUser", "containerUser"):
        for entry in reversed(layers):
            v = entry.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return None


def _prompt_yes_no(question: str, *, default_yes: bool) -> bool:
    """Prompt the user with a yes/no question on stderr.

    Accepts ``y``/``yes`` (any case), declines on ``n``/``no``. An empty
    answer follows ``default_yes``. All other inputs decline. Decline
    paths print ``idc: aborted`` to stderr.
    """
    suffix = "[Y/n]" if default_yes else "[y/N]"
    sys.stderr.write(f"{question} {suffix} ")
    sys.stderr.flush()
    answer = sys.stdin.readline().strip().lower()
    if answer in ("y", "yes"):
        return True
    if answer == "" and default_yes:
        return True
    print("idc: aborted", file=sys.stderr)
    return False


def _prompt_start_stopped(container_id: str, host_path: str | Path) -> bool:
    """Prompt to start a stopped container and run ``docker start`` if accepted."""
    if not _prompt_yes_no(
        f"idc: devcontainer for {host_path} is stopped. Start it now?",
        default_yes=True,
    ):
        return False

    short_id = container_id[:12]
    print(f"idc: starting container {short_id}...", file=sys.stderr)
    try:
        proc = subprocess.run(
            ["docker", "start", container_id],
            capture_output=True,
            text=True,
            check=False,
        )
    except (FileNotFoundError, OSError) as exc:
        print(f"idc: failed to start container {short_id}: {exc}", file=sys.stderr)
        return False

    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()
        if not detail:
            detail = (proc.stdout or "").strip() or f"exit code {proc.returncode}"
        print(f"idc: failed to start container {short_id}: {detail}", file=sys.stderr)
        return False

    print("idc: container started", file=sys.stderr)
    return True


def _obtain_or_install_cli() -> Path | None:
    """Locate the devcontainer CLI, prompting to install if missing.

    Returns the absolute path to the CLI binary on success, or ``None`` if
    the CLI is not present and the user declined or the install failed
    (the caller should treat this as a hard failure with a clear hint).
    """
    cli = devcontainer_cli.find_cli()
    if cli is not None:
        return cli

    print(
        "idc: Dev Containers CLI is not installed (the CLI is what builds the "
        "devcontainer outside of VS Code).",
        file=sys.stderr,
    )
    if not _prompt_yes_no(
        f"idc: install the Dev Containers CLI now from "
        f"{devcontainer_cli.INSTALL_SCRIPT_URL}\n"
        f"       into {devcontainer_cli.DEFAULT_INSTALL_PREFIX} (no root needed)?",
        default_yes=False,
    ):
        print(
            f"hint: {devcontainer_cli.install_hint()}\n"
            "  alternatively, open the project in VS Code first to build the "
            "container, then re-run idc shell",
            file=sys.stderr,
        )
        return None

    installed = devcontainer_cli.install_cli()
    if installed is None:
        print(
            f"hint: {devcontainer_cli.install_hint()}",
            file=sys.stderr,
        )
        return None
    return installed


def _build_missing_container(main_repo: Path, devcontainer_path: Path) -> str | None:
    """Build & start a missing devcontainer via the Dev Containers CLI.

    Returns the new container id on success, or ``None`` after printing an
    error / hint on failure. Assumes the caller has already confirmed an
    interactive TTY and gotten user consent to build.
    """
    cli = _obtain_or_install_cli()
    if cli is None:
        return None

    print(
        f"idc: building devcontainer for {main_repo} via {cli}",
        file=sys.stderr,
    )
    container_id, error_log = devcontainer_cli.up(cli, main_repo, devcontainer_path)
    if container_id is None:
        print("idc: devcontainer build failed", file=sys.stderr)
        if error_log:
            print(error_log, file=sys.stderr)
        return None

    short = container_id[:12]
    print(f"idc: devcontainer built and started ({short})", file=sys.stderr)
    return container_id


@dataclass(frozen=True, slots=True)
class ContainerExec:
    """Everything ``docker exec`` needs to run something inside a devcontainer.

    Produced by :func:`prepare_container_exec` and consumed by both
    :func:`run_shell` and :func:`run_copilot`. Contains the resolved container
    id, the user to ``-u`` as, the working directory to ``-w`` into, the SSH
    agent socket to forward (or ``None``), and the parsed ``devcontainer.json``
    so callers can layer their own logic on top (e.g. terminal-profile
    resolution).

    ``vscode_ipc`` / ``browser_helper`` / ``remote_cli_dir`` carry the VS Code
    remote bridges (see :class:`VSCodeBridges`) used for host-browser
    passthrough and the ``code`` shim; all ``None`` unless VS Code is connected.
    """

    container_id: str
    exec_user: str | None
    workdir: str | None
    ssh_sock: str | None
    workspace_folder: str
    devcontainer_cfg: dict
    main_repo: Path
    rel_path: Path | None
    vscode_ipc: str | None = None
    browser_helper: str | None = None
    remote_cli_dir: str | None = None


def prepare_container_exec(
    path: str,
    *,
    require_tty: bool = True,
) -> ContainerExec | None:
    """Resolve everything ``docker exec`` needs for the devcontainer at *path*.

    Mirrors the container-discovery flow used by ``idc shell``: detects
    worktrees, locates ``devcontainer.json``, looks up the running container
    by its devcontainers/cli labels (auto-building or prompting to start
    when needed), then inspects the container for user, workdir, and an
    SSH agent socket.

    Returns ``None`` after printing a hint to stderr if any step fails —
    no devcontainer.json, docker unavailable, ambiguous match, missing
    container with no TTY to prompt the user, declined prompt, or build
    failure. Callers should propagate exit code ``1`` in that case.
    """
    target = Path(path).resolve()

    worktree = resolve_worktree(target)
    if worktree is not None:
        main_repo, rel_path = worktree
    else:
        main_repo = target
        rel_path = None

    devcontainer_path = find_devcontainer(main_repo)
    if devcontainer_path is None:
        print(
            f"idc: no devcontainer.json found for {main_repo}; "
            f"run `idc doctor` to diagnose",
            file=sys.stderr,
        )
        return None

    devcontainer_cfg = _load_jsonc(devcontainer_path)
    workspace_folder = get_workspace_folder(devcontainer_path, main_repo)

    lookup = find_container(str(main_repo), str(devcontainer_path))

    if lookup.state == "docker_unavailable":
        detail = lookup.detail or "unknown error"
        print(
            f"idc: docker CLI not available — is Docker Desktop running? "
            f"({detail})",
            file=sys.stderr,
        )
        return None

    if lookup.state == "ambiguous":
        ids = ", ".join(lookup.ids)
        print(
            f"idc: multiple devcontainers match {main_repo}: {ids} — "
            f"please remove duplicates with `docker rm`",
            file=sys.stderr,
        )
        return None

    is_interactive = sys.stdin.isatty() and sys.stdout.isatty()

    if lookup.state in ("stopped", "missing") and not is_interactive:
        if lookup.state == "stopped":
            print(
                f"idc: devcontainer for {main_repo} exists but is stopped — "
                "run interactively to be prompted to start it, or run "
                f"`idc code {path}` first",
                file=sys.stderr,
            )
        else:
            print(
                f"idc: no devcontainer is running for {main_repo} — "
                "run interactively to be prompted to build it, or run "
                f"`idc code {path}` first",
                file=sys.stderr,
            )
        return None

    if require_tty and not is_interactive:
        # state == "running" but no TTY — caller wanted an interactive exec.
        print(
            "idc: this command requires an interactive terminal",
            file=sys.stderr,
        )
        return None

    if lookup.state == "stopped":
        stopped_id = lookup.id
        if stopped_id is None:  # pragma: no cover - defensive
            print("idc: container lookup returned no id", file=sys.stderr)
            return None
        if not _prompt_start_stopped(stopped_id, main_repo):
            return None
        container_id: str = stopped_id
    elif lookup.state == "missing":
        if not _prompt_yes_no(
            f"idc: no devcontainer is running for {main_repo}. "
            f"Build & start it now?",
            default_yes=True,
        ):
            return None
        built = _build_missing_container(main_repo, devcontainer_path)
        if built is None:
            return None
        container_id = built
    else:
        # state == "running"
        running_id = lookup.id
        if running_id is None:  # pragma: no cover - defensive
            print("idc: container lookup returned no id", file=sys.stderr)
            return None
        container_id = running_id

    metadata_entries = _inspect_container_metadata(container_id)
    exec_user = _resolve_exec_user(devcontainer_cfg, metadata_entries)

    if "remoteEnv" in devcontainer_cfg:
        print(
            "idc: devcontainer remoteEnv is not applied to this exec yet; "
            "environment may differ from VS Code terminal",
            file=sys.stderr,
        )

    ssh_sock = find_ssh_socket(container_id)
    if ssh_sock is None:
        print(
            "idc: SSH agent socket not found in container — SSH key auth "
            "may not work (open in VS Code to enable forwarding)",
            file=sys.stderr,
        )

    bridges = find_vscode_bridges(container_id, exec_user)
    if bridges.ipc_sock is None:
        print(
            "idc: VS Code not connected — host-browser passthrough and the "
            "`code` command are unavailable (open the project in VS Code to "
            "enable)",
            file=sys.stderr,
        )

    if rel_path is not None:
        candidate_workdir = f"{workspace_folder}/{rel_path.as_posix()}"
    else:
        candidate_workdir = workspace_folder
    workdir = probe_workdir(container_id, candidate_workdir, workspace_folder)

    return ContainerExec(
        container_id=container_id,
        exec_user=exec_user,
        workdir=workdir,
        ssh_sock=ssh_sock,
        workspace_folder=workspace_folder,
        devcontainer_cfg=devcontainer_cfg,
        main_repo=main_repo,
        rel_path=rel_path,
        vscode_ipc=bridges.ipc_sock,
        browser_helper=bridges.browser_helper,
        remote_cli_dir=bridges.remote_cli_dir,
    )


# Browser-opener commands (besides `xdg-open`) that take a URL as their first
# argument; we alias them all to the same shim so tools that call any of them
# directly still reach the host browser.
_BROWSER_SHIM_ALIASES = (
    "x-www-browser gnome-open gnome-www-browser sensible-browser www-browser"
)


def _path_wrapper_argv(
    command: list[str],
    *,
    browser_helper: str | None,
    remote_cli_dir: str | None,
    clipboard_shims: bool = False,
    has_xauth: bool = False,
) -> list[str] | None:
    """Wrap *command* in ``sh -c`` to inject host bridges onto ``PATH``.

    A fresh ``docker exec`` doesn't inherit VS Code's terminal ``PATH``, so we
    prepend, in the container, at process start:

    * an ``xdg-open`` shim (plus common aliases) that ``exec``s the VS Code
      browser helper in reusable ``${TMPDIR:-/tmp}/.idc-openers-<uid>``;
    * ``wl-paste``, ``wl-copy``, ``xclip``, and ``.Xauthority`` in a fresh
      private ``0700`` per-session directory (``mktemp -d``) when
      ``clipboard_shims=True``, so secrets are never exposed via a predictable
      path and shims never leak into non-clipboard sessions; and
    * VS Code's ``remote-cli`` dir so ``code`` resolves (callers that don't
      want it — e.g. ``idc copilot`` — pass ``remote_cli_dir=None``).

    Returns the ``["sh", "-c", <script>]`` argv tail, or ``None`` when there's
    nothing to inject (so callers exec *command* directly). The wrapper is
    POSIX ``sh`` regardless of the target shell, so the ``PATH`` export works
    even when *command* is a shell with different syntax (fish/zsh).
    """
    prepends: list[str] = []
    setup = ""
    if browser_helper:
        helper_q = shlex.quote(browser_helper)
        # ${TMPDIR:-/tmp}/.idc-openers-<uid>: reusable browser-only shim dir.
        setup += (
            '__idc_d="${TMPDIR:-/tmp}/.idc-openers-$(id -u)"; '
            'mkdir -p "$__idc_d" && '
            "printf '#!/bin/sh\\nexec %s \"$@\"\\n' " + helper_q
            + ' > "$__idc_d/xdg-open" && '
            'chmod +x "$__idc_d/xdg-open" && '
            "for __a in " + _BROWSER_SHIM_ALIASES + "; do "
            'ln -sf xdg-open "$__idc_d/$__a"; done; '
        )
        prepends.append('"$__idc_d"')
    if clipboard_shims:
        from indevcontainer.clipboard import clipboard_shim_setup

        setup += clipboard_shim_setup(has_xauth=has_xauth)
        prepends.append('"$__idc_c"')
    if remote_cli_dir:
        prepends.append(shlex.quote(remote_cli_dir))
    if not prepends:
        return None
    path_expr = ":".join(prepends)
    inner = f"{setup}export PATH={path_expr}:$PATH; exec {shlex.join(command)}"
    return ["sh", "-c", inner]


def run_shell(path: str, *, insiders: bool, shell_override: str | None) -> int:
    """Open an interactive shell in the running devcontainer for ``path``.

    Returns an exit code suitable for ``sys.exit``. On success, replaces the
    process via ``os.execvp`` (or supervises ``docker exec`` while the host
    clipboard bridge is active).
    """
    from indevcontainer.clipboard import start_clipboard_bridge
    from indevcontainer.exec_cmd import forwarded_terminal_env, run_docker_with_bridge

    ctx = prepare_container_exec(path)
    if ctx is None:
        return 1

    # Resolve shell.
    if shell_override:
        resolved = ResolvedShell(path=shell_override)
    else:
        profile = resolve_terminal_profile(
            ctx.main_repo, ctx.devcontainer_cfg, insiders
        )
        if profile is not None:
            resolved = profile
        else:
            shell_path = detect_login_shell(ctx.container_id, ctx.exec_user)
            resolved = ResolvedShell(path=shell_path)

    interactive_tty = sys.stdin.isatty() and sys.stdout.isatty()
    bridge = start_clipboard_bridge(interactive_tty=interactive_tty)

    # Build argv.
    argv: list[str] = ["docker", "exec", "-it"]
    if ctx.exec_user:
        argv.extend(["-u", ctx.exec_user])
    if ctx.workdir:
        argv.extend(["-w", ctx.workdir])
    for k, v in forwarded_terminal_env(interactive_tty=True):
        argv.extend(["-e", f"{k}={v}"])
    if ctx.ssh_sock:
        argv.extend(["-e", f"SSH_AUTH_SOCK={ctx.ssh_sock}"])
    if ctx.vscode_ipc:
        argv.extend(["-e", f"VSCODE_IPC_HOOK_CLI={ctx.vscode_ipc}"])
    if ctx.browser_helper:
        argv.extend(["-e", f"BROWSER={ctx.browser_helper}"])
    if bridge is not None:
        for k, v in bridge.info.public_env_vars():
            argv.extend(["-e", f"{k}={v}"])
        # Pass secrets via name-only `-e VAR` so values stay out of host argv.
        for k in bridge.info.secret_env_vars():
            argv.extend(["-e", k])
    for k, v in resolved.env:
        argv.extend(["-e", f"{k}={v}"])
    argv.append(ctx.container_id)
    command = [resolved.path, *resolved.args]
    wrapper = _path_wrapper_argv(
        command,
        browser_helper=ctx.browser_helper,
        remote_cli_dir=ctx.remote_cli_dir,
        clipboard_shims=bridge is not None,
        has_xauth=bool(bridge.info.xauth_octal) if bridge is not None else False,
    )
    argv.extend(wrapper if wrapper is not None else command)

    if bridge is not None:
        return run_docker_with_bridge(argv, bridge)

    try:
        os.execvp("docker", argv)
    except OSError as exc:
        print(f"idc: failed to exec docker: {exc}", file=sys.stderr)
        return 127

    return 0  # only reached when os.execvp is mocked in tests
