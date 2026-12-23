"""Tests for token-efficiency CLI commands, compact flags, lookup, schema, and batch apply."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from genealogy.cli import main as cli_main
from genealogy.db import build_sqlite, lookup_records, run_sql_query
from genealogy.loader import load_dataset
from genealogy.mutations import add_relationship_edge, apply_batch, parse_payload_text

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_DIR = REPO_ROOT / "examples" / "west-family"


def _copy_example(tmp_path: Path) -> Path:
    dest = tmp_path / "west"
    shutil.copytree(EXAMPLE_DIR, dest)
    return dest


# --- 1. validate --quiet ---


def test_validate_quiet_pass(capsys) -> None:
    rc = cli_main(["validate", "--root", str(EXAMPLE_DIR), "--quiet"])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("PASS:")
    assert len(out.splitlines()) == 1


def test_validate_quiet_fail(tmp_path: Path, capsys) -> None:
    ws = _copy_example(tmp_path)
    (ws / "data" / "individuals" / "I-BAD-FILE-1900.md").write_text(
        "---\nid: I-WRONG-ID-1900\nprimary_name: Bad\n---\n",
        encoding="utf-8",
    )
    rc = cli_main(["validate", "--root", str(ws), "--quiet"])
    assert rc == 1
    out = capsys.readouterr().out
    assert out.startswith("FAIL:")
    assert "[ERROR]" in out


# --- 2. intake --unlinked-only & --no-suggestions ---


def test_intake_unlinked_only_and_no_suggestions(tmp_path: Path, capsys) -> None:
    ws = _copy_example(tmp_path)
    # Add one new unlinked artifact
    (ws / "artifacts" / "1850_census_new.txt").write_text("census scan\n", encoding="utf-8")

    rc = cli_main(
        ["intake", "--root", str(ws), "--unlinked-only", "--no-suggestions"]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "1850_census_new.txt" in out
    assert "UNLINKED" in out
    assert "linked artifact(s) omitted" in out
    assert "Screenshots & Downloads" not in out


def test_intake_unlinked_only_json(tmp_path: Path, capsys) -> None:
    ws = _copy_example(tmp_path)
    (ws / "artifacts" / "1850_census_new.txt").write_text("census scan\n", encoding="utf-8")

    rc = cli_main(
        ["intake", "--root", str(ws), "--unlinked-only", "--no-suggestions", "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["unlinked_count"] == 1
    assert len(payload["artifacts"]) == 1
    assert payload["artifacts"][0]["path"] == "artifacts/1850_census_new.txt"
    assert "suggestions" not in payload


# --- 3. gaps --summary / --section / --limit / --person ---


def test_gaps_summary_and_filters(capsys) -> None:
    rc_full = cli_main(["gaps", "--root", str(EXAMPLE_DIR)])
    assert rc_full == 0
    full_out = capsys.readouterr().out

    rc_sum = cli_main(["gaps", "--root", str(EXAMPLE_DIR), "--summary", "--limit", "2"])
    assert rc_sum == 0
    sum_out = capsys.readouterr().out
    assert "Research Gap Summary" in sum_out
    assert "Counts:" in sum_out
    assert len(sum_out) < len(full_out)

    rc_sec = cli_main(["gaps", "--root", str(EXAMPLE_DIR), "--section", "census", "--limit", "1"])
    assert rc_sec == 0
    sec_out = capsys.readouterr().out
    assert "Missing Regional National Censuses" in sec_out
    assert "Promotion-Ready" not in sec_out

    rc_person = cli_main(
        ["gaps", "--root", str(EXAMPLE_DIR), "--person", "I-WEST-CLAUDE-1886", "--json"]
    )
    assert rc_person == 0
    p_data = json.loads(capsys.readouterr().out)
    assert p_data["person"] == "I-WEST-CLAUDE-1886"
    for row in p_data["census_gaps"]:
        assert row["individual_id"] == "I-WEST-CLAUDE-1886"


# --- 4. schema command ---


def test_schema_templates_and_json(capsys) -> None:
    for entity in ("individual", "source", "relationship", "constraint", "place", "apply"):
        rc = cli_main(["schema", entity])
        assert rc == 0
        out = capsys.readouterr().out
        assert len(out) > 100

    rc = cli_main(["schema", "individual", "--json"])
    assert rc == 0
    schema = json.loads(capsys.readouterr().out)
    assert "properties" in schema
    assert "primary_name" in schema["properties"]


# --- 5. lookup & SQLite caching / query --compact ---


def test_lookup_by_id_surname_year_and_source(capsys) -> None:
    rows = lookup_records(EXAMPLE_DIR, terms=["I-WEST-CLAUDE-1886"])
    assert len(rows) == 1
    assert rows[0]["id"] == "I-WEST-CLAUDE-1886"
    assert rows[0]["parents"]
    assert rows[0]["sources"]

    rc = cli_main(["lookup", "--root", str(EXAMPLE_DIR), "--surname", "West", "--year", "1886"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "I-WEST-CLAUDE-1886" in out
    assert "Parents:" in out

    # Lookup by source ID returns individuals cited by that source
    ds = load_dataset(EXAMPLE_DIR)
    sample_sid = next(iter(ds.sources))
    src_rows = lookup_records(EXAMPLE_DIR, terms=[sample_sid])
    assert {r["id"] for r in src_rows} == set(ds.sources[sample_sid].data.individuals_cited)


def test_query_compact_and_sqlite_cache_reuse(tmp_path: Path, capsys) -> None:
    ws = _copy_example(tmp_path)
    db_path = build_sqlite(ws)
    # Bump db mtime slightly so it is definitively >= data/ mtimes
    future = time.time() + 5
    os.utime(db_path, (future, future))

    rows = run_sql_query(ws, "SELECT id, primary_name FROM individuals WHERE id = 'I-WEST-CLAUDE-1886'")
    assert len(rows) == 1
    assert rows[0]["primary_name"] == "Claude West"

    rc = cli_main(
        [
            "query",
            "--root",
            str(ws),
            "--compact",
            "SELECT id, primary_name FROM individuals WHERE id = 'I-WEST-CLAUDE-1886'",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "id=I-WEST-CLAUDE-1886" in out
    assert "primary_name=Claude West" in out


# --- 6. apply batch upsert & GPS conflict preservation ---


def test_apply_batch_create_merge_and_conflict_preservation(tmp_path: Path) -> None:
    ws = _copy_example(tmp_path)
    scan = ws / "artifacts" / "1850_census_test.txt"
    scan.write_text("1850 census page content\n", encoding="utf-8")

    # Batch 1: create 1 source + 2 new individuals + update 1 existing individual (with conflicting birth date) + 2 relationships
    payload_yaml = """\
