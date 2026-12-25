"""Copying Meta campaigns, ad sets and ads through ``POST /{id}/copies``.

- **Paused**: the copy itself is created paused. What it contains keeps its
  own on/off status, so switching on the copy starts what was on in the
  original, and nothing runs before.
- **Piece by piece**: Meta copies at most three ads along in one call, so the
  ad sets and ads of a larger copy are copied one after the other. When one
  of them fails, the answer names what exists by then, and the plan is
  retired.
- **No check-only mode** is documented for copies: the dry run reads the
  original again and compares it with the preview.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from datetime import time as day_time
from typing import TYPE_CHECKING, Any

from adloop.meta_ads import write as W
from adloop.meta_ads.auth import MetaAdsApiError
from adloop.meta_ads.client import read_rows
from adloop.meta_ads.create import _day, _explained, _read_back
from adloop.meta_ads.read import _GONE, _budget, _dict, _issues, account_meta

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig
    from adloop.safety.preview import ChangePlan

OPERATIONS = ("meta_copy_entity",)
MAX_OBJECTS = 25
_SHOWN_NAMES = 10
_SUFFIX = "(copy)"
_FIELDS = {
    "campaign": "id,account_id,name,status,objective,daily_budget,lifetime_budget,start_time,stop_time",
    "ad_set": (
        "id,account_id,name,status,optimization_goal,daily_budget,lifetime_budget,start_time,end_time,"
        "campaign{id,name,status,objective,daily_budget,lifetime_budget}"
    ),
    "ad": "id,account_id,name,status,issues_info,adset{id,name,status,optimization_goal},campaign{id,name}",
}
_BUDGET_FIELDS = ("daily_budget", "lifetime_budget")
_EDGE = {"campaign": "campaigns", "ad_set": "adsets", "ad": "ads"}
_NEW_ID = {"campaign": "copied_campaign_id", "ad_set": "copied_adset_id", "ad": "copied_ad_id"}
# Meta copies an ad set for the EU only when it names who benefits and who pays.
_NO_EU_NAMES = {3858079, 3858081}


def _inside(config: AdLoopConfig, entity_type: str, entity_id: str) -> tuple[list[dict], list[dict]]:
    """(ad sets, ads) that belong to it, without archived and deleted ones."""
    ad_sets: list[dict] = []
    if entity_type == "ad":
        return [], []
    if entity_type == "campaign":
        ad_sets = read_rows(config, f"{entity_id}/adsets", {}, fields=(
            "id", "name", "status", *_BUDGET_FIELDS, "start_time", "end_time")).rows
    ads = read_rows(config, f"{entity_id}/ads", {}, fields=("id", "name", "status", "adset_id")).rows
    return ([s for s in ad_sets if s.get("status") not in _GONE], [a for a in ads if a.get("status") not in _GONE])


def _print_of(source: dict, ad_sets: list[dict], ads: list[dict]) -> dict:
    """What the preview rests on, compared again when the copy is made."""
    return {
        "source": {k: source.get(k) for k in ("name", *_BUDGET_FIELDS, "start_time", "end_time", "stop_time")},
        "ad_sets": {str(s["id"]): [s.get(k) for k in _BUDGET_FIELDS] for s in ad_sets},
        "ads": sorted(str(a["id"]) for a in ads),
    }


def _budget_refusal(
    config: AdLoopConfig, holder: dict, currency: str, start: datetime | None, end: datetime | None,
) -> str | None:
    """Why the copied budget is above the limit AdLoop holds itself to."""
    from adloop.safety.guards import SafetyViolation, check_budget_cap

    daily, lifetime = (_budget(holder.get(k), currency) for k in _BUDGET_FIELDS)
    if daily is not None:
        try:
            check_budget_cap(daily, config.safety)
        except SafetyViolation as e:
            return f"'{holder.get('name')}': {e}. A copy takes the budget along; lower it first or copy it in Ads Manager."
    if lifetime is not None:
        began, ends = W._moment(holder.get("start_time")), W._moment(holder.get("end_time") or holder.get("stop_time"))
        if end is None and ends and began and ends < W._now():
            end = W._now() + (ends - began)  # Meta keeps the length of a finished one and starts it anew.
        per_day = W._per_day(lifetime, (start or began or W._now()).strftime("%Y-%m-%dT%H:%M:%S%z"), end or ends)
        if refusal := W._over_cap(per_day, config):
            return f"'{holder.get('name')}': {refusal}"
    return None


def _target_campaign(config: AdLoopConfig, account: str, campaign_id: str, source: dict, currency: str) -> dict | str:
    """The campaign an ad set is copied into, or why it can't be."""
    target = W.fetch(config, account, "campaign", campaign_id, fields=_FIELDS["campaign"])
    if target is None:
        return W._missing("campaign", campaign_id, account)
    if refusal := W._open_for_changes(target, "campaign"):
        return refusal
    now = _dict(source.get("campaign"))
    if target.get("objective") != now.get("objective"):
        return (f"The ad set's campaign works toward {now.get('objective')}, '{target.get('name')}' toward "
                f"{target.get('objective')}. Meta copies an ad set only between campaigns with the same objective.")

    def holds(campaign: dict) -> bool:
        return any(_budget(campaign.get(k), currency) for k in _BUDGET_FIELDS)

    if holds(target) != holds(now):
        return ("One of the two campaigns holds the budget itself and the other leaves it to its ad sets, so the ad set "
                "doesn't fit. Create a new ad set with draft_meta_ad_set instead.")
    return target


