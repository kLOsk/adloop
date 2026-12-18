"""A further asset group in an existing Performance Max campaign (ads/pmax_asset_group.py)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from adloop.ads import pmax_asset_group, write
from adloop.ads.validate_only import ValidateOnlyClient
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from tests.test_ads_write import _FakeClient
from tests.test_pmax_create import _Service

CID = "1234567890"
URL = "https://example.com/shoes"
LIBRARY = {
    "101": {"width": 1200, "height": 628},
    "102": {"width": 1200, "height": 1200},
    "103": {"width": 512, "height": 512},
    "107": {"width": 800, "height": 600},
}


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(ads=AdsConfig(customer_id=CID), safety=SafetyConfig(log_file=str(tmp_path / "audit.log")))


@pytest.fixture(autouse=True)
def account(monkeypatch):
    state = SimpleNamespace(
        campaign={"campaign.id": 55, "campaign.name": "PMax | DACH", "campaign.status": "ENABLED",
                  "campaign.advertising_channel_type": "PERFORMANCE_MAX", "campaign.brand_guidelines_enabled": True,
                  "campaign.shopping_setting.merchant_id": 0},
        groups=[{"asset_group.id": 1, "asset_group.name": "All", "asset_group.status": "ENABLED"}],
        url_errors={},
        queries=[],
    )

    def query(_config, _cid, q):
        state.queries.append(q)
        if "FROM campaign" in q:
            return [state.campaign] if state.campaign else []
        if "FROM asset_group" in q:
            return list(state.groups)
        raise AssertionError(q)

    monkeypatch.setattr("adloop.ads.gaql.execute_query", query)
    monkeypatch.setattr("adloop.ads.demand_gen._library_images",
                        lambda _c, _cid, ids: {i: LIBRARY[i] for i in ids if i in LIBRARY})
    monkeypatch.setattr("adloop.ads.write._validate_urls",
                        lambda urls: ({u: state.url_errors.get(u) for u in urls}, {}))
    return state


def _args(**overrides):
    args = dict(
        customer_id=CID, campaign_id="55", asset_group_name="Shoes", final_url=URL,
        headlines=["Schuhe im Sale", "Neue Sneaker", "Gratis Versand"],
        long_headlines=["Sneaker und Laufschuhe für jeden Tag"],
        descriptions=["Jetzt bestellen.", "Große Auswahl an Sneakern, schnell geliefert."],
        marketing_image_asset_ids=["101"], square_image_asset_ids=["102"],
    )
    args.update(overrides)
    return args


def _draft(config, **overrides):
    return pmax_asset_group.draft_asset_group(config, **_args(**overrides))


def _changes(config, **overrides) -> dict:
    preview = _draft(config, **overrides)
    assert "plan_id" in preview, preview
    return preview_store.get_plan(preview["plan_id"]).apply_payload()


class TestDraft:
    def test_preview_of_a_second_asset_group(self, config):
        preview = _draft(config, search_themes=["sneaker kaufen"])

        assert preview["operation"] == "create_asset_group"
        changes = preview["changes"]
        assert changes["asset_group_name"] == "Shoes"
        assert changes["status_on_create"] == "PAUSED"
        assert changes["images"]["marketing_image_asset_ids"] == [{"asset_id": "101", "size": "1200x628"}]
        assert "business_name" not in changes and "product_filter" not in changes
        warnings = " ".join(preview["warnings"])
        assert "created PAUSED" in warnings
        assert "shares the campaign's budget with the 1 asset group" in warnings

    def test_brand_guidelines_keep_name_and_logo_on_the_campaign(self, config):
        result = _draft(config, business_name="AdLoop", logo_asset_ids=["103"])

        assert result["error"] == "Validation failed"
        assert "brand guidelines" in result["details"][0]

    def test_a_campaign_without_brand_guidelines_needs_them_here(self, config, account):
        account.campaign["campaign.brand_guidelines_enabled"] = False

        missing = _draft(config)
        complete = _draft(config, business_name="AdLoop", logo_asset_ids=["103"])

        assert "business_name is required" in missing["details"]
        assert "plan_id" in complete
        assert complete["changes"]["business_name"] == "AdLoop"

    def test_only_performance_max_campaigns(self, config, account):
        account.campaign["campaign.advertising_channel_type"] = "SEARCH"

        result = _draft(config)

        assert result["error"].startswith("Campaign 55 is a SEARCH campaign; asset groups exist only")
        assert "draft_ad_group" in result["error"]

    def test_names_are_unique_in_the_campaign(self, config):
        result = _draft(config, asset_group_name="all")

        assert "already has an asset group named" in result["details"][0]

    def test_the_minimum_assets_and_image_ratios(self, config):
        few = _draft(config, headlines=["Nur eine"])
        wrong = _draft(config, square_image_asset_ids=["107"])

        assert any("headlines: 3 to 15" in d for d in few["details"])
        assert any("800x600, not 1:1" in d for d in wrong["details"])

    def test_a_product_filter_needs_a_feed(self, config):
        result = _draft(config, product_filter_dimension="brand", product_filter_values=["Acme"])

        assert "no Merchant Center feed" in result["details"][0]

    def test_bad_input_is_refused_before_anything_is_read(self, config, account):
        result = pmax_asset_group.draft_asset_group(config, customer_id=CID, campaign_id="x")

        assert result["error"] == "Validation failed"
        assert account.queries == []


class TestRetail:
    @pytest.fixture(autouse=True)
    def _feed(self, account):
        account.campaign["campaign.shopping_setting.merchant_id"] = 555

    def test_a_feed_only_asset_group_for_some_brands(self, config):
        preview = pmax_asset_group.draft_asset_group(
            config, customer_id=CID, campaign_id="55", asset_group_name="Acme",
            product_filter_dimension="brand", product_filter_values=["Acme", "Acme", "Zeta"])

        assert preview["changes"]["product_filter"] == {"dimension": "brand", "values": ["Acme", "Zeta"]}
        warnings = " ".join(preview["warnings"])
        assert "feed alone" in warnings and "whichever Google picks" in warnings

    def test_all_products_by_default(self, config):
        preview = _draft(config)

        assert preview["changes"]["product_filter"] == "all products"

    def test_dimension_and_values_go_together(self, config):
        result = _draft(config, product_filter_dimension="brand")

        assert "go together" in result["details"][0]


class TestOperations:
    def test_paused_group_with_links_and_no_brand_assets(self, config):
        changes = _changes(config, search_themes=["sneaker"])
        client = _FakeClient({"GoogleAdsService": _Service()})

        ops = pmax_asset_group.build_asset_group_operations(client, CID, changes)

        kinds = [op._pb.WhichOneof("operation") for op in ops]
        assert kinds.count("asset_operation") == 6  # 3 headlines, 1 long headline, 2 descriptions
        group = next(op.asset_group_operation.create for op in ops if op._pb.WhichOneof("operation") == "asset_group_operation")
        assert group.campaign == f"customers/{CID}/campaigns/55"
        assert group.status == client.enums.AssetGroupStatusEnum.PAUSED
        assert list(group.final_urls) == [URL]
        links = [op.asset_group_asset_operation.create for op in ops if op._pb.WhichOneof("operation") == "asset_group_asset_operation"]
        fields = sorted(link.field_type.name for link in links)
        assert fields.count("HEADLINE") == 3 and "MARKETING_IMAGE" in fields and "SQUARE_MARKETING_IMAGE" in fields
        assert "BUSINESS_NAME" not in fields and "LOGO" not in fields
        assert kinds[-1] == "asset_group_signal_operation"
        assert "campaign_operation" not in kinds and "campaign_asset_operation" not in kinds

    def test_brand_assets_go_on_the_group_without_brand_guidelines(self, config, account):
        account.campaign["campaign.brand_guidelines_enabled"] = False
        changes = _changes(config, business_name="AdLoop", logo_asset_ids=["103"])
        client = _FakeClient({"GoogleAdsService": _Service()})

        ops = pmax_asset_group.build_asset_group_operations(client, CID, changes)

        fields = [op.asset_group_asset_operation.create.field_type.name for op in ops
                  if op._pb.WhichOneof("operation") == "asset_group_asset_operation"]
        assert "BUSINESS_NAME" in fields and "LOGO" in fields

    def test_a_filtered_listing_tree(self, config, account):
        account.campaign["campaign.shopping_setting.merchant_id"] = 555
        changes = _changes(config, product_filter_dimension="custom_label_1", product_filter_values=["sale"])
        client = _FakeClient({"GoogleAdsService": _Service()})

        ops = pmax_asset_group.build_asset_group_operations(client, CID, changes)

        nodes = [op.asset_group_listing_group_filter_operation.create for op in ops
                 if op._pb.WhichOneof("operation") == "asset_group_listing_group_filter_operation"]
        types = client.enums.ListingGroupFilterTypeEnum
        assert [n.type_ for n in nodes] == [types.SUBDIVISION, types.UNIT_INCLUDED, types.UNIT_EXCLUDED]
        assert nodes[1].case_value.product_custom_attribute.value == "sale"
        assert nodes[1].case_value.product_custom_attribute.index.name == "INDEX1"
        assert nodes[2].case_value._pb.HasField("product_custom_attribute")
        assert nodes[2].case_value.product_custom_attribute.value == ""
        assert nodes[1].parent_listing_group_filter == nodes[0].resource_name

    def test_all_products_is_one_included_root(self, config, account):
        account.campaign["campaign.shopping_setting.merchant_id"] = 555
        changes = _changes(config)
        client = _FakeClient({"GoogleAdsService": _Service()})

        ops = pmax_asset_group.build_asset_group_operations(client, CID, changes)

        nodes = [op.asset_group_listing_group_filter_operation.create for op in ops
                 if op._pb.WhichOneof("operation") == "asset_group_listing_group_filter_operation"]
        assert len(nodes) == 1 and nodes[0].type_ == client.enums.ListingGroupFilterTypeEnum.UNIT_INCLUDED


class TestApply:
    def test_one_request_and_the_new_id(self, config):
        service = _Service()

        result = pmax_asset_group.apply_create_asset_group(_FakeClient({"GoogleAdsService": service}), CID,
                                                           _changes(config))

        assert len(service.requests) == 1
        assert result["asset_group_id"] == "888" and result["status"] == "PAUSED"
        assert "enable_entity" in result["next_steps"]

    def test_the_dry_run_validates_the_request(self, config):
        service = _Service()
        client = ValidateOnlyClient(_FakeClient({"GoogleAdsService": service}))

        pmax_asset_group.apply_create_asset_group(client, CID, _changes(config))

        assert service.requests[0].validate_only is True
        assert client.validated_calls == 1

    def test_the_operation_is_dispatched(self, config):
        changes = _changes(config)
        plan = SimpleNamespace(operation="create_asset_group", apply_payload=lambda: changes)

        result = write._dispatch_ads_plan(_FakeClient({"GoogleAdsService": _Service()}), CID, plan)

        assert result["asset_group_id"] == "888"


class TestTool:
    @pytest.mark.asyncio
    async def test_the_tool_is_a_documented_write_tool(self):
        from adloop.server import mcp

        tools = {t.name: t for t in await mcp.list_tools()}
        tool = tools["draft_asset_group"]
        assert tool.annotations.read_only_hint is False
        assert sorted(tool.parameters["required"]) == ["asset_group_name", "campaign_id"]
        assert all(p.get("description") for p in tool.parameters["properties"].values())

    def test_the_card_says_paused(self, config):
        from adloop.safety.card_view import card_view

        preview = _draft(config)
        view = card_view(preview["changes"], operation="create_asset_group", entity_type="asset_group")

        assert "paused" in str(view).lower()
