import importlib
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

from engineering_factory.report import SourceReport
from engineering_factory.types import CollectsWith, ItemKind, SourceName

if TYPE_CHECKING:
    from engineering_factory.collect import CollectContext

SOURCES_ROOT = Path(__file__).parent
SOURCE_TOML = "source.toml"
INSTRUCTIONS_FILE = "instructions.md"
CODE_SOURCE_FILE = "source.py"
IDENTIFIER = re.compile(r"[a-z][a-z0-9_]*")
REQUIRED_KEYS = frozenset({"name", "collects_with", "key_prefix", "kinds"})
OPTIONAL_KEYS = frozenset({"link_hosts", "owner_fields", "options"})


class SourceError(Exception):
    pass


class OptionType(StrEnum):
    STRING = "string"
    STRING_LIST = "string_list"
    INTEGER = "integer"


@dataclass(frozen=True)
class SourceSpec:
    name: SourceName
    collects_with: CollectsWith
    key_prefix: str
    folder: Path
    kinds: Mapping[ItemKind, str]
    link_hosts: tuple[str, ...]
    owner_fields: tuple[str, ...]
    options: Mapping[str, OptionType]

    def instructions(self) -> str:
        return (self.folder / INSTRUCTIONS_FILE).read_text()


class CodeSource(Protocol):
    def collect(self, ctx: "CollectContext") -> SourceReport: ...


def load_sources(root: Path = SOURCES_ROOT) -> dict[SourceName, SourceSpec]:
    folders = sorted(child for child in root.iterdir() if (child / SOURCE_TOML).is_file())
    specs = [_load_spec(folder) for folder in folders]
    return {spec.name: spec for spec in specs}


def load_code_source(spec: SourceSpec) -> CodeSource:
    module = importlib.import_module(f"engineering_factory.sources.{spec.name}.source")
    return module.SOURCE


def _load_spec(folder: Path) -> SourceSpec:
    try:
        raw = tomllib.loads((folder / SOURCE_TOML).read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise SourceError(f"{folder.name}: cannot read {SOURCE_TOML}: {error}") from error

    unknown = sorted(raw.keys() - REQUIRED_KEYS - OPTIONAL_KEYS)
    missing = sorted(REQUIRED_KEYS - raw.keys())
    if unknown:
        raise SourceError(f"{folder.name}: unknown key {', '.join(unknown)} in {SOURCE_TOML}")
    if missing:
        raise SourceError(f"{folder.name}: missing key {', '.join(missing)} in {SOURCE_TOML}")

    name = _text(folder, "name", raw["name"])
    if name != folder.name or not IDENTIFIER.fullmatch(name):
        raise SourceError(f"{folder.name}: name {name!r} must match the folder name and be snake_case")

    collects_with = _collects_with(folder, raw["collects_with"])
    key_prefix = _text(folder, "key_prefix", raw["key_prefix"])
    if not key_prefix.endswith(":"):
        raise SourceError(f"{folder.name}: key_prefix {key_prefix!r} must end in ':'")

    spec = SourceSpec(
        name=SourceName(name),
        collects_with=collects_with,
        key_prefix=key_prefix,
        folder=folder,
        kinds=_kinds(folder, raw["kinds"]),
        link_hosts=_text_list(folder, "link_hosts", raw.get("link_hosts", [])),
        owner_fields=_text_list(folder, "owner_fields", raw.get("owner_fields", [])),
        options=_options(folder, raw.get("options", {})),
    )
    _require_source_file(spec)
    return spec


def _require_source_file(spec: SourceSpec) -> None:
    match spec.collects_with:
        case CollectsWith.AGENT:
            required = INSTRUCTIONS_FILE
        case CollectsWith.CODE:
            required = CODE_SOURCE_FILE
    if not (spec.folder / required).is_file():
        raise SourceError(f"{spec.folder.name}: a {spec.collects_with} source needs {required}")


def _collects_with(folder: Path, value: object) -> CollectsWith:
    try:
        return CollectsWith(value)
    except ValueError as error:
        raise SourceError(f"{folder.name}: collects_with {value!r} must be 'agent' or 'code'") from error


def _kinds(folder: Path, value: object) -> dict[ItemKind, str]:
    table = _table(folder, "kinds", value)
    if not table:
        raise SourceError(f"{folder.name}: [kinds] must list at least one kind")
    for kind, label in table.items():
        if not IDENTIFIER.fullmatch(kind):
            raise SourceError(f"{folder.name}: kind {kind!r} must be snake_case")
        _text(folder, f"kind {kind}", label)
    return {ItemKind(kind): label for kind, label in table.items()}


def _options(folder: Path, value: object) -> dict[str, OptionType]:
    table = _table(folder, "options", value)
    options: dict[str, OptionType] = {}
    for option, type_name in table.items():
        try:
            options[option] = OptionType(type_name)
        except ValueError as error:
            raise SourceError(f"{folder.name}: option {option!r} has unknown type {type_name!r}") from error
    return options


def _table(folder: Path, label: str, value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SourceError(f"{folder.name}: {label} must be a table")
    return {str(key): item for key, item in value.items()}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]


def _text(folder: Path, label: str, value: object) -> str:
    if not isinstance(value, str) or not value:
        raise SourceError(f"{folder.name}: {label} must be a non-empty string")
    return value


def _text_list(folder: Path, label: str, value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise SourceError(f"{folder.name}: {label} must be a list of strings")
    return tuple(_text(folder, label, item) for item in cast(list[object], value))