def draft_meta_copy(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    entity_type: str = "",
    entity_id: str = "",
    name_suffix: str = _SUFFIX,
    campaign_id: str = "",
    ad_set_id: str = "",
    start_date: str = "",
    end_date: str = "",
) -> dict:
    """Draft a copy of a campaign, ad set or ad with everything in it."""
    operation = "meta_copy_entity"
    if blocked := W._blocked(operation, config):
        return blocked
    errors: list[str] = []
    entity_type = (entity_type or "").strip().lower().replace("adset", "ad_set")
    if entity_type not in W.ENTITY_TYPES:
        errors.append(f"entity_type must be one of {list(W.ENTITY_TYPES)}, got '{entity_type}'.")
    entity_id = W._id(entity_id, "entity_id", errors)
    campaign_id = W._id(campaign_id, "campaign_id", errors) if campaign_id else ""
    ad_set_id = W._id(ad_set_id, "ad_set_id", errors) if ad_set_id else ""
    start_day, end_day = _day(start_date, "start_date", errors), _day(end_date, "end_date", errors)
    suffix = " ".join(str(name_suffix or _SUFFIX).split())
    if campaign_id and entity_type != "ad_set":
        errors.append("campaign_id names the campaign an ad set is copied into; leave it out here.")
    if ad_set_id and entity_type != "ad":
        errors.append("ad_set_id names the ad set an ad is copied into; leave it out here.")
    if (start_date or end_date) and entity_type == "ad":
        errors.append("An ad has no dates of its own: leave start_date and end_date out.")
    if errors:
        return W._validation_error(errors)
    if refusal := W.may_not_change(config):
        return refusal

    meta = account_meta(config, ad_account_id)
    account, currency = meta["ad_account_id"], str(meta.get("currency") or "")
    source = W.fetch(config, account, entity_type, entity_id, fields=_FIELDS[entity_type])
    if source is None:
        return {"error": W._missing(entity_type, entity_id, account)}
    if refusal := W._open_for_changes(source, entity_type):
        return {"error": refusal.replace("its settings can't be changed any more", "it can't be copied")}
    new_name = f"{source.get('name')} {suffix}"
    if len(new_name) > W.NAME_MAX:
        return W._validation_error([f"The new name would have {len(new_name)} characters; Meta takes {W.NAME_MAX}."])

    ad_sets, ads = _inside(config, entity_type, entity_id)
    parts = 1 + len(ad_sets) + len(ads)
    if parts > MAX_OBJECTS:
        smaller = ("Copy its ad sets one by one (entity_type ad_set) into a new campaign, or use Ads Manager."
                   if entity_type == "campaign" else "Copy it in Ads Manager, or pause or archive ads it doesn't need.")
        return {"error": f"It has {len(ad_sets)} ad sets and {len(ads)} ads, and AdLoop copies up to {MAX_OBJECTS} objects "
                         f"in one go. {smaller}"}

    today, zone = W._today(meta.get("time_zone"))
    from zoneinfo import ZoneInfo

    if start_day is not None and start_day < today:
        return {"error": f"start_date {start_day} is in the past (the account's time zone is {zone}; today is {today})."}
    if end_day is not None and end_day < (start_day or today):
        return {"error": f"end_date {end_day} is before the start ({start_day or today})."}
    start = (datetime.combine(start_day, day_time(0, 0), tzinfo=ZoneInfo(zone))
             if start_day is not None and start_day > today else None)
    end = W._end_of_day(end_day, zone) if end_day is not None else None
    if end is not None and end - (start or W._now()) < timedelta(hours=24):
        return {"error": "Meta needs at least 24 hours between the start and the end."}

    # Every budget that is copied along holds to the same limit as a new one.
    if entity_type == "campaign" and end is None and _budget(source.get("lifetime_budget"), currency):
        last = max((m for s in ad_sets if (m := W._moment(s.get("end_time")))), default=None)
        source = {**source, "stop_time": source.get("stop_time") or (last and last.strftime("%Y-%m-%dT%H:%M:%S%z"))}
    for holder in (source, *ad_sets) if entity_type != "ad" else ():
        if refusal := _budget_refusal(config, holder, currency, start, end):
            return {"error": refusal}

    into: str | None = None
    warnings: list[str] = []
    if campaign_id:
        target = _target_campaign(config, account, campaign_id, source, currency)
        if isinstance(target, str):
            return {"error": target}
        into = f"{target.get('name')} ({campaign_id})"
    elif ad_set_id:
        target = W.fetch(config, account, "ad_set", ad_set_id, fields=_FIELDS["ad_set"])
        if target is None:
            return {"error": W._missing("ad_set", ad_set_id, account)}
        if refusal := W._open_for_changes(target, "ad_set"):
            return {"error": refusal}
        if target.get("optimization_goal") != _dict(source.get("adset")).get("optimization_goal"):
            warnings.append("The two ad sets work toward different goals; Meta may refuse the ad there.")
        into = f"{target.get('name')} ({ad_set_id})"
    elif entity_type != "campaign":
        parent = _dict(source.get("campaign" if entity_type == "ad_set" else "adset"))
        into = f"{parent.get('name')} ({parent.get('id')}), the same as the original"

    if entity_type != "ad":
        warnings.append("Only the copy itself is paused. What is in it keeps its on/off status, so enabling the copy "
                        "starts what is on in the original.")
        over = [s for s in ((source,) if entity_type == "ad_set" else ad_sets)
                if (m := W._moment(s.get("end_time"))) and m < W._now()]
        if over and end is None:
            warnings.append("The original has ended. Meta keeps its length and starts the copy anew; give end_date to choose "
                            "the end.")
    if entity_type == "ad_set" and any(_budget(source.get(k), currency) for k in _BUDGET_FIELDS):
        warnings.append("The copy has its own budget on top of the original's. Two ad sets with the same audience also "
                        "bid against each other.")
    if entity_type == "ad" and (reasons := _issues(source)):
        warnings.append(f"Meta reports a problem with the original: {reasons[0]}")
    if ads or entity_type == "ad":
        warnings.append("Meta reviews the copied ads before they run.")

    def total(field: str) -> float | None:
        return round(sum(_budget(s.get(field), currency) or 0 for s in ad_sets), 2) or None

    def names(rows: list[dict]) -> list[str] | None:
        more = [f"and {len(rows) - _SHOWN_NAMES} more"] if len(rows) > _SHOWN_NAMES else []
        return [str(r.get("name")) for r in rows[:_SHOWN_NAMES]] + more or None

    changes = {
        "entity_name": new_name,
        "ad_account": W._account_label(meta),
        "copy_of": f"{source.get('name')} ({entity_id})",
        "copied_into": into,
        "status_on_create": "PAUSED",
        "ad_sets": names(ad_sets),
        "ads": names(ads),
        "daily_budget": _budget(source.get("daily_budget"), currency),
        "lifetime_budget": _budget(source.get("lifetime_budget"), currency),
        "ad_sets_daily_budget": total("daily_budget"),
        "ad_sets_lifetime_budget": total("lifetime_budget"),
        "start_date": str(start_day) if start else None,
        "end_date": f"{end_day} 23:59" if end_day else None,
        "currency": currency if entity_type != "ad" else None,
    }
    dates = {k: v.strftime("%Y-%m-%dT%H:%M:%S%z") for k, v in (("start_time", start), ("end_time", end)) if v}
    payload = {
        "suffix": f" {suffix}", "name": new_name, "dates": dates, "campaign_id": campaign_id, "ad_set_id": ad_set_id,
        "print": _print_of(source, ad_sets, ads),
    }
    return W._store(operation, entity_type, entity_id, account, changes, payload, warnings=warnings)


