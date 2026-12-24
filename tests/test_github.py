from __future__ import annotations

import fcntl
import json
import re
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from textwrap import dedent

import pytest

from hubcore.settings import Settings, SettingsError, load
from hubhost import github, hub_thread
from hubhost.artifact_state import Capture, capture_failures
from hubhost.process import CommandResult
from hubhost.vault_commit import REFUSED, Committed

NOW = datetime.fromisoformat("2026-11-14T06:00:00-05:00")
ME = "adapark"
READ_IDENTITIES = (
    github.ReadIdentity(token_env="GITHUB_TOKEN_B"),
    github.ReadIdentity(token_env="GITHUB_TOKEN_A"),
)
# The root and the secondary identity exercise separate repository scopes.
SETTLED = {"github:adapark"}
DRY = hub_thread.Output(hub_thread.dry_writer, lambda keys: [k for k in keys if k in SETTLED])


def test_scheduled_github_uses_the_profile_read_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\n[ "$GH_TOKEN" = fixture-reader ] && printf fixture-login\n')
    gh.chmod(0o755)
    monkeypatch.setenv("GITHUB_TOKEN_B", "fixture-reader")
    monkeypatch.setenv("GH_TOKEN", "fixture-publisher")

    assert (
        github.gh_runner(gh, tmp_path, (github.ReadIdentity(token_env="GITHUB_TOKEN_B"),))(["api", "user"])
        == "fixture-login"
    )


def person(login: str) -> dict:
    return {"__typename": "User", "login": login}


def bot(login: str) -> dict:
    return {"__typename": "Bot", "login": login}


def comment(n: int, author: dict, body: str, url: str) -> dict:
    created = f"2026-11-12T1{n % 10}:00:00Z"
    return {
        "author": author,
        "body": body,
        "url": f"{url}#issuecomment-{n}",
        "createdAt": created,
        "updatedAt": created,
    }


def pull(owner: str, repo: str, number: int, author: dict, state: str = "OPEN", **parts) -> dict:
    """A pull request as the GraphQL query returns it."""
    url = f"https://github.com/{owner}/{repo}/pull/{number}"
    return {
        "__typename": "PullRequest",
        "title": "Add the retry",
        "body": "This adds a retry.",
        "url": url,
        "state": state,
        "createdAt": "2026-11-12T09:00:00Z",
        "updatedAt": "2026-11-12T09:00:00Z",
        "author": author,
        "comments": {"nodes": [comment(n, a, b, url) for n, a, b in parts.get("comments", [])]},
        "reviews": {"nodes": parts.get("reviews", [])},
        "timelineItems": {"nodes": parts.get("events", [])},
    }


class FakeGh:
    """The `gh` CLI at the process boundary: login, discovery and reads by item or node."""

    def __init__(self, items: dict[str, dict], pages: dict[tuple[str, str], dict] | None = None):
        self.items = items
        # Later pages of a connection, by the node's id and the cursor they follow.
        self.pages = pages or {}
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        if args[:2] == ["api", "user"]:
            return ME + "\n"
        if args[0] == "search":
            kind = "pull" if args[1] == "prs" else "issues"
            rows = []
            for name, item in self.items.items():
                if f"/{kind}/" in item["url"]:
                    owner_repo, number = name.split("#")
                    rows.append({"number": int(number), "repository": {"nameWithOwner": owner_repo}})
            return json.dumps(rows)
        if args[:2] == ["api", "graphql"]:
            fields = dict(a.split("=", 1) for a in args if "=" in a and not a.startswith("query="))
            if "id" in fields:
                return json.dumps({"data": {"node": self.pages[fields["id"], fields["after"]]}})
            repo = f"{fields['owner']}/{fields['repo']}"
            if "number" in fields:
                items = {"issueOrPullRequest": self.items[f"{repo}#{fields['number']}"]}
            else:
                query = next(arg for arg in args if arg.startswith("query="))
                numbers = re.findall(r"item(\d+): issueOrPullRequest", query)
                items = {f"item{n}": self.items[f"{repo}#{n}"] for n in numbers}
            return json.dumps({"data": {"repository": items}})
        raise RuntimeError(f"unexpected gh call {args}")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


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


def commits(vault: Path) -> int:
    return int(git(vault, "rev-list", "--count", "HEAD"))


def run(vault: Path, gh: FakeGh, out: hub_thread.Output = DRY) -> github.Result:
    return github.github_rows(vault, gh, NOW, ME, out, list)


@pytest.fixture
def gh_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GITHUB_TOKEN_B", "fixture-b")
    monkeypatch.setenv("GITHUB_TOKEN_A", "fixture-a")
    return tmp_path / "gh"


