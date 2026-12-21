"""GPS-safe, non-destructive batch upsert (`genealogy apply`) and relationship mutations."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from genealogy.intake import compute_sha256
from genealogy.loader import Dataset, load_dataset
from genealogy.schema import (
    _YAML_SAFE_LOADER,
    IndividualFrontmatter,
    LifeEvent,
    Relationship,
    RelationshipsFile,
    SourceFrontmatter,
    SourceLink,
    VitalEvent,
    render_frontmatter,
)
from genealogy.validator import ValidationReport, validate_dataset

_CONFIDENCE_RANK = {"speculative": 0, "probable": 1, "proven": 2}
_STATUS_RANK = {"hypothetical": 0, "tentative": 1, "confirmed": 2}
_SYMMETRIC_REL_TYPES = {"marriage", "sibling", "fan_associate"}


@dataclass
class ApplyResult:
    """Summary of a `genealogy apply` or `add-relationship` operation."""

    root: Path
    dry_run: bool = False
    sources_created: list[str] = field(default_factory=list)
    sources_updated: list[str] = field(default_factory=list)
    individuals_created: list[str] = field(default_factory=list)
    individuals_updated: list[str] = field(default_factory=list)
    relationships_added: int = 0
    relationships_updated: int = 0
    conflicts: list[str] = field(default_factory=list)
    validation: ValidationReport | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "root": str(self.root),
            "dry_run": self.dry_run,
            "sources_created": self.sources_created,
            "sources_updated": self.sources_updated,
            "individuals_created": self.individuals_created,
            "individuals_updated": self.individuals_updated,
            "relationships_added": self.relationships_added,
            "relationships_updated": self.relationships_updated,
            "conflicts": self.conflicts,
        }
        if self.validation is not None:
            out["validation"] = {
                "valid": self.validation.is_valid(strict=False),
                "errors": len(self.validation.errors),
                "warnings": len(self.validation.warnings),
                "issues": [
                    {
                        "severity": i.severity,
                        "code": i.code,
                        "path": i.path,
                        "message": i.message,
                    }
                    for i in self.validation.issues
                ],
            }
        return out


def _dedupe_extend(existing: list[str], additions: list[str]) -> list[str]:
    out = list(existing)
    seen = set(out)
    for item in additions:
        if item and item not in seen:
            out.append(item)
            seen.add(item)
    return out


def _clean_model_dict(data: dict[str, Any], *, keep_keys: set[str] | None = None) -> dict[str, Any]:
    """Strip None / empty optional containers so serialized YAML stays concise and git-diffable."""
    keep = keep_keys or set()
    cleaned: dict[str, Any] = {}
    for k, v in data.items():
        if k in keep:
            cleaned[k] = v
            continue
        if v is None:
            continue
        if isinstance(v, str) and v == "":
            continue
        if isinstance(v, (list, dict)) and len(v) == 0:
            continue
        if isinstance(v, dict):
            sub = _clean_model_dict(v)
            if sub:
                cleaned[k] = sub
        elif isinstance(v, list):
            new_list = [
                _clean_model_dict(item) if isinstance(item, dict) else item for item in v
            ]
            if new_list:
                cleaned[k] = new_list
        else:
            cleaned[k] = v
    return cleaned


def _append_section_bullet(body: str, heading: str, bullet: str) -> str:
    """Append a Markdown bullet under `heading` (creating the section if absent), deduplicated."""
    bullet_clean = bullet.strip()
    if not bullet_clean:
        return body
    if not bullet_clean.startswith("- "):
        bullet_clean = f"- {bullet_clean}"
    if bullet_clean in body:
        return body

    pattern = re.compile(rf"(^##\s+{re.escape(heading)}\s*$)", re.MULTILINE)
    match = pattern.search(body)
    if not match:
        sep = "\n\n" if body.strip() else ""
        return f"{body.rstrip()}{sep}## {heading}\n{bullet_clean}\n"

    # Find the next ## heading after this section, or end of document
    next_heading = re.search(r"^##\s+", body[match.end() :], re.MULTILINE)
    if next_heading:
        insert_pos = match.end() + next_heading.start()
        before = body[:insert_pos].rstrip()
        after = body[insert_pos:].lstrip("\n")
        return f"{before}\n{bullet_clean}\n\n{after}"
    return f"{body.rstrip()}\n{bullet_clean}\n"


def _append_section_text(body: str, heading: str, text: str) -> str:
    """Append prose text under `heading` (creating the section if absent), deduplicated."""
    text_clean = text.strip()
    if not text_clean or text_clean in body:
        return body

    pattern = re.compile(rf"(^##\s+{re.escape(heading)}\s*$)", re.MULTILINE)
    match = pattern.search(body)
    if not match:
        sep = "\n\n" if body.strip() else ""
        return f"{body.rstrip()}{sep}## {heading}\n{text_clean}\n"

    next_heading = re.search(r"^##\s+", body[match.end() :], re.MULTILINE)
    if next_heading:
        insert_pos = match.end() + next_heading.start()
        before = body[:insert_pos].rstrip()
        after = body[insert_pos:].lstrip("\n")
        return f"{before}\n\n{text_clean}\n\n{after}"
    return f"{body.rstrip()}\n\n{text_clean}\n"


def _merge_vital(
    existing: VitalEvent | None,
    incoming_raw: dict[str, Any] | None,
    *,
    field_label: str,
    person_id: str,
    default_source_id: str | None,
    conflicts: list[str],
    discrepancy_notes: list[str],
) -> VitalEvent | None:
    if not incoming_raw:
        return existing

    inc = dict(incoming_raw)
    inc_sources = list(inc.get("sources") or [])
    if not inc_sources and default_source_id:
        inc_sources = [default_source_id]
    inc["sources"] = inc_sources
    inc_model = VitalEvent.model_validate(inc)

    if existing is None:
        return inc_model

    merged_sources = _dedupe_extend(existing.sources, inc_model.sources)
    src_tag = f" ({', '.join(inc_model.sources)})" if inc_model.sources else ""

    date_val = existing.date
    if inc_model.date:
        if not existing.date:
            date_val = inc_model.date
        elif inc_model.date.strip().lower() != existing.date.strip().lower():
            note = (
                f"**{field_label} Date{src_tag}:** Record gives `{inc_model.date}` "
                f"(existing: `{existing.date}`)."
            )
            discrepancy_notes.append(note)
            conflicts.append(f"{person_id}: {field_label.lower()} date conflict ({existing.date} vs {inc_model.date})")

    place_val = existing.place
    if inc_model.place:
        if not existing.place:
            place_val = inc_model.place
        elif inc_model.place.strip().lower() != existing.place.strip().lower():
            note = (
                f"**{field_label} Place{src_tag}:** Record gives `{inc_model.place}` "
                f"(existing: `{existing.place}`)."
            )
            discrepancy_notes.append(note)
            conflicts.append(f"{person_id}: {field_label.lower()} place conflict ({existing.place} vs {inc_model.place})")

    place_id_val = existing.place_id or inc_model.place_id
    return VitalEvent(
        date=date_val,
        place=place_val,
        place_id=place_id_val,
        sources=merged_sources,
    )


def _merge_events(
    existing: list[LifeEvent],
    incoming_raw: list[dict[str, Any]],
    *,
    default_source_id: str | None,
) -> list[LifeEvent]:
    out = [ev.model_copy(deep=True) for ev in existing]
    for raw in incoming_raw:
        ev_dict = dict(raw)
        if not ev_dict.get("sources") and default_source_id:
            ev_dict["sources"] = [default_source_id]
        ev = LifeEvent.model_validate(ev_dict)
        matched = False
        for cur in out:
            if (
                cur.type == ev.type
                and (cur.date or "") == (ev.date or "")
                and (cur.place or "").strip().lower() == (ev.place or "").strip().lower()
                and (cur.description or "").strip().lower() == (ev.description or "").strip().lower()
            ):
                cur.sources = _dedupe_extend(cur.sources, ev.sources)
                if not cur.place_id and ev.place_id:
                    cur.place_id = ev.place_id
                if not cur.tract and ev.tract:
                    cur.tract = ev.tract
                matched = True
                break
        if not matched:
            out.append(ev)
    return out


def _rel_match_key(rel: Relationship) -> tuple[str, str, str]:
    if rel.type in _SYMMETRIC_REL_TYPES:
        a, b = sorted((rel.person_1, rel.person_2))
        return (rel.type, a, b)
    return (rel.type, rel.person_1, rel.person_2)


def _merge_relationship(existing: Relationship, incoming: Relationship) -> Relationship:
    merged_sources = _dedupe_extend(existing.sources, incoming.sources)
    cur_rank = _CONFIDENCE_RANK.get(existing.confidence, 0)
    inc_rank = _CONFIDENCE_RANK.get(incoming.confidence, 0)
    confidence = incoming.confidence if inc_rank > cur_rank else existing.confidence

    notes = existing.notes
    if incoming.notes and incoming.notes.strip() and incoming.notes.strip() not in notes:
        notes = f"{notes}; {incoming.notes.strip()}" if notes.strip() else incoming.notes.strip()

    custom = dict(existing.custom)
    for k, v in incoming.custom.items():
        if k not in custom:
            custom[k] = v

    return Relationship(
        type=existing.type,
        person_1=existing.person_1,
        person_2=existing.person_2,
        subtype=existing.subtype or incoming.subtype,
        date=existing.date or incoming.date,
        end_date=existing.end_date or incoming.end_date,
        place=existing.place or incoming.place,
        place_id=existing.place_id or incoming.place_id,
        confidence=confidence,
        sources=merged_sources,
        notes=notes,
        custom=custom,
    )


def _serialize_individual(model: IndividualFrontmatter, body: str) -> str:
    raw = model.model_dump()
    cleaned = _clean_model_dict(raw, keep_keys={"id", "primary_name", "sex", "living", "status"})
    return render_frontmatter(cleaned, body)


def _serialize_source(model: SourceFrontmatter, body: str) -> str:
    raw = model.model_dump()
    cleaned = _clean_model_dict(raw, keep_keys={"id", "title", "record_type", "relevance"})
    return render_frontmatter(cleaned, body)


def _serialize_relationships_file(
    relationships: list[Relationship],
    constraints: list[Any],
) -> str:
    header = (
        "# Canonical relationship graph edges.\n"
        "# For parent_child: person_1 MUST be the parent, person_2 MUST be the child.\n"
    )
    payload: dict[str, Any] = {
        "relationships": [
            _clean_model_dict(
                r.model_dump(),
                keep_keys={"type", "person_1", "person_2", "confidence", "sources"},
            )
            for r in relationships
        ]
    }
    if constraints:
        payload["constraints"] = [
            _clean_model_dict(
                c.model_dump(),
                keep_keys={"type", "person_1", "person_2", "steps_1", "steps_2", "confidence"},
            )
            for c in constraints
        ]
    body = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True, default_flow_style=False)
    return header + body


def _prepare_source_upsert(
    ds: Dataset,
    raw: dict[str, Any],
    auto_cited: list[str],
) -> tuple[SourceFrontmatter, str, bool]:
    """Validate and merge a single source payload. Returns (model, body, is_new)."""
    data = dict(raw)
    sid = data.get("id")
    if not sid or not isinstance(sid, str):
        raise ValueError("Source entry must include a valid string 'id'.")
    body_in = data.pop("body", None)

    # Auto-compute artifact_sha256 if artifact_path is set and exists on disk
    art_path = data.get("artifact_path")
    if art_path and not data.get("artifact_sha256"):
        resolved = ds.resolve_artifact_path(str(art_path))
        if resolved.is_file():
            data["artifact_sha256"] = compute_sha256(resolved)

    existing = ds.sources.get(sid)
    if existing is None:
        cited = _dedupe_extend(list(data.get("individuals_cited") or []), auto_cited)
        data["individuals_cited"] = cited
        model = SourceFrontmatter.model_validate(data)
        body = str(body_in) if body_in is not None else "## Formal Citation\n\n## Verbatim Transcription & Extracted Data\n"
        return model, body, True

    cur = existing.data.model_dump()
    for k, v in data.items():
        if k == "id":
            continue
        if k == "individuals_cited":
            cur["individuals_cited"] = _dedupe_extend(cur.get("individuals_cited") or [], list(v or []))
        elif k == "excluded_for":
            cur["excluded_for"] = _dedupe_extend(cur.get("excluded_for") or [], list(v or []))
        elif k == "links":
            existing_links = [SourceLink.model_validate(x) for x in (cur.get("links") or [])]
            seen_urls = {lnk.url for lnk in existing_links}
            for raw_lnk in v or []:
                lnk = SourceLink.model_validate(raw_lnk)
                if lnk.url not in seen_urls:
                    existing_links.append(lnk)
                    seen_urls.add(lnk.url)
            cur["links"] = [lnk.model_dump() for lnk in existing_links]
        elif k == "custom":
            merged_custom = dict(cur.get("custom") or {})
            merged_custom.update(v or {})
            cur["custom"] = merged_custom
        elif v is not None and v != "":
            cur[k] = v

    cur["individuals_cited"] = _dedupe_extend(cur.get("individuals_cited") or [], auto_cited)
    model = SourceFrontmatter.model_validate(cur)
    body = str(body_in) if (body_in is not None and str(body_in).strip()) else existing.body
    return model, body, False


def _prepare_individual_upsert(
    ds: Dataset,
    raw: dict[str, Any],
    *,
    default_source_id: str | None,
    conflicts: list[str],
) -> tuple[IndividualFrontmatter, str, bool]:
    """Validate and merge a single individual payload. Returns (model, body, is_new)."""
    data = dict(raw)
    iid = data.get("id")
    if not iid or not isinstance(iid, str):
        raise ValueError("Individual entry must include a valid string 'id'.")

    bio_note = data.pop("bio_note", None)
    discrepancies = list(data.pop("discrepancies", None) or [])
    body_in = data.pop("body", None)
    birth_raw = data.pop("birth", None)
    death_raw = data.pop("death", None)
    events_raw = list(data.pop("events", None) or [])

    existing = ds.individuals.get(iid)
    auto_discrepancies: list[str] = []

    if existing is None:
        if not data.get("primary_name"):
            raise ValueError(f"New individual '{iid}' must specify 'primary_name'.")
        birth_m = _merge_vital(
            None,
            birth_raw,
            field_label="Birth",
            person_id=iid,
            default_source_id=default_source_id,
            conflicts=conflicts,
            discrepancy_notes=auto_discrepancies,
        )
        death_m = _merge_vital(
            None,
            death_raw,
            field_label="Death",
            person_id=iid,
            default_source_id=default_source_id,
            conflicts=conflicts,
            discrepancy_notes=auto_discrepancies,
        )
        events_m = _merge_events([], events_raw, default_source_id=default_source_id)
        if birth_m is not None:
            data["birth"] = birth_m.model_dump()
        if death_m is not None:
            data["death"] = death_m.model_dump()
        if events_m:
            data["events"] = [e.model_dump() for e in events_m]
        model = IndividualFrontmatter.model_validate(data)
        if body_in is not None and str(body_in).strip():
            body = str(body_in)
        else:
            summary = str(bio_note).strip() if bio_note else f"Profile created from `{default_source_id}`." if default_source_id else ""
            body = f"## Biographical Summary\n{summary}\n" if summary else "## Biographical Summary\n"
        for note in [*discrepancies, *auto_discrepancies]:
            body = _append_section_bullet(body, "Recorded Discrepancies", str(note))
        return model, body, True

    # Non-destructive merge into existing profile
    cur = existing.data
    birth_m = _merge_vital(
        cur.birth,
        birth_raw,
        field_label="Birth",
        person_id=iid,
        default_source_id=default_source_id,
        conflicts=conflicts,
        discrepancy_notes=auto_discrepancies,
    )
    death_m = _merge_vital(
        cur.death,
        death_raw,
        field_label="Death",
        person_id=iid,
        default_source_id=default_source_id,
        conflicts=conflicts,
        discrepancy_notes=auto_discrepancies,
    )
    events_m = _merge_events(cur.events, events_raw, default_source_id=default_source_id)

    merged_variants = _dedupe_extend(cur.name_variants, list(data.get("name_variants") or []))
    # If incoming primary_name differs from existing primary_name, preserve as a variant
    inc_pname = data.get("primary_name")
    if inc_pname and inc_pname.strip().lower() != cur.primary_name.strip().lower():
        merged_variants = _dedupe_extend(merged_variants, [inc_pname.strip()])

    sex = cur.sex
    if cur.sex == "U" and data.get("sex") in {"M", "F", "X"}:
        sex = data["sex"]

    living = data["living"] if "living" in data and data["living"] is not None else cur.living

    inc_status = data.get("status")
    status = cur.status
    if inc_status == "excluded":
        status = "excluded"
    elif inc_status in _STATUS_RANK and cur.status in _STATUS_RANK:
        if _STATUS_RANK[inc_status] > _STATUS_RANK[cur.status]:
            status = inc_status

    ext_ids = dict(cur.external_ids)
    for k, v in (data.get("external_ids") or {}).items():
        if k not in ext_ids or not ext_ids[k]:
            ext_ids[k] = v

    custom = dict(cur.custom)
    for k, v in (data.get("custom") or {}).items():
        if k not in custom:
            custom[k] = v

    model = IndividualFrontmatter(
        id=cur.id,
        primary_name=cur.primary_name,
        given_name=cur.given_name or data.get("given_name"),
        surname=cur.surname or data.get("surname"),
        maternal_surname=cur.maternal_surname or data.get("maternal_surname"),
        name_variants=merged_variants,
        sex=sex,
        living=living,
        birth=birth_m,
        death=death_m,
        events=events_m,
        external_ids=ext_ids,
        custom=custom,
        status=status,
    )

    body = existing.body
    if not body.strip() and body_in is not None and str(body_in).strip():
        body = str(body_in)
    if bio_note:
        body = _append_section_text(body, "Biographical Summary", str(bio_note))
    for note in [*discrepancies, *auto_discrepancies]:
        body = _append_section_bullet(body, "Recorded Discrepancies", str(note))
    return model, body, False


def parse_payload_text(raw_text: str) -> dict[str, Any]:
    """Parse a JSON or YAML `genealogy apply` payload string into a dict."""
    data = yaml.load(raw_text, Loader=_YAML_SAFE_LOADER)
    if not isinstance(data, dict):
        raise ValueError("Apply payload must be a YAML/JSON mapping with 'source'/'sources', 'individuals', and/or 'relationships'.")
    allowed = {"source", "sources", "individuals", "relationships"}
    unknown = set(data.keys()) - allowed
    if unknown:
        raise ValueError(f"Unknown top-level key(s) in apply payload: {', '.join(sorted(unknown))}")
    return data


def apply_batch(
    root: Path | str,
    payload: dict[str, Any],
    *,
    dry_run: bool = False,
    validate: bool = True,
    skip_artifacts: bool = False,
) -> ApplyResult:
    """Atomically validate and apply a declarative batch of sources, individuals, and relationships."""
    ds = load_dataset(root)
    result = ApplyResult(root=ds.root, dry_run=dry_run)

    raw_sources: list[dict[str, Any]] = []
    if payload.get("source"):
        raw_sources.append(dict(payload["source"]))
    if payload.get("sources"):
        raw_sources.extend(dict(s) for s in payload["sources"])

    raw_individuals: list[dict[str, Any]] = [dict(i) for i in (payload.get("individuals") or [])]
    raw_rels: list[dict[str, Any]] = [dict(r) for r in (payload.get("relationships") or [])]

    default_source_id: str | None = raw_sources[0].get("id") if len(raw_sources) == 1 else None

    # Track which individual IDs should be auto-added to each source's individuals_cited
    auto_cited_by_source: dict[str, list[str]] = {}
    if default_source_id:
        cited_ids: list[str] = []
        for ind in raw_individuals:
            if ind.get("id"):
                cited_ids.append(str(ind["id"]))
        for rel in raw_rels:
            rel_srcs = rel.get("sources") or [default_source_id]
            if default_source_id in rel_srcs:
                if rel.get("person_1"):
                    cited_ids.append(str(rel["person_1"]))
                if rel.get("person_2"):
                    cited_ids.append(str(rel["person_2"]))
        auto_cited_by_source[default_source_id] = cited_ids

    # 1. Validate & stage all sources in memory
    staged_sources: list[tuple[Path, str, str, bool]] = []
    for raw_src in raw_sources:
        sid = str(raw_src.get("id") or "")
        model, body, is_new = _prepare_source_upsert(
            ds,
            raw_src,
            auto_cited=auto_cited_by_source.get(sid, []),
        )
        dest = ds.data_dir / "sources" / f"{model.id}.md"
        staged_sources.append((dest, _serialize_source(model, body), model.id, is_new))

    # 2. Validate & stage all individuals in memory
    staged_individuals: list[tuple[Path, str, str, bool]] = []
    for raw_ind in raw_individuals:
        model, body, is_new = _prepare_individual_upsert(
            ds,
            raw_ind,
            default_source_id=default_source_id,
            conflicts=result.conflicts,
        )
        dest = ds.data_dir / "individuals" / f"{model.id}.md"
        staged_individuals.append((dest, _serialize_individual(model, body), model.id, is_new))

    # 3. Validate & stage relationships in memory
    merged_rels = [r.model_copy(deep=True) for r in ds.relationships]
    rel_index: dict[tuple[str, str, str], int] = {
        _rel_match_key(r): idx for idx, r in enumerate(merged_rels)
    }
    rels_changed = False
    for raw_rel in raw_rels:
        rel_dict = dict(raw_rel)
        if not rel_dict.get("sources") and default_source_id:
            rel_dict["sources"] = [default_source_id]
        inc_rel = Relationship.model_validate(rel_dict)
        key = _rel_match_key(inc_rel)
        if key in rel_index:
            idx = rel_index[key]
            updated = _merge_relationship(merged_rels[idx], inc_rel)
            if updated != merged_rels[idx]:
                merged_rels[idx] = updated
                result.relationships_updated += 1
                rels_changed = True
        else:
            rel_index[key] = len(merged_rels)
            merged_rels.append(inc_rel)
            result.relationships_added += 1
            rels_changed = True

    if rels_changed:
        # Validate entire RelationshipsFile model before writing
        RelationshipsFile(relationships=merged_rels, constraints=ds.constraints)
        rel_yaml_text = _serialize_relationships_file(merged_rels, ds.constraints)
    else:
        rel_yaml_text = None

    # 4. Record summary counts
    for _, _, sid, is_new in staged_sources:
        (result.sources_created if is_new else result.sources_updated).append(sid)
    for _, _, iid, is_new in staged_individuals:
        (result.individuals_created if is_new else result.individuals_updated).append(iid)

    # 5. Commit to disk (only after all models validated cleanly!)
    if not dry_run:
        if staged_sources:
            (ds.data_dir / "sources").mkdir(parents=True, exist_ok=True)
            for dest, content, _, _ in staged_sources:
                dest.write_text(content, encoding="utf-8")
        if staged_individuals:
            (ds.data_dir / "individuals").mkdir(parents=True, exist_ok=True)
            for dest, content, _, _ in staged_individuals:
                dest.write_text(content, encoding="utf-8")
        if rel_yaml_text is not None:
            ds.data_dir.mkdir(parents=True, exist_ok=True)
            (ds.data_dir / "relationships.yaml").write_text(rel_yaml_text, encoding="utf-8")

        if validate:
            result.validation = validate_dataset(ds.root, skip_artifacts=skip_artifacts)

    return result


def add_relationship_edge(
    root: Path | str,
    *,
    rel_type: str,
    person_1: str,
    person_2: str,
    sources: list[str],
    confidence: str = "probable",
    subtype: str | None = None,
    date: str | None = None,
    end_date: str | None = None,
    place: str | None = None,
    place_id: str | None = None,
    notes: str = "",
    dry_run: bool = False,
    validate: bool = True,
    skip_artifacts: bool = False,
) -> ApplyResult:
    """Deduplicated upsert of a single relationship edge (and bidirectional source citation)."""
    ds = load_dataset(root)
    rel_entry: dict[str, Any] = {
        "type": rel_type,
        "person_1": person_1,
        "person_2": person_2,
        "confidence": confidence,
        "sources": sources,
    }
    if subtype:
        rel_entry["subtype"] = subtype
    if date:
        rel_entry["date"] = date
    if end_date:
        rel_entry["end_date"] = end_date
    if place:
        rel_entry["place"] = place
    if place_id:
        rel_entry["place_id"] = place_id
    if notes:
        rel_entry["notes"] = notes

    # Keep existing cited sources bidirectional without rewriting unrelated fields
    source_updates: list[dict[str, Any]] = []
    for sid in sources:
        if sid in ds.sources:
            existing_cited = set(ds.sources[sid].data.individuals_cited)
            missing = [p for p in (person_1, person_2) if p not in existing_cited]
            if missing:
                source_updates.append({"id": sid, "individuals_cited": missing})

    payload: dict[str, Any] = {"relationships": [rel_entry]}
    if source_updates:
        payload["sources"] = source_updates

    return apply_batch(
        root,
        payload,
        dry_run=dry_run,
        validate=validate,
        skip_artifacts=skip_artifacts,
    )
