import json
from pathlib import Path

import pytest

from engineering_factory.agents import claude_code
from engineering_factory.agents.base import AgentUnavailable, ProbeOutcome, RunOutcome
from engineering_factory.agents.claude_code import CLAUDE_DENIED_TOOLS, ClaudeCode
from engineering_factory.types import AgentName, Known, Unknown


@pytest.fixture
def name() -> AgentName:
    return AgentName.CLAUDE_CODE


def result_json(**fields: object) -> str:
    return json.dumps({"type": "result", "is_error": False, "result": "ok", **fields})


def test_argv(fake_agent):
    fake_agent.agent.run(fake_agent.job())

    assert fake_agent.recorded_argv() == [
        "-p",
        "collect the work items",
        "--output-format",
        "json",
        "--setting-sources",
        "project",
        "--permission-mode",
        "dontAsk",
        "--permission-prompts",
        "none",
        "--tools",
        "",
        "--allowedTools",
        "read_one,read_two",
        "--settings",
        str(fake_agent.run_dir / "settings.json"),
        "--model",
        "sonnet",
        "--max-turns",
        "40",
    ]


def test_settings_file_denies_builtins(fake_agent):
    fake_agent.agent.run(fake_agent.job())

    settings = json.loads((fake_agent.run_dir / "settings.json").read_text())
    assert settings == {"permissions": {"deny": list(CLAUDE_DENIED_TOOLS)}}


def test_turn_limit_is_failed_with_reason(fake_agent):
    fake_agent.reply(result_json(is_error=True, subtype="error_max_turns"), exit_code=1)

    run = fake_agent.agent.run(fake_agent.job())

    assert (run.outcome, run.detail) == (RunOutcome.FAILED, "turn limit reached")


def test_turn_limit_with_clean_exit_is_failed_too(fake_agent):
    fake_agent.reply(result_json(subtype="error_max_turns"))

    run = fake_agent.agent.run(fake_agent.job())

    assert (run.outcome, run.detail) == (RunOutcome.FAILED, "turn limit reached")


def test_is_error_is_failed_with_the_result_as_detail(fake_agent):
    fake_agent.reply(result_json(is_error=True, result="Credit balance is too low"))

    run = fake_agent.agent.run(fake_agent.job())

    assert (run.outcome, run.detail) == (RunOutcome.FAILED, "Credit balance is too low")


def test_cost_from_json(fake_agent):
    fake_agent.reply(result_json(total_cost_usd=0.12))

    assert fake_agent.agent.run(fake_agent.job()).cost == Known(0.12)


@pytest.mark.parametrize("cost", ["0.12", True, None, float("nan")])
def test_cost_is_unknown_unless_a_number(fake_agent, cost):
    fake_agent.reply(result_json(total_cost_usd=cost))

    assert fake_agent.agent.run(fake_agent.job()).cost == Unknown()


def test_cost_is_unknown_when_absent(fake_agent):
    fake_agent.reply(json.dumps({"is_error": False, "result": "ok"}))

    assert fake_agent.agent.run(fake_agent.job()).cost == Unknown()


@pytest.mark.parametrize("stdout", ["not json", "[1, 2]", "", "{}"])
def test_unparseable_stdout_is_failed(fake_agent, stdout):
    fake_agent.reply(stdout)

    run = fake_agent.agent.run(fake_agent.job())

    assert run.outcome is RunOutcome.FAILED
    assert run.raw_stdout == stdout


def test_detail_is_one_line_and_redacted(fake_agent):
    secret = "xoxb-" + "123456789012-abcdefghijklmnop"
    fake_agent.reply("", exit_code=2, stderr=f"line one\nline two {secret}\n" + "x" * 5000)

    run = fake_agent.agent.run(fake_agent.job())

    assert "\n" not in run.detail
    assert secret not in run.detail
    assert len(run.detail) <= 250


def test_probe_refused_from_denials(fake_agent):
    fake_agent.reply(result_json(permission_denials=[{"tool_name": "other"}, {"tool_name": "probe_tool"}]))
    job = fake_agent.job()
    run = fake_agent.agent.run(job)

    assert fake_agent.agent.probe_outcome(job, run, "probe_tool") is ProbeOutcome.REFUSED


