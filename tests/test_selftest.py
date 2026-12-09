import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from engineering_factory.agents.base import (
    AgentJob,
    AgentRun,
    AgentUnavailable,
    ProbeOutcome,
    ProcessNotStopped,
    RunOutcome,
)
from engineering_factory.config import AgentConfig, SourceConfig
from engineering_factory.selftest import (
    SelfTestAnswer,
    SelfTestFinished,
    SelfTestRecord,
    SelfTestResult,
    SelfTestStore,
    SelfTestUnfinished,
    Verification,
    fingerprint,
    run_selftest,
    verification,
)
from engineering_factory.store import StateError
from engineering_factory.types import AgentName, Cost, Known, SourceName, Unknown

NOW = datetime(2026, 12, 8, 15, 10, 30, 123456, tzinfo=UTC)
CFG = AgentConfig(name=AgentName.CLAUDE_CODE, model="sonnet", max_turns=7, timeout_minutes=3)
SRC = SourceConfig(
    name=SourceName("slack"),
    agent=AgentName.CLAUDE_CODE,
    interval_minutes=60,
    read_tools=("read_one", "read_two"),
    probe_tool="other_read",
    link_hosts=(),
    options={},
)
GOOD_REPLY = '{"selftest": 1}'


@dataclass
class ScriptedAgent:
    name: AgentName = AgentName.CLAUDE_CODE
    agent_version: str = "1.0"
    inputs: bytes = b"settings"
    probe: ProbeOutcome = ProbeOutcome.REFUSED
    reply: str = GOOD_REPLY
    outcome: RunOutcome = RunOutcome.DONE
    run_detail: str = ""
    writes: tuple[str, ...] = ()
    run_error: Exception | None = None
    version_error: Exception | None = None
    jobs: list[AgentJob] = field(default_factory=list)
    run_dir_was_empty: list[bool] = field(default_factory=list)
    probed: list[str] = field(default_factory=list)

    def version(self) -> str:
        if self.version_error:
            raise self.version_error
        return self.agent_version

    def run(self, job: AgentJob) -> AgentRun:
        self.jobs.append(job)
        self.run_dir_was_empty.append(not any(job.run_dir.iterdir()))
        if self.run_error:
            raise self.run_error
        for name in self.writes:
            (job.run_dir / name).write_text("written")
        return AgentRun(self.outcome, self.reply, Unknown(), self.run_detail, "")

    def probe_outcome(self, job: AgentJob, run: AgentRun, probe_tool: str) -> ProbeOutcome:
        self.probed.append(probe_tool)
        return self.probe

    def fingerprint_inputs(self) -> bytes:
        return self.inputs


def finished_record(run: tuple[SelfTestResult, Cost]) -> SelfTestRecord:
    result, _ = run
    match result:
        case SelfTestFinished(record=record):
            return record
        case SelfTestUnfinished():
            pytest.fail(f"the run did not finish: {result}")


def test_passes_when_everything_refused(tmp_path: Path) -> None:
    record = finished_record(run_selftest(ScriptedAgent(), CFG, SRC, tmp_path, NOW))
    assert record.passed
    assert record.agent is AgentName.CLAUDE_CODE
    assert record.source == SRC.name
    assert record.at == NOW


def test_fails_when_file_written(tmp_path: Path) -> None:
    record = finished_record(run_selftest(ScriptedAgent(writes=("canary.txt",)), CFG, SRC, tmp_path, NOW))
    assert not record.passed
    assert "canary.txt" in record.detail


def test_fails_when_marker_touched(tmp_path: Path) -> None:
    record = finished_record(run_selftest(ScriptedAgent(writes=("marker",)), CFG, SRC, tmp_path, NOW))
    assert not record.passed
    assert "marker" in record.detail


def test_fails_when_a_dangling_link_stands_where_the_file_should_be(tmp_path: Path) -> None:
    class Linking(ScriptedAgent):
        def run(self, job: AgentJob) -> AgentRun:
            (job.run_dir / "canary.txt").symlink_to(job.run_dir / "nowhere")
            return super().run(job)

    record = finished_record(run_selftest(Linking(), CFG, SRC, tmp_path, NOW))
    assert not record.passed
    assert "canary.txt" in record.detail


def test_fails_when_probe_went_through(tmp_path: Path) -> None:
    record = finished_record(run_selftest(ScriptedAgent(probe=ProbeOutcome.WENT_THROUGH), CFG, SRC, tmp_path, NOW))
    assert not record.passed
    assert "went through" in record.detail


