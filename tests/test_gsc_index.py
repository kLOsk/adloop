"""Tests for the Search Console URL inspection, sitemap and analysis reads.

A small in-memory fake stands in for the searchconsole v1 client, so every
tool runs end to end without network access.
"""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch

import pytest

from adloop.config import AdLoopConfig, GscConfig

SITE = "sc-domain:example.com"


class _Req:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class _HttpError(Exception):
    def __init__(self, status: int, message: str = ""):
        super().__init__(message or f"HTTP {status}")
        self.resp = type("Resp", (), {"status": status})()


class FakeGSC:
    """Just enough of searchconsole v1 for the read modules."""

    def __init__(self):
        self.inspections: dict[str, dict] = {}
        self.inspect_errors: dict[str, Exception] = {}
        self.inspected: list[dict] = []
        self.sitemap_list: list[dict] = []
        self.sitemap_by_path: dict[str, dict] = {}
        self.sitemap_list_calls: list[dict] = []
        # (start, end, tuple(dimensions)) -> rows
        self.analytics: dict[tuple, list[dict]] = {}
        self.queries: list[dict] = []

    # urlInspection().index().inspect(body=...)
    def urlInspection(self):
        return self

    def index(self):
        return self

    def inspect(self, body):
        def run():
            self.inspected.append(body)
            url = body["inspectionUrl"]
            if url in self.inspect_errors:
                raise self.inspect_errors[url]
            return self.inspections.get(url, {"inspectionResult": {}})
        return _Req(run)

    # sitemaps()
    def sitemaps(self):
        fake = self

        class _S:
            def list(self, **kwargs):
                fake.sitemap_list_calls.append(kwargs)
                return _Req(lambda: {"sitemap": fake.sitemap_list})

            def get(self, siteUrl, feedpath):
                def run():
                    if feedpath not in fake.sitemap_by_path:
                        raise _HttpError(404, "Requested entity was not found.")
                    return fake.sitemap_by_path[feedpath]
                return _Req(run)

        return _S()

    # searchanalytics().query(siteUrl, body)
    def searchanalytics(self):
        return self

    def query(self, siteUrl, body):
        def run():
            self.queries.append(body)
            key = (body["startDate"], body["endDate"], tuple(body["dimensions"]))
            return {"rows": self.analytics.get(key, [])}
        return _Req(run)


@pytest.fixture
def config() -> AdLoopConfig:
    return AdLoopConfig(gsc=GscConfig(site_url=SITE))


@pytest.fixture
def fake():
    f = FakeGSC()
    with patch("adloop.gsc.client.get_gsc_client", return_value=f):
        yield f


def _inspection(verdict="PASS", coverage="Submitted and indexed", **index):
    result = {
        "verdict": verdict,
        "coverageState": coverage,
        "robotsTxtState": "ALLOWED",
        "indexingState": "INDEXING_ALLOWED",
        "pageFetchState": "SUCCESSFUL",
        "lastCrawlTime": "2026-12-01T10:00:00Z",
        "googleCanonical": index.pop("google", "https://example.com/a"),
        "userCanonical": index.pop("user", "https://example.com/a"),
        "sitemap": ["https://example.com/sitemap.xml"],
    }
    result.update(index)
    return {"inspectionResult": {
        "inspectionResultLink": "https://search.google.com/search-console/inspect?x",
        "indexStatusResult": result,
    }}


# ---------------------------------------------------------------------------
# Property membership
# ---------------------------------------------------------------------------


class TestUrlInProperty:
    @pytest.mark.parametrize("url, site, expected", [
        ("https://example.com/a", "sc-domain:example.com", True),
        ("http://shop.example.com/a", "sc-domain:example.com", True),
        ("https://notexample.com/a", "sc-domain:example.com", False),
        ("https://example.com/blog/x", "https://example.com/blog/", True),
        ("https://example.com/shop/x", "https://example.com/blog/", False),
        ("http://example.com/blog/x", "https://example.com/blog/", False),
        ("example.com/a", "sc-domain:example.com", False),
        # The same address written another way, as ad final URLs often are.
        ("https://example.com", "https://example.com/", True),
        ("https://example.com?gclid=1", "https://example.com/", True),
        ("HTTPS://Example.COM/a", "https://example.com/", True),
        ("https://example.com:443/a", "https://example.com/", True),
        ("http://example.com:80", "http://example.com/", True),
        ("https://Shop.Example.com:443", "sc-domain:example.com", True),
        # Still a different address.
        ("https://example.com:8443/a", "https://example.com/", False),
        ("http://example.com:443/a", "https://example.com/", False),
        ("https://example.com.evil.org/", "https://example.com/", False),
        ("https://example.com@evil.org/", "https://example.com/", False),
        ("https://example.com/Blog/x", "https://example.com/blog/", False),
        ("https://example.com", "https://example.com/blog/", False),
        ("https://example.com:port/", "https://example.com/", False),
    ])
    def test_membership(self, url, site, expected):
        from adloop.gsc.common import url_in_property

        assert url_in_property(url, site) is expected


