"""Fail when a tracked file holds data that must stay on the owner's machine.

Stdlib only and Python 3.9 compatible, so it runs under any system python3.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORDS_FILE_NAME = "scrub-words.txt"
SKIPPED_FILE_NAMES = {"uv.lock"}
ALLOWED_HOSTS = (
    "github.com",
    "slack.com",
    "example.com",
    "devin.ai",
    "claude.com",
    "anthropic.com",
    "python.org",
    "astral.sh",
    "localhost",
    "127.0.0.1",
)

SLACK_ID = re.compile(r"\b[CUWSG](?=[A-Z0-9]*[0-9])[A-Z0-9]{8,}\b")
PLACEHOLDER_SLACK_ID = re.compile(r"^[CUWSG]0+$")
URL_HOST = re.compile(r"https?://(?:[^/?#\s@\"'<>)]*@)?([A-Za-z0-9.-]+)")
HOME_PATH = re.compile(r"(?:/Users|/home)/[a-z][a-z0-9._-]*")
CI_HOME_PATH = "/home/runner"


def default_words_file(env=os.environ):
    """Where the private word list lives: the same folder the factory uses (see FactoryPaths.scrub_words)."""
    configured = env.get("ENGINEERING_FACTORY_HOME")
    home = Path(configured) if configured else Path.home() / ".config" / "engineering-factory"
    return home / WORDS_FILE_NAME


def slack_id_hits(line: str) -> list[str]:
    return ["slack-id" for match in SLACK_ID.finditer(line) if not PLACEHOLDER_SLACK_ID.match(match.group())]


def host_hits(line: str) -> list[str]:
    hits: list[str] = []
    for match in URL_HOST.finditer(line):
        host = match.group(1).lower()
        if not any(host == allowed or host.endswith("." + allowed) for allowed in ALLOWED_HOSTS):
            hits.append("host")
    return hits


def home_path_hits(line: str) -> list[str]:
    return ["home-path" for match in HOME_PATH.finditer(line) if match.group() != CI_HOME_PATH]


def private_word_hits(words_pattern: re.Pattern[str] | None, line: str) -> list[str]:
    if words_pattern is None:
        return []
    return ["private-word" for _ in words_pattern.finditer(line)]


def load_words_pattern(words_file: Path) -> re.Pattern[str] | None:
    words = [word.strip() for word in words_file.read_text().splitlines() if word.strip()]
    if not words:
        return None
    return re.compile(r"\b(?:" + "|".join(re.escape(word) for word in words) + r")\b", re.IGNORECASE)


def read_text(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return None


def display_path(path: Path) -> Path:
    return path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path


def scan_file(path: Path, words_pattern: re.Pattern[str] | None) -> list[str]:
    text = read_text(path)
    if text is None or "\0" in text:
        return []
    findings: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        reasons = slack_id_hits(line) + host_hits(line) + home_path_hits(line) + private_word_hits(words_pattern, line)
        findings.extend(f"{display_path(path)}:{number}: {reason}" for reason in reasons)
    return findings


def tracked_files() -> list[Path]:
    listing = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, text=True, check=True
    ).stdout
    return [REPO_ROOT / name for name in listing.split("\0") if name]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--words", type=Path, help="file of private words, one per line; must exist when given")
    parser.add_argument("paths", nargs="*", type=Path, help="files to scan; default is every tracked file")
    args = parser.parse_args(argv)

    words_file: Path | None = args.words
    if words_file is None and default_words_file().is_file():
        words_file = default_words_file()
    if words_file is not None and not words_file.is_file():
        parser.error(f"words file not found: {words_file}")
    words_pattern = load_words_pattern(words_file) if words_file is not None else None
    paths = args.paths or tracked_files()
    findings = [
        finding
        for path in paths
        if path.name not in SKIPPED_FILE_NAMES and path.is_file()
        for finding in scan_file(path, words_pattern)
    ]
    for finding in findings:
        print(finding)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
