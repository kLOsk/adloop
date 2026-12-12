"""Google Ads labels: read, create, change, remove, attach and detach.

A label is a name with a colour that an account puts on campaigns, ad groups,
ads and keywords to group them ("Brand", "Black Friday", "Client approved").
Labels do not change how anything serves; they filter and segment reports.

The v25 API (verified against the SDK and with read queries on a live account):

    label                      id, name, status (ENABLED | REMOVED),
                               text_label.background_color (#RRGGBB),
                               text_label.description
    campaign_label             customers/{cid}/campaignLabels/{campaign}~{label}
    ad_group_label             customers/{cid}/adGroupLabels/{ad_group}~{label}
    ad_group_ad_label          customers/{cid}/adGroupAdLabels/{ad_group}~{ad}~{label}
    ad_group_criterion_label   customers/{cid}/adGroupCriterionLabels/{ad_group}~{criterion}~{label}

Links are created and removed, never updated. One GoogleAdsService.mutate
carries the links of all four kinds, so a change applies as a whole or not at
all. Removing a label takes it off everything it is on.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

CREATE = "create_label"
UPDATE = "update_label"
REMOVE = "remove_label"
ATTACH = "attach_labels"
DETACH = "detach_labels"

MAX_NAME = 80
MAX_DESCRIPTION = 200
MAX_ENTITIES = 200

_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")
_PAIR = re.compile(r"^\d+~\d+$")

# kind -> (resource to query, fields that identify the entity, the label link's path part)
_KINDS = ("campaign", "ad_group", "ad", "keyword")
_LINK_QUERIES = {
    "campaign": "SELECT campaign.id, campaign.name, label.id FROM campaign_label",
    "ad_group": "SELECT ad_group.id, ad_group.name, campaign.name, label.id FROM ad_group_label",
    "ad": (
        "SELECT ad_group_ad.ad.id, ad_group.id, ad_group.name, campaign.name, label.id "
        "FROM ad_group_ad_label"
    ),
    "keyword": (
        "SELECT ad_group_criterion.criterion_id, ad_group_criterion.keyword.text, ad_group.id, "
        "ad_group.name, campaign.name, label.id FROM ad_group_criterion_label"
    ),
}
_LINK_PATHS = {
    "campaign": "campaignLabels",
    "ad_group": "adGroupLabels",
    "ad": "adGroupAdLabels",
    "keyword": "adGroupCriterionLabels",
}
_PLURAL = {"campaign": "campaigns", "ad_group": "ad_groups", "ad": "ads", "keyword": "keywords"}


def _blocked(operation: str, config: AdLoopConfig) -> dict | None:
    from adloop.safety.guards import blocked_operation_error

    return blocked_operation_error(operation, config.safety)


def _labels(config: AdLoopConfig, customer_id: str) -> list[dict]:
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, (
        "SELECT label.id, label.name, label.status, label.text_label.background_color, "
        "label.text_label.description FROM label WHERE label.status = 'ENABLED'"
    ))
    return sorted(
        (
            {
                "label_id": str(row.get("label.id") or ""),
                "name": row.get("label.name") or "",
                "color": row.get("label.text_label.background_color") or "",
                "description": row.get("label.text_label.description") or "",
            }
            for row in rows
        ),
        key=lambda label: label["name"].lower(),
    )


def _entity(kind: str, row: dict) -> dict:
    """One labelled entity as the tools name it."""
    if kind == "campaign":
        return {"id": str(row.get("campaign.id")), "name": row.get("campaign.name") or ""}
    if kind == "ad_group":
        return {
            "id": str(row.get("ad_group.id")),
            "name": row.get("ad_group.name") or "",
            "campaign_name": row.get("campaign.name") or "",
        }
    if kind == "ad":
        return {
            "id": f"{row.get('ad_group.id')}~{row.get('ad_group_ad.ad.id')}",
            "ad_group_name": row.get("ad_group.name") or "",
            "campaign_name": row.get("campaign.name") or "",
        }
    return {
        "id": f"{row.get('ad_group.id')}~{row.get('ad_group_criterion.criterion_id')}",
        "name": row.get("ad_group_criterion.keyword.text") or "",
        "ad_group_name": row.get("ad_group.name") or "",
        "campaign_name": row.get("campaign.name") or "",
    }


def _links(config: AdLoopConfig, customer_id: str, label_id: str = "") -> dict[str, dict[str, list[dict]]]:
    """label_id -> kind -> the entities the label is on."""
    from adloop.ads.gaql import execute_query

    found: dict[str, dict[str, list[dict]]] = {}
    where = f" WHERE label.id = {label_id}" if label_id else ""
    for kind, query in _LINK_QUERIES.items():
        for row in execute_query(config, customer_id, query + where):
            by_kind = found.setdefault(str(row.get("label.id")), {k: [] for k in _KINDS})
            by_kind[kind].append(_entity(kind, row))
    return found


def get_labels(config: AdLoopConfig, *, customer_id: str = "", label_id: str = "") -> dict:
    """Read-only: the account's labels and what each is on."""
    label_id = str(label_id or "").strip()
    if label_id and not label_id.isdigit():
        return {"error": f"label_id must be numeric, got '{label_id}'"}
    labels = _labels(config, customer_id)
    if label_id:
        labels = [label for label in labels if label["label_id"] == label_id]
        if not labels:
            return {"error": f"Label {label_id} was not found in this account (or is removed)"}
    links = _links(config, customer_id, label_id)
    for label in labels:
        on = links.get(label["label_id"], {k: [] for k in _KINDS})
        label["used_on"] = {_PLURAL[kind]: len(on[kind]) for kind in _KINDS}
        if label_id:
            label["entities"] = {_PLURAL[kind]: on[kind] for kind in _KINDS}
    insights: list[str] = []
    if not labels:
        insights.append("The account has no labels yet. draft_label creates one.")
    unused = [label["name"] for label in labels if not any(label["used_on"].values())]
    if unused:
        insights.append(f"Not on anything: {', '.join(unused)}.")
    return {"labels": labels, "total_labels": len(labels), "insights": insights}


