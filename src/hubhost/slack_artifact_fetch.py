"""Fetch inventoried Slack artifacts into citable extracts.

Large downloads stay temporary; text splits into parts that fit one hub read.
Retrieval and extraction failures stay visible in the owning intake ledger.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import socket
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path

from google.auth.transport.requests import AuthorizedSession
from slack_sdk import WebClient

from hubcore import queue, versions
from hubcore.publish import repository_branch
from hubcore.settings import Settings, SettingsError, load
from hubhost import extractor as sax
from hubhost import slack_artifact_common as sac
from hubhost import slack_fetch as sf
from hubhost.artifact_state import (
    STATE_EXTRACTED,
    STATE_PENDING,
    STATE_PERMANENT,
    Capture,
    ledger_artifacts,
    load_state,
    record_artifact,
    save_state,
    state_lock,
)
from hubhost.capture_documents import ensure_ignored
from hubhost.cloud_urls import (
    DRIVE_SURFACES,
    SURFACE_DRIVE_DOC,
    SURFACE_DRIVE_SHEET,
    SURFACE_DRIVE_SLIDE,
    SURFACE_HTTPS_PUBLIC,
    classify_url,
)
from hubhost.drive import API as DRIVE_API
from hubhost.drive import DOC, EXPORTS, SHEET, SLIDES
from hubhost.extract_parts import extract_parts as split_extract
from hubhost.google import (
    GoogleCredentialsError,
    GoogleHTTPError,
    get_bytes,
    get_download,
    google_session,
)
from hubhost.image_extract import ImageResult, image_suffix
from hubhost.intake_allowlist import read_allowlist
from hubhost.slack_agent_dm import is_agent_dm_cite
from hubhost.slack_artifact_failures import run_problems, snapshot
from hubhost.slack_artifact_images import IMAGE_TIMEOUT, ImageCall, extract_image
from hubhost.slack_artifact_settings import SlackArtifactSettings, read_slack_artifact_settings
from hubhost.slack_inventory import (
    INVENTORY_LABEL_CAP,
    KIND_FILE,
    UNRETRIEVABLE_FILE_MODES,
    Occurrence,
    mirror_frontmatter,
    read_inventory,
)
from hubhost.slack_job import Channel
from hubhost.slack_settings import SlackSettings
from hubhost.slack_shares import file_shares
from hubhost.slack_text import scrub_field
from hubhost.untrusted_text import neutralize_fence, safe_header
from hubhost.vault_commit import FAILED, REFUSED, Committed, commit_files, held, vault_git

# ── constants ────────────────────────────────────────────────────────────────

RAW_SLACK_REL = "raw/slack"
RECAPTURES = "slack_artifact_recaptures"
MAX_OBJECTS = 0  # explicit operator batches remain available; default drains all work
INLINE_OBJECT_BYTES = 8 * 1024 * 1024
USER_AGENT = "hubcore/1.0"

SLACK_TIMEOUT = 60
SLACK_FILE_HOSTS = ("files.slack.com", ".files.slack.com")
SLACK_CANVAS_MIME = "application/vnd.slack-docs"
GOOGLE_TIMEOUT = 60
PUBLIC_TIMEOUT = 15
PUBLIC_MAX_REDIRECTS = 3
# A public link can be posted by anyone in a channel, and its server decides how much it sends and how slowly.
PUBLIC_MAX_BYTES = 200 * 1024 * 1024
# A page or text file is parsed whole in memory, at many times its size.
PUBLIC_MAX_TEXT_BYTES = 20 * 1024 * 1024
PUBLIC_MAX_SECONDS = 120
# Slack's own ceiling for one file, used when it declares no size.
SLACK_MAX_BYTES = 1024 * 1024 * 1024
OVERSIZE_DETAIL = "download stopped at the size limit"
PUBLIC_CTYPES = ("text/html", "text/plain", "text/markdown", "application/pdf")
_REDIRECT_CODES = (301, 302, 303, 307, 308)
# Auth-shell detection for the PUBLIC lane. A body at or under this size is not a
# document by any reasonable measure, so a marker inside one is strong evidence
# rather than a "Sign in" link in a real page's nav.
PUBLIC_AUTH_SHELL_BYTES = 4096
_AUTH_SHELL_TITLE_RE = re.compile(
    rb"<title[^>]{0,200}>[^<]{0,200}?(log ?in|sign ?in|sign ?up|authenticate|"
    rb"single sign-?on|request access|access denied|permission denied|"
    rb"not authori[sz]ed|unauthori[sz]ed)",
    re.IGNORECASE,
)
_AUTH_SHELL_MARKERS = (
    b"sign in",
    b"log in",
    b"single sign-on",
    b"request access",
    b"you need permission",
    b"access denied",
    b"permission denied",
    b"not authorized",
    b"not authorised",
)
# RFC 6598 shared address space: `ipaddress` has no is_cgnat, so it is named here.
_EXTRA_BLOCKED_NETS = (ipaddress.ip_network("100.64.0.0/10"),)

_SINCE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")
_MIME_EXT = {
    "text/html": "html",
    "text/plain": "txt",
    "text/markdown": "md",
    "text/csv": "csv",
    "application/pdf": "pdf",
    "application/json": "json",
}
# Slack `filetype` is a LANGUAGE name, not an extension — canonicalize the ones
# that differ so the stored bytes file does not end up `…notes.md.markdown`.
_FILETYPE_EXT = {
    "markdown": "md",
    "text": "txt",
    "plain": "txt",
    "python": "py",
    "javascript": "js",
    "typescript": "ts",
    "shell": "sh",
    "bash": "sh",
    "ruby": "rb",
    "golang": "go",
    "rust": "rs",
    "htm": "html",
}
_EXT_SHAPE_RE = re.compile(r"\A[a-z0-9]{1,8}\Z")
_SLACK_TOKEN_ERRORS = {
    "not_authed",
    "invalid_auth",
    "token_revoked",
    "account_inactive",
    "not_allowed_token_type",
}
_SLACK_AUTH_ERRORS = {
    "missing_scope",
    "no_permission",
    "access_denied",
    "team_access_not_granted",
}
_SLACK_GONE_ERRORS = {"file_not_found", "file_deleted", "channel_not_found"}
_MONOTONIC = time.monotonic


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def iso_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Ctx:
    vault: Path
    config: SlackArtifactSettings
    dry_run: bool = False
    token: str = ""
    patterns: list = field(default_factory=list)
    agent_dms: frozenset[str] = frozenset()
    _google: AuthorizedSession | None = None
    image_calls: int = 0
    image_call: ImageCall | None = None
    pilot_ids: frozenset[str] = frozenset()
    saved_html_only: bool = False
    web_answered: bool = False
    deadline: float = float("inf")
    notices: list[str] = field(default_factory=list)
    settings: Settings | None = None

    def budget_left(self) -> float:
        return self.deadline - _MONOTONIC()

    def google(self) -> AuthorizedSession:
        if self._google is None:
            if self.config.drive_credentials is None:
                raise ValueError("no Drive credential path")
            self._google = google_session(self.config.drive_credentials)
        return self._google


@dataclass
class Fetched:
    data: bytes | Path | None = None
    name: str = ""
    filetype: str = ""
    mimetype: str = ""
    reason: str | None = None
    detail: str = ""
    host_not_found: bool = False
    # A web server replied, even to refuse, so the connection works.
    answered: bool = False


@dataclass
class WorkItem:
    mirror: str
    fm: dict
    occ: Occurrence
    key: str
    repair_original: bool = False
    reextract_original: bool = False


# ── HTTP failure classification (status → taxonomy, never conflated) ─────────
def _http_reason(code: int) -> str:
    """401/403 ⇒ auth (transient: a re-auth fixes it). 404/410 ⇒ the surface is
    gone for good ⇒ PERMANENT `unsupported_surface`, so a dead link stops burning
    a retry slot every night. 429 ⇒ ratelimited. Everything else ⇒ network."""
    if code in (401, 403):
        return sac.REASON_AUTH
    if code in (404, 410):
        return sac.REASON_UNSUPPORTED_SURFACE
    if code == 429:
        return sac.REASON_RATELIMITED
    return sac.REASON_NETWORK


def _public_http_reason(code: int) -> str:
    """fetch_public's OWN override of `_http_reason` — 401/403 on the PUBLIC lane
    means the third-party surface itself demands a login this token deliberately
    does not carry (authenticated third-party surfaces are
    unsupported): a genuine, permanent no, distinct from the Slack/Drive lanes
    where the SAME status is a fixable re-auth gap. `_http_reason` itself stays
    untouched — Drive and the Slack download path call it too. A 405 means the
    endpoint does not support the public lane's only method (GET)."""
    if code in (401, 403):
        return sac.REASON_CREDENTIALED_SURFACE
    if code == 405:
        return sac.REASON_UNSUPPORTED_SURFACE
    return _http_reason(code)


def _slack_reason(message: str) -> str:
    slug = str(message).split(":")[-1].strip()
    if slug in _SLACK_TOKEN_ERRORS:
        return sax.REASON_MISSING_DEP
    if slug in _SLACK_AUTH_ERRORS:
        return sac.REASON_AUTH
    if slug in _SLACK_GONE_ERRORS:
        return sac.REASON_UNSUPPORTED_SURFACE
    if slug == "ratelimited":
        return sac.REASON_RATELIMITED
    return sac.REASON_NETWORK


class DownloadTooLarge(Exception):
    """The response passed its size limit."""


