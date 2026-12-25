"""Meta Ads write tools: draft → preview → (dry run) → apply.

Same gate as the other platforms: a draft reads the target, validates the
request, runs the safety guards, stores a :class:`ChangePlan` and returns its
preview; ``confirm_and_apply`` recognises the ``meta_`` prefix and hands the
plan to :func:`preflight` (dry run) or :func:`apply_plan`.

- **Dry run**: Meta documents ``execution_options=["validate_only"]`` for new
  objects and for campaign updates, not for updates of ad sets and ads. A call
  that ignored it would change the account, so the dry run sends nothing: it
  reads the target again, confirms that the fields the plan changes still hold
  the values the preview showed, and checks the caps again. The apply does the
  same first, so a change made in Ads Manager meanwhile is not overwritten.
- **Money**: budgets, bids and spending limits go out in the currency's
  smallest unit (:func:`to_minor`).
- **Where the budget sits**: on the campaign or on its ad sets, never on both.
  Moving it, or switching between daily and lifetime, restructures the
  campaign and is left to Ads Manager.
- **After the apply** the target is read once more, so the answer reports what
  Meta stored and not only that it accepted the call.

Changes need the ``ads_management`` permission, which reading does not.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from contextlib import suppress
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any

from adloop.meta_ads.auth import MetaAdsApiError
from adloop.meta_ads.client import meta_get, meta_post, read_rows
from adloop.meta_ads.read import (
    _WHOLE_UNIT_CURRENCIES,
    _account_insights,
    _budget,
    _dict,
    _dicts,
    _issues,
    _num,
    _today,
    account_meta,
)

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig
    from adloop.safety.preview import ChangePlan

PLATFORM = "meta"
OPERATIONS = ("meta_set_status", "meta_update_campaign", "meta_update_ad_set")
WRITE_SCOPE = "ads_management"

# Each list holds a field only that kind of object has, so an id of another
# kind is refused by Meta instead of being changed as something it is not.
_FIELDS = {
    "campaign": (
        "id,account_id,name,status,effective_status,objective,buying_type,bid_strategy,daily_budget,"
        "lifetime_budget,spend_cap,start_time,stop_time,issues_info"
    ),
    "ad_set": (
        "id,account_id,name,status,effective_status,optimization_goal,billing_event,bid_strategy,bid_amount,"
        "daily_budget,lifetime_budget,start_time,end_time,learning_stage_info,issues_info,"
        "campaign{id,name,status,bid_strategy,daily_budget,lifetime_budget,start_time,stop_time}"
    ),
    "ad": (
        "id,account_id,name,status,effective_status,issues_info,"
        "adset{id,name,status,end_time},campaign{id,name,status,stop_time}"
    ),
}
ENTITY_TYPES = tuple(_FIELDS)
_WORDS = {"campaign": "campaign", "ad_set": "ad set", "ad": "ad"}
_STATUS = {"pause": "PAUSED", "enable": "ACTIVE"}
# What keeps something from delivering although it is switched on.
_HELD = {"DISAPPROVED", "WITH_ISSUES", "PENDING_REVIEW", "PENDING_BILLING_INFO"}
# Meta's documented value for "no spending limit".
_NO_SPEND_CAP = 922337203685478
# What bid_amount means under each strategy that takes one.
_BID_LABEL = {
    "COST_CAP": "average cost per result to aim for",
    "LOWEST_COST_WITH_BID_CAP": "highest bid per auction",
    "TARGET_COST": "target cost per result",
}
NAME_MAX = 400
_LIFETIME_HEADROOM = 1.1  # A lifetime budget has to stay 10 % above what is spent.


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def to_minor(amount: float, currency: str | None) -> int:
    """An amount in the account currency as Meta's whole number of smallest units."""
    factor = 1 if str(currency or "").upper() in _WHOLE_UNIT_CURRENCIES else 100
    return int((Decimal(str(amount)) * factor).to_integral_value(rounding=ROUND_HALF_UP))


def _validation_error(details: list[str]) -> dict:
    return {"error": "Validation failed", "details": details}


def _blocked(operation: str, config: AdLoopConfig) -> dict | None:
    from adloop.safety.guards import blocked_operation_error

    return blocked_operation_error(operation, config.safety)


def _amount(value: Any, name: str, errors: list[str]) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        number = math.nan
    if not math.isfinite(number):
        errors.append(f"{name} must be a number in the account currency, got {value!r}.")
        return None
    number = round(number, 2)
    if number <= 0:
        errors.append(f"{name} must be above 0.")
        return None
    return number


def _whole_units(currency: str | None, amounts: dict[str, float | None]) -> str | None:
    """Meta takes no fractions of a currency it counts in whole units."""
    if str(currency or "").upper() not in _WHOLE_UNIT_CURRENCIES:
        return None
    odd = [name for name, amount in amounts.items() if amount is not None and amount != int(amount)]
    return f"{currency} has no smaller unit at Meta: give {', '.join(odd)} as a whole number." if odd else None


def _id(value: Any, name: str, errors: list[str]) -> str:
    text = str(value or "").strip()
    if not (text.isascii() and text.isdigit()):
        errors.append(f"{name} must be the numeric id from the read tools, got {value!r}.")
    return text


