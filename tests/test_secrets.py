import pytest

from engineering_factory.secrets import credential_kind


@pytest.mark.parametrize(
    ("sample", "kind"),
    [
        ("ghp_" + "a" * 36, "github token"),
        ("github_pat_" + "A1b2" * 6, "github token"),
        ("xoxb-" + "1234567890-abcdef", "slack token"),
        ("xoxp-" + "1234567890-abcdef", "slack token"),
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
