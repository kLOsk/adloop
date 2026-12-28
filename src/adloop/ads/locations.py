"""Where a campaign shows its ads: places, excluded places and radius targets.

A campaign's locations are campaign criteria of three types, and only the
first has a geo target ID:

    LOCATION        a place (country, region, city), targeted or excluded
    PROXIMITY       a radius around an address or a coordinate, never excluded
    LOCATION_GROUP  the area around the business's own locations, set up in
                    Google Ads

A read that asks for LOCATION alone makes a campaign that targets 20 km
around a shop look as if it had no location at all, and a change that
replaces the places leaves the radius active. So everything that reads or
changes locations goes through here.

``campaign_criterion.proximity`` as of v25: ``radius``, ``radius_units``
(KILOMETERS or MILES), and either ``address`` (street_address, city_name,
postal_code, province_code, country_code) or ``geo_point`` (micro degrees).
Google looks an address up itself. A criterion cannot be edited: a different
radius is a new criterion and the removal of the old one, in one request.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

# "Radius targeting requires setting a radius of at least 1 km around any
# given location" (Google Ads Help, answer 1722043); at most 800 km or 500
# miles (Google Ads API, System limits), and at most 500 radius targets per
# campaign (Google Ads Help, answer 6372658).
MIN_RADIUS_KM = 1.0
MAX_RADIUS = {"KILOMETERS": 800, "MILES": 500}
MAX_RADIUS_TARGETS = 500
_KM_PER_MILE = 1.609344

_UNITS = {
    "KM": "KILOMETERS", "KILOMETER": "KILOMETERS", "KILOMETERS": "KILOMETERS", "KILOMETRES": "KILOMETERS",
    "MI": "MILES", "MILE": "MILES", "MILES": "MILES",
}
# What the caller writes -> Google's AddressInfo field.
ADDRESS_FIELDS = {
    "street_address": "street_address",
    "postal_code": "postal_code",
    "city": "city_name",
    "province_code": "province_code",
    "country_code": "country_code",
}
_KEYS = ("radius", "unit", "latitude", "longitude", *ADDRESS_FIELDS)

PROXIMITY_FIELDS = tuple(f"campaign_criterion.proximity.{field}" for field in (
    "radius", "radius_units", "geo_point.latitude_in_micro_degrees", "geo_point.longitude_in_micro_degrees",
    *(f"address.{name}" for name in ADDRESS_FIELDS.values()),
))
_CRITERIA_SELECT = (
    "SELECT campaign.id, campaign_criterion.criterion_id, campaign_criterion.type, "
    "campaign_criterion.negative, campaign_criterion.bid_modifier, "
    f"campaign_criterion.location.geo_target_constant, {', '.join(PROXIMITY_FIELDS)} "
    "FROM campaign_criterion WHERE {where} "
    "AND campaign_criterion.type IN ('LOCATION', 'PROXIMITY', 'LOCATION_GROUP') "
    "AND campaign_criterion.status != 'REMOVED'"
)


# ---------------------------------------------------------------------------
# What the caller passes
# ---------------------------------------------------------------------------


def _number(value: object) -> float | None:
    """A finite number, also when it arrives as text; None for anything else."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _one_radius(label: str, item: object) -> tuple[dict, list[str]]:
    if not isinstance(item, dict):
        return {}, [f"{label}: must be an object with radius and an address or coordinates"]
    errors: list[str] = []
    if unknown := sorted(set(item) - set(_KEYS)):
        errors.append(f"{label}: unknown fields {unknown}; allowed: {list(_KEYS)}")

    unit = _UNITS.get(str(item.get("unit") or "km").strip().upper())
    if unit is None:
        errors.append(f"{label}: unit must be km or miles, got '{item.get('unit')}'")
    radius = _number(item.get("radius"))
    if radius is None or radius <= 0:
        errors.append(f"{label}: radius is required and must be a number above 0")
    elif unit and radius * (_KM_PER_MILE if unit == "MILES" else 1) < MIN_RADIUS_KM - 0.005:
        errors.append(f"{label}: Google needs a radius of at least 1 km (0.62 miles)")
    elif unit and radius > MAX_RADIUS[unit]:
        errors.append(f"{label}: Google allows a radius of at most 800 km or 500 miles")

    address = {key: str(item.get(key) or "").strip() for key in ADDRESS_FIELDS}
    address = {key: value for key, value in address.items() if value}
    has_point = item.get("latitude") not in (None, "") or item.get("longitude") not in (None, "")
    target: dict = {"radius": radius, "unit": unit}
    if has_point and address:
        errors.append(f"{label}: pass an address or latitude and longitude, not both")
    elif has_point:
        latitude, longitude = _number(item.get("latitude")), _number(item.get("longitude"))
        if latitude is None or not -90 <= latitude <= 90:
            errors.append(f"{label}: latitude must be a number from -90 to 90")
        if longitude is None or not -180 <= longitude <= 180:
            errors.append(f"{label}: longitude must be a number from -180 to 180")
        if latitude is not None and longitude is not None:
            # Google stores micro degrees; the same rounding makes comparisons exact.
            target.update(latitude=round(latitude, 6), longitude=round(longitude, 6))
    elif address:
        country = address.get("country_code", "").upper()
        if len(country) != 2 or not country.isalpha():
            errors.append(f"{label}: country_code is required with an address (two letters, e.g. DE or US)")
        if not address.get("city") and not address.get("postal_code"):
            # A street name exists in many towns, a country is no centre.
            errors.append(f"{label}: an address needs a city or a postal_code")
        address["country_code"] = country
        target["address"] = address
    else:
        errors.append(f"{label}: pass an address (city or postal_code, with country_code) or latitude and longitude")
    return target, errors


