"""Bid adjustments on one Google Ads ad group: devices and demographics.

Devices
    ``ad_group_bid_modifier`` with a device criterion. Reports list a row
    for each device, but one without a modifier does not exist as a resource
    and cannot be updated (RESOURCE_NOT_FOUND, seen live December 2026), so
    such a device, like a missing one, gets a new modifier. An ad group adjustment replaces the campaign's for that
    device, except when the campaign has the device at -100%
    (https://support.google.com/google-ads/answer/2732132). Range -100% to
    +900%; 0.0 (-100%) opts the ad group out of the device.

Demographics (age, gender, parental status, household income)
    ``ad_group_criterion.bid_modifier`` on the demographic criterion, range
    0.1 to 10.0 (-90% to +900%). Without any criterion of a dimension an ad
    group reaches everyone; a positive criterion narrows it to the values
    listed ("demographic targeting is an option to narrow your targeting",
    https://support.google.com/google-ads/answer/2580383). So:

    - a dimension without positive criteria gets the full set of positive
      values in one change (leaving out values the ad group excludes), with
      the adjustment only on the values asked for: reach stays the same;
    - a dimension that already targets some values only changes those: an
      adjustment for a value outside it would widen the reach, and is
      refused;
    - an excluded value is refused; including it again is a targeting
      change (``draft_demographic_targeting`` / ``remove_entity``).

What a strategy does with them follows ``bids.py``: manual bidding and
Maximize clicks use device and demographic adjustments; Target CPA treats a
device adjustment as a CPA target change; the other Smart Bidding strategies
use only -100% on a device and no demographic adjustment.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from adloop.ads.bids import (
    _IGNORED,
    _MANUAL_STRATEGIES,
    _OPT_OUT_ONLY,
    _OPT_OUT_STRATEGIES,
    _TARGET,
    _USED,
    MAX_ADJUSTMENTS,
    _blocked,
    _campaign_state,
    _enum_name,
    _is_number,
    _modifier,
    _multiplier,
    _percent,
    _percent_text,
    _search,
)

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

OPERATION = "update_ad_group_bid_adjustments"
DEVICES = ("DESKTOP", "MOBILE", "TABLET", "CONNECTED_TV")
DIMENSIONS = {
    "age_range": ("AGE_RANGE", ("AGE_RANGE_18_24", "AGE_RANGE_25_34", "AGE_RANGE_35_44", "AGE_RANGE_45_54",
                                "AGE_RANGE_55_64", "AGE_RANGE_65_UP", "AGE_RANGE_UNDETERMINED")),
    "gender": ("GENDER", ("FEMALE", "MALE", "UNDETERMINED")),
    "parental_status": ("PARENTAL_STATUS", ("PARENT", "NOT_A_PARENT", "UNDETERMINED")),
    "income_range": ("INCOME_RANGE", ("INCOME_RANGE_0_50", "INCOME_RANGE_50_60", "INCOME_RANGE_60_70",
                                      "INCOME_RANGE_70_80", "INCOME_RANGE_80_90", "INCOME_RANGE_90_UP",
                                      "INCOME_RANGE_UNDETERMINED")),
}
_LABEL = {"age_range": "age", "gender": "gender", "parental_status": "parental status", "income_range": "income"}


def _ad_group_state(client: object, cid: str, ad_group_id: str) -> dict | None:
    rows = _search(client, cid, (
        "SELECT ad_group.id, ad_group.name, ad_group.status, campaign.id, campaign.name, campaign.status, "
        "campaign.advertising_channel_type, campaign.bidding_strategy_type, "
        "campaign.maximize_conversions.target_cpa_micros "
        f"FROM ad_group WHERE ad_group.id = {ad_group_id} LIMIT 1"
    ))
    if not rows:
        return None
    row = rows[0]
    strategy = _enum_name(row.campaign.bidding_strategy_type)
    target_cpa = int(getattr(row.campaign.maximize_conversions, "target_cpa_micros", 0) or 0)
    devices = {}
    for r in _search(client, cid, (
        "SELECT ad_group_bid_modifier.criterion_id, ad_group_bid_modifier.device.type, "
        "ad_group_bid_modifier.bid_modifier "
        f"FROM ad_group_bid_modifier WHERE ad_group.id = {ad_group_id}"
    )):
        m = r.ad_group_bid_modifier
        device = _enum_name(m.device.type_ if hasattr(m.device, "type_") else m.device.type)
        if device:
            devices[device] = {"criterion_id": str(m.criterion_id), "bid_modifier": _modifier(m)}
    demographics: dict[str, dict[str, dict]] = {key: {} for key in DIMENSIONS}
    for r in _search(client, cid, (
        "SELECT ad_group_criterion.criterion_id, ad_group_criterion.type, ad_group_criterion.negative, "
        "ad_group_criterion.bid_modifier, ad_group_criterion.age_range.type, ad_group_criterion.gender.type, "
        "ad_group_criterion.parental_status.type, ad_group_criterion.income_range.type "
        f"FROM ad_group_criterion WHERE ad_group.id = {ad_group_id} "
        "AND ad_group_criterion.type IN ('AGE_RANGE', 'GENDER', 'PARENTAL_STATUS', 'INCOME_RANGE') "
        "AND ad_group_criterion.status != 'REMOVED'"
    )):
        c = r.ad_group_criterion
        kind = _enum_name(c.type_ if hasattr(c, "type_") else c.type)
        for key, (api_kind, _values) in DIMENSIONS.items():
            if kind == api_kind:
                info = getattr(c, key)
                value = _enum_name(info.type_ if hasattr(info, "type_") else info.type)
                demographics[key][value] = {"criterion_id": str(c.criterion_id), "negative": bool(c.negative),
                                            "bid_modifier": _modifier(c)}
    campaign = _campaign_state(client, cid, str(row.campaign.id)) or {"criteria": []}
    campaign_off = [c["target"] for c in campaign["criteria"] if c["kind"] == "device" and c["bid_modifier"] == 0]
    return {
        "ad_group_id": str(ad_group_id),
        "ad_group_name": row.ad_group.name,
        "ad_group_status": _enum_name(row.ad_group.status),
        "campaign_id": str(row.campaign.id),
        "campaign_name": row.campaign.name,
        "campaign_status": _enum_name(row.campaign.status),
        "channel": _enum_name(row.campaign.advertising_channel_type),
        "bidding_strategy": strategy,
        "has_target_cpa": strategy == "TARGET_CPA" or (strategy == "MAXIMIZE_CONVERSIONS" and target_cpa > 0),
        "devices": devices,
        "demographics": demographics,
        "campaign_devices_off": campaign_off,
    }


def _state(config: AdLoopConfig, customer_id: str, ad_group_id: str) -> dict | None:
    from adloop.ads.client import get_ads_client, normalize_customer_id

    return _ad_group_state(get_ads_client(config), normalize_customer_id(customer_id), ad_group_id)


def _how_used(state: dict) -> dict[str, str]:
    strategy = state["bidding_strategy"]
    if strategy in _MANUAL_STRATEGIES:
        return {"device": _USED, "demographic": _USED}
    if state["has_target_cpa"]:
        return {"device": _TARGET, "demographic": _IGNORED}
    if strategy in _OPT_OUT_STRATEGIES:
        return {"device": _OPT_OUT_ONLY, "demographic": _IGNORED}
    return {"device": _IGNORED, "demographic": _IGNORED}


_USED_TEXT = {
    _USED: "used",
    _TARGET: "changes the CPA target on that device, not the bid",
    _OPT_OUT_ONLY: "only -100% (no ads on that device) is used",
    _IGNORED: "not used by this bidding strategy",
}


def get_ad_group_bid_adjustments(config: AdLoopConfig, *, customer_id: str = "", ad_group_id: str = "") -> dict:
    """Read-only: an ad group's device and demographic bid adjustments."""
    ad_group_id = str(ad_group_id or "").strip()
    if not ad_group_id.isdigit():
        return {"error": f"ad_group_id must be numeric, got '{ad_group_id}'"}
    state = _state(config, customer_id, ad_group_id)
    if state is None:
        return {"error": f"Ad group {ad_group_id} was not found in this account"}
    used = _how_used(state)
    devices = [{"device": d, "adjustment_pct": _percent(v["bid_modifier"])} for d, v in sorted(state["devices"].items())]
    demographics = {}
    for key, rows in state["demographics"].items():
        if not rows:
            demographics[key] = {"targeting": "everyone (no criteria)", "values": []}
            continue
        positives = [v for v, r in rows.items() if not r["negative"]]
        demographics[key] = {
            "targeting": f"only {', '.join(positives)}" if positives and len(positives) < len(DIMENSIONS[key][1])
            else "everyone" + (", minus exclusions" if any(r["negative"] for r in rows.values()) else ""),
            "values": [{"value": v, "excluded": r["negative"],
                        "adjustment_pct": None if r["negative"] else _percent(r["bid_modifier"])}
                       for v, r in rows.items()],
        }
    insights: list[str] = []
    if used["demographic"] == _IGNORED:
        insights.append(f"{state['bidding_strategy']} sets the bids itself: Google does not use demographic "
                        "adjustments with it.")
    if used["device"] == _OPT_OUT_ONLY:
        insights.append(f"{state['bidding_strategy']}: the only device adjustment Google uses is -100% (no ads there).")
    elif used["device"] == _TARGET:
        insights.append("This campaign bids to a target CPA: a device adjustment changes the CPA target on that "
                        "device, not the bid.")
    if state["campaign_devices_off"]:
        insights.append(f"The campaign has no ads on {', '.join(state['campaign_devices_off'])} (-100%): an ad group "
                        "adjustment for those devices is not used.")
    insights.append("An ad group device adjustment replaces the campaign's for that device.")
    return {
        "ad_group_id": ad_group_id,
        "ad_group_name": state["ad_group_name"],
        "campaign_id": state["campaign_id"],
        "campaign_name": state["campaign_name"],
        "bidding_strategy": state["bidding_strategy"],
        "adjustments_used": {kind: _USED_TEXT[value] for kind, value in used.items()},
        "device": devices,
        "demographics": demographics,
        "insights": insights,
    }


