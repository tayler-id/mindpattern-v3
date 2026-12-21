"""API routes for the mindpattern dashboard.

Public routes: read-only, no PII, paginated, date-filtered
Private routes: require bearer token auth
"""

import hashlib
import json
import logging
import os
import re
import sqlite3
import asyncio
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import numpy as np
from fastapi import APIRouter, Query, Depends
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from dashboard import site_cache
from dashboard.auth import require_auth
from orchestrator.audio_briefing import audio_artifact_paths
from orchestrator.site_content import (
    build_public_story,
    build_structured_issue,
    is_publishable_site_story,
    normalize_slug,
    sanitize_site_artifact,
    site_artifact_path,
)
from orchestrator.site_content import _TOPIC_STOPWORDS as _PUBLIC_TOPIC_STOPWORDS
from orchestrator.site_content import soften_em_dashes
from orchestrator.site_content import _ENTITY_STOPWORDS as _EXTRACTOR_ENTITY_STOPWORDS
from orchestrator.site_graph import CorpusGraphReadModel
from orchestrator.site_graph import _entity_ref as _graph_entity_ref
from orchestrator.story_related import KG_EDGE_CONFIDENCE_FLOOR, related_paths_for_story
from memory.embeddings import deserialize_f32 as _deserialize_f32
from memory.embeddings import embed_text as _embed_text
from orchestrator.arcs import load_narrative_arcs
from orchestrator.media_contracts import redact_sensitive_text, validate_run_date
from slack_bot.heartbeat import is_stale as bot_heartbeat_stale

logger = logging.getLogger(__name__)

router = APIRouter()
PROJECT_ROOT = Path(__file__).parent.parent.parent
DATA_DIR = PROJECT_ROOT / "data"
# Reports may be in project_root/reports/ (local) or /data/reports/ (Fly.io)
_reports_candidates = [PROJECT_ROOT / "reports", DATA_DIR / ".." / "reports", Path("/data/reports")]
# MP_REPORTS_DIR pins the data root explicitly (worktree operators, CLI tests);
# otherwise probe the usual locations.
REPORTS_DIR = (
    Path(os.environ["MP_REPORTS_DIR"]).resolve()
    if os.environ.get("MP_REPORTS_DIR")
    else next((p for p in _reports_candidates if p.exists()), PROJECT_ROOT / "reports")
)
USERS_FILE = PROJECT_ROOT / "users.json"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Patterns for stripping PII from text fields
_EMAIL_RE = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")
_PHONE_RE = re.compile(
    r"(\+?\d{1,3}[-.\s]?)?\(?\d{2,4}\)?[-.\s]?\d{3,4}[-.\s]?\d{3,4}"
)
_REPORT_HEADING_RE = re.compile(r"^#\s+(.+?)\s*$")
_REPORT_BAD_LINE_RE = re.compile(
    r"^(?:"
    r"now\b.*(?:write|newsletter|report|final output)|"
    r"let me\b.*(?:write|newsletter|report)|"
    r"prompt is too long|"
    r"dry-run report|"
    r"this is a dry-run placeholder"
    r")\.?$",
    re.IGNORECASE,
)
_MIN_PUBLIC_REPORT_BYTES = 1_000
_MIN_STRUCTURED_REPORT_BYTES = 80
_PUBLIC_ENTITY_STOPWORDS = {
    "a",
    "about",
    "after",
    "all",
    "also",
    "an",
    "announced",
    "announces",
    "announcing",
    "and",
    "because",
    "before",
    "both",
    "but",
    "by",
    "daily",
    "day",
    "for",
    "from",
    "how",
    "in",
    "into",
    "is",
    "it",
    "its",
    "june",
    "more",
    "new",
    "not",
    "now",
    "on",
    "series",
    "source",
    "stories",
    "story",
    "that",
    "the",
    "these",
    "they",
    "this",
    "today",
    "top",
    "two",
    "via",
    "what",
    "why",
    "with",
} | {word.lower() for word in _EXTRACTOR_ENTITY_STOPWORDS}


def _valid_date(s: Optional[str]) -> Optional[str]:
    """Return the date string if it matches YYYY-MM-DD, else None."""
    return s if s and _DATE_RE.match(s) else None


def _strip_pii(text: Optional[str]) -> Optional[str]:
    """Remove email addresses and phone numbers from a string."""
    if not text:
        return text
    text = _EMAIL_RE.sub("[redacted]", text)
    text = _PHONE_RE.sub("[redacted]", text)
    return text


def _strip_pii_dict(d: dict, fields: list[str]) -> dict:
    """Strip PII from specified string fields in a dict (returns a copy)."""
    out = dict(d)
    for f in fields:
        if f in out and isinstance(out[f], str):
            out[f] = _strip_pii(out[f])
    return out


_USER_RE = re.compile(r"^[a-z0-9_-]+$")
_ARC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,127}$")
# Junk slugs must never resolve to entity pages: noise words from the naive
# extractor (Announced, Series, Top, ...) plus structural words.
_PUBLIC_ENTITY_SLUG_BLOCKLIST = _PUBLIC_ENTITY_STOPWORDS | {
    "because",
    "but",
    "story",
}

# Short slugs are junk-prone, so entity pages require >= 4 chars except for
# well-known acronym entities the corpus genuinely tracks.
_PUBLIC_ENTITY_SHORT_ALLOWLIST = {"aws", "cve", "gcp", "gpt", "mcp"}


def _is_public_entity_slug(entity_slug: str) -> bool:
    if entity_slug in _PUBLIC_ENTITY_SLUG_BLOCKLIST:
        return False
    return len(entity_slug) >= 4 or entity_slug in _PUBLIC_ENTITY_SHORT_ALLOWLIST


def _safe_user(user: str) -> Optional[str]:
    """Reject user ids that could traverse paths (user becomes a path part)."""
    return user if _USER_RE.fullmatch(user or "") else None


def _safe_arc_id(arc_id: str) -> Optional[str]:
    """Reject path-like or malformed public narrative arc IDs."""
    return arc_id if _ARC_ID_RE.fullmatch(arc_id or "") else None


def _valid_run_date(s: Optional[str]) -> Optional[str]:
    """Return a real YYYY-MM-DD date string, else None."""
    if not s:
        return None
    try:
        return validate_run_date(s)
    except ValueError:
        return None


