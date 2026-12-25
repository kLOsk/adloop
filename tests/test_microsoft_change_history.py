"""Microsoft Advertising change history (adloop.microsoft_ads.history)."""

from __future__ import annotations

import tracemalloc
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from adloop.config import AdLoopConfig, MicrosoftAdsConfig
from adloop.microsoft_ads import history

ACCOUNT = "100200300"
META = {"ad_account_id": ACCOUNT, "time_zone": "AmsterdamBerlinBernRomeStockholmVienna", "currency": "EUR",
        "customer_id": "900800700"}


def _row(when, item, how, attribute="None", old="", new="", by="ana@example.com", tool="Microsoft Advertising API", **extra):
    """A report row as Microsoft's CSV gives it (seen live, Dec 2026)."""
    return {"DateTime": when, "ChangedBy": by, "Tool": tool, "CampaignId": "490940616", "CampaignName": "Brand",
            "AdGroupId": "", "AdGroupName": "", "ItemChanged": item, "AttributeChanged": attribute, "HowChanged": how,
            "OldValue": old, "NewValue": new, "EntityName": "Brand", "EntityId": "490940616", "Keyword": "", "AdTitle": "",
            **extra}


ROWS = [
    _row("12/17/2026 09:05:00", "Campaign", "Changed", "Budget", "20.00", "35.00"),
    _row("12/18/2026 14:53:00", "Keyword", "Changed", "Editorial status", "Pending editorial review", "Eligible",
         by="Administrator"),
    _row("12/18/2026 14:54:00", "In-market audience targeting association", "Removed", "Bid adjustment", "40.00"),
    _row("12/16/2026 11:00:00", "Ad group", "Changed", "Audience target setting", "Bid only", "Target and bid",
         by="bo@example.com", tool="Web client (manual)"),
    _row("11/08/2026 11:01:00", "Account", "Changed", "Status", "Draft", "Pending validation", tool=""),
    _row("12/15/2026 08:00:00", "Sitelink extension", "Added", new="Pricing"),
]


@pytest.fixture
def report():
    sent = {}

    def fake(config, request, *, account_id, customer_id=""):
        sent["request"] = request
        return [dict(r) for r in ROWS]

    with patch.object(history, "account_meta", return_value=META), patch.object(history, "stream_report", side_effect=fake), \
            patch.object(history, "_customer", return_value="900800700"):
        yield sent


def _config():
    return AdLoopConfig(microsoft_ads=MicrosoftAdsConfig(developer_token="t", client_id="c", ad_account_id=ACCOUNT))


def test_changes_come_newest_first_with_readable_times_and_counts(report):
    result = history.get_microsoft_change_history(_config(), date_range_start="2026-11-01", date_range_end="2026-12-18")
    assert [c["time"] for c in result["changes"]][:2] == ["2026-12-18 14:54:00", "2026-12-18 14:53:00"]
    first = result["changes"][0]
    assert (first["how"], first["attribute"], first["old_value"], first["new_value"]) == ("Removed", "Bid adjustment", "40.00", None)
    assert result["by_user"]["ana@example.com"] == 4 and result["by_tool"]["(not named)"] == 1
    assert result["by_day"]["2026-12-18"] == 2
    joined = " ".join(result["insights"])
    assert "made by Microsoft itself" in joined and "budget or bid change" in joined and "status change" in joined
    request = report["request"]
    assert request["Type"] == "SearchCampaignChangeHistoryReportRequest" and "Aggregation" not in request
    assert request["Scope"] == {"AccountIds": [ACCOUNT]} and "Filter" not in request
    assert request["Time"]["ReportTimeZone"] == META["time_zone"]


def test_item_kinds_are_filtered_here_and_removals_by_microsoft(report):
    audience = history.get_microsoft_change_history(_config(), item="audience", how="removed",
                                                    date_range_start="2026-12-01", date_range_end="2026-12-18")
    # Microsoft's ItemChanged filter timed out live: never sent, matched after the download.
    assert report["request"]["Filter"] == {"HowChanged": "Deleted"}
    assert [c["item"] for c in audience["changes"]] == ["In-market audience targeting association"]
    kinds = {kind: history.get_microsoft_change_history(_config(), item=kind, date_range_start="2026-11-01",
                                                        date_range_end="2026-12-18")["total_changes"]
             for kind in ("campaign", "ad_group", "keyword", "extension", "account", "ad")}
    assert kinds == {"campaign": 1, "ad_group": 1, "keyword": 1, "extension": 1, "account": 1, "ad": 0}


