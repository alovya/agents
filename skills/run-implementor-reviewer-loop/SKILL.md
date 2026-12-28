---
name: run-implementor-reviewer-loop
description: Run a specification through a continuous implementor and reviewer loop using the agent, pi, codex or claude CLIs. Use when the user asks for an implementor/reviewer loop on a topic.
---

# Run an implementor and reviewer loop

One `SPECIFICATIONS.md` drives alternating implementor and reviewer turns in flat cycles, with no upfront planning turn and no task decomposition. Either role may delegate heavy work to one shared subagent CLI. Each turn is a separate foreground process that exits; there is no polling and no human input between turns. Only the reviewer's `accept` succeeds.

## Requirements

- Set `AGENTS_REPO_ROOT` to the repository root containing this skill; if unset or empty, stop and ask the user to set it, never guess.
- Run the companion directly; never hand the workflow to another skill. Use Python 3.10 or newer.
- Use a git working tree. If it contains `AGENTS_REPO_ROOT`, ensure git ignores `.cycles/` and `.subagents/` so the runner’s own files do not trigger the review guard.

## First use

A topic is configured on its first `run`. Ask the user to choose the implementor and reviewer CLI and model pairs explicitly; use established preferences only when already given, and ask whenever either pair is unknown. Each `--*-cli` value must be one of `agent`, `pi`, `codex` or `claude`. The recommended subagent pair is `--subagent-cli agent --subagent-model muse-ember-1.1-high`; supply both subagent flags or neither, never only one. Afterwards the working directory and all pairs are pinned and later runs must omit them.

Prepare the topic first. This creates the topic directory, `lock` and the initial `topic.json`, then prints only the absolute directory path:

```bash
runner_path="$AGENTS_REPO_ROOT/skills/run-implementor-reviewer-loop/run_implementor_reviewer_loop.py"
topic_dir=$(python3 "$runner_path" prepare --topic widget-fix) || exit 1
```

Write the objectives, context, constraints and acceptance criteria to `"$topic_dir/SPECIFICATIONS.md"`. Set `working_dir`, `implementor_model` and `reviewer_model` to concrete values, then run the full first-use command (add the recommended subagent pair above only if the user chooses subagents):

```bash
python3 "$runner_path" run --topic widget-fix --working-dir "$working_dir" \
  --implementor-cli agent --implementor-model "$implementor_model" \
  --reviewer-cli agent --reviewer-model "$reviewer_model"
```

If configuration fails, fix the cause and rerun the full first-use command. Repeating `prepare` while unconfigured returns the same directory. Once `topic.json` has a non-null `working_dir`, use a bare run instead, even if the first worker failed.

## Later runs

Set `runner_path` as above if this is a new shell. Recover any configured topic (after failure, cancellation, rejection or exhausted budget) with a bare run, optionally with another budget (`--max-cycles 3`; default 13):

```bash
python3 "$runner_path" run --topic widget-fix
```

Never repeat configuration options once pinned; the runner refuses them as already pinned. A bare run on a blocked topic refuses and changes nothing: only after the operator addresses the prerequisite or explicitly requests reassessment, acknowledge it exactly once with `python3 "$runner_path" run --topic widget-fix --resume-blocked`, which archives `blocked-AA/` and re-enters `review`; repeating it before the acknowledgement saves is safe. To change direction on an active topic, edit `"$topic_dir/SPECIFICATIONS.md"` directly (`prepare` refuses a started topic); a completed topic refuses to run again, so use a new slug for more work.

## How the workflow behaves

