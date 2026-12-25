"""What run_gaql says when Google refuses a query.

The messages are Google's own answers to these queries (API v25). Most of
them name the mistake but not the way out, and an AI app then guesses again.
"""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from adloop.ads import gaql


def _refused(code: str, message: str, query: str) -> str:
    exc = Exception("400 Request contains an invalid argument.")
    exc.failure = SimpleNamespace(errors=[SimpleNamespace(error_code=code, message=message)])
    result = gaql._parse_gaql_error(exc, query)
    assert result.startswith(f"{code} — {message}")  # Google's words stay, first and complete
    return result[len(f"{code} — {message}"):]


def _unknown(*fields: str) -> str:
    names = ", ".join(f"'{f}'" for f in fields)
    return _refused(
        "query_error: UNRECOGNIZED_FIELD", f"Unrecognized fields in the query: {names}.",
        f"SELECT {', '.join(fields)} FROM campaign",
    )


@pytest.mark.parametrize("wrong, right", [
    ("campaign.start_date", "campaign.start_date_time"),  # renamed by Google in 2026
    ("campaign.end_date", "campaign.end_date_time"),
    ("metrics.cost", "metrics.cost_micros"),
    ("metrics.conversion_value", "metrics.conversions_value"),
    ("campaign.nam", "campaign.name"),
    ("campaign.budget", "campaign_budget.amount_micros"),
    ("campaign_budget.amount", "campaign_budget.amount_micros"),
    ("campaign.type", "campaign.advertising_channel_type"),
    ("ad_group_criterion.quality_score", "ad_group_criterion.quality_info.quality_score"),
    ("campaigns.name", "campaign.name"),
    ("ad_group_ad.ad.final_url", "ad_group_ad.ad.final_urls"),
    ("ad_group_ad.ad.headlines", "ad_group_ad.ad.responsive_search_ad.headlines"),
    ("campaign.target_cpa", "campaign.target_cpa.target_cpa_micros"),  # exists, but holds fields
    ("customer.name", "customer.descriptive_name"),
])
def test_an_unknown_field_comes_with_the_one_to_use(wrong, right):
    assert f"instead of {wrong} use {right}" in _unknown(wrong)


def test_every_unknown_field_gets_its_own_answer():
    hint = _unknown("campaign.start_date", "metrics.roas", "campaign.zzzz")

    assert "campaign.start_date_time" in hint
    assert "metrics.conversions_value divided by" in hint
    assert "zzzz" not in hint


def test_a_field_like_nothing_we_know_keeps_the_general_hint():
    assert "Check the field name" in _unknown("campaign.zzzz")
    assert "Check the field name" in _unknown("nonsense")


def test_every_suggested_field_exists():
    for text in gaql._FIELD_INSTEAD.values():
        for field in (word for word in text.split() if "." in word and word[0].isalpha()):
            assert gaql._field(field.split(".")) is not None, field


def test_a_wrong_resource_name_comes_with_the_right_one():
    hint = _refused(
        "query_error: BAD_RESOURCE_TYPE_IN_FROM_CLAUSE", "Error in campaigns:  is not a valid resource name.",
        "SELECT campaign.name FROM campaigns LIMIT 1",
    )
    assert "FROM campaign" in hint and "campaigns" not in hint


@pytest.mark.parametrize("where", [
    "campaign.status = 'ACTIVE'", 'campaign.status="ACTIVE"', "campaign.status IN ('PAUSED', 'ACTIVE')",
    "campaign.id = 5 AND campaign.status != ACTIVE",
])
def test_a_wrong_value_comes_with_the_values_there_are(where):
    hint = _refused(
        "query_error: BAD_ENUM_CONSTANT", "Invalid enum value cannot be included in WHERE clause: 'ACTIVE'.",
        f"SELECT campaign.name FROM campaign WHERE {where}",
    )
    assert "campaign.status takes ENABLED, PAUSED, REMOVED" in hint


def test_a_period_google_has_no_word_for_comes_as_dates():
    hint = _refused(
        "query_error: INVALID_VALUE_WITH_DURING_OPERATOR", "Invalid date literal supplied for DURING operator: LAST_90_DAYS.",
        "SELECT campaign.name FROM campaign WHERE segments.date DURING LAST_90_DAYS",
    )
    today = date.today()
    assert f"BETWEEN '{today - timedelta(days=90)}' AND '{today - timedelta(days=1)}'" in hint
    assert "LAST_30_DAYS" in hint


@pytest.mark.parametrize("code, message, expected", [
    ("query_error: EXPECTED_REFERENCED_FIELD_IN_SELECT_CLAUSE",
     "The following field must be present in SELECT clause: 'segments.device'.", "WHERE or ORDER BY must also be in SELECT"),
    ("query_error: EXPECTED_FILTERS_ON_DATE_RANGE",
     "Expects filters on the following field to limit a finite date range: 'segments.date'", "both ends"),
    ("query_error: UNEXPECTED_INPUT", "Error in query: unexpected input OR.", "IN ('A', 'B')"),
    ("query_error: BAD_FIELD_NAME", "Error in SELECT clause: invalid field name '*'.", "no SELECT *"),
    ("query_error: PROHIBITED_RESOURCE_TYPE_IN_WHERE_CLAUSE",
     "Cannot filter on fields from the following resource: 'AD_GROUP', since the resource is incompatible with the resource in FROM clause.",
     "FROM ad_group"),
    ("query_error: PROHIBITED_RESOURCE_TYPE_IN_SELECT_CLAUSE",
     "Cannot select fields from the following resource: 'AD_GROUP_CRITERION', since the resource is incompatible with the resource in FROM clause.",
     "segments.keyword.info.text"),
    ("query_error: PROHIBITED_SEGMENT_WITH_METRIC_IN_SELECT_OR_WHERE_CLAUSE",
     "Cannot select the following segments because at least one unsupported metric is found in SELECT or WHERE clause: "
     "'segments.conversion_action_name'(unsupported metrics: 'clicks').", "second query"),
    ("change_event_error: CHANGE_DATE_RANGE_INFINITE", "The change_event request is missing filters.", "last 30 days"),
    ("change_event_error: START_DATE_TOO_OLD", "The requested start date is too old.", "last 30 days"),
    ("change_event_error: LIMIT_NOT_SPECIFIED", "Change event requests must specify a LIMIT in query.", "LIMIT of at most 10000"),
    ("click_view_error: EXPECTED_FILTER_ON_A_SINGLE_DAY", "Queries including ClickView must have a filter.", "one day per query"),
])
def test_a_refusal_comes_with_the_rule_behind_it(code, message, expected):
    assert expected in _refused(code, message, "SELECT x FROM y")


def test_a_failing_lookup_never_hides_the_message(monkeypatch):
    monkeypatch.setattr(gaql, "_row_type", lambda: 1 / 0)

    assert "Check the field name" in _unknown("campaign.start_date")


def test_run_gaql_hands_the_query_to_the_hint(monkeypatch):
    def refuse(*_args):
        exc = Exception("boom")
        exc.failure = SimpleNamespace(errors=[SimpleNamespace(
            error_code="query_error: BAD_ENUM_CONSTANT",
            message="Invalid enum value cannot be included in WHERE clause: 'ACTIVE'.")])
        raise exc

    monkeypatch.setattr(gaql, "iter_query", refuse)
    result = gaql.run_gaql(None, customer_id="1", query="SELECT campaign.id FROM campaign WHERE campaign.status = 'ACTIVE'")

    assert "ENABLED, PAUSED, REMOVED" in result["error"]
