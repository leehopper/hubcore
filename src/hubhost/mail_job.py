"""Run configured Gmail accounts and offer their captures to the hub."""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

from hubcore.layout import subjects
from hubcore.people import Offer, offer_people
from hubcore.publish import repository_branch
from hubcore.settings import Settings, SettingsError, calendar_day, load
from hubhost import mail
from hubhost.artifact_state import Capture
from hubhost.capture_settings import adapter_path, adapter_table, read_capture_bin_dir, read_extraction_tools
from hubhost.extractor import ExtractionTools
from hubhost.hub_thread import core_settles, one_line, read_header
from hubhost.mail_keys import People, mail_domain, owner_frame
from hubhost.offers import bind_documents, offer, offer_files
from hubhost.people import address_party


@dataclass(frozen=True)
class Account:
    credentials: Path
    ledger_family: str
    automated: mail.Automated | None = None


@dataclass(frozen=True)
class MailSettings:
    accounts: tuple[Account, ...]
    people: People
    ledger: Path
    tools: ExtractionTools
    bin_dir: str | None
    # How far back an account's first run reads; later runs read a week.
    first_days: int = mail.FIRST_DAYS


@dataclass(frozen=True)
class MailCapture:
    problems: list[str]
    documents: list[dict]
    accounts: dict[str, mail.Result]
    notices: list[str]

    @property
    def lines(self) -> list[str]:
        return self.problems + self.notices


def mail_accounts(table: Mapping[str, object], *, calendar: Path | None = None) -> tuple[Account, ...]:
    """Read the account rows; `calendar` is the sign-in file of the calendar the hub reads."""
    rows = table.get("accounts")
    if not isinstance(rows, list) or not rows:
        raise SettingsError("[mail] accounts: configure at least one [[mail.accounts]]")
    accounts = []
    families: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise SettingsError("[[mail.accounts]]: expected an account table")
        credentials = adapter_path(row, "credentials", "mail.accounts", required=True)
        family = row.get("ledger_family")
        if not isinstance(family, str) or not mail.LEDGER_FAMILY.fullmatch(family) or family in families:
            raise SettingsError("[[mail.accounts]] ledger_family: expected a unique name of letters, digits, _ or -")
        assert credentials is not None
        families.add(family)
        automated = row.get("automated_family")
        if automated is not None and (not isinstance(automated, str) or not mail.LEDGER_FAMILY.fullmatch(automated)):
            raise SettingsError("[[mail.accounts]] automated_family: expected a name of letters, digits, _ or -")
        accounts.append(
            Account(
                credentials,
                family,
                mail.Automated(automated, invitations=credentials != calendar) if automated else None,
            )
        )
    return tuple(accounts)


def read_mail_settings(settings: Settings) -> MailSettings:
    """Resolve the adapter tables once before any account is read."""
    table = adapter_table(settings.extra, "mail")
    capture = adapter_table(settings.extra, "capture")
    accounts = mail_accounts(
        table, calendar=adapter_path(adapter_table(settings.extra, "calendar"), "credentials", "calendar")
    )
    people = owner_frame(settings)
    ledger = adapter_path(capture, "ledger", "capture", required=True)
    assert ledger is not None
    bin_dir = read_capture_bin_dir(settings)
    tools = read_extraction_tools(settings)
    first_days = table.get("first_days", mail.FIRST_DAYS)
    if type(first_days) is not int or not 1 <= first_days <= 3650:
        raise SettingsError("[mail] first_days: expected a whole number of days from 1 to 3650")
    return MailSettings(accounts, people, ledger, tools, bin_dir, first_days)


def _capture_account(
    settings: Settings,
    config: MailSettings,
    account: Account,
    address: str,
    now: datetime,
    pending: Capture,
    query: str | None,
) -> mail.Result:
    return mail.collect(
        settings.root,
        settings.state / "publish.lock",
        core_settles(settings),
        now,
        sources=settings.layout.sources,
        credentials=account.credentials,
        account_address=address,
        people=config.people,
        tools=config.tools,
        bin_dir=config.bin_dir,
        pending=pending,
        first_days=config.first_days,
        query=query,
        automated=account.automated,
    )