def _strip_inline_markdown(text: str) -> str:
    """Remove common inline markdown markers from public report metadata."""
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    cleaned = re.sub(r"[*_`]+", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _is_bad_report_line(line: str) -> bool:
    return bool(_REPORT_BAD_LINE_RE.match(_strip_inline_markdown(line).strip()))


_EMAIL_ONLY_SECTION_RE = re.compile(
    r"^##\s+(how this newsletter learns from you|feedback)\b",
    re.IGNORECASE,
)


def _strip_email_only_sections(text: str) -> str:
    """Remove email-only furniture (feedback footer with reader preference
    weights) from the public web rendering. The emailed newsletter keeps it."""
    lines = text.split("\n")
    kept: list[str] = []
    skipping = False
    for line in lines:
        stripped = line.strip()
        if _EMAIL_ONLY_SECTION_RE.match(stripped):
            skipping = True
            continue
        if skipping and stripped.startswith("## "):
            skipping = False
        if not skipping:
            kept.append(line)
    return "\n".join(kept).strip()


def _clean_report_markdown(text: str) -> str:
    """Drop assistant preamble before the canonical newsletter heading."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    normalized = _strip_email_only_sections(normalized)
    if not normalized:
        return ""

    lines = normalized.split("\n")
    first_nonempty = next((i for i, line in enumerate(lines) if line.strip()), 0)
    heading_index = None
    for i, line in enumerate(lines[:25]):
        match = _REPORT_HEADING_RE.match(line.strip())
        if match and not _is_bad_report_line(match.group(1)):
            heading_index = i
            break

    if heading_index is not None and heading_index > first_nonempty:
        leading = [line.strip() for line in lines[first_nonempty:heading_index] if line.strip()]
        if leading and all(_is_bad_report_line(line) or line == "---" for line in leading):
            return "\n".join(lines[heading_index:]).strip()

    while lines and lines[0].strip() and _is_bad_report_line(lines[0].strip()):
        lines.pop(0)
    return "\n".join(lines).strip()


def _report_title_from_content(*, content: str, date: str, fallback_name: str) -> str:
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _REPORT_HEADING_RE.match(stripped)
        title = match.group(1).strip() if match else stripped
        title = _strip_inline_markdown(title)
        if title and not _is_bad_report_line(title):
            return title

    try:
        formatted = datetime.strptime(date, "%Y-%m-%d").strftime("%B %-d, %Y")
    except ValueError:
        formatted = date
    except TypeError:
        formatted = fallback_name
    return f"Ramsay Research Agent — {formatted}"


def _report_subtitle_from_content(*, content: str, title: str) -> str:
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped in {"---", "***"}:
            continue
        if stripped.startswith("#"):
            continue
        candidate = _strip_inline_markdown(stripped)
        if not candidate or candidate == title or _is_bad_report_line(candidate):
            continue
        if candidate.lower().startswith(("top 5 stories", "breaking news", "security")):
            continue
        return candidate
    return ""


def _is_public_report_content(content: str, *, min_bytes: int = _MIN_PUBLIC_REPORT_BYTES) -> bool:
    if len(content.encode("utf-8")) < min_bytes:
        return False
    first_line = next((line.strip() for line in content.splitlines() if line.strip()), "")
    if first_line and _is_bad_report_line(first_line):
        return False
    return True


def _report_file_rank(path: Path, date: str) -> tuple[int, int, int, str]:
    name = path.name.lower()
    exact = 0 if path.name == f"{date}.md" else 1
    generated = 1 if any(token in name for token in ("dry-run", "debug", "stderr")) else 0
    size_rank = -path.stat().st_size
    return (exact, generated, size_rank, path.name)


def _report_metadata(path: Path, date: str) -> dict | None:
    text = path.read_text(errors="replace")
    content = _clean_report_markdown(text)
    if not _is_public_report_content(content):
        return None
    title = _report_title_from_content(content=content, date=date, fallback_name=path.stem)
    return {
        "date": date,
        "filename": path.name,
        "title": title,
        "subtitle": _report_subtitle_from_content(content=content, title=title),
        "size": path.stat().st_size,
        "word_count": len(content.split()),
        "content_status": "cleaned" if content != text.strip() else "full",
    }


def _public_narrative_arc(arc: dict) -> dict:
    """Whitelist and redact fields exposed by the public narrative arc API."""
    scores = arc.get("scores") if isinstance(arc.get("scores"), dict) else {}
    evidence = []
    for item in arc.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        source_url = redact_sensitive_text(item.get("source_url", ""))
        if not source_url.startswith(("http://", "https://")):
            source_url = ""
        evidence.append({
            "finding_id": item.get("finding_id"),
            "run_date": _valid_run_date(str(item.get("run_date", ""))) or "",
            "agent": redact_sensitive_text(item.get("agent", "")),
            "title": redact_sensitive_text(item.get("title", "")),
            "summary": redact_sensitive_text(item.get("summary", "")),
            "source_url": source_url,
            "source_name": redact_sensitive_text(item.get("source_name", "")),
        })

    return {
        "id": redact_sensitive_text(arc.get("id", "")),
        "title": redact_sensitive_text(arc.get("title", "")),
        "summary": redact_sensitive_text(arc.get("summary", "")),
        "status": redact_sensitive_text(arc.get("status", "")),
        "first_seen": _valid_run_date(str(arc.get("first_seen", ""))) or "",
        "last_seen": _valid_run_date(str(arc.get("last_seen", ""))) or "",
        "evidence_count": int(arc.get("evidence_count") or 0),
        "date_count": int(arc.get("date_count") or 0),
        "source_domain_count": int(arc.get("source_domain_count") or 0),
        "agent_count": int(arc.get("agent_count") or 0),
        "scores": {
            key: float(scores.get(key) or 0.0)
            for key in (
                "recurrence",
                "velocity",
                "source_diversity",
                "freshness",
                "confidence",
            )
        },
        "evidence": evidence,
    }


def _audio_not_found() -> JSONResponse:
    return JSONResponse(status_code=404, content={"error": "Audio briefing not found"})


def _safe_audio_paths(date: str, user: str) -> dict[str, Path] | None:
    date_val = _valid_run_date(date)
    user_val = _safe_user(user)
    if date_val is None or user_val is None:
        return None
    try:
        return audio_artifact_paths(
            date=date_val,
            user=user_val,
            reports_root=REPORTS_DIR,
        )
    except ValueError:
        return None


def _load_audio_metadata(date: str, user: str) -> tuple[dict | None, dict[str, Path] | None]:
    paths = _safe_audio_paths(date, user)
    if paths is None or not paths["metadata"].exists():
        return None, paths
    try:
        metadata = json.loads(paths["metadata"].read_text(errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None, paths

    date_val = _valid_run_date(str(metadata.get("date", "")))
    if date_val != date:
        return None, paths
    metadata["date"] = date
    metadata["user"] = user
    return metadata, paths


def _public_audio_metadata(
    metadata: dict,
    *,
    user: str,
    paths: dict[str, Path],
) -> dict:
    date = _valid_run_date(str(metadata.get("date", ""))) or ""
    has_audio_file = bool(metadata.get("has_audio_file")) and paths["audio"].exists()
    notes = []
    for note in metadata.get("show_notes") or []:
        if not isinstance(note, dict):
            continue
        url = redact_sensitive_text(note.get("url", ""))
        if not url.startswith(("http://", "https://")):
            continue
        notes.append({
            "label": redact_sensitive_text(note.get("label", "Source")),
            "url": url,
        })

    return {
        "id": redact_sensitive_text(metadata.get("id", f"{date}-audio-morning-briefing")),
        "type": "audio_briefing",
        "date": date,
        "user": user,
        "status": redact_sensitive_text(metadata.get("status", "")),
        "generated_at": redact_sensitive_text(metadata.get("generated_at", "")),
        "provider": redact_sensitive_text(metadata.get("provider", "")),
        "model": redact_sensitive_text(metadata.get("model", "")),
        "voice": redact_sensitive_text(metadata.get("voice", "")),
        "source_count": int(metadata.get("source_count") or 0),
        "duration_seconds": float(metadata.get("duration_seconds") or 0),
        "has_audio_file": has_audio_file,
        "audio_placeholder": bool(metadata.get("audio_placeholder")),
        "source_report_hash": redact_sensitive_text(metadata.get("source_report_hash", "")),
        "script_hash": redact_sensitive_text(metadata.get("script_hash", "")),
        "audio_hash": redact_sensitive_text(metadata.get("audio_hash", "")),
        "labels": [redact_sensitive_text(label) for label in metadata.get("labels") or []],
        "show_notes": notes,
        "public_url": f"/api/audio-briefings/{date}/file?user={user}" if has_audio_file else "",
        "transcript_url": f"/api/audio-briefings/{date}/transcript?user={user}",
    }


def get_memory_db(user_id: str = "ramsay") -> Optional[sqlite3.Connection]:
    """Open memory.db for a user. Fresh connection per request.

    Returns None when the database is missing OR unreadable. A truncated or
    malformed file raises out of `sqlite3.connect`'s first statement, and every
    caller here is written against the Optional contract, so letting that
    escape turns one bad file into a 500 on every route.

    /healthz is the route that matters: on 2026-08-23 an SFTP fallback wrote a
    truncated memory.db to the Fly volume, /healthz 500'd, the proxy stopped
    routing to the machine, and the HTTP sync that would have replaced the file
    could no longer reach it. Degrading keeps the repair path open.
    """
    if _safe_user(user_id) is None:
        return None
    db_path = DATA_DIR / user_id / "memory.db"
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn
    except sqlite3.DatabaseError as exc:
        logger.error("memory.db unreadable for %s: %s", user_id, exc)
        return None


def _open_graph_model(user: str) -> tuple[sqlite3.Connection, CorpusGraphReadModel] | None:
    conn = get_memory_db(user)
    if conn is None:
        return None
    return conn, CorpusGraphReadModel(conn)


def _public_finding(row: sqlite3.Row | dict, *, kind: str = "finding") -> dict:
    """Whitelist fields for public finding-shaped API responses."""
    item = dict(row)
    public = {
        "kind": kind,
        "id": int(item.get("id") or 0),
        "run_date": _valid_date(item.get("run_date")) or "",
        "agent": item.get("agent") or "",
        "title": soften_em_dashes(item.get("title") or ""),
        "summary": soften_em_dashes(item.get("summary") or ""),
        "importance": item.get("importance") or "",
        "category": item.get("category") or "",
        "source_url": item.get("source_url") or "",
        "source_name": item.get("source_name") or "",
        "created_at": item.get("created_at") or "",
    }
    return _strip_pii_dict(public, ["title", "summary"])


def _finding_not_found() -> JSONResponse:
    return JSONResponse(status_code=404, content={"error": "Finding not found"})


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _source_ref_from_finding(item: dict) -> dict | None:
    source_url = redact_sensitive_text(item.get("source_url") or "")
    if not source_url.startswith(("http://", "https://")):
        return None
    parsed = urlparse(source_url)
    domain = re.sub(r"^www\.", "", parsed.netloc.lower())
    if not domain:
        return None
    return {
        "url": source_url,
        "domain": domain,
        "title": redact_sensitive_text(item.get("source_name") or domain),
    }


def _entity_slug_expr(column: str) -> str:
    return f"lower(replace(replace({column}, ' ', '-'), '_', '-'))"


def _entity_search_pattern(entity_slug: str) -> str:
    tokens = [token for token in entity_slug.split("-") if token]
    return "%" + "%".join(tokens) + "%"


def _safe_entity_slug(name: str) -> str:
    try:
        return normalize_slug(name)
    except ValueError:
        return "unknown"


def _public_corpus_entity(user: str, entity_slug: str, *, limit: int) -> dict:
    conn = get_memory_db(user)
    if conn is None:
        return {
            "name": entity_slug.replace("-", " ").title(),
            "relationships": [],
            "findings": [],
            "source_trail": [],
            "kg_entities": [],
            "graph_sources": [],
        }

    try:
        entity_name = entity_slug.replace("-", " ").title()
        graph_sources: set[str] = set()
        relationships: list[dict] = []
        finding_ids: set[int] = set()
        kg_entities: list[dict] = []

        if _table_exists(conn, "kg_entities") and _table_exists(conn, "kg_entity_aliases"):
            kg_rows = conn.execute(
                f"""
                SELECT DISTINCT e.id, e.canonical_name, e.entity_type, e.description,
                       e.mention_count, e.importance, e.first_seen, e.last_seen
                FROM kg_entities e
                LEFT JOIN kg_entity_aliases a ON a.entity_id = e.id
                WHERE {_entity_slug_expr("e.canonical_name")} = ?
                   OR {_entity_slug_expr("a.alias")} = ?
                ORDER BY e.importance DESC, e.mention_count DESC
                LIMIT 5
                """,
                (entity_slug, entity_slug),
            ).fetchall()
            for row in kg_rows:
                graph_sources.add("kg_entities")
                kg_entity = {
                    "id": int(row["id"]),
                    "name": redact_sensitive_text(row["canonical_name"]),
                    "kind": redact_sensitive_text(row["entity_type"] or "Other"),
                    "description": redact_sensitive_text(row["description"] or ""),
                    "mention_count": int(row["mention_count"] or 0),
                    "importance": float(row["importance"] or 0.0),
                    "first_seen": _valid_date(row["first_seen"]) or "",
                    "last_seen": _valid_date(row["last_seen"]) or "",
                }
                kg_entities.append(kg_entity)
                entity_name = kg_entity["name"] or entity_name

                if _table_exists(conn, "kg_edges"):
                    edge_rows = conn.execute(
                        """
                        SELECT edge.id, edge.predicate, edge.fact_text, edge.fact_type,
                               edge.confidence, edge.finding_id,
                               subject.canonical_name AS subject_name,
                               object.canonical_name AS object_name,
                               subject.entity_type AS subject_type,
                               object.entity_type AS object_type
                        FROM kg_edges edge
                        JOIN kg_entities subject ON subject.id = edge.subject_id
                        JOIN kg_entities object ON object.id = edge.object_id
                        WHERE edge.invalid_at IS NULL
                          AND (edge.subject_id = ? OR edge.object_id = ?)
                        ORDER BY edge.confidence DESC, edge.id DESC
                        LIMIT 40
                        """,
                        (kg_entity["id"], kg_entity["id"]),
                    ).fetchall()
                    for edge in edge_rows:
                        graph_sources.add("kg_edges")
                        finding_id = edge["finding_id"]
                        if finding_id is not None:
                            finding_ids.add(int(finding_id))
                        relationships.append({
                            "source": "kg_edges",
                            "relationship": redact_sensitive_text(edge["predicate"]),
                            "entity_a": redact_sensitive_text(edge["subject_name"]),
                            "entity_a_type": redact_sensitive_text(edge["subject_type"] or ""),
                            "entity_b": redact_sensitive_text(edge["object_name"]),
                            "entity_b_type": redact_sensitive_text(edge["object_type"] or ""),
                            "fact_text": redact_sensitive_text(edge["fact_text"] or ""),
                            "fact_type": redact_sensitive_text(edge["fact_type"] or "Fact"),
                            "confidence": float(edge["confidence"] or 0.0),
                            "finding_id": int(finding_id) if finding_id is not None else None,
                            "target_url": f"/f/{finding_id}" if finding_id is not None else "",
                        })

        if _table_exists(conn, "entity_graph"):
            rows = conn.execute(
                f"""
                SELECT entity_a, entity_a_type, relationship, entity_b, entity_b_type,
                       finding_id, created_at
                FROM entity_graph
                WHERE {_entity_slug_expr("entity_a")} = ?
                   OR {_entity_slug_expr("entity_b")} = ?
                ORDER BY created_at DESC, id DESC
                LIMIT 100
                """,
                (entity_slug, entity_slug),
            ).fetchall()
            for row in rows:
                graph_sources.add("entity_graph")
                a_slug = _safe_entity_slug(row["entity_a"])
                matched_a = a_slug == entity_slug
                entity_name = redact_sensitive_text(row["entity_a"] if matched_a else row["entity_b"])
                related_name = redact_sensitive_text(row["entity_b"] if matched_a else row["entity_a"])
                related_type = redact_sensitive_text(row["entity_b_type"] if matched_a else row["entity_a_type"] or "")
                finding_id = row["finding_id"]
                if finding_id is not None:
                    finding_ids.add(int(finding_id))
                relationships.append({
                    "source": "entity_graph",
                    "relationship": redact_sensitive_text(row["relationship"]),
                    "related_entity": related_name,
                    "related_entity_slug": _safe_entity_slug(related_name),
                    "related_entity_type": related_type,
                    "finding_id": int(finding_id) if finding_id is not None else None,
                    "target_url": f"/f/{finding_id}" if finding_id is not None else "",
                    "created_at": redact_sensitive_text(row["created_at"] or ""),
                })

        findings_by_id: dict[int, dict] = {}
        if finding_ids:
            placeholders = ",".join("?" for _ in finding_ids)
            rows = conn.execute(
                f"""
                SELECT id, run_date, agent, title, summary, importance, category,
                       source_url, source_name, created_at
                FROM findings
                WHERE id IN ({placeholders})
                ORDER BY run_date DESC, created_at DESC
                LIMIT ?
                """,
                [*finding_ids, limit],
            ).fetchall()
            for row in rows:
                public = _public_finding(row)
                public["target_url"] = f"/f/{public['id']}"
                public["relationship"] = "entity_graph_provenance"
                findings_by_id[public["id"]] = public

        if len(findings_by_id) < limit and _table_exists(conn, "findings"):
            pattern = _entity_search_pattern(entity_slug)
            rows = conn.execute(
                """
                SELECT id, run_date, agent, title, summary, importance, category,
                       source_url, source_name, created_at
                FROM findings
                WHERE lower(title || ' ' || COALESCE(summary, '')) LIKE ?
                ORDER BY run_date DESC, created_at DESC
                LIMIT ?
                """,
                (pattern, limit),
            ).fetchall()
            for row in rows:
                graph_sources.add("findings_text")
                public = _public_finding(row)
                public["target_url"] = f"/f/{public['id']}"
                public["relationship"] = "entity_text_match"
                findings_by_id.setdefault(public["id"], public)
                if len(findings_by_id) >= limit:
                    break

        source_by_url: dict[str, dict] = {}
        for finding in findings_by_id.values():
            source = _source_ref_from_finding(finding)
            if source is not None:
                source_by_url.setdefault(source["url"], source)

        return {
            "name": entity_name,
            "relationships": relationships[:limit],
            "findings": list(findings_by_id.values())[:limit],
            "source_trail": list(source_by_url.values())[:limit],
            "kg_entities": kg_entities,
            "graph_sources": sorted(graph_sources),
        }
    finally:
        conn.close()


# ── Public endpoints (no auth) ──────────────────────────────────


@router.get("/api/findings")
async def get_findings(
    limit: int = Query(200, le=2000),
    offset: int = Query(0, ge=0),
    since: str = Query(None),
    date: str = Query(None),
    agent: str = Query(None),
    importance: str = Query(None),
    user: str = Query("ramsay"),
):
    """Public: paginated findings with date filtering. No PII.
    Use `date` for exact match, `since` for range (>= date)."""
    conn = get_memory_db(user)
    if conn is None:
        return []

    try:
        where_clauses: list[str] = []
        params: list = []

        # Exact date match takes priority over since (range)
        date_val = _valid_date(date)
        since_val = _valid_date(since)
        if date_val:
            where_clauses.append("run_date = ?")
            params.append(date_val)
        elif since_val:
            where_clauses.append("run_date >= ?")
            params.append(since_val)
        if agent:
            where_clauses.append("agent = ?")
            params.append(agent)
        if importance:
            where_clauses.append("importance = ?")
            params.append(importance)

        where_sql = " AND ".join(where_clauses) if where_clauses else "1=1"

        # Total count
        count_row = conn.execute(
            f"SELECT COUNT(*) FROM findings WHERE {where_sql}", params
        ).fetchone()
        total = count_row[0]

        # Paginated results
        query = f"""
            SELECT id, run_date, agent, title, summary, importance, category,
                   source_url, source_name, created_at
            FROM findings
            WHERE {where_sql}
            ORDER BY run_date DESC, created_at DESC
            LIMIT ? OFFSET ?
        """
        rows = conn.execute(query, params + [limit, offset]).fetchall()
        items = [
            _strip_pii_dict(dict(r), ["title", "summary"])
            for r in rows
        ]

        return items
    finally:
        conn.close()


# ── Corpus indexes ───────────────────────────────────────────────────────
#
# Three whole-corpus indexes (finding ids, the ranked entity list, and the
# slug -> issues map) each cost seconds and tens of MB to build. They do NOT
# live in _PUBLIC_RESPONSE_CACHE. That dict is bounded at 4096 entries and
# clears wholesale rather than evicting one entry (_public_cache_put), and
# crawlers are 99.1% of traffic walking /f/ ids, each adding two keys — so
# roughly 2,000 finding requests wipe it. Rebuilding a 98 MB index on the
# request path because a bot walked past is not a cache. Each index gets its
# own module-level dict, keyed on the data fingerprint, single-flight under
# its own lock, and nothing else can evict it.


def _fingerprint_index(cache: dict, lock: threading.Lock, user: str, build):
    """Build `build(user)` once per content change. Blocking; call in a thread.

    Single-flight: a crawl burst waits on one build instead of each request
    starting its own. A None result is not stored, so a transient sqlite error
    does not pin "no index" until the next publish.
    """
    fingerprint = _data_fingerprint(user)
    cached = cache.get(user)
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    with lock:
        cached = cache.get(user)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
        value = build(user)
        if value is not None:
            cache[user] = (fingerprint, value)
        return value


async def _offloaded_index(cache: dict, lock: threading.Lock, user: str, build):
    """Same index, built off the event loop and behind the offload semaphore."""
    fingerprint = _data_fingerprint(user)
    cached = cache.get(user)
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    async with _PUBLIC_OFFLOAD_SEMAPHORE:
        cached = cache.get(user)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
        return await asyncio.to_thread(_fingerprint_index, cache, lock, user, build)


_FINDING_ID_INDEX_CACHE: dict[str, tuple[float, dict]] = {}
_FINDING_ID_INDEX_LOCK = threading.Lock()


def _finding_id_index_impl(user: str) -> dict | None:
    """Every finding id the corpus holds, plus the highest one.

    One indexed scan of the id column. Returns None on any doubt (no database,
    no table, sqlite error) so the caller falls through to the real query
    instead of inventing a 404.
    """
    conn = get_memory_db(user)
    if conn is None:
        return None
    try:
        if not _table_exists(conn, "findings"):
            return None
        ids = {int(row[0]) for row in conn.execute("SELECT id FROM findings")}
    except sqlite3.Error as exc:
        logger.warning("finding id index unavailable for %s: %s", user, exc)
        return None
    finally:
        conn.close()
    return {"ids": ids, "max_id": max(ids) if ids else 0}


async def _finding_is_missing(user: str, finding_id: int) -> bool:
    """Answer "no such finding" without paying for the finding page.

    A dead /f/ link used to cost what a live one costs. _finding_impl walks the
    related-paths graph before it can report the miss, and it queues on the
    shared offload semaphore to do it, so a bad id behind a crawl burst waited
    minutes and the site's 10s abort turned it into a 500 instead of a 404.

    The id set is built once per content change. Ids above the highest one it
    saw are treated as present: findings are appended with rising ids, and a
    stale index must never 404 a finding that was just written.
    """
    if finding_id <= 0:
        return True
    index = await _offloaded_index(
        _FINDING_ID_INDEX_CACHE, _FINDING_ID_INDEX_LOCK, user, _finding_id_index_impl
    )
    if not index:
        return False
    if finding_id > int(index["max_id"]):
        return False
    return finding_id not in index["ids"]


# ── Related-graph index ──────────────────────────────────────────────────
#
# A cold /api/findings/{id} measured 2,118 sqlite statements on the 22k-finding
# mirror (2026-08-26): get_related_paths_for_finding in orchestrator/site_graph.py
# re-reads entity_graph, kg_edges and findings_embeddings for each of ~300
# candidate findings, per request, plus four sqlite_master probes each. Every
# statement is a round trip against the network-backed Fly volume, which is how
# a page that computes in 83ms locally hangs past 30s in production. Semantic
# mode ran only 2 queries but 1.07s of python, deserializing all 22,167
# embeddings and building 22,166 public dicts per request. Both re-derive
# corpus-constant data, so it moves into one index, built once per content
# change on the _entity_issue_index recipe: module-level dict keyed on the data
# fingerprint, single-flight under its own lock, immune to the
# _PUBLIC_RESPONSE_CACHE wholesale clear.

_RELATED_GRAPH_INDEX_CACHE: dict[str, tuple[float, dict]] = {}
_RELATED_GRAPH_INDEX_LOCK = threading.Lock()

# The walk considers the 300 most recent findings as candidates (LIMIT 300 in
# site_graph). Precomputing python-float embedding lists for one extra row
# covers every candidate set the walk can select, whichever source is excluded.
_RELATED_CANDIDATE_WINDOW = 301


def _related_graph_index_impl(user: str) -> dict | None:
    """Everything the related-paths walk re-derives per candidate, built once.

    Three bulk scans replace the per-request storm:

    - entities: finding id -> the exact list _entities_for_finding returns.
      The bulk scans run in primary-key order, which is the same within-finding
      row order the per-id queries produce (the finding_id indexes list rowids
      ascending per key), and the slug dedupe uses the same dict-insertion
      logic, entity_graph rows before kg rows, so each list is value-identical
      to the per-id result. Ref dicts are pooled by (name, kind) to keep
      resident size down; the model copies them per call.
    - emb_ids, emb_matrix: every stored embedding as one float32 matrix, rows
      in ascending finding id order. np.frombuffer yields bit-identical float32
      values to np.array(_deserialize_f32(blob), dtype=np.float32), so per-pair
      np.dot scores match the full scan exactly.
    - emb_lists: python-float lists for the candidate window. site_graph's
      _dot_similarity runs python-double math over lists, and float32 tolist()
      widening is exact, so dots over these come out bit-identical too.

    Resident size on the 22k mirror, deep-measured: 34.0MB matrix + 10.5MB
    entity refs + 3.7MB candidate lists + 0.2MB ids, 48MB total. Returns None
    on any doubt (no database, sqlite error) so callers fall back to the
    unindexed walk and a transient error is not pinned until the next publish.
    """
    conn = get_memory_db(user)
    if conn is None:
        return None
    try:
        by_finding: dict[int, dict[str, dict]] = {}
        ref_pool: dict[tuple, dict] = {}

        def _pooled_ref(name, kind) -> dict:
            key = (name, kind)
            ref = ref_pool.get(key)
            if ref is None:
                ref = _graph_entity_ref(name, kind)
                ref_pool[key] = ref
            return ref

        if _table_exists(conn, "entity_graph"):
            rows = conn.execute(
                """
                SELECT finding_id, entity_a, entity_a_type, entity_b, entity_b_type
                FROM entity_graph
                WHERE finding_id IS NOT NULL
                ORDER BY id
                """
            )
            for row in rows:
                per = by_finding.setdefault(int(row["finding_id"]), {})
                for name_key, type_key in (
                    ("entity_a", "entity_a_type"),
                    ("entity_b", "entity_b_type"),
                ):
                    ref = _pooled_ref(row[name_key], row[type_key] or "unknown")
                    per[ref["slug"]] = ref
        if _table_exists(conn, "kg_edges") and _table_exists(conn, "kg_entities"):
            rows = conn.execute(
                """
                SELECT edge.finding_id AS finding_id,
                       subject.canonical_name AS subject_name,
                       subject.entity_type AS subject_type,
                       object.canonical_name AS object_name,
                       object.entity_type AS object_type
                FROM kg_edges edge
                JOIN kg_entities subject ON subject.id = edge.subject_id
                JOIN kg_entities object ON object.id = edge.object_id
                WHERE edge.finding_id IS NOT NULL
                ORDER BY edge.id
                """
            )
            for row in rows:
                per = by_finding.setdefault(int(row["finding_id"]), {})
                for name_key, type_key in (
                    ("subject_name", "subject_type"),
                    ("object_name", "object_type"),
                ):
                    ref = _pooled_ref(row[name_key], row[type_key] or "unknown")
                    per[ref["slug"]] = ref
        entities = {
            finding_id: list(per.values()) for finding_id, per in by_finding.items()
        }

        emb_ids = np.empty(0, dtype=np.int64)
        emb_matrix = np.empty((0, 0), dtype=np.float32)
        emb_lists: dict[int, list[float]] = {}
        if _table_exists(conn, "findings") and _table_exists(conn, "findings_embeddings"):
            # One dimension per corpus. A blob of another size cannot join the
            # matrix; the full scan would have crashed on it (semantic) or
            # scored it 0.0 (blended), so absent is the safe reading. A length
            # pass runs first so the matrix can be preallocated and filled row
            # by row, each blob dropped as it lands; holding every blob plus a
            # b"".join copy doubled the build's peak RSS on the 22k mirror.
            size_counts: dict[int, int] = {}
            for row in conn.execute(
                """
                SELECT length(e.embedding) AS nbytes
                FROM findings f
                JOIN findings_embeddings e ON e.finding_id = f.id
                WHERE e.embedding IS NOT NULL AND length(e.embedding) > 0
                """
            ):
                nbytes = int(row["nbytes"])
                size_counts[nbytes] = size_counts.get(nbytes, 0) + 1
            if len(size_counts) > 1:
                logger.warning(
                    "mixed embedding dimensions for %s (bytes -> rows: %s); "
                    "only the majority dimension joins the semantic matrix, "
                    "the rest score as absent",
                    user,
                    dict(sorted(size_counts.items())),
                )
            dim_bytes = 0
            if size_counts:
                dim_bytes = max(size_counts.items(), key=lambda item: item[1])[0]
            if dim_bytes and dim_bytes % 4 == 0:
                capacity = size_counts[dim_bytes]
                matrix = np.empty((capacity, dim_bytes // 4), dtype=np.float32)
                ids: list[int] = []
                for row in conn.execute(
                    """
                    SELECT f.id AS finding_id, e.embedding AS embedding
                    FROM findings f
                    JOIN findings_embeddings e ON e.finding_id = f.id
                    ORDER BY f.id
                    """
                ):
                    blob = row["embedding"]
                    if not blob or len(blob) != dim_bytes:
                        continue
                    if len(ids) == capacity:
                        # The table grew between the two scans. The fingerprint
                        # has moved with it, so the next request rebuilds and
                        # picks up the tail; this build matches one taken a
                        # moment earlier.
                        break
                    matrix[len(ids)] = np.frombuffer(blob, dtype=np.float32)
                    ids.append(int(row["finding_id"]))
                if len(ids) < capacity:
                    matrix = matrix[: len(ids)].copy()
                emb_ids = np.array(ids, dtype=np.int64)
                emb_matrix = matrix

        if len(emb_ids) and _table_exists(conn, "findings"):
            recent = conn.execute(
                """
                SELECT id FROM findings
                ORDER BY run_date DESC, created_at DESC
                LIMIT ?
                """,
                (_RELATED_CANDIDATE_WINDOW,),
            ).fetchall()
            for row in recent:
                finding_id = int(row["id"])
                position = int(np.searchsorted(emb_ids, finding_id))
                if position < len(emb_ids) and int(emb_ids[position]) == finding_id:
                    emb_lists[finding_id] = emb_matrix[position].tolist()
    except sqlite3.Error as exc:
        logger.warning("related graph index unavailable for %s: %s", user, exc)
        return None
    finally:
        conn.close()
    return {
        "entities": entities,
        "emb_ids": emb_ids,
        "emb_matrix": emb_matrix,
        "emb_lists": emb_lists,
    }


def _related_graph_index(user: str) -> dict | None:
    """The shared index, single-flight per content change. Blocking; every
    caller is already inside a worker thread, and dashboard/warmup.py builds
    it once at boot right after the entity index."""
    return _fingerprint_index(
        _RELATED_GRAPH_INDEX_CACHE,
        _RELATED_GRAPH_INDEX_LOCK,
        user,
        _related_graph_index_impl,
    )


def _related_index_embedding_row(index: dict, finding_id: int) -> int | None:
    ids = index["emb_ids"]
    if not len(ids):
        return None
    position = int(np.searchsorted(ids, finding_id))
    if position >= len(ids) or int(ids[position]) != finding_id:
        return None
    return position


class _IndexedCorpusGraphModel(CorpusGraphReadModel):
    """The corpus read model with its per-finding lookups served from the index.

    get_finding and get_related_paths_for_finding run unchanged in the parent,
    so the connector logic cannot drift from the unindexed walk; only the two
    data accessors they call per candidate are overridden. Each call returns
    fresh containers, matching the per-call dicts the parent builds from rows,
    so nothing downstream can poison the shared index.
    """

    def __init__(self, conn: sqlite3.Connection, related_index: dict):
        super().__init__(conn)
        self._related_index = related_index

    def _entities_for_finding(self, finding_id: int) -> list[dict]:
        refs = self._related_index["entities"].get(int(finding_id))
        if not refs:
            return []
        return [ref.copy() for ref in refs]

    def _embedding_for_finding(self, finding_id: int) -> list[float]:
        index = self._related_index
        cached = index["emb_lists"].get(int(finding_id))
        if cached is not None:
            return list(cached)
        row = _related_index_embedding_row(index, int(finding_id))
        if row is None:
            return []
        return index["emb_matrix"][row].tolist()


def _open_related_graph_model(
    user: str,
) -> tuple[sqlite3.Connection, CorpusGraphReadModel, dict | None] | None:
    """A connection, a read model, and the index when it is available.

    Only the finding and related handlers use this. When the index build
    fails the plain per-request model answers instead, slower but whole.
    """
    conn = get_memory_db(user)
    if conn is None:
        return None
    index = _related_graph_index(user)
    if index is None:
        return conn, CorpusGraphReadModel(conn), None
    return conn, _IndexedCorpusGraphModel(conn, index), index


def _finding_impl(finding_id: int, user: str) -> dict | None:
    opened = _open_related_graph_model(user)
    if opened is None:
        return None
    conn, model, _index = opened
    try:
        graph_finding = model.get_finding(finding_id)
        if graph_finding is not None:
            related = model.get_related_paths_for_finding(finding_id, limit=5)
            graph_finding["related_paths"] = related["items"] if related else []
            return graph_finding

        row = conn.execute(
            """
            SELECT id, run_date, agent, title, summary, importance, category,
                   source_url, source_name, created_at
            FROM findings
            WHERE id = ?
            """,
            (finding_id,),
        ).fetchone()
        if row is None:
            return None
        return _public_finding(row)
    finally:
        conn.close()


@router.get("/api/finding/{finding_id}")
async def get_finding(
    finding_id: int,
    user: str = Query("ramsay"),
):
    """Public: one finding by ID with whitelisted fields only."""
    if finding_id <= 0:
        # Positive ints only before an id can shape a cache path.
        # normalize_slug("-5") strips to "5" and would alias another
        # finding's disk entry.
        return _finding_not_found()
    if await _finding_is_missing(user, finding_id):
        return _finding_not_found()
    value = await _cached_offload(
        ("finding", user, finding_id),
        user,
        lambda: _finding_impl(finding_id, user),
        # Restart-durable: keyed by the data fingerprint plus the id, so a
        # rebooted process reads the file back instead of replaying the walk.
        disk_kind="findings",
        disk_slug=str(finding_id),
        disk_extra=f"id={finding_id}",
    )
    if value is None:
        return _finding_not_found()
    return value


@router.get("/api/findings/{finding_id}")
async def get_finding_detail(
    finding_id: int,
    user: str = Query("ramsay"),
):
    """Public: first-class finding page data with graph links."""
    return await get_finding(finding_id=finding_id, user=user)


@router.get("/api/related/{finding_id}")
async def get_related_findings(
    finding_id: int,
    mode: str = Query("semantic"),
    limit: int = Query(10, ge=0, le=50),
    user: str = Query("ramsay"),
):
    """Public: source finding's related findings over stored embeddings."""
    if mode not in {"semantic", "blended"}:
        return JSONResponse(status_code=400, content={"error": "Unsupported related mode"})
    if finding_id <= 0:
        # Same positive-int gate as get_finding, ahead of any cache path.
        return _finding_not_found()
    if await _finding_is_missing(user, finding_id):
        return _finding_not_found()
    value = await _cached_offload(
        ("related", user, finding_id, mode, limit),
        user,
        lambda: _related_findings_impl(finding_id, mode, limit, user),
        # Restart-durable: fingerprint plus id plus mode plus limit. Mode and
        # limit are in the filename too, so combinations never share a file.
        disk_kind="related",
        disk_slug=f"{finding_id}-{mode}-{limit}",
        disk_extra=f"id={finding_id}:mode={mode}:limit={limit}",
    )
    if value is None:
        return _finding_not_found()
    return value


def _related_findings_impl(finding_id: int, mode: str, limit: int, user: str) -> dict | None:
    opened = _open_related_graph_model(user)
    if opened is None:
        return None

    conn, model, index = opened
    try:
        if mode == "blended":
            return model.get_related_paths_for_finding(finding_id, limit=limit)
        if index is None:
            return _related_semantic_scan(conn, finding_id, limit)
        return _related_semantic_from_index(conn, index, finding_id, limit)
    finally:
        conn.close()


def _related_semantic_from_index(
    conn: sqlite3.Connection, index: dict, finding_id: int, limit: int
) -> dict | None:
    """mode=semantic over the shared embedding matrix.

    Same per-pair float32 np.dot as the full scan, over bit-identical vectors,
    so every score matches. Only the winning ids are then fetched and shaped;
    the full scan built a public dict for all 22,166 non-source findings per
    request, which was 0.87s of its 1.07s (regex redaction over every title
    and summary in the corpus). A source whose stored dimension does not match
    the corpus matrix scores nothing and returns the empty payload; the full
    scan raised on that same broken row.
    """
    source = conn.execute(
        """
        SELECT f.id, f.title, e.embedding
        FROM findings f
        LEFT JOIN findings_embeddings e ON e.finding_id = f.id
        WHERE f.id = ?
        """,
        (finding_id,),
    ).fetchone()
    if source is None:
        return None
    if source["embedding"] is None or limit == 0:
        return {
            "kind": "related",
            "finding_id": finding_id,
            "mode": "semantic",
            "items": [],
            "total": 0,
        }

    source_vec = np.array(_deserialize_f32(source["embedding"]), dtype=np.float32)
    emb_ids = index["emb_ids"]
    emb_matrix = index["emb_matrix"]
    scored: list[tuple[float, int]] = []
    if emb_matrix.shape[0] and emb_matrix.shape[1] == source_vec.shape[0]:
        for row in range(emb_matrix.shape[0]):
            candidate_id = int(emb_ids[row])
            if candidate_id == finding_id:
                continue
            score = float(np.dot(source_vec, emb_matrix[row]))
            scored.append((round(max(0.0, score), 4), candidate_id))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    top = scored[:limit]

    items: list[dict] = []
    if top:
        placeholders = ",".join("?" for _ in top)
        rows = conn.execute(
            f"""
            SELECT id, run_date, agent, title, summary, importance, category,
                   source_url, source_name, created_at
            FROM findings
            WHERE id IN ({placeholders})
            """,
            [candidate_id for _, candidate_id in top],
        ).fetchall()
        by_id = {int(row["id"]): row for row in rows}
        for rounded, candidate_id in top:
            row = by_id.get(candidate_id)
            if row is None:
                continue
            public = _public_finding(row)
            public.update({
                "score": rounded,
                "similarity": rounded,
                "mode": "semantic",
                "relationship": "semantic_similarity",
                "reason": "Embedding similarity over stored MindPattern findings.",
                "target_url": f"/f/{public['id']}",
            })
            items.append(public)
    return {
        "kind": "related",
        "finding_id": finding_id,
        "mode": "semantic",
        "items": items,
        "total": len(items),
    }


def _related_semantic_scan(
    conn: sqlite3.Connection, finding_id: int, limit: int
) -> dict | None:
    """The pre-index semantic path, kept verbatim.

    Serves two jobs: the fallback when the index build fails, and the
    byte-identity reference tests compare the indexed path against.
    """
    source = conn.execute(
        """
        SELECT f.id, f.title, e.embedding
        FROM findings f
        LEFT JOIN findings_embeddings e ON e.finding_id = f.id
        WHERE f.id = ?
        """,
        (finding_id,),
    ).fetchone()
    if source is None:
        return None
    if source["embedding"] is None or limit == 0:
        return {
            "kind": "related",
            "finding_id": finding_id,
            "mode": "semantic",
            "items": [],
            "total": 0,
        }

    source_vec = np.array(_deserialize_f32(source["embedding"]), dtype=np.float32)
    rows = conn.execute(
        """
        SELECT f.id, f.run_date, f.agent, f.title, f.summary, f.importance,
               f.category, f.source_url, f.source_name, f.created_at, e.embedding
        FROM findings f
        JOIN findings_embeddings e ON e.finding_id = f.id
        WHERE f.id != ?
        """,
        (finding_id,),
    ).fetchall()

    scored = []
    for row in rows:
        emb = np.array(_deserialize_f32(row["embedding"]), dtype=np.float32)
        score = float(np.dot(source_vec, emb))
        public = _public_finding(row)
        public.update({
            "score": round(max(0.0, score), 4),
            "similarity": round(max(0.0, score), 4),
            "mode": "semantic",
            "relationship": "semantic_similarity",
            "reason": "Embedding similarity over stored MindPattern findings.",
            "target_url": f"/f/{public['id']}",
        })
        scored.append(public)

    scored.sort(key=lambda item: (-item["score"], item["id"]))
    items = scored[:limit]
    return {
        "kind": "related",
        "finding_id": finding_id,
        "mode": "semantic",
        "items": items,
        "total": len(items),
    }


def _entities_missing_payload(limit: int, offset: int) -> dict:
    return {
        "kind": "entities",
        "status": "missing",
        "items": [],
        "total": 0,
        "limit": limit,
        "offset": offset,
        "has_more": False,
        "graph_sources": [],
        "degraded_reasons": ["missing memory database"],
    }


_ENTITY_LIST_INDEX_CACHE: dict[str, tuple[float, dict]] = {}
_ENTITY_LIST_INDEX_LOCK = threading.Lock()


def _entity_list_index_impl(user: str) -> dict | None:
    """Every corpus entity, ranked, in one pass.

    CorpusGraphReadModel.list_entities ranks the whole corpus before it
    paginates: a LIKE over 13k kg_entities plus a UNION ALL + GROUP BY over
    5.8k entity_graph rows, then a Python sort of ~19k dicts. Paging cost that
    per page and it ran on the event loop, so /api/entities measured 22.4s live
    and stalled /healthz with it. Rank once, slice in memory.
    """
    opened = _open_graph_model(user)
    if opened is None:
        return None
    conn, model = opened
    try:
        # A limit large enough that the model's own items[offset:offset+limit]
        # is the whole ranked list. Paging happens here instead.
        index = model.list_entities(q="", limit=1_000_000, offset=0)
    finally:
        conn.close()
    return index


def _entities_page_impl(user: str, q: str, limit: int, offset: int) -> dict:
    """One page of the ranked entity list. Blocking; call in a thread.

    The filter runs here rather than after the await: matching `q` against all
    19,092 ranked items is a Python loop, and running it on the event loop was
    the thing this endpoint was moved off the loop to avoid.
    """
    index = _fingerprint_index(
        _ENTITY_LIST_INDEX_CACHE, _ENTITY_LIST_INDEX_LOCK, user, _entity_list_index_impl
    )
    if index is None:
        return _entities_missing_payload(limit, offset)

    items = index.get("items") or []
    if q:
        # Same predicate as CorpusGraphReadModel.list_entities: the name has to
        # contain the raw query AND the slug has to contain the slugified one.
        needle = q.lower()
        query_slug = _safe_entity_slug(q)
        items = [
            item
            for item in items
            if needle in str(item.get("name") or "").lower()
            and query_slug in str(item.get("slug") or "")
        ]

    total = len(items)
    return {
        "kind": "entities",
        "status": index.get("status", "ready"),
        "items": items[offset: offset + limit],
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + limit < total,
        "graph_sources": index.get("graph_sources", []),
        "degraded_reasons": index.get("degraded_reasons", []),
    }


@router.get("/api/entities")
async def list_entities(
    q: str = Query(""),
    limit: int = Query(50, ge=0, le=200),
    offset: int = Query(0, ge=0),
    user: str = Query("ramsay"),
):
    """Public: paginated corpus entity index for dynamic entity pages."""
    # The page response is small and cheap to rebuild, so it can live in the
    # evictable response cache. The ranked index behind it cannot, and does not.
    return await _cached_offload(
        ("entities", user, q, limit, offset),
        user,
        lambda: _entities_page_impl(user, q, limit, offset),
    )


@router.get("/api/feed")
async def get_feed(
    limit: int = Query(50, ge=0, le=200),
    offset: int = Query(0, ge=0),
    since: str = Query(None),
    date: str = Query(None),
    user: str = Query("ramsay"),
):
    """Public: forward-compatible Wire feed wrapper over public findings."""
    conn = get_memory_db(user)
    if conn is None:
        return {
            "kind": "feed",
            "items": [],
            "total": 0,
            "limit": limit,
            "offset": offset,
        }

    try:
        where_clauses: list[str] = []
        params: list = []
        date_val = _valid_date(date)
        since_val = _valid_date(since)
        if date_val:
            where_clauses.append("run_date = ?")
            params.append(date_val)
        elif since_val:
            where_clauses.append("run_date >= ?")
            params.append(since_val)
        where_sql = " AND ".join(where_clauses) if where_clauses else "1=1"
        total = conn.execute(
            f"SELECT COUNT(*) FROM findings WHERE {where_sql}",
            params,
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT id, run_date, agent, title, summary, importance, category,
                   source_url, source_name, created_at
            FROM findings
            WHERE {where_sql}
            ORDER BY run_date DESC, created_at DESC
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
        items = []
        for idx, row in enumerate(rows, start=offset + 1):
            item = _public_finding(row)
            item.update({
                "rank": idx,
                "target_type": "finding",
                "target_id": str(item["id"]),
                "target_url": f"/f/{item['id']}",
                "confidence": "source-backed",
            })
            items.append(item)
        return {
            "kind": "feed",
            "items": items,
            "total": int(total),
            "limit": limit,
            "offset": offset,
        }
    finally:
        conn.close()


@router.get("/api/sources")
async def get_sources(
    limit: int = Query(30, le=500),
    offset: int = Query(0, ge=0),
    since: str = Query(None),
    user: str = Query("ramsay"),
):
    """Public: top sources by quality, paginated."""
    conn = get_memory_db(user)
    if conn is None:
        return []

    try:
        where_clauses: list[str] = []
        params: list = []

        since_val = _valid_date(since)
        if since_val:
            where_clauses.append("last_seen >= ?")
            params.append(since_val)

        where_sql = " AND ".join(where_clauses) if where_clauses else "1=1"

        count_row = conn.execute(
            f"SELECT COUNT(*) FROM sources WHERE {where_sql}", params
        ).fetchone()
        total = count_row[0]

        query = f"""
            SELECT id, url_domain, display_name, hit_count, high_value_count,
                   last_seen, created_at
            FROM sources
            WHERE {where_sql}
            ORDER BY high_value_count DESC, hit_count DESC
            LIMIT ? OFFSET ?
        """
        rows = conn.execute(query, params + [limit, offset]).fetchall()
        items = [dict(r) for r in rows]

        return items
    finally:
        conn.close()


@router.get("/api/sources/{domain}")
async def get_source_detail(
    domain: str,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: str = Query("ramsay"),
):
    """Public: one source-domain page with linked findings and entities."""
    value = await _cached_offload(
        ("source", user, domain, limit, offset),
        user,
        lambda: _source_detail_impl(domain, limit, offset, user),
    )
    if value is None:
        return JSONResponse(status_code=404, content={"error": "Source not found"})
    return value


def _source_detail_impl(domain: str, limit: int, offset: int, user: str) -> dict | None:
    opened = _open_graph_model(user)
    if opened is None:
        return None
    conn, model = opened
    try:
        source = model.get_source(domain, limit=limit, offset=offset)
        if source.get("status") == "missing":
            return None
        return source
    finally:
        conn.close()


@router.get("/api/patterns")
async def get_patterns(
    min_count: int = Query(1),
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
    since: str = Query(None),
    user: str = Query("ramsay"),
):
    """Public: recurring patterns, paginated."""
    conn = get_memory_db(user)
    if conn is None:
        return []

    try:
        where_clauses: list[str] = ["recurrence_count >= ?"]
        params: list = [min_count]

        since_val = _valid_date(since)
        if since_val:
            where_clauses.append("last_seen >= ?")
            params.append(since_val)

        where_sql = " AND ".join(where_clauses)

        count_row = conn.execute(
            f"SELECT COUNT(*) FROM patterns WHERE {where_sql}", params
        ).fetchone()
        total = count_row[0]

        query = f"""
            SELECT id, run_date, theme, description, recurrence_count,
                   first_seen, last_seen, created_at
            FROM patterns
            WHERE {where_sql}
            ORDER BY recurrence_count DESC, last_seen DESC
            LIMIT ? OFFSET ?
        """
        rows = conn.execute(query, params + [limit, offset]).fetchall()
        items = [
            _strip_pii_dict(dict(r), ["theme", "description"])
            for r in rows
        ]

        return items
    finally:
        conn.close()


@router.get("/api/skills")
async def get_skills(
    limit: int = Query(100, le=200),
    offset: int = Query(0, ge=0),
    domain: str = Query(None),
    since: str = Query(None),
    user: str = Query("ramsay"),
):
    """Public: skills by domain, paginated."""
    conn = get_memory_db(user)
    if conn is None:
        return []

    try:
        where_clauses: list[str] = []
        params: list = []

        if domain:
            where_clauses.append("domain = ?")
            params.append(domain)

        since_val = _valid_date(since)
        if since_val:
            where_clauses.append("run_date >= ?")
            params.append(since_val)

        where_sql = " AND ".join(where_clauses) if where_clauses else "1=1"

        count_row = conn.execute(
            f"SELECT COUNT(*) FROM skills WHERE {where_sql}", params
        ).fetchone()
        total = count_row[0]

        query = f"""
            SELECT id, run_date, domain, title, description, steps,
                   difficulty, source_url, source_name, created_at
            FROM skills
            WHERE {where_sql}
            ORDER BY run_date DESC, created_at DESC
            LIMIT ? OFFSET ?
        """
        rows = conn.execute(query, params + [limit, offset]).fetchall()
        items = [
            _strip_pii_dict(dict(r), ["title", "description", "steps"])
            for r in rows
        ]

        return items
    finally:
        conn.close()


@router.get("/api/stats")
async def get_stats(user: str = Query("ramsay")):
    """Public: aggregate statistics. Returns v2-compatible flat format
    (findings/sources/patterns/skills as integers, by_agent, by_date)
    so the Vercel frontend can render charts."""
    return await _cached_offload(("stats", user), user, lambda: _stats_impl(user))


def _stats_impl(user: str) -> dict:
    conn = get_memory_db(user)
    if conn is None:
        return {
            "findings": 0, "sources": 0, "patterns": 0, "skills": 0,
            "by_agent": {}, "by_date": {},
        }

    try:
        # Counts
        findings_total = conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0]
        sources_total = conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0]
        patterns_total = conn.execute("SELECT COUNT(*) FROM patterns").fetchone()[0]
        skills_total = conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0]

        # by_agent breakdown
        by_agent_rows = conn.execute(
            "SELECT agent, COUNT(*) as c FROM findings GROUP BY agent ORDER BY c DESC"
        ).fetchall()
        by_agent = {r["agent"]: r["c"] for r in by_agent_rows}

        # by_date breakdown
        by_date_rows = conn.execute(
            "SELECT run_date, COUNT(*) as c FROM findings GROUP BY run_date ORDER BY run_date DESC"
        ).fetchall()
        by_date = {r["run_date"]: r["c"] for r in by_date_rows}

        return {
            "findings": findings_total,
            "sources": sources_total,
            "patterns": patterns_total,
            "skills": skills_total,
            "by_agent": by_agent,
            "by_date": by_date,
        }
    finally:
        conn.close()


