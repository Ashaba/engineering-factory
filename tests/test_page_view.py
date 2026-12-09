import re
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from engineering_factory.config import MachineConfig, SourceConfig, WorkingWindow
from engineering_factory.ledger import AGED_OUT_SHOWN, Ledger, LedgerItem, SourceStatus
from engineering_factory.page.view import (
    LocalClock,
    PageSection,
    PageView,
    RowView,
    build_view,
    format_age,
    is_stale,
    link_text,
    render,
    row_state,
    section_label,
)
from engineering_factory.paths import FactoryPaths
from engineering_factory.report import Failed
from engineering_factory.sources import SourceSpec, load_sources
from engineering_factory.spend import SpendLedger
from engineering_factory.store import StateError
from engineering_factory.tick import TICK_INTERVAL, TickOutcome, TickRecord, save_tick
from engineering_factory.types import (
    AgentName,
    FailReason,
    ItemKind,
    ItemState,
    Known,
    RowState,
    SourceName,
    Unknown,
)

CHICAGO = ZoneInfo("America/Chicago")
GITHUB = SourceName("github")
SLACK = SourceName("slack")
NOW = datetime(2026, 12, 8, 21, 4, tzinfo=UTC)  # 15:04 in Chicago, a Tuesday
SPECS: dict[SourceName, SourceSpec] = load_sources()


def source_config(name: SourceName, agent: AgentName | None = None) -> SourceConfig:
    return SourceConfig(name, agent, 15, (), None, (), {})


def make_config(*names: SourceName) -> MachineConfig:
    return MachineConfig(
        persona_path=Path("persona"),
        time_zone=CHICAGO,
        working_window=WorkingWindow(frozenset(range(5)), time(6, 30), time(18, 0)),
        monthly_usd=300.0,
        page_port=8765,
        owner={},
        agents={},
        sources={name: source_config(name) for name in names},
    )


CFG = make_config(GITHUB, SLACK)


def local(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=CHICAGO)


def item(
    key: str = "github:o/r#1",
    *,
    source: SourceName = GITHUB,
    kind: str = "github_review_request",
    link: str | None = "https://github.com/o/r/pull/12",
    place: str = "o/r",
    needed_action: str = "Review the change",
    waited: timedelta = timedelta(hours=5),
    state: ItemState = ItemState.OPEN,
    checked_ago: timedelta = timedelta(minutes=4),
    closed_ago: timedelta | None = None,
) -> LedgerItem:
    return LedgerItem(
        key=key,
        source=source,
        item_kind=ItemKind(kind),
        link=link,
        place=place,
        waiting_since=NOW - waited,
        last_activity_at=NOW - waited,
        needed_action=needed_action,
        state=state,
        last_checked_at=NOW - checked_ago,
        closed_at=None if closed_ago is None else NOW - closed_ago,
    )


def aged_out(
    key: str = "slack:C0000000000:9", *, days: int = 2, closed_ago: timedelta = timedelta(days=1)
) -> LedgerItem:
    return item(
        key,
        source=SLACK,
        kind="slack_mention",
        waited=timedelta(days=days),
        state=ItemState.AGED_OUT,
        closed_ago=closed_ago,
    )


def tick_record(finished: datetime, outcome: TickOutcome = TickOutcome.OK, detail: str = "") -> TickRecord:
    return TickRecord(finished - timedelta(minutes=1), finished, outcome, detail)


def checked_status(at: datetime = NOW - timedelta(minutes=4)) -> SourceStatus:
    return SourceStatus(at, at, None, None)


def failed_status(
    reason: FailReason = FailReason.AUTH_REQUIRED, at: datetime = NOW - timedelta(minutes=30)
) -> SourceStatus:
    return SourceStatus(at, None, Failed(at, reason, "signed out"), AgentName.CLAUDE_CODE)


@pytest.fixture
def paths(tmp_path: Path) -> FactoryPaths:
    factory_paths = FactoryPaths(tmp_path)
    factory_paths.ensure()
    return factory_paths


def write_state(
    paths: FactoryPaths,
    items: list[LedgerItem] | None = None,
    statuses: dict[SourceName, SourceStatus] | None = None,
    tick: TickRecord | None = None,
) -> None:
    Ledger(paths.ledger_file, {entry.key: entry for entry in items or []}, statuses or {}).save()
    if tick is not None:
        save_tick(paths.tick_file, tick)


