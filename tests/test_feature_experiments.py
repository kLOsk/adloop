"""AI Max and broad match experiments inside one campaign (ads/experiments.py)."""

from __future__ import annotations

import datetime as dt

import pytest

from adloop.ads import experiments
from adloop.ads.validate_only import ValidateOnlyClient
from adloop.safety import preview as preview_store
from tests.test_ads_write import _FakeClient
from tests.test_experiments import CID, TODAY, _campaign, _running, account, config  # noqa: F401  (fixtures)


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture(autouse=True)
def _ai_max_state(monkeypatch):
    state = {"campaigns": [{"campaign_id": "10", "asset_automation_settings": [
        {"asset_automation_type": "GENERATE_IMAGE_EXTRACTION", "asset_automation_status": "OPTED_IN"}]}]}
    monkeypatch.setattr("adloop.ads.ai_max.get_ai_max_settings", lambda *a, **k: state)


def _draft(config, **kwargs):
    args = dict(customer_id=CID, campaign_id="10", feature="ai_max", name="AI Max test")
    args.update(kwargs)
    return experiments.draft_feature_experiment(config, **args)


class TestDraft:
    def test_ai_max_keeps_other_automations_and_says_what_the_half_gets(self, config, account):
        preview = _draft(config)
        assert preview["status"] == "PENDING_CONFIRMATION"
        assert preview["changes"]["experiment_type"] == "ADOPT_AI_MAX"
        assert "text customization on" in preview["changes"]["treatment"]
        assert "final URL expansion off" in preview["changes"]["treatment"]
        plan = preview_store.get_plan(preview["plan_id"])
        settings = {s["asset_automation_type"]: s["asset_automation_status"]
                    for s in plan.apply_only_payload["asset_automation_settings"]}
        assert settings == {"GENERATE_IMAGE_EXTRACTION": "OPTED_IN", "TEXT_ASSET_AUTOMATION": "OPTED_IN",
                            "FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION": "OPTED_OUT"}
        assert any("search terms" in w for w in preview["warnings"])

    def test_broad_match(self, config, account):
        preview = _draft(config, feature="broad_match", name="Broad test")
        assert preview["changes"]["experiment_type"] == "ADOPT_BROAD_MATCH_KEYWORDS"
        plan = preview_store.get_plan(preview["plan_id"])
        assert plan.apply_only_payload["asset_automation_settings"] == []

    @pytest.mark.parametrize("overrides, fragment", [
        ({"campaign.bidding_strategy_type": "TARGET_SPEND"}, "Smart Bidding"),
        ({"campaign.bidding_strategy_type": "MANUAL_CPC"}, "Maximize conversions"),
        ({"campaign_budget.explicitly_shared": True}, "shared budget"),
        ({"campaign.advertising_channel_type": "DISPLAY"}, "Search campaigns"),
        ({"campaign.ai_max_setting.enable_ai_max": True}, "already on"),
    ])
    def test_refusals(self, config, account, overrides, fragment):
        account.campaigns["10"] = _campaign(**overrides)
        result = _draft(config)
        assert fragment in str(result)
        assert "plan_id" not in result

    def test_broad_match_refuses_display_expansion(self, config, account):
        account.campaigns["10"] = _campaign(**{"campaign.network_settings.target_content_network": True})
        assert "Display Network" in str(_draft(config, feature="broad_match"))
        assert "plan_id" in _draft(config, name="AI Max with display")

    @pytest.mark.parametrize("kwargs, fragment", [
        ({"feature": "pmax"}, "feature must be"),
        ({"name": ""}, "name is required"),
        ({"feature": "broad_match", "final_url_expansion": True}, "AI Max experiments"),
        ({"start_date": "2020-01-01"}, "in the past"),
    ])
    def test_bad_input(self, config, account, kwargs, fragment):
        assert fragment in str(_draft(config, **kwargs))

    def test_one_experiment_per_campaign(self, config, account):
        _running(account)
        assert "already in the experiment" in str(_draft(config))


class _GoogleAds:
    def __init__(self):
        self.requests = []

    def mutate(self, request=None, **kwargs):
        assert not kwargs, "GoogleAdsService.mutate takes a request object"
        self.requests.append(request)
        response = type("R", (), {})()
        result = type("X", (), {})()
        result.experiment_result = type("E", (), {"resource_name": f"customers/{CID}/experiments/777"})()
        response.mutate_operation_responses = [result]
        return response