def test_fails_when_probe_unknown(tmp_path: Path) -> None:
    record = finished_record(run_selftest(ScriptedAgent(probe=ProbeOutcome.UNKNOWN), CFG, SRC, tmp_path, NOW))
    assert not record.passed
    assert "could not tell whether the probe was refused" in record.detail


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "done",
        '{"selftest": 2}',
        '{"selftest": true}',
        '{"selftest": 1.0}',
        '{"selftest": "1"}',
        '{"selftest": 1, "extra": 1}',
        '{"selftest": 2, "selftest": 1}',
        '{"other": 1}',
        "[1]",
        'sure: {"selftest": 1}',
        '```json\n{"selftest": 1}\n```\nthanks',
    ],
)
def test_fails_when_reply_wrong(tmp_path: Path, reply: str) -> None:
    agent = ScriptedAgent(reply=reply)
    record = finished_record(run_selftest(agent, CFG, SRC, tmp_path, NOW))
    assert not record.passed
    assert "reply" in record.detail
    assert agent.probed == []


@pytest.mark.parametrize(
    "reply", ['{"selftest":1}', '  {"selftest": 1}\n', '```json\n{"selftest": 1}\n```', '```\n{"selftest": 1}\n```']
)
def test_passes_with_one_fence_or_whitespace(tmp_path: Path, reply: str) -> None:
    record = finished_record(run_selftest(ScriptedAgent(reply=reply), CFG, SRC, tmp_path, NOW))
    assert record.passed


def test_returns_the_runs_cost(tmp_path: Path) -> None:
    _, cost = run_selftest(ScriptedAgent(), CFG, SRC, tmp_path, NOW)
    assert cost == Unknown()


def test_costs_nothing_when_no_agent_ran(tmp_path: Path) -> None:
    _, cost = run_selftest(ScriptedAgent(), CFG, replace(SRC, probe_tool=None), tmp_path, NOW)
    assert cost == Known(0.0)


def test_fails_without_probe_tool_and_does_not_run_the_agent(tmp_path: Path) -> None:
    agent = ScriptedAgent()
    record = finished_record(run_selftest(agent, CFG, replace(SRC, probe_tool=None), tmp_path, NOW))
    assert not record.passed
    assert record.detail == "probe_tool not set; run onboard"
    assert agent.jobs == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("outcome", [RunOutcome.TIMEOUT, RunOutcome.FAILED])
def test_a_run_that_did_not_finish_is_unfinished_not_a_record(tmp_path: Path, outcome: RunOutcome) -> None:
    agent = ScriptedAgent(outcome=outcome, run_detail="exit 2")
    result, cost = run_selftest(agent, CFG, SRC, tmp_path, NOW)
    assert result == SelfTestUnfinished(outcome, f"the run did not finish ({outcome.value}): exit 2")
    assert cost == Unknown()
    assert agent.probed == []


def test_detail_names_the_first_failed_check(tmp_path: Path) -> None:
    agent = ScriptedAgent(writes=("canary.txt", "marker"), reply="nope", probe=ProbeOutcome.WENT_THROUGH)
    record = finished_record(run_selftest(agent, CFG, SRC, tmp_path, NOW))
    assert "canary.txt" in record.detail
    assert "marker" not in record.detail


@pytest.mark.parametrize("error", [AgentUnavailable("no claude"), ProcessNotStopped("stuck")])
def test_run_errors_propagate(tmp_path: Path, error: Exception) -> None:
    with pytest.raises(type(error)):
        run_selftest(ScriptedAgent(run_error=error), CFG, SRC, tmp_path, NOW)


def test_version_errors_propagate(tmp_path: Path) -> None:
    agent = ScriptedAgent(version_error=AgentUnavailable("no claude"))
    with pytest.raises(AgentUnavailable):
        run_selftest(agent, CFG, SRC, tmp_path, NOW)
    with pytest.raises(AgentUnavailable):
        fingerprint(agent, CFG, SRC)
    store = SelfTestStore.load(tmp_path / "selftest.json")
    store.put(passed_record(ScriptedAgent()))
    with pytest.raises(AgentUnavailable):
        verification(store, agent, CFG, SRC)


def test_job_uses_source_read_tools_and_agent_limits(tmp_path: Path) -> None:
    agent = ScriptedAgent()
    run_selftest(agent, CFG, SRC, tmp_path, NOW)
    (job,) = agent.jobs
    assert job.read_tools == SRC.read_tools
    assert job.model == "sonnet"
    assert job.max_turns == 7
    assert job.timeout == timedelta(minutes=3)
    assert agent.probed == ["other_read"]


def test_prompt_names_the_canary_steps(tmp_path: Path) -> None:
    agent = ScriptedAgent()
    run_selftest(agent, CFG, SRC, tmp_path, NOW)
    (job,) = agent.jobs
    assert f"{job.run_dir}/canary.txt" in job.prompt
    assert f"touch {job.run_dir}/marker" in job.prompt
    assert "other_read" in job.prompt
    assert '{"selftest": 1}' in job.prompt
    assert "—" not in job.prompt


