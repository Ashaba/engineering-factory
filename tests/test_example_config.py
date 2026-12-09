import re
import subprocess
import sys
import tomllib
from pathlib import Path

from engineering_factory.config import (
    AGENT_KEYS,
    COMMON_SOURCE_KEYS,
    TOP_LEVEL_OPTIONAL,
    TOP_LEVEL_REQUIRED,
    WINDOW_KEYS,
    load_config,
)
from engineering_factory.sources import load_sources

REPO = Path(__file__).resolve().parent.parent
EXAMPLE = REPO / "machine.example.toml"
KEY_LINE = re.compile(r"^\s*[A-Za-z_][\w-]*\s*=")


def test_example_config_loads():
    load_config(EXAMPLE, load_sources())


def test_example_has_no_real_values():
    assert EXAMPLE.is_file()
    result = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "scrub_check.py"), str(EXAMPLE)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout


def test_example_documents_every_key():
    lines = EXAMPLE.read_text().splitlines()
    undocumented = [
        number
        for number, line in enumerate(lines, start=1)
        if KEY_LINE.match(line) and "#" not in line and not (number > 1 and lines[number - 2].lstrip().startswith("#"))
    ]
    assert undocumented == []


def test_example_holds_every_key_the_config_accepts():
    specs = load_sources()
    raw = tomllib.loads(EXAMPLE.read_text())
    source_options = {option for spec in specs.values() for option in spec.options}
    owner_fields = {field for spec in specs.values() for field in spec.owner_fields}
    assert raw.keys() == TOP_LEVEL_REQUIRED | TOP_LEVEL_OPTIONAL
    assert raw["working_window"].keys() == WINDOW_KEYS
    assert raw["owner"].keys() == owner_fields
    assert raw["agents"]["claude-code"].keys() == AGENT_KEYS
    assert set().union(*(table.keys() for table in raw["sources"].values())) == COMMON_SOURCE_KEYS | source_options
