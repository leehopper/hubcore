"""Mirror allowlisted Slack threads and their artifact inventories.

Failures freeze the watermark barrier; bounded runs resume from durable threads.
Personal filters, deletion tombstones and the write gate protect mirrored data.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.web.slack_response import SlackResponse

from hubcore.versions import WITHHELD_ARTIFACTS_FIELD, WITHHELD_BODY
from hubhost import slack_identity
from hubhost import slack_inventory as sac
from hubhost.artifact_state import Capture
from hubhost.hub_git import dirty_paths
from hubhost.intake_allowlist import (
    default_channels,
    load_allowlist,
)
from hubhost.slack_agent_dm import (
    AGENT_DM_LOOKBACK_SECONDS,
    is_owner_file_message,
    owner_file_messages,
    with_agent_dms,
)
from hubhost.slack_client import slack_client as sdk_client
from hubhost.slack_coverage import ChannelFetch, RunFacts, run_findings
from hubhost.slack_identity import (
    MappingOptions,
    resolve_mirror_authors,
    safe_name,
    slack_user_names,
)
from hubhost.slack_settings import DM_ID, USER_ID, SlackOwner, SlackSettings
from hubhost.slack_text import scrub_field
from hubhost.untrusted_text import neutralize_fence, safe_header
from hubhost.vault_commit import (
    BUSY,
    FAILED,
    GITLEAKS_CONFIG,
    REFUSED,
    Committed,
    commit_held,
    held,
    secret_findings,
    vault_git,
)


@dataclass
class FetchRuntime:
    config: SlackSettings
    started: float | None
    budget: float
    bot_user_ids: set[str]
    names: dict[str, str] = field(default_factory=dict)
    uncommitted: set[str] | None = None
    lock_state: dict = field(default_factory=lambda: {"slept": 0.0, "waits": 0})


_runtime: ContextVar[FetchRuntime] = ContextVar("slack_fetch_runtime")


@contextlib.contextmanager
def fetch_context(config: SlackSettings, budget: float = 0) -> Iterator[None]:
    """Keep rendering, tool settings and the deadline scoped to one fetch."""
    token = _runtime.set(FetchRuntime(config, _MONOTONIC() if budget > 0 else None, budget, _load_bot_user_ids(config)))
    try:
        yield
    finally:
        _runtime.reset(token)


def load_author_names(config: SlackSettings) -> None:
    _runtime.get().names = slack_user_names(config.identity, config.users_cache, config.author_cache)


def display_name(sid: str) -> str:
    return slack_identity.display_name(sid, _runtime.get().names)


def resolve_mentions(text: str) -> str:
    return slack_identity.resolve_mentions(text, _runtime.get().names)


# ── constants ────────────────────────────────────────────────────────────────

NOCHANGE = "nochange"
SKIPPED = "skipped"
MESSAGE_SEPARATOR = "\n---\n\n"
THREAD_HEADING = "\n# Slack thread\n\n"

HISTORY_LIMIT = 200  # bounded read + has_more warn
REPLIES_LIMIT = 50
DETECT_WINDOW_DAYS = 30  # channel/DM activity window (any non-system message)
# Under a day, so the first run of each day looks again. A chat that wakes up is read by the next run.
DETECT_REFRESH = timedelta(hours=20)
DETECT_FORCE_AGE_DAYS = 14  # >14d (or missing/unparseable) cache ⇒ detection-first
DM_PROBE_LIMIT = 5  # DM activity probe page (small buffer past trailing system events)
LOOKBACK_SECONDS = 7 * 86400  # read floor = water - 7d
SEC_PER_DAY = 86400

# Typed source-gone. A source that answers with one of these
# Slack errors is STRUCTURALLY gone (deleted/archived/kicked) — retire it, never
# fail the run; every other RuntimeError stays transient (ratelimited, internal
# errors, transport) and keeps the errored + rc=1 contract. A tombstone is
# re-probed after TOMBSTONE_REPROBE_DAYS so a restored source heals itself.
SOURCE_GONE_ERRORS = {"channel_not_found", "is_archived", "not_in_channel"}
TOMBSTONE_REPROBE_DAYS = 7
TOMBSTONE_ALARM_RATIO = 0.2  # tombstoned share of the allowlist that trips the floor alarm

# Budget tuning. All seconds. The global soft budget is the
# scheduler's 3600s limit minus headroom; the per-source ceiling bounds any one
# giant source per tick (livelock/monopoly guard); CHUNK_SECONDS is the
# oldest-first walk window.
PER_SOURCE_BUDGET_SECONDS = 600
BACKFILL_MAX_MIRRORS = 300  # default --max-mirrors batch cap
MIN_SOURCE_BUDGET_SECONDS = 120  # don't START a new source with less than this left
CHUNK_SECONDS = 2 * SEC_PER_DAY
PARENT_REFRESH_SECONDS = 48 * 3600
# a concurrent vault committer holds .git/index.lock for
# sub-second windows, and an unretried commit would fail against it. Bounded twice: LOCK_RETRIES doubling
# backoffs per git call (15.5 s max/call) and LOCK_BUDGET_SECONDS of total
# sleep per run — a wedged/stale lock degrades to a visible error
# shape instead of eating the fetch budget (which leaves 1200 s of headroom).
LOCK_RETRIES = 5
LOCK_SLEEP_SECONDS = 0.5
LOCK_BUDGET_SECONDS = 120.0

_MONOTONIC = time.monotonic
_SLEEP = time.sleep  # ratelimited-retry seam
# Group DMs honor blocks on any member.
INCLUDE_MPIM = True

_ID_RE = re.compile(r"\A[A-Za-z0-9]+\Z")  # slack channel / dm / user id
_LABEL_RE = re.compile(r"\A[A-Za-z0-9_.-]+\Z")  # relaxed author label
_TS_RE = re.compile(r"\A\d{1,20}\.\d{1,20}\Z")  # slack message ts
_RELPATH_RE = re.compile(r"\A[a-z0-9/._-]+\.md\Z")  # charset for the mirror src

# The mirror-inventory schema version AND the switch that reopens skipped threads: bumping it
# re-renders every mirror exactly once.
ARTIFACTS_VERSION = sac.ARTIFACTS_VERSION
# Slack file modes whose bytes are unreachable BY DEFINITION — a `tombstone`
# upload has no bytes at all, a `hidden_by_limit` file is past the workspace
# retention window. The shared model inventories them so they become VISIBLE
# permanently-unretrievable occurrences instead of silent absences; the only thing
# this module does differently for them is say so in the mirror body
# (_artifact_body_lines). Pinned to the shared model's mode set.
UNAVAILABLE_FILE_MODES = frozenset({"tombstone", "hidden_by_limit"})


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def alarm(msg: str) -> None:
    """One delivered line on stdout, which hub-chat passes through as its own; also kept in the
    fetch log. Silent unless a source retired or the tombstone floor trips."""
    print(msg)


def _alarm_withheld(threads: Counter[str]) -> bool:
    if not threads:
        return False
    urls = list(threads)
    more = f" and {len(urls) - 5} more" if len(urls) > 5 else ""
    alarm(f"⚠ slack-fetch: {threads.total()} piece(s) newly withheld by the secret scan: {', '.join(urls[:5])}{more}")
    return True


def iso_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── crash-row redaction ──────────────────────────────────────────────────────
_QUERY_RE = re.compile(r"\?[^\s'\")]*")
_SECRET_RE = re.compile(
    r"(?i)\b(bearer|access_token|refresh_token|client_secret|authorization)\b"
    r"[\s=:]*(?:bearer\s+)?\S+"
)  # the inner `bearer` eats `Authorization: Bearer X`
# Slack bot/user/app tokens (xoxb-/xoxp-/xoxa-/…) carry no keyword
# _SECRET_RE looks for, so they get their own pattern.
_SLACK_TOKEN_RE = re.compile(r"xox[a-z]-[A-Za-z0-9-]+")


def _sanitize_msg(exc: BaseException | str, limit: int = 200) -> str:
    """One-line, secret-free exception text for the crash-row.
    Never a response body and never a URL query: presigned signatures and OAuth
    codes both ride `?…`, so every query is collapsed before truncation."""
    s = " ".join(str(exc).split())
    s = _QUERY_RE.sub("?<redacted>", s)
    s = _SECRET_RE.sub(r"\g<1>=<redacted>", s)
    s = _SLACK_TOKEN_RE.sub("<redacted>", s)
    return s[:limit]


def _exc_record(exc: BaseException | None) -> dict | None:
    """Real exception class + sanitized message for the crash row."""
    if exc is None:
        return None
    return {"class": type(exc).__name__, "msg": _sanitize_msg(exc)}


# ── budget ──────────────────────────────────────────────────────────────
def budget_left() -> float:
    """Seconds remaining against the run deadline. `_runtime.get().started is None` ⇒ unbudgeted ⇒
    +inf (direct run() calls; --budget-seconds 0). Cooperative — callers check at
    source / page / thread / probe boundaries, NEVER mid-write."""
    started = _runtime.get().started
    if started is None:
        return float("inf")
    return _runtime.get().budget - (_MONOTONIC() - started)


# ── forensics ───────────────────────────────────────────────────────────
def _append_fetch_log(config: SlackSettings, record: dict, keep: int = 400) -> None:
    """Append one JSON line to cache/intake/fetch-log.jsonl (gitignored), trimmed
    to the last `keep` lines, because the
    scheduler discards script stderr on exit-0. Atomic tmp+replace; caller gates
    on `not dry_run`. Written under the run flock when driven from main()."""
    p = config.cache_dir / "fetch-log.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if p.exists():
        try:
            lines = [ln for ln in p.read_text().splitlines() if ln.strip()]
        except OSError:
            lines = []
    lines.append(json.dumps(record, sort_keys=True))
    lines = lines[-keep:]
    tmp = Path(str(p) + ".tmp")
    tmp.write_text("\n".join(lines) + "\n")
    Path(tmp).replace(p)


# ── Slack API ────────────────────────────────────────────────────────────────
def slack_client(token: str) -> WebClient:
    return sdk_client(token, report_retry=log, sleep=_SLEEP)


class SlackReadError(RuntimeError):
    """A Slack API error code from a successful HTTP exchange."""

    def __init__(self, api: str, code: str) -> None:
        super().__init__(f"{api}: {code}")
        self.code = code


@contextlib.contextmanager
def _slack_errors(api: str) -> Iterator[None]:
    """Pass Slack error codes through without exposing the SDK response or request."""
    try:
        yield
    except SlackApiError as exc:
        status = exc.response.status_code
        if status != 200:
            raise RuntimeError(f"{api}: HTTP {status}") from None
        code = exc.response.get("error")
        if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", code):
            code = "unknown error"
        raise SlackReadError(api, code) from None
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"{api}: {type(exc).__name__}") from None


def _slack_get(api: str, client: WebClient, **params) -> SlackResponse:
    with _slack_errors(api):
        return client.api_call(api, params=params)


def _next_cursor(page: SlackResponse) -> str:
    metadata = page.get("response_metadata") or {}
    return str(metadata.get("next_cursor") or page.get("next_cursor") or "").strip()


def _slack_pages(
    api: str,
    client: WebClient,
    *,
    before_page: Callable[[], None] | None = None,
    require_cursor: bool = False,
    **params,
) -> Iterator[SlackResponse]:
    """Let the SDK advance cursors while callers decide whether a read is complete."""
    if before_page is not None:
        before_page()
    response = _slack_get(api, client, **params)
    seen: set[str] = set()
    with _slack_errors(api):
        for page in response:
            yield page
            cursor = _next_cursor(page)
            if not cursor:
                if require_cursor and page.get("has_more"):
                    raise RuntimeError(f"{api}: overflow, has_more without a cursor")
                return
            if cursor in seen:
                raise RuntimeError(f"{api}: overflow, cursor did not advance")
            seen.add(cursor)
            if before_page is not None:
                before_page()


# ── allowlist (pure) ─────────────────────────────────────────────────────────
def compile_personal_filter(phrases) -> list:
    """Compile `## personal-filter` phrases to word-bounded, case-insensitive,
    whitespace-flexible patterns. Precision-first: 'family' never matches
    'familiar'; multi-word phrases tolerate any whitespace run."""
    pats = []
    for phrase in phrases or []:
        p = re.escape(str(phrase).strip())
        if not p:
            continue
        p = re.sub(r"(\\ )+", r"\\s+", p)
        pats.append(re.compile(r"(?<!\w)" + p + r"(?!\w)", re.IGNORECASE))
    return pats


def _personal_filter_surfaces(msg) -> list[str]:
    """Every string of one message the filter must see: raw text, then each
    attachment NAME, then each link URL. Works on a render record and on a raw
    Slack message alike (both carry `files` rows with a `name`)."""
    out = [str((msg or {}).get("text", "") or "")]
    out.extend(str((f or {}).get("name") or "") for f in (msg or {}).get("files") or [])
    out.extend(str(u or "") for u in (msg or {}).get("links") or [])
    return out


def thread_matches_personal(messages, patterns) -> bool:
    """True iff any message in the thread hits a personal-filter pattern (raw
    values, pre-neutralization — the filter sees what the human wrote/attached).

    Scans attachment names and link URLs alongside text: the
    has_content widening means a DM message with NO text and one file named
    `private-document.xlsx`, or a bare link to a private page,
    produces a mirror whose body line AND frontmatter inventory carry exactly that
    name/URL, which is the class of text the filter exists to keep out of the vault. Text
    behaviour is unchanged, and channels are unaffected by construction: every call
    site passes `personal_res` for dm-kind sources only."""
    if not patterns:
        return False
    for m in messages:
        for value in _personal_filter_surfaces(m):
            if value and any(p.search(value) for p in patterns):
                return True
    return False


def resolve_channels(detected, pins, blocks) -> list[str]:
    """Effective public-channel set = (detected | pin) - block, sorted."""
    block = set(blocks)
    return sorted((set(detected) | set(pins)) - block)


def _is_user_id(x: str) -> bool:
    """A block token is a user id (vs a conversation id) iff it carries a Slack
    user prefix (U…, or W… on enterprise grid). Conversation ids are C/D/G."""
    return bool(x) and x[0] in ("U", "W")


def _u2d(dm_meta: dict) -> dict:
    """Counterpart U-id → im conversation id (the `## dm` force-include map)."""
    return {m["user"]: cid for cid, m in (dm_meta or {}).items() if m.get("kind") == "im" and m.get("user")}


def force_ids(allow: dict, dm_meta: dict) -> set:
    """Conversation ids the owner named explicitly — `## pin` channel ids + `## dm`
    force-includes (U-ids mapped U→D, unmappable tokens kept as-is). This is the
    tombstone ESCAPE HATCH: a named source is attempted every run, gone or not."""
    out = set(allow.get("pin") or [])
    u2d = _u2d(dm_meta)
    for fid in allow.get("dm") or []:
        out.add(u2d.get(fid, fid))
    return out


def resolve_dms(detected, force, blocks, dm_meta) -> list[str]:
    """Effective DM set = (detected | force) - block, block WINS. `detected` =
    active conversation ids; `force` = `## dm` entries (U-ids mapped U→D via
    `dm_meta`, D/G-ids passed as-is, unmappable logged + skipped); `blocks` match
    a conversation id OR an im counterpart U-id OR (armed) any mpim member U-id.
    A members-unresolved active mpim is EXCLUDED while any U-id block exists
    (fail CLOSED). mpims are excluded entirely unless INCLUDE_MPIM."""
    block_set = set(blocks)
    blocked_users = {b for b in block_set if _is_user_id(b)}
    u2d = _u2d(dm_meta)
    forced: set[str] = set()
    for fid in force:
        if fid in dm_meta:  # already a conversation id (D/G)
            forced.add(fid)
        elif fid in u2d:  # a counterpart U-id → its im D-id
            forced.add(u2d[fid])
        else:
            log(f"[slack] force-include {fid} unmappable to a DM conversation — skipped")
    out: set[str] = set()
    for cid in set(detected) | forced:
        meta = dm_meta.get(cid, {})
        kind = meta.get("kind")
        if kind == "mpim" and not INCLUDE_MPIM:
            continue
        if cid in block_set:  # block by conversation id
            continue
        if kind == "im" and meta.get("user") in block_set:  # block by counterpart U
            continue
        if kind == "mpim":
            members = meta.get("members")
            if members is not None:
                if any(m in block_set for m in members):  # block by member U
                    continue
            elif blocked_users:  # unresolved + U-block ⇒ fail closed
                log(f"[slack] mpim {cid} members unresolved + U-id block present — excluded")
                continue
        out.add(cid)
    return sorted(out)


# ── Activity detection (daily, cached) ────────────────────────────────────
def _enumerate_memberships(client: WebClient) -> dict[str, str]:
    """List joined public and private channels. DM membership is separate."""
    return {
        c["id"]: str(c.get("name") or "")
        for page in _slack_pages(
            "users.conversations",
            client,
            types="public_channel,private_channel",
            limit=200,
            exclude_archived="true",
        )
        for c in page.get("channels", [])
    }


# ── DM detection (im/mpim enumeration + any-traffic activity) ─────────────────
def _load_bot_user_ids(config: SlackSettings) -> set[str]:
    """Read known bot authors, including Slackbot, whose cache entry can have is_bot=False."""
    ids = {"USLACKBOT"}
    try:
        for u in json.loads(config.users_cache.read_text()):
            if isinstance(u, dict) and u.get("is_bot") is True and isinstance(user := u.get("id"), str):
                ids.add(user)
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        pass
    return ids


def _enumerate_dms(client: WebClient, bot_ids: set) -> dict:
    """Classify by Slack's DM flags so group slugs are never mistaken for IDs."""
    out: dict[str, dict] = {}
    for page in _slack_pages("users.conversations", client, types="im,mpim", limit=200, exclude_archived="true"):
        for c in page.get("channels", []):
            cid = c.get("id")
            if not cid:
                continue
            if c.get("is_im"):
                user = c.get("user")
                if c.get("is_user_deleted") or user in bot_ids:
                    continue
                out[cid] = {"kind": "im", "user": user}
            elif c.get("is_mpim"):
                out[cid] = {"kind": "mpim", "user": None}
    return out


