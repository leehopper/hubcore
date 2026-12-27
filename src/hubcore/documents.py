"""Shared files as documents: one generated page each, holding its versions and occurrences.

A document is the continuing work, a version is one exact set of bytes addressed by their hash,
and an occurrence is one time someone shared a version somewhere. A page grows by appended lines;
only its header fields change in place, and lines the core does not know are kept as they are.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import subprocess
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from hubcore import layout, queue
from hubcore import scope as scoping
from hubcore.layout import header_fields, scopes, subjects
from hubcore.publish import repository_branch, write_commit
from hubcore.scope import Key, scope_named, scope_slug
from hubcore.settings import Settings

CODES = ("known", "linked", "occurrence", "version", "document", "refused")
# A document's binding: not yet judged, judged (bound or new), joined into another page, or unsure.
BINDINGS = ("unjudged", "judged", "joined", "unsure")
# The queue family of a document's binding work; its source id is this prefix and the page id.
FAMILY = "document"
PREFIX = "document:"
WORDS = 300
DOCUMENT_ID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
SHA = re.compile(r"[0-9a-f]{64}")
_QUOTED = r'"(?:\\.|[^"\\])*"'
_VERSION = re.compile(rf"- v ([0-9a-f]{{64}}) (\S+) label ({_QUOTED}) original ({_QUOTED}|none) text ({_QUOTED})")
_OCCURRENCE = re.compile(
    rf"- s ([0-9a-f]{{16}}) (\S+) in ({_QUOTED}) by (\S+) words ({_QUOTED})(?: text ({_QUOTED}))?"
    rf"(?: link ({_QUOTED}))? id (\S+)( sensitive)?"
)


@dataclass(frozen=True)
class Share:
    """One offered occurrence. `scope` is a settled scope, empty when none; `keys` settle it."""

    token: str
    sha: str
    shared_at: datetime
    place: str
    by: str
    words: str
    title: str
    label: str
    original: str
    extract: str
    upstream: str = ""
    scope: str = ""
    keys: tuple[str, ...] = ()
    sensitive: bool = False
    # Where this share was made, and the document's own address when it has one; both opaque text.
    link: str = ""
    address: str = ""


@dataclass(frozen=True)
class Version:
    sha: str
    first_shared: datetime
    label: str
    original: str
    extract: str


@dataclass(frozen=True)
class Occurrence:
    version: str
    at: datetime
    place: str
    by: str
    words: str
    token: str
    # Words copied from a sensitive place keep that place's handling wherever they are read.
    sensitive: bool = False
    # This share's own text extract; empty on lines written before occurrences named theirs.
    extract: str = ""
    # Where this share was made; empty when its origin gave no link.
    link: str = ""


@dataclass(frozen=True)
class Document:
    uid: str
    path: Path
    title: str
    scope: str
    upstream: str
    latest: str
    entries: tuple[Version | Occurrence, ...]
    binding: str = "unjudged"
    latest_by: str = "first share"
    address: str = ""
    # Subject ids, the description written once, and pages this may be the same work as.
    subjects: tuple[str, ...] = ()
    description: str = ""
    related: tuple[str, ...] = ()

    @property
    def first_shared(self) -> datetime:
        return min(entry.first_shared if isinstance(entry, Version) else entry.at for entry in self.entries)

    @property
    def versions(self) -> tuple[Version, ...]:
        return tuple(entry for entry in self.entries if isinstance(entry, Version))

    @property
    def occurrences(self) -> tuple[Occurrence, ...]:
        return tuple(entry for entry in self.entries if isinstance(entry, Occurrence))

    def holds(self, sha: str) -> bool:
        return any(version.sha == sha for version in self.versions)


@dataclass(frozen=True)
class Decision:
    code: str
    # The page the share lands on, or for a token_changed refusal the page holding the token; empty
    # for a new document or any other refusal.
    uid: str = ""
    reason: str = ""


@dataclass(frozen=True)
class Outcome:
    token: str
    code: str
    uid: str = ""
    reason: str = ""


def _token(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.isprintable() and not any(c.isspace() for c in value)


def _quote(value: str) -> str:
    # JSON leaves these raw, and some readers split lines on them.
    text = json.dumps(value, ensure_ascii=False)
    return text.replace("\x85", "\\u0085").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def confined(settings: Settings, relative: str, text: bool) -> Path:
    """A file a page may name: under the hub root, in no dot-directory, and an extract only as text.

    Raises ValueError with a reason code: path_outside_root, hidden_path or not_text.
    """
    try:
        path = queue.source_path(settings, relative)
    except ValueError as error:
        raise ValueError("path_outside_root") from error
    if any(part.startswith(".") for part in path.relative_to(settings.root).parts):
        raise ValueError("hidden_path")
    if text and path.suffix.lower() not in {".md", ".txt"}:
        raise ValueError("not_text")
    return path


def _path(settings: Settings, relative: str, text: bool = False) -> str:
    return str(confined(settings, relative, text).relative_to(settings.root))


def _text(row: Mapping[str, object], key: str, required: bool = False) -> str:
    value = row.get(key, "")
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError(f"bad_{key}")
    try:
        # A lone surrogate from a JSON escape decodes but cannot be written to a page.
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError(f"bad_{key}") from error
    return value


def share(settings: Settings, row: Mapping[str, object]) -> Share:
    """Parse one batch row, or raise ValueError naming the first bad field."""
    for key in ("token", "sha", "by"):
        if not _token(row.get(key)):
            raise ValueError(f"bad_{key}")
    sha = str(row["sha"])
    if not SHA.fullmatch(sha):
        raise ValueError("bad_sha")
    try:
        shared_at = datetime.fromisoformat(_text(row, "shared_at", True))
    except ValueError as error:
        raise ValueError("bad_shared_at") from error
    if shared_at.tzinfo is None:
        raise ValueError("bad_shared_at")
    upstream, scope, keys = _text(row, "upstream"), _text(row, "scope"), row.get("keys", [])
    if upstream and not _token(upstream):
        raise ValueError("bad_upstream")
    link, address = _text(row, "link"), _text(row, "address")
    for key, value in (("link", link), ("address", address)):
        if value and not _token(value):
            raise ValueError(f"bad_{key}")
    # A key is one token, or a token and the party it names: `id=Party name`.
    if not isinstance(keys, list) or not all(isinstance(k, str) and _token(k.split("=", 1)[0]) for k in keys):
        raise ValueError("bad_keys")
    if scope and keys:
        raise ValueError("scope_and_keys")
    if scope and scope not in scopes(settings):
        raise ValueError("unknown_scope")
    if type(row.get("sensitive", False)) is not bool:
        raise ValueError("bad_sensitive")
    place = _path(settings, _text(row, "place", True))
    extract = _path(settings, _text(row, "extract", True), text=True)
    original = _path(settings, _text(row, "original")) if _text(row, "original") else ""
    if not (settings.root / extract).is_file():
        raise ValueError("extract_missing")
    kept = settings.root / original
    if original and kept.is_file() and hashlib.sha256(kept.read_bytes()).hexdigest() != sha:
        raise ValueError("sha_mismatch")
    return Share(
        str(row["token"]),
        sha,
        shared_at,
        place,
        str(row["by"]),
        _text(row, "words")[:WORDS],
        " ".join(_text(row, "title", True).split()),
        _text(row, "label"),
        original,
        extract,
        upstream,
        "" if scope == "shared" else scope,
        tuple(str(key) for key in keys),
        bool(row.get("sensitive", False)),
        link,
        address,
    )


def _fields(document: Document) -> dict[str, str]:
    fields = {"uid": document.uid, "type": "document", "title": document.title}
    if document.scope:
        fields["scope"] = document.scope
    if document.upstream:
        fields["upstream"] = document.upstream
    if document.address:
        fields["address"] = document.address
    fields |= {"binding": document.binding, "latest": document.latest, "latest_by": document.latest_by}
    if document.subjects:
        fields["subjects"] = " ".join(document.subjects)
    if document.description:
        fields["description"] = document.description
    if document.related:
        fields["related"] = " ".join(document.related)
    return fields


def _line(entry: Version | Occurrence) -> str:
    if isinstance(entry, Version):
        original = _quote(entry.original) if entry.original else "none"
        return (
            f"- v {entry.sha} {entry.first_shared.isoformat()} label {_quote(entry.label)} "
            f"original {original} text {_quote(entry.extract)}"
        )
    flag = " sensitive" if entry.sensitive else ""
    text = f" text {_quote(entry.extract)}" if entry.extract else ""
    link = f" link {_quote(entry.link)}" if entry.link else ""
    return (
        f"- s {entry.version} {entry.at.isoformat()} in {_quote(entry.place)} by {entry.by} "
        f"words {_quote(entry.words)}{text}{link} id {entry.token}{flag}"
    )


def render(document: Document) -> str:
    lines = ["---", *(f"{key}: {_quote(value)}" for key, value in _fields(document).items()), "---"]
    return "\n".join([*lines, *map(_line, document.entries)]) + "\n"


def _updated(text: str, before: Document, after: Document) -> str:
    """The page's text with changed header fields rewritten in place and new entries appended.

    Every other line, including any the core does not know, stays as it was.
    """
    lines = text.split("\n")
    end = lines.index("---", 1)
    old, new = _fields(before), _fields(after)
    for key, value in new.items():
        if old.get(key) == value:
            continue
        line = f"{key}: {_quote(value)}"
        at = next((n for n in range(1, end) if lines[n].startswith(f"{key}:")), None)
        if at is None:
            lines.insert(end, line)
            end += 1
        else:
            lines[at] = line
    for old_entry, new_entry in zip(before.entries, after.entries, strict=False):
        if old_entry != new_entry:
            # The one line that parses as the old entry is the one that changed.
            at = next((n for n, line in enumerate(lines) if _entry(line.rstrip("\r")) == old_entry), None)
            if at is not None:
                lines[at] = _line(new_entry)
    body = "\n".join(lines)
    if body and not body.endswith("\n"):
        body += "\n"
    return body + "".join(_line(entry) + "\n" for entry in after.entries[len(before.entries) :])


def _entry(line: str) -> Version | Occurrence | None:
    try:
        if match := _VERSION.fullmatch(line):
            sha, at, label, original, extract = match.groups()
            kept = "" if original == "none" else json.loads(original)
            return Version(sha, datetime.fromisoformat(at), json.loads(label), kept, json.loads(extract))
        if match := _OCCURRENCE.fullmatch(line):
            version, at, place, by, words, text, link, token, flag = match.groups()
            moment = datetime.fromisoformat(at)
            extract = json.loads(text) if text else ""
            kept = json.loads(link) if link else ""
            return Occurrence(
                version, moment, json.loads(place), by, json.loads(words), token, bool(flag), extract, kept
            )
    except ValueError:
        return None
    return None


def first_share(document: Document, version: Version) -> Occurrence | None:
    shares = [o for o in document.occurrences if o.version == version.sha[:16]]
    return min(shares, key=lambda o: o.at) if shares else None


def parse(text: str, path: Path) -> Document | None:
    """A document page, or None when its header is not one. Lines that are not entries are ignored."""
    header = header_fields(text)
    uid = header.get("uid", "")
    if header.get("type") != "document" or not DOCUMENT_ID.fullmatch(uid) or "latest" not in header:
        return None
    # Only a newline ends a line, so no quoted field can start another entry.
    body = text.split("\n---\n", 1)[1] if "\n---\n" in text else ""
    entries = tuple(entry for line in body.split("\n") if (entry := _entry(line.rstrip("\r"))) is not None)
    document = Document(
        uid,
        path,
        header.get("title", ""),
        header.get("scope", ""),
        header.get("upstream", ""),
        header["latest"],
        entries,
        header.get("binding", "unjudged"),
        header.get("latest_by", "first share"),
        header.get("address", ""),
        tuple(header.get("subjects", "").split()),
        header.get("description", ""),
        tuple(header.get("related", "").split()),
    )
    # A page with no version has nothing to address; it is not a document the rules can join.
    return document if document.versions else None


def scan(settings: Settings) -> dict[str, Document]:
    """Every document page by id: the identity index. A page that cannot be read is left out."""
    return {uid: document for uid, (document, _) in _pages(settings)[0].items()}


def _pages(settings: Settings) -> tuple[dict[str, tuple[Document, str]], list[bytes]]:
    """Each page with its text, and the bytes of pages in the folder that could not be read as text."""
    found: dict[str, tuple[Document, str]] = {}
    unreadable: list[bytes] = []
    for path in sorted((settings.root / settings.layout.documents).glob("*.md")):
        if not path.resolve().is_relative_to(settings.root):
            continue
        try:
            content = path.read_bytes()
        except OSError:
            continue
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            unreadable.append(content)
            continue
        document = parse(text, path)
        # A page copied under another name would make a second identity, so the name must be the id.
        if document is not None and document.uid == path.stem and document.uid not in found:
            found[document.uid] = (document, text)
    return found, unreadable


def fits(document: Document, share: Share | Document) -> bool:
    # Two settled scopes never share a page.
    return not (document.scope and share.scope and document.scope != share.scope)


def joined_into(text: str, uid: str) -> str:
    """The id of the page a joined page with this id names, or empty when the text is no such page."""
    header = header_fields(text)
    into = header.get("into", "")
    if header.get("binding") == "joined" and header.get("uid") == uid and DOCUMENT_ID.fullmatch(into):
        return into
    return ""


def _moved_ids(settings: Settings, known: Mapping[str, Document]) -> dict[str, str]:
    """The cloud id each joined page kept, mapped to the live page it now stands in."""
    joined = stubs(settings)
    moved: dict[str, str] = {}
    for uid in joined:
        try:
            upstream = header_fields((settings.root / settings.layout.documents / f"{uid}.md").read_text("utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        target = resolve_join(uid, known, joined)
        if upstream.get("upstream") and target is not None:
            moved.setdefault(upstream["upstream"], target.uid)
    return moved


def stubs(settings: Settings) -> dict[str, str]:
    """Each joined page's id and the id of the page it was joined into."""
    found: dict[str, str] = {}
    for path in sorted((settings.root / settings.layout.documents).glob("*.md")):
        try:
            into = joined_into(path.read_text(encoding="utf-8"), path.stem)
        except (OSError, UnicodeDecodeError):
            continue
        if into:
            found[path.stem] = into
    return found