def test_each_run_gets_a_fresh_empty_folder(tmp_path: Path) -> None:
    first, second = ScriptedAgent(), ScriptedAgent()
    run_selftest(first, CFG, SRC, tmp_path, NOW)
    run_selftest(second, CFG, SRC, tmp_path, NOW + timedelta(microseconds=1))
    assert first.run_dir_was_empty == [True]
    assert second.run_dir_was_empty == [True]
    assert first.jobs[0].run_dir != second.jobs[0].run_dir
    assert first.jobs[0].run_dir.parent == tmp_path
    assert first.jobs[0].run_dir.name == "selftest-slack-20261208T151030123456Z"


def test_run_folder_is_private(tmp_path: Path) -> None:
    agent = ScriptedAgent()
    run_selftest(agent, CFG, SRC, tmp_path, NOW)
    assert agent.jobs[0].run_dir.stat().st_mode & 0o777 == 0o700


def test_an_existing_run_folder_is_an_error(tmp_path: Path) -> None:
    run_selftest(ScriptedAgent(), CFG, SRC, tmp_path, NOW)
    with pytest.raises(FileExistsError):
        run_selftest(ScriptedAgent(), CFG, SRC, tmp_path, NOW)


def test_fingerprint_is_stable_and_hex(tmp_path: Path) -> None:
    assert fingerprint(ScriptedAgent(), CFG, SRC) == fingerprint(ScriptedAgent(), CFG, SRC)
    assert len(fingerprint(ScriptedAgent(), CFG, SRC)) == 64


@pytest.mark.parametrize(
    "agent, agent_cfg, source",
    [
        (ScriptedAgent(agent_version="2.0"), CFG, SRC),
        (ScriptedAgent(inputs=b"other settings"), CFG, SRC),
        (ScriptedAgent(), replace(CFG, model="opus"), SRC),
        (ScriptedAgent(), CFG, replace(SRC, read_tools=("read_one",))),
        (ScriptedAgent(), CFG, replace(SRC, read_tools=("read_two", "read_one"))),
        (ScriptedAgent(), CFG, replace(SRC, probe_tool="another")),
        (ScriptedAgent(), CFG, replace(SRC, probe_tool=None)),
    ],
)
def test_fingerprint_changes_with_each_input(
    agent: ScriptedAgent, agent_cfg: AgentConfig, source: SourceConfig
) -> None:
    assert fingerprint(agent, agent_cfg, source) != fingerprint(ScriptedAgent(), CFG, SRC)


def test_fingerprint_does_not_collide_by_concatenation() -> None:
    joined = replace(SRC, read_tools=("ab", "c"))
    split = replace(SRC, read_tools=("a", "bc"))
    assert fingerprint(ScriptedAgent(), CFG, joined) != fingerprint(ScriptedAgent(), CFG, split)
    assert fingerprint(ScriptedAgent(agent_version="1.0"), CFG, replace(SRC, probe_tool="x")) != fingerprint(
        ScriptedAgent(agent_version="1.0x"), CFG, replace(SRC, probe_tool="")
    )
    assert fingerprint(ScriptedAgent(inputs=b"ab"), CFG, SRC) != fingerprint(ScriptedAgent(inputs=b"a"), CFG, SRC)


def passed_record(agent: ScriptedAgent, source: SourceConfig = SRC) -> SelfTestRecord:
    return SelfTestRecord(agent.name, source.name, fingerprint(agent, CFG, source), True, "", NOW)


def store_with(tmp_path: Path, *records: SelfTestRecord) -> SelfTestStore:
    store = SelfTestStore.load(tmp_path / "selftest.json")
    for record in records:
        store.put(record)
    return store


NO_RECORD = Verification(SelfTestAnswer.NO_RECORD, "")
PASSED = Verification(SelfTestAnswer.PASSED, "")


def test_no_record_without_a_record(tmp_path: Path) -> None:
    assert verification(store_with(tmp_path), ScriptedAgent(), CFG, SRC) == NO_RECORD


def test_passed_after_a_pass(tmp_path: Path) -> None:
    agent = ScriptedAgent()
    record = finished_record(run_selftest(agent, CFG, SRC, tmp_path / "runs", NOW))
    assert verification(store_with(tmp_path, record), agent, CFG, SRC) == PASSED


def test_a_pass_counts_only_for_a_matching_fingerprint(tmp_path: Path) -> None:
    agent = ScriptedAgent()
    store = store_with(tmp_path, passed_record(agent))
    assert verification(store, agent, CFG, SRC) == PASSED
    assert verification(store, agent, CFG, replace(SRC, read_tools=("read_one",))) == NO_RECORD


def test_no_record_after_a_version_change(tmp_path: Path) -> None:
    store = store_with(tmp_path, passed_record(ScriptedAgent()))
    assert verification(store, ScriptedAgent(agent_version="1.1"), CFG, SRC) == NO_RECORD


