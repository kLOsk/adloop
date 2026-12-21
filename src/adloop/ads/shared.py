"""Shared budgets and portfolio bid strategies in Google Ads.

Both are things several campaigns use together:

Shared budget
    A ``campaign_budget`` with ``explicitly_shared`` true. Its amount is the
    daily budget of all its campaigns together, and Google moves the money
    between them. A campaign has exactly one budget (``campaign.campaign_budget``);
    joining a shared one leaves its own behind, leaving one needs a new own
    budget in the same request.

Portfolio bid strategy
    A ``bidding_strategy`` resource with a name, a type and its targets. A
    campaign points to it with ``campaign.bidding_strategy``; Google then bids
    for all its campaigns toward one target. Leaving a portfolio means giving
    the campaign a strategy of its own, which ``update_campaign`` does.

Every change is one ``GoogleAdsService.mutate`` request: a new budget or
strategy and the campaigns that move onto it apply together or not at all.
The state the preview showed (amount, targets, which campaigns use it, what
each campaign used before) is read again right before the mutate.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from adloop.ads.currency import to_micros

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

CREATE_BUDGET = "create_shared_budget"
UPDATE_BUDGET = "update_shared_budget"
REMOVE_BUDGET = "remove_shared_budget"
ASSIGN_BUDGET = "assign_shared_budget"
LEAVE_BUDGET = "leave_shared_budget"
CREATE_STRATEGY = "create_bid_strategy"
UPDATE_STRATEGY = "update_bid_strategy"
REMOVE_STRATEGY = "remove_bid_strategy"
ASSIGN_STRATEGY = "assign_bid_strategy"

MAX_NAME = 255
MAX_CAMPAIGNS = 50

# What a portfolio can be here, and the campaign-level names people use for
# the same thing. Google folded Target CPA and Target ROAS into Maximize
# conversions and Maximize conversion value with a target.
_STRATEGY_TYPES = {
    "MAXIMIZE_CONVERSIONS": "MAXIMIZE_CONVERSIONS",
    "TARGET_CPA": "MAXIMIZE_CONVERSIONS",
    "MAXIMIZE_CONVERSION_VALUE": "MAXIMIZE_CONVERSION_VALUE",
    "TARGET_ROAS": "MAXIMIZE_CONVERSION_VALUE",
    "TARGET_SPEND": "TARGET_SPEND",
    "MAXIMIZE_CLICKS": "TARGET_SPEND",
}
_SMART = frozenset({"MAXIMIZE_CONVERSIONS", "MAXIMIZE_CONVERSION_VALUE", "TARGET_CPA", "TARGET_ROAS"})
_TYPE_WORDS = {
    "MAXIMIZE_CONVERSIONS": "Maximize conversions",
    "MAXIMIZE_CONVERSION_VALUE": "Maximize conversion value",
    "TARGET_SPEND": "Maximize clicks",
    "TARGET_CPA": "Target CPA",
    "TARGET_ROAS": "Target ROAS",
    "TARGET_IMPRESSION_SHARE": "Target impression share",
}

_LEARNING = (
    "A new bid strategy puts a campaign into Google's learning phase, usually for up to "
    "a week. Ads keep serving meanwhile."
)


def _blocked(operation: str, config: AdLoopConfig) -> dict | None:
    from adloop.safety.guards import blocked_operation_error

    return blocked_operation_error(operation, config.safety)



def _money(micros: object) -> float:
    try:
        return round(int(micros or 0) / 1_000_000, 2)
    except (TypeError, ValueError):
        return 0.0


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _clean_name(value: object) -> str:
    return " ".join(str(value or "").split())


def _resource_id(resource: object) -> str:
    return str(resource or "").rsplit("/", 1)[-1]


def _campaign_ids(values: list | None, errors: list[str]) -> list[str]:
    ids: list[str] = []
    for raw in values or []:
        value = str(raw or "").strip()
        if not value:
            continue
        if not value.isdigit():
            errors.append(f"campaign_ids must be numeric, got '{value}'")
        elif value not in ids:
            ids.append(value)
    if len(ids) > MAX_CAMPAIGNS:
        errors.append(f"At most {MAX_CAMPAIGNS} campaigns per change, got {len(ids)}")
    return ids


def _campaigns(config: AdLoopConfig, customer_id: str) -> list[dict]:
    """Every campaign that is not removed, with its budget and bidding."""
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, (
        "SELECT campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type, "
        "campaign.bidding_strategy_type, campaign.campaign_budget, campaign.bidding_strategy, "
        "campaign.keyword_match_type, campaign_budget.amount_micros, campaign_budget.explicitly_shared, "
        "campaign_budget.name FROM campaign WHERE campaign.status != 'REMOVED'"
    ))
    return [
        {
            "id": str(row.get("campaign.id")),
            "name": row.get("campaign.name") or "",
            "status": row.get("campaign.status") or "",
            "channel": row.get("campaign.advertising_channel_type") or "",
            "bidding_strategy": row.get("campaign.bidding_strategy_type") or "",
            "budget_id": _resource_id(row.get("campaign.campaign_budget")),
            "budget_amount": _money(row.get("campaign_budget.amount_micros")),
            "budget_shared": bool(row.get("campaign_budget.explicitly_shared")),
            "budget_name": row.get("campaign_budget.name") or "",
            "strategy_id": _resource_id(row.get("campaign.bidding_strategy")),
            "broad_match": (row.get("campaign.keyword_match_type") or "") == "BROAD",
        }
        for row in rows
    ]


def _brief(campaign: dict) -> dict:
    return {"id": campaign["id"], "name": campaign["name"], "status": campaign["status"]}


# ---------------------------------------------------------------------------
# Shared budgets
# ---------------------------------------------------------------------------


def _shared_budgets(config: AdLoopConfig, customer_id: str) -> list[dict]:
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, (
        "SELECT campaign_budget.id, campaign_budget.name, campaign_budget.amount_micros, "
        "campaign_budget.status, campaign_budget.explicitly_shared, campaign_budget.delivery_method "
        "FROM campaign_budget WHERE campaign_budget.explicitly_shared = TRUE "
        "AND campaign_budget.status != 'REMOVED'"
    ))
    return sorted(
        (
            {
                "budget_id": str(row.get("campaign_budget.id")),
                "name": row.get("campaign_budget.name") or "",
                "daily_budget": _money(row.get("campaign_budget.amount_micros")),
            }
            for row in rows
        ),
        key=lambda budget: budget["name"].lower(),
    )


def get_shared_budgets(config: AdLoopConfig, *, customer_id: str = "") -> dict:
    """Read-only: the account's shared budgets and the campaigns on each."""
    from adloop.ads.currency import get_currency_code

    budgets = _shared_budgets(config, customer_id)
    campaigns = _campaigns(config, customer_id)
    for budget in budgets:
        budget["campaigns"] = [_brief(c) for c in campaigns if c["budget_id"] == budget["budget_id"]]
    insights: list[str] = []
    if not budgets:
        insights.append(
            "The account has no shared budget: every campaign has its own. "
            "draft_shared_budget creates one."
        )
    empty = [b["name"] for b in budgets if not b["campaigns"]]
    if empty:
        insights.append(f"No campaign uses: {', '.join(empty)}.")
    for budget in budgets:
        if len(budget["campaigns"]) > 1:
            insights.append(
                f"'{budget['name']}': {budget['daily_budget']:g} a day is what "
                f"{len(budget['campaigns'])} campaigns spend together, not each."
            )
    return {
        "shared_budgets": budgets,
        "total_shared_budgets": len(budgets),
        "currency": get_currency_code(config, customer_id),
        "insights": insights,
    }


