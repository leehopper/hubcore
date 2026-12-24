"""Offer people named in already filed capture headers."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from sqlite3 import Error as QueueError
from subprocess import CalledProcessError
from tempfile import NamedTemporaryFile

from hubcore.layout import Subject, subjects, topic_key
from hubcore.people import Offer, Offered, full_name, normalize_full_name, offer_people
from hubcore.settings import Settings
from hubhost import mail
from hubhost.capture_settings import adapter_table, read_capture_bin_dir
from hubhost.filed_people import FiledOffer, meeting_offers, people_snapshot, slack_offers
from hubhost.hub_thread import read_header
from hubhost.mail_job import mail_accounts
from hubhost.mail_keys import mail_domain, owner_frame
from hubhost.people import address_party
from hubhost.people_settings import FAMILIES, read_people_settings
from hubhost.process import one_line
from hubhost.roster import load_roster, refresh_roster
from hubhost.slack_settings import read_slack_settings

_EMAIL = re.compile(r"[^@\s<>]+@[^@\s<>]+")


@dataclass(frozen=True)
class Evidence:
    family: str
    path: Path
    name: str
    email: str
    reason: str = ""


def _email(value: object) -> str:
    if isinstance(value, str) and _EMAIL.fullmatch(address := value.strip().lower()) and mail_domain(address):
        return address
    return ""


def _rows(header: dict, field: str) -> list:
    value = header.get(field)
    return value if isinstance(value, list) else []


def _pair(family: str, path: Path, row: dict, reason: str) -> Evidence:
    name = row.get("name")
    return Evidence(
        family,
        path,
        name.strip() if isinstance(name, str) else "",
        _email(row.get("email")),
        reason if row.get("trusted", True) is True else "",
    )


def _calendar_rows(header: dict) -> list[dict]:
    organizer = header.get("organizer")
    organizer = organizer if isinstance(organizer, dict) else {}
    return [organizer, *(row for row in _rows(header, "attendees") if isinstance(row, dict))]


def _calendar_self_addresses(rows: list[dict]) -> set[str]:
    return {
        email
        for row in rows
        if row.get("self") is True and row.get("trusted", True) is True and (email := _email(row.get("email")))
    }


def _calendar(path: Path, rows: list[dict], cancelled: bool, own_addresses: set[str]) -> Iterator[Evidence]:
    organizer, *attendees = rows
    # An invitation can name any attendee, so require proof the owner organized or took part.
    took_part = (
        organizer.get("trusted", True) is True
        and (organizer.get("self") is True or _email(organizer.get("email")) in own_addresses)
    ) or any(
        row.get("self") is True
        and row.get("trusted", True) is True
        and row.get("response") in ("accepted", "tentative")
        for row in attendees
    )
    reason = "owner_event" if took_part and not cancelled else ""
    for row in rows:
        yield _pair("calendar", path, row, reason)


def offer_calendar_people(settings: Settings, filed: Mapping[str, dict], resource_addresses: Collection[str]) -> str:
    """Offer named contacts from filed occurrences using the calendar participation rule."""
    pages = [
        (Path(path), _calendar_rows(header), header.get("status") == "cancelled") for path, header in filed.items()
    ]
    own = owner_frame(settings)
    own_addresses = set(own.own_mail)
    for _, rows, _ in pages:
        own_addresses.update(_calendar_self_addresses(rows))
    owner_names = mail.owner_name_keys(settings.owner.name, own_addresses, ())

    pairs = {}
    for path, rows, cancelled in pages:
        for row in _calendar(path, rows, cancelled, own_addresses):
            name = normalize_full_name(row.name)
            domain = mail_domain(row.email)
            if (
                row.reason
                and domain
                and row.email not in resource_addresses
                and not _calendar_resource(domain)
                and full_name(name)
                and not mail.is_owner_contact(name, row.email, own_addresses, owner_names)
            ):
                pairs[name, row.email] = domain
    if not pairs:
        return ""

    known = subjects(settings)
    lookup_only = not settings.capture_make_people
    offers = []
    for name, email in pairs:
        scope, org = address_party(settings, email, known=known) or ("", "")
        offer = Offer(name, (f"email:{email}",), scope, "calendar", "" if lookup_only else org)
        offers.append((pairs[name, email] not in own.own_domains, not bool(scope), offer))
    offers.sort(key=lambda item: item[:2])
    results = offer_people(
        settings, [offer for _, _, offer in offers], lookup_only=lookup_only, require_full_name=True, update_keyed=False
    )
    return next((result.detail or result.code for result in results if result.code == "write_failed"), "")


def _calendar_resource(domain: str) -> bool:
    return domain == "calendar.google.com" or domain.endswith(".calendar.google.com")


def _meeting(path: Path, header: dict) -> Iterator[Evidence]:
    for row in _rows(header, "participants"):
        if isinstance(row, dict):
            yield _pair("meetings", path, row, "meeting_participant")
    for row in _rows(header, "attendees"):
        if isinstance(row, str):
            yield Evidence("meetings", path, "", _email(row), "meeting_attendee")
        if not isinstance(row, dict):
            continue
        label = row.get("label")
        name = label.strip() if isinstance(label, str) else ""
        reason = "meeting_attendee" if row.get("trusted", True) is True else ""
        for address in _rows(row, "emails"):
            yield Evidence("meetings", path, name, _email(address), reason)
        if header.get("source") == "krisp":
            yield Evidence("meetings", path, "", _email(label), reason)


def _pages(settings: Settings) -> Iterator[tuple[Path, dict]]:
    trees = [settings.layout.sources]
    if settings.meetings is not None:
        trees.extend((settings.meetings.raw_tree, *settings.meetings.offer_trees))
        if settings.meetings.calendar_tree is not None:
            trees.append(settings.meetings.calendar_tree)
    paths = {path for tree in dict.fromkeys(trees) for path in (settings.root / tree).rglob("*.md")}
    for path in sorted(paths):
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(settings.root):
            continue
        yield path.relative_to(settings.root), read_header(path)


def _contacts(
    settings: Settings,
    families: Collection[str],
    counts: dict[str, Counter[str]],
    own_addresses: set[str],
    mail_addresses: set[str],
    senders: set[tuple[str, str]],
    problems: list[str],
) -> Iterator[Evidence]:
    gmail = Path(mail.raw_folder(settings.layout.sources, ""))
    mail_pages: dict[str, list[tuple[Path, dict]]] = defaultdict(list)
    calendars: list[tuple[Path, list[dict], bool]] = []
    for path, header in _pages(settings):
        kind = header.get("type")
        if kind == mail.THREAD_TYPE and "mail" in families:
            senders.update(mail.filed_sent_senders(header, mail_addresses))
            namespace = ""
            if path.is_relative_to(gmail):
                parts = path.relative_to(gmail).parts
                if len(parts) >= 3 and parts[0] == "accounts":
                    namespace = parts[1]
                elif parts and parts[0] != "accounts":
                    namespace = "mail"
            mail_pages[namespace].append((path, header))
        elif kind == "calendar-event" and "calendar" in families:
            counts["calendar"]["pages"] += 1
            rows = _calendar_rows(header)
            own_addresses.update(_calendar_self_addresses(rows))
            calendars.append((path, rows, header.get("status") == "cancelled"))
        elif "meetings" in families and (
            (kind in ("meeting", "transcript") and header.get("meeting_id"))
            or (kind in ("note", "transcript") and _rows(header, "attendees"))
        ):
            counts["meetings"]["pages"] += 1
            yield from _meeting(path, header)
        elif "files" in families and (rows := [row for row in _rows(header, "people") if isinstance(row, dict)]):
            counts["files"]["pages"] += 1
            for row in rows:
                yield _pair("files", path, row, "listed_person")

    table = adapter_table(settings.extra, "mail") if mail_pages else {}
    accounts = (
        {account.ledger_family: account.credentials for account in mail_accounts(table)}
        if table.get("accounts")
        else {}
    )
    for namespace, pages in mail_pages.items():
        for path, name, address, reason in mail.filed_contacts(
            pages, accounts.get(namespace), counts["mail"], problems, mail_addresses
        ):
            yield Evidence("mail", path, name.strip(), _email(address), reason)
    own_addresses.update(mail_addresses)
    for path, rows, cancelled in calendars:
        yield from _calendar(path, rows, cancelled, own_addresses)


def _row(evidence: Evidence, offer: Offer, result: Offered) -> dict[str, object]:
    return {
        "name": offer.name,
        "keys": offer.keys,
        "scope": offer.scope,
        "org": offer.org,
        "family": evidence.family,
        "path": evidence.path.as_posix(),
        "evidence": evidence.reason,
        "outcome": result.code,
        "uid": result.uid,
        "others": result.others,
        **({"detail": result.detail} if result.detail else {}),
    }


def _write_report(path: Path, rows: list[dict[str, object]]) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _filed_offers(
    settings: Settings,
    counts: dict[str, Counter[str]],
    problems: list[str],
    *,
    dry_run: bool,
) -> tuple[dict[str, Subject], list[FiledOffer], bool]:
    config = read_people_settings(settings)
    roster_meetings = bool(config.meeting_trees and "meetings" in counts)
    use_slack = "slack" in counts
    if not (roster_meetings or use_slack):
        return subjects(settings), [], False
    if (
        not dry_run
        and config.roster_command
        and (problem := refresh_roster(config, bin_dir=read_capture_bin_dir(settings)))
    ):
        problems.append(problem)
    known = subjects(settings)
    roster = load_roster(config.roster_path)
    people = people_snapshot(settings, known=known)
    addresses, names, slack = [], [], []
    if roster_meetings:
        meetings = meeting_offers(people, roster, config.meeting_trees)
        addresses, names = meetings.addresses, meetings.names
        counts["meetings"]["pages"] = meetings.pages
    if use_slack:
        authors = slack_offers(people, roster, read_slack_settings(settings), addresses)
        slack = authors.offers
        counts["slack"]["pages"] = authors.pages
    return known, [*addresses, *slack, *names], roster_meetings


def _offer_problem(offer: Offer, result: Offered, titles: dict[str, str]) -> str:
    name = one_line(offer.name or titles.get(result.uid) or ", ".join(offer.keys))
    holders = ", ".join(f"{one_line(titles.get(uid, uid))} ({uid})" for uid in result.others)
    match result.code:
        case "key_held_elsewhere":
            return f"{name} has keys on multiple people: {holders}"
        case "ambiguous_name":
            return f"ambiguous name {name}: {holders}"
        case "refused" | "bad_name" | "name_only_with_org":
            return f"the hub refused {name}: {one_line(result.detail or result.code)}"
        case "write_failed":
            return f"run failed: {one_line(result.detail or result.code)}"
    return ""


def run(
    settings: Settings,
    *,
    dry_run: bool = False,
    report: Path | None = None,
    families: Collection[str] = FAMILIES,
    quiet: bool = False,
) -> int:
    """Print the pass summary and optionally save the evidence rows for review."""
    if report is not None:
        report = report.resolve()
        if report.is_relative_to(settings.root) or report.is_relative_to(settings.state):
            raise ValueError("--report must be outside the hub and its state")
        if not report.parent.is_dir() or report.is_dir():
            raise ValueError("--report must name a file in an existing directory")

    own = owner_frame(settings)
    own_addresses = set(own.own_mail)
    mail_addresses = set(own.own_mail)
    counts: dict[str, Counter[str]] = {
        family: Counter(pages=0, offers=0)
        for family in FAMILIES
        if family in families and (family != "slack" or "slack" in settings.extra)
    }
    if "mail" in counts:
        counts["mail"].update(legacy_threads=0, missing_metadata=0)
    by_address: dict[str, list[Evidence]] = defaultdict(list)
    senders: set[tuple[str, str]] = set()
    problems: list[str] = []
    try:
        known, filed, roster_meetings = _filed_offers(settings, counts, problems, dry_run=dry_run)
    except (OSError, ValueError, TypeError, KeyError, QueueError, CalledProcessError) as error:
        problems.append(f"run failed: {one_line(str(error))}")
        return _finish(dry_run, report, quiet, counts, Counter(), {}, problems, [])
    header_families = counts.keys() - {"slack"}
    if roster_meetings:
        header_families.discard("meetings")
    if header_families:
        for evidence in _contacts(settings, header_families, counts, own_addresses, mail_addresses, senders, problems):
            if evidence.email:
                by_address[evidence.email].append(replace(evidence, name=normalize_full_name(evidence.name)))
    owner_names = mail.owner_name_keys(settings.owner.name, mail_addresses, senders)

    offers: list[tuple[Evidence, Offer]] = []
    rows: list[dict[str, object]] = []
    outcomes: Counter[str] = Counter()
    by_scope: dict[str, Counter[str]] = defaultdict(Counter)

    def count(family: str, scope: str, code: str) -> None:
        counts[family][code] += 1
        outcomes[code] += 1
        by_scope[scope][code] += 1

    for email, observed in sorted(by_address.items()):
        scope, org = address_party(settings, email, known=known) or ("", "")
        ranked = sorted(observed, key=lambda e: (not bool(e.reason), not full_name(e.name), e.path))
        best = ranked[0]
        if mail.is_owner_contact(best.name, email, own_addresses, owner_names):
            count(best.family, scope, "skipped_owner")
            continue
        domain = mail_domain(email)
        if _calendar_resource(domain):
            count(best.family, scope, "skipped_resource")
            continue

        names: dict[str, Evidence] = {}
        for item in ranked:
            if full_name(item.name):
                names.setdefault(topic_key(item.name), item)
        offer = Offer(" ".join(best.name.split()), (f"email:{email}",), scope, best.family, org, update_keyed=False)
        if len(names) > 1:
            count(best.family, scope, "name_conflict")
            row = _row(best, Offer("", offer.keys, scope, best.family, org), Offered("name_conflict"))
            row["names"] = [{"name": item.name, "path": item.path.as_posix()} for item in names.values()]
            rows.append(row)
        elif not best.reason:
            count(best.family, scope, "skipped_weak")
        elif not full_name(best.name):
            count(best.family, scope, "skipped_no_full_name")
        else:
            counts[best.family]["offers"] += 1
            offers.append((best, offer))

    # Start with owner-domain keys, then other scoped keys. Unscoped keys
    # can then attach to people made earlier in the same batch.
    offers.sort(
        key=lambda item: (
            mail_domain(item[0].email) not in own.own_domains,
            not bool(item[1].scope),
        )
    )
    ordered = []
    for item in filed:
        offer = item.offer
        counts[offer.source]["offers"] += 1
        ordered.append((Evidence(offer.source, item.path, offer.name, "", item.reason), offer))
    ordered.extend(offers)
    results = offer_people(
        settings,
        [offer for _, offer in ordered],
        dry_run=dry_run,
        lookup_only=not settings.capture_make_people,
        require_full_name=True,
    )
    titles = {uid: person.title for uid, person in known.items()}
    titles.update(
        {result.uid: offer.name for (_, offer), result in zip(ordered, results, strict=True) if result.code == "made"}
    )
    previews: dict[str, str] = {}
    for (evidence, offer), result in zip(ordered, results, strict=True):
        count(evidence.family, offer.scope, result.code)
        if result.code not in {"joined", "not_tried"}:
            rows.append(_row(evidence, offer, result))
        if offer.update_keyed:
            if problem := _offer_problem(offer, result, titles):
                problems.append(problem)
        elif result.code == "write_failed":
            problems.append(f"people: {result.detail or result.code}")
        if quiet and dry_run and result.code in {"made", "extended"}:
            name = one_line(offer.name or titles.get(result.uid) or ", ".join(offer.keys))
            previews.setdefault(result.uid, f"{name} would be {result.code}")

    for preview in previews.values():
        print(f"hub-people: {preview}")
    return _finish(dry_run, report, quiet, counts, outcomes, by_scope, problems, rows)


def _finish(
    dry_run: bool,
    report: Path | None,
    quiet: bool,
    counts: dict[str, Counter[str]],
    outcomes: Counter[str],
    by_scope: dict[str, Counter[str]],
    problems: list[str],
    rows: list[dict[str, object]],
) -> int:
    if report is not None:
        _write_report(report, rows)
    unique_problems = list(dict.fromkeys(problems))
    if quiet:
        for problem in unique_problems:
            print(f"hub-people: {problem}")
    else:
        print(
            json.dumps(
                {
                    "dry_run": dry_run,
                    "by_family": counts,
                    "outcomes": outcomes,
                    "by_scope": by_scope,
                    "problems": unique_problems,
                },
                sort_keys=True,
            )
        )
    return int(bool(unique_problems))
