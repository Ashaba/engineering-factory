import json
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from engineering_factory.report import Checked, Failed, InvalidReport, ReportRules, parse_report
from engineering_factory.sources import SourceSpec, load_sources
from engineering_factory.types import CollectsWith

RETURNED_AT = datetime(2026, 12, 8, 16, 0, tzinfo=UTC)
EXPECTED_FILE = "expected.json"
EM_DASH = "—"

SPECS = load_sources()
AGENT_SPECS = [spec for spec in SPECS.values() if spec.collects_with is CollectsWith.AGENT]
CASES = [
    (spec, fixture)
    for spec in SPECS.values()
    if (spec.folder / "fixtures").is_dir()
    for fixture in sorted((spec.folder / "fixtures").glob("*.json"))
    if fixture.name != EXPECTED_FILE
]


def expectations(spec: SourceSpec) -> dict[str, object]:
    return json.loads((spec.folder / "fixtures" / EXPECTED_FILE).read_text())


@pytest.mark.parametrize("spec,fixture", CASES, ids=lambda case: case.name)
def test_fixture(spec: SourceSpec, fixture: Path) -> None:
    expected = expectations(spec)[fixture.name]
    rules = ReportRules(spec.key_prefix, frozenset(spec.kinds), spec.link_hosts, spec.collects_with)
    if not fixture.name.startswith("good-"):
        assert isinstance(expected, str)
        with pytest.raises(InvalidReport, match=expected):
            parse_report(fixture.read_text(), rules, RETURNED_AT)
        return
    match parse_report(fixture.read_text(), rules, RETURNED_AT):
        case Checked(items=items):
            assert isinstance(expected, list)
            expected_pairs = [(key, state) for key, state in cast(list[list[str]], expected)]
            assert [(item.key, item.state) for item in items] == expected_pairs
        case Failed(reason=reason, detail=detail):
            assert expected == {"failed": reason, "detail": detail}


def test_every_fixture_has_an_expectation() -> None:
    for spec in SPECS.values():
        if (spec.folder / "fixtures").is_dir():
            names = {fixture.name for fixture in (spec.folder / "fixtures").glob("*.json")} - {EXPECTED_FILE}
            assert names == expectations(spec).keys()


def test_every_agent_source_has_fixtures() -> None:
    assert AGENT_SPECS
    assert all((spec.folder / "fixtures" / EXPECTED_FILE).exists() for spec in AGENT_SPECS)


@pytest.mark.parametrize("spec", AGENT_SPECS, ids=lambda spec: spec.name)
def test_instructions_have_no_em_dash(spec: SourceSpec) -> None:
    assert EM_DASH not in spec.instructions()
