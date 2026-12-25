"""Meta Ads changes: status, campaign and ad set updates (no network).

The drafts read the target, the dry run reads it again and compares, and the
apply sends only the fields that change and reads the result back.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
import requests

from adloop import server
from adloop.ads.write import confirm_and_apply
from adloop.config import SafetyConfig
from adloop.meta_ads import write as W
from adloop.safety.preview import get_plan
from tests.test_meta_ads import account, config, graph, graph_error, served  # noqa: F401 - fixtures

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
START, END = "2026-12-20T00:00:00+0100", "2027-01-04T12:00:00+0000"  # ten days after NOW


def campaign(**kw):
    return {"id": "10", "account_id": "100", "name": "Winter", "status": "ACTIVE", "effective_status": "ACTIVE",
            "bid_strategy": "LOWEST_COST_WITHOUT_CAP", "daily_budget": "2000", "start_time": START, **kw}


def ad_set(**kw):
    return {"id": "20", "account_id": "100", "name": "Germany", "status": "ACTIVE", "effective_status": "ACTIVE",
            "optimization_goal": "LINK_CLICKS", "bid_strategy": "LOWEST_COST_WITHOUT_CAP", "daily_budget": "2000",
            "start_time": START, "campaign": {"id": "10", "name": "Winter", "status": "ACTIVE"}, **kw}


def ad(**kw):
    return {"id": "30", "account_id": "100", "name": "Blue", "status": "PAUSED", "effective_status": "PAUSED",
            "adset": {"id": "20", "name": "Germany", "status": "ACTIVE"},
            "campaign": {"id": "10", "name": "Winter", "status": "ACTIVE"}, **kw}


def spend(amount):
    return {"data": [{"spend": str(amount)}]}


@pytest.fixture
def meta(graph, config, monkeypatch):  # noqa: F811
    """An account whose objects take changes, as Meta's does."""
    monkeypatch.setattr(W, "_today", lambda _zone: (date(2026, 12, 25), "Europe/Berlin"))
    monkeypatch.setattr(W, "_now", lambda: NOW)
    config.safety = SafetyConfig(max_daily_budget=100.0, require_dry_run=False, max_bid_increase_pct=100,
                                 log_file=config.safety.log_file)
    graph.on("me/permissions", {"data": [{"permission": p, "status": "granted"} for p in ("ads_read", "ads_management")]})
    graph.objects = {}

    def put(entity):
        graph.objects[entity["id"]] = entity
        graph.on(entity["id"], lambda _params: dict(graph.objects[entity["id"]]))

        def change(params):
            sent = {k: {"true": True, "false": False}.get(v, v) for k, v in params.items() if k != "appsecret_proof"}
            graph.objects[entity["id"]] = {**graph.objects[entity["id"]], **sent}
            return {"success": True}

        graph.on(entity["id"], change, "POST")

    graph.put = put
    graph.sent = lambda: [(c["path"], {k: v for k, v in c["params"].items() if k != "appsecret_proof"})
                          for c in graph.calls if c["method"] == "POST"]
    return graph


def _apply(config, draft):  # noqa: F811
    assert "plan_id" in draft, draft
    W.preflight(config, get_plan(draft["plan_id"]))
    return W.apply_plan(config, get_plan(draft["plan_id"]))


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def test_pausing_sends_only_the_status_and_reads_it_back(meta, config):  # noqa: F811
    meta.put(campaign())
    draft = W.draft_meta_status(config, action="pause", entity_type="campaign", entity_id="10")
    assert (draft["changes"]["current_status"], draft["changes"]["target_status"]) == ("ACTIVE", "PAUSED")
    assert meta.sent() == [] and any("every ad" in w for w in draft["warnings"])
    result = _apply(config, draft)
    assert meta.sent() == [("10", {"status": "PAUSED"})]
    assert result["status"] == "PAUSED" and "Read back" in result["confirmed"]


