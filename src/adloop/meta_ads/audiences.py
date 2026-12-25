"""Meta audiences: custom, lookalike and saved ones, and where they are used.

- ``act_{id}/customaudiences``: customer lists, website, app and engagement
  audiences, and lookalikes. Meta gives the size as a rounded range and -1
  where it has none. ``delivery_status`` says whether ads can use the audience
  (200 yes, 300 too small, 400 and above no), ``operation_status`` what became
  of the last update.
- ``act_{id}/saved_audiences``: targetings saved for reuse.
- The ad sets' targeting tells which audiences are included or excluded. An
  audience on its own does not know its ad sets.

No member of an audience is ever read; Meta offers none.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from adloop.meta_ads.client import read_rows
from adloop.meta_ads.read import (
    _GONE, _account_insights, _dict, _dicts, _list_cut, _named, _num, _refused_note, account_meta,
    targeting_summary,
)

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

_CUSTOM_FIELDS = ("id", "name", "subtype", "description")
_CUSTOM_OPTIONAL = (
    "approximate_count_lower_bound", "approximate_count_upper_bound", "delivery_status", "operation_status",
    "lookalike_spec", "retention_days", "time_created", "time_updated", "time_content_updated",
)
_SAVED_FIELDS = ("id", "name", "targeting")
_SAVED_OPTIONAL = ("description", "approximate_count_lower_bound", "approximate_count_upper_bound", "time_updated")
_TYPES = {
    "CUSTOM": "customer list", "WEBSITE": "website visitors", "APP": "app activity",
    "ENGAGEMENT": "engagement on Facebook or Instagram", "VIDEO": "video viewers", "LOOKALIKE": "lookalike",
    "OFFLINE_CONVERSION": "offline activity", "PARTNER": "partner", "MEASUREMENT": "measurement",
    "BAG_OF_ACCOUNTS": "combination of audiences", "STUDY_RULE_AUDIENCE": "study",
}


def _day_of(value: Any) -> str | None:
    """Audience times are Unix seconds, or an ISO date on saved audiences."""
    from datetime import datetime, timezone

    number = _num(value)
    if number is None:
        text = str(value or "")
        return text[:10] if len(text) >= 10 and text[4] == "-" else None
    if number <= 0:
        return None
    try:
        return datetime.fromtimestamp(number, tz=timezone.utc).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _size(row: dict) -> dict | None:
    low, high = _num(row.get("approximate_count_lower_bound")), _num(row.get("approximate_count_upper_bound"))
    if low is None or high is None or low < 0 or high < 0:
        return None
    return {"from": int(low), "to": int(high)}


def _status(value: Any) -> tuple[int | None, str | None]:
    code = _num(_dict(value).get("code"))
    return (int(code) if code is not None else None), (_dict(value).get("description") or None)


def _lookalike(spec: Any) -> dict | None:
    spec = _dict(spec)
    if not spec:
        return None
    ratio, start = _num(spec.get("ratio")), _num(spec.get("starting_ratio"))
    share = None
    if ratio is not None:
        share = f"{start * 100:g} to {ratio * 100:g} %" if start else f"top {ratio * 100:g} %"
    country = spec.get("country") or ", ".join(
        str(c) for c in _dict(_dict(spec.get("location_spec")).get("geo_locations")).get("countries") or []
    )
    return {
        "country": country or None,
        "share_of_country": share,
        "based_on": [o.get("name") or o.get("id") for o in _dicts(spec.get("origin"))],
    }


def _usage(config: AdLoopConfig, account: str) -> tuple[dict[str, dict[str, list[dict]]], Any]:
    """audience id → the ad sets that include or exclude it."""
    found = read_rows(config, f"act_{account}/adsets", {}, fields=("id", "name", "effective_status", "targeting"),
                      limit=100)
    used: dict[str, dict[str, list[dict]]] = {}
    for s in found.rows:
        if s.get("effective_status") in _GONE:
            continue
        targeting = _dict(s.get("targeting"))
        ref = {"ad_set_id": str(s.get("id") or ""), "name": s.get("name"), "effective_status": s.get("effective_status")}
        groups = [targeting, *_dicts(targeting.get("flexible_spec"))]
        included = {str(a.get("id")) for g in groups for a in _dicts(g.get("custom_audiences"))}
        exclusions = [targeting.get("excluded_custom_audiences"), _dict(targeting.get("exclusions")).get("custom_audiences")]
        excluded = {str(a.get("id")) for e in exclusions for a in _dicts(e)}
        for side, ids in (("included_by", included), ("excluded_by", excluded)):
            for audience in ids:
                used.setdefault(audience, {"included_by": [], "excluded_by": []})[side].append(ref)
    return used, found


def get_meta_audiences(config: AdLoopConfig, *, ad_account_id: str = "") -> dict:
    """The ad account's audiences with size, status and the ad sets using them."""
    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    found = read_rows(config, f"act_{account}/customaudiences", {}, fields=_CUSTOM_FIELDS, optional=_CUSTOM_OPTIONAL,
                      limit=100)
    saved = read_rows(config, f"act_{account}/saved_audiences", {}, fields=_SAVED_FIELDS, optional=_SAVED_OPTIONAL,
                      limit=100)
    used, ad_sets = _usage(config, account)

    rows = []
    for a in found.rows:
        audience = str(a.get("id") or "")
        subtype = str(a.get("subtype") or "")
        delivery, delivery_text = _status(a.get("delivery_status"))
        operation, operation_text = _status(a.get("operation_status"))
        usage = used.get(audience, {"included_by": [], "excluded_by": []})
        rows.append({
            "audience_id": audience,
            "name": a.get("name"),
            "type": _TYPES.get(subtype, subtype.replace("_", " ").lower() or None),
            "description": a.get("description") or None,
            "size": _size(a),
            "usable": None if delivery is None else delivery < 300,
            "delivery_status": delivery_text,
            # 200 is "normal"; everything else says what is wrong or going on.
            "last_update_status": operation_text if operation not in (None, 0, 200) else None,
            "retention_days": a.get("retention_days") or None,
            "lookalike": _lookalike(a.get("lookalike_spec")),
            "created": _day_of(a.get("time_created")),
            "updated": _day_of(a.get("time_content_updated") or a.get("time_updated")),
            **usage,
        })
    saved_rows = [{
        "saved_audience_id": str(s.get("id") or ""),
        "name": s.get("name"),
        "description": s.get("description") or None,
        "size": _size(s),
        "targeting_summary": targeting_summary(s.get("targeting")),
        "updated": _day_of(s.get("time_updated")),
    } for s in saved.rows]

    insights = _account_insights(meta)
    if not rows:
        insights.append(
            "The ad account has no custom audiences, so its ads can neither address website visitors or customers "
            "again nor leave existing customers out."
        )

    def active(row: dict, side: str) -> list[dict]:
        return [s for s in row[side] if s["effective_status"] == "ACTIVE"]

    broken = [r for r in rows if r["usable"] is False and (active(r, "included_by") or active(r, "excluded_by"))]
    if broken:
        insights.append(
            f"{len(broken)} audience(s) that ads cannot use at the moment are set in active ad sets: "
            f"{_named(broken, extra='delivery_status')}."
        )
    idle = [r for r in rows if r["usable"] is False and r not in broken]
    if idle:
        insights.append(f"{len(idle)} audience(s) cannot be used at the moment: "
                        f"{_named(idle, extra='delivery_status')}.")
    warned = [r for r in rows if r["last_update_status"] and r not in broken and r not in idle]
    if warned:
        insights.append(f"Meta reports a problem or a pending update for {len(warned)} audience(s): "
                        f"{_named(warned, extra='last_update_status')}.")
    if rows and not ad_sets.truncated:
        unused = [r for r in rows if not r["included_by"] and not r["excluded_by"]]
        if unused:
            insights.append(f"{len(unused)} audience(s) are in no ad set: {_named(unused)}.")

    result: dict[str, Any] = {
        "ad_account_id": account,
        "custom_audiences": rows,
        "saved_audiences": saved_rows,
        "total": len(rows),
        "insights": insights,
        "note": (
            "size is Meta's rounded estimate of people it can reach, not the length of a list; it is empty where "
            "Meta gives none. included_by and excluded_by name the ad sets, archived ones left out."
        ),
    }
    if saved.truncated:
        result["saved_audiences_truncated"] = True
    if ad_sets.truncated:
        result["notes"] = ["The account has more ad sets than were read, so included_by and excluded_by may be incomplete."]
    refused = [*found.refused_fields, *saved.refused_fields]
    if found.truncated:
        result.update(_list_cut("audiences", "look in Meta's Ads Manager under Audiences"))
    if refused:
        result["notes"] = [*result.get("notes", []), _refused_note(refused)]
    return result


__all__ = ["get_meta_audiences"]
