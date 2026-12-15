"""Creating a Performance Max campaign (ads/pmax_create.py)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from adloop.ads import pmax_create, write
from adloop.ads.validate_only import ValidateOnlyClient
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from tests.test_ads_write import _FakeClient

CID = "1234567890"
URL = "https://example.com/"

LIBRARY = {
    "101": {"width": 1200, "height": 628},   # landscape 1.91:1
    "102": {"width": 1200, "height": 1200},  # square
    "103": {"width": 512, "height": 512},    # square logo
    "104": {"width": 960, "height": 1200},   # portrait 4:5
    "105": {"width": 1200, "height": 300},   # landscape logo 4:1
    "106": {"width": 200, "height": 200},    # square, too small for a marketing image
    "107": {"width": 800, "height": 600},    # 4:3, fits nothing
}


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(
        ads=AdsConfig(customer_id=CID),
        safety=SafetyConfig(log_file=str(tmp_path / "audit.log"), max_daily_budget=100),
    )


@pytest.fixture(autouse=True)
def account(monkeypatch):
    state = SimpleNamespace(linked={"555"}, url_errors={}, url_warnings={}, library_calls=[])

    def library(_config, _cid, asset_ids):
        state.library_calls.append(list(asset_ids))
        return {i: LIBRARY[i] for i in asset_ids if i in LIBRARY}

    monkeypatch.setattr("adloop.ads.demand_gen._library_images", library)
    monkeypatch.setattr(
        "adloop.ads.write._validate_urls",
        lambda urls: ({u: state.url_errors.get(u) for u in urls}, dict(state.url_warnings)),
    )
    monkeypatch.setattr("adloop.ads.shopping.linked_merchant_ids", lambda *_a: set(state.linked))
    return state


def _args(**overrides):
    args = dict(
        customer_id=CID,
        campaign_name="PMax | DACH",
        daily_budget=30,
        geo_target_ids=["2276", "2040"],
        language_ids=["1001"],
        final_url=URL,
        headlines=["Ads im Chat", "AdLoop Cloud", "KI für Kampagnen"],
        long_headlines=["Google Ads und Analytics direkt in deiner KI steuern"],
        descriptions=["Jede Änderung erst als Vorschau.", "Verbinde Google Ads mit deiner KI und arbeite im Chat."],
        business_name="AdLoop",
        marketing_image_asset_ids=["101"],
        square_image_asset_ids=["102"],
        logo_asset_ids=["103"],
    )
    args.update(overrides)
    return args


def _draft(config, **overrides):
    return pmax_create.draft_pmax_campaign(config, **_args(**overrides))


def _changes(config, **overrides) -> dict:
    preview = _draft(config, **overrides)
    assert "plan_id" in preview, preview
    return preview_store.get_plan(preview["plan_id"]).apply_payload()


class TestDraft:
    def test_preview_carries_the_whole_campaign(self, config):
        preview = _draft(config, portrait_image_asset_ids=["104"], search_themes=["google ads ki"])

        assert preview["operation"] == "create_pmax_campaign"
        assert preview["requires_double_confirm"] is False
        changes = preview["changes"]
        assert changes["campaign_name"] == "PMax | DACH"
        assert changes["bidding_strategy"] == "MAXIMIZE_CONVERSIONS"
        assert changes["status_on_create"] == "PAUSED"
        assert changes["asset_group_name"] == "PMax | DACH"
        assert changes["images"] == {
            "marketing_image_asset_ids": [{"asset_id": "101", "size": "1200x628"}],
            "square_image_asset_ids": [{"asset_id": "102", "size": "1200x1200"}],
            "portrait_image_asset_ids": [{"asset_id": "104", "size": "960x1200"}],
            "logo_asset_ids": [{"asset_id": "103", "size": "512x512"}],
        }
        assert changes["final_url_expansion"] is False and changes["text_customization"] is False
        # Nothing that was not given clutters the preview.
        for absent in ("target_cpa", "target_roas", "merchant_id", "youtube_video_ids", "start_date"):
            assert absent not in changes
        warnings = " ".join(preview["warnings"])
        assert "bids for conversions only" in warnings
        assert "Search, Shopping, YouTube, Display, Discover, Gmail and Maps" in warnings
        assert "created PAUSED" in warnings

    @pytest.mark.parametrize("given, kwargs, strategy", [
        ("target_cpa", {"target_cpa": 30}, "MAXIMIZE_CONVERSIONS"),
        ("MAXIMIZE_CONVERSION_VALUE", {"target_roas": 3.5}, "MAXIMIZE_CONVERSION_VALUE"),
        ("TARGET_ROAS", {"target_roas": 2}, "MAXIMIZE_CONVERSION_VALUE"),
    ])
    def test_bidding_resolves_to_the_two_conversion_strategies(self, config, given, kwargs, strategy):
        preview = _draft(config, bidding_strategy=given, **kwargs)

        assert preview["changes"]["bidding_strategy"] == strategy
        for key, value in kwargs.items():
            assert preview["changes"][key] == value

    def test_a_budget_below_three_times_the_target_cpa_is_pointed_out(self, config):
        preview = _draft(config, target_cpa=20)

        assert any("below three times the target CPA" in w for w in preview["warnings"])

    def test_no_languages_is_allowed_and_said(self, config):
        preview = _draft(config, language_ids=[])

        assert "language_ids" not in preview["changes"]
        assert any("every language" in w for w in preview["warnings"])

    def test_expansion_is_said_when_it_is_switched_on(self, config):
        preview = _draft(config, final_url_expansion=True, text_customization=True)

        assert any("Final URL expansion is ON" in w for w in preview["warnings"])
        assert preview["changes"]["final_url_expansion"] is True

    @pytest.mark.parametrize("overrides, fragment", [
        ({"campaign_name": " "}, "campaign_name is required"),
        ({"daily_budget": 0}, "daily_budget must be greater than 0"),
        ({"geo_target_ids": []}, "geo_target_ids is required"),
        ({"geo_target_ids": ["Germany"]}, "geo_target_ids must be numeric"),
        ({"bidding_strategy": "TARGET_SPEND"}, "only bids for conversions"),
        ({"bidding_strategy": "TARGET_CPA"}, "TARGET_CPA needs target_cpa"),
        ({"target_roas": 3}, "takes target_cpa, not target_roas"),
        ({"bidding_strategy": "MAXIMIZE_CONVERSION_VALUE", "target_cpa": 9}, "takes target_roas, not target_cpa"),
        ({"final_url": ""}, "final_url is required"),
        ({"headlines": ["a", "b"]}, "headlines: 3 to 15 required, got 2"),
        ({"headlines": ["a", "b", "x" * 31]}, "has 31 characters (max 30)"),
        ({"headlines": ["Same", "same", "Other"]}, "headlines must be unique"),
        ({"long_headlines": []}, "long headlines: 1 to 5 required"),
        ({"descriptions": ["only one"]}, "descriptions: 2 to 5 required"),
        ({"descriptions": ["x" * 61, "y" * 70]}, "One description must have 60 characters or fewer"),
        ({"business_name": ""}, "business_name is required"),
        ({"business_name": "x" * 26}, "business_name has 26 characters (max 25)"),
        ({"marketing_image_asset_ids": []}, "marketing_image_asset_ids: 1 to 20 1.91:1 image(s) required"),
        ({"square_image_asset_ids": []}, "square_image_asset_ids: 1 to 20 1:1 image(s) required"),
        ({"logo_asset_ids": []}, "logo_asset_ids: 1 to 5 1:1 image(s) required"),
        ({"logo_asset_ids": ["abc"]}, "must be numeric asset ids"),
        ({"logo_asset_ids": ["102"]}, "may be used in one slot only"),
        ({"youtube_video_ids": list("abcdef")}, "youtube_video_ids: at most 5"),
        ({"search_themes": ["x" * 81]}, "characters (max 80)"),
        ({"search_themes": [f"theme {i}" for i in range(26)]}, "search_themes: at most 25"),
        ({"final_url_expansion": True}, "final_url_expansion needs text_customization too"),
        ({"feed_label": "DE"}, "feed_label needs merchant_id"),
        ({"merchant_id": "abc"}, "merchant_id must be the numeric"),
        ({"start_date": "10.01.2027"}, "must be a date YYYY-MM-DD"),
        ({"start_date": "2027-02-01", "end_date": "2027-01-01"}, "is before start_date"),
    ])
    def test_bad_input_is_refused_before_anything_is_read(self, config, account, overrides, fragment):
        result = _draft(config, **overrides)

        assert result["error"] == "Validation failed"
        assert any(fragment in detail for detail in result["details"]), result["details"]
        assert account.library_calls == []

    def test_the_budget_cap(self, config):
        assert "exceeds maximum 100.00" in _draft(config, daily_budget=150)["error"]

    @pytest.mark.parametrize("overrides, fragment", [
        ({"marketing_image_asset_ids": ["102"], "square_image_asset_ids": ["104"]},
         "marketing_image_asset_ids: asset 102 is 1200x1200, not 1.91:1"),
        ({"square_image_asset_ids": ["106"]}, "asset 106 is 200x200, smaller than the minimum 300x300"),
        ({"logo_asset_ids": ["107"]}, "logo_asset_ids: asset 107 is 800x600, not 1:1"),
        ({"landscape_logo_asset_ids": ["101"]}, "asset 101"),
        ({"marketing_image_asset_ids": ["999"]}, "image asset 999 is not in this account's asset library"),
    ])
    def test_images_must_be_in_the_library_and_fit_their_slot(self, config, overrides, fragment):
        if "landscape_logo_asset_ids" in overrides:
            overrides = {**overrides, "marketing_image_asset_ids": ["101"]}
            # 101 is then used twice, which is refused first; use a different check.
            overrides = {"landscape_logo_asset_ids": ["107"]}
            fragment = "landscape_logo_asset_ids: asset 107 is 800x600, not 4:1"
        result = _draft(config, **overrides)

        assert any(fragment in detail for detail in result["details"]), result["details"]

    def test_a_landing_page_that_does_not_answer_is_refused(self, config, account):
        account.url_errors[URL] = "returned HTTP 404"

        assert "final_url: returned HTTP 404" in _draft(config)["details"][0]

    def test_an_inconclusive_url_check_is_a_warning(self, config, account):
        account.url_warnings[URL] = "could not be checked (HTTP 503)"

        assert any("could not be checked" in w for w in _draft(config)["warnings"])

    def test_a_blocked_operation_is_refused(self, tmp_path):
        config = AdLoopConfig(
            ads=AdsConfig(customer_id=CID),
            safety=SafetyConfig(log_file=str(tmp_path / "a.log"), blocked_operations=["create_pmax_campaign"]),
        )

        assert "blocked" in _draft(config)["error"]


class TestRetail:
    FEED_ONLY = dict(
        final_url="", headlines=[], long_headlines=[], descriptions=[], business_name="",
        marketing_image_asset_ids=[], square_image_asset_ids=[], logo_asset_ids=[],
    )

    def test_a_feed_alone_is_enough(self, config, account):
        preview = _draft(config, merchant_id="555", feed_label="DE", **self.FEED_ONLY)

        changes = preview["changes"]
        assert (changes["merchant_id"], changes["feed_label"]) == ("555", "DE")
        for absent in ("final_url", "headlines", "business_name", "images"):
            assert absent not in changes
        assert any("builds every ad from the Merchant Center feed" in w for w in preview["warnings"])
        assert account.library_calls == []

    def test_a_feed_with_assets_needs_all_of_them(self, config):
        result = _draft(config, merchant_id="555", descriptions=[])

        assert "descriptions: 2 to 5 required" in result["details"][0]

    def test_the_merchant_account_must_be_linked(self, config):
        result = _draft(config, merchant_id="777")

        assert "Merchant Center account 777 is not linked" in result["details"][0]
        assert "linked: 555" in result["details"][0]

    def test_a_feed_only_campaign_has_nothing_to_expand(self, config):
        result = _draft(config, merchant_id="555", text_customization=True, **self.FEED_ONLY)

        assert "need assets and a final_url" in result["details"][0]


def _kinds(operations) -> list[str]:
    return [op._pb.WhichOneof("operation") for op in operations]


class TestOperations:
    def test_the_order_google_asks_for(self, config):
        changes = _changes(config, portrait_image_asset_ids=["104"], landscape_logo_asset_ids=["105"],
                           search_themes=["google ads ki"])

        operations = pmax_create.build_pmax_operations(_FakeClient({"GoogleAdsService": _Service()}), CID, changes)

        assert _kinds(operations) == (
            ["campaign_budget_operation"]
            + ["asset_operation"] * 7              # 3 headlines, 1 long headline, 2 descriptions, business name
            + ["campaign_operation"]
            + ["campaign_asset_operation"] * 3     # business name, logo, landscape logo
            + ["campaign_criterion_operation"] * 3  # 2 locations, 1 language
            + ["asset_group_operation"]
            + ["asset_group_asset_operation"] * 9  # 6 texts, landscape, square, portrait
            + ["asset_group_signal_operation"]
        )

    def test_budget_and_campaign(self, config):
        changes = _changes(config, target_cpa=12, start_date="2027-01-10", end_date="2027-02-10")
        client = _FakeClient({"GoogleAdsService": _Service()})

        operations = pmax_create.build_pmax_operations(client, CID, changes)

        budget = operations[0].campaign_budget_operation.create
        assert budget.resource_name == f"customers/{CID}/campaignBudgets/-1"
        assert (budget.amount_micros, budget.explicitly_shared) == (30_000_000, False)
        campaign = next(op.campaign_operation.create for op in operations
                        if op._pb.WhichOneof("operation") == "campaign_operation")
        assert campaign.resource_name == f"customers/{CID}/campaigns/-2"
        assert campaign.campaign_budget == budget.resource_name
        assert campaign.status == client.enums.CampaignStatusEnum.PAUSED
        assert campaign.advertising_channel_type == client.enums.AdvertisingChannelTypeEnum.PERFORMANCE_MAX
        assert campaign._pb.WhichOneof("campaign_bidding_strategy") == "maximize_conversions"
        assert campaign.maximize_conversions.target_cpa_micros == 12_000_000
        assert campaign.contains_eu_political_advertising == (
            client.enums.EuPoliticalAdvertisingStatusEnum.DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING)
        assert campaign.brand_guidelines_enabled is True
        assert (campaign.start_date_time, campaign.end_date_time) == (
            "2027-01-10 00:00:00", "2027-02-10 23:59:59")
        automation = {
            s.asset_automation_type.name: s.asset_automation_status.name
            for s in campaign.asset_automation_settings
        }
        assert automation == {
            "FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION": "OPTED_OUT",
            "TEXT_ASSET_AUTOMATION": "OPTED_OUT",
        }

    def test_maximize_conversion_value_is_chosen_even_without_a_target(self, config):
        changes = _changes(config, bidding_strategy="MAXIMIZE_CONVERSION_VALUE")

        operations = pmax_create.build_pmax_operations(_FakeClient({"GoogleAdsService": _Service()}), CID, changes)

        campaign = next(op.campaign_operation.create for op in operations
                        if op._pb.WhichOneof("operation") == "campaign_operation")
        assert campaign._pb.WhichOneof("campaign_bidding_strategy") == "maximize_conversion_value"

    def test_expansion_opts_in_both_settings(self, config):
        changes = _changes(config, final_url_expansion=True, text_customization=True)

        operations = pmax_create.build_pmax_operations(_FakeClient({"GoogleAdsService": _Service()}), CID, changes)

        campaign = next(op.campaign_operation.create for op in operations
                        if op._pb.WhichOneof("operation") == "campaign_operation")
        assert {s.asset_automation_status.name for s in campaign.asset_automation_settings} == {"OPTED_IN"}

    def test_brand_assets_go_on_the_campaign_and_the_rest_on_the_asset_group(self, config):
        changes = _changes(config, landscape_logo_asset_ids=["105"])
        client = _FakeClient({"GoogleAdsService": _Service()})

        operations = pmax_create.build_pmax_operations(client, CID, changes)

        campaign_links = [op.campaign_asset_operation.create for op in operations
                          if op._pb.WhichOneof("operation") == "campaign_asset_operation"]
        assert [(link.field_type.name, link.asset) for link in campaign_links] == [
            ("BUSINESS_NAME", f"customers/{CID}/assets/-16"),
            ("LOGO", f"customers/{CID}/assets/103"),
            ("LANDSCAPE_LOGO", f"customers/{CID}/assets/105"),
        ]
        assert all(link.campaign == f"customers/{CID}/campaigns/-2" for link in campaign_links)
        group_links = [op.asset_group_asset_operation.create for op in operations
                       if op._pb.WhichOneof("operation") == "asset_group_asset_operation"]
        assert [link.field_type.name for link in group_links] == [
            "HEADLINE", "HEADLINE", "HEADLINE", "LONG_HEADLINE", "DESCRIPTION", "DESCRIPTION",
            "MARKETING_IMAGE", "SQUARE_MARKETING_IMAGE",
        ]
        assert group_links[0].asset == f"customers/{CID}/assets/-10"
        assert group_links[-2].asset == f"customers/{CID}/assets/101"
        assert all(link.asset_group == f"customers/{CID}/assetGroups/-3" for link in group_links)
        # No brand asset is linked to the asset group as well.
        assert not {"BUSINESS_NAME", "LOGO", "LANDSCAPE_LOGO"} & {link.field_type.name for link in group_links}

    def test_asset_group_and_targeting(self, config):
        changes = _changes(config, asset_group_name="Core")

        operations = pmax_create.build_pmax_operations(_FakeClient({"GoogleAdsService": _Service()}), CID, changes)

        group = next(op.asset_group_operation.create for op in operations
                     if op._pb.WhichOneof("operation") == "asset_group_operation")
        assert (group.name, group.campaign, list(group.final_urls)) == (
            "Core", f"customers/{CID}/campaigns/-2", [URL])
        criteria = [op.campaign_criterion_operation.create for op in operations
                    if op._pb.WhichOneof("operation") == "campaign_criterion_operation"]
        assert [c.location.geo_target_constant for c in criteria[:2]] == [
            "geoTargetConstants/2276", "geoTargetConstants/2040"]
        assert criteria[2].language.language_constant == "languageConstants/1001"

    def test_a_feed_only_campaign_has_a_listing_filter_and_no_assets(self, config):
        changes = _changes(config, merchant_id="555", feed_label="DE", **TestRetail.FEED_ONLY)
        client = _FakeClient({"GoogleAdsService": _Service()})

        operations = pmax_create.build_pmax_operations(client, CID, changes)

        assert _kinds(operations) == [
            "campaign_budget_operation", "campaign_operation",
            "campaign_criterion_operation", "campaign_criterion_operation", "campaign_criterion_operation",
            "asset_group_operation", "asset_group_listing_group_filter_operation",
        ]
        campaign = operations[1].campaign_operation.create
        assert (campaign.shopping_setting.merchant_id, campaign.shopping_setting.feed_label) == (555, "DE")
        assert len(campaign.asset_automation_settings) == 0
        assert not campaign._pb.HasField("brand_guidelines_enabled")
        root = operations[-1].asset_group_listing_group_filter_operation.create
        assert root.type_ == client.enums.ListingGroupFilterTypeEnum.UNIT_INCLUDED
        assert root.listing_source == client.enums.ListingGroupFilterListingSourceEnum.SHOPPING
        assert root.asset_group == f"customers/{CID}/assetGroups/-3"
        assert not list(operations[-2].asset_group_operation.create.final_urls)

    def test_a_feed_with_assets_gets_both(self, config):
        changes = _changes(config, merchant_id="555")

        operations = pmax_create.build_pmax_operations(_FakeClient({"GoogleAdsService": _Service()}), CID, changes)

        kinds = _kinds(operations)
        assert kinds[-1] == "asset_group_listing_group_filter_operation"
        assert kinds.count("campaign_asset_operation") == 2


class _Service:
    """GoogleAdsService: real path helpers, recorded mutates."""

    def __init__(self):
        self.requests = []

    def campaign_budget_path(self, cid, i):
        return f"customers/{cid}/campaignBudgets/{i}"

    def campaign_path(self, cid, i):
        return f"customers/{cid}/campaigns/{i}"

    def asset_group_path(self, cid, i):
        return f"customers/{cid}/assetGroups/{i}"

    def asset_path(self, cid, i):
        return f"customers/{cid}/assets/{i}"

    def asset_group_listing_group_filter_path(self, cid, group, i):
        return f"customers/{cid}/assetGroupListingGroupFilters/{group}~{i}"

    def mutate(self, request=None, customer_id=None, mutate_operations=None):
        if request is None:
            request = SimpleNamespace(
                customer_id=customer_id, mutate_operations=list(mutate_operations), validate_only=False)
        self.requests.append(request)
        empty = SimpleNamespace(resource_name="")
        responses = [
            SimpleNamespace(campaign_result=empty, asset_group_result=empty)
            for _ in request.mutate_operations
        ]
        for response, operation in zip(responses, request.mutate_operations):
            kind = operation._pb.WhichOneof("operation")
            if kind == "campaign_operation":
                response.campaign_result = SimpleNamespace(resource_name=f"customers/{CID}/campaigns/777")
            elif kind == "asset_group_operation":
                response.asset_group_result = SimpleNamespace(resource_name=f"customers/{CID}/assetGroups/888")
        return SimpleNamespace(mutate_operation_responses=responses, partial_failure_error=None)


class TestApply:
    def test_one_request_and_the_new_ids_come_back(self, config):
        service = _Service()
        changes = _changes(config)

        result = pmax_create.apply_create_pmax_campaign(_FakeClient({"GoogleAdsService": service}), CID, changes)

        assert len(service.requests) == 1
        assert result["campaign_id"] == "777" and result["asset_group_id"] == "888"
        assert result["status"] == "PAUSED"
        assert "enable_entity" in result["next_steps"]

    def test_the_dry_run_validates_the_whole_request(self, config):
        service = _Service()
        client = ValidateOnlyClient(_FakeClient({"GoogleAdsService": service}))

        pmax_create.apply_create_pmax_campaign(client, CID, _changes(config))

        assert service.requests[0].validate_only is True
        assert (client.validated_calls, client.skipped_calls) == (1, 0)

    def test_the_operation_is_dispatched(self, config):
        changes = _changes(config)
        plan = SimpleNamespace(operation="create_pmax_campaign", apply_payload=lambda: changes)

        result = write._dispatch_ads_plan(_FakeClient({"GoogleAdsService": _Service()}), CID, plan)

        assert result["campaign_id"] == "777"

    def test_draft_then_dry_run_through_confirm_and_apply(self, config, monkeypatch):
        service = _Service()
        monkeypatch.setattr(
            write, "_validate_with_google",
            lambda cfg, plan: write._execute_plan(cfg, plan, validate_only=True),
        )
        monkeypatch.setattr(
            "adloop.ads.client.get_ads_client", lambda _config: _FakeClient({"GoogleAdsService": service}))
        preview = _draft(config)

        result = write.confirm_and_apply(config, plan_id=preview["plan_id"], dry_run=True)

        assert result["status"] == "DRY_RUN_SUCCESS"
        assert service.requests[0].validate_only is True


class TestTool:
    @pytest.mark.asyncio
    async def test_the_tool_is_a_documented_write_tool(self):
        from adloop.server import mcp

        tools = {t.name: t for t in await mcp.list_tools()}
        tool = tools["draft_pmax_campaign"]
        assert tool.annotations.read_only_hint is False
        assert tool.annotations.destructive_hint is False
        assert sorted(tool.parameters["required"]) == ["campaign_name", "daily_budget", "geo_target_ids"]
        assert all(p.get("description") for p in tool.parameters["properties"].values())

    def test_the_approval_card_says_the_campaign_is_created_paused(self, config):
        from adloop.safety.card_view import card_view

        preview = _draft(config)
        view = card_view(preview["changes"], operation="create_pmax_campaign", entity_type="campaign")

        assert "paused" in str(view).lower()
