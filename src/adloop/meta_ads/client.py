"""Marketing API client: Graph API calls over plain HTTPS, paging, errors.

- **Requests**: ``GET https://graph.facebook.com/{version}/{path}`` with the
  token in the ``Authorization`` header and ``appsecret_proof`` when an app
  secret is set. Changes go out as POST through :func:`meta_post`, which only
  ``write.py`` and ``create.py`` call; the other POST starts an insights report
  (:func:`insight_pages`) and changes nothing in the ad account.
- **Paging**: Meta's ``paging.next`` links carry the access token in the URL,
  so they are never requested; the cursor is taken out and sent with a
  request of our own.
- **Errors**: ``{"error": {"message", "type", "code", "error_subcode",
  "fbtrace_id"}}``. Meta sends most of them with HTTP 400, so the numeric
  code decides, not the status. Nothing is retried on a rate limit.
- **Fields**: Meta refuses a whole request when one field name is unknown to
  the API version. :func:`read_rows` drops an optional field Meta names in
  such an error and asks again.
"""

from __future__ import annotations

import itertools
import json
import re
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from adloop.meta_ads.auth import MetaAdsApiError, MetaAdsAuthError, MetaCredentials, scrub

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

BASE_URL = "https://graph.facebook.com"
# The Graph API version this release was built against.
DEFAULT_API_VERSION = "v27.0"
_VERSION = re.compile(r"v\d{1,3}\.\d{1,2}")
_TIMEOUT_SECONDS = 60
_MAX_MESSAGE = 500

# What one answer holds, as on the other platforms: rows are read page by page
# and reading stops here, so an account's size does not decide the memory used.
MAX_REPORT_ROWS = 5_000
MAX_LIST_ROWS = 2_000

_REPORT_SECONDS = 90
_REPORT_WAITS = (1, 2, 3, 5)

# Error codes, from Meta's error and rate limiting references.
_RATE_CODES = frozenset({4, 17, 32, 613, *range(80000, 80007), 80008, 80009, 80014})
_TOKEN_CODES = frozenset({102, 190})
_PERMISSION_CODES = frozenset({3, 10, *range(200, 300)})
_TOO_MUCH_DATA_SUBCODE = 1487534
# Failures a smaller or prepared request can get around.
_TOO_LARGE = frozenset({"too_much_data", "timeout"})
_MISSING_OBJECT_SUBCODE = 33


def _credentials(config: AdLoopConfig) -> MetaCredentials:
    from adloop.auth import get_meta_ads_credentials

    return get_meta_ads_credentials(config)


def api_version(config: AdLoopConfig) -> str:
    """The Graph API version, also when written as ``27.0``."""
    raw = (config.meta_ads.api_version or DEFAULT_API_VERSION).strip().lower()
    version = raw if raw.startswith("v") else f"v{raw}"
    if not _VERSION.fullmatch(version):
        raise ValueError(f"meta_ads.api_version must look like {DEFAULT_API_VERSION}, got {raw!r}.")
    return version


def _user_agent() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return f"adloop/{version('adloop')}"
    except PackageNotFoundError:
        return "adloop/dev"


def _encode(params: dict[str, Any] | None) -> dict[str, str]:
    """Graph parameters: lists, objects and true/false as JSON, empty values left out."""
    out: dict[str, str] = {}
    for key, value in (params or {}).items():
        if value is None or value == "":
            continue
        out[key] = json.dumps(value, separators=(",", ":")) if isinstance(value, (dict, list, bool)) else str(value)
    return out


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _usage_wait(headers: Any) -> int | None:
    """Seconds until Meta accepts calls again, as far as its usage headers say."""
    waits: list[int] = []

    def parsed(name: str) -> Any:
        try:
            return json.loads(headers.get(name) or "null")
        except (AttributeError, TypeError, ValueError):
            return None

    business = parsed("X-Business-Use-Case-Usage")
    if isinstance(business, dict):
        for entries in business.values():
            for entry in entries if isinstance(entries, list) else []:
                if isinstance(entry, dict):  # minutes
                    waits.append(_int(entry.get("estimated_time_to_regain_access")) * 60)
    account = parsed("X-Ad-Account-Usage")
    if isinstance(account, dict):
        waits.append(_int(account.get("reset_time_duration")))
    longest = max(waits, default=0)
    return longest if longest > 0 else None


def _error_kind(status: int, code: int, subcode: int, message: str) -> str:
    text = message.lower()
    if code in _RATE_CODES or status == 429:
        return "rate_limited"
    if subcode == _TOO_MUCH_DATA_SUBCODE or "reduce the amount of data" in text:
        return "too_much_data"
    if code in _PERMISSION_CODES:
        return "permission"
    if code == 803 or (code == 100 and subcode == _MISSING_OBJECT_SUBCODE):
        return "not_found"
    if code == 2635:
        return "version"
    if code in (100, 3018):
        return "invalid_request"
    if code in (1, 2) or status >= 500:
        return "temporary"
    return ""


