"""Campaign bid adjustments: devices, targeted locations and ad schedule windows.

Microsoft keeps a bid adjustment on the target criterion itself, as a
``BidMultiplier`` in percent (20 is +20 %). Ranges from the API reference
(BidMultiplier, DeviceCriterion): -90 to 900 for locations and schedule
windows, -100 to 900 for devices, where -100 stops every ad on that device.

- A location or schedule window keeps its criterion: the update sends the
  criterion's id with the new multiplier (the day, hours and location
  themselves cannot change on an existing criterion).
- Device criteria come as a set of three (Computers, Smartphones,
  Tablets): Microsoft adds none unless all three are in one request. A
  campaign without them gets all three, with 0 for the ones not named.
- How each bidding strategy uses the adjustments: Microsoft's API reference
  only says that Enhanced CPC applies its own changes after them. For the
  automated strategies it says nothing, so the tools state that instead of
  guessing.
- Ad group criteria of the same kind replace the campaign's for that ad
  group ("override ... not applied as a union"), so an ad group with its
  own device, location or schedule criteria ignores these.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from adloop.microsoft_ads.manage._common import (
    _MINUTES,
    Handler,
    Step,
    _call,
    _chunks,
    _ctx,
    _plan,
    _Progress,
    _same,
    _strategy_name,
)
from adloop.microsoft_ads.read import is_negative, target_criterions
from adloop.microsoft_ads.write import _blocked as _guard
from adloop.microsoft_ads.write import _validation_error, find_entity

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

OPERATION = "microsoft_bid_adjustments"
DEVICES = ("Computers", "Smartphones", "Tablets")
_DEVICE_ALIASES = {
    "computers": "Computers", "computer": "Computers", "desktop": "Computers", "desktops": "Computers",
    "pc": "Computers", "smartphones": "Smartphones", "smartphone": "Smartphones", "mobile": "Smartphones",
    "phone": "Smartphones", "phones": "Smartphones", "tablets": "Tablets", "tablet": "Tablets",
}
MAX_ADJUSTMENTS = 100
_APPLIED = ("EnhancedCpc", "ManualCpc")
_AUTOMATED_NOTE = (
    "{strategy} sets each bid itself. Microsoft's API reference says Enhanced CPC applies its own changes "
    "after your bid adjustments, but does not say whether {strategy} uses them; treat their effect as "
    "uncertain and judge by the results."
)
_AD_GROUP_NOTE = (
    "An ad group with its own device, location or ad schedule criteria uses those instead of the "
    "campaign's for that kind (Microsoft does not combine them)."
)


def _pct(criterion: dict) -> float:
    bid = criterion.get("CriterionBid") or {}
    value = bid.get("Multiplier")
    return float(value) if value is not None else 0.0


def _pct_text(value: float) -> str:
    if value == -100:
        return "-100% (no ads)"
    if value == 0:
        return "none"
    return f"{value:+g}%"


def _window(criterion: dict) -> str:
    c = criterion.get("Criterion") or {}
    rev = {v: k for k, v in _MINUTES.items()}
    return (f"{str(c.get('Day') or '')[:3]} {int(c.get('FromHour') or 0):02d}:{rev.get(c.get('FromMinute'), 0):02d}"
            f"–{int(c.get('ToHour') or 0):02d}:{rev.get(c.get('ToMinute'), 0):02d}")


def _state(config: AdLoopConfig, account: str, customer: str, campaign_id: str) -> dict:
    """The campaign's adjustable criteria, keyed for the draft and the dry run."""
    found = target_criterions(config, account, customer, campaign_id, ("Device", "Location", "DayTime"))
    devices = {}
    for c in found["Device"]:
        name = str((c.get("Criterion") or {}).get("DeviceName") or "")
        if name:
            devices[name] = {"criterion_id": str(c.get("Id")), "adjustment_pct": _pct(c)}
    locations = {}
    for c in found["Location"]:
        if is_negative(c):
            continue
        crit = c.get("Criterion") or {}
        locations[str(crit.get("LocationId"))] = {
            "criterion_id": str(c.get("Id")), "adjustment_pct": _pct(c),
            "name": crit.get("DisplayName") or f"location {crit.get('LocationId')}",
        }
    schedule = {
        str(c.get("Id")): {"criterion_id": str(c.get("Id")), "adjustment_pct": _pct(c), "window": _window(c)}
        for c in found["DayTime"]
    }
    return {"devices": devices, "locations": locations, "schedule": schedule}


