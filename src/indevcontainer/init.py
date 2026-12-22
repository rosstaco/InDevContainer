"""``idc init``: scaffold a default devcontainer for a repository.

Checks whether a devcontainer already exists (resolving git worktrees to
their owning main repo), lets the user pick optional language kits via an
interactive arrow-key checkbox menu (or ``--kit`` / ``--no-kits`` flags),
writes ``.devcontainer/devcontainer.json`` (plus ``uv`` agent instructions
under ``.devcontainer/instructions/`` when Python is selected), and
optionally offers to open or build the container right away.
"""

from __future__ import annotations

import json
import os
import select
import shutil
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from indevcontainer.core import find_devcontainer, resolve_worktree, run_code

BASE_IMAGE = "mcr.microsoft.com/devcontainers/base:noble"

DEFAULT_FEATURES: dict[str, dict[str, object]] = {
    "ghcr.io/jsburckhardt/devcontainer-features/just:1": {},
    "ghcr.io/jsburckhardt/devcontainer-features/ripgrep:1": {},
    "ghcr.io/devcontainers/features/copilot-cli": {},
    "ghcr.io/rosstaco/devcontainer-features/copilot-persistence": {},
    "ghcr.io/stuartleeks/dev-container-features/shell-history:0": {},
}


@dataclass(frozen=True, slots=True)
class LanguageKit:
    """Selectable dev language kit mapped to a devcontainer Feature."""

    key: str
    label: str
    feature: str
    options: dict[str, object] = field(default_factory=dict)


LANGUAGE_KITS: tuple[LanguageKit, ...] = (
    LanguageKit(
        key="python",
        label="Python (uv)",
        feature="ghcr.io/jsburckhardt/devcontainer-features/uv:1",
    ),
    LanguageKit(
        key="node",
        label="Node.js",
        feature="ghcr.io/devcontainers/features/node:1",
    ),
    LanguageKit(
        key="dotnet",
        label=".NET",
        feature="ghcr.io/devcontainers/features/dotnet:2",
    ),
    LanguageKit(
        key="go",
        label="Go",
        feature="ghcr.io/devcontainers/features/go:1",
    ),
    LanguageKit(
        key="rust",
        label="Rust",
        feature="ghcr.io/devcontainers/features/rust:1",
    ),
)

KIT_CHOICES: tuple[str, ...] = tuple(kit.key for kit in LANGUAGE_KITS)
KIT_BY_KEY: dict[str, LanguageKit] = {kit.key: kit for kit in LANGUAGE_KITS}

UV_INSTRUCTIONS_REL_DIR = ".devcontainer/instructions"
UV_INSTRUCTIONS_FILENAME = "python-uv.instructions.md"
UV_INSTRUCTIONS_CONTENT = """\
---
applyTo: "**"
---

# Python Environment (`uv`)

Python in this devcontainer is managed by `uv` rather than system `python` or `python3`.

- Always use `uv run ...` to run Python scripts, modules, and tools (for example, `uv run python ...`, `uv run pytest`, `uv run ruff`).
- Use `uv add`, `uv sync`, or `uv pip` for dependency management instead of calling `pip` or `pip3` directly.
- Do not invoke system `python` or `python3` directly — use `uv` so the project's managed Python version and virtual environment are used.
"""


def _normalize_kits(kits: Sequence[str]) -> list[str]:
    """Validate and deduplicate kit keys in canonical ``LANGUAGE_KITS`` order."""
    requested: set[str] = set()
    for raw in kits:
        key = raw.strip().lower()
        if key not in KIT_BY_KEY:
            valid = ", ".join(KIT_CHOICES)
            raise ValueError(f"unknown language kit {raw!r} (valid: {valid})")
        requested.add(key)
    return [kit.key for kit in LANGUAGE_KITS if kit.key in requested]


def build_devcontainer_config(name: str, kits: Sequence[str] = ()) -> dict[str, object]:
    """Build the ``devcontainer.json`` payload for *name* and selected *kits*."""
    selected_keys = _normalize_kits(kits)

    features: dict[str, dict[str, object]] = {
        feat: dict(opts) for feat, opts in DEFAULT_FEATURES.items()
    }
    for key in selected_keys:
        kit = KIT_BY_KEY[key]
        features[kit.feature] = dict(kit.options)

    config: dict[str, object] = {
        "name": name,
        "image": BASE_IMAGE,
        "features": features,
    }

    if "python" in selected_keys:
        config["containerEnv"] = {
            "COPILOT_CUSTOM_INSTRUCTIONS_DIRS": (
                f"${{containerWorkspaceFolder}}/{UV_INSTRUCTIONS_REL_DIR}"
            ),
        }
        config["customizations"] = {
            "vscode": {
                "settings": {
                    "chat.instructionsFilesLocations": {
                        UV_INSTRUCTIONS_REL_DIR: True,
                    },
                },
            },
        }

    return config


