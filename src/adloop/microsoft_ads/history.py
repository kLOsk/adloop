"""Change history: who changed what in a Microsoft Advertising account, and when.

Source: the Reporting service's ``SearchCampaignChangeHistoryReportRequest``
(the only change history report the API reference lists). Seen live on a
test account, December 2026:

- No Aggregation; ``DateTime`` comes as ``MM/DD/YYYY HH:MM:SS`` in the
  campaign's time zone (the request asks for the account's).
- ``HowChanged`` reads Added, Changed or Removed (the filter value for
  removals is "Deleted"). ``ChangedBy`` is the signed-in user's email for
  changes made through the API, and "Administrator" for Microsoft's own
  (editorial review, for example). ``Tool`` reads "Microsoft Advertising API"
  for API changes and is empty for some account events.
- A filter on ``ItemChanged`` left the report unfinished after 90 seconds
  twice, so the item kind is filtered here, after the download. Narrowing to
  one campaign (``Scope.Campaigns``) works.
- History shows up about an hour after a change (Reporting reference).
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from adloop.microsoft_ads.client import report_time, run_report
from adloop.microsoft_ads.read import (
    _check_choice,
    _customer,
    _parse_date,
    _zone,
    account_meta,
)

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

_COLUMNS = ["DateTime", "ChangedBy", "Tool", "CampaignId", "CampaignName", "AdGroupId", "AdGroupName", "ItemChanged",
            "AttributeChanged", "HowChanged", "OldValue", "NewValue", "EntityName", "EntityId", "Keyword", "AdTitle"]
_HOW = {"added": "Added", "changed": "Changed", "removed": "Deleted"}
# Item kinds as the filter offers them, matched against the report's own words.
ITEM_KINDS = {
    "campaign": ("campaign", "language"),
    "ad_group": ("ad group",),
    "ad": ("ad",),
    "keyword": ("keyword",),
    "audience": ("audience",),
    "extension": ("extension",),
    "negative_keyword": ("negative keyword",),
    "account": ("account", "user", "conversion goal"),
}
_MONEY_ATTRIBUTES = ("budget", "bid", "cpc", "cpa", "roas")
MAX_DAYS = 3 * 365
MAX_LIMIT = 2000


def _kind_of(item: str) -> str:
    """Which filter kind a report ItemChanged belongs to ("" when none matches)."""
    text = (item or "").strip().lower()
    if "negative keyword" in text:
        return "negative_keyword"
    if "audience" in text:
        return "audience"
    if "extension" in text:
        return "extension"
    if text == "ad group" or text.startswith("ad group"):
        return "ad_group"
    if text == "ad" or (text.startswith("ad ") and not text.startswith("ad group")):
        return "ad"
    for kind, words in ITEM_KINDS.items():
        if any(text == w or text.startswith(w) for w in words):
            return kind
    return ""


def _when(value: str) -> str:
    try:
        return datetime.strptime(value.strip(), "%m/%d/%Y %H:%M:%S").isoformat(sep=" ")
    except ValueError:
        return value


def _clean(value: str) -> str | None:
    value = (value or "").strip()
    return None if value in ("", "None") else value


def get_microsoft_change_history(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    campaign_id: str = "",
    item: str = "",
    how: str = "",
    changed_by: str = "",
    limit: int = 200,
) -> dict:
    """Changes in the account, newest first, with who made them and with which tool."""
    item = (item or "").strip().lower()
    how = (how or "").strip().lower()
    if item:
        _check_choice("item", item, ITEM_KINDS)
    if how:
        _check_choice("how", how, _HOW)
    limit = max(1, min(int(limit or 200), MAX_LIMIT))
    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    today = datetime.now(_zone(meta["time_zone"])).date()
    end = _parse_date(date_range_end, default=today)
    start = _parse_date(date_range_start, default=end - timedelta(days=29))
    if start > end:
        raise ValueError("date_range_start is after date_range_end.")
    notes: list[str] = []
    if (end - start).days > MAX_DAYS:
        start = end - timedelta(days=MAX_DAYS)
        notes.append(f"The window was shortened to {MAX_DAYS} days, starting {start.isoformat()}.")
    end = min(end, today)

    campaign_id = str(campaign_id or "").strip()
    scope = ({"Campaigns": [{"AccountId": account, "CampaignId": campaign_id}]} if campaign_id
             else {"AccountIds": [account]})
    request: dict = {
        "Type": "SearchCampaignChangeHistoryReportRequest",
        "ReportName": "AdLoop change history",
        "Columns": _COLUMNS,
        "Scope": scope,
        "Time": report_time(start, end, meta["time_zone"]),
    }
    if how:
        request["Filter"] = {"HowChanged": _HOW[how]}
    raw = run_report(config, request, account_id=account, customer_id=_customer(config, meta))

    who = (changed_by or "").strip().lower()
    rows = []
    for r in raw:
        kind = _kind_of(r.get("ItemChanged", ""))
        if item and kind != item:
            continue
        if who and who not in (r.get("ChangedBy") or "").lower():
            continue
        rows.append({
            "time": _when(r.get("DateTime", "")),
            "changed_by": _clean(r.get("ChangedBy", "")),
            "tool": _clean(r.get("Tool", "")),
            "item": r.get("ItemChanged") or "",
            "attribute": _clean(r.get("AttributeChanged", "")),
            "how": r.get("HowChanged") or "",
            "old_value": _clean(r.get("OldValue", "")),
            "new_value": _clean(r.get("NewValue", "")),
            "entity_name": _clean(r.get("EntityName", "")),
            "entity_id": _clean(r.get("EntityId", "")),
            "campaign_id": _clean(r.get("CampaignId", "")),
            "campaign_name": _clean(r.get("CampaignName", "")),
            "ad_group_name": _clean(r.get("AdGroupName", "")),
            "keyword": _clean(r.get("Keyword", "")),
            "ad_title": _clean(r.get("AdTitle", "")),
        })
    rows.sort(key=lambda x: x["time"], reverse=True)

    insights: list[str] = []
    by_microsoft = [r for r in rows if (r["changed_by"] or "").lower() == "administrator"]
    if by_microsoft:
        kinds = Counter(f"{r['item']} {r['attribute'] or ''}".strip() for r in by_microsoft).most_common(3)
        insights.append(f"{len(by_microsoft)} change(s) were made by Microsoft itself (ChangedBy 'Administrator'), "
                        "e.g. " + ", ".join(f"{k} ×{n}" for k, n in kinds) + ".")
    money = [r for r in rows if r["attribute"] and any(w in r["attribute"].lower() for w in _MONEY_ATTRIBUTES)]
    if money:
        insights.append(f"{len(money)} budget or bid change(s) in this window; check them first when spend or "
                        "traffic moved.")
    status = [r for r in rows if (r["attribute"] or "").lower() == "status"]
    if status:
        insights.append(f"{len(status)} status change(s) (paused, enabled, deleted).")
    if end == today:
        notes.append("Changes appear in this report about an hour after they are made.")
    if not rows:
        insights.append("No changes in this window" + (" that match the filters." if item or how or who else "."))

    truncated = len(rows) > limit
    shown = rows[:limit]
    return {
        "ad_account_id": account,
        "date_range": {"start": start.isoformat(), "end": end.isoformat(), "time_zone": meta["time_zone"]},
        "campaign_id": campaign_id or None,
        "total_changes": len(rows),
        "truncated": truncated,
        "by_item": dict(Counter(r["item"] for r in rows).most_common()),
        "by_user": dict(Counter(r["changed_by"] or "(not named)" for r in rows).most_common()),
        "by_tool": dict(Counter(r["tool"] or "(not named)" for r in rows).most_common()),
        "by_day": dict(sorted(Counter(r["time"][:10] for r in rows).items(), reverse=True)),
        "changes": shown,
        "insights": insights,
        "notes": notes + ([f"Showing the newest {limit} of {len(rows)}; narrow the dates or filters to see older ones."]
                          if truncated else []),
    }


__all__ = ["ITEM_KINDS", "get_microsoft_change_history"]
