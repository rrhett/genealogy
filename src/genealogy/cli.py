"""Command-line interface (`genealogy`) for validation, intake, pipelines, and archival search."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from genealogy import __version__
from genealogy.analysis import (
    build_family_report_markdown,
    compute_dna_corroboration,
    compute_kinship,
    compute_land_tracts,
    compute_pedigree_collapse,
    compute_place_profile,
    compute_research_gaps,
    list_places_summary,
)
from genealogy.apis.chronicling_america import search_newspapers
from genealogy.apis.nara import search_nara
from genealogy.apis.wikitree import (
    get_wikitree_ancestors,
    get_wikitree_profile,
    search_wikitree_person,
)
from genealogy.completion import generate_completion
from genealogy.constraints import evaluate_all_constraints
from genealogy.db import build_sqlite, lookup_records, run_sql_query, search_fts
from genealogy.gedcom import export_gedcom, import_gedcom
from genealogy.intake import (
    AddArtifactResult,
    GrabScreenshotResult,
    RecentArtifactCandidate,
    add_artifact,
    grab_candidates_by_indices,
    grab_download,
    grab_screenshot,
    parse_pick_selection,
    rename_artifact,
    scaffold_unlinked_sources,
    scan_artifacts,
    suggest_recent_artifacts,
)
from genealogy.loader import load_dataset
from genealogy.mutations import add_relationship_edge, apply_batch, parse_payload_text
from genealogy.schema import get_schema_json, render_schema_template
from genealogy.timeline import build_timeline_markdown, render_tree
from genealogy.urls import add_link_to_source
from genealogy.validator import validate_dataset
from genealogy.viewer import export_viewer_html, serve_viewer
from genealogy.workspace import init_workspace, is_workspace_dir, upgrade_workspace


def _cmd_validate(args: argparse.Namespace) -> int:
    report = validate_dataset(args.root, skip_artifacts=args.skip_artifacts)
    passed = report.is_valid(strict=args.strict)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    elif args.quiet:
        status = "PASS" if passed else "FAIL"
        print(
            f"{status}: {report.individuals_count} individuals, "
            f"{report.sources_count} sources, "
            f"{report.relationships_count} relationships "
            f"({len(report.errors)} error(s), {len(report.warnings)} warning(s))"
        )
        if not passed:
            shown = report.issues if args.strict else report.errors
            for issue in shown:
                loc = f" ({issue.path})" if issue.path else ""
                print(f"  [{issue.severity.upper()}] {issue.code}{loc}: {issue.message}")
    else:
        print(
            f"Validated {report.root}: "
            f"{report.individuals_count} individuals, "
            f"{report.sources_count} sources, "
            f"{report.relationships_count} relationships"
        )
        for issue in report.issues:
            loc = f" ({issue.path})" if issue.path else ""
            print(f"  [{issue.severity.upper()}] {issue.code}{loc}: {issue.message}")
        if not report.issues:
            print("  All checks passed with 0 errors and 0 warnings.")
        else:
            print(
                f"Summary: {len(report.errors)} error(s), {len(report.warnings)} warning(s)."
            )
    return 0 if passed else 1


def _format_mtime(mtime: float) -> str:
    stamp = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
    delta = max(0, int(time.time() - mtime))
    if delta < 60:
        age = "just now"
    elif delta < 3600:
        age = f"{delta // 60}m ago"
    elif delta < 86400:
        age = f"{delta // 3600}h ago"
    else:
        age = f"{delta // 86400}d ago"
    return f"{stamp}, {age}"


def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def _candidate_to_dict(c: RecentArtifactCandidate) -> dict[str, Any]:
    return {
        "kind": c.kind,
        "path": str(c.path),
        "name": c.path.name,
        "mtime": c.mtime,
        "size_bytes": c.size_bytes,
        "already_in_artifacts": c.already_in_artifacts,
        "existing_rel_path": c.existing_rel_path,
        "genealogy_hint": c.genealogy_hint,
        "newer_than_latest_artifact": c.newer_than_latest_artifact,
        "suggested_command": c.suggested_command,
    }


def _grab_result_to_dict(res: GrabScreenshotResult, *, dry_run: bool) -> dict[str, Any]:
    return {
        "source_path": str(res.source_path),
        "dest_path": str(res.dest_path),
        "rel_path": res.rel_path,
        "sha256": res.sha256,
        "already_exists": res.already_exists,
        "existing_rel_path": res.existing_rel_path,
        "excluded_matches": res.excluded_matches,
        "dry_run": dry_run,
    }


def _print_grab_result(
    res: GrabScreenshotResult,
    *,
    label: str,
    kind: str,
    dry_run: bool,
) -> None:
    if res.already_exists:
        print(f"{label} already present in artifacts/: {res.existing_rel_path}")
        print(f"  Source: {res.source_path}")
        print(f"  SHA256: {res.sha256}")
    else:
        verb = "Would copy" if dry_run else "Copied"
        print(f"{verb} {kind} -> {res.rel_path}")
        print(f"  From:   {res.source_path}")
        print(f"  To:     {res.dest_path}")
        print(f"  SHA256: {res.sha256}")

    if res.excluded_matches:
        print(f"WARNING — {label} matches previously EXCLUDED mistaken lead(s):")
        for m in res.excluded_matches:
            print(
                f"  {m['source_id']} (excluded for: {m['excluded_for'] or 'n/a'} — {m['reason']})"
            )


def _print_recent_suggestions(
    candidates: list[RecentArtifactCandidate],
    *,
    header: str,
    pick_hint: str,
) -> None:
    if not candidates:
        print(
            "  No recent candidate files found in default Screenshots or Downloads folders "
            "(use `genealogy grab-screenshot --from <path>` or `genealogy grab-download --from <path>`)."
        )
        return

    print(header)
    for idx, cand in enumerate(candidates, start=1):
        tags: list[str] = []
        if cand.already_in_artifacts:
            tags.append(f"already in {cand.existing_rel_path}")
        else:
            if cand.newer_than_latest_artifact:
                tags.append("newer than artifacts/")
            if cand.genealogy_hint:
                tags.append("genealogy match")
        tag_str = f" [{', '.join(tags)}]" if tags else ""
        print(
            f"  {idx}. [{cand.kind}] {cand.path.name} "
            f"({_format_mtime(cand.mtime)}, {_format_size(cand.size_bytes)}){tag_str}"
        )
        print(f"     {cand.path}")

    uncopied = [c for c in candidates if not c.already_in_artifacts]
    if uncopied:
        recommended = next(
            (c for c in uncopied if c.newer_than_latest_artifact and c.genealogy_hint),
            next(
                (c for c in uncopied if c.newer_than_latest_artifact),
                next((c for c in uncopied if c.genealogy_hint), uncopied[0]),
            ),
        )
        rec_idx = candidates.index(recommended) + 1
        print(f"Suggested copy: {recommended.suggested_command}")
        print(f"Or copy by number: {pick_hint.format(n=rec_idx)} (e.g. 1,3)")
    else:
        print("All recent files above are already present in artifacts/.")


def _cmd_intake(args: argparse.Namespace) -> int:
    if args.pick is not None and args.pick != "":
        candidates = suggest_recent_artifacts(args.root, limit=5)
        try:
            indices = parse_pick_selection(args.pick, len(candidates))
            results = grab_candidates_by_indices(
                args.root,
                indices,
                kind="all",
                limit=5,
                dry_run=args.dry_run,
            )
        except (FileNotFoundError, FileExistsError, ValueError) as exc:
            print(f"intake --pick error: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps([_grab_result_to_dict(r, dry_run=args.dry_run) for r in results], indent=2))
            return 0
        for r in results:
            _print_grab_result(r, label="Artifact", kind="recent file", dry_run=args.dry_run)
        if not args.dry_run:
            report = scan_artifacts(args.root)
            print(
                f"\nArtifacts under {report.root / 'artifacts'}: "
                f"{len(report.artifacts)} total, {len(report.linked)} linked, {len(report.unlinked)} unlinked"
            )
        return 0

    report = scan_artifacts(args.root)
    unlinked_only = getattr(args, "unlinked_only", False)
    no_suggestions = getattr(args, "no_suggestions", False)
    display_artifacts = [
        a
        for a in report.artifacts
        if (not unlinked_only) or (not a.linked_sources) or a.hash_mismatches or a.excluded_matches
    ]
    if args.json and not args.scaffold:
        data: dict[str, Any] = {
            "root": str(report.root),
            "total_artifacts": len(report.artifacts),
            "linked_count": len(report.linked),
            "unlinked_count": len(report.unlinked),
            "duplicates": report.duplicates,
            "excluded_duplicates": report.excluded_duplicates,
            "artifacts": [
                {
                    "path": a.rel_path,
                    "size_bytes": a.size_bytes,
                    "sha256": a.sha256,
                    "linked_sources": a.linked_sources,
                    "hash_mismatches": a.hash_mismatches,
                    "excluded_matches": a.excluded_matches,
                }
                for a in display_artifacts
            ],
        }
        if not no_suggestions:
            if not report.unlinked:
                candidates = suggest_recent_artifacts(args.root, limit=5)
                data["suggestions"] = [_candidate_to_dict(c) for c in candidates]
                newer = [c for c in candidates if c.newer_than_latest_artifact]
                if newer:
                    data["newer_candidates"] = [_candidate_to_dict(c) for c in newer]
            else:
                candidates = suggest_recent_artifacts(args.root, limit=5)
                newer = [c for c in candidates if c.newer_than_latest_artifact]
                if newer:
                    data["newer_candidates"] = [_candidate_to_dict(c) for c in newer]
        print(json.dumps(data, indent=2))
        return 0

    print(
        f"Artifacts under {report.root / 'artifacts'}: "
        f"{len(report.artifacts)} total, {len(report.linked)} linked, {len(report.unlinked)} unlinked"
    )
    for art in display_artifacts:
        status = f"linked -> {', '.join(art.linked_sources)}" if art.linked_sources else "UNLINKED"
        mismatch = f" [HASH MISMATCH: {', '.join(art.hash_mismatches)}]" if art.hash_mismatches else ""
        ex_flag = (
            f" [DUPLICATE OF EXCLUDED LEAD: {', '.join(m['source_id'] for m in art.excluded_matches)}]"
            if art.excluded_matches
            else ""
        )
        print(f"  {art.rel_path}  sha256={art.sha256[:12]}...  ({status}){mismatch}{ex_flag}")
    if unlinked_only and len(display_artifacts) < len(report.artifacts):
        omitted = len(report.artifacts) - len(display_artifacts)
        print(f"  ({omitted} linked artifact(s) omitted; drop --unlinked-only to list all)")

    if report.excluded_duplicates:
        print("WARNING — Artifact matches previously EXCLUDED mistaken lead(s):")
        for ed in report.excluded_duplicates:
            print(
                f"  {ed['artifact']} matches {ed['source_id']} "
                f"(excluded for: {ed['excluded_for'] or 'n/a'} — {ed['reason']})"
            )

    if report.duplicates:
        print("Duplicate artifacts detected (identical SHA-256):")
        for h, paths in report.duplicates.items():
            print(f"  {h[:12]}...: {', '.join(paths)}")

    if args.scaffold:
        try:
            created = scaffold_unlinked_sources(
                args.root,
                dry_run=args.dry_run,
                url=args.url,
                link_note=args.link_note,
            )
        except ValueError as exc:
            print(f"Intake error: {exc}", file=sys.stderr)
            return 1
        if not created:
            print("No unlinked artifacts to scaffold.")
        else:
            verb = "Would create" if args.dry_run else "Created"
            for sid, dest in created:
                print(f"  {verb} {sid} -> {dest}")

    if not no_suggestions and not report.unlinked:
        state_msg = (
            "No artifacts found in artifacts/."
            if not report.artifacts
            else "No unlinked artifacts found in artifacts/."
        )
        print(
            f"\n{state_msg} You can pull in a recent file with "
            "`genealogy grab-screenshot` or `genealogy grab-download`."
        )
        candidates = suggest_recent_artifacts(args.root, limit=5)
        _print_recent_suggestions(
            candidates,
            header="Most recent files by timestamp (Screenshots & Downloads):",
            pick_hint="genealogy intake --pick {n}",
        )
        if args.pick == "" and candidates:
            try:
                raw_choice = input("Copy which file(s)? (e.g. 1, 1,3, or Enter to skip): ").strip()
            except EOFError:
                raw_choice = ""
            if raw_choice:
                try:
                    indices = parse_pick_selection(raw_choice, len(candidates))
                    results = grab_candidates_by_indices(
                        args.root,
                        indices,
                        kind="all",
                        limit=5,
                        dry_run=args.dry_run,
                    )
                except (FileNotFoundError, FileExistsError, ValueError) as exc:
                    print(f"intake --pick error: {exc}", file=sys.stderr)
                    return 1
                for r in results:
                    _print_grab_result(r, label="Artifact", kind="recent file", dry_run=args.dry_run)
    elif not no_suggestions and report.unlinked:
        candidates = suggest_recent_artifacts(args.root, limit=5)
        newer = [c for c in candidates if c.newer_than_latest_artifact]
        if newer:
            print(
                "\nNewer files found in Screenshots/Downloads "
                "(newer than latest file in artifacts/):"
            )
            _print_recent_suggestions(
                newer,
                header="Recent files newer than artifacts/:",
                pick_hint="genealogy intake --pick {n}",
            )
    return 0


def _cmd_grab_artifact(args: argparse.Namespace, *, kind: str) -> int:
    cmd_name = f"grab-{kind}"
    label = "Screenshot" if kind == "screenshot" else "Download"

    if getattr(args, "list_only", False):
        try:
            candidates = suggest_recent_artifacts(
                args.root,
                kind=kind,
                limit=5,
                explicit_from=args.source,
            )
        except FileNotFoundError as exc:
            print(f"{cmd_name} error: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps([_candidate_to_dict(c) for c in candidates], indent=2))
            return 0
        _print_recent_suggestions(
            candidates,
            header=f"Most recent {kind}s by timestamp:",
            pick_hint=f"genealogy {cmd_name} {{n}}",
        )
        return 0

    pick_tokens: list[str] = []
    if getattr(args, "pick", None):
        pick_tokens.append(args.pick)
    if getattr(args, "picks", None):
        pick_tokens.extend(args.picks)

    if pick_tokens:
        try:
            candidates = suggest_recent_artifacts(
                args.root,
                kind=kind,
                limit=5,
                explicit_from=args.source,
            )
            indices = parse_pick_selection(pick_tokens, len(candidates))
            results = grab_candidates_by_indices(
                args.root,
                indices,
                kind=kind,
                limit=5,
                explicit_from=args.source,
                name=args.name,
                dry_run=args.dry_run,
            )
        except (FileNotFoundError, FileExistsError, ValueError) as exc:
            print(f"{cmd_name} error: {exc}", file=sys.stderr)
            return 1

        if args.json:
            payload = (
                _grab_result_to_dict(results[0], dry_run=args.dry_run)
                if len(results) == 1
                else [_grab_result_to_dict(r, dry_run=args.dry_run) for r in results]
            )
            print(json.dumps(payload, indent=2))
            return 0

        for r in results:
            _print_grab_result(r, label=label, kind=kind, dry_run=args.dry_run)
        return 0

    grab_fn = grab_screenshot if kind == "screenshot" else grab_download
    try:
        res = grab_fn(
            args.root,
            source=args.source,
            name=args.name,
            dry_run=args.dry_run,
        )
    except (FileNotFoundError, FileExistsError, ValueError) as exc:
        print(f"{cmd_name} error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(_grab_result_to_dict(res, dry_run=args.dry_run), indent=2))
        return 0

    _print_grab_result(res, label=label, kind=f"latest {kind}", dry_run=args.dry_run)
    return 0


def _cmd_grab_screenshot(args: argparse.Namespace) -> int:
    return _cmd_grab_artifact(args, kind="screenshot")


def _cmd_grab_download(args: argparse.Namespace) -> int:
    return _cmd_grab_artifact(args, kind="download")


def _add_artifact_result_to_dict(res: AddArtifactResult, *, dry_run: bool) -> dict[str, Any]:
    return {
        "source_path": str(res.source_path),
        "dest_path": str(res.dest_path),
        "rel_path": res.rel_path,
        "sha256": res.sha256,
        "already_exists": res.already_exists,
        "existing_rel_path": res.existing_rel_path,
        "excluded_matches": res.excluded_matches,
        "linked_source_id": res.linked_source_id,
        "source_updated": res.source_updated,
        "dry_run": dry_run,
    }


def _cmd_add_artifact(args: argparse.Namespace) -> int:
    try:
        res = add_artifact(
            args.root,
            args.src_path,
            name=args.name,
            source_id=args.source,
            dry_run=args.dry_run,
        )
    except (FileNotFoundError, FileExistsError, ValueError) as exc:
        print(f"add-artifact error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(_add_artifact_result_to_dict(res, dry_run=args.dry_run), indent=2))
        return 0

    if res.already_exists:
        print(f"Artifact already present in artifacts/: {res.existing_rel_path}")
        print(f"  Source: {res.source_path}")
        print(f"  SHA256: {res.sha256}")
    else:
        verb = "Would add" if args.dry_run else "Added"
        print(f"{verb} artifact -> {res.rel_path}")
        print(f"  From:   {res.source_path}")
        print(f"  To:     {res.dest_path}")
        print(f"  SHA256: {res.sha256}")

    if res.linked_source_id:
        if res.source_updated:
            link_verb = "Would link" if args.dry_run else "Linked"
            print(f"  {link_verb} source: {res.linked_source_id}")
        else:
            print(f"  Source already linked: {res.linked_source_id}")

    if res.excluded_matches:
        print("WARNING — Artifact matches previously EXCLUDED mistaken lead(s):")
        for m in res.excluded_matches:
            print(
                f"  {m['source_id']} (excluded for: {m['excluded_for'] or 'n/a'} — {m['reason']})"
            )

    return 0


def _cmd_rename_artifact(args: argparse.Namespace) -> int:
    try:
        res = rename_artifact(
            args.root,
            args.old_path,
            args.new_name,
            dry_run=args.dry_run,
        )
    except (FileNotFoundError, FileExistsError, ValueError) as exc:
        print(f"rename-artifact error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(
            json.dumps(
                {
                    "old_rel_path": res.old_rel_path,
                    "new_rel_path": res.new_rel_path,
                    "old_abs_path": str(res.old_abs_path),
                    "new_abs_path": str(res.new_abs_path),
                    "sha256": res.sha256,
                    "updated_sources": res.updated_sources,
                    "dry_run": args.dry_run,
                },
                indent=2,
            )
        )
        return 0

    if res.old_rel_path == res.new_rel_path:
        print(f"Artifact already named {res.new_rel_path}")
        return 0

    verb = "Would rename" if args.dry_run else "Renamed"
    print(f"{verb} {res.old_rel_path} -> {res.new_rel_path}")
    print(f"  SHA256: {res.sha256}")
    if res.updated_sources:
        sverb = "Would update" if args.dry_run else "Updated"
        print(f"  {sverb} artifact_path in source(s): {', '.join(res.updated_sources)}")
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    ds = load_dataset(args.root)
    intake = scan_artifacts(args.root)
    by_status = Counter(i.data.status for i in ds.individuals.values())
    living_count = sum(1 for i in ds.individuals.values() if i.data.living)
    by_rec_type = Counter(s.data.record_type for s in ds.sources.values())
    by_rel_type = Counter(r.type for r in ds.relationships)

    summary = {
        "root": str(ds.root),
        "individuals": {
            "total": len(ds.individuals),
            "by_status": dict(by_status),
            "living": living_count,
        },
        "sources": {
            "total": len(ds.sources),
            "by_record_type": dict(by_rec_type),
        },
        "relationships": {
            "total": len(ds.relationships),
            "by_type": dict(by_rel_type),
        },
        "artifacts": {
            "total": len(intake.artifacts),
            "linked": len(intake.linked),
            "unlinked": len(intake.unlinked),
        },
        "load_errors": len(ds.load_errors),
    }

    if args.json:
        print(json.dumps(summary, indent=2))
        return 0

    print(f"Workspace: {ds.root}")
    print(
        f"  Individuals:   {len(ds.individuals)} "
        f"(confirmed={by_status.get('confirmed', 0)}, "
        f"tentative={by_status.get('tentative', 0)}, "
        f"hypothetical={by_status.get('hypothetical', 0)}, "
        f"living={living_count})"
    )
    print(f"  Sources:       {len(ds.sources)} ({dict(by_rec_type) or 'none'})")
    print(f"  Relationships: {len(ds.relationships)} ({dict(by_rel_type) or 'none'})")
    print(
        f"  Artifacts:     {len(intake.artifacts)} "
        f"(linked={len(intake.linked)}, unlinked={len(intake.unlinked)})"
    )
    if ds.load_errors:
        print(f"  Load errors:   {len(ds.load_errors)} (run `genealogy validate` for details)")
    return 0


def _cmd_build_db(args: argparse.Namespace) -> int:
    out = build_sqlite(args.root, args.out)
    print(f"Built SQLite database: {out}")
    return 0


def _cmd_query(args: argparse.Namespace) -> int:
    try:
        if args.fts:
            rows = search_fts(args.root, args.query, limit=args.limit)
        else:
            rows = run_sql_query(args.root, args.query)
    except Exception as exc:
        print(f"Query error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(rows, indent=2))
        return 0

    if not rows:
        print("No matching rows.")
        return 0

    for row in rows:
        if args.fts:
            print(f"[{row['entity_type']}] {row['entity_id']} — {row['title']}")
            if row.get("snippet"):
                print(f"    {row['snippet']}")
        elif args.compact:
            parts = [f"{k}={v}" for k, v in row.items() if v not in (None, "", "[]", "{}")]
            print(" | ".join(parts))
        else:
            print(json.dumps(row))
    return 0


def _fmt_vital(v: dict[str, Any] | None) -> str:
    if not v:
        return "?"
    date = v.get("date") or "?"
    place = v.get("place")
    return f"{date} ({place})" if place else str(date)


def _cmd_lookup(args: argparse.Namespace) -> int:
    rows = lookup_records(
        args.root,
        terms=args.terms,
        surname=args.surname,
        given=args.given,
        spouse=args.spouse,
        place=args.place,
        year=args.year,
        window=args.window,
        status=args.status,
        with_family=not args.no_family,
        with_events=args.with_events,
        limit=args.limit,
    )
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("No matching individuals found.")
        return 0
    for rec in rows:
        b_str = _fmt_vital(rec.get("birth"))
        d_str = _fmt_vital(rec.get("death"))
        living_tag = ", living" if rec.get("living") else ""
        print(
            f"{rec['id']} | {rec['primary_name']} ({rec['sex']}, {rec['status']}{living_tag}) "
            f"| b. {b_str} | d. {d_str}"
        )
        if rec.get("name_variants"):
            print(f"  Variants: {', '.join(rec['name_variants'])}")
        vital_places = {
            (rec.get("birth") or {}).get("place"),
            (rec.get("death") or {}).get("place"),
        }
        extra_places = [p for p in (rec.get("places") or []) if p not in vital_places]
        if extra_places:
            print(f"  Places: {', '.join(extra_places[:6])}")
        if not args.no_family:
            if rec.get("parents"):
                p_list = ", ".join(f"{p['id']} ({p['name']}) [{p['confidence']}]" for p in rec["parents"])
                print(f"  Parents: {p_list}")
            if rec.get("spouses"):
                s_parts = []
                for sp in rec["spouses"]:
                    dt = f", m. {sp['date']}" if sp.get("date") else ""
                    s_parts.append(f"{sp['id']} ({sp['name']}{dt}) [{sp['confidence']}]")
                print(f"  Spouses: {', '.join(s_parts)}")
            if rec.get("children"):
                c_list = ", ".join(f"{c['id']} ({c['name']}) [{c['confidence']}]" for c in rec["children"])
                print(f"  Children: {c_list}")
        if args.with_events and rec.get("events"):
            for ev in rec["events"]:
                ev_parts = [ev["type"], ev.get("date") or "undated"]
                if ev.get("place"):
                    ev_parts.append(ev["place"])
                if ev.get("description"):
                    ev_parts.append(ev["description"])
                print(f"  Event: {' | '.join(ev_parts)}")
        srcs = rec.get("sources") or []
        if srcs:
            print(f"  Sources ({len(srcs)}): {', '.join(srcs)}")
    return 0


def _cmd_timeline(args: argparse.Namespace) -> int:
    try:
        md = build_timeline_markdown(args.root, args.individual_id, include_family=args.include_family)
    except KeyError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.out:
        Path(args.out).write_text(md, encoding="utf-8")
        print(f"Wrote timeline to {args.out}")
    else:
        print(md, end="")
    return 0


def _cmd_tree(args: argparse.Namespace) -> int:
    try:
        output = render_tree(
            args.root,
            args.individual_id,
            fmt=args.format,
            depth=args.depth,
        )
    except (KeyError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.out:
        Path(args.out).write_text(output, encoding="utf-8")
        print(f"Wrote {args.format} graph to {args.out}")
    else:
        print(output, end="")
    return 0


def _cmd_import_gedcom(args: argparse.Namespace) -> int:
    summary = import_gedcom(args.file, args.root, dest=args.dest)
    if summary.warnings:
        max_show = len(summary.warnings) if args.verbose else 10
        for w in summary.warnings[:max_show]:
            print(f"  [WARNING] {w}")
        if len(summary.warnings) > max_show:
            rem = len(summary.warnings) - max_show
            print(f"  ... and {rem} more warning(s) (re-run with --verbose to list all; unparsed dates were preserved in each profile's Notes)")
        print()

    print(f"Imported GEDCOM into: {summary.destination}")
    print(f"  Compiled source ID: {summary.source_id}")
    print(f"  Individuals:        {summary.individuals_imported} (status=tentative)")
    print(f"  Relationships:      {summary.relationships_imported} (confidence=speculative)")
    print(f"  Date warnings:      {len(summary.warnings)}")
    if args.dest == "staging":
        try:
            rel_dest = summary.destination.relative_to(Path(args.root).resolve())
        except ValueError:
            rel_dest = summary.destination
        print("\nNOTE: Files were staged safely outside `data/` (per GPS rules). Next steps:")
        print(f"  genealogy stats --root {rel_dest}")
        print(f"  genealogy validate --root {rel_dest}")
        print(f"  genealogy view --root {rel_dest}")
        print("  (Or re-run with `--dest data` to import directly into canonical `data/`.)")
    return 0


def _cmd_export_gedcom(args: argparse.Namespace) -> int:
    out = export_gedcom(
        args.root,
        args.out,
        version=args.version,
        redact_living=not args.include_living,
    )
    redaction_note = "living individuals redacted" if not args.include_living else "INCLUDING living individuals"
    print(f"Exported GEDCOM {args.version} to {out} ({redaction_note})")
    return 0


def _print_api_results(items: list[Any], as_json: bool) -> int:
    if as_json:
        print(json.dumps([i.to_dict() for i in items], indent=2))
        return 0
    if not items:
        print("No results found.")
        return 0
    for idx, item in enumerate(items, start=1):
        d = item.to_dict()
        title = d.get("title") or d.get("full_name") or d.get("wikitree_id") or "(item)"
        print(f"{idx}. {title}")
        for k, v in d.items():
            if k in {"title", "full_name"} or not v:
                continue
            print(f"   {k}: {v}")
    return 0


def _cmd_search_newspapers(args: argparse.Namespace) -> int:
    try:
        hits = search_newspapers(
            args.query,
            state=args.state,
            start_year=args.start_year,
            end_year=args.end_year,
            limit=args.limit,
            page=args.page,
        )
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        print(f"Chronicling America API error: {exc}", file=sys.stderr)
        return 1
    return _print_api_results(hits, args.json)


def _cmd_search_nara(args: argparse.Namespace) -> int:
    try:
        hits = search_nara(
            args.query,
            record_group=args.record_group,
            limit=args.limit,
            page=args.page,
        )
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        print(f"NARA Catalog API error: {exc}", file=sys.stderr)
        return 1
    return _print_api_results(hits, args.json)


def _cmd_search_wikitree(args: argparse.Namespace) -> int:
    try:
        if args.profile:
            prof = get_wikitree_profile(args.profile)
            items = [prof] if prof else []
        elif args.ancestors:
            items = get_wikitree_ancestors(args.ancestors, depth=args.depth)
        else:
            if not (args.first or args.last or args.birth_date or args.birth_location):
                print(
                    "Provide --profile, --ancestors, or at least one of --first/--last/--birth-date/--birth-location.",
                    file=sys.stderr,
                )
                return 2
            items = search_wikitree_person(
                first_name=args.first,
                last_name=args.last,
                birth_date=args.birth_date,
                birth_location=args.birth_location,
                limit=args.limit,
            )
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        print(f"WikiTree API error: {exc}", file=sys.stderr)
        return 1
    return _print_api_results(items, args.json)


def _cmd_kinship(args: argparse.Namespace) -> int:
    try:
        rep = compute_kinship(args.root, args.person_a, args.person_b, max_depth=args.max_depth)
    except KeyError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(rep.to_dict(), indent=2))
        return 0
    print(f"Kinship: {rep.person_a_name} ({rep.person_a}) <-> {rep.person_b_name} ({rep.person_b})")
    print(f"  Married:                       {'Yes' if rep.are_married else 'No'}")
    print(f"  Wright's Relationship (r):     {rep.wright_relationship:.5f}")
    print(f"  Expected Offspring F (phi):    {rep.expected_offspring_inbreeding:.5f}")
    print(f"  Distinct Blood Paths:          {len(rep.paths)}")
    for idx, p in enumerate(rep.paths, start=1):
        chain_a = " -> ".join(p.path_a)
        chain_b = " <- ".join(reversed(p.path_b[:-1]))
        full = f"{chain_a} <- {chain_b}" if chain_b else chain_a
        print(f"  {idx}. {p.label} via {p.common_ancestor_name} ({p.common_ancestor}) [{p.steps_a}↑ / {p.steps_b}↑]")
        print(f"     {full}")
    return 0


def _cmd_collapse(args: argparse.Namespace) -> int:
    try:
        rep = compute_pedigree_collapse(args.root, args.individual_id, max_gen=args.max_gen)
    except KeyError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(rep.to_dict(), indent=2))
        return 0
    print(f"Pedigree Collapse: {rep.primary_name} ({rep.individual_id})")
    print(f"  Wright's Inbreeding Coefficient (F): {rep.inbreeding_coefficient:.5f}")
    if rep.generations:
        print("  Per-Generation Ancestry Slots:")
        for g in rep.generations:
            pct = g.collapse_ratio * 100.0
            print(
                f"    Gen {g.generation}: {g.unique_ancestors} unique / "
                f"{g.filled_slots} filled slots (of {g.theoretical_slots} theoretical) "
                f"— collapse {pct:.1f}%"
            )
    if rep.multi_path_ancestors:
        print("  Multi-Path (Collapsed) Ancestors:")
        for mpa in rep.multi_path_ancestors:
            print(
                f"    - {mpa.primary_name} ({mpa.individual_id}): "
                f"×{mpa.path_count} across gen(s) {mpa.generations}"
            )
    else:
        print("  No multi-path (collapsed) ancestors detected within depth limit.")
    return 0


def _cmd_constraints(args: argparse.Namespace) -> int:
    evals = evaluate_all_constraints(
        args.root,
        person_id=args.person,
        status=args.status,
    )
    if args.json:
        print(json.dumps([ev.to_dict() for ev in evals], indent=2))
        return 0
    if not evals:
        print("No matching relationship constraints found.")
        return 0
    print(f"Relationship Constraints ({len(evals)}):")
    for ev in evals:
        sym = " (symmetric)" if ev.symmetric else ""
        print(
            f"\n[{ev.status.upper()}] {ev.constraint_id}: "
            f"{ev.person_1_name} ({ev.person_1}, steps={ev.steps_1}) <-> "
            f"{ev.person_2_name} ({ev.person_2}, steps={ev.steps_2}){sym}"
        )
        print(
            f"  Side 1 known ({len(ev.frontier_1.known_ancestors)}), unknown slots: {ev.frontier_1.unknown_slots}"
        )
        print(
            f"  Side 2 known ({len(ev.frontier_2.known_ancestors)}), unknown slots: {ev.frontier_2.unknown_slots}"
        )
        for ded in ev.deductions:
            print(f"  - [{ded.code}] {ded.message}")
            if ded.suggested_action:
                print(f"    Action: {ded.suggested_action}")
        if ev.ruled_out_candidates:
            print(f"  Ruled out ({len(ev.ruled_out_candidates)}):")
            for rc in ev.ruled_out_candidates:
                print(f"    x {rc.candidate_id} ({rc.candidate_name}): {'; '.join(rc.rejection_reasons)}")
    return 0


_GAP_SECTIONS = (
    "census",
    "vital",
    "promotion",
    "discrepancies",
    "consanguineous",
    "constraints",
    "marriage",
    "excluded",
)


def _filter_gaps_for_person(gaps: dict[str, Any], person_id: str) -> dict[str, Any]:
    out = dict(gaps)
    out["census_gaps"] = [r for r in gaps["census_gaps"] if r.get("individual_id") == person_id]
    out["record_gaps"] = [r for r in gaps.get("record_gaps", []) if r.get("individual_id") == person_id]
    out["promotion_ready"] = [r for r in gaps["promotion_ready"] if r.get("individual_id") == person_id]
    out["discrepancies"] = [r for r in gaps["discrepancies"] if r.get("individual_id") == person_id]
    out["consanguineous_marriages"] = [
        r
        for r in gaps["consanguineous_marriages"]
        if person_id in {r.get("person_a"), r.get("person_b")}
    ]
    out["relationship_constraints"] = [
        r
        for r in gaps.get("relationship_constraints", [])
        if person_id in {r.get("person_1"), r.get("person_2")}
    ]
    out["marriage_ceremony_gaps"] = [
        r
        for r in gaps.get("marriage_ceremony_gaps", [])
        if person_id in {r.get("person_1"), r.get("person_2")}
    ]
    out["excluded_sources"] = [
        r for r in gaps["excluded_sources"] if person_id in (r.get("excluded_for") or [])
    ]
    return out


def _cmd_gaps(args: argparse.Namespace) -> int:
    reg_list = (
        [r.strip().lower() for r in args.regions.split(",") if r.strip()]
        if args.regions
        else None
    )
    gaps = compute_research_gaps(args.root, regions=reg_list)
    if args.person:
        gaps = _filter_gaps_for_person(gaps, args.person)

    selected: set[str] | None = None
    if args.section:
        selected = set()
        for raw in args.section:
            for item in raw.split(","):
                tok = item.strip().lower()
                if not tok:
                    continue
                if tok not in _GAP_SECTIONS:
                    print(
                        f"Unknown --section '{tok}'. Expected one of: {', '.join(_GAP_SECTIONS)}.",
                        file=sys.stderr,
                    )
                    return 2
                selected.add(tok)

    def _want(sec: str) -> bool:
        return selected is None or sec in selected

    limit: int | None = args.limit
    if args.summary and limit is None:
        limit = 5

    def _cap(items: list[Any]) -> tuple[list[Any], int]:
        if limit is None or len(items) <= limit:
            return items, 0
        return items[:limit], len(items) - limit

    if args.json:
        payload: dict[str, Any] = {"root": gaps["root"]}
        if args.person:
            payload["person"] = args.person
        if args.summary:
            payload["counts"] = {
                "census_gaps": len(gaps["census_gaps"]),
                "record_gaps": len(gaps.get("record_gaps", [])),
                "promotion_ready": len(gaps["promotion_ready"]),
                "discrepancies": len(gaps["discrepancies"]),
                "consanguineous_marriages": len(gaps["consanguineous_marriages"]),
                "relationship_constraints": len(gaps.get("relationship_constraints", [])),
                "marriage_ceremony_gaps": len(gaps.get("marriage_ceremony_gaps", [])),
                "pending_sources": len(gaps["pending_sources"]),
                "excluded_sources": len(gaps["excluded_sources"]),
            }
        section_keys = {
            "census": "census_gaps",
            "vital": "record_gaps",
            "promotion": "promotion_ready",
            "discrepancies": "discrepancies",
            "consanguineous": "consanguineous_marriages",
            "constraints": "relationship_constraints",
            "marriage": "marriage_ceremony_gaps",
            "excluded": "excluded_sources",
        }
        for sec, key in section_keys.items():
            if _want(sec):
                items, _ = _cap(gaps.get(key, []))
                payload[key] = items
        if selected is None or "excluded" in selected:
            payload["pending_sources"] = gaps["pending_sources"]
        print(json.dumps(payload, indent=2))
        return 0

    scope_note = f" [person={args.person}]" if args.person else ""
    if args.summary:
        print(f"Research Gap Summary ({gaps['root']}){scope_note}")
        print(
            f"  Counts: census={len(gaps['census_gaps'])}, "
            f"vital={len(gaps.get('record_gaps', []))}, "
            f"promotion_ready={len(gaps['promotion_ready'])}, "
            f"discrepancies={len(gaps['discrepancies'])}, "
            f"consanguineous={len(gaps['consanguineous_marriages'])}, "
            f"constraints={len(gaps.get('relationship_constraints', []))}, "
            f"marriage_ceremony={len(gaps.get('marriage_ceremony_gaps', []))}, "
            f"pending={len(gaps['pending_sources'])}, "
            f"excluded={len(gaps['excluded_sources'])}"
        )
    else:
        print(f"Research Gap & Audit Report ({gaps['root']}){scope_note}")

    if _want("census"):
        rows, more = _cap(gaps["census_gaps"])
        if not args.summary or rows:
            print(f"\nMissing Regional National Censuses: {len(gaps['census_gaps'])} person(s)")
            for row in rows:
                miss = ", ".join(str(y) for y in row["missing_censuses"])
                cov = ", ".join(str(y) for y in row["covered_censuses"]) or "none"
                reg_lbl = "/".join(row.get("regions") or [])
                if args.summary:
                    print(
                        f"  - {row['primary_name']} ({row['individual_id']}, {row['lifespan']}): missing {miss}"
                    )
                else:
                    print(
                        f"  - {row['primary_name']} ({row['individual_id']}, {row['lifespan']}) [{reg_lbl}]"
                    )
                    print(f"    Covered: {cov} | Missing: {miss}")
            if more:
                print(f"  ... and {more} more (use --section census without --limit to view all)")

    if _want("vital") and gaps.get("record_gaps"):
        rows, more = _cap(gaps["record_gaps"])
        print(f"\nMissing Parish / Civil Vital Records: {len(gaps['record_gaps'])} person(s)")
        for rg in rows:
            reg_lbl = "/".join(rg.get("regions") or [])
            print(f"  - {rg['primary_name']} ({rg['individual_id']}) [{reg_lbl}]: {'; '.join(rg['missing_records'])}")
        if more:
            print(f"  ... and {more} more (use --section vital without --limit to view all)")

    if _want("promotion"):
        rows, more = _cap(gaps["promotion_ready"])
        if not args.summary or rows:
            print(f"\nPromotion-Ready Tentative Profiles (>=2 original sources): {len(gaps['promotion_ready'])}")
            for pr in rows:
                print(f"  - {pr['primary_name']} ({pr['individual_id']}): {', '.join(pr['non_compiled_sources'])}")
            if more:
                print(f"  ... and {more} more")

    if _want("discrepancies"):
        rows, more = _cap(gaps["discrepancies"])
        if not args.summary or rows:
            print(f"\nRecorded Discrepancies: {len(gaps['discrepancies'])}")
            for d in rows:
                print(f"  - {d['primary_name']} ({d['individual_id']}): {d['note']}")
            if more:
                print(f"  ... and {more} more")

    if _want("consanguineous"):
        rows, more = _cap(gaps["consanguineous_marriages"])
        if not args.summary or rows:
            print(f"\nConsanguineous Marriages Detected: {len(gaps['consanguineous_marriages'])}")
            for cm in rows:
                print(
                    f"  - {cm['person_a_name']} & {cm['person_b_name']}: "
                    f"r={cm['wright_relationship']:.4f} ({cm['path_count']} shared blood path(s))"
                )
                if cm.get("recommended_record") and not args.summary:
                    print(f"    Tip: {cm['recommended_record']}")
            if more:
                print(f"  ... and {more} more")

    if _want("constraints") and gaps.get("relationship_constraints"):
        rows, more = _cap(gaps["relationship_constraints"])
        print(f"\nUnresolved Relationship Constraints: {len(gaps['relationship_constraints'])}")
        for rc in rows:
            print(
                f"  - [{rc['status'].upper()}] {rc['constraint_id']}: "
                f"{rc['person_1_name']} (steps={rc['steps_1']}) <-> "
                f"{rc['person_2_name']} (steps={rc['steps_2']})"
            )
            for ded in rc.get("deductions", []):
                print(f"      * [{ded['code']}] {ded['message']}")
        if more:
            print(f"  ... and {more} more")

    if _want("marriage") and gaps.get("marriage_ceremony_gaps"):
        rows, more = _cap(gaps["marriage_ceremony_gaps"])
        print(f"\nMarriage Investigations Missing Ceremony Record: {len(gaps['marriage_ceremony_gaps'])}")
        for mg in rows:
            if mg.get("person_2"):
                couple = f"{mg['person_1_name']} ({mg['person_1']}) & {mg['person_2_name']} ({mg['person_2']})"
            else:
                couple = f"{mg['person_1_name']} ({mg['person_1']})"
            inv_dt = mg.get("investigation_date") or "?"
            rel_info = (
                f", relationship: {mg['relationship_date'] or '?'} [{mg['relationship_confidence']}]"
                if mg.get("relationship_confidence")
                else ""
            )
            print(f"  - {couple} (investigation: {inv_dt}{rel_info})")
            if mg.get("recommended_record") and not args.summary:
                print(f"    Tip: {mg['recommended_record']}")
        if more:
            print(f"  ... and {more} more")

    if _want("excluded") and not args.summary:
        rows, more = _cap(gaps["excluded_sources"])
        print(f"\nPending Sources: {len(gaps['pending_sources'])} | Excluded Leads: {len(gaps['excluded_sources'])}")
        for ex in rows:
            print(f"  - [EXCLUDED] {ex['source_id']}: {ex['title']} ({ex['exclusion_reason']})")
        if more:
            print(f"  ... and {more} more")
    return 0


def _cmd_schema(args: argparse.Namespace) -> int:
    try:
        if args.json:
            print(json.dumps(get_schema_json(args.entity), indent=2))
        else:
            print(render_schema_template(args.entity), end="")
    except ValueError as exc:
        print(f"Schema error: {exc}", file=sys.stderr)
        return 1
    return 0


def _print_apply_result(res: Any, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(res.to_dict(), indent=2))
    else:
        prefix = "[DRY-RUN] " if res.dry_run else ""
        parts = []
        if res.sources_created:
            parts.append(f"+{len(res.sources_created)} source(s)")
        if res.sources_updated:
            parts.append(f"~{len(res.sources_updated)} source(s)")
        if res.individuals_created:
            parts.append(f"+{len(res.individuals_created)} individual(s)")
        if res.individuals_updated:
            parts.append(f"~{len(res.individuals_updated)} individual(s)")
        if res.relationships_added:
            parts.append(f"+{res.relationships_added} relationship(s)")
        if res.relationships_updated:
            parts.append(f"~{res.relationships_updated} relationship(s)")
        summary = ", ".join(parts) if parts else "no changes"
        print(f"{prefix}Applied to {res.root}: {summary}")
        if res.conflicts:
            print(f"  Recorded {len(res.conflicts)} conflict(s) under ## Recorded Discrepancies:")
            for c in res.conflicts:
                print(f"    - {c}")
        if res.validation is not None:
            status = "PASS" if res.validation.is_valid(strict=False) else "FAIL"
            print(
                f"  Validate: {status} "
                f"({len(res.validation.errors)} error(s), {len(res.validation.warnings)} warning(s))"
            )
            for issue in res.validation.issues:
                loc = f" ({issue.path})" if issue.path else ""
                print(f"    [{issue.severity.upper()}] {issue.code}{loc}: {issue.message}")
    if res.validation is not None and not res.validation.is_valid(strict=False):
        return 1
    return 0


def _cmd_apply(args: argparse.Namespace) -> int:
    if args.stdin or args.file == "-":
        raw_text = sys.stdin.read()
    elif args.file:
        p = Path(args.file)
        if not p.is_file():
            print(f"apply error: file not found: {p}", file=sys.stderr)
            return 1
        raw_text = p.read_text(encoding="utf-8")
    else:
        print("apply error: pass a YAML/JSON file path or --stdin.", file=sys.stderr)
        return 1

    try:
        payload = parse_payload_text(raw_text)
        res = apply_batch(
            args.root,
            payload,
            dry_run=args.dry_run,
            validate=not args.no_validate,
            skip_artifacts=args.skip_artifacts,
        )
    except Exception as exc:
        print(f"apply error: {exc}", file=sys.stderr)
        return 1

    return _print_apply_result(res, as_json=args.json)


def _cmd_add_relationship(args: argparse.Namespace) -> int:
    sources: list[str] = []
    for raw in args.source or []:
        for tok in raw.split(","):
            tok = tok.strip()
            if tok:
                sources.append(tok)
    try:
        res = add_relationship_edge(
            args.root,
            rel_type=args.rel_type,
            person_1=args.person_1,
            person_2=args.person_2,
            sources=sources,
            confidence=args.confidence,
            subtype=args.subtype,
            date=args.date,
            end_date=args.end_date,
            place=args.place,
            place_id=args.place_id,
            notes=args.notes or "",
            dry_run=args.dry_run,
            validate=not args.no_validate,
            skip_artifacts=args.skip_artifacts,
        )
    except Exception as exc:
        print(f"add-relationship error: {exc}", file=sys.stderr)
        return 1

    return _print_apply_result(res, as_json=args.json)


def _cmd_report(args: argparse.Namespace) -> int:
    try:
        md = build_family_report_markdown(
            args.root,
            args.individual_id,
            redact_living=not args.include_living,
        )
    except KeyError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(md, encoding="utf-8")
        print(f"Wrote Family Group Sheet to {out_p}")
    else:
        print(md, end="")
    return 0


def _cmd_view(args: argparse.Namespace) -> int:
    if args.out:
        out = export_viewer_html(
            args.root,
            args.out,
            redact_living=not args.include_living,
        )
        print(f"Exported standalone interactive viewer to {out}")
        return 0
    serve_viewer(
        args.root,
        host=args.host,
        port=args.port,
        open_browser=not args.no_open,
        redact_living=not args.include_living,
    )
    return 0


def _cmd_places(args: argparse.Namespace) -> int:
    if args.place_id:
        try:
            data = compute_place_profile(args.root, args.place_id, root_id=args.focal)
        except KeyError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(data, indent=2))
            return 0
        aliases = f" (aliases: {', '.join(data['aliases'])})" if data["aliases"] else ""
        print(f"Place: {data['name']} [{data['id']}] — {data['place_type']} ({data['status']}){aliases}")
        if data["root_id"]:
            print(f"Focal person: {data['root_name']} ({data['root_id']})")
        if data["jurisdiction_history"]:
            print("Jurisdiction history:")
            for j in data["jurisdiction_history"]:
                parts = [p for p in [j.get("period"), j.get("civil"), j.get("ecclesiastical")] if p]
                print(f"  - {' | '.join(parts)}")
        if data["people"]:
            print("Associated People (listed on place profile):")
            for person in data["people"]:
                iid_str = f" [{person['individual_id']}]" if person.get("individual_id") else ""
                period_str = f" ({person['period']})" if person.get("period") else ""
                role_str = f" — {person['role']}" if person.get("role") else ""
                print(f"  - {person['name']}{iid_str}{period_str}{role_str}")
        print(f"Associated individuals ({len(data['individuals'])}):")
        for ind in data["individuals"]:
            kin_str = ""
            if "kinship" in ind:
                k = ind["kinship"]
                kin_str = f" | {k['category']}: {k['label']}"
            roles = ", ".join(ind["roles"])
            print(f"  - {ind['primary_name']} ({ind['id']}) [{roles}]{kin_str}")
        if data["couples"]:
            print(f"Couples / Marriages ({len(data['couples'])}):")
            for c in data["couples"]:
                dt = c["date"] or "undated"
                print(f"  - {c['person_1_name']} + {c['person_2_name']} ({dt})")
        if data["sources"]:
            print(f"Sources ({len(data['sources'])}):")
            for s in data["sources"]:
                print(f"  - {s['id']}: {s['title']}")
        return 0

    summary = list_places_summary(args.root)
    if args.json:
        print(json.dumps(summary, indent=2))
        return 0
    if not summary["places"]:
        print("No place profiles found in data/places/.")
        return 0
    for p in summary["places"]:
        print(
            f"{p['id']} | {p['name']} ({p['place_type']}) | "
            f"{p['individual_count']} individual(s), {p['couple_count']} couple(s), "
            f"{p['event_count']} event(s), {p['source_count']} source(s)"
        )
    return 0


def _cmd_tracts(args: argparse.Namespace) -> int:
    data = compute_land_tracts(args.root, tract_filter=args.tract)
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    if not data["tracts"]:
        print("No land tracts recorded in individual events.")
        return 0
    for tr in data["tracts"]:
        print(
            f"Tract: {tr['tract_group']} "
            f"({tr['event_count']} event(s), {len(tr['individuals_involved'])} individual(s))"
        )
        for e in tr["entries"]:
            srcs = ", ".join(e["sources"]) if e["sources"] else "unsourced"
            print(
                f"  - {e['date']} | {e['primary_name']} ({e['individual_id']}) | "
                f"{e['tract']} — {e['description']} [{srcs}]"
            )
    return 0


def _cmd_dna(args: argparse.Namespace) -> int:
    try:
        rep = compute_dna_corroboration(
            args.root,
            args.person_a,
            args.person_b,
            observed_cm=args.observed_cm,
            max_depth=args.max_depth,
        )
    except KeyError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(rep, indent=2))
        return 0
    print(f"Endogamy-Aware DNA Corroboration: {rep['person_a_name']} <-> {rep['person_b_name']}")
    print(f"  Documented Blood Paths:    {rep['path_count']}")
    print(f"  Malecot Coancestry (phi):  {rep['coancestry']:.6f}  |  Wright's r: {rep['wright_relationship']:.5f}")
    lo, hi = rep["expected_range_cm"]
    print(f"  Expected Shared DNA:       ~{rep['expected_cm']:.1f} cM (plausible band: {lo:.1f}–{hi:.1f} cM)")
    for idx, p in enumerate(rep["paths"], start=1):
        print(
            f"    {idx}. {p['label']} via {p['common_ancestor_name']} "
            f"[{p['steps_a']}↑ / {p['steps_b']}↑]: ~{p['expected_cm']:.1f} cM"
        )
    if rep["observed_cm"] is not None:
        print(f"  Observed Shared DNA:       {rep['observed_cm']:.1f} cM")
        print(f"  Assessment:                {rep['assessment']}")
        print(f"  Interpretation:            {rep['interpretation']}")
    for note in rep["notes"]:
        print(f"  Note: {note}")
    return 0


def _cmd_add_link(args: argparse.Namespace) -> int:
    req_auth: bool | None = None
    if args.auth:
        req_auth = True
    elif args.public:
        req_auth = False
    try:
        src_path, lnk, added = add_link_to_source(
            args.root,
            args.source_id,
            args.url,
            note=args.note,
            accessed=args.accessed,
            requires_auth=req_auth,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"add-link error: {exc}", file=sys.stderr)
        return 1
    if not added:
        print(f"Link already present on {args.source_id}: {lnk.url}")
        return 0
    auth_str = "auth required" if lnk.requires_auth else "public"
    print(f"Added [{lnk.provider}] ({auth_str}, accessed {lnk.accessed}) to {src_path}")
    if lnk.note:
        print(f"  Note: {lnk.note}")
    return 0


def _is_standard_system_path(path: Path) -> bool:
    """Return True if *path* lives under standard system binary/library roots."""
    parts = path.parts
    if len(parts) < 2 or parts[0] != "/":
        return False
    return parts[1] in {"usr", "bin", "lib", "lib64", "System", "opt"}


def _sandbox_allowlist_paths(repo_root: Path) -> list[Path]:
    """Return non-workspace paths needed to execute `genealogy` inside a sandbox."""
    resolved_root = repo_root.resolve()
    candidates: list[Path] = []

    bin_path = shutil.which("genealogy")
    if bin_path:
        candidates.append(Path(bin_path))

    prefix_path = Path(sys.prefix).resolve()
    candidates.append(prefix_path)

    exe_resolved = Path(sys.executable).resolve()
    # Cover uv-managed Python installs (e.g. ~/.local/share/uv/python/cpython-...)
    exe_root = exe_resolved.parent.parent if exe_resolved.parent.name == "bin" else exe_resolved.parent
    candidates.append(exe_root)

    seen: set[Path] = set()
    result: list[Path] = []
    for path in candidates:
        if path in seen:
            continue
        seen.add(path)
        if _is_standard_system_path(path):
            continue
        if path.is_relative_to(resolved_root):
            continue
        if any(path != existing and path.is_relative_to(existing) for existing in result):
            continue
        result.append(path)
    return result


def _cmd_init(args: argparse.Namespace) -> int:
    reg_list = (
        [r.strip().lower() for r in args.regions.split(",") if r.strip()]
        if args.regions
        else None
    )
    rep = init_workspace(
        args.directory,
        git_init=not args.no_git,
        use_lfs=args.lfs,
        artifacts_dir=args.artifacts_dir,
        regions=reg_list,
        plugin_only=args.plugin_only,
        ci_repo=args.ci_repo,
    )
    print(f"Initialized genealogy research repository at: {rep.root}")
    print(f"  Toolkit version:  {rep.toolkit_version}")
    print(f"  Agent mode:       {rep.agent_mode}")
    if rep.added:
        print(f"  Synced assets:    {len(rep.added)} file(s) (AGENTS.md + .agents/skills + .agents/hooks)")
    if rep.git_initialized:
        print("  Git repository:   initialized on branch 'main'")
    if args.lfs:
        print("  Git LFS:          .gitattributes added for artifacts/** (run `git lfs install`)")
    if args.artifacts_dir:
        print(f"  External scans:   artifacts_dir = {args.artifacts_dir}")

    print("\nNext steps:")
    print(f"  1. cd {rep.root}")
    print("  2. git add -A && git commit -m \"Initial genealogy workspace\"")
    print("  3. Create a PRIVATE GitHub repository and push:")
    print("     git remote add origin <your-private-repo-url> && git push -u origin main")
    print("  4. Drop record scans in artifacts/ and notes in notes/, then run:")
    print("     genealogy intake")

    allow_paths = _sandbox_allowlist_paths(rep.root)
    if allow_paths:
        print("\nAntigravity Terminal Sandbox:")
        print("  If using Antigravity's Terminal Sandbox, grant read-only access in Project-Level Settings to:")
        for path in allow_paths:
            print(f"    - {path}")
        print("  (Or approve running `genealogy` outside the sandbox when prompted.)")
    return 0


def _cmd_upgrade_workspace(args: argparse.Namespace) -> int:
    plugin_override: bool | None = None
    if args.plugin_only:
        plugin_override = True
    elif args.embed_agent:
        plugin_override = False

    try:
        rep = upgrade_workspace(
            args.root,
            dry_run=args.dry_run,
            plugin_only=plugin_override,
            allow_dirty=args.allow_dirty,
            auto_commit=not args.no_commit,
        )
    except (RuntimeError, FileNotFoundError) as exc:
        print(f"upgrade-workspace error: {exc}", file=sys.stderr)
        return 1

    prefix = "[DRY RUN] " if args.dry_run else ""
    print(f"{prefix}Upgraded workspace {rep.root} to toolkit v{rep.toolkit_version} (mode={rep.agent_mode})")
    print(
        f"  Added: {len(rep.added)} | Updated: {len(rep.updated)} | "
        f"Removed: {len(rep.removed)} | Unchanged: {len(rep.unchanged)}"
    )
    for label, items in (("ADD", rep.added), ("UPD", rep.updated), ("DEL", rep.removed)):
        for item in items:
            print(f"    [{label}] {item}")
    if not args.dry_run and (rep.added or rep.updated or rep.removed or rep.config_updated):
        print("\nUser files untouched: data/, artifacts/, notes/, workspace/, README.md, AGENTS.local.md.")
        if rep.committed:
            print(f"\nCommitted workspace upgrade ({rep.commit_sha}).")
        else:
            staged_targets: list[str] = []
            if (rep.root / ".genealogy.yaml").exists():
                staged_targets.append(".genealogy.yaml")
            if (rep.root / "AGENTS.md").exists():
                staged_targets.append("AGENTS.md")
            if (rep.root / ".agents").exists():
                staged_targets.append(".agents/")
            targets_str = " ".join(staged_targets) if staged_targets else "-A"
            print("\nRecommended git commands to review and commit the update:")
            if rep.root != Path.cwd().resolve():
                print(f"  cd {rep.root}")
            print("  git status")
            print(f"  git add {targets_str}")
            print(f'  git commit -m "Upgrade genealogy workspace to toolkit v{rep.toolkit_version}"')
    if rep.suggested_prompts:
        print("\nSuggested Antigravity prompt(s) to update your existing data/ files:")
        for idx, item in enumerate(rep.suggested_prompts, start=1):
            print(f"  {idx}. [v{item['version']}] {item['title']}")
            print(f'     "{item["prompt"]}"')
    return 0


def _cmd_upgrade(args: argparse.Namespace) -> int:
    root_path = Path(args.root).expanduser().resolve()
    in_workspace = (not args.no_workspace) and is_workspace_dir(root_path)

    if args.dry_run:
        print("[DRY RUN] Would run: uv tool upgrade genealogy-workspace")
        if in_workspace:
            extra = []
            if args.no_commit:
                extra.append("--no-commit")
            if args.allow_dirty:
                extra.append("--allow-dirty")
            suffix = f" {' '.join(extra)}" if extra else ""
            print(
                f"[DRY RUN] Workspace detected at {root_path}; "
                f"would run: genealogy upgrade-workspace --root {root_path}{suffix}"
            )
        return 0

    uv_bin = shutil.which("uv")
    if not uv_bin:
        print(
            "upgrade error: `uv` not found on PATH. Install uv or run `uv tool upgrade genealogy-workspace` manually.",
            file=sys.stderr,
        )
        return 1

    uv_proc = subprocess.run([uv_bin, "tool", "upgrade", "genealogy-workspace"])
    if uv_proc.returncode != 0:
        return int(uv_proc.returncode)

    if in_workspace:
        # Re-exec via the newly upgraded CLI binary so the new bundled plugin & version are used.
        genealogy_bin = shutil.which("genealogy") or sys.argv[0]
        cmd = [genealogy_bin, "upgrade-workspace", "--root", str(root_path)]
        if args.no_commit:
            cmd.append("--no-commit")
        if args.allow_dirty:
            cmd.append("--allow-dirty")
        ws_proc = subprocess.run(cmd)
        return int(ws_proc.returncode)

    return 0


def _cmd_completion(args: argparse.Namespace) -> int:
    print(generate_completion(build_parser(), args.shell), end="")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="genealogy",
        description="Evidence-based genealogy workspace validator, pipelines, and archival search CLI.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser(
        "init",
        help="Bootstrap a fresh, private family-history git repository (separate from toolkit code)",
    )
    p_init.add_argument("directory", nargs="?", default=".", help="Target directory (default: current directory)")
    p_init.add_argument("--no-git", action="store_true", help="Do not run `git init`")
    p_init.add_argument("--lfs", action="store_true", help="Add .gitattributes for Git LFS on artifacts/ scans")
    p_init.add_argument(
        "--artifacts-dir",
        default=None,
        help="Store raw scans outside Git (e.g., ~/Dropbox/FamilyScans) via .genealogy.yaml",
    )
    p_init.add_argument(
        "--regions",
        default="auto",
        help="Comma-separated record profiles: auto, mexico, us, uk, canada, general (default: auto)",
    )
    p_init.add_argument(
        "--plugin-only",
        action="store_true",
        help="Skip copying AGENTS.md/.agents/ into the repo (use globally installed Antigravity plugin instead)",
    )
    p_init.add_argument(
        "--ci-repo",
        default=None,
        help="Toolkit Git URL to embed in .github/workflows/validate.yml",
    )
    p_init.set_defaults(func=_cmd_init)

    # upgrade (self-upgrade via uv + auto-upgrade workspace if detected)
    p_self_upg = sub.add_parser(
        "upgrade",
        aliases=["update"],
        help="Upgrade the genealogy CLI via uv (and refresh the current workspace if inside one)",
    )
    p_self_upg.add_argument("--root", default=".", help="Workspace root directory to check/upgrade (default: .)")
    p_self_upg.add_argument(
        "--no-workspace",
        action="store_true",
        help="Upgrade only the CLI; skip refreshing the current workspace even if detected",
    )
    p_self_upg.add_argument("--dry-run", action="store_true", help="Preview upgrade commands without executing")
    p_self_upg.add_argument(
        "--no-commit",
        action="store_true",
        help="Do not automatically commit managed workspace updates if a workspace is upgraded",
    )
    p_self_upg.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow upgrading workspace even if git has uncommitted changes",
    )
    p_self_upg.set_defaults(func=_cmd_upgrade)

    # upgrade-workspace
    p_upg = sub.add_parser(
        "upgrade-workspace",
        aliases=["update-workspace"],
        help="Refresh managed AGENTS.md, skills, and hooks after upgrading the genealogy CLI",
    )
    p_upg.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_upg.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files")
    p_upg.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow upgrading even if the git workspace has uncommitted changes",
    )
    p_upg.add_argument(
        "--no-commit",
        action="store_true",
        help="Do not automatically commit managed workspace updates",
    )
    mode_grp = p_upg.add_mutually_exclusive_group()
    mode_grp.add_argument("--plugin-only", action="store_true", help="Switch workspace to global plugin mode")
    mode_grp.add_argument("--embed-agent", action="store_true", help="Sync AGENTS.md and .agents/ into workspace")
    p_upg.set_defaults(func=_cmd_upgrade_workspace)

    # completion
    p_comp = sub.add_parser(
        "completion",
        help="Print shell tab-completion script (eval \"$(genealogy completion bash)\")",
    )
    p_comp.add_argument("shell", choices=["bash", "zsh", "fish"], help="Target shell")
    p_comp.set_defaults(func=_cmd_completion)

    # validate
    p_val = sub.add_parser("validate", help="Validate data/ schema, links, biology, hashes, and GPS rules")
    p_val.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_val.add_argument("--strict", action="store_true", help="Fail with exit code 1 on warnings too")
    p_val.add_argument(
        "--skip-artifacts",
        action="store_true",
        help="Skip local artifact existence & hash checks (useful in CI when scans are in LFS or external storage)",
    )
    p_val.add_argument("-q", "--quiet", action="store_true", help="Print 1-line summary on pass (details only on failure)")
    p_val.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_val.set_defaults(func=_cmd_validate)

    # intake
    p_in = sub.add_parser("intake", help="Audit artifacts/, compute SHA-256 hashes, and scaffold missing sources")
    p_in.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_in.add_argument("--scaffold", action="store_true", help="Create stub data/sources/ files for unlinked artifacts")
    p_in.add_argument("--url", default=None, help="Optional Ancestry/FamilySearch/archival URL to attach when scaffolding")
    p_in.add_argument("--link-note", default=None, help="Optional note for the --url provenance link")
    p_in.add_argument(
        "--pick",
        nargs="?",
        const="",
        default=None,
        help="Copy numbered recent file(s) from Screenshots/Downloads (e.g. 2 or 1,3; omit value to prompt)",
    )
    p_in.add_argument(
        "--unlinked-only",
        action="store_true",
        help="Omit already-linked artifacts from output (still shows hash mismatches and excluded-lead matches)",
    )
    p_in.add_argument(
        "--no-suggestions",
        action="store_true",
        help="Skip scanning OS Screenshots/Downloads folders for recent candidate files",
    )
    p_in.add_argument("--dry-run", action="store_true", help="Preview scaffolded or copied files without writing")
    p_in.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_in.set_defaults(func=_cmd_intake)

    def _add_grab_args(parser: argparse.ArgumentParser, source_help: str) -> None:
        parser.add_argument(
            "picks",
            nargs="*",
            help="Optional 1-based file number(s) from --list to copy (e.g. 2 or 1,3)",
        )
        parser.add_argument("--root", default=".", help="Workspace root directory (default: .)")
        parser.add_argument(
            "--from",
            dest="source",
            default=None,
            help=source_help,
        )
        parser.add_argument(
            "--name",
            default=None,
            help="Optional destination filename inside artifacts/ (preserves extension if omitted)",
        )
        parser.add_argument(
            "--pick",
            default=None,
            help="Copy numbered file(s) from --list (e.g. 2 or 1,3)",
        )
        parser.add_argument(
            "--list",
            dest="list_only",
            action="store_true",
            help="List the most recent candidate files by timestamp without copying",
        )
        parser.add_argument("--dry-run", action="store_true", help="Preview copy without writing")
        parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    # grab-screenshot
    p_grab = sub.add_parser(
        "grab-screenshot",
        help="Find the latest OS screenshot and copy it into artifacts/",
    )
    _add_grab_args(
        p_grab,
        "Optional screenshot file or directory (auto-detects OS screenshot folders if omitted)",
    )
    p_grab.set_defaults(func=_cmd_grab_screenshot)

    # grab-download
    p_grab_dl = sub.add_parser(
        "grab-download",
        help="Find the latest OS download and copy it into artifacts/",
    )
    _add_grab_args(
        p_grab_dl,
        "Optional download file or directory (auto-detects OS Downloads folders if omitted)",
    )
    p_grab_dl.set_defaults(func=_cmd_grab_download)

    # add-artifact
    p_add_art = sub.add_parser(
        "add-artifact",
        help="Safely copy a user-supplied file into artifacts/ (add-only, no-clobber, lowercase, SHA-256)",
    )
    p_add_art.add_argument(
        "src_path",
        help="Path to the source file to copy into artifacts/ (e.g., chat upload or local scan)",
    )
    p_add_art.add_argument(
        "--name",
        default=None,
        help="Destination filename inside artifacts/ (auto-lowercased; preserves extension if omitted)",
    )
    p_add_art.add_argument(
        "--source",
        default=None,
        help="Optional Source ID (e.g., S-1910-CENSUS-WEST-COCKE-TN) to update with artifact_path and artifact_sha256",
    )
    p_add_art.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_add_art.add_argument("--dry-run", action="store_true", help="Preview copy without writing")
    p_add_art.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_add_art.set_defaults(func=_cmd_add_artifact)

    # rename-artifact
    p_ren = sub.add_parser(
        "rename-artifact",
        help="Safely rename an artifact inside artifacts/ and update any linked sources",
    )
    p_ren.add_argument(
        "old_path",
        help="Current artifact path or filename (e.g., artifacts/Screenshot_2026.png)",
    )
    p_ren.add_argument(
        "new_name",
        help="New filename or relative path inside artifacts/ (e.g., 1920_census_west.png)",
    )
    p_ren.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_ren.add_argument("--dry-run", action="store_true", help="Preview rename without modifying files")
    p_ren.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_ren.set_defaults(func=_cmd_rename_artifact)

    # add-link
    p_lnk = sub.add_parser("add-link", help="Auto-parse and attach an online provenance URL (Ancestry, FamilySearch, etc.) to a source")
    p_lnk.add_argument("source_id", help="Source ID (e.g., S-1910-CENSUS-WEST-COCKE-TN)")
    p_lnk.add_argument("url", help="Online record/image URL")
    p_lnk.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_lnk.add_argument("--note", default=None, help="Override auto-extracted link note")
    p_lnk.add_argument("--accessed", default=None, help="Access date YYYY-MM-DD (default: today)")
    auth_grp = p_lnk.add_mutually_exclusive_group()
    auth_grp.add_argument("--auth", action="store_true", help="Force requires_auth: true")
    auth_grp.add_argument("--public", action="store_true", help="Force requires_auth: false")
    p_lnk.set_defaults(func=_cmd_add_link)

    # stats
    p_st = sub.add_parser("stats", help="Show workspace counts and status overview")
    p_st.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_st.add_argument("--json", action="store_true", help="Output JSON")
    p_st.set_defaults(func=_cmd_stats)

    # build-db
    p_db = sub.add_parser("build-db", help="Compile data/ into SQLite with FTS5 full-text search")
    p_db.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_db.add_argument("--out", default=None, help="Output SQLite file path (default: <root>/build/genealogy.sqlite)")
    p_db.set_defaults(func=_cmd_build_db)

    # query
    p_q = sub.add_parser("query", help="Search records via FTS5 (--fts) or read-only SQL SELECT (no build-db required)")
    p_q.add_argument("query", help="FTS5 search terms (with --fts) or SQL SELECT statement")
    p_q.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_q.add_argument("--fts", action="store_true", help="Run full-text search across bios and transcriptions")
    p_q.add_argument("--limit", type=int, default=25, help="Max FTS results (default: 25)")
    p_q.add_argument("--compact", action="store_true", help="Print compact key=value rows instead of JSON")
    p_q.add_argument("--json", action="store_true", help="Output JSON")
    p_q.set_defaults(func=_cmd_query)

    # lookup
    p_lk = sub.add_parser(
        "lookup",
        help="Compact lookup of individuals, family edges, places, and linked sources without reading raw files",
    )
    p_lk.add_argument("terms", nargs="*", help="Individual ID(s), Source ID(s), or name substring(s)")
    p_lk.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_lk.add_argument("--surname", default=None, help="Filter by surname (accent-/case-insensitive substring)")
    p_lk.add_argument("--given", default=None, help="Filter by given name independent of surname (accent-/case-insensitive)")
    p_lk.add_argument("--spouse", default=None, help="Filter by linked spouse's name or variant (accent-/case-insensitive)")
    p_lk.add_argument("--place", default=None, help="Filter by birth/death/event/relationship/source place or place ID")
    p_lk.add_argument("--year", type=int, default=None, help="Filter by birth year, lifespan, or event/source activity year")
    p_lk.add_argument("--window", type=int, default=10, help="Year tolerance around --year (default: 10)")
    p_lk.add_argument(
        "--status",
        choices=["confirmed", "tentative", "hypothetical", "excluded"],
        default=None,
        help="Filter by profile status",
    )
    p_lk.add_argument("--no-family", action="store_true", help="Omit parents, spouses, and children")
    p_lk.add_argument("--with-events", action="store_true", help="Include chronological life events")
    p_lk.add_argument("--limit", type=int, default=25, help="Max matching individuals to return (default: 25)")
    p_lk.add_argument("--json", action="store_true", help="Output JSON")
    p_lk.set_defaults(func=_cmd_lookup)

    # timeline
    p_tl = sub.add_parser("timeline", help="Generate a chronological Markdown timeline for an individual")
    p_tl.add_argument("individual_id", help="Individual ID (e.g., I-WEST-CLAUDE-1886)")
    p_tl.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_tl.add_argument("--include-family", action="store_true", help="Interleave children's births and parents' deaths")
    p_tl.add_argument("--out", default=None, help="Optional output file path")
    p_tl.set_defaults(func=_cmd_timeline)

    # tree
    p_tr = sub.add_parser("tree", help="Render family relationships as Mermaid or Graphviz DOT")
    p_tr.add_argument("individual_id", nargs="?", default=None, help="Optional center individual ID")
    p_tr.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_tr.add_argument("--format", choices=["mermaid", "dot"], default="mermaid", help="Output format (default: mermaid)")
    p_tr.add_argument("--depth", type=int, default=3, help="Traversal depth around center individual (default: 3)")
    p_tr.add_argument("--out", default=None, help="Optional output file path")
    p_tr.set_defaults(func=_cmd_tree)

    # import-gedcom
    p_imp = sub.add_parser("import-gedcom", help="Import GEDCOM 5.5.1/7.0 into workspace/staging/ (default) or data/")
    p_imp.add_argument("file", help="Path to .ged file")
    p_imp.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_imp.add_argument("--dest", choices=["staging", "data"], default="staging", help="Target destination (default: staging)")
    p_imp.add_argument("--verbose", action="store_true", help="Print every date-parsing warning instead of summarizing")
    p_imp.set_defaults(func=_cmd_import_gedcom)

    # export-gedcom
    p_exp = sub.add_parser("export-gedcom", help="Export data/ to GEDCOM 7.0 (default) or 5.5.1")
    p_exp.add_argument("out", help="Output .ged file path")
    p_exp.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_exp.add_argument("--version", choices=["7.0", "5.5.1"], default="7.0", help="GEDCOM version (default: 7.0)")
    p_exp.add_argument("--include-living", action="store_true", help="Include unredacted living individuals (default: redacted)")
    p_exp.set_defaults(func=_cmd_export_gedcom)

    # kinship
    p_kin = sub.add_parser("kinship", help="Trace all blood paths, coancestry, and Wright's r between two individuals")
    p_kin.add_argument("person_a", help="First individual ID")
    p_kin.add_argument("person_b", help="Second individual ID")
    p_kin.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_kin.add_argument("--max-depth", type=int, default=10, help="Max upward generations to search (default: 10)")
    p_kin.add_argument("--json", action="store_true", help="Output JSON")
    p_kin.set_defaults(func=_cmd_kinship)

    # constraints
    p_con = sub.add_parser("constraints", help="Evaluate relationship constraints (e.g., marriage dispensations) and apply deductive reasoning")
    p_con.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_con.add_argument("--person", default=None, help="Filter constraints involving this individual ID")
    p_con.add_argument(
        "--status",
        choices=["satisfied", "narrowed", "open", "violated", "not_applicable"],
        default=None,
        help="Filter by evaluation status",
    )
    p_con.add_argument("--json", action="store_true", help="Output JSON")
    p_con.set_defaults(func=_cmd_constraints)

    # collapse
    p_col = sub.add_parser("collapse", help="Analyze pedigree collapse, multi-path ancestors, and Wright's F")
    p_col.add_argument("individual_id", help="Individual ID")
    p_col.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_col.add_argument("--max-gen", type=int, default=8, help="Max ancestor generations (default: 8)")
    p_col.add_argument("--json", action="store_true", help="Output JSON")
    p_col.set_defaults(func=_cmd_collapse)

    # gaps
    p_gaps = sub.add_parser("gaps", help="Report region-aware census/parish/civil gaps, promotion-ready profiles, discrepancies, and excluded leads")
    p_gaps.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_gaps.add_argument(
        "--regions",
        default=None,
        help="Override region profiles (comma-separated: auto, mexico, us, uk, canada, general)",
    )
    p_gaps.add_argument(
        "--summary",
        action="store_true",
        help="Compact counts + top items per actionable section (default limit 5)",
    )
    p_gaps.add_argument(
        "--section",
        action="append",
        default=None,
        help="Limit output to specific section(s): census, vital, promotion, discrepancies, consanguineous, constraints, marriage, excluded",
    )
    p_gaps.add_argument("--limit", type=int, default=None, help="Max items to show per section")
    p_gaps.add_argument("--person", default=None, help="Filter gaps to a single individual ID")
    p_gaps.add_argument("--json", action="store_true", help="Output JSON")
    p_gaps.set_defaults(func=_cmd_gaps)

    # schema
    p_sch = sub.add_parser("schema", help="Print canonical YAML templates or JSON Schema for data/ files and apply payloads")
    p_sch.add_argument(
        "entity",
        nargs="?",
        default="all",
        choices=["individual", "source", "relationship", "constraint", "place", "apply", "all"],
        help="Entity template to display (default: all)",
    )
    p_sch.add_argument("--json", action="store_true", help="Output Pydantic JSON Schema")
    p_sch.set_defaults(func=_cmd_schema)

    # apply
    p_app = sub.add_parser(
        "apply",
        help="Atomically upsert sources, individuals, and relationships from a YAML/JSON payload (with GPS-safe merge & validation)",
    )
    p_app.add_argument("file", nargs="?", default=None, help="Path to YAML/JSON payload file (or '-' for stdin)")
    p_app.add_argument("--stdin", action="store_true", help="Read YAML/JSON payload from standard input")
    p_app.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_app.add_argument("--dry-run", action="store_true", help="Validate and preview changes without writing files")
    p_app.add_argument("--no-validate", action="store_true", help="Skip running `genealogy validate` after writing")
    p_app.add_argument("--skip-artifacts", action="store_true", help="Pass --skip-artifacts to post-write validation")
    p_app.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_app.set_defaults(func=_cmd_apply)

    # add-relationship
    p_arel = sub.add_parser(
        "add-relationship",
        help="Deduplicated upsert of a single edge in data/relationships.yaml without reading/editing raw YAML",
    )
    p_arel.add_argument("rel_type", choices=["parent_child", "marriage", "sibling", "fan_associate"], help="Relationship type")
    p_arel.add_argument("person_1", help="First individual ID (for parent_child: the parent)")
    p_arel.add_argument("person_2", help="Second individual ID (for parent_child: the child)")
    p_arel.add_argument(
        "--source",
        action="append",
        required=True,
        help="Supporting source ID (repeatable or comma-separated)",
    )
    p_arel.add_argument(
        "--confidence",
        choices=["proven", "probable", "speculative"],
        default="probable",
        help="Relationship confidence (default: probable)",
    )
    p_arel.add_argument(
        "--subtype",
        choices=["biological", "adoptive", "step", "foster", "unknown"],
        default=None,
        help="Optional parent_child subtype",
    )
    p_arel.add_argument("--date", default=None, help="Optional event/marriage date")
    p_arel.add_argument("--end-date", default=None, help="Optional end/divorce date")
    p_arel.add_argument("--place", default=None, help="Optional place string")
    p_arel.add_argument("--place-id", default=None, help="Optional P-... place ID")
    p_arel.add_argument("--notes", default="", help="Optional notes")
    p_arel.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_arel.add_argument("--dry-run", action="store_true", help="Preview without writing")
    p_arel.add_argument("--no-validate", action="store_true", help="Skip post-write validation")
    p_arel.add_argument("--skip-artifacts", action="store_true", help="Skip artifact hash checks during validation")
    p_arel.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_arel.set_defaults(func=_cmd_add_relationship)

    # report
    p_rep = sub.add_parser("report", help="Generate a shareable Markdown Family Group Sheet & Research Dossier")
    p_rep.add_argument("individual_id", help="Individual ID")
    p_rep.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_rep.add_argument("--out", default=None, help="Optional output Markdown file path")
    p_rep.add_argument("--include-living", action="store_true", help="Include unredacted living details (default: redacted)")
    p_rep.set_defaults(func=_cmd_report)

    # tracts
    p_tracts = sub.add_parser("tracts", help="Display chronological chain-of-title tables grouped by land tract")
    p_tracts.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_tracts.add_argument("--tract", default=None, help="Optional substring filter for a specific tract")
    p_tracts.add_argument("--json", action="store_true", help="Output JSON")
    p_tracts.set_defaults(func=_cmd_tracts)

    # places
    p_places = sub.add_parser("places", help="List or inspect data/places/ locality profiles and associated residents/couples/sources")
    p_places.add_argument("place_id", nargs="?", default=None, help="Optional place ID (e.g. P-MX-JAL-EL-PALO)")
    p_places.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_places.add_argument("--focal", "--person", dest="focal", default=None, help="Focal individual ID for kinship classification (defaults to focal_person in .genealogy.yaml)")
    p_places.add_argument("--json", action="store_true", help="Output JSON")
    p_places.set_defaults(func=_cmd_places)

    # dna
    p_dna = sub.add_parser("dna", help="Endogamy-aware autosomal DNA expected shared cM calculator across all blood paths")
    p_dna.add_argument("person_a", help="First individual ID")
    p_dna.add_argument("person_b", help="Second individual ID")
    p_dna.add_argument("--observed-cm", type=float, default=None, help="Observed shared centiMorgans to evaluate against the pedigree")
    p_dna.add_argument("--max-depth", type=int, default=10, help="Max upward generations (default: 10)")
    p_dna.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_dna.add_argument("--json", action="store_true", help="Output JSON")
    p_dna.set_defaults(func=_cmd_dna)

    # view
    p_view = sub.add_parser("view", help="Launch local interactive DAG tree viewer or export standalone HTML")
    p_view.add_argument("--root", default=".", help="Workspace root directory (default: .)")
    p_view.add_argument("--host", default="127.0.0.1", help="Bind host for live server (default: 127.0.0.1)")
    p_view.add_argument("--port", type=int, default=8765, help="Port for live server (default: 8765)")
    p_view.add_argument("--no-open", action="store_true", help="Do not automatically open browser")
    p_view.add_argument("--out", default=None, help="Export a single self-contained HTML file instead of starting server")
    p_view.add_argument("--include-living", action="store_true", help="Show unredacted living individuals (default: redacted)")
    p_view.set_defaults(func=_cmd_view)

    # search (open archival APIs)
    p_srch = sub.add_parser("search", help="Query open archival & genealogy APIs")
    srch_sub = p_srch.add_subparsers(dest="provider", required=True)

    p_news = srch_sub.add_parser("newspapers", help="Search Chronicling America (loc.gov JSON API, 1770-1963)")
    p_news.add_argument("query", help="Search terms")
    p_news.add_argument("--state", default=None, help="State/location facet (e.g., tennessee)")
    p_news.add_argument("--start-year", type=int, default=None, help="Start year filter")
    p_news.add_argument("--end-year", type=int, default=None, help="End year filter")
    p_news.add_argument("--limit", type=int, default=10, help="Max results (default: 10)")
    p_news.add_argument("--page", type=int, default=1, help="Page number (default: 1)")
    p_news.add_argument("--json", action="store_true", help="Output JSON")
    p_news.set_defaults(func=_cmd_search_newspapers)

    p_nara = srch_sub.add_parser("nara", help="Search NARA National Archives Catalog API v2")
    p_nara.add_argument("query", help="Search terms")
    p_nara.add_argument("--record-group", default=None, help="Optional NARA Record Group number (e.g., 29 for Census)")
    p_nara.add_argument("--limit", type=int, default=10, help="Max results (default: 10)")
    p_nara.add_argument("--page", type=int, default=1, help="Page number (default: 1)")
    p_nara.add_argument("--json", action="store_true", help="Output JSON")
    p_nara.set_defaults(func=_cmd_search_nara)

    p_wt = srch_sub.add_parser("wikitree", help="Query WikiTree public read-only API (secondary leads only)")
    p_wt.add_argument("--first", default=None, help="First name")
    p_wt.add_argument("--last", default=None, help="Last name")
    p_wt.add_argument("--birth-date", default=None, help="Birth date or year (e.g., 1886)")
    p_wt.add_argument("--birth-location", default=None, help="Birth location")
    p_wt.add_argument("--profile", default=None, help="Fetch a specific WikiTree ID (e.g., Clemens-1)")
    p_wt.add_argument("--ancestors", default=None, help="Fetch ancestors for a WikiTree ID")
    p_wt.add_argument("--depth", type=int, default=3, help="Ancestor depth (default: 3)")
    p_wt.add_argument("--limit", type=int, default=10, help="Max results (default: 10)")
    p_wt.add_argument("--json", action="store_true", help="Output JSON")
    p_wt.set_defaults(func=_cmd_search_wikitree)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