# ---------------------------------------------------------------------------
# Zero-dependency interactive multi-select TUI
# ---------------------------------------------------------------------------


def _use_ansi_color() -> bool:
    """Return True unless ``NO_COLOR`` is set or ``TERM=dumb``."""
    if os.environ.get("NO_COLOR"):
        return False
    return os.environ.get("TERM", "").lower() != "dumb"


def _read_key_posix(fd: int) -> str:
    """Read one logical key from a POSIX tty already placed in cbreak/raw mode."""
    ch = os.read(fd, 1)
    if not ch:
        return "cancel"
    if ch in (b"\r", b"\n"):
        return "enter"
    if ch == b" ":
        return "space"
    if ch == b"\x03":
        return "ctrl_c"
    if ch in (b"k", b"K"):
        return "up"
    if ch in (b"j", b"J"):
        return "down"
    if ch in (b"a", b"A"):
        return "toggle_all"
    if ch in (b"q", b"Q"):
        return "cancel"
    if ch == b"\x1b":
        # Distinguish standalone Esc from CSI/SS3 arrow escape sequences.
        ready, _, _ = select.select([fd], [], [], 0.05)
        if not ready:
            return "cancel"
        nxt = os.read(fd, 1)
        if nxt in (b"[", b"O"):
            ready2, _, _ = select.select([fd], [], [], 0.05)
            if not ready2:
                return "other"
            code = os.read(fd, 1)
            if code == b"A":
                return "up"
            if code == b"B":
                return "down"
            # Drain any remaining bytes of multi-byte sequences (e.g. PgUp/Del).
            while select.select([fd], [], [], 0.01)[0]:
                os.read(fd, 1)
        return "other"
    return "other"


def _read_key_windows() -> str:
    """Read one logical key on Windows via ``msvcrt``."""
    import msvcrt

    ch = msvcrt.getwch()
    if ch in ("\r", "\n"):
        return "enter"
    if ch == " ":
        return "space"
    if ch == "\x03":
        return "ctrl_c"
    if ch == "\x1b":
        return "cancel"
    if ch in ("k", "K"):
        return "up"
    if ch in ("j", "J"):
        return "down"
    if ch in ("a", "A"):
        return "toggle_all"
    if ch in ("q", "Q"):
        return "cancel"
    if ch in ("\x00", "\xe0"):
        code = msvcrt.getwch()
        if code == "H":
            return "up"
        if code == "P":
            return "down"
    return "other"


def _truncate_text(text: str, max_cols: int) -> str:
    """Truncate *text* to at most *max_cols* characters so a line never wraps."""
    if max_cols <= 0:
        return ""
    if len(text) <= max_cols:
        return text
    if max_cols == 1:
        return "…"
    return text[: max_cols - 1] + "…"


def _render_multiselect(
    kits: Sequence[LanguageKit],
    cursor: int,
    selected: set[int],
    *,
    stream: TextIO,
    use_color: bool,
    redraw: bool,
    max_width: int | None = None,
) -> None:
    """Render the multi-select list onto *stream* without wrapping lines."""
    total_lines = len(kits) + 1
    if redraw:
        stream.write(f"\x1b[{total_lines}A")

    cols = max_width if max_width is not None else shutil.get_terminal_size((80, 24)).columns
    # Keep every line strictly within cols - 1 so no terminal auto-wraps onto
    # an extra physical row (which would break the `\x1b[NA` cursor rewind).
    max_cols = max(cols - 1, 20)

    bold = "\x1b[1m" if use_color else ""
    cyan = "\x1b[36m" if use_color else ""
    green = "\x1b[32m" if use_color else ""
    dim = "\x1b[2m" if use_color else ""
    reset = "\x1b[0m" if use_color else ""

    title = "idc: select language kits"
    hint = " (↑/↓ Space a Enter Esc)"
    if len(title) + len(hint) <= max_cols:
        header = f"{bold}{title}{reset}{dim}{hint}{reset}"
    else:
        header = f"{bold}{_truncate_text(title + hint, max_cols)}{reset}"
    stream.write(f"\r\x1b[2K{header}\n")

    label_width = max((len(kit.label) for kit in kits), default=0)
    for idx, kit in enumerate(kits):
        is_focused = idx == cursor
        is_checked = idx in selected
        pointer = f"{cyan}>{reset}" if is_focused else " "
        box = f"{green}[x]{reset}" if is_checked else "[ ]"
        prefix_cols = 8  # "  > [x] "
        label_plain = f"{kit.label:<{label_width}}"
        remaining = max_cols - prefix_cols
        if len(label_plain) >= remaining:
            label_shown = _truncate_text(label_plain, remaining)
            label_styled = f"{bold}{label_shown}{reset}" if is_focused else label_shown
            line = f"  {pointer} {box} {label_styled}"
        else:
            label_styled = f"{bold}{label_plain}{reset}" if is_focused else label_plain
            feat_space = remaining - len(label_plain) - 2
            if feat_space >= 4:
                feat_shown = _truncate_text(kit.feature, feat_space)
                line = f"  {pointer} {box} {label_styled}  {dim}{feat_shown}{reset}"
            else:
                line = f"  {pointer} {box} {label_styled}"
        stream.write(f"\r\x1b[2K{line}\n")

    stream.flush()