def test_capture_reads_a_personal_pull_request_with_the_second_credential(gh_binary: Path) -> None:
    root = gh_binary.parent
    repo = "adapark/seed-rack"
    pr = pull("adapark", "seed-rack", 9, person(ME))
    pr["id"] = "PR_9"
    pr["comments"]["pageInfo"] = {"hasNextPage": True, "endCursor": "c1"}
    page = {"comments": {"nodes": [comment(1, person("dana"), "Looks right.", pr["url"])]}}
    gh_binary.write_text(
        f"#!{sys.executable}\n"
        + dedent(f"""\
            import json
            import os
            import sys

            args = sys.argv[1:]
            if args[0] == "search":
                print(json.dumps([{{"number": 9, "repository": {{"nameWithOwner": {repo!r}}}}}]
                                 if args[1] == "prs" else []))
                sys.exit(0)

            field = "node" if "id=PR_9" in args else "repository"
            print("HTTP/2 200\\n")
            if os.environ["GH_TOKEN"] != "fixture-a":
                print(json.dumps({{"data": {{field: None}},
                                  "errors": [{{"type": "NOT_FOUND", "path": [field]}}]}}))
                sys.exit(1)

            data = {page!r} if field == "node" else {{"issueOrPullRequest": {pr!r}}}
            print(json.dumps({{"data": {{field: data}}}}))
            """)
    )
    gh_binary.chmod(0o755)
    redactor = root / "redactor"
    redactor.write_text("#!/bin/sh\ncat\n")
    redactor.chmod(0o755)

    result = github.github_rows(
        root,
        github.gh_runner(gh_binary, root, READ_IDENTITIES),
        NOW,
        ME,
        DRY,
        github._redactor((str(redactor),), root),
    )

    assert [row["source_id"] for row in result.sources] == [f"github:{repo}#9"]
    assert "participants: adapark, dana" in result.sources[0]["context"]


def test_search_merges_results_from_both_credentials(gh_binary: Path) -> None:
    gh_binary.write_text(
        "#!/bin/sh\n"
        'case "$2:$GH_TOKEN" in\n'
        "  prs:fixture-b) printf '%s\\n' "
        '\'[{"number":5,"repository":{"nameWithOwner":"example-org/review-bot"}}]\' ;;\n'
        "  prs:fixture-a) printf '%s\\n' "
        '\'[{"number":9,"repository":{"nameWithOwner":"adapark/seed-rack"}}]\' ;;\n'
        "  issues:*) printf '%s\\n' '[]' ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    gh_binary.chmod(0o755)

    refs = github.list_refs(github.gh_runner(gh_binary, gh_binary.parent, READ_IDENTITIES), NOW)

    assert [ref.source_id for ref in refs] == ["github:example-org/review-bot#5", "github:adapark/seed-rack#9"]


def test_a_pull_request_with_another_person_s_comment_is_a_github_source(tmp_path: Path) -> None:
    pr = pull(
        "adapark",
        "seed-rack",
        9,
        person(ME),
        comments=[(1, person("dana"), "Looks right.")],
    )
    result = run(tmp_path, FakeGh({"adapark/seed-rack#9": pr}))
    assert len(result.sources) == 1
    row = result.sources[0]
    assert (row["family"], row["source_id"]) == ("github", "github:adapark/seed-rack#9")
    assert row["path"] == "raw/github/adapark/seed-rack/9.md"
    assert "participants: adapark, dana" in row["context"]


def test_a_key_that_names_no_scope_is_dropped(tmp_path: Path) -> None:
    own = pull("adapark", "seed-rack", 9, person(ME), comments=[(1, person("dana"), "Ok.")])
    fernhill = pull("fernhill", "review-bot", 5, person("sam"))
    gh = FakeGh({"adapark/seed-rack#9": own, "fernhill/review-bot#5": fernhill})
    keys = {row["source_id"]: row["keys"] for row in run(tmp_path, gh).sources}
    assert keys == {"github:adapark/seed-rack#9": ["github:adapark"], "github:fernhill/review-bot#5": []}


def test_a_new_comment_makes_a_new_version_and_a_rerun_writes_nothing(tmp_path: Path) -> None:
    vault = git_vault(tmp_path)
    out = hub_thread.Output(hub_thread.locked_writer(tmp_path / "publish.lock", bin_dir=None), DRY.settles)
    pr = pull("adapark", "seed-rack", 9, person(ME), comments=[(1, person("dana"), "Ship it?")])
    gh = FakeGh({"adapark/seed-rack#9": pr})
    one = run(vault, gh, out)
    assert (commits(vault), one.counts["new"]) == (2, 1)
    again = run(vault, gh, out)
    assert (commits(vault), again.counts["unchanged"]) == (2, 1)
    assert again.sources[0]["fingerprint"] == one.sources[0]["fingerprint"]
    pr["comments"]["nodes"].append(comment(2, person(ME), "Yes, after the tests.", pr["url"]))
    two = run(vault, gh, out)
    assert (commits(vault), two.counts["changed"]) == (3, 1)
    assert two.sources[0]["fingerprint"] != one.sources[0]["fingerprint"]
    text = (vault / two.sources[0]["path"]).read_text()
    assert ("Ship it?" in text, "Yes, after the tests." in text) == (True, True)
    assert f"{pr['url']}#issuecomment-2" in text
    assert git(vault, "status", "--porcelain") == ""


@pytest.mark.parametrize("change", ["pull body", "issue title", "new comment", "comment edit", "review comment"])
def test_an_update_to_a_captured_item_outside_search_makes_a_new_version(tmp_path: Path, change: str) -> None:
    vault = git_vault(tmp_path)
    out = hub_thread.Output(hub_thread.locked_writer(tmp_path / "publish.lock", bin_dir=None), DRY.settles)
    name = "example/widget#17"
    item = pull("example", "widget", 17, person("sam"), comments=[(1, person(ME), "Checking.")])
    if change == "issue title":
        item["__typename"] = "Issue"
        item["url"] = item["url"].replace("/pull/", "/issues/")
    old, recent = "2025-11-01T12:00:00Z", "2026-11-13T12:00:00Z"
    item["updatedAt"] = old
    post = item["comments"]["nodes"][0]
    post.update(createdAt=old, updatedAt=old)
    gh = FakeGh({name: item})
    (first,) = run(vault, gh, out).sources

    text = "Decision approved."
    reply = comment(2, person("dana"), text, item["url"])
    if change == "new comment":
        item["comments"]["nodes"].append(reply)
    elif change == "comment edit":
        post.update(body=text, updatedAt=recent)
    elif change == "review comment":
        review = {
            "id": "PRR_1",
            "author": person("dana"),
            "state": "COMMENTED",
            "body": "",
            "submittedAt": old,
            "updatedAt": old,
            "comments": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}},
        }
        item["reviews"]["nodes"].append(review)
        gh.pages["PRR_1", "c1"] = {"comments": {"nodes": [{**reply, "path": "sample.py"}]}}
    else:
        field = "title" if change == "issue title" else "body"
        item[field] = text
        item["updatedAt"] = recent

    def updated(args: list[str]) -> str:
        return "[]" if args[0] == "search" else gh(args)

    (second,) = github.github_rows(vault, updated, NOW, ME, out, list).sources
    assert second["source_id"] == first["source_id"]
    assert second["fingerprint"] != first["fingerprint"]
    relative = second["path"]
    assert text in git(vault, "show", f"HEAD:{relative}")
    assert text not in git(vault, "show", f"HEAD~:{relative}")


