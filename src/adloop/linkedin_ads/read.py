"""LinkedIn Ads reads: accounts, campaign groups, campaigns, creatives, analytics.

Hierarchy: ad account → campaign group → campaign (budget, bid, targeting)
→ creative (an ad; Sponsored Content points at a post). Money comes back
as ``{"amount": "50.00", "currencyCode": "EUR"}`` and is returned as a
number in the account currency.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from adloop.linkedin_ads.client import li_get, paged, restli_list, search_values, urn, urn_id

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

_ARCHIVED = {"ARCHIVED", "CANCELED", "CANCELLED", "PENDING_DELETION", "REMOVED", "COMPLETED"}
_GROUP_STATUSES = ["ACTIVE", "PAUSED", "DRAFT"]
_CAMPAIGN_STATUSES = ["ACTIVE", "PAUSED", "DRAFT"]
_ALL_GROUP_STATUSES = _GROUP_STATUSES + ["ARCHIVED", "CANCELED"]
_ALL_CAMPAIGN_STATUSES = _CAMPAIGN_STATUSES + ["ARCHIVED", "COMPLETED", "CANCELED"]

_LEVELS = {
    "account": "ACCOUNT",
    "campaign_group": "CAMPAIGN_GROUP",
    "campaign": "CAMPAIGN",
    "creative": "CREATIVE",
}
# breakdown → the second pivot LinkedIn reports it by.
_BREAKDOWNS = {
    "date": None,
    "device": "IMPRESSION_DEVICE_TYPE",
    "placement": "PLACEMENT_NAME",
    "carousel_card": "CARD_INDEX",
}
_METRIC_FIELDS = [
    "impressions",
    "clicks",
    "costInLocalCurrency",
    "landingPageClicks",
    "externalWebsiteConversions",
    "conversionValueInLocalCurrency",
    "oneClickLeads",
    "videoViews",
    "totalEngagements",
    "approximateMemberReach",
    "averageDwellTime",
    "videoCompletions",
    "documentCompletions",
    "oneClickLeadFormOpens",
    "sends",
    "opens",
]
# LinkedIn answers approximateMemberReach only for windows of up to 92 days,
# for whole-window or daily rows of a single pivot; otherwise it leaves the
# field out without an error.
REACH_MAX_DAYS = 92
_DEVICES = {
    "MOBILE_APP": "LinkedIn mobile app",
    "MOBILE_WEB": "Mobile browser",
    "DESKTOP_WEB": "Desktop browser",
    "TABLET_APP": "LinkedIn tablet app",
    "TABLET_WEB": "Tablet browser",
    "CONNECTED_TV": "Connected TV",
}
_ON_LINKEDIN = {"LINKEDIN", "ON_SITE"}
_HIGH_FREQUENCY = 5
_MAX_CREATIVE_COPY = 25


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def resolve_account(config: AdLoopConfig, ad_account_id: str = "") -> str:
    account = urn_id(str(ad_account_id or config.linkedin_ads.ad_account_id or "").strip())
    if not account:
        from adloop.runtime import default_setting_hint

        raise ValueError(
            "ad_account_id is required: pass it (see list_linkedin_ad_accounts) or "
            + default_setting_hint("linkedin_ads.ad_account_id", "Settings → LinkedIn Ads")
            + "."
        )
    if not account.isdigit():
        raise ValueError(f"ad_account_id must be a LinkedIn ad account number, got {ad_account_id!r}.")
    return account


def _check_choice(name: str, value: Any, allowed) -> None:
    if value not in allowed:
        raise ValueError(f"{name} must be one of {sorted(allowed)}, got {value!r}.")


def _money(value: Any) -> float | None:
    if isinstance(value, dict):
        value = value.get("amount")
    if value in (None, ""):
        return None
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _ms_date(value: Any) -> str | None:
    """Epoch milliseconds → YYYY-MM-DD (UTC)."""
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _schedule(run: Any) -> dict:
    run = run if isinstance(run, dict) else {}
    return {"start": _ms_date(run.get("start")), "end": _ms_date(run.get("end"))}


def _parse_date(value: str, *, default: date) -> date:
    if not value:
        return default
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"Invalid date '{value}': use YYYY-MM-DD (e.g. 2026-10-01).") from exc


def report_window(date_range_start: str, date_range_end: str) -> tuple[date, date]:
    """Days as LinkedIn reports them (UTC); default the 30 days ending yesterday."""
    today = datetime.now(timezone.utc).date()
    end = _parse_date(date_range_end, default=today - timedelta(days=1))
    start = _parse_date(date_range_start, default=end - timedelta(days=29))
    if start > end:
        raise ValueError("date_range_start must not be after date_range_end.")
    if end > today:
        raise ValueError("date_range_end cannot be in the future.")
    return start, end


def _restli_date(d: date) -> str:
    return f"(year:{d.year},month:{d.month},day:{d.day})"


def _row_date(value: Any) -> str | None:
    start = (value or {}).get("start") if isinstance(value, dict) else None
    if not isinstance(start, dict) or not start.get("year"):
        return None
    return f"{int(start['year']):04d}-{int(start['month']):02d}-{int(start['day']):02d}"


def _serving(entity: dict) -> list[str]:
    return [str(s) for s in entity.get("servingStatuses") or []]


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


def _account_row(a: dict, role: str | None = None) -> dict:
    return {
        "ad_account_id": str(a.get("id") or urn_id(a.get("$URN") or "")),
        "name": a.get("name"),
        "currency": a.get("currency"),
        "status": a.get("status"),
        "type": a.get("type"),
        "test": bool(a.get("test")),
        "owner": a.get("reference"),
        "serving_statuses": _serving(a),
        **({"role": role} if role else {}),
    }


def account_meta(config: AdLoopConfig, ad_account_id: str = "") -> dict:
    """Name, currency, status and type of one ad account."""
    account = resolve_account(config, ad_account_id)
    return _account_row(li_get(config, f"adAccounts/{account}"))


def list_linkedin_ad_accounts(config: AdLoopConfig) -> dict:
    """Every ad account the signed-in member has a role on."""
    roles: dict[str, str] = {}
    start = 0
    for _ in range(20):
        payload = li_get(config, "adAccountUsers", {"q": "authenticatedUser", "start": start, "count": 100})
        batch = [e for e in payload.get("elements") or [] if isinstance(e, dict)]
        for e in batch:
            roles[urn_id(e.get("account"))] = str(e.get("role") or "")
        if len(batch) < 100:
            break
        start += 100
    # The search finder without criteria returns every account the member can
    # reach; the batch GET (ids=List(...)) answers 404 on the versioned API.
    accounts = [_account_row(a, roles.get(str(a.get("id")))) for a in
                paged(config, "adAccounts", {"q": "search"}, page_size=100)]
    accounts.sort(key=lambda a: (a.get("status") != "ACTIVE", str(a.get("name") or "")))
    return {
        "accounts": accounts,
        "total": len(accounts),
        "note": (
            "Pass ad_account_id to the other LinkedIn tools, or set linkedin_ads.ad_account_id in the "
            "config. Role VIEWER can read but not change campaigns."
        ),
    }


# ---------------------------------------------------------------------------
# Structure
# ---------------------------------------------------------------------------


def _groups(config: AdLoopConfig, account: str, statuses: list[str]) -> list[dict]:
    return paged(config, f"adAccounts/{account}/adCampaignGroups",
                 {"q": "search", "search": "(" + search_values("status", statuses) + ")"}, page_size=500)


def _campaigns(config: AdLoopConfig, account: str, statuses: list[str], group_id: str = "") -> list[dict]:
    criteria = [search_values("status", statuses)]
    if group_id:
        criteria.append(search_values("campaignGroup", [urn("sponsoredCampaignGroup", group_id)], encode=True))
    return paged(config, f"adAccounts/{account}/adCampaigns",
                 {"q": "search", "search": "(" + ",".join(criteria) + ")"}, page_size=500)


def get_linkedin_campaign_groups(
    config: AdLoopConfig, *, ad_account_id: str = "", include_archived: bool = False
) -> dict:
    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    statuses = _ALL_GROUP_STATUSES if include_archived else _GROUP_STATUSES
    rows = []
    for g in _groups(config, account, statuses):
        rows.append({
            "campaign_group_id": str(g.get("id")),
            "name": g.get("name"),
            "status": g.get("status"),
            "objective": g.get("objectiveType"),
            "total_budget": _money(g.get("totalBudget")),
            "daily_budget": _money(g.get("dailyBudget")),
            "schedule": _schedule(g.get("runSchedule")),
            "serving_statuses": _serving(g),
            "test": bool(g.get("test")),
        })
    insights = []
    stuck = [r for r in rows if r["status"] == "ACTIVE" and r["serving_statuses"]
             and "RUNNABLE" not in r["serving_statuses"]]
    if stuck:
        insights.append(
            f"{len(stuck)} active campaign group(s) cannot serve: "
            + ", ".join(f"{r['name']} ({', '.join(r['serving_statuses'])})" for r in stuck[:5]) + "."
        )
    return {"ad_account_id": account, "currency": meta["currency"], "campaign_groups": rows,
            "total": len(rows), "insights": insights}


def _campaign_row(c: dict, group_names: dict[str, str], *, include_targeting: bool) -> dict:
    group_id = urn_id(c.get("campaignGroup"))
    row = {
        "campaign_id": str(c.get("id")),
        "name": c.get("name"),
        "status": c.get("status"),
        "campaign_group_id": group_id,
        "campaign_group_name": group_names.get(group_id),
        "type": c.get("type"),
        "objective": c.get("objectiveType"),
        "cost_type": c.get("costType"),
        "daily_budget": _money(c.get("dailyBudget")),
        "total_budget": _money(c.get("totalBudget")),
        "bid": _money(c.get("unitCost")),
        "schedule": _schedule(c.get("runSchedule")),
        "locale": "{}_{}".format((c.get("locale") or {}).get("language", ""), (c.get("locale") or {}).get("country", ""))
        if c.get("locale") else None,
        "audience_expansion": c.get("audienceExpansionEnabled"),
        "linkedin_audience_network": c.get("offsiteDeliveryEnabled"),
        "creative_selection": c.get("creativeSelection"),
        "serving_statuses": _serving(c),
        "test": bool(c.get("test")),
    }
    if include_targeting:
        row["targeting"] = c.get("targetingCriteria")
    return row


def get_linkedin_campaigns(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    campaign_group_id: str = "",
    include_archived: bool = False,
    include_targeting: bool = False,
) -> dict:
    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    group_names = {str(g.get("id")): g.get("name") for g in _groups(config, account, _ALL_GROUP_STATUSES)}
    statuses = _ALL_CAMPAIGN_STATUSES if include_archived else _CAMPAIGN_STATUSES
    campaigns = _campaigns(config, account, statuses, urn_id(campaign_group_id) if campaign_group_id else "")
    rows = [_campaign_row(c, group_names, include_targeting=include_targeting) for c in campaigns]

    insights = []
    stuck = [r for r in rows if r["status"] == "ACTIVE" and r["serving_statuses"]
             and "RUNNABLE" not in r["serving_statuses"]]
    if stuck:
        insights.append(
            f"{len(stuck)} active campaign(s) cannot serve: "
            + ", ".join(f"{r['name']} ({', '.join(r['serving_statuses'])})" for r in stuck[:5]) + "."
        )
    network = [r for r in rows if r["status"] == "ACTIVE" and r["linkedin_audience_network"]]
    if network:
        insights.append(
            f"{len(network)} active campaign(s) also serve on the LinkedIn Audience Network (partner apps "
            "and sites outside LinkedIn): " + ", ".join(str(r["name"]) for r in network[:5]) + "."
        )
    expansion = [r for r in rows if r["status"] == "ACTIVE" and r["audience_expansion"]]
    if expansion:
        insights.append(
            f"{len(expansion)} active campaign(s) have audience expansion on, so LinkedIn also reaches "
            "people similar to the targeted audience: " + ", ".join(str(r["name"]) for r in expansion[:5]) + "."
        )
    return {
        "ad_account_id": account,
        "currency": meta["currency"],
        "campaigns": rows,
        "total": len(rows),
        "insights": insights,
        "note": "Budgets and bids are in the account currency; schedule dates are UTC.",
    }


def _creative_copy(config: AdLoopConfig, account: str, creative_id: str) -> dict:
    payload = li_get(
        config,
        f"adAccounts/{account}/creatives/{urn('sponsoredCreative', creative_id).replace(':', '%3A')}",
        {"fields": "id,metadata"},
    )
    meta = payload.get("metadata") or {}
    return {
        "format": meta.get("adFormat"),
        "headline": meta.get("adHeadline"),
        "introduction_text": meta.get("adIntroductionText"),
        "landing_page": meta.get("landingPage"),
        "asset_url": meta.get("assetURL"),
    }


def _content_reference(content: Any) -> str | None:
    """The post (or InMail) a creative promotes.

    Older versions put it at ``content.reference``; since 202610 it sits one
    level down, e.g. ``content.standardUpdateAd.reference`` or ``content.videoAd.reference``.
    """
    if not isinstance(content, dict):
        return None
    if content.get("reference"):
        return str(content["reference"])
    for inner in content.values():
        if isinstance(inner, dict) and inner.get("reference"):
            return str(inner["reference"])
    return None


def get_linkedin_creatives(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    campaign_id: str = "",
    include_copy: bool = False,
    include_archived: bool = False,
) -> dict:
    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    campaigns = _campaigns(config, account, _ALL_CAMPAIGN_STATUSES)
    campaign_names = {str(c.get("id")): c.get("name") for c in campaigns}
    campaign_status = {str(c.get("id")): c.get("status") for c in campaigns}
    params: dict[str, Any] = {"q": "criteria"}
    if campaign_id:
        params["campaigns"] = restli_list([urn("sponsoredCampaign", urn_id(campaign_id))])
    statuses = ["ACTIVE", "PAUSED", "DRAFT"] + (["ARCHIVED", "CANCELED"] if include_archived else [])
    params["intendedStatuses"] = restli_list(statuses, encode=False)
    creatives = paged(config, f"adAccounts/{account}/creatives", params, page_size=100, finder=True)

    rows = []
    for c in creatives:
        cid = urn_id(c.get("id"))
        camp = urn_id(c.get("campaign"))
        reference = _content_reference(c.get("content"))
        rows.append({
            "creative_id": cid,
            "name": c.get("name"),
            "campaign_id": camp,
            "campaign_name": campaign_names.get(camp),
            "campaign_status": campaign_status.get(camp),
            "status": c.get("intendedStatus"),
            "is_serving": c.get("isServing"),
            "review_status": (c.get("review") or {}).get("status"),
            "rejection_reasons": (c.get("review") or {}).get("rejectionReasons"),
            "serving_hold_reasons": c.get("servingHoldReasons"),
            "content_reference": reference,
        })
    copy_note = None
    if include_copy:
        for row in rows[:_MAX_CREATIVE_COPY]:
            try:
                row["copy"] = _creative_copy(config, account, row["creative_id"])
            except Exception as exc:  # noqa: BLE001: one unreadable creative should not hide the rest
                row["copy_error"] = str(exc)[:200]
        if len(rows) > _MAX_CREATIVE_COPY:
            copy_note = (f"Copy was read for the first {_MAX_CREATIVE_COPY} creatives; pass campaign_id "
                         "to read the rest.")

    insights = []
    rejected = [r for r in rows if r["review_status"] == "REJECTED"]
    if rejected:
        insights.append(f"{len(rejected)} creative(s) were rejected in review: "
                        + ", ".join(r["name"] or r["creative_id"] for r in rejected[:5]) + ".")
    held = [r for r in rows if r["status"] == "ACTIVE" and r["serving_hold_reasons"]]
    if held:
        insights.append(f"{len(held)} active creative(s) are held from serving: "
                        + ", ".join(f"{r['name'] or r['creative_id']} ({', '.join(map(str, r['serving_hold_reasons']))})"
                                    for r in held[:5]) + ".")
    result: dict[str, Any] = {"ad_account_id": account, "creatives": rows, "total": len(rows), "insights": insights}
    if copy_note:
        result["note"] = copy_note
    return result


# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------


def _optional_metrics(e: dict, impressions: int, leads: int) -> dict:
    """Format-specific figures, only where the format ran (video, document, lead form, message ads)."""
    out: dict[str, Any] = {}
    reach = e.get("approximateMemberReach")
    if reach not in (None, ""):
        reach = int(reach)
        out["reach"] = reach
        out["frequency"] = round(impressions / reach, 2) if reach else None
    dwell = e.get("averageDwellTime")
    if dwell not in (None, "", 0):
        out["avg_dwell_time_seconds"] = round(float(dwell), 1)
    views = int(e.get("videoViews") or 0)
    completions = int(e.get("videoCompletions") or 0)
    if completions:
        out["video_completions"] = completions
        out["video_completion_rate"] = round(completions / views, 4) if views else None
    if e.get("documentCompletions"):
        out["document_completions"] = int(e["documentCompletions"])
    opens = int(e.get("oneClickLeadFormOpens") or 0)
    if opens:
        out["lead_form_opens"] = opens
        out["lead_form_completion_rate"] = round(leads / opens, 4)
    sends = int(e.get("sends") or 0)
    if sends:
        out["message_sends"] = sends
        out["message_opens"] = int(e.get("opens") or 0)
        out["message_open_rate"] = round(out["message_opens"] / sends, 4)
    return out


def _metrics(e: dict) -> dict:
    impressions = int(e.get("impressions") or 0)
    clicks = int(e.get("clicks") or 0)
    spend = round(float(e.get("costInLocalCurrency") or 0.0), 2)
    conversions = float(e.get("externalWebsiteConversions") or 0)
    leads = int(e.get("oneClickLeads") or 0)
    value = e.get("conversionValueInLocalCurrency")
    return _optional_metrics(e, impressions, leads) | {
        "impressions": impressions,
        "clicks": clicks,
        "landing_page_clicks": int(e.get("landingPageClicks") or 0),
        "spend": spend,
        "ctr": round(clicks / impressions, 4) if impressions else None,
        "cpc": round(spend / clicks, 2) if clicks else None,
        "cpm": round(spend / impressions * 1000, 2) if impressions else None,
        "conversions": round(conversions, 2),
        "cpa": round(spend / conversions, 2) if conversions else None,
        "conversion_value": round(float(value), 2) if value not in (None, "") else None,
        "leads": leads,
        "cost_per_lead": round(spend / leads, 2) if leads else None,
        "video_views": int(e.get("videoViews") or 0),
        "engagements": int(e.get("totalEngagements") or 0),
    }


def _totals(rows: list[dict], currency: str | None) -> dict:
    spend = round(sum(r["spend"] for r in rows), 2)
    clicks = sum(r["clicks"] for r in rows)
    impressions = sum(r["impressions"] for r in rows)
    conversions = round(sum(r["conversions"] for r in rows), 2)
    leads = sum(r["leads"] for r in rows)
    return {
        "spend": spend, "impressions": impressions, "clicks": clicks,
        "conversions": conversions, "leads": leads,
        "ctr": round(clicks / impressions, 4) if impressions else None,
        "cpc": round(spend / clicks, 2) if clicks else None,
        "cpa": round(spend / conversions, 2) if conversions else None,
        "cost_per_lead": round(spend / leads, 2) if leads else None,
        "currency": currency,
    }


def analytics(
    config: AdLoopConfig,
    *,
    account: str,
    pivot: str,
    start: date,
    end: date,
    daily: bool = False,
    campaign_id: str = "",
    second_pivot: str | None = None,
) -> list[dict]:
    """Raw adAnalytics elements for one pivot (one facet: the account or a campaign).

    ``second_pivot`` splits each row once more (device, placement, carousel
    card) through the statistics finder; LinkedIn reports no reach there.
    """
    params: dict[str, Any] = {
        "timeGranularity": "DAILY" if daily else "ALL",
        "dateRange": f"(start:{_restli_date(start)},end:{_restli_date(end)})",
        "fields": ",".join(["pivotValues", "dateRange"] + _METRIC_FIELDS),
    }
    if second_pivot:
        params = {"q": "statistics", "pivots": f"List({pivot},{second_pivot})", **params}
    else:
        params = {"q": "analytics", "pivot": pivot, **params}
    if campaign_id:
        params["campaigns"] = restli_list([urn("sponsoredCampaign", urn_id(campaign_id))])
    else:
        params["accounts"] = restli_list([urn("sponsoredAccount", account)])
    payload = li_get(config, "adAnalytics", params)
    return [e for e in payload.get("elements") or [] if isinstance(e, dict)]


def _breakdown_label(breakdown: str, raw: str) -> str:
    if breakdown == "device":
        return _DEVICES.get(raw, raw.replace("_", " ").capitalize())
    if breakdown == "placement":
        return "LinkedIn" if raw in _ON_LINKEDIN else raw.replace("_", " ").title() if raw.isupper() else raw
    if breakdown == "carousel_card":
        return f"Card {int(raw) + 1}" if raw.isdigit() else raw
    return raw


def _split_insights(breakdown: str, rows: list[dict], totals: dict, currency: str | None) -> list[str]:
    """Where the money went by device or placement."""
    by: dict[str, dict] = {}
    for r in rows:
        key = r[f"{breakdown}_value"]
        agg = by.setdefault(key, {"label": r[breakdown], "spend": 0.0, "clicks": 0, "impressions": 0})
        agg["spend"] += r["spend"]
        agg["clicks"] += r["clicks"]
        agg["impressions"] += r["impressions"]
    spend = totals["spend"]

    def ctr(a: dict) -> str:
        return f"{round(a['clicks'] / a['impressions'] * 100, 2)}%" if a["impressions"] else "n/a"

    out = []
    if breakdown == "device":
        mobile = [a for k, a in by.items() if k.startswith("MOBILE") or k.startswith("TABLET")]
        mobile_spend = sum(a["spend"] for a in mobile)
        if mobile_spend >= spend * 0.7:
            out.append(
                f"{round(mobile_spend / spend * 100)}% of the spend ran on phones and tablets: check the landing "
                "page and any form on a phone before judging the conversion rate."
            )
        ranked = sorted(by.values(), key=lambda a: a["spend"], reverse=True)
        out.append("Spend by device: " + ", ".join(
            f"{a['label']} {round(a['spend'], 2)} {currency} (CTR {ctr(a)})" for a in ranked) + ".")
    else:
        off = {k: a for k, a in by.items() if k not in _ON_LINKEDIN}
        off_spend = sum(a["spend"] for a in off.values())
        if off_spend:
            on = {"clicks": sum(a["clicks"] for k, a in by.items() if k in _ON_LINKEDIN),
                  "impressions": sum(a["impressions"] for k, a in by.items() if k in _ON_LINKEDIN)}
            away = {"clicks": sum(a["clicks"] for a in off.values()),
                    "impressions": sum(a["impressions"] for a in off.values())}
            out.append(
                f"{round(off_spend, 2)} {currency} ({round(off_spend / spend * 100)}% of the spend) ran outside "
                f"LinkedIn on the Audience Network, CTR {ctr(away)} there against {ctr(on)} on LinkedIn. "
                "Clicks in partner apps are often accidental; compare conversions before keeping it on."
            )
        else:
            out.append("All spend in this window ran on LinkedIn itself; no Audience Network delivery.")
    return out


def get_linkedin_performance(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    level: str = "campaign",
    date_range_start: str = "",
    date_range_end: str = "",
    breakdown: str = "",
    campaign_id: str = "",
    compact: bool = False,
) -> dict:
    level = (level or "campaign").strip().lower()
    breakdown = (breakdown or "").strip().lower()
    _check_choice("level", level, _LEVELS)
    if breakdown:
        _check_choice("breakdown", breakdown, _BREAKDOWNS)
    if level in ("account", "campaign_group") and campaign_id.strip():
        raise ValueError("campaign_id narrows campaign and creative reports.")
    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    currency = meta["currency"]
    start, end = report_window(date_range_start, date_range_end)
    second = _BREAKDOWNS.get(breakdown) if breakdown else None
    elements = analytics(config, account=account, pivot=_LEVELS[level], start=start, end=end,
                         daily=breakdown == "date", campaign_id=campaign_id.strip(), second_pivot=second)

    names: dict[str, dict] = {}
    if level in ("campaign_group", "campaign", "creative"):
        groups = {str(g.get("id")): g for g in _groups(config, account, _ALL_GROUP_STATUSES)}
        campaigns = {str(c.get("id")): c for c in _campaigns(config, account, _ALL_CAMPAIGN_STATUSES)}
        names = {"group": groups, "campaign": campaigns}

    rows = []
    for e in elements:
        pivots = list(e.get("pivotValues") or [])
        pivot_value = pivots[0] if pivots else ""
        entity_id = urn_id(pivot_value)
        row: dict[str, Any] = {}
        if breakdown == "date":
            row["date"] = _row_date(e.get("dateRange"))
        elif second:
            raw = str(pivots[1]) if len(pivots) > 1 else ""
            row[breakdown] = _breakdown_label(breakdown, raw)
            row[f"{breakdown}_value"] = raw
        if level == "account":
            row["ad_account_id"] = entity_id or account
        elif level == "campaign_group":
            g = names["group"].get(entity_id) or {}
            row.update(campaign_group_id=entity_id, campaign_group_name=g.get("name"),
                       campaign_group_status=g.get("status"))
        elif level == "campaign":
            c = names["campaign"].get(entity_id) or {}
            row.update(campaign_id=entity_id, campaign_name=c.get("name"), campaign_status=c.get("status"),
                       objective=c.get("objectiveType"))
        else:
            row["creative_id"] = entity_id
        row.update(_metrics(e))
        row["currency"] = currency
        rows.append(row)
    if breakdown == "date":
        rows.sort(key=lambda r: (r.get("date") or "", -r["spend"]))
    else:
        rows.sort(key=lambda r: r["spend"], reverse=True)

    insights: list[str] = []
    notes: list[str] = []
    totals = _totals(rows, currency)
    days = (end - start).days + 1
    if days > REACH_MAX_DAYS:
        notes.append(f"LinkedIn reports reach and frequency only for windows of up to {REACH_MAX_DAYS} days; "
                     f"this one has {days}.")
    else:
        if level == "account" and not breakdown and rows:
            reach = rows[0].get("reach")
        else:
            whole = analytics(config, account=account, pivot="CAMPAIGN" if campaign_id.strip() else "ACCOUNT",
                              start=start, end=end, campaign_id=campaign_id.strip())
            reach = _optional_metrics(whole[0], totals["impressions"], 0).get("reach") if whole else None
        if reach:
            totals["reach"] = reach
            totals["frequency"] = round(totals["impressions"] / reach, 2)
        if second:
            notes.append("LinkedIn reports no reach per device, placement or card; totals carry the window's reach.")
        elif breakdown == "date":
            notes.append("Reach per day counts the members reached that day; days do not add up to the total reach.")
    name_key = {"campaign_group": "campaign_group_name", "campaign": "campaign_name",
                "creative": "creative_id"}.get(level)
    tracked = totals["conversions"] > 0 or totals["leads"] > 0
    zero: list[dict] = []
    if name_key and not breakdown and tracked:
        zero = [r for r in rows if r["spend"] > 0 and not r["conversions"] and not r["leads"]]
        if zero:
            insights.append(
                f"{len(zero)} {level.replace('_', ' ')}(s) spent {round(sum(r['spend'] for r in zero), 2)} "
                f"{currency} with no conversions or leads: "
                + ", ".join(str(r.get(name_key) or r.get('campaign_id') or r.get('creative_id')) for r in zero[:5]) + "."
            )
    if totals["spend"] > 0 and not tracked:
        insights.append(
            "No website conversions or lead form leads in this window. If the goal is conversions, "
            "get_linkedin_conversion_setup shows whether the Insight Tag reaches LinkedIn and the "
            "conversions are attached to the campaigns."
        )
    if level == "campaign" and not breakdown:
        stopped = [r for r in rows if r["spend"] > 0 and r.get("campaign_status") in _ARCHIVED | {"PAUSED"}]
        if stopped:
            insights.append(f"{len(stopped)} campaign(s) spent in this window but are paused or ended now.")
    if name_key and not breakdown:
        saturated = [r for r in rows if (r.get("frequency") or 0) >= _HIGH_FREQUENCY]
        if saturated:
            insights.append(
                f"{len(saturated)} {level.replace('_', ' ')}(s) showed each member the ads {_HIGH_FREQUENCY} or more "
                "times on average: " + ", ".join(f"{r.get(name_key)} ({r['frequency']})" for r in saturated[:5])
                + ". The audience may be too small for the budget, or the ads need fresh creative."
            )
    if breakdown in ("device", "placement") and totals["spend"] > 0:
        insights.extend(_split_insights(breakdown, rows, totals, currency))
    if not rows:
        insights.append("No delivery in this window.")

    result: dict[str, Any] = {
        "ad_account_id": account,
        "level": level,
        "breakdown": breakdown or None,
        "date_range": {"start": start.isoformat(), "end": end.isoformat(), "time_zone": "UTC"},
        "currency": currency,
        "totals": totals,
        "insights": insights,
        "note": (
            "Conversions are website conversions LinkedIn attributes to the ads (post-click and "
            "post-view as set per conversion); leads are lead form submissions. CTR is a fraction. "
            "Performance data is near real time; the last day can still change."
        ),
    }
    if notes:
        result["notes"] = notes
    if compact:
        result.update(compact=True, total_rows=len(rows), rows_top_spend=rows[:10],
                      zero_conversion_spenders=zero[:10])
    else:
        result.update(rows=rows, total_rows=len(rows))
    return result
