"""``idc fleet`` / ``pir``: sandbox-safe cross-devcontainer agent messaging relay.

Runs a lightweight, loopback-only (``127.0.0.1``) HTTP daemon on the host,
protected by a per-boot 256-bit bearer token, that exposes strictly scoped
agent-chat operations across paired Orca devcontainer environments:

* ``GET  /health``       — liveness probe
* ``GET  /v1/agents``    — list paired devcontainer environments and open chats
* ``POST /v1/send``      — send a message to a peer agent chat (optional wait + reply)
* ``POST /v1/wait``      — wait for an async send's turn to settle
* ``GET  /v1/read``      — read recent messages from a peer agent chat

Containers reach the host loopback daemon via ``http://host.docker.internal:<port>``
using a zero-dependency ``pir`` CLI installed at ``/usr/local/bin/pir`` (or
``~/.local/bin/pir``) alongside a Copilot skill at
``~/.copilot/skills/pir-fleet/SKILL.md``.

Security boundary:
* Binds strictly to ``127.0.0.1`` (no LAN exposure).
* Never exposes host shell execution, terminal creation, or filesystem access.
* Excludes the host ``local`` Orca runtime by default; only paired remote
  devcontainer environments are addressable unless explicitly opted in with
  ``--allow-local``.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import contextlib
import hashlib
import hmac
import importlib.resources
import json
import os
import re
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from indevcontainer.orca import (
    find_host_orca_cli,
    get_orca_config_path,
    get_orca_state_dir,
    is_tunnel_alive,
    read_tunnel_state,
)
from indevcontainer.shell import ContainerExec, prepare_container_exec

DEFAULT_FLEET_PORT = 47461
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,256}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,256}$")
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_MAX_BODY_BYTES = 256 * 1024
_MAX_MESSAGE_CHARS = 16_384
_DEFAULT_WAIT_TIMEOUT = 120
_MAX_WAIT_TIMEOUT = 600
_TOKEN_PREFIX = "pir1"


# ---------------------------------------------------------------------------
# State file & daemon lifecycle helpers
# ---------------------------------------------------------------------------


def get_fleet_state_dir() -> Path:
    """Return the cache directory holding the host fleet relay state and log."""
    base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    state_dir = base / "idc" / "fleet"
    state_dir.mkdir(parents=True, exist_ok=True)
    return state_dir


def relay_state_path(*, state_dir: Path | None = None) -> Path:
    root = state_dir if state_dir is not None else get_fleet_state_dir()
    return root / "relay.json"


def relay_log_path(*, state_dir: Path | None = None) -> Path:
    root = state_dir if state_dir is not None else get_fleet_state_dir()
    return root / "relay.log"


def read_relay_state(*, state_dir: Path | None = None) -> dict[str, Any] | None:
    path = relay_state_path(state_dir=state_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def is_relay_alive(state: dict[str, Any] | None) -> bool:
    if not isinstance(state, dict):
        return False
    pid = state.get("pid")
    port = state.get("port")
    token = state.get("token")
    if not isinstance(pid, int) or pid <= 0:
        return False
    if not isinstance(port, int) or not (1 <= port <= 65535):
        return False
    if not isinstance(token, str) or not token:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def stop_fleet_relay(*, state_dir: Path | None = None) -> bool:
    """Terminate the running host fleet relay daemon if alive."""
    path = relay_state_path(state_dir=state_dir)
    state = read_relay_state(state_dir=state_dir)
    if state is None:
        return False
    pid = state.get("pid")
    stopped = False
    if isinstance(pid, int) and pid > 0:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(pid, signal.SIGTERM)
            stopped = True
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            except PermissionError:
                break
            except OSError:
                break
            time.sleep(0.05)
        else:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
    return stopped


def start_fleet_relay(
    *,
    port: int | None = None,
    allow_local: bool = False,
    state_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Spawn the detached host fleet relay daemon and wait until ready."""
    root = state_dir if state_dir is not None else get_fleet_state_dir()
    state_path = relay_state_path(state_dir=root)
    log_path = relay_log_path(state_dir=root)
    with contextlib.suppress(OSError):
        state_path.unlink(missing_ok=True)

    argv: list[str] = [
        sys.executable,
        "-m",
        "indevcontainer.fleet",
        "--_relay",
        "--state-file",
        str(state_path),
    ]
    if port is not None:
        argv.extend(["--port", str(port)])
    if allow_local:
        argv.append("--allow-local")

    try:
        log_fh = log_path.open("wb")
    except OSError as exc:
        print(f"idc: failed to open fleet relay log {log_path}: {exc}", file=sys.stderr)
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
        print(f"idc: failed to spawn fleet relay daemon: {exc}", file=sys.stderr)
        return None
    finally:
        log_fh.close()

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        state = read_relay_state(state_dir=root)
        if state is not None and state.get("ready") is True and state.get("pid") == proc.pid:
            return state
        if proc.poll() is not None:
            err_tail = ""
            with contextlib.suppress(OSError):
                err_tail = log_path.read_text(encoding="utf-8", errors="replace").strip()
            print(
                f"idc: fleet relay daemon exited early (code {proc.returncode})"
                + (f": {err_tail}" if err_tail else ""),
                file=sys.stderr,
            )
            return None
        time.sleep(0.05)

    with contextlib.suppress(OSError):
        proc.terminate()
    print("idc: timed out waiting for fleet relay daemon to start", file=sys.stderr)
    return None


