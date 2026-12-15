"""LinkedIn Ads OAuth: refreshable credentials and the browser sign-in.

LinkedIn's Marketing API takes member (3-legged) OAuth only. The app needs
the Advertising API product; AdLoop asks for ``r_ads`` (ad accounts and
their structure), ``r_ads_reporting`` (analytics) and ``rw_ads``. Asking
for a different set later invalidates every earlier token, so the set is
fixed here and requested in full from the first sign-in.

Tokens: the access token lives 60 days, the refresh token 365 days from
the first sign-in. A refresh does not extend the refresh token, so after a
year the member signs in again. Refresh tokens are issued to approved
Marketing API apps; without one, the sign-in lasts as long as the access
token.

``adloop linkedin-login`` signs in once in the browser. LinkedIn matches
redirect URLs exactly, port included, so the app lists
``http://localhost:<linkedin_ads.redirect_port>/callback`` and the listener
binds that port.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

SCOPES = ("r_ads", "r_ads_reporting", "rw_ads")
SCOPE = " ".join(SCOPES)
AUTHORIZE_URL = "https://www.linkedin.com/oauth/v2/authorization"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
_EXPIRY_MARGIN_SECONDS = 300
_TIMEOUT_SECONDS = 30
_BROWSER_LOGIN_TIMEOUT_SECONDS = 300
# The access token's lifetime when LinkedIn names none (60 days).
_DEFAULT_ACCESS_SECONDS = 60 * 24 * 3600


class LinkedInAdsAuthError(Exception):
    """No usable LinkedIn sign-in, or LinkedIn refused it.

    Not a ``RuntimeError`` (see the Reddit and Microsoft errors):
    ``_structured_error`` gives it an actionable hint.
    """

    def __init__(self, message: str, *, error_code: str = ""):
        super().__init__(message)
        self.error_code = error_code


class LinkedInAdsApiError(Exception):
    """The LinkedIn Marketing API answered with an error."""

    def __init__(
        self,
        message: str,
        *,
        status: int = 0,
        url: str = "",
        code: str = "",
        retry_after: int | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.url = url
        self.code = code
        self.retry_after = retry_after


def _post_form(url: str, data: dict) -> tuple[int, dict]:
    import requests

    try:
        response = requests.post(url, data=data, timeout=_TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        raise LinkedInAdsAuthError(
            f"Could not reach LinkedIn's sign-in service ({type(exc).__name__}); try again.",
            error_code="network",
        ) from None
    try:
        payload = response.json() if response.content else {}
    except ValueError:
        payload = {}
    return response.status_code, payload if isinstance(payload, dict) else {}


def _redact(text: str, secrets: list[str] | None) -> str:
    for secret in sorted((x for x in secrets or [] if x and len(x) >= 4), key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
    return text


def _token_error(payload: dict, status: int, secrets: list[str] | None = None) -> LinkedInAdsAuthError:
    code = str(payload.get("error") or f"http_{status}")
    description = _redact(str(payload.get("error_description") or "").strip(), secrets)
    if code == "invalid_grant" or "expired" in description.lower() or "revoked" in description.lower():
        message = (
            "LinkedIn refused the stored sign-in (it expired after a year, was revoked, or the "
            "app's permissions changed). Sign in to LinkedIn again."
        )
        code = "invalid_grant"
    elif code in ("invalid_client", "unauthorized_client"):
        message = "LinkedIn rejected the app (client id or secret). Check linkedin_ads.client_id and client_secret."
    else:
        message = f"LinkedIn token request failed ({code})"
    if description:
        message += f": {description}"
    return LinkedInAdsAuthError(message, error_code=code)


def tokens_from_payload(payload: dict, *, now: float | None = None, refresh_expires_at: float = 0.0) -> dict:
    """The stored form of a token response (absolute expiry times)."""
    now = time.time() if now is None else now
    refresh_in = payload.get("refresh_token_expires_in")
    return {
        "access_token": str(payload.get("access_token") or ""),
        "expires_at": now + float(payload.get("expires_in") or _DEFAULT_ACCESS_SECONDS),
        "refresh_token": str(payload.get("refresh_token") or ""),
        # LinkedIn counts the refresh token's year from the first sign-in, so
        # a refresh answers with the time left; keep the earlier deadline when
        # it names none.
        "refresh_expires_at": now + float(refresh_in) if refresh_in else refresh_expires_at,
        "scope": str(payload.get("scope") or SCOPE),
    }


class LinkedInCredentials:
    """Bearer credentials for one LinkedIn member, refreshed when possible."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str = "",
        refresh_token: str = "",
        access_token: str = "",
        expires_at: float = 0.0,
        refresh_expires_at: float = 0.0,
    ):
        if not access_token and not refresh_token:
            raise LinkedInAdsAuthError(
                "No LinkedIn sign-in yet. Run `adloop linkedin-login` and sign in with the LinkedIn "
                "member who has access to the ad accounts.",
                error_code="missing_token",
            )
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.access_token = access_token
        self.expires_at = expires_at
        self.refresh_expires_at = refresh_expires_at
        self._lock = threading.Lock()

    def token(self) -> str:
        with self._lock:
            if not self.access_token or time.time() >= self.expires_at - _EXPIRY_MARGIN_SECONDS:
                self._refresh_locked()
            return self.access_token

    def invalidate(self) -> None:
        with self._lock:
            self.access_token = ""
            self.expires_at = 0.0

    def _refresh_locked(self) -> None:
        if not self.refresh_token:
            raise LinkedInAdsAuthError(
                "The LinkedIn sign-in expired (LinkedIn issued no refresh token for it). Sign in "
                "to LinkedIn again.",
                error_code="expired",
            )
        if not self.client_id or not self.client_secret:
            raise LinkedInAdsAuthError(
                "linkedin_ads.client_id and client_secret are needed to renew the LinkedIn sign-in.",
                error_code="missing_client",
            )
        status, payload = _post_form(TOKEN_URL, {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        })
        if status != 200 or not payload.get("access_token"):
            raise _token_error(payload, status, [self.client_secret, self.refresh_token, self.access_token])
        stored = tokens_from_payload(payload, refresh_expires_at=self.refresh_expires_at)
        self.access_token = stored["access_token"]
        self.expires_at = stored["expires_at"]
        if stored["refresh_token"]:
            self.refresh_token = stored["refresh_token"]
        self.refresh_expires_at = stored["refresh_expires_at"]
        self.persist(stored)

    def persist(self, stored: dict) -> None:
        """Store renewed tokens. Subclasses decide where."""


