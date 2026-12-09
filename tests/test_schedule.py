import os
import plistlib
import shlex
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import pytest
from onboarding_support import finished

from engineering_factory import cli
from engineering_factory.agents.base import AgentUnavailable, ProcessResult
from engineering_factory.paths import FactoryPaths
from engineering_factory.schedule import (
    CRON_MARKER,
    SERVE_LABEL,
    TICK_LABEL,
    ScheduleError,
    entries_present,
    install,
    lines_without_tick,
    remove,
)
from engineering_factory.tick import TICK_INTERVAL
from engineering_factory.types import CheckResult

EXE = Path("/opt/tools/bin/engineering-factory")
SEARCH_PATH = "/opt/tools/bin:/opt/my tools/bin:/usr/bin:/bin"
TICK_MINUTES = TICK_INTERVAL // timedelta(minutes=1)
UNIT = "engineering-factory-serve.service"
OTHER_CRON_LINES = ["MAILTO=me", "0 * * * * /usr/bin/true"]
UID = os.getuid()
NO_CRONTAB = finished(stderr="no crontab for someone\n", returncode=1)
PASS, FAIL, UNKNOWN = CheckResult.PASS, CheckResult.FAIL, CheckResult.COULD_NOT_CHECK


@dataclass
class FakeSystem:
    """Stands in for launchctl, crontab and systemctl. It keeps the crontab it was given and records every call."""

    crontab: str | None = None
    answers: dict[str, ProcessResult | Exception] = field(default_factory=dict)
    calls: list[list[str]] = field(default_factory=list)

    def __call__(self, argv: Sequence[str], cwd: Path, timeout: timedelta) -> ProcessResult:
        command = list(argv)
        self.calls.append(command)
        for prefix, answer in self.answers.items():
            if " ".join(command).startswith(prefix):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        if command[0] == "crontab":
            return self.run_crontab(command)
        return finished()

    def run_crontab(self, command: list[str]) -> ProcessResult:
        if command[1:] == ["-l"]:
            return NO_CRONTAB if self.crontab is None else finished(self.crontab)
        self.crontab = Path(command[1]).read_text()
        return finished()

    def cron_lines(self) -> list[str]:
        assert self.crontab is not None
        return self.crontab.splitlines()


@pytest.fixture(autouse=True)
def search_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", SEARCH_PATH)


@pytest.fixture
def system(tmp_home: Path) -> FakeSystem:
    return FakeSystem()


@pytest.fixture
def paths(tmp_path: Path, tmp_home: Path) -> FactoryPaths:
    return FactoryPaths(tmp_path / "factory home")


def launch_agent(home: Path, label: str) -> Path:
    return home / "Library" / "LaunchAgents" / f"{label}.plist"


def load_plist(home: Path, label: str) -> dict[str, object]:
    return plistlib.loads(launch_agent(home, label).read_bytes())


def unit_file(home: Path) -> Path:
    return home / ".config" / "systemd" / "user" / UNIT


def marker_lines(system: FakeSystem) -> list[str]:
    return [line for line in system.cron_lines() if CRON_MARKER in line]


def test_macos_writes_two_plists(tmp_home: Path, paths: FactoryPaths, system: FakeSystem) -> None:
    install(EXE, paths, "darwin", system)

    tick = load_plist(tmp_home, TICK_LABEL)
    assert tick == {
        "Label": TICK_LABEL,
        "ProgramArguments": [str(EXE), "tick"],
        "StartInterval": TICK_INTERVAL // timedelta(seconds=1),
        "EnvironmentVariables": {"ENGINEERING_FACTORY_HOME": str(paths.home), "PATH": SEARCH_PATH},
        "StandardOutPath": str(paths.home / "logs" / f"{TICK_LABEL}.log"),
        "StandardErrorPath": str(paths.home / "logs" / f"{TICK_LABEL}.log"),
    }
    assert (paths.home / "logs").is_dir()