def normalize_radius_targets(items: list | None) -> tuple[list[dict], list[str]]:
    """``(targets, errors)``: checked, in one spelling, without repeats."""
    targets: list[dict] = []
    errors: list[str] = []
    seen: set[tuple] = set()
    for i, item in enumerate(items or []):
        target, problems = _one_radius(f"radius_targets {i + 1}", item)
        errors.extend(problems)
        if not problems and (key := _key(target)) not in seen:
            seen.add(key)
            targets.append(target)
    if len(targets) > MAX_RADIUS_TARGETS:
        errors.append(f"Google allows at most {MAX_RADIUS_TARGETS} radius targets per campaign, got {len(targets)}")
    return targets, errors


# ---------------------------------------------------------------------------
# Reading and naming
# ---------------------------------------------------------------------------


def radius_text(target: dict) -> str:
    """'20 km around Unter den Linden 77, 10117 Berlin, DE'."""
    radius = f"{float(target.get('radius') or 0):.2f}".rstrip("0").rstrip(".")
    unit = "miles" if target.get("unit") == "MILES" else "km"
    address = target.get("address") or {}
    if address.get("city") or address.get("postal_code") or address.get("street_address"):
        town = " ".join(
            address[key] for key in ("postal_code", "city", "province_code") if address.get(key)
        )
        centre = ", ".join(
            part for part in (address.get("street_address"), town, address.get("country_code")) if part
        )
    else:
        centre = f"{target.get('latitude')}, {target.get('longitude')}"
    return f"{radius} {unit} around {centre}"


def _key(target: dict) -> tuple:
    """What makes two radius targets the same: size, unit and centre as given."""
    address = target.get("address") or {}
    centre: tuple
    if any(address.get(key) for key in ("street_address", "city", "postal_code")):
        centre = tuple((address.get(key) or "").casefold() for key in ADDRESS_FIELDS)
    else:
        centre = (target.get("latitude"), target.get("longitude"))
    return round(float(target.get("radius") or 0), 3), target.get("unit"), centre


def radius_from_row(row: dict) -> dict:
    """A radius target from a flat row that holds ``PROXIMITY_FIELDS``."""
    prefix = "campaign_criterion.proximity."
    address = {
        key: str(row.get(f"{prefix}address.{field}") or "") for key, field in ADDRESS_FIELDS.items()
    }
    target: dict = {
        "criterion_id": str(row.get("campaign_criterion.criterion_id") or ""),
        "radius": round(float(row.get(prefix + "radius") or 0), 3),
        # Google documents kilometres as the default of an unset unit.
        "unit": "MILES" if row.get(prefix + "radius_units") == "MILES" else "KILOMETERS",
        "latitude": round(int(row.get(prefix + "geo_point.latitude_in_micro_degrees") or 0) / 1_000_000, 6),
        "longitude": round(int(row.get(prefix + "geo_point.longitude_in_micro_degrees") or 0) / 1_000_000, 6),
        "address": {key: value for key, value in address.items() if value},
    }
    if adjustment := _adjustment(row):
        target["adjustment_pct"] = adjustment
    return target


