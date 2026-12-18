---
name: track-pain-points
description: Read, record, and remove solved workflow pain points in $AGENTS_REPO_ROOT/.pain-points/.
---

# Track pain points

Use this skill to record, read, or close workflow pain points.

## Instructions

- **The `$AGENTS_REPO_ROOT/.pain-points/` directory contains all open pain points.** Create it if it does not exist, and if `$AGENTS_REPO_ROOT` is unset or empty, stop and ask the user instead of guessing.
- **To record a pain point:** write the workflow issue to a Markdown file with a sortable timestamp and a natural topic title, e.g. `2026-07-29-153000-<workflow-pain-point-title>.md`. Use the `/make-lean-linear-and-coherent` skill, preserve the reported issue and relevant context, and acknowledge the note's path.
- **To read or check pain points:** inspect `$AGENTS_REPO_ROOT/.pain-points/` and read or summarise the relevant file(s) (ask if it is unclear which note the user wants).
- **When a pain point is solved:** remove its file from `$AGENTS_REPO_ROOT/.pain-points/` and acknowledge the removed path so the directory only holds open pain points.
