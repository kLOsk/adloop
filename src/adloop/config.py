"""Load and validate AdLoop configuration from ~/.adloop/config.yaml."""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from adloop.private_files import protect_adloop_home


@dataclass
class GoogleConfig:
    project_id: str = ""
    credentials_path: str = ""  # empty = ~/.adloop/credentials.json, else Application Default Credentials
    token_path: str = "~/.adloop/token.json"


@dataclass
class GA4Config:
    property_id: str = ""

    def __post_init__(self) -> None:
        if self.property_id and not self.property_id.startswith("properties/"):
            self.property_id = f"properties/{self.property_id}"


@dataclass
class AdsConfig:
    developer_token: str = ""
    customer_id: str = ""
    login_customer_id: str = ""


@dataclass
class GscConfig:
    site_url: str = ""  # e.g. "https://example.com/" or "sc-domain:example.com"
    # Opt-in: Search Console write tools (submit/remove sitemaps). Off by
    # default so nobody grants the read-write ``webmasters`` scope unless
    # they use it.
    write_enabled: bool = False


@dataclass
class GtmConfig:
    account_id: str = ""
    container_id: str = ""
    # Opt-in: GTM write tools (draft tag/trigger changes, publish). Off by
    # default so nobody grants Tag Manager edit + publish authority unless
    # they use it; turning it on adds the write scopes to the OAuth grant.
    write_enabled: bool = False
    # Custom HTML tags run arbitrary JavaScript on every page they fire on.
    # Even with writes enabled, AdLoop refuses to create/edit them — or to
    # publish a workspace that adds/changes one — unless this is also on.
    allow_custom_html: bool = False


@dataclass
class MerchantConfig:
    account_id: str = ""  # numeric Merchant Center ID (see list_merchant_accounts)


@dataclass
class PageSpeedConfig:
    api_key: str = ""  # optional — keyless PSI calls work but are rate-limited


@dataclass
class RedditConfig:
    """Reddit Ads: own OAuth app (Reddit Business Manager → Developer
    Application), own token file. ``ad_account_id`` is the default account
    for every Reddit tool; ``username`` only feeds the User-Agent Reddit
    asks for (``platform:app:version (by /u/name)``)."""

    client_id: str = ""
    client_secret: str = ""
    ad_account_id: str = ""
    business_id: str = ""
    username: str = ""
    user_agent: str = ""  # empty = built from client_id + username
    token_path: str = "~/.adloop/reddit_token.json"


@dataclass
class MicrosoftAdsConfig:
    """Microsoft Advertising (Bing Ads) REST API.

    Needs a developer token (Microsoft Ads → Settings → Developer settings,
    or developers.ads.microsoft.com) and an Entra app registered as a public
    client with the msads.manage permission (``client_id``). ``adloop
    microsoft-login`` signs in once and stores the refresh token at
    ``token_path``. ``customer_id`` is the manager account (CustomerId
    header); ``ad_account_id`` the default ad account (CustomerAccountId).
    """

    developer_token: str = ""
    client_id: str = ""
    client_secret: str = ""  # only for confidential (web) apps; public clients leave it empty
    tenant: str = "common"
    customer_id: str = ""
    ad_account_id: str = ""
    token_path: str = "~/.adloop/microsoft_token.json"


@dataclass
class LinkedInAdsConfig:
    """LinkedIn Ads (Marketing API, versioned REST).

    Needs a LinkedIn developer app with the Advertising API product
    (``client_id``, ``client_secret``) and ``http://localhost:<redirect_port>/callback``
    in its authorized redirect URLs. ``adloop linkedin-login`` signs in once
    and stores the tokens at ``token_path``. ``ad_account_id`` is the default
    ad account; ``api_version`` the ``Linkedin-Version`` header (YYYYMM).
    """

    client_id: str = ""
    client_secret: str = ""
    ad_account_id: str = ""
    token_path: str = "~/.adloop/linkedin_token.json"
    redirect_port: int = 8765
    api_version: str = ""  # empty = the version this AdLoop release was tested with


