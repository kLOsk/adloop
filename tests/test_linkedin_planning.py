"""LinkedIn planning: targeting search, audience size, bid guidance, budget arithmetic."""

from __future__ import annotations

import pytest

from adloop.config import AdLoopConfig, LinkedInAdsConfig
from adloop.linkedin_ads import client as li_client
from adloop.linkedin_ads import planning as plan
from adloop.linkedin_ads import read as li_read
from adloop.linkedin_ads import targeting as tgt


def _config() -> AdLoopConfig:
    return AdLoopConfig(linkedin_ads=LinkedInAdsConfig(client_id="cid", client_secret="sec", ad_account_id="518506379"))


ACCOUNT = {"id": 518506379, "name": "NachweisHub", "currency": "EUR", "status": "ACTIVE"}
CAMPAIGN = {"id": 474210143, "name": "Test 1", "status": "PAUSED", "targetingCriteria": {"include": {"and": [
    {"or": {"urn:li:adTargetingFacet:jobFunctions": ["urn:li:function:18"]}},
    {"or": {"urn:li:adTargetingFacet:locations": ["urn:li:geo:101282230"]}},
]}}}
FACETS = [
    {"facetName": "titles", "availableEntityFinders": ["AD_TARGETING_FACET", "TYPEAHEAD"]},
    {"facetName": "seniorities", "availableEntityFinders": ["AD_TARGETING_FACET"]},
    {"facetName": "employers", "availableEntityFinders": ["TYPEAHEAD", "SIMILAR_ENTITIES"]},
    {"facetName": "locations", "availableEntityFinders": ["AD_TARGETING_FACET", "TYPEAHEAD"]},
    {"facetName": "jobFunctions", "availableEntityFinders": ["AD_TARGETING_FACET"]},
    {"facetName": "audienceMatchingSegments", "availableEntityFinders": ["$UNKNOWN"]},
]
GUIDANCE = {
    "CPM": {"suggestedBid": {"min": {"amount": "62.00", "currencyCode": "USD"},
                             "default": {"amount": "92.11", "currencyCode": "USD"},
                             "max": {"amount": "194.52", "currencyCode": "USD"}},
            "bidLimits": {"min": {"amount": "2.0", "currencyCode": "USD"}, "max": {"amount": "300.0", "currencyCode": "USD"}},
            "dailyBudgetLimits": {"min": {"amount": "10.0", "currencyCode": "USD"}}},
    "CPC": {"suggestedBid": {"default": {"amount": "19.98", "currencyCode": "USD"}}},
}


class Api:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.audience = 11000
        self.history = {90: [], 365: [{"impressions": 1346, "clicks": 4, "costInLocalCurrency": "228.75"}]}
        self.guidance_currency = "USD"
        self.history_calls = 0

    def __call__(self, config, path, params=None, finder=False):
        params = params or {}
        self.calls.append((path, params))
        if path == "adAccounts/518506379":
            return ACCOUNT
        if path.endswith("/adCampaigns"):
            return {"elements": [CAMPAIGN]}
        if path == "adTargetingFacets":
            return {"elements": FACETS}
        if path == "adTargetingEntities":
            if params["q"] == "typeahead":
                if "Bauleiter" in params["query"]:
                    return {"elements": []}
                return {"elements": [{"urn": "urn:li:title:531", "name": "Construction Manager"}]}
            if params["q"] == "adTargetingFacet":
                return {"elements": [{"urn": "urn:li:seniority:5", "name": "Manager"},
                                     {"urn": "urn:li:seniority:6", "name": "Director"}]}
            return {"elements": [{"urn": "urn:li:function:18", "name": "Operations"},
                                 {"urn": "urn:li:geo:101282230", "name": "Germany"}]}
        if path == "audienceCounts":
            return {"elements": [{"active": 0, "total": self.audience}]}
        if path == "adBudgetPricing":
            g = GUIDANCE[params["bidType"]]
            if self.guidance_currency != "USD":
                g = {k: {kk: dict(vv, currencyCode=self.guidance_currency) for kk, vv in v.items()} for k, v in g.items()}
            return {"elements": [g]}
        if path == "adAnalytics":
            # First the last 90 days, then (if empty) the last year.
            self.history_calls += 1
            return {"elements": self.history[90 if self.history_calls % 2 else 365]}
        raise AssertionError(path)


