import json
import os
import tempfile
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, cast


class StateError(Exception):
    pass


def write_json_atomic(path: Path, data: object) -> None:
    write_text_atomic(path, json.dumps(data, indent=2))


def write_text_atomic(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as temp:
        temp_path = Path(temp.name)
        try:
            temp.write(text)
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


def stored_object(value: object, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise StateError(f"{where} must be an object")
    return cast(dict[str, Any], value)


def stored_list(value: object, where: str) -> list[Any]:
    if not isinstance(value, list):
        raise StateError(f"{where} must be a list")
    return cast(list[Any], value)


def stored_text(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise StateError(f"{where} must be a string")
    return value


def stored_time(value: object, where: str) -> datetime:
    try:
        moment = datetime.fromisoformat(stored_text(value, where))
    except ValueError as error:
        raise StateError(f"{where} is not an ISO 8601 time") from error
    if moment.utcoffset() is None:
        raise StateError(f"{where} has no time zone offset")
    return moment


def stored_enum[Choice: StrEnum](choices: type[Choice], value: object, where: str) -> Choice:
    try:
        return choices(value)
    except ValueError as error:
        allowed = ", ".join(choice.value for choice in choices)
        raise StateError(f"{where} must be one of: {allowed}") from error
