import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from engineering_factory.paths import FactoryPaths

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "scrub_check.py"


def hits(tmp_path: Path, text: str, words: Path | None = None) -> list[str]:
    target = tmp_path / "f.md"
    target.write_text(text)
    command = [sys.executable, str(SCRIPT)]
    if words is not None:
        command += ["--words", str(words)]
    result = subprocess.run([*command, str(target)], capture_output=True, text=True)
    reasons = [line.rsplit(": ", 1)[1] for line in result.stdout.splitlines()]
    assert result.returncode == (1 if reasons else 0), result.stderr
    return reasons


def test_real_looking_slack_id_fails(tmp_path):
    assert hits(tmp_path, "owner = 'U06" + "AB12CD9E'") == ["slack-id"]


def test_all_zero_slack_id_passes(tmp_path):
    assert hits(tmp_path, "owner = 'U0000000000'") == []


def test_uppercase_word_is_not_an_id(tmp_path):
    assert hits(tmp_path, "see CONTRIBUTING") == []


def test_url_host_outside_allowlist_fails(tmp_path):
    assert hits(tmp_path, "https:" + "//intra.corp.biz/x") == ["host"]


def test_allowlisted_hosts_pass(tmp_path):
    assert hits(tmp_path, "https://github.com/a https://example.slack.com/b https://docs.devin.ai/c") == []


def test_scheme_without_a_host_in_prose_passes(tmp_path):
    assert hits(tmp_path, "the link must be `https:" + "//` and stays inside the allowlist") == []


def test_allowlisted_name_before_userinfo_separator_fails(tmp_path):
    assert hits(tmp_path, "https:" + "//github.com@" + "intra.corp.biz/x") == ["host"]


def test_query_string_cannot_hide_a_host_behind_an_allowlisted_name(tmp_path):
    assert hits(tmp_path, "https:" + "//intra.corp.biz?x=a@github.com") == ["host"]
    assert hits(tmp_path, "https:" + "//intra.corp.biz#a@github.com") == ["host"]


def test_missing_words_file_is_an_error_not_a_clean_scan(tmp_path):
    target = tmp_path / "f.md"
    target.write_text("nothing to see")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--words", str(tmp_path / "typo.txt"), str(target)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "typo.txt" in result.stderr


def test_home_path_fails(tmp_path):
    assert hits(tmp_path, "/Users" + "/alice/x and /home" + "/bob/y") == ["home-path", "home-path"]


def test_private_word_fails_only_with_words_file(tmp_path):
    words = tmp_path / "words.txt"
    words.write_text("acmecorp\n")
    assert hits(tmp_path, "built at AcmeCorp") == []
    assert hits(tmp_path, "built at AcmeCorp", words=words) == ["private-word"]


def load_script():
    spec = importlib.util.spec_from_file_location("scrub_check", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("env", [{}, {"ENGINEERING_FACTORY_HOME": "/somewhere/else"}, {"ENGINEERING_FACTORY_HOME": ""}])
def test_words_file_is_the_one_the_factory_uses(env):
    assert load_script().default_words_file(env) == FactoryPaths.from_env(env).scrub_words


def test_words_file_follows_the_environment_variable(tmp_path, monkeypatch):
    (tmp_path / "scrub-words.txt").write_text("acmecorp\n")
    target = tmp_path / "f.md"
    target.write_text("built at AcmeCorp")
    env = {**os.environ, "ENGINEERING_FACTORY_HOME": str(tmp_path)}
    result = subprocess.run([sys.executable, str(SCRIPT), str(target)], capture_output=True, text=True, env=env)
    assert result.returncode == 1
    assert result.stdout.endswith("private-word\n")
