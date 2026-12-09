import re
from collections.abc import Mapping
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from engineering_factory.config import ConfigError, WorkingWindow, load_config, persona_problem
from engineering_factory.sources import OptionType, SourceSpec
from engineering_factory.types import AgentName, CollectsWith, ItemKind, SourceName

EXAMPLE = """\
persona_path = "/path/to/engineering-persona"
time_zone = "America/Chicago"
working_window = { days = "mon-fri", start = "06:30", end = "18:00" }
monthly_usd = 300

[page]
port = 8765

[owner]
github_login = "me"
slack_user_id = "U0000000000"

[agents.claude-code]
model = "sonnet"
max_turns = 40
timeout_minutes = 15

[sources.github]
host = "github.com"
teams = []
interval_minutes = 15

[sources.slack]
agent = "claude-code"
interval_minutes = 30
read_tools = ["mcp__slack__search", "mcp__slack__read_thread"]
link_hosts = ["slack.example"]
"""

CHICAGO = ZoneInfo("America/Chicago")


def make_specs() -> Mapping[SourceName, SourceSpec]:
    github = SourceSpec(
        name=SourceName("github"),
        collects_with=CollectsWith.CODE,
        key_prefix="github:",
        folder=Path("github"),
        kinds={ItemKind("github_review"): "Review requested"},
        link_hosts=("github.com",),
        owner_fields=("github_login",),
        options={"host": OptionType.STRING, "teams": OptionType.STRING_LIST},
    )
    slack = SourceSpec(
        name=SourceName("slack"),
        collects_with=CollectsWith.AGENT,
        key_prefix="slack:",
        folder=Path("slack"),
        kinds={ItemKind("slack_ask"): "Slack ask"},
        link_hosts=("slack.com",),
        owner_fields=("slack_user_id",),
        options={"channel_limit": OptionType.INTEGER},
    )
    return {github.name: github, slack.name: slack}


def load(tmp_path: Path, text: str, *, require_onboarded: bool = True):
    path = tmp_path / "machine.toml"
    path.write_text(text)
    return load_config(path, make_specs(), require_onboarded=require_onboarded)


def config_error(tmp_path: Path, text: str, expected: str) -> None:
    with pytest.raises(ConfigError) as info:
        load(tmp_path, text)
    assert expected in str(info.value)


def add(text: str, table: str, line: str) -> str:
    return text.replace(f"[{table}]\n", f"[{table}]\n{line}\n", 1)


def drop(text: str, table: str, key: str) -> str:
    section = re.search(rf"^\[{re.escape(table)}\]\n(?:(?!\[).*\n?)*", text, re.MULTILINE)
    assert section is not None
    without_key = re.sub(rf"^{re.escape(key)} = .*\n", "", section.group(0), flags=re.MULTILINE)
    return text.replace(section.group(0), without_key)


def drop_table(text: str, table: str) -> str:
    section = re.search(rf"^\[{re.escape(table)}\]\n(?:(?!\[).*\n?)*", text, re.MULTILINE)
    assert section is not None
    return text.replace(section.group(0), "")


def test_example_loads(tmp_path: Path):
    cfg = load(tmp_path, EXAMPLE)
    assert cfg.sources[SourceName("slack")].agent is AgentName.CLAUDE_CODE
    assert cfg.persona_path == Path("/path/to/engineering-persona")
    assert cfg.time_zone == CHICAGO
    assert cfg.monthly_usd == 300
    assert cfg.page_port == 8765
    assert cfg.owner == {"github_login": "me", "slack_user_id": "U0000000000"}
    assert cfg.agents[AgentName.CLAUDE_CODE].model == "sonnet"
    assert cfg.agents[AgentName.CLAUDE_CODE].max_turns == 40
    assert cfg.agents[AgentName.CLAUDE_CODE].timeout_minutes == 15
    slack = cfg.sources[SourceName("slack")]
    assert slack.interval_minutes == 30
    assert slack.read_tools == ("mcp__slack__search", "mcp__slack__read_thread")
    assert slack.probe_tool is None
    assert slack.link_hosts == ("slack.example",)


def test_window_parsing(tmp_path: Path):
    w = load(tmp_path, EXAMPLE).working_window
    assert w.days == frozenset({0, 1, 2, 3, 4}) and w.start == time(6, 30) and w.end == time(18, 0)


def test_window_comma_days(tmp_path: Path):
    text = EXAMPLE.replace('days = "mon-fri"', 'days = "mon,wed,fri"')
    assert load(tmp_path, text).working_window.days == frozenset({0, 2, 4})


