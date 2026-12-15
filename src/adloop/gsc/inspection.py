"""Search Console URL Inspection: index status of one URL or a short list.

Uses ``urlInspection.index.inspect`` (Search Console API v1), which reports
what Google has *indexed* for a URL: verdict, coverage state, robots.txt and
noindex blocks, fetch result, last crawl, the Google-selected vs declared
canonical, the sitemaps that list it and the rich results found. It is the
same data as the URL Inspection tool in the Search Console UI. It does not
run a live test and never requests indexing (the API has no such call).

Quota (per property): 2,000 inspections a day and 600 a minute, so the batch
tool caps a call at :data:`MAX_BATCH_URLS` URLs and stops on the first quota
error instead of burning the rest of the day's allowance. An error that would
hit every URL (401, 403, or no HTTP answer at all) is raised, not listed once
per URL.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

# One inspection takes a second or more and they run one after another, so the
# cap keeps a full batch inside the call timeouts MCP clients use.
MAX_BATCH_URLS = 25

# indexStatusResult enums that mean "Google will not index this".
_NOINDEX_STATES = frozenset({"BLOCKED_BY_META_TAG", "BLOCKED_BY_HTTP_HEADER"})
_FETCH_OK = frozenset({"SUCCESSFUL", "PAGE_FETCH_STATE_UNSPECIFIED", None, ""})

# Issue codes, in the order they are reported. Each maps to the sentence the
# batch tool groups URLs under.
ISSUE_LABELS: dict[str, str] = {
    "not_indexed": "Not indexed (verdict is not PASS)",
    "alternate_page": (
        "Not indexed by design: an alternate of a canonical page (URL parameters "
        "such as UTM tags, or a variant); fine when the canonical is indexed"
    ),
    "blocked_by_robots_txt": "Blocked by robots.txt",
    "noindex": "Excluded by a noindex meta tag or X-Robots-Tag header",
    "fetch_error": "Google could not fetch the page (4xx, 5xx, soft 404, redirect error, ...)",
    "never_crawled": "Google has no crawl of this URL",
    "canonical_mismatch": "Google chose a different canonical than the page declares",
    "rich_result_errors": "Rich result markup has errors",
}


def _rich_results(ir: dict) -> dict | None:
    rich = ir.get("richResultsResult")
    if not rich:
        return None
    types = []
    for detected in rich.get("detectedItems", []) or []:
        issues = [
            {"message": issue.get("issueMessage"), "severity": issue.get("severity")}
            for item in detected.get("items", []) or []
            for issue in item.get("issues", []) or []
        ]
        types.append({
            "type": detected.get("richResultType"),
            "items": len(detected.get("items", []) or []),
            "issues": issues,
        })
    return {"verdict": rich.get("verdict"), "types": types}


def summarize(url: str, response: dict) -> dict[str, Any]:
    """Flatten an inspect() response into the fields people act on."""
    ir = response.get("inspectionResult", {}) or {}
    idx = ir.get("indexStatusResult", {}) or {}
    entry: dict[str, Any] = {
        "url": url,
        "verdict": idx.get("verdict"),
        "coverage_state": idx.get("coverageState"),
        "indexing_state": idx.get("indexingState"),
        "robots_txt_state": idx.get("robotsTxtState"),
        "page_fetch_state": idx.get("pageFetchState"),
        "last_crawl_time": idx.get("lastCrawlTime"),
        "crawled_as": idx.get("crawledAs"),
        "google_canonical": idx.get("googleCanonical"),
        "user_canonical": idx.get("userCanonical"),
        "sitemaps": idx.get("sitemap", []) or [],
        "referring_urls": idx.get("referringUrls", []) or [],
        "inspection_link": ir.get("inspectionResultLink"),
    }
    rich = _rich_results(ir)
    if rich:
        entry["rich_results"] = rich
    entry["issues"] = issues_of(entry)
    return entry


def issues_of(entry: dict) -> list[str]:
    """Issue codes (see :data:`ISSUE_LABELS`) for one summarized URL.

    ``alternate_page`` is read from the English ``coverageState``. The API
    translates that text when a ``languageCode`` is sent and has no enum for
    it, so in another language an alternate page reads as ``not_indexed``.
    """
    from adloop.gsc.common import comparable_url

    issues: list[str] = []
    if entry.get("verdict") not in ("PASS", None):
        # Search Console lists "Alternate page with proper canonical tag" among
        # the not-indexed reasons, but it is how a variant URL should behave.
        alternate = (entry.get("coverage_state") or "").startswith("Alternate page with proper")
        issues.append("alternate_page" if alternate else "not_indexed")
    if entry.get("robots_txt_state") == "DISALLOWED":
        issues.append("blocked_by_robots_txt")
    if entry.get("indexing_state") in _NOINDEX_STATES:
        issues.append("noindex")
    if entry.get("page_fetch_state") not in _FETCH_OK:
        issues.append("fetch_error")
    if not entry.get("last_crawl_time") and entry.get("verdict") != "PASS":
        issues.append("never_crawled")
    google, declared = entry.get("google_canonical"), entry.get("user_canonical")
    # https://example.com and https://example.com/ are the same canonical.
    if google and declared and (comparable_url(google) or google) != (
        comparable_url(declared) or declared
    ):
        issues.append("canonical_mismatch")
    rich = entry.get("rich_results") or {}
    if any(
        issue.get("severity") == "ERROR"
        for t in rich.get("types", [])
        for issue in t.get("issues", [])
    ):
        issues.append("rich_result_errors")
    return issues


def _insights(entry: dict) -> list[str]:
    insights: list[str] = []
    issues = entry["issues"]
    state = entry.get("coverage_state") or "unknown"
    if not issues:
        insights.append(f"Indexed: {state}.")
    if "blocked_by_robots_txt" in issues:
        insights.append(
            "robots.txt blocks Google from crawling this URL. Remove the "
            "Disallow rule if the page should rank; note that a blocked page "
            "can still be indexed from links, without its content."
        )
    if "noindex" in issues:
        insights.append(
            f"The page tells Google not to index it ({entry.get('indexing_state')}). "
            "Remove the noindex if the page should appear in search."
        )
    if "fetch_error" in issues:
        insights.append(
            f"Google's last fetch failed: {entry.get('page_fetch_state')}. "
            "Check the page returns 200 to Googlebot."
        )
    if "canonical_mismatch" in issues:
        insights.append(
            f"Google indexes {entry.get('google_canonical')} as the canonical, "
            f"not the declared {entry.get('user_canonical')}. Clicks and "
            "impressions are reported on Google's choice; check for duplicate "
            "content, redirects or a wrong rel=canonical."
        )
    if "never_crawled" in issues:
        insights.append(
            "Google has no crawl of this URL. If it should be indexed, make sure "
            "it is linked internally and listed in a submitted sitemap."
        )
    elif "not_indexed" in issues and len(issues) == 1:
        insights.append(
            f"Not indexed: {state}. Crawled but not indexed is usually a "
            "content quality or duplication signal, not a technical block."
        )
    if "rich_result_errors" in issues:
        insights.append(
            "Structured data has errors, so the page loses its rich result. "
            "The rich_results field lists them."
        )
    if entry.get("verdict") == "PASS" and not entry.get("sitemaps"):
        insights.append(
            "No submitted sitemap lists this URL. That does not stop indexing, "
            "but a sitemap helps Google find updates."
        )
    insights.append(
        "This is Google's indexed state, not a live test; changes made since "
        "the last crawl show up after the next one."
    )
    return insights


def _inspect(client, site_url: str, url: str, language_code: str) -> dict:
    body = {"inspectionUrl": url, "siteUrl": site_url}
    if language_code:
        body["languageCode"] = language_code
    return client.urlInspection().index().inspect(body=body).execute()


def inspect_gsc_url(
    config: AdLoopConfig,
    *,
    url: str,
    site_url: str = "",
    language_code: str = "",
) -> dict:
    """Inspect one URL's index status in Search Console."""
    from adloop.gsc.client import get_gsc_client
    from adloop.gsc.common import property_mismatch_error, resolve_site, url_in_property

    site_url, error = resolve_site(config, site_url, needs_pages=True)
    if error:
        return error
    url = (url or "").strip()
    if not url:
        return {"error": "url is required: the full page URL, e.g. https://example.com/pricing"}
    if not url_in_property(url, site_url):
        return property_mismatch_error(url, site_url)

    client = get_gsc_client(config)
    entry = summarize(url, _inspect(client, site_url, url, language_code))
    return {"site_url": site_url, **entry, "insights": _insights(entry)}


