"""Artifact intake scanner, SHA-256 manifest, duplicate detector, and source stub scaffolder."""

from __future__ import annotations

import os
import re
import shutil
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from genealogy.loader import Dataset, load_dataset
from genealogy.schema import read_markdown_frontmatter, render_frontmatter
from genealogy.urls import parse_provenance_url
from genealogy.validator import compute_sha256


@dataclass
class ArtifactRecord:
    rel_path: str
    size_bytes: int
    sha256: str
    linked_sources: list[str] = field(default_factory=list)
    hash_mismatches: list[str] = field(default_factory=list)
    excluded_matches: list[dict[str, str]] = field(default_factory=list)


@dataclass
class IntakeReport:
    root: Path
    artifacts: list[ArtifactRecord] = field(default_factory=list)
    duplicates: dict[str, list[str]] = field(default_factory=dict)
    excluded_duplicates: list[dict[str, str]] = field(default_factory=list)

    @property
    def unlinked(self) -> list[ArtifactRecord]:
        return [a for a in self.artifacts if not a.linked_sources]

    @property
    def linked(self) -> list[ArtifactRecord]:
        return [a for a in self.artifacts if a.linked_sources]


def _slugify_artifact_to_source_id(rel_path: str) -> str:
    """Propose a deterministic S-<YEAR|UNDATED>-<TYPE>-<SLUG> ID from an artifact filename."""
    stem = Path(rel_path).stem
    year_match = re.search(r"(1[6-9]\d{2}|20\d{2})", stem)
    year = year_match.group(1) if year_match else "UNDATED"

    lower = stem.lower()
    type_keywords = [
        ("census", "CENSUS"),
        ("draft", "MILITARY"),
        ("wwi", "MILITARY"),
        ("wwii", "MILITARY"),
        ("military", "MILITARY"),
        ("marriage", "MARRIAGE"),
        ("birth", "BIRTH"),
        ("death", "DEATH"),
        ("obit", "NEWSPAPER"),
        ("news", "NEWSPAPER"),
        ("cemetery", "CEMETERY"),
        ("grave", "CEMETERY"),
        ("will", "PROBATE"),
        ("probate", "PROBATE"),
        ("deed", "LAND"),
        ("land", "LAND"),
        ("baptism", "CHURCH"),
        ("church", "CHURCH"),
    ]
    rec_type = "RECORD"
    for kw, label in type_keywords:
        if kw in lower:
            rec_type = label
            break

    # Clean slug tokens
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", stem).strip("-").upper()
    tokens = [t for t in cleaned.split("-") if t and t != year and t != rec_type]
    slug = "-".join(tokens[:4]) if tokens else "UNTITLED"
    return f"S-{year}-{rec_type}-{slug}"


def _guess_record_type(source_id: str) -> str:
    parts = source_id.split("-")
    tag = parts[2] if len(parts) > 2 else ""
    mapping = {
        "CENSUS": "census",
        "MILITARY": "military",
        "MARRIAGE": "vital",
        "BIRTH": "vital",
        "DEATH": "vital",
        "NEWSPAPER": "newspaper",
        "CEMETERY": "cemetery",
        "PROBATE": "probate",
        "LAND": "land",
        "CHURCH": "church",
    }
    return mapping.get(tag, "other")


