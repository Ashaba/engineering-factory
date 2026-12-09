import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

PRIVATE_FOLDER_MODE = 0o700


@dataclass(frozen=True)
class FactoryPaths:
    home: Path

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "FactoryPaths":
        configured = env.get("ENGINEERING_FACTORY_HOME")
        home = Path(configured) if configured else Path("~/.config/engineering-factory").expanduser()
        return cls(home)

    @property
    def machine_toml(self) -> Path:
        return self.home / "machine.toml"

    @property
    def state_dir(self) -> Path:
        return self.home / "state"

    @property
    def runs_dir(self) -> Path:
        return self.home / "runs"

    @property
    def scrub_words(self) -> Path:
        return self.home / "scrub-words.txt"

    @property
    def lock_file(self) -> Path:
        return self.state_dir / "tick.lock"

    @property
    def ledger_file(self) -> Path:
        return self.state_dir / "ledger.json"

    @property
    def spend_file(self) -> Path:
        return self.state_dir / "spend.json"

    @property
    def tick_file(self) -> Path:
        return self.state_dir / "tick.json"

    @property
    def selftest_file(self) -> Path:
        return self.state_dir / "selftest.json"

    def ensure(self) -> None:
        for folder in (self.home, self.state_dir, self.runs_dir):
            folder.mkdir(mode=PRIVATE_FOLDER_MODE, parents=True, exist_ok=True)
            folder.chmod(PRIVATE_FOLDER_MODE)
