"""Radius targets: read, create, replace, and never left active without a word.

Plans run through ``confirm_and_apply(dry_run=True)`` with real protos and the
real validate-only wrapper; only the services are fakes.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tests.test_campaign_geo_exclude_schedule import _Client, _location_row, _Service

from adloop.ads import bids, campaign_settings, locations, write
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from adloop.safety.card_view import card_view

CAMPAIGN = "1001"
SHOP = {"radius": 20, "city": "Berlin", "postal_code": "10117", "street_address": "Unter den Linden 77",
        "country_code": "de"}
SHOP_TEXT = "20 km around Unter den Linden 77, 10117 Berlin, DE"
P = "campaign_criterion.proximity."


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(
        ads=AdsConfig(customer_id="1234567890"),
        safety=SafetyConfig(log_file=str(tmp_path / "audit.log"), max_daily_budget=500),
    )


@pytest.fixture
def client(monkeypatch):
    fake = _Client()
    fake.radius_rows = []

    class _WithRadius(_Service):
        def search(self, *, customer_id, query):
            if "campaign_criterion.type = 'PROXIMITY'" in query:
                return iter(fake.radius_rows)
            return super().search(customer_id=customer_id, query=query)

    fake.get_service = lambda name, *_a, **_k: _WithRadius(fake, name)
    monkeypatch.setattr("adloop.ads.client.get_ads_client", lambda _cfg: fake)
    monkeypatch.setattr(
        write, "_validate_with_google", lambda cfg, plan: write._execute_plan(cfg, plan, validate_only=True))
    return fake


def _radius(criterion_id="901", radius=20.0, unit="KILOMETERS", modifier=None, **address):
    address = address or {"street_address": "Unter den Linden 77", "postal_code": "10117",
                          "city_name": "Berlin", "country_code": "DE"}
    return {
        "campaign_criterion.type": "PROXIMITY", "campaign_criterion.criterion_id": int(criterion_id),
        "campaign_criterion.bid_modifier": modifier,
        P + "radius": radius, P + "radius_units": unit,
        P + "geo_point.latitude_in_micro_degrees": 52517000, P + "geo_point.longitude_in_micro_degrees": 13380000,
        **{f"{P}address.{key}": value for key, value in address.items()},
    }


def _place(geo_id):
    return {"campaign_criterion.type": "LOCATION", "campaign_criterion.negative": False,
            "campaign_criterion.location.geo_target_constant": f"geoTargetConstants/{geo_id}"}


GROUP = {"campaign_criterion.type": "LOCATION_GROUP"}


def _account(monkeypatch, client, *rows):
    """The campaign's criteria, for the draft and for the apply."""
    def execute_query(_config, _cid, query):
        if "'PROXIMITY'" in query:
            return list(rows)
        return []

    monkeypatch.setattr("adloop.ads.gaql.execute_query", execute_query)
    client.target_rows = [
        _location_row(row["campaign_criterion.location.geo_target_constant"].rsplit("/", 1)[-1])
        for row in rows if row["campaign_criterion.type"] == "LOCATION"]
    client.radius_rows = [_live(row["campaign_criterion.criterion_id"])
                          for row in rows if row["campaign_criterion.type"] == "PROXIMITY"]


def _live(criterion_id):
    return SimpleNamespace(campaign_criterion=SimpleNamespace(
        criterion_id=criterion_id,
        resource_name=f"customers/1234567890/campaignCriteria/{CAMPAIGN}~{criterion_id}"))


def _draft(config, **kwargs):
    return write.draft_campaign(config, customer_id="1234567890", campaign_name="Search", daily_budget=20,
                                bidding_strategy="MAXIMIZE_CONVERSIONS", **kwargs)


def _update(config, **kwargs):
    return write.update_campaign(config, customer_id="1234567890", campaign_id=CAMPAIGN, **kwargs)


def _dry_run(config, preview):
    assert "plan_id" in preview, preview
    return write.confirm_and_apply(config, plan_id=preview["plan_id"], dry_run=True)


