from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import urllib.parse
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path

import pytest
from google.auth.credentials import AnonymousCredentials
from google.auth.transport.requests import AuthorizedSession
from requests import Response

from hubcore import documents, people, queue
from hubcore.layout import subjects
from hubcore.scope import Key, add_subject, settle
from hubcore.settings import Settings, SettingsError, load
from hubhost import extractor as sax
from hubhost import google, hub_thread, mail_job
from hubhost import mail as hub_mail
from hubhost.artifact_state import Capture, load_state, save_state, state_lock
from hubhost.capture_documents import ensure_ignored, render_extract
from hubhost.cli import main as hub_main
from hubhost.google import GoogleHTTPError
from hubhost.mail_keys import People, owner_frame

NOW = datetime.fromisoformat("2026-11-14T06:00:00-05:00")
ACCOUNT = "alex@fernhill.example"
PEOPLE = People({}, {}, "Fernhill", frozenset({"fernhill.example"}))
# The scopes the hub already knows.
SETTLED = {"domain:orchard.example=orchard", "domain:museum.example=museum"}
DRY = hub_thread.Output(hub_thread.dry_writer, lambda keys: [k for k in keys if k in SETTLED])
OWNER = hub_mail.Owner(ACCOUNT, frozenset({ACCOUNT, "alex@fernhill-old.example"}))
THREAD = "18c0a1b2c3d4e5f6"
TOOLS = sax.ExtractionTools()
WITHHELD_NOTICE = (
    "hub-mail: mail: 1 message withheld from the hub this run. "
    "Add false alarms to the vault's .gitleaks.toml allowlist.\n"
)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def tiny_pdf(text: str) -> bytes:
    """A one-page PDF with a real text layer, built with correct offsets."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>"
        ),
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % at for at in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return out


def message(
    mid: str,
    sender: str,
    text: str,
    *,
    at: str = "2026-11-12T15:00:00Z",
    headers: dict[str, str] | None = None,
    attachment: tuple[str, str, str] | None = None,
) -> dict:
    """A Gmail message resource as threads.get returns it with format=full."""
    stamp = int(datetime.fromisoformat(at).timestamp() * 1000)
    domain = sender.rsplit("@", 1)[-1].rstrip(">")
    rows = {
        "From": sender,
        "To": ACCOUNT,
        "Subject": "Release plan",
        "Authentication-Results": f"mx.google.com; dkim=pass header.i=@{domain}; "
        f"dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from={domain}",
        **(headers or {}),
    }
    parts = [
        {
            "partId": "0",
            "mimeType": "text/plain",
            "filename": "",
            "body": {"data": b64(text.encode())},
        }
    ]
    if attachment:
        name, mime, attachment_id = attachment
        parts.append(
            {
                "partId": "1",
                "mimeType": mime,
                "filename": name,
                "body": {"attachmentId": attachment_id},
            }
        )
    return {
        "id": mid,
        "threadId": THREAD,
        "internalDate": str(stamp),
        "labelIds": ["INBOX"],
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [{"name": k, "value": v} for k, v in rows.items()],
            "parts": parts,
        },
    }


class FakeGmail:
    """Gmail at the HTTP boundary: the thread listing, each thread and attachment bodies, by URL."""

    def __init__(self, threads: dict[str, list[dict]], attachments: dict[str, bytes] | None = None):
        self.threads = threads
        self.attachments = attachments or {}
        self.urls: list[str] = []
        self.listed: list[str] | None = None

    def __call__(self, url: str) -> bytes:
        self.urls.append(url)
        parsed = urllib.parse.urlparse(url)
        tail = parsed.path.removeprefix("/gmail/v1/users/me/")
        if tail == "threads":
            listed = self.threads if self.listed is None else self.listed
            return json.dumps({"threads": [{"id": t} for t in listed]}).encode()
        if tail.startswith("threads/"):
            return json.dumps({"id": tail[8:], "messages": self.threads[tail[8:]]}).encode()
        if "/attachments/" in tail:
            return json.dumps({"data": b64(self.attachments[tail.rsplit("/", 1)[1]])}).encode()
        raise GoogleHTTPError(404, url, "")


def git(vault: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(vault), *args], capture_output=True, text=True, check=True).stdout.strip()


def git_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    vault.mkdir()
    git(vault, "init", "-q")
    git(vault, "config", "user.email", "test@example.com")
    git(vault, "config", "user.name", "test")
    (vault / "README.md").write_text("vault\n")
    git(vault, "add", "README.md")
    git(vault, "commit", "-q", "-m", "start")
    return vault


@pytest.mark.parametrize("from_ledger", [False, True])
def test_dry_run_pages_gmail_and_waits_out_the_account_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, from_ledger: bool
) -> None:
    vault = tmp_path / "vault"
    lock = tmp_path / "publish.lock"
    raw = message("19a0000000000001", "Dana Ray <dana@orchard.example>", "Ship Friday.")
    gmail = FakeGmail({THREAD: [raw]})
    sleeps: list[float] = []
    ledger = tmp_path / "ledger.json"
    pending = Capture(ledger, "mail", dry_run=True)
    if from_ledger:
        Capture(ledger, "mail").take([THREAD])
    saved = ledger.read_bytes() if from_ledger else b""

    def reply(body: bytes, status: int = 200) -> Response:
        response = Response()
        response.status_code = status
        response.raw = BytesIO(body)
        return response

    def get(url: str, **_kwargs: object) -> Response:
        target = urllib.parse.urlsplit(url)
        if target.path.endswith("/profile"):
            return reply(json.dumps({"emailAddress": ACCOUNT}).encode())
        if target.path.endswith("/threads"):
            query = urllib.parse.parse_qs(target.query)
            if "pageToken" not in query:
                return reply(b'{"nextPageToken":"next+page"}')
            assert query["pageToken"] == ["next+page"]
            if not sleeps:
                detail = b'{"error":{"errors":[{"reason":"userRateLimitExceeded"}]}}'
                return reply(detail, 403)
            if from_ledger:
                return reply(b"{}")
        return reply(gmail(url))

    session = AuthorizedSession(AnonymousCredentials())
    monkeypatch.setattr(session, "get", get)
    monkeypatch.setattr(hub_mail, "google_session", lambda _path: session)
    monkeypatch.setattr(google.time, "sleep", sleeps.append)

    result = hub_mail.collect(
        vault,
        lock,
        DRY.settles,
        NOW,
        sources="raw",
        credentials=tmp_path / "unused",
        people=People({}, {}, ""),
        tools=TOOLS,
        bin_dir=None,
        pending=pending,
    )

    assert (result.problem, result.failed) == ("", [])
    assert [row["path"] for row in result.sources] == [f"raw/gmail/2026/{THREAD}.md"]
    assert sleeps == [60]
    assert (vault.exists(), lock.exists()) == (False, False)
    assert (ledger.read_bytes() if ledger.exists() else b"") == saved


@pytest.mark.parametrize("plain", [False, True])
def test_a_failed_html_body_leaves_the_thread_due(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plain: bool) -> None:
    vault = git_vault(tmp_path)
    raw = message("19a0000000000001", "Dana Ray <dana@orchard.example>", "")
    html = {"mimeType": "text/html", "body": {"data": b64(b"<p>Ship Friday.</p>")}}
    parts = raw["payload"]["parts"] if plain else []
    raw["payload"]["parts"] = [*parts, html]
    gmail = FakeGmail({THREAD: [raw]})
    (vault / "raw/gmail").mkdir(parents=True)
    ledger = tmp_path / "ledger.json"
    writer = hub_thread.locked_writer(tmp_path / "publish.lock", bin_dir=None)

    def fetch(url: str) -> bytes:
        parsed = urllib.parse.urlparse(url)
        if parsed.path.endswith("/threads"):
            query = urllib.parse.parse_qs(parsed.query)["q"][0]
            if int(query.removeprefix("after:")) >= int(raw["internalDate"]) // 1000:
                return b"{}"
        return gmail(url)

    out = hub_thread.Output(writer, DRY.settles, Capture(ledger, "mail"))
    with monkeypatch.context() as patch:
        patch.setattr(sax, "extract", lambda *_args, **_kwargs: sax.ExtractResult(reason="parser"))
        failed = hub_mail.mail_rows(vault, fetch, NOW, PEOPLE, OWNER, out, tools=TOOLS)
    assert any(THREAD in item for item in failed.failed)
    assert failed.sources == []
    assert list(vault.rglob(f"{THREAD}.md")) == []

    pending = Capture(ledger, "mail")
    out = hub_thread.Output(writer, DRY.settles, pending)
    # Late enough that Gmail's listing no longer offers the thread; only the ledger retries it.
    later = NOW + timedelta(days=10)
    retried = hub_mail.mail_rows(vault, fetch, later, PEOPLE, OWNER, out, tools=TOOLS)
    assert retried.failed == []
    saved = vault / retried.sources[0]["path"]
    assert "Ship Friday." in saved.read_text()
    pending.settle(retried.completed)
    out = hub_thread.Output(writer, DRY.settles, Capture(ledger, "mail"))
    assert hub_mail.mail_rows(vault, fetch, later, PEOPLE, OWNER, out, tools=TOOLS).sources == []


@pytest.mark.parametrize(
    ("subject", "quoted", "kept"),
    [
        ("Updates", "---------- Forwarded message ---------\nFrom: Editor\nDate: Tuesday", True),
        ("FW: Updates", "-----Original Message-----\nFrom: Editor\nSent: Tuesday", True),
        (
            "Re: Updates",
            "On Tuesday, Editor wrote:\n---------- Forwarded message ---------\nFrom: Editor\nDate: Tuesday",
            False,
        ),
    ],
    ids=["gmail-forward", "outlook-rule-forward", "reply"],
)
def test_message_keeps_forwarded_content_and_cuts_reply_quotes(subject: str, quoted: str, kept: bool) -> None:
    raw = message(
        "19a0000000000001",
        "Editor <editor@scope-a.example>",
        f"Please review.\r\n\r\n{quoted}\n\nThe launch moved to Thursday.",
        headers={"Subject": subject},
    )
    parsed = hub_mail.parse_message(raw, tools=TOOLS)
    assert parsed is not None
    assert "Please review." in parsed.text
    assert ("The launch moved to Thursday." in parsed.text) is kept


@pytest.mark.parametrize("mime", ["text/plain", "text/html"])
@pytest.mark.parametrize(
    ("charset", "encoding", "expected"),
    [
        pytest.param("windows-1252", "utf-8", "I don\u2019t remember.", id="utf8-labeled-windows1252"),
        pytest.param("iso-8859-1", "utf-8", "Garden Club\u2019s Fund", id="utf8-labeled-latin1"),
        pytest.param(None, "utf-8", "I don\u2019t remember.", id="utf8-unlabeled"),
        pytest.param("windows-1252", "cp1252", "René\u2019s reply", id="windows1252"),
        pytest.param("iso-8859-1", "latin-1", "René replied.", id="latin1"),
    ],
)
def test_mail_capture_decodes_body(
    tmp_path: Path, mime: str, charset: str | None, encoding: str, expected: str
) -> None:
    vault = git_vault(tmp_path)
    raw = message("19a0000000000001", "Dana Ray <dana@orchard.example>", "")
    body = f"<p>{expected}</p>" if mime == "text/html" else expected
    content_type = f"{mime}; charset={charset}" if charset else mime
    raw["payload"]["parts"] = [
        {
            "mimeType": mime,
            "headers": [{"name": "Content-Type", "value": content_type}],
            "body": {"data": b64(body.encode(encoding))},
        }
    ]
    gmail = FakeGmail({THREAD: [raw]})
    out = hub_thread.Output(hub_thread.locked_writer(tmp_path / "publish.lock", bin_dir=None), DRY.settles)

    result = hub_mail.mail_rows(vault, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS)

    assert result.failed == []
    assert expected in (vault / result.sources[0]["path"]).read_text(encoding="utf-8").splitlines()


def test_html_body_uses_the_charset_of_its_reencoded_text() -> None:
    raw = message("19a0000000000001", "Editor <editor@scope-a.example>", "")
    text = "The editor said “ship Friday”."
    raw["payload"]["parts"].append(
        {
            "mimeType": "text/html",
            "headers": [{"name": "Content-Type", "value": "text/html; charset=windows-1252"}],
            "body": {"data": b64(f'<meta charset="windows-1252"><p>{text}</p>'.encode("cp1252"))},
        }
    )
    parsed = hub_mail.parse_message(raw, tools=TOOLS)
    assert parsed is not None and parsed.text == text


def test_an_html_body_with_scripts_is_read_as_its_static_text_without_a_renderer() -> None:
    raw = message("19a0000000000001", "Choir Desk <office@choir.example>", "")
    page = b"<html><body><p>Rehearsal starts at 4:00 on Friday.</p><script>track()</script></body></html>"
    raw["payload"]["parts"] = [{"mimeType": "text/html", "body": {"data": b64(page)}}]
    parsed = hub_mail.parse_message(raw, tools=sax.ExtractionTools())
    assert parsed is not None and parsed.text == "Rehearsal starts at 4:00 on Friday."


def test_thread_that_cannot_be_encoded_stays_pending_while_a_later_thread_is_offered(tmp_path: Path) -> None:
    good = "18c0a1b2c3d4e5f7"
    sender = "Editor <editor@scope-a.example>"
    gmail = FakeGmail(
        {
            THREAD: [message("19a0000000000001", sender, "Malformed subject.", headers={"Subject": "\ud800"})],
            good: [message("19a0000000000002", sender, "Ship Friday.")],
        }
    )
    ledger = tmp_path / "capture.sqlite"
    pending = Capture(ledger, "mail")
    out = hub_thread.Output(hub_thread.dry_writer, DRY.settles, pending)

    result = hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS)

    assert any(THREAD in problem for problem in result.failed)
    assert [row["source_id"] for row in result.sources] == [f"mail:{good}"]
    pending.settle(result.completed)
    assert Capture(ledger, "mail", dry_run=True).take([]) == [THREAD]


@pytest.mark.parametrize(
    ("html", "attachment"),
    [
        ('<div dir="ltr"><br></div>', ("Plan.pdf", "application/pdf", "att1")),
        ("<blockquote>Can we ship Friday?</blockquote>", None),
        ('<img src="cid:logo">', None),
    ],
    ids=["attachment-without-body", "quote-only", "inline-image-only"],
)
def test_html_with_no_new_words_is_captured(tmp_path: Path, html: str, attachment: tuple[str, str, str] | None) -> None:
    vault = git_vault(tmp_path)
    lock = tmp_path / "publish.lock"
    assert ensure_ignored(vault, lock, bin_dir=None) == ""
    raw = message("19a0000000000001", "Dana Ray <dana@orchard.example>", "\r\n", attachment=attachment)
    raw["payload"]["parts"].append({"mimeType": "text/html", "body": {"data": b64(html.encode())}})
    gmail = FakeGmail({THREAD: [raw]}, {"att1": tiny_pdf("Project plan")})
    out = hub_thread.Output(hub_thread.locked_writer(lock, bin_dir=None), DRY.settles)

    result = hub_mail.mail_rows(vault, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS)
    assert result.failed == []
    text = (vault / result.sources[0]["path"]).read_text()
    assert "(no text)" in text
    if attachment:
        assert attachment[0] in text and bool(result.documents)


def test_a_person_to_person_thread_is_a_mail_source_with_its_outside_domain_key(
    tmp_path: Path,
) -> None:
    gmail = FakeGmail({THREAD: [message("19a0000000000001", "Dana Ray <dana@orchard.example>", "Can we ship Friday?")]})
    result = hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, DRY, tools=TOOLS)
    (row,) = result.sources
    assert (row["family"], row["source_id"]) == ("mail", f"mail:{THREAD}")
    assert row["keys"] == ["domain:orchard.example=orchard"]
    assert row["path"] == f"raw/gmail/2026/{THREAD}.md"
    assert "subject: Release plan" in row["context"] and "kind: mail thread" in row["context"]


def test_an_internal_thread_has_no_key(tmp_path: Path) -> None:
    gmail = FakeGmail({THREAD: [message("19a0000000000001", "Sam <sam@fernhill.example>", "Lunch?")]})
    result = hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, DRY, tools=TOOLS)
    assert result.sources[0]["keys"] == []


def test_owner_on_cc_keeps_the_orchard_scope(hub: Settings) -> None:
    owner_alias = ("Alex Owner", "alex@fernhill-old.example")
    people = replace(PEOPLE, own_mail=OWNER.mail)
    outgoing = hub_mail.Message(
        id="19a0000000000001",
        sent=NOW,
        sender=("Alex Owner", ACCOUNT),
        to=(("Field Contact", "contact@scope-a.example"),),
        cc=(owner_alias,),
        subject="Workshop agenda",
        text="The workshop starts Monday.",
        robot="",
        attachments=(),
        outgoing=True,
    )
    keys = hub_mail.thread_keys(hub_mail.Thread(THREAD, (outgoing,)), people)
    assert keys == ["domain:scope-a.example=scope-a"]
    known = hub_thread.core_settles(hub)(keys)
    assert settle(hub, [Key(*key.split("=", 1)) for key in known]).scope == "scope-a"

    owner_only = replace(outgoing, to=(owner_alias,), cc=())
    assert hub_mail.thread_keys(hub_mail.Thread(THREAD, (owner_only,)), people) == []


def test_a_thread_whose_messages_are_all_automated_gives_nothing(tmp_path: Path) -> None:
    gmail = FakeGmail(
        {
            THREAD: [
                message(
                    "19a0000000000001",
                    "News <news@updates.example>",
                    "Sale",
                    headers={"List-Unsubscribe": "<x>"},
                ),
                message("19a0000000000002", "GitHub <notifications@github.com>", "PR merged"),
            ],
            "28c0a1b2c3d4e5f6": [
                {
                    **message("29b0000000000001", "Promo <hi@shop.example>", "Deal"),
                    "labelIds": ["CATEGORY_PROMOTIONS"],
                }
            ],
        }
    )
    result = hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, DRY, tools=TOOLS)
    assert result.sources == []
    assert {"skipped_robot_sender", "skipped_category"} <= result.counts.keys()


def automated(mid: str, label: str = "CATEGORY_UPDATES", attachment: tuple[str, str, str] | None = None) -> dict:
    notice = message(mid, "Water Office <billing@city.example>", "Your bill is due June 3.", attachment=attachment)
    return {**notice, "labelIds": ["INBOX", label]}


@pytest.mark.parametrize(
    ("labels", "offered"),
    [
        (["CATEGORY_UPDATES"], True),
        (["CATEGORY_FORUMS"], True),
        (["CATEGORY_PROMOTIONS"], False),
        (["CATEGORY_SOCIAL"], False),
        (["CATEGORY_PROMOTIONS", "CATEGORY_UPDATES"], True),
    ],
)
def test_automated_mail_outside_promotions_and_social_is_offered_under_its_own_family(
    tmp_path: Path, labels: list[str], offered: bool
) -> None:
    thread = [automated(f"19a000000000000{n}", label) for n, label in enumerate(labels, 1)]
    result = hub_mail.mail_rows(
        tmp_path,
        FakeGmail({THREAD: thread}),
        NOW,
        PEOPLE,
        OWNER,
        DRY,
        tools=TOOLS,
        automated=hub_mail.Automated("notice"),
    )
    assert [row["family"] for row in result.sources] == ["notice"] * offered


@pytest.mark.parametrize(
    ("invitations", "method", "offered"), [(True, "REQUEST", 1), (False, "REQUEST", 0), (False, '"PUBLISH"', 1)]
)
def test_an_invitation_stays_out_where_the_hub_reads_its_calendar_and_a_booking_does_not(
    tmp_path: Path, invitations: bool, method: str, offered: int
) -> None:
    invite = message(
        "19a0000000000001",
        "Dana Ray <dana@orchard.example>",
        "Harvest walk",
        attachment=("invite.ics", "text/calendar", "ics"),
    )
    invite["payload"]["parts"][1]["headers"] = [{"name": "Content-Type", "value": f"text/calendar; method={method}"}]
    result = hub_mail.mail_rows(
        tmp_path,
        FakeGmail({THREAD: [invite]}),
        NOW,
        PEOPLE,
        OWNER,
        DRY,
        tools=TOOLS,
        automated=hub_mail.Automated("notice", invitations=invitations),
    )
    assert len(result.sources) == offered


@pytest.mark.parametrize(
    ("text", "offered"),
    [
        ("Your verification code is 482913. It expires in ten minutes.", 0),
        ("482 913 is your sign-in code.", 0),
        ("Your security code:482913", 0),
        ("G-482913 is your verification code.", 0),
        ("Your confirmation number is 482913.", 1),
        ("Call 505-555-0142 about your new access code policy.", 1),
    ],
)
def test_a_sign_in_code_keeps_an_automated_thread_out(tmp_path: Path, text: str, offered: int) -> None:
    gmail = FakeGmail({THREAD: [message("19a0000000000001", "Bank <no-reply@bank.example>", text)]})
    notice = hub_mail.Automated("notice")
    result = hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, DRY, tools=TOOLS, automated=notice)
    assert len(result.sources) == offered


def test_an_automated_threads_links_are_filed_as_their_site_only(tmp_path: Path) -> None:
    text = "Renew by June 3: https://city.example/reset?token=abc123 or <https://pay.city.example/x/y>."
    gmail = FakeGmail({THREAD: [message("19a0000000000001", "City <no-reply@city.example>", text)]})
    vault = git_vault(tmp_path)
    out = hub_thread.Output(hub_thread.locked_writer(tmp_path / "publish.lock", bin_dir=None), DRY.settles)
    notice = hub_mail.Automated("notice")
    (row,) = hub_mail.mail_rows(vault, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS, automated=notice).sources
    assert "Renew by June 3: https://city.example or <https://pay.city.example>." in (vault / row["path"]).read_text()


def test_an_automatic_answer_leaves_the_owners_own_mail_as_mail(tmp_path: Path) -> None:
    sent = message(
        "19a0000000000001", f"Alex Owner <{ACCOUNT}>", "I will bring it Friday.", headers={"To": "pat@b.example"}
    )
    sent["labelIds"] = ["SENT"]
    away = message("19a0000000000002", "Pat <pat@b.example>", "I am away.", headers={"Auto-Submitted": "auto-replied"})
    gmail = FakeGmail({THREAD: [sent, away]})
    notice = hub_mail.Automated("notice")
    result = hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, DRY, tools=TOOLS, automated=notice)
    assert [row["family"] for row in result.sources] == ["mail"]


def test_an_automated_thread_becomes_mail_with_its_files_once_a_person_writes(tmp_path: Path) -> None:
    first = automated("19a0000000000001", attachment=("bill.pdf", "application/pdf", "pdf"))
    gmail = FakeGmail({THREAD: [first]}, {"pdf": tiny_pdf("Water bill")})
    vault = git_vault(tmp_path)
    lock = tmp_path / "publish.lock"
    assert ensure_ignored(vault, lock, bin_dir=None) == ""
    out = hub_thread.Output(hub_thread.locked_writer(lock, bin_dir=None), DRY.settles)

    def capture() -> hub_mail.Result:
        notice = hub_mail.Automated("notice")
        return hub_mail.mail_rows(vault, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS, automated=notice)

    alone = capture()
    assert ([row["family"] for row in alone.sources], alone.documents) == (["notice"], [])
    assert "- bill.pdf" in (vault / alone.sources[0]["path"]).read_text()

    gmail.threads[THREAD].append(
        message("19a0000000000002", "Pat <pat@city.example>", "I can waive the fee.", at="2026-11-13T15:00:00Z")
    )
    answered = capture()
    assert [row["family"] for row in answered.sources] == ["mail"]
    assert [row["title"] for row in answered.documents] == ["bill.pdf"]


def test_a_later_run_lists_mail_from_the_first_days_of_a_five_day_outage(tmp_path: Path) -> None:
    (tmp_path / "raw/gmail").mkdir(parents=True)
    gmail = FakeGmail({})
    hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, DRY, tools=TOOLS)
    (listing,) = [u for u in gmail.urls if urllib.parse.urlparse(u).path.endswith("/threads")]
    (query,) = urllib.parse.parse_qs(urllib.parse.urlparse(listing).query)["q"]
    listed_from = datetime.fromtimestamp(int(query.removeprefix("after:")), NOW.tzinfo)
    assert listed_from <= NOW - timedelta(days=5)


def test_a_first_run_reads_only_the_configured_window(tmp_path: Path) -> None:
    gmail = FakeGmail({})
    hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, DRY, tools=TOOLS, first_days=14)
    (listing,) = [u for u in gmail.urls if urllib.parse.urlparse(u).path.endswith("/threads")]
    (query,) = urllib.parse.parse_qs(urllib.parse.urlparse(listing).query)["q"]
    assert query == f"after:{int((NOW - timedelta(days=14)).timestamp())}"


def test_a_new_message_makes_a_new_version_and_a_rerun_writes_nothing(tmp_path: Path) -> None:
    vault = git_vault(tmp_path)
    lock = tmp_path / "publish.lock"
    first = [message("19a0000000000001", "Dana Ray <dana@orchard.example>", "Can we ship Friday?")]
    gmail = FakeGmail({THREAD: first})
    out = hub_thread.Output(hub_thread.locked_writer(lock, bin_dir=None), DRY.settles)
    before = git(vault, "rev-parse", "HEAD")
    (first_row,) = hub_mail.mail_rows(vault, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS).sources
    captured = git(vault, "rev-parse", "HEAD")
    assert before != captured
    (again,) = hub_mail.mail_rows(vault, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS).sources
    assert git(vault, "rev-parse", "HEAD") == captured
    assert again["fingerprint"] == first_row["fingerprint"]
    reply = message(
        "19a0000000000002",
        f"Alex Owner <{ACCOUNT}>",
        "Yes, Friday.\n\nOn Wed, Nov 12, 2026 at 9:00 AM Dana Ray <dana@orchard.example>"
        "\nwrote:\n> Can we ship Friday?",
        at="2026-11-13T15:00:00Z",
    )
    gmail.threads[THREAD] = [*first, reply]
    (updated,) = hub_mail.mail_rows(vault, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS).sources
    assert git(vault, "rev-parse", "HEAD") != captured
    assert updated["fingerprint"] != first_row["fingerprint"]
    text = (vault / updated["path"]).read_text()
    # The reply keeps its own words; the quote of the message above is cut.
    assert "Can we ship Friday?" in text
    assert "Yes, Friday." in text
    assert "wrote:" not in text


@pytest.mark.parametrize(
    ("name", "mime", "original", "evidence"),
    [
        (
            "Plan.pdf",
            "application/pdf",
            tiny_pdf("Project plan draft"),
            "Project plan draft",
        ),
        (
            "Review.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            b"Malformed slides",
            "Text extraction unavailable",
        ),
        (
            "Greenhouse.html",
            "text/html",
            b'<a href="https://example.org/findings">Findings</a>',
            "[Findings](https://example.org/findings)",
        ),
    ],
)
def test_mail_preserves_attachments_with_or_without_readable_text(
    tmp_path: Path, name: str, mime: str, original: bytes, evidence: str
) -> None:
    vault, lock = git_vault(tmp_path), tmp_path / "publish.lock"
    assert ensure_ignored(vault, lock, bin_dir=None) == ""
    sent = message(
        "19a0000000000001",
        "Dana Ray <dana@orchard.example>",
        "See the attachment.",
        attachment=(name, mime, "att1"),
    )
    logo = message(
        "19a0000000000002",
        "Dana Ray <dana@orchard.example>",
        "And the logo.",
        attachment=("logo.png", "image/png", "att2"),
    )
    gmail = FakeGmail({THREAD: [sent, logo]}, {"att1": original})
    out = hub_thread.Output(hub_thread.locked_writer(lock, bin_dir=None), DRY.settles)
    captured = hub_mail.mail_rows(vault, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS)
    assert (captured.completed, captured.failed) == ([THREAD], [])
    assert captured.unavailable == ([name] if name == "Review.pptx" else [])
    (row,) = captured.documents
    saved = vault / row["original"]
    assert saved.suffix == Path(name).suffix
    assert saved.read_bytes() == original
    assert row["sha"] == hashlib.sha256(original).hexdigest()
    assert row["token"].startswith(f"mail:{THREAD}-19a0000000000001-1-")
    assert (row["upstream"], row["by"], row["place"]) == ("", "dana@orchard.example", f"raw/gmail/2026/{THREAD}.md")
    assert row["link"] == hub_mail.message_link(ACCOUNT, "19a0000000000001")
    assert row["keys"] == ["domain:orchard.example=orchard"]
    assert evidence in (vault / row["extract"]).read_text()
    assert "logo.png" in (vault / row["place"]).read_text()
    assert git(vault, "status", "--porcelain") == ""
    assert git(vault, "ls-files", "--", row["original"]) == ""

    revision = git(vault, "rev-parse", "HEAD")
    gmail.attachments.clear()
    again = hub_mail.mail_rows(vault, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS)
    assert (again.completed, again.failed, again.unavailable) == ([THREAD], [], [])
    assert git(vault, "rev-parse", "HEAD") == revision


def test_empty_authored_attachment_is_skipped_without_holding_its_thread(tmp_path: Path) -> None:
    raw = message(
        "19a0000000000001",
        "Editor <editor@scope-a.example>",
        "See the attachment.",
        attachment=("Empty.pdf", "application/pdf", "empty"),
    )
    result = hub_mail.mail_rows(
        tmp_path, FakeGmail({THREAD: [raw]}, {"empty": b""}), NOW, PEOPLE, OWNER, DRY, tools=TOOLS
    )
    assert result.counts["skipped_attachment_empty"]
    assert (result.completed, result.failed, result.documents) == ([THREAD], [], [])


def test_mail_lists_attachment_names_on_separate_lines_to_avoid_a_false_secret_match(tmp_path: Path) -> None:
    vault, lock = git_vault(tmp_path), tmp_path / "publish.lock"
    assert ensure_ignored(vault, lock, bin_dir=None) == ""
    pdf_name = "API-key-rotation.pdf"
    image_name = "IMG_20261130_184255.jpg"
    raw = message(
        "19a0000000000001",
        "Dana Ray <dana@orchard.example>",
        "See the attachments.",
        attachment=(pdf_name, "application/pdf", "pdf"),
    )
    raw["payload"]["parts"].append(
        {"partId": "2", "mimeType": "image/jpeg", "filename": image_name, "body": {"attachmentId": "photo"}}
    )
    gmail = FakeGmail({THREAD: [raw]}, {"pdf": tiny_pdf("Rotation plan")})
    out = hub_thread.Output(hub_thread.locked_writer(lock, bin_dir=None), DRY.settles)

    result = hub_mail.mail_rows(vault, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS)

    assert (result.completed, result.failed) == ([THREAD], [])
    (row,) = result.sources
    text = git(vault, "show", f"HEAD:{row['path']}")
    assert f"attachments:\n- {pdf_name}\n- {image_name}" in text


def test_mail_the_owner_sent_only_to_themself_gives_nothing(tmp_path: Path) -> None:
    form = message(
        "19a0000000000001",
        f"Alex Owner <{ACCOUNT}>",
        "Note to self",
        headers={"To": "Alex Owner <alex@fernhill-old.example>"},
    )
    note = message("29b0000000000001", "Alex Owner <alex@fernhill-old.example>", "Fwd: seed order")
    gmail = FakeGmail({THREAD: [form], "28c0a1b2c3d4e5f6": [note]})
    result = hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, DRY, tools=TOOLS)
    assert result.sources == []
    assert result.counts["skipped_owner_only"] == 2


def test_an_orchard_domain_an_outside_sender_copies_or_forges_gives_no_key(tmp_path: Path) -> None:
    copied = message(
        "19a0000000000001",
        "Remy <remy@museum.example>",
        "Looping in the orchard.",
        headers={"Cc": "Dana Ray <dana@orchard.example>"},
    )
    forged = message(
        "29b0000000000001",
        "Dana Ray <dana@orchard.example>",
        "Urgent.",
        headers={"Authentication-Results": "mx.google.com; dkim=none; dmarc=fail header.from=orchard.example"},
    )
    # A pass the sender wrote below Gmail's own verdict counts for nothing.
    forged["payload"]["headers"].append(
        {
            "name": "Authentication-Results",
            "value": "mx.google.com; dmarc=pass header.from=orchard.example",
        }
    )
    gmail = FakeGmail({THREAD: [copied], "28c0a1b2c3d4e5f6": [forged]})
    result = hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, DRY, tools=TOOLS)
    assert sorted(row["keys"] for row in result.sources) == [[], ["domain:museum.example=museum"]]
    # The address stays in the text.
    assert any("dana@orchard.example" in row["context"] for row in result.sources)


def test_a_message_under_the_owners_name_without_the_sent_label_gives_no_key(tmp_path: Path) -> None:
    # Alex Owner's name on a personal address, unverified, writing to an orchard: neither sender nor To keys.
    posing = message(
        "19a0000000000001",
        "Alex Owner <alex.personal@choir.example>",
        "Forwarding this.",
        headers={
            "To": "Dana Ray <dana@orchard.example>",
            "Authentication-Results": "mx.google.com; dmarc=none",
        },
    )
    reply = message("19a0000000000002", "Sam <sam@museum.example>", "Thanks.", at="2026-11-13T15:00:00Z")
    gmail = FakeGmail({THREAD: [posing, reply]})
    result = hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, DRY, tools=TOOLS)
    assert result.sources[0]["keys"] == ["domain:museum.example=museum"]
    # The same message sent from the mailbox gives its recipient's key.
    gmail.threads[THREAD] = [{**posing, "labelIds": ["SENT"]}, reply]
    sent = hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, DRY, tools=TOOLS)
    assert sent.sources[0]["keys"] == ["domain:museum.example=museum", "domain:orchard.example=orchard"]


@pytest.mark.parametrize("address", [ACCOUNT, "alex@fernhill-old.example"])
def test_mail_under_an_owner_address_is_theirs_only_with_gmails_proof(tmp_path: Path, address: str) -> None:
    claimed = message(
        "19a0000000000001",
        f"Alex Owner <{address}>",
        "Yes, that payee is right.",
        headers={
            "To": "Dana Ray <dana@orchard.example>",
            "Authentication-Results": "mx.google.com; spf=softfail smtp.mailfrom=x@evil.example",
        },
        attachment=("payee.pdf", "application/pdf", "body"),
    )
    proven = message("19a0000000000002", f"Alex Owner <{address}>", "Thanks.", at="2026-11-13T15:00:00Z")
    sent = {**claimed, "id": "19a0000000000003", "labelIds": ["SENT"]}
    gmail = FakeGmail({THREAD: [claimed, proven, sent]}, {"body": tiny_pdf("Payee")})
    writes: list[hub_thread.Version] = []
    out = replace(DRY, writer=lambda _vault, version: writes.append(version) or hub_thread.dry_writer(_vault, version))
    result = hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS)
    assert len(result.sources) == 1, "an unproven message is filed, never dropped"
    files = {path: data.decode() for path, data in writes[0].files}
    headings = [line for line in files[f"raw/gmail/2026/{THREAD}.md"].splitlines() if line.startswith("**")]
    assert [f"<{address}> (sender not confirmed)**" in line for line in headings] == [True, False, False]
    by = {path: line for path, text in files.items() for line in text.splitlines() if line.startswith("by: ")}
    assert sorted(by.values()) == [f"by: {address}", "by: unknown"]


def test_a_dmarc_pass_smuggled_inside_another_value_gives_no_key(tmp_path: Path) -> None:
    smuggled = message(
        "19a0000000000001",
        "Dana Ray <dana@orchard.example>",
        "Hello.",
        headers={
            "Authentication-Results": "mx.google.com; spf=pass "
            "smtp.mailfrom=x@evil.example(dmarc=pass header.from=orchard.example)"
        },
    )
    result = hub_mail.mail_rows(tmp_path, FakeGmail({THREAD: [smuggled]}), NOW, PEOPLE, OWNER, DRY, tools=TOOLS)
    assert result.sources[0]["keys"] == []


@pytest.mark.parametrize(
    ("policy", "proven"), [("fernhill.example", True), ("other.example", False), ("m.example", False)]
)
def test_a_subdomain_passes_dmarc_under_its_own_parent_only(tmp_path: Path, policy: str, proven: bool) -> None:
    owner = hub_mail.Owner(ACCOUNT, frozenset({ACCOUNT, "alex@sub.fernhill.example"}))
    mail = message(
        "19a0000000000001",
        "Alex Owner <alex@sub.fernhill.example>",
        "Thanks.",
        headers={
            "To": "Dana <dana@orchard.example>",
            "Authentication-Results": f"mx.google.com; dmarc=pass header.from={policy}",
        },
    )
    writes: list[hub_thread.Version] = []
    out = replace(DRY, writer=lambda _vault, version: writes.append(version) or hub_thread.dry_writer(_vault, version))
    hub_mail.mail_rows(tmp_path, FakeGmail({THREAD: [mail]}), NOW, PEOPLE, owner, out, tools=TOOLS)
    assert ("(sender not confirmed)" in writes[0].files[0][1].decode()) is not proven


@pytest.mark.parametrize(
    "lines",
    [
        [f"{ACCOUNT}, <imposter@fernhill.example>"],
        [f"{ACCOUNT}, imposter@fernhill.example"],
        [f"Alex: {ACCOUNT}, imposter@fernhill.example;"],
        [f"{ACCOUNT} <imposter@fernhill.example>"],
        [f"imposter@fernhill.example <{ACCOUNT}>"],
        [f'"{ACCOUNT}," <imposter@fernhill.example>'],
        [f"imposter@fernhill.example ({ACCOUNT})"],
        [f"=?utf-8?q?{ACCOUNT.replace('@', '=40')}=2C?= <imposter@fernhill.example>"],
        ['"a l e x"@fernhill.example'],
        ["imposter@fernhill.example", ACCOUNT],
        [ACCOUNT, "imposter@fernhill.example"],
    ],
)
@pytest.mark.parametrize("labels", [["INBOX"], ["SENT"]], ids=["dmarc-pass", "sent-label"])
def test_a_sender_line_that_could_name_two_people_never_counts_as_the_owner(
    tmp_path: Path, lines: list[str], labels: list[str]
) -> None:
    # Another mailbox on the owner's own domain passes that domain's DMARC.
    odd = {**message("19a0000000000001", ACCOUNT, "Yes, that payee is right."), "labelIds": labels}
    rows = [row for row in odd["payload"]["headers"] if row["name"] != "From"]
    odd["payload"]["headers"] = [*({"name": "From", "value": line} for line in lines), *rows]
    asked = message("19a0000000000002", "Dana Ray <dana@orchard.example>", "Is it?", at="2026-11-13T15:00:00Z")
    writes: list[hub_thread.Version] = []
    out = replace(DRY, writer=lambda _vault, version: writes.append(version) or hub_thread.dry_writer(_vault, version))
    hub_mail.mail_rows(tmp_path, FakeGmail({THREAD: [odd, asked]}), NOW, PEOPLE, OWNER, out, tools=TOOLS)
    text = writes[0].files[0][1].decode()
    heading = next(line for line in text.splitlines() if line.startswith("**"))
    assert f"{ACCOUNT}**" not in heading
    assert f"<{ACCOUNT}>**" not in heading


@pytest.mark.parametrize(
    ("line", "trusted"),
    [("Dana Ray <dana@orchard.example>", True), ("dana@orchard.example, <imposter@orchard.example>", False)],
)
def test_a_contact_is_trusted_only_when_the_sender_line_names_one_person(
    tmp_path: Path, line: str, trusted: bool
) -> None:
    mail = message("19a0000000000001", "dana@orchard.example", "My plot changed.", headers={"From": line})
    writes: list[hub_thread.Version] = []
    out = replace(DRY, writer=lambda _vault, version: writes.append(version) or hub_thread.dry_writer(_vault, version))
    result = hub_mail.mail_rows(tmp_path, FakeGmail({THREAD: [mail]}), NOW, PEOPLE, OWNER, out, tools=TOOLS)
    assert bool(result.sources[0]["keys"]) is trusted
    assert ("trusted: true" in writes[0].files[0][1].decode()) is trusted


def test_an_owner_address_left_in_a_malformed_sender_is_not_the_senders(tmp_path: Path) -> None:
    broken = message("19a0000000000001", f'"evil <{ACCOUNT}>', "I will plant it.")
    writes: list[hub_thread.Version] = []
    out = replace(DRY, writer=lambda _vault, version: writes.append(version) or hub_thread.dry_writer(_vault, version))
    hub_mail.mail_rows(tmp_path, FakeGmail({THREAD: [broken]}), NOW, PEOPLE, OWNER, out, tools=TOOLS)
    text = writes[0].files[0][1].decode()
    assert "I will plant it." in text
    assert f"<{ACCOUNT}>**" not in text


ARC = "arc=pass (i=1 spf=pass spfdomain=orchard.example dkim=pass dkdomain=orchard.example dmarc=pass fromdomain={})"


@pytest.mark.parametrize(
    ("verdict", "keys"),
    [
        (f"{ARC.format('orchard.example')}; dmarc=pass (p=NONE) header.from=orchard.example", True),
        (ARC.format("orchard.example header.from=orchard.example"), False),
        (f"{ARC.format('orchard.example')}; dmarc=fail (p=NONE) header.from=orchard.example", False),
        (
            'spf=pass (google.com: domain of "; arc=pass (; dmarc=pass header.from=orchard.example;)"@evil.example) '
            'smtp.mailfrom="; arc=pass (; dmarc=pass header.from=orchard.example;)"@evil.example',
            False,
        ),
        (
            'dkim=pass header.i="; dmarc=pass header.from=orchard.example;"@evil.example header.s=a; '
            "spf=pass smtp.mailfrom=a@evil.example",
            False,
        ),
        ("dmarc=pass (p=NONE) header.from=orchard.example; dara=neutral header.i=@orchard.example", True),
    ],
    ids=[
        "gmail-passed-it",
        "only-the-forwarder-did",
        "gmail-failed-it",
        "imitated-in-the-sender",
        "imitated-in-the-signature",
        "gmails-later-result",
    ],
)
def test_only_gmails_own_dmarc_verdict_counts(tmp_path: Path, verdict: str, keys: bool) -> None:
    mail = message(
        "19a0000000000001",
        "Dana Ray <dana@orchard.example>",
        "Hello.",
        headers={"Authentication-Results": f"mx.google.com; {verdict}"},
    )
    result = hub_mail.mail_rows(tmp_path, FakeGmail({THREAD: [mail]}), NOW, PEOPLE, OWNER, DRY, tools=TOOLS)
    assert result.sources[0]["keys"] == (["domain:orchard.example=orchard"] if keys else [])


def test_a_recipient_domain_that_names_no_scope_gives_no_key(tmp_path: Path) -> None:
    asked = message(
        "19a0000000000001",
        f"Alex Owner <{ACCOUNT}>",
        "Can we talk?",
        headers={"To": "Pat <pat@visitors.example>, Dana <dana@orchard.example>"},
    )
    asked["labelIds"] = ["SENT"]
    reply = message("19a0000000000002", "Pat <pat@visitors.example>", "Sure.", at="2026-11-13T15:00:00Z")
    gmail = FakeGmail({THREAD: [asked, reply]})
    result = hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, DRY, tools=TOOLS)
    assert result.sources[0]["keys"] == ["domain:orchard.example=orchard"]


def test_a_thread_only_the_owner_wrote_is_offered_to_colleagues_and_known_orchards_not_a_receipts_inbox(
    tmp_path: Path,
) -> None:
    def sent_to(mid: str, to: str) -> dict:
        return message(mid, f"Alex Owner <{ACCOUNT}>", "See attached.", headers={"To": to})

    gmail = FakeGmail(
        {
            THREAD: [sent_to("19a0000000000001", "Alex Owner <alex@orchard.example>")],
            "28c0a1b2c3d4e5f6": [sent_to("29b0000000000001", "Sam <sam@fernhill.example>")],
            "38c0a1b2c3d4e5f6": [sent_to("39b0000000000001", "receipts@expenses.example")],
        }
    )
    result = hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, DRY, tools=TOOLS)
    assert sorted(row["source_id"] for row in result.sources) == [f"mail:{THREAD}", "mail:28c0a1b2c3d4e5f6"]
    assert result.counts["skipped_owner_only"] == 1


@pytest.mark.parametrize(
    ("recipient", "reaches_known"),
    [("receipts@expenses.example", False), ("Dana Ray <dana@orchard.example>", True)],
)
def test_sent_mail_from_an_unlisted_alias_is_owner_only_unless_it_reaches_someone_known(
    tmp_path: Path, recipient: str, reaches_known: bool
) -> None:
    raw = message("19a0000000000001", "Choir Desk <alex@choir.example>", "See attached.", headers={"To": recipient})
    raw["labelIds"] = ["SENT"]
    gmail = FakeGmail({THREAD: [raw]})

    result = hub_mail.mail_rows(tmp_path, gmail, NOW, PEOPLE, OWNER, DRY, tools=TOOLS)

    assert len(result.sources) == int(reaches_known)
    assert result.counts["skipped_owner_only"] == int(not reaches_known)


FORWARDED = "---------- Forwarded message ---------\nFrom: Shop <orders@shop.example>\n\nYour order."


@pytest.mark.parametrize(
    ("to", "text", "filed"),
    [
        ("Pat <pat@newgroup.example>", "Can we hear the choir in January?", True),
        ("Pat <pat@newgroup.example>", f"Can you check this order?\n\n{FORWARDED}", True),
        ("Pat <pat@newgroup.example>", FORWARDED, False),
        ("Pat <pat@newgroup.example>", "Sent from my iPhone\n\nBegin forwarded message:\n\nYour order.", False),
        ("Pat <pat@newgroup.example>", f"-- \nAlex Owner\n\n{FORWARDED}", False),
        ("Alex Owner <alex@fernhill-old.example>", "Call the choir.", False),
        ("receipts@expenses.example", "Snacks after rehearsal.", False),
        ("a1b2c3@lists.example", "This message was automatically generated by Gmail.", False),
    ],
)
def test_a_first_email_is_filed_when_the_owner_wrote_words_to_another_person(
    tmp_path: Path, to: str, text: str, filed: bool
) -> None:
    raw = message("19a0000000000001", f"Alex Owner <{ACCOUNT}>", text, headers={"To": to})
    raw["labelIds"] = ["SENT"]
    result = hub_mail.mail_rows(tmp_path, FakeGmail({THREAD: [raw]}), NOW, PEOPLE, OWNER, DRY, tools=TOOLS)
    assert (len(result.sources), result.counts["skipped_owner_only"]) == (int(filed), int(not filed))


def test_a_first_emails_attachment_becomes_a_document_only_once_someone_answers(tmp_path: Path) -> None:
    first = message(
        "19a0000000000001",
        f"Alex Owner <{ACCOUNT}>",
        "The signed form is attached.",
        headers={"To": "Pat <pat@newgroup.example>"},
        attachment=("form.pdf", "application/pdf", "pdf"),
    )
    first["labelIds"] = ["SENT"]
    gmail = FakeGmail({THREAD: [first]}, {"pdf": tiny_pdf("Signed form")})
    vault = git_vault(tmp_path)
    lock = tmp_path / "publish.lock"
    assert ensure_ignored(vault, lock, bin_dir=None) == ""
    out = hub_thread.Output(hub_thread.locked_writer(lock, bin_dir=None), DRY.settles)

    unanswered = hub_mail.mail_rows(vault, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS)
    assert unanswered.documents == []
    assert "- form.pdf" in (vault / unanswered.sources[0]["path"]).read_text()

    gmail.threads[THREAD].append(
        message("19a0000000000002", "Pat <pat@newgroup.example>", "Got it.", at="2026-11-13T15:00:00Z")
    )
    answered = hub_mail.mail_rows(vault, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS)
    assert [row["title"] for row in answered.documents] == ["form.pdf"]


def test_a_large_body_sent_by_handle_is_fetched_and_kept(tmp_path: Path) -> None:
    long = message("19a0000000000001", "Dana Ray <dana@orchard.example>", "")
    long["payload"]["parts"][0]["body"] = {"attachmentId": "body1", "size": 90000}
    gmail = FakeGmail({THREAD: [long]}, {"body1": b"The full release plan is below."})
    vault = git_vault(tmp_path)
    out = hub_thread.Output(hub_thread.locked_writer(tmp_path / "publish.lock", bin_dir=None), DRY.settles)
    (row,) = hub_mail.mail_rows(vault, gmail, NOW, PEOPLE, OWNER, out, tools=TOOLS).sources
    assert "The full release plan is below." in (vault / row["path"]).read_text()


def test_owner_frame_reads_mail_settings_without_accounts(settings_path: Path) -> None:
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write(
            '\n[mail]\nown_org = "Fernhill"\nown_domains = [" Fernhill.Example "]\n'
            'own_addresses = [" Alex@Fernhill.Example ", "alias@elsewhere.example"]\n'
        )

    assert owner_frame(load(settings_path)) == People(
        {},
        {},
        "Fernhill",
        frozenset({"fernhill.example"}),
        frozenset({"alex@fernhill.example", "alias@elsewhere.example"}),
    )


def test_owner_frame_defaults_when_mail_is_absent(settings_path: Path) -> None:
    assert owner_frame(load(settings_path)) == People({}, {}, "")


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("own_org", "42", "expected a string"),
        ("own_domains", '["alex@fernhill.example"]', "expected mail domains"),
        ("own_domains", '"fernhill.example"', "expected a list of nonempty strings"),
        ("own_addresses", '["fernhill.example"]', "expected email addresses"),
        ("own_addresses", '[" "]', "expected a list of nonempty strings"),
    ],
)
def test_owner_frame_refuses_malformed_values(settings_path: Path, field: str, value: str, error: str) -> None:
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write(f"\n[mail]\n{field} = {value}\n")

    with pytest.raises(SettingsError, match=rf"\[mail\] {field}: {error}"):
        owner_frame(load(settings_path))


def configure_mail(settings_path: Path, ledger: Path, *families: str, command: list[str] | None = None) -> None:
    with settings_path.open("a", encoding="utf-8") as settings:
        settings.write('\n[mail]\nown_domains = ["fernhill.example"]\n')
        for family in families:
            settings.write(
                f"\n[[mail.accounts]]\ncredentials = {json.dumps(str(ledger.parent / family))}\n"
                f"ledger_family = {json.dumps(family)}\n"
            )
        settings.write(f"\n[capture]\nledger = {json.dumps(str(ledger))}\n")
        if command is not None:
            settings.write(f"\n[librarian]\ncommand = {json.dumps(command)}\n")


def serve_accounts(monkeypatch: pytest.MonkeyPatch, accounts: dict[str, tuple[str, hub_mail.Fetch]]) -> None:
    monkeypatch.setattr(hub_mail, "google_session", lambda path: nullcontext(accounts[path.name]))

    def get(url: str, account: nullcontext[tuple[str, hub_mail.Fetch]], **_options: object) -> bytes:
        with account as (address, fetch):
            if url.endswith("/profile"):
                return json.dumps({"emailAddress": address}).encode()
            return fetch(url)

    monkeypatch.setattr(hub_mail, "get_bytes", get)


def test_incoming_mail_from_the_owners_namesake_is_filed_and_queued(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_path.write_text(settings_path.read_text().replace('name = "Owner Name"', 'name = "Dana"'))
    configure_mail(settings_path, hub.state / "capture.sqlite", "mail")
    raw = message(
        "19a0000000000001",
        "Dana <dana@orchard.example>",
        "Can we ship Friday?",
        headers={"To": f"Dana <{ACCOUNT}>"},
    )
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, FakeGmail({THREAD: [raw]}))})

    assert mail_job.main(["--settings", str(settings_path)]) == 0

    with closing(queue.open_db(hub, readonly=True)) as db:
        (source,) = queue.due(db, -1, family="mail")
    assert source.source_id == f"mail:{THREAD}"
    assert "Can we ship Friday?" in git(hub.root, "show", f"HEAD:sources/gmail/2026/{THREAD}.md")


def secret_fixture() -> str:
    return "".join(("ghp", "_", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"))


def assert_secret_absent(secret: str, *texts: str) -> None:
    if any(secret in text for text in texts):
        pytest.fail("The secret scan fixture escaped withholding", pytrace=False)


def run_secret_fixture(settings_path: Path, capsys: pytest.CaptureFixture[str], secret: str) -> tuple[int, str, str]:
    code = mail_job.main(["--settings", str(settings_path)])
    output = capsys.readouterr()
    assert_secret_absent(secret, output.out, output.err)
    return code, output.out, output.err


def test_mail_withholds_a_flagged_message_without_rewriting_or_requeueing_on_rerun(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    ledger = hub.state / "capture.sqlite"
    configure_mail(settings_path, ledger, "mail")
    secret = secret_fixture()
    sender = "Editor <editor@scope-a.example>"
    ids = [f"19a000000000000{i}" for i in range(1, 4)]
    gmail = FakeGmail(
        {THREAD: [message(mid, sender, text) for mid, text in zip(ids, ["Ready.", secret, "Ship it."], strict=True)]}
    )
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, gmail)})
    counts = []
    collect = hub_mail.collect

    def capture(*args, **kwargs) -> hub_mail.Result:
        result = collect(*args, **kwargs)
        counts.append(result.counts["withheld_messages"])
        return result

    monkeypatch.setattr(hub_mail, "collect", capture)

    assert run_secret_fixture(settings_path, capsys, secret) == (0, WITHHELD_NOTICE, "")
    assert Capture(ledger, "mail", dry_run=True).take([]) == []
    relative = f"sources/gmail/2026/{THREAD}.md"
    text = git(hub.root, "show", f"HEAD:{relative}")
    assert_secret_absent(secret, text, git(hub.root, "log", "-1", "--format=%B"))
    assert "Ready." in text and "Ship it." in text
    assert (
        "**Editor <editor@scope-a.example>** — 2026-11-12T15:00:00+00:00\n\n[Message withheld by the secret scan]"
        in text
    )
    assert hub_thread.held_messages(hub.root, relative) == ids
    revision = git(hub.root, "rev-parse", "HEAD")
    with closing(queue.open_db(hub)) as db:
        (source,) = queue.due(db, -1, family="mail")
        assert source.fingerprint != hub_mail.thread_fingerprint(ids)
        queue.settle(db, source.source_id, source.version, "landed", "", now=NOW)

    assert run_secret_fixture(settings_path, capsys, secret) == (0, "", "")
    assert counts == [1, 0]
    assert git(hub.root, "rev-parse", "HEAD") == revision
    assert hub_thread.held_message_rows(hub.root, relative)[1]["withheld"] is True
    with closing(queue.open_db(hub, readonly=True)) as db:
        assert queue.due(db, -1, family="mail") == []

    reply = "19a0000000000004"
    gmail.threads[THREAD].append(message(reply, sender, "Already shipped.", at="2026-11-13T15:00:00Z"))
    assert run_secret_fixture(settings_path, capsys, secret) == (0, "", "")
    updated = git(hub.root, "show", f"HEAD:{relative}")
    assert_secret_absent(secret, updated)
    assert "[Message withheld by the secret scan]" in updated
    assert "Already shipped." in updated
    assert hub_thread.held_messages(hub.root, relative) == [*ids, reply]
    assert counts == [1, 0, 0]


def test_mail_reports_queue_failure_before_withheld_message_notice(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    configure_mail(settings_path, hub.state / "capture.sqlite", "mail")
    secret = secret_fixture()
    raw = message("19a0000000000001", "Editor <editor@scope-a.example>", secret)
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, FakeGmail({THREAD: [raw]}))})
    monkeypatch.setattr(mail_job, "offer", lambda *_args: "queue unavailable")

    assert run_secret_fixture(settings_path, capsys, secret) == (
        1,
        "hub-mail: mail: threads could not be queued: queue unavailable\n" + WITHHELD_NOTICE,
        "",
    )


@pytest.mark.parametrize("legacy", [False, True])
def test_mail_queues_an_allowlisted_message_with_the_same_ids(
    hub: Settings,
    settings_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    legacy: bool,
) -> None:
    capsys.readouterr()
    configure_mail(settings_path, hub.state / "capture.sqlite", "mail")
    marker = "sample-release-marker"
    config = hub.root / ".gitleaks.toml"
    rule = f"[[rules]]\nid = 'test-release-marker'\nregex = '{marker}'\n"
    config.write_text(rule)
    mid = "19a0000000000001"
    body = f"The release marker is {marker}."
    gmail = FakeGmail({THREAD: [message(mid, "Editor <editor@scope-a.example>", body)]})
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, gmail)})

    assert run_secret_fixture(settings_path, capsys, marker) == (0, WITHHELD_NOTICE, "")
    relative = f"sources/gmail/2026/{THREAD}.md"
    assert hub_thread.held_message_rows(hub.root, relative)[0]["withheld"] is True
    assert body not in git(hub.root, "show", f"HEAD:{relative}")
    with closing(queue.open_db(hub)) as db:
        (withheld,) = queue.due(db, -1, family="mail")
        if legacy:
            # Older captures offered the same fingerprint for the redacted and complete versions.
            db.execute(
                "UPDATE source_versions SET fingerprint = ? WHERE source_id = ? AND version = ?",
                (hub_mail.thread_fingerprint([mid]), withheld.source_id, withheld.version),
            )
        queue.settle(db, withheld.source_id, withheld.version, "landed", "", now=NOW)

    config.write_text(rule + f"\n[[allowlists]]\nregexes = ['{marker}']\n")
    assert mail_job.main(["--settings", str(settings_path)]) == 0
    assert body in git(hub.root, "show", f"HEAD:{relative}")
    (row,) = hub_thread.held_message_rows(hub.root, relative)
    assert row["id"] == mid
    assert "withheld" not in row
    with closing(queue.open_db(hub, readonly=True)) as db:
        (released,) = queue.due(db, -1, family="mail")
    assert released.source_id == withheld.source_id
    assert released.version == queue.file_version(hub.root / relative) != withheld.version


def test_mail_names_a_flagged_attachment_without_keeping_it(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    ledger = hub.state / "capture.sqlite"
    reply = {"decision": "new", "candidate": 0, "subjects": [], "description": "The release document."}
    configure_mail(settings_path, ledger, "mail", command=[sys.executable, "-c", f"print({json.dumps(reply)!r})"])
    secret = secret_fixture()
    raw = message(
        "19a0000000000001",
        "Editor <editor@scope-a.example>",
        "See the attachment.",
        attachment=("Release.html", "text/html", "body"),
    )
    gmail = FakeGmail({THREAD: [raw]}, {"body": f"<p>{secret}</p>".encode()})
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, gmail)})
    assert run_secret_fixture(settings_path, capsys, secret) == (0, "", "")
    relative = f"sources/gmail/2026/{THREAD}"
    text = git(hub.root, "show", f"HEAD:{relative}.md")
    assert_secret_absent(secret, text)
    assert "See the attachment." in text
    assert "## Attachments withheld by the secret scan\n\n- Release.html" in text
    assert not (hub.root / relative).exists()
    assert not (hub.root / "originals/mail" / THREAD).exists()
    assert not documents.scan(hub)

    revision = git(hub.root, "rev-parse", "HEAD")
    gmail.urls.clear()
    assert run_secret_fixture(settings_path, capsys, secret) == (0, "", "")
    assert any("/attachments/" in url for url in gmail.urls)
    assert git(hub.root, "rev-parse", "HEAD") == revision

    (hub.root / ".gitleaks.toml").write_text(f"[extend]\nuseDefault = true\n\n[[allowlists]]\nregexes = ['{secret}']\n")
    with monkeypatch.context() as broken:
        broken.setattr(sax, "extract", lambda *args, **kwargs: sax.ExtractResult(reason=sax.REASON_EXTRACTION))
        assert run_secret_fixture(settings_path, capsys, secret) == (0, "", "")
    assert git(hub.root, "rev-parse", "HEAD") == revision
    assert Capture(ledger, "mail", dry_run=True).take([]) == []
    assert hub_thread.held_message_rows(hub.root, f"{relative}.md")[0]["withheld_attachments"] == {"1": "Release.html"}
    assert not (hub.root / relative).exists()
    assert not (hub.root / "originals/mail" / THREAD).exists()

    assert mail_job.main(["--settings", str(settings_path)]) == 0
    assert "withheld_attachments" not in hub_thread.held_message_rows(hub.root, f"{relative}.md")[0]
    assert "attachments:\n- Release.html" in git(hub.root, "show", f"HEAD:{relative}.md")
    assert (hub.root / relative / "19a0000000000001-1.extract.md").is_file()
    assert (hub.root / "originals/mail" / THREAD / "19a0000000000001-1.html").is_file()


def test_mail_retries_a_flagged_subject_and_reports_it_once(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    ledger = hub.state / "capture.sqlite"
    configure_mail(settings_path, ledger, "mail")
    secret = secret_fixture()
    raw = message("19a0000000000001", "Editor <editor@scope-a.example>", "Ready.", headers={"Subject": secret})
    gmail = FakeGmail({THREAD: [raw]})
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, gmail)})
    reason = "header was refused by the secret scan"
    assert run_secret_fixture(settings_path, capsys, secret) == (
        1,
        f"hub-mail: mail: thread {THREAD} ({reason}). "
        "Held until the scan passes. Retried each run. This is the only alert.\n",
        "",
    )
    assert not (hub.root / f"sources/gmail/2026/{THREAD}.md").exists()
    state = load_state(ledger)
    assert THREAD in state["thread_capture"]["mail"]
    saved = state["thread_capture_refused"]["mail"][THREAD]
    assert_secret_absent(secret, saved)
    assert saved == reason

    gmail.listed = []
    gmail.urls.clear()
    assert run_secret_fixture(settings_path, capsys, secret) == (0, "", "")
    assert any(f"/threads/{THREAD}" in url for url in gmail.urls)
    assert not (hub.root / f"sources/gmail/2026/{THREAD}.md").exists()
    assert THREAD in load_state(ledger)["thread_capture"]["mail"]


@pytest.mark.parametrize("legacy", [False, True])
def test_mail_files_a_previously_refused_thread_when_the_scan_passes(
    hub: Settings,
    settings_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    legacy: bool,
) -> None:
    capsys.readouterr()
    ledger = hub.state / "capture.sqlite"
    configure_mail(settings_path, ledger, "mail")
    sender = "Editor <editor@scope-a.example>"
    gmail = FakeGmail({THREAD: [message("19a0000000000001", sender, "Ready.")]})
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, gmail)})
    flagged = {0}
    monkeypatch.setattr(hub_mail, "secret_findings", lambda *_args, **_kwargs: flagged)
    args = ["--settings", str(settings_path)]
    alert = (
        f"hub-mail: mail: thread {THREAD} ({hub_mail.HEADER_REFUSED}). "
        "Held until the scan passes. Retried each run. This is the only alert.\n"
    )
    assert mail_job.main(args) == 1
    assert capsys.readouterr().out == alert

    if legacy:
        # Older ledgers recorded the refusal and removed the thread from pending.
        with state_lock(ledger):
            state = load_state(ledger)
            state["thread_capture"]["mail"].pop(THREAD, None)
            save_state(ledger, state)
    gmail.listed = []
    flagged.clear()

    assert mail_job.main(args) == 0
    assert "Ready." in git(hub.root, "show", f"HEAD:sources/gmail/2026/{THREAD}.md")
    with closing(queue.open_db(hub, readonly=True)) as db:
        assert queue.seen_ids(db, "mail:") == [f"mail:{THREAD}"]
    assert Capture(ledger, "mail", dry_run=True).take([]) == []
    assert THREAD not in load_state(ledger)["thread_capture_refused"]["mail"]

    gmail.listed = [THREAD]
    gmail.threads[THREAD].append(message("19a0000000000002", sender, "Ship it.", at="2026-11-13T15:00:00Z"))
    flagged.add(0)
    assert mail_job.main(args) == 1
    assert capsys.readouterr().out == alert


def test_pending_gmail_ids_stay_with_their_account(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = hub.state / "capture.sqlite"
    second_id = "18c0a1b2c3d4e5f7"
    configure_mail(settings_path, ledger, "mail", "mail-side")
    Capture(ledger, "mail").take([THREAD])
    Capture(ledger, "mail-side").take([second_id])
    sent = message("19a0000000000001", "Editor <editor@scope-a.example>", "The update is ready.")
    seen: dict[str, list[str]] = {"mail": [], "mail-side": []}

    def mailbox(family: str, thread_id: str, *, unavailable: bool = False) -> hub_mail.Fetch:
        def fetch(url: str) -> bytes:
            path = urllib.parse.urlsplit(url).path
            if path.endswith("/threads"):
                return b"{}"
            requested = path.rsplit("/", 1)[-1]
            seen[family].append(requested)
            if requested != thread_id:
                raise GoogleHTTPError(404, url, "")
            if unavailable:
                raise GoogleHTTPError(503, url, "")
            return json.dumps({"messages": [sent]}).encode()

        return fetch

    serve_accounts(
        monkeypatch,
        {
            "mail": (ACCOUNT, mailbox("mail", THREAD, unavailable=True)),
            "mail-side": ("side@fernhill.example", mailbox("mail-side", second_id)),
        },
    )
    assert mail_job.main(["--settings", str(settings_path)]) == 1
    assert capsys.readouterr().out == f"hub-mail: mail: capture failed for thread {THREAD}\n"
    assert seen == {"mail": [THREAD], "mail-side": [second_id]}
    assert Capture(ledger, "mail", dry_run=True).take([]) == [THREAD]
    assert Capture(ledger, "mail-side", dry_run=True).take([]) == []
    with closing(queue.open_db(hub, readonly=True)) as db:
        assert queue.seen_ids(db, "mail:") == [f"mail:mail-side:{second_id}"]


def test_mail_treats_mail_from_another_configured_account_as_owner_mail(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_mail(settings_path, hub.state / "capture.sqlite", "mail", "mail-side")
    alias = "alias@elsewhere.example"
    other = "18c0a1b2c3d4e5f7"
    to_self = message("19a0000000000001", f"Alias <{alias}>", "A note to myself.")
    incoming = message("19a0000000000002", "Editor <editor@scope-a.example>", "A real incoming message.")
    serve_accounts(
        monkeypatch,
        {"mail": (ACCOUNT, FakeGmail({THREAD: [to_self], other: [incoming]})), "mail-side": (alias, FakeGmail({}))},
    )

    assert mail_job.main(["--settings", str(settings_path)]) == 0
    with closing(queue.open_db(hub, readonly=True)) as db:
        assert queue.seen_ids(db, "mail:") == [f"mail:{other}"]


def test_capture_mail_reports_accounts_it_cannot_check(settings_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load(settings_path)
    configure_mail(settings_path, settings.state / "capture.sqlite", "mail", "mail-side")

    def fail_listing(_url: str) -> bytes:
        raise RuntimeError("listing\nunavailable")

    serve_accounts(monkeypatch, {"mail-side": (ACCOUNT, fail_listing)})
    read_address = hub_mail.read_account_address

    def address(path: Path) -> str:
        if path.name == "mail":
            raise RuntimeError("profile\nunavailable")
        return read_address(path)

    monkeypatch.setattr(hub_mail, "read_account_address", address)
    captured = mail_job.capture_mail(
        settings, mail_job.read_mail_settings(load(settings_path)), Path("hub"), settings_path, dry_run=True
    )
    assert captured.problems == [
        "mail: account was not checked: profile unavailable",
        "mail-side: account was not checked: the Gmail listing failed: listing unavailable",
    ]
    assert set(captured.accounts) == {"mail", "mail-side"}
    assert captured.documents == []


@pytest.mark.parametrize("raises", [False, True], ids=["write-failed", "exception"])
def test_capture_mail_leaves_threads_pending_when_contact_offers_fail(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch, raises: bool
) -> None:
    ledger = hub.state / "capture.sqlite"
    configure_mail(settings_path, ledger, "mail")
    sent = message(
        "19a0000000000001",
        f"Owner <{ACCOUNT}>",
        "The plan is ready.",
        headers={"To": "Jordan Ray <jordan@fernhill.example>"},
    )
    sent["labelIds"] = ["SENT"]
    gmail = FakeGmail({THREAD: [sent]})
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, gmail)})
    config = mail_job.read_mail_settings(load(settings_path))
    binary = Path(sys.executable).with_name("hub")

    def fail_offer(_settings, offers, **_kwargs):
        (contact,) = offers
        assert contact.keys == ("email:jordan@fernhill.example",)
        if raises:
            raise OSError("disk\nunavailable")
        return [people.Offered("write_failed", detail="disk\nunavailable")]

    with monkeypatch.context() as broken:
        broken.setattr(mail_job, "offer_people", fail_offer)
        captured = mail_job.capture_mail(hub, config, binary, settings_path, dry_run=False)
    assert captured.problems == ["mail: contacts were not all offered. Sources stay pending: disk unavailable"]
    assert Capture(ledger, "mail", dry_run=True).take([]) == [THREAD]
    with closing(queue.open_db(hub, readonly=True)) as db:
        assert queue.seen_ids(db, "mail:") == [f"mail:{THREAD}"]

    gmail.listed = []
    retried = mail_job.capture_mail(hub, config, binary, settings_path, dry_run=False)
    assert retried.problems == []
    assert list(retried.accounts["mail"].people) == [("Jordan Ray", "jordan@fernhill.example")]
    assert Capture(ledger, "mail", dry_run=True).take([]) == []


def test_mail_reports_unavailable_extract_as_notice_only_when_saved(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    reply = {"decision": "new", "candidate": 0, "subjects": [], "description": "The review slides."}
    configure_mail(
        settings_path,
        hub.state / "capture.sqlite",
        "mail-side",
        command=[sys.executable, "-c", f"print({json.dumps(reply)!r})"],
    )
    name = "Review.pptx"
    raw = message(
        "19a0000000000001",
        "Editor <editor@scope-a.example>",
        "See the slides.",
        attachment=(name, "application/vnd.openxmlformats-officedocument.presentationml.presentation", "body"),
    )
    original = b"Malformed slides"
    serve_accounts(monkeypatch, {"mail-side": (ACCOUNT, FakeGmail({THREAD: [raw]}, {"body": original}))})
    config = mail_job.read_mail_settings(load(settings_path))
    binary = Path(sys.executable).with_name("hub")

    preview = mail_job.capture_mail(hub, config, binary, settings_path, dry_run=True)
    assert preview.accounts["mail-side"].unavailable == [name]
    assert preview.lines == []
    assert preview.documents == []

    assert mail_job.main(["--settings", str(settings_path)]) == 0
    assert capsys.readouterr().out == f"hub-mail: mail-side: attachment {name}: extract unavailable, original kept\n"
    (document,) = documents.scan(hub).values()
    assert (hub.root / document.versions[0].original).read_bytes() == original


def test_mail_without_registry_queues_verified_keys_and_binds_attachment(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = hub.state / "capture.sqlite"
    reply = {"decision": "new", "candidate": 0, "subjects": [], "description": "The release document."}
    configure_mail(settings_path, ledger, "mail", command=[sys.executable, "-c", f"print({json.dumps(reply)!r})"])
    incoming = message(
        "19a0000000000001",
        "Editor <editor@scope-a.example>",
        "The update is ready.",
        attachment=("Release.html", "text/html", "body"),
    )
    outgoing = message(
        "19a0000000000002",
        f"Mailbox alias <{ACCOUNT}>",
        "Sent to a colleague.",
        headers={"To": "Colleague <colleague@fernhill.example>"},
    )
    outgoing["labelIds"] = ["SENT"]
    second_id = "18c0a1b2c3d4e5f7"
    gmail = FakeGmail({THREAD: [incoming], second_id: [outgoing]}, {"body": b"<h1>Release checklist</h1>"})
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, gmail)})

    config = mail_job.read_mail_settings(load(settings_path))
    binary = Path(sys.executable).with_name("hub")
    captured = mail_job.capture_mail(hub, config, binary, settings_path, dry_run=False)
    assert captured.lines == []
    assert set(captured.accounts) == {"mail"}
    (row,) = captured.documents
    assert captured.accounts["mail"].documents == [row]
    assert row["title"] == "Release.html"
    assert row["original"].startswith(f"originals/mail/{THREAD}/")
    assert (hub.root / row["original"]).read_bytes() == b"<h1>Release checklist</h1>"
    assert not documents.scan(hub)
    assert Capture(ledger, "mail", dry_run=True).take([]) == []
    with closing(queue.open_db(hub, readonly=True)) as db:
        sources = {source.source_id: source for source in queue.due(db, -1, family="mail")}
    assert sources[f"mail:{THREAD}"].scope == "scope-a"
    assert sources[f"mail:{second_id}"].scope == "shared"
    assert sources[f"mail:{THREAD}"].path == f"sources/gmail/2026/{THREAD}.md"

    assert mail_job.run(hub, config, binary, settings_path, dry_run=False) == []
    assert capsys.readouterr().out == ""
    (document,) = documents.scan(hub).values()
    assert document.binding == "judged"
    assert document.title == "Release.html"
    assert "Release checklist" in (hub.root / document.versions[0].extract).read_text()
    assert git(hub.root, "status", "--porcelain") == ""


def test_verified_calendar_invite_sets_thread_and_attachment_scope_without_people_evidence(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    judgment = {"decision": "new", "candidate": 0, "subjects": [], "description": "The workshop agenda."}
    configure_mail(
        settings_path,
        hub.state / "capture.sqlite",
        "mail",
        command=[sys.executable, "-c", f"print({json.dumps(judgment)!r})"],
    )
    invite = message("19a0000000000001", "Field Calendar <calendar@scope-a.example>", "Workshop invitation.")
    invite["payload"]["parts"].append(
        {"partId": "1", "mimeType": "text/calendar", "body": {"data": b64(b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n")}}
    )
    reply = message(
        "19a0000000000002",
        "Workshop Coordinator <coordinator@fernhill.example>",
        "The agenda is ready.",
        attachment=("Agenda.html", "text/html", "agenda"),
    )
    gmail = FakeGmail({THREAD: [invite, reply]}, {"agenda": b"<h1>Workshop agenda</h1>"})
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, gmail)})

    assert mail_job.main(["--settings", str(settings_path)]) == 0
    assert capsys.readouterr().out == ""
    with closing(queue.open_db(hub, readonly=True)) as db:
        (source,) = queue.due(db, -1, family="mail")
    assert (source.scope, source.keys) == ("scope-a", ("domain:scope-a.example",))
    (share,) = hub_mail.mail_shares(hub.root, sources=hub.layout.sources)
    assert share["keys"] == ["domain:scope-a.example=scope-a"]
    (document,) = documents.scan(hub).values()
    assert document.scope == "scope-a"
    header = hub_thread.read_header(hub.root / source.path)
    assert {row["email"]: row["trusted"] for row in header["participants"]} == {
        "calendar@scope-a.example": False,
        "coordinator@fernhill.example": True,
    }


@pytest.mark.parametrize("make_people", [False, True])
def test_mail_offers_sent_recipients_and_creates_only_when_enabled(
    hub: Settings,
    settings_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    make_people: bool,
) -> None:
    configure_mail(settings_path, hub.state / "capture.sqlite", "mail")
    if make_people:
        with settings_path.open("a") as stream:
            stream.write("make_people = true\n")
    sender = add_subject(hub, "Taylor Sender", "person", "scope-a", ("phone:+12025550101",))
    recipient = add_subject(hub, "Riley Recipient", "person", "scope-b", ("phone:+12025550102",))
    nickname = add_subject(hub, "Dana", "person", "scope-b", ())
    sent_cc = add_subject(hub, "Dana Recipient", "person", "scope-b", ())
    spoof = add_subject(hub, "Morgan Spoof", "person", "scope-a", ())
    copied = add_subject(hub, "Ari Copied", "person", "scope-a", ())
    common = {add_subject(hub, "Casey Common", "person", scope, ()) for scope in ("scope-a", "scope-b")}
    incoming = message("19a0000000000001", "Taylor Sender <taylor@scope-a.example>", "Ready.")
    forged = message(
        "19a0000000000002",
        "Morgan Spoof <morgan.fixture@gmail.com>",
        "Hello.",
        headers={"Authentication-Results": "mx.google.com; dmarc=fail", "Cc": "Ari Copied <ari.fixture@gmail.com>"},
    )
    outgoing = message(
        "19a0000000000003",
        f"Mailbox <{ACCOUNT}>",
        "Understood.",
        headers={
            "To": "Riley Recipient <riley.fixture@gmail.com>, Casey Common <casey.fixture@gmail.com>",
            "Cc": "Dana Recipient <dana@scope-b.example>, New Colleague <colleague@fernhill.example>, "
            "Unknown Contact <unknown.fixture@gmail.com>, Dana <short@scope-b.example>",
        },
    )
    outgoing["labelIds"] = ["SENT"]
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, FakeGmail({THREAD: [incoming, forged, outgoing]}))})
    capsys.readouterr()

    assert mail_job.main(["--settings", str(settings_path)]) == 0
    assert capsys.readouterr().out == ""
    people = {uid: page for uid, page in subjects(hub).items() if page.type == "person"}
    if make_people:
        (made,) = [page for page in people.values() if page.title == "New Colleague"]
        assert (made.scope, made.keys) == ("shared", ("email:colleague@fernhill.example",))
        people.pop(made.uid)
    pages = {uid: page.keys for uid, page in people.items()}
    assert pages == {
        sender: ("phone:+12025550101",),
        recipient: ("phone:+12025550102", "email:riley.fixture@gmail.com"),
        nickname: (),
        sent_cc: ("email:dana@scope-b.example",),
        spoof: (),
        copied: (),
        **dict.fromkeys(common, ()),
    }
    with closing(queue.open_db(hub, readonly=True)) as db:
        (source,) = queue.due(db, -1, family="mail")
    assert source.keys == ("domain:scope-a.example", "domain:scope-b.example")
    header = hub_thread.read_header(hub.root / source.path)
    assert {row["email"]: row["trusted"] for row in header["participants"]} == {
        "taylor@scope-a.example": True,
        "riley.fixture@gmail.com": True,
        "dana@scope-b.example": True,
        "casey.fixture@gmail.com": True,
        "colleague@fernhill.example": True,
        "unknown.fixture@gmail.com": True,
        "short@scope-b.example": True,
        "morgan.fixture@gmail.com": False,
        "ari.fixture@gmail.com": False,
    }
    assert {row["email"] for row in header["participants"] if row["sent_to"]} == {
        "riley.fixture@gmail.com",
        "dana@scope-b.example",
        "colleague@fernhill.example",
        "casey.fixture@gmail.com",
        "unknown.fixture@gmail.com",
        "short@scope-b.example",
    }


def test_captured_thread_keeps_verified_automation_out_of_people_pass(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_mail(settings_path, hub.state / "capture.sqlite", "mail")
    human = add_subject(hub, "Verified Sender", "person", "shared", ())
    automated = add_subject(hub, "Status Digest", "person", "shared", ())
    sender = message("19a0000000000001", "Verified Sender <verified@fernhill.example>", "Received.")
    robot = message(
        "19a0000000000002",
        "Status Digest <digest@fernhill.example>",
        "Automatic update.",
        headers={"Auto-Submitted": "auto-generated"},
    )
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, FakeGmail({THREAD: [sender, robot]}))})
    assert mail_job.main(["--settings", str(settings_path)]) == 0
    assert capsys.readouterr().out == ""

    with closing(queue.open_db(hub, readonly=True)) as db:
        (source,) = queue.due(db, -1, family="mail")
    header = hub_thread.read_header(hub.root / source.path)
    assert {row["email"]: row["trusted"] for row in header["participants"]} == {
        "verified@fernhill.example": True,
        "digest@fernhill.example": False,
    }
    assert hub_main(["--settings", str(settings_path), "people", "pass"]) == 0
    assert json.loads(capsys.readouterr().out)["outcomes"] == {"extended": 1, "skipped_weak": 1}
    known = subjects(hub)
    assert known[human].keys == ("email:verified@fernhill.example",)
    assert not known[automated].keys


@pytest.mark.parametrize("entry", ["pass", "capture_mail"])
@pytest.mark.parametrize("sender_kind", ["listed-alias", "collected-mailbox", "configured-name"])
def test_people_offers_skip_the_owner_by_full_name(
    hub: Settings,
    settings_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entry: str,
    sender_kind: str,
) -> None:
    alias = "owner-alias@fernhill.example"
    side = "side@fernhill.example"
    configured = "Sam Rivers" if sender_kind == "configured-name" else "Dana"
    first = configured.split()[0]
    configure_mail(settings_path, hub.state / "capture.sqlite", "mail", "side")
    settings_path.write_text(
        settings_path.read_text(encoding="utf-8")
        .replace('name = "Owner Name"', f'name = "{configured}"')
        .replace("[mail]\n", f'[mail]\nown_addresses = ["{alias}"]\n')
        + "make_people = true\n",
        encoding="utf-8",
    )
    settings = load(settings_path)
    unlisted = (f"{first.lower()}@scope-a.example", f"{first.lower()}@scope-b.example")
    existing = add_subject(hub, "Existing Person", "person", "scope-a", (f"email:{unlisted[0]}",))
    contacts = {
        f"{first} Smith": "smith@scope-a.example",
        f"{first} Incoming": "incoming@scope-a.example",
        f"{first} Forged": "forged@scope-a.example",
        f"{first} Unknown": "unknown@scope-a.example",
        "Amanda Booking": "amanda@scope-a.example",
    }
    recipients = [*contacts.items(), (f"{first} Rivers", unlisted[0]), (f"{first.upper()}  RIVERS", unlisted[1])]
    primary = message(
        "19a0000000000001",
        f"Mailbox <{ACCOUNT}>",
        "An update.",
        headers={"To": ", ".join(f"{name} <{address}>" for name, address in recipients)},
    )
    primary["labelIds"] = ["SENT"]
    sender = {"listed-alias": f"{first} Rivers <{alias}>", "collected-mailbox": f"{first} Rivers <{ACCOUNT}>"}.get(
        sender_kind, side
    )
    secondary = [
        message(
            "19a0000000000002", sender, "Sent as the owner.", headers={"To": "Side Contact <side@scope-b.example>"}
        ),
        message("19a0000000000003", f"Amanda Booking <{alias}>", "Sent by a delegate."),
        message("19a0000000000004", f"{first} Unknown <someone@outside.example>", "Sent from an unlisted address."),
        message("19a0000000000005", f"{first} Incoming <{alias}>", "Verified incoming mail."),
        message(
            "19a0000000000006",
            f"{first} Forged <{side}>",
            "Unverified incoming mail.",
            headers={"Authentication-Results": "mx.google.com; dmarc=fail"},
        ),
    ]
    for outgoing in secondary[:3]:
        outgoing["labelIds"] = ["SENT"]
    serve_accounts(
        monkeypatch, {"mail": (ACCOUNT, FakeGmail({THREAD: [primary]})), "side": (side, FakeGmail({THREAD: secondary}))}
    )
    config = mail_job.read_mail_settings(settings)
    binary = Path(sys.executable).with_name("hub")

    computed = []
    owner_name_keys = hub_mail.owner_name_keys

    def count_names(*args):
        result = owner_name_keys(*args)
        computed.append(result)
        return result

    if entry == "pass":
        with monkeypatch.context() as filing:
            filing.setattr(mail_job, "offer_contacts", lambda *args, **kwargs: ({}, ""))
            assert mail_job.capture_mail(settings, config, binary, settings_path, dry_run=False).problems == []
        monkeypatch.setattr(hub_mail, "owner_name_keys", count_names)
        assert hub_main(["--settings", str(settings_path), "people", "pass"]) == 0
        assert json.loads(capsys.readouterr().out)["outcomes"]["skipped_owner"] >= 2
    else:
        monkeypatch.setattr(hub_mail, "owner_name_keys", count_names)
        assert mail_job.capture_mail(settings, config, binary, settings_path, dry_run=False).problems == []

    assert computed == [{f"{first.lower()} rivers"}]
    people_by_name = {page.title: page for page in subjects(hub).values() if page.type == "person"}
    assert set(people_by_name) == {"Existing Person", "Side Contact", *contacts}
    assert people_by_name["Existing Person"].uid == existing
    assert not people_by_name["Existing Person"].aliases
    for name, address in contacts.items():
        assert people_by_name[name].keys == (f"email:{address}",)


@pytest.mark.parametrize("automated", [False, True], ids=["human", "automated"])
def test_people_pass_recovers_only_filed_message_metadata(
    hub: Settings,
    settings_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    automated: bool,
) -> None:
    ledger = hub.state / "capture.sqlite"
    configure_mail(settings_path, ledger, "side")
    legacy = add_subject(hub, "Legacy Contact", "person", "shared", ())
    verified = add_subject(hub, "Verified Sender", "person", "shared", ())
    newer = add_subject(hub, "Newer Contact", "person", "shared", ())
    mail_owner = add_subject(hub, "Mailbox Owner", "person", "shared", ())
    folder = hub.root / hub_mail.raw_folder(hub.layout.sources, "side") / "2018"
    folder.mkdir(parents=True)
    source = folder / f"{THREAD}.md"
    filed_ids = ("19a0000000000001", "19a0000000000002", "19a0000000000003")
    source.write_text(
        render_extract(
            {
                "type": hub_mail.THREAD_TYPE,
                "gmail_thread_id": THREAD,
                "participants": [
                    "Legacy Contact <legacy@fernhill.example>",
                    {"name": "Verified Sender", "email": "verified@fernhill.example", "trusted": True},
                ],
                "messages": [{"id": mid, "sent": "2018-01-01T15:00:00Z"} for mid in filed_ids],
            },
            "Legacy thread.",
        ),
        encoding="utf-8",
    )
    sent = message(
        filed_ids[0],
        f"Mailbox Owner <{ACCOUNT}>",
        "Sent.",
        headers={"To": f"Legacy Contact <legacy@fernhill.example>, Mailbox Owner <{ACCOUNT}>"},
    )
    sent["labelIds"] = ["SENT"]
    sender = message(
        filed_ids[1],
        "Verified Sender <verified@fernhill.example>",
        "Received.",
        headers={"Auto-Submitted": "auto-generated"} if automated else None,
    )
    extra = message("19a0000000000004", "Newer Contact <newer@fernhill.example>", "Unfiled.")
    gmail = FakeGmail({THREAD: [sent, sender, extra]})
    serve_accounts(monkeypatch, {"side": (ACCOUNT, gmail)})

    argv = ["--settings", str(settings_path), "people", "pass"]
    outcomes = (
        {"extended": 1, "skipped_owner": 1, "skipped_weak": 1} if automated else {"extended": 2, "skipped_owner": 1}
    )
    assert hub_main([*argv, "--dry-run"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["by_family"]["mail"] == {
        "pages": 1,
        "legacy_threads": 1,
        "missing_metadata": 1,
        "offers": outcomes["extended"],
        **outcomes,
    }
    assert all(not subjects(hub)[uid].keys for uid in (legacy, verified, newer, mail_owner))

    report = settings_path.with_suffix(".jsonl")
    assert hub_main([*argv, "--report", str(report)]) == 0
    assert json.loads(capsys.readouterr().out)["outcomes"] == outcomes
    known = subjects(hub)
    assert known[legacy].keys == ("email:legacy@fernhill.example",)
    assert known[verified].keys == (() if automated else ("email:verified@fernhill.example",))
    assert not known[newer].keys and not known[mail_owner].keys
    assert {json.loads(line)["path"] for line in report.read_text(encoding="utf-8").splitlines()} == {
        source.relative_to(hub.root).as_posix()
    }
    assert gmail.urls == [f"{hub_mail.API}/threads/{THREAD}?format=metadata"] * 2
    assert not ledger.exists()


def test_hub_mail_dry_run_reads_gmail_without_creating_state(
    settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = load(settings_path)
    ledger = settings.state / "capture.sqlite"
    configure_mail(settings_path, ledger, "mail")
    gmail = FakeGmail({THREAD: [message("19a0000000000001", "Editor <editor@scope-a.example>", "Ready.")]})
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, gmail)})

    assert mail_job.main(["--settings", str(settings_path), "--dry-run"]) == 0
    assert capsys.readouterr().out == ""
    assert any(f"/threads/{THREAD}" in url for url in gmail.urls)
    assert not settings.root.exists()
    assert not settings.state.exists()


def test_hub_mail_files_automated_mail_only_for_the_account_that_asks(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_mail(settings_path, hub.state / "capture.sqlite", "mail", "mail-side")
    text = settings_path.read_text()
    settings_path.write_text(
        text.replace('ledger_family = "mail-side"\n', 'ledger_family = "mail-side"\nautomated_family = "notice"\n')
    )
    first = FakeGmail({THREAD: [automated("19a0000000000001")]})
    second = FakeGmail({"28c0a1b2c3d4e5f6": [automated("29b0000000000001")]})
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, first), "mail-side": ("side@fernhill.example", second)})

    argv = ["--settings", str(settings_path)]
    assert mail_job.main([*argv, "--since", "2026-11-01"]) == 0, capsys.readouterr().out
    with queue.open_db(load(settings_path)) as db:
        rows = [tuple(row) for row in db.execute("SELECT family, source_id FROM source_versions")]
    assert rows == [("notice", "mail:mail-side:28c0a1b2c3d4e5f6")]
    searches = [
        urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["q"][0]
        for gmail in (first, second)
        for url in gmail.urls
        if urllib.parse.urlsplit(url).path.endswith("/threads")
    ]
    assert ["-category:updates" in search for search in searches] == [True, False]
    assert all("-category:promotions" in search for search in searches)


@pytest.mark.parametrize("bounded", [False, True])
def test_mail_history_dry_run_lists_each_account_with_local_dates_and_category_exclusions(
    settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], bounded: bool
) -> None:
    settings_path.write_text(settings_path.read_text().replace('"Etc/UTC"', '"America/New_York"'))
    settings = load(settings_path)
    configure_mail(settings_path, settings.state / "capture.sqlite", "mail", "mail-side")
    first, second = FakeGmail({THREAD: []}), FakeGmail({})
    serve_accounts(monkeypatch, {"mail": (ACCOUNT, first), "mail-side": ("side@fernhill.example", second)})
    argv = ["--settings", str(settings_path), "--dry-run", "--since", "2025-03-09"]
    expected = ["after:1741496400"]  # March 9 at midnight EST
    if bounded:
        argv += ["--until", "2025-03-09"]
        expected += ["before:1741579200"]  # March 10 at midnight EDT
    expected += ["-category:promotions", "-category:social", "-category:updates", "-category:forums"]

    assert mail_job.main(argv) == 0
    assert capsys.readouterr().out.splitlines() == ["hub-mail: mail: 1 listed", "hub-mail: mail-side: 0 listed"]
    for gmail in (first, second):
        (url,) = gmail.urls
        listing = urllib.parse.urlsplit(url)
        assert listing.path.endswith("/threads")
        assert urllib.parse.parse_qs(listing.query)["q"][0].split() == expected
    assert not settings.root.exists()
    assert not settings.state.exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_mail_history_rerun_refetches_but_does_not_requeue_an_unchanged_thread(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    ledger = hub.state / "capture.sqlite"
    configure_mail(settings_path, ledger, "mail")
    pending = Capture(ledger, "mail", dry_run=True)
    incoming = message("19a0000000000001", "Editor <editor@scope-a.example>", "Ready.", at="2025-03-09T16:00:00Z")
    gmail = FakeGmail({THREAD: [incoming]})
    path = hub.root / hub_mail.raw_folder(hub.layout.sources, "") / "2025" / f"{THREAD}.md"
    original = None
    if legacy:
        path.parent.mkdir(parents=True)
        path.write_text(
            render_extract(
                {
                    "type": hub_mail.THREAD_TYPE,
                    "gmail_thread_id": THREAD,
                    "participants": ["Editor <editor@scope-a.example>"],
                    "messages": [{"id": incoming["id"], "sent": "2025-03-09T16:00:00Z"}],
                },
                "# Mail thread: Release\n\nReady.",
            )
        )
        git(hub.root, "add", str(path))
        git(hub.root, "commit", "-m", "File legacy thread")
        original = path.read_bytes()

    def fetch(url: str) -> bytes:
        if f"/threads/{THREAD}" in url:
            assert pending.take([]) == [THREAD]
        return gmail(url)

    serve_accounts(monkeypatch, {"mail": (ACCOUNT, fetch)})
    argv = ["--settings", str(settings_path), "--since", "2025-03-09", "--until", "2025-03-09"]
    assert mail_job.main(argv) == 0
    if original is not None:
        assert path.read_bytes() == original
    listing = urllib.parse.urlsplit(gmail.urls[0])
    assert urllib.parse.parse_qs(listing.query)["q"] == [
        "after:1741478400 before:1741564800 -category:promotions -category:social -category:updates -category:forums"
    ]
    assert pending.take([]) == []
    captured = git(hub.root, "rev-parse", "HEAD")
    with closing(queue.open_db(hub)) as db:
        (source,) = queue.due(db, -1, family="mail")
        assert source.source_id == f"mail:{THREAD}"
        queue.settle(db, source.source_id, source.version, "landed", "", now=NOW)
        counts = queue.counts(db)

    gmail.urls.clear()
    assert mail_job.main(argv) == 0
    assert any(f"/threads/{THREAD}?format=full" in url for url in gmail.urls)
    assert pending.take([]) == []
    assert git(hub.root, "rev-parse", "HEAD") == captured
    with closing(queue.open_db(hub, readonly=True)) as db:
        assert queue.due(db, -1, family="mail") == []
        assert queue.counts(db) == counts


def test_mail_uses_cli_batches_and_keeps_a_refused_accounts_pending_id(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = hub.state / "capture.sqlite"
    configure_mail(settings_path, ledger, "mail", "mail-side")
    binary = settings_path.parent / "bin" / "hub"
    binary.parent.mkdir()
    trace = settings_path.parent / "calls.jsonl"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "step = sys.argv[3]\n"
        "rows = Path(sys.argv[5]).read_text().splitlines() if len(sys.argv) > 4 else []\n"
        f"with open({str(trace)!r}, 'a') as log:\n"
        "    log.write(json.dumps([step, [json.loads(row) for row in rows]]) + '\\n')\n"
        "if step == 'enqueue' and 'mail:refused' in rows[0]:\n"
        '    print(\'{"refused":[{"line":1,"reason":"path unavailable"}]}\')\n'
        "    sys.exit(1)\n"
        "if step == 'documents':\n"
        '    print(\'{"refused":[{"line":1,"reason":"extract_missing"}]}\')\n'
        "    sys.exit(1)\n"
        "if step == 'bind':\n"
        "    print('bind: documents still due')\n",
        encoding="utf-8",
    )
    binary.chmod(0o755)

    def collect(*_args: object, pending: Capture, **_kwargs: object) -> hub_mail.Result:
        source = "mail:refused" if pending.family == "mail" else "mail:accepted"
        pending.take([source])
        return hub_mail.Result(sources=[{"source_id": source}], documents=[{"token": source}], completed=[source])

    monkeypatch.setattr(hub_mail, "collect", collect)
    serve_accounts(
        monkeypatch, {"mail": (ACCOUNT, FakeGmail({})), "mail-side": ("side@fernhill.example", FakeGmail({}))}
    )
    monkeypatch.setattr(sys, "executable", str(binary.with_name("python")))

    assert mail_job.main(["--settings", str(settings_path)]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("hub-mail: mail: threads could not be queued:")
    assert lines[1].startswith("hub-mail: attachments could not be offered:")
    assert lines[2:] == ["hub-mail: bind: documents still due"]
    assert [json.loads(line) for line in trace.read_text().splitlines()] == [
        ["enqueue", [{"source_id": "mail:refused"}]],
        ["enqueue", [{"source_id": "mail:accepted"}]],
        ["documents", [{"token": "mail:refused"}, {"token": "mail:accepted"}]],
        ["bind", []],
    ]
    assert Capture(ledger, "mail", dry_run=True).take([]) == ["mail:refused"]
    assert Capture(ledger, "mail-side", dry_run=True).take([]) == []


@pytest.mark.parametrize("configured", [False, True])
def test_mermaid_directory_is_independent_of_browser_directory(settings_path: Path, configured: bool) -> None:
    root = settings_path.parent
    browsers, mermaid = root / "browsers", root / "diagrams"
    configure_mail(settings_path, root / "capture.sqlite", "mail")
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write(f"\n[extract]\nbrowsers = {json.dumps(str(browsers))}\n")
        if configured:
            stream.write(f"mermaid = {json.dumps(str(mermaid))}\n")

    tools = mail_job.read_mail_settings(load(settings_path)).tools
    assert tools.browsers_dir == browsers
    assert tools.mermaid_dir == (mermaid if configured else None)
