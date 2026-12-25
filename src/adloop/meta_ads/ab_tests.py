"""A/B tests on Meta: planning, ending and reading them (``ad_studies``).

- **Equal shares**: every version gets the same part of the audience, and
  nobody sees two of them.
- **Campaigns or ad sets that exist** are compared; the test creates none and
  switches none on or off.
- **Fixed once it runs**: after the start neither the start nor the shares can
  be changed. Ending it early is a change of its end time; one that hasn't
  started yet is deleted.
- **No check-only mode** is documented, so the dry run reads the versions
  again and sends nothing.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from adloop.meta_ads import create as C
from adloop.meta_ads import write as W
from adloop.meta_ads.auth import MetaAdsApiError
from adloop.meta_ads.client import Rows, meta_get, meta_post, read_rows
from adloop.meta_ads.read import _dict, _dicts, _list_cut, _metrics, _num, _numeric_id, _today, account_meta

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig
    from adloop.safety.preview import ChangePlan

OPERATIONS = ("meta_create_ab_test", "meta_end_ab_test")
_LEVELS = {"campaign": "campaigns", "ad_set": "adsets"}
_MAX_VERSIONS = 5
_MIN_DAYS, _MAX_DAYS = 1, 30
_GOOD_DAYS = 7
_FIELDS = (
    "id,name,type,description,start_time,end_time,canceled_time,"
    "cells{id,name,treatment_percentage,adsets{id,name,account_id},campaigns{id,name,account_id}}"
)
_METRIC_FIELDS = ("impressions", "reach", "frequency", "clicks", "inline_link_clicks", "spend", "actions", "results",
                  "cost_per_result")


def _when(value: Any) -> datetime | None:
    number = _num(value)
    return datetime.fromtimestamp(number, tz=timezone.utc) if number else W._moment(value)


def _members(cell: dict) -> tuple[str, list[dict]]:
    """(campaign or ad_set, what is in this version)."""
    for level, edge in _LEVELS.items():
        rows = _dicts(_dict(cell.get(edge)).get("data"))
        if rows:
            return level, rows
    return "", []


def _state(study: dict) -> str:
    start, end = _when(study.get("start_time")), _when(study.get("end_time"))
    if _when(study.get("canceled_time")):
        return "canceled"
    if start and start > W._now():
        return "planned"
    if end and end <= W._now():
        return "ended"
    return "running"


def _row(study: dict, zone: str) -> dict:
    from zoneinfo import ZoneInfo

    def shown(value: Any) -> str | None:
        moment = _when(value)
        return moment.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M") if moment else None

    versions = []
    for cell in _dicts(_dict(study.get("cells")).get("data")):
        level, rows = _members(cell)
        versions.append({
            "version": cell.get("name"), "share_percent": _num(cell.get("treatment_percentage")), "level": level or None,
            "contains": [{"id": str(r.get("id")), "name": r.get("name")} for r in rows],
        })
    return {
        "ab_test_id": str(study.get("id") or ""), "name": study.get("name"), "status": _state(study),
        "start": shown(study.get("start_time")), "end": shown(study.get("end_time")), "versions": versions,
    }


def _split(rows: Any) -> list[dict]:
    """Lift and brand studies are something else."""
    return [s for s in _dicts(rows) if s.get("type") in (None, "SPLIT_TEST", "SPLIT_TEST_V2")]


def _studies(config: AdLoopConfig, account: str) -> Rows:
    """The A/B tests of the account.

    Its own list leaves out the tests that were planned through Meta's
    interface (seen 25 Dec 2026), so the campaigns and ad sets name theirs.
    """
    found = read_rows(config, f"act_{account}/ad_studies", {}, fields=(_FIELDS,), limit=50)
    tests, cut = {str(s.get("id")): s for s in _split(found.rows)}, found.truncated
    for edge in _LEVELS.values():
        holders = read_rows(config, f"act_{account}/{edge}", {}, fields=("id",), optional=(f"ad_studies{{{_FIELDS}}}",), limit=100)
        cut = cut or holders.truncated
        for holder in holders.rows:
            for study in _split(_dict(holder.get("ad_studies")).get("data")):
                tests.setdefault(str(study.get("id")), study)
    return Rows(list(tests.values()), cut, [])


def _studies_of(config: AdLoopConfig, ids: list[str]) -> list[dict]:
    """The A/B tests these campaigns or ad sets take part in."""
    return [s for i in ids for s in _split(read_rows(config, f"{i}/ad_studies", {}, fields=(_FIELDS,), limit=50).rows)]


def _figures(config: AdLoopConfig, account: str, study: dict, zone: str) -> None:
    """Add the figures of the test's own period to each version."""
    level = next((v["level"] for v in study["versions"] if v["level"]), None)
    start = (study["start"] or "")[:10]
    today, _ = _today(zone)
    if not level or not start or start > today.isoformat():
        return
    until = min((study["end"] or today.isoformat())[:10], today.isoformat())
    key = "adset" if level == "ad_set" else "campaign"
    ids = [c["id"] for v in study["versions"] for c in v["contains"]]
    rows = read_rows(config, f"act_{account}/insights", {
        "level": key, "time_range": {"since": start, "until": until}, "use_unified_attribution_setting": "true",
        "filtering": [{"field": f"{key}.id", "operator": "IN", "value": ids}],
    }, fields=(f"{key}_id", *_METRIC_FIELDS[:-2]), optional=_METRIC_FIELDS[-2:]).rows
    by_id = {str(r.get(f"{key}_id")): r for r in rows}
    for version in study["versions"]:
        for member in version["contains"]:
            member["figures"] = _metrics(by_id.get(member["id"], {}), {})