@pytest.fixture
def api(monkeypatch):
    fake = Api()
    plan.reset_facet_cache()
    tgt.reset_name_cache()
    for module in (plan, tgt, li_read, li_client):
        monkeypatch.setattr(module, "li_get", fake)
    yield fake
    plan.reset_facet_cache()
    tgt.reset_name_cache()


# --- search ------------------------------------------------------------------


def test_search_uses_typeahead_where_linkedin_offers_it(api):
    result = plan.search_linkedin_targeting(_config(), facet="titles", query="Construction Manager")
    assert result["values"] == [{"urn": "urn:li:title:531", "name": "Construction Manager"}]
    _, params = next(c for c in api.calls if c[0] == "adTargetingEntities")
    assert params["facet"] == "urn%3Ali%3AadTargetingFacet%3Atitles"
    assert params["query"] == "Construction%20Manager"
    assert '"titles": ["<urn>"' in result["note"]


def test_small_facets_list_whole_and_filter_locally(api):
    assert [v["name"] for v in plan.search_linkedin_targeting(_config(), facet="seniorities")["values"]] == [
        "Manager", "Director"]
    assert [v["name"] for v in plan.search_linkedin_targeting(_config(), facet="seniorities", query="dir")["values"]] == [
        "Director"]


def test_search_hints_and_refusals(api):
    assert "English" in plan.search_linkedin_targeting(_config(), facet="titles", query="Bauleiter")["hint"]
    with pytest.raises(ValueError, match="by text"):
        plan.search_linkedin_targeting(_config(), facet="companies")
    with pytest.raises(ValueError, match="Unknown targeting facet"):
        plan.search_linkedin_targeting(_config(), facet="hobbies")
    with pytest.raises(ValueError, match="Campaign Manager"):
        plan.search_linkedin_targeting(_config(), facet="audienceMatchingSegments")


# --- estimate ----------------------------------------------------------------


def test_estimate_from_a_campaign_with_guidance_and_history(api):
    result = plan.estimate_linkedin_audience(_config(), campaign_id="474210143", daily_budget=50)
    assert result["audience_size"] == 11000
    assert result["targeting_summary"] == "Job functions: Operations AND Locations: Germany."
    assert result["bid_guidance"]["cpm"]["suggested_bid"] == {"min": 62.0, "default": 92.11, "max": 194.52,
                                                              "currency": "USD"}
    assert result["account_history"] == {"days": 365, "spend": 228.75, "cpm": 169.95, "cpc": 57.19, "ctr": 0.003}
    assert result["budget_plan"]["basis"] == "this account's last 365 days"
    assert result["budget_plan"]["impressions_per_day"] == 294
    assert any("in USD although the account bills in EUR" in n for n in result["notes"])
    assert any("below the 50,000" in i for i in result["insights"])
    pricing = [p for path, p in api.calls if path == "adBudgetPricing"]
    assert {p["bidType"] for p in pricing} == {"CPM", "CPC"}
    assert pricing[0]["targetingCriteria"].startswith("(include:(and:List((or:(urn%3Ali%3AadTargetingFacet%3AjobFunctions")


