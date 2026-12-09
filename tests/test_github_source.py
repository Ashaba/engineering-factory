import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from fakes import install_fake

from engineering_factory.agents.base import AgentUnavailable, ProcessNotStopped, ProcessResult, run_contained
from engineering_factory.collect import CollectContext, collect_code_source
from engineering_factory.config import SourceConfig
from engineering_factory.ledger import LedgerItem
from engineering_factory.report import MAX_PLACE, Checked, Failed, Item
from engineering_factory.sources import SOURCES_ROOT, load_sources
from engineering_factory.sources.github.gh import Gh
from engineering_factory.sources.github.source import GitHubSource
from engineering_factory.types import FailReason, ItemKind, ItemState, ReportedState, SourceName

FAKES_DIR = Path(__file__).parent / "fakes"
HOST = "github.example.com"
OWNER = "Octo"
NOW = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
WATERMARK = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
PR_URL = f"https://{HOST}/acme/widgets/pull/7"
ISSUE_URL = f"https://{HOST}/acme/widgets/issues/9"
OTHER_PR_URL = f"https://{HOST}/acme/gadgets/pull/3"

FEEDBACK_QUERY = f"is:pr is:open author:{OWNER}"
REVIEW_QUERY = f"is:pr is:open user-review-requested:{OWNER}"
TEAM_QUERY = "is:pr is:open team-review-requested:acme/core"
MENTION_QUERY = f"mentions:{OWNER} updated:>=2026-12-07"
EMPTY_SEARCH = {"items": []}

FEEDBACK = ItemKind("github_pr_feedback")
MENTION = ItemKind("github_mention")
REVIEW_REQUEST = ItemKind("github_review_request")


def at(hour: int, day: int = 8) -> str:
    return datetime(2026, 12, day, hour, 0, tzinfo=UTC).isoformat().replace("+00:00", "Z")


def moment(hour: int, day: int = 8) -> datetime:
    return datetime(2026, 12, day, hour, 0, tzinfo=UTC)


def user(login: str, kind: str = "User") -> dict[str, str]:
    return {"login": login, "type": kind}


def hit(
    url: str = PR_URL,
    *,
    author: str = OWNER,
    created: str | None = None,
    updated: str | None = None,
    state: str = "open",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "html_url": url,
        "state": state,
        "user": user(author),
        "created_at": created or at(8),
        "updated_at": updated or at(14),
    }
    if "/pull/" in url:
        body["pull_request"] = {"url": url}
    return body


def comment(login: str, hour: int, kind: str = "User") -> dict[str, Any]:
    return {"user": user(login, kind), "created_at": at(hour)}


def review(login: str, hour: int) -> dict[str, Any]:
    return {"user": user(login), "submitted_at": at(hour), "state": "COMMENTED"}


def requested(hour: int, *, login: str | None = None, team: str | None = None) -> dict[str, Any]:
    event: dict[str, Any] = {"event": "review_requested", "created_at": at(hour)}
    if login is not None:
        event["requested_reviewer"] = user(login)
    if team is not None:
        event["requested_team"] = {"slug": team}
    return event


@dataclass
class FakeGh:
    tmp_path: Path
    responses: dict[str, dict[str, Any]] = field(default_factory=lambda: {})
    env: dict[str, str] = field(default_factory=lambda: {})

    def respond(self, key: str, body: Any = None, *, exit_code: int = 0, stderr: str = "") -> None:
        self.responses[key] = {"body": body, "exit": exit_code, "stderr": stderr}
        (self.tmp_path / "responses.json").write_text(json.dumps(self.responses))

    def search(self, query: str, *hits: dict[str, Any]) -> None:
        self.respond(f"search/issues?q={query}", {"incomplete_results": False, "items": list(hits)})

    def conversation(
        self,
        url: str = PR_URL,
        *,
        comments: Sequence[dict[str, Any]] = (),
        review_comments: Sequence[dict[str, Any]] = (),
        reviews: Sequence[dict[str, Any]] = (),
    ) -> None:
        path = url.removeprefix(f"https://{HOST}/")
        self.respond(f"repos/{path.replace('/pull/', '/issues/')}/comments", list(comments))
        if "/pull/" in path:
            pull_path = path.replace("/pull/", "/pulls/")
            self.respond(f"repos/{pull_path}/comments", list(review_comments))
            self.respond(f"repos/{pull_path}/reviews", list(reviews))

    def review_request(
        self,
        url: str = PR_URL,
        *,
        events: Sequence[dict[str, Any]],
        reviews: Sequence[dict[str, Any]] = (),
        users: Sequence[str] = (OWNER,),
        teams: Sequence[str] = (),
    ) -> None:
        path = url.removeprefix(f"https://{HOST}/")
        issue_path = path.replace("/pull/", "/issues/")
        pull_path = path.replace("/pull/", "/pulls/")
        self.respond(f"repos/{issue_path}/timeline", list(events))
        self.respond(f"repos/{pull_path}/reviews", list(reviews))
        self.respond(
            f"repos/{pull_path}/requested_reviewers",
            {"users": [user(login) for login in users], "teams": [{"slug": slug} for slug in teams]},
        )

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in (self.tmp_path / "calls.jsonl").read_text().splitlines()]

    def source(self) -> GitHubSource:
        return GitHubSource(partial(run_contained, env=self.env))


