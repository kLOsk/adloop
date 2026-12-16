"""LinkedIn campaign planning: find targeting values, size the audience, bid guidance.

- ``adTargetingFacets`` lists the facets and which finders each supports;
  ``adTargetingEntities`` answers ``q=typeahead`` (search by text) or
  ``q=adTargetingFacet`` (the whole list of a small facet).
- ``audienceCounts?q=targetingCriteriaV2`` sizes a targeting.
- ``adBudgetPricing?q=criteriaV2`` gives LinkedIn's suggested bid, bid limits
  and daily budget limits for a targeting. Tested against the live API, it
  answers in USD whatever the account's currency, so the guidance is
  labelled USD and the budget arithmetic uses the account's own recent CPM
  and CPC, which are in its currency.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from adloop.linkedin_ads.client import li_get, restli_value, urn, urn_id

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

# Friendly names → LinkedIn facet names. LinkedIn's own facet names work too.
FACETS = {
    "locations": "locations",
    "profile_locations": "profileLocations",
    "ip_locations": "ipLocations",
    "languages": "interfaceLocales",
    "job_functions": "jobFunctions",
    "seniorities": "seniorities",
    "titles": "titles",
    "past_titles": "titlesPast",
    "skills": "skills",
    "industries": "industries",
    "company_sizes": "staffCountRanges",
    "companies": "employers",
    "past_companies": "employersPast",
    "followed_companies": "followedCompanies",
    "company_revenue": "revenue",
    "company_growth": "growthRate",
    "company_category": "companyCategory",
    "degrees": "degrees",
    "fields_of_study": "fieldsOfStudy",
    "schools": "schools",
    "member_groups": "groups",
    "member_traits": "memberBehaviors",
    "interests": "interests",
    "years_of_experience": "yearsOfExperienceRanges",
    "age_ranges": "ageRanges",
    "genders": "genders",
}
_LOCATION_FACETS = {"locations", "profileLocations", "ipLocations"}
CAMPAIGN_TYPES = {
    "sponsored_content": "SPONSORED_UPDATES",
    "text_ads": "TEXT_AD",
    "message_ads": "SPONSORED_INMAILS",
}
# LinkedIn runs no campaign below 300 members; its help recommends at least
# 50,000 for Sponsored Content and text ads and 15,000 for message ads.
# Message ads (SPONSORED_INMAILS) are priced per message sent; the API still
# calls that bid type CPM, and its guidance is the price per send.
MIN_AUDIENCE = 300
RECOMMENDED_AUDIENCE = {"sponsored_content": 50_000, "text_ads": 50_000, "message_ads": 15_000}
# Recent cost first; an account that paused for months falls back to a year.
_HISTORY_WINDOWS = (90, 365)

_facets: dict[str, list[str]] = {}
_lock = threading.Lock()


def reset_facet_cache() -> None:
    with _lock:
        _facets.clear()


def facet_finders(config: AdLoopConfig) -> dict[str, list[str]]:
    with _lock:
        if _facets:
            return dict(_facets)
    payload = li_get(config, "adTargetingFacets", {})
    found = {str(e.get("facetName")): [str(f) for f in e.get("availableEntityFinders") or []]
             for e in payload.get("elements") or [] if isinstance(e, dict) and e.get("facetName")}
    with _lock:
        _facets.update(found)
        return dict(_facets)


def resolve_facet(config: AdLoopConfig, facet: str) -> str:
    name = FACETS.get(facet.strip().lower(), facet.strip())
    name = urn_id(name) if name.startswith("urn:li:") else name
    finders = facet_finders(config)
    if name not in finders:
        raise ValueError(f"Unknown targeting facet {facet!r}. Use one of {sorted(FACETS)}.")
    return name


def search_linkedin_targeting(config: AdLoopConfig, *, facet: str, query: str = "", limit: int = 25) -> dict:
    from adloop.linkedin_ads.targeting import _names, _lock as names_lock, facet_label

    name = resolve_facet(config, facet)
    finders = facet_finders(config)[name]
    limit = max(1, min(int(limit or 25), 100))
    facet_urn = quote(urn("adTargetingFacet", name), safe="")
    query = (query or "").strip()
    if query and "TYPEAHEAD" in finders:
        payload = li_get(config, "adTargetingEntities", {
            "q": "typeahead", "facet": facet_urn, "query": quote(query, safe=""), "queryVersion": "QUERY_USES_URNS"})
        how = "search"
    elif "AD_TARGETING_FACET" in finders:
        payload = li_get(config, "adTargetingEntities", {
            "q": "adTargetingFacet", "facet": facet_urn, "queryVersion": "QUERY_USES_URNS"})
        how = "full list"
    elif name in ("audienceMatchingSegments", "dynamicSegments"):
        raise ValueError("Matched and predictive audiences belong to the ad account; they are listed in Campaign "
                         "Manager under Audiences, and get_linkedin_targeting names those a campaign uses.")
    else:
        raise ValueError(f"The {facet_label(name)} facet can only be searched by text: pass a query.")
    values = [{"urn": str(e["urn"]), "name": str(e.get("name") or "")}
              for e in payload.get("elements") or [] if isinstance(e, dict) and e.get("urn")]
    if how == "full list" and query:
        values = [v for v in values if query.lower() in v["name"].lower()]
    with names_lock:
        _names.update({v["urn"]: v["name"] for v in values if v["name"]})
    total = len(values)
    return {
        "facet": name,
        "label": facet_label(name),
        "query": query or None,
        "values": values[:limit],
        "total": total,
        "note": (
            "Pass the urn values to estimate_linkedin_audience under this facet, e.g. "
            f"targeting={{\"{next((k for k, v in FACETS.items() if v == name), name)}\": [\"<urn>\", ...]}}. "
            "Values within one facet are OR; facets are AND."
        ),
        **({"hint": "LinkedIn's title and skill search knows the English names; try the English term."}
           if not total and query and name in ("titles", "titlesPast", "skills") else {}),
    }


def _criteria(
    base: dict | None, include: dict[str, list[str]], exclude: dict[str, list[str]] | None, config: AdLoopConfig,
) -> dict:
    """targetingCriteria: the base campaign's, with the given facets replaced."""
    groups: list[dict[str, list[str]]] = []
    excluded: dict[str, list[str]] = {}
    if base:
        from adloop.linkedin_ads.targeting import _groups

        groups, excluded = _groups(base)
    replace = {}
    for key, values in (include or {}).items():
        facet_urn = urn("adTargetingFacet", resolve_facet(config, key))
        replace[facet_urn] = [str(v).strip() for v in values or [] if str(v).strip()]
    for facet_urn, values in replace.items():
        groups = [{f: vs for f, vs in g.items() if f != facet_urn} for g in groups]
        groups = [g for g in groups if g]
        if values:
            groups.append({facet_urn: values})
    for key, values in (exclude or {}).items():
        facet_urn = urn("adTargetingFacet", resolve_facet(config, key))
        values = [str(v).strip() for v in values or [] if str(v).strip()]
        if values:
            excluded[facet_urn] = values
        else:
            excluded.pop(facet_urn, None)
    bad = [v for g in groups for vs in g.values() for v in vs if not v.startswith("urn:li:")]
    bad += [v for vs in excluded.values() for v in vs if not v.startswith("urn:li:")]
    if bad:
        raise ValueError(f"Targeting values must be LinkedIn URNs, got {bad[:3]}; find them with search_linkedin_targeting.")
    if not any(urn_id(f) in _LOCATION_FACETS for g in groups for f in g):
        raise ValueError("LinkedIn requires a location: add locations (or profile_locations) to the targeting.")
    criteria: dict[str, Any] = {"include": {"and": [{"or": g} for g in groups]}}
    if excluded:
        criteria["exclude"] = {"or": excluded}
    return criteria