def test_macos_server_keepalive(tmp_home: Path, paths: FactoryPaths, system: FakeSystem) -> None:
    install(EXE, paths, "darwin", system)

    serve = load_plist(tmp_home, SERVE_LABEL)
    assert serve == {
        "Label": SERVE_LABEL,
        "ProgramArguments": [str(EXE), "serve"],
        "KeepAlive": True,
        "RunAtLoad": True,
        "EnvironmentVariables": {"ENGINEERING_FACTORY_HOME": str(paths.home), "PATH": SEARCH_PATH},
        "StandardOutPath": str(paths.home / "logs" / f"{SERVE_LABEL}.log"),
        "StandardErrorPath": str(paths.home / "logs" / f"{SERVE_LABEL}.log"),
    }


def test_macos_loads_each_entry_after_a_bootout_of_the_old_one(
    tmp_home: Path, paths: FactoryPaths, system: FakeSystem
) -> None:
    lines = install(EXE, paths, "darwin", system)

    assert system.calls == [
        ["launchctl", "bootout", f"gui/{UID}/{TICK_LABEL}"],
        ["launchctl", "bootstrap", f"gui/{UID}", str(launch_agent(tmp_home, TICK_LABEL))],
        ["launchctl", "bootout", f"gui/{UID}/{SERVE_LABEL}"],
        ["launchctl", "bootstrap", f"gui/{UID}", str(launch_agent(tmp_home, SERVE_LABEL))],
    ]
    assert len(lines) == 2
    assert TICK_LABEL in lines[0] and SERVE_LABEL in lines[1]


def test_macos_install_twice_is_idempotent(tmp_home: Path, paths: FactoryPaths, system: FakeSystem) -> None:
    first = install(EXE, paths, "darwin", system)
    before = {label: load_plist(tmp_home, label) for label in (TICK_LABEL, SERVE_LABEL)}

    second = install(EXE, paths, "darwin", system)

    assert second == first
    assert {label: load_plist(tmp_home, label) for label in (TICK_LABEL, SERVE_LABEL)} == before
    assert len(list(launch_agent(tmp_home, TICK_LABEL).parent.iterdir())) == 2


def test_macos_bootout_of_an_entry_that_is_not_loaded_is_ignored(
    tmp_home: Path, paths: FactoryPaths, system: FakeSystem
) -> None:
    system.answers["launchctl bootout"] = finished(stderr="Boot-out failed: 3: No such process", returncode=3)

    install(EXE, paths, "darwin", system)

    assert launch_agent(tmp_home, SERVE_LABEL).exists()


def test_macos_bootout_that_fails_for_another_reason_fails_the_install(paths: FactoryPaths, system: FakeSystem) -> None:
    system.answers["launchctl bootout"] = finished(stderr="Boot-out failed: 5: Input/output error\n", returncode=5)

    with pytest.raises(ScheduleError, match=r"launchctl bootout.*Boot-out failed: 5"):
        install(EXE, paths, "darwin", system)


def test_macos_bootstrap_failure_names_the_command_and_the_first_stderr_line(
    paths: FactoryPaths, system: FakeSystem
) -> None:
    system.answers["launchctl bootstrap"] = finished(stderr="Bootstrap failed: 5\nsecond line\n", returncode=5)

    with pytest.raises(ScheduleError) as error:
        install(EXE, paths, "darwin", system)

    assert "launchctl bootstrap" in str(error.value)
    assert "Bootstrap failed: 5" in str(error.value)
    assert "second line" not in str(error.value)


def test_macos_launchctl_that_cannot_start_fails_the_install(paths: FactoryPaths, system: FakeSystem) -> None:
    system.answers["launchctl"] = AgentUnavailable("cannot start launchctl: No such file or directory")

    with pytest.raises(ScheduleError, match="cannot start launchctl"):
        install(EXE, paths, "darwin", system)


