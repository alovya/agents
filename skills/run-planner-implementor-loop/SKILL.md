---
name: run-planner-implementor-loop
description: Run task specifications through a standalone planner and implementor loop using the agent, pi, codex or claude CLIs. Use when the user asks for a planner/implementor loop on a topic.
---

# Run a planner and implementor loop

Use this skill when the user asks to run a task through a planner and implementor loop. One editable topic brief drives an unbounded sequence of small, independently verifiable tasks. One planner session plans and reviews throughout; each task gets a fresh implementor session, retained through its retries and correction cycles. Each turn is a separate foreground process that exits; there is no inter-agent polling, no human input between turns and no dependency on another skill. Only a `complete` verdict succeeds: `reject` advances the cycle within the task, `accept` advances to the next task and `blocked` pauses the same planner turn.

## Requirements

- Set `AGENTS_REPO_ROOT` to the repository root that contains this skill. If it is unset or empty, stop and ask the user to set it; never guess.
- Run the companion directly; never hand the workflow to another skill.
- Use Python 3.10 or newer.

## First use

A topic is configured on its first `run`. Ask the user to choose both CLI and model pairs explicitly; use established preferences only when the user has already given them, and ask whenever either pair is unknown. Each `--*-cli` value must be one of `agent`, `pi`, `codex` or `claude`. The `agent` and `codex` in the example are sample choices to replace with the user's, not defaults. Afterwards the working directory and both pairs are pinned and later runs must omit them.

Prepare the topic first; this prints only the absolute topic directory and creates just the root and its initial manifest:

```bash
runner_path="$AGENTS_REPO_ROOT/skills/run-planner-implementor-loop/run_planner_implementor_loop.py"
topic_dir=$(python3 "$runner_path" prepare --topic widget-fix) || exit 1
```

Write the objectives, context, constraints and acceptance criteria to `"$topic_dir/SPECIFICATIONS.md"`. Set `working_dir`, `planner_model` and `implementor_model` to concrete values, then run the full first-use command:

```bash
python3 "$runner_path" run --topic widget-fix --working-dir "$working_dir" \
  --planner-cli agent --planner-model "$planner_model" \
  --implementor-cli codex --implementor-model "$implementor_model"
```

A first-use configuration refusal ends with `; configuration not pinned` (for example a missing or invalid configuration value, a missing or blank root brief or a Pi bypass request). Command-line syntax errors such as an unknown flag or missing option value fail earlier during argument parsing without that suffix. Fix the cause and rerun the full first-use command above; nothing was pinned or launched. Repeating `prepare` while the topic is still unconfigured returns the same directory and changes nothing.

## Situations after the first use

Set `runner_path` as in the first-use block if this is a new shell.

### Recover a configured topic

Run this after a failure, cancellation, rejection or exhausted budget:

```bash
python3 "$runner_path" run --topic widget-fix
```

Use another budget when the user wants one:

```bash
python3 "$runner_path" run --topic widget-fix --max-cycles 3
```

Never repeat configuration options. Once pinned, the runner refuses them with a message that the topic is already pinned.

### Resume a blocked topic

A bare run on a blocked topic refuses and changes nothing. Only after the operator addresses the prerequisite or explicitly requests reassessment, acknowledge the blocker exactly once:

```bash
python3 "$runner_path" run --topic widget-fix --resume-blocked
```

This archives the blocker explanation and evidence, then saves the pending plan or review turn in the same task, cycle and sessions. Before that acknowledgement save completes, another explicit `--resume-blocked` run is still required; repeating it is safe and reuses an identical archive. After the save, a bare run is correct for every later attempt, including retries after a failed reassessment. A new block stops the topic again and needs a fresh acknowledgement.

### Change the brief while a topic is active