@router.get("/api/search")
async def search_findings(
    q: str = Query(""),
    limit: int = Query(20, le=100),
    user: str = Query("ramsay"),
):
    """Public: semantic search over findings using embeddings."""
    if not q:
        return []
    return await _cached_offload(
        ("search", user, q, limit), user, lambda: _search_findings_impl(q, limit, user)
    )


def _search_findings_impl(q: str, limit: int, user: str) -> list:
    conn = get_memory_db(user)
    if conn is None:
        return []

    try:
        rows = conn.execute(
            """SELECT f.id, f.run_date, f.agent, f.title, f.summary, f.importance,
                      f.source_url, f.source_name, e.embedding
               FROM findings f JOIN findings_embeddings e ON e.finding_id = f.id"""
        ).fetchall()

        if not rows:
            return []

        query_vec = np.array(_embed_text(q), dtype=np.float32)
        results = []
        for r in rows:
            emb = np.array(_deserialize_f32(r["embedding"]), dtype=np.float32)
            sim = float(np.dot(query_vec, emb))
            results.append({
                "id": r["id"], "run_date": r["run_date"], "agent": r["agent"],
                "title": r["title"], "summary": r["summary"],
                "importance": r["importance"], "source_url": r["source_url"],
                "source_name": r["source_name"], "similarity": round(max(0, sim), 3),
            })

        results.sort(key=lambda x: -x["similarity"])
        return results[:limit]
    finally:
        conn.close()


