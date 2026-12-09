import socket
import threading
from functools import partial
from pathlib import Path

import pytest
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
from engineering_factory.agents.base import AgentUnavailable, ProcessNotStopped, ProcessResult
from engineering_factory.config import load_config
from engineering_factory.doctor import Check, fetch_status, run_doctor
from engineering_factory.page.server import make_server
from engineering_factory.paths import FactoryPaths
from engineering_factory.schedule import CRON_MARKER
from engineering_factory.selftest import SelfTestRecord, SelfTestStore, fingerprint
from engineering_factory.sources import load_sources
from engineering_factory.types import AgentName, CheckResult, SourceName

SLACK = SourceName("slack")
PORT = 8765
PASS, FAIL, UNKNOWN = CheckResult.PASS, CheckResult.FAIL, CheckResult.COULD_NOT_CHECK
GH_AUTH = ["gh", "auth", "status", "--hostname", "github.com"]
CRONTAB_LIST = ["crontab", "-l"]
IS_ENABLED = ["systemctl", "--user", "is-enabled", "engineering-factory-serve.service"]


class Machine:
    def __init__(self, tmp_path: Path, home: Path, **options: object) -> None:
        self.paths, self.persona = make_factory(tmp_path, **options)  # type: ignore[arg-type]
        self.agent = FakeAgent()
        self.run = ScriptedRun(
            {
                "gh": finished("Logged in"),
                "devin": finished(RULES_LIST),
                "crontab": finished(f"*/15 * * * * run tick {CRON_MARKER}\n"),
                "systemctl": finished("enabled\n"),
            }
        )
        self.statuses: list[int | Exception] = [200]
        self.ports: list[int] = []
        install_claude_persona(home, self.persona)

    def verify_slack(self, passed: bool = True, detail: str = "") -> None:
        cfg = load_config(self.paths.machine_toml, load_sources())
        proved = fingerprint(self.agent, cfg.agents[self.agent.name], cfg.sources[SLACK])
        store = SelfTestStore.load(self.paths.selftest_file)
        store.put(SelfTestRecord(self.agent.name, SLACK, proved, passed, detail, NOW))
        store.save()

    def http_get(self, port: int) -> int:
        self.ports.append(port)
        answer = self.statuses[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def doctor(self) -> dict[str, Check]:
        checks = run_doctor(self.paths, self.run, self.http_get, lambda _cfg: self.agent, "linux")
        names = [check.name for check in checks]
        assert len(names) == len(set(names))
        return {check.name: check for check in checks}


@pytest.fixture
def machine(tmp_path: Path, tmp_home: Path) -> Machine:
    machine = Machine(tmp_path, tmp_home)
    machine.verify_slack()
    return machine


def results(checks: dict[str, Check]) -> dict[str, CheckResult]:
    return {name: check.result for name, check in checks.items()}


def test_doctor_all_pass(machine: Machine) -> None:
    checks = machine.doctor()

    assert results(checks) == {
        "config": PASS,
        "persona": PASS,
        "claude-code persona": PASS,
        "claude-code self-test slack": PASS,
        "github auth": PASS,
        "page": PASS,
        "scheduler": PASS,
    }
    assert machine.run.calls == [GH_AUTH, CRONTAB_LIST, IS_ENABLED]
    assert machine.ports == [PORT]
    assert machine.agent.jobs == []


def test_doctor_config_that_does_not_load_makes_the_rest_could_not_check(tmp_path: Path, tmp_home: Path) -> None:
    machine = Machine(tmp_path, tmp_home)
    machine.paths.machine_toml.write_text("monthly_usd = 0\n")

    checks = machine.doctor()

    assert checks["config"].result is FAIL
    assert "monthly_usd" in checks["config"].detail or "missing" in checks["config"].detail
    others = [check for name, check in checks.items() if name not in ("config", "scheduler")]
    assert others and all(check.result is UNKNOWN for check in others)
    assert all(check.detail == "config did not load" for check in others)
    assert checks["scheduler"].result is PASS
    assert machine.run.calls == [CRONTAB_LIST, IS_ENABLED]
    assert machine.ports == []


def test_doctor_missing_machine_file_is_a_config_failure(tmp_path: Path, tmp_home: Path) -> None:
    machine = Machine(tmp_path, tmp_home)
    machine.paths.machine_toml.unlink()

    assert machine.doctor()["config"].result is FAIL


def test_doctor_source_with_an_agent_that_is_not_onboarded_fails_the_config(tmp_path: Path, tmp_home: Path) -> None:
    machine = Machine(tmp_path, tmp_home, onboarded=())

    checks = machine.doctor()

    assert checks["config"].result is FAIL
    assert "not onboarded" in checks["config"].detail
    assert checks["persona"].result is PASS
    assert "claude-code persona" not in checks
    assert checks["github auth"].result is PASS


def test_doctor_missing_persona_files_fail(machine: Machine) -> None:
    (machine.persona / "persona" / "voice.md").unlink()

    checks = machine.doctor()

    assert checks["persona"].result is FAIL
    assert "voice.md" in checks["persona"].detail


def test_doctor_agent_persona_not_installed_fails(machine: Machine, tmp_home: Path) -> None:
    (tmp_home / ".claude" / "CLAUDE.md").write_text("nothing here\n")

    checks = machine.doctor()

    assert checks["claude-code persona"].result is FAIL
    assert "CLAUDE.md" in checks["claude-code persona"].detail


def test_doctor_devin_persona_command_that_cannot_run_is_could_not_check(tmp_path: Path, tmp_home: Path) -> None:
    machine = Machine(tmp_path, tmp_home, onboarded=(AgentName.DEVIN,), slack_agent=AgentName.DEVIN)
    machine.agent = FakeAgent(AgentName.DEVIN)
    machine.verify_slack()
    machine.run.answers["devin"] = AgentUnavailable("cannot start devin: No such file or directory")

    checks = machine.doctor()

    assert checks["devin persona"].result is UNKNOWN
    assert "No such file or directory" in checks["devin persona"].detail
    assert checks["devin self-test slack"].result is PASS


def test_doctor_unverified_source_fails(tmp_path: Path, tmp_home: Path) -> None:
    machine = Machine(tmp_path, tmp_home)

    check = machine.doctor()["claude-code self-test slack"]

    assert check.result is FAIL
    assert "engineering-factory onboard claude-code" in check.detail
    assert machine.agent.jobs == []


def test_doctor_failed_self_test_record_fails_with_its_detail(tmp_path: Path, tmp_home: Path) -> None:
    machine = Machine(tmp_path, tmp_home)
    machine.verify_slack(passed=False, detail="the agent created canary.txt, so it can write")

    check = machine.doctor()["claude-code self-test slack"]

    assert check.result is FAIL
    assert check.detail == (
        "failed: the agent created canary.txt, so it can write; run engineering-factory onboard claude-code"
    )


def test_doctor_changed_settings_fail_the_self_test(machine: Machine) -> None:
    machine.agent.fingerprint_inputs = lambda: b"other settings"  # type: ignore[method-assign]

    assert machine.doctor()["claude-code self-test slack"].result is FAIL


def test_doctor_source_without_a_probe_tool_fails_the_self_test(tmp_path: Path, tmp_home: Path) -> None:
    machine = Machine(tmp_path, tmp_home, probe_tool=None)

    assert machine.doctor()["claude-code self-test slack"].result is FAIL


@pytest.mark.parametrize("error", [AgentUnavailable("cannot start claude: gone"), ProcessNotStopped("stuck")])
def test_doctor_agent_that_cannot_answer_is_could_not_check(machine: Machine, error: Exception) -> None:
    machine.agent.version_error = error

    check = machine.doctor()["claude-code self-test slack"]

    assert check.result is UNKNOWN
    assert str(error) in check.detail


def test_doctor_agent_with_no_adapter_is_could_not_check(machine: Machine) -> None:
    def no_adapter(_cfg: object) -> FakeAgent:
        raise AgentUnavailable("no adapter registered for agent claude-code")

    checks = {
        check.name: check
        for check in run_doctor(machine.paths, machine.run, machine.http_get, no_adapter, "linux")  # type: ignore[arg-type]
    }

    assert checks["claude-code self-test slack"].result is UNKNOWN
    assert "no adapter" in checks["claude-code self-test slack"].detail


def test_doctor_unreadable_self_test_state_is_could_not_check(machine: Machine) -> None:
    machine.paths.selftest_file.write_text("{ not json")

    check = machine.doctor()["claude-code self-test slack"]

    assert check.result is UNKNOWN
    assert "selftest.json" in check.detail


def test_doctor_gh_missing_is_could_not_check(machine: Machine) -> None:
    machine.run.answers["gh"] = AgentUnavailable("cannot start gh: No such file or directory")

    check = machine.doctor()["github auth"]

    assert check.result is UNKNOWN
    assert "gh" in check.detail


@pytest.mark.parametrize(
    "answer",
    [ProcessNotStopped("stuck"), ProcessResult(None, "", "", timed_out=True)],
    ids=["not-stopped", "timeout"],
)
def test_doctor_gh_that_cannot_finish_is_could_not_check(machine: Machine, answer: Exception | ProcessResult) -> None:
    machine.run.answers["gh"] = answer

    assert machine.doctor()["github auth"].result is UNKNOWN


def test_doctor_gh_not_logged_in_fails(machine: Machine) -> None:
    machine.run.answers["gh"] = finished("", returncode=1, stderr="You are not logged in to github.com")

    check = machine.doctor()["github auth"]

    assert check.result is FAIL
    assert "not logged in" in check.detail


def test_doctor_has_no_github_check_when_the_source_is_not_configured(machine: Machine) -> None:
    text = machine.paths.machine_toml.read_text()
    start = text.index("[sources.github]")
    end = text.index("# Slack is read")
    machine.paths.machine_toml.write_text(text[:start] + text[end:])

    checks = machine.doctor()

    assert "github auth" not in checks
    assert machine.run.calls == [CRONTAB_LIST, IS_ENABLED]


def test_doctor_checks_the_configured_github_host(machine: Machine) -> None:
    text = machine.paths.machine_toml.read_text().replace('host = "github.com"', 'host = "git.example.test"')
    machine.paths.machine_toml.write_text(text)

    machine.doctor()

    assert machine.run.calls[0] == ["gh", "auth", "status", "--hostname", "git.example.test"]


@pytest.mark.parametrize(
    "answer", [ConnectionRefusedError(), TimeoutError(), ConnectionResetError()], ids=["refused", "timeout", "reset"]
)
def test_doctor_page_not_answering_fails(machine: Machine, answer: Exception) -> None:
    machine.statuses = [answer]

    check = machine.doctor()["page"]

    assert check.result is FAIL
    assert check.detail == f"page not answering on 127.0.0.1:{PORT}"


@pytest.mark.parametrize("status", [404, 421, 500])
def test_doctor_page_with_another_status_fails_naming_it(machine: Machine, status: int) -> None:
    machine.statuses = [status]

    check = machine.doctor()["page"]

    assert check.result is FAIL
    assert str(status) in check.detail


def test_doctor_scheduler_missing_fails_naming_the_entry(machine: Machine) -> None:
    machine.run.answers["crontab"] = finished("0 * * * * /usr/bin/true\n")

    check = machine.doctor()["scheduler"]

    assert check.result is FAIL
    assert "crontab" in check.detail


def test_doctor_scheduler_that_cannot_be_asked_is_could_not_check(machine: Machine) -> None:
    machine.run.answers["systemctl"] = AgentUnavailable("cannot start systemctl: No such file or directory")

    check = machine.doctor()["scheduler"]

    assert check.result is UNKNOWN
    assert "systemctl" in check.detail


def test_doctor_scheduler_on_an_unsupported_platform_is_could_not_check(machine: Machine) -> None:
    checks = run_doctor(machine.paths, machine.run, machine.http_get, lambda _cfg: machine.agent, "win32")

    scheduler = next(check for check in checks if check.name == "scheduler")
    assert scheduler.result is UNKNOWN
    assert scheduler.detail == "scheduling is supported on macOS and Linux"


def test_doctor_scheduler_on_macos_asks_launchctl(machine: Machine) -> None:
    machine.run.answers["launchctl"] = finished("service = engineering-factory")

    checks = run_doctor(machine.paths, machine.run, machine.http_get, lambda _cfg: machine.agent, "darwin")

    assert next(check for check in checks if check.name == "scheduler").result is PASS
    assert [call[:2] for call in machine.run.calls if call[0] == "launchctl"] == [["launchctl", "print"]] * 2


def test_fetch_status_asks_the_running_page_server_with_its_own_host(tmp_path: Path) -> None:
    paths, _persona = make_factory(tmp_path)
    server = make_server(paths, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status = fetch_status(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert status == 200


def test_fetch_status_raises_when_nothing_listens() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    with pytest.raises(ConnectionRefusedError):
        fetch_status(port)


def test_check_line_reads_plainly() -> None:
    assert Check("config", PASS, "").line() == "pass config"
    assert Check("gh", UNKNOWN, "gh is missing").line() == "could not check gh: gh is missing"
    assert Check("page", FAIL, "page not answering").line() == "fail page: page not answering"


def test_cli_doctor_exit_code(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("ENGINEERING_FACTORY_HOME", "/nowhere")
    scripted = {
        "all pass": ([Check("a", PASS, ""), Check("b", PASS, "")], 0),
        "a fail": ([Check("a", PASS, ""), Check("b", FAIL, "bad")], 1),
        "could not check": ([Check("a", PASS, ""), Check("b", UNKNOWN, "no gh")], 1),
        "no checks": ([], 0),
    }
    for checks, code in scripted.values():
        monkeypatch.setattr(cli, "run_doctor", lambda _paths, checks=checks: checks)
        assert cli.main(["doctor"]) == code

    monkeypatch.setattr(cli, "run_doctor", lambda _paths: scripted["a fail"][0])
    cli.main(["doctor"])
    assert capsys.readouterr().out.splitlines()[-2:] == ["pass a", "fail b: bad"]


def test_cli_doctor_runs_for_real_without_a_machine_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ENGINEERING_FACTORY_HOME", str(tmp_path / "factory"))
    monkeypatch.setattr(cli, "run_doctor", partial(run_doctor, platform="win32"))

    assert cli.main(["doctor"]) == 1

    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("fail config")
    assert all(line.startswith("could not check") for line in lines[1:])
    assert lines[-1].startswith("could not check scheduler")
    assert not FactoryPaths(tmp_path / "factory").machine_toml.exists()