def check_gsc_indexing(
    config: AdLoopConfig,
    *,
    urls: list[str],
    site_url: str = "",
    language_code: str = "",
) -> dict:
    """Inspect up to MAX_BATCH_URLS URLs and group them by issue."""
    from adloop.gsc.client import get_gsc_client
    from adloop.gsc.common import http_status, resolve_site, url_in_property

    site_url, error = resolve_site(config, site_url, needs_pages=True)
    if error:
        return error

    seen: set[str] = set()
    unique: list[str] = []
    for raw in urls or []:
        url = str(raw).strip()
        if url and url not in seen:
            seen.add(url)
            unique.append(url)
    if not unique:
        return {"error": "urls is required: a list of full page URLs."}
    if len(unique) > MAX_BATCH_URLS:
        return {
            "error": (
                f"{len(unique)} URLs given; inspect at most {MAX_BATCH_URLS} per "
                "call. Search Console allows 2,000 inspections a day and 600 a "
                "minute per property, so split the list and prioritise the "
                "pages that matter (top landing pages, pages that lost clicks)."
            )
        }
    outside = [u for u in unique if not url_in_property(u, site_url)]
    if outside:
        return {
            "error": (
                f"{len(outside)} URL(s) are not part of the property '{site_url}'. "
                "Use the property that covers them (see list_gsc_sites)."
            ),
            "outside_property": outside,
        }

    client = get_gsc_client(config)
    results: list[dict] = []
    errors: list[dict] = []
    not_inspected: list[str] = []
    for position, url in enumerate(unique):
        try:
            response = _inspect(client, site_url, url, language_code)
        except Exception as exc:
            status = http_status(exc)
            if status is None or status in (401, 403):
                # An expired token, a missing scope, no access to the property
                # or no connection: the same for every URL, and the server's
                # error handling turns it into what to do about it.
                raise
            if status == 429:
                # Quota: every further call fails too. Stop and say which
                # URLs were not checked rather than reporting them as errors.
                not_inspected = unique[position:]
                break
            errors.append({"url": url, "error": str(exc)[:300]})
            continue
        entry = summarize(url, response)
        results.append({
            key: entry[key]
            for key in (
                "url", "verdict", "coverage_state", "page_fetch_state",
                "last_crawl_time", "google_canonical", "user_canonical", "issues",
            )
        })

    by_verdict: dict[str, int] = {}
    by_coverage_state: dict[str, int] = {}
    grouped: dict[str, list[str]] = {}
    for entry in results:
        by_verdict[str(entry["verdict"])] = by_verdict.get(str(entry["verdict"]), 0) + 1
        state = str(entry["coverage_state"])
        by_coverage_state[state] = by_coverage_state.get(state, 0) + 1
        for code in entry["issues"]:
            grouped.setdefault(code, []).append(entry["url"])

    issues = [
        {"issue": code, "description": ISSUE_LABELS[code], "urls": grouped[code]}
        for code in ISSUE_LABELS
        if code in grouped
    ]
    healthy = sum(1 for e in results if not e["issues"])

    insights: list[str] = []
    if results:
        insights.append(
            f"{healthy} of {len(results)} inspected URL(s) are indexed without issues."
        )
    for group in issues:
        insights.append(f"{group['description']}: {len(group['urls'])} URL(s).")
    if not_inspected:
        insights.append(
            f"Search Console's inspection quota ran out; {len(not_inspected)} "
            "URL(s) were not inspected. The quota resets daily (2,000 per "
            "property) and per minute (600)."
        )
    if issues:
        insights.append(
            "inspect_gsc_url shows the full detail for one URL, including "
            "referring pages, sitemaps and rich result issues."
        )

    payload: dict[str, Any] = {
        "site_url": site_url,
        "inspected": len(results),
        "by_verdict": by_verdict,
        "by_coverage_state": by_coverage_state,
        "issues": issues,
        "results": results,
        "insights": insights,
    }
    if errors:
        payload["errors"] = errors
    if not_inspected:
        payload["not_inspected"] = not_inspected
    return payload
