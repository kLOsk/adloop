"""Create a Performance Max campaign: draft → preview → apply.

One atomic GoogleAdsService.Mutate, in the order of Google's "Performance
Max: getting started" guide:

1. CampaignBudget (-1), not shared: Performance Max cannot use a shared budget
2. Text assets (-10, -11, ...); images are already in the asset library
   (``draft_library_image_assets``) and are linked by id
3. Campaign (-2): PERFORMANCE_MAX, created PAUSED, Maximize conversions or
   Maximize conversion value, with the EU political advertising declaration
4. CampaignAsset links for the business name and the logos: new campaigns
   have brand guidelines on, and then these belong to the campaign, not to
   the asset group
5. Location and language criteria on the campaign
6. AssetGroup (-3) and its AssetGroupAsset links, all in this request:
   Google refuses an asset group that is created without its minimum assets
7. With a Merchant Center feed: the listing group filter (-4) that includes
   all products
8. Optional search themes as asset group signals

Final URL expansion and text customization are switched off unless asked for:
with them on, Google sends traffic to other pages of the site and writes its
own headlines.

A campaign with a Merchant Center feed may have no assets of its own (Google
builds the ads from the feed). It then takes no brand assets either.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from adloop.ads.currency import to_micros

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

OPERATION = "create_pmax_campaign"

_BUDGET, _CAMPAIGN, _ASSET_GROUP, _LISTING_ROOT = "-1", "-2", "-3", "-4"
_FIRST_ASSET = -10

_STRATEGIES = {
    "MAXIMIZE_CONVERSIONS": "MAXIMIZE_CONVERSIONS",
    "TARGET_CPA": "MAXIMIZE_CONVERSIONS",
    "MAXIMIZE_CONVERSION_VALUE": "MAXIMIZE_CONVERSION_VALUE",
    "TARGET_ROAS": "MAXIMIZE_CONVERSION_VALUE",
}

# (minimum, maximum, character cap) per text field (Google's asset requirements).
_TEXTS = {
    "headlines": ("HEADLINE", 3, 15, 30),
    "long_headlines": ("LONG_HEADLINE", 1, 5, 90),
    "descriptions": ("DESCRIPTION", 2, 5, 90),
}
_SHORT_DESCRIPTION = 60
_MAX_BUSINESS_NAME = 25
# parameter -> (field type, minimum, maximum, width / height, min width, min height, how it is written)
_IMAGES = {
    "marketing_image_asset_ids": ("MARKETING_IMAGE", 1, 20, 1.91, 600, 314, "1.91:1"),
    "square_image_asset_ids": ("SQUARE_MARKETING_IMAGE", 1, 20, 1.0, 300, 300, "1:1"),
    "portrait_image_asset_ids": ("PORTRAIT_MARKETING_IMAGE", 0, 20, 0.8, 480, 600, "4:5"),
    "logo_asset_ids": ("LOGO", 1, 5, 1.0, 128, 128, "1:1"),
    "landscape_logo_asset_ids": ("LANDSCAPE_LOGO", 0, 4, 4.0, 512, 128, "4:1"),
}
_BRAND_FIELDS = ("LOGO", "LANDSCAPE_LOGO")
_MAX_LOGOS_TOTAL = 5
_RATIO_TOLERANCE = 0.02
_MAX_SEARCH_THEMES = 25
_MAX_THEME_CHARS = 80


def _ids(values: list | None) -> list[str]:
    seen: list[str] = []
    for value in values or []:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.append(text)
    return seen


def _texts(values: list | None) -> list[str]:
    return [" ".join(str(v).split()) for v in (values or []) if str(v or "").strip()]


def creative_errors(
    texts: dict[str, list[str]],
    business_name: str,
    images: dict[str, list[str]],
    videos: list[str],
    *,
    brand: bool = True,
) -> list[str]:
    """What is wrong with the texts, image ids and videos of one asset group.

    ``brand`` False leaves out the business name and the logos: a campaign
    with brand guidelines keeps those on the campaign, not the asset group.
    """
    from adloop.ads.write import _counted_length

    errors: list[str] = []
    for name, (_, minimum, maximum, cap) in _TEXTS.items():
        values = texts[name]
        label = name.replace("_", " ")
        if not minimum <= len(values) <= maximum:
            errors.append(f"{label}: {minimum} to {maximum} required, got {len(values)}")
        if len({v.lower() for v in values}) != len(values):
            errors.append(f"{label} must be unique")
        for value in values:
            if _counted_length(value) > cap:
                errors.append(f"{label[:-1]} '{value}' has {_counted_length(value)} characters (max {cap})")
    if texts["descriptions"] and not any(
        _counted_length(d) <= _SHORT_DESCRIPTION for d in texts["descriptions"]
    ):
        errors.append(
            f"One description must have {_SHORT_DESCRIPTION} characters or fewer: Google needs "
            "a short one for small placements"
        )
    if brand:
        if not business_name:
            errors.append("business_name is required")
        elif _counted_length(business_name) > _MAX_BUSINESS_NAME:
            errors.append(
                f"business_name has {_counted_length(business_name)} characters (max {_MAX_BUSINESS_NAME})"
            )
    for name, (field_type, minimum, maximum, _, _, _, ratio) in _IMAGES.items():
        if not brand and field_type in _BRAND_FIELDS:
            continue
        ids = images.get(name) or []
        if not minimum <= len(ids) <= maximum:
            errors.append(
                f"{name}: {minimum} to {maximum} {ratio} image(s) required, got {len(ids)}"
            )
    if brand and len(images.get("logo_asset_ids") or []) + len(images.get("landscape_logo_asset_ids") or []) > _MAX_LOGOS_TOTAL:
        errors.append(f"At most {_MAX_LOGOS_TOTAL} logos in total (square and landscape)")
    all_images = [i for ids in images.values() for i in ids]
    bad = [i for i in all_images if not i.isdigit()]
    if bad:
        errors.append(
            f"image and logo ids must be numeric asset ids (from draft_library_image_assets), got {bad}"
        )
    if len(set(all_images)) != len(all_images):
        errors.append("An image asset may be used in one slot only")
    if len(videos) > 5:
        errors.append(f"youtube_video_ids: at most 5, got {len(videos)}")
    return errors


def library_image_rows(
    config: AdLoopConfig, customer_id: str, images: dict[str, list[str]], errors: list[str]
) -> dict[str, list[dict]]:
    """Check each image id against the asset library (slot ratio, minimum size).

    Appends to ``errors``; returns ``{slot: [{"asset_id", "size"}]}`` for the preview.
    """
    from adloop.ads.demand_gen import _library_images

    wanted = [i for ids in images.values() for i in ids]
    library = _library_images(config, customer_id, wanted) if wanted else {}
    image_rows: dict[str, list[dict]] = {}
    for name, (_, _, _, target, min_w, min_h, ratio) in _IMAGES.items():
        rows = []
        for asset_id in images.get(name) or []:
            image = library.get(asset_id)
            if image is None:
                errors.append(
                    f"{name}: image asset {asset_id} is not in this account's asset library "
                    "(draft_library_image_assets uploads images)"
                )
                continue
            width, height = image["width"], image["height"]
            actual = width / height if height else 0
            if abs(actual - target) / target > _RATIO_TOLERANCE:
                errors.append(f"{name}: asset {asset_id} is {width}x{height}, not {ratio}")
            elif width < min_w or height < min_h:
                errors.append(
                    f"{name}: asset {asset_id} is {width}x{height}, smaller than the minimum {min_w}x{min_h}"
                )
            rows.append({"asset_id": asset_id, "size": f"{width}x{height}"})
        if rows:
            image_rows[name] = rows
    return image_rows


def draft_pmax_campaign(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_name: str = "",
    daily_budget: float = 0,
    bidding_strategy: str = "MAXIMIZE_CONVERSIONS",
    target_cpa: float = 0,
    target_roas: float = 0,
    geo_target_ids: list | None = None,
    language_ids: list | None = None,
    final_url: str = "",
    asset_group_name: str = "",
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
    merchant_id: str = "",
    feed_label: str = "",
    final_url_expansion: bool = False,
    text_customization: bool = False,
    start_date: str = "",
    end_date: str = "",
) -> dict:
    """Draft a Performance Max campaign with one asset group (created PAUSED): returns a PREVIEW."""
    from adloop.ads.assets import _show_date_errors
    from adloop.ads.write import _validate_urls
    from adloop.safety.guards import (
        SafetyViolation,
        blocked_operation_error,
        check_budget_cap,
        store_draft,
    )
    from adloop.safety.preview import ChangePlan

    if blocked := blocked_operation_error(OPERATION, config.safety):
        return blocked

    errors: list[str] = []
    warnings: list[str] = []
    campaign_name = " ".join(str(campaign_name or "").split())
    if not campaign_name:
        errors.append("campaign_name is required")
    if not isinstance(daily_budget, (int, float)) or isinstance(daily_budget, bool) or daily_budget <= 0:
        errors.append("daily_budget must be greater than 0")
    given = str(bidding_strategy or "").strip().upper()
    strategy = _STRATEGIES.get(given)
    if strategy is None:
        errors.append(
            "bidding_strategy must be MAXIMIZE_CONVERSIONS or MAXIMIZE_CONVERSION_VALUE "
            "(TARGET_CPA and TARGET_ROAS are taken as these with a target): Performance Max "
            "only bids for conversions"
        )
    for label, value in (("target_cpa", target_cpa), ("target_roas", target_roas)):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
            errors.append(f"{label} must be a number of 0 or more")
    if strategy == "MAXIMIZE_CONVERSIONS" and target_roas:
        errors.append("Maximize conversions takes target_cpa, not target_roas")
    if strategy == "MAXIMIZE_CONVERSION_VALUE" and target_cpa:
        errors.append("Maximize conversion value takes target_roas, not target_cpa")
    if given == "TARGET_CPA" and not target_cpa:
        errors.append("TARGET_CPA needs target_cpa")
    if given == "TARGET_ROAS" and not target_roas:
        errors.append("TARGET_ROAS needs target_roas")

    geo_target_ids, language_ids = _ids(geo_target_ids), _ids(language_ids)
    if not geo_target_ids:
        errors.append(
            "geo_target_ids is required: a Performance Max campaign without locations serves "
            "in every country"
        )
    for label, ids in (("geo_target_ids", geo_target_ids), ("language_ids", language_ids)):
        bad = [i for i in ids if not i.isdigit()]
        if bad:
            errors.append(f"{label} must be numeric constant ids, got {bad}")
    start_date, end_date = str(start_date or "").strip(), str(end_date or "").strip()
    errors.extend(_show_date_errors("", start_date, end_date))

    merchant_id, feed_label = str(merchant_id or "").strip(), str(feed_label or "").strip()
    if merchant_id and not merchant_id.isdigit():
        errors.append(f"merchant_id must be the numeric Merchant Center id, got '{merchant_id}'")
    if feed_label and not merchant_id:
        errors.append("feed_label needs merchant_id")

    texts = {name: _texts(values) for name, values in (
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
    has_assets = bool(
        any(texts.values()) or business_name or any(images.values()) or videos
    )
    # With a feed and nothing else, Google builds the ads from the products.
    feed_only = bool(merchant_id) and not has_assets

    if not feed_only:
        if not final_url:
            errors.append("final_url is required: the page the ads lead to")
        errors.extend(creative_errors(texts, business_name, images, videos))
    elif final_url_expansion or text_customization:
        errors.append(
            "final_url_expansion and text_customization need assets and a final_url; a campaign "
            "that runs on the feed alone has neither"
        )
    if len(themes) > _MAX_SEARCH_THEMES:
        errors.append(f"search_themes: at most {_MAX_SEARCH_THEMES}, got {len(themes)}")
    for theme in themes:
        if len(theme) > _MAX_THEME_CHARS:
            errors.append(f"search theme '{theme[:30]}…' has {len(theme)} characters (max {_MAX_THEME_CHARS})")
    if final_url_expansion and not text_customization:
        errors.append(
            "final_url_expansion needs text_customization too: Google does not allow text "
            "customization to be off while final URL expansion is on"
        )
    if errors:
        return {"error": "Validation failed", "details": errors}

    try:
        check_budget_cap(daily_budget, config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    if merchant_id:
        from adloop.ads.shopping import linked_merchant_ids

        linked = linked_merchant_ids(config, customer_id)
        if merchant_id not in linked:
            return {
                "error": "Validation failed",
                "details": [
                    f"Merchant Center account {merchant_id} is not linked to this Google Ads "
                    f"account (linked: {', '.join(sorted(linked)) or 'none'}). Link it in Merchant "
                    "Center under Settings → Apps and services first."
                ],
            }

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
        "Performance Max bids for conversions only: without working conversion tracking it has "
        "nothing to learn from. Check it (attribution_check) before enabling the campaign."
    )
    if target_cpa and daily_budget < 3 * target_cpa:
        warnings.append(
            f"The daily budget ({daily_budget:g}) is below three times the target CPA "
            f"({3 * target_cpa:g}); the campaign may get too few conversions to learn."
        )
    if not language_ids:
        warnings.append("No language_ids: the campaign serves to people of every language in its locations.")
    if feed_only:
        warnings.append(
            "No assets given: Google builds every ad from the Merchant Center feed, and the "
            "campaign shows no text or images of your own."
        )
    if final_url_expansion:
        warnings.append(
            "Final URL expansion is ON: Google may send people to other pages of the site than "
            "final_url and write its own headlines for them."
        )
    elif text_customization:
        warnings.append("Text customization is ON: Google may write its own headlines and descriptions.")
    warnings.append(
        "Performance Max serves on Search, Shopping, YouTube, Display, Discover, Gmail and Maps. "
        "You cannot limit it to some of them, and reports say little about where the budget went."
    )
    warnings.append(
        "The campaign is created PAUSED. Review it, then enable it with "
        "enable_entity(entity_type='campaign')."
    )

    changes: dict[str, Any] = {
        "campaign_name": campaign_name,
        "daily_budget": daily_budget,
        "bidding_strategy": strategy,
        "target_cpa": target_cpa or None,
        "target_roas": target_roas or None,
        "geo_target_ids": geo_target_ids,
        "language_ids": language_ids,
        "start_date": start_date or None,
        "end_date": end_date or None,
        "merchant_id": merchant_id or None,
        "feed_label": feed_label or None,
        "asset_group_name": " ".join(str(asset_group_name or "").split()) or campaign_name,
        "final_url": final_url or None,
        "headlines": texts["headlines"],
        "long_headlines": texts["long_headlines"],
        "descriptions": texts["descriptions"],
        "business_name": business_name or None,
        "images": image_rows,
        "youtube_video_ids": videos,
        "search_themes": themes,
        "final_url_expansion": bool(final_url_expansion),
        "text_customization": bool(text_customization),
        "status_on_create": "PAUSED",
    }
    plan = ChangePlan(
        operation=OPERATION,
        entity_type="campaign",
        customer_id=customer_id,
        changes={key: value for key, value in changes.items() if value not in (None, [], {})},
    )
    return store_draft(plan, warnings=warnings)


def build_pmax_operations(client: object, cid: str, changes: dict) -> list:
    """The atomic mutate for a Performance Max campaign (see module doc)."""
    service = client.get_service("GoogleAdsService")
    budget_path = service.campaign_budget_path(cid, _BUDGET)
    campaign_path = service.campaign_path(cid, _CAMPAIGN)
    group_path = service.asset_group_path(cid, _ASSET_GROUP)
    fields = client.enums.AssetFieldTypeEnum
    operations: list[Any] = []

    op = client.get_type("MutateOperation")
    budget = op.campaign_budget_operation.create
    budget.resource_name = budget_path
    budget.name = f"Budget - {changes['campaign_name']}"
    budget.amount_micros = to_micros(changes["daily_budget"])
    budget.delivery_method = client.enums.BudgetDeliveryMethodEnum.STANDARD
    budget.explicitly_shared = False
    operations.append(op)

    # Text assets get temporary ids; the links below refer to them.
    temp = _FIRST_ASSET
    text_assets: list[tuple[str, str]] = []  # (asset path, field type)

    def new_text(value: str, field_type: str) -> None:
        nonlocal temp
        op = client.get_type("MutateOperation")
        asset = op.asset_operation.create
        asset.resource_name = service.asset_path(cid, str(temp))
        asset.text_asset.text = value
        operations.append(op)
        text_assets.append((asset.resource_name, field_type))
        temp -= 1

    for name, (field_type, _, _, _) in _TEXTS.items():
        for value in changes.get(name) or []:
            new_text(value, field_type)
    business_path = ""
    if changes.get("business_name"):
        op = client.get_type("MutateOperation")
        asset = op.asset_operation.create
        asset.resource_name = business_path = service.asset_path(cid, str(temp))
        asset.text_asset.text = changes["business_name"]
        operations.append(op)
        temp -= 1
    video_assets = []
    for video_id in changes.get("youtube_video_ids") or []:
        op = client.get_type("MutateOperation")
        asset = op.asset_operation.create
        asset.resource_name = service.asset_path(cid, str(temp))
        asset.youtube_video_asset.youtube_video_id = video_id
        operations.append(op)
        video_assets.append(asset.resource_name)
        temp -= 1

    has_assets = bool(text_assets or business_path)

    op = client.get_type("MutateOperation")
    campaign = op.campaign_operation.create
    campaign.resource_name = campaign_path
    campaign.name = changes["campaign_name"]
    campaign.campaign_budget = budget_path
    campaign.status = client.enums.CampaignStatusEnum.PAUSED
    campaign.advertising_channel_type = client.enums.AdvertisingChannelTypeEnum.PERFORMANCE_MAX
    if changes["bidding_strategy"] == "MAXIMIZE_CONVERSION_VALUE":
        campaign._pb.maximize_conversion_value.SetInParent()
        if changes.get("target_roas"):
            campaign.maximize_conversion_value.target_roas = float(changes["target_roas"])
    else:
        campaign._pb.maximize_conversions.SetInParent()
        if changes.get("target_cpa"):
            campaign.maximize_conversions.target_cpa_micros = to_micros(changes["target_cpa"])
    if changes.get("start_date"):
        campaign.start_date_time = f"{changes['start_date']} 00:00:00"
    if changes.get("end_date"):
        campaign.end_date_time = f"{changes['end_date']} 23:59:59"
    campaign.contains_eu_political_advertising = (
        client.enums.EuPoliticalAdvertisingStatusEnum.DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING
    )
    if changes.get("merchant_id"):
        campaign.shopping_setting.merchant_id = int(changes["merchant_id"])
        if changes.get("feed_label"):
            campaign.shopping_setting.feed_label = changes["feed_label"]
    if has_assets:
        # Brand guidelines are on for new campaigns anyway; saying so keeps the
        # request and the campaign-level brand links below in step.
        campaign.brand_guidelines_enabled = True
        automation = client.enums.AssetAutomationTypeEnum
        status = client.enums.AssetAutomationStatusEnum
        for kind, wanted in (
            (automation.FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION, changes.get("final_url_expansion")),
            (automation.TEXT_ASSET_AUTOMATION, changes.get("text_customization")),
        ):
            setting = client.get_type("Campaign").AssetAutomationSetting()
            setting.asset_automation_type = kind
            setting.asset_automation_status = status.OPTED_IN if wanted else status.OPTED_OUT
            campaign.asset_automation_settings.append(setting)
    operations.append(op)

    images = changes.get("images") or {}

    def image_paths(name: str) -> list[str]:
        return [service.asset_path(cid, row["asset_id"]) for row in images.get(name) or []]

    def campaign_link(asset_path: str, field_type: str) -> None:
        op = client.get_type("MutateOperation")
        link = op.campaign_asset_operation.create
        link.campaign = campaign_path
        link.asset = asset_path
        link.field_type = getattr(fields, field_type)
        operations.append(op)

    if has_assets:
        campaign_link(business_path, "BUSINESS_NAME")
        for path in image_paths("logo_asset_ids"):
            campaign_link(path, "LOGO")
        for path in image_paths("landscape_logo_asset_ids"):
            campaign_link(path, "LANDSCAPE_LOGO")

    for geo_id in changes.get("geo_target_ids") or []:
        op = client.get_type("MutateOperation")
        criterion = op.campaign_criterion_operation.create
        criterion.campaign = campaign_path
        criterion.location.geo_target_constant = f"geoTargetConstants/{geo_id}"
        operations.append(op)
    for language_id in changes.get("language_ids") or []:
        op = client.get_type("MutateOperation")
        criterion = op.campaign_criterion_operation.create
        criterion.campaign = campaign_path
        criterion.language.language_constant = f"languageConstants/{language_id}"
        operations.append(op)

    op = client.get_type("MutateOperation")
    group = op.asset_group_operation.create
    group.resource_name = group_path
    group.name = changes["asset_group_name"]
    group.campaign = campaign_path
    if changes.get("final_url"):
        group.final_urls.append(changes["final_url"])
    operations.append(op)

    def group_link(asset_path: str, field_type: str) -> None:
        op = client.get_type("MutateOperation")
        link = op.asset_group_asset_operation.create
        link.asset_group = group_path
        link.asset = asset_path
        link.field_type = getattr(fields, field_type)
        operations.append(op)

    for path, field_type in text_assets:
        group_link(path, field_type)
    for name, (field_type, *_rest) in _IMAGES.items():
        if field_type in _BRAND_FIELDS:
            continue
        for path in image_paths(name):
            group_link(path, field_type)
    for path in video_assets:
        group_link(path, "YOUTUBE_VIDEO")

    if changes.get("merchant_id"):
        op = client.get_type("MutateOperation")
        root = op.asset_group_listing_group_filter_operation.create
        root.resource_name = service.asset_group_listing_group_filter_path(cid, _ASSET_GROUP, _LISTING_ROOT)
        root.asset_group = group_path
        root.type_ = client.enums.ListingGroupFilterTypeEnum.UNIT_INCLUDED
        root.listing_source = client.enums.ListingGroupFilterListingSourceEnum.SHOPPING
        operations.append(op)

    for theme in changes.get("search_themes") or []:
        op = client.get_type("MutateOperation")
        signal = op.asset_group_signal_operation.create
        signal.asset_group = group_path
        signal.search_theme.text = theme
        operations.append(op)

    return operations


def apply_create_pmax_campaign(client: object, cid: str, changes: dict) -> dict:
    service = client.get_service("GoogleAdsService")
    response = service.mutate(customer_id=cid, mutate_operations=build_pmax_operations(client, cid, changes))

    def created(field: str, part: str) -> str | None:
        for result in getattr(response, "mutate_operation_responses", None) or []:
            name = getattr(getattr(result, field, None), "resource_name", "") or ""
            if part in name:
                return name
        return None

    campaign = created("campaign_result", "/campaigns/")
    asset_group = created("asset_group_result", "/assetGroups/")
    return {
        "campaign": campaign,
        "campaign_id": campaign.rsplit("/", 1)[-1] if campaign else None,
        "asset_group": asset_group,
        "asset_group_id": asset_group.rsplit("/", 1)[-1] if asset_group else None,
        "status": "PAUSED",
        "next_steps": (
            "Google reviews the assets before they serve (get_pmax_assets shows their status). "
            "Add an audience signal with draft_asset_group_signals if you have one, check "
            "conversion tracking, then enable the campaign with enable_entity(entity_type='campaign')."
        ),
    }
