"""Who saw the LinkedIn ads: demographic breakdowns with readable names.

LinkedIn reports professional demographics as pivots of adAnalytics
(MEMBER_JOB_FUNCTION, MEMBER_SENIORITY, ...). The values come back as URNs
(``urn:li:function:18``) or, for company size, as an enum
(``SIZE_51_TO_200``). Names come from LinkedIn's standardized data:

- functions and seniorities: the whole list in one call each,
- industries: the industry taxonomy (about 500 entries) in one call,
- job titles, places (geo) and companies (organizationsLookup): batches.

These are public taxonomies, not account data, so the names are cached per
process, also on a hosted server. A lookup that fails leaves the URN in
place; the report never fails for a missing name.

LinkedIn's demographics are approximate: values with fewer than three
events are dropped, at most the top 100 values per creative and day are
kept, and they arrive 24 to 48 hours late. Spend and clicks per segment
therefore add up to less than the account total, often far less; the
report says how much of the total the rows cover.
"""

from __future__ import annotations

import threading
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from adloop.linkedin_ads.client import li_get, restli_list, urn, urn_id

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

DIMENSIONS: dict[str, str] = {
    "job_function": "MEMBER_JOB_FUNCTION",
    "seniority": "MEMBER_SENIORITY",
    "industry": "MEMBER_INDUSTRY",
    "company_size": "MEMBER_COMPANY_SIZE",
    "company": "MEMBER_COMPANY",
    "job_title": "MEMBER_JOB_TITLE",
    "country": "MEMBER_COUNTRY_V2",
    "region": "MEMBER_REGION_V2",
    "county": "MEMBER_COUNTY",
}
OVERVIEW_DIMENSIONS = ("job_function", "seniority", "industry", "company_size")
# Metrics LinkedIn reports for MEMBER_* pivots (conversion value and reach
# are not available there).
_FIELDS = [
    "pivotValues",
    "impressions",
    "clicks",
    "landingPageClicks",
    "costInLocalCurrency",
    "externalWebsiteConversions",
    "oneClickLeads",
]
COMPANY_SIZES = {
    "SIZE_1": "1 employee",
    "SIZE_2_TO_10": "2-10 employees",
    "SIZE_11_TO_50": "11-50 employees",
    "SIZE_51_TO_200": "51-200 employees",
    "SIZE_201_TO_500": "201-500 employees",
    "SIZE_501_TO_1000": "501-1,000 employees",
    "SIZE_1001_TO_5000": "1,001-5,000 employees",
    "SIZE_5001_TO_10000": "5,001-10,000 employees",
    "SIZE_10001_OR_MORE": "10,001+ employees",
}
_BATCH = 50
_MAX_CACHED = 20_000

_names: dict[str, str] = {}
_loaded: set[str] = set()
_lock = threading.Lock()


def reset_name_cache() -> None:
    with _lock:
        _names.clear()
        _loaded.clear()


def _localized(entry: dict) -> str:
    name = entry.get("name")
    if isinstance(name, dict):
        localized = name.get("localized") or {}
        if isinstance(localized, dict) and localized:
            return str(localized.get("en_US") or next(iter(localized.values())))
    default = entry.get("defaultLocalizedName")
    if isinstance(default, dict) and default.get("value"):
        return str(default["value"])
    return str(entry.get("localizedName") or "")


def _remember(kind: str, entries: dict[str, str]) -> None:
    with _lock:
        if len(_names) > _MAX_CACHED:
            _names.clear()
            _loaded.clear()
        for key, value in entries.items():
            if value:
                _names[f"{kind}:{key}"] = value


def _load_list(config: AdLoopConfig, kind: str, path: str, params: dict) -> None:
    """A whole taxonomy (functions, seniorities, industries) once per process."""
    with _lock:
        if kind in _loaded:
            return
    payload = li_get(config, path, params)
    entries = {str(e.get("id")): _localized(e) for e in payload.get("elements") or [] if isinstance(e, dict)}
    _remember(kind, entries)
    with _lock:
        _loaded.add(kind)


def _load_batch(config: AdLoopConfig, kind: str, path: str, ids: list[str]) -> None:
    """Names for the ids not cached yet, in batches (titles, geo, companies)."""
    with _lock:
        missing = [i for i in dict.fromkeys(ids) if i.isdigit() and f"{kind}:{i}" not in _names]
    for start in range(0, len(missing), _BATCH):
        chunk = missing[start:start + _BATCH]
        payload = li_get(config, path, {"ids": restli_list(chunk, encode=False)})
        results = payload.get("results") or {}
        _remember(kind, {str(k): _localized(v) for k, v in results.items() if isinstance(v, dict)})


