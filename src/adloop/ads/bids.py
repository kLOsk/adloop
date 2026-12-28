"""Keyword bids and bid adjustments in Google Ads: read, draft, apply.

Two levers for campaigns whose bids are set by hand or by Maximize clicks:

Keyword bids
    ``ad_group_criterion.cpc_bid_micros``. A keyword without a bid of its own
    uses the ad group's (``effective_cpc_bid_source`` AD_GROUP). Every
    automated strategy ignores keyword bids, so a change is refused unless the
    campaign uses MANUAL_CPC, like ad-group bids in ``update_ad_group``.

Bid adjustments (campaign level)
    ``campaign_criterion.bid_modifier`` on the campaign's device, location and
    ad schedule criteria: 1.2 is +20%, 0.7 is -30%. The device criteria exist
    on every campaign; an unset modifier means no adjustment, and 0 on a
    device opts the campaign out of it. What Google does with an adjustment
    depends on the bidding strategy (About bid adjustments,
    https://support.google.com/google-ads/answer/2732132):

    - manual bidding and Maximize clicks use all three kinds;
    - Target CPA treats a device adjustment as an adjustment of the CPA
      target (https://support.google.com/google-ads/answer/6268632);
    - Target ROAS, Maximize conversions, Maximize conversion value and Target
      impression share use only a device adjustment of -100%;
    - Smart Bidding ignores location and ad schedule adjustments.

    Ranges: device -100% to +900%, location and ad schedule -90% to +900%.

Both writes read the current values when drafting and again right before the
mutate, so a bid someone changed in between is not overwritten. Raises are
capped by ``safety.max_bid_increase_pct``.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from adloop.ads.currency import to_micros
from adloop.ads.keyword_urls import first_url

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

KEYWORD_OPERATION = "update_keyword_bids"
ADJUSTMENT_OPERATION = "update_bid_adjustments"

MAX_KEYWORDS = 100
MAX_ADJUSTMENTS = 100

_KEYWORD_ID = re.compile(r"^(\d+)~(\d+)$")
_DEVICES = ("DESKTOP", "MOBILE", "TABLET", "CONNECTED_TV")

# What a bidding strategy does with a manual adjustment of each kind.
_USED = "used"
_TARGET = "target"  # device adjustments move the CPA target
_OPT_OUT_ONLY = "opt_out_only"  # only -100% on a device is used
_IGNORED = "ignored"

_MANUAL_STRATEGIES = frozenset({"MANUAL_CPC", "MANUAL_CPM", "MANUAL_CPV", "ENHANCED_CPC", "TARGET_SPEND"})
_OPT_OUT_STRATEGIES = frozenset({
    "TARGET_ROAS", "MAXIMIZE_CONVERSIONS", "MAXIMIZE_CONVERSION_VALUE", "TARGET_IMPRESSION_SHARE",
})

_APPLIES_TEXT = {
    _USED: "used",
    _TARGET: "changes the CPA target on that device, not the bid",
    _OPT_OUT_ONLY: "only -100% (no ads on that device) is used",
    _IGNORED: "not used by this bidding strategy",
}



def _money(micros: object) -> float | None:
    try:
        value = int(micros or 0)
    except (TypeError, ValueError):
        return None
    return round(value / 1_000_000, 2) if value else None


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _blocked(operation: str, config: AdLoopConfig) -> dict | None:
    from adloop.safety.guards import blocked_operation_error

    return blocked_operation_error(operation, config.safety)


# ---------------------------------------------------------------------------
# Keyword bids
# ---------------------------------------------------------------------------

_KEYWORD_FIELDS = (
    "ad_group_criterion.criterion_id, ad_group_criterion.keyword.text, "
    "ad_group_criterion.keyword.match_type, ad_group_criterion.status, "
    "ad_group_criterion.cpc_bid_micros, ad_group_criterion.effective_cpc_bid_micros, "
    "ad_group_criterion.effective_cpc_bid_source, ad_group_criterion.final_urls, "
    "ad_group.id, ad_group.name, "
    "ad_group.status, ad_group.cpc_bid_micros, campaign.id, campaign.name, "
    "campaign.status, campaign.bidding_strategy_type"
)


def _keyword_rows(config: AdLoopConfig, customer_id: str, where: str) -> list[dict]:
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, (
        f"SELECT {_KEYWORD_FIELDS} FROM ad_group_criterion "
        "WHERE ad_group_criterion.type = 'KEYWORD' AND ad_group_criterion.negative = FALSE "
        f"AND ad_group_criterion.status != 'REMOVED' AND {where}"
    ))
    keywords = []
    for row in rows:
        own = _money(row.get("ad_group_criterion.cpc_bid_micros"))
        ad_group_bid = _money(row.get("ad_group.cpc_bid_micros"))
        effective = _money(row.get("ad_group_criterion.effective_cpc_bid_micros"))
        keywords.append({
            "keyword_id": f"{row.get('ad_group.id')}~{row.get('ad_group_criterion.criterion_id')}",
            "keyword": row.get("ad_group_criterion.keyword.text") or "",
            "match_type": row.get("ad_group_criterion.keyword.match_type") or "",
            "status": row.get("ad_group_criterion.status") or "",
            "max_cpc": own,
            "effective_max_cpc": effective if effective is not None else (own or ad_group_bid),
            "bid_source": "keyword" if own else "ad_group",
            "ad_group_id": str(row.get("ad_group.id") or ""),
            "ad_group_name": row.get("ad_group.name") or "",
            "ad_group_status": row.get("ad_group.status") or "",
            "ad_group_max_cpc": ad_group_bid,
            "campaign_id": str(row.get("campaign.id") or ""),
            "campaign_name": row.get("campaign.name") or "",
            "campaign_status": row.get("campaign.status") or "",
            "bidding_strategy": row.get("campaign.bidding_strategy_type") or "",
        })
        # Only keywords with a landing page of their own carry one.
        if page := first_url(row.get("ad_group_criterion.final_urls")):
            keywords[-1]["final_url"] = page
    return keywords


def _keyword_bid_note(strategy: str) -> str:
    """Why keyword bids do nothing under an automated strategy."""
    if strategy == "TARGET_SPEND":
        return (
            "Maximize clicks (TARGET_SPEND) sets the bids itself and ignores keyword "
            "bids. Its lever is the campaign's maximum CPC limit: update_campaign(max_cpc=...)."
        )
    return (
        f"{strategy or 'This bidding strategy'} sets the bids itself and ignores keyword "
        "bids. The campaign's target governs what it pays."
    )


def get_keyword_bids(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    ad_group_id: str = "",
    campaign_id: str = "",
) -> dict:
    """Read-only: the keywords of one ad group or campaign with their bids."""
    from adloop.ads.currency import get_currency_code

    ad_group_id, campaign_id = str(ad_group_id or "").strip(), str(campaign_id or "").strip()
    if bool(ad_group_id) == bool(campaign_id):
        return {"error": "Provide exactly one of ad_group_id or campaign_id"}
    target = ad_group_id or campaign_id
    if not target.isdigit():
        return {"error": f"{'ad_group_id' if ad_group_id else 'campaign_id'} must be numeric, got '{target}'"}
    where = f"ad_group.id = {ad_group_id}" if ad_group_id else f"campaign.id = {campaign_id}"
    keywords = _keyword_rows(config, customer_id, where)

    strategies = sorted({k["bidding_strategy"] for k in keywords if k["bidding_strategy"]})
    insights: list[str] = []
    for strategy in strategies:
        if strategy != "MANUAL_CPC":
            names = sorted({k["campaign_name"] for k in keywords if k["bidding_strategy"] == strategy})
            insights.append(f"{', '.join(names)}: {_keyword_bid_note(strategy)}")
    own = [k for k in keywords if k["bid_source"] == "keyword"]
    if keywords and not own:
        insights.append("No keyword has a bid of its own; all use their ad group's bid.")
    elif own:
        insights.append(
            f"{len(own)} of {len(keywords)} keyword(s) have a bid of their own; "
            "the others use their ad group's bid."
        )
    return {
        "keywords": keywords,
        "total_keywords": len(keywords),
        "currency": get_currency_code(config, customer_id),
        "keyword_bids_apply": bool(strategies) and strategies == ["MANUAL_CPC"],
        "insights": insights,
    }


def _normalize_keyword_bids(bids: list | None) -> tuple[list[dict], list[str]]:
    wanted: list[dict] = []
    errors: list[str] = []
    seen: set[str] = set()
    if not bids:
        return [], ["bids needs at least one {\"keyword_id\", \"max_cpc\"} entry"]
    if len(bids) > MAX_KEYWORDS:
        return [], [f"At most {MAX_KEYWORDS} keyword bids per change, got {len(bids)}"]
    for index, item in enumerate(bids, start=1):
        if not isinstance(item, dict):
            errors.append(f"bids[{index}] must be an object with keyword_id and max_cpc")
            continue
        keyword_id = str(item.get("keyword_id") or "").strip()
        if not _KEYWORD_ID.match(keyword_id):
            errors.append(
                f"bids[{index}]: keyword_id must look like <ad group id>~<keyword id> "
                f"(as get_keyword_bids returns it), got '{keyword_id}'"
            )
            continue
        if keyword_id in seen:
            errors.append(f"bids[{index}]: keyword {keyword_id} is listed twice")
            continue
        seen.add(keyword_id)
        amount = item.get("max_cpc")
        if amount is None:
            wanted.append({"keyword_id": keyword_id, "max_cpc": None})
        elif not _is_number(amount) or amount < 0:
            errors.append(f"bids[{index}]: max_cpc must be an amount of 0 or more, or null")
        else:
            # 0 and null both mean: no bid of its own, the ad group's applies.
            wanted.append({"keyword_id": keyword_id, "max_cpc": float(amount) or None})
    return wanted, errors


def update_keyword_bids(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    bids: list | None = None,
) -> dict:
    """Draft new maximum CPC bids for keywords: returns a PREVIEW."""
    from adloop.ads.currency import get_currency_code
    from adloop.safety.guards import SafetyViolation, check_bid_increase, store_draft
    from adloop.safety.preview import ChangePlan

    if blocked := _blocked(KEYWORD_OPERATION, config):
        return blocked
    wanted, errors = _normalize_keyword_bids(bids)
    if errors:
        return {"error": "Validation failed", "details": errors}

    ad_groups = sorted({w["keyword_id"].split("~")[0] for w in wanted})
    current = {
        k["keyword_id"]: k
        for k in _keyword_rows(config, customer_id, f"ad_group.id IN ({', '.join(ad_groups)})")
    }

    rows: list[dict] = []
    payload: list[dict] = []
    warnings: list[str] = []
    for item in wanted:
        keyword = current.get(item["keyword_id"])
        if keyword is None:
            errors.append(
                f"Keyword {item['keyword_id']} was not found (removed, a negative keyword, "
                "or not in this account). get_keyword_bids lists the keywords."
            )
            continue
        label = f"\"{keyword['keyword']}\" ({keyword['match_type'].lower()}, {keyword['ad_group_name']})"
        if keyword["bidding_strategy"] != "MANUAL_CPC":
            errors.append(f"{label}: {_keyword_bid_note(keyword['bidding_strategy'])} No change made.")
            continue
        new_own = item["max_cpc"]
        if new_own == keyword["max_cpc"]:
            warnings.append(f"{label} already has this bid; left out.")
            continue
        new_effective = new_own if new_own is not None else keyword["ad_group_max_cpc"]
        if new_effective is None:
            errors.append(
                f"{label}: without a bid of its own the keyword would use the ad group's, "
                "and the ad group has none."
            )
            continue
        try:
            check_bid_increase(keyword["effective_max_cpc"] or 0, new_effective, config.safety)
        except SafetyViolation as e:
            errors.append(f"{label}: {e}")
            continue
        row = {
            "keyword": keyword["keyword"],
            "match_type": keyword["match_type"],
            "ad_group_name": keyword["ad_group_name"],
            "campaign_name": keyword["campaign_name"],
            "current_max_cpc": keyword["effective_max_cpc"],
            "max_cpc": new_effective,
            "keyword_id": item["keyword_id"],
        }
        if new_own is None:
            row["note"] = "The keyword's own bid is removed; the ad group's bid applies."
        elif keyword["bid_source"] == "ad_group":
            row["note"] = "First bid of its own; until now the ad group's bid applied."
        if keyword["status"] != "ENABLED":
            row["status"] = keyword["status"]
        rows.append(row)
        payload.append({
            "keyword_id": item["keyword_id"],
            "cpc_bid_micros": to_micros(new_own) if new_own is not None else None,
            "expected_cpc_bid_micros": to_micros(keyword["max_cpc"]) if keyword["max_cpc"] else 0,
        })

    if errors:
        return {"error": "Validation failed", "details": errors}
    if not rows:
        return {
            "status": "NO_CHANGE",
            "message": "Every keyword already has the requested bid.",
            "details": warnings,
        }

    campaigns = sorted({r["campaign_name"] for r in rows})
    plan = ChangePlan(
        operation=KEYWORD_OPERATION,
        entity_type="keyword",
        entity_id=",".join(r["keyword_id"] for r in rows),
        customer_id=customer_id,
        changes={
            "keywords": rows,
            "count": len(rows),
            "campaign_name": ", ".join(campaigns),
            "currency": get_currency_code(config, customer_id),
        },
        apply_only_payload={"bids": payload},
    )
    return store_draft(plan, warnings=warnings or None)


def _current_keyword_bids(client: object, cid: str, keyword_ids: list[str]) -> dict[str, int]:
    """keyword_id -> the keyword's own bid in micros (0 when it has none)."""
    service = client.get_service("GoogleAdsService")
    ad_groups = sorted({k.split("~")[0] for k in keyword_ids})
    found: dict[str, int] = {}
    query = (
        "SELECT ad_group.id, ad_group_criterion.criterion_id, ad_group_criterion.cpc_bid_micros "
        "FROM ad_group_criterion WHERE ad_group_criterion.type = 'KEYWORD' "
        f"AND ad_group.id IN ({', '.join(ad_groups)})"
    )
    for row in service.search(customer_id=cid, query=query):
        key = f"{row.ad_group.id}~{row.ad_group_criterion.criterion_id}"
        found[key] = int(row.ad_group_criterion.cpc_bid_micros or 0)
    return found