def read_download(resp, max_bytes: int = SLACK_MAX_BYTES, max_seconds: float = float("inf")) -> bytes | Path:
    """Spill large downloads to a private temporary file, never the vault.

    Raises DownloadTooLarge or TimeoutError at a limit and leaves no file behind. The socket timeout
    covers one read, so a slow body needs the total here. A server that stalls inside the chunk framing
    is stopped by the job's own timeout.
    """
    stop = _MONOTONIC() + max_seconds

    def chunks() -> Iterator[bytes]:
        total = 0
        while chunk := resp.read1(1024 * 1024):
            total += len(chunk)
            if total > max_bytes:
                raise DownloadTooLarge
            if _MONOTONIC() > stop:
                raise TimeoutError(f"download took more than {max_seconds:.0f} seconds")
            yield chunk

    body, head = chunks(), bytearray()
    for chunk in body:
        head += chunk
        if len(head) > INLINE_OBJECT_BYTES:
            break
    else:
        return bytes(head)
    with tempfile.NamedTemporaryFile(prefix="slack-artifact-", delete=False) as dest:
        path = Path(dest.name)
        try:
            dest.write(head)
            for chunk in body:
                dest.write(chunk)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    return path


def payload_size(data: bytes | Path | None) -> int:
    return data.stat().st_size if isinstance(data, Path) else len(data or b"")


def payload_head(data: bytes | Path) -> bytes:
    if isinstance(data, Path):
        with data.open("rb") as stream:
            return stream.read(4096)
    return data[:4096]


def discard_download(data: bytes | Path) -> None:
    if isinstance(data, Path):
        data.unlink(missing_ok=True)


# ── SSRF guard ─────────────────────────────────────────────────
def _is_public_ip(raw: str) -> bool:
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        return _is_public_ip(str(mapped))
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return False
    return not any(net.version == addr.version and addr in net for net in _EXTRA_BLOCKED_NETS)


def guard_public_url(url: str) -> Fetched | None:
    """Return a refusal when the URL cannot be fetched.

    Resolves the hostname FIRST and requires EVERY returned address to be public —
    one private answer in a round-robin set is a refusal, so a rebinding record
    cannot be laundered through a second A record. Residual, stated: the connect
    re-resolves, so a sub-second DNS flip is still theoretically possible; the
    accepted mitigation is that this fetcher sends no credentials and no cookies,
    so a rebound target gains nothing but a GET from this host."""
    parts = urllib.parse.urlsplit(str(url or ""))
    if parts.scheme.lower() != "https":
        return Fetched(reason=sac.REASON_UNSUPPORTED_SURFACE, detail="non-https scheme")
    host = parts.hostname or ""
    if not host:
        return Fetched(reason=sac.REASON_UNSUPPORTED_SURFACE, detail="no host in URL")
    try:
        infos = socket.getaddrinfo(host, parts.port or 443, proto=socket.IPPROTO_TCP)
    except (OSError, ValueError) as exc:
        host_not_found = isinstance(exc, socket.gaierror) and exc.errno in {
            socket.EAI_NONAME,
            socket.EAI_NODATA,
        }
        return Fetched(reason=sac.REASON_NETWORK, detail=f"dns failure: {exc}", host_not_found=host_not_found)
    addrs = sorted({str(info[4][0]) for info in infos})
    if not addrs:
        return Fetched(
            reason=sac.REASON_NETWORK,
            detail="dns failure: host resolved to no addresses",
            host_not_found=True,
        )
    bad = [a for a in addrs if not _is_public_ip(a)]
    if bad:
        return Fetched(
            reason=sac.REASON_UNSUPPORTED_SURFACE,
            detail=f"host resolves to a non-public address ({bad[0]})",
        )
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Redirects are followed BY HAND so every hop is re-guarded. Returning None
    makes urllib raise the 3xx as an HTTPError instead of chasing it silently."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_public(url: str) -> Fetched:
    """Guarded GET of an ordinary https URL. GET only, https
    only, ≤3 re-guarded redirect hops, content-type allowlist, 15s
    timeout, NO cookies (the opener carries no cookie processor) and NO auth
    header — ever."""
    # ProxyHandler({}) is EXPLICIT and load-bearing: urllib's default opener honors
    # https_proxy/ALL_PROXY, and a proxy resolves the hostname itself — the SSRF
    # guard above would then be guarding an address the connection never uses.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    current = str(url)
    answered = False
    for _hop in range(PUBLIC_MAX_REDIRECTS + 1):
        if refusal := guard_public_url(current):
            return replace(refusal, answered=answered)
        req = urllib.request.Request(  # https-only + SSRF-guarded above, re-guarded per hop
            current,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": ", ".join(PUBLIC_CTYPES),
            },
        )
        try:
            with opener.open(req, timeout=PUBLIC_TIMEOUT) as resp:
                answered = True
                return replace(_public_body(resp, current), answered=True)
        except urllib.error.HTTPError as exc:
            answered = True
            location = exc.headers.get("Location") if exc.code in _REDIRECT_CODES else None
            if not location:
                return Fetched(reason=_public_http_reason(exc.code), detail=f"HTTP {exc.code}", answered=True)
            current = urllib.parse.urljoin(current, location)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return Fetched(reason=sac.REASON_NETWORK, detail=f"{type(exc).__name__}: {exc}", answered=answered)
    return Fetched(
        reason=sac.REASON_UNSUPPORTED_SURFACE, detail=f"more than {PUBLIC_MAX_REDIRECTS} redirects", answered=True
    )


def _is_auth_shell(ctype: str, blob: bytes, size: int | None = None) -> bool:
    """The public-web analogue of `_is_login_shell`: Atlassian/Confluence/Jira/Notion
    answer HTTP 200 text/html with a sign-in or permission interstitial, and storing
    that would cite a login page AS the document. Authenticated
    third-party surfaces are deliberately unsupported, so this is the tell for them.

    STRONG evidence only, so an ordinary public page that merely has a `Sign in` nav
    link is never condemned: either the TITLE says it outright, or the whole body is
    tiny AND carries a marker."""
    if "text/html" not in str(ctype).lower():
        return False
    head = blob[:PUBLIC_AUTH_SHELL_BYTES].lower()
    if _AUTH_SHELL_TITLE_RE.search(head):
        return True
    return (len(blob) if size is None else size) <= PUBLIC_AUTH_SHELL_BYTES and any(
        m in head for m in _AUTH_SHELL_MARKERS
    )