def scan_artifacts(root: Path | str) -> IntakeReport:
    """Scan `<root>/artifacts/`, compute SHA-256 digests, and cross-reference `data/sources/`."""
    ds = load_dataset(root)
    report = IntakeReport(root=ds.root)

    # Index sources by normalized artifact path and excluded sources by SHA-256
    sources_by_artifact: dict[Path, list[tuple[str, str | None]]] = defaultdict(list)
    excluded_by_sha: dict[str, list[dict[str, str]]] = defaultdict(list)
    for sid, src in ds.sources.items():
        if src.data.artifact_path:
            art_p = ds.resolve_artifact_path(src.data.artifact_path)
            sources_by_artifact[art_p].append((sid, src.data.artifact_sha256))
        if src.data.relevance == "excluded" and src.data.artifact_sha256:
            excluded_by_sha[src.data.artifact_sha256].append(
                {
                    "source_id": sid,
                    "excluded_for": ", ".join(src.data.excluded_for),
                    "reason": src.data.exclusion_reason or "",
                }
            )

    by_hash: dict[str, list[str]] = defaultdict(list)

    if ds.artifacts_dir.exists():
        for file_path in sorted(ds.artifacts_dir.rglob("*")):
            if not file_path.is_file() or file_path.name.startswith("."):
                continue
            rel = ds.logical_artifact_path(file_path)
            sha = compute_sha256(file_path)
            by_hash[sha].append(rel)

            linked: list[str] = []
            mismatches: list[str] = []
            for sid, expected_sha in sources_by_artifact.get(file_path.resolve(), []):
                linked.append(sid)
                if expected_sha and expected_sha != sha:
                    mismatches.append(sid)

            ex_matches = [
                m for m in excluded_by_sha.get(sha, []) if m["source_id"] not in linked
            ]
            for m in ex_matches:
                report.excluded_duplicates.append(
                    {
                        "artifact": rel,
                        "source_id": m["source_id"],
                        "excluded_for": m["excluded_for"],
                        "reason": m["reason"],
                    }
                )

            report.artifacts.append(
                ArtifactRecord(
                    rel_path=rel,
                    size_bytes=file_path.stat().st_size,
                    sha256=sha,
                    linked_sources=linked,
                    hash_mismatches=mismatches,
                    excluded_matches=ex_matches,
                )
            )

    report.duplicates = {h: paths for h, paths in by_hash.items() if len(paths) > 1}
    return report


def scaffold_unlinked_sources(
    root: Path | str,
    *,
    dry_run: bool = False,
    url: str | None = None,
    link_note: str | None = None,
) -> list[tuple[str, Path]]:
    """Create stub `data/sources/<ID>.md` files for all unlinked artifacts.

    Never modifies `artifacts/`. Returns list of (source_id, path) created (or planned).
    If `url` is supplied, attaches the parsed provenance link to each newly scaffolded stub.
    """
    report = scan_artifacts(root)
    src_dir = report.root / "data" / "sources"
    if not dry_run:
        src_dir.mkdir(parents=True, exist_ok=True)

    parsed_links: list[dict[str, object]] = []
    if url:
        lnk = parse_provenance_url(url, note=link_note)
        entry: dict[str, object] = {
            "provider": lnk.provider,
            "url": lnk.url,
            "accessed": lnk.accessed,
            "requires_auth": lnk.requires_auth,
        }
        if lnk.note:
            entry["note"] = lnk.note
        parsed_links.append(entry)

    created: list[tuple[str, Path]] = []
    existing_ids = {p.stem for p in src_dir.glob("*.md")} if src_dir.exists() else set()

    for art in report.unlinked:
        base_id = _slugify_artifact_to_source_id(art.rel_path)
        sid = base_id
        counter = 1
        while sid in existing_ids:
            counter += 1
            sid = f"{base_id}-{counter:02d}"
        existing_ids.add(sid)

        dest = src_dir / f"{sid}.md"
        year_part = sid.split("-")[1]
        meta = {
            "id": sid,
            "title": f"TODO: Title for {Path(art.rel_path).name}",
            "record_type": _guess_record_type(sid),
            "date": year_part if year_part.isdigit() else "undated",
            "jurisdiction": "TODO: County, State, Country",
            "repository": "",
            "links": list(parsed_links),
            "artifact_path": art.rel_path,
            "artifact_sha256": art.sha256,
            "source_type": "original",
            "information_type": "undetermined",
            "relevance": "pending",
            "individuals_cited": [],
        }
        body = (
            "## Formal Citation\n"
            "TODO: Add Evidence Explained citation.\n\n"
            "## Verbatim Transcription & Extracted Data\n"
            "TODO: Transcribe verbatim using the `artifact-transcription` skill.\n"
        )
        if not dry_run:
            dest.write_text(render_frontmatter(meta, body), encoding="utf-8")
        created.append((sid, dest))

    return created


