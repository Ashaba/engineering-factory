import os
import signal
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest
from fakes import install_fake

from engineering_factory import agents
from engineering_factory.agents import ADAPTERS, agent_for, default_agent_config
from engineering_factory.agents.base import AgentUnavailable, ProcessNotStopped, mcp_servers_bytes, run_contained
from engineering_factory.config import AgentConfig
from engineering_factory.types import AgentName


def pid_alive(pid: int) -> bool:
    """True while the process exists and is not a zombie; polls briefly so a killed child can finish dying."""
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        if not state or state.startswith("Z"):
            return False
        time.sleep(0.05)
    return True


def test_captures_output(tmp_path: Path):
    r = run_contained(["sh", "-c", "echo hi; echo err >&2"], tmp_path, timedelta(seconds=5))
    assert (r.returncode, r.stdout, r.stderr, r.timed_out) == (0, "hi\n", "err\n", False)


def test_nonzero_exit_is_reported(tmp_path: Path):
    r = run_contained(["sh", "-c", "exit 3"], tmp_path, timedelta(seconds=5))
    assert (r.returncode, r.timed_out) == (3, False)


def test_timeout_kills_process_group(tmp_path: Path):
    script = "sleep 60 & echo $! > child.pid; wait"
    r = run_contained(["sh", "-c", script], tmp_path, timedelta(seconds=1))
    assert r.timed_out and not pid_alive(int((tmp_path / "child.pid").read_text()))


def test_timeout_reports_no_exit_code_and_keeps_captured_output(tmp_path: Path):
    r = run_contained(["sh", "-c", "echo before; echo oops >&2; sleep 60"], tmp_path, timedelta(seconds=1))
    assert (r.returncode, r.stdout, r.stderr, r.timed_out) == (None, "before\n", "oops\n", True)


def test_process_ignoring_sigterm_is_killed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("engineering_factory.agents.base.KILL_GRACE", timedelta(seconds=0.2))
    script = "trap '' TERM; sleep 60 & echo $! > child.pid; wait"
    r = run_contained(["sh", "-c", script], tmp_path, timedelta(seconds=1))
    assert r.timed_out and not pid_alive(int((tmp_path / "child.pid").read_text()))


def test_stuck_pipe_cannot_hang_the_caller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("engineering_factory.agents.base.KILL_GRACE", timedelta(seconds=0.2))
    code = (
        "import subprocess, time\n"
        "escaped = subprocess.Popen(['sleep', '30'], start_new_session=True)\n"
        "open('escaped.pid', 'w').write(str(escaped.pid))\n"
        "time.sleep(60)\n"
    )
    started = time.monotonic()
    try:
        r = run_contained([sys.executable, "-c", code], tmp_path, timedelta(seconds=1))
    finally:
        os.kill(int((tmp_path / "escaped.pid").read_text()), signal.SIGKILL)
    assert r.timed_out and time.monotonic() - started < 3


@pytest.fixture
def unstoppable(monkeypatch: pytest.MonkeyPatch):
    """Replace os.killpg and kill the real process groups at teardown, so a test can fake a failing signal."""
    real_killpg = os.killpg
    groups: list[int] = []

    def install(replacement):
        def fake_killpg(pgid: int, sig: int) -> None:
            groups.append(pgid)
            replacement(real_killpg, pgid, sig)

        monkeypatch.setattr(os, "killpg", fake_killpg)

    yield install
    for pgid in groups:
        try:
            real_killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def test_permission_error_on_live_leader_is_reported(tmp_path: Path, unstoppable):
    def refuse(real_killpg, pgid, sig):
        raise PermissionError(1, "Operation not permitted")

    unstoppable(refuse)
    with pytest.raises(ProcessNotStopped, match="cannot signal"):
        run_contained(["sleep", "60"], tmp_path, timedelta(seconds=0.5))