def _joining(campaigns: list[dict], ids: list[str], budget_id: str, errors: list[str],
             warnings: list[str]) -> list[dict]:
    """The campaigns that move onto a shared budget, as the preview shows them."""
    by_id = {c["id"]: c for c in campaigns}
    rows = []
    for campaign_id in ids:
        campaign = by_id.get(campaign_id)
        if campaign is None:
            errors.append(f"Campaign {campaign_id} was not found in this account (or is removed)")
            continue
        if budget_id and campaign["budget_id"] == budget_id:
            warnings.append(f"'{campaign['name']}' is on this budget already; left out.")
            continue
        row = {
            "id": campaign_id,
            "name": campaign["name"],
            "status": campaign["status"],
            "current_daily_budget": campaign["budget_amount"],
        }
        if campaign["budget_shared"]:
            row["current_budget"] = f"shared budget '{campaign['budget_name']}'"
        rows.append(row)
    return rows


def _pins(rows: list[dict], campaigns: list[dict]) -> list[dict]:
    by_id = {c["id"]: c for c in campaigns}
    return [{"id": r["id"], "expected_budget_id": by_id[r["id"]]["budget_id"]} for r in rows]


def _together_warning(name: str, amount: float, rows: list[dict], already: int = 0) -> str:
    was = sum(r["current_daily_budget"] for r in rows if "current_budget" not in r)
    count = len(rows) + already
    text = (
        f"'{name}': {amount:g} a day becomes the budget of {count} campaign(s) together. "
        "Google moves it between them by itself, so one campaign can take most of it."
    )
    own = [r for r in rows if "current_budget" not in r]
    if own:
        text += f" The {len(own)} campaign(s) joining had {was:g} a day of their own in total."
    return text


