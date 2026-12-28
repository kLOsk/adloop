"""Meta Ads reads: accounts, campaigns, ad sets, ads, insights.

Hierarchy: ad account → campaign (objective) → ad set (budget, targeting,
optimization) → ad (creative). The budget sits on the campaign or on its ad
sets, never on both.

Two money formats come from Meta and are kept apart here: budgets, bids and
spending limits are whole numbers in the currency's smallest unit (cents for
EUR, yen for JPY) and go through :func:`from_minor`; insights figures are
decimals in the currency itself.

Conversions come as a list of action types, some of which contain others
(``omni_purchase`` holds website, app and shop purchases). Types are never
added up: each figure takes one type and the answer names it.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from adloop.meta_ads.auth import MetaAdsApiError, MetaCredentials
from adloop.meta_ads.client import (
    MAX_LIST_ROWS,
    MAX_REPORT_ROWS,
    insight_pages,
    meta_get,
    read_rows,
)

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

# Currencies Meta counts in whole units (offset 1); every other one in
# hundredths. From the Marketing API's currency reference.
_WHOLE_UNIT_CURRENCIES = frozenset({"CLP", "COP", "CRC", "HUF", "ISK", "IDR", "JPY", "KRW", "PYG", "TWD", "VND"})

_ACCOUNT_STATUS = {
    1: "ACTIVE", 2: "DISABLED", 3: "UNSETTLED", 7: "PENDING_RISK_REVIEW", 8: "PENDING_SETTLEMENT",
    9: "IN_GRACE_PERIOD", 100: "PENDING_CLOSURE", 101: "CLOSED", 201: "ANY_ACTIVE", 202: "ANY_CLOSED",
}
_DISABLE_REASON = {
    1: "ADS_INTEGRITY_POLICY", 2: "ADS_IP_REVIEW", 3: "RISK_PAYMENT", 4: "GRAY_ACCOUNT_SHUT_DOWN",
    5: "ADS_AFC_REVIEW", 6: "BUSINESS_INTEGRITY_RAR", 7: "PERMANENT_CLOSE", 8: "UNUSED_RESELLER_ACCOUNT",
    9: "UNUSED_ACCOUNT", 10: "UMBRELLA_AD_ACCOUNT", 11: "BUSINESS_MANAGER_INTEGRITY_POLICY",
    12: "MISREPRESENTED_AD_ACCOUNT", 13: "AOAB_DESHARE_LEGAL_ENTITY", 14: "CTX_THREAD_REVIEW",
    15: "COMPROMISED_AD_ACCOUNT",
}
# Accounts in these states can still deliver.
_DELIVERING_ACCOUNTS = {"ACTIVE", "ANY_ACTIVE", "IN_GRACE_PERIOD"}
_ACCOUNT_FIELDS = ("id", "account_id", "name", "currency", "timezone_name", "account_status")
_ACCOUNT_OPTIONAL = ("disable_reason", "spend_cap", "business_name")

_GONE = {"ARCHIVED", "DELETED"}
_CAMPAIGN_STATUSES = ["ACTIVE", "PAUSED", "IN_PROCESS", "WITH_ISSUES", "ARCHIVED"]
_AD_SET_STATUSES = ["ACTIVE", "PAUSED", "CAMPAIGN_PAUSED", "IN_PROCESS", "WITH_ISSUES", "ARCHIVED"]
_AD_STATUSES = [
    "ACTIVE", "PAUSED", "CAMPAIGN_PAUSED", "ADSET_PAUSED", "PENDING_REVIEW", "DISAPPROVED", "PREAPPROVED",
    "PENDING_BILLING_INFO", "IN_PROCESS", "WITH_ISSUES", "ARCHIVED",
]

_CAMPAIGN_FIELDS = (
    "id", "name", "status", "effective_status", "objective", "buying_type", "bid_strategy",
    "daily_budget", "lifetime_budget", "budget_remaining", "spend_cap", "start_time", "stop_time",
)
_CAMPAIGN_OPTIONAL = ("special_ad_categories", "issues_info", "is_adset_budget_sharing_enabled")
_AD_SET_FIELDS = (
    "id", "name", "campaign_id", "status", "effective_status", "optimization_goal", "billing_event",
    "bid_strategy", "bid_amount", "daily_budget", "lifetime_budget", "budget_remaining",
    "start_time", "end_time", "targeting",
)
_AD_SET_OPTIONAL = (
    "destination_type", "promoted_object", "attribution_spec", "learning_stage_info", "issues_info",
    "campaign{is_adset_budget_sharing_enabled}",
)
_AD_FIELDS = ("id", "name", "campaign_id", "adset_id", "status", "effective_status", "created_time", "updated_time")
_AD_OPTIONAL = ("ad_review_feedback", "issues_info")
_CREATIVE_FIELDS = (
    "creative{id,name,title,body,object_type,call_to_action_type,link_url,thumbnail_url,"
    "instagram_permalink_url,object_story_spec,asset_feed_spec}"
)
# Without the page post behind the ad, which can need access to the page.
_CREATIVE_BASICS = "creative{id,name,title,body,object_type,thumbnail_url}"
_MAX_COPY_CHARS = 600
_MAX_COPY_VARIANTS = 10
_MAX_NAMED = 5

_LEVELS = {"account": "account", "campaign": "campaign", "ad_set": "adset", "ad": "ad"}
_LEVEL_FIELDS = {
    "account": (),
    "campaign": ("campaign_id", "campaign_name"),
    "ad_set": ("campaign_id", "campaign_name", "adset_id", "adset_name"),
    "ad": ("campaign_id", "campaign_name", "adset_id", "adset_name", "ad_id", "ad_name"),
}
_FIELD_NAMES = {"adset_id": "ad_set_id", "adset_name": "ad_set_name"}
_NAME_KEY = {"campaign": "campaign_name", "ad_set": "ad_set_name", "ad": "ad_name"}
# breakdown → the dimensions Meta splits by; "date" is a time increment instead.
_BREAKDOWNS: dict[str, tuple[str, ...]] = {
    "date": (),
    "age": ("age",),
    "gender": ("gender",),
    "age_gender": ("age", "gender"),
    "country": ("country",),
    "region": ("region",),
    "placement": ("publisher_platform", "platform_position"),
    "device": ("device_platform",),
}
_METRIC_FIELDS = ("impressions", "reach", "frequency", "clicks", "inline_link_clicks", "spend", "actions")
_METRIC_OPTIONAL = ("action_values", "results", "cost_per_result", "attribution_setting")
_RANKINGS = ("quality_ranking", "engagement_rate_ranking", "conversion_rate_ranking")

# Per figure, the action types that can stand for it, widest first. The first
# one a row holds is taken; the ones after it are its parts or older names.
_ACTIONS: dict[str, tuple[str, ...]] = {
    "purchases": (
        "omni_purchase", "purchase", "offsite_conversion.fb_pixel_purchase", "onsite_conversion.purchase",
        "app_custom_event.fb_mobile_purchase",
    ),
    "leads": (
        "lead", "onsite_conversion.lead_grouped", "leadgen_grouped", "offsite_conversion.fb_pixel_lead",
    ),
    "registrations": (
        "omni_complete_registration", "complete_registration", "offsite_conversion.fb_pixel_complete_registration",
    ),
    "add_to_carts": ("omni_add_to_cart", "add_to_cart", "offsite_conversion.fb_pixel_add_to_cart"),
    "landing_page_views": ("landing_page_view", "omni_landing_page_view"),
}
_ALWAYS_SHOWN = ("purchases", "leads")
_CUSTOM_CONVERSION = "offsite_conversion.custom."
_MAX_CUSTOM = 10

REPORT_MONTHS = 37  # how far back insights go
_BREAKDOWN_REACH_MONTHS = 13  # how far back reach goes in a breakdown
_HIGH_FREQUENCY = 5
_SEPARATE = (
    "Meta's figures stand on their own: report them separately, not added to or mixed with another "
    "platform's campaigns or budgets."
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _num(value: Any) -> float | None:
    """Meta sends numbers as strings."""
    if value in (None, "") or isinstance(value, (bool, dict, list)):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def from_minor(value: Any, currency: str | None) -> float | None:
    """A budget or bid in the account currency from Meta's smallest units."""
    number = _num(value)
    if number is None:
        return None
    return round(number / (1 if str(currency or "").upper() in _WHOLE_UNIT_CURRENCIES else 100), 2)