`prepare` refuses a topic that has already started, so do not prepare it again for more work on the same slug. To change direction on the active topic at the user's request, edit `"$topic_dir/SPECIFICATIONS.md"` directly and use the appropriate saved-state run above. The runner never copies, freezes, hashes or truncates the brief: a change applies at the next planner turn and never interrupts or reschedules an assigned implementation. Editing a completed topic changes nothing, because a completed topic refuses to run again; use a new slug for more work.

## How the workflow behaves

- A topic is a lowercase hyphen-separated slug such as `widget-fix`. It owns `$AGENTS_REPO_ROOT/.cycles/<topic>/`, holding `lock`, `topic.json`, the single chat-owned `SPECIFICATIONS.md`, the published `PLAN.md` when one exists and native `pi-sessions/` only as needed. `topic.json` alone determines progress; the runner never infers progress from directories.
- Work nests by task and cycle. `task-NN/` holds that task's plan attempts, its `PROPOSED_PLAN.md` while proposed, its `IMPLEMENTOR_PROMPT.md` once ready and its `PLANNER_FEEDBACK.md` for planning blockers. `task-NN/cycle-MM/` holds implementation and review attempts for that cycle, its `IMPLEMENTOR_FEEDBACK.md` and `PLANNER_FEEDBACK.md` and its `verdict.json`. A blocker archive `blocked-AA/` belongs directly to the blocking turn's directory, named by its originating planner attempt; numbering grows past 99.
- `PLAN.md` is a readable planning-only snapshot of delivered, current and remaining outcomes and dependencies, never execution state. Only validated planning revises it: a confirmed `ready` publishes the proposal atomically, and a later task that omits the proposal leaves it untouched. Review never revises it, including at completion. Confirmed files are immutable by convention.
- There is one native session per role lifetime: the planner keeps one session across planning, review and blocker reassessment for the whole topic; the implementor keeps one per task across its implementations in every cycle and retries, and receives a fresh session for the next task. Pinned roles and working directory are never replaced, and a lost established session stays lost.
- Each turn uses an explicit contract. All listed reads are mandatory; writes are permitted alternatives validated by outcome:
  - `plan` (planner): reads the root `SPECIFICATIONS.md` for task 01. On later tasks it also reads `PLAN.md`, the previous task's acceptance report and every implementation report of the previous task in cycle order. It writes `PROPOSED_PLAN.md`, `IMPLEMENTOR_PROMPT.md`, `PLANNER_FEEDBACK.md` and `verdict.json` in its task directory.
  - `implement` (implementor): reads this task's assignment and every earlier rejection report of this task in cycle order. Its only permitted topic write is this cycle's `IMPLEMENTOR_FEEDBACK.md`, and every implementation must write a non-blank report there even when no changes were needed. Only the implementor edits the working tree, and it never receives the brief.
  - `review` (planner): reads the root brief, `PLAN.md`, all assignment inputs and this cycle's implementation report. It writes only this cycle's `PLANNER_FEEDBACK.md` and `verdict.json`. Every review verdict requires that feedback first: `reject` means correctable work remains in this task, `accept` means this task passes with requirements remaining, `blocked` means an external prerequisite prevents progress, and `complete` means the task passes and the entire brief is satisfied after comprehensive independent verification.
  - The two plan verdicts have different required outputs. `ready` needs the self-contained assignment and, on the first task or when revising the plan, a non-blank proposal; a later task may omit the proposal only when the existing published plan still holds. `blocked` needs only a non-blank explanation in the task planner feedback. Neither verdict publishes an unvalidated draft: publication happens only from a confirmed `ready`.
  - A reassessment plan or review additionally reads the archived blocker explanation and checks the prerequisite independently.
