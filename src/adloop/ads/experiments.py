"""Google Ads experiments (custom experiments): read, start, end and promote.

A custom experiment splits a Search or Display campaign's traffic between the
campaign as it is (the control arm) and a copy with one change (the
treatment arm), so the change is measured against the same auctions instead
of before and after. AdLoop tests a bidding change, the most common test:
another strategy, or another target CPA, target ROAS or CPC ceiling.

Starting one takes four calls that Google offers no single request for:

1. ExperimentService: the experiment (SEARCH_CUSTOM or DISPLAY_CUSTOM),
   status SETUP, with its dates and name suffix
2. ExperimentArmService: the control arm with the base campaign and the
   treatment arm; Google creates the treatment's draft ("in design")
   campaign as a copy of the base
3. CampaignService: the bidding change on that draft campaign
4. ExperimentService.ScheduleExperiment: Google turns the draft into the
   experiment campaign, which serves from the start date (a long-running
   operation; ``get_experiments`` shows when it is running)

When a later step fails, the experiment is removed again so nothing is left
half set up; when even that fails, the result says what exists.

Ending stops the treatment campaign; the base campaign gets all its traffic
again. Promoting copies the treatment's changes onto the base campaign and
ends the experiment (a long-running operation too). Both have a
validate-only mode, so their dry runs ask Google.

https://developers.google.com/google-ads/api/docs/experiments/overview
"""

from __future__ import annotations

import datetime as _dt
from typing import TYPE_CHECKING

from adloop.ads.bids import _blocked

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

OPERATION_CREATE = "create_experiment"
OPERATION_END = "end_experiment"
OPERATION_PROMOTE = "promote_experiment"

_TYPES = {"SEARCH": "SEARCH_CUSTOM", "DISPLAY": "DISPLAY_CUSTOM"}
_STRATEGIES = ("MAXIMIZE_CONVERSIONS", "TARGET_CPA", "MAXIMIZE_CONVERSION_VALUE", "TARGET_ROAS", "TARGET_SPEND",
               "MANUAL_CPC")
_LIVE = ("SETUP", "INITIATED", "ENABLED")
_MIN_DAYS = 14

_CAMPAIGN_FIELDS = (
    "campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type, "
    "campaign.bidding_strategy_type, campaign.bidding_strategy, campaign.maximize_conversions.target_cpa_micros, "
    "campaign.maximize_conversion_value.target_roas, campaign.target_spend.cpc_bid_ceiling_micros, "
    "campaign.target_cpa.target_cpa_micros, campaign.target_roas.target_roas, campaign.experiment_type"
)


def _query(config: AdLoopConfig, customer_id: str, query: str) -> list[dict]:
    from adloop.ads.gaql import execute_query

    return execute_query(config, customer_id, query)


def _bidding(row: dict) -> dict:
    """The campaign's bidding as ``{"strategy", "target_cpa", "target_roas", "max_cpc"}``."""
    strategy = str(row.get("campaign.bidding_strategy_type") or "")
    cpa = int(row.get("campaign.maximize_conversions.target_cpa_micros") or row.get(
        "campaign.target_cpa.target_cpa_micros") or 0)
    roas = float(row.get("campaign.maximize_conversion_value.target_roas") or row.get(
        "campaign.target_roas.target_roas") or 0)
    ceiling = int(row.get("campaign.target_spend.cpc_bid_ceiling_micros") or 0)
    return {
        "strategy": strategy,
        "target_cpa": cpa / 1_000_000 if cpa else None,
        "target_roas": roas or None,
        "max_cpc": ceiling / 1_000_000 if ceiling else None,
        "portfolio": bool(row.get("campaign.bidding_strategy")),
    }


def _bidding_text(b: dict) -> str:
    text = b["strategy"] or "unknown"
    if b.get("target_cpa"):
        text += f", target CPA {b['target_cpa']:g}"
    if b.get("target_roas"):
        text += f", target ROAS {b['target_roas']:g}"
    if b.get("max_cpc"):
        text += f", max CPC {b['max_cpc']:g}"
    if b.get("portfolio"):
        text += " (portfolio strategy)"
    return text