def _sent(config, client, preview):
    """(removed criterion ids, created radius targets, created geo ids)."""
    result = _dry_run(config, preview)
    assert result["status"] == "DRY_RUN_SUCCESS", result
    created = client.created()
    return (
        [name.rsplit("~", 1)[-1] for name in client.removed()],
        [c.proximity for c in created if c.proximity.radius],
        [c.location.geo_target_constant.rsplit("/", 1)[-1] for c in created if c.location.geo_target_constant],
    )


class TestInput:
    @pytest.mark.parametrize("item, message", [
        ("Berlin", "must be an object"),
        ({**SHOP, "radius": 0}, "above 0"),
        ({**SHOP, "radius": True}, "above 0"),
        ({**SHOP, "radius": "nan"}, "above 0"),
        ({**SHOP, "radius": 0.5}, "at least 1 km"),
        ({**SHOP, "radius": 0.5, "unit": "miles"}, "at least 1 km"),
        ({**SHOP, "radius": 801}, "at most 800 km"),
        ({**SHOP, "radius": 501, "unit": "miles"}, "at most 800 km or 500 miles"),
        ({**SHOP, "unit": "yards"}, "unit must be km or miles"),
        ({**SHOP, "negative": True}, "unknown fields ['negative']"),
        ({**SHOP, "latitude": 52.5, "longitude": 13.4}, "not both"),
        ({"radius": 20}, "pass an address"),
        ({"radius": 20, "latitude": 52.5}, "longitude must be"),
        ({"radius": 20, "latitude": 91, "longitude": 13.4}, "latitude must be"),
        ({"radius": 20, "city": "Berlin"}, "country_code is required"),
        ({"radius": 20, "city": "Berlin", "country_code": "Germany"}, "country_code is required"),
        ({"radius": 20, "street_address": "Main St 1", "country_code": "US"}, "needs a city or a postal_code"),
    ])
    def test_what_is_refused(self, config, item, message):
        result = _draft(config, radius_targets=[item])
        assert any(message in detail for detail in result["details"]), result

    @pytest.mark.parametrize("item, text", [
        (SHOP, SHOP_TEXT),
        ({"radius": "12.5", "unit": "Miles", "city": "Tampa", "province_code": "US-FL", "country_code": "us"},
         "12.5 miles around Tampa US-FL, US"),
        ({"radius": 0.63, "unit": "mi", "latitude": 52.5170361, "longitude": 13.3888599},
         "0.63 miles around 52.517036, 13.38886"),
        ({"radius": 5, "latitude": 0, "longitude": 0}, "5 km around 0.0, 0.0"),
    ])
    def test_how_it_reads(self, item, text):
        (target,), errors = locations.normalize_radius_targets([item, dict(item)])  # the repeat is dropped
        assert errors == []
        assert locations.radius_text(target) == text

    def test_more_than_google_allows(self):
        many = [{"radius": 5, "latitude": 10, "longitude": i / 10} for i in range(501)]
        assert "at most 500 radius targets" in locations.normalize_radius_targets(many)[1][0]