def _raise(config: AdLoopConfig, path: str, status: int, payload: Any, headers: Any, secrets: list[str]) -> None:
    body = payload.get("error") if isinstance(payload, dict) else None
    body = body if isinstance(body, dict) else {}
    code, subcode = _int(body.get("code")), _int(body.get("error_subcode"))
    message = str(body.get("message") or "")
    explained = str(body.get("error_user_msg") or "")
    if explained and explained not in message:
        message = f"{message} {explained}".strip()
    message = scrub(message, secrets)[:_MAX_MESSAGE]
    trace_id = str(body.get("fbtrace_id") or "")[:80]

    if code == 100 and "appsecret_proof" in message:
        raise MetaAdsAuthError(
            "Meta refused the app secret: meta_ads.app_secret does not belong to the app that issued the token.",
            error_code="wrong_app_secret",
        )
    if code in _TOKEN_CODES or (status == 401 and not code):
        expired = subcode == 463 or "expired" in message.lower()
        raise MetaAdsAuthError(
            ("The Meta access token has expired" if expired else "Meta rejected the access token")
            + (f": {message}" if message else "") + ("" if message.endswith(".") else ".")
            + " Sign in to Meta again.",
            error_code="expired" if expired else "invalid_token",
        )
    kind = _error_kind(status, code, subcode, message)
    details = {"kind": kind, "status": status, "code": code, "subcode": subcode, "trace_id": trace_id}
    if kind == "rate_limited":
        wait = _usage_wait(headers)
        raise MetaAdsApiError(
            "Meta rate limit reached" + (f" ({message})" if message else "") + ". "
            + (f"Meta accepts calls again in about {max(round(wait / 60), 1)} minute(s). " if wait else "")
            + "Do not retry in a loop.",
            retry_after=wait, **details,
        )
    if kind == "version":
        raise MetaAdsApiError(
            f"Meta no longer accepts API version {api_version(config)}" + (f": {message}" if message else "")
            + ". Update AdLoop, or set meta_ads.api_version to a current version.",
            **details,
        )
    raise MetaAdsApiError(
        f"Meta API error{f' {code}' if code else ''} (HTTP {status}) for {path}" + (f": {message}" if message else ""),
        **details,
    )


# The user has to sign in again. A refused app secret is not among them: the
# token may be fine.
_TOKEN_ENDED = {"expired", "invalid_token"}


def _request(
    config: AdLoopConfig,
    method: str,
    path: str,
    params: dict[str, Any] | None,
    credentials: MetaCredentials | None,
) -> dict:
    creds = credentials or _credentials(config)
    try:
        return _send(config, method, path, params, creds)
    except MetaAdsAuthError as exc:
        if exc.error_code in _TOKEN_ENDED:
            # Whatever goes wrong in the hook, the caller gets Meta's error.
            with suppress(Exception):
                creds.rejected(exc)
        raise


def _send(
    config: AdLoopConfig,
    method: str,
    path: str,
    params: dict[str, Any] | None,
    creds: MetaCredentials,
) -> dict:
    import requests

    token = creds.token()
    path = path.strip("/")
    query = _encode(params)
    proof = creds.proof()
    if proof:
        query["appsecret_proof"] = proof
    options: dict[str, Any] = {
        "headers": {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": _user_agent(),
        },
        "timeout": _TIMEOUT_SECONDS,
        # The Graph API answers directly; a redirect would carry the request elsewhere.
        "allow_redirects": False,
    }
    url = f"{BASE_URL}/{api_version(config)}/{path}"
    try:
        if method == "GET":
            response = requests.get(url, params=query, **options)
        else:
            response = requests.post(url, data=query, **options)
    except requests.Timeout:
        raise MetaAdsApiError(
            f"Meta did not answer in time for {path}.", kind="timeout",
        ) from None
    except requests.RequestException as exc:
        # The exception text can hold the URL; its type says enough.
        raise MetaAdsApiError(
            f"Could not reach Meta for {path} ({type(exc).__name__}); try again.", kind="temporary",
        ) from None
    try:
        payload = response.json() if response.content else {}
    except ValueError:
        payload = {}
    if 200 <= response.status_code < 300 and not (isinstance(payload, dict) and payload.get("error")):
        return payload if isinstance(payload, dict) else {"data": payload}
    _raise(config, path, response.status_code, payload, getattr(response, "headers", None), creds.secrets())
    raise AssertionError("unreachable")


def meta_get(
    config: AdLoopConfig,
    path: str,
    params: dict[str, Any] | None = None,
    *,
    credentials: MetaCredentials | None = None,
) -> dict:
    """One authenticated GET. ``credentials`` only for a token not stored yet."""
    return _request(config, "GET", path, params, credentials)


def meta_post(config: AdLoopConfig, path: str, params: dict[str, Any]) -> dict:
    """One authenticated POST, which changes the object at ``path``. Never retried."""
    return _request(config, "POST", path, params, None)


def _next_cursor(payload: dict) -> str:
    """The cursor of the next page; empty on the last one."""
    paging = payload.get("paging")
    if not isinstance(paging, dict) or not paging.get("next"):
        return ""
    cursors = paging.get("cursors")
    after = str(cursors.get("after") or "") if isinstance(cursors, dict) else ""
    if after:
        return after
    # Only the cursor is taken from the link; the link itself holds the token.
    return (parse_qs(urlsplit(str(paging["next"])).query).get("after") or [""])[0]


