"""GitHub pull requests and issues the owner takes part in, offered to the hub as conversation sources.

No model. One file per pull request or issue under the configured tree that capture rewrites as it
gains comments, reviews and state changes. Uses the instance's read-only GitHub credentials.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, tzinfo
from itertools import chain
from pathlib import Path
from typing import Literal

from hubcore.documents import confined
from hubcore.queue import content_version
from hubcore.settings import Settings, SettingsError
from hubhost.artifact_state import Capture, capture_failures, record_capture_failures
from hubhost.capture_documents import render_extract
from hubhost.capture_settings import adapter_path, adapter_table, read_capture_bin_dir
from hubhost.hub_thread import Output, Version, core_settles, dry_writer, locked_writer, one_line
from hubhost.offers import offer
from hubhost.process import run_process
from hubhost.vault_commit import REFUSED

# One read-only `gh` call: its arguments in, its stdout out; raises RuntimeError when it fails.
Gh = Callable[[list[str]], str]
Redact = Callable[[list[str]], list[str]]

FIRST_DAYS = 90
LATER_DAYS = 3
RAW = "raw/github"
LEDGER_FAMILY = "github"
THREAD_TYPE = "github-thread"
REPOSITORY_NOT_FOUND = "repository_not_found"
PULL, ISSUE = "pull request", "issue"
# GitHub's search returns at most this many results for one query.
SEARCH_LIMIT = "1000"
# An owner and a repository name each become a folder in the vault, so nothing else is taken as one.
OWNER_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
REPO_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")
# Pending reviews are the viewer's unsent drafts.
SENT_REVIEW = frozenset({"COMMENTED", "APPROVED", "CHANGES_REQUESTED", "DISMISSED"})
_ACTOR = "{ __typename login ... on User { id name } }"
_EVENT = "id actor " + _ACTOR + " createdAt"
_COMMENT = "author " + _ACTOR + " body url createdAt"


def _events(*kinds: str) -> tuple[str, str]:
    """The timeline filter and the fields for these state changes."""
    names = ", ".join(f"{k.upper()}_EVENT" for k in kinds)
    return f"itemTypes: [{names}]", "__typename" + "".join(f" ... on {k}Event {{ {_EVENT} }}" for k in kinds)


_ITEM = "id title body url state createdAt author " + _ACTOR
PAGE = 100


def _connection(name: str, args: str, fields: str, *, after: bool = False, size: int = PAGE) -> str:
    """One page of a connection with its cursor; `after` reads the page after `$after`."""
    more = (", after: $after" if after else "") + (f", {args}" if args else "")
    return f"{name}(first: {size}{more}) {{ pageInfo {{ hasNextPage endCursor }} nodes {{ {fields} }} }}"


_REVIEW_COMMENTS = ("comments", "", _COMMENT + " path")
_REVIEW = "id author " + _ACTOR + " body state url submittedAt " + _connection(*_REVIEW_COMMENTS)
# Each node type's connections, paged to the end so no later comment, review or event is lost.
CONNECTIONS = {
    "Issue": (
        ("comments", "", _COMMENT),
        ("timelineItems", *_events("Closed", "Reopened")),
    ),
    "PullRequest": (
        ("comments", "", _COMMENT),
        ("reviews", "", _REVIEW),
        ("timelineItems", *_events("Closed", "Reopened", "Merged")),
    ),
    "PullRequestReview": (_REVIEW_COMMENTS,),
}
QUERY = (
    "query($owner: String!, $repo: String!, $number: Int!) {"
    " repository(owner: $owner, name: $repo) { issueOrPullRequest(number: $number) { __typename"
    + "".join(
        f" ... on {kind} {{ {_ITEM} " + " ".join(_connection(*c) for c in CONNECTIONS[kind]) + " }"
        for kind in ("Issue", "PullRequest")
    )
    + " } } }"
)

# Limit the node fan-out of the initial batched query. Later pages are scoped to one node.
SCAN_BATCH = 20
SCAN_PAGE = 20
_SCAN_COMMENTS = ("comments", "", "createdAt updatedAt")
_SCAN_REVIEWS = (
    "reviews",
    "",
    "id state submittedAt updatedAt " + _connection(*_SCAN_COMMENTS, size=SCAN_PAGE),
)
SCAN_CONNECTIONS = {
    "Issue": (_SCAN_COMMENTS,),
    "PullRequest": (_SCAN_COMMENTS, _SCAN_REVIEWS),
    "PullRequestReview": (_SCAN_COMMENTS,),
}
_SCAN_ITEM = "__typename" + "".join(
    f" ... on {kind} {{ id updatedAt "
    + " ".join(_connection(*c, size=SCAN_PAGE) for c in SCAN_CONNECTIONS[kind])
    + " }"
    for kind in ("Issue", "PullRequest")
)


class RepositoryNotFound(RuntimeError):
    """GitHub returned NOT_FOUND at the top-level lookup field."""


def _lookup_not_found(body: str) -> Literal["lookup", "item"] | None:
    try:
        response = json.loads(body)
    except ValueError:
        # An unreadable response stays a failed check.
        return None
    match response:
        case {
            "data": dict() as data,
            "errors": [{"type": "NOT_FOUND", "path": [("repository" | "node" | "nodes") as field]}],
        } if field in data and data[field] is None:
            return "lookup"
        case {"data": {"repository": dict() as repo}, "errors": [_, *_] as errors}:
            for error in errors:
                match error:
                    case {"type": "NOT_FOUND", "path": ["repository", str() as field]} if (
                        (field == "issueOrPullRequest" or re.fullmatch(r"item\d+", field))
                        and field in repo
                        and repo[field] is None
                    ):
                        continue
                    case _:
                        return None
            return "item"
    return None


@dataclass(frozen=True)
class ReadIdentity:
    credentials: Path | None = None
    token_env: str = ""

    def token(self, env: Mapping[str, str]) -> str:
        if self.credentials is None:
            return env.get(self.token_env, "")
        try:
            token = self.credentials.read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            raise RuntimeError("a GitHub read credential could not be loaded") from None
        if not token or any(char.isspace() for char in token):
            raise RuntimeError("a GitHub read credential did not contain one token")
        return token


@dataclass(frozen=True)
class GitHubSettings:
    identities: tuple[ReadIdentity, ...]
    ledger: Path
    ledger_family: str
    bin_dir: str | None
    redact_command: tuple[str, ...]
    redact_home: Path | None
    raw_tree: str
    first_days: int
    later_days: int


def read_github_settings(settings: Settings) -> GitHubSettings:
    """Resolve the read identities, redaction command and shared capture settings."""
    table = adapter_table(settings.extra, "github")
    ledger = adapter_path(adapter_table(settings.extra, "capture"), "ledger", "capture", required=True)
    assert ledger is not None
    rows = table.get("identities")
    if not isinstance(rows, list) or not rows:
        raise SettingsError("[github] identities: configure at least one [[github.identities]]")
    identities = []
    for row in rows:
        if not isinstance(row, dict) or set(row) not in ({"credentials"}, {"token_env"}):
            raise SettingsError("[[github.identities]]: expected either credentials or token_env")
        if "credentials" in row:
            credentials = adapter_path(row, "credentials", "github.identities", required=True)
            identities.append(ReadIdentity(credentials=credentials))
        else:
            name = row["token_env"]
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise SettingsError("[[github.identities]] token_env: expected an environment variable name")
            identities.append(ReadIdentity(token_env=name))
    family = table.get("ledger_family", LEDGER_FAMILY)
    if not isinstance(family, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", family):
        raise SettingsError("[github] ledger_family: expected a name of letters, digits, _ or -")
    first_days, later_days = table.get("first_days", FIRST_DAYS), table.get("later_days", LATER_DAYS)
    for key, days in (("first_days", first_days), ("later_days", later_days)):
        if type(days) is not int or not 1 <= days <= 3650:
            raise SettingsError(f"[github] {key}: expected a whole number of days from 1 to 3650")
    assert isinstance(first_days, int) and isinstance(later_days, int)
    tree = table.get("raw_tree", RAW)
    if (
        isinstance(tree, str)
        and tree.strip()
        and tree.isprintable()
        and Path(tree).parts
        and not Path(tree).is_absolute()
        and not any(part.startswith(".") for part in Path(tree).parts)
    ):
        try:
            tree = confined(settings, tree, text=False).relative_to(settings.root).as_posix()
        except ValueError:
            tree = ""
    else:
        tree = ""
    if not tree:
        raise SettingsError("[github] raw_tree: expected a relative folder under hub.root")
    command = table.get("redact_command")
    if (
        not isinstance(command, list)
        or not command
        or any(not isinstance(word, str) or not word.strip() or "\x00" in word for word in command)
    ):
        raise SettingsError("[github] redact_command: expected a command with arguments")
    return GitHubSettings(
        tuple(identities),
        ledger,
        family,
        read_capture_bin_dir(settings),
        tuple(command),
        adapter_path(table, "redact_home", "github"),
        tree,
        first_days,
        later_days,
    )


def _redactor(command: tuple[str, ...], home: Path | None) -> Redact:
    """Use the redactor's JSON batch interface and keep failed subprocess output private."""

    def redact(values: list[str]) -> list[str]:
        if not values:
            return []
        env = dict(os.environ)
        if home is not None:
            env["HERMES_HOME"] = str(home)
        try:
            result = run_process(command, Path.cwd(), json.dumps(values), env, 120)
            if result.exit_code or result.timed_out:
                raise ValueError
            redacted = json.loads(result.stdout)
        except (OSError, ValueError):
            raise OSError("the redact command failed") from None
        if (
            not isinstance(redacted, list)
            or len(redacted) != len(values)
            or not all(isinstance(value, str) for value in redacted)
        ):
            raise OSError("the redact command returned an invalid batch")
        return redacted

    return redact