def view_with(
    paths: FactoryPaths,
    items: list[LedgerItem] | None = None,
    statuses: dict[SourceName, SourceStatus] | None = None,
    tick: TickRecord | None = None,
    cfg: MachineConfig = CFG,
    now: datetime = NOW,
) -> PageView:
    write_state(paths, items, statuses, tick)
    return build_view(paths, cfg, SPECS, now)


def rows_of(view: PageView, label: str) -> tuple[RowView, ...]:
    return {section.label: section.rows for section in view.sections}[label]


# --- helpers ---


def test_format_age() -> None:
    ages = [timedelta(minutes=40), timedelta(hours=5), timedelta(days=2, hours=3)]
    assert [format_age(age) for age in ages] == ["40m", "5h", "2d"]


def test_format_age_boundaries() -> None:
    assert [format_age(timedelta(minutes=59)), format_age(timedelta(hours=1)), format_age(timedelta(hours=23))] == [
        "59m",
        "1h",
        "23h",
    ]
    assert format_age(timedelta(hours=24)) == "1d"


def test_format_age_clamps_a_wait_that_starts_in_the_future_to_zero() -> None:
    assert format_age(timedelta(seconds=-30)) == "0m"
    assert format_age(timedelta(minutes=-4)) == "0m"


def test_row_waiting_since_just_after_now_shows_zero(paths: FactoryPaths) -> None:
    view = view_with(paths, [item(waited=timedelta(minutes=-2))])
    assert rows_of(view, "Under a day")[0].waited == "0m"


def test_link_text() -> None:
    assert link_text("https://github.com/o/r/pull/12") == "PR #12"
    assert link_text("https://github.com/o/r/issues/7") == "issue #7"
    assert link_text("https://example.slack.com/archives/C0000000000/p1") == "open"
    assert link_text("https://github.com/o/r/pull/notanumber") == "open"


def test_section_labels() -> None:
    assert [section_label(section) for section in PageSection] == ["Waiting over a day", "Under a day", "No reply seen"]


def test_row_state_waiting() -> None:
    assert row_state(item(), checked_status()) is RowState.WAITING
    assert row_state(item(), None) is RowState.WAITING


def test_row_state_not_rechecked_when_a_successful_check_left_the_item_out() -> None:
    assert row_state(item(checked_ago=timedelta(hours=2)), checked_status()) is RowState.NOT_RECHECKED


def test_row_state_waiting_when_the_check_reported_the_item() -> None:
    assert row_state(item(checked_ago=timedelta(minutes=4)), checked_status()) is RowState.WAITING


def test_row_state_not_rechecked_when_failure_is_newer_than_the_check() -> None:
    assert row_state(item(checked_ago=timedelta(hours=2)), failed_status()) is RowState.NOT_RECHECKED


def test_row_state_waiting_when_failure_is_older_than_the_check() -> None:
    assert row_state(item(checked_ago=timedelta(minutes=1)), failed_status()) is RowState.WAITING


def test_row_state_aged_out_wins_over_a_failed_source() -> None:
    assert row_state(aged_out(), failed_status()) is RowState.AGED_OUT


# --- rows and sections ---


def test_sections_by_wait(paths: FactoryPaths) -> None:
    view = view_with(
        paths,
        [
            item("github:o/r#1", waited=timedelta(hours=30)),
            item("github:o/r#2", waited=timedelta(hours=5)),
            aged_out(),
        ],
    )
    assert [section.label for section in view.sections] == ["Waiting over a day", "Under a day", "No reply seen"]


def test_exactly_a_day_is_over_a_day(paths: FactoryPaths) -> None:
    view = view_with(paths, [item(waited=timedelta(hours=24))])
    assert [section.label for section in view.sections] == ["Waiting over a day"]


def test_empty_section_left_out(paths: FactoryPaths) -> None:
    view = view_with(paths, [item(waited=timedelta(hours=5))])
    assert [section.label for section in view.sections] == ["Under a day"]


def test_no_items_means_no_sections(paths: FactoryPaths) -> None:
    assert view_with(paths).sections == ()


