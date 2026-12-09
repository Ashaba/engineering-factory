import re

CREDENTIAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github token", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}")),
    ("github token", re.compile(r"github_pat_[A-Za-z0-9_]{22,}")),
    ("slack token", re.compile(r"xoxe(?:\.xox[a-z])?-[A-Za-z0-9-]{10,}")),
    ("slack token", re.compile(r"xox[abposr]-[A-Za-z0-9-]{10,}")),
    ("slack token", re.compile(r"xapp-[A-Za-z0-9-]{10,}")),
    ("aws access key id", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("bearer token", re.compile(r"\bbearer\s+[A-Za-z0-9._~+/=-]{20,}", re.IGNORECASE)),
)


def credential_kind(text: str) -> str | None:
    return next((kind for kind, pattern in CREDENTIAL_PATTERNS if pattern.search(text)), None)


def redact_credentials(text: str) -> str:
    for kind, pattern in CREDENTIAL_PATTERNS:
        text = pattern.sub(f"<{kind}>", text)
    return text