def _experiments(config: AdLoopConfig, customer_id: str) -> list[dict]:
    experiments = {
        str(r.get("experiment.resource_name")): {
            "experiment_id": str(r.get("experiment.experiment_id") or ""),
            "resource_name": str(r.get("experiment.resource_name") or ""),
            "name": r.get("experiment.name") or "",
            "description": r.get("experiment.description") or "",
            "type": str(r.get("experiment.type") or ""),
            "status": str(r.get("experiment.status") or ""),
            "start_date": r.get("experiment.start_date") or None,
            "end_date": r.get("experiment.end_date") or None,
            "suffix": r.get("experiment.suffix") or "",
            "promote_status": str(r.get("experiment.promote_status") or "") or None,
            "arms": [],
        }
        for r in _query(config, customer_id, (
            "SELECT experiment.resource_name, experiment.experiment_id, experiment.name, experiment.description, "
            "experiment.type, experiment.status, experiment.start_date, experiment.end_date, experiment.suffix, "
            "experiment.promote_status FROM experiment WHERE experiment.status != 'REMOVED'"
        ))
    }
    if experiments:
        for r in _query(config, customer_id, (
            "SELECT experiment_arm.resource_name, experiment_arm.experiment, experiment_arm.name, "
            "experiment_arm.control, experiment_arm.traffic_split, experiment_arm.campaigns, "
            "experiment_arm.in_design_campaigns FROM experiment_arm"
        )):
            owner = experiments.get(str(r.get("experiment_arm.experiment") or ""))
            if owner is None:
                continue
            owner["arms"].append({
                "name": r.get("experiment_arm.name") or "",
                "control": bool(r.get("experiment_arm.control")),
                "traffic_split": int(r.get("experiment_arm.traffic_split") or 0),
                "campaign_ids": [str(c).rsplit("/", 1)[-1] for c in (r.get("experiment_arm.campaigns") or [])],
                "draft_campaign_ids": [
                    str(c).rsplit("/", 1)[-1] for c in (r.get("experiment_arm.in_design_campaigns") or [])],
            })
    return list(experiments.values())


def _metrics(config: AdLoopConfig, customer_id: str, campaign_ids: list[str], start: str, end: str) -> dict:
    if not campaign_ids:
        return {}
    rows = _query(config, customer_id, (
        "SELECT campaign.id, metrics.impressions, metrics.clicks, metrics.cost_micros, metrics.conversions, "
        f"metrics.conversions_value FROM campaign WHERE campaign.id IN ({', '.join(campaign_ids)}) "
        f"AND segments.date BETWEEN '{start}' AND '{end}'"
    ))
    out: dict[str, dict] = {}
    for r in rows:
        m = out.setdefault(str(r.get("campaign.id")), {"impressions": 0, "clicks": 0, "cost": 0.0,
                                                        "conversions": 0.0, "conversion_value": 0.0})
        m["impressions"] += int(r.get("metrics.impressions") or 0)
        m["clicks"] += int(r.get("metrics.clicks") or 0)
        m["cost"] += int(r.get("metrics.cost_micros") or 0) / 1_000_000
        m["conversions"] += float(r.get("metrics.conversions") or 0)
        m["conversion_value"] += float(r.get("metrics.conversions_value") or 0)
    for m in out.values():
        m["cost"] = round(m["cost"], 2)
        m["conversions"] = round(m["conversions"], 2)
        m["conversion_value"] = round(m["conversion_value"], 2)
        m["ctr"] = round(m["clicks"] / m["impressions"], 4) if m["impressions"] else None
        m["cpc"] = round(m["cost"] / m["clicks"], 2) if m["clicks"] else None
        m["cpa"] = round(m["cost"] / m["conversions"], 2) if m["conversions"] else None
        m["conversion_rate"] = round(m["conversions"] / m["clicks"], 4) if m["clicks"] else None
        m["roas"] = round(m["conversion_value"] / m["cost"], 2) if m["cost"] else None
    return out


def _change(control: dict | None, treatment: dict | None, key: str) -> str | None:
    a, b = (control or {}).get(key), (treatment or {}).get(key)
    if not a or b is None:
        return None
    return f"{(b - a) / a * 100:+.1f}%"