@pytest.fixture
def gh(tmp_path: Path) -> FakeGh:
    world = FakeGh(tmp_path)
    world.env = install_fake(tmp_path, "gh", (FAKES_DIR / "gh").read_text())
    world.env["FAKE_PYTHON"] = sys.executable
    world.env["FAKE_GH_RESPONSES"] = str(tmp_path / "responses.json")
    world.env["FAKE_GH_CALLS"] = str(tmp_path / "calls.jsonl")
    (tmp_path / "calls.jsonl").touch()
    for query in (FEEDBACK_QUERY, REVIEW_QUERY, MENTION_QUERY):
        world.search(query)
    return world


def make_context(
    options: dict[str, Any] | None = None, recheck: Sequence[LedgerItem] = (), host_option: bool = True
) -> CollectContext:
    spec = load_sources(SOURCES_ROOT)[SourceName("github")]
    source_options: dict[str, Any] = {"host": HOST, **(options or {})} if host_option else dict(options or {})
    return CollectContext(
        spec=spec,
        source=SourceConfig(
            name=spec.name,
            agent=None,
            interval_minutes=15,
            read_tools=(),
            probe_tool=None,
            link_hosts=(HOST,),
            options=source_options,
        ),
        owner={"github_login": OWNER},
        now=NOW,
        watermark=WATERMARK,
        recheck=tuple(recheck),
    )


def stored_item(url: str = PR_URL, kind: ItemKind = FEEDBACK, link: str | None = None) -> LedgerItem:
    return LedgerItem(
        key=f"github:{url}",
        source=SourceName("github"),
        item_kind=kind,
        link=link or url,
        place="acme/widgets",
        waiting_since=moment(9, day=5),
        last_activity_at=moment(10, day=5),
        needed_action="Answer the new comments",
        state=ItemState.OPEN,
        last_checked_at=moment(9, day=7),
        closed_at=None,
    )


def collect_items(gh: FakeGh, ctx: CollectContext | None = None) -> tuple[Item, ...]:
    report = gh.source().collect(ctx or make_context())
    assert isinstance(report, Checked), report
    return report.items


def test_feedback_waits_when_other_commented_last(gh: FakeGh) -> None:
    gh.search(FEEDBACK_QUERY, hit())
    gh.conversation(comments=[comment("octo", 9), comment("Reviewer", 10), comment("Reviewer", 12)])
    assert collect_items(gh) == (
        Item(
            key=f"github:{PR_URL}",
            item_kind=FEEDBACK,
            link=PR_URL,
            place="acme/widgets",
            waiting_since=moment(10),
            last_activity_at=moment(12),
            state=ReportedState.WAITING,
            needed_action="Answer the new comments",
        ),
    )


def test_feedback_counts_review_comments_and_reviews(gh: FakeGh) -> None:
    gh.search(FEEDBACK_QUERY, hit())
    gh.conversation(
        comments=[comment(OWNER, 9)],
        review_comments=[comment("Reviewer", 11)],
        reviews=[review("Second", 13), {"user": user("Third"), "state": "PENDING"}],
    )
    [item] = collect_items(gh)
    assert (item.waiting_since, item.last_activity_at) == (moment(11), moment(13))


def test_feedback_resolved_when_owner_answered(gh: FakeGh) -> None:
    gh.search(FEEDBACK_QUERY, hit())
    gh.conversation(comments=[comment("Reviewer", 9), comment(OWNER, 10)])
    [item] = collect_items(gh)
    assert item.state is ReportedState.RESOLVED