def _clean_text(value: object) -> str:
    return " ".join(str(value or "").split())


def draft_label(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    action: str = "create",
    name: str = "",
    description: str = "",
    color: str = "",
    label_id: str = "",
) -> dict:
    """Draft creating, changing or removing a label: returns a PREVIEW."""
    from adloop.safety.guards import store_draft
    from adloop.safety.preview import ChangePlan

    action = str(action or "").strip().lower()
    operation = {"create": CREATE, "update": UPDATE, "remove": REMOVE}.get(action)
    if operation is None:
        return {"error": "Validation failed", "details": ["action must be create, update or remove"]}
    if blocked := _blocked(operation, config):
        return blocked

    name, description = _clean_text(name), _clean_text(description)
    color, label_id = str(color or "").strip(), str(label_id or "").strip()
    errors: list[str] = []
    if len(name) > MAX_NAME:
        errors.append(f"name is {len(name)} characters; a label name takes at most {MAX_NAME}")
    if len(description) > MAX_DESCRIPTION:
        errors.append(f"description is {len(description)} characters; at most {MAX_DESCRIPTION}")
    if color and not _COLOR.match(color):
        errors.append(f"color must be a hex colour such as #1A73E8, got '{color}'")
    if action == "create":
        if not name:
            errors.append("name is required to create a label")
        if label_id:
            errors.append("label_id belongs to update and remove; leave it out to create a label")
    elif not label_id.isdigit():
        errors.append(f"label_id must be numeric for {action}, got '{label_id}'")
    if action == "remove" and (name or description or color):
        errors.append("remove takes only label_id")
    if errors:
        return {"error": "Validation failed", "details": errors}

    labels = _labels(config, customer_id)
    by_name = {label["name"].lower(): label for label in labels}
    current = next((label for label in labels if label["label_id"] == label_id), None)

    if action == "create":
        if name.lower() in by_name:
            existing = by_name[name.lower()]
            return {
                "status": "NO_CHANGE",
                "message": (
                    f"A label named '{existing['name']}' already exists "
                    f"(label_id {existing['label_id']}). Use it instead of creating a second one."
                ),
                "label": existing,
            }
        changes = {"name": name}
        if description:
            changes["description"] = description
        if color:
            changes["color"] = color.upper()
        plan = ChangePlan(
            operation=CREATE, entity_type="label", entity_id="", customer_id=customer_id,
            changes={**changes, "note": "A label groups things for filtering and reports. It does not change how anything serves."},
        )
        return store_draft(plan)

    if current is None:
        return {"error": f"Label {label_id} was not found in this account (or is removed)"}

    if action == "remove":
        used = _links(config, customer_id, label_id).get(label_id, {k: [] for k in _KINDS})
        used_on = {_PLURAL[kind]: len(used[kind]) for kind in _KINDS}
        plan = ChangePlan(
            operation=REMOVE, entity_type="label", entity_id=label_id, customer_id=customer_id,
            changes={"label_id": label_id, "name": current["name"], "used_on": used_on},
            requires_double_confirm=True,
        )
        warning = (
            f"Removing '{current['name']}' takes it off everything it is on "
            f"({sum(used_on.values())} item(s)) and cannot be undone. The campaigns, ad groups, "
            "ads and keywords themselves are not touched."
        )
        return store_draft(plan, warnings=[warning])

    # update
    changes: dict = {"label_id": label_id}
    paths: list[str] = []
    if name and name != current["name"]:
        other = by_name.get(name.lower())
        if other is not None and other["label_id"] != label_id:
            return {
                "error": "Validation failed",
                "details": [f"Another label is already named '{other['name']}' (label_id {other['label_id']})"],
            }
        changes.update(current_name=current["name"], name=name)
        paths.append("name")
    if description and description != current["description"]:
        changes.update(current_description=current["description"], description=description)
        paths.append("text_label.description")
    if color and color.upper() != current["color"].upper():
        changes.update(current_color=current["color"], color=color.upper())
        paths.append("text_label.background_color")
    if not paths:
        return {
            "status": "NO_CHANGE",
            "message": (
                "Nothing to change: provide a new name, description or color that differs "
                "from the label's current one."
            ),
            "label": current,
        }
    if "name" not in changes:
        changes["label_name"] = current["name"]
    plan = ChangePlan(
        operation=UPDATE, entity_type="label", entity_id=label_id, customer_id=customer_id,
        changes=changes,
        apply_only_payload={
            "paths": paths,
            "expected": {
                "name": current["name"], "description": current["description"], "color": current["color"],
            },
        },
    )
    return store_draft(plan)


