from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self
from zoneinfo import ZoneInfo

from engineering_factory.report import Checked, Failed, Item, SourceReport
from engineering_factory.store import (
    StateError,
    read_json,
    stored_enum,
    stored_object,
    stored_text,
    stored_time,
    write_json_atomic,
)
from engineering_factory.types import AgentName, FailReason, ItemKind, ItemState, ReportedState, SourceName
from engineering_factory.working_time import working_days_between

AGE_OUT_WORKING_DAYS = 5
AGED_OUT_SHOWN = timedelta(days=7)
PRUNE_AFTER = timedelta(days=14)


@dataclass(frozen=True)
class LedgerItem:
    key: str
    source: SourceName
    item_kind: ItemKind
    link: str | None
    place: str
    waiting_since: datetime
    last_activity_at: datetime
    needed_action: str
    state: ItemState
    last_checked_at: datetime
    closed_at: datetime | None


@dataclass(frozen=True)
class SourceStatus:
    last_attempt: datetime
    last_ok: datetime | None
    last_failure: Failed | None
    agent: AgentName | None


class Ledger:
    def __init__(self, path: Path, items: dict[str, LedgerItem], statuses: dict[SourceName, SourceStatus]) -> None:
        self._path = path
        self._items = items
        self._statuses = statuses

    @classmethod
    def load(cls, path: Path) -> Self:
        stored = read_json(path)
        if stored is None:
            return cls(path, {}, {})
        body = stored_object(stored, "ledger")
        items = {key: parse_item(key, raw) for key, raw in stored_object(body.get("items"), "ledger items").items()}
        statuses = {
            SourceName(name): parse_status(name, raw)
            for name, raw in stored_object(body.get("sources"), "ledger sources").items()
        }
        return cls(path, items, statuses)

    def save(self) -> None:
        write_json_atomic(
            self._path,
            {
                "items": {key: item_record(item) for key, item in self._items.items()},
                "sources": {name: status_record(status) for name, status in self._statuses.items()},
            },
        )

    def items(self) -> list[LedgerItem]:
        return list(self._items.values())

    def open_items(self, source: SourceName) -> list[LedgerItem]:
        return [item for item in self._items.values() if item.source == source and item.state is ItemState.OPEN]

    def status(self, source: SourceName) -> SourceStatus | None:
        return self._statuses.get(source)

    def statuses(self) -> dict[SourceName, SourceStatus]:
        return dict(self._statuses)

    def apply(self, source: SourceName, report: SourceReport, agent: AgentName | None, now: datetime) -> None:
        previous = self._statuses.get(source)
        match report:
            case Checked(items=reported):
                self._statuses[source] = SourceStatus(now, now, None, agent)
                for item in latest_per_key(reported):
                    self._apply_item(source, item, now)
            case Failed():
                last_ok = previous.last_ok if previous else None
                # Rows compare against the factory's clock, so the failure keeps the attempt time, not the agent's.
                self._statuses[source] = SourceStatus(now, last_ok, replace(report, checked_at=now), agent)

    def age_out(self, now: datetime, tz: ZoneInfo, days: frozenset[int]) -> None:
        for key, item in self._items.items():
            if item.state is not ItemState.OPEN:
                continue
            if working_days_between(item.last_activity_at, now, tz, days) >= AGE_OUT_WORKING_DAYS:
                self._items[key] = replace(item, state=ItemState.AGED_OUT, closed_at=now)

    def prune(self, now: datetime) -> None:
        self._items = {key: item for key, item in self._items.items() if not is_prunable(item, now)}

    def _apply_item(self, source: SourceName, reported: Item, now: datetime) -> None:
        known = self._items.get(reported.key)
        match reported.state:
            case ReportedState.WAITING:
                self._items[reported.key] = waiting_item(source, reported, known, now)
            case ReportedState.RESOLVED if known is not None:
                self._items[reported.key] = resolved_item(source, reported, known, now)
            case ReportedState.RESOLVED:
                pass


def latest_per_key(items: tuple[Item, ...]) -> list[Item]:
    latest: dict[str, Item] = {}
    for item in items:
        held = latest.get(item.key)
        if held is None or item.last_activity_at >= held.last_activity_at:
            latest[item.key] = item
    return list(latest.values())


def ledger_item(
    source: SourceName,
    reported: Item,
    state: ItemState,
    now: datetime,
    closed_at: datetime | None,
    last_activity_at: datetime,
) -> LedgerItem:
    return LedgerItem(
        key=reported.key,
        source=source,
        item_kind=reported.item_kind,
        link=reported.link,
        place=reported.place,
        waiting_since=reported.waiting_since,
        last_activity_at=last_activity_at,
        needed_action=reported.needed_action,
        state=state,
        last_checked_at=now,
        closed_at=closed_at,
    )


