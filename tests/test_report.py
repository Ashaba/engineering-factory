import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from engineering_factory.report import (
    EARLIEST,
    Checked,
    Failed,
    InvalidReport,
    Item,
    ReportRules,
    one_line,
    parse_report,
    validate_items,
)
from engineering_factory.secrets import credential_kind
from engineering_factory.types import CollectsWith, FailReason, ItemKind, ReportedState

T = datetime(2026, 12, 8, 15, 4, tzinfo=UTC)
NOW = datetime(2026, 12, 8, 15, 10, tzinfo=UTC)
RULES = ReportRules(
    "slack:", frozenset({ItemKind("slack_ask"), ItemKind("slack_mention")}), ("slack.com",), CollectsWith.AGENT
)


def good_item() -> dict[str, Any]:
    return {
        "key": "slack:C0000000000:1733670000.000100",
        "item_kind": "slack_ask",
        "link": "https://example.slack.com/archives/C0000000000/p1733670000000100",
        "place": "DM",
        "waiting_since": "2026-12-08T14:00:00+00:00",
        "last_activity_at": "2026-12-08T14:00:00+00:00",
        "state": "waiting",
        "needed_action": "Answer the question about the deploy window",
    }


def good() -> dict[str, Any]:
    return {"schema": 1, "status": "checked", "checked_at": T.isoformat(), "items": [good_item()]}


def failed(reason: str) -> dict[str, Any]:
    return {
        "schema": 1,
        "status": "failed",
        "checked_at": T.isoformat(),
        "reason": reason,
        "failure_detail": "sign-in needed",
    }


def with_item(**changes: Any) -> str:
    return json.dumps({**good(), "items": [{**good_item(), **changes}]})


def without_item(key: str) -> str:
    item = good_item()
    del item[key]
    return json.dumps({**good(), "items": [item]})


def many_items(count: int) -> str:
    return json.dumps({**good(), "items": [good_item()] * count})


def reject(text: str, fragment: str) -> None:
    with pytest.raises(InvalidReport) as error:
        parse_report(text, RULES, NOW)
    assert fragment in str(error.value)


def accepted(text: str) -> bool:
    return isinstance(parse_report(text, RULES, NOW), Checked)


def test_good_report_parses() -> None:
    report = parse_report(json.dumps(good()), RULES, NOW)
    assert isinstance(report, Checked)
    assert report.checked_at == T
    assert report.items == (
        Item(
            key="slack:C0000000000:1733670000.000100",
            item_kind=ItemKind("slack_ask"),
            link="https://example.slack.com/archives/C0000000000/p1733670000000100",
            place="DM",
            waiting_since=datetime(2026, 12, 8, 14, tzinfo=UTC),
            last_activity_at=datetime(2026, 12, 8, 14, tzinfo=UTC),
            state=ReportedState.WAITING,
            needed_action="Answer the question about the deploy window",
        ),
    )


def test_one_surrounding_fence_is_removed() -> None:
    assert accepted("```json\n" + json.dumps(good()) + "\n```")


def test_bare_fence_is_removed() -> None:
    assert accepted("  ```\n" + json.dumps(good()) + "\n```  \n")


def test_two_fences_reject() -> None:
    reject("```json\n```json\n" + json.dumps(good()) + "\n```\n```", "not a JSON object")


def test_text_around_json_rejects() -> None:
    reject("Here it is:\n" + json.dumps(good()), "not a JSON object")


def test_non_object_rejects() -> None:
    reject("[]", "not a JSON object")


def test_duplicate_key_rejects() -> None:
    reject('{"schema": 1, "schema": 1}', "duplicate key")


def test_extra_key_rejects() -> None:
    reject(with_item(extra="x"), "unexpected key")


def test_missing_key_rejects() -> None:
    reject(without_item("place"), "missing key 'place'")


def test_unknown_status_rejects() -> None:
    reject(json.dumps({**good(), "status": "done"}), "status")


def test_unknown_kind_rejects() -> None:
    reject(with_item(item_kind="jira_mention"), "item_kind")


def test_wrong_prefix_rejects() -> None:
    reject(with_item(key="github:x"), "key")


def test_bare_prefix_key_rejects() -> None:
    reject(with_item(key="slack:"), "key")


def test_long_key_rejects() -> None:
    reject(with_item(key="slack:" + "k" * 300), "key")


def test_non_string_field_rejects() -> None:
    reject(with_item(place=5), "place must be a string")


def test_resolved_state_passes() -> None:
    assert accepted(with_item(state="resolved"))


def test_unknown_state_rejects() -> None:
    reject(with_item(state="open"), "state")


def test_http_link_rejects() -> None:
    reject(with_item(link="http://x.slack.com/a"), "link")


def test_javascript_link_rejects() -> None:
    reject(with_item(link="javascript:alert(1)"), "link")


def test_link_host_suffix_passes() -> None:
    assert accepted(with_item(link="https://team.slack.com/archives/C0/p1"))