def test_the_whole_gate_from_dry_run_to_apply(meta, config):  # noqa: F811
    meta.put(ad_set())
    draft = W.draft_meta_ad_set_update(config, ad_set_id="20", daily_budget=25)
    dry = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=True)
    assert dry["status"] == "DRY_RUN_SUCCESS" and meta.sent() == []
    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert done["status"] == "APPLIED" and meta.sent() == [("20", {"daily_budget": "2500"})]
    again = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert "error" in again and len(meta.sent()) == 1


def test_live_changes_off_keeps_meta_from_being_changed(meta, config):  # noqa: F811
    config.safety.require_dry_run = True
    meta.put(campaign())
    draft = W.draft_meta_status(config, action="pause", entity_type="campaign", entity_id="10")
    confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert meta.sent() == []


def test_blocked_operations_are_refused_before_anything_is_read(meta, config):  # noqa: F811
    config.safety.blocked_operations = ["meta_set_status"]
    assert "blocked" in W.draft_meta_status(config, action="pause", entity_type="campaign", entity_id="10")["error"]
    assert meta.calls == []


def test_a_token_that_can_only_read_is_told_before_the_draft(meta, config):  # noqa: F811
    meta.on("me/permissions", {"data": [{"permission": "ads_read", "status": "granted"},
                                        {"permission": "ads_management", "status": "declined"}]})
    result = W.draft_meta_ad_set_update(config, ad_set_id="20", daily_budget=25)
    assert result["auth_error"] == "META_ADS_READ_ONLY_TOKEN" and "ads_management" in result["error"]


def test_a_token_that_cannot_list_its_permissions_is_left_to_metas_answer(meta, config):  # noqa: F811
    meta.on("me/permissions", graph_error(100, "nonexisting field (permissions)"))
    meta.put(campaign())
    draft = W.draft_meta_status(config, action="pause", entity_type="campaign", entity_id="10")
    meta.on("10", graph_error(200, "Permissions error", status=403), "POST")
    with pytest.raises(ValueError, match="ads_management"):
        _apply(config, draft)


def test_an_object_of_another_account_or_kind_is_not_touched(meta, config):  # noqa: F811
    meta.put(campaign(account_id="999"))
    assert "has no campaign" in W.draft_meta_status(config, action="pause", entity_type="campaign", entity_id="10")["error"]
    meta.on("20", graph_error(100, "(#100) Tried accessing nonexisting field (buying_type)"))
    assert "has no campaign" in W.draft_meta_status(config, action="pause", entity_type="campaign", entity_id="20")["error"]
    meta.on("20", graph_error(100, "(#100) Something else is wrong"))
    with pytest.raises(Exception, match="Something else"):
        W.draft_meta_status(config, action="pause", entity_type="campaign", entity_id="20")


@pytest.mark.parametrize(("status", "action", "text"), [
    ("PAUSED", "pause", "already PAUSED"), ("ACTIVE", "enable", "already ACTIVE"), ("ARCHIVED", "enable", "ARCHIVED"),
])
def test_statuses_that_cannot_change(meta, config, status, action, text):  # noqa: F811
    meta.put(campaign(status=status))
    assert text in W.draft_meta_status(config, action=action, entity_type="campaign", entity_id="10")["error"]


def test_enabling_names_the_budget_and_what_still_holds_it_back(meta, config):  # noqa: F811
    meta.put(ad_set(status="PAUSED", daily_budget="15000", campaign={"id": "10", "name": "Winter", "status": "PAUSED"}))
    draft = W.draft_meta_status(config, action="enable", entity_type="ad_set", entity_id="20")
    text = " ".join(draft["warnings"])
    assert draft["changes"]["campaign_name"] == "Winter" and draft["changes"]["runs_on_daily_budget"] == 150.0 and "more than AdLoop's limit" in text
    assert "campaign 'Winter' is PAUSED" in text


