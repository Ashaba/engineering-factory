import argparse
import errno
import sys
from collections.abc import Sequence

from engineering_factory.config import ConfigError, load_config
from engineering_factory.doctor import run_doctor
from engineering_factory.onboard import onboard
from engineering_factory.page.server import make_server
from engineering_factory.paths import FactoryPaths
from engineering_factory.sources import SourceError, load_sources
from engineering_factory.tick import TickOutcome, run_tick
from engineering_factory.types import AgentName, CheckResult


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="engineering-factory")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("tick", help="check every source that is due and save the results")
    commands.add_parser("serve", help="show the status page on 127.0.0.1")
    onboard_parser = commands.add_parser("onboard", help="add an agent to this machine and self-test it")
    onboard_parser.add_argument("agent", choices=[name.value for name in AgentName])
    commands.add_parser("doctor", help="check this machine's setup")
    args = parser.parse_args(argv)
    match args.command:
        case "tick":
            return tick()
        case "serve":
            return serve()
        case "onboard":
            return onboard(AgentName(args.agent), FactoryPaths.from_env())
        case "doctor":
            return doctor()
        case _:
            parser.error(f"unknown command {args.command!r}")


def tick() -> int:
    record = run_tick(FactoryPaths.from_env())
    if record is None:
        print("another tick is running; nothing to do", file=sys.stderr)
        return 0
    summary = f"tick {record.outcome}"
    print(f"{summary}: {record.detail}" if record.detail else summary, file=sys.stderr)
    match record.outcome:
        case TickOutcome.OK | TickOutcome.PARTIAL:
            return 0
        case TickOutcome.FAILED:
            return 1


def serve() -> int:
    paths = FactoryPaths.from_env()
    try:
        port = load_config(paths.machine_toml, load_sources()).page_port
    except (ConfigError, SourceError) as error:
        print(error, file=sys.stderr)
        return 1
    try:
        server = make_server(paths, port)
    except OSError as error:
        if error.errno != errno.EADDRINUSE:
            raise
        print(f"port {port} is in use", file=sys.stderr)
        return 1
    with server:
        print(f"serving http://127.0.0.1:{port}/", file=sys.stderr)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


def doctor() -> int:
    checks = run_doctor(FactoryPaths.from_env())
    for check in checks:
        print(check.line())
    return 0 if all(check.result is CheckResult.PASS for check in checks) else 1
