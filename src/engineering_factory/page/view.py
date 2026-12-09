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
from engineering_factory.tick import TICK_INTERVAL, TickRecord, load_tick
from engineering_factory.types import ItemState, RowState, SourceName

TEMPLATE_NAME = "page.html.j2"
OVER_A_DAY_AFTER = timedelta(hours=24)
STALE_AFTER = 2 * TICK_INTERVAL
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
class PageView:
    updated: str
    next_tick: str | None
    stale_banner: str | None
    sections: tuple[tuple[str, tuple[RowView, ...]], ...]
    sources: tuple[SourceView, ...]
    health: tuple[str, ...]


def clock_time(moment: datetime, tz: ZoneInfo) -> str:
    return moment.astimezone(tz).strftime("%H:%M")


def format_age(delta: timedelta) -> str:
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


def row_marker(state: RowState, item: LedgerItem, tz: ZoneInfo) -> str | None:
    match state:
        case RowState.WAITING:
            return None
        case RowState.NOT_RECHECKED:
            return f"not rechecked since {clock_time(item.last_checked_at, tz)}"
        case RowState.AGED_OUT:
            return "no reply seen"


def is_stale(tick: TickRecord | None, cfg: MachineConfig, now: datetime) -> bool:
    tz = cfg.time_zone
    if not cfg.working_window.contains(now, tz):
        return False
    window_opened = cfg.working_window.opens_on(now.astimezone(tz).date(), tz)
    last_tick_finished = window_opened if tick is None else max(tick.finished_at, window_opened)
    return now - last_tick_finished > STALE_AFTER


def stale_banner(tick: TickRecord | None, tz: ZoneInfo) -> str:
    if tick is None:
        return "no tick has finished yet"
    banner = f"stale since {clock_time(tick.finished_at, tz)}: last tick {tick.outcome}"
    return f"{banner}: {tick.detail}" if tick.detail else banner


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


def row_view(
    item: LedgerItem, status: SourceStatus | None, spec: SourceSpec | None, now: datetime, tz: ZoneInfo
) -> RowView:
    state = row_state(item, status)
    kind_label = item.item_kind if spec is None else spec.kinds.get(item.item_kind, item.item_kind)
    return RowView(
        kind_label=kind_label,
        place=item.place,
        needed_action=item.needed_action,
        waited=format_age(now - item.waiting_since),
        link=item.link,
        link_text="" if item.link is None else link_text(item.link),
        state=state,
        marker=row_marker(state, item, tz),
    )


def build_sections(
    items: list[LedgerItem],
    statuses: Mapping[SourceName, SourceStatus],
    specs: Mapping[SourceName, SourceSpec],
    now: datetime,
    tz: ZoneInfo,
) -> tuple[tuple[str, tuple[RowView, ...]], ...]:
    shown = sorted((item for item in items if is_shown(item, now)), key=lambda item: item.waiting_since)
    sections: list[tuple[str, tuple[RowView, ...]]] = []
    for section in PageSection:
        rows = tuple(
            row_view(item, statuses.get(item.source), specs.get(item.source), now, tz)
            for item in shown
            if section_of(item, now) is section
        )
        if rows:
            sections.append((section_label(section), rows))
    return tuple(sections)


def source_view(name: SourceName, status: SourceStatus | None, items: list[LedgerItem], tz: ZoneInfo) -> SourceView:
    if status is None:
        return SourceView(name, False, "not checked yet")
    failure = status.last_failure
    if failure is None:
        return SourceView(name, True, f"✓ {clock_time(status.last_attempt, tz)}")
    text = f"✗ {failure.reason} at {clock_time(failure.checked_at, tz)}"
    open_rows = [item for item in items if item.source == name and item.state is ItemState.OPEN]
    if open_rows:
        since = min(item.last_checked_at for item in open_rows)
        text += f", rows not rechecked since {clock_time(since, tz)}"
    return SourceView(name, False, text)


def health_lines(tick: TickRecord | None, paths: FactoryPaths, now: datetime, tz: ZoneInfo) -> tuple[str, ...]:
    month = SpendLedger.load(paths.spend_file).month(now, tz)
    lines = [
        "no tick has finished yet" if tick is None else f"last tick {clock_time(tick.finished_at, tz)} {tick.outcome}",
        f"${month.known_usd:.2f} known",
    ]
    if month.unknown_runs > 0:
        lines.append(f"{month.unknown_runs} runs cost unknown")
    return tuple(lines)


def build_view(
    paths: FactoryPaths, cfg: MachineConfig, specs: Mapping[SourceName, SourceSpec], now: datetime
) -> PageView:
    tz = cfg.time_zone
    ledger = Ledger.load(paths.ledger_file)
    tick = load_tick(paths.tick_file)
    statuses = ledger.statuses()
    items = ledger.items()
    in_window = cfg.working_window.contains(now, tz)
    return PageView(
        updated=clock_time(now, tz),
        next_tick=clock_time(tick.started_at + TICK_INTERVAL, tz) if tick is not None and in_window else None,
        stale_banner=stale_banner(tick, tz) if is_stale(tick, cfg, now) else None,
        sections=build_sections(items, statuses, specs, now, tz),
        sources=tuple(source_view(name, statuses.get(name), items, tz) for name in cfg.sources),
        health=health_lines(tick, paths, now, tz),
    )


def render(view: PageView | None, error: str | None) -> str:
    if view is None and error is None:
        raise ValueError("render needs a view or an error")
    return ENVIRONMENT.get_template(TEMPLATE_NAME).render(view=view, error=error)
