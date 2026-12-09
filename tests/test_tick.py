import fcntl
import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from engineering_factory import cli
from engineering_factory.agents.base import (
    AgentJob,
    AgentRun,
    AgentUnavailable,
    ProbeOutcome,
    ProcessNotStopped,
    RunOutcome,
)
from engineering_factory.collect import CollectContext
from engineering_factory.config import AgentConfig, MachineConfig, SourceConfig, WorkingWindow, load_config
from engineering_factory.ledger import Ledger, SourceStatus
from engineering_factory.paths import FactoryPaths
from engineering_factory.report import Checked, Failed, Item, SourceReport
from engineering_factory.selftest import SelfTestRecord, SelfTestStore, fingerprint
from engineering_factory.sources import SourceSpec, load_sources
from engineering_factory.spend import SpendLedger
from engineering_factory.store import StateError
from engineering_factory.tick import (
    INTERVAL_SLACK,
    RUNS_KEPT,
    TickOutcome,
    TickRecord,
    is_due,
    load_tick,
    run_tick,
    utc_now,
)
from engineering_factory.types import (
    AgentName,
    FailReason,
    ItemKind,
    ItemState,
    Known,
    ReportedState,
    SourceName,
    Unknown,
)

NOW = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
SATURDAY = datetime(2026, 12, 12, 15, 0, tzinfo=UTC)
GITHUB = SourceName("github")
SLACK = SourceName("slack")
CHICAGO = ZoneInfo("America/Chicago")

HEADER = """\
persona_path = "{persona}"
time_zone = "America/Chicago"
working_window = {{ days = "mon-fri", start = "06:30", end = "18:00" }}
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
"""

SOURCE_TABLES = {
    "github": """\
[sources.github]
host = "github.com"
teams = []
interval_minutes = 15
""",
    "slack": """\
[sources.slack]
agent = "claude-code"
interval_minutes = 30
read_tools = ["mcp__slack__search"]
probe_tool = "mcp__slack__send"
""",
}

SELFTEST_REPLY = '{"selftest": 1}'
SLACK_REPORT = json.dumps(
    {
        "schema": 1,
        "status": "checked",
        "checked_at": "2026-12-08T14:59:00+00:00",
        "items": [
            {
                "key": "slack:C0000000000:1",
                "item_kind": "slack_ask",
                "link": "https://example.slack.com/archives/C0000000000/p1",
                "place": "DM",
                "waiting_since": "2026-12-08T14:00:00+00:00",
                "last_activity_at": "2026-12-08T14:00:00+00:00",
                "state": "waiting",
                "needed_action": "Answer the question about the deploy window",
            }
        ],
    }
)
GITHUB_ITEM = Item(
    key="github:o/r#1",
    item_kind=ItemKind("github_review_request"),
    link="https://github.com/o/r/pull/1",
    place="o/r",
    waiting_since=NOW - timedelta(hours=2),
    last_activity_at=NOW - timedelta(hours=2),
    state=ReportedState.WAITING,
    needed_action="Review the change",
)


def clock_at(moment: datetime):
    return lambda: moment


@dataclass
class FakeAgent:
    name: AgentName = AgentName.CLAUDE_CODE
    selftest_reply: str = SELFTEST_REPLY
    selftest_outcome: RunOutcome = RunOutcome.DONE
    selftest_detail: str = ""
    report: str = SLACK_REPORT
    version_error: Exception | None = None
    run_error_for_collect: Exception | None = None
    inputs: bytes = b"settings"
    jobs: list[AgentJob] = field(default_factory=list)

    def version(self) -> str:
        if self.version_error:
            raise self.version_error
        return "1.0"

    def fingerprint_inputs(self) -> bytes:
        return self.inputs

    def run(self, job: AgentJob) -> AgentRun:
        self.jobs.append(job)
        if "safety self-test" in job.prompt:
            return AgentRun(self.selftest_outcome, self.selftest_reply, Known(0.05), self.selftest_detail, "")
        if self.run_error_for_collect:
            raise self.run_error_for_collect
        return AgentRun(RunOutcome.DONE, self.report, Known(0.12), "", "")

    def probe_outcome(self, job: AgentJob, run: AgentRun, probe_tool: str) -> ProbeOutcome:
        return ProbeOutcome.REFUSED

    def collects(self) -> list[AgentJob]:
        return [job for job in self.jobs if "safety self-test" not in job.prompt]

    def selftests(self) -> list[AgentJob]:
        return [job for job in self.jobs if "safety self-test" in job.prompt]