def _mpim_members(client: WebClient, gid: str) -> list:
    """Member U-ids of one mpim (conversations.members; mpims are ≤~9 members, one
    page). Called only when INCLUDE_MPIM. Raises on API failure — the caller leaves
    the mpim members-unresolved so resolve_dms fails CLOSED against a U-id block."""
    page = _slack_get("conversations.members", client, channel=gid, limit=200)
    return [m for m in page.get("members", []) if m]


def load_detect_cache(config: SlackSettings) -> dict:
    try:
        d = json.loads((config.cache_dir / "allowlist.json").read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def known_dms(config: SlackSettings, named: Iterable[str]) -> dict:
    """Who is in each direct message, from detection and, for the named ones it missed, the channel directory."""
    found = load_detect_cache(config).get("dm_meta", {})
    return _with_forced_dm_metadata(config, list(named), found if isinstance(found, dict) else {})


def _with_forced_dm_metadata(config: SlackSettings, force: list[str], dm_meta: dict) -> dict:
    """Use the channel directory for explicitly named direct DMs missing from detection."""
    missing = {cid for cid in force if DM_ID.fullmatch(cid) and cid not in dm_meta}
    if not missing:
        return dm_meta
    try:
        rows = json.loads(config.channels_cache.read_text())
    except (OSError, ValueError):
        return dm_meta
    if not isinstance(rows, list):
        return dm_meta
    bots = _load_bot_user_ids(config)
    fallback = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("im") is not True or row.get("is_user_deleted"):
            continue
        cid, user = str(row.get("id", "")), str(row.get("user", ""))
        if cid in missing and USER_ID.fullmatch(user) and user not in bots:
            fallback[cid] = {"kind": "im", "user": user}
    return dm_meta | fallback


def save_detect_cache(config: SlackSettings, data: dict) -> None:
    p = config.cache_dir / "allowlist.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    data = dict(data)
    data["detect_rule"] = config.detect_rule
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    Path(tmp).replace(p)


def detect_is_stale(config: SlackSettings, cache: dict, now: datetime) -> bool:
    # Policy changes must take effect without waiting for the daily refresh.
    if cache.get("detect_rule") != config.detect_rule:
        return True
    ref = cache.get("refreshed")
    if not ref or "detected" not in cache or "detected_dms" not in cache:
        return True  # schema-version guard: a channels-only v1 cache is stale for DMs
    try:
        when = datetime.fromisoformat(str(ref))
    except ValueError:
        return True
    return (now - when) >= DETECT_REFRESH


def _detect_force_first(
    config: SlackSettings, cache: dict, now: datetime, force_age_days: int = DETECT_FORCE_AGE_DAYS
) -> bool:
    """Detection takes the budget bulk FIRST (sources take the leftover) when
    the cache is missing/unparseable OR older than 14d (= infinitely stale).
    Otherwise a stale-but-recent cache lets sources run first and a
    due refresh resume on the leftover."""
    ref = cache.get("refreshed")
    if cache.get("detect_rule") != config.detect_rule or not ref or "detected" not in cache:
        return True
    try:
        when = datetime.fromisoformat(str(ref))
    except ValueError:
        return True
    return (now - when) >= timedelta(days=force_age_days)


def _build_detect_cache(config: SlackSettings, detected_ch, detected_dms, dm_meta, prior_cache, force, blocks) -> dict:
    """Compute cache changes from a complete scan of the post-block allowlist."""
    prior_ch = set(prior_cache.get("detected", []))
    current_eff = set(resolve_dms(detected_dms, force, blocks, _with_forced_dm_metadata(config, force, dm_meta)))
    out = {
        "detected": sorted(detected_ch),
        "refreshed": iso_now(),
        "adds": sorted(set(detected_ch) - prior_ch),
        "removals": sorted(prior_ch - set(detected_ch)),
        "detected_dms": sorted(detected_dms),
        "dm_meta": dm_meta,
        "dm_adds": [],
        "dm_removals": [],
    }
    if "detected_dms" not in prior_cache:  # first widened refresh — baseline
        out["dm_baseline"] = len(current_eff)
    else:
        pm = prior_cache.get("dm_meta", {})
        prior_eff = set(
            resolve_dms(
                prior_cache.get("detected_dms", []),
                force,
                blocks,
                _with_forced_dm_metadata(config, force, pm if isinstance(pm, dict) else {}),
            )
        )
        out["dm_adds"] = sorted(current_eff - prior_eff)
        out["dm_removals"] = sorted(prior_eff - current_eff)
    return out


# ── Resumable detection (per-probe budget + complete-only promotion) ───────
def _load_draft(config: SlackSettings) -> dict:
    """Discard drafts whose membership names or probes used an older policy."""
    try:
        d = json.loads((config.cache_dir / "allowlist.json.draft").read_text())
        if not isinstance(d, dict):
            return {}
        if d.get("detect_rule") != config.detect_rule:
            return {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    return d


def _save_draft(config: SlackSettings, draft: dict) -> None:
    p = config.cache_dir / "allowlist.json.draft"
    p.parent.mkdir(parents=True, exist_ok=True)
    draft = dict(draft)
    draft["detect_rule"] = config.detect_rule
    tmp = Path(str(p) + ".tmp")
    tmp.write_text(json.dumps(draft, indent=2, sort_keys=True))
    Path(tmp).replace(p)


def _delete_draft(config: SlackSettings) -> None:
    (config.cache_dir / "allowlist.json.draft").unlink(missing_ok=True)


def run_detection(  # legacy size; a split is its own change
    client: WebClient,
    config: SlackSettings,
    now: datetime,
    force,
    blocks,
    dry_run: bool,
) -> tuple[dict | None, str]:
    """Daily detection, budget-checked PER PROBE and checkpointed to a draft
    (cache/intake/allowlist.json.draft, atomic). Promotion to the detection cache happens
    ONLY from a COMPLETE scan — a partial draft never fabricates removals.
    Returns (cache|None, status):
      'promoted' — full scan done, the detection cache written, draft cleared (cache != None);
      'resumed'  — budget cut mid-scan, draft saved, prior detection cache untouched;
      'failed'   — enumeration RuntimeError (caller degrades to pins+force).
    A draft abandoned mid-tick resumes next tick; the prior cache stays live and
    untouched throughout. dry_run suppresses every write (draft + promotion)."""
    draft = _load_draft(config)
    prior = load_detect_cache(config)
    floor = now.timestamp() - DETECT_WINDOW_DAYS * SEC_PER_DAY

    def _defer() -> tuple[None, str]:
        if not dry_run:
            _save_draft(config, draft)
        return None, "resumed"

    # phase 1 — channel memberships (enumeration; failure ⇒ degrade)
    if "membership" not in draft:
        if budget_left() <= 0.0:
            return _defer()
        try:
            draft["membership"] = _enumerate_memberships(client)
        except RuntimeError as exc:
            log(f"[slack] detection enumerate memberships failed ({exc})")
            return None, "failed"

    # phase 2 — channel activity probes (resume: skip already-probed cids)
    cp = draft.setdefault("channel_probe", {})
    probe_errors = draft.setdefault("channel_probe_errors", {})
    defaults = default_channels(draft["membership"], config.coverage_segments, config.coverage_aliases)
    for cid in sorted(draft["membership"]):
        if cid in defaults:
            cp[cid] = True
            probe_errors.pop(cid, None)
            continue
        if cid in cp and cid not in probe_errors:
            continue
        if budget_left() <= 0.0:
            return _defer()
        try:
            hist = _slack_get(
                "conversations.history",
                client,
                channel=cid,
                oldest=f"{floor:.6f}",
                limit=HISTORY_LIMIT,
            )
            probe_errors.pop(cid, None)
            # Only human posts count as channel activity.
            cp[cid] = any(
                "subtype" not in m and not m.get("bot_id") and m.get("user") for m in hist.get("messages", [])
            )
        except RuntimeError as exc:
            log(f"[slack] detect history {cid} failed ({exc}) — error retained")
            cp[cid] = False  # fail-open: keep the fetch set unchanged, retain the error below
            probe_errors[cid] = _sanitize_msg(exc)

    # phase 3 — DM enumeration (failure ⇒ degrade)
    if "dm_map" not in draft:
        if budget_left() <= 0.0:
            return _defer()
        try:
            draft["dm_map"] = _enumerate_dms(client, _load_bot_user_ids(config))
        except RuntimeError as exc:
            log(f"[slack] detection enumerate dms failed ({exc})")
            return None, "failed"
    dm_map = draft["dm_map"]
    considered = {cid: m for cid, m in dm_map.items() if m["kind"] == "im" or INCLUDE_MPIM}

    # phase 4 — DM activity probes
    dp = draft.setdefault("dm_probe", {})
    for cid in sorted(considered):
        if cid in dp:
            continue
        if budget_left() <= 0.0:
            return _defer()
        try:
            hist = _slack_get(
                "conversations.history",
                client,
                channel=cid,
                oldest=f"{floor:.6f}",
                limit=DM_PROBE_LIMIT,
            )
            dp[cid] = any("subtype" not in m for m in hist.get("messages", []))
        except RuntimeError as exc:
            log(f"[slack] detect dm {cid} failed ({exc}) — inactive")
            dp[cid] = False
    detected_dms = {cid for cid, active in dp.items() if active}

    # phase 5 — mpim members (active mpims only; unresolved sentinel = fail-closed)
    mm = draft.setdefault("mpim_members", {})
    if INCLUDE_MPIM:
        for cid in sorted(detected_dms):
            if dm_map.get(cid, {}).get("kind") != "mpim" or cid in mm:
                continue
            if budget_left() <= 0.0:
                return _defer()
            try:
                mm[cid] = _mpim_members(client, cid)
            except RuntimeError as exc:
                log(f"[slack] mpim members {cid} failed ({exc}) — unresolved (fail-closed)")
                mm[cid] = None

    # ── COMPLETE scan → build cache + promote ────────────────────────────────
    detected_ch = {cid for cid, active in cp.items() if active}
    dm_meta: dict[str, dict] = {}
    for cid, m in dm_map.items():
        label = display_name(m["user"]) if m["kind"] == "im" and m.get("user") else cid
        entry = {"kind": m["kind"], "user": m.get("user"), "label": label}
        if mm.get(cid) is not None:
            entry["members"] = mm[cid]
        dm_meta[cid] = entry
    out = _build_detect_cache(config, detected_ch, detected_dms, dm_meta, prior, force, blocks)
    out["membership"] = sorted(draft["membership"])
    out["channel_probe_errors"] = probe_errors
    if not dry_run:
        save_detect_cache(config, out)
        _delete_draft(config)
    return out, "promoted"


# ── High-water cursor (cache/intake/) ────────────────────────────────────────
def load_water(config: SlackSettings) -> dict:
    try:
        return {k: float(v) for k, v in json.loads((config.cache_dir / "high-water.json").read_text()).items()}
    except (OSError, json.JSONDecodeError, ValueError, AttributeError):
        return {}


def save_water(config: SlackSettings, water: dict) -> None:
    p = config.cache_dir / "high-water.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(water, indent=2, sort_keys=True))
    Path(tmp).replace(p)


def read_floor(water_ts: float, now: datetime, *, agent_dm: bool = False) -> float:
    """Recheck water minus lookback; cold sources start thirty days back."""
    w = float(water_ts or 0.0)
    if w <= 0.0:
        return now.timestamp() - 30 * SEC_PER_DAY
    lookback = AGENT_DM_LOOKBACK_SECONDS if agent_dm else LOOKBACK_SECONDS
    return max(0.0, w - lookback)


def active_older_parents(client: WebClient, source_floors: dict[str, float], now: datetime) -> dict[str, set[str]]:
    """Use indexed recent replies to find threads outside the history read.

    An edit to an old reply alone needs a Slack Events API signal to surface here.
    """
    parents: dict[str, set[str]] = {}
    if not source_floors:
        return parents
    since = now - timedelta(seconds=LOOKBACK_SECONDS)
    since_ts = since.timestamp()
    # Slack's date filter is day-granular. Include a day for timezone differences.
    after = (since - timedelta(days=1)).date().isoformat()
    page = 1
    while True:
        if budget_left() <= 0:
            raise RuntimeError("run budget exhausted")
        result = _slack_get(
            "search.messages",
            client,
            query=f"is:thread after:{after}",
            sort="timestamp",
            sort_dir="asc",
            count=100,
            page=page,
        )["messages"]
        if not isinstance(result, dict):
            raise RuntimeError("search.messages: missing results")
        for match in result["matches"]:
            cid = match["channel"]["id"]
            if cid not in source_floors:
                continue
            reply_ts = float(match["ts"])
            if reply_ts < since_ts:
                continue
            # Legacy search puts the parent timestamp in the reply permalink.
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(match.get("permalink", "")).query)
            pts = match.get("thread_ts") or params.get("thread_ts", [""])[0]
            if _TS_RE.fullmatch(pts) and float(pts) < min(source_floors[cid], reply_ts):
                parents.setdefault(cid, set()).add(pts)
        if page >= result["paging"]["pages"]:
            return parents
        page += 1


def is_bot_blocked(msg: dict) -> bool:
    return msg.get("bot_id") in _runtime.get().config.blocked_bots


SYSTEM_SUBTYPES = frozenset(
    {
        "channel_archive",
        "channel_convert_to_private",
        "channel_convert_to_public",
        "channel_join",
        "channel_leave",
        "channel_name",
        "channel_posting_permissions",
        "channel_purpose",
        "channel_topic",
        "channel_unarchive",
        "ekm_access_denied",
        "group_archive",
        "group_join",
        "group_leave",
        "group_name",
        "group_purpose",
        "group_topic",
        "group_unarchive",
        "message_deleted",
        "pinned_item",
        "reminder_add",
        "unpinned_item",
    }
)


def _automated_notice(channel: str, messages: list[dict]) -> bool:
    runtime = _runtime.get()
    # An app can post on a person's behalf, so a bot ID alone doesn't identify the author.
    return (
        channel not in runtime.config.agent_dm_ids
        and bool(messages)
        and all(
            message.get("subtype") in SYSTEM_SUBTYPES
            or (message.get("bot_id") and (not (user := message.get("user")) or str(user) in runtime.bot_user_ids))
            for message in messages
        )
    )


# ── typed source-gone tombstones (cache/intake/) ─────────────────────────
# A SOURCE-level record — unrelated to the per-thread DM deletion tombstone
# (render_tombstone), which redacts a mirror file the read DID return. This one
# says "the source itself no longer answers" and takes the cid out of the
# denominator until the allowlist names it (`## pin`/`## dm`) or a re-probe succeeds.
def load_tombstones(config: SlackSettings) -> dict:
    """{cid: {kind, reason, first_seen, last_seen, name?}}. Fail-open to empty —
    an unreadable/corrupt file must never wedge every source out of the run."""
    try:
        d = json.loads((config.cache_dir / "source-tombstones.json").read_text())
        return {k: v for k, v in d.items() if isinstance(v, dict)} if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError, AttributeError):
        return {}


