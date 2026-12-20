---
name: assume-no-prior-context
description: Explain from a clear starting point so a reader with no memory of earlier turns, decisions, or internal jargon can understand on their own.
---

# Assume no prior context

Use this skill to lay out the starting point and context of a concept, behaviour, situation or problem for a reader who does not hold earlier state in their head.

## Principles

**State the initial conditions and context clearly and completely.** It is impossible to reason about something unless we know where we are starting from: without knowing its initial conditions and context, we cannot understand how it proceeds or what matters most. State all relevant initial conditions and facts before explaining or describing it.

**Never rely on the reader's memory.** Do not cite earlier questions, PRs, commits, or turns by shorthand (e.g. "per Q41", "as settled earlier"); restate the relevant rule or fact directly in plain English. Define every internal term, acronym, or backticked code symbol on first use — or replace it with plain English.

**Name who acts on whom, and in what order.** Spell out the concrete actors (user, command, stage, function, file) and the chain of actions between them ("A calls B, which writes X, which C later reads") instead of referring vaguely to "both routes", "downstream configs", or "the caller".