def get_experiments(config: AdLoopConfig, *, customer_id: str = "", campaign_id: str = "") -> dict:
    """Read-only: the account's experiments, their arms, and each arm's results so far."""
    campaign_id = str(campaign_id or "").strip()
    if campaign_id and not campaign_id.isdigit():
        return {"error": f"campaign_id must be numeric, got '{campaign_id}'"}
    experiments = _experiments(config, customer_id)
    if campaign_id:
        experiments = [e for e in experiments if any(
            campaign_id in a["campaign_ids"] + a["draft_campaign_ids"] for a in e["arms"])]
    today = _dt.date.today().isoformat()
    all_ids = sorted({c for e in experiments for a in e["arms"] for c in a["campaign_ids"] + a["draft_campaign_ids"]})
    settings = {}
    if all_ids:
        for r in _query(config, customer_id, f"SELECT {_CAMPAIGN_FIELDS} FROM campaign WHERE campaign.id IN "
                                             f"({', '.join(all_ids)})"):
            settings[str(r.get("campaign.id"))] = {"name": r.get("campaign.name") or "", "bidding": _bidding(r)}
    insights: list[str] = []
    for e in experiments:
        for arm in e["arms"]:
            ids = arm["campaign_ids"] or arm["draft_campaign_ids"]
            arm["campaign_id"] = ids[0] if ids else None
            info = settings.get(arm["campaign_id"] or "")
            arm["campaign_name"] = info["name"] if info else None
            arm["bidding"] = _bidding_text(info["bidding"]) if info else None
        started = e["start_date"] and e["start_date"] <= today and e["status"] in ("ENABLED", "HALTED", "PROMOTED",
                                                                                 "GRADUATED")
        if started:
            end = min(e["end_date"] or today, today)
            metrics = _metrics(config, customer_id, [a["campaign_id"] for a in e["arms"] if a["campaign_id"]],
                               e["start_date"], end)
            for arm in e["arms"]:
                arm["results"] = metrics.get(arm["campaign_id"] or "")
            control = next((a.get("results") for a in e["arms"] if a["control"]), None)
            treatment = next((a.get("results") for a in e["arms"] if not a["control"]), None)
            e["results_period"] = {"from": e["start_date"], "to": end}
            e["treatment_vs_control"] = {
                key: _change(control, treatment, key)
                for key in ("clicks", "cost", "conversions", "ctr", "cpc", "cpa", "conversion_rate", "roas")
            }
            low = [a["name"] for a in e["arms"] if (a.get("results") or {}).get("conversions", 0) < 30]
            if low and e["status"] == "ENABLED":
                insights.append(f"{e['name']}: fewer than 30 conversions in {', '.join(low)} so far; differences "
                                "this small are often noise. Google's experiment report shows whether a difference "
                                "is statistically significant.")
        if e["status"] == "SETUP":
            insights.append(f"{e['name']} is still being set up and does not serve.")
        if e["status"] == "INITIATED":
            insights.append(f"{e['name']} is being scheduled: Google is creating the experiment campaign.")
    if experiments and not insights:
        insights.append("Compare arms on CPA or ROAS over whole weeks; the traffic split shares impressions, so "
                        "totals are only comparable as rates.")
    return {"experiments": experiments, "insights": insights}


def _valid_date(text: str) -> bool:
    try:
        _dt.date.fromisoformat(text)
    except ValueError:
        return False
    return len(text) == 10