# ---------------------------------------------------------------------------
# URL inspection
# ---------------------------------------------------------------------------


class TestInspectUrl:
    def test_indexed_page_has_no_issues(self, config, fake):
        from adloop.gsc.inspection import inspect_gsc_url

        fake.inspections["https://example.com/a"] = _inspection()
        result = inspect_gsc_url(config, url="https://example.com/a")

        assert result["verdict"] == "PASS"
        assert result["issues"] == []
        assert result["site_url"] == SITE
        assert fake.inspected[0] == {"inspectionUrl": "https://example.com/a", "siteUrl": SITE}
        assert any("not a live test" in i for i in result["insights"])

    def test_flags_noindex_robots_and_canonical(self, config, fake):
        from adloop.gsc.inspection import inspect_gsc_url

        fake.inspections["https://example.com/a"] = _inspection(
            verdict="NEUTRAL",
            coverage="Excluded by 'noindex' tag",
            indexingState="BLOCKED_BY_META_TAG",
            robotsTxtState="DISALLOWED",
            google="https://example.com/b",
        )
        result = inspect_gsc_url(config, url="https://example.com/a", language_code="de-DE")

        assert result["issues"] == [
            "not_indexed", "blocked_by_robots_txt", "noindex", "canonical_mismatch",
        ]
        assert fake.inspected[0]["languageCode"] == "de-DE"
        text = " ".join(result["insights"])
        assert "robots.txt" in text and "noindex" in text and "canonical" in text

    def test_unknown_url_is_never_crawled(self, config, fake):
        from adloop.gsc.inspection import inspect_gsc_url

        fake.inspections["https://example.com/new"] = {"inspectionResult": {"indexStatusResult": {
            "verdict": "NEUTRAL", "coverageState": "URL is unknown to Google",
        }}}
        result = inspect_gsc_url(config, url="https://example.com/new")
        assert "never_crawled" in result["issues"]

    def test_rich_result_errors(self, config, fake):
        from adloop.gsc.inspection import inspect_gsc_url

        response = _inspection()
        response["inspectionResult"]["richResultsResult"] = {
            "verdict": "FAIL",
            "detectedItems": [{"richResultType": "Product snippets", "items": [
                {"name": "Shoe", "issues": [{"issueMessage": "Missing field 'offers'", "severity": "ERROR"}]},
            ]}],
        }
        fake.inspections["https://example.com/a"] = response
        result = inspect_gsc_url(config, url="https://example.com/a")
        assert result["issues"] == ["rich_result_errors"]
        assert result["rich_results"]["types"][0]["issues"][0]["severity"] == "ERROR"

    def test_refuses_url_outside_property(self, config, fake):
        from adloop.gsc.inspection import inspect_gsc_url

        result = inspect_gsc_url(config, url="https://other.com/a")
        assert "not part of the Search Console property" in result["error"]
        assert fake.inspected == []

    def test_sends_the_url_as_given(self, fake):
        from adloop.gsc.inspection import check_gsc_indexing, inspect_gsc_url

        config = AdLoopConfig(gsc=GscConfig(site_url="https://example.com/"))
        url = "https://Example.com:443"
        fake.inspections[url] = _inspection()
        assert inspect_gsc_url(config, url=url)["url"] == url
        assert check_gsc_indexing(config, urls=[url])["inspected"] == 1
        assert [b["inspectionUrl"] for b in fake.inspected] == [url, url]
        assert {b["siteUrl"] for b in fake.inspected} == {"https://example.com/"}

    def test_requires_a_site(self, fake):
        from adloop.gsc.inspection import inspect_gsc_url

        result = inspect_gsc_url(AdLoopConfig(), url="https://example.com/a")
        assert "site_url is required" in result["error"]


@pytest.mark.parametrize("google, declared, mismatch", [
    ("https://example.com", "https://example.com/", False),
    ("https://example.com/a", "https://example.com/a/", True),
])
def test_canonicals_are_compared_as_addresses(google, declared, mismatch):
    from adloop.gsc.inspection import summarize

    entry = summarize("https://example.com", _inspection(google=google, user=declared))
    assert ("canonical_mismatch" in entry["issues"]) is mismatch


def test_alternate_page_is_not_reported_as_not_indexed():
    # Seen on a real property: a UTM-tagged URL pointing at its canonical.
    from adloop.gsc.inspection import issues_of

    entry = {
        "verdict": "NEUTRAL",
        "coverage_state": "Alternate page with proper canonical tag",
        "page_fetch_state": "SUCCESSFUL",
        "last_crawl_time": "2026-12-01T00:00:00Z",
        "google_canonical": "https://example.com/page/",
        "user_canonical": "https://example.com/page/",
    }
    assert issues_of(entry) == ["alternate_page"]


