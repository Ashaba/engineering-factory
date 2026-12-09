import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from jinja2 import Environment, PackageLoader, StrictUndefined

from engineering_factory.config import MachineConfig
from engineering_factory.ledger import AGED_OUT_SHOWN, Ledger, LedgerItem, SourceStatus
from engineering_factory.paths import FactoryPaths
from engineering_factory.sources import SourceSpec
from engineering_factory.spend import SpendLedger
from engineering_factory.tick import TICK_INTERVAL, TickOutcome, TickRecord, load_tick
from engineering_factory.types import ItemState, RowState, SourceName

TEMPLATE_NAME = "page.html.j2"
OVER_A_DAY_AFTER = timedelta(hours=24)
STALE_AFTER = 2 * TICK_INTERVAL
WEEKDAY_SHOWN_FOR = timedelta(days=6)
PULL_PATH = re.compile(r"/pull/(\d+)(?:/|$)")
ISSUE_PATH = re.compile(r"/issues/(\d+)(?:/|$)")

ENVIRONMENT = Environment(
    loader=PackageLoader("engineering_factory", "page"),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


class PageSection(StrEnum):
    OVER_A_DAY = "over_a_day"
    UNDER_A_DAY = "under_a_day"
    NO_REPLY_SEEN = "no_reply_seen"


def section_label(section: PageSection) -> str:
    match section:
        case PageSection.OVER_A_DAY:
            return "Waiting over a day"
        case PageSection.UNDER_A_DAY:
            return "Under a day"
        case PageSection.NO_REPLY_SEEN:
            return "No reply seen"


@dataclass(frozen=True)
class RowView:
    kind_label: str
    place: str
    needed_action: str
    waited: str
    link: str | None
    link_text: str
    state: RowState
    marker: str | None


@dataclass(frozen=True)
class SourceView:
    name: str
    ok: bool
    text: str


@dataclass(frozen=True)
class SectionView:
    section: PageSection
    label: str
    rows: tuple[RowView, ...]


@dataclass(frozen=True)
class PageView:
    updated: str
    next_tick: str | None
    stale_banner: str | None
    empty_message: str
    sections: tuple[SectionView, ...]
    sources: tuple[SourceView, ...]
    health: tuple[str, ...]


@dataclass(frozen=True)
class LocalClock:
    now: datetime
    tz: ZoneInfo

    def show(self, moment: datetime) -> str:
        """HH:MM for a time from today; a time from another day carries its weekday, and its date after 6 days."""
        local = moment.astimezone(self.tz)
        clock = local.strftime("%H:%M")
        if local.date() == self.now.astimezone(self.tz).date():
            return clock
        if self.now - moment > WEEKDAY_SHOWN_FOR:
            return f"{local:%a %Y-%m-%d} {clock}"
        return f"{local:%a} {clock}"


def format_age(delta: timedelta) -> str:
    delta = max(delta, timedelta(0))
    if delta < timedelta(hours=1):
        return f"{delta // timedelta(minutes=1)}m"
    if delta < timedelta(days=1):
        return f"{delta // timedelta(hours=1)}h"
    return f"{delta.days}d"


def link_text(url: str) -> str:
    path = urlparse(url).path
    if pull := PULL_PATH.search(path):
        return f"PR #{pull[1]}"
    if issue := ISSUE_PATH.search(path):
        return f"issue #{issue[1]}"
    return "open"


def row_state(item: LedgerItem, status: SourceStatus | None) -> RowState:
    if item.state is ItemState.AGED_OUT:
        return RowState.AGED_OUT
    if status is not None and status.last_failure is not None and status.last_failure.checked_at > item.last_checked_at:
        return RowState.NOT_RECHECKED
    return RowState.WAITING


def row_marker(state: RowState, item: LedgerItem, clock: LocalClock) -> str | None:
    match state:
        case RowState.WAITING:
            return None
        case RowState.NOT_RECHECKED:
            return f"not rechecked since {clock.show(item.last_checked_at)}"
        case RowState.AGED_OUT:
            return "no reply seen"


def is_stale(tick: TickRecord | None, cfg: MachineConfig, now: datetime) -> bool:
    tz = cfg.time_zone
    if not cfg.working_window.contains(now, tz):
        return False
    window_opened = cfg.working_window.opens_on(now.astimezone(tz).date(), tz)
    last_tick_finished = window_opened if tick is None else max(tick.finished_at, window_opened)
    return now - last_tick_finished > STALE_AFTER


def with_detail(text: str, detail: str) -> str:
    return f"{text}: {detail}" if detail else text


def banner_for(tick: TickRecord | None, stale: bool, clock: LocalClock) -> str | None:
    if stale:
        if tick is None:
            return "no tick has finished yet"
        return with_detail(f"stale since {clock.show(tick.finished_at)}: last tick {tick.outcome}", tick.detail)
    if tick is not None and tick.outcome is TickOutcome.FAILED:
        return with_detail(f"last tick failed at {clock.show(tick.finished_at)}", tick.detail)
    return None


def empty_message_for(cfg: MachineConfig, statuses: Mapping[SourceName, SourceStatus], banner: str | None) -> str:
    all_checked = bool(cfg.sources) and all(
        (status := statuses.get(name)) is not None and status.last_failure is None for name in cfg.sources
    )
    return "Nothing is waiting on you." if all_checked and banner is None else "No items to show. See Sources."


def is_shown(item: LedgerItem, now: datetime) -> bool:
    match item.state:
        case ItemState.OPEN:
            return True
        case ItemState.AGED_OUT:
            return item.closed_at is not None and now - item.closed_at < AGED_OUT_SHOWN
        case ItemState.RESOLVED:
            return False


def section_of(item: LedgerItem, now: datetime) -> PageSection:
    match item.state:
        case ItemState.AGED_OUT:
            return PageSection.NO_REPLY_SEEN
        case ItemState.OPEN | ItemState.RESOLVED:
            if now - item.waiting_since >= OVER_A_DAY_AFTER:
                return PageSection.OVER_A_DAY
            return PageSection.UNDER_A_DAY


def row_view(item: LedgerItem, status: SourceStatus | None, spec: SourceSpec | None, clock: LocalClock) -> RowView:
    state = row_state(item, status)
    kind_label = item.item_kind if spec is None else spec.kinds.get(item.item_kind, item.item_kind)
    return RowView(
        kind_label=kind_label,
        place=item.place,
        needed_action=item.needed_action,
        waited=format_age(clock.now - item.waiting_since),
        link=item.link,
        link_text="" if item.link is None else link_text(item.link),
        state=state,
        marker=row_marker(state, item, clock),
    )


def build_sections(
    items: list[LedgerItem],
    statuses: Mapping[SourceName, SourceStatus],
    specs: Mapping[SourceName, SourceSpec],
    clock: LocalClock,
) -> tuple[SectionView, ...]:
    now = clock.now
    shown = sorted((item for item in items if is_shown(item, now)), key=lambda item: item.waiting_since)
    sections: list[SectionView] = []
    for section in PageSection:
        rows = tuple(
            row_view(item, statuses.get(item.source), specs.get(item.source), clock)
            for item in shown
            if section_of(item, now) is section
        )
        if rows:
            sections.append(SectionView(section, section_label(section), rows))
    return tuple(sections)


def source_view(
    name: SourceName, status: SourceStatus | None, items: list[LedgerItem], clock: LocalClock
) -> SourceView:
    if status is None:
        return SourceView(name, False, "not checked yet")
    failure = status.last_failure
    if failure is None:
        return SourceView(name, True, f"✓ {clock.show(status.last_attempt)}")
    text = f"✗ {failure.reason} at {clock.show(failure.checked_at)}"
    open_rows = [item for item in items if item.source == name and item.state is ItemState.OPEN]
    if open_rows:
        since = min(item.last_checked_at for item in open_rows)
        text += f", rows not rechecked since {clock.show(since)}"
    return SourceView(name, False, text)


def health_lines(tick: TickRecord | None, paths: FactoryPaths, clock: LocalClock) -> tuple[str, ...]:
    month = SpendLedger.load(paths.spend_file).month(clock.now, clock.tz)
    lines = [
        "no tick has finished yet" if tick is None else f"last tick {clock.show(tick.finished_at)} {tick.outcome}",
        f"${month.known_usd:.2f} known",
    ]
    match month.unknown_runs:
        case 0:
            pass
        case 1:
            lines.append("1 run cost unknown")
        case runs:
            lines.append(f"{runs} runs cost unknown")
    return tuple(lines)


def next_tick_time(tick: TickRecord | None, cfg: MachineConfig, clock: LocalClock) -> str | None:
    if tick is None or not cfg.working_window.contains(clock.now, clock.tz):
        return None
    due = tick.started_at + TICK_INTERVAL
    return clock.show(due) if due > clock.now else None


def build_view(
    paths: FactoryPaths, cfg: MachineConfig, specs: Mapping[SourceName, SourceSpec], now: datetime
) -> PageView:
    clock = LocalClock(now, cfg.time_zone)
    ledger = Ledger.load(paths.ledger_file)
    tick = load_tick(paths.tick_file)
    statuses = ledger.statuses()
    items = ledger.items()
    banner = banner_for(tick, is_stale(tick, cfg, now), clock)
    return PageView(
        updated=clock.show(now),
        next_tick=next_tick_time(tick, cfg, clock),
        stale_banner=banner,
        empty_message=empty_message_for(cfg, statuses, banner),
        sections=build_sections(items, statuses, specs, clock),
        sources=tuple(source_view(name, statuses.get(name), items, clock) for name in cfg.sources),
        health=health_lines(tick, paths, clock),
    )


def render(view: PageView | None, error: str | None) -> str:
    if view is None and error is None:
        raise ValueError("render needs a view or an error")
    return ENVIRONMENT.get_template(TEMPLATE_NAME).render(view=view, error=error)
