import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from engineering_factory.ledger import AGED_OUT_SHOWN, Ledger, LedgerItem
from engineering_factory.page.view import is_shown
from engineering_factory.report import Checked, Failed, Item
from engineering_factory.store import StateError
from engineering_factory.types import AgentName, FailReason, ItemKind, ItemState, ReportedState, SourceName

CHI = ZoneInfo("America/Chicago")
WEEKDAYS = frozenset({0, 1, 2, 3, 4})
SLACK = SourceName("slack")
GITHUB = SourceName("github")
EARLIER = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 8, 15, 10, tzinfo=UTC)
ASKED = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
REPLIED = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)


def reported(
    key: str = "slack:C0000000000:1.1",
    state: ReportedState = ReportedState.WAITING,
    last_activity_at: datetime = ASKED,
    needed_action: str = "reply",
) -> Item:
    return Item(
        key=key,
        item_kind=ItemKind("slack_ask"),
        link=None,
        place="#team",
        waiting_since=ASKED,
        last_activity_at=last_activity_at,
        state=state,
        needed_action=needed_action,
    )


def checked(*items: Item) -> Checked:
    return Checked(NOW, tuple(items))


def stored(
    key: str = "slack:C0000000000:1.1",
    state: ItemState = ItemState.OPEN,
    last_activity_at: datetime = ASKED,
    closed_at: datetime | None = None,
) -> LedgerItem:
    return LedgerItem(
        key=key,
        source=SLACK,
        item_kind=ItemKind("slack_ask"),
        link=None,
        place="#team",
        waiting_since=ASKED,
        last_activity_at=last_activity_at,
        needed_action="reply",
        state=state,
        last_checked_at=EARLIER,
        closed_at=closed_at,
    )


def ledger_with(tmp_path: Path, *items: LedgerItem) -> Ledger:
    return Ledger(tmp_path / "ledger.json", {item.key: item for item in items}, {})


def only_item(ledger: Ledger) -> LedgerItem:
    (item,) = ledger.items()
    return item


def test_weekend_and_dst_age_out(tmp_path: Path) -> None:
    quiet_since = datetime(2026, 10, 30, 10, tzinfo=CHI)
    ledger = ledger_with(tmp_path, stored(last_activity_at=quiet_since))
    ledger.age_out(datetime(2026, 11, 5, 10, tzinfo=CHI), CHI, WEEKDAYS)
    assert only_item(ledger).state is ItemState.OPEN
    ledger.age_out(datetime(2026, 11, 6, 10, tzinfo=CHI), CHI, WEEKDAYS)
    assert only_item(ledger).state is ItemState.AGED_OUT
    assert only_item(ledger).closed_at == datetime(2026, 11, 6, 10, tzinfo=CHI)


def test_only_open_items_age_out(tmp_path: Path) -> None:
    long_ago = datetime(2026, 11, 1, tzinfo=UTC)
    resolved = stored("slack:C0000000000:2.2", ItemState.RESOLVED, long_ago, closed_at=long_ago)
    ledger = ledger_with(tmp_path, resolved)
    ledger.age_out(NOW, CHI, WEEKDAYS)
    assert only_item(ledger) == resolved


def test_checked_report_opens_new_item(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path)
    ledger.apply(SLACK, checked(reported()), AgentName.CLAUDE_CODE, NOW)
    item = only_item(ledger)
    assert item.state is ItemState.OPEN
    assert item.source == SLACK
    assert item.last_checked_at == NOW
    assert item.closed_at is None
    assert ledger.open_items(SLACK) == [item]
    assert ledger.open_items(GITHUB) == []


def test_new_resolved_item_is_dropped(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path)
    ledger.apply(SLACK, checked(reported(state=ReportedState.RESOLVED)), AgentName.CLAUDE_CODE, NOW)
    assert ledger.items() == []


def test_resolved_sets_closed_at(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path, stored())
    ledger.apply(SLACK, checked(reported(state=ReportedState.RESOLVED)), AgentName.CLAUDE_CODE, NOW)
    assert only_item(ledger).state is ItemState.RESOLVED
    assert only_item(ledger).closed_at == NOW


def test_resolved_again_keeps_first_closed_at(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path, stored(state=ItemState.RESOLVED, closed_at=EARLIER))
    ledger.apply(SLACK, checked(reported(state=ReportedState.RESOLVED)), AgentName.CLAUDE_CODE, NOW)
    assert only_item(ledger).closed_at == EARLIER
    assert only_item(ledger).last_checked_at == NOW