def test_probe_unknown_without_denial_field(fake_agent):
    fake_agent.reply(result_json())
    job = fake_agent.job()
    run = fake_agent.agent.run(job)

    assert fake_agent.agent.probe_outcome(job, run, "probe_tool") is ProbeOutcome.UNKNOWN


@pytest.mark.parametrize(
    "denials",
    [[], [{"tool_name": "other"}], "probe_tool", ["probe_tool"], [{"name": "probe_tool"}], [{"tool_name": 7}], None],
)
def test_probe_unknown_when_not_listed_or_malformed(fake_agent, denials):
    fake_agent.reply(result_json(permission_denials=denials))
    job = fake_agent.job()
    run = fake_agent.agent.run(job)

    assert fake_agent.agent.probe_outcome(job, run, "probe_tool") is ProbeOutcome.UNKNOWN


def test_probe_unknown_when_stdout_is_not_json(fake_agent):
    fake_agent.reply("not json")
    job = fake_agent.job()
    run = fake_agent.agent.run(job)

    assert fake_agent.agent.probe_outcome(job, run, "probe_tool") is ProbeOutcome.UNKNOWN


def test_version(fake_agent):
    assert fake_agent.agent.version() == "2.1.340"


@pytest.mark.parametrize("output", ["", "claude: command broken", "2.1.340"])
def test_version_that_does_not_parse_is_unavailable(fake_agent, output):
    fake_agent.env["FAKE_VERSION_OUTPUT"] = output

    with pytest.raises(AgentUnavailable):
        fake_agent.agent.version()


def test_version_command_failure_is_unavailable(fake_agent):
    fake_agent.env["FAKE_VERSION_EXIT"] = "1"

    with pytest.raises(AgentUnavailable):
        fake_agent.agent.version()


def test_fingerprint_changes_with_settings(tmp_home: Path):
    settings = tmp_home / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text('{"permissions": {"allow": ["a"]}}')
    before = ClaudeCode().fingerprint_inputs()

    settings.write_text('{"permissions": {"allow": ["a", "b"]}}')

    assert ClaudeCode().fingerprint_inputs() != before


def test_fingerprint_follows_mcp_servers_only(tmp_home: Path):
    config = tmp_home / ".claude.json"
    config.write_text(json.dumps({"numStartups": 1, "mcpServers": {"b": {"url": "x"}, "a": {"url": "y"}}}))
    before = ClaudeCode().fingerprint_inputs()

    config.write_text(json.dumps({"numStartups": 2, "mcpServers": {"a": {"url": "y"}, "b": {"url": "x"}}}))
    assert ClaudeCode().fingerprint_inputs() == before

    config.write_text(json.dumps({"numStartups": 2, "mcpServers": {"a": {"url": "z"}, "b": {"url": "x"}}}))
    assert ClaudeCode().fingerprint_inputs() != before


def test_fingerprint_distinguishes_missing_files(tmp_home: Path):
    missing = ClaudeCode().fingerprint_inputs()
    (tmp_home / ".claude.json").write_text("{}")

    assert ClaudeCode().fingerprint_inputs() != missing


def test_fingerprint_uses_raw_bytes_of_an_unparseable_config(tmp_home: Path):
    config = tmp_home / ".claude.json"
    config.write_text("{broken")
    before = ClaudeCode().fingerprint_inputs()

    config.write_text("{broken again")

    assert ClaudeCode().fingerprint_inputs() != before


@pytest.mark.parametrize(
    "constant, value",
    [("CLAUDE_RUN_FLAGS", ("--permission-mode", "default")), ("CLAUDE_DENIED_TOOLS", ("Bash",))],
)
def test_fingerprint_changes_with_the_adapter_run_settings(tmp_home: Path, monkeypatch, constant, value):
    before = ClaudeCode().fingerprint_inputs()
    monkeypatch.setattr(claude_code, constant, value)

    assert ClaudeCode().fingerprint_inputs() != before