def _normalize_ids(kind: str, values: list | None, errors: list[str]) -> list[str]:
    ids: list[str] = []
    for raw in values or []:
        value = str(raw or "").strip()
        if not value:
            continue
        paired = kind in ("ad", "keyword")
        if not (_PAIR.match(value) if paired else value.isdigit()):
            shape = "<ad group id>~<id>" if paired else "numeric"
            errors.append(f"{_PLURAL[kind]}: '{value}' is not a valid ID ({shape})")
        elif value not in ids:
            ids.append(value)
    return ids


def _describe(config: AdLoopConfig, customer_id: str, kind: str, ids: list[str]) -> dict[str, dict]:
    """id -> name details for entities that exist and are not removed."""
    from adloop.ads.gaql import execute_query

    if not ids:
        return {}
    if kind == "campaign":
        query = (
            "SELECT campaign.id, campaign.name FROM campaign "
            f"WHERE campaign.id IN ({', '.join(ids)}) AND campaign.status != 'REMOVED'"
        )
    elif kind == "ad_group":
        query = (
            "SELECT ad_group.id, ad_group.name, campaign.name FROM ad_group "
            f"WHERE ad_group.id IN ({', '.join(ids)}) AND ad_group.status != 'REMOVED'"
        )
    else:
        ad_groups = sorted({value.split("~")[0] for value in ids})
        if kind == "ad":
            query = (
                "SELECT ad_group_ad.ad.id, ad_group.id, ad_group.name, campaign.name FROM ad_group_ad "
                f"WHERE ad_group.id IN ({', '.join(ad_groups)}) AND ad_group_ad.status != 'REMOVED'"
            )
        else:
            query = (
                "SELECT ad_group_criterion.criterion_id, ad_group_criterion.keyword.text, ad_group.id, "
                "ad_group.name, campaign.name FROM ad_group_criterion "
                "WHERE ad_group_criterion.type = 'KEYWORD' "
                f"AND ad_group.id IN ({', '.join(ad_groups)}) AND ad_group_criterion.status != 'REMOVED'"
            )
    found = {}
    for row in execute_query(config, customer_id, query):
        entity = _entity(kind, row)
        if entity["id"] in ids:
            found[entity["id"]] = entity
    return found