def test_rows_oldest_first(paths: FactoryPaths) -> None:
    view = view_with(
        paths,
        [
            item("github:o/r#1", needed_action="newest", waited=timedelta(hours=1)),
            item("github:o/r#2", needed_action="oldest", waited=timedelta(hours=9)),
            item("github:o/r#3", needed_action="middle", waited=timedelta(hours=4)),
        ],
    )
    assert [row.needed_action for row in rows_of(view, "Under a day")] == ["oldest", "middle", "newest"]


def test_row_fields(paths: FactoryPaths) -> None:
    view = view_with(paths, [item(waited=timedelta(hours=30))])
    assert rows_of(view, "Waiting over a day") == (
        RowView(
            kind_label="Review request",
            place="o/r",
            needed_action="Review the change",
            waited="1d",
            link="https://github.com/o/r/pull/12",
            link_text="PR #12",
            state=RowState.WAITING,
            marker=None,
        ),
    )


def test_row_without_a_link(paths: FactoryPaths) -> None:
    view = view_with(paths, [item(link=None)])
    row = rows_of(view, "Under a day")[0]
    assert row.link is None
    assert 'href="' not in render(view, None).split("<main")[1]


def test_unknown_item_kind_uses_the_raw_kind(paths: FactoryPaths) -> None:
    view = view_with(paths, [item(kind="retired_kind")])
    assert rows_of(view, "Under a day")[0].kind_label == "retired_kind"


def test_item_from_a_source_that_is_gone_uses_the_raw_kind(paths: FactoryPaths) -> None:
    view = view_with(paths, [item(source=SourceName("gone"), kind="gone_kind")])
    assert rows_of(view, "Under a day")[0].kind_label == "gone_kind"


def test_not_rechecked_marker(paths: FactoryPaths) -> None:
    stale_check = item(source=SLACK, kind="slack_ask", checked_ago=timedelta(hours=2))
    view = view_with(paths, [stale_check], {SLACK: failed_status()})
    row = rows_of(view, "Under a day")[0]
    assert row.state is RowState.NOT_RECHECKED
    assert row.marker == "not rechecked since 13:04"


def test_open_item_left_out_of_a_checked_report_shows_not_rechecked(paths: FactoryPaths) -> None:
    left_out = item(source=SLACK, kind="slack_ask", checked_ago=timedelta(hours=2))
    view = view_with(paths, [left_out], {SLACK: checked_status()})
    row = rows_of(view, "Under a day")[0]
    assert row.state is RowState.NOT_RECHECKED
    assert row.marker == "not rechecked since 13:04"


def test_failed_report_with_an_early_time_still_marks_every_open_row(paths: FactoryPaths) -> None:
    checked_at = local(8, 13, 0)
    rows = [
        item("slack:C0000000000:1", source=SLACK, kind="slack_ask", checked_ago=NOW - checked_at),
        item("slack:C0000000000:2", source=SLACK, kind="slack_ask", checked_ago=NOW - checked_at),
    ]
    ledger = Ledger(paths.ledger_file, {row.key: row for row in rows}, {})
    attempt = local(8, 14, 30)
    agent_written = local(8, 9, 30)
    ledger.apply(SLACK, Failed(agent_written, FailReason.AUTH_REQUIRED, "signed out"), AgentName.CLAUDE_CODE, attempt)
    ledger.save()

    view = build_view(paths, make_config(SLACK), SPECS, NOW)

    assert [row.state for row in rows_of(view, "Under a day")] == [RowState.NOT_RECHECKED] * 2
    assert view.sources[0].text == "✗ auth_required at 14:30, rows not rechecked since 13:00"


def test_aged_out_marker_and_state(paths: FactoryPaths) -> None:
    view = view_with(paths, [aged_out()])
    row = rows_of(view, "No reply seen")[0]
    assert (row.state, row.marker, row.waited) == (RowState.AGED_OUT, "no reply seen", "2d")


def test_aged_out_hidden_after_seven_days(paths: FactoryPaths) -> None:
    shown = aged_out("slack:C0000000000:1", closed_ago=AGED_OUT_SHOWN - timedelta(minutes=1))
    hidden = aged_out("slack:C0000000000:2", closed_ago=AGED_OUT_SHOWN)
    view = view_with(paths, [shown, hidden])
    assert len(rows_of(view, "No reply seen")) == 1


