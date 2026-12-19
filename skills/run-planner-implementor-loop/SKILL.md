---
name: run-planner-implementor-loop
description: Run task specifications through a standalone planner and implementor loop using the agent, pi, codex or claude CLIs. Use when the user asks for a planner/implementor loop on a topic.
---

# Run a planner and implementor loop

Use this skill when the user asks to run a task through a planner and implementor loop. The interactive chat supplies the task specifications. A planner plans once per specifications, an implementor works, and the planner reviews the work to accept it or send actionable feedback straight back to the same implementor session. Each turn is a separate foreground process that exits; there is no inter-agent polling, no human input between turns and no dependency on another skill.

## Requirements

- Set `AGENTS_REPO_ROOT` to the repository root that contains this skill. If it is unset or empty, stop and ask the user to set it; never guess.
- Run the companion directly; never hand the workflow to another skill.
- Use Python 3.10 or newer.

## First use

A topic is configured on its first `run`. Supply both explicit CLI and model pairs from the user's instructions or established preferences; ask the user when either is unknown. Each `--*-cli` value must be one of `agent`, `pi`, `codex` or `claude`. The `agent` and `codex` in the example are sample choices to replace with the user's, not defaults. Afterwards the pairs are pinned and later runs must omit them.

Set `working_dir`, `planner_model` and `implementor_model` to concrete values, then run:

```bash
runner_path="$AGENTS_REPO_ROOT/skills/run-planner-implementor-loop/run_planner_implementor_loop.py"
cycle_dir=$(python3 "$runner_path" prepare --topic widget-fix) || exit 1
# Write objectives, context, constraints and acceptance criteria to "$cycle_dir/SPECIFICATIONS.md", then:
python3 "$runner_path" run --topic widget-fix --working-dir "$working_dir" \
  --planner-cli agent --planner-model "$planner_model" \
  --implementor-cli codex --implementor-model "$implementor_model"
```

A first-use configuration refusal ends with `; configuration not pinned` (for example a missing or invalid configuration value, missing or blank specifications or a Pi bypass request). Command-line syntax errors such as an unknown flag or missing option value fail earlier during argument parsing without that suffix. Fix the cause and rerun the full first-use command above; nothing was pinned or launched.

## Situations after the first use

Set `runner_path` as in the first-use block if this is a new shell.

### Recover a configured topic

Run this after a failure, cancellation, rejection or exhausted budget:

```bash
python3 "$runner_path" run --topic widget-fix
```

Use another budget:

```bash
python3 "$runner_path" run --topic widget-fix --max-cycles 3
```

Never repeat configuration options. Once pinned, the runner refuses them with a message that the topic is already pinned.

### Prepare new or changed specifications

```bash
cycle_dir=$(python3 "$runner_path" prepare --topic widget-fix) || exit 1
```

Write the new specifications to `"$cycle_dir/SPECIFICATIONS.md"`, then run:

```bash
python3 "$runner_path" run --topic widget-fix
```

Only to supersede unfinished work, prepare with:

```bash
cycle_dir=$(python3 "$runner_path" prepare --topic widget-fix --abandon-incomplete-cycle) || exit 1
```

Then write the new specifications and run.

## How the workflow behaves

- A topic is a lowercase hyphen-separated slug such as `widget-fix`. It owns `$AGENTS_REPO_ROOT/.cycles/<topic>/`.
- Each cycle lives in `$AGENTS_REPO_ROOT/.cycles/<topic>/cycle-NN/`; numbering grows past 99.
- A cycle directory holds the files its turns produced: `SPECIFICATIONS.md`, which the chat writes as the task specifications; `IMPLEMENTOR_PROMPT.md`, which the planner writes during the plan turn of the specifications' cycle; `FEEDBACK.md` and `verdict.json`, which the planner writes during the review turn; per-attempt `<turn>-NN.jsonl`, `<turn>-NN.stderr.txt` and `<turn>-NN.handoff.json`; and, only when an `agent` role session is first created, `<turn>-NN.create-chat.stdout.txt` and `<turn>-NN.create-chat.stderr.txt`. Each turn's stderr header reads `widget-fix cycle 1: plan attempt 01 via agent`.
- There is one native session per role. The planner keeps one session across planning and review; the implementor keeps one across implementation attempts.
- The planner plans once per specifications. Later reviews only send feedback; they do not re-plan unless new specifications are prepared.
- New specifications supplement earlier specifications, and the newest take precedence where they conflict.
- Each turn uses an explicit contract with no overloaded paths:
  - `plan` (planner): reads `SPECIFICATIONS.md`, writes a self-contained `IMPLEMENTOR_PROMPT.md`.
  - `implement` without prior feedback (implementor): reads `IMPLEMENTOR_PROMPT.md`.
  - `review` without prior feedback (planner): reads `SPECIFICATIONS.md` (plus `implementation_attempts` as optional diagnostic evidence), writes `FEEDBACK.md` and `verdict.json`.
  - `implement` after rejection (implementor): reads the previous cycle's `FEEDBACK.md` (`previous_feedback_path`), which must be self-contained.
  - `review` after rejection (planner): reads `SPECIFICATIONS.md` and `previous_feedback_path` (plus `implementation_attempts`), writes the current cycle's `FEEDBACK.md` and `verdict.json`.
