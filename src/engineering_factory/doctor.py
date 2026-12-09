import http.client
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from http import HTTPStatus
from pathlib import Path

from engineering_factory import agents
from engineering_factory.agents.base import Agent, AgentUnavailable, ProcessNotStopped, RunFunction, run_contained
from engineering_factory.config import (
    AgentConfig,
    ConfigError,
    MachineConfig,
    SourceConfig,
    load_config,
    persona_problem,
)
from engineering_factory.onboard import persona_installed
from engineering_factory.page.server import LOOPBACK, PAGE_PATH
from engineering_factory.paths import FactoryPaths
from engineering_factory.report import one_line
from engineering_factory.schedule import entries_present
from engineering_factory.selftest import SelfTestAnswer, SelfTestStore, verification
from engineering_factory.sources import SourceError, load_sources
from engineering_factory.sources.github.source import DEFAULT_HOST
from engineering_factory.store import StateError
from engineering_factory.types import AgentName, CheckResult, SourceName

GITHUB = SourceName("github")
GH_TIMEOUT = timedelta(seconds=30)
PAGE_TIMEOUT_SECONDS = 5
CONFIG_NOT_LOADED = "config did not load"
CANNOT_RUN = (AgentUnavailable, ProcessNotStopped)
DEPENDS_ON_CONFIG = ("persona", "agents", "github auth", "page")

type PageGet = Callable[[int], int]


@dataclass(frozen=True)
class Check:
    name: str
    result: CheckResult
    detail: str

    def line(self) -> str:
        label = self.result.value.replace("_", " ")
        text = f"{label} {self.name}"
        return f"{text}: {self.detail}" if self.detail else text


def passed(name: str) -> Check:
    return Check(name, CheckResult.PASS, "")


def failed(name: str, detail: str) -> Check:
    return Check(name, CheckResult.FAIL, detail)


def could_not_check(name: str, detail: str) -> Check:
    return Check(name, CheckResult.COULD_NOT_CHECK, detail)


def fetch_status(port: int) -> int:
    connection = http.client.HTTPConnection(LOOPBACK, port, timeout=PAGE_TIMEOUT_SECONDS)
    try:
        connection.request("GET", PAGE_PATH, headers={"Host": f"{LOOPBACK}:{port}"})
        return connection.getresponse().status
    finally:
        connection.close()


def run_doctor(
    paths: FactoryPaths,
    run: RunFunction = run_contained,
    http_get: PageGet = fetch_status,
    agent_for: Callable[[AgentConfig], Agent] = agents.agent_for,
    platform: str = sys.platform,
) -> list[Check]:
    cfg, config_check = check_config(paths)
    if cfg is None:
        return [
            config_check,
            *(could_not_check(name, CONFIG_NOT_LOADED) for name in DEPENDS_ON_CONFIG),
            check_scheduler(platform, run),
        ]
    return [
        config_check,
        check_persona(cfg),
        *check_agents(cfg, paths, run, agent_for),
        *check_github(cfg, run),
        check_page(cfg.page_port, http_get),
        check_scheduler(platform, run),
    ]


def check_config(paths: FactoryPaths) -> tuple[MachineConfig | None, Check]:
    try:
        specs = load_sources()
        cfg = load_config(paths.machine_toml, specs, require_onboarded=False)
    except SourceError as error:
        return None, could_not_check("config", f"the sources did not load: {error}")
    except ConfigError as error:
        return None, failed("config", str(error))
    try:
        load_config(paths.machine_toml, specs)
    except ConfigError as error:
        return cfg, failed("config", str(error))
    return cfg, passed("config")


def check_persona(cfg: MachineConfig) -> Check:
    problem = persona_problem(cfg.persona_path)
    return passed("persona") if problem is None else failed("persona", problem)


def check_agents(
    cfg: MachineConfig, paths: FactoryPaths, run: RunFunction, agent_for: Callable[[AgentConfig], Agent]
) -> list[Check]:
    try:
        store = SelfTestStore.load(paths.selftest_file)
    except StateError as error:
        store = str(error)
    checks: list[Check] = []
    for name, agent_cfg in cfg.agents.items():
        checks.append(check_agent_persona(name, cfg.persona_path, run))
        sources = [source for source in cfg.sources.values() if source.agent is name]
        checks.extend(check_self_tests(agent_cfg, sources, store, agent_for))
    return checks


def check_agent_persona(name: AgentName, persona_path: Path, run: RunFunction) -> Check:
    check_name = f"{name} persona"
    try:
        problem = persona_installed(name, persona_path, run)
    except CANNOT_RUN as error:
        return could_not_check(check_name, one_line(str(error)))
    return passed(check_name) if problem is None else failed(check_name, problem)


def check_self_tests(
    agent_cfg: AgentConfig,
    sources: list[SourceConfig],
    store: SelfTestStore | str,
    agent_for: Callable[[AgentConfig], Agent],
) -> list[Check]:
    if isinstance(store, str):
        return [could_not_check(f"{agent_cfg.name} self-test {source.name}", store) for source in sources]
    try:
        agent = agent_for(agent_cfg)
    except CANNOT_RUN as error:
        return [could_not_check(f"{agent_cfg.name} self-test {source.name}", str(error)) for source in sources]
    return [check_self_test(agent, agent_cfg, source, store) for source in sources]


def check_self_test(agent: Agent, agent_cfg: AgentConfig, source: SourceConfig, store: SelfTestStore) -> Check:
    name = f"{agent.name} self-test {source.name}"
    try:
        stored = verification(store, agent, agent_cfg, source)
    except CANNOT_RUN as error:
        return could_not_check(name, one_line(str(error)))
    onboard_again = f"run engineering-factory onboard {agent.name}"
    match stored.answer:
        case SelfTestAnswer.PASSED:
            return passed(name)
        case SelfTestAnswer.FAILED:
            return failed(name, f"failed: {one_line(stored.detail)}; {onboard_again}")
        case SelfTestAnswer.NO_RECORD:
            return failed(name, f"not verified for the current settings; {onboard_again}")


def check_github(cfg: MachineConfig, run: RunFunction) -> list[Check]:
    source = cfg.sources.get(GITHUB)
    if source is None:
        return []
    host = str(source.options.get("host", DEFAULT_HOST))
    name = "github auth"
    try:
        result = run(["gh", "auth", "status", "--hostname", host], Path.cwd(), GH_TIMEOUT)
    except CANNOT_RUN as error:
        return [could_not_check(name, one_line(str(error)))]
    if result.timed_out:
        return [could_not_check(name, f"gh did not answer within {GH_TIMEOUT.seconds} seconds")]
    if result.returncode != 0:
        return [failed(name, one_line(result.stderr or result.stdout))]
    return [passed(name)]


def check_page(port: int, http_get: PageGet) -> Check:
    try:
        status = http_get(port)
    except (OSError, http.client.HTTPException):
        return failed("page", f"page not answering on {LOOPBACK}:{port}")
    if status == HTTPStatus.OK:
        return passed("page")
    return failed("page", f"page on {LOOPBACK}:{port} answered {status}")


def check_scheduler(platform: str, run: RunFunction) -> Check:
    result, detail = entries_present(platform, run)
    return Check("scheduler", result, detail)
