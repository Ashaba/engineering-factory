import sys
from pathlib import Path
from types import ModuleType

import pytest

from engineering_factory.sources import (
    SOURCES_ROOT,
    OptionType,
    SourceError,
    SourceSpec,
    load_code_source,
    load_sources,
)
from engineering_factory.types import CollectsWith, ItemKind, SourceName

SLACK_TOML = """
name = "slack"
collects_with = "agent"
key_prefix = "slack:"
link_hosts = ["slack.example"]
owner_fields = ["slack_user_id"]

[kinds]
slack_ask = "Slack ask"
slack_mention = "Slack mention"

[options]
channel_limit = "integer"
channels = "string_list"
"""

GITHUB_TOML = """
name = "github"
collects_with = "code"
key_prefix = "github:"

[kinds]
github_review = "Review requested"
"""


def write_source(root: Path, folder: str, toml: str, files: tuple[str, ...] = ()) -> Path:
    path = root / folder
    path.mkdir(parents=True)
    (path / "source.toml").write_text(toml)
    for file in files:
        (path / file).write_text("")
    return path


def make_tree(root: Path) -> Path:
    write_source(root, "slack", SLACK_TOML, ("instructions.md",))
    write_source(root, "github", GITHUB_TOML, ("source.py",))
    return root


def test_loads_agent_and_code_sources(tmp_path: Path) -> None:
    specs = load_sources(make_tree(tmp_path))
    assert set(specs) == {"slack", "github"}
    assert specs[SourceName("slack")].collects_with is CollectsWith.AGENT
    assert specs[SourceName("github")].collects_with is CollectsWith.CODE


def test_kind_labels(tmp_path: Path) -> None:
    specs = load_sources(make_tree(tmp_path))
    assert specs[SourceName("slack")].kinds[ItemKind("slack_ask")] == "Slack ask"


def test_fields_are_read(tmp_path: Path) -> None:
    spec = load_sources(make_tree(tmp_path))[SourceName("slack")]
    assert spec.key_prefix == "slack:"
    assert spec.link_hosts == ("slack.example",)
    assert spec.owner_fields == ("slack_user_id",)
    assert spec.options == {"channel_limit": OptionType.INTEGER, "channels": OptionType.STRING_LIST}
    assert spec.folder == tmp_path / "slack"


def test_absent_link_hosts_owner_fields_and_options_default_to_empty(tmp_path: Path) -> None:
    spec = load_sources(make_tree(tmp_path))[SourceName("github")]
    assert spec.link_hosts == ()
    assert spec.owner_fields == ()
    assert spec.options == {}


def test_instructions_are_read_from_the_folder(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "slack" / "instructions.md").write_text("Look at mentions.")
    assert load_sources(tmp_path)[SourceName("slack")].instructions() == "Look at mentions."


def test_folder_name_must_match_name(tmp_path: Path) -> None:
    write_source(tmp_path, "other", SLACK_TOML, ("instructions.md",))
    with pytest.raises(SourceError, match="other.*name"):
        load_sources(tmp_path)


def test_agent_source_needs_instructions(tmp_path: Path) -> None:
    write_source(tmp_path, "slack", SLACK_TOML)
    with pytest.raises(SourceError, match="slack.*instructions.md"):
        load_sources(tmp_path)


def test_code_source_needs_source_py(tmp_path: Path) -> None:
    write_source(tmp_path, "github", GITHUB_TOML)
    with pytest.raises(SourceError, match="github.*source.py"):
        load_sources(tmp_path)


def test_kind_names_are_snake_case(tmp_path: Path) -> None:
    toml = SLACK_TOML.replace("slack_ask", '"Slack Ask"')
    write_source(tmp_path, "slack", toml, ("instructions.md",))
    with pytest.raises(SourceError, match="kind"):
        load_sources(tmp_path)


def test_kinds_must_not_be_empty(tmp_path: Path) -> None:
    toml = 'name = "github"\ncollects_with = "code"\nkey_prefix = "github:"\n[kinds]\n'
    write_source(tmp_path, "github", toml, ("source.py",))
    with pytest.raises(SourceError, match="kind"):
        load_sources(tmp_path)


def test_key_prefix_must_end_in_colon(tmp_path: Path) -> None:
    write_source(tmp_path, "slack", SLACK_TOML.replace('"slack:"', '"slack"'), ("instructions.md",))
    with pytest.raises(SourceError, match="key_prefix"):
        load_sources(tmp_path)


def test_unknown_option_type_rejects(tmp_path: Path) -> None:
    write_source(tmp_path, "slack", SLACK_TOML.replace('"integer"', '"float"'), ("instructions.md",))
    with pytest.raises(SourceError, match="option"):
        load_sources(tmp_path)


def test_unknown_collects_with_rejects(tmp_path: Path) -> None:
    write_source(tmp_path, "slack", SLACK_TOML.replace('"agent"', '"magic"'), ("instructions.md",))
    with pytest.raises(SourceError, match="collects_with"):
        load_sources(tmp_path)


def test_unknown_top_level_key_rejects(tmp_path: Path) -> None:
    write_source(tmp_path, "slack", 'surprise = "x"\n' + SLACK_TOML, ("instructions.md",))
    with pytest.raises(SourceError, match="slack.*unknown key surprise"):
        load_sources(tmp_path)


def test_missing_required_key_rejects(tmp_path: Path) -> None:
    write_source(tmp_path, "slack", SLACK_TOML.replace('key_prefix = "slack:"\n', ""), ("instructions.md",))
    with pytest.raises(SourceError, match="slack.*missing key key_prefix"):
        load_sources(tmp_path)


def test_invalid_toml_names_the_folder(tmp_path: Path) -> None:
    write_source(tmp_path, "slack", "name = ", ("instructions.md",))
    with pytest.raises(SourceError, match="slack"):
        load_sources(tmp_path)


def test_undecodable_toml_names_the_folder(tmp_path: Path) -> None:
    folder = write_source(tmp_path, "slack", "", ("instructions.md",))
    (folder / "source.toml").write_bytes(b"\xff\xfe\x00")
    with pytest.raises(SourceError, match="slack"):
        load_sources(tmp_path)


def test_folder_without_source_toml_is_ignored(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "__pycache__").mkdir()
    assert set(load_sources(tmp_path)) == {"slack", "github"}


def test_real_sources_folder_loads() -> None:
    load_sources(SOURCES_ROOT)


def test_load_code_source_returns_the_module_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = load_sources(make_tree(tmp_path))[SourceName("github")]
    module = ModuleType("engineering_factory.sources.github.source")
    marker = object()
    module.SOURCE = marker  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module.__name__, module)
    assert load_code_source(spec) is marker


def test_spec_is_frozen(tmp_path: Path) -> None:
    spec: SourceSpec = load_sources(make_tree(tmp_path))[SourceName("slack")]
    with pytest.raises(AttributeError):
        spec.key_prefix = "x:"  # type: ignore[misc]
