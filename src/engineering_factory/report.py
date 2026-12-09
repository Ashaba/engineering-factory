import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from urllib.parse import urlsplit

from engineering_factory.secrets import credential_kind, redact_credentials
from engineering_factory.types import AGENT_REASONS, CollectsWith, FailReason, ItemKind, ReportedState, ReportStatus

SCHEMA_VERSION = 1
MAX_ITEMS = 200
MAX_KEY = 300
MAX_PLACE = 80
MAX_NOTE = 200
MAX_LINK = 2000
FUTURE_TOLERANCE = timedelta(minutes=5)
EARLIEST = datetime(2000, 1, 1, tzinfo=UTC)

UNPRINTABLE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
EM_DASH = "—"
HOSTNAME = re.compile(r"[a-z0-9.-]+")
URL_CHARACTERS = re.compile(r"[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+")
SHOWN_LIMIT = 40
PLACE_FORBIDDEN = ("://", "www.", "@")
SLACK_WEBHOOK_HOST = "hooks.slack.com"
SLACK_WEBHOOK_PATH = "/services/"

COMMON_KEYS = frozenset({"schema", "status", "checked_at"})
CHECKED_KEYS = COMMON_KEYS | {"items"}
FAILED_KEYS = COMMON_KEYS | {"reason", "failure_detail"}
ITEM_KEYS = frozenset(
    {"key", "item_kind", "link", "place", "waiting_since", "last_activity_at", "state", "needed_action"}
)


class InvalidReport(Exception):
    pass


@dataclass(frozen=True)
class Item:
    key: str
    item_kind: ItemKind
    link: str | None
    place: str
    waiting_since: datetime
    last_activity_at: datetime
    state: ReportedState
    needed_action: str


@dataclass(frozen=True)
class Checked:
    checked_at: datetime
    items: tuple[Item, ...]


@dataclass(frozen=True)
class Failed:
    checked_at: datetime
    reason: FailReason
    detail: str


type SourceReport = Checked | Failed


@dataclass(frozen=True)
class ReportRules:
    key_prefix: str
    kinds: frozenset[ItemKind]
    link_hosts: tuple[str, ...]
    collects_with: CollectsWith


def is_printable(text: str) -> bool:
    return all(unicodedata.category(char) not in UNPRINTABLE_CATEGORIES for char in text)


def shown(agent_text: str) -> str:
    return one_line(agent_text, SHOWN_LIMIT)


def one_line(text: str, limit: int = 200) -> str:
    collapsed = " ".join(text.split())
    printable = "".join(char for char in collapsed if is_printable(char)).replace(EM_DASH, "-")
    return redact_credentials(printable)[:limit].rstrip()


def parse_report(text: str, rules: ReportRules, returned_at: datetime) -> SourceReport:
    body = parse_object(strip_fence(text))
    status = body.get("status")
    match status:
        case ReportStatus.CHECKED:
            return parse_checked(body, rules, returned_at)
        case ReportStatus.FAILED:
            return parse_failed(body, returned_at)
        case _:
            raise InvalidReport(f"status must be '{ReportStatus.CHECKED}' or '{ReportStatus.FAILED}'")


def validate_items(items: Sequence[Item], rules: ReportRules, returned_at: datetime) -> None:
    if len(items) > MAX_ITEMS:
        raise InvalidReport(f"items: at most {MAX_ITEMS} items are allowed, got {len(items)}")
    for index, item in enumerate(items):
        validate_item(item, rules, returned_at, f"items[{index}]")


def strip_fence(text: str) -> str:
    stripped = text.strip()
    lines = stripped.split("\n")
    if len(lines) >= 3 and lines[0].strip() in ("```json", "```") and lines[-1].strip() == "```":
        return "\n".join(lines[1:-1])
    return stripped


def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InvalidReport(f"duplicate key '{shown(key)}'")
        result[key] = value
    return result


def parse_object(text: str) -> dict[str, Any]:
    try:
        parsed: Any = json.loads(text, object_pairs_hook=reject_duplicate_keys)
    except (ValueError, RecursionError) as error:
        raise InvalidReport("the report is not a JSON object") from error
    if not isinstance(parsed, dict):
        raise InvalidReport("the report is not a JSON object")
    return cast(dict[str, Any], parsed)


def require_keys(body: dict[str, Any], expected: frozenset[str], where: str) -> None:
    for key in sorted(body.keys() - expected):
        raise InvalidReport(f"{where}: unexpected key '{shown(key)}'")
    for key in sorted(expected - body.keys()):
        raise InvalidReport(f"{where}: missing key '{key}'")


def require_schema(body: dict[str, Any]) -> None:
    schema = body["schema"]
    if type(schema) is not int or schema != SCHEMA_VERSION:
        raise InvalidReport(f"schema must be {SCHEMA_VERSION}")


