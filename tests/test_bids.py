"""Keyword bids and bid adjustments in Google Ads (ads/bids.py)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from adloop.ads import bids, write
from adloop.ads.validate_only import ValidateOnlyClient
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from tests.test_ads_write import _FakeClient

CID = "1234567890"
CAMPAIGN = "24455194972"
AD_GROUP = "200364807525"


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(
        ads=AdsConfig(customer_id=CID),
        safety=SafetyConfig(log_file=str(tmp_path / "audit.log")),
    )


@pytest.fixture(autouse=True)
def _currency(monkeypatch):
    monkeypatch.setattr("adloop.ads.currency.get_currency_code", lambda *_a: "EUR")


def _plan(preview: dict):
    return preview_store.get_plan(preview["plan_id"])


# ---------------------------------------------------------------------------
# Keyword bids
# ---------------------------------------------------------------------------


def _keyword_row(criterion, text, *, own=0, effective=1_000_000, ad_group_bid=1_000_000,
                 strategy="MANUAL_CPC", status="ENABLED", ad_group=AD_GROUP):
    return {
        "ad_group_criterion.criterion_id": criterion,
        "ad_group_criterion.keyword.text": text,
        "ad_group_criterion.keyword.match_type": "PHRASE",
        "ad_group_criterion.status": status,
        "ad_group_criterion.cpc_bid_micros": own,
        "ad_group_criterion.effective_cpc_bid_micros": effective,
        "ad_group_criterion.effective_cpc_bid_source": "AD_GROUP_CRITERION" if own else "AD_GROUP",
        "ad_group.id": int(ad_group),
        "ad_group.name": "Google Ads MCP",
        "ad_group.status": "ENABLED",
        "ad_group.cpc_bid_micros": ad_group_bid,
        "campaign.id": int(CAMPAIGN),
        "campaign.name": "Search | DACH",
        "campaign.status": "ENABLED",
        "campaign.bidding_strategy_type": strategy,
    }


@pytest.fixture
def keywords(monkeypatch):
    rows = [
        _keyword_row(111, "google ads mcp", own=2_000_000, effective=2_000_000),
        _keyword_row(222, "ga4 mcp"),
        _keyword_row(333, "ads chatgpt", status="PAUSED"),
    ]
    queries: list[str] = []

    def execute_query(_config, _cid, query):
        queries.append(query)
        return list(rows)

    monkeypatch.setattr("adloop.ads.gaql.execute_query", execute_query)
    return SimpleNamespace(rows=rows, queries=queries)


class TestReadKeywordBids:
    def test_each_keyword_carries_its_id_and_the_bid_that_applies(self, config, keywords):
        result = bids.get_keyword_bids(config, customer_id=CID, ad_group_id=AD_GROUP)

        own, inherited, _ = result["keywords"]
        assert own["keyword_id"] == f"{AD_GROUP}~111"
        assert (own["max_cpc"], own["effective_max_cpc"], own["bid_source"]) == (2.0, 2.0, "keyword")
        assert (inherited["max_cpc"], inherited["effective_max_cpc"], inherited["bid_source"]) == (
            None, 1.0, "ad_group",
        )
        assert inherited["ad_group_max_cpc"] == 1.0
        assert result["currency"] == "EUR"
        assert result["keyword_bids_apply"] is True
        assert "1 of 3 keyword(s) have a bid of their own" in result["insights"][0]
        (query,) = keywords.queries
        assert f"ad_group.id = {AD_GROUP}" in query
        assert "ad_group_criterion.negative = FALSE" in query
        assert "ad_group_criterion.status != 'REMOVED'" in query

    def test_an_automated_strategy_is_named_as_ignoring_keyword_bids(self, config, keywords):
        for row in keywords.rows:
            row["campaign.bidding_strategy_type"] = "TARGET_SPEND"

        result = bids.get_keyword_bids(config, customer_id=CID, campaign_id=CAMPAIGN)

        assert result["keyword_bids_apply"] is False
        assert "Maximize clicks" in result["insights"][0]
        assert "update_campaign(max_cpc=...)" in result["insights"][0]
        assert f"campaign.id = {CAMPAIGN}" in keywords.queries[0]

    @pytest.mark.parametrize("kwargs", [{}, {"ad_group_id": "1", "campaign_id": "2"}, {"ad_group_id": "abc"}])
    def test_exactly_one_numeric_target(self, config, keywords, kwargs):
        assert "error" in bids.get_keyword_bids(config, customer_id=CID, **kwargs)
        assert keywords.queries == []


class TestDraftKeywordBids:
    def test_preview_shows_the_bid_that_applies_now_and_the_new_one(self, config, keywords):
        preview = bids.update_keyword_bids(config, customer_id=CID, bids=[
            {"keyword_id": f"{AD_GROUP}~111", "max_cpc": 2.5},
            {"keyword_id": f"{AD_GROUP}~222", "max_cpc": 1.4},
        ])

        assert preview["operation"] == "update_keyword_bids"
        assert preview["requires_double_confirm"] is False
        first, second = preview["changes"]["keywords"]
        assert (first["keyword"], first["current_max_cpc"], first["max_cpc"]) == ("google ads mcp", 2.0, 2.5)
        assert "note" not in first
        assert second["current_max_cpc"] == 1.0 and second["max_cpc"] == 1.4
        assert "First bid of its own" in second["note"]
        assert preview["changes"]["count"] == 2
        assert preview["changes"]["currency"] == "EUR"
        # The micros and the values to re-check stay out of the preview.
        assert "bids" not in preview["changes"]
        assert _plan(preview).apply_only_payload == {"bids": [
            {"keyword_id": f"{AD_GROUP}~111", "cpc_bid_micros": 2_500_000, "expected_cpc_bid_micros": 2_000_000},
            {"keyword_id": f"{AD_GROUP}~222", "cpc_bid_micros": 1_400_000, "expected_cpc_bid_micros": 0},
        ]}

    def test_amounts_become_whole_micros(self, config, keywords):
        """2.01 * 1_000_000 is 2009999.9999999998 as a float."""
        preview = bids.update_keyword_bids(
            config, customer_id=CID, bids=[{"keyword_id": f"{AD_GROUP}~111", "max_cpc": 2.01}])

        assert _plan(preview).apply_only_payload["bids"][0]["cpc_bid_micros"] == 2_010_000

    @pytest.mark.parametrize("amount", [0, None])
    def test_no_amount_removes_the_keywords_own_bid(self, config, keywords, amount):
        preview = bids.update_keyword_bids(
            config, customer_id=CID, bids=[{"keyword_id": f"{AD_GROUP}~111", "max_cpc": amount}])

        (row,) = preview["changes"]["keywords"]
        assert (row["current_max_cpc"], row["max_cpc"]) == (2.0, 1.0)
        assert "the ad group's bid applies" in row["note"]
        assert _plan(preview).apply_only_payload["bids"][0]["cpc_bid_micros"] is None

    def test_a_raise_above_the_cap_is_refused(self, config, keywords):
        result = bids.update_keyword_bids(
            config, customer_id=CID, bids=[{"keyword_id": f"{AD_GROUP}~222", "max_cpc": 2.5}])

        assert result["error"] == "Validation failed"
        assert "Bid increase 150% exceeds maximum 100%" in result["details"][0]
        assert "ga4 mcp" in result["details"][0]

    def test_the_cap_counts_from_the_ad_group_bid_when_the_own_bid_goes(self, config, keywords):
        keywords.rows[0].update({
            "ad_group_criterion.cpc_bid_micros": 300_000,
            "ad_group_criterion.effective_cpc_bid_micros": 300_000,
        })

        result = bids.update_keyword_bids(
            config, customer_id=CID, bids=[{"keyword_id": f"{AD_GROUP}~111", "max_cpc": None}])

        assert "exceeds maximum" in result["details"][0]

    @pytest.mark.parametrize("strategy, fragment", [
        ("TARGET_SPEND", "update_campaign(max_cpc=...)"),
        ("MAXIMIZE_CONVERSIONS", "MAXIMIZE_CONVERSIONS sets the bids itself"),
    ])
    def test_automated_bidding_is_refused_with_the_real_lever(self, config, keywords, strategy, fragment):
        for row in keywords.rows:
            row["campaign.bidding_strategy_type"] = strategy

        result = bids.update_keyword_bids(
            config, customer_id=CID, bids=[{"keyword_id": f"{AD_GROUP}~111", "max_cpc": 2.2}])

        assert result["error"] == "Validation failed"
        assert fragment in result["details"][0] and "No change made" in result["details"][0]

    def test_the_same_bid_is_no_change(self, config, keywords):
        result = bids.update_keyword_bids(
            config, customer_id=CID, bids=[{"keyword_id": f"{AD_GROUP}~111", "max_cpc": 2.0}])

        assert result["status"] == "NO_CHANGE"
        assert preview_store.get_plan_store()._plans == {}

    def test_an_unknown_keyword_is_named(self, config, keywords):
        result = bids.update_keyword_bids(
            config, customer_id=CID, bids=[{"keyword_id": f"{AD_GROUP}~999", "max_cpc": 1.2}])

        assert f"Keyword {AD_GROUP}~999 was not found" in result["details"][0]

    @pytest.mark.parametrize("given, fragment", [
        (None, "at least one"),
        ([{"keyword_id": "111", "max_cpc": 1}], "<ad group id>~<keyword id>"),
        ([{"keyword_id": f"{AD_GROUP}~111", "max_cpc": -1}], "0 or more"),
        ([{"keyword_id": f"{AD_GROUP}~111", "max_cpc": "2"}], "0 or more"),
        ([{"keyword_id": f"{AD_GROUP}~111", "max_cpc": 1}] * 2, "listed twice"),
        ([{"keyword_id": f"{AD_GROUP}~{i}", "max_cpc": 1} for i in range(101)], "At most 100"),
    ])
    def test_bad_input_is_refused_before_any_read(self, config, keywords, given, fragment):
        result = bids.update_keyword_bids(config, customer_id=CID, bids=given)

        assert fragment in result["details"][0]
        assert keywords.queries == []

    def test_a_blocked_operation_is_refused(self, keywords, tmp_path):
        config = AdLoopConfig(
            ads=AdsConfig(customer_id=CID),
            safety=SafetyConfig(log_file=str(tmp_path / "a.log"), blocked_operations=["update_keyword_bids"]),
        )

        result = bids.update_keyword_bids(
            config, customer_id=CID, bids=[{"keyword_id": f"{AD_GROUP}~111", "max_cpc": 2.2}])

        assert "blocked" in result["error"]


class _Search:
    """GoogleAdsService with canned rows."""

    def __init__(self, rows=None, by_query=None):
        self.rows, self.by_query, self.queries = rows or [], by_query or {}, []

    def search(self, customer_id, query):
        self.queries.append(query)
        for fragment, rows in self.by_query.items():
            if fragment in query:
                return list(rows)
        return list(self.rows)


class _Mutate:
    """A mutate service that records requests, called either way."""

    def __init__(self, method):
        self.requests = []
        setattr(self, method, self._call)

    def _call(self, request=None, customer_id=None, operations=None):
        if request is None:
            request = SimpleNamespace(customer_id=customer_id, operations=list(operations), validate_only=False)
        self.requests.append(request)
        return SimpleNamespace(
            results=[SimpleNamespace(resource_name=op.update.resource_name) for op in request.operations])


def _bid_row(criterion, micros, ad_group=AD_GROUP):
    return SimpleNamespace(
        ad_group=SimpleNamespace(id=int(ad_group)),
        ad_group_criterion=SimpleNamespace(criterion_id=criterion, cpc_bid_micros=micros),
    )


def _bid_changes():
    return {"bids": [
        {"keyword_id": f"{AD_GROUP}~111", "cpc_bid_micros": 2_500_000, "expected_cpc_bid_micros": 2_000_000},
        {"keyword_id": f"{AD_GROUP}~222", "cpc_bid_micros": None, "expected_cpc_bid_micros": 900_000},
    ]}


def _bid_client(rows=None):
    search = _Search(rows if rows is not None else [_bid_row(111, 2_000_000), _bid_row(222, 900_000)])
    mutate = _Mutate("mutate_ad_group_criteria")
    return _FakeClient({"GoogleAdsService": search, "AdGroupCriterionService": mutate}), search, mutate


class TestApplyKeywordBids:
    def test_one_request_under_a_bid_mask(self):
        client, _, mutate = _bid_client()

        result = bids.apply_keyword_bids(client, CID, _bid_changes())

        (request,) = mutate.requests
        set_bid, cleared = request.operations
        assert set_bid.update.resource_name == f"customers/{CID}/adGroupCriteria/{AD_GROUP}~111"
        assert set_bid.update.cpc_bid_micros == 2_500_000
        assert list(set_bid.update_mask.paths) == ["cpc_bid_micros"]
        # In the mask but without a value: Google clears the keyword's own bid.
        assert list(cleared.update_mask.paths) == ["cpc_bid_micros"]
        assert not cleared.update._pb.HasField("cpc_bid_micros")
        assert result["updated_count"] == 2

    def test_a_bid_changed_since_the_preview_stops_the_apply(self):
        client, _, mutate = _bid_client([_bid_row(111, 2_200_000), _bid_row(222, 900_000)])

        with pytest.raises(ValueError, match=f"{AD_GROUP}~111"):
            bids.apply_keyword_bids(client, CID, _bid_changes())

        assert mutate.requests == []

    def test_a_keyword_that_is_gone_stops_the_apply(self):
        client, _, mutate = _bid_client([_bid_row(111, 2_000_000)])

        with pytest.raises(ValueError, match="draft again"):
            bids.apply_keyword_bids(client, CID, _bid_changes())

        assert mutate.requests == []

    def test_the_dry_run_reads_for_real_and_validates_only(self):
        inner, search, mutate = _bid_client()
        client = ValidateOnlyClient(inner)

        bids.apply_keyword_bids(client, CID, _bid_changes())

        assert len(search.queries) == 1
        assert mutate.requests[0].validate_only is True
        assert client.validated_calls == 1

    def test_the_operation_is_dispatched(self):
        client, _, _ = _bid_client()
        plan = SimpleNamespace(operation="update_keyword_bids", apply_payload=_bid_changes)

        assert write._dispatch_ads_plan(client, CID, plan)["updated_count"] == 2


# ---------------------------------------------------------------------------
# Bid adjustments
# ---------------------------------------------------------------------------


def _state(strategy="MANUAL_CPC", *, target_cpa=False, mobile=None, desktop=None, tablet=None,
           germany=None, schedule=True, status="ENABLED"):
    criteria = [
        {"criterion_id": "30000", "kind": "device", "target": "DESKTOP", "bid_modifier": desktop},
        {"criterion_id": "30001", "kind": "device", "target": "MOBILE", "bid_modifier": mobile},
        {"criterion_id": "30002", "kind": "device", "target": "TABLET", "bid_modifier": tablet},
        {"criterion_id": "2276", "kind": "location", "target": "2276", "bid_modifier": germany},
        {"criterion_id": "2040", "kind": "location", "target": "2040", "bid_modifier": None},
    ]
    if schedule:
        criteria.append({"criterion_id": "555", "kind": "schedule", "target": "555",
                         "bid_modifier": 1.2, "window": "Saturday 00:00-24:00"})
    return {
        "campaign_id": CAMPAIGN, "campaign_name": "Search | DACH", "status": status,
        "bidding_strategy": strategy, "has_target_cpa": target_cpa or strategy == "TARGET_CPA",
        "criteria": criteria,
    }


@pytest.fixture
def campaign(monkeypatch):
    holder = SimpleNamespace(state=_state())
    monkeypatch.setattr(bids, "_state", lambda *_a: holder.state)
    monkeypatch.setattr(bids, "_location_names", lambda *_a: {"2276": "Germany", "2040": "Austria"})
    return holder


def _draft(config, *adjustments):
    return bids.draft_bid_adjustments(
        config, customer_id=CID, campaign_id=CAMPAIGN, adjustments=list(adjustments))


class TestReadBidAdjustments:
    def test_modifiers_read_as_percentages(self, config, campaign):
        campaign.state = _state(mobile=0.8, tablet=0.0, germany=1.15)

        result = bids.get_bid_adjustments(config, customer_id=CID, campaign_id=CAMPAIGN)

        assert result["device"] == [
            {"device": "DESKTOP", "adjustment_pct": 0.0},
            {"device": "MOBILE", "adjustment_pct": -20.0},
            {"device": "TABLET", "adjustment_pct": -100.0},
        ]
        assert result["locations"][0] == {"geo_target_id": "2276", "name": "Germany", "adjustment_pct": 15.0}
        assert result["schedule"] == [
            {"schedule_id": "555", "window": "Saturday 00:00-24:00", "adjustment_pct": 20.0}]
        assert result["adjustments_used"] == {"device": "used", "location": "used", "schedule": "used"}
        assert "No ads on: TABLET (-100%)." in result["insights"]

    @pytest.mark.parametrize("strategy, target_cpa, device, location", [
        ("TARGET_SPEND", False, "used", "used"),
        ("TARGET_CPA", False, "changes the CPA target on that device, not the bid",
         "not used by this bidding strategy"),
        ("MAXIMIZE_CONVERSIONS", True, "changes the CPA target on that device, not the bid",
         "not used by this bidding strategy"),
        ("MAXIMIZE_CONVERSIONS", False, "only -100% (no ads on that device) is used",
         "not used by this bidding strategy"),
        ("TARGET_ROAS", False, "only -100% (no ads on that device) is used",
         "not used by this bidding strategy"),
        ("TARGET_IMPRESSION_SHARE", False, "only -100% (no ads on that device) is used",
         "not used by this bidding strategy"),
    ])
    def test_what_google_does_with_adjustments_per_strategy(
        self, config, campaign, strategy, target_cpa, device, location,
    ):
        """Google's table: https://support.google.com/google-ads/answer/2732132"""
        campaign.state = _state(strategy, target_cpa=target_cpa)

        used = bids.get_bid_adjustments(config, customer_id=CID, campaign_id=CAMPAIGN)["adjustments_used"]

        assert (used["device"], used["location"], used["schedule"]) == (device, location, location)

    def test_adjustments_the_strategy_ignores_are_pointed_out(self, config, campaign):
        campaign.state = _state("TARGET_ROAS", germany=1.3)

        insights = bids.get_bid_adjustments(config, customer_id=CID, campaign_id=CAMPAIGN)["insights"]

        assert any("location and schedule adjustments set that this strategy does not use" in i
                   for i in insights)

    def test_an_unknown_campaign(self, config, campaign):
        campaign.state = None

        assert "was not found" in bids.get_bid_adjustments(
            config, customer_id=CID, campaign_id=CAMPAIGN)["error"]