def _money(block: Any) -> dict | None:
    if not isinstance(block, dict):
        return None
    out = {k: round(float(v["amount"]), 2) for k, v in block.items() if isinstance(v, dict) and v.get("amount")}
    currencies = {v.get("currencyCode") for v in block.values() if isinstance(v, dict)}
    out["currency"] = currencies.pop() if len(currencies) == 1 else None
    return out


def _pricing(config: AdLoopConfig, account: str, campaign_type: str, criteria: dict, bid_type: str) -> dict:
    payload = li_get(config, "adBudgetPricing", {
        "q": "criteriaV2",
        "account": quote(urn("sponsoredAccount", account), safe=""),
        "campaignType": CAMPAIGN_TYPES[campaign_type],
        "bidType": bid_type,
        "matchType": "EXACT",
        "targetingCriteria": restli_value(criteria),
    })
    e = next(iter(payload.get("elements") or []), {}) or {}
    return {
        "suggested_bid": _money(e.get("suggestedBid")),
        "bid_limits": _money(e.get("bidLimits")),
        "daily_budget_limits": _money(e.get("dailyBudgetLimits")),
    }


def _history(config: AdLoopConfig, account: str) -> dict | None:
    from adloop.linkedin_ads.read import analytics

    end = datetime.now(timezone.utc).date() - timedelta(days=1)
    for days in _HISTORY_WINDOWS:
        rows = analytics(config, account=account, pivot="ACCOUNT", start=end - timedelta(days=days - 1), end=end)
        spend = sum(float(r.get("costInLocalCurrency") or 0) for r in rows)
        impressions = sum(int(r.get("impressions") or 0) for r in rows)
        clicks = sum(int(r.get("clicks") or 0) for r in rows)
        if spend and impressions:
            break
    else:
        return None
    return {
        "days": days,
        "spend": round(spend, 2),
        "cpm": round(spend / impressions * 1000, 2),
        "cpc": round(spend / clicks, 2) if clicks else None,
        "ctr": round(clicks / impressions, 4),
    }


