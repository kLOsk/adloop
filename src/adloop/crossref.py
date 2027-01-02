"""Cross-reference tools — combine Google Ads and GA4 data for unified insights."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig


def _default_date_range(
    start: str, end: str
) -> tuple[str, str]:
    """Return (start, end) as YYYY-MM-DD strings, defaulting to last 30 days."""
    if not start or not end:
        today = date.today()
        return (today - timedelta(days=30)).isoformat(), today.isoformat()
    return start, end


def _safe_div(numerator: float, denominator: float) -> float | None:
    """Divide or return None when denominator is zero."""
    if not denominator:
        return None
    return round(numerator / denominator, 4)


def _safe_int(val) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def _safe_float(val) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


# GA4 renamed "conversions" to "keyEvents" (March 2024). The legacy name is
# still accepted as an alias, but every report here requests the current
# one; output fields keep their "conversions" names so callers stay stable.
GA4_KEY_EVENTS_METRIC = "keyEvents"


def _key_events(row: dict) -> int | float:
    """The keyEvents value of a GA4 row as a number.

    GA4 reports key events as a float metric, so the value can arrive as
    "12" or "12.0" (or fractional); int() alone would read "12.0" as 0.
    """
    value = _safe_float(row.get(GA4_KEY_EVENTS_METRIC, 0))
    return int(value) if value.is_integer() else round(value, 2)


# ---------------------------------------------------------------------------
# Tool 1: analyze_campaign_conversions
# ---------------------------------------------------------------------------


def analyze_campaign_conversions(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    property_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    campaign_name: str = "",
) -> dict:
    """Campaign clicks -> GA4 conversions mapping.

    Combines Google Ads campaign metrics with GA4 session/conversion data to
    reveal the real cost-per-conversion (using GA4 as source of truth) and
    detect GDPR consent gaps via click-to-session ratios.
    """
    from adloop.ads.currency import format_currency, get_currency_code
    from adloop.ads.read import get_campaign_performance
    from adloop.ga4.reports import run_ga4_report

    start, end = _default_date_range(date_range_start, date_range_end)
    currency_code = get_currency_code(config, customer_id)

    ads_result = get_campaign_performance(
        config, customer_id=customer_id, date_range_start=start, date_range_end=end
    )
    if "error" in ads_result:
        return ads_result

    ga4_result = run_ga4_report(
        config,
        property_id=property_id,
        dimensions=["sessionCampaignName", "sessionSource", "sessionMedium"],
        metrics=["sessions", GA4_KEY_EVENTS_METRIC, "engagedSessions", "totalUsers"],
        date_range_start=start,
        date_range_end=end,
        limit=1000,
    )
    if "error" in ga4_result:
        return ga4_result
    rows_read = len(ga4_result.get("rows", []))
    rows_total = ga4_result.get("total_row_count") or 0
    truncated = rows_total > rows_read

    # Index GA4 rows by (campaign, source, medium)
    paid_by_campaign: dict[str, dict] = {}
    non_paid: dict[tuple[str, str], dict] = {}

    for row in ga4_result.get("rows", []):
        # Google is replacing the "(not set)" label with an empty value (early 2027).
        campaign = row.get("sessionCampaignName") or "(not set)"
        source = row.get("sessionSource", "")
        medium = row.get("sessionMedium", "")
        sessions = _safe_int(row.get("sessions", 0))
        conversions = _key_events(row)
        engaged = _safe_int(row.get("engagedSessions", 0))

        is_paid = source == "google" and medium == "cpc"

        if is_paid:
            bucket = paid_by_campaign.setdefault(campaign, {
                "sessions": 0, "conversions": 0, "engaged": 0,
            })
            bucket["sessions"] += sessions
            bucket["conversions"] += conversions
            bucket["engaged"] += engaged
        else:
            key = (source, medium)
            bucket = non_paid.setdefault(key, {"sessions": 0, "conversions": 0})
            bucket["sessions"] += sessions
            bucket["conversions"] += conversions

    campaigns = []
    insights = []

    for camp in ads_result.get("campaigns", []):
        name = camp.get("campaign.name", "")
        if campaign_name and campaign_name.lower() not in name.lower():
            continue

        ads_clicks = _safe_int(camp.get("metrics.clicks", 0))
        ads_cost = _safe_float(camp.get("metrics.cost", 0))
        ads_conversions = _safe_float(camp.get("metrics.conversions", 0))

        ga4 = paid_by_campaign.get(name)
        # A campaign in the index had its row read, so its paid totals are exact.
        # Absent from a cut report, they are unknown — not 0 — so no "zero
        # conversions" warning may fire for it.
        paid_unknown = truncated and ga4 is None
        if ga4 is None:
            ga4 = {"sessions": 0, "conversions": 0, "engaged": 0}
        ga4_sessions = ga4["sessions"]
        ga4_conversions = ga4["conversions"]

        ratio = _safe_div(ads_clicks, ga4_sessions)
        conv_rate = _safe_div(ga4_conversions, ga4_sessions)
        cost_per_conv = _safe_div(ads_cost, ga4_conversions)

        entry = {
            "campaign_name": name,
            "campaign_status": camp.get("campaign.status", ""),
            "ads_clicks": ads_clicks,
            "ads_cost": ads_cost,
            "ads_conversions": ads_conversions,
            "ga4_paid_sessions": ga4_sessions,
            "ga4_paid_conversions": ga4_conversions,
            "click_to_session_ratio": ratio,
            "ga4_conversion_rate": conv_rate,
            "cost_per_ga4_conversion": cost_per_conv,
        }
        campaigns.append(entry)

        if ratio is not None and ratio > 2.0 and ads_clicks > 5:
            lost_pct = round((1 - 1 / ratio) * 100)
            insights.append(
                f"GDPR: click-to-session ratio is {ratio:.1f}:1 for '{name}' "
                f"— ~{lost_pct}% of clicks not tracked in GA4 (likely consent rejection)"
            )

        if ads_cost > 0 and ga4_conversions == 0 and ads_conversions == 0 and not paid_unknown:
            insights.append(
                f"Zero conversions for '{name}' despite {format_currency(ads_cost, currency_code)} spend "
                f"— check conversion tracking setup in both Google Ads and GA4"
            )

        if ads_conversions > 0 and ga4_conversions == 0 and not paid_unknown:
            insights.append(
                f"Ads reports {ads_conversions} conversions for '{name}' but GA4 shows 0 "
                f"from paid traffic — possible attribution model mismatch"
            )

    non_paid_channels = []
    for (source, medium), data in sorted(non_paid.items(), key=lambda x: -x[1]["sessions"]):
        s = data["sessions"]
        c = data["conversions"]
        non_paid_channels.append({
            "source": source,
            "medium": medium,
            "sessions": s,
            "conversions": c,
            "conversion_rate": _safe_div(c, s),
        })

    result = {
        "campaigns": campaigns,
        "non_paid_channels": non_paid_channels,
        "insights": insights,
        "date_range": {"start": start, "end": end},
    }
    if truncated:
        result.update(truncated=True, truncated_note=(
            f"GA4 has {rows_total:,} campaign / source / medium rows and {rows_read:,} were read, so a campaign "
            "whose row was not read shows 0 paid sessions and conversions, and non_paid_channels can be too low. "
            "A campaign with spend and 0 GA4 conversions is not flagged when its rows may be among those left "
            "out. A shorter date range can give fewer rows."
        ))
    return result


# ---------------------------------------------------------------------------
# Tool 2: landing_page_analysis
# ---------------------------------------------------------------------------


def _join_path(path: str) -> str:
    """One spelling per page: no query string, no trailing slash.

    The Data API describes landingPage as a path, but Analytics Help says "page
    path and query string", and a click ID there would split a page into many rows.
    """
    return path.split("?", 1)[0].rstrip("/") or "/"


def _keyword_pages(
    config: AdLoopConfig, customer_id: str, start: str, end: str
) -> tuple[dict[str, list[dict]], dict[str, tuple[int, float]]]:
    """Clicks that went to the landing page of a keyword instead of the ad's.

    Returns the keywords per page path, and per ad ID the clicks and cost to
    take off the ad's own page. Two reads: which clicked keywords have a page
    of their own, then which ads those clicks came through.
    """
    from adloop.ads.gaql import execute_query
    from adloop.ads.keyword_urls import first_url

    dates = f"segments.date BETWEEN '{start}' AND '{end}' AND metrics.clicks > 0"
    pages: dict[str, dict] = {}
    for row in execute_query(config, customer_id, (
        "SELECT ad_group_criterion.resource_name, ad_group_criterion.keyword.text, "
        "ad_group_criterion.keyword.match_type, ad_group_criterion.final_urls, ad_group.name, "
        f"campaign.name, metrics.clicks, metrics.cost_micros FROM keyword_view WHERE {dates}"
    )):
        if url := first_url(row.get("ad_group_criterion.final_urls")):
            pages[row.get("ad_group_criterion.resource_name") or ""] = {"url": url, "row": row}
    if not pages:
        return {}, {}

    by_path: dict[str, list[dict]] = {}
    for page in pages.values():
        row = page["row"]
        by_path.setdefault(_join_path(urlparse(page["url"]).path), []).append({
            "keyword": row.get("ad_group_criterion.keyword.text") or "",
            "match_type": row.get("ad_group_criterion.keyword.match_type") or "",
            "campaign": row.get("campaign.name") or "",
            "ad_group": row.get("ad_group.name") or "",
            "clicks": _safe_int(row.get("metrics.clicks", 0)),
            "cost": round(_safe_int(row.get("metrics.cost_micros", 0)) / 1_000_000, 2),
        })
    moved: dict[str, tuple[int, float]] = {}
    for row in execute_query(config, customer_id, (
        "SELECT ad_group_ad.ad.id, segments.keyword.ad_group_criterion, metrics.clicks, "
        f"metrics.cost_micros FROM ad_group_ad WHERE {dates}"
    )):
        if row.get("segments.keyword.ad_group_criterion") in pages:
            ad_id = str(row.get("ad_group_ad.ad.id") or "")
            clicks, cost = moved.get(ad_id, (0, 0.0))
            moved[ad_id] = (
                clicks + _safe_int(row.get("metrics.clicks", 0)),
                cost + _safe_int(row.get("metrics.cost_micros", 0)) / 1_000_000,
            )
    return by_path, moved


def landing_page_analysis(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    property_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
) -> dict:
    """Analyze landing page performance by combining ad final URLs with GA4 landing pages.

    Shows which landing pages receive ad traffic, their conversion rates, bounce
    rates, and identifies pages that get clicks but don't convert. GA4 sessions
    and conversions belong to the page the session landed on, wherever in the
    session the conversion happened.
    """
    from adloop.ads.read import get_ad_performance
    from adloop.ga4.reports import run_ga4_report

    start, end = _default_date_range(date_range_start, date_range_end)

    ads_result = get_ad_performance(
        config, customer_id=customer_id, date_range_start=start, date_range_end=end
    )
    if "error" in ads_result:
        return ads_result

    ga4_result = run_ga4_report(
        config,
        property_id=property_id,
        # Session-scoped. pagePath would put a key event on the page where it
        # fired (/thank-you), not on the page the ad click landed on.
        dimensions=["landingPage", "sessionSource", "sessionMedium"],
        metrics=["sessions", GA4_KEY_EVENTS_METRIC, "engagedSessions"],
        date_range_start=start,
        date_range_end=end,
        limit=1000,
        # Without this, unpaid rows use up the limit and paid ones are cut.
        # Same letter case as the check below, which would drop other spellings.
        dimension_filter=[
            {"field": "sessionSource", "value": "google", "case_sensitive": True},
            {"field": "sessionMedium", "value": "cpc", "case_sensitive": True},
        ],
    )
    if "error" in ga4_result:
        return ga4_result
    rows_read = len(ga4_result.get("rows", []))
    rows_total = ga4_result.get("total_row_count") or 0
    truncated = rows_total > rows_read

    # Clicks on a keyword with a landing page of its own went there, whatever ad was shown.
    keyword_pages, moved = _keyword_pages(config, customer_id, start, end)

    # Build map: path -> list of ads pointing there
    ads_by_path: dict[str, list[dict]] = {}
    for ad in ads_result.get("ads", []):
        urls = ad.get("ad_group_ad.ad.final_urls", [])
        if isinstance(urls, str):
            urls = [urls]
        for url in urls:
            path = _join_path(urlparse(url).path)
            ad_id = str(ad.get("ad_group_ad.ad.id", ""))
            clicks_elsewhere, cost_elsewhere = moved.get(ad_id, (0, 0.0))
            ads_by_path.setdefault(path, []).append({
                "ad_id": ad_id,
                "campaign": ad.get("campaign.name", ""),
                "ad_group": ad.get("ad_group.name", ""),
                "clicks": max(0, _safe_int(ad.get("metrics.clicks", 0)) - clicks_elsewhere),
                "cost": round(max(0.0, _safe_float(ad.get("metrics.cost", 0)) - cost_elsewhere), 2),
            })

    # Build map: path -> GA4 paid metrics
    ga4_by_path: dict[str, dict] = {}
    for row in ga4_result.get("rows", []):
        source = row.get("sessionSource", "")
        medium = row.get("sessionMedium", "")
        if source != "google" or medium != "cpc":
            continue
        # "(not set)", or an empty value: the session had no page_view.
        path = _join_path(row.get("landingPage") or "(not set)")
        bucket = ga4_by_path.setdefault(path, {
            "sessions": 0, "conversions": 0, "engaged": 0,
        })
        bucket["sessions"] += _safe_int(row.get("sessions", 0))
        bucket["conversions"] += _key_events(row)
        bucket["engaged"] += _safe_int(row.get("engagedSessions", 0))

    all_paths = set(ads_by_path.keys()) | set(ga4_by_path.keys()) | set(keyword_pages)

    landing_pages = []
    orphaned = []
    insights = []

    for path in sorted(all_paths):
        ads_list = ads_by_path.get(path, [])
        ga4 = ga4_by_path.get(path, {"sessions": 0, "conversions": 0, "engaged": 0})

        keyword_list = keyword_pages.get(path, [])
        total_ad_clicks = sum(a["clicks"] for a in [*ads_list, *keyword_list])
        total_ad_cost = sum(a["cost"] for a in [*ads_list, *keyword_list])
        ga4_sessions = ga4["sessions"]
        ga4_conversions = ga4["conversions"]

        conv_rate = _safe_div(ga4_conversions, ga4_sessions)
        # GA4's bounceRate is the share of sessions that were not engaged.
        bounce = _safe_div(ga4_sessions - ga4["engaged"], ga4_sessions)
        engagement = _safe_div(ga4["engaged"], ga4_sessions)

        entry = {
            "page_path": path,
            "ads_pointing_here": ads_list if ads_list else None,
            "total_ad_clicks": total_ad_clicks,
            "total_ad_cost": round(total_ad_cost, 2),
            "ga4_paid_sessions": ga4_sessions,
            "ga4_paid_conversions": ga4_conversions,
            "conversion_rate": conv_rate,
            "bounce_rate": bounce,
            "engagement_rate": engagement,
        }
        if keyword_list:
            entry["keywords_pointing_here"] = keyword_list
        landing_pages.append(entry)

        if path == "(not set)":
            continue  # not a page, so no advice about its content

        # In a cut report, 0 sessions can also mean that the row was not read.
        if (ads_list or keyword_list) and ga4_sessions == 0 and total_ad_clicks > 0 and not truncated:
            orphaned.append(path)
            insights.append(
                f"'{path}' receives ad clicks ({total_ad_clicks}) but has 0 GA4 paid sessions "
                f"— GDPR consent may be blocking all tracking, or the page redirects"
            )

        if ga4_sessions > 10 and ga4_conversions == 0:
            insights.append(
                f"'{path}' has {ga4_sessions} paid sessions but 0 conversions "
                f"— landing page conversion problem"
            )

        if bounce is not None and bounce > 0.70 and ga4_sessions > 5:
            insights.append(
                f"'{path}' has {bounce:.0%} bounce rate from paid traffic "
                f"— ad message may not match page content"
            )

    landing_pages.sort(key=lambda p: -(p["ga4_paid_sessions"] or 0))

    result = {
        "landing_pages": landing_pages,
        "orphaned_ad_urls": orphaned,
        "insights": insights,
        "date_range": {"start": start, "end": end},
    }
    if truncated:
        result.update(truncated=True, truncated_note=(
            f"GA4 has {rows_total:,} rows of google / cpc traffic and {rows_read:,} were read, so sessions and "
            "conversions can be too low. A page with ad clicks and 0 sessions may be in a row that was not read, "
            "so no page is listed as orphaned. A shorter date range can give fewer rows."
        ))
    return result


# ---------------------------------------------------------------------------
# Tool 3: attribution_check
# ---------------------------------------------------------------------------


def attribution_check(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    property_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    conversion_events: list[str] | None = None,
) -> dict:
    """Compare Ads-reported conversions vs GA4 conversion events.

    Identifies discrepancies between the two systems and diagnoses whether
    they're caused by GDPR consent, attribution model differences, or
    misconfigured conversion actions.
    """
    from adloop.ads.currency import format_currency, get_currency_code
    from adloop.ads.read import get_campaign_performance
    from adloop.ga4.reports import run_ga4_report

    start, end = _default_date_range(date_range_start, date_range_end)
    currency_code = get_currency_code(config, customer_id)

    ads_result = get_campaign_performance(
        config, customer_id=customer_id, date_range_start=start, date_range_end=end
    )
    if "error" in ads_result:
        return ads_result

    ga4_events_result = run_ga4_report(
        config,
        property_id=property_id,
        dimensions=["eventName"],
        metrics=["eventCount"],
        date_range_start=start,
        date_range_end=end,
        limit=500,
    )
    if "error" in ga4_events_result:
        return ga4_events_result

    ga4_source_result = run_ga4_report(
        config,
        property_id=property_id,
        dimensions=["sessionSource", "sessionMedium"],
        metrics=["sessions", GA4_KEY_EVENTS_METRIC],
        date_range_start=start,
        date_range_end=end,
        limit=200,
    )
    if "error" in ga4_source_result:
        return ga4_source_result
    source_rows_read = len(ga4_source_result.get("rows", []))
    source_rows_total = ga4_source_result.get("total_row_count") or 0
    source_truncated = source_rows_total > source_rows_read

    # Ads totals
    ads_total_conversions = sum(
        _safe_float(c.get("metrics.conversions", 0))
        for c in ads_result.get("campaigns", [])
    )
    ads_total_cost = sum(
        _safe_float(c.get("metrics.cost", 0))
        for c in ads_result.get("campaigns", [])
    )
    ads_total_clicks = sum(
        _safe_int(c.get("metrics.clicks", 0))
        for c in ads_result.get("campaigns", [])
    )

    # GA4 events index
    event_index: dict[str, int] = {}
    for row in ga4_events_result.get("rows", []):
        name = row.get("eventName", "")
        count = _safe_int(row.get("eventCount", 0))
        event_index[name] = event_index.get(name, 0) + count

    # GA4 conversions by source
    ga4_paid_conversions = 0
    ga4_paid_sessions = 0
    ga4_all_conversions = 0
    ga4_paid_seen = False
    by_source = []

    for row in ga4_source_result.get("rows", []):
        source = row.get("sessionSource", "")
        medium = row.get("sessionMedium", "")
        sessions = _safe_int(row.get("sessions", 0))
        conversions = _key_events(row)

        ga4_all_conversions += conversions

        if source == "google" and medium == "cpc":
            ga4_paid_conversions += conversions
            ga4_paid_sessions += sessions
            ga4_paid_seen = True

        by_source.append({
            "source": source,
            "medium": medium,
            "sessions": sessions,
            "conversions": conversions,
        })

    by_source.sort(key=lambda x: -x["sessions"])

    # Check requested conversion events
    events_to_check = conversion_events or []
    conversion_event_details = []
    for ev in events_to_check:
        count = event_index.get(ev, 0)
        conversion_event_details.append({
            "event_name": ev,
            "total_count": count,
            "exists": count > 0,
        })

    # google / cpc is one source / medium row; cut from the report, paid
    # conversions are unknown, not 0, so the comparison below is held back.
    paid_incomplete = source_truncated and not ga4_paid_seen

    # Discrepancy
    denom = max(ads_total_conversions, ga4_paid_conversions, 1)
    discrepancy_pct = None if paid_incomplete else round(
        abs(ads_total_conversions - ga4_paid_conversions) / denom * 100, 1
    )

    # Insights
    insights = []

    if ads_total_conversions == 0 and ga4_paid_conversions == 0 and not paid_incomplete:
        if ads_total_cost > 0:
            insights.append(
                f"Zero conversions in both Google Ads and GA4 despite "
                f"{format_currency(ads_total_cost, currency_code)} ad spend — conversion tracking is likely "
                f"not configured or conversion actions are not linked to campaigns"
            )
    elif ads_total_conversions > 0 and ga4_paid_conversions == 0 and not paid_incomplete:
        insights.append(
            f"Google Ads reports {ads_total_conversions} conversions but GA4 shows 0 "
            f"from paid traffic — possible causes: GDPR consent blocking GA4, "
            f"different attribution models, or the GA4 events not marked as key events"
        )
    elif ads_total_conversions == 0 and ga4_paid_conversions > 0:
        insights.append(
            f"GA4 shows {ga4_paid_conversions} conversions from paid traffic but "
            f"Google Ads reports 0 — conversion actions may not be imported into Google Ads"
        )
    elif discrepancy_pct is not None and discrepancy_pct > 20:
        insights.append(
            f"Attribution discrepancy: Ads reports {ads_total_conversions} conversions "
            f"vs GA4 {ga4_paid_conversions} from paid ({discrepancy_pct}% difference) "
            f"— expected causes: GDPR consent gaps, attribution window differences "
            f"(Ads: 30-day click, GA4: data-driven)"
        )

    # paid_incomplete leaves ga4_paid_sessions at 0, so _safe_div returns None here.
    click_session_ratio = _safe_div(ads_total_clicks, ga4_paid_sessions)
    if click_session_ratio is not None and click_session_ratio > 2.0 and ads_total_clicks > 10:
        lost_pct = round((1 - 1 / click_session_ratio) * 100)
        insights.append(
            f"Overall click-to-session ratio is {click_session_ratio:.1f}:1 "
            f"— ~{lost_pct}% of ad clicks are not tracked in GA4 (GDPR consent)"
        )

    for ev_detail in conversion_event_details:
        if not ev_detail["exists"]:
            insights.append(
                f"Conversion event '{ev_detail['event_name']}' has zero occurrences "
                f"in GA4 for this period — the event may not be firing or is misconfigured"
            )
        elif ev_detail["total_count"] > 0 and ga4_paid_conversions == 0 and not paid_incomplete:
            insights.append(
                f"Event '{ev_detail['event_name']}' fires {ev_detail['total_count']}x "
                f"but none from paid traffic — users may convert through other channels, "
                f"or the event is not marked as a key event in GA4"
            )

    result = {
        "ads_total_conversions": ads_total_conversions,
        "ads_total_cost": ads_total_cost,
        "ads_total_clicks": ads_total_clicks,
        "ga4_paid_conversions": ga4_paid_conversions,
        "ga4_paid_sessions": ga4_paid_sessions,
        "ga4_all_conversions": ga4_all_conversions,
        "discrepancy_pct": discrepancy_pct,
        "conversion_events": conversion_event_details if conversion_event_details else None,
        "all_ga4_events": [
            {"event_name": k, "count": v}
            for k, v in sorted(event_index.items(), key=lambda x: -x[1])
        ],
        "by_source": by_source,
        "insights": insights,
        "date_range": {"start": start, "end": end},
    }
    if source_truncated:
        result.update(truncated=True, truncated_note=(
            f"GA4 has {source_rows_total:,} source / medium rows and {source_rows_read:,} were read, so "
            "by_source and ga4_all_conversions can be too low. Google documents no order for the rows: when the "
            "google / cpc row is among those left out, paid conversions are unknown, so discrepancy_pct is null "
            "and the Ads-vs-GA4 tracking comparison is held back rather than report a false gap. A shorter date "
            "range can give fewer rows."
        ))
    return result


# ---------------------------------------------------------------------------
# Tool 4: audit_event_coverage — three-way join across codebase, GTM, and GA4
# ---------------------------------------------------------------------------

# GA4 events that fire automatically (Enhanced Measurement) and don't need
# either a GTM tag or a codebase gtag/dataLayer call to appear in GA4.
_GA4_AUTO_EVENTS = {
    "page_view",
    "session_start",
    "first_visit",
    "user_engagement",
    "scroll",
    "click",
    "form_start",
    "form_submit",
    "video_start",
    "video_progress",
    "video_complete",
    "file_download",
    "view_search_results",
}


def audit_event_coverage(
    config: AdLoopConfig,
    *,
    expected_events: list[str],
    gtm_account_id: str,
    gtm_container_id: str,
    property_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
) -> dict:
    """Three-way audit: codebase events ↔ GTM tags ↔ GA4 actual fires.

    Joins (a) event names extracted from codebase gtag/dataLayer calls,
    (b) GA4 event tags in the LIVE GTM container, and (c) actual GA4 event
    counts for the date range. Surfaces every gap: codebase events with no
    tag, tags that are paused, tags configured but never firing, GTM tags
    firing events not in the codebase, and GA4 events with no matching tag.
    """
    from adloop.ga4.tracking import get_tracking_events as _get_events
    from adloop.gtm.read import GA4_EVENT_TAG, get_live_container

    start, end = _default_date_range(date_range_start, date_range_end)

    container = get_live_container(
        config, account_id=gtm_account_id, container_id=gtm_container_id
    )

    ga4 = _get_events(
        config,
        property_id=property_id,
        date_range_start=start,
        date_range_end=end,
    )
    if "error" in ga4:
        return {
            "error": f"GA4 fetch failed: {ga4['error']}",
            "container": {
                "account_id": container["account_id"],
                "container_id": container["container_id"],
                "tag_count": len(container["tags"]),
            },
        }

    ga4_counts: dict[str, int] = {}
    for row in ga4.get("rows", []):
        try:
            ga4_counts[row["eventName"]] = int(row.get("eventCount", 0))
        except (KeyError, ValueError, TypeError):
            continue

    gtm_by_event: dict[str, list[dict]] = {}
    dynamic_event_tags: list[dict] = []
    custom_html_tags: list[dict] = []
    other_tags_by_type: dict[str, int] = {}

    for tag in container["tags"]:
        ttype = tag["type"]
        if ttype == GA4_EVENT_TAG:
            ev = tag["event_name"]
            if ev is None:
                continue
            if ev.startswith("{{") and ev.endswith("}}"):
                dynamic_event_tags.append({
                    "name": tag["name"],
                    "tag_id": tag["tag_id"],
                    "event_variable": ev,
                    "paused": tag["paused"],
                })
                continue
            gtm_by_event.setdefault(ev, []).append({
                "name": tag["name"],
                "tag_id": tag["tag_id"],
                "paused": tag["paused"],
                "firing_triggers": tag["firing_triggers"],
            })
        elif ttype == "html":
            custom_html_tags.append({
                "name": tag["name"],
                "tag_id": tag["tag_id"],
                "paused": tag["paused"],
                "firing_triggers": tag["firing_triggers"],
            })
        else:
            other_tags_by_type[ttype] = other_tags_by_type.get(ttype, 0) + 1

    expected_set = set(expected_events)
    all_events = expected_set | set(gtm_by_event.keys()) | set(ga4_counts.keys())

    matrix = []
    for event in sorted(all_events):
        in_codebase = event in expected_set
        gtm_tags = gtm_by_event.get(event, [])
        in_gtm = bool(gtm_tags)
        any_active_tag = any(not t["paused"] for t in gtm_tags)
        ga4_count = ga4_counts.get(event, 0)
        ga4_fires = ga4_count > 0
        is_auto = event in _GA4_AUTO_EVENTS

        if in_codebase and in_gtm and any_active_tag and ga4_fires:
            status = "ok"
        elif in_codebase and not in_gtm and ga4_fires and is_auto:
            status = "ok_auto_collected"
        elif in_codebase and not in_gtm and ga4_fires and not is_auto:
            status = "ga4_fires_no_tag"
        elif in_codebase and in_gtm and not any_active_tag:
            status = "tag_paused"
        elif in_codebase and in_gtm and any_active_tag and not ga4_fires:
            status = "tag_active_but_not_firing"
        elif in_codebase and not in_gtm and not ga4_fires:
            status = "no_tag_no_fire"
        elif not in_codebase and in_gtm and any_active_tag and ga4_fires:
            status = "gtm_only_firing"
        elif not in_codebase and in_gtm and not any_active_tag and ga4_fires:
            status = "gtm_paused_but_firing"
        elif not in_codebase and in_gtm and not ga4_fires:
            status = "gtm_only_not_firing"
        elif not in_codebase and not in_gtm and ga4_fires and is_auto:
            status = "auto_event_only"
        elif not in_codebase and not in_gtm and ga4_fires:
            status = "ga4_only"
        else:
            status = "unknown"

        matrix.append({
            "event_name": event,
            "in_codebase": in_codebase,
            "in_gtm": in_gtm,
            "gtm_tag_count": len(gtm_tags),
            "any_active_tag": any_active_tag,
            "gtm_tag_names": [t["name"] for t in gtm_tags],
            "ga4_count": ga4_count,
            "is_auto_event": is_auto,
            "status": status,
        })

    insights: list[str] = []

    def _names(items, k=5):
        return ", ".join(i["event_name"] for i in items[:k])

    no_tag = [m for m in matrix if m["status"] == "no_tag_no_fire"]
    if no_tag:
        suffix = f" (showing first 5 of {len(no_tag)})" if len(no_tag) > 5 else ""
        insights.append(
            f"{len(no_tag)} codebase event(s) have NO GTM tag and NEVER fired in GA4: "
            f"{_names(no_tag)}{suffix} — most likely real coverage gaps."
        )

    tag_paused = [m for m in matrix if m["status"] == "tag_paused"]
    if tag_paused:
        insights.append(
            f"{len(tag_paused)} event(s) have a GTM tag but it is PAUSED: "
            f"{_names(tag_paused, 10)} — un-pause or delete."
        )

    tag_no_fire = [m for m in matrix if m["status"] == "tag_active_but_not_firing"]
    if tag_no_fire:
        insights.append(
            f"{len(tag_no_fire)} event(s) have an ACTIVE GTM tag but never fired in GA4: "
            f"{_names(tag_no_fire, 10)} — check trigger conditions, page-load timing, "
            f"or whether the underlying user action is happening at all."
        )

    gtm_only_firing = [m for m in matrix if m["status"] == "gtm_only_firing"]
    if gtm_only_firing:
        insights.append(
            f"{len(gtm_only_firing)} GA4 event(s) fire from a GTM tag but are NOT in the "
            f"codebase: {_names(gtm_only_firing, 5)} — likely auto-event listeners "
            f"(GTM-managed); verify these aren't stale."
        )

    gtm_paused_firing = [m for m in matrix if m["status"] == "gtm_paused_but_firing"]
    if gtm_paused_firing:
        insights.append(
            f"{len(gtm_paused_firing)} GA4 event(s) still fire although their only GTM "
            f"tag(s) are paused and they're not in the codebase: "
            f"{_names(gtm_paused_firing, 5)} — the events reach GA4 from another source "
            f"(hardcoded gtag, a different container, or a mobile SDK); the paused tag "
            f"is either dead weight or being bypassed."
        )

    ga4_only = [m for m in matrix if m["status"] == "ga4_only"]
    if ga4_only:
        insights.append(
            f"{len(ga4_only)} GA4 event(s) fire but have neither a GTM tag nor a codebase "
            f"reference: {_names(ga4_only, 5)} — likely from another tag manager, a "
            f"third-party SDK, or a gtag call grep missed."
        )

    ga4_fires_no_tag = [m for m in matrix if m["status"] == "ga4_fires_no_tag"]
    if ga4_fires_no_tag:
        insights.append(
            f"{len(ga4_fires_no_tag)} codebase event(s) fire in GA4 but have no GTM tag: "
            f"{_names(ga4_fires_no_tag, 5)} — may be reaching GA4 via gtag.js directly "
            f"(no GTM in path) or via Custom HTML tag."
        )

    if dynamic_event_tags:
        active = [t for t in dynamic_event_tags if not t["paused"]]
        insights.append(
            f"{len(dynamic_event_tags)} GTM tag(s) use a DYNAMIC event name "
            f"(variable like {{{{Event}}}}): "
            f"{', '.join(t['name'] for t in dynamic_event_tags[:5])}"
            f"{' — none active' if not active else ''} — manual review required, "
            f"the audit cannot resolve their event names."
        )

    if custom_html_tags:
        active_html = [t for t in custom_html_tags if not t["paused"]]
        if active_html:
            insights.append(
                f"{len(active_html)} active Custom HTML tag(s) in container — these may "
                f"send events the audit cannot see: "
                f"{', '.join(t['name'] for t in active_html[:5])}"
            )

    return {
        "container": {
            "account_id": container["account_id"],
            "container_id": container["container_id"],
            "container_version_id": container["container_version_id"],
            "container_version_name": container["container_version_name"],
            "tag_count": len(container["tags"]),
            "trigger_count": container["trigger_count"],
            "variable_count": container["variable_count"],
            "ga4_event_tag_count": sum(len(v) for v in gtm_by_event.values()),
            "dynamic_event_tag_count": len(dynamic_event_tags),
            "custom_html_tag_count": len(custom_html_tags),
            "other_tag_types": other_tags_by_type,
        },
        "codebase_events": expected_events,
        "matrix": matrix,
        "dynamic_event_tags": dynamic_event_tags,
        "custom_html_tags": custom_html_tags,
        "insights": insights,
        "date_range": {"start": start, "end": end},
    }


# ---------------------------------------------------------------------------
# Tool: check_key_event_imports
# ---------------------------------------------------------------------------

# Below this many key events from Google Ads traffic, an empty import is
# plausibly just a quiet period, not a broken one.
_IMPORT_SILENCE_THRESHOLD = 5


def check_key_event_imports(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    property_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
) -> dict:
    """GA4 key events against the Google Ads conversion actions that import them.

    Matches by GA4 property and event name (conversion_action.
    google_analytics_4_settings), and compares GA4's key events from
    Google Ads traffic (google / cpc) with the conversions Google Ads
    recorded for each import over the same dates.
    """
    from adloop.ads.client import normalize_customer_id
    from adloop.ads.gaql import execute_query
    from adloop.ga4.reports import run_ga4_report
    from adloop.ga4.tracking import list_key_events, normalize_property

    start, end = _default_date_range(date_range_start, date_range_end)
    prop = normalize_property(property_id)
    pid = prop.removeprefix("properties/")
    if not pid.isdigit():
        return {"error": "property_id is required (a numeric GA4 property ID)"}
    if not normalize_customer_id(customer_id):
        return {"error": "customer_id is required (falls back to the configured Google Ads account)"}

    key_events = list_key_events(config, property_id=prop)
    if "error" in key_events:
        return key_events
    names = [k["event_name"] for k in key_events.get("key_events", [])]

    from_ads = {}
    if names:
        ga4 = run_ga4_report(
            config, property_id=prop, dimensions=["eventName"], metrics=[GA4_KEY_EVENTS_METRIC],
            date_range_start=start, date_range_end=end, limit=len(names),
            dimension_filter=[
                {"field": "sessionSourceMedium", "value": "google / cpc"},
                {"field": "eventName", "op": "IN_LIST", "values": names},
            ],
        )
        if "error" in ga4:
            return ga4
        from_ads = {r.get("eventName"): int(float(r.get(GA4_KEY_EVENTS_METRIC) or 0)) for r in ga4.get("rows", [])}

    actions = execute_query(config, customer_id, (
        "SELECT conversion_action.id, conversion_action.name, conversion_action.status, "
        "conversion_action.primary_for_goal, "
        "conversion_action.google_analytics_4_settings.event_name, "
        "conversion_action.google_analytics_4_settings.property_id "
        "FROM conversion_action "
        "WHERE conversion_action.type IN ('GOOGLE_ANALYTICS_4_CUSTOM', 'GOOGLE_ANALYTICS_4_PURCHASE') "
        "AND conversion_action.status != 'REMOVED'"
    ))
    recorded_rows = execute_query(config, customer_id, (
        "SELECT segments.conversion_action, metrics.all_conversions FROM customer "
        f"WHERE segments.date BETWEEN '{start}' AND '{end}'"
    ))
    recorded: dict[str, float] = {}
    for row in recorded_rows:
        action_id = str(row.get("segments.conversion_action") or "").rsplit("/", 1)[-1]
        recorded[action_id] = recorded.get(action_id, 0) + float(row.get("metrics.all_conversions") or 0)

    imports: dict[str, list[dict]] = {}
    other_properties, orphans = [], []
    for action in actions:
        event = action.get("conversion_action.google_analytics_4_settings.event_name") or ""
        source = str(action.get("conversion_action.google_analytics_4_settings.property_id") or "")
        entry = {
            "conversion_action_id": str(action.get("conversion_action.id")),
            "name": action.get("conversion_action.name"),
            "status": str(action.get("conversion_action.status") or ""),
            "primary_for_goal": bool(action.get("conversion_action.primary_for_goal")),
            "event_name": event,
            "ads_conversions": round(recorded.get(str(action.get("conversion_action.id")), 0.0), 2),
        }
        if source and source != pid:
            other_properties.append({**entry, "ga4_property": f"properties/{source}"})
        elif event in names:
            imports.setdefault(event, []).append(entry)
        else:
            orphans.append(entry)

    rows, insights = [], []
    for name in names:
        ga4_count = from_ads.get(name, 0)
        linked = imports.get(name, [])
        rows.append({"event_name": name, "ga4_key_events_from_google_ads": ga4_count, "imports": linked})
        if not linked:
            insights.append(
                f"'{name}' is a GA4 key event ({ga4_count} from Google Ads traffic) but no Google Ads "
                "conversion action imports it, so Google Ads cannot report or bid on it "
                "(draft_conversion_tracking_setup sets it up)."
            )
            continue
        # Linking GA4 makes Google Ads create a HIDDEN conversion action per
        # key event; it records nothing until someone imports it.
        active = [i for i in linked if i["status"] == "ENABLED"]
        if not active:
            insights.append(
                f"'{name}' is not imported yet: Google Ads created '{linked[0]['name']}' when the property "
                "was linked, but it stays hidden and records no conversions until it is imported "
                "(draft_conversion_tracking_setup does it, or Google Ads → Goals → Summary → Create conversion action → "
                "Conversions on a website, with the GA4 property as data source → tick the event)."
            )
            continue
        if not any(i["primary_for_goal"] for i in active):
            insights.append(
                f"'{name}' is imported only as a secondary conversion: reported in Google Ads, not used for "
                "bidding. draft_conversion_tracking_setup makes it primary, or set 'Primary action' in the "
                "conversion action's settings."
            )
        if ga4_count >= _IMPORT_SILENCE_THRESHOLD and not any(i["ads_conversions"] for i in active):
            insights.append(
                f"GA4 counted {ga4_count} '{name}' key events from Google Ads traffic, but Google Ads recorded "
                "none for its import: check the link between this GA4 property and the Ads account, and "
                "auto-tagging."
            )
    for entry in orphans:
        insights.append(
            f"Google Ads imports '{entry['event_name']}' ({entry['name']}), which is not a key event in "
            f"{prop}: that import receives no new conversions."
        )

    result = {
        "property": prop,
        "customer_id": normalize_customer_id(customer_id),
        "date_range": {"start": start, "end": end},
        "key_events": rows,
        "imports_without_key_event": orphans,
        "insights": insights,
    }
    if other_properties:
        result["imports_from_other_properties"] = other_properties
    return result