def waiting_item(source: SourceName, reported: Item, known: LedgerItem | None, now: datetime) -> LedgerItem:
    if known is None:
        return ledger_item(source, reported, ItemState.OPEN, now, None, reported.last_activity_at)
    last_activity_at = max(known.last_activity_at, reported.last_activity_at)
    if known.state is ItemState.AGED_OUT and reported.last_activity_at <= known.last_activity_at:
        return ledger_item(source, reported, ItemState.AGED_OUT, now, known.closed_at, last_activity_at)
    return ledger_item(source, reported, ItemState.OPEN, now, None, last_activity_at)


def resolved_item(source: SourceName, reported: Item, known: LedgerItem, now: datetime) -> LedgerItem:
    closed_at = known.closed_at if known.state is ItemState.RESOLVED else now
    last_activity_at = max(known.last_activity_at, reported.last_activity_at)
    return ledger_item(source, reported, ItemState.RESOLVED, now, closed_at, last_activity_at)


def is_prunable(item: LedgerItem, now: datetime) -> bool:
    if item.closed_at is None:
        return False
    return now - max(item.closed_at, item.last_checked_at) > PRUNE_AFTER


def stored_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def item_record(item: LedgerItem) -> dict[str, Any]:
    return {
        "source": item.source,
        "item_kind": item.item_kind,
        "link": item.link,
        "place": item.place,
        "waiting_since": stored_utc(item.waiting_since),
        "last_activity_at": stored_utc(item.last_activity_at),
        "needed_action": item.needed_action,
        "state": item.state,
        "last_checked_at": stored_utc(item.last_checked_at),
        "closed_at": None if item.closed_at is None else stored_utc(item.closed_at),
    }


def status_record(status: SourceStatus) -> dict[str, Any]:
    failure = status.last_failure
    return {
        "last_attempt": stored_utc(status.last_attempt),
        "last_ok": None if status.last_ok is None else stored_utc(status.last_ok),
        "last_failure": None
        if failure is None
        else {"checked_at": stored_utc(failure.checked_at), "reason": failure.reason, "detail": failure.detail},
        "agent": status.agent,
    }


def require_fields(body: dict[str, Any], expected: frozenset[str], where: str) -> None:
    if body.keys() != expected:
        raise StateError(f"{where} must hold exactly: {', '.join(sorted(expected))}")


def optional_time(value: object, where: str) -> datetime | None:
    return None if value is None else stored_time(value, where)


ITEM_FIELDS = frozenset(
    {
        "source",
        "item_kind",
        "link",
        "place",
        "waiting_since",
        "last_activity_at",
        "needed_action",
        "state",
        "last_checked_at",
        "closed_at",
    }
)
STATUS_FIELDS = frozenset({"last_attempt", "last_ok", "last_failure", "agent"})
FAILURE_FIELDS = frozenset({"checked_at", "reason", "detail"})


def parse_item(key: str, raw: object) -> LedgerItem:
    where = f"ledger item '{key}'"
    body = stored_object(raw, where)
    require_fields(body, ITEM_FIELDS, where)
    link = body["link"]
    item = LedgerItem(
        key=key,
        source=SourceName(stored_text(body["source"], f"{where}.source")),
        item_kind=ItemKind(stored_text(body["item_kind"], f"{where}.item_kind")),
        link=None if link is None else stored_text(link, f"{where}.link"),
        place=stored_text(body["place"], f"{where}.place"),
        waiting_since=stored_time(body["waiting_since"], f"{where}.waiting_since"),
        last_activity_at=stored_time(body["last_activity_at"], f"{where}.last_activity_at"),
        needed_action=stored_text(body["needed_action"], f"{where}.needed_action"),
        state=stored_enum(ItemState, body["state"], f"{where}.state"),
        last_checked_at=stored_time(body["last_checked_at"], f"{where}.last_checked_at"),
        closed_at=optional_time(body["closed_at"], f"{where}.closed_at"),
    )
    if (item.state is ItemState.OPEN) != (item.closed_at is None):
        raise StateError(f"{where}: closed_at must be null when open and set when resolved or aged out")
    return item


def parse_status(name: str, raw: object) -> SourceStatus:
    where = f"ledger source '{name}'"
    body = stored_object(raw, where)
    require_fields(body, STATUS_FIELDS, where)
    agent = body["agent"]
    return SourceStatus(
        last_attempt=stored_time(body["last_attempt"], f"{where}.last_attempt"),
        last_ok=optional_time(body["last_ok"], f"{where}.last_ok"),
        last_failure=parse_failure(body["last_failure"], f"{where}.last_failure"),
        agent=None if agent is None else stored_enum(AgentName, agent, f"{where}.agent"),
    )


def parse_failure(raw: object, where: str) -> Failed | None:
    if raw is None:
        return None
    body = stored_object(raw, where)
    require_fields(body, FAILURE_FIELDS, where)
    return Failed(
        checked_at=stored_time(body["checked_at"], f"{where}.checked_at"),
        reason=stored_enum(FailReason, body["reason"], f"{where}.reason"),
        detail=stored_text(body["detail"], f"{where}.detail"),
    )