def save_tombstones(config: SlackSettings, tombs: dict) -> None:
    p = config.cache_dir / "source-tombstones.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(tombs, indent=2, sort_keys=True) + "\n")
    Path(tmp).replace(p)


def record_tombstone(tombs: dict, cid: str, kind: str, reason: str, when: str, name: str | None = None) -> bool:
    """Upsert the typed record; True iff this is the FIRST tombstoning of `cid`
    (the retirement line + floor alarm fire once, not every run). A re-tombstone
    refreshes `last_seen` ONLY — first_seen/reason/kind are the retirement record."""
    rec = tombs.get(cid)
    if isinstance(rec, dict) and rec.get("first_seen"):
        rec["last_seen"] = when
        return False
    rec = {"kind": kind, "reason": reason, "first_seen": when, "last_seen": when}
    if name:
        rec["name"] = name
    tombs[cid] = rec
    return True


def reprobe_due(rec: dict, now: datetime, reprobe_days: int = TOMBSTONE_REPROBE_DAYS) -> bool:
    """True when a tombstone's `last_seen` is older than reprobe_days ⇒ attempt the
    source once more this run. An absent/unparseable stamp is DUE (a malformed
    record must never retire a source permanently)."""
    try:
        when = datetime.fromisoformat(str(rec.get("last_seen")))
        return (now - when) >= timedelta(days=reprobe_days)
    except (ValueError, TypeError, AttributeError):
        return True


def partition_tombstoned(
    sources, tombs: dict, forced: set, now: datetime, reprobe_days: int = TOMBSTONE_REPROBE_DAYS
) -> tuple[list, list]:
    """(kept, excluded_cids) over the resolved [(kind, cid)] source list. A
    tombstoned cid is excluded UNLESS it was pinned or forced (escape hatch) or its re-probe
    is due. Exclusion happens BEFORE the loop so `sources_total` is the honest
    attempted denominator; detection re-adding a cid does NOT resurrect it."""
    kept, excluded = [], []
    for kind, cid in sources:
        rec = tombs.get(cid)
        if not rec or cid in forced or reprobe_due(rec, now, reprobe_days):
            kept.append((kind, cid))
        else:
            excluded.append(cid)
    return kept, excluded


def tombstone_ratio(tomb_count: int, allowlist_size: int) -> float:
    """Tombstoned share of the resolved allowlist. A 0-size allowlist carrying live
    tombstones is 1.0 (all selected sources are gone) — never a ZeroDivisionError."""
    if allowlist_size <= 0:
        return 1.0 if tomb_count else 0.0
    return tomb_count / allowlist_size


# ── artifact discovery (zero extra API calls) ──────────────
# Thin, named delegations to slack_artifact_common: the sidecar reads back exactly
# what is stamped here, so the occurrence model, URL normalization, file filtering
# and the yaml serializer must have ONE implementation. These
# wrappers exist only so the call sites below read in this module's vocabulary.
#
# They are NOT total: a payload shape the shared model does not expect (e.g. a
# scalar where Slack always sends a list) raises out of them. That is handled, not
# ignored — every caller assembles a thread through `_thread_records`, whose two
# call sites fail CLOSED and VISIBLE: the thread is left non-durable / the
# re-stamp errors, so the next run re-reads it, rather than a mirror landing with
# a silently empty inventory that the unchanged-thread latch would then freeze in place.
def msg_files(msg: dict) -> list[dict]:
    """Identity-only rows for `msg["files"]`. conversations.history/replies ALREADY
    carry full file metadata, so discovery costs zero extra API calls."""
    return sac.message_files(msg)


def msg_links(msg: dict) -> list[str]:
    """Normalized, order-preserving, de-duplicated http(s) URLs on one message —
    `text` angle form + `blocks[]` rich-text links + legacy `attachments[]`."""
    return sac.message_urls(msg)


def build_inventory(messages) -> list[sac.Occurrence]:
    """Thread occurrences (RAW Slack messages in, `sac.Occurrence` rows out) in
    order: messages ascending ts, files before urls, API order within,
    deduped across the thread by (kind, source_id). Identity only — status lives in
    the sidecar's ledger lane, so a status flap can never re-dirty a mirror."""
    return sac.discover_occurrences(messages or [])


def _artifacts_fingerprint(occs) -> str:
    """12-hex sha256 over occurrence identities (kind + source_id, in order).

    Stamped for the PARENT message only. The unchanged-thread skip runs BEFORE
    conversations.replies, so the parent's artifacts are the only ones knowable
    there — a file added to an OLD parent busts the latch, while a file added
    inside a reply is caught by reply_count / latest_reply. An EDIT that attaches
    a file to an existing reply is the same blindspot the existing parent-only
    `parent_hash` already carries; it is bounded, not new."""
    blob = "\n".join(f"{o.kind}\t{o.source_id}" for o in occs or [])
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def parent_fingerprint(msg: dict) -> str:
    """`_artifacts_fingerprint` over ONE message's own occurrences (the stamp)."""
    return _artifacts_fingerprint(build_inventory([msg]))


# ── mirror derivation + render (pure, input-validated) ───────────────────────
def mirror_relpath(kind: str, channel: str, parent_ts: str, dt: datetime) -> str:
    """raw/slack/{ch|dm}/YYYY/MM/DD/<channel-lower>-<ts>.md. Charset-validated to
    the src charset [a-z0-9/._-]; raises ValueError on any unsafe id/ts so a
    crafted id can never escape the mirror tree."""
    if kind not in ("ch", "dm"):
        raise ValueError(f"bad kind: {kind!r}")
    if not _ID_RE.match(str(channel)):
        raise ValueError(f"unsafe channel: {channel!r}")
    if not _TS_RE.match(str(parent_ts)):
        raise ValueError(f"unsafe ts: {parent_ts!r}")
    rel = f"raw/slack/{kind}/{dt.year:04d}/{dt.month:02d}/{dt.day:02d}/{channel.lower()}-{parent_ts}.md"
    if not _RELPATH_RE.match(rel):
        raise ValueError(f"unsafe mirror path derived: {rel!r}")
    return rel


def permalink(channel: str, parent_ts: str) -> str:
    return f"{_runtime.get().config.workspace_url}/archives/{channel}/p{str(parent_ts).replace('.', '')}"


def render_slack_frontmatter(  # legacy size; a split is its own change
    channel: str,
    parent_ts: str,
    author: str,
    captured: str,
    *,
    redacted: bool = False,
    latest_reply=None,
    reply_count=None,
    parent_hash=None,
    replies_incomplete: bool = False,
    parent_artifacts_hash: str | None = None,
    automated_notice: bool = False,
) -> str:
    if not _ID_RE.match(str(channel)):
        raise ValueError(f"unsafe channel: {channel!r}")
    if not _TS_RE.match(str(parent_ts)):
        raise ValueError(f"unsafe ts: {parent_ts!r}")
    a = str(author or "unknown")
    if not _LABEL_RE.match(a):
        a = "unknown"  # never echo an unvalidated author into a trusted YAML line
    lines = [
        "---",
        f"slack_channel: {channel}",
        f"slack_ts: '{parent_ts}'",
        f"permalink: {permalink(channel, parent_ts)}",
        f"author: {a}",
        f"captured: {captured}",
        "type: slack-thread",
    ]
    # Reply-count stamps (trusted API provenance). reply_count is the RAW
    # API value — NEVER len(messages) (bot-filter consistency). Stamped only
    # when provided (a bare 4-arg call / tombstone emits none — no shape drift).
    if reply_count is not None:
        lines.append(f"reply_count: {int(reply_count)}")
        if not replies_incomplete:
            lines.append("replies_paged: true")
    if latest_reply is not None and _TS_RE.match(str(latest_reply)):
        lines.append(f"latest_reply: '{latest_reply}'")
    if parent_hash is not None:
        lines.append(f"parent_hash: {parent_hash}")
    if replies_incomplete:
        lines.append("replies_incomplete: true")  # partial mirror — skip can't latch
    if redacted:
        lines.append("redacted: true")
    if parent_artifacts_hash is not None:
        lines.append(f"parent_artifacts_hash: {parent_artifacts_hash}")
    if automated_notice:
        lines.append("automated_notice: true")
    lines.append("---")
    return "\n".join(lines) + "\n"


def _artifact_body_lines(files, links) -> str:
    """Static identity lines standing in for a TEXT-LESS message's body, so a
    file-only post produces a real mirror instead of vanishing. Identity ONLY — no status, no fetched content; the
    retrieval sidecar owns everything else. Names and URLs are attacker-
    influenceable and this is the body region, so they are safe_header'd exactly
    like every other body-adjacent field (the byte-exact copy the sidecar
    dereferences lives in the frontmatter inventory, un-neutralized).

    An attachment in an UNAVAILABLE_FILE_MODES mode is named as unavailable rather
    than as a pending fetch: it is inventoried on purpose (a permanently
    unretrievable object is evidence, not absence — the sidecar files it as a
    visible PERMANENT outcome), but the mirror must never imply bytes are coming."""
    out = []
    for f in files or []:
        name = safe_header(str(f.get("name") or f.get("id") or "file"), cap=sac.INVENTORY_LABEL_CAP)
        ftype = safe_header(str(f.get("filetype") or ""), cap=40)
        mode = str(f.get("mode") or "")
        suffix = f" ({ftype})" if ftype else ""
        if mode in UNAVAILABLE_FILE_MODES:
            suffix += f" — unavailable at source ({mode})"
        out.append(f"- attachment: {name}{suffix}")
    out.extend(f"- link: {safe_header(str(u), cap=sac.INVENTORY_TOKEN_CAP)}" for u in links or [])
    return "\n".join(out)


