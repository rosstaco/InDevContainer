---
name: pir-fleet
description: Discover, message, and coordinate with peer coding agents running in other devcontainers via the `pir` CLI (`pir list`, `pir send`, `pir read`). Use whenever the user asks to talk to, ask, query, check on, or hand off work to another project, workspace, or devcontainer agent.
---

# Peer Devcontainer Messaging (`pir`)

This devcontainer is connected to the local `pir` fleet relay, which lets you talk safely to coding agents running in other paired Orca devcontainers without exposing the host machine.

## Commands

```bash
# Check this container's fleet name
pir whoami

# Discover paired devcontainer environments and their open agent chats
pir list

# Ask a peer container's agent a question and wait for its reply (use --timeout 600 for longer tasks)
pir send <env> --timeout 600 "Your clear, specific question or request"

# Target a specific session ID (when a peer has multiple chats)
pir send <env> orca_session_id:<id> --timeout 600 "Follow-up question"

# Start a new Copilot chat automatically if the peer has no open chat yet
pir send <env> --launch --timeout 600 "Your request"

# Fire-and-forget async send, then wait/read later
pir send <env> --no-wait "Background task..."
pir wait <env> <request_id> --timeout 600
pir read <env> --limit 5
```

## Handling Long-Running Peer Turns (Async / Background)

Peer agents frequently run builds, tests, or multi-step tool calls that take several minutes. **Do not block a short synchronous shell call** waiting for a slow peer:

- **Prefer async shell or a background subagent:** Run `pir send <env> --timeout 600 "..."` in an **async bash call (`mode: "async"`)** or delegate the peer exchange to a **background subagent**. You can keep working (or end your turn and be woken automatically on completion) without risking a synchronous command timeout.
- **If a wait times out (`waitStatus=timed_out`):** Never resend the prompt — the peer is still working. Follow up with `pir wait <env> <request_id> --timeout 600` (for chat agents) or `pir read <env> --limit 5` (for terminal agents) once it finishes.
- **Parallel peer requests:** When consulting multiple containers at once, launch each `pir send --timeout 600` as an independent async shell call or background subagent so they run concurrently.

## Guidelines

- Always run `pir list` first if you are unsure of the exact target environment name or whether a chat is already open.
- Messages you send are automatically prefixed with `[from <your-env>]` (verified server-side from this container's token).
- When you receive a message starting with `[from <peer>]`, answer concisely and directly — your response is returned straight to that peer agent.
- Keep questions self-contained (do not assume the peer can read files inside *this* container's filesystem).