def gh_runner(binary: Path, cwd: Path, identities: tuple[ReadIdentity, ...], timeout_seconds: float = 120) -> Gh:
    """Search across the profile's read credentials and fall back on inaccessible lookups."""

    def run(args: list[str]) -> str:
        env = dict(os.environ)
        credentials = [token for identity in identities if (token := identity.token(env))]
        secrets = [*credentials, env.get("GH_TOKEN"), env.get("GITHUB_TOKEN")]
        environments = [{**env, "GH_TOKEN": token} for token in credentials] or [env]
        search = args[0] == "search"
        graphql = args[:2] == ["api", "graphql"]
        command = [str(binary), *args, *(["--include"] if graphql else [])]
        rows: list[dict] = []
        for attempt_env in environments:
            result = run_process(command, cwd, "", attempt_env, timeout_seconds)
            if result.timed_out:
                raise RuntimeError(f"gh {args[0]} timed out")
            headers, _, body = result.stdout.partition("\n\n") if graphql else ("", "", result.stdout)
            if result.exit_code:
                if re.match(r"HTTP/\S+ 200\b", headers):
                    missing = _lookup_not_found(body)
                    if missing == "lookup":
                        continue
                    if missing == "item":
                        return body
                said = result.stderr
                if not said or any(secret and secret in said for secret in secrets):
                    said = f"exit {result.exit_code}"
                raise RuntimeError(f"gh {args[0]} failed: {said}")
            if not search:
                return body
            matches = json.loads(body or "[]")
            if not isinstance(matches, list):
                raise TypeError("gh search did not return a JSON array")
            rows.extend(matches)
        if search:
            return json.dumps(rows)
        raise RepositoryNotFound

    return run


