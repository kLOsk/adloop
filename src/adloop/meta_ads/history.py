"""Change history: who changed what in a Meta ad account, and when.

Source: ``act_{id}/activities``, the ad account's activity log. Seen live in
December 2026:

- ``since`` and ``until`` are timestamps; ``until`` alone as a date means the
  start of that day. Newest first, with cursor paging.
- ``object_type`` uses Meta's old names: CAMPAIGN_GROUP is a campaign,
  CAMPAIGN an ad set, ADGROUP an ad.
- ``extra_data`` is JSON in a string whose shape depends on the event: plain
  old and new values, amounts in the currency's smallest unit
  (``payment_amount``), or a targeting as lines of text. A shape this module
  does not know is left out rather than guessed at.
- ``oid`` is one object without what is below it (``add_children`` changed
  nothing), so a campaign's ad sets and ads go along in ``extra_oids``.
- Meta's own actions (review results, for example) have the actor id 0.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from adloop.meta_ads.client import read_rows
from adloop.meta_ads.read import (
    _WHOLE_UNIT_CURRENCIES, _check_choice, _dicts, _finish, _named, _numeric_id, _owned, _parse_date, _today,
    account_meta, from_minor,
)

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

# What the caller can ask for → Meta's category.
CATEGORIES = {
    "account": "ACCOUNT", "campaign": "CAMPAIGN", "ad_set": "AD_SET", "ad": "AD", "budget": "BUDGET", "bid": "BID",
    "status": "STATUS", "targeting": "TARGETING", "audience": "AUDIENCE", "dates": "DATE",
}
_FIELDS = ("event_type", "translated_event_type", "event_time", "actor_id", "actor_name", "object_id",
           "object_name", "object_type", "extra_data")
_OPTIONAL = ("application_name", "tool")
_OBJECTS = {"CAMPAIGN_GROUP": "campaign", "CAMPAIGN": "ad_set", "ADGROUP": "ad", "ACCOUNT": "account"}
# Edits of an ad set that can start Meta's learning phase again.
_RELEARNING = {
    "update_ad_set_target_spec": "targeting", "update_ad_set_optimization_goal": "optimization goal",
    "update_ad_set_bid_strategy": "bid strategy", "update_ad_set_bidding": "bid", "update_ad_set_budget": "budget",
}
_MONEY_EVENTS = ("budget", "bid", "spend_cap", "spend_limit", "cost_target")
_MAX_TEXT = 500
MAX_LIMIT = 1000
# Ids that go along in the address of one request.
_MAX_BELOW = 150


def _zone(name: str | None) -> tzinfo:
    try:
        return ZoneInfo(str(name or ""))
    except (ValueError, OSError, KeyError):
        return timezone.utc


def _cut(text: str) -> str:
    return text if len(text) <= _MAX_TEXT else text[:_MAX_TEXT].rstrip() + " …"


def _lines(value: list) -> str | None:
    """A targeting as Meta writes it: ``[{"content": "Age:", "children": ["25 - 60"]}]``."""
    parts = []
    for line in _dicts(value):
        children = ", ".join(str(c) for c in line.get("children") or [] if not isinstance(c, (dict, list)))
        parts.append(f"{str(line.get('content') or '').strip()} {children}".strip())
    return _cut("; ".join(p for p in parts if p)) or None


def _value(value: Any, side: str, currency: str | None, money: bool) -> str | None:
    """One old or new value as text; None when empty or in an unknown shape."""
    if value in (None, "", [], {}):
        return None
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, list):
        return _lines(value) if _dicts(value) else _cut(", ".join(str(v) for v in value))
    if isinstance(value, dict):
        if "time_start" in value or "time_stop" in value:  # A schedule, already in words.
            return _cut(f"{value.get('time_start') or 'no start'} to {value.get('time_stop') or 'no end date'}")
        if value.get("type") != "payment_amount":
            return None
        unit = str(value.get("currency") or currency or "")
        text = _value(value.get(side, value.get("value")), side, unit, True)
        label = value.get("additional_value")
        return f"{text} ({label})" if text and isinstance(label, str) and label else text
    if money:
        amount = from_minor(value, currency)
        if amount is None:
            return None
        digits = 0 if str(currency or "").upper() in _WHOLE_UNIT_CURRENCIES else 2
        return f"{amount:.{digits}f} {currency or ''}".strip()
    return _cut(str(value))


def _extra(event: dict) -> dict:
    raw = event.get("extra_data")
    try:
        data = json.loads(raw) if isinstance(raw, str) and raw else raw
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _change(data: dict, currency: str | None) -> tuple[str | None, str | None]:
    """(old, new) from ``extra_data``."""
    money = data.get("type") == "payment_amount"
    unit = str(data.get("currency") or currency or "") or None
    return (_value(data.get("old_value"), "old_value", unit, money),
            _value(data.get("new_value"), "new_value", unit, money))


def _local(value: Any, zone: tzinfo) -> str:
    try:
        moment = datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return str(value or "")
    return moment.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")


def _row(event: dict, zone: tzinfo, currency: str | None) -> dict:
    old, new = _change(_extra(event), currency)
    kind = str(event.get("object_type") or "")
    return {
        "time": _local(event.get("event_time"), zone),
        "change": event.get("translated_event_type") or str(event.get("event_type") or "").replace("_", " "),
        "event_type": event.get("event_type"),
        "object": _OBJECTS.get(kind, kind.lower() or None),
        "object_id": str(event.get("object_id") or "") or None,
        "object_name": event.get("object_name"),
        "old_value": old,
        "new_value": new,
        "changed_by": event.get("actor_name"),
        "by_meta": str(event.get("actor_id") or "") == "0",
        "tool": event.get("tool") or event.get("application_name"),
    }


def _below(config: AdLoopConfig, parent: str, edges: tuple[str, ...]) -> tuple[list[str], bool]:
    """Ids of the ad sets and ads under a campaign or ad set, and whether some were left out."""
    ids: list[str] = []
    cut = False
    for edge in edges:
        room = _MAX_BELOW - len(ids)
        if room <= 0:
            return ids, True
        found = read_rows(config, f"{parent}/{edge}", {}, fields=("id",), limit=100, max_rows=room)
        ids += [str(r["id"]) for r in found.rows if r.get("id")]
        cut = cut or found.truncated
    return ids, cut


def get_meta_change_history(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    campaign_id: str = "",
    ad_set_id: str = "",
    category: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    limit: int = 100,
) -> dict:
    """Changes in the ad account, newest first, with who made them and with which tool."""
    category = (category or "").strip().lower()
    if category:
        _check_choice("category", category, CATEGORIES)
    limit = max(1, min(int(limit or 100), MAX_LIMIT))
    campaign, ad_set = _numeric_id("campaign_id", campaign_id), _numeric_id("ad_set_id", ad_set_id)
    if campaign and ad_set:
        raise ValueError("Pass campaign_id or ad_set_id, not both.")
    meta = account_meta(config, ad_account_id)
    account, currency = meta["ad_account_id"], meta["currency"]
    today, zone_name = _today(meta["time_zone"])
    end = _parse_date(date_range_end, default=today)
    start = _parse_date(date_range_start, default=end - timedelta(days=29))
    if start > end:
        raise ValueError("date_range_start must not be after date_range_end.")
    if end > today:
        raise ValueError("date_range_end cannot be in the future.")
    zone = _zone(zone_name)

    def midnight(day: date) -> int:
        return int(datetime.combine(day, time.min, tzinfo=zone).timestamp())

    params: dict[str, Any] = {"since": midnight(start), "until": midnight(end + timedelta(days=1)) - 1}
    if category:
        params["category"] = CATEGORIES[category]
    notes: list[str] = []
    parent = campaign or ad_set
    if parent:
        _owned(config, account, parent, "campaign" if campaign else "ad set")
        below, cut = _below(config, parent, ("adsets", "ads") if campaign else ("ads",))
        params["oid"] = parent
        if below:
            params["extra_oids"] = below
        if cut:
            notes.append(
                f"This {'campaign' if campaign else 'ad set'} holds more than {_MAX_BELOW} ad sets and ads; the "
                "history covers the first ones. Pass ad_set_id, or read the whole account's history."
            )
    found = read_rows(config, f"act_{account}/activities", params, fields=_FIELDS, optional=_OPTIONAL,
                      limit=min(limit, 100), max_rows=limit)
    rows = [_row(e, zone, currency) for e in found.rows]

    insights: list[str] = []
    money = [r for r in rows if any(w in str(r["event_type"]) for w in _MONEY_EVENTS) and not r["by_meta"]]
    if money:
        insights.append(f"{len(money)} budget or bid change(s) in this window; check them first when spend or "
                        "results moved.")
    edited: dict[str, dict] = {}
    recent = (today - timedelta(days=6)).isoformat()
    for event, r in zip(found.rows, rows, strict=True):
        what = _RELEARNING.get(str(r["event_type"]))
        # Setting an ad set up writes the same events, without an old value.
        if what and r["time"][:10] >= recent and _extra(event).get("old_value") not in (None, "", [], {}):
            entry = edited.setdefault(str(r["object_id"]), {"name": r["object_name"], "what": []})
            if what not in entry["what"]:
                entry["what"].append(what)
    if edited:
        named = [{"name": e["name"], "what": ", ".join(e["what"])} for e in edited.values()]
        insights.append(
            f"{len(named)} ad set(s) were edited in the last 7 days in a way that can restart the learning phase: "
            f"{_named(named, extra='what')}. Judge their results once delivery has settled."
        )
    rejected = [r for r in rows if r["event_type"] == "ad_review_declined"]
    if rejected:
        insights.append(f"Meta rejected {len(rejected)} ad(s) in review: {_named(rejected, 'object_name')}. "
                        "get_meta_ads shows the reasons.")
    if not rows:
        insights.append("No changes in this window" + (" that match the filters." if category or parent else "."))

    result: dict[str, Any] = {
        "ad_account_id": account,
        "date_range": {"start": start.isoformat(), "end": end.isoformat(), "time_zone": zone_name},
        "campaign_id": campaign or None,
        "ad_set_id": ad_set or None,
        "category": category or None,
        "changes": rows,
        "total": len(rows),
        "by_person": dict(Counter("Meta" if r["by_meta"] else r["changed_by"] or "(not named)" for r in rows)
                          .most_common()),
        "by_change": dict(Counter(str(r["change"]) for r in rows).most_common()),
        "insights": insights,
        "note": (
            "Newest first, times in the account's time zone. by_meta marks what Meta did itself, such as review "
            "results. old_value and new_value are empty where Meta's log gives no plain value."
        ),
    }
    if notes:
        result["notes"] = notes
    _finish(result, found, "changes", "narrow the dates")
    if found.truncated:
        result["truncated_note"] = (
            f"The newest {limit} changes; there are more in this window. Counts and insights cover these only. "
            "Narrow the dates, pass a category or raise limit."
        )
    return result
