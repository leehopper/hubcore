"""Email domains and affiliation from hub settings and scope roots."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from hubcore.layout import Subject
from hubcore.scope import Key, scope_named
from hubcore.settings import Settings, SettingsError

# Mail anyone can sign up for names no organization.
PUBLIC_MAIL = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "yahoo.com",
        "icloud.com",
        "me.com",
        "proton.me",
        "protonmail.com",
        "aol.com",
    }
)

ROBOT_SENDER = re.compile(r"no-?reply|do-?not-?reply|notifications?|notify|invites?|mailer-daemon")
DOMAIN = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")


@dataclass(frozen=True)
class People:
    # A person's subject id by page slug, and the organization the registry records for the slug.
    ids: Mapping[str, str]
    orgs: Mapping[str, str]
    # The owner's organization and mail domains. Settings can provide domains without a registry.
    own_org: str
    own_domains: frozenset[str] = frozenset()
    # All known owner addresses, including configured mailboxes and aliases.
    own_mail: frozenset[str] = frozenset()


def mail_domain(mail: str) -> str:
    """The mail's domain when it is a plain host name, else an empty string."""
    domain = mail.rsplit("@", 1)[1].lower() if "@" in mail else ""
    return domain if DOMAIN.fullmatch(domain) else ""


def _names(table: Mapping[str, object], field: str) -> frozenset[str]:
    values = table.get(field, [])
    if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
        raise SettingsError(f"[mail] {field}: expected a list of nonempty strings")
    return frozenset(v.strip().lower() for v in values)


def owner_frame(settings: Settings) -> People:
    """Read the owner's organization, mail domains, and addresses from settings."""
    table = settings.extra.get("mail", {})
    if not isinstance(table, dict):
        raise SettingsError("[mail]: expected a table")
    org = table.get("own_org", "")
    if not isinstance(org, str):
        raise SettingsError("[mail] own_org: expected a string")
    addresses, domains = _names(table, "own_addresses"), _names(table, "own_domains")
    if any(not address.partition("@")[0] or not mail_domain(address) for address in addresses):
        raise SettingsError("[mail] own_addresses: expected email addresses")
    if any(mail_domain(f"mail@{domain}") != domain for domain in domains):
        raise SettingsError("[mail] own_domains: expected mail domains")
    return People({}, {}, org, domains, addresses)


def domain_key(domain: str) -> str:
    """The key an outside mail domain gives.

    Only a two-label domain names its organization by its first label. A longer one, such as a
    country suffix, could give two organizations one name, so it settles only where a root lists it.
    """
    labels = domain.split(".")
    return f"domain:{domain}={labels[0]}" if len(labels) == 2 else f"domain:{domain}"


def outside_party(known: dict[str, Subject], domain: str) -> tuple[str, str] | None:
    if not domain or domain in PUBLIC_MAIL:
        return None
    key, _, org = domain_key(domain).partition("=")
    scope = scope_named(known, Key(key, org))
    return (scope, org or scope) if scope and scope != "owner" else None