@dataclass(frozen=True)
class Ref:
    owner: str
    repo: str
    number: int
    kind: str = ""

    @property
    def source_id(self) -> str:
        return f"github:{self.owner}/{self.repo}#{self.number}"

    @property
    def repository_id(self) -> str:
        return f"github:{self.owner}/{self.repo}".lower()

    def relative(self, raw_tree: str) -> str:
        return f"{raw_tree}/{self.owner}/{self.repo}/{self.number}.md"


def _ref(source_id: str) -> Ref | None:
    owner, _, rest = source_id.removeprefix("github:").partition("/")
    repo, _, number = rest.partition("#")
    if (
        OWNER_NAME.fullmatch(owner)
        and REPO_NAME.fullmatch(repo)
        and repo.strip(".")
        and number.isascii()
        and number.isdecimal()
    ):
        return Ref(owner, repo, int(number))
    return None


def list_refs(gh: Gh, since: datetime) -> list[Ref]:
    """Every pull request and issue the owner is involved in that changed since `since`."""
    refs: dict[str, Ref] = {}
    for noun in ("prs", "issues"):
        out = gh(
            [
                "search",
                noun,
                "--involves",
                "@me",
                "--updated",
                f">={since.date().isoformat()}",
                "--limit",
                SEARCH_LIMIT,
                "--json",
                "number,repository",
            ]
        )
        for row in json.loads(out or "[]"):
            repo = (row.get("repository") or {}).get("nameWithOwner") or ""
            number = row.get("number")
            if (ref := _ref(f"github:{repo}#{number}")) is not None:
                refs.setdefault(ref.source_id, ref)
    return list(refs.values())


