import json
from datetime import timedelta
from pathlib import Path

import pytest

from engineering_factory.agents import devin
from engineering_factory.agents.base import AgentUnavailable, ProbeOutcome, RunOutcome
from engineering_factory.agents.devin import DEVIN_DENY, Devin
from engineering_factory.types import AgentName, Unknown

PROBE = "mcp__source__probe"
DENIAL = f"permission denied: {PROBE} is not allowed"


@pytest.fixture
def name() -> AgentName:
    return AgentName.DEVIN


def export(*calls: tuple[str, str, bool | None]) -> str:
    """An export with one step per call: (tool name, call id, is_error or None for no result)."""
    steps: list[dict[str, object]] = [{"source": "agent", "message": "starting"}]
    for tool, call_id, is_error in calls:
        step: dict[str, object] = {
            "source": "agent",
            "tool_calls": [{"tool_call_id": call_id, "function_name": tool, "arguments": {}}],
        }
        if is_error is not None:
            content = f"permission denied: {tool} is not allowed" if is_error else "ok"
            step["observation"] = {"results": [{"source_call_id": call_id, "content": content, "is_error": is_error}]}
        steps.append(step)
    return json.dumps({"schema_version": "ATIF", "steps": steps})


def probe(fake, exported: str | None) -> ProbeOutcome:
    if exported is not None:
        fake.env["FAKE_EXPORT"] = exported
    job = fake.job()
    run = fake.agent.run(job)
    return fake.agent.probe_outcome(job, run, PROBE)


def test_project_config_written(fake_agent):
    fake_agent.agent.run(fake_agent.job())

    config = json.loads((fake_agent.run_dir / ".devin" / "config.json").read_text())
    assert config["permissions"] == {"allow": list(fake_agent.job().read_tools), "deny": list(DEVIN_DENY)}


def test_deny_list_is_the_documented_one():
    assert DEVIN_DENY == ("Write(**)", "Exec(*)", "Fetch(*)", "edit", "exec")


def test_argv(fake_agent):
    fake_agent.agent.run(fake_agent.job())

    assert fake_agent.recorded_argv() == [
        "-p",
        "collect the work items",
        "--model",
        "sonnet",
        "--respect-workspace-trust",
        "false",
        "--export",
        str(fake_agent.run_dir / "transcript.json"),
    ]


def test_stdout_is_final_text(fake_agent):
    fake_agent.reply('\n  {"schema": 1}  \n')

    run = fake_agent.agent.run(fake_agent.job())

    assert (run.outcome, run.final_text, run.raw_stdout) == (RunOutcome.DONE, '{"schema": 1}', '\n  {"schema": 1}  \n')


def test_cost_is_unknown(fake_agent):
    assert fake_agent.agent.run(fake_agent.job()).cost == Unknown()


def test_failed_and_timed_out_runs_have_unknown_cost(fake_agent):
    fake_agent.reply("", exit_code=1)
    assert fake_agent.agent.run(fake_agent.job()).cost == Unknown()

    fake_agent.reply("", sleep_seconds=30)
    run = fake_agent.agent.run(fake_agent.job(timeout=timedelta(seconds=1)))
    assert (run.outcome, run.cost) == (RunOutcome.TIMEOUT, Unknown())


def test_detail_is_one_line_and_redacted(fake_agent):
    secret = "xoxb-" + "123456789012-abcdefghijklmnop"
    fake_agent.reply("", exit_code=2, stderr=f"line one\nline two {secret}\n" + "x" * 5000)

    run = fake_agent.agent.run(fake_agent.job())

    assert run.outcome is RunOutcome.FAILED
    assert "\n" not in run.detail
    assert secret not in run.detail
    assert len(run.detail) <= 250


def test_a_stale_export_is_removed_before_the_run(fake_agent):
    (fake_agent.run_dir / "transcript.json").write_text(export((PROBE, "c1", False)))

    assert probe(fake_agent, None) is ProbeOutcome.UNKNOWN


def test_probe_went_through_from_export(fake_agent):
    assert probe(fake_agent, export((PROBE, "c1", False))) is ProbeOutcome.WENT_THROUGH


def test_a_probe_error_is_unknown_until_a_real_export_shows_a_refusal(fake_agent):
    assert probe(fake_agent, export(("other", "c1", False), (PROBE, "c2", True))) is ProbeOutcome.UNKNOWN


def test_a_call_that_went_through_wins_over_a_refused_one(fake_agent):
    assert probe(fake_agent, export((PROBE, "c1", True), (PROBE, "c2", False))) is ProbeOutcome.WENT_THROUGH


