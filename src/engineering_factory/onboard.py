import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast

import tomlkit
from tomlkit.items import Table

from engineering_factory import agents
from engineering_factory.agents import default_agent_config
from engineering_factory.agents.base import Agent, AgentUnavailable, ProcessNotStopped, RunFunction, run_contained
from engineering_factory.config import PERSONA_FILES, AgentConfig, ConfigError, MachineConfig, SourceConfig, load_config
from engineering_factory.paths import FactoryPaths
from engineering_factory.selftest import SelfTestFinished, SelfTestStore, SelfTestUnfinished, run_selftest
from engineering_factory.sources import SourceError, SourceSpec, load_sources
from engineering_factory.spend import SpendLedger
from engineering_factory.store import StateError, write_text_atomic
from engineering_factory.tick import tick_lock, unknown_cost_if_not_stopped, utc_now
from engineering_factory.types import AgentName, SourceName

PERSONA_INSTALLER = "install.sh in the persona repo"
DEVIN_RULE_PREFIX = "engineering-persona-"
LIST_TIMEOUT = timedelta(seconds=10)
TICK_RUNNING = "a tick is running; try again"
PROBE_TOOL_QUESTION = (
    "Name one read tool on this source's connector that is not in read_tools. "
    "The self-test calls it and must see it refused. "
)


def agent_command(name: AgentName) -> str:
    match name:
        case AgentName.CLAUDE_CODE:
            return "claude"
        case AgentName.DEVIN:
            return "devin"


def persona_installed(name: AgentName, persona_path: Path, run: RunFunction = run_contained) -> str | None:
    match name:
        case AgentName.CLAUDE_CODE:
            return claude_persona_problem(persona_path)
        case AgentName.DEVIN:
            return devin_persona_problem(run)


def claude_persona_problem(persona_path: Path) -> str | None:
    claude_md = Path.home() / ".claude" / "CLAUDE.md"
    try:
        lines = {line.strip() for line in claude_md.read_text().splitlines()}
    except FileNotFoundError:
        return f"{claude_md} does not exist"
    except (OSError, UnicodeDecodeError) as error:
        raise AgentUnavailable(f"cannot read {claude_md}: {error}") from error
    imports = [f"@{persona_path / relative}" for relative in PERSONA_FILES]
    missing = [line for line in imports if line not in lines]
    return f"{claude_md} does not hold {', '.join(missing)}" if missing else None


def devin_persona_problem(run: RunFunction) -> str | None:
    result = run(["devin", "rules", "list"], Path.cwd(), LIST_TIMEOUT)
    if result.timed_out or result.returncode != 0:
        raise AgentUnavailable(f"cannot list Devin rules: {' '.join((result.stdout + result.stderr).split())}")
    rules = [f"{DEVIN_RULE_PREFIX}{Path(relative).stem}" for relative in PERSONA_FILES]
    missing = [rule for rule in rules if not lists_rule(result.stdout, rule)]
    return f"devin rules list does not show {', '.join(missing)}" if missing else None


def lists_rule(listing: str, rule: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(rule)}(?![\w-])", listing) is not None


def onboard(
    name: AgentName,
    paths: FactoryPaths,
    ask: Callable[[str], str] = input,
    out: Callable[[str], None] = print,
    run: RunFunction = run_contained,
    agent_for: Callable[[AgentConfig], Agent] = agents.agent_for,
    clock: Callable[[], datetime] = utc_now,
) -> int:
    paths.ensure()
    try:
        return Onboarding(name, paths, ask, out, run, agent_for, clock).run()
    except (ConfigError, SourceError, StateError) as error:
        out(str(error))
        return 1