def draft_shared_budget(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    action: str = "create",
    name: str = "",
    daily_budget: float = 0,
    budget_id: str = "",
    campaign_ids: list | None = None,
) -> dict:
    """Draft creating, changing or removing a shared budget: returns a PREVIEW."""
    from adloop.safety.guards import SafetyViolation, check_budget_cap, store_draft
    from adloop.safety.preview import ChangePlan

    action = str(action or "").strip().lower()
    operation = {"create": CREATE_BUDGET, "update": UPDATE_BUDGET, "remove": REMOVE_BUDGET}.get(action)
    if operation is None:
        return {"error": "Validation failed", "details": ["action must be create, update or remove"]}
    if blocked := _blocked(operation, config):
        return blocked

    name, budget_id = _clean_name(name), str(budget_id or "").strip()
    errors: list[str] = []
    ids = _campaign_ids(campaign_ids, errors)
    if len(name) > MAX_NAME:
        errors.append(f"name is {len(name)} characters; at most {MAX_NAME}")
    if not _is_number(daily_budget) or daily_budget < 0:
        errors.append("daily_budget must be an amount in the account's currency")
    elif daily_budget:
        try:
            check_budget_cap(daily_budget, config.safety)
        except SafetyViolation as e:
            errors.append(str(e))
    if action == "create":
        if not name:
            errors.append("name is required to create a shared budget")
        if not daily_budget:
            errors.append("daily_budget is required to create a shared budget")
        if budget_id:
            errors.append("budget_id belongs to update and remove; leave it out to create a budget")
    else:
        if not budget_id.isdigit():
            errors.append(f"budget_id must be numeric for {action}, got '{budget_id}'")
        if ids:
            errors.append("campaign_ids belongs to create; draft_shared_budget_assignment moves campaigns")
    if action == "remove" and (name or daily_budget):
        errors.append("remove takes only budget_id")
    if errors:
        return {"error": "Validation failed", "details": errors}

    budgets = _shared_budgets(config, customer_id)
    campaigns = _campaigns(config, customer_id)
    by_name = {b["name"].lower(): b for b in budgets}
    warnings: list[str] = []

    if action == "create":
        if name.lower() in by_name:
            existing = by_name[name.lower()]
            return {
                "status": "NO_CHANGE",
                "message": (
                    f"A shared budget named '{existing['name']}' already exists (budget_id "
                    f"{existing['budget_id']}). Use it, or pick another name."
                ),
                "shared_budget": existing,
            }
        rows = _joining(campaigns, ids, "", errors, warnings)
        if errors:
            return {"error": "Validation failed", "details": errors}
        changes: dict = {"name": name, "daily_budget": daily_budget}
        if rows:
            changes["campaigns"] = rows
            warnings.insert(0, _together_warning(name, daily_budget, rows))
        else:
            warnings.append("No campaign uses the new budget until one is moved onto it.")
        plan = ChangePlan(
            operation=CREATE_BUDGET, entity_type="shared_budget", entity_id="", customer_id=customer_id,
            changes=changes,
            apply_only_payload={"campaign_pins": _pins(rows, campaigns)},
            # Moving running campaigns onto one budget changes what each can spend.
            requires_double_confirm=any(r["status"] == "ENABLED" for r in rows),
        )
        return store_draft(plan, warnings=warnings)

    current = next((b for b in budgets if b["budget_id"] == budget_id), None)
    if current is None:
        return {
            "error": (
                f"Shared budget {budget_id} was not found in this account (or is removed, or is "
                "a campaign's own budget). get_shared_budgets lists the shared budgets."
            )
        }
    users = [c for c in campaigns if c["budget_id"] == budget_id]

    if action == "remove":
        if users:
            names = ", ".join(f"'{c['name']}'" for c in users)
            return {
                "error": "Validation failed",
                "details": [
                    f"'{current['name']}' still funds {names}. Move them to another budget first "
                    "(draft_shared_budget_assignment)."
                ],
            }
        plan = ChangePlan(
            operation=REMOVE_BUDGET, entity_type="shared_budget", entity_id=budget_id,
            customer_id=customer_id,
            changes={"budget_id": budget_id, "name": current["name"], "daily_budget": current["daily_budget"]},
            requires_double_confirm=True,
        )
        return store_draft(plan, warnings=[f"Removing '{current['name']}' cannot be undone. No campaign uses it."])

    changes = {"budget_id": budget_id}
    if name and name != current["name"]:
        other = by_name.get(name.lower())
        if other is not None and other["budget_id"] != budget_id:
            return {
                "error": "Validation failed",
                "details": [f"Another shared budget is already named '{other['name']}'"],
            }
        changes.update(current_name=current["name"], name=name)
    else:
        changes["name"] = current["name"]
    amount_changes = bool(daily_budget) and daily_budget != current["daily_budget"]
    if amount_changes:
        changes.update(current_daily_budget=current["daily_budget"], daily_budget=daily_budget)
    if "current_name" not in changes and not amount_changes:
        return {
            "status": "NO_CHANGE",
            "message": "Nothing to change: give a new name or a daily_budget that differs.",
            "shared_budget": current,
        }
    changes["campaigns"] = [_brief(c) for c in users]
    if amount_changes and users:
        warnings.append(
            f"The new amount is the daily budget of {len(users)} campaign(s) together: "
            + ", ".join(f"'{c['name']}'" for c in users) + "."
        )
    plan = ChangePlan(
        operation=UPDATE_BUDGET, entity_type="shared_budget", entity_id=budget_id, customer_id=customer_id,
        changes=changes,
        apply_only_payload={
            "expected_amount_micros": to_micros(current["daily_budget"]),
            "expected_campaigns": sorted(c["id"] for c in users),
        },
        # Like a budget change through update_campaign on a shared budget.
        requires_double_confirm=amount_changes and bool(users),
    )
    return store_draft(plan, warnings=warnings or None)


def draft_shared_budget_assignment(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    budget_id: str = "",
    campaign_ids: list | None = None,
    remove: bool = False,
    own_daily_budget: float = 0,
) -> dict:
    """Draft moving campaigns onto a shared budget, or back to budgets of their own."""
    from adloop.safety.guards import SafetyViolation, check_budget_cap, store_draft
    from adloop.safety.preview import ChangePlan

    operation = LEAVE_BUDGET if remove else ASSIGN_BUDGET
    if blocked := _blocked(operation, config):
        return blocked
    budget_id = str(budget_id or "").strip()
    errors: list[str] = [] if budget_id.isdigit() else [f"budget_id must be numeric, got '{budget_id}'"]
    ids = _campaign_ids(campaign_ids, errors)
    if not ids and not errors:
        errors.append("Name at least one campaign in campaign_ids")
    if remove:
        if not _is_number(own_daily_budget) or own_daily_budget <= 0:
            errors.append(
                "own_daily_budget is required with remove=true: each campaign that leaves gets "
                "a budget of its own with that daily amount"
            )
        else:
            try:
                check_budget_cap(own_daily_budget, config.safety)
            except SafetyViolation as e:
                errors.append(str(e))
    elif own_daily_budget:
        errors.append("own_daily_budget belongs to remove=true")
    if errors:
        return {"error": "Validation failed", "details": errors}

    budget = next((b for b in _shared_budgets(config, customer_id) if b["budget_id"] == budget_id), None)
    if budget is None:
        return {
            "error": (
                f"Shared budget {budget_id} was not found in this account (or is removed). "
                "get_shared_budgets lists them; draft_shared_budget creates one."
            )
        }
    campaigns = _campaigns(config, customer_id)
    users = [c for c in campaigns if c["budget_id"] == budget_id]
    warnings: list[str] = []

    if not remove:
        rows = _joining(campaigns, ids, budget_id, errors, warnings)
        if errors:
            return {"error": "Validation failed", "details": errors}
        if not rows:
            return {
                "status": "NO_CHANGE",
                "message": "Every campaign named is on this budget already.",
                "details": warnings,
            }
        # Joining lets a campaign spend up to the whole shared amount, so the
        # cap applies as if that amount were being set.
        try:
            check_budget_cap(budget["daily_budget"], config.safety)
        except SafetyViolation as e:
            return {
                "error": "Validation failed",
                "details": [f"Shared budget '{budget['name']}': {e}. A campaign on it can spend all of it."],
            }
        warnings.insert(0, _together_warning(budget["name"], budget["daily_budget"], rows, len(users)))
        plan = ChangePlan(
            operation=ASSIGN_BUDGET, entity_type="shared_budget", entity_id=budget_id,
            customer_id=customer_id,
            changes={
                "budget_id": budget_id, "budget_name": budget["name"],
                "daily_budget": budget["daily_budget"], "campaigns": rows,
                "already_on_it": [_brief(c) for c in users],
            },
            apply_only_payload={"campaign_pins": _pins(rows, campaigns)},
            requires_double_confirm=any(r["status"] == "ENABLED" for r in rows + [_brief(c) for c in users]),
        )
        return store_draft(plan, warnings=warnings)

    on_it = {c["id"]: c for c in users}
    missing = [campaign_id for campaign_id in ids if campaign_id not in on_it]
    if missing:
        return {
            "error": "Validation failed",
            "details": [f"Not on shared budget '{budget['name']}': campaign(s) {', '.join(missing)}"],
        }
    rows = [{**_brief(on_it[campaign_id]), "new_own_daily_budget": own_daily_budget} for campaign_id in ids]
    staying = [c for c in users if c["id"] not in ids]
    warnings.append(
        f"Each campaign that leaves gets {own_daily_budget:g} a day of its own. "
        f"'{budget['name']}' keeps {budget['daily_budget']:g} a day for "
        + (f"{len(staying)} campaign(s)." if staying else "no campaign: nothing uses it afterwards.")
    )
    plan = ChangePlan(
        operation=LEAVE_BUDGET, entity_type="shared_budget", entity_id=budget_id, customer_id=customer_id,
        changes={
            "budget_id": budget_id, "budget_name": budget["name"],
            "shared_daily_budget": budget["daily_budget"], "campaigns": rows,
        },
        apply_only_payload={
            "campaign_pins": [{"id": campaign_id, "expected_budget_id": budget_id} for campaign_id in ids],
            "own_amount_micros": to_micros(own_daily_budget),
        },
        requires_double_confirm=any(r["status"] == "ENABLED" for r in rows),
    )
    return store_draft(plan, warnings=warnings)


