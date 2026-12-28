"""Google Ads write tools — all behind the safety layer.

Every write tool returns a preview/plan. Nothing executes until
``confirm_and_apply`` is called with the plan ID.
"""

from __future__ import annotations

import hashlib
import logging
import re
import struct
from pathlib import Path, PurePath, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

_logger = logging.getLogger(__name__)

_VALID_IMAGE_MIME_TYPES = {
    "image/gif": "IMAGE_GIF",
    "image/jpeg": "IMAGE_JPEG",
    "image/png": "IMAGE_PNG",
}

_VALID_HEADLINE_PINS = {"HEADLINE_1", "HEADLINE_2", "HEADLINE_3"}
_VALID_DESCRIPTION_PINS = {"DESCRIPTION_1", "DESCRIPTION_2"}

# Insertion tags Google expands at serve time. Only the default text after
# the colon counts toward the 30/90 character caps, e.g.
# "{KeyWord:Clogged Drain Service}" is 21 characters, not 31. Written with
# spaces ("{ KeyWord : x }") it is not a tag and counts as plain text.
_INSERTION_TAG_RE = re.compile(r"\{(keyword|location\([a-z]+\)):([^{}]*)\}", re.IGNORECASE)
_BARE_INSERTION_TAG_RE = re.compile(r"\{(keyword|location\([a-z]+\))\}", re.IGNORECASE)
# Countdowns render as text such as "5 days" or "12 hours"; Google's guidance
# is to allow 8 characters for them. Anything not in this exact form is not a
# countdown and counts as plain text.
_COUNTDOWN_TAG_RE = re.compile(
    r"\{(?:GLOBAL_)?COUNTDOWN\(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:,\d+)?\)\}"
)
_COUNTDOWN_RENDERED_LENGTH = 8


def _counted_length(text: str) -> int:
    """Length Google checks against the cap.

    Insertion tags count as their default text, a countdown as the 8
    characters Google says to leave room for.
    """
    text = _COUNTDOWN_TAG_RE.sub("x" * _COUNTDOWN_RENDERED_LENGTH, text)
    return len(_INSERTION_TAG_RE.sub(lambda m: m.group(2), text))


def _insertion_tag_errors(label: str, text: str) -> list[str]:
    """RSA keyword/location insertion needs default text, e.g. {KeyWord:Drain Cleaning}."""
    missing = _BARE_INSERTION_TAG_RE.search(text) or any(
        not m.group(2).strip() for m in _INSERTION_TAG_RE.finditer(text)
    )
    if missing:
        return [
            f"{label} uses an insertion tag without default text: '{text}'. "
            "Default text after a colon is required, e.g. {KeyWord:Drain Cleaning}"
        ]
    return []


def _normalize_rsa_assets(items: list) -> list[dict]:
    """Accept str or {text, pinned_field?} dict entries; return list of dicts.

    Plain strings are treated as unpinned. Dict entries may include an optional
    ``pinned_field`` key whose value must be a valid pin slot for the asset
    role (validated by ``_validate_rsa``).
    """
    out: list[dict] = []
    for item in items:
        if isinstance(item, str):
            out.append({"text": item, "pinned_field": None})
        elif isinstance(item, dict):
            out.append(
                {
                    "text": item.get("text", ""),
                    "pinned_field": item.get("pinned_field"),
                }
            )
        else:
            raise ValueError(
                f"RSA asset entry must be str or dict, got {type(item).__name__}"
            )
    return out


# Demographic targeting — Google Ads exposes four demographic dimensions.
# By default, ads serve to all segments. Criteria added below either exclude
# (negative=True, the common case) or narrow targeting (negative=False).
_AGE_RANGE_TYPES = {
    "AGE_RANGE_18_24",
    "AGE_RANGE_25_34",
    "AGE_RANGE_35_44",
    "AGE_RANGE_45_54",
    "AGE_RANGE_55_64",
    "AGE_RANGE_65_UP",
    "AGE_RANGE_UNDETERMINED",
}

_GENDER_TYPES = {"FEMALE", "MALE", "UNDETERMINED"}

_PARENTAL_STATUS_TYPES = {"PARENT", "NOT_A_PARENT", "UNDETERMINED"}

# Income ranges are demographic PERCENTILES (top X% by income in supported
# countries), not currency buckets. Available primarily in US/AU/JP.
_INCOME_RANGE_TYPES = {
    "INCOME_RANGE_0_50",   # Lower 50%
    "INCOME_RANGE_50_60",  # 41-50%
    "INCOME_RANGE_60_70",  # 31-40%
    "INCOME_RANGE_70_80",  # 21-30%
    "INCOME_RANGE_80_90",  # 11-20%
    "INCOME_RANGE_90_UP",  # Top 10%
    "INCOME_RANGE_UNDETERMINED",
}

# Human-readable aliases → API enum. Lowercased keys; lookup uses .lower().
_AGE_RANGE_ALIASES = {
    "18-24": "AGE_RANGE_18_24",
    "25-34": "AGE_RANGE_25_34",
    "35-44": "AGE_RANGE_35_44",
    "45-54": "AGE_RANGE_45_54",
    "55-64": "AGE_RANGE_55_64",
    "65+": "AGE_RANGE_65_UP",
    "65-up": "AGE_RANGE_65_UP",
    "undetermined": "AGE_RANGE_UNDETERMINED",
    "unknown": "AGE_RANGE_UNDETERMINED",
}

_GENDER_ALIASES = {
    "female": "FEMALE",
    "f": "FEMALE",
    "male": "MALE",
    "m": "MALE",
    "undetermined": "UNDETERMINED",
    "unknown": "UNDETERMINED",
}

_PARENTAL_ALIASES = {
    "parent": "PARENT",
    "parents": "PARENT",
    "not_a_parent": "NOT_A_PARENT",
    "not-a-parent": "NOT_A_PARENT",
    "not a parent": "NOT_A_PARENT",
    "non-parent": "NOT_A_PARENT",
    "undetermined": "UNDETERMINED",
    "unknown": "UNDETERMINED",
}

_INCOME_ALIASES = {
    "lower-50": "INCOME_RANGE_0_50",
    "0-50": "INCOME_RANGE_0_50",
    "41-50": "INCOME_RANGE_50_60",
    "50-60": "INCOME_RANGE_50_60",
    "31-40": "INCOME_RANGE_60_70",
    "60-70": "INCOME_RANGE_60_70",
    "21-30": "INCOME_RANGE_70_80",
    "70-80": "INCOME_RANGE_70_80",
    "11-20": "INCOME_RANGE_80_90",
    "80-90": "INCOME_RANGE_80_90",
    "top-10": "INCOME_RANGE_90_UP",
    "top 10%": "INCOME_RANGE_90_UP",
    "90-up": "INCOME_RANGE_90_UP",
    "90+": "INCOME_RANGE_90_UP",
    "undetermined": "INCOME_RANGE_UNDETERMINED",
    "unknown": "INCOME_RANGE_UNDETERMINED",
}


def _normalize_demographic_values(
    values: list[str] | None,
    enum_set: set[str],
    alias_map: dict[str, str],
    dimension: str,
) -> tuple[list[str], list[str]]:
    """Map a user-supplied list to Google Ads enum strings.

    Returns (normalized_values, errors). Accepts either the canonical enum
    (case-insensitive) or a human-readable alias like '25-34' or 'female'.
    """
    if not values:
        return [], []

    normalized: list[str] = []
    errors: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            errors.append(f"{dimension}: values must be strings, got {type(raw).__name__}")
            continue
        candidate = raw.strip()
        if not candidate:
            continue
        upper = candidate.upper().replace(" ", "_").replace("-", "_")
        lower = candidate.lower()
        if upper in enum_set:
            api_value = upper
        elif lower in alias_map:
            api_value = alias_map[lower]
        else:
            errors.append(
                f"{dimension}: '{raw}' is not a valid value. "
                f"Use one of {sorted(enum_set)} or a human-readable alias."
            )
            continue
        if api_value in seen:
            continue
        seen.add(api_value)
        normalized.append(api_value)

    return normalized, errors


# ---------------------------------------------------------------------------
# URL validation — verify URLs exist before creating ads/sitelinks
# ---------------------------------------------------------------------------


def _ssrf_error(url: str) -> str | None:
    """Reject URLs that would make the validation fetch reach non-public hosts.

    User-supplied URLs are fetched from the machine running AdLoop; on a
    hosted multi-tenant server that request originates inside our network,
    so private/loopback/link-local/metadata targets must be refused. Ads
    pointing at such addresses could never serve anyway. Returns an error
    string, or None if the URL looks safe to fetch.

    This check is the readable refusal. What holds against a hostile DNS
    server (one answer for this check, another for the fetch) is the opener
    from ``_build_public_only_opener``: it resolves the name once more,
    refuses a non-public answer and connects to exactly that address.
    """
    import ipaddress
    import socket
    from urllib.parse import urlparse

    try:
        parsed = urlparse(url)
    except ValueError as e:
        return f"unparseable URL: {e}"

    if parsed.scheme not in ("http", "https"):
        return f"unsupported URL scheme '{parsed.scheme}' (only http/https)"

    host = parsed.hostname
    if not host:
        return "URL has no hostname"

    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addr_info = socket.getaddrinfo(host, None)
        except OSError as e:
            return f"hostname does not resolve: {e}"
        addresses = [
            ipaddress.ip_address(info[4][0]) for info in addr_info
        ]

    from adloop.ads.image_fetch import non_public_reason

    for addr in addresses:
        if non_public_reason(addr) is not None:
            return (
                f"URL resolves to a non-public address ({addr}) — "
                "refusing to fetch"
            )

    return None


def _pinned_connection_factory(scheme: str):
    """A connection class for urllib that dials only a checked, public address.

    urllib resolves the hostname when it connects, after any check made
    beforehand, so a DNS server can answer the check with a public address
    and the connection with an internal one (DNS rebinding). This factory
    resolves once, refuses a non-public answer and connects to that very
    address; the request keeps its Host header, and TLS still verifies the
    certificate against the hostname.
    """
    import urllib.error
    from urllib.parse import urlsplit

    from adloop.ads import image_fetch

    def connect(host, timeout=image_fetch.TIMEOUT_SECONDS, **kwargs):
        parts = urlsplit(f"//{host}")
        name = parts.hostname or host
        port = parts.port or (443 if scheme == "https" else 80)
        try:
            pinned_ip = image_fetch.resolve_public_address(name, port)
        except image_fetch.ImageFetchError as e:
            raise urllib.error.URLError(str(e)) from e
        if scheme == "https":
            return image_fetch._PinnedHTTPSConnection(
                name, port, pinned_ip=pinned_ip, timeout=timeout,
                context=kwargs.get("context") or image_fetch._tls_context(),
            )
        return image_fetch._PinnedHTTPConnection(name, port, pinned_ip=pinned_ip, timeout=timeout)

    return connect


def _build_public_only_opener():
    """Return a urllib opener that can only reach public addresses.

    Every redirect hop is checked, and every connection (the first request
    and each redirect) goes to an address that was resolved once and found
    public, so the check cannot be passed with one DNS answer and the fetch
    made with another. Behind an HTTP proxy the proxy does the resolving,
    so there the stock connections are kept.
    """
    import urllib.error
    import urllib.request

    class _PublicOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            err = _ssrf_error(newurl)
            if err is not None:
                raise urllib.error.URLError(f"redirect blocked: {err}")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    if urllib.request.getproxies():
        return urllib.request.build_opener(_PublicOnlyRedirectHandler)

    class _PinnedHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(_pinned_connection_factory("http"), req)

    class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(_pinned_connection_factory("https"), req)

    return urllib.request.build_opener(
        _PublicOnlyRedirectHandler, _PinnedHTTPHandler, _PinnedHTTPSHandler
    )


# Statuses that say nothing about whether the landing page is any good:
# the site is throttling us, or is briefly unwell. Refusing to draft an ad
# over one punishes the advertiser for their own rate limiting — and we
# are frequently the cause of it, since drafting several ads at once fires
# several HEAD requests at the same origin within a second or two.
#
# A genuinely dead URL still blocks: 404 and 410 are the cases this check
# exists for, and they do not resolve themselves on a retry.
_INCONCLUSIVE_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})


def _validate_urls(
    urls: list[str], timeout: int = 10
) -> tuple[dict[str, str | None], dict[str, str]]:
    """Check that each URL returns a 2xx/3xx status.

    Returns (errors, warnings). ``errors`` maps url -> message for URLs
    that should block the operation, None when fine. ``warnings`` maps
    url -> message for checks that came back inconclusive; callers should
    surface those but proceed, because the alternative is refusing to work
    whenever the advertiser's own site is briefly throttling or flaky.
    """
    import urllib.request
    import urllib.error

    opener = _build_public_only_opener()

    results: dict[str, str | None] = {}
    warnings: dict[str, str] = {}

    def _record_status(url: str, status: int) -> None:
        if status in _INCONCLUSIVE_STATUSES:
            results[url] = None
            warnings[url] = (
                f"HTTP {status} — could not verify the URL right now "
                "(the site may be rate-limiting or temporarily down). "
                "Proceeding without the check; confirm the page is live."
            )
        elif status >= 400:
            results[url] = f"HTTP {status}"
        else:
            results[url] = None

    for url in urls:
        if not url:
            continue
        ssrf = _ssrf_error(url)
        if ssrf is not None:
            results[url] = ssrf
            continue
        try:
            req = urllib.request.Request(url, method="HEAD")
            req.add_header("User-Agent", "AdLoop-URLCheck/1.0")
            resp = opener.open(req, timeout=timeout)
            _record_status(url, resp.status)
        except urllib.error.HTTPError as e:
            if e.code == 405:
                # HEAD not allowed, try GET
                try:
                    req = urllib.request.Request(url, method="GET")
                    req.add_header("User-Agent", "AdLoop-URLCheck/1.0")
                    resp = opener.open(req, timeout=timeout)
                    _record_status(url, resp.status)
                except urllib.error.HTTPError as e2:
                    _record_status(url, e2.code)
                except Exception as e2:
                    results[url] = str(e2)
            else:
                _record_status(url, e.code)
        except Exception as e:
            results[url] = str(e)

    return results, warnings


def _normalize_display_network_setting(
    display_network_enabled: bool | None,
    display_expansion_enabled: bool | None,
) -> tuple[bool | None, list[str]]:
    """Normalize the deprecated alias to one canonical display network flag."""
    errors = []
    if (
        display_network_enabled is not None
        and display_expansion_enabled is not None
        and display_network_enabled != display_expansion_enabled
    ):
        errors.append(
            "display_network_enabled and display_expansion_enabled must match "
            "when both are provided"
        )
    if errors:
        return None, errors
    if display_network_enabled is not None:
        return display_network_enabled, []
    return display_expansion_enabled, []


def _parse_image_metadata(path_str: str) -> dict[str, object]:
    """Validate a local image file and return metadata used for asset creation."""
    path = Path(path_str).expanduser()
    if not path.exists():
        raise ValueError(f"Image file does not exist: {path_str}")
    if not path.is_file():
        raise ValueError(f"Image path is not a file: {path_str}")

    data = path.read_bytes()
    mime_type, width, height = _detect_image_type_and_size(data)
    return {
        "path": str(path),
        "name": _build_image_asset_name(path, data),
        "mime_type": mime_type,
        "width": width,
        "height": height,
        "size_kb": _size_kb(data),
    }


def _parse_image_url_metadata(url: str) -> dict[str, object]:
    """Fetch an image URL safely and return metadata used for asset creation.

    The bytes themselves are NOT returned: plans are persisted, so only a
    sha256 of the approved bytes is kept. Apply re-fetches the URL and
    refuses if the digest no longer matches.
    """
    from adloop.ads.image_fetch import fetch_image_bytes

    fetched = fetch_image_bytes(url)
    mime_type, width, height = _detect_image_type_and_size(fetched.data)
    return {
        "url": url,
        "sha256": fetched.sha256,
        "name": _build_image_asset_name(_url_path(url), fetched.data),
        "mime_type": mime_type,
        "width": width,
        "height": height,
        "size_kb": _size_kb(fetched.data),
    }


def _fetch_approved_image_url(payload: dict) -> bytes:
    """Re-fetch a URL image at apply time and check it is the previewed one."""
    from adloop.ads.image_fetch import fetch_image_bytes

    url = str(payload["url"])
    fetched = fetch_image_bytes(url)
    if fetched.sha256 != payload.get("sha256"):
        raise ValueError(
            f"The image at {url} changed since the preview; draft again."
        )
    return fetched.data


def _url_path(url: str) -> PurePosixPath:
    """The URL's path, so asset names use its file stem like local images do."""
    from urllib.parse import unquote, urlsplit

    return PurePosixPath(unquote(urlsplit(url).path))


def _size_kb(data: bytes) -> float:
    return round(len(data) / 1024, 1)


def _describe_image(image: dict[str, object]) -> str:
    """One preview line: source, type, dimensions and size."""
    source = image.get("url") or image.get("path") or f"upload {image.get('upload_id')}"
    kind = str(image.get("mime_type", "")).removeprefix("image/").upper()
    return (
        f"{source} — {kind} {image.get('width')}x{image.get('height')}, "
        f"{image.get('size_kb')} KB"
    )


def _build_image_asset_name(path: PurePath, data: bytes) -> str:
    """Build a deterministic asset name required by Google Ads image assets."""
    digest = hashlib.sha1(data).hexdigest()[:12]
    stem = path.stem.strip() or "image"
    return f"AdLoop image {stem[:80]} {digest}"


def _detect_image_type_and_size(data: bytes) -> tuple[str, int, int]:
    """Return MIME type plus width/height, sniffed from the bytes alone."""
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return "image/png", width, height

    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        width, height = struct.unpack("<HH", data[6:10])
        return "image/gif", width, height

    if data.startswith(b"\xff\xd8"):
        index = 2
        while index + 1 < len(data):
            if data[index] != 0xFF:
                index += 1
                continue
            while index < len(data) and data[index] == 0xFF:
                index += 1
            if index >= len(data):
                break

            marker = data[index]
            index += 1
            if marker in {0xD8, 0xD9}:
                continue
            if index + 1 >= len(data):
                break

            segment_length = struct.unpack(">H", data[index:index + 2])[0]
            if segment_length < 2 or index + segment_length > len(data):
                break

            if marker in {
                0xC0, 0xC1, 0xC2, 0xC3,
                0xC5, 0xC6, 0xC7,
                0xC9, 0xCA, 0xCB,
                0xCD, 0xCE, 0xCF,
            }:
                if index + 7 > len(data):
                    break
                height, width = struct.unpack(">HH", data[index + 3:index + 7])
                return "image/jpeg", width, height

            index += segment_length

    raise ValueError(
        "Unsupported image type. Use a PNG, JPEG, or GIF image."
    )


# ---------------------------------------------------------------------------
# Draft tools — validate inputs, create a ChangePlan, return preview
# ---------------------------------------------------------------------------