@router.get("/api/narrative-arcs")
async def get_narrative_arcs(
    date: str = Query(None),
    user: str = Query("ramsay"),
    limit: int = Query(20, ge=0, le=100),
):
    """Public: source-backed narrative arcs for a run date. No raw PII."""
    date_val = _valid_run_date(date)
    user_val = _safe_user(user)
    if date_val is None or user_val is None:
        return []

    try:
        arcs = load_narrative_arcs(
            date=date_val,
            user=user_val,
            reports_root=REPORTS_DIR,
            limit=limit,
        )
    except (ValueError, OSError, json.JSONDecodeError):
        return []

    return [_public_narrative_arc(arc) for arc in arcs]


@router.get("/api/narrative-arcs/{arc_id}")
async def get_narrative_arc(
    arc_id: str,
    date: str = Query(None),
    user: str = Query("ramsay"),
):
    """Public: one source-backed narrative arc by ID. No raw PII."""
    arc_id_val = _safe_arc_id(arc_id)
    date_val = _valid_run_date(date)
    user_val = _safe_user(user)
    if arc_id_val is None or date_val is None or user_val is None:
        return None

    try:
        arcs = load_narrative_arcs(
            date=date_val,
            user=user_val,
            reports_root=REPORTS_DIR,
        )
    except (ValueError, OSError, json.JSONDecodeError):
        return None

    for arc in arcs:
        if arc.get("id") == arc_id_val:
            return _public_narrative_arc(arc)
    return None


@router.get("/api/audio-briefings")
async def list_audio_briefings(
    user: str = Query("ramsay"),
    limit: int = Query(30, ge=0, le=100),
):
    """Public: list generated audio briefings. No private paths or raw files."""
    user_val = _safe_user(user)
    if user_val is None:
        return []
    audio_dir = (REPORTS_DIR / user_val / "audio").resolve()
    try:
        audio_dir.relative_to(REPORTS_DIR.resolve())
    except ValueError:
        return []
    if not audio_dir.exists():
        return []

    items = []
    for metadata_file in sorted(audio_dir.glob("*.json"), reverse=True):
        if metadata_file.name.endswith(".provenance.json"):
            continue
        date_val = _valid_run_date(metadata_file.stem)
        if date_val is None:
            continue
        metadata, paths = _load_audio_metadata(date_val, user_val)
        if metadata is None or paths is None:
            continue
        items.append(_public_audio_metadata(metadata, user=user_val, paths=paths))
        if len(items) >= limit:
            break
    return items


@router.get("/api/audio-briefings/{date}")
async def get_audio_briefing(date: str, user: str = Query("ramsay")):
    """Public: get one audio briefing metadata record by date."""
    metadata, paths = _load_audio_metadata(date, user)
    if metadata is None or paths is None:
        return _audio_not_found()
    return _public_audio_metadata(metadata, user=user, paths=paths)


@router.get("/api/audio-briefings/{date}/file")
async def get_audio_briefing_file(date: str, user: str = Query("ramsay")):
    """Public: stream a known MP3 artifact for a valid date/user only."""
    metadata, paths = _load_audio_metadata(date, user)
    if metadata is None or paths is None:
        return _audio_not_found()
    public = _public_audio_metadata(metadata, user=user, paths=paths)
    if not public["has_audio_file"] or not paths["audio"].exists():
        return _audio_not_found()
    return FileResponse(
        paths["audio"],
        media_type="audio/mpeg",
        filename=paths["audio"].name,
    )


@router.get("/api/audio-briefings/{date}/transcript")
async def get_audio_briefing_transcript(date: str, user: str = Query("ramsay")):
    """Public: return a known audio transcript for a valid date/user only."""
    metadata, paths = _load_audio_metadata(date, user)
    if metadata is None or paths is None or not paths["transcript"].exists():
        return _audio_not_found()
    return PlainTextResponse(
        paths["transcript"].read_text(errors="replace"),
        media_type="text/plain",
    )


@router.get("/api/skills/search")
async def search_skills(
    q: str = Query(""),
    limit: int = Query(20, le=100),
    user: str = Query("ramsay"),
):
    """Public: semantic search over skills using embeddings."""
    if not q:
        return []
    return await _cached_offload(
        ("skills-search", user, q, limit), user, lambda: _search_skills_impl(q, limit, user)
    )


def _search_skills_impl(q: str, limit: int, user: str) -> list:
    conn = get_memory_db(user)
    if conn is None:
        return []

    try:
        rows = conn.execute(
            """SELECT s.id, s.run_date, s.domain, s.title, s.description, s.steps,
                      s.difficulty, s.source_url, s.source_name, e.embedding
               FROM skills s JOIN skills_embeddings e ON e.skill_id = s.id"""
        ).fetchall()

        if not rows:
            return []

        query_vec = np.array(_embed_text(q), dtype=np.float32)
        results = []
        for r in rows:
            emb = np.array(_deserialize_f32(r["embedding"]), dtype=np.float32)
            sim = float(np.dot(query_vec, emb))
            results.append({
                "id": r["id"], "run_date": r["run_date"], "domain": r["domain"],
                "title": r["title"], "description": r["description"],
                "steps": r["steps"], "difficulty": r["difficulty"],
                "source_url": r["source_url"], "source_name": r["source_name"],
                "similarity": round(max(0, sim), 3),
            })

        results.sort(key=lambda x: -x["similarity"])
        return results[:limit]
    finally:
        conn.close()


@router.get("/api/health")
async def get_health(user: str = Query("ramsay")):
    """Public: pipeline and agent health data."""
    conn = get_memory_db(user)
    result = {
        "pipeline_runs": [],
        "agent_stats": [],
        "recent_errors": [],
        "approval_summary": {"pending": 0, "decided": 0},
    }
    if conn is None:
        return result

    try:
        try:
            rows = conn.execute(
                """SELECT run_date, total_findings, unique_sources, high_value_count,
                          agent_utilization, overall_score
                   FROM run_quality ORDER BY run_date DESC LIMIT 30"""
            ).fetchall()
            result["pipeline_runs"] = [dict(r) for r in rows]
        except sqlite3.OperationalError:
            pass

        try:
            rows = conn.execute(
                """SELECT agent, note_type, COUNT(*) as count
                   FROM agent_notes GROUP BY agent, note_type
                   ORDER BY agent, count DESC"""
            ).fetchall()
            result["agent_stats"] = [dict(r) for r in rows]
        except sqlite3.OperationalError:
            pass

        try:
            rows = conn.execute(
                """SELECT run_date, agent, note_type, content, created_at
                   FROM agent_notes
                   WHERE note_type IN ('error', 'warning', 'skip_list')
                   ORDER BY created_at DESC LIMIT 20"""
            ).fetchall()
            result["recent_errors"] = [dict(r) for r in rows]
        except sqlite3.OperationalError:
            pass

        try:
            row = conn.execute(
                "SELECT COUNT(*) as c FROM approval_reviews WHERE status = 'pending'"
            ).fetchone()
            result["approval_summary"]["pending"] = row["c"] if row else 0
            row = conn.execute(
                "SELECT COUNT(*) as c FROM approval_reviews WHERE status != 'pending'"
            ).fetchone()
            result["approval_summary"]["decided"] = row["c"] if row else 0
        except sqlite3.OperationalError:
            pass

        return result
    finally:
        conn.close()


@router.get("/api/reports")
async def list_reports(user: str = Query("ramsay")):
    """Public: list available newsletter reports."""
    if _safe_user(user) is None:
        return []
    return await _cached_offload(("reports", user), user, lambda: _list_reports_impl(user))


def _list_reports_impl(user: str) -> list:
    reports_dir = REPORTS_DIR / user
    if not reports_dir.exists():
        return []

    by_date: dict[str, Path] = {}
    for f in sorted(reports_dir.glob("*.md"), reverse=True):
        name = f.stem
        # Extract date from filename (YYYY-MM-DD or YYYY-MM-DD-HHMMSS)
        date_match = re.match(r"(\d{4}-\d{2}-\d{2})", name)
        if not date_match:
            continue
        date_str = date_match.group(1)
        if any(token in f.name.lower() for token in ("debug", "stderr")):
            continue
        current = by_date.get(date_str)
        if current is None or _report_file_rank(f, date_str) < _report_file_rank(current, date_str):
            by_date[date_str] = f

    reports = []
    for date_str, path in sorted(by_date.items(), reverse=True):
        report = _report_metadata(path, date_str)
        if report is not None:
            reports.append(report)

    return reports


@router.get("/api/reports/search")
async def search_reports(
    q: str = Query(""),
    user: str = Query("ramsay"),
    limit: int = Query(10, le=50),
):
    """Public: search newsletter reports by text content."""
    if not q or _safe_user(user) is None:
        return []
    return await _cached_offload(
        ("reports-search", user, q, limit), user, lambda: _search_reports_impl(q, limit, user)
    )


def _search_reports_impl(q: str, limit: int, user: str) -> list:
    reports_dir = REPORTS_DIR / user
    if not reports_dir.exists():
        return []

    query_lower = q.lower()
    results = []
    for f in sorted(reports_dir.glob("*.md"), reverse=True):
        date_match = re.match(r"(\d{4}-\d{2}-\d{2})", f.stem)
        if not date_match:
            continue

        text = f.read_text(errors="replace")
        if query_lower not in text.lower():
            continue

        lines = text.strip().split("\n")
        title = lines[0].lstrip("# ").strip() if lines else f.stem

        # Find a matching snippet
        snippet = ""
        for line in lines:
            if query_lower in line.lower():
                snippet = line.strip()[:200]
                break

        results.append({
            "date": date_match.group(1),
            "filename": f.name,
            "title": title,
            "excerpt": snippet,
        })

        if len(results) >= limit:
            break

    return results


def _report_file_for_date(*, date: str, user: str) -> Path | None:
    if _valid_run_date(date) is None or _safe_user(user) is None:
        return None
    reports_dir = REPORTS_DIR / user
    if not reports_dir.exists():
        return None
    matches = [
        path
        for path in reports_dir.glob(f"{date}*.md")
        if not any(token in path.name.lower() for token in ("debug", "stderr"))
    ]
    if not matches:
        return None
    matches.sort(key=lambda path: _report_file_rank(path, date))
    target = matches[0]
    try:
        target.resolve().relative_to(reports_dir.resolve())
    except ValueError:
        return None
    return target


def _structured_issue_dates(*, user: str) -> list[str]:
    if _safe_user(user) is None:
        return []
    reports_dir = REPORTS_DIR / user
    if not reports_dir.exists():
        return []
    dates: set[str] = set()
    for path in reports_dir.glob("*.md"):
        if any(token in path.name.lower() for token in ("debug", "stderr")):
            continue
        match = re.search(r"(\d{4}-\d{2}-\d{2})", path.stem)
        if match and _valid_run_date(match.group(1)):
            dates.add(match.group(1))
    return sorted(dates, reverse=True)


_STRUCTURED_ISSUE_CACHE: dict[tuple[str, str], tuple[float, dict | None]] = {}


def _structured_issue_from_report_file(*, date: str, user: str) -> dict | None:
    """Parsed once per content change: entity pages walk every issue date, so
    uncached parsing meant one entity request re-parsed all ~157 report files.
    Consumers never mutate the parsed issue (enrichment copies)."""
    fingerprint = _data_fingerprint(user)
    cache_key = (user, date)
    cached = _STRUCTURED_ISSUE_CACHE.get(cache_key)
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    issue = _structured_issue_from_report_file_uncached(date=date, user=user)
    _STRUCTURED_ISSUE_CACHE[cache_key] = (fingerprint, issue)
    return issue


def _structured_issue_from_report_file_uncached(*, date: str, user: str) -> dict | None:
    target = _report_file_for_date(date=date, user=user)
    if target is None:
        return None

    text = _clean_report_markdown(target.read_text(errors="replace"))
    if not _is_public_report_content(text, min_bytes=_MIN_STRUCTURED_REPORT_BYTES):
        return None
    title = _report_title_from_content(content=text, date=date, fallback_name=target.stem)
    try:
        return build_structured_issue(
            date=validate_run_date(date),
            user=user,
            title=title,
            content=text,
        )
    except ValueError:
        return None


