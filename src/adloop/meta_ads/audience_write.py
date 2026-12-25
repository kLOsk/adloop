"""Creating Meta audiences from activity, lookalikes, and custom conversions.

- **No personal data**: audiences come from what people did on the website
  (pixel), on the Facebook page or on the Instagram account, or from an
  audience that exists. Customer lists are left out on purpose.
- **Meta's terms**: the first custom audience needs Meta's Custom Audience
  Terms, accepted by a person in Ads Manager; Meta refuses it otherwise.
- **Lookalikes carry no country** since Graph API v27.0: the ad set's
  locations decide where they reach.
- **No check-only mode** is documented for either, so the dry run reads the
  source again and sends nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from adloop.meta_ads import create as C
from adloop.meta_ads import write as W
from adloop.meta_ads.auth import MetaAdsApiError
from adloop.meta_ads.client import meta_get, read_rows
from adloop.meta_ads.read import _dict, _num, account_meta

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig
    from adloop.safety.preview import ChangePlan

OPERATIONS = ("meta_create_audience", "meta_create_custom_conversion")
SOURCES = ("website", "page", "instagram", "lookalike")
# What people did → Meta's event, for the two sources that are not a pixel.
ACTIVITIES = {
    "page": {
        "any": ("page_engaged", "Any contact with the page or its ads"),
        "visited": ("page_visited", "Visited the page"),
        "post_or_ad": ("page_post_interaction", "Reacted to a post or an ad"),
        "clicked_button": ("page_cta_clicked", "Clicked the page's button"),
        "messaged": ("page_messaged", "Wrote to the page"),
        "saved": ("page_or_post_save", "Saved the page or a post"),
        "follows": ("page_liked", "Follows the page"),
    },
    "instagram": {
        "any": ("ig_business_profile_all", "Any contact with the profile or its ads"),
        "visited": ("ig_business_profile_visit", "Visited the profile"),
        "post_or_ad": ("ig_business_profile_engaged", "Reacted to a post or an ad"),
        "messaged": ("ig_user_messaged_business", "Wrote to the profile"),
        "saved": ("ig_business_profile_ad_saved", "Saved a post or an ad"),
    },
}
_MAX_DAYS = {"website": 180, "page": 730, "instagram": 730}
_DEFAULT_DAYS = {"website": 30, "page": 365, "instagram": 365}
_MIN_SEED = 100
_MAX_SHARE = 20
_MAX_URLS = 20
_MAX_CUSTOM_CONVERSIONS = 100
# Two different terms: one covers the pixel's data, the other customer lists.
_WEBSITE_TERMS = ("Business Tools Terms", "https://www.facebook.com/customaudiences/app/tos/?act=")
_LIST_TERMS = ("Custom Audience Terms", "https://business.facebook.com/ads/manage/customaudiences/tos/?act=")
_TERMS_CODES = {1870034, 1870090, 2663}


def _pixel_event(event: str) -> str:
    """Our name of a standard event as the pixel sends it: add_to_cart → AddToCart."""
    return "".join(word.capitalize() for word in event.split("_"))


def _urls(values: Any, errors: list[str]) -> list[str]:
    out = [str(v).strip() for v in ([values] if isinstance(values, str) else values or []) if str(v).strip()]
    if len(out) > _MAX_URLS:
        errors.append(f"visited_urls takes up to {_MAX_URLS} parts of addresses.")
    if any(len(u) < 2 for u in out):
        errors.append("visited_urls takes parts of addresses such as /pricing; one character would match nearly everything.")
    return out


def _rule(source: str, source_id: str, days: int, filters: list[dict]) -> dict:
    return {"inclusions": {"operator": "or", "rules": [{
        "event_sources": [{"type": source, "id": source_id}],
        "retention_seconds": days * 86_400,
        "filter": {"operator": "and", "filters": filters},
    }]}}


def _why(exc: MetaAdsApiError, account: str, website: bool) -> Exception:
    if exc.subcode in _TERMS_CODES or exc.code in _TERMS_CODES or "terms of service" in str(exc).lower():
        name, address = _WEBSITE_TERMS if website else _LIST_TERMS
        return ValueError(f"{exc} Meta's {name} have to be accepted first, by a person with access to the ad account: "
                          f"{address}{account}")
    return C._explained(exc)


def _terms_warning(config: AdLoopConfig, account: str) -> list[str]:
    """Meta takes a website audience only after a person accepted its terms for the ad account."""
    try:
        accepted = _dict(meta_get(config, f"act_{account}", {"fields": "tos_accepted"}).get("tos_accepted"))
    except MetaAdsApiError:
        return []
    if accepted.get("web_custom_audience_tos"):
        return []
    name, address = _WEBSITE_TERMS
    return [f"Nobody has accepted Meta's {name} for this ad account yet, and Meta refuses website audiences until a person with "
            f"access to it does: {address}{account}"]


def _website(config: AdLoopConfig, account: str, *, pixel_id: str, urls: list[str], event: str, days: int) -> tuple | str:
    pixel, refusal = C._pixel(config, account, pixel_id)
    if pixel is None:
        return ("An audience of website visitors needs a Meta pixel, and the ad account has none. Set one up in Meta's "
                "Events Manager." if not pixel_id and "has none" in str(refusal) else str(refusal))
    filters: list[dict] = []
    if event:
        filters.append({"field": "event", "operator": "eq", "value": _pixel_event(event)})
    if urls:
        matches = [{"field": "url", "operator": "i_contains", "value": u} for u in urls]
        filters.append(matches[0] if len(matches) == 1 else {"operator": "or", "filters": matches})
    who = "Everybody who visited the website"
    if event:
        who = f"People with the event {_pixel_event(event)}"
    if urls:
        who += " on" if event else ""
        who = (who if event else "Visitors of") + " pages whose address contains " + " or ".join(urls)
    # Every page has an address, so an empty text stands for all visitors.
    rule = _rule("pixel", str(pixel["id"]), days, filters or [{"field": "url", "operator": "i_contains", "value": ""}])
    return rule, f"{pixel.get('name')} ({pixel['id']})", who, C._pixel_warning(pixel)


def _seed(config: AdLoopConfig, account: str, audience_id: str) -> dict | str:
    try:
        row = meta_get(config, audience_id, {
            "fields": "id,account_id,name,subtype,approximate_count_lower_bound,approximate_count_upper_bound"})
    except MetaAdsApiError as exc:
        if exc.kind != "not_found" and "nonexisting field" not in str(exc):
            raise
        row = {}
    if str(row.get("account_id") or "").removeprefix("act_") != account:
        return f"Ad account {account} has no audience with the id {audience_id}. Take the id from get_meta_audiences."
    if row.get("subtype") == "LOOKALIKE":
        return f"'{row.get('name')}' is a lookalike itself. Take the audience it was built from."
    return row


def draft_meta_audience(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    name: str = "",
    source: str = "",
    description: str = "",
    days: int | None = None,
    pixel_id: str = "",
    visited_urls: list[str] | None = None,
    event: str = "",
    page_id: str = "",
    instagram_account_id: str = "",
    activity: str = "",
    source_audience_id: str = "",
    percent: int | None = None,
    from_percent: int | None = None,
) -> dict:
    """Draft an audience of website visitors, page or Instagram contacts, or a lookalike."""
    from adloop.meta_ads.pages import PAGE_SCOPES

    operation = "meta_create_audience"
    if blocked := W._blocked(operation, config):
        return blocked
    errors: list[str] = []
    name = C._name(name, errors)
    source = C._choice("source", source, SOURCES, errors)
    belongs = {
        "website": {"pixel_id": pixel_id, "visited_urls": visited_urls, "event": event},
        "page": {"page_id": page_id}, "instagram": {"instagram_account_id": instagram_account_id},
        "lookalike": {"source_audience_id": source_audience_id, "percent": percent, "from_percent": from_percent},
    }
    foreign = [k for kind, fields in belongs.items() if kind != source for k, v in fields.items() if v not in (None, "", [])]
    if activity and source not in ACTIVITIES:
        foreign.append("activity")
    if days is not None and (source == "lookalike" or (source == "page" and activity == "follows")):
        foreign.append("days")
    if source in SOURCES and foreign:
        errors.append(f"{', '.join(foreign)} doesn't go with an audience from {source}: leave it out.")
    urls = _urls(visited_urls, errors)
    if event:
        event = C._choice("event", event, C.EVENTS, errors)
    if source in _MAX_DAYS:
        days = _DEFAULT_DAYS[source] if days is None else days
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= _MAX_DAYS[source]:
            errors.append(f"days must be 1 to {_MAX_DAYS[source]} for an audience from {source}, got {days!r}.")
    if source in ACTIVITIES:
        activity = C._choice("activity", activity or "any", ACTIVITIES[source], errors)
    ids = {k: W._id(v, k, errors) for k, v in {
        "pixel_id": pixel_id, "page_id": page_id, "instagram_account_id": instagram_account_id,
        "source_audience_id": source_audience_id}.items() if v}
    for kind, key in (("page", "page_id"), ("instagram", "instagram_account_id"), ("lookalike", "source_audience_id")):
        if source == kind and key not in ids:
            errors.append(f"An audience from {source} needs {key}.")
    if source == "lookalike":
        percent = 1 if percent is None else percent
        low = from_percent or 0
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (percent, low)) or not 0 <= low < percent <= _MAX_SHARE:
            errors.append(f"percent must be a whole number from 1 to {_MAX_SHARE}, and from_percent below it.")
    if errors:
        return W._validation_error(errors)
    if refusal := W.may_not_change(config, also=PAGE_SCOPES if source == "page" else ()):
        return refusal

    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    body: dict[str, Any] = {"name": name, "description": " ".join(str(description or "").split())}
    warnings: list[str] = []
    changes: dict[str, Any] = {"entity_name": name, "ad_account": W._account_label(meta)}
    seed = ""
    if source == "website":
        built = _website(config, account, pixel_id=ids.get("pixel_id", ""), urls=urls, event=event, days=days)
        if isinstance(built, str):
            return {"error": built}
        body["rule"], changes["pixel"], changes["who"], more = built
        warnings += _terms_warning(config, account) + more
    elif source == "lookalike":
        seed = ids["source_audience_id"]
        origin = _seed(config, account, seed)
        if isinstance(origin, str):
            return {"error": origin}
        largest = _num(origin.get("approximate_count_upper_bound"))
        if largest is not None and 0 <= largest < _MIN_SEED:
            return {"error": f"Meta needs at least {_MIN_SEED} people in the audience a lookalike is built from; "
                             f"'{origin.get('name')}' has fewer."}
        spec: dict[str, Any] = {"ratio": percent / 100}
        if from_percent:
            spec["starting_ratio"] = from_percent / 100
        body |= {"subtype": "LOOKALIKE", "origin_audience_id": seed, "lookalike_spec": spec}
        changes |= {"based_on": f"{origin.get('name')} ({seed})",
                    "who": ("The people most like them: " + (f"from {from_percent} to {percent} %" if from_percent
                                                               else f"the closest {percent} %") + " of a country")}
        warnings.append("A lookalike names no country: the ad set's locations decide where it reaches people. Meta fills it "
                        "within one to six hours.")
    else:
        event_name, words = ACTIVITIES[source][activity]
        source_id = ids["page_id" if source == "page" else "instagram_account_id"]
        if source == "page":
            page, refusal = C._page(config, account, source_id)
            if refusal:
                return {"error": refusal}
            changes["page"] = C._page_text(page, source_id)
        else:
            changes["instagram_account"] = source_id
        if activity == "follows":
            days = 0
        body["rule"] = _rule("page" if source == "page" else "ig_business", source_id, days,
                             [{"field": "event", "operator": "eq", "value": event_name}])
        changes["who"] = words
    if source != "lookalike":
        body["prefill"] = True
        changes["period"] = f"The last {days} days" if days else "As long as they follow"
        warnings.append("Meta fills the audience with past activity first; that can take a day. Ads can use it once it has "
                        "enough people.")
    changes["description"] = body["description"] or None
    return W._store(operation, "audience", "", account, changes, {"body": body, "seed": seed, "source": source}, warnings=warnings)


def draft_meta_custom_conversion(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    name: str = "",
    pixel_id: str = "",
    visited_urls: list[str] | None = None,
    event: str = "",
    category: str = "",
    value: float | None = None,
    description: str = "",
) -> dict:
    """Draft a conversion defined by an address or an event of the pixel."""
    operation = "meta_create_custom_conversion"
    if blocked := W._blocked(operation, config):
        return blocked
    errors: list[str] = []
    name = C._name(name, errors)
    urls = _urls(visited_urls, errors)
    if event:
        event = C._choice("event", event, C.EVENTS, errors)
    if not urls and not event:
        errors.append("Give visited_urls (parts of the address, for example /thank-you), an event, or both.")
    category = C._choice("category", category or event or "other", (*C.EVENTS, "other"), errors)
    amount = W._amount(value, "value", errors)
    pixel_id = W._id(pixel_id, "pixel_id", errors) if pixel_id else ""
    if errors:
        return W._validation_error(errors)
    if refusal := W.may_not_change(config):
        return refusal

    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    pixel, refusal = C._pixel(config, account, pixel_id)
    if pixel is None:
        return {"error": "A custom conversion counts events of a Meta pixel, and the ad account has none. Set one up in Meta's "
                         "Events Manager." if "has none" in str(refusal) else refusal}
    existing = read_rows(config, f"act_{account}/customconversions", {}, fields=("id", "name"), limit=100).rows
    if len(existing) >= _MAX_CUSTOM_CONVERSIONS:
        return {"error": f"The ad account already has {len(existing)} custom conversions, the most Meta takes. Delete one in "
                         "Events Manager first."}
    if any(str(c.get("name") or "").lower() == name.lower() for c in existing):
        return {"error": f"The ad account already has a custom conversion named '{name}'."}

    rules: list[dict] = [{"event": {"eq": _pixel_event(event) if event else "PageView"}}]
    if urls:
        rules.append({"or": [{"url": {"i_contains": u}} for u in urls]})
    body = {
        "name": name, "event_source_id": str(pixel["id"]), "rule": {"and": rules},
        "custom_event_type": C.EVENTS.get(category, "OTHER"), "default_conversion_value": amount,
        "description": " ".join(str(description or "").split()),
    }
    when = f"The event {_pixel_event(event)}" if event else "A page view"
    changes = {
        "entity_name": name,
        "ad_account": W._account_label(meta),
        "pixel": f"{pixel.get('name')} ({pixel['id']})",
        "counts": when + (" on pages whose address contains " + " or ".join(urls) if urls else ""),
        "category": category.replace("_", " ").capitalize(),
        "value": amount,
        "currency": meta.get("currency") if amount else None,
        "description": body["description"] or None,
    }
    warnings = [*C._pixel_warning(pixel), "It counts from now on; earlier visits are not added. The pixel and the rule can't be "
                                          "changed later."]
    return W._store(operation, "custom_conversion", "", account, changes, {"body": body, "pixel_id": str(pixel["id"])},
                    warnings=warnings)


def preflight(config: AdLoopConfig, plan: ChangePlan) -> dict:
    """The source is still there. Sends nothing."""
    data, account = plan.apply_payload(), plan.customer_id
    checks: dict[str, Any] = {"ad_account_id": account}
    if data.get("seed"):
        origin = _seed(config, account, data["seed"])
        if isinstance(origin, str):
            raise ValueError(origin)
        checks["based_on"] = origin.get("name")
    if data.get("pixel_id"):
        pixel, refusal = C._pixel(config, account, data["pixel_id"])
        if pixel is None:
            raise ValueError(refusal)
        checks["pixel"] = pixel.get("name")
    return checks


def apply_plan(config: AdLoopConfig, plan: ChangePlan) -> dict:
    preflight(config, plan)
    data, account = plan.apply_payload(), plan.customer_id
    body, started = data["body"], W._now()
    audience = plan.operation == "meta_create_audience"
    edge, stamp = (f"act_{account}/customaudiences", "time_created") if audience else (f"act_{account}/customconversions",
                                                                                     "creation_time")
    new_id = W.create_or_look(
        config, edge, body, explain=lambda exc: _why(exc, account, data.get("source") == "website"),
        what=f"the new {'audience' if audience else 'custom conversion'} '{body['name']}'",
        check_with="get_meta_audiences" if audience else "get_meta_conversion_setup",
        find=lambda: W.find_new(config, edge, body["name"], started, stamp=stamp),
    )
    if audience:
        return {"audience_id": new_id, "name": body["name"],
                "next_step": f"Give it time to fill (get_meta_audiences shows its status), then use {new_id} in "
                             "custom_audiences or exclude_custom_audiences of an ad set."}
    return {"custom_conversion_id": new_id, "name": body["name"],
            "next_step": f"Trigger it once on the website, check it with get_meta_conversion_setup, then use {new_id} as "
                         "custom_conversion_id in draft_meta_ad_set."}


__all__ = ["ACTIVITIES", "OPERATIONS", "SOURCES", "apply_plan", "draft_meta_audience", "draft_meta_custom_conversion",
           "preflight"]