def test_a_bot_only_thread_on_someone_else_s_pull_request_gives_nothing(tmp_path: Path) -> None:
    deps = pull(
        "fernhill",
        "review-bot",
        7,
        bot("dependabot"),
        comments=[(1, person(ME), "@dependabot rebase"), (2, bot("dependabot"), "Rebased.")],
    )
    result = run(tmp_path, FakeGh({"fernhill/review-bot#7": deps}))
    assert (result.sources, result.counts["skipped_owner_and_bots_only"]) == ([], 1)


def test_capture_leaves_an_entirely_bot_authored_item_unoffered(tmp_path: Path) -> None:
    vault = git_vault(tmp_path)
    before = git(vault, "rev-parse", "HEAD")
    deps = pull("org", "repo", 7, bot("dependency-updater"), comments=[(1, bot("automation"), "Build passed.")])
    out = hub_thread.Output(hub_thread.locked_writer(tmp_path / "publish.lock", bin_dir=None), DRY.settles)
    result = run(vault, FakeGh({"org/repo#7": deps}), out)
    assert result.sources == []
    assert git(vault, "rev-parse", "HEAD") == before


@pytest.mark.parametrize("state", ["OPEN", "CLOSED"])
def test_the_owner_s_own_issue_with_only_bots_is_offered_in_any_state(tmp_path: Path, state: str) -> None:
    mine = pull(
        "fernhill",
        "review-bot",
        10,
        person(ME),
        state,
        comments=[(1, bot("github-actions"), "Triaged.")],
    )
    mine["__typename"] = "Issue"
    mine["url"] = mine["url"].replace("/pull/", "/issues/")
    result = run(tmp_path, FakeGh({"fernhill/review-bot#10": mine}))
    assert [row["source_id"] for row in result.sources] == ["github:fernhill/review-bot#10"]