@dataclass
class MetaAdsConfig:
    """Meta Ads (Facebook and Instagram, Marketing API), read-only.

    ``adloop meta-login`` takes an access token with the ``ads_read``
    permission (a system user token from Meta's business settings, or a user
    token) and stores it at ``token_path``. ``ad_account_id`` is the default
    ad account. ``app_id`` and ``app_secret`` belong to the Meta app that
    issued the token; they are optional, sign every request
    (``appsecret_proof``) and let a user token be exchanged for one of about
    60 days. ``api_version`` is the Graph API version (``v27.0``).
    """

    app_id: str = ""
    app_secret: str = ""
    ad_account_id: str = ""
    token_path: str = "~/.adloop/meta_token.json"
    api_version: str = ""  # empty = the version this AdLoop release was built for


@dataclass
class SafetyConfig:
    max_daily_budget: float = 50.0
    max_bid_increase_pct: int = 100
    require_dry_run: bool = True
    # Two-phase apply: confirm_and_apply refuses dry_run=false for a plan
    # that has not completed a dry-run pass yet. Unlike require_dry_run
    # (which blocks real writes entirely), this only enforces the order:
    # preview first, apply second.
    two_phase_apply: bool = False
    # Approval cards: when the AI app shows AdLoop's approval card (MCP
    # Apps), only a click on the card applies a change, and
    # confirm_and_apply(dry_run=false) from the model is refused. True also
    # accepts the approval in chat, for app surfaces that claim card support
    # but do not render it. Apps without cards that support confirmation
    # dialogs ask in a dialog before a real apply; True skips that as well.
    allow_chat_approval: bool = False
    log_file: str = "~/.adloop/audit.log"
    blocked_operations: list[str] = field(default_factory=list)


@dataclass
class ViewsConfig:
    # Views (MCP Apps): read results also drawn as a dashboard in apps that
    # show them (Claude, ChatGPT, VS Code). The answer the AI reads is the
    # same either way. Needs the optional prefab-ui package.
    enabled: bool = False


@dataclass
class AdLoopConfig:
    google: GoogleConfig = field(default_factory=GoogleConfig)
    ga4: GA4Config = field(default_factory=GA4Config)
    ads: AdsConfig = field(default_factory=AdsConfig)
    gsc: GscConfig = field(default_factory=GscConfig)
    gtm: GtmConfig = field(default_factory=GtmConfig)
    merchant: MerchantConfig = field(default_factory=MerchantConfig)
    pagespeed: PageSpeedConfig = field(default_factory=PageSpeedConfig)
    reddit: RedditConfig = field(default_factory=RedditConfig)
    microsoft_ads: MicrosoftAdsConfig = field(default_factory=MicrosoftAdsConfig)
    linkedin_ads: LinkedInAdsConfig = field(default_factory=LinkedInAdsConfig)
    meta_ads: MetaAdsConfig = field(default_factory=MetaAdsConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    views: ViewsConfig = field(default_factory=ViewsConfig)
    # Absolute path the config was resolved from (even if it did not exist
    # on disk when loaded). Used by the runtime to tell callers exactly
    # which file to edit when a safety flag overrides their request.
    source_path: str = ""


def _resolve_path(path_str: str) -> Path:
    """Expand ~ and env vars in a path string."""
    return Path(os.path.expandvars(os.path.expanduser(path_str)))


def _flag(raw: dict, key: str) -> bool:
    """Read an opt-in boolean strictly: only a real true (or true/yes/on/1
    as text) enables it. ``bool("false")`` is True, which must never be how
    a safety gate gets switched on.
    """
    value = raw.get(key, False)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "yes", "on", "1")


def _safety_flag(raw: dict, key: str, default: bool, safe: bool) -> bool:
    """Read a safety boolean strictly.

    A real bool is used as is; true/yes/on/1 and false/no/off/0 are accepted
    as text. A missing or blank key gives *default*. Any other value (a typo,
    a list) gives *safe*, the setting that keeps the stricter behaviour,
    rather than the truthiness of the value: ``"false"`` is truthy.
    """
    value = raw.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "yes", "on", "1"):
        return True
    if text in ("false", "no", "off", "0"):
        return False
    return safe