def apply_keyword_bids(client: object, cid: str, changes: dict) -> dict:
    """Set the planned keyword bids in one request, after re-reading them."""
    from google.protobuf import field_mask_pb2

    bids = changes.get("bids") or []
    if not bids:
        raise ValueError("The plan carries no keyword bids; draft the change again.")
    current = _current_keyword_bids(client, cid, [b["keyword_id"] for b in bids])
    changed = [
        b["keyword_id"] for b in bids
        if current.get(b["keyword_id"]) != int(b.get("expected_cpc_bid_micros") or 0)
    ]
    if changed:
        raise ValueError(
            "These keyword bids changed in Google Ads after the preview (or the keyword "
            f"is gone): {', '.join(changed)}. Nothing was changed; draft again."
        )

    service = client.get_service("AdGroupCriterionService")
    operations = []
    for bid in bids:
        operation = client.get_type("AdGroupCriterionOperation")
        operation.update.resource_name = f"customers/{cid}/adGroupCriteria/{bid['keyword_id']}"
        if bid.get("cpc_bid_micros") is not None:
            operation.update.cpc_bid_micros = int(bid["cpc_bid_micros"])
        # With the path in the mask and no value, Google clears the keyword's
        # own bid and the ad group's applies again.
        operation.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=["cpc_bid_micros"]))
        operations.append(operation)
    response = service.mutate_ad_group_criteria(customer_id=cid, operations=operations)
    updated = [result.resource_name for result in response.results]
    return {"updated": updated, "updated_count": len(updated)}


