from collections.abc import Callable

from engineering_factory.agents.base import Agent, AgentUnavailable
from engineering_factory.agents.claude_code import ClaudeCode
from engineering_factory.agents.devin import Devin
from engineering_factory.config import AgentConfig
from engineering_factory.types import AgentName

ADAPTERS: dict[AgentName, Callable[[AgentConfig], Agent]] = {
    AgentName.CLAUDE_CODE: lambda _config: ClaudeCode(),
    AgentName.DEVIN: lambda _config: Devin(),
}


def agent_for(cfg: AgentConfig) -> Agent:
    try:
        adapter = ADAPTERS[cfg.name]
    except KeyError as error:
        raise AgentUnavailable(f"no adapter registered for agent {cfg.name}") from error
    return adapter(cfg)


def default_agent_config(name: AgentName) -> AgentConfig:
    match name:
        case AgentName.CLAUDE_CODE:
            return AgentConfig(name=name, model="sonnet", max_turns=40, timeout_minutes=15)
        case AgentName.DEVIN:
            return AgentConfig(name=name, model="sonnet", max_turns=0, timeout_minutes=15)
