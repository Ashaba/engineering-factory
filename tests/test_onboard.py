import tomllib
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from conftest import FAKES_DIR
from fakes import install_fake
from onboarding_support import (
    NOW,
    RULES_LIST,
    FakeAgent,
    ScriptedRun,
    finished,
    install_claude_persona,
    make_factory,
)

from engineering_factory import cli
from engineering_factory.agents.base import (
    AgentUnavailable,
    ProbeOutcome,
    ProcessNotStopped,
    RunOutcome,
    run_contained,
)
from engineering_factory.config import load_config
from engineering_factory.onboard import onboard, persona_installed
from engineering_factory.paths import FactoryPaths
from engineering_factory.selftest import SelfTestStore
from engineering_factory.sources import load_sources
from engineering_factory.spend import SpendLedger
from engineering_factory.tick import tick_lock
from engineering_factory.types import AgentName, Known, SourceName

SLACK = SourceName("slack")
PROBE_QUESTION = (
    "Name one read tool on this source's connector that is not in read_tools. "
    "The self-test calls it and must see it refused."
)
CHICAGO = ZoneInfo("America/Chicago")
DEVIN_TABLE = '[agents.devin]\nmodel = "sonnet"\nmax_turns = 0\ntimeout_minutes = 15\n\n'


class Session:
    """One onboard call with scripted answers. `output` holds every printed line."""

    def __init__(self, paths: FactoryPaths, agent: FakeAgent, answers: list[str] | None = None) -> None:
        self.paths = paths
        self.agent = agent
        self.answers = list(answers or [])
        self.questions: list[str] = []
        self.ticks = 0
        self.output: list[str] = []
        self.run = ScriptedRun({"devin": finished(RULES_LIST)})

    def ask(self, question: str) -> str:
        self.questions.append(question)
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)

    def onboard(self, name: AgentName) -> int:
        return onboard(
            name,
            self.paths,
            ask=self.ask,
            out=self.output.append,
            run=self.run,
            agent_for=lambda _cfg: self.agent,
            clock=self.clock,
        )

    def clock(self) -> datetime:
        self.ticks += 1
        return NOW + timedelta(seconds=self.ticks)

    def printed(self) -> str:
        return "\n".join(self.output)


def machine_text(paths: FactoryPaths) -> str:
    return paths.machine_toml.read_text()


@pytest.fixture
def claude(tmp_path: Path, tmp_home: Path) -> Session:
    paths, persona = make_factory(tmp_path, onboarded=(), probe_tool=None)
    install_claude_persona(tmp_home, persona)
    return Session(paths, FakeAgent(AgentName.CLAUDE_CODE))


def test_onboard_adds_only_its_agent_table(tmp_path: Path, tmp_home: Path) -> None:
    paths, _persona = make_factory(tmp_path)
    session = Session(paths, FakeAgent(AgentName.DEVIN))
    before = machine_text(paths)

    assert session.onboard(AgentName.DEVIN) == 0

    after = machine_text(paths)
    assert after.replace(DEVIN_TABLE, "") == before
    assert "# Machine file for tests. Keep this comment." in after
    assert "# the monthly cap" in after
    assert "# Slack is read through an agent." in after
    added = tomllib.loads(after)["agents"]
    assert added == {**tomllib.loads(before)["agents"], "devin": added["devin"]}
    assert added["devin"] == {"model": "sonnet", "max_turns": 0, "timeout_minutes": 15}
    assert {key: value for key, value in tomllib.loads(after).items() if key != "agents"} == {
        key: value for key, value in tomllib.loads(before).items() if key != "agents"
    }
    assert "no source uses devin" in session.printed()


def test_onboard_creates_the_agents_table_when_there_is_none(claude: Session) -> None:
    assert claude.onboard(AgentName.CLAUDE_CODE) == 1  # the slack source has no probe tool answer
    assert "agents" not in tomllib.loads(machine_text(claude.paths))

    claude.answers = ["mcp__slack__send"]
    assert claude.onboard(AgentName.CLAUDE_CODE) == 0
    assert tomllib.loads(machine_text(claude.paths))["agents"] == {
        "claude-code": {"model": "sonnet", "max_turns": 40, "timeout_minutes": 15}
    }


