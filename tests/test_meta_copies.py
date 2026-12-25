"""Copying Meta campaigns, ad sets and ads (no network)."""

from __future__ import annotations

import json

import pytest
import requests

from adloop.ads.write import confirm_and_apply
from adloop.meta_ads import copies as X
from adloop.meta_ads import write as W
from adloop.safety.outcomes import PartialApplyError
from adloop.safety.preview import get_plan
from tests.test_meta_ads import config, graph, graph_error  # noqa: F401 - fixtures
from tests.test_meta_write import START, _apply, ad, ad_set, campaign, meta  # noqa: F401 - fixtures


@pytest.fixture
def tree(meta):  # noqa: F811
    """A campaign with two ad sets and three ads, and a Meta that copies them."""
    meta.put(campaign(daily_budget=None))
    meta.put(ad_set(campaign={"id": "10", "name": "Winter", "objective": "OUTCOME_TRAFFIC", "status": "ACTIVE"}))
    meta.put(ad())
    meta.on("10/adsets", {"data": [{"id": "20", "name": "Germany", "status": "ACTIVE", "daily_budget": "2000"},
                                   {"id": "21", "name": "Austria", "status": "PAUSED", "daily_budget": "1000"},
                                   {"id": "22", "name": "Old", "status": "ARCHIVED"}]})
    meta.on("10/ads", {"data": [{"id": "30", "name": "Blue", "status": "ACTIVE", "adset_id": "20"},
                                {"id": "31", "name": "Red", "status": "ACTIVE", "adset_id": "20"},
                                {"id": "32", "name": "Green", "status": "PAUSED", "adset_id": "21"}]})
    meta.on("20/ads", {"data": [{"id": "30", "name": "Blue", "status": "ACTIVE", "adset_id": "20"}]})
    for source, key, new in (("10", "campaign", "110"), ("20", "adset", "120"), ("21", "adset", "121"), ("30", "ad", "130"),
                             ("31", "ad", "131"), ("32", "ad", "132")):
        meta.on(f"{source}/copies", {f"copied_{key}_id": new}, "POST")
        meta.on(new, {"id": new, "name": "copied", "status": "PAUSED", "effective_status": "PAUSED"})
    return meta


def bodies(tree):
    return [(path, {k: json.loads(v) if v[:1] == "{" else v for k, v in params.items()}) for path, params in tree.sent()]


def test_a_campaign_is_copied_piece_by_piece_into_a_paused_copy(tree, config):  # noqa: F811
    draft = X.draft_meta_copy(config, entity_type="campaign", entity_id="10", name_suffix="Spring")
    changes = draft["changes"]
    assert changes["entity_name"] == "Winter Spring" and changes["status_on_create"] == "PAUSED"
    assert changes["ad_sets"] == ["Germany", "Austria"] and changes["ads"] == ["Blue", "Red", "Green"]
    assert changes["ad_sets_daily_budget"] == 30 and tree.sent() == []
    dry = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=True)
    assert dry["status"] == "DRY_RUN_SUCCESS" and tree.sent() == []

    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert done["status"] == "APPLIED", done
    assert done["result"]["campaign_id"] == "110" and done["result"]["ads_copied"] == 3
    calls = bodies(tree)
    assert [p for p, _ in calls] == ["10/copies", "20/copies", "21/copies", "30/copies", "31/copies", "32/copies"]
    assert calls[0][1] == {"status_option": "PAUSED", "deep_copy": "false", "rename_options": {
        "rename_strategy": "ONLY_TOP_LEVEL_RENAME", "rename_suffix": " Spring"}}
    assert calls[1][1]["campaign_id"] == "110" and calls[1][1]["status_option"] == "INHERITED_FROM_SOURCE"
    assert [b["adset_id"] for _, b in calls[3:]] == ["120", "120", "121"]
    assert calls[1][1]["rename_options"] == {"rename_strategy": "NO_RENAME"}


def test_an_ad_set_goes_into_another_campaign_with_new_dates(tree, config):  # noqa: F811
    tree.put(campaign(id="11", name="Summer", objective="OUTCOME_TRAFFIC", daily_budget=None))
    draft = X.draft_meta_copy(config, entity_type="ad_set", entity_id="20", campaign_id="11", start_date="2027-02-01",
                              end_date="2027-02-14")
    assert draft["changes"]["copied_into"] == "Summer (11)"
    assert any("its own budget on top" in w for w in draft["warnings"])
    result = _apply(config, draft)
    path, body = bodies(tree)[0]
    assert (path, body["campaign_id"], body["deep_copy"]) == ("20/copies", "11", "false")
    assert body["start_time"] == "2027-02-01T00:00:00+0100" and body["end_time"] == "2027-02-14T23:59:59+0100"
    assert result["ad_set_id"] == "120" and bodies(tree)[1] == ("30/copies", {
        "status_option": "INHERITED_FROM_SOURCE", "rename_options": {"rename_strategy": "NO_RENAME"}, "adset_id": "120"})


