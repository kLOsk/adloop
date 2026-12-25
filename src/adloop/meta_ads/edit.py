"""Changing the audience of an ad set, and the content of an ad.

- **Audience**: Meta stores a targeting as one object, so the draft reads it,
  replaces only the parts that were given and sends the whole back. Everything
  else (placements chosen by hand, brand safety settings) stays as it is.
- **Ad content**: Meta doesn't change a creative. The apply makes a new one
  from the old with the new texts, and gives it to the ad. Meta reviews the ad
  again, and likes and comments stay with the old version.
- **Dry run**: an audience change has no documented check-only mode, so the
  dry run compares the ad set with the preview. For new ad content Meta checks
  the creative as if it were a new ad (``validate_only``), which creates
  nothing.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from adloop.meta_ads import create as C
from adloop.meta_ads import write as W
from adloop.meta_ads.auth import MetaAdsApiError
from adloop.meta_ads.client import meta_post
from adloop.meta_ads.read import _dict, _dicts, _issues, account_meta

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig
    from adloop.safety.preview import ChangePlan

OPERATIONS = ("meta_update_targeting", "meta_update_ad")

_AD_SET_FIELDS = (
    "id,account_id,name,status,effective_status,targeting,learning_stage_info,dsa_beneficiary,dsa_payor,"
    "campaign{id,name,status,special_ad_categories}"
)
_AD_FIELDS = (
    "id,account_id,name,status,effective_status,issues_info,adset{id,name,status},campaign{id,name,status},"
    "creative{id,name,object_story_spec,url_tags,degrees_of_freedom_spec,contextual_multi_ads,asset_feed_spec,"
    "instagram_user_id}"
)


# ---------------------------------------------------------------------------
# Audience
# ---------------------------------------------------------------------------


def _plain(value: Any) -> Any:
    """A targeting without the order of its lists, which Meta changes at will."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return sorted((_plain(v) for v in value), key=repr)
    return value


def _holds(sent: Any, stored: Any) -> bool:
    """Whether Meta's targeting contains what was sent; Meta adds names and defaults."""
    if isinstance(sent, dict):
        return isinstance(stored, dict) and all(k in ("name", "country") or _holds(v, stored.get(k)) for k, v in sent.items())
    if isinstance(sent, list):
        return isinstance(stored, list) and len(sent) == len(stored) and all(any(_holds(s, h) for h in stored) for s in sent)
    return str(sent) == str(stored)


def new_targeting(current: dict, given: dict[str, Any]) -> dict:
    """The current targeting with the given parts replaced. None leaves a part alone, an empty list clears it."""
    from adloop.meta_ads.planning import (
        _GENDER_CODES, _PLATFORMS, DETAILED_TYPES, _detailed_ids, _geo, _spec_group,
    )
    from adloop.meta_ads.read import _check_choice, _numeric_id

    spec = copy.deepcopy(current)

    def put(key: str, value: Any) -> None:
        if value:
            spec[key] = value
        else:
            spec.pop(key, None)

    if given.get("countries") is not None or given.get("locations") is not None:
        geo = _geo(given.get("countries"), given.get("locations"))
        kept = _dict(current.get("geo_locations")).get("location_types")
        put("geo_locations", {**geo, "location_types": kept} if geo and kept else geo)
    if given.get("exclude_locations") is not None:
        put("excluded_geo_locations", _geo(None, given["exclude_locations"]))
    if given.get("age_min") is not None or given.get("age_max") is not None:
        low = int(given["age_min"] if given.get("age_min") is not None else current.get("age_min") or 18)
        high = int(given["age_max"] if given.get("age_max") is not None else current.get("age_max") or 65)
        if not 13 <= low <= high <= 65:
            raise ValueError("age_min and age_max must be between 13 and 65 (65 means 65 and older).")
        spec |= {"age_min": low, "age_max": high}
        spec.pop("age_range", None)  # The suggestion that belonged to the old ages.
    if gender := str(given.get("gender") or "").strip().lower():
        _check_choice("gender", gender, (*_GENDER_CODES, "all"))
        put("genders", [_GENDER_CODES[gender]] if gender != "all" else None)
    if given.get("languages") is not None:
        put("locales", [int(_numeric_id("languages", v)) for v in given["languages"]])
    if given.get("detailed") is not None or given.get("also_match") is not None:
        for old in DETAILED_TYPES:  # the older way to store them, outside flexible_spec
            spec.pop(old, None)
        put("flexible_spec", [_spec_group(_detailed_ids(given[n], n)) for n in ("detailed", "also_match") if given.get(n)])
    if given.get("exclude_detailed") is not None:
        put("exclusions", _spec_group(_detailed_ids(given["exclude_detailed"], "exclude_detailed")))
    for name, key in (("custom_audiences", "custom_audiences"), ("exclude_custom_audiences", "excluded_custom_audiences")):
        if given.get(name) is not None:
            put(key, [{"id": _numeric_id(name, a)} for a in given[name] if str(a).strip()])
    if given.get("platforms") is not None:
        chosen = [str(p).strip().lower() for p in given["platforms"]]
        for p in chosen:
            _check_choice("platforms", p, _PLATFORMS)
        put("publisher_platforms", chosen)
        for p in _PLATFORMS:
            if p not in chosen:
                spec.pop(f"{p}_positions", None)
    if given.get("advantage_audience") is not None:
        spec["targeting_automation"] = {**_dict(spec.get("targeting_automation")),
                                        "advantage_audience": int(bool(given["advantage_audience"]))}
    return spec