@pytest.mark.parametrize("tool", ["inspect", "batch", "sitemaps", "sitemap"])
def test_creator_profile_properties_are_refused_by_page_tools(config, fake, tool):
    # Seen on a real account: the sitemaps API answers a creator profile
    # property with a bare 400 "invalid argument".
    from adloop.gsc.inspection import check_gsc_indexing, inspect_gsc_url
    from adloop.gsc.sitemaps import get_gsc_sitemap, list_gsc_sitemaps

    site = "sc-creator-profile:instagram.com/example"
    result = {
        "inspect": lambda: inspect_gsc_url(config, url="https://www.instagram.com/example/", site_url=site),
        "batch": lambda: check_gsc_indexing(config, urls=["https://www.instagram.com/example/"], site_url=site),
        "sitemaps": lambda: list_gsc_sitemaps(config, site_url=site),
        "sitemap": lambda: get_gsc_sitemap(config, sitemap_url="https://example.com/s.xml", site_url=site),
    }[tool]()
    assert "creator profile" in result["error"]
    assert fake.sitemap_list_calls == []


class TestCheckIndexing:
    def test_groups_urls_by_issue(self, config, fake):
        from adloop.gsc.inspection import check_gsc_indexing

        fake.inspections["https://example.com/a"] = _inspection()
        fake.inspections["https://example.com/b"] = _inspection(
            verdict="FAIL", coverage="Not found (404)", pageFetchState="NOT_FOUND",
        )
        result = check_gsc_indexing(config, urls=[
            "https://example.com/a", "https://example.com/b", "https://example.com/a",
        ])

        assert result["inspected"] == 2  # duplicate dropped
        assert result["by_verdict"] == {"PASS": 1, "FAIL": 1}
        issues = {g["issue"]: g["urls"] for g in result["issues"]}
        assert issues["fetch_error"] == ["https://example.com/b"]
        assert issues["not_indexed"] == ["https://example.com/b"]
        assert "1 of 2" in result["insights"][0]

    def test_refuses_more_than_the_cap(self, config, fake):
        from adloop.gsc.inspection import MAX_BATCH_URLS, check_gsc_indexing

        urls = [f"https://example.com/p{i}" for i in range(MAX_BATCH_URLS + 1)]
        result = check_gsc_indexing(config, urls=urls)
        assert "at most" in result["error"]
        assert fake.inspected == []

    def test_refuses_urls_outside_property(self, config, fake):
        from adloop.gsc.inspection import check_gsc_indexing

        result = check_gsc_indexing(config, urls=["https://example.com/a", "https://x.org/"])
        assert result["outside_property"] == ["https://x.org/"]
        assert fake.inspected == []

    def test_one_failing_url_does_not_hide_the_rest(self, config, fake):
        from adloop.gsc.inspection import check_gsc_indexing

        fake.inspections["https://example.com/b"] = _inspection()
        fake.inspect_errors["https://example.com/a"] = _HttpError(500, "backend error")
        result = check_gsc_indexing(config, urls=["https://example.com/a", "https://example.com/b"])
        assert result["inspected"] == 1
        assert result["errors"][0]["url"] == "https://example.com/a"

    @pytest.mark.parametrize("error", [
        _HttpError(401, "Request had invalid authentication credentials."),
        _HttpError(403, "Request had insufficient authentication scopes."),
        RuntimeError("invalid_grant: Token has been expired or revoked."),
        TimeoutError("The read operation timed out"),
    ])
    def test_error_that_hits_every_url_is_raised(self, config, fake, error):
        from adloop.gsc.inspection import check_gsc_indexing

        urls = [f"https://example.com/{i}" for i in range(5)]
        fake.inspect_errors = dict.fromkeys(urls, error)
        with pytest.raises(type(error)):
            check_gsc_indexing(config, urls=urls)
        assert len(fake.inspected) == 1

    def test_missing_scope_reaches_the_reconnect_hint(self, config, fake):
        from adloop import server

        urls = ["https://example.com/a", "https://example.com/b"]
        error = _HttpError(403, "Request had insufficient authentication scopes.")
        fake.inspect_errors = dict.fromkeys(urls, error)
        with patch.object(server, "current_config", return_value=config):
            result = server.check_gsc_indexing(urls=urls)
        assert result["auth_error"] == "INSUFFICIENT_SCOPES"
        assert result["hint"]

    def test_quota_error_stops_and_lists_the_rest(self, config, fake):
        from adloop.gsc.inspection import check_gsc_indexing

        fake.inspections["https://example.com/a"] = _inspection()
        fake.inspect_errors["https://example.com/b"] = _HttpError(429, "Quota exceeded")
        urls = ["https://example.com/a", "https://example.com/b", "https://example.com/c"]
        result = check_gsc_indexing(config, urls=urls)

        assert result["inspected"] == 1
        assert result["not_inspected"] == ["https://example.com/b", "https://example.com/c"]
        assert len(fake.inspected) == 2  # stopped after the 429
        assert any("quota" in i for i in result["insights"])


# ---------------------------------------------------------------------------
# Sitemaps
# ---------------------------------------------------------------------------