def _public_body(resp, url: str) -> Fetched:
    ctype = str(resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ctype not in PUBLIC_CTYPES:
        return Fetched(
            reason=sax.REASON_UNSUPPORTED_FORMAT,
            detail=f"content-type {ctype or 'unknown'} is not on the public allowlist",
        )
    try:
        blob = read_download(
            resp, PUBLIC_MAX_BYTES if ctype == "application/pdf" else PUBLIC_MAX_TEXT_BYTES, PUBLIC_MAX_SECONDS
        )
    except DownloadTooLarge:
        return Fetched(reason=sac.REASON_OVERSIZE, detail=OVERSIZE_DETAIL)
    if _is_auth_shell(ctype, payload_head(blob), payload_size(blob)):
        discard_download(blob)
        return Fetched(
            reason=sac.REASON_UNSUPPORTED_SURFACE,
            detail="public GET returned a sign-in / permission shell, not the "
            "document — authenticated third-party surfaces are deliberately "
            "unsupported; nothing stored",
        )
    return Fetched(
        data=blob,
        name=_url_name(url, resp.headers.get("Content-Disposition")),
        mimetype=str(resp.headers.get("Content-Type") or ctype),
    )


def _url_name(url: str, disposition: str | None = None) -> str:
    match = re.search(r'filename="?([^";]+)', str(disposition or ""))
    if match:
        return match.group(1).strip()
    parts = urllib.parse.urlsplit(url)
    return Path(parts.path).name or (parts.hostname or "object")


# ── resolver: slack_file ───────────────────────────────────────
def _is_login_shell(
    final_url: str, ctype: str, blob: bytes, expect_html: bool, declared_size: int | None = None
) -> bool:
    """A Slack download that lost its scope answers HTTP 200 with the login shell.
    Four independent tells, any one of which condemns the bytes: the response did
    not finish on a files.slack.com host; the byte count disagrees with the size
    `files.info` declared for this file; it is HTML when the inventory says the
    attachment is not; or it carries the sign-in markup. 200 + wrong bytes is a
    FAILURE — it is never stored.

    The SIZE tell is the one that holds for html-classified attachments (the
    exemplar class), where the wrong-content-type tell is necessarily disabled: a
    login shell is a different document and cannot coincidentally weigh what the
    real file weighs. It is skipped when Slack declared no usable size."""
    host = (urllib.parse.urlsplit(str(final_url)).hostname or "").lower()
    if not (host == SLACK_FILE_HOSTS[0] or host.endswith(SLACK_FILE_HOSTS[1])):
        return True
    if declared_size and len(blob) != declared_size:
        return True
    is_html = "text/html" in str(ctype).lower()
    if is_html and not expect_html:
        return True
    head = blob[:4096].lower()
    return bool(
        is_html and b"slack" in head and (b"sign in" in head or b"signin" in head or b"/workspace-signin" in head)
    )


def _not_the_file() -> Fetched:
    return Fetched(
        reason=sac.REASON_AUTH,
        detail="download returned Slack's login shell, not the file "
        "(token lacks files:read, or the file is cross-team)",
    )


def _download_slack(url: str, headers: dict, expect_html: bool, declared_size: int | None = None) -> Fetched:
    req = urllib.request.Request(  # https URL is Slack-API-supplied (files.info) and the final host is re-checked below
        url, headers={"User-Agent": USER_AGENT}
    )
    host = urllib.parse.urlsplit(url).hostname or ""
    if not host.endswith(".slack.com"):
        # Fail closed before sending credentials to an unsupported download host.
        return Fetched(
            reason=sac.REASON_UNSUPPORTED_SURFACE,
            detail="non-Slack download host",
        )
    # add_unredirected_header, NOT headers=: urllib re-sends every ordinary header on
    # a redirect, so a 302 to a third-party host would hand that host the xoxp token
    # BEFORE the final-host check below ever runs. Unredirected headers are dropped
    # by HTTPRedirectHandler.redirect_request by construction, so the credential
    # cannot outlive the first hop. Never logged, never recorded.
    for name, value in headers.items():
        req.add_unredirected_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=SLACK_TIMEOUT) as resp:  # see above
            final, ctype = resp.geturl(), str(resp.headers.get("Content-Type") or "")
            blob = read_download(resp, declared_size or SLACK_MAX_BYTES)
    except DownloadTooLarge:
        return _not_the_file() if declared_size else Fetched(reason=sac.REASON_OVERSIZE, detail=OVERSIZE_DETAIL)
    except urllib.error.HTTPError as exc:
        return Fetched(reason=_http_reason(exc.code), detail=f"download HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return Fetched(reason=sac.REASON_NETWORK, detail=f"{type(exc).__name__}: {exc}")
    if _is_login_shell(final, ctype, payload_head(blob), expect_html) or (
        declared_size and payload_size(blob) != declared_size
    ):
        discard_download(blob)
        return _not_the_file()
    return Fetched(data=blob, mimetype=ctype)


def format_refusal(name: str, filetype: str = "", mimetype: str = "") -> Fetched | None:
    """Do not download media or archives that have no extractor."""
    fmt = sax.classify_format(name, filetype, mimetype)
    if fmt not in {"media", "archive"}:
        return None
    reason = sax.REASON_UNSUPPORTED_ARCHIVE if fmt == "archive" else sax.REASON_UNSUPPORTED_FORMAT
    return Fetched(reason=reason, detail="no extractor for media or archives; download not attempted")


def _pre_download(info: dict, name: str, filetype: str, mimetype: str, occ: Occurrence) -> Fetched | None:
    """Return inline snippets or format refusals without a download."""
    if mimetype == SLIDES or filetype == "gpres":
        return Fetched(reason=sac.REASON_SLIDES_EXPORT, detail="no Drive address for Slides")
    refusal = format_refusal(name, filetype, mimetype)
    if refusal is not None:
        return refusal
    content = info.get("content")
    if str(info.get("mode") or occ.mode or "") == "snippet" and isinstance(content, str) and content:
        return Fetched(data=content.encode("utf-8"), name=name, filetype=filetype, mimetype=mimetype)
    return None


def _fetch_canvas(canvas_id: str, client: WebClient) -> Fetched:
    method = "canvases.getContent"
    try:
        with sf._slack_errors(method):
            response = client.api_call(method, json={"canvas_id": canvas_id, "content_type": "markdown"})
    except sf.SlackReadError as exc:
        reason = {
            "missing_scope": sac.REASON_CANVAS_SCOPE,
            "canvas_not_found": sac.REASON_CANVAS_NOT_VISIBLE,
        }.get(exc.code, _slack_reason(exc.code))
        return Fetched(reason=reason, detail=f"{method}: {exc.code}")
    except RuntimeError as exc:
        return Fetched(reason=sac.REASON_NETWORK, detail=str(exc))
    content = response.get("content")
    if not isinstance(content, str):
        return Fetched(reason=sac.REASON_NETWORK, detail=f"{method}: no Markdown string returned")
    return Fetched(data=content.encode("utf-8"), mimetype="text/markdown")


def fetch_slack_file(occ: Occurrence, ctx: Ctx) -> Fetched:
    if str(occ.mode or "") in UNRETRIEVABLE_FILE_MODES:
        # Inventoried on purpose but unreachable BY DEFINITION — a tombstone has
        # no bytes and a hidden_by_limit file is past the workspace retention window.
        # PERMANENT and visible immediately, and short-circuited here so it never
        # spends an API call or a retry slot.
        return Fetched(
            reason=sac.REASON_UNSUPPORTED_SURFACE,
            detail=f"Slack reports this attachment as `{occ.mode}` — it has no retrievable bytes",
        )
    if not ctx.token:
        return Fetched(
            reason=sax.REASON_MISSING_DEP,
            detail=f"{ctx.config.slack.token_env} not set — re-auth pending",
        )
    headers = {"Authorization": f"Bearer {ctx.token}"}
    try:
        client = sf.slack_client(ctx.token)
        file_page = sf._slack_get("files.info", client, file=occ.id)
        info = file_page.get("file") or {}
    except (RuntimeError, ValueError) as exc:
        return Fetched(reason=_slack_reason(str(exc)), detail=f"files.info: {exc}")
    name = str(info.get("name") or occ.name or occ.id or "")
    filetype = str(info.get("filetype") or occ.filetype or "")
    mimetype = str(info.get("mimetype") or occ.mimetype or "")
    if drive := _external_drive(info, occ):
        return fetch_drive(*drive, occ, ctx)
    resolved = _pre_download(info, name, filetype, mimetype, occ)
    if resolved is not None:
        return resolved
    url = str(info.get("url_private_download") or info.get("url_private") or "")
    if mimetype == SLACK_CANVAS_MIME or filetype == "quip":
        got = _fetch_canvas(occ.id or "", client)
        filetype = "markdown"
    elif not url.startswith("https://"):
        got = Fetched(reason=sac.REASON_AUTH, detail="files.info returned no https download URL")
    else:
        size = info.get("size")
        got = _download_slack(
            url,
            headers,
            sax.classify_format(name, filetype, mimetype) == "html",
            size if isinstance(size, int) and not isinstance(size, bool) else None,
        )
    return (
        replace(got, name=name, filetype=filetype or got.filetype, mimetype=got.mimetype or mimetype)
        if got.data is not None
        else got
    )


def _external_drive(info: dict, occ: Occurrence) -> tuple[str, str] | None:
    if not (info.get("mode") == "external" or info.get("is_external") or occ.mode == "external" or occ.is_external):
        return None
    for key in ("url_private", "external_url"):
        surface, file_id = classify_url(str(info.get(key) or ""))
        if file_id:
            return surface, file_id
    return None


# ── resolver: Google Drive ─────────────────────────────────────
_GOOGLE_NATIVE = {
    SURFACE_DRIVE_DOC: DOC,
    SURFACE_DRIVE_SHEET: SHEET,
    SURFACE_DRIVE_SLIDE: SLIDES,
}


def _drive_reason(code: int) -> str:
    """Drive-lane override of `_http_reason`. A 401 rejects the host bearer itself:
    missing_dependency stays pending until credentials are repaired, never abandoned.
    Drive answers 404 for permission-denied
    exactly as it does for absent — it deliberately does not distinguish "not there"
    from "not visible to you" — so a doc shared with the owner an hour later must stay
    retryable: 404 ⇒ auth_error (TRANSIENT, visible, escalates after 3). The generic
    public-web lane keeps 404 PERMANENT, where a dead link really is dead."""
    if code == 401:
        return sax.REASON_MISSING_DEP
    return sac.REASON_AUTH if code == 404 else _http_reason(code)


def _google_get(url: str, session: AuthorizedSession) -> Fetched:
    with tempfile.NamedTemporaryFile(prefix="slack-artifact-", delete=False) as scratch:
        path = Path(scratch.name)
    try:
        return Fetched(data=get_download(url, session, path, GOOGLE_TIMEOUT))
    except GoogleHTTPError as exc:
        path.unlink(missing_ok=True)
        return Fetched(reason=_drive_reason(exc.code), detail=f"drive HTTP {exc.code}")
    except (RuntimeError, OSError) as exc:
        path.unlink(missing_ok=True)
        reason = sax.REASON_MISSING_DEP if isinstance(exc, GoogleCredentialsError) else sac.REASON_NETWORK
        return Fetched(reason=reason, detail=f"drive download: {type(exc).__name__}")


def _drive_export(native: str, file_id: str, session: AuthorizedSession, name: str) -> Fetched:
    got = Fetched(reason=sac.REASON_UNSUPPORTED_SURFACE, detail="no export for this surface")
    for mime, filetype in EXPORTS[native]:
        got = _google_get(
            f"{DRIVE_API}/{file_id}/export?mimeType={urllib.parse.quote(mime)}&supportsAllDrives=true",
            session,
        )
        if got.data is not None and (native != SLIDES or payload_size(got.data)):
            return replace(
                got,
                name=f"{name}-all-tabs.xlsx" if native == SHEET else f"{name}.{filetype}",
                filetype=filetype,
                mimetype=mime,
            )
        if isinstance(got.data, Path):
            got.data.unlink(missing_ok=True)
    if native == SLIDES:
        return Fetched(reason=sac.REASON_SLIDES_EXPORT, detail=got.detail or "empty export")
    return got


def fetch_drive(surface: str, file_id: str, occ: Occurrence, ctx: Ctx) -> Fetched:
    try:
        session = ctx.google()
    except (OSError, ValueError, TypeError) as exc:
        return Fetched(reason=sax.REASON_MISSING_DEP, detail=f"google credentials: {type(exc).__name__}")
    try:
        meta = json.loads(
            get_bytes(
                f"{DRIVE_API}/{file_id}?fields=id,name,mimeType&supportsAllDrives=true",
                session,
            )
        )
    except GoogleHTTPError as exc:
        return Fetched(reason=_drive_reason(exc.code), detail=f"files.get: HTTP {exc.code}")
    except (RuntimeError, ValueError) as exc:
        reason = sax.REASON_MISSING_DEP if isinstance(exc, GoogleCredentialsError) else sac.REASON_NETWORK
        return Fetched(reason=reason, detail=f"files.get: {type(exc).__name__}")
    name = str(meta.get("name") or occ.label)
    mime = str(meta.get("mimeType") or "")
    native = mime if mime in EXPORTS else _GOOGLE_NATIVE.get(surface)
    if native:
        return _drive_export(native, file_id, session, name)
    refusal = format_refusal(name, mimetype=mime)
    if refusal is not None:
        return refusal
    got = _google_get(f"{DRIVE_API}/{file_id}?alt=media&supportsAllDrives=true", session)
    return replace(got, name=name, mimetype=mime) if got.data is not None else got


def fetch_occurrence(occ: Occurrence, ctx: Ctx) -> Fetched:
    """Route one occurrence to its resolver. An unrouted surface is PERMANENT and
    visible — it wakes when an adapter or a decision adds that surface."""
    if occ.kind == KIND_FILE:
        return fetch_slack_file(occ, ctx)
    surface, file_id = classify_url(str(occ.url or ""))
    if surface == SURFACE_HTTPS_PUBLIC:
        fetched = fetch_public(str(occ.url))
        ctx.web_answered = ctx.web_answered or fetched.answered
        return fetched
    if file_id:
        return fetch_drive(surface, file_id, occ, ctx)
    return Fetched(reason=sac.REASON_UNSUPPORTED_SURFACE, detail="no approved read surface for this URL")


# ── vault write + commit (path-scoped, rollback-on-failure) ──────────────────
def commit_occurrence(ctx: Ctx, writes: list[tuple[str, bytes | Path]], msg: str) -> Committed:
    lock, bin_dir = ctx.config.slack.publish_lock, ctx.config.slack.bin_dir
    files = [(path, data) for path, data in writes if isinstance(data, bytes) and not path.startswith("originals/")]
    originals = [(path, data) for path, data in writes if path.startswith("originals/")]
    if originals and (problem := ensure_ignored(ctx.vault, lock, bin_dir=bin_dir)):
        return Committed(FAILED, problem)
    return commit_files(ctx.vault, files, msg, lock, originals=originals, bin_dir=bin_dir)


# ── landing one occurrence ───────────────────────────────────────────────────
def _ext_for(fetched: Fetched) -> str:
    """Extension for the immutable bytes file. The NAME's own suffix wins when we
    recognize it (it is what the human sees), then Slack's `filetype`, then the
    declared mimetype; `bin` is the fail-safe. Only recognized extensions are
    accepted, so `report.v2` cannot mint a `.v2` object."""
    suffix = Path(str(fetched.name or "")).suffix.lstrip(".").lower()
    if _EXT_SHAPE_RE.match(suffix) and sax.classify_format(name=f"x.{suffix}") != "unknown":
        return _FILETYPE_EXT.get(suffix, suffix)
    ftype = str(fetched.filetype or "").strip().lower()
    if sax.classify_format(filetype=ftype) != "unknown":
        canon = _FILETYPE_EXT.get(ftype, ftype)
        if _EXT_SHAPE_RE.match(canon):
            return canon
    return _MIME_EXT.get(str(fetched.mimetype or "").split(";")[0].strip().lower(), "bin")


def _extract_fields(item: WorkItem, fetched: Fetched, result, sha: str, rels: tuple[str, str]) -> dict:
    """The extract's frontmatter. Every attacker-influenceable value (`name`) goes
    through `safe_header` — it lands in a TRUSTED header region downstream."""
    occ = item.occ
    fields = {
        "type": sac.EXTRACT_TYPE,
        "slack_channel": str(item.fm.get("slack_channel") or ""),
        "slack_ts": str(item.fm.get("slack_ts") or ""),
        "msg_ts": occ.msg_ts,
        "occ_kind": occ.kind,
        "source_id": occ.source_id,
        "name": safe_header(fetched.name or occ.label, cap=INVENTORY_LABEL_CAP),
        "thread_mirror": item.mirror,
        "content_sha": sha,
        "extractor": result.extractor,
        "captured": iso_now(),
        "object": rels[0],
        "permalink": str(item.fm.get("permalink") or "") or None,
        "mimetype": fetched.mimetype or None,
        "filetype": fetched.filetype or None,
        "size": payload_size(fetched.data) or None,
        "mode": occ.mode,
        "pages": result.pages,
        "sheets": result.sheets,
    }
    return {k: v for k, v in fields.items() if v is not None}


def _keeps_original(occ: Occurrence) -> bool:
    return occ.kind == KIND_FILE or classify_url(occ.source_id)[0] in DRIVE_SURFACES


def _capture_paths(vault: Path, mirror: str, occ: Occurrence, ext: str, sha: str) -> tuple[str, str]:
    original, extract = sac.occurrence_paths(mirror, occ, ext)
    if (vault / extract).is_file():
        fields = mirror_frontmatter((vault / extract).read_text())
        if fields.get("content_sha") != sha:
            original, extract = sac.occurrence_paths(mirror, occ, ext, content_sha=sha)
    path = "originals/" + original.removeprefix("raw/") if _keeps_original(occ) else ""
    return path, extract


def _extract_occurrence(item: WorkItem, fetched: Fetched, ctx: Ctx) -> sax.ExtractResult:
    result = sax.extract(
        fetched.data or b"",
        name=fetched.name,
        filetype=fetched.filetype,
        mimetype=fetched.mimetype,
        tools=replace(ctx.config.tools, image_reader=lambda data, suffix: read_image(item, ctx, data, suffix)),
    )
    if result.reason != sax.REASON_HTML_DYNAMIC or not sac.is_web_page(item.occ.kind, item.occ.source_id):
        return result
    if not result.text:
        return sax.ExtractResult(reason=sax.REASON_NO_TEXT, detail="HTML has no extractable text or descriptions")
    return replace(result, ok=True, reason=None, text=f"Static text kept. {result.detail}\n\n{result.text}")


def land(item: WorkItem, fetched: Fetched, ctx: Ctx) -> sac.Outcome | None:
    """Keep authorized originals even when extraction fails."""
    result = _extract_occurrence(item, fetched, ctx)
    if result.reason == sax.REASON_IMAGE_DEFERRED:
        return None
    filtered_dm = ctx.patterns and sac.is_dm_mirror(item.mirror) and not is_agent_dm_cite(item.mirror, ctx.agent_dms)
    failed = sac.Outcome(reason=str(result.reason), last_error=result.detail)
    if not result.ok and (
        filtered_dm
        or (not _keeps_original(item.occ) and not result.extractor)
        or sax.classify_format(fetched.name, fetched.filetype, fetched.mimetype)
        in {"image", "media", "archive", "unknown"}
        or not payload_size(fetched.data)
    ):
        return failed
    if filtered_dm:
        probe = f"{fetched.name}\n{result.text}"
        if any(pattern.search(probe) for pattern in ctx.patterns):
            return sac.Outcome(
                reason=sac.REASON_FILTERED_PERSONAL,
                last_error="matched the DM personal-filter allowlist",
            )
    named = replace(item.occ, name=fetched.name or item.occ.label)
    sha = payload_sha(fetched.data)
    try:
        rels = _capture_paths(ctx.vault, item.mirror, named, _ext_for(fetched), sha)
        if not result.ok:
            result = replace(
                result,
                extractor=result.extractor or "unavailable",
                text=result.text or f"Text extraction unavailable ({result.reason}).",
            )
        fields = _extract_fields(item, fetched, result, sha, rels)
        if not rels[0]:
            fields.pop("object", None)
        writes: list[tuple[str, bytes | Path]] = [*extract_parts(rels[1], fields, neutralize_fence(result.text))]
    except (ValueError, OSError) as exc:
        return sac.Outcome(reason=sax.REASON_EXTRACTION, last_error=str(exc))
    if rels[0]:
        writes.append((rels[0], fetched.data or b""))
    success = sac.Outcome(static_html=result.extractor == sax.HTML_STATIC_EXTRACTOR) if result.ok else failed
    success = replace(success, object_rel=rels[0] or None, extract_rel=rels[1], content_sha=sha)
    return _commit_or_dry(item, ctx, named, writes, success)


def payload_sha(data: bytes | Path | None) -> str:
    if isinstance(data, Path):
        with data.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    return hashlib.sha256(data or b"").hexdigest()


def extract_parts(rel: str, fields: dict, body: str) -> list[tuple[str, bytes]]:
    """Keep every character, with each citable part fitting one hub read."""
    return split_extract(rel, fields, body, sac.render_extract)


def image_call_deferred(item: WorkItem, ctx: Ctx) -> bool:
    return ctx.budget_left() < IMAGE_TIMEOUT or (ctx.dry_run and item.key not in ctx.pilot_ids)


def read_image(item: WorkItem, ctx: Ctx, data: bytes, suffix: str) -> ImageResult:
    if image_call_deferred(item, ctx):
        return ImageResult(reason=sax.REASON_IMAGE_DEFERRED)
    ctx.image_calls += 1
    result = extract_image(data, suffix, ctx.config, ctx.image_call)
    if ctx.dry_run:
        print(json.dumps({"id": item.key, **asdict(result)}, ensure_ascii=True))
    return result


def _commit_or_dry(
    item: WorkItem,
    ctx: Ctx,
    named: Occurrence,
    writes: list[tuple[str, bytes | Path]],
    success: sac.Outcome,
) -> sac.Outcome | None:
    """Leave the worktree alone on dry runs and keep scanner failures retryable."""
    if ctx.dry_run:
        log("[artifact] dry-run would commit " + " + ".join(f"{rel} ({payload_size(blob)}B)" for rel, blob in writes))
        return None
    if ctx.settings is not None:
        pending = []
        for path, data in writes:
            if path.startswith(sac.RAW_PREFIX) and (ctx.vault / path).is_file():
                old = versions.git_bytes(ctx.vault, "show", f"HEAD:{path}")
                if old is not None and old != data:
                    pending.append(f"{path}@{queue.content_version(old)}")
        if pending:
            Capture(ctx.config.ledger, RECAPTURES).take(pending)
    outcome = commit_occurrence(
        ctx,
        writes,
        f"slack-artifact-raw: object {item.fm.get('slack_channel')} {item.fm.get('slack_ts')} occ{int(named.occ):02d}",
    )
    if outcome.ok:
        return success
    if outcome.reason == REFUSED:
        return sac.Outcome(reason=sac.REASON_CONTENT_BLOCKED, last_error=outcome.said)
    return sac.Outcome(reason=sax.REASON_EXTRACTION, last_error=outcome.said)


def _queue_recaptures(ctx: Ctx) -> list[str]:
    """Offer changed versions from Git and leave unoffered parts pending for the next run."""
    if ctx.settings is None or ctx.dry_run:
        return []
    pending = Capture(ctx.config.ledger, RECAPTURES)
    targets = pending.take([])
    if not targets:
        return []
    completed = []
    try:
        with held(ctx.config.slack.publish_lock), contextlib.closing(queue.open_db(ctx.settings)) as db:
            for target in targets:
                path, _, old = target.rpartition("@")
                content = versions.git_bytes(ctx.vault, "show", f"HEAD:{path}")
                if content is None:
                    # The extract left the vault, so there is nothing left to reread.
                    completed.append(target)
                    continue
                version = queue.content_version(content)
                try:
                    if version != old:
                        for source in queue.sources_at_path(db, path, old):
                            queue.enqueue(
                                db, replace(source, version=version, seen_at=datetime.now(UTC), recapture=True)
                            )
                except (OSError, ValueError, sqlite3.Error):
                    continue
                completed.append(target)
    except (OSError, sqlite3.Error):
        pass
    pending.settle(completed)
    failed = len(targets) - len(completed)
    return [f"slack-artifact-fetch: {failed} extract parts still due for recapture"] if failed else []


def process_one(item: WorkItem, ctx: Ctx) -> sac.Outcome | None:
    if item.repair_original and (saved := _saved_original(item, ctx.vault)):
        relative, fields, body, original = saved
        target = f"originals/{Path(relative).parent.relative_to('raw')}/{original.name}"
        fields["object"] = target
        return _commit_or_dry(
            item,
            ctx,
            item.occ,
            [(relative, sac.render_extract(fields, body).encode()), (target, original)],
            sac.Outcome(object_rel=target, extract_rel=relative, content_sha=fields["content_sha"]),
        )
    if item.reextract_original:
        if saved := _saved_original(item, ctx.vault):
            _, fields, _, original = saved
            if not ctx.saved_html_only or original.suffix.lower() in {".html", ".htm"}:
                return land(
                    item,
                    Fetched(
                        data=original,
                        name=str(fields["name"]),
                        mimetype=str(fields.get("mimetype") or ""),
                    ),
                    ctx,
                )
        if ctx.saved_html_only:
            return None
    occ = item.occ
    if (
        sax.classify_format(occ.name or "", occ.filetype or "", occ.mimetype or "") == "image"
        and image_suffix(occ.name or "", occ.filetype or "", occ.mimetype or "")
        and image_call_deferred(item, ctx)
    ):
        return None
    fetched = fetch_occurrence(item.occ, ctx)
    if fetched.reason is not None or fetched.data is None:
        return sac.Outcome(
            reason=str(fetched.reason or sac.REASON_NETWORK),
            last_error=fetched.detail or "no bytes returned",
            host_not_found=fetched.host_not_found,
        )
    try:
        return land(item, fetched, ctx)
    finally:
        discard_download(fetched.data)


def _saved_original(item: WorkItem, vault: Path) -> tuple[str, dict, str, Path] | None:
    folder = Path(sac.artifact_dir(item.mirror))
    matches = []
    for extract in (vault / folder).glob("*.extract.md"):
        if extract.is_symlink() or not extract.resolve().is_relative_to(vault.resolve()):
            continue
        text = extract.read_text(encoding="utf-8")
        fields = mirror_frontmatter(text)
        if (
            fields.get("thread_mirror"),
            str(fields.get("msg_ts")),
            fields.get("occ_kind"),
            fields.get("source_id"),
        ) != (item.mirror, item.occ.msg_ts, item.occ.kind, item.occ.source_id):
            continue
        obj = Path(str(fields.get("object") or ""))
        if obj.parent not in {
            folder,
            Path("originals") / folder.relative_to("raw"),
        } or obj.stem != extract.name.removesuffix(sac.EXTRACT_SUFFIX):
            continue
        original = vault / obj
        if original.is_symlink() or not original.resolve().is_relative_to(vault.resolve()):
            continue
        if original.is_file() and payload_sha(original) == fields.get("content_sha"):
            body = text.split("\n---\n", 1)[1].removeprefix("\n")
            matches.append((extract.relative_to(vault).as_posix(), fields, body, original))
    # Several saved revisions leave the latest one ambiguous. Fetch without touching them.
    return matches[0] if len(matches) == 1 else None


# ── mirror inventory scan ────────────────────────────────────────────────────
def scan_mirrors(vault: Path, *, since: str = "", channel: str = "", ts: str = "") -> list[WorkItem]:
    """Every occurrence in every mirror inventory, oldest thread first. Filters are
    pure path/frontmatter reads — no API calls, no ledger."""
    root = Path(vault) / RAW_SLACK_REL
    items: list[WorkItem] = []
    for path in sorted(root.rglob("*.md")) if root.is_dir() else []:
        rel = path.relative_to(vault).as_posix()
        match = sac.MIRROR_RE.match(rel)
        if not match:
            continue
        if since and f"{match.group(2)}-{match.group(3)}-{match.group(4)}" < since:
            continue
        try:
            fm = mirror_frontmatter(path.read_text(errors="replace"))
        except OSError as exc:
            log(f"[artifact] unreadable mirror {rel}: {exc}")
            continue
        if channel and str(fm.get("slack_channel") or "") != channel:
            continue
        if ts and str(fm.get("slack_ts") or "") != ts:
            continue
        _, occs = read_inventory(fm)
        items.extend(WorkItem(mirror=rel, fm=fm, occ=occ, key=sac.ledger_key(rel, occ)) for occ in occs)
    return items


def unblocked(config: SlackSettings, items: list[WorkItem], blocks: list[str]) -> list[WorkItem]:
    """Leave out files of a conversation blocked after its threads were captured, by the rules capture follows."""
    channels = {str(item.fm.get("slack_channel") or "") for item in items if not sac.is_dm_mirror(item.mirror)}
    dms = {str(item.fm.get("slack_channel") or "") for item in items if sac.is_dm_mirror(item.mirror)}
    kept = {*sf.resolve_channels(channels, [], blocks), *sf.resolve_dms(dms, [], blocks, sf.known_dms(config, dms))}
    return [item for item in items if str(item.fm.get("slack_channel") or "") in kept]


# ── ledger lane ──────────────────────────────────────────────────────────────
def _attempt_count(bucket: dict, key: str) -> int:
    row = bucket.get(key)
    if not isinstance(row, dict):
        return 0
    try:
        return max(0, int(row.get("attempts") or 0))
    except (TypeError, ValueError):
        return 0


def _pending_keys(
    ledger_p: Path,
    items: list[WorkItem],
    *,
    retry_transient: bool,
    dry_run: bool,
    vault: Path | None = None,
    scheduled: bool = False,
) -> list[WorkItem]:
    """Select unresolved occurrences under one short lock.
    `--retry-transient` clears the attempt counters first so a fixed dependency stops
    reading as escalated.
    `--max-objects` slices this list. Fewest attempts go first, so a persistent
    failure class cannot hold the first slots every night; then the newest message
    first, so a new file is not queued behind the whole older backlog. Stable
    sorting keeps scan order for equal attempts and timestamps."""
    with contextlib.nullcontext() if dry_run else state_lock(ledger_p):
        ledger = load_state(ledger_p)
        bucket = ledger_artifacts(ledger)
        if retry_transient:
            for row in bucket.values():
                if isinstance(row, dict) and row.get("state") == STATE_PENDING:
                    row["attempts"] = 0
            if not dry_run:
                save_state(ledger_p, ledger)
        now = datetime.now(UTC)
        retry_after = now if scheduled and not retry_transient else None
        pending = (
            pending_item
            for item in items
            if (pending_item := _due_item(item, bucket.get(item.key), vault, retry_after)) is not None
        )
        recent = (now - timedelta(days=7)).timestamp()
        return sorted(
            pending,
            key=lambda it: (
                float(it.occ.msg_ts) < recent,
                _attempt_count(bucket, it.key),
                -float(it.occ.msg_ts),
            ),
        )


def _due_item(item: WorkItem, row: dict | None, vault: Path | None, retry_at: datetime | None) -> WorkItem | None:
    if not row or row.get("reason") == sac.REASON_ABANDONED_AUTO:
        return item
    reason = row.get("reason")
    if retry_at is not None and reason in sac.BACKOFF_REASONS:
        attempts = int(row.get("attempts") or 0)
        if attempts >= sac.ESCALATE_ATTEMPTS:
            # Days between retries: 1, 2, 4, 8, 16, then monthly. A dead link stays cheap to keep.
            delay = min(30, 2 ** min(5, attempts - sac.ESCALATE_ATTEMPTS))
            if not _retry_due(row, retry_at, delay):
                return None
    if row.get("state") == STATE_EXTRACTED and not row.get("object") and _keeps_original(item.occ):
        return replace(item, repair_original=True)
    if reason == sax.REASON_HTML_RENDERER or (
        row.get("state") == STATE_PENDING
        and row.get("reason") == sax.REASON_MISSING_DEP
        and row.get("last_error") == "HTML rendering incomplete. Script-generated details may be missing."
    ):
        if reason == sax.REASON_HTML_RENDERER and retry_at is not None and not _retry_due(row, retry_at, 7):
            return None
        return replace(item, reextract_original=bool(row.get("object")))
    return item if not sac.is_resolved(row) or reextract_due(vault, item, row) else None


def _retry_due(row: dict, now: datetime, days: int) -> bool:
    try:
        return now - datetime.fromisoformat(row["at"]) >= timedelta(days=days)
    except (KeyError, TypeError, ValueError):
        return True


def reextract_due(vault: Path | None, item: WorkItem, row: dict | None) -> bool:
    """Repair old extraction ceilings without reopening refused images or rulings."""
    if not row:
        return False
    fmt = sax.classify_format(item.occ.name or "", item.occ.filetype or "", item.occ.mimetype or "")
    reason = row.get("reason")
    diagnostic = str(row.get("last_error") or "")
    reconsider = {
        sac.REASON_CROSS_TEAM: item.occ.kind == KIND_FILE,
        sax.REASON_HTML_DYNAMIC: not row.get("extract") and sac.is_web_page(item.occ.kind, item.occ.source_id),
        # An older version refused by size alone. A download that hit today's limit would only hit it again.
        sac.REASON_OVERSIZE: fmt not in {"image", "media"} and diagnostic != OVERSIZE_DETAIL,
        # The old OCR reason also covered images. Only this diagnostic identifies textless PDFs.
        sax.REASON_UNSUPPORTED_OCR: fmt in {"pdf", "unknown"} and row.get("last_error") == "pdf carries no text layer",
        sax.REASON_NO_TEXT: fmt in {"html", "unknown"} and row.get("last_error") == "HTML has no extractable text",
    }
    if reason in reconsider:
        return reconsider[reason]
    if vault is None or row.get("state") != STATE_EXTRACTED:
        return False
    rel = str(row.get("extract") or "")
    if not rel.startswith(sac.RAW_PREFIX) or ".." in Path(rel).parts:
        return False
    try:
        fm = mirror_frontmatter((vault / rel).read_text())
    except OSError:
        return False
    return bool(fm.get("truncated") or fm.get("partial") or fm.get("extractor") == "html-markdownify/2")


def reset_permanent(
    ledger_p: Path,
    reason: str,
    *,
    dry_run: bool,
    cohort: str | None = None,
    diagnostic: str | None = None,
) -> list[str]:
    """DELETE every `permanent` artifact row filed under `reason`, returning the
    keys (sorted) it removed or — under `dry_run` — would remove. A ruling
    always requires its cohort. Select an automatic abandonment by exact
    diagnostic or cohort; `legacy` selects rows without that field.

    DELETE, not flip-to-pending, on purpose: the row key is derived from the
    mirror (`ledger_key`), so `scan_mirrors` re-derives a missing key cleanly on
    the next tick and `apply_outcome` starts it at `attempts: 0`. A flipped row
    would carry its old attempt count and read as escalated in the digest the
    moment it failed once.

    This is the ONLY way back out of a permanent verdict, and it is deliberately
    manual + reason-scoped: `permanent` means "the bytes are the bytes" and is
    correct until the thing that judged them changes (a gate ruleset, an
    extractor). Re-fetching is idempotent — same key, same normalized URL — so a
    reset cannot double-land. Held under the ledger lock end-to-end so a
    concurrent tick can never read a half-pruned bucket."""
    cohort_reasons = {sac.REASON_ABANDONED, sac.REASON_ABANDONED_AUTO}
    if diagnostic is not None and reason == sac.REASON_ABANDONED:
        raise ValueError("--diagnostic cannot select a ruled abandonment")
    if diagnostic == "" and reason != sac.REASON_CONTENT_BLOCKED:
        raise ValueError("an empty --diagnostic only selects undocumented content blocks")
    if reason in cohort_reasons and cohort is None and diagnostic is None:
        raise ValueError(f"--reset-permanent={reason} requires --cohort ID")
    if reason not in cohort_reasons and cohort is not None:
        raise ValueError(f"--cohort only applies to {', '.join(sorted(cohort_reasons))}")
    with contextlib.nullcontext() if dry_run else state_lock(ledger_p):
        ledger = load_state(ledger_p)
        bucket = ledger_artifacts(ledger)
        keys = sorted(
            k
            for k, row in bucket.items()
            if isinstance(row, dict)
            and str(row.get("state") or "") == STATE_PERMANENT
            and str(row.get("reason") or "") == reason
            and (cohort is None or ("cohort" not in row if cohort == "legacy" else row.get("cohort") == cohort))
            and (diagnostic is None or (row.get("last_error") or "") == diagnostic)
        )
        if keys and not dry_run:
            for key in keys:
                del bucket[key]
            save_state(ledger_p, ledger)
    return keys


def run_reset(ledger: Path, reason: str, *, dry_run: bool, cohort: str | None, diagnostic: str | None) -> int:
    try:
        keys = reset_permanent(ledger, reason, dry_run=dry_run, cohort=cohort, diagnostic=diagnostic)
    except ValueError as exc:
        log(f"[artifact] reset refused: {exc}; nothing written")
        return 1
    verb = "would clear" if dry_run else "cleared"
    cohort_text = f" in cohort `{cohort}`" if cohort is not None else ""
    log(
        f"[artifact] {verb} {len(keys)} permanent `{reason}` row(s){cohort_text} — they return as work on the next tick"
    )
    for key in keys:
        log(f"[artifact]   {key}")
    return 0


def abandon_escalated(
    ledger_p: Path, *, expect_count: int, dry_run: bool, cohort: str
) -> tuple[list[str], dict[str, int]]:
    """Move every escalated row (`pending` at ESCALATE_ATTEMPTS or more) to
    `permanent` / `abandoned_by_ruling`. Returns the cohort's keys (sorted) and
    its per-reason mix as read BEFORE the move.

    Manual and one-shot: no tick calls this, so younger pending rows and new
    attachments keep retrying as before. `expect_count` is the guard against a
    tick that ran between the operator's measurement and this call: unless it
    equals the cohort size NOTHING is written. `attempts`, `at` and `last_error`
    are kept; the old reason is overwritten, so the returned mix (logged by
    run_abandon) is its only record. The caller classifies the abandonment reason
    to choose the state. Held under the ledger lock end-to-end, like reset_permanent."""
    cls = sac.reason_class(sac.REASON_ABANDONED)
    state = STATE_PENDING if cls == sac.CLASS_TRANSIENT else STATE_PERMANENT
    with state_lock(ledger_p):
        ledger = load_state(ledger_p)
        bucket = ledger_artifacts(ledger)
        keys = sorted(
            k
            for k, row in bucket.items()
            if isinstance(row, dict)
            and str(row.get("state") or "") == STATE_PENDING
            and _attempt_count(bucket, k) >= sac.ESCALATE_ATTEMPTS
        )
        mix: dict[str, int] = {}
        for key in keys:
            reason = str(bucket[key].get("reason") or "")
            mix[reason] = mix.get(reason, 0) + 1
        if keys and len(keys) == expect_count and not dry_run:
            for key in keys:
                bucket[key].update({"state": state, "reason": sac.REASON_ABANDONED, "cohort": cohort})
            save_state(ledger_p, ledger)
    return keys, mix


def run_abandon(ledger_p: Path, zone: tzinfo, *, expect_count: int, dry_run: bool) -> int:
    cohort = f"ruling-{datetime.now(zone).strftime('%Y%m%dT%H%M%S%f')}"
    keys, mix = abandon_escalated(ledger_p, expect_count=expect_count, dry_run=dry_run, cohort=cohort)
    mix_text = ", ".join(f"{reason} {n}" for reason, n in sorted(mix.items())) or "none"
    if len(keys) != expect_count:
        log(
            f"[artifact] abandon refused: {len(keys)} escalated row(s) found, "
            f"--expect-count {expect_count} ({mix_text}); nothing written"
        )
        return 1
    verb = "would abandon" if dry_run else "abandoned"
    log(
        f"[artifact] {verb} {len(keys)} escalated row(s) as permanent "
        f"`{sac.REASON_ABANDONED}` cohort `{cohort}` ({mix_text})"
    )
    for key in keys:
        log(f"[artifact]   {key}")
    return 0


def abandon_under_lane_lock(config: SlackArtifactSettings, zone: tzinfo, *, expect_count: int, dry_run: bool) -> int:
    """Exclude in-flight fetch outcomes before abandoning rows; dry runs stay lock-free."""
    try:
        with lane_lock(config.lock, dry_run=dry_run):
            return run_abandon(config.ledger, zone, expect_count=expect_count, dry_run=dry_run)
    except BlockingIOError:
        log("[artifact] abandon refused: fetch tick active; nothing written")
        return 1


# ── driver ───────────────────────────────────────────────────────────────────
def heal_kill_residue(ctx: Ctx) -> list[str]:
    """Startup self-heal for OUR namespace, as slack_fetch.heal_kill_residue does for its own.
    A SIGKILL between `git add` and `git commit` leaves this
    lane's paths staged in the vault index, and the other capture
    jobs exit when ANYTHING is staged — one interrupted tick would stop those lanes
    until it is cleared. slack_fetch's own heal only matches `raw/slack/`, which
    does NOT prefix-match `raw/slack-artifacts/` (hyphen, not slash), so this lane
    needs its own.

    Unstages ONLY staged paths under RAW_PREFIX; anything else is foreign and left
    alone (the same respect the other lanes show us). Reset only unstages — worktree
    content is never touched, and the occurrence has no ledger row either way, so the
    next tick simply re-commits it. Dry-run performs NO index mutation."""
    bin_dir = ctx.config.slack.bin_dir
    result = vault_git(ctx.vault, "diff", "--cached", "--name-only", bin_dir=bin_dir)
    if result.returncode != 0:
        return []
    ours = [p for p in (result.stdout or "").splitlines() if p.startswith(sac.RAW_PREFIX)]
    if not ours:
        return []
    if ctx.dry_run:
        log(f"[artifact] dry-run: would unstage {len(ours)} kill-residue path(s)")
        return []
    with held(ctx.config.slack.publish_lock):
        result = vault_git(ctx.vault, "reset", "-q", "HEAD", "--", *ours, bin_dir=bin_dir)
    if result.returncode != 0:
        log(f"[artifact] kill-residue unstage FAILED: {result.stderr.strip()[:200]}")
        return []
    log(
        f"[artifact] unstaged {len(ours)} kill-residue path(s) from a prior "
        f"interrupted run: {', '.join(ours[:3])}{'…' if len(ours) > 3 else ''}"
    )
    return ours


def run(ctx: Ctx, args: argparse.Namespace) -> int:
    ctx.notices.clear()
    config = ctx.config.slack
    ctx.token = os.environ.get(config.token_env, "")
    allow = read_allowlist(config)
    ctx.agent_dms = config.agent_dm_ids
    ctx.patterns = sf.compile_personal_filter(allow.sections["personal-filter"])
    if not (Path(ctx.vault) / RAW_SLACK_REL).is_dir():
        log(f"[artifact] no {RAW_SLACK_REL} under {ctx.vault}")
        return 1
    heal_kill_residue(ctx)

    ledger_p = ctx.config.ledger
    items = scan_mirrors(ctx.vault, since=args.since or "", channel=args.channel or "", ts=args.ts or "")
    items = unblocked(config, items, allow.sections["block"])
    todo = image_work(ctx, args, items, ledger_p)
    if ctx.saved_html_only:
        todo = [item for item in todo if item.reextract_original]
    cap = int(args.max_objects)
    batch = todo[:cap] if cap > 0 else todo
    before = snapshot(load_state(ledger_p))
    done = process_batch(ctx, ledger_p, batch)
    problems = run_problems(before, config, ctx.vault, load_state(ledger_p), allow, scrub_field)
    problems.extend(_queue_recaptures(ctx))
    ctx.notices.extend(problems)
    if problems:
        # Hermes puts stderr first in its short failure notice.
        log(problems[0])
    _finish(ctx, ledger_p, todo, batch, done)
    return int(bool(problems))


def image_work(ctx: Ctx, args: argparse.Namespace, items: list[WorkItem], ledger_p: Path) -> list[WorkItem]:
    pilot_file = getattr(args, "pilot_ids", None)
    if pilot_file is not None:
        ctx.pilot_ids = frozenset(line.strip() for line in pilot_file.read_text().splitlines() if line.strip())
        items = [item for item in items if item.key in ctx.pilot_ids]
        if ctx.saved_html_only:
            return [replace(item, reextract_original=True) for item in items]
    return (
        items
        if ctx.pilot_ids
        else _pending_keys(
            ledger_p,
            items,
            retry_transient=args.retry_transient,
            dry_run=ctx.dry_run,
            vault=ctx.vault,
            scheduled=getattr(args, "cron", False),
        )
    )


def record_batch_outcome(ledger_p: Path, key: str, outcome: sac.Outcome, done: dict, *, dry_run: bool) -> None:
    reason_class = sac.reason_class(outcome.reason) if outcome.reason is not None else None
    if not dry_run:
        record_artifact(ledger_p, key, outcome, iso_now(), permanent=reason_class == sac.CLASS_PERMANENT)
    count_key = reason_class or ("static_html" if outcome.static_html else "extracted")
    done[count_key] += 1


def process_batch(ctx: Ctx, ledger_p: Path, batch: list[WorkItem]) -> dict:
    done = {"extracted": 0, "static_html": 0, "transient": 0, "permanent": 0, "skipped": 0}
    ctx.web_answered = False
    web_failures: list[tuple[str, sac.Outcome]] = []
    for item in batch:
        if ctx.budget_left() <= 0:
            done["skipped"] = len(batch) - sum(done.values()) - len(web_failures)
            log("[artifact] budget exhausted — stopping cleanly")
            break
        try:
            outcome = process_one(item, ctx)
        except Exception as exc:
            # The per-occurrence blast wall. Broad ON PURPOSE: one malformed mirror
            # or one hostile URL must never take the whole nightly tick down, and
            # because the scan order is stable an uncaught error would kill the run
            # at the SAME occurrence every night — the lane would wedge permanently
            # and every newer mirror would starve behind it. Recorded as a TRANSIENT
            # extraction_error naming the exception class so it stays due for retry.
            outcome = sac.Outcome(reason=sax.REASON_EXTRACTION, last_error=f"unexpected {type(exc).__name__}: {exc}")
        if outcome is None:
            continue
        if outcome.reason == sac.REASON_NETWORK and sac.is_web_page(item.occ.kind, item.occ.url or ""):
            web_failures.append((item.key, outcome))
        else:
            record_batch_outcome(ledger_p, item.key, outcome, done, dry_run=ctx.dry_run)
    for key, outcome in web_failures:
        if ctx.web_answered:
            reason = sac.REASON_UNRESOLVABLE_HOST if outcome.host_not_found else sac.REASON_WEB_REQUEST
            outcome = replace(outcome, reason=reason)
        record_batch_outcome(ledger_p, key, outcome, done, dry_run=ctx.dry_run)
    return done


@contextlib.contextmanager
def lane_lock(lock_path: Path, *, dry_run: bool) -> Iterator[None]:
    if dry_run:
        yield
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def requeue_images(
    settings: Settings, config: SlackArtifactSettings, since: str, expect_count: int, *, dry_run: bool = False
) -> int:
    """Requeue confirmed image OCR refusals by profile message date, under both locks."""
    cutoff = date.fromisoformat(since)
    zone = settings.timezone
    ledger_p = config.ledger
    with (
        lane_lock(config.lock, dry_run=dry_run),
        contextlib.nullcontext() if dry_run else state_lock(ledger_p),
    ):
        ledger = load_state(ledger_p)
        bucket = ledger_artifacts(ledger)
        selected = []
        for item in scan_mirrors(settings.root):
            row = bucket.get(item.key, {})
            occ = item.occ
            if (
                row.get("state") == STATE_PERMANENT
                and row.get("reason") == sax.REASON_UNSUPPORTED_OCR
                and occ.kind == KIND_FILE
                and sax.classify_format(occ.name or "", occ.filetype or "", occ.mimetype or "") == "image"
                and image_suffix(occ.name or "", occ.filetype or "", occ.mimetype or "")
                and datetime.fromtimestamp(float(occ.msg_ts), zone).date() >= cutoff
            ):
                selected.append(item.key)
        if len(selected) != expect_count:
            raise ValueError(f"image requeue refused: found {len(selected)}, expected {expect_count}; nothing written")
        for key in selected:
            bucket[key].update(state=STATE_PENDING, reason=None, attempts=0, last_error="")
        if selected and not dry_run:
            save_state(ledger_p, ledger)
    return len(selected)


def _finish(ctx: Ctx, ledger_p: Path, todo: list[WorkItem], batch: list[WorkItem], done: dict) -> None:
    """Log batch counts and report a missing Slack token whenever uploads are waiting."""
    with contextlib.nullcontext() if ctx.dry_run else state_lock(ledger_p):
        bucket = ledger_artifacts(load_state(ledger_p))
        counts = sac.summarize(bucket)
    detail = sac.status_detail(counts)
    # Only attachments the token could actually fetch count as blocked — a tombstone
    # is unreachable with any token and must not read as a token symptom.
    waiting_files = sum(
        1
        for it in todo
        if it.occ.kind == KIND_FILE
        and str(it.occ.mode or "") not in UNRETRIEVABLE_FILE_MODES
        and not (it.repair_original and (bucket.get(it.key) or {}).get("object"))
    )
    token_blocked = not ctx.saved_html_only and not ctx.token and waiting_files > 0
    if token_blocked:
        detail = f"{ctx.config.slack.token_env} unset, {waiting_files} attachment(s) waiting · {detail}"
    log(
        f"[artifact] scanned={len(todo)} batch={len(batch)} "
        f"extracted={done['extracted'] + done['static_html']} "
        f"({done['static_html']} HTML static text kept) "
        f"transient={done['transient']} permanent={done['permanent']} "
        f"skipped={done['skipped']}"
        f" · {detail}"
    )
    if token_blocked:
        ctx.notices.append(
            f"⚠ slack-artifact-fetch: {ctx.config.slack.token_env} is unset while "
            f"{waiting_files} Slack attachment(s) are waiting — re-auth with the "
            "files:read scope"
        )


def _validate_args(args: argparse.Namespace, ap: argparse.ArgumentParser) -> None:
    if args.since and not _SINCE_RE.match(args.since):
        ap.error("--since must be YYYY-MM-DD")
    # A reason OUTSIDE the permanent taxonomy can only be a typo, and a typo that
    # silently matched nothing would read as "there was nothing to reset".
    if args.reset_permanent is not None and args.reset_permanent not in sac.PERMANENT_REASONS:
        ap.error(f"--reset-permanent takes a PERMANENT reason: {', '.join(sorted(sac.PERMANENT_REASONS))}")
    validate_image_args(args, ap)
    if args.abandon_escalated and args.reset_permanent is not None:
        ap.error("--abandon-escalated and --reset-permanent are separate runs")
    if args.cohort is not None and args.reset_permanent is None:
        ap.error("--cohort requires --reset-permanent")
    if args.diagnostic is not None and args.reset_permanent is None:
        ap.error("--diagnostic requires --reset-permanent")


def validate_image_args(args: argparse.Namespace, ap: argparse.ArgumentParser) -> None:
    maintenance = args.abandon_escalated or args.requeue_images_since is not None
    if maintenance != (args.expect_count is not None):
        ap.error("--abandon-escalated or --requeue-images-since requires --expect-count N")
    if args.requeue_images_since is not None:
        if not _SINCE_RE.fullmatch(args.requeue_images_since):
            ap.error("--requeue-images-since must be YYYY-MM-DD")
        try:
            date.fromisoformat(args.requeue_images_since)
        except ValueError:
            ap.error("--requeue-images-since must be YYYY-MM-DD")
        if args.abandon_escalated or args.reset_permanent is not None:
            ap.error("image requeue requires a separate run")
    if args.pilot_ids is not None and (
        (not args.dry_run and not args.saved_html_only) or maintenance or args.reset_permanent is not None
    ):
        ap.error("--pilot-ids requires --dry-run or --saved-html-only, without ledger maintenance")
    if args.expect_count is not None and args.expect_count < 0:
        ap.error("--expect-count must be nonnegative")


def argument_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Slack artifact retrieval + extraction sidecar")
    ap.add_argument("--settings", type=Path, help="instance TOML (defaults to HUB_SETTINGS)")
    ap.add_argument("--cron", action="store_true", help="apply the scheduled retry intervals")
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="resolve + extract but write nothing, commit nothing, and leave the ledger untouched",
    )
    ap.add_argument("--since", default="", help="only mirrors dated YYYY-MM-DD or later")
    ap.add_argument("--channel", default="", help="only this Slack conversation id")
    ap.add_argument("--ts", default="", help="only this parent thread ts")
    ap.add_argument(
        "--saved-html-only",
        action="store_true",
        help="retry incomplete HTML from verified local originals without fetching artifacts",
    )
    ap.add_argument("--max-objects", type=int, default=MAX_OBJECTS, help="occurrences per run (0 = unlimited)")
    ap.add_argument(
        "--retry-transient",
        action="store_true",
        help="reset attempt counters on pending occurrences first",
    )
    ap.add_argument(
        "--reset-permanent",
        nargs="?",
        const=sac.REASON_CONTENT_BLOCKED,
        default=None,
        metavar="REASON",
        help="DELETE permanent rows filed under REASON (default "
        f"{sac.REASON_CONTENT_BLOCKED}) so they requeue, then exit; "
        "honours --dry-run",
    )
    ap.add_argument(
        "--abandon-escalated",
        action="store_true",
        help="move every pending row at "
        f"{sac.ESCALATE_ATTEMPTS}+ attempts to permanent {sac.REASON_ABANDONED}, "
        "stamp a ruling cohort, then exit; needs --expect-count; honours --dry-run",
    )
    ap.add_argument(
        "--cohort",
        default=None,
        metavar="ID",
        help="with --reset-permanent=abandoned_by_ruling or abandoned_auto, clear only ID; "
        "use legacy for rows without a cohort field",
    )
    ap.add_argument(
        "--diagnostic",
        help="match the exact diagnostic, or use an empty value for undocumented content blocks",
    )
    ap.add_argument(
        "--budget-seconds",
        type=int,
        default=0,
        help="manual run budget in seconds (0 = unlimited)",
    )
    add_image_args(ap)
    return ap