def test_the_owner_s_merged_pull_request_with_only_bots_is_offered_with_bots_marked(
    tmp_path: Path,
) -> None:
    url = "https://github.com/fernhill/review-bot/pull/8"
    review = {
        "author": bot("github-advanced-security"),
        "body": "",
        "state": "COMMENTED",
        "url": f"{url}#pullrequestreview-1",
        "submittedAt": "2026-11-12T10:00:00Z",
        "comments": {
            "nodes": [
                {
                    "author": bot("github-advanced-security"),
                    "body": "Incomplete escaping.",
                    "url": f"{url}#discussion_r1",
                    "createdAt": "2026-11-12T10:00:00Z",
                    "path": "src/x.js",
                }
            ]
        },
    }
    merged = {
        "__typename": "MergedEvent",
        "id": "ME_1",
        "actor": person(ME),
        "createdAt": "2026-11-12T11:00:00Z",
    }
    closed = {**merged, "__typename": "ClosedEvent", "id": "CE_1"}
    done = pull(
        "fernhill",
        "review-bot",
        8,
        person(ME),
        "MERGED",
        reviews=[review],
        events=[merged, closed],
    )
    still = pull("fernhill", "review-bot", 9, person(ME), reviews=[review])
    vault = git_vault(tmp_path)
    out = hub_thread.Output(hub_thread.locked_writer(tmp_path / "publish.lock", bin_dir=None), DRY.settles)
    result = run(vault, FakeGh({"fernhill/review-bot#8": done, "fernhill/review-bot#9": still}), out)
    assert [row["source_id"] for row in result.sources] == ["github:fernhill/review-bot#8"]
    assert result.counts["skipped_own_pr_open"] == 1
    text = (vault / result.sources[0]["path"]).read_text()
    assert "**github-advanced-security (bot)** commented on src/x.js" in text
    assert (f"{url}#discussion_r1" in text, "** merged" in text, "** closed" in text) == (True, True, False)


def test_capture_redacts_a_key_and_credential_url_before_writing_or_queueing(
    tmp_path: Path,
) -> None:
    vault = git_vault(tmp_path)
    fixture = "".join(f"{n:x}{letter}" for n, letter in enumerate("QxWmTrLkPdNjHsBc"))
    url = "https://github.com/example/widget/pull/17"
    discussion = f"{url}#discussion_r1"
    review = {
        "author": person("dana"),
        "state": "COMMENTED",
        "submittedAt": "2026-11-12T12:00:00Z",
        "url": f"{url}#pullrequestreview-1",
        "comments": {
            "nodes": [
                {
                    "author": person("dana"),
                    "body": f'Fixture assignment:\n\nAPI_KEY = "{fixture}"\n\nKeep this review note.',
                    "url": discussion,
                    "createdAt": "2026-11-12T12:00:00Z",
                    "path": "tests/test_review.py",
                }
            ]
        },
    }
    fixture_value = "example-fixture-password"
    credential_url = f"https://user:{fixture_value}@example.test/status"
    pr = pull("example", "widget", 17, person("sam"), reviews=[review])
    pr["title"] = f"Check {credential_url}"
    gh = FakeGh({"example/widget#17": pr})
    write = hub_thread.locked_writer(tmp_path / "publish.lock", bin_dir=None)

    def write_checked(root: Path, version: hub_thread.Version) -> Committed:
        # Assert what the adapter hands the writer before Git or the scanner sees it.
        for _, data in version.files:
            assert not (fixture.encode() in data or fixture_value.encode() in data)
        return write(root, version)

    binary = tmp_path / "redactor"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "values = json.load(sys.stdin)\n"
        f"print(json.dumps([text.replace({fixture!r}, '«redacted»').replace("
        f"'user:{fixture_value}@', '') for text in values]))\n"
    )
    binary.chmod(0o755)
    result = github.github_rows(
        vault,
        gh,
        NOW,
        ME,
        hub_thread.Output(write_checked, DRY.settles),
        github._redactor((str(binary),), tmp_path),
    )

    relative = "raw/github/example/widget/17.md"
    assert [row["path"] for row in result.sources] == [relative]
    landed = git(vault, "show", f"HEAD:{relative}")
    assert fixture not in landed
    assert not (fixture_value in landed or fixture_value in result.sources[0]["context"])
    assert "example.test/status" in result.sources[0]["context"]
    assert "API_KEY = " in landed and "«redacted" in landed
    assert discussion in landed and "Keep this review note." in landed


def test_a_failed_search_fails_closed(tmp_path: Path) -> None:
    def refuse(_args: list[str]) -> str:
        raise RuntimeError("gh search failed: HTTP 401")

    result = github.github_rows(tmp_path, refuse, NOW, ME, DRY, list)
    assert (result.sources, result.problem.startswith("the GitHub search failed")) == ([], True)