def estimate_linkedin_audience(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    campaign_id: str = "",
    targeting: dict[str, list[str]] | None = None,
    exclude: dict[str, list[str]] | None = None,
    campaign_type: str = "sponsored_content",
    daily_budget: float | None = None,
) -> dict:
    from adloop.linkedin_ads.read import _ALL_CAMPAIGN_STATUSES, _campaigns, account_meta
    from adloop.linkedin_ads.targeting import _all_values, _groups, describe, resolve_values

    campaign_type = (campaign_type or "sponsored_content").strip().lower()
    if campaign_type not in CAMPAIGN_TYPES:
        raise ValueError(f"campaign_type must be one of {sorted(CAMPAIGN_TYPES)}, got {campaign_type!r}.")
    if not campaign_id and not targeting:
        raise ValueError("Pass campaign_id (to size a campaign's targeting) or targeting (facet → URNs), or both "
                         "to see what a change would do.")
    if daily_budget is not None and float(daily_budget) <= 0:
        raise ValueError("daily_budget must be positive.")
    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    currency = meta["currency"]

    base = None
    campaign_name = None
    if campaign_id:
        wanted = urn_id(campaign_id.strip())
        match = [c for c in _campaigns(config, account, _ALL_CAMPAIGN_STATUSES) if str(c.get("id")) == wanted]
        if not match:
            raise ValueError(f"Campaign {wanted} is not in ad account {account} (see get_linkedin_campaigns).")
        base = match[0].get("targetingCriteria") or {}
        campaign_name = match[0].get("name")
    criteria = _criteria(base, targeting or {}, exclude, config)

    counts = li_get(config, "audienceCounts", {"q": "targetingCriteriaV2", "targetingCriteria": restli_value(criteria)})
    first = next(iter(counts.get("elements") or []), {}) or {}
    audience = int(first.get("total") or 0)
    messages = campaign_type == "message_ads"
    pricing = {bid: _pricing(config, account, campaign_type, criteria, bid) for bid in (("CPM",) if messages else ("CPM", "CPC"))}
    # The account's CPM and CPC say nothing about the price of a sent message.
    history = None if messages else _history(config, account)

    include, excluded = _groups(criteria)
    names, name_note = resolve_values(config, _all_values(include, excluded))

    insights: list[str] = []
    notes: list[str] = []
    recommended = RECOMMENDED_AUDIENCE[campaign_type]
    if audience < MIN_AUDIENCE:
        insights.append(f"The audience has {audience} members; LinkedIn runs no campaign below {MIN_AUDIENCE}. Widen it.")
    elif audience < recommended:
        insights.append(
            f"The audience has {audience:,} members, below the {recommended:,} LinkedIn recommends for "
            f"{campaign_type.replace('_', ' ')}: delivery may be slow and the same people will see the ads often. "
            "That can be right for a narrow niche; otherwise widen a facet."
        )
    elif audience > 10_000_000:
        insights.append(f"The audience has {audience:,} members, very broad for B2B: narrow it by function, "
                        "seniority, industry or company size.")
    guide_currency = (pricing["CPM"]["suggested_bid"] or {}).get("currency")
    if guide_currency and guide_currency != currency:
        notes.append(f"LinkedIn gives its bid and budget guidance in {guide_currency} although the account bills in "
                     f"{currency}; the figures are not converted.")

    if messages:
        notes.append(
            "In the EEA and Switzerland LinkedIn delivers message ads only to members who agreed to receive "
            "Sponsored Messaging, so fewer people can be reached there than audience_size says."
        )
    plan = None
    if daily_budget is not None and messages:
        per_send = (pricing["CPM"]["suggested_bid"] or {}).get("default")
        if per_send and guide_currency == currency:
            sends = float(daily_budget) / per_send
            plan = {
                "daily_budget": round(float(daily_budget), 2),
                "currency": currency,
                "basis": "LinkedIn's suggested price per send",
                "sends_per_day": int(sends),
                "days_until_each_member_could_get_one_message": round(audience / sends, 1) if sends and audience else None,
            }
        else:
            notes.append(f"LinkedIn prices message ads in {guide_currency or 'another currency'}, so the budget is not "
                         "turned into messages per day.")
    elif daily_budget is not None:
        budget = round(float(daily_budget), 2)
        basis = None
        if history:
            basis = {"source": f"this account's last {history['days']} days", "cpm": history["cpm"], "cpc": history["cpc"]}
        elif guide_currency == currency:
            basis = {"source": "LinkedIn's suggested bids", "cpm": pricing["CPM"]["suggested_bid"].get("default"),
                     "cpc": pricing["CPC"]["suggested_bid"].get("default")}
        if basis and basis["cpm"]:
            per_day = budget / basis["cpm"] * 1000
            plan = {
                "daily_budget": budget,
                "currency": currency,
                "basis": basis["source"],
                "impressions_per_day": int(per_day),
                "clicks_per_day": round(budget / basis["cpc"], 1) if basis["cpc"] else None,
                "days_until_each_member_could_see_one_ad": round(audience / per_day, 1) if per_day and audience else None,
            }
            if audience and per_day * 30 > audience * 4:
                insights.append(
                    f"At {budget} {currency} a day the audience would see about {round(per_day * 30 / audience, 1)} "
                    "ads each per month: the budget is large for this audience, frequency will climb."
                )
        else:
            notes.append("No spend history in this account and no guidance in its currency, so the budget is not "
                         "turned into impressions or clicks.")

    result: dict[str, Any] = {
        "ad_account_id": account,
        "currency": currency,
        "campaign_id": urn_id(campaign_id) if campaign_id else None,
        "campaign_name": campaign_name,
        "campaign_type": campaign_type,
        "targeting_summary": describe(include, excluded, names),
        "audience_size": audience,
        "bid_guidance": {"cost_per_send": pricing["CPM"]} if messages else {"cpm": pricing["CPM"], "cpc": pricing["CPC"]},
        "account_history": history,
        "insights": insights,
        "note": (
            "Audience size is LinkedIn's estimate of members matching the targeting, rounded. Suggested bids are "
            "LinkedIn's range for winning auctions with this audience; the default is its recommendation. "
            "Nothing is created or changed."
        ),
    }
    if plan:
        result["budget_plan"] = plan
    if name_note:
        notes.append(name_note)
    if notes:
        result["notes"] = notes
    return result