def _budget(value: Any, currency: str | None) -> float | None:
    """Like :func:`from_minor`; Meta also writes "0" where no budget is set."""
    return from_minor(value, currency) or None


def _day(value: Any) -> str | None:
    """The date of a Meta timestamp (``2026-12-01T00:00:00+0100``)."""
    text = str(value or "")
    return text[:10] if len(text) >= 10 and text[4] == "-" else None


def _check_choice(name: str, value: Any, allowed) -> None:
    if value not in allowed:
        raise ValueError(f"{name} must be one of {sorted(allowed)}, got {value!r}.")


def _numeric_id(name: str, value: Any) -> str:
    text = str(value or "").strip()
    if text and not (text.isascii() and text.isdigit()):
        raise ValueError(f"{name} must be a Meta id (digits only), got {value!r}.")
    return text


def resolve_account(config: AdLoopConfig, ad_account_id: str = "") -> str:
    """The ad account number, without Meta's ``act_`` prefix."""
    account = str(ad_account_id or config.meta_ads.ad_account_id or "").strip().removeprefix("act_")
    if not account:
        from adloop.runtime import default_setting_hint

        raise ValueError(
            "ad_account_id is required: pass it (see list_meta_ad_accounts) or "
            + default_setting_hint("meta_ads.ad_account_id", "Settings → Meta Ads")
            + "."
        )
    if not (account.isascii() and account.isdigit()):
        raise ValueError(f"ad_account_id must be a Meta ad account number, got {ad_account_id!r}.")
    return account


def _dicts(value: Any) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _issues(entity: dict) -> list[str]:
    """Meta's reasons why something does not deliver."""
    out = []
    for issue in _dicts(entity.get("issues_info")):
        text = str(issue.get("error_summary") or issue.get("error_message") or issue.get("error_code") or "").strip()
        if text and text not in out:
            out.append(text[:300])
    return out


def _named(rows: list[dict], key: str = "name", extra: str = "") -> str:
    """Up to five names for an insight, with one more field in brackets."""
    parts = [
        f"{r.get(key)}" + (f" ({r[extra]})" if extra and r.get(extra) not in (None, "") else "")
        for r in rows[:_MAX_NAMED]
    ]
    return ", ".join(parts) + (f" and {len(rows) - _MAX_NAMED} more" if len(rows) > _MAX_NAMED else "")


def _refused_note(fields: list[str]) -> str:
    names = ", ".join(sorted({f.split("{")[0] for f in fields}))
    return f"Meta's API did not accept these fields, so they are missing here: {names}."


def _list_cut(what: str, narrower: str) -> dict:
    return {
        "truncated": True,
        "truncated_note": (
            f"The first {MAX_LIST_ROWS} {what}; the account has more. Counts and insights cover these only. "
            f"For the others, {narrower}."
        ),
    }


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


def _account_row(a: dict) -> dict:
    currency = a.get("currency")
    code = _num(a.get("account_status"))
    status = _ACCOUNT_STATUS.get(int(code), str(int(code))) if code is not None else None
    reason = _num(a.get("disable_reason"))
    row = {
        "ad_account_id": str(a.get("account_id") or a.get("id") or "").removeprefix("act_"),
        "name": a.get("name"),
        "business_name": a.get("business_name") or None,
        "currency": currency,
        "time_zone": a.get("timezone_name"),
        "status": status,
        "account_spending_limit": _budget(a.get("spend_cap"), currency),
    }
    if reason:
        row["disable_reason"] = _DISABLE_REASON.get(int(reason), str(int(reason)))
    return row


def accessible_accounts(config: AdLoopConfig, *, credentials: MetaCredentials | None = None) -> list[dict]:
    """Every ad account the token reaches."""
    found = read_rows(config, "me/adaccounts", {}, fields=_ACCOUNT_FIELDS, optional=_ACCOUNT_OPTIONAL,
                      limit=100, credentials=credentials)
    return [_account_row(a) for a in found.rows]


