import json
import os
import tempfile
from pathlib import Path


class StateError(Exception):
    pass


def write_json_atomic(path: Path, data: object) -> None:
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as temp:
        temp_path = Path(temp.name)
        try:
            json.dump(data, temp, indent=2)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temp_path, path)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise


def read_json(path: Path) -> object | None:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise StateError(f"cannot read state file {path}: {error}") from error