def test_a_failed_github_read_is_retried_after_it_leaves_search(tmp_path: Path) -> None:
    vault = git_vault(tmp_path)
    (vault / github.RAW).mkdir(parents=True)
    name = "example/widget#17"
    gh = FakeGh({name: pull("example", "widget", 17, person("sam"))})
    later = NOW + timedelta(days=4)
    ledger = tmp_path / "ledger.sqlite"
    saved = {"thread_capture_scan": {"mail": NOW.isoformat()}}
    ledger.with_suffix(".json").write_text(json.dumps(saved))
    writer = hub_thread.locked_writer(tmp_path / "publish.lock", bin_dir=None)
    unavailable = True

    def read(args: list[str]) -> str:
        if args[0] == "search" and args[args.index("--updated") + 1] > ">=2026-11-12":
            return "[]"
        if args[:2] == ["api", "graphql"] and unavailable:
            raise RuntimeError("request interrupted")
        return gh(args)

    out = hub_thread.Output(writer, DRY.settles, Capture(ledger, "github"))
    first = github.github_rows(vault, read, NOW, ME, out, list)
    assert first.failed == [f"github:{name}"]
    assert first.sources == []
    assert Capture(ledger, "mail").last_scan() == NOW

    unavailable = False
    pending = Capture(ledger, "github")
    pending.scanned(NOW)
    out = hub_thread.Output(writer, DRY.settles, pending)
    second = github.github_rows(vault, read, later, ME, out, list)
    (row,) = second.sources
    assert row["source_id"] == f"github:{name}"
    assert (vault / row["path"]).is_file()
    pending.settle(second.completed)
    pending.scanned(later)
    out = hub_thread.Output(writer, DRY.settles, Capture(ledger, "github"))
    assert github.github_rows(vault, read, later, ME, out, list).sources == []


def test_failed_redaction_leaves_the_item_due_without_writing_or_queueing(tmp_path: Path) -> None:
    vault = git_vault(tmp_path)
    source = "example/widget#17"
    gh = FakeGh({source: pull("example", "widget", 17, person("sam"))})
    binary = tmp_path / "broken-hermes"
    binary.write_text("#!/bin/sh\ncat >&2\nexit 7\n")
    binary.chmod(0o755)
    output = hub_thread.Output(hub_thread.locked_writer(tmp_path / "publish.lock", bin_dir=None), DRY.settles)
    result = github.github_rows(vault, gh, NOW, ME, output, github._redactor((str(binary),), tmp_path))
    assert result.sources == []
    assert result.redaction_failed == [f"github:{source}"]
    assert not (vault / "raw").exists()
    assert git(vault, "status", "--porcelain") == ""


def test_comments_past_the_first_page_are_read_and_make_a_new_version(tmp_path: Path) -> None:
    pr = pull("fernhill", "review-bot", 3, person(ME), comments=[(1, bot("review-bot-ci"), "Pass 1.")])
    pr["id"] = "PR_3"
    pr["comments"]["pageInfo"] = {"hasNextPage": True, "endCursor": "c1"}
    later = comment(2, person("dana"), "Can you split this?", pr["url"])
    page = {"comments": {"pageInfo": {"hasNextPage": False, "endCursor": "c2"}, "nodes": [later]}}
    result = run(tmp_path, FakeGh({"fernhill/review-bot#3": pr}, {("PR_3", "c1"): page}))
    assert len(result.sources) == 1
    assert "participants: adapark, review-bot-ci (bot), dana" in result.sources[0]["context"]


def test_a_thread_file_appears_only_inside_the_publish_lock(tmp_path: Path) -> None:
    vault = git_vault(tmp_path)
    lock = tmp_path / "publish.lock"
    out = hub_thread.Output(hub_thread.locked_writer(lock, bin_dir=None), DRY.settles)
    pr = pull("adapark", "seed-rack", 9, person(ME), comments=[(1, person("dana"), "Ok.")])
    path = vault / "raw/github/adapark/seed-rack/9.md"
    with lock.open("a+b") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        worker = threading.Thread(target=run, args=(vault, FakeGh({"adapark/seed-rack#9": pr}), out))
        worker.start()
        worker.join(timeout=1)
        # The core holds the lock, so the capture waits and writes nothing it could see.
        assert (worker.is_alive(), path.exists()) == (True, False)
    worker.join(timeout=30)
    assert (path.is_file(), commits(vault)) == (True, 2)


def _test_settings(settings_path: Path) -> tuple[Settings, github.GitHubSettings]:
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write(
            f"""
[github]
redact_command = ["/bin/cat"]
[[github.identities]]
token_env = "GITHUB_FIXTURE_READ"
[capture]
ledger = {json.dumps(str(settings_path.parent / "slack-artifacts.sqlite"))}
"""
        )
    settings = load(settings_path)
    return settings, github.read_github_settings(settings)