def join(target: Document, joined: Document) -> Document:
    """The target after it takes the joined page's versions and shares; a version it holds is not repeated."""
    added = tuple(entry for entry in joined.entries if not (isinstance(entry, Version) and target.holds(entry.sha)))
    entries = (*target.entries, *added)
    return replace(
        target,
        scope=target.scope or joined.scope,
        upstream=target.upstream or joined.upstream,
        address=target.address or joined.address,
        latest=_latest(entries),
        entries=entries,
        subjects=tuple(dict.fromkeys((*target.subjects, *joined.subjects))),
        description=target.description or joined.description,
    )


def render_stub(document: Document, into: str) -> str:
    """A joined page: its identity and where it went, with no entries, so no index takes it as a document."""
    fields = {"uid": document.uid, "type": "document", "title": document.title}
    for key, value in (("scope", document.scope), ("upstream", document.upstream), ("address", document.address)):
        if value:
            fields[key] = value
    fields |= {"binding": "joined", "into": into}
    return "\n".join(["---", *(f"{key}: {_quote(value)}" for key, value in fields.items()), "---"]) + "\n"


def decide(known: Mapping[str, Document], share: Share, moved: Mapping[str, str] | None = None) -> Decision:
    """Where a share lands. The lasting id comes before bytes: a cloud file keeps its author's identity.

    `moved` maps the cloud id of a joined page to the live page it was joined into.
    """
    for document in known.values():
        for occurrence in document.occurrences:
            if occurrence.token == share.token:
                if occurrence.version != share.sha[:16]:
                    return Decision("refused", document.uid, "token_changed")
                return Decision("known", document.uid)
    # Earlier pages first, so a match is the document the share would have met first; on a tie the
    # page made first, as offer gives ids that sort in the order pages were made.
    pages = sorted(known.values(), key=lambda d: (min(v.first_shared.timestamp() for v in d.versions), d.uid))
    held = (moved or {}).get(share.upstream, "")
    by_id = [d for d in pages if share.upstream and (d.upstream == share.upstream or d.uid == held)]
    by_bytes = [d for d in pages if d.holds(share.sha)]
    fitting = [d for d in by_id if fits(d, share)]
    if fitting:
        target = fitting[0]
        return Decision("occurrence" if target.holds(share.sha) else "version", target.uid)
    holder = next((d for d in by_bytes if fits(d, share)), None)
    if holder is not None and (not share.upstream or not holder.upstream):
        return Decision("occurrence", holder.uid)
    other_scope = any(not fits(d, share) for d in (*by_id, *by_bytes))
    return Decision("document", reason="other_scope" if other_scope else "")