@pytest.mark.parametrize(
    ("window", "expected"),
    [
        ('days = "fri-mon", start = "06:30", end = "18:00"', "working_window.days"),
        ('days = "mon-fri-sun", start = "06:30", end = "18:00"', "working_window.days"),
        ('days = "funday", start = "06:30", end = "18:00"', "working_window.days"),
        ('days = "mon-fri", start = "6:30", end = "18:00"', "working_window.start"),
        ('days = "mon-fri", start = "06:30", end = "24:00"', "working_window.end"),
        ('days = "mon-fri", start = "18:00", end = "06:30"', "working_window.start"),
        ('days = "mon-fri", start = "06:30", end = "06:30"', "working_window.start"),
        ('days = "mon-fri", start = "06:30"', "working_window.end: missing"),
        ('days = "mon-fri", start = "06:30", end = "18:00", extra = 1', "working_window.extra: unknown key"),
    ],
)
def test_bad_window(tmp_path: Path, window: str, expected: str):
    text = EXAMPLE.replace('{ days = "mon-fri", start = "06:30", end = "18:00" }', "{ " + window + " }")
    config_error(tmp_path, text, expected)


def test_unknown_top_key(tmp_path: Path):
    config_error(tmp_path, "extra = 1\n" + EXAMPLE, "extra: unknown key")


def test_missing_top_key(tmp_path: Path):
    config_error(tmp_path, EXAMPLE.replace("monthly_usd = 300\n", ""), "monthly_usd: missing")


def test_unknown_source_key(tmp_path: Path):
    config_error(tmp_path, add(EXAMPLE, "sources.github", "colour = 'x'"), "sources.github.colour")


def test_kind_is_not_a_slice_one_key(tmp_path: Path):
    config_error(tmp_path, add(EXAMPLE, "sources.github", "kind = 'github'"), "sources.github.kind: unknown key")


def test_source_without_folder(tmp_path: Path):
    config_error(tmp_path, EXAMPLE + "[sources.jira]\ninterval_minutes = 30\n", "sources.jira: no such source")


def test_agent_source_needs_agent(tmp_path: Path):
    config_error(tmp_path, drop(EXAMPLE, "sources.slack", "agent"), "sources.slack.agent")


def test_agent_source_needs_read_tools(tmp_path: Path):
    config_error(tmp_path, drop(EXAMPLE, "sources.slack", "read_tools"), "sources.slack.read_tools: missing")


def test_agent_source_rejects_empty_read_tools(tmp_path: Path):
    text = re.sub(r"read_tools = \[.*\]", "read_tools = []", EXAMPLE)
    config_error(tmp_path, text, "sources.slack.read_tools")


def test_code_source_rejects_agent(tmp_path: Path):
    config_error(tmp_path, add(EXAMPLE, "sources.github", "agent = 'devin'"), "sources.github.agent")


@pytest.mark.parametrize("key", ["read_tools = ['a']", "probe_tool = 'a'"])
def test_code_source_rejects_agent_only_keys(tmp_path: Path, key: str):
    config_error(tmp_path, add(EXAMPLE, "sources.github", key), f"sources.github.{key.split()[0]}")


def test_probe_tool_is_read(tmp_path: Path):
    text = add(EXAMPLE, "sources.slack", 'probe_tool = "mcp__slack__search"')
    assert load(tmp_path, text).sources[SourceName("slack")].probe_tool == "mcp__slack__search"


def test_agent_not_onboarded(tmp_path: Path):
    config_error(tmp_path, drop_table(EXAMPLE, "agents.claude-code"), "sources.slack.agent: not onboarded")


def test_not_onboarded_allowed_for_onboard(tmp_path: Path):
    cfg = load(tmp_path, drop_table(EXAMPLE, "agents.claude-code"), require_onboarded=False)
    assert cfg.agents == {}


def test_unknown_agent_name(tmp_path: Path):
    config_error(tmp_path, EXAMPLE.replace('agent = "claude-code"', 'agent = "cursor"'), "cursor")


def test_unknown_agent_name_is_an_error_even_when_onboarding(tmp_path: Path):
    text = EXAMPLE.replace('agent = "claude-code"', 'agent = "cursor"')
    with pytest.raises(ConfigError, match="cursor"):
        load(tmp_path, text, require_onboarded=False)


def test_unknown_agent_table(tmp_path: Path):
    config_error(tmp_path, EXAMPLE + "[agents.cursor]\nmodel = 'x'\n", "agents.cursor: unknown agent")


@pytest.mark.parametrize("key", ["model", "max_turns", "timeout_minutes"])
def test_agent_keys_required(tmp_path: Path, key: str):
    config_error(tmp_path, drop(EXAMPLE, "agents.claude-code", key), f"agents.claude-code.{key}: missing")