class TestDraftBidAdjustments:
    def test_preview_names_each_target_with_old_and_new(self, config, campaign):
        preview = _draft(
            config,
            {"device": "mobile", "adjustment_pct": -20},
            {"geo_target_id": "2276", "adjustment_pct": 15},
            {"schedule_id": f"{CAMPAIGN}~555", "adjustment_pct": 0},
        )

        assert preview["operation"] == "update_bid_adjustments"
        assert preview["requires_double_confirm"] is False
        assert preview["changes"]["campaign_name"] == "Search | DACH"
        assert preview["changes"]["adjustments"] == [
            {"what": "device", "name": "Mobile", "current_adjustment": "no adjustment", "adjustment": "-20%"},
            {"what": "location", "name": "Germany", "current_adjustment": "no adjustment", "adjustment": "+15%"},
            {"what": "schedule", "name": "Saturday 00:00-24:00", "current_adjustment": "+20%",
             "adjustment": "no adjustment"},
        ]
        assert _plan(preview).apply_only_payload == {"modifiers": [
            {"criterion_id": "30001", "bid_modifier": 0.8, "expected_bid_modifier": None,
             "name": "Mobile", "kind": "device"},
            {"criterion_id": "2276", "bid_modifier": 1.15, "expected_bid_modifier": None,
             "name": "Germany", "kind": "location"},
            {"criterion_id": "555", "bid_modifier": 1.0, "expected_bid_modifier": 1.2,
             "name": "Saturday 00:00-24:00", "kind": "schedule"},
        ]}

    def test_a_device_without_ads_needs_a_double_confirmation(self, config, campaign):
        preview = _draft(config, {"device": "TABLET", "adjustment_pct": -100})

        assert preview["requires_double_confirm"] is True
        assert preview["changes"]["adjustments"][0]["adjustment"] == "-100% (no ads)"
        assert any("stops every ad of this campaign on that device" in w for w in preview["warnings"])
        assert _plan(preview).apply_only_payload["modifiers"][0]["bid_modifier"] == 0.0

    def test_switching_every_device_off_is_refused(self, config, campaign):
        campaign.state = _state(mobile=0.0, tablet=0.0)

        result = _draft(config, {"device": "DESKTOP", "adjustment_pct": -100})

        assert "every device to -100%" in result["details"][0]

    def test_a_device_that_was_off_gets_ads_again(self, config, campaign):
        campaign.state = _state(tablet=0.0)

        preview = _draft(config, {"device": "TABLET", "adjustment_pct": 0})

        assert preview["requires_double_confirm"] is False
        assert any("gets ads again" in w for w in preview["warnings"])
        assert _plan(preview).apply_only_payload["modifiers"][0] == {
            "criterion_id": "30002", "bid_modifier": 1.0, "expected_bid_modifier": 0.0,
            "name": "Tablet", "kind": "device",
        }

    def test_a_raise_above_the_cap_in_one_step_is_refused(self, config, campaign):
        result = _draft(config, {"device": "MOBILE", "adjustment_pct": 150})

        assert "Bid increase 150% exceeds maximum 100%" in result["details"][0]
        assert "Mobile" in result["details"][0]

    def test_the_cap_counts_from_the_current_adjustment(self, config, campaign):
        campaign.state = _state(mobile=0.5)

        assert "exceeds maximum" in _draft(config, {"device": "MOBILE", "adjustment_pct": 20})["details"][0]
        assert _draft(config, {"device": "MOBILE", "adjustment_pct": -10})["status"] == "PENDING_CONFIRMATION"

    @pytest.mark.parametrize("strategy", ["TARGET_ROAS", "MAXIMIZE_CONVERSIONS", "MAXIMIZE_CONVERSION_VALUE"])
    def test_smart_bidding_takes_only_a_device_opt_out(self, config, campaign, strategy):
        campaign.state = _state(strategy)

        refused = _draft(config, {"device": "MOBILE", "adjustment_pct": -20})
        location = _draft(config, {"geo_target_id": "2276", "adjustment_pct": 15})
        opt_out = _draft(config, {"device": "MOBILE", "adjustment_pct": -100})

        assert "The only device adjustment Google uses with it is -100" in refused["details"][0]
        assert "does not use location adjustments" in location["details"][0]
        assert opt_out["status"] == "PENDING_CONFIRMATION"

    def test_an_adjustment_the_strategy_ignores_can_still_be_taken_off(self, config, campaign):
        campaign.state = _state("TARGET_ROAS", germany=1.3)

        preview = _draft(config, {"geo_target_id": "2276", "adjustment_pct": 0})

        assert preview["changes"]["adjustments"][0]["adjustment"] == "no adjustment"

    def test_under_a_target_cpa_a_device_adjustment_moves_the_target(self, config, campaign):
        campaign.state = _state("MAXIMIZE_CONVERSIONS", target_cpa=True)

        preview = _draft(config, {"device": "MOBILE", "adjustment_pct": 40})
        location = _draft(config, {"geo_target_id": "2276", "adjustment_pct": 15})

        assert any("changes the CPA target on that device, not the bid" in w for w in preview["warnings"])
        assert "does not use location adjustments" in location["details"][0]

    def test_the_same_adjustment_is_no_change(self, config, campaign):
        campaign.state = _state(mobile=0.8)

        assert _draft(config, {"device": "MOBILE", "adjustment_pct": -20})["status"] == "NO_CHANGE"

    @pytest.mark.parametrize("item, fragment", [
        ({"geo_target_id": "1004234", "adjustment_pct": 10}, "not one of the campaign's targeted locations"),
        ({"schedule_id": "777", "adjustment_pct": 10}, "Schedule window 777 was not found"),
        ({"device": "CONNECTED_TV", "adjustment_pct": 10}, "no CONNECTED_TV device setting"),
    ])
    def test_a_target_the_campaign_does_not_have(self, config, campaign, item, fragment):
        assert fragment in _draft(config, item)["details"][0]

    @pytest.mark.parametrize("item, fragment", [
        ({"device": "MOBILE", "adjustment_pct": -95}, "-100 (no ads on that device) or between -90 and 900"),
        ({"device": "MOBILE", "adjustment_pct": 901}, "between -90 and 900"),
        ({"device": "WATCH", "adjustment_pct": 5}, "device must be one of"),
        ({"geo_target_id": "2276", "adjustment_pct": -100}, "must be between -90 and 900"),
        ({"schedule_id": "555", "adjustment_pct": 1000}, "must be between -90 and 900"),
        ({"geo_target_id": "Germany", "adjustment_pct": 5}, "must be numeric"),
        ({"device": "MOBILE", "geo_target_id": "2276", "adjustment_pct": 5}, "exactly one of"),
        ({"adjustment_pct": 5}, "exactly one of"),
        ({"device": "MOBILE"}, "adjustment_pct must be a number"),
        ({"device": "MOBILE", "adjustment_pct": "20"}, "adjustment_pct must be a number"),
    ])
    def test_bad_input_is_refused(self, config, campaign, item, fragment):
        result = _draft(config, item)

        assert result["error"] == "Validation failed"
        assert fragment in result["details"][0]

    def test_the_same_target_twice_is_refused(self, config, campaign):
        result = _draft(config, {"device": "MOBILE", "adjustment_pct": 5},
                        {"device": "mobile", "adjustment_pct": 10})

        assert "listed twice" in result["details"][0]

    def test_a_paused_campaign_is_said(self, config, campaign):
        campaign.state = _state(status="PAUSED")

        preview = _draft(config, {"device": "MOBILE", "adjustment_pct": -20})

        assert any("The campaign is PAUSED" in w for w in preview["warnings"])


