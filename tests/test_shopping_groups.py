"""Product groups of Standard Shopping ad groups (ads/shopping_groups.py)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from adloop.ads import shopping_groups, write
from adloop.ads.validate_only import ValidateOnlyClient
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from tests.test_ads_write import _FakeClient

CID = "1234567890"
AG = "300"


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(ads=AdsConfig(customer_id=CID), safety=SafetyConfig(log_file=str(tmp_path / "audit.log")))


_BASE = _FakeClient({})


def _ad_group_row(strategy="MANUAL_CPC", channel="SHOPPING", ag_type="SHOPPING_PRODUCT_ADS"):
    row = _BASE.get_type("GoogleAdsRow")
    row.ad_group.id = int(AG)
    row.ad_group.name = "All products"
    row.ad_group.status = _BASE.enums.AdGroupStatusEnum.ENABLED
    row.ad_group.type_ = getattr(_BASE.enums.AdGroupTypeEnum, ag_type)
    row.campaign.id = 77
    row.campaign.name = "Shop DE"
    row.campaign.status = _BASE.enums.CampaignStatusEnum.ENABLED
    row.campaign.advertising_channel_type = getattr(_BASE.enums.AdvertisingChannelTypeEnum, channel)
    row.campaign.bidding_strategy_type = getattr(_BASE.enums.BiddingStrategyTypeEnum, strategy)
    return row


def _node(criterion_id, *, parent=None, subdivision=False, dim=None, value=None, bid=None, excluded=False):
    row = _BASE.get_type("GoogleAdsRow")
    c = row.ad_group_criterion
    c.criterion_id = int(criterion_id)
    lg = c.listing_group
    lg.type_ = _BASE.enums.ListingGroupTypeEnum.SUBDIVISION if subdivision else _BASE.enums.ListingGroupTypeEnum.UNIT
    if parent:
        lg.parent_ad_group_criterion = f"customers/{CID}/adGroupCriteria/{AG}~{parent}"
    if dim == "brand":
        lg.case_value.product_brand._pb.SetInParent()
        if value:
            lg.case_value.product_brand.value = value
    elif dim == "condition":
        lg.case_value.product_condition._pb.SetInParent()
    elif dim == "custom_label_0":
        lg.case_value.product_custom_attribute.index = _BASE.enums.ProductCustomAttributeIndexEnum.INDEX0
        if value:
            lg.case_value.product_custom_attribute.value = value
    elif dim == "product_type_l2":
        lg.case_value.product_type.level = _BASE.enums.ProductTypeLevelEnum.LEVEL2
        lg.case_value.product_type.value = value or ""
    if excluded:
        c.negative = True
    elif bid:
        c.cpc_bid_micros = int(bid * 1_000_000)
    return row


class _Service:
    def __init__(self, ad_group, nodes, metrics=()):
        self.ad_group, self.nodes, self.metrics = ad_group, list(nodes), list(metrics)
        self.queries = []

    def search(self, customer_id=None, query=None, request=None):
        self.queries.append(query)
        if "FROM ad_group_criterion" in query:
            return list(self.nodes)
        if "FROM product_group_view" in query:
            return list(self.metrics)
        if "FROM ad_group WHERE campaign.id" in query:
            return [self.ad_group]
        if "FROM ad_group" in query:
            return [self.ad_group] if self.ad_group else []
        raise AssertionError(query)


class _Criteria:
    def __init__(self):
        self.requests = []

    def mutate_ad_group_criteria(self, request=None, customer_id=None, operations=None):
        if request is None:
            request = SimpleNamespace(customer_id=customer_id, operations=list(operations), validate_only=False)
        self.requests.append(request)
        return SimpleNamespace(results=[SimpleNamespace(resource_name="x") for _ in request.operations],
                               partial_failure_error=None)


def _client(service, criteria=None):
    return _FakeClient({"GoogleAdsService": service, "AdGroupCriterionService": criteria or _Criteria()})


# The tree draft_shopping_campaign creates: a subdivision with only "everything else".
ALL_PRODUCTS = [_node(1, subdivision=True), _node(2, parent=1, dim="condition", bid=0.5)]
BY_BRAND = [
    _node(1, subdivision=True),
    _node(2, parent=1, dim="brand", value="Acme", bid=0.8),
    _node(3, parent=1, dim="brand", value="Zeta", excluded=True),
    _node(4, parent=1, dim="brand", bid=0.5),
]


@pytest.fixture
def account(monkeypatch):
    state = SimpleNamespace(service=_Service(_ad_group_row(), BY_BRAND), criteria=_Criteria())
    monkeypatch.setattr(shopping_groups, "_client", lambda _config: _client(state.service, state.criteria))
    return state


def _draft(config, **kwargs):
    return shopping_groups.draft_shopping_product_groups(config, customer_id=CID, ad_group_id=AG, **kwargs)


def _apply(config, account, preview):
    plan = preview_store.get_plan(preview["plan_id"])
    return shopping_groups.apply_shopping_product_groups(_client(account.service, account.criteria), CID,
                                                         plan.apply_payload())


class TestReadTree:
    def test_the_shapes(self, config):
        def nodes(rows):
            return shopping_groups._state(_client(_Service(_ad_group_row(), rows)), CID, AG)["nodes"]

        assert shopping_groups.read_tree(nodes(ALL_PRODUCTS))["dimension"] is None
        split = shopping_groups.read_tree(nodes(BY_BRAND))
        assert split["dimension"] == "brand"
        assert [(g["value"], g["bid"], g["excluded"]) for g in split["groups"]] == [
            ("Acme", 0.8, False), ("Zeta", None, True)]
        assert split["others"]["bid"] == 0.5
        deep = shopping_groups.read_tree(nodes([
            _node(1, subdivision=True), _node(2, parent=1, subdivision=True, dim="brand", value="Acme"),
            _node(3, parent=2, dim="custom_label_0", value="x", bid=1), _node(4, parent=2, dim="custom_label_0", bid=1),
            _node(5, parent=1, dim="brand", bid=1)]))
        assert "more than one level" in deep["error"]
        other = shopping_groups.read_tree(nodes([
            _node(1, subdivision=True), _node(2, parent=1, dim="product_type_l2", value="shoes", bid=1),
            _node(3, parent=1, dim="product_type_l2", bid=1)]))
        assert "does not edit" in other["error"]

    def test_get_lists_groups_with_their_figures(self, config, account):
        metric = _BASE.get_type("GoogleAdsRow")
        metric.ad_group_criterion.criterion_id = 2
        metric.metrics.clicks = 12
        metric.metrics.cost_micros = 9_600_000
        account.service.metrics = [metric]

        result = shopping_groups.get_shopping_product_groups(config, customer_id=CID, ad_group_id=AG)

        entry = result["ad_groups"][0]
        assert entry["editable"] is True and entry["split_by"] == "brand"
        assert entry["groups"][0]["last_30_days"]["cost"] == 9.6
        assert entry["everything_else"]["max_cpc"] == 0.5


class TestDraft:
    def test_only_bids_change_in_place(self, config, account):
        preview = _draft(config, dimension="brand", groups=[{"value": "acme", "bid": 1.0}, {"value": "Zeta", "excluded": True}])

        changes = preview["changes"]
        assert changes["mode"] == "update"
        assert changes["product_groups"] == [{"group": "Acme", "now": "0.8", "after": "1"}]
        payload = preview_store.get_plan(preview["plan_id"]).apply_payload()
        assert payload["updates"] == [{"criterion_id": "2", "bid": 1.0}] and payload["removes"] == []

    def test_a_new_value_and_a_dropped_one(self, config, account):
        preview = _draft(config, dimension="brand", groups=[{"value": "Acme"}, {"value": "Nova", "bid": 0.9}])

        payload = preview_store.get_plan(preview["plan_id"]).apply_payload()
        assert payload["removes"] == ["3"]  # Zeta goes back into everything else
        assert payload["creates"] == [{"value": "Nova", "excluded": False, "bid": 0.9}]
        assert payload["parent"] == "1"
        groups = {r["group"]: r for r in preview["changes"]["product_groups"]}
        assert groups["Zeta"]["after"] == "back in everything else"
        assert groups["Nova"]["now"].startswith("in everything else")

    def test_flipping_an_exclusion_replaces_the_group(self, config, account):
        preview = _draft(config, dimension="brand", groups=[{"value": "Acme", "excluded": True},
                                                            {"value": "Zeta", "bid": 0.4}])

        payload = preview_store.get_plan(preview["plan_id"]).apply_payload()
        assert sorted(payload["removes"]) == ["2", "3"]
        assert {c["value"]: c["excluded"] for c in payload["creates"]} == {"Acme": True, "Zeta": False}

    def test_another_dimension_rebuilds_the_tree(self, config, account):
        preview = _draft(config, dimension="custom_label_0", groups=[{"value": "sale", "bid": 0.6}])

        assert preview["changes"]["mode"] == "rebuild"
        payload = preview_store.get_plan(preview["plan_id"]).apply_payload()
        assert payload["removes"] == ["1"]
        assert payload["creates"][-1] == {"value": None, "excluded": False, "bid": 0.5}
        assert "rebuilt in one request" in " ".join(preview["warnings"])

    def test_a_campaign_tree_gets_its_first_split(self, config, account):
        account.service.nodes = ALL_PRODUCTS

        preview = _draft(config, dimension="brand", groups=[{"value": "Acme", "bid": 0.7}])

        assert preview["changes"]["mode"] == "rebuild"

    def test_the_bid_cap_counts_from_what_the_products_get_now(self, config, account):
        preview = _draft(config, dimension="brand", groups=[{"value": "Nova", "bid": 1.2}])

        assert preview["error"] == "Validation failed"
        assert "Nova" in preview["details"][0] and "from 0.5 to 1.2" in preview["details"][0]

    def test_smart_bidding_takes_exclusions_not_bids(self, config, account):
        account.service.ad_group = _ad_group_row("TARGET_ROAS")

        bid = _draft(config, dimension="brand", groups=[{"value": "Acme", "bid": 1.0}])
        exclusion = _draft(config, dimension="brand", groups=[{"value": "Acme"}, {"value": "Zeta", "excluded": True},
                                                              {"value": "Nova", "excluded": True}])

        assert "sets the bids itself" in bid["details"][0]
        assert "plan_id" in exclusion
        assert "only the exclusions change" in " ".join(exclusion["warnings"])

    def test_excluding_everything_is_refused(self, config, account):
        result = _draft(config, dimension="brand", groups=[{"value": "Acme", "excluded": True}],
                        everything_else_excluded=True)

        assert "could not serve" in result["details"][0]

    def test_no_change(self, config, account):
        result = _draft(config, dimension="brand", groups=[{"value": "Acme"}, {"value": "Zeta", "excluded": True}])

        assert result["status"] == "NO_CHANGE"

    def test_only_shopping_product_ad_groups(self, config, account):
        account.service.ad_group = _ad_group_row(channel="PERFORMANCE_MAX")

        result = _draft(config, everything_else_bid=0.6)

        assert "draft_pmax_product_exclusions" in result["error"]

    def test_excluded_products_need_a_bid_to_come_back(self, config, account):
        account.service.nodes = [
            _node(1, subdivision=True), _node(2, parent=1, dim="brand", value="Acme", bid=0.8),
            _node(4, parent=1, dim="brand", excluded=True)]

        result = _draft(config, dimension="brand", groups=[{"value": "Acme"}, {"value": "Nova"}])

        assert "give a bid" in result["details"][0]


class TestApply:
    def test_bid_updates_keep_the_groups(self, config, account):
        result = _apply(config, account, _draft(config, dimension="brand",
                                                 groups=[{"value": "Acme", "bid": 1.0}, {"value": "Zeta", "excluded": True}],
                                                 everything_else_bid=0.6))

        ops = account.criteria.requests[0].operations
        assert [op._pb.WhichOneof("operation") for op in ops] == ["update", "update"]
        assert ops[0].update.cpc_bid_micros == 1_000_000 and list(ops[0].update_mask.paths) == ["cpc_bid_micros"]
        assert result["bids_updated"] == 2

    def test_new_units_hang_under_the_existing_root(self, config, account):
        _apply(config, account, _draft(config, dimension="brand", groups=[{"value": "Acme"}, {"value": "Nova", "bid": 0.9}]))

        ops = account.criteria.requests[0].operations
        assert [op._pb.WhichOneof("operation") for op in ops] == ["remove", "create"]
        created = ops[1].create
        assert created.listing_group.parent_ad_group_criterion == f"customers/{CID}/adGroupCriteria/{AG}~1"
        assert created.listing_group.case_value.product_brand.value == "Nova"
        assert created.cpc_bid_micros == 900_000

    def test_a_rebuild_removes_the_root_and_builds_a_tree(self, config, account):
        _apply(config, account, _draft(config, dimension="custom_label_0",
                                       groups=[{"value": "sale", "bid": 0.6}, {"value": "old", "excluded": True}]))

        ops = account.criteria.requests[0].operations
        kinds = [op._pb.WhichOneof("operation") for op in ops]
        assert kinds == ["remove", "create", "create", "create", "create"]
        assert ops[0].remove == f"customers/{CID}/adGroupCriteria/{AG}~1"
        root, sale, old, others = (op.create for op in ops[1:])
        assert root.listing_group.type_ == _BASE.enums.ListingGroupTypeEnum.SUBDIVISION
        assert sale.listing_group.parent_ad_group_criterion == root.resource_name
        assert sale.listing_group.case_value.product_custom_attribute.index.name == "INDEX0"
        assert old.negative is True and old.cpc_bid_micros == 0
        assert others.listing_group.case_value._pb.HasField("product_custom_attribute")
        assert others.listing_group.case_value.product_custom_attribute.value == ""
        assert others.cpc_bid_micros == 500_000

    def test_back_to_one_group(self, config, account):
        _apply(config, account, _draft(config, everything_else_bid=0.7))

        ops = account.criteria.requests[0].operations
        assert [op._pb.WhichOneof("operation") for op in ops] == ["remove", "create"]
        assert ops[1].create.listing_group.type_ == _BASE.enums.ListingGroupTypeEnum.UNIT
        assert ops[1].create.cpc_bid_micros == 700_000

    def test_a_tree_changed_since_the_preview_is_refused(self, config, account):
        preview = _draft(config, dimension="brand", groups=[{"value": "Acme", "bid": 1.0}, {"value": "Zeta", "excluded": True}])
        account.service.nodes = [*BY_BRAND[:1], _node(2, parent=1, dim="brand", value="Acme", bid=0.9), *BY_BRAND[2:]]

        with pytest.raises(ValueError, match="changed in Google Ads after the preview"):
            _apply(config, account, preview)
        assert account.criteria.requests == []

    def test_the_dry_run_validates(self, config, account):
        preview = _draft(config, dimension="brand", groups=[{"value": "Acme", "bid": 1.0}, {"value": "Zeta", "excluded": True}])
        client = ValidateOnlyClient(_client(account.service, account.criteria))

        shopping_groups.apply_shopping_product_groups(client, CID, preview_store.get_plan(preview["plan_id"]).apply_payload())

        assert account.criteria.requests[0].validate_only is True

    def test_the_operation_is_dispatched(self, config, account):
        preview = _draft(config, dimension="brand", groups=[{"value": "Acme"}, {"value": "Zeta", "excluded": True}],
                         everything_else_bid=0.6)
        payload = preview_store.get_plan(preview["plan_id"]).apply_payload()
        plan = SimpleNamespace(operation="update_shopping_product_groups", apply_payload=lambda: payload)

        result = write._dispatch_ads_plan(_client(account.service, account.criteria), CID, plan)

        assert result["bids_updated"] == 1


class TestTools:
    @pytest.mark.asyncio
    async def test_registered_and_documented(self):
        from adloop.server import mcp

        tools = {t.name: t for t in await mcp.list_tools()}
        assert tools["get_shopping_product_groups"].annotations.read_only_hint is True
        draft = tools["draft_shopping_product_groups"]
        assert draft.annotations.read_only_hint is False
        assert draft.parameters["required"] == ["ad_group_id"]
        assert all(p.get("description") for p in draft.parameters["properties"].values())