def test_enabling_a_campaign_adds_up_the_ad_sets_that_start_with_it(meta, config):  # noqa: F811
    meta.put(campaign(status="PAUSED", daily_budget="0"))
    meta.on("10/adsets", {"data": [{"id": "1", "status": "ACTIVE", "daily_budget": "1000"},
                                   {"id": "2", "status": "ACTIVE", "daily_budget": "2050"},
                                   {"id": "3", "status": "PAUSED", "daily_budget": "9000"}]})
    changes = W.draft_meta_status(config, action="enable", entity_type="campaign", entity_id="10")["changes"]
    assert (changes["ad_sets_switched_on"], changes["ad_sets_daily_budget"]) == (2, 30.5)


def test_enabling_a_rejected_ad_says_why_it_will_not_run(meta, config):  # noqa: F811
    meta.put(ad(effective_status="DISAPPROVED", issues_info=[{"error_summary": "Ad rejected"}]))
    text = " ".join(W.draft_meta_status(config, action="enable", entity_type="ad", entity_id="30")["warnings"])
    assert "DISAPPROVED: Ad rejected" in text and "does not solve" in text


def test_enabling_something_past_its_end_says_so(meta, config):  # noqa: F811
    meta.put(ad_set(status="PAUSED", end_time="2026-12-01T00:00:00+0100"))
    text = " ".join(W.draft_meta_status(config, action="enable", entity_type="ad_set", entity_id="20")["warnings"])
    assert "end date (2026-12-01) has passed" in text


def test_a_status_changed_since_the_draft_stops_the_apply(meta, config):  # noqa: F811
    meta.put(campaign())
    draft = W.draft_meta_status(config, action="pause", entity_type="campaign", entity_id="10")
    meta.objects["10"]["status"] = "ARCHIVED"
    with pytest.raises(ValueError, match="draft again"):
        _apply(config, draft)
    assert meta.sent() == []


# ---------------------------------------------------------------------------
# Budgets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("amount", "currency", "minor"), [
    (12.34, "EUR", 1234), (0.29, "USD", 29), (1.005, "EUR", 101), (1500, "JPY", 1500), (19.99, "eur", 1999),
])
def test_amounts_go_out_in_the_smallest_unit(amount, currency, minor):
    assert W.to_minor(amount, currency) == minor


def test_a_currency_without_cents_takes_whole_numbers_only(meta, config):  # noqa: F811
    meta.on("act_100", account(currency="JPY"))
    meta.put(ad_set())
    refused = W.draft_meta_ad_set_update(config, ad_set_id="20", daily_budget=50.5)
    assert "daily_budget as a whole number" in refused["details"][0]
    _apply(config, W.draft_meta_ad_set_update(config, ad_set_id="20", daily_budget=60))
    assert meta.sent() == [("20", {"daily_budget": "60"})]


@pytest.mark.parametrize("bad", [0, -5, "abc", float("nan"), float("inf"), True])
def test_amounts_that_are_none(meta, config, bad):  # noqa: F811
    assert W.draft_meta_ad_set_update(config, ad_set_id="20", daily_budget=bad)["error"] == "Validation failed"
    assert meta.calls == []


def test_the_daily_cap_holds_in_the_draft_and_again_at_apply(meta, config):  # noqa: F811
    meta.put(campaign())
    assert "exceeds maximum" in W.draft_meta_campaign_update(config, campaign_id="10", daily_budget=101)["error"]
    draft = W.draft_meta_campaign_update(config, campaign_id="10", daily_budget=90)
    config.safety.max_daily_budget = 50.0
    with pytest.raises(Exception, match="exceeds maximum"):
        _apply(config, draft)
    assert meta.sent() == []


def test_a_raise_of_more_than_half_needs_the_second_confirmation(meta, config):  # noqa: F811
    meta.put(campaign())
    small = W.draft_meta_campaign_update(config, campaign_id="10", daily_budget=30)
    large = W.draft_meta_campaign_update(config, campaign_id="10", daily_budget=41)
    assert not small.get("requires_double_confirm") and large["requires_double_confirm"] is True
    assert any("more than doubles" in w for w in large["warnings"])


