from pathlib import Path

import pytest

from engineering_factory.store import StateError, read_json, write_json_atomic


def test_write_then_read_roundtrip(tmp_path: Path) -> None:
    write_json_atomic(tmp_path / "a.json", {"x": 1})
    assert read_json(tmp_path / "a.json") == {"x": 1}


def test_write_replaces_existing_file(tmp_path: Path) -> None:
    write_json_atomic(tmp_path / "a.json", {"x": 1})
    write_json_atomic(tmp_path / "a.json", {"x": 2})
    assert read_json(tmp_path / "a.json") == {"x": 2}


def test_missing_file_reads_none(tmp_path: Path) -> None:
    assert read_json(tmp_path / "none.json") is None


def test_corrupt_file_raises_state_error(tmp_path: Path) -> None:
    (tmp_path / "a.json").write_text("{not json")
    with pytest.raises(StateError, match="a.json"):
        read_json(tmp_path / "a.json")


def test_unreadable_file_raises_state_error(tmp_path: Path) -> None:
    (tmp_path / "a.json").mkdir()
    with pytest.raises(StateError, match="a.json"):
        read_json(tmp_path / "a.json")


def test_atomic_write_leaves_no_temp_files(tmp_path: Path) -> None:
    write_json_atomic(tmp_path / "a.json", [1])
    assert [f.name for f in tmp_path.iterdir()] == ["a.json"]


def test_failed_write_keeps_old_file_and_leaves_no_temp_files(tmp_path: Path) -> None:
    write_json_atomic(tmp_path / "a.json", {"x": 1})
    with pytest.raises(TypeError):
        write_json_atomic(tmp_path / "a.json", {"x": object()})
    assert read_json(tmp_path / "a.json") == {"x": 1}
    assert [f.name for f in tmp_path.iterdir()] == ["a.json"]
