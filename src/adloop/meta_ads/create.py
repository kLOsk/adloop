"""Creating Meta campaigns, ad sets and ads. Everything is created PAUSED.

Same gate as the changes in ``write.py``: a draft reads what it refers to and
checks the request, ``confirm_and_apply`` hands the plan to :func:`preflight`
(dry run) or :func:`apply_plan`.

- **Dry run**: Meta documents ``execution_options=["validate_only"]`` for new
  campaigns, ad sets and ads, so the dry run sends the exact request for Meta
  to check. Images and videos are the exception: sending them would put them
  into the account's library, so they are checked here and left out.
- **Nothing is switched on by default**: the budget sharing between ad sets,
  the wider audience (Advantage+) and Meta's own edits of the ad are only used
  when the request asks for them. Meta would otherwise turn several of them on.
- **Lost answers**: when Meta does not confirm a creation, the new object is
  looked up by its name, and the plan is retired either way: replaying it
  could create everything twice.
"""

from __future__ import annotations

import base64
import hashlib
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as day_time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from adloop.meta_ads import write as W
from adloop.meta_ads.auth import MetaAdsApiError
from adloop.meta_ads.client import meta_get, meta_post, read_rows
from adloop.meta_ads.pages import INSTAGRAM_ID_HINT
from adloop.meta_ads.read import _account_insights, _budget, _dict, _dicts, account_meta

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig
    from adloop.safety.preview import ChangePlan

OPERATIONS = ("meta_create_campaign", "meta_create_ad_set", "meta_create_ad")

OBJECTIVES = {
    "awareness": ("OUTCOME_AWARENESS", "Awareness"),
    "traffic": ("OUTCOME_TRAFFIC", "Traffic"),
    "engagement": ("OUTCOME_ENGAGEMENT", "Engagement"),
    "leads": ("OUTCOME_LEADS", "Leads"),
    "sales": ("OUTCOME_SALES", "Sales"),
}
_OBJECTIVE_KEYS = {api: key for key, (api, _label) in OBJECTIVES.items()}
BID_STRATEGIES = {
    "highest_volume": ("LOWEST_COST_WITHOUT_CAP", "Highest volume, no bid limit"),
    "cost_cap": ("COST_CAP", "Cost per result goal"),
    "bid_cap": ("LOWEST_COST_WITH_BID_CAP", "Bid cap"),
}
_STRATEGY_LABEL = dict(BID_STRATEGIES.values())
_WITH_BID = ("COST_CAP", "LOWEST_COST_WITH_BID_CAP")
SPECIAL_CATEGORIES = {
    "housing": ("HOUSING", "Housing"),
    "employment": ("EMPLOYMENT", "Employment"),
    "financial": ("FINANCIAL_PRODUCTS_SERVICES", "Financial products and services"),
}


@dataclass(frozen=True)
class Goal:
    """What an ad set asks Meta to work toward."""

    api: str
    label: str
    needs: str = ""  # "page" or "pixel": what the ad set has to name
    destination: str = ""


# From Meta's table of objectives, goals and promoted objects; the first goal
# of an objective is the default. The table wants a pixel for every goal of
# leads and sales, but Meta takes clicks and landing page views without one
# (tried 25 Dec 2026).
GOALS: dict[str, dict[str, Goal]] = {
    "awareness": {
        "reach": Goal("REACH", "Reach", "page"),
        "impressions": Goal("IMPRESSIONS", "Impressions", "page"),
        "ad_recall": Goal("AD_RECALL_LIFT", "Ad recall lift", "page"),
        "video_views": Goal("THRUPLAY", "Video views (ThruPlay)", "page"),
    },
    "traffic": {
        "landing_page_views": Goal("LANDING_PAGE_VIEWS", "Landing page views"),
        "link_clicks": Goal("LINK_CLICKS", "Link clicks"),
        "reach": Goal("REACH", "Reach"),
        "impressions": Goal("IMPRESSIONS", "Impressions"),
    },
    "engagement": {
        "post_engagement": Goal("POST_ENGAGEMENT", "Post engagement", destination="ON_POST"),
        "video_views": Goal("THRUPLAY", "Video views (ThruPlay)", destination="ON_VIDEO"),
        "conversions": Goal("OFFSITE_CONVERSIONS", "Conversions on the website", "pixel"),
    },
    "leads": {
        "conversions": Goal("OFFSITE_CONVERSIONS", "Conversions on the website", "pixel"),
        "landing_page_views": Goal("LANDING_PAGE_VIEWS", "Landing page views"),
        "link_clicks": Goal("LINK_CLICKS", "Link clicks"),
    },
    "sales": {
        "conversions": Goal("OFFSITE_CONVERSIONS", "Conversions on the website", "pixel"),
        "value": Goal("VALUE", "Conversion value", "pixel"),
        "landing_page_views": Goal("LANDING_PAGE_VIEWS", "Landing page views"),
        "link_clicks": Goal("LINK_CLICKS", "Link clicks"),
    },
}
_EVENT_GOALS = ("OFFSITE_CONVERSIONS", "VALUE")
EVENTS = {
    "purchase": "PURCHASE", "lead": "LEAD", "complete_registration": "COMPLETE_REGISTRATION",
    "add_to_cart": "ADD_TO_CART", "initiate_checkout": "INITIATED_CHECKOUT", "add_payment_info": "ADD_PAYMENT_INFO",
    "add_to_wishlist": "ADD_TO_WISHLIST", "view_content": "CONTENT_VIEW", "search": "SEARCH", "contact": "CONTACT",
    "customize_product": "CUSTOMIZE_PRODUCT", "donate": "DONATE", "find_location": "FIND_LOCATION",
    "schedule": "SCHEDULE", "start_trial": "START_TRIAL", "submit_application": "SUBMIT_APPLICATION",
    "subscribe": "SUBSCRIBE",
}
ATTRIBUTION = {
    "1d_click": (("CLICK_THROUGH", 1),),
    "7d_click": (("CLICK_THROUGH", 7),),
    "1d_click_1d_view": (("CLICK_THROUGH", 1), ("VIEW_THROUGH", 1)),
    "7d_click_1d_view": (("CLICK_THROUGH", 7), ("VIEW_THROUGH", 1)),
}
# Ads for these countries have to name who benefits from them and who pays.
_DSA_COUNTRIES = frozenset(
    "AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE IS LI NO".split()
)
_ADVANTAGE_MAX_AGE_MIN = 25  # The highest lower age Meta takes with Advantage+ audience.
_STALE_PIXEL_DAYS = 7

CALLS_TO_ACTION = (
    "LEARN_MORE", "SHOP_NOW", "SIGN_UP", "SUBSCRIBE", "DOWNLOAD", "GET_OFFER", "GET_QUOTE", "CONTACT_US", "BOOK_NOW",
    "APPLY_NOW", "ORDER_NOW", "BUY_NOW", "BUY_TICKETS", "WATCH_MORE", "LISTEN_NOW", "SEE_MORE", "GET_DIRECTIONS",
    "DONATE_NOW", "NO_BUTTON",
)
# Documented as on unless the request says otherwise.
_DEFAULT_ON = ("adapt_to_placement", "description_automation", "inline_comment")
_OPT_OUT = {"enroll_status": "OPT_OUT"}
_MIN_CARDS, _MAX_CARDS = 2, 10
_FIXED_ORDER_CARDS = 5  # Up to here Meta shows the cards in the given order.
_CARD_KEYS = frozenset({"image", "headline", "description", "link", "call_to_action"})
_IMAGE_TYPES = {"image/jpeg": ("JPEG", ".jpg"), "image/png": ("PNG", ".png")}
_MIN_IMAGE_WIDTH = 600
# Lengths after which Meta usually cuts a text off, not limits.
_SHOWN = {"message": 125, "headline": 40, "description": 30}
_VIDEO_SECONDS = 90
_VIDEO_WAIT = 5
_POST_ID = re.compile(r"\d+_\d+")