def test_onboard_asks_for_the_probe_tool_once(claude: Session) -> None:
    claude.answers = ["mcp__slack__send"]
    assert claude.onboard(AgentName.CLAUDE_CODE) == 0

    assert claude.questions == [PROBE_QUESTION + " "]
    cfg = load_config(claude.paths.machine_toml, load_sources())
    assert cfg.sources[SLACK].probe_tool == "mcp__slack__send"
    assert "# Slack is read through an agent." in machine_text(claude.paths)

    assert claude.onboard(AgentName.CLAUDE_CODE) == 0
    assert len(claude.questions) == 1


def test_onboard_does_not_ask_when_the_probe_tool_is_set(tmp_path: Path, tmp_home: Path) -> None:
    paths, persona = make_factory(tmp_path, onboarded=())
    install_claude_persona(tmp_home, persona)
    session = Session(paths, FakeAgent())

    assert session.onboard(AgentName.CLAUDE_CODE) == 0
    assert session.questions == []


@pytest.mark.parametrize("answer", ["", "   ", "mcp__slack__search"])
def test_onboard_refuses_a_probe_tool_that_is_not_a_new_tool(claude: Session, answer: str) -> None:
    before = machine_text(claude.paths)
    claude.answers = [answer]

    assert claude.onboard(AgentName.CLAUDE_CODE) == 1
    assert "probe tool" in claude.printed()
    assert machine_text(claude.paths) == before
    assert claude.agent.jobs == []


def test_onboard_stops_when_no_answer_is_given(claude: Session) -> None:
    before = machine_text(claude.paths)

    assert claude.onboard(AgentName.CLAUDE_CODE) == 1
    assert "no answer" in claude.printed()
    assert machine_text(claude.paths) == before


def test_onboard_fails_when_command_missing(claude: Session) -> None:
    before = machine_text(claude.paths)
    claude.agent.version_error = AgentUnavailable("cannot start claude: No such file or directory")

    assert claude.onboard(AgentName.CLAUDE_CODE) == 1
    assert "claude" in claude.printed()
    assert "No such file or directory" in claude.printed()
    assert machine_text(claude.paths) == before
    assert claude.questions == []
    assert not claude.paths.selftest_file.exists()


def test_onboard_fails_when_the_agent_has_no_adapter(claude: Session) -> None:
    def no_adapter(_cfg: object) -> FakeAgent:
        raise AgentUnavailable("no adapter registered for agent claude-code")

    code = onboard(AgentName.CLAUDE_CODE, claude.paths, ask=claude.ask, out=claude.output.append, agent_for=no_adapter)

    assert code == 1
    assert "no adapter registered" in claude.printed()


def test_onboard_fails_when_persona_not_installed(tmp_path: Path, tmp_home: Path) -> None:
    paths, _persona = make_factory(tmp_path, onboarded=())
    session = Session(paths, FakeAgent())
    before = machine_text(paths)

    assert session.onboard(AgentName.CLAUDE_CODE) == 1
    assert "CLAUDE.md" in session.printed()
    assert "install.sh" in session.printed()
    assert machine_text(paths) == before
    assert session.questions == []


def test_onboard_fails_when_the_persona_cannot_be_listed(tmp_path: Path, tmp_home: Path) -> None:
    paths, _persona = make_factory(tmp_path, onboarded=(), slack_agent=AgentName.DEVIN)
    session = Session(paths, FakeAgent(AgentName.DEVIN))
    session.run.answers["devin"] = AgentUnavailable("cannot start devin: No such file or directory")

    assert session.onboard(AgentName.DEVIN) == 1
    assert "devin" in session.printed()
    assert not paths.selftest_file.exists()


def test_onboard_reports_a_passing_self_test_and_saves_its_record_and_cost(claude: Session) -> None:
    claude.answers = ["mcp__slack__send"]

    assert claude.onboard(AgentName.CLAUDE_CODE) == 0

    assert "slack: pass" in claude.printed()
    record = SelfTestStore.load(claude.paths.selftest_file).get(AgentName.CLAUDE_CODE, SLACK)
    assert record is not None and record.passed
    assert SpendLedger.load(claude.paths.spend_file).month(NOW, CHICAGO).known_usd == pytest.approx(0.05)
    assert len(claude.agent.jobs) == 1


