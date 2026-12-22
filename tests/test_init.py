"""Tests for ``idc init`` devcontainer scaffolding."""

from __future__ import annotations

import io
import json
from unittest.mock import patch

import pytest
from conftest import _make_worktree

from indevcontainer import init


class TestBuildDevcontainerConfig:
    def test_base_config_has_noble_image_and_default_extras(self):
        cfg = init.build_devcontainer_config("my-repo")

        assert cfg["name"] == "my-repo"
        assert cfg["image"] == "mcr.microsoft.com/devcontainers/base:noble"
        assert cfg["features"] == {
            "ghcr.io/jsburckhardt/devcontainer-features/just:1": {},
            "ghcr.io/jsburckhardt/devcontainer-features/ripgrep:1": {},
            "ghcr.io/devcontainers/features/copilot-cli": {},
            "ghcr.io/rosstaco/devcontainer-features/copilot-persistence": {},
            "ghcr.io/stuartleeks/dev-container-features/shell-history:0": {},
        }
        assert "containerEnv" not in cfg
        assert "customizations" not in cfg

    def test_python_kit_adds_uv_and_agent_instruction_settings(self):
        cfg = init.build_devcontainer_config("py-repo", kits=["python"])

        features = cfg["features"]
        assert isinstance(features, dict)
        assert features["ghcr.io/jsburckhardt/devcontainer-features/uv:1"] == {}
        assert cfg["containerEnv"] == {
            "COPILOT_CUSTOM_INSTRUCTIONS_DIRS": (
                "${containerWorkspaceFolder}/.devcontainer/instructions"
            ),
        }
        assert cfg["customizations"] == {
            "vscode": {
                "settings": {
                    "chat.instructionsFilesLocations": {
                        ".devcontainer/instructions": True,
                    },
                },
            },
        }

    def test_non_python_kits_use_official_features_without_uv_settings(self):
        cfg = init.build_devcontainer_config(
            "polyglot", kits=["rust", "node", "dotnet", "go", "node"]
        )

        features = cfg["features"]
        assert isinstance(features, dict)
        assert features["ghcr.io/devcontainers/features/node:1"] == {}
        assert features["ghcr.io/devcontainers/features/dotnet:2"] == {}
        assert features["ghcr.io/devcontainers/features/go:1"] == {}
        assert features["ghcr.io/devcontainers/features/rust:1"] == {}
        assert "ghcr.io/jsburckhardt/devcontainer-features/uv:1" not in features
        assert "containerEnv" not in cfg
        assert "customizations" not in cfg

    def test_unknown_kit_raises_value_error(self):
        with pytest.raises(ValueError, match="unknown language kit"):
            init.build_devcontainer_config("repo", kits=["cobol"])


class TestMultiselectTui:
    def test_navigate_toggle_and_confirm(self):
        # Start at index 0 (python): toggle python, down to node, down to dotnet,
        # toggle dotnet, up to node, toggle node, toggle node off, enter.
        keys = iter(["space", "down", "down", "space", "up", "space", "space", "enter"])
        buf = io.StringIO()

        result = init._run_multiselect(
            init.LANGUAGE_KITS,
            read_key=lambda: next(keys),
            stream=buf,
            use_color=False,
        )

        assert result == ["python", "dotnet"]
        output = buf.getvalue()
        assert "\x1b[?25l" in output
        assert output.endswith("\x1b[?25h")

    def test_wrap_around_up_selects_last_item(self):
        keys = iter(["up", "space", "enter"])
        buf = io.StringIO()

        result = init._run_multiselect(
            init.LANGUAGE_KITS,
            read_key=lambda: next(keys),
            stream=buf,
            use_color=False,
        )

        assert result == ["rust"]

    def test_toggle_all_selects_then_clears(self):
        keys = iter(["toggle_all", "enter"])
        all_selected = init._run_multiselect(
            init.LANGUAGE_KITS,
            read_key=lambda: next(keys),
            stream=io.StringIO(),
            use_color=False,
        )
        assert all_selected == list(init.KIT_CHOICES)

        keys2 = iter(["toggle_all", "toggle_all", "enter"])
        none_selected = init._run_multiselect(
            init.LANGUAGE_KITS,
            read_key=lambda: next(keys2),
            stream=io.StringIO(),
            use_color=False,
        )
        assert none_selected == []

    @pytest.mark.parametrize("cancel_key", ["cancel", "ctrl_c"])
    def test_cancel_returns_none_and_restores_cursor(self, cancel_key):
        keys = iter(["space", cancel_key])
        buf = io.StringIO()

        result = init._run_multiselect(
            init.LANGUAGE_KITS,
            read_key=lambda: next(keys),
            stream=buf,
            use_color=False,
        )

        assert result is None
        assert buf.getvalue().endswith("\x1b[?25h")

    def test_keyboard_interrupt_returns_none_and_restores_cursor(self):
        def raise_interrupt():
            raise KeyboardInterrupt

        buf = io.StringIO()
        result = init._run_multiselect(
            init.LANGUAGE_KITS,
            read_key=raise_interrupt,
            stream=buf,
            use_color=False,
        )

        assert result is None
        assert buf.getvalue().endswith("\x1b[?25h")

    @pytest.mark.parametrize("width", [80, 45, 25])
    def test_rendered_lines_never_exceed_terminal_width(self, width):
        import re

        buf = io.StringIO()
        init._render_multiselect(
            init.LANGUAGE_KITS,
            cursor=0,
            selected={0},
            stream=buf,
            use_color=True,
            redraw=False,
            max_width=width,
        )
        ansi_re = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
        raw_lines = buf.getvalue().split("\n")[:-1]
        lines = [ansi_re.sub("", line).lstrip("\r") for line in raw_lines]
        assert len(lines) == len(init.LANGUAGE_KITS) + 1
        for line in lines:
            assert len(line) < width, f"line wrapped at width {width}: {line!r}"