def _new_name(value: Any, errors: list[str]) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > NAME_MAX:
        errors.append(f"name is {len(text)} characters; Meta takes {NAME_MAX}.")
    return text


def _moment(value: Any) -> datetime | None:
    """A Meta timestamp (``2026-12-30T10:21:00+0100``)."""
    try:
        return datetime.strptime(str(value or ""), "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _end_of_day(day: date, zone_name: str) -> datetime:
    from zoneinfo import ZoneInfo

    return datetime.combine(day, time(23, 59, 59), tzinfo=ZoneInfo(zone_name))


def _shown_day(value: Any, zone_name: str) -> str:
    from zoneinfo import ZoneInfo

    moment = _moment(value)
    return moment.astimezone(ZoneInfo(zone_name)).strftime("%Y-%m-%d %H:%M") if moment else "none"


def _account_label(meta: dict) -> str:
    return f"{meta.get('name')} ({meta['ad_account_id']})"


def may_not_change(config: AdLoopConfig, *, also: tuple[str, ...] = ()) -> dict | None:
    """An error when Meta lists the token's permissions and one that is needed is missing.

    ``also`` names permissions besides the one for changes: an ad speaks for a
    page, which takes access to pages.

    Asked before the draft: a change nobody can apply should not be approved
    first. Tokens that cannot list their permissions are left to Meta's answer.
    """
    from adloop.runtime import deployment_mode

    try:
        payload = meta_get(config, "me/permissions")
    except MetaAdsApiError:
        return None
    granted = {str(p.get("permission")) for p in _dicts(payload.get("data")) if p.get("status") == "granted"}
    missing = [scope for scope in (WRITE_SCOPE, *also) if scope not in granted]
    if not granted or not missing:
        return None
    if WRITE_SCOPE in missing:
        error = f"The Meta connection can only read: its token has no {WRITE_SCOPE} permission."
    else:
        error = f"The Meta connection may not use your pages: its token has no {' and no '.join(missing)} permission."
    return {
        "error": error,
        "hint": (
            "Make the change in Meta's Ads Manager."
            if deployment_mode() == "server"
            else f"Create a token with {', '.join(missing)} as well as ads_read, then run `adloop meta-login` again."
        ),
        "auth_error": "META_ADS_READ_ONLY_TOKEN" if WRITE_SCOPE in missing else "META_ADS_NO_PAGE_ACCESS",
    }


def fetch(
    config: AdLoopConfig, account: str, entity_type: str, entity_id: str, *, fields: str = "",
) -> dict | None:
    """The object as Meta stores it, or None when this ad account has none of that kind."""
    try:
        entity = meta_get(config, entity_id, {"fields": fields or _FIELDS[entity_type]})
    except MetaAdsApiError as exc:
        # An unknown field means the id belongs to another kind of object.
        if exc.kind == "not_found" or "nonexisting field" in str(exc):
            return None
        raise
    # The token may reach several accounts, and an id alone names none.
    if str(entity.get("account_id") or "").removeprefix("act_") != account:
        return None
    return entity


def _missing(entity_type: str, entity_id: str, account: str) -> str:
    return (f"Ad account {account} has no {_WORDS[entity_type]} with the id {entity_id}. Take the id from "
            f"get_meta_{entity_type}s.")


def _store(operation: str, entity_type: str, entity_id: str, account: str, changes: dict, payload: dict,
           *, warnings: list[str], double: bool = False) -> dict:
    """Store a plan: ``changes`` is what the person approves, ``payload`` what the apply sends."""
    from adloop.safety.guards import store_draft
    from adloop.safety.preview import ChangePlan

    plan = ChangePlan(
        platform=PLATFORM, operation=operation, entity_type=entity_type, entity_id=entity_id,
        customer_id=account, requires_double_confirm=double,
        changes={k: v for k, v in changes.items() if v is not None},
        apply_only_payload={"ad_account_id": account, **payload},
    )
    return store_draft(plan, warnings=warnings)


def find_new(config: AdLoopConfig, edge: str, name: str, since: datetime, *, stamp: str = "created_time") -> str:
    """The id of an object that appeared under this name since ``since``, or an empty string."""
    for row in read_rows(config, edge, {}, fields=("id", "name", stamp)).rows:
        made = row.get(stamp)
        created = (datetime.fromtimestamp(float(made), tz=timezone.utc) if str(made or "").isdigit() else _moment(made))
        if row.get("name") == name and created and created >= since - timedelta(minutes=1):
            return str(row.get("id") or "")
    return ""


def create_or_look(
    config: AdLoopConfig, path: str, body: dict, *, find: Callable[[], str], what: str, check_with: str,
    id_key: str = "id", explain: Callable[[MetaAdsApiError], Exception] | None = None,
) -> str:
    """Send one creation and return the new id.

    A lost answer is looked up with ``find``. When that settles nothing, the
    outcome is reported as unknown, which retires the plan: sending it again
    could create everything twice.
    """
    from adloop.safety.outcomes import PartialApplyError

    lost: MetaAdsApiError | None = None
    new_id = ""
    try:
        new_id = str(meta_post(config, path, body).get(id_key) or "")
    except MetaAdsApiError as exc:
        if exc.kind not in ("timeout", "temporary"):
            raise (explain(exc) if explain else exc) from None
        lost = exc
    if not new_id:
        with suppress(Exception):  # reported below as unknown
            new_id = find()
    if not new_id:
        raise PartialApplyError(
            f"Meta did not confirm {what}" + (f" ({lost})" if lost else "")
            + f". It may or may not exist: check with {check_with} before drafting it again.", unknown=True,
        ) from None
    return new_id


# ---------------------------------------------------------------------------
# Budgets over time
# ---------------------------------------------------------------------------


def spent_so_far(config: AdLoopConfig, entity_id: str) -> float:
    """What the campaign or ad set has spent in all, in the account currency."""
    rows = _dicts(meta_get(config, f"{entity_id}/insights", {"fields": "spend", "date_preset": "maximum"}).get("data"))
    return _num(rows[0].get("spend")) or 0.0 if rows else 0.0


def _per_day(left: float, start: Any, end: datetime | None) -> float:
    """What is left of a lifetime budget per day until the end.

    Counted from now when it already runs. Without an end the whole amount
    could go in a day.
    """
    if end is None:
        return round(left, 2)
    begins = max(filter(None, (_moment(start), _now())))
    days = max((end - begins).total_seconds() / 86_400, 1)
    return round(max(left, 0) / days, 2)


def _over_cap(per_day: float, config: AdLoopConfig) -> str | None:
    from adloop.safety.guards import SafetyViolation, check_budget_cap

    try:
        check_budget_cap(per_day, config.safety)
    except SafetyViolation as e:
        return f"{e}. That is what is left of the lifetime budget, divided by the days until the end."
    return None


def _too_low(lifetime: float, spent: float, currency: str) -> str | None:
    lowest = math.ceil(round(spent * _LIFETIME_HEADROOM * 100, 4)) / 100
    if lifetime >= lowest:
        return None
    return (f"{spent:.2f} {currency} are spent already, and Meta wants a lifetime budget at least 10 % above that: "
            f"{lowest:.2f} {currency} is the lowest it takes. Pause it instead to stop the spending.")


def _campaign_end(config: AdLoopConfig, campaign: dict, changed: dict[str, datetime | None] | None = None) -> datetime | None:
    """When the last ad set of a campaign ends; None when one runs without an end.

    ``changed`` holds the new ends of ad sets a plan is about to move.
    """
    stop = _moment(campaign.get("stop_time"))
    if stop and not changed:
        return stop
    ends = []
    for ad_set in read_rows(config, f"{campaign['id']}/adsets", {}, fields=("id", "status", "end_time")).rows:
        if ad_set.get("status") != "ACTIVE" and str(ad_set.get("id")) not in (changed or {}):
            continue
        ends.append((changed or {}).get(str(ad_set.get("id")), _moment(ad_set.get("end_time"))))
    if not ends or None in ends:
        return stop
    return min(filter(None, (max(ends), stop)))


def _budget_change(kind: str, current: float, new: float, currency: str, warnings: list[str]) -> bool:
    """Warnings about a new budget; True when it needs the second confirmation."""
    from adloop.safety.guards import requires_double_confirmation

    if kind == "daily":
        warnings.append(
            "Meta may spend more than the daily budget on a single day; over a week it stays within seven times "
            f"the daily budget ({new * 7:.2f} {currency})."
        )
    if new > current * 2:
        warnings.append(f"This more than doubles the {kind} budget ({current:.2f} → {new:.2f} {currency}).")
    return requires_double_confirmation("meta_update_budget", current_budget=current, proposed_budget=new)


def _learning_warning(ad_set: dict) -> list[str]:
    stage = str(_dict(ad_set.get("learning_stage_info")).get("status") or "").upper()
    if stage == "LEARNING":
        return ["The ad set is in the learning phase; a larger change starts it over."]
    return ["A larger budget or bid change can put the ad set back into the learning phase."]


def _limit_refusal(config: AdLoopConfig, account: str, campaign: dict, limit: float, currency: str) -> str | None:
    """Why Meta would refuse this spending limit, known before anybody approves it.

    A lifetime budget takes the limit's place. That holds for a campaign with
    one, and also (undocumented, seen live) when ad sets with lifetime
    budgets share them.
    """
    taken = _budget(campaign.get("lifetime_budget"), currency) is not None
    if not taken:
        try:
            shared = meta_get(config, str(campaign["id"]), {"fields": "is_adset_budget_sharing_enabled"})
        except MetaAdsApiError as exc:
            if exc.kind == "rate_limited":
                raise
            shared = {}
        taken = bool(shared.get("is_adset_budget_sharing_enabled")) and any(
            _budget(a.get("lifetime_budget"), currency)
            for a in read_rows(config, f"{campaign['id']}/adsets", {}, fields=("id", "lifetime_budget")).rows
        )
    if taken:
        return ("Meta takes no spending limit for a campaign that runs on a lifetime budget: that budget already is "
                "the most it can spend. Change the lifetime budget instead.")
    lowest = _budget(meta_get(config, f"act_{account}", {"fields": "min_campaign_group_spend_cap"})
                     .get("min_campaign_group_spend_cap"), currency)
    if lowest and limit < lowest:
        return f"The lowest spending limit Meta takes in this account is {lowest:.2f} {currency}."
    return None


# ---------------------------------------------------------------------------
# Drafts
# ---------------------------------------------------------------------------


def _switched_on_inside(config: AdLoopConfig, campaign: dict, currency: str) -> tuple[dict, list[str]]:
    """What starts to spend when a campaign without a budget of its own is enabled."""
    rows = [a for a in read_rows(config, f"{campaign['id']}/adsets", {},
                                 fields=("id", "name", "status", "daily_budget", "lifetime_budget")).rows
            if a.get("status") == "ACTIVE"]
    if not rows:
        return {}, ["None of its ad sets is switched on, so it won't deliver until one is."]
    daily = round(sum(_budget(a.get("daily_budget"), currency) or 0 for a in rows), 2)
    lifetime = round(sum(_budget(a.get("lifetime_budget"), currency) or 0 for a in rows), 2)
    return {
        "ad_sets_switched_on": len(rows),
        "ad_sets_daily_budget": daily or None,
        "ad_sets_lifetime_budget": lifetime or None,
    }, []


def _enable_context(config: AdLoopConfig, meta: dict, entity_type: str, entity: dict) -> tuple[dict, list[str]]:
    """What enabling starts, and what would still keep it from delivering."""
    currency = str(meta.get("currency") or "")
    facts: dict[str, Any] = {}
    warnings = _account_insights(meta)

    if entity_type != "ad":
        # Named unlike a changed budget, so a change log doesn't show one.
        facts["runs_on_daily_budget"] = _budget(entity.get("daily_budget"), currency)
        facts["runs_on_lifetime_budget"] = _budget(entity.get("lifetime_budget"), currency)
        if entity_type == "campaign" and not any(facts.values()):
            more, notes = _switched_on_inside(config, entity, currency)
            facts.update(more)
            warnings += notes
        daily = facts["runs_on_daily_budget"] or facts.get("ad_sets_daily_budget") or 0
        if daily > config.safety.max_daily_budget:
            warnings.append(
                f"It spends up to {daily:.2f} {currency} a day, more than AdLoop's limit of "
                f"{config.safety.max_daily_budget:.2f} for budgets it sets itself."
            )

    held = str(entity.get("effective_status") or "")
    reasons = _issues(entity)
    if held in _HELD or reasons:
        warnings.append(f"Meta reports {held or 'issues'}" + (f": {reasons[0]}" if reasons else "")
                        + ". Enabling does not solve that.")
    for key, word in (("adset", "ad set"), ("campaign", "campaign")):
        parent = _dict(entity.get(key))
        if parent and parent.get("status") != "ACTIVE":
            warnings.append(f"Its {word} '{parent.get('name')}' is {parent.get('status')}, so it still won't deliver.")
    ends = [m for m in (_moment(entity.get("stop_time")), _moment(entity.get("end_time")),
                        _moment(_dict(entity.get("adset")).get("end_time")),
                        _moment(_dict(entity.get("campaign")).get("stop_time"))) if m]
    if ends and min(ends) < _now():
        warnings.append(f"Its end date ({min(ends):%Y-%m-%d}) has passed, so it won't deliver until that is moved.")
    return facts, warnings


def draft_meta_status(
    config: AdLoopConfig,
    *,
    action: str,
    ad_account_id: str = "",
    entity_type: str = "",
    entity_id: str = "",
) -> dict:
    """Draft pausing or enabling a campaign, ad set or ad."""
    operation = "meta_set_status"
    if blocked := _blocked(operation, config):
        return blocked
    entity_type = (entity_type or "").strip().lower().replace("adset", "ad_set")
    errors: list[str] = []
    if entity_type not in ENTITY_TYPES:
        errors.append(f"entity_type must be one of {list(ENTITY_TYPES)}, got '{entity_type}'.")
    entity_id = _id(entity_id, "entity_id", errors)
    if errors:
        return _validation_error(errors)
    if refusal := may_not_change(config):
        return refusal

    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    entity = fetch(config, account, entity_type, entity_id)
    if entity is None:
        return {"error": _missing(entity_type, entity_id, account)}
    current, target = str(entity.get("status") or ""), _STATUS[action]
    if current == target:
        return {"error": f"It is already {target}; nothing to change."}
    if current not in _STATUS.values():
        return {"error": f"The {_WORDS[entity_type]} is {current}, and Meta doesn't let that be undone."}

    facts: dict[str, Any] = {}
    warnings: list[str] = []
    if action == "enable":
        facts, warnings = _enable_context(config, meta, entity_type, entity)
    elif entity_type != "ad":
        warnings.append("Pausing stops every ad in it.")
    changes = {
        "entity_name": entity.get("name"),
        "campaign_name": _dict(entity.get("campaign")).get("name"),
        "ad_account": _account_label(meta),
        "current_status": current,
        "target_status": target,
        **({"currency": meta.get("currency"), **facts} if any(facts.values()) else {}),
    }
    return _store(operation, entity_type, entity_id, account, changes, {"send": {"status": target}},
                  warnings=warnings)


def _fingerprint(entity: dict, fields: list[str]) -> dict:
    """The current values of the fields a plan rests on, compared again at apply."""
    return {f: entity.get(f) for f in dict.fromkeys(fields)}


def _open_for_changes(entity: dict, entity_type: str) -> str | None:
    status = str(entity.get("status") or "")
    if status in ("ARCHIVED", "DELETED"):
        return f"The {_WORDS[entity_type]} is {status}; its settings can't be changed any more."
    return None


def _new_budget(
    config: AdLoopConfig, entity: dict, entity_id: str, *, daily: float | None, lifetime: float | None,
    end: datetime | None, currency: str, what: str,
) -> tuple[dict, dict, list[str], bool] | str:
    """The checks campaign and ad set budgets share: (changes, payload, warnings, double) or a refusal."""
    from adloop.safety.guards import SafetyViolation, check_budget_cap

    now_daily = _budget(entity.get("daily_budget"), currency)
    now_lifetime = _budget(entity.get("lifetime_budget"), currency)
    warnings: list[str] = []
    if daily is not None:
        if now_daily is None:
            return (f"The {what} runs on a lifetime budget ({now_lifetime:.2f} {currency}). Give lifetime_budget; "
                    "switching to a daily budget is done in Ads Manager.")
        try:
            check_budget_cap(daily, config.safety)
        except SafetyViolation as e:
            return str(e)
        double = _budget_change("daily", now_daily, daily, currency, warnings)
        return ({"current_daily_budget": now_daily, "new_daily_budget": daily}, {"daily_budget": daily}, warnings, double)

    if now_lifetime is None:
        return (f"The {what} runs on a daily budget ({now_daily:.2f} {currency}). Give daily_budget; switching to a "
                "lifetime budget is done in Ads Manager.")
    spent = spent_so_far(config, entity_id)
    if refusal := _too_low(lifetime, spent, currency):
        return refusal
    per_day = _per_day(lifetime - spent, entity.get("start_time"), end)
    if refusal := _over_cap(per_day, config):
        return refusal
    double = _budget_change("lifetime", now_lifetime, lifetime, currency, warnings)
    return (
        {"current_lifetime_budget": now_lifetime, "new_lifetime_budget": lifetime, "spent_so_far": round(spent, 2),
         "daily_equivalent": per_day},
        {"lifetime_budget": lifetime, "per_day": per_day}, warnings, double,
    )


def draft_meta_campaign_update(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    campaign_id: str = "",
    daily_budget: float | None = None,
    lifetime_budget: float | None = None,
    spending_limit: float | None = None,
    remove_spending_limit: bool = False,
    name: str = "",
) -> dict:
    """Draft a new budget, spending limit or name for one campaign."""
    operation = "meta_update_campaign"
    if blocked := _blocked(operation, config):
        return blocked
    errors: list[str] = []
    campaign_id = _id(campaign_id, "campaign_id", errors)
    daily = _amount(daily_budget, "daily_budget", errors)
    lifetime = _amount(lifetime_budget, "lifetime_budget", errors)
    limit = _amount(spending_limit, "spending_limit", errors)
    if daily is not None and lifetime is not None:
        errors.append("Give daily_budget or lifetime_budget, not both.")
    if limit is not None and remove_spending_limit:
        errors.append("Give spending_limit or remove_spending_limit, not both.")
    name = _new_name(name, errors)
    if not errors and daily is None and lifetime is None and limit is None and not remove_spending_limit and not name:
        errors.append("Nothing to change: give daily_budget, lifetime_budget, spending_limit, remove_spending_limit "
                      "or name.")
    if errors:
        return _validation_error(errors)
    if refusal := may_not_change(config):
        return refusal

    meta = account_meta(config, ad_account_id)
    account, currency = meta["ad_account_id"], str(meta.get("currency") or "")
    if problem := _whole_units(currency, {"daily_budget": daily, "lifetime_budget": lifetime, "spending_limit": limit}):
        return _validation_error([problem])
    campaign = fetch(config, account, "campaign", campaign_id)
    if campaign is None:
        return {"error": _missing("campaign", campaign_id, account)}
    if refusal := _open_for_changes(campaign, "campaign"):
        return {"error": refusal}

    changes: dict[str, Any] = {
        "entity_name": campaign.get("name"),
        "ad_account": _account_label(meta),
        "campaign_status": campaign.get("status"),
        "currency": currency,
    }
    send: dict[str, Any] = {}
    payload: dict[str, Any] = {}
    fields: list[str] = []
    warnings: list[str] = []
    double = False

    if daily is not None or lifetime is not None:
        if not (_budget(campaign.get("daily_budget"), currency) or _budget(campaign.get("lifetime_budget"), currency)):
            return {"error": "The campaign has no budget of its own; its ad sets hold it. Use update_meta_ad_set "
                             "(get_meta_ad_sets shows the amounts)."}
        end = _campaign_end(config, campaign) if lifetime is not None else None
        checked = _new_budget(config, campaign, campaign_id, daily=daily, lifetime=lifetime, end=end,
                              currency=currency, what="campaign")
        if isinstance(checked, str):
            return {"error": checked}
        more, checks, notes, double = checked
        changes.update(more)
        payload.update(checks)
        warnings += notes
        warnings.append("Meta spreads a campaign budget over the ad sets by itself. A larger change can put them back "
                        "into the learning phase.")
        send |= ({"daily_budget": to_minor(daily, currency)} if daily is not None
                 else {"lifetime_budget": to_minor(lifetime, currency)})
        fields += ["daily_budget", "lifetime_budget"]

    current_limit = _budget(campaign.get("spend_cap"), currency)
    if limit is not None:
        if refusal := _limit_refusal(config, account, campaign, limit, currency):
            return {"error": refusal}
        spent = spent_so_far(config, campaign_id)
        if limit <= spent:
            return {"error": f"{spent:.2f} {currency} are spent already, so a limit of {limit:.2f} would stop the "
                             "campaign at once. Pause it instead, or give a higher limit."}
        changes.update(current_spend_cap=current_limit, new_spend_cap=limit,
                       spent_so_far=round(spent, 2))
        warnings.append("The campaign stops once it has spent this much in all, whatever its budget says.")
        send["spend_cap"] = to_minor(limit, currency)
        fields.append("spend_cap")
    elif remove_spending_limit:
        if current_limit is None:
            return {"error": "The campaign has no spending limit to remove."}
        changes.update(current_spend_cap=current_limit, new_spend_cap="none")
        warnings.append("Without the limit, only its budget and end date hold the campaign back.")
        send["spend_cap"] = _NO_SPEND_CAP
        fields.append("spend_cap")
        double = True

    if name:
        changes.update(current_name=campaign.get("name"), new_name=name)
        send["name"] = name
        fields.append("name")

    return _store(operation, "campaign", campaign_id, account, changes,
                  {"send": send, "fingerprint": _fingerprint(campaign, fields), **payload},
                  warnings=warnings, double=double)


def draft_meta_ad_set_update(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    ad_set_id: str = "",
    daily_budget: float | None = None,
    lifetime_budget: float | None = None,
    bid: float | None = None,
    end_date: str = "",
    remove_end_date: bool = False,
    name: str = "",
) -> dict:
    """Draft a new budget, bid, end date or name for one ad set."""
    from adloop.safety.guards import SafetyViolation, check_bid_increase

    operation = "meta_update_ad_set"
    if blocked := _blocked(operation, config):
        return blocked
    errors: list[str] = []
    ad_set_id = _id(ad_set_id, "ad_set_id", errors)
    daily = _amount(daily_budget, "daily_budget", errors)
    lifetime = _amount(lifetime_budget, "lifetime_budget", errors)
    new_bid = _amount(bid, "bid", errors)
    end_day: date | None = None
    if end_date:
        try:
            end_day = datetime.strptime(str(end_date).strip(), "%Y-%m-%d").date()
        except ValueError:
            errors.append(f"end_date must be a date as YYYY-MM-DD, got {end_date!r}.")
    if daily is not None and lifetime is not None:
        errors.append("Give daily_budget or lifetime_budget, not both.")
    if end_date and remove_end_date:
        errors.append("Give end_date or remove_end_date, not both.")
    name = _new_name(name, errors)
    if not errors and not any((daily, lifetime, new_bid, end_day, remove_end_date, name)):
        errors.append("Nothing to change: give daily_budget, lifetime_budget, bid, end_date, remove_end_date or name.")
    if errors:
        return _validation_error(errors)
    if refusal := may_not_change(config):
        return refusal

    meta = account_meta(config, ad_account_id)
    account, currency = meta["ad_account_id"], str(meta.get("currency") or "")
    if problem := _whole_units(currency, {"daily_budget": daily, "lifetime_budget": lifetime, "bid": new_bid}):
        return _validation_error([problem])
    ad_set = fetch(config, account, "ad_set", ad_set_id)
    if ad_set is None:
        return {"error": _missing("ad_set", ad_set_id, account)}
    if refusal := _open_for_changes(ad_set, "ad_set"):
        return {"error": refusal}
    campaign = _dict(ad_set.get("campaign"))
    own_lifetime = _budget(ad_set.get("lifetime_budget"), currency)
    own_budget = bool(own_lifetime or _budget(ad_set.get("daily_budget"), currency))
    campaign_lifetime = _budget(campaign.get("lifetime_budget"), currency)
    today, zone = _today(meta.get("time_zone"))

    changes: dict[str, Any] = {
        "entity_name": ad_set.get("name"),
        "campaign_name": campaign.get("name"),
        "ad_account": _account_label(meta),
        "ad_set_status": ad_set.get("status"),
        "currency": currency,
    }
    send: dict[str, Any] = {}
    payload: dict[str, Any] = {}
    fields: list[str] = []
    warnings: list[str] = []
    double = False

    old_end = _moment(ad_set.get("end_time"))
    new_end = old_end
    if end_day is not None:
        new_end = _end_of_day(end_day, zone)
        start = _moment(ad_set.get("start_time"))
        if end_day < today:
            return {"error": f"end_date {end_day} is in the past (the account's time zone is {zone}; today is {today})."}
        if start and new_end - max(start, _now()) < timedelta(hours=24) and _budget(ad_set.get("daily_budget"), currency):
            warnings.append("That leaves less than 24 hours to run, which Meta may refuse for a daily budget.")
        if start and new_end <= start:
            return {"error": f"end_date {end_day} is before the ad set starts ({_shown_day(ad_set.get('start_time'), zone)})."}
        send["end_time"] = new_end.strftime("%Y-%m-%dT%H:%M:%S%z")
        changes["new_end_date"] = f"{end_day} 23:59"
        warnings.append(f"The ad set runs until the end of that day ({zone}).")
    elif remove_end_date:
        if old_end is None:
            return {"error": "The ad set has no end date to remove."}
        if own_lifetime or campaign_lifetime:
            return {"error": "With a lifetime budget Meta needs an end date. Move it with end_date instead."}
        new_end = None
        send["end_time"] = 0  # Meta's value for "runs without an end".
        changes["new_end_date"] = "none (runs until paused)"
        warnings.append("Without an end date, the ad set keeps spending until it is paused.")
        double = True
    if "end_time" in send:
        changes["current_end_date"] = _shown_day(ad_set.get("end_time"), zone)
        fields.append("end_time")

    if daily is not None or lifetime is not None:
        if not own_budget:
            return {"error": f"The campaign '{campaign.get('name')}' holds the budget and Meta spreads it over the ad "
                             f"sets. Use update_meta_campaign with campaign_id {campaign.get('id')}."}
        checked = _new_budget(config, ad_set, ad_set_id, daily=daily, lifetime=lifetime, end=new_end,
                              currency=currency, what="ad set")
        if isinstance(checked, str):
            return {"error": checked}
        more, checks, notes, larger = checked
        changes.update(more)
        payload.update(checks)
        warnings += notes
        double = double or larger
        send |= ({"daily_budget": to_minor(daily, currency)} if daily is not None
                 else {"lifetime_budget": to_minor(lifetime, currency)})
        fields += ["daily_budget", "lifetime_budget", *(["end_time"] if lifetime is not None else [])]
    elif new_end and (old_end is None or new_end < old_end) and (own_lifetime or campaign_lifetime):
        # The same lifetime budget in fewer days is a higher budget per day.
        holder_id = ad_set_id if own_lifetime else str(campaign.get("id"))
        holder = ad_set if own_lifetime else campaign
        end = new_end if own_lifetime else _campaign_end(config, campaign, {ad_set_id: new_end})
        per_day = _per_day((own_lifetime or campaign_lifetime) - spent_so_far(config, holder_id),
                           holder.get("start_time"), end)
        if refusal := _over_cap(per_day, config):
            return {"error": refusal}
        changes["daily_equivalent"] = per_day
        payload["per_day"] = per_day
        if own_lifetime:
            fields.append("lifetime_budget")

    if new_bid is not None:
        strategy = str(ad_set.get("bid_strategy") or campaign.get("bid_strategy") or "LOWEST_COST_WITHOUT_CAP")
        if strategy not in _BID_LABEL:
            return {"error": (
                "The ad set aims for a return on ad spend, not a bid; change the ROAS goal in Ads Manager."
                if strategy == "LOWEST_COST_WITH_MIN_ROAS"
                else f"The ad set has no bid to change: Meta bids by itself ({strategy}). A cost or bid limit is a "
                     "different bid strategy, set in Ads Manager."
            )}
        current_bid = _budget(ad_set.get("bid_amount"), currency)
        try:
            check_bid_increase(current_bid or 0, new_bid, config.safety)
        except SafetyViolation as e:
            return {"error": str(e)}
        changes.update(bid_type=_BID_LABEL[strategy], current_bid=current_bid, new_bid=new_bid)
        if current_bid and new_bid < current_bid * 0.8:
            warnings.append("A much lower limit can stop delivery, because the ad set then wins fewer auctions.")
        send["bid_amount"] = to_minor(new_bid, currency)
        payload["bid"] = new_bid
        fields += ["bid_amount", "bid_strategy"]

    if send.keys() - {"end_time"}:
        warnings += _learning_warning(ad_set)
    if name:
        changes.update(current_name=ad_set.get("name"), new_name=name)
        send["name"] = name
        fields.append("name")
    return _store(operation, "ad_set", ad_set_id, account, changes,
                  {"send": send, "fingerprint": _fingerprint(ad_set, fields), **payload},
                  warnings=warnings, double=double)


# ---------------------------------------------------------------------------
# Dry run and apply
# ---------------------------------------------------------------------------


def _target(config: AdLoopConfig, plan: ChangePlan) -> dict:
    entity = fetch(config, plan.customer_id, plan.entity_type, plan.entity_id)
    if entity is None:
        raise ValueError(_missing(plan.entity_type, plan.entity_id, plan.customer_id))
    return entity


def _elsewhere(operation: str) -> Any:
    """The module that carries out this operation, when it isn't this one."""
    from adloop.meta_ads import ab_tests, audience_write, automation, copies, create, edit

    return next((m for m in (create, copies, edit, audience_write, automation, ab_tests) if operation in m.OPERATIONS), None)


def preflight(config: AdLoopConfig, plan: ChangePlan) -> dict:
    """Read the target again and re-check the gates; sends nothing."""
    from adloop.safety.guards import check_bid_increase, check_budget_cap

    if module := _elsewhere(plan.operation):
        return module.preflight(config, plan)
    if plan.operation not in OPERATIONS:
        raise ValueError(f"Unknown Meta operation: {plan.operation}")
    data = plan.apply_payload()
    entity = _target(config, plan)
    checks: dict[str, Any] = {"ad_account_id": plan.customer_id, "entity": entity.get("name")}
    if plan.operation == "meta_set_status":
        now = str(entity.get("status") or "")
        if now != data.get("current_status"):
            raise ValueError(f"The status changed since the draft ({data.get('current_status')} → {now}); draft again.")
        return checks | {"status_now": now}

    for field, before in (data.get("fingerprint") or {}).items():
        if entity.get(field) != before:
            raise ValueError(f"{field} changed in Meta since the draft; draft again.")
    if data.get("daily_budget") is not None:
        check_budget_cap(float(data["daily_budget"]), config.safety)
        checks["budget_cap_ok"] = True
    if data.get("lifetime_budget") is not None and (
        refusal := _too_low(float(data["lifetime_budget"]), spent_so_far(config, plan.entity_id), str(data.get("currency") or ""))
    ):
        raise ValueError(refusal)
    if data.get("per_day") is not None:
        if refusal := _over_cap(float(data["per_day"]), config):
            raise ValueError(refusal)
        checks["budget_cap_ok"] = True
    if data.get("bid") is not None:
        current = _budget(entity.get("bid_amount"), data.get("currency"))
        check_bid_increase(current or 0, float(data["bid"]), config.safety)
        checks["bid_cap_ok"] = True
    return checks | {"unchanged_since_draft": True}


def _stored(entity: dict, field: str, sent: Any) -> bool:
    """Whether Meta holds the value that was sent."""
    held = entity.get(field)
    if field == "end_time":
        return _moment(held) == (_moment(sent) if sent else None)
    if field == "spend_cap" and sent == _NO_SPEND_CAP:
        return held in (None, "", "0", 0, str(sent), sent)
    return str(held) == str(sent)


def apply_plan(config: AdLoopConfig, plan: ChangePlan) -> dict:
    """Execute a Meta plan. Called by ``confirm_and_apply`` after the gate.

    Runs :func:`preflight` again first: a dry run can be hours old, and the
    plan must still describe the live object when it is applied.
    """
    from adloop.safety.outcomes import PartialApplyError

    if module := _elsewhere(plan.operation):
        return module.apply_plan(config, plan)
    preflight(config, plan)
    data = plan.apply_payload()
    send: dict[str, Any] = data["send"]
    what = f"{_WORDS[plan.entity_type]} {plan.entity_id}"
    lost: MetaAdsApiError | None = None
    try:
        answer = meta_post(config, plan.entity_id, send)
        if answer.get("success") is False:
            raise MetaAdsApiError(f"Meta did not carry out the change to {what}.", kind="invalid_request")
    except MetaAdsApiError as exc:
        if exc.kind == "permission":
            raise ValueError(
                f"{exc} Changes need the {WRITE_SCOPE} permission and a role in the ad account that may edit "
                "campaigns, not only view them."
            ) from None
        if exc.kind not in ("timeout", "temporary"):
            raise
        lost = exc  # The change may have arrived all the same: look.

    try:
        entity = _target(config, plan)
        missing = [field for field, value in send.items() if not _stored(entity, field, value)]
    except Exception:  # noqa: BLE001 - the change itself is done; only the look afterwards failed
        entity, missing = {}, None
    if lost is not None and missing != []:
        if missing is not None and len(missing) == len(send):
            raise ValueError(f"{lost} Nothing changed at Meta; try again.") from None
        raise PartialApplyError(
            f"Meta did not confirm the change to {what}. It may or may not have arrived: check it with "
            f"get_meta_{plan.entity_type}s before drafting it again.", unknown=True,
        ) from None

    result = {
        "entity_type": plan.entity_type, "entity_id": plan.entity_id, "name": data.get("entity_name"),
        **({"status": send["status"], "effective_status": entity.get("effective_status")} if "status" in send
           else {"currency": data.get("currency"), **{k: v for k, v in data.items() if k.startswith("new_")}}),
    }
    if missing:
        result["warning"] = (
            f"Meta accepted the change, but still shows another value for {', '.join(missing)}. It can take a moment; "
            f"check it with get_meta_{plan.entity_type}s."
        )
    elif missing is None:
        result["note"] = "Meta accepted the change; reading it back failed, so it is not confirmed by a second look."
    else:
        result["confirmed"] = "Read back from Meta after the change."
        if entity.get("effective_status") == "IN_PROCESS":
            result["note"] = "Meta is still processing the change; that usually takes a few minutes."
    return result


__all__ = [
    "ENTITY_TYPES", "OPERATIONS", "apply_plan", "draft_meta_ad_set_update", "draft_meta_campaign_update",
    "draft_meta_status", "preflight", "to_minor",
]