def test_feedback_without_anyone_else_is_no_item(gh: FakeGh) -> None:
    gh.search(FEEDBACK_QUERY, hit())
    gh.conversation(comments=[comment(OWNER, 9)])
    assert collect_items(gh) == ()


def test_bot_comments_ignored(gh: FakeGh) -> None:
    gh.search(FEEDBACK_QUERY, hit())
    gh.conversation(
        comments=[comment("Reviewer", 9), comment("ci-helper", 10, kind="Bot"), comment("deploy[bot]", 11)],
        reviews=[review(OWNER, 12)],
    )
    [item] = collect_items(gh)
    assert (item.state, item.last_activity_at) == (ReportedState.RESOLVED, moment(9))


def test_only_bot_comments_is_no_item(gh: FakeGh) -> None:
    gh.search(FEEDBACK_QUERY, hit())
    gh.conversation(comments=[comment("deploy[bot]", 10)])
    assert collect_items(gh) == ()


def test_deleted_user_counts_as_someone_else(gh: FakeGh) -> None:
    gh.search(FEEDBACK_QUERY, hit())
    gh.conversation(comments=[{"user": None, "created_at": at(10)}])
    [item] = collect_items(gh)
    assert item.state is ReportedState.WAITING


def test_mention_since_watermark_only(gh: FakeGh) -> None:
    fresh = hit(ISSUE_URL, author="Asker", updated=at(9))
    stale = hit(OTHER_PR_URL, author="Asker", updated=at(9, day=6))
    closed = hit(f"https://{HOST}/acme/widgets/issues/11", author="Asker", updated=at(9), state="closed")
    gh.search(MENTION_QUERY, fresh, stale, closed)
    gh.conversation(ISSUE_URL, comments=[comment("Asker", 9)])
    assert [item.key for item in collect_items(gh)] == [f"github:{ISSUE_URL}"]


def test_mention_hit_updated_exactly_at_the_watermark_is_kept(gh: FakeGh) -> None:
    gh.search(MENTION_QUERY, hit(ISSUE_URL, author="Asker", updated=WATERMARK.isoformat()))
    gh.conversation(ISSUE_URL, comments=[comment("Asker", 9)])
    assert len(collect_items(gh)) == 1


def test_mention_query_holds_the_watermark_as_a_utc_date(gh: FakeGh) -> None:
    plus_five = timezone(timedelta(hours=5))
    ctx = replace(make_context(), watermark=datetime(2026, 12, 8, 1, 0, tzinfo=plus_five))
    assert collect_items(gh, ctx) == ()


def test_mention_on_an_issue_uses_only_issue_comments(gh: FakeGh) -> None:
    gh.search(MENTION_QUERY, hit(ISSUE_URL, author="Asker", created=at(9), updated=at(9)))
    gh.conversation(ISSUE_URL)
    [item] = collect_items(gh)
    assert (item.waiting_since, item.last_activity_at) == (moment(9), moment(9))
    assert item.item_kind == MENTION
    assert item.needed_action == "Answer the mention"
    assert not any("pulls" in " ".join(call) for call in gh.calls())


def test_mention_resolved_when_owner_commented_after(gh: FakeGh) -> None:
    gh.search(MENTION_QUERY, hit(ISSUE_URL, author="Asker", created=at(9), updated=at(11)))
    gh.conversation(ISSUE_URL, comments=[comment(OWNER, 10)])
    [item] = collect_items(gh)
    assert item.state is ReportedState.RESOLVED


def test_review_request_direct(gh: FakeGh) -> None:
    gh.search(REVIEW_QUERY, hit(author="Author"))
    gh.review_request(events=[requested(9, login="Other"), requested(10, login="octo"), requested(11, login=OWNER)])
    assert collect_items(gh) == (
        Item(
            key=f"github:{PR_URL}",
            item_kind=REVIEW_REQUEST,
            link=PR_URL,
            place="acme/widgets",
            waiting_since=moment(11),
            last_activity_at=moment(11),
            state=ReportedState.WAITING,
            needed_action="Review the PR",
        ),
    )


