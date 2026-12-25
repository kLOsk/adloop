"""Meta Ads access tokens: storage, expiry and the one-time ``meta-login``.

Self-hosted AdLoop takes a token the user creates in Meta's own tools and
pastes once into a hidden prompt:

- **System user token** (Business settings → System users → Generate token,
  permission ``ads_read``): belongs to the business, does not expire unless
  60 days were chosen, and keeps working when a person leaves. Recommended.
- **User token** (Graph API Explorer, permission ``ads_read``): lasts an hour
  or two. With ``meta_ads.app_id`` and ``meta_ads.app_secret`` set, it is
  exchanged for one of about 60 days. Meta renews neither by itself, so the
  user signs in again before it ends.

The token travels in the ``Authorization`` header, never in a URL: URLs end
up in proxy logs and error texts. That is also why the token debugger, which
takes the token as a query parameter, is not called here. With an app secret
every request carries ``appsecret_proof`` (an HMAC of the token), so a leaked
token alone is of no use when the app requires the proof.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

READ_SCOPE = "ads_read"
# Either lets a token read ad accounts; ads_management could also change them.
_READING_SCOPES = {READ_SCOPE, "ads_management"}
_TIMEOUT_SECONDS = 30
_DAY = 24 * 3600
# What Meta gives a long-lived user token when it names no lifetime, and an
# expiring system user token.
_LONG_LIVED_SECONDS = 60 * _DAY
WARN_BEFORE_SECONDS = 10 * _DAY

SYSTEM_USER = "system_user"
USER = "user"

# Meta's access tokens start with EAA; caught in error texts whatever token it is.
_TOKEN_SHAPE = re.compile(r"\bEAA[A-Za-z0-9_-]{16,}")


class MetaAdsAuthError(Exception):
    """No usable Meta access token, or Meta refused it.

    Not a ``RuntimeError`` (see the Reddit and Microsoft errors):
    ``_structured_error`` gives it an actionable hint.
    """

    def __init__(self, message: str, *, error_code: str = ""):
        super().__init__(message)
        self.error_code = error_code


class MetaAdsApiError(Exception):
    """The Marketing API answered with an error.

    ``kind`` groups Meta's numeric codes: ``rate_limited``, ``permission``,
    ``not_found``, ``invalid_request``, ``too_much_data``, ``timeout``,
    ``version``, ``temporary`` or ``""``.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str = "",
        status: int = 0,
        code: int = 0,
        subcode: int = 0,
        trace_id: str = "",
        retry_after: int | None = None,
    ):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.code = code
        self.subcode = subcode
        self.trace_id = trace_id
        self.retry_after = retry_after