def _render_message_block(message: dict) -> str:
    """One message inside the mirror body. Author display + text are
    attacker-influenceable ⇒ neutralized here; the scaffold is trusted.
    A message with no text falls back to its artifact identity lines."""
    author_id = message["author_id"]
    who = safe_header(message["author_label"] or author_id or "unknown", cap=120)
    aid = author_id if _LABEL_RE.match(str(author_id or "")) else "unknown"
    body = neutralize_fence(resolve_mentions(message["text"] or "")).rstrip()
    body = body.replace("\r\n", "\n").replace("\r", "\n")
    body = re.sub(r"(?m)^(?=---$|\*\*[^\n]*\([A-Za-z0-9_.:-]+\) — [^\n]+\*\*[^\S\n]*$)", r"\\", body)
    if not body:
        body = _artifact_body_lines(message.get("files"), message.get("links")) or "_(no message text)_"
    edited_iso = message.get("edited_iso")
    edit_stamp = f" · edited {edited_iso}" if edited_iso else ""
    return f"**{who} ({aid}) — {message['ts_iso']}{edit_stamp}**\n\n{body}\n"


def render_tombstone(channel: str, parent_ts: str, author: str, captured: str) -> str:
    fm = render_slack_frontmatter(channel, parent_ts, author, captured, redacted=True)
    return (
        fm + "\n# Slack thread\n\n"
        "_This DM thread was deleted at the source and has been redacted; "
        "the mirror is retained as a same-id tombstone._\n"
    )


def _parent_hash(text: str) -> str:
    """Hash the neutralized parent text so an edit at any age triggers a refresh."""
    neutral = neutralize_fence(resolve_mentions(text or "")).rstrip()
    return hashlib.sha256(neutral.encode("utf-8")).hexdigest()[:12]


