import argparse
import sys
from collections.abc import Sequence

from engineering_factory.paths import FactoryPaths
from engineering_factory.tick import TickOutcome, run_tick


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="engineering-factory")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("tick", help="check every source that is due and save the results")
    args = parser.parse_args(argv)
    match args.command:
        case "tick":
            return tick()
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