def draft_label_assignment(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    label_id: str = "",
    campaign_ids: list | None = None,
    ad_group_ids: list | None = None,
    ad_ids: list | None = None,
    keyword_ids: list | None = None,
    remove: bool = False,
) -> dict:
    """Draft putting a label on entities, or taking it off: returns a PREVIEW."""
    from adloop.safety.guards import store_draft
    from adloop.safety.preview import ChangePlan

    operation = DETACH if remove else ATTACH
    if blocked := _blocked(operation, config):
        return blocked
    label_id = str(label_id or "").strip()
    errors: list[str] = [] if label_id.isdigit() else [f"label_id must be numeric, got '{label_id}'"]
    wanted = {
        "campaign": _normalize_ids("campaign", campaign_ids, errors),
        "ad_group": _normalize_ids("ad_group", ad_group_ids, errors),
        "ad": _normalize_ids("ad", ad_ids, errors),
        "keyword": _normalize_ids("keyword", keyword_ids, errors),
    }
    total = sum(len(ids) for ids in wanted.values())
    if not total and not errors:
        errors.append("Name at least one campaign, ad group, ad or keyword")
    if total > MAX_ENTITIES:
        errors.append(f"At most {MAX_ENTITIES} items per change, got {total}")
    if errors:
        return {"error": "Validation failed", "details": errors}

    label = next((item for item in _labels(config, customer_id) if item["label_id"] == label_id), None)
    if label is None:
        return {
            "error": (
                f"Label {label_id} was not found in this account (or is removed). "
                "get_labels lists the labels; draft_label creates one."
            )
        }
    on = _links(config, customer_id, label_id).get(label_id, {k: [] for k in _KINDS})

    shown: dict[str, list[dict]] = {}
    payload: dict[str, list[str]] = {}
    warnings: list[str] = []
    for kind in _KINDS:
        ids = wanted[kind]
        if not ids:
            continue
        has = {entity["id"] for entity in on[kind]}
        if remove:
            absent = [value for value in ids if value not in has]
            if absent:
                warnings.append(
                    f"The label is not on these {_PLURAL[kind].replace('_', ' ')}; left out: {', '.join(absent)}"
                )
            keep = [value for value in ids if value in has]
            known = {entity["id"]: entity for entity in on[kind]}
        else:
            already = [value for value in ids if value in has]
            if already:
                warnings.append(
                    f"These {_PLURAL[kind].replace('_', ' ')} already carry the label; left out: {', '.join(already)}"
                )
            keep = [value for value in ids if value not in has]
            known = _describe(config, customer_id, kind, keep)
            missing = [value for value in keep if value not in known]
            if missing:
                errors.append(
                    f"Not found in this account (or removed): {_PLURAL[kind].replace('_', ' ')} {', '.join(missing)}"
                )
                continue
        if keep:
            shown[_PLURAL[kind]] = [known[value] for value in keep]
            payload[kind] = keep
    if errors:
        return {"error": "Validation failed", "details": errors}
    if not payload:
        return {
            "status": "NO_CHANGE",
            "message": (
                "The label is on none of these, so there is nothing to take off."
                if remove else "Everything named already carries the label."
            ),
            "details": warnings,
        }

    plan = ChangePlan(
        operation=operation,
        entity_type="label",
        entity_id=label_id,
        customer_id=customer_id,
        changes={
            "label_id": label_id,
            "label_name": label["name"],
            **shown,
            "count": sum(len(ids) for ids in payload.values()),
            "note": "Labels group things for filtering and reports. Nothing serves differently.",
        },
        apply_only_payload={"links": payload},
    )
    return store_draft(plan, warnings=warnings or None)


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def _label_path(cid: str, label_id: str) -> str:
    return f"customers/{cid}/labels/{label_id}"


def apply_create_label(client: object, cid: str, changes: dict) -> dict:
    service = client.get_service("LabelService")
    operation = client.get_type("LabelOperation")
    label = operation.create
    label.name = changes["name"]
    if changes.get("description"):
        label.text_label.description = changes["description"]
    if changes.get("color"):
        label.text_label.background_color = changes["color"]
    response = service.mutate_labels(customer_id=cid, operations=[operation])
    resource_name = response.results[0].resource_name
    return {"resource_name": resource_name, "label_id": resource_name.rsplit("/", 1)[-1]}


