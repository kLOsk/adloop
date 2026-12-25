"""Planning for Meta ads: targeting values by name, and how many people they reach.

- ``act_{id}/targetingsearch`` finds interests, behaviors, job titles,
  employers and the other detailed targeting values;
  ``act_{id}/targetingsuggestions`` gives related ones.
- ``search?type=adgeolocation`` finds places, ``search?type=adlocale``
  languages.
- ``act_{id}/reachestimate`` sizes a targeting as a range. Meta never reports
  less than 1,000 people.
- ``act_{id}/targetingvalidation`` tells which detailed values Meta still
  accepts, ``act_{id}/targetingsentencelines`` how it understood the whole.

Nothing is created: every call is a read.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

from adloop.meta_ads.auth import MetaAdsApiError
from adloop.meta_ads.client import meta_get
from adloop.meta_ads.read import (
    _advantage_audience, _check_choice, _dict, _dicts, _num, _numeric_id, _today, account_meta, targeting_summary,
)

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

# kind → Meta's limit_type in the detailed targeting search.
_DETAILED = {
    "detailed": "", "interests": "interests", "behaviors": "behaviors", "job_titles": "work_positions",
    "employers": "work_employers", "industries": "industries", "life_events": "life_events",
    "fields_of_study": "education_majors", "schools": "education_schools",
    "education_level": "education_statuses", "family_status": "family_statuses",
    "relationship_status": "relationship_statuses", "income": "income",
}
_PLACES = {
    "places": ["country", "region", "city", "zip"], "countries": ["country"], "regions": ["region"],
    "cities": ["city"], "zips": ["zip"],
}
KINDS = (*_DETAILED, *_PLACES, "languages")
# What a targeting value of a type goes into, in an ad set's targeting.
DETAILED_TYPES = frozenset({
    "interests", "behaviors", "work_positions", "work_employers", "industries", "life_events", "education_majors",
    "education_schools", "education_statuses", "family_statuses", "relationship_statuses", "income",
})
# These two hold plain numbers in a targeting, the others {"id": ...}.
_PLAIN_NUMBERS = {"education_statuses", "relationship_statuses"}
_PLACE_KEYS = {"region": "regions", "city": "cities", "zip": "zips", "subcity": "subcities",
               "neighborhood": "neighborhoods"}
_PLATFORMS = ("facebook", "instagram", "messenger", "audience_network", "threads", "whatsapp")
_GENDER_CODES = {"men": 1, "women": 2}
_FLOOR = 1000
_HISTORY_DAYS = 90
MAX_LIMIT = 100
_MAX_DESCRIPTION = 200


def _range(row: dict, low: str, high: str) -> dict | None:
    bottom, top = _num(row.get(low)), _num(row.get(high))
    if bottom is None or top is None or bottom < 0 or top < 0:
        return None
    return {"from": int(bottom), "to": int(top)}


def _detailed_row(e: dict) -> dict:
    return {
        "type": e.get("type"),
        "id": str(e.get("id") or ""),
        "name": e.get("name"),
        "category": " > ".join(str(p).strip() for p in e.get("path") or [] if p) or None,
        "people_worldwide": _range(e, "audience_size_lower_bound", "audience_size_upper_bound"),
        "description": str(e.get("description") or "")[:_MAX_DESCRIPTION] or None,
    }


def _place_row(e: dict) -> dict:
    return {
        "type": e.get("type"),
        "key": str(e.get("key") or ""),
        "name": e.get("name"),
        "country": e.get("country_code"),
        "region": e.get("region"),
        "city": e.get("primary_city"),
    }


def search_meta_targeting(
    config: AdLoopConfig,
    *,
    query: str = "",
    kind: str = "detailed",
    country: str = "",
    related_to: list[dict] | None = None,
    limit: int = 25,
    ad_account_id: str = "",
) -> dict:
    """Targeting values by name, with the ids estimate_meta_audience takes."""
    kind = (kind or "detailed").strip().lower()
    _check_choice("kind", kind, KINDS)
    query = (query or "").strip()
    country = (country or "").strip().upper()
    if country and not (len(country) == 2 and country.isascii() and country.isalpha()):
        raise ValueError(f"country must be a two-letter code such as DE, got {country!r}.")
    if country and kind not in _PLACES:
        raise ValueError("country narrows places only (kind places, regions, cities or zips).")
    if related_to and kind not in _DETAILED:
        raise ValueError("related_to works with detailed targeting only (interests, behaviors, job titles and so on).")
    if not query and not related_to:
        raise ValueError("query is required, for example 'running shoes' or 'Berlin'.")
    limit = max(1, min(int(limit or 25), MAX_LIMIT))

    from adloop.meta_ads.read import resolve_account

    account = resolve_account(config, ad_account_id)
    result: dict[str, Any] = {"ad_account_id": account, "kind": kind, "query": query or None}
    if kind in _DETAILED:
        params: dict[str, Any] = {"limit": min(limit, 45) if related_to else limit}
        if _DETAILED[kind]:
            params["limit_type"] = _DETAILED[kind]
        if related_to:
            params["targeting_list"] = [{"type": t, "id": i} for t, i in _detailed_ids(related_to, "related_to")]
            payload = meta_get(config, f"act_{account}/targetingsuggestions", params)
        else:
            payload = meta_get(config, f"act_{account}/targetingsearch", params | {"q": query})
        rows = [_detailed_row(e) for e in _dicts(payload.get("data"))]
        result["note"] = (
            "Pass type and id to estimate_meta_audience as detailed. people_worldwide is Meta's estimate for the "
            "whole world; the size in the chosen places comes from the estimate."
        )
    elif kind == "languages":
        payload = meta_get(config, "search", {"type": "adlocale", "q": query, "limit": limit})
        rows = [{"type": "language", "key": e.get("key"), "name": e.get("name")} for e in _dicts(payload.get("data"))]
        result["note"] = "Pass key to estimate_meta_audience in languages."
    else:
        params = {"type": "adgeolocation", "q": query, "location_types": _PLACES[kind], "limit": limit}
        if country and kind != "countries":
            params["country_code"] = country
        payload = meta_get(config, "search", params)
        rows = [_place_row(e) for e in _dicts(payload.get("data"))]
        if country:
            rows = [r for r in rows if r["country"] == country]
        result["note"] = (
            "Pass a country's key to estimate_meta_audience in countries, and type and key of any other place in "
            "locations. Search finds places in English and in the local language."
        )
    rows = rows[:limit]
    result |= {"results": rows, "total": len(rows), "insights": []}
    if not rows:
        result["insights"].append(
            f"Meta knows no value for {query or 'these'!r} in {kind}. Try a broader or an English term."
        )
    return result


def _detailed_ids(values: Any, name: str) -> list[tuple[str, str]]:
    """``[{"type": "interests", "id": "..."}]`` checked, as (type, id)."""
    out = []
    for value in values or []:
        if not isinstance(value, dict):
            raise ValueError(f"{name} takes entries like {{\"type\": \"interests\", \"id\": \"6003…\"}}.")
        kind = str(value.get("type") or "").strip()
        if kind not in DETAILED_TYPES:
            raise ValueError(f"{name}: type must be one of {sorted(DETAILED_TYPES)}, got {kind!r}.")
        number = _numeric_id(f"{name} id", value.get("id"))
        if not number:
            raise ValueError(f"{name}: every entry needs the id from search_meta_targeting.")
        out.append((kind, number))
    return out


def _spec_group(pairs: list[tuple[str, str]]) -> dict[str, list]:
    group: dict[str, list] = {}
    for kind, number in pairs:
        group.setdefault(kind, []).append(int(number) if kind in _PLAIN_NUMBERS else {"id": number})
    return group


def _geo(countries: list[str] | None, locations: list[dict] | None) -> dict:
    geo: dict[str, list] = {}
    for code in countries or []:
        code = str(code).strip().upper()
        if not (len(code) == 2 and code.isascii() and code.isalpha()):
            raise ValueError(f"countries takes two-letter codes such as DE, got {code!r}.")
        geo.setdefault("countries", []).append(code)
    for place in locations or []:
        if not isinstance(place, dict):
            raise ValueError('locations takes entries like {"type": "city", "key": "576134", "radius_km": 25}.')
        kind, key = str(place.get("type") or ""), str(place.get("key") or "").strip()
        if kind not in _PLACE_KEYS or not key:
            raise ValueError(f"locations: type must be one of {sorted(_PLACE_KEYS)}, with the key from "
                             "search_meta_targeting; countries go into countries.")
        entry: dict[str, Any] = {"key": key}
        if place.get("radius_km") not in (None, ""):
            radius = _num(place["radius_km"])
            if kind != "city" or radius is None or not 17 <= radius <= 80:
                raise ValueError("radius_km applies to cities and must be between 17 and 80.")
            entry |= {"radius": round(radius), "distance_unit": "kilometer"}
        geo.setdefault(_PLACE_KEYS[kind], []).append(entry)
    return geo


def build_targeting(
    *,
    countries: list[str] | None = None,
    locations: list[dict] | None = None,
    exclude_locations: list[dict] | None = None,
    age_min: int = 18,
    age_max: int = 65,
    gender: str = "",
    languages: list[int] | None = None,
    detailed: list[dict] | None = None,
    also_match: list[dict] | None = None,
    exclude_detailed: list[dict] | None = None,
    custom_audiences: list[str] | None = None,
    exclude_custom_audiences: list[str] | None = None,
    platforms: list[str] | None = None,
) -> dict:
    """A targeting as Meta takes it, from checked values."""
    audiences = [_numeric_id("custom_audiences", a) for a in custom_audiences or [] if str(a).strip()]
    geo = _geo(countries, locations)
    if not geo and not audiences:
        raise ValueError("Pass at least one country or location, or a custom audience.")
    low, high = int(age_min), int(age_max)
    if not 13 <= low <= high <= 65:
        raise ValueError("age_min and age_max must be between 13 and 65 (65 means 65 and older).")
    spec: dict[str, Any] = {"age_min": low, "age_max": high}
    if geo:
        spec["geo_locations"] = geo
    without = _geo(None, exclude_locations)
    if without:
        spec["excluded_geo_locations"] = without
    gender = (gender or "").strip().lower()
    if gender:
        _check_choice("gender", gender, _GENDER_CODES)
        spec["genders"] = [_GENDER_CODES[gender]]
    if languages:
        spec["locales"] = [int(_numeric_id("languages", v)) for v in languages]
    groups = [_spec_group(_detailed_ids(v, n)) for v, n in ((detailed, "detailed"), (also_match, "also_match")) if v]
    if groups:
        spec["flexible_spec"] = groups
    if exclude_detailed:
        spec["exclusions"] = _spec_group(_detailed_ids(exclude_detailed, "exclude_detailed"))
    if audiences:
        spec["custom_audiences"] = [{"id": a} for a in audiences]
    left_out = [_numeric_id("exclude_custom_audiences", a) for a in exclude_custom_audiences or [] if str(a).strip()]
    if left_out:
        spec["excluded_custom_audiences"] = [{"id": a} for a in left_out]
    if platforms:
        chosen = [str(p).strip().lower() for p in platforms]
        for p in chosen:
            _check_choice("platforms", p, _PLATFORMS)
        spec["publisher_platforms"] = chosen
    return spec


def _lines(payload: dict) -> list[str]:
    return [f"{str(x.get('content') or '').strip()} {', '.join(str(c) for c in x.get('children') or [])}".strip()
            for x in _dicts(payload.get("targetingsentencelines"))]


def _invalid(config: AdLoopConfig, account: str, pairs: list[tuple[str, str]]) -> list[dict]:
    """The detailed values Meta does not accept (any more)."""
    if not pairs:
        return []
    payload = meta_get(config, f"act_{account}/targetingvalidation",
                       {"targeting_list": [{"type": t, "id": i} for t, i in pairs]})
    return [{"type": e.get("type"), "id": str(e.get("id") or ""), "name": e.get("name")}
            for e in _dicts(payload.get("data")) if e.get("valid") is False]


def _history(config: AdLoopConfig, account: str, time_zone: str | None) -> dict | None:
    """What the account paid for impressions and link clicks in the last 90 days."""
    today, _zone = _today(time_zone)
    end = today - timedelta(days=1)
    start = end - timedelta(days=_HISTORY_DAYS - 1)
    payload = meta_get(config, f"act_{account}/insights", {
        "level": "account", "fields": "spend,impressions,inline_link_clicks",
        "time_range": {"since": start.isoformat(), "until": end.isoformat()},
    })
    row = _dict(next(iter(payload.get("data") or []), {}))
    spend, shown = _num(row.get("spend")) or 0.0, _num(row.get("impressions")) or 0.0
    if spend <= 0 or shown <= 0:
        return None
    clicks = _num(row.get("inline_link_clicks")) or 0.0
    return {
        "days": _HISTORY_DAYS, "spend": round(spend, 2), "impressions": int(shown), "link_clicks": int(clicks),
        "cpm": round(spend / shown * 1000, 2), "cost_per_link_click": round(spend / clicks, 2) if clicks else None,
    }


def estimate_meta_audience(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    ad_set_id: str = "",
    daily_budget: float | None = None,
    **choices: Any,
) -> dict:
    """How many people a targeting reaches, and what a daily budget buys at the account's own prices."""
    ad_set = _numeric_id("ad_set_id", ad_set_id)
    budget = None
    if daily_budget is not None:
        budget = _num(daily_budget)
        if budget is None or budget <= 0:
            raise ValueError("daily_budget must be a positive amount in the account currency.")
    meta = account_meta(config, ad_account_id)
    account, currency = meta["ad_account_id"], meta["currency"]
    insights: list[str] = []
    name = None
    if ad_set:
        given = [k for k, v in choices.items() if v and (k, v) not in (("age_min", 18), ("age_max", 65))]
        if given:
            raise ValueError(f"ad_set_id uses the ad set's own targeting; leave out {', '.join(sorted(given))}.")
        found = meta_get(config, ad_set, {"fields": "id,name,account_id,targeting"})
        if str(found.get("account_id") or "").removeprefix("act_") != account:
            raise ValueError(f"The ad set {ad_set} does not belong to ad account {account}.")
        spec, name = _dict(found.get("targeting")), found.get("name")
    else:
        spec = build_targeting(**choices)
        pairs = [p for key in ("detailed", "also_match", "exclude_detailed")
                 for p in _detailed_ids(choices.get(key), key)]
        refused = _invalid(config, account, pairs)
        if refused:
            raise ValueError(
                "Meta does not offer these values (any more): "
                + ", ".join(f"{r['type']} {r['id']}" + (f" ({r['name']})" if r["name"] else "") for r in refused)
                + ". Look them up with search_meta_targeting."
            )

    try:
        data = meta_get(config, f"act_{account}/reachestimate", {"targeting_spec": spec}).get("data")
    except MetaAdsApiError as exc:
        if exc.kind == "invalid_request" and "conflicting location" in str(exc):
            raise ValueError(
                "Two of the places overlap, for example a country and a city inside it. Keep the smaller one to "
                "reach only that place, or the larger one for all of it."
            ) from exc
        raise
    estimate = _dict(data[0] if isinstance(data, list) and data else data)
    people = _range(estimate, "users_lower_bound", "users_upper_bound")
    ready = estimate.get("estimate_ready")
    understood = _lines(meta_get(config, f"act_{account}/targetingsentencelines", {"targeting_spec": spec}))
    if not spec.get("publisher_platforms"):
        # Meta's sentence then names old default placements, without Instagram, though it uses all of them.
        understood = [line for line in understood if not line.startswith("Placements")]

    if people is None or ready is False:
        insights.append("Meta has no size for this audience at the moment (this happens with new or inactive custom "
                        "audiences). It does not mean the audience is empty.")
    elif people["to"] <= _FLOOR:
        insights.append(f"Meta reports {_FLOOR:,} people as its lowest figure, so the real audience may be far "
                        "smaller and an ad set for it may hardly deliver.")
    if spec.get("flexible_spec") and _advantage_audience(spec) is not False:
        insights.append(
            "Meta may show the ads beyond the chosen interests and behaviors when Advantage+ audience is on or the "
            "optimization goal widens detailed targeting by itself. The estimate covers the chosen audience only."
        )

    result: dict[str, Any] = {
        "ad_account_id": account,
        "currency": currency,
        "ad_set_id": ad_set or None,
        "ad_set_name": name,
        "people": people,
        "targeting_as_meta_reads_it": understood,
        "targeting_summary": targeting_summary(spec) if ad_set else None,
        "insights": insights,
        "note": (
            "people is Meta's range of accounts matching this targeting, not the number an ad will reach. Nothing "
            "was created."
        ),
    }
    if budget is not None:
        prices = _history(config, account, meta["time_zone"])
        if prices is None:
            insights.append(f"The account spent nothing in the last {_HISTORY_DAYS} days, so there are no prices of "
                            "its own to work out what the budget would buy.")
        else:
            shown = budget / prices["cpm"] * 1000 if prices["cpm"] else 0
            result["account_prices"] = prices
            result["budget"] = {
                "daily_budget": round(budget, 2),
                "impressions_per_day": round(shown),
                "link_clicks_per_day": (round(budget / prices["cost_per_link_click"], 1)
                                        if prices["cost_per_link_click"] else None),
            }
            result["note"] += (
                " budget works with what this account paid on average in that time, across all its audiences and "
                "goals: a rough guide, not a forecast by Meta."
            )
    if not ad_set:
        result["targeting"] = spec
    return result


__all__ = ["DETAILED_TYPES", "KINDS", "build_targeting", "estimate_meta_audience", "search_meta_targeting"]
