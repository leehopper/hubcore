from __future__ import annotations

import json
import re
import secrets
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from textwrap import dedent

from hubcore.settings import Settings

# A root is the one subject of its scope that takes whatever fits no closer subject.
ROOT_ABOUT = "Whatever belongs to this scope and fits no closer subject."

_QUOTED_NAME = r'"(?:[^"\\]|\\.)*"' + r"|'(?:[^']|'')*'"
_QUOTED_ALIAS = re.compile(_QUOTED_NAME)
_FLOW_SPACE = re.compile(r"(?:[ \t\r\n]|#[^\n]*+)*+")
_HORIZONTAL = re.compile(r"[ \t]*")
_BLOCK_ALIAS = re.compile(r"( *)-[ \t]+(.+)")


@dataclass(frozen=True)
class Subject:
    uid: str
    title: str
    type: str
    scope: str
    status: str
    path: Path
    # One line on what belongs under the subject, for whoever files against the map.
    about: str = ""
    # On a root: the first-party keys and names that settle a source as this scope's.
    keys: tuple[str, ...] = ()
    # The topics this subject grew from, each as the root it sits under and its title. Their
    # records stay in the root's files, because a record is never moved.
    topics: tuple[tuple[str, str], ...] = ()
    into: str = ""
    aliases: tuple[str, ...] = ()
    retired: tuple[str, ...] = ()
    org: str = ""
    page_links: tuple[str, ...] = ()


@dataclass(frozen=True)
class _AliasField:
    start: int
    end: int
    names: tuple[str, ...] | None
    indent: str | None = None
    comment: str = ""


def source_folders(settings: Settings) -> set[str]:
    return {settings.layout.sources, *(folder.path for folder in settings.search.folders if folder.kind == "source")}


def topic_key(title: str) -> str:
    return " ".join(title.split()).casefold()


def _topics(value: str) -> tuple[tuple[str, str], ...]:
    pairs = (part.partition(":") for part in value.split(" | ") if part.strip())
    return tuple((root.strip(), " ".join(title.split())) for root, _, title in pairs if title.strip())