def _criterion_row(client, criterion_id, kind, *, modifier=None, device=None, geo=None, negative=False,
                   day=None):
    row = client.get_type("GoogleAdsRow")
    criterion = row.campaign_criterion
    criterion.criterion_id = criterion_id
    criterion.type_ = getattr(client.enums.CriterionTypeEnum, kind)
    criterion.negative = negative
    if modifier is not None:
        criterion.bid_modifier = modifier
    if device:
        criterion.device.type_ = getattr(client.enums.DeviceEnum, device)
    if geo:
        criterion.location.geo_target_constant = f"geoTargetConstants/{geo}"
    if day:
        criterion.ad_schedule.day_of_week = getattr(client.enums.DayOfWeekEnum, day)
        criterion.ad_schedule.start_hour = 9
        criterion.ad_schedule.end_hour = 17
        criterion.ad_schedule.start_minute = client.enums.MinuteOfHourEnum.ZERO
        criterion.ad_schedule.end_minute = client.enums.MinuteOfHourEnum.THIRTY
    return row


def _campaign_row(client, strategy="TARGET_SPEND", target_cpa=0):
    row = client.get_type("GoogleAdsRow")
    row.campaign.id = int(CAMPAIGN)
    row.campaign.name = "Search | DACH"
    row.campaign.status = client.enums.CampaignStatusEnum.ENABLED
    row.campaign.bidding_strategy_type = getattr(client.enums.BiddingStrategyTypeEnum, strategy)
    if target_cpa:
        row.campaign.maximize_conversions.target_cpa_micros = target_cpa
    return row