def test_settings_resolve_credential_paths_and_capture_knobs(settings_path: Path) -> None:
    root = settings_path.parent
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write(
            f"""
[github]
first_days = 20
later_days = 2
raw_tree = "raw/code"
ledger_family = "code"
redact_command = ["/bin/cat"]
redact_home = {json.dumps(str(root))}
[[github.identities]]
credentials = {json.dumps(str(root / "test-token"))}
[[github.identities]]
token_env = "SECOND_READ_TOKEN"
[capture]
ledger = {json.dumps(str(root / "capture.sqlite"))}
bin_dir = {json.dumps(str(root / "bin"))}
"""
        )
    config = github.read_github_settings(load(settings_path))
    assert config.identities == (
        github.ReadIdentity(credentials=root / "test-token"),
        github.ReadIdentity(token_env="SECOND_READ_TOKEN"),
    )
    assert (config.first_days, config.later_days, config.raw_tree, config.ledger_family) == (20, 2, "raw/code", "code")
    assert (config.ledger, config.bin_dir, config.redact_home) == (root / "capture.sqlite", str(root / "bin"), root)
    text = settings_path.read_text(encoding="utf-8")
    settings_path.write_text(text.replace('raw_tree = "raw/code"', 'raw_tree = "../outside"'), encoding="utf-8")
    with pytest.raises(SettingsError, match="raw_tree"):
        github.read_github_settings(load(settings_path))


def test_actor_names_from_all_message_kinds_stay_out_of_filed_bytes(tmp_path: Path) -> None:
    def named(login: str) -> dict:
        return {**person(login), "id": f"U_{login}", "name": f"Person {login}"}

    url = "https://github.com/example/widget/pull/17"
    review = {
        "author": named("reviewer"),
        "state": "APPROVED",
        "body": "Looks good.",
        "submittedAt": "2026-11-12T12:00:00Z",
        "url": f"{url}#pullrequestreview-1",
        "id": "R1",
        "comments": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "diff"}},
    }
    diff = {**comment(3, named("diff-author"), "One more thought.", url), "path": "main.py"}
    event = {
        "__typename": "MergedEvent",
        "id": "M1",
        "actor": named("merger"),
        "createdAt": "2026-11-12T14:00:00Z",
    }
    item = pull(
        "example",
        "widget",
        17,
        named("opener"),
        "MERGED",
        comments=[(1, named("commenter"), "Agreed.")],
        reviews=[review],
        events=[event],
    )
    fake = FakeGh({"example/widget#17": item}, {("R1", "diff"): {"comments": {"nodes": [diff]}}})
    vault = git_vault(tmp_path)
    output = hub_thread.Output(hub_thread.locked_writer(tmp_path / "publish.lock", bin_dir=None), DRY.settles)
    (row,) = run(vault, fake, output).sources
    actors = row["actors"]
    assert [actor["login"] for actor in actors] == ["opener", "commenter", "reviewer", "diff-author", "merger"]
    assert all(
        actor
        == {
            "login": actor["login"],
            "id": f"U_{actor['login']}",
            "name": f"Person {actor['login']}",
            "bot": False,
        }
        for actor in actors
    )
    queries = [arg for call in fake.calls for arg in call if arg.startswith("query=")]
    for query in queries:
        assert query.count("... on User { id name }") == len(re.findall(r"\b(?:author|actor) \{", query))
    assert all(actor["name"] not in row["context"] for actor in actors)
    assert all(actor["name"] not in (vault / row["path"]).read_text() for actor in actors)
    item["author"]["name"] = "New Profile Name"
    again = run(vault, fake, output)
    assert again.sources[0]["actors"][0]["name"] == "New Profile Name"
    assert again.sources[0]["fingerprint"] == row["fingerprint"]
    assert (commits(vault), again.counts["unchanged"]) == (2, 1)