# ---------------------------------------------------------------------------
# Bid adjustments
# ---------------------------------------------------------------------------

_DAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")
_MINUTES = {"ZERO": 0, "FIFTEEN": 15, "THIRTY": 30, "FORTY_FIVE": 45}


def _enum_name(value: object) -> str:
    return str(getattr(value, "name", value) or "")


def _modifier(criterion: object) -> float | None:
    """The criterion's bid modifier, None when none is set.

    The field tracks presence: an unset modifier (no adjustment) and 0 (a
    device the campaign opted out of) both read as 0.0 otherwise.
    """
    pb = getattr(criterion, "_pb", None)
    if pb is not None:
        try:
            if not pb.HasField("bid_modifier"):
                return None
        except ValueError:
            pass
    value = getattr(criterion, "bid_modifier", None)
    return float(value) if value is not None else None


def _window_text(schedule: object) -> str:
    def clock(hour: object, minute: object) -> str:
        return f"{int(hour or 0):02d}:{_MINUTES.get(_enum_name(minute), 0):02d}"

    day = _enum_name(schedule.day_of_week).capitalize()
    return f"{day} {clock(schedule.start_hour, schedule.start_minute)}-{clock(schedule.end_hour, schedule.end_minute)}"


def _search(client: object, cid: str, query: str) -> list:
    return list(client.get_service("GoogleAdsService").search(customer_id=cid, query=query))


