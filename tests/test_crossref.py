"""Cross-reference tools request GA4 key events (keyEvents), not the legacy
``conversions`` alias, and keep their output field names."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from adloop import crossref
from adloop.config import AdLoopConfig, GA4Config

CAMPAIGNS = {
    "campaigns": [{
        "campaign.name": "Brand",
        "campaign.status": "ENABLED",
        "metrics.clicks": 40,
        "metrics.cost": 100.0,
        "metrics.conversions": 4,
    }],
}
ADS = {
    "ads": [{
        "ad_group_ad.ad.id": 1,
        "ad_group_ad.ad.final_urls": ["https://example.com/pricing"],
        "campaign.name": "Brand",
        "ad_group.name": "Core",
        "metrics.clicks": 40,
        "metrics.cost": 100.0,
    }],
}


@pytest.fixture
def config() -> AdLoopConfig:
    return AdLoopConfig(ga4=GA4Config(property_id="properties/123456"))


class _FakeReport:
    """Records every run_ga4_report call and answers by requested dimensions."""

    def __init__(self, rows_by_dims: dict[tuple, list[dict]]):
        self.rows_by_dims = rows_by_dims
        self.calls: list[dict] = []

    def __call__(self, _config, **kwargs):
        self.calls.append(kwargs)
        return {"rows": self.rows_by_dims.get(tuple(kwargs["dimensions"]), [])}


def _patched(report, **ads):
    return (
        patch("adloop.ga4.reports.run_ga4_report", report),
        patch("adloop.ads.read.get_campaign_performance", return_value=ads.get("campaigns", CAMPAIGNS)),
        patch("adloop.ads.read.get_ad_performance", return_value=ads.get("ads", ADS)),
        patch("adloop.ads.currency.get_currency_code", return_value="EUR"),
    )


def _assert_no_legacy_metric(report):
    for call in report.calls:
        assert "conversions" not in call["metrics"], call
    assert any("keyEvents" in call["metrics"] for call in report.calls)


def test_analyze_campaign_conversions_reads_key_events(config):
    report = _FakeReport({
        ("sessionCampaignName", "sessionSource", "sessionMedium"): [
            {"sessionCampaignName": "Brand", "sessionSource": "google",
             "sessionMedium": "cpc", "sessions": "20", "keyEvents": "3.0",
             "engagedSessions": "12", "totalUsers": "18"},
            {"sessionCampaignName": "(organic)", "sessionSource": "google",
             "sessionMedium": "organic", "sessions": "50", "keyEvents": "5",
             "engagedSessions": "30", "totalUsers": "45"},
        ],
    })
    p1, p2, p3, p4 = _patched(report)
    with p1, p2, p3, p4:
        result = crossref.analyze_campaign_conversions(config, property_id="properties/123456")

    _assert_no_legacy_metric(report)
    campaign = result["campaigns"][0]
    # "3.0" must count as 3 (int("3.0") would have read it as 0).
    assert campaign["ga4_paid_conversions"] == 3
    assert campaign["cost_per_ga4_conversion"] == pytest.approx(33.3333)
    assert result["non_paid_channels"][0]["conversions"] == 5


def test_landing_page_analysis_reads_key_events(config):
    report = _FakeReport({
        ("landingPage", "sessionSource", "sessionMedium"): [
            {"landingPage": "/pricing", "sessionSource": "google", "sessionMedium": "cpc",
             "sessions": "15", "keyEvents": "2", "engagedSessions": "9"},
        ],
    })
    p1, p2, p3, p4 = _patched(report)
    with p1, p2, p3, p4:
        result = crossref.landing_page_analysis(config, property_id="properties/123456")

    _assert_no_legacy_metric(report)
    page = next(p for p in result["landing_pages"] if p["page_path"] == "/pricing")
    assert page["ga4_paid_conversions"] == 2


class _FakeGA4:
    """Answers landing page reports from a session log, as GA4 scopes them.

    landingPage has one value per session and carries all of its key events.
    pagePath counts the session on every page it viewed, and the key event
    only on the page where it fired.
    """

    def __init__(self):
        self.sessions: list[dict] = []

    def add(self, count, *pages, engaged=0, converted_on=None, conversions=0,
            source="google", medium="cpc"):
        for i in range(count):
            self.sessions.append({
                "pages": pages, "engaged": i < engaged, "source": source, "medium": medium,
                "key_event_page": converted_on if i < conversions else None,
            })

    def __call__(self, _config, *, dimensions, metrics, **_kwargs):
        page_dim = dimensions[0]
        assert dimensions == [page_dim, "sessionSource", "sessionMedium"]
        groups: dict[tuple, dict] = {}
        for s in self.sessions:
            for page in s["pages"][:1] if page_dim == "landingPage" else s["pages"]:
                g = groups.setdefault(
                    (page, s["source"], s["medium"]), {"sessions": 0, "key": 0, "engaged": 0},
                )
                g["sessions"] += 1
                g["engaged"] += s["engaged"]
                if page_dim == "landingPage":
                    g["key"] += s["key_event_page"] is not None
                else:
                    g["key"] += s["key_event_page"] == page
        rows = []
        for (page, source, medium), g in groups.items():
            values = {
                "sessions": g["sessions"], "keyEvents": g["key"], "engagedSessions": g["engaged"],
                "bounceRate": 1 - g["engaged"] / g["sessions"],
            }
            rows.append({
                page_dim: page, "sessionSource": source, "sessionMedium": medium,
                **{m: str(values[m]) for m in metrics},
            })
        return {"rows": rows}


def _ad(url, clicks=44, cost=88.0):
    return {
        "ad_group_ad.ad.id": 1, "ad_group_ad.ad.final_urls": [url], "campaign.name": "Brand",
        "ad_group.name": "Core", "metrics.clicks": clicks, "metrics.cost": cost,
    }


def _landing_pages(config, ga4, *ads):
    p1, p2, p3, p4 = _patched(ga4, ads={"ads": list(ads)})
    with p1, p2, p3, p4:
        result = crossref.landing_page_analysis(config, property_id="properties/123456")
    return {p["page_path"]: p for p in result["landing_pages"]}, result


@pytest.mark.parametrize("ad_path", ["/pricing", "/pricing/"])
@pytest.mark.parametrize("ga4_path", ["/pricing", "/pricing/"])
def test_landing_page_joins_with_or_without_trailing_slash(config, ad_path, ga4_path):
    ga4 = _FakeGA4()
    ga4.add(40, ga4_path, engaged=25, converted_on=ga4_path, conversions=8)
    pages, result = _landing_pages(config, ga4, _ad(f"https://example.com{ad_path}"))

    assert list(pages) == ["/pricing"]
    assert pages["/pricing"]["total_ad_clicks"] == 44
    assert pages["/pricing"]["ga4_paid_sessions"] == 40
    assert result["orphaned_ad_urls"] == []
    assert result["insights"] == []


@pytest.mark.parametrize("url", ["https://example.com", "https://example.com/", "https://example.com/?a=b"])
def test_landing_page_joins_the_root_page(config, url):
    ga4 = _FakeGA4()
    ga4.add(4, "/")
    pages, result = _landing_pages(config, ga4, _ad(url))

    assert list(pages) == ["/"]
    assert pages["/"]["ga4_paid_sessions"] == 4
    assert result["orphaned_ad_urls"] == []


def test_conversion_on_thank_you_page_counts_for_the_landing_page(config):
    ga4 = _FakeGA4()
    ga4.add(8, "/pricing", "/thank-you", engaged=8, converted_on="/thank-you", conversions=8)
    ga4.add(32, "/pricing", engaged=17)
    pages, result = _landing_pages(config, ga4, _ad("https://example.com/pricing"))

    assert list(pages) == ["/pricing"]
    page = pages["/pricing"]
    assert page["ga4_paid_sessions"] == 40
    assert page["ga4_paid_conversions"] == 8
    assert page["conversion_rate"] == 0.2  # 8 / 40
    assert page["bounce_rate"] == 0.375  # 15 / 40
    assert page["engagement_rate"] == 0.625  # 25 / 40
    assert result["insights"] == []


def test_landing_page_bounce_rate_is_weighted_when_two_spellings_merge(config):
    ga4 = _FakeGA4()
    ga4.add(30, "/pricing/", engaged=15)
    ga4.add(10, "/pricing", engaged=10)
    pages, _ = _landing_pages(config, ga4, _ad("https://example.com/pricing"))

    # 15 of 40 sessions bounced; the plain mean of 0.5 and 0.0 would be 0.25.
    assert pages["/pricing"]["bounce_rate"] == 0.375


def test_landing_page_query_strings_do_not_split_a_page(config):
    ga4 = _FakeGA4()
    ga4.add(3, "/pricing/?gclid=a")
    ga4.add(2, "/pricing?gclid=b")
    ga4.add(1, "/?gclid=c")
    pages, _ = _landing_pages(config, ga4, _ad("https://example.com/pricing"))

    assert {path: p["ga4_paid_sessions"] for path, p in pages.items()} == {"/pricing": 5, "/": 1}


def test_landing_page_ignores_unpaid_sessions(config):
    ga4 = _FakeGA4()
    ga4.add(10, "/pricing", engaged=10, converted_on="/pricing", conversions=1)
    ga4.add(50, "/pricing", converted_on="/pricing", conversions=20, medium="organic")
    ga4.add(50, "/pricing", converted_on="/pricing", conversions=20, source="bing")
    ga4.add(5, "/blog", medium="organic")
    pages, _ = _landing_pages(config, ga4, _ad("https://example.com/pricing"))

    assert list(pages) == ["/pricing"]
    assert pages["/pricing"]["ga4_paid_sessions"] == 10
    assert pages["/pricing"]["ga4_paid_conversions"] == 1
    assert pages["/pricing"]["bounce_rate"] == 0.0


def test_sessions_without_a_landing_page_are_kept_but_not_judged(config):
    ga4 = _FakeGA4()
    ga4.add(12, "(not set)")
    ga4.add(8, "")
    ga4.add(20, "/pricing", engaged=2)
    pages, result = _landing_pages(config, ga4, _ad("https://example.com/pricing"))

    assert set(pages) == {"/pricing", "(not set)"}
    assert pages["(not set)"]["ga4_paid_sessions"] == 20
    # The real page still gets both warnings; "(not set)" gets none.
    assert len(result["insights"]) == 2
    assert all(i.startswith("'/pricing'") for i in result["insights"])


def test_attribution_check_reads_key_events(config):
    report = _FakeReport({
        ("eventName",): [{"eventName": "sign_up", "eventCount": "9"}],
        ("sessionSource", "sessionMedium"): [
            {"sessionSource": "google", "sessionMedium": "cpc",
             "sessions": "20", "keyEvents": "4"},
            {"sessionSource": "(direct)", "sessionMedium": "(none)",
             "sessions": "30", "keyEvents": "1.5"},
        ],
    })
    p1, p2, p3, p4 = _patched(report)
    with p1, p2, p3, p4:
        result = crossref.attribution_check(
            config, property_id="properties/123456", conversion_events=["sign_up"],
        )

    _assert_no_legacy_metric(report)
    assert result["ga4_paid_conversions"] == 4
    assert result["ga4_all_conversions"] == 5.5
    assert result["by_source"][0]["conversions"] == 1.5
    assert result["discrepancy_pct"] == 0.0


def test_key_events_helper_tolerates_missing_and_garbage_values():
    assert crossref._key_events({}) == 0
    assert crossref._key_events({"keyEvents": "n/a"}) == 0
    assert crossref._key_events({"keyEvents": "7"}) == 7
    assert crossref._key_events({"keyEvents": "2.345"}) == 2.35