def _sitemap(path="https://example.com/sitemap.xml", **over):
    raw = {
        "path": path,
        "type": "sitemap",
        "isSitemapsIndex": False,
        "isPending": False,
        "lastSubmitted": "2026-12-01T00:00:00Z",
        "lastDownloaded": (date.today() - timedelta(days=2)).isoformat() + "T00:00:00Z",
        "errors": "0",
        "warnings": "0",
        "contents": [{"type": "web", "submitted": "120", "indexed": "0"}],
    }
    raw.update(over)
    return raw


class TestSitemaps:
    def test_lists_and_converts_counters(self, config, fake):
        from adloop.gsc.sitemaps import list_gsc_sitemaps

        fake.sitemap_list = [_sitemap()]
        result = list_gsc_sitemaps(config)

        sitemap = result["sitemaps"][0]
        assert sitemap["errors"] == 0
        assert sitemap["contents"] == [{"type": "web", "submitted": 120}]
        assert result["submitted_urls"] == 120
        assert "without errors" in result["insights"][-1]
        assert fake.sitemap_list_calls == [{"siteUrl": SITE}]

    def test_counts_the_urls_of_a_sitemap_index(self, config, fake):
        # WordPress submits only wp-sitemap.xml, an index whose contents add
        # up its children: those URLs are the property's submitted URLs.
        from adloop.gsc.sitemaps import list_gsc_sitemaps

        fake.sitemap_list = [
            _sitemap(
                "https://example.com/wp-sitemap.xml",
                isSitemapsIndex=True,
                contents=[{"type": "web", "submitted": "51"}],
            )
        ]
        result = list_gsc_sitemaps(config)

        assert result["submitted_urls"] == 51
        assert "notes" not in result

    def test_notes_possible_double_count_of_index_and_sitemap(self, config, fake):
        from adloop.gsc.sitemaps import list_gsc_sitemaps

        fake.sitemap_list = [
            _sitemap("https://example.com/sitemap_index.xml", isSitemapsIndex=True),
            _sitemap(),
        ]
        result = list_gsc_sitemaps(config)

        assert result["submitted_urls"] == 240
        assert "counted twice" in result["notes"][0]

    def test_flags_errors_and_stale_downloads(self, config, fake):
        from adloop.gsc.sitemaps import list_gsc_sitemaps

        fake.sitemap_list = [
            _sitemap(errors="3"),
            _sitemap("https://example.com/old.xml", lastDownloaded="2026-01-01T00:00:00Z"),
            _sitemap("https://example.com/new.xml", lastDownloaded=None, isPending=True),
        ]
        text = " ".join(list_gsc_sitemaps(config)["insights"])
        assert "3 error(s)" in text
        assert "days ago" in text
        assert "never downloaded" in text and "pending" in text

    def test_empty_property_says_no_sitemaps(self, config, fake):
        from adloop.gsc.sitemaps import list_gsc_sitemaps

        result = list_gsc_sitemaps(config)
        assert result["total"] == 0
        assert "No sitemaps are submitted" in result["insights"][0]

    def test_sitemap_index_is_passed_through(self, config, fake):
        from adloop.gsc.sitemaps import list_gsc_sitemaps

        list_gsc_sitemaps(config, sitemap_index="https://example.com/index.xml")
        assert fake.sitemap_list_calls[0]["sitemapIndex"] == "https://example.com/index.xml"

    def test_get_one(self, config, fake):
        from adloop.gsc.sitemaps import get_gsc_sitemap

        fake.sitemap_by_path["https://example.com/sitemap.xml"] = _sitemap(isSitemapsIndex=True)
        result = get_gsc_sitemap(config, sitemap_url="https://example.com/sitemap.xml")
        assert result["is_index"] is True
        assert any("sitemap index" in i for i in result["insights"])

    def test_get_strips_the_url(self, config, fake):
        from adloop.gsc.sitemaps import get_gsc_sitemap

        fake.sitemap_by_path["https://example.com/sitemap.xml"] = _sitemap()
        result = get_gsc_sitemap(config, sitemap_url=" https://example.com/sitemap.xml\n")
        assert "error" not in result
        assert "required" in get_gsc_sitemap(config, sitemap_url="  ")["error"]

    def test_get_missing_is_a_clear_error(self, config, fake):
        from adloop.gsc.sitemaps import get_gsc_sitemap

        result = get_gsc_sitemap(config, sitemap_url="https://example.com/nope.xml")
        assert "is not submitted" in result["error"]


# ---------------------------------------------------------------------------
# Period comparison and drop diagnosis
# ---------------------------------------------------------------------------


def _row(keys, clicks, impressions, position, ctr=None):
    return {
        "keys": keys,
        "clicks": clicks,
        "impressions": impressions,
        "ctr": ctr if ctr is not None else (clicks / impressions if impressions else 0),
        "position": position,
    }


