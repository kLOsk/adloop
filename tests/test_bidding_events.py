"""Seasonality adjustments and data exclusions (ads/bidding_events.py)."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from adloop.ads import bidding_events, write
from adloop.ads.validate_only import ValidateOnlyClient
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from tests.test_ads_write import _FakeClient

CID = "1234567890"
NOW = dt.datetime(2026, 12, 19, 10, 0, 0)
FMT = "%Y-%m-%d %H:%M:%S"


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(ads=AdsConfig(customer_id=CID), safety=SafetyConfig(log_file=str(tmp_path / "audit.log")))


def _campaign(cid, strategy="TARGET_CPA", status="ENABLED"):
    return {"campaign.id": int(cid), "campaign.name": f"Campaign {cid}", "campaign.status": status,
            "campaign.advertising_channel_type": "SEARCH", "campaign.bidding_strategy_type": strategy}


def _event(kind, event_id, name, start, end, *, scope="CAMPAIGN", modifier=1.4, status="ENABLED"):
    r = bidding_events.KINDS[kind]["resource"]
    row = {f"{r}.{bidding_events.KINDS[kind]['id_field']}": int(event_id), f"{r}.name": name, f"{r}.description": "",
           f"{r}.scope": scope, f"{r}.status": status, f"{r}.start_date_time": start, f"{r}.end_date_time": end,
           f"{r}.devices": [], f"{r}.campaigns": [f"customers/{CID}/campaigns/1"], f"{r}.advertising_channel_types": []}
    if kind == "seasonality":
        row[f"{r}.conversion_rate_modifier"] = modifier
    return row


@pytest.fixture
def account(monkeypatch):
    state = SimpleNamespace(campaigns={"1": _campaign("1"), "2": _campaign("2", "TARGET_SPEND")},
                            seasonality=[], exclusion=[], queries=[])

    def query(_config, _cid, q):
        state.queries.append(q)
        if "FROM customer" in q:
            return [{"customer.time_zone": "Europe/Berlin"}]
        if "FROM bidding_seasonality_adjustment" in q:
            return list(state.seasonality)
        if "FROM bidding_data_exclusion" in q:
            return list(state.exclusion)
        if "FROM campaign" in q:
            return [row for cid, row in state.campaigns.items() if cid in q.split("IN", 1)[1]]
        raise AssertionError(q)

    monkeypatch.setattr("adloop.ads.gaql.execute_query", query)
    monkeypatch.setattr(bidding_events, "_now", lambda _tz: NOW)
    return state


def _season(config, **kwargs):
    args = dict(customer_id=CID, name="Winter sale", start="2026-12-26", end="2026-12-28",
                conversion_rate_change_pct=40, campaign_ids=["1"])
    args.update(kwargs)
    return bidding_events.draft_seasonality_adjustment(config, **args)


def _payload(preview):
    assert "plan_id" in preview, preview
    return preview_store.get_plan(preview["plan_id"]).apply_payload()


class TestRead:
    def test_current_and_upcoming_with_their_state(self, config, account):
        account.seasonality = [
            _event("seasonality", 7, "Sale", "2026-12-26 00:00:00", "2026-12-29 00:00:00"),
            _event("seasonality", 8, "Old sale", "2026-11-20 00:00:00", "2026-11-23 00:00:00"),
        ]
        account.exclusion = [_event("exclusion", 9, "Outage", "2026-12-18 00:00:00", "2026-12-20 00:00:00",
                                    scope="CUSTOMER")]

        result = bidding_events.get_smart_bidding_events(config, customer_id=CID)

        assert [e["name"] for e in result["seasonality_adjustments"]] == ["Sale"]
        assert result["seasonality_adjustments"][0]["conversion_rate_change_pct"] == 40.0
        assert result["seasonality_adjustments"][0]["campaign_ids"] == ["1"]
        assert result["data_exclusions"][0]["state"] == "running"
        assert result["time_zone"] == "Europe/Berlin"
        assert any("Outage" in i and "in effect now" in i for i in result["insights"])
        with_past = bidding_events.get_smart_bidding_events(config, customer_id=CID, include_past=True)
        assert len(with_past["seasonality_adjustments"]) == 2


class TestSeasonalityDraft:
    def test_a_sale_on_one_campaign(self, config, account):
        preview = _season(config)

        assert preview["operation"] == "create_seasonality_adjustment"
        assert preview["requires_double_confirm"] is False
        changes = preview["changes"]
        assert changes["period"] == "2026-12-26 00:00 to 2026-12-29 00:00 (Europe/Berlin)"  # the end day counts
        assert changes["applies_to"] == ["Campaign 1 (1)"]
        payload = _payload(preview)
        assert payload["modifier"] == 1.4 and payload["scope_kind"] == "CAMPAIGN"
        assert payload["start_date_time"] == "2026-12-26 00:00:00" and payload["end_date_time"] == "2026-12-29 00:00:00"

    def test_times_are_taken_as_given(self, config, account):
        payload = _payload(_season(config, start="2026-12-26 18:00", end="2026-12-27 06:30"))

        assert (payload["start_date_time"], payload["end_date_time"]) == ("2026-12-26 18:00:00", "2026-12-27 06:30:00")

    @pytest.mark.parametrize("kwargs, fragment", [
        ({"start": "2026-12-10"}, "looks ahead"),
        ({"end": "2027-01-15"}, "At most 14 days"),
        ({"end": "2026-12-25"}, "end must be after start"),
        ({"conversion_rate_change_pct": 0}, "not 0"),
        ({"conversion_rate_change_pct": -95}, "between -90 and 900"),
        ({"conversion_rate_change_pct": None}, "conversion_rate_change_pct is required"),
        ({"campaign_ids": ["1"], "channels": ["SEARCH"]}, "exactly one scope"),
        ({"campaign_ids": None}, "exactly one scope"),
        ({"campaign_ids": None, "channels": ["VIDEO"]}, "channels must be among"),
        ({"devices": ["WATCH"]}, "devices must be among"),
        ({"start": "26.12.2026"}, "start must be YYYY-MM-DD"),
    ])
    def test_refused(self, config, account, kwargs, fragment):
        result = _season(config, **kwargs)

        assert any(fragment in d for d in result["details"]), result

    def test_campaigns_without_smart_bidding(self, config, account):
        none = _season(config, campaign_ids=["2"])
        mixed = _season(config, campaign_ids=["1", "2"])

        assert "change nothing" in none["details"][0]
        assert any("Not on Smart Bidding" in w and "Campaign 2" in w for w in mixed["warnings"])

    def test_big_changes_and_wide_scopes_need_a_double_confirmation(self, config, account):
        big = _season(config, conversion_rate_change_pct=80)
        account_wide = _season(config, campaign_ids=None, scope="account")
        channel = _season(config, campaign_ids=None, channels=["search", "shopping"])

        assert big["requires_double_confirm"] is True and "overspends" in " ".join(big["warnings"])
        assert account_wide["requires_double_confirm"] is True
        assert account_wide["changes"]["applies_to"] == ["the whole account"]
        assert "including campaigns created later" in " ".join(account_wide["warnings"])
        assert _payload(channel)["channels"] == ["SEARCH", "SHOPPING"]

    def test_long_periods_and_overlaps_are_pointed_out(self, config, account):
        account.seasonality = [_event("seasonality", 7, "Christmas", "2026-12-27 00:00:00", "2026-12-30 00:00:00")]

        preview = _season(config, end="2027-01-05")

        warnings = " ".join(preview["warnings"])
        assert "one to seven days" in warnings and "'Christmas'" in warnings

    def test_update_and_remove(self, config, account):
        account.seasonality = [_event("seasonality", 7, "Sale", "2026-12-26 00:00:00", "2026-12-29 00:00:00")]

        update = bidding_events.draft_seasonality_adjustment(
            config, customer_id=CID, action="update", adjustment_id="7", conversion_rate_change_pct=20)
        remove = bidding_events.draft_seasonality_adjustment(config, customer_id=CID, action="remove", adjustment_id="7")
        unknown = bidding_events.draft_seasonality_adjustment(config, customer_id=CID, action="remove", adjustment_id="99")
        rescope = bidding_events.draft_seasonality_adjustment(
            config, customer_id=CID, action="update", adjustment_id="7", channels=["SEARCH"])

        assert update["operation"] == "update_seasonality_adjustment"
        assert update["changes"]["current_conversion_rate_change_pct"] == 40.0
        assert _payload(update)["start_date_time"] is None and _payload(update)["modifier"] == 1.2
        assert remove["operation"] == "remove_seasonality_adjustment"
        assert "No seasonality adjustment with id 99" in unknown["error"]
        assert "cannot be changed" in rescope["details"][0]


class TestDataExclusionDraft:
    def test_a_past_outage_for_the_account(self, config, account):
        preview = bidding_events.draft_data_exclusion(
            config, customer_id=CID, name="Tracking outage", start="2026-12-15", end="2026-12-16", scope="account")

        assert preview["operation"] == "create_data_exclusion"
        assert preview["requires_double_confirm"] is False
        assert _payload(preview)["modifier"] is None
        assert preview["changes"]["period"].startswith("2026-12-15 00:00 to 2026-12-17 00:00")

    def test_a_future_exclusion_is_allowed_with_a_warning(self, config, account):
        preview = bidding_events.draft_data_exclusion(
            config, customer_id=CID, name="Planned migration", start="2026-12-22", end="2026-12-22", campaign_ids=["1"])

        assert "not started yet" in " ".join(preview["warnings"])

    def test_removing_says_the_data_counts_again(self, config, account):
        account.exclusion = [_event("exclusion", 9, "Outage", "2026-12-15 00:00:00", "2026-12-17 00:00:00")]

        preview = bidding_events.draft_data_exclusion(config, customer_id=CID, action="remove", exclusion_id="9")

        assert "learns from this period's data again" in " ".join(preview["warnings"])


class _Service:
    def __init__(self, rows=()):
        self.requests, self.rows = [], list(rows)

    def mutate_bidding_seasonality_adjustments(self, request=None, *, customer_id=None, operations=None):
        return self._record(request, customer_id, operations, "biddingSeasonalityAdjustments")

    def mutate_bidding_data_exclusions(self, request=None, *, customer_id=None, operations=None):
        return self._record(request, customer_id, operations, "biddingDataExclusions")

    def _record(self, request, customer_id, operations, path):
        if request is None:
            request = SimpleNamespace(customer_id=customer_id, operations=list(operations), validate_only=False)
        self.requests.append(request)
        return SimpleNamespace(results=[SimpleNamespace(resource_name=f"customers/{CID}/{path}/55")],
                               partial_failure_error=None)

    def search(self, customer_id=None, query=None):
        return list(self.rows)


def _row(kind, name="Sale", start="2026-12-26 00:00:00", end="2026-12-29 00:00:00", modifier=1.4, status="ENABLED"):
    client = _FakeClient({})
    row = client.get_type("GoogleAdsRow")
    e = getattr(row, bidding_events.KINDS[kind]["resource"])
    e.name, e.start_date_time, e.end_date_time = name, start, end
    e.status = getattr(client.enums.SeasonalityEventStatusEnum, status)
    if kind == "seasonality":
        e.conversion_rate_modifier = modifier
    return row


def _client(service, ads=None):
    return _FakeClient({"BiddingSeasonalityAdjustmentService": service, "BiddingDataExclusionService": service,
                        "GoogleAdsService": ads or service})


class TestApply:
    def test_create_on_campaigns(self, config, account):
        service = _Service()

        result = bidding_events.apply_bidding_event(_client(service), CID, _payload(_season(config, devices=["mobile"])))

        created = service.requests[0].operations[0].create
        assert created.scope.name == "CAMPAIGN"
        assert list(created.campaigns) == [f"customers/{CID}/campaigns/1"]
        assert created.start_date_time == "2026-12-26 00:00:00" and created.end_date_time == "2026-12-29 00:00:00"
        assert round(created.conversion_rate_modifier, 2) == 1.4
        assert [d.name for d in created.devices] == ["MOBILE"]
        assert result["id"] == "55"

    def test_create_a_channel_exclusion(self, config, account):
        service = _Service()
        preview = bidding_events.draft_data_exclusion(
            config, customer_id=CID, name="Outage", start="2026-12-15", end="2026-12-16", channels=["SEARCH"])

        bidding_events.apply_bidding_event(_client(service), CID, _payload(preview))

        created = service.requests[0].operations[0].create
        assert created.scope.name == "CHANNEL"
        assert [c.name for c in created.advertising_channel_types] == ["SEARCH"]

    def test_update_sends_only_what_changes(self, config, account):
        account.seasonality = [_event("seasonality", 7, "Sale", "2026-12-26 00:00:00", "2026-12-29 00:00:00")]
        preview = bidding_events.draft_seasonality_adjustment(
            config, customer_id=CID, action="update", adjustment_id="7", conversion_rate_change_pct=20)
        service = _Service([_row("seasonality")])

        bidding_events.apply_bidding_event(_client(service), CID, _payload(preview))

        op = service.requests[0].operations[0]
        assert op.update.resource_name == f"customers/{CID}/biddingSeasonalityAdjustments/7"
        assert list(op.update_mask.paths) == ["conversion_rate_modifier"]

    def test_a_change_after_the_preview_is_refused(self, config, account):
        account.seasonality = [_event("seasonality", 7, "Sale", "2026-12-26 00:00:00", "2026-12-29 00:00:00")]
        preview = bidding_events.draft_seasonality_adjustment(config, customer_id=CID, action="remove", adjustment_id="7")
        service = _Service([_row("seasonality", modifier=1.6)])

        with pytest.raises(ValueError, match="changed in Google Ads after the preview"):
            bidding_events.apply_bidding_event(_client(service), CID, _payload(preview))
        assert service.requests == []

    def test_remove(self, config, account):
        account.exclusion = [_event("exclusion", 9, "Outage", "2026-12-15 00:00:00", "2026-12-17 00:00:00")]
        preview = bidding_events.draft_data_exclusion(config, customer_id=CID, action="remove", exclusion_id="9")
        service = _Service([_row("exclusion", name="Outage", start="2026-12-15 00:00:00", end="2026-12-17 00:00:00")])

        bidding_events.apply_bidding_event(_client(service), CID, _payload(preview))

        assert service.requests[0].operations[0].remove == f"customers/{CID}/biddingDataExclusions/9"

    def test_dry_run_and_dispatch(self, config, account):
        preview = _season(config)
        payload = _payload(preview)
        service = _Service()

        bidding_events.apply_bidding_event(ValidateOnlyClient(_client(service)), CID, payload)
        assert service.requests[0].validate_only is True
        for operation in bidding_events.OPERATIONS.values():
            result = write._dispatch_ads_plan(_client(_Service()), CID, SimpleNamespace(
                operation=operation, apply_payload=lambda: payload))
            assert result["id"] == "55"


class TestSurface:
    @pytest.mark.asyncio
    async def test_tools(self):
        from adloop.server import mcp

        tools = {t.name: t for t in await mcp.list_tools()}
        assert tools["get_smart_bidding_events"].annotations.read_only_hint is True
        for name in ("draft_seasonality_adjustment", "draft_data_exclusion"):
            assert tools[name].annotations.read_only_hint is False
            assert all(p.get("description") for p in tools[name].parameters["properties"].values())

    def test_cards_and_annotation(self, config, account):
        from adloop.ga4.suggest import _headline
        from adloop.safety.card_view import card_view

        preview = _season(config)
        plan = preview_store.get_plan(preview["plan_id"])

        assert "goes back by itself" in str(card_view(preview["changes"], operation=preview["operation"],
                                                      entity_type="bidding_seasonality_adjustment"))
        assert _headline(plan) == ("Google Ads", "seasonality adjustment 'Winter sale' set")

    @pytest.mark.parametrize("service, method", [
        ("bidding_seasonality_adjustment_service", "mutate_bidding_seasonality_adjustments"),
        ("bidding_data_exclusion_service", "mutate_bidding_data_exclusions"),
    ])
    def test_the_real_clients_take_these_arguments(self, service, method):
        import importlib
        import inspect

        from adloop.ads.client import GOOGLE_ADS_API_VERSION

        module = importlib.import_module(
            f"google.ads.googleads.{GOOGLE_ADS_API_VERSION}.services.services.{service}.client")
        cls = next(v for k, v in vars(module).items() if k.endswith("ServiceClient") and isinstance(v, type))
        assert {"customer_id", "operations"} <= set(inspect.signature(getattr(cls, method)).parameters)