def ensure_fleet_relay(
    *,
    port: int | None = None,
    allow_local: bool | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Return the live host fleet relay state, starting the daemon if needed."""
    state = read_relay_state(state_dir=state_dir)
    if is_relay_alive(state):
        assert state is not None
        port_matches = port is None or state.get("port") == port
        local_matches = allow_local is None or bool(state.get("allow_local")) == allow_local
        if port_matches and local_matches:
            return state
        stop_fleet_relay(state_dir=state_dir)
    elif state is not None:
        stop_fleet_relay(state_dir=state_dir)

    return start_fleet_relay(
        port=port,
        allow_local=bool(allow_local) if allow_local is not None else False,
        state_dir=state_dir,
    )


# ---------------------------------------------------------------------------
# Orca CLI wrappers (host-side, strictly scoped to agent chat operations)
# ---------------------------------------------------------------------------


def _run_orca_json(
    orca_bin: str,
    args: list[str],
    *,
    timeout: float = 30.0,
) -> tuple[int, dict[str, Any] | None, str]:
    try:
        proc = subprocess.run(
            [orca_bin, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (1, None, str(exc))

    data: dict[str, Any] | None = None
    text = (proc.stdout or "").strip()
    if text:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                data = parsed
        except ValueError:
            pass
    err = (proc.stderr or "").strip()
    if not err and data and not data.get("ok"):
        err_obj = data.get("error")
        if isinstance(err_obj, dict) and isinstance(err_obj.get("message"), str):
            err = err_obj["message"]
    return (proc.returncode, data, err)


def _normalize_session_id(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith("orca_session_id:"):
        return cleaned
    return f"orca_session_id:{cleaned}"


def _sanitize_sender(sender: str | None) -> str:
    if not sender:
        return "peer"
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", sender.strip()).strip("-")
    return cleaned[:64] or "peer"


def sanitize_terminal_message(text: str) -> str:
    """Strip ANSI/OSC escapes and control bytes and normalize newlines for TUI submission."""
    stripped = _ANSI_ESCAPE_RE.sub("", text)
    stripped = _CONTROL_CHARS_RE.sub("", stripped)
    # Collapse line breaks/tabs to single spaces so terminal paste submits one clean prompt.
    stripped = re.sub(r"[\r\n\t]+", " ", stripped)
    return stripped.strip()


def make_container_token(boot_secret: str, env_name: str) -> str:
    """Derive a per-container bearer token cryptographically bound to *env_name*."""
    env_b64 = base64.urlsafe_b64encode(env_name.encode()).decode("ascii").rstrip("=")
    sig = hmac.new(
        boot_secret.encode(),
        f"{_TOKEN_PREFIX}:{env_name}".encode(),
        hashlib.sha256,
    ).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{_TOKEN_PREFIX}.{env_b64}.{sig_b64}"


def verify_container_token(boot_secret: str, supplied: str) -> str | None:
    """Verify a per-container bearer token and return its bound ``env_name`` (or ``None``)."""
    parts = supplied.split(".")
    if len(parts) != 3 or parts[0] != _TOKEN_PREFIX:
        return None
    env_b64, _sig_b64 = parts[1], parts[2]
    if not env_b64 or not _sig_b64:
        return None
    try:
        padded = env_b64 + "=" * (-len(env_b64) % 4)
        env_name = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    if not env_name or len(env_name) > 128:
        return None
    expected = make_container_token(boot_secret, env_name)
    if not hmac.compare_digest(supplied, expected):
        return None
    return env_name


def _load_fleet_acls(config_path: Path | None = None) -> tuple[set[str], dict[str, set[str]]]:
    """Read optional ``fleet_deny`` and ``fleet_allow`` ACLs from ``~/.config/idc/orca.json``."""
    cfg_path = config_path if config_path is not None else get_orca_config_path()
    if not cfg_path.is_file():
        return (set(), {})
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (set(), {})
    if not isinstance(data, dict):
        return (set(), {})

    deny: set[str] = set()
    raw_deny = data.get("fleet_deny")
    if isinstance(raw_deny, list):
        deny = {item for item in raw_deny if isinstance(item, str) and item}

    allow: dict[str, set[str]] = {}
    raw_allow = data.get("fleet_allow")
    if isinstance(raw_allow, dict):
        for caller, targets in raw_allow.items():
            if isinstance(caller, str) and isinstance(targets, list):
                allow[caller] = {t for t in targets if isinstance(t, str) and t}
    return (deny, allow)


def _extract_last_assistant_message(entries: list[dict[str, Any]]) -> str | None:
    for entry in reversed(entries):
        if (
            isinstance(entry, dict)
            and entry.get("kind") == "message"
            and entry.get("role") == "assistant"
            and isinstance(entry.get("text"), str)
        ):
            return entry["text"]
    return None


class OrcaFleetService:
    """Strictly scoped Orca agent-messaging backend for the fleet relay."""

    def __init__(
        self,
        orca_bin: str,
        *,
        allow_local: bool = False,
        config_path: Path | None = None,
    ) -> None:
        self.orca_bin = orca_bin
        self.allow_local = allow_local
        self.config_path = config_path

    def _is_peer_permitted(
        self,
        target_env: str,
        caller_env: str | None,
        deny: set[str],
        allow: dict[str, set[str]],
    ) -> bool:
        if caller_env is None:
            return True
        if caller_env == target_env:
            return True
        if target_env in deny:
            return False
        if caller_env in allow:
            return target_env in allow[caller_env]
        if "*" in allow:
            return target_env in allow["*"]
        return True

    def list_allowed_environments(self, *, caller_env: str | None = None) -> list[str]:
        rc, data, _err = _run_orca_json(self.orca_bin, ["environment", "list", "--json"], timeout=10)
        names: list[str] = []
        if rc == 0 and data and data.get("ok"):
            envs = (data.get("result") or {}).get("environments") or []
            for env in envs:
                name = env.get("name") if isinstance(env, dict) else None
                if isinstance(name, str) and name and name != "local":
                    names.append(name)
        if self.allow_local:
            names.append("local")
        if caller_env is not None:
            deny, allow = _load_fleet_acls(self.config_path)
            names = [n for n in names if self._is_peer_permitted(n, caller_env, deny, allow)]
        return names

    def _validate_env(self, env_name: str, *, caller_env: str | None = None) -> str:
        all_known = self.list_allowed_environments(caller_env=None)
        if env_name == "local" and not self.allow_local:
            raise PermissionError(
                "Targeting 'local' (host macOS) is disabled by default; "
                "restart the host relay with `idc fleet start --allow-local` to opt in."
            )
        if env_name not in all_known:
            visible = self.list_allowed_environments(caller_env=caller_env)
            raise LookupError(
                f"Unknown or unavailable environment {env_name!r}. "
                f"Available environments: {', '.join(visible) or '(none)'}"
            )
        if caller_env is not None:
            deny, allow = _load_fleet_acls(self.config_path)
            if not self._is_peer_permitted(env_name, caller_env, deny, allow):
                raise PermissionError(
                    f"Peer '{caller_env}' is not permitted to access environment '{env_name}'."
                )
        return env_name

    def _list_agents_in_env(self, env_name: str) -> tuple[list[dict[str, Any]], str | None]:
        rc, data, err = _run_orca_json(
            self.orca_bin,
            ["--environment", env_name, "agent", "list", "--json"],
            timeout=8,
        )
        if rc != 0 or not data or not data.get("ok"):
            return ([], err or "unreachable")
        raw_agents = (data.get("result") or {}).get("agents") or []
        out: list[dict[str, Any]] = []
        for item in raw_agents:
            if not isinstance(item, dict):
                continue
            sid = item.get("orcaSessionId")
            if not isinstance(sid, str) or not sid:
                continue
            out.append(
                {
                    "env": env_name,
                    "sessionId": _normalize_session_id(sid),
                    "terminalHandle": item.get("terminalHandle"),
                    "agent": item.get("agent"),
                    "kind": item.get("kind"),
                    "state": item.get("state") or item.get("mainAgentState"),
                    "title": item.get("title"),
                    "repo": item.get("repo"),
                    "workspace": item.get("workspace"),
                    "updatedAt": item.get("updatedAt"),
                    "lastMessage": (item.get("lastAssistantMessage") or "")[:240],
                }
            )
        return (out, None)

    def list_agents(
        self,
        env_filter: str | None = None,
        *,
        caller_env: str | None = None,
    ) -> dict[str, Any]:
        envs = (
            [self._validate_env(env_filter, caller_env=caller_env)]
            if env_filter
            else self.list_allowed_environments(caller_env=caller_env)
        )

        agents: list[dict[str, Any]] = []
        unreachable: list[dict[str, str]] = []
        if envs:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(envs))) as pool:
                futures = {pool.submit(self._list_agents_in_env, e): e for e in envs}
                for fut in concurrent.futures.as_completed(futures):
                    env_name = futures[fut]
                    rows, err = fut.result()
                    if err is not None:
                        unreachable.append({"env": env_name, "error": err})
                    else:
                        agents.extend(rows)

        agents.sort(key=lambda a: (a.get("env") or "", -(a.get("updatedAt") or 0)))
        return {
            "ok": True,
            "environments": envs,
            "agents": agents,
            "unreachable": unreachable,
        }

    def _pick_agent(
        self,
        env_name: str,
        session_id: str | None = None,
    ) -> dict[str, Any] | None:
        rows, err = self._list_agents_in_env(env_name)
        if err is not None or not rows:
            return None
        if session_id:
            norm = _normalize_session_id(session_id)
            for row in rows:
                if row.get("sessionId") == norm or row.get("terminalHandle") == session_id:
                    return row
            return None
        rows.sort(key=lambda r: -(r.get("updatedAt") or 0))
        return rows[0]

    def _pick_chat_session(self, env_name: str) -> str | None:
        picked = self._pick_agent(env_name)
        return str(picked["sessionId"]) if picked else None

    def _launch_chat(self, env_name: str, prompt: str) -> tuple[str | None, str | None]:
        # Discover the repo worktree path inside the target environment first.
        rc_wt, wt_data, _ = _run_orca_json(
            self.orca_bin,
            ["--environment", env_name, "worktree", "list", "--json"],
            timeout=10,
        )
        worktree_args: list[str] = []
        if rc_wt == 0 and wt_data and wt_data.get("ok"):
            wts = (wt_data.get("result") or {}).get("worktrees") or []
            if wts and isinstance(wts[0], dict) and isinstance(wts[0].get("path"), str):
                worktree_args = ["--worktree", f"path:{wts[0]['path']}"]

        rc, data, err = _run_orca_json(
            self.orca_bin,
            [
                "--environment",
                env_name,
                "agent",
                "launch",
                "--agent",
                "copilot",
                "--surface",
                "chat",
                *worktree_args,
                "--prompt",
                prompt,
                "--json",
            ],
            timeout=30,
        )
        if rc != 0 or not data or not data.get("ok"):
            return (None, err or "failed to launch chat agent")
        outcome = (data.get("result") or {}).get("outcome") or {}
        sid = outcome.get("orcaSessionId") or outcome.get("sessionId")
        if isinstance(sid, str) and sid:
            return (_normalize_session_id(sid), None)
        # Fallback: pick newest chat session from agent list
        return (self._pick_chat_session(env_name), None)

    def read_agent(
        self,
        env_name: str,
        session_id: str | None = None,
        *,
        limit: int = 10,
        caller_env: str | None = None,
    ) -> dict[str, Any]:
        env = self._validate_env(env_name, caller_env=caller_env)
        resolved_sid = session_id
        if resolved_sid:
            if not _SESSION_ID_RE.match(resolved_sid):
                raise ValueError("Invalid sessionId format")
            resolved_sid = _normalize_session_id(resolved_sid)
        else:
            resolved_sid = self._pick_chat_session(env)
            if not resolved_sid:
                raise LookupError(f"No open chat agent found in environment {env!r}")

        bounded_limit = max(1, min(int(limit), 50))
        rc, data, err = _run_orca_json(
            self.orca_bin,
            [
                "--environment",
                env,
                "agent",
                "read",
                resolved_sid,
                "--limit",
                str(bounded_limit),
                "--json",
            ],
            timeout=15,
        )
        if rc != 0 or not data or not data.get("ok"):
            raise RuntimeError(err or "orca agent read failed")
        result = data.get("result") or {}
        raw_entries = result.get("entries") or []
        messages = [
            {"role": e.get("role"), "text": e.get("text")}
            for e in raw_entries
            if isinstance(e, dict)
            and e.get("kind") == "message"
            and isinstance(e.get("text"), str)
        ]
        return {
            "ok": True,
            "env": env,
            "sessionId": resolved_sid,
            "state": result.get("state"),
            "messages": messages,
            "lastReply": _extract_last_assistant_message(raw_entries),
        }

    def wait_request(
        self,
        env_name: str,
        request_id: str,
        *,
        timeout: int = _DEFAULT_WAIT_TIMEOUT,
        caller_env: str | None = None,
    ) -> dict[str, Any]:
        env = self._validate_env(env_name, caller_env=caller_env)
        if not _REQUEST_ID_RE.match(request_id):
            raise ValueError("Invalid requestId format")
        bounded_timeout = max(1, min(int(timeout), _MAX_WAIT_TIMEOUT))
        rc, data, err = _run_orca_json(
            self.orca_bin,
            [
                "--environment",
                env,
                "agent",
                "wait",
                request_id,
                "--timeout",
                str(bounded_timeout),
                "--json",
            ],
            timeout=bounded_timeout + 15,
        )
        if not data or not data.get("ok"):
            raise RuntimeError(err or f"orca agent wait failed (exit {rc})")
        result = data.get("result") or {}
        return {
            "ok": True,
            "env": env,
            "requestId": request_id,
            "status": result.get("status"),
            "outcome": result.get("outcome"),
            "stage": result.get("stage"),
            "blockedOn": result.get("blockedOn"),
            "orcaSessionId": result.get("orcaSessionId"),
        }

    def send_message(
        self,
        env_name: str,
        message: str,
        *,
        session_id: str | None = None,
        sender: str | None = None,
        caller_env: str | None = None,
        now: bool = False,
        wait: bool = True,
        timeout: int = _DEFAULT_WAIT_TIMEOUT,
        launch_if_none: bool = False,
    ) -> dict[str, Any]:
        env = self._validate_env(env_name, caller_env=caller_env)
        body = message.strip()
        if not body:
            raise ValueError("Message cannot be empty")
        if len(body) > _MAX_MESSAGE_CHARS:
            raise ValueError(f"Message exceeds maximum length of {_MAX_MESSAGE_CHARS} characters")
        effective_sender = caller_env if caller_env is not None else sender
        tag = _sanitize_sender(effective_sender)
        prefixed = f"[from {tag}] {body}"

        resolved_sid = session_id
        target_agent: dict[str, Any] | None = None
        if resolved_sid:
            if not _SESSION_ID_RE.match(resolved_sid):
                raise ValueError("Invalid sessionId format")
            target_agent = self._pick_agent(env, resolved_sid)
            resolved_sid = (
                str(target_agent["sessionId"])
                if target_agent is not None
                else _normalize_session_id(resolved_sid)
            )
        else:
            target_agent = self._pick_agent(env)
            if target_agent is not None:
                resolved_sid = str(target_agent["sessionId"])
            else:
                if not launch_if_none:
                    raise LookupError(
                        f"No open agent found in {env!r}. Open a chat/terminal agent there or pass --launch."
                    )
                launched_sid, launch_err = self._launch_chat(env, prefixed)
                if not launched_sid:
                    raise RuntimeError(launch_err or f"Could not launch chat agent in {env!r}")
                reply: str | None = None
                if wait:
                    deadline = time.monotonic() + max(5, min(int(timeout), _MAX_WAIT_TIMEOUT))
                    while time.monotonic() < deadline:
                        try:
                            read_res = self.read_agent(env, launched_sid, limit=6)
                            if read_res.get("state") == "done" and read_res.get("lastReply"):
                                reply = read_res["lastReply"]
                                break
                        except RuntimeError:
                            pass
                        time.sleep(1.5)
                return {
                    "ok": True,
                    "env": env,
                    "sessionId": launched_sid,
                    "launched": True,
                    "waitStatus": "done" if reply is not None else ("timed_out" if wait else "sent"),
                    "reply": reply,
                }

        # Terminal-backed agents (e.g. Copilot CLI in TUI mode) accept input via
        # `orca terminal send --terminal <handle> --text ... --enter --wait-submit`.
        if target_agent is not None and target_agent.get("kind") == "terminal":
            if now:
                raise PermissionError("Interrupting a peer terminal agent (--now) is not permitted.")
            term_handle = target_agent.get("terminalHandle")
            if not isinstance(term_handle, str) or not term_handle:
                raise RuntimeError(f"Terminal agent {resolved_sid} has no live terminalHandle")
            safe_body = sanitize_terminal_message(body)
            if not safe_body:
                raise ValueError("Message contains no printable text after control-character sanitization")
            term_prefixed = f"[from {tag}] {safe_body}"
            baseline_updated = target_agent.get("updatedAt") or 0
            baseline_reply: str | None = None
            with contextlib.suppress(RuntimeError, LookupError):
                baseline_reply = self.read_agent(env, resolved_sid, limit=4).get("lastReply")

            cmd = [
                "--environment",
                env,
                "terminal",
                "send",
                "--terminal",
                term_handle,
                "--text",
                term_prefixed,
                "--enter",
                "--wait-submit",
                "10",
                "--json",
            ]
            rc, data, err = _run_orca_json(self.orca_bin, cmd, timeout=30)
            if rc != 0 or not data or not data.get("ok"):
                raise RuntimeError(err or "orca terminal send failed")

            out_term: dict[str, Any] = {
                "ok": True,
                "env": env,
                "sessionId": resolved_sid,
                "terminalHandle": term_handle,
                "kind": "terminal",
                "delivery": "terminal_submitted",
            }
            if wait:
                deadline = time.monotonic() + max(5, min(int(timeout), _MAX_WAIT_TIMEOUT))
                saw_working = False
                while time.monotonic() < deadline:
                    time.sleep(1.5)
                    current = self._pick_agent(env, resolved_sid)
                    if current is None:
                        continue
                    cur_state = current.get("state")
                    cur_updated = current.get("updatedAt") or 0
                    if cur_state == "working":
                        saw_working = True
                        continue
                    if cur_state == "permission":
                        out_term["waitStatus"] = "timed_out"
                        out_term["blockedOn"] = "permission"
                        return out_term
                    if cur_state == "done" and (saw_working or cur_updated > baseline_updated):
                        with contextlib.suppress(RuntimeError, LookupError):
                            latest_reply = self.read_agent(env, resolved_sid, limit=6).get("lastReply")
                            if latest_reply and latest_reply != baseline_reply:
                                out_term["waitStatus"] = "done"
                                out_term["outcome"] = "success"
                                out_term["reply"] = latest_reply
                                return out_term
                            if saw_working and latest_reply:
                                out_term["waitStatus"] = "done"
                                out_term["outcome"] = "success"
                                out_term["reply"] = latest_reply
                                return out_term
                out_term["waitStatus"] = "timed_out"
            return out_term

        cmd = ["--environment", env, "agent", "send", resolved_sid, prefixed, "--json"]
        if now:
            cmd.append("--now")
        rc, data, err = _run_orca_json(self.orca_bin, cmd, timeout=30)
        if rc != 0 or not data or not data.get("ok"):
            raise RuntimeError(err or "orca agent send failed")

        result = data.get("result") or {}
        receipt = result.get("receipt") or {}
        request_id = receipt.get("requestId")
        out: dict[str, Any] = {
            "ok": True,
            "env": env,
            "sessionId": resolved_sid,
            "requestId": request_id,
            "delivery": receipt.get("delivery"),
        }

        if wait and isinstance(request_id, str) and request_id:
            wait_res = self.wait_request(env, request_id, timeout=timeout)
            out["waitStatus"] = wait_res.get("status")
            out["outcome"] = wait_res.get("outcome")
            if wait_res.get("status") == "done" and wait_res.get("outcome") == "success":
                with contextlib.suppress(RuntimeError, LookupError):
                    read_res = self.read_agent(env, resolved_sid, limit=8)
                    out["reply"] = read_res.get("lastReply")
            elif wait_res.get("blockedOn"):
                out["blockedOn"] = wait_res.get("blockedOn")
        return out


# ---------------------------------------------------------------------------
# HTTP server (loopback only + bearer token)
# ---------------------------------------------------------------------------


def build_fleet_server(
    service: OrcaFleetService,
    boot_secret: str,
    *,
    port: int | None = None,
) -> ThreadingHTTPServer:
    """Create a loopback-only ``ThreadingHTTPServer`` serving the fleet relay API."""

    class FleetHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            # Keep daemon logs quiet on routine requests.
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = (json.dumps(payload) + "\n").encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _authenticate(self) -> str | None:
            header = self.headers.get("Authorization", "")
            prefix = "Bearer "
            if not header.startswith(prefix):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
                return None
            supplied = header[len(prefix) :].strip()
            caller_env = verify_container_token(boot_secret, supplied)
            if caller_env is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
                return None
            return caller_env

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length") from exc
            if length < 0 or length > _MAX_BODY_BYTES:
                raise ValueError("Request body too large")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("Expected JSON object")
            return parsed

        def _handle_error(self, exc: Exception) -> None:
            if isinstance(exc, PermissionError):
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
            elif isinstance(exc, LookupError):
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
            elif isinstance(exc, ValueError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            else:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "pid": os.getpid()})
                return
            caller_env = self._authenticate()
            if caller_env is None:
                return
            query = parse_qs(parsed.query)
            try:
                if parsed.path == "/v1/agents":
                    env_filter = (query.get("env") or [None])[0]
                    self._send_json(
                        HTTPStatus.OK,
                        service.list_agents(env_filter, caller_env=caller_env),
                    )
                    return
                if parsed.path == "/v1/read":
                    env_name = (query.get("env") or [""])[0]
                    if not env_name:
                        raise ValueError("Missing required query parameter: env")
                    sid = (query.get("sessionId") or [None])[0]
                    raw_limit = (query.get("limit") or ["10"])[0]
                    try:
                        limit = int(raw_limit)
                    except ValueError as exc:
                        raise ValueError("limit must be an integer") from exc
                    self._send_json(
                        HTTPStatus.OK,
                        service.read_agent(env_name, sid, limit=limit, caller_env=caller_env),
                    )
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            except Exception as exc:  # noqa: BLE001
                self._handle_error(exc)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            caller_env = self._authenticate()
            if caller_env is None:
                return
            try:
                body = self._read_json_body()
                if parsed.path == "/v1/send":
                    env_name = body.get("env")
                    message = body.get("message")
                    if not isinstance(env_name, str) or not env_name:
                        raise ValueError("Missing required field: env")
                    if not isinstance(message, str) or not message.strip():
                        raise ValueError("Missing required field: message")
                    # Always derive sender from the authenticated per-container token;
                    # ignore any client-supplied `from` to prevent sender spoofing.
                    res = service.send_message(
                        env_name,
                        message,
                        session_id=body.get("sessionId")
                        if isinstance(body.get("sessionId"), str)
                        else None,
                        caller_env=caller_env,
                        now=bool(body.get("now", False)),
                        wait=bool(body.get("wait", True)),
                        timeout=int(body.get("timeout", _DEFAULT_WAIT_TIMEOUT)),
                        launch_if_none=bool(body.get("launchIfNone", False)),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return
                if parsed.path == "/v1/wait":
                    env_name = body.get("env")
                    req_id = body.get("requestId")
                    if not isinstance(env_name, str) or not env_name:
                        raise ValueError("Missing required field: env")
                    if not isinstance(req_id, str) or not req_id:
                        raise ValueError("Missing required field: requestId")
                    res = service.wait_request(
                        env_name,
                        req_id,
                        timeout=int(body.get("timeout", _DEFAULT_WAIT_TIMEOUT)),
                        caller_env=caller_env,
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            except Exception as exc:  # noqa: BLE001
                self._handle_error(exc)

    class LoopbackThreadingServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    if port is not None:
        return LoopbackThreadingServer(("127.0.0.1", port), FleetHandler)
    try:
        return LoopbackThreadingServer(("127.0.0.1", DEFAULT_FLEET_PORT), FleetHandler)
    except OSError:
        return LoopbackThreadingServer(("127.0.0.1", 0), FleetHandler)


def _run_relay_daemon_entry(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--_relay", action="store_true")
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--allow-local", action="store_true")
    args = parser.parse_args(argv)

    orca_bin = find_host_orca_cli()
    if orca_bin is None:
        print("idc: host `orca` CLI not found; cannot start fleet relay", file=sys.stderr)
        return 1

    token = secrets.token_urlsafe(32)
    service = OrcaFleetService(orca_bin, allow_local=args.allow_local)
    try:
        server = build_fleet_server(service, token, port=args.port)
    except OSError as exc:
        print(f"idc: fleet relay failed to bind loopback port: {exc}", file=sys.stderr)
        return 1

    bound_port = int(server.server_address[1])
    state_path = Path(args.state_file)
    state_payload = {
        "pid": os.getpid(),
        "ready": True,
        "host": "127.0.0.1",
        "port": bound_port,
        "token": token,
        "allow_local": bool(args.allow_local),
    }

    stop_event = threading.Event()

    def _on_signal(_signum: int, _frame: object) -> None:
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        if sig is not None:
            signal.signal(sig, _on_signal)

    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = state_path.with_suffix(".tmp")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(state_payload) + "\n")
        tmp_path.replace(state_path)
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        with contextlib.suppress(OSError, ValueError):
            if state_path.is_file():
                current = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(current, dict) and current.get("pid") == os.getpid():
                    state_path.unlink(missing_ok=True)
    return 0


# ---------------------------------------------------------------------------
# In-container CLI (`pir`) and Copilot skill (`pir-fleet`) provisioning
# ---------------------------------------------------------------------------

PIR_CLI_SCRIPT = r"""#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="${PIR_ENV_FILE:-$HOME/.local/share/idc-fleet/env}"
if [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  . "$ENV_FILE"
fi

if [ -z "${PIR_URL:-}" ] || [ -z "${PIR_TOKEN:-}" ]; then
  echo "pir: fleet relay not configured (run 'idc fleet sync' on host)." >&2
  exit 1
fi

usage() {
  cat <<'EOF'
pir — sandbox-safe cross-devcontainer Orca agent messaging CLI

Usage:
  pir whoami
  pir list [--env <name>] [--json]
  pir send <env> [session_id] <message...> [--wait | --no-wait] [--timeout <sec>] [--now] [--launch] [--json]
  pir read <env> [session_id] [--limit <n>] [--json]
  pir wait <env> <request_id> [--timeout <sec>] [--json]

Examples:
  pir list
  pir send 3D_Printing "What filament did we pick for the kid-safe print?"
  pir send 3D_Printing --no-wait "Slice the new bracket when ready"
  pir read 3D_Printing --limit 5
EOF
}

api_get() {
  local path="$1"
  curl -sS --max-time 30 -H "Authorization: Bearer $PIR_TOKEN" "${PIR_URL}${path}"
}

api_post() {
  local path="$1"
  local body="$2"
  local max_time="${3:-150}"
  curl -sS --max-time "$max_time" \
    -X POST \
    -H "Authorization: Bearer $PIR_TOKEN" \
    -H "Content-Type: application/json" \
    -d "$body" \
    "${PIR_URL}${path}"
}

cmd="${1:-}"
if [ -z "$cmd" ] || [ "$cmd" = "-h" ] || [ "$cmd" = "--help" ]; then
  usage
  exit 0
fi
shift

case "$cmd" in
  whoami)
    echo "env=${PIR_ENV:-unknown} url=${PIR_URL}"
    ;;

  list)
    env_filter=""
    json_out=0
    while [ $# -gt 0 ]; do
      case "$1" in
        --env) env_filter="${2:-}"; shift 2 ;;
        --json) json_out=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "pir list: unknown option: $1" >&2; exit 2 ;;
      esac
    done
    query=""
    if [ -n "$env_filter" ]; then
      enc=$(jq -rn --arg v "$env_filter" '$v|@uri')
      query="?env=${enc}"
    fi
    resp=$(api_get "/v1/agents${query}")
    if [ "$json_out" -eq 1 ]; then
      echo "$resp"
      exit 0
    fi
    if [ "$(echo "$resp" | jq -r '.ok // false')" != "true" ]; then
      echo "pir list: $(echo "$resp" | jq -r '.error // "request failed"')" >&2
      exit 1
    fi
    echo "Environments: $(echo "$resp" | jq -r '(.environments // []) | join(", ")')"
    count=$(echo "$resp" | jq -r '(.agents // []) | length')
    if [ "$count" -eq 0 ]; then
      echo "(no open agent chats)"
      exit 0
    fi
    echo "$resp" | jq -r '.agents[] | "\(.env)\t\(.sessionId)\t[\(.state // "unknown")]\t\(.title // .repo // "chat")"'
    ;;

  send)
    target_env="${1:-}"
    if [ -z "$target_env" ]; then
      echo "pir send: missing target <env>" >&2
      exit 2
    fi
    shift
    session_id=""
    wait_flag="true"
    timeout_sec=120
    now_flag="false"
    launch_flag="false"
    json_out=0
    msg_parts=()
    while [ $# -gt 0 ]; do
      case "$1" in
        --session) session_id="${2:-}"; shift 2 ;;
        --wait) wait_flag="true"; shift ;;
        --no-wait) wait_flag="false"; shift ;;
        --timeout) timeout_sec="${2:-120}"; shift 2 ;;
        --now) now_flag="true"; shift ;;
        --launch) launch_flag="true"; shift ;;
        --json) json_out=1; shift ;;
        --) shift; while [ $# -gt 0 ]; do msg_parts+=("$1"); shift; done ;;
        -h|--help) usage; exit 0 ;;
        *)
          if [ -z "$session_id" ] && [ "${#msg_parts[@]}" -eq 0 ] && [[ "$1" == orca_session_id:* ]]; then
            session_id="$1"
          else
            msg_parts+=("$1")
          fi
          shift
          ;;
      esac
    done
    message="${msg_parts[*]:-}"
    if [ -z "$message" ]; then
      echo "pir send: missing <message>" >&2
      exit 2
    fi
    payload=$(jq -n \
      --arg env "$target_env" \
      --arg msg "$message" \
      --arg sid "$session_id" \
      --arg sender "${PIR_ENV:-peer}" \
      --argjson wait "$wait_flag" \
      --argjson timeout "$timeout_sec" \
      --argjson now "$now_flag" \
      --argjson launch "$launch_flag" \
      '{env:$env, message:$msg, from:$sender, wait:$wait, timeout:$timeout, now:$now, launchIfNone:$launch} + (if $sid != "" then {sessionId:$sid} else {} end)')
    curl_timeout=$((timeout_sec + 30))
    resp=$(api_post "/v1/send" "$payload" "$curl_timeout")
    if [ "$json_out" -eq 1 ]; then
      echo "$resp"
      exit 0
    fi
    if [ "$(echo "$resp" | jq -r '.ok // false')" != "true" ]; then
      echo "pir send: $(echo "$resp" | jq -r '.error // "request failed"')" >&2
      exit 1
    fi
    reply=$(echo "$resp" | jq -r '.reply // empty')
    if [ -n "$reply" ]; then
      printf '%s\n' "$reply"
    else
      status=$(echo "$resp" | jq -r '.waitStatus // .delivery // "accepted"')
      req=$(echo "$resp" | jq -r '.requestId // empty')
      sid=$(echo "$resp" | jq -r '.sessionId // empty')
      echo "sent to ${target_env} (${sid}) status=${status}${req:+ requestId=${req}}"
    fi
    ;;

  read)
    target_env="${1:-}"
    if [ -z "$target_env" ]; then
      echo "pir read: missing target <env>" >&2
      exit 2
    fi
    shift
    session_id=""
    limit=10
    json_out=0
    while [ $# -gt 0 ]; do
      case "$1" in
        --session) session_id="${2:-}"; shift 2 ;;
        --limit) limit="${2:-10}"; shift 2 ;;
        --json) json_out=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *)
          if [ -z "$session_id" ]; then
            session_id="$1"
            shift
          else
            echo "pir read: unexpected arg: $1" >&2
            exit 2
          fi
          ;;
      esac
    done
    enc_env=$(jq -rn --arg v "$target_env" '$v|@uri')
    q="?env=${enc_env}&limit=${limit}"
    if [ -n "$session_id" ]; then
      enc_sid=$(jq -rn --arg v "$session_id" '$v|@uri')
      q="${q}&sessionId=${enc_sid}"
    fi
    resp=$(api_get "/v1/read${q}")
    if [ "$json_out" -eq 1 ]; then
      echo "$resp"
      exit 0
    fi
    if [ "$(echo "$resp" | jq -r '.ok // false')" != "true" ]; then
      echo "pir read: $(echo "$resp" | jq -r '.error // "request failed"')" >&2
      exit 1
    fi
    echo "$resp" | jq -r '.messages[] | "[\(.role)] \(.text)\n"'
    ;;

  wait)
    target_env="${1:-}"
    req_id="${2:-}"
    if [ -z "$target_env" ] || [ -z "$req_id" ]; then
      echo "pir wait: usage: pir wait <env> <request_id> [--timeout <sec>] [--json]" >&2
      exit 2
    fi
    shift 2
    timeout_sec=120
    json_out=0
    while [ $# -gt 0 ]; do
      case "$1" in
        --timeout) timeout_sec="${2:-120}"; shift 2 ;;
        --json) json_out=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "pir wait: unknown option: $1" >&2; exit 2 ;;
      esac
    done
    payload=$(jq -n --arg env "$target_env" --arg req "$req_id" --argjson timeout "$timeout_sec" '{env:$env, requestId:$req, timeout:$timeout}')
    resp=$(api_post "/v1/wait" "$payload" "$((timeout_sec + 30))")
    if [ "$json_out" -eq 1 ]; then
      echo "$resp"
      exit 0
    fi
    if [ "$(echo "$resp" | jq -r '.ok // false')" != "true" ]; then
      echo "pir wait: $(echo "$resp" | jq -r '.error // "request failed"')" >&2
      exit 1
    fi
    echo "$resp" | jq -r '"status=\(.status // "unknown") outcome=\(.outcome // "none")"'
    ;;

  *)
    echo "pir: unknown command: $cmd" >&2
    usage >&2
    exit 2
    ;;