@dataclass(frozen=True)
class Actor:
    login: str
    bot: bool
    id: str
    name: str


@dataclass(frozen=True)
class Entry:
    """One thing said or done in the conversation: the opening post, a comment, a review, a state change."""

    id: str
    at: datetime
    actor: Actor
    what: str
    text: str
    link: str


@dataclass(frozen=True)
class Item:
    ref: Ref
    title: str
    state: str
    url: str
    author: str
    entries: tuple[Entry, ...]


def _actor(node: object) -> Actor:
    """Read the actor. A deleted account reads as GitHub's `ghost` user."""
    actor = node if isinstance(node, dict) else {}
    login = str(actor.get("login") or "ghost")
    return Actor(
        login,
        actor.get("__typename") == "Bot" or login.endswith("[bot]"),
        str(actor.get("id") or ""),
        str(actor.get("name") or ""),
    )


def _at(value: object) -> datetime:
    return datetime.fromisoformat(str(value))


def _nodes(data: Mapping[str, object], name: str) -> list[dict]:
    block = data.get(name)
    nodes = block.get("nodes") if isinstance(block, dict) else None
    return [n for n in nodes or [] if isinstance(n, dict)]


def _redact_item(data: dict, redact: Redact) -> None:
    fields = [(data, "title", ""), (data, "body", "")]
    fields.extend((comment, "body", "") for comment in _nodes(data, "comments"))
    for review in _nodes(data, "reviews"):
        if review.get("state") not in SENT_REVIEW:
            continue
        fields.append((review, "body", ""))
        for comment in _nodes(review, "comments"):
            fields.extend(((comment, "body", ""), (comment, "path", "the diff")))
    redacted = redact([str(node.get(key) or default) for node, key, default in fields])
    for (node, key, _), value in zip(fields, redacted, strict=True):
        node[key] = value


def _parse_item(ref: Ref, data: Mapping[str, object]) -> Item:
    url = str(data.get("url") or "")
    author = _actor(data.get("author"))
    entries = [
        Entry(
            url,
            _at(data["createdAt"]),
            author,
            "opened",
            str(data.get("body") or ""),
            url,
        )
    ]
    for c in _nodes(data, "comments"):
        entries.append(
            Entry(
                str(c["url"]),
                _at(c["createdAt"]),
                _actor(c.get("author")),
                "commented",
                c["body"],
                str(c["url"]),
            )
        )
    for r in _nodes(data, "reviews"):
        state = str(r.get("state") or "")
        if state not in SENT_REVIEW:
            continue
        body = r["body"]
        if body.strip() or state != "COMMENTED":
            what = f"reviewed ({state.lower().replace('_', ' ')})"
            entries.append(
                Entry(str(r["url"]), _at(r["submittedAt"]), _actor(r.get("author")), what, body, str(r["url"]))
            )
        for c in _nodes(r, "comments"):
            path = c["path"]
            entries.append(
                Entry(
                    str(c["url"]),
                    _at(c["createdAt"]),
                    _actor(c.get("author")),
                    f"commented on {path}",
                    c["body"],
                    str(c["url"]),
                )
            )
    events = _nodes(data, "timelineItems")
    merged = {str(e.get("createdAt")) for e in events if e.get("__typename") == "MergedEvent"}
    for e in events:
        kind = str(e.get("__typename") or "").removesuffix("Event").lower()
        # GitHub closes a pull request as it merges it; the merge says both.
        if not e.get("id") or (kind == "closed" and str(e.get("createdAt")) in merged):
            continue
        entries.append(Entry(str(e["id"]), _at(e["createdAt"]), _actor(e.get("actor")), kind, "", url))
    entries.sort(key=lambda e: e.at)
    return Item(
        ref,
        " ".join(str(data.get("title") or "").split()),
        str(data.get("state") or "").lower(),
        url,
        author.login,
        tuple(entries),
    )


def _graphql(gh: Gh, query: str, **fields: str | int) -> dict:
    """One GraphQL read; text fields go raw and numbers typed, so a name like `123` stays text."""
    args = ["api", "graphql", "-f", f"query={query}"]
    for name, value in fields.items():
        args += ["-F" if isinstance(value, int) else "-f", f"{name}={value}"]
    data = json.loads(gh(args)).get("data")
    return data if isinstance(data, dict) else {}