# ---------------------------------------------------------------------------
# Portfolio bid strategies
# ---------------------------------------------------------------------------


def _targets(strategy_type: str, row: dict) -> dict:
    prefix = "bidding_strategy."
    targets: dict = {}
    if strategy_type in ("MAXIMIZE_CONVERSIONS", "TARGET_CPA"):
        key = "maximize_conversions" if strategy_type == "MAXIMIZE_CONVERSIONS" else "target_cpa"
        value = _money(row.get(f"{prefix}{key}.target_cpa_micros"))
        if value:
            targets["target_cpa"] = value
    elif strategy_type in ("MAXIMIZE_CONVERSION_VALUE", "TARGET_ROAS"):
        key = "maximize_conversion_value" if strategy_type == "MAXIMIZE_CONVERSION_VALUE" else "target_roas"
        value = float(row.get(f"{prefix}{key}.target_roas") or 0)
        if value:
            targets["target_roas"] = round(value, 4)
    elif strategy_type == "TARGET_SPEND":
        value = _money(row.get(f"{prefix}target_spend.cpc_bid_ceiling_micros"))
        if value:
            targets["max_cpc"] = value
    return targets


def _strategies(config: AdLoopConfig, customer_id: str) -> list[dict]:
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, (
        "SELECT bidding_strategy.id, bidding_strategy.name, bidding_strategy.type, "
        "bidding_strategy.status, bidding_strategy.maximize_conversions.target_cpa_micros, "
        "bidding_strategy.maximize_conversion_value.target_roas, "
        "bidding_strategy.target_cpa.target_cpa_micros, bidding_strategy.target_roas.target_roas, "
        "bidding_strategy.target_spend.cpc_bid_ceiling_micros "
        "FROM bidding_strategy WHERE bidding_strategy.status != 'REMOVED'"
    ))
    strategies = []
    for row in rows:
        strategy_type = row.get("bidding_strategy.type") or ""
        strategies.append({
            "strategy_id": str(row.get("bidding_strategy.id")),
            "name": row.get("bidding_strategy.name") or "",
            "strategy_type": strategy_type,
            **_targets(strategy_type, row),
        })
    return sorted(strategies, key=lambda strategy: strategy["name"].lower())


def get_bid_strategies(config: AdLoopConfig, *, customer_id: str = "") -> dict:
    """Read-only: the account's portfolio bid strategies and their campaigns."""
    from adloop.ads.currency import get_currency_code

    strategies = _strategies(config, customer_id)
    campaigns = _campaigns(config, customer_id)
    for strategy in strategies:
        strategy["campaigns"] = [
            _brief(c) for c in campaigns if c["strategy_id"] == strategy["strategy_id"]
        ]
    insights: list[str] = []
    if not strategies:
        insights.append(
            "The account has no portfolio bid strategy: every campaign bids on its own. "
            "draft_bid_strategy creates one."
        )
    unused = [s["name"] for s in strategies if not s["campaigns"]]
    if unused:
        insights.append(f"No campaign uses: {', '.join(unused)}.")
    return {
        "bid_strategies": strategies,
        "total_bid_strategies": len(strategies),
        "currency": get_currency_code(config, customer_id),
        "insights": insights,
    }


def _strategy_inputs(strategy_type: str, target_cpa: float, target_roas: float, max_cpc: float,
                     errors: list[str], *, given_type: str = "") -> dict:
    """The targets a type takes, validated. ``given_type`` is what the caller typed."""
    targets: dict = {}
    for label, value in (("target_cpa", target_cpa), ("target_roas", target_roas), ("max_cpc", max_cpc)):
        if not _is_number(value) or value < 0:
            errors.append(f"{label} must be a number of 0 or more")
            return targets
    takes = {
        "MAXIMIZE_CONVERSIONS": "target_cpa",
        "MAXIMIZE_CONVERSION_VALUE": "target_roas",
        "TARGET_SPEND": "max_cpc",
    }[strategy_type]
    for label, value in (("target_cpa", target_cpa), ("target_roas", target_roas), ("max_cpc", max_cpc)):
        if value and label != takes:
            errors.append(f"{_TYPE_WORDS[strategy_type]} takes {takes}, not {label}")
    if given_type == "TARGET_CPA" and not target_cpa:
        errors.append("TARGET_CPA needs target_cpa")
    if given_type == "TARGET_ROAS" and not target_roas:
        errors.append("TARGET_ROAS needs target_roas")
    value = {"target_cpa": target_cpa, "target_roas": target_roas, "max_cpc": max_cpc}[takes]
    if value:
        targets[takes] = value
    return targets