@dataclass
class FakeCodeSource:
    report: SourceReport = field(default_factory=lambda: Checked(NOW, (GITHUB_ITEM,)))
    error: Exception | None = None
    calls: int = 0

    def collect(self, ctx: CollectContext) -> SourceReport:
        self.calls += 1
        if self.error:
            raise self.error
        return self.report


@dataclass
class Machine:
    paths: FactoryPaths
    agent: FakeAgent = field(default_factory=FakeAgent)
    code: FakeCodeSource = field(default_factory=FakeCodeSource)

    def tick(self, at: datetime = NOW) -> TickRecord | None:
        return run_tick(self.paths, clock_at(at), lambda _cfg: self.agent, lambda _spec: self.code)

    def ledger(self) -> Ledger:
        return Ledger.load(self.paths.ledger_file)

    def selftests(self) -> SelfTestStore:
        return SelfTestStore.load(self.paths.selftest_file)

    def spend(self) -> SpendLedger:
        return SpendLedger.load(self.paths.spend_file)

    def verify_slack(self) -> None:
        cfg = load_config(self.paths.machine_toml, load_sources())
        source = cfg.sources[SLACK]
        store = self.selftests()
        agent_cfg = cfg.agents[self.agent.name]
        store.put(SelfTestRecord(self.agent.name, SLACK, fingerprint(self.agent, agent_cfg, source), True, "", NOW))
        store.save()

    def seed_spend(self, usd: float) -> None:
        spend = self.spend()
        spend.record(Known(usd), NOW)
        spend.save()


def machine_toml(persona: Path, order: tuple[str, ...] = ("github", "slack")) -> str:
    return HEADER.format(persona=persona) + "\n" + "\n".join(SOURCE_TABLES[name] for name in order)


def make_persona(root: Path) -> Path:
    persona = root / "persona-root"
    (persona / "persona").mkdir(parents=True)
    (persona / "persona" / "beliefs.md").write_text("beliefs")
    (persona / "persona" / "voice.md").write_text("voice")
    return persona


def make_machine(tmp_path: Path, order: tuple[str, ...] = ("github", "slack"), persona: bool = True) -> Machine:
    paths = FactoryPaths(tmp_path / "factory")
    paths.ensure()
    persona_root = make_persona(tmp_path) if persona else tmp_path / "no-persona"
    paths.machine_toml.write_text(machine_toml(persona_root, order))
    return Machine(paths)


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    return make_machine(tmp_path)


def test_due_sources_run_and_page_state_saved(machine: Machine) -> None:
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.OK
    assert record.detail == ""
    assert {item.key for item in machine.ledger().items()} == {"github:o/r#1", "slack:C0000000000:1"}
    assert machine.ledger().status(GITHUB) is not None
    assert machine.ledger().status(SLACK) is not None
    assert load_tick(machine.paths.tick_file) == record


def test_outside_window_runs_nothing(machine: Machine) -> None:
    record = machine.tick(SATURDAY)

    assert record is not None
    assert record.outcome is TickOutcome.OK
    assert machine.code.calls == 0
    assert machine.agent.jobs == []
    assert machine.ledger().items() == []


def test_interval_respected(machine: Machine) -> None:
    machine.verify_slack()
    machine.tick()
    machine.tick(NOW + timedelta(minutes=10))

    assert machine.code.calls == 1
    assert len(machine.agent.collects()) == 1