def account_meta(config: AdLoopConfig, ad_account_id: str = "") -> dict:
    """Name, currency, time zone and status of one ad account."""
    account = resolve_account(config, ad_account_id)
    try:
        payload = meta_get(config, f"act_{account}", {"fields": ",".join(_ACCOUNT_FIELDS + _ACCOUNT_OPTIONAL)})
    except MetaAdsApiError as exc:
        if exc.kind != "invalid_request":
            raise
        payload = meta_get(config, f"act_{account}", {"fields": ",".join(_ACCOUNT_FIELDS)})
    return _account_row(payload) | {"ad_account_id": account}


def _account_insights(meta: dict) -> list[str]:
    if not meta["status"] or meta["status"] in _DELIVERING_ACCOUNTS:
        return []
    reason = f", reason {meta['disable_reason']}" if meta.get("disable_reason") else ""
    return [f"The ad account is {meta['status']}{reason}: nothing delivers until that is resolved in Meta's Ads Manager."]


def _token_note(config: AdLoopConfig) -> str | None:
    """A warning when the token ends soon."""
    from adloop.auth import get_meta_ads_credentials

    note = getattr(get_meta_ads_credentials(config), "expiry_note", None)
    return note() if callable(note) else None


def list_meta_ad_accounts(config: AdLoopConfig) -> dict:
    """Every ad account the access token reaches."""
    accounts = accessible_accounts(config)
    accounts.sort(key=lambda a: (a["status"] != "ACTIVE", str(a["name"] or "")))
    insights = []
    stopped = [a for a in accounts if a["status"] and a["status"] not in _DELIVERING_ACCOUNTS]
    if stopped:
        insights.append(f"{len(stopped)} ad account(s) cannot deliver: {_named(stopped, extra='status')}.")
    if not accounts:
        insights.append(
            "The token reaches no ad account. A system user sees only the ad accounts assigned to it in "
            "Meta's business settings."
        )
    result: dict[str, Any] = {
        "accounts": accounts,
        "total": len(accounts),
        "insights": insights,
        "note": "ad_account_id is what the other Meta tools take; meta_ads.ad_account_id sets the default.",
    }
    token_note = _token_note(config)
    if token_note:
        result["token_note"] = token_note
    return result


def health(config: AdLoopConfig) -> dict:
    """One cheap read that proves the token works, for health_check."""
    status: dict[str, Any] = {}
    if config.meta_ads.ad_account_id:
        meta = account_meta(config)
        status["meta_ads_account"] = meta["ad_account_id"]
        status["meta_ads_account_name"] = meta["name"]
        status["meta_ads_account_status"] = meta["status"]
    else:
        meta_get(config, "me/adaccounts", {"fields": "id", "limit": 1})
    note = _token_note(config)
    if note:
        status["meta_ads_token_note"] = note
    return status


def _owned(config: AdLoopConfig, account: str, entity_id: str, what: str) -> None:
    """Refuse a campaign or ad set of another ad account.

    The token may reach several accounts, and an id alone names no account:
    without this check the figures of one could be read as another's.
    """
    owner = str(meta_get(config, entity_id, {"fields": "id,account_id"}).get("account_id") or "")
    if owner.removeprefix("act_") != account:
        raise ValueError(f"The {what} {entity_id} does not belong to ad account {account}.")


# ---------------------------------------------------------------------------
# Structure
# ---------------------------------------------------------------------------


def _status_filter(include_archived: bool, statuses: list[str]) -> dict:
    # Meta leaves archived objects out unless they are asked for by status.
    return {"effective_status": statuses} if include_archived else {}


def _campaign_row(c: dict, currency: str | None) -> dict:
    daily, lifetime = _budget(c.get("daily_budget"), currency), _budget(c.get("lifetime_budget"), currency)
    own_budget = bool(daily or lifetime)
    shared = bool(c.get("is_adset_budget_sharing_enabled"))
    row = {
        "campaign_id": str(c.get("id") or ""),
        "name": c.get("name"),
        "status": c.get("status"),
        "effective_status": c.get("effective_status"),
        "objective": c.get("objective"),
        "buying_type": c.get("buying_type"),
        "bid_strategy": c.get("bid_strategy"),
        "budget_level": "campaign" if own_budget else "ad_set",
        "daily_budget": daily,
        "lifetime_budget": lifetime,
        "budget_remaining": from_minor(c.get("budget_remaining"), currency) if own_budget or shared else None,
        "spending_limit": _budget(c.get("spend_cap"), currency),
        "start": _day(c.get("start_time")),
        "end": _day(c.get("stop_time")),
        "special_ad_categories": [x for x in c.get("special_ad_categories") or [] if x != "NONE"],
        "issues": _issues(c),
    }
    if shared:
        row["ad_sets_share_budget"] = True
    return row


def _issue_insight(rows: list[dict], what: str) -> list[str]:
    stuck = [r for r in rows if r["effective_status"] == "WITH_ISSUES" or (r["issues"] and r["status"] == "ACTIVE")]
    if not stuck:
        return []
    return [
        f"{len(stuck)} {what} with delivery issues: "
        + "; ".join(f"{r['name']}" + (f" ({r['issues'][0]})" if r["issues"] else "") for r in stuck[:_MAX_NAMED]) + "."
    ]


def get_meta_campaigns(config: AdLoopConfig, *, ad_account_id: str = "", include_archived: bool = False) -> dict:
    meta = account_meta(config, ad_account_id)
    account, currency = meta["ad_account_id"], meta["currency"]
    found = read_rows(config, f"act_{account}/campaigns", _status_filter(include_archived, _CAMPAIGN_STATUSES),
                      fields=_CAMPAIGN_FIELDS, optional=_CAMPAIGN_OPTIONAL)
    rows = [_campaign_row(c, currency) for c in found.rows
            if include_archived or c.get("effective_status") not in _GONE]
    today = _today(meta["time_zone"])[0].isoformat()

    insights = _account_insights(meta) + _issue_insight(rows, "campaign(s)")
    active = [r for r in rows if r["effective_status"] == "ACTIVE"]
    ended = [r for r in active if r["end"] and r["end"] < today]
    if ended:
        insights.append(f"{len(ended)} campaign(s) are switched on but past their end date: {_named(ended, extra='end')}.")
    special = [r for r in active if r["special_ad_categories"]]
    if special:
        insights.append(
            f"{len(special)} active campaign(s) run in a special ad category, which limits age, gender and "
            f"location targeting: {_named(special)}."
        )
    result: dict[str, Any] = {
        "ad_account_id": account,
        "currency": currency,
        "campaigns": rows,
        "total": len(rows),
        "insights": insights,
        "note": (
            "status is what the advertiser set, effective_status what Meta does with it. budget_level says "
            "where the budget is set; with ad_set, get_meta_ad_sets shows the amounts. Amounts are in the "
            "account currency, dates in the account's time zone."
        ),
    }
    return _finish(result, found, "campaigns", "leave out archived campaigns or look in Meta's Ads Manager")