def test_the_budget_is_changed_where_it_sits(meta, config):  # noqa: F811
    meta.put(campaign(daily_budget="0"))
    assert "update_meta_ad_set" in W.draft_meta_campaign_update(config, campaign_id="10", daily_budget=30)["error"]
    meta.put(ad_set(daily_budget="0"))
    refused = W.draft_meta_ad_set_update(config, ad_set_id="20", daily_budget=30)["error"]
    assert "update_meta_campaign" in refused and "campaign_id 10" in refused


def test_daily_and_lifetime_are_not_switched(meta, config):  # noqa: F811
    meta.put(ad_set())
    assert "Ads Manager" in W.draft_meta_ad_set_update(config, ad_set_id="20", lifetime_budget=300)["error"]
    meta.put(ad_set(daily_budget="0", lifetime_budget="30000", end_time=END))
    assert "Ads Manager" in W.draft_meta_ad_set_update(config, ad_set_id="20", daily_budget=30)["error"]


def test_a_lifetime_budget_stays_ten_percent_above_what_is_spent(meta, config):  # noqa: F811
    meta.put(ad_set(daily_budget="0", lifetime_budget="100000", end_time=END))
    meta.on("20/insights", spend(300))
    refused = W.draft_meta_ad_set_update(config, ad_set_id="20", lifetime_budget=329.99)["error"]
    assert "330.00 EUR is the lowest" in refused
    draft = W.draft_meta_ad_set_update(config, ad_set_id="20", lifetime_budget=330)
    assert draft["changes"]["spent_so_far"] == 300.0
    meta.on("20/insights", spend(320))  # It kept spending until the apply.
    with pytest.raises(ValueError, match="352.00 EUR is the lowest"):
        _apply(config, draft)


def test_the_rest_of_a_lifetime_budget_per_day_counts_against_the_cap(meta, config):  # noqa: F811
    meta.put(ad_set(daily_budget="0", lifetime_budget="50000", end_time=END))
    meta.on("20/insights", spend(200))
    assert W.draft_meta_ad_set_update(config, ad_set_id="20", lifetime_budget=1200)["changes"]["daily_equivalent"] == 100.0
    assert "exceeds maximum" in W.draft_meta_ad_set_update(config, ad_set_id="20", lifetime_budget=1210)["error"]


def test_a_campaign_lifetime_budget_counts_until_its_last_ad_set_ends(meta, config):  # noqa: F811
    meta.put(campaign(daily_budget="0", lifetime_budget="50000"))
    meta.on("10/insights", {"data": []})
    meta.on("10/adsets", {"data": [{"id": "20", "status": "ACTIVE", "end_time": END},
                                   {"id": "21", "status": "ACTIVE", "end_time": "2026-12-30T12:00:00+0000"}]})
    draft = W.draft_meta_campaign_update(config, campaign_id="10", lifetime_budget=800)
    assert draft["changes"]["daily_equivalent"] == 80.0
    # One that never ends: all of it could go in a day.
    meta.on("10/adsets", {"data": [{"id": "20", "status": "ACTIVE"}]})
    assert "exceeds maximum" in W.draft_meta_campaign_update(config, campaign_id="10", lifetime_budget=800)["error"]


def test_an_earlier_end_squeezes_the_same_budget_into_fewer_days(meta, config):  # noqa: F811
    meta.put(ad_set(daily_budget="0", lifetime_budget="80000", end_time=END))
    meta.on("20/insights", spend(0))
    assert "exceeds maximum" in W.draft_meta_ad_set_update(config, ad_set_id="20", end_date="2026-12-28")["error"]
    assert W.draft_meta_ad_set_update(config, ad_set_id="20", end_date="2027-01-03")["changes"]["daily_equivalent"] < 100


