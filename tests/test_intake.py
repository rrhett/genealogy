"""Tests for artifact intake scanning, duplicate detection, and source stub scaffolding."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from genealogy.cli import main
from genealogy.intake import (
    add_artifact,
    grab_download,
    grab_screenshot,
    rename_artifact,
    scaffold_unlinked_sources,
    scan_artifacts,
    suggest_recent_artifacts,
)
from genealogy.schema import read_markdown_frontmatter
from genealogy.validator import validate_dataset


def test_intake_detects_duplicates_and_scaffolds_valid_stubs(tmp_path: Path) -> None:
    art_dir = tmp_path / "artifacts"
    art_dir.mkdir(parents=True)
    f1 = art_dir / "1920_census_west_cocke_tn.png"
    f2 = art_dir / "1920_census_west_copy.png"
    f3 = art_dir / "1918_wwi_draft_smith.pdf"

    f1.write_bytes(b"same-image-bytes")
    f2.write_bytes(b"same-image-bytes")
    f3.write_bytes(b"different-pdf-bytes")

    report = scan_artifacts(tmp_path)
    assert len(report.artifacts) == 3
    assert len(report.unlinked) == 3
    assert len(report.duplicates) == 1

    # Dry run writes nothing
    planned = scaffold_unlinked_sources(tmp_path, dry_run=True)
    assert len(planned) == 3
    assert not (tmp_path / "data" / "sources").exists()

    # Real scaffold creates valid source stubs with matching SHA-256 and leaves artifacts untouched
    created = scaffold_unlinked_sources(tmp_path, dry_run=False)
    assert len(created) == 3
    assert f1.read_bytes() == b"same-image-bytes"

    after = scan_artifacts(tmp_path)
    assert len(after.unlinked) == 0
    assert len(after.linked) == 3

    val = validate_dataset(tmp_path)
    assert val.errors == []
    assert val.warnings == []


def test_intake_flags_duplicate_of_excluded_lead(tmp_path: Path) -> None:
    from genealogy.schema import render_frontmatter
    from genealogy.validator import compute_sha256

    art_dir = tmp_path / "artifacts"
    src_dir = tmp_path / "data" / "sources"
    art_dir.mkdir(parents=True)
    src_dir.mkdir(parents=True)

    orig_wrong = art_dir / "1880_wrong_john.txt"
    orig_wrong.write_text("Wrong John West from Virginia", encoding="utf-8")
    sha = compute_sha256(orig_wrong)

    (src_dir / "S-1880-CENSUS-WRONG.md").write_text(
        render_frontmatter(
            {
                "id": "S-1880-CENSUS-WRONG",
                "title": "Wrong John West",
                "record_type": "census",
                "artifact_path": "artifacts/1880_wrong_john.txt",
                "artifact_sha256": sha,
                "relevance": "excluded",
                "exclusion_reason": "Different man born in VA",
                "individuals_cited": [],
            },
            "## Notes\nExcluded.\n",
        ),
        encoding="utf-8",
    )

    # User accidentally re-downloads the exact same wrong scan under a new filename
    redownload = art_dir / "1880_ancestry_hint_download.txt"
    redownload.write_text("Wrong John West from Virginia", encoding="utf-8")

    rep = scan_artifacts(tmp_path)
    assert len(rep.excluded_duplicates) == 1
    assert rep.excluded_duplicates[0]["artifact"] == "artifacts/1880_ancestry_hint_download.txt"
    assert rep.excluded_duplicates[0]["source_id"] == "S-1880-CENSUS-WRONG"


def test_grab_screenshot_finds_latest_and_handles_duplicates(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "artifacts").mkdir(parents=True)
    screenshots = tmp_path / "Screenshots"
    screenshots.mkdir()

    older = screenshots / "Screenshot 2026-11-19.png"
    newer = screenshots / "Screenshot 2026-11-20.png"
    not_img = screenshots / "notes.txt"
    older.write_bytes(b"older-png-bytes")
    newer.write_bytes(b"newer-png-bytes")
    not_img.write_text("ignore me", encoding="utf-8")

    os.utime(older, (1000.0, 1000.0))
    os.utime(newer, (2000.0, 2000.0))
    os.utime(not_img, (3000.0, 3000.0))

    monkeypatch.setenv("GENEALOGY_SCREENSHOTS_DIR", str(screenshots))

    # Dry run does not copy
    dry = grab_screenshot(repo, dry_run=True)
    assert dry.source_path == newer.resolve()
    assert dry.rel_path == "artifacts/Screenshot 2026-11-20.png"
    assert not (repo / "artifacts" / "Screenshot 2026-11-20.png").exists()

    # Real grab copies newest image
    res = grab_screenshot(repo)
    assert res.already_exists is False
    assert (repo / "artifacts" / "Screenshot 2026-11-20.png").read_bytes() == b"newer-png-bytes"

    # Re-grabbing identical bytes reports already_exists without duplicating
    dup = grab_screenshot(repo)
    assert dup.already_exists is True
    assert dup.existing_rel_path == "artifacts/Screenshot 2026-11-20.png"

    # Explicit --from and --name without extension preserves .png
    res_named = grab_screenshot(repo, source=older, name="1920_census_west")
    assert res_named.rel_path == "artifacts/1920_census_west.png"
    assert (repo / "artifacts" / "1920_census_west.png").read_bytes() == b"older-png-bytes"

    # Path traversal is rejected
    with pytest.raises(ValueError):
        grab_screenshot(repo, source=older, name="../escape.png")


def test_rename_artifact_updates_unlinked_and_linked_sources(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    art_dir = repo / "artifacts"
    art_dir.mkdir(parents=True)
    raw = art_dir / "Screenshot 2026-11-20.png"
    raw.write_bytes(b"census-scan-bytes")

    # Dry run leaves file untouched
    dry = rename_artifact(repo, "artifacts/Screenshot 2026-11-20.png", "1910_census_west", dry_run=True)
    assert dry.new_rel_path == "artifacts/1910_census_west.png"
    assert raw.exists()

    # Rename unlinked artifact (auto-preserves .png extension)
    res = rename_artifact(repo, "Screenshot 2026-11-20.png", "1910_census_west")
    assert res.old_rel_path == "artifacts/Screenshot 2026-11-20.png"
    assert res.new_rel_path == "artifacts/1910_census_west.png"
    assert not raw.exists()
    assert (art_dir / "1910_census_west.png").read_bytes() == b"census-scan-bytes"

    # Scaffold a source, then rename again -> updates artifact_path & validates cleanly
    created = scaffold_unlinked_sources(repo)
    assert len(created) == 1
    _, src_path = created[0]

    res2 = rename_artifact(repo, "artifacts/1910_census_west.png", "1910_census_west_cocke_tn.png")
    assert res2.updated_sources == [created[0][0]]
    meta, _ = read_markdown_frontmatter(src_path)
    assert meta["artifact_path"] == "artifacts/1910_census_west_cocke_tn.png"

    val = validate_dataset(repo)
    assert val.errors == []
    assert val.warnings == []

    # Reject path traversal
    with pytest.raises(ValueError):
        rename_artifact(repo, "1910_census_west_cocke_tn.png", "../outside.png")


def test_cli_grab_screenshot_and_rename_artifact(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "repo"
    (repo / "artifacts").mkdir(parents=True)
    shots = tmp_path / "shots"
    shots.mkdir()
    shot = shots / "Screenshot_2026-11-20.png"
    shot.write_bytes(b"cli-shot-bytes")

    rc1 = main(["grab-screenshot", "--root", str(repo), "--from", str(shots), "--json"])
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["rel_path"] == "artifacts/Screenshot_2026-11-20.png"
    assert out1["already_exists"] is False

    rc2 = main(
        [
            "rename-artifact",
            "artifacts/Screenshot_2026-11-20.png",
            "1930_census_west.png",
            "--root",
            str(repo),
            "--json",
        ]
    )
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["new_rel_path"] == "artifacts/1930_census_west.png"
    assert (repo / "artifacts" / "1930_census_west.png").is_file()


def test_grab_download_finds_latest_and_handles_duplicates(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "artifacts").mkdir(parents=True)
    downloads = tmp_path / "Downloads"
    downloads.mkdir()

    older = downloads / "birth_certificate.jpg"
    newer_pdf = downloads / "1930_census_west.pdf"
    in_progress = downloads / "1940_census.pdf.crdownload"
    older.write_bytes(b"older-jpg-bytes")
    newer_pdf.write_bytes(b"%PDF-1.4 census")
    in_progress.write_bytes(b"partial-download")

    os.utime(older, (1000.0, 1000.0))
    os.utime(newer_pdf, (2000.0, 2000.0))
    os.utime(in_progress, (3000.0, 3000.0))

    monkeypatch.setenv("GENEALOGY_DOWNLOADS_DIR", str(downloads))

    # Dry run does not copy and ignores .crdownload
    dry = grab_download(repo, dry_run=True)
    assert dry.source_path == newer_pdf.resolve()
    assert dry.rel_path == "artifacts/1930_census_west.pdf"
    assert not (repo / "artifacts" / "1930_census_west.pdf").exists()

    # Real grab copies newest valid download
    res = grab_download(repo)
    assert res.already_exists is False
    assert (repo / "artifacts" / "1930_census_west.pdf").read_bytes() == b"%PDF-1.4 census"

    # Re-grabbing identical bytes reports already_exists
    dup = grab_download(repo)
    assert dup.already_exists is True
    assert dup.existing_rel_path == "artifacts/1930_census_west.pdf"

    # Explicit --from and --name without extension preserves .jpg
    res_named = grab_download(repo, source=older, name="1905_birth_west")
    assert res_named.rel_path == "artifacts/1905_birth_west.jpg"
    assert (repo / "artifacts" / "1905_birth_west.jpg").read_bytes() == b"older-jpg-bytes"

    # Path traversal is rejected
    with pytest.raises(ValueError):
        grab_download(repo, source=older, name="../escape.jpg")


def test_intake_prompts_and_suggests_recent_screenshots_and_downloads(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = tmp_path / "repo"
    (repo / "artifacts").mkdir(parents=True)
    shots = tmp_path / "Screenshots"
    downloads = tmp_path / "Downloads"
    shots.mkdir()
    downloads.mkdir()

    shot1 = shots / "Screenshot 2026-11-20.png"
    dl_census = downloads / "1920_census_record.pdf"
    dl_other = downloads / "receipt.pdf"
    shot1.write_bytes(b"shot1-bytes")
    dl_census.write_bytes(b"census-pdf-bytes")
    dl_other.write_bytes(b"receipt-pdf-bytes")

    os.utime(shot1, (1500.0, 1500.0))
    os.utime(dl_census, (2000.0, 2000.0))
    os.utime(dl_other, (2500.0, 2500.0))

    monkeypatch.setenv("GENEALOGY_SCREENSHOTS_DIR", str(shots))
    monkeypatch.setenv("GENEALOGY_DOWNLOADS_DIR", str(downloads))

    # API suggestion returns newest first across both folders with genealogy hint
    cands = suggest_recent_artifacts(repo, limit=5)
    assert [c.path.name for c in cands] == [
        "receipt.pdf",
        "1920_census_record.pdf",
        "Screenshot 2026-11-20.png",
    ]
    assert cands[1].genealogy_hint is True
    assert cands[1].suggested_command == f'genealogy grab-download --from "{dl_census.resolve()}"'
    assert cands[2].suggested_command == "genealogy grab-screenshot"

    # CLI intake with no artifacts prompts grab-screenshot / grab-download and lists recent files
    rc = main(["intake", "--root", str(repo)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "No artifacts found in artifacts/." in out
    assert "genealogy grab-screenshot" in out
    assert "genealogy grab-download" in out
    assert "1920_census_record.pdf" in out
    assert "Screenshot 2026-11-20.png" in out
    assert "Suggested copy:" in out

    # CLI intake --json also includes suggestions when no unlinked artifacts exist
    rc_json = main(["intake", "--root", str(repo), "--json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total_artifacts"] == 0
    assert len(payload["suggestions"]) == 3

    # CLI grab-download --list and grab-download --json
    rc_list = main(["grab-download", "--root", str(repo), "--list", "--json"])
    assert rc_list == 0
    dl_list = json.loads(capsys.readouterr().out)
    assert [item["name"] for item in dl_list] == ["receipt.pdf", "1920_census_record.pdf"]

    rc_grab = main(["grab-download", "--root", str(repo), "--from", str(dl_census), "--json"])
    assert rc_grab == 0
    grab_out = json.loads(capsys.readouterr().out)
    assert grab_out["rel_path"] == "artifacts/1920_census_record.pdf"
    assert (repo / "artifacts" / "1920_census_record.pdf").is_file()


def test_pick_by_number_on_intake_and_grab_commands(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = tmp_path / "repo"
    (repo / "artifacts").mkdir(parents=True)
    shots = tmp_path / "Screenshots"
    downloads = tmp_path / "Downloads"
    shots.mkdir()
    downloads.mkdir()

    shot1 = shots / "Screenshot_1.png"
    dl_census = downloads / "1920_census.pdf"
    dl_other = downloads / "notes.txt"
    shot1.write_bytes(b"shot1-bytes")
    dl_census.write_bytes(b"census-bytes")
    dl_other.write_bytes(b"other-bytes")

    os.utime(shot1, (1000.0, 1000.0))
    os.utime(dl_census, (2000.0, 2000.0))
    os.utime(dl_other, (3000.0, 3000.0))

    monkeypatch.setenv("GENEALOGY_SCREENSHOTS_DIR", str(shots))
    monkeypatch.setenv("GENEALOGY_DOWNLOADS_DIR", str(downloads))

    # 1 = notes.txt, 2 = 1920_census.pdf, 3 = Screenshot_1.png
    # Pick 2 and 3 directly from `genealogy intake --pick 2,3`
    rc_pick = main(["intake", "--root", str(repo), "--pick", "2,3", "--json"])
    assert rc_pick == 0
    picked = json.loads(capsys.readouterr().out)
    assert [p["rel_path"] for p in picked] == [
        "artifacts/1920_census.pdf",
        "artifacts/Screenshot_1.png",
    ]
    assert (repo / "artifacts" / "1920_census.pdf").is_file()
    assert (repo / "artifacts" / "Screenshot_1.png").is_file()

    # Positional pick on grab-download: `genealogy grab-download 1` copies notes.txt
    rc_dl = main(["grab-download", "1", "--root", str(repo), "--json"])
    assert rc_dl == 0
    dl_out = json.loads(capsys.readouterr().out)
    assert dl_out["rel_path"] == "artifacts/notes.txt"

    # Interactive `genealogy intake --pick` (when artifacts/ is empty)
    repo2 = tmp_path / "repo2"
    (repo2 / "artifacts").mkdir(parents=True)
    monkeypatch.setattr("builtins.input", lambda _: "2")
    rc_inter = main(["intake", "--root", str(repo2), "--pick"])
    assert rc_inter == 0
    capsys.readouterr()
    assert (repo2 / "artifacts" / "1920_census.pdf").is_file()

    # Out-of-range pick returns non-zero cleanly
    rc_bad = main(["grab-download", "99", "--root", str(repo2)])
    assert rc_bad == 1
    assert "out of range" in capsys.readouterr().err


def test_intake_surfaces_downloads_newer_than_existing_artifacts(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = tmp_path / "repo"
    art_dir = repo / "artifacts"
    art_dir.mkdir(parents=True)
    shots = tmp_path / "Screenshots"
    downloads = tmp_path / "Downloads"
    shots.mkdir()
    downloads.mkdir()

    existing_art = art_dir / "earlier_session_scan.png"
    existing_art.write_bytes(b"existing-artifact")
    os.utime(existing_art, (1000.0, 1000.0))

    old_dl = downloads / "old_unrelated.pdf"
    new_dl1 = downloads / "1910_census_p1.pdf"
    new_dl2 = downloads / "1910_census_p2.pdf"
    old_dl.write_bytes(b"old-dl")
    new_dl1.write_bytes(b"new-dl-1")
    new_dl2.write_bytes(b"new-dl-2")
    os.utime(old_dl, (500.0, 500.0))
    os.utime(new_dl1, (2000.0, 2000.0))
    os.utime(new_dl2, (3000.0, 3000.0))

    monkeypatch.setenv("GENEALOGY_SCREENSHOTS_DIR", str(shots))
    monkeypatch.setenv("GENEALOGY_DOWNLOADS_DIR", str(downloads))

    rc = main(["intake", "--root", str(repo)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Newer files found in Screenshots/Downloads" in out
    assert "1910_census_p2.pdf" in out
    assert "1910_census_p1.pdf" in out
    assert "old_unrelated.pdf" not in out

    rc_json = main(["intake", "--root", str(repo), "--json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert [c["name"] for c in payload["newer_candidates"]] == [
        "1910_census_p2.pdf",
        "1910_census_p1.pdf",
    ]
    assert all(c["newer_than_latest_artifact"] for c in payload["newer_candidates"])

    # Pick 1,2 copies both newer downloads
    rc_pick = main(["intake", "--root", str(repo), "--pick", "1,2"])
    assert rc_pick == 0
    capsys.readouterr()
    assert (art_dir / "1910_census_p1.pdf").is_file()
    assert (art_dir / "1910_census_p2.pdf").is_file()


def test_add_artifact_no_clobber_lowercase_dedup_and_source_link(
    tmp_path: Path, capsys
) -> None:
    repo = tmp_path / "repo"
    (repo / "artifacts").mkdir(parents=True)
    src_dir = repo / "data" / "sources"
    src_dir.mkdir(parents=True)

    # Existing source without artifact_path
    source_file = src_dir / "S-1910-CENSUS-WEST.md"
    source_file.write_text(
        "---\n"
        "id: S-1910-CENSUS-WEST\n"
        "title: 1910 U.S. Federal Census\n"
        "record_type: census\n"
        "date: '1910-04-22'\n"
        "source_type: original\n"
        "information_type: undetermined\n"
        "---\n"
        "## Formal Citation\n1910 census.\n",
        encoding="utf-8",
    )

    uploads = tmp_path / "chat_uploads"
    uploads.mkdir()
    upload1 = uploads / "IMG_1910_Census.PNG"
    upload1.write_bytes(b"census-page-1-bytes")

    # Dry-run previews without writing artifact or updating source
    res_dry = add_artifact(
        repo,
        upload1,
        name="1910_Census_West_TN",
        source_id="S-1910-CENSUS-WEST",
        dry_run=True,
    )
    assert res_dry.rel_path == "artifacts/1910_census_west_tn.png"
    assert res_dry.source_updated is True
    assert not (repo / "artifacts" / "1910_census_west_tn.png").exists()
    meta_before, _ = read_markdown_frontmatter(source_file)
    assert not meta_before.get("artifact_path")

    # Real run via CLI: lowercases name, preserves extension, links source, outputs JSON
    rc = main(
        [
            "add-artifact",
            str(upload1),
            "--name",
            "1910_Census_West_TN",
            "--source",
            "S-1910-CENSUS-WEST",
            "--root",
            str(repo),
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rel_path"] == "artifacts/1910_census_west_tn.png"
    assert payload["already_exists"] is False
    assert payload["linked_source_id"] == "S-1910-CENSUS-WEST"
    assert payload["source_updated"] is True
    assert (repo / "artifacts" / "1910_census_west_tn.png").read_bytes() == b"census-page-1-bytes"

    meta_after, _ = read_markdown_frontmatter(source_file)
    assert meta_after["artifact_path"] == "artifacts/1910_census_west_tn.png"
    assert meta_after["artifact_sha256"] == payload["sha256"]

    # Re-adding identical bytes deduplicates instead of creating a second file
    upload1_copy = uploads / "Duplicate_Copy.PNG"
    upload1_copy.write_bytes(b"census-page-1-bytes")
    res_dup = add_artifact(
        repo,
        upload1_copy,
        name="another_name.png",
        source_id="S-1910-CENSUS-WEST",
    )
    assert res_dup.already_exists is True
    assert res_dup.existing_rel_path == "artifacts/1910_census_west_tn.png"
    assert res_dup.source_updated is False
    assert not (repo / "artifacts" / "another_name.png").exists()

    # No-clobber: different bytes targeting an existing filename MUST fail
    upload2 = uploads / "Different_Scan.png"
    upload2.write_bytes(b"different-page-bytes")
    with pytest.raises(FileExistsError):
        add_artifact(repo, upload2, name="1910_census_west_tn.png")
    # Original artifact untouched
    assert (repo / "artifacts" / "1910_census_west_tn.png").read_bytes() == b"census-page-1-bytes"

    # Refuses to overwrite an existing conflicting artifact_path on --source (and does not copy file)
    with pytest.raises(ValueError, match="already links"):
        add_artifact(repo, upload2, name="1910_census_west_p2.png", source_id="S-1910-CENSUS-WEST")
    assert not (repo / "artifacts" / "1910_census_west_p2.png").exists()

    # Refuses missing --source before copying file
    with pytest.raises(FileNotFoundError, match="Source not found"):
        add_artifact(repo, upload2, name="1910_census_west_p2.png", source_id="S-NO-SUCH-SOURCE")
    assert not (repo / "artifacts" / "1910_census_west_p2.png").exists()

    # Excluded lead detection surfaces warning on CLI output
    excluded_upload = uploads / "Wrong_Person.JPG"
    excluded_upload.write_bytes(b"wrong-person-scan")
    res_ex_init = add_artifact(repo, excluded_upload)
    assert res_ex_init.rel_path == "artifacts/wrong_person.jpg"
    (src_dir / "S-1910-CENSUS-WRONG.md").write_text(
        "---\n"
        "id: S-1910-CENSUS-WRONG\n"
        "title: Wrong Person Census\n"
        "record_type: census\n"
        "date: '1910'\n"
        "artifact_path: artifacts/wrong_person.jpg\n"
        f"artifact_sha256: {res_ex_init.sha256}\n"
        "source_type: original\n"
        "information_type: undetermined\n"
        "relevance: excluded\n"
        "excluded_for: [I-WEST-CLAUDE-1886]\n"
        "exclusion_reason: Different family\n"
        "---\n"
        "## Formal Citation\nWrong family.\n",
        encoding="utf-8",
    )
    rc_ex = main(["add-artifact", str(excluded_upload), "--root", str(repo)])
    assert rc_ex == 0
    ex_out = capsys.readouterr().out
    assert "EXCLUDED" in ex_out
    assert "S-1910-CENSUS-WRONG" in ex_out