def _reading(study: dict, currency: str) -> list[str]:
    """What the figures of one test say, without calling a winner Meta hasn't named."""
    rows = [(v["version"], m["figures"]) for v in study["versions"] for m in v["contains"] if m.get("figures")]
    if not rows:
        return []
    kinds = {f["result_type"] for _, f in rows if f["results"]}
    if len(kinds) > 1:
        return ["The versions work toward different results, so their costs per result can't be compared."]
    priced = sorted((f["cost_per_result"], str(name)) for name, f in rows if f["cost_per_result"] and f["results"])
    fewest = min((f["results"] or 0) for _, f in rows)
    if len(priced) < 2:
        return ["There are not enough results yet to compare the versions."]
    out = [f"{priced[0][1]} has the lowest cost per result so far ({priced[0][0]} {currency}, next: {priced[1][1]} with "
           f"{priced[1][0]} {currency})."]
    if fewest < 50:
        out.append(f"The version with the fewest results has {fewest}. With small numbers the order can still turn; Ads "
                   "Manager shows how sure Meta is of the winner.")
    return out


def get_meta_ab_tests(config: AdLoopConfig, *, ad_account_id: str = "", ab_test_id: str = "") -> dict:
    """The A/B tests of an ad account; figures per version for one of them."""
    wanted = _numeric_id("ab_test_id", ab_test_id)
    meta = account_meta(config, ad_account_id)
    account, currency = meta["ad_account_id"], str(meta.get("currency") or "")
    _day, zone = _today(meta.get("time_zone"))
    insights: list[str] = []
    if wanted:
        study = _own_test(config, account, wanted)
        found, tests = None, [_row(study, zone)] if study else []
        if not tests:
            return {"error": f"Ad account {account} has no A/B test with the id {wanted}. Leave ab_test_id out for the list."}
        _figures(config, account, tests[0], zone)
        insights = _reading(tests[0], currency)
    else:
        found = _studies(config, account)
        tests = [_row(s, zone) for s in found.rows]
        running = [t for t in tests if t["status"] == "running"]
        if running:
            insights.append(f"{len(running)} A/B test(s) are running: " + ", ".join(str(t["name"]) for t in running[:5])
                            + ". Changing budgets, audiences or ads in them now distorts the result.")
        if not tests:
            insights.append("The account has no A/B tests.")
    result: dict[str, Any] = {
        "ad_account_id": account, "currency": currency, "time_zone": zone, "ab_tests": tests, "total": len(tests),
        "insights": insights,
        "note": ("Pass ab_test_id for the figures of each version in the test's own period. Meta's own verdict on the winner "
                 "is shown in Ads Manager under Experiments."),
    }
    if found and found.truncated:
        result.update(_list_cut("A/B tests", "look in Ads Manager under Experiments"))
    return result