def test_an_ad_stays_in_its_ad_set_unless_another_is_named(tree, config):  # noqa: F811
    draft = X.draft_meta_copy(config, entity_type="ad", entity_id="30")
    assert "the same as the original" in draft["changes"]["copied_into"]
    assert _apply(config, draft)["ad_id"] == "130" and "adset_id" not in bodies(tree)[0][1]


def test_a_copy_that_stops_halfway_names_what_exists(tree, config):  # noqa: F811
    tree.on("31/copies", graph_error(100, "Invalid parameter", error_user_msg="This ad can't be copied."), "POST")
    draft = X.draft_meta_copy(config, entity_type="campaign", entity_id="10")
    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert done["status"] == "PARTIAL_APPLY", done
    assert "2 of 2 ad sets and 1 of 3 ads" in done["error"] and "This ad can't be copied" in done["error"]
    assert "110" in done["error"] and "paused" in done["error"]


def test_a_lost_answer_is_looked_up_by_the_new_name(tree, config):  # noqa: F811
    tree.on("30/copies", requests.Timeout(), "POST")
    draft = X.draft_meta_copy(config, entity_type="ad", entity_id="30")
    tree.on("20/ads", {"data": [{"id": "130", "name": "Blue (copy)", "created_time": "2026-12-25T12:00:00+0000"}]})
    assert _apply(config, draft)["ad_id"] == "130"
    tree.on("20/ads", {"data": []})
    draft = X.draft_meta_copy(config, entity_type="ad", entity_id="30")
    with pytest.raises(PartialApplyError, match="get_meta_ads for 'Blue"):
        W.apply_plan(config, get_plan(draft["plan_id"]))


def test_a_changed_original_stops_the_copy(tree, config):  # noqa: F811
    draft = X.draft_meta_copy(config, entity_type="ad_set", entity_id="20")
    tree.objects["20"]["daily_budget"] = "5000"
    with pytest.raises(ValueError, match="changed in Meta since the draft"):
        W.apply_plan(config, get_plan(draft["plan_id"]))
    assert tree.sent() == []


def test_budgets_above_the_limit_are_not_copied_along(tree, config):  # noqa: F811
    tree.objects["20"]["daily_budget"] = "50000"
    assert "exceeds maximum" in X.draft_meta_copy(config, entity_type="ad_set", entity_id="20")["error"]
    tree.objects["20"] |= {"daily_budget": None, "lifetime_budget": "100000", "start_time": START,
                           "end_time": "2026-12-28T23:59:59+0100"}
    assert "exceeds maximum" in X.draft_meta_copy(config, entity_type="ad_set", entity_id="20")["error"]


@pytest.mark.parametrize(("args", "text"), [
    ({"entity_type": "page"}, "entity_type must be one of"),
    ({"entity_id": "abc"}, "entity_id"),
    ({"campaign_id": "11"}, "leave it out"),
    ({"entity_type": "ad", "entity_id": "30", "start_date": "2027-02-01"}, "no dates of its own"),
    ({"start_date": "2026-12-01"}, "in the past"),
    ({"end_date": "2026-12-20"}, "before the start"),
    ({"entity_id": "99"}, "has no campaign"),
    ({"name_suffix": "x" * 400}, "characters"),
])
def test_copies_refused_before_a_preview(tree, config, args, text):  # noqa: F811
    tree.on("99", graph_error(100, subcode=33))
    result = X.draft_meta_copy(config, **{"entity_type": "campaign", "entity_id": "10", **args})
    assert "plan_id" not in result and text in json.dumps(result)


def test_places_that_do_not_fit_are_refused(tree, config):  # noqa: F811
    tree.put(campaign(id="11", name="Sales", objective="OUTCOME_SALES", daily_budget=None))
    tree.put(campaign(id="12", name="Shared", objective="OUTCOME_TRAFFIC", daily_budget="1000"))
    assert "same objective" in X.draft_meta_copy(config, entity_type="ad_set", entity_id="20", campaign_id="11")["error"]
    assert "holds the budget itself" in X.draft_meta_copy(config, entity_type="ad_set", entity_id="20",
                                                         campaign_id="12")["error"]


def test_a_large_campaign_is_refused(tree, config):  # noqa: F811
    tree.on("10/ads", {"data": [{"id": str(i), "name": "A", "status": "ACTIVE", "adset_id": "20"} for i in range(40, 70)]})
    assert "up to 25 objects" in X.draft_meta_copy(config, entity_type="campaign", entity_id="10")["error"]
