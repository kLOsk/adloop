"""Meta conversion tracking audit: pixels, custom conversions, what ad sets optimize for.

Reads, all with ``ads_read``:

- ``act_{id}/adspixels``: the account's pixels (Meta also calls them
  datasets) with ``last_fired_time``, the last event Meta received.
- ``act_{id}/customconversions``: conversions defined by a rule on a pixel.
- ``act_{id}/adsets``: ``promoted_object`` names the pixel and event an ad
  set optimizes for.
- ``act_{id}/insights``: the website events Meta credited to the ads.

Which events a pixel receives (``{pixel}/stats``) is refused to a token with
``ads_read`` alone ("Permission Denied", seen December 2026), so that list
stays in Meta's Events Manager and the answer says so.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from adloop.meta_ads.client import meta_get, read_rows
from adloop.meta_ads.read import (
    _GONE, _account_insights, _action_counts, _count, _dict, _list_cut, _named, _num, _refused_note, _today,
    account_meta,
)

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

_PIXEL_FIELDS = ("id", "name")
_PIXEL_OPTIONAL = (
    "last_fired_time", "creation_time", "is_unavailable", "data_use_setting", "enable_automatic_matching",
    "first_party_cookie_status",
)
_CUSTOM_FIELDS = ("id", "name", "custom_event_type")
_CUSTOM_OPTIONAL = ("is_archived", "is_unavailable", "first_fired_time", "last_fired_time",
                    "default_conversion_value", "pixel{id,name}", "rule")
_AD_SET_FIELDS = ("id", "name", "effective_status", "optimization_goal", "promoted_object")
# Optimization goals that work toward an event on the website or in the app.
_EVENT_GOALS = {"OFFSITE_CONVERSIONS", "VALUE"}
_WEBSITE_ACTION = "offsite_conversion."
_STALE_DAYS = 7
_WINDOW_DAYS = 30
_MAX_RULE = 300


def _moment(value: Any) -> datetime | None:
    number = _num(value)
    try:
        if number is not None:
            return datetime.fromtimestamp(number, tz=timezone.utc) if number > 0 else None
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%S%z")
    except (ValueError, OverflowError, OSError):
        return None


def _day(moment: datetime | None) -> str | None:
    return moment.date().isoformat() if moment else None


def _credited(config: AdLoopConfig, account: str, time_zone: str | None) -> dict[str, Any]:
    """Website events credited to the ads in the last 30 days, per Meta's action type."""
    today, zone = _today(time_zone)
    end = today - timedelta(days=1)
    start = end - timedelta(days=_WINDOW_DAYS - 1)
    payload = meta_get(config, f"act_{account}/insights", {
        "level": "account", "fields": "spend,actions",
        "time_range": {"since": start.isoformat(), "until": end.isoformat()},
    })
    row = _dict(next(iter(payload.get("data") or []), {}))
    events = {k: _count(v) for k, v in _action_counts(row.get("actions")).items() if k.startswith(_WEBSITE_ACTION)}
    return {
        "date_range": {"start": start.isoformat(), "end": end.isoformat(), "time_zone": zone},
        "spend": round(_num(row.get("spend")) or 0.0, 2),
        "website_events": dict(sorted(events.items(), key=lambda e: -e[1])),
    }


