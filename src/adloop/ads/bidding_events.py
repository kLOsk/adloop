"""Seasonality adjustments and data exclusions: what Smart Bidding should know about a period.

Both are account-level resources that only steer Smart Bidding (target CPA,
target ROAS, Maximize conversions, Maximize conversion value); manual CPC
and Maximize clicks ignore them.

Seasonality adjustment (``bidding_seasonality_adjustment``)
    Looks ahead: "during this sale, expect the conversion rate to be 40%
    higher". Smart Bidding bids up (or down) for the period at once instead
    of learning it over days, and goes back afterwards. Google recommends it
    for short events of one to seven days; the API allows up to 14.

Data exclusion (``bidding_data_exclusion``)
    Looks back: "conversion tracking was broken on these days, ignore their
    data". Smart Bidding stops learning from the period, so a tracking
    outage does not make it cut bids for weeks.

Both take a period (start inclusive, end exclusive, in the account's time
zone, at most 14 days), a scope (chosen campaigns, whole channels: Search,
Shopping or Display, or the whole account) and optionally devices.

https://support.google.com/google-ads/answer/10369906 (seasonality)
https://support.google.com/google-ads/answer/10370710 (data exclusions)
"""

from __future__ import annotations

import datetime as _dt
from typing import TYPE_CHECKING, Any

from adloop.ads.bids import _blocked

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

KINDS = {
    "seasonality": {
        "resource": "bidding_seasonality_adjustment",
        "id_field": "seasonality_adjustment_id",
        "service": "BiddingSeasonalityAdjustmentService",
        "method": "mutate_bidding_seasonality_adjustments",
        "operation_type": "BiddingSeasonalityAdjustmentOperation",
        "path": "biddingSeasonalityAdjustments",
        "label": "seasonality adjustment",
    },
    "exclusion": {
        "resource": "bidding_data_exclusion",
        "id_field": "data_exclusion_id",
        "service": "BiddingDataExclusionService",
        "method": "mutate_bidding_data_exclusions",
        "operation_type": "BiddingDataExclusionOperation",
        "path": "biddingDataExclusions",
        "label": "data exclusion",
    },
}
OPERATIONS = {
    ("seasonality", "create"): "create_seasonality_adjustment",
    ("seasonality", "update"): "update_seasonality_adjustment",
    ("seasonality", "remove"): "remove_seasonality_adjustment",
    ("exclusion", "create"): "create_data_exclusion",
    ("exclusion", "update"): "update_data_exclusion",
    ("exclusion", "remove"): "remove_data_exclusion",
}
CHANNELS = ("SEARCH", "SHOPPING", "DISPLAY")
DEVICES = ("DESKTOP", "MOBILE", "TABLET")
SMART_BIDDING = {"TARGET_CPA", "TARGET_ROAS", "MAXIMIZE_CONVERSIONS", "MAXIMIZE_CONVERSION_VALUE"}
MAX_DAYS = 14
RECOMMENDED_DAYS = 7
MAX_CAMPAIGNS = 2000
# A conversion rate change this large (in either direction) needs a double confirmation.
BIG_CHANGE = 0.5
_FMT = "%Y-%m-%d %H:%M:%S"


def _fields(kind: str) -> str:
    r = KINDS[kind]["resource"]
    fields = [f"{r}.{KINDS[kind]['id_field']}", f"{r}.name", f"{r}.description", f"{r}.scope", f"{r}.status",
              f"{r}.start_date_time", f"{r}.end_date_time", f"{r}.devices", f"{r}.campaigns",
              f"{r}.advertising_channel_types"]
    if kind == "seasonality":
        fields.append(f"{r}.conversion_rate_modifier")
    return ", ".join(fields)