def _campaign_state(client: object, cid: str, campaign_id: str) -> dict | None:
    """The campaign, its strategy and its device, location and schedule criteria."""
    rows = _search(client, cid, (
        "SELECT campaign.id, campaign.name, campaign.status, campaign.bidding_strategy_type, "
        "campaign.maximize_conversions.target_cpa_micros "
        f"FROM campaign WHERE campaign.id = {campaign_id} LIMIT 1"
    ))
    if not rows:
        return None
    campaign = rows[0].campaign
    strategy = _enum_name(campaign.bidding_strategy_type)
    target_cpa = int(getattr(campaign.maximize_conversions, "target_cpa_micros", 0) or 0)
    criteria = []
    from adloop.ads.gaql import _extract_field
    from adloop.ads.locations import PROXIMITY_FIELDS, radius_from_row, radius_text

    for row in _search(client, cid, (
        "SELECT campaign_criterion.criterion_id, campaign_criterion.type, campaign_criterion.negative, "
        "campaign_criterion.bid_modifier, campaign_criterion.device.type, "
        "campaign_criterion.location.geo_target_constant, campaign_criterion.ad_schedule.day_of_week, "
        "campaign_criterion.ad_schedule.start_hour, campaign_criterion.ad_schedule.start_minute, "
        "campaign_criterion.ad_schedule.end_hour, campaign_criterion.ad_schedule.end_minute, "
        f"{', '.join(PROXIMITY_FIELDS)} "
        f"FROM campaign_criterion WHERE campaign.id = {campaign_id} "
        "AND campaign_criterion.type IN ('DEVICE', 'LOCATION', 'PROXIMITY', 'AD_SCHEDULE') "
        "AND campaign_criterion.status != 'REMOVED'"
    )):
        criterion = row.campaign_criterion
        if criterion.negative:
            continue  # an excluded location has no bid
        kind = _enum_name(criterion.type_ if hasattr(criterion, "type_") else criterion.type)
        entry = {
            "criterion_id": str(criterion.criterion_id),
            "bid_modifier": _modifier(criterion),
        }
        if kind == "DEVICE":
            entry.update(kind="device", target=_enum_name(criterion.device.type_
                         if hasattr(criterion.device, "type_") else criterion.device.type))
        elif kind == "LOCATION":
            geo_id = str(criterion.location.geo_target_constant or "").rsplit("/", 1)[-1]
            entry.update(kind="location", target=geo_id)
        elif kind == "PROXIMITY":
            entry.update(kind="radius", target=str(criterion.criterion_id), area=radius_text(
                radius_from_row({field: _extract_field(row, field) for field in PROXIMITY_FIELDS})))
        elif kind == "AD_SCHEDULE":
            entry.update(kind="schedule", target=str(criterion.criterion_id),
                         window=_window_text(criterion.ad_schedule))
        else:
            continue
        criteria.append(entry)
    return {
        "campaign_id": str(campaign_id),
        "campaign_name": campaign.name,
        "status": _enum_name(campaign.status),
        "bidding_strategy": strategy,
        "has_target_cpa": strategy == "TARGET_CPA" or (strategy == "MAXIMIZE_CONVERSIONS" and target_cpa > 0),
        "criteria": criteria,
    }