class TestNumberedFallbackPicker:
    def test_selects_by_numbers(self, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO("1, 3\n"))
        assert init._select_kits_numbered(init.LANGUAGE_KITS) == ["python", "dotnet"]

    def test_empty_returns_no_kits(self, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO("\n"))
        assert init._select_kits_numbered(init.LANGUAGE_KITS) == []

    def test_all_returns_all_kits(self, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO("all\n"))
        assert init._select_kits_numbered(init.LANGUAGE_KITS) == list(init.KIT_CHOICES)

    def test_quit_returns_none(self, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO("q\n"))
        assert init._select_kits_numbered(init.LANGUAGE_KITS) is None


class TestRunInit:
    def test_fails_when_path_is_not_a_directory(self, tmp_path, capsys):
        missing = tmp_path / "does-not-exist"
        rc = init.run_init(str(missing), no_kits=True)
        assert rc == 1
        assert "not a directory" in capsys.readouterr().err

    def test_refuses_when_devcontainer_already_exists(self, tmp_path, capsys):
        dc_dir = tmp_path / ".devcontainer"
        dc_dir.mkdir()
        existing = dc_dir / "devcontainer.json"
        existing.write_text('{"image": "custom"}\n')

        rc = init.run_init(str(tmp_path), no_kits=True)
        assert rc == 1
        err = capsys.readouterr().err
        assert "already exists" in err
        assert "--force" in err
        assert existing.read_text() == '{"image": "custom"}\n'

    def test_refuses_when_root_devcontainer_json_exists(self, tmp_path, capsys):
        (tmp_path / ".devcontainer.json").write_text('{"image": "custom"}\n')

        rc = init.run_init(str(tmp_path), no_kits=True)
        assert rc == 1
        assert "already exists" in capsys.readouterr().err

    def test_force_overwrites_existing_and_warns_about_root_file(self, tmp_path, capsys):
        (tmp_path / ".devcontainer.json").write_text('{"image": "old"}\n')

        rc = init.run_init(str(tmp_path), no_kits=True, force=True)
        assert rc == 0
        err = capsys.readouterr().err
        assert "warning: root" in err
        written = json.loads((tmp_path / ".devcontainer" / "devcontainer.json").read_text())
        assert written["image"] == init.BASE_IMAGE

    def test_creates_base_devcontainer_without_kits(self, tmp_path, capsys):
        rc = init.run_init(str(tmp_path), no_kits=True)
        assert rc == 0

        dc_path = tmp_path / ".devcontainer" / "devcontainer.json"
        assert dc_path.is_file()
        cfg = json.loads(dc_path.read_text())
        assert cfg["name"] == tmp_path.name
        assert cfg["image"] == "mcr.microsoft.com/devcontainers/base:noble"
        assert set(cfg["features"].keys()) == set(init.DEFAULT_FEATURES.keys())
        assert not (tmp_path / ".devcontainer" / "instructions").exists()
        assert "idc: created" in capsys.readouterr().err

    def test_creates_uv_instructions_when_python_selected(self, tmp_path):
        rc = init.run_init(str(tmp_path), kits=["python", "node"])
        assert rc == 0

        dc_path = tmp_path / ".devcontainer" / "devcontainer.json"
        cfg = json.loads(dc_path.read_text())
        assert "ghcr.io/jsburckhardt/devcontainer-features/uv:1" in cfg["features"]
        assert "ghcr.io/devcontainers/features/node:1" in cfg["features"]
        assert (
            cfg["containerEnv"]["COPILOT_CUSTOM_INSTRUCTIONS_DIRS"]
            == "${containerWorkspaceFolder}/.devcontainer/instructions"
        )
        assert cfg["customizations"]["vscode"]["settings"][
            "chat.instructionsFilesLocations"
        ] == {".devcontainer/instructions": True}

        instr_path = (
            tmp_path / ".devcontainer" / "instructions" / "python-uv.instructions.md"
        )
        assert instr_path.is_file()
        content = instr_path.read_text()
        assert 'applyTo: "**"' in content
        assert "`uv`" in content
        assert "python3" in content

    def test_worktree_writes_to_main_repo(self, tmp_path, capsys):
        main_repo, worktree = _make_worktree(tmp_path)

        rc = init.run_init(str(worktree), kits=["go"])
        assert rc == 0
        assert (main_repo / ".devcontainer" / "devcontainer.json").is_file()
        assert not (worktree / ".devcontainer").exists()
        assert "targeting main repo" in capsys.readouterr().err

    def test_non_interactive_without_kit_flags_fails(self, tmp_path, monkeypatch, capsys):
        fake_in = io.StringIO("")
        fake_err = io.StringIO()
        monkeypatch.setattr("sys.stdin", fake_in)
        monkeypatch.setattr("sys.stderr", fake_err)

        rc = init.run_init(str(tmp_path))
        assert rc == 1
        assert "--kit" in fake_err.getvalue()
        assert "--no-kits" in fake_err.getvalue()

    def test_interactive_abort_writes_nothing(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("sys.stderr.isatty", lambda: True)

        with patch("indevcontainer.init.prompt_language_kits", return_value=None):
            rc = init.run_init(str(tmp_path))

        assert rc == 1
        assert not (tmp_path / ".devcontainer").exists()
        assert "idc: aborted" in capsys.readouterr().err

    def test_interactive_post_init_open_vscode(self, tmp_path, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO("1\n"))
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("sys.stderr.isatty", lambda: True)

        with (
            patch("indevcontainer.init.prompt_language_kits", return_value=["python"]),
            patch("indevcontainer.init.run_code") as m_code,
        ):
            rc = init.run_init(str(tmp_path))

        assert rc == 0
        m_code.assert_called_once_with(str(tmp_path.resolve()))

    def test_interactive_post_init_build_and_start(self, tmp_path, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO("2\n"))
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("sys.stderr.isatty", lambda: True)

        with (
            patch("indevcontainer.init.prompt_language_kits", return_value=[]),
            patch(
                "indevcontainer.shell._build_missing_container",
                return_value="abcdef123456",
            ) as m_build,
        ):
            rc = init.run_init(str(tmp_path))

        assert rc == 0
        m_build.assert_called_once_with(
            tmp_path.resolve(),
            tmp_path.resolve() / ".devcontainer" / "devcontainer.json",
        )

    def test_interactive_post_init_skip_default(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr("sys.stdin", io.StringIO("\n"))
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("sys.stderr.isatty", lambda: True)

        with (
            patch("indevcontainer.init.prompt_language_kits", return_value=[]),
            patch("indevcontainer.init.run_code") as m_code,
        ):
            rc = init.run_init(str(tmp_path))

        assert rc == 0
        m_code.assert_not_called()
        assert "idc: next steps:" in capsys.readouterr().err

    def test_no_open_skips_post_init_prompt_on_tty(self, tmp_path, monkeypatch):
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("sys.stderr.isatty", lambda: True)

        with (
            patch("indevcontainer.init.prompt_language_kits", return_value=[]),
            patch("indevcontainer.init._prompt_next_action") as m_prompt,
        ):
            rc = init.run_init(str(tmp_path), no_open=True)

        assert rc == 0
        m_prompt.assert_not_called()