def resolve_names(config: AdLoopConfig, dimension: str, values: list[str]) -> tuple[dict[str, str], str | None]:
    """Readable names for pivot values, and a note when a lookup failed."""
    if dimension == "company_size":
        return {v: COMPANY_SIZES.get(v, v) for v in values}, None
    kind, loader = {
        "job_function": ("function", lambda ids: _load_list(config, "function", "functions", {"start": 0, "count": 100})),
        "seniority": ("seniority", lambda ids: _load_list(config, "seniority", "seniorities", {"start": 0, "count": 100})),
        "industry": ("industry", lambda ids: _load_list(
            config, "industry", "industryTaxonomyVersions/DEFAULT/industries", {"start": 0, "count": 1000})),
        "job_title": ("title", lambda ids: _load_batch(config, "title", "titles", ids)),
        "country": ("geo", lambda ids: _load_batch(config, "geo", "geo", ids)),
        "region": ("geo", lambda ids: _load_batch(config, "geo", "geo", ids)),
        "county": ("geo", lambda ids: _load_batch(config, "geo", "geo", ids)),
        "company": ("organization", lambda ids: _load_batch(config, "organization", "organizationsLookup", ids)),
    }[dimension]
    note = None
    try:
        loader([urn_id(v) for v in values])
    except Exception as exc:  # noqa: BLE001: names are a convenience, the figures still count
        note = f"Some {dimension.replace('_', ' ')} names could not be looked up ({str(exc)[:120]}); their LinkedIn ids are shown instead."
    with _lock:
        return {v: _names.get(f"{kind}:{urn_id(v)}", "") for v in values}, note


def _window(date_range_start: str, date_range_end: str) -> tuple[date, date, list[str]]:
    from adloop.linkedin_ads.read import _parse_date

    notes: list[str] = []
    today = datetime.now(timezone.utc).date()
    # Demographics arrive 24 to 48 hours late: default to the day before yesterday.
    end = _parse_date(date_range_end, default=today - timedelta(days=2))
    start = _parse_date(date_range_start, default=end - timedelta(days=29))
    if start > end:
        raise ValueError("date_range_start must not be after date_range_end.")
    if end > today:
        raise ValueError("date_range_end cannot be in the future.")
    if end > today - timedelta(days=2):
        notes.append("Demographics arrive 24 to 48 hours late, so the last two days are incomplete.")
    if start < today - timedelta(days=730):
        notes.append("LinkedIn keeps demographics for two years; days before that are empty.")
    return start, end, notes


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _breakdown(
    config: AdLoopConfig, *, account: str, dimension: str, start: date, end: date, campaign_id: str,
) -> list[dict]:
    from adloop.linkedin_ads.read import _restli_date

    params: dict[str, Any] = {
        "q": "analytics",
        "pivot": DIMENSIONS[dimension],
        "timeGranularity": "ALL",
        "dateRange": f"(start:{_restli_date(start)},end:{_restli_date(end)})",
        "fields": ",".join(_FIELDS),
    }
    if campaign_id:
        params["campaigns"] = restli_list([urn("sponsoredCampaign", urn_id(campaign_id))])
    else:
        params["accounts"] = restli_list([urn("sponsoredAccount", account)])
    payload = li_get(config, "adAnalytics", params)
    return [e for e in payload.get("elements") or [] if isinstance(e, dict)]


def _rows(elements: list[dict], names: dict[str, str]) -> list[dict]:
    rows = []
    for e in elements:
        value = str(next(iter(e.get("pivotValues") or []), ""))
        spend = round(_num(e.get("costInLocalCurrency")), 2)
        clicks = int(_num(e.get("clicks")))
        impressions = int(_num(e.get("impressions")))
        rows.append({
            "value": value,
            "name": names.get(value) or value,
            "impressions": impressions,
            "clicks": clicks,
            "landing_page_clicks": int(_num(e.get("landingPageClicks"))),
            "spend": spend,
            "conversions": round(_num(e.get("externalWebsiteConversions")), 2),
            "leads": int(_num(e.get("oneClickLeads"))),
            "ctr": round(clicks / impressions, 4) if impressions else None,
        })
    rows.sort(key=lambda r: (r["impressions"], r["clicks"]), reverse=True)
    total = sum(r["impressions"] for r in rows)
    for r in rows:
        r["share_of_impressions"] = round(r["impressions"] / total, 4) if total else None
    return rows


