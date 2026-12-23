"""SQLite + FTS5 compiler and query helper for a genealogy dataset."""

from __future__ import annotations

import json
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any

from genealogy.loader import Dataset, load_dataset

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE individuals (
    id TEXT PRIMARY KEY,
    primary_name TEXT NOT NULL,
    name_variants_json TEXT NOT NULL,
    sex TEXT NOT NULL,
    living INTEGER NOT NULL,
    birth_date TEXT,
    birth_place TEXT,
    death_date TEXT,
    death_place TEXT,
    status TEXT NOT NULL,
    external_ids_json TEXT NOT NULL,
    body TEXT NOT NULL
);

CREATE TABLE individual_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    individual_id TEXT NOT NULL REFERENCES individuals(id),
    event_type TEXT NOT NULL,
    event_date TEXT,
    event_place TEXT,
    tract TEXT,
    description TEXT,
    sources_json TEXT NOT NULL
);

CREATE TABLE sources (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    record_type TEXT NOT NULL,
    record_date TEXT,
    jurisdiction TEXT,
    repository TEXT,
    url TEXT,
    links_json TEXT NOT NULL,
    artifact_path TEXT,
    artifact_sha256 TEXT,
    source_type TEXT,
    information_type TEXT,
    relevance TEXT NOT NULL,
    excluded_for_json TEXT NOT NULL,
    exclusion_reason TEXT,
    body TEXT NOT NULL
);

CREATE TABLE source_citations (
    source_id TEXT NOT NULL,
    individual_id TEXT NOT NULL,
    PRIMARY KEY (source_id, individual_id)
);

CREATE TABLE relationships (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rel_type TEXT NOT NULL,
    person_1 TEXT NOT NULL,
    person_2 TEXT NOT NULL,
    subtype TEXT,
    rel_date TEXT,
    end_date TEXT,
    place TEXT,
    confidence TEXT NOT NULL,
    sources_json TEXT NOT NULL,
    notes TEXT NOT NULL
);

CREATE TABLE relationship_constraints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    constraint_id TEXT,
    constraint_type TEXT NOT NULL,
    person_1 TEXT NOT NULL,
    person_2 TEXT NOT NULL,
    steps_1 INTEGER NOT NULL,
    steps_2 INTEGER NOT NULL,
    symmetric INTEGER NOT NULL,
    common_ancestor_sex TEXT,
    common_ancestor_surname TEXT,
    confidence TEXT NOT NULL,
    sources_json TEXT NOT NULL,
    notes TEXT NOT NULL
);

CREATE TABLE places (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    aliases_json TEXT NOT NULL,
    place_type TEXT NOT NULL,
    parent_place TEXT,
    jurisdiction_history_json TEXT NOT NULL,
    people_json TEXT NOT NULL,
    sources_json TEXT NOT NULL,
    status TEXT NOT NULL,
    body TEXT NOT NULL
);