def test_known_item_updates_every_field(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path, stored())
    ledger.apply(SLACK, checked(reported(needed_action="decide", last_activity_at=REPLIED)), None, NOW)
    item = only_item(ledger)
    assert (item.needed_action, item.last_activity_at, item.last_checked_at) == ("decide", REPLIED, NOW)


def test_resolved_item_reopens_when_waiting_again(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path, stored(state=ItemState.RESOLVED, closed_at=EARLIER))
    ledger.apply(SLACK, checked(reported()), AgentName.CLAUDE_CODE, NOW)
    assert only_item(ledger).state is ItemState.OPEN
    assert only_item(ledger).closed_at is None


def test_aged_out_reopens_on_new_activity(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path, stored(state=ItemState.AGED_OUT, closed_at=EARLIER))
    ledger.apply(SLACK, checked(reported(last_activity_at=REPLIED)), AgentName.CLAUDE_CODE, NOW)
    assert only_item(ledger).state is ItemState.OPEN
    assert only_item(ledger).closed_at is None


def test_aged_out_stays_aged_out_without_new_activity(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path, stored(state=ItemState.AGED_OUT, closed_at=EARLIER))
    ledger.apply(SLACK, checked(reported()), AgentName.CLAUDE_CODE, NOW)
    assert only_item(ledger).state is ItemState.AGED_OUT
    assert only_item(ledger).closed_at == EARLIER
    assert only_item(ledger).last_checked_at == NOW


def test_aged_out_item_resolves(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path, stored(state=ItemState.AGED_OUT, closed_at=EARLIER))
    ledger.apply(SLACK, checked(reported(state=ReportedState.RESOLVED)), AgentName.CLAUDE_CODE, NOW)
    assert only_item(ledger).state is ItemState.RESOLVED
    assert only_item(ledger).closed_at == NOW


def test_aged_out_item_reported_with_older_activity_stays_aged_out(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path, stored(state=ItemState.AGED_OUT, last_activity_at=REPLIED, closed_at=EARLIER))
    ledger.apply(SLACK, checked(reported(last_activity_at=ASKED)), AgentName.CLAUDE_CODE, NOW)
    assert only_item(ledger).state is ItemState.AGED_OUT
    assert only_item(ledger).last_activity_at == REPLIED


def test_stale_report_does_not_make_the_true_value_look_like_new_activity(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path, stored(state=ItemState.AGED_OUT, last_activity_at=REPLIED, closed_at=EARLIER))
    ledger.apply(SLACK, checked(reported(last_activity_at=ASKED)), AgentName.CLAUDE_CODE, NOW)
    ledger.apply(SLACK, checked(reported(last_activity_at=REPLIED)), AgentName.CLAUDE_CODE, NOW)
    assert only_item(ledger).state is ItemState.AGED_OUT
    assert only_item(ledger).closed_at == EARLIER


def test_open_item_reported_with_older_activity_keeps_the_newer_value(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path, stored(last_activity_at=REPLIED))
    ledger.apply(SLACK, checked(reported(last_activity_at=ASKED, needed_action="decide")), None, NOW)
    assert only_item(ledger).last_activity_at == REPLIED
    assert only_item(ledger).needed_action == "decide"


def test_resolved_item_reported_with_older_activity_keeps_the_newer_value(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path, stored(last_activity_at=REPLIED))
    ledger.apply(SLACK, checked(reported(state=ReportedState.RESOLVED, last_activity_at=ASKED)), None, NOW)
    assert only_item(ledger).last_activity_at == REPLIED


def test_unmentioned_open_item_unchanged(tmp_path: Path) -> None:
    other = stored("slack:C0000000000:9.9")
    ledger = ledger_with(tmp_path, other)
    ledger.apply(SLACK, checked(reported()), AgentName.CLAUDE_CODE, NOW)
    assert other in ledger.items()
    assert len(ledger.items()) == 2


def test_duplicate_keys_merge_latest_activity(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path)
    older = reported(needed_action="older", last_activity_at=ASKED)
    newer = reported(needed_action="newer", last_activity_at=REPLIED)
    ledger.apply(SLACK, checked(newer, older), AgentName.CLAUDE_CODE, NOW)
    assert only_item(ledger).needed_action == "newer"