def _original(config: AdLoopConfig, plan: ChangePlan) -> tuple[dict, list[dict], list[dict]]:
    """The original with its parts, if it is still what the preview showed."""
    kind, data = plan.entity_type, plan.apply_payload()
    source = W.fetch(config, plan.customer_id, kind, plan.entity_id, fields=_FIELDS[kind])
    if source is None:
        raise ValueError(W._missing(kind, plan.entity_id, plan.customer_id))
    ad_sets, ads = _inside(config, kind, plan.entity_id)
    now, before = _print_of(source, ad_sets, ads), data["print"]
    now["source"].pop("stop_time")  # worked out from the ad sets for the preview
    if now != {**before, "source": {k: v for k, v in before["source"].items() if k != "stop_time"}}:
        raise ValueError("The original changed in Meta since the draft; draft again.")
    return source, ad_sets, ads


def preflight(config: AdLoopConfig, plan: ChangePlan) -> dict:
    """The dry run: the original is still what the preview showed. Sends nothing."""
    source, ad_sets, ads = _original(config, plan)
    return {"ad_account_id": plan.customer_id, "original": source.get("name"), "ad_sets": len(ad_sets), "ads": len(ads),
            "unchanged_since_draft": True}


def _why(exc: MetaAdsApiError) -> Exception:
    if exc.subcode in _NO_EU_NAMES:
        return ValueError(f"{exc} The original doesn't name who benefits from the ads and who pays, which Meta requires in "
                          "the EU. Create a new ad set with draft_meta_ad_set, or add both to the original in Ads Manager.")
    return _explained(exc)