def _platform_words(spec: dict) -> str:
    return (", ".join(str(p).replace("_", " ").title() for p in spec.get("publisher_platforms") or [])
            or "All that Meta offers for the goal")


def draft_meta_targeting_update(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    ad_set_id: str = "",
    beneficiary: str = "",
    payer: str = "",
    **given: Any,
) -> dict:
    """Draft a new audience or new platforms for an existing ad set."""
    from adloop.meta_ads.planning import _detailed_ids, _invalid

    operation = "meta_update_targeting"
    if blocked := W._blocked(operation, config):
        return blocked
    errors: list[str] = []
    ad_set_id = W._id(ad_set_id, "ad_set_id", errors)
    given = {k: v for k, v in given.items() if v is not None and v != ""}
    if not errors and not given:
        errors.append("Nothing to change: give the parts of the audience that should be different.")
    if given.get("platforms") and (problem := C._platform_problem(given["platforms"])):
        errors.append(problem)
    if errors:
        return W._validation_error(errors)
    if refusal := W.may_not_change(config):
        return refusal

    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    ad_set = W.fetch(config, account, "ad_set", ad_set_id, fields=_AD_SET_FIELDS)
    if ad_set is None:
        return {"error": W._missing("ad_set", ad_set_id, account)}
    if refusal := W._open_for_changes(ad_set, "ad_set"):
        return {"error": refusal}
    campaign, current = _dict(ad_set.get("campaign")), _dict(ad_set.get("targeting"))
    if problems := C._restricted(campaign, {k: v for k, v in given.items() if (k, v) != ("gender", "all")}):
        return W._validation_error(problems)
    try:
        spec = new_targeting(current, given)
        pairs = [p for key in ("detailed", "also_match", "exclude_detailed") for p in _detailed_ids(given.get(key), key)]
    except (TypeError, ValueError) as exc:
        return W._validation_error([str(exc)])
    if not spec.get("geo_locations") and not spec.get("custom_audiences"):
        return W._validation_error(["An audience needs at least one country or location, or a custom audience."])
    if _plain({**spec, "age_range": None}) == _plain({**current, "age_range": None}):
        return {"error": "The ad set already has this audience; nothing to change."}
    advantage = bool(_dict(spec.get("targeting_automation")).get("advantage_audience"))
    if advantage and (int(spec.get("age_min") or 18) > C._ADVANTAGE_MAX_AGE_MIN or int(spec.get("age_max") or 65) != 65):
        return W._validation_error([
            f"Advantage+ audience is on, so Meta decides on the age: age_min can be at most {C._ADVANTAGE_MAX_AGE_MIN} and "
            "age_max has to stay 65. Give advantage_audience false to keep a fixed age range."])
    if refused := _invalid(config, account, pairs):
        return {"error": "Meta does not offer these values (any more): "
                         + ", ".join(f"{r['type']} {r['id']}" + (f" ({r['name']})" if r["name"] else "") for r in refused)
                         + ". Look them up with search_meta_targeting."}

    send: dict[str, Any] = {"targeting": spec}
    changes: dict[str, Any] = {
        "entity_name": ad_set.get("name"),
        "campaign_name": campaign.get("name"),
        "ad_account": W._account_label(meta),
        "ad_set_status": ad_set.get("status"),
        "current_targeting": C._in_words(config, account, current),
        "new_targeting": C._in_words(config, account, spec),
    }
    if _platform_words(current) != _platform_words(spec):
        changes |= {"current_placements": _platform_words(current), "new_placements": _platform_words(spec)}

    # A new country in the EU brings Meta's question who the ads are for and who pays.
    in_eu = bool(C._DSA_COUNTRIES & set(_dict(spec.get("geo_locations")).get("countries") or []))
    stored = [str(ad_set.get(k) or "") for k in ("dsa_beneficiary", "dsa_payor")]
    beneficiary, payer = beneficiary.strip() or stored[0], payer.strip() or stored[1]
    if in_eu and not (beneficiary and payer):
        facts = C._account_facts(config, account, str(meta.get("currency") or ""))
        beneficiary, payer = beneficiary or facts["beneficiary"], payer or facts["payer"]
    if in_eu and not (beneficiary and payer):
        return W._validation_error([
            "Ads that reach people in the EU have to name who benefits from them (beneficiary) and who pays (payer), "
            "usually the advertiser's company name for both. Meta shows both with the ads: ask the user for the names."])
    if [beneficiary, payer] != stored and beneficiary and payer:
        send |= {"dsa_beneficiary": beneficiary, "dsa_payor": payer}
        changes |= {"beneficiary": beneficiary, "payer": payer}

    warnings = ["Changing the audience puts the ad set back into the learning phase: its results can swing for some days."]
    if advantage:
        warnings.append("Advantage+ audience is on: Meta takes the age, gender and interests as suggestions and also "
                        "shows the ads to other people. Places and excluded audiences stay as chosen.")
    if ad_set.get("status") == "ACTIVE":
        warnings.append("The ad set is switched on, so the new audience applies at once.")
    return W._store(operation, "ad_set", ad_set_id, account, changes, {"send": send, "before": copy.deepcopy(current)}, warnings=warnings)