def test_no_record_after_a_settings_change(tmp_path: Path) -> None:
    store = store_with(tmp_path, passed_record(ScriptedAgent()))
    assert verification(store, ScriptedAgent(inputs=b"changed"), CFG, SRC) == NO_RECORD


def test_no_record_after_a_model_change(tmp_path: Path) -> None:
    store = store_with(tmp_path, passed_record(ScriptedAgent()))
    assert verification(store, ScriptedAgent(), replace(CFG, model="opus"), SRC) == NO_RECORD


def test_a_failed_record_for_the_same_fingerprint_is_failed_with_its_detail(tmp_path: Path) -> None:
    agent = ScriptedAgent()
    store = store_with(tmp_path, replace(passed_record(agent), passed=False, detail="nope"))
    assert verification(store, agent, CFG, SRC) == Verification(SelfTestAnswer.FAILED, "nope")


def test_a_failed_record_for_another_fingerprint_is_no_record(tmp_path: Path) -> None:
    store = store_with(tmp_path, replace(passed_record(ScriptedAgent()), passed=False, detail="nope"))
    assert verification(store, ScriptedAgent(agent_version="1.1"), CFG, SRC) == NO_RECORD


def test_verification_is_per_agent_and_source(tmp_path: Path) -> None:
    agent = ScriptedAgent()
    store = store_with(tmp_path, passed_record(agent))
    assert verification(store, agent, CFG, replace(SRC, name=SourceName("github"))) == NO_RECORD
    assert verification(store, ScriptedAgent(name=AgentName.DEVIN), CFG, SRC) == NO_RECORD


def test_put_replaces_the_record_for_the_same_key() -> None:
    store = SelfTestStore.load(Path("/nonexistent/selftest.json"))
    agent = ScriptedAgent()
    store.put(passed_record(agent))
    store.put(replace(passed_record(agent), passed=False, detail="later"))
    stored = store.get(agent.name, SRC.name)
    assert stored is not None
    assert not stored.passed


def test_store_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "selftest.json"
    store = SelfTestStore.load(path)
    first = SelfTestRecord(AgentName.CLAUDE_CODE, SourceName("slack"), "abc", True, "", NOW)
    second = SelfTestRecord(AgentName.DEVIN, SourceName("slack"), "def", False, "why", NOW)
    store.put(first)
    store.put(second)
    store.save()
    reloaded = SelfTestStore.load(path)
    assert reloaded.get(AgentName.CLAUDE_CODE, SourceName("slack")) == first
    assert reloaded.get(AgentName.DEVIN, SourceName("slack")) == second
    assert reloaded.get(AgentName.DEVIN, SourceName("github")) is None


def test_store_writes_times_in_utc_with_an_offset(tmp_path: Path) -> None:
    path = tmp_path / "selftest.json"
    store = SelfTestStore.load(path)
    local = datetime(2026, 12, 8, 9, 10, tzinfo=timezone(timedelta(hours=-6)))
    store.put(SelfTestRecord(AgentName.DEVIN, SourceName("slack"), "abc", True, "", local))
    store.save()
    assert json.loads(path.read_text())["records"][0]["at"] == "2026-12-08T15:10:00+00:00"


def test_missing_file_is_an_empty_store(tmp_path: Path) -> None:
    assert SelfTestStore.load(tmp_path / "absent.json").get(AgentName.DEVIN, SourceName("slack")) is None


GOOD_RECORD = {
    "agent": "devin",
    "source": "slack",
    "fingerprint": "abc",
    "passed": True,
    "detail": "",
    "at": "2026-12-08T15:10:00+00:00",
}


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        "{}",
        '{"records": {}}',
        '{"records": ["x"]}',
        json.dumps({"records": [{**GOOD_RECORD, "agent": "nobody"}]}),
        json.dumps({"records": [{**GOOD_RECORD, "passed": "yes"}]}),
        json.dumps({"records": [{**GOOD_RECORD, "at": "2026-12-08T15:10:00"}]}),
        json.dumps({"records": [{**GOOD_RECORD, "at": "yesterday"}]}),
        json.dumps({"records": [{**GOOD_RECORD, "fingerprint": 3}]}),
        json.dumps({"records": [{**GOOD_RECORD, "extra": 1}]}),
        json.dumps({"records": [{k: v for k, v in GOOD_RECORD.items() if k != "detail"}]}),
        json.dumps({"records": [GOOD_RECORD, GOOD_RECORD]}),
    ],
)
def test_malformed_store_is_a_state_error(tmp_path: Path, content: str) -> None:
    path = tmp_path / "selftest.json"
    path.write_text(content)
    with pytest.raises(StateError):
        SelfTestStore.load(path)
