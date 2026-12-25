"""Automated rules, scheduled budget increases and A/B tests on Meta (no network)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
import requests

from adloop.ads.write import confirm_and_apply
from adloop.meta_ads import ab_tests as T
from adloop.meta_ads import automation as M
from adloop.meta_ads import write as W
from adloop.safety.card_view import card_view
from adloop.safety.preview import get_plan
from tests.test_meta_ads import config, graph, graph_error  # noqa: F401 - fixtures
from tests.test_meta_write import NOW, _apply, ad_set, campaign, meta  # noqa: F401 - fixtures


def seconds(text):
    return int(datetime.fromisoformat(text).timestamp())


# ---------------------------------------------------------------------------
# Rules and schedules
# ---------------------------------------------------------------------------


def test_rules_say_what_they_do_and_when(meta, config):  # noqa: F811
    meta.on("act_100/adrules_library", {"data": [
        {"id": "1", "name": "Stop losers", "status": "ENABLED", "schedule_spec": {"schedule_type": "SEMI_HOURLY"},
         "evaluation_spec": {"evaluation_type": "SCHEDULE", "filters": [
             {"field": "spent", "operator": "GREATER_THAN", "value": 1000}]},
         "execution_spec": {"execution_type": "CHANGE_BUDGET", "execution_options": [
             {"field": "change_spec", "operator": "EQUAL", "value": {"amount": 20, "unit": "PERCENTAGE"}}]}},
        {"id": "2", "name": "Tell me", "status": "HAS_ISSUES", "execution_spec": {"execution_type": "NOTIFICATION"}},
        {"id": "3", "name": "Gone", "status": "DELETED"}]})
    planned = {"budget_schedules": {"data": [{"id": "5", "budget_value": 500, "budget_value_type": "ABSOLUTE",
                                              "time_start": seconds("2027-01-01T08:00:00+01:00"),
                                              "time_end": seconds("2027-01-02T08:00:00+01:00")}]}}
    meta.on("act_100/campaigns", {"data": [{"id": "10", "name": "Winter", "effective_status": "ACTIVE",
                                            "is_budget_schedule_enabled": True, **planned}]})
    meta.on("act_100/adsets", {"data": [
        {"id": "20", "name": "Germany", "effective_status": "ACTIVE", "is_budget_schedule_enabled": False, **planned},
        {"id": "21", "name": "Austria", "effective_status": "ACTIVE"}]})
    result = M.get_meta_automation(config)
    assert [r["rule_id"] for r in result["rules"]] == ["1", "2"]
    first = result["rules"][0]
    assert first["action"] == "changes the ad set's budget" and first["checked"] == "semi hourly"
    assert first["conditions"] == [{"field": "spent", "operator": "GREATER_THAN", "value": 1000}]
    assert result["budget_increases"][0] == {
        "level": "campaign", "campaign_id": "10", "name": "Winter", "schedule_id": "5", "extra_per_day": 5.0, "percent": None,
        "start": "2027-01-01 08:00", "end": "2027-01-02 08:00", "over": False,
        "switched_on": True}
    assert [(s["name"], s["switched_on"]) for s in result["budget_increases"]] == [("Winter", True), ("Germany", False)]
    text = " ".join(result["insights"])
    assert "without asking: Stop losers" in text and "don't run: Tell me" in text and "1 budget increase(s) are running or planned" in text
    assert "1 budget increase(s) are stored, but budget scheduling is switched off" in text


def test_an_account_without_automation_says_so(meta, config):  # noqa: F811
    for edge in ("adrules_library", "campaigns", "adsets"):
        meta.on(f"act_100/{edge}", {"data": []})
    assert "nothing changes by itself" in M.get_meta_automation(config)["insights"][0]


@pytest.fixture
def budget(meta):  # noqa: F811
    meta.put(campaign())
    meta.on("10/budget_schedules", {"data": []})
    meta.on("10/budget_schedules", {"id": "5"}, "POST")
    return meta


def increase(config, **kw):  # noqa: F811
    return M.draft_meta_budget_increase(config, **{"entity_type": "campaign", "entity_id": "10", "extra_per_day": 5,
                                                   "start": "2027-01-01 08:00", "end": "2027-01-02 20:00", **kw})


def test_an_increase_goes_on_top_and_ends_by_itself(budget, config):  # noqa: F811
    draft = increase(config)
    assert draft["changes"]["current_daily_budget"] == 20 and draft["changes"]["new_daily_budget"] == 25
    assert any("goes back to 20.00 EUR by itself" in w for w in draft["warnings"])
    dry = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=True)
    assert dry["status"] == "DRY_RUN_SUCCESS" and budget.sent() == []
    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert done["status"] == "APPLIED" and done["result"]["schedule_id"] == "5", done
    # Meta stores an increase without switching budget scheduling on.
    assert budget.sent() == [("10/budget_schedules", {
        "budget_value": "500", "budget_value_type": "ABSOLUTE", "time_start": str(seconds("2027-01-01T08:00:00+01:00")),
        "time_end": str(seconds("2027-01-02T20:00:00+01:00"))}), ("10", {"is_budget_schedule_enabled": "true"})]


def test_a_switch_that_is_on_stays_untouched(budget, config):  # noqa: F811
    budget.objects["10"]["is_budget_schedule_enabled"] = True
    _apply(config, increase(config))
    assert [path for path, _ in budget.sent()] == ["10/budget_schedules"]


def test_an_increase_without_the_switch_is_reported_as_incomplete(budget, config):  # noqa: F811
    draft = increase(config)
    budget.on("10", graph_error(100, "Not here"), "POST")
    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert done["status"] == "PARTIAL_APPLY" and done["created"] == {"schedule_id": "5"}
    assert "may not take effect" in done["error"]


def test_the_switch_also_starts_what_is_stored_already(budget, config):  # noqa: F811
    budget.objects["10"]["is_budget_schedule_enabled"] = False
    stored = {"id": "4", "budget_value": 500, "budget_value_type": "ABSOLUTE", "time_start": seconds("2027-01-05T08:00:00+01:00"),
              "time_end": seconds("2027-01-06T08:00:00+01:00")}
    budget.on("10/budget_schedules", {"data": [stored]})
    assert any("takes effect too: 2027-01-05 08:00 to 2027-01-06 08:00 (+5.00 EUR per day)" in w for w in increase(config)["warnings"])
    budget.on("10/budget_schedules", {"data": [{**stored, "budget_value": 9000}]})
    assert "would start working too" in increase(config)["error"]


def _stored(budget, start="2027-01-05T08:00:00+01:00"):  # noqa: F811
    budget.on("10/budget_schedules", {"data": [{"id": "4", "budget_value": 500, "budget_value_type": "ABSOLUTE",
                                                "time_start": seconds(start), "time_end": seconds("2027-01-06T08:00:00+01:00")}]})


@pytest.mark.parametrize(("start", "text"), [
    ("2027-01-05T08:00:00+01:00", "The daily budget stays at 20.00 EUR."),
    ("2026-12-24T08:00:00+01:00", "running right now. The daily budget goes back to 20.00 EUR."),
])
def test_taking_an_increase_back(budget, config, start, text):  # noqa: F811
    _stored(budget, start)
    budget.on("4", {"success": True}, "POST")
    draft = M.draft_meta_end_budget_increase(config, entity_type="campaign", entity_id="10", schedule_id="4")
    assert draft["changes"]["removed_increase"] == "+5.00 EUR per day" and text in draft["warnings"][0]
    assert _apply(config, draft)["status"] == "REMOVED"
    assert budget.sent() == [("4", {"method": "delete"})]
    assert "no planned or running" in M.draft_meta_end_budget_increase(
        config, entity_type="campaign", entity_id="10", schedule_id="9")["error"]


@pytest.mark.parametrize("gone", [True, False])
def test_taking_an_increase_back_without_an_answer(budget, config, gone):  # noqa: F811
    _stored(budget)
    draft = M.draft_meta_end_budget_increase(config, entity_type="campaign", entity_id="10", schedule_id="4")

    def silent(_params):
        if gone:
            budget.on("10/budget_schedules", {"data": []})
        raise requests.Timeout

    budget.on("4", silent, "POST")
    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert done["status"] == ("APPLIED" if gone else "UNKNOWN_OUTCOME"), done
    assert len(budget.sent()) == 1


def test_an_increase_planned_in_the_meantime_stops_the_apply(budget, config):  # noqa: F811
    draft = increase(config)
    budget.on("10/budget_schedules", {"data": [{"id": "4", "budget_value": 500, "budget_value_type": "ABSOLUTE",
                                                "time_start": seconds("2027-01-02T08:00:00+01:00"),
                                                "time_end": seconds("2027-01-03T08:00:00+01:00")}]})
    with pytest.raises(ValueError, match="planned since the draft"):
        W.apply_plan(config, get_plan(draft["plan_id"]))
    assert budget.sent() == []


@pytest.mark.parametrize(("args", "text"), [
    ({"extra_per_day": None}, "extra_per_day is required"),
    ({"extra_per_day": 90}, "exceeds maximum"),
    ({"start": "tomorrow"}, "YYYY-MM-DD HH:MM"),
    ({"start": "2026-12-01 08:00"}, "in the past"),
    ({"end": "2027-01-01 09:00"}, "3 hours or more"),
    ({"entity_type": "ad"}, "entity_type must be one of"),
])
def test_increases_refused_before_a_preview(budget, config, args, text):  # noqa: F811
    assert text in json.dumps(increase(config, **args))


def test_increases_need_a_daily_budget_a_free_time_and_metas_limit(budget, config):  # noqa: F811
    budget.on("10/budget_schedules", {"data": [{"id": "4", "budget_value": 500, "budget_value_type": "ABSOLUTE",
                                                "time_start": seconds("2027-01-02T08:00:00+01:00"),
                                                "time_end": seconds("2027-01-03T08:00:00+01:00")}]})
    assert "two can't overlap" in increase(config)["error"]
    budget.objects["10"]["daily_budget"] = "200"
    assert "8 times" in increase(config, extra_per_day=15)["error"]
    budget.objects["10"]["daily_budget"] = None
    assert "no daily budget of its own" in increase(config)["error"]


def test_an_increase_is_looked_up_after_a_lost_answer(budget, config):  # noqa: F811
    draft = increase(config)

    def stored_but_silent(_params):
        budget.on("10/budget_schedules", {"data": [{"id": "6", "budget_value": 500, "budget_value_type": "ABSOLUTE",
                                                    "time_start": seconds("2027-01-01T08:00:00+01:00"),
                                                    "time_end": seconds("2027-01-02T20:00:00+01:00")}]})
        raise requests.Timeout

    budget.on("10/budget_schedules", stored_but_silent, "POST")
    assert W.apply_plan(config, get_plan(draft["plan_id"]))["schedule_id"] == "6"


# ---------------------------------------------------------------------------
# A/B tests
# ---------------------------------------------------------------------------


def study(**kw):
    return {"id": "80", "name": "Text test", "type": "SPLIT_TEST", "start_time": "2026-12-20T00:00:00+0100",
            "end_time": "2027-01-03T23:59:59+0100", "cells": {"data": [
                {"id": "1", "name": "Version A", "treatment_percentage": 50,
                 "adsets": {"data": [{"id": "20", "name": "Germany", "account_id": "100"}]}},
                {"id": "2", "name": "Version B", "treatment_percentage": 50,
                 "adsets": {"data": [{"id": "21", "name": "Copy", "account_id": "100"}]}}]},
            **kw}


@pytest.fixture
def pair(meta):  # noqa: F811
    meta.put(ad_set())
    meta.put(ad_set(id="21", name="Copy", status="PAUSED", daily_budget="1000"))
    for path in ("act_100/ad_studies", "act_100/campaigns", "act_100/adsets", "20/ad_studies", "21/ad_studies"):
        meta.on(path, {"data": []})
    meta.on("99", graph_error(100, subcode=33))
    meta.on("me/ad_studies", {"id": "80"}, "POST")
    return meta


def test_a_test_gives_every_version_the_same_share(pair, config):  # noqa: F811
    draft = T.draft_meta_ab_test(config, name="Text test", entity_ids=["20", "21"], end_date="2027-01-08")
    assert draft["changes"]["versions"] == ["A: Germany (20)", "B: Copy (21)"]
    text = " ".join(draft["warnings"])
    assert "Switched off right now" in text and "different budgets" in text
    dry = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=True)
    assert dry["status"] == "DRY_RUN_SUCCESS" and pair.sent() == []
    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert done["status"] == "APPLIED" and done["result"]["ab_test_id"] == "80", done
    (path, body), = pair.sent()
    assert path == "me/ad_studies" and body["start_time"] == str(seconds("2026-12-26T00:00:00+01:00"))
    assert json.loads(body["cells"]) == [{"name": "Version A", "treatment_percentage": 50, "adsets": ["20"]},
                                         {"name": "Version B", "treatment_percentage": 50, "adsets": ["21"]}]
    view = card_view(draft["changes"], operation="meta_create_ab_test", entity_type="ab_test")
    assert view["title"] == "Create A/B test" and "starts by itself" in view["effect"]["en"]


@pytest.mark.parametrize(("args", "text"), [
    ({"entity_ids": ["20"]}, "2 to 5 ids"),
    ({"entity_ids": ["20", "20"]}, "the same one twice"),
    ({"end_date": ""}, "end_date is required"),
    ({"start_date": "2026-12-25"}, "tomorrow"),
    ({"end_date": "2027-03-08"}, "choose 1 to 30 days"),
    ({"entity_type": "ad"}, "entity_type must be one of"),
    ({"entity_ids": ["20", "99"]}, "has no ad set"),
])
def test_tests_refused_before_a_preview(pair, config, args, text):  # noqa: F811
    result = T.draft_meta_ab_test(config, **{"name": "A", "entity_ids": ["20", "21"], "end_date": "2027-01-08", **args})
    assert "plan_id" not in result and text in json.dumps(result)


def test_an_ad_set_is_in_one_test_at_a_time(pair, config):  # noqa: F811
    pair.on("21/ad_studies", {"data": [study()]})
    result = T.draft_meta_ab_test(config, name="B", entity_ids=["20", "21"], end_date="2027-01-08")
    assert "'Text test' already tests" in result["error"]


def test_a_missing_permission_points_to_ads_manager(pair, config):  # noqa: F811
    pair.on("me/ad_studies", graph_error(200, "Requires business_management", status=403), "POST")
    draft = T.draft_meta_ab_test(config, name="A", entity_ids=["20", "21"], end_date="2027-01-08")
    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert "under Experiments" in done["error"] and "status" not in done


def test_reading_tests_and_the_figures_of_one(pair, config):  # noqa: F811
    later = study(id="81", name="Next", start_time=str(int((NOW + timedelta(days=3)).timestamp())))
    # Meta's own list leaves out tests planned through its interface; the ad sets name them.
    pair.on("act_100/ad_studies", {"data": [study(), study(id="82", type="LIFT")]})
    pair.on("act_100/adsets", {"data": [{"id": "20", "ad_studies": {"data": [study(), later]}},
                                        {"id": "21", "ad_studies": {"data": [later]}}, {"id": "22"}]})
    pair.on("act_100/campaigns", {"data": [{"id": "10", "ad_studies": {"data": [
        study(id="83", canceled_time="2026-12-21T00:00:00+0100")]}}]})
    pair.on("80", study())
    listed = T.get_meta_ab_tests(config)
    assert {t["ab_test_id"]: t["status"] for t in listed["ab_tests"]} == {"80": "running", "81": "planned", "83": "canceled"}
    assert listed["total"] == 3
    assert "distorts the result" in listed["insights"][0]

    pair.on("act_100/insights", {"data": [
        {"adset_id": "20", "spend": "40", "impressions": "1000", "inline_link_clicks": "20",
         "results": [{"indicator": "actions:link_click", "values": [{"value": "20"}]}]},
        {"adset_id": "21", "spend": "40", "impressions": "1000", "inline_link_clicks": "40",
         "results": [{"indicator": "actions:link_click", "values": [{"value": "40"}]}]}]})
    one = T.get_meta_ab_tests(config, ab_test_id="80")
    asked = pair.params("act_100/insights")
    assert json.loads(asked["time_range"]) == {"since": "2026-12-20", "until": "2026-12-25"}
    assert json.loads(asked["filtering"])[0]["value"] == ["20", "21"]
    assert one["ab_tests"][0]["versions"][1]["contains"][0]["figures"]["spend"] == 40
    assert one["insights"][0].startswith("Version B has the lowest cost per result") and "can still turn" in one["insights"][1]
    assert "no A/B test" in T.get_meta_ab_tests(config, ab_test_id="99")["error"]
    foreign = study(cells={"data": [{"id": "1", "adsets": {"data": [{"id": "7", "account_id": "999"}]}}]})
    pair.on("80", foreign)
    assert "no A/B test" in T.get_meta_ab_tests(config, ab_test_id="80")["error"]


def test_ending_a_running_test(pair, config):  # noqa: F811
    test = study()
    pair.on("80", lambda _params: dict(test))

    def end(params):
        test["end_time"] = "2026-12-25T13:01:00+0100"
        return {"success": True}

    pair.on("80", end, "POST")
    draft = T.draft_meta_end_ab_test(config, ab_test_id="80")
    assert draft["changes"]["new_end_date"] == "2026-12-25"
    result = _apply(config, draft)
    assert result["status"] == "ending now" and "warning" not in result
    assert pair.sent() == [("80", {"end_time": str(int(NOW.timestamp()) + 60)})]
    test["end_time"] = "2026-12-21T00:00:00+0100"
    assert "is ended already" in T.draft_meta_end_ab_test(config, ab_test_id="80")["error"]
    assert "has no A/B test" in T.draft_meta_end_ab_test(config, ab_test_id="99")["error"]
    assert NOW.tzinfo == timezone.utc


def test_a_planned_test_is_deleted(pair, config):  # noqa: F811
    planned = study(start_time="2026-12-28T00:00:00+0100")
    pair.on("80", planned)
    pair.on("80", {"success": True}, "POST")
    draft = T.draft_meta_end_ab_test(config, ab_test_id="80")
    assert "new_end_date" not in draft["changes"] and "so it is deleted" in draft["warnings"][0]
    assert _apply(config, draft)["status"] == "REMOVED"
    assert pair.sent() == [("80", {"method": "delete"})]
    again = T.draft_meta_end_ab_test(config, ab_test_id="80")
    pair.on("80", study())  # it started in the meantime
    with pytest.raises(ValueError, match="since the draft"):
        W.apply_plan(config, get_plan(again["plan_id"]))