# Meta's refusals that need more than its own words.
_EXPLAINED = {
    1885183: "Meta takes ads for a page only from a published app: switch the Meta app behind this token to Live.",
    3858079: "Ads that reach people in the EU have to name who pays for them: give payer.",
    3858081: "Ads that reach people in the EU have to name who benefits from them: give beneficiary.",
    1815199: "The ad account may not use this Instagram account. list_meta_pages shows the ones it may use.",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _name(value: Any, errors: list[str]) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        errors.append("name is required.")
    elif len(text) > W.NAME_MAX:
        errors.append(f"name is {len(text)} characters; Meta takes {W.NAME_MAX}.")
    return text


def _choice(name: str, value: Any, allowed, errors: list[str]) -> str:
    text = str(value or "").strip().lower()
    if text not in allowed:
        errors.append(f"{name} must be one of {list(allowed)}, got {value!r}.")
    return text


def _day(value: Any, name: str, errors: list[str]) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError:
        errors.append(f"{name} must be a date as YYYY-MM-DD, got {value!r}.")
        return None


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S%z")


def _account_facts(config: AdLoopConfig, account: str, currency: str) -> dict:
    """Minimums and EU defaults of the ad account; empty where Meta does not tell."""
    try:
        found = meta_get(config, f"act_{account}", {
            "fields": "min_daily_budget,min_campaign_group_spend_cap,default_dsa_beneficiary,default_dsa_payor",
        })
    except MetaAdsApiError as exc:
        if exc.kind not in ("invalid_request", "permission"):
            raise
        found = {}
    return {
        "min_daily_budget": _budget(found.get("min_daily_budget"), currency),
        "min_spend_cap": _budget(found.get("min_campaign_group_spend_cap"), currency),
        "beneficiary": found.get("default_dsa_beneficiary") or "",
        "payer": found.get("default_dsa_payor") or "",
    }


def _budget_problem(config: AdLoopConfig, daily: float | None, facts: dict, currency: str) -> str | None:
    from adloop.safety.guards import SafetyViolation, check_budget_cap

    if daily is None:
        return None
    try:
        check_budget_cap(daily, config.safety)
    except SafetyViolation as e:
        return str(e)
    if facts["min_daily_budget"] and daily < facts["min_daily_budget"]:
        return f"The lowest daily budget Meta takes in this account is {facts['min_daily_budget']:.2f} {currency}."
    return None


def _daily_note(daily: float, currency: str) -> str:
    return ("Meta may spend more than the daily budget on a single day; over a week it stays within seven times the "
            f"daily budget ({daily * 7:.2f} {currency}).")


def _page(config: AdLoopConfig, account: str, page_id: str) -> tuple[dict | None, str | None]:
    """(the page, why it can't be used): a page that could not be looked up is left to Meta."""
    from adloop.meta_ads.pages import account_pages

    try:
        pages, own = account_pages(config, account)
    except MetaAdsApiError as exc:
        if exc.kind != "permission":
            raise
        return None, None
    page = next((p for p in pages if p["page_id"] == page_id), None)
    if page is None and not own:
        return None, None
    if page is None:
        known = ", ".join(f"{p['name']} ({p['page_id']})" for p in pages[:5])
        return None, (f"Ad account {account} may not advertise with page {page_id}. "
                      + (f"It may use: {known}." if known else "list_meta_pages shows the pages it may use."))
    if page["published"] is False:
        return None, f"The page {page['name']} is not published, so ads for it won't run."
    return page, None


def _page_text(page: dict | None, page_id: str) -> str:
    return f"{page['name']} ({page_id})" if page else page_id


_UNKNOWN_PAGE = "AdLoop couldn't look up the page with this sign-in, so check its id; Meta refuses one you may not use."


# ---------------------------------------------------------------------------
# Campaigns
# ---------------------------------------------------------------------------


def draft_meta_campaign(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    name: str = "",
    objective: str = "",
    daily_budget: float | None = None,
    bid_strategy: str = "",
    spending_limit: float | None = None,
    special_ad_categories: list[str] | None = None,
    special_ad_countries: list[str] | None = None,
) -> dict:
    """Draft a new campaign, created paused."""
    operation = "meta_create_campaign"
    if blocked := W._blocked(operation, config):
        return blocked
    errors: list[str] = []
    name = _name(name, errors)
    objective = _choice("objective", objective, OBJECTIVES, errors)
    daily = W._amount(daily_budget, "daily_budget", errors)
    limit = W._amount(spending_limit, "spending_limit", errors)
    strategy = _choice("bid_strategy", bid_strategy or "highest_volume", BID_STRATEGIES, errors)
    if bid_strategy and daily is None:
        errors.append("Without a campaign budget the bid strategy belongs to the ad sets: give it to draft_meta_ad_set.")
    categories = [_choice("special_ad_categories", c, SPECIAL_CATEGORIES, errors) for c in special_ad_categories or []]
    countries = [str(c).strip().upper() for c in special_ad_countries or []]
    if any(not re.fullmatch(r"[A-Z]{2}", c) for c in countries):
        errors.append("special_ad_countries takes two-letter codes such as DE.")
    if categories and not countries:
        errors.append("A special ad category needs special_ad_countries: the countries the ads run in.")
    if countries and not categories:
        errors.append("special_ad_countries only goes with special_ad_categories.")
    if errors:
        return W._validation_error(errors)
    if refusal := W.may_not_change(config):
        return refusal

    meta = account_meta(config, ad_account_id)
    account, currency = meta["ad_account_id"], str(meta.get("currency") or "")
    if problem := W._whole_units(currency, {"daily_budget": daily, "spending_limit": limit}):
        return W._validation_error([problem])
    facts = _account_facts(config, account, currency)
    if problem := _budget_problem(config, daily, facts, currency):
        return {"error": problem}
    if limit and facts["min_spend_cap"] and limit < facts["min_spend_cap"]:
        return {"error": f"The lowest spending limit Meta takes in this account is {facts['min_spend_cap']:.2f} {currency}."}

    api_objective, objective_label = OBJECTIVES[objective]
    body: dict[str, Any] = {
        "name": name, "objective": api_objective, "buying_type": "AUCTION", "status": "PAUSED",
        "special_ad_categories": [SPECIAL_CATEGORIES[c][0] for c in categories],
    }
    if countries:
        body["special_ad_category_country"] = countries
    if daily is not None:
        body |= {"daily_budget": W.to_minor(daily, currency), "bid_strategy": BID_STRATEGIES[strategy][0]}
    else:
        # Required since v24.0. True would let Meta move up to a fifth of an
        # ad set's budget to another one.
        body["is_adset_budget_sharing_enabled"] = False
    if limit is not None:
        body["spend_cap"] = W.to_minor(limit, currency)

    warnings = _account_insights(meta)
    if daily is not None:
        warnings += ["Meta spreads the campaign budget over the ad sets by itself.", _daily_note(daily, currency)]
        if BID_STRATEGIES[strategy][0] in _WITH_BID:
            warnings.append("Every ad set in this campaign needs a bid.")
    if categories:
        warnings.append("With a special ad category Meta allows no choice of age or gender, no postal codes and fewer "
                        "interests.")
    else:
        warnings.append("Meta requires a declaration for ads about housing, jobs, loans, insurance or other financial "
                        "products. This campaign declares none of them.")
    changes = {
        "entity_name": name,
        "ad_account": W._account_label(meta),
        "status_on_create": "PAUSED",
        "objective": objective_label,
        "budget_level": "Campaign" if daily is not None else "Ad sets (each has its own)",
        "daily_budget": daily,
        "bid_strategy": BID_STRATEGIES[strategy][1] if daily is not None else None,
        "spend_cap": limit,
        "special_ad_category": ", ".join(SPECIAL_CATEGORIES[c][1] for c in categories) or "None declared",
        "special_ad_countries": ", ".join(countries) or None,
        "currency": currency,
    }
    return W._store(operation, "campaign", "", account, changes, {"body": body, "daily": daily}, warnings=warnings)


# ---------------------------------------------------------------------------
# Ad sets
# ---------------------------------------------------------------------------

_CAMPAIGN_FIELDS = (
    "id,account_id,name,status,effective_status,objective,buying_type,bid_strategy,daily_budget,lifetime_budget,"
    "special_ad_categories"
)


def _parent_campaign(config: AdLoopConfig, account: str, campaign_id: str) -> tuple[dict | None, str | None]:
    campaign = W.fetch(config, account, "campaign", campaign_id, fields=_CAMPAIGN_FIELDS)
    if campaign is None:
        return None, W._missing("campaign", campaign_id, account)
    if refusal := W._open_for_changes(campaign, "campaign"):
        return None, refusal
    return campaign, None


def _pixel(config: AdLoopConfig, account: str, pixel_id: str) -> tuple[dict | None, str | None]:
    """The chosen pixel, or the only one there is."""
    found = read_rows(config, f"act_{account}/adspixels", {}, fields=("id", "name"), optional=("last_fired_time",),
                      limit=100)
    rows = found.rows
    if "last_fired_time" not in found.refused_fields:  # Meta leaves it out for a pixel without any event
        rows = [{"last_fired_time": None, **p} for p in rows]
    known = ", ".join(f"{p.get('name')} ({p.get('id')})" for p in rows[:5])
    if pixel_id:
        found = next((p for p in rows if str(p.get("id")) == pixel_id), None)
        return found, None if found else (f"Ad account {account} has no pixel {pixel_id}."
                                          + (f" It has: {known}." if known else ""))
    if len(rows) == 1:
        return rows[0], None
    if not rows:
        return None, ("This goal counts events from a Meta pixel, and the ad account has none. Set one up in Meta's "
                      "Events Manager. Without one, the goals landing_page_views and link_clicks still work, but "
                      "Meta then can't look for people who convert.")
    return None, f"pixel_id is required, because the ad account has several pixels: {known}."


def _custom_conversion(config: AdLoopConfig, account: str, conversion_id: str) -> tuple[dict | None, str | None]:
    """A custom conversion of the account, with the pixel it counts on."""
    rows = read_rows(config, f"act_{account}/customconversions", {}, fields=("id", "name", "custom_event_type"),
                     optional=("event_source_id", "pixel{id}", "is_archived"), limit=100).rows
    found = next((c for c in rows if str(c.get("id")) == conversion_id), None)
    if found is None:
        return None, (f"Ad account {account} has no custom conversion {conversion_id}. Take the id from "
                      "get_meta_conversion_setup.")
    if found.get("is_archived"):
        return None, f"The custom conversion '{found.get('name')}' is archived. Choose another one."
    pixel = str(found.get("event_source_id") or _dict(found.get("pixel")).get("id") or "")
    if not pixel:
        return None, f"Meta doesn't say which pixel the custom conversion '{found.get('name')}' counts on. Use Ads Manager."
    return {**found, "pixel_id": pixel}, None


def _pixel_warning(pixel: dict) -> list[str]:
    from adloop.meta_ads.conversions import _moment as seen

    if "last_fired_time" not in pixel:
        return []
    last = seen(pixel.get("last_fired_time"))
    if last is None:
        return ["The pixel has never received an event, so Meta has nothing to optimize for. Check the tracking first."]
    if W._now() - last > timedelta(days=_STALE_PIXEL_DAYS):
        return [f"The pixel received its last event on {last:%Y-%m-%d}. Check the tracking first."]
    return []


def _restricted(campaign: dict, choices: dict) -> list[str]:
    """What a special ad category forbids in a targeting."""
    if not [c for c in campaign.get("special_ad_categories") or [] if c != "NONE"]:
        return []
    out = []
    if (int(choices.get("age_min") or 18), int(choices.get("age_max") or 65)) != (18, 65) or choices.get("gender"):
        out.append("age and gender can't be chosen (leave age_min 18, age_max 65 and gender empty)")
    places = [p for p in choices.get("locations") or [] if isinstance(p, dict)]
    if any(p.get("type") in ("zip", "neighborhood", "subcity") for p in places) or choices.get("exclude_locations"):
        out.append("postal codes, neighborhoods and excluded places aren't offered")
    if choices.get("exclude_detailed"):
        out.append("interests can't be excluded")
    return ["The campaign has a special ad category, so " + "; ".join(out) + "."] if out else []


def _platform_problem(platforms: list[str] | None) -> str | None:
    chosen = {str(p).strip().lower() for p in platforms or []}
    if "whatsapp" in chosen:
        return "WhatsApp placements need a click-to-WhatsApp setup, which is done in Ads Manager."
    if "threads" in chosen and "instagram" not in chosen:
        return "Meta shows ads on Threads only together with Instagram: add instagram to platforms."
    if chosen == {"audience_network"}:
        return "The Audience Network can't be used alone: add facebook or instagram to platforms."
    return None


def _in_words(config: AdLoopConfig, account: str, spec: dict) -> str:
    """The targeting as Meta reads it, or our own summary."""
    from adloop.meta_ads.planning import _lines
    from adloop.meta_ads.read import targeting_summary

    try:
        lines = _lines(meta_get(config, f"act_{account}/targetingsentencelines", {"targeting_spec": spec}))
    except MetaAdsApiError as exc:
        if exc.kind == "rate_limited":
            raise
        lines = []
    # Without chosen platforms Meta's sentence names old default placements and
    # leaves Instagram out; the preview has a line of its own for them.
    lines = [line for line in lines if not line.startswith("Placements")]
    return "; ".join(lines) or str(targeting_summary(spec) or "")


def draft_meta_ad_set(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    campaign_id: str = "",
    name: str = "",
    goal: str = "",
    daily_budget: float | None = None,
    lifetime_budget: float | None = None,
    start_date: str = "",
    end_date: str = "",
    bid_strategy: str = "",
    bid: float | None = None,
    pixel_id: str = "",
    conversion_event: str = "",
    custom_conversion_id: str = "",
    attribution: str = "",
    page_id: str = "",
    advantage_audience: bool = False,
    beneficiary: str = "",
    payer: str = "",
    **choices: Any,
) -> dict:
    """Draft a new ad set in a campaign, created paused."""
    from adloop.meta_ads.planning import _detailed_ids, _invalid, build_targeting

    operation = "meta_create_ad_set"
    if blocked := W._blocked(operation, config):
        return blocked
    errors: list[str] = []
    campaign_id = W._id(campaign_id, "campaign_id", errors)
    name = _name(name, errors)
    daily = W._amount(daily_budget, "daily_budget", errors)
    lifetime = W._amount(lifetime_budget, "lifetime_budget", errors)
    new_bid = W._amount(bid, "bid", errors)
    start_day, end_day = _day(start_date, "start_date", errors), _day(end_date, "end_date", errors)
    if daily is not None and lifetime is not None:
        errors.append("Give daily_budget or lifetime_budget, not both.")
    if lifetime is not None and not end_date:
        errors.append("A lifetime budget needs an end_date.")
    if bid_strategy:
        bid_strategy = _choice("bid_strategy", bid_strategy, BID_STRATEGIES, errors)
    if conversion_event:
        conversion_event = _choice("conversion_event", conversion_event, EVENTS, errors)
    if attribution:
        attribution = _choice("attribution", attribution, ATTRIBUTION, errors)
    pixel_id = W._id(pixel_id, "pixel_id", errors) if pixel_id else ""
    page_id = W._id(page_id, "page_id", errors) if page_id else ""
    if custom_conversion_id:
        custom_conversion_id = W._id(custom_conversion_id, "custom_conversion_id", errors)
        if pixel_id or conversion_event:
            errors.append("A custom conversion brings its own pixel and event: leave pixel_id and conversion_event out.")
    if problem := _platform_problem(choices.get("platforms")):
        errors.append(problem)
    low, high = int(choices.get("age_min") or 18), int(choices.get("age_max") or 65)
    if advantage_audience and (low > _ADVANTAGE_MAX_AGE_MIN or high != 65):
        errors.append(f"With advantage_audience Meta decides on the age: age_min can be at most {_ADVANTAGE_MAX_AGE_MIN} "
                      "and age_max has to stay 65. Leave advantage_audience off to keep a fixed age range.")
    if errors:
        return W._validation_error(errors)
    try:
        spec = build_targeting(**choices)
    except ValueError as exc:
        return W._validation_error([str(exc)])
    spec["targeting_automation"] = {"advantage_audience": int(bool(advantage_audience))}
    if refusal := W.may_not_change(config):
        return refusal

    meta = account_meta(config, ad_account_id)
    account, currency = meta["ad_account_id"], str(meta.get("currency") or "")
    if problem := W._whole_units(currency, {"daily_budget": daily, "lifetime_budget": lifetime, "bid": new_bid}):
        return W._validation_error([problem])
    campaign, refusal = _parent_campaign(config, account, campaign_id)
    if campaign is None:
        return {"error": refusal}
    objective = _OBJECTIVE_KEYS.get(str(campaign.get("objective") or ""))
    if objective is None:
        return {"error": f"The campaign's objective is {campaign.get('objective')}; AdLoop adds ad sets to "
                         f"{', '.join(OBJECTIVES)} campaigns. Use Ads Manager for this one."}
    goals = GOALS[objective]
    goal = str(goal or next(iter(goals))).strip().lower()
    if goal not in goals:
        return W._validation_error([f"goal must be one of {list(goals)} in a campaign for {objective}, got {goal!r}."])
    wanted = goals[goal]
    if problems := _restricted(campaign, choices):
        return W._validation_error(problems)

    # Budget and bid sit where the campaign says.
    campaign_budget = bool(_budget(campaign.get("daily_budget"), currency) or _budget(campaign.get("lifetime_budget"), currency))
    if campaign_budget:
        if daily is not None or lifetime is not None:
            return {"error": "The campaign holds the budget and Meta spreads it over the ad sets: leave daily_budget "
                             "and lifetime_budget out."}
        if bid_strategy:
            return {"error": "The campaign holds the budget, so it holds the bid strategy too: leave bid_strategy out."}
        strategy = str(campaign.get("bid_strategy") or "LOWEST_COST_WITHOUT_CAP")
        if _budget(campaign.get("lifetime_budget"), currency) and end_day is None:
            return {"error": "The campaign runs on a lifetime budget, so its ad sets need an end_date."}
        if strategy not in _STRATEGY_LABEL:
            return {"error": f"The campaign bids with {strategy}; add its ad sets in Ads Manager."}
    else:
        if daily is None and lifetime is None:
            return {"error": "The campaign has no budget of its own: give daily_budget, or lifetime_budget with an end_date."}
        strategy = BID_STRATEGIES[bid_strategy or "highest_volume"][0]
    if strategy in _WITH_BID and new_bid is None:
        return W._validation_error([f"The bid strategy ({_STRATEGY_LABEL[strategy]}) needs a bid in {currency}."])
    if strategy not in _WITH_BID and new_bid is not None:
        return W._validation_error(["Meta bids by itself with this bid strategy: leave bid out, or use cost_cap or bid_cap."
                                    if not campaign_budget else
                                    "The campaign's bid strategy takes no bid: leave bid out."])

    facts = _account_facts(config, account, currency)
    if problem := _budget_problem(config, daily, facts, currency):
        return {"error": problem}
    today, zone = W._today(meta.get("time_zone"))
    from zoneinfo import ZoneInfo

    start = (datetime.combine(start_day, day_time(0, 0), tzinfo=ZoneInfo(zone))
             if start_day is not None and start_day > today else None)
    if start_day is not None and start_day < today:
        return {"error": f"start_date {start_day} is in the past (the account's time zone is {zone}; today is {today})."}
    end = W._end_of_day(end_day, zone) if end_day is not None else None
    if end is not None and end_day < (start_day or today):
        return {"error": f"end_date {end_day} is before the start ({start_day or today})."}
    if end is not None and end - (start or W._now()) < timedelta(hours=24):
        return {"error": "Meta needs at least 24 hours between the start and the end."}
    per_day = None
    if lifetime is not None:
        per_day = W._per_day(lifetime, _stamp(start) if start else None, end)
        if refusal := W._over_cap(per_day, config):
            return {"error": refusal}

    warnings = _account_insights(meta)
    body: dict[str, Any] = {
        "campaign_id": campaign_id, "name": name, "status": "PAUSED",
        "optimization_goal": wanted.api, "billing_event": "IMPRESSIONS", "targeting": spec,
    }
    if wanted.destination:
        body["destination_type"] = wanted.destination
    changes: dict[str, Any] = {
        "entity_name": name,
        "ad_account": W._account_label(meta),
        "campaign": f"{campaign.get('name')} ({campaign_id})",
        "status_on_create": "PAUSED",
        "optimization_goal": wanted.label,
        "budget_level": "Campaign (shared by its ad sets)" if campaign_budget else "Ad set",
        "daily_budget": daily,
        "lifetime_budget": lifetime,
        "daily_equivalent": per_day,
        "bid_strategy": _STRATEGY_LABEL[strategy],
        "bid": new_bid,
        "start_date": str(start_day) if start else None,
        "end_date": f"{end_day} 23:59" if end_day else None,
        "currency": currency,
    }

    if wanted.needs == "pixel":
        custom = None
        if custom_conversion_id:
            custom, refusal = _custom_conversion(config, account, custom_conversion_id)
            if custom is None:
                return {"error": refusal}
            pixel_id = custom["pixel_id"]
        elif not conversion_event:
            return W._validation_error([f"This goal needs conversion_event, one of {list(EVENTS)}, or custom_conversion_id."])
        if wanted.api == "VALUE" and conversion_event != "purchase":
            return W._validation_error(["The value goal works with conversion_event purchase."])
        pixel, refusal = _pixel(config, account, pixel_id)
        if pixel is None:
            return {"error": refusal}
        changes["pixel"] = f"{pixel.get('name')} ({pixel['id']})"
        if custom:
            # Alone: Meta refuses it next to pixel_id or custom_event_type (checked 25 Dec 2026).
            body["promoted_object"] = {"custom_conversion_id": custom_conversion_id}
            changes["custom_conversion"] = f"{custom.get('name')} ({custom_conversion_id})"
        else:
            body["promoted_object"] = {"pixel_id": str(pixel["id"]), "custom_event_type": EVENTS[conversion_event]}
            changes["conversion_event"] = conversion_event.replace("_", " ").capitalize()
        warnings += _pixel_warning(pixel)
    elif pixel_id or conversion_event or custom_conversion_id:
        return W._validation_error([f"The goal {goal} takes no pixel, conversion_event or custom conversion."])
    if wanted.needs == "page":
        if not page_id:
            return W._validation_error(["This goal needs page_id, the page the ads are for (list_meta_pages)."])
        page, refusal = _page(config, account, page_id)
        if refusal:
            return {"error": refusal}
        body["promoted_object"] = {"page_id": page_id}
        changes["page"] = _page_text(page, page_id)
        warnings += [] if page else [_UNKNOWN_PAGE]
    elif page_id:
        return W._validation_error([f"The goal {goal} takes no page_id; the ad names its page."])
    if attribution:
        if wanted.api not in _EVENT_GOALS:
            return W._validation_error(["attribution can only be chosen for conversion goals."])
        body["attribution_spec"] = [{"event_type": e, "window_days": d} for e, d in ATTRIBUTION[attribution]]
        changes["attribution"] = " and ".join(f"{d} day{'s' if d > 1 else ''} after a {'click' if e[0] == 'C' else 'view'}"
                                              for e, d in ATTRIBUTION[attribution])

    # Who benefits and who pays: required for the EU, harmless elsewhere.
    beneficiary, payer = (beneficiary or facts["beneficiary"]).strip(), (payer or facts["payer"]).strip()
    in_eu = bool(_DSA_COUNTRIES & set(_dict(spec.get("geo_locations")).get("countries") or []))
    elsewhere = not in_eu and (choices.get("locations") or not choices.get("countries"))
    if elsewhere and not (beneficiary and payer):
        warnings.append("If the audience includes people in the EU, Meta also needs beneficiary and payer.")
    if in_eu and not (beneficiary and payer):
        return W._validation_error([
            "Ads that reach people in the EU have to name who benefits from them (beneficiary) and who pays (payer), "
            "usually the advertiser's company name for both. Meta shows both with the ads: ask the user for the names."
        ])
    if bool(beneficiary) != bool(payer):
        return W._validation_error(["Give beneficiary and payer together."])
    if beneficiary:
        body |= {"dsa_beneficiary": beneficiary, "dsa_payor": payer}
        changes |= {"beneficiary": beneficiary, "payer": payer}

    pairs = [p for key in ("detailed", "also_match", "exclude_detailed") for p in _detailed_ids(choices.get(key), key)]
    if refused := _invalid(config, account, pairs):
        return {"error": "Meta does not offer these values (any more): "
                         + ", ".join(f"{r['type']} {r['id']}" + (f" ({r['name']})" if r["name"] else "") for r in refused)
                         + ". Look them up with search_meta_targeting."}
    changes |= {
        "targeting": _in_words(config, account, spec),
        "placements": ", ".join(p.replace("_", " ").title() for p in spec.get("publisher_platforms") or [])
        or "All that Meta offers for the goal",
        "advantage_audience": bool(advantage_audience),
    }

    if daily is not None:
        body["daily_budget"] = W.to_minor(daily, currency)
        warnings.append(_daily_note(daily, currency))
    if lifetime is not None:
        body["lifetime_budget"] = W.to_minor(lifetime, currency)
    if not campaign_budget:
        body["bid_strategy"] = strategy
    if new_bid is not None:
        body["bid_amount"] = W.to_minor(new_bid, currency)
    if start:
        body["start_time"] = _stamp(start)
    if end:
        body["end_time"] = _stamp(end)
    elif daily is not None or campaign_budget:
        warnings.append("Without an end date, the ad set keeps spending until it is paused.")
    if advantage_audience:
        warnings.append("Advantage+ audience is on: Meta takes the age, gender and interests as suggestions and also "
                        "shows the ads to other people. Places and excluded audiences stay as chosen.")
    if campaign.get("status") != "ACTIVE":
        warnings.append(f"The campaign '{campaign.get('name')}' is {campaign.get('status')}; it has to be enabled too "
                        "before anything runs.")
    payload = {"body": body, "campaign_id": campaign_id, "campaign_budget": campaign_budget, "daily": daily,
               "lifetime": lifetime}
    return W._store(operation, "ad_set", "", account, changes, payload, warnings=warnings)


# ---------------------------------------------------------------------------
# Ads
# ---------------------------------------------------------------------------

_AD_SET_FIELDS = (
    "id,account_id,name,status,effective_status,billing_event,optimization_goal,promoted_object,targeting,"
    "campaign{id,name,status,objective}"
)


def _parent_ad_set(config: AdLoopConfig, account: str, ad_set_id: str) -> tuple[dict | None, str | None]:
    ad_set = W.fetch(config, account, "ad_set", ad_set_id, fields=_AD_SET_FIELDS)
    if ad_set is None:
        return None, W._missing("ad_set", ad_set_id, account)
    if refusal := W._open_for_changes(ad_set, "ad_set"):
        return None, refusal
    return ad_set, None


def _instagram(ad_set: dict, page: dict | None, chosen: str) -> tuple[str, str, str | None, str | None]:
    """(account id, how the preview names it, warning, refusal).

    Meta wants an Instagram account named for every ad that can appear there,
    so the one linked to the page is used unless another one is chosen.
    """
    platforms = _dict(ad_set.get("targeting")).get("publisher_platforms") or []
    if chosen:
        known = page and page["instagram_account_id"] == chosen and page["instagram_name"]
        return chosen, f"{known} ({chosen})" if known else chosen, None, None
    if platforms and "instagram" not in platforms:
        return "", "", None, None
    if page and page["instagram_account_id"]:
        linked = page["instagram_account_id"]
        return linked, f"{page['instagram_name'] or 'Linked to the page'} ({linked})", None, None
    missing = "AdLoop found no Instagram account linked to the page"
    if set(platforms) <= {"instagram", "threads"} and platforms:
        return "", "", None, (f"The ad set shows its ads on Instagram only, and {missing}. Give instagram_account_id. "
                              f"{INSTAGRAM_ID_HINT}.")
    return "", "", (f"{missing}, so the ad may not run on Instagram. Give instagram_account_id to include it. "
                    f"{INSTAGRAM_ID_HINT}."), None


def _threads(config: AdLoopConfig, ad_set: dict, instagram_id: str, chosen: str) -> tuple[str, str | None]:
    """(Threads account id, warning) for an ad set that names Threads as a place."""
    if chosen or "threads" not in (_dict(ad_set.get("targeting")).get("publisher_platforms") or []):
        return chosen, None
    if instagram_id:
        try:
            answer = meta_get(config, f"{instagram_id}/connected_threads_user", {"fields": "threads_user_id"})
        except MetaAdsApiError as exc:
            if exc.kind == "rate_limited":
                raise
            # Meta answers this only with two more permissions; it takes the ad without the account all the same.
            return "", ("Meta doesn't tell AdLoop which Threads account belongs to the Instagram account. It accepts the ad "
                        "without one, but may then leave Threads out. threads_account_id names the account.")
        row = next(iter(_dicts(answer.get("data"))), answer)
        if found := str(row.get("threads_user_id") or ""):
            return found, None
    return "", ("AdLoop found no Threads account behind the Instagram account, so the ad may not run on Threads. Give "
                "threads_account_id to include it.")


def _conversion_domain(link: str) -> str:
    """The registered domain of a link, as Meta wants it for conversion ads."""
    labels = (urlsplit(link).hostname or "").lower().split(".")
    second_level = len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in ("co", "com", "org", "net", "gov", "ac", "edu")
    return ".".join(labels[-3:] if second_level else labels[-2:])


def _image(reference: str, label: str, errors: list[str], warnings: list[str]) -> dict | None:
    """Load and check one image; the plan keeps its sha256, not its bytes."""
    from adloop.ads.write import image_payloads, load_image_bytes
    from adloop.runtime import deployment_mode
    from adloop.uploads import upload_ref

    reference = str(reference or "").strip()
    upload_id = upload_ref(reference)
    paths, urls, uploads = [], [], []
    if upload_id:
        uploads = [upload_id]
    elif reference.startswith(("http://", "https://")):
        urls = [reference]
    elif deployment_mode() == "server":
        errors.append(f"{label} must be a public image URL or upload:<id> from upload_images.")
        return None
    else:
        paths = [reference]
    payloads, problems = image_payloads(paths, urls, uploads)
    if problems or not payloads:
        errors.extend(f"{label}: {p}" for p in problems)
        return None
    payload = payloads[0]
    try:
        data, _source = load_image_bytes(payload)
    except Exception as exc:  # noqa: BLE001 - a fetch or upload problem is the user's to fix
        errors.append(f"{label}: {exc}")
        return None
    kind = str(payload.get("mime_type"))
    width, height = int(payload["width"]), int(payload["height"])
    if kind not in _IMAGE_TYPES:
        errors.append(f"{label} is {kind}; use a JPEG or PNG.")
        return None
    if width < _MIN_IMAGE_WIDTH:
        warnings.append(f"{label} is only {width} pixels wide; Meta recommends at least 1080.")
    return {**payload, "sha256": hashlib.sha256(data).hexdigest()}


def _image_text(payload: dict) -> str:
    source = payload.get("url") or payload.get("path") or f"upload {payload.get('upload_id')}"
    return f"{source} ({_IMAGE_TYPES[str(payload['mime_type'])][0]}, {payload['width']}x{payload['height']})"


def _shown_length(values: dict[str, str], warnings: list[str]) -> None:
    for field, text in values.items():
        if len(text) > _SHOWN[field]:
            warnings.append(f"{field} is {len(text)} characters; Meta usually cuts it off after about {_SHOWN[field]}.")


def _call_to_action(value: Any, field: str, errors: list[str]) -> str:
    text = str(value or "LEARN_MORE").strip().upper().replace(" ", "_")
    if text not in CALLS_TO_ACTION:
        errors.append(f"{field} must be one of {list(CALLS_TO_ACTION)}, got {value!r}.")
    return text


def _check_link(link: str, field: str, errors: list[str], warnings: list[str]) -> str:
    from adloop.microsoft_ads.manage._common import _check_url

    link = str(link or "").strip()
    if not link:
        errors.append(f"{field} is required.")
    else:
        _check_url(link, errors, warnings, field=field)
    return link


def _cards(cards: list | None, link: str, button: str, errors: list[str], warnings: list[str]) -> list[dict]:
    items = list(cards or [])
    if not _MIN_CARDS <= len(items) <= _MAX_CARDS:
        errors.append(f"A carousel has {_MIN_CARDS} to {_MAX_CARDS} cards, got {len(items)}.")
        return []
    out = []
    for i, card in enumerate(items, start=1):
        label = f"Card {i}"
        if not isinstance(card, dict) or set(card) - _CARD_KEYS:
            errors.append(f"{label} takes {sorted(_CARD_KEYS)}, for example "
                          '{"image": "https://...", "headline": "..."}.')
            continue
        own_link = str(card.get("link") or "").strip()
        texts = {k: str(card.get(k) or "").strip() for k in ("headline", "description")}
        if not card.get("image"):
            errors.append(f"{label} needs an image.")
            continue
        out.append({
            "image": _image(card["image"], f"{label} image", errors, warnings),
            **texts,
            "link": _check_link(own_link, f"{label} link", errors, warnings) if own_link else link,
            "call_to_action": _call_to_action(card.get("call_to_action") or button, f"{label} call_to_action", errors),
        })
        _shown_length({k: v for k, v in texts.items() if v}, warnings)
    return out


def _video(video: str, video_id: str, errors: list[str], warnings: list[str]) -> None:
    from adloop.reddit.write import _check_media

    if video and video_id:
        errors.append("Give video (a public URL) or video_id, not both.")
    elif video:
        if not video.startswith("https://"):
            errors.append("video must be a public https URL of the video file; videos can't be uploaded to AdLoop.")
            return
        problem, note = _check_media(video, "video")
        if problem:
            errors.append(f"video {problem.replace('Reddit', 'Meta')}")
        if note:
            warnings.append(f"video: {note.replace('Reddit', 'Meta')}")


def creative_body(parts: dict, *, hashes: list[str] | None = None, video_id: str = "", thumbnail: str = "") -> dict:
    """The creative as Meta takes it. Without ``hashes`` the images are left out."""
    if parts.get("existing_post"):
        creative: dict[str, Any] = {"object_story_id": parts["existing_post"]}
        if parts.get("instagram_user_id"):
            creative["instagram_user_id"] = parts["instagram_user_id"]
    else:
        def button(kind: str, link: str) -> dict:
            return {"type": kind, "value": {"link": link}}

        def picture(index: int) -> dict:
            return {"image_hash": hashes[index]} if hashes else {}

        link = parts["link"]
        story: dict[str, Any] = {"page_id": parts["page_id"]}
        for key in ("instagram_user_id", "threads_user_id"):
            if parts.get(key):
                story[key] = parts[key]
        if parts["format"] == "video":
            # Meta refuses a video without a cover picture.
            cover = (picture(0) if parts["images"] else {}) or ({"image_url": thumbnail} if thumbnail else {})
            story["video_data"] = {
                "video_id": video_id or parts.get("video_id"), "message": parts["message"], "title": parts["headline"],
                "link_description": parts["description"], "call_to_action": button(parts["call_to_action"], link), **cover,
            }
        elif parts["format"] == "carousel":
            cards = parts["cards"]
            story["link_data"] = {
                "link": link, "message": parts["message"],
                "child_attachments": [
                    {"link": c["link"], "name": c["headline"], "description": c["description"], **picture(i),
                     "call_to_action": button(c["call_to_action"], c["link"])}
                    for i, c in enumerate(cards)
                ],
                "multi_share_optimized": bool(parts["enhancements"] or len(cards) > _FIXED_ORDER_CARDS),
                "multi_share_end_card": bool(parts["enhancements"]),
            }
        else:
            story["link_data"] = {
                "link": link, "message": parts["message"], "name": parts["headline"],
                "description": parts["description"], **(picture(0) if parts["images"] else {}),
                "call_to_action": button(parts["call_to_action"], link),
            }
        for data in (story.get("video_data"), story.get("link_data"),
                     *_dicts(_dict(story.get("link_data")).get("child_attachments"))):
            for key in [k for k, v in (data or {}).items() if v in ("", None)]:
                del data[key]
        creative = {"object_story_spec": story}
    if parts.get("url_tags"):
        creative["url_tags"] = parts["url_tags"]
    if not parts["enhancements"]:
        creative["degrees_of_freedom_spec"] = {"creative_features_spec": {key: _OPT_OUT for key in _DEFAULT_ON}}
        creative["contextual_multi_ads"] = _OPT_OUT
    return creative


def draft_meta_ad(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    ad_set_id: str = "",
    name: str = "",
    page_id: str = "",
    instagram_account_id: str = "",
    threads_account_id: str = "",
    message: str = "",
    headline: str = "",
    description: str = "",
    link: str = "",
    call_to_action: str = "",
    image: str = "",
    video: str = "",
    video_id: str = "",
    carousel_cards: list[dict] | None = None,
    existing_post: str = "",
    url_tags: str = "",
    meta_enhancements: bool = False,
) -> dict:
    """Draft a new ad (image, video, carousel or an existing page post), created paused."""
    from adloop.meta_ads.pages import PAGE_SCOPES

    operation = "meta_create_ad"
    if blocked := W._blocked(operation, config):
        return blocked
    errors: list[str] = []
    warnings: list[str] = []
    ad_set_id = W._id(ad_set_id, "ad_set_id", errors)
    name = _name(name, errors)
    message, headline, description = (str(t or "").strip() for t in (message, headline, description))
    image, video, video_id = (str(t or "").strip() for t in (image, video, video_id))
    existing_post = str(existing_post or "").strip()
    url_tags = str(url_tags or "").strip().lstrip("?&")
    if url_tags and not all("=" in pair for pair in url_tags.split("&")):
        errors.append("url_tags takes key=value pairs joined by &, for example utm_source=meta&utm_medium=paid_social.")
    if instagram_account_id:
        instagram_account_id = W._id(instagram_account_id, "instagram_account_id", errors)
    if threads_account_id:
        threads_account_id = W._id(threads_account_id, "threads_account_id", errors)
        if existing_post:
            errors.append("An existing page post can't run on Threads: leave threads_account_id out.")
    if video_id:
        video_id = W._id(video_id, "video_id", errors)

    images: list[dict] = []
    cards: list[dict] = []
    button = ""
    if existing_post:
        kind = "existing_post"
        if not _POST_ID.fullmatch(existing_post):
            errors.append("existing_post must be the page's id and the post's id, as 1234567890_9876543210.")
        given = [k for k, v in {"message": message, "headline": headline, "description": description, "link": link,
                                "image": image, "video": video, "video_id": video_id, "carousel_cards": carousel_cards,
                                "call_to_action": call_to_action}.items() if v]
        if given:
            errors.append(f"An existing post brings its own content: leave {', '.join(given)} out.")
        page_id = page_id or existing_post.split("_")[0]
        if not errors and page_id != existing_post.split("_")[0]:
            errors.append("existing_post belongs to another page than page_id.")
    else:
        page_id = W._id(page_id, "page_id", errors)
        kind = "carousel" if carousel_cards else "video" if video or video_id else "image"
        if carousel_cards and (image or video or video_id or headline or description):
            errors.append("In a carousel every card has its own image, headline and description: leave image, video, "
                          "headline and description out.")
        if not message:
            errors.append("message (the primary text) is required.")
        button = _call_to_action(call_to_action, "call_to_action", errors)
        link = _check_link(link, "link", errors, warnings)
        if kind == "carousel":
            cards = _cards(carousel_cards, link, button, errors, warnings)
            images = [c["image"] for c in cards if c["image"]]
        else:
            if kind == "video":
                _video(video, video_id, errors, warnings)
            elif not image:
                errors.append("Give image, video, video_id, carousel_cards or existing_post.")
            if image:
                loaded = _image(image, "image", errors, warnings)
                images = [loaded] if loaded else []
        _shown_length({k: v for k, v in (("message", message), ("headline", headline), ("description", description)) if v},
                      warnings)
    if errors:
        return W._validation_error(errors)
    if refusal := W.may_not_change(config, also=PAGE_SCOPES):
        return refusal

    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    ad_set, refusal = _parent_ad_set(config, account, ad_set_id)
    if ad_set is None:
        return {"error": refusal}
    campaign = _dict(ad_set.get("campaign"))
    goal = str(ad_set.get("optimization_goal") or "")
    if goal == "THRUPLAY" and kind not in ("video", "existing_post"):
        return {"error": "The ad set works toward video views, so its ads need a video."}
    if goal in ("LEAD_GENERATION", "QUALITY_LEAD", "APP_INSTALLS", "CONVERSATIONS", "QUALITY_CALL", "PAGE_LIKES"):
        return {"error": f"The ad set works toward {goal}, which needs a lead form, an app, a chat or another special "
                         "button. Create its ads in Ads Manager."}
    promoted_page = str(_dict(ad_set.get("promoted_object")).get("page_id") or "")
    if promoted_page and promoted_page != page_id:
        return {"error": f"The ad set is for page {promoted_page}, so its ads have to use that page, not {page_id}."}
    page, refusal = _page(config, account, page_id)
    if refusal:
        return {"error": refusal}
    if page is None:
        warnings.append(_UNKNOWN_PAGE)
    instagram_id, instagram_text, note, refusal = _instagram(ad_set, page, instagram_account_id)
    if refusal:
        return {"error": refusal}
    if note:
        warnings.append(note)
    threads_id, note = ("", None) if existing_post else _threads(config, ad_set, instagram_id, threads_account_id)
    if threads_id and not instagram_id:
        return {"error": "Meta takes a Threads account only together with its Instagram account: give instagram_account_id too."}
    if note:
        warnings.append(note)

    parts = {
        "format": kind, "page_id": page_id, "instagram_user_id": instagram_id, "threads_user_id": threads_id,
        "message": message,
        "headline": headline, "description": description, "link": link, "call_to_action": button, "images": images,
        "cards": [{k: v for k, v in c.items() if k != "image"} for c in cards], "video_url": video,
        "video_id": video_id, "existing_post": existing_post, "url_tags": url_tags, "enhancements": bool(meta_enhancements),
    }
    body: dict[str, Any] = {"name": name, "adset_id": ad_set_id, "status": "PAUSED"}
    if goal in _EVENT_GOALS and link:
        body["conversion_domain"] = _conversion_domain(link)

    if link and "utm_" not in link + url_tags:
        warnings.append("Neither the link nor url_tags has UTM tags, so web analytics may not show these visits as paid "
                        "Meta traffic.")
    if meta_enhancements:
        warnings.append("Meta's automatic changes are on: Meta may adapt the picture and texts and show the ad next to "
                        "other advertisers' ads.")
    if kind == "carousel" and len(cards) > _FIXED_ORDER_CARDS and not meta_enhancements:
        warnings.append(f"With more than {_FIXED_ORDER_CARDS} cards Meta chooses which ones it shows, and in which order.")
    if video:
        warnings.append("Meta takes a minute or more to process a new video. The test run can't include it, so Meta "
                        "checks the ad itself only when you apply.")
    for parent, word in ((ad_set, "ad set"), (campaign, "campaign")):
        if parent and parent.get("status") != "ACTIVE":
            warnings.append(f"Its {word} '{parent.get('name')}' is {parent.get('status')}; it has to be enabled too "
                            "before the ad runs.")
    warnings.append("Meta reviews every new ad before it runs.")
    changes = {
        "entity_name": name,
        "ad_account": W._account_label(meta),
        "campaign": campaign.get("name"),
        "ad_set": f"{ad_set.get('name')} ({ad_set_id})",
        "status_on_create": "PAUSED",
        "ad_format": {"image": "Single image", "video": "Video", "carousel": "Carousel",
                      "existing_post": "Existing page post"}[kind],
        "page": _page_text(page, page_id),
        "instagram_account": instagram_text or None,
        "threads_account": threads_id or None,
        "post": existing_post or None,
        "message": message or None,
        "headline": headline or None,
        "description": description or None,
        "link": link or None,
        "call_to_action": button or None,
        "video": video or (f"video {video_id}" if video_id else None),
        "image": _image_text(images[0]) if images and kind != "carousel" else None,
        "cards": [{"headline": c["headline"] or None, "description": c["description"] or None, "link": c["link"],
                   "image": _image_text(c["image"])} for c in cards] or None,
        "url_tags": url_tags or None,
        "automatic_changes_by_meta": bool(meta_enhancements),
    }
    return W._store(operation, "ad", "", account, changes, {"body": body, "ad_set_id": ad_set_id, "creative": parts},
                    warnings=warnings)


# ---------------------------------------------------------------------------
# Dry run and apply
# ---------------------------------------------------------------------------

_EDGES = {"meta_create_campaign": "campaigns", "meta_create_ad_set": "adsets", "meta_create_ad": "ads"}


def _explained(exc: MetaAdsApiError) -> Exception:
    if hint := _EXPLAINED.get(exc.subcode) or _EXPLAINED.get(exc.code):
        return ValueError(f"{exc} {hint}")
    if exc.kind == "permission":
        return ValueError(f"{exc} Creating needs the {W.WRITE_SCOPE} permission and a role in the ad account that may "
                          "create campaigns; for an ad also access to its page.")
    return exc


def _recheck(config: AdLoopConfig, plan: ChangePlan) -> dict:
    """What the plan rests on, read again: the parent and the caps."""
    from adloop.safety.guards import check_budget_cap

    data = plan.apply_payload()
    checks: dict[str, Any] = {"ad_account_id": plan.customer_id}
    if data.get("daily") is not None:
        check_budget_cap(float(data["daily"]), config.safety)
        checks["budget_cap_ok"] = True
    if plan.operation == "meta_create_ad_set":
        campaign, refusal = _parent_campaign(config, plan.customer_id, data["campaign_id"])
        if campaign is None:
            raise ValueError(refusal)
        currency = data.get("currency")
        holds = bool(_budget(campaign.get("daily_budget"), currency) or _budget(campaign.get("lifetime_budget"), currency))
        if holds != data["campaign_budget"]:
            raise ValueError("The campaign's budget moved since the draft; draft again.")
        if data.get("lifetime") is not None:
            per_day = W._per_day(float(data["lifetime"]), data["body"].get("start_time"), W._moment(data["body"]["end_time"]))
            if refusal := W._over_cap(per_day, config):
                raise ValueError(refusal)
            checks["budget_cap_ok"] = True
        checks["campaign"] = campaign.get("name")
    elif plan.operation == "meta_create_ad":
        ad_set, refusal = _parent_ad_set(config, plan.customer_id, data["ad_set_id"])
        if ad_set is None:
            raise ValueError(refusal)
        checks["ad_set"] = ad_set.get("name")
    return checks


def _image_bytes(payload: dict) -> bytes:
    from adloop.ads.write import load_image_bytes

    data, _source = load_image_bytes(payload)
    if hashlib.sha256(data).hexdigest() != payload["sha256"]:
        raise ValueError("The image changed since the preview; draft again.")
    return data


def checked(config: AdLoopConfig, plan: ChangePlan, path: str, body: dict) -> dict:
    """Let Meta check a creation without carrying it out."""
    from adloop.safety.outcomes import PartialApplyError

    try:
        answer = meta_post(config, path, body)
    except MetaAdsApiError as exc:
        raise _explained(exc) from None
    if answer.get("id"):  # Not what Meta documents; never leave it unsaid.
        raise PartialApplyError(
            f"Meta created the {W._WORDS.get(plan.entity_type, plan.entity_type)} {answer['id']} (paused) instead of only "
            "checking it. Remove it in Ads Manager if it isn't wanted.", created={"id": str(answer["id"])},
        )
    return {"checked_by_meta": True}


def preflight(config: AdLoopConfig, plan: ChangePlan) -> dict:
    """The dry run: re-read the parent, then let Meta check the exact request."""
    checks = _recheck(config, plan)
    data = plan.apply_payload()
    body = dict(data["body"])
    if plan.operation == "meta_create_ad":
        parts = data["creative"]
        for payload in parts["images"]:
            _image_bytes(payload)
        if parts["images"]:
            checks["images"] = "unchanged since the draft; sent to Meta only when you apply"
        if parts["video_url"]:
            return checks | {"checked_by_meta": False}
        cover = _thumbnail(config, parts["video_id"]) if parts["video_id"] else ""
        body["creative"] = creative_body(parts, thumbnail=cover)
    return checks | checked(config, plan, f"act_{plan.customer_id}/{_EDGES[plan.operation]}",
                            body | {"execution_options": ["validate_only"]})


def _upload_image(config: AdLoopConfig, account: str, payload: dict) -> str:
    """Put an image into the account's library; the same bytes always give the same hash."""
    data = _image_bytes(payload)
    answer = meta_post(config, f"act_{account}/adimages", {"bytes": base64.b64encode(data).decode()})
    for stored in _dict(answer.get("images")).values():
        if _dict(stored).get("hash"):
            return str(stored["hash"])
    raise MetaAdsApiError("Meta did not return the uploaded image; try again.", kind="temporary")


def _upload_video(config: AdLoopConfig, account: str, url: str, name: str) -> tuple[str, str]:
    """(video id, thumbnail) once Meta has processed it."""
    from adloop.safety.outcomes import PartialApplyError

    video_id = str(meta_post(config, f"act_{account}/advideos", {"file_url": url, "name": name}).get("id") or "")
    if not video_id:
        raise MetaAdsApiError("Meta did not take the video; try again.", kind="temporary")
    later = (f"The video is in the ad account's library with the id {video_id}, and no ad was created. ")
    stop_at = time.monotonic() + _VIDEO_SECONDS
    try:
        while True:
            status = str(_dict(meta_get(config, video_id, {"fields": "status"}).get("status")).get("video_status") or "")
            if status == "ready":
                return video_id, _thumbnail(config, video_id)
            if status == "error":
                raise PartialApplyError(f"Meta could not process the video. {later}Check the file and draft the ad again.",
                                        created={"video_id": video_id})
            if time.monotonic() > stop_at:
                break
            time.sleep(_VIDEO_WAIT)
    except MetaAdsApiError as exc:
        raise PartialApplyError(f"{exc} {later}Draft the ad again with video_id {video_id}.",
                                created={"video_id": video_id}) from None
    raise PartialApplyError(
        f"Meta is still processing the video. {later}Draft the ad again with video_id {video_id} in a few minutes.",
        created={"video_id": video_id},
    )


def _thumbnail(config: AdLoopConfig, video_id: str) -> str:
    """The picture Meta suggests for a video; an ad needs one."""
    rows = _dicts(meta_get(config, f"{video_id}/thumbnails", {"fields": "uri,is_preferred"}).get("data"))
    best = next((r for r in rows if r.get("is_preferred")), rows[0] if rows else {})
    return str(best.get("uri") or "")


def _read_back(config: AdLoopConfig, entity_id: str, *, ad: bool) -> dict:
    fields = "id,name,status,effective_status"
    try:
        return meta_get(config, entity_id, {"fields": fields + (",preview_shareable_link" if ad else "")})
    except Exception:  # noqa: BLE001 - it exists; only the look afterwards failed
        return {}


def apply_plan(config: AdLoopConfig, plan: ChangePlan) -> dict:
    """Create the object, paused, and return its id."""
    _recheck(config, plan)
    data = plan.apply_payload()
    account, what = plan.customer_id, W._WORDS[plan.entity_type]
    body = dict(data["body"])
    try:
        if plan.operation == "meta_create_ad":
            parts = data["creative"]
            hashes = [_upload_image(config, account, p) for p in parts["images"]]
            video, thumbnail = parts["video_id"], ""
            if parts["video_url"]:
                video, thumbnail = _upload_video(config, account, parts["video_url"], body["name"])
            elif video and not hashes:
                thumbnail = _thumbnail(config, video)
            body["creative"] = creative_body(parts, hashes=hashes, video_id=video, thumbnail=thumbnail)
    except MetaAdsApiError as exc:
        raise _explained(exc) from None

    started, edge = W._now(), _EDGES[plan.operation]
    parent = data.get("ad_set_id") or data.get("campaign_id") or f"act_{account}"
    new_id = W.create_or_look(
        config, f"act_{account}/{edge}", body, explain=_explained, what=f"the new {what} '{body['name']}' (paused)",
        check_with=f"get_meta_{plan.entity_type}s for '{body['name']}'", find=lambda: W.find_new(config, f"{parent}/{edge}", body["name"], started),
    )

    stored = _read_back(config, new_id, ad=plan.operation == "meta_create_ad")
    result: dict[str, Any] = {
        f"{plan.entity_type}_id": new_id, "name": body["name"], "status": stored.get("status") or "PAUSED",
        "effective_status": stored.get("effective_status"),
    }
    if stored.get("status") not in (None, "PAUSED"):
        result["warning"] = f"Meta shows the new {what} as {stored['status']}, although it was created paused. Check it now."
    if stored.get("preview_shareable_link"):
        result["preview_link"] = stored["preview_shareable_link"]
    result["next_step"] = {
        "meta_create_campaign": f"Add an ad set with draft_meta_ad_set (campaign_id {new_id}).",
        "meta_create_ad_set": f"Add an ad with draft_meta_ad (ad_set_id {new_id}).",
        "meta_create_ad": "Check it, then enable the ad, its ad set and its campaign with enable_meta_entity.",
    }[plan.operation]
    return result


__all__ = [
    "ATTRIBUTION", "BID_STRATEGIES", "CALLS_TO_ACTION", "EVENTS", "GOALS", "OBJECTIVES", "OPERATIONS",
    "SPECIAL_CATEGORIES", "apply_plan", "creative_body", "draft_meta_ad", "draft_meta_ad_set", "draft_meta_campaign",
    "preflight",
]