_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
_DOWNLOAD_EXTENSIONS = _IMAGE_EXTENSIONS | {".pdf", ".txt", ".csv", ".rtf", ".heic", ".avif"}
_SCREENSHOT_NAME_RE = re.compile(
    r"(?:screenshot|screen[\s_-]?shot|snip|capture|captura|bildschirmfoto|spectacle|flameshot)",
    re.IGNORECASE,
)
_GENEALOGY_HINT_RE = re.compile(
    r"(?:census|draft|wwi|wwii|military|marriage|birth|death|obit|news|"
    r"cemetery|grave|will|probate|deed|land|baptism|church|ancestry|"
    r"familysearch|findagrave|certificate|manifest|passenger|record)",
    re.IGNORECASE,
)


@dataclass
class GrabScreenshotResult:
    source_path: Path
    dest_path: Path
    rel_path: str
    sha256: str
    already_exists: bool = False
    existing_rel_path: str | None = None
    excluded_matches: list[dict[str, str]] = field(default_factory=list)


@dataclass
class RecentArtifactCandidate:
    kind: str  # "screenshot" or "download"
    path: Path
    mtime: float
    size_bytes: int
    already_in_artifacts: bool = False
    existing_rel_path: str | None = None
    genealogy_hint: bool = False
    newer_than_latest_artifact: bool = False
    suggested_command: str = ""


@dataclass
class AddArtifactResult:
    source_path: Path
    dest_path: Path
    rel_path: str
    sha256: str
    already_exists: bool = False
    existing_rel_path: str | None = None
    excluded_matches: list[dict[str, str]] = field(default_factory=list)
    linked_source_id: str | None = None
    source_updated: bool = False


@dataclass
class RenameArtifactResult:
    old_rel_path: str
    new_rel_path: str
    old_abs_path: Path
    new_abs_path: Path
    sha256: str
    updated_sources: list[str] = field(default_factory=list)


def _resolve_configured_dir(root: Path, raw: str) -> Path:
    p = Path(raw).expanduser()
    return p.resolve() if p.is_absolute() else (root / p).resolve()


def _screenshot_search_dirs(
    root: Path,
    config: dict[str, Any],
    explicit_from: Path | str | None = None,
) -> list[tuple[Path, bool]]:
    """Return `(directory, require_screenshot_name)` pairs to search for screenshots."""
    if explicit_from is not None:
        return [(_resolve_configured_dir(root, str(explicit_from)), False)]

    env_dir = os.environ.get("GENEALOGY_SCREENSHOTS_DIR")
    if env_dir:
        return [(_resolve_configured_dir(root, env_dir), False)]

    cfg_dir = config.get("screenshots_dir")
    if isinstance(cfg_dir, str) and cfg_dir.strip():
        return [(_resolve_configured_dir(root, cfg_dir.strip()), False)]

    home = Path.home()
    candidates: list[tuple[Path, bool]] = []
    xdg_pics = os.environ.get("XDG_PICTURES_DIR")
    if xdg_pics:
        xdg_path = Path(xdg_pics).expanduser()
        candidates.append((xdg_path / "Screenshots", False))
    candidates.extend(
        [
            (home / "Pictures" / "Screenshots", False),
            (home / "OneDrive" / "Pictures" / "Screenshots", False),
            (home / "Desktop", True),
            (Path(xdg_pics).expanduser() if xdg_pics else home / "Pictures", True),
        ]
    )
    return candidates


def _download_search_dirs(
    root: Path,
    config: dict[str, Any],
    explicit_from: Path | str | None = None,
) -> list[tuple[Path, bool]]:
    """Return `(directory, require_name)` pairs to search for downloaded artifacts."""
    if explicit_from is not None:
        return [(_resolve_configured_dir(root, str(explicit_from)), False)]

    env_dir = os.environ.get("GENEALOGY_DOWNLOADS_DIR")
    if env_dir:
        return [(_resolve_configured_dir(root, env_dir), False)]

    cfg_dir = config.get("downloads_dir")
    if isinstance(cfg_dir, str) and cfg_dir.strip():
        return [(_resolve_configured_dir(root, cfg_dir.strip()), False)]

    home = Path.home()
    candidates: list[tuple[Path, bool]] = []
    xdg_dl = os.environ.get("XDG_DOWNLOAD_DIR")
    if xdg_dl:
        candidates.append((Path(xdg_dl).expanduser(), False))
    candidates.extend(
        [
            (home / "Downloads", False),
            (home / "OneDrive" / "Downloads", False),
        ]
    )
    return candidates


