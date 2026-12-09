import fcntl
import shutil
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Self

from engineering_factory import agents
from engineering_factory.agents.base import Agent, AgentUnavailable, ProcessNotStopped, RunOutcome
from engineering_factory.collect import CollectContext, collect_agent_source, collect_code_source, context_for
from engineering_factory.config import (
    AgentConfig,
    ConfigError,
    MachineConfig,
    SourceConfig,
    load_config,
    persona_problem,
)
from engineering_factory.ledger import Ledger, SourceStatus
from engineering_factory.paths import FactoryPaths
from engineering_factory.report import Checked, Failed, SourceReport, one_line
from engineering_factory.selftest import (
    SelfTestAnswer,
    SelfTestFinished,
    SelfTestStore,
    SelfTestUnfinished,
    run_selftest,
    verification,
)
from engineering_factory.sources import CodeSource, SourceError, SourceSpec, load_code_source, load_sources
from engineering_factory.spend import SpendLedger
from engineering_factory.store import (
    StateError,
    read_json,
    stored_enum,
    stored_object,
    stored_text,
    stored_time,
    write_json_atomic,
)
from engineering_factory.types import FailReason, SourceName, Unknown

TICK_INTERVAL = timedelta(minutes=15)
INTERVAL_SLACK = timedelta(minutes=2)
RUNS_KEPT = timedelta(days=3)
TICK_FIELDS = frozenset({"started_at", "finished_at", "outcome", "detail"})


class TickOutcome(StrEnum):
    OK = "ok"
    PARTIAL = "partial"
    FAILED = "failed"


@dataclass(frozen=True)
class TickRecord:
    started_at: datetime
    finished_at: datetime
    outcome: TickOutcome
    detail: str


def utc_now() -> datetime:
    return datetime.now(UTC)


def load_tick(path: Path) -> TickRecord | None:
    stored = read_json(path)
    if stored is None:
        return None
    body = stored_object(stored, "tick record")
    if body.keys() != TICK_FIELDS:
        raise StateError(f"tick record must hold exactly: {', '.join(sorted(TICK_FIELDS))}")
    return TickRecord(
        started_at=stored_time(body["started_at"], "tick record.started_at"),
        finished_at=stored_time(body["finished_at"], "tick record.finished_at"),
        outcome=stored_enum(TickOutcome, body["outcome"], "tick record.outcome"),
        detail=stored_text(body["detail"], "tick record.detail"),
    )


def save_tick(path: Path, record: TickRecord) -> None:
    write_json_atomic(
        path,
        {
            "started_at": record.started_at.astimezone(UTC).isoformat(),
            "finished_at": record.finished_at.astimezone(UTC).isoformat(),
            "outcome": record.outcome,
            "detail": record.detail,
        },
    )


def is_due(status: SourceStatus | None, source: SourceConfig, cfg: MachineConfig, now: datetime) -> bool:
    if not cfg.working_window.contains(now, cfg.time_zone):
        return False
    if status is None:
        return True
    return now - status.last_attempt >= timedelta(minutes=source.interval_minutes) - INTERVAL_SLACK


def run_tick(
    paths: FactoryPaths,
    clock: Callable[[], datetime] = utc_now,
    agent_for: Callable[[AgentConfig], Agent] = agents.agent_for,
    code_source_for: Callable[[SourceSpec], CodeSource] = load_code_source,
) -> TickRecord | None:
    paths.ensure()
    with tick_lock(paths.lock_file) as acquired:
        if not acquired:
            return None
        started_at = clock()
        try:
            tick = Tick.load(paths, clock, agent_for, code_source_for)
        except (ConfigError, SourceError, StateError) as error:
            return record_tick(paths, TickRecord(started_at, clock(), TickOutcome.FAILED, one_line(str(error))))
        try:
            record = tick.run(started_at)
        except Exception as error:
            failure = f"{type(error).__name__}: {error}"
            record_tick(paths, TickRecord(started_at, clock(), TickOutcome.FAILED, one_line(failure)))
            raise
        return record_tick(paths, record)


def record_tick(paths: FactoryPaths, record: TickRecord) -> TickRecord:
    save_tick(paths.tick_file, record)
    return record


@contextmanager
def tick_lock(path: Path) -> Generator[bool]:
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