def test_resolved_not_shown(paths: FactoryPaths) -> None:
    resolved = item(state=ItemState.RESOLVED, closed_ago=timedelta(minutes=5))
    assert view_with(paths, [resolved]).sections == ()


# --- staleness and the banner ---


def tick_yesterday_18_00() -> TickRecord:
    return tick_record(local(7, 18))


def test_not_stale_first_tick_of_morning() -> None:
    assert not is_stale(tick_yesterday_18_00(), CFG, local(8, 6, 31))


def test_stale_when_morning_tick_missing() -> None:
    assert is_stale(tick_yesterday_18_00(), CFG, local(8, 7, 5))


def test_stale_boundary_is_more_than_two_intervals() -> None:
    finished = local(8, 10, 0)
    assert not is_stale(tick_record(finished), CFG, finished + 2 * TICK_INTERVAL)
    assert is_stale(tick_record(finished), CFG, finished + 2 * TICK_INTERVAL + timedelta(seconds=1))


def test_never_stale_outside_window() -> None:
    assert not is_stale(tick_yesterday_18_00(), CFG, local(8, 5, 0))
    assert not is_stale(tick_record(local(5, 10)), CFG, local(5, 12))  # Saturday
    assert not is_stale(None, CFG, local(8, 19))


def test_no_tick_is_stale_once_the_window_has_run_two_intervals() -> None:
    assert not is_stale(None, CFG, local(8, 6, 40))
    assert is_stale(None, CFG, local(8, 7, 5))


def test_no_tick_yet_banner(paths: FactoryPaths) -> None:
    view = view_with(paths, now=local(8, 9))
    assert view.stale_banner == "no tick has finished yet"


def test_stale_banner_names_the_last_tick(paths: FactoryPaths) -> None:
    finished = local(8, 8)
    view = view_with(paths, tick=tick_record(finished, TickOutcome.FAILED, "config error"), now=local(8, 9))
    assert view.stale_banner == "stale since 08:00: last tick failed: config error"


def test_stale_banner_without_detail(paths: FactoryPaths) -> None:
    view = view_with(paths, tick=tick_record(local(8, 8)), now=local(8, 9))
    assert view.stale_banner == "stale since 08:00: last tick ok"


def test_no_banner_when_fresh(paths: FactoryPaths) -> None:
    view = view_with(paths, tick=tick_record(NOW - timedelta(minutes=4)))
    assert view.stale_banner is None


def test_updated_and_next_tick_show_in_the_machine_time_zone(paths: FactoryPaths) -> None:
    view = view_with(paths, tick=tick_record(NOW - timedelta(minutes=4)))
    assert view.updated == "15:04"
    assert view.next_tick == "15:14"  # started 14:59 plus 15 minutes, in Chicago time


def test_next_tick_is_none_outside_the_window(paths: FactoryPaths) -> None:
    view = view_with(paths, tick=tick_record(local(8, 17, 50)), now=local(8, 19))
    assert view.next_tick is None


def test_next_tick_is_none_without_a_tick(paths: FactoryPaths) -> None:
    assert view_with(paths).next_tick is None


# --- side rail and health ---


def test_rail_lists_configured_sources_in_config_order(paths: FactoryPaths) -> None:
    view = view_with(
        paths, statuses={GITHUB: checked_status(), SLACK: checked_status()}, cfg=make_config(SLACK, GITHUB)
    )
    assert [source.name for source in view.sources] == ["slack", "github"]


def test_rail_leaves_out_unconfigured_sources(paths: FactoryPaths) -> None:
    view = view_with(paths, statuses={GITHUB: checked_status(), SLACK: checked_status()}, cfg=make_config(GITHUB))
    assert [source.name for source in view.sources] == ["github"]


def test_source_without_a_status_is_not_checked_yet(paths: FactoryPaths) -> None:
    view = view_with(paths, cfg=make_config(GITHUB))
    assert view.sources[0].ok is False
    assert view.sources[0].text == "not checked yet"


def test_checked_source_rail_text(paths: FactoryPaths) -> None:
    view = view_with(paths, statuses={GITHUB: checked_status(local(8, 15, 0))}, cfg=make_config(GITHUB))
    assert (view.sources[0].ok, view.sources[0].text) == (True, "✓ 15:00")