def _run_multiselect(
    kits: Sequence[LanguageKit],
    *,
    read_key: Callable[[], str],
    stream: TextIO = sys.stderr,
    use_color: bool = True,
) -> list[str] | None:
    """Drive the interactive checkbox loop using *read_key*.

    Returns selected kit keys in *kits* order on confirm, or ``None`` if
    cancelled.
    """
    if not kits:
        return []

    cursor = 0
    selected: set[int] = set()
    stream.write("\x1b[?25l")
    try:
        _render_multiselect(
            kits, cursor, selected, stream=stream, use_color=use_color, redraw=False
        )
        while True:
            try:
                key = read_key()
            except KeyboardInterrupt:
                return None
            if key == "up":
                cursor = (cursor - 1) % len(kits)
            elif key == "down":
                cursor = (cursor + 1) % len(kits)
            elif key == "space":
                if cursor in selected:
                    selected.remove(cursor)
                else:
                    selected.add(cursor)
            elif key == "toggle_all":
                if len(selected) == len(kits):
                    selected.clear()
                else:
                    selected = set(range(len(kits)))
            elif key == "enter":
                return [kits[i].key for i in range(len(kits)) if i in selected]
            elif key in ("cancel", "ctrl_c"):
                return None
            else:
                continue

            _render_multiselect(
                kits, cursor, selected, stream=stream, use_color=use_color, redraw=True
            )
    finally:
        stream.write("\x1b[?25h")
        stream.flush()


def _select_kits_numbered(kits: Sequence[LanguageKit]) -> list[str] | None:
    """Line-based fallback picker when raw terminal mode is unavailable."""
    print("idc: select dev language kits:", file=sys.stderr)
    for idx, kit in enumerate(kits, start=1):
        print(f"  {idx}) {kit.label} ({kit.feature})", file=sys.stderr)
    sys.stderr.write(
        "Enter comma-separated numbers (e.g. 1,2), 'all', or press Enter for none: "
    )
    sys.stderr.flush()
    try:
        raw = sys.stdin.readline()
    except KeyboardInterrupt:
        return None
    if not raw:
        return None
    answer = raw.strip().lower()
    if not answer:
        return []
    if answer == "all":
        return [kit.key for kit in kits]
    if answer in ("q", "quit", "cancel"):
        return None

    chosen: set[int] = set()
    for part in answer.split(","):
        token = part.strip()
        if not token:
            continue
        if token.isdigit():
            num = int(token)
            if 1 <= num <= len(kits):
                chosen.add(num - 1)
                continue
        if token in KIT_BY_KEY:
            for idx, kit in enumerate(kits):
                if kit.key == token:
                    chosen.add(idx)
            continue
        print(f"idc: ignoring unrecognized selection {token!r}", file=sys.stderr)
    return [kits[i].key for i in range(len(kits)) if i in chosen]


def prompt_language_kits(kits: Sequence[LanguageKit] = LANGUAGE_KITS) -> list[str] | None:
    """Interactively prompt the user to choose language kits.

    Uses raw-mode arrow-key navigation on POSIX/Windows terminals and falls
    back to a numbered prompt if raw mode is unavailable.
    """
    use_color = _use_ansi_color()

    if os.name == "nt":
        try:
            return _run_multiselect(
                kits,
                read_key=_read_key_windows,
                stream=sys.stderr,
                use_color=use_color,
            )
        except Exception:
            return _select_kits_numbered(kits)

    try:
        import termios
        import tty

        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
    except Exception:
        return _select_kits_numbered(kits)

    try:
        tty.setcbreak(fd)
        return _run_multiselect(
            kits,
            read_key=lambda: _read_key_posix(fd),
            stream=sys.stderr,
            use_color=use_color,
        )
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


# ---------------------------------------------------------------------------
# Post-init next action
# ---------------------------------------------------------------------------