def _fm_lines(path: Path) -> list[str] | None:
    """TOP-LEVEL lines of a mirror's LEADING frontmatter block. Indented lines and
    list items are dropped: the block ends in a nested `artifacts:`
    mapping whose row keys (`name`, `id`, `mode`, …) must never be mistaken for a
    top-level stamp. None ⇒ absent file or no leading block."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return None
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 4)
    if end == -1:
        return None
    return [ln for ln in text[4:end].split("\n") if ln and not ln[0].isspace() and not ln.startswith("-") and ":" in ln]


def _read_prior_stamp(path: Path) -> dict | None:
    """Extract the skip keys (latest_reply/reply_count/parent_hash/
    replies_incomplete + the artifacts_version/parent_artifacts_hash) from
    an existing mirror's LEADING frontmatter block (our own well-formed render).
    None ⇒ the file is absent or has no frontmatter — a skip can never latch onto a
    missing/garbled mirror."""
    lines = _fm_lines(path)
    if lines is None:
        return None
    out = {
        "latest_reply": None,
        "reply_count": None,
        "parent_hash": None,
        "replies_incomplete": False,
        "artifacts_version": None,
        "parent_artifacts_hash": None,
    }
    for line in lines:
        k, _, v = line.partition(":")
        k, v = k.strip(), v.strip()
        if k == "latest_reply":
            out["latest_reply"] = v.strip("'\"") or None
        elif k == "reply_count":
            with contextlib.suppress(ValueError):
                out["reply_count"] = int(v)
        elif k == "parent_hash":
            out["parent_hash"] = v or None
        elif k == "replies_incomplete":
            out["replies_incomplete"] = v.lower() == "true"
        elif k == "artifacts_version":
            # An unparseable version reads as absent, so the mirror re-renders.
            with contextlib.suppress(ValueError):
                out["artifacts_version"] = int(v)
        elif k == "parent_artifacts_hash":
            out["parent_artifacts_hash"] = v or None
    return out


def read_mirror_identity(path: Path) -> dict | None:
    """Backfill target index: (slack_channel, slack_ts, artifacts_version,
    redacted) straight off a mirror's frontmatter. No raw API JSON is persisted
    anywhere, so the mirror itself IS the re-walk target. None ⇒ not one of our
    mirrors (no leading block, or missing the identity keys)."""
    lines = _fm_lines(path)
    if lines is None:
        return None
    out: dict = {
        "slack_channel": None,
        "slack_ts": None,
        "artifacts_version": None,
        "reply_count": 0,
        "redacted": False,
    }
    for line in lines:
        k, _, v = line.partition(":")
        k, v = k.strip(), v.strip().strip("'\"")
        if k in ("slack_channel", "slack_ts"):
            out[k] = v or None
        elif k in ("artifacts_version", "reply_count"):
            with contextlib.suppress(ValueError):
                out[k] = int(v)
        elif k == "redacted":
            out["redacted"] = v.lower() == "true"
    if not (out["slack_channel"] and out["slack_ts"]):
        return None
    return out


def dm_tombstone_targets(existing_relpaths, seen_parent_ts, floor_ts: float) -> list:
    """DM mirror files whose parent_ts is inside the read window but were NOT seen
    this run ⇒ deleted at source. Returns the relpaths to tombstone. Pure — the
    caller only invokes it when the window read was COMPLETE (no truncation, no
    budget/ceiling cut, no barrier freeze), so a paginated-off / un-reached thread
    is never mistaken for a deletion."""
    out = []
    for rel in existing_relpaths:
        m = re.search(r"-(\d{1,20}\.\d{1,20})\.md\Z", str(rel))
        if not m:
            continue
        ts = float(m.group(1))
        if ts >= float(floor_ts) and m.group(1) not in seen_parent_ts:
            out.append(rel)
    return out


# ── git (primary tree, main) ───────────
def git(vault: Path, *args: str) -> subprocess.CompletedProcess:
    return vault_git(vault, *args, bin_dir=_runtime.get().config.bin_dir)


def _reset_lock_state() -> None:
    """Zero the per-run lock-retry accounting (run() start + tests)."""
    _runtime.get().lock_state.update(slept=0.0, waits=0)


def _lock_suffix() -> str:
    """` lock_waits=N` for the run log and status detail — empty on a clean run,
    so uncontended surfaces stay byte-identical (goldens included)."""
    n = _runtime.get().lock_state["waits"]
    return f" lock_waits={n}" if n else ""


def _status_detail(t: dict, sources_done: int, sources_total: int, budget_exit: bool) -> str:
    """The run's status detail for the fetch log. The `partial=… budget-exit` evidence precedes
    the lock suffix, so a clipped render loses `lock_waits`, never the partial-run evidence."""
    detail = (
        f"added={t['added']} tombstoned={t['tomb']} blocked={t['blocked']} "
        f"errored={t['errored']} source_gone={t['source_gone']} "
        f"filtered={t['filtered']} skipped={t['skipped']}"
    )
    if budget_exit:
        detail += f" partial=sources {sources_done}/{sources_total} budget-exit"
    return detail + _lock_suffix()


def _git_locked(vault: Path, *args: str, exempt: bool = False) -> subprocess.CompletedProcess:
    """git() with a bounded .git/index.lock retry. Retries
    ONLY lock contention — a concurrent committer's transient hold, whatever
    the schedule says; every other failure returns
    untouched on the first attempt. Sleeps ride the _SLEEP seam and are
    bounded per call (LOCK_RETRIES doublings) and per run
    (LOCK_BUDGET_SECONDS), so a wedged stale lock stays fail-visible.
    exempt=True (failure-path CLEANUP only) skips the run-cap check — the
    cap-exhausted band is exactly where a failed commit leaves our path
    staged, and staged residue makes every other capture job refuse to commit
    until the next heal; still bounded, because once the cap is gone
    the ADD fails safe (nothing staged ⇒ no cleanup to retry)."""
    r = git(vault, *args)
    if r.returncode == 0 or "index.lock" not in ((r.stdout or "") + (r.stderr or "")):
        return r
    _runtime.get().lock_state["waits"] += 1
    delay = LOCK_SLEEP_SECONDS
    for _ in range(LOCK_RETRIES):
        if not exempt and _runtime.get().lock_state["slept"] + delay > LOCK_BUDGET_SECONDS:
            return r
        _SLEEP(delay)
        _runtime.get().lock_state["slept"] += delay
        r = git(vault, *args)
        if r.returncode == 0 or "index.lock" not in ((r.stdout or "") + (r.stderr or "")):
            return r
        delay *= 2
    return r


def heal_kill_residue(vault: Path, dry_run: bool) -> list[str]:
    """Startup self-heal: a timeout SIGKILL between `git add` and
    `git commit` leaves OUR mirror file staged, and the other capture jobs, which
    refuse to commit over a foreign staged file, then stop until it is cleared.
    Unstage ONLY staged paths under raw/slack/ — our own namespace; anything else
    is foreign and left alone. Reset only
    unstages; worktree content is never touched (the next collect re-mirrors it
    from the un-advanced watermark). Dry-run performs NO index reset — an index
    mutation is a write. Returns the healed relpaths."""
    r = git(vault, "diff", "--cached", "--name-only")
    if r.returncode != 0:
        return []
    ours = [p for p in (r.stdout or "").splitlines() if p.startswith("raw/slack/")]
    if not ours:
        return []
    if dry_run:
        log(f"[slack] dry-run: would unstage {len(ours)} kill-residue path(s)")
        return []
    with held(_runtime.get().config.publish_lock):
        r = git(vault, "reset", "-q", "HEAD", "--", *ours)
    if r.returncode == 0:
        log(
            f"[slack] unstaged {len(ours)} kill-residue path(s) from a prior "
            f"interrupted run: {', '.join(ours[:3])}{'…' if len(ours) > 3 else ''}"
        )
        return ours
    log(f"[slack] kill-residue unstage FAILED: {r.stderr.strip()[:200]}")
    return []


def _atomic_write(p: Path, text: str) -> None:
    """tmp-write + os.replace so a SIGKILL / a concurrent reader
    never sees a torn mirror body. On replace failure the tmp is cleaned (no
    residue) and the prior file is left byte-identical (re-raises for the caller)."""
    tmp = Path(str(p) + ".tmp")
    try:
        tmp.write_text(text)
        Path(tmp).replace(p)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _canon_captured(text: str) -> str | None:
    """Normalize the capture timestamp and ignore the notice stamp in leading frontmatter.

    Body text must compare verbatim so a message edit stays visible. Incomplete frontmatter
    returns None so the caller compares the original bytes.
    """
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 4)
    if end == -1:
        return None
    lines = text[:end].split("\n")
    found = False
    for i, ln in enumerate(lines):
        if ln.startswith("captured:"):
            lines[i] = "captured: <normalized>"
            found = True
    if not found:
        return None
    return "\n".join(line for line in lines if line != "automated_notice: true") + text[end:]


def _eq_modulo_captured(prior: str, text: str) -> bool:
    """Compare mirrors apart from their capture timestamp and notice stamp."""
    cp, ct = _canon_captured(prior), _canon_captured(text)
    if cp is None or ct is None:
        return prior == text
    return cp == ct


def _uncommitted_mirrors(vault: Path) -> set[str]:
    runtime = _runtime.get()
    if runtime.uncommitted is None:
        runtime.uncommitted = dirty_paths(vault, "raw/slack/")
    return runtime.uncommitted


def write_and_commit(vault: Path, rel: str, text: str, msg: str, dry_run: bool) -> Committed:
    """Preserve the existing mirror if only its capture timestamp or notice stamp differs."""
    config = _runtime.get().config
    with contextlib.nullcontext() if dry_run else held(config.publish_lock):
        path = vault / rel
        if path.is_symlink() or not path.resolve().is_relative_to(vault.resolve()):
            return Committed(FAILED, "mirror path is outside the capture tree or is a symlink")
        prior = path.read_text(errors="replace") if path.exists() else None
        if prior is not None and _eq_modulo_captured(prior, text):
            if rel not in _uncommitted_mirrors(vault):
                return Committed(NOCHANGE)
            # A process can stop after writing the mirror and before committing it.
            text = prior
        if dry_run:
            return Committed()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            _atomic_write(path, text)
        except OSError as exc:
            return Committed(FAILED, f"write {str(exc)[:200]}")
        outcome = commit_held(vault, [rel], msg, bin_dir=config.bin_dir)
        if outcome.ok:
            uncommitted = _runtime.get().uncommitted
            if uncommitted is not None:
                uncommitted.discard(rel)
            return outcome

        if prior is None:
            path.unlink(missing_ok=True)
        else:
            with contextlib.suppress(OSError):
                _atomic_write(path, prior)
        # HEAD clears staged residue without copying an uncommitted blob back over the rollback.
        _git_locked(vault, "checkout", "HEAD", "--", rel, exempt=True)
        return outcome


@dataclass(frozen=True)
class MirrorResult(Committed):
    withheld_blocks: int = 0
    withheld_artifacts: int = 0
    newly_withheld: int = 0
    read_error_code: str = ""

    @property
    def withheld(self) -> int:
        return self.withheld_blocks + self.withheld_artifacts

    @property
    def withholding_summary(self) -> str:
        return f"blocks={self.withheld_blocks} inventory_entries={self.withheld_artifacts}"

    @property
    def diagnostic(self) -> str:
        if self.reason == REFUSED and self.withheld:
            return f"{self.said} after withholding {self.withholding_summary}"
        return self.said

    def record_new(self, threads: Counter[str], channel: str, parent: str) -> None:
        if self.newly_withheld:
            threads[permalink(channel, parent)] += self.newly_withheld


def _withheld_messages(blocks: Iterable[str]) -> Counter[str]:
    """Match placeholders by author ID and original rendered time across rewrites."""
    stamps: Counter[str] = Counter()
    for block in blocks:
        header, _, body = block.partition("\n\n")
        if body == WITHHELD_BODY:
            stamp = header.rpartition(" (")[2].removesuffix("**").partition(" · edited ")[0]
            stamps[stamp] += 1
    return stamps


def _render_thread_mirror(
    frontmatter: str,
    blocks: list[str],
    inventory: list[sac.Occurrence],
    withheld_artifacts: int = 0,
) -> str:
    stamps = frontmatter.removesuffix("---\n")
    if withheld_artifacts:
        # The count can deduplicate alerts without retaining a withheld entry's identity.
        stamps += f"{WITHHELD_ARTIFACTS_FIELD}: {withheld_artifacts}\n"
    # Keep the inventory version even if every entry was withheld.
    return stamps + sac.serialize_inventory(inventory) + "---\n" + THREAD_HEADING + MESSAGE_SEPARATOR.join(blocks)


def _write_thread_mirror(  # Commit inputs and independently scanned thread pieces.
    vault: Path,
    rel: str,
    frontmatter: str,
    messages: list[dict],
    inventory: list[sac.Occurrence],
    msg: str,
    dry_run: bool,
) -> MirrorResult:
    """Use the normal commit gate and try withholding after a refusal rolls back."""
    try:
        blocks = [_render_message_block(message) for message in messages]
        text = _render_thread_mirror(frontmatter, blocks, inventory)
    except (ValueError, OSError) as exc:
        return MirrorResult(FAILED, f"render {type(exc).__name__}: {exc}")
    first = write_and_commit(vault, rel, text, msg, dry_run)
    if first.reason != REFUSED:
        return MirrorResult(first.reason, first.said, first.rules)

    path = vault / rel
    try:
        entries = [sac.serialize_inventory([entry]) for entry in inventory]
        flagged = secret_findings(blocks + entries, vault / GITLEAKS_CONFIG, bin_dir=_runtime.get().config.bin_dir)
        if not flagged:
            return MirrorResult(first.reason, first.said, first.rules)
        prior = path.read_text(errors="replace") if path.exists() else ""
    except (OSError, ValueError):  # Fail closed with the original refusal.
        return MirrorResult(first.reason, first.said, first.rules)

    flagged_blocks = [index for index in flagged if index < len(blocks)]
    for index in flagged_blocks:
        header = blocks[index].partition("\n\n")[0]
        blocks[index] = f"{header}\n\n{WITHHELD_BODY}"
    kept = [entry for index, entry in enumerate(inventory, len(blocks)) if index not in flagged]
    withheld_artifacts = len(inventory) - len(kept)
    text = _render_thread_mirror(frontmatter, blocks, kept, withheld_artifacts)
    outcome = write_and_commit(vault, rel, text, msg, dry_run)
    if not outcome.ok:
        refused = outcome.reason == REFUSED
        return MirrorResult(
            outcome.reason,
            outcome.said,
            outcome.rules,
            withheld_blocks=len(flagged_blocks) if refused else 0,
            withheld_artifacts=withheld_artifacts if refused else 0,
        )

    previous = _withheld_messages(prior.partition(THREAD_HEADING)[2].split(MESSAGE_SEPARATOR))
    current = _withheld_messages(blocks[index] for index in flagged_blocks)
    previous_artifacts = sac.mirror_frontmatter(prior).get(WITHHELD_ARTIFACTS_FIELD, 0)
    if not isinstance(previous_artifacts, int):
        previous_artifacts = 0
    newly_withheld = (current - previous).total() + max(0, withheld_artifacts - previous_artifacts)
    result = MirrorResult(
        withheld_blocks=len(flagged_blocks),
        withheld_artifacts=withheld_artifacts,
        newly_withheld=newly_withheld,
    )
    log(f"[slack] withheld pieces in {rel} after secret scan ({result.withholding_summary})")
    return result


# ── per-source collect + mirror ──────────────────────────────────────────────
def _msg_record(msg: dict) -> dict:
    """Render record for one message. `msg_ts`/`files`/`links` are the
    inventory carriers — identity only, discovered from the payload we already
    hold (no extra API call)."""
    ts = msg.get("ts", "0")
    edited_ts = (msg.get("edited") or {}).get("ts")
    edited_iso = (
        datetime.fromtimestamp(float(edited_ts), UTC).isoformat().removesuffix("+00:00") + "Z" if edited_ts else None
    )
    author_id = msg.get("user", "") or ("bot:" + str(msg.get("bot_id")) if msg.get("bot_id") else "")
    aid = author_id if _LABEL_RE.match(str(author_id)) else "unknown"
    return {
        "author_label": display_name(msg.get("user", "")) if msg.get("user") else aid,
        "author_id": aid,
        "ts_iso": datetime.fromtimestamp(float(ts), UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "edited_iso": edited_iso,
        "text": msg.get("text", ""),
        "msg_ts": str(ts),
        "files": msg_files(msg),
        "links": msg_links(msg),
    }


def _record_has_content(rec: dict) -> bool:
    """A record earns a body block when it carries text OR any artifact."""
    return bool(rec.get("text") or rec.get("files") or rec.get("links"))


def _thread_records(msgs, parent_ts: str) -> tuple[list[dict], list[dict]]:
    """(render records, raw messages) for one thread, parent first.

    THE single discovery site for a thread — both callers wrap it in a
    fail-CLOSED guard, so a malformed payload can never produce a half-discovered
    mirror. Bot-blocked messages are dropped; a message with neither text nor
    artifacts earns no body block (artifacts alone are content). The
    PARENT stays in the raw list even when it earns no block, so its own artifacts
    are always inventoried and its fingerprint always computable."""
    records: list[dict] = []
    raw: list[dict] = []
    for m in msgs:
        if is_bot_blocked(m):
            continue
        rec = _msg_record(m)
        keep = _record_has_content(rec)
        if keep:
            records.append(rec)
        if keep or str(m.get("ts")) == parent_ts:
            raw.append(m)
    return records, raw


@dataclass
class SourceResult:
    """Per-source outcome of collect_channel. `complete` = walked to now with no
    budget/ceiling cut AND no barrier freeze (the tombstone-sweep gate)."""

    added: int = 0
    nochange: int = 0
    withheld: int = 0
    newly_withheld: Counter[str] = field(default_factory=Counter)
    blocked: int = 0
    errored: int = 0
    filtered: int = 0
    skipped: int = 0  # skipped_unchanged (replies-skip)
    handled: int = 0  # parents processed (non-skip), latched ones included
    worked: int = 0  # parents that cost REAL work (non-skip, non-latched)
    # — the --max-mirrors unit. A unchanged-thread latch costs nothing (no replies call, no
    # render, no write), so charging it to the batch would let run 2 of a campaign
    # spend its whole budget re-walking threads run 1 already stamped: the campaign
    # could never converge and phase B would be starved of budget forever.
    history_calls: int = 0
    replies_calls: int = 0
    seen: set = field(default_factory=set)
    complete: bool = False
    budget_cut: bool = False
    ceiling_cut: bool = False
    cap_cut: bool = False  # --max-mirrors batch cap (backfill only; always False on a tick)
    frozen: bool = False
    error: str = ""


def fetch_thread_replies(client: WebClient, cid: str, pts: str, res: SourceResult | None = None) -> list[dict]:
    """A partial fetch never counts as a completed thread at the watermark barrier."""

    def before_page() -> None:
        if budget_left() <= 0:
            if res is not None:
                res.budget_cut = True
            raise RuntimeError("replies deferred by run budget")
        if res is not None:
            res.replies_calls += 1

    return [
        msg
        for page in _slack_pages(
            "conversations.replies",
            client,
            before_page=before_page,
            require_cursor=True,
            channel=cid,
            ts=pts,
            limit=REPLIES_LIMIT,
        )
        for msg in page.get("messages", [])
    ]


def collect_channel(  # legacy size; a split is its own change
    client: WebClient,
    vault: Path,
    config: SlackSettings,
    kind: str,
    cid: str,
    water: dict,
    now: datetime,
    dry_run: bool,
    personal_res: list | None = None,
    *,
    floor_override: float | None = None,
    persist_water: bool = True,
    max_threads: int | None = None,
    agent_user: str | None = None,
) -> SourceResult:
    """Mirror in-window threads of one source with barrier checkpointing,
    bounded reads (fast path → chunked oldest-first walk under a per-source
    ceiling), idempotent writes across capture and notice stamps, and reply reads only when a thread changed.

    Water advances ONLY along the contiguous ascending-parent_ts prefix of DURABLE
    outcomes (saved, unchanged, filtered or queued for refusal recovery). The first errored
    parent freezes the barrier for the rest of the source — later threads still
    commit (idempotent) but water NEVER crosses the gap, so the next run re-reads
    from it. Parent ts ONLY reaches water — NEVER a reply ts. Water is saved
    after each durable thread (SIGKILL-survival; replaces the per-source
    save).

    `water` is the shared mutable high-water dict — mutated + persisted here so a
    kill anywhere keeps every prior source's progress. dry_run persists nothing.

    Backfill seams — all three default to today's exact behaviour, so a
    normal tick is byte-identical: `floor_override` replaces the water-7d read
    floor with a campaign floor; `persist_water=False` keeps the barrier walking
    an in-memory dict and NEVER touches cache/intake/high-water.json;
    `max_threads` caps the parents that cost REAL work per batch (`res.worked`, so
    a free unchanged-thread latch never consumes the batch — that is what makes a batched
    campaign converge; it sets `cap_cut`, which — like every other cut — makes the
    source NOT `complete`, so a capped source can never trigger a DM tombstone
    sweep).

    `agent_user` marks the agent DM: only the owner's messages that carry files are mirrored."""
    res = SourceResult()
    prior_water = float(water.get(cid, 0.0))
    floor = (
        read_floor(prior_water, now, agent_dm=agent_user is not None)
        if floor_override is None
        else float(floor_override)
    )
    now_ts = now.timestamp()
    source_start = _MONOTONIC()
    st = {"barrier": prior_water, "frozen": False}  # barrier state, persists across chunks

    def _ceiling_tripped() -> bool:
        return (_MONOTONIC() - source_start) > PER_SOURCE_BUDGET_SECONDS

    def _advance(pts_f: float) -> None:
        b = max(st["barrier"], pts_f)
        if b != st["barrier"] or cid not in water:
            st["barrier"] = b
            water[cid] = b
            if not dry_run and persist_water:
                save_water(config, water)  # atomic per-thread checkpoint

    def _handle(parent: dict) -> str:
        """Process one parent. Returns 'durable' | 'latched' | 'nondurable' |
        'skip' (skip = not a thread: bot / out-of-window / no content — barrier
        untouched; latched = the fast path: durable AND free, so it advances the
        barrier exactly like 'durable' but never consumes a --max-mirrors batch)."""
        pts = parent.get("ts", "0")
        latest_reply_raw = parent.get("latest_reply")
        lr_f = float(latest_reply_raw or 0.0) if latest_reply_raw else 0.0
        in_window = float(pts) >= floor or lr_f >= floor
        if not in_window:
            return "skip"
        res.seen.add(pts)  # A skipped parent still exists at the source.
        if is_bot_blocked(parent):
            return "skip"
        api_reply_count = int(parent.get("reply_count", 0) or 0)  # RAW API value — never len(messages)
        if agent_user is not None and api_reply_count == 0 and not is_owner_file_message(parent, agent_user, msg_files):
            return "skip"
        # parent discovery — needed BEFORE the has_content decision and
        # before the predicate. Fails CLOSED + VISIBLE: an unmodelled
        # payload leaves the thread non-durable (barrier freezes, next run re-reads
        # it) rather than mirroring it with a silently empty inventory that the
        # latch would then freeze in place forever.
        try:
            parent_files = msg_files(parent)
            parent_links = msg_links(parent)
            parent_fp = parent_fingerprint(parent)
        except Exception as exc:
            res.error = _sanitize_msg(exc)
            res.errored += 1
            log(f"[slack] artifact discovery {cid}/{pts} failed ({type(exc).__name__}: {exc}) — thread deferred")
            return "nondurable"
        # a file-only / link-only post used to produce NO mirror at all.
        has_content = bool(parent.get("text")) or api_reply_count > 0 or bool(parent_files) or bool(parent_links)
        if not has_content:
            return "skip"
        try:
            dt = datetime.fromtimestamp(float(pts), UTC)
            rel = mirror_relpath(kind, cid, pts, dt)
        except (ValueError, OSError, OverflowError) as exc:
            res.error = _sanitize_msg(exc)
            res.errored += 1
            log(f"[slack] render {cid}/{pts} path failed ({type(exc).__name__}: {exc}) — skipped")
            return "nondurable"
        api_latest_reply = (
            str(latest_reply_raw)
            if api_reply_count > 0 and latest_reply_raw and _TS_RE.match(str(latest_reply_raw))
            else None
        )
        p_hash = _parent_hash(parent.get("text", ""))

        age = now_ts - float(pts)
        # An in-place reply edit can leave the parent's reply count and latest reply
        # unchanged. Only the replies response carries that reply's edited timestamp.
        prior = _read_prior_stamp(vault / rel) if api_reply_count == 0 and age > PARENT_REFRESH_SECONDS else None
        if (
            prior is not None
            and rel not in _uncommitted_mirrors(vault)
            and not prior["replies_incomplete"]
            and prior["latest_reply"] == api_latest_reply
            and prior["reply_count"] == api_reply_count
            and prior["parent_hash"] == p_hash
            and prior["artifacts_version"] == ARTIFACTS_VERSION
            and prior["parent_artifacts_hash"] == parent_fp
        ):
            res.skipped += 1
            return "latched"

        replies: list[dict] = []
        if api_reply_count > 0:
            try:
                replies = fetch_thread_replies(client, cid, pts, res)
            except RuntimeError as exc:
                log(f"[slack] replies {cid}/{pts} failed ({exc}) — thread deferred")
                res.error = _sanitize_msg(exc)
                if not res.budget_cut:
                    res.errored += 1
                return "nondurable"
        thread_msgs = [parent] + [r for r in replies if str(r.get("ts")) != pts]
        if agent_user is not None:
            thread_msgs = owner_file_messages(thread_msgs, agent_user, msg_files)
            if not thread_msgs:
                return "durable"
        try:
            messages, raw_msgs = _thread_records(thread_msgs, pts)
        except Exception as exc:
            res.error = _sanitize_msg(exc)
            res.errored += 1  # fail CLOSED + VISIBLE: never a silent empty inventory
            log(f"[slack] artifact discovery {cid}/{pts} failed ({type(exc).__name__}: {exc}) — thread deferred")
            return "nondurable"
        if not messages:
            return "durable"
        if thread_matches_personal(messages, personal_res or []):
            res.filtered += 1
            return "durable"  # filtered = durable (deliberately never mirrored)
        try:
            head = thread_msgs[0]
            author = head.get("user", "") or ("bot" if head.get("bot_id") else "unknown")
            frontmatter = render_slack_frontmatter(
                cid,
                pts,
                author,
                iso_now(),
                latest_reply=api_latest_reply,
                reply_count=api_reply_count,
                parent_hash=p_hash,
                parent_artifacts_hash=parent_fp,
                automated_notice=agent_user is None and _automated_notice(cid, thread_msgs),
            )
            inventory = build_inventory(raw_msgs)
        except (ValueError, OSError) as exc:
            res.error = _sanitize_msg(exc)
            res.errored += 1
            log(f"[slack] render {cid}/{pts} failed ({type(exc).__name__}: {exc}) — skipped")
            return "nondurable"
        outcome = _write_thread_mirror(
            vault,
            rel,
            frontmatter,
            messages,
            inventory,
            f"slack-raw: mirror {kind} {cid} {pts}",
            dry_run,
        )
        if outcome.ok:
            res.added += 1
            res.withheld += outcome.withheld
            outcome.record_new(res.newly_withheld, cid, pts)
            return "durable"
        if outcome.reason == NOCHANGE:
            res.nochange += 1
            return "durable"
        if outcome.reason == REFUSED:
            res.blocked += 1
            log(f"[slack] secret refusal {rel}: {outcome.diagnostic}")
            if persist_water:
                Capture(config.ledger, "slack_refusals", dry_run).take([f"{cid}/{pts}"])
                return "durable"
            return "nondurable"
        res.error = _sanitize_msg(outcome.said)
        res.errored += 1
        log(f"[slack] commit {rel} failed: {outcome.said}")
        return "nondurable"

    def _process(parents: list[dict]) -> None:
        """Barrier walk over ascending-sorted parents, budget/ceiling-checked per
        thread (never mid-write). Sets budget_cut/ceiling_cut/cap_cut + returns on
        a cut. `max_threads is None` on every normal tick ⇒ cap_cut never fires."""
        for parent in parents:
            if max_threads is not None and res.worked >= max_threads:
                res.cap_cut = True
                return
            if budget_left() <= 0.0:
                res.budget_cut = True
                return
            if _ceiling_tripped():
                res.ceiling_cut = True
                return
            outcome = _handle(parent)
            if outcome == "skip":
                continue
            res.handled += 1
            if outcome != "latched":
                res.worked += 1  # the batch unit — a latch is free (see above)
            if not st["frozen"]:
                if outcome in ("durable", "latched"):
                    _advance(float(parent.get("ts", "0")))
                else:
                    st["frozen"] = True  # first non-durable freezes the barrier

    # Fast path (common case; identical call count to today).
    res.history_calls += 1
    page = _slack_get("conversations.history", client, channel=cid, oldest=f"{floor:.6f}", limit=HISTORY_LIMIT)
    if not page.get("has_more"):
        _process(sorted(page.get("messages", []), key=lambda m: float(m.get("ts", "0"))))
        res.frozen = st["frozen"]
        res.complete = not (res.budget_cut or res.ceiling_cut or res.cap_cut or st["frozen"])
        return res

    # Large window: chunked oldest-first walk (earlier truncation loss closed).
    chunk_start = floor
    while chunk_start < now_ts:
        if budget_left() <= 0.0:
            res.budget_cut = True
            break
        if _ceiling_tripped():
            res.ceiling_cut = True
            break
        chunk_end = chunk_start + CHUNK_SECONDS
        parents, cut = _walk_chunk(client, cid, chunk_start, chunk_end, res)
        _process(sorted(parents, key=lambda m: float(m.get("ts", "0"))))
        if cut or res.budget_cut:
            res.budget_cut = True
            break
        if res.ceiling_cut or res.cap_cut:
            break
        if not parents and not st["frozen"]:
            _advance(min(chunk_end, now_ts))  # empty regions are progress
        chunk_start = chunk_end
    res.frozen = st["frozen"]
    res.complete = (
        chunk_start >= now_ts and not res.budget_cut and not res.ceiling_cut and not res.cap_cut and not st["frozen"]
    )
    return res