def _moving(campaigns: list[dict], ids: list[str], strategy: dict, errors: list[str],
            warnings: list[str], names: dict[str, str]) -> list[dict]:
    """The campaigns that move onto a portfolio strategy, as the preview shows them."""
    by_id = {c["id"]: c for c in campaigns}
    rows = []
    smart = strategy["strategy_type"] in _SMART
    for campaign_id in ids:
        campaign = by_id.get(campaign_id)
        if campaign is None:
            errors.append(f"Campaign {campaign_id} was not found in this account (or is removed)")
            continue
        if strategy.get("strategy_id") and campaign["strategy_id"] == strategy["strategy_id"]:
            warnings.append(f"'{campaign['name']}' uses this strategy already; left out.")
            continue
        if campaign["broad_match"] and not smart:
            errors.append(
                f"'{campaign['name']}' has campaign-level broad match on, which needs Smart "
                f"Bidding. {_TYPE_WORDS[strategy['strategy_type']]} is not: turn broad match off "
                "first (update_campaign keyword_match_type=\"UNSPECIFIED\")."
            )
            continue
        current = _TYPE_WORDS.get(campaign["bidding_strategy"], campaign["bidding_strategy"])
        if campaign["strategy_id"]:
            current += f" (portfolio '{names.get(campaign['strategy_id'], campaign['strategy_id'])}')"
        rows.append({
            "id": campaign_id, "name": campaign["name"], "status": campaign["status"],
            "current_bidding": current,
        })
    return rows


def _strategy_pins(rows: list[dict], campaigns: list[dict]) -> list[dict]:
    by_id = {c["id"]: c for c in campaigns}
    return [
        {
            "id": r["id"],
            "expected_strategy_id": by_id[r["id"]]["strategy_id"],
            "expected_type": by_id[r["id"]]["bidding_strategy"],
        }
        for r in rows
    ]


def draft_bid_strategy(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    action: str = "create",
    name: str = "",
    strategy_type: str = "",
    target_cpa: float = 0,
    target_roas: float = 0,
    max_cpc: float = 0,
    strategy_id: str = "",
    campaign_ids: list | None = None,
) -> dict:
    """Draft creating, changing or removing a portfolio bid strategy: returns a PREVIEW."""
    from adloop.safety.guards import SafetyViolation, check_bid_increase, store_draft
    from adloop.safety.preview import ChangePlan

    action = str(action or "").strip().lower()
    operation = {"create": CREATE_STRATEGY, "update": UPDATE_STRATEGY, "remove": REMOVE_STRATEGY}.get(action)
    if operation is None:
        return {"error": "Validation failed", "details": ["action must be create, update or remove"]}
    if blocked := _blocked(operation, config):
        return blocked

    name, strategy_id = _clean_name(name), str(strategy_id or "").strip()
    given_type = str(strategy_type or "").strip().upper()
    errors: list[str] = []
    ids = _campaign_ids(campaign_ids, errors)
    if len(name) > MAX_NAME:
        errors.append(f"name is {len(name)} characters; at most {MAX_NAME}")
    if action == "create":
        if not name:
            errors.append("name is required to create a bid strategy")
        if given_type not in _STRATEGY_TYPES:
            errors.append(
                "strategy_type must be MAXIMIZE_CONVERSIONS, MAXIMIZE_CONVERSION_VALUE or "
                "TARGET_SPEND (Maximize clicks); TARGET_CPA and TARGET_ROAS are taken as the "
                "first two with a target"
            )
        if strategy_id:
            errors.append("strategy_id belongs to update and remove; leave it out to create a strategy")
    else:
        if not strategy_id.isdigit():
            errors.append(f"strategy_id must be numeric for {action}, got '{strategy_id}'")
        if given_type:
            errors.append("A strategy's type cannot change; create a new one instead")
        if ids:
            errors.append("campaign_ids belongs to create; draft_bid_strategy_assignment moves campaigns")
    if action == "remove" and (name or target_cpa or target_roas or max_cpc):
        errors.append("remove takes only strategy_id")
    if errors:
        return {"error": "Validation failed", "details": errors}

    strategies = _strategies(config, customer_id)
    campaigns = _campaigns(config, customer_id)
    by_name = {s["name"].lower(): s for s in strategies}
    names = {s["strategy_id"]: s["name"] for s in strategies}
    warnings: list[str] = []

    if action == "create":
        resolved = _STRATEGY_TYPES[given_type]
        targets = _strategy_inputs(resolved, target_cpa, target_roas, max_cpc, errors, given_type=given_type)
        if errors:
            return {"error": "Validation failed", "details": errors}
        if name.lower() in by_name:
            existing = by_name[name.lower()]
            return {
                "status": "NO_CHANGE",
                "message": (
                    f"A bid strategy named '{existing['name']}' already exists (strategy_id "
                    f"{existing['strategy_id']}). Use it, or pick another name."
                ),
                "bid_strategy": existing,
            }
        rows = _moving(campaigns, ids, {"strategy_type": resolved}, errors, warnings, names)
        if errors:
            return {"error": "Validation failed", "details": errors}
        changes: dict = {"name": name, "strategy_type": resolved, **targets}
        if rows:
            changes["campaigns"] = rows
            warnings.insert(0, _LEARNING)
        else:
            warnings.append("No campaign uses the new strategy until one is moved onto it.")
        if resolved in _SMART:
            warnings.append(
                "Smart Bidding needs conversions to learn from: check that conversion tracking "
                "works before a campaign relies on this strategy."
            )
        plan = ChangePlan(
            operation=CREATE_STRATEGY, entity_type="bid_strategy", entity_id="", customer_id=customer_id,
            changes=changes,
            apply_only_payload={"campaign_pins": _strategy_pins(rows, campaigns)},
            requires_double_confirm=any(r["status"] == "ENABLED" for r in rows),
        )
        return store_draft(plan, warnings=warnings)

    current = next((s for s in strategies if s["strategy_id"] == strategy_id), None)
    if current is None:
        return {
            "error": (
                f"Bid strategy {strategy_id} was not found in this account (or is removed). "
                "get_bid_strategies lists the portfolio strategies."
            )
        }
    users = [c for c in campaigns if c["strategy_id"] == strategy_id]

    if action == "remove":
        if users:
            listed = ", ".join(f"'{c['name']}'" for c in users)
            return {
                "error": "Validation failed",
                "details": [
                    f"'{current['name']}' still bids for {listed}. Give them another strategy first "
                    "(update_campaign bidding_strategy, or draft_bid_strategy_assignment)."
                ],
            }
        plan = ChangePlan(
            operation=REMOVE_STRATEGY, entity_type="bid_strategy", entity_id=strategy_id,
            customer_id=customer_id,
            changes={"strategy_id": strategy_id, "name": current["name"],
                     "strategy_type": current["strategy_type"]},
            requires_double_confirm=True,
        )
        return store_draft(plan, warnings=[f"Removing '{current['name']}' cannot be undone. No campaign uses it."])

    kind = current["strategy_type"]
    if kind not in ("MAXIMIZE_CONVERSIONS", "MAXIMIZE_CONVERSION_VALUE", "TARGET_SPEND"):
        return {
            "error": "Validation failed",
            "details": [
                f"'{current['name']}' is a {_TYPE_WORDS.get(kind, kind)} strategy of the older "
                "kind; change it in Google Ads, or create a new portfolio strategy here."
            ],
        }
    targets = _strategy_inputs(kind, target_cpa, target_roas, max_cpc, errors)
    if errors:
        return {"error": "Validation failed", "details": errors}
    changes = {"strategy_id": strategy_id, "strategy_type": kind}
    if name and name != current["name"]:
        other = by_name.get(name.lower())
        if other is not None and other["strategy_id"] != strategy_id:
            return {
                "error": "Validation failed",
                "details": [f"Another bid strategy is already named '{other['name']}'"],
            }
        changes.update(current_name=current["name"], name=name)
    else:
        changes["name"] = current["name"]
    target_changes = False
    for key, value in targets.items():
        if value != current.get(key):
            if key == "max_cpc" and current.get(key):
                try:
                    check_bid_increase(current[key], value, config.safety)
                except SafetyViolation as e:
                    return {"error": "Validation failed", "details": [f"max_cpc: {e}"]}
            changes[f"current_{key}"] = current.get(key) or "none"
            changes[key] = value
            target_changes = True
    if "current_name" not in changes and not target_changes:
        return {
            "status": "NO_CHANGE",
            "message": "Nothing to change: give a new name or a target that differs.",
            "bid_strategy": current,
        }
    changes["campaigns"] = [_brief(c) for c in users]
    if target_changes and users:
        warnings.append(
            f"The new target applies to {len(users)} campaign(s) at once: "
            + ", ".join(f"'{c['name']}'" for c in users) + "."
        )
    plan = ChangePlan(
        operation=UPDATE_STRATEGY, entity_type="bid_strategy", entity_id=strategy_id,
        customer_id=customer_id,
        changes=changes,
        apply_only_payload={
            "expected": {key: current.get(key) or 0 for key in ("target_cpa", "target_roas", "max_cpc")},
            "expected_campaigns": sorted(c["id"] for c in users),
        },
        # One change that moves the bidding of several campaigns.
        requires_double_confirm=target_changes and len(users) > 1,
    )
    return store_draft(plan, warnings=warnings or None)


