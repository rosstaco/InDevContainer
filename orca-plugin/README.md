# Devcontainer (idc) Orca Plugin

Integrates [`idc orca`](../README.md) directly into Orca so you can launch, switch to, and stop VS Code devcontainer workspaces without leaving a terminal open.

## What it provides

1. **Workspace Environment Recipe (`recipes/devcontainer.json`)**
   - Adds a **Devcontainer (idc)** environment recipe.
   - Creates/resumes a detached background tunnel via `idc orca --recipe-json "$ORCA_REPO_PATH"` and stops it via `idc orca --stop "$ORCA_REPO_PATH"`.
   - Use it directly from Orca's workspace creation / environment picker or in `.orca.yaml`.

2. **Status Bar Pills & Commands (`src/main.ts`)**
   - Shows a **Devcontainer** pill in Orca's bottom status bar whenever the focused workspace has a `.devcontainer/devcontainer.json` (including git worktrees) as well as inside paired remote container workspaces (**In Devcontainer**).
   - Displays live state (`Devcontainer`, `Devcontainer (Running)`, `Devcontainer (Ready)`, `In Devcontainer`).
   - Shows a compact **`CLI` / `VS Code`** launcher toggle pill right beside it to switch the per-repository launcher preference (`devcontainer up` vs `idc code`), stored in `~/.config/idc/orca.json`.
   - Shows an **Orca server version** pill (`v1.4.329` when current, or warning `v1.4.327 → 1.4.329` when behind host Orca) that clicks to run `idc orca --upgrade` and restart the in-container server.
   - Automatically hides the local host duplicate in Orca's sidebar when switching into a container workspace and unhides it when switching back to host or stopping.
   - **Devcontainer: Open Workspace in Devcontainer** (`idc.openInDevcontainer`): switches directly into the paired container workspace (creating/focusing a terminal via Orca's `terminal.reveal`), or switches back to the host workspace when clicked from inside a container.
   - **Devcontainer: Switch Launcher (devcontainer up / VS Code)** (`idc.toggleLauncher`): toggles the per-repo launcher preference between `cli` (`devcontainer up`) and `vscode` (`idc code`); when switching `CLI` → `VS Code` on an already-running container, attaches VS Code immediately without rebuilding.
   - **Devcontainer: Update Orca Server** (`idc.upgradeServer`): checks container vs. host Orca version and runs `idc orca --upgrade` to upgrade and restart the container's `orca-ide` server.
   - **Devcontainer: Open Workspace in VS Code** (`idc.openInVSCode`): opens the current workspace in VS Code via `idc code`.
   - **Devcontainer: Rebuild Devcontainer** (`idc.rebuildDevcontainer`): stops the tunnel, removes and recreates the container via `idc orca --rebuild`, and reconnects Orca + `pir`.
   - **Devcontainer: Stop Devcontainer Server** (`idc.stopDevcontainer`): unhides the local project, returns to host if needed, and runs `idc orca --stop`.

## Install

Make sure `idc` is installed and on your `PATH` (for example `~/.local/bin/idc`), then inspect and install the plugin with Orca's CLI:

```bash
orca plugin inspect ./orca-plugin
orca plugin install ./orca-plugin --approve <fingerprint>
```

For live development (auto-reload from this folder):

```bash
orca plugin dev load ./orca-plugin --approve <fingerprint>
```

## Validate & Test

```bash
orca plugin validate ./orca-plugin
orca plugin test ./orca-plugin
```