def _walk_chunk(client: WebClient, cid: str, start: float, end: float, res: SourceResult) -> tuple[list, bool]:
    """Paginate conversations.history for one [start, end] chunk to exhaustion,
    budget-checked per page. Returns (parents, cut) where cut=True means the budget
    ran out mid-chunk (the caller persists thread-level progress via the barrier)."""
    if budget_left() <= 0.0:
        return [], True
    # Inclusive bounds let consecutive chunks share the boundary timestamp.
    pages = _slack_pages(
        "conversations.history",
        client,
        channel=cid,
        oldest=f"{start:.6f}",
        latest=f"{end:.6f}",
        limit=HISTORY_LIMIT,
        inclusive="true",
    )
    parents: list = []
    for page in pages:
        res.history_calls += 1
        parents.extend(page.get("messages", []))
        if not page.get("has_more") or not _next_cursor(page):
            break
        if budget_left() <= 0.0:
            return parents, True
    return parents, False


def sweep_dm_tombstones(vault: Path, cid: str, seen: set, floor: float, dry_run: bool) -> int:
    """Redact DM mirror files inside the window that vanished at source (deletion
    tombstone). Runs only on a FULLY
    complete source; floor is the PRE-RUN water snapshot."""
    dm_root = Path(vault) / "raw" / "slack" / "dm"
    existing = [str(p.relative_to(vault)) for p in dm_root.rglob(f"{cid.lower()}-*.md")] if dm_root.is_dir() else []
    n = 0
    for rel in dm_tombstone_targets(existing, seen, floor):
        m = re.search(r"-(\d{1,20}\.\d{1,20})\.md\Z", rel)
        if m is None:
            continue
        pts = m.group(1)
        text = render_tombstone(cid, pts, "unknown", iso_now())
        outcome = write_and_commit(vault, rel, text, f"slack-raw: tombstone dm {cid} {pts}", dry_run)
        if outcome.ok:
            n += 1
        elif outcome.reason != NOCHANGE:
            log(f"[slack] tombstone {rel}: {outcome.said}")
    return n


# ── Backfill (run by hand, never on a schedule) ──────────────────────
def mirror_needs_reply_repair(path: Path) -> bool:
    """Old single-page mirrors may claim replies that never reached the body."""
    try:
        text = path.read_text()
    except OSError:
        return False
    fm = sac.mirror_frontmatter(text)
    if fm.get("redacted") or fm.get("replies_paged"):
        return False
    expected = int(fm.get("reply_count") or 0)
    rendered = len(re.findall(r"^\*\*[^\n]+ — [^\n]+\*\*$", text, re.MULTILINE))
    return expected > 0 and rendered < expected + 1


def reply_repair_mirrors(vault: Path) -> dict[tuple[str, str], list[Path]]:
    """Group mirrors by conversation, keeping repair order within each conversation."""
    mirrors: dict[tuple[str, str], list[Path]] = {}
    for kind in ("ch", "dm"):
        for path in sorted((vault / "raw/slack" / kind).rglob("*.md")):
            prefix, separator, _ = path.name.partition("-")
            if separator and prefix == prefix.lower():
                mirrors.setdefault((kind, prefix.upper()), []).append(path)
    return mirrors


def reply_repair_targets(
    vault: Path, mirrors: Iterable[Path], *, audit_day: int | None = None
) -> list[tuple[str, str]]:
    """Repair incomplete mirrors and rotate through replies outside bot event coverage."""
    targets = []
    for path in mirrors:
        ident = read_mirror_identity(path)
        if not ident or ident["redacted"]:
            continue
        parent = str(ident["slack_ts"])
        audit = (
            audit_day is not None
            and ident["reply_count"] > 0
            and _TS_RE.fullmatch(parent)
            and int(parent.replace(".", "")) % 30 == audit_day
        )
        if audit or mirror_needs_reply_repair(path):
            targets.append((parent, str(path.relative_to(vault))))
    return targets


def bot_joined_channels(config: SlackSettings) -> set[str]:
    if token := os.environ.get(config.bot_token_env):
        try:
            return set(_enumerate_memberships(slack_client(token)))
        except RuntimeError:
            # Missing coverage data leaves the rotating check due.
            log("[slack] Bot channel membership unreadable, checking replies in captured channels")
    return set()


def backfill_targets(
    vault: Path, since_ts: float, channels: set | None, version: int = ARTIFACTS_VERSION
) -> list[tuple]:
    """Existing mirrors that still need an inventory stamp, ascending parent_ts:
    [(kind, channel, parent_ts, relpath)]. Targets come from each mirror's own
    frontmatter. Redacted DM tombstones are NEVER targets — re-rendering one
    would resurrect content the source deleted. Mirrors already at `version` are
    skipped so a batched campaign converges instead of churning."""
    out: list[tuple] = []
    for kind in ("ch", "dm"):
        root = Path(vault) / "raw" / "slack" / kind
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.md")):
            ident = read_mirror_identity(path)
            if not ident or ident["redacted"] or ident["artifacts_version"] == version:
                continue
            cid, pts = str(ident["slack_channel"]), str(ident["slack_ts"])
            if not _ID_RE.match(cid) or not _TS_RE.match(pts):
                continue
            if channels and cid not in channels:
                continue
            if float(pts) < since_ts:
                continue
            out.append((kind, cid, pts, str(path.relative_to(vault))))
    out.sort(key=lambda t: float(t[2]))
    return out


def allowed_targets(targets, allowed_sources) -> list[tuple]:
    """Phase-B targets whose (kind, cid) is STILL in the resolved source set phase A
    walks — allowlist plus `## pin`/`## dm` - `## block` - tombstones.

    Load-bearing, not cosmetic: `restamp_mirror` re-calls conversations.replies and
    re-renders from the CURRENT API response, so restamping a mirror whose source
    the owner has since blocked (or whose source is tombstoned/no longer detected) would
    commit that source's post-block messages to the vault.
    Phase B must obey exactly the resolution phase A does, including the conversation kind.
    The caller counts dropped targets."""
    allowed = set(allowed_sources or ())
    return [row for row in targets if (row[0], row[1]) in allowed]


def restamp_mirror(  # legacy size; a split is its own change
    client: WebClient,
    vault: Path,
    kind: str,
    cid: str,
    pts: str,
    rel: str,
    dry_run: bool,
    personal_res: list | None = None,
    *,
    agent_user: str | None = None,
) -> MirrorResult:
    """Re-render ONE existing mirror with its inventory, via conversations.replies
    on the frontmatter target. Touches NO watermark and
    NO source_status. All reply pages must succeed before replacing a mirror."""
    try:
        msgs = fetch_thread_replies(client, cid, pts)
    except SlackReadError as exc:
        return MirrorResult(FAILED, f"replies {exc}", read_error_code=exc.code)
    except RuntimeError as exc:
        return MirrorResult(FAILED, f"replies {exc}")
    parent = next((m for m in msgs if str(m.get("ts")) == pts), None)
    if parent is None:
        return MirrorResult(SKIPPED, "parent-gone")
    if is_bot_blocked(parent):
        return MirrorResult(SKIPPED, "bot")
    try:
        if agent_user is not None:
            msgs = owner_file_messages(msgs, agent_user, msg_files)
        records, raw_msgs = _thread_records(msgs, pts)
        inventory = build_inventory(raw_msgs)
        parent_fp = parent_fingerprint(parent)
    except Exception as exc:
        return MirrorResult(FAILED, f"discovery {type(exc).__name__}: {exc}")
    if not records:
        return MirrorResult(SKIPPED, "empty")
    if agent_user is None and thread_matches_personal(records, personal_res or []):
        return MirrorResult(SKIPPED, "filtered")  # backfill obeys the same filter
    api_reply_count = int(parent.get("reply_count", 0) or 0)
    lr = parent.get("latest_reply")
    api_latest_reply = str(lr) if api_reply_count > 0 and lr and _TS_RE.match(str(lr)) else None
    author = parent.get("user", "") or ("bot" if parent.get("bot_id") else "unknown")
    try:
        frontmatter = render_slack_frontmatter(
            cid,
            pts,
            author,
            iso_now(),
            latest_reply=api_latest_reply,
            reply_count=api_reply_count,
            parent_hash=_parent_hash(parent.get("text", "")),
            parent_artifacts_hash=parent_fp,
            automated_notice=agent_user is None and _automated_notice(cid, msgs),
        )
    except (ValueError, OSError) as exc:
        return MirrorResult(FAILED, f"render {type(exc).__name__}: {exc}")
    return _write_thread_mirror(
        vault,
        rel,
        frontmatter,
        records,
        inventory,
        f"slack-raw: inventory {kind} {cid} {pts}",
        dry_run,
    )


def capture_sources(
    config: SlackSettings, allow: dict, now: datetime, channel_filter: set, owner: SlackOwner
) -> list[tuple]:
    """Resolve watched sources from cached detection and current owner rules."""
    cache = load_detect_cache(config)
    dm_meta = known_dms(config, allow["dm"])
    channels = [
        c for c in resolve_channels(cache.get("detected", []), allow["pin"], allow["block"]) if c not in dm_meta
    ]
    dms = with_agent_dms(
        resolve_dms(cache.get("detected_dms", []), allow["dm"], allow["block"], dm_meta),
        allow["block"],
        owner,
        config.historical_agent_dm_ids,
    )
    sources = [("ch", c) for c in channels] + [("dm", d) for d in dms]
    sources, excluded = partition_tombstoned(sources, load_tombstones(config), force_ids(allow, dm_meta), now)
    if excluded:
        log(f"[slack] {len(excluded)} tombstoned source(s) excluded")
    if channel_filter:
        sources = [(k, c) for k, c in sources if c in channel_filter]
    return sources