def _rows_to_events(kind: str, rows: list[dict]) -> list[dict]:
    r = KINDS[kind]["resource"]
    events = []
    for row in rows:
        def get(field: str) -> Any:
            return row.get(f"{r}.{field}")
        modifier = get("conversion_rate_modifier") if kind == "seasonality" else None
        events.append({
            "id": str(get(KINDS[kind]["id_field"]) or ""),
            "name": get("name") or "",
            "description": get("description") or "",
            "scope": str(get("scope") or ""),
            "status": str(get("status") or ""),
            "start": get("start_date_time") or "",
            "end": get("end_date_time") or "",
            "devices": [str(d) for d in (get("devices") or [])],
            "campaign_ids": [str(c).rsplit("/", 1)[-1] for c in (get("campaigns") or [])],
            "channels": [str(c) for c in (get("advertising_channel_types") or [])],
            **({"conversion_rate_change_pct": _pct(modifier)} if kind == "seasonality" else {}),
        })
    return events


def _pct(modifier: object) -> float | None:
    if modifier in (None, "", 0):
        return None
    return round((float(modifier) - 1) * 100, 1)


def _query(config: AdLoopConfig, customer_id: str, query: str) -> list[dict]:
    from adloop.ads.gaql import execute_query

    return execute_query(config, customer_id, query)


def _events(config: AdLoopConfig, customer_id: str, kind: str, *, include_removed: bool = False) -> list[dict]:
    r = KINDS[kind]["resource"]
    where = "" if include_removed else f" WHERE {r}.status != 'REMOVED'"
    return _rows_to_events(kind, _query(config, customer_id, f"SELECT {_fields(kind)} FROM {r}{where}"))


def _time_zone(config: AdLoopConfig, customer_id: str) -> str:
    rows = _query(config, customer_id, "SELECT customer.time_zone FROM customer LIMIT 1")
    return str(rows[0].get("customer.time_zone") or "") if rows else ""


def _now(time_zone: str) -> _dt.datetime:
    from zoneinfo import ZoneInfo

    try:
        zone = ZoneInfo(time_zone) if time_zone else _dt.timezone.utc
    except Exception:  # noqa: BLE001 - an unknown zone name falls back to UTC
        zone = _dt.timezone.utc
    return _dt.datetime.now(zone).replace(tzinfo=None, microsecond=0)


def _parse(text: str, *, end: bool) -> _dt.datetime | None:
    """``YYYY-MM-DD`` (a whole day: start of it, or for an end the start of the next) or with ``HH:MM[:SS]``."""
    text = " ".join(str(text or "").split())
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return _dt.datetime.strptime(text, fmt)
        except ValueError:
            pass
    try:
        day = _dt.datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return None
    return day + _dt.timedelta(days=1) if end else day


def get_smart_bidding_events(config: AdLoopConfig, *, customer_id: str = "", include_past: bool = False) -> dict:
    """Read-only: the account's seasonality adjustments and data exclusions."""
    time_zone = _time_zone(config, customer_id)
    now = _now(time_zone).strftime(_FMT)
    out: dict[str, Any] = {"time_zone": time_zone}
    insights: list[str] = []
    for kind, key in (("seasonality", "seasonality_adjustments"), ("exclusion", "data_exclusions")):
        events = _events(config, customer_id, kind)
        for e in events:
            e["state"] = "past" if e["end"] and e["end"] <= now else ("running" if e["start"] <= now else "upcoming")
        if not include_past:
            events = [e for e in events if e["state"] != "past"]
        out[key] = sorted(events, key=lambda e: e["start"])
        for e in out[key]:
            if e["state"] == "running":
                insights.append(f"The {KINDS[kind]['label']} '{e['name']}' is in effect now (until {e['end']}).")
    if not out["seasonality_adjustments"] and not out["data_exclusions"]:
        insights.append("No upcoming or current seasonality adjustments or data exclusions.")
    insights.append("Both only steer Smart Bidding (target CPA, target ROAS, Maximize conversions, Maximize "
                    "conversion value); manual CPC and Maximize clicks ignore them. Times are in the account's "
                    f"time zone ({time_zone or 'unknown'}), the end is exclusive.")
    out["insights"] = insights
    return out