def _normalize(adjustments: list | None, errors: list[str]) -> list[dict]:
    if not adjustments:
        errors.append("adjustments needs at least one entry")
        return []
    if len(adjustments) > MAX_ADJUSTMENTS:
        errors.append(f"At most {MAX_ADJUSTMENTS} adjustments per change, got {len(adjustments)}")
        return []
    wanted: list[dict] = []
    seen: set[tuple[str, str]] = set()
    keys = ("device", *DIMENSIONS)
    for i, item in enumerate(adjustments, start=1):
        where = f"adjustments[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{where} must be an object")
            continue
        named = [k for k in keys if str(item.get(k) or "").strip()]
        if len(named) != 1:
            errors.append(f"{where}: name exactly one of device, age_range, gender, parental_status or income_range "
                          "(location and ad schedule adjustments are campaign level: pass campaign_id)")
            continue
        percent = item.get("adjustment_pct")
        if not _is_number(percent):
            errors.append(f"{where}: adjustment_pct must be a number, e.g. 20 for +20% or -30 for -30%")
            continue
        kind, value = named[0], str(item[named[0]]).strip().upper().replace(" ", "_").replace("-", "_")
        if kind == "device":
            if value not in DEVICES:
                errors.append(f"{where}: device must be one of {', '.join(DEVICES)}")
                continue
            if not -100 <= percent <= 900:
                errors.append(f"{where}: a device adjustment is between -100 (no ads on that device) and 900")
                continue
        else:
            values = DIMENSIONS[kind][1]
            if value not in values and f"{DIMENSIONS[kind][0]}_{value}" in values:
                value = f"{DIMENSIONS[kind][0]}_{value}"  # "18_24" for AGE_RANGE_18_24
            if value not in values:
                errors.append(f"{where}: {kind} must be one of {', '.join(values)}")
                continue
            if not -90 <= percent <= 900:
                errors.append(f"{where}: a {_LABEL[kind]} adjustment is between -90 and 900 (excluding a group is "
                              "draft_demographic_targeting)")
                continue
        if (kind, value) in seen:
            errors.append(f"{where}: {value} is listed twice")
            continue
        seen.add((kind, value))
        wanted.append({"kind": kind, "value": value, "percent": float(percent)})
    return wanted


