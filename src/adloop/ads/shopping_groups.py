"""Product groups of a Standard Shopping ad group: read, draft → preview → apply.

A Shopping ad group's product groups are a tree of listing group criteria
(``ad_group_criterion.listing_group``): SUBDIVISION nodes split the products
by one dimension, UNIT nodes carry a max CPC bid or exclude their products.
Every subdivision needs an "everything else" child (the dimension without a
value), so the tree always covers every product.

AdLoop edits the shapes most accounts use, and leaves deeper trees to the
Google Ads interface:

- one group for all products (a root UNIT, or the root subdivision with
  only its "everything else" child that ``draft_shopping_campaign`` creates);
- one split by one dimension: item id, brand, product type (level 1) or a
  custom label, each value its own group, plus "everything else".

The draft takes the complete wanted split. When the dimension stays, only
the groups that differ are touched (bids are updated in place, so their
history stays); another dimension rebuilds the tree in one request (the
root is removed, which removes its children, and the new tree created).

Bids only matter under Manual CPC: Maximize clicks and Target ROAS set the
bids themselves (Google still keeps a bid on each group). Raises are capped
by ``max_bid_increase_pct`` against the bid those products get now.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from adloop.ads.bids import _blocked, _enum_name, _is_number, _search

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

OPERATION = "update_shopping_product_groups"

# dimension -> (case_value field, index or level enum name)
DIMENSIONS = {
    "item_id": ("product_item_id", None),
    "brand": ("product_brand", None),
    "product_type": ("product_type", "LEVEL1"),
    **{f"custom_label_{i}": ("product_custom_attribute", f"INDEX{i}") for i in range(5)},
}
_MAX_GROUPS = 500
_MANUAL = {"MANUAL_CPC"}

_NODE_FIELDS = (
    "ad_group_criterion.criterion_id, ad_group_criterion.negative, ad_group_criterion.cpc_bid_micros, "
    "ad_group_criterion.listing_group.type, ad_group_criterion.listing_group.parent_ad_group_criterion, "
    "ad_group_criterion.listing_group.case_value.product_item_id.value, "
    "ad_group_criterion.listing_group.case_value.product_brand.value, "
    "ad_group_criterion.listing_group.case_value.product_type.level, "
    "ad_group_criterion.listing_group.case_value.product_type.value, "
    "ad_group_criterion.listing_group.case_value.product_custom_attribute.index, "
    "ad_group_criterion.listing_group.case_value.product_custom_attribute.value, "
    "ad_group_criterion.listing_group.case_value.product_condition.condition"
)


def _dimension_of(case_value: object) -> tuple[str | None, str]:
    """``(dimension key, value)`` of a node's case value; key None for the root.

    An unsupported dimension comes back as ``"other:<field>"``.
    """
    pb = getattr(case_value, "_pb", None)
    which = pb.WhichOneof("dimension") if pb is not None else None
    if not which:
        return None, ""
    info = getattr(case_value, which)
    if which == "product_custom_attribute":
        index = _enum_name(info.index)
        return (f"custom_label_{index[-1]}" if index.startswith("INDEX") else f"other:{which}"), info.value or ""
    if which == "product_type":
        level = _enum_name(info.level)
        return ("product_type" if level == "LEVEL1" else f"other:product_type_{level.lower()}"), info.value or ""
    if which == "product_item_id":
        return "item_id", info.value or ""
    if which == "product_brand":
        return "brand", info.value or ""
    if which == "product_condition":
        condition = _enum_name(info.condition)
        return "other:condition", "" if condition in ("", "UNSPECIFIED", "UNKNOWN") else condition
    return f"other:{which}", ""


def _state(client: object, cid: str, ad_group_id: str) -> dict | None:
    rows = _search(client, cid, (
        "SELECT ad_group.id, ad_group.name, ad_group.status, ad_group.type, campaign.id, campaign.name, "
        "campaign.status, campaign.advertising_channel_type, campaign.bidding_strategy_type "
        f"FROM ad_group WHERE ad_group.id = {ad_group_id} LIMIT 1"
    ))
    if not rows:
        return None
    row = rows[0]
    nodes = []
    for r in _search(client, cid, (
        f"SELECT {_NODE_FIELDS} FROM ad_group_criterion WHERE ad_group.id = {ad_group_id} "
        "AND ad_group_criterion.type = 'LISTING_GROUP' AND ad_group_criterion.status != 'REMOVED'"
    )):
        c = r.ad_group_criterion
        lg = c.listing_group
        parent = str(lg.parent_ad_group_criterion or "")
        dimension, value = _dimension_of(lg.case_value)
        bid = int(c.cpc_bid_micros or 0)
        nodes.append({
            "criterion_id": str(c.criterion_id),
            "parent": parent.rsplit("~", 1)[-1] if parent else None,
            "type": _enum_name(lg.type_ if hasattr(lg, "type_") else lg.type),
            "dimension": dimension,
            "value": value,
            "excluded": bool(c.negative),
            "bid": bid / 1_000_000 if bid and not c.negative else None,
        })
    return {
        "ad_group_id": str(ad_group_id),
        "ad_group_name": row.ad_group.name,
        "ad_group_status": _enum_name(row.ad_group.status),
        "ad_group_type": _enum_name(row.ad_group.type_ if hasattr(row.ad_group, "type_") else row.ad_group.type),
        "campaign_id": str(row.campaign.id),
        "campaign_name": row.campaign.name,
        "campaign_status": _enum_name(row.campaign.status),
        "channel": _enum_name(row.campaign.advertising_channel_type),
        "bidding_strategy": _enum_name(row.campaign.bidding_strategy_type),
        "nodes": nodes,
    }


def read_tree(nodes: list[dict]) -> dict:
    """The tree in a supported shape: ``{"dimension", "groups", "others", "root"}``, or ``{"error"}``.

    ``groups`` are the valued units, ``others`` the "everything else" unit
    (the root itself when there is no split).
    """
    if not nodes:
        return {"error": "This ad group has no product groups: it is not a Shopping product ad group."}
    roots = [n for n in nodes if not n["parent"]]
    if len(roots) != 1:
        return {"error": "The product groups have an unexpected shape; edit them in Google Ads."}
    root = roots[0]
    if root["type"] == "UNIT":
        return {"dimension": None, "groups": [], "others": root, "root": root}
    children = [n for n in nodes if n["parent"] == root["criterion_id"]]
    if len(children) != len(nodes) - 1 or any(c["type"] != "UNIT" for c in children):
        return {"error": "The product groups are split on more than one level; edit them in Google Ads."}
    others = [c for c in children if not c["value"]]
    valued = [c for c in children if c["value"]]
    dimensions = {c["dimension"] for c in children}
    if len(others) != 1 or len(dimensions) != 1:
        return {"error": "The product groups mix dimensions or lack an 'everything else' group; edit them in Google Ads."}
    dimension = dimensions.pop()
    if not valued:
        # draft_shopping_campaign's "All products": a subdivision with only its
        # "everything else" child.
        return {"dimension": None, "groups": [], "others": others[0], "root": root}
    if dimension not in DIMENSIONS:
        return {"error": f"The product groups are split by {dimension.split(':', 1)[-1]}, which AdLoop does not "
                         "edit; edit them in Google Ads."}
    return {"dimension": dimension, "groups": valued, "others": others[0], "root": root}


def _client(config: AdLoopConfig):
    from adloop.ads.client import get_ads_client

    return get_ads_client(config)


def _metrics(client: object, cid: str, ad_group_id: str) -> dict[str, dict]:
    """Last 30 days per product group criterion; empty when the report is unavailable."""
    try:
        rows = _search(client, cid, (
            "SELECT ad_group_criterion.criterion_id, metrics.impressions, metrics.clicks, metrics.cost_micros, "
            "metrics.conversions, metrics.conversions_value FROM product_group_view "
            f"WHERE ad_group.id = {ad_group_id} AND segments.date DURING LAST_30_DAYS"
        ))
    except Exception:  # noqa: BLE001 - the figures are a bonus, the groups are the answer
        return {}
    out: dict[str, dict] = {}
    for r in rows:
        m = r.metrics
        out[str(r.ad_group_criterion.criterion_id)] = {
            "impressions": int(m.impressions or 0),
            "clicks": int(m.clicks or 0),
            "cost": round((m.cost_micros or 0) / 1_000_000, 2),
            "conversions": round(float(m.conversions or 0), 2),
            "conversion_value": round(float(m.conversions_value or 0), 2),
        }
    return out


def get_shopping_product_groups(
    config: AdLoopConfig, *, customer_id: str = "", ad_group_id: str = "", campaign_id: str = "",
) -> dict:
    """Read-only: the product groups of a Shopping ad group (or every ad group of a Shopping campaign)."""
    from adloop.ads.client import normalize_customer_id

    ad_group_id, campaign_id = str(ad_group_id or "").strip(), str(campaign_id or "").strip()
    if bool(ad_group_id) == bool(campaign_id):
        return {"error": "Pass exactly one of ad_group_id or campaign_id"}
    if not (ad_group_id or campaign_id).isdigit():
        return {"error": "ad_group_id and campaign_id are numeric"}
    client = _client(config)
    cid = normalize_customer_id(customer_id)
    if campaign_id:
        ids = [str(r.ad_group.id) for r in _search(client, cid, (
            "SELECT ad_group.id FROM ad_group WHERE campaign.id = "
            f"{campaign_id} AND ad_group.type = 'SHOPPING_PRODUCT_ADS' AND ad_group.status != 'REMOVED'"
        ))]
        if not ids:
            return {"error": f"Campaign {campaign_id} has no Shopping product ad groups"}
    else:
        ids = [ad_group_id]
    out = []
    for agid in ids:
        state = _state(client, cid, agid)
        if state is None:
            return {"error": f"Ad group {agid} was not found in this account"}
        tree = read_tree(state["nodes"])
        metrics = _metrics(client, cid, agid)
        entry = {
            "ad_group_id": agid,
            "ad_group_name": state["ad_group_name"],
            "campaign_id": state["campaign_id"],
            "campaign_name": state["campaign_name"],
            "bidding_strategy": state["bidding_strategy"],
            "bids_used": state["bidding_strategy"] in _MANUAL,
        }
        if "error" in tree:
            entry["editable"] = False
            entry["note"] = tree["error"]
            entry["groups"] = [
                {"criterion_id": n["criterion_id"], "parent": n["parent"], "type": n["type"],
                 "dimension": n["dimension"], "value": n["value"] or "(everything else)", "excluded": n["excluded"],
                 "max_cpc": n["bid"], "last_30_days": metrics.get(n["criterion_id"])}
                for n in state["nodes"]
            ]
        else:
            entry["editable"] = True
            entry["split_by"] = tree["dimension"]
            entry["groups"] = [
                {"value": n["value"], "excluded": n["excluded"], "max_cpc": n["bid"],
                 "criterion_id": n["criterion_id"], "last_30_days": metrics.get(n["criterion_id"])}
                for n in tree["groups"]
            ]
            others = tree["others"]
            entry["everything_else"] = {
                "excluded": others["excluded"], "max_cpc": others["bid"], "criterion_id": others["criterion_id"],
                "last_30_days": metrics.get(others["criterion_id"]),
            }
        out.append(entry)
    insights = []
    if any(not e["bids_used"] for e in out):
        insights.append("Under Maximize clicks or Target ROAS Google sets the bids itself: the product group bids are "
                        "not used, only exclusions are.")
    if any(not e["editable"] for e in out):
        insights.append("Some ad groups are split on more than one level or by a dimension AdLoop does not edit; "
                        "those are shown as they are and edited in Google Ads.")
    return {"ad_groups": out, "insights": insights}


def _key(value: str) -> str:
    return value.strip().lower()


def _normalize(groups: list | None, errors: list[str]) -> list[dict]:
    wanted: list[dict] = []
    seen: set[str] = set()
    for i, item in enumerate(groups or [], start=1):
        where = f"groups[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{where} must be an object with value and bid, or value and excluded: true")
            continue
        value = " ".join(str(item.get("value") or "").split())
        if not value:
            errors.append(f"{where}: value is required (the 'everything else' group is everything_else_bid)")
            continue
        excluded = bool(item.get("excluded"))
        bid = item.get("bid")
        if bid is not None and not (_is_number(bid) and bid > 0):
            errors.append(f"{where}: bid must be a positive amount in the account currency")
            continue
        if excluded and bid is not None:
            errors.append(f"{where}: an excluded group has no bid")
            continue
        if _key(value) in seen:
            errors.append(f"{where}: '{value}' is listed twice")
            continue
        seen.add(_key(value))
        wanted.append({"value": value, "excluded": excluded, "bid": float(bid) if bid is not None else None})
    if len(wanted) > _MAX_GROUPS:
        errors.append(f"At most {_MAX_GROUPS} groups per change")
    return wanted


def draft_shopping_product_groups(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    ad_group_id: str = "",
    dimension: str = "",
    groups: list | None = None,
    everything_else_bid: float | None = None,
    everything_else_excluded: bool = False,
) -> dict:
    """Draft the complete product group split of a Shopping ad group: returns a PREVIEW."""
    from adloop.ads.client import normalize_customer_id
    from adloop.safety.guards import SafetyViolation, check_bid_increase, store_draft
    from adloop.safety.preview import ChangePlan

    if blocked := _blocked(OPERATION, config):
        return blocked
    ad_group_id = str(ad_group_id or "").strip()
    dimension = str(dimension or "").strip().lower()
    errors: list[str] = [] if ad_group_id.isdigit() else [f"ad_group_id must be numeric, got '{ad_group_id}'"]
    if dimension and dimension not in DIMENSIONS:
        errors.append(f"dimension must be one of {', '.join(DIMENSIONS)}, or empty for one group of all products")
    wanted = _normalize(groups, errors)
    if wanted and not dimension:
        errors.append("groups need a dimension: what the values are (brand, item_id, product_type, custom_label_0-4)")
    if dimension and not wanted:
        errors.append("A split needs at least one group; leave dimension empty for one group of all products")
    if everything_else_bid is not None and not (_is_number(everything_else_bid) and everything_else_bid > 0):
        errors.append("everything_else_bid must be a positive amount in the account currency")
    if everything_else_excluded and everything_else_bid is not None:
        errors.append("An excluded 'everything else' group has no bid")
    if everything_else_excluded and not any(not g["excluded"] for g in wanted):
        errors.append("This would exclude every product, so the ad group could not serve. Pause it instead "
                      "(pause_entity).")
    if errors:
        return {"error": "Validation failed", "details": errors}

    client = _client(config)
    cid = normalize_customer_id(customer_id)
    state = _state(client, cid, ad_group_id)
    if state is None:
        return {"error": f"Ad group {ad_group_id} was not found in this account"}
    if state["channel"] != "SHOPPING" or state["ad_group_type"] != "SHOPPING_PRODUCT_ADS":
        return {"error": f"Ad group {ad_group_id} is not a Standard Shopping product ad group. Performance Max "
                         "products are filtered per asset group (draft_pmax_product_exclusions)."}
    if "REMOVED" in (state["ad_group_status"], state["campaign_status"]):
        return {"error": f"Ad group {ad_group_id} or its campaign is removed"}
    tree = read_tree(state["nodes"])
    if "error" in tree:
        return tree
    manual = state["bidding_strategy"] in _MANUAL

    current_by_value = {_key(n["value"]): n for n in tree["groups"]}
    same_dimension = bool(dimension) and dimension == tree["dimension"]
    others_now = tree["others"]

    def bid_now(value: str | None) -> float | None:
        """The bid the products of ``value`` get today (None when excluded)."""
        if value is not None and same_dimension and _key(value) in current_by_value:
            return current_by_value[_key(value)]["bid"]
        return others_now["bid"]

    rows: list[dict] = []
    warnings: list[str] = []

    def settle(label: str, value: str | None, excluded: bool, bid: float | None) -> float | None:
        before = bid_now(value)
        if excluded:
            return None
        if bid is None:
            if before is None:
                errors.append(f"{label}: these products are excluded now; give a bid to advertise them")
                return None
            return before
        if not manual and bid != before:
            errors.append(f"{label}: {state['bidding_strategy']} sets the bids itself, so a product group bid would do "
                          "nothing. Leave the bid out (exclusions still work).")
            return None
        if before:
            try:
                check_bid_increase(before, bid, config.safety)
            except SafetyViolation as exc:
                errors.append(f"{label}: {exc} (from {before:g} to {bid:g})")
                return None
        return bid

    planned = []
    for g in wanted:
        bid = settle(g["value"], g["value"], g["excluded"], g["bid"])
        planned.append({"value": g["value"], "excluded": g["excluded"], "bid": bid})
    others_bid = settle("everything else", None, everything_else_excluded, everything_else_bid)
    if errors:
        return {"error": "Validation failed", "details": errors}

    def describe(excluded: bool, bid: float | None) -> str:
        return "excluded" if excluded else f"{bid:g}"

    removes: list[str] = []
    updates: list[dict] = []
    creates: list[dict] = []
    if same_dimension:
        mode = "update"
        kept = set()
        for g in planned:
            now = current_by_value.get(_key(g["value"]))
            if now is None:
                creates.append(g)
                rows.append({"group": g["value"], "now": f"in everything else ({describe(others_now['excluded'], others_now['bid'])})",
                             "after": describe(g["excluded"], g["bid"])})
                continue
            kept.add(_key(g["value"]))
            if now["excluded"] != g["excluded"]:
                removes.append(now["criterion_id"])
                creates.append({**g, "value": now["value"]})
            elif not g["excluded"] and g["bid"] != now["bid"]:
                updates.append({"criterion_id": now["criterion_id"], "bid": g["bid"]})
            else:
                continue
            rows.append({"group": now["value"], "now": describe(now["excluded"], now["bid"]),
                         "after": describe(g["excluded"], g["bid"])})
        for key, now in current_by_value.items():
            if key not in kept:
                removes.append(now["criterion_id"])
                rows.append({"group": now["value"], "now": describe(now["excluded"], now["bid"]),
                             "after": "back in everything else"})
        others_change = (others_now["excluded"] != everything_else_excluded
                         or (not everything_else_excluded and others_bid != others_now["bid"]))
        if others_now["excluded"] != everything_else_excluded:
            removes.append(others_now["criterion_id"])
            creates.append({"value": None, "excluded": everything_else_excluded, "bid": others_bid})
        elif others_change:
            updates.append({"criterion_id": others_now["criterion_id"], "bid": others_bid})
        if others_change:
            rows.append({"group": "everything else", "now": describe(others_now["excluded"], others_now["bid"]),
                         "after": describe(everything_else_excluded, others_bid)})
    elif not dimension and tree["dimension"] is None:
        # One group for all products, before and after: only its bid can change.
        mode = "update"
        if everything_else_excluded:
            errors.append("Excluding every product stops the ad group; pause it instead (pause_entity).")
        elif others_bid != others_now["bid"]:
            updates.append({"criterion_id": others_now["criterion_id"], "bid": others_bid})
            rows.append({"group": "all products", "now": describe(False, others_now["bid"]),
                         "after": describe(False, others_bid)})
    else:
        mode = "rebuild"
        removes.append(tree["root"]["criterion_id"])
        creates = planned + [{"value": None, "excluded": everything_else_excluded, "bid": others_bid}]
        before = (f"split by {tree['dimension']}: " + ", ".join(
            f"{n['value']} {describe(n['excluded'], n['bid'])}" for n in tree["groups"])
            + f"; everything else {describe(others_now['excluded'], others_now['bid'])}"
            if tree["dimension"] else f"all products {describe(others_now['excluded'], others_now['bid'])}")
        rows.append({"group": "(whole tree)", "now": before, "after": (
            f"split by {dimension}" if dimension else "one group for all products")})
        for g in planned:
            rows.append({"group": g["value"], "now": f"{describe(False, bid_now(g['value']))}" if bid_now(g["value"])
                         else "excluded", "after": describe(g["excluded"], g["bid"])})
        rows.append({"group": "everything else", "now": describe(others_now["excluded"], others_now["bid"]),
                     "after": describe(everything_else_excluded, others_bid)})
        warnings.append("The product groups are rebuilt in one request: the current groups are removed and the new "
                        "ones created. The old groups keep their history in reports; the new ones start without.")
    if errors:
        return {"error": "Validation failed", "details": errors}
    if not rows:
        return {"status": "NO_CHANGE", "message": "The product groups are already like this."}

    if not manual:
        warnings.append(f"{state['bidding_strategy']} sets the bids itself: only the exclusions change what serves.")
    if dimension == "item_id":
        warnings.append("Item ids must match the feed's id attribute as in Merchant Center.")
    elif dimension:
        warnings.append(f"Values must match the feed's {dimension} as in Merchant Center; a value no product has "
                        "matches nothing.")
    if state["campaign_status"] != "ENABLED" or state["ad_group_status"] != "ENABLED":
        warnings.append("The ad group or its campaign is not enabled; the product groups apply once both are.")

    expected = {n["criterion_id"]: [n["type"], n["dimension"], n["value"], n["excluded"], n["bid"]]
                for n in state["nodes"]}
    plan = ChangePlan(
        operation=OPERATION,
        entity_type="ad_group",
        entity_id=ad_group_id,
        customer_id=customer_id,
        changes={
            "ad_group_id": ad_group_id,
            "ad_group_name": state["ad_group_name"],
            "campaign_name": state["campaign_name"],
            "bidding_strategy": state["bidding_strategy"],
            "split_by": dimension or "nothing (one group for all products)",
            "mode": mode,
            "product_groups": rows,
        },
        apply_only_payload={
            "dimension": dimension, "removes": removes, "updates": updates, "creates": creates,
            "parent": tree["root"]["criterion_id"] if mode == "update" and dimension else None,
            "expected": expected,
        },
    )
    return store_draft(plan, warnings=warnings or None)


def _same_tree(state: dict, expected: dict) -> list[str]:
    now = {n["criterion_id"]: [n["type"], n["dimension"], n["value"], n["excluded"], n["bid"]] for n in state["nodes"]}
    if set(now) != set(expected):
        return ["the set of product groups"]
    return [f"group {cid}" for cid, values in expected.items() if list(now[cid]) != list(values)]


def apply_shopping_product_groups(client: object, cid: str, changes: dict) -> dict:
    """Write the planned product groups after re-reading the tree; refuses when it moved since the preview."""
    from google.protobuf import field_mask_pb2

    from adloop.ads.currency import to_micros

    ad_group_id = str(changes.get("ad_group_id") or "")
    state = _state(client, cid, ad_group_id) if ad_group_id.isdigit() else None
    if state is None:
        raise ValueError(f"Ad group {ad_group_id} was not found; nothing was changed.")
    moved = _same_tree(state, changes.get("expected") or {})
    if moved:
        raise ValueError("These changed in Google Ads after the preview: " + ", ".join(moved)
                         + ". Nothing was changed; draft again.")

    ad_group_path = f"customers/{cid}/adGroups/{ad_group_id}"

    def path(criterion_id: str) -> str:
        return f"customers/{cid}/adGroupCriteria/{ad_group_id}~{criterion_id}"

    operations = []
    for criterion_id in changes.get("removes") or []:
        op = client.get_type("AdGroupCriterionOperation")
        op.remove = path(criterion_id)
        operations.append(op)

    temp = -1
    dimension = changes.get("dimension") or ""
    parent = path(changes["parent"]) if changes.get("parent") else None
    creates = changes.get("creates") or []
    if creates and parent is None:
        # A new tree: one root UNIT for all products, or a subdivision with its units.
        op = client.get_type("AdGroupCriterionOperation")
        root = op.create
        root.resource_name = path(str(temp))
        temp -= 1
        root.ad_group = ad_group_path
        root.status = client.enums.AdGroupCriterionStatusEnum.ENABLED
        if dimension:
            root.listing_group.type_ = client.enums.ListingGroupTypeEnum.SUBDIVISION
            parent = root.resource_name
        else:
            only = creates[0]
            root.listing_group.type_ = client.enums.ListingGroupTypeEnum.UNIT
            root.cpc_bid_micros = to_micros(only["bid"])
            creates = []
        operations.append(op)
    for unit in creates:
        op = client.get_type("AdGroupCriterionOperation")
        node = op.create
        node.resource_name = path(str(temp))
        temp -= 1
        node.ad_group = ad_group_path
        node.status = client.enums.AdGroupCriterionStatusEnum.ENABLED
        node.listing_group.type_ = client.enums.ListingGroupTypeEnum.UNIT
        node.listing_group.parent_ad_group_criterion = parent
        field, qualifier = DIMENSIONS[dimension]
        dim = getattr(node.listing_group.case_value, field)
        dim._pb.SetInParent()  # an empty dimension is the "everything else" group
        if qualifier and qualifier.startswith("INDEX"):
            dim.index = getattr(client.enums.ProductCustomAttributeIndexEnum, qualifier)
        elif qualifier:
            dim.level = getattr(client.enums.ProductTypeLevelEnum, qualifier)
        if unit.get("value") is not None:
            dim.value = unit["value"]
        if unit["excluded"]:
            node.negative = True
        else:
            node.cpc_bid_micros = to_micros(unit["bid"])
        operations.append(op)
    for update in changes.get("updates") or []:
        op = client.get_type("AdGroupCriterionOperation")
        op.update.resource_name = path(update["criterion_id"])
        op.update.cpc_bid_micros = to_micros(update["bid"])
        op.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=["cpc_bid_micros"]))
        operations.append(op)

    response = client.get_service("AdGroupCriterionService").mutate_ad_group_criteria(
        customer_id=cid, operations=operations)
    return {
        "ad_group_id": ad_group_id,
        "split_by": dimension or None,
        "removed": len(changes.get("removes") or []),
        "created": len([o for o in operations if "create" in str(o._pb.WhichOneof("operation"))]),
        "bids_updated": len(changes.get("updates") or []),
        "results": len(getattr(response, "results", []) or []),
    }