def test_failed_source_rail_text(paths: FactoryPaths) -> None:
    open_row = item(source=SLACK, kind="slack_ask", checked_ago=timedelta(hours=2))
    failure_at = local(8, 14, 30)
    view = view_with(paths, [open_row], {SLACK: failed_status(at=failure_at)}, cfg=make_config(SLACK))
    assert (view.sources[0].ok, view.sources[0].text) == (
        False,
        "✗ auth_required at 14:30, rows not rechecked since 13:04",
    )


def test_failed_source_without_open_rows_has_no_since(paths: FactoryPaths) -> None:
    view = view_with(paths, statuses={SLACK: failed_status(at=local(8, 14, 30))}, cfg=make_config(SLACK))
    assert view.sources[0].text == "✗ auth_required at 14:30"


def test_failed_source_since_is_the_oldest_open_row_check(paths: FactoryPaths) -> None:
    rows = [
        item("slack:C0000000000:1", source=SLACK, checked_ago=timedelta(hours=1)),
        item("slack:C0000000000:2", source=SLACK, checked_ago=timedelta(hours=3)),
        aged_out("slack:C0000000000:3", closed_ago=timedelta(hours=1)),
    ]
    view = view_with(paths, rows, {SLACK: failed_status(at=local(8, 14, 30))}, cfg=make_config(SLACK))
    assert view.sources[0].text.endswith("rows not rechecked since 12:04")


def test_spend_health_lines(paths: FactoryPaths) -> None:
    spend = SpendLedger.load(paths.spend_file)
    spend.record(Known(12.4), NOW - timedelta(days=1))
    for _ in range(6):
        spend.record(Unknown(), NOW - timedelta(hours=2))
    spend.record(Known(99.0), NOW - timedelta(days=40))
    spend.save()
    view = view_with(paths, tick=tick_record(NOW - timedelta(minutes=4)))
    assert view.health == ("last tick 15:00 ok", "$12.40 known", "6 runs cost unknown")


def test_health_without_unknown_runs_or_tick(paths: FactoryPaths) -> None:
    assert view_with(paths).health == ("no tick has finished yet", "$0.00 known")


# --- state files ---


def test_missing_state_files_mean_empty_state(paths: FactoryPaths) -> None:
    view = build_view(paths, CFG, SPECS, local(8, 6, 40))
    assert view.sections == ()
    assert view.stale_banner is None


@pytest.mark.parametrize("name", ["ledger_file", "spend_file", "tick_file"])
def test_corrupt_state_file_raises(paths: FactoryPaths, name: str) -> None:
    getattr(paths, name).write_text("{not json")
    with pytest.raises(StateError):
        build_view(paths, CFG, SPECS, NOW)


# --- render ---


def sample_view(paths: FactoryPaths) -> PageView:
    rows = [
        item("github:o/r#1", waited=timedelta(hours=30)),
        item("slack:C0000000000:1", source=SLACK, kind="slack_ask", place="DM", checked_ago=timedelta(hours=2)),
        aged_out(),
    ]
    statuses = {GITHUB: checked_status(), SLACK: failed_status()}
    return view_with(paths, rows, statuses, tick_record(NOW - timedelta(minutes=4)))


def test_render_shows_the_parts(paths: FactoryPaths) -> None:
    html = render(sample_view(paths), None)
    for expected in (
        "Waiting over a day",
        "Under a day",
        "No reply seen",
        "Review request",
        "PR #12",
        "✓",
        "✗ auth_required",
        "not rechecked since",
        "updated 15:04",
        "next tick ~15:14",
        "$0.00 known",
    ):
        assert expected in html


def test_render_shows_the_banner(paths: FactoryPaths) -> None:
    view = view_with(paths, tick=tick_record(local(8, 8), TickOutcome.FAILED, "config error"), now=local(8, 9))
    assert "stale since 08:00: last tick failed: config error" in render(view, None)


def test_script_in_text_is_escaped(paths: FactoryPaths) -> None:
    hostile = item(needed_action="<script>x</script>", place="<b>DM</b>")
    html = render(view_with(paths, [hostile]), None)
    assert "<script>x" not in html
    assert "&lt;script&gt;" in html
    assert "<b>DM" not in html


def test_link_with_a_quote_is_escaped_in_the_attribute(paths: FactoryPaths) -> None:
    hostile = item(link='https://github.com/o/r/pull/1"onmouseover="x\'y')
    html = render(view_with(paths, [hostile]), None)
    assert '"onmouseover="' not in html
    assert "&#34;onmouseover=&#34;x&#39;y" in html