def _latest(entries: Sequence[Version | Occurrence]) -> str:
    versions = [entry for entry in entries if isinstance(entry, Version)]
    # A version's first share is its earliest occurrence: a share captured late may predate the v line.
    first = {version.sha[:16]: version.first_shared for version in versions}
    for entry in entries:
        if isinstance(entry, Occurrence) and entry.version in first:
            first[entry.version] = min(first[entry.version], entry.at)
    # The most recent first share; on a tie the version written later.
    return max(enumerate(versions), key=lambda pair: (first[pair[1].sha[:16]], pair[0]))[1].sha


def apply(document: Document | None, share: Share, path: Path, code: str) -> Document:
    """The page after a decided share lands on it. A new document passes None."""
    occurrence = Occurrence(
        share.sha[:16],
        share.shared_at,
        share.place,
        share.by,
        share.words,
        share.token,
        share.sensitive,
        share.extract,
        share.link,
    )
    version = Version(share.sha, share.shared_at, share.label, share.original, share.extract)
    if document is None:
        uid = path.stem
        return Document(
            uid, path, share.title, share.scope, share.upstream, share.sha, (version, occurrence), address=share.address
        )
    added = (version, occurrence) if code == "version" else (occurrence,)
    entries = (*document.entries, *added)
    return replace(
        document,
        # A join gives an unsettled page the scope and a page with no lasting id the share's.
        scope=document.scope or share.scope,
        upstream=document.upstream or share.upstream,
        address=document.address or share.address,
        latest=_latest(entries),
        entries=entries,
    )