# ---------------------------------------------------------------------------
# Drafts
# ---------------------------------------------------------------------------


def _versions(config: AdLoopConfig, account: str, level: str, ids: list[str]) -> list[dict]:
    out = []
    for entity_id in ids:
        entity = W.fetch(config, account, level, entity_id)
        if entity is None:
            raise ValueError(W._missing(level, entity_id, account))
        if refusal := W._open_for_changes(entity, level):
            raise ValueError(refusal)
        out.append(entity)
    return out


def _busy(studies: list[dict], ids: set[str], start: datetime, end: datetime) -> str | None:
    """A test that already uses one of these in the same time."""
    for study in studies:
        if _state(study) in ("ended", "canceled"):
            continue
        begins, ends = _when(study.get("start_time")), _when(study.get("end_time"))
        used = {str(m.get("id")) for c in _dicts(_dict(study.get("cells")).get("data")) for m in _members(c)[1]}
        if used & ids and (not begins or begins < end) and (not ends or start < ends):
            return str(study.get("name"))
    return None


def draft_meta_ab_test(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    name: str = "",
    entity_type: str = "ad_set",
    entity_ids: list[str] | None = None,
    start_date: str = "",
    end_date: str = "",
) -> dict:
    """Draft an A/B test between campaigns or ad sets that exist."""
    operation = "meta_create_ab_test"
    if blocked := W._blocked(operation, config):
        return blocked
    errors: list[str] = []
    name = C._name(name, errors)
    level = (entity_type or "").strip().lower().replace("adset", "ad_set")
    if level not in _LEVELS:
        errors.append(f"entity_type must be one of {list(_LEVELS)}, got '{level}'.")
    given = [entity_ids] if isinstance(entity_ids, str) else entity_ids or []
    ids = [W._id(i, "entity_ids", errors) for i in given]
    if not 2 <= len(ids) <= _MAX_VERSIONS:
        errors.append(f"entity_ids takes 2 to {_MAX_VERSIONS} ids, one per version.")
    elif len(set(ids)) != len(ids):
        errors.append("entity_ids names the same one twice.")
    first, last = C._day(start_date, "start_date", errors), C._day(end_date, "end_date", errors)
    if last is None and not errors:
        errors.append("end_date is required: the last day of the test.")
    if errors:
        return W._validation_error(errors)
    if refusal := W.may_not_change(config):
        return refusal

    from datetime import time as day_time
    from zoneinfo import ZoneInfo

    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    today, zone = W._today(meta.get("time_zone"))
    # A test starts at the beginning of a day, so every version gets whole days.
    first = first or today + timedelta(days=1)
    if first <= today:
        return W._validation_error([f"start_date must be tomorrow ({today + timedelta(days=1)}) or later: every version "
                                    "should get whole days."])
    days = (last - first).days + 1
    if not _MIN_DAYS <= days <= _MAX_DAYS:
        return W._validation_error([f"The test would run {days} day(s); choose {_MIN_DAYS} to {_MAX_DAYS} days."])
    start, end = datetime.combine(first, day_time(0, 0), tzinfo=ZoneInfo(zone)), W._end_of_day(last, zone)
    try:
        versions = _versions(config, account, level, ids)
    except ValueError as exc:
        return {"error": str(exc)}
    if clash := _busy(_studies_of(config, ids), set(ids), start, end):
        return {"error": f"'{clash}' already tests one of them in that time. A campaign or ad set can be in one test at a time."}

    warnings = ["While it runs, nobody sees two versions, and changing budgets, audiences or ads distorts the result."]
    if days < _GOOD_DAYS:
        warnings.append(f"{days} day(s) is short: a full week covers every weekday.")
    off = [str(v.get("name")) for v in versions if v.get("status") != "ACTIVE"]
    if off:
        warnings.append("Switched off right now, so they would not take part until they are enabled: " + ", ".join(off) + ".")
    goals = {str(v.get("optimization_goal") or v.get("objective")) for v in versions}
    if len(goals) > 1:
        warnings.append("The versions work toward different goals, so their results can't be compared directly.")
    budgets = {(v.get("daily_budget"), v.get("lifetime_budget")) for v in versions}
    if len(budgets) > 1:
        warnings.append("The versions have different budgets. Equal budgets make the comparison fair.")
    share = 100 // len(ids)
    letters = "ABCDE"
    changes = {
        "entity_name": name,
        "ad_account": W._account_label(meta),
        "versions": [f"{letters[i]}: {v.get('name')} ({ids[i]})" for i, v in enumerate(versions)],
        "audience_share": f"{share} % for each version",
        "start_date": str(first),
        "end_date": f"{last} 23:59",
    }
    body = {
        "name": name, "type": "SPLIT_TEST", "start_time": int(start.timestamp()), "end_time": int(end.timestamp()),
        "cells": [{"name": f"Version {letters[i]}", "treatment_percentage": share, _LEVELS[level]: [entity_id]}
                  for i, entity_id in enumerate(ids)],
    }
    return W._store(operation, "ab_test", "", account, changes, {"body": body, "level": level, "ids": ids}, warnings=warnings)


