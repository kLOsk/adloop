"""The audit log names the campaigns and ad groups a plan holds only by ID."""

import json
from unittest.mock import patch

import pytest

from adloop.ads import write
from adloop.config import AdLoopConfig, SafetyConfig
from adloop.safety import preview as preview_store
from adloop.safety.approval import plan_names
from adloop.safety.preview import ChangePlan, InMemoryPlanStore


@pytest.fixture(autouse=True)
def _store():
    preview_store.set_plan_store(InMemoryPlanStore())
    yield
    preview_store.set_plan_store(InMemoryPlanStore())


@pytest.fixture
def config(tmp_path):
    return AdLoopConfig(safety=SafetyConfig(log_file=str(tmp_path / "audit.log"), require_dry_run=False))


def _plan(operation="add_keywords", entity_type="keyword", entity_id="", platform="", **changes):
    return ChangePlan(operation=operation, entity_type=entity_type, entity_id=entity_id,
                      customer_id="1234567890", platform=platform, changes=changes)


def _names(config, plan, answers):
    """plan_names with ``answers`` as {resource: rows}, plus the queries it sent."""
    sent = []

    def fake(_config, _customer_id, query):
        sent.append(query)
        return next(rows for resource, rows in answers.items() if f"FROM {resource} " in query)

    with patch("adloop.ads.gaql.execute_query", side_effect=fake):
        return plan_names(config, plan), sent


GROUP = {"campaign.id": 9, "campaign.name": "Brand", "ad_group.id": 5, "ad_group.name": "Shoes"}


def _entries(tmp_path):
    return [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines()]


def test_an_ad_group_id_gets_its_own_and_its_campaigns_name(config):
    names, sent = _names(config, _plan(ad_group_id="5"), {"ad_group": [GROUP]})
    assert names == {"campaign": {"9": "Brand"}, "ad_group": {"5": "Shoes"}}
    assert len(sent) == 1


def test_every_campaign_of_a_list_is_named(config):
    rows = [{"campaign.id": 1, "campaign.name": "A"}, {"campaign.id": 2, "campaign.name": "B"}]
    names, _ = _names(config, _plan("attach_shared_set_to_campaigns", "campaign_shared_set", "77",
                                    shared_set_id="77", campaign_ids=["1", "2"]), {"campaign": rows})
    assert names == {"campaign": {"1": "A", "2": "B"}}


def test_campaigns_outside_the_ad_groups_are_read_too(config):
    names, sent = _names(config, _plan(campaign_ids=["9", "10"], ad_group_ids=["5"]),
                         {"ad_group": [GROUP], "campaign": [{"campaign.id": 10, "campaign.name": "Generic"}]})
    assert names == {"campaign": {"9": "Brand", "10": "Generic"}, "ad_group": {"5": "Shoes"}}
    assert "campaign.id IN (10)" in sent[1]


def test_a_renamed_ad_group_keeps_the_name_it_had(config):
    names, _ = _names(config, _plan("update_ad_group", "ad_group", "5", ad_group_id="5", ad_group_name="Boots"),
                      {"ad_group": [GROUP]})
    assert names == {"campaign": {"9": "Brand"}, "ad_group": {"5": "Shoes"}}


@pytest.mark.parametrize("entity_type, entity_id, resource", [
    ("campaign_asset", "9~44~SITELINK", "campaign"),
    ("ad_group_asset", "5~44~CALLOUT", "ad_group"),
    ("campaign", "9", "campaign"),
])
def test_an_id_only_in_the_target_is_named(config, entity_type, entity_id, resource):
    rows = [GROUP] if resource == "ad_group" else [{"campaign.id": 9, "campaign.name": "Brand"}]
    names, _ = _names(config, _plan("remove_entity", entity_type, entity_id, action="remove"), {resource: rows})
    assert names["campaign"] == {"9": "Brand"}


@pytest.mark.parametrize("plan", [
    _plan("pause_entity", "campaign", "9", entity_name="Brand"),
    _plan("update_bid_adjustments", "campaign", "9", campaign_id="9", campaign_name="Brand"),
    _plan("pause_entity", "ad", "77", target_status="PAUSED"),
    _plan("remove_entity", "asset", "44", action="remove"),
    _plan("create_campaign", "campaign", "", campaign_name="Launch"),
    _plan("reddit_update_campaign", "campaign", "9", platform="reddit", campaign_id="9"),
    _plan("remove_entity", "campaign_asset", "9 OR 1=1~4~SITELINK"),
])
def test_plans_that_need_no_name_send_no_query(config, plan):
    names, sent = _names(config, plan, {})
    assert (names, sent) == ({}, [])


def test_the_dry_run_and_the_apply_log_the_names_and_leave_the_changes_alone(config, tmp_path, monkeypatch):
    plan = _plan(ad_group_id="5", keywords=[{"text": "boots", "match_type": "EXACT"}])
    preview_store.store_plan(plan)
    monkeypatch.setattr(write, "_execute_plan", lambda *_a: {"resource_names": []})
    with patch("adloop.ads.gaql.execute_query", return_value=[GROUP]):
        write.confirm_and_apply(config, plan_id=plan.plan_id, dry_run=True)
        assert write.confirm_and_apply(config, plan_id=plan.plan_id, dry_run=False)["status"] == "APPLIED"
    entries = _entries(tmp_path)
    assert [e["dry_run"] for e in entries] == [True, False]
    for entry in entries:
        assert entry["names"] == {"campaign": {"9": "Brand"}, "ad_group": {"5": "Shoes"}}
        assert entry["changes"] == {"ad_group_id": "5", "keywords": [{"text": "boots", "match_type": "EXACT"}]}


def test_a_failed_lookup_stops_nothing_and_adds_no_key(config, tmp_path):
    # conftest makes every GAQL query raise.
    plan = _plan(ad_group_id="5", keywords=[])
    preview_store.store_plan(plan)
    assert write.confirm_and_apply(config, plan_id=plan.plan_id, dry_run=True)["status"] == "DRY_RUN_SUCCESS"
    assert "names" not in _entries(tmp_path)[0]


def test_a_failed_apply_and_a_blocked_plan_are_named_too(config, tmp_path, monkeypatch):
    plan = _plan(ad_group_id="5", keywords=[])
    preview_store.store_plan(plan)

    def fail(*_a):
        raise RuntimeError("Google said no")

    monkeypatch.setattr(write, "_execute_plan", fail)
    with patch("adloop.ads.gaql.execute_query", return_value=[GROUP]):
        write.confirm_and_apply(config, plan_id=plan.plan_id, dry_run=False)
        config.safety.blocked_operations = ["add_keywords"]
        assert write.confirm_and_apply(config, plan_id=plan.plan_id, dry_run=False)["status"] == "BLOCKED"
    assert [(e["result"], e["names"]["ad_group"]) for e in _entries(tmp_path)] == [
        ("error", {"5": "Shoes"}), ("blocked", {"5": "Shoes"})]
