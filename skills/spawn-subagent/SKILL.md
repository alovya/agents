---
name: spawn-subagent
description: Spawn a subagent via the pi, agent, codex, or claude CLI (optionally with a session to persist context) and use its results for your task.
---

# Spawn subagent

Spawn a subagent using the `pi`, `agent`, `codex`, or `claude` CLI, redirect its output to `$AGENTS_REPO_ROOT/.subagents/`, read the results, and use them for your task.

## Commands

Create `$AGENTS_REPO_ROOT/.subagents/` if it does not exist (if `$AGENTS_REPO_ROOT` is unset or empty, stop and ask the user to set it instead of guessing). Redirect stdout and stderr for every call to files in it named with a sortable timestamp and topic, e.g.:

```bash
<command> \
  > "$AGENTS_REPO_ROOT/.subagents/2026-07-29-153000-<topic>.stdout.txt" \
  2> "$AGENTS_REPO_ROOT/.subagents/2026-07-29-153000-<topic>.stderr.txt"
```

Read the `.stdout.txt` file once the subagent finishes (and `.stderr.txt` for errors or `codex`'s session ID).

Use a one-shot call by default. Use a session only when you expect follow-up turns that need persisted context.

| CLI | One-shot | With a session |
| --- | --- | --- |
| `pi` | `pi -p --no-session "<prompt>"` | `pi -p --session-id <id> "<prompt>"` (creates or resumes `<id>`) |
| `agent` | `agent -p "<prompt>"` | `id=$(agent create-chat)` then `agent -p --resume "$id" "<prompt>"` |
| `codex` | `codex exec --ephemeral "<prompt>"` | `codex exec "<prompt>"` then `codex exec resume <session-id> "<prompt>"` |
| `claude` | `claude -p --no-session-persistence "<prompt>"` | `claude -p --session-id <uuid> "<prompt>"` then `claude -p --resume <uuid> "<prompt>"` |

## Notes

- Use the CLI requested by the user; if not specified, use the one corresponding to the chatbox currently being used by the user.