@dataclass
class Tick:
    paths: FactoryPaths
    clock: Callable[[], datetime]
    agent_for: Callable[[AgentConfig], Agent]
    code_source_for: Callable[[SourceSpec], CodeSource]
    specs: dict[SourceName, SourceSpec]
    cfg: MachineConfig
    ledger: Ledger
    spend: SpendLedger
    selftests: SelfTestStore

    @classmethod
    def load(
        cls,
        paths: FactoryPaths,
        clock: Callable[[], datetime],
        agent_for: Callable[[AgentConfig], Agent],
        code_source_for: Callable[[SourceSpec], CodeSource],
    ) -> Self:
        specs = load_sources()
        return cls(
            paths,
            clock,
            agent_for,
            code_source_for,
            specs,
            load_config(paths.machine_toml, specs),
            Ledger.load(paths.ledger_file),
            SpendLedger.load(paths.spend_file),
            SelfTestStore.load(paths.selftest_file),
        )

    def run(self, started_at: datetime) -> TickRecord:
        try:
            not_checked, stuck = self.collect_due_sources(started_at)
            self.ledger.age_out(started_at, self.cfg.time_zone, self.cfg.working_window.days)
            self.ledger.prune(started_at)
        finally:
            self.save_state()
        remove_old_runs(self.paths.runs_dir, started_at)
        return self.record(started_at, not_checked, stuck)

    def collect_due_sources(self, started_at: datetime) -> tuple[list[SourceName], SourceName | None]:
        persona = persona_problem(self.cfg.persona_path)
        not_checked: list[SourceName] = []
        for name, source in self.cfg.sources.items():
            if not is_due(self.ledger.status(name), source, self.cfg, started_at):
                continue
            try:
                report = self.collect(self.specs[name], source, persona, started_at)
            except ProcessNotStopped:
                return not_checked, name
            self.ledger.apply(name, report, source.agent, started_at)
            match report:
                case Checked():
                    pass
                case Failed():
                    not_checked.append(name)
        return not_checked, None

    def save_state(self) -> None:
        self.spend.save()
        self.selftests.save()
        self.ledger.save()

    def record(self, started_at: datetime, not_checked: list[SourceName], stuck: SourceName | None) -> TickRecord:
        finished_at = self.clock()
        if stuck is not None:
            detail = f"a process for {stuck} did not stop; no later source ran"
            return TickRecord(started_at, finished_at, TickOutcome.FAILED, detail)
        if not_checked:
            detail = f"not checked: {', '.join(not_checked)}"
            return TickRecord(started_at, finished_at, TickOutcome.PARTIAL, detail)
        return TickRecord(started_at, finished_at, TickOutcome.OK, "")

    def collect(self, spec: SourceSpec, source: SourceConfig, persona: str | None, now: datetime) -> SourceReport:
        ctx = context_for(spec, source, self.cfg, self.ledger, now)
        if source.agent is None:
            try:
                code_source = self.code_source_for(spec)
            except Exception as error:
                return Failed(self.clock(), FailReason.OTHER, one_line(f"{type(error).__name__}: {error}"))
            return collect_code_source(ctx, code_source, self.clock)
        if persona is not None:
            return Failed(self.clock(), FailReason.PERSONA_MISSING, one_line(persona))
        if (over_limit := self.monthly_limit_reached(now)) is not None:
            return over_limit
        return self.collect_with_agent(ctx, self.cfg.agents[source.agent], now)

    def collect_with_agent(self, ctx: CollectContext, agent_cfg: AgentConfig, now: datetime) -> SourceReport:
        try:
            agent = self.agent_for(agent_cfg)
            stored = verification(self.selftests, agent, agent_cfg, ctx.source)
            match stored.answer:
                case SelfTestAnswer.PASSED:
                    pass
                case SelfTestAnswer.FAILED:
                    return Failed(self.clock(), FailReason.AGENT_NOT_VERIFIED, one_line(stored.detail))
                case SelfTestAnswer.NO_RECORD:
                    if (failed := self.reverify(ctx, agent, agent_cfg, now)) is not None:
                        return failed
        except AgentUnavailable as error:
            return Failed(self.clock(), FailReason.TOOL_ERROR, one_line(str(error)))
        with unknown_cost_if_not_stopped(self.spend, self.clock):
            report, cost = collect_agent_source(ctx, agent, agent_cfg, self.paths.runs_dir, self.clock)
        self.spend.record(cost, self.clock())
        return report

    def reverify(self, ctx: CollectContext, agent: Agent, agent_cfg: AgentConfig, now: datetime) -> Failed | None:
        with unknown_cost_if_not_stopped(self.spend, self.clock):
            result, cost = run_selftest(agent, agent_cfg, ctx.source, self.paths.runs_dir, now)
        self.spend.record(cost, self.clock())
        match result:
            case SelfTestFinished(record=record):
                self.selftests.put(record)
                if not record.passed:
                    return Failed(self.clock(), FailReason.AGENT_NOT_VERIFIED, one_line(record.detail))
                return self.monthly_limit_reached(now)
            case SelfTestUnfinished(outcome=RunOutcome.TIMEOUT, detail=detail):
                return Failed(self.clock(), FailReason.TIMEOUT, one_line(detail))
            case SelfTestUnfinished(detail=detail):
                return Failed(self.clock(), FailReason.TOOL_ERROR, one_line(detail))

    def monthly_limit_reached(self, now: datetime) -> Failed | None:
        detail = self.spend.limit_reached(now, self.cfg.time_zone, self.cfg.monthly_usd)
        return None if detail is None else Failed(self.clock(), FailReason.MONTHLY_LIMIT, detail)


@contextmanager
def unknown_cost_if_not_stopped(spend: SpendLedger, clock: Callable[[], datetime]) -> Generator[None]:
    try:
        yield
    except ProcessNotStopped:
        spend.record(Unknown(), clock())
        raise


def remove_old_runs(runs_dir: Path, now: datetime) -> None:
    cutoff = (now - RUNS_KEPT).timestamp()
    for child in runs_dir.iterdir():
        if child.is_dir() and not child.is_symlink() and child.stat().st_mtime < cutoff:
            shutil.rmtree(child)
