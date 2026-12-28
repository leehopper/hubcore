"""Capture Drive files and return their rows for the caller's document batch.

Rechecks every document page with a Drive id, and lists authored files the owner opened, edited or was
shared in a window. Each new export's extract is committed under raw/drive/ and its original kept
under the ignored originals/drive/. Reads Drive only; never writes to it.
"""

from __future__ import annotations

import json
import re
import tempfile
import urllib.parse
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hubcore import documents
from hubcore.layout import header_fields
from hubcore.publish import repository_branch
from hubcore.settings import Settings, SettingsError
from hubhost import capture_documents
from hubhost import extractor as sax
from hubhost.artifact_state import Capture, capture_failures, record_capture_failures
from hubhost.capture_settings import adapter_path, adapter_table, read_capture_bin_dir, read_extraction_tools
from hubhost.extract_parts import extract_parts, joined_text
from hubhost.google import GoogleHTTPError, get_bytes, get_download, google_session, iter_items
from hubhost.hub_thread import one_line, read_header
from hubhost.mail_job import filed_owner_names, offer_contacts
from hubhost.mail_keys import PUBLIC_MAIL, People, domain_key, mail_domain, owner_frame
from hubhost.offers import DocumentOffer
from hubhost.vault_commit import commit_files

# One authorized GET of a googleapis.com URL; raises GoogleHTTPError or RuntimeError.
Fetch = Callable[[str], bytes]

