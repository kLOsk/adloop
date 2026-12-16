"""LinkedIn performance: reach and frequency, format metrics, device and placement breakdowns."""

from __future__ import annotations

import pytest

from adloop.config import AdLoopConfig, LinkedInAdsConfig
from adloop.linkedin_ads import client as li_client
from adloop.linkedin_ads import read as li_read


def _config() -> AdLoopConfig:
    return AdLoopConfig(linkedin_ads=LinkedInAdsConfig(client_id="cid", client_secret="sec", ad_account_id="512345"))


ACCOUNT = {"id": 512345, "name": "AdLoop", "currency": "EUR", "status": "ACTIVE"}
CAMPAIGNS = [{"id": 21, "name": "Agencies", "status": "ACTIVE"}, {"id": 22, "name": "Founders", "status": "ACTIVE"}]


class Api:
    def __init__(self):
        self.calls: list[dict] = []
        self.campaign_rows = [
            {"pivotValues": ["urn:li:sponsoredCampaign:21"], "impressions": 1200, "clicks": 12,
             "costInLocalCurrency": "120", "approximateMemberReach": 200, "averageDwellTime": 4.51,
             "videoViews": 100, "videoCompletions": 25, "oneClickLeads": 3, "oneClickLeadFormOpens": 12},
            {"pivotValues": ["urn:li:sponsoredCampaign:22"], "impressions": 300, "clicks": 3,
             "costInLocalCurrency": "30", "approximateMemberReach": 250, "sends": 50, "opens": 20},
        ]
        self.split = {
            "IMPRESSION_DEVICE_TYPE": [
                {"pivotValues": ["urn:li:sponsoredCampaign:21", "MOBILE_APP"], "impressions": 1000, "clicks": 10,
                 "costInLocalCurrency": "110"},
                {"pivotValues": ["urn:li:sponsoredCampaign:21", "DESKTOP_WEB"], "impressions": 200, "clicks": 2,
                 "costInLocalCurrency": "10"},
            ],
            "PLACEMENT_NAME": [
                {"pivotValues": ["urn:li:sponsoredCampaign:21", "LINKEDIN"], "impressions": 1000, "clicks": 5,
                 "costInLocalCurrency": "90"},
                {"pivotValues": ["urn:li:sponsoredCampaign:21", "AUDIENCE_NETWORK"], "impressions": 200, "clicks": 7,
                 "costInLocalCurrency": "30"},
            ],
            "CARD_INDEX": [{"pivotValues": ["urn:li:sponsoredCreative:31", "0"], "impressions": 10}],
        }

    def __call__(self, config, path, params=None, finder=False):
        params = params or {}
        if path == "adAccounts/512345":
            return ACCOUNT
        if path.endswith("adCampaignGroups"):
            return {"elements": []}
        if path.endswith("adCampaigns"):
            return {"elements": CAMPAIGNS}
        if path == "adAnalytics":
            self.calls.append(params)
            if params["q"] == "statistics":
                second = params["pivots"][5:-1].split(",")[1]
                return {"elements": self.split[second]}
            if params["pivot"] in ("ACCOUNT", "CAMPAIGN") and params.get("campaigns") is None \
                    and params["pivot"] == "ACCOUNT":
                return {"elements": [{"pivotValues": ["urn:li:sponsoredAccount:512345"], "impressions": 1500,
                                      "approximateMemberReach": 400}]}
            return {"elements": self.campaign_rows}
        raise AssertionError(path)


@pytest.fixture
def api(monkeypatch):
    fake = Api()
    monkeypatch.setattr(li_read, "li_get", fake)
    monkeypatch.setattr(li_client, "li_get", fake)
    return fake


def _perf(**kw):
    kw.setdefault("date_range_start", "2026-11-01")
    kw.setdefault("date_range_end", "2026-11-30")
    return li_read.get_linkedin_performance(_config(), **kw)


def test_rows_carry_reach_frequency_and_format_metrics(api):
    result = _perf()
    agencies, founders = result["rows"]
    assert agencies["reach"] == 200 and agencies["frequency"] == 6.0
    assert agencies["avg_dwell_time_seconds"] == 4.5
    assert agencies["video_completions"] == 25 and agencies["video_completion_rate"] == 0.25
    assert agencies["lead_form_opens"] == 12 and agencies["lead_form_completion_rate"] == 0.25
    assert "message_sends" not in agencies
    assert founders["message_sends"] == 50 and founders["message_open_rate"] == 0.4
    assert "video_completions" not in founders
    fields = api.calls[0]["fields"].split(",")
    assert "approximateMemberReach" in fields and len(fields) <= 20


def test_totals_take_reach_from_the_account_not_the_sum(api):
    result = _perf()
    assert result["totals"]["reach"] == 400  # members overlap between campaigns: never 200 + 250
    assert result["totals"]["frequency"] == round(1500 / 400, 2)
    assert any(c.get("pivot") == "ACCOUNT" for c in api.calls)


def test_high_frequency_is_flagged(api):
    [insight] = [i for i in _perf()["insights"] if "5 or more times" in i]
    assert "Agencies (6.0)" in insight and "Founders" not in insight


def test_windows_over_92_days_have_no_reach_and_say_why(api):
    for row in api.campaign_rows:
        row.pop("approximateMemberReach")
    result = _perf(date_range_start="2026-01-01", date_range_end="2026-04-03")
    assert "reach" not in result["totals"]
    assert any("up to 92 days" in n and "93" in n for n in result["notes"])
    assert not any(c.get("pivot") == "ACCOUNT" for c in api.calls)


def test_device_breakdown_uses_the_statistics_finder(api):
    result = _perf(breakdown="device")
    params = api.calls[0]
    assert params["q"] == "statistics" and params["pivots"] == "List(CAMPAIGN,IMPRESSION_DEVICE_TYPE)"
    assert "pivot" not in params
    assert result["rows"][0]["device"] == "LinkedIn mobile app" and result["rows"][0]["device_value"] == "MOBILE_APP"
    assert result["rows"][0]["campaign_name"] == "Agencies"
    insights = " | ".join(result["insights"])
    assert "92% of the spend ran on phones" in insights
    assert "Spend by device: LinkedIn mobile app 110.0 EUR (CTR 1.0%)" in insights
    assert result["totals"]["reach"] == 400
    assert any("no reach per device" in n for n in result["notes"])


def test_placement_breakdown_compares_the_audience_network(api):
    result = _perf(breakdown="placement")
    assert [r["placement"] for r in result["rows"]] == ["LinkedIn", "Audience Network"]
    insights = " | ".join(result["insights"])
    assert "30.0 EUR (25% of the spend) ran outside LinkedIn" in insights
    assert "CTR 3.5% there against 0.5% on LinkedIn" in insights


def test_carousel_cards_are_numbered_from_one(api):
    result = _perf(level="creative", breakdown="carousel_card")
    assert result["rows"][0]["carousel_card"] == "Card 1"


def test_unknown_breakdown_is_refused(api):
    with pytest.raises(ValueError, match="breakdown"):
        _perf(breakdown="hour")
