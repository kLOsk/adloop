"""Shared budgets and portfolio bid strategies in Google Ads (ads/shared.py)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from adloop.ads import shared, write
from adloop.ads.validate_only import ValidateOnlyClient
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from tests.test_ads_write import _FakeClient

CID = "1234567890"


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture(autouse=True)
def _currency(monkeypatch):
    monkeypatch.setattr("adloop.ads.currency.get_currency_code", lambda *_a: "EUR")


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(
        ads=AdsConfig(customer_id=CID),
        safety=SafetyConfig(log_file=str(tmp_path / "audit.log"), max_daily_budget=100),
    )


def _plan(preview: dict):
    return preview_store.get_plan(preview["plan_id"])


def _campaign(campaign_id, name, *, budget, amount, shared_budget=False, budget_name="", status="ENABLED",
              strategy="", bidding="TARGET_SPEND", broad=False):
    return {
        "campaign.id": campaign_id, "campaign.name": name, "campaign.status": status,
        "campaign.advertising_channel_type": "SEARCH", "campaign.bidding_strategy_type": bidding,
        "campaign.campaign_budget": f"customers/{CID}/campaignBudgets/{budget}",
        "campaign.bidding_strategy": f"customers/{CID}/biddingStrategies/{strategy}" if strategy else "",
        "campaign.keyword_match_type": "BROAD" if broad else "UNSPECIFIED",
        "campaign_budget.amount_micros": amount, "campaign_budget.explicitly_shared": shared_budget,
        "campaign_budget.name": budget_name or name,
    }


@pytest.fixture
def account(monkeypatch):
    """Brand and Generic share budget 900 (30 a day) and portfolio 70 (target CPA 20).
    DACH and US have budgets and bidding of their own; US is paused."""
    data = SimpleNamespace(
        budgets=[
            {"campaign_budget.id": 900, "campaign_budget.name": "Search shared",
             "campaign_budget.amount_micros": 30_000_000, "campaign_budget.status": "ENABLED",
             "campaign_budget.explicitly_shared": True, "campaign_budget.delivery_method": "STANDARD"},
            {"campaign_budget.id": 901, "campaign_budget.name": "Spare", "campaign_budget.amount_micros": 5_000_000,
             "campaign_budget.status": "ENABLED", "campaign_budget.explicitly_shared": True,
             "campaign_budget.delivery_method": "STANDARD"},
        ],
        strategies=[
            {"bidding_strategy.id": 70, "bidding_strategy.name": "Leads tCPA",
             "bidding_strategy.type": "MAXIMIZE_CONVERSIONS", "bidding_strategy.status": "ENABLED",
             "bidding_strategy.maximize_conversions.target_cpa_micros": 20_000_000},
            {"bidding_strategy.id": 71, "bidding_strategy.name": "Clicks",
             "bidding_strategy.type": "TARGET_SPEND", "bidding_strategy.status": "ENABLED",
             "bidding_strategy.target_spend.cpc_bid_ceiling_micros": 1_000_000},
            {"bidding_strategy.id": 72, "bidding_strategy.name": "Old tROAS",
             "bidding_strategy.type": "TARGET_ROAS", "bidding_strategy.status": "ENABLED",
             "bidding_strategy.target_roas.target_roas": 4.0},
        ],
        campaigns=[
            _campaign(1, "Brand", budget=900, amount=30_000_000, shared_budget=True, budget_name="Search shared",
                      strategy=70, bidding="MAXIMIZE_CONVERSIONS"),
            _campaign(2, "Generic", budget=900, amount=30_000_000, shared_budget=True,
                      budget_name="Search shared", strategy=70, bidding="MAXIMIZE_CONVERSIONS"),
            _campaign(3, "DACH", budget=910, amount=10_000_000),
            _campaign(4, "US", budget=911, amount=3_000_000, status="PAUSED"),
        ],
        queries=[],
    )

    def execute_query(_config, _cid, query):
        data.queries.append(query)
        if "FROM campaign_budget" in query:
            return list(data.budgets)
        if "FROM bidding_strategy" in query:
            return list(data.strategies)
        if "FROM campaign " in query:
            return list(data.campaigns)
        raise AssertionError(f"unexpected query: {query}")

    monkeypatch.setattr("adloop.ads.gaql.execute_query", execute_query)
    return data


# ---------------------------------------------------------------------------
# Shared budgets
# ---------------------------------------------------------------------------


class TestReadBudgets:
    def test_budgets_with_their_campaigns(self, config, account):
        result = shared.get_shared_budgets(config, customer_id=CID)

        search, spare = result["shared_budgets"]
        assert search == {
            "budget_id": "900", "name": "Search shared", "daily_budget": 30.0,
            "campaigns": [{"id": "1", "name": "Brand", "status": "ENABLED"},
                          {"id": "2", "name": "Generic", "status": "ENABLED"}],
        }
        assert spare["campaigns"] == []
        assert result["currency"] == "EUR"
        assert "No campaign uses: Spare." in result["insights"]
        assert any("30 a day is what 2 campaigns spend together, not each" in i for i in result["insights"])
        assert "campaign_budget.explicitly_shared = TRUE" in account.queries[0]

    def test_no_shared_budget(self, config, account):
        account.budgets.clear()

        result = shared.get_shared_budgets(config, customer_id=CID)

        assert result["total_shared_budgets"] == 0
        assert "draft_shared_budget creates one" in result["insights"][0]


class TestDraftBudget:
    def test_create_with_campaigns_shows_what_they_had(self, config, account):
        preview = shared.draft_shared_budget(
            config, customer_id=CID, name=" Prospecting  pool ", daily_budget=20, campaign_ids=["3", "4", "1"])

        assert preview["operation"] == "create_shared_budget"
        assert preview["requires_double_confirm"] is True
        changes = preview["changes"]
        assert (changes["name"], changes["daily_budget"]) == ("Prospecting pool", 20)
        assert changes["campaigns"] == [
            {"id": "3", "name": "DACH", "status": "ENABLED", "current_daily_budget": 10.0},
            {"id": "4", "name": "US", "status": "PAUSED", "current_daily_budget": 3.0},
            {"id": "1", "name": "Brand", "status": "ENABLED", "current_daily_budget": 30.0,
             "current_budget": "shared budget 'Search shared'"},
        ]
        assert "20 a day becomes the budget of 3 campaign(s) together" in preview["warnings"][0]
        assert "had 13 a day of their own in total" in preview["warnings"][0]
        assert _plan(preview).apply_only_payload == {"campaign_pins": [
            {"id": "3", "expected_budget_id": "910"},
            {"id": "4", "expected_budget_id": "911"},
            {"id": "1", "expected_budget_id": "900"},
        ]}

    def test_create_without_campaigns_needs_one_confirmation(self, config, account):
        preview = shared.draft_shared_budget(config, customer_id=CID, name="New pool", daily_budget=20)

        assert preview["requires_double_confirm"] is False
        assert "campaigns" not in preview["changes"]
        assert "No campaign uses the new budget" in preview["warnings"][0]

    def test_only_paused_campaigns_need_one_confirmation(self, config, account):
        preview = shared.draft_shared_budget(
            config, customer_id=CID, name="New pool", daily_budget=20, campaign_ids=["4"])

        assert preview["requires_double_confirm"] is False

    def test_a_name_that_exists_returns_that_budget(self, config, account):
        result = shared.draft_shared_budget(config, customer_id=CID, name="search SHARED", daily_budget=20)

        assert result["status"] == "NO_CHANGE"
        assert result["shared_budget"]["budget_id"] == "900"

    def test_the_amount_is_capped(self, config, account):
        result = shared.draft_shared_budget(config, customer_id=CID, name="Big", daily_budget=101)

        assert "exceeds maximum 100.00" in result["details"][0]
        assert account.queries == []

    def test_update_amount_of_a_budget_in_use_needs_a_double_confirmation(self, config, account):
        preview = shared.draft_shared_budget(
            config, customer_id=CID, action="update", budget_id="900", daily_budget=40)

        assert preview["operation"] == "update_shared_budget"
        assert preview["requires_double_confirm"] is True
        changes = preview["changes"]
        assert (changes["current_daily_budget"], changes["daily_budget"]) == (30.0, 40)
        assert changes["name"] == "Search shared" and "current_name" not in changes
        assert [c["name"] for c in changes["campaigns"]] == ["Brand", "Generic"]
        assert "daily budget of 2 campaign(s) together: 'Brand', 'Generic'" in preview["warnings"][0]
        assert _plan(preview).apply_only_payload == {
            "expected_amount_micros": 30_000_000, "expected_campaigns": ["1", "2"]}

    def test_a_rename_needs_one_confirmation(self, config, account):
        preview = shared.draft_shared_budget(
            config, customer_id=CID, action="update", budget_id="900", name="Search pool")

        assert preview["requires_double_confirm"] is False
        assert (preview["changes"]["current_name"], preview["changes"]["name"]) == ("Search shared", "Search pool")
        assert "current_daily_budget" not in preview["changes"]

    def test_update_without_a_difference(self, config, account):
        result = shared.draft_shared_budget(
            config, customer_id=CID, action="update", budget_id="900", name="Search shared", daily_budget=30)

        assert result["status"] == "NO_CHANGE"

    def test_a_budget_in_use_cannot_be_removed(self, config, account):
        result = shared.draft_shared_budget(config, customer_id=CID, action="remove", budget_id="900")

        assert "still funds 'Brand', 'Generic'" in result["details"][0]

    def test_remove_an_unused_budget(self, config, account):
        preview = shared.draft_shared_budget(config, customer_id=CID, action="remove", budget_id="901")

        assert preview["operation"] == "remove_shared_budget"
        assert preview["requires_double_confirm"] is True
        assert preview["changes"] == {"budget_id": "901", "name": "Spare", "daily_budget": 5.0}

    @pytest.mark.parametrize("kwargs, fragment", [
        ({"action": "rename"}, "action must be create, update or remove"),
        ({"daily_budget": 10}, "name is required"),
        ({"name": "x"}, "daily_budget is required"),
        ({"name": "x", "daily_budget": -1}, "daily_budget must be an amount"),
        ({"name": "x", "daily_budget": 10, "budget_id": "900"}, "leave it out to create"),
        ({"name": "x", "daily_budget": 10, "campaign_ids": ["abc"]}, "campaign_ids must be numeric"),
        ({"action": "update", "name": "x"}, "budget_id must be numeric for update"),
        ({"action": "update", "budget_id": "900", "campaign_ids": ["3"]}, "draft_shared_budget_assignment moves"),
        ({"action": "remove", "budget_id": "901", "name": "Spare"}, "remove takes only budget_id"),
    ])
    def test_bad_input_is_refused_before_any_read(self, config, account, kwargs, fragment):
        result = shared.draft_shared_budget(config, customer_id=CID, **kwargs)

        assert any(fragment in detail for detail in result["details"])
        assert account.queries == []

    def test_an_own_budget_is_not_a_shared_budget(self, config, account):
        result = shared.draft_shared_budget(
            config, customer_id=CID, action="update", budget_id="910", daily_budget=12)

        assert "Shared budget 910 was not found" in result["error"]

    def test_an_unknown_campaign_is_named(self, config, account):
        result = shared.draft_shared_budget(
            config, customer_id=CID, name="New", daily_budget=10, campaign_ids=["99"])

        assert "Campaign 99 was not found" in result["details"][0]


class TestBudgetAssignment:
    def test_join(self, config, account):
        preview = shared.draft_shared_budget_assignment(
            config, customer_id=CID, budget_id="900", campaign_ids=["3", "1"])

        assert preview["operation"] == "assign_shared_budget"
        assert preview["requires_double_confirm"] is True
        changes = preview["changes"]
        assert changes["budget_name"] == "Search shared" and changes["daily_budget"] == 30.0
        assert changes["campaigns"] == [
            {"id": "3", "name": "DACH", "status": "ENABLED", "current_daily_budget": 10.0}]
        assert [c["name"] for c in changes["already_on_it"]] == ["Brand", "Generic"]
        assert "30 a day becomes the budget of 3 campaign(s) together" in preview["warnings"][0]
        assert "'Brand' is on this budget already; left out." in preview["warnings"]
        assert _plan(preview).apply_only_payload == {
            "campaign_pins": [{"id": "3", "expected_budget_id": "910"}]}

    def test_joining_a_budget_above_the_cap_is_refused(self, config, account):
        """The campaign may spend the whole shared amount, whoever set it."""
        account.budgets[0]["campaign_budget.amount_micros"] = 500_000_000
        refused = shared.draft_shared_budget_assignment(
            config, customer_id=CID, budget_id="900", campaign_ids=["3"])

        assert "Shared budget 'Search shared'" in refused["details"][0]
        assert "exceeds maximum 100.00" in refused["details"][0] and "plan_id" not in refused
        # Leaving it for a budget within the cap stays possible.
        assert "plan_id" in shared.draft_shared_budget_assignment(
            config, customer_id=CID, budget_id="900", campaign_ids=["2"], remove=True, own_daily_budget=12)

    def test_everything_on_it_already(self, config, account):
        result = shared.draft_shared_budget_assignment(
            config, customer_id=CID, budget_id="900", campaign_ids=["1", "2"])

        assert result["status"] == "NO_CHANGE"

    def test_leave_gives_each_campaign_a_budget_of_its_own(self, config, account):
        preview = shared.draft_shared_budget_assignment(
            config, customer_id=CID, budget_id="900", campaign_ids=["2"], remove=True, own_daily_budget=12)

        assert preview["operation"] == "leave_shared_budget"
        assert preview["requires_double_confirm"] is True
        assert preview["changes"]["campaigns"] == [
            {"id": "2", "name": "Generic", "status": "ENABLED", "new_own_daily_budget": 12}]
        assert "'Search shared' keeps 30 a day for 1 campaign(s)." in preview["warnings"][0]
        assert _plan(preview).apply_only_payload == {
            "campaign_pins": [{"id": "2", "expected_budget_id": "900"}], "own_amount_micros": 12_000_000}

    def test_leave_needs_an_amount_within_the_cap(self, config, account):
        missing = shared.draft_shared_budget_assignment(
            config, customer_id=CID, budget_id="900", campaign_ids=["2"], remove=True)
        over = shared.draft_shared_budget_assignment(
            config, customer_id=CID, budget_id="900", campaign_ids=["2"], remove=True, own_daily_budget=500)

        assert "own_daily_budget is required with remove=true" in missing["details"][0]
        assert "exceeds maximum" in over["details"][0]

    def test_leave_a_budget_the_campaign_is_not_on(self, config, account):
        result = shared.draft_shared_budget_assignment(
            config, customer_id=CID, budget_id="900", campaign_ids=["3"], remove=True, own_daily_budget=5)

        assert "Not on shared budget 'Search shared': campaign(s) 3" in result["details"][0]

    @pytest.mark.parametrize("kwargs, fragment", [
        ({"budget_id": "x", "campaign_ids": ["3"]}, "budget_id must be numeric"),
        ({"budget_id": "900", "campaign_ids": []}, "Name at least one campaign"),
        ({"budget_id": "900", "campaign_ids": ["3"], "own_daily_budget": 5}, "belongs to remove=true"),
    ])
    def test_bad_input(self, config, account, kwargs, fragment):
        result = shared.draft_shared_budget_assignment(config, customer_id=CID, **kwargs)

        assert fragment in result["details"][0]
        assert account.queries == []

    def test_an_unknown_budget_points_to_the_tools(self, config, account):
        result = shared.draft_shared_budget_assignment(
            config, customer_id=CID, budget_id="999", campaign_ids=["3"])

        assert "get_shared_budgets lists them; draft_shared_budget creates one" in result["error"]


# ---------------------------------------------------------------------------
# Portfolio bid strategies
# ---------------------------------------------------------------------------


class TestReadStrategies:
    def test_strategies_with_targets_and_campaigns(self, config, account):
        result = shared.get_bid_strategies(config, customer_id=CID)

        clicks, leads, old = result["bid_strategies"]
        assert leads == {
            "strategy_id": "70", "name": "Leads tCPA", "strategy_type": "MAXIMIZE_CONVERSIONS",
            "target_cpa": 20.0,
            "campaigns": [{"id": "1", "name": "Brand", "status": "ENABLED"},
                          {"id": "2", "name": "Generic", "status": "ENABLED"}],
        }
        assert clicks["max_cpc"] == 1.0 and clicks["campaigns"] == []
        assert old["target_roas"] == 4.0
        assert "No campaign uses: Clicks, Old tROAS." in result["insights"]

    def test_no_portfolio(self, config, account):
        account.strategies.clear()

        assert "draft_bid_strategy creates one" in shared.get_bid_strategies(
            config, customer_id=CID)["insights"][0]


class TestDraftStrategy:
    @pytest.mark.parametrize("given, kwargs, resolved, targets", [
        ("MAXIMIZE_CONVERSIONS", {}, "MAXIMIZE_CONVERSIONS", {}),
        ("target_cpa", {"target_cpa": 25}, "MAXIMIZE_CONVERSIONS", {"target_cpa": 25}),
        ("MAXIMIZE_CONVERSION_VALUE", {"target_roas": 3.5}, "MAXIMIZE_CONVERSION_VALUE", {"target_roas": 3.5}),
        ("TARGET_ROAS", {"target_roas": 2}, "MAXIMIZE_CONVERSION_VALUE", {"target_roas": 2}),
        ("TARGET_SPEND", {"max_cpc": 1.5}, "TARGET_SPEND", {"max_cpc": 1.5}),
        ("maximize_clicks", {}, "TARGET_SPEND", {}),
    ])
    def test_create_resolves_the_type_and_keeps_its_target(self, config, account, given, kwargs, resolved, targets):
        preview = shared.draft_bid_strategy(
            config, customer_id=CID, name="New strategy", strategy_type=given, **kwargs)

        assert preview["operation"] == "create_bid_strategy"
        assert preview["requires_double_confirm"] is False
        assert preview["changes"] == {"name": "New strategy", "strategy_type": resolved, **targets}

    def test_create_with_campaigns_says_what_they_bid_with_now(self, config, account):
        preview = shared.draft_bid_strategy(
            config, customer_id=CID, name="Sales", strategy_type="MAXIMIZE_CONVERSIONS", target_cpa=30,
            campaign_ids=["3", "1"])

        assert preview["requires_double_confirm"] is True
        assert preview["changes"]["campaigns"] == [
            {"id": "3", "name": "DACH", "status": "ENABLED", "current_bidding": "Maximize clicks"},
            {"id": "1", "name": "Brand", "status": "ENABLED",
             "current_bidding": "Maximize conversions (portfolio 'Leads tCPA')"},
        ]
        assert "learning phase" in preview["warnings"][0]
        assert any("conversion tracking" in w for w in preview["warnings"])
        assert _plan(preview).apply_only_payload == {"campaign_pins": [
            {"id": "3", "expected_strategy_id": "", "expected_type": "TARGET_SPEND"},
            {"id": "1", "expected_strategy_id": "70", "expected_type": "MAXIMIZE_CONVERSIONS"},
        ]}

    def test_broad_match_does_not_go_onto_maximize_clicks(self, config, account):
        account.campaigns[2] = _campaign(3, "DACH", budget=910, amount=10_000_000, broad=True,
                                         bidding="MAXIMIZE_CONVERSIONS")

        refused = shared.draft_bid_strategy(
            config, customer_id=CID, name="Clicks 2", strategy_type="TARGET_SPEND", campaign_ids=["3"])
        allowed = shared.draft_bid_strategy(
            config, customer_id=CID, name="Conv 2", strategy_type="MAXIMIZE_CONVERSIONS", campaign_ids=["3"])

        assert "campaign-level broad match on, which needs Smart Bidding" in refused["details"][0]
        assert allowed["status"] == "PENDING_CONFIRMATION"

    @pytest.mark.parametrize("kwargs, fragment", [
        ({"strategy_type": "MAXIMIZE_CONVERSIONS"}, "name is required"),
        ({"name": "x", "strategy_type": "MANUAL_CPC"}, "strategy_type must be"),
        ({"name": "x"}, "strategy_type must be"),
        ({"name": "x", "strategy_type": "TARGET_SPEND", "strategy_id": "70"}, "leave it out to create"),
        ({"action": "update", "name": "x"}, "strategy_id must be numeric for update"),
        ({"action": "update", "strategy_id": "70", "strategy_type": "TARGET_SPEND"}, "type cannot change"),
        ({"action": "update", "strategy_id": "70", "campaign_ids": ["3"]}, "draft_bid_strategy_assignment moves"),
        ({"action": "remove", "strategy_id": "71", "max_cpc": 1}, "remove takes only strategy_id"),
    ])
    def test_bad_input_is_refused_before_any_read(self, config, account, kwargs, fragment):
        result = shared.draft_bid_strategy(config, customer_id=CID, **kwargs)

        assert any(fragment in detail for detail in result["details"])
        assert account.queries == []

    @pytest.mark.parametrize("kwargs, fragment", [
        ({"strategy_type": "TARGET_CPA"}, "TARGET_CPA needs target_cpa"),
        ({"strategy_type": "TARGET_ROAS"}, "TARGET_ROAS needs target_roas"),
        ({"strategy_type": "MAXIMIZE_CONVERSIONS", "target_roas": 3}, "takes target_cpa, not target_roas"),
        ({"strategy_type": "TARGET_SPEND", "target_cpa": 3}, "takes max_cpc, not target_cpa"),
        ({"strategy_type": "TARGET_SPEND", "max_cpc": -1}, "max_cpc must be a number of 0 or more"),
    ])
    def test_a_target_must_fit_the_type(self, config, account, kwargs, fragment):
        result = shared.draft_bid_strategy(config, customer_id=CID, name="x", **kwargs)

        assert any(fragment in detail for detail in result["details"])

    def test_a_name_that_exists_returns_that_strategy(self, config, account):
        result = shared.draft_bid_strategy(
            config, customer_id=CID, name="leads tcpa", strategy_type="MAXIMIZE_CONVERSIONS")

        assert result["status"] == "NO_CHANGE"
        assert result["bid_strategy"]["strategy_id"] == "70"

    def test_a_new_target_reaches_every_campaign_and_needs_a_double_confirmation(self, config, account):
        preview = shared.draft_bid_strategy(
            config, customer_id=CID, action="update", strategy_id="70", target_cpa=25)

        assert preview["operation"] == "update_bid_strategy"
        assert preview["requires_double_confirm"] is True
        changes = preview["changes"]
        assert (changes["current_target_cpa"], changes["target_cpa"]) == (20.0, 25)
        assert [c["name"] for c in changes["campaigns"]] == ["Brand", "Generic"]
        assert "applies to 2 campaign(s) at once" in preview["warnings"][0]
        assert _plan(preview).apply_only_payload == {
            "expected": {"target_cpa": 20.0, "target_roas": 0, "max_cpc": 0},
            "expected_campaigns": ["1", "2"],
        }

    def test_a_max_cpc_raise_is_capped(self, config, account):
        result = shared.draft_bid_strategy(
            config, customer_id=CID, action="update", strategy_id="71", max_cpc=2.5)

        assert "Bid increase 150% exceeds maximum 100%" in result["details"][0]

    def test_update_without_a_difference(self, config, account):
        result = shared.draft_bid_strategy(
            config, customer_id=CID, action="update", strategy_id="70", target_cpa=20, name="Leads tCPA")

        assert result["status"] == "NO_CHANGE"

    def test_an_older_kind_of_strategy_is_left_to_google_ads(self, config, account):
        result = shared.draft_bid_strategy(
            config, customer_id=CID, action="update", strategy_id="72", target_roas=5)

        assert "of the older kind" in result["details"][0]

    def test_a_strategy_in_use_cannot_be_removed(self, config, account):
        result = shared.draft_bid_strategy(config, customer_id=CID, action="remove", strategy_id="70")

        assert "still bids for 'Brand', 'Generic'" in result["details"][0]

    def test_remove_an_unused_strategy(self, config, account):
        preview = shared.draft_bid_strategy(config, customer_id=CID, action="remove", strategy_id="71")

        assert preview["operation"] == "remove_bid_strategy"
        assert preview["requires_double_confirm"] is True


class TestStrategyAssignment:
    def test_move_campaigns_onto_a_portfolio(self, config, account):
        preview = shared.draft_bid_strategy_assignment(
            config, customer_id=CID, strategy_id="70", campaign_ids=["3", "4", "1"])

        assert preview["operation"] == "assign_bid_strategy"
        assert preview["requires_double_confirm"] is True
        changes = preview["changes"]
        assert (changes["strategy_name"], changes["strategy_type"], changes["target_cpa"]) == (
            "Leads tCPA", "MAXIMIZE_CONVERSIONS", 20.0)
        assert [c["name"] for c in changes["campaigns"]] == ["DACH", "US"]
        assert "'Brand' uses this strategy already; left out." in preview["warnings"]
        assert _plan(preview).apply_only_payload["campaign_pins"][0] == {
            "id": "3", "expected_strategy_id": "", "expected_type": "TARGET_SPEND"}

    def test_paused_campaigns_only_need_one_confirmation(self, config, account):
        preview = shared.draft_bid_strategy_assignment(
            config, customer_id=CID, strategy_id="70", campaign_ids=["4"])

        assert preview["requires_double_confirm"] is False

    def test_everything_on_it_already(self, config, account):
        result = shared.draft_bid_strategy_assignment(
            config, customer_id=CID, strategy_id="70", campaign_ids=["1"])

        assert result["status"] == "NO_CHANGE"

    def test_an_unknown_strategy_points_to_the_tools(self, config, account):
        result = shared.draft_bid_strategy_assignment(
            config, customer_id=CID, strategy_id="99", campaign_ids=["3"])

        assert "get_bid_strategies lists them; draft_bid_strategy creates one" in result["error"]


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


class _Ads:
    """GoogleAdsService: canned search rows by query fragment, recorded mutates."""

    def __init__(self, **rows):
        self.rows, self.requests, self.queries = rows, [], []

    def search(self, customer_id, query):
        self.queries.append(query)
        for fragment, rows in self.rows.items():
            if f"FROM {fragment} " in query + " ":
                if fragment == "campaign" and "campaign_budget = '" in query:
                    resource = query.split("campaign_budget = '")[1].split("'")[0]
                    return [r for r in rows if r.campaign.campaign_budget == resource]
                if fragment == "campaign" and "bidding_strategy = '" in query:
                    resource = query.split("bidding_strategy = '")[1].split("'")[0]
                    return [r for r in rows if r.campaign.bidding_strategy == resource]
                return list(rows)
        return []

    def mutate(self, request=None, customer_id=None, mutate_operations=None):
        if request is None:
            request = SimpleNamespace(
                customer_id=customer_id, mutate_operations=list(mutate_operations), validate_only=False)
        self.requests.append(request)
        return SimpleNamespace(
            mutate_operation_responses=[
                SimpleNamespace(campaign_budget_result=SimpleNamespace(resource_name=f"customers/{CID}/campaignBudgets/555"),
                                bidding_strategy_result=SimpleNamespace(resource_name=""),
                                campaign_result=SimpleNamespace(resource_name=""))
            ],
            partial_failure_error=None,
        )


def _live(campaign_id, budget, strategy="", bidding="TARGET_SPEND"):
    return SimpleNamespace(campaign=SimpleNamespace(
        id=campaign_id,
        campaign_budget=f"customers/{CID}/campaignBudgets/{budget}",
        bidding_strategy=f"customers/{CID}/biddingStrategies/{strategy}" if strategy else "",
        bidding_strategy_type=SimpleNamespace(name=bidding),
    ))


def _client(**rows):
    service = _Ads(**rows)
    return _FakeClient({"GoogleAdsService": service}), service


class TestApplyBudgets:
    def test_create_and_move_in_one_request(self):
        client, service = _client(campaign=[_live(3, 910), _live(4, 911)])
        changes = {"name": "Pool", "daily_budget": 20, "campaign_pins": [
            {"id": "3", "expected_budget_id": "910"}, {"id": "4", "expected_budget_id": "911"}]}

        result = shared.apply_create_shared_budget(client, CID, changes)

        (request,) = service.requests
        budget, first, second = request.mutate_operations
        created = budget.campaign_budget_operation.create
        assert created.resource_name == f"customers/{CID}/campaignBudgets/-1"
        assert (created.name, created.amount_micros, created.explicitly_shared) == ("Pool", 20_000_000, True)
        assert first.campaign_operation.update.resource_name == f"customers/{CID}/campaigns/3"
        assert first.campaign_operation.update.campaign_budget == f"customers/{CID}/campaignBudgets/-1"
        assert list(first.campaign_operation.update_mask.paths) == ["campaign_budget"]
        assert second.campaign_operation.update.resource_name == f"customers/{CID}/campaigns/4"
        assert result == {
            "resource_name": f"customers/{CID}/campaignBudgets/555", "budget_id": "555", "campaigns_moved": 2}

    def test_a_campaign_whose_budget_moved_stops_the_apply(self):
        client, service = _client(campaign=[_live(3, 999)])
        changes = {"name": "Pool", "daily_budget": 20,
                   "campaign_pins": [{"id": "3", "expected_budget_id": "910"}]}

        with pytest.raises(ValueError, match="budget changed in Google Ads after the preview: 3"):
            shared.apply_create_shared_budget(client, CID, changes)

        assert service.requests == []

    def test_update_sends_only_what_changes(self):
        budget = SimpleNamespace(campaign_budget=SimpleNamespace(
            amount_micros=30_000_000, status=SimpleNamespace(name="ENABLED"), explicitly_shared=True))
        client, service = _client(campaign_budget=[budget], campaign=[_live(1, 900), _live(2, 900)])
        changes = {"budget_id": "900", "name": "Search shared", "current_daily_budget": 30.0,
                   "daily_budget": 40, "expected_amount_micros": 30_000_000, "expected_campaigns": ["1", "2"]}

        result = shared.apply_update_shared_budget(client, CID, changes)

        (operation,) = service.requests[0].mutate_operations
        update = operation.campaign_budget_operation.update
        assert update.resource_name == f"customers/{CID}/campaignBudgets/900"
        assert update.amount_micros == 40_000_000
        assert list(operation.campaign_budget_operation.update_mask.paths) == ["amount_micros"]
        assert result["updated"] == ["amount_micros"]

    @pytest.mark.parametrize("amount, users", [(35_000_000, [1, 2]), (30_000_000, [1, 2, 3])])
    def test_update_stops_when_amount_or_campaigns_moved(self, amount, users):
        budget = SimpleNamespace(campaign_budget=SimpleNamespace(
            amount_micros=amount, status=SimpleNamespace(name="ENABLED"), explicitly_shared=True))
        client, service = _client(campaign_budget=[budget], campaign=[_live(u, 900) for u in users])
        changes = {"budget_id": "900", "current_daily_budget": 30.0, "daily_budget": 40,
                   "expected_amount_micros": 30_000_000, "expected_campaigns": ["1", "2"]}

        with pytest.raises(ValueError, match="Nothing was changed"):
            shared.apply_update_shared_budget(client, CID, changes)

        assert service.requests == []

    def test_remove_refuses_when_a_campaign_joined_meanwhile(self):
        client, service = _client(campaign=[_live(3, 901)])

        with pytest.raises(ValueError, match="use this budget now"):
            shared.apply_remove_shared_budget(client, CID, {"budget_id": "901"})

        assert service.requests == []

    def test_remove(self):
        client, service = _client(campaign=[])

        shared.apply_remove_shared_budget(client, CID, {"budget_id": "901"})

        (operation,) = service.requests[0].mutate_operations
        assert operation.campaign_budget_operation.remove == f"customers/{CID}/campaignBudgets/901"

    def test_join(self):
        client, service = _client(campaign=[_live(3, 910)])
        changes = {"budget_id": "900", "campaign_pins": [{"id": "3", "expected_budget_id": "910"}]}

        result = shared.apply_assign_shared_budget(client, CID, changes)

        (operation,) = service.requests[0].mutate_operations
        assert operation.campaign_operation.update.campaign_budget == f"customers/{CID}/campaignBudgets/900"
        assert result["campaigns_moved"] == 1

    def test_leave_creates_one_own_budget_per_campaign(self):
        client, service = _client(campaign=[_live(1, 900), _live(2, 900)])
        changes = {
            "budget_id": "900", "own_amount_micros": 12_000_000,
            "campaigns": [{"id": "1", "name": "Brand"}, {"id": "2", "name": "Generic"}],
            "campaign_pins": [{"id": "1", "expected_budget_id": "900"}, {"id": "2", "expected_budget_id": "900"}],
        }

        shared.apply_leave_shared_budget(client, CID, changes)

        first_budget, first_move, second_budget, second_move = service.requests[0].mutate_operations
        own = first_budget.campaign_budget_operation.create
        assert (own.resource_name, own.name, own.amount_micros, own.explicitly_shared) == (
            f"customers/{CID}/campaignBudgets/-1", "Budget - Brand", 12_000_000, False)
        assert first_move.campaign_operation.update.campaign_budget == f"customers/{CID}/campaignBudgets/-1"
        assert second_budget.campaign_budget_operation.create.resource_name == (
            f"customers/{CID}/campaignBudgets/-2")
        assert second_move.campaign_operation.update.resource_name == f"customers/{CID}/campaigns/2"

    def test_the_dry_run_validates_only(self):
        inner, service = _client(campaign=[_live(3, 910)])
        client = ValidateOnlyClient(inner)

        shared.apply_assign_shared_budget(
            client, CID, {"budget_id": "900", "campaign_pins": [{"id": "3", "expected_budget_id": "910"}]})

        assert service.requests[0].validate_only is True
        assert client.validated_calls == 1


class TestApplyStrategies:
    @pytest.mark.parametrize("changes, scheme, check", [
        ({"strategy_type": "MAXIMIZE_CONVERSIONS"}, "maximize_conversions",
         lambda s: s.maximize_conversions.target_cpa_micros == 0),
        ({"strategy_type": "MAXIMIZE_CONVERSIONS", "target_cpa": 25}, "maximize_conversions",
         lambda s: s.maximize_conversions.target_cpa_micros == 25_000_000),
        ({"strategy_type": "MAXIMIZE_CONVERSION_VALUE", "target_roas": 3.5}, "maximize_conversion_value",
         lambda s: s.maximize_conversion_value.target_roas == 3.5),
        ({"strategy_type": "TARGET_SPEND", "max_cpc": 1.5}, "target_spend",
         lambda s: s.target_spend.cpc_bid_ceiling_micros == 1_500_000),
        ({"strategy_type": "TARGET_SPEND"}, "target_spend",
         lambda s: not s.target_spend._pb.HasField("cpc_bid_ceiling_micros")),
    ])
    def test_create_chooses_the_scheme_even_without_a_target(self, changes, scheme, check):
        client, service = _client(campaign=[])

        shared.apply_create_bid_strategy(client, CID, {"name": "New", **changes})

        (operation,) = service.requests[0].mutate_operations
        strategy = operation.bidding_strategy_operation.create
        assert strategy.name == "New"
        assert strategy.resource_name == f"customers/{CID}/biddingStrategies/-1"
        # The scheme is a oneof: it has to be set for Google to know the type.
        assert strategy._pb.WhichOneof("scheme") == scheme
        assert check(strategy)

    def test_create_moves_campaigns_in_the_same_request(self):
        client, service = _client(campaign=[_live(3, 910)])
        changes = {"name": "Sales", "strategy_type": "MAXIMIZE_CONVERSIONS", "target_cpa": 30,
                   "campaign_pins": [{"id": "3", "expected_strategy_id": "", "expected_type": "TARGET_SPEND"}]}

        result = shared.apply_create_bid_strategy(client, CID, changes)

        _, move = service.requests[0].mutate_operations
        assert move.campaign_operation.update.bidding_strategy == f"customers/{CID}/biddingStrategies/-1"
        assert list(move.campaign_operation.update_mask.paths) == ["bidding_strategy"]
        assert result["campaigns_moved"] == 1

    @pytest.mark.parametrize("live", [_live(3, 910, strategy="71"), _live(3, 910, bidding="MANUAL_CPC")])
    def test_a_campaign_whose_bidding_moved_stops_the_apply(self, live):
        client, service = _client(campaign=[live])
        changes = {"strategy_id": "70", "campaign_pins": [
            {"id": "3", "expected_strategy_id": "", "expected_type": "TARGET_SPEND"}]}

        with pytest.raises(ValueError, match="bid strategy changed in Google Ads after the preview: 3"):
            shared.apply_assign_bid_strategy(client, CID, changes)

        assert service.requests == []

    def _stored(self, target_cpa=20_000_000):
        return SimpleNamespace(bidding_strategy=SimpleNamespace(
            status=SimpleNamespace(name="ENABLED"),
            maximize_conversions=SimpleNamespace(target_cpa_micros=target_cpa),
            maximize_conversion_value=SimpleNamespace(target_roas=0.0),
            target_spend=SimpleNamespace(cpc_bid_ceiling_micros=0),
        ))

    def test_update_sets_the_new_target_under_its_mask(self):
        client, service = _client(
            bidding_strategy=[self._stored()], campaign=[_live(1, 900, strategy="70"), _live(2, 900, strategy="70")])
        changes = {"strategy_id": "70", "strategy_type": "MAXIMIZE_CONVERSIONS", "name": "Leads tCPA",
                   "current_target_cpa": 20.0, "target_cpa": 25,
                   "expected": {"target_cpa": 20.0, "target_roas": 0, "max_cpc": 0},
                   "expected_campaigns": ["1", "2"]}

        result = shared.apply_update_bid_strategy(client, CID, changes)

        (operation,) = service.requests[0].mutate_operations
        update = operation.bidding_strategy_operation.update
        assert update.resource_name == f"customers/{CID}/biddingStrategies/70"
        assert update.maximize_conversions.target_cpa_micros == 25_000_000
        assert list(operation.bidding_strategy_operation.update_mask.paths) == [
            "maximize_conversions.target_cpa_micros"]
        assert result["updated"] == ["maximize_conversions.target_cpa_micros"]

    def test_update_stops_when_the_target_moved(self):
        client, service = _client(bidding_strategy=[self._stored(22_000_000)], campaign=[])
        changes = {"strategy_id": "70", "strategy_type": "MAXIMIZE_CONVERSIONS", "current_target_cpa": 20.0,
                   "target_cpa": 25, "expected": {"target_cpa": 20.0, "target_roas": 0, "max_cpc": 0},
                   "expected_campaigns": []}

        with pytest.raises(ValueError, match="Nothing was changed"):
            shared.apply_update_bid_strategy(client, CID, changes)

        assert service.requests == []

    def test_remove(self):
        client, service = _client(campaign=[])

        shared.apply_remove_bid_strategy(client, CID, {"strategy_id": "71"})

        (operation,) = service.requests[0].mutate_operations
        assert operation.bidding_strategy_operation.remove == f"customers/{CID}/biddingStrategies/71"

    @pytest.mark.parametrize("operation, changes, key", [
        ("create_shared_budget", {"name": "Pool", "daily_budget": 20}, "budget_id"),
        ("remove_shared_budget", {"budget_id": "901"}, "removed"),
        ("create_bid_strategy", {"name": "New", "strategy_type": "TARGET_SPEND"}, "strategy_id"),
        ("remove_bid_strategy", {"strategy_id": "71"}, "removed"),
    ])
    def test_the_operations_are_dispatched(self, operation, changes, key):
        client, _ = _client(campaign=[])
        plan = SimpleNamespace(operation=operation, apply_payload=lambda: changes)

        assert key in write._dispatch_ads_plan(client, CID, plan)


class TestRoundTrip:
    def test_draft_then_dry_run_through_confirm_and_apply(self, config, account, monkeypatch):
        client, service = _client(campaign=[_live(3, 910), _live(4, 911)])
        monkeypatch.setattr(
            write, "_validate_with_google",
            lambda cfg, plan: write._execute_plan(cfg, plan, validate_only=True),
        )
        monkeypatch.setattr("adloop.ads.client.get_ads_client", lambda _config: client)
        preview = shared.draft_shared_budget(
            config, customer_id=CID, name="Pool", daily_budget=20, campaign_ids=["3", "4"])

        result = write.confirm_and_apply(config, plan_id=preview["plan_id"], dry_run=True)

        assert result["status"] == "DRY_RUN_SUCCESS"
        (request,) = service.requests
        assert request.validate_only is True
        assert len(request.mutate_operations) == 3


class TestTools:
    @pytest.mark.asyncio
    async def test_annotations(self):
        from adloop.server import mcp

        tools = {t.name: t for t in await mcp.list_tools()}
        for name in ("get_shared_budgets", "get_bid_strategies"):
            assert tools[name].annotations.read_only_hint is True
        for name in ("draft_shared_budget", "draft_bid_strategy"):
            assert tools[name].annotations.destructive_hint is True
        for name in ("draft_shared_budget_assignment", "draft_bid_strategy_assignment"):
            assert tools[name].annotations.read_only_hint is False
            assert tools[name].annotations.destructive_hint is False

    def test_a_note_in_analytics_is_suggested_only_when_spend_or_bids_move(self):
        from adloop.ga4.suggest import _headline
        from adloop.safety.preview import ChangePlan

        def headline(operation, **changes):
            return _headline(ChangePlan(operation=operation, entity_type="x", changes=changes))

        campaigns = [{"id": "3", "name": "DACH"}]
        assert headline("create_shared_budget", name="Pool", campaigns=campaigns) == (
            "Google Ads", "Pool: shared budget created")
        assert headline("create_shared_budget", name="Pool") is None
        assert headline("update_shared_budget", name="Pool", campaigns=campaigns, current_name="Old") is None
        assert headline("update_shared_budget", name="Pool", campaigns=campaigns,
                        current_daily_budget=30.0) == ("Google Ads", "Pool: shared budget changed")
        assert headline("assign_bid_strategy", strategy_name="Leads", campaigns=campaigns) == (
            "Google Ads", "Leads: campaigns moved onto portfolio bid strategy")
        assert headline("update_bid_strategy", name="Leads", campaigns=campaigns, current_target_cpa=20) == (
            "Google Ads", "Leads: portfolio bid strategy changed")