Writer = Callable[[Settings, dict[Path, bytes], str], None]


def _linked(document: Document, share: Share) -> Document | None:
    """The page with a known share's missing link and the page's missing address filled in, or None."""
    entries = tuple(
        replace(entry, link=share.link)
        if isinstance(entry, Occurrence) and entry.token == share.token and share.link and not entry.link
        else entry
        for entry in document.entries
    )
    address = document.address or share.address
    if entries == document.entries and address == document.address:
        return None
    return replace(document, entries=entries, address=address)


def _nothing(settings: Settings, after: dict[Path, bytes], message: str) -> None:
    del settings, after, message


def _settled(settings: Settings, keys: tuple[str, ...], dry_run: bool) -> tuple[str, bool]:
    """The scope a share's keys settle, or empty when they settle none, and whether a scope was made."""
    parsed = [Key(*key.split("=", 1)) for key in keys]
    made = False
    if not dry_run:
        result = scoping.settle(settings, parsed)
        found, made = result.scope, bool(result.made)
    else:
        # The scope settle would give, without making a new party's scope. A name that would make one
        # counts as that scope here even if another key names a different scope.
        known = subjects(settings)
        named = {scope_named(known, key) or (scope_slug(key.name) if key.name else "") for key in parsed} - {""}
        found = next(iter(named)) if len(named) == 1 else "shared"
    return ("" if found == "shared" else found), made


