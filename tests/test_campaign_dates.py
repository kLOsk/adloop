"""Campaign start and end date on update_campaign.

None leaves the end date unchanged, "YYYY-MM-DD" sets the last day the campaign
runs, "" removes it. In API v23+ the field is Campaign.end_date_time
("yyyy-MM-dd HH:mm:ss" in the account time zone).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from adloop.ads import write
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from tests.test_ads_write import (
    _FakeClient,
    _FakeGoogleAdsService,
    _FakeMutateOperationResponse,
    _FakePathService,
)

CAMPAIGN = "1001"
FUTURE = (datetime.now(UTC).date() + timedelta(days=30)).isoformat()
PAST = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()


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


def _current(monkeypatch, *, end_date_time="", found=True):
    queries: list[str] = []

    def execute_query(_config, _cid, query):
        queries.append(query)
        if not found:
            return []
        return [{"campaign.end_date_time": end_date_time}]

    monkeypatch.setattr("adloop.ads.gaql.execute_query", execute_query)
    return queries


def _update(config, **kwargs):
    return write.update_campaign(config, customer_id="1234567890", campaign_id=CAMPAIGN, **kwargs)


class TestDraft:
    def test_sets_an_end_date(self, config, monkeypatch):
        queries = _current(monkeypatch)

        result = _update(config, end_date=FUTURE)

        assert result["changes"]["end_date"] == FUTURE
        assert result["changes"]["current_end_date"] == ""
        assert any("stops serving after" in w for w in result["warnings"])
        assert "campaign.end_date_time" in queries[0]

    def test_removes_the_end_date(self, config, monkeypatch):
        _current(monkeypatch, end_date_time="2030-06-30 23:59:59")

        result = _update(config, end_date="")

        assert result["changes"]["end_date"] == ""
        assert result["changes"]["current_end_date"] == "2030-06-30"
        assert any("runs indefinitely" in w for w in result["warnings"])

    def test_same_date_is_nothing_to_change(self, config, monkeypatch):
        _current(monkeypatch, end_date_time=f"{FUTURE} 23:59:59")

        assert _update(config, end_date=FUTURE) == {
            "error": f"Campaign {CAMPAIGN} already has these values; nothing to change"
        }

    def test_removing_when_there_is_none_is_nothing_to_change(self, config, monkeypatch):
        _current(monkeypatch)

        assert "nothing to change" in _update(config, end_date="")["error"]

    @pytest.mark.parametrize("value", ["2030-13-01", "30/06/2030", "tomorrow"])
    def test_rejects_invalid_dates(self, config, monkeypatch, value):
        _current(monkeypatch)

        result = _update(config, end_date=value)

        assert result["error"] == "Validation failed"
        assert any("YYYY-MM-DD" in d for d in result["details"])

    def test_rejects_a_past_date(self, config, monkeypatch):
        _current(monkeypatch)

        result = _update(config, end_date=PAST)

        assert any("in the past" in d for d in result["details"])

    def test_unknown_campaign(self, config, monkeypatch):
        _current(monkeypatch, found=False)

        assert _update(config, end_date=FUTURE) == {
            "error": f"Campaign {CAMPAIGN} was not found in this account"
        }


def _client(service):
    return _FakeClient({
        "GoogleAdsService": service,
        "CampaignService": _FakePathService("campaigns"),
        "CampaignBudgetService": _FakePathService("campaignBudgets"),
    })


class TestApply:
    def _apply(self, end_date):
        service = _FakeGoogleAdsService(
            [_FakeMutateOperationResponse("campaign_result", "customers/1/campaigns/1")]
        )
        write._apply_update_campaign(_client(service), "1234567890", {
            "campaign_id": CAMPAIGN,
            "current_end_date": "",
            "end_date": end_date,
        })
        return service.operations[0].campaign_operation

    def test_sets_end_of_day(self):
        operation = self._apply("2030-06-30")

        assert list(operation.update_mask.paths) == ["end_date_time"]
        assert operation.update.end_date_time == "2030-06-30 23:59:59"

    def test_clears_under_the_mask(self):
        operation = self._apply("")

        assert list(operation.update_mask.paths) == ["end_date_time"]
        assert "end_date_time" not in operation.update


@pytest.mark.asyncio
async def test_tool_documents_end_date():
    from adloop.server import mcp

    tools = {t.name: t for t in await mcp.list_tools()}
    assert "end_date" in tools["update_campaign"].parameters["properties"]


TODAY = datetime.now(UTC).date().isoformat()


def _current_start(monkeypatch, start_date_time, found=True):
    queries: list[str] = []

    def execute_query(_config, _cid, query):
        queries.append(query)
        return [{"campaign.start_date_time": start_date_time}] if found else []

    monkeypatch.setattr("adloop.ads.gaql.execute_query", execute_query)
    return queries


class TestStartDate:
    def test_brings_the_start_forward_to_today(self, config, monkeypatch):
        queries = _current_start(monkeypatch, f"{FUTURE} 00:00:00")

        result = _update(config, start_date=TODAY)

        assert result["changes"]["start_date"] == TODAY
        assert result["changes"]["current_start_date"] == FUTURE
        assert "campaign.start_date_time" in queries[0]

    def test_same_date_is_nothing_to_change(self, config, monkeypatch):
        _current_start(monkeypatch, f"{TODAY} 00:00:00")

        assert "nothing to change" in _update(config, start_date=TODAY)["error"]

    @pytest.mark.parametrize("value", ["", "2030-13-01"])
    def test_rejects_an_empty_or_invalid_date(self, config, monkeypatch, value):
        _current_start(monkeypatch, "")

        assert any("YYYY-MM-DD" in d for d in _update(config, start_date=value)["details"])

    def test_rejects_past_and_after_the_end(self, config, monkeypatch):
        _current_start(monkeypatch, "")

        assert any("in the past" in d for d in _update(config, start_date=PAST)["details"])
        later = (datetime.now(UTC).date() + timedelta(days=40)).isoformat()
        details = _update(config, start_date=later, end_date=FUTURE)["details"]
        assert any("is after end_date" in d for d in details)

    def test_unknown_campaign(self, config, monkeypatch):
        _current_start(monkeypatch, "", found=False)

        assert "was not found" in _update(config, start_date=TODAY)["error"]

    def test_apply_sets_start_of_day(self):
        service = _FakeGoogleAdsService(
            [_FakeMutateOperationResponse("campaign_result", "customers/1/campaigns/1")]
        )
        write._apply_update_campaign(_client(service), "1234567890", {
            "campaign_id": CAMPAIGN, "current_start_date": FUTURE, "start_date": "2030-06-01",
        })
        operation = service.operations[0].campaign_operation

        assert list(operation.update_mask.paths) == ["start_date_time"]
        assert operation.update.start_date_time == "2030-06-01 00:00:00"


def test_start_date_of_a_started_campaign_is_refused(config, monkeypatch):
    _current_start(monkeypatch, f"{PAST} 10:00:00")

    assert "already started" in _update(config, start_date=TODAY)["error"]


# ---------------------------------------------------------------------------
# The account's calendar, the stored dates, and the second confirmation
# ---------------------------------------------------------------------------


def _campaign(monkeypatch, *, start="", end="", time_zone="America/Los_Angeles", today="2026-12-01"):
    """A campaign with these stored dates, in an account where it is ``today``."""
    zones: list[str] = []

    def execute_query(_config, _cid, _query):
        return [{
            "campaign.start_date_time": f"{start} 00:00:00" if start else "",
            "campaign.end_date_time": f"{end} 23:59:59" if end else "",
            "customer.time_zone": time_zone,
        }]

    def today_in(zone, now=None):
        zones.append(zone)
        return today

    monkeypatch.setattr("adloop.ads.gaql.execute_query", execute_query)
    monkeypatch.setattr("adloop.ads.assets._today_in", today_in)
    return zones


class TestAccountCalendar:
    """It is 1 December in the account. In UTC it may already be the 2nd."""

    def test_one_read_fetches_both_dates_and_the_time_zone(self, config, monkeypatch):
        queries = _current(monkeypatch)

        _update(config, end_date=FUTURE, start_date=FUTURE)

        assert len(queries) == 1
        for field in ("campaign.start_date_time", "campaign.end_date_time", "customer.time_zone"):
            assert field in queries[0]

    def test_today_is_the_accounts_date(self, config, monkeypatch):
        zones = _campaign(monkeypatch, start="2026-12-10")

        result = _update(config, start_date="2026-12-01")

        assert result["changes"]["start_date"] == "2026-12-01"
        assert zones == ["America/Los_Angeles"]
        assert "America/Los_Angeles" in result["warnings"][0]

    def test_an_end_date_of_today_is_not_in_the_past(self, config, monkeypatch):
        _campaign(monkeypatch)

        assert _update(config, end_date="2026-12-01")["changes"]["end_date"] == "2026-12-01"

    def test_a_campaign_that_starts_tomorrow_has_not_started(self, config, monkeypatch):
        _campaign(monkeypatch, start="2026-12-02")

        assert _update(config, start_date="2026-12-01")["changes"]["start_date"] == "2026-12-01"

    def test_yesterday_in_the_account_is_refused_with_the_accounts_date(self, config, monkeypatch):
        _campaign(monkeypatch)

        details = _update(config, end_date="2026-11-30")["details"]

        assert "today is 2026-12-01 in the account time zone (America/Los_Angeles)" in details[0]

    def test_a_start_after_the_stored_end_date_is_refused(self, config, monkeypatch):
        _campaign(monkeypatch, start="2026-12-10", end="2026-12-20")

        assert "after the campaign's end date 2026-12-20" in _update(config, start_date="2026-12-25")["details"][0]

    def test_both_dates_in_one_call_move_the_whole_period(self, config, monkeypatch):
        _campaign(monkeypatch, start="2026-12-10", end="2026-12-20")

        result = _update(config, start_date="2026-12-25", end_date="2026-12-31")

        assert result["changes"]["start_date"] == "2026-12-25"
        assert result["changes"]["end_date"] == "2026-12-31"

    def test_an_end_before_the_stored_start_date_is_refused(self, config, monkeypatch):
        _campaign(monkeypatch, start="2026-12-10")

        assert "before the campaign's start date 2026-12-10" in _update(config, end_date="2026-12-05")["details"][0]


class TestRemovingTheEndDateNeedsASecondConfirmation:
    def test_removing_asks_twice(self, config, monkeypatch):
        _campaign(monkeypatch, end="2026-12-20")

        result = _update(config, end_date="")

        assert result["requires_double_confirm"] is True
        assert "keeps serving and spending" in result["warnings"][0]

    def test_setting_or_moving_asks_once(self, config, monkeypatch):
        _campaign(monkeypatch, end="2026-12-20")

        assert _update(config, end_date="2027-01-31")["requires_double_confirm"] is False

    def test_removing_together_with_a_new_start_still_asks_twice(self, config, monkeypatch):
        _campaign(monkeypatch, start="2026-12-10", end="2026-12-20")

        assert _update(config, end_date="", start_date="2026-12-05")["requires_double_confirm"] is True


class TestTodayIn:
    """01:00 UTC on 2 December: still the 1st in America, already the 2nd in Europe."""

    NOW = datetime(2026, 12, 2, 1, 0, tzinfo=UTC)

    @pytest.mark.parametrize(("zone", "expected"), [
        ("America/Los_Angeles", "2026-12-01"),
        ("America/New_York", "2026-12-01"),
        ("Europe/Berlin", "2026-12-02"),
        ("Asia/Tokyo", "2026-12-02"),
        ("", "2026-12-02"),
        ("Not/A_Zone", "2026-12-02"),
    ])
    def test_the_date_follows_the_zone_and_falls_back_to_utc(self, zone, expected):
        from adloop.ads.assets import _today_in

        assert _today_in(zone, self.NOW) == expected

    def test_an_account_that_cannot_be_read_uses_utc(self, config, monkeypatch):
        from adloop.ads import assets

        def boom(*_args):
            raise RuntimeError("no access")

        monkeypatch.setattr("adloop.ads.gaql.execute_query", boom)

        assert assets._account_today(config, "1234567890") == datetime.now(UTC).date().isoformat()

    def test_asset_end_dates_are_judged_on_the_accounts_calendar(self, config, monkeypatch):
        """Yesterday in UTC is still today in an account west of it, and the other way round."""
        from adloop.ads import assets

        utc_today = datetime.now(UTC).date()
        yesterday = (utc_today - timedelta(days=1)).isoformat()
        tomorrow = (utc_today + timedelta(days=1)).isoformat()

        monkeypatch.setattr(assets, "_account_today", lambda *_: yesterday)
        assert assets._past_end_date_warning(config, "1", "", yesterday) == []

        monkeypatch.setattr(assets, "_account_today", lambda *_: tomorrow)
        assert "in the past" in assets._past_end_date_warning(config, "1", "", utc_today.isoformat())[0]

    def test_the_account_is_read_only_when_the_time_zone_decides(self, config, monkeypatch):
        from adloop.ads import assets

        def unexpected(*_args):
            raise AssertionError("the account was read for a date that needs no time zone")

        monkeypatch.setattr(assets, "_account_today", unexpected)
        utc_today = datetime.now(UTC).date()

        assert assets._end_date_passed(config, "1", (utc_today - timedelta(days=2)).isoformat()) is True
        assert assets._end_date_passed(config, "1", (utc_today + timedelta(days=1)).isoformat()) is False