def draft_bid_strategy_assignment(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    strategy_id: str = "",
    campaign_ids: list | None = None,
) -> dict:
    """Draft moving campaigns onto a portfolio bid strategy: returns a PREVIEW."""
    from adloop.safety.guards import store_draft
    from adloop.safety.preview import ChangePlan

    if blocked := _blocked(ASSIGN_STRATEGY, config):
        return blocked
    strategy_id = str(strategy_id or "").strip()
    errors: list[str] = [] if strategy_id.isdigit() else [f"strategy_id must be numeric, got '{strategy_id}'"]
    ids = _campaign_ids(campaign_ids, errors)
    if not ids and not errors:
        errors.append("Name at least one campaign in campaign_ids")
    if errors:
        return {"error": "Validation failed", "details": errors}

    strategies = _strategies(config, customer_id)
    strategy = next((s for s in strategies if s["strategy_id"] == strategy_id), None)
    if strategy is None:
        return {
            "error": (
                f"Bid strategy {strategy_id} was not found in this account (or is removed). "
                "get_bid_strategies lists them; draft_bid_strategy creates one."
            )
        }
    campaigns = _campaigns(config, customer_id)
    names = {s["strategy_id"]: s["name"] for s in strategies}
    warnings: list[str] = []
    rows = _moving(campaigns, ids, strategy, errors, warnings, names)
    if errors:
        return {"error": "Validation failed", "details": errors}
    if not rows:
        return {
            "status": "NO_CHANGE",
            "message": "Every campaign named uses this strategy already.",
            "details": warnings,
        }
    warnings.insert(0, _LEARNING)
    targets = {key: strategy[key] for key in ("target_cpa", "target_roas", "max_cpc") if key in strategy}
    plan = ChangePlan(
        operation=ASSIGN_STRATEGY, entity_type="bid_strategy", entity_id=strategy_id,
        customer_id=customer_id,
        changes={
            "strategy_id": strategy_id, "strategy_name": strategy["name"],
            "strategy_type": strategy["strategy_type"], **targets, "campaigns": rows,
        },
        apply_only_payload={"campaign_pins": _strategy_pins(rows, campaigns)},
        requires_double_confirm=any(r["status"] == "ENABLED" for r in rows),
    )
    return store_draft(plan, warnings=warnings)


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def _enum_name(value: object) -> str:
    return str(getattr(value, "name", value) or "")