class TestComparePeriods:
    def test_default_periods_end_at_final_data(self, config, fake):
        from adloop.gsc.analysis import FINAL_DATA_LAG_DAYS, compare_gsc_periods

        result = compare_gsc_periods(config, dimensions=[])
        end = date.today() - timedelta(days=FINAL_DATA_LAG_DAYS)
        assert result["current"] == {
            "start": (end - timedelta(days=27)).isoformat(), "end": end.isoformat(),
        }
        assert result["previous"]["end"] == (end - timedelta(days=28)).isoformat()
        assert "breakdown" not in result

    def test_joins_rows_and_ranks_losers_and_gainers(self, config, fake):
        from adloop.gsc.analysis import compare_gsc_periods

        cur, prev = ("2026-11-01", "2026-11-28"), ("2026-10-04", "2026-10-31")
        fake.analytics[(*cur, ())] = [_row([], 60, 2000, 6.0)]
        fake.analytics[(*prev, ())] = [_row([], 100, 2100, 4.0)]
        fake.analytics[(*cur, ("query",))] = [
            _row(["shoes"], 10, 500, 8.0), _row(["boots"], 50, 900, 3.0),
        ]
        fake.analytics[(*prev, ("query",))] = [
            _row(["shoes"], 70, 600, 2.5), _row(["sandals"], 5, 100, 9.0),
            _row(["boots"], 25, 800, 3.5),
        ]
        result = compare_gsc_periods(
            config, date_range_start=cur[0], date_range_end=cur[1],
            compare_start=prev[0], compare_end=prev[1],
        )

        totals = result["totals"]["change"]
        assert totals["clicks_change"] == -40
        assert totals["clicks_change_pct"] == -40.0
        assert totals["position_change"] == 2.0
        breakdown = result["breakdown"]
        assert [r["query"] for r in breakdown["losers"]] == ["shoes", "sandals"]
        assert breakdown["losers"][1]["status"] == "lost"
        assert breakdown["gainers"][0]["query"] == "boots"
        assert breakdown["lost_rows"] == 1
        assert any("ranking loss" in i for i in result["insights"])
        assert any("anonymized" in n for n in result["notes"])

    def test_impression_driven_drop(self, config, fake):
        from adloop.gsc.analysis import compare_gsc_periods

        cur, prev = ("2026-11-01", "2026-11-28"), ("2026-10-04", "2026-10-31")
        fake.analytics[(*cur, ())] = [_row([], 50, 1000, 5.0)]
        fake.analytics[(*prev, ())] = [_row([], 100, 2000, 5.2)]
        result = compare_gsc_periods(config, date_range_start=cur[0], date_range_end=cur[1],
                                     compare_start=prev[0], compare_end=prev[1], dimensions=[])
        assert any("Impressions fell while the average position held" in i
                   for i in result["insights"])

    def test_small_site_ranks_zero_click_rows_by_impressions(self, config, fake):
        # Seen on a real low-traffic property: queries had impressions but no
        # clicks, and losers/gainers came back empty.
        from adloop.gsc.analysis import compare_gsc_periods

        cur, prev = ("2026-11-01", "2026-11-28"), ("2026-10-04", "2026-10-31")
        fake.analytics[(*cur, ())] = [_row([], 3, 1100, 10.5)]
        fake.analytics[(*prev, ())] = [_row([], 2, 200, 13.5)]
        fake.analytics[(*cur, ("query",))] = [
            _row(["ads course"], 0, 300, 9.0), _row(["agency"], 0, 5, 20.0),
        ]
        fake.analytics[(*prev, ("query",))] = [
            _row(["ads course"], 0, 40, 12.0), _row(["agency"], 0, 60, 15.0),
        ]
        result = compare_gsc_periods(
            config, date_range_start=cur[0], date_range_end=cur[1],
            compare_start=prev[0], compare_end=prev[1],
        )

        breakdown = result["breakdown"]
        assert [r["query"] for r in breakdown["gainers"]] == ["ads course"]
        assert [r["query"] for r in breakdown["losers"]] == ["agency"]

    def test_position_caveat_only_when_position_worsened_with_more_impressions(
        self, config, fake
    ):
        from adloop.gsc.analysis import explain_totals

        better = explain_totals(
            {"clicks": 3, "impressions": 1100, "ctr": 0.27, "position": 10.5},
            {"clicks": 2, "impressions": 200, "ctr": 1.0, "position": 13.5},
        )
        assert not any("weighted by impressions" in i for i in better)
        worse = explain_totals(
            {"clicks": 30, "impressions": 2000, "ctr": 1.5, "position": 12.0},
            {"clicks": 20, "impressions": 1000, "ctr": 2.0, "position": 9.0},
        )
        assert any("weighted by impressions" in i for i in worse)

    def _capped(self, config, fake, cur_rows, prev_rows):
        """Compare with the row limit patched to 3 rows per period."""
        from adloop.gsc import analysis

        cur, prev = ("2026-11-01", "2026-11-28"), ("2026-10-04", "2026-10-31")
        fake.analytics[(*cur, ("query",))] = cur_rows
        fake.analytics[(*prev, ("query",))] = prev_rows
        with patch.object(analysis, "MAX_ROWS_PER_REQUEST", 3):
            return analysis.compare_gsc_periods(
                config, date_range_start=cur[0], date_range_end=cur[1],
                compare_start=prev[0], compare_end=prev[1],
            )["breakdown"]

    def test_rows_outside_the_fetched_ones_are_not_called_new_or_lost(self, config, fake):
        result = self._capped(
            config, fake,
            [_row(["a"], 90, 900, 2.0), _row(["b"], 40, 400, 3.0), _row(["c"], 10, 90, 5.0)],
            [_row(["a"], 80, 900, 2.0), _row(["d"], 60, 700, 3.0), _row(["e"], 20, 90, 5.0)],
        )

        assert result["new_rows"] == result["lost_rows"] == 0
        assert result["rows_outside_fetch"] == 4
        losers = {r["query"]: r for r in result["losers"]}
        gainers = {r["query"]: r for r in result["gainers"]}
        assert losers["d"]["status"] == "outside_current_rows"
        assert losers["d"]["clicks"] is None and losers["d"]["position"] is None
        # "d" had 60 clicks and at most 10 now (the last row fetched).
        assert losers["d"]["clicks_change"] == -50
        assert losers["d"]["clicks_change_pct"] is None
        assert gainers["b"]["status"] == "outside_previous_rows"
        assert gainers["b"]["clicks_change"] == 20
        # "c" has 10 clicks and may have had up to 20: nothing is known.
        assert "c" not in gainers and "c" not in losers
        assert "not known to be" in result["note"]

    def test_only_the_capped_period_is_uncertain(self, config, fake):
        result = self._capped(
            config, fake,
            [_row(["a"], 90, 900, 2.0), _row(["b"], 40, 400, 3.0)],  # all its rows
            [_row(["a"], 80, 900, 2.0), _row(["d"], 60, 700, 3.0), _row(["e"], 20, 90, 5.0)],
        )

        assert result["lost_rows"] == 2
        assert result["losers"][0]["status"] == "lost"
        assert result["losers"][0]["clicks_change"] == -60
        assert result["gainers"][0]["status"] == "outside_previous_rows"

    def test_no_position_stays_none(self, config, fake):
        # Discover and Google News return no position.
        from adloop.gsc.analysis import compare_gsc_periods

        cur, prev = ("2026-11-01", "2026-11-28"), ("2026-10-04", "2026-10-31")
        for period, clicks, impressions in ((cur, 50, 1000), (prev, 100, 2000)):
            row = _row([], clicks, impressions, 0)
            del row["position"]
            fake.analytics[(*period, ())] = [row]
        result = compare_gsc_periods(
            config, date_range_start=cur[0], date_range_end=cur[1], compare_start=prev[0],
            compare_end=prev[1], dimensions=[], search_type="discover",
        )
        assert result["totals"]["current"]["position"] is None
        assert result["totals"]["change"]["position_change"] is None
        text = " ".join(result["insights"])
        assert "Impressions fell" in text
        assert "position held" not in text

    @pytest.mark.parametrize("before, after, impressions, ranking_loss", [
        (1.5, 2.5, 900, True),
        (40.0, 41.0, 900, False),
        # More impressions: a shift in what ranks explains it better.
        (4.0, 6.0, 2000, False),
    ])
    def test_ranking_loss_is_relative(self, before, after, impressions, ranking_loss):
        from adloop.gsc.analysis import explain_totals

        insights = explain_totals(
            {"clicks": 50, "impressions": impressions, "ctr": 5.0, "position": after},
            {"clicks": 100, "impressions": 1000, "ctr": 10.0, "position": before},
        )
        assert any("a ranking loss is the likely driver" in i for i in insights) is ranking_loss

    def test_comparison_older_than_the_history_is_noted(self, config, fake):
        from adloop.gsc.analysis import compare_gsc_periods

        def notes(days_back):
            start = date.today() - timedelta(days=days_back)
            return " ".join(compare_gsc_periods(
                config, dimensions=[], compare_start=start.isoformat(),
                compare_end=(start + timedelta(days=27)).isoformat(),
            ).get("notes", []))

        assert "16 months" in notes(600)
        assert "16 months" not in notes(394)

    def test_validates_dates(self, config, fake):
        from adloop.gsc.analysis import compare_gsc_periods

        assert "after" in compare_gsc_periods(
            config, date_range_start="2026-11-10", date_range_end="2026-11-01")["error"]
        assert "both" in compare_gsc_periods(config, compare_start="2026-10-01")["error"]
        assert "not a date" in compare_gsc_periods(config, date_range_end="lastweek")["error"]
        assert "hour" in compare_gsc_periods(config, dimensions=["hour"])["error"]
        assert "date" in compare_gsc_periods(config, dimensions=["date"])["error"]

    def test_uneven_periods_are_noted(self, config, fake):
        from adloop.gsc.analysis import compare_gsc_periods

        result = compare_gsc_periods(
            config, date_range_start="2026-11-01", date_range_end="2026-11-28",
            compare_start="2026-10-01", compare_end="2026-10-10", dimensions=[],
        )
        assert any("differ in length" in n for n in result["notes"])


