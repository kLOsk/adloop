"""Device and demographic bid adjustments on a Google Ads ad group (ads/ad_group_bids.py)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from adloop.ads import ad_group_bids, write
from adloop.ads.validate_only import ValidateOnlyClient
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from tests.test_ads_write import _FakeClient
from tests.test_bids import _Mutate

CID = "1234567890"
AD_GROUP = "200364807525"


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(ads=AdsConfig(customer_id=CID), safety=SafetyConfig(log_file=str(tmp_path / "audit.log")))


def _state(strategy="MANUAL_CPC", *, devices=None, demographics=None, campaign_off=(), target_cpa=False):
    """An ad group as _ad_group_state reads it: devices present without an adjustment, no demographics."""
    demo = {k: {} for k in ad_group_bids.DIMENSIONS}
    demo.update(demographics or {})
    return {
        "ad_group_id": AD_GROUP, "ad_group_name": "Google Ads MCP", "ad_group_status": "ENABLED",
        "campaign_id": "24455194972", "campaign_name": "Search | DACH", "campaign_status": "ENABLED",
        "channel": "SEARCH", "bidding_strategy": strategy, "has_target_cpa": target_cpa,
        "devices": devices if devices is not None else {
            "DESKTOP": {"criterion_id": "30000", "bid_modifier": None},
            "MOBILE": {"criterion_id": "30001", "bid_modifier": None},
            "TABLET": {"criterion_id": "30002", "bid_modifier": None}},
        "demographics": demo, "campaign_devices_off": list(campaign_off),
    }


@pytest.fixture
def group(monkeypatch):
    holder = SimpleNamespace(state=_state())
    monkeypatch.setattr(ad_group_bids, "_state", lambda *_a: holder.state)
    return holder


def _draft(config, *adjustments):
    return ad_group_bids.draft_ad_group_bid_adjustments(config, customer_id=CID, ad_group_id=AD_GROUP,
                                                        adjustments=list(adjustments))


def _payload(preview):
    return preview_store.get_plan(preview["plan_id"]).apply_only_payload


class TestDraft:
    def test_an_unset_device_row_is_created_and_an_age_adds_the_full_set(self, config, group):
        preview = _draft(config, {"device": "mobile", "adjustment_pct": -20}, {"age_range": "18_24", "adjustment_pct": 25})
        assert preview["operation"] == "update_ad_group_bid_adjustments"
        assert preview["changes"]["adjustments"] == [
            {"what": "device", "name": "MOBILE", "current_adjustment": "no adjustment", "adjustment": "-20%"},
            {"what": "age", "name": "AGE_RANGE_18_24", "current_adjustment": "no adjustment", "adjustment": "+25%"}]
        payload = _payload(preview)
        # The report lists a MOBILE row without a modifier; Google cannot update
        # such a row (RESOURCE_NOT_FOUND, seen live), so it is created.
        assert payload["device_updates"] == []
        assert payload["device_creates"] == [{"device": "MOBILE", "bid_modifier": 0.8}]
        # Every age range, so the ad group still reaches every age; only 18-24 bids more.
        creates = payload["criterion_creates"]
        assert [c["value"] for c in creates] == list(ad_group_bids.DIMENSIONS["age_range"][1])
        assert [c["bid_modifier"] for c in creates if c["bid_modifier"]] == [1.25]
        assert payload["expected"]["empty_dimensions"] == ["age_range"]
        assert any("reach unchanged" in w for w in preview["warnings"])

    def test_excluded_groups_stay_out_of_the_full_set_and_cannot_be_adjusted(self, config, group):
        group.state = _state(demographics={"gender": {"UNDETERMINED": {"criterion_id": "7", "negative": True, "bid_modifier": None}}})
        preview = _draft(config, {"gender": "FEMALE", "adjustment_pct": 10})
        assert [c["value"] for c in _payload(preview)["criterion_creates"]] == ["FEMALE", "MALE"]
        refused = _draft(config, {"gender": "UNDETERMINED", "adjustment_pct": 10})
        assert "is excluded in this ad group" in str(refused)

    def test_a_narrowed_dimension_only_changes_its_own_groups(self, config, group):
        group.state = _state(demographics={"age_range": {
            "AGE_RANGE_25_34": {"criterion_id": "503002", "negative": False, "bid_modifier": None},
            "AGE_RANGE_35_44": {"criterion_id": "503003", "negative": False, "bid_modifier": 1.1}}})
        preview = _draft(config, {"age_range": "AGE_RANGE_35_44", "adjustment_pct": 30})
        assert _payload(preview)["criterion_updates"] == [{"criterion_id": "503003", "bid_modifier": 1.3}]
        assert _payload(preview)["criterion_creates"] == []
        widen = _draft(config, {"age_range": "AGE_RANGE_18_24", "adjustment_pct": 10})
        assert "would widen its reach" in str(widen)

    def test_smart_bidding_rules(self, config, group):
        group.state = _state("MAXIMIZE_CONVERSIONS")
        assert "does not use age adjustments" in str(_draft(config, {"age_range": "18_24", "adjustment_pct": 10}))
        assert "only device adjustment Google uses" in str(_draft(config, {"device": "MOBILE", "adjustment_pct": -20}))
        off = _draft(config, {"device": "TABLET", "adjustment_pct": -100})
        assert off["requires_double_confirm"] is True
        group.state = _state("TARGET_CPA", target_cpa=True)
        cpa = _draft(config, {"device": "MOBILE", "adjustment_pct": -20})
        assert any("changes the CPA target" in w for w in cpa["warnings"])

    def test_ranges_caps_all_devices_off_and_campaign_level_kinds(self, config, group):
        bad = _draft(config, {"age_range": "18_24", "adjustment_pct": -100}, {"device": "WATCH", "adjustment_pct": 5},
                     {"geo_target_id": "2276", "adjustment_pct": 5})
        text = str(bad)
        assert "between -90 and 900" in text and "device must be one of" in text and "campaign level" in text
        assert "exceeds maximum" in str(_draft(config, {"device": "MOBILE", "adjustment_pct": 150}))
        everything = _draft(config, *({"device": d, "adjustment_pct": -100} for d in ("DESKTOP", "MOBILE", "TABLET")))
        assert "could not serve" in str(everything)
        group.state = _state(campaign_off=["TABLET"])
        unused = _draft(config, {"device": "TABLET", "adjustment_pct": 20})
        assert any("not used" in w for w in unused["warnings"])

    def test_a_device_with_an_adjustment_is_updated_in_place(self, config, group):
        group.state = _state(devices={"MOBILE": {"criterion_id": "30001", "bid_modifier": 1.1}})
        payload = _payload(_draft(config, {"device": "MOBILE", "adjustment_pct": -20}))
        assert payload["device_updates"] == [{"criterion_id": "30001", "bid_modifier": 0.8}]
        assert payload["device_creates"] == []

    def test_a_missing_device_row_is_created(self, config, group):
        group.state = _state(devices={})
        preview = _draft(config, {"device": "CONNECTED_TV", "adjustment_pct": -100})
        assert _payload(preview)["device_creates"] == [{"device": "CONNECTED_TV", "bid_modifier": 0.0}]


class TestApply:
    def _client(self):
        criteria, modifiers = _Mutate("mutate_ad_group_criteria"), _Mutate("mutate_ad_group_bid_modifiers")
        # Creates carry no update.resource_name; the fake reads it anyway (empty).
        return _FakeClient({"AdGroupCriterionService": criteria, "AdGroupBidModifierService": modifiers}), criteria, modifiers

    def test_operations_carry_the_right_resources_and_enums(self, config, group, monkeypatch):
        preview = _draft(config, {"device": "MOBILE", "adjustment_pct": -20}, {"gender": "FEMALE", "adjustment_pct": 15})
        monkeypatch.setattr(ad_group_bids, "_ad_group_state", lambda *_a: _state())
        client, criteria, modifiers = self._client()
        changes = preview_store.get_plan(preview["plan_id"]).apply_payload()
        result = ad_group_bids.apply_ad_group_bid_adjustments(client, CID, changes)
        assert result == {"ad_group_id": AD_GROUP, "criteria": 3, "device_modifiers": 1}
        ops = criteria.requests[0].operations
        assert [op.create.ad_group for op in ops] == [f"customers/{CID}/adGroups/{AD_GROUP}"] * 3
        assert [op.create.gender.type_.name for op in ops] == ["FEMALE", "MALE", "UNDETERMINED"]
        assert [round(op.create.bid_modifier, 2) for op in ops] == [1.15, 0.0, 0.0]  # unset reads as 0.0
        (device,) = modifiers.requests[0].operations
        assert device.create.ad_group == f"customers/{CID}/adGroups/{AD_GROUP}"
        assert device.create.device.type_.name == "MOBILE"
        assert round(device.create.bid_modifier, 2) == 0.8

    def test_a_dry_run_failure_never_claims_part_was_applied(self, config, group, monkeypatch):
        preview = _draft(config, {"device": "MOBILE", "adjustment_pct": -20}, {"gender": "FEMALE", "adjustment_pct": 15})
        monkeypatch.setattr(ad_group_bids, "_ad_group_state", lambda *_a: _state())
        inner, _, modifiers = self._client()

        def refuse(**_kwargs):
            raise RuntimeError("RESOURCE_NOT_FOUND")

        modifiers.mutate_ad_group_bid_modifiers = refuse
        with pytest.raises(RuntimeError, match="RESOURCE_NOT_FOUND"):
            ad_group_bids.apply_ad_group_bid_adjustments(
                ValidateOnlyClient(inner), CID, preview_store.get_plan(preview["plan_id"]).apply_payload())

    def test_a_change_after_the_preview_is_refused(self, config, group, monkeypatch):
        preview = _draft(config, {"age_range": "18_24", "adjustment_pct": 25})
        moved = _state(demographics={"age_range": {"AGE_RANGE_18_24": {"criterion_id": "1", "negative": False, "bid_modifier": None}}})
        monkeypatch.setattr(ad_group_bids, "_ad_group_state", lambda *_a: moved)
        client, criteria, _ = self._client()
        with pytest.raises(ValueError, match="changed in Google Ads after the preview"):
            ad_group_bids.apply_ad_group_bid_adjustments(client, CID, preview_store.get_plan(preview["plan_id"]).apply_payload())
        assert criteria.requests == []

    def test_the_dry_run_validates_only_and_the_operation_is_dispatched(self, config, group, monkeypatch):
        preview = _draft(config, {"device": "MOBILE", "adjustment_pct": -20})
        monkeypatch.setattr(ad_group_bids, "_ad_group_state", lambda *_a: _state())
        inner, _, modifiers = self._client()
        plan = preview_store.get_plan(preview["plan_id"])
        write._dispatch_ads_plan(ValidateOnlyClient(inner), CID, plan)
        assert modifiers.requests[0].validate_only is True