- Every attempt also gets `<turn>-NN.handoff.json` beside its `<turn>-NN.jsonl` transcript and `<turn>-NN.stderr.txt` stderr file, plus the two `create-chat` helper files only when an `agent` role session is first created. The handoff audit is passive: it spells out the exact read and write path maps for the record, is never passed to a worker, and no worker is asked to read it or reload progress from it. Review instead receives the implementation attempts list as evidence in its prompt, and earlier cycle directories for targeted investigation. Each turn's stderr header reads `widget-fix task 01 cycle 02: review attempt 01 via claude`, or `widget-fix task 01: plan attempt 01 via claude` for a plan turn.
- Outputs are validated only after the native identity, completion and exit checks pass, so a failed native reply fails the turn even when its outputs look valid. Invalid outputs leave the same turn pending. Unconfirmed turns are retried normally in the same session once that session exists; a first launch that never created a session starts a fresh one on retry, and a captured ID from a failed first launch is retained. An established session is never replaced.
- Confirmations are durable checkpoints. A `ready` plan is published before its first implementation is dispatched, and recovering `ready` replays that publication idempotently with no further planner call. A rejection continues straight to the next cycle's implementation with no new planning. An acceptance moves to the next task's plan with a fresh implementor session. Saved state is written before the next owner directory is created, so an interrupted continuation is recovered by the next run creating that recorded directory.
- The budget counts only newly confirmed rejections for the current task within one invocation, five by default, and resets on acceptance and on each new invocation. The Nth rejection exits 1 before another cycle is allocated; a bare rerun then continues with the next cycle and a fresh allowance. Retries, blocks, acceptances and completion cost nothing. There is no automatic timeout.
- The runner refuses a topic while another runner holds its lock. Run one invocation at a time.
- Cancellation with SIGINT or SIGTERM terminates the active agent's process group before releasing the topic lock; if process-group cleanup cannot be confirmed, the runner reports a cleanup failure and releases the lock without advancing progress, so verify no agent processes remain before retrying. If the runner itself is abruptly killed with SIGKILL, the OS releases its topic lock while a separately launched agent process group may still be running; verify no agent processes remain before retrying.
- Stdout is the agent's verbatim JSONL. Stderr carries headers and diagnostics. A disconnected reader does not cancel the run.

## Handback

Exit status governs; never infer completion from files. Expected runner failures, including command-line usage errors, exit 1 with a final diagnostic line when stderr remains available. Check these rows first, in order:

- Exit 0 means the planner returned `complete`. The `complete:` line names the topic-wide `PLANNER_FEEDBACK.md` to read and summarise, for example `complete: topic widget-fix task 02 cycle 02 feedback <absolute path>`. If that line was not captured because stderr was disconnected, the run still completed: read `topic.json`, whose `next_turn` is `complete` with `current_task` and `current_cycle` naming the final cycle, and summarise that cycle's `PLANNER_FEEDBACK.md`. Never use `PLAN.md` for this.
- Exit 1 whose final line ends with `; topic already complete` means the topic completed earlier, so nothing was launched. Summarise the `PLANNER_FEEDBACK.md` that line names, and use a new slug for more work.
- Exit 1 with a `blocked:` line means an external prerequisite stopped the active turn. A blocked plan line reads `blocked: topic widget-fix task 02 plan feedback <task PLANNER_FEEDBACK.md path>`; a blocked review line names the cycle's feedback instead. Report the prerequisite from that file and stop. A bare rerun refuses with the same line and changes nothing; report that the operator must address the prerequisite or explicitly request reassessment, after which one `--resume-blocked` run acknowledges it. If stderr was disconnected, first confirm the manifest's `next_turn` is `blocked`; only then infer the owner from `implementation_attempt`: null means a blocked plan in the task directory, non-null a blocked review in the cycle directory. Once an acknowledgement is saved, the manifest shows the pending `plan` or `review` turn with `blocker_attempt` still set, and a bare run is the correct retry.
- Exit 1 saying to omit `--resume-blocked` means the flag was used outside the blocked state (including on an unconfigured topic, where nothing was pinned). Rerun without it. If an acknowledgement was already saved, the bare run is the retry.
- Exit 1 with a `budget of N cycles exhausted:` line means the last rejection is named just above it. Summarise those corrections; a bare rerun continues with the next cycle under a fresh allowance and does not plan again.
- `Topic '<slug>' has already started; cannot prepare it again.` from `prepare` means the topic is pinned, which does not by itself mean it is active: it may be complete or blocked as well as in progress. Edit the active root `SPECIFICATIONS.md` only if the user requests a change and the topic is still active, then use the appropriate saved-state run. A completed topic requires a new slug for more work.
- An invalid manifest (`Cannot read topic manifest …`), a conflicting blocker archive, a missing or blank required input or a `Directory … already exists; refusing to allocate it.` collision is an obstruction: report it verbatim and stop, without migration, deletion, overwriting or skipping. Use a new slug for incompatible topics.