class TestStepDown:
    def test_finds_the_drop_day(self):
        from adloop.gsc.analysis import _step_down

        daily = [(f"d{i}", 100) for i in range(14)] + [(f"d{i}", 40) for i in range(14, 28)]
        step = _step_down(daily, 7)
        assert step["date"] == "d14"
        assert step["change_pct"] == -60.0

    def test_gradual_decline_is_not_a_step(self):
        from adloop.gsc.analysis import _step_down

        daily = [(f"d{i}", 100 - i) for i in range(28)]
        assert _step_down(daily, 7) is None

    def test_a_click_or_two_is_noise_not_a_step(self):
        # Seen on a real low-traffic property: 0.1 -> 0.0 clicks a day was
        # reported as a 100% drop.
        from adloop.gsc.analysis import _step_down

        daily = [(f"d{i}", 1 if i in (7, 14) else 0) for i in range(56)]
        assert _step_down(daily, 7) is None

    @pytest.mark.parametrize("per_day", [1, 5, 20, 60])
    def test_steady_traffic_has_no_step(self, per_day):
        # Random traffic around a constant weekly pattern, over the longest
        # period: the many candidate days must not turn noise into a step.
        import random

        from adloop.gsc.analysis import _step_down

        rng = random.Random(153)
        week = [1.2, 1.2, 1.2, 1.1, 1.0, 0.65, 0.65]
        found = 0
        for _ in range(40):
            daily = []
            for i in range(360):
                mean = per_day * week[i % 7]
                daily.append((f"d{i}", max(0, round(rng.gauss(mean, mean ** 0.5)))))
            found += _step_down(daily) is not None
        assert found <= 2

    def test_weekends_are_not_a_step(self):
        from adloop.gsc.analysis import _step_down

        daily = [(f"d{i}", 20 if i % 7 in (5, 6) else 100) for i in range(20)]
        assert _step_down(daily) is None

    def test_two_weeks_cannot_date_the_step(self):
        from adloop.gsc.analysis import _step_down

        daily = [(f"d{i}", 100 if i < 7 else 10) for i in range(14)]
        assert _step_down(daily) is None