def _finish(result: dict, found, what: str, narrower: str) -> dict:
    if found.truncated:
        result.update(_list_cut(what, narrower))
    if found.refused_fields:
        result["notes"] = [*result.get("notes", []), _refused_note(found.refused_fields)]
    return result


_GENDERS = {1: "men", 2: "women"}


def _names(items: Any, limit: int = 10) -> str:
    names = [str(i.get("name") or i.get("address_string") or i.get("key") or i.get("id") or "") for i in _dicts(items)]
    names = [n for n in names if n]
    return ", ".join(names[:limit]) + (f" and {len(names) - limit} more" if len(names) > limit else "")


def _places(geo: Any) -> str:
    geo = _dict(geo)
    parts = []
    countries = [str(c) for c in geo.get("countries") or []]
    if countries:
        parts.append(", ".join(countries[:15]) + (f" and {len(countries) - 15} more" if len(countries) > 15 else ""))
    for key in ("country_groups",):
        if geo.get(key):
            parts.append(", ".join(str(g) for g in geo[key]))
    # Every kind of place Meta sends, from regions to neighborhoods: a kind left
    # out here would read as "no location set".
    for value in geo.values():
        names = _names(value) if isinstance(value, list) else ""
        if names:
            parts.append(names)
    return "; ".join(parts)


def targeting_summary(targeting: Any) -> str | None:
    """An ad set's targeting as one sentence, in Meta's names."""
    t = _dict(targeting)
    if not t:
        return None
    parts = []
    places = _places(t.get("geo_locations"))
    if places:
        parts.append(f"Locations: {places}")
    low, high = t.get("age_min"), t.get("age_max")
    if low or high:
        parts.append(f"Age {low or 13} to {high or '65+'}" if high != 65 else f"Age {low or 13} to 65+")
    genders = [_GENDERS.get(g, str(g)) for g in t.get("genders") or []]
    if len(genders) == 1:
        parts.append(f"Only {genders[0]}")
    audiences = _names(t.get("custom_audiences"))
    if audiences:
        parts.append(f"Custom audiences: {audiences}")
    detailed = []
    for group in [t, *_dicts(t.get("flexible_spec"))]:
        names = ", ".join(filter(None, (
            _names(group.get(key)) for key in ("interests", "behaviors", "life_events", "work_positions",
                                               "industries", "income", "family_statuses")
        )))
        if names:
            detailed.append(names)
    if detailed:
        parts.append("Interests and behaviors: " + " AND ".join(detailed))
    platforms = [str(p) for p in t.get("publisher_platforms") or []]
    parts.append("Placements: " + (", ".join(platforms) if platforms else "chosen by Meta"))
    excluded = "; ".join(filter(None, (
        _places(t.get("excluded_geo_locations")), _names(t.get("excluded_custom_audiences")),
    )))
    if excluded:
        parts.append(f"Excluding: {excluded}")
    return ". ".join(parts) + "."


def _advantage_audience(targeting: Any) -> bool | None:
    value = _dict(_dict(targeting).get("targeting_automation")).get("advantage_audience")
    return None if value is None else bool(_num(value) if not isinstance(value, bool) else value)


_WINDOW_EVENTS = {"CLICK_THROUGH": "click", "VIEW_THROUGH": "view", "ENGAGED_VIDEO_VIEW": "engaged view"}


def _optimization_window(spec: Any) -> str | None:
    """``7-day click, 1-day view`` from an attribution_spec.

    Meta optimizes delivery on this window. It is not the one results are
    counted in (Insights' attribution_setting): an ad set that optimizes for
    clicks can only have 1-day click here, or nothing, while its results are
    reported with 7-day click and 1-day view.
    """
    parts = [
        f"{w.get('window_days')}-day {_WINDOW_EVENTS.get(str(w.get('event_type')), str(w.get('event_type')).lower())}"
        for w in _dicts(spec)
        if w.get("window_days")
    ]
    return ", ".join(parts) or None


def _ad_set_row(s: dict, currency: str | None, *, include_targeting: bool) -> dict:
    daily, lifetime = _budget(s.get("daily_budget"), currency), _budget(s.get("lifetime_budget"), currency)
    own_budget = bool(daily or lifetime)
    # Ad sets that share their budget report 0 left; the rest is on the campaign.
    shared = bool(_dict(s.get("campaign")).get("is_adset_budget_sharing_enabled"))
    learning = _dict(s.get("learning_stage_info"))
    row = {
        "ad_set_id": str(s.get("id") or ""),
        "name": s.get("name"),
        "campaign_id": str(s.get("campaign_id") or ""),
        "status": s.get("status"),
        "effective_status": s.get("effective_status"),
        "optimization_goal": s.get("optimization_goal"),
        "conversion_event": _dict(s.get("promoted_object")).get("custom_event_type"),
        "billing_event": s.get("billing_event"),
        "bid_strategy": s.get("bid_strategy"),
        "bid": _budget(s.get("bid_amount"), currency),
        "budget_level": "ad_set" if own_budget else "campaign",
        "daily_budget": daily,
        "lifetime_budget": lifetime,
        "budget_remaining": from_minor(s.get("budget_remaining"), currency) if own_budget and not shared else None,
        "start": _day(s.get("start_time")),
        "end": _day(s.get("end_time")),
        "destination": s.get("destination_type"),
        "optimization_window": _optimization_window(s.get("attribution_spec")),
        "learning_stage": learning.get("status"),
        "targeting_summary": targeting_summary(s.get("targeting")),
        "advantage_audience": _advantage_audience(s.get("targeting")),
        "issues": _issues(s),
    }
    if shared:
        row["shares_budget"] = "with the campaign's other ad sets; get_meta_campaigns shows what is left"
    if include_targeting:
        row["targeting"] = s.get("targeting")
    return row


