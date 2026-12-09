import pytest

from engineering_factory.secrets import credential_kind, redact_credentials


@pytest.mark.parametrize(
    ("sample", "kind"),
    [
        ("ghp_" + "a" * 36, "github token"),
        ("github_pat_" + "A1b2" * 6, "github token"),
        ("xoxb-" + "1234567890-abcdef", "slack token"),
        ("xoxp-" + "1234567890-abcdef", "slack token"),
        ("xapp-" + "1-A0000000000-1234567890-abcdef", "slack token"),
        ("xoxe-" + "1-abcdefghijklmnop", "slack token"),
        ("xoxe.xoxp-" + "1-abcdefghijklmnop", "slack token"),
        ("AKIA" + "ABCDEFGHIJKLMNOP", "aws access key id"),
        ("-----BEGIN " + "RSA PRIVATE KEY-----", "private key"),
        ("-----BEGIN " + "PRIVATE KEY-----", "private key"),
        ("Authorization: Bearer " + "x" * 30, "bearer token"),
    ],
)
def test_finds_credential(sample: str, kind: str) -> None:
    assert credential_kind(f"please use {sample} for it") == kind


@pytest.mark.parametrize(
    "prose",
    [
        "Answer the question about the deploy window",
        "Reply to the bearer of the news",
        "Rotate the ghp_ token",
        "DM with the platform team about AKIA keys",
    ],
)
def test_ordinary_prose_has_no_credential(prose: str) -> None:
    assert credential_kind(prose) is None


def test_redact_replaces_each_credential_with_its_kind() -> None:
    text = "a ghp_" + "a" * 36 + " b xoxb-" + "1" * 12
    assert redact_credentials(text) == "a <github token> b <slack token>"


def test_redact_leaves_prose_alone() -> None:
    assert redact_credentials("nothing to hide") == "nothing to hide"


@pytest.mark.parametrize("token", ["xapp-" + "1-A0000000000-1234567890-abcdef", "xoxe.xoxp-" + "1-abcdefghijklmnop"])
def test_redact_replaces_the_whole_slack_app_or_refresh_token(token: str) -> None:
    assert redact_credentials(f"a {token} b") == "a <slack token> b"