def _page_through(
    gh: Gh,
    kind: str,
    node: dict,
    connections: Mapping[str, tuple[tuple[str, str, str], ...]] = CONNECTIONS,
) -> None:
    """Read the rest of each of the node's connections into it, then its reviews' comments."""
    for name, args, fields in connections[kind]:
        block = node.get(name)
        while isinstance(block, dict) and (block.get("pageInfo") or {}).get("hasNextPage"):
            cursor = str(block["pageInfo"].get("endCursor") or "")
            if not cursor or not node.get("id"):
                raise RuntimeError(f"GitHub gave no cursor for the {name} of {node.get('url')}")
            query = (
                "query($id: ID!, $after: String) { node(id: $id) { ... on "
                f"{kind} {{ {_connection(name, args, fields, after=True)} }} }} }}"
            )
            page = (_graphql(gh, query, id=str(node["id"]), after=cursor).get("node") or {})[name]
            block["nodes"] = [*(block.get("nodes") or []), *(page.get("nodes") or [])]
            block["pageInfo"] = page.get("pageInfo") or {}
    if kind == "PullRequest":
        for review in _nodes(node, "reviews"):
            _page_through(gh, "PullRequestReview", review, connections)


def read_item(gh: Gh, ref: Ref, redact: Redact) -> Item | None:
    data = _graphql(gh, QUERY, owner=ref.owner, repo=ref.repo, number=ref.number)
    repository = data.get("repository") or {}
    item = repository.get("issueOrPullRequest")
    if item is None and "issueOrPullRequest" in repository:
        return None
    if not isinstance(item, dict) or not item.get("url"):
        raise RuntimeError(f"{ref.source_id} could not be read")
    typename = str(item.get("__typename"))
    _page_through(gh, typename, item)
    _redact_item(item, redact)
    return _parse_item(replace(ref, kind=PULL if typename == "PullRequest" else ISSUE), item)


def skip_reason(item: Item, me: str) -> str:
    """Why an item is not offered, or empty when a person other than the owner wrote or acted in it.

    Bots never count as a person. A thread of only the owner and bots is still offered when it is an
    issue the owner authored, in any state, or a pull request they authored that merged or closed, because
    their own issues and finished work are work.
    """
    if any(not e.actor.bot and e.actor.login.lower() != me.lower() for e in item.entries):
        return ""
    if item.author.lower() == me.lower():
        if item.ref.kind == ISSUE:
            return ""
        return "" if item.state in {"merged", "closed"} else "own_pr_open"
    return "owner_and_bots_only"


def _name(actor: Actor) -> str:
    return f"{actor.login} (bot)" if actor.bot and not actor.login.endswith("[bot]") else actor.login


def participants(item: Item) -> list[str]:
    seen: dict[str, str] = {}
    for e in item.entries:
        seen.setdefault(e.actor.login.lower(), _name(e.actor))
    return list(seen.values())


def render_item(item: Item) -> bytes:
    """The thread file. The same entries always render the same bytes, so a rerun writes nothing."""
    fields = {
        "type": THREAD_TYPE,
        "kind": item.ref.kind,
        "title": item.title,
        "state": item.state,
        "participants": participants(item),
        "url": item.url,
        "messages": [{"id": e.id, "at": e.at.isoformat(), "link": e.link} for e in item.entries],
    }
    blocks = []
    for e in item.entries:
        lines = [f"**{_name(e.actor)}** {e.what} — {e.at.isoformat()}", f"link: {e.link}"]
        if e.text.strip():
            lines += ["", e.text.strip()]
        blocks.append("\n".join(lines))
    ref = item.ref
    head = f"# GitHub {ref.kind} {ref.owner}/{ref.repo}#{ref.number}: {item.title}\n\n"
    return render_extract(fields, head + "\n\n---\n\n".join(blocks)).encode()


def candidate_keys(ref: Ref) -> list[str]:
    """The owner and the repository; neither names a party, so neither can make a scope."""
    return [f"github:{ref.owner.lower()}", ref.repository_id]


def item_row(item: Item, keys: list[str], fingerprint: str, path: str, zone: tzinfo | None = None) -> dict:
    context = [
        f"kind: github {item.ref.kind}",
        f"date: {item.entries[-1].at.astimezone(zone).date().isoformat()}",
        f"repository: {item.ref.owner}/{item.ref.repo}",
        f"title: {item.title}",
        f"state: {item.state}",
        "participants: " + ", ".join(participants(item)),
    ]
    return {
        "family": "github",
        "source_id": item.ref.source_id,
        "path": path,
        "context": "\n".join(context),
        "keys": keys,
        "fingerprint": fingerprint,
        "actors": [
            {"login": actor.login, "id": actor.id, "name": actor.name, "bot": actor.bot}
            for actor in dict.fromkeys(entry.actor for entry in item.entries)
        ],
    }


