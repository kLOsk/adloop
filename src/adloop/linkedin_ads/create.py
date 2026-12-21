"""LinkedIn Ads creation: campaign groups, campaigns and ads, all as drafts.

Everything is created in LinkedIn's DRAFT state: a draft never delivers.
``enable_linkedin_entity`` launches it after review (a double
confirmation), the ad, the campaign and its group each on its own.

The Marketing API has no validate-only mode for creates either, so the dry
run re-reads the parent (group or campaign) and re-runs the caps; LinkedIn
validates the request itself when it is applied. Request shapes were
confirmed on a live ad account (December 2026): a group, Sponsored Content
and text-ad campaigns, a lead generation campaign, an ad from a company
page post, a text ad and an ad opening a lead form.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import TYPE_CHECKING, Any

from adloop.linkedin_ads.client import li_get, urn, urn_id
from adloop.linkedin_ads.read import _money, account_meta
from adloop.linkedin_ads.write import (
    _amount,
    _blocked,
    _end_of_day_ms,
    _money_value,
    _parse_day,
    _store,
    _validation_error,
    fetch,
    li_create,
    total_budget_refusal,
    total_per_day,
)

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig
    from adloop.safety.preview import ChangePlan

OPERATIONS = ("linkedin_create_campaign_group", "linkedin_create_campaign", "linkedin_create_ad")

OBJECTIVES = {
    "brand_awareness": "BRAND_AWARENESS",
    "website_visits": "WEBSITE_VISIT",
    "engagement": "ENGAGEMENT",
    "lead_generation": "LEAD_GENERATION",
    "website_conversions": "WEBSITE_CONVERSION",
    "video_views": "VIDEO_VIEW",
}
# Automated bidding per objective (Maximum delivery in Campaign Manager).
AUTO_TARGET = {
    "BRAND_AWARENESS": "MAX_IMPRESSION",
    "WEBSITE_VISIT": "MAX_CLICK",
    "ENGAGEMENT": "MAX_CLICK",
    "LEAD_GENERATION": "MAX_LEAD",
    "WEBSITE_CONVERSION": "MAX_CONVERSION",
    "VIDEO_VIEW": "MAX_VIDEO_VIEW",
}
# ad_format → (campaign type, campaign format)
FORMATS = {
    "single_image": ("SPONSORED_UPDATES", "STANDARD_UPDATE"),
    "video": ("SPONSORED_UPDATES", "SINGLE_VIDEO"),
    "carousel": ("SPONSORED_UPDATES", "CAROUSEL"),
    "document": ("SPONSORED_UPDATES", "SPONSORED_UPDATE_NATIVE_DOCUMENT"),
    "text_ad": ("TEXT_AD", None),
}
BIDDING = ("automated", "manual", "target_cost")
CTA_LABELS = (
    "APPLY", "DOWNLOAD", "VIEW_QUOTE", "LEARN_MORE", "SIGN_UP", "SUBSCRIBE",
    "REGISTER", "JOIN", "ATTEND", "REQUEST_DEMO",
)
# The country of the interface locale when only a language is given.
_DEFAULT_COUNTRY = {"de": "DE", "en": "US", "fr": "FR", "es": "ES", "it": "IT", "nl": "NL", "pt": "BR", "pl": "PL"}
_LANGUAGE_NAMES = {"de": "German", "fr": "French", "es": "Spanish", "it": "Italian", "nl": "Dutch",
                   "pt": "Portuguese", "pl": "Polish"}
_POST = re.compile(r"urn:li:(share|ugcPost):(\d+)")
_TEXT_HEADLINE_MAX = 25
_TEXT_DESCRIPTION_MAX = 75
_DRAFT_NOTE = "Created as a draft: nothing runs until you launch it."
# What the card shows for the request's identifiers.
_OBJECTIVE_LABELS = {
    "brand_awareness": "Brand awareness", "website_visits": "Website visits", "engagement": "Engagement",
    "lead_generation": "Lead generation", "website_conversions": "Website conversions", "video_views": "Video views",
}
_FORMAT_LABELS = {
    "single_image": "Single image", "video": "Video", "carousel": "Carousel", "document": "Document", "text_ad": "Text ad",
}
_AUTO_LABELS = {
    "MAX_IMPRESSION": "most impressions", "MAX_CLICK": "most clicks", "MAX_LEAD": "most leads",
    "MAX_CONVERSION": "most conversions", "MAX_VIDEO_VIEW": "most video views",
}


def _start_ms(start_date: str) -> tuple[int, str]:
    """A start in the future: the given UTC day (or today), at least a few minutes from now."""
    soon = datetime.now(timezone.utc) + timedelta(minutes=10)
    if start_date:
        day = _parse_day(start_date, "start_date")
        moment = max(datetime.combine(day, time(0, 0), tzinfo=timezone.utc), soon)
    else:
        moment = soon
    return int(moment.timestamp() * 1000), moment.date().isoformat()


def _locale(language: str, country: str) -> tuple[dict, str]:
    language = (language or "en").strip().lower()
    country = (country or _DEFAULT_COUNTRY.get(language, "")).strip().upper()
    if not re.fullmatch(r"[a-z]{2}", language) or not re.fullmatch(r"[A-Z]{2}", country):
        raise ValueError("language must be a two-letter code (de, en) and country one too (DE, US).")
    return {"country": country, "language": language}, f"urn:li:locale:{language}_{country}"


def _created_id(headers: dict) -> str:
    for key, value in (headers or {}).items():
        if key.lower() in ("x-restli-id", "x-linkedin-id"):
            return str(value)
    return ""


# ---------------------------------------------------------------------------
# Campaign groups
# ---------------------------------------------------------------------------


def draft_linkedin_campaign_group(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    name: str = "",
    start_date: str = "",
    end_date: str = "",
    total_budget: float | None = None,
) -> dict:
    """Draft a new campaign group (created as a draft)."""
    operation = "linkedin_create_campaign_group"
    blocked = _blocked(operation, config)
    if blocked:
        return blocked
    errors: list[str] = []
    name = (name or "").strip()
    if not name:
        errors.append("name is required")
    total = _amount(total_budget, "total_budget", errors)
    if total is not None and not end_date:
        errors.append("LinkedIn needs an end date with a group total budget: give end_date as well.")
    try:
        start_ms, start_day = _start_ms(start_date)
        end_day = _parse_day(end_date, "end_date") if end_date else None
    except ValueError as exc:
        return _validation_error([str(exc)])
    if end_day is not None and end_day.isoformat() < start_day:
        errors.append(f"end_date {end_day.isoformat()} is before the start ({start_day}).")
    if errors:
        return _validation_error(errors)

    meta = account_meta(config, ad_account_id)
    account = str(meta["ad_account_id"])
    currency = str(meta.get("currency") or "")
    schedule: dict[str, Any] = {"start": start_ms}
    if end_day is not None:
        schedule["end"] = _end_of_day_ms(end_day)
    body: dict[str, Any] = {
        "account": urn("sponsoredAccount", account),
        "name": name,
        "status": "DRAFT",
        "runSchedule": schedule,
    }
    if total is not None:
        body["totalBudget"] = _money_value(total, currency)
    changes = {
        "entity_name": name,
        "ad_account": f"{meta.get('name')} ({account})",
        "status_on_create": "DRAFT",
        "start_date": start_day,
        "end_date": end_day.isoformat() if end_day else "none",
        "total_budget": total,
        "currency": currency,
    }
    warnings = [_DRAFT_NOTE]
    if meta.get("serving_statuses"):
        warnings.append("The ad account has serving holds: " + ", ".join(meta["serving_statuses"]) + ".")
    return _store(operation, "campaign_group", "", account, changes, {"ad_account_id": account, "body": body},
                  warnings=warnings)


# ---------------------------------------------------------------------------
# Campaigns
# ---------------------------------------------------------------------------


def draft_linkedin_campaign(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    campaign_group_id: str = "",
    name: str = "",
    objective: str = "",
    ad_format: str = "single_image",
    targeting: dict | None = None,
    exclude: dict | None = None,
    language: str = "en",
    country: str = "",
    daily_budget: float | None = None,
    total_budget: float | None = None,
    bidding: str = "automated",
    bid: float | None = None,
    cost_type: str = "",
    start_date: str = "",
    end_date: str = "",
    audience_network: bool = False,
    audience_expansion: bool = False,
    organization_id: str = "",
) -> dict:
    """Draft a new campaign with targeting, budget and bidding (created as a draft)."""
    from adloop.linkedin_ads.planning import _criteria
    from adloop.safety.guards import SafetyViolation, check_budget_cap

    operation = "linkedin_create_campaign"
    blocked = _blocked(operation, config)
    if blocked:
        return blocked
    errors: list[str] = []
    group_id = urn_id(str(campaign_group_id or "").strip())
    name = (name or "").strip()
    objective_key = (objective or "").strip().lower()
    ad_format = (ad_format or "single_image").strip().lower()
    bidding = (bidding or "automated").strip().lower()
    if not group_id.isdigit():
        errors.append("campaign_group_id must be the numeric id from get_linkedin_campaign_groups (or a group drafted first)")
    if not name:
        errors.append("name is required")
    if objective_key not in OBJECTIVES:
        errors.append(f"objective must be one of {sorted(OBJECTIVES)}, got '{objective}'")
    if ad_format not in FORMATS:
        errors.append(f"ad_format must be one of {sorted(FORMATS)}, got '{ad_format}'")
    if bidding not in BIDDING:
        errors.append(f"bidding must be one of {list(BIDDING)}, got '{bidding}'")
    daily = _amount(daily_budget, "daily_budget", errors)
    total = _amount(total_budget, "total_budget", errors)
    bid_amount = _amount(bid, "bid", errors)
    if daily is None and total is None:
        errors.append("Give daily_budget (and optionally total_budget), or total_budget with an end_date.")
    if daily is None and total is not None and not end_date:
        errors.append("A campaign with only a total budget needs an end_date.")
    if errors:
        return _validation_error(errors)

    objective_type = OBJECTIVES[objective_key]
    campaign_type, campaign_format = FORMATS[ad_format]
    if ad_format == "text_ad" and objective_type not in ("WEBSITE_VISIT", "BRAND_AWARENESS"):
        errors.append("Text ads run with the website_visits or brand_awareness objective.")
    if ad_format == "text_ad" and bidding != "manual":
        errors.append("Text ads use manual bidding: give bidding='manual' and a bid.")
    if objective_type == "VIDEO_VIEW" and ad_format != "video":
        errors.append("The video_views objective needs ad_format='video'.")
    if bidding in ("manual", "target_cost") and bid_amount is None:
        errors.append(f"bidding='{bidding}' needs a bid in the account currency.")
    if bidding == "automated" and bid_amount is not None:
        errors.append("Automated bidding sets the bid itself: leave bid out, or use bidding='manual'.")
    if bidding == "target_cost" and objective_type not in ("WEBSITE_VISIT", "ENGAGEMENT"):
        errors.append("Target cost bidding is offered for website_visits and engagement.")
    if errors:
        return _validation_error(errors)
    if daily is not None:
        try:
            check_budget_cap(daily, config.safety)
        except SafetyViolation as e:
            return {"error": str(e)}

    try:
        locale, locale_urn = _locale(language, country)
        start_ms, start_day = _start_ms(start_date)
        end_day = _parse_day(end_date, "end_date") if end_date else None
        include = dict(targeting or {})
        language_added = not any(k in include for k in ("languages", "interfaceLocales"))
        if language_added:
            # LinkedIn requires one interface language per campaign (it
            # refuses several): members whose LinkedIn is set to another
            # language need a campaign of their own, which the card says.
            include["languages"] = [locale_urn]
        criteria = _criteria(None, include, exclude or {}, config)
    except ValueError as exc:
        return _validation_error([str(exc)])
    if end_day is not None and end_day.isoformat() < start_day:
        return _validation_error([f"end_date {end_day.isoformat()} is before the start ({start_day})."])

    meta = account_meta(config, ad_account_id)
    account = str(meta["ad_account_id"])
    currency = str(meta.get("currency") or "")
    group = fetch(config, account, "campaign_group", group_id)
    if group is None:
        return {"error": f"LinkedIn campaign group {group_id} was not found in ad account {account}."}
    if str(group.get("status")) in {"ARCHIVED", "CANCELED", "PENDING_DELETION", "REMOVED"}:
        return {"error": f"The campaign group is {group.get('status')}; choose another one."}

    associated = None
    if campaign_type == "SPONSORED_UPDATES":
        owner = str(organization_id or meta.get("owner") or "")
        if owner.isdigit():
            owner = urn("organization", owner)
        if not owner.startswith("urn:li:organization:"):
            return {"error": "Sponsored Content runs under a company page: give organization_id (the page's numeric id)."}
        associated = owner

    if bidding == "automated":
        target_type, costs = AUTO_TARGET[objective_type], "CPM"
    elif bidding == "target_cost":
        target_type, costs = "TARGET_COST_PER_CLICK", "CPC"
    else:
        target_type = "NONE"
        costs = (cost_type or ("CPM" if objective_type == "BRAND_AWARENESS" else "CPC")).strip().upper()
        if costs not in ("CPC", "CPM"):
            return _validation_error(["cost_type must be CPC or CPM"])

    schedule: dict[str, Any] = {"start": start_ms}
    if end_day is not None:
        schedule["end"] = _end_of_day_ms(end_day)
    # Without a daily budget the total budget is what LinkedIn spends from,
    # so its share per day counts against the daily cap.
    per_day = None
    if daily is None and total is not None:
        per_day = total_per_day(total, start_ms, schedule.get("end"))
        if refusal := total_budget_refusal(per_day, config):
            return {"error": refusal}
    body: dict[str, Any] = {
        "account": urn("sponsoredAccount", account),
        "campaignGroup": urn("sponsoredCampaignGroup", group_id),
        "name": name,
        "type": campaign_type,
        "objectiveType": objective_type,
        "costType": costs,
        "optimizationTargetType": target_type,
        "unitCost": _money_value(bid_amount or 0.0, currency),
        "status": "DRAFT",
        # LinkedIn doesn't allow political ads; the declaration is required.
        "politicalIntent": "NOT_POLITICAL",
        "locale": locale,
        "offsiteDeliveryEnabled": bool(audience_network),
        "audienceExpansionEnabled": bool(audience_expansion),
        "runSchedule": schedule,
        "targetingCriteria": criteria,
    }
    if campaign_format:
        body["format"] = campaign_format
    if associated:
        body["associatedEntity"] = associated
    if daily is not None:
        body["dailyBudget"] = _money_value(daily, currency)
    if total is not None:
        body["totalBudget"] = _money_value(total, currency)

    from adloop.linkedin_ads.targeting import _groups, describe, resolve_values

    include_groups, excluded = _groups(criteria)
    values = [v for g in include_groups for vs in g.values() for v in vs] + [v for vs in excluded.values() for v in vs]
    try:
        names, _note = resolve_values(config, values)
    except Exception:  # names are a courtesy; the URNs are what LinkedIn gets
        names = {}
    targeting_text = describe(include_groups, excluded, names)

    changes = {
        "entity_name": name,
        "ad_account": f"{meta.get('name')} ({account})",
        "campaign_group": f"{group.get('name')} ({group_id})",
        "status_on_create": "DRAFT",
        "objective": _OBJECTIVE_LABELS[objective_key],
        "ad_format": _FORMAT_LABELS[ad_format],
        "bidding": {"automated": f"Automated ({_AUTO_LABELS.get(target_type, target_type)})",
                    "manual": f"Manual {costs} bid", "target_cost": "Target cost per click"}[bidding],
        "bid": bid_amount,
        "daily_budget": daily,
        "total_budget": total,
        "daily_equivalent": per_day,
        "currency": currency,
        "start_date": start_day,
        "end_date": end_day.isoformat() if end_day else "none",
        "locale": f"{locale['language']}_{locale['country']}",
        "targeting": targeting_text,
        "audience_network": bool(audience_network),
        "audience_expansion": bool(audience_expansion),
        "political_ads": "declared as not political",
    }
    warnings = [_DRAFT_NOTE]
    if daily is not None:
        warnings.append(f"LinkedIn may spend up to 150 % of the daily budget on a strong day (up to {round(daily * 1.5, 2)} {currency}).")
    if language_added and locale["language"] != "en":
        warnings.append(
            f"LinkedIn reaches only members whose LinkedIn is set to {_LANGUAGE_NAMES.get(locale['language'], locale['language'])}; one campaign "
            "can target one LinkedIn language. Many members use LinkedIn in English: reaching them needs a "
            "second campaign with English ads."
        )
    if objective_type == "WEBSITE_CONVERSION":
        warnings.append("Attach a conversion to the campaign in Campaign Manager before launching it: LinkedIn won't activate it without one.")
    if objective_type == "LEAD_GENERATION":
        warnings.append("Its ads need a lead form: pick an existing one or create one before drafting the ads.")
    if audience_network:
        warnings.append("The LinkedIn Audience Network is on: ads also show in partner apps and sites.")
    if audience_expansion:
        warnings.append("Audience expansion is on: LinkedIn also reaches people similar to the targeting.")
    if group.get("status") != "ACTIVE":
        warnings.append(f"The group '{group.get('name')}' is {group.get('status')}; it must be active too before anything delivers.")
    payload = {"ad_account_id": account, "body": body, "campaign_group_id": group_id, "daily": daily,
               "total_per_day": per_day}
    return _store(operation, "campaign", "", account, changes, payload, warnings=warnings)


# ---------------------------------------------------------------------------
# Ads (creatives)
# ---------------------------------------------------------------------------


def _post_urn(post: str) -> str | None:
    match = _POST.search(str(post or ""))
    return f"urn:li:{match.group(1)}:{match.group(2)}" if match else None


def draft_linkedin_ad(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    campaign_id: str = "",
    name: str = "",
    post: str = "",
    headline: str = "",
    description: str = "",
    landing_page: str = "",
    lead_form_id: str = "",
    call_to_action: str = "LEARN_MORE",
) -> dict:
    """Draft an ad: a company page post as Sponsored Content, a text ad, or a post that opens a lead form."""
    operation = "linkedin_create_ad"
    blocked = _blocked(operation, config)
    if blocked:
        return blocked
    campaign_id = urn_id(str(campaign_id or "").strip())
    if not campaign_id.isdigit():
        return _validation_error(["campaign_id must be the numeric id from get_linkedin_campaigns (or a campaign drafted first)"])
    meta = account_meta(config, ad_account_id)
    account = str(meta["ad_account_id"])
    campaign = fetch(config, account, "campaign", campaign_id)
    if campaign is None:
        return {"error": f"LinkedIn campaign {campaign_id} was not found in ad account {account}."}
    if str(campaign.get("status")) in {"ARCHIVED", "COMPLETED", "CANCELED", "PENDING_DELETION", "REMOVED"}:
        return {"error": f"The campaign is {campaign.get('status')}; ads can't be added any more."}

    errors: list[str] = []
    warnings: list[str] = [_DRAFT_NOTE]
    body: dict[str, Any] = {"campaign": urn("sponsoredCampaign", campaign_id), "intendedStatus": "DRAFT"}
    if name.strip():
        body["name"] = name.strip()
    changes: dict[str, Any] = {
        "entity_name": name.strip() or "(LinkedIn names it)",
        "ad_account": f"{meta.get('name')} ({account})",
        "campaign": f"{campaign.get('name')} ({campaign_id})",
        "status_on_create": "DRAFT",
    }

    if campaign.get("type") == "TEXT_AD":
        headline, description, landing_page = headline.strip(), description.strip(), landing_page.strip()
        if not headline or len(headline) > _TEXT_HEADLINE_MAX:
            errors.append(f"headline is required, at most {_TEXT_HEADLINE_MAX} characters (has {len(headline)})")
        if not description or len(description) > _TEXT_DESCRIPTION_MAX:
            errors.append(f"description is required, at most {_TEXT_DESCRIPTION_MAX} characters (has {len(description)})")
        if not landing_page:
            errors.append("landing_page is required")
        else:
            from adloop.microsoft_ads.manage._common import _check_url

            _check_url(landing_page, errors, warnings, field="landing_page")
        if post or lead_form_id:
            errors.append("A text ad has no post and no lead form: give headline, description and landing_page.")
        if errors:
            return _validation_error(errors)
        body["content"] = {"textAd": {"headline": headline, "description": description, "landingPage": landing_page}}
        changes.update({"ad_type": "Text ad", "headline": headline, "description": description, "landing_page": landing_page})
    else:
        post_urn = _post_urn(post)
        if not post_urn:
            errors.append(
                "post must be the company page post to promote, as urn:li:share:<id> or urn:li:ugcPost:<id> "
                "(or a link that contains one). Links with urn:li:activity can't be used: open the post's menu "
                "on the company page and copy its embed code or link, which names the share or ugcPost."
            )
        if headline or description or landing_page:
            errors.append("Sponsored Content takes its text and link from the post: leave headline, description and landing_page out.")
        if str(campaign.get("objectiveType")) == "LEAD_GENERATION":
            form_id = urn_id(str(lead_form_id or "").strip())
            label = (call_to_action or "LEARN_MORE").strip().upper()
            if not form_id.isdigit():
                errors.append("A lead generation campaign's ad needs lead_form_id (get_linkedin_lead_forms or draft_linkedin_lead_form).")
            if label not in CTA_LABELS:
                errors.append(f"call_to_action must be one of {list(CTA_LABELS)}")
            if not errors:
                body["leadgenCallToAction"] = {"destination": urn("adForm", form_id), "label": label}
                changes.update({"lead_form_id": form_id, "call_to_action": label.replace("_", " ").capitalize()})
        elif lead_form_id:
            errors.append("Lead forms run in campaigns with the lead_generation objective.")
        if errors:
            return _validation_error(errors)
        body["content"] = {"reference": post_urn}
        changes.update({"ad_type": "Sponsored Content", "post": post_urn})
        warnings.append("LinkedIn checks the post when the ad is created: it must be a post of the campaign's company page.")

    payload = {"ad_account_id": account, "body": body, "campaign_id": campaign_id}
    return _store(operation, "creative", "", account, changes, payload, warnings=warnings)


# ---------------------------------------------------------------------------
# Dry run and apply
# ---------------------------------------------------------------------------


def preflight(config: AdLoopConfig, plan: ChangePlan) -> dict:
    """Re-read the parent and re-run the caps; creates nothing."""
    from adloop.safety.guards import check_budget_cap

    data = plan.apply_payload()
    account = str(data.get("ad_account_id") or plan.customer_id)
    checks: dict[str, Any] = {"ad_account_id": account}
    if plan.operation == "linkedin_create_campaign_group":
        account_meta(config, account)
        checks["account_readable"] = True
        return checks
    if plan.operation == "linkedin_create_campaign":
        group = fetch(config, account, "campaign_group", str(data["campaign_group_id"]))
        if group is None or str(group.get("status")) in {"ARCHIVED", "CANCELED", "PENDING_DELETION", "REMOVED"}:
            raise ValueError("The campaign group is gone or archived since the draft; draft again.")
        if data.get("daily") is not None:
            check_budget_cap(float(data["daily"]), config.safety)
            checks["budget_cap_ok"] = True
        if data.get("total_per_day") is not None:
            if refusal := total_budget_refusal(float(data["total_per_day"]), config):
                raise ValueError(refusal)
            checks["budget_cap_ok"] = True
        checks["campaign_group"] = group.get("name")
        return checks
    if plan.operation == "linkedin_create_ad":
        campaign = fetch(config, account, "campaign", str(data["campaign_id"]))
        if campaign is None or str(campaign.get("status")) in {"ARCHIVED", "COMPLETED", "CANCELED", "PENDING_DELETION", "REMOVED"}:
            raise ValueError("The campaign is gone or archived since the draft; draft again.")
        checks["campaign"] = campaign.get("name")
        return checks
    raise ValueError(f"Unknown LinkedIn operation: {plan.operation}")


def apply_plan(config: AdLoopConfig, plan: ChangePlan) -> dict:
    """Create the entity; returns its new id."""
    preflight(config, plan)
    data = plan.apply_payload()
    account = str(data.get("ad_account_id") or plan.customer_id)
    collection = {
        "linkedin_create_campaign_group": ("adCampaignGroups", "campaign_group_id"),
        "linkedin_create_campaign": ("adCampaigns", "campaign_id"),
        "linkedin_create_ad": ("creatives", "creative_id"),
    }[plan.operation]
    headers = li_create(
        config, f"adAccounts/{account}/{collection[0]}", data["body"], collection[1].removesuffix("_id").replace("_", " ")
    )
    new_id = urn_id(_created_id(headers))
    return {
        collection[1]: new_id or None,
        "name": data.get("entity_name"),
        "status": "DRAFT",
        "next_step": "Review it, then launch it with enable_linkedin_entity (a double confirmation).",
    }