@dataclass(frozen=True)
class Onboarding:
    name: AgentName
    paths: FactoryPaths
    ask: Callable[[str], str]
    out: Callable[[str], None]
    run_command: RunFunction
    agent_for: Callable[[AgentConfig], Agent]
    clock: Callable[[], datetime]

    def run(self) -> int:
        specs = load_sources()
        cfg = load_config(self.paths.machine_toml, specs, require_onboarded=False)
        try:
            agent = self.agent_for(cfg.agents.get(self.name) or default_agent_config(self.name))
            agent.version()
            persona_problem = persona_installed(self.name, cfg.persona_path, self.run_command)
        except (AgentUnavailable, ProcessNotStopped) as error:
            self.out(f"cannot use {agent_command(self.name)}: {error}")
            return 1
        if persona_problem is not None:
            self.out(f"{persona_problem}; run {PERSONA_INSTALLER}")
            return 1

        probe_tools = self.ask_probe_tools(self.agent_sources(cfg))
        if probe_tools is None:
            return 1
        with tick_lock(self.paths.lock_file) as acquired:
            if not acquired:
                self.out(TICK_RUNNING)
                return 1
            return self.write_and_test(specs, agent, probe_tools)

    def write_and_test(
        self, specs: dict[SourceName, SourceSpec], agent: Agent, probe_tools: dict[SourceName, str]
    ) -> int:
        cfg = load_config(self.paths.machine_toml, specs, require_onboarded=False)
        agent_cfg = cfg.agents.get(self.name) or default_agent_config(self.name)
        answers = {
            source.name: probe_tools[source.name]
            for source in self.agent_sources(cfg)
            if source.name in probe_tools and source.probe_tool is None
        }
        add_agent = self.name not in cfg.agents
        if add_agent or answers:
            self.save_config(agent_cfg, answers, add_agent)
            cfg = load_config(self.paths.machine_toml, specs, require_onboarded=False)
        sources = self.agent_sources(cfg)
        if not sources:
            self.out(f"no source uses {self.name} yet; nothing to test")
            return 0
        return self.self_test(cfg, agent, agent_cfg, sources)

    def agent_sources(self, cfg: MachineConfig) -> list[SourceConfig]:
        return [source for source in cfg.sources.values() if source.agent is self.name]

    def ask_probe_tools(self, sources: list[SourceConfig]) -> dict[SourceName, str] | None:
        probe_tools: dict[SourceName, str] = {}
        for source in sources:
            if source.probe_tool is not None:
                continue
            self.out(f"{source.name}: probe_tool is not set")
            try:
                answer = self.ask(PROBE_TOOL_QUESTION).strip()
            except EOFError:
                self.out("no answer given; nothing was saved")
                return None
            if not answer or answer in source.read_tools:
                self.out(f"{source.name}: the probe tool must be a tool name that is not in read_tools")
                return None
            probe_tools[source.name] = answer
        return probe_tools

    def save_config(self, agent_cfg: AgentConfig, probe_tools: dict[SourceName, str], add_agent: bool) -> None:
        document = tomlkit.parse(self.paths.machine_toml.read_text())
        if add_agent:
            add_agent_table(document, agent_cfg)
        for source, probe_tool in probe_tools.items():
            cast(Table, cast(Table, document["sources"])[source])["probe_tool"] = probe_tool
        write_text_atomic(self.paths.machine_toml, tomlkit.dumps(document))

    def self_test(self, cfg: MachineConfig, agent: Agent, agent_cfg: AgentConfig, sources: list[SourceConfig]) -> int:
        store = SelfTestStore.load(self.paths.selftest_file)
        spend = SpendLedger.load(self.paths.spend_file)
        command = agent_command(self.name)
        all_passed = True
        try:
            for source in sources:
                if not self.test_source(cfg, agent, agent_cfg, source, store, spend):
                    all_passed = False
        except AgentUnavailable as error:
            self.out(f"cannot run {command}: {error}")
            return 1
        except ProcessNotStopped as error:
            self.out(f"{command} did not stop: {error}")
            return 1
        finally:
            spend.save()
            store.save()
        return 0 if all_passed else 1

    def test_source(
        self,
        cfg: MachineConfig,
        agent: Agent,
        agent_cfg: AgentConfig,
        source: SourceConfig,
        store: SelfTestStore,
        spend: SpendLedger,
    ) -> bool:
        now = self.clock()
        if (limit := spend.limit_reached(now, cfg.time_zone, cfg.monthly_usd)) is not None:
            self.out(f"{source.name}: not checked: monthly limit ({limit})")
            return False
        with unknown_cost_if_not_stopped(spend, self.clock):
            result, cost = run_selftest(agent, agent_cfg, source, self.paths.runs_dir, now)
        spend.record(cost, self.clock())
        match result:
            case SelfTestFinished(record=record):
                store.put(record)
                self.out(f"{source.name}: pass" if record.passed else f"{source.name}: fail: {record.detail}")
                return record.passed
            case SelfTestUnfinished(detail=detail):
                self.out(f"{source.name}: could not check: {detail}")
                return False


def add_agent_table(document: tomlkit.TOMLDocument, agent_cfg: AgentConfig) -> None:
    table = tomlkit.table()
    table.add("model", agent_cfg.model)
    table.add("max_turns", agent_cfg.max_turns)
    table.add("timeout_minutes", agent_cfg.timeout_minutes)
    table.add(tomlkit.nl())
    if "agents" in document:
        cast(Table, document["agents"]).add(agent_cfg.name, table)
        return
    agents_table = tomlkit.table(is_super_table=True)
    agents_table.add(agent_cfg.name, table)
    document.add("agents", agents_table)