- A topic is a lowercase hyphen-separated slug owning `$AGENTS_REPO_ROOT/.cycles/<topic>/` (`lock`, `topic.json`, `SPECIFICATIONS.md`, native `pi-sessions/` only when a role uses pi, and flat `cycle-MM/` directories). `topic.json` alone determines progress. Subagent logs live separately under `$AGENTS_REPO_ROOT/.subagents/<topic>/cycle-MM/{implementor,reviewer}/`.
- One native session per role lasts the whole topic, reused across cycles and retries. Each cycle streams and records attempts as `implement-NN.{jsonl,stderr.txt}` and `review-NN.{jsonl,stderr.txt}`. The implementor writes nothing inside the topic directory; the reviewer never edits the working tree.
- The runner compares git status, `HEAD`, staged and unstaged diffs and the contents of non-ignored untracked files before and after review. If they differ, it prints the delta, leaves `next_turn` at `review`, exits 1 and never auto-reverts. Ask the operator to inspect and resolve the changes before retrying. Ignored caches do not trigger the guard.
- Every review first writes concrete, numbered `REVIEWER_FEEDBACK.md`, then `verdict.json`: `accept` finishes, `reject` advances to the next cycle's implementor turn (stopping at `--max-cycles` rejections per invocation), and `blocked` pauses until `--resume-blocked`. Failed or invalid turns leave `next_turn` unchanged for a bare-rerun retry in the same session. There is no automatic timeout; cancellation kills the active process group.
- Authorise bypass separately on each invocation with `--implementor-bypass-permissions`, `--reviewer-bypass-permissions` or `--subagent-bypass-permissions`. The last flag applies only to the implementor's delegated writer. Never request bypass for a role using `pi` or an unconfigured subagent. A `pi` parent can still delegate to an authorised `agent` writer with bypass.

## Role prompts and delegation

Both roles and their subagents use `/reread-agents-md` to read `$AGENTS_REPO_ROOT/AGENTS.md` afresh and follow its engineering and testing standards. When present, the file comes first in each role’s reading list so CLIs that do not expand slash commands can read it directly.

The implementor owns architecture, integration and final checks. Without subagents it owns edits directly; when delegation is configured it acts as an orchestrator — delegating discovery, subsystem production code, focused tests, simplification, repairs and documentation to one persistent writer subagent reused across cycles, limiting direct edits to tiny integration fixes. It implements in cycle one and fixes or rebuts numbered findings with evidence in later cycles. Changes stay unstaged and uncommitted unless instructed otherwise.

The reviewer receives `HEAD` and short git status including untracked files. If truncated, rerun `git status --short --untracked-files=all` before starting the review. When delegation is configured, it acts as a review orchestrator — doing an initial light-touch review itself to identify the load-bearing/highest-risk review areas, then delegating as much bulk reading as possible (diff inspection, targeted/scoped codebase/test audits, verification checks and raw transcript triage) to one persistent read-only subagent reused across cycles, and saving overall judgement, verification of key findings and writing the final review for itself. It diagnoses mistakes from transcripts (including wasted solo reads or edits when delegation is configured) and cites unresolved findings by original cycle and sub-bullet.

When delegation is configured, follow `/spawn-subagent` for shell commands, permissions, session reuse, logging and stream verification. The runner adds `$AGENTS_REPO_ROOT/skills/spawn-subagent/SKILL.md` to both reading lists when present and supplies the CLI, model, workspace, log directory and authorised modes.

Each role maintains one persistent subagent session for the topic rather than spawning parallel subagents. The implementor's subagent is a writer; the reviewer's subagent is read-only. If delegation fails, the implementor stops and reports the error; the reviewer returns `blocked`. Never substitute models or silently proceed solo.

## Handback

Exit status governs; never infer completion from files. Acceptance diagnostics go to stdout alongside the live worker stream. Other diagnostics go to stderr. Runner failures exit 1; argument syntax errors exit 2.

- Exit 0: the reviewer accepted. The `accepted: topic <slug> cycle <MM> feedback <path>` line names the final `REVIEWER_FEEDBACK.md` to summarise. A rerun then refuses with `topic already accepted`; summarise that feedback and use a new slug for more work.
- `blocked:` line: report the prerequisite from the named feedback file and stop; a bare rerun refuses until one `--resume-blocked` acknowledgement after the operator acts.
- `budget of N cycles exhausted:` line: summarise the named rejection; a bare rerun continues with the next cycle and a fresh budget.
- Configuration, lock, cancelled, lost-session and usage errors: report the final stderr line verbatim. Rerun bare only for a failed turn or cancellation the user wants resumed; fix pinned-configuration, pi-bypass and syntax errors instead of blindly rerunning. A lost pinned session stays lost; report it and stop.

Any other exit 1: report the final stderr line verbatim and stop unless it clearly invites a bare rerun of the unconfirmed turn.
