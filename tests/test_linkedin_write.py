"""LinkedIn Ads writes: pause and enable, campaign and campaign group updates (no network).

The Marketing API has no validate-only mode, so the drafts read the target,
the dry run reads it again and compares, and the apply sends a Rest.li
partial update with only the fields that change.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from adloop.config import AdLoopConfig, LinkedInAdsConfig, SafetyConfig
from adloop.linkedin_ads import write as W
from adloop.linkedin_ads.auth import LinkedInAdsApiError
from adloop.safety.preview import get_plan

ACCOUNT = "562166034"
META = {"ad_account_id": ACCOUNT, "name": "AdLoop", "currency": "EUR", "type": "BUSINESS"}
START_MS = 1797358321065


def _config(**safety) -> AdLoopConfig:
    return AdLoopConfig(
        linkedin_ads=LinkedInAdsConfig(client_id="cid", client_secret="secret-value", ad_account_id=ACCOUNT),
        safety=SafetyConfig(max_daily_budget=100.0, **safety),
    )


@pytest.fixture
def linkedin(monkeypatch):
    """Entities by path; writes recorded instead of sent."""
    state = {
        "entities": {
            f"adAccounts/{ACCOUNT}/adCampaignGroups/11": {
                "id": 11, "name": "Group", "status": "ACTIVE", "runSchedule": {"start": START_MS},
                "servingStatuses": ["RUNNABLE"],
            },
            f"adAccounts/{ACCOUNT}/adCampaigns/22": {
                "id": 22, "name": "Campaign", "status": "ACTIVE", "campaignGroup": "urn:li:sponsoredCampaignGroup:11",
                "costType": "CPC", "optimizationTargetType": "NONE",
                "dailyBudget": {"amount": "50.00", "currencyCode": "EUR"},
                "unitCost": {"amount": "10.00", "currencyCode": "EUR"},
                "runSchedule": {"start": START_MS}, "servingStatuses": ["RUNNABLE"],
            },
            f"adAccounts/{ACCOUNT}/creatives/urn%3Ali%3AsponsoredCreative%3A33": {
                "id": "urn:li:sponsoredCreative:33", "name": "Ad", "intendedStatus": "ACTIVE",
                "campaign": "urn:li:sponsoredCampaign:22", "review": {"status": "APPROVED"},
            },
        },
        "writes": [],
    }

    def li_get(config, path, params=None, **kw):
        if path not in state["entities"]:
            raise LinkedInAdsApiError("not found", status=404)
        return state["entities"][path]

    def li_write(config, path, body, **kw):
        state["writes"].append((path, body))
        return {}, {}

    monkeypatch.setattr(W, "li_get", li_get)
    monkeypatch.setattr(W, "li_write", li_write)
    monkeypatch.setattr(W, "account_meta", lambda config, ad_account_id="": META)
    return state


def _apply(config, draft):
    assert "plan_id" in draft, draft
    plan = get_plan(draft["plan_id"])
    W.preflight(config, plan)
    return W.apply_plan(config, plan)


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def test_pausing_a_campaign_sends_only_its_status(linkedin):
    config = _config()
    draft = W.draft_linkedin_status(config, action="pause", entity_type="campaign", entity_id="22")
    preview = draft["changes"]
    assert (preview["current_status"], preview["target_status"]) == ("ACTIVE", "PAUSED")

    result = _apply(config, draft)

    assert linkedin["writes"] == [(f"adAccounts/{ACCOUNT}/adCampaigns/22", {"patch": {"$set": {"status": "PAUSED"}}})]
    assert result["status"] == "PAUSED"


def test_an_ad_is_addressed_by_its_encoded_urn_and_intended_status(linkedin):
    config = _config()
    _apply(config, W.draft_linkedin_status(config, action="pause", entity_type="creative", entity_id="33"))

    path, body = linkedin["writes"][0]
    assert path == f"adAccounts/{ACCOUNT}/creatives/urn%3Ali%3AsponsoredCreative%3A33"
    assert body == {"patch": {"$set": {"intendedStatus": "PAUSED"}}}


def test_an_ad_in_review_cannot_be_paused(linkedin):
    linkedin["entities"][f"adAccounts/{ACCOUNT}/creatives/urn%3Ali%3AsponsoredCreative%3A33"]["review"] = {"status": "PENDING"}

    draft = W.draft_linkedin_status(_config(), action="pause", entity_type="creative", entity_id="33")

    assert "in review" in draft["error"]


def test_launching_a_draft_needs_a_double_confirmation_and_names_a_paused_parent(linkedin):
    linkedin["entities"][f"adAccounts/{ACCOUNT}/adCampaigns/22"]["status"] = "DRAFT"
    linkedin["entities"][f"adAccounts/{ACCOUNT}/adCampaignGroups/11"]["status"] = "PAUSED"

    draft = W.draft_linkedin_status(_config(), action="enable", entity_type="campaign", entity_id="22")

    assert draft["requires_double_confirm"] is True
    assert any("launches a draft" in w for w in draft["warnings"])
    assert any("Group" in w and "PAUSED" in w for w in draft["warnings"])


def test_archived_entities_and_unchanged_statuses_are_refused(linkedin):
    linkedin["entities"][f"adAccounts/{ACCOUNT}/adCampaigns/22"]["status"] = "ARCHIVED"
    assert "can't be enabled" in W.draft_linkedin_status(_config(), action="enable", entity_type="campaign", entity_id="22")["error"]
    assert "already" in W.draft_linkedin_status(_config(), action="enable", entity_type="campaign_group", entity_id="11")["error"]


def test_a_status_changed_since_the_draft_stops_the_apply(linkedin):
    config = _config()
    draft = W.draft_linkedin_status(config, action="pause", entity_type="campaign", entity_id="22")
    linkedin["entities"][f"adAccounts/{ACCOUNT}/adCampaigns/22"]["status"] = "PAUSED"

    with pytest.raises(ValueError, match="status changed"):
        W.apply_plan(config, get_plan(draft["plan_id"]))
    assert linkedin["writes"] == []


# ---------------------------------------------------------------------------
# Campaign updates
# ---------------------------------------------------------------------------


def test_a_campaign_update_sends_only_the_fields_that_change(linkedin):
    config = _config()
    end = (datetime.now(timezone.utc).date() + timedelta(days=10)).isoformat()
    draft = W.draft_linkedin_campaign_update(config, campaign_id="22", daily_budget=60, bid=12, end_date=end)
    changes = draft["changes"]
    assert (changes["current_daily_budget"], changes["new_daily_budget"]) == (50.0, 60.0)
    assert (changes["current_bid"], changes["new_bid"]) == (10.0, 12.0)
    assert any("150 %" in w for w in draft["warnings"])

    _apply(config, draft)

    path, body = linkedin["writes"][0]
    assert path == f"adAccounts/{ACCOUNT}/adCampaigns/22"
    patch = body["patch"]["$set"]
    assert patch["dailyBudget"] == {"amount": "60.00", "currencyCode": "EUR"}
    assert patch["unitCost"] == {"amount": "12.00", "currencyCode": "EUR"}
    assert patch["runSchedule"]["start"] == START_MS
    assert datetime.fromtimestamp(patch["runSchedule"]["end"] / 1000, tz=timezone.utc).isoformat().startswith(end + "T23:59:59")


def test_budget_and_bid_caps_hold(linkedin):
    config = _config(max_bid_increase_pct=50)
    assert "exceeds" in W.draft_linkedin_campaign_update(config, campaign_id="22", daily_budget=150)["error"]
    assert "exceeds" in W.draft_linkedin_campaign_update(config, campaign_id="22", bid=20)["error"]


def test_automated_bidding_has_no_bid_to_set(linkedin):
    linkedin["entities"][f"adAccounts/{ACCOUNT}/adCampaigns/22"]["optimizationTargetType"] = "MAX_CLICK"

    assert "automated bidding" in W.draft_linkedin_campaign_update(_config(), campaign_id="22", bid=5)["error"]


def test_removing_the_total_budget_or_end_date_needs_a_double_confirmation(linkedin):
    campaign = linkedin["entities"][f"adAccounts/{ACCOUNT}/adCampaigns/22"]
    campaign["totalBudget"] = {"amount": "500.00", "currencyCode": "EUR"}
    campaign["runSchedule"] = {"start": START_MS, "end": START_MS + 86_400_000 * 30}
    config = _config()

    draft = W.draft_linkedin_campaign_update(config, campaign_id="22", remove_total_budget=True, remove_end_date=True)

    assert draft["requires_double_confirm"] is True
    _apply(config, draft)
    patch = linkedin["writes"][0][1]["patch"]
    assert patch["$delete"] == ["totalBudget"]
    assert patch["$set"]["runSchedule"] == {"start": START_MS}


def test_a_past_end_date_and_an_empty_update_are_refused(linkedin):
    assert "in the past" in W.draft_linkedin_campaign_update(_config(), campaign_id="22", end_date="2020-01-01")["error"]
    assert "Nothing to change" in str(W.draft_linkedin_campaign_update(_config(), campaign_id="22"))


def test_a_budget_changed_in_linkedin_since_the_draft_stops_the_apply(linkedin):
    config = _config()
    draft = W.draft_linkedin_campaign_update(config, campaign_id="22", daily_budget=60)
    linkedin["entities"][f"adAccounts/{ACCOUNT}/adCampaigns/22"]["dailyBudget"] = {"amount": "70.00", "currencyCode": "EUR"}

    with pytest.raises(ValueError, match="dailyBudget changed"):
        W.apply_plan(config, get_plan(draft["plan_id"]))
    assert linkedin["writes"] == []


# ---------------------------------------------------------------------------
# Campaign groups
# ---------------------------------------------------------------------------


def test_a_campaign_group_gets_a_total_budget_and_an_end_date(linkedin):
    config = _config()
    end = (datetime.now(timezone.utc).date() + timedelta(days=30)).isoformat()
    _apply(config, W.draft_linkedin_campaign_group_update(config, campaign_group_id="11", total_budget=1000, end_date=end))

    path, body = linkedin["writes"][0]
    assert path == f"adAccounts/{ACCOUNT}/adCampaignGroups/11"
    assert body["patch"]["$set"]["totalBudget"] == {"amount": "1000.00", "currencyCode": "EUR"}
    assert body["patch"]["$set"]["runSchedule"]["start"] == START_MS


def test_a_group_total_budget_needs_an_end_date(linkedin):
    assert "end date" in W.draft_linkedin_campaign_group_update(_config(), campaign_group_id="11", total_budget=100)["error"]

    group = linkedin["entities"][f"adAccounts/{ACCOUNT}/adCampaignGroups/11"]
    group["totalBudget"] = {"amount": "100.00", "currencyCode": "EUR"}
    group["runSchedule"] = {"start": START_MS, "end": START_MS + 86_400_000 * 30}
    assert "can't be removed" in W.draft_linkedin_campaign_group_update(_config(), campaign_group_id="11", remove_end_date=True)["error"]


def test_an_unmapped_account_gets_a_hint_that_names_the_portal_page():
    from adloop.server import _structured_error

    exc = LinkedInAdsApiError(
        "LinkedIn API returned 403 for adAccounts/1/adCampaigns/2: Your application is not configured to access "
        "the related advertiser account(s), please ensure you have added the account ID(s) in your Account "
        "Management list.",
        status=403,
    )
    result = _structured_error("pause_linkedin_entity", exc)

    assert result["auth_error"] == "LINKEDIN_ADS_ACCOUNT_NOT_MAPPED"
    assert "View Ad Accounts" in result["hint"]


# ---------------------------------------------------------------------------
# Total budgets and the daily cap (100 a day here)
# ---------------------------------------------------------------------------


def _in(days: int) -> str:
    return (datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat()


def _only_total(linkedin, amount: str, days: int) -> dict:
    """The campaign, with a total budget and an end date instead of a daily budget."""
    campaign = linkedin["entities"][f"adAccounts/{ACCOUNT}/adCampaigns/22"]
    del campaign["dailyBudget"]
    campaign["totalBudget"] = {"amount": amount, "currencyCode": "EUR"}
    campaign["runSchedule"] = {"start": START_MS, "end": W._end_of_day_ms(datetime.now(timezone.utc).date() + timedelta(days=days))}
    return campaign


def _only_total_budget(linkedin, amount: str) -> None:
    linkedin["entities"][f"adAccounts/{ACCOUNT}/adCampaigns/22"]["totalBudget"]["amount"] = amount


def test_a_total_budget_without_a_daily_one_counts_against_the_cap_by_its_share_per_day(linkedin):
    config = _config()
    _only_total(linkedin, "500.00", 10)
    refused = W.draft_linkedin_campaign_update(config, campaign_id="22", total_budget=2000)
    assert "exceeds maximum 100.00" in refused["error"] and "days left" in refused["error"]

    fits = W.draft_linkedin_campaign_update(config, campaign_id="22", total_budget=900)
    assert fits["changes"]["daily_equivalent"] == 90.0
    _apply(config, fits)

    # A daily budget holds the spending back itself, so the total is only a limit.
    campaign = linkedin["entities"][f"adAccounts/{ACCOUNT}/adCampaigns/22"]
    campaign["dailyBudget"] = {"amount": "50.00", "currencyCode": "EUR"}
    assert "plan_id" in W.draft_linkedin_campaign_update(config, campaign_id="22", total_budget=2000)


def test_an_earlier_end_date_squeezes_the_total_budget_into_fewer_days(linkedin):
    config = _config()
    _only_total(linkedin, "900.00", 10)
    assert "exceeds" in W.draft_linkedin_campaign_update(config, campaign_id="22", end_date=_in(3))["error"]
    assert "exceeds" in W.draft_linkedin_campaign_update(config, campaign_id="22", remove_end_date=True)["error"]
    # Later spreads it thinner, which never needs the cap.
    _only_total_budget(linkedin, "9000.00")
    assert "plan_id" in W.draft_linkedin_campaign_update(config, campaign_id="22", end_date=_in(20))


def test_the_only_budget_of_a_campaign_is_not_removed(linkedin):
    _only_total(linkedin, "500.00", 10)
    assert "only limit" in W.draft_linkedin_campaign_update(_config(), campaign_id="22", remove_total_budget=True)["error"]
    assert "plan_id" in W.draft_linkedin_campaign_update(_config(), campaign_id="22", remove_total_budget=True, daily_budget=40)


def test_the_cap_and_the_daily_budget_are_checked_again_at_apply(linkedin):
    config = _config()
    campaign = _only_total(linkedin, "500.00", 10)
    plan = get_plan(W.draft_linkedin_campaign_update(config, campaign_id="22", total_budget=900)["plan_id"])
    config.safety.max_daily_budget = 50
    with pytest.raises(ValueError, match="exceeds maximum 50.00"):
        W.apply_plan(config, plan)
    config.safety.max_daily_budget = 100
    campaign["runSchedule"] = {"start": START_MS, "end": campaign["runSchedule"]["end"] - 86_400_000}
    with pytest.raises(ValueError, match="runSchedule changed"):
        W.apply_plan(config, plan)
    assert linkedin["writes"] == []


def test_a_group_total_counts_only_when_linkedin_spends_from_it(linkedin):
    config = _config()
    group = linkedin["entities"][f"adAccounts/{ACCOUNT}/adCampaignGroups/11"]
    limit = W.draft_linkedin_campaign_group_update(config, campaign_group_id="11", total_budget=5000, end_date=_in(10))
    assert "daily_equivalent" not in limit["changes"]

    group["budgetOptimization"] = {"budgetOptimizationStrategy": "DYNAMIC"}
    refused = W.draft_linkedin_campaign_group_update(config, campaign_group_id="11", total_budget=5000, end_date=_in(10))
    assert "exceeds maximum 100.00" in refused["error"]
    fits = W.draft_linkedin_campaign_group_update(config, campaign_group_id="11", total_budget=900, end_date=_in(10))
    assert fits["changes"]["daily_equivalent"] == 90.0 and "budget optimization is on" in fits["warnings"][0]
    _apply(config, fits)