def test_capture_offers_legacy_rows_before_settling_and_previews_without_writes(
    hub: Settings,
    settings_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, config = _test_settings(settings_path)
    name = "example/widget#17"
    item = pull("example", "widget", 17, {**person("sam"), "name": "Sam Example", "id": "U_sam"})
    gh = FakeGh({name: item})
    source_id = f"github:{name}"
    discover = True
    offer_problem = "refused by fixture"
    offers = []
    updates = []

    def search(args: list[str]) -> str:
        if args[0] == "search":
            updates.append(args[args.index("--updated") + 1])
            if not discover:
                return "[]"
        return gh(args)

    def offer(_binary: Path, _settings: Path, rows: list[dict]) -> str:
        assert Capture(config.ledger, "github", dry_run=True).take([]) == [source_id]
        assert all("actors" not in row for row in rows)
        offers.append(rows)
        return offer_problem

    monkeypatch.setattr(github, "gh_runner", lambda *_: search)
    monkeypatch.setattr(github, "offer", offer)
    args = settings, config, Path("hub"), settings_path
    preview = github.capture_github(*args, dry_run=True, now=NOW)
    (row,) = preview.sources
    assert row["actors"] == [{"login": "sam", "id": "U_sam", "name": "Sam Example", "bot": False}]
    assert not (hub.root / row["path"]).exists()
    assert not config.ledger.exists()
    assert not offers

    first = github.capture_github(*args, dry_run=False, now=NOW)
    assert (hub.root / row["path"]).is_file()
    assert offers == [[{key: value for key, value in row.items() if key != "actors"}]]
    assert first.lines == ["GitHub threads were not queued for the hub: refused by fixture"]
    ledger = Capture(config.ledger, "github", dry_run=True)
    assert ledger.last_scan() is None
    assert ledger.take([]) == [source_id]

    discover, offer_problem = False, ""
    later = NOW + timedelta(days=4)
    recovered = github.capture_github(*args, dry_run=False, now=later)
    assert recovered.lines == []
    assert recovered.counts["unchanged"] == 1
    assert ledger.take([]) == []
    assert ledger.last_scan() == later
    github.capture_github(*args, dry_run=True, now=later + timedelta(days=1))
    assert updates[-2:] == [f">={(later - timedelta(days=2)).date()}"] * 2
    github.capture_github(*args, dry_run=True, now=later + timedelta(days=4))
    assert updates[:2] == [f">={(NOW - timedelta(days=90)).date()}"] * 2
    assert updates[-2:] == [f">={later.date()}"] * 2


@pytest.fixture
def github_job(
    hub: Settings,
    settings_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Callable[[github.Gh, datetime], github.Result], Path]:
    _, config = _test_settings(settings_path)
    monkeypatch.setattr(github, "offer", lambda *_: "")

    def run_job(gh: github.Gh, now: datetime) -> github.Result:
        monkeypatch.setattr(github, "gh_runner", lambda *_: gh)
        return github.capture_github(hub, config, Path("hub"), settings_path, dry_run=False, now=now)

    return run_job, config.ledger


def test_a_failed_github_batch_stays_due_while_other_items_are_queued(github_job) -> None:
    run_job, path = github_job
    gh = FakeGh({f"example/{repo}#17": pull("example", repo, 17, person("sam")) for repo in ("widget", "gadget")})
    ledger = Capture(path, "github", dry_run=True)
    assert run_job(gh, NOW - timedelta(days=1)).lines == []
    for item in gh.items.values():
        item.update(title="Edited during the outage", updatedAt=NOW.isoformat())

    def check_item(args: list[str]) -> str:
        if args[0] == "search":
            return "[]"
        if "repo=widget" in args:
            raise RuntimeError("could not reach widget")
        return gh(args)

    during = run_job(check_item, NOW + timedelta(days=1))
    assert during.lines == [
        "GitHub update check failed for example/widget (batch starting at #17): could not reach widget"
    ]
    assert [row["source_id"] for row in during.sources] == ["github:example/gadget#17"]
    assert ledger.last_scan() == NOW + timedelta(days=1)
    assert ledger.take([]) == ["github:example/widget#17"]
    assert run_job(check_item, NOW + timedelta(days=2)).lines == during.lines
    recovered = run_job(lambda args: "[]" if args[0] == "search" else gh(args), NOW + timedelta(days=5))
    assert recovered.lines == []
    assert [row["source_id"] for row in recovered.sources] == ["github:example/widget#17"]


def test_a_missing_repository_is_reported_once_and_recaptured_after_an_outage(
    github_job,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_job, ledger = github_job
    refs = {f"example/widget#{n}": pull("example", "widget", n, person("sam")) for n in (17, 18)}
    fake = FakeGh(refs)
    missing = {"data": {"repository": None}, "errors": [{"type": "NOT_FOUND", "path": ["repository"]}]}
    failure = ""
    discover = True
    real_process = github.run_process

    def cli(command, *args) -> CommandResult:
        if not command[0].endswith("/gh"):
            return real_process(command, *args)
        argv = command[1:]
        if argv[:2] != ["api", "graphql"]:
            return CommandResult("[]" if argv[0] == "search" and not discover else fake(argv), "", 0, 0)
        if failure:
            return CommandResult(f"HTTP/2.0 {failure}\n\n" + json.dumps(missing), "gh: Not found", 1, 0)
        return CommandResult("HTTP/2.0 200 OK\n\n" + fake(argv), "", 0, 0)

    monkeypatch.setattr(github, "run_process", cli)
    gh = github.gh_runner(tmp_path / "gh", tmp_path, ())
    assert run_job(gh, NOW).lines == []
    discover, failure = False, "200 OK"
    notice = "github:example/widget (repository not found by GitHub. Check its name or access)"
    assert run_job(gh, NOW + timedelta(days=1)).lines == [notice]
    assert capture_failures(ledger, "github") == {"github:example/widget": "repository_not_found"}
    assert run_job(gh, NOW + timedelta(days=2)).lines == []
    failure = "502 Bad Gateway"
    assert run_job(gh, NOW + timedelta(days=3)).lines[0].startswith("GitHub update check failed")
    assert "github:example/widget" in capture_failures(ledger, "github")
    failure = ""
    for item in refs.values():
        item.update(title="Edited while inaccessible", updatedAt=NOW.isoformat())
    result = run_job(gh, NOW + timedelta(days=7))
    assert result.lines == []
    assert capture_failures(ledger, "github") == {}
    assert {row["source_id"] for row in result.sources} == {f"github:{ref}" for ref in refs}
    assert all("title: Edited while inaccessible" in row["context"] for row in result.sources)


def test_a_missing_item_leaves_the_pending_queue_and_does_not_hide_a_live_item(
    github_job, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_job, path = github_job
    gone, live = "github:example/widget#17", "github:example/widget#18"
    items = {f"example/widget#{n}": pull("example", "widget", n, person("sam")) for n in (17, 18)}
    fake = FakeGh(items)
    deleted = False
    real_process = github.run_process

    def cli(command, *args) -> CommandResult:
        if not command[0].endswith("/gh"):
            return real_process(command, *args)
        argv = command[1:]
        if argv[:2] != ["api", "graphql"]:
            return CommandResult("[]" if deleted and argv[0] == "search" else fake(argv), "", 0, 0)
        query = next(arg for arg in argv if arg.startswith("query="))
        response = json.loads(fake(argv))
        if deleted and ("number=17" in argv or "item17:" in query):
            field = "issueOrPullRequest" if "number=17" in argv else "item17"
            response["data"]["repository"][field] = None
            response["errors"] = [{"type": "NOT_FOUND", "path": ["repository", field]}]
            return CommandResult("HTTP/2.0 200 OK\n\n" + json.dumps(response), "gh: Not found", 1, 0)
        return CommandResult("HTTP/2.0 200 OK\n\n" + json.dumps(response), "", 0, 0)

    monkeypatch.setattr(github, "run_process", cli)
    gh = github.gh_runner(tmp_path / "gh", tmp_path, ())
    assert run_job(gh, NOW).lines == []
    ledger = Capture(path, "github")
    ledger.take([gone])
    deleted = True
    items["example/widget#18"].update(title="Edited after the deletion", updatedAt=NOW.isoformat())

    result = run_job(gh, NOW + timedelta(days=1))

    assert result.lines == []
    (row,) = result.sources
    assert row["source_id"] == live and "Edited after the deletion" in row["context"]
    assert ledger.take([]) == []
    assert run_job(gh, NOW + timedelta(days=2)).lines == []


def test_a_secret_refusal_is_reported_once_and_retried_after_an_edit(
    github_job,
    hub: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_job, ledger = github_job
    pr = pull("example", "widget", 17, person("sam"))
    pr["updatedAt"] = NOW.isoformat()
    gh = FakeGh({"example/widget#17": pr})
    reason = "gitleaks flagged content: generic-api-key"
    original = hub_thread.commit_files
    calls = []

    def refuse(*args, **kwargs) -> Committed:
        calls.append((args, kwargs))
        return Committed(REFUSED, reason)

    monkeypatch.setattr(hub_thread, "commit_files", refuse)
    source = "github:example/widget#17"
    first = run_job(gh, NOW)
    assert first.lines == [f"{source} ({reason}. Remove the flagged content to retry)"]
    assert not (hub.root / "raw/github/example/widget/17.md").exists()
    held = capture_failures(ledger, "github")
    assert source in held

    def outside_search(args: list[str]) -> str:
        return "[]" if args[0] == "search" else gh(args)

    assert run_job(outside_search, NOW + timedelta(days=1)).lines == []
    assert len(calls) == 1
    assert capture_failures(ledger, "github") == held
    pr["title"] = "Edited, still refused"
    assert run_job(outside_search, NOW + timedelta(days=2)).lines == []
    assert len(calls) == 2
    assert capture_failures(ledger, "github") != held
    pr["title"] = "Updated before capture"
    monkeypatch.setattr(hub_thread, "commit_files", original)
    result = run_job(outside_search, NOW + timedelta(days=3))
    assert result.lines == []
    assert capture_failures(ledger, "github") == {}
    assert "Updated before capture" in result.sources[0]["context"]
