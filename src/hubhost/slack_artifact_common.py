"""Slack mirror inventories, artifact occurrences and capture reason classes.

Unreadable inventories yield no occurrences, and invalid rows are dropped.
Reason classification combines the extractor and Slack lane classes. Unknown reasons raise.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import yaml

from hubhost import artifact_state, extractor
from hubhost.cloud_urls import SURFACE_HTTPS_PUBLIC, classify_url
from hubhost.slack_inventory import KIND_URL, Occurrence

# ── raw namespace ──────────────────────────────────────────────
RAW_PREFIX = "raw/slack-artifacts/"
EXTRACT_SUFFIX = ".extract.md"
EXTRACT_TYPE = "slack-artifact"
SLUG_CAP = 40
RAW_PATH_RE = re.compile(r"\Araw/slack-artifacts/(ch|dm)/\d{4}/\d{2}/\d{2}/[a-z0-9]+-\d+\.\d+/occ\d{2,}-[a-z0-9._-]+\Z")
MIRROR_RE = re.compile(r"\Araw/slack/(ch|dm)/(\d{4})/(\d{2})/(\d{2})/([a-z0-9]+)-(\d{1,20}\.\d{1,20})\.md\Z")
_EXT_RE = re.compile(r"\A[a-z0-9]{1,8}\Z")

# ── outcome taxonomy — TWO axes, never conflated ───────────────

REASON_AUTH = "auth_error"
REASON_CANVAS_SCOPE = "missing_scope:canvases:read"
REASON_CANVAS_NOT_VISIBLE = "canvas_not_visible"
REASON_NETWORK = "network_error"
REASON_WEB_REQUEST = "web_request_failed"
REASON_UNRESOLVABLE_HOST = "unresolvable_host"
REASON_RATELIMITED = "ratelimited"
REASON_SLIDES_EXPORT = "slides_visual_export_unavailable"
REASON_UNSUPPORTED_SURFACE = "unsupported_surface"
REASON_OVERSIZE = "oversize"
REASON_FILTERED_PERSONAL = "filtered_personal"
# Secret findings stay blocked for the same bytes. Scanner and Git failures can retry.
REASON_CONTENT_BLOCKED = "content_blocked"
# A public surface answering 401/403 wants a login this token deliberately does
# not carry (authenticated third-party surfaces are unsupported) — a
# genuine no, not a re-auth gap, so it is PERMANENT and named distinctly from
# auth_error (which stays TRANSIENT for the Slack/Drive lanes).
REASON_CREDENTIALED_SURFACE = "unsupported_surface:credentialed"
# Cross-team Slack Connect file BYTES are unreachable from the reading side
# (the host team authorizes url_private/url_private_download, never the reader's) —
# Host-side export is the only automated path, so retrying this
# token forever would never heal. PERMANENT, named distinctly from auth_error.
REASON_CROSS_TEAM = "blocked_cross_team_host_owned"
# A person's decision, not a verdict on the bytes: they gave up on rows that reached
# ESCALATE_ATTEMPTS. The manual `--abandon-escalated` one-shot files
# this ruling reason; `--reset-permanent` requires its cohort to requeue rows.
REASON_ABANDONED = "abandoned_by_ruling"
REASON_ABANDONED_AUTO = "abandoned_auto"

BACKOFF_REASONS = frozenset(
    {
        REASON_AUTH,
        REASON_NETWORK,
        REASON_WEB_REQUEST,
        extractor.REASON_EXTRACTION,
        # The model can refuse one image every time while it reads the rest.
        extractor.REASON_IMAGE_MODEL,
        REASON_SLIDES_EXPORT,
    }
)
TRANSIENT_REASONS = extractor.TRANSIENT_REASONS | frozenset(
    {
        REASON_AUTH,
        REASON_NETWORK,
        REASON_WEB_REQUEST,
        REASON_RATELIMITED,
        REASON_SLIDES_EXPORT,
    }
)
PERMANENT_REASONS = extractor.PERMANENT_REASONS | frozenset(
    {
        REASON_CANVAS_SCOPE,
        REASON_CANVAS_NOT_VISIBLE,
        REASON_UNRESOLVABLE_HOST,
        REASON_UNSUPPORTED_SURFACE,
        REASON_OVERSIZE,
        REASON_FILTERED_PERSONAL,
        REASON_CONTENT_BLOCKED,
        REASON_CREDENTIALED_SURFACE,
        REASON_CROSS_TEAM,
        REASON_ABANDONED,
        REASON_ABANDONED_AUTO,
    }
)
CLASS_TRANSIENT = "transient"
CLASS_PERMANENT = "permanent"

ESCALATE_ATTEMPTS = 3

# ── citable extract frontmatter ────────────────────────────────
EXTRACT_REQUIRED_KEYS = (
    "type",
    "slack_channel",
    "slack_ts",
    "msg_ts",
    "occ_kind",
    "source_id",
    "name",
    "thread_mirror",
    "content_sha",
    "extractor",
    "captured",
)
# Historical partial/truncated markers remain readable until their extracts are repaired.
EXTRACT_OPTIONAL_KEYS = (
    "permalink",
    "mimetype",
    "filetype",
    "size",
    "mode",
    "object",
    "truncated",
    "partial",
    "pages",
    "sheets",
    "part",
    "next_part",
)
EXTRACT_KEY_ORDER = EXTRACT_REQUIRED_KEYS + EXTRACT_OPTIONAL_KEYS


def artifact_dir(mirror_relpath: str) -> str:
    """`raw/slack-artifacts/{ch|dm}/YYYY/MM/DD/<channel>-<parent_ts>` DERIVED from
    the parent mirror's own path — which is what makes sensitivity path-derived and
    deterministic: a DM artifact cannot land outside `…/dm/` by construction.
    Raises ValueError on anything that is not one of our mirror paths."""
    match = MIRROR_RE.match(str(mirror_relpath or ""))
    if not match:
        raise ValueError(f"not a slack mirror relpath: {mirror_relpath!r}")
    kind, year, month, day, channel, parent_ts = match.groups()
    return f"{RAW_PREFIX}{kind}/{year}/{month}/{day}/{channel}-{parent_ts}"


def is_dm_mirror(mirror_relpath: str) -> bool:
    return str(mirror_relpath or "").startswith("raw/slack/dm/")


def slugify(raw: str) -> str:
    """`[a-z0-9._-]{1,40}`, never leading/trailing `.` or `-`, never empty. The
    `occNN-` prefix the caller adds means a `..` inside a slug can never form a
    path component, so traversal is structurally impossible."""
    slug = re.sub(r"[^a-z0-9._-]+", "-", str(raw or "").lower())
    slug = re.sub(r"-{2,}", "-", slug).strip("-.")[:SLUG_CAP].strip("-.")
    return slug or "object"


def occurrence_paths(mirror_relpath: str, occ: Occurrence, ext: str, *, content_sha: str = "") -> tuple[str, str]:
    """Build paths with a minimum two-digit position and an optional version hash."""
    if int(occ.occ) < 1:
        raise ValueError(f"occurrence index {occ.occ} must be positive")
    stem = str(occ.label)
    suffix = ext if _EXT_RE.match(str(ext or "")) else "bin"
    if stem.lower().endswith(f".{suffix}"):
        stem = stem[: -(len(suffix) + 1)]
    slug = slugify(stem)
    # Reserve the extract suffix for the citable text, including repeated suffixes.
    while f"{slug}.{suffix}".endswith(EXTRACT_SUFFIX):
        slug = slug[: -len(".extract")].strip("-.") or "object"
    base = f"{artifact_dir(mirror_relpath)}/occ{int(occ.occ):02d}-{slug}"
    if content_sha:
        base = f"{base}-{content_sha[:12]}"
    paths = (f"{base}.{suffix}", f"{base}{EXTRACT_SUFFIX}")
    for rel in paths:
        if not RAW_PATH_RE.match(rel):
            raise ValueError(f"derived path escapes the artifact namespace: {rel!r}")
    return paths


def render_extract(fields: dict[str, Any], body: str) -> str:
    """The citable `.extract.md` pairs YAML frontmatter with the fence-escaped body.
    Raises ValueError if a required key is missing.
    Free-text fields must be sanitized by the CALLER (it owns `safe_header`)."""
    missing = [k for k in EXTRACT_REQUIRED_KEYS if not str(fields.get(k) or "").strip()]
    if missing:
        raise ValueError(f"extract frontmatter missing {missing}")
    ordered = {k: fields[k] for k in EXTRACT_KEY_ORDER if k in fields and fields[k] is not None}
    front = yaml.safe_dump(ordered, sort_keys=False, allow_unicode=True, default_flow_style=False, width=4096)
    return f"---\n{front}---\n\n{str(body or '').rstrip()}\n"


# ── artifact outcomes ───────────────────────────────────────────────────────
@dataclass
class Outcome(artifact_state.Outcome):
    """An artifact result with the Slack collector's rendering and DNS status."""

    static_html: bool = False
    host_not_found: bool = False