def _adjustment_client(criteria=None, **campaign):
    base = _FakeClient({})
    rows = criteria(base) if criteria else [
        _criterion_row(base, 30000, "DEVICE", device="DESKTOP"),
        _criterion_row(base, 30001, "DEVICE", device="MOBILE"),
        _criterion_row(base, 30002, "DEVICE", device="TABLET", modifier=0.0),
        _criterion_row(base, 2276, "LOCATION", geo="2276", modifier=1.15),
        _criterion_row(base, 2040, "LOCATION", geo="2040", negative=True),
        _criterion_row(base, 555, "AD_SCHEDULE", day="SATURDAY", modifier=1.2),
    ]
    search = _Search(by_query={"FROM campaign_criterion": rows, "FROM campaign ": [_campaign_row(base, **campaign)]})
    mutate = _Mutate("mutate_campaign_criteria")
    client = _FakeClient({"GoogleAdsService": search, "CampaignCriterionService": mutate})
    return client, search, mutate


class TestCampaignState:
    def test_an_unset_modifier_is_told_from_a_device_at_zero(self):
        """Both read as 0.0 without the presence check; one means "no
        adjustment", the other "no ads on that device"."""
        client, _, _ = _adjustment_client()

        state = bids._campaign_state(client, CID, CAMPAIGN)

        by_id = {c["criterion_id"]: c for c in state["criteria"]}
        assert by_id["30001"] == {
            "criterion_id": "30001", "bid_modifier": None, "kind": "device", "target": "MOBILE"}
        assert by_id["30002"]["bid_modifier"] == 0.0
        assert by_id["2276"] == {
            "criterion_id": "2276", "bid_modifier": pytest.approx(1.15), "kind": "location", "target": "2276"}
        assert by_id["555"]["window"] == "Saturday 09:00-17:30"
        # An excluded location has no bid to adjust.
        assert "2040" not in by_id
        assert state["bidding_strategy"] == "TARGET_SPEND"
        assert state["has_target_cpa"] is False

    def test_maximize_conversions_with_a_target_counts_as_target_cpa(self):
        client, _, _ = _adjustment_client(strategy="MAXIMIZE_CONVERSIONS", target_cpa=20_000_000)

        assert bids._campaign_state(client, CID, CAMPAIGN)["has_target_cpa"] is True

    def test_a_campaign_that_is_not_there(self):
        search = _Search()
        client = _FakeClient({"GoogleAdsService": search})

        assert bids._campaign_state(client, CID, CAMPAIGN) is None