def scrub(text: str, secrets: list[str]) -> str:
    """``text`` without any of the secrets, or anything shaped like a Meta token."""
    for secret in sorted((s for s in secrets if s and len(s) >= 6), key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
    return _TOKEN_SHAPE.sub("[redacted]", text)


def appsecret_proof(access_token: str, app_secret: str) -> str:
    """HMAC-SHA256 of the token with the app secret as the key, in hex."""
    return hmac.new(app_secret.encode(), access_token.encode(), hashlib.sha256).hexdigest()


class MetaCredentials:
    """One Meta access token, with the app secret that signs its requests.

    ``expires_at`` is epoch seconds; 0 means no known end (a system user
    token, or a token whose lifetime Meta did not say).
    """

    def __init__(
        self,
        *,
        access_token: str,
        app_secret: str = "",
        expires_at: float = 0.0,
        kind: str = "",
    ):
        if not access_token:
            raise MetaAdsAuthError(
                "No Meta access token yet. Run `adloop meta-login` and paste a system user token "
                f"with the {READ_SCOPE} permission.",
                error_code="missing_token",
            )
        self.access_token = access_token
        self.app_secret = app_secret
        self.expires_at = float(expires_at or 0.0)
        self.kind = kind

    def token(self) -> str:
        if self.expires_at and time.time() >= self.expires_at:
            raise MetaAdsAuthError(
                "The Meta access token has expired. Meta does not renew it by itself: sign in to Meta again.",
                error_code="expired",
            )
        return self.access_token

    def proof(self) -> str:
        """The ``appsecret_proof`` for this token; empty without an app secret."""
        return appsecret_proof(self.access_token, self.app_secret) if self.app_secret else ""

    def secrets(self) -> list[str]:
        """What must never appear in an error or a log."""
        return [self.access_token, self.app_secret, self.proof()]

    def rejected(self, error: MetaAdsAuthError) -> None:
        """Called when the token has expired or Meta refused it.

        Does nothing here. A credentials provider that stores tokens can
        override it to note that the user has to sign in again. The caller
        still gets ``error``, whatever happens in here.
        """

    def expiry_note(self) -> str | None:
        """A warning in the last days of a token that ends."""
        if not self.expires_at:
            return None
        left = self.expires_at - time.time()
        if left > WARN_BEFORE_SECONDS:
            return None
        if left <= 0:
            return "The Meta access token has expired; sign in to Meta again."
        days = math.ceil(left / _DAY)
        return (
            f"The Meta access token expires in {days} day{'s' if days != 1 else ''} and Meta does not renew "
            "it by itself: sign in to Meta again before then."
        )


# ---------------------------------------------------------------------------
# The local token file
# ---------------------------------------------------------------------------


def _token_path(config: AdLoopConfig) -> Path:
    from adloop.config import _resolve_path

    return _resolve_path(config.meta_ads.token_path or "~/.adloop/meta_token.json")


def write_token_file(path: Path, data: dict) -> None:
    """Write the token file with owner-only permissions, in one step."""
    from adloop.private_files import write_private_json

    write_private_json(path, data)


def local_credentials(config: AdLoopConfig) -> MetaCredentials:
    """Credentials from the token file.

    Read on every call: the token is never renewed in the process, so there
    is no state to share, and a new ``adloop meta-login`` takes effect at once.
    """
    path = _token_path(config)
    data: Any = {}
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise MetaAdsAuthError(
                f"Cannot read the Meta token file {path} ({type(exc).__name__}). Run `adloop meta-login`.",
                error_code="missing_token",
            ) from None
    if not isinstance(data, dict):
        data = {}
    try:
        expires_at = float(data.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        expires_at = 0.0
    return MetaCredentials(
        access_token=str(data.get("access_token") or ""),
        app_secret=config.meta_ads.app_secret,
        expires_at=expires_at,
        kind=str(data.get("kind") or ""),
    )


# ---------------------------------------------------------------------------
# adloop meta-login
# ---------------------------------------------------------------------------


def _post_form(url: str, data: dict) -> tuple[int, dict]:
    import requests

    try:
        response = requests.post(url, data=data, timeout=_TIMEOUT_SECONDS, allow_redirects=False)
    except requests.RequestException as exc:
        raise MetaAdsAuthError(
            f"Could not reach Meta ({type(exc).__name__}); try again.", error_code="network",
        ) from None
    try:
        payload = response.json() if response.content else {}
    except ValueError:
        payload = {}
    return response.status_code, payload if isinstance(payload, dict) else {}


def exchange_user_token(config: AdLoopConfig, token: str, *, now: float | None = None) -> tuple[str, float]:
    """Trade a user token for a long-lived one: (token, expires_at).

    Sent as a form body, so neither the token nor the app secret is part of
    a URL.
    """
    from adloop.meta_ads.client import BASE_URL, api_version

    cfg = config.meta_ads
    status, payload = _post_form(f"{BASE_URL}/{api_version(config)}/oauth/access_token", {
        "grant_type": "fb_exchange_token",
        "client_id": cfg.app_id,
        "client_secret": cfg.app_secret,
        "fb_exchange_token": token,
    })
    fresh = str(payload.get("access_token") or "")
    if status != 200 or not fresh:
        error = payload.get("error")
        message = str(error.get("message") or "") if isinstance(error, dict) else ""
        raise MetaAdsAuthError(
            f"Meta did not exchange the token (HTTP {status})"
            + (f": {scrub(message, [token, cfg.app_secret])[:300]}" if message else ""),
            error_code="exchange_failed",
        )
    try:
        lifetime = float(payload.get("expires_in") or _LONG_LIVED_SECONDS)
    except (TypeError, ValueError):
        lifetime = float(_LONG_LIVED_SECONDS)
    return fresh, (time.time() if now is None else now) + lifetime


_KINDS = {
    "1": (SYSTEM_USER, 0),
    "2": (SYSTEM_USER, _LONG_LIVED_SECONDS),
    "3": (USER, 0),
}


def _ask_kind(ask: Callable[[str], str], say: Callable[[str], None]) -> tuple[str, int]:
    say("Which token is it?")
    say("  1  System user token that never expires (recommended)")
    say("  2  System user token that expires after 60 days")
    say("  3  User token, for example from the Graph API Explorer")
    while True:
        answer = ask("Choose 1, 2 or 3 [1]: ").strip() or "1"
        if answer in _KINDS:
            return _KINDS[answer]
        say("Please type 1, 2 or 3.")


def _printable(value: Any) -> str:
    """A name from Meta without control characters, for the terminal."""
    return "".join(ch if ch.isprintable() else " " for ch in str(value or ""))[:120]


def _check_permissions(credentials: MetaCredentials, config: AdLoopConfig, say: Callable[[str], None]) -> None:
    """Refuse a token without a reading permission, when Meta lists them."""
    from adloop.meta_ads.client import meta_get

    try:
        payload = meta_get(config, "me/permissions", credentials=credentials)
    except MetaAdsApiError:
        return  # Not every token can list its permissions; the read below decides.
    granted = {
        str(p.get("permission")) for p in payload.get("data") or []
        if isinstance(p, dict) and p.get("status") == "granted"
    }
    if not granted:
        return
    if not granted & _READING_SCOPES:
        raise MetaAdsAuthError(
            f"This token has no {READ_SCOPE} permission. Create it again with {READ_SCOPE} ticked.",
            error_code="missing_scope",
        )
    if "ads_management" in granted:
        say("Note: this token can also change campaigns. AdLoop previews every change and waits for your approval; "
            f"with {READ_SCOPE} alone it can only read.")


def token_login(
    config: AdLoopConfig,
    *,
    say: Callable[[str], None] = print,
    ask: Callable[[str], str] | None = None,
    ask_token: Callable[[str], str] | None = None,
) -> Path:
    """Take a pasted token, check it with a read and store it in ``token_path``."""
    from adloop.meta_ads.read import accessible_accounts

    cfg = config.meta_ads
    if ask_token is None:
        from getpass import getpass

        ask_token = getpass
    ask = ask or input
    say("Create a token in Meta, then paste it here. The input stays hidden.")
    say("  System user token (recommended): business.facebook.com → Settings → Users → System users,")
    say(f"  assign your ad accounts to it, then Generate token with the {READ_SCOPE} permission.")
    say(f"  User token: developers.facebook.com/tools/explorer, permission {READ_SCOPE}.")
    token = ask_token("Meta access token: ").strip()
    if not token or any(ch.isspace() for ch in token) or not token.isascii():
        raise MetaAdsAuthError(
            "That does not look like a Meta access token. Copy it again and run the command once more.",
            error_code="missing_token",
        )
    kind, lifetime = _ask_kind(ask, say)
    expires_at = time.time() + lifetime if lifetime else 0.0
    if kind == USER:
        if cfg.app_id and cfg.app_secret:
            try:
                token, expires_at = exchange_user_token(config, token)
            except MetaAdsAuthError as exc:
                if exc.error_code != "exchange_failed":
                    raise
                say(f"{exc}.")
                say("The token is used as it is; it may last only an hour or two.")
        else:
            say("Without meta_ads.app_id and meta_ads.app_secret in the config the token stays short-lived")
            say("(an hour or two). Set both and run the command again for one of about 60 days.")

    credentials = MetaCredentials(access_token=token, app_secret=cfg.app_secret, expires_at=expires_at, kind=kind)
    _check_permissions(credentials, config, say)
    try:
        accounts = accessible_accounts(config, credentials=credentials)
    except MetaAdsApiError as exc:
        raise MetaAdsAuthError(
            f"Meta refused to list the token's ad accounts, so nothing was stored: {exc}",
            error_code="check_failed",
        ) from None

    path = _token_path(config)
    write_token_file(path, {"access_token": token, "expires_at": expires_at, "kind": kind})
    if accounts:
        say("Ad accounts this token can read:")
        for account in accounts[:25]:
            say(f"  {account['ad_account_id']}  {_printable(account['name'])} ({_printable(account['currency'])})")
        if len(accounts) > 25:
            say(f"  … and {len(accounts) - 25} more")
        if not cfg.ad_account_id:
            say("Set the one to use by default as meta_ads.ad_account_id in ~/.adloop/config.yaml.")
    else:
        say("This token reaches no ad account yet. For a system user, assign the ad accounts to it")
        say("under Settings → Users → System users → Assign assets (view performance is enough).")
    if expires_at:
        say(f"The token expires on {time.strftime('%Y-%m-%d', time.localtime(expires_at))}; run "
            "`adloop meta-login` again before then.")
    return path