def test_review_request_team_only_when_listed(gh: FakeGh) -> None:
    gh.search(TEAM_QUERY, hit(author="Author"))
    gh.review_request(events=[requested(9, team="core"), requested(12, team="other-team")], users=(), teams=("core",))
    assert collect_items(gh) == ()
    assert not any(f"q={TEAM_QUERY}" in call for call in gh.calls())

    [item] = collect_items(gh, make_context({"teams": ("acme/core",)}))
    assert (item.item_kind, item.waiting_since, item.state) == (REVIEW_REQUEST, moment(9), ReportedState.WAITING)


def test_review_request_resolved_after_owner_review(gh: FakeGh) -> None:
    gh.search(TEAM_QUERY, hit(author="Author"))
    gh.review_request(
        events=[requested(9, team="core")],
        reviews=[review("Someone", 11), review("octo", 10)],
        users=(),
        teams=("core",),
    )
    [item] = collect_items(gh, make_context({"teams": ("acme/core",)}))
    assert item.state is ReportedState.RESOLVED


def test_review_request_ignores_an_owner_review_from_before_the_request(gh: FakeGh) -> None:
    gh.search(REVIEW_QUERY, hit(author="Author"))
    gh.review_request(events=[requested(10, login=OWNER)], reviews=[review(OWNER, 9)])
    [item] = collect_items(gh)
    assert item.state is ReportedState.WAITING


def test_review_request_resolved_when_no_longer_requested(gh: FakeGh) -> None:
    gh.search(REVIEW_QUERY, hit(author="Author"))
    gh.review_request(events=[requested(10, login=OWNER)], users=("Someone",), teams=("core",))
    [item] = collect_items(gh)
    assert item.state is ReportedState.RESOLVED


def test_review_request_without_a_request_event_fails_the_report(gh: FakeGh) -> None:
    gh.search(REVIEW_QUERY, hit(author="Author"))
    gh.review_request(events=[requested(10, login="Other")])
    report = gh.source().collect(make_context())
    assert isinstance(report, Failed)
    assert report.reason is FailReason.TOOL_ERROR
    assert "no review request event found" in report.detail
    assert "acme/widgets#7" in report.detail


def test_pr_in_two_lists_is_one_item(gh: FakeGh) -> None:
    gh.search(FEEDBACK_QUERY, hit())
    gh.search(MENTION_QUERY, hit(updated=at(14)))
    gh.conversation(comments=[comment("Reviewer", 10)])
    [item] = collect_items(gh)
    assert item.item_kind == FEEDBACK


def test_pr_asked_for_review_and_mentioned_is_a_review_request(gh: FakeGh) -> None:
    gh.search(REVIEW_QUERY, hit(author="Author"))
    gh.search(MENTION_QUERY, hit(author="Author"))
    gh.review_request(events=[requested(10, login=OWNER)])
    [item] = collect_items(gh)
    assert item.item_kind == REVIEW_REQUEST


def test_unseen_open_item_is_reported_as_stored(gh: FakeGh) -> None:
    gh.respond("repos/acme/widgets/issues/7", {"state": "open"})
    stored = stored_item()
    assert collect_items(gh, make_context(recheck=[stored])) == (
        Item(
            key=stored.key,
            item_kind=FEEDBACK,
            link=PR_URL,
            place="acme/widgets",
            waiting_since=stored.waiting_since,
            last_activity_at=stored.last_activity_at,
            state=ReportedState.WAITING,
            needed_action="Answer the new comments",
        ),
    )


def test_unseen_open_item_resolved_when_closed(gh: FakeGh) -> None:
    gh.respond("repos/acme/widgets/issues/7", {"state": "closed"})
    [item] = collect_items(gh, make_context(recheck=[stored_item()]))
    assert item.state is ReportedState.RESOLVED


def test_unseen_open_item_resolved_when_gone(gh: FakeGh) -> None:
    gh.respond("repos/acme/widgets/issues/7", exit_code=1, stderr="gh: Not Found (HTTP 404)")
    [item] = collect_items(gh, make_context(recheck=[stored_item()]))
    assert item.state is ReportedState.RESOLVED


def test_unseen_open_item_resolved_when_deleted(gh: FakeGh) -> None:
    gh.respond("repos/acme/widgets/issues/7", exit_code=1, stderr="gh: Gone (HTTP 410)")
    [item] = collect_items(gh, make_context(recheck=[stored_item()]))
    assert item.state is ReportedState.RESOLVED