def test_one_campaign_user_filter_and_limit(report):
    result = history.get_microsoft_change_history(_config(), campaign_id="490940616", changed_by="bo@", limit=1,
                                                   date_range_start="2026-11-01", date_range_end="2026-12-18")
    assert report["request"]["Scope"] == {"Campaigns": [{"AccountId": ACCOUNT, "CampaignId": "490940616"}]}
    assert result["total_changes"] == 1 and result["changes"][0]["tool"] == "Web client (manual)"
    many = history.get_microsoft_change_history(_config(), limit=2, date_range_start="2026-11-01", date_range_end="2026-12-18")
    assert many["truncated"] is True and len(many["changes"]) == 2 and any("newest 2 of 6" in n for n in many["notes"])


def test_long_windows_are_shortened_and_bad_choices_refused(report):
    result = history.get_microsoft_change_history(_config(), date_range_start="2020-01-01", date_range_end="2026-12-18")
    assert result["date_range"]["start"] == "2023-12-19" and any("shortened" in n for n in result["notes"])
    with pytest.raises(ValueError, match="item must be one of"):
        history.get_microsoft_change_history(_config(), item="budget")
    with pytest.raises(ValueError, match="how must be one of"):
        history.get_microsoft_change_history(_config(), how="deleted")
    with pytest.raises(ValueError, match="after"):
        history.get_microsoft_change_history(_config(), date_range_start="2026-12-18", date_range_end="2026-12-01")


def test_the_default_window_is_the_last_30_days(report):
    today = datetime(2026, 12, 18).date()
    with patch.object(history, "datetime") as fake_dt:
        fake_dt.now.return_value = datetime(2026, 12, 18, 12, 0)
        fake_dt.strptime.side_effect = datetime.strptime
        result = history.get_microsoft_change_history(_config())
    assert result["date_range"]["end"] == today.isoformat() and result["date_range"]["start"] == "2026-11-19"
    assert any("about an hour" in n for n in result["notes"])


def test_a_long_report_is_counted_in_full_while_only_the_newest_changes_stay_in_memory(report):
    first = datetime(2026, 12, 1)
    total = 60_000

    def rows(*_args, **_options):
        # Not in order of time, as in a real report: 7 and the total share no factor.
        for i in range(total):
            when = first + timedelta(seconds=(i * 7) % total)
            yield _row(when.strftime("%m/%d/%Y %H:%M:%S"), "Keyword", "Changed", "Bid", "1.00", "1.10",
                       EntityName=f"keyword {i}")

    with patch.object(history, "stream_report", side_effect=rows):
        tracemalloc.start()
        try:
            result = history.get_microsoft_change_history(_config(), limit=50, date_range_start="2026-12-01",
                                                           date_range_end="2026-12-18")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert peak < 5_000_000  # All 60,000 rows together take over 60 MB.
    assert result["total_changes"] == total == result["by_item"]["Keyword"] == sum(result["by_day"].values())
    assert any(f"{total} budget or bid change(s)" in line for line in result["insights"])
    newest = [(first + timedelta(seconds=total - 1 - n)).isoformat(sep=" ") for n in range(50)]
    assert [c["time"] for c in result["changes"]] == newest and result["truncated"] is True


def test_changes_of_the_same_second_keep_their_order_and_odd_times_are_not_lost(report):
    same = [_row("12/18/2026 14:00:00", "Keyword", "Changed", EntityName=str(n)) for n in range(9)]
    odd = [_row("", "Keyword", "Added"), _row("12/5/2026 9:05:00", "Keyword", "Added"), _row("soon", "Keyword", "Added")]
    with patch.object(history, "stream_report", side_effect=lambda *a, **k: iter(same + odd)):
        few = history.get_microsoft_change_history(_config(), limit=2, date_range_start="2026-12-01", date_range_end="2026-12-18")
        everything = history.get_microsoft_change_history(_config(), date_range_start="2026-12-01", date_range_end="2026-12-18")
    assert few["total_changes"] == 12
    assert [c["time"] for c in everything["changes"]] == ["soon"] + ["2026-12-18 14:00:00"] * 9 + ["2026-12-05 09:05:00", ""]
    assert [c["entity_name"] for c in everything["changes"]][1:10] == [str(n) for n in range(9)]