def draft_experiment(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_id: str = "",
    name: str = "",
    bidding_strategy: str = "",
    target_cpa: float = 0,
    target_roas: float = 0,
    max_cpc: float = 0,
    traffic_split: int = 50,
    start_date: str = "",
    end_date: str = "",
    suffix: str = "[experiment]",
    description: str = "",
) -> dict:
    """Draft a custom experiment that tests a bidding change on part of a campaign's traffic: returns a PREVIEW."""
    from adloop.safety.guards import store_draft
    from adloop.safety.preview import ChangePlan

    if blocked := _blocked(OPERATION_CREATE, config):
        return blocked
    errors: list[str] = []
    campaign_id = str(campaign_id or "").strip()
    if not campaign_id.isdigit():
        errors.append("campaign_id is required: the Search or Display campaign to test on")
    name = " ".join(str(name or "").split())
    if not name:
        errors.append("name is required: the experiment's name, unique in the account")
    # Google puts a space between the campaign name and the suffix itself.
    suffix = " ".join(str(suffix if suffix is not None else "").split())
    if not suffix:
        errors.append("suffix is required: Google appends it to the experiment campaign's name")
    strategy = str(bidding_strategy or "").strip().upper()
    for label, value in (("target_cpa", target_cpa), ("target_roas", target_roas), ("max_cpc", max_cpc)):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
            errors.append(f"{label} must be a number of 0 or more")
    if not strategy:
        if target_cpa and not target_roas:
            strategy = "MAXIMIZE_CONVERSIONS"
        elif target_roas and not target_cpa:
            strategy = "MAXIMIZE_CONVERSION_VALUE"
        elif max_cpc and not (target_cpa or target_roas):
            strategy = "TARGET_SPEND"
        else:
            errors.append("Name the change to test: bidding_strategy, or one of target_cpa, target_roas, max_cpc")
    if strategy == "TARGET_CPA":
        strategy = "MAXIMIZE_CONVERSIONS"
        if not target_cpa:
            errors.append("TARGET_CPA needs target_cpa")
    if strategy == "TARGET_ROAS":
        strategy = "MAXIMIZE_CONVERSION_VALUE"
        if not target_roas:
            errors.append("TARGET_ROAS needs target_roas")
    if strategy and strategy not in _STRATEGIES:
        errors.append(f"bidding_strategy must be one of {', '.join(_STRATEGIES)}")
    if target_cpa and strategy != "MAXIMIZE_CONVERSIONS":
        errors.append("target_cpa goes with MAXIMIZE_CONVERSIONS (or TARGET_CPA)")
    if target_roas and strategy != "MAXIMIZE_CONVERSION_VALUE":
        errors.append("target_roas goes with MAXIMIZE_CONVERSION_VALUE (or TARGET_ROAS)")
    if max_cpc and strategy != "TARGET_SPEND":
        errors.append("max_cpc is the CPC ceiling of TARGET_SPEND (Maximize clicks)")
    if not isinstance(traffic_split, int) or isinstance(traffic_split, bool) or not 1 <= traffic_split <= 99:
        errors.append("traffic_split is the treatment's share of traffic in percent, 1 to 99 (default 50)")
    start_date, end_date = str(start_date or "").strip(), str(end_date or "").strip()
    today = _dt.date.today()
    for label, value in (("start_date", start_date), ("end_date", end_date)):
        if value and not _valid_date(value):
            errors.append(f"{label} must be YYYY-MM-DD")
    if not errors:
        if start_date and start_date < today.isoformat():
            errors.append("start_date is in the past")
        if end_date and end_date <= (start_date or today.isoformat()):
            errors.append("end_date must be after the start")
    if errors:
        return {"error": "Validation failed", "details": errors}

    rows = _query(config, customer_id, f"SELECT {_CAMPAIGN_FIELDS} FROM campaign WHERE campaign.id = {campaign_id}")
    if not rows:
        return {"error": f"Campaign {campaign_id} was not found in this account"}
    row = rows[0]
    channel = str(row.get("campaign.advertising_channel_type") or "")
    status = str(row.get("campaign.status") or "")
    if channel not in _TYPES:
        return {"error": f"Custom experiments test Search and Display campaigns; campaign {campaign_id} is {channel}."}
    if status == "REMOVED":
        return {"error": f"Campaign {campaign_id} is removed"}
    if str(row.get("campaign.experiment_type") or "BASE") not in ("BASE", "", "UNSPECIFIED", "UNKNOWN"):
        return {"error": f"Campaign {campaign_id} is itself an experiment or draft campaign; test on its base campaign."}
    current = _bidding(row)
    wanted = {"strategy": strategy, "target_cpa": target_cpa or None, "target_roas": target_roas or None,
              "max_cpc": max_cpc or None, "portfolio": False}
    if not current["portfolio"] and all(current[k] == wanted[k] for k in ("strategy", "target_cpa", "target_roas",
                                                                         "max_cpc")):
        return {"error": "Validation failed", "details": [
            "The campaign already bids like this; the treatment would be the same as the control."]}

    existing = _experiments(config, customer_id)
    if any(e["name"].lower() == name.lower() for e in existing):
        return {"error": "Validation failed", "details": [f"An experiment named '{name}' exists; names are unique."]}
    busy = [e["name"] for e in existing if e["status"] in _LIVE and any(
        campaign_id in a["campaign_ids"] for a in e["arms"])]
    if busy:
        return {"error": "Validation failed", "details": [
            f"Campaign {campaign_id} is already in the experiment '{busy[0]}'; a campaign takes part in one "
            "experiment at a time. End it first (draft_end_experiment)."]}

    warnings = [
        f"The treatment gets {traffic_split}% of the campaign's traffic and budget, the control {100 - traffic_split}%. "
        "Both share the campaign's daily budget.",
        "The experiment starts " + (f"on {start_date}" if start_date else "as soon as Google has created the "
                                     "experiment campaign (usually within minutes)") + " and runs "
        + (f"until {end_date}." if end_date else "until Google's own end date (about twelve weeks after the "
           "start; get_experiments shows it) unless it is ended before (draft_end_experiment)."),
    ]
    if strategy in ("MAXIMIZE_CONVERSIONS", "MAXIMIZE_CONVERSION_VALUE") or current["strategy"] in (
            "MAXIMIZE_CONVERSIONS", "MAXIMIZE_CONVERSION_VALUE", "TARGET_CPA", "TARGET_ROAS"):
        warnings.append("Smart Bidding needs time to learn: judge the result after the learning period and on at "
                        "least two to four weeks of data, on CPA or ROAS rather than clicks.")
    else:
        warnings.append("Judge the result on at least two to four weeks of data, on cost per conversion rather "
                        "than clicks.")
    if traffic_split != 50:
        warnings.append("A split other than 50/50 takes longer to give a clear result.")
    if end_date:
        days = (_dt.date.fromisoformat(end_date) - _dt.date.fromisoformat(start_date or today.isoformat())).days
        if days < _MIN_DAYS:
            warnings.append(f"{days} days is short for an experiment; four weeks or more gives a clearer answer.")
    if strategy in ("MAXIMIZE_CONVERSIONS", "MAXIMIZE_CONVERSION_VALUE"):
        warnings.append("Conversion-based bidding learns from the campaign's conversions: with few of them the "
                        "treatment has little to learn from.")
    if current["portfolio"]:
        warnings.append("The campaign uses a portfolio bid strategy; the treatment gets a strategy of its own.")
    if status != "ENABLED":
        warnings.append("The campaign is not enabled: the experiment only serves while it is.")

    plan = ChangePlan(
        operation=OPERATION_CREATE,
        entity_type="campaign",
        entity_id=campaign_id,
        customer_id=customer_id,
        changes={
            "campaign_id": campaign_id,
            "campaign_name": row.get("campaign.name") or "",
            "experiment_name": name,
            "experiment_type": _TYPES[channel],
            "control": f"{100 - traffic_split}%: {_bidding_text(current)}",
            "treatment": f"{traffic_split}%: {_bidding_text(wanted)}",
            "start_date": start_date or "as soon as it is scheduled",
            "end_date": end_date or "Google's default (about twelve weeks)",
            "suffix": suffix,
            **({"description": description.strip()} if str(description or "").strip() else {}),
        },
        apply_only_payload={
            "traffic_split": traffic_split,
            "bidding": wanted,
            "start": start_date or None,
            "end": end_date or None,
        },
    )
    return store_draft(plan, warnings=warnings)


