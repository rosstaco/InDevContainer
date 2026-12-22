# Changelog

## [1.2.0](https://github.com/rosstaco/InDevContainer/compare/v1.1.0...v1.2.0) (2026-12-22)


### Features

* add idc init, container command passthrough, terminal forwarding, and clipboard bridge ([#23](https://github.com/rosstaco/InDevContainer/issues/23)) ([af149f5](https://github.com/rosstaco/InDevContainer/commit/af149f540968f2c87f2ff8e8abcd3ac63ad29e51))

## [1.1.0](https://github.com/rosstaco/InDevContainer/compare/v1.0.1...v1.1.0) (2026-06-30)


### Features

* **shell:** forward host-browser passthrough, xdg-open shim, and code bridge from connected VS Code ([#15](https://github.com/rosstaco/InDevContainer/issues/15)) ([b99902f](https://github.com/rosstaco/InDevContainer/commit/b99902f97d91dd9d424617b2de05d95f98b8a594))

## [1.0.1](https://github.com/rosstaco/InDevContainer/compare/v1.0.0...v1.0.1) (2026-06-24)


### Bug Fixes

* resolve worktrees whose recorded gitdir path exists on the host ([#13](https://github.com/rosstaco/InDevContainer/issues/13)) ([357a186](https://github.com/rosstaco/InDevContainer/commit/357a186824ecfc43d81356ddbcbb1c18d4205ffb))

## [1.0.0](https://github.com/rosstaco/dcode/compare/v0.5.1...v1.0.0) (2026-05-28)


### ⚠ BREAKING CHANGES

* `dcode .` no longer works; users must run `idc code .`. `dcode shell`, `dcode doctor`, and `dcode update` become `idc shell`, `idc doctor`, and `idc update`. The bare `dcode` (no args) used to open the current directory in VS Code; bare `idc` now prints help.
* The 'dcode' tool is no longer published. Users must uninstall the old package and install the new one:

### Features

* rename project to InDevContainer; CLI binary becomes idc ([c60ed14](https://github.com/rosstaco/dcode/commit/c60ed14020abbf8136b59b883c6842e971348b88))
* **research:** add findings on extending  with SSH agent forwarding and VS Code CLI bridge ([7d724db](https://github.com/rosstaco/dcode/commit/7d724dbc72c76e81c59ef808fa9c1b732b487413))
* restructure CLI as subcommands and add idc copilot ([78d6ed8](https://github.com/rosstaco/dcode/commit/78d6ed83556265a4c946108b59b89c0d8e6520ae))

## [0.5.1](https://github.com/rosstaco/dcode/compare/v0.5.0...v0.5.1) (2026-05-12)


### Features

* live progress spinner with streaming subprocess output ([e564cec](https://github.com/rosstaco/dcode/commit/e564cec9b8dc31ed07cc1103841481858738d3b2))
* **shell:** auto-build missing devcontainer with live build log ([9709c28](https://github.com/rosstaco/dcode/commit/9709c28a2d3b4d9263201178eecb834ea1252ef6))
* **shell:** auto-build missing devcontainer; resolve user from image metadata ([99521ac](https://github.com/rosstaco/dcode/commit/99521ac6973c539e6a5981abcc72c3977d9cec9d))

## [0.5.0](https://github.com/rosstaco/dcode/compare/v0.4.3...v0.5.0) (2026-05-08)


### Features

* add `dcode shell` subcommand ([9717596](https://github.com/rosstaco/dcode/commit/971759692ce0cc918a121e60e7bdfbc896d49126))
* add `dcode shell` subcommand ([c50d567](https://github.com/rosstaco/dcode/commit/c50d567a130be92cbc9f63c6c90918dbb8b107e4))

## [0.4.3](https://github.com/rosstaco/dcode/compare/v0.4.2...v0.4.3) (2026-04-30)


### Features

* add dcode doctor and dcode update subcommands ([34a5f1e](https://github.com/rosstaco/dcode/commit/34a5f1eff0c7be12b9479364ee6b495aec72f771))
* add doctor subcommand ([573dcfe](https://github.com/rosstaco/dcode/commit/573dcfe07544075c0cedbdfe4b7893a4e651b095))
* add update subcommand ([9434082](https://github.com/rosstaco/dcode/commit/9434082fc2aa159ef0a3ecb47bdebf71d001e08a))
* prettify doctor and update output with rich ([c02cea9](https://github.com/rosstaco/dcode/commit/c02cea9f2ef01d89cfdaff0b4a277350c37446d2))
* render each doctor section in its own panel ([746f4e3](https://github.com/rosstaco/dcode/commit/746f4e37fc60cb9f5fbbf16eae3b294b9d0e7cb7))

## [0.4.2](https://github.com/rosstaco/dcode/compare/v0.4.1...v0.4.2) (2026-04-27)


### Features

* support 'python -m dcode' invocation ([1fb9a99](https://github.com/rosstaco/dcode/commit/1fb9a991957c5f6fe08474342b2e0f5554075a14))


### Bug Fixes

* preserve JSONC and add missing distro in WSL settings; propagate exit codes ([356655d](https://github.com/rosstaco/dcode/commit/356655d86b6018e81df55d2dd51a1a86ae586608))

## Changelog

All notable changes to this project will be documented in this file.

This project follows [Conventional Commits](https://www.conventionalcommits.org/) and
versions are managed by [release-please](https://github.com/googleapis/release-please).