def draft_ad_group_bid_adjustments(
    config: AdLoopConfig, *, customer_id: str = "", ad_group_id: str = "", adjustments: list | None = None,
) -> dict:
    """Draft device and demographic bid adjustments on one ad group: returns a PREVIEW."""
    from adloop.safety.guards import SafetyViolation, check_bid_increase, store_draft
    from adloop.safety.preview import ChangePlan

    if blocked := _blocked(OPERATION, config):
        return blocked
    ad_group_id = str(ad_group_id or "").strip()
    errors: list[str] = [] if ad_group_id.isdigit() else [f"ad_group_id must be numeric, got '{ad_group_id}'"]
    wanted = _normalize(adjustments, errors)
    if errors:
        return {"error": "Validation failed", "details": errors}
    state = _state(config, customer_id, ad_group_id)
    if state is None:
        return {"error": f"Ad group {ad_group_id} was not found in this account"}
    if state["ad_group_status"] == "REMOVED" or state["campaign_status"] == "REMOVED":
        return {"error": f"Ad group {ad_group_id} or its campaign is removed"}
    used = _how_used(state)
    strategy = state["bidding_strategy"]

    rows: list[dict] = []
    warnings: list[str] = []
    device_updates, device_creates, criterion_updates, criterion_creates = [], [], [], []
    expected: dict = {"devices": {}, "criteria": {}, "empty_dimensions": []}
    by_dimension: dict[str, list[dict]] = {}
    opt_out = False

    for item in wanted:
        kind, value, percent = item["kind"], item["value"], item["percent"]
        how = used["device" if kind == "device" else "demographic"]
        if how == _IGNORED and percent != 0:
            errors.append(f"{value}: {strategy or 'this bidding strategy'} does not use "
                          f"{'device' if kind == 'device' else _LABEL[kind]} adjustments, so the change would do nothing.")
            continue
        if how == _OPT_OUT_ONLY and percent not in (-100, 0):
            errors.append(f"{value}: {strategy} sets the bids itself; the only device adjustment Google uses with "
                          "it is -100 (no ads on that device).")
            continue
        if kind == "device":
            current = state["devices"].get(value)
            current_pct = _percent(current["bid_modifier"]) if current else 0.0
            if percent == current_pct:
                warnings.append(f"{value} already has this adjustment; left out.")
                continue
            if how == _TARGET and percent not in (-100, 0):
                warnings.append(f"{value}: this campaign bids to a target CPA, so the adjustment changes the CPA "
                                "target on that device, not the bid.")
            if value in state["campaign_devices_off"]:
                warnings.append(f"{value}: the campaign has no ads on this device (-100%), so the ad group adjustment "
                                "is not used.")
            if current_pct == -100:
                warnings.append(f"{value} gets ads again in this ad group: it is at -100% now.")
            elif not _raise_ok(current_pct, percent, value, errors, check_bid_increase, SafetyViolation, config):
                continue
            if percent == -100:
                opt_out = True
                warnings.append(f"{value}: -100% stops every ad of this ad group on that device.")
            if current and current["bid_modifier"] is not None:
                device_updates.append({"criterion_id": current["criterion_id"], "bid_modifier": _multiplier(percent)})
                expected["devices"][value] = current["bid_modifier"]
            else:
                # Reports list a row for each device even when none was ever
                # set; such a row has no bid modifier and cannot be updated
                # (RESOURCE_NOT_FOUND, seen live December 2026): create it.
                device_creates.append({"device": value, "bid_modifier": _multiplier(percent)})
                expected["devices"][value] = "missing"
            rows.append({"what": "device", "name": value, "current_adjustment": _percent_text(current_pct),
                         "adjustment": _percent_text(percent)})
            continue
        by_dimension.setdefault(kind, []).append(item)

    for kind, items in by_dimension.items():
        existing = state["demographics"][kind]
        positives = {v: r for v, r in existing.items() if not r["negative"]}
        excluded = {v for v, r in existing.items() if r["negative"]}
        asked = {i["value"]: i["percent"] for i in items}
        for value in asked:
            if value in excluded:
                errors.append(f"{value} is excluded in this ad group; including it again is a targeting change "
                              "(get_demographic_targeting gives its remove_id for remove_entity).")
        if not positives:
            # Everyone today: add every value that is not excluded, so the
            # reach stays the same and only the asked ones get a bid change.
            for value in DIMENSIONS[kind][1]:
                if value in excluded:
                    continue
                pct = asked.get(value, 0.0)
                criterion_creates.append({"dimension": kind, "value": value,
                                          "bid_modifier": _multiplier(pct) if pct else None})
                if value in asked:
                    rows.append({"what": _LABEL[kind], "name": value, "current_adjustment": _percent_text(0.0),
                                 "adjustment": _percent_text(pct)})
            expected["empty_dimensions"].append(kind)
            warnings.append(f"The ad group has no {_LABEL[kind]} criteria yet: every {_LABEL[kind]} group is added "
                            "once (reach unchanged), with the adjustment only on the ones named.")
            continue
        for value, pct in asked.items():
            if value in excluded:
                continue
            current = positives.get(value)
            if current is None:
                errors.append(f"This ad group targets only {', '.join(positives)} for {_LABEL[kind]}; an adjustment for "
                              f"{value} would widen its reach. Change the targeting first if that is wanted.")
                continue
            current_pct = _percent(current["bid_modifier"])
            if pct == current_pct:
                warnings.append(f"{value} already has this adjustment; left out.")
                continue
            if not _raise_ok(current_pct, pct, value, errors, check_bid_increase, SafetyViolation, config):
                continue
            criterion_updates.append({"criterion_id": current["criterion_id"], "bid_modifier": _multiplier(pct)})
            expected["criteria"][current["criterion_id"]] = current["bid_modifier"]
            rows.append({"what": _LABEL[kind], "name": value, "current_adjustment": _percent_text(current_pct),
                         "adjustment": _percent_text(pct)})

    if errors:
        return {"error": "Validation failed", "details": errors}
    if not rows:
        return {"status": "NO_CHANGE", "message": "The ad group already has these adjustments.", "details": warnings}
    if opt_out:
        # A device without a row serves with no adjustment.
        after = {d: 0.0 for d in ("DESKTOP", "MOBILE", "TABLET")}
        after.update({d: _percent(v["bid_modifier"]) for d, v in state["devices"].items()})
        after.update({r["name"]: -100.0 for r in rows if r["what"] == "device" and r["adjustment"].startswith("-100")})
        if after and all(v == -100 for v in after.values()):
            return {"error": "Validation failed", "details": [
                ("This would set every device of the ad group to -100%, so it could not serve. Pause the ad group "
                "instead (pause_entity).")]}
    if state["campaign_status"] != "ENABLED" or state["ad_group_status"] != "ENABLED":
        warnings.append("The ad group or its campaign is not enabled; the adjustments apply once both are.")

    plan = ChangePlan(
        operation=OPERATION,
        entity_type="ad_group",
        entity_id=ad_group_id,
        customer_id=customer_id,
        changes={
            "ad_group_id": ad_group_id,
            "ad_group_name": state["ad_group_name"],
            "campaign_name": state["campaign_name"],
            "bidding_strategy": strategy,
            "adjustments": rows,
        },
        apply_only_payload={
            "device_updates": device_updates, "device_creates": device_creates,
            "criterion_updates": criterion_updates, "criterion_creates": criterion_creates,
            "expected": expected,
        },
        requires_double_confirm=opt_out,
    )
    return store_draft(plan, warnings=warnings or None)