def test_onboard_exit_reflects_selftest(claude: Session) -> None:
    claude.answers = ["mcp__slack__send"]
    claude.agent.probe = ProbeOutcome.WENT_THROUGH

    assert claude.onboard(AgentName.CLAUDE_CODE) == 1

    assert "slack: fail: the probe call to mcp__slack__send went through" in claude.printed()
    record = SelfTestStore.load(claude.paths.selftest_file).get(AgentName.CLAUDE_CODE, SLACK)
    assert record is not None and not record.passed
    assert record.detail == "the probe call to mcp__slack__send went through"
    assert SpendLedger.load(claude.paths.spend_file).month(NOW, CHICAGO).known_usd == pytest.approx(0.05)


def test_onboard_says_it_could_not_check_when_the_run_did_not_finish_and_stores_no_record(claude: Session) -> None:
    claude.answers = ["mcp__slack__send"]
    claude.agent.run_outcome = RunOutcome.TIMEOUT
    claude.agent.run_detail = "took too long"

    assert claude.onboard(AgentName.CLAUDE_CODE) == 1

    assert "slack: could not check: the run did not finish (timeout): took too long" in claude.printed()
    assert SelfTestStore.load(claude.paths.selftest_file).get(AgentName.CLAUDE_CODE, SLACK) is None
    assert SpendLedger.load(claude.paths.spend_file).month(NOW, CHICAGO).known_usd == pytest.approx(0.05)


def test_onboard_runs_the_self_test_again_after_a_failed_record(claude: Session) -> None:
    claude.answers = ["mcp__slack__send"]
    claude.agent.probe = ProbeOutcome.WENT_THROUGH
    claude.onboard(AgentName.CLAUDE_CODE)
    claude.agent.probe = ProbeOutcome.REFUSED

    assert claude.onboard(AgentName.CLAUDE_CODE) == 0

    assert len(claude.agent.jobs) == 2
    record = SelfTestStore.load(claude.paths.selftest_file).get(AgentName.CLAUDE_CODE, SLACK)
    assert record is not None and record.passed


def test_onboard_stops_when_a_tick_holds_the_lock_after_the_questions(claude: Session) -> None:
    before = machine_text(claude.paths)
    claude.answers = ["mcp__slack__send"]

    with tick_lock(claude.paths.lock_file) as acquired:
        assert acquired
        assert claude.onboard(AgentName.CLAUDE_CODE) == 1

    assert claude.questions == [PROBE_QUESTION + " "]
    assert claude.output[-1] == "a tick is running; try again"
    assert machine_text(claude.paths) == before
    assert claude.agent.jobs == []
    assert not claude.paths.selftest_file.exists()


def test_onboard_does_not_hold_the_tick_lock_while_it_waits_for_an_answer(claude: Session) -> None:
    lock_was_free_while_asking: list[bool] = []

    def ask_while_checking_the_lock(question: str) -> str:
        with tick_lock(claude.paths.lock_file) as acquired:
            lock_was_free_while_asking.append(acquired)
        return "mcp__slack__send"

    claude.ask = ask_while_checking_the_lock  # type: ignore[method-assign]

    assert claude.onboard(AgentName.CLAUDE_CODE) == 0
    assert lock_was_free_while_asking == [True]


def test_onboard_holds_the_tick_lock_while_it_writes_and_tests(claude: Session) -> None:
    claude.answers = ["mcp__slack__send"]
    lock_was_free_during_the_run: list[bool] = []
    original_run = claude.agent.run

    def run(job):
        with tick_lock(claude.paths.lock_file) as acquired:
            lock_was_free_during_the_run.append(acquired)
        return original_run(job)

    claude.agent.run = run  # type: ignore[method-assign]

    assert claude.onboard(AgentName.CLAUDE_CODE) == 0
    assert lock_was_free_during_the_run == [False]


