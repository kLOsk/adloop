"""Conversion value rules (ads/value_rules.py)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from adloop.ads import value_rules
from adloop.ads.validate_only import ValidateOnlyClient
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from tests.test_ads_write import _FakeClient

CID = "1234567890"
RULE = f"customers/{CID}/conversionValueRules/55"
SET = f"customers/{CID}/conversionValueRuleSets/66"


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(ads=AdsConfig(customer_id=CID), safety=SafetyConfig(log_file=str(tmp_path / "audit.log")))


def _rule_row(rule_id="55", **conditions):
    row = {"conversion_value_rule.id": int(rule_id), "conversion_value_rule.resource_name":
           f"customers/{CID}/conversionValueRules/{rule_id}", "conversion_value_rule.status": "ENABLED",
           "conversion_value_rule.action.operation": "MULTIPLY", "conversion_value_rule.action.value": 1.3,
           "conversion_value_rule.geo_location_condition.geo_target_constants": ["geoTargetConstants/2040"],
           "conversion_value_rule.geo_location_condition.geo_match_type": "ANY"}
    row.update(conditions)
    return row


def _set_row(rules=(RULE,), scope="CUSTOMER", campaign=None, dims=("GEO_LOCATION",)):
    return {"conversion_value_rule_set.id": 66, "conversion_value_rule_set.resource_name": SET,
            "conversion_value_rule_set.status": "ENABLED", "conversion_value_rule_set.attachment_type": scope,
            "conversion_value_rule_set.campaign": campaign, "conversion_value_rule_set.dimensions": list(dims),
            "conversion_value_rule_set.conversion_value_rules": list(rules),
            "conversion_value_rule_set.conversion_action_categories": []}


@pytest.fixture
def account(monkeypatch):
    state = SimpleNamespace(
        rules=[], sets=[],
        campaigns=[{"campaign.id": 10, "campaign.name": "Shop", "campaign.status": "ENABLED",
                    "campaign.bidding_strategy_type": "TARGET_ROAS", "campaign.advertising_channel_type": "SEARCH"},
                   {"campaign.id": 11, "campaign.name": "Brand", "campaign.status": "ENABLED",
                    "campaign.bidding_strategy_type": "TARGET_SPEND", "campaign.advertising_channel_type": "SEARCH"}],
    )

    def query(_config, _cid, q):
        if "FROM conversion_value_rule_set" in q:
            return list(state.sets)
        if "FROM conversion_value_rule" in q:
            return list(state.rules)
        if "FROM customer" in q:
            return [{"customer.currency_code": "EUR"}]
        if "FROM geo_target_constant" in q:
            return [{"geo_target_constant.id": g, "geo_target_constant.canonical_name": n}
                    for g, n in ((2040, "Austria"), (2276, "Germany")) if str(g) in q]
        if "FROM user_list" in q:
            return [{"user_list.id": 77, "user_list.name": "Buyers"}] if "77" in q else []
        if "FROM campaign" in q:
            if "campaign.id =" in q:
                cid = q.split("campaign.id =", 1)[1].strip()
                return [c for c in state.campaigns if str(c["campaign.id"]) == cid]
            return list(state.campaigns)
        raise AssertionError(q)

    monkeypatch.setattr("adloop.ads.gaql.execute_query", query)
    return state


def _draft(config, **kwargs):
    return value_rules.draft_conversion_value_rule(config, customer_id=CID, **kwargs)


class TestRead:
    def test_rules_in_their_sets_as_sentences(self, config, account):
        account.rules = [_rule_row(), _rule_row("56", **{"conversion_value_rule.status": "PAUSED"})]
        account.sets = [_set_row()]
        result = value_rules.get_conversion_value_rules(config, customer_id=CID)
        assert result["sets"][0]["scope"] == "account"
        assert result["sets"][0]["rules_in_order"][0]["rule"] == "location Austria: value x1.3"
        assert result["rules_without_set"][0]["rule_id"] == "56"
        assert result["value_bidding_campaigns"] == ["Shop"]
        assert any("change nothing" in i for i in result["insights"])

    def test_empty_account(self, config, account):
        result = value_rules.get_conversion_value_rules(config, customer_id=CID)
        assert result["sets"] == [] and "No value rules" in result["insights"][0]


class TestDraftCreate:
    def test_account_rule_creates_the_set_and_asks_twice(self, config, account):
        preview = _draft(config, scope="account", location_ids=["2040"], multiply_by=1.3)
        assert preview["requires_double_confirm"] is True
        assert preview["changes"]["rule"] == "location Austria: value x1.3"
        assert preview["changes"]["rule_set"] == "new"
        assert any("Shop" in w for w in preview["warnings"])
        payload = preview_store.get_plan(preview["plan_id"]).apply_only_payload["value_rule"]
        assert payload["attachment"] == "CUSTOMER" and payload["dimensions"] == ["GEO_LOCATION"]

    def test_campaign_rule_joins_the_existing_set(self, config, account):
        account.rules = [_rule_row()]
        account.sets = [_set_row(scope="CAMPAIGN", campaign=f"customers/{CID}/campaigns/10")]
        preview = _draft(config, campaign_id="10", location_ids=["2276"], add_value=20)
        assert preview["requires_double_confirm"] is False
        assert preview["changes"]["rule"] == "location Germany: value +20 EUR"
        assert any("first match wins" in w for w in preview["warnings"])
        assert preview_store.get_plan(preview["plan_id"]).apply_only_payload["value_rule"]["set"] == SET

    def test_a_new_condition_type_does_not_fit_the_set(self, config, account):
        account.rules = [_rule_row()]
        account.sets = [_set_row()]
        result = _draft(config, scope="account", devices=["mobile"], multiply_by=1.2)
        assert "condition types" in str(result)

    def test_campaigns_without_value_bidding_only_change_reporting(self, config, account):
        assert any("only changes the reported" in w for w in
                   _draft(config, campaign_id="11", devices=["MOBILE"], multiply_by=1.2)["warnings"])

    @pytest.mark.parametrize("kwargs, fragment", [
        ({"location_ids": ["2040"], "multiply_by": 1.2}, "Name the scope"),
        ({"scope": "account", "multiply_by": 1.2}, "Name a condition"),
        ({"scope": "account", "devices": ["MOBILE"]}, "Name the change"),
        ({"scope": "account", "devices": ["MOBILE"], "multiply_by": 20}, "between 0.5 and 10"),
        ({"scope": "account", "devices": ["PHONE"], "multiply_by": 1.2}, "unknown"),
        ({"scope": "account", "devices": ["MOBILE"], "location_ids": ["2040"], "audience_ids": ["77"],
          "multiply_by": 1.2}, "at most two"),
        ({"scope": "account", "audience_ids": ["99"], "multiply_by": 1.2}, "Unknown audience"),
        ({"campaign_id": "12", "devices": ["MOBILE"], "multiply_by": 1.2}, "not found"),
    ])
    def test_bad_input(self, config, account, kwargs, fragment):
        result = _draft(config, **kwargs)
        assert fragment in str(result) and "plan_id" not in result


class TestDraftChange:
    def test_update_pause_and_remove(self, config, account):
        account.rules = [_rule_row()]
        account.sets = [_set_row()]
        update = _draft(config, action="update", rule_id="55", multiply_by=2.5)
        assert update["requires_double_confirm"] is True
        assert update["changes"]["rule_after"] == "location Austria: value x2.5"
        assert _draft(config, action="pause", rule_id="55")["changes"]["action"] == "pause"
        remove = _draft(config, action="remove", rule_id="55")
        assert remove["requires_double_confirm"] is True
        assert any("set is removed with it" in w for w in remove["warnings"])

    def test_refusals(self, config, account):
        account.rules = [_rule_row()]
        assert "not found" in str(_draft(config, action="remove", rule_id="99"))
        assert "already enabled" in str(_draft(config, action="enable", rule_id="55"))
        assert "cannot be changed" in str(_draft(config, action="update", rule_id="55", devices=["MOBILE"],
                                                multiply_by=1.5))


class _Search:
    def __init__(self, sets, rules):
        self.sets, self.rules, self.requests = sets, rules, []

    def search(self, customer_id, query):
        if "FROM conversion_value_rule_set" in query:
            return [SimpleNamespace(conversion_value_rule_set=SimpleNamespace(
                conversion_value_rules=list(self.sets.get(SET, [])), status=2))] if SET in self.sets else []
        rule = self.rules.get(RULE)
        if rule is None:
            return []
        return [SimpleNamespace(conversion_value_rule=SimpleNamespace(
            status=SimpleNamespace(name=rule["status"]),
            action=SimpleNamespace(operation=SimpleNamespace(name=rule["operation"]), value=rule["value"])))]

    def mutate(self, request=None, **kwargs):
        assert not kwargs
        self.requests.append(request)
        result = SimpleNamespace(conversion_value_rule_result=SimpleNamespace(
            resource_name=f"customers/{CID}/conversionValueRules/88"))
        return SimpleNamespace(mutate_operation_responses=[result])


class _Campaigns:
    def campaign_path(self, cid, campaign_id):
        return f"customers/{cid}/campaigns/{campaign_id}"


def _client(sets=None, rules=None):
    ads = _Search(sets or {}, rules or {})
    return _FakeClient({"GoogleAdsService": ads, "CampaignService": _Campaigns()}), ads


def _ops(request):
    return [type(o).pb(o).WhichOneof("operation") for o in request.mutate_operations]


class TestApply:
    def test_create_with_a_new_campaign_set_in_one_request(self, config, account):
        plan = preview_store.get_plan(_draft(config, campaign_id="10", devices=["MOBILE"], multiply_by=1.5)["plan_id"])
        client, ads = _client()
        result = value_rules.apply_conversion_value_rule(client, CID, plan.apply_only_payload)
        assert result["rule_id"] == "88"
        request = ads.requests[0]
        assert _ops(request) == ["conversion_value_rule_operation", "conversion_value_rule_set_operation"]
        rule = request.mutate_operations[0].conversion_value_rule_operation.create
        new_set = request.mutate_operations[1].conversion_value_rule_set_operation.create
        assert rule.action.operation.name == "MULTIPLY" and rule.action.value == 1.5
        assert [d.name for d in rule.device_condition.device_types] == ["MOBILE"]
        assert list(new_set.conversion_value_rules) == [rule.resource_name]
        assert new_set.attachment_type.name == "CAMPAIGN" and new_set.campaign.endswith("/campaigns/10")
        assert [d.name for d in new_set.dimensions] == ["DEVICE"]

    def test_create_appends_to_the_set_and_refuses_a_changed_set(self, config, account):
        account.rules = [_rule_row()]
        account.sets = [_set_row()]
        plan = preview_store.get_plan(_draft(config, scope="account", location_ids=["2276"], multiply_by=1.1)["plan_id"])
        client, ads = _client(sets={SET: [RULE]})
        value_rules.apply_conversion_value_rule(client, CID, plan.apply_only_payload)
        update = ads.requests[0].mutate_operations[1].conversion_value_rule_set_operation
        assert list(update.update.conversion_value_rules)[0] == RULE
        assert list(update.update_mask.paths) == ["conversion_value_rules"]

        client, _ = _client(sets={SET: [RULE, f"customers/{CID}/conversionValueRules/57"]})
        with pytest.raises(ValueError, match="changed after the preview"):
            value_rules.apply_conversion_value_rule(client, CID, plan.apply_only_payload)

    def test_removing_the_last_rule_removes_the_set_first(self, config, account):
        account.rules = [_rule_row()]
        account.sets = [_set_row()]
        plan = preview_store.get_plan(_draft(config, action="remove", rule_id="55")["plan_id"])
        client, ads = _client(sets={SET: [RULE]}, rules={RULE: {"status": "ENABLED", "operation": "MULTIPLY",
                                                                 "value": 1.3}})
        value_rules.apply_conversion_value_rule(client, CID, plan.apply_only_payload)
        ops = ads.requests[0].mutate_operations
        assert ops[0].conversion_value_rule_set_operation.remove == SET
        assert ops[1].conversion_value_rule_operation.remove == RULE

    def test_update_masks_only_what_changes_and_the_dry_run_validates_it(self, config, account):
        account.rules = [_rule_row()]
        account.sets = [_set_row()]
        plan = preview_store.get_plan(_draft(config, action="pause", rule_id="55")["plan_id"])
        fake, ads = _client(sets={SET: [RULE]}, rules={RULE: {"status": "ENABLED", "operation": "MULTIPLY",
                                                               "value": 1.3}})
        client = ValidateOnlyClient(fake)
        assert value_rules.apply_conversion_value_rule(client, CID, plan.apply_only_payload) == {"validated": True}
        op = ads.requests[0].mutate_operations[0].conversion_value_rule_operation
        assert list(op.update_mask.paths) == ["status"] and op.update.status.name == "PAUSED"
        assert ads.requests[0].validate_only is True

    def test_a_changed_rule_is_not_overwritten(self, config, account):
        account.rules = [_rule_row()]
        account.sets = [_set_row()]
        plan = preview_store.get_plan(_draft(config, action="update", rule_id="55", multiply_by=1.5)["plan_id"])
        client, _ = _client(sets={SET: [RULE]}, rules={RULE: {"status": "ENABLED", "operation": "MULTIPLY",
                                                              "value": 1.8}})
        with pytest.raises(ValueError, match="changed after the preview"):
            value_rules.apply_conversion_value_rule(client, CID, plan.apply_only_payload)


def test_tools_are_registered_and_described():
    import asyncio

    from adloop.server import mcp

    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert tools["get_conversion_value_rules"].annotations.read_only_hint is True
    draft = tools["draft_conversion_value_rule"]
    assert draft.annotations.read_only_hint is False
    assert all(p.get("description") for p in draft.parameters["properties"].values())


def test_card_and_annotation(config, account):
    from adloop.ga4.suggest import _headline
    from adloop.safety.card_view import card_view

    preview = _draft(config, campaign_id="10", devices=["MOBILE"], multiply_by=1.5)
    plan = preview_store.get_plan(preview["plan_id"])
    view = card_view(preview["changes"], operation=plan.operation, entity_type=plan.entity_type)
    assert "new value" in view["effect"]["en"]
    assert _headline(plan) == ("Google Ads", "conversion value rule created: device mobile: value x1.5")