def _print_next_steps(path_hint: str) -> None:
    """Print follow-up commands after scaffolding the devcontainer."""
    suffix = "" if path_hint == "." else f" {path_hint}"
    print(
        f"idc: next steps:\n"
        f"  idc code{suffix}      # open in VS Code\n"
        f"  idc shell{suffix}     # build/start & open a shell\n"
        f"  idc copilot{suffix}   # run GitHub Copilot CLI in the container",
        file=sys.stderr,
    )


def _prompt_next_action(
    target: Path,
    repo_root: Path,
    devcontainer_path: Path,
    *,
    display_path: str,
) -> int:
    """Offer to open or build/start the newly created devcontainer."""
    print(
        "\nidc: open or start the devcontainer now?\n"
        "  1) Open in VS Code (idc code)\n"
        "  2) Build & start container (Dev Containers CLI)\n"
        "  3) Skip for now (default)",
        file=sys.stderr,
    )
    sys.stderr.write("Choice [1/2/3]: ")
    sys.stderr.flush()
    try:
        answer = sys.stdin.readline().strip().lower()
    except KeyboardInterrupt:
        print("\nidc: aborted", file=sys.stderr)
        return 1

    if answer in ("1", "c", "code", "open"):
        try:
            run_code(str(target))
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 1
        return 0

    if answer in ("2", "b", "build", "s", "start"):
        from indevcontainer.shell import _build_missing_container

        container_id = _build_missing_container(repo_root, devcontainer_path)
        return 0 if container_id is not None else 1

    if answer not in ("", "3", "n", "no", "skip"):
        print(f"idc: unrecognized choice {answer!r}; skipping", file=sys.stderr)

    _print_next_steps(display_path)
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run_init(
    path: str = ".",
    *,
    kits: Sequence[str] | None = None,
    no_kits: bool = False,
    force: bool = False,
    no_open: bool = False,
) -> int:
    """Create a default devcontainer in *path* if one does not already exist."""
    target = Path(path).resolve()
    if not target.is_dir():
        print(f"idc: {path} is not a directory", file=sys.stderr)
        return 1

    worktree = resolve_worktree(target)
    if worktree is not None:
        repo_root, _ = worktree
        print(
            f"idc: detected git worktree; targeting main repo {repo_root}",
            file=sys.stderr,
        )
    else:
        repo_root = target

    existing = find_devcontainer(repo_root)
    if existing is not None and not force:
        print(
            f"idc: devcontainer already exists at {existing}\n"
            "hint: pass --force to overwrite .devcontainer/devcontainer.json",
            file=sys.stderr,
        )
        return 1

    if existing is not None and existing == repo_root / ".devcontainer.json":
        print(
            f"idc: warning: root {existing} still exists; "
            ".devcontainer/devcontainer.json will take precedence",
            file=sys.stderr,
        )

    interactive = sys.stdin.isatty() and sys.stderr.isatty()

    if no_kits:
        selected_kits: list[str] = []
    elif kits is not None:
        try:
            selected_kits = _normalize_kits(kits)
        except ValueError as exc:
            print(f"idc: {exc}", file=sys.stderr)
            return 1
    else:
        if not interactive:
            print(
                "idc: interactive terminal required to select language kits "
                "(pass --kit <name> or --no-kits in non-interactive mode)",
                file=sys.stderr,
            )
            return 1
        picked = prompt_language_kits()
        if picked is None:
            print("idc: aborted", file=sys.stderr)
            return 1
        selected_kits = picked

    config = build_devcontainer_config(repo_root.name, selected_kits)

    devcontainer_dir = repo_root / ".devcontainer"
    devcontainer_path = devcontainer_dir / "devcontainer.json"
    try:
        devcontainer_dir.mkdir(parents=True, exist_ok=True)
        devcontainer_path.write_text(
            json.dumps(config, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        print(f"idc: failed to write {devcontainer_path}: {exc}", file=sys.stderr)
        return 1

    print(f"idc: created {devcontainer_path}", file=sys.stderr)

    if "python" in selected_kits:
        instructions_dir = repo_root / UV_INSTRUCTIONS_REL_DIR
        instructions_path = instructions_dir / UV_INSTRUCTIONS_FILENAME
        try:
            instructions_dir.mkdir(parents=True, exist_ok=True)
            instructions_path.write_text(UV_INSTRUCTIONS_CONTENT, encoding="utf-8")
        except OSError as exc:
            print(f"idc: failed to write {instructions_path}: {exc}", file=sys.stderr)
            return 1
        print(f"idc: created {instructions_path}", file=sys.stderr)

    if not no_open and interactive:
        return _prompt_next_action(
            target,
            repo_root,
            devcontainer_path,
            display_path=path,
        )

    _print_next_steps(path)
    return 0