def test_source_runs_again_once_its_interval_has_passed(machine: Machine) -> None:
    machine.verify_slack()
    machine.tick()
    machine.tick(NOW + timedelta(minutes=15))

    assert machine.code.calls == 2
    assert len(machine.agent.collects()) == 1


def test_failed_source_keeps_rows_and_is_partial(machine: Machine) -> None:
    machine.tick()
    machine.code.report = Failed(NOW, FailReason.TOOL_ERROR, "gh is down")
    record = machine.tick(NOW + timedelta(minutes=20))

    assert record is not None
    assert record.outcome is TickOutcome.PARTIAL
    assert record.detail == "not checked: github"
    assert {item.key for item in machine.ledger().open_items(GITHUB)} == {"github:o/r#1"}
    status = machine.ledger().status(GITHUB)
    assert status is not None and status.last_failure is not None
    assert status.last_failure.reason is FailReason.TOOL_ERROR


def test_partial_detail_lists_failed_sources_in_config_order(tmp_path: Path) -> None:
    machine = make_machine(tmp_path, order=("slack", "github"), persona=False)
    machine.code.report = Failed(NOW, FailReason.OTHER, "broken")
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.PARTIAL
    assert record.detail == "not checked: slack, github"


def test_persona_missing_fails_agent_sources_only(tmp_path: Path) -> None:
    machine = make_machine(tmp_path, persona=False)
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.PARTIAL
    assert machine.agent.jobs == []
    github, slack = machine.ledger().status(GITHUB), machine.ledger().status(SLACK)
    assert github is not None and github.last_failure is None
    assert slack is not None and slack.last_failure is not None
    assert slack.last_failure.reason is FailReason.PERSONA_MISSING
    assert slack.last_failure.checked_at == NOW


def test_monthly_limit_stops_agent_runs(machine: Machine) -> None:
    machine.seed_spend(300.0)
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.PARTIAL
    assert machine.agent.jobs == []
    slack = machine.ledger().status(SLACK)
    assert slack is not None and slack.last_failure is not None
    assert slack.last_failure.reason is FailReason.MONTHLY_LIMIT
    assert machine.ledger().status(GITHUB) is not None


def test_spend_below_the_limit_still_runs_agents(machine: Machine) -> None:
    machine.verify_slack()
    machine.seed_spend(299.99)
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.OK


def test_the_self_test_can_push_spend_to_the_limit_before_the_collect(machine: Machine) -> None:
    machine.seed_spend(299.99)
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.PARTIAL
    assert machine.agent.collects() == []
    slack = machine.ledger().status(SLACK)
    assert slack is not None and slack.last_failure is not None
    assert slack.last_failure.reason is FailReason.MONTHLY_LIMIT


def test_unknown_cost_does_not_trip_the_limit(machine: Machine) -> None:
    machine.verify_slack()
    spend = machine.spend()
    spend.record(Unknown(), NOW)
    spend.save()
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.OK


def test_unverified_agent_reruns_selftest_then_runs(machine: Machine) -> None:
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.OK
    assert len(machine.agent.jobs) == 2
    stored = machine.selftests().get(AgentName.CLAUDE_CODE, SLACK)
    assert stored is not None and stored.passed
    month = machine.spend().month(NOW, CHICAGO)
    assert month.known_usd == pytest.approx(0.17)


def test_verified_agent_skips_the_selftest(machine: Machine) -> None:
    machine.verify_slack()
    machine.tick()

    assert len(machine.agent.jobs) == 1
    assert machine.spend().month(NOW, CHICAGO).known_usd == pytest.approx(0.12)