def _apply_targeting(config: AdLoopConfig, plan: ChangePlan) -> dict:
    data = plan.apply_payload()
    send = data["send"]

    def arrived() -> bool:
        now = W.fetch(config, plan.customer_id, "ad_set", plan.entity_id, fields=_AD_SET_FIELDS) or {}
        stored, before = _dict(now.get("targeting")), data["before"]
        gone = [k for k in before if k not in send["targeting"] and stored.get(k)]
        return _holds(send["targeting"], stored) and not gone and all(now.get(k) == v for k, v in send.items() if k != "targeting")

    confirmed = _change(config, plan, send, arrived)
    return {
        "entity_type": "ad_set", "entity_id": plan.entity_id, "name": data.get("entity_name"),
        "targeting": data["new_targeting"], **confirmed,
    }


def _change(config: AdLoopConfig, plan: ChangePlan, send: dict, arrived: Any) -> dict:
    """Send a change of an existing object and look whether Meta holds it."""
    from adloop.safety.outcomes import PartialApplyError

    what = f"{W._WORDS[plan.entity_type]} {plan.entity_id}"
    lost: MetaAdsApiError | None = None
    try:
        if meta_post(config, plan.entity_id, send).get("success") is False:
            raise MetaAdsApiError(f"Meta did not carry out the change to {what}.", kind="invalid_request")
    except MetaAdsApiError as exc:
        if exc.kind not in ("timeout", "temporary"):
            raise C._explained(exc) from None
        lost = exc
    try:
        held: bool | None = arrived()
    except Exception:  # noqa: BLE001 - the change itself is done; only the look afterwards failed
        held = None
    if lost is not None and held is not True:
        raise PartialApplyError(
            f"Meta did not confirm the change to {what} ({lost}). It may or may not have arrived: check it with "
            f"get_meta_{plan.entity_type}s before drafting it again.", unknown=True,
        ) from None
    if held is None:
        return {"note": "Meta accepted the change; reading it back failed, so it is not confirmed by a second look."}
    if not held:
        return {"warning": "Meta accepted the change, but still shows something else. It can take a moment; check it with "
                           f"get_meta_{plan.entity_type}s."}
    return {"confirmed": "Read back from Meta after the change."}


