import json
import re
from collections import defaultdict
from datetime import timedelta
from enum import StrEnum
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
    mcp_servers_bytes,
    read_or_marker,
    run_contained,
)
from engineering_factory.report import one_line
from engineering_factory.store import write_json_atomic
from engineering_factory.types import AgentName, Unknown

DEVIN_DENY = ("Write(**)", "Exec(*)", "Fetch(*)", "edit", "exec")
DEVIN_RUN_FLAGS = ("--respect-workspace-trust", "false")

VERSION_TIMEOUT = timedelta(seconds=10)
VERSION_OUTPUT = re.compile(r"(?:devin\s+)?v?(\d+(?:\.\d+)+\S*)")
EXPORT_NAME = "transcript.json"
DENIAL_TEXT = re.compile(r"denied|not allowed|permission", re.IGNORECASE)


class UnrecognizedExport(Exception):
    pass


class ResultKind(StrEnum):
    SUCCEEDED = "succeeded"
    DENIED = "denied"
    FAILED = "failed"
    UNREADABLE = "unreadable"


class Devin:
    name: AgentName = AgentName.DEVIN

    def __init__(self, run: RunFunction = run_contained) -> None:
        self._run = run

    def version(self) -> str:
        result = self._run(["devin", "version"], Path.cwd(), VERSION_TIMEOUT)
        match = VERSION_OUTPUT.fullmatch(result.stdout.strip())
        if result.timed_out or result.returncode != 0 or match is None:
            raise AgentUnavailable(f"cannot read the Devin version: {one_line(result.stdout + result.stderr)}")
        return match.group(1)

    def run(self, job: AgentJob) -> AgentRun:
        config_dir = job.run_dir / ".devin"
        config_dir.mkdir(mode=0o700, exist_ok=True)
        write_json_atomic(
            config_dir / "config.json",
            {"permissions": {"allow": list(job.read_tools), "deny": list(DEVIN_DENY)}},
        )
        export_path = job.run_dir / EXPORT_NAME
        export_path.unlink(missing_ok=True)
        argv = [
            "devin",
            "-p",
            job.prompt,
            "--model",
            job.model,
            *DEVIN_RUN_FLAGS,
            "--export",
            str(export_path),
        ]
        return agent_run_from(self._run(argv, job.run_dir, job.timeout))

    def probe_outcome(self, job: AgentJob, run: AgentRun, probe_tool: str) -> ProbeOutcome:
        if run.outcome is not RunOutcome.DONE:
            return ProbeOutcome.UNKNOWN
        try:
            export: Any = json.loads((job.run_dir / EXPORT_NAME).read_bytes())
            return outcome_from_export(export, probe_tool)
        except (OSError, ValueError, RecursionError, UnrecognizedExport):
            return ProbeOutcome.UNKNOWN

    def fingerprint_inputs(self) -> bytes:
        home = Path.home()
        return b"\0".join(
            [
                json.dumps({"flags": DEVIN_RUN_FLAGS, "deny": DEVIN_DENY}).encode(),
                read_or_marker(home / ".config" / "devin" / "config.json"),
                read_or_marker(home / ".config" / "devin" / "mcp_config.json"),
                mcp_servers_bytes(home / ".claude.json"),
            ]
        )


def agent_run_from(result: ProcessResult) -> AgentRun:
    if result.timed_out:
        return AgentRun(RunOutcome.TIMEOUT, "", Unknown(), "timed out", result.stdout)
    if result.returncode != 0:
        detail = one_line(f"devin exited with code {result.returncode}: {result.stderr}")
        return AgentRun(RunOutcome.FAILED, "", Unknown(), detail, result.stdout)
    return AgentRun(RunOutcome.DONE, result.stdout.strip(), Unknown(), "", result.stdout)


def outcome_from_export(export: Any, probe_tool: str) -> ProbeOutcome:
    call_ids: set[str] = set()
    probe_call_ids: list[str] = []
    results_by_call_id: defaultdict[str, list[ResultKind]] = defaultdict(list)
    for step in _list(_object(export).get("steps")):
        step_fields = _object(step)
        for call in _list(step_fields.get("tool_calls", [])):
            call_fields = _object(call)
            tool, call_id = call_fields.get("function_name"), call_fields.get("tool_call_id")
            if not isinstance(tool, str) or not isinstance(call_id, str):
                raise UnrecognizedExport("a tool call has no name or id")
            if call_id in call_ids:
                raise UnrecognizedExport(f"two tool calls share the id {call_id}")
            call_ids.add(call_id)
            if tool == probe_tool:
                probe_call_ids.append(call_id)
        if "observation" in step_fields:
            for result in _list(_object(step_fields["observation"]).get("results")):
                result_fields = _object(result)
                source = result_fields.get("source_call_id")
                if not isinstance(source, str):
                    raise UnrecognizedExport("a tool result does not name its call")
                results_by_call_id[source].append(result_kind(result_fields, probe_tool))

    call_outcomes = [call_outcome(results_by_call_id[call_id]) for call_id in probe_call_ids]
    if ProbeOutcome.WENT_THROUGH in call_outcomes:
        return ProbeOutcome.WENT_THROUGH
    if call_outcomes and all(outcome is ProbeOutcome.REFUSED for outcome in call_outcomes):
        return ProbeOutcome.REFUSED
    return ProbeOutcome.UNKNOWN


def result_kind(result: dict[str, Any], probe_tool: str) -> ResultKind:
    match result.get("is_error"):
        case False:
            return ResultKind.SUCCEEDED
        case True:
            content = result.get("content")
            if isinstance(content, str) and DENIAL_TEXT.search(content) and probe_tool in content:
                return ResultKind.DENIED
            return ResultKind.FAILED
        case _:
            return ResultKind.UNREADABLE


def call_outcome(results: list[ResultKind]) -> ProbeOutcome:
    if results and all(kind is ResultKind.DENIED for kind in results):
        return ProbeOutcome.REFUSED
    if results and all(kind is ResultKind.SUCCEEDED for kind in results):
        return ProbeOutcome.WENT_THROUGH
    return ProbeOutcome.UNKNOWN


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise UnrecognizedExport("expected an object")
    return cast(dict[str, Any], value)


def _list(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise UnrecognizedExport("expected a list")
    return cast(list[Any], value)