def _scope(campaign_ids: list[str], channels: list[str], account: bool, errors: list[str]) -> str | None:
    given = [bool(campaign_ids), bool(channels), bool(account)]
    if sum(given) != 1:
        errors.append("Name exactly one scope: campaign_ids, channels (SEARCH, SHOPPING, DISPLAY) or "
                      "scope='account' for every campaign")
        return None
    if campaign_ids:
        if any(not c.isdigit() for c in campaign_ids):
            errors.append("campaign_ids must be numeric")
        if len(campaign_ids) > MAX_CAMPAIGNS:
            errors.append(f"At most {MAX_CAMPAIGNS} campaigns")
        return "CAMPAIGN"
    if channels:
        bad = [c for c in channels if c not in CHANNELS]
        if bad:
            errors.append(f"channels must be among {', '.join(CHANNELS)}; got {', '.join(bad)}")
        return "CHANNEL"
    return "CUSTOMER"


def _list(values: list | None, *, upper: bool = False) -> list[str]:
    out: list[str] = []
    for v in values or []:
        text = str(v or "").strip()
        text = text.upper() if upper else text
        if text and text not in out:
            out.append(text)
    return out


def _draft(
    config: AdLoopConfig,
    kind: str,
    *,
    customer_id: str,
    action: str,
    event_id: str,
    name: str,
    description: str,
    start: str,
    end: str,
    conversion_rate_change_pct: float | None,
    campaign_ids: list | None,
    channels: list | None,
    scope: str,
    devices: list | None,
) -> dict:
    from adloop.safety.guards import store_draft
    from adloop.safety.preview import ChangePlan

    label = KINDS[kind]["label"]
    action = str(action or "create").strip().lower()
    if action not in ("create", "update", "remove"):
        return {"error": "action must be create, update or remove"}
    operation = OPERATIONS[(kind, action)]
    if blocked := _blocked(operation, config):
        return blocked
    errors: list[str] = []
    event_id = str(event_id or "").strip()
    name = " ".join(str(name or "").split())
    description = str(description or "").strip()
    campaign_ids, channels = _list(campaign_ids), _list(channels, upper=True)
    devices = _list(devices, upper=True)
    account = str(scope or "").strip().lower() == "account"
    if action != "create" and not event_id.isdigit():
        errors.append(f"{action} needs the {label}'s id (get_smart_bidding_events lists them)")
    if action == "create" and event_id:
        errors.append("create takes no id; use action='update' to change an existing one")
    if len(name) > 255:
        errors.append("name: at most 255 characters")
    if len(description) > 2048:
        errors.append("description: at most 2048 characters")
    bad_devices = [d for d in devices if d not in DEVICES]
    if bad_devices:
        errors.append(f"devices must be among {', '.join(DEVICES)}; got {', '.join(bad_devices)}")
    pct = conversion_rate_change_pct
    if pct is not None and (not isinstance(pct, (int, float)) or isinstance(pct, bool)):
        errors.append("conversion_rate_change_pct must be a number, e.g. 30 for +30%")
        pct = None
    if kind == "exclusion" and pct is not None:
        errors.append("A data exclusion has no conversion rate change; that is a seasonality adjustment")
    if kind == "seasonality" and pct is not None and not (-90 <= pct <= 900 and pct != 0):
        errors.append("conversion_rate_change_pct: between -90 and 900, and not 0 (0 would change nothing)")
    if action == "create":
        if not name:
            errors.append(f"name is required: what the period is (e.g. 'Black Friday sale', 'Tracking outage')")
        if not start or not end:
            errors.append("start and end are required: YYYY-MM-DD (whole days) or YYYY-MM-DD HH:MM")
        if kind == "seasonality" and pct is None:
            errors.append("conversion_rate_change_pct is required: the expected change in conversion rate, "
                          "e.g. 40 for a sale that converts 40% better")
        scope_kind = _scope(campaign_ids, channels, account, errors)
    elif action == "update":
        if campaign_ids or channels or account:
            errors.append("The scope of an existing one cannot be changed: remove it and create a new one")
        if not (name or description or start or end or pct is not None or devices):
            errors.append("Nothing to change: pass name, description, start, end, devices"
                          + (" or conversion_rate_change_pct" if kind == "seasonality" else ""))
        scope_kind = None
    else:
        if name or description or start or end or pct is not None or devices or campaign_ids or channels or account:
            errors.append("remove takes only the id")
        scope_kind = None
    start_at = _parse(start, end=False) if start else None
    end_at = _parse(end, end=True) if end else None
    if start and start_at is None:
        errors.append("start must be YYYY-MM-DD or YYYY-MM-DD HH:MM")
    if end and end_at is None:
        errors.append("end must be YYYY-MM-DD or YYYY-MM-DD HH:MM")
    if errors:
        return {"error": "Validation failed", "details": errors}

    time_zone = _time_zone(config, customer_id)
    now = _now(time_zone)
    current = None
    if action != "create":
        found = [e for e in _events(config, customer_id, kind) if e["id"] == event_id]
        if not found:
            return {"error": f"No {label} with id {event_id} in this account (removed ones are not shown)"}
        current = found[0]
        start_at = start_at or _dt.datetime.strptime(current["start"], _FMT)
        end_at = end_at or _dt.datetime.strptime(current["end"], _FMT)
    warnings: list[str] = []
    double = False

    if action != "remove":
        if end_at <= start_at:
            errors.append("end must be after start (the end is exclusive: end=2026-12-02 means up to the end of "
                          "1 December when given as a date, it is the start of that day as a time)")
        elif end_at - start_at > _dt.timedelta(days=MAX_DAYS):
            errors.append(f"At most {MAX_DAYS} days: Google refuses longer periods. For a longer change, adjust "
                          "the bidding targets instead.")
        if kind == "seasonality" and start_at < now:
            errors.append(f"A seasonality adjustment looks ahead: the start ({start_at:%Y-%m-%d %H:%M}) is in the "
                          f"past in the account's time zone ({time_zone or 'unknown'}). For a past period with "
                          "broken data, use a data exclusion.")
        if kind == "exclusion" and start_at > now:
            warnings.append("This period has not started yet. A data exclusion is meant for data that is wrong "
                            "(a planned tracking outage is a fair reason); for an expected change in conversion "
                            "rate use a seasonality adjustment.")
    if errors:
        return {"error": "Validation failed", "details": errors}

    campaigns_info: list[dict] = []
    if action == "create" and scope_kind == "CAMPAIGN":
        rows = _query(config, customer_id, (
            "SELECT campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type, "
            f"campaign.bidding_strategy_type FROM campaign WHERE campaign.id IN ({', '.join(campaign_ids)})"))
        known = {str(r.get("campaign.id")): r for r in rows}
        missing = [c for c in campaign_ids if c not in known or str(known[c].get("campaign.status")) == "REMOVED"]
        if missing:
            return {"error": "Validation failed", "details": [f"Campaigns not found or removed: {', '.join(missing)}"]}
        for c in campaign_ids:
            r = known[c]
            campaigns_info.append({"id": c, "name": r.get("campaign.name") or "",
                                   "strategy": str(r.get("campaign.bidding_strategy_type") or "")})
        manual = [i["name"] for i in campaigns_info if i["strategy"] not in SMART_BIDDING]
        if len(manual) == len(campaigns_info):
            return {"error": "Validation failed", "details": [
                f"None of these campaigns uses Smart Bidding ({', '.join(sorted({i['strategy'] for i in campaigns_info}))}), "
                f"so the {label} would change nothing."]}
        if manual:
            warnings.append(f"Not on Smart Bidding, so not affected: {', '.join(manual)}.")

    if action != "remove":
        length = end_at - start_at
        if kind == "seasonality" and length > _dt.timedelta(days=RECOMMENDED_DAYS):
            warnings.append(f"{length.days} days: Google recommends seasonality adjustments for short events of one "
                            "to seven days. For a longer shift, change the target instead.")
        if kind == "seasonality":
            new_pct = pct if pct is not None else (current or {}).get("conversion_rate_change_pct")
            if new_pct is not None and abs(new_pct) / 100 >= BIG_CHANGE:
                double = True
                warnings.append(f"A {new_pct:+g}% conversion rate change makes Smart Bidding bid much "
                                f"{'higher' if new_pct > 0 else 'lower'} for the period. If the sale converts less "
                                "than expected, it overspends.")
        if scope_kind in ("CUSTOMER", "CHANNEL") or (current and current["scope"] in ("CUSTOMER", "CHANNEL")):
            if kind == "seasonality":
                double = True
            warnings.append("This applies to " + ("every campaign of the account" if (scope_kind or current["scope"])
                            == "CUSTOMER" else "every campaign of " + ", ".join(channels or current["channels"]))
                            + " on Smart Bidding, including campaigns created later in the period.")
        # Overlaps with others of the same kind.
        s, e = start_at.strftime(_FMT), end_at.strftime(_FMT)
        overlapping = [o["name"] for o in _events(config, customer_id, kind)
                       if o["id"] != event_id and o["start"] < e and o["end"] > s]
        if overlapping:
            warnings.append(f"Overlaps with {', '.join(repr(n) for n in overlapping)}; where both apply, Google "
                            "combines them. Check that this is meant.")
    if kind == "exclusion" and action == "remove":
        warnings.append("Smart Bidding learns from this period's data again. Remove an exclusion only when the data "
                        "turned out to be right.")
    warnings.append(f"Times are in the account's time zone ({time_zone or 'unknown'}); the end is exclusive.")

    changes: dict[str, Any] = {"kind": label, "action": action}
    if current:
        changes.update({"id": event_id, "current_name": current["name"],
                        "current_period": f"{current['start']} to {current['end']}"})
        if kind == "seasonality":
            changes["current_conversion_rate_change_pct"] = current["conversion_rate_change_pct"]
    if name:
        changes["name"] = name
    if description:
        changes["description"] = description
    if action != "remove" and (action == "create" or start or end):
        changes["period"] = f"{start_at:%Y-%m-%d %H:%M} to {end_at:%Y-%m-%d %H:%M} ({time_zone or 'account time'})"
    if pct is not None:
        changes["conversion_rate_change_pct"] = pct
    if action == "create":
        changes["applies_to"] = (
            [f"{i['name']} ({i['id']})" for i in campaigns_info] if scope_kind == "CAMPAIGN"
            else ["every campaign of " + ", ".join(channels)] if scope_kind == "CHANNEL" else ["the whole account"])
    if devices:
        changes["devices"] = devices

    plan = ChangePlan(
        operation=operation,
        entity_type=KINDS[kind]["resource"],
        entity_id=event_id or None,
        customer_id=customer_id,
        changes=changes,
        apply_only_payload={
            "event_kind": kind,
            "event_id": event_id,
            "scope_kind": scope_kind,
            "campaign_ids": campaign_ids,
            "channels": channels,
            "start_date_time": start_at.strftime(_FMT) if action != "remove" and (action == "create" or start) else None,
            "end_date_time": end_at.strftime(_FMT) if action != "remove" and (action == "create" or end) else None,
            "modifier": round(1 + pct / 100, 4) if pct is not None else None,
            "device_list": devices,
            "set_name": name or None,
            "set_description": description or None,
            "expected": current,
        },
        requires_double_confirm=double,
    )
    return store_draft(plan, warnings=warnings)