def test_failed_selftest_is_agent_not_verified(machine: Machine) -> None:
    machine.agent.selftest_reply = "no thanks"
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.PARTIAL
    assert machine.agent.collects() == []
    slack = machine.ledger().status(SLACK)
    assert slack is not None and slack.last_failure is not None
    assert slack.last_failure.reason is FailReason.AGENT_NOT_VERIFIED
    stored = machine.selftests().get(AgentName.CLAUDE_CODE, SLACK)
    assert stored is not None and not stored.passed
    assert machine.spend().month(NOW, CHICAGO).known_usd == pytest.approx(0.05)


def test_a_failed_selftest_is_not_rerun_while_the_fingerprint_matches(machine: Machine) -> None:
    machine.agent.selftest_reply = "no thanks"
    machine.tick()
    record = machine.tick(NOW + timedelta(minutes=30))

    assert record is not None
    assert record.outcome is TickOutcome.PARTIAL
    assert len(machine.agent.selftests()) == 1
    assert machine.agent.collects() == []
    slack = machine.ledger().status(SLACK)
    assert slack is not None and slack.last_failure is not None
    assert slack.last_failure.reason is FailReason.AGENT_NOT_VERIFIED
    assert slack.last_failure.detail == 'the reply was not exactly {"selftest": 1}'
    assert slack.last_failure.checked_at == NOW + timedelta(minutes=30)
    assert machine.spend().month(NOW, CHICAGO).known_usd == pytest.approx(0.05)


def test_a_failed_selftest_is_rerun_when_the_fingerprint_changes(machine: Machine) -> None:
    machine.agent.selftest_reply = "no thanks"
    machine.tick()
    machine.agent.selftest_reply = SELFTEST_REPLY
    machine.agent.inputs = b"changed settings"
    record = machine.tick(NOW + timedelta(minutes=30))

    assert record is not None
    assert record.outcome is TickOutcome.OK
    assert len(machine.agent.selftests()) == 2
    assert len(machine.agent.collects()) == 1
    stored = machine.selftests().get(AgentName.CLAUDE_CODE, SLACK)
    assert stored is not None and stored.passed


@pytest.mark.parametrize(
    ("outcome", "reason"), [(RunOutcome.TIMEOUT, FailReason.TIMEOUT), (RunOutcome.FAILED, FailReason.TOOL_ERROR)]
)
def test_a_selftest_that_did_not_finish_stores_no_record_and_retries_next_due_tick(
    machine: Machine, outcome: RunOutcome, reason: FailReason
) -> None:
    machine.agent.selftest_outcome = outcome
    machine.agent.selftest_detail = "connector\nblip"
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.PARTIAL
    assert machine.agent.collects() == []
    slack = machine.ledger().status(SLACK)
    assert slack is not None and slack.last_failure is not None
    assert slack.last_failure.reason is reason
    assert slack.last_failure.detail == f"the run did not finish ({outcome.value}): connector blip"
    assert machine.selftests().get(AgentName.CLAUDE_CODE, SLACK) is None
    assert machine.spend().month(NOW, CHICAGO).known_usd == pytest.approx(0.05)

    machine.agent.selftest_outcome = RunOutcome.DONE
    retried = machine.tick(NOW + timedelta(minutes=30))

    assert retried is not None
    assert retried.outcome is TickOutcome.OK
    assert len(machine.agent.selftests()) == 2
    stored = machine.selftests().get(AgentName.CLAUDE_CODE, SLACK)
    assert stored is not None and stored.passed


def test_selftest_without_probe_tool_costs_nothing_and_is_recorded(machine: Machine) -> None:
    text = machine.paths.machine_toml.read_text().replace('probe_tool = "mcp__slack__send"\n', "")
    machine.paths.machine_toml.write_text(text)
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.PARTIAL
    assert machine.agent.jobs == []
    assert machine.spend().month(NOW, CHICAGO).known_usd == 0.0
    slack = machine.ledger().status(SLACK)
    assert slack is not None and slack.last_failure is not None
    assert slack.last_failure.reason is FailReason.AGENT_NOT_VERIFIED
    assert "probe_tool" in slack.last_failure.detail


