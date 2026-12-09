import os
import plistlib
import shlex
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from pathlib import Path

from engineering_factory.agents.base import (
    AgentUnavailable,
    ProcessNotStopped,
    ProcessResult,
    RunFunction,
    run_contained,
)
from engineering_factory.paths import PRIVATE_FOLDER_MODE, FactoryPaths
from engineering_factory.tick import TICK_INTERVAL
from engineering_factory.types import CheckResult

TICK_LABEL = "engineering-factory.tick"
SERVE_LABEL = "engineering-factory.serve"
CRON_MARKER = "# engineering-factory tick"
SYSTEMD_UNIT = "engineering-factory-serve.service"
UNSUPPORTED = "scheduling is supported on macOS and Linux"
TICK_MINUTES = TICK_INTERVAL // timedelta(minutes=1)
COMMAND_TIMEOUT = timedelta(seconds=30)
NO_CRONTAB = "no crontab for"
LAUNCHCTL_SERVICE_NOT_FOUND = 113
LAUNCHCTL_BOOTOUT_NOT_LOADED = 3
SYSTEMD_ABSENT_STATES = frozenset({"disabled", "masked", "static", "not-found"})
SYSTEMD_NO_UNIT_FILE = "No such file"
CANNOT_RUN = (AgentUnavailable, ProcessNotStopped)

type Finding = tuple[CheckResult, str]


class ScheduleError(Exception):
    pass


class Scheduler(StrEnum):
    LAUNCHD = "launchd"
    CRON_AND_SYSTEMD = "cron and systemd"


def scheduler_for(platform: str) -> Scheduler:
    if platform == "darwin":
        return Scheduler.LAUNCHD
    if platform.startswith("linux"):
        return Scheduler.CRON_AND_SYSTEMD
    raise ScheduleError(UNSUPPORTED)


@dataclass(frozen=True)
class LaunchAgent:
    label: str
    subcommand: str
    settings: Mapping[str, object]

    def plist(self, executable: Path, paths: FactoryPaths) -> dict[str, object]:
        log = str(log_file(paths, self.label))
        return {
            "Label": self.label,
            "ProgramArguments": [str(executable), self.subcommand],
            "EnvironmentVariables": scheduled_environment(paths),
            "StandardOutPath": log,
            "StandardErrorPath": log,
            **self.settings,
        }

    def plist_path(self) -> Path:
        return Path.home() / "Library" / "LaunchAgents" / f"{self.label}.plist"

    def target(self) -> str:
        return f"{gui_domain()}/{self.label}"