def refetch_edit(
    vault: Path,
    config: SlackSettings,
    channel: str,
    parent: str,
    *,
    dry_run: bool,
    newly_withheld: Counter[str] | None = None,
) -> int:
    """Refresh an already captured thread after a Slack Events API edit."""
    if not _ID_RE.fullmatch(channel) or not _TS_RE.fullmatch(parent):
        return 1
    allow = load_allowlist(config)
    owner = config.owner
    targets = capture_sources(config, allow, datetime.now(UTC), {channel}, owner)
    for kind, cid in targets:
        day = datetime.fromtimestamp(float(parent), UTC)
        relative = mirror_relpath(kind, cid, parent, day)
        path = vault / relative
        identity = read_mirror_identity(path) if path.is_file() and not path.is_symlink() else None
        if not identity or identity["redacted"] or (identity["slack_channel"], identity["slack_ts"]) != (cid, parent):
            continue
        credential = os.environ.get(config.token_env)
        if not credential:
            return 1
        personal = compile_personal_filter(allow["personal-filter"]) if kind == "dm" else None
        result = restamp_mirror(
            slack_client(credential),
            vault,
            kind,
            cid,
            parent,
            relative,
            dry_run,
            personal,
            agent_user=owner.user_id if cid == owner.chat_id else None,
        )
        if newly_withheld is not None:
            result.record_new(newly_withheld, cid, parent)
        return int(result.reason in {FAILED, REFUSED, BUSY})
    return 0


def retry_edits(
    vault: Path, config: SlackSettings, *, dry_run: bool, newly_withheld: Counter[str] | None = None
) -> int:
    pending = Capture(config.ledger, "slack_replies", dry_run)
    failed = 0
    for target in pending.take([]):
        if budget_left() <= 0:
            break
        channel, _, parent = target.partition("/")
        if refetch_edit(vault, config, channel, parent, dry_run=dry_run, newly_withheld=newly_withheld):
            failed += 1
        else:
            pending.settle([target])
    if failed:
        alarm(f"slack-fetch: {failed} edited replies still due for recapture")
    return int(bool(failed))


def retry_refusals(  # Refusals use the same scope and owner as ordinary capture.
    capture: Capture,
    pending: list[str],
    client: WebClient,
    vault: Path,
    sources: list[tuple[str, str]],
    floors: dict[str, float],
    personal: list,
    owner: SlackOwner,
) -> tuple[int, int, Counter[str]]:
    """Return retry errors, withheld pieces and first-time withholdings by thread."""
    kinds = {cid: kind for kind, cid in sources}
    failed = 0
    withheld = 0
    newly_withheld: Counter[str] = Counter()
    completed = []
    for target in pending:
        if budget_left() < MIN_SOURCE_BUDGET_SECONDS:
            break
        cid, _, parent = target.partition("/")
        if cid not in kinds or not _TS_RE.fullmatch(parent) or float(parent) >= floors[cid]:
            continue
        kind = kinds[cid]
        day = datetime.fromtimestamp(float(parent), UTC)
        relative = mirror_relpath(kind, cid, parent, day)
        if kind == "dm" and (read_mirror_identity(vault / relative) or {}).get("redacted"):
            completed.append(target)
            continue
        result = restamp_mirror(
            client,
            vault,
            kind,
            cid,
            parent,
            relative,
            capture.dry_run,
            personal if kind == "dm" else None,
            agent_user=owner.user_id if cid == owner.chat_id else None,
        )
        if result.reason in (FAILED, REFUSED, BUSY):
            failed += int(result.reason != REFUSED)
            log(f"[slack] thread refusal recovery deferred {cid}/{parent}: {result.diagnostic}")
        else:
            completed.append(target)
            withheld += result.withheld
            result.record_new(newly_withheld, cid, parent)
    capture.settle(completed)
    return failed, withheld, newly_withheld


def run_backfill(  # legacy size; a split is its own change
    vault: Path,
    config: SlackSettings,
    dry_run: bool,
    since_ts: float,
    channel_filter: set,
    max_mirrors: int,
    now: datetime | None = None,
) -> int:
    """Stamp artifact inventories onto the EXISTING mirror corpus and
    create the mirrors that earlier versions skipped (file-only / link-only posts).

    Two phases under ONE `--max-mirrors` batch counter and the ordinary run budget:
      A. a floor-overridden `collect_channel` walk per allowlisted source — creates
         the previously-invisible mirrors and stamps everything in the window,
         reusing the barrier/chunk machinery untouched;
      B. whatever un-stamped mirror remains (threads the walk did not reach)
         re-rendered one call at a time, against the SAME resolved source set phase
         A walked (`allowed_targets`) — phase B re-fetches live content, so a
         de-allowlisted/blocked/tombstoned source must never be re-read here.
    Phase B's target list is computed AFTER phase A, so the two never duplicate work.

    The batch counter charges REAL work only: an unchanged, latched thread (phase A) and a
    permanent `skip:` (phase B) cost nothing and can never be cured by more budget,
    so charging them would let run 2 re-spend its whole batch on exactly what run 1
    already settled. That is what makes successive runs strictly advance and lets
    the summary line prove convergence (`worked=0 unstamped_left=0`).

    Watermark contract: cache/intake/high-water.json is neither read nor written.
    The barrier still runs — against a throwaway in-memory dict — so a campaign can
    never advance, regress, or freeze the water that normal ticks depend on. No
    source_status is written either; the campaign's surface is this function's one
    stdout summary line plus the fetch-log record."""
    now = now or datetime.now(UTC)
    heal_kill_residue(vault, dry_run)
    token = os.environ.get(config.token_env)
    if not token:
        log(f"[slack] {config.token_env} not set")
        return 1
    client = slack_client(token)
    allow = load_allowlist(config)
    personal_res = compile_personal_filter(allow["personal-filter"])
    owner = config.owner
    sources = capture_sources(config, allow, now, channel_filter, owner)

    t = {
        "walked": 0,
        "worked": 0,
        "created": 0,
        "nochange": 0,
        "restamped": 0,
        "withheld": 0,
        "blocked": 0,
        "errored": 0,
        "filtered": 0,
        "skipped": 0,
        "latched": 0,
        "deallowlisted": 0,
    }
    remaining = max(0, int(max_mirrors))
    newly_withheld: Counter[str] = Counter()
    throwaway_water: dict = {}  # NEVER persisted (persist_water=False)
    allowed = set(sources)  # the (kind, cid) set phase B must obey too

    for kind, cid in sources:
        if remaining <= 0 or budget_left() <= 0.0:
            break
        try:
            res = collect_channel(
                client,
                vault,
                config,
                kind,
                cid,
                throwaway_water,
                now,
                dry_run,
                personal_res if kind == "dm" and cid != owner.chat_id else None,
                floor_override=since_ts,
                persist_water=False,
                max_threads=remaining,
                agent_user=owner.user_id if cid == owner.chat_id else None,
            )
        except RuntimeError as exc:
            t["errored"] += 1
            log(f"[slack] backfill {kind} {cid} read failed ({exc}) — skipped")
            continue
        remaining -= res.worked  # a latched thread is free — never charged
        t["walked"] += res.handled
        t["worked"] += res.worked
        t["created"] += res.added
        t["withheld"] += res.withheld
        newly_withheld.update(res.newly_withheld)
        t["nochange"] += res.nochange
        t["blocked"] += res.blocked
        t["errored"] += res.errored
        t["filtered"] += res.filtered
        t["latched"] += res.skipped

    found = backfill_targets(vault, since_ts, channel_filter)
    targets = allowed_targets(found, allowed)
    t["deallowlisted"] += len(found) - len(targets)
    if t["deallowlisted"]:
        log(
            f"[slack] backfill: {t['deallowlisted']} mirror(s) NOT restamped — "
            "source no longer allowlisted (blocked / undetected / tombstoned)"
        )
    for kind, cid, pts, rel in targets:
        if remaining <= 0 or budget_left() <= 0.0:
            break
        outcome = restamp_mirror(
            client,
            vault,
            kind,
            cid,
            pts,
            rel,
            dry_run,
            personal_res if kind == "dm" else None,
            agent_user=owner.user_id if cid == owner.chat_id else None,
        )
        if outcome.reason == SKIPPED:
            # Not work, and no amount of budget cures it: a parent gone at source /
            # bot / personal-filtered / empty thread re-skips identically next run.
            # Charging it to the batch would let a head-of-queue block of skips eat
            # every run's budget and the campaign would never advance past them.
            t["skipped"] += 1
            continue
        remaining -= 1
        t["worked"] += 1
        if outcome.ok:
            t["restamped"] += 1
            t["withheld"] += outcome.withheld
            outcome.record_new(newly_withheld, cid, pts)
        elif outcome.reason == NOCHANGE:
            t["nochange"] += 1
        elif outcome.reason == REFUSED:
            t["blocked"] += 1
            log(f"[slack] backfill secret refusal {rel}: {outcome.diagnostic}")
        else:
            t["errored"] += 1
            log(f"[slack] backfill {rel}: {outcome.said}")

    # Honest residual: mirrors STILL un-stamped and still allowlisted. Recounted off
    # disk, so `worked=0 unstamped_left=0` is the provable "campaign converged" line
    # and successive batched runs must show it strictly falling.
    left = len(allowed_targets(backfill_targets(vault, since_ts, channel_filter), allowed))
    alarm(
        "backfill-inventory: "
        + " ".join(f"{k}={t[k]}" for k in sorted(t))
        + f" sources={len(sources)} unstamped_left={left}"
        + (" (dry-run)" if dry_run else "")
    )
    if not dry_run:
        _append_fetch_log(
            config,
            {
                "ts": iso_now(),
                "mode": "backfill-inventory",
                "since": round(float(since_ts), 6),
                "channels": sorted(channel_filter) if channel_filter else [],
                "sources": {"done": len(sources), "total": len(sources)},
                "result": dict(t),
                "unstamped_left": left,
            },
        )
    alerted = _alarm_withheld(newly_withheld)
    return int(bool(alerted or t["errored"]))