def _own_test(config: AdLoopConfig, account: str, test_id: str) -> dict | None:
    """A test between campaigns or ad sets of this account; the token may reach several."""
    try:
        study = meta_get(config, test_id, {"fields": _FIELDS})
    except MetaAdsApiError as exc:
        if exc.kind == "not_found" or "nonexisting field" in str(exc):
            return None
        raise
    owners = {str(m.get("account_id") or "").removeprefix("act_")
              for cell in _dicts(_dict(study.get("cells")).get("data")) for m in _members(cell)[1]}
    return study if _split([study]) and account in owners else None


def draft_meta_end_ab_test(config: AdLoopConfig, *, ad_account_id: str = "", ab_test_id: str = "") -> dict:
    """Draft the early end of a running A/B test."""
    operation = "meta_end_ab_test"
    if blocked := W._blocked(operation, config):
        return blocked
    errors: list[str] = []
    ab_test_id = W._id(ab_test_id, "ab_test_id", errors)
    if errors:
        return W._validation_error(errors)
    if refusal := W.may_not_change(config):
        return refusal
    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    today, zone = W._today(meta.get("time_zone"))
    study = _own_test(config, account, ab_test_id)
    if study is None:
        return {"error": f"Ad account {account} has no A/B test with the id {ab_test_id}. Take the id from get_meta_ab_tests."}
    if (state := _state(study)) not in ("running", "planned"):
        return {"error": f"The A/B test is {state} already."}
    row = _row(study, zone)
    changes = {
        "entity_name": row["name"], "ad_account": W._account_label(meta),
        "versions": [f"{v['version']}: " + ", ".join(str(c["name"]) for c in v["contains"]) for v in row["versions"]],
        **({"current_end_date": row["end"], "new_end_date": str(today)} if state == "running"
           else {"start_date": row["start"], "end_date": row["end"]}),
    }
    warnings = ["It hasn't started yet, so it is deleted. The versions stay as they are." if state == "planned" else
                "It ends right away and can't be started again. The versions keep running or stay off as they are, and people "
                "can see several of them again."]
    return W._store(operation, "ab_test", ab_test_id, account, changes, {"end_before": study.get("end_time"), "state": state}, warnings=warnings)


# ---------------------------------------------------------------------------
# Dry run and apply
# ---------------------------------------------------------------------------