def _collect_matching_files(
    root_path: Path,
    search_dirs: list[tuple[Path, bool]],
    extensions: set[str],
    *,
    explicit_from: Path | str | None = None,
    label: str = "Artifact",
) -> tuple[list[tuple[float, Path]], list[str]]:
    """Collect matching files sorted newest-first by modification timestamp."""
    if explicit_from is not None:
        resolved = _resolve_configured_dir(root_path, str(explicit_from))
        if resolved.is_file():
            return [(resolved.stat().st_mtime, resolved)], []
        if not resolved.exists():
            raise FileNotFoundError(f"{label} source path does not exist: {resolved}")

    seen_dirs: set[Path] = set()
    seen_files: set[Path] = set()
    matches: list[tuple[float, Path]] = []
    searched: list[str] = []

    for directory, require_name in search_dirs:
        try:
            dir_resolved = directory.resolve()
        except OSError:
            continue
        if dir_resolved in seen_dirs or not dir_resolved.is_dir():
            continue
        seen_dirs.add(dir_resolved)
        searched.append(str(directory))
        try:
            entries = list(dir_resolved.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_file() or entry.name.startswith("."):
                continue
            if entry.suffix.lower() not in extensions:
                continue
            if require_name and not _SCREENSHOT_NAME_RE.search(entry.stem):
                continue
            resolved_entry = entry.resolve()
            if resolved_entry in seen_files:
                continue
            seen_files.add(resolved_entry)
            matches.append((entry.stat().st_mtime, resolved_entry))

    matches.sort(key=lambda item: (-item[0], str(item[1])))
    return matches, searched


def find_latest_screenshot(
    root: Path | str,
    config: dict[str, Any] | None = None,
    *,
    explicit_from: Path | str | None = None,
) -> Path:
    """Locate the most recently modified screenshot file from OS or configured folders."""
    root_path = Path(root).resolve()
    cfg = config if config is not None else {}
    search_dirs = _screenshot_search_dirs(root_path, cfg, explicit_from=explicit_from)
    matches, searched = _collect_matching_files(
        root_path,
        search_dirs,
        _IMAGE_EXTENSIONS,
        explicit_from=explicit_from,
        label="Screenshot",
    )
    if not matches:
        loc_desc = ", ".join(searched) if searched else "default OS screenshot directories"
        raise FileNotFoundError(f"No screenshot image found in: {loc_desc}")
    return matches[0][1]


def find_latest_download(
    root: Path | str,
    config: dict[str, Any] | None = None,
    *,
    explicit_from: Path | str | None = None,
) -> Path:
    """Locate the most recently modified download file from OS or configured folders."""
    root_path = Path(root).resolve()
    cfg = config if config is not None else {}
    search_dirs = _download_search_dirs(root_path, cfg, explicit_from=explicit_from)
    matches, searched = _collect_matching_files(
        root_path,
        search_dirs,
        _DOWNLOAD_EXTENSIONS,
        explicit_from=explicit_from,
        label="Download",
    )
    if not matches:
        loc_desc = ", ".join(searched) if searched else "default OS download directories"
        raise FileNotFoundError(f"No download file found in: {loc_desc}")
    return matches[0][1]


def _normalize_relative_artifact_name(raw_name: str) -> str:
    norm = raw_name.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if norm.startswith("artifacts/"):
        norm = norm[len("artifacts/") :]
    if not norm or norm.startswith("/") or ".." in Path(norm).parts:
        raise ValueError(f"Invalid artifact filename: '{raw_name}'")
    return norm


def _ensure_within_artifacts_dir(ds: Dataset, candidate: Path) -> Path:
    resolved = candidate.resolve()
    try:
        resolved.relative_to(ds.artifacts_dir)
    except ValueError as exc:
        raise ValueError(
            f"Target path '{candidate}' escapes artifacts directory '{ds.artifacts_dir}'."
        ) from exc
    return resolved


def _copy_no_clobber(src_file: Path, dest: Path) -> None:
    """Copy `src_file` to `dest` via atomic O_CREAT|O_EXCL so existing files are never overwritten."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(dest, flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as out_fh, src_file.open("rb") as in_fh:
            shutil.copyfileobj(in_fh, out_fh)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    try:
        shutil.copystat(src_file, dest)
    except OSError:
        pass


def _grab_file_to_artifacts(
    ds: Dataset,
    src_file: Path,
    *,
    name: str | None = None,
    dry_run: bool = False,
) -> GrabScreenshotResult:
    """Copy a source file into `artifacts/` with SHA-256 deduplication and exclusion checks."""
    rel_target: str | None = None
    if name is not None:
        rel_target = _normalize_relative_artifact_name(name)
        if not Path(rel_target).suffix:
            rel_target = f"{rel_target}{src_file.suffix}"
        _ensure_within_artifacts_dir(ds, ds.artifacts_dir / rel_target)

    sha = compute_sha256(src_file)

    excluded_matches = [
        {
            "source_id": sid,
            "excluded_for": ", ".join(src.data.excluded_for),
            "reason": src.data.exclusion_reason or "",
        }
        for sid, src in ds.sources.items()
        if src.data.relevance == "excluded" and src.data.artifact_sha256 == sha
    ]

    if ds.artifacts_dir.exists():
        for existing in sorted(ds.artifacts_dir.rglob("*")):
            if existing.is_file() and not existing.name.startswith("."):
                if compute_sha256(existing) == sha:
                    rel = ds.logical_artifact_path(existing)
                    return GrabScreenshotResult(
                        source_path=src_file,
                        dest_path=existing.resolve(),
                        rel_path=rel,
                        sha256=sha,
                        already_exists=True,
                        existing_rel_path=rel,
                        excluded_matches=excluded_matches,
                    )

    if rel_target is not None:
        dest = _ensure_within_artifacts_dir(ds, ds.artifacts_dir / rel_target)
        if dest.exists():
            raise FileExistsError(
                f"Destination artifact already exists: {ds.logical_artifact_path(dest)}"
            )
    else:
        dest = _ensure_within_artifacts_dir(ds, ds.artifacts_dir / src_file.name)
        if dest.exists():
            stem = src_file.stem
            suffix = src_file.suffix
            counter = 2
            while dest.exists():
                dest = _ensure_within_artifacts_dir(
                    ds, ds.artifacts_dir / f"{stem}-{counter}{suffix}"
                )
                counter += 1

    if not dry_run:
        _copy_no_clobber(src_file, dest)

    return GrabScreenshotResult(
        source_path=src_file,
        dest_path=dest,
        rel_path=ds.logical_artifact_path(dest),
        sha256=sha,
        already_exists=False,
        excluded_matches=excluded_matches,
    )


def add_artifact(
    root: Path | str,
    src_path: Path | str,
    *,
    name: str | None = None,
    source_id: str | None = None,
    dry_run: bool = False,
) -> AddArtifactResult:
    """Safely add a user-supplied file into `artifacts/` with no-clobber, lowercase naming, and SHA-256 checks.

    Optionally updates `artifact_path` and `artifact_sha256` on `data/sources/<source_id>.md`.
    """
    ds = load_dataset(root)

    raw_src = Path(src_path).expanduser()
    if raw_src.is_absolute():
        src_file = raw_src.resolve()
    else:
        cwd_candidate = (Path.cwd() / raw_src).resolve()
        root_candidate = (ds.root / raw_src).resolve()
        src_file = cwd_candidate if cwd_candidate.is_file() else root_candidate

    if not src_file.is_file():
        raise FileNotFoundError(f"Source file not found: {src_path}")

    # Normalize destination name to lowercase and preserve extension if omitted
    raw_name = name if name is not None else src_file.name
    rel_target = _normalize_relative_artifact_name(raw_name).lower()
    if not Path(rel_target).suffix and src_file.suffix:
        rel_target = f"{rel_target}{src_file.suffix.lower()}"
    planned_dest = _ensure_within_artifacts_dir(ds, ds.artifacts_dir / rel_target)

    # Validate --source before touching disk
    target_source = None
    if source_id is not None:
        target_source = ds.sources.get(source_id)
        if target_source is None:
            raise FileNotFoundError(f"Source not found: {source_id}")

    # Pre-check SHA-256 and conflict against target_source before writing
    sha = compute_sha256(src_file)
    existing_match_rel: str | None = None
    if ds.artifacts_dir.exists():
        for existing in sorted(ds.artifacts_dir.rglob("*")):
            if existing.is_file() and not existing.name.startswith("."):
                if compute_sha256(existing) == sha:
                    existing_match_rel = ds.logical_artifact_path(existing)
                    break

    effective_rel_path = (
        existing_match_rel
        if existing_match_rel is not None
        else ds.logical_artifact_path(planned_dest)
    )

    if target_source is not None and target_source.data.artifact_path:
        if target_source.data.artifact_path != effective_rel_path:
            raise ValueError(
                f"Source '{source_id}' already links to '{target_source.data.artifact_path}' "
                f"(refusing to overwrite with '{effective_rel_path}')."
            )

    grab_res = _grab_file_to_artifacts(
        ds,
        src_file,
        name=rel_target,
        dry_run=dry_run,
    )

    source_updated = False
    if target_source is not None:
        needs_update = (
            target_source.data.artifact_path != grab_res.rel_path
            or target_source.data.artifact_sha256 != grab_res.sha256
        )
        if needs_update:
            source_updated = True
            if not dry_run:
                meta, body = read_markdown_frontmatter(target_source.path)
                meta["artifact_path"] = grab_res.rel_path
                meta["artifact_sha256"] = grab_res.sha256
                target_source.path.write_text(render_frontmatter(meta, body), encoding="utf-8")

    return AddArtifactResult(
        source_path=grab_res.source_path,
        dest_path=grab_res.dest_path,
        rel_path=grab_res.rel_path,
        sha256=grab_res.sha256,
        already_exists=grab_res.already_exists,
        existing_rel_path=grab_res.existing_rel_path,
        excluded_matches=grab_res.excluded_matches,
        linked_source_id=source_id,
        source_updated=source_updated,
    )


def grab_screenshot(
    root: Path | str,
    *,
    source: Path | str | None = None,
    name: str | None = None,
    dry_run: bool = False,
) -> GrabScreenshotResult:
    """Find the latest screenshot and copy it into `artifacts/`."""
    ds = load_dataset(root)
    src_file = find_latest_screenshot(ds.root, ds.config, explicit_from=source)
    return _grab_file_to_artifacts(ds, src_file, name=name, dry_run=dry_run)


def grab_download(
    root: Path | str,
    *,
    source: Path | str | None = None,
    name: str | None = None,
    dry_run: bool = False,
) -> GrabScreenshotResult:
    """Find the latest download and copy it into `artifacts/`."""
    ds = load_dataset(root)
    src_file = find_latest_download(ds.root, ds.config, explicit_from=source)
    return _grab_file_to_artifacts(ds, src_file, name=name, dry_run=dry_run)


def suggest_recent_artifacts(
    root: Path | str,
    *,
    kind: str = "all",
    limit: int = 5,
    explicit_from: Path | str | None = None,
) -> list[RecentArtifactCandidate]:
    """Return the most recent files by timestamp from screenshots and/or downloads."""
    if kind not in {"all", "screenshot", "download"}:
        raise ValueError(f"Unsupported candidate kind: {kind!r}")

    ds = load_dataset(root)
    existing_by_sha: dict[str, str] = {}
    latest_artifact_mtime: float | None = None
    if ds.artifacts_dir.exists():
        for existing in sorted(ds.artifacts_dir.rglob("*")):
            if existing.is_file() and not existing.name.startswith("."):
                existing_by_sha.setdefault(compute_sha256(existing), ds.logical_artifact_path(existing))
                art_mtime = existing.stat().st_mtime
                if latest_artifact_mtime is None or art_mtime > latest_artifact_mtime:
                    latest_artifact_mtime = art_mtime

    raw_by_path: dict[Path, tuple[float, str]] = {}
    newest_by_kind: dict[str, Path | None] = {"screenshot": None, "download": None}

    if kind in {"all", "screenshot"}:
        shot_matches, _ = _collect_matching_files(
            ds.root,
            _screenshot_search_dirs(ds.root, ds.config, explicit_from=explicit_from),
            _IMAGE_EXTENSIONS,
            explicit_from=explicit_from,
            label="Screenshot",
        )
        if shot_matches:
            newest_by_kind["screenshot"] = shot_matches[0][1]
        for mtime, path in shot_matches:
            raw_by_path[path] = (mtime, "screenshot")

    if kind in {"all", "download"}:
        dl_matches, _ = _collect_matching_files(
            ds.root,
            _download_search_dirs(ds.root, ds.config, explicit_from=explicit_from),
            _DOWNLOAD_EXTENSIONS,
            explicit_from=explicit_from,
            label="Download",
        )
        if dl_matches:
            newest_by_kind["download"] = dl_matches[0][1]
        for mtime, path in dl_matches:
            if path in raw_by_path and _SCREENSHOT_NAME_RE.search(path.stem):
                continue
            raw_by_path[path] = (mtime, "download")

    sorted_items = sorted(
        ((mtime, item_kind, path) for path, (mtime, item_kind) in raw_by_path.items()),
        key=lambda item: (-item[0], str(item[2])),
    )

    candidates: list[RecentArtifactCandidate] = []
    for mtime, item_kind, path in sorted_items[: max(limit, 0)]:
        sha = compute_sha256(path)
        existing_rel = existing_by_sha.get(sha)
        cmd_base = "genealogy grab-screenshot" if item_kind == "screenshot" else "genealogy grab-download"
        if newest_by_kind.get(item_kind) == path and explicit_from is None:
            suggested_cmd = cmd_base
        else:
            suggested_cmd = f'{cmd_base} --from "{path}"'

        already = existing_rel is not None
        is_newer = (not already) and (
            latest_artifact_mtime is None or mtime > latest_artifact_mtime
        )

        candidates.append(
            RecentArtifactCandidate(
                kind=item_kind,
                path=path,
                mtime=mtime,
                size_bytes=path.stat().st_size,
                already_in_artifacts=already,
                existing_rel_path=existing_rel,
                genealogy_hint=bool(_GENEALOGY_HINT_RE.search(path.stem)),
                newer_than_latest_artifact=is_newer,
                suggested_command=suggested_cmd,
            )
        )

    return candidates


def parse_pick_selection(raw: str | list[str], max_index: int) -> list[int]:
    """Parse 1-based selection specs like '2', '1,3', or '1-3' into unique ordered indices."""
    if max_index <= 0:
        raise ValueError("No candidate files available to select.")
    tokens = [raw] if isinstance(raw, str) else list(raw)
    parts: list[str] = []
    for tok in tokens:
        parts.extend(p.strip() for p in tok.replace(",", " ").split() if p.strip())
    if not parts:
        raise ValueError("No selection indices provided.")

    indices: list[int] = []
    seen: set[int] = set()
    for part in parts:
        if "-" in part:
            bounds = part.split("-", 1)
            if len(bounds) != 2 or not bounds[0].isdigit() or not bounds[1].isdigit():
                raise ValueError(f"Invalid selection range: '{part}'")
            start, end = int(bounds[0]), int(bounds[1])
            if start > end or start < 1 or end > max_index:
                raise ValueError(f"Selection range '{part}' is out of range (1-{max_index}).")
            rng = range(start, end + 1)
        elif part.isdigit():
            val = int(part)
            if val < 1 or val > max_index:
                raise ValueError(f"Selection '{val}' is out of range (1-{max_index}).")
            rng = range(val, val + 1)
        else:
            raise ValueError(f"Invalid selection '{part}': expected a number like 1 or 1,3.")
        for idx in rng:
            if idx not in seen:
                seen.add(idx)
                indices.append(idx)
    return indices


def grab_candidates_by_indices(
    root: Path | str,
    indices: list[int],
    *,
    kind: str = "all",
    limit: int = 5,
    explicit_from: Path | str | None = None,
    name: str | None = None,
    dry_run: bool = False,
) -> list[GrabScreenshotResult]:
    """Copy one or more numbered recent candidates (1-based) into `artifacts/`."""
    if not indices:
        raise ValueError("No selection indices provided.")
    if len(indices) > 1 and name is not None:
        raise ValueError("--name can only be used when copying a single file.")

    effective_limit = max(limit, max(indices))
    candidates = suggest_recent_artifacts(
        root,
        kind=kind,
        limit=effective_limit,
        explicit_from=explicit_from,
    )
    if not candidates:
        raise FileNotFoundError("No recent candidate files found to copy.")

    for idx in indices:
        if idx < 1 or idx > len(candidates):
            raise ValueError(f"Selection '{idx}' is out of range (1-{len(candidates)}).")

    ds = load_dataset(root)
    results: list[GrabScreenshotResult] = []
    for idx in indices:
        src_file = candidates[idx - 1].path
        results.append(
            _grab_file_to_artifacts(ds, src_file, name=name, dry_run=dry_run)
        )
    return results


def rename_artifact(
    root: Path | str,
    old_path: str,
    new_name: str,
    *,
    dry_run: bool = False,
) -> RenameArtifactResult:
    """Safely rename an artifact inside `artifacts/` and update any linked sources."""
    ds = load_dataset(root)

    norm_old = old_path.strip().replace("\\", "/")
    while norm_old.startswith("./"):
        norm_old = norm_old[2:]
    if norm_old.startswith("artifacts/"):
        old_abs = ds.resolve_artifact_path(norm_old)
    else:
        p = Path(old_path)
        old_abs = p.resolve() if p.is_absolute() else (ds.artifacts_dir / norm_old).resolve()

    old_abs = _ensure_within_artifacts_dir(ds, old_abs)
    if not old_abs.is_file():
        raise FileNotFoundError(f"Artifact not found: {old_path}")

    norm_new = _normalize_relative_artifact_name(new_name)
    if not Path(norm_new).suffix:
        norm_new = f"{norm_new}{old_abs.suffix}"

    if "/" in norm_new:
        new_abs = _ensure_within_artifacts_dir(ds, ds.artifacts_dir / norm_new)
    else:
        new_abs = _ensure_within_artifacts_dir(ds, old_abs.parent / norm_new)

    old_rel = ds.logical_artifact_path(old_abs)
    new_rel = ds.logical_artifact_path(new_abs)

    if new_abs == old_abs:
        return RenameArtifactResult(
            old_rel_path=old_rel,
            new_rel_path=new_rel,
            old_abs_path=old_abs,
            new_abs_path=new_abs,
            sha256=compute_sha256(old_abs),
        )

    if new_abs.exists():
        raise FileExistsError(f"Target artifact already exists: {new_rel}")

    sha = compute_sha256(old_abs)
    linked_sources = [
        (sid, src)
        for sid, src in sorted(ds.sources.items())
        if src.data.artifact_path and ds.resolve_artifact_path(src.data.artifact_path) == old_abs
    ]

    if not dry_run:
        new_abs.parent.mkdir(parents=True, exist_ok=True)
        old_abs.rename(new_abs)
        for _sid, src in linked_sources:
            meta, body = read_markdown_frontmatter(src.path)
            meta["artifact_path"] = new_rel
            src.path.write_text(render_frontmatter(meta, body), encoding="utf-8")

    return RenameArtifactResult(
        old_rel_path=old_rel,
        new_rel_path=new_rel,
        old_abs_path=old_abs,
        new_abs_path=new_abs,
        sha256=sha,
        updated_sources=[sid for sid, _src in linked_sources],
    )
