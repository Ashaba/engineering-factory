from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Self
from zoneinfo import ZoneInfo

from engineering_factory.store import StateError, read_json, stored_list, stored_object, stored_time, write_json_atomic
from engineering_factory.types import Cost, Known, Unknown


@dataclass(frozen=True)
class MonthSpend:
    known_usd: float
    unknown_runs: int


@dataclass(frozen=True)
class SpendEntry:
    at: datetime
    cost: Cost


class SpendLedger:
    def __init__(self, path: Path, entries: list[SpendEntry]) -> None:
        self._path = path
        self._entries = entries

    @classmethod
    def load(cls, path: Path) -> Self:
        stored = read_json(path)
        if stored is None:
            return cls(path, [])
        runs = stored_list(stored_object(stored, "spend ledger").get("runs"), "spend ledger runs")
        return cls(path, [parse_entry(raw, f"spend ledger runs[{index}]") for index, raw in enumerate(runs)])

    def record(self, cost: Cost, at: datetime) -> None:
        self._entries.append(SpendEntry(at, cost))

    def month(self, at: datetime, tz: ZoneInfo) -> MonthSpend:
        local = at.astimezone(tz)
        known_usd = 0.0
        unknown_runs = 0
        for entry in self._entries:
            moment = entry.at.astimezone(tz)
            if (moment.year, moment.month) != (local.year, local.month):
                continue
            match entry.cost:
                case Known(usd):
                    known_usd += usd
                case Unknown():
                    unknown_runs += 1
        return MonthSpend(known_usd, unknown_runs)

    def limit_reached(self, at: datetime, tz: ZoneInfo, monthly_usd: float) -> str | None:
        known_usd = self.month(at, tz).known_usd
        if known_usd < monthly_usd:
            return None
        return f"spent ${known_usd:.2f} of ${monthly_usd:.2f} this month"

    def save(self) -> None:
        runs = [{"at": entry.at.astimezone(UTC).isoformat(), "usd": cost_usd(entry.cost)} for entry in self._entries]
        write_json_atomic(self._path, {"runs": runs})


def cost_usd(cost: Cost) -> float | None:
    match cost:
        case Known(usd):
            return usd
        case Unknown():
            return None


def parse_entry(raw: object, where: str) -> SpendEntry:
    body = stored_object(raw, where)
    if body.keys() != {"at", "usd"}:
        raise StateError(f"{where} must hold exactly 'at' and 'usd'")
    usd = body["usd"]
    if usd is None:
        cost: Cost = Unknown()
    elif isinstance(usd, int | float) and not isinstance(usd, bool):
        cost = Known(float(usd))
    else:
        raise StateError(f"{where}.usd must be a number or null")
    return SpendEntry(stored_time(body["at"], f"{where}.at"), cost)