def _state(config: AdLoopConfig, customer_id: str, campaign_id: str) -> dict | None:
    from adloop.ads.client import get_ads_client, normalize_customer_id

    return _campaign_state(get_ads_client(config), normalize_customer_id(customer_id), campaign_id)


def _location_names(config: AdLoopConfig, customer_id: str, geo_ids: list[str]) -> dict[str, str]:
    from adloop.ads.gaql import execute_query

    ids = [g for g in geo_ids if g.isdigit()]
    if not ids:
        return {}
    try:
        rows = execute_query(config, customer_id, (
            "SELECT geo_target_constant.id, geo_target_constant.canonical_name "
            f"FROM geo_target_constant WHERE geo_target_constant.id IN ({', '.join(ids)})"
        ))
    except Exception:
        return {}  # the names are a courtesy; the IDs are what the change uses
    return {
        str(row.get("geo_target_constant.id")): str(row.get("geo_target_constant.canonical_name") or "")
        for row in rows
    }


def _how_used(state: dict) -> dict[str, str]:
    """kind -> what Google does with a manual adjustment under this strategy."""
    strategy = state["bidding_strategy"]
    if strategy in _MANUAL_STRATEGIES:
        return {"device": _USED, "location": _USED, "schedule": _USED}
    if state["has_target_cpa"]:
        return {"device": _TARGET, "location": _IGNORED, "schedule": _IGNORED}
    if strategy in _OPT_OUT_STRATEGIES:
        return {"device": _OPT_OUT_ONLY, "location": _IGNORED, "schedule": _IGNORED}
    return {"device": _IGNORED, "location": _IGNORED, "schedule": _IGNORED}


