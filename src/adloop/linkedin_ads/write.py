"""LinkedIn Ads write tools: draft → preview → (dry run) → apply.

Same gate as the other platforms: a draft function reads the target,
validates the request, runs the safety guards, stores a :class:`ChangePlan`
and returns its preview; ``confirm_and_apply`` recognises the ``linkedin_``
prefix and hands the plan to :func:`preflight` (dry run) or
:func:`apply_plan`.

The Marketing API has no validate-only mode, so the dry run re-reads the
target, confirms that the fields the plan changes still hold the values
the preview showed, and re-runs the budget and bid caps. Nothing is sent.
The real apply runs the same preflight first, so a change made in Campaign
Manager after the preview is refused instead of overwritten. Changes go out
as Rest.li partial updates (``{"patch": {"$set": ..., "$delete": [...]}}``),
which leave every other field as it is.

Development tier allows changes on a few ad accounts only; LinkedIn's
refusal for any other account is passed on as it comes.
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from adloop.linkedin_ads.client import li_get, li_write, urn, urn_id
from adloop.linkedin_ads.read import _money, _ms_date, account_meta

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig
    from adloop.safety.preview import ChangePlan

PLATFORM = "linkedin"
ENTITY_TYPES = ("campaign_group", "campaign", "creative")
OPERATIONS = ("linkedin_set_status", "linkedin_update_campaign", "linkedin_update_campaign_group")
# Creating campaign groups, campaigns and ads lives in create.py, lead forms in
# lead_forms.py; preflight and apply_plan hand their plans on.

# Bidding under these optimization targets is LinkedIn's own; a bid amount
# changes nothing there.
AUTO_BIDDING = {
    "MAX_IMPRESSION", "MAX_CLICK", "MAX_CONVERSION", "MAX_VIDEO_VIEW",
    "MAX_LEAD", "MAX_QUALIFIED_LEAD", "MAX_REACH",
}
_BID_LABEL = {
    "TARGET_COST_PER_CLICK": "target cost per click",
    "TARGET_COST_PER_IMPRESSION": "target cost per 1,000 impressions",
    "TARGET_COST_PER_VIDEO_VIEW": "target cost per video view",
    "CAP_COST_AND_MAXIMIZE_CLICKS": "cost cap per click",
    "CAP_COST_AND_MAXIMIZE_IMPRESSIONS": "cost cap per 1,000 impressions",
    "CAP_COST_AND_MAXIMIZE_VIDEO_VIEWS": "cost cap per video view",
    "CAP_COST_AND_MAXIMIZE_LEADS": "cost cap per lead",
}
# Statuses a pause or an enable can start from.
_PAUSABLE = {"ACTIVE"}
_ENABLEABLE = {"PAUSED", "DRAFT"}
_STATUS = {"pause": "PAUSED", "enable": "ACTIVE"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _validation_error(details: list[str]) -> dict:
    return {"error": "Validation failed", "details": details}


def _blocked(operation: str, config: AdLoopConfig) -> dict | None:
    from adloop.safety.guards import blocked_operation_error

    return blocked_operation_error(operation, config.safety)


def _store(operation: str, entity_type: str, entity_id: str, account: str, changes: dict,
           payload: dict, *, warnings: list[str] | None = None, double: bool = False) -> dict:
    """Store a plan: ``changes`` is what the person approves, ``payload`` what the apply sends."""
    from adloop.safety.guards import store_draft
    from adloop.safety.preview import ChangePlan

    plan = ChangePlan(
        platform=PLATFORM, operation=operation, entity_type=entity_type, entity_id=str(entity_id),
        customer_id=account, requires_double_confirm=double,
        changes={k: v for k, v in changes.items() if v is not None},
        apply_only_payload=payload,
    )
    return store_draft(plan, warnings=warnings)


def entity_path(account: str, entity_type: str, entity_id: str) -> str:
    entity_id = urn_id(entity_id)
    if entity_type == "campaign_group":
        return f"adAccounts/{account}/adCampaignGroups/{entity_id}"
    if entity_type == "campaign":
        return f"adAccounts/{account}/adCampaigns/{entity_id}"
    return f"adAccounts/{account}/creatives/{quote(urn('sponsoredCreative', entity_id), safe='')}"


def fetch(config: AdLoopConfig, account: str, entity_type: str, entity_id: str) -> dict | None:
    """The entity as LinkedIn stores it, or None when it is not in the account."""
    from adloop.linkedin_ads.auth import LinkedInAdsApiError

    try:
        entity = li_get(config, entity_path(account, entity_type, entity_id))
    except LinkedInAdsApiError as exc:
        if getattr(exc, "status", None) in (403, 404):
            return None
        raise
    return entity or None


def _status_field(entity_type: str) -> str:
    return "intendedStatus" if entity_type == "creative" else "status"


def _name(entity: dict, entity_type: str) -> str:
    if entity_type == "creative":
        return str(entity.get("name") or f"Ad {urn_id(entity.get('id'))}")
    return str(entity.get("name") or urn_id(entity.get("id")))


def _not_serving(entity: dict) -> list[str]:
    statuses = [str(s) for s in entity.get("servingStatuses") or [] if str(s) != "RUNNABLE"]
    return statuses


def _parse_day(value: str, name: str) -> date:
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"{name} must be a date as YYYY-MM-DD, got {value!r}.") from exc


def _end_of_day_ms(day: date) -> int:
    """The last millisecond of a UTC day: LinkedIn's days are UTC."""
    moment = datetime.combine(day, time(23, 59, 59, 999000), tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


def _amount(value: Any, name: str, errors: list[str]) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = round(float(value), 2)
    except (TypeError, ValueError):
        errors.append(f"{name} must be a number in the account currency, got {value!r}.")
        return None
    if number <= 0:
        errors.append(f"{name} must be above 0.")
        return None
    return number


def _money_value(amount: float, currency: str) -> dict:
    return {"amount": f"{amount:.2f}", "currencyCode": currency}


def total_per_day(total: float, start_ms: Any, end_ms: Any) -> float:
    """What a total budget comes to per day until its end date.

    Counted from now when the campaign already runs: days that have passed
    must not thin out the share. What was spent is not known here, so the
    whole budget counts, as for Reddit's lifetime budgets. Without an end
    date the whole amount could go in a day.
    """
    if not end_ms:
        return round(total, 2)
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    left = int(end_ms) + 1 - max(int(start_ms or 0), now)
    return round(total / max(left // 86_400_000, 1), 2)


def total_budget_refusal(per_day: float, config: AdLoopConfig) -> str | None:
    """The daily cap applied to a total budget that no daily budget holds back."""
    from adloop.safety.guards import SafetyViolation, check_budget_cap

    try:
        check_budget_cap(per_day, config.safety)
    except SafetyViolation as e:
        return f"{e}. That is the total budget divided by the days left until the end date."
    return None


def shares_group_budget(group: dict) -> bool:
    """Whether LinkedIn spends the group's budget across its campaigns (budget
    optimization). Otherwise a group total only limits what they spend."""
    strategy = (group.get("budgetOptimization") or {}).get("budgetOptimizationStrategy")
    return str(strategy or "") == "DYNAMIC"


def li_create(config: AdLoopConfig, path: str, body: dict, what: str) -> dict:
    """POST something new and return the response headers, which name its id.

    LinkedIn creates have no idempotency key. When the answer is lost, the
    thing may exist, so the plan is retired instead of left to be repeated.
    """
    from adloop.linkedin_ads.auth import LinkedInAdsApiError
    from adloop.safety.outcomes import PartialApplyError

    try:
        _, headers = li_write(config, path, body, restli_method="CREATE")
    except LinkedInAdsApiError as exc:
        if 0 < exc.status < 500:
            raise
        raise PartialApplyError(
            f"LinkedIn did not confirm the new {what} ({str(exc).removesuffix('; try again.')}). It may or may "
            "not exist: check Campaign Manager before drafting it again.",
            unknown=True,
        ) from None
    return headers


def _fingerprint(entity: dict, fields: list[str]) -> dict:
    """The current values of the fields a plan changes, compared again at apply."""
    return {field: entity.get(field) for field in fields}


# ---------------------------------------------------------------------------
# Drafts
# ---------------------------------------------------------------------------


def draft_linkedin_status(
    config: AdLoopConfig,
    *,
    action: str,
    ad_account_id: str = "",
    entity_type: str = "",
    entity_id: str = "",
) -> dict:
    """Draft pausing or enabling a campaign group, campaign or ad (creative)."""
    operation = "linkedin_set_status"
    blocked = _blocked(operation, config)
    if blocked:
        return blocked
    entity_type = (entity_type or "").strip().lower()
    entity_id = urn_id(str(entity_id or "").strip())
    errors = []
    if entity_type not in ENTITY_TYPES:
        errors.append(f"entity_type must be one of {list(ENTITY_TYPES)}, got '{entity_type}'")
    if not entity_id.isdigit():
        errors.append("entity_id must be the numeric id from the read tools")
    if errors:
        return _validation_error(errors)

    meta = account_meta(config, ad_account_id)
    account = str(meta["ad_account_id"])
    entity = fetch(config, account, entity_type, entity_id)
    if entity is None:
        return {"error": f"LinkedIn {entity_type.replace('_', ' ')} {entity_id} was not found in ad account {account}."}

    field = _status_field(entity_type)
    current = str(entity.get(field) or "")
    target = _STATUS[action]
    allowed = _PAUSABLE if action == "pause" else _ENABLEABLE
    if current == target:
        return {"error": f"It is already {target}; nothing to change."}
    if current not in allowed:
        return {
            "error": (
                f"A {entity_type.replace('_', ' ')} in status {current} can't be "
                f"{'paused' if action == 'pause' else 'enabled'} here. Archived, completed and "
                "canceled ones stay as they are; change them in Campaign Manager if that is intended."
            )
        }
    review = str((entity.get("review") or {}).get("status") or "")
    if entity_type == "creative" and action == "pause" and review == "PENDING":
        return {"error": "LinkedIn doesn't let an ad be paused while it is in review. Try again after the review."}

    warnings: list[str] = []
    double = False
    if action == "enable" and current == "DRAFT":
        double = True
        warnings.append(
            "This launches a draft: once it is active, LinkedIn starts delivering it and spending "
            "as soon as it has an approved ad and working billing."
        )
    if action == "pause" and entity_type in ("campaign_group", "campaign"):
        warnings.append(
            "Pausing stops every ad in it."
            + (" A paused campaign still counts as active until its end date." if entity_type == "campaign" else "")
        )
    if action == "enable":
        not_serving = _not_serving(entity)
        if not_serving:
            warnings.append(
                "LinkedIn reports serving holds that keep it from delivering even when active: "
                + ", ".join(not_serving) + "."
            )
        parent_type, parent_ref = (
            ("campaign_group", entity.get("campaignGroup")) if entity_type == "campaign"
            else ("campaign", entity.get("campaign")) if entity_type == "creative"
            else ("", None)
        )
        if parent_type and parent_ref:
            parent = fetch(config, account, parent_type, urn_id(parent_ref))
            if parent and str(parent.get("status")) != "ACTIVE":
                warnings.append(
                    f"Its {parent_type.replace('_', ' ')} '{_name(parent, parent_type)}' is "
                    f"{parent.get('status')}, so it still won't deliver."
                )

    changes = {
        "entity_name": _name(entity, entity_type),
        "ad_account": f"{meta.get('name')} ({account})",
        "current_status": current,
        "target_status": target,
    }
    payload = {"ad_account_id": account, "status_field": field}
    return _store(operation, entity_type, entity_id, account, changes, payload, warnings=warnings, double=double)


def draft_linkedin_campaign_update(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    campaign_id: str = "",
    daily_budget: float | None = None,
    total_budget: float | None = None,
    bid: float | None = None,
    end_date: str = "",
    remove_total_budget: bool = False,
    remove_end_date: bool = False,
) -> dict:
    """Draft new budgets, a new bid or a new end date for one campaign."""
    from adloop.safety.guards import SafetyViolation, check_bid_increase, check_budget_cap

    operation = "linkedin_update_campaign"
    blocked = _blocked(operation, config)
    if blocked:
        return blocked
    campaign_id = urn_id(str(campaign_id or "").strip())
    errors: list[str] = []
    if not campaign_id.isdigit():
        errors.append("campaign_id must be the numeric id from get_linkedin_campaigns")
    daily = _amount(daily_budget, "daily_budget", errors)
    total = _amount(total_budget, "total_budget", errors)
    new_bid = _amount(bid, "bid", errors)
    if total is not None and remove_total_budget:
        errors.append("Give total_budget or remove_total_budget, not both.")
    if end_date and remove_end_date:
        errors.append("Give end_date or remove_end_date, not both.")
    if daily is None and total is None and new_bid is None and not end_date and not remove_total_budget and not remove_end_date:
        errors.append("Nothing to change: give daily_budget, total_budget, bid, end_date, remove_total_budget or remove_end_date.")
    end_day = None
    if end_date:
        try:
            end_day = _parse_day(end_date, "end_date")
        except ValueError as exc:
            errors.append(str(exc))
    if errors:
        return _validation_error(errors)
    if daily is not None:
        try:
            check_budget_cap(daily, config.safety)
        except SafetyViolation as e:
            return {"error": str(e)}

    meta = account_meta(config, ad_account_id)
    account = str(meta["ad_account_id"])
    campaign = fetch(config, account, "campaign", campaign_id)
    if campaign is None:
        return {"error": f"LinkedIn campaign {campaign_id} was not found in ad account {account}."}
    status = str(campaign.get("status") or "")
    if status in {"ARCHIVED", "COMPLETED", "CANCELED", "PENDING_DELETION", "REMOVED"}:
        return {"error": f"The campaign is {status}; its settings can't be changed any more."}
    currency = str(meta.get("currency") or (campaign.get("dailyBudget") or {}).get("currencyCode") or "")

    patch_set: dict[str, Any] = {}
    patch_delete: list[str] = []
    changes: dict[str, Any] = {
        "entity_name": _name(campaign, "campaign"),
        "ad_account": f"{meta.get('name')} ({account})",
        "campaign_status": status,
        "currency": currency,
    }
    warnings: list[str] = []
    double = False
    fields: list[str] = []

    if daily is not None:
        current = _money(campaign.get("dailyBudget"))
        changes["current_daily_budget"] = current
        changes["new_daily_budget"] = daily
        patch_set["dailyBudget"] = _money_value(daily, currency)
        fields.append("dailyBudget")
        warnings.append(
            f"LinkedIn may spend up to 150 % of the daily budget on a strong day (up to {round(daily * 1.5, 2)} {currency})."
        )
        if current and daily > current * 2:
            warnings.append(f"This more than doubles the daily budget ({current} → {daily} {currency}).")
    if total is not None:
        current = _money(campaign.get("totalBudget"))
        changes["current_total_budget"] = current
        changes["new_total_budget"] = total
        patch_set["totalBudget"] = _money_value(total, currency)
        fields.append("totalBudget")
    if remove_total_budget:
        current = _money(campaign.get("totalBudget"))
        if current is None:
            return {"error": "The campaign has no total budget to remove."}
        changes["current_total_budget"] = current
        changes["new_total_budget"] = "none (no lifetime limit)"
        patch_delete.append("totalBudget")
        fields.append("totalBudget")
        double = True
        warnings.append("Without a total budget, the campaign keeps spending its daily budget until it ends or is paused.")
    if new_bid is not None:
        target_type = str(campaign.get("optimizationTargetType") or "NONE")
        if target_type in AUTO_BIDDING:
            return {
                "error": (
                    f"The campaign uses automated bidding ({target_type}): LinkedIn sets the bid itself, "
                    "so a bid amount changes nothing. Switch the bidding strategy in Campaign Manager first."
                )
            }
        current = _money(campaign.get("unitCost"))
        if current:
            try:
                check_bid_increase(current, new_bid, config.safety)
            except SafetyViolation as e:
                return {"error": str(e)}
        changes["bid_type"] = _BID_LABEL.get(target_type, f"manual {campaign.get('costType') or ''} bid".strip())
        changes["current_bid"] = current
        changes["new_bid"] = new_bid
        patch_set["unitCost"] = _money_value(new_bid, currency)
        fields.append("unitCost")
    if end_day is not None or remove_end_date:
        run = campaign.get("runSchedule") or {}
        start_ms = run.get("start")
        if not start_ms:
            return {"error": "The campaign has no start date; set its schedule in Campaign Manager."}
        changes["current_end_date"] = _ms_date(run.get("end")) or "none"
        if end_day is not None:
            today = datetime.now(timezone.utc).date()
            start_day = datetime.fromtimestamp(int(start_ms) / 1000, tz=timezone.utc).date()
            if end_day < today:
                return {"error": f"end_date {end_day.isoformat()} is in the past (LinkedIn's days are UTC; today is {today.isoformat()})."}
            if end_day < start_day:
                return {"error": f"end_date {end_day.isoformat()} is before the campaign starts ({start_day.isoformat()})."}
            patch_set["runSchedule"] = {"start": int(start_ms), "end": _end_of_day_ms(end_day)}
            changes["new_end_date"] = end_day.isoformat()
            warnings.append("The campaign runs until the end of that day in UTC.")
        else:
            if not run.get("end"):
                return {"error": "The campaign has no end date to remove."}
            patch_set["runSchedule"] = {"start": int(start_ms)}
            changes["new_end_date"] = "none (runs until paused)"
            double = True
            warnings.append("Without an end date, the campaign keeps running and spending until it is paused.")
        fields.append("runSchedule")

    # Without a daily budget the total budget is what LinkedIn spends from,
    # so its share per day counts against the daily cap.
    per_day = None
    if daily is None and not _money(campaign.get("dailyBudget")):
        if remove_total_budget:
            return {"error": "The campaign has no daily budget, so its total budget is its only limit. Give daily_budget in the same call."}
        total_after = total if total is not None else _money(campaign.get("totalBudget"))
        before, after = campaign.get("runSchedule") or {}, patch_set.get("runSchedule") or campaign.get("runSchedule") or {}
        sooner = after.get("end") != before.get("end") and (
            not after.get("end") or int(after["end"]) < int(before.get("end") or 0)
        )
        if total_after and (total is not None or sooner):
            per_day = total_per_day(total_after, after.get("start"), after.get("end"))
            if refusal := total_budget_refusal(per_day, config):
                return {"error": refusal}
            changes["daily_equivalent"] = per_day
            fields += [f for f in ("dailyBudget", "totalBudget", "runSchedule") if f not in fields]

    serving = _not_serving(campaign)
    if serving:
        warnings.append("LinkedIn reports serving holds on this campaign: " + ", ".join(serving) + ".")
    patch: dict[str, Any] = {}
    if patch_set:
        patch["$set"] = patch_set
    if patch_delete:
        patch["$delete"] = patch_delete
    payload = {"ad_account_id": account, "patch": patch, "fingerprint": _fingerprint(campaign, fields),
               "daily_budget": daily, "total_per_day": per_day, "bid": new_bid}
    return _store(operation, "campaign", campaign_id, account, changes, payload, warnings=warnings, double=double)


def draft_linkedin_campaign_group_update(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    campaign_group_id: str = "",
    total_budget: float | None = None,
    end_date: str = "",
    remove_end_date: bool = False,
) -> dict:
    """Draft a new total budget or end date for one campaign group."""
    operation = "linkedin_update_campaign_group"
    blocked = _blocked(operation, config)
    if blocked:
        return blocked
    group_id = urn_id(str(campaign_group_id or "").strip())
    errors: list[str] = []
    if not group_id.isdigit():
        errors.append("campaign_group_id must be the numeric id from get_linkedin_campaign_groups")
    total = _amount(total_budget, "total_budget", errors)
    if end_date and remove_end_date:
        errors.append("Give end_date or remove_end_date, not both.")
    if total is None and not end_date and not remove_end_date:
        errors.append("Nothing to change: give total_budget, end_date or remove_end_date.")
    end_day = None
    if end_date:
        try:
            end_day = _parse_day(end_date, "end_date")
        except ValueError as exc:
            errors.append(str(exc))
    if errors:
        return _validation_error(errors)

    meta = account_meta(config, ad_account_id)
    account = str(meta["ad_account_id"])
    group = fetch(config, account, "campaign_group", group_id)
    if group is None:
        return {"error": f"LinkedIn campaign group {group_id} was not found in ad account {account}."}
    if group.get("backfilled") and str(meta.get("type") or "") == "ENTERPRISE":
        return {"error": "This is the account's default campaign group; LinkedIn doesn't let its budget or schedule be changed."}
    status = str(group.get("status") or "")
    if status in {"ARCHIVED", "CANCELED", "PENDING_DELETION", "REMOVED"}:
        return {"error": f"The campaign group is {status}; its settings can't be changed any more."}
    currency = str(meta.get("currency") or "")

    patch_set: dict[str, Any] = {}
    fields: list[str] = []
    warnings: list[str] = []
    double = False
    changes: dict[str, Any] = {
        "entity_name": _name(group, "campaign_group"),
        "ad_account": f"{meta.get('name')} ({account})",
        "group_status": status,
        "currency": currency,
    }
    if total is not None:
        changes["current_total_budget"] = _money(group.get("totalBudget"))
        changes["new_total_budget"] = total
        patch_set["totalBudget"] = _money_value(total, currency)
        fields.append("totalBudget")
        warnings.append(
            "LinkedIn spends the group's total budget across its campaigns (budget optimization is on)."
            if shares_group_budget(group)
            else "The group's total budget caps every campaign in it together."
        )
    if end_day is not None or remove_end_date:
        run = group.get("runSchedule") or {}
        start_ms = run.get("start")
        if not start_ms:
            return {"error": "The campaign group has no start date; set its schedule in Campaign Manager."}
        changes["current_end_date"] = _ms_date(run.get("end")) or "none"
        if end_day is not None:
            today = datetime.now(timezone.utc).date()
            if end_day < today:
                return {"error": f"end_date {end_day.isoformat()} is in the past (LinkedIn's days are UTC; today is {today.isoformat()})."}
            patch_set["runSchedule"] = {"start": int(start_ms), "end": _end_of_day_ms(end_day)}
            changes["new_end_date"] = end_day.isoformat()
            warnings.append("Every campaign in the group stops at the end of that day in UTC.")
        else:
            if not run.get("end"):
                return {"error": "The campaign group has no end date to remove."}
            patch_set["runSchedule"] = {"start": int(start_ms)}
            changes["new_end_date"] = "none"
            double = True
            warnings.append("Without an end date, the group's campaigns run until they end or are paused.")
        fields.append("runSchedule")

    # LinkedIn refuses a group total budget without an end date.
    run_after = patch_set.get("runSchedule", group.get("runSchedule") or {})
    has_total = total is not None or _money(group.get("totalBudget")) is not None
    if has_total and not run_after.get("end"):
        return {
            "error": (
                "LinkedIn needs an end date on a campaign group with a total budget: give end_date as well"
                if total is not None
                else "The group has a total budget, and LinkedIn needs an end date with it: the end date can't be removed"
            ) + "."
        }

    per_day = None
    if shares_group_budget(group):
        total_after = total if total is not None else _money(group.get("totalBudget"))
        before_end = (group.get("runSchedule") or {}).get("end")
        sooner = bool(run_after.get("end")) and int(run_after["end"]) < int(before_end or 0)
        if total_after and (total is not None or sooner):
            per_day = total_per_day(total_after, run_after.get("start"), run_after.get("end"))
            if refusal := total_budget_refusal(per_day, config):
                return {"error": refusal}
            changes["daily_equivalent"] = per_day
            fields += [f for f in ("totalBudget", "runSchedule", "budgetOptimization") if f not in fields]

    payload = {"ad_account_id": account, "patch": {"$set": patch_set}, "fingerprint": _fingerprint(group, fields),
               "total_per_day": per_day}
    return _store(operation, "campaign_group", group_id, account, changes, payload, warnings=warnings, double=double)


# ---------------------------------------------------------------------------
# Dry run and apply
# ---------------------------------------------------------------------------


def preflight(config: AdLoopConfig, plan: ChangePlan) -> dict:
    """Re-read the target and re-check the gates; sends nothing."""
    from adloop.linkedin_ads import create, lead_forms
    from adloop.safety.guards import check_bid_increase, check_budget_cap

    if plan.operation in create.OPERATIONS:
        return create.preflight(config, plan)
    if plan.operation in lead_forms.OPERATIONS:
        return lead_forms.preflight(config, plan)
    data = plan.apply_payload()
    account = str(data.get("ad_account_id") or plan.customer_id)
    entity = fetch(config, account, plan.entity_type, plan.entity_id)
    if entity is None:
        raise ValueError(f"LinkedIn {plan.entity_type.replace('_', ' ')} {plan.entity_id} no longer exists in ad account {account}.")
    checks: dict[str, Any] = {"ad_account_id": account, "entity": _name(entity, plan.entity_type)}

    if plan.operation == "linkedin_set_status":
        now = str(entity.get(data.get("status_field") or "status") or "")
        if now != data.get("current_status"):
            raise ValueError(f"The status changed since the draft ({data.get('current_status')} → {now}); draft again.")
        checks["status_now"] = now
        return checks
    if plan.operation in ("linkedin_update_campaign", "linkedin_update_campaign_group"):
        for field, before in (data.get("fingerprint") or {}).items():
            if entity.get(field) != before:
                raise ValueError(f"{field} changed in LinkedIn since the draft; draft again.")
        if data.get("daily_budget") is not None:
            check_budget_cap(float(data["daily_budget"]), config.safety)
            checks["budget_cap_ok"] = True
        if data.get("total_per_day") is not None:
            if refusal := total_budget_refusal(float(data["total_per_day"]), config):
                raise ValueError(refusal)
            checks["budget_cap_ok"] = True
        if data.get("bid") is not None:
            current = _money(entity.get("unitCost"))
            if current:
                check_bid_increase(current, float(data["bid"]), config.safety)
            checks["bid_cap_ok"] = True
        checks["unchanged_since_draft"] = True
        return checks
    raise ValueError(f"Unknown LinkedIn operation: {plan.operation}")


def apply_plan(config: AdLoopConfig, plan: ChangePlan) -> dict:
    """Execute a LinkedIn plan. Called by ``confirm_and_apply`` after the gate.

    Re-runs :func:`preflight` first: a dry run can be minutes or hours old,
    and the plan must still describe the live entity when it is applied.
    """
    from adloop.linkedin_ads import create, lead_forms

    if plan.operation in create.OPERATIONS:
        return create.apply_plan(config, plan)
    if plan.operation in lead_forms.OPERATIONS:
        return lead_forms.apply_plan(config, plan)
    preflight(config, plan)
    data = plan.apply_payload()
    account = str(data.get("ad_account_id") or plan.customer_id)
    path = entity_path(account, plan.entity_type, plan.entity_id)
    if plan.operation == "linkedin_set_status":
        field = data.get("status_field") or "status"
        li_write(config, path, {"patch": {"$set": {field: data["target_status"]}}})
        return {"entity_type": plan.entity_type, "entity_id": plan.entity_id,
                "name": data.get("entity_name"), "status": data["target_status"]}
    if plan.operation in ("linkedin_update_campaign", "linkedin_update_campaign_group"):
        li_write(config, path, {"patch": data["patch"]})
        applied = {k: v for k, v in data.items() if k.startswith("new_")}
        return {"entity_type": plan.entity_type, "entity_id": plan.entity_id,
                "name": data.get("entity_name"), "currency": data.get("currency"), **applied}
    raise ValueError(f"Unknown LinkedIn operation: {plan.operation}")
