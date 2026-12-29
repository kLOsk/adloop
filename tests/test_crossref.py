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


@pytest.fixture(autouse=True)
def keyword_rows(monkeypatch):
    """No keyword has a landing page of its own, unless a test puts rows in here."""
    rows: dict[str, list[dict]] = {"keyword_view": [], "ad_group_ad": []}
    monkeypatch.setattr(
        "adloop.ads.gaql.execute_query",
        lambda _config, _cid, query: next(v for k, v in rows.items() if f"FROM {k} " in query),
    )
    return rows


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


def test_clicks_on_a_keyword_with_its_own_page_count_for_that_page(config, keyword_rows):
    """The ad's page is the fallback: a keyword's final URL decides where its clicks went."""
    own = "customers/1/adGroupCriteria/9~5"
    keyword_rows["keyword_view"] = [
        {"ad_group_criterion.resource_name": own, "ad_group_criterion.keyword.text": "adloop agency",
         "ad_group_criterion.keyword.match_type": "EXACT",
         "ad_group_criterion.final_urls": ["https://example.com/agency/?x=1"],
         "ad_group.name": "Core", "campaign.name": "Brand",
         "metrics.clicks": 12, "metrics.cost_micros": 30_000_000},
        {"ad_group_criterion.resource_name": "customers/1/adGroupCriteria/9~6",
         "ad_group_criterion.keyword.text": "adloop", "ad_group_criterion.final_urls": [],
         "metrics.clicks": 28, "metrics.cost_micros": 70_000_000},
    ]
    keyword_rows["ad_group_ad"] = [
        {"ad_group_ad.ad.id": 1, "segments.keyword.ad_group_criterion": own,
         "metrics.clicks": 12, "metrics.cost_micros": 30_000_000},
        {"ad_group_ad.ad.id": 1, "segments.keyword.ad_group_criterion": "customers/1/adGroupCriteria/9~6",
         "metrics.clicks": 28, "metrics.cost_micros": 70_000_000},
    ]
    report = _FakeReport({("landingPage", "sessionSource", "sessionMedium"): [
        {"landingPage": path, "sessionSource": "google", "sessionMedium": "cpc",
         "sessions": "10", "keyEvents": "1", "engagedSessions": "5"} for path in ("/pricing", "/agency")
    ]})
    p1, p2, p3, p4 = _patched(report)
    with p1, p2, p3, p4:
        result = crossref.landing_page_analysis(config, property_id="properties/123456")

    pages = {p["page_path"]: p for p in result["landing_pages"]}
    assert (pages["/pricing"]["total_ad_clicks"], pages["/pricing"]["total_ad_cost"]) == (28, 70.0)
    assert "keywords_pointing_here" not in pages["/pricing"]
    assert (pages["/agency"]["total_ad_clicks"], pages["/agency"]["total_ad_cost"]) == (12, 30.0)
    assert pages["/agency"]["ads_pointing_here"] is None
    assert pages["/agency"]["keywords_pointing_here"] == [{
        "keyword": "adloop agency", "match_type": "EXACT", "campaign": "Brand", "ad_group": "Core",
        "clicks": 12, "cost": 30.0,
    }]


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


class _FakeDataClient:
    """Stands in for GA4 behind the real run_ga4_report: filters, then cuts at the limit."""

    def __init__(self, rows):
        self.rows = rows  # (landingPage, source, medium, sessions, keyEvents, engagedSessions)

    def _matches(self, expression, row):
        if "and_group" in expression:
            return all(self._matches(e, row) for e in expression.and_group.expressions)
        flt = expression.filter
        assert flt.string_filter.match_type.name == "EXACT"
        have, want = row[flt.field_name], flt.string_filter.value
        return have == want if flt.string_filter.case_sensitive else have.lower() == want.lower()

    def run_report(self, request):
        from google.analytics.data_v1beta.types import (
            DimensionHeader, DimensionValue, MetricHeader, MetricValue, Row, RunReportResponse,
        )

        dims, metrics = [d.name for d in request.dimensions], [m.name for m in request.metrics]
        assert dims == ["landingPage", "sessionSource", "sessionMedium"]
        assert metrics == ["sessions", "keyEvents", "engagedSessions"]
        rows = [dict(zip(dims + metrics, r)) for r in self.rows]
        if "dimension_filter" in request:
            rows = [r for r in rows if self._matches(request.dimension_filter, r)]
        return RunReportResponse(
            dimension_headers=[DimensionHeader(name=d) for d in dims],
            metric_headers=[MetricHeader(name=m) for m in metrics],
            rows=[Row(
                dimension_values=[DimensionValue(value=r[d]) for d in dims],
                metric_values=[MetricValue(value=str(r[m])) for m in metrics],
            ) for r in rows[:request.limit]],
            row_count=len(rows),
        )