def test_stored_item_on_another_host_is_reported_as_stored_and_not_looked_up(gh: FakeGh) -> None:
    elsewhere = "https://github.other.example.com/acme/widgets/pull/7"
    stored = stored_item(elsewhere)
    [item] = collect_items(gh, make_context(recheck=[stored]))
    assert (item.key, item.state, item.waiting_since) == (stored.key, ReportedState.WAITING, stored.waiting_since)
    assert not any(call[-1].startswith("repos/") for call in gh.calls())


def test_incomplete_search_results_fail_the_report(gh: FakeGh) -> None:
    gh.respond(f"search/issues?q={FEEDBACK_QUERY}", {"incomplete_results": True, "items": [hit()]})
    report = gh.source().collect(make_context())
    assert isinstance(report, Failed)
    assert report.reason is FailReason.TOOL_ERROR
    assert "search results incomplete" in report.detail


def test_unseen_review_request_resolved_when_no_longer_requested(gh: FakeGh) -> None:
    gh.respond("repos/acme/widgets/issues/7", {"state": "open"})
    gh.review_request(events=[], users=("Someone",))
    [item] = collect_items(gh, make_context(recheck=[stored_item(kind=REVIEW_REQUEST)]))
    assert item.state is ReportedState.RESOLVED


def test_unseen_review_request_stays_when_still_requested(gh: FakeGh) -> None:
    gh.respond("repos/acme/widgets/issues/7", {"state": "open"})
    gh.review_request(events=[], users=(OWNER,))
    [item] = collect_items(gh, make_context(recheck=[stored_item(kind=REVIEW_REQUEST)]))
    assert item.state is ReportedState.WAITING


def test_seen_item_is_not_rechecked(gh: FakeGh) -> None:
    gh.search(FEEDBACK_QUERY, hit())
    gh.conversation(comments=[comment("Reviewer", 10)])
    collect_items(gh, make_context(recheck=[stored_item()]))
    assert not any(call[-1] == "repos/acme/widgets/issues/7" for call in gh.calls())


def test_a_stored_link_that_is_not_an_item_fails_the_report(gh: FakeGh) -> None:
    report = gh.source().collect(make_context(recheck=[stored_item(link="https://example.com/nowhere")]))
    assert isinstance(report, Failed)
    assert report.reason is FailReason.TOOL_ERROR


def test_gh_failure_is_failed_tool_error(gh: FakeGh) -> None:
    gh.respond(
        f"search/issues?q={FEEDBACK_QUERY}", exit_code=1, stderr="gh: HTTP 401: Bad credentials\nrun gh auth login"
    )
    report = gh.source().collect(make_context())
    assert isinstance(report, Failed)
    assert report.reason is FailReason.TOOL_ERROR
    assert "Bad credentials run gh auth login" in report.detail


def test_a_404_outside_issue_lookup_is_a_failure(gh: FakeGh) -> None:
    gh.search(FEEDBACK_QUERY, hit())
    gh.respond("repos/acme/widgets/issues/7/comments", exit_code=1, stderr="gh: Not Found (HTTP 404)")
    report = gh.source().collect(make_context())
    assert isinstance(report, Failed)


def test_gh_not_installed_is_failed_tool_error(tmp_path: Path) -> None:
    def missing(argv: Sequence[str], cwd: Path, timeout: timedelta) -> ProcessResult:
        raise AgentUnavailable("cannot start gh: No such file or directory")

    report = GitHubSource(missing).collect(make_context())
    assert isinstance(report, Failed)
    assert report.reason is FailReason.TOOL_ERROR
    assert "cannot start gh" in report.detail


def test_gh_timeout_is_failed_tool_error() -> None:
    def hung(argv: Sequence[str], cwd: Path, timeout: timedelta) -> ProcessResult:
        return ProcessResult(None, "", "", timed_out=True)

    report = GitHubSource(hung).collect(make_context())
    assert isinstance(report, Failed)
    assert report.reason is FailReason.TOOL_ERROR
    assert "60 seconds" in report.detail


def test_an_unstoppable_gh_propagates() -> None:
    def stuck(argv: Sequence[str], cwd: Path, timeout: timedelta) -> ProcessResult:
        raise ProcessNotStopped("process 1 is still running after SIGKILL")

    with pytest.raises(ProcessNotStopped):
        GitHubSource(stuck).collect(make_context())