def _adjustment(row: dict) -> float:
    """The bid adjustment in percent; 0 when there is none (unset or 1.0)."""
    modifier = row.get("campaign_criterion.bid_modifier")
    return round((float(modifier) - 1) * 100, 2) if modifier else 0.0


def empty_locations() -> dict:
    return {"places": [], "excluded_places": [], "radius_targets": [], "location_groups": 0}


def _sorted_criteria(rows: list[dict]) -> dict[str, dict]:
    """campaign id -> its places, excluded places, radius targets and location groups."""
    found: dict[str, dict] = {}
    for row in rows:
        state = found.setdefault(str(row.get("campaign.id") or ""), empty_locations())
        kind = row.get("campaign_criterion.type")
        if kind == "PROXIMITY":
            state["radius_targets"].append(radius_from_row(row))
        elif kind == "LOCATION_GROUP":
            state["location_groups"] += 1
        elif kind == "LOCATION":
            geo_id = str(row.get("campaign_criterion.location.geo_target_constant") or "").rsplit("/", 1)[-1]
            state["excluded_places" if row.get("campaign_criterion.negative") else "places"].append(geo_id)
    return found


def read_locations(config: AdLoopConfig, customer_id: str, campaign_id: str) -> dict:
    """One campaign's locations; a failed read raises."""
    from adloop.ads.gaql import execute_query

    rows = execute_query(
        config, customer_id, _CRITERIA_SELECT.format(where=f"campaign.id = {campaign_id}")
    )
    # One campaign was asked for, so whatever came back belongs to it.
    found = _sorted_criteria([{**row, "campaign.id": campaign_id} for row in rows])
    return found.get(str(campaign_id)) or empty_locations()


def read_all_locations(search, where: str) -> dict[str, dict]:
    """The same for every campaign ``where`` matches; ``search`` runs a query and returns rows."""
    return _sorted_criteria(search(_CRITERIA_SELECT.format(where=where)))


# ---------------------------------------------------------------------------
# Changing a campaign's locations
# ---------------------------------------------------------------------------

_ADD_UP = "Places and radius targets add up: the campaign reaches everyone in any of them."
_INTEREST_NOTE = (
    "Without location_option, Google's default (PRESENCE_OR_INTEREST) also shows the ads to people "
    "elsewhere who show interest in this area. To reach only people who are there, pass "
    "location_option='PRESENCE'."
)


def new_campaign_warnings(geo_target_ids: list | None, radius_targets: list[dict], location_option: str) -> list[str]:
    if not radius_targets:
        return []
    warnings = []
    if geo_target_ids:
        warnings.append(
            f"{_ADD_UP} A radius inside a targeted place limits nothing. To serve only within the "
            "radius, leave geo_target_ids out."
        )
    if not location_option:
        warnings.append(_INTEREST_NOTE)
    return warnings