- Re-running `prepare` on a cycle with no started plan returns that unused prepared directory.
- The runner refuses a topic while another runner holds its lock. Run one invocation at a time.
- The default budget is five cycles per invocation. Use `--max-cycles` to choose another positive integer.
- There is no automatic timeout.
- Cancellation with SIGINT or SIGTERM terminates the active agent's process group before releasing the topic lock; if process-group cleanup cannot be confirmed, the runner reports a cleanup failure and releases the lock without advancing progress, so verify no agent processes remain before retrying. If the runner itself is abruptly killed with SIGKILL, the OS releases its topic lock while a separately launched agent process group may still be running; verify no agent processes remain before retrying.
- Validation is fail-fast. A failed native reply fails the turn even when the CLI exits zero.
- Unconfirmed turns are retried normally, not exactly once, in the same session once that session exists. A first launch that never created a session starts a fresh one on retry. An established session is never replaced.
- Do not act in the chat between turns. Each invocation runs its turns and exits.
- Stdout is the agent's verbatim JSONL. Stderr carries headers and diagnostics. A disconnected reader does not cancel the run.

## Handback

Exit status is authoritative; never infer acceptance from files. Expected runner failures, including command-line usage errors, exit 1 with a final diagnostic line when stderr remains available.

- Exit 0 means the planner accepted. Read and summarise the `FEEDBACK.md` named in the `accepted:` line.
- If that line was not captured, for example because stderr was disconnected, the run was still accepted. Find the accepted cycle in `$AGENTS_REPO_ROOT/.cycles/<topic>/topic.json`: its `next_turn` is `accepted` and its `current_cycle` names the cycle whose `FEEDBACK.md` to read. Do not use the cycle that `prepare` printed, because a continuation may accept a later cycle.
- Exit 1 whose final line starts with `accepted:` means the topic was already accepted earlier, so the runner refuses to run it again. Summarise the `FEEDBACK.md` that line names, and run `prepare` only if the user has new specifications.
- Any other exit 1 reports the final stderr line. The table below maps how that line starts to what to rerun. Check the rows from top to bottom and use the first one that matches.

| Final stderr line | Rerun |
| --- | --- |
| `budget of N cycles exhausted:` | `python3 "$runner_path" run --topic widget-fix` |
| `cancelled by SIGINT` or `cancelled by SIGTERM` | the user may have cancelled on purpose; rerun `python3 "$runner_path" run --topic widget-fix` only if they want to resume |
| ends with `; configuration not pinned` | fix the cause, then the full first-use command above |
| `Topic 'widget-fix' already pinned …; rerun without configuration options.` | the same command without configuration options |
| `Topic 'widget-fix' is already locked.` | another runner is active; tell the user and do not start a second one |
| `No topic manifest at …; run prepare --topic 'widget-fix' first.` | run `prepare`, write the specifications, then the full first-use command above |
| `Cycle directory … contains started work; pass --abandon-incomplete-cycle …` from `prepare` | `python3 "$runner_path" run --topic widget-fix`, or `prepare --topic widget-fix --abandon-incomplete-cycle` only when the user wants to supersede that work |
| `Cannot resume the <role> <cli> session <id>: …` or `The <role> pi session <id> was replaced: …` | the session is lost and stays lost, so every rerun reports the same thing; report it to the user and do not keep rerunning |
| `Cannot bypass permissions for the <role>: pi has no native approval-bypass flag; …` | the same command without `--<role>-bypass-permissions` |
| `Required input … is missing or blank.` or `Cycle directory … already exists; refusing to record cycle N.` | a rerun repeats the refusal; report it to the user and rerun only after the named file or directory is fixed |
| `the following arguments are required:` / `unrecognized arguments:` / `invalid choice:` / `expected one argument` | fix the command-line syntax and repeat the intended command; do not blindly run a bare rerun |
| `Process group … did not empty` or `Process … did not exit after SIGKILL` | verify no agent processes remain before retrying |
| `… reported invalid evidence:` | inspect the named stderr/transcript for contradictory or malformed native events before retrying |
| anything else, such as `… did not succeed: exit status …, completion …, identity …; see <stderr path>`, `… session was not established: …`, `agent create-chat exited …`, `Transcript … is not valid JSONL` or `Verdict … is not valid JSON` | report it verbatim; `python3 "$runner_path" run --topic widget-fix` retries the unconfirmed turn |

A `rejected:` line is never the final line: the runner starts the next cycle straight away. When the budget runs out, the final line is the budget line; summarise the `FEEDBACK.md` it names. Each invocation gets its own budget, five cycles by default; add `--max-cycles 3` (or another positive integer) to the rerun only when the user wants a different budget.

## Roles, work and permissions

- The role boundaries are instruction-only. Within the topic directory, agents write only to paths listed in `write_paths`. Only the implementor edits files under the working directory; the planner never does. Preserve pre-existing edits and exit cleanly when done.
- Task constraints and permissions belong in `SPECIFICATIONS.md` and the planner's `IMPLEMENTOR_PROMPT.md` / `FEEDBACK.md`, not in the runner.
- Permission bypass is per invocation and must be separately authorised by the user: `--planner-bypass-permissions` and `--implementor-bypass-permissions`.
- `agent` bypass adds `--force`. Claude uses `bypassPermissions`. Pi has no native approval-bypass flag, so a Pi bypass is refused before launch. Codex normally runs with `workspace-write` sandboxing plus the topic directory; bypass disables both its sandboxing and its approvals.
- The planner reads the implementor's transcripts as diagnostic evidence but cannot see hidden reasoning, so do not promise the user any insight into it. The planner coaches the implementor only where evidence supports it: observed mistakes, stated doubts and verification gaps.