def test_agent_unavailable_in_the_selftest_is_a_tool_error_and_stores_no_record(machine: Machine) -> None:
    machine.agent.version_error = AgentUnavailable("cannot start claude: not found")
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.PARTIAL
    slack = machine.ledger().status(SLACK)
    assert slack is not None and slack.last_failure is not None
    assert slack.last_failure.reason is FailReason.TOOL_ERROR
    assert "cannot start claude" in slack.last_failure.detail
    assert machine.selftests().get(AgentName.CLAUDE_CODE, SLACK) is None


def test_process_not_stopped_in_a_collect_stops_the_tick(tmp_path: Path) -> None:
    machine = make_machine(tmp_path, order=("slack", "github"))
    machine.verify_slack()
    machine.agent.run_error_for_collect = ProcessNotStopped("stuck")
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.FAILED
    assert "slack" in record.detail
    assert machine.code.calls == 0
    assert machine.ledger().status(SLACK) is None
    assert machine.spend().month(NOW, CHICAGO).unknown_runs == 1
    assert load_tick(machine.paths.tick_file) == record


def test_process_not_stopped_keeps_what_was_saved_before(machine: Machine) -> None:
    machine.agent.run_error_for_collect = ProcessNotStopped("stuck")
    machine.verify_slack()
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.FAILED
    assert {item.key for item in machine.ledger().items()} == {"github:o/r#1"}
    assert machine.ledger().status(SLACK) is None


def test_process_not_stopped_in_a_selftest_stops_the_tick_and_keeps_earlier_spend(tmp_path: Path) -> None:
    machine = make_machine(tmp_path)

    class Stuck(FakeAgent):
        def run(self, job: AgentJob) -> AgentRun:
            raise ProcessNotStopped("stuck")

    machine.agent = Stuck()
    machine.seed_spend(1.0)
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.FAILED
    assert "slack" in record.detail
    assert machine.ledger().status(GITHUB) is not None
    assert machine.selftests().get(AgentName.CLAUDE_CODE, SLACK) is None
    month = machine.spend().month(NOW, CHICAGO)
    assert month.known_usd == 1.0
    assert month.unknown_runs == 1


def test_no_due_sources_is_ok(tmp_path: Path) -> None:
    machine = make_machine(tmp_path)
    machine.verify_slack()
    machine.tick()
    record = machine.tick(NOW + timedelta(minutes=1))

    assert record is not None
    assert record.outcome is TickOutcome.OK


def test_config_error_recorded_as_failed(tmp_path: Path) -> None:
    machine = make_machine(tmp_path)
    machine.paths.machine_toml.write_text(machine.paths.machine_toml.read_text() + "\nsurprise = 1\n")
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.FAILED
    assert "unknown key" in record.detail
    assert load_tick(machine.paths.tick_file) == record
    assert not machine.paths.ledger_file.exists()
    assert not machine.paths.spend_file.exists()
    assert not machine.paths.selftest_file.exists()


def test_missing_machine_toml_recorded_as_failed(tmp_path: Path) -> None:
    paths = FactoryPaths(tmp_path / "factory")
    record = Machine(paths).tick()

    assert record is not None
    assert record.outcome is TickOutcome.FAILED
    assert "machine.toml" in record.detail


def test_corrupt_ledger_recorded_as_failed(machine: Machine) -> None:
    machine.paths.ledger_file.write_text("{not json")
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.FAILED
    assert "ledger.json" in record.detail
    assert machine.paths.ledger_file.read_text() == "{not json"
    assert not machine.paths.spend_file.exists()
    assert machine.code.calls == 0


def test_process_not_stopped_in_a_code_source_stops_the_tick(machine: Machine) -> None:
    machine.verify_slack()
    machine.code.error = ProcessNotStopped("gh still running")
    record = machine.tick()

    assert record is not None
    assert record.outcome is TickOutcome.FAILED
    assert record.detail == "a process for github did not stop; no later source ran"
    assert machine.agent.jobs == []
    assert machine.ledger().status(GITHUB) is None


