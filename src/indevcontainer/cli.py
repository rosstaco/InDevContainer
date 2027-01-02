"""``idc`` CLI entrypoint.

Seven built-in subcommands, plus generic container command passthrough:

* ``idc code [-i] <path>`` — open *path* in VS Code via its devcontainer.
* ``idc init [<path>] [--kit KIT ...] [--no-kits] [--force] [--no-open]`` —
  scaffold a default devcontainer for a repository.
* ``idc shell <path> [--shell EXE] [-i]`` — exec an interactive shell in
  the running devcontainer.
* ``idc copilot [<path>] [copilot args...]`` — exec the GitHub Copilot
  CLI inside the running devcontainer.
* ``idc orca [<path>] [--port PORT] [--name NAME] [--no-pair] [--upgrade] [--stop]`` —
  run an Orca headless server inside the devcontainer and bridge it to the host.
* ``idc doctor [<path>]`` — diagnose the local environment.
* ``idc update [--check]`` — upgrade idc via ``uv tool``.
* ``idc <command> [args...]`` — any non-reserved command runs directly
  inside the current directory's devcontainer (e.g. ``idc claude``,
  ``idc uv run pytest``). Use ``idc -- <command> [args...]`` to run a
  command whose name collides with a built-in subcommand.

Bare ``idc`` prints help and exits 0.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from indevcontainer.core import run_code
from indevcontainer.doctor import run_doctor
from indevcontainer.init import KIT_CHOICES
from indevcontainer.update import run_update, run_update_check

RESERVED_COMMANDS = frozenset(
    {"code", "init", "shell", "copilot", "orca", "fleet", "doctor", "update"}
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="idc",
        description=(
            "Run code, shells, Copilot CLI, Orca, or any command in a VS Code devcontainer.\n"
            "\n"
            "Built-in subcommands: code, init, shell, copilot, orca, doctor, update.\n"
            "Any other command runs directly inside the current directory's devcontainer\n"
            "(e.g. `idc claude`, `idc uv run pytest`, `idc -- update`).\n"
            "To open a folder literally named like a subcommand, run `idc code ./<name>`."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command", required=False, metavar="COMMAND")

    p_code = subparsers.add_parser(
        "code",
        help="open a folder in VS Code via its devcontainer",
        description=(
            "Open `path` (default: current directory) in VS Code via the "
            "configured devcontainer. Falls back to plain `code <path>` "
            "when no devcontainer.json is found. Exit code is forwarded "
            "from the spawned editor."
        ),
    )
    p_code.add_argument(
        "-i",
        "--insiders",
        action="store_true",
        help="use VS Code Insiders",
    )
    p_code.add_argument(
        "code_path",
        nargs="?",
        default=".",
        metavar="path",
        help="folder to open (default: current directory)",
    )

    p_init = subparsers.add_parser(
        "init",
        help="create a default devcontainer for a repository",
        description=(
            "Check if a devcontainer exists in `path` (default: current "
            "directory) and, if not, create a default "
            ".devcontainer/devcontainer.json with optional dev language kits."
        ),
    )
    p_init.add_argument(
        "init_path",
        nargs="?",
        default=".",
        metavar="path",
        help="repository folder (default: current directory)",
    )
    kit_group = p_init.add_mutually_exclusive_group()
    kit_group.add_argument(
        "--kit",
        action="append",
        dest="init_kits",
        choices=KIT_CHOICES,
        type=str.lower,
        metavar="KIT",
        help=(
            "dev language kit to include (repeatable; choices: "
            f"{', '.join(KIT_CHOICES)}); skips interactive selection"
        ),
    )
    kit_group.add_argument(
        "--no-kits",
        action="store_true",
        dest="init_no_kits",
        help="create the base devcontainer without extra language kits",
    )
    p_init.add_argument(
        "--force",
        action="store_true",
        dest="init_force",
        help="overwrite an existing .devcontainer/devcontainer.json",
    )
    p_init.add_argument(
        "--no-open",
        action="store_true",
        dest="init_no_open",
        help="skip the post-init prompt to open or start the container",
    )

    p_shell = subparsers.add_parser(
        "shell",
        help="open a shell in the project's running devcontainer",
        description=(
            "Open an interactive shell inside the running devcontainer for "
            "the project at `path`. Mirrors VS Code's integrated terminal: "
            "respects terminal profile settings (workspace > devcontainer > "
            "user), forwards the SSH agent socket when available, runs as "
            "`remoteUser`/`containerUser` from devcontainer.json. Requires "
            "an interactive terminal. To open a folder literally named "
            "'shell', use `idc code ./shell`."
        ),
    )
    p_shell.add_argument(
        "shell_path",
        nargs="?",
        default=".",
        metavar="path",
        help="project folder (default: current directory)",
    )
    p_shell.add_argument(
        "-i",
        "--insiders",
        action="store_true",
        help="resolve VS Code Insiders user settings for terminal profile lookup",
    )
    p_shell.add_argument(
        "--shell",
        default=None,
        dest="shell_override",
        metavar="EXECUTABLE",
        help=(
            "literal shell executable to use (overrides VS Code settings); "
            "no shell-style argument splitting"
        ),
    )

    p_copilot = subparsers.add_parser(
        "copilot",
        help="run the GitHub Copilot CLI inside the project's devcontainer",
        description=(
            "Exec the GitHub Copilot CLI (`copilot`) inside the running "
            "devcontainer for the project at `path`. Shares container "
            "resolution with `idc shell` (auto-build & prompt to start).\n"
            "\n"
            "Usage:\n"
            "  idc copilot                       # cwd, no copilot args\n"
            "  idc copilot --yolo --resume       # cwd; flags forward to copilot\n"
            "  idc copilot ./proj --resume       # explicit path; flags forward\n"
            "  idc copilot -- --weird-flag       # escape hatch when the first\n"
            "                                    # forwarded arg would otherwise\n"
            "                                    # be parsed as the path\n"
            "  idc copilot ./proj -- --resume    # `--` between path and args is\n"
            "                                    # always allowed\n"
            "\n"
            "The first non-flag argument (if any) is the project path; "
            "everything else is forwarded verbatim to `copilot` inside the "
            "container. Use `--` to disambiguate when needed."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_copilot.add_argument(
        "copilot_path",
        nargs="?",
        default=".",
        metavar="path",
        help="project folder (default: current directory)",
    )
    p_copilot.add_argument(
        "copilot_args",
        nargs=argparse.REMAINDER,
        metavar="-- copilot args...",
        help="arguments forwarded verbatim to `copilot` inside the container",
    )

    p_orca = subparsers.add_parser(
        "orca",
        help="run an Orca headless server inside the devcontainer and pair it with host Orca",
        description=(
            "Install and run Orca's headless server (`orca-ide serve`) inside the "
            "project's devcontainer, forward its port to host 127.0.0.1 over "
            "`docker exec`, register the workspace repo, and pair it with the "
            "host Orca app via `orca environment add`."
        ),
    )
    p_orca.add_argument(
        "orca_path",
        nargs="?",
        default=".",
        metavar="path",
        help="project folder (default: current directory)",
    )
    p_orca.add_argument(
        "--port",
        type=int,
        default=None,
        dest="orca_port",
        metavar="PORT",
        help="local TCP port to bind on 127.0.0.1 (default: deterministic per project)",
    )
    p_orca.add_argument(
        "--name",
        default=None,
        dest="orca_name",
        metavar="NAME",
        help="environment name in host Orca (default: repository directory name)",
    )
    p_orca.add_argument(
        "--no-pair",
        action="store_true",
        dest="orca_no_pair",
        help="skip running `orca environment add` and print the pairing link instead",
    )
    p_orca.add_argument(
        "--orca-version",
        default=None,
        dest="orca_version",
        metavar="VERSION",
        help="pin a specific stablyai/orca release version to install in the container",
    )
    p_orca.add_argument(
        "--upgrade",
        action="store_true",
        dest="orca_upgrade",
        help="re-download and replace the in-container Orca headless server",
    )
    p_orca.add_argument(
        "-f",
        "--foreground",
        action="store_true",
        dest="orca_foreground",
        help="keep the host TCP tunnel in the foreground instead of running detached",
    )
    p_orca.add_argument(
        "--recipe-json",
        action="store_true",
        dest="orca_recipe_json",
        help="emit Orca environment recipe JSON on stdout and exit (implies detached, --no-pair)",
    )
    p_orca.add_argument(
        "--launcher",
        choices=("cli", "vscode"),
        default=None,
        dest="orca_launcher",
        help=(
            "how to bring up the devcontainer: 'cli' runs `devcontainer up` "
            "(default, runs initializeCommand/postStartCommand), 'vscode' opens "
            "via VS Code (`idc code`). Overrides the saved per-repo preference."
        ),
    )
    p_orca.add_argument(
        "--set-launcher",
        choices=("cli", "vscode"),
        default=None,
        dest="orca_set_launcher",
        help="save the default launcher ('cli' or 'vscode') for this repository and exit",
    )
    p_orca.add_argument(
        "-i",
        "--insiders",
        action="store_true",
        dest="orca_insiders",
        help="use VS Code Insiders when launching with --launcher vscode",
    )
    p_orca.add_argument(
        "--rebuild",
        action="store_true",
        dest="orca_rebuild",
        help="remove and recreate the devcontainer from scratch before starting Orca",
    )
    p_orca.add_argument(
        "--no-cache",
        action="store_true",
        dest="orca_no_cache",
        help="rebuild the devcontainer image without Docker layer cache (implies --rebuild)",
    )
    p_orca.add_argument(
        "--status",
        action="store_true",
        dest="orca_status",
        help="show whether the host tunnel and in-container Orca server are running",
    )
    p_orca.add_argument(
        "--stop",
        action="store_true",
        dest="orca_stop",
        help="stop both the background host tunnel and the in-container Orca server",
    )

    p_fleet = subparsers.add_parser(
        "fleet",
        help="manage the sandbox-safe cross-devcontainer agent messaging relay (`pir`)",
        description=(
            "Start, stop, inspect, or sync the host-side `pir` fleet relay daemon "
            "that lets agents in separate devcontainers message each other safely "
            "via Orca without exposing the host machine."
        ),
    )
    p_fleet.add_argument(
        "fleet_action",
        nargs="?",
        default="status",
        choices=("status", "start", "stop", "sync", "list"),
        help="fleet relay action (default: status)",
    )
    p_fleet.add_argument(
        "fleet_path",
        nargs="?",
        default=None,
        metavar="path",
        help="optional repo path for `sync` (default: all running `idc orca` containers)",
    )
    p_fleet.add_argument(
        "--port",
        type=int,
        default=None,
        dest="fleet_port",
        metavar="PORT",
        help="loopback TCP port for the host relay daemon (default: 47461)",
    )
    p_fleet.add_argument(
        "--allow-local",
        action="store_true",
        dest="fleet_allow_local",
        help="also allow containers to message chat agents on the host `local` Orca runtime",
    )

    p_doctor = subparsers.add_parser(
        "doctor",
        help="diagnose the local environment for idc",
        description="Diagnose the local environment for idc and report issues.",
    )
    p_doctor.add_argument(
        "doctor_path",
        nargs="?",
        default=None,
        metavar="path",
        help="directory to inspect (default: current directory)",
    )

    p_update = subparsers.add_parser(
        "update",
        help="upgrade idc via 'uv tool upgrade indevcontainer'",
        description=(
            "Upgrade the installed idc tool via "
            "'uv tool upgrade indevcontainer'."
        ),
    )
    p_update.add_argument(
        "--check",
        action="store_true",
        help="check for an available update without installing it",
    )

    return parser


def _is_path_arg(token: str) -> bool:
    """Return True if *token* looks like a filesystem path rather than a subcommand."""
    if token in (".", "..") or token.startswith(("./", "../", "/", "~")):
        return True
    if os.sep != "/" and os.sep in token:
        return True
    return Path(token).is_dir()


def _split_copilot_args(args: list[str]) -> tuple[str, list[str]]:
    """Split raw ``idc copilot`` argv into ``(path, forwarded_args)``.

    The first argument is treated as the project path only when it looks
    like a filesystem path (``"."``, ``".."``, starts with ``./`` / ``../``
    / ``/`` / ``~``, or names an existing directory). Otherwise it is
    forwarded verbatim to ``copilot`` inside the container — so subcommands
    like ``idc copilot update`` work without requiring ``--``.

    A literal ``--`` separator is honored both at the start (when the user
    wants to forward a token that happens to match a local directory name)
    and between the path and the forwarded args.
    """
    if not args:
        return (".", [])
    if args[0] == "--":
        return (".", args[1:])
    if not args[0].startswith("-") and _is_path_arg(args[0]):
        path = args[0]
        rest = args[1:]
        if rest and rest[0] == "--":
            rest = rest[1:]
        return (path, rest)
    return (".", list(args))


def main() -> None:
    raw = sys.argv[1:]

    # Special-case `idc copilot` so flags like `--yolo` / `--resume` and
    # subcommands like `update` forward to the in-container `copilot`
    # invocation without requiring an explicit `--` separator.
    if raw[:1] == ["copilot"]:
        copilot_argv = raw[1:]
        if copilot_argv and copilot_argv[0] in ("-h", "--help"):
            # Defer to argparse for help rendering so it stays in sync with
            # the subparser definition. parse_args() exits via SystemExit.
            _build_parser().parse_args(["copilot", "-h"])
            return

        from indevcontainer.copilot import run_copilot

        path, extra_args = _split_copilot_args(copilot_argv)
        sys.exit(run_copilot(path, extra_args=extra_args))

    # Generic container command passthrough: anything other than reserved idc
    # subcommands (or top-level flags) runs directly inside the current
    # directory's devcontainer. `--` is an escape hatch for commands whose
    # name collides with a reserved subcommand (e.g. `idc -- update`).
    if raw and raw[0] == "--":
        command = raw[1:]
        if not command:
            print("idc: missing command after '--'", file=sys.stderr)
            sys.exit(2)
        from indevcontainer.exec_cmd import run_exec

        sys.exit(run_exec(".", command))

    if raw and raw[0] not in RESERVED_COMMANDS and not raw[0].startswith("-"):
        from indevcontainer.exec_cmd import run_exec

        sys.exit(run_exec(".", list(raw)))

    parser = _build_parser()
    args = parser.parse_args(raw)

    if args.command is None:
        parser.print_help()
        sys.exit(0)

    if args.command == "code":
        run_code(args.code_path, insiders=args.insiders)
        return

    if args.command == "init":
        from indevcontainer.init import run_init

        sys.exit(
            run_init(
                args.init_path,
                kits=args.init_kits,
                no_kits=args.init_no_kits,
                force=args.init_force,
                no_open=args.init_no_open,
            )
        )

    if args.command == "shell":
        shell_override = args.shell_override
        if shell_override is not None and (
            shell_override.strip() != shell_override or any(c.isspace() for c in shell_override)
        ):
            parser.error(
                "--shell must be a single executable path or name (no arguments); "
                "use VS Code terminal profile args for that"
            )
        from indevcontainer.shell import run_shell

        sys.exit(
            run_shell(
                args.shell_path,
                insiders=args.insiders,
                shell_override=shell_override,
            )
        )

    if args.command == "orca":
        if args.orca_port is not None and not (1 <= args.orca_port <= 65535):
            parser.error("--port must be between 1 and 65535")
        from indevcontainer.orca import run_orca

        sys.exit(
            run_orca(
                args.orca_path,
                port=args.orca_port,
                name=args.orca_name,
                no_pair=args.orca_no_pair,
                orca_version=args.orca_version,
                upgrade=args.orca_upgrade,
                stop=args.orca_stop,
                foreground=args.orca_foreground,
                recipe_json=args.orca_recipe_json,
                status=args.orca_status,
                launcher=args.orca_launcher,
                set_launcher=args.orca_set_launcher,
                insiders=args.orca_insiders,
                rebuild=args.orca_rebuild,
                no_cache=args.orca_no_cache,
            )
        )

    if args.command == "fleet":
        if args.fleet_port is not None and not (1 <= args.fleet_port <= 65535):
            parser.error("--port must be between 1 and 65535")
        from indevcontainer.fleet import run_fleet

        sys.exit(
            run_fleet(
                args.fleet_action,
                path=args.fleet_path,
                port=args.fleet_port,
                allow_local=args.fleet_allow_local,
            )
        )

    if args.command == "doctor":
        path = Path(args.doctor_path) if args.doctor_path else Path.cwd()
        sys.exit(run_doctor(path))

    if args.command == "update":
        if args.check:
            sys.exit(run_update_check())
        sys.exit(run_update())
