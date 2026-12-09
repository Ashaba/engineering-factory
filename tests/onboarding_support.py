"""Shared fakes for the onboard and doctor tests. Nothing here touches a real agent, gh, or the real home folder."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from engineering_factory.agents.base import (
    AgentJob,
    AgentRun,
    ProbeOutcome,
    ProcessResult,
    RunOutcome,
)
from engineering_factory.config import PERSONA_FILES
from engineering_factory.paths import FactoryPaths
from engineering_factory.types import AgentName, Known

NOW = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
SELFTEST_REPLY = '{"selftest": 1}'
RULES_LIST = "engineering-persona-beliefs  always-on\nengineering-persona-voice  always-on\n"

MACHINE_TOML = """\
# Machine file for tests. Keep this comment.
persona_path = "{persona}"
time_zone = "America/Chicago"
working_window = {{ days = "mon-fri", start = "06:30", end = "18:00" }}
monthly_usd = 300  # the monthly cap

[page]
port = {port}

[owner]
github_login = "me"
slack_user_id = "U0000000000"
{agents}
[sources.github]
host = "github.com"
teams = []
interval_minutes = 15

# Slack is read through an agent.
[sources.slack]
agent = "{slack_agent}"
interval_minutes = 30
read_tools = ["mcp__slack__search"]
{probe}"""

AGENT_TABLE = """
[agents.{name}]
model = "sonnet"
max_turns = 40
timeout_minutes = 15
"""


@dataclass
class FakeAgent:
    name: AgentName = AgentName.CLAUDE_CODE
    version_error: Exception | None = None
    run_error: Exception | None = None
    probe: ProbeOutcome = ProbeOutcome.REFUSED
    run_outcome: RunOutcome = RunOutcome.DONE
    run_detail: str = ""
    jobs: list[AgentJob] = field(default_factory=list)

    def version(self) -> str:
        if self.version_error:
            raise self.version_error
        return "1.0"

    def fingerprint_inputs(self) -> bytes:
        return b"settings"

    def run(self, job: AgentJob) -> AgentRun:
        self.jobs.append(job)
        if self.run_error:
            raise self.run_error
        return AgentRun(self.run_outcome, SELFTEST_REPLY, Known(0.05), self.run_detail, "")

    def probe_outcome(self, job: AgentJob, run: AgentRun, probe_tool: str) -> ProbeOutcome:
        return self.probe


@dataclass
class ScriptedRun:
    """A run callable. `answers` maps a command name to its result, or to an exception to raise."""

    answers: dict[str, ProcessResult | Exception] = field(default_factory=dict)
    calls: list[list[str]] = field(default_factory=list)

    def __call__(self, argv: Sequence[str], cwd: Path, timeout: timedelta) -> ProcessResult:
        self.calls.append(list(argv))
        answer = self.answers[argv[0]]
        if isinstance(answer, Exception):
            raise answer
        return answer


def finished(stdout: str = "", returncode: int = 0, stderr: str = "") -> ProcessResult:
    return ProcessResult(returncode, stdout, stderr, timed_out=False)


def make_persona(root: Path) -> Path:
    persona = root / "persona-root"
    (persona / "persona").mkdir(parents=True)
    for relative in PERSONA_FILES:
        (persona / relative).write_text("text")
    return persona


def install_claude_persona(home: Path, persona: Path, files: Sequence[str] = PERSONA_FILES) -> None:
    claude_dir = home / ".claude"
    claude_dir.mkdir(exist_ok=True)
    imports = [f"@{persona / relative}" for relative in files]
    (claude_dir / "CLAUDE.md").write_text("# my rules\n\n" + "\n".join(imports) + "\n")


def make_factory(
    tmp_path: Path,
    *,
    onboarded: tuple[AgentName, ...] = (AgentName.CLAUDE_CODE,),
    slack_agent: AgentName = AgentName.CLAUDE_CODE,
    probe_tool: str | None = "mcp__slack__send",
    port: int = 8765,
) -> tuple[FactoryPaths, Path]:
    paths = FactoryPaths(tmp_path / "factory")
    paths.ensure()
    persona = make_persona(tmp_path)
    probe = "" if probe_tool is None else f'probe_tool = "{probe_tool}"\n'
    agents = "".join(AGENT_TABLE.format(name=name) for name in onboarded)
    paths.machine_toml.write_text(
        MACHINE_TOML.format(persona=persona, port=port, agents=agents, slack_agent=slack_agent, probe=probe)
    )
    return paths, persona