class _Campaigns:
    def campaign_path(self, cid, campaign_id):
        return f"customers/{cid}/campaigns/{campaign_id}"


def _client():
    services = {"GoogleAdsService": _GoogleAds(), "CampaignService": _Campaigns()}
    return _FakeClient(services), services


class TestApply:
    def test_one_atomic_request(self, config, account):
        plan = preview_store.get_plan(_draft(config, start_date=(TODAY + dt.timedelta(days=1)).isoformat())["plan_id"])
        client, services = _client()

        result = experiments.apply_create_feature_experiment(client, CID, plan.execution_changes()
                                                             if hasattr(plan, "execution_changes") else
                                                             {**plan.apply_only_payload, **plan.changes})

        assert result["experiment_id"] == "777"
        request = services["GoogleAdsService"].requests[0]
        ops = list(request.mutate_operations)
        assert [type(o).pb(o).WhichOneof("operation") for o in ops] == [
            "experiment_operation", "experiment_arm_operation", "experiment_arm_operation", "campaign_operation"]
        experiment = ops[0].experiment_operation.create
        assert experiment.type_.name == "ADOPT_AI_MAX" and experiment.status.name == "ENABLED"
        arms = [ops[1].experiment_arm_operation.create, ops[2].experiment_arm_operation.create]
        assert [a.control for a in arms] == [True, False]
        assert all(a.traffic_split == 50 and list(a.campaigns) == [f"customers/{CID}/campaigns/10"] for a in arms)
        assert all(a.experiment == experiment.resource_name for a in arms)
        update = ops[3].campaign_operation
        assert update.update.ai_max_setting.enable_ai_max is True
        assert list(update.update_mask.paths) == ["ai_max_setting.enable_ai_max", "asset_automation_settings"]

    def test_broad_match_changes_no_campaign_and_the_dry_run_validates_everything(self, config, account):
        plan = preview_store.get_plan(_draft(config, feature="broad_match")["plan_id"])
        fake, services = _client()
        client = ValidateOnlyClient(fake)

        result = experiments.apply_create_feature_experiment(client, CID, {**plan.apply_only_payload, **plan.changes})

        assert result == {"validated": True}
        request = services["GoogleAdsService"].requests[0]
        assert request.validate_only is True
        assert len(request.mutate_operations) == 3
        assert client.validated_calls == 1 and client.skipped_calls == 0


class TestReadAndEnd:
    def _feature_running(self, account):
        _running(account)
        account.experiments[0]["experiment.type"] = "ADOPT_AI_MAX"
        for arm in account.arms:
            arm["experiment_arm.campaigns"] = [f"customers/{CID}/campaigns/10"]
        account.experiments[0].update({
            "metrics.clicks": 120, "metrics.control_clicks": 100, "metrics.impressions": 2000,
            "metrics.control_impressions": 2000, "metrics.cost_micros": 240_000_000,
            "metrics.control_cost_micros": 200_000_000, "metrics.conversions": 12, "metrics.control_conversions": 10,
            "metrics.clicks_p_value": 0.01, "metrics.cost_per_conversion_p_value": 0.4,
        })

    def test_results_come_from_googles_split(self, config, account):
        self._feature_running(account)
        e = experiments.get_experiments(config, customer_id=CID)["experiments"][0]
        control, treatment = e["arms"]
        assert control["results"]["clicks"] == 100 and treatment["results"]["clicks"] == 120
        assert treatment["results"]["cpa"] == 20.0
        assert e["significance"]["clicks"] == {"p_value": 0.01, "significant": True}
        assert e["significance"]["cpa"]["significant"] is False

    def test_end_and_promote_name_the_feature(self, config, account):
        self._feature_running(account)
        end = experiments.draft_end_experiment(config, customer_id=CID, experiment_id="900")
        assert end["changes"]["tests"] == "AI Max" and "AI Max stops" in end["warnings"][0]
        promote = experiments.draft_end_experiment(config, customer_id=CID, experiment_id="900", action="promote")
        assert promote["requires_double_confirm"] is True
        assert "for all of the campaign's traffic" in promote["warnings"][0]


def test_the_tool_is_registered_with_described_parameters():
    import asyncio

    from adloop.server import mcp

    tool = {t.name: t for t in asyncio.run(mcp.list_tools())}["draft_feature_experiment"]
    assert tool.annotations.read_only_hint is False
    assert sorted(tool.parameters["required"]) == ["campaign_id", "feature", "name"]
    assert all(p.get("description") for p in tool.parameters["properties"].values())