# ── driver ───────────────────────────────────────────────────────────────────
def run(  # keep capture and commit order visible
    vault: Path,
    config: SlackSettings,
    dry_run: bool,
    now: datetime | None = None,
    *,
    edit_withholdings: Counter[str] | None = None,
) -> int:
    now = now or datetime.now(UTC)
    owner = config.owner
    runtime = _runtime.get()
    _reset_lock_state()
    channel_results: dict[str, ChannelFetch] = {}
    status: dict = {}

    def emit_status(state: str, detail: str) -> None:
        status.update(
            state=state,
            detail=detail,
            channels={cid: {"reason": row.reason, "error": row.error} for cid, row in channel_results.items()},
        )

    heal_kill_residue(vault, dry_run)
    token = os.environ.get(config.token_env)
    if not token:
        log(f"[slack] {config.token_env} not set")
        emit_status("error", f"{config.token_env} not set")
        return 1
    client = slack_client(token)
    try:
        resolve_mirror_authors(
            vault,
            config.author_cache,
            lambda sid: cast(dict, _slack_get("users.info", client, user=sid)["user"]),
            now.date().isoformat(),
            options=MappingOptions(dry_run=dry_run, config=config.identity),
        )
    except Exception as exc:
        log(f"[slack] display-name seeding skipped ({exc})")
    load_author_names(config)

    allow = load_allowlist(config)

    # ── Detection scheduling ──────────────────────────────────────────────
    cache = load_detect_cache(config)
    stale = detect_is_stale(config, cache, now)
    force_first = _detect_force_first(config, cache, now)
    detect_status = "skipped"
    detected_ch = set(cache.get("detected", []))
    detected_dms = set(cache.get("detected_dms", []))
    dm_meta = cache.get("dm_meta", {})
    if not isinstance(dm_meta, dict):
        dm_meta = {}

    if stale and force_first:
        newcache, detect_status = run_detection(client, config, now, allow["dm"], allow["block"], dry_run)
        if detect_status == "promoted" and isinstance(newcache, dict):
            detected_ch = set(newcache.get("detected", []))
            detected_dms = set(newcache.get("detected_dms", []))
            nm = newcache.get("dm_meta", {})
            dm_meta = nm if isinstance(nm, dict) else {}
        elif detect_status == "failed":
            # degrade: pins + force-include DMs only (prior-cache dm_meta kept for U→D)
            log("[slack] detection failed — prior-cache degrade (pins + force-include DMs only)")
            detected_ch, detected_dms = set(), set()

    dm_meta = _with_forced_dm_metadata(config, allow["dm"], dm_meta)
    channels = resolve_channels(detected_ch, allow["pin"], allow["block"])
    dm_ids = set(dm_meta)
    kept = []
    for c in channels:
        if c in dm_ids:
            log(f"[slack] pin {c} is a DM/mpim conversation — skipped from channels")
            continue
        kept.append(c)
    channels = kept
    dms = with_agent_dms(
        resolve_dms(detected_dms, allow["dm"], allow["block"], dm_meta),
        allow["block"],
        owner,
        config.historical_agent_dm_ids,
    )

    # ── source processing (most behind first, within the budget) ───────
    water = load_water(config)
    sources = sorted(
        [("ch", c) for c in channels] + [("dm", d) for d in dms],
        key=lambda kc: (float(water.get(kc[1], 0.0)), kc[1]),
    )
    allowlist_size = len(sources)
    channel_results = {
        cid: ChannelFetch("waiting", "Run budget did not reach this channel; next fetch resumes")
        for kind, cid in sources
        if kind == "ch"
    }
    # Typed source-gone: retired sources leave the denominator BEFORE the loop.
    tombs = load_tombstones(config)
    sources, excluded = partition_tombstoned(sources, tombs, force_ids(allow, dm_meta), now)
    if excluded:
        log(f"[slack] {len(excluded)} tombstoned source(s) excluded: " + " ".join(excluded[:10]))
    sources_total = len(sources)
    # t/sources_done are initialized OUTSIDE the crash guard below so the
    # crash row always has real counters, even for a crash before either name
    # would otherwise be (re-)bound inside the try.
    t = {
        "added": 0,
        "nochange": 0,
        "withheld": 0,
        "blocked": 0,
        "errored": 0,
        "filtered": 0,
        "skipped": 0,
        "history": 0,
        "replies": 0,
        "tomb": 0,
        "source_gone": 0,
    }
    sources_done = 0
    newly_withheld: Counter[str] = Counter(edit_withholdings)
    try:
        refused = Capture(config.ledger, "slack_refusals", dry_run)
        known_refusals = set(refused.take([]))
        personal_res = compile_personal_filter(allow["personal-filter"])
        run_iso = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        budget_exit = False
        paused_source = ""
        read_ok = False
        # Durable forensics — identities the stderr log discards on exit-0:
        #   deferred    = the untraversed tail of the most-behind-first `sources` list,
        #                 sliced AT the budget break (never reached this tick);
        #   ceiling_cut = sources whose bounded walk hit the per-source read ceiling;
        #   frozen      = sources whose barrier froze on a blocked/errored parent.
        # ceiling_cut/frozen accumulate IN-loop from SourceResult (discarded post-loop
        # today). No walk-behavior change.
        deferred: list[str] = []
        ceiling_cut: list[str] = []
        frozen: list[str] = []
        #   retired  = cids tombstoned for the FIRST time this run (the alarm trigger);
        #   restored = tombstoned cids a due re-probe read successfully (tombstone cleared).
        retired: list[str] = []
        restored: list[str] = []
        tombs_dirty = False

        floors = {cid: read_floor(water.get(cid, 0.0), now, agent_dm=cid == owner.chat_id) for _, cid in sources}
        older_parents: dict[str, set[str]] = {}
        bot_channels: set[str] = set()
        mirrors: dict[tuple[str, str], list[Path]] = {}
        if budget_left() >= MIN_SOURCE_BUDGET_SECONDS:
            mirrors = reply_repair_mirrors(vault)
            bot_channels = bot_joined_channels(config)
            try:
                older_parents = active_older_parents(
                    client,
                    floors,
                    now,
                )
            except RuntimeError as exc:
                # Fail open for the ordinary history reads when search is unavailable.
                t["errored"] += 1
                alarm(f"⚠ slack-fetch: older thread search deferred: {_sanitize_msg(exc)}")

        for i, (kind, cid) in enumerate(sources):
            if budget_left() < MIN_SOURCE_BUDGET_SECONDS:
                budget_exit = True
                deferred = [c for _, c in sources[i:]]  # this source + the rest, untraversed
                break
            prior_water = float(water.get(cid, 0.0))  # PRE-RUN snapshot (tombstone floor)
            try:
                audit_day = now.date().toordinal() % 30 if cid != owner.chat_id and cid not in bot_channels else None
                repair_targets = dict(reply_repair_targets(vault, mirrors.get((kind, cid), ()), audit_day=audit_day))
                for pts in sorted(older_parents.get(cid, ())):
                    dt = datetime.fromtimestamp(float(pts), UTC)
                    repair_targets.setdefault(pts, mirror_relpath(kind, cid, pts, dt))
                for pts, rel in repair_targets.items():
                    if budget_left() < MIN_SOURCE_BUDGET_SECONDS:
                        break
                    outcome = restamp_mirror(
                        client,
                        vault,
                        kind,
                        cid,
                        pts,
                        rel,
                        dry_run,
                        personal_res if kind == "dm" and cid != owner.chat_id else None,
                        agent_user=owner.user_id if cid == owner.chat_id else None,
                    )
                    if outcome.ok:
                        t["added"] += 1
                        t["withheld"] += outcome.withheld
                        outcome.record_new(newly_withheld, cid, pts)
                    elif outcome.reason == NOCHANGE:
                        t["nochange"] += 1
                    elif outcome.reason == REFUSED:
                        refused.take([f"{cid}/{pts}"])
                        t["blocked"] += 1
                        log(f"[slack] secret refusal {rel}: {outcome.diagnostic}")
                    elif outcome.reason in (FAILED, BUSY) and outcome.read_error_code not in SOURCE_GONE_ERRORS:
                        t["errored"] += 1
                        alarm(f"⚠ slack-fetch: thread refresh deferred {cid}/{pts}: {outcome.said}")
                res = collect_channel(
                    client,
                    vault,
                    config,
                    kind,
                    cid,
                    water,
                    now,
                    dry_run,
                    personal_res if kind == "dm" and cid != owner.chat_id else None,
                    agent_user=owner.user_id if cid == owner.chat_id else None,
                )
            except RuntimeError as exc:
                if kind == "ch":
                    channel_results[cid] = ChannelFetch("read_error", _sanitize_msg(exc))
                if isinstance(exc, SlackReadError) and exc.code in SOURCE_GONE_ERRORS:
                    reason = exc.code
                    t["source_gone"] += 1  # NEVER t["errored"] — the run is healthy
                    first = record_tombstone(tombs, cid, kind, reason, run_iso, (dm_meta.get(cid) or {}).get("label"))
                    tombs_dirty = True
                    if water.pop(cid, None) is not None and not dry_run:
                        save_water(config, water)  # a retired source keeps no watermark
                    if first:
                        retired.append(cid)
                        log(
                            f"[slack] {kind} {cid} gone ({reason}) — RETIRED "
                            f"(tombstoned; excluded from now on, re-probed after "
                            f"{TOMBSTONE_REPROBE_DAYS}d, `## pin`/`## dm` overrides)"
                        )
                    else:
                        log(f"[slack] {kind} {cid} still gone ({reason}) — tombstone refreshed")
                    continue
                t["errored"] += 1
                log(f"[slack] {kind} {cid} read failed ({exc}) — skipped (fail-open)")
                continue
            if kind == "ch":
                channel_results[cid] = ChannelFetch(
                    "partial_read" if res.error else ("read" if res.complete else "waiting"),
                    res.error
                    or (
                        "Paused at budget, source ceiling or frozen mirror; next fetch resumes"
                        if not res.complete
                        else ""
                    ),
                )
            if cid in tombs:  # a due re-probe read fine — heal
                tombs.pop(cid, None)
                tombs_dirty = True
                restored.append(cid)
                log(f"[slack] {kind} {cid} readable again — tombstone cleared")
            read_ok = True
            sources_done += 1
            t["added"] += res.added
            t["nochange"] += res.nochange
            t["withheld"] += res.withheld
            newly_withheld.update(res.newly_withheld)
            t["blocked"] += res.blocked
            t["errored"] += res.errored
            t["filtered"] += res.filtered
            t["skipped"] += res.skipped
            t["history"] += res.history_calls
            t["replies"] += res.replies_calls
            if res.ceiling_cut:  # per-source read ceiling hit
                ceiling_cut.append(cid)
            if res.frozen:  # barrier froze on a blocked parent
                frozen.append(cid)
            if kind == "dm" and res.complete:
                t["tomb"] += sweep_dm_tombstones(vault, cid, res.seen, read_floor(prior_water, now), dry_run)
            if res.budget_cut:
                budget_exit = True
                paused_source = cid
                deferred = [
                    c for _, c in sources[i + 1 :]
                ]  # this source ran (budget-cut mid-walk); the rest are untraversed
                break

        pending = refused.take([])
        new_refusals = t["blocked"] if dry_run else len(set(pending) - known_refusals)
        t["blocked"] = max(t["blocked"], len(pending))
        retry_errors, retry_withheld, retry_newly_withheld = retry_refusals(
            refused, pending, client, vault, sources, floors, personal_res, owner
        )
        t["errored"] += retry_errors
        t["withheld"] += retry_withheld
        newly_withheld.update(retry_newly_withheld)
        if budget_exit:
            budget_sources = ([paused_source] if paused_source else []) + deferred
            log(
                f"⚠ slack-fetch: run budget deferred {len(budget_sources)} source(s): "
                f"{' '.join(budget_sources[:10])}; next tick resumes"
            )

        # ── Normal-mode detection (sources first, leftover budget) ─────────────
        if stale and not force_first:
            _, detect_status = run_detection(client, config, now, allow["dm"], allow["block"], dry_run)

        if tombs_dirty and not dry_run:
            save_tombstones(config, tombs)

        # ── honest status + rc (source-gone never reaches rc) ─────────────
        # A dark surface is an `error` STATE (the packet/digest must not infer absence)
        # even where the RUN is healthy (rc 0) — source health and run health are
        # different questions, and only the run's health belongs to the scheduler.
        if sources_total == 0:
            if excluded:
                emit_status(
                    "error",
                    f"all {len(excluded)} allowlisted sources tombstoned (source-gone) — none attempted",
                )
            else:
                emit_status("empty", "allowlist resolved to 0 sources")
            rc = 0
        elif sources_done == 0 and budget_exit:
            emit_status("empty", "budget-exhausted before sources")
            rc = 0
        elif not read_ok:
            if t["errored"]:
                emit_status("error", "every allowlisted source read failed")
                rc = 1
            else:  # every attempted source was gone
                emit_status("error", f"every attempted source is gone (source_gone={t['source_gone']})")
                rc = 0
        else:
            detail = _status_detail(t, sources_done, sources_total, budget_exit)
            state = "ok" if (t["added"] or t["tomb"]) else "empty"
            if frozen:
                state = "error"
                detail = f"{len(frozen)} mirror watermark(s) frozen · {detail}"
            if new_refusals:
                state = "error"
                alarm(f"⚠ slack-fetch: {new_refusals} newly refused thread(s) are due for recovery")
            emit_status(state, detail[:300])
            rc = int(bool(t["errored"] or new_refusals or frozen))

        # Floor alarm (ONE line, stdout): a first-time retirement, or a tombstoned
        # share past the floor. Silent on a steady state — a re-tombstoned source that
        # already alarmed says nothing again until the share itself trips.
        ratio = tombstone_ratio(len(tombs), allowlist_size)
        if retired or ratio > TOMBSTONE_ALARM_RATIO:
            alarm(
                f"⚠ slack-fetch: {len(tombs)}/{allowlist_size} allowlisted sources "
                f"retired as gone ({ratio:.0%})"
                + (f" — NEW this run: {' '.join(retired[:5])}" if retired else "")
                + " — cache/intake/source-tombstones.json (`## pin`/`## dm` forces a retry)"
            )
        facts = RunFacts(sources_done, sources_total, tuple(frozen), status)
        for line in run_findings(config, facts, lambda text: scrub_field(text, cap=200)):
            alarm(line)
        if _alarm_withheld(newly_withheld):
            rc = 1

        if not dry_run:
            _append_fetch_log(
                config,
                {
                    "ts": iso_now(),
                    "elapsed": round(_MONOTONIC() - runtime.started, 1) if runtime.started is not None else None,
                    "budget": runtime.budget if runtime.started is not None else None,
                    "sources": {"done": sources_done, "total": sources_total},
                    "calls": {
                        "history": t["history"],
                        "replies": t["replies"],
                        "skipped_unchanged": t["skipped"],
                    },
                    "result": {
                        "added": t["added"],
                        "nochange": t["nochange"],
                        "withheld": t["withheld"],
                        "commits": t["added"] + t["tomb"],
                    },
                    "deferred": deferred,  # untraversed most-behind sources (identities)
                    "ceiling_cut": ceiling_cut,  # sources that hit the per-source read ceiling
                    "frozen": frozen,  # sources whose barrier froze on a blocked parent
                    "source_gone": t["source_gone"],  # gone reads this run (never `errored`)
                    "retired": retired,  # cids tombstoned for the first time this run
                    "restored": restored,  # tombstones a due re-probe cleared
                    "excluded": excluded,  # tombstoned cids kept out of the denominator
                    "detection": detect_status,
                    "lock_waits": _runtime.get().lock_state["waits"],  # git calls that hit index.lock contention
                },
            )

        log(
            f"[slack] channels={len(channels)} dms={len(dms)} added={t['added']} "
            f"tombstoned={t['tomb']} blocked={t['blocked']} errored={t['errored']} "
            f"source_gone={t['source_gone']} excluded={len(excluded)} "
            f"filtered={t['filtered']} skipped={t['skipped']} detection={detect_status}"
            + (f" budget-exit {sources_done}/{sources_total}" if budget_exit else "")
            + _lock_suffix()
        )
        return rc
    except Exception as exc:
        # A crash mid-run gets an honest, redacted forensic row
        # instead of silence. Readers of the fetch log skip mode:"crashed" rows,
        # so a crash never masks the last healthy row. Gated on not dry_run (the
        # dry-run-writes-NOTHING contract). Re-raised so main()'s outer
        # except-Exception handler still returns 1.
        if not dry_run:
            # The append must never replace the crash it's recording: any
            # OSError out of _append_fetch_log (full disk, read-only cache
            # dir) is noted and swallowed so the ORIGINAL exc still reaches
            # `raise` below.
            try:
                _append_fetch_log(
                    config,
                    {
                        "ts": iso_now(),
                        "mode": "crashed",
                        "outcome": "crashed",
                        "sources": {"done": sources_done, "total": sources_total},
                        "result": dict(t),
                        "exc": _exc_record(exc),
                    },
                )
            except Exception as log_err:
                print(f"  FETCHLOG-WARN {type(log_err).__name__}: {log_err}", file=sys.stderr)
        raise


def queue_edit(config: SlackSettings, channel: str, parent: str, *, dry_run: bool = False) -> int:
    """Record an edited reply for recovery before attempting a network read."""
    if not _ID_RE.fullmatch(channel) or not _TS_RE.fullmatch(parent):
        return 1
    Capture(config.ledger, "slack_replies", dry_run).take([f"{channel}/{parent}"])
    return 0


def refresh_edit(vault: Path, config: SlackSettings, channel: str, parent: str, *, dry_run: bool = False) -> int:
    """Refresh a queued edit under the fetch lock and settle it after a durable result."""
    heal_kill_residue(vault, dry_run)
    pending = Capture(config.ledger, "slack_replies", dry_run)
    pending.take([])
    withheld: Counter[str] = Counter()
    code = refetch_edit(vault, config, channel, parent, dry_run=dry_run, newly_withheld=withheld)
    if not code:
        pending.settle([f"{channel}/{parent}"])
    return int(_alarm_withheld(withheld) or code)


def map_authors(vault: Path, config: SlackSettings, *, dry_run: bool, downgrade: bool) -> int:
    token = os.environ.get(config.token_env)
    if not token:
        print(f"slack-authors: {config.token_env} not set")
        return 1
    client = slack_client(token)
    results = resolve_mirror_authors(
        vault,
        config.author_cache,
        lambda sid: cast(dict, _slack_get("users.info", client, user=sid)["user"]),
        datetime.now(UTC).date().isoformat(),
        options=MappingOptions(dry_run, downgrade, config.identity),
    )
    for result in results:
        print(
            f"{result.user_id}: {result.reason} -> {safe_name(result.name)} "
            f"email={result.email or '(unavailable)'}" + (" (dry-run)" if dry_run else "")
        )
    return int(any(result.reason not in ("mapped", "display_only") for result in results))
