"""LinkedIn readable targeting and the conversion tracking audit."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pytest

from adloop.config import AdLoopConfig, LinkedInAdsConfig
from adloop.linkedin_ads import client as li_client
from adloop.linkedin_ads import conversions as conv
from adloop.linkedin_ads import read as li_read
from adloop.linkedin_ads import targeting as tgt


def _config() -> AdLoopConfig:
    return AdLoopConfig(linkedin_ads=LinkedInAdsConfig(client_id="cid", client_secret="sec", ad_account_id="518506379"))


ACCOUNT = {"id": 518506379, "name": "NachweisHub", "currency": "EUR", "status": "ACTIVE"}
TARGETING = {
    "include": {"and": [
        {"or": {"urn:li:adTargetingFacet:jobFunctions": ["urn:li:function:18", "urn:li:function:20"]}},
        {"or": {"urn:li:adTargetingFacet:staffCountRanges": ["urn:li:staffCountRange:(51,200)"]}},
        {"or": {"urn:li:adTargetingFacet:locations": ["urn:li:geo:101282230"]}},
    ]},
    "exclude": {"or": {"urn:li:adTargetingFacet:employers": ["urn:li:organization:1"]}},
}
PLACES_ONLY = {"include": {"and": [
    {"or": {"urn:li:adTargetingFacet:locations": ["urn:li:geo:101282230"]}},
    {"or": {"urn:li:adTargetingFacet:interfaceLocales": ["urn:li:locale:de_DE"]}},
]}}
ENTITY_NAMES = {
    "urn:li:function:18": "Operations",
    "urn:li:function:20": "Program and Project Management",
    "urn:li:staffCountRange:(51,200)": "51-200 employees",
    "urn:li:geo:101282230": "Germany",
    "urn:li:locale:de_DE": "German",
}


def _ms(days_ago: int) -> int:
    return int((datetime.now(timezone.utc) - timedelta(days=days_ago)).timestamp() * 1000)


class Api:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.segment_name: str | None = "Website visitors"
        self.campaigns = [
            {"id": 1, "name": "A", "status": "ACTIVE", "campaignGroup": "urn:li:sponsoredCampaignGroup:9",
             "objectiveType": "WEBSITE_CONVERSION", "targetingCriteria": TARGETING},
            {"id": 2, "name": "B", "status": "ACTIVE", "campaignGroup": "urn:li:sponsoredCampaignGroup:9",
             "objectiveType": "WEBSITE_VISIT", "targetingCriteria": TARGETING, "offsiteDeliveryEnabled": True},
            {"id": 3, "name": "C", "status": "PAUSED", "objectiveType": "BRAND_AWARENESS",
             "targetingCriteria": PLACES_ONLY},
        ]
        self.tags = [{"id": 9368401, "firstPartyTrackingEnabled": True}]
        self.domains = [{"domainName": "nachweishub.de", "lastCallbackAt": _ms(1), "blocked": False}]
        self.conversions = [{
            "id": 25899601, "name": "Sign Up", "type": "SIGN_UP", "enabled": True,
            "conversionMethod": "INSIGHT_TAG_URL_MATCH_RULES", "attributionType": "LAST_TOUCH_BY_CAMPAIGN",
            "postClickAttributionWindowSize": 90, "viewThroughAttributionWindowSize": 30,
            "valueType": "NO_VALUE", "value": {"amount": "0", "currencyCode": "EUR"},
            "lastCallbackAt": _ms(3), "campaigns": ["urn:li:sponsoredCampaign:1"],
            "urlMatchRuleExpression": [[{"matchValue": "https://nachweishub.de/dashboard", "matchType": "EXACT"}],
                                       [{"matchValue": "/verify-email", "matchType": "CONTAINS"}]],
        }]
        self.credited: list[dict] = []
        self.spend = [
            {"pivotValues": ["urn:li:sponsoredCampaign:1"], "costInLocalCurrency": "100"},
            {"pivotValues": ["urn:li:sponsoredCampaign:2"], "costInLocalCurrency": "50.5"},
            {"pivotValues": ["urn:li:sponsoredCampaign:3"], "costInLocalCurrency": "20"},
        ]

    def __call__(self, config, path, params=None, finder=False):
        params = params or {}
        self.calls.append((path, params))
        if path == "adAccounts/518506379":
            return ACCOUNT
        if path.endswith("/adCampaignGroups"):
            return {"elements": [{"id": 9, "name": "GU Test"}]}
        if path.endswith("/adCampaigns"):
            return {"elements": self.campaigns}
        if path == "adTargetingEntities":
            # LinkedIn answers once per facet a value fits; names repeat.
            wanted = [u for u in ENTITY_NAMES if quote(u, safe="") in params["urns"]]
            elements = [{"urn": u, "name": ENTITY_NAMES[u], "facetUrn": "x"} for u in wanted]
            return {"elements": elements + elements}
        if path.startswith("adSegments/"):
            if self.segment_name is None:
                raise RuntimeError("not yours")
            return {"name": self.segment_name}
        if path == "insightTags":
            return {"elements": self.tags}
        if path == "insightTagDomains":
            return {"elements": self.domains}
        if path == "conversions":
            return {"elements": self.conversions}
        if path == "adAnalytics":
            return {"elements": self.credited if params["pivot"] == "CONVERSION" else self.spend}
        raise AssertionError(path)


@pytest.fixture
def api(monkeypatch):
    fake = Api()
    tgt.reset_name_cache()
    for module in (tgt, conv, li_read, li_client):
        monkeypatch.setattr(module, "li_get", fake)
    yield fake
    tgt.reset_name_cache()


# --- targeting ---------------------------------------------------------------


def test_targeting_reads_as_a_sentence_with_names(api):
    result = tgt.get_linkedin_targeting(_config())
    a = result["campaigns"][0]
    assert a["summary"] == (
        "Job functions: Operations, Program and Project Management AND Company size: 51-200 employees "
        "AND Locations: Germany; excluding Companies: urn:li:organization:1."
    )
    assert a["include"][0][0] == {"facet": "jobFunctions", "label": "Job functions", "values": [
        {"urn": "urn:li:function:18", "name": "Operations"},
        {"urn": "urn:li:function:20", "name": "Program and Project Management"}]}
    assert a["exclude"][0]["values"] == [{"urn": "urn:li:organization:1", "name": None}]
    assert a["campaign_group_name"] == "GU Test"


def test_targeting_names_come_from_one_lookup_and_are_cached(api):
    tgt.get_linkedin_targeting(_config())
    tgt.get_linkedin_targeting(_config())
    lookups = [p for path, p in api.calls if path == "adTargetingEntities"]
    assert len(lookups) == 2  # second run only asks for the one LinkedIn could not name
    assert lookups[0]["urns"].startswith("List(urn%3Ali%3Afunction%3A18,")
    assert lookups[1]["urns"] == "List(urn%3Ali%3Aorganization%3A1)"


def test_targeting_insights_twins_places_only_and_widening(api):
    insights = " | ".join(tgt.get_linkedin_targeting(_config())["insights"])
    assert "target only places and languages" in insights and ": C." in insights
    assert "exactly the same audience" in insights and "A, B" in insights
    assert "1 active campaign(s) reach beyond this targeting" in insights


def test_targeting_for_one_campaign_and_an_unknown_one(api):
    result = tgt.get_linkedin_targeting(_config(), campaign_id="urn:li:sponsoredCampaign:3")
    assert [c["campaign_id"] for c in result["campaigns"]] == ["3"]
    assert result["campaigns"][0]["summary"] == "Locations: Germany AND Profile language: German."
    with pytest.raises(ValueError, match="not in ad account"):
        tgt.get_linkedin_targeting(_config(), campaign_id="77")


def test_matched_audiences_are_named_from_the_segment(api):
    api.campaigns = [{"id": 4, "name": "Retarget", "status": "ACTIVE", "targetingCriteria": {"include": {"and": [
        {"or": {"urn:li:adTargetingFacet:audienceMatchingSegments": ["urn:li:adSegment:55"]}}]}}}]
    row = tgt.get_linkedin_targeting(_config())["campaigns"][0]
    assert row["summary"] == "Matched audiences: Website visitors."
    assert any(path == "adSegments/55" for path, _ in api.calls)


def test_a_failed_name_lookup_keeps_the_urns(api, monkeypatch):
    def broken(config, path, params=None, finder=False):
        if path == "adTargetingEntities":
            raise RuntimeError("down")
        return api(config, path, params, finder)

    monkeypatch.setattr(tgt, "li_get", broken)
    result = tgt.get_linkedin_targeting(_config(), campaign_id="3")
    assert result["campaigns"][0]["summary"] == "Locations: urn:li:geo:101282230 AND Profile language: urn:li:locale:de_DE."
    assert "could not be looked up" in result["notes"][0]


def test_unknown_facets_get_a_readable_label():
    assert tgt.facet_label("urn:li:adTargetingFacet:firstDegreeConnectionCompanies") == "First degree connection companies"


# --- conversion setup --------------------------------------------------------


def _setup(**kw):
    return conv.get_linkedin_conversion_setup(_config(), **kw)


def test_conversion_setup_lists_tag_domains_and_conversions(api):
    result = _setup()
    assert result["insight_tags"] == [{"insight_tag_id": "9368401", "first_party_cookie": True}]
    assert result["tag_domains"][0]["domain"] == "nachweishub.de"
    c = result["conversions"][0]
    assert c["method_label"] == "Insight Tag, page URL rule"
    assert c["url_rule"] == "URL exact https://nachweishub.de/dashboard OR URL contains /verify-email"
    assert c["campaigns"] == [{"campaign_id": "1", "name": "A", "status": "ACTIVE"}]
    assert c["credited_in_window"]["conversions"] == 0.0
    params = next(p for path, p in api.calls if path == "conversions")
    assert params["account"] == "urn%3Ali%3AsponsoredAccount%3A518506379"


def test_fired_but_never_credited_and_untracked_spend(api):
    result = _setup()
    insights = " | ".join(result["insights"])
    assert "The site sends Sign Up" in insights and "credited none of them" in insights
    # B is a website campaign without a conversion; C's awareness objective is not judged on the site.
    assert result["campaigns_without_conversion"] == [
        {"campaign_id": "2", "name": "B", "status": "ACTIVE", "spend": 50.5}]
    assert "1 campaign(s) spent 50.5 EUR" in insights


def test_credited_conversions_and_view_through_share(api):
    api.credited = [{"pivotValues": ["urn:lla:llaPartnerConversion:25899601"], "externalWebsiteConversions": 4,
                     "externalWebsitePostClickConversions": 1, "externalWebsitePostViewConversions": 3}]
    result = _setup()
    assert result["conversions"][0]["credited_in_window"] == {
        "conversions": 4.0, "post_click": 1.0, "post_view": 3.0, "value": None}
    insights = " | ".join(result["insights"])
    assert "3.0 of 4.0 credited conversions are view-through" in insights
    assert "credited none" not in insights


def test_no_tag_and_no_conversions(api):
    api.tags, api.domains, api.conversions = [], [], []
    insights = " | ".join(_setup()["insights"])
    assert "no Insight Tag" in insights and "No conversions are defined" in insights
    assert "spent" not in insights  # untracked spend is implied by "no conversions"


def test_silent_tag_disabled_stale_and_loose_conversions(api):
    api.domains = [{"domainName": "nachweishub.de", "lastCallbackAt": _ms(20)}]
    api.conversions = [
        dict(api.conversions[0], id=1, name="Old", lastCallbackAt=_ms(45)),
        dict(api.conversions[0], id=2, name="Never", lastCallbackAt=None),
        dict(api.conversions[0], id=3, name="Off", enabled=False),
        dict(api.conversions[0], id=4, name="Loose", campaigns=[]),
    ]
    insights = " | ".join(_setup()["insights"])
    assert "has not received the Insight Tag from any site in the last 7 days" in insights
    assert "switched off and record nothing: Off" in insights
    assert "never been recorded: Never" in insights
    assert "more than 30 days ago: Old" in insights
    assert "attached to no campaign" in insights and "Loose" in insights


def test_tag_without_any_domain(api):
    api.domains = []
    assert any("never received it from a website" in i for i in _setup()["insights"])


def test_an_accounts_audience_name_stays_with_that_account(api):
    from adloop.runtime import use_runtime

    segment = "urn:li:adSegment:55"
    with use_runtime(_config(), tenant="1"):
        assert tgt.resolve_values(_config(), [segment, "urn:li:geo:101282230"])[0] == {
            segment: "Website visitors", "urn:li:geo:101282230": "Germany"}
        first = len(api.calls)
        tgt.resolve_values(_config(), [segment, "urn:li:geo:101282230"])
        assert len(api.calls) == first  # cached for this account

    api.segment_name = None
    with use_runtime(_config(), tenant="2"):
        names, _ = tgt.resolve_values(_config(), [segment, "urn:li:geo:101282230"])
    assert names[segment] == ""  # LinkedIn did not name it for this account
    assert names["urn:li:geo:101282230"] == "Germany"
    assert api.calls[-1][0] == "adSegments/55"