def _raise_ok(current_pct, pct, label, errors, check_bid_increase, violation, config) -> bool:
    try:
        check_bid_increase(_multiplier(current_pct), _multiplier(pct), config.safety)
    except violation as exc:
        errors.append(f"{label}: {exc} (from {_percent_text(current_pct)} to {_percent_text(pct)} the bid rises by "
                      "more than the allowed share in one step)")
        return False
    return True


def _same(a, b) -> bool:
    if a is None or b is None:
        return a is b
    return abs(float(a) - float(b)) < 0.0005


def apply_ad_group_bid_adjustments(client: object, cid: str, changes: dict) -> dict:
    """Write the planned modifiers after re-reading them; refuses when anything moved since the preview."""
    from google.protobuf import field_mask_pb2

    ad_group_id = str(changes.get("ad_group_id") or "")
    state = _ad_group_state(client, cid, ad_group_id) if ad_group_id.isdigit() else None
    if state is None:
        raise ValueError(f"Ad group {ad_group_id} was not found; nothing was changed.")
    expected = changes.get("expected") or {}
    moved: list[str] = []
    for device, before in (expected.get("devices") or {}).items():
        now = state["devices"].get(device)
        if before == "missing":
            if now is not None and now["bid_modifier"] is not None:
                moved.append(device)
        elif now is None or not _same(now["bid_modifier"], before):
            moved.append(device)
    current = {r["criterion_id"]: r["bid_modifier"] for rows in state["demographics"].values() for r in rows.values()}
    for criterion_id, before in (expected.get("criteria") or {}).items():
        if criterion_id not in current or not _same(current[criterion_id], before):
            moved.append(f"criterion {criterion_id}")
    for kind in expected.get("empty_dimensions") or []:
        if state["demographics"][kind]:
            moved.append(f"{_LABEL[kind]} targeting")
    if moved:
        raise ValueError("These changed in Google Ads after the preview: " + ", ".join(moved)
                         + ". Nothing was changed; draft again.")

    done: dict[str, int] = {}
    criteria_ops = []
    for update in changes.get("criterion_updates") or []:
        op = client.get_type("AdGroupCriterionOperation")
        op.update.resource_name = f"customers/{cid}/adGroupCriteria/{ad_group_id}~{update['criterion_id']}"
        op.update.bid_modifier = float(update["bid_modifier"])
        op.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=["bid_modifier"]))
        criteria_ops.append(op)
    for create in changes.get("criterion_creates") or []:
        op = client.get_type("AdGroupCriterionOperation")
        criterion = op.create
        criterion.ad_group = f"customers/{cid}/adGroups/{ad_group_id}"
        enum_type = {"age_range": "AgeRangeTypeEnum", "gender": "GenderTypeEnum",
                     "parental_status": "ParentalStatusTypeEnum", "income_range": "IncomeRangeTypeEnum"}[create["dimension"]]
        getattr(criterion, create["dimension"]).type_ = getattr(getattr(client.enums, enum_type), create["value"])
        if create.get("bid_modifier") is not None:
            criterion.bid_modifier = float(create["bid_modifier"])
        criteria_ops.append(op)
    if criteria_ops:
        response = client.get_service("AdGroupCriterionService").mutate_ad_group_criteria(
            customer_id=cid, operations=criteria_ops)
        done["criteria"] = len(response.results)

    modifier_ops = []
    for update in changes.get("device_updates") or []:
        op = client.get_type("AdGroupBidModifierOperation")
        op.update.resource_name = f"customers/{cid}/adGroupBidModifiers/{ad_group_id}~{update['criterion_id']}"
        op.update.bid_modifier = float(update["bid_modifier"])
        op.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=["bid_modifier"]))
        modifier_ops.append(op)
    for create in changes.get("device_creates") or []:
        op = client.get_type("AdGroupBidModifierOperation")
        op.create.ad_group = f"customers/{cid}/adGroups/{ad_group_id}"
        op.create.device.type_ = getattr(client.enums.DeviceEnum, create["device"])
        op.create.bid_modifier = float(create["bid_modifier"])
        modifier_ops.append(op)
    if modifier_ops:
        try:
            response = client.get_service("AdGroupBidModifierService").mutate_ad_group_bid_modifiers(
                customer_id=cid, operations=modifier_ops)
        except Exception as exc:
            if done and not getattr(client, "is_validate_only", False):
                from adloop.safety.outcomes import PartialApplyError

                raise PartialApplyError(
                    f"The demographic adjustments were applied, the device adjustments failed: {exc}. "
                    "Check the ad group, then draft the device part again.",
                    created={"demographic criteria": [str(done["criteria"])]},
                ) from None
            raise
        done["device_modifiers"] = len(response.results)
    return {"ad_group_id": ad_group_id, **done}
