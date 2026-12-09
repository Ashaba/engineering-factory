import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from engineering_factory.types import AgentName, Cost

KILL_GRACE = timedelta(seconds=5)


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


def run_contained(
    argv: Sequence[str],
    cwd: Path,
    timeout: timedelta,
    env: Mapping[str, str] | None = None,
) -> ProcessResult:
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

    with process:
        try:
            stdout, stderr = process.communicate(timeout=timeout.total_seconds())
        except subprocess.TimeoutExpired:
            stdout, stderr = _stop_group(process)
            return ProcessResult(None, _decode(stdout), _decode(stderr), timed_out=True)
        return ProcessResult(process.returncode, _decode(stdout), _decode(stderr), timed_out=False)


def _stop_group(process: subprocess.Popen[bytes]) -> tuple[bytes | None, bytes | None]:
    _signal_group(process, signal.SIGTERM)
    try:
        return process.communicate(timeout=KILL_GRACE.total_seconds())
    except subprocess.TimeoutExpired:
        pass
    _signal_group(process, signal.SIGKILL)
    try:
        return process.communicate(timeout=KILL_GRACE.total_seconds())
    except subprocess.TimeoutExpired as stuck:
        return stuck.stdout, stuck.stderr


def _signal_group(process: subprocess.Popen[bytes], sig: signal.Signals) -> None:
    try:
        os.killpg(process.pid, sig)
    except (ProcessLookupError, PermissionError):
        # Nothing left to signal. macOS reports a group holding only a dead leader as PermissionError.
        pass


def _decode(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", errors="replace")