CREATE VIRTUAL TABLE fts_records USING fts5(
    entity_type,
    entity_id,
    title,
    content
);
"""


def build_sqlite(root: Path | str, out_path: Path | str | None = None) -> Path:
    """Compile `<root>/data/` into a SQLite database with FTS5 full-text search."""
    ds = load_dataset(root)
    if out_path is None:
        db_path = ds.root / "build" / "genealogy.sqlite"
    else:
        db_path = Path(out_path).resolve()

    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(str(db_path))
    try:
        _populate_connection(conn, ds)
    finally:
        conn.close()
    return db_path


def _populate_connection(conn: sqlite3.Connection, ds: Dataset) -> None:
    conn.executescript(SCHEMA_SQL)

    for iid, ind in ds.individuals.items():
        d = ind.data
        conn.execute(
            """
            INSERT INTO individuals (
                id, primary_name, name_variants_json, sex, living,
                birth_date, birth_place, death_date, death_place,
                status, external_ids_json, body
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                iid,
                d.primary_name,
                json.dumps(d.name_variants),
                d.sex,
                int(d.living),
                d.birth.date if d.birth else None,
                d.birth.place if d.birth else None,
                d.death.date if d.death else None,
                d.death.place if d.death else None,
                d.status,
                json.dumps(d.external_ids),
                ind.body,
            ),
        )
        if d.birth:
            conn.execute(
                """
                INSERT INTO individual_events (
                    individual_id, event_type, event_date, event_place, description, sources_json
                ) VALUES (?, 'birth', ?, ?, NULL, ?)
                """,
                (iid, d.birth.date, d.birth.place, json.dumps(d.birth.sources)),
            )
        if d.death:
            conn.execute(
                """
                INSERT INTO individual_events (
                    individual_id, event_type, event_date, event_place, description, sources_json
                ) VALUES (?, 'death', ?, ?, NULL, ?)
                """,
                (iid, d.death.date, d.death.place, json.dumps(d.death.sources)),
            )
        for ev in d.events:
            conn.execute(
                """
                INSERT INTO individual_events (
                    individual_id, event_type, event_date, event_place, tract, description, sources_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (iid, ev.type, ev.date, ev.place, ev.tract, ev.description, json.dumps(ev.sources)),
            )

        searchable = " ".join(
            part
            for part in [
                d.primary_name,
                " ".join(d.name_variants),
                d.birth.place if d.birth and d.birth.place else "",
                d.death.place if d.death and d.death.place else "",
                " ".join(ev.tract for ev in d.events if ev.tract),
                ind.body,
            ]
            if part
        )
        fts_title = f"[EXCLUDED] {d.primary_name}" if d.status == "excluded" else d.primary_name
        conn.execute(
            "INSERT INTO fts_records (entity_type, entity_id, title, content) VALUES (?, ?, ?, ?)",
            ("individual", iid, fts_title, searchable),
        )

    for sid, src in ds.sources.items():
        s = src.data
        links_data = [lnk.model_dump() for lnk in s.links]
        conn.execute(
            """
            INSERT INTO sources (
                id, title, record_type, record_date, jurisdiction, repository,
                url, links_json, artifact_path, artifact_sha256, source_type,
                information_type, relevance, excluded_for_json, exclusion_reason, body
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid,
                s.title,
                s.record_type,
                s.date,
                s.jurisdiction,
                s.repository,
                s.url,
                json.dumps(links_data),
                s.artifact_path,
                s.artifact_sha256,
                s.source_type,
                s.information_type,
                s.relevance,
                json.dumps(s.excluded_for),
                s.exclusion_reason,
                src.body,
            ),
        )
        for iid in s.individuals_cited:
            conn.execute(
                "INSERT OR IGNORE INTO source_citations (source_id, individual_id) VALUES (?, ?)",
                (sid, iid),
            )
        searchable = " ".join(
            part
            for part in [
                s.title,
                s.jurisdiction or "",
                s.repository or "",
                s.exclusion_reason or "",
                src.body,
            ]
            if part
        )
        fts_src_title = f"[EXCLUDED] {s.title}" if s.relevance == "excluded" else s.title
        conn.execute(
            "INSERT INTO fts_records (entity_type, entity_id, title, content) VALUES (?, ?, ?, ?)",
            ("source", sid, fts_src_title, searchable),
        )

    for rel in ds.relationships:
        conn.execute(
            """
            INSERT INTO relationships (
                rel_type, person_1, person_2, subtype, rel_date, end_date,
                place, confidence, sources_json, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rel.type,
                rel.person_1,
                rel.person_2,
                rel.subtype,
                rel.date,
                rel.end_date,
                rel.place,
                rel.confidence,
                json.dumps(rel.sources),
                rel.notes,
            ),
        )

    for idx, con in enumerate(ds.constraints, start=1):
        conn.execute(
            """
            INSERT INTO relationship_constraints (
                constraint_id, constraint_type, person_1, person_2, steps_1, steps_2,
                symmetric, common_ancestor_sex, common_ancestor_surname,
                confidence, sources_json, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                con.id or f"C-{idx:03d}",
                con.type,
                con.person_1,
                con.person_2,
                con.steps_1,
                con.steps_2,
                1 if con.symmetric else 0,
                con.common_ancestor_sex,
                con.common_ancestor_surname,
                con.confidence,
                json.dumps(con.sources),
                con.notes,
            ),
        )

    for pid, place in ds.places.items():
        p = place.data
        conn.execute(
            """
            INSERT INTO places (
                id, name, aliases_json, place_type, parent_place,
                jurisdiction_history_json, people_json, sources_json, status, body
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p.id,
                p.name,
                json.dumps(p.aliases),
                p.place_type,
                p.parent_place,
                json.dumps([j.model_dump() for j in p.jurisdiction_history]),
                json.dumps([person.model_dump() for person in p.people]),
                json.dumps(p.sources),
                p.status,
                place.body,
            ),
        )
        searchable = " ".join(
            part
            for part in [
                p.name,
                *p.aliases,
                p.place_type,
                p.parent_place or "",
                *(j.civil or "" for j in p.jurisdiction_history),
                *(j.ecclesiastical or "" for j in p.jurisdiction_history),
                *(person.name for person in p.people),
                place.body,
            ]
            if part
        )
        conn.execute(
            "INSERT INTO fts_records (entity_type, entity_id, title, content) VALUES (?, ?, ?, ?)",
            ("place", pid, p.name, searchable),
        )

    conn.commit()


def _latest_data_mtime(root: Path) -> float:
    """Return the newest mtime across canonical files in `<root>/data/`."""
    data_dir = root / "data"
    if not data_dir.exists():
        return 0.0
    newest = 0.0
    for p in data_dir.rglob("*"):
        if p.is_file():
            try:
                mt = p.stat().st_mtime
                if mt > newest:
                    newest = mt
            except OSError:
                continue
    return newest


def _open_query_db(root: Path | str) -> sqlite3.Connection:
    """Open a fresh read-only SQLite DB, reusing `build/genealogy.sqlite` when up-to-date."""
    root_path = Path(root).resolve()
    db_path = root_path / "build" / "genealogy.sqlite"
    if db_path.is_file():
        try:
            if db_path.stat().st_mtime >= _latest_data_mtime(root_path):
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only = ON;")
                return conn
        except sqlite3.Error:
            pass
    return _open_in_memory_db(root_path)


def _open_in_memory_db(root: Path | str) -> sqlite3.Connection:
    ds = load_dataset(root)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _populate_connection(conn, ds)
    return conn


def search_fts(root: Path | str, query: str, limit: int = 25) -> list[dict[str, Any]]:
    """Run an FTS5 full-text search across individuals and source transcriptions."""
    conn = _open_query_db(root)
    try:
        rows = conn.execute(
            """
            SELECT
                entity_type,
                entity_id,
                title,
                snippet(fts_records, 3, '[', ']', '...', 18) AS snippet
            FROM fts_records
            WHERE fts_records MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (query, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def run_sql_query(root: Path | str, sql: str) -> list[dict[str, Any]]:
    """Execute a read-only SELECT query against the compiled dataset."""
    stripped = sql.strip().lstrip("(").upper()
    if not (stripped.startswith("SELECT") or stripped.startswith("WITH")):
        raise ValueError("Only read-only SELECT / WITH queries are permitted.")
    conn = _open_query_db(root)
    try:
        conn.execute("PRAGMA query_only = ON;")
        rows = conn.execute(sql).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _extract_year(date_str: str | None) -> int | None:
    if not date_str:
        return None
    for tok in date_str.replace("-", " ").split():
        if len(tok) == 4 and tok.isdigit():
            return int(tok)
    return None


def _fold(text: str | None) -> str:
    """Case- and diacritic-fold text so 'Juarez' matches 'Juárez' and 'Maria' matches 'María'."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()


def lookup_records(
    root: Path | str,
    terms: list[str] | None = None,
    *,
    surname: str | None = None,
    given: str | None = None,
    spouse: str | None = None,
    place: str | None = None,
    year: int | None = None,
    window: int = 10,
    status: str | None = None,
    with_family: bool = True,
    with_events: bool = False,
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Compact lookup of individuals (+ family edges, places & linked sources) without reading raw files.

    Matches exact Individual IDs (`I-...`), Source IDs (`S-...`, returning individuals cited by
    that source), or accent-/case-insensitive substrings against names, variants, spouses,
    places/localities, and era (including event/source dates when birth date is unknown).
    """
    ds = load_dataset(root)
    raw_terms = [t.strip() for t in (terms or []) if t.strip()]

    # Pre-index family relationships and relationship places/dates for O(1) lookup per individual
    parents_of: dict[str, list[dict[str, Any]]] = {}
    children_of: dict[str, list[dict[str, Any]]] = {}
    spouses_of: dict[str, list[dict[str, Any]]] = {}
    sources_via_rel: dict[str, set[str]] = {}
    rel_places_of: dict[str, list[str]] = {}
    rel_years_of: dict[str, list[int]] = {}

    def _name_for(iid: str) -> str:
        ind = ds.individuals.get(iid)
        return ind.data.primary_name if ind else iid

    for rel in ds.relationships:
        ry = _extract_year(rel.date)
        for pid in (rel.person_1, rel.person_2):
            sources_via_rel.setdefault(pid, set()).update(rel.sources)
            if rel.place:
                rel_places_of.setdefault(pid, []).append(rel.place)
            if rel.place_id:
                rel_places_of.setdefault(pid, []).append(rel.place_id)
            if ry is not None:
                rel_years_of.setdefault(pid, []).append(ry)
        if rel.type == "parent_child":
            parents_of.setdefault(rel.person_2, []).append(
                {
                    "id": rel.person_1,
                    "name": _name_for(rel.person_1),
                    "subtype": rel.subtype,
                    "confidence": rel.confidence,
                }
            )
            children_of.setdefault(rel.person_1, []).append(
                {
                    "id": rel.person_2,
                    "name": _name_for(rel.person_2),
                    "subtype": rel.subtype,
                    "confidence": rel.confidence,
                }
            )
        elif rel.type == "marriage":
            spouses_of.setdefault(rel.person_1, []).append(
                {
                    "id": rel.person_2,
                    "name": _name_for(rel.person_2),
                    "date": rel.date,
                    "confidence": rel.confidence,
                }
            )
            spouses_of.setdefault(rel.person_2, []).append(
                {
                    "id": rel.person_1,
                    "name": _name_for(rel.person_1),
                    "date": rel.date,
                    "confidence": rel.confidence,
                }
            )

    sources_by_ind: dict[str, set[str]] = {}
    for sid, src in ds.sources.items():
        for iid in src.data.individuals_cited:
            sources_by_ind.setdefault(iid, set()).add(sid)

    # Index place profile names/aliases by place_id and by individual_id listed on place profiles
    place_terms_by_id: dict[str, list[str]] = {}
    place_names_by_ind: dict[str, list[str]] = {}
    for pid, pl in ds.places.items():
        names = [pid, pl.data.name, *pl.data.aliases]
        place_terms_by_id[pid] = names
        for person in pl.data.people:
            if person.individual_id:
                place_names_by_ind.setdefault(person.individual_id, []).append(pl.data.name)

    # Expand any Source ID terms into their cited individual IDs
    exact_ids: set[str] = set()
    name_terms: list[str] = []
    for t in raw_terms:
        if t in ds.individuals:
            exact_ids.add(t)
        elif t in ds.sources:
            exact_ids.update(ds.sources[t].data.individuals_cited)
        else:
            name_terms.append(_fold(t))

    surname_q = _fold(surname.strip()) if surname else None
    given_q = _fold(given.strip()) if given else None
    spouse_q = _fold(spouse.strip()) if spouse else None
    place_q = _fold(place.strip()) if place else None
    status_q = status.strip().lower() if status else None

    def _collect_places(iid: str) -> tuple[list[str], str]:
        """Return (display_places, folded_search_pool) for an individual."""
        ind = ds.individuals[iid]
        d = ind.data
        display: list[str] = []
        pool_parts: list[str] = []

        def _add_place(val: str | None, *, show: bool = True) -> None:
            if not val:
                return
            if show and val not in display:
                display.append(val)
            pool_parts.append(val)
            if val in place_terms_by_id:
                pool_parts.extend(place_terms_by_id[val])

        if d.birth:
            _add_place(d.birth.place)
            _add_place(d.birth.place_id, show=False)
        if d.death:
            _add_place(d.death.place)
            _add_place(d.death.place_id, show=False)
        for ev in d.events:
            _add_place(ev.place)
            _add_place(ev.place_id, show=False)
        for rp in rel_places_of.get(iid, []):
            _add_place(rp, show=not rp.startswith("P-"))
        for pn in place_names_by_ind.get(iid, []):
            _add_place(pn)

        all_sids = d.all_source_ids() | sources_by_ind.get(iid, set()) | sources_via_rel.get(iid, set())
        for sid in all_sids:
            src = ds.sources.get(sid)
            if src:
                _add_place(src.data.jurisdiction, show=False)
                _add_place(src.data.place_id, show=False)

        return display, _fold(" ".join(pool_parts))

    matched_ids: list[str] = []
    cached_places: dict[str, list[str]] = {}
    for iid, ind in ds.individuals.items():
        d = ind.data
        if status_q and d.status.lower() != status_q:
            continue

        haystack_parts = [
            iid,
            d.primary_name,
            d.given_name or "",
            d.surname or "",
            d.maternal_surname or "",
            *d.name_variants,
        ]
        haystack = _fold(" ".join(p for p in haystack_parts if p))

        if raw_terms:
            if iid not in exact_ids and not any(nt in haystack for nt in name_terms):
                continue

        if surname_q:
            surname_pool = _fold(
                " ".join(
                    p
                    for p in [
                        d.surname or "",
                        d.maternal_surname or "",
                        d.primary_name,
                        *d.name_variants,
                    ]
                    if p
                )
            )
            if surname_q not in surname_pool:
                continue

        if given_q:
            given_pool = _fold(
                " ".join(
                    p
                    for p in [
                        d.given_name or "",
                        d.primary_name,
                        *d.name_variants,
                    ]
                    if p
                )
            )
            if given_q not in given_pool:
                continue

        if spouse_q:
            spouse_pool_parts: list[str] = []
            for sp in spouses_of.get(iid, []):
                spouse_pool_parts.append(sp["name"])
                sp_ind = ds.individuals.get(sp["id"])
                if sp_ind:
                    spouse_pool_parts.extend(sp_ind.data.name_variants)
                    if sp_ind.data.given_name:
                        spouse_pool_parts.append(sp_ind.data.given_name)
                    if sp_ind.data.surname:
                        spouse_pool_parts.append(sp_ind.data.surname)
            if spouse_q not in _fold(" ".join(spouse_pool_parts)):
                continue

        display_places, place_pool = _collect_places(iid)
        if place_q and place_q not in place_pool:
            continue

        if year is not None:
            by = _extract_year(d.birth.date if d.birth else None)
            dy = _extract_year(d.death.date if d.death else None)
            birth_match = by is not None and abs(by - year) <= window
            alive_match = (
                by is not None
                and by <= year + window
                and (dy is None or dy >= year - window)
            )
            activity_match = False
            if not (birth_match or alive_match):
                # Fallback for colonial/undated-birth profiles: check death, events, relationships, and linked source dates
                activity_years: list[int] = []
                if dy is not None:
                    activity_years.append(dy)
                for ev in d.events:
                    ey = _extract_year(ev.date)
                    if ey is not None:
                        activity_years.append(ey)
                activity_years.extend(rel_years_of.get(iid, []))
                all_sids = (
                    d.all_source_ids()
                    | sources_by_ind.get(iid, set())
                    | sources_via_rel.get(iid, set())
                )
                for sid in all_sids:
                    src = ds.sources.get(sid)
                    if src:
                        sy = _extract_year(src.data.date)
                        if sy is not None:
                            activity_years.append(sy)
                activity_match = any(abs(ay - year) <= window for ay in activity_years)
            if not (birth_match or alive_match or activity_match):
                continue

        cached_places[iid] = display_places
        matched_ids.append(iid)

    results: list[dict[str, Any]] = []
    for iid in matched_ids[:limit]:
        ind = ds.individuals[iid]
        d = ind.data
        all_sources = sorted(
            d.all_source_ids() | sources_by_ind.get(iid, set()) | sources_via_rel.get(iid, set())
        )
        rec: dict[str, Any] = {
            "id": iid,
            "primary_name": d.primary_name,
            "name_variants": list(d.name_variants),
            "sex": d.sex,
            "living": d.living,
            "status": d.status,
            "birth": (
                {"date": d.birth.date, "place": d.birth.place}
                if d.birth and (d.birth.date or d.birth.place)
                else None
            ),
            "death": (
                {"date": d.death.date, "place": d.death.place}
                if d.death and (d.death.date or d.death.place)
                else None
            ),
            "places": cached_places.get(iid, []),
            "sources": all_sources,
        }
        if with_family:
            rec["parents"] = parents_of.get(iid, [])
            rec["spouses"] = spouses_of.get(iid, [])
            rec["children"] = children_of.get(iid, [])
        if with_events:
            rec["events"] = [
                {
                    "type": ev.type,
                    "date": ev.date,
                    "place": ev.place,
                    "description": ev.description,
                    "sources": list(ev.sources),
                }
                for ev in d.events
            ]
        results.append(rec)

    return results