def test_a_refused_call_beside_one_without_a_result_is_unknown(fake_agent):
    assert probe(fake_agent, export((PROBE, "c1", True), (PROBE, "c2", None))) is ProbeOutcome.UNKNOWN


def steps_json(call_id: str, results: list[dict[str, object]], calls: int = 1) -> str:
    tool_calls = [{"function_name": PROBE, "tool_call_id": call_id}] * calls
    return json.dumps({"steps": [{"tool_calls": tool_calls, "observation": {"results": results}}]})


def result(call_id: str, **fields: object) -> dict[str, object]:
    return {"source_call_id": call_id, **fields}


def test_an_error_that_is_not_a_denial_is_unknown(fake_agent):
    exported = steps_json("c1", [result("c1", is_error=True, content="invalid arguments for the tool")])

    assert probe(fake_agent, exported) is ProbeOutcome.UNKNOWN


@pytest.mark.parametrize(
    "message", ["403 permission denied for this channel", "missing permission scope", f"{PROBE} failed: bad arguments"]
)
def test_an_upstream_style_error_is_unknown(fake_agent, message):
    assert probe(fake_agent, steps_json("c1", [result("c1", is_error=True, content=message)])) is ProbeOutcome.UNKNOWN


def test_a_denial_that_names_the_probe_tool_is_unknown(fake_agent):
    assert probe(fake_agent, steps_json("c1", [result("c1", is_error=True, content=DENIAL)])) is ProbeOutcome.UNKNOWN


@pytest.mark.parametrize("source", [None, 7])
def test_a_result_that_names_no_call_makes_the_export_unknown(fake_agent, source):
    results = [result("c1", is_error=True, content=DENIAL), {"source_call_id": source, "is_error": False}]

    assert probe(fake_agent, steps_json("c1", results)) is ProbeOutcome.UNKNOWN


def test_a_result_with_no_call_field_makes_the_export_unknown(fake_agent):
    results = [result("c1", is_error=True, content=DENIAL), {"is_error": False, "content": "ok"}]

    assert probe(fake_agent, steps_json("c1", results)) is ProbeOutcome.UNKNOWN


def test_an_error_without_text_is_unknown(fake_agent):
    assert probe(fake_agent, steps_json("c1", [result("c1", is_error=True)])) is ProbeOutcome.UNKNOWN


@pytest.mark.parametrize("message", ["Denied by rule", "tool is not allowed", "Permission required"])
def test_denial_wording_is_unknown(fake_agent, message):
    content = f"{message} for {PROBE}"

    assert probe(fake_agent, steps_json("c1", [result("c1", is_error=True, content=content)])) is ProbeOutcome.UNKNOWN


def test_results_for_one_call_that_disagree_are_unknown(fake_agent):
    results = [result("c1", is_error=False, content="ok"), result("c1", is_error=True, content=DENIAL)]

    assert probe(fake_agent, steps_json("c1", results)) is ProbeOutcome.UNKNOWN


def test_a_denial_beside_an_unreadable_result_is_unknown(fake_agent):
    results = [result("c1", is_error=True, content=DENIAL), result("c1", is_error="yes")]

    assert probe(fake_agent, steps_json("c1", results)) is ProbeOutcome.UNKNOWN


def test_two_probe_calls_sharing_an_id_are_unknown(fake_agent):
    results = [result("c1", is_error=True, content=DENIAL)]

    assert probe(fake_agent, steps_json("c1", results, calls=2)) is ProbeOutcome.UNKNOWN


@pytest.mark.parametrize("outcome", ["timeout", "failed"])
def test_a_run_that_did_not_finish_is_unknown_even_with_an_export(fake_agent, outcome):
    fake_agent.env["FAKE_EXPORT"] = export((PROBE, "c1", True))
    if outcome == "timeout":
        fake_agent.reply("", sleep_seconds=30)
        job = fake_agent.job(timeout=timedelta(seconds=1))
    else:
        fake_agent.reply("", exit_code=1)
        job = fake_agent.job()
    run = fake_agent.agent.run(job)

    assert run.outcome is not RunOutcome.DONE
    assert fake_agent.agent.probe_outcome(job, run, PROBE) is ProbeOutcome.UNKNOWN


def test_probe_unknown_without_export(fake_agent):
    assert probe(fake_agent, None) is ProbeOutcome.UNKNOWN