@dataclass
class Result:
    sources: list[dict] = field(default_factory=list)
    counts: Counter[str] = field(default_factory=Counter)
    # Transient failures stay pending and fail the run.
    failed: list[str] = field(default_factory=list)
    problem: str = ""
    batch_problems: list[str] = field(default_factory=list)
    redaction_failed: list[str] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    repository_access: dict[str, bool] = field(default_factory=dict)
    offer_problem: str = ""

    @property
    def lines(self) -> list[str]:
        """One line per GitHub problem, then the once-only notices."""
        lines = [f"GitHub was not checked: {self.problem}"] if self.problem else []
        lines.extend(f"GitHub update check failed for {problem}" for problem in self.batch_problems)
        if self.offer_problem:
            lines.append(f"GitHub threads were not queued for the hub: {self.offer_problem}")
        if self.failed:
            lines.append(f"GitHub items stay due, their capture failed: {'; '.join(self.failed)[:600]}")
        lines.extend(f"{source_id} stays due, Hermes redaction failed" for source_id in self.redaction_failed)
        return lines + self.notices


def _gh_diagnostic(error: Exception, redact: Redact) -> str:
    try:
        (said,) = redact([str(error)])
    except OSError as failure:
        return str(failure)
    return " ".join(said.split())[:200]


def _known_refs(vault: Path, refused: dict[str, str], raw_tree: str) -> dict[str, Ref]:
    root = vault / raw_tree
    captured = (
        f"github:{path.parent.relative_to(root).as_posix()}#{path.stem}" for path in sorted(root.glob("*/*/*.md"))
    )
    # A refused new item has no file to rediscover when it leaves search.
    return {source_id.lower(): ref for source_id in chain(refused, captured) if (ref := _ref(source_id)) is not None}


def _scan_batch(gh: Gh, batch: list[Ref]) -> dict:
    aliases = " ".join(
        f"item{ref.number}: issueOrPullRequest(number: {ref.number}) {{ {_SCAN_ITEM} }}" for ref in batch
    )
    query = f"query($owner: String!, $repo: String!) {{ repository(owner: $owner, name: $repo) {{ {aliases} }} }}"
    items = _graphql(gh, query, owner=batch[0].owner, repo=batch[0].repo).get("repository")
    if not isinstance(items, dict):
        raise TypeError("GitHub gave no repository data")
    return items


def _was_updated(gh: Gh, item: dict, since: datetime) -> bool:
    if _at(item["updatedAt"]) >= since:
        return True
    # GitHub can change a comment independently of the parent item. An older comment can be edited.
    _page_through(gh, item["__typename"], item, SCAN_CONNECTIONS)
    comments = _nodes(item, "comments")
    for review in _nodes(item, "reviews"):
        if review["state"] in SENT_REVIEW:
            if max(_at(review["submittedAt"]), _at(review["updatedAt"])) >= since:
                return True
            comments.extend(_nodes(review, "comments"))
    return any(max(_at(c["createdAt"]), _at(c["updatedAt"])) >= since for c in comments)


_READ_ERRORS = (RuntimeError, ValueError, KeyError, TypeError, AttributeError)


def _updated_refs(
    known: Iterable[Ref], gh: Gh, since: datetime, redact: Redact, result: Result
) -> tuple[list[Ref], list[str]]:
    repos: dict[str, list[Ref]] = defaultdict(list)
    for ref in known:
        repos[ref.repository_id].append(ref)
    updated = []
    unchecked = []
    for repo_id, refs in repos.items():
        repo = f"{refs[0].owner}/{refs[0].repo}"
        for start in range(0, len(refs), SCAN_BATCH):
            batch = refs[start : start + SCAN_BATCH]
            try:
                items = _scan_batch(gh, batch)
            except RepositoryNotFound:
                result.repository_access[repo_id] = False
                # Keep the refs due so edits during a long outage survive the scan checkpoint.
                unchecked.extend(ref.source_id for ref in refs)
                break
            except _READ_ERRORS as error:
                unchecked.extend(ref.source_id for ref in batch)
                result.batch_problems.append(
                    f"{repo} (batch starting at #{batch[0].number}): {_gh_diagnostic(error, redact)}"
                )
                continue
            result.repository_access[repo_id] = True
            failures = []
            for ref in batch:
                try:
                    item = items[f"item{ref.number}"]
                    if item is not None and _was_updated(gh, item, since):
                        updated.append(ref)
                except _READ_ERRORS as error:
                    unchecked.append(ref.source_id)
                    failures.append(f"#{ref.number} ({_gh_diagnostic(error, redact)})")
            if failures:
                result.batch_problems.append(f"{repo}: {', '.join(failures)[:500]}")
    return updated, unchecked