source:
  id: S-1850-CENSUS-WEST-TEST
  title: "1850 U.S. Federal Census, Test Household"
  record_type: census
  date: "1850-09-12"
  jurisdiction: "Cocke County, Tennessee, USA"
  artifact_path: "artifacts/1850_census_test.txt"
  source_type: original
  information_type: undetermined
  body: |
    ## Formal Citation
    1850 U.S. census, Cocke County, Tennessee.

    ## Verbatim Transcription & Extracted Data
    - Line 1: West, Thomas | 40 | M | Farmer | TN
    - Line 2: West, Sarah | 36 | F | TN
individuals:
  - id: I-WEST-THOMAS-1810
    primary_name: "Thomas West"
    sex: M
    birth: { date: "abt 1810", place: "Tennessee" }
    events:
      - { type: census, date: "1850-09-12", place: "Cocke County, Tennessee", description: "Age 40, Farmer" }
    status: tentative
  - id: I-WEST-SARAH-1814
    primary_name: "Sarah West"
    sex: F
    birth: { date: "abt 1814", place: "Tennessee" }
    status: tentative
  - id: I-WEST-CLAUDE-1886
    name_variants: ["C. M. West"]
    birth: { date: "1887-05", place: "Cocke County, Tennessee, USA" }
    status: tentative