def test_hostile_values_cannot_open_a_new_tag_in_any_field(paths: FactoryPaths) -> None:
    payload = '"><img src=x onerror=alert(1)>'
    hostile = item(place=payload, needed_action=payload, link="https://github.com/o/r/pull/1" + payload)
    html = render(view_with(paths, [hostile]), None)
    assert "<img" not in html


def test_failure_text_in_the_rail_is_escaped(paths: FactoryPaths) -> None:
    view = replace(view_with(paths), sources=(replace(sample_view(paths).sources[0], text="<i>x</i>"),))
    assert "<i>x" not in render(view, None)


def test_no_script_and_no_external_assets(paths: FactoryPaths) -> None:
    html = render(sample_view(paths), None)
    assert "<script" not in html.lower()
    assert "<link" not in html.lower()
    assert "@import" not in html
    assert "url(" not in html
    assert "src=" not in html
    hrefs = re.findall(r'href="([^"]*)"', html)
    assert hrefs
    assert all(href.startswith("https://") for href in hrefs)


def test_every_style_is_inline_in_the_page(paths: FactoryPaths) -> None:
    html = render(sample_view(paths), None)
    assert html.count("<style>") == 1


def test_no_em_dash(paths: FactoryPaths) -> None:
    assert "—" not in render(sample_view(paths), None)
    assert "—" not in render(None, "state unreadable: ledger.json")


def test_error_panel(paths: FactoryPaths) -> None:
    html = render(None, "state unreadable: ledger.json")
    assert "state unreadable" in html
    assert "Sources" not in html
    assert "<h1>Status</h1>" in html


def test_error_text_is_escaped() -> None:
    assert "<b>" not in render(None, "<b>bad</b>")


def test_render_needs_a_view_or_an_error() -> None:
    with pytest.raises(ValueError):
        render(None, None)


def test_empty_page_of_checked_sources_says_nothing_is_waiting(paths: FactoryPaths) -> None:
    statuses = {GITHUB: checked_status(), SLACK: checked_status()}
    view = view_with(paths, statuses=statuses, tick=tick_record(NOW - timedelta(minutes=4)))
    assert view.empty_message == "Nothing is waiting on you."
    assert "Nothing is waiting on you." in render(view, None)


def test_empty_page_of_unchecked_sources_does_not_say_nothing_is_waiting(paths: FactoryPaths) -> None:
    view = view_with(paths, tick=tick_record(NOW - timedelta(minutes=4)))
    html = render(view, None)
    assert view.empty_message == "No items to show. See Sources."
    assert "No items to show. See Sources." in html
    assert "Nothing is waiting" not in html


def test_empty_page_with_one_failed_source_does_not_say_nothing_is_waiting(paths: FactoryPaths) -> None:
    statuses = {GITHUB: checked_status(), SLACK: failed_status()}
    view = view_with(paths, statuses=statuses, tick=tick_record(NOW - timedelta(minutes=4)))
    assert view.empty_message == "No items to show. See Sources."


def test_empty_page_with_no_configured_sources_does_not_say_nothing_is_waiting(paths: FactoryPaths) -> None:
    view = view_with(paths, tick=tick_record(NOW - timedelta(minutes=4)), cfg=make_config())
    assert view.empty_message == "No items to show. See Sources."


def test_empty_page_with_checked_sources_but_a_failed_tick_does_not_say_nothing_is_waiting(paths: FactoryPaths) -> None:
    statuses = {GITHUB: checked_status(), SLACK: checked_status()}
    view = view_with(paths, statuses=statuses, tick=tick_record(NOW - timedelta(minutes=1), TickOutcome.FAILED, "boom"))
    assert view.empty_message == "No items to show. See Sources."


def test_empty_page_with_checked_sources_but_stale_does_not_say_nothing_is_waiting(paths: FactoryPaths) -> None:
    statuses = {GITHUB: checked_status(), SLACK: checked_status()}
    view = view_with(paths, statuses=statuses, tick=tick_record(local(8, 8)), now=local(8, 9))
    assert view.empty_message == "No items to show. See Sources."