API = "https://www.googleapis.com/drive/v3/files"
ALL_DRIVES = {"supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}
FIELDS = (
    "id,name,mimeType,modifiedTime,viewedByMeTime,modifiedByMeTime,sharedWithMeTime,size,trashed,"
    "webViewLink,owners(emailAddress,displayName),lastModifyingUser(emailAddress,displayName),"
    "sharingUser(emailAddress,displayName)"
)
DOC = "application/vnd.google-apps.document"
SHEET = "application/vnd.google-apps.spreadsheet"
SLIDES = "application/vnd.google-apps.presentation"
FOLDER = "application/vnd.google-apps.folder"
SHORTCUT = "application/vnd.google-apps.shortcut"
# A Google-native file's original is its export. Text exports are the same bytes for an unchanged
# file. A workbook is exported whole, since CSV holds only its first tab; those bytes differ per
# export, which costs at most one extra version per Drive edit.
EXPORTS = {
    DOC: (("text/markdown", "md"), ("text/plain", "txt")),
    SHEET: (("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"),),
    SLIDES: (
        ("application/pdf", "pdf"),
        ("application/vnd.openxmlformats-officedocument.presentationml.presentation", "pptx"),
    ),
}
AUTHORED = (*EXPORTS, *capture_documents.UPLOADS)
# The owner turned off copying for viewers: the file can be read in Drive but never taken.
REFUSED_DOWNLOADS = frozenset({"cannotDownloadFile", "cannotExportFile"})
FIRST_DAYS = 90
LATER_DAYS = 7
# A Drive id names folders in the vault, so nothing else is taken as one.
DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{10,}")
RAW = "raw/drive"
ORIGINALS = "originals/drive"
EXTRACT_TYPE = "drive-file"
LOG_TIME = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+")
# A form's answers carry such a time too, so only a table that names a refresh is a refresh log.
LOG_WORD = re.compile(r"\brefresh", re.IGNORECASE)
SLIDES_FAILURES = "drive_slides"
SLIDES_REFRESH_LIMIT = 5


@dataclass(frozen=True)
class DriveOptions:
    raw_tree: str = RAW
    originals_tree: str = ORIGINALS
    documents_tree: str = "documents"
    first_days: int = FIRST_DAYS
    later_days: int = LATER_DAYS
    tools: sax.ExtractionTools = field(default_factory=sax.ExtractionTools)


@dataclass(frozen=True)
class DriveSettings:
    credentials: Path
    people: People
    ledger: Path
    ledger_family: str
    bin_dir: str | None
    options: DriveOptions


def _tree(settings: Settings, field: str, value: object) -> str:
    if isinstance(value, str) and value.strip() and value.isprintable():
        tree = Path(value)
        if tree.parts and not tree.is_absolute() and not any(p.startswith(".") for p in tree.parts):
            try:
                return documents.confined(settings, value, text=False).relative_to(settings.root).as_posix()
            except ValueError:
                pass
    raise SettingsError(f"[drive] {field}: expected a relative folder under hub.root")


def read_drive_settings(settings: Settings) -> DriveSettings:
    table = adapter_table(settings.extra, "drive")
    credentials = adapter_path(table, "credentials", "drive", required=True)
    ledger = adapter_path(adapter_table(settings.extra, "capture"), "ledger", "capture", required=True)
    assert credentials is not None and ledger is not None
    family = table.get("ledger_family", SLIDES_FAILURES)
    if not isinstance(family, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", family):
        raise SettingsError("[drive] ledger_family: expected a name of letters, digits, _ or -")
    first_days, later_days = table.get("first_days", FIRST_DAYS), table.get("later_days", LATER_DAYS)
    for key, days in (("first_days", first_days), ("later_days", later_days)):
        if type(days) is not int or not 1 <= days <= 3650:
            raise SettingsError(f"[drive] {key}: expected a whole number of days from 1 to 3650")
    assert isinstance(first_days, int) and isinstance(later_days, int)
    options = DriveOptions(
        raw_tree=_tree(settings, "raw_tree", table.get("raw_tree", RAW)),
        originals_tree=_tree(settings, "originals_tree", table.get("originals_tree", ORIGINALS)),
        documents_tree=settings.layout.documents,
        first_days=first_days,
        later_days=later_days,
        tools=read_extraction_tools(settings),
    )
    return DriveSettings(credentials, owner_frame(settings), ledger, family, read_capture_bin_dir(settings), options)


@dataclass(frozen=True)
class DriveFile:
    id: str
    name: str
    mime: str
    modified: datetime
    shared: datetime | None
    size: int | None
    trashed: bool
    link: str
    owner: str
    modifier: str
    sharer: str
    owner_name: str
    modifier_name: str
    sharer_name: str


def _time(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def drive_file(meta: Mapping[str, object]) -> DriveFile | None:
    """A Drive files resource as a record, or None without an id or a modified time."""
    modified = _time(meta.get("modifiedTime"))
    if not DRIVE_ID.fullmatch(str(meta.get("id") or "")) or modified is None:
        return None

    owners = meta.get("owners")
    owner = owners[0] if isinstance(owners, list) and owners and isinstance(owners[0], dict) else {}
    modifier, sharer = meta.get("lastModifyingUser"), meta.get("sharingUser")
    modifier = modifier if isinstance(modifier, dict) else {}
    sharer = sharer if isinstance(sharer, dict) else {}
    size = meta.get("size")
    return DriveFile(
        str(meta["id"]),
        str(meta.get("name") or meta["id"]),
        str(meta.get("mimeType") or ""),
        modified,
        _time(meta.get("sharedWithMeTime")),
        int(str(size)) if str(size or "").isdigit() else None,
        bool(meta.get("trashed")),
        str(meta.get("webViewLink") or ""),
        str(owner.get("emailAddress") or ""),
        str(modifier.get("emailAddress") or ""),
        str(sharer.get("emailAddress") or ""),
        str(owner.get("displayName") or ""),
        str(modifier.get("displayName") or ""),
        str(sharer.get("displayName") or ""),
    )


@dataclass(frozen=True)
class Known:
    """What the hub holds for one Drive id across its pages."""

    # The latest moment any share or version of it was seen; a file not modified since is unchanged.
    seen: datetime
    held: frozenset[str]
    extract_due: bool = False
    text_original: bool = False
    # The latest version's saved text, when a Drive capture wrote it.
    extract: str = ""


def known_files(vault: Path, options: DriveOptions) -> tuple[dict[str, Known], bool]:
    """Each Drive id the document pages carry, and whether a Drive revision has landed before."""
    pages: dict[str, tuple[str, Known]] = {}
    joined: dict[str, str] = {}
    stub_upstreams: dict[str, str] = {}
    drive_seen = False
    for path in sorted((vault / options.documents_tree).glob("*.md")):
        if not documents.DOCUMENT_ID.fullmatch(path.stem) or not path.resolve().is_relative_to(vault):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        page = documents.parse(text, path)
        if page is None:
            if into := documents.joined_into(text, path.stem):
                joined[path.stem] = into
                upstream = header_fields(text).get("upstream", "")
                if upstream.startswith("gdoc:"):
                    stub_upstreams[upstream] = path.stem
            continue
        versions, shares = page.versions, page.occurrences
        if page.uid != path.stem or not page.holds(page.latest):
            continue
        times = [v.first_shared for v in versions] + [s.at for s in shares]
        drive = {s.version for s in shares if s.place.startswith(f"{options.raw_tree}/")}
        drive_seen = drive_seen or bool(drive)
        held = {page.latest} | {v.sha for v in versions if v.sha[:16] in drive}
        unread = {
            v.sha
            for v in versions
            if v.sha == page.latest
            and v.extract.startswith(f"{options.raw_tree}/")
            and (vault / v.extract).is_file()
            and read_header(vault / v.extract).get("extractor") == "unavailable"
        }
        pages[page.uid] = (
            page.upstream,
            Known(
                max(times),
                frozenset(held - unread),
                bool(unread),
                any(v.sha == page.latest and v.original.endswith(".txt") for v in versions),
                next((v.extract for v in versions if v.sha == page.latest and v.sha[:16] in drive), ""),
            ),
        )
    known: dict[str, Known] = {}
    links = list(pages.values())
    for upstream, uid in stub_upstreams.items():
        target = documents.resolve_join(uid, pages, joined)
        if target is not None:
            links.append((upstream, target[1]))
    for upstream, version in links:
        if not upstream.startswith("gdoc:"):
            continue
        before = known.get(upstream[5:])
        known[upstream[5:]] = (
            Known(
                max(version.seen, before.seen),
                before.held | version.held,
                before.extract_due or version.extract_due,
                before.text_original or version.text_original,
                max((before.seen, before.extract), (version.seen, version.extract))[1],
            )
            if before
            else version
        )
    return _mark_drive_text_captures(vault, known, options.raw_tree), drive_seen


def _mark_drive_text_captures(vault: Path, known: dict[str, Known], raw_tree: str) -> dict[str, Known]:
    """Select legacy Drive captures, including raw extracts that predate binding."""
    legacy: dict[str, Known] = {}
    for folder in (vault / raw_tree).glob("*"):
        prior = known.get(folder.name)
        if (prior and not prior.text_original) or not DRIVE_ID.fullmatch(folder.name):
            continue
        for path in folder.glob("*.extract.md"):
            fields = read_header(path)
            if fields.get("mimetype") == SLIDES and str(fields.get("object", "")).endswith(".txt"):
                seen = _time(fields.get("modified")) or datetime.min.replace(tzinfo=UTC)
                legacy[folder.name] = prior or Known(seen, frozenset(), text_original=True)
                break
    for file_id, prior in known.items():
        if prior.text_original and file_id not in legacy:
            known[file_id] = replace(prior, text_original=False)
    return known | legacy


def _files(fetch: Fetch, params: Mapping[str, str]) -> Iterable[tuple[DriveFile, Mapping[str, object]]]:
    """Every file a files.list query answers, page by page, with its raw resource."""
    query = {
        **params,
        **ALL_DRIVES,
        "corpora": "allDrives",
        "pageSize": "200",
        "fields": f"nextPageToken,files({FIELDS})",
    }
    for meta in iter_items(lambda url: json.loads(fetch(url)), API, query, "files"):
        if (found := drive_file(meta)) is not None:
            yield found, meta


def list_recent(fetch: Fetch, since: datetime, own_domains: frozenset[str]) -> tuple[dict[str, DriveFile], set[str]]:
    """Authored files opened, edited or shared since `since`, and the ids of outside shares.

    A share counts only from the owner's own domains; a file shared from outside lands once the
    owner opens or edits it. Only opening is a query term; edits and
    shares are read newest first and stop at the window's start.
    """
    stamp = since.isoformat(timespec="seconds")
    base = "trashed = false and (" + " or ".join(f"mimeType = '{mime}'" for mime in AUTHORED) + ")"
    found = {item.id: item for item, _ in _files(fetch, {"q": f"viewedByMeTime > '{stamp}' and {base}"})}
    outside: set[str] = set()
    for key, q in (
        ("modifiedByMeTime", f"modifiedTime > '{stamp}' and {base}"),
        ("sharedWithMeTime", f"sharedWithMe = true and {base}"),
    ):
        for item, meta in _files(fetch, {"q": q, "orderBy": f"{key} desc"}):
            moment = _time(meta.get(key))
            if moment is None or moment <= since:
                break
            if key == "sharedWithMeTime" and mail_domain(item.sharer) not in own_domains:
                outside.add(item.id)
                continue
            found.setdefault(item.id, item)
    return found, outside - found.keys()


def file_meta(fetch: Fetch, file_id: str) -> DriveFile | None:
    params = {"fields": FIELDS, "supportsAllDrives": "true"}
    return drive_file(json.loads(fetch(f"{API}/{file_id}?{urllib.parse.urlencode(params)}")))


def capture(
    download: Callable[[str], bytes | Path], item: DriveFile, tools: sax.ExtractionTools
) -> capture_documents.Captured | str:
    """The file's original bytes and text, or the reason code it could not be taken."""
    if item.mime in EXPORTS:
        exported = _export(download, item)
        if isinstance(exported, str):
            return exported
        original, ext = exported
    else:
        ext = capture_documents.UPLOADS[item.mime]
        original = download(f"{API}/{item.id}?alt=media&supportsAllDrives=true")
        if not _has_bytes(original):
            return "export_failed"
    result = sax.extract(
        original,
        name=f"file.{ext}",
        mimetype="" if item.mime in EXPORTS else item.mime,
        tools=tools,
    )
    return capture_documents.extracted(original, ext, result)


def _export(download: Callable[[str], bytes | Path], item: DriveFile) -> tuple[bytes | Path, str] | str:
    failure = "export_failed"
    for mime, ext in EXPORTS[item.mime]:
        params = urllib.parse.urlencode({"mimeType": mime, "supportsAllDrives": "true"})
        try:
            original = download(f"{API}/{item.id}/export?{params}")
        except GoogleHTTPError as error:
            failure = (
                "too_large"
                if error.reason == "exportSizeLimitExceeded"
                else "not_downloadable"
                if error.reason in REFUSED_DOWNLOADS
                else "export_failed"
            )
        except RuntimeError:
            if item.mime != SLIDES:
                raise
            failure = "export_failed"
        else:
            if _has_bytes(original):
                return original, ext
            failure = "export_failed"
    return failure


def _has_bytes(original: bytes | Path) -> bool:
    return bool(original.stat().st_size if isinstance(original, Path) else original)


def skip_reason(item: DriveFile) -> str:
    """Why a file is not taken at all, or empty when it is."""
    if item.mime == FOLDER:
        return "folder"
    if item.mime == SHORTCUT:
        return "shortcut"
    if item.trashed:
        return "trashed"
    if item.mime not in AUTHORED:
        return "not_authored"
    return ""


@dataclass(frozen=True)
class Landed:
    """One captured revision: the files to write and the `hub documents` row that names them."""

    files: tuple[tuple[str, bytes], ...]
    original: tuple[str, bytes | Path]
    row: dict
    extractor: str


def keys_for(item: DriveFile, own_domains: frozenset[str]) -> list[str]:
    """The owner's mail domain when it lies outside the owner's organization; none otherwise."""
    domain = mail_domain(item.owner)
    if not own_domains or not domain or domain in own_domains or domain in PUBLIC_MAIL:
        return []
    return [domain_key(domain)]


def land(
    item: DriveFile,
    got: capture_documents.Captured,
    own_domains: frozenset[str],
    captured: datetime,
    *,
    refresh_after: datetime | None = None,
    options: DriveOptions = DriveOptions(),
) -> Landed:
    sha = got.sha
    shared = item.shared if item.shared and item.shared > item.modified else None
    # A fixed export of an unchanged file must sort after its text version on the document page.
    at = max(shared or item.modified, refresh_after or item.modified).astimezone(captured.tzinfo)
    stem = f"{item.id}/{at:%Y-%m-%d}-{sha[:12]}"
    extract = f"{options.raw_tree}/{stem}.extract.md"
    original = f"{options.originals_tree}/{stem}.{got.ext}"
    fields = {
        "type": EXTRACT_TYPE,
        "drive_file_id": item.id,
        "name": " ".join(item.name.split()),
        "mimetype": item.mime,
        "modified": item.modified.isoformat(),
        "captured": captured.isoformat(timespec="seconds"),
        "content_sha": sha,
        "extractor": got.extractor,
        "link": item.link,
        "object": original,
    }
    by = (item.sharer if shared else item.modifier) or item.modifier or item.owner or "unknown"
    row = {
        "token": f"drive:{item.id}-{sha[:12]}",
        "sha": sha,
        "shared_at": at.isoformat(),
        "place": extract,
        "by": "".join(by.split()) or "unknown",
        "words": "",
        "title": item.name,
        "label": item.name,
        "original": original,
        "extract": extract,
        "upstream": f"gdoc:{item.id}",
        "link": item.link,
        "address": item.link,
        "keys": keys_for(item, own_domains),
        "owner": {"name": item.owner_name, "email": item.owner},
        "modifier": {"name": item.modifier_name, "email": item.modifier},
        "sharer": {"name": item.sharer_name, "email": item.sharer},
    }
    parts = tuple(extract_parts(extract, fields, got.text, capture_documents.render_extract))
    return Landed(parts, (original, got.original), row, got.extractor)


@dataclass
class Result:
    rows: list[dict] = field(default_factory=list)
    counts: Counter[str] = field(default_factory=Counter)
    # Files whose metadata read or capture failed stay due for the next run.
    failed: list[str] = field(default_factory=list)
    problem: str = ""
    notices: list[str] = field(default_factory=list)
    slides_recovered: set[str] = field(default_factory=set)
    own_addresses: frozenset[str] = frozenset()


def _due(
    fetch: Fetch,
    known: Mapping[str, Known],
    listed: Mapping[str, DriveFile],
    retry: set[str],
    result: Result,
    now: datetime,
) -> tuple[list[DriveFile], set[str]]:
    """Known and listed files that may hold a revision the hub lacks."""
    due: list[DriveFile] = []
    legacy: list[DriveFile] = []
    retired: set[str] = set()
    for file_id in sorted({*known, *listed, *retry}):
        item = listed.get(file_id)
        if item is None:
            try:
                item = file_meta(fetch, file_id)
            except (RuntimeError, ValueError) as error:
                # Drive answers 404 for an invisible file as for one that is gone.
                if isinstance(error, GoogleHTTPError) and error.code in (403, 404):
                    result.counts["not_visible"] += 1
                    retired.add(file_id)
                else:
                    result.counts["meta_failed"] += 1
                    detail = " ".join(str(error).split())[:160]
                    result.failed.append(f"{file_id} (metadata: {detail})")
                continue
            if item is None:
                result.counts["meta_failed"] += 1
                result.failed.append(f"{file_id} (incomplete metadata)")
                continue
        prior = known.get(file_id)
        result.counts["known_checked" if prior else "listed_new"] += 1
        if reason := skip_reason(item):
            result.counts[f"skipped_{reason}"] += 1
            retired.add(file_id)
        elif prior is None or item.modified > prior.seen or prior.extract_due:
            due.append(item)
        elif item.mime == SLIDES and prior.text_original:
            legacy.append(item)
        elif file_id in retry:
            due.append(item)
        else:
            result.counts["unchanged"] += 1
    # Rotate the nightly batch so failing exports cannot hold the first five slots indefinitely.
    start = now.date().toordinal() * SLIDES_REFRESH_LIMIT % max(1, len(legacy))
    return due + (legacy[start:] + legacy[:start])[:SLIDES_REFRESH_LIMIT], retired & retry


def drive_rows(
    vault: Path,
    fetch: Fetch,
    now: datetime,
    own_domains: frozenset[str],
    writer: Writer,
    *,
    download: Callable[[str], bytes | Path] | None = None,
    pending: Capture | None = None,
    options: DriveOptions = DriveOptions(),
) -> Result:
    """Offerable rows for every Drive revision the hub lacks. Fails closed on a listing error."""
    result = Result()
    known, drive_seen = known_files(vault, options)
    since = now - timedelta(days=options.later_days if drive_seen else options.first_days)
    try:
        listed, outside = list_recent(fetch, since, own_domains)
    except (GoogleHTTPError, RuntimeError, ValueError) as error:
        result.problem = f"the Drive listing failed: {' '.join(str(error).split())[:200]}"
        return result
    # A known file shared from outside is still rechecked as known.
    if left := len(outside - known.keys()):
        result.counts["skipped_outside_share"] = left
    retry = set(capture_failures(pending.path, pending.family)) if pending else set()
    slides_failed: dict[str, str] = {}
    due, retired = _due(fetch, known, listed, retry, result, now)
    for item in due:
        got = _attempt_capture(download or fetch, item, options.tools)
        if isinstance(got, str):
            result.counts[f"skipped_{got}"] += 1
            if item.mime == SLIDES:
                slides_failed[item.id] = f"{item.name} ({got})"
            elif got == "export_failed":
                result.failed.append(item.name)
            continue
        prior = known.get(item.id)
        if prior and (got.sha in prior.held or (item.mime == SHEET and _only_logged(vault, prior, got.text))):
            result.counts["same_text"] += 1
        else:
            refresh_after = prior.seen if prior and prior.text_original and item.mime == SLIDES else None
            landed = land(item, got, own_domains, now, refresh_after=refresh_after, options=options)
            if problem := writer(vault, landed):
                result.counts["skipped_commit_failed"] += 1
                result.failed.append(f"{item.name} ({problem[:80]})")
                continue
            result.counts["changed" if prior else "new"] += 1
            result.rows.append(landed.row)
            _note_unavailable(result, got, item.name)
        result.slides_recovered.add(item.id)
    result.slides_recovered.intersection_update(retry)
    if pending and not pending.dry_run:
        slides_failed = record_capture_failures(pending.path, pending.family, slides_failed, retired)
    result.notices = [
        f"Drive Slides stay due, PDF and PowerPoint exports unavailable: {name}" for name in slides_failed.values()
    ]
    result.rows.sort(key=lambda row: row["shared_at"])
    return result


def _only_logged(vault: Path, prior: Known, text: str) -> bool:
    """Whether a workbook differs from its saved text only by refresh log rows that say what earlier ones said.

    A connected sheet logs every refresh, and each row would otherwise make a version of the whole workbook.
    """
    try:
        saved = joined_text(vault, vault / prior.extract) if prior.extract else ""
    except (OSError, ValueError):
        return False

    def told(body: str) -> tuple[list[str], set[str], list[str]]:
        rows, logged = list[str](), list[str]()
        for table in re.split(r"\n\s*\n", body):
            lines = [line for line in table.splitlines() if line.strip()]
            log = any(LOG_TIME.search(line) and LOG_WORD.search(line) for line in lines)
            for line in lines:
                if log and LOG_TIME.search(line):
                    logged.append(LOG_TIME.sub("", line))
                else:
                    rows.append(line)
        # The newest row, at either end, says how the refresh stands now.
        return rows, set(logged), logged[:1] + logged[-1:]

    # The same text in other bytes can be a changed chart or comment, which the original shows.
    return bool(saved) and saved != text and told(saved) == told(text)


def _attempt_capture(
    download: Callable[[str], bytes | Path], item: DriveFile, tools: sax.ExtractionTools
) -> capture_documents.Captured | str:
    try:
        return capture(download, item, tools)
    except GoogleHTTPError as error:
        return "not_downloadable" if error.reason in REFUSED_DOWNLOADS else "export_failed"
    except RuntimeError:
        return "export_failed"


def _note_unavailable(result: Result, got: capture_documents.Captured, name: str) -> None:
    if got.extractor == "unavailable":
        result.counts["extract_unavailable"] += 1
        result.failed.append(f"{name} (extract unavailable; original kept)")


# Writes one revision's files and returns an empty string, or what went wrong.
Writer = Callable[[Path, Landed], str]


def dry_writer(vault: Path, landed: Landed) -> str:
    del vault, landed
    return ""


def locked_writer(publish_lock: Path, *, bin_dir: str | None) -> Writer:
    """A writer that keeps each original, then commits its extract as a `drive-raw` commit.

    A refused commit removes the extract it added, so the revision stays due for the next run.
    """

    def write(vault: Path, landed: Landed) -> str:
        message = f"drive-raw: {landed.row['upstream']} {landed.row['sha'][:12]}"
        path = vault / landed.files[0][0]
        if (vault / landed.original[0]).is_file() and path.is_file():
            previous = read_header(path)
            if previous.get("extractor") == landed.extractor == "unavailable":
                return ""
        return commit_files(
            vault,
            landed.files,
            message,
            publish_lock,
            originals=[landed.original],
            bin_dir=bin_dir,
        ).said

    return write


def capture_drive(
    settings: Settings,
    config: DriveSettings,
    *,
    dry_run: bool,
    now: datetime | None = None,
) -> Result:
    """Capture Drive revisions and return document rows with their contacts.

    Dry runs preview rows without filing extracts, originals or ledger updates.
    After a successful document offer, the caller clears `slides_recovered` in the configured
    failure family. A failed offer leaves those IDs due for another run.
    """
    vault, publish_lock = settings.root, settings.state / "publish.lock"
    if not dry_run and repository_branch(settings) != settings.branch:
        raise ValueError("hub.branch: repository is not ready")
    now = datetime.now(settings.timezone) if now is None else now.astimezone(settings.timezone)
    try:
        session = google_session(config.credentials)
    except (
        OSError,
        ValueError,
        TypeError,
    ) as error:  # fails closed when the credential file cannot load
        return Result(problem=f"no Google token: {type(error).__name__}")
    with session, tempfile.TemporaryDirectory(prefix="hub-drive-") as scratch:
        if not dry_run and (
            problem := capture_documents.ensure_ignored(
                vault, publish_lock, bin_dir=config.bin_dir, originals=config.options.originals_tree
            )
        ):
            return Result(problem=f"originals/ could not be ignored: {problem}")
        writer = dry_writer if dry_run else locked_writer(publish_lock, bin_dir=config.bin_dir)
        target = Path(scratch) / "download"
        result = drive_rows(
            vault,
            lambda url: get_bytes(url, session),
            now,
            config.people.own_domains,
            writer,
            download=lambda url: get_download(url, session, target),
            pending=Capture(config.ledger, config.ledger_family, dry_run),
            options=config.options,
        )
    result.own_addresses = config.people.own_mail
    return result


def offer_drive_people(settings: Settings, capture: Result, batch: Sequence[dict], offered: DocumentOffer) -> str:
    """After binding, offer contacts for the Drive rows the batch accepted.

    Pass the batch in its original offer order. Return a line for an operational failure,
    or an empty string.
    """
    accepted = {batch[i]["token"] for i in offered.accepted}
    contacts = [
        (row[role]["name"], row[role]["email"])
        for row in capture.rows
        if row["token"] in accepted
        for role in ("owner", "modifier", "sharer")
        if row[role]["name"] and row[role]["email"]
    ]
    if not contacts:
        return ""
    addresses = set(capture.own_addresses)
    try:
        _, problem = offer_contacts(
            settings,
            contacts,
            own_addresses=addresses,
            owner_names=filed_owner_names(settings, addresses),
            source="drive",
        )
    except (OSError, ValueError) as error:
        return one_line(str(error)) or type(error).__name__
    return one_line(problem)


def summary(result: Result) -> str:
    """One line of counts, with skips by reason."""
    counts = result.counts
    said = [
        f"{counts[k]} {k.replace('_', ' ')}"
        for k in ("known_checked", "unchanged", "same_text", "changed", "listed_new", "new")
    ]
    skips = sorted(
        (k.removeprefix("skipped_"), n)
        for k, n in counts.items()
        if k.startswith("skipped_") or k in ("not_visible", "meta_failed")
    )
    return ", ".join(said) + ("; skipped " + ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in skips) if skips else "")
