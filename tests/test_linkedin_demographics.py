"""LinkedIn demographics: pivots, name lookups, coverage of the totals."""

from __future__ import annotations

import pytest

from adloop.config import AdLoopConfig, LinkedInAdsConfig
from adloop.linkedin_ads import demographics as demo
from adloop.linkedin_ads import read as li_read


def _config() -> AdLoopConfig:
    return AdLoopConfig(linkedin_ads=LinkedInAdsConfig(client_id="cid", client_secret="sec", ad_account_id="518506379"))


ACCOUNT = {"id": 518506379, "name": "NachweisHub", "currency": "EUR", "status": "ACTIVE"}
PIVOTS = {
    "ACCOUNT": [{"pivotValues": ["urn:li:sponsoredAccount:518506379"], "impressions": 1346, "clicks": 4,
                 "costInLocalCurrency": "228.75"}],
    "MEMBER_JOB_FUNCTION": [
        {"pivotValues": ["urn:li:function:20"], "impressions": 351, "clicks": 0, "costInLocalCurrency": "0"},
        {"pivotValues": ["urn:li:function:18"], "impressions": 708, "clicks": 0, "costInLocalCurrency": "0"},
    ],
    "MEMBER_SENIORITY": [{"pivotValues": ["urn:li:seniority:3"], "impressions": 382}],
    "MEMBER_INDUSTRY": [{"pivotValues": ["urn:li:industry:51"], "impressions": 835, "landingPageClicks": 4}],
    "MEMBER_COMPANY_SIZE": [
        {"pivotValues": ["SIZE_51_TO_200"], "impressions": 820, "clicks": 3, "costInLocalCurrency": "147.57"},
        {"pivotValues": ["SIZE_11_TO_50"], "impressions": 552},
    ],
    "MEMBER_COMPANY": [{"pivotValues": ["urn:li:organization:502678"], "impressions": 19}],
    "MEMBER_JOB_TITLE": [{"pivotValues": ["urn:li:title:4"], "impressions": 207, "clicks": 1}],
    "MEMBER_REGION_V2": [{"pivotValues": ["urn:li:geo:90009735"], "impressions": 172}],
}
NAMES = {
    "functions": {"elements": [{"id": 18, "name": {"localized": {"en_US": "Operations"}}},
                               {"id": 20, "name": {"localized": {"en_US": "Program and Project Management"}}}]},
    "seniorities": {"elements": [{"id": 3, "name": {"localized": {"en_US": "Entry"}}}]},
    "industryTaxonomyVersions/DEFAULT/industries": {"elements": [
        {"id": 51, "name": {"localized": {"de_DE": "Tiefbau", "en_US": "Civil Engineering"}}}]},
}


@pytest.fixture
def api(monkeypatch):
    calls: list[tuple[str, dict]] = []
    demo.reset_name_cache()

    def fake_get(config, path, params=None, finder=False):
        params = params or {}
        calls.append((path, params))
        if path == "adAccounts/518506379":
            return ACCOUNT
        if path == "adAnalytics":
            return {"elements": PIVOTS.get(params["pivot"], [])}
        if path in NAMES:
            return NAMES[path]
        if path == "titles":
            return {"results": {"4": {"id": 4, "name": {"localized": {"en_US": "Project Manager"}}}}}
        if path == "geo":
            return {"results": {"90009735": {"defaultLocalizedName": {"value": "Greater Munich Metropolitan Area"}}}}
        if path == "organizationsLookup":
            return {"results": {"502678": {"localizedName": "PROPROJEKT GmbH"}}}
        raise AssertionError(path)

    monkeypatch.setattr(demo, "li_get", fake_get)
    monkeypatch.setattr(li_read, "li_get", fake_get)
    yield calls
    demo.reset_name_cache()


def _run(**kw):
    return demo.get_linkedin_demographics(_config(), date_range_start="2026-01-01", date_range_end="2026-12-13", **kw)


def test_overview_covers_four_dimensions_with_names(api):
    result = _run()
    assert set(result["breakdowns"]) == {"job_function", "seniority", "industry", "company_size"}
    functions = result["breakdowns"]["job_function"]["rows"]
    assert [r["name"] for r in functions] == ["Operations", "Program and Project Management"]
    assert functions[0]["share_of_impressions"] == round(708 / 1059, 4)
    assert result["breakdowns"]["industry"]["rows"][0]["name"] == "Civil Engineering"
    assert result["breakdowns"]["company_size"]["rows"][0]["name"] == "51-200 employees"
    assert result["totals"] == {"impressions": 1346, "clicks": 4, "spend": 228.75, "currency": "EUR"}
    # One insight on partial attribution, naming the dimensions it applies to.
    partial = [i for i in result["insights"] if "attributes only part" in i]
    assert len(partial) == 1 and "job function 0.0 EUR" in partial[0]


def test_the_member_pivot_asks_only_for_fields_linkedin_allows(api):
    _run(dimension="seniority")
    _, params = next(c for c in api if c[0] == "adAnalytics" and c[1]["pivot"] == "MEMBER_SENIORITY")
    assert "conversionValueInLocalCurrency" not in params["fields"]
    assert params["accounts"] == "List(urn%3Ali%3AsponsoredAccount%3A518506379)"


def test_titles_places_and_companies_resolve_in_batches(api):
    assert _run(dimension="job_title")["breakdowns"]["job_title"]["rows"][0]["name"] == "Project Manager"
    assert _run(dimension="region")["breakdowns"]["region"]["rows"][0]["name"] == "Greater Munich Metropolitan Area"
    assert _run(dimension="company")["breakdowns"]["company"]["rows"][0]["name"] == "PROPROJEKT GmbH"
    _, params = next(c for c in api if c[0] == "titles")
    assert params["ids"] == "List(4)"


def test_taxonomies_load_once_per_process(api):
    _run(dimension="job_function")
    _run(dimension="job_function")
    assert sum(1 for c in api if c[0] == "functions") == 1


def test_a_failed_name_lookup_keeps_the_id_and_says_so(api, monkeypatch):
    original = demo.li_get

    def broken(config, path, params=None, finder=False):
        if path == "functions":
            raise RuntimeError("lookup down")
        return original(config, path, params, finder)

    monkeypatch.setattr(demo, "li_get", broken)
    result = _run(dimension="job_function")
    assert result["breakdowns"]["job_function"]["rows"][0]["name"] == "urn:li:function:18"
    assert any("could not be looked up" in n for n in result["notes"])


def test_clicks_per_segment_are_listed_for_one_dimension(api):
    result = _run(dimension="industry")
    assert any("Clicks came from 1 of 1 industry values: Civil Engineering (4)" in i for i in result["insights"])


def test_a_campaign_narrows_both_the_totals_and_the_pivot(api):
    _run(dimension="seniority", campaign_id="474210143")
    pivots = [c[1] for c in api if c[0] == "adAnalytics"]
    assert all(p.get("campaigns") == "List(urn%3Ali%3AsponsoredCampaign%3A474210143)" for p in pivots)
    assert all("accounts" not in p for p in pivots)


def test_unknown_dimension_and_fresh_days(api):
    with pytest.raises(ValueError, match="dimension"):
        _run(dimension="age")
    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone.utc).date()
    result = demo.get_linkedin_demographics(_config(), date_range_start=(today - timedelta(days=5)).isoformat(),
                                            date_range_end=today.isoformat(), dimension="seniority")
    assert any("24 to 48 hours late" in n for n in result["notes"])
