"""Google Ads custom experiments (ads/experiments.py)."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from adloop.ads import experiments, write
from adloop.ads.validate_only import ValidateOnlyClient
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from adloop.safety.outcomes import PartialApplyError
from tests.test_ads_write import _FakeClient

CID = "1234567890"
TODAY = dt.date.today()


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(ads=AdsConfig(customer_id=CID), safety=SafetyConfig(log_file=str(tmp_path / "audit.log")))


def _campaign(cid="10", **overrides):
    row = {
        "campaign.id": int(cid), "campaign.name": f"Search {cid}", "campaign.status": "ENABLED",
        "campaign.advertising_channel_type": "SEARCH", "campaign.bidding_strategy_type": "MAXIMIZE_CONVERSIONS",
        "campaign.bidding_strategy": "", "campaign.maximize_conversions.target_cpa_micros": 20_000_000,
        "campaign.experiment_type": "BASE",
    }
    row.update(overrides)
    return row


@pytest.fixture
def account(monkeypatch):
    state = SimpleNamespace(campaigns={"10": _campaign()}, experiments=[], arms=[], metrics=[], queries=[])

    def query(_config, _cid, q):
        state.queries.append(q)
        if "FROM experiment_arm" in q:
            return list(state.arms)
        if "FROM experiment" in q:
            return list(state.experiments)
        if "FROM campaign" in q and "segments.date" in q:
            return list(state.metrics)
        if "FROM campaign" in q:
            ids = q.split("campaign.id", 1)[1]
            return [row for cid, row in state.campaigns.items() if cid in ids]
        raise AssertionError(q)

    monkeypatch.setattr("adloop.ads.gaql.execute_query", query)
    return state


def _running(state, *, status="ENABLED", start=None):
    state.experiments = [{
        "experiment.resource_name": f"customers/{CID}/experiments/900", "experiment.experiment_id": 900,
        "experiment.name": "tCPA 30", "experiment.type": "SEARCH_CUSTOM", "experiment.status": status,
        "experiment.start_date": start or (TODAY - dt.timedelta(days=20)).isoformat(),
        "experiment.end_date": None, "experiment.suffix": " [experiment]",
    }]
    state.arms = [
        {"experiment_arm.experiment": f"customers/{CID}/experiments/900", "experiment_arm.name": "Control",
         "experiment_arm.control": True, "experiment_arm.traffic_split": 50,
         "experiment_arm.campaigns": [f"customers/{CID}/campaigns/10"]},
        {"experiment_arm.experiment": f"customers/{CID}/experiments/900", "experiment_arm.name": "Treatment",
         "experiment_arm.control": False, "experiment_arm.traffic_split": 50,
         "experiment_arm.campaigns": [f"customers/{CID}/campaigns/11"]},
    ]
    state.campaigns["11"] = _campaign("11", **{"campaign.maximize_conversions.target_cpa_micros": 30_000_000,
                                               "campaign.experiment_type": "EXPERIMENT"})


def _draft(config, **kwargs):
    args = dict(customer_id=CID, campaign_id="10", name="tCPA 30", target_cpa=30)
    args.update(kwargs)
    return experiments.draft_experiment(config, **args)


class TestRead:
    def test_arms_bidding_and_results(self, config, account):
        _running(account)
        account.metrics = [
            {"campaign.id": 10, "metrics.impressions": 1000, "metrics.clicks": 100, "metrics.cost_micros": 200_000_000,
             "metrics.conversions": 10, "metrics.conversions_value": 0},
            {"campaign.id": 11, "metrics.impressions": 1000, "metrics.clicks": 110, "metrics.cost_micros": 200_000_000,
             "metrics.conversions": 8, "metrics.conversions_value": 0},
        ]

        result = experiments.get_experiments(config, customer_id=CID)

        e = result["experiments"][0]
        control, treatment = e["arms"]
        assert control["bidding"] == "MAXIMIZE_CONVERSIONS, target CPA 20"
        assert treatment["bidding"] == "MAXIMIZE_CONVERSIONS, target CPA 30"
        assert control["results"]["cpa"] == 20.0 and treatment["results"]["cpa"] == 25.0
        assert e["treatment_vs_control"]["cpa"] == "+25.0%"
        assert "fewer than 30 conversions" in result["insights"][0]

    def test_filter_by_campaign_and_setup_status(self, config, account):
        _running(account, status="SETUP")

        assert experiments.get_experiments(config, customer_id=CID, campaign_id="99")["experiments"] == []
        result = experiments.get_experiments(config, customer_id=CID, campaign_id="10")
        assert "being set up" in result["insights"][0]
        assert "results" not in result["experiments"][0]["arms"][0]


class TestDraft:
    def test_a_target_test_on_the_same_strategy(self, config, account):
        preview = _draft(config, end_date=(TODAY + dt.timedelta(days=30)).isoformat())

        changes = preview["changes"]
        assert preview["operation"] == "create_experiment"
        assert changes["experiment_type"] == "SEARCH_CUSTOM"
        assert changes["control"] == "50%: MAXIMIZE_CONVERSIONS, target CPA 20"
        assert changes["treatment"] == "50%: MAXIMIZE_CONVERSIONS, target CPA 30"
        payload = preview_store.get_plan(preview["plan_id"]).apply_payload()
        assert payload["bidding"]["strategy"] == "MAXIMIZE_CONVERSIONS" and payload["traffic_split"] == 50
        assert "learning" in " ".join(preview["warnings"])

    def test_the_learning_period_is_only_named_for_smart_bidding(self, config, account):
        account.campaigns["10"] = _campaign(**{"campaign.bidding_strategy_type": "TARGET_SPEND",
                                               "campaign.maximize_conversions.target_cpa_micros": 0,
                                               "campaign.target_spend.cpc_bid_ceiling_micros": 5_000_000})

        preview = _draft(config, target_cpa=0, max_cpc=3)

        warnings = " ".join(preview["warnings"])
        assert "learning period" not in warnings and "cost per conversion" in warnings

    def test_the_same_bidding_is_no_experiment(self, config, account):
        result = _draft(config, target_cpa=20)

        assert "same as the control" in result["details"][0]

    def test_one_experiment_per_campaign(self, config, account):
        _running(account)

        result = _draft(config, name="Another")

        assert "already in the experiment" in result["details"][0]

    def test_names_are_unique(self, config, account):
        _running(account, status="HALTED")

        result = _draft(config)

        assert "exists" in result["details"][0]

    @pytest.mark.parametrize("kwargs, fragment", [
        ({"target_cpa": 0}, "Name the change"),
        ({"bidding_strategy": "TARGET_ROAS", "target_cpa": 0}, "TARGET_ROAS needs target_roas"),
        ({"max_cpc": 2}, "max_cpc is the CPC ceiling"),
        ({"traffic_split": 0}, "traffic_split"),
        ({"start_date": "2020-01-01"}, "in the past"),
        ({"end_date": TODAY.isoformat()}, "after the start"),
        ({"suffix": " "}, "suffix is required"),
    ])
    def test_bad_input(self, config, account, kwargs, fragment):
        result = _draft(config, **kwargs)

        assert any(fragment in d for d in result["details"]), result

    def test_only_search_and_display(self, config, account):
        account.campaigns["10"]["campaign.advertising_channel_type"] = "PERFORMANCE_MAX"

        assert "Search and Display" in _draft(config)["error"]

    def test_short_runs_and_uneven_splits_are_pointed_out(self, config, account):
        preview = _draft(config, traffic_split=20, end_date=(TODAY + dt.timedelta(days=7)).isoformat())

        warnings = " ".join(preview["warnings"])
        assert "other than 50/50" in warnings and "7 days is short" in warnings
        assert preview["changes"]["treatment"].startswith("20%")


class _Experiments:
    def __init__(self, fail_schedule=False, fail_remove=False):
        self.requests, self.actions = [], []
        self.fail_schedule, self.fail_remove = fail_schedule, fail_remove

    def mutate_experiments(self, request=None, customer_id=None, operations=None):
        if request is None:
            request = SimpleNamespace(customer_id=customer_id, operations=list(operations), validate_only=False)
        self.requests.append(request)
        if request.operations[0]._pb.WhichOneof("operation") == "remove" and self.fail_remove:
            raise RuntimeError("remove refused")
        return SimpleNamespace(results=[SimpleNamespace(resource_name=f"customers/{CID}/experiments/900")],
                               partial_failure_error=None)

    def schedule_experiment(self, request=None, resource_name=None):
        self.actions.append(("schedule", request or resource_name))
        if self.fail_schedule:
            raise RuntimeError("schedule refused")
        return SimpleNamespace(operation=SimpleNamespace(name="operations/1"))

    def end_experiment(self, request=None, experiment=None):
        self.actions.append(("end", request or experiment))

    def promote_experiment(self, request=None, resource_name=None):
        self.actions.append(("promote", request or resource_name))
        return SimpleNamespace(operation=SimpleNamespace(name="operations/2"))


class _Arms:
    def __init__(self):
        self.requests = []

    # Same keyword arguments as Google's client: a call it would refuse fails here too.
    def mutate_experiment_arms(self, request=None, *, customer_id=None, operations=None):
        if request is None:
            request = SimpleNamespace(customer_id=customer_id, operations=list(operations), validate_only=False)
        self.requests.append(request)
        treatment = SimpleNamespace(in_design_campaigns=[f"customers/{CID}/campaigns/12"])
        return SimpleNamespace(results=[SimpleNamespace(experiment_arm=SimpleNamespace(in_design_campaigns=[])),
                                        SimpleNamespace(experiment_arm=treatment)], partial_failure_error=None)


class _Campaigns:
    def __init__(self):
        self.requests = []

    def mutate_campaigns(self, request=None, customer_id=None, operations=None):
        if request is None:
            request = SimpleNamespace(customer_id=customer_id, operations=list(operations), validate_only=False)
        self.requests.append(request)
        return SimpleNamespace(results=[SimpleNamespace(resource_name="x")], partial_failure_error=None)


def _client(exp=None):
    services = {"ExperimentService": exp or _Experiments(), "ExperimentArmService": _Arms(),
                "CampaignService": _Campaigns()}
    return _FakeClient(services), services


class TestApplyCreate:
    def _payload(self, config, account, **kwargs):
        preview = _draft(config, **kwargs)
        return preview_store.get_plan(preview["plan_id"]).apply_payload()

    def test_the_four_steps(self, config, account):
        client, services = _client()

        result = experiments.apply_create_experiment(client, CID, self._payload(config, account, traffic_split=30))

        experiment = services["ExperimentService"].requests[0].operations[0].create
        assert experiment.type_.name == "SEARCH_CUSTOM" and experiment.status.name == "SETUP"
        assert experiment.suffix == " [experiment]"
        control, treatment = (op.create for op in services["ExperimentArmService"].requests[0].operations)
        assert (control.control, control.traffic_split, list(control.campaigns)) == (
            True, 70, [f"customers/{CID}/campaigns/10"])
        assert (treatment.control, treatment.traffic_split, list(treatment.campaigns)) == (False, 30, [])
        assert services["ExperimentArmService"].requests[0].response_content_type.name == "MUTABLE_RESOURCE"
        update = services["CampaignService"].requests[0].operations[0]
        assert update.update.resource_name == f"customers/{CID}/campaigns/12"
        assert update.update.maximize_conversions.target_cpa_micros == 30_000_000
        assert list(update.update_mask.paths) == ["maximize_conversions.target_cpa_micros"]
        assert services["ExperimentService"].actions == [("schedule", f"customers/{CID}/experiments/900")]
        assert result["status"] == "SCHEDULING" and result["experiment_id"] == "900"

    def test_a_failed_step_removes_the_experiment_again(self, config, account):
        exp = _Experiments(fail_schedule=True)
        client, services = _client(exp)

        with pytest.raises(ValueError, match="removed again"):
            experiments.apply_create_experiment(client, CID, self._payload(config, account))
        assert exp.requests[-1].operations[0].remove == f"customers/{CID}/experiments/900"

    def test_a_failed_cleanup_is_a_partial_apply(self, config, account):
        client, _ = _client(_Experiments(fail_schedule=True, fail_remove=True))

        with pytest.raises(PartialApplyError) as info:
            experiments.apply_create_experiment(client, CID, self._payload(config, account))
        assert info.value.created == {"experiment": [f"customers/{CID}/experiments/900"]}

    def test_the_dry_run_validates_the_experiment_and_skips_what_builds_on_it(self, config, account):
        fake, services = _client()
        client = ValidateOnlyClient(fake)

        result = experiments.apply_create_experiment(client, CID, self._payload(config, account))

        assert result["status"] == "VALIDATED"
        assert services["ExperimentService"].requests[0].validate_only is True
        assert (client.validated_calls, client.skipped_calls) == (1, 1)
        assert services["CampaignService"].requests == [] and services["ExperimentService"].actions == []


class TestEnd:
    def test_end_and_promote(self, config, account):
        _running(account)

        end = experiments.draft_end_experiment(config, customer_id=CID, experiment_id="900")
        promote = experiments.draft_end_experiment(config, customer_id=CID, experiment_id="900", action="promote")

        assert end["operation"] == "end_experiment" and end["requires_double_confirm"] is False
        assert promote["operation"] == "promote_experiment" and promote["requires_double_confirm"] is True
        assert promote["changes"]["treatment_bidding"] == "MAXIMIZE_CONVERSIONS, target CPA 30"
        assert promote["changes"]["base_campaign"] == "Search 10"

    def test_only_running_experiments(self, config, account):
        _running(account, status="HALTED")

        result = experiments.draft_end_experiment(config, customer_id=CID, experiment_id="900")

        assert "HALTED" in result["error"]

    def test_apply_and_dry_run(self, config, account):
        _running(account)
        preview = experiments.draft_end_experiment(config, customer_id=CID, experiment_id="900", action="promote")
        payload = preview_store.get_plan(preview["plan_id"]).apply_payload()
        fake, services = _client()

        dry = ValidateOnlyClient(fake)
        experiments.apply_promote_experiment(dry, CID, payload)
        request = services["ExperimentService"].actions[0][1]
        assert request.validate_only is True and request.resource_name == f"customers/{CID}/experiments/900"
        assert dry.validated_calls == 1

        result = write._dispatch_ads_plan(fake, CID, SimpleNamespace(operation="promote_experiment",
                                                                     apply_payload=lambda: payload))
        assert result["status"] == "PROMOTING"
        end = write._dispatch_ads_plan(fake, CID, SimpleNamespace(operation="end_experiment",
                                                                  apply_payload=lambda: payload))
        assert end["status"] == "ENDED"
        assert services["ExperimentService"].actions[-1] == ("end", f"customers/{CID}/experiments/900")


class TestClientSignatures:
    """The fakes above stand in for Google's clients; the calls must also fit the real ones."""

    @pytest.mark.parametrize("service, method, kwargs", [
        ("experiment_service", "mutate_experiments", {"customer_id", "operations"}),
        ("experiment_arm_service", "mutate_experiment_arms", {"request"}),
        ("campaign_service", "mutate_campaigns", {"customer_id", "operations"}),
        ("experiment_service", "schedule_experiment", {"resource_name"}),
        ("experiment_service", "end_experiment", {"experiment"}),
        ("experiment_service", "promote_experiment", {"resource_name"}),
    ])
    def test_the_real_client_takes_these_arguments(self, service, method, kwargs):
        import importlib
        import inspect

        from adloop.ads.client import GOOGLE_ADS_API_VERSION

        module = importlib.import_module(
            f"google.ads.googleads.{GOOGLE_ADS_API_VERSION}.services.services.{service}.client")
        cls = next(v for k, v in vars(module).items() if k.endswith("ServiceClient") and isinstance(v, type))
        assert kwargs <= set(inspect.signature(getattr(cls, method)).parameters)


class TestTools:
    @pytest.mark.asyncio
    async def test_registered_and_documented(self):
        from adloop.server import mcp

        tools = {t.name: t for t in await mcp.list_tools()}
        assert tools["get_experiments"].annotations.read_only_hint is True
        for name, required in (("draft_experiment", ["campaign_id", "name"]), ("draft_end_experiment", ["experiment_id"])):
            tool = tools[name]
            assert tool.annotations.read_only_hint is False
            assert sorted(tool.parameters["required"]) == required
            assert all(p.get("description") for p in tool.parameters["properties"].values())

    def test_cards_and_annotations(self, config, account):
        from adloop.ga4.suggest import _headline
        from adloop.safety.card_view import card_view

        preview = _draft(config)
        view = str(card_view(preview["changes"], operation="create_experiment", entity_type="campaign"))
        plan = preview_store.get_plan(preview["plan_id"])

        assert "start date" in view
        assert _headline(plan) == ("Google Ads", "Search 10: experiment 'tCPA 30' started")
