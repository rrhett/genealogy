---
name: ingest
description: >-
  Everyday ingestion workflow for new scans in artifacts/ and new notes or
  handoff files. Runs genealogy intake, prompts for source URLs, transcribes
  verbatim using artifact-transcription, updates data/, and validates.
---

# Ingest New Scans & Notes (`/ingest`)

Use this workflow whenever the user drops new scans into `artifacts/`, uploads record images/PDFs directly in chat, adds notes in `notes/`, or wants to process `RESEARCH_HANDOFF.md`.

## Procedure

### 1. Audit Context, Chat Uploads & Unlinked Artifacts (1 turn)
- Read `AGENTS.local.md` (if present) if not already in context.
- **If the user uploaded record image(s)/PDF(s) directly in chat:** Inspect the uploaded file(s), choose descriptive lowercase filenames (`<YYYY>_<type>_<slug>.<ext>`), and copy them safely into `artifacts/` with `genealogy add-artifact <upload_path> --name <YYYY_type_slug.ext> [--source <SOURCE_ID>]`.
- Run `genealogy intake --unlinked-only` to list unlinked files, SHA-256 digests, excluded-lead duplicate warnings, and recent Screenshots/Downloads candidates (without dumping already-linked artifacts).
  - If recent Screenshots/Downloads candidates are suggested, show the numbered list and ask which to pull via `genealogy intake --pick <numbers>` (or `grab-screenshot` / `grab-download`).
  - If any file matches an excluded lead's SHA-256, alert the user immediately and skip re-transcribing unless told otherwise.
- Check `notes/` for new user context and `RESEARCH_HANDOFF.md` if present.

### 2. Inspect Unlinked Scans & Batch-Prompt for URL, Context, and Rename
When multiple unlinked artifacts are present, inspect them in parallel and ask for any missing details in **one** concise message:
- **Rename suggestion (generic filenames like `Screenshot*.png` / `IMG_*.jpg`):** Propose descriptive filenames for `genealogy rename-artifact`.
- **Provenance URL:** Ask for any Ancestry, FamilySearch, Newspapers.com, Find a Grave, or archival URLs (recorded in `links:` via `apply` or `add-link`).
- **Context:** Which person or family branch each scan relates to (or if it is a suspected mistaken lead).

If the user approves renames, run `genealogy rename-artifact` before writing source records. If URLs/context were already provided (or the user skips them), proceed immediately.

### 3. Cross-Reference via `genealogy lookup` / `genealogy query`
- **Do NOT read raw `data/relationships.yaml` or scan `data/individuals/*.md`** just to check who already exists.
- Run `genealogy lookup --surname <SURNAME> [--year <YYYY>]` or `genealogy lookup <ID_or_name...>` (or `genealogy query "<terms>" --fts`) to retrieve existing IDs, birth/death dates, parents/spouses/children, and cited sources in one compact call.
- Only read a specific `data/individuals/<ID>.md` file if you need full narrative context to resolve a conflict.

### 4. Transcribe Verbatim & Apply Atomically (`genealogy apply`)
- Follow `artifact-transcription` for verbatim transcription rules (original language first + English translation if Spanish/Latin, editorial brackets, full household + FAN Club neighbors, *Evidence Explained* layered citation, `source_type`/`information_type`).
- Write the source record, all new/updated individuals (including proactively created direct ancestors and spouses), and all `parent_child`/`marriage` relationships in **one** `genealogy apply --stdin` call per artifact (run `genealogy schema apply` if you need the payload template):
  - `apply` automatically computes `artifact_sha256` from `artifact_path`, links `individuals_cited` ↔ `sources:` bidirectionally, deduplicates events and relationship edges, **preserves existing confirmed facts** (automatically appending conflicting dates/places under `## Recorded Discrepancies`), and runs `genealogy validate` in-process.
- Log unresolved questions or conflicting leads in `workspace/HYPOTHESES.md`.

### 5. Verify
- `genealogy apply` validates automatically by default. If you also made manual edits to `data/`, run `genealogy validate --quiet` and fix any errors before finishing.