class TestDraftCampaign:
    def test_a_radius_can_be_the_only_location(self, config, client):
        preview = _draft(config, radius_targets=[SHOP], location_option="PRESENCE")
        assert preview["changes"]["radius_targets"] == [SHOP_TEXT]
        assert preview["changes"]["geo_target_ids"] == []
        assert "radius_create" not in preview["changes"]
        assert not any("add up" in w or "PRESENCE" in w for w in preview.get("warnings", []))
        _, (proximity,), geos = _sent(config, client, preview)
        assert geos == []
        assert proximity.radius == 20
        assert proximity.radius_units == client.enums.ProximityRadiusUnitsEnum.KILOMETERS
        assert proximity.address.street_address == "Unter den Linden 77"
        assert (proximity.address.city_name, proximity.address.postal_code) == ("Berlin", "10117")
        assert proximity.address.country_code == "DE"
        # Without a point Google looks the address up.
        assert not proximity._pb.HasField("geo_point")

    def test_coordinates_go_as_micro_degrees(self, config, client):
        preview = _draft(config, radius_targets=[{"radius": 5, "unit": "miles", "latitude": 52.517036,
                                                  "longitude": -13.38886}])
        _, (proximity,), _ = _sent(config, client, preview)
        assert proximity.radius_units == client.enums.ProximityRadiusUnitsEnum.MILES
        assert proximity.geo_point.latitude_in_micro_degrees == 52517036
        assert proximity.geo_point.longitude_in_micro_degrees == -13388860
        assert not proximity._pb.HasField("address")

    def test_a_country_beside_the_radius_and_the_default_reach_are_named(self, config, client):
        warnings = _draft(config, geo_target_ids=["2276"], radius_targets=[SHOP])["warnings"]
        assert any("limits nothing" in w and "leave geo_target_ids out" in w for w in warnings)
        assert any("location_option='PRESENCE'" in w for w in warnings)

    def test_neither_is_refused(self, config):
        assert any("or an area around an address with radius_targets" in d
                   for d in _draft(config, radius_targets=[])["details"])

    def test_demand_gen_does_not_take_it(self, config):
        result = _draft(config, channel_type="DEMAND_GEN", geo_target_ids=["2276"], radius_targets=[SHOP])
        assert "radius_targets" in str(result) and "error" in result

    def test_results_are_sorted_by_kind(self, monkeypatch):
        class _Mutating(_Service):
            def mutate(self, *, customer_id, mutate_operations):
                return SimpleNamespace(mutate_operation_responses=[f"r{i}" for i in range(len(mutate_operations))])

        fake = _Client()
        fake.get_service = lambda name, *_a, **_k: _Mutating(fake, name)
        monkeypatch.setattr(write, "_extract_resource_name", lambda response: response)
        (target,), _ = locations.normalize_radius_targets([SHOP])
        results = write._apply_create_campaign(fake, "1", {
            "campaign_name": "C", "daily_budget": 1, "bidding_strategy": "MAXIMIZE_CONVERSIONS",
            "channel_type": "SEARCH", "ad_group_name": "A", "geo_target_ids": ["1"], "language_ids": [],
            "radius_targets": [SHOP_TEXT], "radius_create": [target], "geo_exclude_ids": ["3"],
        })
        assert results["geo_targets"] == ["r3"]
        assert results["radius_targets"] == ["r4"]
        assert results["geo_excludes"] == ["r5"]