def _snapshot(state: dict) -> dict:
    """What the dry run compares: ids and adjustments."""
    return {kind: {key: {"criterion_id": v["criterion_id"], "adjustment_pct": v["adjustment_pct"]}
                   for key, v in rows.items()}
            for kind, rows in state.items()}


def get_microsoft_bid_adjustments(config: AdLoopConfig, *, ad_account_id: str = "", campaign_id: str = "") -> dict:
    """A campaign's bid adjustments for devices, targeted locations and ad schedule windows."""
    campaign_id = str(campaign_id or "").strip()
    if not campaign_id:
        return {"error": "campaign_id is required"}
    meta, account, customer = _ctx(config, ad_account_id)
    found = find_entity(config, account, customer, "campaign", campaign_id)
    if not found:
        return {"error": f"Microsoft campaign '{campaign_id}' was not found in account {account}."}
    campaign = found["entity"]
    strategy = _strategy_name(campaign.get("BiddingScheme"))
    state = _state(config, account, customer, campaign_id)

    devices = [{"device": d, "criterion_id": state["devices"].get(d, {}).get("criterion_id"),
                "adjustment_pct": state["devices"].get(d, {}).get("adjustment_pct", 0.0)} for d in DEVICES]
    locations = [{"location_id": lid, "name": v["name"], "criterion_id": v["criterion_id"],
                  "adjustment_pct": v["adjustment_pct"]} for lid, v in state["locations"].items()]
    schedule = [{"schedule_id": sid, "window": v["window"], "adjustment_pct": v["adjustment_pct"]}
                for sid, v in state["schedule"].items()]

    insights: list[str] = []
    off = [d["device"] for d in devices if d["adjustment_pct"] == -100]
    if off:
        insights.append(f"No ads on: {', '.join(off)} (-100%).")
    if not state["devices"]:
        insights.append("The campaign has no device settings yet: every device bids without an adjustment.")
    if strategy and strategy not in _APPLIED:
        insights.append(_AUTOMATED_NOTE.format(strategy=strategy))
    if not locations:
        insights.append("The campaign targets no location, so there is no location to adjust.")
    if not schedule:
        insights.append("The campaign has no ad schedule: windows to adjust come from update_microsoft_campaign_targeting.")
    insights.append(_AD_GROUP_NOTE)
    return {
        "ad_account_id": account,
        "campaign_id": campaign_id,
        "campaign_name": campaign.get("Name"),
        "bidding_strategy": strategy,
        "time_zone": meta.get("time_zone"),
        "devices": devices,
        "locations": locations,
        "schedule": schedule,
        "note": "adjustment_pct is percent: 20 is +20%, -30 is -30%, 0 is none; -100 on a device means no ads there.",
        "insights": insights,
    }


def _normalize(adjustments: Any, errors: list[str]) -> list[dict]:
    if not adjustments:
        errors.append("adjustments needs at least one entry")
        return []
    if len(adjustments) > MAX_ADJUSTMENTS:
        errors.append(f"At most {MAX_ADJUSTMENTS} adjustments per change, got {len(adjustments)}")
        return []
    wanted: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for i, item in enumerate(adjustments, start=1):
        where = f"adjustments[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{where} must be an object")
            continue
        keys = [k for k in ("device", "location_id", "schedule_id") if str(item.get(k) or "").strip()]
        if len(keys) != 1:
            errors.append(f"{where}: name exactly one of device, location_id or schedule_id")
            continue
        percent = item.get("adjustment_pct")
        if isinstance(percent, bool) or not isinstance(percent, (int, float)):
            errors.append(f"{where}: adjustment_pct must be a number, e.g. 20 for +20% or -30 for -30%")
            continue
        key, raw = keys[0], str(item[keys[0]]).strip()
        if key == "device":
            kind, target = "device", _DEVICE_ALIASES.get(raw.lower().replace(" ", ""), "")
            if not target:
                errors.append(f"{where}: device must be one of {', '.join(DEVICES)}")
                continue
            if not -100 <= percent <= 900:
                errors.append(f"{where}: a device adjustment is between -100 (no ads on that device) and 900")
                continue
        else:
            kind = "location" if key == "location_id" else "schedule"
            target = raw
            if not target.isdigit():
                errors.append(f"{where}: {key} must be numeric, got '{raw}'")
                continue
            if not -90 <= percent <= 900:
                errors.append(
                    f"{where}: a {kind} adjustment is between -90 and 900 (excluding a location or hours "
                    "is update_microsoft_campaign_targeting)")
                continue
        if (kind, target) in seen:
            errors.append(f"{where}: {raw} is listed twice")
            continue
        seen.add((kind, target))
        wanted.append({"kind": kind, "target": target, "percent": round(float(percent), 2)})
    return wanted