# ---------------------------------------------------------------------------
# Ad content
# ---------------------------------------------------------------------------

# Our name → Meta's, in the two kinds of story an ad with one picture or video has.
_TEXTS = {
    "link_data": {"message": "message", "headline": "name", "description": "description"},
    "video_data": {"message": "message", "headline": "title", "description": "link_description"},
}


def _story(creative: dict) -> tuple[str, dict]:
    """(which kind of story, the story), or ("", {}) for an ad that can't be rewritten."""
    spec = _dict(creative.get("object_story_spec"))
    if _dict(creative.get("asset_feed_spec")):
        return "", {}
    for kind in _TEXTS:
        if _dict(spec.get(kind)):
            return kind, spec
    return "", {}


def _button_link(data: dict) -> str:
    return str(data.get("link") or _dict(_dict(data.get("call_to_action")).get("value")).get("link") or "")


def new_creative(creative: dict, given: dict[str, str], *, image_hash: str = "") -> dict:
    """The creative with the given parts replaced, as a new one for Meta."""
    kind, spec = _story(creative)
    spec = copy.deepcopy(spec)
    data = spec[kind]
    for ours, theirs in _TEXTS[kind].items():
        if ours in given:
            data[theirs] = given[ours]
    if "link" in given:
        # The shown address belongs to the old link, unless it is on the same site.
        if urlsplit(given["link"]).hostname != urlsplit(_button_link(data)).hostname:
            data.pop("caption", None)
        if kind == "link_data":
            data["link"] = given["link"]
    if "link" in given or "call_to_action" in given:
        button = _dict(data.get("call_to_action"))
        link = given.get("link") or _button_link(data)
        data["call_to_action"] = {
            "type": given.get("call_to_action") or button.get("type") or "LEARN_MORE",
            "value": {**_dict(button.get("value")), "link": link},
        }
    if image_hash:
        data["image_hash"] = image_hash
    if data.get("image_hash"):  # Meta reads both back and takes one.
        for other in ("image_url", "picture"):
            data.pop(other, None)
    out = {"object_story_spec": spec, "url_tags": given.get("url_tags", creative.get("url_tags") or "")}
    for key in ("degrees_of_freedom_spec", "contextual_multi_ads"):
        if creative.get(key):
            out[key] = creative[key]
    return out


