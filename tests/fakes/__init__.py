import os
import stat
from pathlib import Path


def install_fake(tmp_path: Path, name: str, script: str) -> dict[str, str]:
    """Write an executable shell script called `name` and return an env that finds it first on PATH."""
    fake_dir = tmp_path / "fake-bin"
    fake_dir.mkdir(exist_ok=True)
    fake = fake_dir / name
    fake.write_text(f"#!/bin/sh\n{script}\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return {**os.environ, "PATH": f"{fake_dir}{os.pathsep}{os.environ['PATH']}"}