def test_onboard_releases_the_lock_when_it_is_done(claude: Session) -> None:
    claude.answers = ["mcp__slack__send"]
    assert claude.onboard(AgentName.CLAUDE_CODE) == 0

    with tick_lock(claude.paths.lock_file) as acquired:
        assert acquired


def test_onboard_starts_no_self_test_at_the_monthly_limit(claude: Session) -> None:
    claude.answers = ["mcp__slack__send"]
    spend = SpendLedger.load(claude.paths.spend_file)
    spend.record(Known(300.0), NOW - timedelta(hours=1))
    spend.save()

    assert claude.onboard(AgentName.CLAUDE_CODE) == 1

    assert "slack: not checked: monthly limit" in claude.printed()
    assert claude.agent.jobs == []
    assert SelfTestStore.load(claude.paths.selftest_file).get(AgentName.CLAUDE_CODE, SLACK) is None


def test_onboard_unavailable_agent_at_self_test_stores_no_record(claude: Session) -> None:
    claude.answers = ["mcp__slack__send"]
    claude.agent.run_error = AgentUnavailable("cannot start claude: Permission denied")

    assert claude.onboard(AgentName.CLAUDE_CODE) == 1

    assert "claude" in claude.printed()
    assert "Permission denied" in claude.printed()
    assert SelfTestStore.load(claude.paths.selftest_file).get(AgentName.CLAUDE_CODE, SLACK) is None


def test_onboard_stuck_process_keeps_the_agent_table_and_counts_unknown_cost(claude: Session) -> None:
    claude.answers = ["mcp__slack__send"]
    claude.agent.run_error = ProcessNotStopped("process 1 is still running after SIGKILL")

    assert claude.onboard(AgentName.CLAUDE_CODE) == 1

    assert "did not stop" in claude.printed()
    assert SpendLedger.load(claude.paths.spend_file).month(NOW, CHICAGO).unknown_runs == 1
    assert "claude-code" in tomllib.loads(machine_text(claude.paths))["agents"]
    assert SelfTestStore.load(claude.paths.selftest_file).get(AgentName.CLAUDE_CODE, SLACK) is None


def test_onboard_touches_no_other_agent_files(tmp_path: Path, tmp_home: Path) -> None:
    paths, _persona = make_factory(tmp_path, slack_agent=AgentName.DEVIN, onboarded=(AgentName.CLAUDE_CODE,))
    (tmp_home / ".claude").mkdir()
    (tmp_home / ".claude" / "CLAUDE.md").write_text("mine\n")
    (tmp_home / ".claude" / "settings.json").write_text("{}")
    snapshot = {path: path.read_bytes() for path in tmp_home.rglob("*") if path.is_file()}
    session = Session(paths, FakeAgent(AgentName.DEVIN))

    assert session.onboard(AgentName.DEVIN) == 0

    assert {path: path.read_bytes() for path in tmp_home.rglob("*") if path.is_file()} == snapshot
    agents = tomllib.loads(machine_text(paths))["agents"]
    assert set(agents) == {"claude-code", "devin"}
    assert agents["claude-code"] == {"model": "sonnet", "max_turns": 40, "timeout_minutes": 15}


def test_onboard_reports_a_config_that_does_not_load(tmp_path: Path, tmp_home: Path) -> None:
    paths = FactoryPaths(tmp_path / "factory")
    session = Session(paths, FakeAgent())

    assert session.onboard(AgentName.CLAUDE_CODE) == 1
    assert "machine.toml" in session.printed()


def test_persona_installed_claude(tmp_path: Path, tmp_home: Path) -> None:
    persona = tmp_path / "persona-root"
    assert persona_installed(AgentName.CLAUDE_CODE, persona) is not None  # no CLAUDE.md yet

    install_claude_persona(tmp_home, persona)
    assert persona_installed(AgentName.CLAUDE_CODE, persona) is None


def test_persona_installed_claude_names_the_missing_import(tmp_path: Path, tmp_home: Path) -> None:
    persona = tmp_path / "persona-root"
    install_claude_persona(tmp_home, persona, files=("persona/beliefs.md",))

    problem = persona_installed(AgentName.CLAUDE_CODE, persona)

    assert problem is not None
    assert f"@{persona}/persona/voice.md" in problem
    assert "beliefs.md" not in problem


