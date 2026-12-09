import json
import os
import signal
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, cast

from engineering_factory.types import AgentName, Cost

KILL_GRACE = timedelta(seconds=5)
MISSING_FILE = b"<missing>"


class RunOutcome(StrEnum):
    DONE = "done"
    FAILED = "failed"
    TIMEOUT = "timeout"


class ProbeOutcome(StrEnum):
    REFUSED = "refused"
    WENT_THROUGH = "went_through"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class AgentJob:
    prompt: str
    run_dir: Path
    read_tools: tuple[str, ...]
    model: str
    max_turns: int
    timeout: timedelta


@dataclass(frozen=True)
class AgentRun:
    outcome: RunOutcome
    final_text: str
    cost: Cost
    detail: str
    raw_stdout: str


class AgentUnavailable(Exception):
    pass


class ProcessNotStopped(Exception):
    pass


class Agent(Protocol):
    name: AgentName

    def version(self) -> str: ...

    def run(self, job: AgentJob) -> AgentRun: ...

    def probe_outcome(self, job: AgentJob, run: AgentRun, probe_tool: str) -> ProbeOutcome: ...

    def fingerprint_inputs(self) -> bytes: ...


@dataclass(frozen=True)
class ProcessResult:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool


type RunFunction = Callable[[Sequence[str], Path, timedelta], ProcessResult]


def run_contained(
    argv: Sequence[str],
    cwd: Path,
    timeout: timedelta,
    env: Mapping[str, str] | None = None,
) -> ProcessResult:
    if not cwd.is_dir():
        raise NotADirectoryError(f"run folder is not a directory: {cwd}")
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except (FileNotFoundError, PermissionError) as error:
        raise AgentUnavailable(f"cannot start {argv[0]}: {error.strerror}") from error

    try:
        try:
            stdout, stderr = process.communicate(timeout=timeout.total_seconds())
        except subprocess.TimeoutExpired:
            stdout, stderr = _stop_group(process)
            return ProcessResult(None, _decode(stdout), _decode(stderr), timed_out=True)
        return ProcessResult(process.returncode, _decode(stdout), _decode(stderr), timed_out=False)
    finally:
        for pipe in (process.stdout, process.stderr):
            if pipe:
                pipe.close()


def _stop_group(process: subprocess.Popen[bytes]) -> tuple[bytes | None, bytes | None]:
    _signal_group(process, signal.SIGTERM)
    try:
        return process.communicate(timeout=KILL_GRACE.total_seconds())
    except subprocess.TimeoutExpired:
        pass
    _signal_group(process, signal.SIGKILL)
    try:
        output = process.communicate(timeout=KILL_GRACE.total_seconds())
    except subprocess.TimeoutExpired as stuck:
        output = (stuck.stdout, stuck.stderr)
    if process.poll() is None:
        raise ProcessNotStopped(f"process {process.pid} is still running after SIGKILL")
    return output


def _signal_group(process: subprocess.Popen[bytes], sig: signal.Signals) -> None:
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError as error:
        # macOS reports a group holding only a dead, unreaped leader this way; poll() reaps it.
        if process.poll() is None:
            raise ProcessNotStopped(f"cannot signal process {process.pid}: {error.strerror}") from error


def _decode(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", errors="replace")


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
    except (ValueError, RecursionError):
        return raw
    if not isinstance(parsed, dict):
        return raw
    servers = cast(dict[str, Any], parsed).get("mcpServers")
    return json.dumps(servers, sort_keys=True, separators=(",", ":")).encode()