def filed_owner_names(settings: Settings, own_addresses: set[str]) -> set[str]:
    senders: set[tuple[str, str]] = set()
    for path in (settings.root / mail.raw_folder(settings.layout.sources, "")).rglob("*.md"):
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(settings.root):
            continue
        header = read_header(path)
        if header.get("type") == mail.THREAD_TYPE:
            senders.update(mail.filed_sent_senders(header, own_addresses))
    return mail.owner_name_keys(settings.owner.name, own_addresses, senders)


def offer_contacts(
    settings: Settings,
    contacts: Iterable[tuple[str, str]],
    *,
    own_addresses: Collection[str] | None = None,
    owner_names: Collection[str] | None = None,
    dry_run: bool = False,
    source: str = "mail",
) -> tuple[Counter[str], str]:
    pairs = dict.fromkeys(contacts)
    if not pairs:
        return Counter(), ""
    if own_addresses is None:
        own_addresses = owner_frame(settings).own_mail
    if owner_names is None:
        owner_names = mail.owner_name_keys(settings.owner.name, own_addresses, ())
    known = subjects(settings)
    lookup_only = not settings.capture_make_people
    counts: Counter[str] = Counter()
    offers = []
    for name, email in pairs:
        if mail.is_owner_contact(name, email, own_addresses, owner_names):
            counts["skipped_owner"] += 1
            continue
        if name and email.partition("@")[0] and mail_domain(email):
            scope, org = address_party(settings, email, known=known) or ("", "")
            offers.append(Offer(name, (f"email:{email}",), scope, source, "" if lookup_only else org))
    results = offer_people(settings, offers, dry_run=dry_run, lookup_only=lookup_only, require_full_name=True)
    counts.update(result.code for result in results)
    return counts, next((result.detail for result in results if result.code == "write_failed"), "")


def _capture_problems(family: str, result: mail.Result) -> list[str]:
    problems = [f"{family}: account was not checked: {one_line(result.problem)}"] if result.problem else []
    for failure in result.failed:
        if failure.endswith(f" ({mail.HEADER_REFUSED})"):
            problems.append(
                f"{family}: {one_line(failure)}. Held until the scan passes. Retried each run. This is the only alert."
            )
        else:
            problems.append(f"{family}: capture failed for {one_line(failure)}")
    return problems


def capture_mail(
    settings: Settings,
    config: MailSettings,
    binary: Path,
    settings_path: Path,
    *,
    dry_run: bool,
    since: date | None = None,
    until: date | None = None,
) -> MailCapture:
    """Capture and queue mail, returning attachment rows for the caller's document batch.

    Use the result's lines for the full report. Account results are keyed by ledger family
    and carry counts for dry-run summaries.
    """
    if until is not None and (since is None or until < since or until == date.max):
        raise SettingsError("--until requires --since and must be on or after it with a following day")
    if not dry_run and repository_branch(settings) != settings.branch:
        raise ValueError("hub.branch: repository is not ready")
    zone = settings.timezone
    now = datetime.now(zone)
    before = datetime.combine(until + timedelta(days=1), time.min, zone) if until is not None else None
    problems = []
    notices = []
    rows: list[dict] = []
    accounts: dict[str, mail.Result] = {}
    addresses: list[tuple[Account, str]] = []
    for account in config.accounts:
        if dry_run and since is not None:
            addresses.append((account, ""))
            continue
        try:
            addresses.append((account, mail.read_account_address(account.credentials)))
        except (OSError, ValueError, RuntimeError) as error:
            family = account.ledger_family
            accounts[family] = mail.Result(problem=str(error) or type(error).__name__)
            problems.extend(_capture_problems(family, accounts[family]))
    people = replace(config.people, own_mail=config.people.own_mail | {address.lower() for _, address in addresses})
    config = replace(config, people=people)
    pending_offers: list[tuple[str, mail.Result, Capture]] = []
    for account, address in addresses:
        family = account.ledger_family
        pending = Capture(config.ledger, family, dry_run)
        query = None
        if since is not None:
            query = mail.history_query(datetime.combine(since, time.min, zone), before, account.automated)
        try:
            result = _capture_account(settings, config, account, address, now, pending, query)
        except (OSError, ValueError) as error:
            accounts[family] = mail.Result(problem=str(error) or type(error).__name__)
            problems.extend(_capture_problems(family, accounts[family]))
            continue
        accounts[family] = result
        problems.extend(_capture_problems(family, result))
        if withheld := result.counts["withheld_messages"]:
            messages = "message" if withheld == 1 else "messages"
            notices.append(
                f"{family}: {withheld} {messages} withheld from the hub this run. "
                "Add false alarms to the vault's .gitleaks.toml allowlist."
            )
        rows.extend(result.documents)
        if dry_run:
            continue
        notices.extend(
            f"{family}: attachment {one_line(name)}: extract unavailable, original kept" for name in result.unavailable
        )
        pending_offers.append((family, result, pending))

    own_addresses = set(people.own_mail)
    owner_names: set[str] = set()
    names_failure = ""
    if any(result.people for _, result, _ in pending_offers):
        try:
            owner_names = filed_owner_names(settings, own_addresses)
        except (OSError, ValueError) as error:
            names_failure = str(error) or type(error).__name__

    for family, result, pending in pending_offers:
        contacts_pending = f"{family}: contacts were not all offered. Sources stay pending"
        people_failure = ""
        if result.people:
            people_failure = names_failure
            if not people_failure:
                try:
                    _, people_failure = offer_contacts(
                        settings, result.people, own_addresses=own_addresses, owner_names=owner_names
                    )
                except (OSError, ValueError) as error:
                    people_failure = str(error) or type(error).__name__
        if people_failure:
            problems.append(f"{contacts_pending}: {one_line(people_failure)}")
        try:
            queue_problem = offer(binary, settings_path, result.sources)
        except (OSError, ValueError) as error:
            queue_problem = str(error) or type(error).__name__
        if queue_problem:
            problems.append(f"{family}: threads could not be queued: {one_line(queue_problem)}")
        elif not people_failure:
            try:
                pending.settle(result.completed)
            except (OSError, ValueError) as error:
                problems.append(f"{family}: capture failed to settle pending threads: {one_line(str(error))}")
    return MailCapture(problems, rows, accounts, notices)


