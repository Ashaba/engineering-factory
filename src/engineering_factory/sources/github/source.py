import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import cast

from engineering_factory.agents.base import RunFunction, run_contained
from engineering_factory.collect import CollectContext
from engineering_factory.ledger import LedgerItem
from engineering_factory.report import MAX_PLACE, Checked, Failed, Item, SourceReport, one_line
from engineering_factory.sources.github.gh import Gh, GhError, Json
from engineering_factory.types import FailReason, ItemKind, ReportedState

DEFAULT_HOST = "github.com"
GHOST_LOGIN = "ghost"
BOT_LOGIN_SUFFIX = "[bot]"
SHORTENED = "..."
ITEM_URL = re.compile(r"https://(?P<host>[^/]+)/(?P<owner>[^/]+)/(?P<repo>[^/]+)/(?:pull|issues)/(?P<number>\d+)")


class Kind(StrEnum):
    FEEDBACK = "github_pr_feedback"
    MENTION = "github_mention"
    REVIEW_REQUEST = "github_review_request"


NEEDED_ACTION: dict[Kind, str] = {
    Kind.FEEDBACK: "Answer the new comments",
    Kind.MENTION: "Answer the mention",
    Kind.REVIEW_REQUEST: "Review the PR",
}


@dataclass(frozen=True)
class Ref:
    host: str
    owner: str
    repo: str
    number: int

    @property
    def place(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def shown_place(self) -> str:
        """owner/repo, cut from the front to fit the page's place limit, so the repo name stays whole."""
        if len(self.place) <= MAX_PLACE:
            return self.place
        return SHORTENED + self.place[len(self.place) - MAX_PLACE + len(SHORTENED) :]


@dataclass(frozen=True)
class Message:
    login: str
    is_bot: bool
    at: datetime


@dataclass(frozen=True)
class Hit:
    url: str
    ref: Ref
    is_pull_request: bool
    is_open: bool
    updated_at: datetime
    opening: Message


@dataclass(frozen=True)
class Standing:
    waiting_since: datetime
    last_activity_at: datetime
    state: ReportedState


@dataclass(frozen=True)
class Reviewer:
    login: str
    team_slugs: frozenset[str]

    def is_named_by(self, event: Json) -> bool:
        user = event.get("requested_reviewer")
        team = event.get("requested_team")
        return (user is not None and same_login(user["login"], self.login)) or (
            team is not None and team["slug"].casefold() in self.team_slugs
        )

    def is_among(self, users: set[str], team_slugs: set[str]) -> bool:
        return any(same_login(user, self.login) for user in users) or any(
            slug.casefold() in self.team_slugs for slug in team_slugs
        )


def parse_ref(url: str) -> Ref:
    match = ITEM_URL.fullmatch(url)
    if match is None:
        raise GhError(f"not a GitHub issue or PR link: {one_line(url)}")
    return Ref(match["host"], match["owner"], match["repo"], int(match["number"]))


def same_login(first: str, second: str) -> bool:
    return first.casefold() == second.casefold()


def message_from(raw: Json, at: datetime) -> Message:
    user = raw.get("user")
    if user is None:
        return Message(GHOST_LOGIN, False, at)
    login = cast(str, user["login"])
    return Message(login, user.get("type") == "Bot" or login.endswith(BOT_LOGIN_SUFFIX), at)


def messages_from(raw_comments: Sequence[Json]) -> list[Message]:
    sent = [(raw, raw.get("submitted_at") or raw.get("created_at")) for raw in raw_comments]
    return [message_from(raw, datetime.fromisoformat(at)) for raw, at in sent if at is not None]


def hit_from(raw: Json) -> Hit:
    url = cast(str, raw["html_url"])
    return Hit(
        url=url,
        ref=parse_ref(url),
        is_pull_request="pull_request" in raw,
        is_open=raw["state"] == "open",
        updated_at=datetime.fromisoformat(raw["updated_at"]),
        opening=message_from(raw, datetime.fromisoformat(raw["created_at"])),
    )


def standing_of(messages: Sequence[Message], owner_login: str) -> Standing | None:
    others = [m for m in messages if not m.is_bot and not same_login(m.login, owner_login)]
    if not others:
        return None
    owner_last = max((m.at for m in messages if same_login(m.login, owner_login)), default=None)
    last_other = max(m.at for m in others)
    unanswered = [m.at for m in others if owner_last is None or m.at > owner_last]
    if not unanswered:
        return Standing(last_other, last_other, ReportedState.RESOLVED)
    return Standing(min(unanswered), last_other, ReportedState.WAITING)


def review_standing(gh: Gh, hit: Hit, reviewer: Reviewer) -> Standing:
    ref = hit.ref
    requests = [
        datetime.fromisoformat(event["created_at"])
        for event in gh.timeline(ref.owner, ref.repo, ref.number)
        if event.get("event") == "review_requested" and reviewer.is_named_by(event)
    ]
    if not requests:
        raise GhError(
            f"no review request event found for {reviewer.login} or a listed team on {ref.place}#{ref.number}"
        )
    requested_at = max(requests)
    reviews = messages_from(gh.reviews(ref.owner, ref.repo, ref.number))
    reviewed = any(same_login(review.login, reviewer.login) and review.at > requested_at for review in reviews)
    resolved = reviewed or not still_requested(gh, ref, reviewer)
    return Standing(requested_at, requested_at, ReportedState.RESOLVED if resolved else ReportedState.WAITING)


def still_requested(gh: Gh, ref: Ref, reviewer: Reviewer) -> bool:
    return reviewer.is_among(*gh.requested_reviewers(ref.owner, ref.repo, ref.number))


def searches(owner_login: str, teams: Sequence[str], watermark: datetime) -> list[tuple[Kind, str]]:
    since = watermark.astimezone(UTC).date().isoformat()
    return [
        (Kind.FEEDBACK, f"is:pr is:open author:{owner_login}"),
        (Kind.REVIEW_REQUEST, f"is:pr is:open user-review-requested:{owner_login}"),
        *((Kind.REVIEW_REQUEST, f"is:pr is:open team-review-requested:{team}") for team in teams),
        (Kind.MENTION, f"mentions:{owner_login} updated:>={since}"),
    ]


def stored_item(stored: LedgerItem, state: ReportedState) -> Item:
    return Item(
        key=stored.key,
        item_kind=stored.item_kind,
        link=stored.link,
        place=stored.place,
        waiting_since=stored.waiting_since,
        last_activity_at=stored.last_activity_at,
        state=state,
        needed_action=stored.needed_action,
    )


def is_settled(gh: Gh, host: str, stored: LedgerItem, reviewer: Reviewer) -> bool:
    if stored.link is None:
        raise GhError(f"{stored.key} has no link to look up")
    ref = parse_ref(stored.link)
    if ref.host.casefold() != host.casefold():
        return False
    issue = gh.issue(ref.owner, ref.repo, ref.number)
    if issue is None or issue["state"] != "open":
        return True
    match Kind(stored.item_kind):
        case Kind.FEEDBACK | Kind.MENTION:
            return False
        case Kind.REVIEW_REQUEST:
            return not still_requested(gh, ref, reviewer)


class GitHubSource:
    def __init__(self, run: RunFunction = run_contained) -> None:
        self._run = run

    def collect(self, ctx: CollectContext) -> SourceReport:
        host = cast(str, ctx.source.options.get("host", DEFAULT_HOST))
        try:
            return Checked(ctx.now, tuple(self._items(Gh(host, self._run), host, ctx)))
        except GhError as error:
            return Failed(ctx.now, FailReason.TOOL_ERROR, one_line(str(error)))

    def _items(self, gh: Gh, host: str, ctx: CollectContext) -> list[Item]:
        teams = cast(tuple[str, ...], ctx.source.options.get("teams", ()))
        reviewer = Reviewer(ctx.owner["github_login"], frozenset(team.rpartition("/")[2].casefold() for team in teams))
        found = self._search_hits(gh, ctx, teams)
        seen = [item for kind, hit in found.values() if (item := self._item(gh, ctx, kind, hit, reviewer))]
        unseen = [stored for stored in ctx.recheck if stored.key not in found]
        rechecked = [
            stored_item(
                stored, ReportedState.RESOLVED if is_settled(gh, host, stored, reviewer) else ReportedState.WAITING
            )
            for stored in unseen
        ]
        return [*seen, *rechecked]

    def _search_hits(self, gh: Gh, ctx: CollectContext, teams: Sequence[str]) -> dict[str, tuple[Kind, Hit]]:
        found: dict[str, tuple[Kind, Hit]] = {}
        for kind, query in searches(ctx.owner["github_login"], teams, ctx.watermark):
            for raw in gh.search(query):
                hit = hit_from(raw)
                if kind is Kind.MENTION and not (hit.is_open and hit.updated_at >= ctx.watermark):
                    continue
                found.setdefault(f"{ctx.spec.key_prefix}{hit.url}", (kind, hit))
        return found

    def _item(self, gh: Gh, ctx: CollectContext, kind: Kind, hit: Hit, reviewer: Reviewer) -> Item | None:
        ref = hit.ref
        match kind:
            case Kind.FEEDBACK | Kind.MENTION:
                raw_comments = gh.comments(ref.owner, ref.repo, ref.number, pull_request=hit.is_pull_request)
                standing = standing_of([hit.opening, *messages_from(raw_comments)], reviewer.login)
            case Kind.REVIEW_REQUEST:
                standing = review_standing(gh, hit, reviewer)
        if standing is None:
            return None
        return Item(
            key=f"{ctx.spec.key_prefix}{hit.url}",
            item_kind=ItemKind(kind),
            link=hit.url,
            place=ref.shown_place,
            waiting_since=standing.waiting_since,
            last_activity_at=standing.last_activity_at,
            state=standing.state,
            needed_action=NEEDED_ACTION[kind],
        )


SOURCE = GitHubSource()