PAID_PRICING = ("/pricing", "google", "cpc", 40, 8, 25)


def _landing_pages_from_rows(config, rows, *ads):
    with (
        patch("adloop.ga4.client.get_data_client", return_value=_FakeDataClient(rows)),
        patch("adloop.ads.read.get_ad_performance", return_value={"ads": list(ads)}),
    ):
        result = crossref.landing_page_analysis(config, property_id="properties/123456")
    return {p["page_path"]: p for p in result["landing_pages"]}, result


@pytest.mark.parametrize("position", [0, 999, 1000, 1499])
@pytest.mark.parametrize("other", [
    ("google", "organic"), ("bing", "cpc"), ("(direct)", "(none)"),
    # Not counted as paid before either, so these must not use up the limit.
    ("Google", "cpc"), ("google", "CPC"),
])
def test_landing_page_paid_rows_are_read_wherever_they_come(config, other, position):
    rows = [(f"/blog/{i}", *other, 3, 1, 2) for i in range(1499)]
    rows.insert(position, PAID_PRICING)
    pages, result = _landing_pages_from_rows(config, rows, _ad("https://example.com/pricing"))

    assert list(pages) == ["/pricing"]
    assert pages["/pricing"]["total_ad_clicks"] == 44
    assert pages["/pricing"]["ga4_paid_sessions"] == 40
    assert pages["/pricing"]["ga4_paid_conversions"] == 8
    assert pages["/pricing"]["conversion_rate"] == 0.2  # 8 / 40
    assert result["orphaned_ad_urls"] == []
    assert result["insights"] == []
    assert "truncated" not in result


def test_landing_page_says_when_paid_rows_are_cut(config):
    rows = [(f"/p/{i}", "google", "cpc", 3, 1, 2) for i in range(1000)] + [PAID_PRICING]
    pages, result = _landing_pages_from_rows(config, rows, _ad("https://example.com/pricing"))

    assert len(pages) == 1001
    assert result["truncated"] is True
    assert "1,001 rows" in result["truncated_note"]
    assert "1,000 were read" in result["truncated_note"]
    # /pricing has 40 sessions in the row that was cut: nothing may call it untracked.
    assert result["orphaned_ad_urls"] == []
    assert result["insights"] == []


def test_landing_page_without_paid_sessions_is_still_orphaned(config):
    # Exactly 1,000 paid rows: a full page of results, but nothing is missing.
    rows = [(f"/p/{i}", "google", "cpc", 3, 1, 2) for i in range(1000)]
    rows += [("/pricing", "google", "organic", 40, 8, 25)]
    pages, result = _landing_pages_from_rows(config, rows, _ad("https://example.com/pricing"))

    assert pages["/pricing"]["ga4_paid_sessions"] == 0
    assert result["orphaned_ad_urls"] == ["/pricing"]
    assert len(result["insights"]) == 1
    assert "truncated" not in result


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


class _FakeSourceClient:
    """GA4 behind the real run_ga4_report for the source/medium and campaign
    reports: answers by requested dimensions, then cuts the rows at the limit
    while reporting the true total, as GA4 does."""

    def __init__(self, rows_by_dims):
        self.rows_by_dims = rows_by_dims  # tuple(dims) -> list[dict]

    def run_report(self, request):
        from google.analytics.data_v1beta.types import (
            DimensionHeader, DimensionValue, MetricHeader, MetricValue, Row, RunReportResponse,
        )

        dims = [d.name for d in request.dimensions]
        metrics = [m.name for m in request.metrics]
        assert "dimension_filter" not in request  # these reports ask for every source
        rows = self.rows_by_dims.get(tuple(dims), [])
        return RunReportResponse(
            dimension_headers=[DimensionHeader(name=d) for d in dims],
            metric_headers=[MetricHeader(name=m) for m in metrics],
            rows=[Row(
                dimension_values=[DimensionValue(value=str(r.get(d, ""))) for d in dims],
                metric_values=[MetricValue(value=str(r.get(m, 0))) for m in metrics],
            ) for r in rows[:request.limit]],
            row_count=len(rows),
        )


