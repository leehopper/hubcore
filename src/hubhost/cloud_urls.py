"""Which surface a shared address names: a Google document, sheet, slide or file, a public page, or none.

Routing only: no network and no policy. The Slack artifact fetcher and the hub's file adapter both read it.
"""

from __future__ import annotations

import re
import urllib.parse

DRIVE_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{6,128}\Z")
SURFACE_DRIVE_DOC = "drive_doc"
SURFACE_DRIVE_SHEET = "drive_sheet"
SURFACE_DRIVE_SLIDE = "drive_slide"
SURFACE_DRIVE_FILE = "drive_file"
SURFACE_HTTPS_PUBLIC = "https_public"
SURFACE_UNSUPPORTED = "unsupported_surface"

_GOOGLE_DOC_PATHS = {
    "document": SURFACE_DRIVE_DOC,
    "spreadsheets": SURFACE_DRIVE_SHEET,
    "presentation": SURFACE_DRIVE_SLIDE,
}
DRIVE_SURFACES = frozenset({SURFACE_DRIVE_DOC, SURFACE_DRIVE_SHEET, SURFACE_DRIVE_SLIDE, SURFACE_DRIVE_FILE})

_ACCOUNT_SEGMENT_RE = re.compile(r"\A\d{1,3}\Z")


def _strip_account(segments: list[str]) -> list[str]:
    """Drop Chrome's multi-account selector wherever it appears: a signed-in browser
    copies `docs.google.com/document/u/0/d/<id>/edit` and
    `drive.google.com/file/u/1/d/<id>/view`. `u/<n>` is an ACCOUNT hint, never part
    of the document identity, so removing it lets ONE shape table cover both forms
    instead of permanently misfiling the commonest paste as unsupported_surface."""
    out: list[str] = []
    index = 0
    while index < len(segments):
        nxt = index + 1
        if segments[index] == "u" and nxt < len(segments) and _ACCOUNT_SEGMENT_RE.match(segments[nxt]):
            index += 2
            continue
        out.append(segments[index])
        index = nxt
    return out


def _classify_google(host: str, raw_segments: list[str], query: str) -> tuple[str, str | None]:
    """Google surfaces only. Anything Google-hosted that does not match a known
    document shape is `unsupported_surface`, NEVER https_public: an unauthenticated
    GET would return a sign-in page, not the document."""
    segments = _strip_account(raw_segments)
    if host == "docs.google.com" and len(segments) >= 3 and segments[1] == "d":
        surface = _GOOGLE_DOC_PATHS.get(segments[0])
        if surface and DRIVE_ID_RE.match(segments[2]):
            return surface, segments[2]
        return SURFACE_UNSUPPORTED, None
    if len(segments) >= 3 and segments[0] == "file" and segments[1] == "d" and DRIVE_ID_RE.match(segments[2]):
        return SURFACE_DRIVE_FILE, segments[2]
    ids = urllib.parse.parse_qs(query).get("id") or []
    if ids and DRIVE_ID_RE.match(ids[0]):
        return SURFACE_DRIVE_FILE, ids[0]
    return SURFACE_UNSUPPORTED, None


def classify_url(url: str) -> tuple[str, str | None]:
    """(surface, drive_file_id). Routing only — no network, no policy.

    Every `*.slack.com` URL is `unsupported_surface`, not just `/archives/`: an
    unauthenticated GET of any Slack URL returns the login shell (HTTP 200, wrong
    bytes), so treating them as public web would store a login page as evidence.
    A non-https scheme is likewise unsupported — the public resolver is https-only."""
    parts = urllib.parse.urlsplit(str(url or ""))
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() != "https" or not host:
        return SURFACE_UNSUPPORTED, None
    if host == "slack.com" or host.endswith(".slack.com"):
        return SURFACE_UNSUPPORTED, None
    if host in ("docs.google.com", "drive.google.com"):
        return _classify_google(host, [s for s in parts.path.split("/") if s], parts.query)
    return SURFACE_HTTPS_PUBLIC, None
