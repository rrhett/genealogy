---
name: status
description: >-
  Quick session-start research briefing. Reads AGENTS.local.md and workspace/
  scratchpads, runs genealogy stats and genealogy gaps --summary, and summarizes
  current progress, unlinked scans, and next steps.
---

# Research Status Briefing (`/status`)

Use this workflow at the start of a session (or anytime you need to orient yourself) to get a quick snapshot of the repository.

## Procedure

### 1. Read Local Context & Run Compact Diagnostics (in parallel)
- Read `AGENTS.local.md`, `workspace/TODO.md`, and `workspace/HYPOTHESES.md` (if present).
- Run a single combined CLI diagnostic:
  ```bash
  genealogy stats && genealogy gaps --summary --limit 5
  ```
- If `genealogy stats` reports unlinked artifacts, run `genealogy intake --unlinked-only`.

### 2. Present a Concise Dashboard
Summarize in a compact briefing:
- **Dataset Snapshot:** Counts of individuals (confirmed vs. tentative, living), sources, relationships, and any unlinked scans waiting in `artifacts/`.
- **Active Hypotheses & Brick Walls:** Top open items from `workspace/HYPOTHESES.md`.
- **Top Gaps & Next Steps:** Highest-priority missing records from `genealogy gaps --summary` and `workspace/TODO.md`, plus a suggested next action (e.g., `/ingest` if unlinked scans are waiting).