_PUBLISHED_REFS_INDEX_CACHE: dict[str, tuple[float, dict[str, list[dict]]]] = {}


def _published_story_refs_index(user: str) -> dict[str, list[dict]]:
    """date → published-story refs, built in ONE pass per content change.

    Every structured-issue request used to re-rglob and re-parse the whole
    site-stories tree (~376 JSONs) just to keep the stories for one date, so
    serving or warming N dates cost N full-tree scans."""
    fingerprint = _story_sources_fingerprint(user)
    cached = _PUBLISHED_REFS_INDEX_CACHE.get(user)
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    index: dict[str, list[dict]] = {}
    seen_by_date: dict[str, set[str]] = {}
    for path in _public_story_files(user):
        story = _load_public_story_file(path)
        if story is None:
            continue
        date = str(story.get("issue_date") or "")
        if not date:
            continue
        story_unit_id = str(
            story.get("story_unit_id")
            or story.get("provenance", {}).get("source_story_unit_id")
            or ""
        ).strip()
        seen = seen_by_date.setdefault(date, set())
        if not story_unit_id or story_unit_id in seen:
            continue
        seen.add(story_unit_id)
        index.setdefault(date, []).append(
            {
                "story_unit_id": story_unit_id,
                "slug": story["slug"],
                "title": story["title"],
                "target_url": story["target_url"],
                "confidence": story["confidence"],
                "source_domains": story.get("graph_connectors", {}).get("source_domains", []),
                "entity_ids": story.get("graph_connectors", {}).get("entity_ids", []),
            }
        )
    for refs in index.values():
        refs.sort(key=lambda item: item["story_unit_id"])
    _PUBLISHED_REFS_INDEX_CACHE[user] = (fingerprint, index)
    return index


def _published_story_refs_for_issue(*, date: str, user: str) -> list[dict]:
    return list(_published_story_refs_index(user).get(date, []))


def _enrich_issue_with_published_stories(*, issue: dict, user: str) -> dict:
    refs = _published_story_refs_for_issue(date=issue["date"], user=user)
    refs_by_story_unit = {ref["story_unit_id"]: ref for ref in refs}
    enriched = dict(issue)
    enriched["published_story_refs"] = refs
    enriched["story_units"] = [
        {
            **story,
            **(
                {"published_story": refs_by_story_unit[story["id"]]}
                if story.get("id") in refs_by_story_unit
                else {}
            ),
        }
        for story in issue.get("story_units", [])
    ]
    return enriched


@router.get("/api/warmup/status")
async def get_warmup_status():
    """Public: post-restart cache warm-up progress.

    The pipeline's post-sync site warm-up polls this before crawling the
    public site, so Vercel pages render against a hot backend."""
    from dashboard import warmup

    return warmup.warmup_status()


@router.get("/api/issues")
async def list_structured_issues(user: str = Query("ramsay")):
    """Public: list newsletter issues with structured API links."""
    if _safe_user(user) is None:
        return []
    reports = await list_reports(user=user)
    return [
        {
            "date": report["date"],
            "filename": report["filename"],
            "title": report["title"],
            "subtitle": report.get("subtitle", ""),
            "structured_url": f"/api/issues/{report['date']}/structured?user={user}",
        }
        for report in reports
    ]


def _structured_issue_impl(date: str, user: str) -> dict | None:
    issue = _structured_issue_from_report_file(date=date, user=user)
    if issue is None:
        return None
    return _enrich_issue_with_published_stories(issue=issue, user=user)


@router.get("/api/issues/{date}/structured")
async def get_structured_issue(date: str, user: str = Query("ramsay")):
    """Public: deterministic issue -> sections/story units/source graph."""
    value = await _cached_offload(
        ("issue-structured", user, date), user, lambda: _structured_issue_impl(date, user)
    )
    if value is None:
        return JSONResponse(status_code=404, content={"error": "Issue not found"})
    return value


def _story_date_from_slug(slug: str) -> str | None:
    candidate = slug[:10] if len(slug) >= 10 else ""
    return _valid_run_date(candidate)


async def _iter_structured_issues(user: str):
    for date in _structured_issue_dates(user=user):
        issue = _structured_issue_from_report_file(date=date, user=user)
        if issue is not None:
            yield issue


def _story_from_issue(issue: dict, story_slug: str) -> dict | None:
    for story_unit in issue.get("story_units", []):
        try:
            if normalize_slug(str(story_unit.get("id"))) != story_slug:
                continue
        except ValueError:
            continue
        return build_public_story(issue=issue, story_unit=story_unit)
    return None


def _story_from_structured_issue_slug(*, story_slug: str, user: str) -> dict | None:
    date = _story_date_from_slug(story_slug)
    if date is None:
        return None
    issue = _structured_issue_from_report_file(date=date, user=user)
    if issue is None:
        return None
    return _story_from_issue(issue, story_slug)


_STORY_FILE_INDEX: dict[str, tuple[float, list[Path], dict[str, tuple[Path, ...]]]] = {}


def _reset_story_file_index() -> None:
    """Drop the story-file memo. For tests and for a sync wanting a fresh read."""
    _STORY_FILE_INDEX.clear()


def _story_file_identity(path: Path, base: Path) -> str | None:
    """The slug a story file answers to: its stem without its own date folder's prefix.

    `2026-07-12/2026-07-12-foo.json` and `2026-07-12/foo.json` are both `foo`,
    so such a pair is one ambiguous story (CampaignOS spec 6.1). Only date
    folders and the legacy flat layout hold public stories.
    """
    if path.parent == base:
        return path.stem
    if path.parent.parent != base or not _valid_run_date(path.parent.name):
        return None
    prefix = f"{path.parent.name}-"
    if path.stem.startswith(prefix) and len(path.stem) > len(prefix):
        return path.stem[len(prefix):]
    return path.stem


def _build_story_file_index(user: str) -> tuple[list[Path], dict[str, tuple[Path, ...]]]:
    base = (REPORTS_DIR / user / "site-stories").resolve()
    try:
        base.relative_to(REPORTS_DIR.resolve())
    except ValueError:
        return [], {}
    if not base.exists():
        return [], {}
    files = sorted(
        (path for path in base.rglob("*.json") if path.is_file()),
        key=lambda path: path.as_posix(),
        reverse=True,
    )
    by_identity: dict[str, list[Path]] = {}
    for path in files:
        identity = _story_file_identity(path, base)
        if identity is not None:
            by_identity.setdefault(identity, []).append(path)
    return files, {identity: tuple(sorted(paths)) for identity, paths in by_identity.items()}


def _story_file_entry(user: str) -> tuple[list[Path], dict[str, tuple[Path, ...]]]:
    """The story-file listing and its slug index, rebuilt once per publish.

    rglob over reports/<user>/site-stories walks 3,468 files locally and more
    on the Fly volume, on network-backed storage. _resolve_story_response called
    this per request and then scanned the result linearly for one stem, which
    is why /api/stories/{slug} hung past 60s for stories whose JSON was sitting
    right there, and why the warm-up reported gaps in story_details every run.
    """
    safe_user = _safe_user(user)
    if safe_user is None:
        return [], {}

    fingerprint = _story_sources_fingerprint(safe_user)
    cached = _STORY_FILE_INDEX.get(safe_user)
    if cached is not None and cached[0] == fingerprint:
        return cached[1], cached[2]

    files, by_identity = _build_story_file_index(safe_user)
    _STORY_FILE_INDEX[safe_user] = (fingerprint, files, by_identity)
    return files, by_identity


def _public_story_files(user: str) -> list[Path]:
    return _story_file_entry(user)[0]


def _story_file_for_slug(user: str, story_slug: str) -> Path | None:
    """The one file backing a slug, or None when there is none or more than one."""
    return _resolve_story_file(story_slug, user=user)[0]


def _public_story_source_refs(items: list[dict]) -> list[dict]:
    refs: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        source_url = redact_sensitive_text(str(item.get("url", "")))
        if not source_url.startswith(("http://", "https://")) or source_url in seen:
            continue
        parsed = urlparse(source_url)
        domain = redact_sensitive_text(str(item.get("domain") or parsed.netloc.lower().removeprefix("www.")))
        if not domain:
            continue
        seen.add(source_url)
        refs.append({
            "url": source_url,
            "domain": domain,
            "title": redact_sensitive_text(str(item.get("title") or domain)),
        })
    return refs


def _is_public_entity_ref(*, slug: str, name: str) -> bool:
    normalized_name = re.sub(r"\s+", " ", name).strip().lower()
    normalized_slug = slug.strip().lower()
    if not normalized_slug or not normalized_name:
        return False
    if normalized_name in _PUBLIC_ENTITY_STOPWORDS or normalized_slug in _PUBLIC_ENTITY_STOPWORDS:
        return False
    if len(normalized_name) < 3 or len(normalized_slug) < 3:
        return False
    if normalized_name.startswith(("the ", "this ", "that ")):
        return False
    return True


def _public_story_entity_refs(items: list[dict]) -> list[dict]:
    refs: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_slug = str(item.get("slug") or item.get("id") or "")
        try:
            slug = normalize_slug(raw_slug)
        except ValueError:
            continue
        name = redact_sensitive_text(str(item.get("name") or slug.replace("-", " ").title()))
        if not _is_public_entity_ref(slug=slug, name=name):
            continue
        if slug in seen:
            continue
        seen.add(slug)
        refs.append({
            "id": slug,
            "slug": slug,
            "name": name,
            "kind": redact_sensitive_text(str(item.get("kind") or "unknown")),
        })
    return refs


def _public_story_topic_terms(items: list) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    for item in items:
        term = redact_sensitive_text(str(item)).strip().lower()
        term = re.sub(r"[^a-z0-9]+", " ", term)
        term = re.sub(r"\s+", " ", term).strip()
        if len(term) < 4 or term in seen:
            continue
        if term in _PUBLIC_ENTITY_STOPWORDS or term in _PUBLIC_TOPIC_STOPWORDS:
            continue
        seen.add(term)
        terms.append(term)
    return terms[:16]


def _public_story_edges(items: list[dict]) -> list[dict]:
    edges: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "")
        if kind == "entity" and not _is_public_entity_ref(
            slug=str(item.get("id") or ""),
            name=str(item.get("label") or item.get("id") or ""),
        ):
            continue
        if kind == "topic" and not _public_story_topic_terms([item.get("id") or ""]):
            continue
        target_url = redact_sensitive_text(str(item.get("target_url") or ""))
        if target_url and not target_url.startswith(("/", "http://", "https://")):
            target_url = ""
        edges.append({
            "kind": redact_sensitive_text(str(item.get("kind") or "")),
            "relationship": redact_sensitive_text(str(item.get("relationship") or "")),
            "id": redact_sensitive_text(str(item.get("id") or "")),
            "label": redact_sensitive_text(str(item.get("label") or "")),
            "target_url": target_url,
            "evidence": redact_sensitive_text(str(item.get("evidence") or "")),
        })
    return edges


def _public_story_claim_evidence(items: list[dict]) -> list[dict]:
    evidence: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        source_url = redact_sensitive_text(str(item.get("source_url") or ""))
        if source_url and not source_url.startswith(("http://", "https://")):
            source_url = ""
        finding_id = item.get("finding_id")
        evidence.append({
            "claim": redact_sensitive_text(str(item.get("claim") or "")),
            "source_url": source_url,
            "finding_id": int(finding_id) if str(finding_id).isdigit() else None,
        })
    return [item for item in evidence if item["claim"] or item["source_url"] or item["finding_id"] is not None]


def _public_story_provenance(item: dict) -> dict:
    provenance = item.get("provenance") if isinstance(item.get("provenance"), dict) else {}
    input_artifacts = []
    for artifact in provenance.get("input_artifacts") or []:
        artifact_text = redact_sensitive_text(str(artifact))
        if artifact_text.startswith("reports/"):
            input_artifacts.append(artifact_text)
    source_finding_ids = [
        int(finding_id)
        for finding_id in provenance.get("source_finding_ids") or []
        if str(finding_id).isdigit()
    ]
    source_issue_dates = [
        date
        for date in (str(value) for value in provenance.get("source_issue_dates") or [])
        if _valid_run_date(date)
    ]
    source_story_unit_id = redact_sensitive_text(str(provenance.get("source_story_unit_id") or ""))
    return {
        "generated_by": redact_sensitive_text(str(provenance.get("generated_by") or "")),
        "generated_at": redact_sensitive_text(str(provenance.get("generated_at") or "")),
        "input_artifacts": input_artifacts,
        "source_finding_ids": source_finding_ids,
        "source_issue_dates": source_issue_dates,
        "source_story_unit_id": source_story_unit_id,
        "redaction_status": redact_sensitive_text(str(provenance.get("redaction_status") or "passed")),
        "ai_generated": bool(provenance.get("ai_generated")),
        "writer": redact_sensitive_text(str(provenance.get("writer") or "")),
        "human_approved": bool(provenance.get("human_approved")),
    }


def _public_story_artifact(item: dict, *, fallback_slug: str) -> dict | None:
    if not isinstance(item, dict):
        return None
    if item.get("status") != "published" or item.get("confidence") not in {"high", "source-backed"}:
        return None
    gate_item = dict(item)
    if gate_item.get("kind") == "story":
        gate_item["kind"] = "site_story"
    if not gate_item.get("source_refs") and item.get("source_trail"):
        gate_item["source_refs"] = item.get("source_trail")
    if not is_publishable_site_story(gate_item):
        return None
    try:
        slug = normalize_slug(str(item.get("slug") or fallback_slug))
    except ValueError:
        return None

    source_refs = _public_story_source_refs(item.get("source_refs") or item.get("source_trail") or [])
    claim_evidence = _public_story_claim_evidence(item.get("claim_evidence") or [])
    if not source_refs or not claim_evidence:
        return None

    issue_date = _valid_run_date(str(item.get("issue_date") or item.get("date") or "")) or ""
    title = redact_sensitive_text(str(item.get("title") or "")).strip()
    if not title:
        return None
    raw_provenance = item.get("provenance") if isinstance(item.get("provenance"), dict) else {}
    story_unit_id = redact_sensitive_text(
        str(item.get("story_unit_id") or raw_provenance.get("source_story_unit_id") or "")
    )

    finding_ids = [
        int(finding_id)
        for finding_id in item.get("finding_ids") or item.get("primary_finding_ids") or []
        if str(finding_id).isdigit()
    ]
    entity_refs = _public_story_entity_refs(item.get("entity_refs") or item.get("entities") or [])
    graph_connectors = item.get("graph_connectors") if isinstance(item.get("graph_connectors"), dict) else {}
    graph_connectors = {
        "issue_date": issue_date,
        "source_urls": [source["url"] for source in source_refs],
        "source_domains": sorted({source["domain"] for source in source_refs}),
        "entity_ids": [entity["id"] for entity in entity_refs],
        "topic_terms": _public_story_topic_terms(graph_connectors.get("topic_terms", [])),
        "finding_ids": finding_ids,
        "arc_ids": [redact_sensitive_text(str(arc_id)) for arc_id in item.get("arc_ids", []) if str(arc_id)],
    }

    body_markdown = redact_sensitive_text(str(item.get("body_markdown") or item.get("body") or item.get("take") or ""))
    summary = redact_sensitive_text(str(item.get("summary") or item.get("dek") or item.get("take") or ""))

    return {
        "kind": "story",
        "id": slug,
        "slug": slug,
        "story_unit_id": story_unit_id,
        "status": "published",
        "issue_date": issue_date,
        "date": issue_date,
        "title": title,
        "dek": redact_sensitive_text(str(item.get("dek") or "")),
        "summary": summary,
        "take": redact_sensitive_text(str(item.get("take") or "")),
        "why_now": redact_sensitive_text(str(item.get("why_now") or "")),
        "body_excerpt": summary,
        "body_markdown": body_markdown or summary,
        "source_refs": source_refs,
        "source_trail": source_refs,
        "entity_refs": entity_refs,
        "finding_ids": finding_ids,
        "primary_finding_ids": finding_ids,
        "supporting_finding_ids": [
            int(finding_id)
            for finding_id in item.get("supporting_finding_ids", [])
            if str(finding_id).isdigit()
        ],
        "arc_ids": graph_connectors["arc_ids"],
        "graph_connectors": graph_connectors,
        "graph_edges": _public_story_edges(item.get("graph_edges") or []),
        "related_paths": [
            related
            for related in item.get("related_paths", [])
            if isinstance(related, dict) and str(related.get("target_url", "")).startswith(("/", "http://", "https://"))
        ],
        "target_url": f"/s/{slug}",
        "confidence": "high",
        "labels": [redact_sensitive_text(str(label)) for label in item.get("labels", []) if str(label)],
        "json_ld_ready": bool(item.get("json_ld_ready", True)),
        "claim_evidence": claim_evidence,
        "provenance": _public_story_provenance(item),
    }


def _load_public_story_file(path: Path) -> dict | None:
    try:
        path.resolve().relative_to((REPORTS_DIR).resolve())
    except ValueError:
        return None
    try:
        item = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return _public_story_artifact(item, fallback_slug=path.stem)


_STORY_LIST_CACHE: dict[str, tuple[float, float, list[dict]]] = {}
_STORY_LIST_CACHE_TTL_SECONDS = 300.0
_STORY_REBUILD_LOCKS: dict[str, asyncio.Lock] = {}
# Section repair is bounded to the engine era (the only gap) and its per-date
# maps are memoized — the repair must never re-read issue files per rebuild.
_SECTION_REPAIR_FLOOR = "2026-06-20"
_SECTION_MAP_CACHE: dict[tuple[str, str], dict[str, str]] = {}