def apply_plan(config: AdLoopConfig, plan: ChangePlan) -> dict:
    """Make the copy, then copy what belongs into it."""
    from adloop.safety.outcomes import PartialApplyError

    _source, ad_sets, ads = _original(config, plan)
    data, kind, account = plan.apply_payload(), plan.entity_type, plan.customer_id
    dates = data["dates"]

    def copy(what: str, source_id: str, body: dict, parent: str, name: str) -> str:
        began = W._now()
        return W.create_or_look(
            config, f"{source_id}/copies", body, id_key=_NEW_ID[what], explain=_why,
            what=f"the copy of {W._WORDS[what]} '{name}'", check_with=f"get_meta_{what}s for '{name}'",
            find=lambda: W.find_new(config, f"{parent}/{_EDGE[what]}", name, began),
        )

    parent = {"campaign": f"act_{account}", "ad_set": data["campaign_id"], "ad": data["ad_set_id"]}[kind]
    if not parent:
        parent = str(_dict(_source.get("campaign" if kind == "ad_set" else "adset")).get("id"))
    body: dict[str, Any] = {
        "status_option": "PAUSED",
        "rename_options": {"rename_strategy": "ONLY_TOP_LEVEL_RENAME", "rename_suffix": data["suffix"]},
    }
    if kind != "ad":
        body["deep_copy"] = False
    if kind == "ad_set":
        body |= dates | ({"campaign_id": data["campaign_id"]} if data["campaign_id"] else {})
    if kind == "ad" and data["ad_set_id"]:
        body["adset_id"] = data["ad_set_id"]
    new_id = copy(kind, plan.entity_id, body, parent, data["name"])

    along = {"status_option": "INHERITED_FROM_SOURCE", "rename_options": {"rename_strategy": "NO_RENAME"}}
    made: dict[str, Any] = {f"{kind}_id": new_id, "ad_sets": [], "ads": []}
    try:
        homes = {plan.entity_id: new_id} if kind == "ad_set" else {}
        for s in ad_sets:
            homes[str(s["id"])] = copy("ad_set", str(s["id"]), along | dates | {"campaign_id": new_id, "deep_copy": False},
                                       new_id, str(s.get("name")))
            made["ad_sets"].append(homes[str(s["id"])])
        for a in ads:
            home = homes[plan.entity_id if kind == "ad_set" else str(a["adset_id"])]
            made["ads"].append(copy("ad", str(a["id"]), along | {"adset_id": home}, home, str(a.get("name"))))
    except Exception as exc:  # noqa: BLE001 - the copy exists by now, whatever went wrong
        raise PartialApplyError(
            f"The copy is incomplete: {len(made['ad_sets'])} of {len(ad_sets)} ad sets and {len(made['ads'])} of {len(ads)} ads "
            f"are in it. {exc} The new {W._WORDS[kind]} {new_id} is paused, so nothing runs. Add what is missing or delete it "
            "in Ads Manager.", created=made,
        ) from None

    stored = _read_back(config, new_id, ad=kind == "ad")
    result: dict[str, Any] = {
        f"{kind}_id": new_id, "name": stored.get("name") or data["name"], "status": stored.get("status") or "PAUSED",
        "effective_status": stored.get("effective_status"),
        **({"ad_sets_copied": len(ad_sets)} if kind == "campaign" else {}),
        **({"ads_copied": len(ads)} if kind != "ad" else {}),
        "next_step": f"Check it, then enable it with enable_meta_entity (entity_type {kind}, entity_id {new_id}).",
    }
    if stored.get("status") not in (None, "PAUSED"):
        result["warning"] = f"Meta shows the copy as {stored['status']}, although it was made paused. Check it now."
    if stored.get("preview_shareable_link"):
        result["preview_link"] = stored["preview_shareable_link"]
    return result


__all__ = ["MAX_OBJECTS", "OPERATIONS", "apply_plan", "draft_meta_copy", "preflight"]