def test_duplicate_keys_tie_goes_to_the_later_one(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path)
    ledger.apply(
        SLACK,
        checked(reported(needed_action="first"), reported(needed_action="second")),
        AgentName.CLAUDE_CODE,
        NOW,
    )
    assert only_item(ledger).needed_action == "second"


def test_checked_report_records_status(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path)
    ledger.apply(SLACK, checked(), AgentName.DEVIN, NOW)
    status = ledger.status(SLACK)
    assert status is not None
    assert (status.last_attempt, status.last_ok, status.last_failure, status.agent) == (NOW, NOW, None, AgentName.DEVIN)
    assert ledger.status(GITHUB) is None
    assert ledger.statuses() == {SLACK: status}


def test_failed_report_keeps_items_and_records_attempt(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path, stored())
    ledger.apply(SLACK, Checked(EARLIER, ()), AgentName.CLAUDE_CODE, EARLIER)
    before = ledger.open_items(SLACK)
    failure = Failed(NOW, FailReason.AUTH_REQUIRED, "sign-in")
    ledger.apply(SLACK, failure, AgentName.CLAUDE_CODE, NOW)
    status = ledger.status(SLACK)
    assert status is not None
    assert ledger.open_items(SLACK) == before
    assert status.last_attempt == NOW
    assert status.last_ok == EARLIER
    assert status.last_failure == failure


def test_failed_report_is_recorded_at_the_attempt_time_not_the_agent_time(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path)
    ledger.apply(SLACK, Failed(EARLIER, FailReason.AUTH_REQUIRED, "sign-in"), AgentName.CLAUDE_CODE, NOW)
    status = ledger.status(SLACK)
    assert status is not None
    assert status.last_failure == Failed(NOW, FailReason.AUTH_REQUIRED, "sign-in")


def test_failed_report_before_any_success_has_no_last_ok(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path)
    ledger.apply(SLACK, Failed(NOW, FailReason.TIMEOUT, "slow"), None, NOW)
    status = ledger.status(SLACK)
    assert status is not None
    assert status.last_ok is None
    assert status.agent is None


def test_prune_drops_closed_items_unreported_for_14_days_only(tmp_path: Path) -> None:
    day = timedelta(days=1)
    items = [
        stored("slack:C0000000000:1.1", ItemState.RESOLVED, closed_at=NOW - 15 * day),
        stored("slack:C0000000000:2.2", ItemState.AGED_OUT, closed_at=NOW - 15 * day),
        stored("slack:C0000000000:3.3", ItemState.RESOLVED, closed_at=NOW - 14 * day),
        stored("slack:C0000000000:4.4", ItemState.AGED_OUT, closed_at=NOW - 3 * day),
        stored("slack:C0000000000:5.5", ItemState.OPEN, last_activity_at=NOW - 60 * day),
    ]
    ledger = ledger_with(tmp_path, *(replace(item, last_checked_at=NOW - 15 * day) for item in items))
    ledger.prune(NOW)
    assert [item.key for item in ledger.items()] == [
        "slack:C0000000000:3.3",
        "slack:C0000000000:4.4",
        "slack:C0000000000:5.5",
    ]


def test_closed_item_the_source_still_reports_is_not_pruned(tmp_path: Path) -> None:
    day = timedelta(days=1)
    ledger = ledger_with(tmp_path, stored(state=ItemState.AGED_OUT, closed_at=NOW - 15 * day))
    ledger.apply(SLACK, checked(reported()), AgentName.CLAUDE_CODE, NOW)
    ledger.prune(NOW)
    assert [item.key for item in ledger.items()] == ["slack:C0000000000:1.1"]


def test_resolved_item_the_source_stopped_reporting_is_pruned(tmp_path: Path) -> None:
    day = timedelta(days=1)
    resolved = stored(state=ItemState.RESOLVED, closed_at=NOW - 20 * day)
    ledger = ledger_with(tmp_path, replace(resolved, last_checked_at=NOW - 15 * day))
    ledger.prune(NOW)
    assert ledger.items() == []