def get_linkedin_demographics(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    dimension: str = "overview",
    date_range_start: str = "",
    date_range_end: str = "",
    campaign_id: str = "",
    limit: int = 25,
) -> dict:
    from adloop.linkedin_ads.read import account_meta, analytics

    dimension = (dimension or "overview").strip().lower()
    if dimension != "overview" and dimension not in DIMENSIONS:
        raise ValueError(f"dimension must be 'overview' or one of {sorted(DIMENSIONS)}, got {dimension!r}.")
    limit = max(1, min(int(limit or 25), 100))
    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    currency = meta["currency"]
    start, end, notes = _window(date_range_start, date_range_end)
    campaign_id = campaign_id.strip()

    totals_rows = analytics(config, account=account, pivot="CAMPAIGN" if campaign_id else "ACCOUNT",
                            start=start, end=end, campaign_id=campaign_id)
    totals = {
        "impressions": int(sum(_num(e.get("impressions")) for e in totals_rows)),
        "clicks": int(sum(_num(e.get("clicks")) for e in totals_rows)),
        "spend": round(sum(_num(e.get("costInLocalCurrency")) for e in totals_rows), 2),
        "currency": currency,
    }

    dimensions = list(OVERVIEW_DIMENSIONS) if dimension == "overview" else [dimension]
    per_limit = 5 if dimension == "overview" else limit
    breakdowns: dict[str, Any] = {}
    insights: list[str] = []
    partial: list[str] = []
    for dim in dimensions:
        elements = _breakdown(config, account=account, dimension=dim, start=start, end=end, campaign_id=campaign_id)
        values = [str(next(iter(e.get("pivotValues") or []), "")) for e in elements]
        # Names only for the rows that will be shown.
        ranked = sorted(elements, key=lambda e: _num(e.get("impressions")), reverse=True)[:per_limit]
        names, note = resolve_names(config, dim, [str(next(iter(e.get("pivotValues") or []), "")) for e in ranked])
        if note:
            notes.append(note)
        rows = _rows(elements, names)
        shown = rows[:per_limit]
        covered_spend = round(sum(r["spend"] for r in rows), 2)
        covered_clicks = sum(r["clicks"] for r in rows)
        breakdowns[dim] = {
            "rows": shown,
            "total_values": len(values),
            "covered": {
                "impressions": sum(r["impressions"] for r in rows),
                "clicks": covered_clicks,
                "spend": covered_spend,
            },
        }
        if shown and totals["impressions"]:
            top = shown[0]
            insights.append(
                f"{dim.replace('_', ' ').capitalize()}: {top['name']} saw the most impressions "
                f"({round((top['share_of_impressions'] or 0) * 100)}% of the {dim.replace('_', ' ')} rows)."
            )
        clicked = [r for r in rows if r["clicks"] or r["landing_page_clicks"]]
        if clicked and dimension != "overview":
            insights.append(
                f"Clicks came from {len(clicked)} of {len(rows)} {dim.replace('_', ' ')} values: "
                + ", ".join(f"{r['name']} ({r['clicks'] or r['landing_page_clicks']})" for r in clicked[:5]) + "."
            )
        if totals["spend"] > 0 and covered_spend < totals["spend"] * 0.8:
            partial.append(f"{dim.replace('_', ' ')} {covered_spend} {currency} and {covered_clicks} clicks")

    if partial:
        insights.append(
            f"Of {totals['spend']} {currency} spent and {totals['clicks']} clicks, LinkedIn attributes only part "
            "to demographics (" + "; ".join(partial) + "). Compare segments on impressions and their share, "
            "not on spend or clicks per segment."
        )
    if not totals["impressions"]:
        insights.append("No impressions in this window, so there is no audience to break down.")

    return {
        "ad_account_id": account,
        "campaign_id": campaign_id or None,
        "dimension": dimension,
        "date_range": {"start": start.isoformat(), "end": end.isoformat(), "time_zone": "UTC"},
        "totals": totals,
        "breakdowns": breakdowns,
        "insights": insights,
        "notes": notes,
        "note": (
            "LinkedIn's demographics are approximate: values with fewer than 3 events are left out and "
            "at most the top 100 values per ad and day are kept. A member can count in several values "
            "(several industries or job functions), so impressions across rows can add up to more than "
            "the total, and spend and clicks to less. share_of_impressions is relative to the rows LinkedIn returned."
        ),
    }