def test_agent_unknown_key(tmp_path: Path):
    config_error(tmp_path, add(EXAMPLE, "agents.claude-code", "colour = 'x'"), "agents.claude-code.colour")


def test_missing_owner_field(tmp_path: Path):
    config_error(tmp_path, drop(EXAMPLE, "owner", "slack_user_id"), "owner.slack_user_id")


def test_unconfigured_source_owner_field_is_optional(tmp_path: Path):
    text = drop_table(drop_table(EXAMPLE, "sources.slack"), "agents.claude-code")
    cfg = load(tmp_path, drop(text, "owner", "slack_user_id"))
    assert cfg.owner == {"github_login": "me"}


def test_unknown_owner_key(tmp_path: Path):
    config_error(tmp_path, add(EXAMPLE, "owner", "email = 'x'"), "owner.email: unknown key")


def test_owner_value_must_not_be_empty(tmp_path: Path):
    config_error(tmp_path, EXAMPLE.replace('github_login = "me"', 'github_login = ""'), "owner.github_login")


def test_bad_time_zone(tmp_path: Path):
    config_error(tmp_path, EXAMPLE.replace("America/Chicago", "Mars/Base"), "time_zone")


def test_option_type_checked(tmp_path: Path):
    config_error(tmp_path, EXAMPLE.replace("teams = []", "teams = 'x'"), "sources.github.teams")


def test_string_list_option_becomes_tuple(tmp_path: Path):
    text = EXAMPLE.replace("teams = []", 'teams = ["org/a", "org/b"]')
    assert load(tmp_path, text).sources[SourceName("github")].options["teams"] == ("org/a", "org/b")


def test_only_written_options_appear(tmp_path: Path):
    assert load(tmp_path, EXAMPLE).sources[SourceName("slack")].options == {}
    assert load(tmp_path, EXAMPLE).sources[SourceName("github")].options == {"host": "github.com", "teams": ()}


def test_integer_option(tmp_path: Path):
    text = add(EXAMPLE, "sources.slack", "channel_limit = 5")
    assert load(tmp_path, text).sources[SourceName("slack")].options == {"channel_limit": 5}


@pytest.mark.parametrize("value", ["'5'", "true", "5.5"])
def test_integer_option_rejects_other_types(tmp_path: Path, value: str):
    config_error(tmp_path, add(EXAMPLE, "sources.slack", f"channel_limit = {value}"), "sources.slack.channel_limit")


def test_link_hosts_default_from_spec(tmp_path: Path):
    assert load(tmp_path, EXAMPLE).sources[SourceName("github")].link_hosts == ("github.com",)


def test_link_hosts_written_replace_the_default(tmp_path: Path):
    text = add(EXAMPLE, "sources.github", 'link_hosts = ["ghe.example"]')
    assert load(tmp_path, text).sources[SourceName("github")].link_hosts == ("ghe.example",)


@pytest.mark.parametrize("value", ["0", "-1", "true", "1.5", "'30'"])
def test_interval_must_be_a_positive_integer(tmp_path: Path, value: str):
    text = EXAMPLE.replace("interval_minutes = 15", f"interval_minutes = {value}")
    config_error(tmp_path, text, "sources.github.interval_minutes")


@pytest.mark.parametrize("value", ["0", "65536", "-1", "true", "'80'", "80.0"])
def test_page_port_range_and_type(tmp_path: Path, value: str):
    config_error(tmp_path, EXAMPLE.replace("port = 8765", f"port = {value}"), "page.port")


def test_page_port_required(tmp_path: Path):
    config_error(tmp_path, drop(EXAMPLE, "page", "port"), "page.port: missing")


@pytest.mark.parametrize("value", ["0", "-5", "0.0", "true", "'300'", "nan", "inf"])
def test_monthly_usd_rejects(tmp_path: Path, value: str):
    config_error(tmp_path, EXAMPLE.replace("monthly_usd = 300", f"monthly_usd = {value}"), "monthly_usd")


def test_monthly_usd_accepts_a_float(tmp_path: Path):
    assert load(tmp_path, EXAMPLE.replace("monthly_usd = 300", "monthly_usd = 12.5")).monthly_usd == 12.5


@pytest.mark.parametrize("key", ["max_turns", "timeout_minutes"])
@pytest.mark.parametrize("value", ["0", "true"])
def test_agent_limits_must_be_positive_integers(tmp_path: Path, key: str, value: str):
    text = re.sub(rf"{key} = \d+", f"{key} = {value}", EXAMPLE)
    config_error(tmp_path, text, f"agents.claude-code.{key}")


def test_toml_syntax_error_is_a_config_error(tmp_path: Path):
    config_error(tmp_path, "persona_path = \n", "machine.toml")


