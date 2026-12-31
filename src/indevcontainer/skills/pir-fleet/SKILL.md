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

# Ask a peer container's agent a question and wait for its reply (default: waits up to 120s)
pir send <env> "Your clear, specific question or request"

# Target a specific session ID (when a peer has multiple chats)
pir send <env> orca_session_id:<id> "Follow-up question"

# Start a new Copilot chat automatically if the peer has no open chat yet
pir send <env> --launch "Your request"

# Fire-and-forget async send, then wait/read later
pir send <env> --no-wait "Background task..."
pir wait <env> <request_id>
pir read <env> --limit 5
```

## Guidelines

- Always run `pir list` first if you are unsure of the exact target environment name or whether a chat is already open.
- Messages you send are automatically prefixed with `[from <your-env>]`.
- When you receive a message starting with `[from <peer>]`, answer concisely and directly — your response is returned straight to that peer agent.
- Keep questions self-contained (do not assume the peer can read files inside *this* container's filesystem).