def add_image_args(ap: argparse.ArgumentParser) -> None:
    ap.add_argument(
        "--pilot-ids",
        type=Path,
        help="ledger IDs, one per line, for a dry-run vision pilot or saved-HTML replay",
    )
    ap.add_argument(
        "--requeue-images-since",
        metavar="YYYY-MM-DD",
        help="requeue only confirmed image OCR rows since the profile message date, then exit",
    )
    ap.add_argument(
        "--expect-count",
        type=int,
        default=None,
        metavar="N",
        help="with --abandon-escalated or --requeue-images-since: the row count measured beforehand; "
        "any other count writes nothing and exits 1",
    )


@dataclass
class SlackShareCapture:
    rows: list[dict]
    notices: list[str]
    failed: bool


def capture_slack_shares(
    settings: Settings,
    config: SlackArtifactSettings,
    channels: Mapping[str, Channel],
    *,
    dry_run: bool,
) -> SlackShareCapture:
    """Capture Slack artifacts and return held rows for one chronological document batch."""
    token_env = config.slack.token_env
    if not os.environ.get(token_env):
        return SlackShareCapture([], [f"⚠ slack-artifact-fetch: {token_env} is unset"], True)
    ctx = _capture_context(settings, config, dry_run=dry_run, budget=config.budget_seconds)
    args = argparse.Namespace(since="", channel="", ts="", max_objects=0, retry_transient=False, cron=not dry_run)
    failed = bool(run_fetch(ctx, args))
    rows = file_shares(settings.root, channels, settings.timezone, config.slack.agent_dm_ids)
    return SlackShareCapture(rows, ctx.notices, failed)