def require_string(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise InvalidReport(f"{field} must be a string")
    return value


def require_time(value: Any, field: str) -> datetime:
    try:
        return datetime.fromisoformat(require_string(value, field))
    except ValueError as error:
        raise InvalidReport(f"{field} is not an ISO 8601 time") from error


def parse_checked(body: dict[str, Any], rules: ReportRules, returned_at: datetime) -> Checked:
    require_keys(body, CHECKED_KEYS, "report")
    require_schema(body)
    checked_at = require_time(body["checked_at"], "checked_at")
    check_time(checked_at, "checked_at", returned_at)
    if not isinstance(body["items"], list):
        raise InvalidReport("items must be a list")
    items = tuple(parse_item(raw, f"items[{index}]") for index, raw in enumerate(cast(list[Any], body["items"])))
    validate_items(items, rules, returned_at)
    return Checked(checked_at, items)


def parse_failed(body: dict[str, Any], returned_at: datetime) -> Failed:
    require_keys(body, FAILED_KEYS, "report")
    require_schema(body)
    checked_at = require_time(body["checked_at"], "checked_at")
    check_time(checked_at, "checked_at", returned_at)
    reason = parse_reason(body["reason"])
    detail = require_string(body["failure_detail"], "failure_detail")
    check_text(detail, "failure_detail", MAX_NOTE)
    return Failed(checked_at, reason, detail)


def parse_reason(value: Any) -> FailReason:
    try:
        reason = FailReason(value)
    except ValueError as error:
        raise InvalidReport(f"reason must be one of: {allowed_reasons()}") from error
    if reason not in AGENT_REASONS:
        raise InvalidReport(f"reason must be one of: {allowed_reasons()}")
    return reason


def allowed_reasons() -> str:
    return ", ".join(sorted(AGENT_REASONS))


def parse_item(raw: Any, where: str) -> Item:
    if not isinstance(raw, dict):
        raise InvalidReport(f"{where} must be an object")
    body = cast(dict[str, Any], raw)
    require_keys(body, ITEM_KEYS, where)
    link = body["link"]
    return Item(
        key=require_string(body["key"], f"{where}.key"),
        item_kind=ItemKind(require_string(body["item_kind"], f"{where}.item_kind")),
        link=None if link is None else require_string(link, f"{where}.link"),
        place=require_string(body["place"], f"{where}.place"),
        waiting_since=require_time(body["waiting_since"], f"{where}.waiting_since"),
        last_activity_at=require_time(body["last_activity_at"], f"{where}.last_activity_at"),
        state=parse_state(body["state"], f"{where}.state"),
        needed_action=require_string(body["needed_action"], f"{where}.needed_action"),
    )


def parse_state(value: Any, field: str) -> ReportedState:
    try:
        return ReportedState(value)
    except ValueError as error:
        allowed = " or ".join(state.value for state in ReportedState)
        raise InvalidReport(f"{field} must be {allowed}") from error


def validate_item(item: Item, rules: ReportRules, returned_at: datetime, where: str) -> None:
    if item.item_kind not in rules.kinds:
        allowed = ", ".join(sorted(rules.kinds))
        raise InvalidReport(f"{where}.item_kind '{shown(item.item_kind)}' is not one of: {allowed}")
    check_text(item.key, f"{where}.key", MAX_KEY)
    if not item.key.startswith(rules.key_prefix) or item.key == rules.key_prefix:
        raise InvalidReport(f"{where}.key must start with '{rules.key_prefix}' and name an item after it")
    if item.link is not None:
        check_link(item.link, rules.link_hosts, f"{where}.link")
    check_text(item.place, f"{where}.place", MAX_PLACE)
    match rules.collects_with:
        case CollectsWith.AGENT:
            if any(forbidden in item.place.lower() for forbidden in PLACE_FORBIDDEN):
                raise InvalidReport(f"{where}.place must not hold a link or an @ mention")
        case CollectsWith.CODE:
            pass
    check_text(item.needed_action, f"{where}.needed_action", MAX_NOTE)
    check_time(item.waiting_since, f"{where}.waiting_since", returned_at)
    check_time(item.last_activity_at, f"{where}.last_activity_at", returned_at)


def check_text(text: str, field: str, limit: int) -> None:
    if len(text) > limit:
        raise InvalidReport(f"{field} is longer than {limit} characters")
    if not is_printable(text):
        raise InvalidReport(f"{field} must be one printable line")
    if EM_DASH in text:
        raise InvalidReport(f"{field} must not hold an em-dash")
    if (kind := credential_kind(text)) is not None:
        raise InvalidReport(f"{field} looks like it holds a credential ({kind})")


def check_link(link: str, link_hosts: tuple[str, ...], field: str) -> None:
    check_text(link, field, MAX_LINK)
    if not URL_CHARACTERS.fullmatch(link):
        raise InvalidReport(f"{field} must hold only URL characters")
    try:
        parts = urlsplit(link)
    except ValueError as error:
        raise InvalidReport(f"{field} is not a valid URL") from error
    if parts.scheme != "https":
        raise InvalidReport(f"{field} must start with https://")
    try:
        _ = parts.port
    except ValueError as error:
        raise InvalidReport(f"{field} has an invalid port") from error
    host = parts.hostname
    if parts.username is not None or parts.password is not None:
        raise InvalidReport(f"{field} must not hold a user name or password")
    if host is None or not HOSTNAME.fullmatch(host) or "" in host.split("."):
        raise InvalidReport(f"{field} has no valid host")
    if not any(host == allowed or host.endswith("." + allowed) for allowed in link_hosts):
        raise InvalidReport(f"{field} host '{shown(host)}' is not one of: {', '.join(link_hosts)}")
    if host == SLACK_WEBHOOK_HOST and parts.path.startswith(SLACK_WEBHOOK_PATH):
        raise InvalidReport(f"{field} looks like it holds a credential (slack webhook)")


def check_time(value: datetime, field: str, returned_at: datetime) -> None:
    if value.utcoffset() is None:
        raise InvalidReport(f"{field} has no time zone")
    if value < EARLIEST:
        raise InvalidReport(f"{field} is before {EARLIEST.year}")
    if value > returned_at + FUTURE_TOLERANCE:
        raise InvalidReport(f"{field} is after the run returned")