def _modifier_changes():
    return {"campaign_id": CAMPAIGN, "modifiers": [
        {"criterion_id": "30001", "bid_modifier": 0.8, "expected_bid_modifier": None, "name": "Mobile",
         "kind": "device"},
        {"criterion_id": "2276", "bid_modifier": 1.0, "expected_bid_modifier": 1.15, "name": "Germany",
         "kind": "location"},
    ]}


class TestApplyBidAdjustments:
    def test_one_request_under_a_modifier_mask(self):
        client, _, mutate = _adjustment_client()

        result = bids.apply_bid_adjustments(client, CID, _modifier_changes())

        (request,) = mutate.requests
        device, location = request.operations
        assert device.update.resource_name == f"customers/{CID}/campaignCriteria/{CAMPAIGN}~30001"
        assert device.update.bid_modifier == pytest.approx(0.8)
        assert list(device.update_mask.paths) == ["bid_modifier"]
        assert location.update.resource_name == f"customers/{CID}/campaignCriteria/{CAMPAIGN}~2276"
        assert location.update.bid_modifier == pytest.approx(1.0)
        assert result["updated_count"] == 2

    def test_an_adjustment_changed_since_the_preview_stops_the_apply(self):
        client, _, mutate = _adjustment_client()
        changes = _modifier_changes()
        changes["modifiers"][0]["expected_bid_modifier"] = 0.9

        with pytest.raises(ValueError, match="Mobile"):
            bids.apply_bid_adjustments(client, CID, changes)

        assert mutate.requests == []

    def test_a_device_at_zero_must_not_pass_for_unset(self):
        client, _, mutate = _adjustment_client()
        changes = {"campaign_id": CAMPAIGN, "modifiers": [
            {"criterion_id": "30002", "bid_modifier": 1.0, "expected_bid_modifier": None, "name": "Tablet",
             "kind": "device"}]}

        with pytest.raises(ValueError, match="Tablet"):
            bids.apply_bid_adjustments(client, CID, changes)

        assert mutate.requests == []

    def test_the_dry_run_validates_only(self):
        inner, _, mutate = _adjustment_client()
        client = ValidateOnlyClient(inner)

        bids.apply_bid_adjustments(client, CID, _modifier_changes())

        assert mutate.requests[0].validate_only is True
        assert client.validated_calls == 1

    def test_the_operation_is_dispatched(self):
        client, _, _ = _adjustment_client()
        plan = SimpleNamespace(operation="update_bid_adjustments", apply_payload=_modifier_changes)

        assert write._dispatch_ads_plan(client, CID, plan)["updated_count"] == 2