def test_a_budget_changed_at_meta_since_the_draft_stops_the_apply(meta, config):  # noqa: F811
    meta.put(ad_set())
    draft = W.draft_meta_ad_set_update(config, ad_set_id="20", daily_budget=25)
    meta.objects["20"]["daily_budget"] = "4000"
    with pytest.raises(ValueError, match="daily_budget changed"):
        _apply(config, draft)
    assert meta.sent() == []


# ---------------------------------------------------------------------------
# Spending limit, bid, end date
# ---------------------------------------------------------------------------


def test_a_spending_limit_is_set_and_removed(meta, config):  # noqa: F811
    meta.on("act_100", account(min_campaign_group_spend_cap="10000"))
    meta.put(campaign(daily_budget="0"))  # Works without a budget of its own.
    meta.on("10/insights", spend(120))
    assert "lowest spending limit Meta takes in this account is 100.00 EUR" in W.draft_meta_campaign_update(
        config, campaign_id="10", spending_limit=99)["error"]
    assert "stop the campaign at once" in W.draft_meta_campaign_update(config, campaign_id="10", spending_limit=120)["error"]
    assert "no spending limit" in W.draft_meta_campaign_update(config, campaign_id="10", remove_spending_limit=True)["error"]
    _apply(config, W.draft_meta_campaign_update(config, campaign_id="10", spending_limit=500))
    removal = W.draft_meta_campaign_update(config, campaign_id="10", remove_spending_limit=True)
    assert removal["requires_double_confirm"] is True
    assert "confirmed" in _apply(config, removal)
    assert meta.sent() == [("10", {"spend_cap": "50000"}), ("10", {"spend_cap": "922337203685478"})]


def test_a_lifetime_budget_leaves_no_room_for_a_spending_limit(meta, config):  # noqa: F811
    meta.put(campaign(daily_budget="0", lifetime_budget="50000"))
    assert "lifetime budget" in W.draft_meta_campaign_update(config, campaign_id="10", spending_limit=500)["error"]
    # Ad sets that share their lifetime budgets count the same; ones that don't share leave it to Meta.
    meta.on("10/adsets", {"data": [{"id": "20", "lifetime_budget": "1600"}]})
    meta.on("10/insights", spend(0))
    meta.put(campaign(daily_budget="0", is_adset_budget_sharing_enabled=True))
    assert "lifetime budget" in W.draft_meta_campaign_update(config, campaign_id="10", spending_limit=500)["error"]
    meta.put(campaign(daily_budget="0", is_adset_budget_sharing_enabled=False))
    assert "plan_id" in W.draft_meta_campaign_update(config, campaign_id="10", spending_limit=500)


def test_metas_rate_limit_never_leaves_a_change_in_doubt(meta, config):  # noqa: F811
    meta.put(campaign())
    draft = W.draft_meta_status(config, action="pause", entity_type="campaign", entity_id="10")
    plan, limited = get_plan(draft["plan_id"]), graph_error(17, "User request limit reached")
    meta.on("10", limited, "POST")
    with pytest.raises(Exception, match="rate limit"):
        W.apply_plan(config, plan)
    # Only the look afterwards runs into it: the change is done, and the answer says it was not read back.
    meta.on("10", {"success": True}, "POST")
    meta.on("10", [campaign(), limited])
    result = W.apply_plan(config, plan)
    assert result["status"] == "PAUSED" and "not confirmed by a second look" in result["note"]


def test_a_change_meta_is_still_processing_says_so(meta, config):  # noqa: F811
    meta.put(ad_set(effective_status="IN_PROCESS"))
    result = _apply(config, W.draft_meta_ad_set_update(config, ad_set_id="20", daily_budget=25))
    assert "confirmed" in result and "still processing" in result["note"]