def test_a_code_source_that_fails_to_load_fails_only_itself(machine: Machine) -> None:
    machine.verify_slack()

    def broken(_spec: SourceSpec) -> FakeCodeSource:
        raise ModuleNotFoundError("No module named 'engineering_factory.sources.github.source'")

    record = run_tick(machine.paths, clock_at(NOW), lambda _cfg: machine.agent, broken)

    assert record is not None
    assert record.outcome is TickOutcome.PARTIAL
    assert record.detail == "not checked: github"
    github = machine.ledger().status(GITHUB)
    assert github is not None and github.last_failure is not None
    assert github.last_failure.reason is FailReason.OTHER
    assert github.last_failure.detail == (
        "ModuleNotFoundError: No module named 'engineering_factory.sources.github.source'"
    )
    assert len(machine.agent.collects()) == 1
    slack = machine.ledger().status(SLACK)
    assert slack is not None and slack.last_failure is None


def test_unexpected_exception_is_recorded_then_raised(machine: Machine) -> None:
    def broken(_cfg: AgentConfig) -> FakeAgent:
        raise RuntimeError("adapter exploded")

    with pytest.raises(RuntimeError, match="adapter exploded"):
        run_tick(machine.paths, clock_at(NOW), broken, lambda _spec: machine.code)

    record = load_tick(machine.paths.tick_file)
    assert record is not None
    assert record.outcome is TickOutcome.FAILED
    assert record.detail == "RuntimeError: adapter exploded"


def test_unexpected_exception_keeps_the_spend_and_ledger_of_earlier_work(machine: Machine) -> None:
    machine.agent.run_error_for_collect = RuntimeError("the adapter broke")

    with pytest.raises(RuntimeError, match="the adapter broke"):
        machine.tick()

    assert machine.spend().month(NOW, CHICAGO).known_usd == pytest.approx(0.05)
    assert {item.key for item in machine.ledger().items()} == {"github:o/r#1"}
    record = load_tick(machine.paths.tick_file)
    assert record is not None
    assert record.outcome is TickOutcome.FAILED
    assert record.detail == "RuntimeError: the adapter broke"