def new_subject_id() -> str:
    alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
    value = ((time.time_ns() // 1_000_000) << 80) | int.from_bytes(secrets.token_bytes(10), "big")
    return "".join(alphabet[(value >> shift) & 31] for shift in range(125, -1, -5))


def _header_lines(text: str) -> list[str]:
    lines = [line.rstrip("\r") for line in text.split("\n")]
    if lines[0] == "---" and "---" in lines[1:]:
        return lines[1 : lines.index("---", 1)]
    return []


def header_fields(text: str) -> dict[str, str]:
    """Read scalar fields from a Markdown header, ignoring malformed fields."""
    return _header_fields(_header_lines(text))


def _contact_block(header: str, field: str) -> str:
    block = re.search(rf"(?m)^{field}:[ \t]*\n((?:(?:[ \t]+|- )[^\n]*\n?)*)", header)
    return block[1] if block else ""


def _contact_rows(header: str, field: str) -> Iterator[list[str]]:
    block = _contact_block(header, field)
    first = _BLOCK_ALIAS.match(block)
    if first is None:
        return
    indent = first[1]
    field_indent = indent + "  "
    # Split at the outer list indentation so an attendee's email list stays in its row.
    for row in re.split(rf"(?m)^{indent}- ", block)[1:]:
        item, _, rest = row.partition("\n")
        yield [item, *(line.removeprefix(field_indent) for line in rest.splitlines() if line.startswith(field_indent))]


def participant_keys(text: str) -> tuple[str, ...]:
    """Read filed email keys for writer context."""
    if not text.startswith(("---\n", "---\r\n")) or not any(
        f"\n{field}:" in text for field in ("participants", "organizer", "attendees", "people")
    ):
        return ()
    lines = _header_lines(text)
    header = "\n".join(lines)
    addresses: list[str] = []
    for row in re.split(r"(?m)^[ \t]*- ", _contact_block(header, "participants"))[1:]:
        first, _, _ = row.partition("\n")
        if first.startswith(("name:", "email:", "trusted:")):
            fields = _header_fields([line.lstrip() for line in row.splitlines()])
            if fields.get("trusted", "true") == "true":
                addresses.append(fields.get("email", ""))
        elif not first.startswith(("{", "[")):
            # Older mail files use a string, with no trust mark. It can only look up a filed key.
            value = _header_fields([f"value: {first}"]).get("value", "")
            _, angle, address = value.rpartition("<")
            addresses.append(address[:-1] if angle and address.endswith(">") else value)

    fields = _header_fields(lines)
    kind = fields.get("type")
    if kind == "calendar-event":
        organizer = dedent(_contact_block(header, "organizer")).splitlines()
        for row in (organizer, *_contact_rows(header, "attendees")):
            contact = _header_fields(row)
            if contact.get("trusted", "true") == "true":
                addresses.append(contact.get("email", ""))
    elif kind in {"meeting", "transcript"} and fields.get("meeting_id"):
        # Filed Krisp pages can carry an address in the attendee label.
        read_labels = fields.get("source") == "krisp"
        for row in _contact_rows(header, "attendees"):
            contact = _header_fields(row)
            if contact.get("trusted", "true") != "true":
                continue
            if emails := _alias_field(row, "emails"):
                addresses.extend(emails.names or ())
            if read_labels:
                addresses.append(contact.get("label", ""))
    elif kind in {"note", "transcript"} and (attendees := _alias_field(lines, "attendees", fold_lines=True)):
        addresses.extend(attendees.names or ())
    else:
        for row in _contact_rows(header, "people"):
            contact = _header_fields(row)
            if contact.get("trusted", "true") == "true":
                addresses.append(contact.get("email", ""))

    keys = (f"email:{address.lower()}" for address in addresses if re.fullmatch(r"[^@\s<>]+@[^@\s<>]+", address))
    return tuple(dict.fromkeys(keys))


def render_header(fields: Mapping[str, str]) -> str:
    """Render string fields as Markdown front matter, including a trailing newline."""
    lines = [f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in fields.items()]
    return "\n".join(["---", *lines, "---", ""])


def _header_fields(lines: list[str]) -> dict[str, str]:
    # Only a newline ends a header line, and the first value of a key stands, so text inside a
    # value can never add or replace a key such as the scope.
    result: dict[str, str] = {}
    for line in lines:
        match = re.fullmatch(r"([a-zA-Z_][\w-]*):\s*(.+)", line)
        if not match or match.group(1) in result:
            continue
        key, value = match.groups()
        if value.startswith('"'):
            try:
                decoded = json.loads(value)
            except json.JSONDecodeError:
                continue
            if isinstance(decoded, str):
                result[key] = decoded
        elif value.startswith("'") and value.endswith("'"):
            result[key] = value[1:-1].replace("''", "'")
        elif not value.startswith(("[", "{", "|", ">", "#")):
            result[key] = value.split(" #", 1)[0].strip()
    return result


def _alias_name(value: str) -> str:
    value = value.strip()
    if value.startswith(('"', "'")):
        match = re.fullmatch(rf"({_QUOTED_NAME})(?:[ \t]+#.*)?", value)
        if not match:
            raise ValueError("invalid quoted alias")
        quoted = match[1]
        return json.loads(quoted) if quoted.startswith('"') else quoted[1:-1].replace("''", "'")
    return re.split(r"[ \t]+#", value, maxsplit=1)[0].strip()


def _skip_flow_space(text: str, at: int) -> int:
    match = _FLOW_SPACE.match(text, at)
    assert match is not None  # The expression can always match the empty string.
    return match.end()


def _flow_close(text: str) -> int | None:
    """Find the first complete list, keeping both readings of an adjacent comment marker."""
    # Each character advances a fixed set of lexical states. A comment or escape jumps ahead.
    pending = {1: {"item"}}
    end = text.find("\n")
    for at in range(1, len(text)):
        if at > end:
            end = text.find("\n", at)
        if end < 0:
            end = len(text)
        states = pending.pop(at, set())
        char = text[at]
        following = text[at + 1 : at + 2]
        next_states: set[str] = set()
        if "double" in states:
            if char == '"':
                next_states.add("separator")
            elif char == "\\":
                if following and following != "\n":
                    pending.setdefault(at + 2, set()).add("double")
            else:
                next_states.add("double")
        if "single" in states:
            if char == "'":
                next_states.add("separator")
                if following == "'":
                    pending.setdefault(at + 2, set()).add("single")
            else:
                next_states.add("single")
        outside = states - {"single", "double"}
        if outside:
            if char == "]":
                tail = _HORIZONTAL.match(text, at + 1)
                assert tail is not None
                if text[tail.end() : tail.end() + 1] in {"", "\n", "#"}:
                    return at
            elif char == ",":
                if outside & {"plain", "separator"}:
                    next_states.add("item")
            elif char == "#":
                after_comment = (outside - {"plain"}) | ({"separator"} if "plain" in outside else set())
                pending.setdefault(end + 1, set()).update(after_comment)
                if "plain" in outside and text[at - 1] not in " \t":
                    next_states.add("plain")
            elif char in "\r\n":
                next_states.update(outside - {"plain"})
                if "plain" in outside:
                    next_states.add("separator")
            elif char != "[":
                if "plain" in outside:
                    next_states.add("plain")
                if char in " \t":
                    next_states.update(outside)
                elif "item" in outside and not char.isspace():
                    next_states.add({'"': "double", "'": "single"}.get(char, "plain"))
        if next_states:
            pending.setdefault(at + 1, set()).update(next_states)
    return None


def _flow_names(text: str) -> tuple[str, ...]:
    """Decode items using the legacy rule that a comment can also end a plain item."""
    names: list[str] = []
    at, end, after_comment = 0, -1, 0
    while (at := _skip_flow_space(text, at)) < len(text):
        begin = at
        char = text[at]
        if char in "\"'":
            quote = _QUOTED_ALIAS.match(text, at)
            if quote is None:
                break
            at = quote.end()
        elif char in ",[]" or char.isspace():
            at += 1
            continue
        else:
            at += 1
            while at < len(text) and text[at] not in ",[]\r\n":
                if text[at] == "#":
                    if at > end:
                        newline = text.find("\n", at)
                        end = newline if newline >= 0 else len(text)
                        after_comment = _skip_flow_space(text, min(end + 1, len(text)))
                    if text[at - 1] in " \t" or text[after_comment : after_comment + 1] in {"", ","}:
                        break
                at += 1
        stop = _skip_flow_space(text, at)
        delimiter = text[stop : stop + 1]
        if delimiter in {"", ","}:
            name = text[begin:at]
            names.append(_alias_name(name) if char in "\"'" else name.strip())
            at = stop + bool(delimiter)
        elif stop > at:
            at = stop
    return tuple(names)


def _flow_aliases(lines: list[str], start: int, first: str) -> _AliasField | None:
    end = start + 1
    while end < len(lines) and lines[end].startswith((" ", "\t", "]")):
        end += 1
    text = "\n".join([first, *(line.strip() for line in lines[start + 1 : end])])
    close = _flow_close(text)
    if close is None:
        return None
    stop = text.find("\n", close)
    tail = text[close + 1 : stop if stop >= 0 else len(text)]
    return _AliasField(start, start + 1 + text.count("\n", 0, close), _flow_names(text[1:close]), comment=tail)


def _alias_field(lines: list[str], key: str = "aliases", *, fold_lines: bool = False) -> _AliasField | None:
    """Locate the first string list in the header so edits can stay inside that field."""
    for start, line in enumerate(lines):
        if not line.startswith(key + ":"):
            continue
        value = line.removeprefix(key + ":").strip()
        end = start + 1
        try:
            if value.startswith("["):
                return _flow_aliases(lines, start, value) or _AliasField(start, end, None)
            elif not value or value.startswith("#"):
                indent = None
                items: list[str] = []
                for i in range(end, len(lines)):
                    item = lines[i]
                    if not item.strip() or item.lstrip().startswith("#"):
                        continue
                    match = _BLOCK_ALIAS.fullmatch(item)
                    if match is None:
                        if fold_lines and indent is not None and item.startswith(indent + " "):
                            items[-1] += " " + item.strip()
                            end = i + 1
                            continue
                        if item.startswith((" ", "\t")):
                            return _AliasField(start, end, None)
                        break
                    if indent is not None and indent != match[1]:
                        return _AliasField(start, end, None)
                    indent = match[1]
                    items.append(match[2])
                    end = i + 1
                names = tuple(_alias_name(item) for item in items)
                return _AliasField(start, end, names, "  " if indent is None else indent)
        except ValueError:
            pass
        return _AliasField(start, end, None)
    return None


def header_list(text: str, key: str) -> tuple[str, ...]:
    """Read a string list from a page header, including the block and flow forms."""
    field = _alias_field(_header_lines(text), key, fold_lines=True)
    if field is None:
        return ()
    if field.names is None:
        raise ValueError(f"invalid {key} list in page header")
    return field.names


def subjects(settings: Settings) -> dict[str, Subject]:
    return scan_subjects(settings)[0]


def _subject_page_links(text: str) -> tuple[str, ...]:
    """Read the wiki addresses in a subject's own page list."""
    _, _, block = text.partition("\nPages of this subject:\n")
    links = []
    for line in block.splitlines():
        if not line.strip():
            continue
        if not line.startswith("- "):
            break
        if match := re.match(r"- \[\[([^\]#|]+)(?:[#|][^\]]*)?\]\]", line):
            links.append(match[1].strip().casefold())
    return tuple(links)


def scan_subjects(settings: Settings) -> tuple[dict[str, Subject], frozenset[str]]:
    """Subjects by id, and the ids found on more than one page, which are left out as ambiguous."""
    found: dict[str, Subject] = {}
    repeated: set[str] = set()
    seen: set[Path] = set()
    for folder in settings.layout.subjects:
        for path in sorted((settings.root / folder).rglob("*.md")):
            resolved = path.resolve()
            # Subject folders may overlap; a page reached twice is still one page.
            if not resolved.is_relative_to(settings.root) or resolved in seen:
                continue
            seen.add(resolved)
            text = path.read_text(encoding="utf-8")
            lines = _header_lines(text)
            header = _header_fields(lines)
            uid = header.get("uid", "")
            if not re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", uid):
                continue
            if "type" not in header or "scope" not in header:
                continue
            if uid in found or uid in repeated:
                repeated.add(uid)
                found.pop(uid, None)
                continue
            aliases = _alias_field(lines)
            retired = _alias_field(lines, "retired")
            org = header.get("org", "") if header["type"] == "person" else ""
            found[uid] = Subject(
                uid,
                header.get("title", path.stem),
                header["type"],
                header["scope"],
                header.get("status", "active"),
                path,
                header.get("about", ""),
                tuple(header.get("keys", "").split()),
                _topics(header.get("topics", "")),
                header.get("into", ""),
                aliases.names if aliases and aliases.names is not None else (),
                retired.names if retired and retired.names is not None else (),
                org if valid_org(org) else "",
                _subject_page_links(text),
            )
    return found, frozenset(repeated)


def filing_refusal(subject: Subject, source_scope: str) -> str:
    """Why a source of this scope may not file under the subject, or an empty string when it may."""
    if source_scope == "shared":
        return ""
    if subject.scope == "shared":
        # A source settled as one scope's has that scope's root, so it never needs the shared one.
        return "shared_root" if subject.type == "root" else ""
    return "" if subject.scope == source_scope else "scope_mismatch"


def scopes(settings: Settings, known: dict[str, Subject] | None = None) -> tuple[str, ...]:
    """The settings file names the first scopes. A scope the hub made later exists while its root does."""
    known = subjects(settings) if known is None else known
    made = (s.scope for s in known.values() if s.type == "root" and s.status == "active")
    return tuple(dict.fromkeys((*settings.scopes, *sorted(made))))


def missing_roots(settings: Settings) -> list[str]:
    rooted = {s.scope for s in subjects(settings).values() if s.type == "root" and s.status == "active"}
    return [scope for scope in settings.scopes if scope not in rooted]


def _topics_line(topics: tuple[tuple[str, str], ...]) -> str:
    return "topics: " + json.dumps(" | ".join(f"{root}:{title}" for root, title in topics), ensure_ascii=False)


def bind_topics(subject: Subject, topics: tuple[tuple[str, str], ...]) -> Subject:
    """Add topics to a subject's page. Only the one header line changes.

    The line sits second in the header, away from the end, where other writers of the same page
    append to their lists: two insertions at one spot would be a merge conflict.
    """
    merged = tuple(dict.fromkeys((*subject.topics, *topics)))
    lines = subject.path.read_text(encoding="utf-8").split("\n")
    end = lines.index("---", 1)
    kept = [line for line in lines[1:end] if not line.startswith("topics:")]
    header = [*kept[:1], _topics_line(merged), *kept[1:]]
    subject.path.write_text("\n".join(["---", *header, *lines[end:]]), encoding="utf-8")
    return replace(subject, topics=merged)


def valid_org(org: str) -> bool:
    return bool(org) and org.isprintable() and not any(char.isspace() for char in org)


def key_update(subject: Subject, keys: tuple[str, ...] | None, *, org: str | None = None) -> tuple[bytes | None, bool]:
    """Prepare a header edit, skipping retired keys, and report whether the keys changed."""
    merged = subject.keys
    if keys is not None:
        retired = set(map(identifier_key, subject.retired))
        offered = (key for key in keys if identifier_key(f"key:{key}") not in retired)
        merged = tuple(dict.fromkeys((*subject.keys, *offered)))
    keys_changed = merged != subject.keys
    if not keys_changed and org is None:
        return None, False
    if keys_changed and any(not key.isprintable() or any(char.isspace() for char in key) for key in merged):
        raise ValueError("subject: a key must be one printable token")
    return update_subject_header(subject, keys=merged, org=org), keys_changed


def alias_update(subject: Subject, names: list[str]) -> bytes | None:
    """Add missing aliases to the header, skipping retired aliases."""
    if any(not name.strip() or not name.isprintable() for name in names):
        raise ValueError("subject: an alias must be one printable name")
    seen = {alias.casefold() for alias in subject.aliases}
    seen.update(item.removeprefix("alias:").casefold() for item in subject.retired if item.startswith("alias:"))
    added: list[str] = []
    for name in names:
        name = name.strip()
        key = name.casefold()
        if key not in seen:
            seen.add(key)
            added.append(name)
    if not added:
        return None
    lines = subject.path.read_bytes().splitlines(keepends=True)
    end = next(i for i in range(1, len(lines)) if lines[i].rstrip(b"\r\n") == b"---")
    ending = b"\r\n" if lines[0].endswith(b"\r\n") else b"\n"
    field = _alias_field([line.rstrip(b"\r\n").decode("utf-8") for line in lines[1:end]])
    if field is not None and field.names is None:
        raise ValueError("subject: aliases must be a list of names")
    if field is not None and field.indent is not None:
        at = field.end + 1
        lines[at:at] = [f"{field.indent}- {json.dumps(name, ensure_ascii=False)}".encode() + ending for name in added]
    else:
        start, stop = (field.start + 1, field.end + 1) if field else (end, end)
        comment = field.comment if field else ""
        aliases = json.dumps([*subject.aliases, *added], ensure_ascii=False)
        lines[start:stop] = [f"aliases: {aliases}{comment}".encode() + ending]
    return b"".join(lines)


def identifier_key(identifier: str) -> str:
    """Compare aliases and email keys without case."""
    if identifier.startswith("alias:"):
        return identifier.casefold()
    lowered = identifier.lower()
    return lowered if lowered.startswith("key:email:") else identifier


def _replace_list(header: list[bytes], key: str, values: tuple[str, ...], ending: bytes) -> None:
    field = _alias_field([line.rstrip(b"\r\n").decode() for line in header], key)
    if field is not None and field.names is None:
        raise ValueError(f"subject: {key} must be a list")
    start, stop = (field.start, field.end) if field else (len(header), len(header))
    comment = field.comment if field else ""
    header[start:stop] = [f"{key}: {json.dumps(values, ensure_ascii=False)}{comment}".encode() + ending]


def update_subject_header(
    subject: Subject,
    *,
    content: bytes | None = None,
    keys: tuple[str, ...] | None = None,
    aliases: tuple[str, ...] | None = None,
    retired: tuple[str, ...] | None = None,
    org: str | None = None,
    scope: str | None = None,
    into: str = "",
) -> bytes:
    """Prepare header edits while keeping the rest of the page byte for byte."""
    lines = (subject.path.read_bytes() if content is None else content).splitlines(keepends=True)
    end = next(i for i in range(1, len(lines)) if lines[i].rstrip(b"\r\n") == b"---")
    ending = b"\r\n" if lines[0].endswith(b"\r\n") else b"\n"
    header = lines[1:end]
    if scope is not None and scope != subject.scope:
        at = next(i for i, line in enumerate(header) if line.startswith(b"scope:"))
        header[at] = f"scope: {json.dumps(scope)}".encode() + ending
    if keys is not None and keys != subject.keys:
        if keys:
            at = next((i for i, line in enumerate(header) if line.startswith(b"keys:")), len(header))
            value = json.dumps(" ".join(keys), ensure_ascii=False)
            header[at : at + 1] = [f"keys: {value}".encode() + ending]
        else:
            header = [line for line in header if not line.startswith(b"keys:")]
    if aliases is not None and aliases != subject.aliases:
        _replace_list(header, "aliases", aliases, ending)
    if retired is not None and retired != subject.retired:
        _replace_list(header, "retired", retired, ending)
    if org is not None and org != subject.org:
        at = next((i for i, line in enumerate(header) if line.startswith(b"org:")), len(header))
        header = [line for line in header if not line.startswith(b"org:")]
        if org:
            header.insert(at, f"org: {json.dumps(org, ensure_ascii=False)}".encode() + ending)
    if into:
        header = [line for line in header if not line.startswith((b"status:", b"into:"))]
        # Insert between fields so a leading block list stays intact.
        at = next(i + 1 for i, line in enumerate(header) if line.startswith(b"uid:"))
        header[at:at] = [b'status: "folded"' + ending, f"into: {json.dumps(into)}".encode() + ending]
    return b"".join([lines[0], *header, *lines[end:]])


def prepare_subject(
    settings: Settings,
    title: str,
    kind: str,
    scope: str,
    keys: tuple[str, ...] = (),
    about: str = "",
    topics: tuple[tuple[str, str], ...] = (),
    *,
    org: str = "",
    aliases: tuple[str, ...] = (),
    subjects_known: dict[str, Subject] | None = None,
) -> tuple[Subject, bytes]:
    # A root is what brings a scope into being, so its scope need only be a well-formed name.
    known = (
        re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", scope) if kind == "root" else scope in scopes(settings, subjects_known)
    )
    if kind not in {"person", "root", *settings.brief.kinds}:
        kinds = ", ".join(("person", *settings.brief.kinds))
        raise ValueError(f"subject: no type {kind!r} in this hub; use {kinds}, or add it to kinds in the brief")
    if not known or not title.strip() or not title.isprintable() or "|" in title:
        raise ValueError("subject: invalid title or scope")
    if not about.isprintable() or "|" in about:
        raise ValueError("subject: the about line must be one printable line with no | character")
    if any(not key.isprintable() or any(char.isspace() for char in key) for key in keys):
        raise ValueError("subject: a key must be one printable token")
    if org and (kind != "person" or not valid_org(org)):
        raise ValueError("subject: org must be one printable token on a person")
    uid = new_subject_id()
    path = settings.root / settings.layout.subjects[0] / f"{uid}.md"
    about = ROOT_ABOUT if kind == "root" else " ".join(about.split())
    fields = {"uid": uid, "title": title, "type": kind, "scope": scope, "status": "active"}
    if about:
        fields["about"] = about
    if keys:
        fields["keys"] = " ".join(keys)
    if org:
        fields["org"] = org
    header = "\n".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in fields.items())
    if topics:
        header += "\n" + _topics_line(topics)
    if aliases:
        header += "\naliases: " + json.dumps(aliases, ensure_ascii=False)
    subject = Subject(uid, title, kind, scope, "active", path, about, keys, topics, aliases=aliases, org=org)
    return subject, f"---\n{header}\n---\n".encode()


def write_subject(
    settings: Settings,
    title: str,
    kind: str,
    scope: str,
    keys: tuple[str, ...] = (),
    about: str = "",
    topics: tuple[tuple[str, str], ...] = (),
    *,
    org: str = "",
) -> Subject:
    subject, content = prepare_subject(settings, title, kind, scope, keys, about, topics, org=org)
    subject.path.parent.mkdir(parents=True, exist_ok=True)
    subject.path.write_bytes(content)
    return subject