def _capture_context(settings: Settings, config: SlackArtifactSettings, *, dry_run: bool, budget: float) -> Ctx:
    if not dry_run and repository_branch(settings) != settings.branch:
        raise ValueError("hub.branch: repository is not ready")
    deadline = _MONOTONIC() + budget if budget > 0 else float("inf")
    return Ctx(settings.root, config, dry_run=dry_run, deadline=deadline, settings=settings)


def main(argv: list[str] | None = None) -> int:
    ap = argument_parser()
    args = ap.parse_args(argv)
    _validate_args(args, ap)
    path = args.settings or os.environ.get("HUB_SETTINGS")
    if not path:
        ap.error("supply --settings or set HUB_SETTINGS")
    if args.budget_seconds < 0:
        ap.error("--budget-seconds requires a nonnegative number")
    try:
        settings = load(Path(path))
        config = read_slack_artifact_settings(settings)
        return _run_command(settings, config, args)
    except (OSError, ValueError, SettingsError) as exc:
        log(f"[artifact] {exc}")
        return 1


def _run_command(settings: Settings, config: SlackArtifactSettings, args: argparse.Namespace) -> int:
    if args.requeue_images_since is not None:
        try:
            count = requeue_images(
                settings,
                config,
                args.requeue_images_since,
                args.expect_count,
                dry_run=args.dry_run,
            )
        except (ValueError, BlockingIOError) as exc:
            log(f"[artifact] image requeue refused: {exc}")
            return 1
        log(f"[artifact] {'would requeue' if args.dry_run else 'requeued'} {count} images")
        return 0

    # A reset needs only the ledger lock. The lane lock would turn it into a
    # successful no-op during an active capture run.
    if args.reset_permanent is not None:
        return run_reset(
            config.ledger,
            args.reset_permanent,
            dry_run=args.dry_run,
            cohort=args.cohort,
            diagnostic=args.diagnostic,
        )
    if args.abandon_escalated:
        return abandon_under_lane_lock(config, settings.timezone, expect_count=args.expect_count, dry_run=args.dry_run)

    ctx = _capture_context(settings, config, dry_run=args.dry_run, budget=args.budget_seconds)
    ctx.saved_html_only = args.saved_html_only
    status = run_fetch(ctx, args)
    for line in ctx.notices:
        print(line)
    return status


def run_fetch(ctx: Ctx, args: argparse.Namespace) -> int:
    try:
        with lane_lock(ctx.config.lock, dry_run=ctx.dry_run):
            return run(ctx, args)
    except BlockingIOError:
        log("[artifact] previous run still active, skipping")
        return 0
    except Exception as exc:
        log(f"[artifact] unexpected failure: {type(exc).__name__}: {exc}")
        return 1
    finally:
        if ctx._google is not None:
            ctx._google.close()
            ctx._google = None


if __name__ == "__main__":
    sys.exit(main())
