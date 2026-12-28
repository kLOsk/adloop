"""Landing pages of single keywords in Google Ads.

A keyword with a final URL of its own (``ad_group_criterion.final_urls``)
sends its clicks there; without one, the ad's page applies. The most specific
address wins, and a keyword's final mobile URL wins over both on phones
(https://developers.google.com/google-ads/api/docs/ads/upgraded-urls/serving-url-rules).
Sitelinks and other assets keep their own addresses.

A new address therefore always takes a keyword's mobile address with it:
otherwise phones would keep going to the old page, unseen.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

OPERATION = "update_keyword_urls"
MAX_KEYWORDS = 100

# What the preview and the change log say when the ad's page applies.
_NO_PAGE = "none (the page of the ad applies)"

_KEYWORD_ID = re.compile(r"^(\d+)~(\d+)$")


def first_url(value: object) -> str:
    """The address in a ``final_urls`` field, which is a list that holds one."""
    if isinstance(value, str):
        return value
    return next((str(url) for url in value or [] if url), "")


def fill_keyword(client: object, criterion: object, keyword: dict) -> None:
    """Text, match type and landing page of a new keyword."""
    criterion.keyword.text = keyword["text"]
    criterion.keyword.match_type = getattr(
        client.enums.KeywordMatchTypeEnum, keyword["match_type"].upper()
    )
    if keyword.get("final_url"):
        criterion.final_urls.append(keyword["final_url"])


def check_pages(urls: list[str]) -> tuple[list[str], list[str]]:
    """(errors, warnings) for landing pages, each address checked once."""
    from concurrent.futures import ThreadPoolExecutor

    from adloop.ads import write

    unique = list(dict.fromkeys(url for url in urls if url))
    if not unique:
        return [], []
    errors: list[str] = []
    warnings: list[str] = []
    with ThreadPoolExecutor(max_workers=min(5, len(unique))) as pool:
        checks = list(pool.map(lambda url: write._validate_urls([url]), unique))
    for url, (bad, unsure) in zip(unique, checks):
        if bad.get(url):
            errors.append(f"final_url '{url}' is not reachable: {bad[url]}. Keywords MUST point to working URLs.")
        elif unsure.get(url):
            warnings.append(f"final_url '{url}': {unsure[url]}")
    return errors, warnings


def with_checked_pages(keywords: list[dict] | None) -> tuple[list[dict], list[str], list[str]]:
    """New keywords with their landing pages cleaned up and checked: (keywords, errors, warnings)."""
    cleaned: list[dict] = []
    errors: list[str] = []
    for index, keyword in enumerate(keywords or [], start=1):
        if not isinstance(keyword, dict) or "final_url" not in keyword:
            cleaned.append(keyword)
            continue
        url = keyword["final_url"]
        rest = {key: value for key, value in keyword.items() if key != "final_url"}
        if url is not None and not isinstance(url, str):
            errors.append(f"Keyword {index}: final_url must be a single address")
        elif (url or "").strip():
            rest["final_url"] = url.strip()
        cleaned.append(rest)
    if errors:
        return cleaned, errors, []
    errors, warnings = check_pages([k.get("final_url", "") for k in cleaned if isinstance(k, dict)])
    return cleaned, errors, warnings


def _host(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host.removeprefix("www.")


def _same_site(a: str, b: str) -> bool:
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def other_site_warnings(config: AdLoopConfig, customer_id: str, pages: dict[str, list[str]]) -> list[str]:
    """A hint when a keyword leads to another website than the ads of its ad group.

    ``pages`` maps ad group ID to the new addresses. Only a hint, so a failed
    read is no reason to refuse the draft.
    """
    from adloop.ads.gaql import execute_query

    groups = sorted(group for group, urls in pages.items() if urls and str(group).isdigit())
    if not groups:
        return []
    try:
        rows = execute_query(config, customer_id, (
            "SELECT ad_group.id, ad_group.name, ad_group_ad.ad.final_urls FROM ad_group_ad "
            f"WHERE ad_group.id IN ({', '.join(groups)}) AND ad_group_ad.status != 'REMOVED'"
        ))
    except Exception:  # noqa: BLE001
        return []
    ads: dict[str, set[str]] = {}
    names: dict[str, str] = {}
    for row in rows:
        group = str(row.get("ad_group.id") or "")
        names[group] = row.get("ad_group.name") or group
        if host := _host(first_url(row.get("ad_group_ad.ad.final_urls"))):
            ads.setdefault(group, set()).add(host)
    warnings = []
    for group in groups:
        hosts = ads.get(group)
        for new in sorted({_host(url) for url in pages[group]}):
            if hosts and not any(_same_site(new, host) for host in hosts):
                warnings.append(
                    f"{new} is another website than the ads of ad group '{names[group]}' lead to "
                    f"({', '.join(sorted(hosts))}). Check that this is intended."
                )
    return warnings


# ---------------------------------------------------------------------------
# Existing keywords
# ---------------------------------------------------------------------------


def _wanted(urls: list | None) -> tuple[list[dict], list[str]]:
    if not urls:
        return [], ["urls needs at least one {\"keyword_id\", \"final_url\"} entry"]
    if len(urls) > MAX_KEYWORDS:
        return [], [f"At most {MAX_KEYWORDS} keywords per change, got {len(urls)}"]
    wanted: list[dict] = []
    errors: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(urls, start=1):
        if not isinstance(item, dict) or "final_url" not in item:
            # Without the key it is unclear whether the page should be removed.
            errors.append(f"urls[{index}] must be an object with keyword_id and final_url (\"\" removes it)")
            continue
        keyword_id = str(item.get("keyword_id") or "").strip()
        url = item["final_url"]
        if not _KEYWORD_ID.match(keyword_id):
            errors.append(
                f"urls[{index}]: keyword_id must look like <ad group id>~<keyword id> "
                f"(as get_keyword_bids returns it), got '{keyword_id}'"
            )
        elif keyword_id in seen:
            errors.append(f"urls[{index}]: keyword {keyword_id} is listed twice")
        elif url is not None and not isinstance(url, str):
            errors.append(f"urls[{index}]: final_url must be a single address")
        else:
            seen.add(keyword_id)
            wanted.append({"keyword_id": keyword_id, "final_url": (url or "").strip()})
    return wanted, errors


def _criteria_filter(keyword_ids: list[str]) -> str:
    groups = sorted({k.split("~")[0] for k in keyword_ids})
    criteria = sorted({k.split("~")[1] for k in keyword_ids})
    return (
        "ad_group_criterion.type = 'KEYWORD' AND ad_group_criterion.negative = FALSE "
        "AND ad_group_criterion.status != 'REMOVED' "
        f"AND ad_group.id IN ({', '.join(groups)}) "
        f"AND ad_group_criterion.criterion_id IN ({', '.join(criteria)})"
    )


def update_keyword_urls(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    urls: list | None = None,
) -> dict:
    """Draft landing pages for existing keywords: returns a PREVIEW."""
    from adloop.ads.gaql import execute_query
    from adloop.safety.guards import blocked_operation_error, store_draft
    from adloop.safety.preview import ChangePlan

    if blocked := blocked_operation_error(OPERATION, config.safety):
        return blocked
    wanted, errors = _wanted(urls)
    if errors:
        return {"error": "Validation failed", "details": errors}

    current = {
        f"{row.get('ad_group.id')}~{row.get('ad_group_criterion.criterion_id')}": row
        for row in execute_query(config, customer_id, (
            "SELECT ad_group_criterion.criterion_id, ad_group_criterion.keyword.text, "
            "ad_group_criterion.keyword.match_type, ad_group_criterion.status, "
            "ad_group_criterion.final_urls, ad_group_criterion.final_mobile_urls, "
            "ad_group.id, ad_group.name, campaign.name FROM ad_group_criterion "
            f"WHERE {_criteria_filter([w['keyword_id'] for w in wanted])}"
        ))
    }
    rows: list[dict] = []
    payload: list[dict] = []
    unchanged: list[str] = []
    pages: dict[str, list[str]] = {}
    for item in wanted:
        keyword = current.get(item["keyword_id"])
        if keyword is None:
            errors.append(
                f"Keyword {item['keyword_id']} was not found (removed, a negative keyword, "
                "or not in this account). get_keyword_bids lists the keywords."
            )
            continue
        text = keyword.get("ad_group_criterion.keyword.text") or ""
        match_type = keyword.get("ad_group_criterion.keyword.match_type") or ""
        now = first_url(keyword.get("ad_group_criterion.final_urls"))
        mobile = first_url(keyword.get("ad_group_criterion.final_mobile_urls"))
        new = item["final_url"]
        if new == now and not mobile:
            unchanged.append(f"\"{text}\" ({match_type.lower()}, {keyword.get('ad_group.name')}): "
                             + ("already leads there; left out." if new else "has no page of its own; left out."))
            continue
        row = {
            "keyword": text,
            "match_type": match_type,
            "ad_group_name": keyword.get("ad_group.name") or "",
            "campaign_name": keyword.get("campaign.name") or "",
            "current_final_url": now or _NO_PAGE,
            "final_url": new or _NO_PAGE,
            "keyword_id": item["keyword_id"],
        }
        if mobile:
            row["current_final_mobile_url"] = mobile
            row["note"] = "The separate address for phones is removed too, so phones go to the same page."
        if keyword.get("ad_group_criterion.status") != "ENABLED":
            row["status"] = keyword.get("ad_group_criterion.status") or ""
        rows.append(row)
        payload.append({
            "keyword_id": item["keyword_id"], "final_url": new,
            "expected_final_url": now, "expected_mobile_url": mobile,
        })
        if new:
            pages.setdefault(item["keyword_id"].split("~")[0], []).append(new)
    if errors:
        return {"error": "Validation failed", "details": errors}
    if not rows:
        return {
            "status": "NO_CHANGE",
            "message": "Every keyword already has the requested landing page.",
            "details": unchanged,
        }

    errors, warnings = check_pages([p["final_url"] for p in payload])
    if errors:
        return {"error": "URL validation failed", "details": errors}
    warnings += other_site_warnings(config, customer_id, pages) + unchanged

    plan = ChangePlan(
        operation=OPERATION,
        entity_type="keyword",
        entity_id=",".join(p["keyword_id"] for p in payload),
        customer_id=customer_id,
        changes={
            "keywords": rows,
            "count": len(rows),
            "campaign_name": ", ".join(sorted({r["campaign_name"] for r in rows})),
        },
        apply_only_payload={"urls": payload},
    )
    return store_draft(plan, warnings=warnings or None)


def apply_keyword_urls(client: object, cid: str, changes: dict) -> dict:
    """Set the planned landing pages in one request, after re-reading them."""
    from google.protobuf import field_mask_pb2

    urls = changes.get("urls") or []
    if not urls:
        raise ValueError("The plan carries no landing pages; draft the change again.")
    query = (
        "SELECT ad_group.id, ad_group_criterion.criterion_id, ad_group_criterion.final_urls, "
        "ad_group_criterion.final_mobile_urls FROM ad_group_criterion "
        f"WHERE {_criteria_filter([u['keyword_id'] for u in urls])}"
    )
    current = {
        f"{row.ad_group.id}~{row.ad_group_criterion.criterion_id}": (
            first_url(row.ad_group_criterion.final_urls), first_url(row.ad_group_criterion.final_mobile_urls)
        )
        for row in client.get_service("GoogleAdsService").search(customer_id=cid, query=query)
    }
    changed = [
        u["keyword_id"] for u in urls
        if current.get(u["keyword_id"]) != (u.get("expected_final_url") or "", u.get("expected_mobile_url") or "")
    ]
    if changed:
        raise ValueError(
            "The landing pages of these keywords changed in Google Ads after the preview (or the "
            f"keyword is gone): {', '.join(changed)}. Nothing was changed; draft again."
        )

    operations = []
    for url in urls:
        operation = client.get_type("AdGroupCriterionOperation")
        operation.update.resource_name = f"customers/{cid}/adGroupCriteria/{url['keyword_id']}"
        if url["final_url"]:
            operation.update.final_urls.append(url["final_url"])
        # A path in the mask without a value clears the field.
        paths = ["final_urls", "final_mobile_urls"] if url.get("expected_mobile_url") else ["final_urls"]
        operation.update_mask.CopyFrom(field_mask_pb2.FieldMask(paths=paths))
        operations.append(operation)
    response = client.get_service("AdGroupCriterionService").mutate_ad_group_criteria(
        customer_id=cid, operations=operations
    )
    updated = [result.resource_name for result in response.results]
    return {"updated": updated, "updated_count": len(updated)}
