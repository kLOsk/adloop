"""Accounts too large for one answer: what is read, what is returned, what is said about the rest."""

from __future__ import annotations

import csv
import io
import zipfile
from unittest.mock import patch

import pytest

from adloop.ads import gaql
from adloop.config import AdLoopConfig, AdsConfig, MicrosoftAdsConfig
from adloop.microsoft_ads import client, read

CONFIG = AdLoopConfig(
    ads=AdsConfig(customer_id="123-456-7890"),
    microsoft_ads=MicrosoftAdsConfig(developer_token="d", client_id="c", customer_id="1", ad_account_id="2"),
)
META = {"ad_account_id": "2", "currency": "EUR", "time_zone": "", "name": "Shop"}


# --- run_gaql ----------------------------------------------------------------


def _query(rows, **kwargs):
    read_rows = []

    def results(*_):
        for row in rows:
            read_rows.append(row)
            yield row

    with patch.object(gaql, "iter_query", results):
        return gaql.run_gaql(CONFIG, customer_id="1", query="SELECT campaign.id FROM campaign", **kwargs), read_rows


@pytest.mark.parametrize("format", ["table", "csv", "json"])
def test_a_query_stops_at_the_row_limit_and_says_so(monkeypatch, format):
    monkeypatch.setattr(gaql, "MAX_ROWS", 3)
    result, read_rows = _query(({"campaign.id": i} for i in range(1000)), format=format)
    assert result["row_count"] == 3 and result["truncated"] is True
    assert "first 3 rows" in result["note"] and "WHERE" in result["note"]
    assert len(read_rows) == 4  # one more, to know that there is more


def test_a_query_stops_at_the_size_limit(monkeypatch):
    monkeypatch.setattr(gaql, "MAX_CHARS", 100)
    result, _ = _query([{"ad.headlines": ["x" * 30, "y" * 30]}] * 5, format="json")
    assert result["row_count"] == 2 and result["truncated"] is True


def test_a_query_that_fits_is_complete(monkeypatch):
    monkeypatch.setattr(gaql, "MAX_ROWS", 3)
    result, _ = _query([{"campaign.id": i} for i in range(3)])
    assert result["row_count"] == 3
    assert "truncated" not in result and "note" not in result


def test_one_long_cell_does_not_widen_every_row():
    rows = [{"name": "a", "text": "x" * 5000, "clicks": 1}, {"name": "b", "text": "short", "clicks": 22}]
    table, lines = (out := gaql._format_table(rows, "q")["table"]), out.split("\n")
    assert "x" * 5000 in table
    assert len(lines[3]) < 100
    assert lines[3].startswith("b    | short")


# --- Microsoft reports -------------------------------------------------------