def ledger_key(mirror_relpath: str, occ: Occurrence) -> str:
    """`<mirror_relpath>::<msg_ts>::<kind>::<id|normalized url>` — the durable
    occurrence identity. The mirror relpath is part of the key on purpose:
    the same bytes posted in a channel and in a DM are two occurrences."""
    return f"{mirror_relpath}::{occ.msg_ts}::{occ.kind}::{occ.source_id}"


def reason_class(reason: str) -> str:
    """CLASS_TRANSIENT | CLASS_PERMANENT. RAISES on an unknown reason: a taxonomy
    typo silently filed as retryable (or as terminal) is precisely the conflation
    this split forbids."""
    if reason in TRANSIENT_REASONS:
        return CLASS_TRANSIENT
    if reason in PERMANENT_REASONS:
        return CLASS_PERMANENT
    raise ValueError(f"unknown outcome reason: {reason!r}")


def is_resolved(row: Any) -> bool:
    """True ⇒ this occurrence is done for good (extracted, or permanently
    unretrievable) and must not be re-fetched. Anything else — including a row
    with no recognizable state — is work."""
    return isinstance(row, dict) and str(row.get("state") or "") in (
        artifact_state.STATE_EXTRACTED,
        artifact_state.STATE_PERMANENT,
    )


def is_web_page(kind: str, address: str) -> bool:
    return kind == KIND_URL and classify_url(address)[0] == SURFACE_HTTPS_PUBLIC