def _check_campaigns(client: object, cid: str, pins: list[dict], *, what: str) -> None:
    """Refuse when a campaign's budget or strategy moved after the preview."""
    if not pins:
        return
    service = client.get_service("GoogleAdsService")
    ids = ", ".join(str(pin["id"]) for pin in pins)
    found = {}
    for row in service.search(customer_id=cid, query=(
        "SELECT campaign.id, campaign.campaign_budget, campaign.bidding_strategy, "
        f"campaign.bidding_strategy_type FROM campaign WHERE campaign.id IN ({ids}) "
        "AND campaign.status != 'REMOVED'"
    )):
        found[str(row.campaign.id)] = row.campaign
    moved = []
    for pin in pins:
        campaign = found.get(str(pin["id"]))
        if campaign is None:
            moved.append(f"{pin['id']} (gone)")
        elif what == "budget":
            if _resource_id(campaign.campaign_budget) != str(pin.get("expected_budget_id") or ""):
                moved.append(str(pin["id"]))
        elif (
            _resource_id(campaign.bidding_strategy) != str(pin.get("expected_strategy_id") or "")
            or _enum_name(campaign.bidding_strategy_type) != str(pin.get("expected_type") or "")
        ):
            moved.append(str(pin["id"]))
    if moved:
        raise ValueError(
            f"These campaigns' {what} changed in Google Ads after the preview: "
            f"{', '.join(moved)}. Nothing was changed; draft again."
        )


def _users(client: object, cid: str, field: str, resource: str) -> list[str]:
    service = client.get_service("GoogleAdsService")
    return sorted(
        str(row.campaign.id) for row in service.search(customer_id=cid, query=(
            f"SELECT campaign.id FROM campaign WHERE campaign.{field} = '{resource}' "
            "AND campaign.status != 'REMOVED'"
        ))
    )


def _campaign_update(client: object, cid: str, campaign_id: str, field: str, value: str) -> object:
    from google.protobuf import field_mask_pb2

    operation = client.get_type("MutateOperation")
    campaign = operation.campaign_operation.update
    campaign.resource_name = f"customers/{cid}/campaigns/{campaign_id}"
    setattr(campaign, field, value)
    operation.campaign_operation.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=[field]))
    return operation


def _budget_create(client: object, resource: str, name: str, amount_micros: int, shared: bool) -> object:
    operation = client.get_type("MutateOperation")
    budget = operation.campaign_budget_operation.create
    budget.resource_name = resource
    if name:
        budget.name = name
    budget.amount_micros = int(amount_micros)
    budget.delivery_method = client.enums.BudgetDeliveryMethodEnum.STANDARD
    budget.explicitly_shared = shared
    return operation


def _mutate(client: object, cid: str, operations: list) -> list[str]:
    response = client.get_service("GoogleAdsService").mutate(customer_id=cid, mutate_operations=operations)
    names = []
    for result in getattr(response, "mutate_operation_responses", None) or []:
        for field in ("campaign_budget_result", "bidding_strategy_result", "campaign_result"):
            name = getattr(getattr(result, field, None), "resource_name", "")
            if name:
                names.append(name)
                break
    return names


def apply_create_shared_budget(client: object, cid: str, changes: dict) -> dict:
    pins = changes.get("campaign_pins") or []
    _check_campaigns(client, cid, pins, what="budget")
    resource = f"customers/{cid}/campaignBudgets/-1"
    operations = [_budget_create(client, resource, changes["name"], to_micros(changes["daily_budget"]), True)]
    operations += [_campaign_update(client, cid, pin["id"], "campaign_budget", resource) for pin in pins]
    names = _mutate(client, cid, operations)
    created = names[0] if names else ""
    return {"resource_name": created, "budget_id": _resource_id(created), "campaigns_moved": len(pins)}


def _current_budget(client: object, cid: str, budget_id: str) -> object | None:
    rows = list(client.get_service("GoogleAdsService").search(customer_id=cid, query=(
        "SELECT campaign_budget.id, campaign_budget.amount_micros, campaign_budget.status, "
        f"campaign_budget.explicitly_shared FROM campaign_budget WHERE campaign_budget.id = {budget_id}"
    )))
    return rows[0].campaign_budget if rows else None


def apply_update_shared_budget(client: object, cid: str, changes: dict) -> dict:
    from google.protobuf import field_mask_pb2

    budget_id = str(changes["budget_id"])
    resource = f"customers/{cid}/campaignBudgets/{budget_id}"
    current = _current_budget(client, cid, budget_id)
    if current is None or _enum_name(current.status) == "REMOVED":
        raise ValueError(f"Shared budget {budget_id} no longer exists; nothing was changed.")
    if (
        int(current.amount_micros or 0) != int(changes.get("expected_amount_micros") or 0)
        or _users(client, cid, "campaign_budget", resource) != sorted(changes.get("expected_campaigns") or [])
    ):
        raise ValueError(
            "The budget's amount or the campaigns on it changed in Google Ads after the "
            "preview. Nothing was changed; draft again."
        )
    operation = client.get_type("MutateOperation")
    budget = operation.campaign_budget_operation.update
    budget.resource_name = resource
    paths = []
    if "current_name" in changes:
        budget.name = changes["name"]
        paths.append("name")
    if "current_daily_budget" in changes:
        budget.amount_micros = to_micros(changes["daily_budget"])
        paths.append("amount_micros")
    operation.campaign_budget_operation.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=paths))
    _mutate(client, cid, [operation])
    return {"resource_name": resource, "updated": paths}


def apply_remove_shared_budget(client: object, cid: str, changes: dict) -> dict:
    resource = f"customers/{cid}/campaignBudgets/{changes['budget_id']}"
    users = _users(client, cid, "campaign_budget", resource)
    if users:
        raise ValueError(
            f"Campaign(s) {', '.join(users)} use this budget now. Nothing was removed; draft again."
        )
    operation = client.get_type("MutateOperation")
    operation.campaign_budget_operation.remove = resource
    _mutate(client, cid, [operation])
    return {"removed": resource}


def apply_assign_shared_budget(client: object, cid: str, changes: dict) -> dict:
    pins = changes.get("campaign_pins") or []
    if not pins:
        raise ValueError("The plan names no campaigns; draft the change again.")
    _check_campaigns(client, cid, pins, what="budget")
    resource = f"customers/{cid}/campaignBudgets/{changes['budget_id']}"
    _mutate(client, cid, [
        _campaign_update(client, cid, pin["id"], "campaign_budget", resource) for pin in pins])
    return {"resource_name": resource, "campaigns_moved": len(pins)}