def _percent(modifier: float | None) -> float:
    """1.2 -> 20.0, 0 -> -100.0, None (no adjustment) -> 0.0."""
    return 0.0 if modifier is None else round((modifier - 1) * 100, 2)


def _multiplier(percent: float) -> float:
    return round(1 + percent / 100, 4)


def _percent_text(percent: float) -> str:
    if percent == 0:
        return "no adjustment"
    if percent == -100:
        return "-100% (no ads)"
    return f"{percent:+g}%"


def get_bid_adjustments(config: AdLoopConfig, *, customer_id: str = "", campaign_id: str = "") -> dict:
    """Read-only: a campaign's device, location and ad schedule bid adjustments."""
    campaign_id = str(campaign_id or "").strip()
    if not campaign_id.isdigit():
        return {"error": f"campaign_id must be numeric, got '{campaign_id}'"}
    state = _state(config, customer_id, campaign_id)
    if state is None:
        return {"error": f"Campaign {campaign_id} was not found in this account"}

    used = _how_used(state)
    names = _location_names(
        config, customer_id, [c["target"] for c in state["criteria"] if c["kind"] == "location"])
    device, locations, radii, schedule = [], [], [], []
    for criterion in state["criteria"]:
        percent = _percent(criterion["bid_modifier"])
        if criterion["kind"] == "device":
            device.append({"device": criterion["target"], "adjustment_pct": percent})
        elif criterion["kind"] == "location":
            locations.append({
                "geo_target_id": criterion["target"],
                "name": names.get(criterion["target"], ""),
                "adjustment_pct": percent,
            })
        elif criterion["kind"] == "radius":
            radii.append({"area": criterion["area"], "adjustment_pct": percent})
        else:
            schedule.append({
                "schedule_id": criterion["criterion_id"],
                "window": criterion["window"],
                "adjustment_pct": percent,
            })

    insights: list[str] = []
    strategy = state["bidding_strategy"]
    if used["device"] == _USED:
        insights.append(f"{strategy}: device, location and ad schedule adjustments are all used.")
    elif used["device"] == _TARGET:
        insights.append(
            "This campaign bids to a target CPA: a device adjustment changes the CPA target "
            "on that device, not the bid. Location and ad schedule adjustments are not used."
        )
    elif used["device"] == _OPT_OUT_ONLY:
        insights.append(
            f"{strategy} sets the bids itself: the only adjustment Google uses is -100% on a "
            "device (no ads there). Location and ad schedule adjustments are not used."
        )
    else:
        insights.append(f"{strategy or 'This bidding strategy'}: Google does not list bid adjustments as used.")
    off = [d["device"] for d in device if d["adjustment_pct"] == -100]
    if off:
        insights.append(f"No ads on: {', '.join(off)} (-100%).")
    stale = [
        kind for kind, rows in (("location", locations + radii), ("schedule", schedule))
        if used[kind] == _IGNORED and any(r["adjustment_pct"] for r in rows)
    ]
    if stale:
        insights.append(
            f"There are {' and '.join(stale)} adjustments set that this strategy does not use."
        )
    if not schedule:
        insights.append("The campaign has no ad schedule, so there are no schedule windows to adjust.")
    return {
        "campaign_id": campaign_id,
        "campaign_name": state["campaign_name"],
        "campaign_status": state["status"],
        "bidding_strategy": strategy,
        "adjustments_used": {kind: _APPLIES_TEXT[value] for kind, value in used.items()},
        "device": device,
        "locations": locations,
        "radius_targets": radii,
        "schedule": schedule,
        "insights": insights,
    }


