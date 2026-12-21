---
name: wrap-up
description: >-
  End-of-session wrap-up workflow. Validates data/, updates
  workspace/HYPOTHESES.md, NEGATIVE_SEARCHES.md, and TODO.md, checks git
  status, and gives a concise session briefing with a suggested commit message.
---

# Session Wrap-Up (`/wrap-up`)

Use this workflow at the end of a research session to leave the repository clean, validated, and ready for the next session.

## Procedure

### 1. Validate, Stats & Git Status (1 shell call)
Run all end-of-session diagnostics in a single command (avoid running unbounded `genealogy gaps` during wrap-up):

```bash
genealogy validate --quiet && genealogy stats && git status --short
```

- If `build/genealogy.sqlite` exists, also refresh it (`genealogy build-db`).
- Fix any validation errors before proceeding.
- Only run `genealogy gaps --summary --limit 5` if you need gap counts to populate `workspace/TODO.md` (never run unfiltered `genealogy gaps` during wrap-up).

### 2. Update `workspace/` Scratchpads
Review what happened during this session and update only the files that changed:
- `workspace/HYPOTHESES.md` — Add new theories, mark resolved hypotheses, and note new discrepancies. If `HYPOTHESES.md` exceeds ~100 lines, move resolved entries into `workspace/archive/HYPOTHESES_RESOLVED.md` so the active file stays compact.
- `workspace/NEGATIVE_SEARCHES.md` — Log any searches that returned no results (repository/collection, search terms, date range, date searched).
- `workspace/TODO.md` — Keep to the top 3–5 concrete next lookups or tasks.

### 3. Deliver Session Briefing
Give the user a concise summary covering:
- **Added / Updated:** New or modified sources, individuals, and relationships (plus any unlinked files remaining in `artifacts/`).
- **Key Findings & Open Questions:** What was proved, conflicts logged, and new leads.
- **Next Up:** Top priorities in `workspace/TODO.md`.
- **Suggested Commit:** A ready-to-run `git add -A && git commit -m "..."` command summarizing the session.