def test_a_stale_item_reported_every_tick_stays_one_aged_out_item(tmp_path: Path) -> None:
    ledger = ledger_with(tmp_path)
    aged_out_at: datetime | None = None
    for days_later in range(30):
        now = NOW + timedelta(days=days_later)
        ledger.apply(SLACK, checked(reported()), AgentName.CLAUDE_CODE, now)
        ledger.age_out(now, CHI, WEEKDAYS)
        ledger.prune(now)
        item = only_item(ledger)
        if item.state is ItemState.AGED_OUT and aged_out_at is None:
            aged_out_at = item.closed_at
    item = only_item(ledger)
    assert item.state is ItemState.AGED_OUT
    assert aged_out_at is not None
    assert item.closed_at == aged_out_at
    assert NOW + timedelta(days=29) - aged_out_at > AGED_OUT_SHOWN
    assert not is_shown(item, NOW + timedelta(days=29))


def test_save_and_load_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    ledger = Ledger.load(path)
    ledger.apply(
        SLACK, checked(reported(), reported("slack:C0000000000:2.2", ReportedState.RESOLVED)), AgentName.DEVIN, NOW
    )
    ledger.apply(GITHUB, Failed(NOW, FailReason.TOOL_ERROR, "gh broke"), None, NOW)
    ledger.save()
    loaded = Ledger.load(path)
    assert loaded.items() == ledger.items()
    assert loaded.statuses() == ledger.statuses()


def test_loaded_times_are_timezone_aware(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    ledger = ledger_with(tmp_path, stored(state=ItemState.RESOLVED, closed_at=EARLIER))
    ledger.apply(SLACK, Failed(NOW, FailReason.OTHER, "x"), None, NOW)
    ledger.save()
    loaded = Ledger.load(path)
    item = only_item(loaded)
    status = loaded.status(SLACK)
    assert status is not None and status.last_failure is not None
    for moment in (
        item.waiting_since,
        item.last_activity_at,
        item.last_checked_at,
        item.closed_at,
        status.last_attempt,
    ):
        assert moment is not None and moment.utcoffset() is not None
    assert status.last_failure.checked_at.utcoffset() is not None


def test_missing_ledger_is_empty(tmp_path: Path) -> None:
    ledger = Ledger.load(tmp_path / "ledger.json")
    assert ledger.items() == []
    assert ledger.statuses() == {}


def test_corrupt_ledger_raises(tmp_path: Path) -> None:
    (tmp_path / "ledger.json").write_text("{not json")
    with pytest.raises(StateError):
        Ledger.load(tmp_path / "ledger.json")


def saved_record(tmp_path: Path) -> dict[str, Any]:
    ledger = ledger_with(tmp_path, stored(state=ItemState.RESOLVED, closed_at=EARLIER))
    ledger.apply(SLACK, checked(), AgentName.DEVIN, NOW)
    ledger.save()
    return json.loads((tmp_path / "ledger.json").read_text())


def load_with(tmp_path: Path, mutate: Any) -> None:
    data = saved_record(tmp_path)
    mutate(data)
    (tmp_path / "ledger.json").write_text(json.dumps(data))
    Ledger.load(tmp_path / "ledger.json")


def first_item(data: dict[str, Any]) -> dict[str, Any]:
    return next(iter(data["items"].values()))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: first_item(data).update(last_activity_at="2026-12-07T09:00:00"),
        lambda data: first_item(data).update(state="stuck"),
        lambda data: first_item(data).pop("place"),
        lambda data: first_item(data).update(place=7),
        lambda data: first_item(data).update(closed_at="yesterday"),
        lambda data: first_item(data).update(closed_at=None),
        lambda data: first_item(data).update(state="open"),
        lambda data: first_item(data).update(state="aged_out", closed_at=None),
        lambda data: data["sources"][str(SLACK)].update(agent="gpt"),
        lambda data: data["sources"][str(SLACK)].pop("last_attempt"),
        lambda data: data.update(items=[]),
        lambda data: data.update(sources="none"),
    ],
    ids=[
        "naive-time",
        "unknown-state",
        "missing-field",
        "wrong-type",
        "bad-closed-at",
        "resolved-without-closed-at",
        "open-with-closed-at",
        "aged-out-without-closed-at",
        "unknown-agent",
        "missing-source-field",
        "items-not-object",
        "sources-not-object",
    ],
)
def test_bad_stored_record_raises(tmp_path: Path, mutate: Any) -> None:
    with pytest.raises(StateError):
        load_with(tmp_path, mutate)


def test_a_ledger_that_is_not_an_object_raises(tmp_path: Path) -> None:
    (tmp_path / "ledger.json").write_text("[]")
    with pytest.raises(StateError):
        Ledger.load(tmp_path / "ledger.json")