LAUNCH_AGENTS = (
    LaunchAgent(TICK_LABEL, "tick", {"StartInterval": TICK_INTERVAL // timedelta(seconds=1)}),
    LaunchAgent(SERVE_LABEL, "serve", {"KeepAlive": True, "RunAtLoad": True}),
)


def scheduled_environment(paths: FactoryPaths) -> dict[str, str]:
    # launchd, cron and systemd start with a short PATH that misses where gh and the agents are usually installed.
    return {"ENGINEERING_FACTORY_HOME": str(paths.home), "PATH": os.environ.get("PATH", os.defpath)}


def gui_domain() -> str:
    return f"gui/{os.getuid()}"


def log_file(paths: FactoryPaths, label: str) -> Path:
    return paths.logs_dir / f"{label}.log"


def unit_path() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / SYSTEMD_UNIT


def install(
    executable: Path, paths: FactoryPaths, platform: str = sys.platform, run: RunFunction = run_contained
) -> list[str]:
    scheduler = scheduler_for(platform)
    paths.logs_dir.mkdir(mode=PRIVATE_FOLDER_MODE, parents=True, exist_ok=True)
    match scheduler:
        case Scheduler.LAUNCHD:
            return [install_launch_agent(agent, executable, paths, run) for agent in LAUNCH_AGENTS]
        case Scheduler.CRON_AND_SYSTEMD:
            return [install_cron_line(executable, paths, run), install_systemd_unit(executable, paths, run)]


def remove(platform: str = sys.platform, run: RunFunction = run_contained) -> list[str]:
    match scheduler_for(platform):
        case Scheduler.LAUNCHD:
            return [remove_launch_agent(agent, run) for agent in LAUNCH_AGENTS]
        case Scheduler.CRON_AND_SYSTEMD:
            return [remove_cron_line(run), remove_systemd_unit(run)]


def entries_present(platform: str = sys.platform, run: RunFunction = run_contained) -> Finding:
    try:
        scheduler = scheduler_for(platform)
    except ScheduleError as error:
        return CheckResult.COULD_NOT_CHECK, str(error)
    match scheduler:
        case Scheduler.LAUNCHD:
            return combine([launch_agent_loaded(agent, run) for agent in LAUNCH_AGENTS])
        case Scheduler.CRON_AND_SYSTEMD:
            return combine([cron_line_present(run), systemd_unit_enabled(run)])


def install_launch_agent(agent: LaunchAgent, executable: Path, paths: FactoryPaths, run: RunFunction) -> str:
    plist_path = agent.plist_path()
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_bytes(plistlib.dumps(agent.plist(executable, paths)))
    boot_out(agent, run)
    execute_checked(run, ["launchctl", "bootstrap", gui_domain(), str(plist_path)])
    return f"loaded {agent.label} from {plist_path}"


def boot_out(agent: LaunchAgent, run: RunFunction) -> None:
    argv = ["launchctl", "bootout", agent.target()]
    result = execute(run, argv)
    if result.returncode not in (0, LAUNCHCTL_BOOTOUT_NOT_LOADED):
        raise command_failure(argv, result)


def remove_launch_agent(agent: LaunchAgent, run: RunFunction) -> str:
    boot_out(agent, run)
    agent.plist_path().unlink(missing_ok=True)
    return f"removed {agent.label}"


def launch_agent_loaded(agent: LaunchAgent, run: RunFunction) -> Finding:
    argv = ["launchctl", "print", agent.target()]
    try:
        result = execute(run, argv)
    except ScheduleError as error:
        return CheckResult.COULD_NOT_CHECK, str(error)
    if result.returncode == 0:
        return CheckResult.PASS, ""
    if result.returncode == LAUNCHCTL_SERVICE_NOT_FOUND:
        return CheckResult.FAIL, f"{agent.label} is not loaded in launchd"
    return CheckResult.COULD_NOT_CHECK, str(command_failure(argv, result))


def install_cron_line(executable: Path, paths: FactoryPaths, run: RunFunction) -> str:
    environment = " ".join(f"{name}={shlex.quote(value)}" for name, value in scheduled_environment(paths).items())
    log = shlex.quote(str(log_file(paths, TICK_LABEL)))
    line = f"*/{TICK_MINUTES} * * * * {environment} {shlex.quote(str(executable))} tick >> {log} 2>&1 {CRON_MARKER}"
    write_crontab(run, [*lines_without_tick(read_crontab(run).splitlines()), line])
    return f"added the tick to the crontab, every {TICK_MINUTES} minutes"


def remove_cron_line(run: RunFunction) -> str:
    lines = read_crontab(run).splitlines()
    kept = lines_without_tick(lines)
    if len(kept) == len(lines):
        return "the crontab has no tick line"
    write_crontab(run, kept)
    return "removed the tick from the crontab"


def cron_line_present(run: RunFunction) -> Finding:
    try:
        table = read_crontab(run)
    except ScheduleError as error:
        return CheckResult.COULD_NOT_CHECK, str(error)
    lines = table.splitlines()
    if len(lines_without_tick(lines)) < len(lines):
        return CheckResult.PASS, ""
    return CheckResult.FAIL, "the crontab has no tick line"


def lines_without_tick(lines: list[str]) -> list[str]:
    return [line for line in lines if CRON_MARKER not in line]


def read_crontab(run: RunFunction) -> str:
    argv = ["crontab", "-l"]
    result = execute(run, argv)
    if result.returncode == 0:
        return result.stdout
    if NO_CRONTAB in result.stderr:
        return ""
    raise command_failure(argv, result)


def write_crontab(run: RunFunction, lines: list[str]) -> None:
    with tempfile.TemporaryDirectory() as folder:
        table = Path(folder) / "crontab"
        table.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        execute_checked(run, ["crontab", str(table)])


def install_systemd_unit(executable: Path, paths: FactoryPaths, run: RunFunction) -> str:
    log = log_file(paths, "engineering-factory.serve")
    unit = unit_path()
    unit.parent.mkdir(parents=True, exist_ok=True)
    environment = "".join(
        f"Environment={shlex.quote(f'{name}={value}')}\n" for name, value in scheduled_environment(paths).items()
    )
    unit.write_text(
        "[Unit]\n"
        "Description=engineering-factory status page\n"
        "\n"
        "[Service]\n"
        f"{environment}"
        f"ExecStart={shlex.quote(str(executable))} serve\n"
        "Restart=always\n"
        f"StandardOutput=append:{log}\n"
        f"StandardError=append:{log}\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    execute_checked(run, ["systemctl", "--user", "daemon-reload"])
    execute_checked(run, ["systemctl", "--user", "enable", "--now", SYSTEMD_UNIT])
    execute_checked(run, ["systemctl", "--user", "restart", SYSTEMD_UNIT])
    return f"started the page server as {SYSTEMD_UNIT}"


def remove_systemd_unit(run: RunFunction) -> str:
    unit = unit_path()
    if not unit.exists():
        return f"{SYSTEMD_UNIT} is not installed"
    execute_checked(run, ["systemctl", "--user", "disable", "--now", SYSTEMD_UNIT])
    unit.unlink()
    execute_checked(run, ["systemctl", "--user", "daemon-reload"])
    return f"removed {SYSTEMD_UNIT}"


def systemd_unit_enabled(run: RunFunction) -> Finding:
    argv = ["systemctl", "--user", "is-enabled", SYSTEMD_UNIT]
    try:
        result = execute(run, argv)
    except ScheduleError as error:
        return CheckResult.COULD_NOT_CHECK, str(error)
    state = result.stdout.strip()
    if result.returncode == 0 and state == "enabled":
        return CheckResult.PASS, ""
    if state in SYSTEMD_ABSENT_STATES or SYSTEMD_NO_UNIT_FILE in result.stderr:
        return CheckResult.FAIL, f"{SYSTEMD_UNIT} is not enabled in systemd"
    return CheckResult.COULD_NOT_CHECK, str(command_failure(argv, result))


def combine(findings: list[Finding]) -> Finding:
    problems = [(result, detail) for result, detail in findings if result is not CheckResult.PASS]
    if not problems:
        return CheckResult.PASS, ""
    worst = (
        CheckResult.FAIL if any(result is CheckResult.FAIL for result, _ in problems) else CheckResult.COULD_NOT_CHECK
    )
    return worst, "; ".join(dict.fromkeys(detail for _, detail in problems))


def execute(run: RunFunction, argv: list[str]) -> ProcessResult:
    try:
        result = run(argv, Path.home(), COMMAND_TIMEOUT)
    except CANNOT_RUN as error:
        raise ScheduleError(f"{shlex.join(argv)}: {error}") from error
    if result.timed_out:
        raise ScheduleError(f"{shlex.join(argv)} did not finish within {COMMAND_TIMEOUT.seconds} seconds")
    return result


def execute_checked(run: RunFunction, argv: list[str]) -> ProcessResult:
    result = execute(run, argv)
    if result.returncode != 0:
        raise command_failure(argv, result)
    return result


def command_failure(argv: list[str], result: ProcessResult) -> ScheduleError:
    lines = result.stderr.strip().splitlines()
    reason = lines[0].strip() if lines else f"exit code {result.returncode}"
    return ScheduleError(f"{shlex.join(argv)} failed: {reason}")