def _number(raw: dict, key: str, default: float) -> float:
    """Read a numeric safety limit; text such as "20" is converted.

    Whole numbers stay ints. NaN and infinity are refused: every comparison
    with NaN is False, so a NaN cap would switch the check off.
    """
    value = raw.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    number = None
    if not isinstance(value, bool):
        try:
            number = float(value)
        except (TypeError, ValueError):
            pass
    if number is None or not math.isfinite(number):
        raise ValueError(f"safety.{key} must be a finite number, got {value!r}")
    if isinstance(value, (int, float)):
        return value
    return int(number) if number.is_integer() else number


def _operations(raw: dict, key: str) -> list[str]:
    """Read a list of operation names.

    One bare name counts as a list of one, and names written as text with
    commas or spaces between them (``update_campaign, remove_entity``) are
    split, because kept as one string they would block nothing. Anything
    that is not a name or a list of names is refused by name rather than
    silently blocking nothing.
    """
    value = raw.get(key)
    if value is None:
        return []
    if isinstance(value, str):
        return [name for name in re.split(r"[\s,;]+", value) if name]
    if isinstance(value, dict):
        value = list(value)
    if not isinstance(value, (list, tuple, set)):
        raise ValueError(f"safety.{key} must be a list of operation names, got {value!r}")
    names: list[str] = []
    for item in value:
        if isinstance(item, (list, tuple, set)):
            names.extend(_operations({key: list(item)}, key))
        elif isinstance(item, str):
            names.extend(_operations({key: item}, key))
        else:
            raise ValueError(f"safety.{key} must be a list of operation names, got {item!r}")
    return names


def _section(raw: dict, key: str) -> dict:
    """Read one top-level section; a blank one (``safety:``) is empty."""
    value = raw.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{key} must be a section with settings below it, got {value!r}")
    return value


def _text(raw: dict, key: str, default: str = "") -> str:
    """Read a string setting, treating blank as absent.

    ``raw.get(key, default)`` only falls back when the key is *missing*, so an
    explicit ``token_path: ""`` — easy to produce from a template with blank
    placeholders — passed straight through. ``Path("")`` is ``Path(".")``, the
    working directory always exists, and adloop then tried to read the cwd as
    a token file and died with ``[Errno 1] Operation not permitted: '.'``,
    which points nowhere near the config that caused it.

    Also coerces non-strings, so ``customer_id: 1234567890`` in YAML arrives
    as text rather than an int.
    """
    value = raw.get(key, default)

    if value is None:
        return default

    return str(value).strip() or default

def _linkedin_account(value: str) -> str:
    """An ad account id, also when pasted as ``urn:li:sponsoredAccount:123``."""
    return value.rsplit(":", 1)[-1].strip() if value else value


def _port(raw: dict, key: str, default: int) -> int:
    value = raw.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        port = int(str(value).strip())
    except ValueError:
        raise ValueError(f"{key} must be a port number, got {value!r}") from None
    if not 1024 <= port <= 65535:
        raise ValueError(f"{key} must be between 1024 and 65535, got {port}")
    return port