def _bid(percent: float) -> dict:
    return {"Type": "BidMultiplier", "Multiplier": percent}


def _update_item(campaign_id: str, row: dict, percent: float) -> dict:
    """The criterion's id with the new multiplier.

    The criterion itself is left out: on update Microsoft keeps an omitted
    Criterion as it is (BiddableCampaignCriterion reference), and its day,
    hours, location or device could not change anyway.
    """
    return {"Type": "BiddableCampaignCriterion", "Id": row["criterion_id"], "CampaignId": campaign_id,
            "CriterionBid": _bid(percent)}


def draft_microsoft_bid_adjustments(
    config: AdLoopConfig, *, ad_account_id: str = "", campaign_id: str = "", adjustments: list | None = None,
) -> dict:
    """Draft device, location and ad schedule bid adjustments for one campaign (preview only)."""
    from adloop.safety.guards import SafetyViolation, check_bid_increase

    blocked = _guard(OPERATION, config)
    if blocked:
        return blocked
    errors: list[str] = []
    campaign_id = str(campaign_id or "").strip()
    if not campaign_id.isdigit():
        errors.append(f"campaign_id must be numeric, got '{campaign_id}'")
    wanted = _normalize(adjustments, errors)
    if errors:
        return _validation_error(errors)
    _meta, account, customer = _ctx(config, ad_account_id)
    found = find_entity(config, account, customer, "campaign", campaign_id)
    if not found:
        return {"error": f"Microsoft campaign '{campaign_id}' was not found in account {account}."}
    campaign = found["entity"]
    strategy = _strategy_name(campaign.get("BiddingScheme"))
    state = _state(config, account, customer, campaign_id)

    rows: list[dict] = []
    updates: list[dict] = []
    device_after = {d: state["devices"].get(d, {}).get("adjustment_pct", 0.0) for d in DEVICES}
    device_changed = False
    warnings: list[str] = []
    for item in wanted:
        kind, target, percent = item["kind"], item["target"], item["percent"]
        if kind == "device":
            row = state["devices"].get(target)
            current = row["adjustment_pct"] if row else 0.0
            label = target
        elif kind == "location":
            row = state["locations"].get(target)
            if row is None:
                errors.append(f"Location {target} is not one of the campaign's targeted locations; "
                              "get_microsoft_bid_adjustments lists them.")
                continue
            current, label = row["adjustment_pct"], row["name"]
        else:
            row = state["schedule"].get(target)
            if row is None:
                errors.append(f"Schedule window {target} was not found on this campaign; "
                              "get_microsoft_bid_adjustments lists the windows with their schedule_id.")
                continue
            current, label = row["adjustment_pct"], row["window"]
        if percent == current:
            warnings.append(f"{label} already has this adjustment; left out.")
            continue
        if current == -100:
            warnings.append(f"{label} gets ads again: it is at -100% now.")
        else:
            try:
                check_bid_increase(1 + current / 100, 1 + percent / 100, config.safety)
            except SafetyViolation as exc:
                errors.append(f"{label}: {exc} (from {_pct_text(current)} to {_pct_text(percent)} the bid "
                              "rises by more than the allowed share in one step)")
                continue
        if percent == -100:
            warnings.append(f"{label}: -100% stops every ad of this campaign on that device.")
        rows.append({"what": kind, "name": label, "current_adjustment": _pct_text(current),
                     "adjustment": _pct_text(percent)})
        if kind == "device":
            device_after[target] = percent
            device_changed = True
        else:
            updates.append(_update_item(campaign_id, row, percent))

    if errors:
        return _validation_error(errors)
    if not rows:
        return {"status": "NO_CHANGE", "message": "The campaign already has these adjustments.", "details": warnings}

    adds: list[dict] = []
    if device_changed:
        if all(v == -100 for v in device_after.values()):
            return _validation_error([("This would set every device to -100%, so the campaign could not serve at "
                                      "all. Pause the campaign instead (pause_microsoft_entity).")])
        missing = [d for d in DEVICES if d not in state["devices"]]
        if missing and len(missing) < len(DEVICES):
            return _validation_error([
                (f"The campaign has device settings for {', '.join(d for d in DEVICES if d in state['devices'])} "
                f"but not for {', '.join(missing)}; Microsoft only adds the three together. Set the device "
                "adjustments once in Microsoft Advertising, then draft again.")])
        if missing:
            # No device criteria yet: Microsoft adds them only as a set of three.
            adds = [{"Type": "BiddableCampaignCriterion", "CampaignId": campaign_id,
                     "Criterion": {"Type": "DeviceCriterion", "DeviceName": d}, "CriterionBid": _bid(device_after[d])}
                    for d in DEVICES]
            untouched = [d for d in DEVICES if not any(r["what"] == "device" and r["name"] == d for r in rows)]
            if untouched:
                warnings.append(f"Microsoft sets device adjustments as a set of three, so "
                                f"{' and '.join(untouched)} also get a device setting, without an adjustment (0%).")
        else:
            for d in DEVICES:
                if device_after[d] != state["devices"][d]["adjustment_pct"]:
                    updates.append(_update_item(campaign_id, state["devices"][d], device_after[d]))

    if strategy and strategy not in _APPLIED:
        warnings.append(_AUTOMATED_NOTE.format(strategy=strategy))
    warnings.append(_AD_GROUP_NOTE)
    if campaign.get("Status") != "Active":
        warnings.append(f"The campaign is {campaign.get('Status')}; the adjustments apply once it serves.")
    opt_out = any(r["adjustment"].startswith("-100") for r in rows)
    return _plan(
        OPERATION, "campaign", campaign_id, account, customer,
        {"entity_name": campaign.get("Name"), "bidding_strategy": strategy, "adjustments": rows},
        {"updates": updates, "adds": adds, "before": _snapshot(state)},
        warnings=warnings,
        # Switching a device off is a targeting restriction, as with Google Ads.
        double=opt_out,
    )