def test_link_host_equal_passes() -> None:
    assert accepted(with_item(link="https://slack.com/archives/C0/p1"))


def test_lookalike_host_rejects() -> None:
    reject(with_item(link="https:" + "//slack.com.evil.io/a"), "link")


def test_suffix_without_dot_rejects() -> None:
    reject(with_item(link="https:" + "//notslack.com/a"), "link")


def test_user_info_link_rejects() -> None:
    reject(with_item(link="https:" + "//slack.com@evil.io/a"), "link")


def test_backslash_host_rejects() -> None:
    reject(with_item(link="https:" + "//evil.io\\.slack.com/a"), "link")


def test_link_with_space_rejects() -> None:
    reject(with_item(link="https://team.slack.com/a b"), "link")


def test_long_link_rejects() -> None:
    reject(with_item(link="https://team.slack.com/" + "a" * 2000), "link")


def test_slack_webhook_link_rejects() -> None:
    reject(
        with_item(link="https://hooks.slack.com/services/T0000/B0000/abcdefghijkl"),
        "link looks like it holds a credential (slack webhook)",
    )


def test_null_link_passes() -> None:
    assert accepted(with_item(link=None))


def test_place_with_at_rejects() -> None:
    reject(with_item(place="DM with @ana"), "place")


def test_place_with_url_rejects() -> None:
    reject(with_item(place="see www.x"), "place")


def test_place_with_scheme_rejects() -> None:
    reject(with_item(place="see x" + "://y"), "place")


def code_item(place: str) -> Item:
    return Item(
        key="github:https://github.com/acme/www.example.com/pull/1",
        item_kind=ItemKind("github_review_request"),
        link="https://github.com/acme/www.example.com/pull/1",
        place=place,
        waiting_since=T,
        last_activity_at=T,
        state=ReportedState.WAITING,
        needed_action="Review the PR",
    )


CODE_RULES = ReportRules("github:", frozenset({ItemKind("github_review_request")}), ("github.com",), CollectsWith.CODE)


def test_a_code_source_place_may_look_like_a_link() -> None:
    validate_items([code_item("acme/www.example.com")], CODE_RULES, NOW)


def test_the_same_place_from_an_agent_is_rejected() -> None:
    agent_rules = replace(CODE_RULES, collects_with=CollectsWith.AGENT)
    with pytest.raises(InvalidReport, match="place must not hold a link or an @ mention"):
        validate_items([code_item("acme/www.example.com")], agent_rules, NOW)


def test_a_long_place_from_a_code_source_rejects() -> None:
    with pytest.raises(InvalidReport, match="place is longer than 80 characters"):
        validate_items([code_item("p" * 81)], CODE_RULES, NOW)


def test_long_place_rejects() -> None:
    reject(with_item(place="p" * 81), "place")


def test_bidi_control_rejects() -> None:
    reject(with_item(needed_action="Reply ‮ now"), "needed_action")


def test_newline_rejects() -> None:
    reject(with_item(needed_action="Reply\nnow"), "needed_action")


def test_em_dash_rejects() -> None:
    reject(with_item(needed_action="Reply — now"), "needed_action")


def test_long_needed_action_rejects() -> None:
    reject(with_item(needed_action="a" * 201), "needed_action")


def test_credential_rejects() -> None:
    reject(with_item(needed_action="use ghp_" + "a" * 36), "credential")


def test_credential_message_does_not_repeat_the_secret() -> None:
    secret = "ghp_" + "a" * 36
    with pytest.raises(InvalidReport) as error:
        parse_report(with_item(needed_action=secret), RULES, NOW)
    assert secret not in str(error.value)


def test_naive_time_rejects() -> None:
    reject(with_item(waiting_since="2026-12-08T14:00:00"), "time zone")


def test_unparsable_time_rejects() -> None:
    reject(with_item(waiting_since="yesterday"), "waiting_since")


def test_future_time_rejects() -> None:
    reject(with_item(last_activity_at=(NOW + timedelta(minutes=6)).isoformat()), "after the run")


def test_time_inside_tolerance_passes() -> None:
    assert accepted(with_item(last_activity_at=(NOW + timedelta(minutes=5)).isoformat()))


def test_ancient_time_rejects() -> None:
    reject(with_item(waiting_since=(EARLIEST - timedelta(seconds=1)).isoformat()), "waiting_since")


def test_future_checked_at_rejects() -> None:
    reject(json.dumps({**good(), "checked_at": (NOW + timedelta(hours=1)).isoformat()}), "checked_at")


def test_too_many_items_rejects() -> None:
    reject(many_items(201), "at most 200")


def test_max_items_passes() -> None:
    assert accepted(many_items(200))


def test_items_not_a_list_rejects() -> None:
    reject(json.dumps({**good(), "items": {}}), "items")


def test_no_items_passes() -> None:
    assert accepted(json.dumps({**good(), "items": []}))