esac
"""

def load_pir_skill_md() -> str:
    """Read the packaged ``pir-fleet`` Copilot skill markdown."""
    return (
        importlib.resources.files("indevcontainer")
        .joinpath("skills", "pir-fleet", "SKILL.md")
        .read_text(encoding="utf-8")
    )


def _exec_container_script(
    container_id: str,
    script: str,
    *,
    user: str | None = None,
    stdin_bytes: bytes | None = None,
    timeout: float = 15.0,
) -> subprocess.CompletedProcess[bytes] | None:
    argv = ["docker", "exec"]
    if stdin_bytes is not None:
        argv.append("-i")
    if user:
        argv.extend(["-u", user])
    argv.extend([container_id, "sh", "-c", script])
    try:
        return subprocess.run(
            argv,
            input=stdin_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


_ROOT_SAFE_INSTALL_PIR = """set -eu
dir=/usr/local/bin
[ -d "$dir" ] && [ ! -L "$dir" ]
owner=$(stat -c '%u' "$dir")
mode=$(stat -c '%a' "$dir")
[ "$owner" = "0" ]
# Refuse group/world-writable directories before writing as root (POSIX octal).
[ $((0$mode & 022)) -eq 0 ]
tmp=$(mktemp "$dir/.pir.XXXXXX")
trap 'rm -f "$tmp"' EXIT
cat > "$tmp"
chmod 0755 "$tmp"
mv -f "$tmp" "$dir/pir"
trap - EXIT
"""

_USER_ATOMIC_INSTALL_PIR = """set -eu
dir="$HOME/.local/bin"
mkdir -p "$dir"
tmp=$(mktemp "$dir/.pir.XXXXXX")
trap 'rm -f "$tmp"' EXIT
cat > "$tmp"
chmod 0755 "$tmp"
mv -f "$tmp" "$dir/pir"
trap - EXIT
"""

_USER_ATOMIC_WRITE_ENV = """set -eu
dir="$HOME/.local/share/idc-fleet"
umask 077
mkdir -p "$dir"
tmp=$(mktemp "$dir/.env.XXXXXX")
trap 'rm -f "$tmp"' EXIT
cat > "$tmp"
chmod 0600 "$tmp"
mv -f "$tmp" "$dir/env"
trap - EXIT
"""

_USER_ATOMIC_WRITE_SKILL = """set -eu
dir="$HOME/.copilot/skills/pir-fleet"
mkdir -p "$dir"
tmp=$(mktemp "$dir/.SKILL.md.XXXXXX")
trap 'rm -f "$tmp"' EXIT
cat > "$tmp"
chmod 0644 "$tmp"
mv -f "$tmp" "$dir/SKILL.md"
trap - EXIT
"""


def provision_fleet_in_container(
    ctx: ContainerExec,
    env_name: str,
    relay_state: dict[str, Any],
) -> bool:
    """Install ``pir`` CLI, per-container relay config, and Copilot skill inside *ctx*."""
    port = relay_state.get("port")
    boot_secret = relay_state.get("token")
    if not isinstance(port, int) or not isinstance(boot_secret, str) or not boot_secret:
        return False

    # 1. Atomically install `pir` into /usr/local/bin/pir (root, refusing symlinked or
    #    non-root/writable directories); fall back to $HOME/.local/bin/pir.
    cli_bytes = PIR_CLI_SCRIPT.encode()
    cli_proc = _exec_container_script(
        ctx.container_id,
        _ROOT_SAFE_INSTALL_PIR,
        user="0",
        stdin_bytes=cli_bytes,
    )
    if cli_proc is None or cli_proc.returncode != 0:
        cli_proc = _exec_container_script(
            ctx.container_id,
            _USER_ATOMIC_INSTALL_PIR,
            user=ctx.exec_user,
            stdin_bytes=cli_bytes,
        )
        if cli_proc is None or cli_proc.returncode != 0:
            return False

    # 2. Derive a per-container bearer token bound to env_name and write 0600 atomically.
    container_token = make_container_token(boot_secret, env_name)
    env_content = (
        f"PIR_URL={shlex.quote(f'http://host.docker.internal:{port}')}\n"
        f"PIR_TOKEN={shlex.quote(container_token)}\n"
        f"PIR_ENV={shlex.quote(env_name)}\n"
    ).encode()
    env_proc = _exec_container_script(
        ctx.container_id,
        _USER_ATOMIC_WRITE_ENV,
        user=ctx.exec_user,
        stdin_bytes=env_content,
    )
    if env_proc is None or env_proc.returncode != 0:
        return False

    # 3. Atomically inject Copilot skill into $HOME/.copilot/skills/pir-fleet/SKILL.md.
    skill_proc = _exec_container_script(
        ctx.container_id,
        _USER_ATOMIC_WRITE_SKILL,
        user=ctx.exec_user,
        stdin_bytes=load_pir_skill_md().encode(),
    )
    return skill_proc is not None and skill_proc.returncode == 0


def provision_fleet_for_orca(ctx: ContainerExec, env_name: str) -> bool:
    """Ensure the host fleet relay is running and provision ``pir`` + skill in *ctx*.

    If a fresh relay daemon had to be started (or rotated its bearer token),
    also sync the updated token, CLI, and skill into all other running
    ``idc orca`` containers so they stay connected automatically.
    """
    prev_state = read_relay_state()
    prev_token = prev_state.get("token") if is_relay_alive(prev_state) and prev_state else None
    relay = ensure_fleet_relay()
    if relay is None:
        return False
    ok = provision_fleet_in_container(ctx, env_name, relay)
    if relay.get("token") != prev_token:
        _sync_active_containers(relay, None, exclude_container_id=ctx.container_id)
    return ok


# ---------------------------------------------------------------------------
# Host CLI entrypoint (`idc fleet ...`)
# ---------------------------------------------------------------------------


def _ctx_from_tunnel_state(cid: str, t_state: dict[str, Any]) -> ContainerExec:
    """Build a minimal :class:`ContainerExec` from a live tunnel state record."""
    repo_path = t_state.get("repo_path")
    project_root = t_state.get("project_root")
    # Inspect remoteUser/containerUser from container metadata when available.
    from indevcontainer.shell import _inspect_container_metadata, _resolve_exec_user

    exec_user = _resolve_exec_user({}, _inspect_container_metadata(cid))
    return ContainerExec(
        container_id=cid,
        exec_user=exec_user,
        workdir=project_root if isinstance(project_root, str) else None,
        ssh_sock=None,
        workspace_folder=project_root if isinstance(project_root, str) else "/",
        devcontainer_cfg={},
        main_repo=Path(repo_path) if isinstance(repo_path, str) else Path(cid),
        rel_path=None,
    )


def _is_container_running(cid: str) -> bool:
    try:
        proc = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", cid],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def _sync_active_containers(
    relay_state: dict[str, Any],
    target_path: str | None,
    *,
    exclude_container_id: str | None = None,
) -> int:
    if target_path is not None:
        ctx = prepare_container_exec(target_path, require_tty=False, auto_start_stopped=False)
        if ctx is None:
            return 1
        env_name = ctx.main_repo.name
        ok = provision_fleet_in_container(ctx, env_name, relay_state)
        if ok:
            print(f"idc: synced pir CLI + skill into '{env_name}' ({ctx.container_id[:12]})", file=sys.stderr)
            return 0
        print(f"idc: failed to sync pir into '{env_name}'", file=sys.stderr)
        return 1

    state_dir = get_orca_state_dir()
    synced = 0
    failed = 0
    for state_file in sorted(state_dir.glob("*.json")):
        cid = state_file.stem
        if exclude_container_id and (
            cid == exclude_container_id
            or cid.startswith(exclude_container_id)
            or exclude_container_id.startswith(cid)
        ):
            continue
        t_state = read_tunnel_state(cid, state_dir=state_dir)
        if not is_tunnel_alive(t_state) or t_state is None:
            continue
        if not _is_container_running(cid):
            continue
        repo_path = t_state.get("repo_path")
        env_name = t_state.get("env_name") or (Path(repo_path).name if isinstance(repo_path, str) else cid)
        ctx = _ctx_from_tunnel_state(cid, t_state)
        if provision_fleet_in_container(ctx, str(env_name), relay_state):
            print(
                f"idc: synced pir CLI + skill into '{env_name}' ({ctx.container_id[:12]})",
                file=sys.stderr,
            )
            synced += 1
        else:
            print(f"idc: failed to sync pir into '{env_name}'", file=sys.stderr)
            failed += 1

    if synced == 0 and failed == 0 and exclude_container_id is None:
        print("idc: no running `idc orca` containers found to sync", file=sys.stderr)
    return 0 if failed == 0 else 1


def run_fleet(
    action: str = "status",
    *,
    path: str | None = None,
    port: int | None = None,
    allow_local: bool = False,
) -> int:
    """Host CLI handler for ``idc fleet <status|start|stop|sync|list>``."""
    if action == "stop":
        stopped = stop_fleet_relay()
        msg = "idc: stopped fleet relay daemon" if stopped else "idc: fleet relay daemon not running"
        print(msg, file=sys.stderr)
        return 0

    if action == "start":
        relay = ensure_fleet_relay(port=port, allow_local=allow_local)
        if relay is None:
            return 1
        print(
            f"idc: fleet relay listening on 127.0.0.1:{relay['port']} "
            f"(pid {relay['pid']}, allow_local={relay.get('allow_local', False)})",
            file=sys.stderr,
        )
        return _sync_active_containers(relay, path)

    if action == "sync":
        relay = ensure_fleet_relay(port=port, allow_local=allow_local if allow_local else None)
        if relay is None:
            return 1
        return _sync_active_containers(relay, path)

    if action == "list":
        orca_bin = find_host_orca_cli()
        if orca_bin is None:
            print("idc: host `orca` CLI not found", file=sys.stderr)
            return 1
        state = read_relay_state()
        effective_local = allow_local or bool(state and state.get("allow_local"))
        service = OrcaFleetService(orca_bin, allow_local=effective_local)
        res = service.list_agents()
        print(json.dumps(res, indent=2))
        return 0

    # status (default)
    state = read_relay_state()
    if is_relay_alive(state) and state is not None:
        print(
            f"idc: fleet relay running (pid {state['pid']}) on "
            f"127.0.0.1:{state['port']} (allow_local={state.get('allow_local', False)})",
            file=sys.stderr,
        )
        return 0
    print("idc: fleet relay not running (start with `idc fleet start`)", file=sys.stderr)
    return 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--_relay":
        sys.exit(_run_relay_daemon_entry(sys.argv[1:]))
    sys.exit(run_fleet())