def test_linux_crontab_keeps_other_lines(paths: FactoryPaths, system: FakeSystem) -> None:
    system.crontab = "\n".join(OTHER_CRON_LINES) + "\n"

    install(EXE, paths, "linux", system)

    assert system.cron_lines()[:2] == OTHER_CRON_LINES
    assert system.cron_lines()[2:] == [
        f"*/{TICK_MINUTES} * * * * ENGINEERING_FACTORY_HOME={shlex.quote(str(paths.home))} "
        f"PATH={shlex.quote(SEARCH_PATH)} {EXE} tick "
        f">> {shlex.quote(str(paths.logs_dir / 'engineering-factory.tick.log'))} 2>&1 {CRON_MARKER}"
    ]


def test_linux_crontab_line_quotes_every_value(paths: FactoryPaths, system: FakeSystem) -> None:
    spaced = Path("/opt/my tools/engineering-factory")

    install(spaced, paths, "linux", system)

    [line] = marker_lines(system)
    assert shlex.split(line) == [
        f"*/{TICK_MINUTES}",
        "*",
        "*",
        "*",
        "*",
        f"ENGINEERING_FACTORY_HOME={paths.home}",
        f"PATH={SEARCH_PATH}",
        str(spaced),
        "tick",
        ">>",
        str(paths.logs_dir / "engineering-factory.tick.log"),
        "2>&1",
        "#",
        "engineering-factory",
        "tick",
    ]


def test_linux_crontab_log_path_with_a_space_is_quoted(tmp_path: Path, system: FakeSystem) -> None:
    spaced_paths = FactoryPaths(tmp_path / "my factory")

    install(EXE, spaced_paths, "linux", system)

    [line] = marker_lines(system)
    assert f">> {shlex.quote(str(spaced_paths.logs_dir / 'engineering-factory.tick.log'))} 2>&1 " in line
    assert lines_without_tick(system.cron_lines()) == []


def test_linux_crontab_one_marker_line_after_two_installs(paths: FactoryPaths, system: FakeSystem) -> None:
    system.crontab = "\n".join(OTHER_CRON_LINES) + "\n"

    install(EXE, paths, "linux", system)
    install(Path("/elsewhere/engineering-factory"), paths, "linux", system)

    assert len(marker_lines(system)) == 1
    assert "/elsewhere/engineering-factory" in marker_lines(system)[0]
    assert system.cron_lines()[:2] == OTHER_CRON_LINES


def test_linux_with_no_crontab_yet_starts_from_an_empty_table(paths: FactoryPaths, system: FakeSystem) -> None:
    assert system.crontab is None

    install(EXE, paths, "linux", system)

    assert len(system.cron_lines()) == 1


def test_linux_crontab_listing_that_fails_for_another_reason_stops_the_install(
    paths: FactoryPaths, system: FakeSystem
) -> None:
    system.answers["crontab -l"] = finished(stderr="crontab: permission denied\n", returncode=1)

    with pytest.raises(ScheduleError, match=r"crontab -l.*permission denied"):
        install(EXE, paths, "linux", system)

    assert system.crontab is None
    assert not unit_file(Path.home()).exists()


def test_linux_crontab_that_cannot_be_installed_fails_the_install(paths: FactoryPaths, system: FakeSystem) -> None:
    system.answers["crontab /"] = finished(stderr="crontab: bad minute\nmore\n", returncode=1)

    with pytest.raises(ScheduleError, match=r"crontab.*bad minute"):
        install(EXE, paths, "linux", system)


def test_linux_systemd_unit(tmp_home: Path, paths: FactoryPaths, system: FakeSystem) -> None:
    install(EXE, paths, "linux", system)

    log = paths.home / "logs" / "engineering-factory.serve.log"
    assert unit_file(tmp_home).read_text().splitlines() == [
        "[Unit]",
        "Description=engineering-factory status page",
        "",
        "[Service]",
        f"Environment={shlex.quote(f'ENGINEERING_FACTORY_HOME={paths.home}')}",
        f"Environment={shlex.quote(f'PATH={SEARCH_PATH}')}",
        f"ExecStart={EXE} serve",
        "Restart=always",
        f"StandardOutput=append:{log}",
        f"StandardError=append:{log}",
        "",
        "[Install]",
        "WantedBy=default.target",
    ]
    assert system.calls[-3:] == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", UNIT],
        ["systemctl", "--user", "restart", UNIT],
    ]
    assert (paths.home / "logs").is_dir()