def test_a_what_if_replaces_one_facet_of_the_campaign(api):
    plan.estimate_linkedin_audience(_config(), campaign_id="474210143",
                                    targeting={"job_functions": [], "seniorities": ["urn:li:seniority:5"]},
                                    exclude={"companies": ["urn:li:organization:1"]})
    _, params = next(c for c in api.calls if c[0] == "audienceCounts")
    criteria = params["targetingCriteria"]
    assert "jobFunctions" not in criteria
    assert "seniorities:List(urn%3Ali%3Aseniority%3A5)" in criteria.replace("%3AadTargetingFacet%3A", ":")
    assert "exclude:(or:(urn%3Ali%3AadTargetingFacet%3Aemployers:List(urn%3Ali%3Aorganization%3A1)))" in criteria


def test_estimate_refusals(api):
    with pytest.raises(ValueError, match="location"):
        plan.estimate_linkedin_audience(_config(), targeting={"titles": ["urn:li:title:531"]})
    with pytest.raises(ValueError, match="URNs"):
        plan.estimate_linkedin_audience(_config(), targeting={"locations": ["Germany"]})
    with pytest.raises(ValueError, match="campaign_id"):
        plan.estimate_linkedin_audience(_config())
    with pytest.raises(ValueError, match="campaign_type"):
        plan.estimate_linkedin_audience(_config(), campaign_id="474210143", campaign_type="video_ads")
    with pytest.raises(ValueError, match="not in ad account"):
        plan.estimate_linkedin_audience(_config(), campaign_id="1")


def test_tiny_and_huge_audiences(api):
    api.audience = 200
    assert any("no campaign below 300" in i
               for i in plan.estimate_linkedin_audience(_config(), campaign_id="474210143")["insights"])
    api.audience = 20_000_000
    assert any("very broad" in i for i in plan.estimate_linkedin_audience(_config(), campaign_id="474210143")["insights"])


def test_without_history_guidance_in_the_account_currency_is_the_basis(api):
    api.history = {90: [], 365: []}
    api.guidance_currency = "EUR"
    result = plan.estimate_linkedin_audience(_config(), campaign_id="474210143", daily_budget=100)
    assert result["account_history"] is None
    assert result["budget_plan"]["basis"] == "LinkedIn's suggested bids"
    assert result["budget_plan"]["clicks_per_day"] == round(100 / 19.98, 1)
    assert "notes" not in result


def test_without_history_or_matching_currency_no_arithmetic(api):
    api.history = {90: [], 365: []}
    result = plan.estimate_linkedin_audience(_config(), campaign_id="474210143", daily_budget=100)
    assert "budget_plan" not in result
    assert any("not turned into impressions" in n for n in result["notes"])


def test_a_large_budget_on_a_small_audience_warns_about_frequency(api):
    api.audience = 1000
    result = plan.estimate_linkedin_audience(_config(), campaign_id="474210143", daily_budget=100)
    assert any("frequency will climb" in i for i in result["insights"])


def test_message_ads_are_priced_per_send(api):
    result = plan.estimate_linkedin_audience(_config(), campaign_id="474210143", campaign_type="message_ads",
                                             daily_budget=30)
    assert set(result["bid_guidance"]) == {"cost_per_send"}
    assert result["bid_guidance"]["cost_per_send"]["suggested_bid"]["default"] == 92.11
    pricing = [p for path, p in api.calls if path == "adBudgetPricing"]
    assert [(p["campaignType"], p["bidType"]) for p in pricing] == [("SPONSORED_INMAILS", "CPM")]
    assert not any(path == "adAnalytics" for path, _ in api.calls)  # impression costs say nothing about sends
    assert result["account_history"] is None and "budget_plan" not in result
    assert any("agreed to receive Sponsored Messaging" in n for n in result["notes"])
    assert any("below the 15,000" in i for i in result["insights"])


def test_message_ads_budget_in_the_guidance_currency(api):
    api.guidance_currency = "EUR"
    result = plan.estimate_linkedin_audience(_config(), campaign_id="474210143", campaign_type="message_ads",
                                             daily_budget=921.1)
    assert result["budget_plan"]["sends_per_day"] == 10
    assert result["budget_plan"]["days_until_each_member_could_get_one_message"] == 1100.0