class TestRoundTrip:
    def test_draft_then_dry_run_through_confirm_and_apply(self, config, campaign, monkeypatch):
        client, _, mutate = _adjustment_client()
        monkeypatch.setattr(
            write, "_validate_with_google",
            lambda cfg, plan: write._execute_plan(cfg, plan, validate_only=True),
        )
        monkeypatch.setattr("adloop.ads.client.get_ads_client", lambda _config: client)
        campaign.state = _state("TARGET_SPEND", tablet=0.0, germany=1.15)
        preview = _draft(config, {"device": "MOBILE", "adjustment_pct": -20})

        result = write.confirm_and_apply(config, plan_id=preview["plan_id"], dry_run=True)

        assert result["status"] == "DRY_RUN_SUCCESS"
        (request,) = mutate.requests
        assert request.validate_only is True
        assert request.operations[0].update.bid_modifier == pytest.approx(0.8)


class TestTools:
    @pytest.mark.asyncio
    async def test_annotations_and_documented_parameters(self):
        from adloop.server import mcp

        tools = {t.name: t for t in await mcp.list_tools()}
        for name in ("get_keyword_bids", "get_bid_adjustments"):
            assert tools[name].annotations.read_only_hint is True
        for name in ("update_keyword_bids", "draft_bid_adjustments"):
            assert tools[name].annotations.read_only_hint is False
            assert tools[name].annotations.destructive_hint is False
        assert set(tools["update_keyword_bids"].parameters["properties"]) == {"bids", "customer_id"}
        assert set(tools["draft_bid_adjustments"].parameters["properties"]) == {
            "campaign_id", "adjustments", "customer_id", "ad_group_id"}
        assert set(tools["get_bid_adjustments"].parameters["properties"]) == {
            "campaign_id", "customer_id", "ad_group_id"}

    def test_an_applied_bid_change_suggests_a_note_in_analytics(self):
        from adloop.ga4.suggest import _headline
        from adloop.safety.preview import ChangePlan

        adjustments = ChangePlan(operation="update_bid_adjustments", entity_type="campaign",
                                 changes={"campaign_name": "Search | DACH"})
        keyword_bids = ChangePlan(operation="update_keyword_bids", entity_type="keyword",
                                  changes={"campaign_name": "Search | DACH", "count": 3})

        assert _headline(adjustments) == ("Google Ads", "Search | DACH: bid adjustments changed")
        on_group = ChangePlan(operation="update_ad_group_bid_adjustments", entity_type="ad_group", entity_id="9",
                              changes={"campaign_name": "Search | DACH", "ad_group_name": "Brand"})
        assert _headline(on_group) == ("Google Ads", "Search | DACH / Brand: ad group bid adjustments changed")
        assert _headline(keyword_bids) == ("Google Ads", "Search | DACH: 3 keyword bid(s) changed")
