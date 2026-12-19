"""Google Ads conversion value rules: read, create, change, pause and remove.

A value rule makes a conversion worth more or less when a condition holds:
a location, a device or an audience ("a sale from Austria is worth 1.3x",
"add 20 to every lead from a returning customer"). Value-based bidding
(target ROAS, Maximize conversion value, Performance Max) then bids for the
adjusted value, and the conversion value columns report it.

A rule only acts inside a rule set. A set belongs to the whole account
(CUSTOMER) or to one campaign (CAMPAIGN); a campaign with a set of its own
uses only that set, every other campaign the account's. Within a set the
rules are checked in order and the first one whose conditions match wins.
A set allows at most two condition types (its ``dimensions``), and every
rule in it uses only those.

AdLoop keeps the set behind the scenes: creating a rule adds it to the
set for its scope, or creates that set; removing the last rule of a set
removes the set too. Each change is one GoogleAdsService.Mutate, so the
rule and its set change together or not at all, and a dry run has Google
check the whole request.

https://developers.google.com/google-ads/api/docs/conversions/conversion-value-rules
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from adloop.ads.bids import _blocked

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

OPERATIONS = {
    "create": "create_conversion_value_rule",
    "update": "update_conversion_value_rule",
    "remove": "remove_conversion_value_rule",
}
DEVICES = ("MOBILE", "DESKTOP", "TABLET")
LOCATION_MATCH = ("ANY", "LOCATION_OF_PRESENCE")
VALUE_BIDDING = ("TARGET_ROAS", "MAXIMIZE_CONVERSION_VALUE")
MULTIPLY_MIN, MULTIPLY_MAX = 0.5, 10.0
BIG_FACTOR = 2.0

_RULE_FIELDS = (
    "conversion_value_rule.id, conversion_value_rule.resource_name, conversion_value_rule.status, "
    "conversion_value_rule.action.operation, conversion_value_rule.action.value, "
    "conversion_value_rule.device_condition.device_types, "
    "conversion_value_rule.geo_location_condition.geo_target_constants, "
    "conversion_value_rule.geo_location_condition.geo_match_type, "
    "conversion_value_rule.geo_location_condition.excluded_geo_target_constants, "
    "conversion_value_rule.geo_location_condition.excluded_geo_match_type, "
    "conversion_value_rule.audience_condition.user_lists, conversion_value_rule.audience_condition.user_interests"
)
_SET_FIELDS = (
    "conversion_value_rule_set.id, conversion_value_rule_set.resource_name, conversion_value_rule_set.status, "
    "conversion_value_rule_set.attachment_type, conversion_value_rule_set.campaign, "
    "conversion_value_rule_set.dimensions, conversion_value_rule_set.conversion_value_rules, "
    "conversion_value_rule_set.conversion_action_categories"
)


def _query(config: AdLoopConfig, customer_id: str, query: str) -> list[dict]:
    from adloop.ads.gaql import execute_query

    return execute_query(config, customer_id, query)


def _tail(name: object) -> str:
    return str(name or "").rsplit("/", 1)[-1]


def _list(value: object) -> list[str]:
    return [str(v) for v in (value or [])]


def _rule(row: dict) -> dict:
    operation = str(row.get("conversion_value_rule.action.operation") or "")
    value = float(row.get("conversion_value_rule.action.value") or 0)
    conditions: dict = {}
    if devices := _list(row.get("conversion_value_rule.device_condition.device_types")):
        conditions["devices"] = devices
    if places := [_tail(g) for g in row.get("conversion_value_rule.geo_location_condition.geo_target_constants") or []]:
        conditions["location_ids"] = places
        conditions["location_match"] = str(row.get("conversion_value_rule.geo_location_condition.geo_match_type") or "")
    if excluded := [_tail(g) for g in
                    row.get("conversion_value_rule.geo_location_condition.excluded_geo_target_constants") or []]:
        conditions["excluded_location_ids"] = excluded
    if lists := [_tail(u) for u in row.get("conversion_value_rule.audience_condition.user_lists") or []]:
        conditions["audience_ids"] = lists
    if interests := [_tail(u) for u in row.get("conversion_value_rule.audience_condition.user_interests") or []]:
        conditions["interest_ids"] = interests
    return {
        "rule_id": str(row.get("conversion_value_rule.id") or ""),
        "resource_name": str(row.get("conversion_value_rule.resource_name") or ""),
        "status": str(row.get("conversion_value_rule.status") or ""),
        "operation": operation,
        "value": value,
        "conditions": conditions,
    }


def _dimensions(conditions: dict) -> list[str]:
    out = []
    if conditions.get("location_ids") or conditions.get("excluded_location_ids"):
        out.append("GEO_LOCATION")
    if conditions.get("devices"):
        out.append("DEVICE")
    if conditions.get("audience_ids") or conditions.get("interest_ids"):
        out.append("AUDIENCE")
    return out


def _action_text(operation: str, value: float, currency: str = "") -> str:
    if operation == "MULTIPLY":
        return f"value x{value:g}"
    if operation == "ADD":
        return f"value +{value:g}{(' ' + currency) if currency else ''}"
    if operation == "SET":
        return f"value set to {value:g}{(' ' + currency) if currency else ''}"
    return operation or "unknown"


def _state(config: AdLoopConfig, customer_id: str) -> dict:
    rules = {r["resource_name"]: r for r in map(_rule, _query(config, customer_id, (
        f"SELECT {_RULE_FIELDS} FROM conversion_value_rule WHERE conversion_value_rule.status != 'REMOVED'")))}
    sets = []
    for row in _query(config, customer_id, (
            f"SELECT {_SET_FIELDS} FROM conversion_value_rule_set "
            "WHERE conversion_value_rule_set.status != 'REMOVED'")):
        sets.append({
            "set_id": str(row.get("conversion_value_rule_set.id") or ""),
            "resource_name": str(row.get("conversion_value_rule_set.resource_name") or ""),
            "status": str(row.get("conversion_value_rule_set.status") or ""),
            "scope": "account" if str(row.get("conversion_value_rule_set.attachment_type")) == "CUSTOMER"
            else "campaign",
            "campaign_id": _tail(row.get("conversion_value_rule_set.campaign")) or None,
            "dimensions": _list(row.get("conversion_value_rule_set.dimensions")),
            "rules": _list(row.get("conversion_value_rule_set.conversion_value_rules")),
            "categories": _list(row.get("conversion_value_rule_set.conversion_action_categories")),
        })
    return {"rules": rules, "sets": sets}


def _currency(config: AdLoopConfig, customer_id: str) -> str:
    rows = _query(config, customer_id, "SELECT customer.currency_code FROM customer")
    return str(rows[0].get("customer.currency_code") or "") if rows else ""


def _value_campaigns(config: AdLoopConfig, customer_id: str) -> list[dict]:
    rows = _query(config, customer_id, (
        "SELECT campaign.id, campaign.name, campaign.bidding_strategy_type, campaign.advertising_channel_type "
        "FROM campaign WHERE campaign.status = 'ENABLED'"))
    return [{"campaign_id": str(r.get("campaign.id")), "name": r.get("campaign.name") or "",
             "bidding": str(r.get("campaign.bidding_strategy_type") or ""),
             "value_based": str(r.get("campaign.bidding_strategy_type") or "") in VALUE_BIDDING
             or str(r.get("campaign.advertising_channel_type") or "") == "PERFORMANCE_MAX"}
            for r in rows]


def _names(config: AdLoopConfig, customer_id: str, rules: list[dict]) -> dict[str, str]:
    """Location and audience names for the ids the rules use."""
    names: dict[str, str] = {}
    geo = sorted({g for r in rules for g in r["conditions"].get("location_ids", [])
                  + r["conditions"].get("excluded_location_ids", [])})
    if geo:
        for row in _query(config, customer_id, (
                "SELECT geo_target_constant.id, geo_target_constant.canonical_name FROM geo_target_constant "
                f"WHERE geo_target_constant.id IN ({', '.join(geo)})")):
            names[f"geo:{row.get('geo_target_constant.id')}"] = str(row.get("geo_target_constant.canonical_name"))
    lists = sorted({u for r in rules for u in r["conditions"].get("audience_ids", [])})
    if lists:
        for row in _query(config, customer_id, (
                f"SELECT user_list.id, user_list.name FROM user_list WHERE user_list.id IN ({', '.join(lists)})")):
            names[f"list:{row.get('user_list.id')}"] = str(row.get("user_list.name"))
    return names


def _describe(rule: dict, names: dict[str, str], currency: str = "") -> str:
    c = rule["conditions"]
    parts = []
    if c.get("location_ids"):
        places = ", ".join(names.get(f"geo:{g}", g) for g in c["location_ids"])
        parts.append(f"location {places}" + (" (people in it)" if c.get("location_match") == "LOCATION_OF_PRESENCE"
                                             else ""))
    if c.get("excluded_location_ids"):
        parts.append("not " + ", ".join(names.get(f"geo:{g}", g) for g in c["excluded_location_ids"]))
    if c.get("devices"):
        parts.append("device " + "/".join(d.lower() for d in c["devices"]))
    if c.get("audience_ids"):
        parts.append("audience " + ", ".join(names.get(f"list:{u}", u) for u in c["audience_ids"]))
    if c.get("interest_ids"):
        parts.append(f"{len(c['interest_ids'])} interest segment(s)")
    when = " and ".join(parts) or "any conversion not matched by another rule"
    return f"{when}: {_action_text(rule['operation'], rule['value'], currency)}"


def get_conversion_value_rules(config: AdLoopConfig, *, customer_id: str = "") -> dict:
    """Read-only: the account's value rules, the sets they act in, and which campaigns they reach."""
    state = _state(config, customer_id)
    rules = list(state["rules"].values())
    names = _names(config, customer_id, rules)
    currency = _currency(config, customer_id) if rules else ""
    campaigns = _value_campaigns(config, customer_id)
    by_id = {c["campaign_id"]: c for c in campaigns}
    in_sets: set[str] = set()
    sets = []
    for s in state["sets"]:
        ordered = [state["rules"][r] for r in s["rules"] if r in state["rules"]]
        in_sets.update(s["rules"])
        sets.append({
            "set_id": s["set_id"],
            "scope": s["scope"],
            "campaign": (by_id.get(s["campaign_id"] or "") or {}).get("name") or s["campaign_id"],
            "campaign_id": s["campaign_id"],
            "status": s["status"],
            "condition_types": s["dimensions"],
            "conversion_categories": s["categories"] or "all",
            "rules_in_order": [{"rule_id": r["rule_id"], "status": r["status"], "rule": _describe(r, names, currency)}
                               for r in ordered],
        })
    loose = [r for r in rules if r["resource_name"] not in in_sets]
    insights = []
    if not rules:
        insights.append("No value rules: every conversion counts with the value its conversion action reports.")
    if loose:
        insights.append(f"{len(loose)} rule(s) belong to no set and change nothing.")
    own = {s["campaign_id"] for s in state["sets"] if s["scope"] == "campaign"}
    if own and any(s["scope"] == "account" for s in state["sets"]):
        insights.append("Campaigns with a set of their own ignore the account's rules: "
                        + ", ".join((by_id.get(c) or {}).get("name") or c for c in sorted(own)) + ".")
    if rules and not any(c["value_based"] for c in campaigns):
        insights.append("No enabled campaign bids on conversion value (target ROAS, Maximize conversion value, "
                        "Performance Max), so the rules only change the reported conversion values.")
    if any(len(s["rules"]) > 1 for s in state["sets"]):
        insights.append("Within a set the first rule whose conditions match wins; the order is rules_in_order.")
    return {
        "currency": currency or None,
        "sets": sets,
        "rules_without_set": [{"rule_id": r["rule_id"], "rule": _describe(r, names, currency)} for r in loose],
        "value_bidding_campaigns": [c["name"] for c in campaigns if c["value_based"]],
        "insights": insights,
    }