class FileLinkedInCredentials(LinkedInCredentials):
    """Credentials backed by the local token file (self-hosted)."""

    def __init__(self, *, token_path: Path, **kwargs: Any):
        super().__init__(**kwargs)
        self.token_path = token_path

    def persist(self, stored: dict) -> None:
        write_token_file(self.token_path, {
            "access_token": self.access_token,
            "expires_at": self.expires_at,
            "refresh_token": self.refresh_token,
            "refresh_expires_at": self.refresh_expires_at,
            "scope": stored.get("scope") or SCOPE,
        })


def write_token_file(path: Path, data: dict) -> None:
    """Write the token file with owner-only permissions, in one step."""
    from adloop.private_files import write_private_json

    write_private_json(path, data)


def _token_path(config: AdLoopConfig) -> Path:
    from adloop.config import _resolve_path

    return _resolve_path(config.linkedin_ads.token_path or "~/.adloop/linkedin_token.json")


_cache: dict[str, FileLinkedInCredentials] = {}
_cache_lock = threading.Lock()


def local_credentials(config: AdLoopConfig) -> LinkedInCredentials:
    """Credentials from the token file, shared per path within the process."""
    cfg = config.linkedin_ads
    path = _token_path(config)
    with _cache_lock:
        cached = _cache.get(str(path))
        if cached is not None and cached.client_id == cfg.client_id:
            return cached
        data: dict = {}
        if path.exists():
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError) as exc:
                raise LinkedInAdsAuthError(
                    f"Cannot read the LinkedIn token file {path}: {exc}. Run `adloop linkedin-login`.",
                    error_code="missing_token",
                ) from exc
        creds = FileLinkedInCredentials(
            token_path=path,
            client_id=cfg.client_id,
            client_secret=cfg.client_secret,
            refresh_token=str(data.get("refresh_token") or ""),
            access_token=str(data.get("access_token") or ""),
            expires_at=float(data.get("expires_at") or 0.0),
            refresh_expires_at=float(data.get("refresh_expires_at") or 0.0),
        )
        _cache[str(path)] = creds
        return creds