def apply_leave_shared_budget(client: object, cid: str, changes: dict) -> dict:
    pins = changes.get("campaign_pins") or []
    amount = int(changes.get("own_amount_micros") or 0)
    if not pins or amount <= 0:
        raise ValueError("The plan names no campaigns or no budget; draft the change again.")
    _check_campaigns(client, cid, pins, what="budget")
    names = {row["id"]: row["name"] for row in changes.get("campaigns") or []}
    operations = []
    for index, pin in enumerate(pins, start=1):
        resource = f"customers/{cid}/campaignBudgets/-{index}"
        name = f"Budget - {names.get(pin['id']) or pin['id']}"
        operations.append(_budget_create(client, resource, name, amount, False))
        operations.append(_campaign_update(client, cid, pin["id"], "campaign_budget", resource))
    _mutate(client, cid, operations)
    return {"campaigns_moved": len(pins), "own_daily_budget": amount / 1_000_000}


def _set_targets(strategy: object, strategy_type: str, changes: dict) -> list[str]:
    """Fill the strategy's scheme; return the update-mask paths it touched."""
    if strategy_type == "MAXIMIZE_CONVERSIONS":
        # SetInParent marks the scheme as chosen even when no target is set.
        strategy._pb.maximize_conversions.SetInParent()
        strategy.maximize_conversions.target_cpa_micros = to_micros(changes.get("target_cpa") or 0)
        return ["maximize_conversions.target_cpa_micros"]
    if strategy_type == "MAXIMIZE_CONVERSION_VALUE":
        strategy._pb.maximize_conversion_value.SetInParent()
        strategy.maximize_conversion_value.target_roas = float(changes.get("target_roas") or 0)
        return ["maximize_conversion_value.target_roas"]
    strategy._pb.target_spend.SetInParent()
    if changes.get("max_cpc"):
        strategy.target_spend.cpc_bid_ceiling_micros = to_micros(changes["max_cpc"])
    return ["target_spend.cpc_bid_ceiling_micros"]


def apply_create_bid_strategy(client: object, cid: str, changes: dict) -> dict:
    pins = changes.get("campaign_pins") or []
    _check_campaigns(client, cid, pins, what="bid strategy")
    resource = f"customers/{cid}/biddingStrategies/-1"
    operation = client.get_type("MutateOperation")
    strategy = operation.bidding_strategy_operation.create
    strategy.resource_name = resource
    strategy.name = changes["name"]
    _set_targets(strategy, changes["strategy_type"], changes)
    operations = [operation]
    operations += [_campaign_update(client, cid, pin["id"], "bidding_strategy", resource) for pin in pins]
    names = _mutate(client, cid, operations)
    created = names[0] if names else ""
    return {"resource_name": created, "strategy_id": _resource_id(created), "campaigns_moved": len(pins)}


def _current_strategy(client: object, cid: str, strategy_id: str) -> dict | None:
    rows = list(client.get_service("GoogleAdsService").search(customer_id=cid, query=(
        "SELECT bidding_strategy.id, bidding_strategy.status, "
        "bidding_strategy.maximize_conversions.target_cpa_micros, "
        "bidding_strategy.maximize_conversion_value.target_roas, "
        "bidding_strategy.target_spend.cpc_bid_ceiling_micros "
        f"FROM bidding_strategy WHERE bidding_strategy.id = {strategy_id}"
    )))
    if not rows:
        return None
    strategy = rows[0].bidding_strategy
    return {
        "status": _enum_name(strategy.status),
        "target_cpa": _money(strategy.maximize_conversions.target_cpa_micros),
        "target_roas": round(float(strategy.maximize_conversion_value.target_roas or 0), 4),
        "max_cpc": _money(strategy.target_spend.cpc_bid_ceiling_micros),
    }


def apply_update_bid_strategy(client: object, cid: str, changes: dict) -> dict:
    from google.protobuf import field_mask_pb2

    strategy_id = str(changes["strategy_id"])
    resource = f"customers/{cid}/biddingStrategies/{strategy_id}"
    current = _current_strategy(client, cid, strategy_id)
    if current is None or current["status"] == "REMOVED":
        raise ValueError(f"Bid strategy {strategy_id} no longer exists; nothing was changed.")
    expected = changes.get("expected") or {}
    if (
        any(abs(float(current[key]) - float(expected.get(key) or 0)) > 0.005
            for key in ("target_cpa", "target_roas", "max_cpc"))
        or _users(client, cid, "bidding_strategy", resource) != sorted(changes.get("expected_campaigns") or [])
    ):
        raise ValueError(
            "The strategy's targets or the campaigns on it changed in Google Ads after the "
            "preview. Nothing was changed; draft again."
        )
    operation = client.get_type("MutateOperation")
    strategy = operation.bidding_strategy_operation.update
    strategy.resource_name = resource
    paths = []
    if "current_name" in changes:
        strategy.name = changes["name"]
        paths.append("name")
    if any(f"current_{key}" in changes for key in ("target_cpa", "target_roas", "max_cpc")):
        paths += _set_targets(strategy, changes["strategy_type"], changes)
    operation.bidding_strategy_operation.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=paths))
    _mutate(client, cid, [operation])
    return {"resource_name": resource, "updated": paths}


def apply_remove_bid_strategy(client: object, cid: str, changes: dict) -> dict:
    resource = f"customers/{cid}/biddingStrategies/{changes['strategy_id']}"
    users = _users(client, cid, "bidding_strategy", resource)
    if users:
        raise ValueError(
            f"Campaign(s) {', '.join(users)} use this strategy now. Nothing was removed; draft again."
        )
    operation = client.get_type("MutateOperation")
    operation.bidding_strategy_operation.remove = resource
    _mutate(client, cid, [operation])
    return {"removed": resource}


def apply_assign_bid_strategy(client: object, cid: str, changes: dict) -> dict:
    pins = changes.get("campaign_pins") or []
    if not pins:
        raise ValueError("The plan names no campaigns; draft the change again.")
    _check_campaigns(client, cid, pins, what="bid strategy")
    resource = f"customers/{cid}/biddingStrategies/{changes['strategy_id']}"
    _mutate(client, cid, [
        _campaign_update(client, cid, pin["id"], "bidding_strategy", resource) for pin in pins])
    return {"resource_name": resource, "campaigns_moved": len(pins)}