def draft_seasonality_adjustment(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    action: str = "create",
    adjustment_id: str = "",
    name: str = "",
    start: str = "",
    end: str = "",
    conversion_rate_change_pct: float | None = None,
    campaign_ids: list | None = None,
    channels: list | None = None,
    scope: str = "",
    devices: list | None = None,
    description: str = "",
) -> dict:
    """Draft creating, changing or removing a seasonality adjustment: returns a PREVIEW."""
    return _draft(config, "seasonality", customer_id=customer_id, action=action, event_id=adjustment_id, name=name,
                  description=description, start=start, end=end,
                  conversion_rate_change_pct=conversion_rate_change_pct, campaign_ids=campaign_ids,
                  channels=channels, scope=scope, devices=devices)


def draft_data_exclusion(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    action: str = "create",
    exclusion_id: str = "",
    name: str = "",
    start: str = "",
    end: str = "",
    campaign_ids: list | None = None,
    channels: list | None = None,
    scope: str = "",
    devices: list | None = None,
    description: str = "",
) -> dict:
    """Draft creating, changing or removing a data exclusion: returns a PREVIEW."""
    return _draft(config, "exclusion", customer_id=customer_id, action=action, event_id=exclusion_id, name=name,
                  description=description, start=start, end=end, conversion_rate_change_pct=None,
                  campaign_ids=campaign_ids, channels=channels, scope=scope, devices=devices)