def _story_sources_fingerprint(user: str) -> float:
    """Newest mtime across the report + site-story trees feeding the story list.

    Memoized for _FINGERPRINT_TTL seconds. Six handlers call this before their
    own cache lookup, and the uncached form is an iterdir() plus a stat on each
    of 53 date directories, on the event loop, against a network-backed Fly
    volume. That is why a warm story detail still took 7.7s after the
    _data_fingerprint memo landed: this is a second door onto the same sweep.
    """
    safe_user = _safe_user(user)
    if safe_user is None:
        return 0.0

    now = time.monotonic()
    cached = _SOURCES_FINGERPRINT_CACHE.get(safe_user)
    if cached is not None and now - cached[0] < _FINGERPRINT_TTL:
        return cached[1]

    newest = 0.0
    user_root = REPORTS_DIR / safe_user
    stories_root = user_root / "site-stories"
    roots = [user_root, stories_root]
    try:
        roots.extend(path for path in stories_root.iterdir() if path.is_dir())
    except OSError:
        pass
    for root in roots:
        try:
            newest = max(newest, root.stat().st_mtime)
        except OSError:
            continue

    _SOURCES_FINGERPRINT_CACHE[safe_user] = (now, newest)
    return newest


# Recomputing the fingerprint per request meant iterdir() plus a stat on every
# site-stories date directory, on the event loop, against a network-backed Fly
# volume. On 2026-08-26 that made /api/reports take 8.3s and /healthz 37s, and
# because the site calls getStats() and getReports() through contentVersion()
# before every detail fetch, it blew the site's 10s abort and returned 500 with
# no share card on 70% of cold story pages.
#
# The value only decides when to drop a response cache, and the thing that
# moves it is a once-a-day sync. A few seconds of staleness is free.
_FINGERPRINT_TTL = 5.0
_FINGERPRINT_CACHE: dict[str, tuple[float, float]] = {}
_SOURCES_FINGERPRINT_CACHE: dict[str, tuple[float, float]] = {}


def _reset_fingerprint_cache() -> None:
    """Drop both memos. For tests, and for a sync that wants an immediate read."""
    _FINGERPRINT_CACHE.clear()
    _SOURCES_FINGERPRINT_CACHE.clear()


def _data_fingerprint(user: str) -> float:
    """Newest mtime across everything public endpoints read: the report and
    site-story trees plus memory.db. The nightly sync moves it; every public
    response cache below invalidates in one step.

    Memoized for _FINGERPRINT_TTL seconds. See the note above.
    """
    safe_user = _safe_user(user)
    if safe_user is None:
        return 0.0

    now = time.monotonic()
    cached = _FINGERPRINT_CACHE.get(safe_user)
    if cached is not None and now - cached[0] < _FINGERPRINT_TTL:
        return cached[1]

    newest = _story_sources_fingerprint(safe_user)
    try:
        newest = max(newest, (DATA_DIR / safe_user / "memory.db").stat().st_mtime)
    except OSError:
        pass

    _FINGERPRINT_CACHE[safe_user] = (now, newest)
    return newest


def _site_cache_root(user: str) -> Path | None:
    """Root of the on-disk response cache for one user.

    DATA_DIR/<user>/site-cache, which sits on the Fly volume in production, so
    a restarted process finds the finished responses the last one wrote.
    DATA_DIR is read per call on purpose: tests repoint it at a tmp tree and
    the cache follows.
    """
    safe_user = _safe_user(user)
    if safe_user is None:
        return None
    return DATA_DIR / safe_user / "site-cache"


def _site_cache_path(user: str, kind: str, slug: str) -> Path | None:
    root = _site_cache_root(user)
    if root is None:
        return None
    return site_cache.cache_path(root, kind, slug)


_PUBLIC_RESPONSE_CACHE: dict[tuple, tuple[float, object]] = {}
_PUBLIC_RESPONSE_CACHE_MAX = 4096
_PUBLIC_OFFLOAD_SEMAPHORE = asyncio.Semaphore(4)


def _public_cache_get(key: tuple, fingerprint: float):
    cached = _PUBLIC_RESPONSE_CACHE.get(key)
    if cached is not None and cached[0] == fingerprint:
        return cached
    return None


def _public_cache_put(key: tuple, fingerprint: float, value) -> None:
    if len(_PUBLIC_RESPONSE_CACHE) >= _PUBLIC_RESPONSE_CACHE_MAX:
        _PUBLIC_RESPONSE_CACHE.clear()
    _PUBLIC_RESPONSE_CACHE[key] = (fingerprint, value)


async def _cached_offload(
    key: tuple,
    user: str,
    compute,
    *,
    disk_kind: str | None = None,
    disk_slug: str | None = None,
    disk_extra: str = "",
):
    """Run a blocking `compute` off the event loop, once per content change.

    The finished value (plain data, never a Response object) is cached against
    the data fingerprint. Misses queue on a small semaphore so a crawl burst
    can never starve the loop — /healthz keeps answering no matter what.

    With disk_kind and disk_slug set, the value also persists to the site
    cache on the volume, keyed by the same data fingerprint (plus disk_extra
    for request parameters like limit), so a restarted process reads the file
    back instead of recomputing. Read order: memory, then disk (promoted to
    memory on hit), then compute, which writes both. Disk traffic stays inside
    the worker thread, off the event loop."""
    fingerprint = _data_fingerprint(user)
    cached = _public_cache_get(key, fingerprint)
    if cached is not None:
        return cached[1]
    disk_path: Path | None = None
    disk_key = ""
    if disk_kind is not None and disk_slug is not None:
        disk_path = _site_cache_path(user, disk_kind, disk_slug)
        disk_key = f"{fingerprint!r}:{disk_extra}" if disk_extra else repr(fingerprint)
    async with _PUBLIC_OFFLOAD_SEMAPHORE:
        cached = _public_cache_get(key, fingerprint)
        if cached is not None:
            return cached[1]

        def _compute_and_store():
            # Cache-put happens inside the worker thread: threads outlive a
            # client disconnect, so an impatient reader still warms the cache
            # and their retry is instant. (Awaiting coroutines get cancelled.)
            if disk_path is not None:
                body = site_cache.read_body(disk_path, disk_key)
                if body is not None:
                    _public_cache_put(key, fingerprint, body)
                    return body
            value = compute()
            _public_cache_put(key, fingerprint, value)
            if disk_path is not None and isinstance(value, dict):
                site_cache.write_body(disk_path, disk_key, value)
            return value

        return await asyncio.to_thread(_compute_and_store)


async def _cached_await(key: tuple, user: str, compute_async):
    """Same cache for handlers whose miss path itself awaits (mixed bodies)."""
    fingerprint = _data_fingerprint(user)
    cached = _public_cache_get(key, fingerprint)
    if cached is not None:
        return cached[1]
    async with _PUBLIC_OFFLOAD_SEMAPHORE:
        cached = _public_cache_get(key, fingerprint)
        if cached is not None:
            return cached[1]
        value = await compute_async()
        _public_cache_put(key, fingerprint, value)
        return value


async def _all_public_stories(user: str) -> list[dict]:
    """Fast path always: fresh cache → return; stale cache while another
    request rebuilds → return stale (stale-while-revalidate); otherwise one
    single-flight rebuild OFF the event loop (health checks stay alive)."""
    now = time.monotonic()
    fingerprint = _story_sources_fingerprint(user)
    cached = _STORY_LIST_CACHE.get(user)
    if cached is not None:
        cached_at, cached_fingerprint, cached_stories = cached
        if cached_fingerprint == fingerprint and now - cached_at < _STORY_LIST_CACHE_TTL_SECONDS:
            return cached_stories
    lock = _STORY_REBUILD_LOCKS.setdefault(user, asyncio.Lock())
    if cached is not None and lock.locked():
        return cached[2]
    async with lock:
        now = time.monotonic()
        fingerprint = _story_sources_fingerprint(user)
        cached = _STORY_LIST_CACHE.get(user)
        if cached is not None and cached[1] == fingerprint and now - cached[0] < _STORY_LIST_CACHE_TTL_SECONDS:
            return cached[2]
        stories = await asyncio.to_thread(_build_all_public_stories, user)
        _STORY_LIST_CACHE[user] = (time.monotonic(), fingerprint, stories)
        return stories



def _fill_missing_story_sections(stories: list[dict], *, user: str) -> list[dict]:
    """Serve-time repair: story files written without section_id (engine gap,
    late June–July 2026) recover it from their date's structured issue, which
    has carried per-unit sections all along."""
    missing_dates = sorted(
        {
            str(story.get("issue_date") or "")
            for story in stories
            if not story.get("section_id")
            and str(story.get("issue_date") or "") >= _SECTION_REPAIR_FLOOR
        }
    )
    for date in missing_dates:
        cache_key = (user, date)
        section_by_key = _SECTION_MAP_CACHE.get(cache_key)
        if section_by_key is None:
            issue = _structured_issue_from_report_file(date=date, user=user)
            section_by_key = {}
            for unit in (issue or {}).get("story_units", []):
                section = str(unit.get("section_id") or "")
                if not section:
                    continue
                for key in (unit.get("id"), unit.get("slug")):
                    if key:
                        section_by_key[str(key)] = section
            _SECTION_MAP_CACHE[cache_key] = section_by_key
        if not section_by_key:
            continue
        for story in stories:
            if story.get("section_id") or str(story.get("issue_date") or "") != date:
                continue
            unit_id = str(
                story.get("story_unit_id")
                or (story.get("provenance") or {}).get("source_story_unit_id")
                or ""
            )
            section = (
                section_by_key.get(unit_id)
                or section_by_key.get(str(story.get("slug") or ""))
                or section_by_key.get(str(story.get("id") or ""))
            )
            if section:
                story["section_id"] = section
    return stories


def _build_all_public_stories(user: str) -> list[dict]:
    stories: list[dict] = []
    covered_story_units: set[str] = set()
    seen_slugs: set[str] = set()
    for path in _public_story_files(user):
        story = _load_public_story_file(path)
        if story is None:
            continue
        seen_slugs.add(str(story.get("slug") or ""))
        if story.get("story_unit_id"):
            covered_story_units.add(str(story["story_unit_id"]))
        stories.append(story)

    for date in _structured_issue_dates(user=user):
        issue = _structured_issue_from_report_file(date=date, user=user)
        if issue is None:
            continue
        for story_unit in issue.get("story_units", []):
            story_unit_id = str(story_unit.get("id") or "")
            if story_unit_id in covered_story_units:
                continue
            story = build_public_story(issue=issue, story_unit=story_unit)
            if story is None:
                continue
            slug = str(story.get("slug") or "")
            if slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            stories.append(story)

    _fill_missing_story_sections(stories, user=user)
    stories.sort(key=lambda story: (story.get("issue_date", ""), story.get("slug", "")), reverse=True)
    return stories


def _story_vector(story: dict, embeddings: dict[int, "np.ndarray"]) -> "np.ndarray | None":
    finding_ids = [
        int(finding_id)
        for finding_id in story.get("graph_connectors", {}).get("finding_ids", [])
        if str(finding_id).isdigit()
    ]
    vectors = [embeddings[fid] for fid in finding_ids if fid in embeddings]
    if not vectors:
        return None
    mean = np.mean(np.stack(vectors), axis=0)
    norm = float(np.linalg.norm(mean))
    if norm == 0.0:
        return None
    return mean / norm


