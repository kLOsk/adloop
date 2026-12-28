"""Landing pages of single Google Ads keywords (ads/keyword_urls.py)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from adloop.ads import bids, keyword_urls, read, write
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from tests.test_ads_write import _FakeClient, _FakeGoogleAdsService, _FakePathService

CID = "1234567890"
GROUP = "200364807525"
AD_PAGE = "https://example.com/ads"


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(ads=AdsConfig(customer_id=CID), safety=SafetyConfig(log_file=str(tmp_path / "audit.log")))


@pytest.fixture(autouse=True)
def checked(monkeypatch):
    """Every page answers, except those with 'missing' or 'slow' in the address."""
    seen: list[str] = []

    def validate(urls, timeout=10):
        seen.extend(urls)
        return (
            {u: "HTTP 404" if "missing" in u else None for u in urls},
            {u: "HTTP 503" for u in urls if "slow" in u},
        )

    monkeypatch.setattr(write, "_validate_urls", validate)
    return seen


def _row(criterion, text, *, page="", mobile="", status="ENABLED"):
    return {
        "ad_group_criterion.criterion_id": criterion, "ad_group_criterion.keyword.text": text,
        "ad_group_criterion.keyword.match_type": "PHRASE", "ad_group_criterion.status": status,
        "ad_group_criterion.final_urls": [page] if page else [],
        "ad_group_criterion.final_mobile_urls": [mobile] if mobile else [],
        "ad_group.id": int(GROUP), "ad_group.name": "Google Ads MCP", "campaign.name": "Search | DACH",
    }


@pytest.fixture
def account(monkeypatch):
    state = SimpleNamespace(keywords=[
        _row(111, "google ads mcp", page="https://example.com/old"),
        _row(222, "ga4 mcp"),
        _row(333, "ads chatgpt", page="https://example.com/old", mobile="https://m.example.com/old", status="PAUSED"),
    ], ads=[{"ad_group.id": int(GROUP), "ad_group.name": "Google Ads MCP",
             "ad_group_ad.ad.final_urls": [AD_PAGE]}], queries=[])

    def execute_query(_config, _cid, query):
        state.queries.append(query)
        return state.ads if "FROM ad_group_ad " in query else state.keywords

    monkeypatch.setattr("adloop.ads.gaql.execute_query", execute_query)
    monkeypatch.setattr(write, "_check_broad_match_safety", lambda *_a: [])
    return state


def _draft(config, *pairs):
    return keyword_urls.update_keyword_urls(
        config, customer_id=CID, urls=[{"keyword_id": f"{GROUP}~{k}", "final_url": u} for k, u in pairs]
    )


class TestDraft:
    def test_preview_shows_the_current_and_the_new_page(self, config, account, checked):
        result = _draft(config, (111, "https://example.com/new"), (222, " https://example.com/new "))

        first, second = result["changes"]["keywords"]
        assert (first["current_final_url"], first["final_url"]) == ("https://example.com/old", "https://example.com/new")
        assert (first["keyword"], first["match_type"], first["ad_group_name"], first["campaign_name"]) == (
            "google ads mcp", "PHRASE", "Google Ads MCP", "Search | DACH")
        assert second["final_url"] == "https://example.com/new"
        assert second["current_final_url"] == "none (the page of the ad applies)"
        assert "note" not in second
        assert checked == ["https://example.com/new"]  # one page, one check
        assert "warnings" not in result

    @pytest.mark.parametrize("empty", ["", None, "  "])
    def test_an_empty_address_removes_the_keywords_own_page(self, config, account, checked, empty):
        [row] = _draft(config, (111, empty))["changes"]["keywords"]
        assert row["final_url"] == "none (the page of the ad applies)"
        assert checked == []

    def test_an_unreachable_page_is_refused(self, config, account):
        result = _draft(config, (111, "https://example.com/missing"))
        assert result["error"] == "URL validation failed"
        assert "HTTP 404" in result["details"][0]

    def test_a_page_that_could_not_be_checked_is_named(self, config, account):
        assert "HTTP 503" in _draft(config, (111, "https://example.com/slow"))["warnings"][0]

    def test_another_website_than_the_ads_is_pointed_out(self, config, account):
        [warning] = _draft(config, (111, "https://other.example.org/x"))["warnings"]
        assert "other.example.org is another website" in warning and "example.com" in warning

    @pytest.mark.parametrize("page", ["https://www.example.com/x", "https://shop.example.com/x"])
    def test_the_same_website_is_not(self, config, account, page):
        assert "warnings" not in _draft(config, (111, page))

    def test_a_separate_page_for_phones_goes_with_the_change(self, config, account):
        [row] = _draft(config, (333, "https://example.com/new"))["changes"]["keywords"]
        assert row["current_final_mobile_url"] == "https://m.example.com/old"
        assert "phones" in row["note"]
        assert row["status"] == "PAUSED"

    def test_the_same_page_again_is_no_change(self, config, account):
        result = _draft(config, (111, "https://example.com/old"), (222, ""))
        assert result["status"] == "NO_CHANGE"
        assert "already leads there" in result["details"][0] and "no page of its own" in result["details"][1]

    @pytest.mark.parametrize("urls, message", [
        (None, "at least one"),
        ([{"keyword_id": f"{GROUP}~111"}], "keyword_id and final_url"),
        ([{"keyword_id": "111", "final_url": "https://example.com"}], "<ad group id>~<keyword id>"),
        ([{"keyword_id": f"{GROUP}~111", "final_url": ["https://example.com"]}], "single address"),
        ([{"keyword_id": f"{GROUP}~111", "final_url": ""}] * 2, "listed twice"),
        ([{"keyword_id": f"{GROUP}~{n}", "final_url": ""} for n in range(101)], "At most 100"),
        ([{"keyword_id": f"{GROUP}~999", "final_url": ""}], "was not found"),
    ])
    def test_unusable_input_is_refused(self, config, account, urls, message):
        result = keyword_urls.update_keyword_urls(config, customer_id=CID, urls=urls)
        assert result["error"] == "Validation failed"
        assert message in " ".join(result["details"])

    def test_it_can_be_blocked(self, config, account):
        config.safety.blocked_operations = ["update_keyword_urls"]
        assert "blocked" in _draft(config, (111, ""))["error"]


class _Criteria:
    def __init__(self):
        self.operations = None

    def mutate_ad_group_criteria(self, customer_id, operations):
        self.operations = operations
        return SimpleNamespace(results=[SimpleNamespace(resource_name=o.update.resource_name) for o in operations])


def _client(rows):
    search = SimpleNamespace(search=lambda customer_id, query: [
        SimpleNamespace(
            ad_group=SimpleNamespace(id=int(GROUP)),
            ad_group_criterion=SimpleNamespace(criterion_id=c, final_urls=urls, final_mobile_urls=mobile),
        ) for c, urls, mobile in rows
    ])
    criteria = _Criteria()
    return _FakeClient({"GoogleAdsService": search, "AdGroupCriterionService": criteria}), criteria


class TestApply:
    def _payload(self, config, *pairs):
        return preview_store.get_plan(_draft(config, *pairs)["plan_id"]).apply_only_payload

    def test_sets_clears_and_takes_the_phone_page_along(self, config, account):
        payload = self._payload(config, (111, ""), (222, "https://example.com/new"), (333, "https://example.com/new"))
        client, criteria = _client([
            (111, ["https://example.com/old"], []), (222, [], []),
            (333, ["https://example.com/old"], ["https://m.example.com/old"]),
        ])
        assert keyword_urls.apply_keyword_urls(client, CID, payload)["updated_count"] == 3

        cleared, added, both = criteria.operations
        assert cleared.update.resource_name == f"customers/{CID}/adGroupCriteria/{GROUP}~111"
        assert list(cleared.update.final_urls) == [] and list(cleared.update_mask.paths) == ["final_urls"]
        assert list(added.update.final_urls) == ["https://example.com/new"]
        assert list(both.update_mask.paths) == ["final_urls", "final_mobile_urls"]
        assert list(both.update.final_mobile_urls) == []

    @pytest.mark.parametrize("now", [
        [(111, ["https://example.com/other"], [])], [(111, ["https://example.com/old"], ["https://m.example.com"])], [],
    ])
    def test_a_page_changed_after_the_preview_stops_everything(self, config, account, now):
        payload = self._payload(config, (111, "https://example.com/new"))
        client, criteria = _client(now)
        with pytest.raises(ValueError, match="draft again"):
            keyword_urls.apply_keyword_urls(client, CID, payload)
        assert criteria.operations is None


class TestNewKeywords:
    def test_draft_keywords_takes_a_page_per_keyword(self, config, account):
        result = write.draft_keywords(config, customer_id=CID, ad_group_id=GROUP, keywords=[
            {"text": "ads mcp", "match_type": "EXACT", "final_url": " https://example.com/a "},
            {"text": "ads ai", "match_type": "EXACT", "final_url": ""},
        ])
        assert result["changes"]["keywords"] == [
            {"text": "ads mcp", "match_type": "EXACT", "final_url": "https://example.com/a"},
            {"text": "ads ai", "match_type": "EXACT"},
        ]

    def test_draft_keywords_refuses_a_page_that_does_not_answer(self, config, account):
        result = write.draft_keywords(config, customer_id=CID, ad_group_id=GROUP, keywords=[
            {"text": "ads mcp", "match_type": "EXACT", "final_url": "https://example.com/missing"},
        ])
        assert "HTTP 404" in result["details"][0]

    def test_keywords_without_a_page_need_no_extra_read(self, config, account):
        write.draft_keywords(config, customer_id=CID, ad_group_id=GROUP,
                             keywords=[{"text": "ads mcp", "match_type": "EXACT"}])
        assert account.queries == []

    def test_every_way_to_create_keywords_sends_the_page(self):
        keywords = [{"text": "ads mcp", "match_type": "EXACT", "final_url": "https://example.com/a"},
                    {"text": "ads ai", "match_type": "PHRASE"}]
        criteria = _Criteria()
        criteria.mutate_ad_group_criteria = lambda customer_id, operations: (
            setattr(criteria, "operations", operations) or SimpleNamespace(results=[]))
        google = _FakeGoogleAdsService(responses=[])
        client = _FakeClient({
            "AdGroupCriterionService": criteria, "GoogleAdsService": google,
            "AdGroupService": _FakePathService("adGroups"), "CampaignService": _FakePathService("campaigns"),
            "CampaignBudgetService": _FakePathService("campaignBudgets"),
            "GeoTargetConstantService": _FakePathService("geoTargetConstants"),
        })
        write._apply_add_keywords(client, CID, {"ad_group_id": GROUP, "keywords": keywords})
        assert [list(o.create.final_urls) for o in criteria.operations] == [["https://example.com/a"], []]

        def sent():
            created = [o.ad_group_criterion_operation.create for o in google.operations]
            return [(c.keyword.text, list(c.final_urls)) for c in created if c.keyword.text]

        expected = [("ads mcp", ["https://example.com/a"]), ("ads ai", [])]
        for apply, changes in (
            (write._apply_create_ad_group, {"ad_group_name": "New", "campaign_id": "42", "keywords": keywords}),
            (write._apply_create_campaign, {
                "campaign_name": "New", "daily_budget": 5, "bidding_strategy": "MAXIMIZE_CONVERSIONS",
                "channel_type": "SEARCH", "geo_target_ids": ["2276"], "keywords": keywords}),
        ):
            google.operations = None
            try:
                apply(client, CID, changes)
            except (IndexError, AttributeError):
                pass  # the fake answers with no resource names
            assert sent() == expected


class TestReports:
    def test_keyword_bids_name_the_page_only_where_there_is_one(self, config, account):
        account.keywords = [{**row, "ad_group_criterion.cpc_bid_micros": 0,
                             "campaign.bidding_strategy_type": "MANUAL_CPC"} for row in account.keywords[:2]]
        keywords = bids.get_keyword_bids(config, customer_id=CID, ad_group_id=GROUP)["keywords"]
        assert keywords[0]["final_url"] == "https://example.com/old"
        assert "final_url" not in keywords[1]

    @pytest.mark.parametrize("compact", [True, False])
    def test_keyword_performance_does_the_same(self, config, account, monkeypatch, compact):
        monkeypatch.setattr("adloop.ads.currency.get_currency_code", lambda *_a: "EUR")
        account.keywords = [{**row, "metrics.cost_micros": 1_000_000, "metrics.clicks": 1, "metrics.impressions": 1,
                             "metrics.conversions": 0} for row in account.keywords[:2]]
        result = read.get_keyword_performance(config, customer_id=CID, compact=compact)
        text = str(result)
        assert text.count("https://example.com/old") >= 1
        assert "final_urls': []" not in text and "final_url': ''" not in text