def test_linux_systemctl_failure_fails_the_install(paths: FactoryPaths, system: FakeSystem) -> None:
    system.answers["systemctl --user enable"] = finished(stderr="Failed to connect to bus\n", returncode=1)

    with pytest.raises(ScheduleError, match=r"systemctl --user enable.*Failed to connect to bus"):
        install(EXE, paths, "linux", system)


def test_linux_systemctl_that_cannot_start_fails_the_install(paths: FactoryPaths, system: FakeSystem) -> None:
    system.answers["systemctl"] = AgentUnavailable("cannot start systemctl: No such file or directory")

    with pytest.raises(ScheduleError, match="cannot start systemctl"):
        install(EXE, paths, "linux", system)


def test_install_on_another_platform_says_what_is_supported(paths: FactoryPaths, system: FakeSystem) -> None:
    with pytest.raises(ScheduleError, match="scheduling is supported on macOS and Linux"):
        install(EXE, paths, "win32", system)

    assert system.calls == []


def test_remove_on_macos_takes_both_away(tmp_home: Path, paths: FactoryPaths, system: FakeSystem) -> None:
    install(EXE, paths, "darwin", system)
    system.calls.clear()

    lines = remove("darwin", system)

    assert not launch_agent(tmp_home, TICK_LABEL).exists()
    assert not launch_agent(tmp_home, SERVE_LABEL).exists()
    assert system.calls == [
        ["launchctl", "bootout", f"gui/{UID}/{TICK_LABEL}"],
        ["launchctl", "bootout", f"gui/{UID}/{SERVE_LABEL}"],
    ]
    assert len(lines) == 2


def test_remove_on_macos_fails_on_a_bootout_error_that_is_not_not_loaded(
    tmp_home: Path, paths: FactoryPaths, system: FakeSystem
) -> None:
    install(EXE, paths, "darwin", system)
    system.answers["launchctl bootout"] = finished(stderr="Boot-out failed: 5: Input/output error\n", returncode=5)

    with pytest.raises(ScheduleError, match=r"launchctl bootout.*Boot-out failed: 5"):
        remove("darwin", system)

    assert launch_agent(tmp_home, TICK_LABEL).exists()


def test_remove_on_macos_with_nothing_installed_succeeds(tmp_home: Path, system: FakeSystem) -> None:
    system.answers["launchctl bootout"] = finished(stderr="Boot-out failed: 3: No such process", returncode=3)

    remove("darwin", system)

    assert not launch_agent(tmp_home, TICK_LABEL).exists()


def test_remove_on_linux_takes_both_away(tmp_home: Path, paths: FactoryPaths, system: FakeSystem) -> None:
    system.crontab = "\n".join(OTHER_CRON_LINES) + "\n"
    install(EXE, paths, "linux", system)
    system.calls.clear()

    lines = remove("linux", system)

    assert system.cron_lines() == OTHER_CRON_LINES
    assert not unit_file(tmp_home).exists()
    assert ["systemctl", "--user", "disable", "--now", UNIT] in system.calls
    assert system.calls[-1] == ["systemctl", "--user", "daemon-reload"]
    assert len(lines) == 2


def test_remove_on_linux_with_nothing_installed_succeeds_and_leaves_the_crontab_alone(
    system: FakeSystem,
) -> None:
    system.crontab = "\n".join(OTHER_CRON_LINES) + "\n"

    lines = remove("linux", system)

    assert system.calls == [["crontab", "-l"]]
    assert system.cron_lines() == OTHER_CRON_LINES
    assert len(lines) == 2


def test_remove_on_linux_with_no_crontab_succeeds(system: FakeSystem) -> None:
    remove("linux", system)

    assert system.crontab is None


def test_remove_on_linux_systemctl_failure_fails_the_remove(paths: FactoryPaths, system: FakeSystem) -> None:
    install(EXE, paths, "linux", system)
    system.answers["systemctl --user disable"] = finished(stderr="Failed to disable\n", returncode=1)

    with pytest.raises(ScheduleError, match=r"systemctl --user disable.*Failed to disable"):
        remove("linux", system)