def location_change(
    config: AdLoopConfig,
    customer_id: str,
    campaign_id: str,
    geo_target_ids: list[str] | None,
    radius_targets: list[dict] | None,
) -> dict:
    """What a change of places or radius targets does to the campaign's reach.

    ``{"changes", "payload", "warnings"}`` for the plan, or ``{"error"}``;
    ``changes`` holds only what really changes. A list left out (None) stays
    as it is, and the warnings say what that means: a radius nobody mentioned
    is how a campaign ends up reaching more people than its owner approved.
    """
    try:
        state = read_locations(config, customer_id, campaign_id)
    except Exception:
        if radius_targets is not None:
            raise
        # The places can still be replaced; only the statement about the rest is missing.
        return {"changes": {"geo_target_ids": geo_target_ids}, "payload": {}, "warnings": [
            "The campaign's radius targets could not be read. If it has any, they stay active next to "
            "the new places."
        ]}

    changes: dict = {}
    payload: dict = {}
    warnings: list[str] = []
    places, current = state["places"], state["radius_targets"]
    texts = [radius_text(target) for target in current]

    if geo_target_ids is not None:
        if {str(geo_id) for geo_id in geo_target_ids} == set(places):
            warnings.append(f"The geo targets are already {sorted(places)}; left as they are.")
        else:
            changes.update(current_geo_target_ids=sorted(places), geo_target_ids=geo_target_ids)
    if radius_targets is None:
        if current and changes:
            changes["kept_radius_targets"] = texts
            payload["pinned_radius_ids"] = sorted(target["criterion_id"] for target in current)
            warnings.append(
                f"This campaign also targets {'; '.join(texts)}. That stays active. {_ADD_UP} To change it, "
                "pass radius_targets with the full list you want, or [] to remove it."
            )
    else:
        remaining_places = places if geo_target_ids is None else geo_target_ids
        if not radius_targets and not remaining_places and not state["location_groups"]:
            return {"error": (
                "This would leave the campaign without any location, and it would then serve worldwide. "
                "Pass at least one radius target or geo_target_ids."
            )}
        wanted = {_key(target): target for target in radius_targets}
        existing = {_key(target) for target in current}
        gone = [target for target in current if _key(target) not in wanted]
        if not gone and set(wanted) <= existing:
            warnings.append(f"The radius targets are already {'; '.join(texts) or 'empty'}; left as they are.")
        else:
            changes["current_radius_targets"] = texts
            changes["radius_targets"] = [radius_text(target) for target in radius_targets]
            payload["pinned_radius_ids"] = sorted(target["criterion_id"] for target in current)
            payload["radius_remove_ids"] = sorted(target["criterion_id"] for target in gone)
            payload["radius_create"] = [target for key, target in wanted.items() if key not in existing]
            if adjusted := [target for target in gone if target.get("adjustment_pct")]:
                warnings.append("Bid adjustments that go with the removed radius: " + "; ".join(
                    f"{radius_text(target)} ({target['adjustment_pct']:+g}%)" for target in adjusted
                ) + ".")
        if radius_targets and geo_target_ids is None and places:
            warnings.append(
                f"The campaign keeps its {len(places)} targeted place{'s' if len(places) != 1 else ''} (geo target "
                f"IDs {', '.join(sorted(places)[:20])}). {_ADD_UP} A radius inside one of them limits nothing. To "
                "serve only within the radius, pass geo_target_ids=[] in the same call."
            )
        elif radius_targets and geo_target_ids:
            warnings.append(f"{_ADD_UP} A radius inside a targeted place limits nothing.")
    if state["location_groups"]:
        warnings.append(
            "The campaign also targets the area around the business's own locations (a location group set up "
            "in Google Ads). AdLoop does not change that, and it stays active."
        )
    return {"changes": changes, "payload": payload, "warnings": warnings}


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def radius_create(client: object, campaign_path: str, target: dict) -> object:
    """A MutateOperation that adds one radius target."""
    op = client.get_type("MutateOperation")
    criterion = op.campaign_criterion_operation.create
    criterion.campaign = campaign_path
    proximity = criterion.proximity
    proximity.radius = target["radius"]
    proximity.radius_units = getattr(client.enums.ProximityRadiusUnitsEnum, target["unit"])
    if address := target.get("address"):
        for key, field in ADDRESS_FIELDS.items():
            if address.get(key):
                setattr(proximity.address, field, address[key])
    else:
        proximity.geo_point.latitude_in_micro_degrees = round(target["latitude"] * 1_000_000)
        proximity.geo_point.longitude_in_micro_degrees = round(target["longitude"] * 1_000_000)
    return op


def radius_replacement_ops(
    client: object, service: object, cid: str, changes: dict, campaign_path: str
) -> tuple[list, list]:
    """``(removes, creates)``; refuses when the radius targets moved after the preview.

    Also called when the preview only said which ones stay: that sentence has
    to be true at the moment of the change.
    """
    if "pinned_radius_ids" not in changes:
        if "radius_targets" in changes:
            raise RuntimeError("This plan is incomplete (its radius targets are missing). Draft the change again.")
        return [], []
    campaign_id = changes["campaign_id"]
    current = {
        str(row.campaign_criterion.criterion_id): row.campaign_criterion.resource_name
        for row in service.search(customer_id=cid, query=(
            "SELECT campaign_criterion.resource_name, campaign_criterion.criterion_id "
            f"FROM campaign_criterion WHERE campaign.id = {campaign_id} "
            "AND campaign_criterion.type = 'PROXIMITY' AND campaign_criterion.status != 'REMOVED'"))
    }
    if sorted(current) != sorted(changes["pinned_radius_ids"]):
        raise RuntimeError(
            f"The radius targets of campaign {campaign_id} changed after this preview; "
            "nothing was sent. Draft the change again."
        )
    removes = []
    for criterion_id in changes.get("radius_remove_ids") or []:
        op = client.get_type("MutateOperation")
        op.campaign_criterion_operation.remove = current[criterion_id]
        removes.append(op)
    return removes, [
        radius_create(client, campaign_path, target) for target in changes.get("radius_create") or []
    ]