def get_meta_ad_sets(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    campaign_id: str = "",
    include_archived: bool = False,
    include_targeting: bool = False,
) -> dict:
    campaign = _numeric_id("campaign_id", campaign_id)
    meta = account_meta(config, ad_account_id)
    account, currency = meta["ad_account_id"], meta["currency"]
    if campaign:
        _owned(config, account, campaign, "campaign")
    found = read_rows(config, f"{campaign or f'act_{account}'}/adsets",
                      _status_filter(include_archived, _AD_SET_STATUSES),
                      fields=_AD_SET_FIELDS, optional=_AD_SET_OPTIONAL, limit=100)
    rows = [_ad_set_row(s, currency, include_targeting=include_targeting) for s in found.rows
            if include_archived or s.get("effective_status") not in _GONE]

    insights = _account_insights(meta) + _issue_insight(rows, "ad set(s)")
    active = [r for r in rows if r["effective_status"] == "ACTIVE"]
    # FAIL is Meta's word for "learning limited" in this field.
    limited = [r for r in active if str(r["learning_stage"] or "").upper() in ("FAIL", "LEARNING_LIMITED")]
    if limited:
        insights.append(
            f"{len(limited)} active ad set(s) are learning limited (too few optimization events for Meta to "
            f"settle delivery): {_named(limited)}. Fewer, larger ad sets or a more frequent event help."
        )
    learning = [r for r in active if str(r["learning_stage"] or "").upper() == "LEARNING"]
    if learning:
        insights.append(
            f"{len(learning)} active ad set(s) are still in the learning phase: {_named(learning)}. Their cost "
            "per result is not stable yet, and larger edits restart the phase."
        )
    widened = [r for r in active if r["advantage_audience"]]
    if widened:
        insights.append(
            f"{len(widened)} active ad set(s) use Advantage+ audience, so Meta may go beyond the chosen ages, "
            f"genders and interests: {_named(widened)}."
        )
    result: dict[str, Any] = {
        "ad_account_id": account,
        "currency": currency,
        "ad_sets": rows,
        "total": len(rows),
        "insights": insights,
        "note": (
            "budget_level campaign means the campaign holds the budget and Meta spreads it over the ad sets. "
            "optimization_window is the window Meta optimizes delivery on, not the one results are counted in; "
            "that one is attribution_setting in get_meta_performance."
        ),
    }
    return _finish(result, found, "ad sets", "pass campaign_id")


def _review_reasons(feedback: Any) -> list[str]:
    """The reasons in ``ad_review_feedback``, which nests them by placement."""
    out: list[str] = []

    def walk(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, str(k))
        elif isinstance(value, list):
            for v in value:
                walk(v, key)
        elif value not in (None, ""):
            text = (f"{key}: {value}" if key else str(value))[:300]
            if text not in out:
                out.append(text)

    walk(feedback)
    return out[:10]


def _texts(*values: Any) -> list[str]:
    """Distinct texts, cut to a readable length."""
    out: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in out:
            out.append(text[:_MAX_COPY_CHARS] + ("…" if len(text) > _MAX_COPY_CHARS else ""))
    return out[:_MAX_COPY_VARIANTS]


def _creative(creative: Any) -> dict:
    """The ad copy, wherever this kind of creative keeps it."""
    c = _dict(creative)
    story, feed = _dict(c.get("object_story_spec")), _dict(c.get("asset_feed_spec"))
    link = _dict(story.get("link_data")) or _dict(story.get("template_data"))
    video, photo = _dict(story.get("video_data")), _dict(story.get("photo_data"))
    video_action = _dict(video.get("call_to_action"))

    def variants(key: str, name: str = "text") -> list:
        return [v.get(name) for v in _dicts(feed.get(key))]

    actions = [str(a) for a in feed.get("call_to_action_types") or []]
    return {
        "creative_id": str(c.get("id") or "") or None,
        "type": c.get("object_type"),
        "primary_texts": _texts(link.get("message"), video.get("message"), photo.get("caption"), c.get("body"),
                                *variants("bodies")),
        "headlines": _texts(link.get("name"), video.get("title"), c.get("title"), *variants("titles")),
        "descriptions": _texts(link.get("description"), video.get("link_description"), *variants("descriptions")),
        "links": _texts(link.get("link"), _dict(video_action.get("value")).get("link"), c.get("link_url"),
                        *variants("link_urls", "website_url")),
        "call_to_action": (_dict(link.get("call_to_action")).get("type") or video_action.get("type")
                           or c.get("call_to_action_type") or (actions[0] if actions else None)),
        "carousel_cards": len(_dicts(link.get("child_attachments"))) or None,
        "thumbnail_url": c.get("thumbnail_url"),
        "instagram_url": c.get("instagram_permalink_url"),
    }


def get_meta_ads(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    campaign_id: str = "",
    ad_set_id: str = "",
    include_copy: bool = False,
    include_archived: bool = False,
) -> dict:
    campaign, ad_set = _numeric_id("campaign_id", campaign_id), _numeric_id("ad_set_id", ad_set_id)
    if campaign and ad_set:
        raise ValueError("Pass campaign_id or ad_set_id, not both.")
    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    if campaign or ad_set:
        _owned(config, account, campaign or ad_set, "campaign" if campaign else "ad set")
    path = f"{campaign or ad_set or f'act_{account}'}/ads"
    params = _status_filter(include_archived, _AD_STATUSES)
    notes = []

    def read(creative: tuple[str, ...], limit: int):
        return read_rows(config, path, params, fields=_AD_FIELDS + creative, optional=_AD_OPTIONAL, limit=limit)

    if not include_copy:
        found = read((), 200)
    else:
        try:
            found = read((_CREATIVE_FIELDS,), 50)
        except MetaAdsApiError as exc:
            if exc.kind not in ("permission", "invalid_request"):
                raise
            found = read((_CREATIVE_BASICS,), 50)
            notes.append(
                "Meta did not hand out the page posts behind the ads (the token may lack access to the page), "
                "so links and some texts are missing."
            )
    rows = []
    for a in found.rows:
        if not include_archived and a.get("effective_status") in _GONE:
            continue
        row = {
            "ad_id": str(a.get("id") or ""),
            "name": a.get("name"),
            "campaign_id": str(a.get("campaign_id") or ""),
            "ad_set_id": str(a.get("adset_id") or ""),
            "status": a.get("status"),
            "effective_status": a.get("effective_status"),
            "review_feedback": _review_reasons(a.get("ad_review_feedback")),
            "issues": _issues(a),
            "created": _day(a.get("created_time")),
            "updated": _day(a.get("updated_time")),
        }
        if include_copy:
            row["creative"] = _creative(a.get("creative"))
        rows.append(row)

    insights = _account_insights(meta)
    rejected = [r for r in rows if r["effective_status"] == "DISAPPROVED"]
    if rejected:
        insights.append(
            f"{len(rejected)} ad(s) were rejected in review: "
            + "; ".join(f"{r['name']}" + (f" ({r['review_feedback'][0]})" if r["review_feedback"] else "")
                        for r in rejected[:_MAX_NAMED]) + "."
        )
    insights += _issue_insight(rows, "ad(s)")
    waiting = [r for r in rows if r["effective_status"] == "PENDING_REVIEW"]
    if waiting:
        insights.append(f"{len(waiting)} ad(s) are still in review: {_named(waiting)}.")
    result: dict[str, Any] = {"ad_account_id": account, "ads": rows, "total": len(rows), "insights": insights}
    if notes:
        result["notes"] = notes
    return _finish(result, found, "ads", "pass campaign_id or ad_set_id")