def paged(
    config: AdLoopConfig,
    path: str,
    params: dict[str, Any],
    *,
    limit: int,
    min_limit: int = 25,
    credentials: MetaCredentials | None = None,
) -> Iterator[dict]:
    """Every element of an edge, one page in memory at a time.

    When Meta says a page holds too much data, the page is asked for again in
    half the size, down to ``min_limit``.
    """
    after, seen = "", set()
    while True:
        query = dict(params, limit=limit)
        if after:
            query["after"] = after
        try:
            payload = meta_get(config, path, query, credentials=credentials)
        except MetaAdsApiError as exc:
            if exc.kind not in _TOO_LARGE or limit <= min_limit:
                raise
            limit = max(limit // 2, min_limit)
            continue
        yield from (e for e in payload.get("data") or [] if isinstance(e, dict))
        after = _next_cursor(payload)
        if not after or after in seen:
            return
        seen.add(after)


@dataclass
class Rows:
    """The rows read, whether Meta has more, and the fields it did not know."""

    rows: list[dict]
    truncated: bool = False
    refused_fields: list[str] = field(default_factory=list)


def _refused(exc: MetaAdsApiError, optional: list[str]) -> list[str]:
    """The optional fields an "unknown field" error is about."""
    if exc.kind != "invalid_request" or exc.code != 100:
        return []
    message = str(exc)
    named = [f for f in optional if re.search(rf"(?<![\w.]){re.escape(f.split('{')[0])}(?![\w.])", message)]
    if named:
        return named
    return list(optional) if "field" in message.lower() else []


def read_rows(
    config: AdLoopConfig,
    path: str,
    params: dict[str, Any],
    *,
    fields: Iterable[str],
    optional: Iterable[str] = (),
    limit: int = 200,
    max_rows: int = MAX_LIST_ROWS,
    pages: Callable[..., Iterator[dict]] | None = None,
    credentials: MetaCredentials | None = None,
) -> Rows:
    """Up to ``max_rows`` elements of an edge, without the fields Meta refuses."""
    pages = pages or paged
    wanted, extra, refused = list(fields), list(optional), []
    while True:
        query = dict(params, fields=",".join([*wanted, *extra]))
        try:
            source = pages(config, path, query, limit=limit, credentials=credentials)
            rows = list(itertools.islice(source, max_rows))
            more = len(rows) == max_rows and next(source, None) is not None
            return Rows(rows, more, refused)
        except MetaAdsApiError as exc:
            unknown = _refused(exc, extra)
            if not unknown:
                raise
            refused += unknown
            extra = [f for f in extra if f not in unknown]


# ---------------------------------------------------------------------------
# Insights: direct, or as a report Meta prepares
# ---------------------------------------------------------------------------


def insight_pages(
    config: AdLoopConfig,
    path: str,
    params: dict[str, Any],
    *,
    limit: int,
    credentials: MetaCredentials | None = None,
) -> Iterator[dict]:
    """The rows of ``{path}/insights``.

    Asked for directly first. When Meta finds that too much for one request,
    it prepares the same report in the background and the rows are read from
    there.
    """
    edge = f"{path}/insights"
    started = False
    try:
        for row in paged(config, edge, params, limit=limit, min_limit=limit, credentials=credentials):
            started = True
            yield row
        return
    except MetaAdsApiError as exc:
        if exc.kind not in _TOO_LARGE or started:
            raise
    run_id = str(_request(config, "POST", edge, params, credentials).get("report_run_id") or "")
    if not run_id.isdigit():
        raise MetaAdsApiError("Meta did not start the report; ask for a shorter date range.", kind="too_much_data")
    _wait_for_report(config, run_id, credentials)
    yield from paged(config, f"{run_id}/insights", {}, limit=limit, credentials=credentials)


def _wait_for_report(config: AdLoopConfig, run_id: str, credentials: MetaCredentials | None) -> None:
    waits = itertools.chain(_REPORT_WAITS, itertools.repeat(_REPORT_WAITS[-1]))
    stop_at = time.monotonic() + _REPORT_SECONDS
    for wait in waits:
        time.sleep(wait)
        run = meta_get(config, run_id, credentials=credentials)
        status = str(run.get("async_status") or "")
        if status == "Job Completed":
            return
        if status in ("Job Failed", "Job Skipped"):
            reason = scrub(str(run.get("error_user_msg") or run.get("error_message") or ""),
                           credentials.secrets() if credentials else [])[:_MAX_MESSAGE]
            raise MetaAdsApiError(
                "Meta could not build the report" + (f": {reason}" if reason else "")
                + ". Ask for a shorter date range, a higher level or no breakdown.",
                kind="too_much_data",
            )
        if time.monotonic() > stop_at:
            raise MetaAdsApiError(
                f"Meta is still building the report after {_REPORT_SECONDS} seconds. Ask for a shorter date "
                "range, a higher level or no breakdown.",
                kind="too_much_data",
            )
