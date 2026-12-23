---
name: spawn-subagent
description: Spawn a subagent via the pi, agent, codex, or claude CLI with a persisted session and use its results for your task.
---

# Spawn subagent

Use the shell CLI templates below, never a built-in `Task` tool or its model allowlist. Use the requested CLI and model without substitution. If no CLI is specified, use the one corresponding to the current chat.

## Choose permissions

Replace `<mode>` with exactly one cell below on every turn. A dash means omit the flags. Bypass requires explicit authorisation and never applies to audits. For Codex, put the flags **before** `resume`.

| CLI | Default writer | Authorised writer bypass | Read-only audit |
| --- | --- | --- | --- |
| `pi` | — | Not applicable | `--tools read,grep,find,ls --no-mcp` |
| `agent` | — | `--force` | `--mode ask` |
| `codex` | `--sandbox workspace-write` | `--dangerously-bypass-approvals-and-sandbox` | `--sandbox read-only` |
| `claude` | — | `--permission-mode bypassPermissions` | `--permission-mode plan --tools Read,Grep,Glob --strict-mcp-config` |

## Start or resume a session

Run from the requested workspace. Set `model` and `prompt` to the requested values; omit `--model "$model"` if unspecified. For pi and Claude, generate a fresh UUID as `id` once. For Cursor, run `id=$(agent create-chat)` once and keep `--trust` to avoid a workspace prompt with redirected streams. For Codex, save `thread_id` from `thread.started` as `id`.

Reuse the ID only for compatible roles in the same workspace. Never convert an `agent --mode ask` chat into a writer: Cursor keeps it read-only even when the flag is removed.

| CLI | Start session | Resume session |
| --- | --- | --- |
| `pi` | `pi -p --mode json <mode> --model "$model" --session-id "$id" "$prompt"` | Same command |
| `agent` | `agent -p --trust --output-format stream-json <mode> --model "$model" --workspace "$PWD" --resume "$id" "$prompt"` | Same command |
| `codex` | `codex exec --json <mode> --model "$model" "$prompt"` | `codex exec --json <mode> --model "$model" resume "$id" "$prompt"` |
| `claude` | `claude -p --verbose --output-format stream-json <mode> --model "$model" --session-id "$id" "$prompt"` | `claude -p --verbose --output-format stream-json <mode> --model "$model" --resume "$id" "$prompt"` |

Use the caller’s `log_dir` or the default below. If using the default and `AGENTS_REPO_ROOT` is unset or empty, stop and ask for it. Choose a unique `topic` per worker and a fresh log path for every turn, including resumes.

```bash
log_dir="${log_dir:-$AGENTS_REPO_ROOT/.subagents}"
mkdir -p "$log_dir"
log_path="$log_dir/$(date -u +%Y-%m-%d-%H%M%S)-$topic"
<command> > "$log_path.stdout.jsonl" 2> "$log_path.stderr.txt"
```

## Verify the result

Require exit status zero. Use `jq` on `"$log_path.stdout.jsonl"` to check the session, requested model and completion before using the response. On failure or mismatch, check `"$log_path.stderr.txt"` and report the error.

- `agent` and `claude`: match `session_id` and `model` in `system/init`. Require a final `result` with `is_error == false`.
- `pi`: match `id` in `session` (no model there). Verify `message.model` on assistant `message_end` events and require the final `message.stopReason == "stop"`.
- `codex`: match `thread_id` in `thread.started` and require `turn.completed`. The start event omits the model; check `--model` without claiming runtime confirmation.

Extract only the final answer. Leave token and cost accounting in the logs unless explicitly requested. Pick the matching filter:

```bash
jq -r 'select(.type == "result") | .result' "$log_path.stdout.jsonl"
jq -sr 'map(select(.type == "message_end" and .message.role == "assistant")) | last.message.content[] | select(.type == "text").text' "$log_path.stdout.jsonl"
jq -sr 'map(select(.type == "item.completed" and .item.type == "agent_message")) | last.item.text' "$log_path.stdout.jsonl"
```