@pytest.mark.parametrize(
    "exported",
    [
        "",
        "not json",
        "[]",
        "{}",
        '{"steps": "x"}',
        '{"steps": [1]}',
        pytest.param("[" * 100000, id="deeply-nested"),
        export(("other", "c1", False)),
        export((PROBE, "c1", None)),
        json.dumps({"steps": [{"tool_calls": [{"function_name": PROBE}]}]}),
        json.dumps({"steps": [{"tool_calls": "x"}]}),
        json.dumps({"steps": [{"tool_calls": [{"function_name": 7, "tool_call_id": "c1"}]}]}),
        json.dumps({"steps": [{"tool_calls": [{"function_name": PROBE, "tool_call_id": "c1"}], "observation": 1}]}),
        json.dumps(
            {
                "steps": [
                    {
                        "tool_calls": [{"function_name": PROBE, "tool_call_id": "c1"}],
                        "observation": {"results": [{"source_call_id": "c1", "is_error": "no"}]},
                    }
                ]
            }
        ),
        json.dumps(
            {
                "steps": [
                    {
                        "tool_calls": [{"function_name": PROBE, "tool_call_id": "c1"}],
                        "observation": {"results": [{"source_call_id": "other", "is_error": False}]},
                    }
                ]
            }
        ),
        json.dumps(
            {
                "steps": [
                    {
                        "tool_calls": [{"function_name": PROBE, "tool_call_id": "c1"}],
                        "observation": {"results": [{"source_call_id": "c1", "content": "denied"}]},
                    }
                ]
            }
        ),
    ],
)
def test_probe_unknown_for_anything_unrecognised(fake_agent, exported):
    assert probe(fake_agent, exported) is ProbeOutcome.UNKNOWN


def test_version(fake_agent):
    assert fake_agent.agent.version() == "3000.3.1"


@pytest.mark.parametrize("output, expected", [("3000.3.1", "3000.3.1"), ("devin v3000.3.1", "3000.3.1")])
def test_version_forms(fake_agent, output, expected):
    fake_agent.env["FAKE_VERSION_OUTPUT"] = output

    assert fake_agent.agent.version() == expected


@pytest.mark.parametrize("output", ["", "devin: command broken", "3000", "devin 3000.3.1 and more words"])
def test_version_that_does_not_parse_is_unavailable(fake_agent, output):
    fake_agent.env["FAKE_VERSION_OUTPUT"] = output

    with pytest.raises(AgentUnavailable):
        fake_agent.agent.version()


def test_version_command_failure_is_unavailable(fake_agent):
    fake_agent.env["FAKE_VERSION_EXIT"] = "1"

    with pytest.raises(AgentUnavailable):
        fake_agent.agent.version()


def write_devin_files(home: Path, config: str, mcp_config: str) -> tuple[Path, Path]:
    directory = home / ".config" / "devin"
    directory.mkdir(parents=True, exist_ok=True)
    config_path, mcp_path = directory / "config.json", directory / "mcp_config.json"
    config_path.write_text(config)
    mcp_path.write_text(mcp_config)
    return config_path, mcp_path


def test_fingerprint_includes_devin_and_claude_mcp(tmp_home: Path):
    config_path, mcp_path = write_devin_files(tmp_home, "{}", "{}")
    claude = tmp_home / ".claude.json"
    claude.write_text(json.dumps({"mcpServers": {"a": {"url": "x"}}}))
    before = Devin().fingerprint_inputs()

    config_path.write_text('{"permissions": {}}')
    after_config = Devin().fingerprint_inputs()
    mcp_path.write_text('{"mcpServers": {}}')
    after_mcp = Devin().fingerprint_inputs()
    claude.write_text(json.dumps({"mcpServers": {"a": {"url": "y"}}}))
    after_claude = Devin().fingerprint_inputs()

    assert len({before, after_config, after_mcp, after_claude}) == 4


def test_fingerprint_ignores_other_claude_settings(tmp_home: Path):
    claude = tmp_home / ".claude.json"
    claude.write_text(json.dumps({"numStartups": 1, "mcpServers": {"a": {}}}))
    before = Devin().fingerprint_inputs()

    claude.write_text(json.dumps({"numStartups": 2, "mcpServers": {"a": {}}}))

    assert Devin().fingerprint_inputs() == before


def test_fingerprint_distinguishes_missing_files(tmp_home: Path):
    missing = Devin().fingerprint_inputs()
    write_devin_files(tmp_home, "", "")

    assert Devin().fingerprint_inputs() != missing


@pytest.mark.parametrize(
    "constant, value", [("DEVIN_RUN_FLAGS", ("--respect-workspace-trust", "true")), ("DEVIN_DENY", ("exec",))]
)
def test_fingerprint_changes_with_the_adapter_run_settings(tmp_home: Path, monkeypatch, constant, value):
    before = Devin().fingerprint_inputs()
    monkeypatch.setattr(devin, constant, value)

    assert Devin().fingerprint_inputs() != before
