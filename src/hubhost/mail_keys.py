"""Email domain keys supplied by capture adapters."""

from __future__ import annotations

from hubcore.mail_keys import DOMAIN, PUBLIC_MAIL, People, domain_key, mail_domain, owner_frame

__all__ = ["DOMAIN", "PUBLIC_MAIL", "People", "domain_key", "mail_domain", "meeting_keys", "owner_frame"]


def meeting_keys(attendees: list[dict], people: People) -> list[str]:
    """Keys that can name the meeting's outside party: its mail domains and its people.

    Someone of the owner's own organization names no party, whatever scope their page is filed
    under: they attend the organization's own meetings too. Settings can supply own_domains and
    enable domain keys on a hub without a registry. An invitee's display name supplies no domain.
    """
    keys: list[str] = []
    for person in attendees:
        slug = str(person.get("slug") or "")
        addresses = person.get("emails") or []
        if any(str(mail).strip().lower() in people.own_mail for mail in addresses):
            continue
        domains = {domain for mail in addresses if (domain := mail_domain(str(mail)))}
        # Without the owner's own domains an outside domain cannot be told from the owner's.
        outside = (domains - people.own_domains - PUBLIC_MAIL) if people.own_domains else set()
        keys.extend(domain_key(domain) for domain in sorted(outside))
        org = people.orgs.get(slug, "")
        if slug in people.ids and org and org != people.own_org and not domains & people.own_domains:
            keys.append(people.ids[slug])
    return list(dict.fromkeys(keys))