def _attribution(config, source_rows, *, campaigns, event_rows=(), conversion_events=None):
    """Run attribution_check through the real run_ga4_report, with the given
    source/medium rows (and optional eventName rows)."""
    client = _FakeSourceClient({
        ("eventName",): list(event_rows),
        ("sessionSource", "sessionMedium"): source_rows,
    })
    with (
        patch("adloop.ga4.client.get_data_client", return_value=client),
        patch("adloop.ads.read.get_campaign_performance", return_value={"campaigns": campaigns}),
        patch("adloop.ads.currency.get_currency_code", return_value="EUR"),
    ):
        return crossref.attribution_check(
            config, property_id="properties/123456", conversion_events=conversion_events,
        )


# One campaign reporting 100 Ads conversions; GA4 has a single google / cpc row
# worth 95 key events, plus 240 other source/medium rows. Read in full: a healthy
# 5.0% gap. The source report's limit is 200, so when the paid row sits past row
# 200 it is cut and paid conversions read 0 — a false "GA4 shows 0 from paid" alarm.
ADS_100 = [{"campaign.name": "Brand", "campaign.status": "ENABLED",
            "metrics.clicks": 50, "metrics.cost": 500.0, "metrics.conversions": 100}]
PAID_95 = {"sessionSource": "google", "sessionMedium": "cpc", "sessions": 1900, "keyEvents": 95}


def _filler(n):
    return [{"sessionSource": f"ref{i}.example", "sessionMedium": "referral",
             "sessions": 5, "keyEvents": 0} for i in range(n)]


def test_attribution_paid_row_cut_is_not_called_broken(config):
    # 241 rows, the google / cpc row last at index 240: limit=200 cuts it.
    rows = _filler(240) + [PAID_95]
    result = _attribution(config, rows, campaigns=ADS_100)

    assert result["truncated"] is True
    assert "241 source / medium rows" in result["truncated_note"]
    assert "200 were read" in result["truncated_note"]
    # Paid conversions are unknown, not 0: no false alarm, no made-up discrepancy.
    assert result["discrepancy_pct"] is None
    assert not any("GA4 shows 0" in i for i in result["insights"])
    assert not any("discrepancy" in i.lower() for i in result["insights"])
    assert result["by_source"]  # the rows that were read are still returned


def test_attribution_full_report_with_no_paid_still_warns(config):
    # Exactly 200 rows and none of them google / cpc: the report is complete,
    # so GA4 genuinely has 0 paid conversions and the alarm must still fire.
    rows = _filler(200)
    result = _attribution(config, rows, campaigns=ADS_100)

    assert "truncated" not in result
    assert result["discrepancy_pct"] == 100.0
    assert any("GA4 shows 0" in i for i in result["insights"])


def test_attribution_paid_row_read_gives_exact_gap_under_truncation(config):
    # The paid row is read (first), so paid conversions are exact even though
    # later rows are cut: a true 5.0% gap, no false alarm.
    rows = [PAID_95] + _filler(240)
    result = _attribution(config, rows, campaigns=ADS_100)

    assert result["truncated"] is True          # other rows were cut
    assert result["ga4_paid_conversions"] == 95
    assert result["discrepancy_pct"] == 5.0
    assert not any("GA4 shows 0" in i for i in result["insights"])


def _campaign_conversions(config, ga4_rows, *, campaigns):
    client = _FakeSourceClient({
        ("sessionCampaignName", "sessionSource", "sessionMedium"): ga4_rows,
    })
    with (
        patch("adloop.ga4.client.get_data_client", return_value=client),
        patch("adloop.ads.read.get_campaign_performance", return_value={"campaigns": campaigns}),
        patch("adloop.ads.currency.get_currency_code", return_value="EUR"),
    ):
        return crossref.analyze_campaign_conversions(config, property_id="properties/123456")