# ---------------------------------------------------------------------------
# Insights
# ---------------------------------------------------------------------------


def _today(time_zone: str | None) -> tuple[date, str]:
    """Today in the account's time zone, and the zone used."""
    from zoneinfo import ZoneInfo

    try:
        zone, name = ZoneInfo(str(time_zone or "")), str(time_zone)
    except (ValueError, OSError, KeyError):
        zone, name = timezone.utc, "UTC"
    return datetime.now(zone).date(), name


def _parse_date(value: str, *, default: date) -> date:
    if not value:
        return default
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"Invalid date '{value}': use YYYY-MM-DD (e.g. 2026-10-01).") from exc


def _months_back(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 - months
    year, month = divmod(index, 12)
    for last in (day.day, 30, 29, 28):
        try:
            return date(year, month + 1, last)
        except ValueError:
            continue
    raise AssertionError("unreachable")


def report_window(date_range_start: str, date_range_end: str, today: date) -> tuple[date, date]:
    """Days in the account's time zone; default the 30 days ending yesterday."""
    end = _parse_date(date_range_end, default=today - timedelta(days=1))
    start = _parse_date(date_range_start, default=end - timedelta(days=29))
    if start > end:
        raise ValueError("date_range_start must not be after date_range_end.")
    if end > today:
        raise ValueError("date_range_end cannot be in the future.")
    earliest = _months_back(today, REPORT_MONTHS)
    if start < earliest:
        raise ValueError(f"Meta keeps insights for {REPORT_MONTHS} months; the earliest start is {earliest.isoformat()}.")
    return start, end


def _action_counts(entries: Any) -> dict[str, float]:
    """action_type → value. The plain value is the ad set's own attribution setting."""
    out: dict[str, float] = {}
    for entry in _dicts(entries):
        number = _num(entry.get("value"))
        kind = str(entry.get("action_type") or "")
        if kind and number is not None and kind not in out:
            out[kind] = number
    return out


def _pick(counts: dict[str, float], types: tuple[str, ...]) -> tuple[str, float] | None:
    """The widest type present. Never a sum: wider types contain narrower ones."""
    return next(((t, counts[t]) for t in types if t in counts), None)


def _count(value: float) -> int | float:
    return int(value) if float(value).is_integer() else round(value, 2)


def _result_entries(entries: Any) -> list[tuple[str, float | None]]:
    """(what counts, value) pairs of ``results`` or ``cost_per_result``."""
    out = []
    for entry in _dicts(entries):
        kind = str(entry.get("indicator") or entry.get("action_type") or "").split(":", 1)[-1]
        value = _num(entry.get("value"))
        if value is None:
            values = _dicts(entry.get("values"))
            default = next((v for v in values if "default" in (v.get("attribution_windows") or [])), None)
            chosen = default or (values[0] if values else {})
            value = _num(chosen.get("value"))
        out.append((kind, value))
    return out


def _results(row: dict, spend: float) -> dict:
    """Meta's own "Results" of a row: how many, of what, at what cost."""
    entries = _result_entries(row.get("results"))
    if not entries:
        return {"results": None, "result_type": None, "cost_per_result": None}
    if len(entries) > 1:
        # Different goals under one row: there is no single number to give.
        return {
            "results": None,
            "result_type": "several",
            "cost_per_result": None,
            "results_by_type": [{"result_type": k, "results": _count(v or 0)} for k, v in entries],
        }
    kind, value = entries[0]
    results = _count(value or 0)
    costs = [v for _, v in _result_entries(row.get("cost_per_result")) if v is not None]
    cost = round(costs[0], 2) if costs else None
    if cost is None and results and kind not in ("reach", "impressions"):
        # Reach and impressions are priced per thousand; Meta's own figure or none.
        cost = round(spend / results, 2)
    return {"results": results, "result_type": kind or None, "cost_per_result": cost}


def _metrics(row: dict, used: dict[str, set[str]], *, off_meta: bool = True) -> dict:
    """One insights row as figures; ``used`` collects the action type behind each.

    ``off_meta`` false: Meta leaves website and app events out of this
    breakdown, so an absent conversion is unknown, not zero.
    """
    impressions = int(_num(row.get("impressions")) or 0)
    clicks = int(_num(row.get("clicks")) or 0)
    link_clicks = int(_num(row.get("inline_link_clicks")) or 0)
    spend = round(_num(row.get("spend")) or 0.0, 2)
    reach = _num(row.get("reach"))
    frequency = _num(row.get("frequency"))
    out: dict[str, Any] = {
        "spend": spend,
        "impressions": impressions,
        "reach": int(reach) if reach else None,
        "frequency": round(frequency, 2) if frequency else None,
        "link_clicks": link_clicks,
        "link_ctr": round(link_clicks / impressions, 4) if impressions else None,
        "cost_per_link_click": round(spend / link_clicks, 2) if link_clicks else None,
        "clicks_all": clicks,
        "cpm": round(spend / impressions * 1000, 2) if impressions else None,
    }
    out.update(_results(row, spend))
    counts, values = _action_counts(row.get("actions")), _action_counts(row.get("action_values"))
    for name, types in _ACTIONS.items():
        picked = _pick(counts, types)
        if picked is None:
            if name in _ALWAYS_SHOWN:
                out[name] = 0 if off_meta else None
            continue
        kind, number = picked
        used.setdefault(name, set()).add(kind)
        out[name] = _count(number)
        if name == "purchases":
            value = values.get(kind)
            out["cost_per_purchase"] = round(spend / number, 2) if number else None
            out["purchase_value"] = round(value, 2) if value is not None else None
            out["purchase_roas"] = round(value / spend, 2) if value is not None and spend else None
        elif name in ("leads", "registrations"):
            out["cost_per_lead" if name == "leads" else "cost_per_registration"] = (
                round(spend / number, 2) if number else None
            )
    custom = [(k, v) for k, v in counts.items() if k.startswith(_CUSTOM_CONVERSION)]
    if custom:
        custom.sort(key=lambda item: -item[1])
        out["custom_conversions"] = [
            {"custom_conversion_id": k.removeprefix(_CUSTOM_CONVERSION), "count": _count(v)} for k, v in custom[:_MAX_CUSTOM]
        ]
    return out


def _converted(row: dict) -> bool:
    return bool(
        row.get("results") or row.get("purchases") or row.get("leads") or row.get("registrations")
        or row.get("custom_conversions") or any(r["results"] for r in row.get("results_by_type") or [])
    )


def _campaign_statuses(config: AdLoopConfig, account: str) -> dict[str, str]:
    """campaign id → effective status; empty when Meta does not answer."""
    try:
        found = read_rows(config, f"act_{account}/campaigns", _status_filter(True, _CAMPAIGN_STATUSES),
                          fields=("id", "effective_status"), limit=500)
    except MetaAdsApiError as exc:
        if exc.kind == "rate_limited":
            raise
        return {}
    return {str(c.get("id")): str(c.get("effective_status") or "") for c in found.rows}


def _placement_insight(rows: list[dict], spend: float, currency: str | None) -> list[str]:
    network = [r for r in rows if r.get("publisher_platform") == "audience_network"]
    outside = round(sum(r["spend"] for r in network), 2)
    if not outside or not spend:
        return []
    return [
        f"{outside} {currency} ({round(outside / spend * 100)}% of the spend) ran on the Audience Network (other "
        "apps and sites). Taps there are often accidental: judge it by results, not by click-through rate."
    ]


def get_meta_performance(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    level: str = "campaign",
    date_range_start: str = "",
    date_range_end: str = "",
    breakdown: str = "",
    campaign_id: str = "",
    ad_set_id: str = "",
    compact: bool = False,
) -> dict:
    level = (level or "campaign").strip().lower()
    breakdown = (breakdown or "").strip().lower()
    _check_choice("level", level, _LEVELS)
    if breakdown:
        _check_choice("breakdown", breakdown, _BREAKDOWNS)
    campaign, ad_set = _numeric_id("campaign_id", campaign_id), _numeric_id("ad_set_id", ad_set_id)
    if campaign and ad_set:
        raise ValueError("Pass campaign_id or ad_set_id, not both.")
    if (campaign or ad_set) and level == "account":
        raise ValueError("campaign_id and ad_set_id narrow campaign, ad_set and ad reports; the account level "
                         "covers the whole account.")
    if ad_set and level == "campaign":
        raise ValueError("ad_set_id narrows ad_set and ad reports.")
    meta = account_meta(config, ad_account_id)
    account, currency = meta["ad_account_id"], meta["currency"]
    today, zone = _today(meta["time_zone"])
    start, end = report_window(date_range_start, date_range_end, today)
    if campaign or ad_set:
        _owned(config, account, campaign or ad_set, "campaign" if campaign else "ad set")
    path = campaign or ad_set or f"act_{account}"

    window = {
        "time_range": {"since": start.isoformat(), "until": end.isoformat()},
        # Results and attribution_setting follow each ad set's own setting, as in Ads Manager.
        "use_unified_attribution_setting": "true",
    }
    params: dict[str, Any] = dict(window, level=_LEVELS[level], sort=["spend_descending"])
    if breakdown == "date":
        params["time_increment"] = 1
    elif breakdown:
        params["breakdowns"] = ",".join(_BREAKDOWNS[breakdown])
    optional = _METRIC_OPTIONAL + (_RANKINGS if level == "ad" and not breakdown else ())
    found = read_rows(config, path, params, fields=(*_LEVEL_FIELDS[level], *_METRIC_FIELDS), optional=optional,
                      limit=500, max_rows=MAX_REPORT_ROWS, pages=insight_pages)

    # Meta sends no website or app events per region.
    off_meta = breakdown != "region"
    used: dict[str, set[str]] = {}
    statuses = _campaign_statuses(config, account) if level == "campaign" and not breakdown and found.rows else {}
    rows = []
    for raw in found.rows:
        row: dict[str, Any] = {"date": raw.get("date_start")} if breakdown == "date" else {}
        for dimension in _BREAKDOWNS.get(breakdown, ()):
            row[dimension] = raw.get(dimension)
        for name in _LEVEL_FIELDS[level]:
            row[_FIELD_NAMES.get(name, name)] = raw.get(name)
        if level == "account":
            row["ad_account_id"] = account
        if statuses.get(str(raw.get("campaign_id"))):
            row["campaign_status"] = statuses[str(raw.get("campaign_id"))]
        row.update(_metrics(raw, used, off_meta=off_meta))
        if raw.get("attribution_setting"):  # "na" where nothing is attributed
            row["attribution_setting"] = raw["attribution_setting"]
        for name in _RANKINGS:
            if raw.get(name) and raw[name] != "UNKNOWN":
                row[name] = raw[name]
        rows.append(row)
    # Meta also lists campaigns and ads that did nothing in the window.
    read = len(rows)
    rows = [r for r in rows if r["spend"] or r["impressions"] or r["clicks_all"] or _converted(r)]
    idle = read - len(rows)
    by_spend = all(a["spend"] >= b["spend"] for a, b in zip(rows, rows[1:]))
    rows.sort(key=(lambda r: (r["date"] or "", -r["spend"])) if breakdown == "date" else lambda r: -r["spend"])

    totals = _report_totals(config, path, window, rows, used, whole=level == "account" and not breakdown)
    totals["currency"] = currency

    notes = []
    if found.refused_fields:
        notes.append(_refused_note(found.refused_fields))
    if idle and level != "account":
        notes.append(f"{idle} row(s) without any delivery in this window are left out.")
    if not off_meta:
        notes.append("Meta reports no website or app events per region: an empty conversion figure is unknown, not zero.")
    if breakdown == "date":
        notes.append("Reach per day counts the people reached that day; days do not add up to the total reach.")
    elif breakdown and start < _months_back(today, _BREAKDOWN_REACH_MONTHS):
        notes.append(f"Meta gives no reach in breakdowns that start more than {_BREAKDOWN_REACH_MONTHS} months ago.")
    if today - end <= timedelta(days=28):
        notes.append("Meta still adds conversions to recent days; figures settle after 28 days.")
    mixed_types = [name for name, types in used.items() if len(types) > 1]
    if mixed_types:
        notes.append("Rows count different action types for: " + ", ".join(mixed_types) + " (see action_types).")
    attribution = sorted({str(r["attribution_setting"]) for r in rows if r.get("attribution_setting")} - {"na"})

    result: dict[str, Any] = {
        "ad_account_id": account,
        "level": level,
        "breakdown": breakdown or None,
        "date_range": {"start": start.isoformat(), "end": end.isoformat(), "time_zone": zone},
        "currency": currency,
        "totals": totals,
        "insights": _account_insights(meta)
        + _performance_insights(rows, totals, level, breakdown, currency, attribution, found.truncated),
        "attribution_settings": attribution,
        "action_types": {name: sorted(types) for name, types in used.items()},
        "note": (
            "results is what each ad set optimizes for, counted by Meta; result_type and action_types name the "
            "event behind each figure. purchases, leads and results overlap, so they are not added together. "
            "link_clicks are clicks to a destination, clicks_all every click on the ad. link_ctr is a fraction. "
            + _SEPARATE
        ),
    }
    # How many rows Meta holds is not known once reading stops.
    result["total_rows"] = None if found.truncated else len(rows)
    if notes:
        result["notes"] = notes
    token_note = _token_note(config)
    if token_note:
        result["token_note"] = token_note
    if found.truncated:
        result.update(
            truncated=True,
            truncated_note=(
                (f"These are the {len(rows)} rows with the most spend" if by_spend
                 else f"These are the first {len(rows)} rows Meta returned")
                + "; there are more. Totals cover all of them, insights these only. For the others, pass "
                "campaign_id or ad_set_id, a shorter date range or a higher level, or drop the breakdown."
            ),
        )
    if compact:
        top = sorted(rows, key=lambda r: -r["spend"])
        result.update(compact=True, rows_top_spend=top[:10],
                      zero_result_spenders=[r for r in top if r["spend"] > 0 and not _converted(r)][:10]
                      if not breakdown else [])
    else:
        result["rows"] = rows
    return result


def _report_totals(
    config: AdLoopConfig, path: str, window: dict, rows: list[dict], used: dict[str, set[str]], *, whole: bool,
) -> dict:
    """The window's figures as Meta adds them up.

    Asked for separately: reach cannot be summed over rows, and the rows may
    be cut. ``whole``: the report's only row already is the total.
    """
    if whole or not rows:
        source = rows[0] if rows else _metrics({}, {})
        return {k: v for k, v in source.items() if k not in ("ad_account_id", "attribution_setting")}
    found = read_rows(config, path, dict(window), fields=_METRIC_FIELDS, optional=_METRIC_OPTIONAL, limit=10,
                      max_rows=1, pages=insight_pages)
    return _metrics(found.rows[0] if found.rows else {}, used)


def _performance_insights(
    rows: list[dict], totals: dict, level: str, breakdown: str, currency: str | None, attribution: list[str],
    truncated: bool,
) -> list[str]:
    if not rows:
        return ["No delivery in this window."]
    out = []
    what = level.replace("_", " ") + "(s)"
    name_key = _NAME_KEY.get(level)
    if name_key and not breakdown:
        zero = [r for r in rows if r["spend"] > 0 and not _converted(r)]
        # Without Meta's own results a traffic or awareness campaign has nothing to show here.
        missing = "a result" if any(r["result_type"] for r in rows) else "a purchase, lead or registration"
        if zero and (_converted(totals) or any(_converted(r) for r in rows)):
            out.append(
                f"{len(zero)} {what} spent {round(sum(r['spend'] for r in zero), 2)} {currency} without {missing}: "
                f"{_named(zero, name_key)}."
            )
        stopped = [r for r in rows if r["spend"] > 0 and r.get("campaign_status") in _GONE | {"PAUSED"}]
        if stopped:
            out.append(f"{len(stopped)} campaign(s) spent in this window but are paused or archived now.")
        worn = [r for r in rows if (r.get("frequency") or 0) >= _HIGH_FREQUENCY]
        if worn:
            out.append(
                f"{len(worn)} {what} reached each person {_HIGH_FREQUENCY} or more times on average: "
                f"{_named(worn, name_key, 'frequency')}. The audience may be small for the budget, or the ads "
                "need fresh creative."
            )
    if level == "ad" and not breakdown:
        weak = [r for r in rows if any(str(r.get(k) or "").startswith("BELOW_AVERAGE") for k in _RANKINGS)]
        if weak:
            out.append(
                f"{len(weak)} ad(s) rank below average against ads competing for the same audience: "
                f"{_named(weak, 'ad_name')}."
            )
    if len(attribution) > 1:
        out.append(
            "The rows use different attribution settings (" + ", ".join(attribution) + "), so their results are "
            "not directly comparable."
        )
    if breakdown == "placement":
        out += _placement_insight(rows, totals["spend"], currency)
    if totals["spend"] > 0 and not _converted(totals) and not any(_converted(r) for r in rows):
        out.append(
            "No results, purchases or leads in this window. If the goal is conversions, check in Meta's Events "
            "Manager that the pixel or Conversions API receives them."
        )
    if truncated:
        out.append("Not every row was read (see truncated_note).")
    return out
