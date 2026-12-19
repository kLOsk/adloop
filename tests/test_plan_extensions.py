"""Plan families registered by a host go through confirm_and_apply's gate."""

from __future__ import annotations

import pytest

from adloop.ads.write import confirm_and_apply
from adloop.config import AdLoopConfig, SafetyConfig
from adloop.safety.extensions import family_for, register_plan_family, unregister_plan_family
from adloop.safety.preview import ChangePlan, get_plan, store_plan


@pytest.fixture
def family():
    calls: list[str] = []

    def preflight(config, plan):
        calls.append("preflight")
        if plan.changes.get("stale"):
            raise RuntimeError("The setting changed since the preview.")
        return {"rechecked": True}

    def apply(config, plan):
        calls.append("apply")
        return {"saved": plan.changes["value"]}

    register_plan_family("hostcfg_", label="Host settings", preflight=preflight, apply=apply, ad_account_change=False)
    yield calls
    unregister_plan_family("hostcfg_")


def _config(tmp_path, **safety) -> AdLoopConfig:
    return AdLoopConfig(safety=SafetyConfig(log_file=str(tmp_path / "audit.log"), **safety))


def _plan(**changes) -> ChangePlan:
    plan = ChangePlan(operation="hostcfg_set", entity_type="setting", changes={"value": "x", **changes})
    store_plan(plan)
    return plan


def test_dry_run_rechecks_then_apply_runs_the_host_handler(tmp_path, family):
    config = _config(tmp_path, two_phase_apply=True)
    plan = _plan()

    refused = confirm_and_apply(config, plan_id=plan.plan_id, dry_run=False)
    assert refused["status"] == "DRY_RUN_REQUIRED"
    assert family == []

    dry = confirm_and_apply(config, plan_id=plan.plan_id, dry_run=True)
    assert dry["status"] == "DRY_RUN_SUCCESS"
    assert dry["checks"] == {"rechecked": True}
    assert "Host settings" in dry["note"] and "Host settings" in dry["message"]

    applied = confirm_and_apply(config, plan_id=plan.plan_id, dry_run=False)
    assert applied["status"] == "APPLIED"
    assert applied["result"] == {"saved": "x"}
    assert family == ["preflight", "apply"]
    assert get_plan(plan.plan_id) is None


def test_a_failed_recheck_fails_the_dry_run(tmp_path, family):
    plan = _plan(stale=True)
    result = confirm_and_apply(_config(tmp_path), plan_id=plan.plan_id, dry_run=True)
    assert result["status"] == "DRY_RUN_FAILED"
    assert "changed since the preview" in result["error"]
    assert "re-checked the target against Host settings" in result["message"]


def test_live_changes_off_does_not_force_a_settings_family_into_dry_run(tmp_path, family):
    config = _config(tmp_path, require_dry_run=True)
    plan = _plan()
    confirm_and_apply(config, plan_id=plan.plan_id, dry_run=True)
    assert confirm_and_apply(config, plan_id=plan.plan_id, dry_run=False)["status"] == "APPLIED"


def test_live_changes_off_still_forces_a_family_that_changes_ad_accounts(tmp_path):
    register_plan_family("hostads_", label="Host", preflight=lambda c, p: {}, apply=lambda c, p: {"done": 1})
    try:
        plan = ChangePlan(operation="hostads_x")
        store_plan(plan)
        result = confirm_and_apply(_config(tmp_path, require_dry_run=True), plan_id=plan.plan_id, dry_run=False)
        assert result["status"] == "DRY_RUN_SUCCESS"
        assert result["dry_run_forced_by"] == "config.safety.require_dry_run"
    finally:
        unregister_plan_family("hostads_")


def test_prefixes_are_checked():
    with pytest.raises(ValueError):
        register_plan_family("reddit_", label="x", preflight=lambda c, p: {}, apply=lambda c, p: {})
    with pytest.raises(ValueError):
        register_plan_family("nounderscore", label="x", preflight=lambda c, p: {}, apply=lambda c, p: {})
    assert family_for("update_campaign") is None


def test_a_family_can_say_what_applying_does_on_the_card():
    from adloop.safety.card_view import card_view

    register_plan_family(
        "hostcfg_", label="Host", preflight=lambda c, p: {}, apply=lambda c, p: {},
        effect=lambda op, changes: ("Takes effect at once.", "Gilt sofort."),
    )
    try:
        view = card_view({"value": "x"}, operation="hostcfg_set", entity_type="setting")
        assert view["effect"] == {"en": "Takes effect at once.", "de": "Gilt sofort."}
    finally:
        unregister_plan_family("hostcfg_")