def test_persona_installed_claude_ignores_an_import_inside_other_text(tmp_path: Path, tmp_home: Path) -> None:
    persona = tmp_path / "persona-root"
    install_claude_persona(tmp_home, persona)
    claude_md = tmp_home / ".claude" / "CLAUDE.md"
    claude_md.write_text(claude_md.read_text().replace("@", "see @"))

    assert persona_installed(AgentName.CLAUDE_CODE, persona) is not None


def test_persona_installed_claude_unreadable_file_is_not_a_problem_but_an_error(tmp_path: Path, tmp_home: Path) -> None:
    (tmp_home / ".claude").mkdir()
    (tmp_home / ".claude" / "CLAUDE.md").mkdir()

    with pytest.raises(AgentUnavailable, match="CLAUDE.md"):
        persona_installed(AgentName.CLAUDE_CODE, tmp_path)


def test_persona_installed_devin_from_rules_list(tmp_path: Path) -> None:
    run = ScriptedRun({"devin": finished(RULES_LIST)})

    assert persona_installed(AgentName.DEVIN, tmp_path, run) is None
    assert run.calls == [["devin", "rules", "list"]]


def test_persona_installed_devin_names_the_missing_rule(tmp_path: Path) -> None:
    run = ScriptedRun({"devin": finished("engineering-persona-beliefs  always-on\n")})

    problem = persona_installed(AgentName.DEVIN, tmp_path, run)

    assert problem is not None
    assert "engineering-persona-voice" in problem
    assert "engineering-persona-beliefs" not in problem


@pytest.mark.parametrize(
    "listed",
    [
        "engineering-persona-voice-draft",
        "old-engineering-persona-voice",
        "engineering-persona-voice_v2",
        "engineering-persona-voice2",
    ],
)
def test_persona_installed_devin_does_not_count_a_longer_rule_name(tmp_path: Path, listed: str) -> None:
    run = ScriptedRun({"devin": finished(f"engineering-persona-beliefs  always-on\n{listed}  always-on\n")})

    problem = persona_installed(AgentName.DEVIN, tmp_path, run)

    assert problem is not None
    assert "engineering-persona-voice" in problem


def test_persona_installed_devin_finds_a_rule_name_beside_other_text(tmp_path: Path) -> None:
    listing = (
        "* engineering-persona-beliefs (always-on)\nengineering-persona-voice-draft\n[engineering-persona-voice]\n"
    )

    assert persona_installed(AgentName.DEVIN, tmp_path, ScriptedRun({"devin": finished(listing)})) is None


def test_persona_installed_devin_cannot_list_rules(tmp_path: Path) -> None:
    with pytest.raises(AgentUnavailable, match="rules"):
        persona_installed(AgentName.DEVIN, tmp_path, ScriptedRun({"devin": finished("", returncode=2, stderr="boom")}))


def test_persona_installed_devin_through_the_fake_command(tmp_path: Path) -> None:
    env = install_fake(tmp_path, "devin", (FAKES_DIR / "devin").read_text())
    record_dir = tmp_path / "record"
    record_dir.mkdir()
    env["FAKE_RECORD_DIR"] = str(record_dir)
    env["FAKE_STDOUT"] = RULES_LIST

    assert persona_installed(AgentName.DEVIN, tmp_path, partial(run_contained, env=env)) is None
    assert (record_dir / "argv").read_text() == "rules\0list\0"


def test_cli_onboard_passes_the_agent_and_returns_its_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENGINEERING_FACTORY_HOME", str(tmp_path / "factory"))
    calls: list[tuple[AgentName, FactoryPaths]] = []

    def fake_onboard(name: AgentName, paths: FactoryPaths) -> int:
        calls.append((name, paths))
        return 7

    monkeypatch.setattr(cli, "onboard", fake_onboard)

    assert cli.main(["onboard", "devin"]) == 7
    assert calls == [(AgentName.DEVIN, FactoryPaths(tmp_path / "factory"))]


def test_cli_onboard_rejects_an_unknown_agent(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(["onboard", "gemini"])
    assert stopped.value.code == 2
    assert "claude-code" in capsys.readouterr().err