def test_permission_error_after_the_leader_died_is_not_an_error(tmp_path: Path, unstoppable):
    def kill_then_refuse(real_killpg, pgid, sig):
        real_killpg(pgid, signal.SIGKILL)
        assert not pid_alive(pgid)  # dead but unreaped, as on macOS
        raise PermissionError(1, "Operation not permitted")

    unstoppable(kill_then_refuse)
    r = run_contained(["sleep", "60"], tmp_path, timedelta(seconds=0.5))
    assert r.timed_out


def test_process_still_alive_after_sigkill_is_reported_without_hanging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unstoppable
):
    monkeypatch.setattr("engineering_factory.agents.base.KILL_GRACE", timedelta(seconds=0.2))
    unstoppable(lambda real_killpg, pgid, sig: None)
    started = time.monotonic()
    with pytest.raises(ProcessNotStopped, match="still running"):
        run_contained(["sleep", "60"], tmp_path, timedelta(seconds=0.5))
    assert time.monotonic() - started < 3


def test_output_is_decoded_leniently(tmp_path: Path):
    r = run_contained(["sh", "-c", "printf 'a\\377b'"], tmp_path, timedelta(seconds=5))
    assert r.stdout == "a�b"


def test_missing_command_raises(tmp_path: Path):
    with pytest.raises(AgentUnavailable, match="no-such-agent-x"):
        run_contained(["no-such-agent-x"], tmp_path, timedelta(seconds=1))


def test_missing_run_folder_is_not_reported_as_an_unavailable_agent(tmp_path: Path):
    missing = tmp_path / "no-such-run-folder"
    with pytest.raises(NotADirectoryError, match="no-such-run-folder"):
        run_contained(["sh", "-c", "true"], missing, timedelta(seconds=1))


def test_run_folder_that_is_a_file_raises(tmp_path: Path):
    (tmp_path / "a-file").write_text("")
    with pytest.raises(NotADirectoryError, match="a-file"):
        run_contained(["sh", "-c", "true"], tmp_path / "a-file", timedelta(seconds=1))


def test_not_executable_command_raises(tmp_path: Path):
    (tmp_path / "not-runnable").write_text("#!/bin/sh\n")
    with pytest.raises(AgentUnavailable, match="not-runnable"):
        run_contained([str(tmp_path / "not-runnable")], tmp_path, timedelta(seconds=1))


def test_stdin_is_closed(tmp_path: Path):
    r = run_contained(["sh", "-c", "cat; echo done"], tmp_path, timedelta(seconds=2))
    assert r.stdout == "done\n"


def test_env_is_passed_and_fake_is_found_first_on_path(tmp_path: Path):
    env = install_fake(tmp_path, "fake-agent", "echo fake ran")
    r = run_contained(["fake-agent"], tmp_path, timedelta(seconds=5), env=env)
    assert r.stdout == "fake ran\n"


def test_default_config_for_every_agent():
    assert all(default_agent_config(n).name is n for n in AgentName)


def test_default_config_values():
    assert default_agent_config(AgentName.CLAUDE_CODE) == AgentConfig(AgentName.CLAUDE_CODE, "sonnet", 40, 15)
    assert default_agent_config(AgentName.DEVIN) == AgentConfig(AgentName.DEVIN, "sonnet", 0, 15)


def test_agent_for_uses_the_registered_adapter(monkeypatch: pytest.MonkeyPatch):
    cfg = default_agent_config(AgentName.CLAUDE_CODE)
    sentinel = object()
    monkeypatch.setitem(ADAPTERS, AgentName.CLAUDE_CODE, lambda received: (received, sentinel))
    assert agent_for(cfg) == (cfg, sentinel)


def test_agent_for_unregistered_agent_names_it(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(agents, "ADAPTERS", {})
    with pytest.raises(AgentUnavailable, match="devin"):
        agent_for(default_agent_config(AgentName.DEVIN))


def test_mcp_servers_bytes_returns_raw_bytes_for_nesting_too_deep_to_parse(tmp_path):
    config = tmp_path / "config.json"
    config.write_text("[" * 100000)

    assert mcp_servers_bytes(config) == b"[" * 100000