def get_meta_conversion_setup(config: AdLoopConfig, *, ad_account_id: str = "") -> dict:
    """Pixels, custom conversions and the events ad sets optimize for, with what is missing."""
    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    now = datetime.now(timezone.utc)
    stale_before = now - timedelta(days=_STALE_DAYS)

    pixels = read_rows(config, f"act_{account}/adspixels", {}, fields=_PIXEL_FIELDS, optional=_PIXEL_OPTIONAL,
                       limit=100)
    customs = read_rows(config, f"act_{account}/customconversions", {}, fields=_CUSTOM_FIELDS,
                        optional=_CUSTOM_OPTIONAL, limit=100)
    ad_sets = read_rows(config, f"act_{account}/adsets", {}, fields=_AD_SET_FIELDS, limit=100)
    credited = _credited(config, account, meta["time_zone"])

    knows_firing = "last_fired_time" not in pixels.refused_fields
    fired: dict[str, datetime | None] = {}
    pixel_rows = []
    for p in pixels.rows:
        pixel = str(p.get("id") or "")
        fired[pixel] = _moment(p.get("last_fired_time"))
        pixel_rows.append({
            "pixel_id": pixel,
            "name": p.get("name"),
            "last_event_received": _day(fired[pixel]),
            "created": _day(_moment(p.get("creation_time"))),
            "unavailable": bool(p.get("is_unavailable")),
            "data_use": p.get("data_use_setting"),
            "automatic_matching": p.get("enable_automatic_matching"),
            "first_party_cookie": p.get("first_party_cookie_status"),
        })
    pixel_names = {r["pixel_id"]: r["name"] for r in pixel_rows}

    custom_rows = []
    for c in customs.rows:
        rule = str(c.get("rule") or "")
        last = _moment(c.get("last_fired_time"))
        custom_rows.append({
            "custom_conversion_id": str(c.get("id") or ""),
            "name": c.get("name"),
            "category": c.get("custom_event_type"),
            "pixel_id": str(_dict(c.get("pixel")).get("id") or "") or None,
            "rule": rule[:_MAX_RULE] or None,
            "value": _num(c.get("default_conversion_value")) or None,
            "archived": bool(c.get("is_archived")),
            "unavailable": bool(c.get("is_unavailable")),
            "first_recorded": _day(_moment(c.get("first_fired_time"))),
            "last_recorded": _day(last),
        })
    customs_by_id = {r["custom_conversion_id"]: r for r in custom_rows}

    goals: dict[tuple, dict] = {}
    live = [s for s in ad_sets.rows if s.get("effective_status") not in _GONE]
    active = [s for s in live if s.get("effective_status") == "ACTIVE"]
    for s in live:
        target = _dict(s.get("promoted_object"))
        pixel, custom = str(target.get("pixel_id") or ""), str(target.get("custom_conversion_id") or "")
        event = target.get("custom_event_str") or target.get("custom_event_type")
        if not pixel and not custom:
            continue
        known = customs_by_id.get(custom, {})
        pixel = pixel or str(known.get("pixel_id") or "")  # an ad set may name the custom conversion alone
        goal = goals.setdefault((pixel, custom, event, s.get("optimization_goal")), {
            "optimization_goal": s.get("optimization_goal"),
            "event": event,
            "custom_conversion": (known.get("name") or custom) if custom else None,
            "pixel_id": pixel or None,
            "pixel_name": pixel_names.get(pixel),
            "ad_sets": 0,
            "active_ad_sets": 0,
            "ad_set_names": [],
        })
        goal["ad_sets"] += 1
        goal["active_ad_sets"] += s in active
        if len(goal["ad_set_names"]) < 10:
            goal["ad_set_names"].append(s.get("name"))
    goal_rows = sorted(goals.values(), key=lambda g: (-g["active_ad_sets"], -g["ad_sets"]))

    insights = _account_insights(meta)
    if not pixel_rows:
        insights.append(
            "The ad account has no pixel, so Meta sees no website visits or conversions and cannot optimize for "
            "them. Create one in Meta's Events Manager and load it on the site after the visitor's consent."
        )
    elif knows_firing:
        silent = [r for r in pixel_rows if not fired[r["pixel_id"]]]
        old = [r for r in pixel_rows if (seen := fired[r["pixel_id"]]) and seen < stale_before]
        if silent:
            insights.append(f"{len(silent)} pixel(s) have never sent an event: {_named(silent)}. They are not on a "
                            "website yet, or the consent banner never lets them load.")
        if old:
            insights.append(
                f"{len(old)} pixel(s) sent nothing in the last {_STALE_DAYS} days: "
                f"{_named(old, extra='last_event_received')}. Check that the pixel is still on the pages and that "
                "the consent banner loads it."
            )
    gone = [r for r in pixel_rows if r["unavailable"]]
    if gone:
        insights.append(f"Meta marks {len(gone)} pixel(s) as unavailable: {_named(gone)}.")
    held_back = [r for r in pixel_rows if r["data_use"] == "analytics_only"]
    if held_back:
        insights.append(f"{len(held_back)} pixel(s) are set to analytics only, so their data is not used for ads: "
                        f"{_named(held_back)}.")

    foreign = [g for g in goal_rows if g["active_ad_sets"] and g["pixel_id"] and g["pixel_id"] not in pixel_names]
    if foreign and not pixels.truncated:
        insights.append(
            f"{sum(g['active_ad_sets'] for g in foreign)} active ad set(s) optimize for a pixel this ad account does "
            f"not list: {', '.join(str(g['pixel_id']) for g in foreign[:5])}."
        )
    if knows_firing:
        blind = [g for g in goal_rows if g["active_ad_sets"] and g["pixel_id"] in fired
                 and (fired[g["pixel_id"]] is None or fired[g["pixel_id"]] < stale_before)]
        if blind:
            insights.append(
                f"{sum(g['active_ad_sets'] for g in blind)} active ad set(s) optimize for an event of a pixel that "
                f"sent nothing in the last {_STALE_DAYS} days, so Meta is working without a signal. Fix the "
                "tracking before judging or raising these budgets."
            )
    dead = [r for r in custom_rows if not r["archived"] and not r["last_recorded"]]
    if dead and "last_fired_time" not in customs.refused_fields:
        insights.append(f"{len(dead)} custom conversion(s) have never been recorded: {_named(dead)}. Check the rule "
                        "against the site.")
    if credited["spend"] and pixel_rows and not credited["website_events"]:
        insights.append(
            f"The ads spent {credited['spend']} {meta['currency'] or ''} in the last {_WINDOW_DAYS} days and Meta "
            "credited no website event to them. Visitors who decline tracking are not counted, but none at all "
            "usually means the tracking is broken or missing."
        )
    without_event = [s for s in active if not {"pixel_id", "custom_conversion_id"} & set(_dict(s.get("promoted_object")))
                     and s.get("optimization_goal") not in _EVENT_GOALS]
    if active and pixel_rows and len(without_event) == len(active):
        insights.append("No active ad set optimizes for a website event; they work toward "
                        + ", ".join(sorted({str(s.get("optimization_goal")) for s in active})) + ".")

    result: dict[str, Any] = {
        "ad_account_id": account,
        "currency": meta["currency"],
        "pixels": pixel_rows,
        "custom_conversions": custom_rows,
        "optimized_events": goal_rows,
        "credited_to_ads": credited,
        "insights": insights,
        "note": (
            "last_event_received is the last event from any visitor, also those who never saw an ad; credited_to_ads "
            "counts only what Meta attributes to the ads, per Meta action type, and types overlap, so never add "
            "them up. Which events each pixel receives, and their quality, is in Meta's Events Manager: Meta "
            "doesn't give it to a read-only connection."
        ),
    }
    notes = []
    if ad_sets.truncated:
        notes.append("The account has more ad sets than were read, so optimized_events may be incomplete.")
    refused = [*pixels.refused_fields, *customs.refused_fields]
    if refused:
        notes.append(_refused_note(refused))
    if notes:
        result["notes"] = notes
    if pixels.truncated or customs.truncated:
        result.update(_list_cut("pixels or custom conversions", "look in Meta's Events Manager"))
    return result


__all__ = ["get_meta_conversion_setup"]
