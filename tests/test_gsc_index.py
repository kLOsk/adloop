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


def test_read_tools_registered_under_gsc():
    import asyncio

    from adloop import server

    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    for name in ("inspect_gsc_url", "check_gsc_indexing", "list_gsc_sitemaps", "get_gsc_sitemap"):
        assert server._TOOL_TAGS[name] == frozenset({"gsc"}), name
        assert tools[name].annotations.read_only_hint, name