def reset_credentials_cache() -> None:
    with _cache_lock:
        _cache.clear()


def authorize_url(client_id: str, *, state: str, redirect_uri: str) -> str:
    from urllib.parse import urlencode

    return AUTHORIZE_URL + "?" + urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "scope": SCOPE,
    })


def exchange_code(client_id: str, client_secret: str, *, code: str, redirect_uri: str) -> dict:
    """Trade an authorization code for tokens (the stored form)."""
    status, payload = _post_form(TOKEN_URL, {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "client_secret": client_secret,
    })
    if status != 200 or not payload.get("access_token"):
        raise _token_error(payload, status, [client_secret, code])
    return tokens_from_payload(payload)


def missing_scopes(granted: str) -> list[str]:
    """The scopes AdLoop needs that a token response did not grant."""
    have = set(str(granted or "").replace(",", " ").split())
    return [s for s in SCOPES if s not in have] if have else []


def browser_login(
    config: AdLoopConfig,
    *,
    say: Callable[[str], None] = print,
    open_browser: Callable[[str], Any] | None = None,
    listen: Callable[[str, str], dict] | None = None,
) -> Path:
    """Sign in once in the browser and store the tokens in ``token_path``."""
    import secrets

    cfg = config.linkedin_ads
    if not cfg.client_id or not cfg.client_secret:
        raise LinkedInAdsAuthError(
            "Set linkedin_ads.client_id and linkedin_ads.client_secret in ~/.adloop/config.yaml first "
            "(LinkedIn developer portal → your app → Auth).",
            error_code="missing_client",
        )
    redirect_uri = f"http://localhost:{cfg.redirect_port}/callback"
    if open_browser is None:
        import webbrowser

        open_browser = webbrowser.open
    listener = None
    if listen is None:
        from adloop.oauth_redirect import RedirectListener, RedirectTimeout

        try:
            listener = RedirectListener(host="localhost", path="/callback", port=cfg.redirect_port,
                                        provider="LinkedIn")
        except OSError as exc:
            raise LinkedInAdsAuthError(
                f"Cannot listen on localhost:{cfg.redirect_port} for the sign-in ({exc}). Free the port "
                "or set linkedin_ads.redirect_port (and add the matching redirect URL to the app).",
                error_code="port_in_use",
            ) from None

        def listen(_uri: str, expected_state: str) -> dict:
            try:
                return listener.wait(_BROWSER_LOGIN_TIMEOUT_SECONDS, state=expected_state)
            except RedirectTimeout:
                raise LinkedInAdsAuthError(
                    "No sign-in arrived within 5 minutes. Run the command again.", error_code="timeout",
                ) from None

    state = secrets.token_urlsafe(16)
    url = authorize_url(cfg.client_id, state=state, redirect_uri=redirect_uri)
    say("Opening LinkedIn sign-in in your browser. Sign in as the member who has access to the ad")
    say(f"accounts. The app must list {redirect_uri} as an authorized redirect URL.")
    say("If the browser does not open, visit:")
    say(f"  {url}")
    try:
        open_browser(url)
    except Exception:  # noqa: BLE001: the URL is printed
        pass
    try:
        query = listen(redirect_uri, state)
    finally:
        if listener is not None:
            listener.close()
    if query.get("error"):
        description = str(query.get("error_description") or query["error"])
        raise LinkedInAdsAuthError(f"LinkedIn did not complete the sign-in: {description}",
                                   error_code=str(query["error"]))
    if query.get("state") != state:
        raise LinkedInAdsAuthError("The sign-in response does not belong to this sign-in; run the command again.",
                                   error_code="state_mismatch")
    if not query.get("code"):
        raise LinkedInAdsAuthError("The sign-in response carried no authorization code.", error_code="no_code")
    stored = exchange_code(cfg.client_id, cfg.client_secret, code=query["code"], redirect_uri=redirect_uri)
    missing = missing_scopes(stored["scope"])
    if missing:
        raise LinkedInAdsAuthError(
            "LinkedIn did not grant " + ", ".join(missing) + ". The app needs the Advertising API "
            "product (developer portal → Products).",
            error_code="missing_scope",
        )
    path = _token_path(config)
    write_token_file(path, stored)
    reset_credentials_cache()
    if not stored["refresh_token"]:
        say("Note: LinkedIn issued no refresh token, so this sign-in lasts 60 days.")
    return path
