---
name: spawn-subagent
description: Spawn a subagent via the pi, agent, codex, or claude CLI with a persisted session and use its results for your task.
---

# Spawn subagent

Spawn a subagent using the `pi`, `agent`, `codex`, or `claude` CLI with a persisted session, redirect its output to `$AGENTS_REPO_ROOT/.subagents/`, read the results, and use them for your task.

## Commands

If `$AGENTS_REPO_ROOT` is unset or empty, stop and ask the user to set it. Use a fresh timestamp and topic for every turn, including resumes:

```bash
mkdir -p "$AGENTS_REPO_ROOT/.subagents"
log_path="$AGENTS_REPO_ROOT/.subagents/2026-07-29-153000-<topic>"
<command> > "$log_path.stdout.jsonl" 2> "$log_path.stderr.txt"
```

Keep the session ID for follow-up turns. For Cursor, run `id=$(agent create-chat)` once before the first turn. For Codex, use `thread_id` from the `thread.started` event.

| CLI | Start session | Resume session |
| --- | --- | --- |
| `pi` | `pi -p --mode json --session-id <id> "<prompt>"` | `pi -p --mode json --session-id <id> "<prompt>"` |
| `agent` | `agent -p --trust --output-format stream-json --resume "$id" "<prompt>"` | `agent -p --trust --output-format stream-json --resume "$id" "<prompt>"` |
| `codex` | `codex exec --json "<prompt>"` | `codex exec resume --json <session-id> "<prompt>"` |
| `claude` | `claude -p --verbose --output-format stream-json --session-id <uuid> "<prompt>"` | `claude -p --verbose --output-format stream-json --resume <uuid> "<prompt>"` |

## Read the result

Extract the final response and available metrics without reading the full stream into context. For example, with Cursor or Claude:

```bash
jq 'select(.type == "result") | {result, usage, duration_ms, total_cost_usd}' "$log_path.stdout.jsonl"
```

Cursor omits USD cost. For Codex, read the last completed `agent_message` and `turn.completed` usage (no duration or cost). Check stderr for errors.

## Notes

- Use the CLI requested by the user; if not specified, use the one corresponding to the chatbox currently being used by the user.
- Always pass `--trust` to `agent -p` when redirecting stdio, otherwise it hangs silently waiting on workspace trust. Add `--workspace <dir>` when targeting another directory and `--force` when tool approval bypass is authorised.
