"""LinkedIn matched and predictive audiences (no network)."""

from __future__ import annotations

import pytest

from adloop import server
from adloop.config import AdLoopConfig, LinkedInAdsConfig
from adloop.linkedin_ads import audiences
from adloop.linkedin_ads import client as li_client
from adloop.linkedin_ads import read as li_read
from adloop.linkedin_ads import targeting as li_targeting

CONFIG = AdLoopConfig(linkedin_ads=LinkedInAdsConfig(client_id="cid", client_secret="sec", ad_account_id="100"))
_FACET = "urn:li:adTargetingFacet:"


def segment(id=1, status="READY", members=5000, **kw):
    return {"id": id, "name": f"Audience {id}", "type": "RETARGETING", "status": status,
            "approximateMemberCount": members, "created": {"time": 1796083200000}, "lastModified": {"time": 1796083200000},
            **kw}


def campaign(id, status="ACTIVE", include=(), exclude=()):
    criteria = {"include": {"and": [
        {"or": {_FACET + "locations": ["urn:li:geo:1"]}},
        {"or": {_FACET + "audienceMatchingSegments": [f"urn:li:adSegment:{i}" for i in include]}},
    ]}, "exclude": {"or": {_FACET + "dynamicSegments": [f"urn:li:adSegment:{i}" for i in exclude]}}}
    return {"id": id, "name": f"Campaign {id}", "status": status, "targetingCriteria": criteria}


class Api:
    def __init__(self):
        self.segments, self.campaigns, self.calls = [], [], []

    def __call__(self, config, path, params=None, finder=False):
        params = params or {}
        self.calls.append((path, params))
        if path == "adAccounts/100":
            return {"id": 100, "name": "Shop", "currency": "EUR", "status": "ACTIVE"}
        if path.endswith("/adCampaigns"):
            return {"elements": self.campaigns}
        if path == "adSegments":
            return {"elements": self.segments[params["start"]:params["start"] + params["count"]]}
        raise AssertionError(path)


@pytest.fixture
def api(monkeypatch):
    fake = Api()
    for module in (li_client, li_read, li_targeting, audiences):
        monkeypatch.setattr(module, "li_get", fake)
    return fake


def test_audiences_show_size_status_and_use(api):
    api.segments = [segment(1, members=900), segment(2), segment(3, "ARCHIVED")]
    api.campaigns = [campaign(7, include=[1]), campaign(8, "PAUSED", exclude=[2])]
    result = audiences.get_linkedin_audiences(CONFIG)
    big, small = result["audiences"]
    assert (big["audience_id"], small["audience_id"]) == ("2", "1") and result["total"] == 2
    assert small["included_by"] == [{"campaign_id": "7", "name": "Campaign 7", "status": "ACTIVE"}]
    assert big["excluded_by"][0]["campaign_id"] == "8" and big["type"].startswith("retargeting")
    assert big["created"] == "2026-12-01" and result["insights"] == []
    finder = next(p for path, p in api.calls if path == "adSegments")
    assert finder["accounts"] == "List(urn%3Ali%3AsponsoredAccount%3A100)" and finder["q"] == "accounts"


def test_audiences_flag_what_cannot_deliver(api):
    api.segments = [segment(1, "EXPIRED"), segment(2, "FAILED"), segment(3, members=120), segment(4, "BUILDING", None)]
    api.campaigns = [campaign(7, include=[1, 3])]
    first, second, third = audiences.get_linkedin_audiences(CONFIG)["insights"]
    assert "set in active campaigns: Audience 1 (expired)" in first
    assert "failed or expired: Audience 2 (failed)" in second
    assert "300 members" in third and "Audience 3 (120)" in third


def test_an_archived_audience_shows_on_request(api):
    api.segments = [segment(3, "ARCHIVED")]
    assert audiences.get_linkedin_audiences(CONFIG)["audiences"] == []
    assert audiences.get_linkedin_audiences(CONFIG, include_archived=True)["total"] == 1


def test_more_than_one_page_is_read(api):
    api.segments = [segment(i) for i in range(1, 151)]
    result = audiences.get_linkedin_audiences(CONFIG)
    assert result["total"] == 150 and "truncated" not in result
    assert "in no campaign" in result["insights"][0] and "and 145 more" in result["insights"][0]


def test_an_account_without_audiences_says_so(api):
    result = audiences.get_linkedin_audiences(CONFIG)
    assert result["audiences"] == [] and "no audiences of its own" in result["insights"][0]


def test_the_tool_is_offered_with_the_linkedin_toolset():
    assert "linkedin_ads" in server._TOOL_TAGS["get_linkedin_audiences"]
