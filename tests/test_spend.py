import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from engineering_factory.spend import MonthSpend, SpendLedger
from engineering_factory.store import StateError
from engineering_factory.types import Known, Unknown

CHI = ZoneInfo("America/Chicago")
NOV_30 = datetime(2026, 11, 30, 18, 0, tzinfo=UTC)
DEC_1 = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
DEC_2 = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
DEC_3 = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)


def test_spend_month_totals(tmp_path: Path) -> None:
    spend = SpendLedger.load(tmp_path / "spend.json")
    spend.record(Known(1.5), DEC_1)
    spend.record(Unknown(), DEC_2)
    spend.record(Known(2.0), NOV_30)
    assert spend.month(DEC_3, CHI) == MonthSpend(1.5, 1)


def test_spend_month_uses_local_zone(tmp_path: Path) -> None:
    spend = SpendLedger.load(tmp_path / "spend.json")
    spend.record(Known(4.0), datetime(2026, 12, 1, 3, 0, tzinfo=UTC))  # still November 30 in Chicago
    spend.record(Known(1.0), DEC_1)
    assert spend.month(DEC_3, CHI) == MonthSpend(1.0, 0)
    assert spend.month(NOV_30, CHI) == MonthSpend(4.0, 0)


def test_spend_month_separates_the_same_month_of_another_year(tmp_path: Path) -> None:
    spend = SpendLedger.load(tmp_path / "spend.json")
    spend.record(Known(9.0), datetime(2025, 12, 2, tzinfo=UTC))
    assert spend.month(DEC_3, CHI) == MonthSpend(0.0, 0)


def test_missing_file_is_empty(tmp_path: Path) -> None:
    assert SpendLedger.load(tmp_path / "spend.json").month(DEC_3, CHI) == MonthSpend(0.0, 0)


def test_save_and_load_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "spend.json"
    spend = SpendLedger.load(path)
    spend.record(Known(1.5), DEC_1)
    spend.record(Unknown(), DEC_2)
    spend.save()
    assert SpendLedger.load(path).month(DEC_3, CHI) == MonthSpend(1.5, 1)


def test_corrupt_file_raises(tmp_path: Path) -> None:
    (tmp_path / "spend.json").write_text("{not json")
    with pytest.raises(StateError):
        SpendLedger.load(tmp_path / "spend.json")


@pytest.mark.parametrize(
    "stored",
    [
        [],
        {"runs": {}},
        {"runs": [{"at": "2026-12-01T15:00:00", "usd": 1.0}]},
        {"runs": [{"at": "2026-12-01T15:00:00+00:00"}]},
        {"runs": [{"at": "2026-12-01T15:00:00+00:00", "usd": "1.0"}]},
        {"runs": [{"at": "2026-12-01T15:00:00+00:00", "usd": True}]},
        {"runs": [{"at": 5, "usd": 1.0}]},
    ],
    ids=["not-object", "runs-not-list", "naive-time", "missing-usd", "usd-string", "usd-bool", "time-not-string"],
)
def test_bad_stored_record_raises(tmp_path: Path, stored: Any) -> None:
    (tmp_path / "spend.json").write_text(json.dumps(stored))
    with pytest.raises(StateError):
        SpendLedger.load(tmp_path / "spend.json")


def test_limit_reached_names_the_spend_once_known_spend_hits_the_limit(tmp_path: Path) -> None:
    spend = SpendLedger.load(tmp_path / "spend.json")
    spend.record(Known(299.99), DEC_1)
    spend.record(Unknown(), DEC_1)
    spend.record(Known(50.0), NOV_30)
    assert spend.limit_reached(DEC_3, CHI, 300.0) is None

    spend.record(Known(0.01), DEC_2)
    assert spend.limit_reached(DEC_3, CHI, 300.0) == "spent $300.00 of $300.00 this month"