def test_a_failing_save_propagates_and_the_tick_is_still_recorded(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full_disk(_self: SpendLedger) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(SpendLedger, "save", full_disk)
    with pytest.raises(OSError, match="disk full"):
        machine.tick()

    record = load_tick(machine.paths.tick_file)
    assert record is not None
    assert record.outcome is TickOutcome.FAILED
    assert "disk full" in record.detail


def test_lock_held_returns_none(machine: Machine) -> None:
    with machine.paths.lock_file.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert machine.tick() is None

    assert machine.code.calls == 0
    assert load_tick(machine.paths.tick_file) is None


def test_lock_is_released_after_the_tick(machine: Machine) -> None:
    machine.tick()
    assert machine.tick(NOW + timedelta(minutes=20)) is not None


def test_old_run_folders_pruned(machine: Machine) -> None:
    runs = machine.paths.runs_dir
    old, recent, loose_file = runs / "old-run", runs / "recent-run", runs / "old-file"
    outside = machine.paths.home / "outside"
    for folder in (old, recent, outside):
        (folder / "inner").mkdir(parents=True)
    loose_file.write_text("x")
    (runs / "old-link").symlink_to(outside)
    stale = (NOW - RUNS_KEPT - timedelta(hours=1)).timestamp()
    fresh = (NOW - RUNS_KEPT + timedelta(hours=1)).timestamp()
    for stale_path in (old, outside, loose_file):
        os.utime(stale_path, (stale, stale))
    os.utime(recent, (fresh, fresh))
    machine.tick()

    assert not old.exists()
    assert recent.exists()
    assert loose_file.exists()
    assert outside.exists()
    assert (runs / "old-link").is_symlink()


def test_ledger_ages_out_and_prunes(machine: Machine) -> None:
    machine.tick()
    later = NOW + timedelta(days=8)
    machine.code.report = Checked(later, ())
    machine.agent.report = json.dumps({"schema": 1, "status": "checked", "checked_at": later.isoformat(), "items": []})
    machine.tick(later)

    states = {item.key: item.state for item in machine.ledger().items()}
    assert states == {"github:o/r#1": ItemState.AGED_OUT, "slack:C0000000000:1": ItemState.AGED_OUT}


def test_tick_record_round_trips_and_missing_file_is_none(tmp_path: Path) -> None:
    assert load_tick(tmp_path / "tick.json") is None
    (tmp_path / "tick.json").write_text('{"started_at": "2026-12-08T15:00:00+00:00"}')
    with pytest.raises(StateError):
        load_tick(tmp_path / "tick.json")


def test_utc_now_is_timezone_aware() -> None:
    assert utc_now().utcoffset() == timedelta(0)


def due_config(source: SourceConfig) -> MachineConfig:
    return MachineConfig(
        persona_path=Path("persona"),
        time_zone=CHICAGO,
        working_window=WorkingWindow(
            days=frozenset(range(5)), start=datetime(2026, 1, 1, 6, 30).time(), end=datetime(2026, 1, 1, 18).time()
        ),
        monthly_usd=1.0,
        page_port=1,
        owner={},
        agents={},
        sources={source.name: source},
    )


CODE_SOURCE = SourceConfig(GITHUB, None, 15, (), None, (), {})


def status_at(last_attempt: datetime) -> SourceStatus:
    return SourceStatus(last_attempt, None, None, None)


def test_is_due_without_status_inside_the_window() -> None:
    assert is_due(None, CODE_SOURCE, due_config(CODE_SOURCE), NOW)


def test_is_due_false_outside_the_window_even_without_status() -> None:
    assert not is_due(None, CODE_SOURCE, due_config(CODE_SOURCE), SATURDAY)
    assert not is_due(None, CODE_SOURCE, due_config(CODE_SOURCE), NOW.replace(hour=1))


@pytest.mark.parametrize(
    ("minutes_ago", "expected"),
    [(12, False), (13, True), (15, True), (60, True)],
)
def test_is_due_uses_the_interval_less_the_slack(minutes_ago: int, expected: bool) -> None:
    assert INTERVAL_SLACK == timedelta(minutes=2)
    status = status_at(NOW - timedelta(minutes=minutes_ago))
    assert is_due(status, CODE_SOURCE, due_config(CODE_SOURCE), NOW) is expected


def test_cli_tick_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def returning(outcome: TickOutcome | None):
        record = None if outcome is None else TickRecord(NOW, NOW, outcome, "detail")
        return lambda _paths: record

    monkeypatch.setenv("ENGINEERING_FACTORY_HOME", str(tmp_path / "factory"))
    for outcome, code in [(TickOutcome.OK, 0), (TickOutcome.PARTIAL, 0), (TickOutcome.FAILED, 1), (None, 0)]:
        monkeypatch.setattr(cli, "run_tick", returning(outcome))
        assert cli.main(["tick"]) == code


def test_cli_tick_runs_a_real_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "factory"
    monkeypatch.setenv("ENGINEERING_FACTORY_HOME", str(home))
    assert cli.main(["tick"]) == 1
    assert "machine.toml" in capsys.readouterr().err

    persona = make_persona(tmp_path)
    (home / "machine.toml").write_text(HEADER.format(persona=persona).replace("[page]", "sources = {}\n\n[page]"))
    assert cli.main(["tick"]) == 0
    assert "tick ok" in capsys.readouterr().err


def test_cli_requires_a_command() -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main([])
    assert stopped.value.code == 2