def _zipped(rows: list[dict]) -> bytes:
    text = io.StringIO()
    writer = csv.DictWriter(text, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr("report.csv", "\ufeff" + text.getvalue())
    return packed.getvalue()


def _report(function, rows, **kwargs):
    with patch.object(read, "account_meta", return_value=META), patch.object(read, "_customer", return_value="1"), \
            patch.object(client, "stream_report", return_value=client.iter_csv(_zipped(rows))):
        return function(CONFIG, date_range_start="2026-12-01", date_range_end="2026-12-02", **kwargs)


def _keyword(i: int, **changes) -> dict:
    return {"KeywordId": i, "Keyword": f"kw {i}", "KeywordStatus": "Active", "CampaignStatus": "Active",
            "AdGroupStatus": "Active", "Impressions": 10, "Clicks": 1, "Spend": i, "ConversionsQualified": 0,
            "Revenue": 0, **changes}


def test_a_long_report_returns_the_top_rows_and_totals_of_all(monkeypatch):
    monkeypatch.setattr(read, "MAX_REPORT_ROWS", 4)
    rows = [_keyword(i) for i in range(1, 101)]
    rows[0].update(KeywordStatus="Paused")
    result = _report(read.get_microsoft_performance, rows, level="keyword")
    assert [r["keyword"] for r in result["rows"]] == ["kw 100", "kw 99", "kw 98", "kw 97"]
    assert result["total_rows"] == 100 and result["truncated"] is True
    assert "4 rows with the most spend out of 100" in result["truncated_note"]
    assert result["totals"]["spend"] == 5050 and result["totals"]["clicks"] == 100
    joined = " ".join(result["insights"])
    assert "100 keyword(s) spent 5050" in joined and "kw 100, kw 99, kw 98, kw 97, kw 96." in joined
    assert "1 row(s) spent in this window but sit under a paused" in joined


def test_a_report_that_fits_carries_no_truncation(monkeypatch):
    monkeypatch.setattr(read, "MAX_REPORT_ROWS", 4)
    result = _report(read.get_microsoft_performance, [_keyword(i) for i in range(1, 5)], level="keyword")
    assert len(result["rows"]) == result["total_rows"] == 4 and "truncated" not in result


def test_rows_with_equal_spend_keep_the_reports_order(monkeypatch):
    monkeypatch.setattr(read, "MAX_REPORT_ROWS", 3)
    result = _report(read.get_microsoft_performance, [_keyword(i, Spend=1) for i in range(1, 30)], level="keyword")
    assert [r["keyword"] for r in result["rows"]] == ["kw 1", "kw 2", "kw 3"]


def test_the_compact_report_still_covers_every_row(monkeypatch):
    monkeypatch.setattr(read, "MAX_REPORT_ROWS", 20)
    result = _report(read.get_microsoft_performance, [_keyword(i) for i in range(1, 101)], level="keyword", compact=True)
    assert result["total_rows"] == 100 and len(result["rows_top_spend"]) == 10
    assert len(result["zero_conversion_spenders"]) == 10 and "truncated" not in result


def test_long_search_term_reports_keep_counts_of_all(monkeypatch):
    monkeypatch.setattr(read, "MAX_REPORT_ROWS", 2)
    rows = [{"SearchQuery": f"term {i}", "Keyword": "kw", "BidMatchType": "Exact", "DeliveredMatchType": "Broad",
             "Impressions": 9, "Clicks": 3, "Spend": i, "ConversionsQualified": 1 if i == 5 else 0} for i in range(1, 11)]
    result = _report(read.get_microsoft_search_terms, rows)
    assert [r["search_term"] for r in result["search_terms"]] == ["term 10", "term 9"]
    assert result["total_terms"] == 10 and result["truncated"] is True
    joined = " ".join(result["insights"])
    assert "9 search term(s) with 2+ clicks and no conversion cost 50" in joined
    assert "10 term(s) matched exact/phrase" in joined


def test_long_location_reports_keep_totals_of_all(monkeypatch):
    monkeypatch.setattr(read, "MAX_REPORT_ROWS", 2)
    rows = [{"City": f"City {i}", "State": "BE", "Country": "DE", "LocationType": "Physical location",
             "Impressions": 1, "Clicks": 1, "Spend": i, "ConversionsQualified": 0} for i in range(1, 6)]
    result = _report(read.get_microsoft_location_performance, rows)
    assert [r["location"] for r in result["locations"]] == ["City 5", "City 4"]
    assert result["totals"]["spend"] == 15 and result["truncated"] is True


def test_report_rows_are_read_one_at_a_time():
    rows = client.iter_csv(_zipped([_keyword(1), _keyword(2)]))
    assert next(rows)["Keyword"] == "kw 1"
    assert [r["Keyword"] for r in rows] == ["kw 2"]


# --- Microsoft keywords and ads ----------------------------------------------


def _structure(function, groups: dict[str, list[tuple[str, str]]], per_group: int = 2, **kwargs):
    """Campaign id → its ad groups as (id, status); the campaign "paused" is paused."""
    asked: list[str] = []

    def items(_config, _account, _customer, ad_group_id):
        asked.append(ad_group_id)
        return [{"Id": f"{ad_group_id}{n}", "Status": "Active", "Text": "kw"} for n in range(per_group)]

    campaigns = [{"Id": cid, "Name": f"Campaign {cid}", "Status": "Paused" if cid == "paused" else "Active"} for cid in groups]
    with patch.object(read, "account_meta", return_value=META), patch.object(read, "_customer", return_value="1"), \
            patch.object(read, "_campaigns", return_value=campaigns), \
            patch.object(read, "_ad_groups", lambda c, a, u, cid: [{"Id": g, "Status": s} for g, s in groups[cid]]), \
            patch.object(read, "_ads", items), patch.object(read, "_keywords", items):
        return function(CONFIG, **kwargs), asked


GROUPS = {"paused": [("p1", "Active")], "a": [("a1", "Paused"), ("a2", "Active")], "b": [("b1", "Active"), ("b2", "Active")]}


@pytest.mark.parametrize("function,total", [(read.get_microsoft_ads, "total_ads"), (read.get_microsoft_keywords, "total_keywords")])
def test_lists_stop_early_read_active_first_and_name_the_rest(monkeypatch, function, total):
    monkeypatch.setattr(read, "MAX_LIST_ROWS", 3)
    result, asked = _structure(function, GROUPS)
    assert asked == ["a2", "b1"]
    assert result[total] == 4 and result["truncated"] is True
    assert "2 out of 5 ad groups" in result["truncated_note"]
    assert result["campaigns_not_read"] == 3
    assert {c["campaign_id"]: c["ad_groups_not_read"] for c in result["not_read"]} == {"b": 1, "a": 1, "paused": 1}


def test_lists_stop_after_a_while(monkeypatch):
    clock = iter(range(0, 1000, 25))
    monkeypatch.setattr(read.time, "monotonic", lambda: next(clock))
    result, asked = _structure(read.get_microsoft_ads, GROUPS)
    assert len(asked) == 2 and result["truncated"] is True


def test_lists_that_fit_are_complete():
    result, asked = _structure(read.get_microsoft_ads, GROUPS)
    assert len(asked) == 5 and result["total_ads"] == 10
    assert "truncated" not in result and "not_read" not in result


def test_one_ad_group_is_always_read_whole(monkeypatch):
    monkeypatch.setattr(read, "MAX_LIST_ROWS", 3)
    result, asked = _structure(read.get_microsoft_ads, GROUPS, per_group=9, ad_group_id="p1")
    assert asked == ["p1"] and result["total_ads"] == 9 and "truncated" not in result


# --- Cards whose change is gone ----------------------------------------------


def test_a_click_on_a_finished_card_is_told_apart_from_a_failure():
    from adloop.server import approve_change

    result = getattr(approve_change, "fn", approve_change)(plan_id="gone", code="x", action="apply")
    assert result["status"] == "NOT_PENDING" and "no longer pending" in result["error"]