def test_gh_output_that_is_not_json_is_failed_tool_error() -> None:
    def garbled(argv: Sequence[str], cwd: Path, timeout: timedelta) -> ProcessResult:
        return ProcessResult(0, "<html>", "", timed_out=False)

    report = GitHubSource(garbled).collect(make_context())
    assert isinstance(report, Failed)
    assert report.reason is FailReason.TOOL_ERROR


def test_every_call_names_the_host(gh: FakeGh) -> None:
    gh.search(FEEDBACK_QUERY, hit())
    gh.conversation(comments=[comment("Reviewer", 10)])
    collect_items(gh)
    calls = gh.calls()
    assert len(calls) > 3
    assert all(call[:4] == ["gh", "api", "--hostname", HOST] for call in calls)


def test_host_defaults_to_github_com(gh: FakeGh) -> None:
    collect_items(gh, make_context(host_option=False))
    assert all(call[:4] == ["gh", "api", "--hostname", "github.com"] for call in gh.calls())


def test_every_call_is_paginated_in_one_document(gh: FakeGh) -> None:
    gh.search(FEEDBACK_QUERY, hit())
    gh.conversation(comments=[comment("Reviewer", 10)])
    collect_items(gh)
    assert all("--paginate" in call and "--slurp" in call for call in gh.calls())


def test_every_call_gets_sixty_seconds() -> None:
    timeouts: list[timedelta] = []

    def record(argv: Sequence[str], cwd: Path, timeout: timedelta) -> ProcessResult:
        timeouts.append(timeout)
        return ProcessResult(0, json.dumps([{"incomplete_results": False, "items": []}]), "", timed_out=False)

    GitHubSource(record).collect(make_context())
    assert timeouts
    assert set(timeouts) == {timedelta(seconds=60)}


def test_gh_flattens_every_page() -> None:
    def pages(argv: Sequence[str], cwd: Path, timeout: timedelta) -> ProcessResult:
        body = (
            [
                {"incomplete_results": False, "items": [{"id": 1}]},
                {"incomplete_results": False, "items": [{"id": 2}]},
            ]
            if "search/issues" in argv
            else [[{"id": 3}], [{"id": 4}]]
        )
        return ProcessResult(0, json.dumps(body), "", timed_out=False)

    client = Gh(HOST, pages)
    assert client.search("anything") == [{"id": 1}, {"id": 2}]
    assert client.reviews("acme", "widgets", 7) == [{"id": 3}, {"id": 4}]


def test_items_pass_validator(gh: FakeGh) -> None:
    gh.search(FEEDBACK_QUERY, hit())
    gh.search(REVIEW_QUERY, hit(OTHER_PR_URL, author="Author"))
    gh.search(MENTION_QUERY, hit(ISSUE_URL, author="Asker", created=at(9), updated=at(9)))
    gh.conversation(comments=[comment("Reviewer", 10)])
    gh.conversation(ISSUE_URL)
    gh.review_request(OTHER_PR_URL, events=[requested(10, login=OWNER)])
    report = collect_code_source(make_context(), gh.source(), lambda: NOW)
    assert isinstance(report, Checked), report
    assert {item.item_kind for item in report.items} == {FEEDBACK, MENTION, REVIEW_REQUEST}


def test_a_repo_named_like_a_website_passes_the_validator(gh: FakeGh) -> None:
    url = f"https://{HOST}/acme/www.example.com/pull/5"
    gh.search(FEEDBACK_QUERY, hit(url))
    gh.conversation(url, comments=[comment("Reviewer", 10)])
    report = collect_code_source(make_context(), gh.source(), lambda: NOW)
    assert isinstance(report, Checked), report
    assert [item.place for item in report.items] == ["acme/www.example.com"]


def test_a_long_owner_and_repo_are_shortened_to_fit_and_keep_the_repo(gh: FakeGh) -> None:
    owner, repo = "o" * 50, "a-repository-with-a-name-that-is-long"
    url = f"https://{HOST}/{owner}/{repo}/pull/5"
    gh.search(FEEDBACK_QUERY, hit(url))
    gh.conversation(url, comments=[comment("Reviewer", 10)])
    report = collect_code_source(make_context(), gh.source(), lambda: NOW)
    assert isinstance(report, Checked), report
    [item] = report.items
    assert len(item.place) == MAX_PLACE
    assert item.place.startswith("...")
    assert item.place.endswith(f"/{repo}")
