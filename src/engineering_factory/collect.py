import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from string import Template

from engineering_factory.agents.base import Agent, AgentJob, AgentUnavailable, RunOutcome
from engineering_factory.config import AgentConfig, MachineConfig, SourceConfig
from engineering_factory.ledger import Ledger, LedgerItem, SourceStatus
from engineering_factory.report import (
    Checked,
    Failed,
    InvalidReport,
    ReportRules,
    SourceReport,
    one_line,
    parse_report,
    validate_items,
)
from engineering_factory.sources import CodeSource, SourceSpec
from engineering_factory.types import Cost, FailReason, Known

FIRST_LOOKBACK = timedelta(days=3)
LONGEST_LOOKBACK = timedelta(days=14)
MAX_RECHECK = 100
PROMPTS_DIR = Path(__file__).parent / "prompts"
COMMON_RULES_FILE = "common-rules.md"
REPORT_CONTRACT_FILE = "report-contract.md"
NO_LINK_HOSTS = "none, so link must be null"


@dataclass(frozen=True)
class CollectContext:
    spec: SourceSpec
    source: SourceConfig
    owner: Mapping[str, str]
    now: datetime
    watermark: datetime
    recheck: tuple[LedgerItem, ...]

    def rules(self) -> ReportRules:
        return ReportRules(self.spec.key_prefix, frozenset(self.spec.kinds), self.source.link_hosts)


def watermark(status: SourceStatus | None, now: datetime) -> datetime:
    if status is None or status.last_ok is None:
        return now - FIRST_LOOKBACK
    return max(status.last_ok, now - LONGEST_LOOKBACK)


def context_for(
    spec: SourceSpec, source: SourceConfig, cfg: MachineConfig, ledger: Ledger, now: datetime
) -> CollectContext:
    oldest_first = sorted(ledger.open_items(spec.name), key=lambda item: item.waiting_since)
    return CollectContext(
        spec=spec,
        source=source,
        owner={field: cfg.owner[field] for field in spec.owner_fields},
        now=now,
        watermark=watermark(ledger.status(spec.name), now),
        recheck=tuple(oldest_first[:MAX_RECHECK]),
    )


def build_prompt(ctx: CollectContext) -> str:
    contract = Template((PROMPTS_DIR / REPORT_CONTRACT_FILE).read_text()).substitute(
        kinds=", ".join(sorted(ctx.spec.kinds)),
        key_prefix=ctx.spec.key_prefix,
        link_hosts=", ".join(ctx.source.link_hosts) or NO_LINK_HOSTS,
    )
    sections = (
        (PROMPTS_DIR / COMMON_RULES_FILE).read_text(),
        ctx.spec.instructions(),
        f"The pack:\n\n```json\n{pack_json(ctx)}\n```\n",
        contract,
    )
    return "\n".join(section.strip() + "\n" for section in sections)


def collect_agent_source(
    ctx: CollectContext,
    agent: Agent,
    agent_cfg: AgentConfig,
    runs_dir: Path,
    clock: Callable[[], datetime],
) -> tuple[SourceReport, Cost]:
    job = AgentJob(
        prompt=build_prompt(ctx),
        run_dir=new_run_dir(runs_dir, ctx, clock()),
        read_tools=ctx.source.read_tools,
        model=agent_cfg.model,
        max_turns=agent_cfg.max_turns,
        timeout=timedelta(minutes=agent_cfg.timeout_minutes),
    )
    try:
        run = agent.run(job)
    except AgentUnavailable as error:
        return Failed(clock(), FailReason.TOOL_ERROR, one_line(str(error))), Known(0.0)

    returned_at = clock()
    match run.outcome:
        case RunOutcome.TIMEOUT:
            return Failed(returned_at, FailReason.TIMEOUT, ""), run.cost
        case RunOutcome.FAILED:
            return Failed(returned_at, FailReason.OTHER, one_line(run.detail)), run.cost
        case RunOutcome.DONE:
            try:
                return parse_report(run.final_text, ctx.rules(), returned_at), run.cost
            except InvalidReport as error:
                return invalid_report(returned_at, error), run.cost


def collect_code_source(ctx: CollectContext, source: CodeSource, clock: Callable[[], datetime]) -> SourceReport:
    try:
        report = source.collect(ctx)
    except Exception as error:
        return Failed(clock(), FailReason.OTHER, one_line(f"{type(error).__name__}: {error}"))

    match report:
        case Checked(items=items):
            returned_at = clock()
            try:
                validate_items(items, ctx.rules(), returned_at)
            except InvalidReport as error:
                return invalid_report(returned_at, error)
            return report
        case Failed():
            return report


def invalid_report(at: datetime, error: InvalidReport) -> Failed:
    return Failed(at, FailReason.OTHER, one_line(f"invalid report: {error}"))


def new_run_dir(runs_dir: Path, ctx: CollectContext, at: datetime) -> Path:
    stamp = at.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    run_dir = runs_dir / f"{ctx.spec.name}-{stamp}"
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    return run_dir


def pack_json(ctx: CollectContext) -> str:
    pack = {
        "now": iso(ctx.now),
        "watermark": iso(ctx.watermark),
        "owner": dict(ctx.owner),
        "recheck": [
            {"key": item.key, "item_kind": item.item_kind, "link": item.link, "place": item.place}
            for item in ctx.recheck
        ],
    }
    return json.dumps(pack, indent=2)


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()
