import stat
from pathlib import Path

from engineering_factory.paths import FactoryPaths


def test_home_from_env(tmp_path: Path) -> None:
    paths = FactoryPaths.from_env({"ENGINEERING_FACTORY_HOME": str(tmp_path)})
    assert paths.home == tmp_path


def test_home_defaults_to_config_folder() -> None:
    paths = FactoryPaths.from_env({})
    assert paths.home == Path("~/.config/engineering-factory").expanduser()


def test_file_locations_sit_under_home(tmp_path: Path) -> None:
    paths = FactoryPaths(tmp_path)
    assert paths.machine_toml == tmp_path / "machine.toml"
    assert paths.state_dir == tmp_path / "state"
    assert paths.runs_dir == tmp_path / "runs"
    assert paths.scrub_words == tmp_path / "scrub-words.txt"
    assert paths.lock_file == tmp_path / "state" / "tick.lock"
    assert paths.ledger_file == tmp_path / "state" / "ledger.json"
    assert paths.spend_file == tmp_path / "state" / "spend.json"
    assert paths.tick_file == tmp_path / "state" / "tick.json"
    assert paths.selftest_file == tmp_path / "state" / "selftest.json"


def test_ensure_makes_private_folders(tmp_path: Path) -> None:
    paths = FactoryPaths(tmp_path / "f")
    paths.ensure()
    assert stat.S_IMODE(paths.home.stat().st_mode) == 0o700
    assert stat.S_IMODE(paths.state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(paths.runs_dir.stat().st_mode) == 0o700


def test_ensure_tightens_loose_folder(tmp_path: Path) -> None:
    paths = FactoryPaths(tmp_path)
    paths.state_dir.mkdir()
    paths.state_dir.chmod(0o755)
    paths.ensure()
    assert stat.S_IMODE(paths.state_dir.stat().st_mode) == 0o700
