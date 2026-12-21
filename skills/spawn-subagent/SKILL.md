---
name: spawn-subagent
description: Spawn a subagent via the pi, agent, codex, or claude CLI with a persisted session and use its results for your task.
---

# Spawn subagent

Spawn a subagent using the `pi`, `agent`, `codex`, or `claude` CLI with a persisted session, redirect its output to `$AGENTS_REPO_ROOT/.subagents/`, read the results, and use them for your task.

## Commands

Create `$AGENTS_REPO_ROOT/.subagents/` if it does not exist (if `$AGENTS_REPO_ROOT` is unset or empty, stop and ask the user to set it instead of guessing). Redirect stdout and stderr for every call to files in it named with a sortable timestamp and topic, e.g.:

```bash
<command> \
  > "$AGENTS_REPO_ROOT/.subagents/2026-07-29-153000-<topic>.stdout.txt" \
  2> "$AGENTS_REPO_ROOT/.subagents/2026-07-29-153000-<topic>.stderr.txt"
```

Read the `.stdout.txt` file once the subagent finishes (and `.stderr.txt` for errors or `codex`'s session ID). Always run with a session so follow-up turns can reuse its context.

| CLI | Start session | Resume session |
| --- | --- | --- |
| `pi` | `pi -p --session-id <id> "<prompt>"` | `pi -p --session-id <id> "<prompt>"` |
| `agent` | `id=$(agent create-chat)` then `agent -p --trust --resume "$id" "<prompt>"` | `agent -p --trust --resume "$id" "<prompt>"` |
| `codex` | `codex exec "<prompt>"` | `codex exec resume <session-id> "<prompt>"` |
| `claude` | `claude -p --session-id <uuid> "<prompt>"` | `claude -p --resume <uuid> "<prompt>"` |

## Notes

- Use the CLI requested by the user; if not specified, use the one corresponding to the chatbox currently being used by the user.
- Always pass `--trust` to `agent -p` when redirecting stdio, otherwise it hangs silently waiting on workspace trust. Add `--workspace <dir>` when targeting another directory and `--force` when tool approval bypass is authorised.