def draft_conversion_value_rule(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    action: str = "create",
    rule_id: str = "",
    scope: str = "",
    campaign_id: str = "",
    devices: list[str] | None = None,
    location_ids: list[str] | None = None,
    excluded_location_ids: list[str] | None = None,
    location_match: str = "ANY",
    audience_ids: list[str] | None = None,
    multiply_by: float | None = None,
    add_value: float | None = None,
) -> dict:
    """Draft creating, changing, pausing, enabling or removing a conversion value rule: returns a PREVIEW."""
    from adloop.safety.guards import store_draft
    from adloop.safety.preview import ChangePlan

    action = str(action or "create").strip().lower()
    if action not in ("create", "update", "pause", "enable", "remove"):
        return {"error": "action must be create, update, pause, enable or remove"}
    operation = OPERATIONS["update" if action in ("pause", "enable") else action]
    if blocked := _blocked(operation, config):
        return blocked

    errors: list[str] = []
    devices = [str(d).strip().upper() for d in devices or [] if str(d).strip()]
    location_ids = [str(g).strip() for g in location_ids or [] if str(g).strip()]
    excluded_location_ids = [str(g).strip() for g in excluded_location_ids or [] if str(g).strip()]
    audience_ids = [str(u).strip() for u in audience_ids or [] if str(u).strip()]
    location_match = str(location_match or "ANY").strip().upper()
    if bad := [d for d in devices if d not in DEVICES]:
        errors.append(f"devices: {', '.join(bad)} unknown; use {', '.join(DEVICES)}")
    if bad := [g for g in location_ids + excluded_location_ids + audience_ids if not g.isdigit()]:
        errors.append(f"ids must be numeric: {', '.join(bad)}")
    if location_match not in LOCATION_MATCH:
        errors.append(f"location_match must be {' or '.join(LOCATION_MATCH)}")
    if multiply_by is not None and add_value is not None:
        errors.append("Pass either multiply_by or add_value, not both")
    if multiply_by is not None and not MULTIPLY_MIN <= float(multiply_by) <= MULTIPLY_MAX:
        errors.append(f"multiply_by must be between {MULTIPLY_MIN:g} and {MULTIPLY_MAX:g} (Google's range)")
    if add_value is not None and float(add_value) <= 0:
        errors.append("add_value must be above 0")
    conditions = {k: v for k, v in (("devices", devices), ("location_ids", location_ids),
                                     ("excluded_location_ids", excluded_location_ids),
                                     ("audience_ids", audience_ids)) if v}
    if location_ids or excluded_location_ids:
        conditions["location_match"] = location_match
    if action == "create":
        scope = str(scope or "").strip().lower()
        campaign_id = str(campaign_id or "").strip()
        if (scope == "account") == bool(campaign_id):
            errors.append("Name the scope: scope=\"account\" for the whole account, or campaign_id for one campaign")
        if campaign_id and not campaign_id.isdigit():
            errors.append("campaign_id must be numeric")
        if not conditions:
            errors.append("Name a condition: devices, location_ids (or excluded_location_ids) or audience_ids")
        if len(_dimensions(conditions)) > 2:
            errors.append("A rule takes at most two kinds of condition (Google's limit)")
        if multiply_by is None and add_value is None:
            errors.append("Name the change: multiply_by (0.5 to 10) or add_value")
    else:
        rule_id = str(rule_id or "").strip()
        if not rule_id.isdigit():
            errors.append("rule_id is required (get_conversion_value_rules lists them)")
        if conditions:
            errors.append("Conditions cannot be changed; remove the rule and create a new one")
        if action == "update" and multiply_by is None and add_value is None:
            errors.append("Nothing to change: pass multiply_by or add_value (or use action pause / enable)")
        if action in ("pause", "enable", "remove") and (multiply_by is not None or add_value is not None):
            errors.append(f"{action} takes no new value")
    if errors:
        return {"error": "Validation failed", "details": errors}

    state = _state(config, customer_id)
    currency = _currency(config, customer_id)
    campaigns = _value_campaigns(config, customer_id)
    warnings: list[str] = []
    double = False

    if action == "create":
        rule = {"rule_id": "", "status": "ENABLED", "operation": "MULTIPLY" if multiply_by is not None else "ADD",
                "value": float(multiply_by if multiply_by is not None else add_value), "conditions": conditions}
        dims = _dimensions(conditions)
        attachment = "CUSTOMER" if scope == "account" else "CAMPAIGN"
        if campaign_id:
            rows = _query(config, customer_id, (
                "SELECT campaign.id, campaign.name, campaign.status FROM campaign "
                f"WHERE campaign.id = {campaign_id}"))
            if not rows or str(rows[0].get("campaign.status")) == "REMOVED":
                return {"error": f"Campaign {campaign_id} was not found in this account"}
        target = next((s for s in state["sets"] if (s["scope"] == "account" if attachment == "CUSTOMER"
                                                    else s["campaign_id"] == campaign_id)), None)
        if target is not None:
            if target["categories"]:
                return {"error": "Validation failed", "details": [
                    "The existing rule set for this scope only applies to store visits or store sales; change it "
                    "in the Google Ads interface."]}
            missing = [d for d in dims if d not in target["dimensions"]]
            if missing:
                return {"error": "Validation failed", "details": [
                    f"The rules for this scope use {' and '.join(target['dimensions'])}; Google keeps every rule "
                    f"of a set to those condition types, so a rule with {' and '.join(missing)} does not fit. "
                    "Use the same condition types, or remove the existing rules first."]}
        for kind, ids, label in (("geo", location_ids + excluded_location_ids, "location"),
                                 ("list", audience_ids, "audience")):
            if ids:
                names = _names(config, customer_id, [{"conditions": {
                    "location_ids": ids if kind == "geo" else [], "audience_ids": ids if kind == "list" else []}}])
                if unknown := [i for i in ids if f"{kind}:{i}" not in names]:
                    return {"error": f"Unknown {label} id(s): {', '.join(unknown)}"}
        names = _names(config, customer_id, [rule])
        in_scope = [c for c in campaigns if c["value_based"] and (scope == "account" or c["campaign_id"] == campaign_id)]
        if scope == "account":
            double = True
            overridden = [s["campaign_id"] for s in state["sets"] if s["scope"] == "campaign"]
            warnings.append("Applies to every campaign of the account"
                            + (" except those with value rules of their own." if overridden else ".")
                            + " Value-based bidding there starts bidding for the adjusted values.")
        if not in_scope:
            warnings.append("No enabled campaign in this scope bids on conversion value, so the rule only changes "
                            "the reported conversion values for now.")
        else:
            warnings.append("Bids change for: " + ", ".join(c["name"] for c in in_scope[:10])
                            + (" and more." if len(in_scope) > 10 else "."))
        if rule["operation"] == "MULTIPLY" and (rule["value"] >= BIG_FACTOR or rule["value"] <= 1 / BIG_FACTOR):
            double = True
            warnings.append(f"x{rule['value']:g} is a big change: base it on what these conversions are really "
                            "worth (revenue or close rate by segment), not on a guess.")
        if target is not None and target["rules"]:
            warnings.append("Rules are checked in order and the first match wins; the new rule comes after the "
                            f"{len(target['rules'])} rule(s) already in this set.")
        warnings.append("Conversion values change from now on; past conversions keep their values.")
        changes = {
            "action": "create",
            "scope": "account" if scope == "account" else f"campaign {rows[0].get('campaign.name') or campaign_id}",
            "rule": _describe(rule, names, currency),
            "rule_set": "existing" if target else "new",
        }
        payload = {
            "rule": rule, "attachment": attachment, "campaign_id": campaign_id or None,
            "set": target["resource_name"] if target else None, "dimensions": target["dimensions"] if target else dims,
            "expected_set_rules": target["rules"] if target else None,
        }
        entity_id = ""
    else:
        found = next((r for r in state["rules"].values() if r["rule_id"] == rule_id), None)
        if found is None:
            return {"error": f"Value rule {rule_id} was not found in this account"}
        owner = next((s for s in state["sets"] if found["resource_name"] in s["rules"]), None)
        names = _names(config, customer_id, [found])
        new = dict(found)
        if action == "update":
            new["operation"] = "MULTIPLY" if multiply_by is not None else "ADD"
            new["value"] = float(multiply_by if multiply_by is not None else add_value)
            if new["operation"] == "MULTIPLY" and (new["value"] >= BIG_FACTOR or new["value"] <= 1 / BIG_FACTOR):
                double = True
            if (new["operation"], new["value"]) == (found["operation"], found["value"]):
                return {"error": "Validation failed", "details": ["The rule already has this value."]}
        elif action in ("pause", "enable"):
            want = "PAUSED" if action == "pause" else "ENABLED"
            if found["status"] == want:
                return {"error": "Validation failed", "details": [f"The rule is already {want.lower()}."]}
            new["status"] = want
        else:
            double = True
            warnings.append("Removing cannot be undone; pause the rule to stop it for a while instead.")
            if owner and len(owner["rules"]) == 1:
                warnings.append("It is the last rule of its set, so the set is removed with it.")
        if owner is None:
            warnings.append("The rule belongs to no set and has no effect today.")
        elif owner["scope"] == "account":
            warnings.append("The rule acts on every campaign without value rules of its own.")
        warnings.append("Conversion values change from now on; past conversions keep their values.")
        changes = {
            "action": action,
            "rule_id": rule_id,
            "rule_now": _describe(found, names, currency) + ("" if found["status"] == "ENABLED"
                                                             else f" ({found['status'].lower()})"),
            **({"rule_after": _describe(new, names, currency)} if action == "update" else {}),
        }
        payload = {
            "rule_resource": found["resource_name"], "expected": {k: found[k] for k in ("status", "operation", "value")},
            "new": {k: new[k] for k in ("status", "operation", "value")},
            "set": owner["resource_name"] if owner else None,
            "expected_set_rules": owner["rules"] if owner else None,
        }
        entity_id = rule_id

    plan = ChangePlan(
        operation=operation,
        entity_type="conversion_value_rule",
        entity_id=entity_id,
        customer_id=customer_id,
        changes=changes,
        apply_only_payload={"value_rule": {"action": action, **payload}},
        requires_double_confirm=double,
    )
    return store_draft(plan, warnings=warnings)


