import json
from datetime import timedelta

import pytest

from engineering_factory.agents import ADAPTERS, agent_for, default_agent_config
from engineering_factory.agents.base import RunOutcome
from engineering_factory.types import AgentName, Known, Unknown

pytestmark = pytest.mark.parametrize("name", list(AgentName))


def test_done_returns_final_text(name, fake_agent):
    run = fake_agent.agent.run(fake_agent.job())

    assert run.outcome is RunOutcome.DONE
    assert json.loads(run.final_text)["schema"] == 1


def test_nonzero_exit_is_failed(name, fake_agent):
    fake_agent.reply("", exit_code=3, stderr="boom")

    run = fake_agent.agent.run(fake_agent.job())

    assert run.outcome is RunOutcome.FAILED
    assert "3" in run.detail


def test_timeout_is_timeout(name, fake_agent):
    fake_agent.reply("", sleep_seconds=30)

    run = fake_agent.agent.run(fake_agent.job(timeout=timedelta(seconds=1)))

    assert run.outcome is RunOutcome.TIMEOUT


def test_cost_is_known_or_unknown(name, fake_agent):
    run = fake_agent.agent.run(fake_agent.job())

    match name:
        case AgentName.CLAUDE_CODE:
            assert run.cost == Known(0.12)
        case AgentName.DEVIN:
            assert run.cost == Unknown()


def test_read_tools_only(name, fake_agent):
    fake_agent.agent.run(fake_agent.job())

    assert fake_agent.allowed_tools() == list(fake_agent.job().read_tools)


def test_runs_in_run_dir(name, fake_agent):
    fake_agent.agent.run(fake_agent.job())

    assert fake_agent.recorded_cwd() == fake_agent.run_dir.resolve()


def test_registered(name):
    if name not in ADAPTERS:
        pytest.skip(f"no adapter registered for {name}")

    assert agent_for(default_agent_config(name)).name is name