Any other exit 1 reports the final stderr line. The table below maps how that line starts to what to rerun. Check the rows from top to bottom and use the first one that matches.

| Final stderr line | Rerun |
| --- | --- |
| `cancelled by SIGINT` or `cancelled by SIGTERM` | the user may have cancelled on purpose; rerun `python3 "$runner_path" run --topic widget-fix` only if they want to resume |
| ends with `; configuration not pinned` | fix the cause, then the full first-use command above |
| `Topic 'widget-fix' already pinned …; rerun without configuration options.` | the same command without configuration options |
| `Topic 'widget-fix' is already locked.` | another runner is active; tell the user and do not start a second one |
| `No topic manifest at …; run prepare --topic 'widget-fix' first.` | run `prepare`, write the brief, then the full first-use command above |
| `Cannot resume the <role> <cli> session <id>: …` or `The <role> pi session <id> was replaced: …` | the session is lost and stays lost, so every rerun reports the same thing; report it to the user and do not keep rerunning |
| `Cannot bypass permissions for the <role>: pi has no native approval-bypass flag; …` | the same command without `--<role>-bypass-permissions` |
| `the following arguments are required:` / `unrecognized arguments:` / `invalid choice:` / `expected one argument` | fix the command-line syntax and repeat the intended command; do not blindly run a bare rerun |
| `Process group … did not empty` or `Process … did not exit after SIGKILL` | verify no agent processes remain before retrying |
| `… reported invalid evidence:` | inspect the named stderr/transcript for contradictory or malformed native events before retrying |
| anything else, such as `… did not succeed: exit status …, completion …, identity …; see <stderr path>`, `… session was not established: …`, `agent create-chat exited …`, `Transcript … is not valid JSONL` or `Verdict … is not valid JSON` | report it verbatim; `python3 "$runner_path" run --topic widget-fix` retries the unconfirmed turn |

A `rejected:` line is progress, never the final line: the runner starts the next cycle straight away unless the budget runs out, in which case the budget line follows. An `accepted:` line is likewise progress toward the next task's plan. Each invocation gets its own budget, five cycles by default; add `--max-cycles 3` (or another positive integer) to a rerun only when the user wants a different budget.

## Roles, work and permissions

- The role boundaries are instruction-only, not filesystem isolation. Within the topic directory, agents write only to the permitted outputs listed for their turn. Only the implementor edits files under the working directory; the planner never does. Preserve pre-existing edits and exit cleanly when done.
- Task constraints and permissions belong in `SPECIFICATIONS.md` and the planner's `IMPLEMENTOR_PROMPT.md` and `PLANNER_FEEDBACK.md`, not in the runner.
- Permission bypass is per invocation and must be separately authorised by the user for each role: `--planner-bypass-permissions` and `--implementor-bypass-permissions`. `agent` bypass adds `--force`. Claude uses `bypassPermissions`. Pi has no native approval-bypass flag, so a Pi bypass is refused before launch. Codex normally runs with `workspace-write` sandboxing plus the topic directory; bypass disables both its sandboxing and its approvals.
- The planner reads the implementor's transcripts as diagnostic evidence but cannot see hidden reasoning, so do not promise the user any insight into it. The planner coaches the implementor only where evidence supports it: observed mistakes, stated doubts and verification gaps.