def legacy_static_html(key: str, row: dict) -> bool:
    """Legacy web page rows used a failure reason even after saving readable text."""
    if row.get("reason") != extractor.REASON_HTML_DYNAMIC or not row.get("extract"):
        return False
    fields = key.split("::", 3)
    return len(fields) == 4 and is_web_page(fields[2], fields[3])


def summarize(bucket: dict) -> dict[str, int]:
    """Counts by state, including pending items past the escalation threshold."""
    counts = {"extracted": 0, "pending": 0, "permanent": 0, "escalated": 0, "static_html": 0}
    for key, row in (bucket or {}).items():
        if not isinstance(row, dict):
            continue
        state = str(row.get("state") or "")
        if legacy_static_html(key, row):
            counts["static_html"] += 1
            state = artifact_state.STATE_EXTRACTED
        if state not in counts:
            continue
        counts[state] += 1
        if state != artifact_state.STATE_PENDING:
            continue
        try:
            attempts = int(row.get("attempts", 0))
        except (TypeError, ValueError):
            continue  # Fail open for summaries of older or malformed ledger rows.
        if attempts >= ESCALATE_ATTEMPTS:
            counts["escalated"] += 1
    return counts


def status_detail(counts: dict[str, int]) -> str:
    """The `source_status.slack_artifacts` detail string."""
    static = counts.get("static_html", 0)
    legacy = f" · static text kept for {static} older HTML extracts" if static else ""
    return (
        f"extracted {counts.get('extracted', 0)} · "
        f"pending {counts.get('pending', 0)} "
        f"({counts.get('escalated', 0)} escalated) · "
        f"permanent {counts.get('permanent', 0)}{legacy}"
    )