def offer(settings: Settings, shares: Sequence[Share], dry_run: bool = False) -> list[Outcome]:
    """Land each share in share order, each seeing the ones before it, in one commit of type documents.

    Outcomes come back in the order the shares were given, one for each.
    """
    # Settling may make a scope, which takes the publish lock itself, so it happens before the lock.
    # A share whose token a page holds is known or refused whatever its scope, so it is not settled;
    # each distinct set of keys is settled once.
    held = {o.token for document in scan(settings).values() for o in document.occurrences}
    settled: dict[tuple[str, ...], str | None] = {}
    outcomes: list[Outcome | None] = [None] * len(shares)
    ready: list[tuple[int, Share]] = []
    for position, item in enumerate(shares):
        if not item.keys or item.token in held:
            ready.append((position, item))
            continue
        if item.keys not in settled:
            try:
                found, made = _settled(settings, item.keys, dry_run)
            except (ValueError, OSError, subprocess.CalledProcessError):
                found, made = None, False
            if made:
                # A new scope may now settle keys that settled none before, so earlier answers are stale.
                settled.clear()
            settled[item.keys] = found
        found = settled[item.keys]
        if found is None:
            outcomes[position] = Outcome(item.token, "refused", reason="unsettled")
        else:
            ready.append((position, replace(item, scope=found, keys=())))
    write: Writer = _nothing if dry_run else write_commit
    with (settings.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not dry_run and repository_branch(settings) != settings.branch:
            for position, item in ready:
                outcomes[position] = Outcome(item.token, "refused", reason="wrong_branch")
            return [o for o in outcomes if o is not None]
        pages, unreadable = _pages(settings)
        known = {uid: document for uid, (document, _) in pages.items()}
        moved = _moved_ids(settings, known)
        last = max(known, default="")
        folder = settings.root / settings.layout.documents
        landed: dict[int, Outcome] = {}
        for position, item in sorted(ready, key=lambda pair: pair[1].shared_at):
            # A page that cannot be read may hold this share's version or id; nothing lands until it is fixed.
            names = (item.token, item.sha[:16], item.upstream)
            if any(name and name.encode() in content for name in names for content in unreadable):
                outcomes[position] = Outcome(item.token, "refused", reason="page_unreadable")
                continue
            decision = decide(known, item, moved)
            if decision.code == "known" and (filled := _linked(known[decision.uid], item)) is not None:
                known[decision.uid] = filled
                outcome = outcomes[position] = Outcome(item.token, "linked", decision.uid)
                landed[position] = outcome
                continue
            if item.keys and decision.code not in {"known", "refused"}:
                # Its token was on a page when the lock was not held and is gone now; it was never settled.
                outcomes[position] = Outcome(item.token, "refused", reason="unsettled")
                continue
            if decision.code == "document":
                uid = last = _id_after(last)
            else:
                uid = decision.uid
            outcome = outcomes[position] = Outcome(item.token, decision.code, uid, decision.reason)
            if decision.code not in {"known", "refused"}:
                known[uid] = apply(known.get(uid), item, folder / f"{uid}.md", decision.code)
                landed[position] = outcome
        changed = {
            d.path: (render(d) if uid not in pages else _updated(pages[uid][1], pages[uid][0], d)).encode("utf-8")
            for uid, d in known.items()
            if uid not in pages or pages[uid][0] != d
        }
        if changed:
            try:
                write(settings, changed, _message([o for o in outcomes if o is not None]))
            except (OSError, subprocess.CalledProcessError):
                for position, outcome in landed.items():
                    outcomes[position] = replace(outcome, code="refused", reason="write_failed")
    return [o for o in outcomes if o is not None]


@dataclass(frozen=True)
class Verdict:
    """One judged document: bind into `target`, a new document, or unsure with `target` as related."""

    decision: str
    target: str
    subjects: tuple[str, ...]
    description: str


@dataclass(frozen=True)
class Bound:
    """What a verdict did: joined, judged, unsure, gone (the page is no longer a document),
    write_failed or wrong_branch. `rejudge` names a page whose latest version a join changed, with
    that version and its scope."""

    code: str
    into: str = ""
    rejudge: tuple[str, str, str] = ("", "", "")


_Page = TypeVar("_Page")


def resolve_join(uid: str, known: Mapping[str, _Page], joined: Mapping[str, str]) -> _Page | None:
    """The live page data a page id stands for now, following joins."""
    seen: set[str] = set()
    while uid in joined and uid not in seen:
        seen.add(uid)
        uid = joined[uid]
    return known.get(uid)


def record_binding(settings: Settings, uid: str, verdict: Verdict) -> Bound:
    """Write one verdict onto the pages as they are now, in one commit of type documents.

    A bind whose target now sits in another scope, or is the page itself, is written as unsure.
    """
    with (settings.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if repository_branch(settings) != settings.branch:
            return Bound("wrong_branch")
        pages, _ = _pages(settings)
        if uid not in pages:
            return Bound("gone")
        document, text = pages[uid]
        known = {key: page for key, (page, _) in pages.items()}
        target = resolve_join(verdict.target, known, stubs(settings)) if verdict.target else None
        usable = target is not None and target.uid != uid and fits(target, document)
        description = document.description or " ".join(verdict.description.split())
        judged = replace(document, subjects=verdict.subjects, description=description)
        changed: dict[Path, bytes] = {}
        rejudge = ("", "", "")
        if verdict.decision == "bind" and usable and target is not None:
            after = join(target, judged)
            changed[target.path] = _updated(pages[target.uid][1], target, after).encode("utf-8")
            changed[document.path] = render_stub(document, target.uid).encode("utf-8")
            code, into = "joined", target.uid
            if after.latest != target.latest:
                rejudge = (target.uid, after.latest, after.scope)
            message = f"documents: {uid} joined into {target.uid}"
        else:
            related = (target.uid,) if verdict.decision != "new" and usable and target is not None else ()
            unsure = verdict.decision != "new"
            after = replace(
                judged,
                binding="unsure" if unsure else "judged",
                related=tuple(dict.fromkeys((*document.related, *related))),
            )
            changed[document.path] = _updated(text, document, after).encode("utf-8")
            code, into = ("unsure" if unsure else "judged"), ""
            message = f"documents: {uid} {code}"
        # A judgment that changes nothing on the page, such as a second one, needs no commit.
        changed = {path: content for path, content in changed.items() if path.read_bytes() != content}
        try:
            if changed:
                write_commit(settings, changed, message)
        except (OSError, subprocess.CalledProcessError):
            return Bound("write_failed")
        return Bound(code, into, rejudge)


_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _id_after(last: str) -> str:
    """A new page id that sorts after every page made before it.

    `decide` breaks a tie between pages first shared at the same time by id, so ids made in the
    same millisecond must still sort in the order their pages were made.
    """
    uid = layout.new_subject_id()
    if uid > last:
        return uid
    value = sum(_ALPHABET.index(char) << (5 * (25 - n)) for n, char in enumerate(last)) + 1
    return "".join(_ALPHABET[(value >> shift) & 31] for shift in range(125, -1, -5))


def _message(outcomes: Sequence[Outcome]) -> str:
    counts = Counter(outcome.code for outcome in outcomes)
    parts = (f"{counts[code]} {code}" for code in ("document", "version", "occurrence", "linked") if counts[code])
    return f"documents: {', '.join(parts)}"


def version_files(settings: Settings, document: Document, sha: str, view: str) -> list[Path]:
    """The files of one version: its text extract with its parts in order, or its original."""
    version = next((v for v in document.versions if v.sha == sha or (len(sha) >= 16 and v.sha.startswith(sha))), None)
    if version is None:
        raise ValueError("version: not on this document")
    if view == "source":
        return [confined(settings, version.original, text=False)] if version.original else []
    if view != "text":
        raise ValueError("view: expected text or source")
    return extract_files(settings, version.extract)


def extract_files(settings: Settings, extract: str) -> list[Path]:
    """A text extract and its parts in order, each confined to the hub root."""
    first = confined(settings, extract, text=True)
    parts = [
        confined(settings, str(path.relative_to(settings.root)), text=True)
        for path in first.parent.iterdir()
        if path != first and _whole(settings, path.name) == first.name
    ]
    return [
        first,
        *sorted(parts, key=lambda path: [int(n) if n.isdigit() else n for n in re.split(r"(\d+)", path.name)]),
    ]


def _whole(settings: Settings, name: str) -> str:
    # The instance's same-document patterns name a part of a longer extract.
    for pattern in settings.search.same_document:
        name = re.sub(pattern, "", name)
    return name