def load_config(config_path: str | None = None) -> AdLoopConfig:
    """Load configuration from YAML file.

    Resolution order:
    1. Explicit ``config_path`` argument
    2. ``ADLOOP_CONFIG`` environment variable
    3. ``~/.adloop/config.yaml`` default
    """
    protect_adloop_home()

    if config_path is None:
        config_path = os.environ.get("ADLOOP_CONFIG", "~/.adloop/config.yaml")

    path = _resolve_path(config_path)
    resolved = str(path)

    if not path.exists():
        return AdLoopConfig(source_path=resolved)

    with open(path) as f:
        raw = yaml.safe_load(f) or {}

    google_raw = _section(raw, "google")
    ga4_raw = _section(raw, "ga4")
    ads_raw = _section(raw, "ads")
    gsc_raw = _section(raw, "gsc")
    gtm_raw = _section(raw, "gtm")
    merchant_raw = _section(raw, "merchant")
    pagespeed_raw = _section(raw, "pagespeed")
    reddit_raw = _section(raw, "reddit")
    microsoft_raw = _section(raw, "microsoft_ads")
    linkedin_raw = _section(raw, "linkedin_ads")
    meta_raw = _section(raw, "meta_ads")
    safety_raw = _section(raw, "safety")

    return AdLoopConfig(
        google=GoogleConfig(
            project_id=_text(google_raw, "project_id"),
            credentials_path=_text(google_raw, "credentials_path"),
            token_path=_text(google_raw, "token_path", "~/.adloop/token.json"),
        ),
        ga4=GA4Config(
            property_id=_text(ga4_raw, "property_id"),
        ),
        ads=AdsConfig(
            developer_token=_text(ads_raw, "developer_token"),
            customer_id=_text(ads_raw, "customer_id"),
            login_customer_id=_text(ads_raw, "login_customer_id"),
        ),
        gsc=GscConfig(
            site_url=_text(gsc_raw, "site_url"),
            write_enabled=_flag(gsc_raw, "write_enabled"),
        ),
        gtm=GtmConfig(
            account_id=_text(gtm_raw, "account_id"),
            container_id=_text(gtm_raw, "container_id"),
            write_enabled=_flag(gtm_raw, "write_enabled"),
            allow_custom_html=_flag(gtm_raw, "allow_custom_html"),
        ),
        merchant=MerchantConfig(
            account_id=_text(merchant_raw, "account_id"),
        ),
        pagespeed=PageSpeedConfig(
            api_key=_text(pagespeed_raw, "api_key"),
        ),
        reddit=RedditConfig(
            client_id=_text(reddit_raw, "client_id"),
            client_secret=_text(reddit_raw, "client_secret"),
            ad_account_id=_text(reddit_raw, "ad_account_id"),
            business_id=_text(reddit_raw, "business_id"),
            username=_text(reddit_raw, "username"),
            user_agent=_text(reddit_raw, "user_agent"),
            token_path=_text(reddit_raw, "token_path", "~/.adloop/reddit_token.json"),
        ),
        microsoft_ads=MicrosoftAdsConfig(
            developer_token=_text(microsoft_raw, "developer_token"),
            client_id=_text(microsoft_raw, "client_id"),
            client_secret=_text(microsoft_raw, "client_secret"),
            tenant=_text(microsoft_raw, "tenant", "common"),
            customer_id=_text(microsoft_raw, "customer_id"),
            ad_account_id=_text(microsoft_raw, "ad_account_id"),
            token_path=_text(microsoft_raw, "token_path", "~/.adloop/microsoft_token.json"),
        ),
        linkedin_ads=LinkedInAdsConfig(
            client_id=_text(linkedin_raw, "client_id"),
            client_secret=_text(linkedin_raw, "client_secret"),
            ad_account_id=_linkedin_account(_text(linkedin_raw, "ad_account_id")),
            token_path=_text(linkedin_raw, "token_path", "~/.adloop/linkedin_token.json"),
            redirect_port=_port(linkedin_raw, "redirect_port", 8765),
            api_version=_text(linkedin_raw, "api_version"),
        ),
        meta_ads=MetaAdsConfig(
            app_id=_text(meta_raw, "app_id"),
            app_secret=_text(meta_raw, "app_secret"),
            # Meta writes the id as act_123 in its API and as 123 in Ads Manager.
            ad_account_id=_text(meta_raw, "ad_account_id").removeprefix("act_"),
            token_path=_text(meta_raw, "token_path", "~/.adloop/meta_token.json"),
            api_version=_text(meta_raw, "api_version"),
        ),
        safety=SafetyConfig(
            max_daily_budget=_number(safety_raw, "max_daily_budget", 50.0),
            max_bid_increase_pct=_number(safety_raw, "max_bid_increase_pct", 100),
            require_dry_run=_safety_flag(safety_raw, "require_dry_run", True, True),
            two_phase_apply=_safety_flag(safety_raw, "two_phase_apply", False, True),
            allow_chat_approval=_safety_flag(safety_raw, "allow_chat_approval", False, False),
            log_file=_text(safety_raw, "log_file", "~/.adloop/audit.log"),
            blocked_operations=_operations(safety_raw, "blocked_operations"),
        ),
        views=ViewsConfig(enabled=_flag(_section(raw, "views"), "enabled")),
        source_path=resolved,
    )