def draft_responsive_search_ad(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    ad_group_id: str = "",
    headlines: list[str | dict] | None = None,
    descriptions: list[str | dict] | None = None,
    final_url: str = "",
    path1: str = "",
    path2: str = "",
) -> dict:
    """Draft a Responsive Search Ad — returns preview, does NOT execute.

    Each headline/description entry may be either:

    - a plain string (unpinned), or
    - a dict ``{"text": "...", "pinned_field": "HEADLINE_1"}`` (pinned).

    Valid pin values:
        headlines:    HEADLINE_1, HEADLINE_2, HEADLINE_3
        descriptions: DESCRIPTION_1, DESCRIPTION_2

    Several assets may pin to the same position (Google rotates them there),
    as long as every position stays fillable: by an asset pinned to it or by
    a distinct unpinned asset. Mixed plain-string and dict entries are allowed
    within a single call (e.g. brand pinned to HEADLINE_1, the rest unpinned).
    """
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("create_responsive_search_ad", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    headlines = headlines or []
    descriptions = descriptions or []

    try:
        headlines = _normalize_rsa_assets(headlines)
        descriptions = _normalize_rsa_assets(descriptions)
    except ValueError as e:
        return {"error": "Validation failed", "details": [str(e)]}

    errors = _validate_rsa(ad_group_id, headlines, descriptions, final_url)
    if errors:
        return {"error": "Validation failed", "details": errors}

    url_check, url_warnings = _validate_urls([final_url])
    if url_check.get(final_url):
        return {
            "error": "URL validation failed",
            "details": [
                f"final_url '{final_url}' is not reachable: {url_check[final_url]}. "
                f"Ads MUST point to working URLs."
            ],
        }

    warnings = []
    if url_warnings.get(final_url):
        warnings.append(f"final_url '{final_url}': {url_warnings[final_url]}")
    if len(headlines) < 8:
        warnings.append(
            f"Only {len(headlines)} headlines provided. Google recommends 8-15 "
            "diverse headlines for optimal RSA performance."
        )
    if len(descriptions) < 3:
        warnings.append(
            f"Only {len(descriptions)} descriptions provided. Google recommends "
            "3-4 descriptions for optimal RSA performance."
        )

    plan = ChangePlan(
        operation="create_responsive_search_ad",
        entity_type="ad",
        customer_id=customer_id,
        changes={
            "ad_group_id": ad_group_id,
            "headlines": headlines,
            "descriptions": descriptions,
            "final_url": final_url,
            "path1": path1,
            "path2": path2,
        },
    )
    store_plan(plan)
    preview = plan.to_preview()
    if warnings:
        preview["warnings"] = warnings
    return preview


# Fires when an in-place RSA update replaces headlines or descriptions. This is
# NOT a free edit: swapping the creative text resets the ad's optimization even
# though the ad keeps its ID. This is the single most important thing to relay
# to the user before applying such a change.
_RSA_TEXT_UPDATE_WARNING = (
    "Replacing headlines/descriptions is NOT a free in-place edit. Even though "
    "the ad keeps its ID, Google treats the creative as new: this resets the "
    "ad's asset-combination learning and wipes its performance history, and the "
    "ad is sent back through policy review before it can serve again. Only "
    "replace headlines/descriptions when the copy genuinely needs to change — "
    "for URL or display-path tweaks these effects do not apply."
)


def _describe_rsa(
    config: AdLoopConfig, customer_id: str, ad_id: str, changing: set[str]
) -> tuple[dict, str | None]:
    """What an RSA update preview says about the ad as it is now: ``({facts}, error)``.

    One query reads the ad group and campaign the ad sits in and the ad's
    text, URL and paths: ``current_<field>`` for each field in ``changing``,
    so the preview can show before and after, and ``_unchanged`` for the
    rest. A failed lookup returns nothing and no error: the preview then
    shows the new values alone. A lookup that finds no such ad is an error.
    """
    from adloop.ads.gaql import execute_query

    try:
        rows = execute_query(
            config, customer_id,
            "SELECT ad_group.name, campaign.name, ad_group_ad.ad.final_urls, "
            "ad_group_ad.ad.responsive_search_ad.headlines, "
            "ad_group_ad.ad.responsive_search_ad.descriptions, "
            "ad_group_ad.ad.responsive_search_ad.path1, "
            "ad_group_ad.ad.responsive_search_ad.path2 "
            f"FROM ad_group_ad WHERE ad_group_ad.ad.id = {int(ad_id)} LIMIT 1",
        )
    except Exception:
        return {}, None
    if not rows:
        return {}, (
            f"No ad with ID {ad_id} in account "
            f"{_format_customer(customer_id) or 'the default account'}. Check the ID "
            "with get_ad_performance."
        )
    row = rows[0]
    facts: dict = {}
    for key, field_name in (("ad_group_name", "ad_group.name"), ("campaign_name", "campaign.name")):
        if row.get(field_name):
            facts[key] = str(row[field_name])
    urls = row.get("ad_group_ad.ad.final_urls") or []
    current = {
        "final_url": urls[0] if isinstance(urls, list) and urls else "",
        "path1": row.get("ad_group_ad.ad.responsive_search_ad.path1") or "",
        "path2": row.get("ad_group_ad.ad.responsive_search_ad.path2") or "",
        "headlines": row.get("ad_group_ad.ad.responsive_search_ad.headlines") or [],
        "descriptions": row.get("ad_group_ad.ad.responsive_search_ad.descriptions") or [],
    }
    # Fields the update leaves alone go under one key: an approval card
    # needs them to show the whole ad, but they are not part of the change.
    unchanged = {}
    for key in ("final_url", "path1", "path2", "headlines", "descriptions"):
        if key in changing:
            facts[f"current_{key}"] = current[key]
        elif current[key]:
            unchanged[key] = current[key]
    if unchanged:
        facts["_unchanged"] = unchanged
    return facts, None


def update_responsive_search_ad(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    ad_id: str = "",
    headlines: list[str | dict] | None = None,
    descriptions: list[str | dict] | None = None,
    final_url: str = "",
    path1: str = "",
    path2: str = "",
    clear_path1: bool = False,
    clear_path2: bool = False,
) -> dict:
    """Draft an in-place update on an existing RSA — returns a PREVIEW.

    Mutates fields on an existing Responsive Search Ad in place via the
    Google Ads API v23 ``AdService.MutateAds``. The ad keeps its ID. The
    following fields are mutable in place: ``final_urls``,
    ``responsive_search_ad.path1``, ``responsive_search_ad.path2``,
    ``responsive_search_ad.headlines``, ``responsive_search_ad.descriptions``.

    IMPORTANT — replacing headlines or descriptions is NOT a cost-free edit.
    Even though the ad ID is preserved, swapping the creative text RESETS the
    ad's asset-combination learning and performance reporting and sends the ad
    BACK THROUGH policy review — Google treats the creative as new for
    optimization. URL-only and display-path-only edits do not incur this reset.
    The returned preview carries a prominent warning whenever headlines or
    descriptions are being replaced; relay it to the user before applying.

    Headlines/descriptions are list-replace: when provided, the entire list
    swaps in. Google's RSA constraints still apply — 3-15 headlines,
    2-4 descriptions, 30/90 char caps, pin-slot rules — and are validated
    here before the plan is stored. Each entry may be a plain string
    (unpinned) or ``{"text": "...", "pinned_field": "HEADLINE_1"}``.

    Argument semantics:
        - ``headlines`` / ``descriptions`` None or [] -> no change
        - ``final_url`` empty -> no change; non-empty -> replaces final_urls
        - ``path1`` / ``path2`` empty -> no change; non-empty -> sets value
        - ``clear_path1`` / ``clear_path2`` True -> set the path to empty
          (overrides the corresponding path string argument)

    At least one mutation must be requested. Call ``confirm_and_apply`` with
    the returned plan_id to execute.
    """
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("update_responsive_search_ad", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors: list[str] = []

    if not ad_id:
        errors.append("ad_id is required")
    elif not str(ad_id).isdigit():
        errors.append("ad_id must be a numeric ID")

    final_url = (final_url or "").strip()
    path1 = (path1 or "").strip()
    path2 = (path2 or "").strip()

    if path1 and len(path1) > 15:
        errors.append(f"path1 must be 15 chars or fewer (got {len(path1)})")
    if path2 and len(path2) > 15:
        errors.append(f"path2 must be 15 chars or fewer (got {len(path2)})")

    norm_headlines: list[dict] = []
    norm_descriptions: list[dict] = []
    if headlines:
        try:
            norm_headlines = _normalize_rsa_assets(headlines)
        except ValueError as e:
            errors.append(str(e))
    if descriptions:
        try:
            norm_descriptions = _normalize_rsa_assets(descriptions)
        except ValueError as e:
            errors.append(str(e))

    if norm_headlines or norm_descriptions:
        # Only enforce count on the list being replaced. The other list is
        # untouched on the live ad, so its size on the wire is whatever the
        # ad already has — not our problem to validate.
        errors.extend(
            _validate_rsa_assets(
                norm_headlines,
                norm_descriptions,
                enforce_headline_count=bool(norm_headlines),
                enforce_description_count=bool(norm_descriptions),
            )
        )

    has_url_change = bool(final_url)
    has_path1_change = bool(path1) or clear_path1
    has_path2_change = bool(path2) or clear_path2
    has_headlines_change = bool(norm_headlines)
    has_descriptions_change = bool(norm_descriptions)

    if not (
        has_url_change
        or has_path1_change
        or has_path2_change
        or has_headlines_change
        or has_descriptions_change
    ):
        errors.append(
            "No changes specified — provide final_url, path1, path2, "
            "clear_path1, clear_path2, headlines, or descriptions"
        )

    if errors:
        return {"error": "Validation failed", "details": errors}

    url_warnings_found: list[str] = []
    if has_url_change:
        # _validate_urls returns (errors, warnings) — the same contract the
        # create path and the sitelink path already unpack. Treating the tuple
        # as a dict made every URL-only update fail with
        # "'tuple' object has no attribute 'get'" before a plan existed.
        url_check, url_warnings = _validate_urls([final_url])
        if url_check.get(final_url):
            return {
                "error": "URL validation failed",
                "details": [
                    f"final_url '{final_url}' is not reachable: "
                    f"{url_check[final_url]}. Ads MUST point to working URLs."
                ],
            }
        if url_warnings.get(final_url):
            url_warnings_found.append(
                f"final_url '{final_url}': {url_warnings[final_url]}"
            )

    changes: dict = {"ad_id": str(ad_id)}
    if has_url_change:
        changes["final_url"] = final_url
    if has_path1_change:
        changes["path1"] = "" if clear_path1 else path1
    if has_path2_change:
        changes["path2"] = "" if clear_path2 else path2
    if has_headlines_change:
        changes["headlines"] = norm_headlines
    if has_descriptions_change:
        changes["descriptions"] = norm_descriptions

    # The ad as it is now, so the preview shows before and after and names
    # where the ad sits. The applier reads only the keys set above.
    facts, lookup_error = _describe_rsa(config, customer_id, str(ad_id), set(changes))
    if lookup_error:
        return {"error": lookup_error}
    # Where the ad sits comes first, the rest of the ad last.
    names = {k: facts.pop(k) for k in ("campaign_name", "ad_group_name") if k in facts}
    changes = {"ad_id": changes.pop("ad_id"), **names, **changes, **facts}

    plan = ChangePlan(
        operation="update_responsive_search_ad",
        entity_type="ad",
        entity_id=str(ad_id),
        customer_id=customer_id,
        changes=changes,
    )
    store_plan(plan)
    preview = plan.to_preview()
    # Only warn when the creative text is actually being replaced — URL/path
    # edits do not trigger the learning reset or policy re-review.
    if url_warnings_found:
        preview.setdefault("warnings", []).extend(url_warnings_found)
    if has_headlines_change or has_descriptions_change:
        preview.setdefault("warnings", []).append(_RSA_TEXT_UPDATE_WARNING)
    return preview


def draft_keywords(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    ad_group_id: str = "",
    keywords: list[dict] | None = None,
) -> dict:
    """Draft keyword additions with match types — returns preview."""
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("add_keywords", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    from adloop.ads.keyword_urls import other_site_warnings, with_checked_pages

    keywords = keywords or []

    errors = _validate_keywords(ad_group_id, keywords)
    if not errors:
        keywords, errors, page_warnings = with_checked_pages(keywords)
    if errors:
        return {"error": "Validation failed", "details": errors}

    warnings = _check_broad_match_safety(config, customer_id, ad_group_id, keywords)
    warnings += page_warnings + other_site_warnings(
        config, customer_id, {str(ad_group_id): [k["final_url"] for k in keywords if k.get("final_url")]}
    )

    plan = ChangePlan(
        operation="add_keywords",
        entity_type="keyword",
        customer_id=customer_id,
        changes={
            "ad_group_id": ad_group_id,
            "keywords": keywords,
        },
    )
    store_plan(plan)
    preview = plan.to_preview()
    if warnings:
        preview["warnings"] = warnings
    return preview


def add_negative_keywords(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_id: str = "",
    keywords: list[str] | None = None,
    match_type: str = "EXACT",
) -> dict:
    """Draft negative keyword additions — returns preview."""
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("add_negative_keywords", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    keywords = keywords or []
    match_type = match_type.upper()

    errors = []
    if not campaign_id:
        errors.append("campaign_id is required")
    if not keywords:
        errors.append("At least one keyword is required")
    if match_type not in _VALID_MATCH_TYPES:
        errors.append(f"Invalid match_type '{match_type}' — use EXACT, PHRASE, or BROAD")
    if errors:
        return {"error": "Validation failed", "details": errors}

    plan = ChangePlan(
        operation="add_negative_keywords",
        entity_type="negative_keyword",
        entity_id=campaign_id,
        customer_id=customer_id,
        changes={
            "campaign_id": campaign_id,
            "keywords": keywords,
            "match_type": match_type,
        },
    )
    store_plan(plan)
    return plan.to_preview()


def add_negative_locations(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_id: str = "",
    geo_target_ids: list[str] | None = None,
) -> dict:
    """Draft negative geo location additions — returns preview."""
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("add_negative_locations", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    geo_target_ids = [str(g).strip() for g in (geo_target_ids or []) if str(g).strip()]

    errors = []
    if not campaign_id:
        errors.append("campaign_id is required")
    if not geo_target_ids:
        errors.append("At least one geo_target_id is required")
    if any(not geo_id.isdigit() for geo_id in geo_target_ids):
        errors.append("geo_target_ids must be numeric Google geo target constant IDs")
    if errors:
        return {"error": "Validation failed", "details": errors}

    deduped_geo_ids = list(dict.fromkeys(geo_target_ids))
    plan = ChangePlan(
        operation="add_negative_locations",
        entity_type="negative_location",
        entity_id=campaign_id,
        customer_id=customer_id,
        changes={
            "campaign_id": campaign_id,
            "geo_target_ids": deduped_geo_ids,
        },
    )
    store_plan(plan)
    return plan.to_preview()


def propose_negative_keyword_list(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_id: str = "",
    list_name: str = "",
    keywords: list[str] | None = None,
    match_type: str = "EXACT",
) -> dict:
    """Draft a shared negative keyword list and attach it to a campaign — returns PREVIEW.

    Creates a reusable negative keyword list (SharedSet) with the given keywords
    and links it to the campaign. Unlike add_negative_keywords, the list can later
    be reused across multiple campaigns.
    Call confirm_and_apply with the returned plan_id to execute.
    """
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("create_negative_keyword_list", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    keywords = keywords or []
    match_type = match_type.upper()

    errors = []
    if not campaign_id:
        errors.append("campaign_id is required")
    if not list_name:
        errors.append("list_name is required")
    if not keywords:
        errors.append("At least one keyword is required")
    if match_type not in _VALID_MATCH_TYPES:
        errors.append(f"Invalid match_type '{match_type}' — use EXACT, PHRASE, or BROAD")
    if errors:
        return {"error": "Validation failed", "details": errors}

    plan = ChangePlan(
        operation="create_negative_keyword_list",
        entity_type="negative_keyword_list",
        entity_id=campaign_id,
        customer_id=customer_id,
        changes={
            "campaign_id": campaign_id,
            "list_name": list_name,
            "keywords": keywords,
            "match_type": match_type,
        },
    )
    store_plan(plan)
    return plan.to_preview()


def add_to_negative_keyword_list(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    shared_set_id: str = "",
    keywords: list[str] | None = None,
    match_type: str = "EXACT",
) -> dict:
    """Draft adding keywords to an existing shared negative keyword list — returns PREVIEW.

    Unlike ``propose_negative_keyword_list`` (which creates a NEW list), this
    appends keywords to an existing SharedSet identified by ``shared_set_id``.
    Use ``get_negative_keyword_lists`` to find the list's ID. Call
    ``confirm_and_apply`` with the returned plan_id to execute.
    """
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("add_to_negative_keyword_list", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    keywords = keywords or []
    match_type = match_type.upper()

    errors = []
    if not shared_set_id:
        errors.append("shared_set_id is required")
    elif not str(shared_set_id).isdigit():
        errors.append("shared_set_id must be a numeric ID (from get_negative_keyword_lists)")
    if not keywords:
        errors.append("At least one keyword is required")
    if match_type not in _VALID_MATCH_TYPES:
        errors.append(f"Invalid match_type '{match_type}' — use EXACT, PHRASE, or BROAD")
    if errors:
        return {"error": "Validation failed", "details": errors}

    seen: set[str] = set()
    deduped: list[str] = []
    for kw in keywords:
        text = kw.strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(text)

    if not deduped:
        return {
            "error": "Validation failed",
            "details": ["At least one non-empty keyword is required"],
        }

    plan = ChangePlan(
        operation="add_to_negative_keyword_list",
        entity_type="negative_keyword_list",
        entity_id=str(shared_set_id),
        customer_id=customer_id,
        changes={
            "shared_set_id": str(shared_set_id),
            "keywords": deduped,
            "match_type": match_type,
        },
    )
    store_plan(plan)
    return plan.to_preview()


def _normalize_shared_set_attachment_args(
    shared_set_id: str,
    campaign_ids: list[str] | None,
) -> tuple[list[str], list[str]]:
    """Validate inputs for attach/detach. Returns (errors, deduped_campaign_ids)."""
    errors: list[str] = []
    if not shared_set_id:
        errors.append("shared_set_id is required")
    elif not str(shared_set_id).isdigit():
        errors.append(
            "shared_set_id must be a numeric ID (from get_negative_keyword_lists)"
        )

    campaign_errors, deduped = _normalize_campaign_ids(campaign_ids)
    errors.extend(campaign_errors)
    # Only complain about an empty list when the ids themselves were fine —
    # "campaign_id 'x' must be numeric" is the more useful answer otherwise.
    if not deduped and not campaign_errors:
        errors.append("At least one campaign_id is required")
    return errors, deduped


def _normalize_campaign_ids(
    campaign_ids: list[str] | None,
) -> tuple[list[str], list[str]]:
    """Trim, drop blanks, de-duplicate and require digits. Returns (errors, ids).

    No minimum: whether an empty list is an error depends on the caller
    (attaching needs at least one campaign, creating a list does not).
    """
    errors: list[str] = []
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in campaign_ids or []:
        value = str(raw).strip()
        if not value:
            continue
        if not value.isdigit():
            errors.append(f"campaign_id '{value}' must be numeric")
            continue
        if value in seen:
            continue
        seen.add(value)
        cleaned.append(value)
    return errors, cleaned


def attach_shared_set_to_campaigns(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    shared_set_id: str = "",
    campaign_ids: list[str] | None = None,
) -> dict:
    """Draft attaching an existing shared set to one or more campaigns — returns PREVIEW.

    Creates ``CampaignSharedSet`` linkages so the campaigns inherit the shared
    set's criteria (e.g. negative keywords). Most commonly used to attach a
    shared negative keyword list to newly-built campaigns. Use
    ``get_negative_keyword_lists`` to find the ``shared_set_id`` and
    ``get_negative_keyword_list_campaigns`` to see existing attachments.

    shared_set_id: numeric ID of the shared set to attach.
    campaign_ids: list of numeric campaign IDs to attach the set to. Duplicates
        in the input list are collapsed.

    Call ``confirm_and_apply`` with the returned plan_id to execute.
    """
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("attach_shared_set_to_campaigns", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors, deduped = _normalize_shared_set_attachment_args(
        shared_set_id, campaign_ids
    )
    if errors:
        return {"error": "Validation failed", "details": errors}

    plan = ChangePlan(
        operation="attach_shared_set_to_campaigns",
        entity_type="campaign_shared_set",
        entity_id=str(shared_set_id),
        customer_id=customer_id,
        changes={
            "shared_set_id": str(shared_set_id),
            "campaign_ids": deduped,
        },
    )
    store_plan(plan)
    return plan.to_preview()


def detach_shared_set_from_campaigns(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    shared_set_id: str = "",
    campaign_ids: list[str] | None = None,
) -> dict:
    """Draft detaching a shared set from one or more campaigns — returns PREVIEW.

    Removes ``CampaignSharedSet`` linkages so the campaigns no longer inherit
    the shared set's criteria. The shared set itself is unchanged; only the
    per-campaign attachment record is removed. Use
    ``get_negative_keyword_list_campaigns`` to inspect existing attachments
    before detaching.

    shared_set_id: numeric ID of the shared set.
    campaign_ids: list of numeric campaign IDs to detach the set from.
        Detaching a set that isn't currently attached to a campaign is a no-op
        at the API level (the request will fail for that specific operation
        but does not affect the others; surfaced in the apply response).

    Call ``confirm_and_apply`` with the returned plan_id to execute.
    """
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("detach_shared_set_from_campaigns", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors, deduped = _normalize_shared_set_attachment_args(
        shared_set_id, campaign_ids
    )
    if errors:
        return {"error": "Validation failed", "details": errors}

    plan = ChangePlan(
        operation="detach_shared_set_from_campaigns",
        entity_type="campaign_shared_set",
        entity_id=str(shared_set_id),
        customer_id=customer_id,
        changes={
            "shared_set_id": str(shared_set_id),
            "campaign_ids": deduped,
        },
    )
    store_plan(plan)
    return plan.to_preview()


def _normalize_brand_ids(brand_ids: list[str] | None) -> tuple[list[str], list[str]]:
    """Validate brand entity IDs. Returns (errors, deduped_ids).

    Brand IDs are Commercial Knowledge Graph MIDs (e.g. "/m/01n5j"), not
    numbers — do not require digits here.
    """
    errors: list[str] = []
    seen: set[str] = set()
    deduped: list[str] = []
    for raw in brand_ids or []:
        brand_id = str(raw).strip()
        if not brand_id:
            continue
        if brand_id in seen:
            continue
        seen.add(brand_id)
        deduped.append(brand_id)
    if not deduped:
        errors.append("At least one brand_id is required")
    return errors, deduped


def _brand_id_warnings(brand_ids: list[str]) -> list[str]:
    """Warn about values that do not look like a Commercial KG MID.

    The most common mistake is passing a brand *name* straight from a search
    result. The API rejects that at apply time with a message that does not
    mention names, so the preview says it up front instead of blocking: a
    customer-scoped brand ID (UNVERIFIED/APPROVED) may legitimately be
    something else.
    """
    suspicious = [b for b in brand_ids if not b.startswith(("/m/", "/g/"))]
    if not suspicious:
        return []
    shown = ", ".join(f"'{b}'" for b in suspicious[:5])
    more = "" if len(suspicious) <= 5 else f" (+{len(suspicious) - 5} more)"
    return [
        f"{len(suspicious)} brand_id(s) do not look like a Commercial KG MID "
        f"(/m/… or /g/…): {shown}{more}. If these are brand names, resolve them "
        "with suggest_brands or check_brand_names first — a display name cannot "
        "be written."
    ]


def _normalize_criterion_ids(criterion_ids: list[str] | None) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    seen: set[str] = set()
    deduped: list[str] = []
    for raw in criterion_ids or []:
        criterion_id = str(raw).strip()
        if not criterion_id:
            continue
        if not criterion_id.isdigit():
            errors.append(
                f"criterion_id '{criterion_id}' must be numeric "
                "(from get_brand_list_brands)"
            )
            continue
        if criterion_id in seen:
            continue
        seen.add(criterion_id)
        deduped.append(criterion_id)
    if not deduped and not errors:
        errors.append("At least one criterion_id is required")
    return errors, deduped

def propose_brand_list(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    list_name: str = "",
    brand_ids: list[str] | None = None,
    campaign_ids: list[str] | None = None,
    negative: bool = True,
) -> dict:
    """Draft a brand list and optionally attach it to campaigns — returns PREVIEW.

    Creates a ``SharedSet`` of type BRANDS, fills it with ``SharedCriterion``
    entries and — when ``campaign_ids`` is given — attaches it as a
    ``CampaignCriterion.brand_list``. That criterion is what decides the role:
    ``negative=True`` excludes the brands, ``negative=False`` restricts
    targeting to them.

    brand_ids: Commercial Knowledge Graph MIDs, i.e. the ``id`` field from
        ``suggest_brands`` / ``check_brand_names``. Resolve names there first —
        a display name alone cannot be written.
    campaign_ids: optional. Omit to create the list without using it yet, then
        attach later with ``attach_brand_list_to_campaigns``.

    Call ``confirm_and_apply`` with the returned plan_id to execute.
    """
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("create_brand_list", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors: list[str] = []
    if not list_name:
        errors.append("list_name is required")
    brand_errors, deduped_brands = _normalize_brand_ids(brand_ids)
    errors.extend(brand_errors)
    warnings = _brand_id_warnings(deduped_brands)

    campaign_errors, deduped_campaigns = _normalize_campaign_ids(campaign_ids)
    errors.extend(campaign_errors)
    if errors:
        return {"error": "Validation failed", "details": errors}

    plan = ChangePlan(
        operation="create_brand_list",
        entity_type="brand_list",
        entity_id="",
        customer_id=customer_id,
        changes={
            "list_name": list_name,
            "brand_ids": deduped_brands,
            "campaign_ids": deduped_campaigns,
            "negative": bool(negative),
        },
    )
    if warnings:
        plan.changes["warnings"] = warnings
    store_plan(plan)
    return plan.to_preview()

def add_to_brand_list(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    shared_set_id: str = "",
    brand_ids: list[str] | None = None,
) -> dict:
    """Draft adding brands to an existing brand list — returns PREVIEW.

    Appends brands to the SharedSet identified by ``shared_set_id``. Use
    ``get_brand_lists`` to find the list and ``get_brand_list_brands`` to
    avoid adding a brand twice.

    Call ``confirm_and_apply`` with the returned plan_id to execute.
    """
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("add_to_brand_list", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors: list[str] = []
    shared_set_id = str(shared_set_id or "").strip()
    if not shared_set_id:
        errors.append("shared_set_id is required")
    elif not shared_set_id.isdigit():
        errors.append("shared_set_id must be a numeric ID (from get_brand_lists)")
    brand_errors, deduped_brands = _normalize_brand_ids(brand_ids)
    errors.extend(brand_errors)
    if errors:
        return {"error": "Validation failed", "details": errors}

    plan = ChangePlan(
        operation="add_to_brand_list",
        entity_type="brand_list",
        entity_id=shared_set_id,
        customer_id=customer_id,
        changes={"shared_set_id": shared_set_id, "brand_ids": deduped_brands},
    )
    warnings = _brand_id_warnings(deduped_brands)
    if warnings:
        plan.changes["warnings"] = warnings
    store_plan(plan)
    return plan.to_preview()

def remove_from_brand_list(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    shared_set_id: str = "",
    criterion_ids: list[str] | None = None,
) -> dict:
    """Draft removing brands from a brand list — returns PREVIEW.

    SharedCriteria have no status field, so removal is the only way to take a
    brand out of a list. Identify the entries with the numeric
    ``criterion_id`` (next to ``resource_id``) from ``get_brand_list_brands``.

    Removing a brand from a list does not detach the list from any campaign —
    use ``detach_brand_list_from_campaigns`` for that.

    Call ``confirm_and_apply`` with the returned plan_id to execute.
    """
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("remove_from_brand_list", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors: list[str] = []
    shared_set_id = str(shared_set_id or "").strip()
    if not shared_set_id:
        errors.append("shared_set_id is required")
    elif not shared_set_id.isdigit():
        errors.append("shared_set_id must be a numeric ID (from get_brand_lists)")
    criterion_errors, deduped_criteria = _normalize_criterion_ids(criterion_ids)
    errors.extend(criterion_errors)
    if errors:
        return {"error": "Validation failed", "details": errors}

    plan = ChangePlan(
        operation="remove_from_brand_list",
        entity_type="brand_list",
        entity_id=shared_set_id,
        customer_id=customer_id,
        changes={
            "shared_set_id": shared_set_id,
            "criterion_ids": deduped_criteria,
        },
        # SharedCriteria have no status field, so this is a real removal — the
        # preview asks for a second explicit confirmation.
        requires_double_confirm=True,
    )
    store_plan(plan)
    return plan.to_preview()

def attach_brand_list_to_campaigns(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    shared_set_id: str = "",
    campaign_ids: list[str] | None = None,
    negative: bool = True,
) -> dict:
    """Draft attaching a brand list to campaigns — returns PREVIEW.

    Creates a ``CampaignCriterion.brand_list`` per campaign. Note this is NOT
    the ``CampaignSharedSet`` linkage used for negative keyword lists — brand
    lists are criteria, and the criterion's ``negative`` flag is what makes
    the list an exclusion (True, the default) or a targeting restriction
    (False).

    Use ``get_brand_lists`` for the shared_set_id and
    ``get_brand_list_campaigns`` to see existing attachments.

    Call ``confirm_and_apply`` with the returned plan_id to execute.
    """
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("attach_brand_list_to_campaigns", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors, deduped = _normalize_shared_set_attachment_args(
        shared_set_id, campaign_ids
    )
    if errors:
        return {"error": "Validation failed", "details": errors}

    plan = ChangePlan(
        operation="attach_brand_list_to_campaigns",
        entity_type="brand_list_attachment",
        entity_id=str(shared_set_id),
        customer_id=customer_id,
        changes={
            "shared_set_id": str(shared_set_id),
            "campaign_ids": deduped,
            "negative": bool(negative),
        },
    )
    store_plan(plan)
    return plan.to_preview()

def detach_brand_list_from_campaigns(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    shared_set_id: str = "",
    campaign_ids: list[str] | None = None,
) -> dict:
    """Draft detaching a brand list from campaigns — returns PREVIEW.

    Looks up the matching ``CampaignCriterion`` rows at apply time and removes
    them. Campaigns in the request that do not carry this brand list are
    reported as ``not_attached`` instead of failing the batch.

    Call ``confirm_and_apply`` with the returned plan_id to execute.
    """
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("detach_brand_list_from_campaigns", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors, deduped = _normalize_shared_set_attachment_args(
        shared_set_id, campaign_ids
    )
    if errors:
        return {"error": "Validation failed", "details": errors}

    plan = ChangePlan(
        operation="detach_brand_list_from_campaigns",
        entity_type="brand_list_attachment",
        entity_id=str(shared_set_id),
        customer_id=customer_id,
        changes={
            "shared_set_id": str(shared_set_id),
            "campaign_ids": deduped,
        },
    )
    store_plan(plan)
    return plan.to_preview()
def draft_ai_max_settings(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_id: str = "",
    enable_ai_max: bool | None = None,
    disable_search_term_matching: bool | None = None,
    ad_group_ids: list[str] | None = None,
    include_paused_ad_groups: bool = True,
    text_asset_automation: str = "UNCHANGED",
    final_url_expansion: str = "UNCHANGED",
) -> dict:
    """Draft AI Max controls for one Search campaign — returns PREVIEW.

    AI Max is what makes brand exclusions usable in Search: Google rejects a
    brand list on a plain Search campaign ("For search advertising channel,
    brand lists can only be applied to exclusive targeting, broad match
    campaigns for inclusive targeting or PMax generated campaigns"). Enabling
    it as a container while leaving its automations on is the trap — this tool
    switches both in one planned change.

    Unlike the other draft tools this one reads the campaign and its ad groups
    first (read-only): the preview then names concrete ad groups and shows the
    current settings per knob instead of just echoing the arguments.

    ad_group_ids: optional explicit selection. Omitted/empty means every
        non-removed ad group of the campaign.
    include_paused_ad_groups: default True — paused groups are set too, so
        re-enabling one later cannot silently bring search term matching back.
        REMOVED ad groups are never touched.
    text_asset_automation / final_url_expansion: OPTED_IN, OPTED_OUT or
        UNCHANGED. Final URL expansion is modelled as
        FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION in API v25.

    Switching AI Max on while an automation keeps running is refused when the
    caller did not mention that automation (unchanged campaign setting, ad group
    outside the selection) — that is the accident this tool exists to prevent.
    Naming it explicitly (disable_search_term_matching=false,
    text_asset_automation=OPTED_IN) is allowed: the plan then carries
    requires_double_confirm=true and a warning listing what stays automated.

    Call ``confirm_and_apply`` with the returned plan_id to execute.
    """
    from adloop.ads import ai_max as ai
    from adloop.ads.client import get_ads_client, normalize_customer_id
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("update_ai_max_settings", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors: list[str] = []
    campaign_id = str(campaign_id or "").strip()
    if not campaign_id:
        errors.append("campaign_id is required")
    elif not campaign_id.isdigit():
        errors.append("campaign_id must be a numeric ID")
    for label, value in (
        ("text_asset_automation", text_asset_automation),
        ("final_url_expansion", final_url_expansion),
    ):
        if value not in ai.AUTOMATION_CHOICES:
            errors.append(
                f"{label} must be one of {', '.join(ai.AUTOMATION_CHOICES)}"
            )
    if (
        enable_ai_max is None
        and disable_search_term_matching is None
        and text_asset_automation == "UNCHANGED"
        and final_url_expansion == "UNCHANGED"
    ):
        errors.append(
            "Nothing to change — set enable_ai_max, disable_search_term_matching, "
            "text_asset_automation or final_url_expansion"
        )
    if errors:
        return {"error": "Validation failed", "details": errors}

    cid = normalize_customer_id(customer_id or config.ads.customer_id)
    state = ai.read_ai_max_state(
        get_ads_client(config), cid, campaign_id=campaign_id
    )
    campaigns = state.get("campaigns") or []
    if not campaigns:
        return {
            "error": (
                f"Campaign {campaign_id} was not found in this account "
                "(or it is REMOVED). Nothing was planned."
            )
        }
    campaign = campaigns[0]
    if campaign.get("status") == "REMOVED":
        return {"error": f"Campaign {campaign_id} is REMOVED — nothing was planned."}
    if campaign.get("advertising_channel_type") != "SEARCH":
        return {
            "error": (
                "AI Max controls here are for Search campaigns; "
                f"{campaign_id} is {campaign.get('advertising_channel_type')}."
            )
        }

    warnings: list[str] = []
    targets, target_warnings = ai.plan_targets(
        campaign,
        disable_search_term_matching=bool(disable_search_term_matching),
        ad_group_ids=ad_group_ids,
        include_paused_ad_groups=include_paused_ad_groups,
    )
    warnings.extend(target_warnings)
    if not campaign.get("ad_groups"):
        warnings.append("This campaign has no non-removed ad groups.")

    automation_updates = {
        ai.TEXT_ASSET_AUTOMATION: text_asset_automation,
        ai.FINAL_URL_EXPANSION: final_url_expansion,
    }

    # AI Max with running automations is a real Google Ads configuration, but it
    # must not happen by accident: an automation nobody mentioned is refused, one
    # the caller named is planned with a second confirmation.
    risks = ai.plan_risks(
        campaign,
        enable_ai_max=enable_ai_max,
        disable_search_term_matching=disable_search_term_matching,
        automation_updates=automation_updates,
        targeted_ad_group_ids={group["ad_group_id"] for group in targets},
    )
    if risks["implicit"]:
        return {
            "error": (
                "Refusing to switch AI Max on while its automations keep "
                "running unnoticed. Nothing was planned."
            ),
            "details": risks["implicit"],
            "hint": (
                "Safe state: disable_search_term_matching=true, "
                "text_asset_automation=OPTED_OUT, final_url_expansion=OPTED_OUT "
                "(draft_prepare_brand_exclusions plans all three at once). If the "
                "automation is actually wanted, say so explicitly — "
                "disable_search_term_matching=false and/or "
                "text_asset_automation=OPTED_IN — then the plan asks for a second "
                "confirmation instead of refusing."
            ),
        }
    double_confirm = bool(risks["explicit"])
    warnings.extend(risks["explicit"])

    current_settings = campaign.get("asset_automation_settings") or []
    merged_settings = ai.merge_asset_automation(current_settings, automation_updates)
    changed_types = [
        asset_type
        for asset_type, status in automation_updates.items()
        if status != "UNCHANGED"
    ]

    ad_group_changes = []
    if disable_search_term_matching is not None:
        ad_group_changes = [
            {
                "ad_group_id": group["ad_group_id"],
                "ad_group_name": group.get("ad_group_name"),
                "status": group.get("status"),
                "before": bool(group.get("disable_search_term_matching")),
                "after": bool(disable_search_term_matching),
            }
            for group in targets
        ]

    changes: dict = {
        "campaign_id": campaign_id,
        "campaign_name": campaign.get("campaign_name"),
    }
    if enable_ai_max is not None:
        changes["enable_ai_max"] = enable_ai_max
        changes["ai_max_before"] = campaign.get("enable_ai_max")
    if disable_search_term_matching is not None:
        changes["disable_search_term_matching"] = bool(disable_search_term_matching)
    if ad_group_changes:
        changes["ad_groups"] = ad_group_changes
    if changed_types:
        changes["asset_automation_settings"] = [
            item
            for item in merged_settings
            if item["asset_automation_type"] in {
                ai.TEXT_ASSET_AUTOMATION,
                ai.FINAL_URL_EXPANSION,
            }
        ]
        changes["asset_automation_changed"] = changed_types
        changes["asset_automation_before"] = current_settings
        changes["_asset_automation_settings_full"] = merged_settings
    if warnings:
        changes["warnings"] = warnings

    plan = ChangePlan(
        operation="update_ai_max_settings",
        entity_type="campaign",
        entity_id=campaign_id,
        customer_id=customer_id,
        changes=changes,
        requires_double_confirm=double_confirm,
    )
    store_plan(plan)
    return plan.to_preview()

def draft_prepare_brand_exclusions(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_id: str = "",
    include_paused_ad_groups: bool = True,
) -> dict:
    """Draft the safe standard state for brand exclusions — returns PREVIEW.

    Exactly one combination, nothing else:

        enable_ai_max = true
        disable_search_term_matching = true   (every non-removed ad group)
        TEXT_ASSET_AUTOMATION = OPTED_OUT
        FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION = OPTED_OUT

    No bidding, keyword, match type, ad, URL or budget change, and no brand
    list is attached — attaching one stays a separate step once this state is
    verified in the account.

    Call ``confirm_and_apply`` with the returned plan_id to execute.
    """
    result = draft_ai_max_settings(
        config,
        customer_id=customer_id,
        campaign_id=campaign_id,
        enable_ai_max=True,
        disable_search_term_matching=True,
        ad_group_ids=None,
        include_paused_ad_groups=include_paused_ad_groups,
        text_asset_automation="OPTED_OUT",
        final_url_expansion="OPTED_OUT",
    )
    if isinstance(result, dict) and result.get("status") == "PENDING_CONFIRMATION":
        result["purpose"] = "brand_exclusions"
        result["changes"]["purpose"] = "brand_exclusions"
    return result

def draft_demographic_targeting(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    ad_group_id: str = "",
    campaign_id: str = "",
    age_ranges: list[str] | None = None,
    genders: list[str] | None = None,
    parental_statuses: list[str] | None = None,
    income_ranges: list[str] | None = None,
    negative: bool = True,
) -> dict:
    """Draft demographic targeting criteria (age, gender, parental status, income) — returns PREVIEW.

    By default, Google Ads serves to all demographic segments. This tool adds
    criteria that either EXCLUDE a segment (negative=True, default) or NARROW
    targeting to it (negative=False — uncommon).

    Provide either `ad_group_id` or `campaign_id`. At least one of the
    demographic lists (age_ranges/genders/parental_statuses/income_ranges)
    must be non-empty.

    Accepted values per dimension:
    - age_ranges: '18-24', '25-34', '35-44', '45-54', '55-64', '65+' (or the
      canonical AGE_RANGE_18_24 etc.). Note: Google's buckets are fixed —
      'Exclude 23-35' has no exact mapping; you must pick the closest buckets.
    - genders: 'female', 'male', 'undetermined'
    - parental_statuses: 'parent', 'not_a_parent', 'undetermined'
    - income_ranges: PERCENTILE buckets, not currency. 'top-10' (top 10%),
      '11-20', '21-30', '31-40', '41-50', 'lower-50', 'undetermined'.
      Only available in select countries (US, AU, JP, etc.).
    """
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("add_demographic_criteria", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors: list[str] = []
    if bool(ad_group_id) == bool(campaign_id):
        errors.append(
            "Provide exactly one of ad_group_id or campaign_id"
        )

    age_values, age_errors = _normalize_demographic_values(
        age_ranges, _AGE_RANGE_TYPES, _AGE_RANGE_ALIASES, "age_ranges"
    )
    gender_values, gender_errors = _normalize_demographic_values(
        genders, _GENDER_TYPES, _GENDER_ALIASES, "genders"
    )
    parental_values, parental_errors = _normalize_demographic_values(
        parental_statuses,
        _PARENTAL_STATUS_TYPES,
        _PARENTAL_ALIASES,
        "parental_statuses",
    )
    income_values, income_errors = _normalize_demographic_values(
        income_ranges, _INCOME_RANGE_TYPES, _INCOME_ALIASES, "income_ranges"
    )
    errors.extend(age_errors + gender_errors + parental_errors + income_errors)

    if not (age_values or gender_values or parental_values or income_values):
        errors.append(
            "At least one of age_ranges, genders, parental_statuses, or "
            "income_ranges must contain a value"
        )

    if campaign_id and not negative:
        errors.append(
            "Campaign-level demographic criteria can only be EXCLUSIONS "
            "(negative=True). Positive demographic targeting lives on ad "
            "groups — pass ad_group_id instead."
        )

    if errors:
        return {"error": "Validation failed", "details": errors}

    warnings: list[str] = []
    if not negative:
        warnings.append(
            "negative=False adds POSITIVE demographic criteria, which NARROWS "
            "targeting. Users not matching the criteria (plus UNDETERMINED) "
            "will no longer see ads. This is uncommon — exclusions are the "
            "typical pattern."
        )
    if negative and any(
        v.endswith("UNDETERMINED")
        for v in age_values + gender_values + parental_values + income_values
    ):
        warnings.append(
            "Excluding UNDETERMINED blocks every user Google cannot classify "
            "for that dimension — often 30%+ of impressions, more under EU "
            "consent restrictions. Reach drops far beyond the named segment. "
            "Verify this is intentional."
        )
    excludes_all_age = len(age_values) >= len(_AGE_RANGE_TYPES) - 1
    excludes_all_gender = len(gender_values) >= len(_GENDER_TYPES) - 1
    if negative and (excludes_all_age or excludes_all_gender):
        warnings.append(
            "Excluding nearly every value in a single demographic dimension "
            "will reduce ad delivery sharply. Verify this is intentional."
        )

    plan = ChangePlan(
        operation="add_demographic_criteria",
        entity_type="ad_group_criterion" if ad_group_id else "campaign_criterion",
        entity_id=ad_group_id or campaign_id,
        customer_id=customer_id,
        changes={
            "ad_group_id": ad_group_id,
            "campaign_id": campaign_id,
            "age_ranges": age_values,
            "genders": gender_values,
            "parental_statuses": parental_values,
            "income_ranges": income_values,
            "negative": negative,
        },
    )
    store_plan(plan)
    preview = plan.to_preview()
    if warnings:
        preview["warnings"] = warnings
    return preview


def update_ad_group(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    ad_group_id: str = "",
    ad_group_name: str = "",
    max_cpc: float = 0,
) -> dict:
    """Draft an ad group update for name and manual CPC bid."""
    from adloop.safety.guards import (
        SafetyViolation,
        check_bid_increase,
        check_blocked_operation,
    )
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("update_ad_group", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors = []
    if not ad_group_id:
        errors.append("ad_group_id is required")
    if max_cpc < 0:
        errors.append("max_cpc cannot be negative")
    if max_cpc:
        strategy = _ad_group_campaign_bidding_strategy(
            config, customer_id, ad_group_id
        )
        if strategy is None:
            errors.append(
                f"Unable to verify bidding strategy for ad_group_id '{ad_group_id}'"
            )
        elif strategy != "MANUAL_CPC":
            # Per Google Ads docs, ad-group CPC bids are ignored under every
            # automated bidding strategy — effective_cpc_bid_micros is always 0
            # and the campaign-level constraint (cpc_bid_ceiling for
            # TARGET_SPEND, target CPA/ROAS otherwise) is the only thing that
            # affects spend. Telling the user "requires MANUAL_CPC" makes it
            # sound like a tool limitation; the real story is that the bid
            # would be a no-op. Point at the right next step for the strategy.
            # https://support.google.com/google-ads/answer/6336101
            if strategy == "TARGET_SPEND":
                errors.append(
                    "Maximize Clicks (TARGET_SPEND) ignores ad-group CPC bids. "
                    "The campaign cpc_bid_ceiling is the active constraint — "
                    "set it via update_campaign(max_cpc=...) instead. "
                    "No change made."
                )
            else:
                errors.append(
                    f"{strategy} ignores ad-group CPC bids "
                    f"(effective_cpc_bid_micros = 0). The campaign-level "
                    f"target governs spend under automated bidding. "
                    f"No change made."
                )
        else:
            current_bid = _current_ad_group_cpc_bid(config, customer_id, ad_group_id)
            try:
                check_bid_increase(current_bid or 0, max_cpc, config.safety)
            except SafetyViolation as e:
                errors.append(str(e))

    has_any_change = bool(ad_group_name.strip() or max_cpc)
    if not has_any_change:
        errors.append("No changes specified — provide ad_group_name and/or max_cpc")

    if errors:
        return {"error": "Validation failed", "details": errors}

    changes: dict = {"ad_group_id": ad_group_id}
    if ad_group_name.strip():
        changes["ad_group_name"] = ad_group_name.strip()
    if max_cpc:
        changes["max_cpc"] = max_cpc

    plan = ChangePlan(
        operation="update_ad_group",
        entity_type="ad_group",
        entity_id=ad_group_id,
        customer_id=customer_id,
        changes=changes,
    )
    store_plan(plan)
    return plan.to_preview()


def pause_entity(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    entity_type: str = "",
    entity_id: str = "",
) -> dict:
    """Draft pausing a campaign/ad group/ad/keyword — returns preview."""
    return _draft_status_change(
        config, "pause_entity", customer_id, entity_type, entity_id, "PAUSED"
    )


def enable_entity(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    entity_type: str = "",
    entity_id: str = "",
) -> dict:
    """Draft enabling a paused entity — returns preview."""
    return _draft_status_change(
        config, "enable_entity", customer_id, entity_type, entity_id, "ENABLED"
    )


def remove_entity(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    entity_type: str = "",
    entity_id: str = "",
) -> dict:
    """Draft removing an entity — returns preview.

    Supported ``entity_type`` values: ``campaign``, ``ad_group``, ``ad``,
    ``keyword``, ``negative_keyword``, ``shared_criterion``, ``campaign_asset``,
    ``ad_group_asset``, ``asset``, ``customer_asset``.

    Composite ``entity_id`` formats:

    - ``keyword``: ``adGroupId~criterionId``
    - ``negative_keyword``: ``campaignId~criterionId`` (use the ``resource_id``
      field from ``get_negative_keywords``)
    - ``shared_criterion``: ``sharedSetId~criterionId`` (use the ``resource_id``
      field from ``get_negative_keyword_list_keywords``)
    - ``campaign_asset``: ``campaignId~assetId~fieldType``
    - ``ad_group_asset``: ``adGroupId~assetId~fieldType``
    - ``customer_asset``: ``assetId~fieldType``
    - ``asset``: bare asset ID

    This is a DESTRUCTIVE operation — removed entities cannot be re-enabled.
    Prefer ``pause_entity`` unless the user explicitly wants permanent removal.
    Call ``confirm_and_apply`` with the returned plan_id to execute.
    """
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("remove_entity", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors = []
    if entity_type not in _REMOVABLE_ENTITY_TYPES:
        errors.append(
            f"entity_type must be one of {_REMOVABLE_ENTITY_TYPES}, "
            f"got '{entity_type}'"
        )
    if not entity_id:
        errors.append("entity_id is required")
    if errors:
        return {"error": "Validation failed", "details": errors}

    # Normalize composite IDs: commas → tildes
    if entity_type in ("campaign_asset", "ad_group_asset", "customer_asset"):
        entity_id = entity_id.replace(",", "~")

    names, not_found = _describe_target(config, customer_id, entity_type, entity_id)
    if not_found:
        return {"error": not_found}

    plan = ChangePlan(
        operation="remove_entity",
        entity_type=entity_type,
        entity_id=entity_id,
        customer_id=customer_id,
        changes={"action": "REMOVE", **names, **(
            {"warnings": ["This entity is already REMOVED; applying changes nothing."]}
            if names.get("current_status") == "REMOVED" else {}
        )},
        # Removal is irreversible; the preview asks for a second explicit
        # confirmation, as Reddit removals already did.
        requires_double_confirm=True,
    )
    store_plan(plan)
    return plan.to_preview()


def draft_campaign(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_name: str = "",
    daily_budget: float = 0,
    bidding_strategy: str = "",
    target_cpa: float = 0,
    target_roas: float = 0,
    channel_type: str = "SEARCH",
    ad_group_name: str = "",
    keywords: list[dict] | None = None,
    geo_target_ids: list[str] | None = None,
    language_ids: list[str] | None = None,
    search_partners_enabled: bool = False,
    display_network_enabled: bool | None = None,
    display_expansion_enabled: bool | None = None,
    max_cpc: float = 0,
    location_option: str = "",
    negative_location_option: str = "",
    tracking_url_template: str | None = None,
    final_url_suffix: str | None = None,
    url_custom_parameters: list[dict] | None = None,
    geo_exclude_ids: list[str] | None = None,
    ad_schedule: list[dict] | None = None,
    start_date: str = "",
    end_date: str = "",
    channels: list[str] | None = None,
    optimized_targeting: bool = False,
    radius_targets: list[dict] | None = None,
) -> dict:
    """Draft a full campaign structure — returns preview, does NOT execute.

    Creates: CampaignBudget + Campaign (PAUSED) + AdGroup + optional Keywords
    + geo targeting + language targeting + optional geo exclusions and ad
    schedule, all in one atomic mutate.
    Ads are NOT included — use draft_responsive_search_ad separately.

    geo_target_ids: list of geo target constant IDs (e.g. ["2276"] for Germany,
        ["2840"] for USA). REQUIRED unless radius_targets is given: a campaign
        without any location serves worldwide.
    radius_targets: areas around an address or coordinate, see locations.py.
    language_ids: optional list of language constant IDs (e.g. ["1001"] for
        German, ["1000"] for English). Google retired manual language
        targeting for Search campaigns in late September 2026, so this is no
        longer required; when given it is still sent, with a warning.
    location_option / negative_location_option: campaign.geo_target_type_setting.
        Empty leaves Google's default (PRESENCE_OR_INTEREST for both).
    tracking_url_template / final_url_suffix / url_custom_parameters: campaign
        URL options. Omitted or empty leaves them unset.
    geo_exclude_ids: geo target constant IDs to exclude; may not overlap
        geo_target_ids.
    ad_schedule: serving windows, validated like add_ad_schedule. The preview
        warns that the campaign serves only inside them once it is enabled. No
        double confirmation: the campaign is created PAUSED, so nothing stops
        serving.
    """
    if (channel_type or "").strip().upper() == "DEMAND_GEN":
        # A different structure (targeting on the ad group, no keywords).
        from adloop.ads.demand_gen import draft_demand_gen_campaign
        from adloop.safety.guards import SafetyViolation, check_blocked_operation

        try:
            # Blocking campaign creation covers every campaign this tool creates.
            check_blocked_operation("create_campaign", config.safety)
        except SafetyViolation as e:
            return {"error": str(e)}
        # An argument that is dropped silently leaves a campaign that differs
        # from what was asked for (no exclusions, no schedule), so refuse it.
        search_only = {
            "keywords": keywords,
            "radius_targets": radius_targets,
            "geo_exclude_ids": geo_exclude_ids,
            "ad_schedule": ad_schedule,
            "target_roas": target_roas,
            "search_partners_enabled": search_partners_enabled,
            "display_network_enabled": display_network_enabled,
            "display_expansion_enabled": display_expansion_enabled,
            "location_option": location_option,
            "negative_location_option": negative_location_option,
            "tracking_url_template": tracking_url_template,
            "final_url_suffix": final_url_suffix,
            "url_custom_parameters": url_custom_parameters,
        }
        passed = [name for name, value in search_only.items() if value]
        if passed:
            return {
                "error": "Validation failed",
                "details": [
                    f"{', '.join(passed)}: not supported when creating a Demand Gen campaign, and "
                    "dropping them would create a campaign that differs from what was asked for. "
                    "Leave them out. Demand Gen has no keywords; radius targets, exclusions, schedules "
                    "and URL options are set in Google Ads after the campaign exists."
                ],
            }

        return draft_demand_gen_campaign(
            config,
            customer_id=customer_id,
            campaign_name=campaign_name,
            daily_budget=daily_budget,
            bidding_strategy=bidding_strategy,
            target_cpa=target_cpa,
            max_cpc=max_cpc,
            start_date=start_date,
            end_date=end_date,
            ad_group_name=ad_group_name,
            geo_target_ids=geo_target_ids,
            language_ids=language_ids,
            channels=channels,
            optimized_targeting=optimized_targeting,
        )
    from adloop.ads.assets import _account_settings, _time_zone_note, _validate_schedule
    from adloop.ads.locations import new_campaign_warnings, normalize_radius_targets, radius_text
    from adloop.safety.guards import (
        SafetyViolation,
        check_blocked_operation,
        check_budget_cap,
    )
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("create_campaign", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    demand_gen_only = [
        name
        for name, value in (
            ("start_date", start_date),
            ("end_date", end_date),
            ("channels", channels),
            ("optimized_targeting", optimized_targeting),
        )
        if value
    ]
    if demand_gen_only:
        # Dropped silently, an end date would leave a campaign that never stops.
        details = [
            f"{', '.join(demand_gen_only)}: only set at creation for channel_type=\"DEMAND_GEN\"; "
            "this campaign would be created without them."
        ]
        if "start_date" in demand_gen_only or "end_date" in demand_gen_only:
            details.append(
                "For dates on a Search campaign: create it (it starts PAUSED), then set them with "
                "update_campaign(start_date=..., end_date=...)."
            )
        return {"error": "Validation failed", "details": details}

    normalized_display_network_enabled, alias_errors = _normalize_display_network_setting(
        display_network_enabled,
        display_expansion_enabled,
    )
    if alias_errors:
        return {"error": "Validation failed", "details": alias_errors}
    if normalized_display_network_enabled is None:
        normalized_display_network_enabled = False

    location_option, negative_location_option, location_errors = (
        _normalize_location_options(location_option, negative_location_option)
    )
    if location_errors:
        return {"error": "Validation failed", "details": location_errors}
    url_options, url_errors = _normalize_url_options(
        tracking_url_template, final_url_suffix, url_custom_parameters
    )
    if url_errors:
        return {"error": "Validation failed", "details": url_errors}
    # A new campaign has nothing to clear: only values that are set go in.
    url_options = {key: value for key, value in url_options.items() if value}
    radii, radius_errors = normalize_radius_targets(radius_targets)

    errors, warnings = _validate_campaign(
        config,
        campaign_name=campaign_name,
        daily_budget=daily_budget,
        bidding_strategy=bidding_strategy,
        target_cpa=target_cpa,
        target_roas=target_roas,
        channel_type=channel_type,
        keywords=keywords,
        geo_target_ids=geo_target_ids,
        language_ids=language_ids,
        customer_id=customer_id,
        search_partners_enabled=search_partners_enabled,
        display_network_enabled=normalized_display_network_enabled,
        max_cpc=max_cpc,
        has_radius=bool(radius_targets),
    )
    errors.extend(radius_errors)
    geo_exclude_ids, exclude_errors = _normalize_geo_exclude_ids(geo_exclude_ids, geo_target_ids)
    errors.extend(exclude_errors)
    schedule, schedule_errors = _validate_schedule(ad_schedule or [])
    errors.extend(schedule_errors)
    if keywords and not errors:
        from adloop.ads.keyword_urls import with_checked_pages

        keywords, errors, page_warnings = with_checked_pages(keywords)
        warnings.extend(page_warnings)
    if errors:
        return {"error": "Validation failed", "details": errors}

    try:
        check_budget_cap(daily_budget, config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    warnings.extend(_location_option_warnings(location_option, negative_location_option))
    warnings.extend(new_campaign_warnings(geo_target_ids, radii, location_option))
    target_changes: dict = {}
    if radii:
        target_changes["radius_targets"] = [radius_text(target) for target in radii]
    if geo_exclude_ids:
        target_changes["geo_exclude_ids"] = geo_exclude_ids
    if schedule:
        time_zone = _account_settings(config, customer_id)["time_zone"]
        target_changes["ad_schedule"] = schedule
        target_changes["account_time_zone"] = time_zone
        warnings.append(_time_zone_note(time_zone))
        # Only a warning: the new campaign is PAUSED, so nothing stops serving.
        # update_campaign double-confirms a live campaign's first schedule.
        warnings.append(
            f"Campaign '{campaign_name}' is created PAUSED. Once it is enabled it serves "
            "only inside these windows: no ads at other hours or on days without a window."
        )
    location_changes = {}
    if location_option:
        location_changes["location_option"] = location_option
    if negative_location_option:
        location_changes["negative_location_option"] = negative_location_option

    plan = ChangePlan(
        operation="create_campaign",
        entity_type="campaign",
        customer_id=customer_id,
        changes={
            "campaign_name": campaign_name,
            "daily_budget": daily_budget,
            "bidding_strategy": bidding_strategy.upper(),
            "target_cpa": target_cpa if target_cpa else None,
            "target_roas": target_roas if target_roas else None,
            "channel_type": channel_type.upper(),
            "ad_group_name": ad_group_name or campaign_name,
            "keywords": keywords,
            "geo_target_ids": geo_target_ids or [],
            "language_ids": language_ids or [],
            "search_partners_enabled": search_partners_enabled,
            "display_network_enabled": normalized_display_network_enabled,
            "max_cpc": max_cpc if max_cpc else None,
            **location_changes,
            **url_options,
            **target_changes,
        },
        apply_only_payload={"radius_create": radii} if radii else {},
    )
    store_plan(plan)
    preview = plan.to_preview()
    if warnings:
        preview["warnings"] = warnings
    return preview


def draft_ad_group(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_id: str = "",
    ad_group_name: str = "",
    keywords: list[dict] | None = None,
    cpc_bid_micros: int = 0,
) -> dict:
    """Draft a new ad group within an existing campaign — returns preview.

    Creates: AdGroup (ENABLED, SEARCH_STANDARD) + optional Keywords.
    Ads are NOT included — use draft_responsive_search_ad separately
    after the ad group is created.

    cpc_bid_micros: Optional ad-group-level CPC bid in micros. Only relevant
        for campaigns using MANUAL_CPC bidding.
    """
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("create_ad_group", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors = _validate_ad_group(
        campaign_id=campaign_id,
        ad_group_name=ad_group_name,
        keywords=keywords,
        cpc_bid_micros=cpc_bid_micros,
    )
    if errors:
        return {"error": "Validation failed", "details": errors}

    keywords = keywords or []
    preflight_errors, warnings = _preflight_ad_group_checks(
        config, customer_id, campaign_id, ad_group_name, keywords, cpc_bid_micros
    )
    if preflight_errors:
        return {"error": "Pre-flight check failed", "details": preflight_errors}
    from adloop.ads.keyword_urls import with_checked_pages

    keywords, page_errors, page_warnings = with_checked_pages(keywords)
    if page_errors:
        return {"error": "Validation failed", "details": page_errors}
    warnings = [*warnings, *page_warnings]

    plan = ChangePlan(
        operation="create_ad_group",
        entity_type="ad_group",
        customer_id=customer_id,
        changes={
            "campaign_id": campaign_id,
            "ad_group_name": ad_group_name,
            "keywords": keywords,
            "cpc_bid_micros": cpc_bid_micros,
        },
    )
    store_plan(plan)
    preview = plan.to_preview()
    if warnings:
        preview["warnings"] = warnings
    return preview


def update_campaign(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_id: str = "",
    bidding_strategy: str = "",
    target_cpa: float = 0,
    target_roas: float = 0,
    daily_budget: float = 0,
    geo_target_ids: list[str] | None = None,
    language_ids: list[str] | None = None,
    search_partners_enabled: bool | None = None,
    display_network_enabled: bool | None = None,
    display_expansion_enabled: bool | None = None,
    max_cpc: float = 0,
    location_option: str = "",
    negative_location_option: str = "",
    tracking_url_template: str | None = None,
    final_url_suffix: str | None = None,
    url_custom_parameters: list[dict] | None = None,
    keyword_match_type: str = "",
    geo_exclude_ids: list[str] | None = None,
    ad_schedule: list[dict] | None = None,
    end_date: str | None = None,
    start_date: str | None = None,
    radius_targets: list[dict] | None = None,
) -> dict:
    """Draft an update to an existing campaign — returns preview, does NOT execute.

    All parameters except campaign_id are optional — only include what you want
    to change. Geo/language targets are REPLACED entirely (not appended).
    A location option change shows the current value next to the new one.
    URL options: None leaves one unchanged, an empty string or list clears it;
    the preview shows the current values and an example click URL.
    keyword_match_type BROAD (campaign-level broad match on) needs Smart
    Bidding and a double confirmation; UNSPECIFIED turns it off.
    geo_exclude_ids and ad_schedule REPLACE the campaign's exclusions and
    windows: None leaves them unchanged, [] clears them. The preview shows the
    current values, and apply refuses if those changed after the preview.
    radius_targets REPLACES the areas around an address or coordinate the same
    way. Places and radius targets are separate lists: replacing one leaves the
    other active, and the preview says so. geo_target_ids=[] is allowed only
    together with radius_targets, to move a campaign from places to a radius.
    start_date (YYYY-MM-DD, the first day the campaign runs, today or later):
    None leaves it unchanged. Google refuses it once the campaign has started.
    end_date (YYYY-MM-DD, the last day the campaign runs): None leaves it
    unchanged, "" removes it so the campaign runs indefinitely, which needs a
    double confirmation. Both are days on the account's calendar: "today" is
    the date in the account time zone, not in UTC.
    """
    from adloop.safety.guards import (
        SafetyViolation,
        check_bid_increase,
        check_blocked_operation,
        check_budget_cap,
    )
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("update_campaign", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors = []
    warnings = []

    normalized_display_network_enabled, alias_errors = _normalize_display_network_setting(
        display_network_enabled,
        display_expansion_enabled,
    )
    errors.extend(alias_errors)

    location_option, negative_location_option, location_errors = (
        _normalize_location_options(location_option, negative_location_option)
    )
    errors.extend(location_errors)
    url_options, url_errors = _normalize_url_options(
        tracking_url_template, final_url_suffix, url_custom_parameters
    )
    errors.extend(url_errors)

    keyword_match_type = (keyword_match_type or "").strip().upper()
    if keyword_match_type and keyword_match_type not in _CAMPAIGN_KEYWORD_MATCH_TYPES:
        errors.append(
            "keyword_match_type must be BROAD (campaign-level broad match on) or "
            f"UNSPECIFIED (off), got '{keyword_match_type}'"
        )

    campaign_id = str(campaign_id or "").strip()
    if not campaign_id:
        errors.append("campaign_id is required")
    elif not campaign_id.isdigit():
        errors.append(f"campaign_id must be numeric, got '{campaign_id}'")

    bs = bidding_strategy.upper() if bidding_strategy else ""
    if bs and bs not in _VALID_BIDDING_STRATEGIES:
        errors.append(
            f"bidding_strategy must be one of {sorted(_VALID_BIDDING_STRATEGIES)}, "
            f"got '{bidding_strategy}'"
        )
    if bs == "TARGET_CPA" and not target_cpa:
        errors.append("target_cpa is required when bidding_strategy is TARGET_CPA")
    if bs == "TARGET_ROAS" and not target_roas:
        errors.append("target_roas is required when bidding_strategy is TARGET_ROAS")
    if not errors:
        bs, target_errors = _strategy_for_target(
            config, customer_id, campaign_id, bs, target_cpa, target_roas
        )
        errors.extend(target_errors)
    if max_cpc < 0:
        errors.append("max_cpc cannot be negative")

    if daily_budget and daily_budget <= 0:
        errors.append("daily_budget must be greater than 0")

    if daily_budget:
        try:
            check_budget_cap(daily_budget, config.safety)
        except SafetyViolation as e:
            errors.append(str(e))

    from adloop.ads.locations import location_change, normalize_radius_targets

    if geo_target_ids is not None and len(geo_target_ids) == 0 and not radius_targets:
        errors.append(
            "geo_target_ids cannot be empty — provide at least one geo target, or radius_targets "
            "in the same call to serve only within a radius"
        )
    if radius_targets is not None:
        radius_targets, radius_errors = normalize_radius_targets(radius_targets)
        errors.extend(radius_errors)
    if geo_exclude_ids is not None:
        geo_exclude_ids, exclude_errors = _normalize_geo_exclude_ids(geo_exclude_ids, geo_target_ids)
        errors.extend(exclude_errors)
    if ad_schedule is not None:
        from adloop.ads.assets import _validate_schedule

        ad_schedule, schedule_errors = _validate_schedule(ad_schedule)
        errors.extend(schedule_errors)
    # Dates: only the format here. Whether a date is in the past is judged
    # below on the account's calendar, once the campaign has been read.
    if end_date is not None or start_date is not None:
        from adloop.ads.assets import _iso_date
    if end_date is not None:
        end_date = str(end_date).strip()
        if end_date and not _iso_date(end_date):
            errors.append(f"end_date '{end_date}' must be a date YYYY-MM-DD")
    if start_date is not None:
        start_date = str(start_date).strip()
        if not _iso_date(start_date):
            errors.append(f"start_date '{start_date}' must be a date YYYY-MM-DD (it cannot be removed)")
        elif end_date and _iso_date(end_date) and start_date > end_date:
            errors.append(f"start_date {start_date} is after end_date {end_date}")
    if max_cpc:
        strategy_for_cap = bs or _campaign_bidding_strategy(config, customer_id, campaign_id)
        if strategy_for_cap is None:
            errors.append("campaign_id was not found")
        elif strategy_for_cap != "TARGET_SPEND":
            errors.append("max_cpc requires TARGET_SPEND bidding_strategy")
        else:
            # Only a ceiling that already exists has a baseline; a campaign
            # switching to Maximize Clicks has none to compare against.
            current_ceiling = _current_campaign_cpc_ceiling(config, customer_id, campaign_id)
            try:
                check_bid_increase(current_ceiling or 0, max_cpc, config.safety)
            except SafetyViolation as e:
                errors.append(str(e))

    has_any_change = any([
        bs,
        target_cpa,
        target_roas,
        daily_budget,
        geo_target_ids is not None,
        language_ids is not None,
        search_partners_enabled is not None,
        normalized_display_network_enabled is not None,
        max_cpc,
        location_option,
        negative_location_option,
        url_options,
        keyword_match_type,
        geo_exclude_ids is not None,
        ad_schedule is not None,
        end_date is not None,
        start_date is not None,
        radius_targets is not None,
    ])
    if not has_any_change:
        errors.append("No changes specified — provide at least one parameter to update")

    if errors:
        return {"error": "Validation failed", "details": errors}

    if language_ids is not None:
        warnings.append(
            "On a Search campaign: " + _SEARCH_LANGUAGE_WARNING
            if language_ids
            else _LANGUAGE_CLEAR_WARNING
        )

    if bs == "MANUAL_CPC":
        warnings.append(
            "MANUAL_CPC bidding requires constant monitoring. Consider using "
            "MAXIMIZE_CONVERSIONS or TARGET_CPA for automated optimization."
        )

    if daily_budget and target_cpa > 0 and daily_budget < 5 * target_cpa:
        from adloop.ads.currency import format_currency, get_currency_code
        currency_code = get_currency_code(config, customer_id)
        warnings.append(
            f"Daily budget {format_currency(daily_budget, currency_code)} is less than 5x target CPA "
            f"{format_currency(target_cpa, currency_code)}. 5x is AdLoop's rule of thumb, not a "
            f"Google requirement; Google's low-traffic troubleshooting guide suggests a daily "
            f"budget of 2 to 3 times the target CPA."
        )

    # Surface negative geo exclusions that will survive a positive-geo
    # replacement. Issue #32: the previous implementation silently dropped
    # negative location criteria along with positive ones during a geo
    # replace — users only noticed when excluded-region traffic appeared in
    # reports. Negatives are now preserved (see ``_apply_update_campaign``);
    # this preview note makes the preserved-set explicit so the change is
    # auditable rather than implicit.
    preserved_negative_geos: list[str] = []
    if geo_target_ids is not None and geo_exclude_ids is None and campaign_id:
        preserved_negative_geos = _existing_negative_geo_exclusions(
            config, customer_id, campaign_id
        )
        if preserved_negative_geos:
            warnings.append(
                "Negative geo exclusions on this campaign will be PRESERVED "
                f"(geo_target_constant IDs: {sorted(preserved_negative_geos)}). "
                "Only positive geo targets are being replaced. To remove a "
                "negative exclusion, use remove_entity with "
                'entity_type="campaign_criterion".'
            )

    locations: dict = {"changes": {}, "payload": {}, "warnings": []}
    if geo_target_ids is not None or radius_targets is not None:
        locations = location_change(config, customer_id, campaign_id, geo_target_ids, radius_targets)
        if "error" in locations:
            return {"error": locations["error"]}
        warnings.extend(locations["warnings"])

    current_locations: dict = {}
    if location_option or negative_location_option:
        current_locations = _current_location_options(config, customer_id, campaign_id)
        if current_locations is None:
            return {"error": f"Campaign {campaign_id} was not found in this account"}
        # Warn about a change, not about a value the campaign already has.
        warnings.extend(_location_option_warnings(
            location_option
            if location_option != current_locations["location_option"] else "",
            negative_location_option
            if negative_location_option != current_locations["negative_location_option"]
            else "",
        ))
    current_urls: dict = {}
    url_example: dict = {}
    if url_options:
        current_urls = _current_url_options(config, customer_id, campaign_id)
        if current_urls is None:
            return {"error": f"Campaign {campaign_id} was not found in this account"}
        for field in _URL_OPTION_FIELDS:
            if field in url_options and not url_options[field] and current_urls[field]:
                warnings.append(
                    f"Removes the campaign's {field} (currently {current_urls[field]!r})."
                )
        if current_urls["final_url"]:
            effective = {
                field: url_options.get(field, current_urls[field])
                for field in _URL_OPTION_FIELDS
            }
            url_example = _example_click_urls(current_urls["final_url"], effective)

    current_start_date = current_end_date = None
    end_date_removed = False
    if start_date is not None or end_date is not None:
        from adloop.ads.assets import _today_in

        stored = _current_campaign_dates(config, customer_id, campaign_id)
        if stored is None:
            return {"error": f"Campaign {campaign_id} was not found in this account"}
        current_start_date, current_end_date = stored["start_date"], stored["end_date"]
        time_zone = stored["time_zone"]
        # Google reads both dates on the account's calendar, so "today" is the
        # account's date. UTC's would refuse today's date every evening in an
        # American account, and call a campaign that starts tomorrow started.
        today = _today_in(time_zone)
        calendar = f"the account time zone{f' ({time_zone})' if time_zone else ''}"
        start_given, end_given = start_date is not None, end_date is not None
        if start_date == current_start_date:
            start_date = None  # already so: nothing to change for this field
        if end_date == current_end_date:
            end_date = None

        date_errors: list[str] = []
        if start_date is not None:
            if start_date < today:
                date_errors.append(f"start_date {start_date} is in the past (today is {today} in {calendar})")
            elif current_start_date and current_start_date <= today:
                # Google: CANNOT_MODIFY_START_DATE_IF_ALREADY_STARTED.
                return {
                    "error": f"Campaign {campaign_id} already started on {current_start_date}; Google does "
                    "not allow changing the start date of a campaign that has started."
                }
            elif not end_given and current_end_date and start_date > current_end_date:
                date_errors.append(
                    f"start_date {start_date} is after the campaign's end date {current_end_date}; "
                    "pass a later end_date in the same call"
                )
        if end_date:
            if end_date < today:
                date_errors.append(f"end_date {end_date} is in the past (today is {today} in {calendar})")
            elif not start_given and current_start_date and end_date < current_start_date:
                date_errors.append(
                    f"end_date {end_date} is before the campaign's start date {current_start_date}"
                )
        if date_errors:
            return {"error": "Validation failed", "details": date_errors}

        if start_date is not None:
            warnings.append(
                f"The campaign can serve from {start_date} (start of that day in {calendar}) "
                "once it is enabled."
            )
        if end_date:
            warnings.append(
                f"The campaign stops serving after {end_date} (end of that day in {calendar})."
            )
        elif end_date is not None:
            # Like clearing an ad schedule: the campaign serves where it would
            # have stopped, so it takes the second confirmation.
            end_date_removed = True
            warnings.append(
                f"Removes the end date (currently {current_end_date}): the campaign runs "
                "indefinitely. It no longer stops on that day and keeps serving and spending "
                "until someone pauses it."
            )

    current_match: dict = {}
    broad_on = False
    leaves_smart = bool(bs) and bs not in _SMART_BIDDING_STRATEGIES
    if keyword_match_type or leaves_smart:
        current_match = _current_keyword_match_type(config, customer_id, campaign_id)
        if current_match is None:
            return {"error": f"Campaign {campaign_id} was not found in this account"}
        is_broad = current_match["keyword_match_type"] == "BROAD"
        broad_on = keyword_match_type == "BROAD" and not is_broad
        # Same rule as BROAD keywords: no broad match without Smart Bidding. A
        # bidding change in the same plan counts, since both apply in one mutate.
        broad_error = _broad_match_bidding_error(
            keyword_match_type, bs, current_match["bidding_strategy"], is_broad
        )
        if broad_error:
            return {"error": "Validation failed", "details": [broad_error]}
        if broad_on:
            warnings.append(_BROAD_ON_WARNING)
        if keyword_match_type == "UNSPECIFIED" and is_broad:
            warnings.append(_BROAD_OFF_WARNING)
            if leaves_smart:
                warnings.append(
                    f"Under {bs} the keywords already converted to broad match "
                    "keep matching broadly without Smart Bidding. Replace them with "
                    "phrase or exact match keywords."
                )

    target_changes: dict = {}
    targets_need_double_confirm = False
    if geo_exclude_ids is not None or ad_schedule is not None:
        from adloop.ads.assets import _campaign_schedule

        campaign, current_windows = _campaign_schedule(config, customer_id, campaign_id)
        if campaign is None:
            return {"error": f"Campaign {campaign_id} was not found in this account"}
        if campaign["status"] == "REMOVED":
            return {"error": f"Campaign {campaign_id} is removed"}
        if geo_exclude_ids and geo_target_ids is None:
            # Google keeps one location criterion per campaign and place, so
            # excluding a current target is rejected with IMMUTABLE_FIELD.
            overlap = sorted(
                set(geo_exclude_ids) & set(_existing_positive_geo_targets(config, customer_id, campaign_id))
            )
            if overlap:
                return {
                    "error": (
                        f"geo_exclude_ids {overlap} are current geo targets of campaign "
                        f"{campaign_id}. A location cannot be targeted and excluded at once: "
                        "pass geo_target_ids without them in the same call."
                    )
                }
        replacements = []
        if geo_exclude_ids is not None:
            replacements.append(_geo_exclude_replacement(config, customer_id, campaign_id, geo_exclude_ids))
        if ad_schedule is not None:
            replacements.append(_ad_schedule_replacement(campaign, current_windows, ad_schedule))
        for replacement_changes, replacement_warnings, double_confirm in replacements:
            target_changes.update(replacement_changes)
            warnings.extend(replacement_warnings)
            targets_need_double_confirm = targets_need_double_confirm or double_confirm

    # A budget can be shared by several campaigns, and a portfolio bid
    # strategy too: say who else a budget change reaches, and that a bidding
    # change takes the campaign out of its portfolio. Both need a double
    # confirmation, and apply re-checks the state the preview showed.
    shared: dict = {}
    requires_double_confirm = targets_need_double_confirm or end_date_removed
    if daily_budget or bs or max_cpc:
        shared = _budget_and_bidding_context(
            config, customer_id, campaign_id,
            budget=bool(daily_budget), portfolio=bool(bs or max_cpc),
        )
        if shared is None:
            return {"error": f"Campaign {campaign_id} was not found in this account"}
    if daily_budget and shared["budget_shared_with"]:
        others = ", ".join(f"'{c['name']}' ({c['id']})" for c in shared["budget_shared_with"])
        warnings.append(
            f"Shared budget: '{shared['budget_name']}' also funds {others}. The new "
            "amount is the daily budget of ALL of them together, not of this campaign "
            "alone. To change only this campaign, give it its own budget first "
            "(draft_shared_budget_assignment with remove=true)."
        )
        requires_double_confirm = True
    if (bs or max_cpc) and shared.get("bidding_strategy_resource"):
        others = ", ".join(f"'{c['name']}'" for c in shared["portfolio_shared_with"]) or "no other campaigns"
        warnings.append(
            f"Portfolio bid strategy: this campaign uses '{shared['portfolio_name']}' "
            f"(also used by {others}). This change gives the campaign its own strategy "
            "and takes it out of the portfolio; the portfolio and its other campaigns stay "
            "as they are. To change the portfolio's targets for all of them, use draft_bid_strategy."
        )
        requires_double_confirm = True

    # Under Google's API a bid strategy change without a target clears the
    # target the campaign has. Say so, and what it was.
    current_targets: dict = {}
    if bs:
        given = {"target_cpa": target_cpa, "target_roas": target_roas}
        current_targets = {
            name: shared[name] for name in given if shared.get(name) and shared[name] != given[name]
        }
        for name, value in current_targets.items():
            if given[name]:
                continue
            words = "target CPA" if name == "target_cpa" else "target ROAS"
            if bs in _TARGET_STRATEGIES[name]:
                requires_double_confirm = True
                warnings.append(
                    f"Removes the campaign's {words} (currently {value}): Google then spends the whole "
                    "daily budget, whatever each conversion costs or returns. To keep it, pass "
                    f"{name}={value} in the same call."
                )
            else:
                warnings.append(f"The campaign's {words} (currently {value}) does not carry over to {bs}.")

    changes: dict = {"campaign_id": campaign_id}
    if daily_budget:
        changes["current_daily_budget"] = shared["budget_amount"]
        changes["budget_name"] = shared["budget_name"]
        # Pinned: apply refuses if the campaign's budget or its sharing changed.
        changes["budget_resource"] = shared["budget_resource"]
        changes["budget_shared_with"] = sorted(c["id"] for c in shared["budget_shared_with"])
    if bs or max_cpc:
        changes["bidding_strategy_resource"] = shared["bidding_strategy_resource"]
    if bs:
        if shared.get("bidding_strategy_type"):
            changes["current_bidding_strategy"] = shared["bidding_strategy_type"]
        changes["bidding_strategy"] = bs
        for name, value in current_targets.items():
            changes[f"current_{name}"] = value
            changes[name] = ""  # cleared, unless a new value follows
    if target_cpa:
        changes["target_cpa"] = target_cpa
    if target_roas:
        changes["target_roas"] = target_roas
    if daily_budget:
        changes["daily_budget"] = daily_budget
    changes.update(locations["changes"])
    if language_ids is not None:
        changes["language_ids"] = language_ids
    if search_partners_enabled is not None:
        changes["search_partners_enabled"] = search_partners_enabled
    if normalized_display_network_enabled is not None:
        changes["display_network_enabled"] = normalized_display_network_enabled
    if max_cpc:
        changes["max_cpc"] = max_cpc
    if location_option:
        changes["current_location_option"] = current_locations["location_option"]
        changes["location_option"] = location_option
    if negative_location_option:
        changes["current_negative_location_option"] = (
            current_locations["negative_location_option"]
        )
        changes["negative_location_option"] = negative_location_option
    for field in _URL_OPTION_FIELDS:
        if field in url_options:
            changes[f"current_{field}"] = current_urls[field]
            changes[field] = url_options[field]
    if end_date is not None:
        changes["current_end_date"] = current_end_date
        changes["end_date"] = end_date
    if start_date is not None:
        changes["current_start_date"] = current_start_date
        changes["start_date"] = start_date

    if keyword_match_type:
        changes["current_keyword_match_type"] = current_match["keyword_match_type"]
        changes["keyword_match_type"] = keyword_match_type
    if broad_on:
        requires_double_confirm = True
    changes.update(target_changes)
    if set(changes) == {"campaign_id"}:
        return {"error": f"Campaign {campaign_id} already has these values; nothing to change"}

    plan = ChangePlan(
        operation="update_campaign",
        entity_type="campaign",
        entity_id=campaign_id,
        customer_id=customer_id,
        changes=changes,
        # Apply refuses if a target was set or changed after the preview.
        apply_only_payload={
            **({"pinned_targets": {name: shared.get(name) or 0 for name in _TARGET_STRATEGIES}} if bs else {}),
            **locations["payload"],
        },
        requires_double_confirm=requires_double_confirm,
    )
    store_plan(plan)
    preview = plan.to_preview()
    if warnings:
        preview["warnings"] = warnings
    if preserved_negative_geos:
        preview["preserved_negative_geo_target_ids"] = sorted(
            preserved_negative_geos
        )
    if url_example:
        preview["example_click"] = url_example
    return preview


def draft_image_assets(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_id: str = "",
    image_paths: list[str] | None = None,
    image_urls: list[str] | None = None,
    upload_ids: list[str] | None = None,
    scope: str = "",
    field_types: list[str] | None = None,
) -> dict:
    """Draft image assets from local files, public image URLs and/or uploads.

    URL images are fetched now (public addresses only, pinned against DNS
    rebinding, capped at Google's 5120 KB limit) and their sha256 is kept
    in the plan; apply re-fetches and refuses if the bytes changed. Uploads
    (``up_...`` ids from the upload card or link) are pinned the same way.

    Google links AD_IMAGE to campaigns and BUSINESS_LOGO to campaigns or the
    account. A campaign link defaults to AD_IMAGE. Account scope has to be
    explicit (``scope="account"``) and takes BUSINESS_LOGO only, named in
    ``field_types``: one entry per image, in the order uploads, paths, URLs.
    """
    from adloop.ads.assets import (
        _account_logo_refusal,
        _account_scope_warning,
        resolve_scope,
        scope_entity,
    )
    from adloop.runtime import deployment_mode
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    image_paths = list(image_paths or [])
    image_urls = list(image_urls or [])

    if image_paths and deployment_mode() == "server":
        return {
            "error": (
                "image_paths can't be used here: local file paths aren't "
                "available on a hosted server; pass image_urls (public "
                "https/http links to PNG, JPEG or GIF images) instead."
            )
        }

    try:
        check_blocked_operation("create_image_assets", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    scope, campaign_id, _, errors = resolve_scope(scope, campaign_id, "", allowed=("campaign", "account"))
    validated_images, image_errors = _validate_image_assets(
        image_paths, image_urls, list(upload_ids or [])
    )
    errors.extend(image_errors)
    if not errors:
        errors.extend(_assign_image_field_types(validated_images, scope, field_types))
    if not errors and scope == "account":
        refusal = _account_logo_refusal(
            config, customer_id, sum(image["field_type"] == "BUSINESS_LOGO" for image in validated_images)
        )
        if refusal:
            errors.append(refusal)
    if errors:
        return {"error": "Validation failed", "details": errors}

    entity_type, entity_id = scope_entity(scope, customer_id, campaign_id, "")
    plan = ChangePlan(
        operation="create_image_assets",
        entity_type=entity_type,
        entity_id=entity_id,
        customer_id=customer_id,
        changes={
            "scope": scope,
            "campaign_id": campaign_id,
            "images": validated_images,
            "summary": [_describe_image(image) for image in validated_images],
            "field_types": [image["field_type"] for image in validated_images],
        },
    )
    store_plan(plan)
    preview = plan.to_preview()
    if scope == "account":
        preview["warnings"] = [_account_scope_warning("business logos")]
    return preview


def draft_sitelinks(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    campaign_id: str = "",
    sitelinks: list[dict] | None = None,
    scope: str = "",
) -> dict:
    """Draft sitelink extensions for a campaign or the account — returns preview, does NOT execute.

    The scope follows campaign_id; account level has to be explicit
    (``scope="account"``), it is never inferred from an empty campaign_id.

    sitelinks: list of dicts, each with:
        - link_text (str, required, max 25 chars) — the clickable text
        - final_url (str, required) — where the sitelink points
        - description1 (str, optional, max 35 chars) — first description line
        - description2 (str, optional, max 35 chars) — second description line
        - start_date / end_date (str, optional, YYYY-MM-DD) — first and last day it shows
    campaign_id: the campaign to attach sitelinks to
    """
    from adloop.ads.early_check import refused_by_google
    from adloop.ads.assets import (
        _account_scope_warning,
        _past_end_date_warning,
        _show_date_errors,
        resolve_scope,
        scope_entity,
    )
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation("create_sitelinks", config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    scope, campaign_id, _, errors = resolve_scope(scope, campaign_id, "", allowed=("campaign", "account"))
    if errors:
        return {"error": "Validation failed", "details": errors}
    if not sitelinks:
        return {"error": "At least one sitelink is required"}

    warnings = []
    validated = []

    for i, sl in enumerate(sitelinks):
        link_text = sl.get("link_text", "").strip()
        final_url = sl.get("final_url", "").strip()
        desc1 = sl.get("description1", "").strip()
        desc2 = sl.get("description2", "").strip()

        if not link_text:
            errors.append(f"Sitelink {i + 1}: link_text is required")
        elif len(link_text) > 25:
            errors.append(
                f"Sitelink {i + 1}: link_text '{link_text}' is {len(link_text)} chars (max 25)"
            )
        if not final_url:
            errors.append(f"Sitelink {i + 1}: final_url is required")
        if desc1 and len(desc1) > 35:
            errors.append(
                f"Sitelink {i + 1}: description1 is {len(desc1)} chars (max 35)"
            )
        if desc2 and len(desc2) > 35:
            errors.append(
                f"Sitelink {i + 1}: description2 is {len(desc2)} chars (max 35)"
            )
        if desc2 and not desc1:
            warnings.append(
                f"Sitelink {i + 1}: description2 without description1 — Google may ignore it"
            )

        dates = {
            field: str(sl.get(field) or "").strip() for field in ("start_date", "end_date")
        }
        errors.extend(_show_date_errors(f"Sitelink {i + 1}: ", **dates))
        warnings.extend(_past_end_date_warning(config, customer_id, f"Sitelink {i + 1}: ", dates["end_date"]))

        validated.append({
            "link_text": link_text,
            "final_url": final_url,
            "description1": desc1,
            "description2": desc2,
            **{field: value for field, value in dates.items() if value},
        })

    if errors:
        return {"error": "Validation failed", "details": errors}

    sitelink_urls = [sl["final_url"] for sl in validated]
    url_checks, url_warnings = _validate_urls(sitelink_urls)
    bad_urls = {u: err for u, err in url_checks.items() if err}
    if bad_urls:
        return {
            "error": "URL validation failed — sitelinks MUST point to working URLs",
            "details": [
                f"'{url}' is not reachable: {err}" for url, err in bad_urls.items()
            ],
        }
    warnings.extend(f"'{url}': {msg}" for url, msg in url_warnings.items())

    if len(validated) < 2:
        warnings.append(
            "Google recommends at least 4 sitelinks per campaign. "
            "Fewer than 2 may not show at all."
        )
    elif len(validated) < 4:
        warnings.append(
            f"Only {len(validated)} sitelinks — Google recommends at least 4 for "
            f"maximum ad real estate."
        )

    if scope == "account":
        warnings.append(_account_scope_warning("sitelinks"))

    entity_type, entity_id = scope_entity(scope, customer_id, campaign_id, "")
    plan = ChangePlan(
        operation="create_sitelinks",
        entity_type=entity_type,
        entity_id=entity_id,
        customer_id=customer_id,
        changes={"scope": scope, "campaign_id": campaign_id, "sitelinks": validated},
    )
    if refused := refused_by_google(config, plan):
        return refused
    store_plan(plan)
    preview = plan.to_preview()
    if warnings:
        preview["warnings"] = warnings
    return preview


# ---------------------------------------------------------------------------
# confirm_and_apply — the only function that actually mutates an ad account
# (Google Ads here; Reddit plans are dispatched to adloop.reddit.write and
# Tag Manager plans to adloop.gtm.write)
# ---------------------------------------------------------------------------


def _extract_error_message(exc: Exception) -> str:
    """Extract a meaningful error message from Google Ads API exceptions.

    GoogleAdsException.__init__ doesn't call super().__init__(), so str(e)
    returns ''. This function digs into the failure proto to surface the
    actual error code, message, and trigger values.
    """
    try:
        from google.ads.googleads.errors import GoogleAdsException

        from adloop.ads.policy import findings_of, in_words

        if isinstance(exc, GoogleAdsException) and exc.failure:
            parts = []
            for error in exc.failure.errors:
                # The client returns proto-plus messages, on which WhichOneof
                # does not exist; read the underlying protobuf instead.
                pb = type(error).pb(error) if hasattr(type(error), "pb") else error
                code_field = pb.error_code.WhichOneof("error_code")
                code_name = "UNKNOWN"
                if code_field:
                    number = getattr(pb.error_code, code_field)
                    enum = pb.error_code.DESCRIPTOR.fields_by_name[code_field].enum_type
                    value = enum.values_by_number.get(number)
                    code_name = value.name if value else str(number)
                line = f"[{code_field}={code_name}]"
                if pb.message:
                    line += f" {pb.message}"
                if pb.HasField("trigger"):
                    kind = pb.trigger.WhichOneof("value")
                    if kind:
                        line += f" (trigger: {getattr(pb.trigger, kind)})"
                if findings := findings_of(pb):
                    line += f" ({in_words(findings)})"
                parts.append(line)
            if parts:
                msg = "; ".join(parts)
                if exc.request_id:
                    msg += f" [request_id={exc.request_id}]"
                return msg
    except Exception:
        pass

    fallback = str(exc)
    return fallback if fallback else repr(exc)


def _partial_upload_message(e: object) -> str:
    """The human-readable half of a ``PARTIAL_UPLOAD`` answer.

    The raw ``error`` and this message both reach the caller, so they must not
    disagree about what is safe to do next. When a batch's fate is unknown the
    message names exactly those CSV lines and tells the caller to check the
    conversion action first. The resume hint names the first row of the *next*
    batch, never the uncertain batch's own first line (that invites a
    duplicate upload), and it is ``None`` when nothing follows.
    """
    if getattr(e, "unknown_status", False):
        first, last = e.uncertain_lines
        rest = (
            f"Draft the remaining rows from line {e.resume_from_line}."
            if e.resume_from_line is not None
            else "No rows remain after these."
        )
        return (
            f"{e.uncertain_rows} row(s) in lines {first}-{last} may or may not "
            "have been received: check the conversion action for them first. "
            f"{rest} The plan is no longer pending, so it cannot resend "
            "anything."
        )
    return (
        f"{e.sent_total} row(s) were sent; the plan is no longer pending, so "
        "confirming it again cannot resend them. Resume the CSV at line "
        f"{e.resume_from_line} and draft the rest as a new upload."
    )


def confirm_and_apply(
    config: AdLoopConfig,
    *,
    plan_id: str = "",
    dry_run: bool = True,
) -> dict:
    """Execute a previously previewed change.

    Defaults to dry_run=True. The caller must explicitly pass dry_run=False
    to make real changes.
    """
    from adloop.safety.audit import log_mutation
    from adloop.safety.preview import claim_plan, get_plan, remove_plan, store_plan

    plan = get_plan(plan_id)
    if plan is None:
        return {
            "error": f"No pending plan found with id '{plan_id}'. "
            "Plans expire when the MCP server restarts.",
        }

    from adloop.safety.approval import plan_names
    from adloop.safety.guards import blocked_plan_refusal

    # Read before anything runs: the audit log names what a plan holds by ID.
    names = plan_names(config, plan)
    if (refusal := blocked_plan_refusal(config, plan, dry_run=dry_run, names=names)) is not None:
        return refusal

    from adloop.safety.extensions import family_for

    # A plan family the host registered (its own settings, for example).
    family = family_for(plan.operation)
    # "Live changes off" guards ad and analytics accounts; a family that
    # touches none of them keeps its normal flow.
    live_changes_guard = config.safety.require_dry_run and (
        family is None or family.ad_account_change
    )
    forced_by_config = bool(live_changes_guard) and not dry_run
    if live_changes_guard:
        dry_run = True

    from adloop.ga4.write import GA4_OPERATIONS

    is_reddit = plan.operation.startswith("reddit_")
    is_microsoft = plan.operation.startswith("microsoft_")
    is_linkedin = plan.operation.startswith("linkedin_")
    is_meta = plan.operation.startswith("meta_")
    is_gtm = plan.operation.startswith("gtm_")
    is_gsc = plan.operation.startswith("gsc_")
    is_ga4 = plan.operation in GA4_OPERATIONS
    # Google Ads calls without a validate_only field: the dry run re-reads the
    # target instead, like the platforms above.
    is_ads_reread = plan.operation == "dismiss_recommendations"
    # Conversion tracking setup spans GA4 and Google Ads: its dry run sends
    # the Ads steps with validate_only and re-reads the GA4 ones.
    is_setup = plan.operation == "conversion_tracking_setup"
    platform_label = (
        family.label if family is not None
        else "Google Ads and Google Analytics" if is_setup
        else "Reddit Ads" if is_reddit
        else "Microsoft Advertising" if is_microsoft
        else "LinkedIn Ads" if is_linkedin
        else "Meta Ads" if is_meta
        else "Google Tag Manager" if is_gtm
        else "Google Search Console" if is_gsc
        else "Google Analytics" if is_ga4
        else "Google Ads"
    )
    # ``plan.changes`` is the summary a preview may show; upload rows carry raw
    # PII in ``plan.apply_only_payload``, which never reaches the audit log or
    # a dry-run response.

    if dry_run:
        preflight_checks: dict | None = None
        validation: dict | None = None
        # Either way a failed check leaves dry_run_result unset, so two-phase
        # apply keeps refusing the real write.
        try:
            if family is not None:
                preflight_checks = family.preflight(config, plan)
            elif is_reddit or is_gtm or is_microsoft or is_linkedin or is_meta or is_gsc:
                # These platforms have no validate-only mode for these calls;
                # the dry run re-reads the target and re-runs the safety checks
                # against live values.
                from adloop.gsc.write import preflight as gsc_preflight
                from adloop.gtm.write import preflight as gtm_preflight
                from adloop.linkedin_ads.write import preflight as linkedin_preflight
                from adloop.meta_ads.write import preflight as meta_preflight
                from adloop.microsoft_ads.write import preflight as microsoft_preflight
                from adloop.reddit.write import preflight as reddit_preflight

                preflight = (
                    reddit_preflight if is_reddit
                    else microsoft_preflight if is_microsoft
                    else linkedin_preflight if is_linkedin
                    else meta_preflight if is_meta
                    else gsc_preflight if is_gsc
                    else gtm_preflight
                )
                preflight_checks = preflight(config, plan)
            elif is_ga4:
                # The GA4 Admin API has no validate-only mode either; a
                # key-event deletion re-reads its target, a creation has no
                # checks (preflight returns None).
                from adloop.ga4.write import preflight as ga4_preflight

                preflight_checks = ga4_preflight(config, plan)
            elif is_ads_reread:
                # DismissRecommendation has no validate_only field, and the
                # validate-only client refuses it; re-read the targets instead.
                from adloop.ads.recommendations import preflight as rec_preflight

                preflight_checks = rec_preflight(config, plan)
            elif is_setup:
                from adloop.conversion_setup import preflight as setup_preflight

                preflight_checks = setup_preflight(config, plan)
            else:
                # Google Ads checks the exact mutates with validate_only=True
                # and executes nothing.
                validation = _validate_with_google(config, plan)
        except Exception as e:
            error_message = _extract_error_message(e)
            from adloop.safety.outcomes import PartialApplyError

            if isinstance(e, PartialApplyError):
                # A platform's check-only mode created something after all: the
                # plan must not run again, and "nothing was changed" is untrue.
                _retire_plan(plan)
                unlogged = _log_apply_outcome(config, plan, "partial_apply", error_message, names=names)
                return {
                    "status": "PARTIAL_APPLY",
                    "plan_id": plan.plan_id,
                    "operation": plan.operation,
                    "error": error_message,
                    "created": e.created,
                    "message": "The dry run changed the account, so the plan was retired. Read the account back "
                    "before drafting anything again.",
                    **unlogged,
                }
            # Google reports per-conversion errors by request index; the upload
            # appliers translate them into CSV lines before raising.
            from adloop.ads.conversion_actions import PartialUploadError
            from adloop.ads.validate_only import ValidateOnlyFailure

            row_errors = (
                e.row_errors if isinstance(e, PartialUploadError) else []
            )
            # A validate-only partial failure is not a broken request: Google
            # rejected some operations and the apply would carry out the rest.
            # Saying "the real apply would fail the same way" is only true when
            # the request as a whole was rejected.
            partial_rejection = (
                isinstance(e, ValidateOnlyFailure)
                and getattr(e, "failure", None) is not None
            )
            log_mutation(
                config.safety.log_file,
                operation=plan.operation,
                customer_id=plan.customer_id,
                entity_type=plan.entity_type,
                entity_id=plan.entity_id,
                changes=plan.changes,
                dry_run=True,
                names=names,
                result="dry_run_failed",
                error=error_message,
            )
            # Kept on the plan, so an exception can be asked for exactly these.
            from adloop.ads.policy import policy_findings, refusal_fields

            refused_before, plan.policy_refusal = plan.policy_refusal, policy_findings(e)
            if plan.policy_refusal or refused_before:
                store_plan(plan)
            checked_against = (
                "checked each step (Google Ads in validate-only mode, Google "
                "Analytics by re-reading the property)"
                if is_setup
                else f"re-checked the target against {platform_label}"
                if family is not None or is_reddit or is_microsoft or is_linkedin or is_meta or is_gtm or is_gsc or is_ga4 or is_ads_reread
                else "sent the change to Google Ads in validate-only mode"
            )
            return {
                "status": "DRY_RUN_FAILED",
                "plan_id": plan.plan_id,
                "operation": plan.operation,
                "error": error_message,
                **({"row_errors": row_errors} if row_errors else {}),
                **refusal_fields(plan),
                "message": (
                    f"The dry run {checked_against} and found a problem; "
                    "nothing was changed. "
                    + (
                        "Google rejected part of the request — the apply would "
                        "carry out the rest and report these operations again. "
                        if partial_rejection
                        else "The real apply would fail the same way. "
                    )
                    + "Fix the cause and draft again."
                ),
            }
        log_mutation(
            config.safety.log_file,
            operation=plan.operation,
            customer_id=plan.customer_id,
            entity_type=plan.entity_type,
            entity_id=plan.entity_id,
            changes=plan.changes,
            dry_run=True,
            names=names,
            result="dry_run_success",
        )
        if plan.dry_run_result is None or plan.policy_refusal:
            plan.policy_refusal = []  # Google accepts it now
            # Persist the dry-run pass on the plan; two-phase apply checks
            # this marker before allowing a real write. Re-storing
            # overwrites the pending plan (PlanStore.store is an upsert).
            from datetime import datetime, timezone

            plan.dry_run_result = {
                "status": "DRY_RUN_SUCCESS",
                "at": datetime.now(timezone.utc).isoformat(),
            }
            store_plan(plan)
        response = {
            "status": "DRY_RUN_SUCCESS",
            "plan_id": plan.plan_id,
            "operation": plan.operation,
            "changes": plan.changes,
        }
        if preflight_checks is not None and is_setup:
            response["checks"] = preflight_checks
            response["note"] = (
                "Google Ads validated its steps (validate_only) and the Google "
                "Analytics steps were re-read, because the GA4 Admin API has no "
                "validate-only mode. Nothing was changed."
            )
        elif preflight_checks is not None and family is not None:
            response["checks"] = preflight_checks
            response["note"] = (
                f"The dry run re-read the {platform_label} settings and re-checked "
                "the change; nothing was changed."
            )
        elif preflight_checks is not None and "checked_by_meta" in preflight_checks:
            response["checks"] = preflight_checks
            response["note"] = (
                "Meta checked this request in its check-only mode and created nothing."
                + (" The pictures go to Meta only when you apply." if preflight_checks.get("images") else "")
                if preflight_checks["checked_by_meta"]
                else "AdLoop checked the ad set, the page and the video link again. The video goes to Meta only "
                "when you apply, so Meta checks the ad itself then. Nothing was created."
            )
        elif preflight_checks is not None:
            response["checks"] = preflight_checks
            response["note"] = (
                f"{platform_label} has no validate-only mode"
                + (" for dismissing recommendations" if is_ads_reread else "")
                + (" for this change" if plan.operation.startswith("meta_") else "")
                + ": the dry run "
                "re-read the target and re-checked the safety gates; nothing "
                "was changed live."
                + (
                    " The publish preflight ran a Tag Manager quick preview, "
                    "which stores a preview version and publishes nothing."
                    if plan.operation == "gtm_publish_workspace"
                    else ""
                )
            )
        if validation is not None:
            row_errors = validation.pop("row_errors", [])
            response["checks"] = validation
            response["note"] = (
                "Google Ads validated this exact change (validate_only) and "
                "executed nothing."
            )
            if validation["skipped_calls"]:
                response["note"] += (
                    f" {validation['skipped_calls']} later step(s) build on "
                    "objects an earlier step would create, so Google could "
                    "only validate the step(s) before them."
                )
            if row_errors:
                # A per-row problem is not a broken request: the apply sends
                # the file and reports those rows again. Say that here instead
                # of letting the caller discover it at apply time.
                response["row_errors"] = row_errors
                # Only entries that name a CSV line are rows; the batch summary
                # that Google's own message produces is not one.
                per_row = [entry for entry in row_errors if "line" in entry]
                response["note"] += (
                    " Google reported problems "
                    + (f"for {len(per_row)} row(s) " if per_row else "")
                    + "in validate-only mode; the apply would send the file "
                    "anyway and carry out every other row."
                )

        from adloop.runtime import deployment_mode as _deployment_mode

        if forced_by_config and _deployment_mode() == "server":
            # Hosted: the flag is the workspace's live-changes setting,
            # switched in the dashboard. There is no config file to edit
            # and no server for the user to restart.
            response["dry_run_forced_by"] = "config.safety.require_dry_run"
            response["remediation"] = (
                "Live changes are switched off for this workspace (or for "
                "this client). The workspace owner can switch them on in "
                "the AdLoop Cloud dashboard under Settings → Safety. Passing "
                "dry_run=false on this tool will keep being overridden until "
                "then."
            )
            response["message"] = (
                "dry_run=false was IGNORED because live changes are switched "
                "off for this workspace. No changes were made. Retrying this "
                "tool with dry_run=false will not succeed until live changes "
                "are switched on in the dashboard."
            )
        elif forced_by_config:
            # The caller passed dry_run=false but safety.require_dry_run
            # forced it back on. Tell them exactly why and how to unlock
            # real writes — without this, agents (e.g. Claude Code) retry
            # in an infinite loop because the old message said to "call
            # again with dry_run=false", which they already did.
            config_path = config.source_path or "~/.adloop/config.yaml"
            response["dry_run_forced_by"] = "config.safety.require_dry_run"
            response["config_path"] = config_path
            response["remediation"] = (
                f"Edit {config_path}, set 'require_dry_run: false' under "
                "'safety:', then restart the AdLoop MCP server. Passing "
                "dry_run=false on this tool will keep being overridden "
                "until that flag is flipped."
            )
            response["message"] = (
                f"dry_run=false was IGNORED because 'safety.require_dry_run: true' "
                f"is set in {config_path}. No changes were made. To apply real "
                f"changes, flip that flag to false and restart the AdLoop MCP "
                f"server — retrying this tool with dry_run=false alone will "
                f"never succeed while the flag is on."
            )
        else:
            from adloop.safety.approval import how_to_apply

            response["message"] = (
                f"Test run passed. Nothing was changed in your {platform_label} account. {how_to_apply()}"
            )
        return response

    if config.safety.two_phase_apply and plan.dry_run_result is None:
        # Server-enforced two-phase apply: the preview→confirm flow is a
        # protocol requirement here, not a convention the calling agent
        # can skip. Refuse, log the refusal, and keep the plan pending.
        log_mutation(
            config.safety.log_file,
            operation=plan.operation,
            customer_id=plan.customer_id,
            entity_type=plan.entity_type,
            entity_id=plan.entity_id,
            changes=plan.changes,
            dry_run=False,
            names=names,
            result="refused_two_phase",
        )
        return {
            "status": "DRY_RUN_REQUIRED",
            "plan_id": plan.plan_id,
            "operation": plan.operation,
            "message": (
                f"No changes were made: two-phase apply is enabled and plan "
                f"'{plan.plan_id}' has not completed a dry run yet. Call "
                f"confirm_and_apply with dry_run=true once, show the result "
                f"to the user and get their approval, then call again with "
                f"dry_run=false — that second call will succeed."
            ),
        }

    # Claim the plan in one step so a second confirm while this one is still
    # running finds nothing to execute — the client may have timed out while the
    # first apply is happily uploading.
    claimed = claim_plan(plan.plan_id)
    if claimed is None:
        return {
            "status": "APPLY_IN_PROGRESS",
            "plan_id": plan.plan_id,
            "operation": plan.operation,
            "error": (
                f"Plan '{plan.plan_id}' is no longer pending: it is being "
                "applied right now or has already been applied. That is not a "
                "failure — wait for the first call to return, and check the "
                "account for what arrived before drafting anything again. For "
                "an upload, that check means the conversion action; for other "
                "operations, read the affected entity back."
            ),
        }
    plan = claimed

    # From here on the upload appliers tell us whether a request actually went
    # out; nothing below has to guess that from an exception type.
    from adloop.ads.conversion_actions import reset_send_state, sent_anything

    reset_send_state()
    try:
        result = _execute_plan(config, plan)
    except Exception as e:
        error_message = _extract_error_message(e)

        # An upload that stopped mid-way has already changed the account for
        # the batches that went through. Retire the plan: confirming it again —
        # the obvious reflex after an error — would resend those rows, and call
        # conversions have no dedup key to absorb the duplicates.
        from adloop.ads.conversion_actions import PartialUploadError

        # The plan stays usable unless a request may have reached Google. Only
        # the applier knows that moment, so it marks it — and a request Google
        # rejected outright wrote nothing, which the upload error says
        # explicitly. Anything else may have arrived and must not be retried.
        nothing_written = not sent_anything() or (
            isinstance(e, PartialUploadError)
            and not e.sent_total
            and not e.unknown_status
        )
        from adloop.safety.outcomes import PartialApplyError

        if isinstance(e, PartialApplyError):
            # Part of the change happened (or may have): replaying the plan
            # would repeat it. Retire it and say what was done.
            _retire_plan(plan)
            unlogged = _log_apply_outcome(
                config, plan, "unknown_status" if e.unknown else "partial_apply", error_message, names=names
            )
            return {
                "status": "UNKNOWN_OUTCOME" if e.unknown else "PARTIAL_APPLY",
                "plan_id": plan.plan_id,
                "operation": plan.operation,
                "error": error_message,
                "created": e.created,
                "message": (
                    "Part of this change may already be in the account, so the plan was retired "
                    "and cannot be applied again. Read the account back, then draft only what is "
                    "still missing."
                ),
                **unlogged,
            }
        from adloop.ads.policy import policy_findings, refusal_fields

        plan.policy_refusal = policy_findings(e)
        if not plan.operation.startswith("upload_") or nothing_written:
            store_plan(plan)

        if isinstance(e, PartialUploadError) and (e.sent_total or e.unknown_status):
            unlogged = _log_apply_outcome(
                config, plan, "unknown_status" if e.unknown_status else "partial_upload", error_message, names=names
            )
            _retire_plan(plan)
            # The message repeats what the raw error says, in the terms the
            # caller has to act on. For an unknown outcome the two must agree:
            # the uncertain batch is checked first, and the resume line points
            # after it, never at its first row.
            message = _partial_upload_message(e)
            return {
                "status": "PARTIAL_UPLOAD",
                "plan_id": plan.plan_id,
                "operation": plan.operation,
                "error": error_message,
                "sent_total": e.sent_total,
                **(
                    {
                        "accepted_total": sum(b["accepted"] for b in e.batches),
                        "rejected_total": sum(b["rejected"] for b in e.batches),
                    }
                    if e.batches
                    and all(
                        b.get("accepted") is not None
                        and b.get("rejected") is not None
                        for b in e.batches
                    )
                    else {}
                ),
                "batches": e.batches,
                "resume_from_line": e.resume_from_line,
                "unknown_status": e.unknown_status,
                **(
                    {"uncertain_lines": e.uncertain_lines}
                    if e.uncertain_lines
                    else {}
                ),
                **({"row_errors": e.row_errors} if e.row_errors else {}),
                "message": message,
                **unlogged,
            }

        return {
            "error": error_message,
            "plan_id": plan.plan_id,
            **refusal_fields(plan),
            **_log_apply_outcome(config, plan, "error", error_message, names=names),
        }

    # The change is live. Nothing below may turn that into an error: the plan
    # was claimed above, so it cannot run again even if removing it fails.
    unlogged = _log_apply_outcome(config, plan, "success", names=names)
    _retire_plan(plan)

    applied = {
        "status": "APPLIED",
        "plan_id": plan.plan_id,
        "operation": plan.operation,
        "result": result,
        **unlogged,
    }
    # A change that moves traffic gets a ready GA4 annotation for the AI to
    # offer; writing it is a separate, approved change.
    from adloop.ga4.suggest import suggested_annotation

    try:
        suggestion = suggested_annotation(config, plan)
    except Exception:  # noqa: BLE001 - a suggestion must never spoil a successful apply
        suggestion = None
    if suggestion:
        applied["suggested_annotation"] = suggestion
    return applied


def _retire_plan(plan: object) -> None:
    """Drop a plan that ran. It was claimed before, so a store that fails
    here cannot make it run twice, and must not hide what the platform did."""
    from adloop.safety.preview import remove_plan

    try:
        remove_plan(plan.plan_id)
    except Exception as e:  # noqa: BLE001
        _logger.error("plan %s ran but was not removed (%s)", plan.plan_id, type(e).__name__)


def _log_apply_outcome(
    config: AdLoopConfig, plan: object, result: str, error: str = "", *, names: dict | None = None
) -> dict:
    """Write what an apply did to the audit log; ``{}``, or a note that it is missing there.

    Used once the platform has answered. A log that cannot be written must
    not hide that answer: a live change reported as failed is drafted again.
    (A dry run still fails when it cannot be logged, before anything changed.)
    """
    from adloop.safety.audit import log_mutation

    try:
        log_mutation(
            config.safety.log_file,
            operation=plan.operation,
            customer_id=plan.customer_id,
            entity_type=plan.entity_type,
            entity_id=plan.entity_id,
            changes=plan.changes,
            dry_run=False,
            result=result,
            error=error,
            names=names,
        )
    except Exception as e:  # noqa: BLE001
        # The type only: a database error can repeat the whole record.
        _logger.error(
            "audit record lost: operation=%s plan=%s result=%s (%s)",
            plan.operation, plan.plan_id, result, type(e).__name__,
        )
        return {
            "audit_log_warning": (
                f"This outcome ({result}) could not be written to the change log "
                f"({type(e).__name__}). The outcome itself stands; tell the user the log misses it."
            )
        }
    return {}


# ---------------------------------------------------------------------------
# Internal validation helpers
# ---------------------------------------------------------------------------

_VALID_MATCH_TYPES = {"EXACT", "PHRASE", "BROAD"}
_VALID_ENTITY_TYPES = {"campaign", "ad_group", "ad", "keyword", "asset_group"}
_REMOVABLE_ENTITY_TYPES = _VALID_ENTITY_TYPES | {
    "negative_keyword",
    "shared_criterion",
    "ad_group_criterion",
    "campaign_criterion",
    "campaign_asset",
    "ad_group_asset",
    "asset",
    "customer_asset",
}

_SMART_BIDDING_STRATEGIES = {
    "MAXIMIZE_CONVERSIONS",
    "MAXIMIZE_CONVERSION_VALUE",
    "TARGET_CPA",
    "TARGET_ROAS",
}


def _campaign_uses_manual_cpc(
    config: AdLoopConfig, customer_id: str, campaign_id: str
) -> bool | None:
    """Return True when the campaign exists and uses MANUAL_CPC."""
    bidding_strategy = _campaign_bidding_strategy(config, customer_id, campaign_id)
    if bidding_strategy is None:
        return None
    return bidding_strategy == "MANUAL_CPC"


def _campaign_bidding_strategy(
    config: AdLoopConfig, customer_id: str, campaign_id: str
) -> str | None:
    """Return the bidding strategy type for the campaign, if it exists."""
    from adloop.ads.gaql import execute_query

    query = f"""
        SELECT campaign.bidding_strategy_type
        FROM campaign
        WHERE campaign.id = {campaign_id}
        LIMIT 1
    """
    rows = execute_query(config, customer_id, query)
    if not rows:
        return None
    return rows[0].get("campaign.bidding_strategy_type")


_SHARED_RESOURCE_RE = re.compile(r"customers/\d+/(campaignBudgets|biddingStrategies)/\d+")


def _campaigns_using(config: AdLoopConfig, customer_id: str, field: str, resource: str,
                     campaign_id: str) -> list[dict]:
    """Other non-removed campaigns whose ``campaign.<field>`` is ``resource``."""
    from adloop.ads.gaql import execute_query

    if not _SHARED_RESOURCE_RE.fullmatch(resource or ""):
        return []
    rows = execute_query(config, customer_id, (
        f"SELECT campaign.id, campaign.name FROM campaign WHERE campaign.{field} = '{resource}' "
        "AND campaign.status != 'REMOVED'"))
    return [{"id": str(r.get("campaign.id")), "name": r.get("campaign.name") or ""}
            for r in rows if str(r.get("campaign.id")) != str(campaign_id)]


# The strategies each target belongs to. Google folded Target CPA and Target
# ROAS into the two Maximize strategies with a target.
_TARGET_STRATEGIES = {
    "target_cpa": ("MAXIMIZE_CONVERSIONS", "TARGET_CPA"),
    "target_roas": ("MAXIMIZE_CONVERSION_VALUE", "TARGET_ROAS"),
}
_TARGET_FIELDS = (
    "campaign.maximize_conversions.target_cpa_micros, campaign.target_cpa.target_cpa_micros, "
    "campaign.maximize_conversion_value.target_roas, campaign.target_roas.target_roas"
)


def _strategy_for_target(
    config: AdLoopConfig, customer_id: str, campaign_id: str, bs: str, target_cpa: float, target_roas: float
) -> tuple[str, list[str]]:
    """``(bidding_strategy, errors)`` for a target, given with or without a strategy.

    A target alone changes the strategy the campaign has, so it is sent with
    that strategy. One that no strategy in this change can use is refused:
    the preview would show it and Google would never get it.
    """
    if min(target_cpa, target_roas) < 0:
        return bs, ["target_cpa and target_roas cannot be negative"]
    given = [name for name, value in (("target_cpa", target_cpa), ("target_roas", target_roas)) if value]
    if not given:
        return bs, []
    if len(given) == 2:
        return bs, ["Give target_cpa or target_roas, not both: a campaign bids toward one target"]
    name = given[0]
    fitting = _TARGET_STRATEGIES[name]
    if bs:
        if bs in fitting:
            return bs, []
        return bs, [f"{name} goes with {' or '.join(fitting)}, not with bidding_strategy {bs}"]
    current = _campaign_bidding_strategy(config, customer_id, campaign_id)
    if current is None:
        return bs, ["campaign_id was not found"]
    if current not in fitting:
        return bs, [
            f"{name} needs bidding_strategy {' or '.join(fitting)}; the campaign uses {current}. "
            "Pass bidding_strategy as well to switch it."
        ]
    return current, []


def _budget_and_bidding_context(
    config: AdLoopConfig, customer_id: str, campaign_id: str, *, budget: bool, portfolio: bool
) -> dict | None:
    """The campaign's budget and portfolio bid strategy, with who else uses them.

    None when the campaign does not exist. Read failures propagate: whether a
    budget is shared is a safety question, not a decoration.
    """
    from adloop.ads.campaign_settings import _target_cpa, _target_roas
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, (
        "SELECT campaign.id, campaign.campaign_budget, campaign.bidding_strategy, "
        f"campaign.bidding_strategy_type, {_TARGET_FIELDS}, "
        "campaign_budget.name, campaign_budget.amount_micros "
        f"FROM campaign WHERE campaign.id = {campaign_id}"))
    if not rows:
        return None
    row = rows[0]
    budget_rn = row.get("campaign.campaign_budget") or ""
    portfolio_rn = row.get("campaign.bidding_strategy") or ""
    context = {
        "budget_resource": budget_rn,
        "budget_name": row.get("campaign_budget.name") or "",
        "budget_amount": (row.get("campaign_budget.amount_micros") or 0) / 1_000_000,
        "budget_shared_with": (
            _campaigns_using(config, customer_id, "campaign_budget", budget_rn, campaign_id) if budget else []),
        "bidding_strategy_resource": portfolio_rn,
        "bidding_strategy_type": row.get("campaign.bidding_strategy_type") or "",
        # The campaign's own targets; a portfolio's belong to the portfolio.
        "target_cpa": _target_cpa(row) or 0,
        "target_roas": _target_roas(row) or 0,
        "portfolio_name": "",
        "portfolio_shared_with": [],
    }
    if portfolio and portfolio_rn and _SHARED_RESOURCE_RE.fullmatch(portfolio_rn):
        names = execute_query(config, customer_id, (
            f"SELECT bidding_strategy.name FROM bidding_strategy WHERE bidding_strategy.resource_name = '{portfolio_rn}'"))
        context["portfolio_name"] = (names[0].get("bidding_strategy.name") if names else "") or portfolio_rn
        context["portfolio_shared_with"] = _campaigns_using(
            config, customer_id, "bidding_strategy", portfolio_rn, campaign_id)
    return context


def _check_budget_and_bidding_unchanged(service, cid: str, changes: dict) -> None:
    """Refuse when the budget or portfolio state the preview showed has moved."""
    pins_budget = "budget_resource" in changes
    pins_bidding = "bidding_strategy_resource" in changes
    if not (pins_budget or pins_bidding):
        return  # plans drafted before 0.35.1 carry no pins
    campaign_id = changes["campaign_id"]
    pinned_targets = changes.get("pinned_targets")
    rows = list(service.search(customer_id=cid, query=(
        "SELECT campaign.campaign_budget, campaign.bidding_strategy"
        + (f", {_TARGET_FIELDS}" if pinned_targets else "")
        + f" FROM campaign WHERE campaign.id = {campaign_id}")))
    if not rows:
        raise ValueError(f"Campaign {campaign_id} not found")
    campaign = rows[0].campaign
    moved = []
    if pins_budget:
        if campaign.campaign_budget != changes["budget_resource"]:
            moved.append("it uses a different budget")
        elif _SHARED_RESOURCE_RE.fullmatch(changes["budget_resource"] or ""):
            sharing = sorted(
                str(r.campaign.id) for r in service.search(customer_id=cid, query=(
                    "SELECT campaign.id FROM campaign WHERE campaign.campaign_budget = "
                    f"'{changes['budget_resource']}' AND campaign.status != 'REMOVED'"))
                if str(r.campaign.id) != str(campaign_id))
            if sharing != sorted(changes.get("budget_shared_with") or []):
                moved.append("other campaigns joined or left its budget")
    if pins_bidding and campaign.bidding_strategy != changes["bidding_strategy_resource"]:
        moved.append("its portfolio bid strategy changed")
    elif pinned_targets:
        cpa = (campaign.target_cpa.target_cpa_micros or campaign.maximize_conversions.target_cpa_micros or 0) / 1_000_000
        roas = campaign.target_roas.target_roas or campaign.maximize_conversion_value.target_roas or 0
        now = {"target_cpa": round(cpa, 2), "target_roas": roas}
        for name, before in pinned_targets.items():
            if abs(now[name] - float(before or 0)) > 0.005:
                moved.append(f"its {name} is {now[name] or 'unset'} now, not {before or 'unset'}")
    if moved:
        raise RuntimeError(
            f"Campaign {campaign_id} changed after this preview ({'; '.join(moved)}); "
            "nothing was sent. Draft the change again so the preview shows who it reaches."
        )


def _normalize_geo_exclude_ids(
    geo_exclude_ids: list[str] | None, geo_target_ids: list[str] | None
) -> tuple[list[str], list[str]]:
    """``(ids, errors)``: stripped and deduplicated; a blank entry is an error.

    On update an empty list clears the exclusions, so a list of blanks must not
    quietly become one.
    """
    ids = [str(geo_id).strip() for geo_id in geo_exclude_ids or []]
    errors = []
    if any(not geo_id.isdigit() for geo_id in ids):
        errors.append("geo_exclude_ids must be numeric Google geo target constant IDs")
    overlap = sorted(set(ids) & {str(geo_id).strip() for geo_id in geo_target_ids or []})
    if overlap:
        errors.append(f"geo_exclude_ids overlap geo_target_ids: {overlap}")
    return list(dict.fromkeys(ids)), errors


def _geo_exclude_replacement(
    config: AdLoopConfig, customer_id: str, campaign_id: str, geo_exclude_ids: list[str]
) -> tuple[dict, list[str], bool]:
    """``(changes, warnings, double_confirm)`` for replacing a campaign's exclusions."""
    current = _existing_negative_geo_exclusions(config, customer_id, campaign_id, strict=True)
    if set(current) == set(geo_exclude_ids):
        return {}, [f"Geo exclusions are already {sorted(current)}; left as they are."], False
    dropped = sorted(set(current) - set(geo_exclude_ids))
    warnings = []
    if dropped:
        warnings.append(
            f"Removes the geo exclusions {dropped}: the campaign can serve in those "
            "locations again if a geo target covers them."
        )
    return (
        {"current_geo_exclude_ids": sorted(current), "geo_exclude_ids": geo_exclude_ids},
        warnings,
        bool(dropped),
    )


def _ad_schedule_replacement(
    campaign: dict, existing: list[dict], windows: list[dict]
) -> tuple[dict, list[str], bool]:
    """``(changes, warnings, double_confirm)`` for replacing a campaign's schedule.

    Follows add_ad_schedule: a first schedule switches off every hour outside
    its windows, so it needs a double confirmation. Clearing one switches every
    hour back on, which gets the same.
    """
    from adloop.ads.assets import _first_schedule_warning, _time_zone_note

    if {_window_key(window) for window in existing} == {_window_key(window) for window in windows}:
        return {}, ["The ad schedule already has these windows; left as it is."], False

    warnings = [_time_zone_note(campaign["time_zone"])]
    double_confirm = False
    if not existing:
        warnings.append(_first_schedule_warning(campaign["name"]))
        double_confirm = True
    elif not windows:
        warnings.append(
            f"Removes all {len(existing)} ad schedule windows of campaign '{campaign['name']}': "
            "it serves at all hours and on every day again, including the ones the "
            "schedule kept it out of."
        )
        double_confirm = True
    else:
        warnings.append(
            f"Replaces the {len(existing)} current ad schedule windows of campaign "
            f"'{campaign['name']}': it serves only inside the new ones."
        )
    if campaign["status"] != "ENABLED":
        warnings.append(f"The campaign is {campaign['status']}; the schedule applies once it is enabled.")
    return (
        {"account_time_zone": campaign["time_zone"], "current_ad_schedule": existing, "ad_schedule": windows},
        warnings,
        double_confirm,
    )


def _window_key(window: dict) -> tuple:
    return tuple(window[key] for key in ("day_of_week", "start_hour", "start_minute", "end_hour", "end_minute"))


def _existing_positive_geo_targets(
    config: AdLoopConfig, customer_id: str, campaign_id: str
) -> list[str]:
    """Geo target constant IDs the campaign targets; a failed read raises."""
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, f"""
        SELECT campaign_criterion.location.geo_target_constant
        FROM campaign_criterion
        WHERE campaign.id = {campaign_id}
          AND campaign_criterion.type = 'LOCATION'
          AND campaign_criterion.negative = FALSE
          AND campaign_criterion.status != 'REMOVED'
    """)
    return [
        (row.get("campaign_criterion.location.geo_target_constant") or "").rsplit("/", 1)[-1]
        for row in rows
    ]


def _existing_negative_geo_exclusions(
    config: AdLoopConfig, customer_id: str, campaign_id: str, *, strict: bool = False
) -> list[str]:
    """Return geo_target_constant IDs that are currently negative-excluded.

    Used by ``update_campaign`` to surface preserved negative-location
    criteria in the preview when ``geo_target_ids`` is being changed.
    Negative location criteria survive a positive-geo replacement (issue
    #32) — this helper makes that explicit in the preview so users can
    see what's staying. Returns an empty list on any query failure;
    surfacing exclusions is informational, not safety-critical. ``strict``
    raises instead, for when the result decides what gets replaced.
    """
    from adloop.ads.gaql import execute_query

    query = f"""
        SELECT campaign_criterion.location.geo_target_constant
        FROM campaign_criterion
        WHERE campaign.id = {campaign_id}
          AND campaign_criterion.type = 'LOCATION'
          AND campaign_criterion.negative = TRUE
          AND campaign_criterion.status != 'REMOVED'
    """
    try:
        rows = execute_query(config, customer_id, query)
    except Exception:
        if strict:
            raise
        return []

    ids: list[str] = []
    for row in rows:
        gtc = row.get("campaign_criterion.location.geo_target_constant") or ""
        # gtc looks like "geoTargetConstants/2840" — strip prefix to numeric ID.
        if "/" in gtc:
            ids.append(gtc.rsplit("/", 1)[-1])
        elif gtc:
            ids.append(gtc)
    return ids


def _current_ad_group_cpc_bid(
    config: AdLoopConfig, customer_id: str, ad_group_id: str
) -> float | None:
    """The ad group's current manual CPC bid in account currency, or None."""
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, f"""
        SELECT ad_group.cpc_bid_micros
        FROM ad_group
        WHERE ad_group.id = {ad_group_id}
        LIMIT 1
    """)
    micros = rows[0].get("ad_group.cpc_bid_micros") if rows else None
    return int(micros) / 1_000_000 if micros else None


def _current_campaign_cpc_ceiling(
    config: AdLoopConfig, customer_id: str, campaign_id: str
) -> float | None:
    """The campaign's current Maximize Clicks CPC ceiling, or None if unset."""
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, f"""
        SELECT campaign.target_spend.cpc_bid_ceiling_micros
        FROM campaign
        WHERE campaign.id = {campaign_id}
        LIMIT 1
    """)
    micros = rows[0].get("campaign.target_spend.cpc_bid_ceiling_micros") if rows else None
    return int(micros) / 1_000_000 if micros else None


def _ad_group_campaign_bidding_strategy(
    config: AdLoopConfig, customer_id: str, ad_group_id: str
) -> str | None:
    """Return the bidding strategy type of the campaign owning this ad group.

    Returns the enum name (``MANUAL_CPC``, ``TARGET_SPEND``,
    ``MAXIMIZE_CONVERSIONS``, ``TARGET_CPA``, ``TARGET_ROAS``, etc.) or
    ``None`` when the ad group can't be resolved.
    """
    from adloop.ads.gaql import execute_query

    query = f"""
        SELECT campaign.bidding_strategy_type
        FROM ad_group
        WHERE ad_group.id = {ad_group_id}
        LIMIT 1
    """
    rows = execute_query(config, customer_id, query)
    if not rows:
        return None
    return rows[0].get("campaign.bidding_strategy_type")


def image_payloads(
    image_paths: list[str],
    image_urls: list[str] | None = None,
    upload_ids: list[str] | None = None,
) -> tuple[list[dict[str, object]], list[str]]:
    """Validate images from local paths, public URLs and uploads.

    Returns (payloads, errors). URL images are fetched now and uploads read,
    and their sha256 is kept, so apply refuses an image that changed.
    """
    errors = []
    validated = []
    for index, upload_id in enumerate(upload_ids or []):
        from adloop.uploads import UploadError, current_tenant, get_upload_store

        try:
            upload, _data = get_upload_store().get(current_tenant(), upload_id, kind="image")
        except UploadError as exc:
            errors.append(f"Upload {index + 1}: {exc}")
            continue
        validated.append({
            "upload_id": upload.upload_id,
            "sha256": upload.sha256,
            "name": _build_image_asset_name(PurePosixPath(upload.name), _data),
            "mime_type": upload.mime_type,
            "width": upload.width,
            "height": upload.height,
            "size_kb": round(upload.size_bytes / 1024, 1),
        })

    for index, image_path in enumerate(image_paths):
        try:
            validated.append(_parse_image_metadata(image_path))
        except ValueError as exc:
            errors.append(f"Image {index + 1}: {exc}")

    for index, image_url in enumerate(image_urls or []):
        try:
            validated.append(_parse_image_url_metadata(image_url))
        except ValueError as exc:
            errors.append(f"Image URL {index + 1} ({image_url}): {exc}")

    return validated, errors


# Where Google links each image field type ("Asset types linked to customers,
# campaigns, and ad groups" in the Google Ads API assets overview).
_IMAGE_FIELD_TYPE_SCOPES = {
    "AD_IMAGE": ("campaign",),
    "BUSINESS_LOGO": ("campaign", "account"),
}


def _assign_image_field_types(
    images: list[dict[str, object]], scope: str, field_types: list[str] | None
) -> list[str]:
    """Set each image's ``field_type``; returns what was wrong with the request."""
    if field_types is None:
        if scope == "account":
            return ['scope="account" needs field_types: only BUSINESS_LOGO links at account level']
        field_types = ["AD_IMAGE"] * len(images)
    if len(field_types) != len(images):
        return [f"field_types has {len(field_types)} entries for {len(images)} images; pass one per image"]
    errors = []
    for index, (image, raw) in enumerate(zip(images, field_types), start=1):
        field_type = str(raw).strip().upper()
        scopes = _IMAGE_FIELD_TYPE_SCOPES.get(field_type)
        if scopes is None:
            errors.append(
                f"Image {index}: field type '{field_type}' is not supported; "
                f"allowed: {sorted(_IMAGE_FIELD_TYPE_SCOPES)}"
            )
        elif scope not in scopes:
            errors.append(f"Image {index}: {field_type} cannot be linked at {scope} level")
        image["field_type"] = field_type
    return errors


def _validate_image_assets(
    image_paths: list[str],
    image_urls: list[str] | None = None,
    upload_ids: list[str] | None = None,
) -> tuple[list[dict[str, object]], list[str]]:
    errors = []
    if not image_paths and not image_urls and not upload_ids:
        errors.append("At least one image (image_paths, image_urls or upload_ids) is required")
    validated, image_errors = image_payloads(image_paths, image_urls, upload_ids)
    return validated, errors + image_errors


def _check_broad_match_safety(
    config: AdLoopConfig,
    customer_id: str,
    ad_group_id: str,
    keywords: list[dict],
) -> list[str]:
    """Warn if BROAD match keywords are being added to a non-Smart Bidding campaign."""
    has_broad = any(
        (kw.get("match_type") or "").upper() == "BROAD" for kw in keywords
    )
    if not has_broad:
        return []

    try:
        from adloop.ads.gaql import execute_query

        query = f"""
            SELECT campaign.bidding_strategy_type, campaign.name
            FROM ad_group
            WHERE ad_group.id = {ad_group_id}
        """
        rows = execute_query(config, customer_id, query)
        if not rows:
            return []

        bidding = rows[0].get("campaign.bidding_strategy_type", "")
        campaign_name = rows[0].get("campaign.name", "")

        if bidding not in _SMART_BIDDING_STRATEGIES:
            return [
                f"DANGEROUS: Adding BROAD match keywords to campaign "
                f"'{campaign_name}' which uses {bidding} bidding. "
                f"Broad Match without Smart Bidding (tCPA/tROAS/Maximize Conversions) "
                f"leads to irrelevant matches and wasted budget. "
                f"Use PHRASE or EXACT match instead, or switch the campaign "
                f"to Smart Bidding first."
            ]
    except Exception:
        pass

    return []


def _validate_rsa_assets(
    headlines: list[dict],
    descriptions: list[dict],
    enforce_headline_count: bool = True,
    enforce_description_count: bool = True,
) -> list[str]:
    """Validate RSA headline/description content: count, char limits, pin slots.

    Shared by ``_validate_rsa`` (full RSA create) and
    ``update_responsive_search_ad`` (in-place replace of headlines/descriptions).
    Google enforces 3-15 headlines / 2-4 descriptions whenever a list is sent.
    The update path passes ``enforce_*_count=False`` for a list it is NOT
    replacing, since an omitted list stays untouched on the live ad — only the
    supplied list is gated on count.
    """
    errors: list[str] = []
    if enforce_headline_count:
        if len(headlines) < 3:
            errors.append(f"Need at least 3 headlines, got {len(headlines)}")
        if len(headlines) > 15:
            errors.append(f"Maximum 15 headlines, got {len(headlines)}")
    if enforce_description_count:
        if len(descriptions) < 2:
            errors.append(f"Need at least 2 descriptions, got {len(descriptions)}")
        if len(descriptions) > 4:
            errors.append(f"Maximum 4 descriptions, got {len(descriptions)}")

    for i, h in enumerate(headlines):
        text = h["text"]
        pin = h["pinned_field"]
        errors.extend(_insertion_tag_errors(f"Headline {i + 1}", text))
        if _counted_length(text) > 30:
            errors.append(
                f"Headline {i + 1} exceeds 30 chars ({_counted_length(text)}): '{text}'"
            )
        if pin is not None:
            if pin not in _VALID_HEADLINE_PINS:
                errors.append(
                    f"Headline {i + 1} pinned_field '{pin}' invalid; "
                    f"must be one of {sorted(_VALID_HEADLINE_PINS)} or null"
                )
    errors.extend(_pin_fill_errors("headline", headlines, _VALID_HEADLINE_PINS))

    for i, d in enumerate(descriptions):
        text = d["text"]
        pin = d["pinned_field"]
        errors.extend(_insertion_tag_errors(f"Description {i + 1}", text))
        if _counted_length(text) > 90:
            errors.append(
                f"Description {i + 1} exceeds 90 chars ({_counted_length(text)}): '{text}'"
            )
        if pin is not None:
            if pin not in _VALID_DESCRIPTION_PINS:
                errors.append(
                    f"Description {i + 1} pinned_field '{pin}' invalid; "
                    f"must be one of {sorted(_VALID_DESCRIPTION_PINS)} or null"
                )
    errors.extend(_pin_fill_errors("description", descriptions, _VALID_DESCRIPTION_PINS))

    return errors


def _pin_fill_errors(kind: str, assets: list[dict], positions: set[str]) -> list[str]:
    """Google's pinning rule: every position must be fillable, either by an
    asset pinned to it or by a distinct unpinned asset.

    Google sets no cap on how many assets pin to one position (they rotate
    there), so several headlines pinned to HEADLINE_1 are fine as long as the
    other positions can still be filled. Breaking the rule fails at Google with
    NOT_ENOUGH_AVAILABLE_ASSET_LINKS_FOR_VALID_COMBINATION.
    """
    if not assets:
        return []
    pinned = {a["pinned_field"] for a in assets if a.get("pinned_field") in positions}
    if not pinned:
        return []
    empty = sorted(positions - pinned)
    unpinned = sum(1 for a in assets if not a.get("pinned_field"))
    if unpinned >= len(empty):
        return []
    return [
        f"Pinning leaves {', '.join(empty)} without enough {kind}s: "
        f"{len(empty)} position(s) have no pinned {kind} and need one distinct "
        f"unpinned {kind} each, but only {unpinned} {kind}(s) are unpinned. "
        f"Unpin a {kind}, add more unpinned ones, or pin one to each empty position."
    ]


def _validate_rsa(
    ad_group_id: str,
    headlines: list[dict],
    descriptions: list[dict],
    final_url: str,
) -> list[str]:
    errors = []
    if not ad_group_id:
        errors.append("ad_group_id is required")
    if not final_url:
        errors.append("final_url is required")
    errors.extend(_validate_rsa_assets(headlines, descriptions))

    return errors


_VALID_BIDDING_STRATEGIES = {
    "MAXIMIZE_CONVERSIONS",
    "MAXIMIZE_CONVERSION_VALUE",
    "TARGET_CPA",
    "TARGET_ROAS",
    "TARGET_SPEND",
    "MANUAL_CPC",
}

_VALID_CHANNEL_TYPES = {"SEARCH", "DISPLAY", "SHOPPING", "VIDEO", "PERFORMANCE_MAX", "DEMAND_GEN"}

# Google retired manual language targeting for Search campaigns in late
# September 2026 (https://developers.google.com/google-ads/api/docs/deprecations,
# https://developers.google.com/google-ads/api/docs/targeting/criteria and
# https://support.google.com/google-ads/answer/1722078). Search ads match on
# the language of the ads and landing page plus the user's language
# preferences; existing language criteria read back and can be removed. The
# documentation says adding one fails, and tells API users to stop sending
# them. AdLoop no longer asks for language_ids and passes them through
# unchanged when they are given, so the dry run reports Google's own answer.
_SEARCH_LANGUAGE_WARNING = (
    "Google retired manual language targeting for Search campaigns in late "
    "September 2026: Search ads now match on the language of the ads and "
    "landing page plus the user's language preferences. Google's API "
    "documentation tells developers to stop sending language criteria for "
    "Search campaigns and says adding one fails with "
    "OPERATION_NOT_PERMITTED_FOR_CONTEXT. language_ids is passed through as "
    "given, so the dry run shows Google's answer; leave it out unless there "
    "is a reason to send it."
)
_LANGUAGE_CLEAR_WARNING = (
    "language_ids=[] removes all campaign-level language criteria. On a "
    "Search campaign Google no longer uses them (retired late September "
    "2026). On campaigns that still take language targeting (Display, Video, "
    "App, Demand Gen with campaign-level languages, and the YouTube, Display, "
    "Discover and Gmail channels of Performance Max) removing them can widen "
    "who sees the ads."
)

# campaign.geo_target_type_setting. Google's default for a new campaign is
# PRESENCE_OR_INTEREST, which also reaches people elsewhere who show interest
# in the targeted locations.
_LOCATION_OPTIONS = {"PRESENCE", "PRESENCE_OR_INTEREST", "SEARCH_INTEREST"}
_NEGATIVE_LOCATION_OPTIONS = {"PRESENCE", "PRESENCE_OR_INTEREST"}


def _normalize_location_options(
    location_option: str, negative_location_option: str
) -> tuple[str, str, list[str]]:
    """Upper-case both options; empty means "leave as is". Returns (pos, neg, errors)."""
    pos = (location_option or "").strip().upper()
    neg = (negative_location_option or "").strip().upper()
    errors = []
    if pos and pos not in _LOCATION_OPTIONS:
        errors.append(
            f"location_option must be one of {sorted(_LOCATION_OPTIONS)}, got '{location_option}'"
        )
    if neg and neg not in _NEGATIVE_LOCATION_OPTIONS:
        errors.append(
            "negative_location_option must be one of "
            f"{sorted(_NEGATIVE_LOCATION_OPTIONS)}, got '{negative_location_option}'"
        )
    return pos, neg, errors


def _location_option_warnings(pos: str, neg: str) -> list[str]:
    """Say when a location option lets the campaign reach beyond its locations."""
    warnings = []
    if pos and pos != "PRESENCE":
        warnings.append(
            f"Location option {pos} widens reach: ads can also show to people outside "
            "the targeted locations who search for or show interest in them. PRESENCE "
            "limits ads to people in or regularly in the targeted locations."
        )
    if neg == "PRESENCE":
        warnings.append(
            "Negative location option PRESENCE excludes only people in the excluded "
            "locations; people elsewhere who show interest in them can still see the ads."
        )
    return warnings


def _current_location_options(
    config: AdLoopConfig, customer_id: str, campaign_id: str
) -> dict | None:
    """The campaign's location options as they are now; None when it does not exist."""
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, (
        "SELECT campaign.geo_target_type_setting.positive_geo_target_type, "
        "campaign.geo_target_type_setting.negative_geo_target_type "
        f"FROM campaign WHERE campaign.id = {campaign_id}"))
    if not rows:
        return None
    return {
        "location_option": rows[0].get(
            "campaign.geo_target_type_setting.positive_geo_target_type") or "",
        "negative_location_option": rows[0].get(
            "campaign.geo_target_type_setting.negative_geo_target_type") or "",
    }


def _current_campaign_dates(config: AdLoopConfig, customer_id: str, campaign_id: str) -> dict | None:
    """The campaign's start and end date (YYYY-MM-DD, "" when unset) and the
    account's time zone; None when the campaign does not exist."""
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, (
        "SELECT campaign.start_date_time, campaign.end_date_time, customer.time_zone "
        f"FROM campaign WHERE campaign.id = {campaign_id}"))
    if not rows:
        return None
    # API v23+ returns "yyyy-MM-dd HH:mm:ss" in the account time zone.
    return {
        "start_date": str(rows[0].get("campaign.start_date_time") or "")[:10],
        "end_date": str(rows[0].get("campaign.end_date_time") or "")[:10],
        "time_zone": str(rows[0].get("customer.time_zone") or ""),
    }


# Campaign URL options. Validation is deliberately light: the template must
# insert the landing page somewhere, and custom parameters must fit Google's
# lengths. The validate_only dry run catches anything else Google rejects.
# {lpurl}, {lpurl+2}, {lpurl+3}, {unescapedlpurl}, {escapedlpurl}, {escapedlpurl+2}, ...
_LPURL_RE = re.compile(r"\{(un)?(escaped)?lpurl(\+[23])?\}", re.IGNORECASE)
_CUSTOM_PARAMETER_KEY_RE = re.compile(r"^[A-Za-z0-9]{1,8}$")
_CUSTOM_PARAMETER_VALUE_MAX = 250
_URL_OPTION_FIELDS = ("tracking_url_template", "final_url_suffix", "url_custom_parameters")


def _normalize_url_options(
    tracking_url_template: str | None,
    final_url_suffix: str | None,
    url_custom_parameters: list[dict] | None,
) -> tuple[dict, list[str]]:
    """The URL options that were given, normalised. None means "leave as is";
    an empty string or list means "clear". Returns (options, errors)."""
    options: dict = {}
    errors: list[str] = []
    if tracking_url_template is not None:
        template = str(tracking_url_template).strip()
        if template and not _LPURL_RE.search(template):
            errors.append(
                "tracking_url_template must contain {lpurl} or a variant ({lpurl+2}, "
                "{unescapedlpurl}, {escapedlpurl+3}, ...) so the click still reaches the "
                "landing page"
            )
        options["tracking_url_template"] = template
    if final_url_suffix is not None:
        options["final_url_suffix"] = str(final_url_suffix).strip().lstrip("?&")
    if url_custom_parameters is not None:
        params = []
        for i, item in enumerate(url_custom_parameters):
            key = str((item or {}).get("key", "")).strip().lstrip("_")
            value = str((item or {}).get("value", "")).strip()
            if not key or not value:
                errors.append(f"url_custom_parameters[{i}] needs a key and a value")
            if key and not _CUSTOM_PARAMETER_KEY_RE.match(key):
                errors.append(
                    f"url_custom_parameters[{i}] key '{key}' must be alphanumeric, "
                    "at most 8 characters"
                )
            if len(value) > _CUSTOM_PARAMETER_VALUE_MAX:
                errors.append(
                    f"url_custom_parameters[{i}] value is longer than "
                    f"{_CUSTOM_PARAMETER_VALUE_MAX} characters"
                )
            params.append({"key": key, "value": value})
        options["url_custom_parameters"] = params
    return options, errors


def _current_url_options(
    config: AdLoopConfig, customer_id: str, campaign_id: str
) -> dict | None:
    """The campaign's URL options and one of its ads' final URLs; None when it
    does not exist."""
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, (
        "SELECT campaign.tracking_url_template, campaign.final_url_suffix, "
        "campaign.url_custom_parameters "
        f"FROM campaign WHERE campaign.id = {campaign_id}"))
    if not rows:
        return None
    params = rows[0].get("campaign.url_custom_parameters")
    current = {
        "tracking_url_template": rows[0].get("campaign.tracking_url_template") or "",
        "final_url_suffix": rows[0].get("campaign.final_url_suffix") or "",
        "url_custom_parameters": [
            {"key": p.get("key", ""), "value": p.get("value", "")}
            for p in (params if isinstance(params, list) else []) if isinstance(p, dict)
        ],
        "final_url": "",
    }
    ads = execute_query(config, customer_id, (
        "SELECT ad_group_ad.ad.final_urls FROM ad_group_ad "
        f"WHERE campaign.id = {campaign_id} AND ad_group_ad.status != 'REMOVED' LIMIT 1"))
    final_urls = ads[0].get("ad_group_ad.ad.final_urls") if ads else None
    if isinstance(final_urls, list) and final_urls:
        current["final_url"] = str(final_urls[0])
    return current


def _example_click_urls(final_url: str, options: dict) -> dict:
    """What a click looks like with these options, for the preview.

    Approximate on purpose: a template on the ad group, ad or keyword overrides
    the campaign's; Google fills ValueTrack parameters such as {keyword} at
    click time and escapes {lpurl} by its position, so those are left as they
    are, and {lpurl} is shown as the bare final URL. The point is to make a
    typo visible before it applies.
    """
    suffix = options.get("final_url_suffix") or ""
    landing = final_url
    if suffix:
        landing += ("&" if "?" in final_url else "?") + suffix
    example = {"final_url": final_url, "landing_page_url": landing}
    template = options.get("tracking_url_template") or ""
    if template:
        tracking = _LPURL_RE.sub(lambda _m: final_url, template)
        for param in options.get("url_custom_parameters") or []:
            tracking = tracking.replace("{_" + param["key"] + "}", param["value"])
        example["tracking_url"] = tracking
    return example


# campaign.keyword_match_type: BROAD makes every keyword in the campaign match
# as broad; UNSPECIFIED (the default) leaves each keyword's own match type.
_CAMPAIGN_KEYWORD_MATCH_TYPES = {"BROAD", "UNSPECIFIED"}

_BROAD_ON_WARNING = (
    "Turning campaign-level broad match on CONVERTS every existing phrase and exact "
    "match keyword in this campaign into broad match; Google shows the originals as "
    "Removed, and turning the setting off later does not restore them. Since "
    "September 2026 Google also upgrades campaigns with this setting to AI Max. "
    "Ads can show on searches the keyword list never named: check search terms "
    "daily after this goes live."
)
_BROAD_OFF_WARNING = (
    "Turning campaign-level broad match off stops further keywords being converted, "
    "but keywords already converted stay broad match and the original phrase and "
    "exact keywords are not restored; re-add them by hand. If Google upgraded the "
    "campaign to AI Max, check get_campaign_settings: this does not turn it off."
)


def _current_keyword_match_type(
    config: AdLoopConfig, customer_id: str, campaign_id: str
) -> dict | None:
    """The campaign's keyword match type and bidding strategy; None when it does not exist."""
    from adloop.ads.gaql import execute_query

    rows = execute_query(config, customer_id, (
        "SELECT campaign.keyword_match_type, campaign.bidding_strategy_type "
        f"FROM campaign WHERE campaign.id = {campaign_id}"))
    if not rows:
        return None
    return {
        "keyword_match_type": rows[0].get("campaign.keyword_match_type") or "UNSPECIFIED",
        "bidding_strategy": rows[0].get("campaign.bidding_strategy_type") or "",
    }


def _broad_match_bidding_error(
    keyword_match_type: str, new_strategy: str, current_strategy: str, is_broad: bool
) -> str:
    """Why this combination would leave broad match without Smart Bidding, or ""."""
    strategy = new_strategy or current_strategy
    if keyword_match_type == "BROAD" and strategy not in _SMART_BIDDING_STRATEGIES:
        return (
            "Campaign-level broad match requires Smart Bidding "
            f"(tCPA/tROAS/Maximize Conversions); this campaign uses {strategy}. "
            "Broad match without Smart Bidding leads to irrelevant matches and "
            "wasted budget. Switch the campaign to Smart Bidding first."
        )
    if (
        new_strategy and new_strategy not in _SMART_BIDDING_STRATEGIES
        and is_broad and keyword_match_type != "UNSPECIFIED"
    ):
        return (
            "This campaign has campaign-level broad match on, which needs Smart "
            f"Bidding. To move it to {new_strategy}, turn broad match off in the same "
            'call (keyword_match_type="UNSPECIFIED") so both change in one mutate.'
        )
    return ""


def _check_broad_match_bidding(service, cid: str, changes: dict) -> None:
    """Re-check the broad match / Smart Bidding rule against the account at apply.

    The draft checked it, but two plans applied in reverse order, or a bidding
    change in the UI, could otherwise leave broad match on a non-Smart strategy.
    Runs in the dry run too: the validate-only client passes reads through.
    """
    match_type = changes.get("keyword_match_type") or ""
    new_strategy = changes.get("bidding_strategy") or ""
    leaves_smart = bool(new_strategy) and new_strategy not in _SMART_BIDDING_STRATEGIES
    if match_type != "BROAD" and not (leaves_smart and match_type != "UNSPECIFIED"):
        return
    campaign_id = changes["campaign_id"]
    rows = list(service.search(customer_id=cid, query=(
        "SELECT campaign.bidding_strategy_type, campaign.keyword_match_type "
        f"FROM campaign WHERE campaign.id = {campaign_id}")))
    if not rows:
        raise ValueError(f"Campaign {campaign_id} not found")
    campaign = rows[0].campaign
    current_strategy = getattr(campaign.bidding_strategy_type, "name", campaign.bidding_strategy_type)
    current_match = getattr(campaign.keyword_match_type, "name", campaign.keyword_match_type)
    error = _broad_match_bidding_error(
        match_type, new_strategy, str(current_strategy), str(current_match) == "BROAD"
    )
    if error:
        raise RuntimeError(
            f"Campaign {campaign_id} changed after this preview; nothing was sent. {error}"
        )


def _validate_campaign(
    config: AdLoopConfig,
    *,
    campaign_name: str,
    daily_budget: float,
    bidding_strategy: str,
    target_cpa: float,
    target_roas: float,
    channel_type: str,
    keywords: list[dict] | None,
    geo_target_ids: list[str] | None,
    language_ids: list[str] | None,
    customer_id: str = "",
    search_partners_enabled: bool = False,
    display_network_enabled: bool = False,
    max_cpc: float = 0,
    has_radius: bool = False,
) -> tuple[list[str], list[str]]:
    """Validate campaign draft inputs. Returns (errors, warnings)."""
    errors = []
    warnings = []

    if not campaign_name or not campaign_name.strip():
        errors.append("campaign_name is required")
    if daily_budget <= 0:
        errors.append("daily_budget must be greater than 0")
    if not geo_target_ids and not has_radius:
        errors.append(
            "geo_target_ids is required — campaigns must target at least one "
            "country/region (e.g. ['2276'] for Germany, ['2840'] for USA), or an "
            "area around an address with radius_targets"
        )
    if language_ids:
        warnings.append(_SEARCH_LANGUAGE_WARNING)

    bs = bidding_strategy.upper()
    if bs not in _VALID_BIDDING_STRATEGIES:
        errors.append(
            f"bidding_strategy must be one of {sorted(_VALID_BIDDING_STRATEGIES)}, "
            f"got '{bidding_strategy}'"
        )
    if bs == "TARGET_CPA" and not target_cpa:
        errors.append("target_cpa is required when bidding_strategy is TARGET_CPA")
    if bs == "TARGET_ROAS" and not target_roas:
        errors.append("target_roas is required when bidding_strategy is TARGET_ROAS")

    ct = channel_type.upper()
    if ct not in _VALID_CHANNEL_TYPES:
        errors.append(
            f"channel_type must be one of {sorted(_VALID_CHANNEL_TYPES)}, "
            f"got '{channel_type}'"
        )

    # Performance Max has no ad groups. Every campaign needs at least one
    # asset group, and the API requires the asset group plus all of its
    # required assets in a single atomic mutate. We cannot supply the
    # images, so creating the campaign alone would leave the user with
    # something that can never serve while reporting success.
    if ct == "PERFORMANCE_MAX":
        errors.append(
            "Performance Max campaigns cannot be created yet. PMax has no ad "
            "groups: a campaign needs at least one asset group, and Google "
            "requires the asset group and all its assets (headlines, "
            "descriptions, business name, logo, and images in several aspect "
            "ratios) in one atomic request. Creating the campaign on its own "
            "would produce a campaign that can never serve. Create it in the "
            "Google Ads interface, then use AdLoop to analyse it — "
            "get_pmax_performance reports per-asset-group Ad Strength."
        )
    elif ct == "SHOPPING":
        errors.append(
            "Shopping campaigns have their own tool: draft_shopping_campaign "
            "(Merchant Center id, product bid, countries; no keywords or languages)."
        )
    elif ct != "SEARCH":
        # The create path builds a Search campaign: a SEARCH_STANDARD ad
        # group, keywords and language criteria. Shopping also needs a
        # shopping_setting with the Merchant Center ID, a SHOPPING_PRODUCT_ADS
        # ad group, a product ad and a listing-group tree, and refuses
        # language criteria; Display and Video need their own ad group types.
        # Google rejects every one of these plans, so refuse them at draft
        # instead of letting the dry run or the apply discover it.
        errors.append(
            f"{ct} campaigns cannot be created yet: AdLoop builds Search "
            f"campaigns only, and Google rejects a {ct} campaign without its "
            f"channel-specific settings and ad group type. Create it in the "
            f"Google Ads interface, then use AdLoop to analyse and manage it."
        )

    if ct != "SEARCH" and search_partners_enabled:
        errors.append("search_partners_enabled is only supported for SEARCH campaigns")
    if ct != "SEARCH" and display_network_enabled:
        errors.append("display_network_enabled is only supported for SEARCH campaigns")
    if max_cpc < 0:
        errors.append("max_cpc cannot be negative")
    if max_cpc and bs not in {"MANUAL_CPC", "TARGET_SPEND"}:
        errors.append("max_cpc requires MANUAL_CPC or TARGET_SPEND bidding_strategy")

    if keywords:
        has_broad = any(
            (kw.get("match_type") or "").upper() == "BROAD" for kw in keywords
        )
        if has_broad and bs not in _SMART_BIDDING_STRATEGIES:
            errors.append(
                f"BROAD match keywords require Smart Bidding "
                f"(tCPA/tROAS/Maximize Conversions). "
                f"'{bidding_strategy}' is not a Smart Bidding strategy. "
                f"Use PHRASE or EXACT match instead."
            )
        for i, kw in enumerate(keywords):
            if not kw.get("text"):
                errors.append(f"Keyword {i + 1} has no text")
            mt = (kw.get("match_type") or "").upper()
            if mt not in _VALID_MATCH_TYPES:
                errors.append(
                    f"Keyword {i + 1} has invalid match_type '{mt}' "
                    "(must be EXACT, PHRASE, or BROAD)"
                )

    if target_cpa > 0 and daily_budget < 5 * target_cpa:
        from adloop.ads.currency import format_currency, get_currency_code
        currency_code = get_currency_code(config, customer_id)
        warnings.append(
            f"Daily budget {format_currency(daily_budget, currency_code)} is less than 5x target CPA "
            f"{format_currency(target_cpa, currency_code)} "
            f"({format_currency(5 * target_cpa, currency_code)}/day). 5x is AdLoop's rule of thumb, "
            f"not a Google requirement; Google's low-traffic troubleshooting guide suggests a daily "
            f"budget of 2 to 3 times the target CPA."
        )

    if bs == "MANUAL_CPC":
        warnings.append(
            "MANUAL_CPC bidding requires constant monitoring. Consider using "
            "MAXIMIZE_CONVERSIONS or TARGET_CPA for automated optimization."
        )

    return errors, warnings


def _validate_keywords(ad_group_id: str, keywords: list[dict]) -> list[str]:
    errors = []
    if not ad_group_id:
        errors.append("ad_group_id is required")
    if not keywords:
        errors.append("At least one keyword is required")
    for i, kw in enumerate(keywords):
        if not kw.get("text"):
            errors.append(f"Keyword {i + 1} has no text")
        mt = (kw.get("match_type") or "").upper()
        if mt not in _VALID_MATCH_TYPES:
            errors.append(
                f"Keyword {i + 1} has invalid match_type '{mt}' "
                "(must be EXACT, PHRASE, or BROAD)"
            )
    return errors


def _validate_ad_group(
    *,
    campaign_id: str,
    ad_group_name: str,
    keywords: list[dict] | None,
    cpc_bid_micros: int,
) -> list[str]:
    """Validate inputs for draft_ad_group."""
    errors = []
    if not campaign_id:
        errors.append("campaign_id is required")
    if not ad_group_name or not ad_group_name.strip():
        errors.append("ad_group_name is required")
    if cpc_bid_micros < 0:
        errors.append("cpc_bid_micros must be >= 0")
    if keywords:
        for i, kw in enumerate(keywords):
            if not kw.get("text"):
                errors.append(f"Keyword {i + 1} has no text")
            mt = (kw.get("match_type") or "").upper()
            if mt not in _VALID_MATCH_TYPES:
                errors.append(
                    f"Keyword {i + 1} has invalid match_type '{mt}' "
                    "(must be EXACT, PHRASE, or BROAD)"
                )
    return errors


def _preflight_ad_group_checks(
    config: AdLoopConfig,
    customer_id: str,
    campaign_id: str,
    ad_group_name: str,
    keywords: list[dict],
    cpc_bid_micros: int,
) -> tuple[list[str], list[str]]:
    """Run pre-flight checks before creating an ad group.

    Returns (errors, warnings). Errors block the draft; warnings are informational.

    Checks performed:
    1. Campaign must be a SEARCH campaign (error if not).
    2. Warn if cpc_bid_micros is set but campaign uses Smart Bidding (ignored).
    3. Warn if BROAD match keywords + non-Smart Bidding campaign.
    4. Warn if an ad group with the same name already exists in the campaign.
    """
    errors: list[str] = []
    warnings: list[str] = []

    try:
        from adloop.ads.gaql import execute_query

        # Query 1: campaign info (type, bidding, name)
        campaign_query = f"""
            SELECT campaign.advertising_channel_type,
                   campaign.bidding_strategy_type,
                   campaign.name
            FROM campaign
            WHERE campaign.id = {campaign_id}
        """
        rows = execute_query(config, customer_id, campaign_query)
        if not rows:
            errors.append(
                f"Campaign {campaign_id} not found. Verify the campaign ID "
                "using get_campaign_performance."
            )
            return errors, warnings

        row = rows[0]
        channel_type = row.get("campaign.advertising_channel_type", "")
        bidding = row.get("campaign.bidding_strategy_type", "")
        campaign_name = row.get("campaign.name", "")

        # Check 1: campaign type must be SEARCH
        if channel_type and channel_type != "SEARCH":
            errors.append(
                f"Campaign '{campaign_name}' is a {channel_type} campaign. "
                "draft_ad_group only supports SEARCH campaigns."
            )

        # Check 2: cpc_bid_micros on Smart Bidding is ignored
        if cpc_bid_micros and bidding in _SMART_BIDDING_STRATEGIES:
            warnings.append(
                f"Campaign '{campaign_name}' uses {bidding} (Smart Bidding). "
                "The cpc_bid_micros value will be ignored — Smart Bidding "
                "sets bids automatically."
            )

        # Check 3: BROAD match + non-Smart Bidding
        has_broad = any(
            (kw.get("match_type") or "").upper() == "BROAD" for kw in keywords
        )
        if has_broad and bidding not in _SMART_BIDDING_STRATEGIES:
            warnings.append(
                f"DANGEROUS: Adding BROAD match keywords to campaign "
                f"'{campaign_name}' which uses {bidding} bidding. "
                f"Broad Match without Smart Bidding (tCPA/tROAS/Maximize "
                f"Conversions) leads to irrelevant matches and wasted budget. "
                f"Use PHRASE or EXACT match instead, or switch the campaign "
                f"to Smart Bidding first."
            )

        # Check 4: existing ad groups (duplicate name check)
        ag_query = f"""
            SELECT ad_group.name
            FROM ad_group
            WHERE campaign.id = {campaign_id}
        """
        ag_rows = execute_query(config, customer_id, ag_query)
        existing_names = {r.get("ad_group.name", "") for r in ag_rows}
        if ad_group_name in existing_names:
            warnings.append(
                f"An ad group named '{ad_group_name}' already exists in "
                f"campaign '{campaign_name}'. This will create a duplicate. "
                f"Consider using a different name to avoid confusion."
            )

    except Exception as exc:
        # Surface preflight failures as warnings so users know checks
        # were skipped, rather than silently producing a clean preview.
        warnings.append(
            f"Preflight checks could not complete ({exc}). "
            "The draft will proceed, but some validations were skipped. "
            "Full validation happens at confirm_and_apply time."
        )

    return errors, warnings


# What the preview of a pause, enable or remove names besides the IDs:
# (query resource, id fields, name field, extra fields) per entity type. The
# names reach the approval card and the confirmation dialog, where an ID alone
# is hard to check, and a lookup that finds nothing exposes a mistyped ID.
_TARGET_LOOKUPS: dict[str, tuple[str, tuple[str, ...], str, dict[str, str]]] = {
    "campaign": ("campaign", ("campaign.id",), "campaign.name",
                 {"current_status": "campaign.status"}),
    "ad_group": ("ad_group", ("ad_group.id",), "ad_group.name",
                 {"campaign_name": "campaign.name", "current_status": "ad_group.status"}),
    "ad": ("ad_group_ad", ("ad_group_ad.ad.id",), "ad_group_ad.ad.name",
           {"ad_group_name": "ad_group.name", "campaign_name": "campaign.name",
            "current_status": "ad_group_ad.status"}),
    "keyword": ("ad_group_criterion", ("ad_group.id", "ad_group_criterion.criterion_id"),
                "ad_group_criterion.keyword.text",
                {"match_type": "ad_group_criterion.keyword.match_type",
                 "ad_group_name": "ad_group.name", "campaign_name": "campaign.name",
                 "current_status": "ad_group_criterion.status"}),
    "asset_group": ("asset_group", ("asset_group.id",), "asset_group.name",
                    {"campaign_name": "campaign.name", "current_status": "asset_group.status"}),
    "negative_keyword": ("campaign_criterion", ("campaign.id", "campaign_criterion.criterion_id"),
                         "campaign_criterion.keyword.text", {"campaign_name": "campaign.name"}),
    "campaign_criterion": ("campaign_criterion", ("campaign.id", "campaign_criterion.criterion_id"),
                           "campaign_criterion.type", {"campaign_name": "campaign.name"}),
    "ad_group_criterion": ("ad_group_criterion", ("ad_group.id", "ad_group_criterion.criterion_id"),
                           "ad_group_criterion.type",
                           {"ad_group_name": "ad_group.name", "campaign_name": "campaign.name"}),
}


def _format_customer(customer_id: object) -> str:
    digits = str(customer_id or "").replace("-", "")
    return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}" if len(digits) == 10 else digits


def _describe_target(
    config: AdLoopConfig, customer_id: str, entity_type: str, entity_id: str
) -> tuple[dict, str | None]:
    """Names for a status change or removal preview: ``({names}, error)``.

    One GAQL query reads the account name and, for the entity types above,
    the entity's name, its campaign or ad group and its current status. A
    failed lookup (API error, an ID format this does not know) returns no
    names and no error, so the preview falls back to the IDs. A lookup that
    succeeds but finds no such entity returns an error: the ID is wrong.
    """
    from adloop.ads.gaql import execute_query

    spec = _TARGET_LOOKUPS.get(entity_type)
    parts = entity_id.split("~")
    if entity_type == "ad" and len(parts) == 2:
        parts = parts[1:]  # adGroupId~adId: the ad id alone identifies it
    if spec and (len(parts) != len(spec[1]) or not all(p.isdigit() for p in parts)):
        spec = None
    try:
        if spec:
            resource, id_fields, name_field, extra = spec
            fields = ["customer.descriptive_name", "customer.id", name_field, *extra.values()]
            where = " AND ".join(f"{f} = {v}" for f, v in zip(id_fields, parts))
            rows = execute_query(
                config, customer_id,
                f"SELECT {', '.join(fields)} FROM {resource} WHERE {where} LIMIT 1",
            )
        else:
            rows = execute_query(
                config, customer_id, "SELECT customer.descriptive_name, customer.id FROM customer LIMIT 1"
            )
    except Exception:
        return {}, None
    if not rows:
        if spec:
            return {}, (
                f"No {entity_type.replace('_', ' ')} with ID {entity_id} in account "
                f"{_format_customer(customer_id) or 'the default account'}. Check the ID "
                "with a read tool (get_campaign_performance, get_ad_performance, ...)."
            )
        return {}, None
    row = rows[0]
    names: dict = {}
    account = row.get("customer.descriptive_name") or ""
    cid = _format_customer(row.get("customer.id"))
    if account or cid:
        names["account"] = f"{account} ({cid})" if account and cid else account or cid
    if spec:
        name = row.get(spec[2])
        if name:
            names["entity_name"] = str(name)
        for key, field_name in spec[3].items():
            if row.get(field_name) not in (None, ""):
                names[key] = str(row[field_name])
    return names, None


def _draft_status_change(
    config: AdLoopConfig,
    operation: str,
    customer_id: str,
    entity_type: str,
    entity_id: str,
    target_status: str,
) -> dict:
    from adloop.safety.guards import SafetyViolation, check_blocked_operation
    from adloop.safety.preview import ChangePlan, store_plan

    try:
        check_blocked_operation(operation, config.safety)
    except SafetyViolation as e:
        return {"error": str(e)}

    errors = []
    if entity_type not in _VALID_ENTITY_TYPES:
        errors.append(
            f"entity_type must be one of {_VALID_ENTITY_TYPES}, got '{entity_type}'"
        )
    if not entity_id:
        errors.append("entity_id is required")
    if errors:
        return {"error": "Validation failed", "details": errors}

    names, not_found = _describe_target(config, customer_id, entity_type, entity_id)
    if not_found:
        return {"error": not_found}
    changes: dict = {"target_status": target_status, **names}
    if names.get("current_status") == target_status:
        changes["warnings"] = [
            f"This {entity_type.replace('_', ' ')} is already {target_status}; applying changes nothing."
        ]

    plan = ChangePlan(
        operation=operation,
        entity_type=entity_type,
        entity_id=entity_id,
        customer_id=customer_id,
        changes=changes,
    )
    store_plan(plan)
    return plan.to_preview()


# ---------------------------------------------------------------------------
# Execution — actual Google Ads API mutate calls
# ---------------------------------------------------------------------------


_MUTATE_RESPONSE_RESULT_FIELDS = [
    "campaign_budget_result",
    "campaign_result",
    "ad_group_result",
    "ad_group_ad_result",
    "ad_group_criterion_result",
    "campaign_criterion_result",
    "asset_result",
    "campaign_asset_result",
    "customer_asset_result",
]


def _extract_resource_name(resp: object) -> str:
    """Extract the resource_name from a MutateOperationResponse.

    Uses direct field access instead of WhichOneof, which doesn't work on
    proto-plus wrapped messages returned by the google-ads library.
    """
    for field in _MUTATE_RESPONSE_RESULT_FIELDS:
        try:
            result = getattr(resp, field, None)
            if result and result.resource_name:
                return result.resource_name
        except Exception:
            continue
    return ""


def _validate_with_google(config: AdLoopConfig, plan: object) -> dict:
    """Send a Google Ads plan with validate_only=True; raises if Google rejects it."""
    return _execute_plan(config, plan, validate_only=True)


def _execute_plan(
    config: AdLoopConfig, plan: object, *, validate_only: bool = False
) -> dict:
    """Dispatch to the right API call based on plan.operation.

    With ``validate_only`` the plan's Google Ads mutates are sent with
    ``validate_only=True`` (nothing executes) and the return value reports
    how many calls Google validated; any rejection raises.
    """
    from adloop.ads.client import get_ads_client, normalize_customer_id
    from adloop.safety.extensions import family_for

    # A family the host registered carries its own executor.
    if (family := family_for(plan.operation)) is not None:
        return family.preflight(config, plan) if validate_only else family.apply(config, plan)

    # Reddit plans have their own executors and never touch Google: the
    # branch sits before the Ads client is built AND before the customer
    # id is normalised (Reddit ids are alphanumeric).
    if plan.operation.startswith("reddit_"):
        from adloop.reddit.write import apply_plan

        return apply_plan(config, plan)

    # Microsoft Advertising plans likewise have their own executor.
    if plan.operation.startswith("microsoft_"):
        from adloop.microsoft_ads.write import apply_plan as apply_microsoft_plan

        return apply_microsoft_plan(config, plan)

    # LinkedIn Ads plans likewise have their own executor.
    if plan.operation.startswith("linkedin_"):
        from adloop.linkedin_ads.write import apply_plan as apply_linkedin_plan

        return apply_linkedin_plan(config, plan)

    # Meta Ads plans likewise have their own executor.
    if plan.operation.startswith("meta_"):
        from adloop.meta_ads.write import apply_plan as apply_meta_plan

        return apply_meta_plan(config, plan)

    # Tag Manager plans likewise never touch the Ads client.
    if plan.operation.startswith("gtm_"):
        from adloop.gtm.write import apply_plan as apply_gtm_plan

        return apply_gtm_plan(config, plan)

    # Search Console plans likewise never touch the Ads client.
    if plan.operation.startswith("gsc_"):
        from adloop.gsc.write import apply_plan as apply_gsc_plan

        return apply_gsc_plan(config, plan)

    # Conversion tracking setup runs its own GA4 and Ads steps in order.
    if plan.operation == "conversion_tracking_setup":
        from adloop.conversion_setup import apply_plan as apply_setup
        from adloop.conversion_setup import preflight as setup_preflight

        return setup_preflight(config, plan) if validate_only else apply_setup(config, plan)

    # GA4 plans dispatch before Ads client construction so they work for
    # GA4-only setups (no Ads credentials/developer token required).
    from adloop.ga4.write import GA4_OPERATIONS

    if plan.operation in GA4_OPERATIONS:
        from adloop.ga4.write import apply_plan as apply_ga4_plan

        return apply_ga4_plan(config, plan)

    try:
        client = get_ads_client(config)
        cid = normalize_customer_id(plan.customer_id)
    except Exception as exc:  # noqa: BLE001 — uploads stay retryable
        if plan.operation.startswith("upload_"):
            # Credentials or client construction failed before anything could
            # leave the process. Retiring the plan here would force a whole new
            # draft for a retry that cannot have duplicated anything.
            from adloop.ads.conversion_actions import UploadNotSentError

            raise UploadNotSentError(
                "Could not reach Google Ads for this upload, so nothing was "
                f"sent and the plan is still usable: {exc}"
            ) from exc
        raise

    if validate_only:
        from adloop.ads.validate_only import ValidateOnlyClient

        validator = ValidateOnlyClient(client)
        result = _dispatch_ads_plan(validator, cid, plan)
        # Multi-step applies catch their own errors and report them in the
        # result instead of raising; in a dry run that is still a failure.
        if isinstance(result, dict) and result.get("error"):
            raise ValueError(result["error"])
        validation = {
            "validated_calls": validator.validated_calls,
            "skipped_calls": validator.skipped_calls,
        }
        # Uploads report per-row problems instead of failing the request (see
        # ValidateOnlyClient), so their detail has to reach the caller.
        if isinstance(result, dict) and result.get("row_errors"):
            validation["row_errors"] = result["row_errors"]
        if validator.partial_failures:
            validation["partial_failures"] = validator.partial_failures
        return validation

    return _dispatch_ads_plan(client, cid, plan)


def _dispatch_ads_plan(client: object, cid: str, plan: object) -> dict:
    """Run a Google Ads plan against ``client`` (real or validate-only)."""
    # Conversion-action CRUD lives in its own module; import lazily so the
    # dispatch table (and this module) don't take the dependency at import time.
    from adloop.ads.conversion_actions import (
        _apply_create_conversion_action,
        _apply_remove_conversion_action,
        _apply_update_conversion_action,
        _apply_upload_call_conversions,
        _apply_upload_enhanced_conversions_for_leads,
    )
    from adloop.ads.audiences import apply_audience_criteria as _apply_audience_criteria
    from adloop.ads.audience_create import (
        apply_create_custom_segment,
        apply_create_demand_gen_audience,
        apply_create_lookalike_list,
    )
    from adloop.ads.shopping import apply_create_shopping_campaign as _apply_create_shopping_campaign
    from adloop.ads.demand_gen import apply_create_demand_gen_ad, apply_create_demand_gen_campaign
    from adloop.ads.image_library import apply_create_library_image_assets
    from adloop.ads.pmax import apply_asset_group_assets as _apply_asset_group_assets
    from adloop.ads.pmax import apply_asset_group_signals as _apply_asset_group_signals
    from adloop.ads.pmax import apply_pmax_product_filter as _apply_pmax_product_filter
    from adloop.ads.ad_group_bids import apply_ad_group_bid_adjustments
    from adloop.ads.experiments import (
        apply_create_experiment,
        apply_create_feature_experiment,
        apply_end_experiment,
        apply_promote_experiment,
    )
    from adloop.ads.pmax_asset_group import apply_create_asset_group
    from adloop.ads.bidding_events import OPERATIONS as _EVENT_OPERATIONS, apply_bidding_event
    from adloop.ads.shopping_groups import apply_shopping_product_groups
    from adloop.ads.value_rules import OPERATIONS as _VALUE_RULE_OPERATIONS, apply_conversion_value_rule
    from adloop.ads.bids import apply_bid_adjustments, apply_keyword_bids
    from adloop.ads.keyword_urls import apply_keyword_urls
    from adloop.ads.labels import (
        apply_attach_labels,
        apply_create_label,
        apply_detach_labels,
        apply_remove_label,
        apply_update_label,
    )
    from adloop.ads import shared as _shared
    from adloop.ads.pmax_create import apply_create_pmax_campaign
    from adloop.ads.recommendations import _apply_dismiss_recommendations
    from adloop.ads.recommendation_subscriptions import (
        _apply_pause_recommendation_subscriptions,
    )
    # Custom conversion goals live in their own module for the same reason.
    from adloop.ads.custom_conversion_goals import (
        _apply_assign_custom_conversion_goal,
        _apply_clear_custom_conversion_goal,
        _apply_create_custom_conversion_goal,
        _apply_update_custom_conversion_goal,
    )

    dispatch = {
        "create_campaign": _apply_create_campaign,
        "create_shopping_campaign": _apply_create_shopping_campaign,
        "create_pmax_campaign": apply_create_pmax_campaign,
        "create_demand_gen_campaign": apply_create_demand_gen_campaign,
        "create_demand_gen_ad": apply_create_demand_gen_ad,
        "create_library_image_assets": apply_create_library_image_assets,
        "update_asset_group_assets": _apply_asset_group_assets,
        "update_asset_group_signals": _apply_asset_group_signals,
        "update_pmax_product_filter": _apply_pmax_product_filter,
        "create_ad_group": _apply_create_ad_group,
        "update_campaign": _apply_update_campaign,
        "update_ad_group": _apply_update_ad_group,
        "update_keyword_bids": apply_keyword_bids,
        "update_keyword_urls": apply_keyword_urls,
        "update_bid_adjustments": apply_bid_adjustments,
        "update_ad_group_bid_adjustments": apply_ad_group_bid_adjustments,
        "create_asset_group": apply_create_asset_group,
        "update_shopping_product_groups": apply_shopping_product_groups,
        "create_experiment": apply_create_experiment,
        "create_feature_experiment": apply_create_feature_experiment,
        "end_experiment": apply_end_experiment,
        "promote_experiment": apply_promote_experiment,
        **{op: apply_bidding_event for op in _EVENT_OPERATIONS.values()},
        **{op: apply_conversion_value_rule for op in _VALUE_RULE_OPERATIONS.values()},
        "create_label": apply_create_label,
        "update_label": apply_update_label,
        "remove_label": apply_remove_label,
        "attach_labels": apply_attach_labels,
        "detach_labels": apply_detach_labels,
        "create_shared_budget": _shared.apply_create_shared_budget,
        "update_shared_budget": _shared.apply_update_shared_budget,
        "remove_shared_budget": _shared.apply_remove_shared_budget,
        "assign_shared_budget": _shared.apply_assign_shared_budget,
        "leave_shared_budget": _shared.apply_leave_shared_budget,
        "create_bid_strategy": _shared.apply_create_bid_strategy,
        "update_bid_strategy": _shared.apply_update_bid_strategy,
        "remove_bid_strategy": _shared.apply_remove_bid_strategy,
        "assign_bid_strategy": _shared.apply_assign_bid_strategy,
        "create_responsive_search_ad": _apply_create_rsa,
        "update_responsive_search_ad": _apply_update_rsa,
        "add_keywords": _apply_add_keywords,
        "add_negative_keywords": _apply_add_negative_keywords,
        "add_negative_locations": _apply_add_negative_locations,
        "create_negative_keyword_list": _apply_create_negative_keyword_list,
        "add_to_negative_keyword_list": _apply_add_to_negative_keyword_list,
        "attach_shared_set_to_campaigns": _apply_attach_shared_set_to_campaigns,
        "detach_shared_set_from_campaigns": _apply_detach_shared_set_from_campaigns,
        "add_demographic_criteria": _apply_add_demographic_criteria,
        "add_audience_criteria": _apply_audience_criteria,
        "create_custom_segment": apply_create_custom_segment,
        "create_lookalike_list": apply_create_lookalike_list,
        "create_demand_gen_audience": apply_create_demand_gen_audience,
        "create_brand_list": _apply_create_brand_list,
        "add_to_brand_list": _apply_add_to_brand_list,
        "remove_from_brand_list": _apply_remove_from_brand_list,
        "attach_brand_list_to_campaigns": _apply_attach_brand_list_to_campaigns,
        "detach_brand_list_from_campaigns": _apply_detach_brand_list_from_campaigns,
        "update_ai_max_settings": _apply_ai_max_settings,
        "dismiss_recommendations": _apply_dismiss_recommendations,
        "pause_recommendation_subscriptions": _apply_pause_recommendation_subscriptions,
        "create_custom_conversion_goal": _apply_create_custom_conversion_goal,
        "update_custom_conversion_goal": _apply_update_custom_conversion_goal,
        "assign_custom_conversion_goal": _apply_assign_custom_conversion_goal,
        "clear_custom_conversion_goal": _apply_clear_custom_conversion_goal,
        "pause_entity": _apply_status_change,
        "enable_entity": _apply_status_change,
        "remove_entity": _apply_remove,
        "create_callouts": _apply_create_callouts,
        "create_structured_snippets": _apply_create_structured_snippets,
        "create_business_name_asset": _apply_create_business_name_asset,
        "link_asset_to_customer": _apply_link_asset_to_customer,
        "link_assets": _apply_link_assets,
        "update_callout": _apply_update_callout,
        "update_sitelink": _apply_update_sitelink,
        "update_structured_snippet": _apply_update_structured_snippet,
        "create_call_asset": _apply_create_call_asset,
        "update_call_asset": _apply_update_call_asset,
        "add_ad_schedule": _apply_add_ad_schedule,
        "create_promotion": _apply_create_promotion,
        "update_promotion": _apply_update_promotion,
        "create_price_asset": _apply_create_price_asset,
        "create_image_assets": _apply_create_image_assets,
        "create_sitelinks": _apply_create_sitelinks,
        "create_conversion_action": _apply_create_conversion_action,
        "update_conversion_action": _apply_update_conversion_action,
        "remove_conversion_action": _apply_remove_conversion_action,
        "upload_call_conversions": _apply_upload_call_conversions,
        "upload_enhanced_conversions_for_leads": (
            _apply_upload_enhanced_conversions_for_leads
        ),
    }

    handler = dispatch.get(plan.operation)
    if handler is None:
        raise ValueError(f"Unknown operation: {plan.operation}")

    if plan.operation in ("pause_entity", "enable_entity"):
        return handler(
            client,
            cid,
            plan.entity_type,
            plan.entity_id,
            plan.changes["target_status"],
        )

    if plan.operation == "remove_entity":
        return handler(client, cid, plan.entity_type, plan.entity_id)

    return handler(client, cid, plan.apply_payload())


def _apply_update_ad_group(client: object, cid: str, changes: dict) -> dict:
    """Update an ad group's name and/or manual CPC bid."""
    from google.protobuf import field_mask_pb2
    from adloop.ads.currency import to_micros

    service = client.get_service("AdGroupService")
    operation = client.get_type("AdGroupOperation")
    ad_group = operation.update
    ad_group.resource_name = service.ad_group_path(cid, changes["ad_group_id"])

    field_paths = []
    if changes.get("ad_group_name"):
        ad_group.name = changes["ad_group_name"]
        field_paths.append("name")
    if changes.get("max_cpc"):
        ad_group.cpc_bid_micros = to_micros(changes["max_cpc"])
        field_paths.append("cpc_bid_micros")

    operation.update_mask = field_mask_pb2.FieldMask(paths=field_paths)
    response = service.mutate_ad_groups(customer_id=cid, operations=[operation])
    return {"resource_name": response.results[0].resource_name}


def _apply_create_campaign(client: object, cid: str, changes: dict) -> dict:
    """Create campaign + budget + ad group + optional keywords atomically."""
    from adloop.ads.currency import to_micros

    service = client.get_service("GoogleAdsService")
    campaign_service = client.get_service("CampaignService")
    budget_service = client.get_service("CampaignBudgetService")
    ad_group_service = client.get_service("AdGroupService")

    operations = []

    # 1. CampaignBudget (temp ID: -1)
    budget_op = client.get_type("MutateOperation")
    budget = budget_op.campaign_budget_operation.create
    budget.resource_name = budget_service.campaign_budget_path(cid, "-1")
    budget.name = f"Budget - {changes['campaign_name']}"
    budget.amount_micros = to_micros(changes["daily_budget"])
    budget.delivery_method = client.enums.BudgetDeliveryMethodEnum.STANDARD
    budget.explicitly_shared = False
    operations.append(budget_op)

    # 2. Campaign (temp ID: -2, references budget -1)
    campaign_op = client.get_type("MutateOperation")
    campaign = campaign_op.campaign_operation.create
    campaign.resource_name = campaign_service.campaign_path(cid, "-2")
    campaign.name = changes["campaign_name"]
    campaign.campaign_budget = budget_service.campaign_budget_path(cid, "-1")
    campaign.status = client.enums.CampaignStatusEnum.PAUSED

    channel = changes.get("channel_type", "SEARCH")
    campaign.advertising_channel_type = getattr(
        client.enums.AdvertisingChannelTypeEnum, channel
    )

    bs = changes["bidding_strategy"]
    if bs == "MAXIMIZE_CONVERSIONS":
        campaign.maximize_conversions.target_cpa_micros = 0
        if changes.get("target_cpa"):
            campaign.maximize_conversions.target_cpa_micros = to_micros(changes["target_cpa"])
    elif bs == "TARGET_CPA":
        campaign.maximize_conversions.target_cpa_micros = to_micros(changes["target_cpa"])
    elif bs == "MAXIMIZE_CONVERSION_VALUE":
        campaign.maximize_conversion_value.target_roas = 0
        if changes.get("target_roas"):
            campaign.maximize_conversion_value.target_roas = changes["target_roas"]
    elif bs == "TARGET_ROAS":
        campaign.maximize_conversion_value.target_roas = changes["target_roas"]
    elif bs == "TARGET_SPEND":
        campaign.target_spend.target_spend_micros = 0
        if changes.get("max_cpc"):
            campaign.target_spend.cpc_bid_ceiling_micros = to_micros(changes["max_cpc"])
    elif bs == "MANUAL_CPC":
        campaign.manual_cpc.enhanced_cpc_enabled = False

    campaign.network_settings.target_google_search = True
    campaign.network_settings.target_search_network = changes.get(
        "search_partners_enabled", False
    )
    campaign.network_settings.target_content_network = changes.get(
        "display_network_enabled", False
    )
    if changes.get("location_option"):
        campaign.geo_target_type_setting.positive_geo_target_type = getattr(
            client.enums.PositiveGeoTargetTypeEnum, changes["location_option"]
        )
    if changes.get("negative_location_option"):
        campaign.geo_target_type_setting.negative_geo_target_type = getattr(
            client.enums.NegativeGeoTargetTypeEnum, changes["negative_location_option"]
        )
    if changes.get("tracking_url_template"):
        campaign.tracking_url_template = changes["tracking_url_template"]
    if changes.get("final_url_suffix"):
        campaign.final_url_suffix = changes["final_url_suffix"]
    for param in changes.get("url_custom_parameters") or []:
        campaign.url_custom_parameters.append(_custom_parameter(client, param))

    # EU political advertising declaration — required for campaigns that may
    # serve in EU countries. This is an ENUM, not a bool. Value 3 means
    # "does not contain EU political advertising" (the default for most users).
    # Setting False/0 maps to UNSPECIFIED which proto3 strips from the wire.
    campaign.contains_eu_political_advertising = (
        client.enums.EuPoliticalAdvertisingStatusEnum.DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING
    )

    operations.append(campaign_op)

    # 3. AdGroup (temp ID: -3, references campaign -2)
    ag_op = client.get_type("MutateOperation")
    ad_group = ag_op.ad_group_operation.create
    ad_group.resource_name = ad_group_service.ad_group_path(cid, "-3")
    ad_group.name = changes.get("ad_group_name", changes["campaign_name"])
    ad_group.campaign = campaign_service.campaign_path(cid, "-2")
    ad_group.status = client.enums.AdGroupStatusEnum.ENABLED
    ad_group.type_ = client.enums.AdGroupTypeEnum.SEARCH_STANDARD
    if bs == "MANUAL_CPC" and changes.get("max_cpc"):
        ad_group.cpc_bid_micros = to_micros(changes["max_cpc"])
    operations.append(ag_op)

    # 4. Keywords (reference ad_group -3)
    from adloop.ads.keyword_urls import fill_keyword

    kw_list = changes.get("keywords") or []
    for kw in kw_list:
        kw_op = client.get_type("MutateOperation")
        criterion = kw_op.ad_group_criterion_operation.create
        criterion.ad_group = ad_group_service.ad_group_path(cid, "-3")
        fill_keyword(client, criterion, kw)
        operations.append(kw_op)

    # 5. Geo targeting (CampaignCriterion referencing campaign -2)
    for geo_id in changes.get("geo_target_ids") or []:
        geo_op = client.get_type("MutateOperation")
        geo_criterion = geo_op.campaign_criterion_operation.create
        geo_criterion.campaign = campaign_service.campaign_path(cid, "-2")
        geo_criterion.location.geo_target_constant = (
            f"geoTargetConstants/{geo_id}"
        )
        operations.append(geo_op)

    # 6. Language targeting (CampaignCriterion referencing campaign -2)
    for lang_id in changes.get("language_ids") or []:
        lang_op = client.get_type("MutateOperation")
        lang_criterion = lang_op.campaign_criterion_operation.create
        lang_criterion.campaign = campaign_service.campaign_path(cid, "-2")
        lang_criterion.language.language_constant = (
            f"languageConstants/{lang_id}"
        )
        operations.append(lang_op)

    # 7. Radius targets, geo exclusions and ad schedule, in the same atomic mutate
    from adloop.ads.locations import radius_create

    campaign_path = campaign_service.campaign_path(cid, "-2")
    radii = changes.get("radius_create") or []
    if len(changes.get("radius_targets") or []) != len(radii):
        raise RuntimeError("This plan is incomplete (its radius targets are missing). Draft the campaign again.")
    for target in radii:
        operations.append(radius_create(client, campaign_path, target))
    for geo_id in changes.get("geo_exclude_ids") or []:
        operations.append(_geo_exclude_create(client, campaign_path, geo_id))
    for window in changes.get("ad_schedule") or []:
        operations.append(_ad_schedule_create(client, campaign_path, window))

    response = service.mutate(customer_id=cid, mutate_operations=operations)

    results = {}
    num_keywords = len(kw_list)
    num_geo = len(changes.get("geo_target_ids") or [])
    num_lang = len(changes.get("language_ids") or [])
    num_radius = len(radii)
    num_exclude = len(changes.get("geo_exclude_ids") or [])
    for i, resp in enumerate(response.mutate_operation_responses):
        rn = _extract_resource_name(resp)
        if rn:
            if i == 0:
                results["campaign_budget"] = rn
            elif i == 1:
                results["campaign"] = rn
            elif i == 2:
                results["ad_group"] = rn
            elif i < 3 + num_keywords:
                results.setdefault("keywords", []).append(rn)
            elif i < 3 + num_keywords + num_geo:
                results.setdefault("geo_targets", []).append(rn)
            elif i < 3 + num_keywords + num_geo + num_lang:
                results.setdefault("language_targets", []).append(rn)
            elif i < 3 + num_keywords + num_geo + num_lang + num_radius:
                results.setdefault("radius_targets", []).append(rn)
            elif i < 3 + num_keywords + num_geo + num_lang + num_radius + num_exclude:
                results.setdefault("geo_excludes", []).append(rn)
            else:
                results.setdefault("ad_schedule", []).append(rn)

    return results


def _geo_exclude_create(client: object, campaign_path: str, geo_id: str) -> object:
    op = client.get_type("MutateOperation")
    criterion = op.campaign_criterion_operation.create
    criterion.campaign = campaign_path
    criterion.negative = True
    criterion.location.geo_target_constant = f"geoTargetConstants/{geo_id}"
    return op


def _ad_schedule_create(client: object, campaign_path: str, window: dict) -> object:
    from adloop.ads.assets import _populate_schedule

    op = client.get_type("MutateOperation")
    criterion = op.campaign_criterion_operation.create
    criterion.campaign = campaign_path
    _populate_schedule(client, criterion.ad_schedule, window)
    return op


def _criterion_remove(client: object, resource_name: str) -> object:
    op = client.get_type("MutateOperation")
    op.campaign_criterion_operation.remove = resource_name
    return op


def _geo_exclude_replacement_ops(
    client: object, service: object, cid: str, changes: dict, campaign_path: str
) -> tuple[list, list]:
    """``(removes, creates)`` of what differs; refuse if the exclusions moved after the preview."""
    campaign_id = changes["campaign_id"]
    rows = service.search(customer_id=cid, query=(
        "SELECT campaign_criterion.resource_name, campaign_criterion.location.geo_target_constant "
        f"FROM campaign_criterion WHERE campaign.id = {campaign_id} "
        "AND campaign_criterion.type = 'LOCATION' AND campaign_criterion.negative = TRUE "
        "AND campaign_criterion.status != 'REMOVED'"))
    current = {
        row.campaign_criterion.location.geo_target_constant.rsplit("/", 1)[-1]: row.campaign_criterion.resource_name
        for row in rows
    }
    if sorted(current) != sorted(changes.get("current_geo_exclude_ids") or []):
        raise RuntimeError(
            f"The geo exclusions of campaign {campaign_id} changed after this preview "
            f"(now {sorted(current)}); nothing was sent. Draft the change again."
        )
    wanted = changes["geo_exclude_ids"]
    return (
        [_criterion_remove(client, resource) for geo_id, resource in current.items() if geo_id not in wanted],
        [_geo_exclude_create(client, campaign_path, geo_id) for geo_id in wanted if geo_id not in current],
    )


def _ad_schedule_replacement_ops(client: object, service: object, cid: str, changes: dict, campaign_path: str) -> list:
    """Remove and add only what differs; refuse if the windows moved after the preview."""
    campaign_id = changes["campaign_id"]
    rows = service.search(customer_id=cid, query=(
        "SELECT campaign_criterion.resource_name, campaign_criterion.criterion_id "
        f"FROM campaign_criterion WHERE campaign.id = {campaign_id} "
        "AND campaign_criterion.type = 'AD_SCHEDULE' AND campaign_criterion.status != 'REMOVED'"))
    current = {str(row.campaign_criterion.criterion_id): row.campaign_criterion.resource_name for row in rows}
    pinned = changes.get("current_ad_schedule") or []
    if sorted(current) != sorted(window["remove_id"].split("~")[-1] for window in pinned):
        raise RuntimeError(
            f"The ad schedule of campaign {campaign_id} changed after this preview; "
            "nothing was sent. Draft the change again."
        )
    wanted = changes["ad_schedule"]
    wanted_keys = {_window_key(window) for window in wanted}
    pinned_keys = {_window_key(window) for window in pinned}
    return [
        *(_criterion_remove(client, current[window["remove_id"].split("~")[-1]])
          for window in pinned if _window_key(window) not in wanted_keys),
        *(_ad_schedule_create(client, campaign_path, window)
          for window in wanted if _window_key(window) not in pinned_keys),
    ]


def _apply_create_ad_group(client: object, cid: str, changes: dict) -> dict:
    """Create ad group + optional keywords in an existing campaign atomically."""
    service = client.get_service("GoogleAdsService")
    campaign_service = client.get_service("CampaignService")
    ad_group_service = client.get_service("AdGroupService")

    operations: list = []

    # 1. AdGroup (temp ID: -1, references existing campaign)
    ag_op = client.get_type("MutateOperation")
    ad_group = ag_op.ad_group_operation.create
    ad_group.resource_name = ad_group_service.ad_group_path(cid, "-1")
    ad_group.name = changes["ad_group_name"]
    ad_group.campaign = campaign_service.campaign_path(cid, changes["campaign_id"])
    ad_group.status = client.enums.AdGroupStatusEnum.ENABLED
    ad_group.type_ = client.enums.AdGroupTypeEnum.SEARCH_STANDARD
    if changes.get("cpc_bid_micros"):
        ad_group.cpc_bid_micros = changes["cpc_bid_micros"]
    operations.append(ag_op)

    # 2. Keywords (reference ad_group -1)
    from adloop.ads.keyword_urls import fill_keyword

    kw_list = changes.get("keywords") or []
    for kw in kw_list:
        kw_op = client.get_type("MutateOperation")
        criterion = kw_op.ad_group_criterion_operation.create
        criterion.ad_group = ad_group_service.ad_group_path(cid, "-1")
        fill_keyword(client, criterion, kw)
        operations.append(kw_op)

    response = service.mutate(customer_id=cid, mutate_operations=operations)

    results: dict = {}
    for i, resp in enumerate(response.mutate_operation_responses):
        rn = _extract_resource_name(resp)
        if rn:
            if i == 0:
                results["ad_group"] = rn
            else:
                results.setdefault("keywords", []).append(rn)

    return results


def _custom_parameter(client: object, param: dict) -> object:
    custom = client.get_type("CustomParameter")
    custom.key = param["key"]
    custom.value = param["value"]
    return custom


def _apply_update_campaign(client: object, cid: str, changes: dict) -> dict:
    """Update an existing campaign's settings."""
    from google.protobuf import field_mask_pb2
    from adloop.ads.currency import to_micros

    service = client.get_service("GoogleAdsService")
    campaign_service = client.get_service("CampaignService")
    operations = []
    field_paths = []

    campaign_id = changes["campaign_id"]
    resource_name = campaign_service.campaign_path(cid, campaign_id)
    _check_budget_and_bidding_unchanged(service, cid, changes)
    _check_broad_match_bidding(service, cid, changes)

    # Bid strategy and campaign-level setting changes
    bs = changes.get("bidding_strategy")
    search_partners_enabled = changes.get("search_partners_enabled")
    display_network_enabled = changes.get("display_network_enabled")
    location_option = changes.get("location_option")
    negative_location_option = changes.get("negative_location_option")
    url_fields = [field for field in _URL_OPTION_FIELDS if field in changes]
    keyword_match_type = changes.get("keyword_match_type")
    end_date = changes.get("end_date")
    start_date = changes.get("start_date")
    if (
        end_date is not None
        or start_date
        or bs
        or search_partners_enabled is not None
        or display_network_enabled is not None
        or changes.get("max_cpc")
        or location_option
        or negative_location_option
        or url_fields
        or keyword_match_type
    ):
        campaign_op = client.get_type("MutateOperation")
        campaign = campaign_op.campaign_operation.update
        campaign.resource_name = resource_name

        if bs == "MAXIMIZE_CONVERSIONS":
            campaign.maximize_conversions.target_cpa_micros = 0
            if changes.get("target_cpa"):
                campaign.maximize_conversions.target_cpa_micros = to_micros(changes["target_cpa"])
            field_paths.append("maximize_conversions.target_cpa_micros")
        elif bs == "TARGET_CPA":
            campaign.maximize_conversions.target_cpa_micros = to_micros(changes["target_cpa"])
            field_paths.append("maximize_conversions.target_cpa_micros")
        elif bs == "MAXIMIZE_CONVERSION_VALUE":
            campaign.maximize_conversion_value.target_roas = 0
            if changes.get("target_roas"):
                campaign.maximize_conversion_value.target_roas = changes[
                    "target_roas"
                ]
            field_paths.append("maximize_conversion_value.target_roas")
        elif bs == "TARGET_ROAS":
            campaign.maximize_conversion_value.target_roas = changes["target_roas"]
            field_paths.append("maximize_conversion_value.target_roas")
        elif bs == "TARGET_SPEND":
            campaign.target_spend.target_spend_micros = 0
            field_paths.append("target_spend.target_spend_micros")
        elif bs == "MANUAL_CPC":
            campaign.manual_cpc.enhanced_cpc_enabled = False
            field_paths.append("manual_cpc.enhanced_cpc_enabled")

        if changes.get("max_cpc"):
            campaign.target_spend.cpc_bid_ceiling_micros = to_micros(changes["max_cpc"])
            field_paths.append("target_spend.cpc_bid_ceiling_micros")

        if search_partners_enabled is not None:
            campaign.network_settings.target_search_network = search_partners_enabled
            field_paths.append("network_settings.target_search_network")
        if display_network_enabled is not None:
            campaign.network_settings.target_content_network = display_network_enabled
            field_paths.append("network_settings.target_content_network")
        if location_option:
            campaign.geo_target_type_setting.positive_geo_target_type = getattr(
                client.enums.PositiveGeoTargetTypeEnum, location_option
            )
            field_paths.append("geo_target_type_setting.positive_geo_target_type")
        if negative_location_option:
            campaign.geo_target_type_setting.negative_geo_target_type = getattr(
                client.enums.NegativeGeoTargetTypeEnum, negative_location_option
            )
            field_paths.append("geo_target_type_setting.negative_geo_target_type")
        # An empty value under the mask clears the field.
        if "tracking_url_template" in changes:
            campaign.tracking_url_template = changes["tracking_url_template"]
        if "final_url_suffix" in changes:
            campaign.final_url_suffix = changes["final_url_suffix"]
        for param in changes.get("url_custom_parameters") or []:
            campaign.url_custom_parameters.append(_custom_parameter(client, param))
        field_paths.extend(url_fields)
        if keyword_match_type:
            # UNSPECIFIED under the mask clears the setting.
            campaign.keyword_match_type = getattr(
                client.enums.CampaignKeywordMatchTypeEnum, keyword_match_type
            )
            field_paths.append("keyword_match_type")
        if end_date is not None:
            # "" leaves the field unset; under the mask that clears it, so the
            # campaign runs indefinitely. 23:59:59 is Google's daily granularity.
            if end_date:
                campaign.end_date_time = f"{end_date} 23:59:59"
            field_paths.append("end_date_time")
        if start_date:
            campaign.start_date_time = f"{start_date} 00:00:00"
            field_paths.append("start_date_time")

        if field_paths:
            campaign_op.campaign_operation.update_mask.CopyFrom(
                field_mask_pb2.FieldMask(paths=field_paths)
            )
            operations.append(campaign_op)

    # Budget change — requires finding the budget resource name first
    new_budget = changes.get("daily_budget")
    if new_budget:
        budget_query = f"""
            SELECT campaign.campaign_budget
            FROM campaign
            WHERE campaign.id = {campaign_id}
        """
        rows = list(service.search(customer_id=cid, query=budget_query))
        if not rows:
            raise ValueError(f"Campaign {campaign_id} not found")
        budget_rn = rows[0].campaign.campaign_budget

        budget_op = client.get_type("MutateOperation")
        budget = budget_op.campaign_budget_operation.update
        budget.resource_name = budget_rn
        budget.amount_micros = to_micros(new_budget)
        budget_op.campaign_budget_operation.update_mask.CopyFrom(
            field_mask_pb2.FieldMask(paths=["amount_micros"])
        )
        operations.append(budget_op)

    # Geo exclusions replace what the preview showed. Removals go ahead of the
    # positive geo operations and creations after them, so a location can move
    # from one list to the other in the same request.
    exclude_removes, exclude_creates = [], []
    if "geo_exclude_ids" in changes:
        exclude_removes, exclude_creates = _geo_exclude_replacement_ops(
            client, service, cid, changes, resource_name
        )
    operations.extend(exclude_removes)

    # Geo targeting — replace POSITIVE location criteria, preserve NEGATIVE
    # location exclusions. The previous implementation filtered on
    # campaign_criterion.type = 'LOCATION' alone, which swept up negative
    # exclusions (e.g. excluding the USA from a worldwide campaign) and
    # silently removed them when the user added or swapped a positive geo.
    # That's a data-safety bug — users wouldn't notice the exclusion was
    # gone until traffic from the excluded region started showing up in
    # reports (issue #32). Restrict the removal scope with
    # ``campaign_criterion.negative = FALSE`` so negatives survive.
    # A place that stays is left alone: removing and adding it again would drop
    # its bid adjustment.
    geo_ids = changes.get("geo_target_ids")
    if geo_ids is not None:
        existing_positive_geo = f"""
            SELECT campaign_criterion.resource_name,
                   campaign_criterion.location.geo_target_constant
            FROM campaign_criterion
            WHERE campaign.id = {campaign_id}
              AND campaign_criterion.type = 'LOCATION'
              AND campaign_criterion.negative = FALSE
              AND campaign_criterion.status != 'REMOVED'
        """
        kept_geos = set()
        for row in service.search(customer_id=cid, query=existing_positive_geo):
            geo_id = str(row.campaign_criterion.location.geo_target_constant).rsplit("/", 1)[-1]
            if geo_id in {str(wanted) for wanted in geo_ids}:
                kept_geos.add(geo_id)
                continue
            rm_op = client.get_type("MutateOperation")
            rm_op.campaign_criterion_operation.remove = (
                row.campaign_criterion.resource_name
            )
            operations.append(rm_op)

        for geo_id in geo_ids:
            if str(geo_id) in kept_geos:
                continue
            add_op = client.get_type("MutateOperation")
            criterion = add_op.campaign_criterion_operation.create
            criterion.campaign = resource_name
            criterion.location.geo_target_constant = (
                f"geoTargetConstants/{geo_id}"
            )
            operations.append(add_op)

    # Radius targets: what differs is removed and added; what the preview said
    # stays has to be there still.
    from adloop.ads.locations import radius_replacement_ops

    radius_removes, radius_creates = radius_replacement_ops(client, service, cid, changes, resource_name)
    operations.extend(radius_removes)
    operations.extend(radius_creates)

    # Language targeting — remove existing, add new
    lang_ids = changes.get("language_ids")
    if lang_ids is not None:
        existing_lang = f"""
            SELECT campaign_criterion.resource_name
            FROM campaign_criterion
            WHERE campaign.id = {campaign_id}
              AND campaign_criterion.type = 'LANGUAGE'
        """
        for row in service.search(customer_id=cid, query=existing_lang):
            rm_op = client.get_type("MutateOperation")
            rm_op.campaign_criterion_operation.remove = (
                row.campaign_criterion.resource_name
            )
            operations.append(rm_op)

        for lang_id in lang_ids:
            add_op = client.get_type("MutateOperation")
            criterion = add_op.campaign_criterion_operation.create
            criterion.campaign = resource_name
            criterion.language.language_constant = (
                f"languageConstants/{lang_id}"
            )
            operations.append(add_op)

    operations.extend(exclude_creates)
    if "ad_schedule" in changes:
        operations.extend(_ad_schedule_replacement_ops(client, service, cid, changes, resource_name))

    if not operations:
        return {"message": "No changes to apply"}

    response = service.mutate(customer_id=cid, mutate_operations=operations)

    results = {"updated": []}
    for resp in response.mutate_operation_responses:
        rn = _extract_resource_name(resp)
        if rn:
            results["updated"].append(rn)
    return results


def _apply_create_rsa(client: object, cid: str, changes: dict) -> dict:
    service = client.get_service("AdGroupAdService")
    operation = client.get_type("AdGroupAdOperation")
    ad_group_ad = operation.create

    ad_group_ad.ad_group = client.get_service("AdGroupService").ad_group_path(
        cid, changes["ad_group_id"]
    )
    # Create as PAUSED for safety — user can enable separately
    ad_group_ad.status = client.enums.AdGroupAdStatusEnum.PAUSED

    ad = ad_group_ad.ad
    ad.final_urls.append(changes["final_url"])

    for entry in changes["headlines"]:
        asset = client.get_type("AdTextAsset")
        asset.text = entry["text"]
        if entry.get("pinned_field"):
            asset.pinned_field = client.enums.ServedAssetFieldTypeEnum[
                entry["pinned_field"]
            ]
        ad.responsive_search_ad.headlines.append(asset)

    for entry in changes["descriptions"]:
        asset = client.get_type("AdTextAsset")
        asset.text = entry["text"]
        if entry.get("pinned_field"):
            asset.pinned_field = client.enums.ServedAssetFieldTypeEnum[
                entry["pinned_field"]
            ]
        ad.responsive_search_ad.descriptions.append(asset)

    if changes.get("path1"):
        ad.responsive_search_ad.path1 = changes["path1"]
    if changes.get("path2"):
        ad.responsive_search_ad.path2 = changes["path2"]

    from adloop.ads.policy import ask_for_ad

    ask_for_ad(operation, changes)
    response = service.mutate_ad_group_ads(
        customer_id=cid, operations=[operation]
    )
    return {"resource_name": response.results[0].resource_name}


def _apply_update_rsa(client: object, cid: str, changes: dict) -> dict:
    """Update mutable fields on an existing RSA in place.

    Builds a sparse ``AdOperation.update`` with only the fields the caller
    asked to change, attached to a FieldMask so Google Ads ignores everything
    else. Mutable in place on RSAs via ``AdService.MutateAds`` (API v23):
    ``final_urls``, ``responsive_search_ad.path1``,
    ``responsive_search_ad.path2``, ``responsive_search_ad.headlines``,
    ``responsive_search_ad.descriptions``. Headlines/descriptions are
    list-replace — the supplied list fully replaces the existing one. Note
    that replacing the creative text resets the ad's learning and re-triggers
    policy review even though the ad keeps its ID (see
    ``update_responsive_search_ad``).
    """
    from google.protobuf import field_mask_pb2

    service = client.get_service("AdService")
    operation = client.get_type("AdOperation")
    ad = operation.update
    ad.resource_name = service.ad_path(cid, changes["ad_id"])

    field_paths: list[str] = []

    if "final_url" in changes:
        ad.final_urls.append(changes["final_url"])
        field_paths.append("final_urls")

    if "path1" in changes:
        ad.responsive_search_ad.path1 = changes["path1"]
        field_paths.append("responsive_search_ad.path1")

    if "path2" in changes:
        ad.responsive_search_ad.path2 = changes["path2"]
        field_paths.append("responsive_search_ad.path2")

    if "headlines" in changes:
        for entry in changes["headlines"]:
            asset = client.get_type("AdTextAsset")
            asset.text = entry["text"]
            if entry.get("pinned_field"):
                asset.pinned_field = client.enums.ServedAssetFieldTypeEnum[
                    entry["pinned_field"]
                ]
            ad.responsive_search_ad.headlines.append(asset)
        field_paths.append("responsive_search_ad.headlines")

    if "descriptions" in changes:
        for entry in changes["descriptions"]:
            asset = client.get_type("AdTextAsset")
            asset.text = entry["text"]
            if entry.get("pinned_field"):
                asset.pinned_field = client.enums.ServedAssetFieldTypeEnum[
                    entry["pinned_field"]
                ]
            ad.responsive_search_ad.descriptions.append(asset)
        field_paths.append("responsive_search_ad.descriptions")

    operation.update_mask = field_mask_pb2.FieldMask(paths=field_paths)
    from adloop.ads.policy import ask_for_ad

    ask_for_ad(operation, changes)
    response = service.mutate_ads(customer_id=cid, operations=[operation])
    return {"resource_name": response.results[0].resource_name}


def _apply_add_keywords(client: object, cid: str, changes: dict) -> dict:
    from adloop.ads.keyword_urls import fill_keyword
    from adloop.ads.policy import ask_for_keyword

    service = client.get_service("AdGroupCriterionService")
    ad_group_path = client.get_service("AdGroupService").ad_group_path(
        cid, changes["ad_group_id"]
    )

    operations = []
    for index, kw in enumerate(changes["keywords"]):
        operation = client.get_type("AdGroupCriterionOperation")
        criterion = operation.create
        criterion.ad_group = ad_group_path
        fill_keyword(client, criterion, kw)
        ask_for_keyword(client, operation, index, changes)
        operations.append(operation)

    response = service.mutate_ad_group_criteria(
        customer_id=cid, operations=operations
    )
    return {"resource_names": [r.resource_name for r in response.results]}


def _apply_add_negative_keywords(client: object, cid: str, changes: dict) -> dict:
    service = client.get_service("CampaignCriterionService")
    campaign_path = client.get_service("CampaignService").campaign_path(
        cid, changes["campaign_id"]
    )

    operations = []
    for kw_text in changes["keywords"]:
        operation = client.get_type("CampaignCriterionOperation")
        criterion = operation.create
        criterion.campaign = campaign_path
        criterion.negative = True
        criterion.keyword.text = kw_text
        criterion.keyword.match_type = getattr(
            client.enums.KeywordMatchTypeEnum, changes["match_type"]
        )
        operations.append(operation)

    response = service.mutate_campaign_criteria(
        customer_id=cid, operations=operations
    )
    return {"resource_names": [r.resource_name for r in response.results]}


def _apply_add_negative_locations(client: object, cid: str, changes: dict) -> dict:
    service = client.get_service("CampaignCriterionService")
    campaign_path = client.get_service("CampaignService").campaign_path(
        cid, changes["campaign_id"]
    )

    operations = []
    for geo_id in changes["geo_target_ids"]:
        operation = client.get_type("CampaignCriterionOperation")
        criterion = operation.create
        criterion.campaign = campaign_path
        criterion.negative = True
        criterion.location.geo_target_constant = f"geoTargetConstants/{geo_id}"
        operations.append(operation)

    response = service.mutate_campaign_criteria(
        customer_id=cid, operations=operations
    )
    return {"resource_names": [r.resource_name for r in response.results]}

def _apply_add_demographic_criteria(
    client: object, cid: str, changes: dict
) -> dict:
    """Create AGE_RANGE/GENDER/PARENTAL_STATUS/INCOME_RANGE criteria.

    Creates ad_group_criterion entries when `ad_group_id` is set, otherwise
    campaign_criterion entries when `campaign_id` is set.
    """
    ad_group_id = changes.get("ad_group_id") or ""
    campaign_id = changes.get("campaign_id") or ""
    negative = bool(changes.get("negative", True))

    if ad_group_id:
        service = client.get_service("AdGroupCriterionService")
        ad_group_path = client.get_service("AdGroupService").ad_group_path(
            cid, ad_group_id
        )

        def make_criterion():
            op = client.get_type("AdGroupCriterionOperation")
            criterion = op.create
            criterion.ad_group = ad_group_path
            criterion.negative = negative
            return op, criterion

        operations = _build_demographic_criteria(client, changes, make_criterion)
        response = service.mutate_ad_group_criteria(
            customer_id=cid, operations=operations
        )
        return {"resource_names": [r.resource_name for r in response.results]}

    if campaign_id:
        service = client.get_service("CampaignCriterionService")
        campaign_path = client.get_service("CampaignService").campaign_path(
            cid, campaign_id
        )

        def make_criterion():
            op = client.get_type("CampaignCriterionOperation")
            criterion = op.create
            criterion.campaign = campaign_path
            criterion.negative = negative
            return op, criterion

        operations = _build_demographic_criteria(client, changes, make_criterion)
        response = service.mutate_campaign_criteria(
            customer_id=cid, operations=operations
        )
        return {"resource_names": [r.resource_name for r in response.results]}

    raise ValueError("Either ad_group_id or campaign_id must be set")


def _build_demographic_criteria(
    client: object,
    changes: dict,
    make_criterion: object,
) -> list:
    """Build the list of criterion operations from the four demographic dimensions.

    `make_criterion` is a zero-arg callable that returns a fresh
    (operation, criterion) pair pre-populated with the parent (ad_group or
    campaign) and negative flag.
    """
    operations = []

    for value in changes.get("age_ranges") or []:
        op, criterion = make_criterion()
        criterion.age_range.type_ = getattr(
            client.enums.AgeRangeTypeEnum, value
        )
        operations.append(op)

    for value in changes.get("genders") or []:
        op, criterion = make_criterion()
        criterion.gender.type_ = getattr(client.enums.GenderTypeEnum, value)
        operations.append(op)

    for value in changes.get("parental_statuses") or []:
        op, criterion = make_criterion()
        criterion.parental_status.type_ = getattr(
            client.enums.ParentalStatusTypeEnum, value
        )
        operations.append(op)

    for value in changes.get("income_ranges") or []:
        op, criterion = make_criterion()
        criterion.income_range.type_ = getattr(
            client.enums.IncomeRangeTypeEnum, value
        )
        operations.append(op)

    return operations


def _resolve_ad_entity_id(client: object, cid: str, entity_id: str) -> str:
    """Ensure ad entity_id is in 'adGroupId~adId' composite format.

    If only a bare ad ID is given, queries the API to find the ad group.
    """
    if "~" in entity_id:
        return entity_id

    ga_service = client.get_service("GoogleAdsService")
    query = (
        f"SELECT ad_group.id, ad_group_ad.ad.id "
        f"FROM ad_group_ad "
        f"WHERE ad_group_ad.ad.id = {entity_id} "
        f"LIMIT 1"
    )
    response = ga_service.search(customer_id=cid, query=query)
    for row in response:
        ag_id = row.ad_group.id
        return f"{ag_id}~{entity_id}"

    raise ValueError(
        f"Ad ID {entity_id} not found. Pass the composite ID as "
        f"'adGroupId~adId' (e.g. '12345678~{entity_id}')."
    )


def _apply_remove(
    client: object,
    cid: str,
    entity_type: str,
    entity_id: str,
) -> dict:
    """Remove an entity via the REMOVE mutate operation (irreversible)."""
    if entity_type == "campaign":
        service = client.get_service("CampaignService")
        operation = client.get_type("CampaignOperation")
        operation.remove = service.campaign_path(cid, entity_id)
        response = service.mutate_campaigns(
            customer_id=cid, operations=[operation]
        )

    elif entity_type == "ad_group":
        service = client.get_service("AdGroupService")
        operation = client.get_type("AdGroupOperation")
        operation.remove = service.ad_group_path(cid, entity_id)
        response = service.mutate_ad_groups(
            customer_id=cid, operations=[operation]
        )

    elif entity_type == "asset_group":
        service = client.get_service("AssetGroupService")
        operation = client.get_type("AssetGroupOperation")
        operation.remove = service.asset_group_path(cid, entity_id)
        response = service.mutate_asset_groups(
            customer_id=cid, operations=[operation]
        )

    elif entity_type == "ad":
        resolved_id = _resolve_ad_entity_id(client, cid, entity_id)
        service = client.get_service("AdGroupAdService")
        operation = client.get_type("AdGroupAdOperation")
        operation.remove = f"customers/{cid}/adGroupAds/{resolved_id}"
        response = service.mutate_ad_group_ads(
            customer_id=cid, operations=[operation]
        )

    elif entity_type in ("keyword", "ad_group_criterion"):
        service = client.get_service("AdGroupCriterionService")
        operation = client.get_type("AdGroupCriterionOperation")
        operation.remove = f"customers/{cid}/adGroupCriteria/{entity_id}"
        response = service.mutate_ad_group_criteria(
            customer_id=cid, operations=[operation]
        )

    elif entity_type in ("negative_keyword", "campaign_criterion"):
        service = client.get_service("CampaignCriterionService")
        operation = client.get_type("CampaignCriterionOperation")
        operation.remove = f"customers/{cid}/campaignCriteria/{entity_id}"
        response = service.mutate_campaign_criteria(
            customer_id=cid, operations=[operation]
        )

    elif entity_type == "shared_criterion":
        if "~" not in entity_id:
            raise ValueError(
                f"shared_criterion entity_id must be "
                f"'sharedSetId~criterionId', got '{entity_id}'"
            )
        service = client.get_service("SharedCriterionService")
        operation = client.get_type("SharedCriterionOperation")
        operation.remove = f"customers/{cid}/sharedCriteria/{entity_id}"
        response = service.mutate_shared_criteria(
            customer_id=cid, operations=[operation]
        )

    elif entity_type == "campaign_asset":
        parts = entity_id.split("~")
        if len(parts) != 3:
            raise ValueError(
                f"campaign_asset entity_id must be "
                f"'campaignId~assetId~fieldType', got '{entity_id}'"
            )
        resource_name = f"customers/{cid}/campaignAssets/{entity_id}"
        ga_service = client.get_service("GoogleAdsService")
        op = client.get_type("MutateOperation")
        op.campaign_asset_operation.remove = resource_name
        response = ga_service.mutate(
            customer_id=cid, mutate_operations=[op]
        )
        resp_inner = response.mutate_operation_responses[0]
        if resp_inner.campaign_asset_result.resource_name:
            return {"resource_name": resp_inner.campaign_asset_result.resource_name}
        return {"resource_name": resource_name, "status": "removed"}

    elif entity_type == "asset":
        service = client.get_service("AssetService")
        operation = client.get_type("AssetOperation")
        operation.remove = service.asset_path(cid, entity_id)
        response = service.mutate_assets(
            customer_id=cid, operations=[operation]
        )

    elif entity_type == "ad_group_asset":
        parts = entity_id.split("~")
        if len(parts) != 3 or not (parts[0].isdigit() and parts[1].isdigit()):
            raise ValueError(
                f"ad_group_asset entity_id must be "
                f"'adGroupId~assetId~fieldType', got '{entity_id}'"
            )
        resource_name = f"customers/{cid}/adGroupAssets/{entity_id}"
        ga_service = client.get_service("GoogleAdsService")
        op = client.get_type("MutateOperation")
        op.ad_group_asset_operation.remove = resource_name
        response = ga_service.mutate(customer_id=cid, mutate_operations=[op])
        resp_inner = response.mutate_operation_responses[0]
        if resp_inner.ad_group_asset_result.resource_name:
            return {"resource_name": resp_inner.ad_group_asset_result.resource_name}

    elif entity_type == "customer_asset":
        parts = entity_id.split("~")
        if len(parts) != 2:
            raise ValueError(
                f"customer_asset entity_id must be "
                f"'assetId~fieldType', got '{entity_id}'"
            )
        resource_name = f"customers/{cid}/customerAssets/{entity_id}"
        ga_service = client.get_service("GoogleAdsService")
        op = client.get_type("MutateOperation")
        op.customer_asset_operation.remove = resource_name
        response = ga_service.mutate(
            customer_id=cid, mutate_operations=[op]
        )
        resp_inner = response.mutate_operation_responses[0]
        if resp_inner.customer_asset_result.resource_name:
            return {"resource_name": resp_inner.customer_asset_result.resource_name}
        return {"resource_name": resource_name, "status": "removed"}

    else:
        raise ValueError(f"Cannot remove entity_type: {entity_type}")

    return {"resource_name": response.results[0].resource_name}


def _apply_status_change(
    client: object,
    cid: str,
    entity_type: str,
    entity_id: str,
    status: str,
) -> dict:
    """Update the status of a campaign, ad group, ad, keyword or asset group."""
    if entity_type == "campaign":
        service = client.get_service("CampaignService")
        operation = client.get_type("CampaignOperation")
        entity = operation.update
        entity.resource_name = service.campaign_path(cid, entity_id)
        entity.status = getattr(client.enums.CampaignStatusEnum, status)
        mutate = service.mutate_campaigns

    elif entity_type == "ad_group":
        service = client.get_service("AdGroupService")
        operation = client.get_type("AdGroupOperation")
        entity = operation.update
        entity.resource_name = service.ad_group_path(cid, entity_id)
        entity.status = getattr(client.enums.AdGroupStatusEnum, status)
        mutate = service.mutate_ad_groups

    elif entity_type == "asset_group":
        service = client.get_service("AssetGroupService")
        operation = client.get_type("AssetGroupOperation")
        entity = operation.update
        entity.resource_name = service.asset_group_path(cid, entity_id)
        entity.status = getattr(client.enums.AssetGroupStatusEnum, status)
        mutate = service.mutate_asset_groups

    elif entity_type == "ad":
        resolved_id = _resolve_ad_entity_id(client, cid, entity_id)
        service = client.get_service("AdGroupAdService")
        operation = client.get_type("AdGroupAdOperation")
        entity = operation.update
        entity.resource_name = f"customers/{cid}/adGroupAds/{resolved_id}"
        entity.status = getattr(client.enums.AdGroupAdStatusEnum, status)
        mutate = service.mutate_ad_group_ads

    elif entity_type == "keyword":
        service = client.get_service("AdGroupCriterionService")
        operation = client.get_type("AdGroupCriterionOperation")
        entity = operation.update
        entity.resource_name = f"customers/{cid}/adGroupCriteria/{entity_id}"
        entity.status = getattr(
            client.enums.AdGroupCriterionStatusEnum, status
        )
        mutate = service.mutate_ad_group_criteria

    else:
        raise ValueError(f"Unknown entity_type: {entity_type}")

    # Build field mask for the status field only
    from google.protobuf import field_mask_pb2

    operation.update_mask = field_mask_pb2.FieldMask(paths=["status"])

    response = mutate(customer_id=cid, operations=[operation])
    return {"resource_name": response.results[0].resource_name}


def load_image_bytes(payload: dict) -> tuple[bytes, PurePath]:
    """The approved bytes of a drafted image (URL, upload or local path) and a name source.

    URLs are re-fetched and uploads re-read, and both must still match the
    sha256 from the preview.
    """
    from adloop.runtime import deployment_mode

    if payload.get("url"):
        return _fetch_approved_image_url(payload), _url_path(str(payload["url"]))
    if payload.get("upload_id"):
        from adloop.uploads import current_tenant, get_upload_store

        upload, image_bytes = get_upload_store().get(current_tenant(), str(payload["upload_id"]), kind="image")
        if upload.sha256 != payload.get("sha256"):
            raise ValueError(f"upload {upload.upload_id} changed since the preview; draft again.")
        return image_bytes, PurePosixPath(upload.name)
    if deployment_mode() == "server":
        # Drafts refuse paths on a server; never read server files even
        # if a path-based plan reached apply some other way.
        raise ValueError(
            "local file paths aren't available on a hosted server; "
            "pass image_urls"
        )
    path = Path(str(payload["path"]))
    return path.read_bytes(), path


def populate_image_asset(client: object, asset: object, payload: dict) -> None:
    """Fill an image Asset from a drafted image payload."""
    image_bytes, name_source = load_image_bytes(payload)
    mime_type_name = _VALID_IMAGE_MIME_TYPES[str(payload["mime_type"])]
    asset.name = str(payload.get("name") or _build_image_asset_name(name_source, image_bytes))
    asset.type_ = client.enums.AssetTypeEnum.IMAGE
    asset.image_asset.data = image_bytes
    asset.image_asset.mime_type = getattr(client.enums.MimeTypeEnum, mime_type_name)
    asset.image_asset.full_size.width_pixels = int(payload["width"])
    asset.image_asset.full_size.height_pixels = int(payload["height"])


def _apply_create_image_assets(client: object, cid: str, changes: dict) -> dict:
    """Create image assets from local files or URLs and link them at the plan's scope.

    URL images are re-fetched through the same safe fetcher and must match
    the sha256 approved in the preview.
    """
    from adloop.ads.assets import _create_and_link

    def populate(asset: object, payload: dict) -> None:
        populate_image_asset(client, asset, payload)

    def field_type(payload: dict) -> object:
        # Plans drafted before field_types existed link as AD_IMAGE.
        return getattr(client.enums.AssetFieldTypeEnum, payload.get("field_type") or "AD_IMAGE")

    return _create_and_link(client, cid, changes["images"], field_type, populate, changes)


def _apply_create_sitelinks(client: object, cid: str, changes: dict) -> dict:
    """Create sitelink assets and link them at the plan's scope."""
    from adloop.ads.assets import _create_and_link

    def populate(asset: object, payload: dict) -> None:
        asset.sitelink_asset.link_text = payload["link_text"]
        asset.final_urls.append(payload["final_url"])
        if payload.get("description1"):
            asset.sitelink_asset.description1 = payload["description1"]
        if payload.get("description2"):
            asset.sitelink_asset.description2 = payload["description2"]
        for field in ("start_date", "end_date"):
            if payload.get(field):
                setattr(asset.sitelink_asset, field, payload[field])

    return _create_and_link(
        client, cid, changes["sitelinks"], client.enums.AssetFieldTypeEnum.SITELINK, populate, changes
    )


def _apply_create_negative_keyword_list(
    client: object, cid: str, changes: dict
) -> dict:
    """Create a shared negative keyword list and attach it to a campaign.

    Executes three sequential API calls. If any step fails, the result
    includes partial_failure info with the SharedSet resource name (if
    created) so the caller can clean up or retry the remaining steps.
    """
    # 1. Create the SharedSet
    try:
        shared_set_service = client.get_service("SharedSetService")
        ss_op = client.get_type("SharedSetOperation")
        shared_set = ss_op.create
        shared_set.name = changes["list_name"]
        shared_set.type_ = client.enums.SharedSetTypeEnum.NEGATIVE_KEYWORDS
        ss_response = shared_set_service.mutate_shared_sets(
            customer_id=cid, operations=[ss_op]
        )
        shared_set_resource = ss_response.results[0].resource_name
    except Exception as exc:
        return {
            "partial_failure": True,
            "shared_set_resource": None,
            "completed_steps": [],
            "failed_step": "create_shared_set",
            "error": _extract_error_message(exc),
        }

    # 2. Add keywords to the list
    try:
        sc_service = client.get_service("SharedCriterionService")
        sc_ops = []
        for kw_text in changes["keywords"]:
            sc_op = client.get_type("SharedCriterionOperation")
            criterion = sc_op.create
            criterion.shared_set = shared_set_resource
            criterion.keyword.text = kw_text
            criterion.keyword.match_type = getattr(
                client.enums.KeywordMatchTypeEnum, changes["match_type"]
            )
            sc_ops.append(sc_op)
        sc_service.mutate_shared_criteria(customer_id=cid, operations=sc_ops)
    except Exception as exc:
        return {
            "partial_failure": True,
            "shared_set_resource": shared_set_resource,
            "completed_steps": ["create_shared_set"],
            "failed_step": "add_keywords",
            "error": _extract_error_message(exc),
        }

    # 3. Attach the list to the campaign
    try:
        css_service = client.get_service("CampaignSharedSetService")
        css_op = client.get_type("CampaignSharedSetOperation")
        campaign_shared_set = css_op.create
        campaign_shared_set.campaign = client.get_service(
            "CampaignService"
        ).campaign_path(cid, changes["campaign_id"])
        campaign_shared_set.shared_set = shared_set_resource
        css_response = css_service.mutate_campaign_shared_sets(
            customer_id=cid, operations=[css_op]
        )
    except Exception as exc:
        return {
            "partial_failure": True,
            "shared_set_resource": shared_set_resource,
            "keyword_count": len(changes["keywords"]),
            "completed_steps": ["create_shared_set", "add_keywords"],
            "failed_step": "attach_to_campaign",
            "error": _extract_error_message(exc),
        }

    return {
        "shared_set_resource": shared_set_resource,
        "campaign_shared_set_resource": css_response.results[0].resource_name,
        "keyword_count": len(changes["keywords"]),
    }


def _apply_add_to_negative_keyword_list(
    client: object, cid: str, changes: dict
) -> dict:
    """Append keywords to an existing shared negative keyword list."""
    shared_set_service = client.get_service("SharedSetService")
    shared_set_resource = shared_set_service.shared_set_path(
        cid, changes["shared_set_id"]
    )

    sc_service = client.get_service("SharedCriterionService")
    operations = []
    for kw_text in changes["keywords"]:
        op = client.get_type("SharedCriterionOperation")
        criterion = op.create
        criterion.shared_set = shared_set_resource
        criterion.keyword.text = kw_text
        criterion.keyword.match_type = getattr(
            client.enums.KeywordMatchTypeEnum, changes["match_type"]
        )
        operations.append(op)

    response = sc_service.mutate_shared_criteria(
        customer_id=cid, operations=operations
    )
    return {
        "shared_set_resource": shared_set_resource,
        "resource_names": [r.resource_name for r in response.results],
        "keyword_count": len(response.results),
    }


def _parse_partial_failure_per_op(
    client: object, partial_failure_error: object
) -> dict:
    """Parse a Google Ads partial_failure_error proto into {op_index: message}.

    Returns an empty dict when there are no failures, when ``details`` is
    missing, or when proto deserialization fails for any reason — callers
    can still detect failed operations via empty ``result.resource_name``
    entries and surface ``partial_failure_error.message`` as a fallback.
    """
    if partial_failure_error is None:
        return {}
    if not getattr(partial_failure_error, "code", 0):
        return {}

    details = getattr(partial_failure_error, "details", None) or []
    out: dict = {}
    try:
        failure_msg = client.get_type("GoogleAdsFailure")
        failure_pb_cls = type(failure_msg).pb(failure_msg).__class__
        for detail in details:
            value = getattr(detail, "value", None)
            if value is None:
                continue
            failure = failure_pb_cls.FromString(value)
            for err in failure.errors:
                fpe = getattr(err.location, "field_path_elements", None)
                if fpe:
                    out[fpe[0].index] = err.message
    except Exception:
        pass
    return out


def _apply_attach_shared_set_to_campaigns(
    client: object, cid: str, changes: dict
) -> dict:
    """Create CampaignSharedSet linkages for one shared set across campaigns.

    Uses ``partial_failure=True`` so per-operation errors (e.g. attempting
    to attach a list to a campaign that already has it) don't fail the
    whole batch. Successful linkages are returned in ``resource_names``;
    failed linkages are surfaced under ``failed_campaigns`` with the
    originating campaign_id and per-op error message when parseable.
    """
    css_service = client.get_service("CampaignSharedSetService")
    campaign_service = client.get_service("CampaignService")
    shared_set_service = client.get_service("SharedSetService")

    shared_set_resource = shared_set_service.shared_set_path(
        cid, changes["shared_set_id"]
    )

    campaign_ids = list(changes["campaign_ids"])
    operations = []
    for campaign_id in campaign_ids:
        op = client.get_type("CampaignSharedSetOperation")
        css = op.create
        css.campaign = campaign_service.campaign_path(cid, campaign_id)
        css.shared_set = shared_set_resource
        operations.append(op)

    # CampaignSharedSetService.mutate_campaign_shared_sets does NOT accept a
    # flattened ``partial_failure`` kwarg (unlike GoogleAdsService.mutate);
    # it must be set on the request object.
    request = client.get_type("MutateCampaignSharedSetsRequest")
    request.customer_id = cid
    request.operations.extend(operations)
    request.partial_failure = True
    response = css_service.mutate_campaign_shared_sets(request=request)

    pf_error = getattr(response, "partial_failure_error", None)
    per_op_errors = _parse_partial_failure_per_op(client, pf_error)

    succeeded: list = []
    failed: list = []
    for idx, result in enumerate(response.results):
        if result.resource_name:
            succeeded.append(result.resource_name)
        else:
            failed.append(
                {
                    "campaign_id": str(campaign_ids[idx]),
                    "operation_index": idx,
                    "error": per_op_errors.get(
                        idx, "Unknown error (see partial_failure_message)"
                    ),
                }
            )

    out = {
        "shared_set_resource": shared_set_resource,
        "resource_names": succeeded,
        "campaign_count": len(succeeded),
    }
    if failed:
        out["partial_failure"] = True
        out["failed_campaigns"] = failed
        if pf_error is not None:
            msg = getattr(pf_error, "message", "")
            if msg:
                out["partial_failure_message"] = msg
    return out


def _apply_detach_shared_set_from_campaigns(
    client: object, cid: str, changes: dict
) -> dict:
    """Remove CampaignSharedSet linkages for one shared set across campaigns.

    The CampaignSharedSet resource name has a composite ID of the form
    ``{campaign_id}~{shared_set_id}`` so we can construct the resource path
    directly without needing to look up the linkage first.

    Uses ``partial_failure=True`` so per-operation errors (e.g. detaching
    a non-existent linkage) don't fail the whole batch. Successful removals
    are returned in ``removed_resource_names``; failed operations are
    surfaced under ``failed_campaigns`` with the originating campaign_id
    and per-op error message when parseable.
    """
    css_service = client.get_service("CampaignSharedSetService")

    shared_set_id = changes["shared_set_id"]
    campaign_ids = list(changes["campaign_ids"])
    operations = []
    for campaign_id in campaign_ids:
        op = client.get_type("CampaignSharedSetOperation")
        op.remove = (
            f"customers/{cid}/campaignSharedSets/{campaign_id}~{shared_set_id}"
        )
        operations.append(op)

    # partial_failure must be set on the request object — the flattened
    # kwarg is not supported by CampaignSharedSetService (see attach above).
    request = client.get_type("MutateCampaignSharedSetsRequest")
    request.customer_id = cid
    request.operations.extend(operations)
    request.partial_failure = True
    response = css_service.mutate_campaign_shared_sets(request=request)

    pf_error = getattr(response, "partial_failure_error", None)
    per_op_errors = _parse_partial_failure_per_op(client, pf_error)

    succeeded: list = []
    failed: list = []
    for idx, result in enumerate(response.results):
        if result.resource_name:
            succeeded.append(result.resource_name)
        else:
            failed.append(
                {
                    "campaign_id": str(campaign_ids[idx]),
                    "operation_index": idx,
                    "error": per_op_errors.get(
                        idx, "Unknown error (see partial_failure_message)"
                    ),
                }
            )

    out = {
        "shared_set_id": shared_set_id,
        "removed_resource_names": succeeded,
        "campaign_count": len(succeeded),
    }
    if failed:
        out["partial_failure"] = True
        out["failed_campaigns"] = failed
        if pf_error is not None:
            msg = getattr(pf_error, "message", "")
            if msg:
                out["partial_failure_message"] = msg
    return out


def _brand_list_criterion_operations(
    client: object, shared_set_resource: str, brand_ids: list[str]
) -> list:
    """Build SharedCriterionOperation creates from brand entity IDs."""
    operations = []
    for brand_id in brand_ids:
        op = client.get_type("SharedCriterionOperation")
        criterion = op.create
        criterion.shared_set = shared_set_resource
        # entity_id is the writable half of BrandInfo — display_name,
        # primary_url and status come back output-only from the API.
        criterion.brand.entity_id = str(brand_id)
        operations.append(op)
    return operations

def _attach_brand_list_resource(
    client: object,
    cid: str,
    shared_set_resource: str,
    campaign_ids: list[str],
    negative: bool,
) -> dict:
    """Create CampaignCriterion.brand_list attachments for one brand list.

    Brand lists are criteria, not CampaignSharedSet linkages — the criterion's
    ``negative`` flag decides whether the list excludes (True) or narrows
    targeting (False). ``partial_failure`` lets the remaining campaigns succeed
    when one of them does not support brand lists.
    """
    service = client.get_service("CampaignCriterionService")
    campaign_service = client.get_service("CampaignService")

    operations = []
    for campaign_id in campaign_ids:
        op = client.get_type("CampaignCriterionOperation")
        criterion = op.create
        criterion.campaign = campaign_service.campaign_path(cid, campaign_id)
        criterion.brand_list.shared_set = shared_set_resource
        criterion.negative = bool(negative)
        operations.append(op)

    request = client.get_type("MutateCampaignCriteriaRequest")
    request.customer_id = cid
    request.operations.extend(operations)
    request.partial_failure = True
    response = service.mutate_campaign_criteria(request=request)

    pf_error = getattr(response, "partial_failure_error", None)
    per_op_errors = _parse_partial_failure_per_op(client, pf_error)

    succeeded: list = []
    failed: list = []
    for idx, result in enumerate(response.results):
        if result.resource_name:
            succeeded.append(result.resource_name)
        else:
            failed.append(
                {
                    "campaign_id": str(campaign_ids[idx]),
                    "operation_index": idx,
                    "error": per_op_errors.get(
                        idx, "Unknown error (see partial_failure_message)"
                    ),
                }
            )

    out = {
        "shared_set_resource": shared_set_resource,
        "negative": bool(negative),
        "resource_names": succeeded,
        "campaign_count": len(succeeded),
    }
    if failed:
        out["partial_failure"] = True
        out["failed_campaigns"] = failed
        if pf_error is not None:
            msg = getattr(pf_error, "message", "")
            if msg:
                out["partial_failure_message"] = msg
    return out

def _apply_create_brand_list(client: object, cid: str, changes: dict) -> dict:
    """Create a BRANDS shared set and fill it — one atomic mutate.

    The set is created under the temporary resource name
    ``customers/{cid}/sharedSets/-1`` and the brand criteria reference that same
    name; Google replaces the negative ID inside the single request, so either
    the complete list exists or nothing does. The two-call version this replaces
    could leave an empty list behind when one brand ID was rejected — and it
    could not be dry-run at all, because the second call referenced a shared set
    that did not exist yet.

    Attaching to campaigns is a different entity type (CampaignCriterion) and
    therefore stays a second call; when it fails the list itself is reported as
    created rather than pretending nothing happened.
    """
    google_ads_service = client.get_service("GoogleAdsService")
    shared_set_resource = google_ads_service.shared_set_path(cid, "-1")

    ss_op = client.get_type("SharedSetOperation")
    ss_op.create.name = changes["list_name"]
    ss_op.create.type_ = client.enums.SharedSetTypeEnum.BRANDS

    # Order matters: the criteria can only reference the temporary name after
    # the operation that defines it, and no partial_failure here — this request
    # is meant to be all-or-nothing.
    create_set = client.get_type("MutateOperation")
    create_set.shared_set_operation = ss_op
    operations = [create_set]
    for criterion_op in _brand_list_criterion_operations(
        client, shared_set_resource, changes["brand_ids"]
    ):
        wrapper = client.get_type("MutateOperation")
        wrapper.shared_criterion_operation = criterion_op
        operations.append(wrapper)

    request = client.get_type("MutateGoogleAdsRequest")
    request.customer_id = cid
    request.mutate_operations.extend(operations)
    try:
        response = google_ads_service.mutate(request=request)
    except Exception as exc:
        return {
            "partial_failure": True,
            "shared_set_resource": None,
            "completed_steps": [],
            "failed_step": "create_brand_list",
            "error": _extract_error_message(exc),
        }

    responses = list(response.mutate_operation_responses)
    created_resource = responses[0].shared_set_result.resource_name if responses else ""
    criterion_resource_names = [
        entry.shared_criterion_result.resource_name
        for entry in responses[1:]
        if entry.shared_criterion_result.resource_name
    ]

    out = {
        "shared_set_resource": created_resource,
        "brand_count": len(criterion_resource_names),
        "criterion_resource_names": criterion_resource_names,
    }

    campaign_ids = list(changes.get("campaign_ids") or [])
    if campaign_ids:
        attachment = _attach_brand_list_resource(
            client,
            cid,
            created_resource,
            campaign_ids,
            bool(changes.get("negative", True)),
        )
        out["attachment"] = attachment
        if attachment.get("partial_failure"):
            out["partial_failure"] = True
            out["completed_steps"] = ["create_brand_list"]
            out["failed_step"] = "attach_to_campaigns"
    return out

def _apply_add_to_brand_list(client: object, cid: str, changes: dict) -> dict:
    """Append brands to an existing brand list."""
    shared_set_service = client.get_service("SharedSetService")
    shared_set_resource = shared_set_service.shared_set_path(
        cid, changes["shared_set_id"]
    )

    sc_service = client.get_service("SharedCriterionService")
    operations = _brand_list_criterion_operations(
        client, shared_set_resource, changes["brand_ids"]
    )
    response = sc_service.mutate_shared_criteria(
        customer_id=cid, operations=operations
    )
    return {
        "shared_set_resource": shared_set_resource,
        "resource_names": [r.resource_name for r in response.results],
        "brand_count": len(response.results),
    }

def _apply_remove_from_brand_list(client: object, cid: str, changes: dict) -> dict:
    """Remove brands (SharedCriteria) from a brand list.

    SharedCriterion has no status field, so this is a real removal — the
    composite resource name is ``{shared_set_id}~{criterion_id}``.
    """
    shared_set_id = changes["shared_set_id"]
    criterion_service = client.get_service("SharedCriterionService")

    operations = []
    for criterion_id in changes["criterion_ids"]:
        op = client.get_type("SharedCriterionOperation")
        op.remove = (
            f"customers/{cid}/sharedCriteria/{shared_set_id}~{criterion_id}"
        )
        operations.append(op)

    request = client.get_type("MutateSharedCriteriaRequest")
    request.customer_id = cid
    request.operations.extend(operations)
    request.partial_failure = True
    response = criterion_service.mutate_shared_criteria(request=request)

    pf_error = getattr(response, "partial_failure_error", None)
    per_op_errors = _parse_partial_failure_per_op(client, pf_error)

    removed: list = []
    failed: list = []
    for idx, result in enumerate(response.results):
        if result.resource_name:
            removed.append(result.resource_name)
        else:
            failed.append(
                {
                    "criterion_id": str(changes["criterion_ids"][idx]),
                    "operation_index": idx,
                    "error": per_op_errors.get(
                        idx, "Unknown error (see partial_failure_message)"
                    ),
                }
            )

    out = {
        "shared_set_id": shared_set_id,
        "removed_resource_names": removed,
        "removed_count": len(removed),
    }
    if failed:
        out["partial_failure"] = True
        out["failed_criteria"] = failed
        if pf_error is not None:
            msg = getattr(pf_error, "message", "")
            if msg:
                out["partial_failure_message"] = msg
    return out

def _apply_attach_brand_list_to_campaigns(
    client: object, cid: str, changes: dict
) -> dict:
    """Attach an existing brand list to campaigns as CampaignCriterion rows."""
    shared_set_service = client.get_service("SharedSetService")
    shared_set_resource = shared_set_service.shared_set_path(
        cid, changes["shared_set_id"]
    )
    return _attach_brand_list_resource(
        client,
        cid,
        shared_set_resource,
        list(changes["campaign_ids"]),
        bool(changes.get("negative", True)),
    )

def _apply_detach_brand_list_from_campaigns(
    client: object, cid: str, changes: dict
) -> dict:
    """Remove brand-list criteria from campaigns.

    Unlike CampaignSharedSet the criterion id cannot be derived from the
    shared set id, so the current attachments are read first and the matching
    rows removed. Campaigns without this list end up in ``not_attached``.
    """
    shared_set_id = changes["shared_set_id"]
    wanted = [str(c) for c in changes["campaign_ids"]]

    ads_service = client.get_service("GoogleAdsService")
    query = """
        SELECT campaign.id, campaign_criterion.criterion_id,
               campaign_criterion.brand_list.shared_set
        FROM campaign_criterion
        WHERE campaign_criterion.type = 'BRAND_LIST'
          AND campaign_criterion.status != 'REMOVED'
    """
    rows = list(ads_service.search(customer_id=cid, query=query))

    suffix = f"/sharedSets/{shared_set_id}"
    matches: list[tuple[str, str]] = []
    for row in rows:
        campaign_id = str(row.campaign.id)
        if campaign_id not in wanted:
            continue
        if not str(row.campaign_criterion.brand_list.shared_set).endswith(suffix):
            continue
        matches.append((campaign_id, str(row.campaign_criterion.criterion_id)))

    not_attached = sorted(set(wanted) - {campaign_id for campaign_id, _ in matches})
    if not matches:
        return {
            "shared_set_id": shared_set_id,
            "removed_resource_names": [],
            "removed_count": 0,
            "not_attached": not_attached,
        }

    criterion_service = client.get_service("CampaignCriterionService")
    operations = []
    for campaign_id, criterion_id in matches:
        op = client.get_type("CampaignCriterionOperation")
        op.remove = (
            f"customers/{cid}/campaignCriteria/{campaign_id}~{criterion_id}"
        )
        operations.append(op)

    request = client.get_type("MutateCampaignCriteriaRequest")
    request.customer_id = cid
    request.operations.extend(operations)
    request.partial_failure = True
    response = criterion_service.mutate_campaign_criteria(request=request)

    pf_error = getattr(response, "partial_failure_error", None)
    per_op_errors = _parse_partial_failure_per_op(client, pf_error)

    removed: list = []
    failed: list = []
    for idx, result in enumerate(response.results):
        if result.resource_name:
            removed.append(result.resource_name)
        else:
            failed.append(
                {
                    "campaign_id": matches[idx][0],
                    "criterion_id": matches[idx][1],
                    "operation_index": idx,
                    "error": per_op_errors.get(
                        idx, "Unknown error (see partial_failure_message)"
                    ),
                }
            )

    out = {
        "shared_set_id": shared_set_id,
        "removed_resource_names": removed,
        "removed_count": len(removed),
        "not_attached": not_attached,
    }
    if failed:
        out["partial_failure"] = True
        out["failed_criteria"] = failed
        if pf_error is not None:
            msg = getattr(pf_error, "message", "")
            if msg:
                out["partial_failure_message"] = msg
    return out

def _rollback_ad_group_settings(
    client: object, cid: str, changes: dict, ad_group_ids: list[str]
) -> dict:
    """Restore ad groups to the values they had before this plan ran."""
    from adloop.ads import ai_max as ai

    by_id = {
        group["ad_group_id"]: group for group in changes.get("ad_groups") or []
    }
    targets = [by_id[gid] for gid in ad_group_ids if gid in by_id]
    if not targets:
        return {"attempted": False, "restored": [], "failed": []}

    restored: list[str] = []
    failed: list[dict] = []
    for previous in sorted({bool(t.get("before")) for t in targets}):
        subset = [t for t in targets if bool(t.get("before")) == previous]
        try:
            outcome = ai.mutate_ad_group_search_term_matching(
                client, cid, subset, previous
            )
        except Exception as exc:  # noqa: BLE001 — rollback must never mask the original error
            failed.extend(
                {"ad_group_id": t["ad_group_id"], "error": _extract_error_message(exc)}
                for t in subset
            )
            continue
        restored.extend(outcome.get("succeeded") or [])
        failed.extend(outcome.get("failed") or [])

    return {
        "attempted": True,
        "restored": restored,
        "restored_value": targets[0].get("before"),
        "failed": failed,
    }

def _apply_ai_max_settings(client: object, cid: str, changes: dict) -> dict:
    """Apply AI Max controls — ad groups first, campaign second, never reversed.

    The state this must not leave behind is "AI Max on while search term
    matching is still enabled". Disabling matching changes nothing while AI Max
    is off, so doing it first closes that window entirely: if an ad group
    fails, the campaign step is not attempted, and if the campaign step fails,
    the ad groups are put back to their previous values.
    """
    from adloop.ads import ai_max as ai

    campaign_id = changes["campaign_id"]
    result: dict = {
        "campaign_id": campaign_id,
        "completed_steps": [],
    }
    if changes.get("warnings"):
        result["warnings"] = list(changes["warnings"])

    target_matching = changes.get("disable_search_term_matching")
    ad_groups = list(changes.get("ad_groups") or [])

    if target_matching is not None and ad_groups:
        group_outcome = ai.mutate_ad_group_search_term_matching(
            client, cid, ad_groups, bool(target_matching)
        )
        result["ad_group_mutation"] = group_outcome
        if group_outcome.get("failed"):
            result["failed_step"] = "ad_groups"
            result["partial_failure"] = True
            result["message"] = (
                "Search term matching could not be disabled on every selected "
                "ad group, so the campaign-level change was NOT made. AI Max "
                "stays as it was."
            )
            result["rollback"] = _rollback_ad_group_settings(
                client, cid, changes, group_outcome.get("succeeded") or []
            )
            result["readback"] = ai.read_ai_max_state(
                client, cid, campaign_id=campaign_id
            )
            return result
        result["completed_steps"].append("ad_groups")
    elif target_matching is not None:
        result["ad_group_mutation"] = {
            "succeeded": [],
            "failed": [],
            "count": 0,
            "note": "no non-removed ad groups matched",
        }

    try:
        campaign_outcome = ai.mutate_campaign_ai_max(
            client,
            cid,
            {
                "campaign_id": campaign_id,
                "enable_ai_max": changes.get("enable_ai_max"),
                "asset_automation_settings": (
                    changes.get("_asset_automation_settings_full")
                    if changes.get("asset_automation_changed")
                    else None
                ),
            },
        )
    except Exception as exc:  # noqa: BLE001 — must roll back before surfacing
        result["failed_step"] = "campaign"
        result["partial_failure"] = True
        result["error"] = _extract_error_message(exc)
        if "ad_groups" in result["completed_steps"]:
            result["rollback"] = _rollback_ad_group_settings(
                client, cid, changes, [group["ad_group_id"] for group in ad_groups]
            )
            result["message"] = (
                "The campaign-level change failed, so the ad group changes were "
                "rolled back. Nothing about AI Max or search term matching "
                "should have changed — verify with the readback below."
            )
        result["readback"] = ai.read_ai_max_state(
            client, cid, campaign_id=campaign_id
        )
        return result
    result["campaign_mutation"] = campaign_outcome
    if campaign_outcome.get("attempted"):
        result["completed_steps"].append("campaign")

    result["readback"] = ai.read_ai_max_state(client, cid, campaign_id=campaign_id)
    return result


# Asset extensions (callouts, structured snippets, business name, in-place
# edits) live in assets.py; these names stay importable from here.
from adloop.ads.assets import (  # noqa: E402
    _apply_add_ad_schedule,
    _apply_create_business_name_asset,
    _apply_create_call_asset,
    _apply_create_price_asset,
    _apply_create_promotion,
    _apply_create_callouts,
    _apply_create_structured_snippets,
    _apply_link_asset_to_customer,
    _apply_link_assets,
    _apply_update_call_asset,
    _apply_update_promotion,
    _apply_update_callout,
    _apply_update_sitelink,
    _apply_update_structured_snippet,
    draft_callouts,
    draft_structured_snippets,
)