relationships:
  - type: marriage
    person_1: I-WEST-THOMAS-1810
    person_2: I-WEST-SARAH-1814
    confidence: probable
  - type: parent_child
    person_1: I-WEST-THOMAS-1810
    person_2: I-WEST-CLAUDE-1886
    confidence: probable
"""
    payload = parse_payload_text(payload_yaml)

    # Dry-run should not touch disk
    dry = apply_batch(ws, payload, dry_run=True)
    assert dry.dry_run is True
    assert dry.sources_created == ["S-1850-CENSUS-WEST-TEST"]
    assert not (ws / "data" / "sources" / "S-1850-CENSUS-WEST-TEST.md").exists()

    # Real apply
    res = apply_batch(ws, payload, dry_run=False, validate=True)
    assert res.sources_created == ["S-1850-CENSUS-WEST-TEST"]
    assert set(res.individuals_created) == {"I-WEST-THOMAS-1810", "I-WEST-SARAH-1814"}
    assert res.individuals_updated == ["I-WEST-CLAUDE-1886"]
    assert res.relationships_added == 2
    assert len(res.conflicts) == 1
    assert "I-WEST-CLAUDE-1886" in res.conflicts[0]

    ds = load_dataset(ws)
    # Auto-computed SHA-256 and bidirectional individuals_cited
    src = ds.sources["S-1850-CENSUS-WEST-TEST"].data
    assert src.artifact_sha256 is not None and len(src.artifact_sha256) == 64
    assert {"I-WEST-THOMAS-1810", "I-WEST-SARAH-1814", "I-WEST-CLAUDE-1886"} <= set(src.individuals_cited)

    # Existing confirmed individual was NOT overwritten or downgraded; conflict was logged
    claude = ds.individuals["I-WEST-CLAUDE-1886"]
    assert claude.data.status == "confirmed"
    assert claude.data.birth is not None
    assert claude.data.birth.date == "1886-05-14"
    assert "S-1850-CENSUS-WEST-TEST" in claude.data.birth.sources
    assert "C. M. West" in claude.data.name_variants
    assert "1887-05" in claude.body

    # Re-applying the exact same batch is idempotent (no duplicate edges or events)
    res2 = apply_batch(ws, payload, dry_run=False, validate=True)
    assert res2.relationships_added == 0
    assert res2.relationships_updated == 0
    ds2 = load_dataset(ws)
    assert len(ds2.individuals["I-WEST-THOMAS-1810"].data.events) == 1


def test_apply_cli_stdin_and_add_relationship(tmp_path: Path, capsys) -> None:
    ws = _copy_example(tmp_path)
    ds_before = load_dataset(ws)
    sample_sid = next(sid for sid, s in ds_before.sources.items() if s.data.relevance == "relevant")

    # Add a new sibling relationship via CLI
    rc = cli_main(
        [
            "add-relationship",
            "sibling",
            "I-WEST-CLAUDE-1886",
            "I-RAINWATER-OCTA-1890",
            "--source",
            sample_sid,
            "--confidence",
            "speculative",
            "--notes",
            "Test edge",
            "--root",
            str(ws),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "+1 relationship(s)" in out

    # Merging the reversed symmetric pair updates instead of duplicating
    res = add_relationship_edge(
        ws,
        rel_type="sibling",
        person_1="I-RAINWATER-OCTA-1890",
        person_2="I-WEST-CLAUDE-1886",
        sources=[sample_sid],
        confidence="probable",
        validate=False,
    )
    assert res.relationships_added == 0
    assert res.relationships_updated == 1


# --- 7. Colonial / surname-fluid lookup (--given, --spouse, --place, accent-folding, undated-birth era) ---


def test_lookup_surname_fluid_colonial_scenario(tmp_path: Path, capsys) -> None:
    """Verify Francisco Molena (no birth date, 1650 Rancho El Palo, m. María de la Cruz)
    is discoverable via --given/--year, --spouse, and --place even when searching for
    a different surname ('Juarez') returns 0 hits.
    """
    ws = _copy_example(tmp_path)
    payload = parse_payload_text(
        """\