def _due_refs(
    known: dict[str, Ref],
    gh: Gh,
    since: datetime,
    out: Output,
    redact: Redact,
    result: Result,
) -> list[Ref]:
    try:
        refs = list_refs(gh, since)
    except _READ_ERRORS as error:
        result.problem = f"the GitHub search failed: {_gh_diagnostic(error, redact)}"
        refs = []
    updated, unchecked = _updated_refs(known.values(), gh, since, redact, result)
    refs.extend(updated)
    unique = {}
    for ref in refs:
        key = ref.source_id.lower()
        unique[key] = known.get(key, ref)
    if out.capture is not None:
        # An unchecked item stays pending until it can be read, even after the scan advances.
        deferred = {source_id for source_id in unchecked if source_id.lower() not in unique}
        ids = out.capture.take([*(ref.source_id for ref in unique.values()), *unchecked])
        return [ref for source_id in ids if source_id not in deferred and (ref := _ref(source_id)) is not None]
    return list(unique.values())


@dataclass(frozen=True)
class CaptureOmission:
    version: str
    detail: str


def _report_omissions(
    capture: Capture | None,
    omissions: dict[str, CaptureOmission],
    repository_access: dict[str, bool],
    recovered: set[str],
) -> list[str]:
    for repo, accessible in repository_access.items():
        if not accessible:
            omissions[repo] = CaptureOmission(
                REPOSITORY_NOT_FOUND, "repository not found by GitHub. Check its name or access"
            )
    fresh = omissions.keys()
    if capture and not capture.dry_run:
        fresh = record_capture_failures(
            capture.path,
            capture.family,
            {key: value.version for key, value in omissions.items()},
            recovered,
        ).keys()
    return [f"{key} ({omissions[key].detail})" for key in fresh]


def _read_items(gh: Gh, refs: list[Ref], me: str, redact: Redact, result: Result) -> Iterator[Item]:
    for ref in refs:
        if result.repository_access.get(ref.repository_id) is False:
            continue
        try:
            item = read_item(gh, ref, redact)
        except RepositoryNotFound:
            result.repository_access[ref.repository_id] = False
            continue
        except OSError:
            result.counts["skipped_redaction_failed"] += 1
            result.redaction_failed.append(ref.source_id)
            continue
        except _READ_ERRORS:
            result.counts["skipped_fetch_failed"] += 1
            result.failed.append(ref.source_id)
            continue
        result.repository_access[ref.repository_id] = True
        if item is None:
            result.completed.append(ref.source_id)
            continue
        if reason := skip_reason(item, me):
            result.counts[f"skipped_{reason}"] += 1
            result.completed.append(ref.source_id)
            continue
        yield item


