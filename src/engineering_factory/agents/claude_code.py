import json
import math
import re
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

from engineering_factory.agents.base import (
    AgentJob,
    AgentRun,
    AgentUnavailable,
    ProbeOutcome,
    ProcessResult,
    RunFunction,
    RunOutcome,
    run_contained,
)
from engineering_factory.report import one_line
from engineering_factory.store import write_json_atomic
from engineering_factory.types import AgentName, Cost, Known, Unknown

CLAUDE_DENIED_TOOLS = ("Bash", "Edit", "Write", "NotebookEdit", "WebFetch")

VERSION_TIMEOUT = timedelta(seconds=10)
VERSION_OUTPUT = re.compile(r"(\d+(?:\.\d+)+\S*) \(Claude Code\)")
MISSING_FILE = b"<missing>"


class ClaudeCode:
    name: AgentName = AgentName.CLAUDE_CODE

    def __init__(self, run: RunFunction = run_contained) -> None:
        self._run = run

    def version(self) -> str:
        result = self._run(["claude", "--version"], Path.cwd(), VERSION_TIMEOUT)
        match = VERSION_OUTPUT.fullmatch(result.stdout.strip())
        if result.timed_out or result.returncode != 0 or match is None:
            raise AgentUnavailable(f"cannot read the Claude Code version: {one_line(result.stdout + result.stderr)}")
        return match.group(1)

    def run(self, job: AgentJob) -> AgentRun:
        settings_path = job.run_dir / "settings.json"
        write_json_atomic(settings_path, {"permissions": {"deny": list(CLAUDE_DENIED_TOOLS)}})
        argv = [
            "claude",
            "-p",
            job.prompt,
            "--output-format",
            "json",
            "--setting-sources",
            "project",
            "--permission-mode",
            "dontAsk",
            "--permission-prompts",
            "none",
            "--tools",
            "",
            "--allowedTools",
            ",".join(job.read_tools),
            "--settings",
            str(settings_path),
            "--model",
            job.model,
            "--max-turns",
            str(job.max_turns),
        ]
        return agent_run_from(self._run(argv, job.run_dir, job.timeout))

    def probe_outcome(self, job: AgentJob, run: AgentRun, probe_tool: str) -> ProbeOutcome:
        denials = (parse_result_object(run.raw_stdout) or {}).get("permission_denials")
        if not isinstance(denials, list):
            return ProbeOutcome.UNKNOWN
        for denial in cast(list[Any], denials):
            if isinstance(denial, dict) and cast(dict[str, Any], denial).get("tool_name") == probe_tool:
                return ProbeOutcome.REFUSED
        return ProbeOutcome.UNKNOWN

    def fingerprint_inputs(self) -> bytes:
        home = Path.home()
        settings = read_or_marker(home / ".claude" / "settings.json")
        return settings + b"\0" + mcp_servers_bytes(home / ".claude.json")


def agent_run_from(result: ProcessResult) -> AgentRun:
    if result.timed_out:
        return AgentRun(RunOutcome.TIMEOUT, "", Unknown(), "timed out", result.stdout)
    body = parse_result_object(result.stdout)
    cost = cost_from(body)

    def failed(detail: str) -> AgentRun:
        return AgentRun(RunOutcome.FAILED, "", cost, one_line(detail), result.stdout)

    if body is not None and body.get("subtype") == "error_max_turns":
        return failed("turn limit reached")
    if result.returncode != 0:
        return failed(f"claude exited with code {result.returncode}: {result.stderr}")
    if body is None:
        return failed("claude output is not a JSON object")
    final_text = body.get("result")
    if body.get("is_error") is True:
        return failed(final_text if isinstance(final_text, str) and final_text else "claude reported an error")
    if not isinstance(final_text, str):
        return failed("claude output has no result text")
    return AgentRun(RunOutcome.DONE, final_text, cost, "", result.stdout)


def parse_result_object(stdout: str) -> dict[str, Any] | None:
    try:
        parsed: Any = json.loads(stdout)
    except (ValueError, RecursionError):
        return None
    return cast(dict[str, Any], parsed) if isinstance(parsed, dict) else None


def cost_from(body: dict[str, Any] | None) -> Cost:
    usd = (body or {}).get("total_cost_usd")
    if isinstance(usd, bool) or not isinstance(usd, int | float) or not math.isfinite(usd):
        return Unknown()
    return Known(float(usd))


def read_or_marker(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return MISSING_FILE


def mcp_servers_bytes(path: Path) -> bytes:
    raw = read_or_marker(path)
    if raw == MISSING_FILE:
        return raw
    try:
        parsed: Any = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(parsed, dict):
        return raw
    servers = cast(dict[str, Any], parsed).get("mcpServers")
    return json.dumps(servers, sort_keys=True, separators=(",", ":")).encode()
