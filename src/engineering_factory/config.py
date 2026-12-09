import math
import re
import tomllib
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from engineering_factory.sources import OptionType, SourceSpec
from engineering_factory.types import AgentName, CollectsWith, SourceName

type OptionValue = str | int | tuple[str, ...]

PERSONA_FILES = ("persona/beliefs.md", "persona/voice.md")
DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
CLOCK_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
TOP_LEVEL_REQUIRED = frozenset({"persona_path", "time_zone", "working_window", "monthly_usd", "page", "sources"})
TOP_LEVEL_OPTIONAL = frozenset({"owner", "agents"})
WINDOW_KEYS = frozenset({"days", "start", "end"})
AGENT_KEYS = frozenset({"model", "max_turns", "timeout_minutes"})
AGENT_ONLY_SOURCE_KEYS = ("agent", "read_tools", "probe_tool")
COMMON_SOURCE_KEYS = frozenset({"interval_minutes", "link_hosts", *AGENT_ONLY_SOURCE_KEYS})
MAX_PORT = 65535


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class WorkingWindow:
    days: frozenset[int]
    start: time
    end: time

    def contains(self, moment: datetime, tz: ZoneInfo) -> bool:
        local = moment.astimezone(tz)
        return local.weekday() in self.days and self.start <= local.time() < self.end

    def opens_on(self, day: date, tz: ZoneInfo) -> datetime:
        return datetime.combine(day, self.start, tzinfo=tz)


@dataclass(frozen=True)
class AgentConfig:
    name: AgentName
    model: str
    max_turns: int
    timeout_minutes: int


@dataclass(frozen=True)
class SourceConfig:
    name: SourceName
    agent: AgentName | None
    interval_minutes: int
    read_tools: tuple[str, ...]
    probe_tool: str | None
    link_hosts: tuple[str, ...]
    options: Mapping[str, OptionValue]


@dataclass(frozen=True)
class MachineConfig:
    persona_path: Path
    time_zone: ZoneInfo
    working_window: WorkingWindow
    monthly_usd: float
    page_port: int
    owner: Mapping[str, str]
    agents: Mapping[AgentName, AgentConfig]
    sources: Mapping[SourceName, SourceConfig]


def persona_problem(persona_path: Path) -> str | None:
    for relative in PERSONA_FILES:
        if not (persona_path / relative).is_file():
            return f"persona missing: {persona_path / relative}"
    return None


def load_config(path: Path, specs: Mapping[SourceName, SourceSpec], *, require_onboarded: bool = True) -> MachineConfig:
    try:
        raw = tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"{path}: cannot read: {error}") from error

    top = _table("", raw)
    _check_keys("", top, TOP_LEVEL_REQUIRED | TOP_LEVEL_OPTIONAL)
    for key in sorted(TOP_LEVEL_REQUIRED):
        _required("", top, key)

    agents = _agents(top.get("agents", {}))
    sources = _sources(_table("sources", top["sources"]), specs, agents, require_onboarded)
    return MachineConfig(
        persona_path=Path(_text("persona_path", top["persona_path"])),
        time_zone=_time_zone(top["time_zone"]),
        working_window=_working_window(top["working_window"]),
        monthly_usd=_monthly_usd(top["monthly_usd"]),
        page_port=_page_port(top["page"]),
        owner=_owner(top.get("owner", {}), specs, sources),
        agents=agents,
        sources=sources,
    )


def _agents(value: object) -> dict[AgentName, AgentConfig]:
    agents: dict[AgentName, AgentConfig] = {}
    for key, raw in _table("agents", value).items():
        path = f"agents.{key}"
        try:
            name = AgentName(key)
        except ValueError as error:
            raise ConfigError(f"{path}: unknown agent") from error
        table = _table(path, raw)
        _check_keys(path, table, AGENT_KEYS)
        agents[name] = AgentConfig(
            name=name,
            model=_text(f"{path}.model", _required(path, table, "model")),
            max_turns=_max_turns(name, f"{path}.max_turns", _required(path, table, "max_turns")),
            timeout_minutes=_positive_int(f"{path}.timeout_minutes", _required(path, table, "timeout_minutes")),
        )
    return agents


def _max_turns(name: AgentName, path: str, value: object) -> int:
    match name:
        case AgentName.CLAUDE_CODE:
            return _positive_int(path, value)
        case AgentName.DEVIN:
            return _non_negative_int(path, value)


def _sources(
    tables: dict[str, object],
    specs: Mapping[SourceName, SourceSpec],
    agents: Mapping[AgentName, AgentConfig],
    require_onboarded: bool,
) -> dict[SourceName, SourceConfig]:
    sources: dict[SourceName, SourceConfig] = {}
    for key, raw in tables.items():
        name = SourceName(key)
        if name not in specs:
            raise ConfigError(f"sources.{key}: no such source")
        sources[name] = _source(specs[name], _table(f"sources.{key}", raw), agents, require_onboarded)
    return sources


