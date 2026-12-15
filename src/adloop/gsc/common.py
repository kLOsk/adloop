"""Helpers shared by the Search Console tools."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig


CREATOR_PROFILE_PREFIX = "sc-creator-profile:"


def is_creator_profile(site_url: str) -> bool:
    """A creator profile property (a social profile such as an Instagram account).

    Search Console lists them next to websites; they have search performance
    data but no pages of their own, so sitemaps and URL Inspection reject them.
    """
    return site_url.startswith(CREATOR_PROFILE_PREFIX)


def resolve_site(
    config: AdLoopConfig, site_url: str, *, needs_pages: bool = False
) -> tuple[str, dict | None]:
    """The property to use, or an error dict when none is given or configured.

    ``needs_pages`` refuses creator profile properties up front for the tools
    that only work on websites (sitemaps, URL Inspection): the API answers
    them with a bare "invalid argument".
    """
    site_url = (site_url or "").strip() or config.gsc.site_url
    if site_url and needs_pages and is_creator_profile(site_url):
        return site_url, {
            "error": (
                f"'{site_url}' is a creator profile property (a social profile, "
                "not a website): Search Console has search performance data for "
                "it (run_gsc_report, compare_gsc_periods) but no sitemaps or URL "
                "Inspection. Use the website's property instead (see list_gsc_sites)."
            )
        }
    if site_url:
        return site_url, None
    from adloop.runtime import default_setting_hint

    return "", {
        "error": "site_url is required. Pass it as an argument (see "
                 "list_gsc_sites) or "
                 + default_setting_hint("gsc.site_url", "Settings → Google & accounts")
                 + "."
    }


_DEFAULT_PORTS = {"http": 80, "https": 443}


def comparable_url(url: str) -> str | None:
    """``url`` in the form used to compare prefixes, None when it is not a URL.

    Scheme and host are case-insensitive, a default port says nothing and an
    empty path is the root, so ``HTTPS://Example.com:443`` and
    ``https://example.com/`` are the same address. Path and query keep their
    case. Only for comparing: the API is sent the URL as the caller wrote it.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:  # a port that is not a number, an unclosed IPv6 host
        return None
    if parts.scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    if port is not None and port != _DEFAULT_PORTS[parts.scheme]:
        host = f"{host}:{port}"
    query = f"?{parts.query}" if parts.query else ""
    return f"{parts.scheme}://{host}{parts.path or '/'}{query}"


def url_in_property(url: str, site_url: str) -> bool:
    """Whether ``url`` belongs to the Search Console property ``site_url``.

    A URL-prefix property (``https://example.com/blog/``) covers URLs that
    start with it, scheme and host included, compared in the normalized form
    of :func:`comparable_url`. A domain property (``sc-domain:example.com``)
    covers every scheme and subdomain of the domain. The API rejects anything
    else with a bare 400 or 403, so the tools check first and say why.
    """
    comparable = comparable_url(url)
    if comparable is None:
        return False
    if site_url.startswith("sc-domain:"):
        domain = site_url[len("sc-domain:"):].strip().lower().rstrip(".")
        host = (urlsplit(url).hostname or "").rstrip(".")
        return host == domain or host.endswith("." + domain)
    prefix = comparable_url(site_url)
    return prefix is not None and comparable.startswith(prefix)


def property_mismatch_error(url: str, site_url: str, field: str = "url") -> dict:
    return {
        "error": (
            f"{field} '{url}' is not part of the Search Console property "
            f"'{site_url}'. Use the property that covers it (see list_gsc_sites): "
            "a URL-prefix property covers URLs starting with it, a domain "
            "property (sc-domain:) covers all its subdomains and protocols."
        )
    }


def http_status(exc: Exception) -> int | None:
    """The HTTP status of a googleapiclient HttpError, None for anything else."""
    resp = getattr(exc, "resp", None)
    status = getattr(resp, "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def to_int(value) -> int:
    """Search Console returns int64 counters as strings."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0