def test_failed_report_parses() -> None:
    report = parse_report(json.dumps(failed("auth_required")), RULES, NOW)
    assert report == Failed(T, FailReason.AUTH_REQUIRED, "sign-in needed")


def test_factory_only_reason_rejects() -> None:
    reject(json.dumps(failed("monthly_limit")), "reason")


def test_unknown_reason_rejects() -> None:
    reject(json.dumps(failed("mystery")), "reason")


def test_failed_with_items_rejects() -> None:
    reject(json.dumps({**failed("other"), "items": []}), "unexpected key")


def test_failed_detail_with_credential_rejects() -> None:
    bad = {**failed("other"), "failure_detail": "token ghp_" + "a" * 36}
    reject(json.dumps(bad), "credential")


def test_wrong_schema_rejects() -> None:
    reject(json.dumps({**good(), "schema": 2}), "schema")


def test_boolean_schema_rejects() -> None:
    reject(json.dumps({**good(), "schema": True}), "schema")


def test_unicode_place_passes() -> None:
    assert accepted(with_item(place="#équipe-déploiement 🚀"))


def test_validate_items_checks_items_built_in_code() -> None:
    item = Item(
        key="github:x",
        item_kind=ItemKind("slack_ask"),
        link=None,
        place="DM",
        waiting_since=T,
        last_activity_at=T,
        state=ReportedState.WAITING,
        needed_action="Reply",
    )
    with pytest.raises(InvalidReport, match="key"):
        validate_items([item], RULES, NOW)


def test_one_line_collapses_whitespace() -> None:
    assert one_line("  a \n\t b  ") == "a b"


def test_one_line_drops_unprintable_characters() -> None:
    assert one_line("a‮b\x00c") == "abc"


def test_one_line_replaces_em_dashes() -> None:
    assert one_line("wait — now") == "wait - now"


def test_one_line_truncates() -> None:
    assert one_line("abcdef", limit=3) == "abc"


def test_deeply_nested_json_rejects() -> None:
    reject("[" * 100000, "not a JSON object")


def test_huge_integer_rejects() -> None:
    reject('{"schema": ' + "9" * 5000 + "}", "not a JSON object")


def hostile_text() -> str:
    return "ghp_" + "a" * 36 + "\u202e\u2014" + "z" * 500


def assert_safe_to_show(message: str) -> None:
    assert credential_kind(message) is None
    assert "\u202e" not in message
    assert "\u2014" not in message
    assert len(message) <= 200


def message_for(text: str) -> str:
    with pytest.raises(InvalidReport) as error:
        parse_report(text, RULES, NOW)
    return str(error.value)


def test_hostile_unexpected_key_message_is_safe() -> None:
    assert_safe_to_show(message_for(with_item(**{hostile_text(): "x"})))


def test_hostile_duplicate_key_message_is_safe() -> None:
    key = json.dumps(hostile_text())
    assert_safe_to_show(message_for("{" + f"{key}: 1, {key}: 2" + "}"))


def test_hostile_item_kind_message_is_safe() -> None:
    assert_safe_to_show(message_for(with_item(item_kind=hostile_text())))


def test_hostile_host_message_is_safe() -> None:
    host = "xoxb-" + "1" * 30 + ".evil.io"
    assert_safe_to_show(message_for(with_item(link="https:" + f"//{host}/a")))


@pytest.mark.parametrize(
    "link",
    [
        'https://slack.com/a"><script>alert(1)</script>',
        "https://slack.com/a`b",
        "https://slack.com/a{b}",
        "https://slack.com/\u00e9",
        "https://slack.com:99999/a",
        "https://slack.com:port/a",
        "https://.slack.com/a",
        "https://..slack.com/a",
        "https:" + "//slack.com./a",
        "https://",
    ],
)
def test_malformed_link_rejects(link: str) -> None:
    reject(with_item(link=link), "link")


def test_bare_host_link_passes() -> None:
    assert accepted(with_item(link="https://slack.com"))


def test_credential_hidden_by_a_zero_width_character_is_redacted() -> None:
    assert_safe_to_show(message_for(with_item(**{"ghp_\u200b" + "a" * 36: "x"})))


def test_credential_hidden_by_an_em_dash_is_redacted() -> None:
    assert_safe_to_show(message_for(with_item(**{"xoxb\u2014" + "1" * 12: "x"})))


def test_one_line_redacts_a_token_that_truncation_would_leave_whole() -> None:
    result = one_line("ghp_" + "a" * 36, limit=40)
    assert credential_kind(result) is None
    assert "aaaa" not in result


def test_one_line_does_not_leave_part_of_a_token_at_the_cut() -> None:
    assert "aaaa" not in one_line("x" * 10 + "ghp_" + "a" * 36, limit=25)


def test_one_line_redacts_a_token_in_exception_text() -> None:
    text = "gh: HTTP 401 for token ghp_" + "a" * 36 + "\n  retry later"
    assert one_line(text) == "gh: HTTP 401 for token <github token> retry later"