def draft_meta_ad_update(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    ad_id: str = "",
    name: str = "",
    message: str = "",
    headline: str = "",
    description: str = "",
    link: str = "",
    call_to_action: str = "",
    image: str = "",
    url_tags: str = "",
) -> dict:
    """Draft new texts, link, button, picture or name for an existing ad."""
    from adloop.meta_ads.pages import PAGE_SCOPES

    operation = "meta_update_ad"
    if blocked := W._blocked(operation, config):
        return blocked
    errors: list[str] = []
    warnings: list[str] = []
    ad_id = W._id(ad_id, "ad_id", errors)
    name = W._new_name(name, errors)
    given = {k: str(v).strip() for k, v in {"message": message, "headline": headline, "description": description,
                                            "url_tags": str(url_tags or "").strip().lstrip("?&")}.items() if str(v or "").strip()}
    if "url_tags" in given and not all("=" in pair for pair in given["url_tags"].split("&")):
        errors.append("url_tags takes key=value pairs joined by &, for example utm_source=meta&utm_medium=paid_social.")
    if link:
        given["link"] = C._check_link(link, "link", errors, warnings)
    if call_to_action:
        given["call_to_action"] = C._call_to_action(call_to_action, "call_to_action", errors)
    picture = C._image(image, "image", errors, warnings) if image else None
    C._shown_length({k: v for k, v in given.items() if k in C._SHOWN}, warnings)
    if not errors and not given and not picture and not name:
        errors.append("Nothing to change: give message, headline, description, link, call_to_action, image, url_tags or name.")
    if errors:
        return W._validation_error(errors)
    if refusal := W.may_not_change(config, also=PAGE_SCOPES if given or picture else ()):
        return refusal

    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    ad = W.fetch(config, account, "ad", ad_id, fields=_AD_FIELDS)
    if ad is None:
        return {"error": W._missing("ad", ad_id, account)}
    if refusal := W._open_for_changes(ad, "ad"):
        return {"error": refusal}
    creative = _dict(ad.get("creative"))
    changes: dict[str, Any] = {
        "entity_name": ad.get("name"),
        "campaign_name": _dict(ad.get("campaign")).get("name"),
        "ad_set_name": _dict(ad.get("adset")).get("name"),
        "ad_account": W._account_label(meta),
        "ad_status": ad.get("status"),
    }
    if given or picture:
        kind, story = _story(creative)
        if not kind:
            return {"error": "Meta gives this ad's content only as a whole (an existing post, a catalog ad or one with "
                             "several text variants), so AdLoop can't change it. Draft a new ad with draft_meta_ad and pause "
                             "this one."}
        data = story[kind]
        if _dicts(data.get("child_attachments")) and (set(given) - {"message", "url_tags"} or picture):
            return {"error": "In a carousel only message and url_tags can be changed here. For other cards draft a new ad with "
                             "draft_meta_ad and pause this one."}
        old = {ours: data.get(theirs) for ours, theirs in _TEXTS[kind].items()}
        old |= {"link": _button_link(data), "call_to_action": _dict(data.get("call_to_action")).get("type"),
                "url_tags": creative.get("url_tags")}
        given = {k: v for k, v in given.items() if v != str(old.get(k) or "")}
        for key, value in given.items():
            changes |= {f"current_{key}": old.get(key) or "none", f"new_{key}": value}
        if picture:
            changes["new_image"] = C._image_text(picture)
        if given or picture:
            warnings.append("Meta reviews the changed ad again, and it may not run until that is done.")
            warnings.append("Likes, comments and shares stay with the old version. To compare both, copy the ad and change "
                            "the copy instead.")
            if _issues(ad):
                warnings.append(f"Meta reports a problem with the ad: {_issues(ad)[0]}")
    if name and name != ad.get("name"):
        changes |= {"current_name": ad.get("name"), "new_name": name}
    else:
        name = ""
    if not given and not picture and not name:
        return {"error": "The ad already has this content; nothing to change."}
    payload = {"given": given, "picture": picture, "name": name, "creative_id": str(creative.get("id") or ""),
               "ad_set_id": str(_dict(ad.get("adset")).get("id") or "")}
    return W._store(operation, "ad", ad_id, account, changes, payload, warnings=warnings)


def _current_ad(config: AdLoopConfig, plan: ChangePlan) -> dict:
    ad = W.fetch(config, plan.customer_id, "ad", plan.entity_id, fields=_AD_FIELDS)
    if ad is None:
        raise ValueError(W._missing("ad", plan.entity_id, plan.customer_id))
    if str(_dict(ad.get("creative")).get("id") or "") != plan.apply_payload()["creative_id"]:
        raise ValueError("The ad's content changed in Meta since the draft; draft again.")
    return ad