def test_remove_on_another_platform_says_what_is_supported(system: FakeSystem) -> None:
    with pytest.raises(ScheduleError, match="scheduling is supported on macOS and Linux"):
        remove("freebsd14", system)


def test_entries_present_on_macos_passes_when_both_are_loaded(system: FakeSystem) -> None:
    assert entries_present("darwin", system) == (PASS, "")
    assert system.calls == [
        ["launchctl", "print", f"gui/{UID}/{TICK_LABEL}"],
        ["launchctl", "print", f"gui/{UID}/{SERVE_LABEL}"],
    ]


def test_entries_present_on_macos_names_the_entry_that_is_not_loaded(system: FakeSystem) -> None:
    system.answers[f"launchctl print gui/{UID}/{SERVE_LABEL}"] = finished(
        stderr="Could not find service", returncode=113
    )

    result, detail = entries_present("darwin", system)

    assert result is FAIL
    assert SERVE_LABEL in detail
    assert TICK_LABEL not in detail


def test_entries_present_on_macos_without_a_gui_domain_is_could_not_check(system: FakeSystem) -> None:
    system.answers["launchctl print"] = finished(
        stderr="Bad request.\nCould not find domain for user gui: 502\n", returncode=112
    )

    result, detail = entries_present("darwin", system)

    assert result is UNKNOWN
    assert "Bad request." in detail
    assert "not loaded" not in detail


def test_entries_present_could_not_check_without_launchctl(system: FakeSystem) -> None:
    system.answers["launchctl"] = AgentUnavailable("cannot start launchctl: No such file or directory")

    result, detail = entries_present("darwin", system)

    assert result is UNKNOWN
    assert "launchctl" in detail


def test_entries_present_on_macos_launchctl_that_times_out_is_could_not_check(system: FakeSystem) -> None:
    system.answers["launchctl"] = ProcessResult(None, "", "", timed_out=True)

    assert entries_present("darwin", system)[0] is UNKNOWN


def test_entries_present_on_linux_passes_when_the_line_and_the_service_are_there(
    paths: FactoryPaths, system: FakeSystem
) -> None:
    install(EXE, paths, "linux", system)
    system.calls.clear()
    system.answers["systemctl"] = finished("enabled\n")

    assert entries_present("linux", system) == (PASS, "")
    assert system.calls == [["crontab", "-l"], ["systemctl", "--user", "is-enabled", UNIT]]


def test_entries_present_on_linux_fails_without_the_cron_line(system: FakeSystem) -> None:
    system.crontab = "\n".join(OTHER_CRON_LINES) + "\n"
    system.answers["systemctl"] = finished("enabled\n")

    result, detail = entries_present("linux", system)

    assert result is FAIL
    assert "crontab" in detail
    assert UNIT not in detail


def test_entries_present_on_linux_fails_when_there_is_no_crontab(system: FakeSystem) -> None:
    system.answers["systemctl"] = finished("enabled\n")

    assert entries_present("linux", system)[0] is FAIL


def test_entries_present_on_linux_fails_when_the_service_is_not_enabled(
    paths: FactoryPaths, system: FakeSystem
) -> None:
    install(EXE, paths, "linux", system)
    system.answers["systemctl"] = finished("disabled\n", returncode=1)

    result, detail = entries_present("linux", system)

    assert result is FAIL
    assert UNIT in detail
    assert "crontab" not in detail


@pytest.mark.parametrize(
    "answer",
    [
        finished("disabled\n", returncode=1),
        finished("masked\n", returncode=1),
        finished("static\n", returncode=0),
        finished("not-found\n", returncode=1),
        finished(stderr="Failed to get unit file state for x: No such file or directory\n", returncode=1),
    ],
    ids=["disabled", "masked", "static", "not-found", "no-unit-file"],
)
def test_entries_present_on_linux_names_a_service_that_is_known_not_to_be_enabled(
    paths: FactoryPaths, system: FakeSystem, answer: ProcessResult
) -> None:
    install(EXE, paths, "linux", system)
    system.answers["systemctl"] = answer

    result, detail = entries_present("linux", system)

    assert result is FAIL
    assert UNIT in detail