def github_rows(
    vault: Path,
    gh: Gh,
    now: datetime,
    me: str,
    out: Output,
    redact: Redact,
    *,
    raw_tree: str = RAW,
    first_days: int = FIRST_DAYS,
    later_days: int = LATER_DAYS,
) -> Result:
    """Queue recent, updated and pending items. Search failures still allow reads by known ID."""
    result = Result()
    capture = out.capture
    last = capture.last_scan() if capture else None
    # An upgraded capture has no checkpoint. Use the initial lookback to cover missed runs.
    since = min(last, now - timedelta(days=later_days)) if last else now - timedelta(days=first_days)
    blocked = capture_failures(capture.path, capture.family) if capture else {}
    refs = _due_refs(_known_refs(vault, blocked, raw_tree), gh, since, out, redact, result)
    omissions: dict[str, CaptureOmission] = {}
    unchanged_refusals: set[str] = set()
    result.counts["listed"] = len(refs)
    for item in _read_items(gh, refs, me, redact, result):
        ref = item.ref
        raw = render_item(item)
        fingerprint = content_version(raw)
        refusal = f"{REFUSED}:{fingerprint}"
        if blocked.get(ref.source_id) == refusal:
            result.counts["skipped_secret_refused"] += 1
            unchanged_refusals.add(ref.source_id)
            result.completed.append(ref.source_id)
            continue
        try:
            keys = out.settles(candidate_keys(ref))
        except RuntimeError as error:
            result.counts["skipped_key_check_failed"] += 1
            result.failed.append(f"{ref.source_id} ({str(error)[:80]})")
            continue
        relative = ref.relative(raw_tree)
        path = vault / relative
        held = path.read_bytes() if path.is_file() else None
        if held != raw:
            version = Version(
                ((relative, raw),),
                (),
                f"github-raw: {ref.source_id} {fingerprint}",
            )
            done = out.writer(vault, version)
            if done.reason == REFUSED:
                result.counts["skipped_secret_refused"] += 1
                detail = f"{one_line(done.said)[:80]}. Remove the flagged content to retry"
                omissions[ref.source_id] = CaptureOmission(refusal, detail)
                result.completed.append(ref.source_id)
                continue
            if not done.ok:
                result.counts["skipped_commit_failed"] += 1
                result.failed.append(f"{ref.source_id} ({done.said[:80]})")
                continue
        result.counts["unchanged" if held == raw else "changed" if held is not None else "new"] += 1
        result.counts["with_key"] += bool(keys)
        result.sources.append(item_row(item, keys, fingerprint, relative, now.tzinfo))
        result.completed.append(ref.source_id)
    # Record omissions before the caller clears the pending queue.
    resolved = set(result.completed) | {repo for repo, accessible in result.repository_access.items() if accessible}
    recovered = (blocked.keys() & resolved) - unchanged_refusals - omissions.keys()
    result.notices = _report_omissions(capture, omissions, result.repository_access, recovered)
    return result


def collect(vault: Path, gh: Gh, now: datetime, out: Output, redact: Redact, config: GitHubSettings) -> Result:
    """This run's GitHub queue rows, after validating the signed-in user."""
    try:
        me = gh(["api", "user", "--jq", ".login"]).strip()
    except RuntimeError as error:
        return Result(problem=f"the GitHub sign-in could not be read: {_gh_diagnostic(error, redact)}")
    if not OWNER_NAME.fullmatch(me):
        return Result(problem="the GitHub sign-in gave no login")
    return github_rows(
        vault,
        gh,
        now,
        me,
        out,
        redact,
        raw_tree=config.raw_tree,
        first_days=config.first_days,
        later_days=config.later_days,
    )


def capture_github(
    settings: Settings,
    config: GitHubSettings,
    binary: Path,
    settings_path: Path,
    *,
    dry_run: bool,
    now: datetime | None = None,
) -> Result:
    """Capture and offer GitHub conversation sources from the caller's document batch.

    Return rows with actor metadata and the lines to report. Dry runs write neither files
    nor capture state, and the actor metadata is omitted from the queue offer.
    """
    now = datetime.now(settings.timezone) if now is None else now.astimezone(settings.timezone)
    pending = Capture(config.ledger, config.ledger_family, dry_run)
    gh_binary = Path(config.bin_dir) / "gh" if config.bin_dir else Path("gh")
    gh = gh_runner(gh_binary, settings.state, config.identities)
    writer = dry_writer if dry_run else locked_writer(settings.state / "publish.lock", bin_dir=config.bin_dir)
    result = collect(
        settings.root,
        gh,
        now,
        Output(writer, core_settles(settings_path), pending),
        _redactor(config.redact_command, config.redact_home),
        config,
    )
    if not dry_run:
        rows = [{key: value for key, value in row.items() if key != "actors"} for row in result.sources]
        result.offer_problem = offer(binary, settings_path, rows)
    # Failed item IDs are durable before the scan can advance.
    if not result.offer_problem:
        pending.settle(result.completed)
    if not result.problem and not result.offer_problem:
        pending.scanned(now)
    return result


def summary(result: Result) -> str:
    """One line of counts, with skips by reason."""
    counts = result.counts
    said = [f"{counts[k]} {k.replace('_', ' ')}" for k in ("listed", "new", "changed", "unchanged", "with_key")]
    skips = sorted((k.removeprefix("skipped_"), n) for k, n in counts.items() if k.startswith("skipped_"))
    return ", ".join(said) + ("; skipped " + ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in skips) if skips else "")