def _normalize_adjustments(adjustments: list | None) -> tuple[list[dict], list[str]]:
    """[{device | geo_target_id | schedule_id, adjustment_pct}] -> (kind, target, percent)."""
    if not adjustments:
        return [], ["adjustments needs at least one entry"]
    if len(adjustments) > MAX_ADJUSTMENTS:
        return [], [f"At most {MAX_ADJUSTMENTS} adjustments per change, got {len(adjustments)}"]
    wanted: list[dict] = []
    errors: list[str] = []
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(adjustments, start=1):
        where = f"adjustments[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where} must be an object")
            continue
        keys = [k for k in ("device", "geo_target_id", "schedule_id") if str(item.get(k) or "").strip()]
        if len(keys) != 1:
            errors.append(f"{where}: name exactly one of device, geo_target_id or schedule_id")
            continue
        percent = item.get("adjustment_pct")
        if not _is_number(percent):
            errors.append(f"{where}: adjustment_pct must be a number, e.g. 20 for +20% or -30 for -30%")
            continue
        key, raw = keys[0], str(item[keys[0]]).strip()
        if key == "device":
            kind, target = "device", raw.upper().replace(" ", "_")
            if target not in _DEVICES:
                errors.append(f"{where}: device must be one of {', '.join(_DEVICES)}")
                continue
            if percent != -100 and not -90 <= percent <= 900:
                errors.append(
                    f"{where}: a device adjustment is -100 (no ads on that device) or "
                    "between -90 and 900"
                )
                continue
        else:
            kind = "location" if key == "geo_target_id" else "schedule"
            # A schedule window may come as the remove_id other tools return.
            target = raw.rsplit("~", 1)[-1].rsplit("/", 1)[-1]
            if not target.isdigit():
                errors.append(f"{where}: {key} must be numeric, got '{raw}'")
                continue
            if not -90 <= percent <= 900:
                errors.append(
                    f"{where}: a {kind} adjustment must be between -90 and 900 "
                    "(excluding a location is add_negative_locations; hours without ads are "
                    "set by the schedule itself)"
                )
                continue
        if (kind, target) in seen:
            errors.append(f"{where}: {raw} is listed twice")
            continue
        seen.add((kind, target))
        wanted.append({"kind": kind, "target": target, "percent": float(percent)})
    return wanted, errors


def draft_bid_adjustments(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_id: str = "",
    adjustments: list | None = None,
) -> dict:
    """Draft device, location and ad schedule bid adjustments: returns a PREVIEW."""
    from adloop.safety.guards import SafetyViolation, check_bid_increase, store_draft
    from adloop.safety.preview import ChangePlan

    if blocked := _blocked(ADJUSTMENT_OPERATION, config):
        return blocked
    campaign_id = str(campaign_id or "").strip()
    errors: list[str] = [] if campaign_id.isdigit() else [f"campaign_id must be numeric, got '{campaign_id}'"]
    wanted, adjustment_errors = _normalize_adjustments(adjustments)
    errors.extend(adjustment_errors)
    if errors:
        return {"error": "Validation failed", "details": errors}

    state = _state(config, customer_id, campaign_id)
    if state is None:
        return {"error": f"Campaign {campaign_id} was not found in this account"}
    if state["status"] == "REMOVED":
        return {"error": f"Campaign {campaign_id} is removed"}

    used = _how_used(state)
    strategy = state["bidding_strategy"]
    by_target = {(c["kind"], c["target"]): c for c in state["criteria"]}
    names = _location_names(config, customer_id, [w["target"] for w in wanted if w["kind"] == "location"])

    rows: list[dict] = []
    payload: list[dict] = []
    warnings: list[str] = []
    opt_out = False
    for item in wanted:
        kind, target, percent = item["kind"], item["target"], item["percent"]
        criterion = by_target.get((kind, target))
        if criterion is None:
            errors.append({
                "device": f"The campaign has no {target} device setting to adjust.",
                "location": (
                    f"Location {target} is not one of the campaign's targeted locations. "
                    "An adjustment needs a targeted location; get_bid_adjustments lists them."
                ),
                "schedule": (
                    f"Schedule window {target} was not found on this campaign. "
                    "get_bid_adjustments lists the windows with their schedule_id."
                ),
            }[kind])
            continue
        if kind == "device":
            label = target.replace("_", " ").title()
        elif kind == "location":
            label = names.get(target) or f"location {target}"
        else:
            label = criterion["window"]

        current = criterion["bid_modifier"]
        current_pct = _percent(current)
        if percent == current_pct:
            warnings.append(f"{label} already has this adjustment; left out.")
            continue

        how = used[kind]
        back_to_none = percent == 0
        if how == _IGNORED and not back_to_none:
            errors.append(
                f"{label}: {strategy or 'this bidding strategy'} does not use {kind} "
                "adjustments, so the change would do nothing. No change made."
            )
            continue
        if how == _OPT_OUT_ONLY and percent not in (-100, 0):
            errors.append(
                f"{label}: {strategy} sets the bids itself. The only device adjustment "
                "Google uses with it is -100 (no ads on that device). No change made."
            )
            continue
        if how == _TARGET and percent != -100 and not back_to_none:
            warnings.append(
                f"{label}: this campaign bids to a target CPA, so {_percent_text(percent)} "
                "changes the CPA target on that device, not the bid."
            )

        new_multiplier = _multiplier(percent)
        if current == 0:
            warnings.append(f"{label} gets ads again: it is at -100% now.")
        else:
            try:
                check_bid_increase(current if current is not None else 1.0, new_multiplier, config.safety)
            except SafetyViolation as e:
                errors.append(
                    f"{label}: {e} (from {_percent_text(current_pct)} to {_percent_text(percent)} "
                    "the bid rises by more than the allowed share in one step)"
                )
                continue
        if percent == -100:
            opt_out = True
            warnings.append(f"{label}: -100% stops every ad of this campaign on that device.")

        rows.append({
            "what": kind,
            "name": label,
            "current_adjustment": _percent_text(current_pct),
            "adjustment": _percent_text(percent),
        })
        payload.append({
            "criterion_id": criterion["criterion_id"],
            "bid_modifier": new_multiplier,
            "expected_bid_modifier": current,
            "name": label,
            "kind": kind,
        })

    if errors:
        return {"error": "Validation failed", "details": errors}
    if not rows:
        return {
            "status": "NO_CHANGE",
            "message": "The campaign already has these adjustments.",
            "details": warnings,
        }

    if opt_out:
        # Every device's modifier as it would be after the change.
        after = {
            c["criterion_id"]: c["bid_modifier"] for c in state["criteria"] if c["kind"] == "device"
        }
        for entry in payload:
            if entry["kind"] == "device":
                after[entry["criterion_id"]] = entry["bid_modifier"]
        if after and all(value == 0 for value in after.values()):
            return {
                "error": "Validation failed",
                "details": [
                    "This would set every device to -100%, so the campaign could not serve at "
                    "all. Pause the campaign instead (pause_entity)."
                ],
            }
    if state["status"] != "ENABLED":
        warnings.append(f"The campaign is {state['status']}; the adjustments apply once it is enabled.")

    plan = ChangePlan(
        operation=ADJUSTMENT_OPERATION,
        entity_type="campaign",
        entity_id=campaign_id,
        customer_id=customer_id,
        changes={
            "campaign_id": campaign_id,
            "campaign_name": state["campaign_name"],
            "bidding_strategy": strategy,
            "adjustments": rows,
        },
        apply_only_payload={"modifiers": payload},
        # Switching a device off is a targeting restriction, like a first ad schedule.
        requires_double_confirm=opt_out,
    )
    return store_draft(plan, warnings=warnings or None)


