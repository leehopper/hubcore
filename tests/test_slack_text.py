from __future__ import annotations

from slack_fixtures import check

from hubhost.slack_text import scrub_field


def test_untrusted_delivery_fields_cannot_create_urls_or_slack_markup() -> None:
    check(
        scrub_field("Plan https://example.test/attack [team] <action> `run`\nnext\x00part\u202e"),
        "Plan (team) (action) 'run' nextpart",
    )
    check(scrub_field("ordinary text", cap=8), "ordinary")