def _set_bidding(client: object, campaign: object, bidding: dict) -> list[str]:
    from adloop.ads.currency import to_micros

    strategy = bidding["strategy"]
    if strategy == "MAXIMIZE_CONVERSIONS":
        campaign.maximize_conversions.target_cpa_micros = to_micros(bidding["target_cpa"]) if bidding.get(
            "target_cpa") else 0
        return ["maximize_conversions.target_cpa_micros"]
    if strategy == "MAXIMIZE_CONVERSION_VALUE":
        campaign.maximize_conversion_value.target_roas = float(bidding.get("target_roas") or 0)
        return ["maximize_conversion_value.target_roas"]
    if strategy == "TARGET_SPEND":
        campaign.target_spend.target_spend_micros = 0
        paths = ["target_spend.target_spend_micros"]
        if bidding.get("max_cpc"):
            campaign.target_spend.cpc_bid_ceiling_micros = to_micros(bidding["max_cpc"])
            paths.append("target_spend.cpc_bid_ceiling_micros")
        return paths
    campaign.manual_cpc.enhanced_cpc_enabled = False
    return ["manual_cpc.enhanced_cpc_enabled"]


def apply_create_experiment(client: object, cid: str, changes: dict) -> dict:
    """The four steps of the module doc; removes the experiment again when a later step fails."""
    from google.protobuf import field_mask_pb2

    from adloop.ads.validate_only import PLACEHOLDER

    experiments = client.get_service("ExperimentService")
    op = client.get_type("ExperimentOperation")
    experiment = op.create
    experiment.name = changes["experiment_name"]
    experiment.type_ = getattr(client.enums.ExperimentTypeEnum, changes["experiment_type"])
    experiment.status = client.enums.ExperimentStatusEnum.SETUP
    experiment.suffix = changes["suffix"]
    if changes.get("description"):
        experiment.description = changes["description"]
    if changes.get("start"):
        experiment.start_date = changes["start"]
    if changes.get("end"):
        experiment.end_date = changes["end"]
    response = experiments.mutate_experiments(customer_id=cid, operations=[op])
    experiment_name = response.results[0].resource_name
    validating = PLACEHOLDER in experiment_name

    def undo(step: str, exc: Exception) -> None:
        if validating:
            raise exc
        try:
            remove = client.get_type("ExperimentOperation")
            remove.remove = experiment_name
            experiments.mutate_experiments(customer_id=cid, operations=[remove])
        except Exception as cleanup:  # noqa: BLE001
            from adloop.safety.outcomes import PartialApplyError

            raise PartialApplyError(
                f"{step} failed: {exc}. Removing the half set-up experiment failed too ({cleanup}): it is in "
                "Google Ads with status SETUP and does not serve. Remove it there, then draft again.",
                created={"experiment": [experiment_name]},
            ) from None
        raise ValueError(f"{step} failed: {exc}. The experiment was removed again; nothing else changed.") from None

    try:
        arms = client.get_service("ExperimentArmService")
        split = int(changes["traffic_split"])
        arm_ops = []
        for label, control, share in (("Control", True, 100 - split), ("Treatment", False, split)):
            arm_op = client.get_type("ExperimentArmOperation")
            arm = arm_op.create
            arm.experiment = experiment_name
            arm.name = label
            arm.control = control
            arm.traffic_split = share
            if control:
                arm.campaigns.append(f"customers/{cid}/campaigns/{changes['campaign_id']}")
            arm_ops.append(arm_op)
        # The response must carry the arms themselves: the treatment's draft
        # campaign only comes back that way. The client's flattened call has
        # no response_content_type argument, so the request goes as an object.
        request = client.get_type("MutateExperimentArmsRequest")
        request.customer_id = cid
        request.operations.extend(arm_ops)
        request.response_content_type = client.enums.ResponseContentTypeEnum.MUTABLE_RESOURCE
        arm_response = arms.mutate_experiment_arms(request=request)
    except Exception as exc:  # noqa: BLE001
        undo("Creating the experiment arms", exc)
    if validating:
        return {"experiment": None, "status": "VALIDATED",
                "note": "Google checked the experiment; the arms, the bidding change and scheduling build on it "
                        "and are checked at the real apply."}

    try:
        treatment = arm_response.results[1].experiment_arm
        draft_campaigns = list(treatment.in_design_campaigns)
        if not draft_campaigns:
            raise ValueError("Google returned no draft campaign for the treatment arm")
        campaign_op = client.get_type("CampaignOperation")
        campaign_op.update.resource_name = draft_campaigns[0]
        paths = _set_bidding(client, campaign_op.update, changes["bidding"])
        campaign_op.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=paths))
        client.get_service("CampaignService").mutate_campaigns(customer_id=cid, operations=[campaign_op])
    except Exception as exc:  # noqa: BLE001
        undo("Changing the treatment's bidding", exc)
    try:
        operation = experiments.schedule_experiment(resource_name=experiment_name)
    except Exception as exc:  # noqa: BLE001
        undo("Scheduling the experiment", exc)
    return {
        "experiment": experiment_name,
        "experiment_id": experiment_name.rsplit("/", 1)[-1],
        "treatment_draft_campaign": draft_campaigns[0],
        "status": "SCHEDULING",
        "operation": getattr(getattr(operation, "operation", None), "name", None),
        "next_steps": (
            "Google is creating the experiment campaign; get_experiments shows the status (ENABLED once it is "
            "scheduled) and, once it serves, each arm's results. End it or promote the winner with "
            "draft_end_experiment."
        ),
    }