def test_missing_file_is_a_config_error(tmp_path: Path):
    with pytest.raises(ConfigError, match="machine.toml"):
        load_config(tmp_path / "machine.toml", make_specs())


def test_message_starts_with_the_key_path(tmp_path: Path):
    with pytest.raises(ConfigError) as info:
        load(tmp_path, drop(EXAMPLE, "owner", "slack_user_id"))
    assert str(info.value).startswith("owner.slack_user_id: ")


def test_window_contains_respects_zone():
    window = WorkingWindow(days=frozenset({0, 1, 2, 3, 4}), start=time(6, 30), end=time(18, 0))
    utc = ZoneInfo("UTC")
    assert not window.contains(datetime(2026, 12, 7, 12, 0, tzinfo=utc), CHICAGO)  # 06:00 Chicago, Monday
    assert window.contains(datetime(2026, 12, 7, 12, 30, tzinfo=utc), CHICAGO)  # 06:30 Chicago, Monday
    assert not window.contains(datetime(2026, 12, 8, 0, 0, tzinfo=utc), CHICAGO)  # 18:00 Chicago, Monday
    assert window.contains(datetime(2026, 12, 7, 23, 59, tzinfo=utc), CHICAGO)  # 17:59 Chicago, Monday


def test_window_contains_is_false_on_other_days():
    window = WorkingWindow(days=frozenset({0}), start=time(6, 30), end=time(18, 0))
    assert not window.contains(datetime(2026, 12, 8, 15, 0, tzinfo=ZoneInfo("UTC")), CHICAGO)  # Tuesday


def test_window_uses_the_local_weekday():
    window = WorkingWindow(days=frozenset({0}), start=time(6, 30), end=time(18, 0))
    # 02:00 UTC Tuesday is 20:00 Monday in Chicago: right day, after hours.
    assert not window.contains(datetime(2026, 12, 8, 2, 0, tzinfo=ZoneInfo("UTC")), CHICAGO)
    # 14:00 UTC Monday is 08:00 Monday in Chicago.
    assert window.contains(datetime(2026, 12, 7, 14, 0, tzinfo=ZoneInfo("UTC")), CHICAGO)


def test_opens_on_returns_the_aware_start():
    window = WorkingWindow(days=frozenset({0}), start=time(6, 30), end=time(18, 0))
    opened = window.opens_on(date(2026, 12, 7), CHICAGO)
    assert opened == datetime(2026, 12, 7, 6, 30, tzinfo=CHICAGO)
    assert opened.utcoffset() is not None and opened.utcoffset().total_seconds() == -6 * 3600


def test_persona_problem(tmp_path: Path):
    assert persona_problem(tmp_path) == f"persona missing: {tmp_path / 'persona/beliefs.md'}"


def test_persona_problem_names_the_missing_voice_file(tmp_path: Path):
    (tmp_path / "persona").mkdir()
    (tmp_path / "persona/beliefs.md").write_text("x")
    assert persona_problem(tmp_path) == f"persona missing: {tmp_path / 'persona/voice.md'}"


def test_persona_present(tmp_path: Path):
    (tmp_path / "persona").mkdir()
    (tmp_path / "persona/beliefs.md").write_text("x")
    (tmp_path / "persona/voice.md").write_text("x")
    assert persona_problem(tmp_path) is None


DEVIN_TABLE = "\n[agents.devin]\nmodel = 'sonnet'\nmax_turns = {turns}\ntimeout_minutes = 15\n"


def test_devin_accepts_zero_max_turns_because_it_has_no_turn_limit(tmp_path: Path):
    cfg = load(tmp_path, EXAMPLE + DEVIN_TABLE.format(turns=0))
    assert cfg.agents[AgentName.DEVIN].max_turns == 0
    assert cfg.agents[AgentName.CLAUDE_CODE].max_turns == 40


def test_devin_rejects_negative_max_turns(tmp_path: Path):
    config_error(
        tmp_path, EXAMPLE + DEVIN_TABLE.format(turns=-1), "agents.devin.max_turns: must be a non-negative integer"
    )


@pytest.mark.parametrize("turns", ["true", "1.5", "'0'"])
def test_devin_rejects_a_max_turns_that_is_not_an_integer(tmp_path: Path, turns: str):
    config_error(tmp_path, EXAMPLE + DEVIN_TABLE.format(turns=turns), "agents.devin.max_turns: must be an integer")


def test_claude_code_still_rejects_zero_max_turns(tmp_path: Path):
    text = EXAMPLE.replace("max_turns = 40", "max_turns = 0")
    config_error(tmp_path, text, "agents.claude-code.max_turns: must be a positive integer")