def _apply_ad(config: AdLoopConfig, plan: ChangePlan) -> dict:
    from adloop.safety.outcomes import PartialApplyError

    ad, data, account = _current_ad(config, plan), plan.apply_payload(), plan.customer_id
    send: dict[str, Any] = {"name": data["name"]} if data["name"] else {}
    new_id = ""
    if data["given"] or data["picture"]:
        try:
            image_hash = C._upload_image(config, account, data["picture"]) if data["picture"] else ""
            body = new_creative(_dict(ad.get("creative")), data["given"], image_hash=image_hash)
            new_id = str(meta_post(config, f"act_{account}/adcreatives", body).get("id") or "")
        except MetaAdsApiError as exc:
            if exc.kind == "rate_limited":
                raise
            # A creative nobody uses shows nowhere: the ad is as it was.
            raise ValueError(f"{C._explained(exc)} The ad is unchanged.") from None
        if not new_id:
            raise ValueError("Meta did not return the new content; the ad is unchanged. Draft it again.")
        send["creative"] = {"creative_id": new_id}

    def arrived() -> bool:
        now = W.fetch(config, account, "ad", plan.entity_id, fields=_AD_FIELDS) or {}
        return ((not new_id or str(_dict(now.get("creative")).get("id")) == new_id)
                and (not data["name"] or now.get("name") == data["name"]))

    try:
        confirmed = _change(config, plan, send, arrived)
    except PartialApplyError:
        raise
    except Exception as exc:
        if getattr(exc, "kind", "") == "rate_limited":
            raise
        raise ValueError(f"{exc} The ad is unchanged.") from None
    result = {"entity_type": "ad", "entity_id": plan.entity_id, "name": data["name"] or data.get("entity_name"),
              "changed": sorted([*data["given"], *(["image"] if data["picture"] else []), *(["name"] if data["name"] else [])]),
              **confirmed}
    stored = C._read_back(config, plan.entity_id, ad=True)
    result["effective_status"] = stored.get("effective_status")
    if stored.get("preview_shareable_link"):
        result["preview_link"] = stored["preview_shareable_link"]
    return result


# ---------------------------------------------------------------------------
# Dry run and apply
# ---------------------------------------------------------------------------


def preflight(config: AdLoopConfig, plan: ChangePlan) -> dict:
    data = plan.apply_payload()
    if plan.operation == "meta_update_targeting":
        now = W.fetch(config, plan.customer_id, "ad_set", plan.entity_id, fields=_AD_SET_FIELDS)
        if now is None:
            raise ValueError(W._missing("ad_set", plan.entity_id, plan.customer_id))
        if _plain(_dict(now.get("targeting"))) != _plain(data["before"]):
            raise ValueError("The audience changed in Meta since the draft; draft again.")
        return {"ad_account_id": plan.customer_id, "entity": now.get("name"), "unchanged_since_draft": True}

    ad = _current_ad(config, plan)
    checks: dict[str, Any] = {"ad_account_id": plan.customer_id, "entity": ad.get("name"), "unchanged_since_draft": True}
    if not data["given"] and not data["picture"]:
        return checks
    if data["picture"]:
        C._image_bytes(data["picture"])
        checks["images"] = "unchanged since the draft; sent to Meta only when you apply"
    # As if it were a new ad in the same ad set: Meta checks the content and creates nothing.
    body = {"name": str(ad.get("name")), "adset_id": data["ad_set_id"], "status": "PAUSED",
            "creative": new_creative(_dict(ad.get("creative")), data["given"]), "execution_options": ["validate_only"]}
    return checks | C.checked(config, plan, f"act_{plan.customer_id}/ads", body)


def apply_plan(config: AdLoopConfig, plan: ChangePlan) -> dict:
    if plan.operation == "meta_update_ad":
        return _apply_ad(config, plan)
    preflight(config, plan)
    return _apply_targeting(config, plan)


__all__ = ["OPERATIONS", "apply_plan", "draft_meta_ad_update", "draft_meta_targeting_update", "new_creative",
           "new_targeting", "preflight"]