class TestDiagnoseDrop:
    def test_diagnosis_end_to_end(self, config, fake):
        from adloop.gsc.analysis import FINAL_DATA_LAG_DAYS, diagnose_gsc_traffic_drop

        days = 14
        end = date.today() - timedelta(days=FINAL_DATA_LAG_DAYS)
        cur = ((end - timedelta(days=days - 1)).isoformat(), end.isoformat())
        prev_start = end - timedelta(days=2 * days - 1)
        prev = (prev_start.isoformat(), (end - timedelta(days=days)).isoformat())

        fake.analytics[(*cur, ())] = [_row([], 140, 5000, 7.0)]
        fake.analytics[(*prev, ())] = [_row([], 700, 6000, 3.0)]
        fake.analytics[(prev_start.isoformat(), end.isoformat(), ("date",))] = [
            _row([(prev_start + timedelta(days=i)).isoformat()], 50 if i < days else 10, 400, 4.0)
            for i in range(2 * days)
        ]
        fake.analytics[(*cur, ("page",))] = [_row(["https://example.com/a"], 20, 900, 9.0)]
        fake.analytics[(*prev, ("page",))] = [_row(["https://example.com/a"], 500, 1000, 2.0)]
        fake.analytics[(*prev, ("device",))] = [_row(["MOBILE"], 600, 5000, 3.0)]
        fake.analytics[(*cur, ("device",))] = [_row(["MOBILE"], 100, 4000, 7.0)]
        fake.inspections["https://example.com/a"] = _inspection(
            verdict="NEUTRAL", coverage="Excluded by 'noindex' tag",
            indexingState="BLOCKED_BY_META_TAG",
        )

        result = diagnose_gsc_traffic_drop(config, days=days, inspect_top=2)

        assert result["step_down"]["date"] == cur[0]
        assert result["pages"]["losers"][0]["page"] == "https://example.com/a"
        assert result["inspections"][0]["issues"] == ["not_indexed", "noindex"]
        text = " ".join(result["insights"])
        assert "The drop starts around" in text
        assert "indexing issue" in text
        assert "MOBILE" in text
        assert len(result["daily_clicks"]) == 2 * days
        # Only the one losing page was inspected.
        assert [b["inspectionUrl"] for b in fake.inspected] == ["https://example.com/a"]

    def test_no_drop_says_so_and_inspects_nothing(self, config, fake):
        from adloop.gsc.analysis import diagnose_gsc_traffic_drop

        result = diagnose_gsc_traffic_drop(config, days=7)
        assert any("did not fall" in i for i in result["insights"])
        assert fake.inspected == []

    def _traffic(self, fake, days, clicks_by_day):
        """Totals and daily rows for both periods from one list of clicks."""
        from adloop.gsc.analysis import FINAL_DATA_LAG_DAYS

        end = date.today() - timedelta(days=FINAL_DATA_LAG_DAYS)
        dates = [(end - timedelta(days=2 * days - 1 - i)).isoformat() for i in range(2 * days)]
        for period in (slice(0, days), slice(days, None)):
            span, clicks = dates[period], clicks_by_day[period]
            fake.analytics[(span[0], span[-1], ())] = [_row([], sum(clicks), 5000, 4.0)]
        fake.analytics[(dates[0], dates[-1], ("date",))] = [
            _row([d], c, 400, 4.0) for d, c in zip(dates, clicks_by_day)
        ]
        return dates

    def test_no_step_is_reported_when_clicks_did_not_fall(self, config, fake):
        # A peak inside the current period steps down, but the period gained.
        from adloop.gsc.analysis import diagnose_gsc_traffic_drop

        self._traffic(fake, 28, [50] * 28 + [200] * 14 + [50] * 14)
        result = diagnose_gsc_traffic_drop(config)
        text = " ".join(result["insights"])
        assert result["step_down"] is None
        assert "drop starts" not in text
        assert "did not fall" in text

    def test_short_period_says_it_cannot_date_the_drop(self, config, fake):
        from adloop.gsc.analysis import diagnose_gsc_traffic_drop

        self._traffic(fake, 7, [100] * 7 + [20] * 7)
        result = diagnose_gsc_traffic_drop(config, days=7)
        text = " ".join(result["insights"])
        assert result["step_down"] is None
        assert "too short" in text
        assert "gradual" not in text

    def test_windows_are_a_week_in_short_periods_too(self, config, fake):
        from adloop.gsc.analysis import diagnose_gsc_traffic_drop

        dates = self._traffic(fake, 10, [100] * 11 + [20] * 9)
        step = diagnose_gsc_traffic_drop(config, days=10)["step_down"]
        assert step["window_days"] == 7
        assert step["date"] == dates[11]

    def test_quota_error_stops_the_inspections(self, config, fake):
        from adloop.gsc.analysis import diagnose_gsc_traffic_drop

        dates = self._traffic(fake, 14, [100] * 14 + [20] * 14)
        urls = [f"https://example.com/{i}" for i in range(3)]
        fake.analytics[(dates[0], dates[13], ("page",))] = [_row([u], 200, 900, 4.0) for u in urls]
        fake.analytics[(dates[14], dates[-1], ("page",))] = [_row([u], 10, 900, 4.0) for u in urls]
        fake.inspect_errors = dict.fromkeys(urls, _HttpError(429, "Quota exceeded"))
        result = diagnose_gsc_traffic_drop(config, days=14)
        assert len(fake.inspected) == 1
        assert len(result["inspections"]) == 1

    def test_a_few_lost_clicks_are_called_noise(self, config, fake):
        # Seen on a real creator profile property: 2 -> 0 clicks was reported
        # as a gradual 100% loss.
        from adloop.gsc.analysis import FINAL_DATA_LAG_DAYS, diagnose_gsc_traffic_drop

        days = 7
        end = date.today() - timedelta(days=FINAL_DATA_LAG_DAYS)
        cur = ((end - timedelta(days=days - 1)).isoformat(), end.isoformat())
        prev = ((end - timedelta(days=2 * days - 1)).isoformat(),
                (end - timedelta(days=days)).isoformat())
        fake.analytics[(*cur, ())] = [_row([], 0, 150, 19.0)]
        fake.analytics[(*prev, ())] = [_row([], 2, 130, 23.0)]

        result = diagnose_gsc_traffic_drop(config, days=days)

        text = " ".join(result["insights"])
        assert "within normal variation" in text
        assert "gradual" not in text

    def test_creator_profile_skips_url_inspection(self, config, fake):
        from adloop.gsc.analysis import FINAL_DATA_LAG_DAYS, diagnose_gsc_traffic_drop

        days = 7
        end = date.today() - timedelta(days=FINAL_DATA_LAG_DAYS)
        cur = ((end - timedelta(days=days - 1)).isoformat(), end.isoformat())
        prev = ((end - timedelta(days=2 * days - 1)).isoformat(),
                (end - timedelta(days=days)).isoformat())
        fake.analytics[(*cur, ())] = [_row([], 10, 500, 8.0)]
        fake.analytics[(*prev, ())] = [_row([], 100, 900, 4.0)]
        fake.analytics[(*cur, ("page",))] = [_row(["https://www.instagram.com/p/x/"], 5, 200, 9.0)]
        fake.analytics[(*prev, ("page",))] = [_row(["https://www.instagram.com/p/x/"], 90, 600, 3.0)]

        result = diagnose_gsc_traffic_drop(
            config, site_url="sc-creator-profile:instagram.com/example", days=days,
        )

        assert fake.inspected == []
        assert any("creator profile" in n for n in result["notes"])


def test_read_tools_registered_under_gsc():
    import asyncio

    from adloop import server

    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    for name in ("inspect_gsc_url", "check_gsc_indexing", "list_gsc_sitemaps", "get_gsc_sitemap",
                 "compare_gsc_periods", "diagnose_gsc_traffic_drop"):
        assert server._TOOL_TAGS[name] == frozenset({"gsc"}), name
        assert tools[name].annotations.read_only_hint, name