def apply_bid_adjustments(client: object, cid: str, changes: dict) -> dict:
    """Set the planned bid modifiers in one request, after re-reading them."""
    from google.protobuf import field_mask_pb2

    modifiers = changes.get("modifiers") or []
    campaign_id = str(changes.get("campaign_id") or "")
    if not modifiers or not campaign_id.isdigit():
        raise ValueError("The plan carries no bid adjustments; draft the change again.")
    state = _campaign_state(client, cid, campaign_id)
    if state is None:
        raise ValueError(f"Campaign {campaign_id} was not found; nothing was changed.")
    current = {c["criterion_id"]: c["bid_modifier"] for c in state["criteria"]}

    def same(a: float | None, b: float | None) -> bool:
        if a is None or b is None:
            return a is b
        return abs(a - b) < 0.0005

    changed = [
        m.get("name") or m["criterion_id"] for m in modifiers
        if m["criterion_id"] not in current
        or not same(current[m["criterion_id"]], m.get("expected_bid_modifier"))
    ]
    if changed:
        raise ValueError(
            "These adjustments changed in Google Ads after the preview (or the target is "
            f"gone): {', '.join(changed)}. Nothing was changed; draft again."
        )

    service = client.get_service("CampaignCriterionService")
    operations = []
    for modifier in modifiers:
        operation = client.get_type("CampaignCriterionOperation")
        operation.update.resource_name = (
            f"customers/{cid}/campaignCriteria/{campaign_id}~{modifier['criterion_id']}"
        )
        operation.update.bid_modifier = float(modifier["bid_modifier"])
        operation.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=["bid_modifier"]))
        operations.append(operation)
    response = service.mutate_campaign_criteria(customer_id=cid, operations=operations)
    updated = [result.resource_name for result in response.results]
    return {"updated": updated, "updated_count": len(updated)}