@pytest.mark.parametrize(("strategy", "text"), [
    ("LOWEST_COST_WITHOUT_CAP", "bids by itself"), ("LOWEST_COST_WITH_MIN_ROAS", "return on ad spend"),
])
def test_a_strategy_without_a_bid_has_none_to_change(meta, config, strategy, text):  # noqa: F811
    meta.put(ad_set(bid_strategy=strategy))
    assert text in W.draft_meta_ad_set_update(config, ad_set_id="20", bid=5)["error"]


def test_a_bid_takes_the_campaigns_strategy_and_holds_the_limit(meta, config):  # noqa: F811
    parent = {"id": "10", "name": "Winter", "status": "ACTIVE", "bid_strategy": "COST_CAP", "daily_budget": "5000"}
    meta.put(ad_set(bid_strategy=None, daily_budget="0", bid_amount="400", campaign=parent))
    assert "exceeds maximum" in W.draft_meta_ad_set_update(config, ad_set_id="20", bid=8.5)["error"]
    draft = W.draft_meta_ad_set_update(config, ad_set_id="20", bid=3)
    assert draft["changes"]["current_bid"] == 4.0 and any("stop delivery" in w for w in draft["warnings"])
    _apply(config, draft)
    assert meta.sent() == [("20", {"bid_amount": "300"})]


def test_an_end_date_means_the_whole_day_in_the_accounts_time_zone(meta, config):  # noqa: F811
    meta.put(ad_set())
    result = _apply(config, W.draft_meta_ad_set_update(config, ad_set_id="20", end_date="2027-07-01"))
    assert meta.sent() == [("20", {"end_time": "2027-07-01T23:59:59+0200"})]
    assert result["new_end_date"] == "2027-07-01 23:59" and "confirmed" in result


def test_removing_the_end_date(meta, config):  # noqa: F811
    meta.put(ad_set())
    assert "no end date" in W.draft_meta_ad_set_update(config, ad_set_id="20", remove_end_date=True)["error"]
    meta.put(ad_set(end_time=END))
    draft = W.draft_meta_ad_set_update(config, ad_set_id="20", remove_end_date=True)
    assert draft["requires_double_confirm"] is True
    _apply(config, draft)
    assert meta.sent() == [("20", {"end_time": "0"})]
    meta.put(ad_set(daily_budget="0", lifetime_budget="5000", end_time=END))
    assert "needs an end date" in W.draft_meta_ad_set_update(config, ad_set_id="20", remove_end_date=True)["error"]


@pytest.mark.parametrize(("day", "start", "text"), [
    ("2026-12-24", START, "in the past"), ("2026-12-28", "2027-01-05T00:00:00+0100", "before the ad set starts"),
])
def test_end_dates_that_make_no_sense(meta, config, day, start, text):  # noqa: F811
    meta.put(ad_set(start_time=start))
    assert text in W.draft_meta_ad_set_update(config, ad_set_id="20", end_date=day)["error"]


def test_an_empty_or_contradictory_update_is_refused_without_a_call(meta, config):  # noqa: F811
    for kwargs in ({}, {"daily_budget": 5, "lifetime_budget": 50}, {"end_date": "2027-01-01", "remove_end_date": True},
                   {"end_date": "soon"}):
        assert W.draft_meta_ad_set_update(config, ad_set_id="20", **kwargs)["error"] == "Validation failed"
    for kwargs in ({}, {"spending_limit": 5, "remove_spending_limit": True}):
        assert W.draft_meta_campaign_update(config, campaign_id="10", **kwargs)["error"] == "Validation failed"
    assert W.draft_meta_ad_set_update(config, ad_set_id="20/ads", daily_budget=5)["error"] == "Validation failed"
    assert meta.calls == []


# ---------------------------------------------------------------------------
# When Meta's answer is missing or odd
# ---------------------------------------------------------------------------


def _lost(graph, *, arrived):  # noqa: F811
    """The change runs into a timeout; ``arrived`` says whether Meta carried it out."""
    def answer(params):
        if arrived:
            graph.objects["10"]["status"] = params["status"]
        raise requests.Timeout

    graph.on("10", answer, "POST")