def _current_label(client: object, cid: str, label_id: str) -> dict | None:
    rows = list(client.get_service("GoogleAdsService").search(customer_id=cid, query=(
        "SELECT label.id, label.name, label.status, label.text_label.background_color, "
        f"label.text_label.description FROM label WHERE label.id = {label_id}"
    )))
    if not rows:
        return None
    label = rows[0].label
    return {
        "name": label.name,
        "description": label.text_label.description,
        "color": label.text_label.background_color,
        "status": str(getattr(label.status, "name", label.status)),
    }


def apply_update_label(client: object, cid: str, changes: dict) -> dict:
    from google.protobuf import field_mask_pb2

    label_id = str(changes["label_id"])
    current = _current_label(client, cid, label_id)
    expected = changes.get("expected") or {}
    if current is None or current["status"] == "REMOVED":
        raise ValueError(f"Label {label_id} no longer exists; nothing was changed.")
    if any(
        str(current[key] or "").lower() != str(expected.get(key) or "").lower()
        for key in ("name", "description", "color")
    ):
        raise ValueError(
            "The label changed in Google Ads after the preview. Nothing was changed; draft again."
        )
    service = client.get_service("LabelService")
    operation = client.get_type("LabelOperation")
    label = operation.update
    label.resource_name = _label_path(cid, label_id)
    paths = list(changes.get("paths") or [])
    if "name" in paths:
        label.name = changes["name"]
    if "text_label.description" in paths:
        label.text_label.description = changes["description"]
    if "text_label.background_color" in paths:
        label.text_label.background_color = changes["color"]
    operation.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=paths))
    response = service.mutate_labels(customer_id=cid, operations=[operation])
    return {"resource_name": response.results[0].resource_name}


def apply_remove_label(client: object, cid: str, changes: dict) -> dict:
    service = client.get_service("LabelService")
    operation = client.get_type("LabelOperation")
    operation.remove = _label_path(cid, str(changes["label_id"]))
    response = service.mutate_labels(customer_id=cid, operations=[operation])
    return {"removed": response.results[0].resource_name}


def _link_operation(client: object, cid: str, kind: str, entity_id: str, label_id: str, remove: bool) -> object:
    operation = client.get_type("MutateOperation")
    field = {
        "campaign": "campaign_label_operation",
        "ad_group": "ad_group_label_operation",
        "ad": "ad_group_ad_label_operation",
        "keyword": "ad_group_criterion_label_operation",
    }[kind]
    link = getattr(operation, field)
    if remove:
        link.remove = f"customers/{cid}/{_LINK_PATHS[kind]}/{entity_id}~{label_id}"
        return operation
    label = _label_path(cid, label_id)
    if kind == "campaign":
        link.create.campaign = f"customers/{cid}/campaigns/{entity_id}"
    elif kind == "ad_group":
        link.create.ad_group = f"customers/{cid}/adGroups/{entity_id}"
    elif kind == "ad":
        link.create.ad_group_ad = f"customers/{cid}/adGroupAds/{entity_id}"
    else:
        link.create.ad_group_criterion = f"customers/{cid}/adGroupCriteria/{entity_id}"
    link.create.label = label
    return operation


def _apply_links(client: object, cid: str, changes: dict, *, remove: bool) -> dict:
    links = changes.get("links") or {}
    label_id = str(changes.get("label_id") or "")
    operations = [
        _link_operation(client, cid, kind, entity_id, label_id, remove)
        for kind in _KINDS
        for entity_id in links.get(kind) or []
    ]
    if not operations or not label_id.isdigit():
        raise ValueError("The plan carries no label links; draft the change again.")
    service = client.get_service("GoogleAdsService")
    service.mutate(customer_id=cid, mutate_operations=operations)
    return {("detached" if remove else "attached"): len(operations), "label_id": label_id}


def apply_attach_labels(client: object, cid: str, changes: dict) -> dict:
    return _apply_links(client, cid, changes, remove=False)


def apply_detach_labels(client: object, cid: str, changes: dict) -> dict:
    return _apply_links(client, cid, changes, remove=True)