BRAND_PAID = {"sessionCampaignName": "Brand", "sessionSource": "google", "sessionMedium": "cpc",
              "sessions": 300, "keyEvents": 12, "engagedSessions": 200, "totalUsers": 280}
ADS_BRAND = [{"campaign.name": "Brand", "campaign.status": "ENABLED",
              "metrics.clicks": 400, "metrics.cost": 500.0, "metrics.conversions": 10}]


def _camp_filler(n):
    return [{"sessionCampaignName": f"Other {i}", "sessionSource": "google", "sessionMedium": "cpc",
             "sessions": 3, "keyEvents": 1, "engagedSessions": 2, "totalUsers": 3} for i in range(n)]


def test_campaign_paid_row_cut_is_not_flagged(config):
    # 1,001 rows, Brand's paid row last at index 1000: limit=1000 cuts it.
    rows = _camp_filler(1000) + [BRAND_PAID]
    result = _campaign_conversions(config, rows, campaigns=ADS_BRAND)

    assert result["truncated"] is True
    assert "1,001 campaign / source / medium rows" in result["truncated_note"]
    assert "1,000 were read" in result["truncated_note"]
    # Brand's paid data was not read: do not warn that GA4 shows 0 for it.
    assert result["insights"] == []


def test_campaign_full_report_with_no_paid_still_warns(config):
    # Exactly 1,000 rows, none of them Brand: the report is complete, so Brand
    # really has 0 GA4 paid conversions and the mismatch must still surface.
    rows = _camp_filler(1000)
    result = _campaign_conversions(config, rows, campaigns=ADS_BRAND)

    assert "truncated" not in result
    assert any("but GA4 shows 0" in i for i in result["insights"])


def test_campaign_paid_row_read_counts_exactly_under_truncation(config):
    # Brand's paid row is read (first); later rows are cut. Its conversions are
    # exact, so no mismatch warning for Brand.
    rows = [BRAND_PAID] + _camp_filler(1000)
    result = _campaign_conversions(config, rows, campaigns=ADS_BRAND)

    assert result["truncated"] is True
    brand = next(c for c in result["campaigns"] if c["campaign_name"] == "Brand")
    assert brand["ga4_paid_conversions"] == 12
    assert not any("but GA4 shows 0" in i for i in result["insights"])


ADS_0CONV = [{"campaign.name": "Brand", "campaign.status": "ENABLED",
              "metrics.clicks": 50, "metrics.cost": 500.0, "metrics.conversions": 0}]


def test_attribution_cut_paid_does_not_claim_tracking_unconfigured(config):
    # Paid row cut, Ads also reports 0 conversions but has spend: the "tracking
    # not configured" alarm rests on an unread paid 0, so it must be held back.
    rows = _filler(240) + [PAID_95]
    result = _attribution(config, rows, campaigns=ADS_0CONV)

    assert result["truncated"] is True
    assert result["discrepancy_pct"] is None
    assert not any("ad spend" in i for i in result["insights"])


def test_attribution_cut_paid_does_not_claim_event_misses_paid(config):
    # Paid row cut, a requested event fires 9x: "fires Nx but none from paid"
    # rests on the unread paid 0, so it must be held back.
    rows = _filler(240) + [PAID_95]
    result = _attribution(
        config, rows, campaigns=ADS_100,
        event_rows=[{"eventName": "sign_up", "eventCount": 9}],
        conversion_events=["sign_up"],
    )

    assert result["truncated"] is True
    assert not any("none from paid" in i for i in result["insights"])


def test_campaign_cut_paid_does_not_claim_zero_despite_spend(config):
    # Brand's paid row cut, Ads also reports 0 conversions with spend: the
    # "zero conversions despite spend" warning must be held back.
    rows = _camp_filler(1000) + [BRAND_PAID]
    result = _campaign_conversions(config, rows, campaigns=[
        {"campaign.name": "Brand", "campaign.status": "ENABLED",
         "metrics.clicks": 400, "metrics.cost": 500.0, "metrics.conversions": 0}])

    assert result["truncated"] is True
    assert result["insights"] == []
