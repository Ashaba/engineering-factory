from dataclasses import dataclass
from enum import StrEnum
from typing import NewType


class AgentName(StrEnum):
    CLAUDE_CODE = "claude-code"
    DEVIN = "devin"


class ReportStatus(StrEnum):
    CHECKED = "checked"
    FAILED = "failed"


class FailReason(StrEnum):
    TOOL_ERROR = "tool_error"
    AUTH_REQUIRED = "auth_required"
    TOOL_DENIED = "tool_denied"
    TIMEOUT = "timeout"
    OTHER = "other"
    PERSONA_MISSING = "persona_missing"
    MONTHLY_LIMIT = "monthly_limit"
    AGENT_NOT_VERIFIED = "agent_not_verified"


AGENT_REASONS = frozenset(
    {
        FailReason.TOOL_ERROR,
        FailReason.AUTH_REQUIRED,
        FailReason.TOOL_DENIED,
        FailReason.TIMEOUT,
        FailReason.OTHER,
    }
)


class ReportedState(StrEnum):
    WAITING = "waiting"
    RESOLVED = "resolved"


class ItemState(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"
    AGED_OUT = "aged_out"


class RowState(StrEnum):
    WAITING = "waiting"
    NOT_RECHECKED = "not_rechecked"
    AGED_OUT = "aged_out"


class CollectsWith(StrEnum):
    AGENT = "agent"
    CODE = "code"


class CheckResult(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    COULD_NOT_CHECK = "could_not_check"


SourceName = NewType("SourceName", str)
ItemKind = NewType("ItemKind", str)


@dataclass(frozen=True)
class Known:
    usd: float


@dataclass(frozen=True)
class Unknown:
    pass


type Cost = Known | Unknown