def preflight(config: AdLoopConfig, plan: ChangePlan) -> dict:
    data, account = plan.apply_payload(), plan.customer_id
    if plan.operation == "meta_end_ab_test":
        study = _own_test(config, account, plan.entity_id)
        if study is None or _state(study) != data["state"]:
            raise ValueError("The A/B test started, ended or was deleted since the draft; draft again if it is still running.")
        return {"ad_account_id": account, "entity": study.get("name"), "unchanged_since_draft": True}
    body = data["body"]
    if body["start_time"] <= W._now().timestamp():
        raise ValueError("The start has passed since the draft; draft again.")
    versions = _versions(config, account, data["level"], data["ids"])
    start, end = (datetime.fromtimestamp(body[k], tz=timezone.utc) for k in ("start_time", "end_time"))
    if clash := _busy(_studies_of(config, data["ids"]), set(data["ids"]), start, end):
        raise ValueError(f"'{clash}' already tests one of them in that time.")
    return {"ad_account_id": account, "versions": [v.get("name") for v in versions], "unchanged_since_draft": True}


def _why(exc: MetaAdsApiError) -> Exception:
    if exc.kind == "permission":
        return ValueError(f"{exc} Meta may want the Business Manager permission for A/B tests, which AdLoop doesn't ask for. "
                          "Plan the test in Ads Manager under Experiments.")
    return C._explained(exc)


def apply_plan(config: AdLoopConfig, plan: ChangePlan) -> dict:
    from adloop.safety.outcomes import PartialApplyError

    preflight(config, plan)
    data = plan.apply_payload()
    if plan.operation == "meta_create_ab_test":
        body = data["body"]
        new_id = W.create_or_look(
            config, "me/ad_studies", body, explain=_why, what=f"the A/B test '{body['name']}'", check_with="get_meta_ab_tests",
            find=lambda: next((str(s["id"]) for s in _studies_of(config, data["ids"][:1])
                               if s.get("name") == body["name"] and _state(s) == "planned"), ""),
        )
        return {"ab_test_id": new_id, "name": body["name"], "start": data["start_date"], "end": data["end_date"],
                "next_step": "Follow it with get_meta_ab_tests and this ab_test_id."}

    lost: MetaAdsApiError | None = None
    if data["state"] == "planned":
        try:
            meta_post(config, plan.entity_id, {"method": "delete"})
        except MetaAdsApiError as exc:
            if exc.kind not in ("timeout", "temporary"):
                raise _why(exc) from None
            try:
                gone = _own_test(config, plan.customer_id, plan.entity_id) is None
            except Exception:  # noqa: BLE001 - only the look afterwards failed
                gone = False
            if not gone:
                raise PartialApplyError(f"Meta did not confirm that the A/B test is gone ({exc}). Check it with get_meta_ab_tests "
                                        "before drafting it again.", unknown=True) from None
        return {"ab_test_id": plan.entity_id, "name": data.get("entity_name"), "status": "REMOVED"}
    try:
        meta_post(config, plan.entity_id, {"end_time": int(W._now().timestamp()) + 60})
    except MetaAdsApiError as exc:
        if exc.kind not in ("timeout", "temporary"):
            raise _why(exc) from None
        lost = exc
    try:
        now = meta_get(config, plan.entity_id, {"fields": "id,end_time"})
        moved = now.get("end_time") != data["end_before"]
    except Exception:  # noqa: BLE001 - only the look afterwards failed
        moved = None
    if lost is not None and not moved:
        raise PartialApplyError(f"Meta did not confirm the end of the A/B test ({lost}). Check it with get_meta_ab_tests before "
                                "drafting it again.", unknown=True) from None
    result = {"ab_test_id": plan.entity_id, "name": data.get("entity_name"), "status": "ending now"}
    if moved is False:
        result["warning"] = "Meta accepted the change, but still shows the old end. Check it with get_meta_ab_tests."
    return result


__all__ = ["OPERATIONS", "apply_plan", "draft_meta_ab_test", "draft_meta_end_ab_test", "get_meta_ab_tests", "preflight"]
