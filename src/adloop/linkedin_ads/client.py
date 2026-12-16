"""LinkedIn Marketing API client: versioned REST, Rest.li 2.0 queries, errors.

Every call goes through :func:`li_get`:

- **Headers**: ``Authorization: Bearer``, ``Linkedin-Version: YYYYMM`` (no
  default on LinkedIn's side; each version lives at least a year) and
  ``X-Restli-Protocol-Version: 2.0.0``.
- **Queries** use Rest.li 2.0 syntax (``search=(status:(values:List(ACTIVE)))``,
  ``accounts=List(urn%3Ali%3AsponsoredAccount%3A123)``). Parentheses, commas
  and colons are syntax and stay as they are; URNs inside ``List(...)`` are
  percent-encoded. :func:`restli_list` and :func:`urn` build them, and the
  query string is assembled here so ``requests`` does not encode it again.
- **Errors**: LinkedIn answers ``{"status", "serviceErrorCode", "code",
  "message"}``. A 401 renews the token once; 429 (a daily quota, reset at
  midnight UTC, or the analytics throttle) raises at once.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from adloop.linkedin_ads.auth import LinkedInAdsApiError, LinkedInAdsAuthError

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

BASE_URL = "https://api.linkedin.com/rest"
# The Linkedin-Version this release was built and tested against.
DEFAULT_API_VERSION = "202611"
_TIMEOUT_SECONDS = 60
_MAX_MESSAGE = 500
# Rest.li syntax characters that must reach LinkedIn unencoded.
_RESTLI_SAFE = "(),:"


def _credentials(config: AdLoopConfig):
    from adloop.auth import get_linkedin_ads_credentials

    return get_linkedin_ads_credentials(config)


def api_version(config: AdLoopConfig) -> str:
    return (config.linkedin_ads.api_version or DEFAULT_API_VERSION).strip()


def urn(kind: str, entity_id: Any) -> str:
    """``urn:li:<kind>:<id>``; an id that already is a URN passes through."""
    text = str(entity_id).strip()
    return text if text.startswith("urn:li:") else f"urn:li:{kind}:{text}"


def urn_id(value: Any) -> str:
    """The trailing id of a URN (``urn:li:sponsoredCampaign:12`` → ``12``)."""
    return str(value or "").rsplit(":", 1)[-1]


def restli_list(values: list[str], *, encode: bool = True) -> str:
    """``List(a,b)``; URN values are percent-encoded, as LinkedIn asks."""
    items = [quote(v, safe="") if encode else v for v in values]
    return "List(" + ",".join(items) + ")"


def search_values(field: str, values: list[str], *, encode: bool = False) -> str:
    """One criterion of a ``search=(...)`` finder: ``field:(values:List(A,B))``.

    ``encode`` for URN values, which LinkedIn wants percent-encoded.
    """
    return f"{field}:(values:{restli_list(values, encode=encode)})"


def restli_value(value: Any) -> str:
    """A Rest.li 2.0 query value from dicts, lists and scalars.

    ``{"include": {"and": [...]}}`` becomes ``(include:(and:List(...)))``;
    keys and scalars are percent-encoded (URNs, facet keys), the syntax is not.
    """
    if isinstance(value, dict):
        return "(" + ",".join(f"{quote(str(k), safe='')}:{restli_value(v)}" for k, v in value.items()) + ")"
    if isinstance(value, (list, tuple)):
        return "List(" + ",".join(restli_value(v) for v in value) + ")"
    return quote(str(value), safe="")


def build_query(params: dict[str, Any]) -> str:
    """A query string with Rest.li values left as they are.

    Plain values (page tokens, field lists, finder names) are encoded except
    for Rest.li syntax; values built by :func:`restli_list` already carry
    encoded URNs and pass through the same way.
    """
    parts = []
    for key, value in params.items():
        if value is None or value == "":
            continue
        parts.append(f"{quote(str(key), safe='.')}={quote(str(value), safe=_RESTLI_SAFE + '%')}")
    return "&".join(parts)


def _scrub(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        if secret and len(secret) >= 8:
            text = text.replace(secret, "[redacted]")
    return text


def _retry_after(headers: Any) -> int | None:
    raw = headers.get("Retry-After") if headers is not None else None
    try:
        return max(int(float(raw)), 0) if raw is not None else None
    except (TypeError, ValueError):
        return None


def li_get(
    config: AdLoopConfig,
    path: str,
    params: dict[str, Any] | None = None,
    *,
    finder: bool = False,
) -> dict:
    """One authenticated GET against the versioned REST API."""
    import requests

    creds = _credentials(config)
    query = build_query(params or {})
    url = f"{BASE_URL}/{path.lstrip('/')}" + (f"?{query}" if query else "")
    headers = {
        "Linkedin-Version": api_version(config),
        "X-Restli-Protocol-Version": "2.0.0",
        "Accept": "application/json",
        "User-Agent": _user_agent(),
    }
    if finder:
        headers["X-RestLi-Method"] = "FINDER"

    refreshed = False
    while True:
        token = creds.token()
        headers["Authorization"] = f"Bearer {token}"
        try:
            response = requests.get(url, headers=headers, timeout=_TIMEOUT_SECONDS)
        except requests.RequestException as exc:
            raise LinkedInAdsApiError(
                f"Could not reach LinkedIn for {path} ({type(exc).__name__}); try again."
            ) from None
        status = response.status_code
        try:
            payload = response.json() if response.content else {}
        except ValueError:
            payload = {}
        if 200 <= status < 300:
            return payload if isinstance(payload, dict) else {"elements": payload}

        body = payload if isinstance(payload, dict) else {}
        code = str(body.get("code") or body.get("serviceErrorCode") or "")
        secrets = [token, config.linkedin_ads.client_secret, getattr(creds, "refresh_token", "")]
        message = _scrub(str(body.get("message") or ""), secrets)[:_MAX_MESSAGE]
        if status == 401 and not refreshed:
            refreshed = True
            creds.invalidate()
            continue
        if status == 401:
            raise LinkedInAdsAuthError(
                "LinkedIn rejected the sign-in even after renewing it"
                + (f": {message}" if message else "") + ". Sign in to LinkedIn again.",
                error_code="invalid_token",
            )
        if status == 429:
            raise LinkedInAdsApiError(
                "LinkedIn rate limit reached"
                + (f" ({message})" if message else "")
                + ". Daily limits reset at midnight UTC; the reporting throttle after a few minutes. "
                "Do not retry in a loop.",
                status=429, url=url, code=code or "TOO_MANY_REQUESTS", retry_after=_retry_after(response.headers),
            )
        if status == 426 or "version" in message.lower() and status == 400:
            raise LinkedInAdsApiError(
                f"LinkedIn no longer accepts API version {api_version(config)}"
                + (f": {message}" if message else "")
                + ". Update AdLoop (or set linkedin_ads.api_version to a current YYYYMM).",
                status=status, url=url, code=code or "VERSION",
            )
        raise LinkedInAdsApiError(
            f"LinkedIn API returned {status} for {path.split('?')[0]}" + (f": {message}" if message else ""),
            status=status, url=url, code=code,
        )


def paged(
    config: AdLoopConfig,
    path: str,
    params: dict[str, Any],
    *,
    page_size: int = 100,
    max_pages: int = 20,
    finder: bool = False,
) -> list[dict]:
    """Every element of a cursor-paged finder (``pageSize`` / ``pageToken``)."""
    elements: list[dict] = []
    token = ""
    for _ in range(max_pages):
        query = dict(params, pageSize=page_size)
        if token:
            query["pageToken"] = token
        payload = li_get(config, path, query, finder=finder)
        elements.extend(e for e in payload.get("elements") or [] if isinstance(e, dict))
        token = str((payload.get("metadata") or {}).get("nextPageToken") or "")
        if not token:
            break
    return elements


def _user_agent() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return f"adloop/{version('adloop')}"
    except PackageNotFoundError:
        return "adloop/dev"