def draft_end_experiment(
    config: AdLoopConfig, *, customer_id: str = "", experiment_id: str = "", action: str = "end",
) -> dict:
    """Draft ending an experiment, or promoting its treatment onto the base campaign: returns a PREVIEW."""
    from adloop.safety.guards import store_draft
    from adloop.safety.preview import ChangePlan

    action = str(action or "").strip().lower()
    if action not in ("end", "promote"):
        return {"error": "action must be 'end' (stop the treatment) or 'promote' (apply it to the base campaign)"}
    operation = OPERATION_END if action == "end" else OPERATION_PROMOTE
    if blocked := _blocked(operation, config):
        return blocked
    experiment_id = str(experiment_id or "").strip()
    if not experiment_id.isdigit():
        return {"error": "experiment_id is required (get_experiments lists them)"}
    found = [e for e in _experiments(config, customer_id) if e["experiment_id"] == experiment_id]
    if not found:
        return {"error": f"Experiment {experiment_id} was not found in this account"}
    e = found[0]
    if e["status"] != "ENABLED":
        return {"error": f"Experiment '{e['name']}' is {e['status']}; only a scheduled or running experiment (ENABLED) "
                         "can be ended or promoted."}
    control = next((a for a in e["arms"] if a["control"]), None)
    treatment = next((a for a in e["arms"] if not a["control"]), None)
    base = (control or {}).get("campaign_ids", [None])[0] if control else None
    trial = (treatment or {}).get("campaign_ids", [None])[0] if treatment else None
    settings = {}
    ids = [c for c in (base, trial) if c]
    if ids:
        for r in _query(config, customer_id, f"SELECT {_CAMPAIGN_FIELDS} FROM campaign WHERE campaign.id IN "
                                             f"({', '.join(ids)})"):
            settings[str(r.get("campaign.id"))] = r
    base_row, trial_row = settings.get(base or ""), settings.get(trial or "")
    if action == "end":
        warnings = [
            "The experiment campaign stops; the base campaign gets all its traffic again, with its own settings. "
            "The results stay readable with get_experiments.",
        ]
    else:
        warnings = [
            "Promoting copies the treatment's changes onto the base campaign and ends the experiment. The base "
            "campaign then bids like the treatment for all its traffic; going back means changing it again by hand.",
            "Promote only on a clear result: compare CPA or ROAS over the whole run (get_experiments).",
        ]
    plan = ChangePlan(
        operation=operation,
        entity_type="experiment",
        entity_id=experiment_id,
        customer_id=customer_id,
        changes={
            "experiment_id": experiment_id,
            "experiment_name": e["name"],
            "action": action,
            "base_campaign": (base_row or {}).get("campaign.name") or base,
            "base_bidding": _bidding_text(_bidding(base_row)) if base_row else None,
            "treatment_bidding": _bidding_text(_bidding(trial_row)) if trial_row else None,
        },
        apply_only_payload={"experiment": e["resource_name"]},
        requires_double_confirm=action == "promote",
    )
    return store_draft(plan, warnings=warnings)


def apply_end_experiment(client: object, cid: str, changes: dict) -> dict:
    client.get_service("ExperimentService").end_experiment(experiment=changes["experiment"])
    return {"experiment_id": changes["experiment_id"], "status": "ENDED",
            "next_steps": "The base campaign serves alone again. get_experiments keeps the results."}


def apply_promote_experiment(client: object, cid: str, changes: dict) -> dict:
    operation = client.get_service("ExperimentService").promote_experiment(resource_name=changes["experiment"])
    return {
        "experiment_id": changes["experiment_id"],
        "status": "PROMOTING",
        "operation": getattr(getattr(operation, "operation", None), "name", None),
        "next_steps": "Google copies the treatment's changes onto the base campaign; get_experiments shows "
                      "PROMOTED when it is done. Check the base campaign's bidding afterwards (get_campaign_settings).",
    }