def run(
    settings: Settings,
    config: MailSettings,
    binary: Path,
    settings_path: Path,
    *,
    dry_run: bool,
    since: date | None = None,
    until: date | None = None,
) -> list[str]:
    """Capture mail, bind the saved attachments, print the report, and return its problems."""
    capture = capture_mail(settings, config, binary, settings_path, dry_run=dry_run, since=since, until=until)
    problems = capture.problems
    if dry_run and since is not None:
        for family, result in capture.accounts.items():
            if not result.problem:
                print(f"hub-mail: {family}: {result.counts['listed']} listed")
    if not dry_run:
        try:
            offered = offer_files(binary, settings_path, capture.documents, dry_run=False)
            if offered.problem:
                problems.append(one_line(f"attachments could not be offered: {offered.problem}"))
        except (OSError, ValueError) as error:
            problems.append(one_line(f"attachments could not be offered: {error}"))
        if problem := bind_documents(binary, settings_path):
            problems.append(one_line(f"bind: {problem.removeprefix('bind: ')}"))
    for line in capture.lines:
        print(f"hub-mail: {line}")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hub-mail", description="Capture Gmail for a hub.")
    parser.add_argument("--settings", type=Path, default=os.environ.get("HUB_SETTINGS") or None)
    parser.add_argument("--dry-run", action="store_true", help="Make no writes and list only counts with --since")
    parser.add_argument("--since", metavar="YYYY-MM-DD", help="First local day to capture")
    parser.add_argument("--until", metavar="YYYY-MM-DD", help="Last local day to capture")
    args = parser.parse_args(argv)
    try:
        if args.settings is None:
            raise SettingsError("no settings file; pass --settings or set HUB_SETTINGS")
        since = calendar_day(args.since, "--since") if args.since is not None else None
        until = calendar_day(args.until, "--until") if args.until is not None else None
        settings_path = args.settings.resolve()
        settings = load(settings_path)
        problems = run(
            settings,
            read_mail_settings(settings),
            Path(sys.executable).with_name("hub"),
            settings_path,
            dry_run=args.dry_run,
            since=since,
            until=until,
        )
    except (OSError, ValueError) as error:
        print(f"hub-mail: {one_line(str(error))}")
        return 1
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main())