def test_entries_present_on_linux_without_a_user_bus_is_could_not_check(
    paths: FactoryPaths, system: FakeSystem
) -> None:
    install(EXE, paths, "linux", system)
    system.answers["systemctl"] = finished(stderr="Failed to connect to bus: No medium found\n", returncode=1)

    result, detail = entries_present("linux", system)

    assert result is UNKNOWN
    assert "Failed to connect to bus" in detail
    assert "not enabled" not in detail


def test_entries_present_on_linux_crontab_that_cannot_start_is_could_not_check(system: FakeSystem) -> None:
    system.answers["crontab"] = AgentUnavailable("cannot start crontab: No such file or directory")
    system.answers["systemctl"] = finished("enabled\n")

    result, detail = entries_present("linux", system)

    assert result is UNKNOWN
    assert "crontab" in detail


def test_entries_present_on_linux_crontab_that_fails_for_another_reason_is_could_not_check(
    system: FakeSystem,
) -> None:
    system.answers["crontab -l"] = finished(stderr="crontab: permission denied\n", returncode=1)
    system.answers["systemctl"] = finished("enabled\n")

    result, detail = entries_present("linux", system)

    assert result is UNKNOWN
    assert "permission denied" in detail


def test_entries_present_on_linux_systemctl_that_cannot_start_is_could_not_check(
    paths: FactoryPaths, system: FakeSystem
) -> None:
    install(EXE, paths, "linux", system)
    system.answers["systemctl"] = AgentUnavailable("cannot start systemctl: No such file or directory")

    assert entries_present("linux", system)[0] is UNKNOWN


def test_entries_present_on_another_platform_is_could_not_check(system: FakeSystem) -> None:
    assert entries_present("win32", system) == (UNKNOWN, "scheduling is supported on macOS and Linux")
    assert system.calls == []


def test_cli_schedule_install_uses_the_executable_on_the_path(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    seen: list[Path] = []

    def fake_install(executable: Path, paths: FactoryPaths) -> list[str]:
        seen.append(executable)
        assert paths.home == tmp_path / "factory"
        return ["did one", "did two"]

    monkeypatch.setenv("ENGINEERING_FACTORY_HOME", str(tmp_path / "factory"))
    monkeypatch.setattr(shutil, "which", lambda name: f"/somewhere/{name}")
    monkeypatch.setattr(cli, "install", fake_install)

    assert cli.main(["schedule", "install"]) == 0

    assert seen == [Path("/somewhere/engineering-factory")]
    assert capsys.readouterr().out.splitlines() == ["did one", "did two"]


def test_cli_schedule_install_without_the_executable_on_the_path_says_how_to_install(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(cli, "install", lambda *_args: pytest.fail("must not install"))

    assert cli.main(["schedule", "install"]) == 1

    assert "uv tool install ." in capsys.readouterr().err


def test_cli_schedule_commands_exit_1_with_the_schedule_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(*_args: object) -> list[str]:
        raise ScheduleError("launchctl bootstrap failed: nope")

    monkeypatch.setattr(shutil, "which", lambda name: f"/somewhere/{name}")
    monkeypatch.setattr(cli, "install", refuse)
    monkeypatch.setattr(cli, "remove", refuse)

    assert cli.main(["schedule", "install"]) == 1
    assert cli.main(["schedule", "remove"]) == 1

    assert capsys.readouterr().err.splitlines() == ["launchctl bootstrap failed: nope"] * 2


def test_cli_schedule_remove_prints_what_it_did(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "remove", lambda: ["took one away"])

    assert cli.main(["schedule", "remove"]) == 0

    assert capsys.readouterr().out.splitlines() == ["took one away"]


def test_cli_schedule_needs_install_or_remove() -> None:
    with pytest.raises(SystemExit):
        cli.main(["schedule"])
