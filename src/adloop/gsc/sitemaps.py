"""Search Console sitemap reads: what was submitted and how Google read it."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

# A sitemap Google has not downloaded for this long is worth a look: either
# it stopped changing (fine) or Google stopped reading it (not fine).
STALE_DOWNLOAD_DAYS = 30


def format_sitemap(raw: dict) -> dict[str, Any]:
    from adloop.gsc.common import to_int

    return {
        "path": raw.get("path"),
        "type": raw.get("type"),
        "is_index": bool(raw.get("isSitemapsIndex")),
        "is_pending": bool(raw.get("isPending")),
        "last_submitted": raw.get("lastSubmitted"),
        "last_downloaded": raw.get("lastDownloaded"),
        "errors": to_int(raw.get("errors")),
        "warnings": to_int(raw.get("warnings")),
        # contents[].indexed is deprecated and always 0; only submitted is kept.
        "contents": [
            {"type": c.get("type"), "submitted": to_int(c.get("submitted"))}
            for c in raw.get("contents", []) or []
        ],
    }


def _days_since(timestamp: str | None) -> int | None:
    if not timestamp:
        return None
    try:
        when = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).days


def sitemap_insights(sitemaps: list[dict]) -> list[str]:
    insights: list[str] = []
    for s in sitemaps:
        path = s["path"]
        if s["errors"]:
            insights.append(
                f"{path}: {s['errors']} error(s). Google may skip URLs or the whole "
                "file; open it in Search Console → Sitemaps for the details."
            )
        if s["warnings"]:
            insights.append(f"{path}: {s['warnings']} warning(s).")
        if s["is_pending"]:
            insights.append(f"{path}: Google has not processed it yet (pending).")
        if not s["last_downloaded"]:
            insights.append(f"{path}: Google has never downloaded it.")
        else:
            age = _days_since(s["last_downloaded"])
            if age is not None and age > STALE_DOWNLOAD_DAYS:
                insights.append(
                    f"{path}: last downloaded {age} days ago. If the site changed "
                    "since, check the file is reachable and resubmit it."
                )
    return insights


def list_gsc_sitemaps(
    config: AdLoopConfig,
    *,
    site_url: str = "",
    sitemap_index: str = "",
) -> dict:
    """List the sitemaps submitted for a property (or listed in a sitemap index)."""
    from adloop.gsc.client import get_gsc_client
    from adloop.gsc.common import resolve_site

    site_url, error = resolve_site(config, site_url, needs_pages=True)
    if error:
        return error

    sitemap_index = (sitemap_index or "").strip()
    kwargs: dict[str, str] = {"siteUrl": site_url}
    if sitemap_index:
        kwargs["sitemapIndex"] = sitemap_index
    response = get_gsc_client(config).sitemaps().list(**kwargs).execute()
    sitemaps = [format_sitemap(s) for s in response.get("sitemap", []) or []]

    insights = sitemap_insights(sitemaps)
    if not sitemaps:
        insights.append(
            "No sitemaps are submitted for this property in Search Console. "
            "Google may still read one from robots.txt, but Search Console "
            "reports nothing about it until it is submitted."
            if not sitemap_index
            else "This sitemap index lists no sitemaps."
        )
    elif not any(s["errors"] or s["warnings"] or s["is_pending"] for s in sitemaps):
        insights.append("Every listed sitemap was read without errors or warnings.")

    payload: dict[str, Any] = {
        "site_url": site_url,
        "sitemaps": sitemaps,
        "total": len(sitemaps),
        # An index reports the URLs of all its child sitemaps, so its count
        # is the one to add up. A child also submitted on its own would be
        # counted twice; say so rather than guess which children it covers.
        "submitted_urls": sum(c["submitted"] for s in sitemaps for c in s["contents"]),
        "insights": insights,
    }
    if any(s["is_index"] for s in sitemaps) and not all(s["is_index"] for s in sitemaps):
        payload["notes"] = [
            "submitted_urls adds up every listed sitemap: a sitemap that is "
            "also a child of a listed index is counted twice."
        ]
    if sitemap_index:
        payload["sitemap_index"] = sitemap_index
    return payload


def get_gsc_sitemap(
    config: AdLoopConfig,
    *,
    sitemap_url: str,
    site_url: str = "",
) -> dict:
    """Status of one submitted sitemap."""
    from adloop.gsc.client import get_gsc_client
    from adloop.gsc.common import http_status, resolve_site

    site_url, error = resolve_site(config, site_url, needs_pages=True)
    if error:
        return error
    sitemap_url = (sitemap_url or "").strip()
    if not sitemap_url:
        return {"error": "sitemap_url is required (see list_gsc_sitemaps)."}

    try:
        raw = (
            get_gsc_client(config)
            .sitemaps()
            .get(siteUrl=site_url, feedpath=sitemap_url)
            .execute()
        )
    except Exception as exc:
        if http_status(exc) == 404:
            return {
                "error": (
                    f"'{sitemap_url}' is not submitted for '{site_url}'. "
                    "list_gsc_sitemaps shows the submitted ones; "
                    "draft_gsc_sitemap submits a new one."
                )
            }
        raise
    sitemap = format_sitemap(raw)
    insights = sitemap_insights([sitemap])
    if sitemap["is_index"]:
        insights.append(
            "This is a sitemap index: list_gsc_sitemaps with sitemap_index set "
            "to it shows the sitemaps inside."
        )
    if not insights:
        insights.append("Google read this sitemap without errors or warnings.")
    return {"site_url": site_url, **sitemap, "insights": insights}