source:
  id: S-1650-CHURCH-MOLENA-EL-PALO
  title: "1650 Parroquia de San Pedro Baptismal Record, Rancho El Palo"
  record_type: church
  date: "1650-06-14"
  jurisdiction: "Parroquia de San Pedro, Jalisco, Nueva España"
  source_type: original
  information_type: primary
  body: |
    ## Formal Citation
    Parroquia de San Pedro, Libro 1, f. 12.

    ## Verbatim Transcription & Extracted Data
    Padres: Francisco Molena y María de la Cruz, vecinos del Rancho El Palo.
    Padrinos: Juan Pérez y Juana López.
individuals:
  - id: I-MOLENA-FRANCISCO-UNKNOWN
    primary_name: "Francisco Molena"
    given_name: "Francisco"
    surname: "Molena"
    sex: M
    events:
      - type: residence
        date: "1650-06-14"
        place: "Rancho El Palo, Parroquia de San Pedro"
        description: "Vecino del Rancho El Palo"
    status: tentative
  - id: I-CRUZ-MARIA-UNKNOWN
    primary_name: "María de la Cruz"
    given_name: "María"
    surname: "de la Cruz"
    sex: F
    status: tentative
relationships:
  - type: marriage
    person_1: I-MOLENA-FRANCISCO-UNKNOWN
    person_2: I-CRUZ-MARIA-UNKNOWN
    date: "bef 1650-06-14"
    place: "Parroquia de San Pedro"
    confidence: probable
"""
    )
    res = apply_batch(ws, payload, validate=True, skip_artifacts=True)
    assert res.validation is not None and res.validation.is_valid(strict=False)

    # Surname-only lookup for 'Juarez' misses (as expected before alias is known)
    assert lookup_records(ws, surname="Juarez") == []

    # Given name + era (no birth date on profile!) finds Francisco Molena via event/source year
    by_given_era = lookup_records(ws, given="Francisco", year=1650, window=15)
    assert [r["id"] for r in by_given_era] == ["I-MOLENA-FRANCISCO-UNKNOWN"]

    # Spouse lookup (accent-insensitive: 'Maria' matches 'María') finds Francisco Molena
    by_spouse = lookup_records(ws, spouse="Maria de la Cruz")
    assert [r["id"] for r in by_spouse] == ["I-MOLENA-FRANCISCO-UNKNOWN"]

    # Place lookup finds both spouses (one via event place, one via relationship/source jurisdiction)
    by_place = lookup_records(ws, place="El Palo")
    assert "I-MOLENA-FRANCISCO-UNKNOWN" in {r["id"] for r in by_place}

    # Source jurisdiction place lookup (accent-insensitive: 'Espana' matches 'España')
    by_jurisdiction = lookup_records(ws, place="Nueva Espana")
    assert {"I-MOLENA-FRANCISCO-UNKNOWN", "I-CRUZ-MARIA-UNKNOWN"} <= {
        r["id"] for r in by_jurisdiction
    }

    # CLI prints extra Places: line when birth/death place is absent
    rc = cli_main(
        ["lookup", "--root", str(ws), "--given", "Francisco", "--spouse", "Maria", "--place", "El Palo"]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "I-MOLENA-FRANCISCO-UNKNOWN" in out
    assert "Places:" in out
    assert "Rancho El Palo" in out


# --- 8. Trimmed AGENTS.md size & essential rules check ---


def test_agents_md_is_compact_and_retains_core_rules() -> None:
    agents_md = (REPO_ROOT / "plugin" / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    assert len(agents_md.encode("utf-8")) < 8500
    for required in (
        "Genealogical Proof Standard",
        "artifacts/",
        "notes/",
        "workspace/",
        "genealogy schema",
        "genealogy lookup",
        "genealogy apply",
        "marriage_investigation",
        "TOOLKIT_FEEDBACK.md",
        "surname fluidity",
        "Full investigation on any ambiguity",
    ):
        assert required.lower() in agents_md.lower()
