"""Budget estimation and keyword discovery via Google Ads Keyword Planner."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig


_DEFAULT_MAX_CPC_MICROS = 1_000_000  # 1.00 in account currency


def estimate_budget(
    config: AdLoopConfig,
    *,
    keywords: list[dict],
    daily_budget: float = 0,
    geo_target_id: str = "2276",
    language_id: str = "1000",
    forecast_days: int = 30,
    customer_id: str = "",
) -> dict:
    """Forecast clicks, cost, and conversions for a set of keywords.

    Uses KeywordPlanIdeaService.GenerateKeywordForecastMetrics to estimate
    campaign performance without creating anything. Useful for budget planning
    before launching a new campaign.

    keywords: list of {"text": str, "match_type": "EXACT|PHRASE|BROAD", "max_cpc": float (optional)}
        Since Ads API v24 the forecast takes no per-keyword bids — the
        highest max_cpc across the list becomes the campaign-level manual
        CPC cap.
    geo_target_id: geo target constant (2276=Germany, 2840=USA, 2826=UK, 2250=France)
    language_id: language constant (1000=English, 1001=German, 1002=French, 1003=Spanish)
    forecast_days: number of days to forecast (default 30)
    """
    from adloop.ads.client import get_ads_client, normalize_customer_id
    from adloop.ads.currency import to_micros

    if not keywords:
        return {"error": "At least one keyword is required"}

    client = get_ads_client(config)
    cid = normalize_customer_id(customer_id or config.ads.customer_id)

    googleads_service = client.get_service("GoogleAdsService")
    kp_service = client.get_service("KeywordPlanIdeaService")

    campaign = client.get_type("CampaignToForecast")

    max_bid = max(
        (to_micros(kw.get("max_cpc", 0)) for kw in keywords),
        default=_DEFAULT_MAX_CPC_MICROS,
    )
    if max_bid <= 0:
        max_bid = _DEFAULT_MAX_CPC_MICROS
    campaign.bidding_strategy.manual_cpc_bidding_strategy.max_cpc_bid_micros = max_bid

    campaign.geo_target_constants.append(
        googleads_service.geo_target_constant_path(geo_target_id)
    )

    campaign.language_constants.append(
        googleads_service.language_constant_path(language_id)
    )

    ad_group = client.get_type("ForecastAdGroup")

    for kw in keywords:
        text = kw.get("text", "")
        if not text:
            continue
        match_type = kw.get("match_type", "BROAD").upper()

        keyword = client.get_type("KeywordInfo")
        keyword.text = text
        keyword.match_type = getattr(
            client.enums.KeywordMatchTypeEnum, match_type, client.enums.KeywordMatchTypeEnum.BROAD
        )
        ad_group.keywords.append(keyword)

    campaign.ad_groups.append(ad_group)

    request = client.get_type("GenerateKeywordForecastMetricsRequest")
    request.customer_id = cid
    request.campaign = campaign

    tomorrow = date.today() + timedelta(days=1)
    end_date = date.today() + timedelta(days=forecast_days)
    request.forecast_period.start_date = tomorrow.isoformat()
    request.forecast_period.end_date = end_date.isoformat()

    response = kp_service.generate_keyword_forecast_metrics(request=request)
    metrics = response.campaign_forecast_metrics

    # KeywordForecastMetrics fields are ``optional``, so the SDK returns
    # ``None`` for unset fields and the actual number (including 0)
    # otherwise. Falsy checks like ``int(v) if v else None`` would
    # silently map a real 0-click or 0-cost forecast to None and the
    # caller couldn't tell "no data" apart from "data says zero" — same
    # bug class as discover_keywords (issue Bug 2). Use ``is not None``
    # throughout and the shared ``_micros_to_currency`` helper for the
    # micros→currency conversions.
    # v24 dropped impressions/click_through_rate from the forecast and
    # added conversions/average_cpa_micros.
    clicks = getattr(metrics, "clicks", None)
    avg_cpc_micros = getattr(metrics, "average_cpc_micros", None)
    cost_micros = getattr(metrics, "cost_micros", None)
    conversions = getattr(metrics, "conversions", None)
    avg_cpa_micros = getattr(metrics, "average_cpa_micros", None)

    total_cost = _micros_to_currency(cost_micros)
    avg_cpc = _micros_to_currency(avg_cpc_micros)
    avg_cpa = _micros_to_currency(avg_cpa_micros)

    days = max(forecast_days, 1)
    daily = {
        "clicks": round(clicks / days, 1) if clicks is not None else None,
        "cost": round(total_cost / days, 2) if total_cost is not None else None,
    }

    insights = []
    # Only emit the headline insight when there's actually something to
    # report (real clicks AND real cost) — a zero-click forecast gets its
    # own dedicated insight below, and a None forecast shouldn't trigger
    # either path.
    if total_cost is not None and clicks is not None and clicks > 0:
        insights.append(
            f"Estimated {clicks:.0f} clicks over {forecast_days} days at "
            f"~{avg_cpc} avg CPC. Total estimated cost: {total_cost:.2f}."
        )
    if daily_budget > 0 and daily["cost"] is not None and daily["cost"] > 0:
        if daily_budget < daily["cost"]:
            capture_pct = round(daily_budget / daily["cost"] * 100)
            insights.append(
                f"Daily budget of {daily_budget:.2f} would capture ~{capture_pct}% "
                f"of available traffic (estimated daily cost: {daily['cost']:.2f})."
            )
        else:
            insights.append(
                f"Daily budget of {daily_budget:.2f} is sufficient to capture "
                f"most available traffic (estimated daily cost: {daily['cost']:.2f})."
            )

    if clicks is not None and clicks == 0:
        insights.append(
            "Forecast shows zero clicks — keywords may be too niche, too "
            "generic, or the max CPC too low for competitive positions."
        )

    if conversions is not None and conversions > 0 and avg_cpa is not None:
        insights.append(
            f"Estimated {conversions:.1f} conversions at ~{avg_cpa:.2f} avg "
            f"CPA (based on historical conversion rates for these keywords)."
        )

    return {
        "forecast_period": {
            "start": tomorrow.isoformat(),
            "end": end_date.isoformat(),
        },
        "estimated_clicks": clicks,
        "estimated_cost": total_cost,
        "estimated_avg_cpc": avg_cpc,
        "estimated_conversions": (
            round(conversions, 1) if conversions is not None else None
        ),
        "estimated_avg_cpa": avg_cpa,
        "daily_estimates": daily,
        "keywords_used": len([kw for kw in keywords if kw.get("text")]),
        "insights": insights,
    }


_COMPETITION_LABELS = {0: "UNSPECIFIED", 1: "LOW", 2: "MEDIUM", 3: "HIGH"}


_KEYWORD_IDEAS_REST_URL = (
    "https://googleads.googleapis.com/{version}/customers/{cid}:generateKeywordIdeas"
)

# Ideas asked for per request, and the most one call returns. Google allows
# 10,000, but an idea carries its whole search history, so 1,000 keeps a
# response at a few megabytes.
_KEYWORD_IDEAS_PER_REQUEST = 1000


def _maybe_int(value: object) -> int | None:
    """Parse a JSON int64 field into an int, preserving legitimate 0.

    REST returns ``int64`` fields as JSON strings per the proto3 JSON spec
    (e.g. ``"avgMonthlySearches": "0"``). Falsy checks like
    ``int(v) if v else None`` would map a real ``0`` to ``None`` and
    silently lose data — e.g. a niche keyword with no recorded competition
    or a bid range whose low bound is 0 would disappear from the output.

    Treat only ``None`` and empty string as "missing"; everything that
    parses cleanly as an int (including ``"0"`` and ``0``) is preserved
    exactly. Anything else falls back to ``None`` rather than crashing
    the whole response.
    """
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _micros_to_currency(micros: int | None) -> float | None:
    """Convert micros to a 2-dp currency float, preserving ``0`` and ``None``.

    A bid bound of 0 micros is meaningful (Google can return 0 for the low
    end of a competitive range or when no bid data is available for a
    keyword) and must not be collapsed to ``None``.
    """
    if micros is None:
        return None
    return round(micros / 1_000_000, 2)


def _build_keyword_ideas_rest_body(
    *,
    language_id: str,
    geo_target_id: str,
    page_size: int,
    seed_keywords: list[str],
    url: str,
    page_token: str = "",
) -> dict:
    """Build the JSON body for the REST generateKeywordIdeas endpoint.

    Schema follows the pinned google-ads REST version (camelCase; unchanged v24 → v25). Exactly one of
    ``keywordSeed`` / ``urlSeed`` / ``keywordAndUrlSeed`` is set based on
    which inputs were provided.
    """
    body: dict = {
        "language": f"languageConstants/{language_id}",
        "geoTargetConstants": [f"geoTargetConstants/{geo_target_id}"],
        "keywordPlanNetwork": "GOOGLE_SEARCH",
        "pageSize": page_size,
    }
    if seed_keywords and url:
        body["keywordAndUrlSeed"] = {"url": url, "keywords": list(seed_keywords)}
    elif seed_keywords:
        body["keywordSeed"] = {"keywords": list(seed_keywords)}
    else:
        body["urlSeed"] = {"url": url}
    if page_token:
        body["pageToken"] = page_token
    return body


def _post_keyword_ideas_rest_page(
    config: AdLoopConfig, cid: str, body: dict
) -> dict:
    """POST a single page request to the REST generateKeywordIdeas endpoint.

    Issue #37: ``KeywordPlanIdeaService.GenerateKeywordIdeas`` over gRPC sits
    in a tight quota bucket that exhausts after a small number of sequential
    calls and returns ``RESOURCE_EXHAUSTED`` regardless of QPS. The REST
    endpoint for the same method lives in a separate, much larger quota
    bucket, so this swap eliminates the 429s that made ``discover_keywords``
    unusable for any multi-geo or repeat-call workflow. Filed against
    google-ads-python; see https://github.com/kLOsk/adloop/issues/37.

    Re-raises HTTP 429s as a string-formatted error so the existing
    ``call_with_retry`` helper can apply exponential backoff and re-attempt.
    """
    import requests
    from google.auth.transport.requests import AuthorizedSession

    from adloop.ads.client import GOOGLE_ADS_API_VERSION
    from adloop.auth import get_ads_credentials

    credentials = get_ads_credentials(config)
    session = AuthorizedSession(credentials)

    headers = {"Content-Type": "application/json"}
    if config.ads.developer_token:
        headers["developer-token"] = config.ads.developer_token
    if config.ads.login_customer_id:
        headers["login-customer-id"] = config.ads.login_customer_id.replace("-", "")

    url = _KEYWORD_IDEAS_REST_URL.format(version=GOOGLE_ADS_API_VERSION, cid=cid)
    response = session.post(url, json=body, headers=headers, timeout=60)

    if response.status_code == 429:
        # Surface as a RESOURCE_EXHAUSTED string so call_with_retry recognises
        # this as a rate-limit error and backs off. The REST bucket is much
        # larger than gRPC so this branch should be rare, but handle it.
        raise requests.HTTPError(
            f"RESOURCE_EXHAUSTED (HTTP 429) from REST generateKeywordIdeas: "
            f"{response.text[:500]}"
        )
    response.raise_for_status()
    return response.json()



_MONTH_NUMBERS = {
    "JANUARY": 1, "FEBRUARY": 2, "MARCH": 3, "APRIL": 4, "MAY": 5,
    "JUNE": 6, "JULY": 7, "AUGUST": 8, "SEPTEMBER": 9, "OCTOBER": 10,
    "NOVEMBER": 11, "DECEMBER": 12,
}

_MONTH_NAMES = {v: k.capitalize() for k, v in _MONTH_NUMBERS.items()}


def _parse_monthly_volumes(raw: list[dict]) -> list[dict]:
    """REST monthlySearchVolumes → compact chronological history.

    Keeps the last 24 months: enough to see seasonality across two cycles
    without flooding the response (the API returns up to ~4 years).
    """
    volumes = []
    for row in raw:
        month = _MONTH_NUMBERS.get(str(row.get("month", "")).upper())
        year = _maybe_int(row.get("year"))
        if month is None or year is None:
            continue
        volumes.append({
            "year": year,
            "month": month,
            "searches": _maybe_int(row.get("monthlySearches")) or 0,
        })
    volumes.sort(key=lambda v: (v["year"], v["month"]))
    return volumes[-24:]


def _seasonality_insight(idea: dict) -> str | None:
    """Name the peak months when demand is meaningfully seasonal (>=40%
    above the keyword's own monthly average)."""
    volumes = idea.get("monthly_search_volumes") or []
    if len(volumes) < 12:
        return None

    by_month: dict[int, list[int]] = {}
    for v in volumes:
        by_month.setdefault(v["month"], []).append(v["searches"])
    month_avgs = {m: sum(s) / len(s) for m, s in by_month.items()}
    overall = sum(month_avgs.values()) / len(month_avgs)
    if overall <= 0:
        return None

    peaks = sorted(
        (m for m, avg in month_avgs.items() if avg >= overall * 1.4),
        key=lambda m: month_avgs[m],
        reverse=True,
    )
    if not peaks:
        return None

    names = ", ".join(_MONTH_NAMES[m] for m in peaks[:3])
    ratio = month_avgs[peaks[0]] / overall
    return (
        f"'{idea['keyword']}' is seasonal: demand peaks in {names} "
        f"(up to {ratio:.1f}x its monthly average). Plan budgets and "
        f"campaign launches around the ramp-up, not the peak itself."
    )


def discover_keywords(
    config: AdLoopConfig,
    *,
    seed_keywords: list[str] = [],  # noqa: B006 — mutable default required for MCP JSON schema (array, not anyOf)
    url: str = "",
    geo_target_id: str = "2276",
    language_id: str = "1000",
    page_size: int = 50,
    customer_id: str = "",
    include_monthly_volumes: bool = False,
) -> dict:
    """Discover new keyword ideas using Google Ads Keyword Planner.

    Mirrors the "Discover new keywords" workflow in the Keyword Planner UI:
    - Start with keywords: provide seed_keywords (one or more terms)
    - Start with a website: provide url (a landing page or full site URL)
    - Both together: keywords + url for more targeted ideas

    Returns keyword ideas with avg monthly searches, competition level,
    and top-of-page bid range.

    seed_keywords: list of seed terms, e.g. ["running shoes", "trail running"]
    url: a page or site URL to extract keyword ideas from
    geo_target_id: geo target constant (2276=Germany, 2840=USA, 2826=UK)
    language_id: language constant (1000=English, 1001=German, 1002=French)
    page_size: max number of keyword ideas to return (default 50, max 1000),
        highest search volume first. ``ideas_available`` in the result says
        how many Google has.
    include_monthly_volumes: attach per-month search volume history (up to
        ~4 years, trimmed to the last 24 months, top 20 ideas only) plus a
        seasonality insight — the "Google Trends" view for keyword demand.

    Network: this tool intentionally bypasses the google-ads gRPC client for
    KeywordPlanIdeaService and calls the versioned REST endpoint directly. The
    gRPC quota bucket for this single method exhausts almost immediately
    under sequential single-geo calls (issue #37); REST sits in a separate,
    much larger bucket and works without issue. All other Ads tools still
    use the gRPC client.
    """
    from adloop.ads.client import call_with_retry, normalize_customer_id

    seed_keywords = list(seed_keywords)
    if not seed_keywords and not url:
        return {"error": "Provide at least one of: seed_keywords or url"}

    cid = normalize_customer_id(customer_id or config.ads.customer_id)
    limit = min(max(1, page_size), _KEYWORD_IDEAS_PER_REQUEST)

    # Always ask for a full page, whatever the limit: Google doesn't document
    # its order, so the highest volumes are only known once the ideas are
    # here, and one large page costs one request where many small ones cost
    # many (the method allows one request per second and account).
    ideas: list[dict] = []
    total_available = 0
    page_token = ""
    while True:
        body = _build_keyword_ideas_rest_body(
            language_id=language_id,
            geo_target_id=geo_target_id,
            page_size=_KEYWORD_IDEAS_PER_REQUEST,
            seed_keywords=seed_keywords,
            url=url,
            page_token=page_token,
        )
        payload = call_with_retry(_post_keyword_ideas_rest_page, config, cid, body)

        for idea in payload.get("results", []):
            metrics = idea.get("keywordIdeaMetrics", {}) or {}
            competition = metrics.get("competition") or "UNSPECIFIED"

            # REST returns int64 fields as JSON strings; ``_maybe_int`` and
            # ``_micros_to_currency`` preserve legitimate 0 values that
            # falsy checks would otherwise silently drop. See the helper
            # docstrings for the failure modes this defends against.
            entry = {
                "keyword": idea.get("text", ""),
                "avg_monthly_searches": _maybe_int(metrics.get("avgMonthlySearches")),
                "competition": competition,
                "competition_index": _maybe_int(metrics.get("competitionIndex")),
                "low_top_of_page_bid": _micros_to_currency(
                    _maybe_int(metrics.get("lowTopOfPageBidMicros"))
                ),
                "high_top_of_page_bid": _micros_to_currency(
                    _maybe_int(metrics.get("highTopOfPageBidMicros"))
                ),
            }
            if include_monthly_volumes:
                entry["monthly_search_volumes"] = _parse_monthly_volumes(
                    metrics.get("monthlySearchVolumes") or []
                )
            ideas.append(entry)

        total_available = max(
            total_available, _maybe_int(payload.get("totalSize")) or 0, len(ideas)
        )
        page_token = payload.get("nextPageToken") or ""
        if not page_token or len(ideas) >= limit:
            break

    # Sort by avg monthly searches descending (None last)
    ideas.sort(key=lambda x: x["avg_monthly_searches"] or 0, reverse=True)
    del ideas[limit:]

    if include_monthly_volumes:
        # History is context-heavy (24 rows per keyword) — keep it on the
        # ideas that matter and drop it from the long tail.
        for i, idea in enumerate(ideas):
            if i >= 20:
                idea.pop("monthly_search_volumes", None)

    insights = []
    if ideas:
        high_competition = [i for i in ideas if i["competition"] == "HIGH"]
        low_competition = [i for i in ideas if i["competition"] == "LOW"]
        if high_competition:
            insights.append(
                f"{len(high_competition)} high-competition keyword(s) — expect "
                f"higher CPCs and harder positioning."
            )
        if low_competition:
            insights.append(
                f"{len(low_competition)} low-competition keyword(s) — good "
                f"opportunities for early traction at lower cost."
            )
        with_volume = [i for i in ideas if i["avg_monthly_searches"]]
        if with_volume:
            top = with_volume[0]
            insights.append(
                f"Highest-volume idea: '{top['keyword']}' with ~{top['avg_monthly_searches']:,} "
                f"avg monthly searches."
            )
            seasonality = _seasonality_insight(top)
            if seasonality:
                insights.append(seasonality)
        if total_available > len(ideas):
            more = (
                f"Raise page_size (up to {_KEYWORD_IDEAS_PER_REQUEST:,}) to see more."
                if limit < _KEYWORD_IDEAS_PER_REQUEST
                else "Use narrower seeds to see the rest."
            )
            insights.append(
                f"Showing {len(ideas):,} of {total_available:,} ideas, highest "
                f"search volume first. {more}"
            )

    return {
        "keyword_ideas": ideas,
        "total_ideas": len(ideas),
        "ideas_available": total_available,
        "seed_keywords": seed_keywords,
        "seed_url": url,
        "insights": insights,
    }
