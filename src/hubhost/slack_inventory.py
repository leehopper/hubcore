"""The Slack mirror inventory format shared with the file-share reader."""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

import yaml

ARTIFACTS_VERSION = 2
INVENTORY_LABEL_CAP = 200  # prose-ish identity fields (name)
INVENTORY_TOKEN_CAP = 500  # machine identity fields (id/url/mimetype/…)
_BLOCK_DEPTH_CAP = 8  # untrusted blocks[] recursion bound

KIND_FILE = "slack_file"
KIND_URL = "url"
KINDS = (KIND_FILE, KIND_URL)

# Slack's angle link form in `text`: <url> or <url|label>. Deliberately NOT a bare
# URL scan — Slack auto-links what a human typed into the angle form, so a bare
# scan would only ever mine code blocks and prose for false occurrences.
_URL_ANGLE_RE = re.compile(r"<(https?://[^|>\s]+)(?:\|[^>]*)?>")
# Slack escapes exactly these three in message text (its documented set). Ordered
# so `&amp;lt;` decodes once, not twice.
_SLACK_ESCAPES = (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&"))
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
TS_RE = re.compile(r"\A\d{1,20}\.\d{1,20}\Z")
FILE_ID_RE = re.compile(r"\A[A-Za-z0-9]{3,64}\Z")
# Slack marks unreachable-by-definition attachments with these modes: a tombstone
# has no bytes at all and a hidden_by_limit file is past the workspace retention
# window. They ARE inventoried like every other occurrence — the sidecar reads this
# set and files them as a VISIBLE PERMANENT outcome without spending an API call.
# Dropping them at discovery would give a post whose only content is such a file no
# mirror at all, reproducing exactly the gap this code exists to close.
UNRETRIEVABLE_FILE_MODES = frozenset({"tombstone", "hidden_by_limit"})

# RFC 3986 unreserved + sub-delims, plus `%` so re-normalizing an ALREADY-encoded
# URL is idempotent: the normalized form is the durable occurrence identity and half
# the ledger key, so a mirror→ledger round-trip must not shift a single byte.
_PATH_SAFE = "/%:@-._~!$&'()*+,;="
_QUERY_SAFE = _PATH_SAFE + "?"


# ── small pure helpers ───────────────────────────────────────────────────────
def _text(value: Any, cap: int = INVENTORY_TOKEN_CAP) -> str | None:
    """One-line, control-stripped, capped. None when nothing survives — an absent
    key is honest; an empty string in the inventory is noise."""
    out = _CTRL_RE.sub(" ", str(value or "")).strip()
    return out[:cap] or None


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_bool(value: Any) -> bool | None:
    """Strict: only a real bool survives. None ⇒ absent or a shape we do not
    trust — never guessed from a truthy int/string (same posture as `_text`)."""
    return value if isinstance(value, bool) else None


def _unescape_slack(text: str) -> str:
    out = str(text or "")
    for token, char in _SLACK_ESCAPES:
        out = out.replace(token, char)
    return out


def _encode_host(host: str) -> str | None:
    """A non-ASCII hostname as IDNA/punycode. ASCII hosts are returned untouched (the
    IDNA codec rejects perfectly ordinary shapes like an underscore label, and this
    must never narrow what already works). None ⇒ the host cannot be encoded at all —
    an empty or over-long label — which also means it can never be resolved."""
    if host.isascii():
        return host
    try:
        return host.encode("idna").decode("ascii")
    except (UnicodeError, ValueError):
        return None


def normalize_url(raw: Any) -> str | None:
    """Durable URL identity: Slack escapes undone, scheme+host lowercased, host
    IDNA-encoded, path/query percent-encoded, FRAGMENT dropped, query KEPT (it is
    often the document selector). No rstrip of URL-legal trailing characters — that
    would mangle ids. None ⇒ not an
    absolute http(s) URL we will ever inventory.

    Encoding here rather than at fetch time is what keeps the lane alive: `http.client`
    raises UnicodeEncodeError/InvalidURL on a non-ASCII or C0-control byte in the
    request line, and that escapes the resolvers' `(URLError, TimeoutError, OSError)`
    tuple. Encoding makes an ordinary international URL genuinely WORK (an accented
    Wikipedia link fetches), and it is idempotent, so the identity is stable.

    A URL carrying userinfo (`https://user:pass@host/…`) is rejected outright: it
    would put a credential into vault frontmatter, and such URLs do not occur in
    ordinary Slack chatter."""
    candidate = _unescape_slack(str(raw or "")).strip()
    if not candidate:
        return None
    try:
        parts = urllib.parse.urlsplit(candidate)
    except ValueError:
        return None
    host = _encode_host((parts.hostname or "").lower())
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    if parts.username or parts.password:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    netloc = f"{host}:{port}" if port else host
    return urllib.parse.urlunsplit(
        (
            parts.scheme.lower(),
            netloc,
            urllib.parse.quote(parts.path, safe=_PATH_SAFE),
            urllib.parse.quote(parts.query, safe=_QUERY_SAFE),
            "",
        )
    )


# ── the occurrence model ───────────────────────────────────────
@dataclass(frozen=True)
class Occurrence:
    """One artifact AS REFERENCED BY ONE MESSAGE. `occ` is a display index only;
    the DURABLE identity is (msg_ts, kind, source_id): a DM occurrence and a
    channel occurrence of the same bytes stay distinct records."""

    occ: int
    kind: str
    msg_ts: str
    id: str | None = None
    name: str | None = None
    filetype: str | None = None
    mimetype: str | None = None
    size: int | None = None
    mode: str | None = None
    url: str | None = None
    # Self-diagnosis pair: the file's home team and
    # whether it is a non-Slack-hosted unfurl (mode="external"). FILE-kind only
    # (a URL occurrence has no Slack file identity to carry these on).
    team: str | None = None
    is_external: bool | None = None

    @property
    def source_id(self) -> str:
        return self.id or self.url or ""

    @property
    def label(self) -> str:
        return self.name or self.url or self.source_id or f"occ{self.occ}"

    def to_row(self) -> dict[str, Any]:
        row: dict[str, Any] = {"occ": int(self.occ), "kind": self.kind, "msg_ts": str(self.msg_ts)}
        if self.kind == KIND_FILE:
            for key in (
                "id",
                "name",
                "filetype",
                "mimetype",
                "size",
                "mode",
                "team",
                "is_external",
            ):
                value = getattr(self, key)
                if value is not None:
                    row[key] = value
        else:
            row["url"] = self.url
        return row

    @classmethod
    def from_row(cls, row: Any) -> Occurrence | None:
        """Inverse of to_row. None ⇒ the row is unusable (fail-closed: an
        unvalidated id/ts/url must never reach a path builder)."""
        if not isinstance(row, dict):
            return None
        kind = str(row.get("kind") or "")
        msg_ts = str(row.get("msg_ts") or "")
        occ = _as_int(row.get("occ"))
        if kind not in KINDS or occ is None or occ < 1 or not TS_RE.match(msg_ts):
            return None
        if kind == KIND_URL:
            url = normalize_url(row.get("url"))
            return cls(occ=occ, kind=kind, msg_ts=msg_ts, url=url) if url else None
        fid = str(row.get("id") or "")
        if not FILE_ID_RE.match(fid):
            return None
        return cls(
            occ=occ,
            kind=kind,
            msg_ts=msg_ts,
            id=fid,
            name=_text(row.get("name"), INVENTORY_LABEL_CAP),
            filetype=_text(row.get("filetype")),
            mimetype=_text(row.get("mimetype")),
            size=_as_int(row.get("size")),
            mode=_text(row.get("mode")),
            team=_text(row.get("team")),
            is_external=_as_bool(row.get("is_external")),
        )


# ── discovery — zero extra API calls, history/replies carry it ──
def message_files(msg: dict) -> list[dict]:
    """Identity-only rows for `msg["files"]`. Volatile fields (url_private*,
    permalink) are deliberately NOT inventoried — the sidecar re-reads them from
    `files.info` at fetch time, so the mirror never carries a stale download URL.

    UNRETRIEVABLE_FILE_MODES rows are inventoried too, carrying their `mode`: the
    sidecar turns that into a visible permanent outcome. Only a row whose id cannot
    be validated is dropped — that one can never be turned into a path at all.

    `team`/`is_external` ride alongside: absent or wrong-shaped ⇒ None, never guessed — the sidecar's
    cross-team/external-routing checks treat an unknown value as no verdict.
    The raw team key spelling is unverified, so `team` is
    read as the first-present of `source_team`, `user_team`, `team` — in that
    priority order; the captured field name stays `team` either way."""
    out: list[dict] = []
    for entry in (msg or {}).get("files") or []:
        if not isinstance(entry, dict):
            continue
        fid = str(entry.get("id") or "")
        mode = _text(entry.get("mode"))
        if not FILE_ID_RE.match(fid):
            continue
        out.append(
            {
                "id": fid,
                "name": _text(entry.get("name") or entry.get("title"), INVENTORY_LABEL_CAP),
                "filetype": _text(entry.get("filetype")),
                "mimetype": _text(entry.get("mimetype")),
                "size": _as_int(entry.get("size")),
                "mode": mode,
                "team": _text(entry.get("source_team") or entry.get("user_team") or entry.get("team")),
                "is_external": _as_bool(entry.get("is_external")),
            }
        )
    return out


def _block_urls(node: Any, depth: int = 0) -> list[str]:
    """URLs from `blocks[]` rich-text link elements. Depth-bounded: blocks are
    attacker-shaped input and nesting is unbounded in principle."""
    out: list[str] = []
    if depth > _BLOCK_DEPTH_CAP:
        return out
    if isinstance(node, list):
        for child in node:
            out.extend(_block_urls(child, depth + 1))
        return out
    if not isinstance(node, dict):
        return out
    if node.get("type") == "link" and node.get("url"):
        out.append(str(node["url"]))
    for key in ("elements", "element", "fields", "blocks"):
        if key in node:
            out.extend(_block_urls(node[key], depth + 1))
    return out


def message_urls(msg: dict) -> list[str]:
    """Normalized http(s) URLs on one message, order-preserving and deduped:
    `text` angle form, then `blocks[]` link elements, then legacy `attachments[]`
    unfurl targets."""
    raw: list[str] = list(_URL_ANGLE_RE.findall(str((msg or {}).get("text") or "")))
    raw.extend(_block_urls((msg or {}).get("blocks")))
    for att in (msg or {}).get("attachments") or []:
        if isinstance(att, dict):
            raw.extend(str(att[k]) for k in ("from_url", "original_url") if att.get(k))
    out: list[str] = []
    seen: set[str] = set()
    for candidate in raw:
        url = normalize_url(candidate)
        if url and url not in seen:
            seen.add(url)
            out.append(url)
    return out


def _ts_sort_key(msg: Any) -> float:
    try:
        return float(str((msg or {}).get("ts") or "0"))
    except (TypeError, ValueError):
        return 0.0


def discover_occurrences(messages: Iterable[dict]) -> list[Occurrence]:
    """Every attachment and URL on a thread, as occurrence rows.

    Order: messages ascending ts; within a message files first, then
    URLs, API order within each. Deduped across the THREAD by (kind, source_id) —
    the same artifact re-linked in a reply is one row, credited to the first
    message that carried it. `occ` is assigned last and is display-only.

    No cap: artifact paths support display positions beyond two digits. Silently
    truncating the inventory would be exactly the silent degradation this forbids."""
    rows: list[Occurrence] = []
    seen: set[tuple[str, str]] = set()
    for msg in sorted(messages or [], key=_ts_sort_key):
        if not isinstance(msg, dict):
            continue
        msg_ts = str(msg.get("ts") or "")
        if not TS_RE.match(msg_ts):
            continue
        for meta in message_files(msg):
            key = (KIND_FILE, str(meta["id"]))
            if key not in seen:
                seen.add(key)
                rows.append(Occurrence(occ=0, kind=KIND_FILE, msg_ts=msg_ts, **meta))
        for url in message_urls(msg):
            key = (KIND_URL, url)
            if key not in seen:
                seen.add(key)
                rows.append(Occurrence(occ=0, kind=KIND_URL, msg_ts=msg_ts, url=url))
    return [replace(row, occ=i) for i, row in enumerate(rows, start=1)]


# ── inventory serialize / parse ────────────────────────────────
def serialize_inventory(occs: Iterable[Occurrence]) -> str:
    """The inventory block appended INSIDE a mirror's frontmatter. `yaml.safe_dump`
    always — a hand-rolled emitter cannot be trusted with attacker-supplied file
    names. Emitted even for an empty inventory: `artifacts_version` is what the skip
    predicate compares, so an artifact-free thread must still carry it."""
    payload = {"artifacts_version": ARTIFACTS_VERSION, "artifacts": [o.to_row() for o in occs]}
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True, default_flow_style=False, width=4096)


def mirror_frontmatter(text: str) -> dict[str, Any]:
    """The LEADING `---` block of a mirror as a mapping. {} when the file has no
    frontmatter or the block does not parse.

    Fail-open, stated: a garbled mirror yields an EMPTY inventory, so the sidecar
    processes nothing from it (no fetch, no write) and the next re-render re-stamps
    it — strictly safer than guessing rows out of half-parsed YAML."""
    body = str(text or "")
    if not body.startswith("---\n"):
        return {}
    end = body.find("\n---\n", 4)
    if end == -1:
        return {}
    try:
        parsed = yaml.safe_load(body[4:end])
    except yaml.YAMLError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def read_inventory(fm: dict[str, Any]) -> tuple[int, list[Occurrence]]:
    """(artifacts_version, occurrences) from a parsed mirror frontmatter. Version 0
    ⇒ never stamped (or stamped by an older schema): the mirror needs a re-render
    before its artifacts exist at all."""
    version = _as_int((fm or {}).get("artifacts_version")) or 0
    rows = (fm or {}).get("artifacts")
    if not isinstance(rows, list):
        return version, []
    occs = [Occurrence.from_row(row) for row in rows]
    return version, [o for o in occs if o is not None]
