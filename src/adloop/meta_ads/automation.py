"""What changes budgets and statuses at Meta by itself: automated rules and scheduled budget increases.

- **Automated rules** (``act_{id}/adrules_library``) are read only. A rule
  changes budgets or statuses later without anybody approving that change, so
  creating one is left to Ads Manager.
- **Scheduled budget increases** (``{id}/budget_schedules``) add an amount to
  a daily budget for a few hours or days and end by themselves. The increase
  comes on top of the daily budget, and both together stay within AdLoop's
  limit. Meta stores an increase without switching budget scheduling on for
  the campaign or ad set (``is_budget_schedule_enabled``), so AdLoop does.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from adloop.meta_ads import create as C
from adloop.meta_ads import write as W
from adloop.meta_ads.auth import MetaAdsApiError
from adloop.meta_ads.client import meta_get, meta_post, read_rows
from adloop.meta_ads.read import _GONE, _budget, _dict, _dicts, _list_cut, _named, _num, _refused_note, _today, account_meta

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig
    from adloop.safety.preview import ChangePlan

OPERATIONS = ("meta_schedule_budget_increase", "meta_end_budget_increase")

_ACTIONS = {
    "PAUSE": "pauses it", "UNPAUSE": "switches it on", "CHANGE_BUDGET": "changes the ad set's budget",
    "CHANGE_CAMPAIGN_BUDGET": "changes the campaign's budget", "CHANGE_BID": "changes the bid",
    "ROTATE": "switches to the next ad", "REBALANCE_BUDGET": "pauses it and moves its budget to the others",
    "NOTIFICATION": "only sends a message", "PING_ENDPOINT": "calls another system",
}
_CHANGES_MONEY = {"CHANGE_BUDGET", "CHANGE_CAMPAIGN_BUDGET", "CHANGE_BID", "REBALANCE_BUDGET", "UNPAUSE"}
_RULE_OPTIONAL = ("evaluation_spec", "execution_spec", "schedule_spec", "created_time", "updated_time")
_SCHEDULE_FIELDS = ("id", "budget_value", "budget_value_type", "time_start", "time_end")
_MIN_HOURS = 3
_MAX_FACTOR = 8  # Budget and increase together, as a multiple of the daily budget.
_MAX_PERIODS = 50
_EDGES = {"campaign": "campaigns", "ad_set": "adsets"}


def _conditions(rows: Any) -> list[dict]:
    return [{"field": f.get("field"), "operator": f.get("operator"), "value": f.get("value")} for f in _dicts(rows)]


def _rule_row(r: dict) -> dict:
    checks, does, when = (_dict(r.get(k)) for k in ("evaluation_spec", "execution_spec", "schedule_spec"))
    kind = str(does.get("execution_type") or "")
    return {
        "rule_id": str(r.get("id") or ""),
        "name": r.get("name"),
        "status": r.get("status"),
        "action": _ACTIONS.get(kind, kind.replace("_", " ").lower() or None),
        "action_type": kind or None,
        "action_details": _conditions(does.get("execution_options")) or None,
        "conditions": _conditions(checks.get("filters")),
        "checked": (str(_dict(checks.get("trigger")).get("type") or "") if checks.get("evaluation_type") == "TRIGGER"
                    else str(when.get("schedule_type") or "")).replace("_", " ").lower() or None,
        "updated": str(r.get("updated_time") or r.get("created_time") or "")[:10] or None,
    }


def _at(value: Any) -> datetime | None:
    """Meta gives these times as Unix seconds or as a timestamp."""
    number = _num(value)
    return datetime.fromtimestamp(number, tz=timezone.utc) if number else W._moment(value)


def _schedule_row(p: dict, currency: str, zone: str) -> dict:
    from zoneinfo import ZoneInfo

    start, end = _at(p.get("time_start")), _at(p.get("time_end"))
    extra = _budget(p.get("budget_value"), currency) if p.get("budget_value_type") == "ABSOLUTE" else None
    return {
        "schedule_id": str(p.get("id") or ""),
        "extra_per_day": extra,
        "percent": _num(p.get("budget_value")) if extra is None else None,
        "start": start.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M") if start else None,
        "end": end.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M") if end else None,
        "over": bool(end and end < W._now()),
    }


def _planned(config: AdLoopConfig, holder_id: str, currency: str, zone: str) -> list[dict]:
    """The increases of one campaign or ad set that are not over yet."""
    rows = read_rows(config, f"{holder_id}/budget_schedules", {}, fields=_SCHEDULE_FIELDS).rows
    return [r for r in (_schedule_row(p, currency, zone) for p in rows) if not r["over"]]


def _switched_on(config: AdLoopConfig, holder_id: str) -> bool:
    return meta_get(config, holder_id, {"fields": "is_budget_schedule_enabled"}).get("is_budget_schedule_enabled") is True


def get_meta_automation(config: AdLoopConfig, *, ad_account_id: str = "") -> dict:
    """Automated rules and scheduled budget increases of an ad account."""
    meta = account_meta(config, ad_account_id)
    account, currency = meta["ad_account_id"], str(meta.get("currency") or "")
    _day, zone = _today(meta.get("time_zone"))
    found = read_rows(config, f"act_{account}/adrules_library", {}, fields=("id", "name", "status"), optional=_RULE_OPTIONAL,
                      limit=100)
    rules = [_rule_row(r) for r in found.rows if r.get("status") != "DELETED"]

    schedules: list[dict] = []
    for level, edge in _EDGES.items():
        for holder in read_rows(config, f"act_{account}/{edge}", {}, fields=("id", "name", "effective_status"),
                                optional=("is_budget_schedule_enabled", f"budget_schedules{{{','.join(_SCHEDULE_FIELDS)}}}"),
                                limit=200).rows:
            if holder.get("effective_status") in _GONE:
                continue
            on = holder.get("is_budget_schedule_enabled") is not False
            schedules += [
                {"level": level, f"{level}_id": str(holder["id"]), "name": holder.get("name"),
                 **_schedule_row(p, currency, zone), "switched_on": on}
                for p in _dicts(_dict(holder.get("budget_schedules")).get("data"))
            ]
    upcoming = [s for s in schedules if not s["over"] and s["switched_on"]]
    stored = [s for s in schedules if not s["over"] and not s["switched_on"]]

    insights = []
    active = [r for r in rules if r["status"] == "ENABLED"]
    spending = [r for r in active if r["action_type"] in _CHANGES_MONEY]
    if spending:
        insights.append(f"{len(spending)} active rule(s) change budgets, bids or statuses without asking: {_named(spending)}. "
                        "Look here first when something changed and nobody remembers doing it.")
    broken = [r for r in rules if r["status"] == "HAS_ISSUES"]
    if broken:
        insights.append(f"{len(broken)} rule(s) have a problem and don't run: {_named(broken)}.")
    if upcoming:
        insights.append(f"{len(upcoming)} budget increase(s) are running or planned: {_named(upcoming, extra='start')}.")
    if stored:
        insights.append(f"{len(stored)} budget increase(s) are stored, but budget scheduling is switched off there, so they "
                        f"are not expected to take effect: {_named(stored, extra='start')}.")
    if not rules and not schedules:
        insights.append("The account has no automated rules and no scheduled budget increases, so nothing changes by itself.")
    result: dict[str, Any] = {
        "ad_account_id": account, "currency": currency, "time_zone": zone,
        "rules": rules, "budget_increases": schedules, "total": len(rules), "insights": insights,
        "note": ("Rules are created and changed in Meta's Ads Manager. Amounts inside a rule's conditions and details are as "
                 "Meta stores them, in the currency's smallest unit (1000 is 10.00). extra_per_day comes on top of the daily "
                 "budget."),
    }
    if found.refused_fields:
        result["notes"] = [_refused_note(found.refused_fields)]
    if found.truncated:
        result.update(_list_cut("rules", "look in Ads Manager under Rules"))
    return result


# ---------------------------------------------------------------------------
# Scheduled budget increase
# ---------------------------------------------------------------------------


def _hour(value: Any, name: str, zone: str, errors: list[str]) -> datetime | None:
    from zoneinfo import ZoneInfo

    text = str(value or "").strip().replace("T", " ")
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(zone))
    except ValueError:
        errors.append(f"{name} must be a time as YYYY-MM-DD HH:MM in the account's time zone ({zone}), got {value!r}.")
        return None


def _overlap(rows: list[dict], start: datetime, end: datetime, zone: str) -> dict | None:
    errors: list[str] = []
    for r in rows:
        begins, ends = (_hour(r[k], k, zone, errors) if r[k] else None for k in ("start", "end"))
        if begins and ends and begins < end and start < ends:
            return r
    return None


def draft_meta_budget_increase(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    entity_type: str = "",
    entity_id: str = "",
    extra_per_day: float | None = None,
    start: str = "",
    end: str = "",
) -> dict:
    """Draft a higher daily budget for a limited time."""
    from adloop.safety.guards import SafetyViolation, check_budget_cap, requires_double_confirmation

    operation = "meta_schedule_budget_increase"
    if blocked := W._blocked(operation, config):
        return blocked
    errors: list[str] = []
    entity_type = (entity_type or "").strip().lower().replace("adset", "ad_set")
    if entity_type not in _EDGES:
        errors.append(f"entity_type must be one of {list(_EDGES)}, got '{entity_type}'.")
    entity_id = W._id(entity_id, "entity_id", errors)
    extra = W._amount(extra_per_day, "extra_per_day", errors)
    if extra is None and not errors:
        errors.append("extra_per_day is required: the amount on top of the daily budget.")
    if errors:
        return W._validation_error(errors)
    if refusal := W.may_not_change(config):
        return refusal

    meta = account_meta(config, ad_account_id)
    account, currency = meta["ad_account_id"], str(meta.get("currency") or "")
    _day, zone = W._today(meta.get("time_zone"))
    begins, ends = _hour(start, "start", zone, errors), _hour(end, "end", zone, errors)
    if problem := W._whole_units(currency, {"extra_per_day": extra}):
        errors.append(problem)
    if begins and ends and ends - begins < timedelta(hours=_MIN_HOURS):
        errors.append(f"Meta takes periods of {_MIN_HOURS} hours or more.")
    if begins and begins < W._now():
        errors.append("start is in the past.")
    if errors:
        return W._validation_error(errors)
    entity = W.fetch(config, account, entity_type, entity_id, fields=f"{W._FIELDS[entity_type]},is_budget_schedule_enabled")
    if entity is None:
        return {"error": W._missing(entity_type, entity_id, account)}
    if refusal := W._open_for_changes(entity, entity_type):
        return {"error": refusal}
    daily = _budget(entity.get("daily_budget"), currency)
    if daily is None:
        return {"error": f"The {W._WORDS[entity_type]} has no daily budget of its own, and Meta schedules increases only for "
                         "daily budgets. Take the campaign or ad set that holds one."}
    high = round(daily + extra, 2)
    try:
        check_budget_cap(high, config.safety)
    except SafetyViolation as e:
        return {"error": f"{e}. That is the daily budget and the increase together."}
    if high > daily * _MAX_FACTOR:
        return {"error": f"Meta takes at most {_MAX_FACTOR} times the daily budget: {daily * _MAX_FACTOR:.2f} {currency} in all."}
    stops = W._moment(entity.get("end_time") or entity.get("stop_time"))
    if stops and begins >= stops:
        return {"error": f"The {W._WORDS[entity_type]} ends before that ({W._shown_day(entity.get('end_time') or entity.get('stop_time'), zone)})."}
    planned = _planned(config, entity_id, currency, zone)
    if clash := _overlap(planned, begins, ends, zone):
        return {"error": f"An increase is already planned from {clash['start']} to {clash['end']}; two can't overlap."}
    if len(planned) >= _MAX_PERIODS:
        return {"error": f"Meta takes {_MAX_PERIODS} planned increases at most."}

    changes = {
        "entity_name": entity.get("name"),
        "campaign_name": _dict(entity.get("campaign")).get("name"),
        "ad_account": W._account_label(meta),
        f"{entity_type}_status": entity.get("status"),
        "current_daily_budget": daily,
        "new_daily_budget": high,
        "increase_starts": begins.strftime("%Y-%m-%d %H:%M"),
        "increase_ends": ends.strftime("%Y-%m-%d %H:%M"),
        "currency": currency,
    }
    warnings = [f"After {ends:%Y-%m-%d %H:%M} ({zone}) the daily budget goes back to {daily:.2f} {currency} by itself.",
                "end_meta_budget_increase takes it back earlier."]
    if planned and entity.get("is_budget_schedule_enabled") is False:
        for r in planned:
            try:
                check_budget_cap(round(daily + (r["extra_per_day"] or 0), 2), config.safety)
            except SafetyViolation as e:
                return {"error": f"Budget scheduling is switched off for it, and an increase stored there ({r['start']} to "
                                 f"{r['end']}) would start working too: {e}. Take that one back with end_meta_budget_increase first."}
        warnings.append(
            "Budget scheduling is switched off for it right now. This switches it on, so what is already stored there takes "
            "effect too: " + ", ".join(
                f"{r['start']} to {r['end']} ({_extra(r, currency)})" for r in planned) + ".")
    payload = {
        "zone": zone,
        "send": {"budget_value": W.to_minor(extra, currency), "budget_value_type": "ABSOLUTE",
                 "time_start": int(begins.timestamp()), "time_end": int(ends.timestamp())},
        "fingerprint": W._fingerprint(entity, ["daily_budget"]), "high": high,
    }
    double = requires_double_confirmation("meta_update_budget", current_budget=daily, proposed_budget=high)
    return W._store(operation, entity_type, entity_id, account, changes, payload, warnings=warnings, double=double)


def _extra(row: dict, currency: str) -> str:
    return f"+{row['extra_per_day']:.2f} {currency} per day" if row["extra_per_day"] is not None else f"{row['percent']} %"


def draft_meta_end_budget_increase(
    config: AdLoopConfig, *, ad_account_id: str = "", entity_type: str = "", entity_id: str = "", schedule_id: str = "",
) -> dict:
    """Draft taking back a planned or running budget increase."""
    operation = "meta_end_budget_increase"
    if blocked := W._blocked(operation, config):
        return blocked
    errors: list[str] = []
    entity_type = (entity_type or "").strip().lower().replace("adset", "ad_set")
    if entity_type not in _EDGES:
        errors.append(f"entity_type must be one of {list(_EDGES)}, got '{entity_type}'.")
    entity_id = W._id(entity_id, "entity_id", errors)
    schedule_id = W._id(schedule_id, "schedule_id", errors)
    if errors:
        return W._validation_error(errors)
    if refusal := W.may_not_change(config):
        return refusal
    meta = account_meta(config, ad_account_id)
    account, currency = meta["ad_account_id"], str(meta.get("currency") or "")
    _day, zone = W._today(meta.get("time_zone"))
    entity = W.fetch(config, account, entity_type, entity_id)
    if entity is None:
        return {"error": W._missing(entity_type, entity_id, account)}
    row = next((r for r in _planned(config, entity_id, currency, zone) if r["schedule_id"] == schedule_id), None)
    if row is None:
        return {"error": f"The {W._WORDS[entity_type]} '{entity.get('name')}' has no planned or running budget increase with the id "
                         f"{schedule_id}. Take the id from get_meta_automation."}
    running = str(row["start"]) <= W._now().astimezone(_zone(zone)).strftime("%Y-%m-%d %H:%M")
    daily = _budget(entity.get("daily_budget"), currency)
    changes = {
        "entity_name": entity.get("name"),
        "campaign_name": _dict(entity.get("campaign")).get("name"),
        "ad_account": W._account_label(meta),
        f"{entity_type}_status": entity.get("status"),
        "removed_increase": _extra(row, currency),
        "increase_starts": row["start"],
        "increase_ends": row["end"],
        "currency": currency,
    }
    stays = f"The daily budget {'goes back to' if running else 'stays at'} {daily:.2f} {currency}." if daily is not None else ""
    warnings = [f"{'It is running right now. ' if running else ''}{stays}".strip() or "The increase no longer applies."]
    return W._store(operation, entity_type, entity_id, account, changes, {"zone": zone, "row": row}, warnings=warnings)


def _zone(name: str) -> Any:
    from zoneinfo import ZoneInfo

    return ZoneInfo(name)


def _still_there(config: AdLoopConfig, plan: ChangePlan) -> bool:
    data = plan.apply_payload()
    rows = _planned(config, plan.entity_id, str(data.get("currency") or ""), data["zone"])
    return any(r["schedule_id"] == data["row"]["schedule_id"] for r in rows)


def _take_back(config: AdLoopConfig, plan: ChangePlan) -> dict:
    from adloop.safety.outcomes import PartialApplyError

    row = plan.apply_payload()["row"]
    try:
        meta_post(config, row["schedule_id"], {"method": "delete"})
    except MetaAdsApiError as exc:
        if exc.kind not in ("timeout", "temporary"):
            raise C._explained(exc) from None
        try:
            gone = not _still_there(config, plan)
        except Exception:  # noqa: BLE001 - only the look afterwards failed
            gone = False
        if not gone:
            raise PartialApplyError(f"Meta did not confirm that the increase is gone ({exc}). Check it with get_meta_automation "
                                    "before drafting it again.", unknown=True) from None
    return {"schedule_id": row["schedule_id"], "entity_type": plan.entity_type, "entity_id": plan.entity_id, "status": "REMOVED"}


def preflight(config: AdLoopConfig, plan: ChangePlan) -> dict:
    from adloop.safety.guards import check_budget_cap

    data = plan.apply_payload()
    if plan.operation == "meta_end_budget_increase":
        if not _still_there(config, plan):
            raise ValueError("The increase is over or gone since the draft; nothing to take back.")
        return {"ad_account_id": plan.customer_id, "entity": data.get("entity_name"), "unchanged_since_draft": True}
    entity = W._target(config, plan)
    if entity.get("daily_budget") != data["fingerprint"]["daily_budget"]:
        raise ValueError("The daily budget changed in Meta since the draft; draft again.")
    if data["send"]["time_start"] <= W._now().timestamp():
        raise ValueError("The start has passed since the draft; draft again.")
    check_budget_cap(float(data["high"]), config.safety)
    begins, ends = (datetime.fromtimestamp(data["send"][k], tz=timezone.utc) for k in ("time_start", "time_end"))
    if clash := _overlap(_planned(config, plan.entity_id, str(data.get("currency") or ""), data["zone"]), begins, ends, data["zone"]):
        raise ValueError(f"An increase from {clash['start']} to {clash['end']} was planned since the draft; two can't overlap.")
    return {"ad_account_id": plan.customer_id, "entity": entity.get("name"), "budget_cap_ok": True, "unchanged_since_draft": True}


def apply_plan(config: AdLoopConfig, plan: ChangePlan) -> dict:
    from adloop.safety.outcomes import PartialApplyError

    preflight(config, plan)
    if plan.operation == "meta_end_budget_increase":
        return _take_back(config, plan)
    data = plan.apply_payload()
    send = data["send"]

    def find() -> str:
        for p in read_rows(config, f"{plan.entity_id}/budget_schedules", {}, fields=_SCHEDULE_FIELDS).rows:
            start = _at(p.get("time_start"))
            if start and int(start.timestamp()) == send["time_start"] and str(p.get("budget_value")) == str(send["budget_value"]):
                return str(p.get("id") or "")
        return ""

    def explain(exc: MetaAdsApiError) -> Exception:
        if "capability" in str(exc).lower():
            return ValueError(f"{exc} Meta hasn't opened budget scheduling through its interface for this ad account or app. "
                              "Plan the increase in Ads Manager.")
        return C._explained(exc)

    new_id = W.create_or_look(config, f"{plan.entity_id}/budget_schedules", send, find=find, explain=explain,
                              what="the budget increase", check_with="get_meta_automation")
    try:
        if not _switched_on(config, plan.entity_id):
            meta_post(config, plan.entity_id, {"is_budget_schedule_enabled": "true"})
            if not _switched_on(config, plan.entity_id):
                raise ValueError("Meta took the change, but still shows it as off.")
    except Exception as exc:  # noqa: BLE001 - the increase is stored by now, whatever went wrong
        raise PartialApplyError(
            f"The increase is stored at Meta ({new_id}), but AdLoop couldn't confirm that budget scheduling is switched on for "
            f"the {W._WORDS[plan.entity_type]} '{data.get('entity_name')}', so it may not take effect. {exc} Check it with "
            "get_meta_automation, and switch budget scheduling on in Ads Manager.", created={"schedule_id": new_id},
        ) from None
    return {"schedule_id": new_id, "entity_type": plan.entity_type, "entity_id": plan.entity_id, "name": data.get("entity_name"),
            "currency": data.get("currency"), "daily_budget_during": data["high"], "start": data["increase_starts"],
            "end": data["increase_ends"]}


__all__ = ["OPERATIONS", "apply_plan", "draft_meta_budget_increase", "draft_meta_end_budget_increase", "get_meta_automation", "preflight"]