def _check(s: Step) -> None:
    s.entity("campaign", s.plan.entity_id)
    now = _snapshot(_state(s.config, s.account, s.customer, s.plan.entity_id))
    if not _same(now, s.c["before"]):
        raise ValueError("The campaign's bid adjustments or targeting changed since the draft; draft again.")
    s.checks["adjustments"] = len(s.c["updates"]) + len(s.c["adds"])


def _apply(s: Step, progress: _Progress) -> dict:
    config, plan, c = s.config, s.plan, s.c
    for chunk in _chunks(c["updates"]):
        progress.step("Updating bid adjustments", lambda chunk=chunk: _call(
            config, c, "PUT", "CampaignCriterions", {"CampaignCriterions": chunk, "CriterionType": "Targets"},
            "bid adjustments"))
        progress.done.append(f"updated {len(chunk)} adjustment(s)")
    if c["adds"]:
        progress.step("Adding the device settings", lambda: _call(
            config, c, "POST", "CampaignCriterions", {"CampaignCriterions": c["adds"], "CriterionType": "Targets"},
            "device settings"))
        progress.done.append("added the three device settings")
    return {"campaign_id": plan.entity_id, "updated": len(c["updates"]), "added": len(c["adds"])}


HANDLERS = {OPERATION: Handler(_check, _apply)}