class TestUpdateCampaign:
    def test_new_places_say_that_the_radius_stays(self, config, client, monkeypatch):
        """The fault this module fixes: the radius stayed active and nobody was told."""
        _account(monkeypatch, client, _place("2276"), _radius())
        preview = _update(config, geo_target_ids=["2040"])
        assert preview["changes"]["kept_radius_targets"] == [SHOP_TEXT]
        assert preview["changes"]["current_geo_target_ids"] == ["2276"]
        assert any(SHOP_TEXT in w and "stays active" in w for w in preview["warnings"])
        assert _sent(config, client, preview) == (["2276"], [], ["2040"])

    def test_that_sentence_has_to_be_true_when_it_is_applied(self, config, client, monkeypatch):
        _account(monkeypatch, client, _place("2276"), _radius())
        preview = _update(config, geo_target_ids=["2040"])
        client.radius_rows.append(_live(902))
        result = _dry_run(config, preview)
        assert "changed after this preview" in str(result)
        assert client.sent == []

    def test_places_without_a_radius_need_no_word(self, config, client, monkeypatch):
        _account(monkeypatch, client, _place("2276"))
        preview = _update(config, geo_target_ids=["2040"])
        assert not any("radius" in w.lower() for w in preview.get("warnings", []))

    def test_an_unreadable_radius_is_admitted(self, config, client, monkeypatch):
        def execute_query(_config, _cid, _query):
            raise RuntimeError("boom")

        monkeypatch.setattr("adloop.ads.gaql.execute_query", execute_query)
        monkeypatch.setattr(write, "_existing_negative_geo_exclusions", lambda *_a: [])
        preview = _update(config, geo_target_ids=["2040"])
        assert any("could not be read" in w for w in preview["warnings"])
        assert "error" in _update_or_error(config, radius_targets=[SHOP])

    def test_from_a_country_to_a_radius(self, config, client, monkeypatch):
        _account(monkeypatch, client, _place("2276"))
        preview = _update(config, geo_target_ids=[], radius_targets=[SHOP])
        assert preview["changes"]["geo_target_ids"] == []
        assert preview["changes"]["radius_targets"] == [SHOP_TEXT]
        assert not any("limits nothing" in w for w in preview.get("warnings", []))
        removed, (proximity,), geos = _sent(config, client, preview)
        assert (removed, geos) == (["2276"], [])
        assert proximity.address.city_name == "Berlin"

    def test_a_radius_inside_a_kept_country_is_named(self, config, client, monkeypatch):
        _account(monkeypatch, client, _place("2276"))
        (warning,) = _update(config, radius_targets=[SHOP])["warnings"]
        assert "keeps its 1 targeted place (geo target IDs 2276)" in warning
        assert "geo_target_ids=[]" in warning

    def test_only_what_differs_is_replaced(self, config, client, monkeypatch):
        """The radius that stays keeps its bid adjustment; the one that goes takes its own along."""
        _account(monkeypatch, client, _radius(modifier=1.2),
                 _radius("902", 10, modifier=0.9, city_name="Potsdam", country_code="DE"))
        preview = _update(config, radius_targets=[SHOP, {"radius": 15, "city": "Potsdam", "country_code": "DE"}])
        assert preview["changes"]["current_radius_targets"] == [SHOP_TEXT, "10 km around Potsdam, DE"]
        assert preview["changes"]["radius_targets"] == [SHOP_TEXT, "15 km around Potsdam, DE"]
        assert any("10 km around Potsdam, DE (-10%)" in w for w in preview["warnings"])
        removed, (proximity,), _ = _sent(config, client, preview)
        assert removed == ["902"]
        assert (proximity.radius, proximity.address.city_name) == (15, "Potsdam")

    def test_the_same_radius_changes_nothing(self, config, client, monkeypatch):
        _account(monkeypatch, client, _radius())
        assert "nothing to change" in _update(config, radius_targets=[SHOP])["error"]

    def test_the_same_places_change_nothing(self, config, client, monkeypatch):
        _account(monkeypatch, client, _place("2276"))
        assert "nothing to change" in _update(config, geo_target_ids=["2276"])["error"]

    def test_the_last_location_cannot_go(self, config, client, monkeypatch):
        _account(monkeypatch, client, _radius())
        assert "worldwide" in _update(config, radius_targets=[])["error"]
        assert "cannot be empty" in str(_update(config, geo_target_ids=[]))

    def test_removing_a_radius_beside_a_place(self, config, client, monkeypatch):
        _account(monkeypatch, client, _place("2276"), _radius())
        assert _sent(config, client, _update(config, radius_targets=[])) == (["901"], [], [])

    def test_two_entries_with_the_same_radius_both_go(self, config, client, monkeypatch):
        _account(monkeypatch, client, _place("2276"), _radius(), _radius("902"))
        assert _sent(config, client, _update(config, radius_targets=[]))[0] == ["901", "902"]

    def test_a_location_group_is_named_and_counts_as_a_location(self, config, client, monkeypatch):
        _account(monkeypatch, client, GROUP, _radius())
        preview = _update(config, radius_targets=[])
        assert any("location group" in w and "stays active" in w for w in preview["warnings"])

    def test_a_plan_without_its_radius_data_is_not_sent(self, config, client):
        with pytest.raises(RuntimeError, match="Draft the change again"):
            write._apply_update_campaign(
                client, "1234567890", {"campaign_id": CAMPAIGN, "radius_targets": [SHOP_TEXT]})
        assert client.sent == []


def _update_or_error(config, **kwargs):
    try:
        return _update(config, **kwargs)
    except RuntimeError as exc:
        return {"error": str(exc)}