def test_failed_tick_shows_a_banner_with_its_detail(paths: FactoryPaths) -> None:
    view = view_with(paths, tick=tick_record(NOW - timedelta(minutes=1), TickOutcome.FAILED, "config error"))
    assert view.stale_banner == "last tick failed at 15:03: config error"
    assert "last tick failed at 15:03: config error" in render(view, None)


def test_failed_tick_banner_without_detail(paths: FactoryPaths) -> None:
    view = view_with(paths, tick=tick_record(NOW - timedelta(minutes=1), TickOutcome.FAILED))
    assert view.stale_banner == "last tick failed at 15:03"


def test_failed_tick_banner_shows_outside_the_window(paths: FactoryPaths) -> None:
    view = view_with(paths, tick=tick_record(local(8, 19), TickOutcome.FAILED, "crash"), now=local(8, 19, 5))
    assert view.stale_banner == "last tick failed at 19:00: crash"


def test_stale_and_failed_tick_shows_the_stale_form(paths: FactoryPaths) -> None:
    view = view_with(paths, tick=tick_record(local(8, 8), TickOutcome.FAILED, "config error"), now=local(8, 9))
    assert view.stale_banner == "stale since 08:00: last tick failed: config error"


def test_partial_tick_shows_no_banner(paths: FactoryPaths) -> None:
    view = view_with(paths, tick=tick_record(NOW - timedelta(minutes=1), TickOutcome.PARTIAL, "slack failed"))
    assert view.stale_banner is None


# --- times from another day ---


def test_time_from_today_is_plain() -> None:
    assert LocalClock(local(8, 15), CHICAGO).show(local(8, 6, 30)) == "06:30"


def test_time_from_a_recent_day_carries_the_weekday() -> None:
    assert LocalClock(local(8, 9), CHICAGO).show(local(4, 18)) == "Fri 18:00"
    assert LocalClock(local(8, 9), CHICAGO).show(local(7, 18)) == "Mon 18:00"


def test_time_older_than_six_days_carries_the_date() -> None:
    assert LocalClock(local(11, 9), CHICAGO).show(local(4, 18)) == "Fri 2026-12-04 18:00"
    assert LocalClock(local(10, 18), CHICAGO).show(local(4, 18)) == "Fri 18:00"


def test_today_is_judged_in_the_machine_time_zone() -> None:
    late = datetime(2026, 12, 9, 2, 0, tzinfo=UTC)  # still Dec 8 in Chicago
    assert LocalClock(late, CHICAGO).show(late - timedelta(hours=1)) == "19:00"


def test_stale_banner_health_and_rail_carry_the_weekday(paths: FactoryPaths) -> None:
    friday_failure = local(4, 18)
    friday_check = local(4, 17)
    row = item(source=SLACK, kind="slack_ask", checked_ago=NOW - friday_check)
    view = view_with(
        paths, [row], {SLACK: failed_status(at=friday_failure)}, tick_record(friday_failure), make_config(SLACK)
    )
    assert view.stale_banner == "stale since Fri 18:00: last tick ok"
    assert view.health[0] == "last tick Fri 18:00 ok"
    assert view.sources[0].text == "✗ auth_required at Fri 18:00, rows not rechecked since Fri 17:00"
    assert rows_of(view, "Under a day")[0].marker == "not rechecked since Fri 17:00"


def test_next_tick_is_none_when_already_past(paths: FactoryPaths) -> None:
    long_tick = TickRecord(NOW - timedelta(minutes=20), NOW - timedelta(minutes=1), TickOutcome.OK, "")
    assert view_with(paths, tick=long_tick).next_tick is None


def test_over_a_day_style_keys_on_the_section_not_its_label(paths: FactoryPaths) -> None:
    view = view_with(paths, [item(waited=timedelta(hours=30)), item("github:o/r#2", waited=timedelta(hours=2))])
    html = render(view, None)
    assert "group-over_a_day" in html
    assert "group-under_a_day" in html
    assert [section.section for section in view.sections] == [PageSection.OVER_A_DAY, PageSection.UNDER_A_DAY]


def test_one_unknown_run_is_singular(paths: FactoryPaths) -> None:
    spend = SpendLedger.load(paths.spend_file)
    spend.record(Unknown(), NOW - timedelta(hours=2))
    spend.save()
    assert view_with(paths).health[-1] == "1 run cost unknown"