def _story_embedding_index(stories: list[dict], user: str) -> dict[int, "np.ndarray"]:
    """Stored finding embeddings for every finding referenced by a story."""
    finding_ids: set[int] = set()
    for story in stories:
        for finding_id in story.get("graph_connectors", {}).get("finding_ids", []):
            if str(finding_id).isdigit():
                finding_ids.add(int(finding_id))
    if not finding_ids:
        return {}
    conn = get_memory_db(user)
    if conn is None:
        return {}
    try:
        placeholders = ",".join("?" for _ in finding_ids)
        rows = conn.execute(
            f"SELECT finding_id, embedding FROM findings_embeddings WHERE finding_id IN ({placeholders})",
            sorted(finding_ids),
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return {
        int(row["finding_id"]): np.array(_deserialize_f32(row["embedding"]), dtype=np.float32)
        for row in rows
        if row["embedding"] is not None
    }


_STORY_EMBEDDING_CACHE: dict[str, tuple[float, dict[int, "np.ndarray"]]] = {}
_STORY_EMBEDDING_CACHE_LOCK = threading.Lock()


def _cached_story_embedding_index(stories: list[dict], user: str) -> dict[int, "np.ndarray"]:
    """The full-corpus embedding index, built once per content change.

    Rebuilding it per request wedged the server when Vercel revalidated many
    story pages at once. Single-flight via lock: concurrent requests wait for
    one build instead of each running their own."""
    fingerprint = _story_sources_fingerprint(user)
    cached = _STORY_EMBEDDING_CACHE.get(user)
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    with _STORY_EMBEDDING_CACHE_LOCK:
        cached = _STORY_EMBEDDING_CACHE.get(user)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
        index = _story_embedding_index(stories, user)
        _STORY_EMBEDDING_CACHE[user] = (fingerprint, index)
        return index


_KG_PAIR_EDGE_CACHE: dict[str, tuple[float, dict[tuple[str, str], list[dict]]]] = {}
_KG_PAIR_EDGE_CACHE_LOCK = threading.Lock()

# "A competes with B" and "B competes with A" are one claim, not two.
_SYMMETRIC_PREDICATES = {"COMPETES_WITH", "PARTNERS_WITH", "BENCHMARKED_AGAINST"}


def _kg_pair_edge_index(user: str) -> dict[tuple[str, str], list[dict]]:
    """(slug_a, slug_b) -> typed kg edges linkable between two stories.

    Keys are sorted slug pairs. Only confident, factual, specific edges
    qualify — MENTIONS (hub noise), Opinion/Prediction, and sub-floor
    confidence never link stories. Fails open to {} so related paths
    degrade to today's co-occurrence connectors, never to an error.
    """
    conn = get_memory_db(user)
    if conn is None:
        return {}
    try:
        if not _table_exists(conn, "kg_edges") or not _table_exists(conn, "kg_entities"):
            return {}
        rows = conn.execute(
            """
            SELECT edge.id, edge.predicate, edge.fact_text, edge.fact_type,
                   edge.confidence, edge.finding_id,
                   subject.canonical_name AS subject_name, subject.slug AS subject_slug,
                   object.canonical_name AS object_name, object.slug AS object_slug
            FROM kg_edges edge
            JOIN kg_entities subject ON subject.id = edge.subject_id
            JOIN kg_entities object ON object.id = edge.object_id
            WHERE edge.fact_type = 'Fact'
              AND edge.confidence >= ?
              AND edge.predicate != 'MENTIONS'
              AND edge.subject_id != edge.object_id
            """,
            (KG_EDGE_CONFIDENCE_FLOOR,),
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()

    index: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        subject_slug = str(row["subject_slug"] or "") or _safe_entity_slug(row["subject_name"] or "")
        object_slug = str(row["object_slug"] or "") or _safe_entity_slug(row["object_name"] or "")
        if not subject_slug or not object_slug or subject_slug == object_slug:
            continue
        edge = {
            "id": int(row["id"]),
            "predicate": str(row["predicate"] or ""),
            "fact_text": redact_sensitive_text(row["fact_text"] or ""),
            "fact_type": str(row["fact_type"] or "Fact"),
            "confidence": float(row["confidence"] or 0.0),
            "finding_id": int(row["finding_id"]) if row["finding_id"] is not None else None,
            "subject_name": redact_sensitive_text(row["subject_name"] or ""),
            "subject_slug": subject_slug,
            "object_name": redact_sensitive_text(row["object_name"] or ""),
            "object_slug": object_slug,
        }
        key = (subject_slug, object_slug) if subject_slug < object_slug else (object_slug, subject_slug)
        index.setdefault(key, []).append(edge)
    return index


def _cached_kg_pair_edge_index(user: str) -> dict[tuple[str, str], list[dict]]:
    """Single-flight cache keyed on memory.db mtime (changes on nightly sync)."""
    try:
        fingerprint = (DATA_DIR / user / "memory.db").stat().st_mtime
    except OSError:
        return {}
    cached = _KG_PAIR_EDGE_CACHE.get(user)
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    with _KG_PAIR_EDGE_CACHE_LOCK:
        cached = _KG_PAIR_EDGE_CACHE.get(user)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
        index = _kg_pair_edge_index(user)
        _KG_PAIR_EDGE_CACHE[user] = (fingerprint, index)
        return index


def _story_entity_slugs(story: dict) -> set[str]:
    slugs = {
        str(entity.get("slug") or entity.get("id") or "")
        for entity in story.get("entity_refs", [])
        if isinstance(entity, dict)
    }
    slugs.update(str(v) for v in story.get("graph_connectors", {}).get("entity_ids", []))
    slugs.discard("")
    return slugs


def _kg_edges_between(
    index: dict[tuple[str, str], list[dict]],
    slugs_a: set[str],
    slugs_b: set[str],
) -> list[dict]:
    """Best typed edges between two stories' entity sets, deduped, capped."""
    if not index or not slugs_a or not slugs_b:
        return []
    edges: list[dict] = []
    for a in slugs_a:
        for b in slugs_b:
            if a == b:
                continue
            key = (a, b) if a < b else (b, a)
            edges.extend(index.get(key, []))
    edges.sort(key=lambda edge: edge["confidence"], reverse=True)
    # the same claim is often extracted from several findings — one slot per
    # distinct relationship, so the ≤3 shown are different facts, not repeats
    distinct: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for edge in edges:
        subject, obj = edge["subject_slug"], edge["object_slug"]
        if edge["predicate"] in _SYMMETRIC_PREDICATES and obj < subject:
            subject, obj = obj, subject
        claim = (subject, edge["predicate"], obj)
        if claim in seen:
            continue
        seen.add(claim)
        distinct.append(edge)
    return distinct[:3]


def _story_with_graph_related(story: dict, stories: list[dict], *, user: str, limit: int = 8) -> dict:
    """Attach reader-facing related paths (evidence-backed, never fabricated)."""
    embeddings = _cached_story_embedding_index(stories, user)
    story_ids = {
        int(finding_id)
        for finding_id in story.get("graph_connectors", {}).get("finding_ids", [])
        if str(finding_id).isdigit()
    }
    if story_ids - embeddings.keys():
        # Story not in the cached list (e.g. structured-issue fallback):
        # fetch just its own embeddings and overlay, without touching the cache.
        embeddings = {**embeddings, **_story_embedding_index([story], user)}
    source_vector = _story_vector(story, embeddings)

    def similarity_for(candidate: dict) -> float | None:
        if source_vector is None:
            return None
        candidate_vector = _story_vector(candidate, embeddings)
        if candidate_vector is None:
            return None
        return float(np.dot(source_vector, candidate_vector))

    kg_pair_index = _cached_kg_pair_edge_index(user)
    story_slugs = _story_entity_slugs(story)

    def kg_edges_for(candidate: dict) -> list[dict]:
        return _kg_edges_between(kg_pair_index, story_slugs, _story_entity_slugs(candidate))

    enriched = dict(story)
    enriched["related_paths"] = related_paths_for_story(
        story,
        stories,
        limit=limit,
        similarity_for=similarity_for,
        kg_edges_for=kg_edges_for,
    )
    return enriched


def _load_site_artifact_response(
    *,
    kind: str,
    date: str,
    user: str,
) -> dict | JSONResponse:
    safe_user = _safe_user(user)
    if safe_user is None:
        return JSONResponse(status_code=404, content={"error": "Artifact not found"})
    try:
        path = site_artifact_path(
            kind=kind,
            user=safe_user,
            date=date,
            reports_root=REPORTS_DIR,
        )
        safe_date = validate_run_date(date)
    except ValueError:
        return JSONResponse(status_code=404, content={"error": "Artifact not found"})

    if not path.exists():
        return {
            "kind": kind,
            "date": safe_date,
            "status": "missing",
            "provenance": {
                "generated_by": "mindpattern.site_content.api",
                "redaction_status": "passed",
            },
        }

    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return JSONResponse(status_code=404, content={"error": "Artifact not found"})
    public_payload = sanitize_site_artifact(payload)
    public_payload.setdefault("kind", kind)
    public_payload.setdefault("date", safe_date)
    public_payload.setdefault("status", "unknown")
    return public_payload


@router.get("/api/site/runs/{date}")
async def get_site_run_artifact(date: str, user: str = Query("ramsay")):
    """Public: content-machine run ledger for one date."""
    return _load_site_artifact_response(kind="site_run", date=date, user=user)


@router.get("/api/site/corpus/{date}")
async def get_site_corpus_artifact(date: str, user: str = Query("ramsay")):
    """Public: content-machine corpus inventory for one date."""
    return _load_site_artifact_response(kind="site_corpus", date=date, user=user)


@router.get("/api/site/sitemap")
async def get_site_sitemap(user: str = Query("ramsay")):
    """Public: lightweight URL inventory for the site's sitemap.

    Only substantive pages are listed: published stories, dossier-backed
    entities and sources, and briefing dates — never thin or junk nodes.
    """
    safe_user = _safe_user(user)
    if safe_user is None:
        return {"kind": "site_sitemap", "stories": [], "entities": [], "sources": [], "briefings": []}

    stories = await _all_public_stories(user)
    return await _cached_offload(
        ("sitemap", user), user, lambda: _site_sitemap_impl(stories, safe_user)
    )


def _site_sitemap_impl(stories: list[dict], safe_user: str) -> dict:
    story_items = [
        {"slug": story["slug"], "issue_date": story.get("issue_date", "")}
        for story in stories
        if story.get("slug")
    ]

    entity_slugs: list[str] = []
    entities_dir = REPORTS_DIR / safe_user / "site-dossiers" / "entities"
    if entities_dir.is_dir():
        entity_slugs = sorted(
            path.stem for path in entities_dir.glob("*.json") if _is_public_entity_slug(path.stem)
        )

    source_domains: list[str] = []
    sources_dir = REPORTS_DIR / safe_user / "site-dossiers" / "sources"
    if sources_dir.is_dir():
        for path in sorted(sources_dir.glob("*.json")):
            try:
                payload = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            domain = str(payload.get("domain") or "")
            if domain:
                source_domains.append(domain)

    return {
        "kind": "site_sitemap",
        "stories": story_items,
        "entities": entity_slugs,
        "sources": source_domains,
        "briefings": _structured_issue_dates(user=safe_user),
    }


@router.get("/api/stories")
async def list_public_stories(
    user: str = Query("ramsay"),
    limit: int = Query(20, ge=1, le=50),
    offset: int = Query(0, ge=0),
):
    """Public: published Rabbit Hole stories with full pagination metadata."""
    if _safe_user(user) is None:
        return {
            "kind": "stories",
            "items": [],
            "total": 0,
            "limit": limit,
            "offset": offset,
            "has_more": False,
        }

    stories = await _all_public_stories(user)
    total = len(stories)

    return {
        "kind": "stories",
        "items": stories[offset: offset + limit],
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + limit < total,
    }


_STORY_RESPONSE_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
# Enrichment is GIL-heavy CPU on a shared-cpu-2x machine. Unbounded to_thread
# fan-out during a Vercel revalidation burst starved the event loop until the
# health check failed and Fly's edge dropped traffic. Bounded concurrency keeps
# /healthz answering no matter how hard the site is crawled.
_STORY_ENRICH_SEMAPHORE = asyncio.Semaphore(4)


def _matching_story_files(story_slug: str, *, user: str) -> list[Path]:
    """Every story file the public slug lookup could serve for this slug.

    Bare-slug and date-prefixed filenames denote the same story, matched
    across every archive date directory (plus the legacy undated layout with
    files directly under site-stories/). The list is the slug's full identity:
    more than one entry means the slug is ambiguous. One dict lookup against
    the memoized index, never a walk of the tree.
    """
    try:
        slug = normalize_slug(story_slug)
    except ValueError:
        return []
    identities = {slug}
    prefix_date = _story_date_from_slug(slug)
    if prefix_date and slug.startswith(f"{prefix_date}-") and len(slug) > 11:
        identities.add(slug[11:])
    by_identity = _story_file_entry(user)[1]
    return sorted({path for identity in identities for path in by_identity.get(identity, ())})


def _resolve_story_file(story_slug: str, *, user: str) -> tuple[Path | None, list[Path]]:
    """Deterministically resolve one story file for a public slug, or refuse.

    Returns ``(path, matches)``. A slug matching more than one file — across
    archive dates or within one date — is rejected outright (path is None and
    the duplicates are logged), never served first-match. This is the same
    resolution rule the CampaignOS pilot's seeding applies (spec 6.1).
    """
    matches = _matching_story_files(story_slug, user=user)
    if len(matches) > 1:
        logger.warning(
            "story slug %r (user %r) matches %d files; rejecting until the "
            "duplicates are removed: %s",
            story_slug, user, len(matches),
            ", ".join(str(path) for path in matches),
        )
        return None, matches
    return (matches[0] if matches else None), matches


def _resolve_story_response(
    story_slug: str, stories: list[dict], *, user: str, fingerprint: float
) -> dict | None:
    """Locate + enrich one story, entirely off the event loop; caches the result.

    The finished response goes to memory and, when the story has a backing
    JSON file, to the site cache on the volume keyed by that file's stat.
    Structured-issue fallback stories have no single source file, so they stay
    memory-only and pay recompute after a restart."""
    story = None
    disk_key = None
    source_path, matches = _resolve_story_file(story_slug, user=user)
    if source_path is None and len(matches) > 1:
        return None  # ambiguous slug: rejected and logged, never first-match
    if source_path is not None:
        # Key the envelope by the stat taken BEFORE the read. Story JSONs are
        # rewritten in place on the live box (sync.py uploads a tar the server
        # extracts onto the volume), so a replace can land between this stat
        # and the write below. Keyed pre-read, that interleaving leaves a key
        # the file's next stat mismatches, one recompute, and a healed entry.
        # Keyed post-read it left the OLD body under the NEW file's key, an
        # entry that read as fresh on every disk hit and survived restarts.
        disk_key = site_cache.file_key(source_path)
        story = _load_public_story_file(source_path)
    if story is None:
        story = _story_from_structured_issue_slug(story_slug=story_slug, user=user)
    if story is None:
        return None
    enriched = _story_with_graph_related(story, stories, user=user)
    _STORY_RESPONSE_CACHE[(user, story_slug)] = (fingerprint, enriched)
    if source_path is not None and disk_key is not None:
        disk_path = _site_cache_path(user, "stories", story_slug)
        if disk_path is not None:
            site_cache.write_body(disk_path, disk_key, enriched)
    return enriched


def _story_response_from_disk(user: str, story_slug: str, fingerprint: float) -> dict | None:
    """Disk copy of one finished story response, promoted to memory on a hit.

    Blocking (story-file index plus one small read); callers run it in a
    thread. The invalidation key is the source file's own stat, so a restart
    pays a directory walk and one file read instead of the full corpus rebuild
    that _all_public_stories does (measured 5,471ms cold)."""
    source_path = _story_file_for_slug(user, story_slug)
    if source_path is None:
        return None
    disk_key = site_cache.file_key(source_path)
    if disk_key is None:
        return None
    disk_path = _site_cache_path(user, "stories", story_slug)
    if disk_path is None:
        return None
    body = site_cache.read_body(disk_path, disk_key)
    if body is None:
        return None
    _STORY_RESPONSE_CACHE[(user, story_slug)] = (fingerprint, body)
    return body


@router.get("/api/stories/{slug}")
async def get_public_story(slug: str, user: str = Query("ramsay")):
    """Public: one published Rabbit Hole story by slug.

    AI-written site-story artifacts win when present. Source-backed structured
    newsletter story units are the dynamic fallback, so the public site can
    read the full archive without requiring hand-built JSON for every story.

    Each story is computed once per content change: the finished response is
    cached by (user, slug) and invalidated by the sources fingerprint.
    """
    if _safe_user(user) is None:
        return JSONResponse(status_code=404, content={"error": "Story not found"})
    try:
        story_slug = normalize_slug(slug)
    except ValueError:
        return JSONResponse(status_code=404, content={"error": "Story not found"})

    fingerprint = _story_sources_fingerprint(user)
    cached = _STORY_RESPONSE_CACHE.get((user, story_slug))
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    # Disk before the corpus rebuild: right after a restart the memory caches
    # are empty but the volume still holds the finished responses.
    from_disk = await asyncio.to_thread(_story_response_from_disk, user, story_slug, fingerprint)
    if from_disk is not None:
        return from_disk
    stories = await _all_public_stories(user)
    async with _STORY_ENRICH_SEMAPHORE:
        cached = _STORY_RESPONSE_CACHE.get((user, story_slug))
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
        enriched = await asyncio.to_thread(
            _resolve_story_response, story_slug, stories, user=user, fingerprint=fingerprint
        )
    if enriched is None:
        return JSONResponse(status_code=404, content={"error": "Story not found"})
    return enriched


def _story_revision_impl(story_slug: str, user: str) -> dict | JSONResponse:
    path, matches = _resolve_story_file(story_slug, user=user)
    if path is None and len(matches) > 1:
        return JSONResponse(
            status_code=409,
            content={
                "error": "Ambiguous story slug",
                "reason": (
                    f"slug '{story_slug}' resolves to {len(matches)} story files; "
                    "refusing until the duplicates are removed"
                ),
                "matches": [f"{p.parent.name}/{p.name}" for p in matches],
            },
        )
    not_found = JSONResponse(status_code=404, content={"error": "Story revision not found"})
    if path is None or not _valid_run_date(path.parent.name):
        # No file, or the legacy undated layout: no date-scoped revision identity.
        return not_found
    if _load_public_story_file(path) is None:
        return not_found  # the public story route would not serve this file
    try:
        raw = path.read_bytes()
    except OSError:
        return not_found
    return {
        "kind": "story_revision",
        "story_revision_sha256": hashlib.sha256(raw).hexdigest(),
        "story_date": path.parent.name,
        "story_slug": path.stem,
        "story_filename": path.name,
        "requested_slug": story_slug,
    }


@router.get("/api/stories/{slug}/revision")
async def get_public_story_revision(slug: str, user: str = Query("ramsay")):
    """Public: exact revision identity of the raw story file served at /s/<slug>.

    Reports the SHA-256 of the raw bytes on disk — the file is never rewritten
    or re-serialized — plus the story date and the canonical slug/filename the
    hash belongs to. A slug matching no served file has no revision (404); a
    slug matching more than one file (duplicate story files, cross- or
    same-date) is an explicit 409, never a first-match answer, so clients can
    classify the story as unverifiable rather than changed.
    """
    if _safe_user(user) is None:
        return JSONResponse(status_code=404, content={"error": "Story revision not found"})
    try:
        story_slug = normalize_slug(slug)
    except ValueError:
        return JSONResponse(status_code=404, content={"error": "Story revision not found"})
    return await asyncio.to_thread(_story_revision_impl, story_slug, user)


@router.get("/api/entities/{slug}/neighbors")
async def get_entity_neighbors(
    slug: str,
    user: str = Query("ramsay"),
    limit: int = Query(20, ge=1, le=100),
):
    """Public: neighboring entities with evidence edges."""
    if _safe_user(user) is None:
        return JSONResponse(status_code=404, content={"error": "Entity not found"})
    try:
        entity_slug = normalize_slug(slug)
    except ValueError:
        return JSONResponse(status_code=404, content={"error": "Entity not found"})
    if not _is_public_entity_slug(entity_slug):
        return JSONResponse(status_code=404, content={"error": "Entity not found"})

    value = await _cached_offload(
        ("entity-neighbors", user, entity_slug, limit),
        user,
        lambda: _entity_neighbors_impl(entity_slug, limit, user),
    )
    if value is None:
        return JSONResponse(status_code=404, content={"error": "Entity not found"})
    return value


def _entity_neighbors_impl(entity_slug: str, limit: int, user: str) -> dict | None:
    opened = _open_graph_model(user)
    if opened is None:
        return None
    conn, model = opened
    try:
        neighbors = model.get_entity_neighbors(entity_slug, limit=limit)
        if not neighbors.get("items"):
            return None
        return neighbors
    finally:
        conn.close()


def _load_public_dossier(*, kind: str, slug: str, user: str) -> dict | None:
    """Read a site dossier artifact (entity_dossier / source_dossier) if present."""
    safe_user = _safe_user(user)
    if safe_user is None:
        return None
    try:
        path = site_artifact_path(
            kind=kind,
            user=safe_user,
            slug=slug,
            reports_root=REPORTS_DIR,
        )
    except ValueError:
        return None
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return sanitize_site_artifact(payload)


@router.get("/api/dossiers/entities/{slug}")
async def get_entity_dossier(slug: str, user: str = Query("ramsay")):
    """Public: curated entity dossier artifact from the content machine."""
    try:
        entity_slug = normalize_slug(slug)
    except ValueError:
        return JSONResponse(status_code=404, content={"error": "Dossier not found"})
    if not _is_public_entity_slug(entity_slug):
        return JSONResponse(status_code=404, content={"error": "Dossier not found"})
    dossier = _load_public_dossier(kind="entity_dossier", slug=entity_slug, user=user)
    if dossier is None:
        return JSONResponse(status_code=404, content={"error": "Dossier not found"})
    return dossier


@router.get("/api/dossiers/sources/{domain}")
async def get_source_dossier(domain: str, user: str = Query("ramsay")):
    """Public: curated source dossier artifact from the content machine."""
    try:
        source_slug = normalize_slug(domain.replace(".", "-"))
    except ValueError:
        return JSONResponse(status_code=404, content={"error": "Dossier not found"})
    dossier = _load_public_dossier(kind="source_dossier", slug=source_slug, user=user)
    if dossier is None:
        return JSONResponse(status_code=404, content={"error": "Dossier not found"})
    return dossier


@router.get("/api/entities/{slug}")
async def get_entity(slug: str, user: str = Query("ramsay"), limit: int = Query(20, ge=1, le=50)):
    """Public: dynamic entity page data from newsletters plus existing corpus graph."""
    if _safe_user(user) is None:
        return JSONResponse(status_code=404, content={"error": "Entity not found"})
    try:
        entity_slug = normalize_slug(slug)
    except ValueError:
        return JSONResponse(status_code=404, content={"error": "Entity not found"})
    if not _is_public_entity_slug(entity_slug):
        return JSONResponse(status_code=404, content={"error": "Entity not found"})

    value = await _cached_offload(
        ("entity", user, entity_slug, limit),
        user,
        lambda: _entity_impl(entity_slug, limit, user),
        # Restart-durable: the disk entry is keyed by the same data
        # fingerprint the entity issue index uses, so a reboot reads the file
        # back instead of rebuilding the index and rerunning the graph scans.
        disk_kind="entities",
        disk_slug=entity_slug,
        disk_extra=f"limit={limit}",
    )
    if value is None:
        return JSONResponse(status_code=404, content={"error": "Entity not found"})
    return value


# slug -> the issues that name it, newest first. Built once per content change.
#
# _entity_impl used to walk every issue date itself and ask each parsed issue
# whether it mentioned this one entity. The parse is memoized, but the walk is
# not: answering one /e/ page touched all 185 issue dates, and the 84 pages the
# sitemap advertises meant 15,540 file reads. On the Fly volume the first entity
# request of a boot held a compute thread long enough that /healthz stopped
# answering and the warm-up sat on its first slug for twenty minutes. One
# request now builds the whole map and the other 83 read a dict. Measured on
# the real corpus: 2.9s to build cold, 0.03s once the structured-issue parses
# are already memoized, then 23-62ms per entity page.
_ENTITY_ISSUE_INDEX_CACHE: dict[str, tuple[float, dict[str, dict]]] = {}
_ENTITY_ISSUE_INDEX_LOCK = threading.Lock()


def _build_entity_issue_index(user: str) -> dict[str, dict]:
    index: dict[str, dict] = {}
    for date in _structured_issue_dates(user=user):
        issue = _structured_issue_from_report_file(date=date, user=user)
        if issue is None:
            continue
        stories_by_slug: dict[str, list[dict]] = {}
        for story in issue.get("story_units") or []:
            for slug in story.get("entity_ids") or []:
                stories_by_slug.setdefault(str(slug), []).append(story)
        for entity in issue.get("entities") or []:
            slug = entity.get("slug")
            if not slug:
                continue
            entry = index.setdefault(str(slug), {"name": "", "issues": []})
            entry["name"] = entry["name"] or entity.get("name", "")
            entry["issues"].append({
                "date": date,
                "title": issue.get("title", ""),
                "story_units": stories_by_slug.get(str(slug), []),
            })
    return index


def _entity_issue_index(user: str) -> dict[str, dict]:
    """slug -> {"name", "issues": [{date, title, story_units}]}, newest issue first.

    Single-flight under a lock, the same shape as
    _cached_story_embedding_index: a crawl burst waits on one build instead of
    each request starting its own. The story_unit dicts are the ones already
    held by _STRUCTURED_ISSUE_CACHE, referenced not copied.

    Blocking. Every caller is already inside a worker thread; dashboard/warmup.py
    builds it once at boot, right after the structured-issue step has memoized
    the parses it reads.
    """
    fingerprint = _data_fingerprint(user)
    cached = _ENTITY_ISSUE_INDEX_CACHE.get(user)
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    with _ENTITY_ISSUE_INDEX_LOCK:
        cached = _ENTITY_ISSUE_INDEX_CACHE.get(user)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
        index = _build_entity_issue_index(user)
        _ENTITY_ISSUE_INDEX_CACHE[user] = (fingerprint, index)
        return index


def _entity_impl(entity_slug: str, limit: int, user: str) -> dict | None:
    # The live graph answers this page, not the published dossier.
    #
    # An earlier pass read the dossier instead, on the theory that the three
    # expression scans below were what put /api/entities/{slug} past the site's
    # 10s abort. Measured on the real corpus, they are not: the whole live path
    # is 23-62ms per slug once _entity_issue_index is warm, and the walk of 185
    # issue files that the index replaced is what cost seconds. The dossier
    # shortcut saved ~25ms on a value that is cached per content change anyway,
    # and it cost the numbers on the page: run_dossier_generation rewrites only
    # the top 25 entities per run, so 61 of the 86 files on disk are frozen (31
    # of them dated July, oldest 2026-07-02). Reading them shrank the header
    # counts on 83 of 86 entity pages (atlassian Edges 41 -> 1, arxiv Sources
    # 83 -> 64), emptied the relationships section on 20 of them, and rendered
    # opus-4-7 as "Opus 4 7" because that file predates the punctuated
    # canonical name in kg_entities.
    graph_detail: dict | None = None
    opened = _open_graph_model(user)
    if opened is not None:
        conn, model = opened
        try:
            graph_detail = model.get_entity(entity_slug, limit=limit, offset=0)
        finally:
            conn.close()

    corpus = _public_corpus_entity(user, entity_slug, limit=limit)

    story_units: list[dict] = []
    source_by_url: dict[str, dict] = {}
    issue_dates: list[str] = []
    entity_name = ""
    seen_story_ids: set[str] = set()

    entry = _entity_issue_index(user).get(entity_slug) or {}
    for appearance in entry.get("issues") or []:
        date = appearance["date"]
        if date in issue_dates:
            continue
        entity_name = entity_name or entry.get("name", "")
        issue_dates.append(date)

        for story in appearance["story_units"]:
            if story["id"] in seen_story_ids:
                continue
            seen_story_ids.add(story["id"])
            public_story = {
                "id": story["id"],
                "slug": story["slug"],
                "issue_date": story["issue_date"],
                "issue_title": appearance["title"],
                "section_id": story["section_id"],
                "title": story["title"],
                "summary": story["summary"],
                "source_refs": story["source_refs"],
                "arc_ids": story.get("arc_ids", []),
                "finding_ids": story.get("finding_ids", []),
                "target_url": f"/briefings/{story['issue_date']}",
            }
            story_units.append(public_story)
            for source in story["source_refs"]:
                source_by_url.setdefault(source["url"], source)
            if len(story_units) >= limit:
                break
        if len(story_units) >= limit:
            break

    if graph_detail:
        for source in graph_detail.get("source_trail", []):
            source_by_url.setdefault(source["url"], source)
    for source in corpus["source_trail"]:
        source_by_url.setdefault(source["url"], source)

    graph_findings = graph_detail.get("findings", []) if graph_detail else []
    graph_relationships = graph_detail.get("relationships", []) if graph_detail else []
    graph_counts = graph_detail.get("counts", {}) if graph_detail else {}
    graph_pagination = graph_detail.get("pagination", {}) if graph_detail else {}
    graph_sources_from_model = graph_detail.get("graph_sources", []) if graph_detail else []

    findings_by_id: dict[int, dict] = {}
    for finding in graph_findings + corpus["findings"]:
        finding_id = finding.get("id")
        if finding_id is None:
            continue
        findings_by_id.setdefault(int(finding_id), finding)
    merged_findings = list(findings_by_id.values())[:limit]

    relationship_keys: set[tuple] = set()
    merged_relationships: list[dict] = []
    for relationship in graph_relationships + corpus["relationships"]:
        key = (
            relationship.get("source"),
            relationship.get("relationship"),
            relationship.get("finding_id"),
            relationship.get("related_entity")
            or relationship.get("entity_b")
            or relationship.get("entity_a"),
        )
        if key in relationship_keys:
            continue
        relationship_keys.add(key)
        merged_relationships.append(relationship)

    if not story_units and not merged_findings and not merged_relationships and not corpus["kg_entities"]:
        return None

    graph_sources = sorted({"newsletter_issues"} if story_units else set())
    graph_sources = sorted(set(graph_sources) | set(corpus["graph_sources"]) | set(graph_sources_from_model))
    source_trail = list(source_by_url.values())
    # Counts come from the live graph only. A published dossier's counts are a
    # snapshot of whatever the graph held the last time that entity made the
    # nightly top 25, which for most slugs is weeks ago, so folding them in
    # here would put a July number under a today headline.
    counts = {
        "story_units": len(story_units),
        "findings": max(len(merged_findings), int(graph_counts.get("findings") or 0)),
        "relationships": max(len(merged_relationships), int(graph_counts.get("relationships") or 0)),
        "sources": max(len(source_trail), int(graph_counts.get("sources") or 0)),
    }

    dossier = _load_public_dossier(kind="entity_dossier", slug=entity_slug, user=user)
    return {
        "kind": "entity",
        "slug": entity_slug,
        "dossier": dossier,
        "name": entity_name
        or (graph_detail or {}).get("name")
        or corpus["name"]
        or entity_slug.replace("-", " ").title(),
        "user": user,
        "status": "ready",
        "confidence": "source-backed" if story_units or source_trail else "corpus-backed",
        "counts": counts,
        "pagination": {
            "limit": int(graph_pagination.get("limit") or limit),
            "offset": int(graph_pagination.get("offset") or 0),
            "has_more": bool(graph_pagination.get("has_more")),
        },
        "story_units": story_units,
        "findings": merged_findings,
        "relationships": merged_relationships,
        "kg_entities": corpus["kg_entities"],
        "source_trail": source_trail,
        "issue_dates": issue_dates,
        "graph_sources": graph_sources,
        "total": len(story_units) + len(merged_findings) + len(merged_relationships),
        "limit": limit,
        "provenance": {
            "generated_by": "mindpattern.site_content.entity_reader+corpus_graph",
            "source_issue_dates": issue_dates,
            "graph_sources": graph_sources,
            "redaction_status": "passed",
            "ai_generated": False,
        },
    }


@router.get("/api/reports/{date}")
async def get_report(date: str, user: str = Query("ramsay")):
    """Public: get a single newsletter report by date."""
    # date becomes a glob and user a path part — validate both (audit:
    # path traversal via date=../../..)
    if _valid_date(date) is None or _safe_user(user) is None:
        return None
    reports_dir = REPORTS_DIR / user
    if not reports_dir.exists():
        return None

    target = _report_file_for_date(date=date, user=user)
    if target is None:
        return None

    text = _clean_report_markdown(target.read_text(errors="replace"))
    if not _is_public_report_content(text):
        return None
    title = _report_title_from_content(content=text, date=date, fallback_name=target.stem)

    return {
        "date": date,
        "filename": target.name,
        "title": title,
        "content": text,
    }


@router.get("/api/skill-domains")
async def get_skill_domains(user: str = Query("ramsay")):
    """Public: list distinct skill domains."""
    conn = get_memory_db(user)
    if conn is None:
        return []
    try:
        rows = conn.execute("SELECT DISTINCT domain FROM skills ORDER BY domain").fetchall()
        return [r["domain"] for r in rows]
    finally:
        conn.close()


@router.get("/healthz")
async def health():
    """Public: health check for the web server alone.

    A stale bot heartbeat is reported in the body and never fails the check.
    Fly does not restart a machine whose check fails, it stops routing to it,
    and the site has one machine. Until 2026-12-21 this returned 503 for a dead
    bot, which hid the site for about 120 hours in nine days. The bot now exits
    by itself (slack_bot/bot.py) and start.sh restarts it.
    """
    db_ok = False
    conn = get_memory_db()
    if conn is not None:
        try:
            conn.execute("SELECT 1").fetchone()
            db_ok = True
        except Exception:
            pass
        finally:
            conn.close()

    return {
        "status": "ok" if db_ok else "degraded",
        "timestamp": datetime.now().isoformat(),
        "database": "connected" if db_ok else "unavailable",
        "bot": "stale" if bot_heartbeat_stale() else "alive",
    }


# ── Private endpoints (require auth) ────────────────────────────


@router.get("/api/users", dependencies=[Depends(require_auth)])
async def get_users():
    """Private: user registry (contains email)."""
    if not USERS_FILE.exists():
        return {"users": []}

    try:
        data = json.loads(USERS_FILE.read_text())
        return data
    except (json.JSONDecodeError, Exception):
        return {"users": [], "error": "Failed to parse users.json"}


@router.post("/api/approval/submit", dependencies=[Depends(require_auth)])
async def submit_approval(payload: dict):
    """Private: create approval review for social posts.

    Expected payload:
        {
            "pipeline": "social",
            "stage": "gate2",
            "items": [
                {"platform": "x", "content": "...", "content_type": "post"},
                ...
            ]
        }
    """
    conn = get_memory_db()
    if conn is None:
        return {"error": "Database unavailable"}, 503

    pipeline = payload.get("pipeline", "social")
    stage = payload.get("stage", "gate2")
    items = payload.get("items", [])

    if not items:
        return {"error": "No items provided"}, 400

    import secrets
    token = secrets.token_urlsafe(24)

    try:
        cur = conn.execute(
            "INSERT INTO approval_reviews (pipeline, stage, token) VALUES (?, ?, ?)",
            (pipeline, stage, token),
        )
        review_id = cur.lastrowid

        for item in items:
            conn.execute(
                """INSERT INTO approval_items
                   (review_id, platform, content_type, content, image_url)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    review_id,
                    item.get("platform"),
                    item.get("content_type", "post"),
                    item.get("content", ""),
                    item.get("image_url"),
                ),
            )

        conn.commit()
        return {
            "review_id": review_id,
            "token": token,
            "status": "pending",
            "items_count": len(items),
        }
    finally:
        conn.close()


@router.post("/api/approval/decide/{token}", dependencies=[Depends(require_auth)])
async def decide_approval(token: str, payload: dict):
    """Private: approve/reject social posts.

    Expected payload:
        {
            "action": "approve" | "reject",
            "item_decisions": [
                {"item_id": 1, "status": "approved", "feedback": "..."},
                ...
            ]
        }
    For bulk action on all items, omit item_decisions.
    """
    conn = get_memory_db()
    if conn is None:
        return {"error": "Database unavailable"}, 503

    action = payload.get("action", "approve")
    if action not in ("approve", "reject"):
        return {"error": "action must be 'approve' or 'reject'"}, 400

    try:
        # Look up review by token
        review = conn.execute(
            "SELECT id, status FROM approval_reviews WHERE token = ?",
            (token,),
        ).fetchone()

        if not review:
            return {"error": "Review not found"}, 404

        if review["status"] != "pending":
            return {
                "error": f"Review already decided: {review['status']}",
                "status": review["status"],
            }

        review_id = review["id"]
        review_status = "approved" if action == "approve" else "rejected"
        now = datetime.now().isoformat()

        # Apply per-item decisions if provided
        item_decisions = payload.get("item_decisions")
        if item_decisions:
            for dec in item_decisions:
                item_id = dec.get("item_id")
                item_status = dec.get("status", review_status)
                feedback = dec.get("feedback")
                conn.execute(
                    "UPDATE approval_items SET status = ?, feedback = ? WHERE id = ? AND review_id = ?",
                    (item_status, feedback, item_id, review_id),
                )
        else:
            # Bulk: apply same status to all items
            conn.execute(
                "UPDATE approval_items SET status = ? WHERE review_id = ?",
                (review_status, review_id),
            )

        # Update the review itself
        conn.execute(
            "UPDATE approval_reviews SET status = ?, decided_at = ? WHERE id = ?",
            (review_status, now, review_id),
        )

        conn.commit()

        return {
            "review_id": review_id,
            "status": review_status,
            "decided_at": now,
        }
    finally:
        conn.close()


@router.get("/api/approval/status/{token}", dependencies=[Depends(require_auth)])
async def approval_status(token: str):
    """Private: poll approval state."""
    conn = get_memory_db()
    if conn is None:
        return {"error": "Database unavailable"}, 503

    try:
        review = conn.execute(
            "SELECT id, pipeline, stage, status, created_at, decided_at FROM approval_reviews WHERE token = ?",
            (token,),
        ).fetchone()

        if not review:
            return {"error": "Review not found"}, 404

        review_dict = dict(review)
        review_id = review["id"]

        # Fetch items
        items = conn.execute(
            "SELECT id, platform, content_type, content, image_url, status, feedback FROM approval_items WHERE review_id = ?",
            (review_id,),
        ).fetchall()
        review_dict["items"] = [dict(item) for item in items]

        return review_dict
    finally:
        conn.close()


# ── Pipeline-facing approval endpoints (no auth) ─────────────
#
# These endpoints match the URLs that social/approval.py calls:
#   POST /api/approvals       — submit a new approval request
#   GET  /api/approvals/{token} — poll for a decision
#
# The pipeline runs locally and cannot provide bearer tokens, so these
# are unauthenticated.  The dashboard UI uses the auth-protected
# /api/approval/* routes above for human reviewers.


@router.post("/api/approvals")
async def pipeline_submit_approval(payload: dict):
    """Pipeline-facing: create approval review from the social pipeline.

    Expected payload (from social/approval.py):
        {
            "gate_type": "topic" | "draft" | "engagement",
            "token": "<client-generated token>",
            "items": [...],
            "created_at": "..."
        }
    """
    from fastapi.responses import JSONResponse

    conn = get_memory_db()
    if conn is None:
        return JSONResponse({"error": "Database unavailable"}, status_code=503)

    gate_type = payload.get("gate_type", "draft")
    token = payload.get("token", "")
    items = payload.get("items", [])

    if not token:
        return JSONResponse({"error": "No token provided"}, status_code=400)
    if not items:
        return JSONResponse({"error": "No items provided"}, status_code=400)

    # Map gate_type to pipeline/stage for the approval_reviews table
    stage_map = {"topic": "gate1", "draft": "gate2", "engagement": "engagement"}
    stage = stage_map.get(gate_type, gate_type)

    try:
        # Ensure approval_reviews table exists (may not on first deploy)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS approval_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pipeline TEXT DEFAULT 'social',
                stage TEXT,
                token TEXT UNIQUE,
                status TEXT DEFAULT 'pending',
                created_at TEXT DEFAULT (datetime('now')),
                decided_at TEXT,
                selected_index INTEGER,
                feedback TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS approval_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                review_id INTEGER REFERENCES approval_reviews(id),
                platform TEXT,
                content_type TEXT DEFAULT 'post',
                content TEXT,
                image_url TEXT,
                status TEXT DEFAULT 'pending',
                feedback TEXT
            )
        """)

        cur = conn.execute(
            "INSERT INTO approval_reviews (pipeline, stage, token, created_at) VALUES (?, ?, ?, ?)",
            ("social", stage, token, payload.get("created_at", datetime.now().isoformat())),
        )
        review_id = cur.lastrowid

        for item in items:
            conn.execute(
                """INSERT INTO approval_items
                   (review_id, platform, content_type, content, image_url)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    review_id,
                    item.get("platform", ""),
                    item.get("content_type", "post"),
                    json.dumps(item) if not isinstance(item.get("content"), str) else item.get("content", ""),
                    item.get("image_url"),
                ),
            )

        conn.commit()
        return JSONResponse({
            "review_id": review_id,
            "token": token,
            "status": "pending",
            "items_count": len(items),
        }, status_code=201)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    finally:
        conn.close()


@router.get("/api/approvals/{token}")
async def pipeline_poll_approval(token: str):
    """Pipeline-facing: poll approval state (called by social/approval.py).

    Returns the review status and items. The pipeline checks for
    status != 'pending' to know when a decision has been made.
    """
    from fastapi.responses import JSONResponse

    conn = get_memory_db()
    if conn is None:
        return JSONResponse({"error": "Database unavailable"}, status_code=503)

    try:
        review = conn.execute(
            "SELECT id, pipeline, stage, status, created_at, decided_at, selected_index, feedback "
            "FROM approval_reviews WHERE token = ?",
            (token,),
        ).fetchone()

        if not review:
            return JSONResponse({"error": "Review not found"}, status_code=404)

        review_dict = dict(review)
        review_id = review["id"]

        # Fetch items
        items = conn.execute(
            "SELECT id, platform, content_type, content, image_url, status, feedback "
            "FROM approval_items WHERE review_id = ?",
            (review_id,),
        ).fetchall()
        review_dict["items"] = [dict(item) for item in items]

        return review_dict
    finally:
        conn.close()