class TestReads:
    def test_settings_show_places_exclusions_and_radius(self, monkeypatch):
        rows = [{"campaign.id": 7, **row} for row in (
            _place("2276"), {**_place("1004543"), "campaign_criterion.negative": True}, _radius(modifier=1.25))]

        def search(_service, _cid, query):
            if "'PROXIMITY'" in query:
                return rows
            if "FROM geo_target_constant" in query:
                return [{"geo_target_constant.id": 2276, "geo_target_constant.canonical_name": "Germany"}]
            if "geo_target_type_setting" in query:
                return [{"campaign.id": 7, "campaign.name": "Shop"}, {"campaign.id": 8, "campaign.name": "Nowhere"}]
            return []

        monkeypatch.setattr("adloop.ads.ai_max._search", search)
        client = SimpleNamespace(get_service=lambda _name: None)
        shop, nowhere = campaign_settings.read_campaign_settings(client, "1")["campaigns"]
        assert shop["locations"] == [{"geo_target_id": "2276", "name": "Germany"}]
        assert shop["excluded_locations"] == [{"geo_target_id": "1004543", "name": ""}]
        (radius,) = shop["radius_targets"]
        assert radius["area"] == SHOP_TEXT
        assert (radius["latitude"], radius["longitude"], radius["adjustment_pct"]) == (52.517, 13.38, 25.0)
        assert shop["widening_settings"] == []
        assert nowhere["widening_settings"] == ["no location targeted, so it serves worldwide"]

    def test_bid_state_names_the_radius_from_googles_row(self, client):
        campaign, criterion = client.get_type("GoogleAdsRow"), client.get_type("GoogleAdsRow")
        campaign.campaign.name = "Shop"
        campaign.campaign.bidding_strategy_type = client.enums.BiddingStrategyTypeEnum.MANUAL_CPC
        target = criterion.campaign_criterion
        target.criterion_id, target.bid_modifier = 901, 1.2
        target.type_ = client.enums.CriterionTypeEnum.PROXIMITY
        target.proximity.radius = 12.5
        target.proximity.radius_units = client.enums.ProximityRadiusUnitsEnum.MILES
        target.proximity.address.city_name = "Tampa"
        target.proximity.address.country_code = "US"
        search = SimpleNamespace(search=lambda customer_id, query: [
            criterion if "FROM campaign_criterion" in query else campaign])
        state = bids._campaign_state(SimpleNamespace(get_service=lambda _name: search), "1", CAMPAIGN)
        (entry,) = state["criteria"]
        assert (entry["kind"], entry["area"]) == ("radius", "12.5 miles around Tampa, US")

    def test_bid_adjustments_list_the_radius(self, monkeypatch):
        state = {"campaign_name": "Shop", "status": "ENABLED", "bidding_strategy": "MANUAL_CPC", "criteria": [
            {"kind": "radius", "target": "901", "criterion_id": "901", "area": SHOP_TEXT, "bid_modifier": 1.2}]}
        monkeypatch.setattr(bids, "_state", lambda *_a: state)
        monkeypatch.setattr(bids, "_how_used", lambda _s: dict.fromkeys(("device", "location", "schedule"), bids._USED))
        monkeypatch.setattr(bids, "_location_names", lambda *_a: {})
        result = bids.get_bid_adjustments(AdLoopConfig(), campaign_id="1")
        assert result["radius_targets"] == [{"area": SHOP_TEXT, "adjustment_pct": 20.0}]


def test_the_card_shows_what_goes_what_comes_and_what_stays():
    potsdam = "10 km around Potsdam, DE"
    rows = {row.get("label"): row for row in card_view({
        "campaign_id": "1", "current_geo_target_ids": ["2276"], "geo_target_ids": [],
        "current_radius_targets": [SHOP_TEXT, potsdam], "radius_targets": [SHOP_TEXT],
    }, operation="update_campaign")["rows"]}
    assert (rows["Locations"]["from"], rows["Locations"]["to"]) == ("2276", "")
    before, after = rows["Radius"]["rows"]
    assert before["items"] == [SHOP_TEXT, potsdam]
    assert after["text"] == SHOP_TEXT
    kept = card_view({"campaign_id": "1", "geo_target_ids": ["2040"], "kept_radius_targets": [SHOP_TEXT]})["rows"]
    assert {"label": "Radius that stays active", "kind": "text", "text": SHOP_TEXT} in kept