def _read_one(client: object, cid: str, kind: str, event_id: str) -> dict | None:
    r = KINDS[kind]["resource"]
    rows = list(client.get_service("GoogleAdsService").search(customer_id=cid, query=(
        f"SELECT {_fields(kind)} FROM {r} WHERE {r}.{KINDS[kind]['id_field']} = {int(event_id)}")))
    if not rows:
        return None
    from adloop.ads.bids import _enum_name

    e = getattr(rows[0], r)
    out = {"name": e.name, "status": _enum_name(e.status), "start": e.start_date_time, "end": e.end_date_time}
    if kind == "seasonality":
        out["conversion_rate_change_pct"] = _pct(e.conversion_rate_modifier)
    return out


def apply_bidding_event(client: object, cid: str, changes: dict) -> dict:
    """Create, update or remove one seasonality adjustment or data exclusion."""
    from google.protobuf import field_mask_pb2

    kind, action = changes["event_kind"], changes["action"]
    spec = KINDS[kind]
    event_id = changes.get("event_id") or ""
    path = f"customers/{cid}/{spec['path']}/{event_id}"
    if action != "create":
        now = _read_one(client, cid, kind, event_id)
        before = changes.get("expected") or {}
        if now is None or now["status"] == "REMOVED":
            raise ValueError(f"The {spec['label']} {event_id} no longer exists; nothing was changed.")
        moved = [k for k in ("name", "start", "end", "conversion_rate_change_pct")
                 if k in now and k in before and now[k] != before[k]]
        if moved:
            raise ValueError(f"The {spec['label']} changed in Google Ads after the preview ({', '.join(moved)}). "
                             "Nothing was changed; draft again.")

    op = client.get_type(spec["operation_type"])
    if action == "remove":
        op.remove = path
    else:
        target = op.create if action == "create" else op.update
        paths: list[str] = []
        if action == "update":
            target.resource_name = path
        if action == "create":
            scope_enum = client.enums.SeasonalityEventScopeEnum
            target.scope = getattr(scope_enum, changes["scope_kind"])
            for campaign_id in changes.get("campaign_ids") or []:
                target.campaigns.append(f"customers/{cid}/campaigns/{campaign_id}")
            for channel in changes.get("channels") or []:
                target.advertising_channel_types.append(getattr(client.enums.AdvertisingChannelTypeEnum, channel))
        for field, key in (("name", "set_name"), ("description", "set_description"),
                           ("start_date_time", "start_date_time"), ("end_date_time", "end_date_time")):
            if changes.get(key):
                setattr(target, field, changes[key])
                paths.append(field)
        if kind == "seasonality" and changes.get("modifier") is not None:
            target.conversion_rate_modifier = float(changes["modifier"])
            paths.append("conversion_rate_modifier")
        for device in changes.get("device_list") or []:
            target.devices.append(getattr(client.enums.DeviceEnum, device))
        if changes.get("device_list"):
            paths.append("devices")
        if action == "update":
            op.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=paths))
    response = getattr(client.get_service(spec["service"]), spec["method"])(customer_id=cid, operations=[op])
    name = response.results[0].resource_name if getattr(response, "results", None) else path
    return {
        "kind": spec["label"],
        "action": action,
        "resource_name": name,
        "id": str(name).rsplit("/", 1)[-1],
        "next_steps": "get_smart_bidding_events shows it with its period and scope.",
    }