def test_a_lost_answer_is_looked_up(meta, config):  # noqa: F811
    meta.put(campaign())
    _lost(meta, arrived=True)
    draft = W.draft_meta_status(config, action="pause", entity_type="campaign", entity_id="10")
    assert _apply(config, draft)["status"] == "PAUSED"

    meta.put(campaign())
    _lost(meta, arrived=False)
    draft = W.draft_meta_status(config, action="pause", entity_type="campaign", entity_id="10")
    with pytest.raises(ValueError, match="Nothing changed at Meta"):
        _apply(config, draft)


def test_a_lost_answer_that_cannot_be_looked_up_retires_the_plan(meta, config):  # noqa: F811
    from adloop.safety.outcomes import PartialApplyError

    meta.put(campaign())
    draft = W.draft_meta_status(config, action="pause", entity_type="campaign", entity_id="10")
    plan = get_plan(draft["plan_id"])
    meta.on("10", [campaign(), requests.ConnectionError()])
    meta.on("10", requests.Timeout(), "POST")
    with pytest.raises(PartialApplyError, match="may or may not"):
        W.apply_plan(config, plan)


def test_a_value_meta_does_not_show_yet_is_reported(meta, config):  # noqa: F811
    meta.put(ad_set())
    meta.on("20", {"success": True}, "POST")
    result = _apply(config, W.draft_meta_ad_set_update(config, ad_set_id="20", daily_budget=25))
    assert "still shows another value for daily_budget" in result["warning"] and "confirmed" not in result


def test_a_change_meta_refuses_reaches_the_user_with_its_reason(meta, config):  # noqa: F811
    meta.put(ad_set())
    meta.on("20", graph_error(100, "Invalid parameter", error_user_msg="Your budget is too low."), "POST")
    draft = W.draft_meta_ad_set_update(config, ad_set_id="20", daily_budget=1)
    with pytest.raises(Exception, match="Your budget is too low"):
        _apply(config, draft)


# ---------------------------------------------------------------------------
# The tools
# ---------------------------------------------------------------------------


def test_the_tools_pass_their_arguments_on(meta, served):  # noqa: F811
    meta.put(campaign())
    meta.put(ad_set(status="PAUSED"))
    assert server.pause_meta_entity(entity_type="campaign", entity_id="10")["changes"]["target_status"] == "PAUSED"
    assert server.enable_meta_entity(entity_type="ad_set", entity_id="20")["changes"]["target_status"] == "ACTIVE"
    assert server.update_meta_campaign(campaign_id="10", daily_budget=25)["changes"]["new_daily_budget"] == 25
    changed = server.update_meta_ad_set(ad_set_id="20", daily_budget=25, end_date="2027-02-01")["changes"]
    assert changed["new_daily_budget"] == 25 and changed["new_end_date"] == "2027-02-01 23:59"
    assert meta.sent() == []


def test_the_card_says_what_a_pause_does():
    from adloop.safety.card_view import _effect

    changes = {"current_status": "ACTIVE", "target_status": "PAUSED"}
    assert _effect("meta_set_status", "campaign", changes) == _effect("linkedin_set_status", "campaign", changes)


def test_the_card_shows_old_and_new_amounts(meta, config):  # noqa: F811
    from adloop.safety.card_view import card_view

    meta.put(ad_set(daily_budget="0", lifetime_budget="30000", end_time=END))
    meta.on("20/insights", spend(100))
    draft = W.draft_meta_ad_set_update(config, ad_set_id="20", lifetime_budget=400, end_date="2027-01-31")
    rows = {row.get("label"): row for row in card_view(draft["changes"])["rows"]}
    budget, end = rows["Lifetime budget"], rows["End date"]
    assert (budget["from"], budget["to"]) == ("300.00 EUR", "400.00 EUR")
    assert (end["from"], end["to"]) == ("2027-01-04 13:00", "2027-01-31 23:59")
    assert rows["Spent so far"]["text"] == "100.00 EUR"