def _read_rule(client: object, cid: str, resource: str) -> dict | None:
    from adloop.ads.bids import _enum_name

    rows = list(client.get_service("GoogleAdsService").search(customer_id=cid, query=(
        "SELECT conversion_value_rule.status, conversion_value_rule.action.operation, "
        "conversion_value_rule.action.value FROM conversion_value_rule "
        f"WHERE conversion_value_rule.resource_name = '{resource}'")))
    if not rows:
        return None
    r = rows[0].conversion_value_rule
    return {"status": _enum_name(r.status), "operation": _enum_name(r.action.operation), "value": float(r.action.value)}


def _read_set_rules(client: object, cid: str, resource: str) -> list[str] | None:
    rows = list(client.get_service("GoogleAdsService").search(customer_id=cid, query=(
        "SELECT conversion_value_rule_set.conversion_value_rules, conversion_value_rule_set.status "
        f"FROM conversion_value_rule_set WHERE conversion_value_rule_set.resource_name = '{resource}'")))
    if not rows:
        return None
    return [str(r) for r in rows[0].conversion_value_rule_set.conversion_value_rules]


def apply_conversion_value_rule(client: object, cid: str, changes: dict) -> dict:
    """One atomic GoogleAdsService.Mutate for the rule and its set."""
    from google.protobuf import field_mask_pb2

    p = changes["value_rule"]
    action = p["action"]
    if p.get("set") and _read_set_rules(client, cid, p["set"]) != p.get("expected_set_rules"):
        raise ValueError("The value rules of this scope changed after the preview; nothing was changed. "
                         "Draft again.")
    if action != "create":
        now = _read_rule(client, cid, p["rule_resource"])
        if now is None or now["status"] == "REMOVED":
            raise ValueError("The value rule no longer exists; nothing was changed.")
        if now != p["expected"]:
            raise ValueError("The value rule changed after the preview; nothing was changed. Draft again.")

    request = client.get_type("MutateGoogleAdsRequest")
    request.customer_id = cid
    enums = client.enums

    # proto-plus copies a message when it is appended, so every operation is
    # filled first and added to the request at the end, in order.
    built: list = []

    def operation():
        op = client.get_type("MutateOperation")
        built.append(op)
        return op

    if action == "create":
        rule = p["rule"]
        temp = f"customers/{cid}/conversionValueRules/-1"
        created = operation().conversion_value_rule_operation.create
        created.resource_name = temp
        created.action.operation = getattr(enums.ValueRuleOperationEnum, rule["operation"])
        created.action.value = float(rule["value"])
        c = rule["conditions"]
        if c.get("devices"):
            created.device_condition.device_types.extend(
                [getattr(enums.ValueRuleDeviceTypeEnum, d) for d in c["devices"]])
        if c.get("location_ids"):
            created.geo_location_condition.geo_target_constants.extend(
                [f"geoTargetConstants/{g}" for g in c["location_ids"]])
            created.geo_location_condition.geo_match_type = getattr(
                enums.ValueRuleGeoLocationMatchTypeEnum, c.get("location_match") or "ANY")
        if c.get("excluded_location_ids"):
            created.geo_location_condition.excluded_geo_target_constants.extend(
                [f"geoTargetConstants/{g}" for g in c["excluded_location_ids"]])
            created.geo_location_condition.excluded_geo_match_type = getattr(
                enums.ValueRuleGeoLocationMatchTypeEnum, c.get("location_match") or "ANY")
        if c.get("audience_ids"):
            created.audience_condition.user_lists.extend([f"customers/{cid}/userLists/{u}" for u in c["audience_ids"]])
        if p.get("set"):
            op = operation().conversion_value_rule_set_operation
            op.update.resource_name = p["set"]
            op.update.conversion_value_rules.extend([*p["expected_set_rules"], temp])
            op.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=["conversion_value_rules"]))
        else:
            new_set = operation().conversion_value_rule_set_operation.create
            new_set.attachment_type = getattr(enums.ValueRuleSetAttachmentTypeEnum, p["attachment"])
            if p.get("campaign_id"):
                new_set.campaign = client.get_service("CampaignService").campaign_path(cid, p["campaign_id"])
            new_set.dimensions.extend([getattr(enums.ValueRuleSetDimensionEnum, d) for d in p["dimensions"]])
            new_set.conversion_value_rules.append(temp)
    elif action == "remove":
        if p.get("set"):
            rest = [r for r in p["expected_set_rules"] if r != p["rule_resource"]]
            op = operation().conversion_value_rule_set_operation
            if rest:
                op.update.resource_name = p["set"]
                op.update.conversion_value_rules.extend(rest)
                op.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=["conversion_value_rules"]))
            else:
                op.remove = p["set"]
        operation().conversion_value_rule_operation.remove = p["rule_resource"]
    else:
        op = operation().conversion_value_rule_operation
        op.update.resource_name = p["rule_resource"]
        paths = []
        if p["new"]["status"] != p["expected"]["status"]:
            op.update.status = getattr(enums.ConversionValueRuleStatusEnum, p["new"]["status"])
            paths.append("status")
        if (p["new"]["operation"], p["new"]["value"]) != (p["expected"]["operation"], p["expected"]["value"]):
            op.update.action.operation = getattr(enums.ValueRuleOperationEnum, p["new"]["operation"])
            op.update.action.value = float(p["new"]["value"])
            paths += ["action.operation", "action.value"]
        op.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=paths))

    request.mutate_operations.extend(built)
    response = client.get_service("GoogleAdsService").mutate(request=request)
    if getattr(client, "is_validate_only", False):
        return {"validated": True}
    rule_id = None
    for r in response.mutate_operation_responses:
        name = str(r.conversion_value_rule_result.resource_name or "")
        if name:
            rule_id = name.rsplit("/", 1)[-1]
    return {
        "rule_id": rule_id,
        "action": action,
        "next_steps": "Conversion values change from now on. get_conversion_value_rules shows the rules in order; "
                      "watch ROAS over the next two weeks.",
    }
