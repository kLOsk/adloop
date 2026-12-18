"""A further asset group in an existing Performance Max campaign: draft → preview → apply.

One atomic GoogleAdsService.Mutate, like the campaign create
(``pmax_create``): the new text assets, the asset group (created PAUSED, so
a running campaign does not start serving it before the user has looked at
it), its asset links, the product filter of a retail campaign and the search
themes. Google refuses an asset group that is created without its minimum
assets, so they all go in the same request.

Brand assets: a campaign with brand guidelines (every campaign created since
2025, and ``draft_pmax_campaign``) keeps the business name and the logos on
the campaign; the new asset group then takes none. An older campaign without
brand guidelines needs them on each asset group.

A retail campaign (Merchant Center feed) may have asset groups without
assets of their own (Google builds the ads from the products). Its asset
groups each need a product filter: all products, or only the products with
the given values on one dimension (a brand, a custom label, item ids).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from adloop.ads.pmax import _DIMENSIONS as FILTER_DIMENSIONS
from adloop.ads.pmax_create import (
    _BRAND_FIELDS,
    _FIRST_ASSET,
    _IMAGES,
    _MAX_THEME_CHARS,
    _TEXTS,
    _ids,
    _texts,
    creative_errors,
    library_image_rows,
)

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

OPERATION = "create_asset_group"

_GROUP = "-1"
_MAX_ASSET_GROUPS = 100
_MAX_SEARCH_THEMES = 50
_MAX_FILTER_VALUES = 500


def _campaign(config: AdLoopConfig, customer_id: str, campaign_id: str) -> dict | None:
    from adloop.ads.gaql import execute_query

    rows = execute_query(
        config,
        customer_id,
        "SELECT campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type, "
        "campaign.brand_guidelines_enabled, campaign.shopping_setting.merchant_id "
        f"FROM campaign WHERE campaign.id = {int(campaign_id)}",
    )
    if not rows:
        return None
    row = rows[0]
    merchant = str(row.get("campaign.shopping_setting.merchant_id") or "").strip()
    groups = execute_query(
        config,
        customer_id,
        "SELECT asset_group.id, asset_group.name, asset_group.status FROM asset_group "
        f"WHERE campaign.id = {int(campaign_id)} AND asset_group.status != 'REMOVED'",
    )
    return {
        "campaign_id": str(row.get("campaign.id") or campaign_id),
        "campaign_name": row.get("campaign.name") or "",
        "status": str(row.get("campaign.status") or ""),
        "channel": str(row.get("campaign.advertising_channel_type") or ""),
        "brand_guidelines": bool(row.get("campaign.brand_guidelines_enabled")),
        "merchant_id": merchant if merchant not in ("", "0", "None") else "",
        "asset_groups": [
            {"id": str(g.get("asset_group.id") or ""), "name": g.get("asset_group.name") or "",
             "status": str(g.get("asset_group.status") or "")}
            for g in groups
        ],
    }


def draft_asset_group(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_id: str = "",
    asset_group_name: str = "",
    final_url: str = "",
    headlines: list | None = None,
    long_headlines: list | None = None,
    descriptions: list | None = None,
    business_name: str = "",
    marketing_image_asset_ids: list | None = None,
    square_image_asset_ids: list | None = None,
    portrait_image_asset_ids: list | None = None,
    logo_asset_ids: list | None = None,
    landscape_logo_asset_ids: list | None = None,
    youtube_video_ids: list | None = None,
    search_themes: list | None = None,
    product_filter_dimension: str = "",
    product_filter_values: list | None = None,
) -> dict:
    """Draft a new asset group (created PAUSED) in a Performance Max campaign: returns a PREVIEW."""
    from adloop.ads.write import _validate_urls
    from adloop.safety.guards import blocked_operation_error, store_draft
    from adloop.safety.preview import ChangePlan

    if blocked := blocked_operation_error(OPERATION, config.safety):
        return blocked

    errors: list[str] = []
    campaign_id = str(campaign_id or "").strip()
    if not campaign_id.isdigit():
        errors.append("campaign_id is required: the Performance Max campaign (get_pmax_performance lists them)")
    name = " ".join(str(asset_group_name or "").split())
    if not name:
        errors.append("asset_group_name is required")
    texts = {key: _texts(values) for key, values in (
        ("headlines", headlines), ("long_headlines", long_headlines), ("descriptions", descriptions))}
    business_name = " ".join(str(business_name or "").split())
    images = {
        "marketing_image_asset_ids": _ids(marketing_image_asset_ids),
        "square_image_asset_ids": _ids(square_image_asset_ids),
        "portrait_image_asset_ids": _ids(portrait_image_asset_ids),
        "logo_asset_ids": _ids(logo_asset_ids),
        "landscape_logo_asset_ids": _ids(landscape_logo_asset_ids),
    }
    videos = _ids(youtube_video_ids)
    themes = _texts(search_themes)
    final_url = str(final_url or "").strip()
    dimension = str(product_filter_dimension or "").strip().lower()
    filter_values = list(dict.fromkeys(str(v).strip() for v in (product_filter_values or []) if str(v).strip()))
    if dimension and dimension not in FILTER_DIMENSIONS:
        errors.append(f"product_filter_dimension must be one of {sorted(FILTER_DIMENSIONS)}")
    if bool(dimension) != bool(filter_values):
        errors.append("product_filter_dimension and product_filter_values go together: name the dimension and "
                      "the values whose products this asset group advertises (leave both out for all products)")
    if len(filter_values) > _MAX_FILTER_VALUES:
        errors.append(f"product_filter_values: at most {_MAX_FILTER_VALUES}")
    if len(themes) > _MAX_SEARCH_THEMES:
        errors.append(f"search_themes: at most {_MAX_SEARCH_THEMES}, got {len(themes)}")
    for theme in themes:
        if len(theme) > _MAX_THEME_CHARS:
            errors.append(f"search theme '{theme[:30]}…' has {len(theme)} characters (max {_MAX_THEME_CHARS})")
    if errors:
        return {"error": "Validation failed", "details": errors}

    campaign = _campaign(config, customer_id, campaign_id)
    if campaign is None:
        return {"error": f"Campaign {campaign_id} was not found in this account"}
    if campaign["channel"] != "PERFORMANCE_MAX":
        kind = f"a {campaign['channel']} campaign" if campaign["channel"] else "not a Performance Max campaign"
        return {"error": f"Campaign {campaign_id} is {kind}; asset groups exist only in Performance Max campaigns "
                         "(Search and Demand Gen campaigns have ad groups: draft_ad_group)."}
    if campaign["status"] == "REMOVED":
        return {"error": f"Campaign {campaign_id} is removed"}
    taken = {g["name"].lower() for g in campaign["asset_groups"]}
    if name.lower() in taken:
        return {"error": "Validation failed", "details": [
            f"The campaign already has an asset group named '{name}'; names must be unique in a campaign."]}
    if len(campaign["asset_groups"]) >= _MAX_ASSET_GROUPS:
        return {"error": "Validation failed", "details": [
            f"The campaign already has {len(campaign['asset_groups'])} asset groups, Google's maximum."]}

    retail = bool(campaign["merchant_id"])
    if dimension and not retail:
        return {"error": "Validation failed", "details": [
            "This campaign has no Merchant Center feed, so it has no products to filter."]}
    brand_on_group = not campaign["brand_guidelines"]
    has_assets = bool(any(texts.values()) or business_name or any(images.values()) or videos)
    feed_only = retail and not has_assets
    if not feed_only:
        if not final_url:
            errors.append("final_url is required: the page the ads of this asset group lead to")
        if not brand_on_group:
            on_campaign = [n for n, (field, *_r) in _IMAGES.items() if field in _BRAND_FIELDS and images[n]]
            if business_name or on_campaign:
                errors.append(
                    "This campaign uses brand guidelines: its business name and logos belong to the campaign and "
                    "apply to every asset group. Leave business_name, logo_asset_ids and landscape_logo_asset_ids out."
                )
        errors.extend(creative_errors(texts, business_name, images, videos, brand=brand_on_group))
    elif final_url:
        errors.append("A feed-only asset group (no assets) takes no final_url: the product pages are the landing pages")
    if errors:
        return {"error": "Validation failed", "details": errors}

    warnings: list[str] = []
    image_rows: dict[str, list[dict]] = {}
    if not feed_only:
        url_errors, url_warnings = _validate_urls([final_url])
        if url_errors.get(final_url):
            return {"error": "Validation failed", "details": [f"final_url: {url_errors[final_url]}"]}
        warnings.extend(f"final_url: {message}" for message in url_warnings.values())
        image_rows = library_image_rows(config, customer_id, images, errors)
        if errors:
            return {"error": "Validation failed", "details": errors}

    warnings.append(
        "The asset group is created PAUSED. Review it, then enable it with enable_entity(entity_type='asset_group')."
    )
    if campaign["status"] == "ENABLED":
        warnings.append(
            "The campaign is running: once enabled, this asset group shares the campaign's budget with the "
            f"{len(campaign['asset_groups'])} asset group(s) it has now."
        )
    if retail:
        if dimension:
            warnings.append(
                f"Only products whose {dimension} is one of the {len(filter_values)} value(s) are advertised by this "
                "asset group; the values must match the feed exactly as in Merchant Center."
            )
        else:
            warnings.append("This asset group advertises every product of the feed.")
        if campaign["asset_groups"]:
            warnings.append(
                "Products that more than one asset group advertises are served by whichever Google picks; split "
                "the products with product filters when each group should own its products."
            )
    if feed_only:
        warnings.append("No assets given: Google builds the ads of this asset group from the product feed alone.")
    if not themes:
        warnings.append("No search themes: add them here or later with draft_asset_group_signals, together with an "
                        "audience signal.")

    changes: dict[str, Any] = {
        "campaign_id": campaign_id,
        "campaign_name": campaign["campaign_name"],
        "asset_group_name": name,
        "final_url": final_url or None,
        "headlines": texts["headlines"],
        "long_headlines": texts["long_headlines"],
        "descriptions": texts["descriptions"],
        "business_name": business_name or None,
        "images": image_rows,
        "youtube_video_ids": videos,
        "search_themes": themes,
        "product_filter": (
            {"dimension": dimension, "values": filter_values} if dimension
            else ("all products" if retail else None)
        ),
        "status_on_create": "PAUSED",
    }
    plan = ChangePlan(
        operation=OPERATION,
        entity_type="asset_group",
        customer_id=customer_id,
        changes={key: value for key, value in changes.items() if value not in (None, [], {})},
    )
    return store_draft(plan, warnings=warnings)


def build_asset_group_operations(client: object, cid: str, changes: dict) -> list:
    """The atomic mutate for one new asset group (see module doc)."""
    service = client.get_service("GoogleAdsService")
    fields = client.enums.AssetFieldTypeEnum
    campaign_path = service.campaign_path(cid, changes["campaign_id"])
    group_path = service.asset_group_path(cid, _GROUP)
    operations: list[Any] = []
    links: list[tuple[str, str]] = []
    temp = _FIRST_ASSET

    def new_asset(fill, field_type: str) -> None:
        nonlocal temp
        op = client.get_type("MutateOperation")
        asset = op.asset_operation.create
        asset.resource_name = service.asset_path(cid, str(temp))
        fill(asset)
        operations.append(op)
        links.append((asset.resource_name, field_type))
        temp -= 1

    for name, (field_type, *_rest) in _TEXTS.items():
        for value in changes.get(name) or []:
            new_asset(lambda a, v=value: setattr(a.text_asset, "text", v), field_type)
    if changes.get("business_name"):
        new_asset(lambda a: setattr(a.text_asset, "text", changes["business_name"]), "BUSINESS_NAME")
    for video_id in changes.get("youtube_video_ids") or []:
        new_asset(lambda a, v=video_id: setattr(a.youtube_video_asset, "youtube_video_id", v), "YOUTUBE_VIDEO")

    op = client.get_type("MutateOperation")
    group = op.asset_group_operation.create
    group.resource_name = group_path
    group.name = changes["asset_group_name"]
    group.campaign = campaign_path
    group.status = client.enums.AssetGroupStatusEnum.PAUSED
    if changes.get("final_url"):
        group.final_urls.append(changes["final_url"])
    operations.append(op)

    images = changes.get("images") or {}
    for name, (field_type, *_rest) in _IMAGES.items():
        for row in images.get(name) or []:
            links.append((service.asset_path(cid, row["asset_id"]), field_type))
    for asset_path, field_type in links:
        op = client.get_type("MutateOperation")
        link = op.asset_group_asset_operation.create
        link.asset_group = group_path
        link.asset = asset_path
        link.field_type = getattr(fields, field_type)
        operations.append(op)

    product_filter = changes.get("product_filter")
    if product_filter:
        types = client.enums.ListingGroupFilterTypeEnum
        shopping = client.enums.ListingGroupFilterListingSourceEnum.SHOPPING
        next_id = -100

        def node(node_type: object, parent: str | None, dimension: str | None, value: str | None) -> str:
            nonlocal next_id
            op = client.get_type("MutateOperation")
            f = op.asset_group_listing_group_filter_operation.create
            f.resource_name = service.asset_group_listing_group_filter_path(cid, _GROUP, str(next_id))
            next_id -= 1
            f.asset_group = group_path
            f.type_ = node_type
            f.listing_source = shopping
            if parent:
                f.parent_listing_group_filter = parent
                field, index = FILTER_DIMENSIONS[dimension]
                dim = getattr(f.case_value, field)
                dim._pb.SetInParent()
                if index:
                    dim.index = getattr(client.enums.ListingGroupFilterCustomAttributeIndexEnum, index)
                if value is not None:
                    dim.value = value
            operations.append(op)
            return f.resource_name

        if isinstance(product_filter, dict):
            root = node(types.SUBDIVISION, None, None, None)
            for value in product_filter["values"]:
                node(types.UNIT_INCLUDED, root, product_filter["dimension"], value)
            # "Everything else" on that dimension: not advertised by this group.
            node(types.UNIT_EXCLUDED, root, product_filter["dimension"], None)
        else:
            node(types.UNIT_INCLUDED, None, None, None)

    for theme in changes.get("search_themes") or []:
        op = client.get_type("MutateOperation")
        signal = op.asset_group_signal_operation.create
        signal.asset_group = group_path
        signal.search_theme.text = theme
        operations.append(op)
    return operations


def apply_create_asset_group(client: object, cid: str, changes: dict) -> dict:
    service = client.get_service("GoogleAdsService")
    response = service.mutate(customer_id=cid, mutate_operations=build_asset_group_operations(client, cid, changes))
    created = None
    for result in getattr(response, "mutate_operation_responses", None) or []:
        name = getattr(getattr(result, "asset_group_result", None), "resource_name", "") or ""
        if "/assetGroups/" in name:
            created = name
            break
    return {
        "asset_group": created,
        "asset_group_id": created.rsplit("/", 1)[-1] if created else None,
        "campaign_id": changes["campaign_id"],
        "status": "PAUSED",
        "next_steps": (
            "Google reviews the new assets before they serve (get_pmax_assets shows their status). Add an "
            "audience signal with draft_asset_group_signals if you have one, then enable the asset group with "
            "enable_entity(entity_type='asset_group')."
        ),
    }
