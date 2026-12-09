import json
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from pathlib import Path

import pytest
from fakes import install_fake

from engineering_factory.agents import ADAPTERS
from engineering_factory.agents.base import Agent, AgentJob, RunFunction, run_contained
from engineering_factory.agents.claude_code import ClaudeCode
from engineering_factory.types import AgentName

FAKES_DIR = Path(__file__).parent / "fakes"
READ_TOOLS = ("read_one", "read_two")


@dataclass
class FakeAgent:
    """An adapter wired to its fake command. Tests set `env` entries to script the fake's reply."""

    name: AgentName
    agent: Agent
    run_dir: Path
    record_dir: Path
    env: dict[str, str]

    def job(self, timeout: timedelta = timedelta(seconds=10)) -> AgentJob:
        return AgentJob(
            prompt="collect the work items",
            run_dir=self.run_dir,
            read_tools=READ_TOOLS,
            model="sonnet",
            max_turns=40,
            timeout=timeout,
        )

    def reply(self, stdout: str, *, exit_code: int = 0, stderr: str = "", sleep_seconds: int = 0) -> None:
        self.env["FAKE_STDOUT"] = stdout
        self.env["FAKE_EXIT"] = str(exit_code)
        self.env["FAKE_STDERR"] = stderr
        self.env["FAKE_SLEEP"] = str(sleep_seconds) if sleep_seconds else ""

    def reply_done(self, final_text: str) -> None:
        match self.name:
            case AgentName.CLAUDE_CODE:
                body = {"type": "result", "is_error": False, "result": final_text, "total_cost_usd": 0.12}
                self.reply(json.dumps(body))
            case AgentName.DEVIN:
                pytest.skip("the devin fake arrives with its adapter")

    def recorded_argv(self) -> list[str]:
        return (self.record_dir / "argv").read_text().removesuffix("\0").split("\0")

    def recorded_cwd(self) -> Path:
        return Path((self.record_dir / "cwd").read_text().strip()).resolve()

    def allowed_tools(self) -> list[str]:
        match self.name:
            case AgentName.CLAUDE_CODE:
                argv = self.recorded_argv()
                return argv[argv.index("--allowedTools") + 1].split(",")
            case AgentName.DEVIN:
                pytest.skip("the devin fake arrives with its adapter")


def build_agent(name: AgentName, run: RunFunction) -> Agent:
    match name:
        case AgentName.CLAUDE_CODE:
            return ClaudeCode(run)
        case AgentName.DEVIN:
            pytest.skip("the devin adapter arrives in its own task")


@pytest.fixture
def fake_agent(name: AgentName, tmp_path: Path) -> FakeAgent:
    if name not in ADAPTERS:
        pytest.skip(f"no adapter registered for {name}")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    record_dir = tmp_path / "record"
    record_dir.mkdir()
    command = {AgentName.CLAUDE_CODE: "claude", AgentName.DEVIN: "devin"}[name]
    env = install_fake(tmp_path, command, (FAKES_DIR / command).read_text())
    env["FAKE_RECORD_DIR"] = str(record_dir)
    agent = build_agent(name, partial(run_contained, env=env))
    fake = FakeAgent(name=name, agent=agent, run_dir=run_dir, record_dir=record_dir, env=env)
    fake.reply_done('{"schema": 1}')
    return fake


@pytest.fixture
def tmp_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home