def _source(
    spec: SourceSpec, table: dict[str, object], agents: Mapping[AgentName, AgentConfig], require_onboarded: bool
) -> SourceConfig:
    path = f"sources.{spec.name}"
    _check_keys(path, table, COMMON_SOURCE_KEYS | spec.options.keys())

    agent: AgentName | None
    read_tools: tuple[str, ...]
    match spec.collects_with:
        case CollectsWith.AGENT:
            agent = _agent_name(f"{path}.agent", _required(path, table, "agent"))
            if require_onboarded and agent not in agents:
                raise ConfigError(f"{path}.agent: not onboarded on this machine")
            read_tools = _text_list(f"{path}.read_tools", _required(path, table, "read_tools"))
            if not read_tools:
                raise ConfigError(f"{path}.read_tools: must list at least one tool")
        case CollectsWith.CODE:
            for key in AGENT_ONLY_SOURCE_KEYS:
                if key in table:
                    raise ConfigError(f"{path}.{key}: only a source collected by an agent takes this key")
            agent = None
            read_tools = ()

    return SourceConfig(
        name=spec.name,
        agent=agent,
        interval_minutes=_positive_int(f"{path}.interval_minutes", _required(path, table, "interval_minutes")),
        read_tools=read_tools,
        probe_tool=_text(f"{path}.probe_tool", table["probe_tool"]) if "probe_tool" in table else None,
        link_hosts=_text_list(f"{path}.link_hosts", table["link_hosts"]) if "link_hosts" in table else spec.link_hosts,
        options={
            option: _option(f"{path}.{option}", option_type, table[option])
            for option, option_type in spec.options.items()
            if option in table
        },
    )


def _owner(
    value: object, specs: Mapping[SourceName, SourceSpec], sources: Mapping[SourceName, SourceConfig]
) -> dict[str, str]:
    table = _table("owner", value)
    _check_keys("owner", table, {field for spec in specs.values() for field in spec.owner_fields})
    for field in sorted({field for name in sources for field in specs[name].owner_fields}):
        _required("owner", table, field)
    return {field: _text(f"owner.{field}", entry) for field, entry in table.items()}


def _agent_name(path: str, value: object) -> AgentName:
    try:
        return AgentName(value)
    except ValueError as error:
        raise ConfigError(f"{path}: unknown agent {value!r}") from error


def _option(path: str, option_type: OptionType, value: object) -> OptionValue:
    match option_type:
        case OptionType.STRING:
            return _text(path, value)
        case OptionType.STRING_LIST:
            return _text_list(path, value)
        case OptionType.INTEGER:
            return _integer(path, value)


def _time_zone(value: object) -> ZoneInfo:
    name = _text("time_zone", value)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as error:
        raise ConfigError(f"time_zone: unknown time zone {name!r}") from error


def _working_window(value: object) -> WorkingWindow:
    table = _table("working_window", value)
    _check_keys("working_window", table, WINDOW_KEYS)
    days = _days(_required("working_window", table, "days"))
    start = _clock_time("working_window.start", _required("working_window", table, "start"))
    end = _clock_time("working_window.end", _required("working_window", table, "end"))
    if start >= end:
        raise ConfigError("working_window.start: must be before end")
    return WorkingWindow(days=days, start=start, end=end)


def _days(value: object) -> frozenset[int]:
    text = _text("working_window.days", value).lower()
    if "-" in text:
        first, _, last = text.partition("-")
        first_day, last_day = _day(first), _day(last)
        if first_day > last_day:
            raise ConfigError(f"working_window.days: range {text!r} must stay within one week, Monday first")
        return frozenset(range(first_day, last_day + 1))
    return frozenset(_day(part) for part in text.split(","))


def _day(name: str) -> int:
    try:
        return DAY_NAMES.index(name.strip())
    except ValueError as error:
        raise ConfigError(f"working_window.days: unknown day {name.strip()!r}") from error


def _clock_time(path: str, value: object) -> time:
    text = _text(path, value)
    if not CLOCK_TIME.fullmatch(text):
        raise ConfigError(f"{path}: {text!r} must look like HH:MM")
    return time.fromisoformat(text)


def _monthly_usd(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ConfigError("monthly_usd: must be a number greater than 0")
    return float(value)


def _page_port(value: object) -> int:
    table = _table("page", value)
    _check_keys("page", table, {"port"})
    port = _integer("page.port", _required("page", table, "port"))
    if not 1 <= port <= MAX_PORT:
        raise ConfigError(f"page.port: must be between 1 and {MAX_PORT}")
    return port


def _table(path: str, value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ConfigError(f"{path}: must be a table")
    return cast(dict[str, object], value)


def _check_keys(path: str, table: Mapping[str, object], allowed: Collection[str]) -> None:
    unknown = sorted(table.keys() - allowed)
    if unknown:
        raise ConfigError(f"{_join(path, unknown[0])}: unknown key")


def _required(path: str, table: Mapping[str, object], key: str) -> object:
    if key not in table:
        raise ConfigError(f"{_join(path, key)}: missing")
    return table[key]


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _text(path: str, value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{path}: must be a non-empty string")
    return value


def _text_list(path: str, value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigError(f"{path}: must be a list of strings")
    return tuple(_text(path, item) for item in cast(list[object], value))


def _integer(path: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{path}: must be an integer")
    return value


def _non_negative_int(path: str, value: object) -> int:
    number = _integer(path, value)
    if number < 0:
        raise ConfigError(f"{path}: must be a non-negative integer")
    return number


def _positive_int(path: str, value: object) -> int:
    number = _integer(path, value)
    if number < 1:
        raise ConfigError(f"{path}: must be a positive integer")
    return number
