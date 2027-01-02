"""AdLoop MCP server — FastMCP instance with all tool registrations."""

from __future__ import annotations

import functools
import inspect
import json
import math
from typing import Annotated, Any, Callable

from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware
from fastmcp.utilities.docstring_parsing import parse_docstring
from mcp.types import Icon, ToolAnnotations
from pydantic import BeforeValidator, TypeAdapter

from adloop import __version__, diagnostics
from adloop.runtime import current_config
from adloop.uploads import STORE_UPLOAD_TOOL, UPLOAD_CARD_URI
from adloop.views import VIEW_MIME_TYPE, VIEW_URI, VIEWS, ViewMeta, view_resource, with_view
from adloop.safety.approval import (
    APPROVE_TOOL,
    CARD_MIME_TYPE,
    CARD_URI,
    STATE_TOOL,
    card_html,
    client_shows_cards,
    is_app_only,
    with_card,
)
from adloop.safety.card_pictures import PICTURE_TOOL

# openWorldHint: every tool talks to an external service (Google, Reddit,
# a live web page), which directories such as ChatGPT's require to be said.
_READONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
_DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)

# Toolset taxonomy: every tool carries exactly one of these tags (or "core",
# which survives every ADLOOP_TOOLSETS selection — health_check and
# confirm_and_apply must always be callable). Shared contract with AdLoop
# Cloud: the Laravel dashboard (config/toolsets.php) and the runtime's
# per-key filtering pin this list in their test suites.
TOOLSETS: dict[str, str] = {
    "ads": "Google Ads reads, writes, and planning",
    "ga4": "Google Analytics reads and key events",
    "tracking": "Cross-channel attribution and tracking code",
    "gtm": "Google Tag Manager reads and (opt-in) writes",
    "gsc": "Search Console reads",
    "web": "PageSpeed / web performance",
    "merchant": "Merchant Center reads",
    "reddit": "Reddit Ads reads, writes, and planning",
    "microsoft_ads": "Microsoft Advertising (Bing) reads and campaign management",
    "linkedin_ads": "LinkedIn Ads reads and analytics",
    "meta_ads": "Meta Ads (Facebook and Instagram) reads, insights, campaign creation, copies, audiences, tests and changes",
}

# Finer selections inside "ads" (issue #56): every ads tool also carries
# exactly one of these, derived in _tool() from its annotations, so "ads"
# keeps its meaning and a smaller session can ask for just the part it
# needs. The cross-reference tools that query Ads carry "ads:read" next to
# their "tracking" tag. Not part of the Cloud contract above.
ADS_SUBSETS: dict[str, str] = {
    "ads:read": "Google Ads reports, GAQL and the Ads/Analytics cross-checks",
    "ads:write": "Google Ads drafts and changes (turns on ads:read too)",
    "ads:plan": "Keyword ideas and budget forecasts",
}
_ADS_PLAN_TOOLS = frozenset({"discover_keywords", "estimate_budget"})


def _coerce_json_string_to_list(value):
    """Decode a JSON-array-shaped string into a native list.

    Some MCP clients (Cowork at the time of writing — see issue #28)
    serialize list-typed tool arguments as JSON-encoded strings rather
    than native arrays. Pydantic v2 rejects those calls with
    ``Input should be a valid list`` because string→list isn't a default
    coercion. This validator detects the pattern (``"[...]"``) and decodes
    it to an actual list so the standard list validator can proceed.

    Anything that isn't a JSON-encoded list passes through untouched —
    so legitimate native arrays and ``None`` are unaffected. The fix is
    invisible to the JSON schema (``Annotated`` metadata isn't included
    in schema generation), so well-behaved clients keep sending arrays.
    """
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            return value
        if isinstance(decoded, list):
            return decoded
    return value


# JSON-string-tolerant list aliases. Applied to every tool parameter that
# accepts a list so the server works equally well against clients that
# send native arrays and clients that pre-serialize them as JSON strings.
_StrList = Annotated[list[str], BeforeValidator(_coerce_json_string_to_list)]
_StrListOpt = Annotated[
    list[str] | None, BeforeValidator(_coerce_json_string_to_list)
]
_DictList = Annotated[list[dict], BeforeValidator(_coerce_json_string_to_list)]
_DictListOpt = Annotated[
    list[dict] | None, BeforeValidator(_coerce_json_string_to_list)
]
_StrOrDictList = Annotated[
    list[str | dict], BeforeValidator(_coerce_json_string_to_list)
]
_StrOrDictListOpt = Annotated[
    list[str | dict] | None, BeforeValidator(_coerce_json_string_to_list)
]

def _build_orchestration_instructions() -> str:
    """Compact orchestration hint sent via MCP ``InitializeResult.instructions``.

    Per the MCP spec, ``instructions`` is described as "a hint to the model" —
    not a place to dump a 50KB manual. So we send a curated, ~500-token subset
    covering the rules that matter most when used **without** the full
    orchestration rules loaded (e.g. in MCP clients that don't pick up project
    rules). The full ruleset stays canonical at:

      - ``.cursor/rules/adloop.mdc`` (Cursor — auto-loaded as a workspace rule)
      - ``.claude/rules/adloop.md`` (Claude Code in this repo)
      - ``~/.claude/CLAUDE.md`` (after the user runs ``adloop install-rules``)

    Clients that honor ``instructions`` (Claude Code, VSCode Copilot, Goose,
    Cursor v1.6+) will inject this hint into the LLM's system prompt
    automatically — so even users running AdLoop without any per-project
    rules file get the absolute must-knows around safety, dry-run defaults,
    and the most common cost-burning mistakes.

    The text itself does not point at those rules files: connector
    directories reject server text that references outside instruction
    sources.
    """
    return (
        "AdLoop connects Google Ads + Google Analytics (GA4) + Reddit Ads + your codebase. "
        "These are the *minimum* orchestration rules. Read these before using "
        "any write tool.\n\n"
        "SAFETY (always):\n"
        "- Every write tool returns a PREVIEW with a `plan_id`. Show the "
        "preview to the user and wait for explicit approval before calling "
        "`confirm_and_apply`.\n"
        "- Default to `dry_run=true` on `confirm_and_apply`. Only set "
        "`dry_run=false` after the user explicitly approves the preview. "
        "`require_dry_run` in config can override this.\n"
        "- Approval cards: in apps that show AdLoop's approval card with a "
        "preview (`approval: \"card\"`), the user approves with Test run and "
        "Apply on the card. The card appears where you call the write tool, "
        "above whatever you write next: say what you will change and why "
        "BEFORE the call, make it the last step of your turn, and follow it "
        "with one short line pointing to the card. "
        "`confirm_and_apply` with `dry_run=false` is refused in those apps "
        "unless the workspace allows approval in chat. In apps without cards that "
        "support confirmation dialogs, AdLoop asks the user in a dialog before a "
        "real apply; `NOT_CONFIRMED` means they declined and nothing changed, so "
        "ask instead of retrying.\n"
        "- Respect the config's `max_daily_budget` cap.\n"
        "- New Google Ads campaigns and RSAs, and every new Reddit campaign, "
        "ad group and ad, are created PAUSED. A new Google Ads ad group is "
        "enabled but cannot serve until one of its (paused) ads is enabled. "
        "The user must enable them after review.\n"
        "- A Google Ads dry run sends the exact change to Google with "
        "validate_only (nothing executes); DRY_RUN_FAILED means Google "
        "rejected the request, so nothing was changed and the apply would be "
        "rejected too. Per-row problems in an upload are not a rejection: they "
        "come back as `row_errors` with DRY_RUN_SUCCESS, and the apply would "
        "carry out the other rows.\n"
        "- One change at a time — don't batch unrelated writes.\n"
        "- Images without a public URL (a file on the user's computer, or one "
        "attached in the chat): call `upload_images`, which shows an upload card "
        "or returns an upload link, then use the upload ids it yields. An image "
        "attached to the chat cannot be passed to any tool, so don't suggest "
        "attaching as the way to get it into an ad; offer the upload or a public "
        "image URL.\n\n"
        "PRE-WRITE CHECKS (before any `draft_*`):\n"
        "- BROAD match keywords require Smart Bidding (MAXIMIZE_CONVERSIONS, "
        "tCPA, tROAS). Refuse BROAD on MANUAL_CPC. This is the #1 cause of "
        "wasted ad spend.\n"
        "- Verify `final_url` exists before creating ads or sitelinks. URLs "
        "to 404 pages destroy quality score.\n"
        "- If a campaign has zero conversions and high spend, fix tracking "
        "before adding more ads/keywords. Don't just throw budget at it.\n"
        "- If keyword quality scores are <5, fix ad relevance and landing "
        "pages before adding more keywords.\n\n"
        "DATA LITERACY:\n"
        "- Ads clicks > GA4 sessions is normal in EU markets due to GDPR "
        "consent rejection (typically 30-70% of users opt out). It's not a "
        "tracking bug. Use `analyze_campaign_conversions` and "
        "`attribution_check` — they factor this in.\n"
        "- `cost_micros / 1,000,000` = actual currency. Read tools "
        "auto-compute `metrics.cost`; only `run_gaql` returns raw micros.\n"
        "- New campaigns MUST have `geo_target_ids` or `radius_targets` set. "
        "Untargeted campaigns waste budget. Search campaigns take no language targeting any more "
        "(Google retired it in late September 2026): write the ads and landing "
        "page in the language you want to reach."
    )


def _gtm_defaults(account_id: str, container_id: str) -> tuple[str, str]:
    """Fall back to configured GTM defaults when ids are omitted."""
    cfg = current_config().gtm
    account_id = account_id or cfg.account_id
    container_id = container_id or cfg.container_id
    if not account_id or not container_id:
        from adloop.runtime import default_setting_hint

        raise ValueError(
            "gtm_account_id and gtm_container_id are required: pass them "
            "explicitly (see list_gtm_accounts / list_gtm_containers) or "
            + default_setting_hint("gtm.account_id / gtm.container_id", "Settings → Google & accounts")
            + "."
        )
    return account_id, container_id


mcp = FastMCP(
    "AdLoop",
    # Without this FastMCP reports its own version as the server's, so a
    # connected app saw the framework's number where the registry entry
    # and the server card say AdLoop's.
    version=__version__,
    instructions=_build_orchestration_instructions(),
    website_url="https://getadloop.com",
    # Clients that support MCP server icons show these instead of guessing
    # from the domain's favicon. Square and full-bleed, so a client's own
    # rounded mask leaves no stray corners.
    icons=[
        Icon(src="https://getadloop.com/icon-512.png", mimeType="image/png", sizes=["512x512"]),
        Icon(src="https://getadloop.com/favicon.svg", mimeType="image/svg+xml", sizes=["any"]),
    ],
)



# "core": ADLOOP_TOOLSETS enables components by tag (only=True), and an
# untagged resource would be switched off while tools still point at it.
@mcp.resource(
    CARD_URI,
    name="approval_card",
    tags={"core"},
    title="AdLoop approval card",
    description="Renders a change preview with Test run and Apply buttons.",
    mime_type=CARD_MIME_TYPE,
    meta={"ui": {"prefersBorder": False}},
)
def approval_card() -> str:
    return card_html()


@mcp.resource(
    UPLOAD_CARD_URI,
    name="upload_card",
    tags={"core"},
    title="AdLoop image upload",
    description="A drop zone that uploads images to AdLoop for use as ad assets.",
    mime_type=CARD_MIME_TYPE,
    meta={"ui": {"prefersBorder": False}},
)
def upload_card() -> str:
    from importlib import resources

    return resources.files("adloop").joinpath("upload_card.html").read_text(encoding="utf-8")


@mcp.resource(
    VIEW_URI,
    name="adloop_view",
    tags={"core"},
    title="AdLoop view",
    description="Draws a read result as a dashboard (charts and tables).",
    mime_type=VIEW_MIME_TYPE,
    meta={"ui": {"prefersBorder": False}},
)
def adloop_view():
    # Inline renderer self-hosted; hosted files plus their CSP when a
    # runtime serves them (set_renderer_base).
    return view_resource()


mcp.add_transform(ViewMeta())


# App-only tools and the card that calls each one.
_APP_ONLY_TOOLS = {
    APPROVE_TOOL: "AdLoop approval card",
    PICTURE_TOOL: "AdLoop approval card",
    STATE_TOOL: "AdLoop approval card",
    STORE_UPLOAD_TOOL: "AdLoop upload card",
}


class _AppOnlyToolsForCardClients(Middleware):
    """List app-only tools only to apps that render cards.

    The MCP Apps spec makes a card-capable app hide app-only tools from its
    model. An app without the extension knows nothing about that rule and
    would hand them to its model, so they are not offered to it at all.

    Calls are a different matter. Some apps send a card's own click without
    the extension declaration (the Claude iOS app does), so refusing every
    call from an "app without cards" breaks the card itself. The approval
    card's tools need no such check: they only act on the plan's one-time
    code, which goes to the card and never into the model's context. The
    upload card's tool passes with the declaration or its own code from
    upload_images.
    """

    async def on_list_tools(self, context, call_next):
        tools = await call_next(context)
        if client_shows_cards():
            return tools
        return [tool for tool in tools if not is_app_only(tool.meta)]

    async def on_call_tool(self, context, call_next):
        card = _APP_ONLY_TOOLS.get(context.message.name)
        if card and context.message.name == STORE_UPLOAD_TOOL:
            from adloop.safety.approval import upload_code_valid

            if upload_code_valid((context.message.arguments or {}).get("code", "")):
                card = None
        if card and context.message.name not in (APPROVE_TOOL, PICTURE_TOOL, STATE_TOOL) and not client_shows_cards():
            from fastmcp.exceptions import ToolError

            raise ToolError(f"{context.message.name} can only be called from the {card}.")
        return await call_next(context)


mcp.add_middleware(_AppOnlyToolsForCardClients())


_DRY_RUN_FLAG = TypeAdapter(bool)


def _wants_real_apply(arguments: dict | None) -> bool:
    """Whether a confirm_and_apply call asks for a real apply.

    Only a clear dry run skips the dialog. The tool reads ``dry_run`` with
    pydantic's lax booleans, which take more spellings of "no" than any
    list kept here ("off", "f", "n", ...), so the value is read the same
    way, and anything that is not a plain yes counts as a real apply.
    """
    args = arguments or {}
    if "dry_run" not in args:
        return False  # the tool's default is a dry run
    value = args["dry_run"]
    if isinstance(value, str):
        value = value.strip()
    try:
        return _DRY_RUN_FLAG.validate_python(value) is not True
    except ValueError:
        return True


class _ConfirmationDialog(Middleware):
    """Ask the user in a dialog before a real apply, in apps without cards.

    Apps that declared elicitation get the question from the server itself,
    so the AI cannot answer it on the user's behalf. Apps with cards keep
    the card, apps with neither keep the chat flow.
    """

    async def on_call_tool(self, context, call_next):
        message = context.message
        if message.name == "confirm_and_apply" and _wants_real_apply(message.arguments):
            from adloop.safety.approval import confirm_in_dialog

            outcome = await confirm_in_dialog(
                context.fastmcp_context, str((message.arguments or {}).get("plan_id") or "")
            )
            if outcome is not None:
                return outcome
        return await call_next(context)


mcp.add_middleware(_ConfirmationDialog())


# How long a confirmation dialog may stay open before its answer is refused.
# The SDK's default is ten minutes, and an answer after that comes back as a
# bare "Invalid or expired requestState": someone who stepped away from the
# screen has to be asked again. An hour covers that; the plan itself is
# applied at most once either way.
DIALOG_ANSWER_SECONDS = 3600


def _late_dialog_answer(ctx) -> str | None:
    """The plan_id when *ctx* answers a confirm_and_apply dialog, else None."""
    params = ctx.params or {}
    if ctx.method != "tools/call" or params.get("requestState") is None:
        return None
    if params.get("name") != "confirm_and_apply":
        return None
    return str((params.get("arguments") or {}).get("plan_id") or "")


def _boundary_class():
    """The SDK's request-state boundary, explaining a late dialog answer.

    An answer after DIALOG_ANSWER_SECONDS (or one the server can no longer
    unseal, after a key change) is refused by the SDK with the bare protocol
    error "Invalid or expired requestState". For confirm_and_apply that
    becomes a normal result saying the dialog expired and nothing changed.
    The state is still refused: nothing runs on an answer that failed the
    check, and every other method keeps the SDK's error.
    """
    import mcp_types
    from mcp.server.request_state import RequestStateBoundary
    from mcp.shared.exceptions import MCPError
    from mcp_types import INVALID_PARAMS

    class _ExplainingBoundary(RequestStateBoundary):
        async def __call__(self, ctx, call_next):
            plan_id = _late_dialog_answer(ctx)
            if plan_id is not None:
                try:
                    self._unseal(ctx)
                except MCPError as error:
                    if error.code != INVALID_PARAMS:
                        raise
                    from adloop.safety.approval import dialog_answer_expired

                    result = dialog_answer_expired(plan_id)
                    return mcp_types.CallToolResult(
                        content=[mcp_types.TextContent(type="text", text=json.dumps(result))],
                        structured_content=result,
                        is_error=False,
                    )
            return await super().__call__(ctx, call_next)

    return _ExplainingBoundary


def _seal_request_state(security) -> None:
    """Use *security* for the state a tool hands to the app between rounds."""
    from mcp.server.request_state import RequestStateBoundary

    mcp._request_state_security = security
    low_level = mcp._mcp_server
    boundary = _boundary_class()
    low_level.middleware[:] = [
        boundary(security, default_audience=low_level.name)
        if isinstance(m, RequestStateBoundary)
        else m
        for m in low_level.middleware
    ]


def set_request_state_keys(keys: list[bytes]) -> None:
    """Seal multi-round-trip state (confirmation dialogs) with stable keys.

    FastMCP seals the state a tool hands to the app between rounds with a
    per-process key unless told otherwise. A hosted runtime whose next round
    can reach another worker, or land after a restart, passes shared keys
    here (``keys[0]`` seals, every key unseals, for rotation).
    """
    from mcp.server.request_state import RequestStateSecurity

    _seal_request_state(RequestStateSecurity(keys=keys, ttl=DIALOG_ANSWER_SECONDS))


def _use_dialog_lifetime() -> None:
    """Give the per-process key the same answer time as the stable keys."""
    from mcp.server.request_state import RequestStateSecurity

    _seal_request_state(RequestStateSecurity.ephemeral(ttl=DIALOG_ANSWER_SECONDS))


_use_dialog_lifetime()

# name -> tags of every registered tool, so health_check can say which tools
# this server offers without reaching into FastMCP internals.
_TOOL_TAGS: dict[str, frozenset[str]] = {}
# Tags enabled by ADLOOP_TOOLSETS (None: the full catalog).
_ENABLED_TAGS: set[str] | None = None
# Toolsets the local server hid at startup because their platform is not
# set up (see hide_unconfigured_platforms), so health_check can say why.
_HIDDEN_TAGS: set[str] = set()


# The API each toolset calls, linked at the end of every tool description:
# directory reviews ask descriptions to reference the API they target.
_API_DOCS: dict[str, str] = {
    "ads": "Google Ads API: https://developers.google.com/google-ads/api/docs/start",
    "ga4": (
        "Google Analytics Data API: "
        "https://developers.google.com/analytics/devguides/reporting/data/v1 "
        "and Admin API: https://developers.google.com/analytics/devguides/config/admin/v1"
    ),
    "tracking": (
        "Google Analytics Data API: "
        "https://developers.google.com/analytics/devguides/reporting/data/v1 "
        "and Google Ads API: https://developers.google.com/google-ads/api/docs/start"
    ),
    "gtm": "Tag Manager API: https://developers.google.com/tag-platform/tag-manager/api/v2",
    "gsc": "Search Console API: https://developers.google.com/webmaster-tools",
    "web": "PageSpeed Insights API: https://developers.google.com/speed/docs/insights/v5/about",
    "merchant": "Merchant API: https://developers.google.com/merchant/api/overview",
    "reddit": "Reddit Ads API: https://ads-api.reddit.com/docs/v3/",
    "microsoft_ads": "Microsoft Advertising API: https://learn.microsoft.com/advertising/guides/",
    "linkedin_ads": "LinkedIn Marketing API: https://learn.microsoft.com/linkedin/marketing/",
    "meta_ads": "Meta Marketing API: https://developers.facebook.com/docs/marketing-api/",
    # health_check and confirm_and_apply act on whichever platform is set up.
    "core": (
        "Google Ads API: https://developers.google.com/google-ads/api/docs/start, "
        "Google Analytics Data API: "
        "https://developers.google.com/analytics/devguides/reporting/data/v1 "
        "and Reddit Ads API: https://ads-api.reddit.com/docs/v3/"
    ),
}


# Write tools that do not produce a preview of their own.
_NO_CARD_TOOLS = frozenset({"confirm_and_apply", "discard_change", APPROVE_TOOL, STORE_UPLOAD_TOOL})


def _with_approval_card(fn: Callable) -> Callable:
    """Hand a write tool's preview to the approval card when the app shows one."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return with_card(fn(*args, **kwargs))

    return wrapper


def _tool(*, title: str, annotations: ToolAnnotations, tags: set[str], **kwargs):
    """Register a tool with its title in both places MCP defines one, and
    with a link to the API it calls.

    The tool's own ``title`` is what clients display; ``annotations.title``
    is what directory reviews (Claude's connector portal) check. One title,
    copied into the shared annotation preset, keeps them from drifting.
    Descriptions that already link their API (the free-form query tools,
    which point at the query reference) keep their own link.
    """
    annotations = annotations.model_copy(update={"title": title})
    docs = " ".join(_API_DOCS[tag] for tag in sorted(tags) if tag in _API_DOCS)

    def register(fn):
        # FastMCP's own parser: it moves an Args: section into the
        # parameter schema, so the description must not repeat it.
        description = parse_docstring(fn).description or inspect.cleandoc(fn.__doc__ or "")
        if docs and "https://" not in description:
            description = f"{description}\n\n{docs}"
        name = kwargs.get("name") or fn.__name__
        options = dict(kwargs)
        tool_tags = set(tags)
        if "ads" in tool_tags and not tool_tags & set(ADS_SUBSETS):
            if name in _ADS_PLAN_TOOLS:
                tool_tags.add("ads:plan")
            elif annotations.read_only_hint:
                tool_tags.add("ads:read")
            else:
                tool_tags.add("ads:write")
        if not annotations.read_only_hint and name not in _NO_CARD_TOOLS:
            # Write tools return a preview; apps with MCP Apps support
            # render it as the approval card.
            options["meta"] = {**(options.get("meta") or {}), "ui": {"resourceUri": CARD_URI}}
            fn = _with_approval_card(fn)
        if name in VIEWS:
            # Read tools with a view: apps that show MCP Apps also get it
            # as a dashboard while views are on (see adloop.views).
            fn = with_view(name, fn)
        if not is_app_only(options.get("meta")):
            _TOOL_TAGS[name] = frozenset(tool_tags)
        return mcp.tool(
            title=title,
            annotations=annotations,
            tags=tool_tags,
            description=description,
            **options,
        )(fn)

    return register


def _reddit_structured_error(exc: Exception) -> dict | None:
    """Reddit-specific translations; keyed on exception type so Reddit's
    ``invalid_grant`` never gets the "Reconnect Google" hint below."""
    from adloop.reddit.auth import RedditApiError, RedditAuthError
    from adloop.runtime import deployment_mode

    hosted = deployment_mode() == "server"
    if isinstance(exc, RedditAuthError):
        if exc.error_code == "invalid_grant":
            return {
                "error": "Reddit authentication failed — the refresh token was revoked or expired.",
                "hint": (
                    "Reconnect Reddit Ads in your AdLoop Cloud dashboard "
                    "(Settings → Reddit Ads), then retry."
                    if hosted
                    else "Run `adloop init` and redo the Reddit Ads step (the old "
                    "token at ~/.adloop/reddit_token.json was discarded)."
                ),
                "auth_error": "REDDIT_INVALID_GRANT",
            }
        if exc.error_code in ("missing_refresh_token", "missing_client"):
            return {
                "error": str(exc),
                "hint": (
                    "Connect Reddit Ads in your AdLoop Cloud dashboard (Settings → Reddit Ads)."
                    if hosted
                    else "Run `adloop init` and complete the Reddit Ads step, or set "
                    "reddit.client_id / reddit.client_secret / reddit.token_path in the config."
                ),
                "auth_error": "REDDIT_NOT_CONNECTED",
            }
        if exc.error_code == "insufficient_scope":
            return {
                "error": str(exc),
                "hint": (
                    "Reconnect Reddit Ads in the dashboard and approve write access."
                    if hosted
                    else "Re-run the Reddit step of `adloop init`; it requests adsread and adsedit."
                ),
                "auth_error": "REDDIT_INSUFFICIENT_SCOPES",
            }
        return {
            "error": str(exc),
            "hint": (
                "Reconnect Reddit Ads (Settings → Reddit Ads)."
                if hosted
                else "Check reddit.client_id / reddit.client_secret and re-run `adloop init`."
            ),
            "auth_error": "REDDIT_AUTH_FAILED",
        }
    if isinstance(exc, RedditApiError):
        if exc.status == 429:
            return {
                "error": str(exc),
                "hint": (
                    "Reddit rate-limits per user and endpoint group (reporting: 60 "
                    "requests/min). Wait for the reset before calling again; do "
                    "not retry in a loop."
                ),
                "auth_error": "REDDIT_RATE_LIMITED",
                "reset_seconds": exc.reset_seconds,
            }
        if exc.status == 403:
            return {
                "error": str(exc),
                "hint": (
                    "The authorizing Reddit user needs a role on this ad account "
                    "(Business Manager → Ad accounts → Members) and the token needs "
                    "the adsedit scope for writes. Check ad_account_id against "
                    "list_reddit_accounts."
                ),
                "auth_error": "REDDIT_FORBIDDEN",
            }
        if exc.status == 404:
            return {
                "error": str(exc),
                "hint": "The entity or ad account id does not exist or is not visible to this user.",
            }
        return {"error": str(exc), "reddit_status": exc.status}
    return None


def _microsoft_ads_structured_error(exc: Exception) -> dict | None:
    """Microsoft Advertising translations, keyed on exception type."""
    from adloop.microsoft_ads.auth import MicrosoftAdsApiError, MicrosoftAdsAuthError

    if isinstance(exc, MicrosoftAdsAuthError):
        from adloop.runtime import deployment_mode

        if deployment_mode() == "server":
            # Hosted: the connection lives in the deployment's dashboard; there
            # is no local sign-in command to run.
            hosted_hints = {
                "missing_developer_token": "Microsoft Advertising is not enabled on this deployment yet.",
                "missing_client": "Microsoft Advertising is not enabled on this deployment yet.",
                "not_an_account_user": (
                    "Invite a Microsoft account or a work (Entra) user to the ad account in Microsoft "
                    "Advertising, then reconnect Microsoft in the dashboard as that user. Signing in with "
                    "Google is not supported yet."
                ),
                "google_identity": (
                    "This account's users sign in with Google, which is not supported yet. Invite a "
                    "Microsoft account or a work (Entra) user to the ad account, then reconnect Microsoft "
                    "in the dashboard as that user."
                ),
            }
            return {
                "error": str(exc),
                "hint": hosted_hints.get(
                    exc.error_code,
                    "Reconnect Microsoft Advertising in the dashboard with the account that has "
                    "access to the ad accounts, then retry.",
                ),
                "auth_error": "MICROSOFT_ADS_" + (exc.error_code or "auth").upper(),
            }
        hints = {
            "missing_developer_token": (
                "Request a developer token in Microsoft Advertising (Settings → Developer "
                "settings, or https://developers.ads.microsoft.com/Account) and set "
                "microsoft_ads.developer_token."
            ),
            "missing_client": "Set microsoft_ads.client_id to the Entra app id, then run `adloop microsoft-login`.",
            "not_an_account_user": (
                "Invite a Microsoft account or a work (Entra) user to the ad account in Microsoft "
                "Advertising, then run `adloop microsoft-login` as that user. Signing in with Google "
                "is not supported yet."
            ),
            "google_identity": (
                "This account's users sign in with Google, which AdLoop does not support yet. Invite a "
                "Microsoft account or a work (Entra) user to the ad account, then run "
                "`adloop microsoft-login` as that user."
            ),
        }
        return {
            "error": str(exc),
            "hint": hints.get(
                exc.error_code,
                "Run `adloop microsoft-login` and sign in with the account that has access "
                "to the Microsoft Advertising accounts, then restart the MCP server.",
            ),
            "auth_error": "MICROSOFT_ADS_" + (exc.error_code or "auth").upper(),
        }
    if isinstance(exc, MicrosoftAdsApiError):
        if exc.status == 429:
            return {
                "error": str(exc),
                "hint": (
                    f"Wait {exc.retry_after or 60} seconds before calling Microsoft Advertising again; "
                    "do not retry in a loop."
                ),
                "auth_error": "MICROSOFT_ADS_RATE_LIMITED",
                "retry_after": exc.retry_after,
            }
        result = {"error": str(exc), "microsoft_ads_codes": exc.codes or None}
        if exc.tracking_id:
            result["tracking_id"] = exc.tracking_id
        if set(exc.codes) & {"106", "UserIsNotAuthorized", "1102", "CampaignServiceInvalidAccountId"}:
            result["hint"] = (
                "The signed-in user has no access to this account, or the account or customer id "
                "is wrong. Check list_microsoft_ads_accounts."
            )
        return result
    return None


def _linkedin_ads_structured_error(exc: Exception) -> dict | None:
    """LinkedIn Ads translations, keyed on exception type."""
    from adloop.linkedin_ads.auth import LinkedInAdsApiError, LinkedInAdsAuthError

    if isinstance(exc, LinkedInAdsAuthError):
        from adloop.runtime import deployment_mode

        code = "LINKEDIN_ADS_" + (exc.error_code or "auth").upper()
        if deployment_mode() == "server":
            hint = (
                "LinkedIn Ads is not enabled on this deployment yet."
                if exc.error_code == "missing_client"
                else "Reconnect LinkedIn Ads in the dashboard with the LinkedIn member who has access "
                "to the ad accounts, then retry."
            )
            return {"error": str(exc), "hint": hint, "auth_error": code}
        hints = {
            "missing_client": (
                "Set linkedin_ads.client_id and client_secret (LinkedIn developer portal → your app → "
                "Auth), then run `adloop linkedin-login`."
            ),
            "missing_scope": "Add the Advertising API product to the LinkedIn app, then run `adloop linkedin-login`.",
        }
        return {
            "error": str(exc),
            "hint": hints.get(
                exc.error_code,
                "Run `adloop linkedin-login` and sign in as the LinkedIn member who has access to the "
                "ad accounts, then restart the MCP server.",
            ),
            "auth_error": code,
        }
    if isinstance(exc, LinkedInAdsApiError):
        if exc.status == 429:
            result = {
                "error": str(exc),
                "hint": "Wait before calling LinkedIn again; do not retry in a loop.",
                "auth_error": "LINKEDIN_ADS_RATE_LIMITED",
            }
            if exc.retry_after:
                result["retry_after"] = exc.retry_after
            return result
        result = {"error": str(exc), "linkedin_ads_code": exc.code or None, "linkedin_ads_status": exc.status}
        if exc.status == 403 and "account management list" in str(exc).lower():
            # Development tier: changes only on the ad accounts the app lists.
            result["hint"] = (
                "LinkedIn lets an app on the Development tier change only the ad accounts on its list. "
                "Add this ad account in the LinkedIn developer portal (your app → Products → Advertising "
                "API → View Ad Accounts → Add Ad Account; up to 5 on the Development tier), then draft "
                "the change again. Reading works without it."
            )
            result["auth_error"] = "LINKEDIN_ADS_ACCOUNT_NOT_MAPPED"
        elif exc.status == 403:
            result["hint"] = (
                "The signed-in LinkedIn member has no role on this ad account (or not one that allows "
                "this). Check list_linkedin_ad_accounts and the account's users in Campaign Manager."
            )
        elif exc.status == 404:
            result["hint"] = "The id does not exist in this ad account. Check list_linkedin_ad_accounts and get_linkedin_campaigns."
        return result
    return None


def _meta_ads_structured_error(exc: Exception) -> dict | None:
    """Meta Ads translations, keyed on exception type."""
    from adloop.meta_ads.auth import MetaAdsApiError, MetaAdsAuthError
    from adloop.runtime import deployment_mode

    hosted = deployment_mode() == "server"
    if isinstance(exc, MetaAdsAuthError):
        code = "META_ADS_" + (exc.error_code or "auth").upper()
        if exc.error_code == "network":
            hint = "Meta could not be reached; try again in a moment."
        elif hosted:
            hint = (
                "Meta Ads is not enabled on this deployment yet."
                if exc.error_code in ("missing_client", "wrong_app_secret")
                else "Reconnect Meta Ads in the dashboard (Settings → Meta Ads) with the Meta user who has access "
                "to the ad accounts, then retry."
            )
        elif exc.error_code == "wrong_app_secret":
            hint = (
                "Set meta_ads.app_id and app_secret to the Meta app the token was created with, or leave both "
                "empty (developers.facebook.com → your app → App settings → Basic)."
            )
        else:
            hint = (
                "Run `adloop meta-login` and paste a new token with the ads_read permission. A system user "
                "token from Meta's business settings does not expire."
            )
        return {"error": str(exc), "hint": hint, "auth_error": code}
    if isinstance(exc, MetaAdsApiError):
        result = {"error": str(exc), "meta_ads_code": exc.code or None, "meta_ads_status": exc.status or None}
        if exc.trace_id:
            result["trace_id"] = exc.trace_id
        if exc.kind == "rate_limited":
            result["auth_error"] = "META_ADS_RATE_LIMITED"
            result["hint"] = (
                "Wait before calling Meta again; do not retry in a loop. An app without full access to the "
                "Marketing API has a low limit, so a few reports in a row can reach it."
            )
            if exc.retry_after:
                result["retry_after"] = exc.retry_after
        elif exc.kind == "permission":
            result["auth_error"] = "META_ADS_PERMISSION_DENIED"
            result["hint"] = (
                "The token may not read this ad account. It needs the ads_read permission and access to the "
                "account: for a system user, assign the ad account to it in Meta's business settings. "
                "list_meta_ad_accounts shows what the token reaches."
            )
        elif exc.kind == "not_found":
            result["hint"] = (
                "The id does not exist or the token may not see it. list_meta_ad_accounts and "
                "get_meta_campaigns show the ids it reaches."
            )
        elif exc.kind == "too_much_data":
            result["hint"] = "Ask for a shorter date range, one campaign, a higher level or no breakdown."
        elif exc.kind in ("temporary", "timeout"):
            result["hint"] = "Meta had a temporary problem or was too slow; try once more in a minute."
        return result
    return None


def _structured_error(fn_name: str, exc: Exception) -> dict:
    """Translate common auth failures into actionable structured errors."""
    reddit = _reddit_structured_error(exc)
    if reddit is not None:
        reddit.setdefault("tool", fn_name)
        return reddit
    microsoft = _microsoft_ads_structured_error(exc)
    if microsoft is not None:
        microsoft.setdefault("tool", fn_name)
        return microsoft
    linkedin = _linkedin_ads_structured_error(exc)
    if linkedin is not None:
        linkedin.setdefault("tool", fn_name)
        return linkedin
    meta = _meta_ads_structured_error(exc)
    if meta is not None:
        meta.setdefault("tool", fn_name)
        return meta

    err = str(exc)
    err_lower = err.lower()

    # Access levels belong to the Google Cloud project that owns the OAuth
    # client (developer tokens were sunset on 2026-09-09). v25+ names the
    # project; older API versions still answer with the token wording.
    if (
        "cloud_project_not_approved_for_production" in err_lower
        or "developer_token_not_approved" in err_lower
        or "only approved for use with test accounts" in err_lower
    ):
        return {
            "error": (
                "Google Ads authorization failed — your Google Cloud project's "
                "API access level (Test) cannot reach production accounts."
            ),
            "hint": (
                "Open the project's Google Ads API Overview page "
                "(https://console.cloud.google.com/google/ads-apis/overview) and "
                "apply for Explorer access (usually granted automatically) or "
                "Basic access (needs the OAuth consent screen brand-verified: "
                "External and In production). Or switch AdLoop to a test account."
            ),
            "auth_error": "CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION",
        }

    if "developer_token_invalid" in err_lower or "developer token is not valid" in err_lower:
        return {
            "error": "Google Ads authentication failed — the configured developer token is invalid.",
            "hint": (
                "Since September 2026 no developer token is needed: remove "
                "`ads.developer_token` from `~/.adloop/config.yaml`. API access "
                "belongs to the Google Cloud project that owns your OAuth client. "
                "OAuth is working if GA4 tools succeed."
            ),
            "auth_error": "DEVELOPER_TOKEN_INVALID",
        }

    if "invalid_grant" in err_lower or "revoked" in err_lower:
        from adloop.runtime import deployment_mode

        return {
            "error": "Authentication failed — OAuth token expired or revoked.",
            "hint": (
                "Reconnect Google in your AdLoop Cloud dashboard "
                "(Settings → Google), then retry."
                if deployment_mode() == "server"
                else "Delete ~/.adloop/token.json and re-run any tool to "
                "trigger re-authorization. If this keeps happening, "
                "publish the GCP consent screen to 'In production'."
            ),
            "auth_error": "INVALID_GRANT",
        }

    if "deleted_client" in err_lower or "invalid_client" in err_lower:
        from adloop.runtime import deployment_mode

        return {
            "error": (
                "Authentication failed — the OAuth client behind your stored "
                "credentials no longer exists or is invalid."
            ),
            # On a hosted server the user never sees an OAuth client: the
            # fix is reconnecting, and pointing at a product would be an ad.
            "hint": (
                "Reconnect Google in your AdLoop Cloud dashboard "
                "(Settings → Google), then retry."
                if deployment_mode() == "server"
                else "If you set up AdLoop before v0.10 with its bundled "
                "credentials: that shared Google Cloud project has been "
                "retired. Fastest fix: AdLoop Cloud (https://getadloop.com) — "
                "connect Google in two clicks, no Google Cloud project "
                "needed. To stay self-hosted, run `adloop init` and supply "
                "your own OAuth credentials. If you already use your own "
                "project, verify client id/secret in "
                "~/.adloop/credentials.json."
            ),
            "auth_error": "OAUTH_CLIENT_DELETED_OR_INVALID",
        }

    if (
        "insufficient authentication scopes" in err_lower
        or "insufficient_scope" in err_lower
        or "act_insufficient_permission" in err_lower
    ):
        from adloop.runtime import deployment_mode as _deployment_mode

        return {
            "error": (
                "Authorization failed — the stored OAuth token lacks a "
                "required scope."
            ),
            "hint": (
                "Your Google connection predates a newer permission (e.g. "
                "Tag Manager or Search Console). Reconnect Google in your "
                "AdLoop Cloud dashboard (Settings → Google) and leave all "
                "permission boxes ticked."
                if _deployment_mode() == "server"
                else "This token was granted before a newer API scope was "
                "added (e.g. Tag Manager or Search Console). Delete "
                "~/.adloop/token.json and re-run any tool to re-consent "
                "with the full scope set. Also ensure the corresponding "
                "API is enabled in your GCP project."
            ),
            "auth_error": "INSUFFICIENT_SCOPES",
        }

    if "statuscode.unauthenticated" in err_lower:
        return {
            "error": "Authentication failed — Google rejected the request as unauthenticated.",
            "hint": (
                "If GA4 tools work but Ads tools fail, check `ads.developer_token`. "
                "Otherwise delete ~/.adloop/token.json and re-run any tool to "
                "trigger re-authorization."
            ),
            "details": err,
        }

    return {"error": err, "tool": fn_name}


def _finite(value):
    """Return *value* with NaN and Infinity replaced by None.

    JSON has no such numbers. FastMCP up to 4.1 sent them as null; from 4.2
    a result that holds one fails the whole call ("Tool result contains a
    non-finite float"). AdLoop computes none itself, but an upstream API can
    hand one over (a ratio with nothing below the line), and one such cell
    must not cost the user the other rows. Containers are only rebuilt when
    something in them changed.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        cleaned = {key: _finite(item) for key, item in value.items()}
        return cleaned if any(cleaned[key] is not value[key] for key in value) else value
    if isinstance(value, (list, tuple)):
        cleaned = [_finite(item) for item in value]
        if all(new is old for new, old in zip(cleaned, value)):
            return value
        return cleaned if isinstance(value, list) else tuple(cleaned)
    return value


def _safe(fn: Callable) -> Callable:
    """Wrap a tool function so exceptions return structured error dicts.

    When ``ADLOOP_DEBUG`` is set, the resulting callable is additionally
    instrumented via :mod:`adloop.diagnostics` to emit tool_start/tool_end
    events and update the last-activity timestamp.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return _finite(fn(*args, **kwargs))
        except RuntimeError as e:
            return {"error": str(e)}
        except Exception as e:
            return _structured_error(fn.__name__, e)

    return diagnostics.wrap_tool(wrapper)

# ---------------------------------------------------------------------------
# Health Check
# ---------------------------------------------------------------------------


@_tool(title="Connection health check", annotations=_READONLY, tags={"core"})
@_safe
def health_check() -> dict:
    """Test AdLoop connectivity — checks OAuth token, GA4 API, Google Ads API,
    and (when configured) the Reddit Ads and Microsoft Advertising APIs.

    Returns the status of each service and actionable guidance when something
    is broken, which makes it the diagnostic for failures in other tools.
    """
    from adloop.ads.client import GOOGLE_ADS_API_VERSION

    status = {
        "ga4": "unknown",
        "ads": "unknown",
        "config": "ok",
        "google_ads_api_version": GOOGLE_ADS_API_VERSION,
    }

    try:
        from google.ads.googleads.client import _DEFAULT_VERSION
        if _DEFAULT_VERSION != GOOGLE_ADS_API_VERSION:
            status["ads_version_note"] = (
                f"AdLoop is pinned to {GOOGLE_ADS_API_VERSION} but the "
                f"google-ads library defaults to {_DEFAULT_VERSION}. "
                f"A newer API version is available — update "
                f"GOOGLE_ADS_API_VERSION in ads/client.py when ready to migrate."
            )
    except ImportError:
        pass

    def _ga4_failed(surface: str, e: Exception) -> None:
        parsed = _structured_error("health_check", e)
        status["ga4"] = "error"
        status[surface] = "error"
        status["ga4_error"] = parsed["error"]
        if "hint" in parsed:
            status["ga4_hint"] = parsed["hint"]
        if "auth_error" in parsed:
            status["ga4_auth_error"] = parsed["auth_error"]
        if "details" in parsed:
            status["ga4_error_details"] = parsed["details"]

    # Two surfaces: the Admin API lists properties, the Data API serves every
    # report. A project can have one enabled and not the other, so "ok" means
    # both answered.
    try:
        from adloop.ga4.reports import get_account_summaries as _ga4_test

        result = _ga4_test(current_config())
        status["ga4_admin"] = "ok"
        status["ga4_properties"] = result.get("total_properties", 0)
    except Exception as e:
        _ga4_failed("ga4_admin", e)
    else:
        from adloop.ga4.reports import first_property, probe_data_api

        prop = current_config().ga4.property_id or first_property(result)
        if not prop:
            status["ga4"] = "ok"
            status["ga4_data"] = "not_checked"
        else:
            try:
                probe_data_api(current_config(), prop)
                status["ga4"] = "ok"
                status["ga4_data"] = "ok"
            except Exception as e:
                _ga4_failed("ga4_data", e)

    try:
        from adloop.ads.gaql import execute_query

        # Minimal probe — one row is enough to confirm OAuth, developer token,
        # and API reachability. We deliberately avoid enumerating customer_client
        # here: on large MCCs (100+ accounts) that call can take multiple seconds
        # and its size/latency is the likely culprit when the MCP host kills the
        # connection shortly after health_check. Call list_accounts explicitly
        # if a count or listing is actually needed.
        mcc_id = current_config().ads.login_customer_id or current_config().ads.customer_id
        execute_query(
            current_config(),
            mcc_id,
            "SELECT customer.id, customer.descriptive_name FROM customer LIMIT 1",
        )
        status["ads"] = "ok"
    except Exception as e:
        parsed = _structured_error("health_check", e)
        status["ads"] = "error"
        status["ads_error"] = parsed["error"]
        if "hint" in parsed:
            status["ads_hint"] = parsed["hint"]
        if "auth_error" in parsed:
            status["ads_auth_error"] = parsed["auth_error"]
        if "details" in parsed:
            status["ads_error_details"] = parsed["details"]

    reddit_cfg = current_config().reddit
    if _reddit_configured(current_config()):
        try:
            from adloop.reddit.client import data_of, reddit_get

            me = data_of(reddit_get(current_config(), "me"))
            status["reddit"] = "ok"
            status["reddit_username"] = me.get("reddit_username")
            status["reddit_ad_account_id"] = reddit_cfg.ad_account_id or None
        except Exception as e:
            parsed = _structured_error("health_check", e)
            status["reddit"] = "error"
            status["reddit_error"] = parsed["error"]
            if "hint" in parsed:
                status["reddit_hint"] = parsed["hint"]
            if "auth_error" in parsed:
                status["reddit_auth_error"] = parsed["auth_error"]
    else:
        status["reddit"] = "not_configured"

    ms_cfg = current_config().microsoft_ads
    if _microsoft_ads_configured():
        from adloop.runtime import deployment_mode

        try:
            from adloop.microsoft_ads.read import account_meta as ms_account_meta

            if ms_cfg.ad_account_id:
                meta = ms_account_meta(current_config(), "", fresh=True)
                status["microsoft_ads"] = "ok"
                status["microsoft_ads_account"] = meta["ad_account_id"]
                status["microsoft_ads_account_name"] = meta["name"]
                status["microsoft_ads_account_status"] = meta["status"]
            else:
                from adloop.microsoft_ads.client import ms_request

                ms_request(current_config(), "customer", "User/Query", {"UserId": None})
                status["microsoft_ads"] = "ok"
                status["microsoft_ads_note"] = (
                    "Signed in; pick the ad account in the dashboard (see list_microsoft_ads_accounts)."
                    if deployment_mode() == "server"
                    else "Signed in; set microsoft_ads.ad_account_id (see list_microsoft_ads_accounts)."
                )
        except Exception as e:
            parsed = _structured_error("health_check", e)
            status["microsoft_ads"] = "error"
            status["microsoft_ads_error"] = parsed["error"]
            if "hint" in parsed:
                status["microsoft_ads_hint"] = parsed["hint"]
            if "auth_error" in parsed:
                status["microsoft_ads_auth_error"] = parsed["auth_error"]
    elif "list_microsoft_ads_accounts" in _offered_tool_names():
        # Only where its tools are offered: a hosted runtime that does not
        # offer Microsoft Advertising shouldn't send the user to set it up,
        # and a local server that hid it says so under hidden_toolsets.
        status["microsoft_ads"] = "not_configured"

    li_cfg = current_config().linkedin_ads
    if _linkedin_ads_configured():
        from adloop.runtime import deployment_mode

        try:
            if li_cfg.ad_account_id:
                from adloop.linkedin_ads.read import account_meta as li_account_meta

                meta = li_account_meta(current_config(), "")
                status["linkedin_ads"] = "ok"
                status["linkedin_ads_account"] = meta["ad_account_id"]
                status["linkedin_ads_account_name"] = meta["name"]
                status["linkedin_ads_account_status"] = meta["status"]
            else:
                from adloop.linkedin_ads.client import li_get

                li_get(current_config(), "adAccountUsers", {"q": "authenticatedUser", "count": 1})
                status["linkedin_ads"] = "ok"
                status["linkedin_ads_note"] = (
                    "Signed in; pick the ad account in the dashboard (see list_linkedin_ad_accounts)."
                    if deployment_mode() == "server"
                    else "Signed in; set linkedin_ads.ad_account_id (see list_linkedin_ad_accounts)."
                )
        except Exception as e:
            parsed = _structured_error("health_check", e)
            status["linkedin_ads"] = "error"
            status["linkedin_ads_error"] = parsed["error"]
            if "hint" in parsed:
                status["linkedin_ads_hint"] = parsed["hint"]
            if "auth_error" in parsed:
                status["linkedin_ads_auth_error"] = parsed["auth_error"]
    elif "list_linkedin_ad_accounts" in _offered_tool_names():
        status["linkedin_ads"] = "not_configured"

    if _meta_ads_configured():
        from adloop.runtime import deployment_mode

        try:
            from adloop.meta_ads.read import health as meta_health

            status["meta_ads"] = "ok"
            status.update(meta_health(current_config()))
            if not status.get("meta_ads_account"):
                status["meta_ads_note"] = (
                    "Connected; pick the ad account in the dashboard (see list_meta_ad_accounts)."
                    if deployment_mode() == "server"
                    else "Token works; set meta_ads.ad_account_id (see list_meta_ad_accounts)."
                )
        except Exception as e:
            parsed = _structured_error("health_check", e)
            status["meta_ads"] = "error"
            status["meta_ads_error"] = parsed["error"]
            if "hint" in parsed:
                status["meta_ads_hint"] = parsed["hint"]
            if "auth_error" in parsed:
                status["meta_ads_auth_error"] = parsed["auth_error"]
    elif "list_meta_ad_accounts" in _offered_tool_names():
        status["meta_ads"] = "not_configured"

    if status["ga4"] == "error" or status["ads"] == "error":
        if status.get("ads_hint"):
            status["hint"] = status["ads_hint"]
        elif status.get("ga4_hint"):
            status["hint"] = status["ga4_hint"]
    elif status.get("reddit") == "error" and status.get("reddit_hint"):
        status["hint"] = status["reddit_hint"]

    if _HIDDEN_TAGS:
        status["hidden_toolsets"] = {
            toolset: _PLATFORM_SETUP[toolset][1]
            for toolset in sorted(_HIDDEN_TAGS)
        }
        status["hidden_toolsets_note"] = (
            "These platforms are not set up, so their tools are hidden. Set one "
            "up as described, then restart the AdLoop MCP server to get its tools."
        )

    status["adloop_version"] = _adloop_version()
    status["tools_offered"] = _offered_tool_names()
    status["tools_note"] = (
        "These are the tools this AdLoop server offers to you. If one of "
        "them is missing from your own tool list, your app is showing a "
        "cached list from an earlier version: ask the user to refresh the "
        "AdLoop connection (claude.ai: Settings → Connectors → AdLoop; "
        "Perplexity: remove and add the connector again; coding agents: "
        "reconnect the MCP server or start a new session). ChatGPT is "
        "different: its AdLoop plugin offers the tools OpenAI has published, "
        "and OpenAI checks for new ones about once a day, so refreshing does "
        "not help there; say the tool is not available in ChatGPT yet and "
        "works in the other apps."
    )
    return status


def _adloop_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("adloop")
    except PackageNotFoundError:
        return "unknown"


def _offered_tool_names() -> list[str]:
    """The tools the current caller sees in tools/list: enabled by
    ADLOOP_TOOLSETS, then narrowed by the runtime's visibility hook."""
    from adloop.runtime import tool_visibility

    tools = {
        name: tags
        for name, tags in _TOOL_TAGS.items()
        if (_ENABLED_TAGS is None or tags & _ENABLED_TAGS) and not tags & _HIDDEN_TAGS
    }
    hook = tool_visibility()
    names = hook(tools) if hook is not None else tools
    return sorted(names)


# ---------------------------------------------------------------------------
# GA4 Read Tools
# ---------------------------------------------------------------------------


@_tool(title="List Analytics properties", annotations=_READONLY, tags={"ga4"})
@_safe
def get_account_summaries() -> dict:
    """List all GA4 accounts and properties accessible by the authenticated user.

    Serves as the discovery step for which GA4 properties are available.
    Returns account names, property names, and property IDs.
    """
    from adloop.ga4.reports import get_account_summaries as _impl

    return _impl(current_config())


@_tool(title="Analytics report", annotations=_READONLY, tags={"ga4"})
@_safe
def run_ga4_report(
    dimensions: _StrListOpt = None,
    metrics: _StrListOpt = None,
    date_range_start: str = "7daysAgo",
    date_range_end: str = "today",
    property_id: str = "",
    limit: int = 100,
    dimension_filter: _DictListOpt = None,
    metric_filter: _DictListOpt = None,
    order_by: _DictListOpt = None,
    offset: int = 0,
    compare_start: str = "",
    compare_end: str = "",
    date_ranges: _DictListOpt = None,
    currency_code: str = "",
) -> dict:
    """Run a custom GA4 report with optional filters, ordering, paging and a comparison period.

    Returns the property, the date range, the dimension and metric headers,
    one row per dimension combination (values as strings), row_count and
    total_row_count (plus next_offset while more rows remain). At least one
    dimension or metric is required. With compare_start/compare_end the
    comparison period is a second date range: every row then carries a
    dateRange value of "current" or "comparison", and date_ranges maps both
    labels to their dates. Invalid filters or ordering return "Validation
    failed" with details, before anything is sent. insights[] says when GA4
    thresholded or sampled the data, grouped rows into "(other)", or the
    property is close to its API quota, because each makes numbers differ
    from the GA4 interface. Reports over time (a date-type dimension) or
    comparing periods also return the property's annotations in those dates,
    which often explain a jump in the rows.

    Queries the GA4 Data API. Dimensions and metrics:
    https://developers.google.com/analytics/devguides/reporting/data/v1/api-schema

    Args:
        dimensions: GA4 dimension API names, e.g. date, pagePath,
            sessionSource, sessionMedium, country, deviceCategory, eventName.
            Custom ones (customEvent:...) and every valid name are listed by
            list_ga4_dimensions_and_metrics.
        metrics: GA4 metric API names, e.g. sessions, totalUsers, newUsers,
            screenPageViews, keyEvents, eventCount, bounceRate.
        date_range_start: Start date: "today", "yesterday", "NdaysAgo" (e.g.
            "7daysAgo", "28daysAgo", "90daysAgo"), or "YYYY-MM-DD".
        date_range_end: End date, same formats as date_range_start.
        property_id: GA4 property as "properties/123456789" (see
            get_account_summaries). If empty, uses the default from config.
        limit: Maximum number of rows returned (positive).
        dimension_filter: Conditions on dimensions, all of which must hold
            (AND). Each is {"field": <dimension>, "op": <match>, "value":
            <string>}; op is EXACT (default), BEGINS_WITH, ENDS_WITH,
            CONTAINS, FULL_REGEXP, PARTIAL_REGEXP, IN_LIST with "values":
            [<strings>], or EMPTY (no value; rows where the dimension is
            empty or "(not set)"). Optional keys: "case_sensitive" (default false) and
            "not": true to exclude matches. Example: [{"field":
            "sessionDefaultChannelGroup", "op": "EXACT", "value": "Paid
            Search"}]. For OR, put a group in the list: {"any_of":
            [<conditions>]} matches when any holds, {"all_of": [...]} when
            all hold; groups take "not" too and nest up to three levels.
            Example: [{"any_of": [{"field": "sessionSource", "value":
            "google"}, {"field": "sessionSource", "value": "bing"}]}].
        metric_filter: Conditions on metrics, applied after aggregation, all
            of which must hold (AND). Each is {"field": <metric>, "op": <op>,
            "value": <number>}; op is EQUAL, LESS_THAN, LESS_THAN_OR_EQUAL,
            GREATER_THAN, GREATER_THAN_OR_EQUAL (or =, <, <=, >, >=), or
            BETWEEN with "value": [from, to]. Optional "not": true. Groups
            work as in dimension_filter.
            Example: [{"field": "sessions", "op": ">", "value": 100}].
        order_by: Sort order as [{"field": <name>, "desc": true|false}]; each
            field must be one of the requested dimensions or metrics.
        offset: Zero-based row offset for paging; pass next_offset from the
            previous result to get the following page.
        compare_start: Start of the comparison period (same formats as
            date_range_start). Set together with compare_end.
        compare_end: End of the comparison period.
        date_ranges: Up to four named periods in one report, replacing
            date_range_start/end (not combinable with compare_start/end):
            [{"start": "2026-10-01", "end": "2026-10-31", "name": "october"},
            {"start": "2025-10-01", "end": "2025-10-31", "name":
            "october_last_year"}]. Rows then carry a dateRange value with the
            name. Names default to range_1, range_2, ...
        currency_code: ISO 4217 code (e.g. "EUR") to report revenue and cost
            metrics in that currency instead of the property's own.
    """
    from adloop.ga4.reports import run_ga4_report as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
        dimensions=dimensions,
        metrics=metrics,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        limit=limit,
        dimension_filter=dimension_filter,
        metric_filter=metric_filter,
        order_by=order_by,
        offset=offset,
        compare_start=compare_start,
        compare_end=compare_end,
        date_ranges=date_ranges,
        currency_code=currency_code,
        include_annotations=True,
    )


@_tool(title="Analytics realtime report", annotations=_READONLY, tags={"ga4"})
@_safe
def run_realtime_report(
    dimensions: _StrListOpt = None,
    metrics: _StrListOpt = None,
    property_id: str = "",
    dimension_filter: _DictListOpt = None,
    metric_filter: _DictListOpt = None,
    order_by: _DictListOpt = None,
    limit: int = 0,
    minute_ranges: _DictListOpt = None,
) -> dict:
    """Run a GA4 realtime report showing current active users and events.

    Useful for checking if tracking is firing correctly after code changes:
    filter on the event that just shipped, or compare the last few minutes
    with the minutes before. Returns the dimension and metric headers and one
    row per dimension combination over the realtime window (the last 30
    minutes unless minute_ranges says otherwise). When a filter matches
    nothing, insights[] lists the usual causes.

    Args:
        dimensions: GA4 realtime dimension API names, e.g. unifiedScreenName,
            eventName, country, deviceCategory, minutesAgo.
        metrics: GA4 realtime metric API names, e.g. activeUsers, eventCount,
            keyEvents. Defaults to ["activeUsers"].
        property_id: GA4 property as "properties/123456789" (see
            get_account_summaries). If empty, uses the default from config.
        dimension_filter: Same format as in run_ga4_report, e.g.
            [{"field": "eventName", "value": "purchase"}].
        metric_filter: Same format as in run_ga4_report.
        order_by: [{"field": <requested dimension or metric>, "desc": true}].
        limit: Maximum rows; 0 uses GA4's default.
        minute_ranges: Up to two windows, e.g. [{"start_minutes_ago": 4,
            "end_minutes_ago": 0, "name": "last_5"}, {"start_minutes_ago": 29,
            "end_minutes_ago": 5, "name": "before"}]. start_minutes_ago is at
            most 29 on standard properties (59 on 360). With two windows rows
            carry a dateRange value with the window's name.
    """
    from adloop.ga4.reports import run_realtime_report as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
        dimensions=dimensions,
        metrics=metrics,
        dimension_filter=dimension_filter,
        metric_filter=metric_filter,
        order_by=order_by,
        limit=limit,
        minute_ranges=minute_ranges,
    )


@_tool(title="Analytics property overview", annotations=_READONLY, tags={"ga4"})
@_safe
def get_ga4_property(property_id: str = "") -> dict:
    """Show a GA4 property's configuration in one call: details, linked Google Ads accounts, data streams and data retention.

    Returns the property's display name, time zone, currency, industry,
    service level (standard or 360), type and create time; every linked
    Google Ads account (customer ID, whether it is a manager account,
    personalized advertising); every data stream with its measurement ID or
    app ID; how many months event and user data are kept; and the number of
    key events. insights[] flags settings that cost data: two-month
    retention, no Google Ads link while key events exist, the configured Ads
    account not being linked, a property in the trash. A part the user may
    not read is listed under unavailable instead of failing the call. Reads
    the GA4 Admin API (properties.get, googleAdsLinks.list, dataStreams.list,
    getDataRetentionSettings, keyEvents.list).

    Args:
        property_id: GA4 property as "properties/123456789" or the bare
            numeric ID (see get_account_summaries). If empty, uses the
            default from config.
    """
    from adloop.ga4.admin import get_ga4_property as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
    )


@_tool(title="List Analytics events", annotations=_READONLY, tags={"ga4"})
@_safe
def get_tracking_events(
    date_range_start: str = "28daysAgo",
    date_range_end: str = "today",
    property_id: str = "",
) -> dict:
    """List all GA4 events and their volume for the given date range.

    Returns every distinct event name with its total event count, sorted by
    count (highest first). Shows what tracking is configured and active.

    Args:
        date_range_start: Start date: "today", "yesterday", "NdaysAgo" (e.g.
            "28daysAgo"), or "YYYY-MM-DD".
        date_range_end: End date, same formats as date_range_start.
        property_id: GA4 property as "properties/123456789" (see
            get_account_summaries). If empty, uses the default from config.
    """
    from adloop.ga4.tracking import get_tracking_events as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
    )


@_tool(title="List Analytics key events", annotations=_READONLY, tags={"ga4"})
@_safe
def list_key_events(property_id: str = "") -> dict:
    """List the key events (conversions) configured on a GA4 property.

    Returns each key event's event name, counting method (ONCE_PER_EVENT or
    ONCE_PER_SESSION), create time, whether GA4 allows deleting it, whether
    it is a custom event, and its resource name, sorted by event name, plus
    the total. Reads the GA4 Admin API (keyEvents.list).

    Args:
        property_id: GA4 property as "properties/123456789" or the bare
            numeric ID (see get_account_summaries). If empty, uses the
            default from config.
    """
    from adloop.ga4.tracking import list_key_events as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
    )


@_tool(title="Analytics dimensions and metrics", annotations=_READONLY, tags={"ga4"})
@_safe
def list_ga4_dimensions_and_metrics(
    search: str = "",
    kind: str = "all",
    custom_only: bool = False,
    include_descriptions: bool | None = None,
    property_id: str = "",
) -> dict:
    """List the dimensions and metrics a GA4 property can report on, including custom ones.

    Returns the exact API names valid in run_ga4_report for this property:
    each with its UI name, category, whether it is a custom definition
    (customEvent:..., customUser:...), and deprecated API names; metrics
    also carry their type and, for calculated metrics, the expression.
    Reads the GA4 Data API metadata (properties.getMetadata), which uses no
    report quota.

    Args:
        search: Case-insensitive text matched against API name, UI name,
            category, description and deprecated API names (e.g. "channel",
            "revenue", or the legacy "conversions", which finds keyEvents).
            Empty returns everything.
        kind: "all" (default), "dimensions" or "metrics".
        custom_only: True returns only the property's custom dimensions and
            metrics.
        include_descriptions: Include each field's description. Defaults to
            true when search is set and false otherwise (the full list is
            long).
        property_id: GA4 property as "properties/123456789" or the bare
            numeric ID. If empty, uses the default from config.
    """
    from adloop.ga4.reports import get_ga4_metadata as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
        search=search,
        kind=kind,
        custom_only=custom_only,
        include_descriptions=include_descriptions,
    )


@_tool(title="Analytics funnel report", annotations=_READONLY, tags={"ga4"})
@_safe
def run_ga4_funnel(
    steps: _StrOrDictListOpt = None,
    date_range_start: str = "28daysAgo",
    date_range_end: str = "today",
    open_funnel: bool = False,
    breakdown: str = "",
    breakdown_limit: int = 5,
    next_action: str = "",
    dimension_filter: _DictListOpt = None,
    property_id: str = "",
) -> dict:
    """Run a GA4 funnel report: how many users go from one step to the next, and where they drop off.

    Steps are event names or pages, in order. Returns per step the users,
    completion rate to the next step, abandonments and abandonment rate,
    plus how many started and finished, the overall completion rate and the
    biggest drop (after which step most users leave). With breakdown, the
    same per value of a dimension (e.g. deviceCategory); with next_action,
    the most common next event or page after each step, i.e. what users do
    instead. Uses the GA4 Data API v1alpha (runFunnelReport), the endpoint
    behind GA4's funnel explorations; data reaches back as far as the
    property's data retention.

    Args:
        steps: 2 to 10 steps. Each is an event name ("add_to_cart") or an
            object: {"event": "purchase", "name": "Bought"}, {"page":
            "/checkout"} (page views whose URL contains the text), optional
            "directly_followed": true (no other event in between) and
            "within_minutes": 30 (must follow the previous step within that
            time).
        date_range_start: "today", "yesterday", "NdaysAgo" or "YYYY-MM-DD".
        date_range_end: Same formats.
        open_funnel: False (default) counts only users who start at step 1;
            true lets users enter at any step.
        breakdown: Dimension to split every step by, e.g. deviceCategory,
            sessionDefaultChannelGroup, country.
        breakdown_limit: How many values of the breakdown dimension (1-15).
        next_action: Dimension for "what came next" after each step, e.g.
            eventName or pagePath.
        dimension_filter: Only count users matching these conditions, same
            format as in run_ga4_report, e.g. [{"field": "deviceCategory",
            "value": "mobile"}].
        property_id: GA4 property as "properties/123456789" or the bare
            numeric ID. If empty, uses the default from config.
    """
    from adloop.ga4.funnels import run_ga4_funnel as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
        steps=steps,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        open_funnel=open_funnel,
        breakdown=breakdown,
        breakdown_limit=breakdown_limit,
        next_action=next_action,
        dimension_filter=dimension_filter,
    )


@_tool(title="Analytics conversion attribution", annotations=_READONLY, tags={"ga4"})
@_safe
def run_ga4_attribution(
    dimensions: _StrListOpt = None,
    metrics: _StrListOpt = None,
    date_range_start: str = "28daysAgo",
    date_range_end: str = "today",
    conversions: _StrListOpt = None,
    attribution_model: str = "DATA_DRIVEN",
    limit: int = 50,
    property_id: str = "",
) -> dict:
    """Show which channels, campaigns or sources get the credit for conversions under GA4's attribution models, or compare data-driven with last click.

    The view of GA4's Advertising workspace: conversions, revenue, ad cost
    and ROAS per channel (or campaign, source, country, device) attributed
    by the model, not by session. attribution_model COMPARE runs data-driven
    and last click side by side and returns each row's share of the credit
    under both and the shift in percentage points, with insights naming the
    channels that gain or lose most. Shares cover every row GA4 has, also
    those beyond limit. Under every model total_row_count says how many rows
    there are, and truncated with truncated_note that some are left out; null
    means not known, not 0. Conversions can be named by key event
    name; empty means all. Uses the GA4 Data API v1alpha (runReport with a
    conversion spec), which Google is still rolling out: a property without
    it gets an explanation and the fallback. Ad cost and ROAS need Google
    Ads linked to the property.

    Args:
        dimensions: Any of campaignName, continent, country,
            defaultChannelGroup (default), deviceCategory, medium, platform,
            primaryChannelGroup, source, sourceMedium, sourcePlatform,
            subcontinent.
        metrics: Any of allConversionsByConversionDate,
            allConversionsByInteractionDate, totalRevenueByConversionDate,
            totalRevenueByInteractionDate, advertiserAdCost,
            advertiserAdClicks, advertiserAdImpressions,
            advertiserAdCostPerClick,
            advertiserAdCostPerAllConversionsByConversionDate,
            advertiserAdCostPerAllConversionsByInteractionDate,
            returnOnAdSpendByConversionDate, returnOnAdSpendByInteractionDate.
            Default: conversions, revenue, ad cost and ROAS by conversion date.
        date_range_start: "today", "yesterday", "NdaysAgo" or "YYYY-MM-DD".
        date_range_end: Same formats.
        conversions: Key event names (e.g. ["purchase"]) or GA4 conversion
            action IDs ("conversionActions/123"); empty for all.
        attribution_model: DATA_DRIVEN (default), LAST_CLICK, or COMPARE.
        limit: Maximum rows returned. COMPARE keeps the rows whose share of
            the credit differs most; under one model GA4 picks the rows, in
            no documented order.
        property_id: GA4 property as "properties/123456789" or the bare
            numeric ID. If empty, uses the default from config.
    """
    from adloop.ga4.attribution import run_ga4_attribution as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
        dimensions=dimensions,
        metrics=metrics,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        conversions=conversions,
        attribution_model=attribution_model,
        limit=limit,
    )


@_tool(title="Analytics setup audit", annotations=_READONLY, tags={"ga4"})
@_safe
def audit_ga4_property(property_id: str = "") -> dict:
    """Audit a GA4 property's setup in one call: the settings that quietly cost data or conversions.

    Checks data retention (two months is GA4's default and cuts
    explorations short), the Google Ads link (and whether the configured
    Ads account is linked), each data stream's activity in the last 7 days,
    key events that never fired in 28 days or no key events at all,
    enhanced measurement per web stream, Google signals (and the
    thresholding they cause), the custom dimension and metric limits, and a
    property in the trash. Returns checks with status warn, info or ok
    (warnings first), a summary count, and the warnings as insights[]; a
    check the user may not read is listed under unavailable. Reads GA4 only
    (Admin API, part v1alpha, and two small Data API reports); for whether
    Google Ads imports the key events, run check_key_event_imports.

    Args:
        property_id: GA4 property as "properties/123456789" or the bare
            numeric ID. If empty, uses the default from config.
    """
    from adloop.ga4.audit import audit_ga4_property as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
    )


@_tool(title="List Analytics annotations", annotations=_READONLY, tags={"ga4"})
@_safe
def list_ga4_annotations(
    date_range_start: str = "",
    date_range_end: str = "",
    property_id: str = "",
) -> dict:
    """List a GA4 property's annotations, the notes GA4 shows on a date or date range in its charts.

    Returns each annotation's ID (resource name), title, description, color,
    and its date or start and end date, newest first; Google's own
    annotations are marked system_generated. With a date range, only the
    annotations that overlap it. The first stop for "what happened on that
    day?" next to get_change_history in Google Ads. Reads the GA4 Admin API
    v1alpha (reportingDataAnnotations.list).

    Args:
        date_range_start: Optional start: "today", "yesterday", "NdaysAgo" or
            "YYYY-MM-DD". Set together with date_range_end.
        date_range_end: Optional end, same formats.
        property_id: GA4 property as "properties/123456789" or the bare
            numeric ID. If empty, uses the default from config.
    """
    from adloop.ga4.annotations import list_ga4_annotations as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
    )


@_tool(title="List Analytics audiences", annotations=_READONLY, tags={"ga4"})
@_safe
def list_ga4_audiences(property_id: str = "") -> dict:
    """List a GA4 property's audiences and check whether they reach Google Ads.

    GA4 shares its audiences with every linked Google Ads account that
    allows personalized advertising; there they are remarketing lists
    (get_audience_lists) that draft_audience_attachment puts on a campaign.
    Returns each audience's resource name, display name, description,
    membership duration and what includes or excludes users: events,
    pages (include_pages / exclude_pages: the URL contains the text) or
    a sequence of steps (audiences built with other conditions in GA4's
    editor carry
    custom_conditions and the raw conditions; "All Users" and "Purchasers",
    which GA4 creates itself, carry predefined), the audience slots used
    against the limit (100, or 400 on a 360 property), and
    google_ads_readiness: checks for the Google Ads link, personalized
    advertising on it, Google signals, consent and list size, each with a
    status (ok, warn or info). insights repeats the warnings. Reads the GA4
    Admin API (audiences.list, googleAdsLinks.list, googleSignalsSettings).

    Args:
        property_id: GA4 property as "properties/123456789" or the bare
            numeric ID. If empty, uses the default from config.
    """
    from adloop.ga4.audiences import list_ga4_audiences as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
    )


@_tool(title="List Analytics custom definitions", annotations=_READONLY, tags={"ga4"})
@_safe
def list_ga4_custom_definitions(property_id: str = "") -> dict:
    """List a GA4 property's custom dimensions and custom metrics, with how many slots are left.

    Returns each custom dimension's resource name, parameter name, display
    name, scope (EVENT, USER or ITEM) and description, and each custom
    metric's resource name, parameter name, display name, measurement unit
    and description, plus usage per kind against the property's limit
    (standard: 50 event, 25 user, 10 item dimensions, 50 metrics; 360:
    125, 100, 25, 125). Use it before draft_ga4_custom_dimension or
    draft_ga4_custom_metric. For the field names to use in reports, see
    list_ga4_dimensions_and_metrics. Reads the GA4 Admin API
    (customDimensions.list, customMetrics.list).

    Args:
        property_id: GA4 property as "properties/123456789" or the bare
            numeric ID. If empty, uses the default from config.
    """
    from adloop.ga4.definitions import list_ga4_custom_definitions as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
    )


# ---------------------------------------------------------------------------
# Google Search Console Read Tools
# ---------------------------------------------------------------------------


@_tool(title="List Search Console properties", annotations=_READONLY, tags={"gsc"})
@_safe
def list_gsc_sites() -> dict:
    """List all Google Search Console properties the authenticated user can access.

    Serves as the discovery step for the site URLs that search analytics
    reports (run_gsc_report) take. Returns the site URL and permission level
    for each property.
    """
    from adloop.gsc.reports import list_gsc_sites as _impl

    return _impl(current_config())


@_tool(title="Search Console report", annotations=_READONLY, tags={"gsc"})
@_safe
def run_gsc_report(
    site_url: str = "",
    dimensions: _StrListOpt = None,
    date_range_start: str = "7daysAgo",
    date_range_end: str = "today",
    limit: int = 100,
    search_type: str = "web",
    dimension_filter_groups: _DictListOpt = None,
    data_state: str = "final",
    aggregation_type: str = "auto",
    start_row: int = 0,
) -> dict:
    """Run a Google Search Console search analytics report.

    Returns clicks, impressions, CTR, and average position broken down by
    the requested dimensions. Useful for diagnosing organic traffic drops,
    finding keyword opportunities, and cross-referencing with GA4 and Ads data.
    One request returns at most 25,000 rows; a full page carries
    next_start_row for the following request. With data_state "all" the
    response metadata names the first date whose data is still incomplete.

    Queries the Search Console API:
    https://developers.google.com/webmaster-tools/v1/searchanalytics/query

    Args:
        site_url: The GSC property URL (e.g. "https://example.com/" or
            "sc-domain:example.com"), as listed by list_gsc_sites. Defaults to
            the configured Search Console site (gsc.site_url).
        dimensions: One or more of "query", "page", "country", "device",
            "date", "searchAppearance" (search result feature, e.g. rich
            results) or "hour" (hourly rows for roughly the last 10 days;
            switches data_state to "hourly_all"). Defaults to ["query"].
        date_range_start: Start date as ISO "YYYY-MM-DD" or a relative value
            like "7daysAgo", "30daysAgo", "today".
        date_range_end: End date, same formats as date_range_start.
        limit: Maximum rows to return (default 100, max 25000 per request;
            higher values are capped at 25000).
        search_type: "web" (default), "image", "video", "news", "discover",
            or "googleNews".
        dimension_filter_groups: Optional list of GSC DimensionFilterGroup
            objects to filter by query, page, country, or device, e.g.
            [{"filters": [{"dimension": "query", "operator": "contains",
            "expression": "analytics"}]}]. searchAppearance is filterable too.
        data_state: "final" (default) returns finalized data only; "all"
            adds fresh data from the last days that can still change;
            "hourly_all" is the state the hour dimension uses.
        aggregation_type: "auto" (default), "byPage" (aggregate by canonical
            URL) or "byProperty" (aggregate by property; not combinable with
            grouping or filtering by page).
        start_row: Zero-based offset of the first row, for paging past the
            25,000-row cap (pass the previous response's next_start_row).
    """
    from adloop.gsc.reports import run_gsc_report as _impl

    return _impl(
        current_config(),
        site_url=site_url,
        dimensions=dimensions,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        limit=limit,
        search_type=search_type,
        dimension_filter_groups=dimension_filter_groups,
        data_state=data_state,
        aggregation_type=aggregation_type,
        start_row=start_row,
    )


@_tool(title="Inspect a URL in Search Console", annotations=_READONLY, tags={"gsc"})
@_safe
def inspect_gsc_url(
    url: str,
    site_url: str = "",
    language_code: str = "",
) -> dict:
    """Inspect one URL's index status in Google Search Console.

    The same data as the URL Inspection tool in Search Console: verdict,
    coverage state ("Submitted and indexed", "Crawled - currently not
    indexed", ...), robots.txt and noindex blocks, the last fetch result and
    crawl time, the canonical Google chose next to the one the page declares,
    the sitemaps and pages that link to it, and rich result issues. Returns
    issue codes and insights. Shows Google's indexed state, not a live test,
    and cannot request indexing. Counts against the property's inspection
    quota (2,000 a day, 600 a minute).

    Queries the URL Inspection API:
    https://developers.google.com/webmaster-tools/v1/urlInspection.index/inspect

    Args:
        url: Full URL of the page, inside the property (e.g.
            "https://example.com/pricing").
        site_url: The GSC property (see list_gsc_sites). Defaults to
            gsc.site_url.
        language_code: Optional IETF language for the issue messages, e.g.
            "en-US" (default) or "de-DE".
            It also translates coverage_state, and alternate pages are only
            recognised in English, so leave it empty unless asked.
    """
    from adloop.gsc.inspection import inspect_gsc_url as _impl

    return _impl(current_config(), url=url, site_url=site_url, language_code=language_code)


@_tool(title="Check indexing of several URLs", annotations=_READONLY, tags={"gsc"})
@_safe
def check_gsc_indexing(
    urls: _StrList,
    site_url: str = "",
    language_code: str = "",
) -> dict:
    """Inspect up to 25 URLs in Search Console and group them by indexing issue.

    Runs the URL Inspection API once per URL and returns, per URL, the
    verdict, coverage state, fetch result, last crawl, canonicals and issue
    codes, plus counts by verdict and coverage state and the URLs grouped by
    issue: not indexed, blocked by robots.txt, noindex, fetch errors, never
    crawled, canonical mismatch, rich result errors. Stops and lists the URLs
    it did not inspect when the property's inspection quota runs out
    (2,000 a day, 600 a minute). Use inspect_gsc_url for the full detail of
    one URL.

    Queries the URL Inspection API:
    https://developers.google.com/webmaster-tools/v1/urlInspection.index/inspect

    Args:
        urls: Full page URLs inside the property, at most 25 (duplicates are
            dropped). Good candidates: top landing pages, pages that lost
            clicks, new pages.
        site_url: The GSC property (see list_gsc_sites). Defaults to
            gsc.site_url.
        language_code: Optional IETF language for the issue messages. It also
            translates coverage_state, and alternate pages are only recognised
            in English, so leave it empty unless asked.
    """
    from adloop.gsc.inspection import check_gsc_indexing as _impl

    return _impl(current_config(), urls=urls, site_url=site_url, language_code=language_code)


@_tool(title="List Search Console sitemaps", annotations=_READONLY, tags={"gsc"})
@_safe
def list_gsc_sitemaps(
    site_url: str = "",
    sitemap_index: str = "",
) -> dict:
    """List the sitemaps submitted for a Search Console property.

    Per sitemap: type, whether it is an index, pending, last submitted and
    last downloaded, error and warning counts, and the URLs submitted per
    content type. Insights flag errors, warnings, sitemaps Google never
    downloaded or has not downloaded for 30 days, and a property without
    sitemaps.

    Queries the Search Console API:
    https://developers.google.com/webmaster-tools/v1/sitemaps/list

    Args:
        site_url: The GSC property (see list_gsc_sites). Defaults to
            gsc.site_url.
        sitemap_index: Optional URL of a sitemap index: lists the sitemaps
            inside it instead.
    """
    from adloop.gsc.sitemaps import list_gsc_sitemaps as _impl

    return _impl(current_config(), site_url=site_url, sitemap_index=sitemap_index)


@_tool(title="Search Console sitemap details", annotations=_READONLY, tags={"gsc"})
@_safe
def get_gsc_sitemap(
    sitemap_url: str,
    site_url: str = "",
) -> dict:
    """Status of one submitted sitemap in Search Console.

    Returns when it was submitted and last downloaded, whether it is pending
    or an index, its error and warning counts and the URLs submitted per
    content type, with insights.

    Queries the Search Console API:
    https://developers.google.com/webmaster-tools/v1/sitemaps/get

    Args:
        sitemap_url: Full URL of the sitemap as submitted (see
            list_gsc_sitemaps).
        site_url: The GSC property (see list_gsc_sites). Defaults to
            gsc.site_url.
    """
    from adloop.gsc.sitemaps import get_gsc_sitemap as _impl

    return _impl(current_config(), sitemap_url=sitemap_url, site_url=site_url)


@_tool(title="Compare Search Console periods", annotations=_READONLY, tags={"gsc"})
@_safe
def compare_gsc_periods(
    site_url: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    compare_start: str = "",
    compare_end: str = "",
    dimensions: _StrListOpt = None,
    dimension_filter_groups: _DictListOpt = None,
    search_type: str = "web",
    limit: int = 25,
    data_state: str = "final",
) -> dict:
    """Compare organic search performance between two periods.

    Returns clicks, impressions, CTR and average position for both periods
    with the change, and per dimension value (query, page, country, device,
    searchAppearance or a combination) the rows that lost and gained the most
    clicks, including rows that are new or gone. On large sites only the top
    rows of each period are fetched; a row outside them is marked
    outside_current_rows or outside_previous_rows instead of lost or new.
    Insights say whether the change comes from impressions (demand,
    indexing), ranking or CTR.

    Queries the Search Console API:
    https://developers.google.com/webmaster-tools/v1/searchanalytics/query

    Args:
        site_url: The GSC property (see list_gsc_sites). Defaults to
            gsc.site_url.
        date_range_start: Start of the current period (YYYY-MM-DD,
            "28daysAgo", ...). Default: 28 days ending date_range_end.
        date_range_end: End of the current period. Default: 3 days ago,
            where Search Console's final data ends.
        compare_start: Start of the comparison period. Leave both compare_*
            empty for the same number of days right before the current
            period. For year over year pass dates 364 days earlier, so the
            weekdays line up. Search Console keeps 16 months of data.
        compare_end: End of the comparison period.
        dimensions: Dimensions to break the change down by. Default
            ["query"]; [] compares totals only. The date and hour
            dimensions are not supported here.
        dimension_filter_groups: Optional GSC DimensionFilterGroup objects,
            as in run_gsc_report; applied to both periods.
        search_type: "web" (default), "image", "video", "news", "discover"
            or "googleNews".
        limit: Rows returned per list (losers, gainers); default 25, max 500.
        data_state: "final" (default) or "all" (adds fresh data that can
            still change).
    """
    from adloop.gsc.analysis import compare_gsc_periods as _impl

    return _impl(
        current_config(),
        site_url=site_url,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        compare_start=compare_start,
        compare_end=compare_end,
        dimensions=dimensions,
        dimension_filter_groups=dimension_filter_groups,
        search_type=search_type,
        limit=limit,
        data_state=data_state,
    )


@_tool(title="Diagnose an organic traffic drop", annotations=_READONLY, tags={"gsc"})
@_safe
def diagnose_gsc_traffic_drop(
    site_url: str = "",
    days: int = 28,
    search_type: str = "web",
    inspect_top: int = 3,
) -> dict:
    """Diagnose a drop in organic clicks from Google Search Console.

    Compares the last `days` of final data with the `days` before: totals,
    the daily clicks with the day the drop starts (largest step down between
    the week before and after, only when clearly larger than normal
    variation), and the pages, queries, devices and countries
    that lost the most clicks. Inspects the top losing pages with URL
    Inspection for indexing causes (noindex, robots.txt, fetch errors,
    canonical changes). Insights separate ranking loss, lower impressions and
    lower CTR, and say whether the loss is concentrated or spread out.

    Queries the Search Console API:
    https://developers.google.com/webmaster-tools/v1/searchanalytics/query

    Args:
        site_url: The GSC property (see list_gsc_sites). Defaults to
            gsc.site_url.
        days: Length of each period, 7-180 (default 28); dating the drop
            needs more than 7. Both periods end 3 days ago, where Search
            Console's final data ends.
        search_type: "web" (default), "image", "video", "news", "discover"
            or "googleNews".
        inspect_top: How many of the top losing pages to inspect (0-10,
            default 3). Each costs one call of the inspection quota.
    """
    from adloop.gsc.analysis import diagnose_gsc_traffic_drop as _impl

    return _impl(
        current_config(),
        site_url=site_url,
        days=days,
        search_type=search_type,
        inspect_top=inspect_top,
    )


# ---------------------------------------------------------------------------
# Google Search Console — writes (opt-in: gsc.write_enabled)
# ---------------------------------------------------------------------------


@_tool(title="Draft submitting or removing a sitemap", annotations=_DESTRUCTIVE, tags={"gsc"})
@_safe
def draft_gsc_sitemap(
    sitemap_url: str,
    site_url: str = "",
    action: str = "submit",
) -> dict:
    """Draft submitting a sitemap to Search Console, or removing one — returns a PREVIEW.

    action "submit" asks Google to read the sitemap (a resubmit asks for a
    re-read); the draft checks that the file is reachable and belongs to the
    property. action "delete" removes a submitted sitemap from Search Console
    and its report; pages stay indexed, and it needs a double confirmation.
    Refused unless gsc.write_enabled is set; the Google account needs Owner
    or Full user permission on the property. Returns the current state of
    the sitemap and a plan_id for confirm_and_apply.

    Args:
        sitemap_url: Full URL of the sitemap file, inside the property (e.g.
            "https://example.com/sitemap.xml").
        site_url: The GSC property (see list_gsc_sites). Defaults to
            gsc.site_url.
        action: "submit" (default) or "delete".
    """
    from adloop.gsc.write import draft_gsc_sitemap as _impl

    return _impl(current_config(), sitemap_url=sitemap_url, site_url=site_url, action=action)


# ---------------------------------------------------------------------------
# Google Ads Read Tools
# ---------------------------------------------------------------------------


@_tool(title="PageSpeed analysis", annotations=_READONLY, tags={"web"})
@_safe
def analyze_page_speed(url: str, strategy: str = "mobile") -> dict:
    """Run PageSpeed Insights for a landing page — Lighthouse + real-user data.

    Returns the performance score (0-100), lab Core Web Vitals (LCP, CLS,
    TBT, FCP), CrUX field data from real Chrome users where available
    (p75 LCP/INP/CLS/FCP/TTFB + FAST/AVERAGE/SLOW ratings), and the top
    improvement opportunities with estimated savings. When the page itself
    has too little traffic for field data, the origin-wide field data is
    returned instead, marked field.scope="origin".

    Typical input is an ad final_url: slow landing pages depress Quality
    Score and waste paid clicks. Takes 10-30s; that is normal for a
    Lighthouse run.

    Args:
        url: Full URL of the page to analyze, e.g. an ad's final_url
            ("https://example.com/landing").
        strategy: "mobile" (default — most paid traffic) or "desktop".
    """
    from adloop.pagespeed import analyze_page_speed as _impl

    return _impl(current_config(), url=url, strategy=strategy)


@_tool(
    title="List Merchant Center accounts",
    annotations=_READONLY,
    tags={"merchant"},
)
@_safe
def list_merchant_accounts() -> dict:
    """List Google Merchant Center accounts the connected user can access.

    Returns each account's numeric ID, name and whether it is a test
    account. Provides the account_id used by get_merchant_feed_health;
    not needed when merchant.account_id is set in the config.
    """
    from adloop.merchant.read import list_merchant_accounts as _impl

    return _impl(current_config())


@_tool(title="Merchant Center feed health", annotations=_READONLY, tags={"merchant"})
@_safe
def get_merchant_feed_health(account_id: str = "") -> dict:
    """Merchant Center feed health — disapproved products + account issues.

    Disapproved feed items silently starve Shopping and Performance Max
    campaigns; this reports approved/pending/disapproved/expiring counts
    per reporting context and country, each context marked paid (Shopping,
    display, video ads, ...) or free (free listings), the top item issues
    by affected products (with documentation links), and account-level
    issues — CRITICAL ones stop offers serving entirely. A product counts
    once per reporting context, so contexts are never added together.
    Product-status data lags reality by ~30 minutes.

    Args:
        account_id: Numeric Merchant Center ID from list_merchant_accounts.
            Defaults to merchant.account_id in the config.
    """
    from adloop.merchant.read import get_merchant_feed_health as _impl

    return _impl(current_config(), account_id=account_id)


@_tool(title="Merchant Center product issues", annotations=_READONLY, tags={"merchant"})
@_safe
def get_merchant_product_issues(
    account_id: str = "",
    status: str = "disapproved",
    issue_code: str = "",
    limit: int = 50,
) -> dict:
    """The products behind the feed-health counts, each with its issues.

    Lists products by status with offer id, title, brand, click potential
    and every item issue: its code, the attribute it concerns, severity per
    reporting context with the affected countries, and whether the
    merchant has to act or Google is still processing. Products with high
    click potential come first, because fixing them recovers the most
    traffic. issues_by_code counts the products per issue. Data lags feed
    changes by about 30 minutes.

    Args:
        account_id: Numeric Merchant Center ID from list_merchant_accounts.
            Defaults to merchant.account_id in the config.
        status: "disapproved" (default, not serving), "limited" (serving
            with restrictions), "pending" (still in review) or "any"
            (every product with at least one issue).
        issue_code: Only products with this issue code (from
            issues_by_code or get_merchant_feed_health).
        limit: Maximum number of products to return (1-200, default 50).
    """
    from adloop.merchant.read import get_merchant_product_issues as _impl

    return _impl(current_config(), account_id=account_id, status=status, issue_code=issue_code, limit=limit)


@_tool(title="List Google Ads accounts", annotations=_READONLY, tags={"ads"})
@_safe
def list_accounts(limit: int = 200) -> dict:
    """List accessible Google Ads accounts.

    Returns account names, IDs, status, and whether each is a manager account.
    When more accounts exist than `limit`, the response has
    'truncated: true'; a much higher limit (e.g. list_accounts(limit=1000))
    returns the full list. Workflows that target a specific account need no
    enumeration at all: get_campaign_performance, run_gaql, etc. take
    customer_id directly.

    Args:
        limit: Maximum number of accounts listed under the manager (MCC)
            account. The default cap of 200 covers the vast majority of agency
            MCCs in one call.
    """
    from adloop.ads.read import list_accounts as _impl

    return _impl(current_config(), limit=limit)


@_tool(title="Campaign performance", annotations=_READONLY, tags={"ads"})
@_safe
def get_campaign_performance(
    customer_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    compact: bool = False,
) -> dict:
    """Get campaign-level performance metrics for a date range.

    Returns campaign name, status, type, impressions, clicks, cost,
    conversions, CPA, ROAS, CTR for each campaign, plus Search impression
    share and the share lost to budget and to ad rank (fractions with
    matching *_pct percentages; null for campaigns that do not serve on
    Search or had no impressions). Insights flag converting campaigns that
    lose a significant share of impressions to budget.

    Args:
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
        date_range_start: Start date as "YYYY-MM-DD". Both dates must be set
            to apply a range; if either is empty, the last 30 days are used.
        date_range_end: End date as "YYYY-MM-DD" (inclusive).
        compact: When true (for audits/overviews on large accounts), returns
            account totals, status/type breakdowns, the top-10 spenders,
            zero-conversion offenders and budget-limited converters instead
            of every row (~90% smaller).
    """
    from adloop.ads.read import get_campaign_performance as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        compact=compact,
    )


@_tool(title="Ad performance", annotations=_READONLY, tags={"ads"})
@_safe
def get_ad_performance(
    customer_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    compact: bool = False,
) -> dict:
    """Get ad-level performance data including headlines, descriptions, and metrics.

    Returns ad type, headlines, descriptions, final URL, impressions,
    clicks, CTR, conversions, cost for each ad, plus its policy approval
    status, review status and policy topic names. Disapproved and
    limited-by-policy ads are listed under policy_issues with their spend.

    Args:
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
        date_range_start: Start date as "YYYY-MM-DD". Both dates must be set
            to apply a range; if either is empty, the last 30 days are used.
        date_range_end: End date as "YYYY-MM-DD" (inclusive).
        compact: When true (for audits/overviews), returns totals, the top-10
            ads with headline/description COUNTS instead of full asset lists,
            plus incomplete-RSA, single-ad ad-group and policy findings with
            approval-status counts (~90% smaller).
    """
    from adloop.ads.read import get_ad_performance as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        compact=compact,
    )


@_tool(title="Keyword performance", annotations=_READONLY, tags={"ads"})
@_safe
def get_keyword_performance(
    customer_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    compact: bool = False,
) -> dict:
    """Get keyword metrics including quality scores and competitive data.

    Returns keyword text, match type, quality score, impressions,
    clicks, CTR, CPC, conversions for each keyword, and the final URL of
    keywords that have a landing page of their own.

    Args:
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
        date_range_start: Start date as "YYYY-MM-DD". Both dates must be set
            to apply a range; if either is empty, the last 30 days are used.
        date_range_end: End date as "YYYY-MM-DD" (inclusive).
        compact: When true (for audits/overviews), returns totals, match-type
            distribution, the top-10 spenders, low-quality-score keywords, and
            zero-conversion spenders instead of every row (~90% smaller).
    """
    from adloop.ads.read import get_keyword_performance as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        compact=compact,
    )


@_tool(title="Search terms report", annotations=_READONLY, tags={"ads"})
@_safe
def get_search_terms(
    customer_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    compact: bool = False,
) -> dict:
    """Get search terms report — what users actually typed before clicking your ads.

    Critical for finding negative keyword opportunities and understanding user
    intent. Returns search term, campaign, ad group, impressions, clicks,
    conversions.

    Args:
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
        date_range_start: Start date as "YYYY-MM-DD". Both dates must be set
            to apply a range; if either is empty, the last 30 days are used.
        date_range_end: End date as "YYYY-MM-DD" (inclusive).
        compact: When true (for audits/overviews), returns totals, the top-10
            terms by clicks, ready-made negative-keyword waste candidates
            (5+ clicks, zero conversions), and top converters (~90% smaller).
    """
    from adloop.ads.read import get_search_terms as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        compact=compact,
    )


@_tool(title="List negative keywords", annotations=_READONLY, tags={"ads"})
@_safe
def get_negative_keywords(
    customer_id: str = "",
    campaign_id: str = "",
) -> dict:
    """List existing negative keywords for a campaign or all campaigns.

    Shows the existing negatives, which reveals duplicates before new
    negative keywords are added. Returns each negative's campaign, keyword
    text, match type, and a resource_id ("campaignId~criterionId") as taken
    by remove_entity, plus the total count.

    Args:
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
        campaign_id: Numeric campaign ID to filter by. If empty, returns
            negatives across all campaigns.
    """
    from adloop.ads.read import get_negative_keywords as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
    )


@_tool(
    title="List shared negative keyword lists",
    annotations=_READONLY,
    tags={"ads"},
)
@_safe
def get_negative_keyword_lists(
    customer_id: str = "",
) -> dict:
    """List all shared negative keyword lists (SharedSets) in the account.

    Returns each list's ID, name, status, and keyword count. Useful before
    propose_negative_keyword_list: a suitable list may already exist and
    just need attaching to a campaign.

    Args:
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
    """
    from adloop.ads.read import get_negative_keyword_lists as _impl

    return _impl(current_config(), customer_id=customer_id or current_config().ads.customer_id)


@_tool(
    title="Keywords in a negative keyword list",
    annotations=_READONLY,
    tags={"ads"},
)
@_safe
def get_negative_keyword_list_keywords(
    shared_set_id: str,
    customer_id: str = "",
) -> dict:
    """List the keywords inside a shared negative keyword list.

    Returns each negative keyword's text, match type, and a resource_id
    ("sharedSetId~criterionId"), with the total keyword count.

    Args:
        shared_set_id: Numeric ID from get_negative_keyword_lists (shared_set.id).
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
    """
    from adloop.ads.read import get_negative_keyword_list_keywords as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        shared_set_id=shared_set_id,
    )


@_tool(
    title="Campaigns using a negative keyword list",
    annotations=_READONLY,
    tags={"ads"},
)
@_safe
def get_negative_keyword_list_campaigns(
    shared_set_id: str = "",
    customer_id: str = "",
) -> dict:
    """List which campaigns a shared negative keyword list is attached to.

    Returns each list-to-campaign attachment with the list and campaign IDs
    and names.

    Args:
        shared_set_id: Numeric ID from get_negative_keyword_lists. When
            omitted, returns all list-to-campaign attachments across the account.
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
    """
    from adloop.ads.read import get_negative_keyword_list_campaigns as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        shared_set_id=shared_set_id,
    )


# ---------------------------------------------------------------------------
# Google Ads — Recommendations, Performance Max & Audience Tools
# ---------------------------------------------------------------------------


@_tool(title="Google Ads recommendations", annotations=_READONLY, tags={"ads"})
@_safe
def get_recommendations(
    customer_id: str = "",
    recommendation_types: _StrListOpt = None,
    campaign_id: str = "",
) -> dict:
    """Retrieve Google's auto-generated recommendations with estimated impact.

    Returns each recommendation's ID, type, associated campaign/ad group,
    current (base) and projected (potential) metrics, and the estimated
    improvement. Includes insights that flag budget-increase recommendations
    (their projected gain comes from spending more) and highlight high-impact
    suggestions. The `recommendation.id` is what draft_dismiss_recommendations
    takes.

    Args:
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
        recommendation_types: Optional filter of Google Ads RecommendationType
            names, e.g. ["KEYWORD", "TARGET_CPA_OPT_IN",
            "MAXIMIZE_CONVERSIONS_OPT_IN", "RESPONSIVE_SEARCH_AD"].
            Empty = all types.
        campaign_id: Optional numeric campaign ID to scope to a single campaign.
    """
    from adloop.ads.read import get_recommendations as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        recommendation_types=recommendation_types,
        campaign_id=campaign_id,
    )


@_tool(title="Draft dismissing recommendations", annotations=_WRITE, tags={"ads"})
@_safe
def draft_dismiss_recommendations(
    recommendation_ids: _StrList,
    customer_id: str = "",
) -> dict:
    """Dismiss Google Ads recommendations — returns a PREVIEW.

    Turns down recommendations you will not take (e.g. "add broad match" on a
    deliberately narrow account) so they stop reappearing in
    get_recommendations. Nothing in the account changes, and Google can show a
    dismissed recommendation again later, so a single confirmation is enough.

    Each ID must be an active recommendation: unknown or already dismissed
    IDs are refused by name. The preview lists each one's type, campaign and
    estimated improvement, so the user sees what they are turning down.

    DismissRecommendation has no validate-only mode: the dry run re-reads the
    account and checks every recommendation is still active instead of
    sending the call to Google. The returned plan_id is applied with
    confirm_and_apply.

    Args:
        recommendation_ids: `recommendation.id` values from
            get_recommendations, or full resource names
            (customers/{customer_id}/recommendations/{id}). Duplicates are
            collapsed.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.recommendations import draft_dismiss_recommendations as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        recommendation_ids=recommendation_ids,
    )


@_tool(title="Auto-apply recommendation subscriptions", annotations=_READONLY, tags={"ads"})
@_safe
def get_recommendation_subscriptions(customer_id: str = "") -> dict:
    """List the recommendation types Google applies automatically (auto-apply).

    A subscription makes Google apply every new recommendation of its type
    without asking, so changes reach the account with no preview. Returns each
    subscription's type, status (ENABLED or PAUSED), create_date_time and
    modify_date_time. A type that is not listed is not auto-applied.
    insights[] names every ENABLED type and flags one modified in the last 30
    days, so a recurring audit can catch auto-apply being switched on.

    Args:
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
    """
    from adloop.ads.recommendation_subscriptions import (
        get_recommendation_subscriptions as _impl,
    )

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
    )


@_tool(title="Draft pausing auto-apply recommendations", annotations=_WRITE, tags={"ads"})
@_safe
def draft_recommendation_subscriptions(
    recommendation_types: _StrList,
    customer_id: str = "",
) -> dict:
    """Pause auto-apply for recommendation types — returns a PREVIEW.

    Pausing is the only change this tool can make: it sets each type's
    subscription to PAUSED, so Google stops applying those recommendations on
    its own. Their recommendations still appear in get_recommendations.
    Re-enabling auto-apply is deliberately not supported; it lets Google change
    the account without a preview, so it stays a decision for the Google Ads
    UI. Pausing reduces automation, so a single confirmation is enough.

    Each type must have an ENABLED subscription (see
    get_recommendation_subscriptions); a type with none, or one already
    paused, is refused by name. The dry run sends the request to Google with
    validate_only. The returned plan_id is applied with confirm_and_apply.

    Args:
        recommendation_types: RecommendationType names with an ENABLED
            subscription, e.g. ["KEYWORD", "USE_BROAD_MATCH_KEYWORD"].
            Duplicates are collapsed.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.recommendation_subscriptions import (
        draft_recommendation_subscriptions as _impl,
    )

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        recommendation_types=recommendation_types,
    )


@_tool(title="Performance Max performance", annotations=_READONLY, tags={"ads"})
@_safe
def get_pmax_performance(
    customer_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
) -> dict:
    """Get Performance Max campaign and asset group performance.

    Returns two result sets. campaigns: PMax campaign metrics broken down by
    ad_network_type (SEARCH, CONTENT, YOUTUBE_SEARCH, YOUTUBE_WATCH, MIXED).
    MIXED is a catch-all that Google uses for most PMax traffic — full channel
    splits are not available via the API. asset_groups: per-asset-group
    metrics including ad_strength (EXCELLENT, GOOD, AVERAGE, POOR).

    Includes insights flagging weak ad strength, zero-conversion asset groups,
    and network type distribution.

    Args:
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
        date_range_start: Start date as "YYYY-MM-DD". Both dates must be set
            to apply a range; if either is empty, the last 30 days are used.
        date_range_end: End date as "YYYY-MM-DD" (inclusive).
    """
    from adloop.ads.pmax import get_pmax_performance as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
    )


@_tool(
    title="Performance Max assets",
    annotations=_READONLY,
    tags={"ads"},
)
@_safe
def get_pmax_assets(
    customer_id: str = "",
    campaign_id: str = "",
) -> dict:
    """List the assets of Performance Max campaigns with type, status and content.

    Returns each asset's field_type (HEADLINE, DESCRIPTION, MARKETING_IMAGE,
    YOUTUBE_VIDEO, etc.), primary_status (ELIGIBLE, NOT_ELIGIBLE, PAUSED,
    PENDING), and content (text or image URL), plus by_status and
    by_field_type summaries.

    Per-asset performance labels (BEST/GOOD/LOW) are not available for
    PMax assets in the Google Ads API. get_detailed_asset_performance reports
    which asset combinations Google selects most — the closest proxy for
    individual asset quality.

    Args:
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
        campaign_id: Optional numeric ID to filter to a single PMax campaign.
    """
    from adloop.ads.pmax import get_asset_performance as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
    )


@_tool(
    title="Performance Max asset combinations",
    annotations=_READONLY,
    tags={"ads"},
)
@_safe
def get_detailed_asset_performance(
    customer_id: str = "",
    campaign_id: str = "",
) -> dict:
    """Get top-performing asset combinations for Performance Max campaigns.

    Shows which headline + description + image combinations Google selects
    most often. Returns each combination with the assets used and their field
    types. This data helps identify which creative elements work well together.

    Args:
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
        campaign_id: Optional numeric ID to filter to a single PMax campaign.
    """
    from adloop.ads.pmax import get_detailed_asset_performance as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
    )


@_tool(title="Audience performance", annotations=_READONLY, tags={"ads"})
@_safe
def get_audience_performance(
    customer_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    campaign_id: str = "",
) -> dict:
    """Get audience segment performance metrics.

    Returns performance by audience type — remarketing lists (USER_LIST),
    in-market segments (USER_INTEREST), affinity, demographics (AGE_RANGE,
    GENDER), etc. Shows display_name, impressions, clicks, cost, conversions,
    CTR, and CPC for each audience.

    Works for campaigns with explicit audience targeting (Search, Display).
    PMax audience targeting is automatic and may not appear in this report.

    Args:
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
        date_range_start: Start date as "YYYY-MM-DD". Both dates must be set
            to apply a range; if either is empty, the last 30 days are used.
        date_range_end: End date as "YYYY-MM-DD" (inclusive).
        campaign_id: Optional numeric ID to filter to a single campaign.
    """
    from adloop.ads.read import get_audience_performance as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        campaign_id=campaign_id,
    )


@_tool(title="Demographic targeting", annotations=_READONLY, tags={"ads"})
@_safe
def get_demographic_targeting(
    ad_group_id: str = "",
    campaign_id: str = "",
    customer_id: str = "",
) -> dict:
    """List demographic targeting criteria (age, gender, parental status, income).

    Takes exactly one of ad_group_id or campaign_id. Returns each
    criterion's value, whether it's negative (excluded) or positive
    (narrowing), status, and a remove_id (composite resource ID) that
    can be passed directly to remove_entity with
    entity_type='ad_group_criterion' or 'campaign_criterion'.

    By default, Google Ads serves ads to ALL demographic segments — a
    criterion only appears here once a segment has been actively excluded
    or narrowed.

    Args:
        ad_group_id: Numeric ad group ID. Mutually exclusive with campaign_id.
        campaign_id: Numeric campaign ID. Mutually exclusive with ad_group_id.
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
    """
    from adloop.ads.read import get_demographic_targeting as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        ad_group_id=ad_group_id,
        campaign_id=campaign_id,
    )


@_tool(title="Change history", annotations=_READONLY, tags={"ads"})
@_safe
def get_change_history(
    customer_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    campaign_id: str = "",
    resource_types: _StrListOpt = None,
    limit: int = 1000,
) -> dict:
    """List recent account changes: who changed what, when, and through which tool.

    Answers "what changed before the drop?". Returns each change newest
    first with its time, the user's email, the client it came through
    (Google Ads UI, API, Google Ads scripts, Editor, automated rules,
    auto-applied recommendations, ...), the changed resource type, the
    operation (CREATE, UPDATE, REMOVE), the changed field paths, and the
    campaign and ad group names. Also returns counts by resource type,
    client, user and day, plus insights on auto-applied recommendations
    and budget or bidding changes. Google Ads keeps change history for 30
    days, so older start dates are moved to the earliest available day.

    Reads the change_event resource:
    https://developers.google.com/google-ads/api/docs/change-event

    Args:
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
        date_range_start: Start date as "YYYY-MM-DD", at most 30 days back.
            Empty starts at the oldest day Google Ads still keeps.
        date_range_end: End date as "YYYY-MM-DD" (inclusive). Empty means today.
        campaign_id: Optional numeric campaign ID; only changes attributed to
            that campaign are returned.
        resource_types: Optional filter of ChangeEventResourceType names,
            e.g. ["CAMPAIGN", "CAMPAIGN_BUDGET", "AD_GROUP_AD",
            "AD_GROUP_CRITERION"]. Empty = all types.
        limit: Maximum number of changes returned, newest first (1 to
            10000; default 1000). The response is marked truncated when
            the limit is reached.
    """
    from adloop.ads.read import get_change_history as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        campaign_id=campaign_id,
        resource_types=resource_types,
        limit=limit,
    )


# ---------------------------------------------------------------------------
# Cross-Reference Tools (GA4 + Ads Combined)
# ---------------------------------------------------------------------------


@_tool(
    title="Campaign conversions against Analytics",
    annotations=_READONLY,
    tags={"tracking", "ads:read"},
)
@_safe
def analyze_campaign_conversions(
    date_range_start: str = "",
    date_range_end: str = "",
    customer_id: str = "",
    property_id: str = "",
    campaign_name: str = "",
) -> dict:
    """Campaign clicks → GA4 conversions mapping — the real cost-per-conversion.

    Combines Google Ads campaign metrics with GA4 session/conversion data to
    reveal click-to-session ratios (GDPR indicator), compare Ads-reported vs
    GA4-reported conversions, and compute cost-per-GA4-conversion.
    Also returns non-paid channel conversion rates for comparison context.
    GA4 conversions are the property's key events (GA4 metric keyEvents).

    Args:
        date_range_start: Start date as "YYYY-MM-DD". Both dates must be set
            to apply a range; if either is empty, the last 30 days are used.
        date_range_end: End date as "YYYY-MM-DD" (inclusive).
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
        property_id: GA4 property as "properties/123456789" (see
            get_account_summaries). If empty, uses the default from config.
        campaign_name: Optional case-insensitive substring; only campaigns
            whose name contains it are included. Empty = all campaigns.
    """
    from adloop.crossref import analyze_campaign_conversions as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        property_id=property_id or current_config().ga4.property_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        campaign_name=campaign_name,
    )


@_tool(title="Landing page analysis", annotations=_READONLY, tags={"tracking", "ads:read"})
@_safe
def landing_page_analysis(
    date_range_start: str = "",
    date_range_end: str = "",
    customer_id: str = "",
    property_id: str = "",
) -> dict:
    """Analyze which landing pages convert and which don't.

    Combines the final URLs of ads, and of keywords that have their own, with
    GA4 landing page data. Returns paid traffic
    sessions, conversion rates, bounce rates, and engagement per landing page,
    and identifies pages that get ad clicks but zero conversions and orphaned
    URLs. A conversion counts for the page the visit started on, wherever on
    the site it happened.

    Args:
        date_range_start: Start date as "YYYY-MM-DD". Both dates must be set
            to apply a range; if either is empty, the last 30 days are used.
        date_range_end: End date as "YYYY-MM-DD" (inclusive).
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
        property_id: GA4 property as "properties/123456789" (see
            get_account_summaries). If empty, uses the default from config.
    """
    from adloop.crossref import landing_page_analysis as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        property_id=property_id or current_config().ga4.property_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
    )


@_tool(title="Attribution check", annotations=_READONLY, tags={"tracking", "ads:read"})
@_safe
def attribution_check(
    date_range_start: str = "",
    date_range_end: str = "",
    customer_id: str = "",
    property_id: str = "",
    conversion_events: _StrListOpt = None,
) -> dict:
    """Compare Ads-reported conversions vs GA4 — find tracking discrepancies.

    Checks whether conversions reported by Google Ads match what GA4 records,
    diagnoses GDPR consent gaps, attribution model differences, and missing
    conversion event configuration. Returns both sides' totals with the
    discrepancy and diagnostic insights. GA4 conversions are the property's
    key events (GA4 metric keyEvents).

    Args:
        date_range_start: Start date as "YYYY-MM-DD". Both dates must be set
            to apply a range; if either is empty, the last 30 days are used.
        date_range_end: End date as "YYYY-MM-DD" (inclusive).
        customer_id: Google Ads customer ID, digits with or without dashes
            (e.g. "123-456-7890"). Defaults to the configured ads.customer_id.
        property_id: GA4 property as "properties/123456789" (see
            get_account_summaries). If empty, uses the default from config.
        conversion_events: Optional list of GA4 event names to specifically
            check (e.g. ["sign_up", "purchase"]). If omitted, compares
            aggregate totals only.
    """
    from adloop.crossref import attribution_check as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        property_id=property_id or current_config().ga4.property_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        conversion_events=conversion_events,
    )


@_tool(title="Set up conversion tracking", annotations=_WRITE, tags={"tracking", "ads:write"})
@_safe
def draft_conversion_tracking_setup(
    events: _StrOrDictListOpt = None,
    primary: bool = True,
    data_retention: str = "",
    ads_personalization: bool = False,
    customer_id: str = "",
    property_id: str = "",
) -> dict:
    """Set up conversion tracking from GA4 into Google Ads in one approved plan, returning a PREVIEW of only the missing steps.

    Use it when the user wants their conversions (sign-ups, purchases,
    leads) tracked and used for bidding, or after audit_ga4_property or
    check_key_event_imports found a gap. It reads both products and plans
    what is missing, in order: link the GA4 property to the Google Ads
    account, mark the events as GA4 key events, turn on auto-tagging, import
    the conversion actions Google Ads created for the key events (they start
    hidden and record nothing), make them primary, and use their goal for
    bidding. Steps already in place are listed under already_done. Google
    Ads creates the conversion action for a newly linked property or new key
    event by itself, not instantly: such events come back as "After this"
    warnings, and running the tool again later imports them. NO_CHANGE when
    everything is set up. The website must send the events; this tool
    cannot add tracking code (see generate_tracking_code). Nothing changes
    until confirm_and_apply applies it: the dry run validates the Google Ads
    steps with validate_only and re-reads the GA4 ones, and every step skips
    itself if already done, so confirming again after a failed step
    continues where it stopped.

    Args:
        events: GA4 event names to track as conversions, e.g. ["sign_up"],
            or objects {"event": "generate_lead", "counting_method":
            "ONCE_PER_SESSION"} (counting applies when the event is not a
            key event yet; default ONCE_PER_EVENT). Empty uses the
            property's key events that fired in the last 28 days.
        primary: True (default) makes the imports primary conversions that
            Smart Bidding optimizes toward; False imports them as secondary
            (reported only).
        data_retention: Optional, e.g. 14: also lengthen GA4 event data
            retention (months). Only lengthens; empty leaves it.
        ads_personalization: Only for a new link. False (default) keeps
            personalized advertising off, so GA4 shares no audiences or
            remarketing data with Google Ads.
        customer_id: Google Ads customer ID, digits with or without dashes.
            Defaults to the configured ads.customer_id.
        property_id: GA4 property as "properties/123456789" or the bare
            numeric ID. If empty, uses the default from config.
    """
    from adloop.conversion_setup import draft_conversion_tracking_setup as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        property_id=property_id or current_config().ga4.property_id,
        events=events,
        primary=primary,
        data_retention=data_retention,
        ads_personalization=ads_personalization,
    )


@_tool(title="Key event import check", annotations=_READONLY, tags={"tracking", "ads:read"})
@_safe
def check_key_event_imports(
    date_range_start: str = "",
    date_range_end: str = "",
    customer_id: str = "",
    property_id: str = "",
) -> dict:
    """Check that every GA4 key event reaches Google Ads: imported, used for bidding, and actually receiving conversions.

    Matches the property's key events with the Google Ads conversion actions
    that import them (by GA4 property and event name), and compares GA4's
    key events from Google Ads traffic (google / cpc) with the conversions
    Google Ads recorded for each import. insights[] names key events no
    conversion action imports, imports that are only secondary (reported,
    not bid on), imports that stay at zero while GA4 counts Google Ads
    conversions (a broken link or auto-tagging), and imports of events that
    are no longer key events. Imports from other GA4 properties are listed
    separately.

    Args:
        date_range_start: Start date as "YYYY-MM-DD". Both dates must be set
            to apply a range; if either is empty, the last 30 days are used.
        date_range_end: End date as "YYYY-MM-DD" (inclusive).
        customer_id: Google Ads customer ID, digits with or without dashes.
            Defaults to the configured ads.customer_id.
        property_id: GA4 property as "properties/123456789" or the bare
            numeric ID. If empty, uses the default from config.
    """
    from adloop.crossref import check_key_event_imports as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        property_id=property_id or current_config().ga4.property_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
    )


@_tool(title="Tracking coverage audit", annotations=_READONLY, tags={"gtm"})
@_safe
def audit_event_coverage(
    expected_events: list[str],
    gtm_account_id: str = "",
    gtm_container_id: str = "",
    property_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
) -> dict:
    """Three-way audit: codebase events ↔ GTM tags ↔ GA4 actual fires.

    Fetches the LIVE GTM container, joins it against GA4 event counts for the
    date range, and returns a per-event matrix with one of these statuses:
      ok                          — tag active and event firing
      ok_auto_collected           — GA4 Enhanced Measurement event, no tag needed
      no_tag_no_fire              — codebase event, no GTM tag, never fires
      tag_paused                  — GTM tag exists but is paused
      tag_active_but_not_firing   — tag is active but no GA4 hits
      gtm_only_firing             — GA4 event from a tag, not in codebase
      gtm_paused_but_firing       — only paused tag(s), not in codebase, yet
                                    GA4 still fires (event comes from elsewhere)
      gtm_only_not_firing         — tag exists, not in codebase, no fires
      ga4_only                    — fires in GA4, no tag, no codebase ref
      ga4_fires_no_tag            — codebase event firing without a GTM tag
      auto_event_only             — Enhanced Measurement event with no codebase ref

    The result also lists dynamic-event tags ({{Event}} variables) and Custom
    HTML tags that the audit cannot interpret automatically.

    Args:
        expected_events: Distinct event names found in the codebase's
            gtag('event', ...) and dataLayer.push({event: ...}) calls.
        gtm_account_id: Numeric GTM account ID (Tag Manager UI → Admin →
            Container Settings, or list_gtm_accounts). Empty uses
            gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (not the GTM-XXXXXXX public
            ID; see list_gtm_containers). Empty uses gtm.container_id from the
            config.
        property_id: GA4 property as "properties/123456789". Empty uses the
            default from config.
        date_range_start: Start date "YYYY-MM-DD". Empty (or an empty
            date_range_end) means the last 30 days.
        date_range_end: End date "YYYY-MM-DD". Empty (or an empty
            date_range_start) means the last 30 days.
    """
    from adloop.crossref import audit_event_coverage as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(
        gtm_account_id, gtm_container_id
    )

    return _impl(
        current_config(),
        expected_events=expected_events,
        gtm_account_id=gtm_account_id,
        gtm_container_id=gtm_container_id,
        property_id=property_id or current_config().ga4.property_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
    )


@_tool(title="List Tag Manager accounts", annotations=_READONLY, tags={"gtm"})
@_safe
def list_gtm_accounts() -> dict:
    """List all GTM accounts the AdLoop service account / OAuth user can read.

    The first-time discovery step: provides the account_id that
    audit_event_coverage takes. Returns each account's ID and name. An empty
    list means the service account hasn't been added to any GTM container
    with at least Read permission.
    """
    from adloop.gtm.read import list_accounts as _impl

    return _impl(current_config())


@_tool(title="List Tag Manager containers", annotations=_READONLY, tags={"gtm"})
@_safe
def list_gtm_containers(gtm_account_id: str = "") -> dict:
    """List all containers under a GTM account.

    Returns container_id (the numeric ID needed by audit_event_coverage),
    public_id (the GTM-XXXXXXX string shown in the UI), name, and usage
    context (web / iOS / Android / amp / server).

    Args:
        gtm_account_id: Numeric GTM account ID from list_gtm_accounts. Empty
            uses gtm.account_id from the config; the tool errors when neither
            is set.
    """
    from adloop.gtm.read import list_containers as _impl

    gtm_account_id = gtm_account_id or current_config().gtm.account_id
    if not gtm_account_id:
        from adloop.runtime import default_setting_hint

        raise ValueError(
            "gtm_account_id is required: call list_gtm_accounts first or "
            + default_setting_hint("gtm.account_id", "Settings → Google & accounts")
            + "."
        )
    return _impl(current_config(), account_id=gtm_account_id)


@_tool(title="List Tag Manager tags", annotations=_READONLY, tags={"gtm"})
@_safe
def list_gtm_tags(
    gtm_account_id: str = "", gtm_container_id: str = "", workspace_id: str = ""
) -> dict:
    """List every tag in the LIVE GTM container, or in one workspace.

    Each tag includes type, status, parsed parameters, the GA4 event name
    (for GA4 event tags), and resolved firing/blocking trigger names.
    Complements audit_event_coverage for inspecting specific tags. With
    workspace_id the list shows that workspace's unpublished state, so a
    just-drafted tag is visible; `source` says which state was read.

    Args:
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers),
            not the GTM-XXXXXXX public ID. Empty uses gtm.container_id from
            the config.
        workspace_id: Workspace to read (see list_gtm_workspaces), which
            includes drafted changes that are not published yet. Empty reads
            the live (published) container version.
    """
    from adloop.gtm.read import list_tags as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(
        gtm_account_id, gtm_container_id
    )

    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        workspace_id=workspace_id,
    )


@_tool(title="Tag Manager tag details", annotations=_READONLY, tags={"gtm"})
@_safe
def get_gtm_tag(
    tag_id: str,
    gtm_account_id: str = "",
    gtm_container_id: str = "",
    workspace_id: str = "",
) -> dict:
    """Get the full RAW configuration for a single GTM tag.

    Includes every parameter, firing/blocking triggers (with their filter
    conditions resolved to text), priority, pause status, sampling, and
    monitoring metadata. Suited to inspecting a tag flagged by
    audit_event_coverage. An unknown tag_id returns an error with the
    available tag IDs. Reads the live container, or a workspace's
    unpublished state when workspace_id is set.

    Args:
        tag_id: Numeric GTM tag ID, as listed by list_gtm_tags.
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
        workspace_id: Workspace to read (see list_gtm_workspaces), which
            includes drafted changes that are not published yet. Empty reads
            the live (published) container version.
    """
    from adloop.gtm.read import get_tag as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(
        gtm_account_id, gtm_container_id
    )

    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        tag_id=tag_id,
        workspace_id=workspace_id,
    )


@_tool(title="List Tag Manager triggers", annotations=_READONLY, tags={"gtm"})
@_safe
def list_gtm_triggers(
    gtm_account_id: str = "", gtm_container_id: str = "", workspace_id: str = ""
) -> dict:
    """List every trigger in the LIVE GTM container, or in one workspace.

    Each trigger has its filter conditions parsed to readable text
    (e.g. "{{Page Path}} matches RegExp ^/service-promotions/"). Helps
    diagnose why a tag fires or doesn't fire on specific pages. With
    workspace_id the list shows that workspace's unpublished state.

    Args:
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
        workspace_id: Workspace to read (see list_gtm_workspaces), which
            includes drafted changes that are not published yet. Empty reads
            the live (published) container version.
    """
    from adloop.gtm.read import list_triggers as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(
        gtm_account_id, gtm_container_id
    )

    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        workspace_id=workspace_id,
    )


@_tool(title="Tag Manager trigger details", annotations=_READONLY, tags={"gtm"})
@_safe
def get_gtm_trigger(
    trigger_id: str,
    gtm_account_id: str = "",
    gtm_container_id: str = "",
    workspace_id: str = "",
) -> dict:
    """Get the full RAW configuration for a single GTM trigger.

    Includes filters, auto-event filters, custom-event filters, validation
    settings, and a list of every tag that uses this trigger. Helps
    diagnose why a tag with a specific trigger ID does or doesn't fire. An
    unknown trigger_id returns an error with the available trigger IDs.
    Reads the live container, or a workspace's unpublished state when
    workspace_id is set.

    Args:
        trigger_id: Numeric GTM trigger ID, as listed by list_gtm_triggers or
            a tag's firing/blocking triggers.
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
        workspace_id: Workspace to read (see list_gtm_workspaces), which
            includes drafted changes that are not published yet. Empty reads
            the live (published) container version.
    """
    from adloop.gtm.read import get_trigger as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(
        gtm_account_id, gtm_container_id
    )

    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        trigger_id=trigger_id,
        workspace_id=workspace_id,
    )


@_tool(title="List Tag Manager variables", annotations=_READONLY, tags={"gtm"})
@_safe
def list_gtm_variables(
    gtm_account_id: str = "", gtm_container_id: str = "", workspace_id: str = ""
) -> dict:
    """List GTM variables — both custom and enabled built-in.

    Without workspace_id both come from the live container version (the
    Default Workspace supplies the built-ins only when the live version lists
    none; built_in_source names where they came from). With workspace_id both
    come from that workspace's unpublished state. Variables matter because
    triggers reference them: if a trigger uses {{Form ID}} but Form ID isn't
    enabled, the trigger never matches.

    Args:
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
        workspace_id: Workspace to read (see list_gtm_workspaces), which
            includes drafted changes that are not published yet. Empty reads
            the live (published) container version.
    """
    from adloop.gtm.read import list_variables as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(
        gtm_account_id, gtm_container_id
    )

    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        workspace_id=workspace_id,
    )


@_tool(title="List Tag Manager workspaces", annotations=_READONLY, tags={"gtm"})
@_safe
def list_gtm_workspaces(gtm_account_id: str = "", gtm_container_id: str = "") -> dict:
    """List workspaces (drafts) under a GTM container.

    Returns each workspace's ID, name and description; the IDs are what
    `get_gtm_workspace_diff` takes. Most containers have a single Default
    Workspace; multiple workspaces appear when the team uses parallel drafts.

    Args:
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
    """
    from adloop.gtm.read import list_workspaces as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(
        gtm_account_id, gtm_container_id
    )

    return _impl(
        current_config(), account_id=gtm_account_id, container_id=gtm_container_id
    )


@_tool(title="Tag Manager workspace changes", annotations=_READONLY, tags={"gtm"})
@_safe
def get_gtm_workspace_diff(
    workspace_id: str, gtm_account_id: str = "", gtm_container_id: str = ""
) -> dict:
    """Show drafted-but-not-published changes in a GTM workspace.

    Returns the list of entities (tags, triggers, variables) added,
    modified, or deleted relative to the live published version, plus
    any merge conflicts. Common cause of "I edited a tag but nothing
    happened" — the workspace was never published. is_clean=true means
    no pending changes and no conflicts.

    Args:
        workspace_id: Numeric GTM workspace ID from list_gtm_workspaces.
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
    """
    from adloop.gtm.read import get_workspace_diff as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(
        gtm_account_id, gtm_container_id
    )

    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        workspace_id=workspace_id,
    )


@_tool(title="Tag Manager version history", annotations=_READONLY, tags={"gtm"})
@_safe
def list_gtm_versions(
    gtm_account_id: str = "", gtm_container_id: str = "", page_size: int = 50
) -> dict:
    """List GTM container version headers (newest first).

    Version headers include version_id, name, archived flag and entity
    counts. The Tag Manager API returns no creation or publish time and no
    author for a version, and does not mark which versions were published;
    get_gtm_version returns a version's notes and get_gtm_version_diff what
    changed between two versions.

    Args:
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
        page_size: Maximum number of version headers returned (newest first).
    """
    from adloop.gtm.read import list_versions as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(
        gtm_account_id, gtm_container_id
    )

    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        page_size=page_size,
    )


@_tool(title="Tag Manager version details", annotations=_READONLY, tags={"gtm"})
@_safe
def get_gtm_version(
    container_version_id: str, gtm_account_id: str = "", gtm_container_id: str = ""
) -> dict:
    """Get metadata + entity counts for a single GTM container version.

    Returns name, description (the version notes), fingerprint, and lists of
    tag/trigger/variable names at that point in time. The API returns no
    timestamps or author for a version.

    Args:
        container_version_id: Numeric container version ID from
            list_gtm_versions.
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
    """
    from adloop.gtm.read import get_version as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(
        gtm_account_id, gtm_container_id
    )

    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        container_version_id=container_version_id,
    )


@_tool(title="Tag Manager version diff", annotations=_READONLY, tags={"gtm"})
@_safe
def get_gtm_version_diff(
    from_version_id: str = "",
    to_version_id: str = "",
    gtm_account_id: str = "",
    gtm_container_id: str = "",
) -> dict:
    """Compare two GTM container versions: what a publish changed.

    Returns added, removed and changed tags, triggers and variables (with
    names, types and the changed fields; parameters and trigger conditions
    are diffed key by key), plus built-in variables enabled or disabled. By
    default compares the live version with the version created before it.
    The Tag Manager API does not mark which versions were published, so that
    default "before" version may never have been live. Makes two or three
    Tag Manager API calls.

    Args:
        from_version_id: Older version ID (see list_gtm_versions). Empty uses
            the newest non-archived version created before to_version_id.
        to_version_id: Newer version ID. Empty uses the live (published)
            version.
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
    """
    from adloop.gtm.read import diff_versions as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(
        gtm_account_id, gtm_container_id
    )

    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        from_version_id=from_version_id,
        to_version_id=to_version_id,
    )


# ---------------------------------------------------------------------------
# Google Tag Manager — writes (opt-in: gtm.write_enabled)
# ---------------------------------------------------------------------------


@_tool(title="Draft a Tag Manager tag", annotations=_WRITE, tags={"gtm"})
@_safe
def draft_gtm_tag(
    name: str = "",
    tag_type: str = "",
    parameters: _DictListOpt = None,
    firing_trigger_ids: _StrListOpt = None,
    blocking_trigger_ids: _StrListOpt = None,
    paused: bool | None = None,
    notes: str | None = None,
    tag_id: str = "",
    workspace_id: str = "",
    gtm_account_id: str = "",
    gtm_container_id: str = "",
) -> dict:
    """Draft creating or updating a Tag Manager tag — returns a PREVIEW.

    Without tag_id this creates a tag in a workspace; with tag_id it updates
    the existing tag. The edit lands in the workspace and changes nothing on
    the site until the workspace is published. Refused unless
    gtm.write_enabled is set, and Custom HTML (html) is refused as well
    unless gtm.allow_custom_html is set. Returns the resolved workspace, the
    tag type, the fields that would change and a plan_id.

    Args:
        name: Tag name, 1-200 characters. Required when creating a tag.
        tag_type: Tag type, required when creating a tag because GTM cannot
            change a tag's type later: googtag, gaawe (GA4 event), awct (Ads
            conversion), awcc, awud, sp (Ads remarketing), gclidw, flc, fls,
            img, html (Custom HTML) or cvt_<id> for a Community Gallery
            template.
        parameters: GTM parameter dicts with at least "type" and "key", for
            example gaawe [{"type": "TEMPLATE", "key": "eventName", "value":
            "form_submit"}] or awct [{"type": "TEMPLATE", "key":
            "conversionId", "value": "123456789"}, {"type": "TEMPLATE",
            "key": "conversionLabel", "value": "AbC-dEf"}]. On update they
            merge by key: passed keys replace, other keys stay.
        firing_trigger_ids: Trigger IDs that fire the tag (see
            list_gtm_triggers). The built-in All Pages trigger is
            "2147479553".
        blocking_trigger_ids: Trigger IDs that must not fire the tag.
        paused: True stores the tag paused instead of deleting it. None keeps
            the current state.
        notes: Free-form note stored on the tag. None keeps the current note.
        tag_id: Existing tag ID to update (see list_gtm_tags). Empty creates
            a new tag.
        workspace_id: Workspace to edit (see list_gtm_workspaces). Empty uses
            the Default Workspace, or the only workspace there is.
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
    """
    from adloop.gtm.write import draft_gtm_tag as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(gtm_account_id, gtm_container_id)
    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        tag_id=tag_id,
        workspace_id=workspace_id,
        name=name,
        tag_type=tag_type,
        parameters=parameters,
        firing_trigger_ids=firing_trigger_ids,
        blocking_trigger_ids=blocking_trigger_ids,
        paused=paused,
        notes=notes,
    )


@_tool(title="Draft a Tag Manager trigger", annotations=_WRITE, tags={"gtm"})
@_safe
def draft_gtm_trigger(
    name: str = "",
    trigger_type: str = "",
    custom_event_name: str = "",
    filters: _DictListOpt = None,
    custom_event_filters: _DictListOpt = None,
    auto_event_filters: _DictListOpt = None,
    parameters: _DictListOpt = None,
    notes: str | None = None,
    trigger_id: str = "",
    workspace_id: str = "",
    gtm_account_id: str = "",
    gtm_container_id: str = "",
) -> dict:
    """Draft creating or updating a Tag Manager trigger — returns a PREVIEW.

    Without trigger_id this creates a trigger in a workspace; with trigger_id
    it updates the existing one. The edit lands in the workspace and changes
    nothing on the site until the workspace is published. Refused unless
    gtm.write_enabled is set. Returns the resolved workspace, the trigger
    fields that would change and a plan_id.

    Args:
        name: Trigger name, 1-200 characters. Required when creating a
            trigger.
        trigger_type: Trigger type, required when creating a trigger and
            rejected on an existing one, because GTM cannot change it later:
            pageview, domReady, windowLoaded, click, linkClick,
            formSubmission, customEvent, elementVisibility, scrollDepth,
            youTubeVideo, historyChange, timer, jsError or triggerGroup.
        custom_event_name: The dataLayer event name. Required for trigger type
            customEvent, rejected for every other type, and rejected on an
            existing trigger, where the event name sits in its custom event
            filter.
        filters: GTM conditions, each a dict with "type" (EQUALS, CONTAINS,
            MATCH_REGEX, ...) and "parameter" (arg0 = variable, arg1 =
            value), for example clicks on tel: links [{"type": "CONTAINS",
            "parameter": [{"type": "TEMPLATE", "key": "arg0", "value":
            "{{Click URL}}"}, {"type": "TEMPLATE", "key": "arg1", "value":
            "tel:"}]}]. On update the list replaces the existing one.
        custom_event_filters: Conditions on custom event parameters, same
            shape as filters. On update the list replaces the existing one.
        auto_event_filters: Conditions on automatic event parameters, same
            shape as filters. On update the list replaces the existing one.
        parameters: GTM parameter dicts with at least "type" and "key". On
            update they merge by key: passed keys replace, other keys stay.
        notes: Free-form note stored on the trigger. None keeps the current
            note.
        trigger_id: Existing trigger ID to update (see list_gtm_triggers).
            Empty creates a new trigger.
        workspace_id: Workspace to edit (see list_gtm_workspaces). Empty uses
            the Default Workspace, or the only workspace there is.
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
    """
    from adloop.gtm.write import draft_gtm_trigger as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(gtm_account_id, gtm_container_id)
    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        trigger_id=trigger_id,
        workspace_id=workspace_id,
        name=name,
        trigger_type=trigger_type,
        custom_event_name=custom_event_name,
        filters=filters,
        custom_event_filters=custom_event_filters,
        auto_event_filters=auto_event_filters,
        parameters=parameters,
        notes=notes,
    )


@_tool(title="Draft a Tag Manager variable", annotations=_WRITE, tags={"gtm"})
@_safe
def draft_gtm_variable(
    name: str = "",
    variable_type: str = "",
    data_layer_key: str = "",
    default_value: str | None = None,
    parameters: _DictListOpt = None,
    notes: str | None = None,
    variable_id: str = "",
    workspace_id: str = "",
    gtm_account_id: str = "",
    gtm_container_id: str = "",
) -> dict:
    """Draft creating or updating a Tag Manager variable: returns a PREVIEW.

    Without variable_id this creates a variable in a workspace; with
    variable_id it updates the existing one. Data Layer Variables, the usual
    source for GA4 ecommerce values, take data_layer_key (e.g.
    "ecommerce.value") instead of raw parameters. Tags and triggers use a
    variable as {{name}}; renaming one they reference is refused, because
    the references would break (the GTM UI renames safely). Custom
    JavaScript variables run code on the site and are refused unless
    gtm.allow_custom_html is set. The edit lands in the workspace and
    changes nothing on the site until the workspace is published. Refused
    unless gtm.write_enabled is set.

    Args:
        name: Variable name, 1-200 characters without curly braces.
            Required when creating a variable.
        variable_type: Required when creating, fixed afterwards: v (Data
            Layer Variable), c (Constant), u (URL), k (1st-party cookie), j
            (JavaScript Variable, reads a global), aev (Auto-Event
            Variable), d (DOM element), f (HTTP referrer), e (Custom event),
            smm (Lookup table), remm (RegEx table), jsm (Custom JavaScript,
            gated) or cvt_<id> for a custom template.
        data_layer_key: For Data Layer Variables: the dataLayer key to read,
            dot notation for nested values, e.g. "ecommerce.transaction_id".
        default_value: For Data Layer Variables: the value when the key is
            missing. None sets no default.
        parameters: GTM parameter dicts with at least "type" and "key" for
            the other types, e.g. a Constant's [{"type": "TEMPLATE", "key":
            "value", "value": "G-ABC123"}]. On update they merge by key.
        notes: Free-form note stored on the variable. None keeps the current
            note.
        variable_id: Existing variable ID to update (see list_gtm_variables).
            Empty creates a new variable.
        workspace_id: Workspace to edit (see list_gtm_workspaces). Empty uses
            the Default Workspace, or the only workspace there is.
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
    """
    from adloop.gtm.write import draft_gtm_variable as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(gtm_account_id, gtm_container_id)
    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        variable_id=variable_id,
        workspace_id=workspace_id,
        name=name,
        variable_type=variable_type,
        data_layer_key=data_layer_key,
        default_value=default_value,
        parameters=parameters,
        notes=notes,
    )


@_tool(title="Draft deleting a Tag Manager tag, trigger or variable", annotations=_DESTRUCTIVE, tags={"gtm"})
@_safe
def draft_delete_gtm_entity(
    entity_type: str,
    entity_id: str,
    workspace_id: str = "",
    gtm_account_id: str = "",
    gtm_container_id: str = "",
) -> dict:
    """Draft deleting a Tag Manager tag, trigger or variable — returns a PREVIEW.

    The entity is removed from a workspace and stays on the site until the
    workspace is published. A trigger that any tag still references, or a
    variable that a tag, trigger or other variable uses as {{name}}, is
    refused up front, with the references named. Refused unless
    gtm.write_enabled is set. Returns the entity that would be deleted, the
    resolved workspace and a plan_id.

    Args:
        entity_type: "tag", "trigger" or "variable".
        entity_id: Numeric ID of the entity (see list_gtm_tags,
            list_gtm_triggers and list_gtm_variables).
        workspace_id: Workspace to edit (see list_gtm_workspaces). Empty uses
            the Default Workspace, or the only workspace there is.
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
    """
    from adloop.gtm.write import draft_delete_gtm_entity as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(gtm_account_id, gtm_container_id)
    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        entity_type=entity_type,
        entity_id=entity_id,
        workspace_id=workspace_id,
    )


@_tool(title="Draft publishing a Tag Manager workspace", annotations=_DESTRUCTIVE, tags={"gtm"})
@_safe
def draft_publish_gtm_workspace(
    version_name: str = "",
    version_notes: str = "",
    workspace_id: str = "",
    gtm_account_id: str = "",
    gtm_container_id: str = "",
) -> dict:
    """Draft publishing a Tag Manager workspace LIVE — returns a PREVIEW.

    Every pending change in the workspace goes live, including changes other
    people made in the GTM UI; the preview lists them all. Apply refuses when
    the workspace changed after the preview, has merge conflicts, or reports
    compiler errors in a quick preview, and it refuses a Custom HTML tag
    being added or changed while gtm.allow_custom_html is off. Refused unless
    gtm.write_enabled is set. Returns the pending changes, the version that
    is live now (for a one-step rollback), the version name that would be
    created and a plan_id. That gate matches the tag type html; a Custom
    JavaScript variable or a custom template tag (cvt_…), which can inject a
    script, is not covered and needs review in the GTM UI.

    Args:
        version_name: Name of the container version created by the publish.
            Empty uses "AdLoop publish <UTC timestamp>".
        version_notes: Notes stored on the created version. Empty leaves them
            out.
        workspace_id: Workspace to publish (see list_gtm_workspaces). Empty
            uses the Default Workspace, or the only workspace there is.
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
    """
    from adloop.gtm.write import draft_publish_gtm_workspace as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(gtm_account_id, gtm_container_id)
    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        workspace_id=workspace_id,
        version_name=version_name,
        version_notes=version_notes,
    )


@_tool(title="Draft rolling back Tag Manager to a version", annotations=_DESTRUCTIVE, tags={"gtm"})
@_safe
def draft_rollback_gtm_version(
    version_id: str,
    gtm_account_id: str = "",
    gtm_container_id: str = "",
) -> dict:
    """Draft republishing an older Tag Manager version LIVE; returns a PREVIEW.

    A rollback publishes an existing container version again. The preview
    diffs the live version against the target, so it lists every tag,
    trigger and variable that changes on the site, and it pins the live
    version: apply refuses when another version went live after the
    preview, or when the target was modified or archived. Workspaces are not
    changed. Refused unless gtm.write_enabled is set, and refused when the
    target adds or changes a Custom HTML tag while gtm.allow_custom_html is
    off. Returns the diff, previous_live_version_id (the version that
    restores today's state), the target version and a plan_id.

    Args:
        version_id: Container version ID to make live again (see
            list_gtm_versions and get_gtm_version_diff).
        gtm_account_id: Numeric GTM account ID (see list_gtm_accounts). Empty
            uses gtm.account_id from the config.
        gtm_container_id: Numeric GTM container ID (see list_gtm_containers).
            Empty uses gtm.container_id from the config.
    """
    from adloop.gtm.write import draft_rollback_gtm_version as _impl

    gtm_account_id, gtm_container_id = _gtm_defaults(gtm_account_id, gtm_container_id)
    return _impl(
        current_config(),
        account_id=gtm_account_id,
        container_id=gtm_container_id,
        version_id=version_id,
    )


@_tool(title="Custom Google Ads query", annotations=_READONLY, tags={"ads"})
@_safe
def run_gaql(
    query: str,
    customer_id: str = "",
    format: str = "table",
) -> dict:
    """Execute an arbitrary GAQL (Google Ads Query Language) query.

    For queries beyond the dedicated report tools. Returns the result rows
    in the requested format with the query echoed back; cost fields stay in
    raw micros (cost_micros / 1,000,000 = account currency). A failing query
    returns an error with a hint. An answer holds at most 10,000 rows;
    `truncated` says when there are more.

    Queries the Google Ads API. GAQL syntax and fields:
    https://developers.google.com/google-ads/api/docs/query/overview

    Args:
        query: The GAQL query, e.g. "SELECT campaign.name, metrics.clicks
            FROM campaign WHERE segments.date DURING LAST_7_DAYS".
        customer_id: Google Ads customer ID, digits with or without dashes
            (123-456-7890). Empty uses the configured default account.
        format: Output format: "table" (default, readable), "json"
            (structured), or "csv" (exportable).
    """
    from adloop.ads.gaql import run_gaql as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        query=query,
        format=format,
    )


@_tool(title="Google Ads query reference", annotations=_READONLY, tags={"ads"})
@_safe
def get_gaql_reference() -> dict:
    """Return a quick reference for GAQL, the Google Ads Query Language.

    The syntax, the common resources and fields, date ranges, the rules
    behind the most frequent query errors and ready-made example queries,
    as markdown in `reference`. It is the text run_gaql queries are written
    from. The server returns it from its own files: no account is read.

    Full language reference of the Google Ads API:
    https://developers.google.com/google-ads/api/docs/query/overview
    """
    from adloop.ads.gaql_reference import gaql_reference as _impl

    return _impl()


@_tool(title="Keyword bids", annotations=_READONLY, tags={"ads"})
@_safe
def get_keyword_bids(ad_group_id: str = "", campaign_id: str = "", customer_id: str = "") -> dict:
    """The keywords of one ad group or campaign with their maximum CPC bids.

    Each keyword carries its keyword_id, its own bid (max_cpc, null when it
    has none), the bid that applies (effective_max_cpc) and where it comes
    from (bid_source: keyword or ad_group), plus the ad group's bid and the
    campaign's bidding strategy. A keyword with a landing page of its own
    also carries final_url. keyword_bids_apply is false when the
    strategy sets bids itself and ignores keyword bids.

    Queries the Google Ads API:
    https://developers.google.com/google-ads/api/docs/start

    Args:
        ad_group_id: Numeric ad group ID. Pass this or campaign_id.
        campaign_id: Numeric campaign ID. Pass this or ad_group_id.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.bids import get_keyword_bids as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        ad_group_id=ad_group_id,
        campaign_id=campaign_id,
    )


@_tool(title="Draft keyword bids", annotations=_WRITE, tags={"ads"})
@_safe
def update_keyword_bids(bids: _DictList, customer_id: str = "") -> dict:
    """Draft new maximum CPC bids for keywords — returns a PREVIEW.

    Keyword bids apply only in campaigns on MANUAL_CPC: automated strategies
    set bids themselves and ignore them, so such a change is refused. A raise
    above safety.max_bid_increase_pct of the bid that applies now (the
    keyword's own or its ad group's) is refused. The preview shows current
    and new bid per keyword and returns a plan_id; nothing changes until
    confirm_and_apply applies it, which refuses if a bid changed meanwhile.

    Changes bids through the Google Ads API:
    https://developers.google.com/google-ads/api/docs/start

    Args:
        bids: [{"keyword_id", "max_cpc"}]. keyword_id is
            "<ad group id>~<keyword id>" as get_keyword_bids returns it.
            max_cpc is an amount in the account's currency (not micros); 0 or
            null removes the keyword's own bid so the ad group's applies.
            Up to 100 keywords.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.bids import update_keyword_bids as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        bids=bids,
    )


@_tool(title="Draft landing pages for keywords", annotations=_WRITE, tags={"ads"})
@_safe
def update_keyword_urls(urls: _DictList, customer_id: str = "") -> dict:
    """Draft the landing page of existing keywords — returns a PREVIEW.

    A keyword with a final_url of its own sends its clicks there instead of
    to the ad's page; sitelinks keep their own. The pages are checked like an
    ad's and an unreachable one is refused. The preview shows the current and
    the new page per keyword and returns a plan_id; nothing changes until
    confirm_and_apply applies it, which refuses if a page changed meanwhile.
    A separate address for phones on the keyword is removed with the change,
    so phones go to the same page. For new keywords pass final_url in
    draft_keywords.

    Changes keywords through the Google Ads API:
    https://developers.google.com/google-ads/api/docs/start

    Args:
        urls: [{"keyword_id", "final_url"}]. keyword_id is
            "<ad group id>~<keyword id>" as get_keyword_bids returns it.
            final_url "" removes the keyword's own page, so the ad's applies.
            Up to 100 keywords.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.keyword_urls import update_keyword_urls as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        urls=urls,
    )


@_tool(title="Draft a policy exception request", annotations=_WRITE, tags={"ads"})
@_safe
def draft_policy_exception(plan_id: str) -> dict:
    """Draft an exception request for a change Google refused — returns a PREVIEW.

    For new keywords (draft_keywords) and responsive search ads that a test
    run or apply answered with policy_findings. The new plan is the same
    change plus a request to review exactly those findings; it needs a double
    confirmation. Google saves the ad or keyword but does not show it unless
    a review, or a Google certificate where one is required, allows it.

    Only on the user's explicit wish, after showing them the policy and the
    words Google named and offering to change the text. Never for text that
    does break the policy. Refused when Google marks a keyword finding as not
    open to an exception, or when Google has not refused the plan.

    Uses the policy exemption of the Google Ads API:
    https://developers.google.com/google-ads/api/docs/policy-exemption/overview

    Args:
        plan_id: The plan Google refused.
    """
    from adloop.ads.policy import draft_policy_exception as _impl

    return _impl(current_config(), plan_id=plan_id)


@_tool(title="Bid adjustments", annotations=_READONLY, tags={"ads"})
@_safe
def get_bid_adjustments(campaign_id: str = "", customer_id: str = "", ad_group_id: str = "") -> dict:
    """A campaign's bid adjustments for devices, locations and ad schedule windows, or an ad group's for devices and demographics.

    With ad_group_id: the ad group's device adjustments (they replace the
    campaign's for that device) and its age, gender, parental status and
    income adjustments, with how each dimension is targeted today.

    Each entry carries adjustment_pct (20 is +20%, -30 is -30%, 0 is no
    adjustment, -100 on a device means no ads there). `radius_targets` lists
    the areas around an address; their adjustments are changed in Google Ads. adjustments_used says
    what Google does with each kind under the campaign's bidding strategy:
    manual bidding and Maximize clicks use all of them, Smart Bidding uses
    only a device adjustment of -100%, and a target CPA treats device
    adjustments as changes of the target.

    Queries the Google Ads API. Google's rules for bid adjustments:
    https://support.google.com/google-ads/answer/2732132

    Args:
        campaign_id: Numeric campaign ID (or pass ad_group_id).
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
        ad_group_id: Numeric ad group ID, for its device and demographic adjustments.
    """
    if bool(str(campaign_id or "").strip()) == bool(str(ad_group_id or "").strip()):
        return {"error": "Pass exactly one of campaign_id or ad_group_id."}
    customer = customer_id or current_config().ads.customer_id
    if ad_group_id:
        from adloop.ads.ad_group_bids import get_ad_group_bid_adjustments

        return get_ad_group_bid_adjustments(current_config(), customer_id=customer, ad_group_id=ad_group_id)
    from adloop.ads.bids import get_bid_adjustments as _impl

    return _impl(current_config(), customer_id=customer, campaign_id=campaign_id)


@_tool(title="Draft bid adjustments", annotations=_WRITE, tags={"ads"})
@_safe
def draft_bid_adjustments(
    campaign_id: str = "", adjustments: _DictListOpt = None, customer_id: str = "", ad_group_id: str = "",
) -> dict:
    """Draft bid adjustments for a campaign's devices, locations or ad schedule windows, or an ad group's devices and demographics — returns a PREVIEW.

    With ad_group_id the adjustments are the ad group's: devices (-100 to 900;
    they replace the campaign's for that device) and demographics (age_range,
    gender, parental_status, income_range; -90 to 900). An ad group without
    criteria of a demographic dimension gets every group of it added once, so
    its reach stays the same and only the named groups change their bid; one
    that already targets a few groups only changes those (an adjustment that
    would widen the reach, or touch an excluded group, is refused).

    An adjustment raises or lowers bids for one device, one targeted location
    or one schedule window: device -100 to 900 percent, location and schedule
    -90 to 900. A device at -100 gets no ads at all, which needs a double
    confirmation. An adjustment the campaign's bidding strategy does not use
    is refused, and a raise above safety.max_bid_increase_pct in one step is
    refused. The preview shows current and new adjustment and returns a
    plan_id; nothing changes until confirm_and_apply applies it.

    Changes bid modifiers through the Google Ads API. Google's rules:
    https://support.google.com/google-ads/answer/2732132

    Args:
        campaign_id: Numeric campaign ID.
        adjustments: List of objects, each naming one target and its
            adjustment_pct: {"device": "MOBILE", "adjustment_pct": -20},
            {"geo_target_id": "2276", "adjustment_pct": 15} (a location the
            campaign targets) or {"schedule_id": "...", "adjustment_pct": 20}
            (a window from get_bid_adjustments). 0 removes an adjustment.
            Devices: DESKTOP, MOBILE, TABLET, CONNECTED_TV. With ad_group_id:
            {"device": "MOBILE", ...}, {"age_range": "AGE_RANGE_18_24", ...},
            {"gender": "FEMALE", ...}, {"parental_status": "PARENT", ...},
            {"income_range": "INCOME_RANGE_90_UP", ...}.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
        ad_group_id: Numeric ad group ID (instead of campaign_id).
    """
    if bool(str(campaign_id or "").strip()) == bool(str(ad_group_id or "").strip()):
        return {"error": "Pass exactly one of campaign_id or ad_group_id."}
    customer = customer_id or current_config().ads.customer_id
    if ad_group_id:
        from adloop.ads.ad_group_bids import draft_ad_group_bid_adjustments

        return draft_ad_group_bid_adjustments(current_config(), customer_id=customer, ad_group_id=ad_group_id,
                                              adjustments=adjustments)
    from adloop.ads.bids import draft_bid_adjustments as _impl

    return _impl(current_config(), customer_id=customer, campaign_id=campaign_id, adjustments=adjustments)


@_tool(title="Labels", annotations=_READONLY, tags={"ads"})
@_safe
def get_labels(label_id: str = "", customer_id: str = "") -> dict:
    """The account's labels and how many campaigns, ad groups, ads and keywords each is on.

    Labels group things for filtering and reports; they do not change how
    anything serves. With label_id the result also lists the entities that
    carry that label.

    Queries the Google Ads API:
    https://developers.google.com/google-ads/api/docs/start

    Args:
        label_id: Numeric label ID to list what it is on. Empty lists every
            label with counts only.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.labels import get_labels as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        label_id=label_id,
    )


@_tool(title="Draft a label", annotations=_DESTRUCTIVE, tags={"ads"})
@_safe
def draft_label(
    action: str = "create",
    name: str = "",
    description: str = "",
    color: str = "",
    label_id: str = "",
    customer_id: str = "",
) -> dict:
    """Draft creating, changing or removing a Google Ads label — returns a PREVIEW.

    A label is a name with a colour for grouping campaigns, ad groups, ads
    and keywords. Creating one with a name that exists returns that label.
    Removing a label takes it off everything it is on, cannot be undone and
    needs a double confirmation; the labelled entities are not touched. The
    preview returns a plan_id; nothing changes until confirm_and_apply
    applies it.

    Changes labels through the Google Ads API:
    https://developers.google.com/google-ads/api/docs/start

    Args:
        action: "create" (default), "update" or "remove".
        name: Label name, up to 80 characters. Required for create; for
            update the new name (empty keeps it).
        description: Optional description, up to 200 characters.
        color: Optional background colour as hex, e.g. "#1A73E8".
        label_id: Numeric label ID, for update and remove.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.labels import draft_label as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        action=action,
        name=name,
        description=description,
        color=color,
        label_id=label_id,
    )


@_tool(title="Draft label assignment", annotations=_WRITE, tags={"ads"})
@_safe
def draft_label_assignment(
    label_id: str,
    campaign_ids: _StrListOpt = None,
    ad_group_ids: _StrListOpt = None,
    ad_ids: _StrListOpt = None,
    keyword_ids: _StrListOpt = None,
    remove: bool = False,
    customer_id: str = "",
) -> dict:
    """Draft putting a label on campaigns, ad groups, ads or keywords, or taking it off — returns a PREVIEW.

    Entities that already carry the label (or, when removing, do not) are
    left out and named. All links of one change apply together or not at
    all. Nothing serves differently. The preview returns a plan_id; nothing
    changes until confirm_and_apply applies it.

    Changes label links through the Google Ads API:
    https://developers.google.com/google-ads/api/docs/start

    Args:
        label_id: Numeric label ID (see get_labels).
        campaign_ids: Numeric campaign IDs.
        ad_group_ids: Numeric ad group IDs.
        ad_ids: Ads as "<ad group id>~<ad id>".
        keyword_ids: Keywords as "<ad group id>~<keyword id>", as
            get_keyword_bids returns them.
        remove: False (default) puts the label on; true takes it off.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.labels import draft_label_assignment as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        label_id=label_id,
        campaign_ids=campaign_ids,
        ad_group_ids=ad_group_ids,
        ad_ids=ad_ids,
        keyword_ids=keyword_ids,
        remove=remove,
    )


@_tool(title="Draft a Performance Max campaign", annotations=_WRITE, tags={"ads"})
@_safe
def draft_pmax_campaign(
    campaign_name: str,
    daily_budget: float,
    geo_target_ids: _StrList,
    final_url: str = "",
    headlines: _StrListOpt = None,
    long_headlines: _StrListOpt = None,
    descriptions: _StrListOpt = None,
    business_name: str = "",
    marketing_image_asset_ids: _StrListOpt = None,
    square_image_asset_ids: _StrListOpt = None,
    logo_asset_ids: _StrListOpt = None,
    portrait_image_asset_ids: _StrListOpt = None,
    landscape_logo_asset_ids: _StrListOpt = None,
    youtube_video_ids: _StrListOpt = None,
    language_ids: _StrListOpt = None,
    bidding_strategy: str = "MAXIMIZE_CONVERSIONS",
    target_cpa: float = 0,
    target_roas: float = 0,
    asset_group_name: str = "",
    search_themes: _StrListOpt = None,
    merchant_id: str = "",
    feed_label: str = "",
    final_url_expansion: bool = False,
    text_customization: bool = False,
    start_date: str = "",
    end_date: str = "",
    customer_id: str = "",
) -> dict:
    """Draft a Performance Max campaign with one asset group — returns a PREVIEW.

    Creates budget, campaign (PAUSED), asset group and its assets in one
    request. Performance Max bids for conversions and serves on Search,
    Shopping, YouTube, Display, Discover, Gmail and Maps; it cannot be
    limited to some of them. Images come from the asset library by ID and
    are checked for their aspect ratio. Final URL expansion and text
    customization stay off unless asked for. With a linked Merchant Center
    account the campaign may run on the product feed alone, without assets
    of its own. The budget is checked against safety.max_daily_budget. The
    preview returns a plan_id; nothing changes until confirm_and_apply
    applies it.

    Creates the campaign through the Google Ads API:
    https://developers.google.com/google-ads/api/performance-max/getting-started

    Args:
        campaign_name: Campaign name.
        daily_budget: Daily budget in the account's currency. Performance
            Max cannot use a shared budget.
        geo_target_ids: Numeric geo target constant IDs of the locations to
            target (2276 Germany, 2840 United States).
        final_url: Landing page of the asset group, checked for
            reachability. Required unless the campaign runs on a feed alone.
        headlines: 3 to 15 headlines, up to 30 characters each.
        long_headlines: 1 to 5 long headlines, up to 90 characters each.
        descriptions: 2 to 5 descriptions, up to 90 characters each; one
            must have 60 characters or fewer.
        business_name: Business name shown with the ads, up to 25
            characters.
        marketing_image_asset_ids: 1 to 20 asset IDs of landscape images
            (1.91:1, at least 600x314) from the asset library.
        square_image_asset_ids: 1 to 20 asset IDs of square images (1:1, at
            least 300x300).
        logo_asset_ids: 1 to 5 asset IDs of square logos (1:1, at least
            128x128).
        portrait_image_asset_ids: Optional asset IDs of portrait images
            (4:5, at least 480x600).
        landscape_logo_asset_ids: Optional asset IDs of landscape logos
            (4:1, at least 512x128).
        youtube_video_ids: Optional YouTube video IDs, up to 5.
        language_ids: Numeric language constant IDs (1000 English, 1001
            German). Empty serves to every language.
        bidding_strategy: MAXIMIZE_CONVERSIONS (default) or
            MAXIMIZE_CONVERSION_VALUE. TARGET_CPA and TARGET_ROAS are taken
            as these with a target.
        target_cpa: Optional target cost per conversion in the account's
            currency, for Maximize conversions.
        target_roas: Optional target return on ad spend as a factor (3.5 =
            350%), for Maximize conversion value.
        asset_group_name: Name of the asset group. Empty uses the campaign
            name.
        search_themes: Optional search themes (what customers search for),
            up to 25, as a signal for the asset group.
        merchant_id: Numeric Merchant Center ID, linked to the Google Ads
            account, to advertise its product feed.
        feed_label: Optional feed label to limit the products; needs
            merchant_id.
        final_url_expansion: True lets Google send traffic to other pages
            of the site than final_url. Needs text_customization.
        text_customization: True lets Google write its own headlines and
            descriptions.
        start_date: Optional first day, YYYY-MM-DD.
        end_date: Optional last day, YYYY-MM-DD.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.pmax_create import draft_pmax_campaign as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_name=campaign_name,
        daily_budget=daily_budget,
        bidding_strategy=bidding_strategy,
        target_cpa=target_cpa,
        target_roas=target_roas,
        geo_target_ids=geo_target_ids,
        language_ids=language_ids,
        final_url=final_url,
        asset_group_name=asset_group_name,
        headlines=headlines,
        long_headlines=long_headlines,
        descriptions=descriptions,
        business_name=business_name,
        marketing_image_asset_ids=marketing_image_asset_ids,
        square_image_asset_ids=square_image_asset_ids,
        portrait_image_asset_ids=portrait_image_asset_ids,
        logo_asset_ids=logo_asset_ids,
        landscape_logo_asset_ids=landscape_logo_asset_ids,
        youtube_video_ids=youtube_video_ids,
        search_themes=search_themes,
        merchant_id=merchant_id,
        feed_label=feed_label,
        final_url_expansion=final_url_expansion,
        text_customization=text_customization,
        start_date=start_date,
        end_date=end_date,
    )


@_tool(title="Shared budgets", annotations=_READONLY, tags={"ads"})
@_safe
def get_shared_budgets(customer_id: str = "") -> dict:
    """The account's shared budgets with their daily amount and the campaigns on each.

    A shared budget's amount is what all its campaigns spend together per
    day. A campaign that is not listed under one has a budget of its own.

    Queries the Google Ads API:
    https://developers.google.com/google-ads/api/docs/start

    Args:
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.shared import get_shared_budgets as _impl

    return _impl(current_config(), customer_id=customer_id or current_config().ads.customer_id)


@_tool(title="Draft a shared budget", annotations=_DESTRUCTIVE, tags={"ads"})
@_safe
def draft_shared_budget(
    action: str = "create",
    name: str = "",
    daily_budget: float = 0,
    budget_id: str = "",
    campaign_ids: _StrListOpt = None,
    customer_id: str = "",
) -> dict:
    """Draft creating, changing or removing a shared budget — returns a PREVIEW.

    A shared budget is one daily amount for several campaigns together.
    Creating one can move campaigns onto it in the same change; they leave
    their own budgets. The amount is checked against safety.max_daily_budget.
    Moving running campaigns, changing the amount of a budget in use and
    removing a budget need a double confirmation; a budget that campaigns
    still use cannot be removed. The preview returns a plan_id; nothing
    changes until confirm_and_apply applies it.

    Changes budgets through the Google Ads API:
    https://developers.google.com/google-ads/api/docs/start

    Args:
        action: "create" (default), "update" or "remove".
        name: Budget name. Required for create; for update the new name
            (empty keeps it).
        daily_budget: Daily amount in the account's currency for all
            campaigns on the budget together. Required for create; for
            update 0 keeps the amount.
        budget_id: Numeric budget ID, for update and remove (see
            get_shared_budgets).
        campaign_ids: For create only: numeric IDs of campaigns to move
            onto the new budget.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.shared import draft_shared_budget as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        action=action,
        name=name,
        daily_budget=daily_budget,
        budget_id=budget_id,
        campaign_ids=campaign_ids,
    )


@_tool(title="Draft shared budget assignment", annotations=_WRITE, tags={"ads"})
@_safe
def draft_shared_budget_assignment(
    budget_id: str,
    campaign_ids: _StrList,
    remove: bool = False,
    own_daily_budget: float = 0,
    customer_id: str = "",
) -> dict:
    """Draft moving campaigns onto a shared budget, or back to budgets of their own — returns a PREVIEW.

    Joining: the campaigns leave their current budgets and spend from the
    shared amount together. Leaving (remove=true): each campaign gets a new
    budget of its own with own_daily_budget, created in the same change.
    Either way a running campaign's spending changes, so the preview asks
    for a double confirmation. The apply refuses if a campaign's budget
    changed after the preview. The preview returns a plan_id; nothing
    changes until confirm_and_apply applies it.

    Changes campaign budgets through the Google Ads API:
    https://developers.google.com/google-ads/api/docs/start

    Args:
        budget_id: Numeric ID of the shared budget (see get_shared_budgets).
        campaign_ids: Numeric IDs of the campaigns to move.
        remove: False (default) moves them onto the shared budget; true
            takes them off it.
        own_daily_budget: With remove=true: the daily amount each leaving
            campaign gets as its own budget, in the account's currency.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.shared import draft_shared_budget_assignment as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        budget_id=budget_id,
        campaign_ids=campaign_ids,
        remove=remove,
        own_daily_budget=own_daily_budget,
    )


@_tool(title="Portfolio bid strategies", annotations=_READONLY, tags={"ads"})
@_safe
def get_bid_strategies(customer_id: str = "") -> dict:
    """The account's portfolio bid strategies with type, targets and the campaigns on each.

    A portfolio strategy bids for all its campaigns toward one target. A
    campaign that is not listed under one bids with a strategy of its own.

    Queries the Google Ads API:
    https://developers.google.com/google-ads/api/docs/start

    Args:
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.shared import get_bid_strategies as _impl

    return _impl(current_config(), customer_id=customer_id or current_config().ads.customer_id)


@_tool(title="Draft a portfolio bid strategy", annotations=_DESTRUCTIVE, tags={"ads"})
@_safe
def draft_bid_strategy(
    action: str = "create",
    name: str = "",
    strategy_type: str = "",
    target_cpa: float = 0,
    target_roas: float = 0,
    max_cpc: float = 0,
    strategy_id: str = "",
    campaign_ids: _StrListOpt = None,
    customer_id: str = "",
) -> dict:
    """Draft creating, changing or removing a portfolio bid strategy — returns a PREVIEW.

    A portfolio strategy is one bid strategy for several campaigns:
    Maximize conversions (optionally with a target CPA), Maximize conversion
    value (optionally with a target ROAS) or Maximize clicks (optionally
    with a maximum CPC). Creating one can move campaigns onto it in the same
    change, which starts Google's learning phase for them. A new target on a
    strategy applies to all its campaigns at once. A strategy that campaigns
    still use cannot be removed. The preview returns a plan_id; nothing
    changes until confirm_and_apply applies it.

    Changes bidding strategies through the Google Ads API:
    https://developers.google.com/google-ads/api/docs/start

    Args:
        action: "create" (default), "update" or "remove".
        name: Strategy name. Required for create; for update the new name
            (empty keeps it).
        strategy_type: For create: MAXIMIZE_CONVERSIONS,
            MAXIMIZE_CONVERSION_VALUE or TARGET_SPEND (Maximize clicks).
            TARGET_CPA and TARGET_ROAS are taken as the first two with a
            target. A strategy's type cannot change later.
        target_cpa: Target cost per conversion in the account's currency,
            for Maximize conversions. 0 means none (create) or unchanged
            (update).
        target_roas: Target return on ad spend as a factor (3.5 = 350%), for
            Maximize conversion value. 0 means none or unchanged.
        max_cpc: Maximum CPC limit in the account's currency, for Maximize
            clicks. 0 means none or unchanged.
        strategy_id: Numeric strategy ID, for update and remove (see
            get_bid_strategies).
        campaign_ids: For create only: numeric IDs of campaigns to move
            onto the new strategy.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.shared import draft_bid_strategy as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        action=action,
        name=name,
        strategy_type=strategy_type,
        target_cpa=target_cpa,
        target_roas=target_roas,
        max_cpc=max_cpc,
        strategy_id=strategy_id,
        campaign_ids=campaign_ids,
    )


@_tool(title="Draft bid strategy assignment", annotations=_WRITE, tags={"ads"})
@_safe
def draft_bid_strategy_assignment(strategy_id: str, campaign_ids: _StrList, customer_id: str = "") -> dict:
    """Draft moving campaigns onto a portfolio bid strategy — returns a PREVIEW.

    The campaigns give up their current bidding and Google bids for them
    toward the portfolio's target, after a learning phase. A campaign with
    campaign-level broad match is refused for a strategy that is not Smart
    Bidding. Taking a campaign out of a portfolio is done by giving it a
    strategy of its own with update_campaign. The apply refuses if a
    campaign's bidding changed after the preview. The preview returns a
    plan_id; nothing changes until confirm_and_apply applies it.

    Changes campaign bidding through the Google Ads API:
    https://developers.google.com/google-ads/api/docs/start

    Args:
        strategy_id: Numeric ID of the portfolio strategy (see
            get_bid_strategies).
        campaign_ids: Numeric IDs of the campaigns to move onto it.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.shared import draft_bid_strategy_assignment as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        strategy_id=strategy_id,
        campaign_ids=campaign_ids,
    )


# ---------------------------------------------------------------------------
# Google Ads Write Tools (Safety Layer)
# ---------------------------------------------------------------------------


@_tool(title="Audience lists", annotations=_READONLY, tags={"ads"})
@_safe
def get_audience_lists(customer_id: str = "") -> dict:
    """The account's own audiences: remarketing and customer lists, custom segments, combined segments.

    Each user list comes with its type, membership status (OPEN or CLOSED),
    size for Search and Display, eligibility and membership duration;
    custom and combined segments with their id and description. Insights
    flag lists below the 100 active users Search needs and closed lists. Use the
    ids with draft_audience_attachment; for Google's in-market and affinity
    segments use search_audience_segments.

    Args:
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.audiences import get_audience_lists as _impl

    return _impl(current_config(), customer_id=customer_id or current_config().ads.customer_id)


@_tool(title="Search audience segments", annotations=_READONLY, tags={"ads"})
@_safe
def search_audience_segments(query: str, kind: str = "all", limit: int = 25, customer_id: str = "") -> dict:
    """Find Google's in-market and affinity segments by name, with the segment_id to attach.

    In-market segments are people actively researching a purchase; affinity
    segments are long-term interests. Matching is on the segment name, in
    English, e.g. "running", "insurance", "travel".

    Args:
        query: Part of the segment name to look for (at least 2 characters).
        kind: "in_market", "affinity" or "all" (default).
        limit: Maximum number of segments to return (1-100, default 25).
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.audiences import search_audience_segments as _impl

    return _impl(current_config(), customer_id=customer_id or current_config().ads.customer_id, query=query, kind=kind, limit=limit)


@_tool(title="Audience targeting", annotations=_READONLY, tags={"ads"})
@_safe
def get_audience_targeting(campaign_id: str = "", ad_group_id: str = "", customer_id: str = "") -> dict:
    """Audiences attached to one campaign or ad group, its exclusions, and the audience mode.

    audience_mode is "observation" (audiences only adjust bids and report),
    "targeting" (ads only reach the audiences) or "not set". Every audience
    and exclusion carries a remove_id for remove_entity (entity_type
    "campaign_criterion" or "ad_group_criterion").

    Args:
        campaign_id: Numeric campaign id. Pass this or ad_group_id.
        ad_group_id: Numeric ad group id. Pass this or campaign_id.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.audiences import get_audience_targeting as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        ad_group_id=ad_group_id,
    )


@_tool(title="Draft a custom segment", annotations=_WRITE, tags={"ads"})
@_safe
def draft_custom_segment(
    name: str,
    urls: _StrList = [],  # noqa: B006
    keywords: _StrList = [],  # noqa: B006
    segment_type: str = "AUTO",
    description: str = "",
    customer_id: str = "",
) -> dict:
    """Draft a custom segment from URLs and search terms — returns a PREVIEW.

    A custom segment reaches people who browse sites like the URLs or who
    search for / are interested in the terms (any of them: members are
    OR-ed). Custom segments cannot be attached to Search campaigns; in
    Demand Gen they are used inside an audience (draft_demand_gen_audience). The applied
    result returns custom_audience_id for draft_demand_gen_audience.

    Args:
        name: Segment name, unique in the account.
        urls: Websites the audience browses, e.g. competitor sites.
        keywords: Terms the audience searches for or is interested in (at
            most 10 words and 80 characters each).
        segment_type: AUTO (default; Google decides between interest and
            search intent) or SEARCH (people who searched the terms on Google).
        description: Optional description.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.audience_create import draft_custom_segment as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        name=name,
        urls=urls,
        keywords=keywords,
        segment_type=segment_type,
        description=description,
    )



@_tool(title="Draft a lookalike list", annotations=_WRITE, tags={"ads"})
@_safe
def draft_lookalike_list(
    name: str,
    seed_user_list_ids: _StrList,
    expansion_level: str = "BALANCED",
    country_codes: _StrList = [],  # noqa: B006
    description: str = "",
    customer_id: str = "",
) -> dict:
    """Draft a lookalike segment built from seed user lists — returns a PREVIEW.

    Google finds people similar to the members of the seed lists (from
    get_audience_lists). Lookalikes only work in Demand Gen, cannot be edited
    after creation, and stay ineligible while the seeds together have fewer
    than 100 matched people. The applied result returns user_list_id for
    draft_demand_gen_audience.

    Args:
        name: List name, unique in the account.
        seed_user_list_ids: Numeric ids of the "your data" lists to learn from.
        expansion_level: NARROW (most similar, smallest reach), BALANCED
            (default) or BROAD.
        country_codes: Two-letter country codes where to look for similar
            people, e.g. ["IT"].
        description: Optional description.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.audience_create import draft_lookalike_list as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        name=name,
        seed_user_list_ids=seed_user_list_ids,
        expansion_level=expansion_level,
        country_codes=country_codes,
        description=description,
    )



@_tool(title="Draft a Demand Gen audience", annotations=_WRITE, tags={"ads"})
@_safe
def draft_demand_gen_audience(
    name: str,
    custom_audience_ids: _StrList = [],  # noqa: B006
    user_list_ids: _StrList = [],  # noqa: B006
    ad_group_id: str = "",
    description: str = "",
    customer_id: str = "",
) -> dict:
    """Draft a reusable audience from custom segments and user lists — returns a PREVIEW.

    Combines custom segments (draft_custom_segment) and "your data" lists,
    lookalikes included (get_audience_lists, draft_lookalike_list): a person
    in ANY of them is in the audience. With ad_group_id the audience is also
    attached to that Demand Gen ad group in the same request, which limits
    the ad group to these people. When that ad group is running (campaign and
    ad group enabled), reach shrinks at once, so the plan needs a double
    confirmation. For Search campaigns use draft_audience_attachment instead.

    Args:
        name: Audience name, unique in the account.
        custom_audience_ids: Custom segment ids.
        user_list_ids: User list ids (remarketing, customer and lookalike lists).
        ad_group_id: Optional Demand Gen ad group to attach the audience to.
        description: Optional description.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.audience_create import draft_demand_gen_audience as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        name=name,
        custom_audience_ids=custom_audience_ids,
        user_list_ids=user_list_ids,
        ad_group_id=ad_group_id,
        description=description,
    )



@_tool(title="Draft audience attachment", annotations=_WRITE, tags={"ads"})
@_safe
def draft_audience_attachment(
    campaign_id: str = "",
    ad_group_id: str = "",
    user_list_ids: _StrList = [],  # noqa: B006
    segment_ids: _StrList = [],  # noqa: B006
    custom_audience_ids: _StrList = [],  # noqa: B006
    combined_audience_ids: _StrList = [],  # noqa: B006
    mode: str = "observation",
    exclude: bool = False,
    customer_id: str = "",
) -> dict:
    """Draft attaching audiences to a campaign or ad group as observation, targeting or exclusion: returns a PREVIEW.

    Observation (the default) keeps the reach: the audiences adjust bids and
    show up in reports. Targeting narrows delivery to the audiences and needs
    a double confirmation. Exclusions keep the people out and leave the mode
    alone. The draft refuses combinations Google does not allow (custom
    segments on Search, combined segments outside Search, audiences at both
    campaign and ad group level) and lists that cannot serve; Performance Max
    is refused with a pointer to draft_asset_group_signals. Nothing changes
    until confirm_and_apply applies the plan_id; a dry run has Google
    validate it.

    Args:
        campaign_id: Numeric campaign id. Pass this or ad_group_id.
        ad_group_id: Numeric ad group id. Pass this or campaign_id.
        user_list_ids: Remarketing or customer lists (user_list_id from
            get_audience_lists).
        segment_ids: In-market or affinity segments (segment_id from
            search_audience_segments).
        custom_audience_ids: Custom segments (custom_audience_id from
            get_audience_lists); Display and Video only.
        combined_audience_ids: Combined segments (combined_audience_id from
            get_audience_lists); Search only.
        mode: "observation" (default) or "targeting". Ignored for exclusions.
        exclude: True to exclude the audiences instead of adding them.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.audiences import draft_audience_attachment as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        ad_group_id=ad_group_id,
        user_list_ids=user_list_ids,
        segment_ids=segment_ids,
        custom_audience_ids=custom_audience_ids,
        combined_audience_ids=combined_audience_ids,
        mode=mode,
        exclude=exclude,
    )


@_tool(title="Shopping product performance", annotations=_READONLY, tags={"ads"})
@_safe
def get_shopping_product_performance(
    date_range_start: str = "",
    date_range_end: str = "",
    campaign_id: str = "",
    limit: int = 50,
    customer_id: str = "",
) -> dict:
    """Spend, clicks, conversions, CPA and ROAS per product across Shopping and Performance Max.

    Each product (item id) is summed over the campaigns it ran in. Returns
    the account totals, the top products by spend, and the products that
    spent without a conversion, with insights on what to do with them.

    Args:
        date_range_start: Start date "YYYY-MM-DD". Both dates empty means
            the last 30 days.
        date_range_end: End date "YYYY-MM-DD" (inclusive).
        campaign_id: Optional numeric campaign id to limit the report to.
        limit: Maximum number of products to return (1-200, default 50).
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.shopping import get_shopping_product_performance as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        campaign_id=campaign_id,
        limit=limit,
    )


@_tool(title="Asset group signals", annotations=_READONLY, tags={"ads"})
@_safe
def get_asset_group_signals(asset_group_id: str, customer_id: str = "") -> dict:
    """Search themes and the audience signal of a Performance Max asset group, plus the account's audiences.

    Returns each search theme and audience signal with its signal_id and
    approval status, the enabled audiences of the account that can become
    the group's audience signal (audience_id, name), and insights when a
    group has no themes or no audience signal.

    Args:
        asset_group_id: Numeric asset group id (from get_pmax_performance).
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.pmax import get_asset_group_signals as _impl

    return _impl(current_config(), customer_id=customer_id or current_config().ads.customer_id, asset_group_id=asset_group_id)


@_tool(title="Draft Performance Max signal changes", annotations=_WRITE, tags={"ads"})
@_safe
def draft_asset_group_signals(
    asset_group_id: str,
    add_search_themes: _StrList = [],  # noqa: B006
    audience_id: str = "",
    remove_signal_ids: _StrList = [],  # noqa: B006
    customer_id: str = "",
) -> dict:
    """Draft adding search themes or an audience signal to a Performance Max asset group, or removing signals — PREVIEW.

    Signals are hints that steer Performance Max, not targeting. A group has
    at most one audience signal and up to 50 search themes; replacing the
    audience means removing the current one in the same draft. Themes already
    on the group are skipped. Nothing changes until confirm_and_apply applies
    the plan_id; a dry run has Google validate it.

    Args:
        asset_group_id: Numeric asset group id (from get_pmax_performance).
        add_search_themes: Search themes to add, short phrases people search
            for (at most 80 characters each).
        audience_id: Audience to set as the group's audience signal (from
            get_asset_group_signals available_audiences).
        remove_signal_ids: Signals to remove (signal_id from
            get_asset_group_signals).
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.pmax import draft_asset_group_signals as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        asset_group_id=asset_group_id,
        add_search_themes=add_search_themes,
        audience_id=audience_id,
        remove_signal_ids=remove_signal_ids,
    )


@_tool(title="Draft Performance Max product exclusions", annotations=_WRITE, tags={"ads"})
@_safe
def draft_pmax_product_exclusions(
    asset_group_id: str,
    exclude_values: _StrList,
    dimension: str = "item_id",
    customer_id: str = "",
) -> dict:
    """Draft which products a retail Performance Max asset group excludes — returns a PREVIEW.

    Sets the full list of excluded values on one product dimension (item id,
    brand or a custom label); everything else stays included. Pass the
    complete list each time: values left out are included again, and an
    empty list includes all products. Works on asset groups that advertise
    all products or are already split on that one dimension; more complex
    product filters are refused and stay a job for Google Ads. The filter is
    rebuilt in one atomic request. Nothing changes until confirm_and_apply
    applies the plan_id; a dry run has Google validate it.

    Args:
        asset_group_id: Numeric asset group id of a Performance Max campaign
            with a Merchant Center feed (from get_pmax_performance).
        exclude_values: Every value to exclude, e.g. item ids from the feed,
            brand names or custom label values. [] removes all exclusions.
        dimension: "item_id" (default), "brand", or "custom_label_0" to
            "custom_label_4".
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.pmax import draft_pmax_product_exclusions as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        asset_group_id=asset_group_id,
        dimension=dimension,
        exclude_values=exclude_values,
    )


@_tool(title="Draft a Performance Max asset group", annotations=_WRITE, tags={"ads"})
@_safe
def draft_asset_group(
    campaign_id: str,
    asset_group_name: str,
    final_url: str = "",
    headlines: _StrListOpt = None,
    long_headlines: _StrListOpt = None,
    descriptions: _StrListOpt = None,
    marketing_image_asset_ids: _StrListOpt = None,
    square_image_asset_ids: _StrListOpt = None,
    portrait_image_asset_ids: _StrListOpt = None,
    youtube_video_ids: _StrListOpt = None,
    business_name: str = "",
    logo_asset_ids: _StrListOpt = None,
    landscape_logo_asset_ids: _StrListOpt = None,
    search_themes: _StrListOpt = None,
    product_filter_dimension: str = "",
    product_filter_values: _StrListOpt = None,
    customer_id: str = "",
) -> dict:
    """Draft a further asset group in an existing Performance Max campaign — returns a PREVIEW.

    Creates the asset group PAUSED with its texts, library images, videos,
    search themes and, in a campaign with a Merchant Center feed, its product
    filter, in one request (Google refuses an asset group without its
    minimum assets). Use a second asset group for another product line,
    audience or landing page in the same campaign. A campaign with brand
    guidelines (all newer ones) keeps the business name and logos on the
    campaign: leave them out then; an older campaign without them needs both
    here. In a retail campaign the asset group may have no assets at all
    (Google builds the ads from the feed). Nothing changes until
    confirm_and_apply applies the plan_id; a dry run has Google validate it.

    Args:
        campaign_id: Numeric id of the Performance Max campaign (from
            get_pmax_performance).
        asset_group_name: Name of the new asset group, unique in the campaign.
        final_url: Landing page, checked for reachability. Required unless
            the asset group runs on the feed alone.
        headlines: 3 to 15 headlines, up to 30 characters each.
        long_headlines: 1 to 5 long headlines, up to 90 characters each.
        descriptions: 2 to 5 descriptions, up to 90 characters; one must
            have 60 characters or fewer.
        marketing_image_asset_ids: 1 to 20 landscape images (1.91:1) from
            the asset library (draft_library_image_assets uploads them).
        square_image_asset_ids: 1 to 20 square images (1:1).
        portrait_image_asset_ids: Optional portrait images (4:5).
        youtube_video_ids: Optional YouTube video IDs, up to 5.
        business_name: Only for campaigns without brand guidelines: up to
            25 characters.
        logo_asset_ids: Only for campaigns without brand guidelines: 1 to 5
            square logos.
        landscape_logo_asset_ids: Only for campaigns without brand
            guidelines: optional 4:1 logos.
        search_themes: Optional search themes (up to 50, 80 characters each).
        product_filter_dimension: Retail campaigns only: "item_id", "brand"
            or "custom_label_0" to "custom_label_4" to advertise only some
            products. Empty advertises all products.
        product_filter_values: The values of that dimension whose products
            this asset group advertises, exactly as in the feed.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.pmax_asset_group import draft_asset_group as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        asset_group_name=asset_group_name,
        final_url=final_url,
        headlines=headlines,
        long_headlines=long_headlines,
        descriptions=descriptions,
        business_name=business_name,
        marketing_image_asset_ids=marketing_image_asset_ids,
        square_image_asset_ids=square_image_asset_ids,
        portrait_image_asset_ids=portrait_image_asset_ids,
        logo_asset_ids=logo_asset_ids,
        landscape_logo_asset_ids=landscape_logo_asset_ids,
        youtube_video_ids=youtube_video_ids,
        search_themes=search_themes,
        product_filter_dimension=product_filter_dimension,
        product_filter_values=product_filter_values,
    )


@_tool(title="Shopping product groups", annotations=_READONLY, tags={"ads"})
@_safe
def get_shopping_product_groups(ad_group_id: str = "", campaign_id: str = "", customer_id: str = "") -> dict:
    """The product groups of a Standard Shopping ad group, or of every ad group of a Shopping campaign.

    Each group with its value, max CPC or exclusion, and its last 30 days
    (impressions, clicks, cost, conversions, conversion value), plus the
    "everything else" group. Trees split on one level by item id, brand,
    product type or a custom label are marked editable for
    draft_shopping_product_groups; deeper trees are listed node by node.

    Args:
        ad_group_id: Numeric id of a Shopping product ad group.
        campaign_id: Numeric id of a Standard Shopping campaign, instead of
            ad_group_id.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.shopping_groups import get_shopping_product_groups as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        ad_group_id=ad_group_id,
        campaign_id=campaign_id,
    )


@_tool(title="Draft Shopping product groups", annotations=_WRITE, tags={"ads"})
@_safe
def draft_shopping_product_groups(
    ad_group_id: str,
    dimension: str = "",
    groups: _DictListOpt = None,
    everything_else_bid: float | None = None,
    everything_else_excluded: bool = False,
    customer_id: str = "",
) -> dict:
    """Draft the product groups of a Standard Shopping ad group — returns a PREVIEW.

    Pass the complete split: one dimension, each value with its own max CPC
    or excluded, and what happens to everything else. Values left out go
    back into "everything else". When the dimension stays, only the groups
    that differ change (bids in place, so their history stays); another
    dimension rebuilds the tree in one request. Bid raises are capped by
    max_bid_increase_pct against the bid those products get now; under
    Maximize clicks or Target ROAS Google sets the bids, so only exclusions
    can change there. Performance Max products are filtered per asset group
    instead (draft_pmax_product_exclusions). Nothing changes until
    confirm_and_apply applies the plan_id; a dry run has Google validate it.

    Args:
        ad_group_id: Numeric id of a Shopping product ad group (from
            get_shopping_product_groups).
        dimension: "brand", "item_id", "product_type" (level 1) or
            "custom_label_0" to "custom_label_4". Empty: one group for all
            products.
        groups: Objects {"value": "Acme", "bid": 0.8} or {"value": "Acme",
            "excluded": true}. A group without a bid keeps the bid its
            products get now. Values exactly as in the feed.
        everything_else_bid: Max CPC for every product not listed. Empty
            keeps the current one.
        everything_else_excluded: True advertises only the listed groups.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.shopping_groups import draft_shopping_product_groups as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        ad_group_id=ad_group_id,
        dimension=dimension,
        groups=groups,
        everything_else_bid=everything_else_bid,
        everything_else_excluded=everything_else_excluded,
    )


@_tool(title="Conversion value rules", annotations=_READONLY, tags={"ads"})
@_safe
def get_conversion_value_rules(customer_id: str = "") -> dict:
    """The account's conversion value rules: what makes a conversion worth more or less.

    Returns each rule set (the whole account, or one campaign, which then
    ignores the account's rules) with its rules in the order Google checks
    them (the first match wins), each rule as a sentence ("location Austria:
    value x1.3"), rules that belong to no set and do nothing, and the
    enabled campaigns that bid on conversion value, the only ones whose bids
    the rules change.

    Args:
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.value_rules import get_conversion_value_rules as _impl

    return _impl(current_config(), customer_id=customer_id or current_config().ads.customer_id)


@_tool(title="Draft a conversion value rule", annotations=_WRITE, tags={"ads"})
@_safe
def draft_conversion_value_rule(
    action: str = "create",
    rule_id: str = "",
    scope: str = "",
    campaign_id: str = "",
    devices: _StrListOpt = None,
    location_ids: _StrListOpt = None,
    excluded_location_ids: _StrListOpt = None,
    location_match: str = "ANY",
    audience_ids: _StrListOpt = None,
    multiply_by: float | None = None,
    add_value: float | None = None,
    customer_id: str = "",
) -> dict:
    """Draft a conversion value rule (create, update, pause, enable, remove) — returns a PREVIEW.

    A value rule makes conversions worth more or less when a condition holds
    (a location, a device, an audience): "sales from Austria are worth 1.3x".
    Bids change only in campaigns on target ROAS, Maximize conversion value
    or Performance Max; elsewhere only the reported values change, from now
    on. AdLoop adds the rule to the rule set of its scope (the account, or
    one campaign) or creates that set, in one request; Google allows at most
    two kinds of condition per set and checks rules in order. Account-wide
    rules, factors of 2 or more (or 0.5) and removals need a double
    confirmation. Nothing changes until confirm_and_apply applies the
    plan_id; a dry run has Google validate the whole request.

    Args:
        action: "create" (default), "update" (new value), "pause", "enable"
            or "remove".
        rule_id: For update, pause, enable and remove: the id from
            get_conversion_value_rules.
        scope: "account" for a rule on the whole account (create only).
        campaign_id: Or the one campaign the rule is for (create only).
        devices: Condition: MOBILE, DESKTOP and/or TABLET.
        location_ids: Condition: geo target ids (e.g. 2040 Austria).
        excluded_location_ids: Condition: everywhere except these geo ids.
        location_match: "ANY" (people in or interested in the places,
            default) or "LOCATION_OF_PRESENCE" (people in them).
        audience_ids: Condition: user list ids (get_audience_lists).
        multiply_by: Value factor, 0.5 to 10 (1.3 = 30% more).
        add_value: Amount added to each conversion's value, in the account
            currency.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.value_rules import draft_conversion_value_rule as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        action=action,
        rule_id=rule_id,
        scope=scope,
        campaign_id=campaign_id,
        devices=devices,
        location_ids=location_ids,
        excluded_location_ids=excluded_location_ids,
        location_match=location_match,
        audience_ids=audience_ids,
        multiply_by=multiply_by,
        add_value=add_value,
    )


@_tool(title="Seasonality adjustments and data exclusions", annotations=_READONLY, tags={"ads"})
@_safe
def get_smart_bidding_events(include_past: bool = False, customer_id: str = "") -> dict:
    """The account's seasonality adjustments and data exclusions, current and upcoming.

    Seasonality adjustments tell Smart Bidding in advance that the
    conversion rate will change for a short period (a sale); data exclusions
    tell it to ignore a period whose conversion data is wrong (a tracking
    outage). Each comes with its id, name, period (account time zone, end
    exclusive), scope (campaigns, channels or the whole account), devices,
    the conversion rate change of a seasonality adjustment, and whether it
    is upcoming, running or past.

    Args:
        include_past: Also list the ones that have ended.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.bidding_events import get_smart_bidding_events as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        include_past=include_past,
    )


@_tool(title="Draft a seasonality adjustment", annotations=_WRITE, tags={"ads"})
@_safe
def draft_seasonality_adjustment(
    action: str = "create",
    adjustment_id: str = "",
    name: str = "",
    start: str = "",
    end: str = "",
    conversion_rate_change_pct: float | None = None,
    campaign_ids: _StrListOpt = None,
    channels: _StrListOpt = None,
    scope: str = "",
    devices: _StrListOpt = None,
    description: str = "",
    customer_id: str = "",
) -> dict:
    """Draft a seasonality adjustment for Smart Bidding (create, change or remove) — returns a PREVIEW.

    Tells Smart Bidding in advance that the conversion rate will change for
    a short future period, such as a sale or a launch, so it bids for that
    at once and goes back afterwards. Only Smart Bidding uses it (target
    CPA, target ROAS, Maximize conversions, Maximize conversion value). The
    period is at most 14 days (Google recommends one to seven) and must lie
    ahead. A change of 50% or more, or one for whole channels or the whole
    account, needs a double confirmation. Nothing changes until
    confirm_and_apply applies the plan_id; a dry run has Google validate it.

    Args:
        action: "create" (default), "update" or "remove".
        adjustment_id: For update and remove: the id from
            get_smart_bidding_events.
        name: What the period is, e.g. "Black Friday sale".
        start: First moment, YYYY-MM-DD (start of that day) or
            YYYY-MM-DD HH:MM, in the account's time zone.
        end: YYYY-MM-DD (to the end of that day) or YYYY-MM-DD HH:MM
            (exclusive), in the account's time zone.
        conversion_rate_change_pct: Expected change of the conversion rate
            in percent, -90 to 900: 40 for a sale that converts 40% better.
        campaign_ids: Campaigns it applies to. Exactly one of campaign_ids,
            channels or scope="account".
        channels: SEARCH, SHOPPING and/or DISPLAY: every campaign of these
            channels, including ones created during the period.
        scope: "account" for every campaign of the account.
        devices: Optional: DESKTOP, MOBILE, TABLET. Empty: all devices.
        description: Optional note.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.bidding_events import draft_seasonality_adjustment as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        action=action,
        adjustment_id=adjustment_id,
        name=name,
        start=start,
        end=end,
        conversion_rate_change_pct=conversion_rate_change_pct,
        campaign_ids=campaign_ids,
        channels=channels,
        scope=scope,
        devices=devices,
        description=description,
    )


@_tool(title="Draft a data exclusion", annotations=_WRITE, tags={"ads"})
@_safe
def draft_data_exclusion(
    action: str = "create",
    exclusion_id: str = "",
    name: str = "",
    start: str = "",
    end: str = "",
    campaign_ids: _StrListOpt = None,
    channels: _StrListOpt = None,
    scope: str = "",
    devices: _StrListOpt = None,
    description: str = "",
    customer_id: str = "",
) -> dict:
    """Draft a data exclusion for Smart Bidding (create, change or remove) — returns a PREVIEW.

    Tells Smart Bidding to ignore the conversion data of a period that is
    wrong, such as days when conversion tracking was broken, so it does not
    lower its bids because of missing conversions. Only Smart Bidding uses
    it. The period is at most 14 days and usually lies in the past.
    Removing one lets Smart Bidding learn from that period again. Nothing
    changes until confirm_and_apply applies the plan_id; a dry run has
    Google validate it.

    Args:
        action: "create" (default), "update" or "remove".
        exclusion_id: For update and remove: the id from
            get_smart_bidding_events.
        name: What happened, e.g. "Tracking outage after the site update".
        start: First moment, YYYY-MM-DD (start of that day) or
            YYYY-MM-DD HH:MM, in the account's time zone.
        end: YYYY-MM-DD (to the end of that day) or YYYY-MM-DD HH:MM
            (exclusive), in the account's time zone.
        campaign_ids: Campaigns it applies to. Exactly one of campaign_ids,
            channels or scope="account".
        channels: SEARCH, SHOPPING and/or DISPLAY: every campaign of these
            channels.
        scope: "account" for every campaign of the account.
        devices: Optional: DESKTOP, MOBILE, TABLET. Empty: all devices.
        description: Optional note.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.bidding_events import draft_data_exclusion as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        action=action,
        exclusion_id=exclusion_id,
        name=name,
        start=start,
        end=end,
        campaign_ids=campaign_ids,
        channels=channels,
        scope=scope,
        devices=devices,
        description=description,
    )


@_tool(title="Experiments", annotations=_READONLY, tags={"ads"})
@_safe
def get_experiments(campaign_id: str = "", customer_id: str = "") -> dict:
    """The account's Google Ads experiments: status, dates, arms and results so far.

    Each experiment with its control and treatment arm (traffic split,
    campaign, bidding), and once it has run, each arm's clicks, cost,
    conversions, CTR, CPC, CPA, conversion rate and ROAS over the run, plus
    the treatment's change against the control. Statuses: SETUP (being
    set up, not serving), INITIATED (being scheduled), ENABLED (scheduled or
    running), HALTED (ended), PROMOTED, GRADUATED.

    Args:
        campaign_id: Optional: only experiments of this base campaign.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.experiments import get_experiments as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
    )


@_tool(title="Draft an experiment", annotations=_WRITE, tags={"ads"})
@_safe
def draft_experiment(
    campaign_id: str,
    name: str,
    bidding_strategy: str = "",
    target_cpa: float = 0,
    target_roas: float = 0,
    max_cpc: float = 0,
    traffic_split: int = 50,
    start_date: str = "",
    end_date: str = "",
    suffix: str = "[experiment]",
    description: str = "",
    customer_id: str = "",
) -> dict:
    """Draft a custom experiment that tests a bidding change on part of a campaign's traffic — returns a PREVIEW.

    The control arm keeps the Search or Display campaign as it is; the
    treatment arm is a copy with another bidding strategy or target, and
    gets traffic_split percent of the traffic and budget. Applying creates
    the experiment and its arms, changes the treatment's bidding and
    schedules it; when a step fails the experiment is removed again. Judge
    the result with get_experiments after two to four weeks, then end it or
    promote the treatment with draft_end_experiment. Nothing changes until
    confirm_and_apply applies the plan_id.

    Args:
        campaign_id: Numeric id of the Search or Display campaign to test on.
        name: Experiment name, unique in the account.
        bidding_strategy: The treatment's strategy: MAXIMIZE_CONVERSIONS,
            TARGET_CPA, MAXIMIZE_CONVERSION_VALUE, TARGET_ROAS, TARGET_SPEND
            (Maximize clicks) or MANUAL_CPC. Empty with a target tests that
            target on the matching strategy.
        target_cpa: Target CPA in the account currency (Maximize conversions).
        target_roas: Target ROAS as a factor, 3.5 = 350% (Maximize conversion
            value).
        max_cpc: CPC ceiling for TARGET_SPEND.
        traffic_split: The treatment's share of traffic in percent, 1 to 99
            (default 50, which gives a clear result fastest).
        start_date: Optional first day, YYYY-MM-DD; default as soon as it
            is scheduled.
        end_date: Optional last day, YYYY-MM-DD; without one Google ends
            it about twelve weeks after the start.
        suffix: Appended to the experiment campaign's name, after a space.
        description: Optional description.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.experiments import draft_experiment as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        name=name,
        bidding_strategy=bidding_strategy,
        target_cpa=target_cpa,
        target_roas=target_roas,
        max_cpc=max_cpc,
        traffic_split=traffic_split,
        start_date=start_date,
        end_date=end_date,
        suffix=suffix,
        description=description,
    )


@_tool(title="Draft an AI Max or broad match experiment", annotations=_WRITE, tags={"ads"})
@_safe
def draft_feature_experiment(
    campaign_id: str,
    feature: str,
    name: str,
    start_date: str = "",
    end_date: str = "",
    text_asset_automation: bool = True,
    final_url_expansion: bool = False,
    description: str = "",
    customer_id: str = "",
) -> dict:
    """Draft an experiment that tests AI Max or broad match inside one Search campaign — returns a PREVIEW.

    Google splits the campaign's traffic 50/50 and turns the feature on for
    the treatment half only; no copy of the campaign is made. AI Max adds
    search term matching beyond the keywords, with text customization and
    final URL expansion as chosen; broad match lets the campaign's keywords
    match as broad match. Refused unless the campaign uses Smart Bidding
    (both match far broader searches), and for shared budgets, which Google
    does not allow here. Judge it with get_experiments (Google's significance
    values) after four weeks or more, then end it or promote the feature to
    all traffic with draft_end_experiment. Nothing changes until
    confirm_and_apply applies the plan_id; a dry run has Google validate the
    whole request.

    Args:
        campaign_id: Numeric id of the Search campaign.
        feature: "ai_max" or "broad_match".
        name: Experiment name, unique in the account.
        start_date: Optional first day, YYYY-MM-DD; default right away.
        end_date: Optional last day, YYYY-MM-DD.
        text_asset_automation: AI Max only: let Google write text from the
            landing pages and ads for the treatment (default true, as Google
            sets it up).
        final_url_expansion: AI Max only: let Google send clicks to other
            pages of the site (default false).
        description: Optional description.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.experiments import draft_feature_experiment as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        feature=feature,
        name=name,
        start_date=start_date,
        end_date=end_date,
        text_asset_automation=text_asset_automation,
        final_url_expansion=final_url_expansion,
        description=description,
    )


@_tool(title="Draft ending an experiment", annotations=_WRITE, tags={"ads"})
@_safe
def draft_end_experiment(experiment_id: str, action: str = "end", customer_id: str = "") -> dict:
    """Draft ending a running experiment, or promoting its treatment — returns a PREVIEW.

    "end" stops the experiment campaign; the base campaign gets all its
    traffic again with its own settings. "promote" copies the treatment's
    changes onto the base campaign for all its traffic and ends the
    experiment (double confirmation: going back means changing the campaign
    by hand). Nothing changes until confirm_and_apply applies the plan_id;
    a dry run has Google validate it.

    Args:
        experiment_id: Numeric experiment id (from get_experiments).
        action: "end" (default) or "promote".
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.experiments import draft_end_experiment as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        experiment_id=experiment_id,
        action=action,
    )


@_tool(title="Draft Performance Max asset changes", annotations=_WRITE, tags={"ads"})
@_safe
def draft_asset_group_assets(
    asset_group_id: str,
    headlines: _StrList = [],  # noqa: B006
    long_headlines: _StrList = [],  # noqa: B006
    descriptions: _StrList = [],  # noqa: B006
    business_name: str = "",
    images: _DictList = [],  # noqa: B006
    youtube_video_ids: _StrList = [],  # noqa: B006
    remove_asset_ids: _StrList = [],  # noqa: B006
    customer_id: str = "",
) -> dict:
    """Draft adding and/or removing assets of a Performance Max asset group — returns a PREVIEW.

    Adds new text, image and YouTube assets and unlinks existing ones in one
    atomic request, so an asset is replaced without the group dropping below
    Google's minimums (3 headlines, 1 long headline, 2 descriptions, one of
    them at most 60 characters). Texts already in the group are skipped.
    Images are checked and sorted by aspect ratio; removed assets stay in the
    account's asset library. The preview lists the asset counts per type
    after the change. Nothing changes until confirm_and_apply applies the
    plan_id; a dry run has Google validate it.

    Args:
        asset_group_id: Numeric asset group id (from get_pmax_performance or
            get_pmax_assets).
        headlines: Headlines to add, at most 30 characters each (up to 15 in
            the group).
        long_headlines: Long headlines to add, at most 90 characters (up to 5).
        descriptions: Descriptions to add, at most 90 characters (up to 5).
        business_name: Business name to add, at most 25 characters (one per
            group).
        images: Images to add, each {"url": "..."} or {"upload_id": "up_..."}
            with an optional "role": "marketing" (default; landscape 1.91:1,
            square 1:1 or portrait 4:5 by aspect ratio), "logo" (1:1) or
            "landscape_logo" (4:1). PNG, JPEG or GIF up to 5120 KB.
        youtube_video_ids: YouTube video ids to add (the 11 characters after
            "v=" in the URL), up to 5 per group.
        remove_asset_ids: Asset ids to unlink from the group (from
            get_pmax_assets).
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.pmax import draft_asset_group_assets as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        asset_group_id=asset_group_id,
        headlines=headlines,
        long_headlines=long_headlines,
        descriptions=descriptions,
        business_name=business_name,
        images=images,
        youtube_video_ids=youtube_video_ids,
        remove_asset_ids=remove_asset_ids,
    )


@_tool(title="Draft a Shopping campaign", annotations=_WRITE, tags={"ads"})
@_safe
def draft_shopping_campaign(
    campaign_name: str,
    daily_budget: float,
    merchant_id: str,
    product_bid: float,
    geo_target_ids: _StrList,
    bidding_strategy: str = "MANUAL_CPC",
    target_roas: float = 0,
    max_cpc: float = 0,
    campaign_priority: str = "LOW",
    feed_label: str = "",
    ad_group_name: str = "",
    search_partners_enabled: bool = False,
    customer_id: str = "",
) -> dict:
    """Draft a Standard Shopping campaign that advertises a Merchant Center feed — returns a PREVIEW.

    Creates the budget, the campaign (PAUSED), a product ad group with its
    Shopping ad, and one "All products" product group, in one atomic request.
    The Merchant Center account must be linked to the Google Ads account;
    the draft checks that. Shopping campaigns take no keywords and no
    language targeting (the feed's language applies). Nothing changes until
    confirm_and_apply applies the plan_id; a dry run has Google validate it.

    Args:
        campaign_name: Name of the new campaign.
        daily_budget: Daily budget in account currency, checked against the
            max_daily_budget safety cap.
        merchant_id: Numeric Merchant Center id (from list_merchant_accounts)
            whose products the campaign advertises.
        product_bid: CPC bid of the "All products" group in account currency.
            Google requires it even when the bid strategy sets bids.
        geo_target_ids: Countries or regions as geo target constant ids, e.g.
            ["2276"] for Germany. Required.
        bidding_strategy: MANUAL_CPC (default), TARGET_SPEND (Maximize clicks)
            or TARGET_ROAS.
        target_roas: Target return on ad spend for TARGET_ROAS, e.g. 4.0 for
            400%.
        max_cpc: Optional CPC ceiling for TARGET_SPEND, in account currency.
        campaign_priority: LOW (default), MEDIUM or HIGH. With several
            Shopping campaigns on the same products, the higher priority
            serves first.
        feed_label: Optional feed label to limit the campaign to one feed of
            the Merchant Center account.
        ad_group_name: Optional ad group name; defaults to "<campaign> - All
            products".
        search_partners_enabled: Also serve on Google search partners.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.shopping import draft_shopping_campaign as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_name=campaign_name,
        daily_budget=daily_budget,
        merchant_id=merchant_id,
        bidding_strategy=bidding_strategy,
        product_bid=product_bid,
        target_roas=target_roas,
        max_cpc=max_cpc,
        geo_target_ids=geo_target_ids,
        campaign_priority=campaign_priority,
        feed_label=feed_label,
        ad_group_name=ad_group_name,
        search_partners_enabled=search_partners_enabled,
    )


@_tool(title="Draft a campaign", annotations=_WRITE, tags={"ads"})
@_safe
def draft_campaign(
    campaign_name: str,
    daily_budget: float,
    bidding_strategy: str,
    geo_target_ids: _StrListOpt = None,
    language_ids: _StrListOpt = None,
    customer_id: str = "",
    target_cpa: float = 0,
    target_roas: float = 0,
    channel_type: str = "SEARCH",
    ad_group_name: str = "",
    keywords: _DictListOpt = None,
    search_partners_enabled: bool = False,
    display_network_enabled: bool | None = None,
    display_expansion_enabled: bool | None = None,
    max_cpc: float = 0,
    location_option: str = "",
    negative_location_option: str = "",
    tracking_url_template: str | None = None,
    final_url_suffix: str | None = None,
    url_custom_parameters: _DictListOpt = None,
    geo_exclude_ids: _StrListOpt = None,
    ad_schedule: _DictListOpt = None,
    start_date: str = "",
    end_date: str = "",
    channels: _StrListOpt = None,
    optimized_targeting: bool = False,
    radius_targets: _DictListOpt = None,
) -> dict:
    """Draft a full campaign structure — returns a PREVIEW, does NOT create anything.

    Creates: CampaignBudget + Campaign (PAUSED) + AdGroup + optional Keywords
    + geo targeting (places, or a radius around an address) + language
    targeting + optional geo exclusions and ad schedule, all in one atomic
    request.
    Ads are NOT included — draft_responsive_search_ad adds them once the
    campaign exists. SEARCH and DEMAND_GEN campaigns can be created:
    Performance Max needs an asset group with all its assets in one request,
    and DISPLAY, SHOPPING and VIDEO need channel-specific settings and ad
    group types, so the draft refuses them.

    channel_type="DEMAND_GEN" creates budget + campaign (PAUSED) + one Demand
    Gen ad group with the locations and languages on the ad group (where
    Demand Gen targets). It takes campaign_name, daily_budget,
    bidding_strategy (TARGET_SPEND = Maximize clicks, MAXIMIZE_CONVERSIONS or
    TARGET_CPA), target_cpa, max_cpc, ad_group_name, geo_target_ids,
    language_ids, start_date, end_date, channels and optimized_targeting. An
    argument of the Search path that has a value (keywords, geo_exclude_ids,
    ad_schedule, target_roas, the network, location and URL options) is
    refused, not dropped. Next: draft_library_image_assets and
    draft_demand_gen_ad for the ad, and draft_demand_gen_audience to attach
    an audience to the ad group before the campaign is enabled.

    Returns a preview with a plan_id plus any warnings (e.g. a daily budget
    below 5x target CPA, MANUAL_CPC); nothing changes until confirm_and_apply
    applies the returned plan_id.

    Args:
        campaign_name: Name of the new campaign.
        daily_budget: Daily budget in the account's currency (not micros);
            must be greater than 0 and at most the config's max_daily_budget.
        bidding_strategy: MAXIMIZE_CONVERSIONS | TARGET_CPA | TARGET_ROAS |
            MAXIMIZE_CONVERSION_VALUE | TARGET_SPEND | MANUAL_CPC. BROAD
            keywords require a Smart Bidding strategy (MAXIMIZE_CONVERSIONS,
            MAXIMIZE_CONVERSION_VALUE, TARGET_CPA, TARGET_ROAS).
        geo_target_ids: REQUIRED list of geo target constant IDs, unless
            radius_targets is given.
            Common: "2276" Germany, "2040" Austria, "2756" Switzerland, "2840" USA,
            "2826" UK, "2250" France. Full list: Google Ads API geo target constants.
        language_ids: Optional list of language constant IDs. Google retired
            manual language targeting for Search campaigns in late September
            2026 (ads match on the language of the ads and landing page), so
            leave it out; when given it is still sent and the preview warns.
            Common: "1001" German, "1000" English, "1002" French, "1003" Spanish,
            "1004" Italian, "1014" Portuguese. Full list: Google Ads API
            language constants.
        customer_id: Google Ads customer ID (digits, e.g. "1234567890"). Empty
            uses the configured default account.
        target_cpa: Target cost per acquisition in the account's currency;
            required if bidding_strategy is TARGET_CPA, optional target for
            MAXIMIZE_CONVERSIONS. 0 means none.
        target_roas: Target return on ad spend as a ratio (e.g. 4.0 = 400%);
            required if bidding_strategy is TARGET_ROAS, optional target for
            MAXIMIZE_CONVERSION_VALUE. 0 means none.
        channel_type: SEARCH (default) or DEMAND_GEN. DISPLAY, SHOPPING, VIDEO
            and PERFORMANCE_MAX are refused with the reason (see above).
        ad_group_name: Name of the initial ad group. Empty uses campaign_name.
        keywords: Optional list of {"text": "keyword", "match_type":
            "EXACT|PHRASE|BROAD"} added to the initial ad group; an optional
            "final_url" gives a keyword a landing page of its own.
        search_partners_enabled: Include ads on Search partners (SEARCH
            campaigns only).
        display_network_enabled: Enable Search campaign display expansion
            (SEARCH campaigns only). Defaults to off.
        display_expansion_enabled: Alias for display_network_enabled; both must
            match when both are given.
        max_cpc: In the account's currency: the manual CPC bid for the initial
            ad group when bidding_strategy is MANUAL_CPC, or the Maximize Clicks
            CPC cap when bidding_strategy is TARGET_SPEND. Not allowed with
            other strategies; 0 means none.
        location_option: Who the geo targets reach. PRESENCE (people in or
            regularly in the locations), PRESENCE_OR_INTEREST (also people
            elsewhere who show interest in them) or SEARCH_INTEREST (people
            searching for them). Empty leaves Google's default,
            PRESENCE_OR_INTEREST. Anything but PRESENCE adds a warning.
        negative_location_option: Who the location exclusions exclude.
            PRESENCE or PRESENCE_OR_INTEREST; empty leaves Google's default,
            PRESENCE_OR_INTEREST. PRESENCE excludes fewer people (only those
            physically there), so it widens reach and the preview warns.
        tracking_url_template: Campaign tracking template, e.g.
            "{lpurl}?utm_source=google&utm_campaign={campaignid}". Must contain
            {lpurl} or a variant ({lpurl+2}, {unescapedlpurl},
            {escapedlpurl+3}, ...). Omitted leaves it unset.
        final_url_suffix: Parameters appended to the landing page URL, e.g.
            "utm_medium=cpc". Omitted leaves it unset.
        url_custom_parameters: List of {"key": "grp", "value": "b2c"}, used as
            {_grp} in the template. Keys alphanumeric, max 8 characters; values
            up to 250.
        radius_targets: Areas around a point, for a business that serves its
            surroundings: list of {"radius": 20, "unit": "km" (default) or
            "miles", and either "city" and/or "postal_code" with
            "country_code" (two letters), optionally "street_address" and
            "province_code", or "latitude" and "longitude"}. 1 km to 800 km
            (500 miles). Take the address from the user or their website,
            never guess it. Places and radius targets add up, so leave
            geo_target_ids out to serve only within the radius. A radius
            cannot be excluded. SEARCH only.
        geo_exclude_ids: Geo target constant IDs to exclude (negative location
            criteria), e.g. a city inside a targeted state. May not overlap
            geo_target_ids.
        ad_schedule: Windows the campaign serves in: list of {day_of_week
            (MONDAY..SUNDAY), start_hour 0-23, end_hour 0-24, start_minute,
            end_minute (0, 15, 30 or 45)}, whole numbers, in the account time
            zone. No overlaps, at most six a day. Once the campaign is enabled it
            serves only inside them; the preview warns about that. No double
            confirmation, since the campaign is created PAUSED.
        start_date: DEMAND_GEN only. First day the campaign runs, YYYY-MM-DD
            in the account time zone. Empty starts when it is enabled. Refused
            for SEARCH: create the campaign, then set dates with
            update_campaign.
        end_date: DEMAND_GEN only. Last day the campaign runs, YYYY-MM-DD.
            Empty runs indefinitely. Refused for SEARCH, like start_date.
        channels: DEMAND_GEN only. Where the ad group serves, any of
            youtube_in_stream, youtube_in_feed, youtube_shorts, discover,
            gmail, display, maps. Empty serves on all of them, including the
            Display Network (the preview warns).
        optimized_targeting: DEMAND_GEN only. Let Google reach people outside
            the ad group's audience. Off by default. channels and
            optimized_targeting are refused for SEARCH.
    """
    from adloop.ads.write import draft_campaign as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_name=campaign_name,
        daily_budget=daily_budget,
        bidding_strategy=bidding_strategy,
        target_cpa=target_cpa,
        target_roas=target_roas,
        channel_type=channel_type,
        ad_group_name=ad_group_name,
        keywords=keywords,
        geo_target_ids=geo_target_ids,
        language_ids=language_ids,
        search_partners_enabled=search_partners_enabled,
        display_network_enabled=display_network_enabled,
        display_expansion_enabled=display_expansion_enabled,
        max_cpc=max_cpc,
        location_option=location_option,
        negative_location_option=negative_location_option,
        tracking_url_template=tracking_url_template,
        final_url_suffix=final_url_suffix,
        url_custom_parameters=url_custom_parameters,
        geo_exclude_ids=geo_exclude_ids,
        ad_schedule=ad_schedule,
        start_date=start_date,
        end_date=end_date,
        channels=channels,
        optimized_targeting=optimized_targeting,
        radius_targets=radius_targets,
    )


@_tool(title="Draft an ad group", annotations=_WRITE, tags={"ads"})
@_safe
def draft_ad_group(
    campaign_id: str,
    ad_group_name: str,
    keywords: _DictListOpt = None,
    customer_id: str = "",
    cpc_bid_micros: int = 0,
) -> dict:
    """Draft a new ad group within an existing campaign — returns a PREVIEW, does NOT create.

    Creates an ad group (ENABLED, type SEARCH_STANDARD) in the specified campaign,
    optionally with keywords in the same atomic operation. Only SEARCH campaigns
    are supported. Ads are not included, so the ad group cannot serve until one
    of its ads is created and enabled.

    Returns a preview with a plan_id plus warnings (BROAD keywords on a
    non-Smart-Bidding campaign, a duplicate ad group name, a CPC bid that Smart
    Bidding ignores); nothing changes until confirm_and_apply applies it.

    Args:
        campaign_id: The campaign to add the ad group to (numeric ID as returned
            by get_campaign_performance).
        ad_group_name: Name for the new ad group.
        keywords: Optional list of {"text": "keyword", "match_type":
            "EXACT|PHRASE|BROAD"}; an optional "final_url" gives a keyword a
            landing page of its own.
        customer_id: Google Ads customer ID (digits, e.g. "1234567890"). Empty
            uses the configured default account.
        cpc_bid_micros: Optional ad group CPC bid in micros (1,000,000 = one
            unit of the account's currency); only used by MANUAL_CPC campaigns.
            0 means no ad-group bid; must not be negative.
    """
    from adloop.ads.write import draft_ad_group as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        ad_group_name=ad_group_name,
        keywords=keywords,
        cpc_bid_micros=cpc_bid_micros,
    )


@_tool(title="Draft campaign changes", annotations=_WRITE, tags={"ads"})
@_safe
def update_campaign(
    campaign_id: str,
    customer_id: str = "",
    bidding_strategy: str = "",
    target_cpa: float = 0,
    target_roas: float = 0,
    daily_budget: float = 0,
    geo_target_ids: _StrListOpt = None,
    language_ids: _StrListOpt = None,
    search_partners_enabled: bool | None = None,
    display_network_enabled: bool | None = None,
    display_expansion_enabled: bool | None = None,
    max_cpc: float = 0,
    location_option: str = "",
    negative_location_option: str = "",
    tracking_url_template: str | None = None,
    final_url_suffix: str | None = None,
    url_custom_parameters: _DictListOpt = None,
    keyword_match_type: str = "",
    geo_exclude_ids: _StrListOpt = None,
    ad_schedule: _DictListOpt = None,
    end_date: str | None = None,
    start_date: str | None = None,
    radius_targets: _DictListOpt = None,
) -> dict:
    """Draft an update to an existing campaign — returns a PREVIEW, does NOT apply.

    Only the parameters passed are changed; omitted ones stay as they are, and at
    least one change is required. Replacing geo targets keeps the campaign's
    negative geo exclusions (the preview lists them) unless geo_exclude_ids is
    passed too, and its radius targets unless radius_targets is passed. A budget change shows the current amount; when the budget is
    shared with other campaigns, the preview names them and needs a double
    confirmation, because the new amount covers all of them. A bidding change
    on a campaign in a portfolio bid strategy takes it out of the portfolio,
    also with a double confirmation.

    Returns a preview with a plan_id plus any warnings; nothing changes until
    confirm_and_apply applies it.

    Args:
        campaign_id: The numeric ID of the campaign to update (required).
        customer_id: Google Ads customer ID (digits, e.g. "1234567890"). Empty
            uses the configured default account.
        bidding_strategy: MAXIMIZE_CONVERSIONS | TARGET_CPA | TARGET_ROAS |
            MAXIMIZE_CONVERSION_VALUE | TARGET_SPEND | MANUAL_CPC. Empty leaves
            the strategy unchanged.
        target_cpa: Target CPA in the account's currency; required if
            bidding_strategy is TARGET_CPA. Alone, it changes the target of a
            campaign that already bids for conversions. bidding_strategy
            MAXIMIZE_CONVERSIONS without target_cpa REMOVES the current
            target: pass it again to keep it.
        target_roas: Target ROAS as a ratio (e.g. 4.0 = 400%); required if
            bidding_strategy is TARGET_ROAS. Alone, and left out next to
            MAXIMIZE_CONVERSION_VALUE, it works like target_cpa.
        daily_budget: New daily budget in the account's currency (not micros),
            at most the config's max_daily_budget. 0 leaves it unchanged. On a
            shared budget it is the amount for every campaign sharing it.
        geo_target_ids: REPLACES all targeted places; the preview shows the
            current ones (current_geo_target_ids). A place that stays keeps
            its bid adjustment. [] only together with radius_targets, to serve
            only within the radius. Common IDs: "2276" Germany, "2040" Austria, "2756"
            Switzerland, "2840" USA, "2826" UK.
        language_ids: REPLACES all campaign-level language targets; []
            removes them. Not for Search campaigns: Google retired manual
            language targeting there in late September 2026 and documents
            that existing criteria can only be removed; the preview warns.
            Common IDs: "1001" German, "1000" English, "1002" French,
            "1003" Spanish, "1004" Italian.
        search_partners_enabled: Include ads on Search partners. Omitted leaves
            the setting unchanged.
        display_network_enabled: Enable Search campaign display expansion.
            Omitted leaves the setting unchanged.
        display_expansion_enabled: Alias for display_network_enabled; both must
            match when both are given.
        max_cpc: Maximize Clicks CPC cap in the account's currency when
            bidding_strategy is TARGET_SPEND, or when the existing campaign
            already uses TARGET_SPEND. Increases are limited by the config's
            max_bid_increase_pct. 0 leaves it unchanged.
        location_option: PRESENCE | PRESENCE_OR_INTEREST | SEARCH_INTEREST.
            Who the geo targets reach; the preview shows the current value
            (current_location_option) and warns when the new one is anything
            but PRESENCE. Empty leaves it unchanged.
        negative_location_option: PRESENCE | PRESENCE_OR_INTEREST. Who the
            location exclusions exclude; the preview shows the current value.
            PRESENCE excludes fewer people (only those physically there), so
            it widens reach and the preview warns. Empty leaves it unchanged.
        tracking_url_template: Campaign tracking template; must contain {lpurl}
            or a variant. Omitted leaves it unchanged; "" removes it.
        final_url_suffix: Parameters appended to the landing page URL. Omitted
            leaves it unchanged; "" removes it.
        url_custom_parameters: List of {"key", "value"}; REPLACES the
            campaign's custom parameters. Keys alphanumeric, max 8 characters.
            Omitted leaves them unchanged; [] removes them. The preview shows
            each current value (current_tracking_url_template etc.), names any
            removal, and gives example_click: one of the campaign's final URLs
            with the campaign's options applied. It is approximate: a template
            on the ad group, ad or keyword overrides the campaign's.
        keyword_match_type: Campaign-level broad match. BROAD turns it on and
            CONVERTS every existing phrase and exact keyword in the campaign to
            broad match (the originals show as Removed; turning it off does not
            restore them), and since September 2026 Google upgrades such
            campaigns to AI Max. Refused unless the campaign uses Smart Bidding
            (MAXIMIZE_CONVERSIONS, MAXIMIZE_CONVERSION_VALUE, TARGET_CPA,
            TARGET_ROAS), checked again at apply; needs a double confirmation.
            UNSPECIFIED turns it off: no further conversions, but converted
            keywords stay broad. Moving a campaign with broad match on to a
            non-Smart bidding_strategy is refused unless the same call passes
            UNSPECIFIED. The preview shows the current value. Empty leaves it
            unchanged.
        geo_exclude_ids: REPLACES the campaign's negative location criteria.
            Omitted leaves them unchanged; [] removes them. May not overlap
            geo_target_ids. The preview shows the current ones
            (current_geo_exclude_ids); dropping any needs a double confirmation,
            because the campaign can serve there again. A location can move
            between geo_target_ids and geo_exclude_ids in one call: its old
            criterion is removed before the new one is created.
        ad_schedule: REPLACES the campaign's schedule windows (shape as in
            draft_campaign). Omitted leaves them unchanged; [] removes them, so
            the campaign serves at all hours. The preview shows the current ones
            (current_ad_schedule). A first schedule and clearing a schedule both
            need a double confirmation. Only windows that differ are removed or
            added, removals first. Apply refuses if the exclusions or windows
            changed after the preview.
        end_date: Last day the campaign runs, YYYY-MM-DD (it serves until the
            end of that day in the account time zone); must not be in the past.
            Omitted leaves it unchanged; "" removes it, so the campaign runs
            indefinitely, which needs a double confirmation. The preview shows
            the current one (current_end_date).
        start_date: First day the campaign runs, YYYY-MM-DD in the account
            time zone: today or later, e.g. to bring a scheduled start forward
            to today. Omitted leaves it unchanged; it cannot be removed, and
            Google refuses a change once the campaign has started serving.
            "Today" and "in the past" mean the date in the account time zone
            for both dates. A start after the campaign's end date, or an end
            before its start date, is refused.
        radius_targets: REPLACES the campaign's radius targets (shape as in
            draft_campaign): pass the full list you want. Omitted leaves them
            active, also when geo_target_ids changes; [] removes them, which
            is refused when no other location would be left. The preview shows
            the current ones (current_radius_targets) or those that stay
            (kept_radius_targets), and apply refuses if they changed since.
            Places and radius targets add up: to move a campaign from a
            country to a radius, pass geo_target_ids=[] in the same call.
    """
    from adloop.ads.write import update_campaign as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        bidding_strategy=bidding_strategy,
        target_cpa=target_cpa,
        target_roas=target_roas,
        daily_budget=daily_budget,
        geo_target_ids=geo_target_ids,
        language_ids=language_ids,
        search_partners_enabled=search_partners_enabled,
        display_network_enabled=display_network_enabled,
        display_expansion_enabled=display_expansion_enabled,
        max_cpc=max_cpc,
        location_option=location_option,
        negative_location_option=negative_location_option,
        tracking_url_template=tracking_url_template,
        final_url_suffix=final_url_suffix,
        url_custom_parameters=url_custom_parameters,
        keyword_match_type=keyword_match_type,
        geo_exclude_ids=geo_exclude_ids,
        ad_schedule=ad_schedule,
        end_date=end_date,
        start_date=start_date,
        radius_targets=radius_targets,
    )


@_tool(title="Draft a responsive search ad", annotations=_WRITE, tags={"ads"})
@_safe
def draft_responsive_search_ad(
    ad_group_id: str,
    headlines: _StrOrDictList,
    descriptions: _StrOrDictList,
    final_url: str,
    customer_id: str = "",
    path1: str = "",
    path2: str = "",
) -> dict:
    """Draft a Responsive Search Ad — returns a PREVIEW, does NOT create the ad.

    The preview shows exactly what will be created; confirm_and_apply executes
    the returned plan_id. The ad is created PAUSED. final_url is checked for
    reachability first and an unreachable URL is refused. Several headlines
    may pin to the same position (Google rotates them there) as long as every
    position stays fillable, by an asset pinned to it or by a distinct
    unpinned one. Mixed plain-string and dict entries are allowed within a
    single call (e.g. brand pinned to HEADLINE_1, the rest unpinned). Warnings note fewer than 8
    headlines or 3 descriptions.

    Args:
        ad_group_id: Numeric ID of the ad group that gets the ad.
        headlines: 3-15 headlines, max 30 chars each. Each entry is a plain
            string (unpinned) or {"text": "...", "pinned_field": "HEADLINE_1"};
            valid pins are HEADLINE_1, HEADLINE_2, HEADLINE_3. Keyword or
            location insertion such as {KeyWord:Drain Cleaning} counts as its
            default text, which is required.
        descriptions: 2-4 descriptions, max 90 chars each. Each entry is a plain
            string (unpinned) or {"text": "...", "pinned_field": "DESCRIPTION_1"};
            valid pins are DESCRIPTION_1, DESCRIPTION_2. Insertion tags count
            as their default text, as for headlines.
        final_url: Landing page URL the ad links to; must be reachable.
        customer_id: Google Ads customer ID (digits, e.g. "1234567890"). Empty
            uses the configured default account.
        path1: Optional first display-URL path segment (Google allows up to 15
            chars).
        path2: Optional second display-URL path segment (Google allows up to 15
            chars).
    """
    from adloop.ads.write import draft_responsive_search_ad as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        ad_group_id=ad_group_id,
        headlines=headlines,
        descriptions=descriptions,
        final_url=final_url,
        path1=path1,
        path2=path2,
    )


@_tool(title="Update a responsive search ad", annotations=_WRITE, tags={"ads"})
@_safe
def update_responsive_search_ad(
    ad_id: str,
    customer_id: str = "",
    headlines: _StrOrDictListOpt = None,
    descriptions: _StrOrDictListOpt = None,
    final_url: str = "",
    path1: str = "",
    path2: str = "",
    clear_path1: bool = False,
    clear_path2: bool = False,
) -> dict:
    """Update mutable fields on an existing RSA in place — returns a PREVIEW.

    Edits an existing RSA without creating a new ad; the ad keeps its ID.
    Google Ads API v23 (``AdService.MutateAds``) permits in-place mutation of
    ``final_urls``, ``path1``, ``path2``, ``headlines``, and ``descriptions``.
    At least one mutation must be requested.

    IMPORTANT: replacing headlines or descriptions is NOT a free in-place
    edit. Even though the ad ID is preserved, swapping the creative text
    RESETS the ad's asset-combination learning and performance history and
    sends the ad BACK THROUGH Google policy review — Google treats the
    creative as new for optimization. URL-only and path-only edits do not
    incur this. When headlines/descriptions change, the returned preview
    includes a ``warnings`` entry stating this trade-off before anything
    is applied.

    Returns a preview with a plan_id; nothing changes until confirm_and_apply
    applies it.

    Args:
        ad_id: Numeric ID of the existing responsive search ad.
        customer_id: Google Ads customer ID (digits, e.g. "1234567890"). Empty
            uses the configured default account.
        headlines: LIST-REPLACE: None or [] means no change; a non-empty list
            fully swaps in for the existing headlines. Google's RSA constraints
            apply: 3-15 headlines, max 30 chars each, every pin position fillable.
            Each entry is a plain string (unpinned) or {"text": "...",
            "pinned_field": "HEADLINE_1"} (HEADLINE_1-3). Insertion tags such as
            {KeyWord:Clogged Drain Service} count as their default text, which
            is required.
        descriptions: LIST-REPLACE: None or [] means no change; a non-empty list
            fully swaps in. 2-4 descriptions, max 90 chars each, pins to
            DESCRIPTION_1 or DESCRIPTION_2 with every position fillable. Same
            entry format and insertion-tag counting as headlines.
        final_url: Empty means no change; non-empty replaces the final URL and
            is checked for reachability.
        path1: Empty means no change; non-empty sets the first display path
            (max 15 chars).
        path2: Empty means no change; non-empty sets the second display path
            (max 15 chars).
        clear_path1: True sets path1 to an empty string (overrides path1).
        clear_path2: True sets path2 to an empty string (overrides path2).
    """
    from adloop.ads.write import update_responsive_search_ad as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        ad_id=ad_id,
        headlines=headlines,
        descriptions=descriptions,
        final_url=final_url,
        path1=path1,
        path2=path2,
        clear_path1=clear_path1,
        clear_path2=clear_path2,
    )


@_tool(title="Draft keywords", annotations=_WRITE, tags={"ads"})
@_safe
def draft_keywords(
    ad_group_id: str,
    keywords: _DictList,
    customer_id: str = "",
) -> dict:
    """Draft keyword additions — returns a PREVIEW, does NOT add keywords.

    Returns a preview with a plan_id, plus a warning when BROAD keywords go into
    a campaign without Smart Bidding; nothing changes until confirm_and_apply
    applies the returned plan_id.

    Args:
        ad_group_id: Numeric ID of the ad group that gets the keywords.
        keywords: List of {"text": "keyword phrase", "match_type":
            "EXACT|PHRASE|BROAD"}; at least one is required. An optional
            "final_url" gives a keyword a landing page of its own instead of
            the ad's; it must be reachable.
        customer_id: Google Ads customer ID (digits, e.g. "1234567890"). Empty
            uses the configured default account.
    """
    from adloop.ads.write import draft_keywords as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        ad_group_id=ad_group_id,
        keywords=keywords,
    )


@_tool(title="Custom conversion goals", annotations=_READONLY, tags={"ads"})
@_safe
def get_custom_conversion_goals(
    campaign_id: str = "",
    customer_id: str = "",
) -> dict:
    """Read the custom conversion goals and the campaign goal configuration.

    Returns every custom goal with its name, status and conversion actions,
    plus — optionally for one campaign — the goal config the campaign uses
    (`goal_config_level` CUSTOMER or CAMPAIGN and the assigned custom goal).

    A custom conversion goal bundles conversion actions into a named set that a
    campaign can be pointed at. Ahead of drafting, this shows which goals
    exist, which actions they contain and what a campaign currently uses.

    Args:
        campaign_id: Numeric campaign ID. When omitted, the campaign config
            is skipped.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.custom_conversion_goals import get_custom_conversion_goals as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
    )


@_tool(
    title="Draft a custom conversion goal",
    annotations=_WRITE,
    tags={"ads"},
)
@_safe
def draft_custom_conversion_goal(
    name: str,
    conversion_action_ids: _StrList,
    customer_id: str = "",
) -> dict:
    """Create a custom conversion goal — returns a PREVIEW.

    The goal bundles conversion actions into a named set that campaigns can
    then be pointed at with draft_assign_custom_conversion_goal. Only the goal
    is created: conversion actions are read for validation and never modified.
    It is always created ENABLED — a goal created as REMOVED would be invisible
    to every other tool, so there is nothing to plan.

    If a goal with the same name and exactly the same conversion actions
    already exists, nothing is planned and the result says `already_exists`
    with that goal's ID (REMOVED goals do not count). A name that exists with
    different actions is changed with draft_update_custom_conversion_goal.

    The returned plan_id is applied with confirm_and_apply.

    Args:
        name: Name for the new goal, e.g. "OHL | Kauf + qualifizierte Anrufe".
        conversion_action_ids: Numeric conversion action IDs. Duplicates are
            collapsed; unknown or REMOVED actions are refused.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.custom_conversion_goals import (
        draft_custom_conversion_goal as _impl,
    )

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        name=name,
        conversion_action_ids=conversion_action_ids,
    )


@_tool(
    title="Draft changes to a custom conversion goal",
    annotations=_WRITE,
    tags={"ads"},
)
@_safe
def draft_update_custom_conversion_goal(
    custom_conversion_goal_id: str,
    name: str = "",
    conversion_action_ids: _StrList = [],  # noqa: B006
    customer_id: str = "",
) -> dict:
    """Rename and/or re-scope an existing custom conversion goal — PREVIEW.

    conversion_action_ids REPLACES the whole action list, it does not append.
    An empty parameter stays unchanged. The preview shows the action
    list before and after.

    The returned plan_id is applied with confirm_and_apply.

    Args:
        custom_conversion_goal_id: Numeric goal ID from get_custom_conversion_goals.
        name: New name. Empty leaves the name unchanged.
        conversion_action_ids: The complete new action list. Empty leaves the
            actions unchanged.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.custom_conversion_goals import draft_update_custom_conversion_goal as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        custom_conversion_goal_id=custom_conversion_goal_id,
        name=name or None,
        conversion_action_ids=conversion_action_ids or None,
    )


@_tool(
    title="Draft assigning a custom conversion goal",
    annotations=_WRITE,
    tags={"ads"},
)
@_safe
def draft_assign_custom_conversion_goal(
    campaign_id: str,
    custom_conversion_goal_id: str,
    customer_id: str = "",
) -> dict:
    """Point a campaign at a custom conversion goal — returns a PREVIEW.

    Sets goal_config_level=CAMPAIGN and the goal on that campaign's conversion
    goal config. Nothing else changes: conversion actions, bidding, budgets and
    the account-level goals stay as they are.

    A campaign must have at least one goal configured when it switches to
    campaign level — Google answers EMPTY_CONVERSION_GOALS otherwise. That is
    why this tool assigns a goal instead of clearing goals;
    draft_clear_custom_conversion_goal goes back to the account level.

    If the campaign already uses exactly this goal, nothing is planned and the
    result says `already_configured`. The preview carries a note that changing
    what a campaign optimises for restarts its Smart Bidding learning period.

    The returned plan_id is applied with confirm_and_apply.

    Args:
        campaign_id: Numeric campaign ID to configure.
        custom_conversion_goal_id: Numeric goal ID from get_custom_conversion_goals.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.custom_conversion_goals import draft_assign_custom_conversion_goal as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        custom_conversion_goal_id=custom_conversion_goal_id,
    )


@_tool(
    title="Draft clearing a custom conversion goal",
    annotations=_WRITE,
    tags={"ads"},
)
@_safe
def draft_clear_custom_conversion_goal(
    campaign_id: str,
    customer_id: str = "",
) -> dict:
    """Put a campaign back on the account-level goals — returns a PREVIEW.

    Sets goal_config_level=CUSTOMER and clears the custom goal: the rollback for
    draft_assign_custom_conversion_goal. The account-level goals themselves are
    not touched.

    The returned plan_id is applied with confirm_and_apply.

    Args:
        campaign_id: Numeric campaign ID to reset.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.custom_conversion_goals import draft_clear_custom_conversion_goal as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
    )


@_tool(title="Draft negative keywords", annotations=_WRITE, tags={"ads"})
@_safe
def add_negative_keywords(
    campaign_id: str,
    keywords: _StrList,
    customer_id: str = "",
    match_type: str = "EXACT",
) -> dict:
    """Draft negative keyword additions — returns a PREVIEW.

    Negative keywords prevent your ads from showing for irrelevant searches.
    They are added at campaign level. Returns a preview with a plan_id; nothing
    changes until confirm_and_apply applies it.

    Args:
        campaign_id: Numeric ID of the campaign that gets the negatives.
        keywords: Negative keyword texts; at least one is required. All share
            the same match_type.
        customer_id: Google Ads customer ID (digits, e.g. "1234567890"). Empty
            uses the configured default account.
        match_type: "EXACT" (default), "PHRASE", or "BROAD".
    """
    from adloop.ads.write import add_negative_keywords as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        keywords=keywords,
        match_type=match_type,
    )


@_tool(title="Draft negative locations", annotations=_WRITE, tags={"ads"})
@_safe
def add_negative_locations(
    campaign_id: str,
    geo_target_ids: _StrList,
    customer_id: str = "",
) -> dict:
    """Draft negative geo location additions — returns a PREVIEW.

    Excludes cities/regions from a campaign while keeping broader positive
    targets such as State of Sao Paulo. Returns a preview with a plan_id;
    nothing changes until confirm_and_apply applies it.

    Args:
        campaign_id: Numeric ID of the campaign to add the location exclusions to.
        geo_target_ids: Numeric Google geo target constant IDs to exclude (e.g.
            "1001773"). Duplicates are collapsed; non-numeric IDs are rejected.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.write import add_negative_locations as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        geo_target_ids=geo_target_ids,
    )


@_tool(
    title="Draft a shared negative keyword list",
    annotations=_WRITE,
    tags={"ads"},
)
@_safe
def propose_negative_keyword_list(
    campaign_id: str,
    list_name: str,
    keywords: _StrList,
    customer_id: str = "",
    match_type: str = "EXACT",
) -> dict:
    """Draft a shared negative keyword list and attach it to a campaign — returns a PREVIEW.

    Creates a reusable negative keyword list (shared set) that can later be
    applied to multiple campaigns, whereas add_negative_keywords adds negatives
    directly to one campaign. Returns a preview with a plan_id; nothing changes
    until confirm_and_apply applies it.

    Args:
        campaign_id: Numeric ID of the campaign the new list is attached to.
        list_name: Name of the new shared negative keyword list.
        keywords: Negative keyword texts to put in the list (at least one).
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
        match_type: Match type applied to every keyword: "EXACT" (default),
            "PHRASE", or "BROAD" (case-insensitive).
    """
    from adloop.ads.write import propose_negative_keyword_list as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        list_name=list_name,
        keywords=keywords,
        match_type=match_type,
    )


@_tool(
    title="Draft additions to a negative keyword list",
    annotations=_WRITE,
    tags={"ads"},
)
@_safe
def add_to_negative_keyword_list(
    shared_set_id: str,
    keywords: _StrList,
    customer_id: str = "",
    match_type: str = "EXACT",
) -> dict:
    """Append keywords to an EXISTING shared negative keyword list — returns a PREVIEW.

    Adds terms to a list that already exists (propose_negative_keyword_list
    creates a new list instead); get_negative_keyword_list_keywords shows the
    terms already in a list. Returns a preview with a plan_id; nothing changes
    until confirm_and_apply applies it.

    Args:
        shared_set_id: Numeric ID of the list (shared_set.id from
            get_negative_keyword_lists).
        keywords: Keyword strings to append. Blank entries are dropped and
            duplicates in the input list are collapsed (case-insensitive).
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
        match_type: Match type applied to every keyword: "EXACT" (default),
            "PHRASE", or "BROAD" (case-insensitive).
    """
    from adloop.ads.write import add_to_negative_keyword_list as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        shared_set_id=shared_set_id,
        keywords=keywords,
        match_type=match_type,
    )


@_tool(title="Draft attaching a shared set", annotations=_WRITE, tags={"ads"})
@_safe
def attach_shared_set_to_campaigns(
    shared_set_id: str,
    campaign_ids: _StrList,
    customer_id: str = "",
) -> dict:
    """Attach an existing shared set to one or more campaigns — returns a PREVIEW.

    Creates CampaignSharedSet linkages so the campaigns inherit the shared
    set's criteria (e.g. negative keywords). Most commonly used to attach a
    shared negative keyword list to newly-built campaigns;
    get_negative_keyword_list_campaigns lists existing attachments. Returns a
    preview with a plan_id; nothing changes until confirm_and_apply applies it.

    Args:
        shared_set_id: Numeric ID of the shared set (from
            get_negative_keyword_lists).
        campaign_ids: Numeric campaign IDs to attach the set to (at least one).
            Blank entries are dropped and duplicates collapsed.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.write import attach_shared_set_to_campaigns as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        shared_set_id=shared_set_id,
        campaign_ids=campaign_ids,
    )


@_tool(title="Draft detaching a shared set", annotations=_WRITE, tags={"ads"})
@_safe
def detach_shared_set_from_campaigns(
    shared_set_id: str,
    campaign_ids: _StrList,
    customer_id: str = "",
) -> dict:
    """Detach a shared set from one or more campaigns — returns a PREVIEW.

    Removes CampaignSharedSet linkages so the campaigns no longer inherit the
    shared set's criteria. The shared set itself is unchanged; only the
    per-campaign attachment is removed. get_negative_keyword_list_campaigns
    lists the existing attachments. Returns a preview with a plan_id; nothing
    changes until confirm_and_apply applies it.

    Args:
        shared_set_id: Numeric ID of the shared set (from
            get_negative_keyword_lists).
        campaign_ids: Numeric campaign IDs to detach the set from (at least one).
            Blank entries are dropped and duplicates collapsed.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.write import detach_shared_set_from_campaigns as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        shared_set_id=shared_set_id,
        campaign_ids=campaign_ids,
    )


@_tool(title="AI Max settings", annotations=_READONLY, tags={"ads"})
@_safe
def get_ai_max_settings(
    campaign_id: str = "",
    customer_id: str = "",
) -> dict:
    """Read the AI Max controls of Search campaigns, per campaign and ad group.

    Returns for every campaign: id, name, status, advertising channel type,
    campaign.ai_max_setting.enable_ai_max, campaign.ai_max_setting.bundling_required
    (output only) and the full campaign.asset_automation_settings list. Each
    campaign also carries its non-REMOVED ad groups with
    ad_group.ai_max_ad_group_setting.disable_search_term_matching.

    Shows the current state ahead of draft_ai_max_settings, and what the
    account actually looks like after confirm_and_apply.

    Args:
        campaign_id: Numeric campaign ID. When omitted, every non-removed
            Search campaign in the account is listed.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.ai_max import get_ai_max_settings as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
    )


@_tool(title="Campaign settings", annotations=_READONLY, tags={"ads"})
@_safe
def get_campaign_settings(
    campaign_id: str = "",
    customer_id: str = "",
) -> dict:
    """Read every setting that decides how far a Search campaign reaches, in one call.

    Returns one flat record per campaign: status, bidding strategy and its
    target or CPC ceiling, daily budget and whether it is shared, the Google
    Search / search partner / Display network flags, where it shows
    (`locations`, `excluded_locations`, `radius_targets` with the point Google
    found for an address, `location_groups` for areas around the business's
    own locations), the location option
    (positive_geo_target_type) and its negative counterpart, campaign-level
    broad match (keyword_match_type), the tracking template, final URL suffix
    and custom parameters, and the AI Max state get_ai_max_settings reports
    (enable_ai_max, asset automation per type). Money is in the account
    currency (`currency`).

    Each campaign lists its `widening_settings`: no location at all (it serves
    worldwide), search partners or Display on,
    a presence-or-interest location option, broad match on, AI Max on, an
    automation opted in. `insights[]` names the campaigns that have any. Made
    for recurring audits: the same call every week diffs cleanly.

    Args:
        campaign_id: Numeric campaign ID of a Search campaign. When omitted,
            every non-removed Search campaign in the account is listed.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.campaign_settings import get_campaign_settings as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
    )


@_tool(title="Draft AI Max settings", annotations=_WRITE, tags={"ads"})
@_safe
def draft_ai_max_settings(
    campaign_id: str,
    enable_ai_max: bool | None = None,
    disable_search_term_matching: bool | None = None,
    ad_group_ids: _StrList = [],  # noqa: B006
    include_paused_ad_groups: bool = True,
    text_asset_automation: str = "UNCHANGED",
    final_url_expansion: str = "UNCHANGED",
    customer_id: str = "",
) -> dict:
    """Draft AI Max controls for a Search campaign — returns a PREVIEW.

    AI Max is the container that makes brand exclusions usable in Search:
    Google rejects a brand list on a plain Search campaign ("For search
    advertising channel, brand lists can only be applied to exclusive
    targeting, broad match campaigns for inclusive targeting or PMax generated
    campaigns"). Turning AI Max on while leaving its automations running is the
    trap, so both belong to the same plan. An automation the caller never mentioned is
    refused outright (the plan says which switch to pass); one named explicitly
    (disable_search_term_matching=False, text_asset_automation="OPTED_IN") is
    planned with requires_double_confirm=True, because switching to AI Max with
    its automations is a real configuration some accounts want.

    Reads the campaign and its ad groups first, so the preview names concrete
    ad groups and shows current values per knob. Returns a preview with a
    plan_id; nothing is written until confirm_and_apply runs.

    Args:
        campaign_id: Numeric ID of the Search campaign to prepare.
        enable_ai_max: Value for campaign.ai_max_setting.enable_ai_max. When
            omitted, it stays untouched.
        disable_search_term_matching: Value for
            ad_group.ai_max_ad_group_setting.disable_search_term_matching on the
            selected ad groups. When omitted, they stay untouched.
        ad_group_ids: Explicit ad group IDs. Empty means every non-removed ad
            group of the campaign.
        include_paused_ad_groups: Default true — paused groups are set as well,
            so re-enabling one later cannot silently restore search term
            matching. REMOVED ad groups are never touched.
        text_asset_automation: OPTED_IN, OPTED_OUT or UNCHANGED (default) for
            TEXT_ASSET_AUTOMATION.
        final_url_expansion: OPTED_IN, OPTED_OUT or UNCHANGED (default) for
            FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION (the v25 field name for
            final URL expansion).
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.write import draft_ai_max_settings as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        enable_ai_max=enable_ai_max,
        disable_search_term_matching=disable_search_term_matching,
        ad_group_ids=ad_group_ids or None,
        include_paused_ad_groups=include_paused_ad_groups,
        text_asset_automation=text_asset_automation,
        final_url_expansion=final_url_expansion,
    )


@_tool(
    title="Prepare a campaign for brand exclusions",
    annotations=_WRITE,
    tags={"ads"},
)

@_safe
def draft_prepare_brand_exclusions(
    campaign_id: str,
    include_paused_ad_groups: bool = True,
    customer_id: str = "",
) -> dict:
    """Draft the safe standard state for brand exclusions — returns a PREVIEW.

    Exactly one combination, nothing else: enable_ai_max = true,
    disable_search_term_matching = true (all non-removed ad groups),
    TEXT_ASSET_AUTOMATION = OPTED_OUT and
    FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION = OPTED_OUT.

    No bidding, keyword, match type, ad, URL or budget change, and no brand list
    is attached — attaching stays a separate step with propose_brand_list /
    attach_brand_list_to_campaigns once this state is verified in the account.

    Returns a preview with a plan_id (purpose brand_exclusions); nothing changes
    until confirm_and_apply applies it.

    Args:
        campaign_id: Numeric ID of the Search campaign to prepare.
        include_paused_ad_groups: Default true — paused ad groups are set too,
            so re-enabling one later cannot silently restore search term
            matching.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.write import draft_prepare_brand_exclusions as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        include_paused_ad_groups=include_paused_ad_groups,
    )

@_tool(title="Draft demographic targeting", annotations=_WRITE, tags={"ads"})
@_safe
def draft_demographic_targeting(
    customer_id: str = "",
    ad_group_id: str = "",
    campaign_id: str = "",
    # noqa: B006. Using
    # `_StrList = []` produces a flat `{"type": "array", "default": []}`
    # schema that naive MCP clients handle; `_StrListOpt = None` would
    # produce an `anyOf: [array, null]` form that some clients ignore.
    age_ranges: _StrList = [],  # noqa: B006
    genders: _StrList = [],  # noqa: B006
    parental_statuses: _StrList = [],  # noqa: B006
    income_ranges: _StrList = [],  # noqa: B006
    negative: bool = True,
) -> dict:
    """Draft demographic targeting (age/gender/parental status/income) — returns a PREVIEW.

    By default, Google Ads serves to all demographic segments. This tool adds
    criteria that EXCLUDE a segment (negative=True, default) or NARROW
    targeting to it (negative=False — uncommon). Takes exactly one of
    ad_group_id or campaign_id, and at least one of the four demographic lists
    must contain a value.

    Returns a preview with a plan_id, plus warnings when the change narrows
    targeting, excludes 'undetermined' users, or excludes nearly a whole
    dimension; nothing changes until confirm_and_apply applies it.

    Args:
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
        ad_group_id: Numeric ad group ID to add the criteria to. Mutually
            exclusive with campaign_id.
        campaign_id: Numeric campaign ID to add the criteria to. Mutually
            exclusive with ad_group_id; campaign-level criteria can only be
            exclusions (negative=True).
        age_ranges: Age buckets '18-24', '25-34', '35-44', '45-54', '55-64',
            '65+', 'undetermined' (or canonical names such as AGE_RANGE_18_24).
            Google's buckets are FIXED — 'Exclude 23-35' has no exact mapping
            and needs a choice of buckets.
        genders: 'female', 'male', 'undetermined'.
        parental_statuses: 'parent', 'not_a_parent', 'undetermined'.
        income_ranges: PERCENTILES (not currency): 'top-10', '11-20', '21-30',
            '31-40', '41-50', 'lower-50', 'undetermined'. Available in select
            countries only (US, AU, JP, etc.).
        negative: True (default) excludes the listed segments; False adds
            positive criteria that narrow an ad group's targeting to them.
    """
    from adloop.ads.write import draft_demographic_targeting as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        ad_group_id=ad_group_id,
        campaign_id=campaign_id,
        age_ranges=age_ranges,
        genders=genders,
        parental_statuses=parental_statuses,
        income_ranges=income_ranges,
        negative=negative,
    )


@_tool(title="Draft ad group changes", annotations=_WRITE, tags={"ads"})
@_safe
def update_ad_group(
    ad_group_id: str,
    customer_id: str = "",
    ad_group_name: str = "",
    max_cpc: float = 0,
) -> dict:
    """Draft an ad group update for name and/or manual CPC bid — returns a PREVIEW.

    A bid change applies only when the campaign uses MANUAL_CPC: automated
    bidding strategies ignore ad-group CPC bids, so such a change is refused
    (for Maximize Clicks the campaign cpc_bid_ceiling, set through
    update_campaign, is the active constraint). Bid increases above the
    configured safety.max_bid_increase_pct are refused. Returns a preview with
    a plan_id; nothing changes until confirm_and_apply applies it.

    Args:
        ad_group_id: Numeric ID of the ad group to update.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
        ad_group_name: New ad group name. Empty leaves the name unchanged.
        max_cpc: New maximum CPC bid in the account's currency (an amount, not
            micros). 0 leaves the bid unchanged; negative values are rejected.
            At least one of ad_group_name or max_cpc is required.
    """
    from adloop.ads.write import update_ad_group as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        ad_group_id=ad_group_id,
        ad_group_name=ad_group_name,
        max_cpc=max_cpc,
    )


@_tool(title="Draft callouts", annotations=_WRITE, tags={"ads"})
@_safe
def draft_callouts(
    callouts: _StrList,
    campaign_id: str = "",
    ad_group_id: str = "",
    scope: str = "",
    customer_id: str = "",
    start_date: str = "",
    end_date: str = "",
) -> dict:
    """Draft callout assets for an ad group, a campaign or the account — returns a PREVIEW.

    Creates callout assets and links them where the id points: ad_group_id
    links to that ad group, campaign_id to that campaign. Account-wide
    linking (every campaign without callouts of its own) needs
    scope="account" and no id. Returns a preview with a plan_id; nothing
    changes until confirm_and_apply applies it.

    Args:
        callouts: Callout texts (at least one), each non-empty and at most 25
            characters after trimming.
        campaign_id: Numeric ID of the campaign to link the callouts to.
        ad_group_id: Numeric ID of the ad group to link them to, instead of a
            campaign.
        scope: Empty (follows the id), "campaign", "ad_group" or "account".
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
        start_date: First day the callouts show, YYYY-MM-DD. Empty: from now.
        end_date: Last day the callouts show, YYYY-MM-DD, so seasonal callouts
            switch off by themselves. Empty: no end.
    """
    from adloop.ads.assets import draft_callouts as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        ad_group_id=ad_group_id,
        scope=scope,
        callouts=callouts,
        start_date=start_date,
        end_date=end_date,
    )


@_tool(title="Draft structured snippets", annotations=_WRITE, tags={"ads"})
@_safe
def draft_structured_snippets(
    snippets: _DictList,
    campaign_id: str = "",
    ad_group_id: str = "",
    scope: str = "",
    customer_id: str = "",
) -> dict:
    """Draft structured snippet assets for an ad group, a campaign or the account — returns a PREVIEW.

    Creates structured snippet assets and links them where the id points:
    ad_group_id links to that ad group, campaign_id to that campaign.
    Account-wide linking needs scope="account" and no id. Returns a preview
    with a plan_id; nothing changes until confirm_and_apply applies it.

    Args:
        snippets: At least one dict with "header" and "values". header is one of
            Google's snippet headers, in the language of the values: Amenities,
            Brands, Courses, Degree programs, Destinations, Featured Hotels,
            Insurance coverage, Models, Neighborhoods, Services, Shows, Styles,
            Types, or Google's translation of one (German: Typen, Marken,
            Dienstleistungen, Modelle, Kurse, ...; case does not matter).
            values is a list of 3-10 non-empty strings, each at most 25
            characters.
        campaign_id: Numeric ID of the campaign to link the snippets to.
        ad_group_id: Numeric ID of the ad group to link them to, instead of a
            campaign.
        scope: Empty (follows the id), "campaign", "ad_group" or "account".
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.assets import draft_structured_snippets as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        ad_group_id=ad_group_id,
        scope=scope,
        snippets=snippets,
    )


@_tool(title="Draft a call asset", annotations=_WRITE, tags={"ads"})
@_safe
def draft_call_asset(
    phone_number: str,
    country_code: str,
    campaign_id: str = "",
    ad_group_id: str = "",
    scope: str = "",
    call_conversion_action_id: str = "",
    ad_schedule: _DictList = [],  # noqa: B006
    customer_id: str = "",
) -> dict:
    """Draft a call asset (a phone number shown with the ads) — returns a PREVIEW.

    Creates the call asset and links it where the id points: ad_group_id
    links to that ad group, campaign_id to that campaign. Account-wide
    linking needs scope="account" and no id. Google reviews the number
    before it serves. Returns a preview with a plan_id.

    Args:
        phone_number: The number, national ("030 1234567", "(916) 555-0142")
            or international ("+49 30 1234567"). Normalised to E.164.
        country_code: ISO 3166-1 alpha-2 country of the number ("DE", "US").
            Required; it decides how a national number is read and must
            match the country code of an international one.
        campaign_id: Numeric ID of the campaign to link the number to.
        ad_group_id: Numeric ID of the ad group to link it to, instead of a
            campaign.
        scope: Empty (follows the id), "campaign", "ad_group" or "account".
        call_conversion_action_id: Numeric ID of the conversion action that
            counts calls from this number. Empty keeps the account's call
            conversion setting.
        ad_schedule: Optional windows when the number shows, each
            {day_of_week: MONDAY..SUNDAY, start_hour: 0-23, end_hour: 0-24,
            start_minute/end_minute: 0, 15, 30 or 45}. Hours are in the
            account time zone.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.assets import draft_call_asset as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        phone_number=phone_number,
        country_code=country_code,
        campaign_id=campaign_id,
        ad_group_id=ad_group_id,
        scope=scope,
        call_conversion_action_id=call_conversion_action_id,
        ad_schedule=ad_schedule,
    )


@_tool(title="Draft a call asset edit", annotations=_WRITE, tags={"ads"})
@_safe
def update_call_asset(
    asset_id: str,
    phone_number: str = "",
    country_code: str = "",
    call_conversion_action_id: str = "",
    call_conversion_reporting_state: str = "",
    ad_schedule: _DictList = [],  # noqa: B006
    clear_ad_schedule: bool = False,
    customer_id: str = "",
) -> dict:
    """Draft changing a call asset in place — returns a PREVIEW.

    Only the fields passed change. The asset keeps its ID and its links, so
    the change shows everywhere it is linked. The preview shows the current
    values and pins them; an edit in Google Ads before the apply stops it.

    Args:
        asset_id: Numeric ID of the CALL asset.
        phone_number: New number, national or international; needs
            country_code.
        country_code: ISO 3166-1 alpha-2 country of the new number. Required
            with phone_number, and only accepted together with it.
        call_conversion_action_id: Numeric ID of the conversion action that
            counts calls; sets USE_RESOURCE_LEVEL_CALL_CONVERSION_ACTION.
        call_conversion_reporting_state: DISABLED,
            USE_ACCOUNT_LEVEL_CALL_CONVERSION_ACTION or
            USE_RESOURCE_LEVEL_CALL_CONVERSION_ACTION.
        ad_schedule: Windows that replace the number's whole schedule (same
            shape as draft_call_asset). Empty leaves the schedule as it is.
        clear_ad_schedule: True removes the schedule, so the number shows at
            all hours.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.assets import update_call_asset as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        asset_id=asset_id,
        phone_number=phone_number,
        country_code=country_code,
        call_conversion_action_id=call_conversion_action_id,
        call_conversion_reporting_state=call_conversion_reporting_state,
        ad_schedule=ad_schedule,
        clear_ad_schedule=clear_ad_schedule,
    )


@_tool(title="Draft a campaign ad schedule", annotations=_WRITE, tags={"ads"})
@_safe
def add_ad_schedule(
    campaign_id: str,
    schedule: _DictList,
    customer_id: str = "",
) -> dict:
    """Draft ad schedule windows for a campaign — returns a PREVIEW.

    Adds the windows; existing ones stay. The preview lists the current
    windows (each with the remove_id that remove_entity takes as a
    campaign_criterion) and the account time zone the hours are in.
    Overlapping windows and more than six a day are refused. A campaign
    without any window serves at all hours, so its first windows restrict it
    to them: that preview needs a double confirmation.

    Args:
        campaign_id: Numeric ID of the campaign.
        schedule: Windows to add, each {day_of_week: MONDAY..SUNDAY,
            start_hour: 0-23, end_hour: 0-24, start_minute/end_minute: 0, 15,
            30 or 45 (default 0)}. Whole numbers only. Hours are in the
            account time zone.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.assets import add_ad_schedule as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        schedule=schedule,
    )


@_tool(title="Draft a promotion asset", annotations=_WRITE, tags={"ads"})
@_safe
def draft_promotion(
    promotion_target: str,
    final_url: str,
    language_code: str,
    money_off: float = 0,
    percent_off: float = 0,
    campaign_id: str = "",
    ad_group_id: str = "",
    scope: str = "",
    currency_code: str = "",
    promotion_code: str = "",
    orders_over_amount: float = 0,
    occasion: str = "",
    discount_modifier: str = "",
    start_date: str = "",
    end_date: str = "",
    redemption_start_date: str = "",
    redemption_end_date: str = "",
    ad_schedule: _DictList = [],  # noqa: B006
    customer_id: str = "",
) -> dict:
    """Draft a promotion asset ("20% off winter tyres") — returns a PREVIEW.

    Creates the promotion and links it where the id points: ad_group_id
    links to that ad group, campaign_id to that campaign. Account-wide
    linking needs scope="account" and no id. The final_url is checked for
    reachability. Returns a preview with a plan_id.

    Args:
        promotion_target: What the promotion is for, shown in the ad (at
            most 20 characters).
        final_url: Landing page of the promotion.
        language_code: Language of the promotion's text ("de", "en").
            Required: Google shows the promotion in that language.
        money_off: Fixed discount, in the account currency unless
            currency_code says otherwise. Pass this or percent_off.
        percent_off: Percentage discount, greater than 0 and at most 100
            (15.5 for 15.5%). Pass this or money_off.
        campaign_id: Numeric ID of the campaign to link the promotion to.
        ad_group_id: Numeric ID of the ad group to link it to, instead of a
            campaign.
        scope: Empty (follows the id), "campaign", "ad_group" or "account".
        currency_code: ISO 4217 code for money_off and orders_over_amount.
            Empty uses the account currency (shown in the preview).
        promotion_code: Optional coupon code (at most 15 characters). Pass
            this or orders_over_amount, not both.
        orders_over_amount: Optional minimum order value that unlocks the
            promotion.
        occasion: Optional occasion such as BLACK_FRIDAY, CHRISTMAS or
            SUMMER_SALE.
        discount_modifier: "UP_TO" shows "Up to 20% off"; empty for none.
        start_date: First day the promotion shows, YYYY-MM-DD.
        end_date: Last day the promotion shows, YYYY-MM-DD.
        redemption_start_date: First day the offer can be redeemed, YYYY-MM-DD.
        redemption_end_date: Last day the offer can be redeemed, YYYY-MM-DD.
        ad_schedule: Optional windows when the promotion shows, each
            {day_of_week: MONDAY..SUNDAY, start_hour: 0-23, end_hour: 0-24,
            start_minute/end_minute: 0, 15, 30 or 45}. Hours are in the
            account time zone.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.assets import draft_promotion as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        ad_group_id=ad_group_id,
        scope=scope,
        language_code=language_code,
        currency_code=currency_code,
        promotion_target=promotion_target,
        final_url=final_url,
        money_off=money_off,
        percent_off=percent_off,
        promotion_code=promotion_code,
        orders_over_amount=orders_over_amount,
        occasion=occasion,
        discount_modifier=discount_modifier,
        start_date=start_date,
        end_date=end_date,
        redemption_start_date=redemption_start_date,
        redemption_end_date=redemption_end_date,
        ad_schedule=ad_schedule,
    )


@_tool(title="Draft a promotion edit", annotations=_WRITE, tags={"ads"})
@_safe
def update_promotion(
    asset_id: str,
    promotion_target: str = "",
    final_url: str = "",
    money_off: float = 0,
    percent_off: float = 0,
    currency_code: str = "",
    promotion_code: str = "",
    orders_over_amount: float = 0,
    occasion: str = "",
    discount_modifier: str = "",
    language_code: str = "",
    start_date: str = "",
    end_date: str = "",
    redemption_start_date: str = "",
    redemption_end_date: str = "",
    clear_fields: _StrList = [],  # noqa: B006
    ad_schedule: _DictList = [],  # noqa: B006
    customer_id: str = "",
) -> dict:
    """Draft changing a promotion asset in place — returns a PREVIEW.

    Only the fields passed change; everything else stays as it is. The
    asset keeps its ID and history, and the change shows everywhere it is
    linked. Passing money_off replaces a percent_off (and the other way
    round); passing promotion_code replaces an orders_over_amount (and the
    other way round). The preview shows old and new values; an edit in
    Google Ads before the apply stops it.

    Args:
        asset_id: Numeric ID of the PROMOTION asset.
        promotion_target: New target text, at most 20 characters.
        final_url: New landing page; must be reachable.
        money_off: New fixed discount.
        percent_off: New percentage discount, at most 100.
        currency_code: ISO 4217 code for the amounts. Empty keeps the
            promotion's currency (or uses the account currency).
        promotion_code: New coupon code, at most 15 characters.
        orders_over_amount: New minimum order value.
        occasion: New occasion such as BLACK_FRIDAY.
        discount_modifier: "UP_TO", or clear it with clear_fields.
        language_code: New language of the promotion's text.
        start_date: First day the promotion shows, YYYY-MM-DD.
        end_date: Last day the promotion shows, YYYY-MM-DD.
        redemption_start_date: First day the offer can be redeemed, YYYY-MM-DD.
        redemption_end_date: Last day the offer can be redeemed, YYYY-MM-DD.
        clear_fields: Optional fields to remove: promotion_code,
            orders_over_amount, occasion, discount_modifier, start_date,
            end_date, redemption_start_date, redemption_end_date,
            ad_schedule.
        ad_schedule: Windows that replace the promotion's whole schedule (same
            shape as draft_promotion). Empty leaves the schedule as it is.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.assets import update_promotion as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        asset_id=asset_id,
        language_code=language_code,
        currency_code=currency_code,
        clear_fields=clear_fields,
        ad_schedule=ad_schedule,
        promotion_target=promotion_target,
        final_url=final_url,
        money_off=money_off,
        percent_off=percent_off,
        promotion_code=promotion_code,
        orders_over_amount=orders_over_amount,
        occasion=occasion,
        discount_modifier=discount_modifier,
        start_date=start_date,
        end_date=end_date,
        redemption_start_date=redemption_start_date,
        redemption_end_date=redemption_end_date,
    )


@_tool(title="Draft a price asset", annotations=_WRITE, tags={"ads"})
@_safe
def draft_price_asset(
    offerings: _DictList,
    price_type: str,
    language_code: str,
    campaign_id: str = "",
    ad_group_id: str = "",
    scope: str = "",
    price_qualifier: str = "",
    currency_code: str = "",
    customer_id: str = "",
) -> dict:
    """Draft a price asset (the row of prices under an ad) — returns a PREVIEW.

    Creates a price asset with 3-8 offerings and links it where the id
    points: ad_group_id links to that ad group, campaign_id to that
    campaign. Account-wide linking needs scope="account" and no id. Every
    offering URL is checked for reachability. Google disapproves prices that
    differ from the landing page. Returns a preview with a plan_id.

    Args:
        offerings: 3-8 dicts, each with header and description (at most 25
            characters each, headers unique), price (greater than 0),
            final_url, and optional final_mobile_url and unit (PER_HOUR,
            PER_DAY, PER_WEEK, PER_MONTH, PER_YEAR, PER_NIGHT).
        price_type: SERVICES, BRANDS, EVENTS, LOCATIONS, NEIGHBORHOODS,
            PRODUCT_CATEGORIES, PRODUCT_TIERS, SERVICE_CATEGORIES or
            SERVICE_TIERS.
        language_code: Language of the offerings' text ("de", "en").
            Required.
        campaign_id: Numeric ID of the campaign to link the prices to.
        ad_group_id: Numeric ID of the ad group to link them to, instead of
            a campaign.
        scope: Empty (follows the id), "campaign", "ad_group" or "account".
        price_qualifier: FROM ("From 49 EUR"), UP_TO or AVERAGE; empty for
            none.
        currency_code: ISO 4217 code of the prices. Empty uses the account
            currency (shown in the preview).
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.assets import draft_price_asset as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        ad_group_id=ad_group_id,
        scope=scope,
        price_type=price_type,
        price_qualifier=price_qualifier,
        language_code=language_code,
        currency_code=currency_code,
        offerings=offerings,
    )


@_tool(title="Draft a business name asset", annotations=_WRITE, tags={"ads"})
@_safe
def draft_business_name_asset(
    business_name: str,
    campaign_id: str = "",
    scope: str = "",
    customer_id: str = "",
) -> dict:
    """Draft a business name asset for a campaign or the account — returns a PREVIEW.

    Creates a text asset and links it as the business name shown with the
    ads. Google links business names at campaign or account level only.
    Account-wide needs scope="account" and no campaign_id. Returns a preview
    with a plan_id.

    Args:
        business_name: The name, at most 25 characters.
        campaign_id: Numeric ID of the campaign to link it to.
        scope: Empty (campaign, from campaign_id), "campaign" or "account".
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.assets import draft_business_name_asset as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        business_name=business_name,
        campaign_id=campaign_id,
        scope=scope,
    )


@_tool(title="Draft account-level asset links", annotations=_WRITE, tags={"ads"})
@_safe
def link_asset_to_customer(
    links: _DictList,
    customer_id: str = "",
) -> dict:
    """Draft linking existing assets at account level — returns a PREVIEW.

    Account-level assets serve on every eligible campaign that has no asset
    of the same type linked at campaign or ad-group level. Each asset is
    checked to exist and to match its field type. Returns a preview with a
    plan_id.

    Args:
        links: Dicts with "asset_id" (numeric) and "field_type", one of
            BUSINESS_NAME, BUSINESS_LOGO, CALL, CALLOUT, HOTEL_CALLOUT,
            MOBILE_APP, PRICE, PROMOTION, SITELINK, STRUCTURED_SNIPPET.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.assets import link_asset_to_customer as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        links=links,
    )


@_tool(title="Draft asset links", annotations=_WRITE, tags={"ads"})
@_safe
def draft_asset_links(
    asset_ids: _StrList,
    campaign_ids: _StrListOpt = None,
    ad_group_ids: _StrListOpt = None,
    customer_id: str = "",
) -> dict:
    """Draft linking existing assets to campaigns or ad groups — returns a PREVIEW.

    For a phone number, sitelink, callout, structured snippet, price or
    promotion that is already in the account: links it instead of creating a
    copy. Every asset is linked to every campaign (or ad group) given; links
    that exist are left alone and named. The preview shows what each asset
    says and warns about assets of the same type linked further up, which
    may stop showing there. Returns a plan_id; nothing changes until
    confirm_and_apply applies it, in one request.

    For the whole account use link_asset_to_customer. Undo with
    remove_entity(entity_type="campaign_asset", entity_id="<campaign id>~<asset
    id>~<TYPE>"), or "ad_group_asset" with the ad group's ID.

    Changes assets through the Google Ads API:
    https://developers.google.com/google-ads/api/docs/start

    Args:
        asset_ids: Numeric IDs of existing assets. Find them with run_gaql:
            "SELECT asset.id, asset.type, asset.call_asset.phone_number FROM
            asset WHERE asset.type = 'CALL'" (types CALL, CALLOUT, PRICE,
            PROMOTION, SITELINK, STRUCTURED_SNIPPET).
        campaign_ids: Campaigns to link them to. Pass these or ad_group_ids.
        ad_group_ids: Ad groups to link them to.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.assets import draft_asset_links as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        asset_ids=asset_ids,
        campaign_ids=campaign_ids,
        ad_group_ids=ad_group_ids,
    )


@_tool(title="Draft a callout edit", annotations=_WRITE, tags={"ads"})
@_safe
def update_callout(
    asset_id: str,
    callout_text: str = "",
    customer_id: str = "",
    start_date: str = "",
    end_date: str = "",
    clear_fields: _StrList = [],  # noqa: B006
) -> dict:
    """Draft changing a callout asset in place — returns a PREVIEW.

    Only what is passed changes. The asset keeps its ID and performance
    history, and the change shows everywhere it is linked. The preview pins
    the current values; if someone edits the asset in Google Ads before the
    apply, nothing is sent.

    Args:
        asset_id: Numeric ID of the callout asset.
        callout_text: The new text, at most 25 characters. Empty keeps it.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
        start_date: First day the callout shows, YYYY-MM-DD. Empty keeps it.
        end_date: Last day the callout shows, YYYY-MM-DD. Empty keeps it.
        clear_fields: "start_date" and/or "end_date" to remove that date.
    """
    from adloop.ads.assets import update_callout as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        asset_id=asset_id,
        callout_text=callout_text,
        start_date=start_date,
        end_date=end_date,
        clear_fields=clear_fields,
    )


@_tool(title="Draft a sitelink edit", annotations=_WRITE, tags={"ads"})
@_safe
def update_sitelink(
    asset_id: str,
    link_text: str = "",
    final_url: str = "",
    description1: str = "",
    description2: str = "",
    customer_id: str = "",
    start_date: str = "",
    end_date: str = "",
    clear_fields: _StrList = [],  # noqa: B006
) -> dict:
    """Draft changing a sitelink asset in place — returns a PREVIEW.

    Only the fields passed change; empty fields stay as they are. The asset
    keeps its ID and performance history everywhere it is linked. A new
    final_url is checked for reachability. The preview pins the current
    values; an edit in Google Ads before the apply stops it.

    Args:
        asset_id: Numeric ID of the sitelink asset.
        link_text: New link text, at most 25 characters.
        final_url: New landing page URL; must be reachable.
        description1: New first description line, at most 35 characters.
        description2: New second description line, at most 35 characters.
            Google needs both description lines or neither.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
        start_date: First day the sitelink shows, YYYY-MM-DD. Empty keeps it.
        end_date: Last day the sitelink shows, YYYY-MM-DD. Empty keeps it.
        clear_fields: "start_date" and/or "end_date" to remove that date.
    """
    from adloop.ads.assets import update_sitelink as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        asset_id=asset_id,
        link_text=link_text,
        final_url=final_url,
        description1=description1,
        description2=description2,
        start_date=start_date,
        end_date=end_date,
        clear_fields=clear_fields,
    )


@_tool(title="Draft a structured snippet edit", annotations=_WRITE, tags={"ads"})
@_safe
def update_structured_snippet(
    asset_id: str,
    values: _StrList,
    header: str = "",
    customer_id: str = "",
) -> dict:
    """Draft changing a structured snippet asset in place — returns a PREVIEW.

    Replaces the snippet's values (and header, if given). The asset keeps
    its ID and performance history everywhere it is linked. The preview
    pins the current header and values; an edit in Google Ads before the
    apply stops it.

    Args:
        asset_id: Numeric ID of the structured snippet asset.
        values: The complete new list of 3-10 values, each at most 25
            characters.
        header: New header (English or translated, as in
            draft_structured_snippets); empty keeps the current one as Google
            stores it, whatever its language.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.assets import update_structured_snippet as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        asset_id=asset_id,
        header=header,
        values=values,
    )


@_tool(title="Draft a Demand Gen image ad", annotations=_WRITE, tags={"ads"})
@_safe
def draft_demand_gen_ad(
    ad_group_id: str,
    final_url: str,
    headlines: _StrList,
    descriptions: _StrList,
    business_name: str,
    logo_asset_ids: _StrList,
    marketing_image_asset_ids: _StrList = [],  # noqa: B006
    square_image_asset_ids: _StrList = [],  # noqa: B006
    portrait_image_asset_ids: _StrList = [],  # noqa: B006
    call_to_action: str = "",
    ad_name: str = "",
    generated_videos: bool = False,
    animated_images: bool = False,
    customer_id: str = "",
    tall_portrait_image_asset_ids: _StrList = [],  # noqa: B006
) -> dict:
    """Draft a Demand Gen multi-asset image ad in a Demand Gen ad group — returns a PREVIEW.

    The images and logos must already be in the asset library: upload them
    with draft_library_image_assets and pass the asset ids it returns. The
    draft checks every text length, that the ad group belongs to a Demand Gen
    campaign, that each asset is an image of this account with the ratio its
    slot needs, and that final_url is reachable.
    The ad is created PAUSED. Nothing changes until confirm_and_apply applies
    the plan_id; a dry run has Google validate it.

    Args:
        ad_group_id: Numeric id of the Demand Gen ad group.
        final_url: Landing page. Must be a real, reachable page.
        headlines: 1 to 5 headlines, at most 40 characters each.
        descriptions: 1 to 5 descriptions, at most 90 characters each.
        business_name: Advertiser name shown with the ad, at most 25 characters.
        logo_asset_ids: 1 to 5 square (1:1) logo image asset ids.
        marketing_image_asset_ids: Landscape (1.91:1) image asset ids.
        square_image_asset_ids: Square (1:1) image asset ids. At least one
            landscape or square image is required.
        portrait_image_asset_ids: Portrait (4:5) image asset ids. At most 20
            landscape, square, portrait and tall portrait images in total.
        call_to_action: Optional button text in the ad's language, e.g.
            "Learn more". Empty lets Google choose.
        ad_name: Optional name of the ad in Google Ads.
        generated_videos: Let Google build videos from this ad's images and
            texts and serve them as extra ads. Off by default (Google's own
            default is on).
        animated_images: Same for animated images. Off by default.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
        tall_portrait_image_asset_ids: Tall portrait (9:16) image asset ids,
            in addition to a landscape or square image.
    """
    from adloop.ads.demand_gen import draft_demand_gen_ad as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        ad_group_id=ad_group_id,
        final_url=final_url,
        headlines=headlines,
        descriptions=descriptions,
        business_name=business_name,
        marketing_image_asset_ids=marketing_image_asset_ids,
        square_image_asset_ids=square_image_asset_ids,
        portrait_image_asset_ids=portrait_image_asset_ids,
        logo_asset_ids=logo_asset_ids,
        call_to_action=call_to_action,
        ad_name=ad_name,
        generated_videos=generated_videos,
        animated_images=animated_images,
        tall_portrait_image_asset_ids=tall_portrait_image_asset_ids,
    )


@_tool(title="Draft library image assets", annotations=_WRITE, tags={"ads"})
@_safe
def draft_library_image_assets(
    image_paths: _StrList = [],  # noqa: B006
    image_urls: _StrList = [],  # noqa: B006
    upload_ids: _StrList = [],  # noqa: B006
    customer_id: str = "",
) -> dict:
    """Draft uploading images and logos to the asset library, linked to nothing — returns a PREVIEW.

    Unlike draft_image_assets, the images are not attached to a campaign or
    the account: they only become assets whose ids an ad can use, e.g.
    draft_demand_gen_ad. The preview gives each image's size and ratio class
    (landscape 1.91:1, square 1:1, portrait 4:5, tall_portrait 9:16, other)
    and warns about ratios or sizes Demand Gen does not accept. The applied
    result lists each asset's resource_name and asset_id. A dry run has
    Google validate the upload and returns placeholder ids only.

    Args:
        image_paths: Local PNG/JPEG/GIF files (not on a hosted server).
        image_urls: Public http(s) image links.
        upload_ids: Upload ids (up_...) from upload_images / list_uploads.
        customer_id: Google Ads customer ID (digits, dashes optional).
            Defaults to the configured account.
    """
    from adloop.ads.image_library import draft_library_image_assets as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        image_paths=image_paths,
        image_urls=image_urls,
        upload_ids=upload_ids,
    )



@_tool(title="Draft image assets", annotations=_WRITE, tags={"ads"})
@_safe
def draft_image_assets(
    campaign_id: str = "",
    image_paths: _StrList = [],  # noqa: B006
    image_urls: _StrList = [],  # noqa: B006
    customer_id: str = "",
    upload_ids: _StrList = [],  # noqa: B006
    scope: str = "",
    field_types: _StrListOpt = None,
) -> dict:
    """Draft image assets from local files, public image URLs or uploads — returns a PREVIEW.

    At least one image in total is required across image_paths, image_urls
    and upload_ids.
    Images must be PNG, JPEG or GIF and at most 5120 KB (Google's limit).
    URL images are downloaded now and checked; applying re-downloads them
    and refuses if the image changed since the preview. Returns a preview with
    a plan_id and a per-image summary; nothing changes until confirm_and_apply
    applies it.

    Args:
        campaign_id: Numeric ID of the campaign to attach the images to. Leave
            empty with scope="account".
        image_paths: Local PNG/JPEG/GIF file paths on the machine running
            AdLoop. Not available on a hosted server, where image_urls
            applies instead.
        image_urls: Public http(s) URLs of PNG/JPEG/GIF images. Links to
            private, local or internal addresses are refused.
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
        upload_ids: Ids of images the user uploaded (up_..., from
            upload_images or list_uploads). The way to use an image that has
            no public URL.
        scope: Empty follows campaign_id. "account" links the images
            account-wide, which Google allows for BUSINESS_LOGO only and which
            is never inferred from an empty campaign_id. An account takes one
            business logo: while one is linked, the draft is refused and
            names the link to remove first.
        field_types: One per image, in the order upload_ids, image_paths,
            image_urls: AD_IMAGE (campaign links; the default) or BUSINESS_LOGO
            (campaign or account links). Required with scope="account".
    """
    from adloop.ads.write import draft_image_assets as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        image_paths=image_paths,
        image_urls=image_urls,
        upload_ids=upload_ids,
        scope=scope,
        field_types=field_types,
    )


@_tool(title="Draft pausing an entity", annotations=_WRITE, tags={"ads"})
@_safe
def pause_entity(
    entity_type: str,
    entity_id: str,
    customer_id: str = "",
) -> dict:
    """Draft pausing a campaign, ad group, ad, or keyword — returns a PREVIEW.

    Pausing is reversible with enable_entity. Returns a preview with a plan_id
    (target status PAUSED); nothing changes until confirm_and_apply applies it.

    Args:
        entity_type: "campaign", "ad_group", "ad", "keyword" or
            "asset_group" (Performance Max).
        entity_id: ID in the format for its type. campaign: campaign ID (e.g.
            "12345678"); ad_group: ad group ID (e.g. "12345678"); ad:
            "adGroupId~adId" (e.g. "12345678~987654"; a bare ad ID is resolved
            to its ad group at apply time); keyword: "adGroupId~criterionId"
            (e.g. "12345678~987654").
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.write import pause_entity as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        entity_type=entity_type,
        entity_id=entity_id,
    )


@_tool(title="Draft enabling an entity", annotations=_WRITE, tags={"ads"})
@_safe
def enable_entity(
    entity_type: str,
    entity_id: str,
    customer_id: str = "",
) -> dict:
    """Draft enabling a paused campaign, ad group, ad, or keyword — returns a PREVIEW.

    Returns a preview with a plan_id (target status ENABLED); nothing changes
    until confirm_and_apply applies it.

    Args:
        entity_type: "campaign", "ad_group", "ad", "keyword" or
            "asset_group" (Performance Max).
        entity_id: ID in the format for its type. campaign: campaign ID (e.g.
            "12345678"); ad_group: ad group ID (e.g. "12345678"); ad:
            "adGroupId~adId" (e.g. "12345678~987654"; a bare ad ID is resolved
            to its ad group at apply time); keyword: "adGroupId~criterionId"
            (e.g. "12345678~987654").
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.write import enable_entity as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        entity_type=entity_type,
        entity_id=entity_id,
    )


@_tool(title="Draft removing an entity", annotations=_DESTRUCTIVE, tags={"ads"})
@_safe
def remove_entity(
    entity_type: str,
    entity_id: str,
    customer_id: str = "",
) -> dict:
    """Draft REMOVING an entity — returns a PREVIEW. This is IRREVERSIBLE.

    Removed entities cannot be re-enabled; pause_entity is the reversible way
    to temporarily disable something. Returns a preview with a plan_id and
    requires_double_confirm=true; nothing changes until confirm_and_apply
    applies it.

    Args:
        entity_type: "campaign", "ad_group", "ad", "keyword", "asset_group",
            "negative_keyword", "shared_criterion", "campaign_asset",
            "ad_group_asset", "asset", "customer_asset", "ad_group_criterion", or
            "campaign_criterion".
        entity_id: The resource ID. campaign / ad_group / asset_group / asset: simple numeric
            ID. ad: "adGroupId~adId" (a bare ad ID is resolved to its ad group).
            keyword and ad_group_criterion: "adGroupId~criterionId".
            negative_keyword and campaign_criterion: "campaignId~criterionId"
            (the resource_id field from get_negative_keywords).
            shared_criterion: "sharedSetId~criterionId" (the resource_id field
            from get_negative_keyword_list_keywords). campaign_asset:
            "campaignId~assetId~fieldType". ad_group_asset:
            "adGroupId~assetId~fieldType". customer_asset: "assetId~fieldType".
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
    """
    from adloop.ads.write import remove_entity as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        entity_type=entity_type,
        entity_id=entity_id,
    )


@_tool(title="Draft sitelinks", annotations=_WRITE, tags={"ads"})
@_safe
def draft_sitelinks(
    sitelinks: _DictList,
    campaign_id: str = "",
    customer_id: str = "",
    scope: str = "",
) -> dict:
    """Draft sitelink extensions for a campaign or the account — returns a PREVIEW.

    Sitelinks appear as additional links below your ad, increasing click area
    and directing users to specific pages. Every final_url is fetched and an
    unreachable URL (HTTP 4xx/5xx) blocks the draft. Google recommends at least
    4 sitelinks per campaign; fewer than 2 may not show. Returns a preview with
    a plan_id and any warnings; nothing changes until confirm_and_apply applies
    it.

    Args:
        sitelinks: List of dicts (at least one), each with link_text (str,
            required, max 25 chars) — the clickable text shown; final_url (str,
            required) — destination URL for this sitelink; description1 (str,
            optional, max 35 chars) — first description line; description2
            (str, optional, max 35 chars) — second description line;
            start_date / end_date (str, optional, YYYY-MM-DD) — first and last
            day the sitelink shows, so seasonal links switch off by themselves.
        campaign_id: Numeric ID of the campaign to attach sitelinks to. Leave
            empty with scope="account".
        customer_id: Google Ads customer ID (digits, dashes optional). Defaults to
            the configured account.
        scope: Empty follows campaign_id. "account" links the sitelinks
            account-wide; they serve on every eligible campaign without sitelinks
            of its own. It is never inferred from an empty campaign_id.
    """
    from adloop.ads.write import draft_sitelinks as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        campaign_id=campaign_id,
        sitelinks=sitelinks,
        scope=scope,
    )


@_tool(title="Apply a previewed change", annotations=_DESTRUCTIVE, tags={"core"})
@_safe
def confirm_and_apply(
    plan_id: str,
    dry_run: bool = True,
) -> dict:
    """Execute a previously previewed change.

    IMPORTANT: Defaults to dry_run=True (validate only). Only an explicit
    dry_run=false applies the change to the ad account (Google Ads or Reddit
    Ads — the plan knows which platform it targets).

    Forced dry runs: when real changes are switched off (live changes off
    for the workspace in AdLoop Cloud, or safety.require_dry_run in a
    self-hosted config), dry_run=false is IGNORED and the result is still
    DRY_RUN_SUCCESS, with 'dry_run_forced_by' and 'remediation' fields.
    'remediation' says how the user switches that setting; until it is
    changed, repeated calls with dry_run=false change nothing.

    Two-phase apply: if 'safety.two_phase_apply: true' is set (always on
    for AdLoop Cloud tenants), dry_run=false is REFUSED with status
    DRY_RUN_REQUIRED until this plan_id has completed one dry_run=true
    pass. The sequence is: dry run, review of its result, then the real
    apply.

    Google Ads plans: the dry run sends the exact mutates to Google with
    validate_only=True, so Google checks the change and executes nothing
    (`checks` counts the validated calls). Steps that build on an object an
    earlier step would create cannot be validated and are counted as skipped.

    Reddit plans: Reddit has no validate-only mode, so the dry run re-reads
    the target entity and re-checks the safety caps (returned as `checks`).

    When Google refuses an ad or a keyword for a policy reason, the answer
    lists `policy_findings` (the policy, the words, whether an exception is
    possible) and `policy_next_step`.

    A DRY_RUN_FAILED result means the change does not go through as previewed.
    The real apply fails the same way, unless Google rejected only part of the
    request: then it carries out the rest and reports those operations again.

    Returns a status with the plan_id and operation: DRY_RUN_SUCCESS,
    DRY_RUN_FAILED, DRY_RUN_REQUIRED, BLOCKED, APPLIED, PARTIAL_UPLOAD,
    PARTIAL_APPLY, UNKNOWN_OUTCOME or APPLY_IN_PROGRESS. BLOCKED means the
    operation was added to safety.blocked_operations after the draft: nothing
    ran and the plan stays pending. APPLIED results carry the created or changed resource
    names under 'result'. PARTIAL_UPLOAD belongs to the upload tools: the
    batches it lists are already in the account, so the plan is retired.
    'sent_total', 'accepted_total', 'rejected_total' and 'resume_from_line'
    say how far the upload got and at which CSV line a new draft continues;
    when a batch's fate is unknown, 'unknown_status', 'uncertain_lines' and
    'row_errors' name the rows whose outcome has to be checked first.
    PARTIAL_APPLY and UNKNOWN_OUTCOME come from platforms without
    transactional writes: part of the change is in the account ('created'
    names it), or a create was never answered. The plan is retired; read the
    account back and draft only what is missing. APPLY_IN_PROGRESS means an
    earlier call claimed this plan first, so this call executed nothing.

    Approval cards: in AI apps that show AdLoop's approval card with the
    preview, dry_run=false is REFUSED with status APPROVE_ON_CARD, because
    only the user's click on the card applies the change. Dry runs still
    work. The workspace owner can allow approval in chat as well.

    Confirmation dialogs: in apps that show dialogs instead, dry_run=false
    first asks the user in a dialog. A declined dialog returns NOT_CONFIRMED;
    an app that receives the dialog but never answers it gets
    CONFIRMATION_UNANSWERED on the next call, with the ways out. An answer
    after the dialog expired (one hour) returns CONFIRMATION_EXPIRED:
    nothing was changed, and calling again shows a new dialog.

    Args:
        plan_id: The plan_id returned by a prior draft_*, update_*, add_*,
            pause/enable/remove or other preview tool call. An unknown or
            expired plan_id returns an error.
        dry_run: True (default) validates without changing anything; false
            applies the change for real.
    """
    from adloop.ads.write import confirm_and_apply as _impl
    from adloop.safety.approval import DIALOG_NOTE, chat_apply_refusal, dialog_expected

    if not dry_run:
        refusal = chat_apply_refusal(plan_id)
        if refusal is not None:
            return refusal
    result = _impl(current_config(), plan_id=plan_id, dry_run=dry_run)
    if (dry_run and isinstance(result, dict) and result.get("status") == "DRY_RUN_SUCCESS"
            and dialog_expected(plan_id)):
        result["next_step"] = DIALOG_NOTE
    return result


@_tool(title="Discard a previewed change", annotations=_WRITE, tags={"core"})
@_safe
def discard_change(plan_id: str) -> dict:
    """Discard a previewed change so that nobody can apply it any more.

    Removes AdLoop's own draft and touches no ad account. Use it when the
    user drops a change, when a preview was only a test, and for your own
    earlier draft of the same change after you drafted it again; not for a
    draft the user may still want. Its approval card then shows that the
    change is no longer open. One plan per call.

    Returns DISCARDED, or NOT_PENDING when no such draft is open: it was
    applied, discarded or expired. An applied change is not undone by this.

    Args:
        plan_id: The plan_id of the preview.
    """
    from adloop.safety.approval import discard_plan

    plan_id = plan_id.strip()
    plan = discard_plan(current_config(), plan_id)
    if plan is None:
        return {
            "status": "NOT_PENDING",
            "plan_id": plan_id,
            "message": (
                "There is no open draft with this plan_id: it was applied, discarded or expired. "
                "If it was applied, that change is still in the account."
            ),
        }
    return {
        "status": "DISCARDED",
        "plan_id": plan_id,
        "operation": plan.operation,
        "message": "The draft is gone and nobody can apply it any more. Nothing was changed in the ad account.",
    }


@_tool(
    title="Approve a change on its card",
    annotations=_DESTRUCTIVE,
    tags={"core"},
    meta={"ui": {"resourceUri": CARD_URI, "visibility": ["app"]}},
)
@_safe
def approve_change(
    plan_id: str,
    code: str,
    action: str = "test",
    acknowledged: bool = False,
) -> dict:
    """Run, apply or discard a previewed change from its approval card.

    Called only by the AdLoop approval card when the user clicks a button;
    AI apps keep this tool out of the model's tool list.

    Args:
        plan_id: The plan shown on the card.
        code: The card's approval code for this plan.
        action: "test" (dry run), "apply" (real change) or "discard".
        acknowledged: The user ticked "cannot be undone"; required to apply a
            plan that needs double confirmation.
    """
    from adloop.ads.write import confirm_and_apply as _impl
    from adloop.safety.approval import card_click, code_matches, discard_plan
    from adloop.safety.preview import get_plan

    if action not in {"test", "apply", "discard"}:
        return {"error": "action must be test, apply or discard."}
    plan = get_plan(plan_id)
    if plan is None:
        # Usual, not a failure: the change was applied in the chat, or the card
        # is an old one. The status tells the two apart for whoever counts.
        return {
            "status": "NOT_PENDING",
            "error": f"No pending plan '{plan_id}': it is no longer pending "
            "(applied, discarded or expired).",
        }
    if not code_matches(plan, code):
        return {"error": "This card does not match the change. Draft the change again."}
    config = current_config()
    if action == "discard":
        if discard_plan(config, plan_id) is None:
            return {"status": "NOT_PENDING", "error": f"No pending plan '{plan_id}': it is no longer pending."}
        return {"status": "DISCARDED", "plan_id": plan_id, "operation": plan.operation}
    if action == "apply" and plan.requires_double_confirm and not acknowledged:
        return {
            "error": "This change cannot be undone: tick the confirmation on the "
            "card before applying."
        }
    with card_click():
        return _impl(config, plan_id=plan_id, dry_run=action == "test")


@_tool(
    title="Check whether a card's change is still open",
    annotations=_READONLY,
    tags={"core"},
    meta={"ui": {"resourceUri": CARD_URI, "visibility": ["app"]}},
)
@_safe
def check_card(plan_id: str, code: str) -> dict:
    """Say whether the change on an approval card can still be applied.

    Called only by the AdLoop approval card, so that an older card stops
    offering buttons for a change that was applied or discarded elsewhere;
    AI apps keep this tool out of the model's tool list. Changes nothing.

    Args:
        plan_id: The plan shown on the card.
        code: The card's approval code for this plan.
    """
    from adloop.safety.approval import code_matches
    from adloop.safety.preview import get_plan

    plan = get_plan(plan_id)
    if plan is None:
        return {"status": "NOT_PENDING"}
    if not code_matches(plan, code):
        return {"error": "This card does not match the change. Draft the change again."}
    return {"status": "PENDING"}


@_tool(
    title="Load a picture for the approval card",
    annotations=_READONLY,
    tags={"core"},
    meta={"ui": {"resourceUri": CARD_URI, "visibility": ["app"]}},
)
@_safe
def load_card_picture(plan_id: str, code: str, picture: int = 0, offset: int = 0) -> dict:
    """Load a picture of a previewed change for its approval card.

    Called only by the AdLoop approval card, which shows the ad with its
    picture; AI apps keep this tool out of the model's tool list. Returns the
    picture in parts and changes nothing.

    Args:
        plan_id: The plan shown on the card.
        code: The card's approval code for this plan.
        picture: The picture's number on the card, from 0.
        offset: Where the next part starts (next_offset of the last answer).
    """
    from fastmcp.tools import ToolResult
    from mcp.types import TextContent

    from adloop.safety.approval import code_matches
    from adloop.safety.card_pictures import PictureChangedError, PictureError, load_picture
    from adloop.safety.preview import get_plan

    plan = get_plan(plan_id)
    if plan is None:
        # Usual when an old chat is opened again, so not an error.
        return {"status": "NOT_PENDING"}
    if not code_matches(plan, code):
        return {"error": "This card does not match the change. Draft the change again."}
    try:
        part = load_picture(current_config(), plan, picture, offset)
    except PictureChangedError as exc:
        return {"status": "CHANGED", "message": str(exc)}
    except PictureError as exc:
        return {"status": "UNAVAILABLE", "message": str(exc)}
    # The text names the picture; the bytes travel once, in the structured part.
    return ToolResult(
        content=[TextContent(type="text", text=f"Picture {picture}: {part['mime_type']}, {part['bytes']} bytes")],
        structured_content=part,
    )


# ---------------------------------------------------------------------------
# Image uploads
# ---------------------------------------------------------------------------
# Images without a public URL reach AdLoop through the upload card (apps with
# MCP Apps) or an upload link (hosted, every other app). Tools then take the
# upload id: draft_image_assets(upload_ids=...), draft_microsoft_image_extension(upload_ids=...),
# upload:<id> for Reddit.


@_tool(
    title="Upload images",
    annotations=_READONLY,
    tags={"core"},
    meta={"ui": {"resourceUri": UPLOAD_CARD_URI}},
)
@_safe
def upload_images() -> dict:
    """Let the user upload images (PNG, JPEG, GIF up to 5 MB) for ad assets.

    For images without a public URL, such as a file on the user's computer
    or an image attached in the chat. An attached image cannot reach a tool,
    so the user drops the same file on the card. Apps that show AdLoop's
    cards display an upload card where the user drops the files; the card
    then posts the upload ids into the chat. On AdLoop Cloud in other apps the result
    carries an upload link for the user (or a coding agent, with curl).
    Uploads expire after a day. The ids go into upload_ids of
    draft_image_assets, or as "upload:<id>" into the image fields of
    draft_reddit_ad. Returns the current uploads and how to add more.
    """
    return _upload_tool_result("image")


def _upload_tool_result(kind: str):
    """The upload card (with its code) or the upload link, for ``kind``."""
    from adloop.uploads import upload_instructions

    shows_cards = client_shows_cards()
    result = upload_instructions(shows_cards, kind)
    if not shows_cards:
        return result
    from fastmcp.tools import ToolResult
    from mcp.types import TextContent

    from adloop.safety.approval import UPLOAD_META_KEY, upload_code

    # The card sends this code with every file (see store_image_upload).
    return ToolResult(
        content=[TextContent(type="text", text=json.dumps(result, default=str))],
        structured_content=result,
        meta={UPLOAD_META_KEY: {"code": upload_code()}},
    )


@_tool(
    title="Upload a conversion CSV",
    annotations=_READONLY,
    tags={"ads"},
    meta={"ui": {"resourceUri": UPLOAD_CARD_URI}},
)
@_safe
def upload_conversion_csv() -> dict:
    """Let the user upload a conversion CSV for an offline conversion upload.

    For the CSV behind draft_upload_call_conversions or
    draft_upload_enhanced_conversions_for_leads when the file is not on the
    machine running AdLoop, as on AdLoop Cloud. Apps that show AdLoop's
    cards display an upload card where the user drops the .csv file; the
    card then posts the upload id into the chat. Other apps on AdLoop Cloud
    get an upload link for the user (or a coding agent, with curl). The
    file holds personal data (phone numbers, emails), so it is kept for two
    hours at most and deleted as soon as a draft has read it. Returns the
    CSV uploads waiting to be used and how to add one.
    """
    return _upload_tool_result("csv")


@_tool(
    title="Store an uploaded image",
    annotations=_WRITE,
    tags={"core"},
    meta={"ui": {"resourceUri": UPLOAD_CARD_URI, "visibility": ["app"]}},
)
@_safe
def store_image_upload(name: str, data_base64: str, code: str = "", kind: str = "image") -> dict:
    """Store a file dropped on the AdLoop upload card.

    Called only by the upload card; AI apps keep this tool out of the
    model's tool list. Returns the upload's id, type and size (dimensions
    for images, lines for CSVs).

    Args:
        name: The file name, used for the asset name.
        data_base64: The file content, base64-encoded.
        code: The upload card's code from upload_images or
            upload_conversion_csv.
        kind: "image" (default) or "csv" for a conversion CSV.
    """
    import base64
    import binascii

    from adloop.uploads import UploadError, current_tenant, get_upload_store

    try:
        data = base64.b64decode(data_base64, validate=True)
    except (binascii.Error, ValueError):
        return {"error": "The file did not arrive intact; upload it again."}
    try:
        upload = get_upload_store().put(current_tenant(), name, data, kind=kind)
    except UploadError as exc:
        return {"error": f"{name}: {exc}"}
    return {"status": "UPLOADED", **upload.summary()}


@_tool(title="List uploads", annotations=_READONLY, tags={"core"})
@_safe
def list_uploads() -> dict:
    """List the files the user uploaded to AdLoop that have not expired.

    Returns each upload's upload_id, kind (image or csv), name, type, size,
    dimensions (images) or lines (CSVs) and hours until it expires: images
    last a day, conversion CSVs two hours or until a draft reads them. The
    ids of files the user sent through an upload link show up here.
    """
    from adloop.uploads import current_tenant, get_upload_store

    uploads = [u.summary() for u in get_upload_store().list(current_tenant())]
    return {
        "uploads": uploads,
        "usage": (
            "draft_image_assets(upload_ids=[...]) for Google Ads; "
            "draft_microsoft_image_extension(upload_ids=[...]) for Microsoft Advertising; "
            "\"upload:<upload_id>\" as image_url, thumbnail_url or a carousel card's "
            "image_url in draft_reddit_ad (AdLoop Cloud only). CSV uploads: upload_id in "
            "draft_upload_call_conversions or draft_upload_enhanced_conversions_for_leads."
        ),
    }


# ---------------------------------------------------------------------------
# Reddit Ads Tools
# ---------------------------------------------------------------------------
# Second ad platform. Every tool takes ``ad_account_id`` (falls back to
# ``reddit.ad_account_id`` in the config); the name is deliberately not
# ``account_id`` so scope enforcement never confuses it with Merchant Center.


def _reddit_account(ad_account_id: str) -> str:
    return ad_account_id or current_config().reddit.ad_account_id


@_tool(title="List Reddit ad accounts", annotations=_READONLY, tags={"reddit"})
@_safe
def list_reddit_accounts() -> dict:
    """List Reddit businesses and ad accounts the connected Reddit user can access.

    Returns the Reddit username, the businesses, and per ad account the
    ad_account_id values (plus currency, time zone and approval state) that
    every other Reddit tool takes. Requires the Reddit Ads connection
    (adloop init → Reddit step, or Settings → Reddit Ads in Cloud).
    """
    from adloop.reddit.read import list_reddit_accounts as _impl

    return _impl(current_config())


@_tool(
    title="Reddit billing + posting profiles", annotations=_READONLY, tags={"reddit"}
)
@_safe
def list_reddit_funding_instruments(ad_account_id: str = "") -> dict:
    """Funding instruments (billing) and posting profiles of a Reddit ad account.

    Returns funding_instruments (funding_instrument_id, currency, is_servable,
    reasons_not_servable, credit limit and billable amount in account
    currency) and profiles (profile_id, username). draft_reddit_campaign needs
    a servable funding_instrument_id; draft_reddit_ad needs the profile_id
    that authors the post. Both come from here.

    Args:
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
    """
    from adloop.reddit.read import list_reddit_funding_instruments as _impl

    return _impl(current_config(), ad_account_id=_reddit_account(ad_account_id))


@_tool(title="Reddit campaigns", annotations=_READONLY, tags={"reddit"})
@_safe
def get_reddit_campaigns(ad_account_id: str = "", include_archived: bool = False) -> dict:
    """List Reddit campaigns with status, objective, budget mode and bids.

    Returns the account currency, the campaigns, and insights for campaigns
    blocked by account state. Each campaign carries configured_status (what
    was set) and effective_status (what Reddit computes: PENDING_APPROVAL,
    REJECTED, PENDING_BILLING_INFO, ...). Money is in account currency.
    Budgets live on ad groups unless is_campaign_budget_optimization is true.

    Args:
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
        include_archived: Include ARCHIVED and DELETED campaigns, which are
            left out by default.
    """
    from adloop.reddit.read import get_reddit_campaigns as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        include_archived=include_archived,
    )


@_tool(title="Reddit ad groups", annotations=_READONLY, tags={"reddit"})
@_safe
def get_reddit_ad_groups(ad_account_id: str = "", campaign_id: str = "") -> dict:
    """List Reddit ad groups (budget, bid, pixel, weekly schedule, targeting summary), optionally per campaign.

    Returns the account currency, the ad groups, and insights. Reddit
    requires conversion_pixel_id on every ad group; insights flag ad groups
    without one and name ad groups that run on a weekly schedule.

    Args:
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
        campaign_id: Reddit campaign id (from get_reddit_campaigns) to limit
            the list to; empty lists every ad group of the account.
    """
    from adloop.reddit.read import get_reddit_ad_groups as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        campaign_id=campaign_id,
    )


@_tool(title="Reddit ads", annotations=_READONLY, tags={"reddit"})
@_safe
def get_reddit_ads(
    ad_account_id: str = "",
    ad_group_id: str = "",
    campaign_id: str = "",
    include_copy: bool = False,
) -> dict:
    """List Reddit ads with status, rejection_reason, post and click URL.

    Returns the ads and insights: insights flag REJECTED ads (policy review)
    and ads still PENDING_APPROVAL.

    Args:
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
        ad_group_id: Reddit ad group id (from get_reddit_ad_groups) to limit
            the list to; empty means no ad group filter.
        campaign_id: Reddit campaign id (from get_reddit_campaigns) to limit
            the list to; empty means no campaign filter.
        include_copy: When true, adds each ad's post: type (TEXT, IMAGE,
            VIDEO, CAROUSEL), headline, body, destination and media, one
            request per distinct post (at most 50 posts per call), so creative
            can be reviewed without opening Reddit.
    """
    from adloop.reddit.read import get_reddit_ads as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        ad_group_id=ad_group_id,
        campaign_id=campaign_id,
        include_copy=include_copy,
    )


@_tool(title="Reddit performance", annotations=_READONLY, tags={"reddit"})
@_safe
def get_reddit_performance(
    ad_account_id: str = "",
    level: str = "campaign",
    date_range_start: str = "",
    date_range_end: str = "",
    breakdown: str = "",
    compact: bool = False,
) -> dict:
    """Reddit Ads performance: spend, impressions, clicks, CTR, CPC, conversions, CPA, ROAS.

    Returns rows per entity for the chosen level with names joined, plus
    totals and insights[] (zero-conversion spenders, rejected ads, empty
    windows). 'conversions' is the account's key conversion event. Money is
    in account currency. Data lags up to 6 hours.

    Args:
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
        level: Row granularity: "account", "campaign" (default), "ad_group"
            or "ad".
        date_range_start: First day, YYYY-MM-DD, in the account's time zone.
            Empty means 29 days before date_range_end (a 30-day window).
        date_range_end: Last day (inclusive), YYYY-MM-DD, in the account's
            time zone. Empty means today.
        breakdown: Optional extra dimension: "date", "hour", "country",
            "region", "community", "keyword", "interest", "placement",
            "gender" or "os_type". Empty means none.
        compact: When true, returns totals + top-10 rows by spend + offender
            lists instead of every row.
    """
    from adloop.reddit.read import get_reddit_performance as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        level=level,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        breakdown=breakdown,
        compact=compact,
    )


@_tool(title="Raw Reddit report", annotations=_READONLY, tags={"reddit"})
@_safe
def run_reddit_report(
    fields: _StrList,
    breakdowns: _StrListOpt = None,
    ad_account_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    filter: str = "",
    time_zone_id: str = "",
) -> dict:
    """Run a custom Reddit Ads report for metrics get_reddit_performance omits.

    Returns the requested fields per breakdown row, the date range and the
    account currency. Microcurrency and cent fields are converted to
    currency amounts.

    Queries the Reddit Ads API: https://ads-api.reddit.com/docs/v3/

    Args:
        fields: Reddit report field names (required), e.g. ["SPEND",
            "CLICKS", "REACH", "VIDEO_STARTED",
            "CONVERSION_PURCHASE_TOTAL_VALUE", "KEY_CONVERSION_TOTAL_COUNT"].
        breakdowns: Up to 3 of DATE, HOUR, CAMPAIGN_ID, AD_GROUP_ID, AD_ID,
            COUNTRY, REGION, COMMUNITY, KEYWORD, INTEREST, PLACEMENT, GENDER,
            OS_TYPE (4 when COUNTRY and REGION are both included; HOUR and
            DATE cannot be combined).
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
        date_range_start: First day, YYYY-MM-DD (account-local day). Empty
            means 29 days before date_range_end (a 30-day window).
        date_range_end: Last day (inclusive), YYYY-MM-DD (account-local day).
            Empty means today.
        filter: Reddit filter expression (e.g. "campaign_id==abc123"). Empty
            means no filter.
        time_zone_id: IANA time zone for the day boundaries and DATE/HOUR
            rows, e.g. "Europe/Berlin". Empty uses the ad account's time zone.
    """
    from adloop.reddit.read import run_reddit_report as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        fields=fields,
        breakdowns=breakdowns,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        filter=filter,
        time_zone_id=time_zone_id,
    )


@_tool(title="Reddit pixels", annotations=_READONLY, tags={"reddit"})
@_safe
def get_reddit_pixels(ad_account_id: str = "") -> dict:
    """Reddit pixels of the account and when each event (purchase, sign_up, lead, ...) last fired.

    Returns each pixel's pixel_id, name, last_fired_at per standard event,
    custom events and a never_fired flag, plus insights. Relevant before
    conversion-optimized campaigns: insights flag pixels that never fired and
    ad groups optimizing for an event their pixel has never sent. Every new
    ad group needs a conversion_pixel_id from here.

    Args:
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
    """
    from adloop.reddit.read import get_reddit_pixels as _impl

    return _impl(current_config(), ad_account_id=_reddit_account(ad_account_id))


@_tool(title="Reddit audiences", annotations=_READONLY, tags={"reddit"})
@_safe
def get_reddit_audiences(ad_account_id: str = "") -> dict:
    """Reddit custom and saved audiences of the account, and which ad groups use them.

    Returns each custom audience's audience_id, name, type (PIXEL_RETARGETING,
    ENGAGEMENT_RETARGETING, CUSTOMER_LIST, LOOKALIKE, ...), status, estimated
    size_range, its source (pixel events or campaigns, lookback days) and the
    ad groups that target or exclude it; saved audiences with their
    targeting; and insights that flag audiences Reddit cannot use yet or that
    are too small to deliver. The audience_id goes into custom_audience_ids or
    excluded_custom_audience_ids on an ad group.

    Args:
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
    """
    from adloop.reddit.read import get_reddit_audiences as _impl

    return _impl(current_config(), ad_account_id=_reddit_account(ad_account_id))


@_tool(title="Search Reddit targeting", annotations=_READONLY, tags={"reddit"})
@_safe
def search_reddit_targeting(
    kind: str, query: str = "", country: str = "", website_url: str = "", limit: int = 25
) -> dict:
    """Look up targeting options for draft_reddit_ad_group.

    Returns ids/names to pass into the targeting lists, with the kind, the
    query and the total number of matches. Communities target by name,
    interests by id, geolocations by id (e.g. "DE" or "DE:2874225"),
    languages by code (e.g. "DE"), carriers by id (e.g. "O2_DEUTSCHLAND").
    Devices come back as make/model pairs for the label_map of a device
    target. Keyword suggestions carry Reddit-wide monthly views, not search
    volume.

    Args:
        kind: What to look up: "communities" (subreddits; query required),
            "interests" (query filters by name), "geolocations" (country ISO
            code and/or city query), "languages" (upper-case ISO 639-1
            codes), "keywords" (comma-separated seed terms → suggestions with
            Reddit-wide monthly views), "community_suggestions" (Reddit's
            related-community picks for seed communities in query and/or a
            website_url), "devices" (device makes and models; query filters
            by make or model) or "carriers" (mobile carrier ids; query
            filters by name, country by country code).
        query: Search text for the chosen kind: a community search term, an
            interest or language name filter, a city name, comma-separated
            seed keywords, comma-separated seed communities for
            community_suggestions (e.g. "PPC,googleads"), a device make or
            model filter, or a carrier name filter.
        country: Country ISO code (e.g. "DE") for kinds "geolocations" and
            "carriers"; ignored for other kinds.
        website_url: Website for kind "community_suggestions"; ignored for
            other kinds.
        limit: Maximum number of results, clamped to 1-100.
    """
    from adloop.reddit.read import search_reddit_targeting as _impl

    return _impl(
        current_config(), kind=kind, query=query, country=country, website_url=website_url, limit=limit
    )


@_tool(title="Reddit account change history", annotations=_READONLY, tags={"reddit"})
@_safe
def get_reddit_account_history(
    ad_account_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    entity_type: str = "",
    entity_ids: _StrListOpt = None,
    limit: int = 100,
) -> dict:
    """Who changed what in the Reddit ad account: field, before/after, member, time.

    Returns the changes, most recent first, with changed_at, by, entity type,
    id and name, field, and before/after values. The first thing to check
    when performance moves. Child entities are included when filtering by
    entity. Changes made through AdLoop show under the connected Reddit user,
    like changes made in Ads Manager. Money fields are in account currency.

    Args:
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
        date_range_start: First day, YYYY-MM-DD (account-local day). Empty
            means 29 days before date_range_end (default window is the last
            30 days).
        date_range_end: Last day (inclusive), YYYY-MM-DD (account-local day).
            Empty means today.
        entity_type: Optional filter to one entity type: "campaign",
            "ad_group" or "ad". Requires entity_ids.
        entity_ids: Ids of the entities of entity_type to filter to; required
            when entity_type is set.
        limit: Maximum number of changes returned, clamped to 1-500.
    """
    from adloop.reddit.read import get_reddit_account_history as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        entity_type=entity_type,
        entity_ids=entity_ids,
        limit=limit,
    )


@_tool(title="Estimate a Reddit ad group", annotations=_READONLY, tags={"reddit"})
@_safe
def estimate_reddit_ad_group(
    daily_budget: float | None = None,
    lifetime_budget: float | None = None,
    objective: str = "CLICKS",
    bid_type: str = "CPC",
    bid_strategy: str = "",
    bid_value: float | None = None,
    optimization_goal: str = "",
    start_time: str = "",
    end_time: str = "",
    geolocations: _StrListOpt = None,
    excluded_geolocations: _StrListOpt = None,
    communities: _StrListOpt = None,
    excluded_communities: _StrListOpt = None,
    interests: _StrListOpt = None,
    keywords: _StrListOpt = None,
    languages: _StrListOpt = None,
    gender: str = "",
    platforms: _StrListOpt = None,
    devices: _DictListOpt = None,
    carriers: _StrListOpt = None,
    ad_account_id: str = "",
    view_through_conversion_type: str = "",
) -> dict:
    """Audience size, delivery estimate and Reddit's suggested bid for a planned ad group — read-only.

    Reddit's counterpart of estimate_budget: takes the same targeting and
    budget as draft_reddit_ad_group, ahead of drafting. Returns the reachable
    and targetable audience (fixed 30-day basis), estimated
    impressions/clicks/reach for the schedule, the minimum/suggested bid
    range for bid_type in account currency, and insights (audience under
    10,000 people, bid_value below the suggested minimum). Nothing is
    created. At least one of geolocations, communities, interests or keywords
    is required.

    Args:
        daily_budget: Daily budget in account currency (positive). One of
            daily_budget or lifetime_budget is required; daily_budget wins
            when both are given.
        lifetime_budget: Lifetime budget in account currency (positive),
            used when daily_budget is not given.
        objective: Campaign objective the estimate assumes, e.g. CLICKS
            (default), CONVERSIONS, IMPRESSIONS, LEAD_GENERATION,
            APP_INSTALLS, CATALOG_SALES or VIDEO_VIEWABLE_IMPRESSIONS.
        bid_type: CPC (default), CPM, CPV, CPV6 or CPV15; the bid suggestion
            is for this bid type.
        bid_strategy: BIDLESS, MANUAL_BIDDING, MAXIMIZE_VOLUME or TARGET_CPX.
            Empty means BIDLESS.
        bid_value: Planned bid in account currency; compared with Reddit's
            suggested minimum.
        optimization_goal: Pixel event to optimize for (PURCHASE, SIGN_UP,
            LEAD, PAGE_VISIT, ...). Empty means none.
        view_through_conversion_type: SEVEN_DAY_CLICKS or
            SEVEN_DAY_CLICKS_ONE_DAY_VIEW, as draft_reddit_ad_group takes it.
            Empty: Reddit's default for CONVERSIONS and CATALOG_SALES.
        start_time: Schedule start, ISO 8601 (e.g. 2026-10-01T00:00:00Z).
            Empty means tomorrow 00:00 UTC.
        end_time: Schedule end, ISO 8601. Empty means 30 days after the
            default start.
        geolocations: Geolocation ids to target (e.g. "DE" or "DE:2874225",
            from search_reddit_targeting kind "geolocations").
        excluded_geolocations: Geolocation ids to exclude.
        communities: Community (subreddit) names to target.
        excluded_communities: Community names to exclude.
        interests: Interest ids to target (from search_reddit_targeting kind
            "interests").
        keywords: Keywords to target.
        languages: Language codes (ISO 639-1, upper-cased automatically,
            e.g. "DE"). Empty means all languages.
        gender: FEMALE or MALE; empty means all genders.
        platforms: Platforms to target, e.g. ALL, DESKTOP, MOBILE_NATIVE,
            MOBILE_WEB. Empty means no platform restriction.
        devices: Device targets, objects like {"type": "MOBILE", "os":
            "IOS", "min_version": "16"} (type DESKTOP or MOBILE; optional os
            ANDROID or IOS, major OS versions, and label_map {make: [models]}
            with makes/models from search_reddit_targeting kind "devices").
            Empty means every device.
        carriers: Mobile carrier ids (from search_reddit_targeting kind
            "carriers", e.g. "O2_DEUTSCHLAND"). Empty means every carrier.
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
    """
    from adloop.reddit.read import estimate_reddit_ad_group as _impl

    targeting = {
        "geolocations": geolocations,
        "excluded_geolocations": excluded_geolocations,
        "communities": communities,
        "excluded_communities": excluded_communities,
        "interests": interests,
        "keywords": keywords,
        "languages": languages,
        "gender": gender.upper() if gender else None,
        "platforms": platforms,
        "devices": devices,
        "carriers": carriers,
    }
    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        objective=objective,
        daily_budget=daily_budget,
        lifetime_budget=lifetime_budget,
        bid_type=bid_type,
        bid_strategy=bid_strategy,
        bid_value=bid_value,
        optimization_goal=optimization_goal,
        start_time=start_time,
        end_time=end_time,
        targeting=targeting,
        view_through_conversion_type=view_through_conversion_type,
    )


@_tool(title="Draft pausing a Reddit entity", annotations=_WRITE, tags={"reddit"})
@_safe
def pause_reddit_entity(
    entity_type: str, entity_id: str, ad_account_id: str = ""
) -> dict:
    """Draft pausing a Reddit campaign, ad group or ad — returns a PREVIEW.

    Returns a preview with a plan_id, the current and target status (PAUSED)
    and warnings (e.g. already paused); nothing changes until
    confirm_and_apply applies the plan_id.

    Args:
        entity_type: "campaign", "ad_group" or "ad".
        entity_id: Reddit id of the entity, from the read tools
            (get_reddit_campaigns, get_reddit_ad_groups, get_reddit_ads).
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
    """
    from adloop.reddit.write import pause_reddit_entity as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        entity_type=entity_type,
        entity_id=entity_id,
    )


@_tool(title="Draft enabling a Reddit entity", annotations=_WRITE, tags={"reddit"})
@_safe
def enable_reddit_entity(
    entity_type: str, entity_id: str, ad_account_id: str = ""
) -> dict:
    """Draft enabling (configured_status=ACTIVE) a Reddit campaign, ad group or ad — PREVIEW.

    Enabling a new ad sends it to Reddit policy review (PENDING_APPROVAL).
    Returns a preview with a plan_id, the current and target status and
    warnings (e.g. an effective_status of REJECTED or PENDING_BILLING_INFO
    that keeps it from serving); nothing changes until confirm_and_apply
    applies the plan_id.

    Args:
        entity_type: "campaign", "ad_group" or "ad".
        entity_id: Reddit id of the entity, from the read tools
            (get_reddit_campaigns, get_reddit_ad_groups, get_reddit_ads).
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
    """
    from adloop.reddit.write import enable_reddit_entity as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        entity_type=entity_type,
        entity_id=entity_id,
    )


@_tool(title="Draft archiving a Reddit entity", annotations=_DESTRUCTIVE, tags={"reddit"})
@_safe
def remove_reddit_entity(
    entity_type: str, entity_id: str, ad_account_id: str = ""
) -> dict:
    """Draft ARCHIVING a Reddit campaign, ad group or ad — irreversible, PREVIEW.

    Reddit has no hard delete for entities that ran; ARCHIVED is permanent.
    pause_reddit_entity is the reversible alternative when the entity does
    not need to be gone. Returns a preview with a plan_id that requires
    double confirmation; confirm_and_apply executes it.

    Args:
        entity_type: "campaign", "ad_group" or "ad".
        entity_id: Reddit id of the entity, from the read tools
            (get_reddit_campaigns, get_reddit_ad_groups, get_reddit_ads).
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
    """
    from adloop.reddit.write import remove_reddit_entity as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        entity_type=entity_type,
        entity_id=entity_id,
    )


@_tool(title="Draft Reddit campaign changes", annotations=_WRITE, tags={"reddit"})
@_safe
def update_reddit_campaign(
    campaign_id: str,
    ad_account_id: str = "",
    name: str = "",
    daily_budget: float | None = None,
    lifetime_budget: float | None = None,
    spend_cap: float | None = None,
    bid_strategy: str = "",
    bid_type: str = "",
    bid_value: float | None = None,
    start_time: str = "",
    end_time: str = "",
    schedule: _DictListOpt = None,
) -> dict:
    """Draft changes to a Reddit campaign — name, run dates, spend cap, and (CBO only) budget/bid/schedule.

    daily_budget / lifetime_budget / bid_* / schedule apply only when the
    campaign uses campaign budget optimization; otherwise the budget lives on
    its ad groups (changed via update_reddit_ad_group). Budgets are in
    account currency and checked against max_daily_budget; bid_value against
    max_bid_increase_pct. Returns a preview with a plan_id showing old → new
    per field; nothing changes until confirm_and_apply applies it.

    Args:
        campaign_id: Reddit campaign id (from get_reddit_campaigns).
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
        name: New campaign name; empty keeps the current one.
        daily_budget: New daily budget in account currency (positive; CBO
            only). Mutually exclusive with lifetime_budget; the budget type
            (daily vs lifetime) cannot change after publishing.
        lifetime_budget: New lifetime budget in account currency (positive;
            CBO only). Needs an end_time (passed or already set); compared to
            max_daily_budget by its per-day share.
        spend_cap: Campaign spend cap in account currency; 0 removes it.
        bid_strategy: BIDLESS, MAXIMIZE_VOLUME or TARGET_CPX (CBO only).
        bid_type: CPC, CPM, CPV, CPV6 or CPV15 (CBO only).
        bid_value: New bid in account currency (CBO only).
        start_time: New start, ISO 8601 (e.g. 2026-10-01T00:00:00Z); a bare
            YYYY-MM-DD means 00:00 UTC that day.
        end_time: New end, same formats as start_time.
        schedule: Weekly delivery windows ("time of day" in Ads Manager; CBO
            only), a list of blocks like {"days": "MON-FRI", "start_hour": 13,
            "end_hour": 23} (day names, hours 0-23, end_hour inclusive) or the
            native {"start_day": "FRI", "start_hour": 22, "end_day": "SAT",
            "end_hour": 3}. [] clears it (deliver at any time). Hours apply in
            each viewer's local time, not the account time zone. A campaign
            schedule replaces every ad group's.
    """
    from adloop.reddit.write import update_reddit_campaign as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        campaign_id=campaign_id,
        name=name,
        daily_budget=daily_budget,
        lifetime_budget=lifetime_budget,
        spend_cap=spend_cap,
        bid_strategy=bid_strategy,
        bid_type=bid_type,
        bid_value=bid_value,
        start_time=start_time,
        end_time=end_time,
        schedule=schedule,
    )


@_tool(title="Draft Reddit ad group changes", annotations=_WRITE, tags={"reddit"})
@_safe
def update_reddit_ad_group(
    ad_group_id: str,
    ad_account_id: str = "",
    name: str = "",
    daily_budget: float | None = None,
    lifetime_budget: float | None = None,
    bid_value: float | None = None,
    bid_strategy: str = "",
    bid_type: str = "",
    start_time: str = "",
    end_time: str = "",
    geolocations: _StrListOpt = None,
    excluded_geolocations: _StrListOpt = None,
    communities: _StrListOpt = None,
    excluded_communities: _StrListOpt = None,
    interests: _StrListOpt = None,
    keywords: _StrListOpt = None,
    excluded_keywords: _StrListOpt = None,
    languages: _StrListOpt = None,
    gender: str = "",
    platforms: _StrListOpt = None,
    expand_targeting: bool | None = None,
    schedule: _DictListOpt = None,
    locations: _StrListOpt = None,
    excluded_interests: _StrListOpt = None,
    devices: _DictListOpt = None,
    carriers: _StrListOpt = None,
    view_modes: _StrListOpt = None,
    custom_audience_ids: _StrListOpt = None,
    excluded_custom_audience_ids: _StrListOpt = None,
) -> dict:
    """Draft changes to a Reddit ad group — budget, bid, run dates, weekly schedule, targeting.

    Budget (daily_budget or lifetime_budget + end_time) is checked against
    max_daily_budget; bid_value against max_bid_increase_pct. Targeting lists
    REPLACE the current value of each key passed (each takes the full list);
    omitted keys are preserved. Ids/names come from search_reddit_targeting.
    Budget and schedule of an ad group in a campaign-budget-optimization
    campaign are set on the campaign (update_reddit_campaign). Returns a
    preview with a plan_id showing old → new per field; nothing changes until
    confirm_and_apply applies it.

    Args:
        ad_group_id: Reddit ad group id (from get_reddit_ad_groups).
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
        name: New ad group name; empty keeps the current one.
        daily_budget: New daily budget in account currency (positive).
            Mutually exclusive with lifetime_budget; the budget type (daily vs
            lifetime) cannot change after publishing.
        lifetime_budget: New lifetime budget in account currency (positive).
            Needs an end_time (passed or already set); compared to
            max_daily_budget by its per-day share.
        bid_value: New bid in account currency.
        bid_strategy: BIDLESS, MANUAL_BIDDING, MAXIMIZE_VOLUME or TARGET_CPX.
        bid_type: CPC, CPM, CPV, CPV6 or CPV15.
        start_time: New start, ISO 8601 (e.g. 2026-10-01T00:00:00Z); a bare
            YYYY-MM-DD means 00:00 UTC that day.
        end_time: New end, same formats as start_time.
        geolocations: Full list of geolocation ids to target (e.g. "DE" or
            "DE:2874225").
        excluded_geolocations: Full list of geolocation ids to exclude.
        communities: Full list of community (subreddit) names to target.
        excluded_communities: Full list of community names to exclude.
        interests: Full list of interest ids to target.
        keywords: Full list of keywords to target.
        excluded_keywords: Full list of keywords to exclude.
        languages: Full list of language codes (ISO 639-1, upper-cased
            automatically, e.g. "DE").
        gender: FEMALE or MALE; empty leaves gender targeting unchanged.
        platforms: Full list of platforms: ALL, DESKTOP, DESKTOP_LEGACY,
            MOBILE_NATIVE, MOBILE_WEB, MOBILE_WEB_3X or SHREDTOP.
        expand_targeting: Whether Reddit may expand delivery beyond the
            targeting; omitted leaves it unchanged.
        schedule: Weekly delivery windows ("time of day" in Ads Manager), a
            list of blocks like {"days": "MON-FRI", "start_hour": 13,
            "end_hour": 23} (day names, hours 0-23, end_hour inclusive) or the
            native {"start_day": "FRI", "start_hour": 22, "end_day": "SAT",
            "end_hour": 3}. [] clears it (deliver at any time). Hours apply in
            each viewer's local time, not the account time zone.
        locations: Placements, FEED and/or COMMENTS_PAGE (conversation
            pages); cannot be an empty list.
        excluded_interests: Full list of interest ids to exclude (Reddit
            marks this field deprecated). [] clears it.
        devices: Full list of device targets, objects like {"type":
            "MOBILE", "os": "IOS", "min_version": "16"} (type DESKTOP or
            MOBILE; optional os ANDROID or IOS, major OS versions with iOS at
            least 14, and label_map {make: [models]} with makes/models from
            search_reddit_targeting kind "devices"). [] clears it (every
            device).
        carriers: Full list of mobile carrier ids (from
            search_reddit_targeting kind "carriers", e.g. "O2_DEUTSCHLAND"),
            checked against Reddit's carrier list. [] clears it.
        view_modes: Full list of feed layouts: ALL, CARD, CLASSIC, COMPACT
            or IMMERSIVE. [] clears it.
        custom_audience_ids: Full list of custom audiences to target (from
            get_reddit_audiences). It narrows the ad group to those people.
            [] clears it.
        excluded_custom_audience_ids: Full list of custom audiences to
            exclude, e.g. existing customers. [] clears it.
    """
    from adloop.reddit.write import update_reddit_ad_group as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        ad_group_id=ad_group_id,
        name=name,
        daily_budget=daily_budget,
        lifetime_budget=lifetime_budget,
        bid_value=bid_value,
        bid_strategy=bid_strategy,
        bid_type=bid_type,
        start_time=start_time,
        end_time=end_time,
        geolocations=geolocations,
        excluded_geolocations=excluded_geolocations,
        communities=communities,
        excluded_communities=excluded_communities,
        interests=interests,
        keywords=keywords,
        excluded_keywords=excluded_keywords,
        languages=languages,
        gender=gender,
        platforms=platforms,
        expand_targeting=expand_targeting,
        schedule=schedule,
        locations=locations,
        excluded_interests=excluded_interests,
        devices=devices,
        carriers=carriers,
        view_modes=view_modes,
        custom_audience_ids=custom_audience_ids,
        excluded_custom_audience_ids=excluded_custom_audience_ids,
    )


@_tool(title="Draft Reddit ad changes", annotations=_WRITE, tags={"reddit"})
@_safe
def update_reddit_ad(
    ad_id: str,
    ad_account_id: str = "",
    name: str = "",
    click_url: str = "",
    allow_comments: bool | None = None,
) -> dict:
    """Draft changes to a Reddit ad — name, landing URL (click_url), comments on/off.

    The headline and body of a live Reddit post cannot be edited; new copy
    means a new ad via draft_reddit_ad, with the old ad paused. Returns a
    preview with a plan_id showing old → new; nothing changes until
    confirm_and_apply executes it.

    Args:
        ad_id: Reddit ad id (from get_reddit_ads).
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
        name: New ad name; empty keeps the current one.
        click_url: New landing URL (http:// or https://), verified to be
            reachable. TEXT (free-form) ads open the post itself and take no
            click_url.
        allow_comments: true or false turns comments on the ad's post on or
            off; omitted leaves them unchanged.
    """
    from adloop.reddit.write import update_reddit_ad as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        ad_id=ad_id,
        name=name,
        click_url=click_url,
        allow_comments=allow_comments,
    )


@_tool(title="Draft a Reddit retargeting audience", annotations=_WRITE, tags={"reddit"})
@_safe
def draft_reddit_custom_audience(
    name: str,
    audience_type: str,
    ad_account_id: str = "",
    pixel_id: str = "",
    events: _StrListOpt = None,
    custom_events: _StrListOpt = None,
    campaign_ids: _StrListOpt = None,
    engagements: _StrListOpt = None,
    lookback_window_days: int | None = None,
) -> dict:
    """Draft a Reddit retargeting audience (website visitors or engaged people) — PREVIEW.

    Builds the audience from data Reddit already has: people the pixel saw
    on the website, or people who saw or engaged with the account's
    campaigns. No personal data is uploaded. Nothing changes until
    confirm_and_apply applies the plan_id; Reddit then fills the audience
    (status PENDING, up to a day), and an ad group uses it through
    update_reddit_ad_group custom_audience_ids (target) or
    excluded_custom_audience_ids (exclude).

    Args:
        name: Audience name, 3 to 500 characters.
        audience_type: PIXEL_RETARGETING (website visitors, from the pixel)
            or ENGAGEMENT_RETARGETING (people who saw or engaged with
            campaigns).
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
        pixel_id: Pixel to build a website audience from (get_reddit_pixels).
        events: Website audiences: the pixel events that qualify, any of
            PAGE_VISIT (default), VIEW_CONTENT, SEARCH, ADD_TO_CART,
            ADD_TO_WISHLIST, PURCHASE, LEAD, SIGN_UP, CUSTOM.
        custom_events: Website audiences: custom pixel event names to
            include (adds CUSTOM to events), at most 50.
        campaign_ids: Engagement audiences: the campaigns whose audience to
            reuse (get_reddit_campaigns).
        engagements: Engagement audiences: what people did, any of CLICKS
            (default), IMPRESSIONS, UPVOTES, COMMENT_SUBMISSIONS,
            VIDEO_STARTED, VIDEO_WATCHED_50_PERCENT,
            VIDEO_WATCHED_100_PERCENT.
        lookback_window_days: How far back an action counts: 1 to 90 days for
            website audiences (default 30), 1 to 180 for engagement audiences
            (default 90).
    """
    from adloop.reddit.write import draft_reddit_custom_audience as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        name=name,
        audience_type=audience_type,
        pixel_id=pixel_id,
        events=events,
        custom_events=custom_events,
        campaign_ids=campaign_ids,
        engagements=engagements,
        lookback_window_days=lookback_window_days,
    )


@_tool(title="Draft a Reddit campaign", annotations=_WRITE, tags={"reddit"})
@_safe
def draft_reddit_campaign(
    campaign_name: str,
    objective: str,
    funding_instrument_id: str,
    ad_account_id: str = "",
    campaign_budget_optimization: bool = False,
    daily_budget: float | None = None,
    lifetime_budget: float | None = None,
    bid_strategy: str = "",
    bid_type: str = "",
    bid_value: float | None = None,
    optimization_goal: str = "",
    conversion_pixel_id: str = "",
    spend_cap: float | None = None,
    start_time: str = "",
    end_time: str = "",
    schedule: _DictListOpt = None,
    view_through_conversion_type: str = "",
) -> dict:
    """Draft a new Reddit campaign (created PAUSED) — returns a PREVIEW.

    By default the budget lives on the ad groups; campaign_budget_optimization
    holds it on the campaign. Budgets are checked against max_daily_budget.
    Ad groups are added with draft_reddit_ad_group. Returns a preview with a
    plan_id, the payload and warnings; nothing changes until
    confirm_and_apply applies it.

    Args:
        campaign_name: Name of the new campaign.
        objective: CLICKS, CONVERSIONS, IMPRESSIONS, LEAD_GENERATION,
            APP_INSTALLS, CATALOG_SALES or VIDEO_VIEWABLE_IMPRESSIONS. Other
            values only produce a warning, since Reddit is rolling out new
            objective enums.
        funding_instrument_id: Servable funding instrument id from
            list_reddit_funding_instruments.
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
        campaign_budget_optimization: true holds the budget on the campaign
            (then daily_budget or lifetime_budget, bid_strategy, bid_type and
            conversion_pixel_id are required). false (default) leaves budget
            and bids to the ad groups, and none of the budget or bid
            parameters may be passed.
        daily_budget: Daily budget in account currency (positive; CBO only).
            Mutually exclusive with lifetime_budget.
        lifetime_budget: Lifetime budget in account currency (positive; CBO
            only); requires end_time and is compared to max_daily_budget by
            its per-day share.
        bid_strategy: BIDLESS, MAXIMIZE_VOLUME or TARGET_CPX (CBO only).
        bid_type: CPC, CPM, CPV, CPV6 or CPV15 (CBO only).
        bid_value: Bid in account currency (CBO only).
        optimization_goal: Pixel event to optimize for (PURCHASE, SIGN_UP,
            LEAD, PAGE_VISIT, ...); used with CBO only.
        conversion_pixel_id: Pixel id from get_reddit_pixels; required with
            CBO, optional otherwise.
        spend_cap: Campaign spend cap in account currency; 0 or empty means
            none.
        start_time: Start, ISO 8601 (e.g. 2026-10-01T00:00:00Z); a bare
            YYYY-MM-DD means 00:00 UTC that day.
        end_time: End, same formats as start_time.
        schedule: Weekly delivery windows ("time of day" in Ads Manager; CBO
            only), a list of blocks like {"days": "MON-FRI", "start_hour": 13,
            "end_hour": 23} (day names, hours 0-23, end_hour inclusive) or the
            native {"start_day": "FRI", "start_hour": 22, "end_day": "SAT",
            "end_hour": 3}. [] clears it (deliver at any time). Hours apply in
            each viewer's local time, not the account time zone. A campaign
            schedule replaces every ad group's.
        view_through_conversion_type: The conversion attribution window of a
            CBO campaign, inherited by its ad groups: SEVEN_DAY_CLICKS or
            SEVEN_DAY_CLICKS_ONE_DAY_VIEW. Empty: Reddit's default
            SEVEN_DAY_CLICKS_ONE_DAY_VIEW for CONVERSIONS and CATALOG_SALES.
            Cannot be changed after publishing. Without CBO, set it on each ad
            group instead.
    """
    from adloop.reddit.write import draft_reddit_campaign as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        campaign_name=campaign_name,
        objective=objective,
        funding_instrument_id=funding_instrument_id,
        campaign_budget_optimization=campaign_budget_optimization,
        daily_budget=daily_budget,
        lifetime_budget=lifetime_budget,
        bid_strategy=bid_strategy,
        bid_type=bid_type,
        bid_value=bid_value,
        optimization_goal=optimization_goal,
        conversion_pixel_id=conversion_pixel_id,
        spend_cap=spend_cap,
        start_time=start_time,
        end_time=end_time,
        schedule=schedule,
        view_through_conversion_type=view_through_conversion_type,
    )


@_tool(title="Draft a Reddit ad group", annotations=_WRITE, tags={"reddit"})
@_safe
def draft_reddit_ad_group(
    campaign_id: str,
    ad_group_name: str,
    conversion_pixel_id: str,
    ad_account_id: str = "",
    daily_budget: float | None = None,
    lifetime_budget: float | None = None,
    bid_strategy: str = "",
    bid_type: str = "",
    bid_value: float | None = None,
    optimization_goal: str = "",
    geolocations: _StrListOpt = None,
    excluded_geolocations: _StrListOpt = None,
    communities: _StrListOpt = None,
    excluded_communities: _StrListOpt = None,
    interests: _StrListOpt = None,
    keywords: _StrListOpt = None,
    excluded_keywords: _StrListOpt = None,
    languages: _StrListOpt = None,
    gender: str = "",
    platforms: _StrListOpt = None,
    expand_targeting: bool | None = None,
    start_time: str = "",
    end_time: str = "",
    schedule: _DictListOpt = None,
    locations: _StrListOpt = None,
    excluded_interests: _StrListOpt = None,
    devices: _DictListOpt = None,
    carriers: _StrListOpt = None,
    view_modes: _StrListOpt = None,
    custom_audience_ids: _StrListOpt = None,
    excluded_custom_audience_ids: _StrListOpt = None,
    view_through_conversion_type: str = "",
) -> dict:
    """Draft a new Reddit ad group (created PAUSED) — returns a PREVIEW.

    Required: campaign_id, ad_group_name, conversion_pixel_id and at least
    one targeting list (geolocations, communities, interests or keywords —
    ids/names from search_reddit_targeting). For non-CBO campaigns also
    daily_budget (or lifetime_budget + end_time), bid_strategy and bid_type.
    Budgets are checked against max_daily_budget; keywords and geolocations
    are pre-validated with Reddit. Returns a preview with a plan_id, the
    payload and warnings; nothing changes until confirm_and_apply applies it.

    Args:
        campaign_id: Reddit campaign id (from get_reddit_campaigns).
        ad_group_name: Name of the new ad group.
        conversion_pixel_id: Pixel id (Reddit rule; from get_reddit_pixels).
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
        daily_budget: Daily budget in account currency (positive). Required
            for non-CBO campaigns unless lifetime_budget is given; not allowed
            in CBO campaigns. Mutually exclusive with lifetime_budget.
        lifetime_budget: Lifetime budget in account currency (positive);
            requires end_time and is compared to max_daily_budget by its
            per-day share.
        bid_strategy: BIDLESS, MANUAL_BIDDING, MAXIMIZE_VOLUME or TARGET_CPX.
            Required for non-CBO campaigns; in CBO campaigns it must match the
            campaign's. BIDLESS lets Reddit bid for the lowest cost and needs
            no bid_value.
        bid_type: CPC, CPM, CPV, CPV6 or CPV15. Required for non-CBO
            campaigns.
        bid_value: Bid in account currency; MANUAL_BIDDING, TARGET_CPX
            (target cost per result) and MAXIMIZE_VOLUME with bid_type CPC
            need it.
        optimization_goal: The pixel event to optimize for (PURCHASE,
            SIGN_UP, LEAD, PAGE_VISIT, ...). Empty in a CBO campaign inherits
            the campaign's.
        geolocations: Geolocation ids to target (e.g. "DE" or "DE:2874225").
        excluded_geolocations: Geolocation ids to exclude.
        communities: Community (subreddit) names to target.
        excluded_communities: Community names to exclude.
        interests: Interest ids to target.
        keywords: Keywords to target; Reddit refuses keywords that are not
            brand-safe.
        excluded_keywords: Keywords to exclude.
        languages: Language codes (ISO 639-1, upper-cased automatically,
            e.g. "DE"). Empty means every language.
        gender: FEMALE or MALE; empty means all genders.
        platforms: ALL, DESKTOP, DESKTOP_LEGACY, MOBILE_NATIVE, MOBILE_WEB,
            MOBILE_WEB_3X or SHREDTOP.
        expand_targeting: Whether Reddit may expand delivery beyond the
            targeting; omitted uses Reddit's default.
        start_time: Start, ISO 8601 (e.g. 2026-10-01T00:00:00Z); a bare
            YYYY-MM-DD means 00:00 UTC that day. Empty means now.
        end_time: End, same formats as start_time.
        schedule: Weekly delivery windows ("time of day" in Ads Manager), a
            list of blocks like {"days": "MON-FRI", "start_hour": 13,
            "end_hour": 23} (day names, hours 0-23, end_hour inclusive) or the
            native {"start_day": "FRI", "start_hour": 22, "end_day": "SAT",
            "end_hour": 3}. Omitted means delivery at any time. Hours apply in
            each viewer's local time, not the account time zone. Not allowed
            in CBO campaigns, whose schedule overrides every ad group.
        locations: Placements, FEED and/or COMMENTS_PAGE (conversation
            pages); cannot be an empty list.
        excluded_interests: Interest ids to exclude (Reddit marks this field
            deprecated).
        devices: Device targets, objects like {"type": "MOBILE", "os":
            "IOS", "min_version": "16"} (type DESKTOP or MOBILE; optional os
            ANDROID or IOS, major OS versions with iOS at least 14, and
            label_map {make: [models]} with makes/models from
            search_reddit_targeting kind "devices"). Omitted means every
            device; APP_INSTALLS campaigns take exactly one.
        carriers: Mobile carrier ids (from search_reddit_targeting kind
            "carriers", e.g. "O2_DEUTSCHLAND"), checked against Reddit's
            carrier list. Omitted means every carrier.
        view_modes: Feed layouts: ALL, CARD, CLASSIC, COMPACT or IMMERSIVE.
            Omitted uses Reddit's default.
        custom_audience_ids: Custom audiences to target (from
            get_reddit_audiences), e.g. website visitors for retargeting.
        excluded_custom_audience_ids: Custom audiences to exclude, e.g.
            people who already bought.
        view_through_conversion_type: The conversion attribution window:
            SEVEN_DAY_CLICKS (conversions within 7 days of a click) or
            SEVEN_DAY_CLICKS_ONE_DAY_VIEW (also within 1 day of a view).
            Empty: Reddit's default SEVEN_DAY_CLICKS_ONE_DAY_VIEW for
            CONVERSIONS and CATALOG_SALES campaigns, which require one. Under
            campaign budget optimization the ad group inherits the campaign's.
    """
    from adloop.reddit.write import draft_reddit_ad_group as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        campaign_id=campaign_id,
        ad_group_name=ad_group_name,
        daily_budget=daily_budget,
        lifetime_budget=lifetime_budget,
        bid_strategy=bid_strategy,
        bid_type=bid_type,
        bid_value=bid_value,
        optimization_goal=optimization_goal,
        conversion_pixel_id=conversion_pixel_id,
        geolocations=geolocations,
        excluded_geolocations=excluded_geolocations,
        communities=communities,
        excluded_communities=excluded_communities,
        interests=interests,
        keywords=keywords,
        excluded_keywords=excluded_keywords,
        languages=languages,
        gender=gender,
        platforms=platforms,
        expand_targeting=expand_targeting,
        start_time=start_time,
        end_time=end_time,
        schedule=schedule,
        locations=locations,
        excluded_interests=excluded_interests,
        devices=devices,
        carriers=carriers,
        view_modes=view_modes,
        custom_audience_ids=custom_audience_ids,
        excluded_custom_audience_ids=excluded_custom_audience_ids,
        view_through_conversion_type=view_through_conversion_type,
    )


@_tool(title="Draft a Reddit ad", annotations=_WRITE, tags={"reddit"})
@_safe
def draft_reddit_ad(
    ad_group_id: str,
    profile_id: str = "",
    headline: str = "",
    click_url: str = "",
    ad_account_id: str = "",
    ad_name: str = "",
    post_type: str = "TEXT",
    body: str = "",
    image_url: str = "",
    call_to_action: str = "",
    display_url: str = "",
    allow_comments: bool = True,
    post_id: str = "",
    video_url: str = "",
    thumbnail_url: str = "",
    carousel_cards: list[dict] | None = None,
) -> dict:
    """Draft a Reddit ad: creates a post on the profile, then the ad (PAUSED) — PREVIEW.

    click_url and the media URLs are checked before drafting, so ads do not
    point at unverified pages and Reddit gets real image and video files. Comments are public on Reddit
    ads. With post_id an EXISTING post is promoted instead, keeping its
    upvotes and comments: no post is created and the copy arguments are
    ignored. Returns a preview with a plan_id; nothing changes until
    confirm_and_apply applies it. Once enabled, the ad goes through Reddit
    policy review (PENDING_APPROVAL).

    Args:
        ad_group_id: Reddit ad group id (from get_reddit_ad_groups).
        profile_id: Reddit profile that authors the post, from
            list_reddit_funding_instruments (profiles). Required for a new
            post; with post_id it defaults to the post's.
        headline: Post headline, required for a new post, at most 300
            characters.
        click_url: Landing page (http:// or https://). Required for a new
            post. TEXT posts open themselves, so the full click_url must also
            appear in body. With post_id, TEXT posts take no click_url and
            media posts default it to the post's destination.
        ad_account_id: Reddit ad account id (from list_reddit_accounts).
            Empty uses reddit.ad_account_id from the config.
        ad_name: Ad name; empty uses the headline. Truncated to 200
            characters.
        post_type: TEXT (headline + optional body; default), IMAGE
            (public image_url), VIDEO (public video_url + thumbnail_url) or
            CAROUSEL (2 to 6 carousel_cards).
        body: Post body text, up to 40,000 characters. Optional for media
            posts.
        image_url: Publicly reachable image URL, required for IMAGE posts.
        call_to_action: One of Reddit's fixed labels for media posts: Apply
            Now, Book Now, Buy Tickets, Contact Us, Donate Now, Download, Get
            a Quote, Get Directions, Get Showtimes, Install, Learn More,
            Listen Now, Order Now, Play Now, Pre-order Now, Read More, Remind
            Me, See Menu, Shop Now, Sign Up, Subscribe, View More, Visit
            Store, Watch Now. On a carousel it is the default for every card.
        display_url: Optional display URL shown with media posts; must be on
            the click_url's domain.
        allow_comments: Whether Redditors can comment publicly on the ad
            (default true); false disables them.
        post_id: Existing post to promote (t3_...); headline, body, the
            media arguments, call_to_action and display_url are then ignored.
            Empty creates a new post.
        video_url: Direct link to the video file (MP4 or MOV, up to 1 GB),
            required for VIDEO posts. Reddit downloads it when the post is
            created; a page that embeds the video does not work.
        thumbnail_url: Publicly reachable image Reddit shows before the video
            plays, required for VIDEO posts.
        carousel_cards: For CAROUSEL posts, 2 to 6 cards, each
            {"image_url": "...", "caption": "...", "click_url": "...",
            "call_to_action": "..."}. Only image_url is required; caption is
            at most 180 characters, click_url and call_to_action default to
            the ad's.
    """
    from adloop.reddit.write import draft_reddit_ad as _impl

    return _impl(
        current_config(),
        ad_account_id=_reddit_account(ad_account_id),
        ad_group_id=ad_group_id,
        ad_name=ad_name,
        profile_id=profile_id,
        headline=headline,
        post_type=post_type,
        click_url=click_url,
        body=body,
        image_url=image_url,
        call_to_action=call_to_action,
        display_url=display_url,
        allow_comments=allow_comments,
        post_id=post_id,
        video_url=video_url,
        thumbnail_url=thumbnail_url,
        carousel_cards=carousel_cards,
    )


# ---------------------------------------------------------------------------
# LinkedIn Ads Tools
# ---------------------------------------------------------------------------
# Marketing API (versioned REST), read-only. ``ad_account_id`` falls back to
# linkedin_ads.ad_account_id.


def _linkedin_ads_configured() -> bool:
    """Set up here: hosted, the provider must support LinkedIn and the runtime
    must offer its tools to this caller; self-hosted, the config names an app."""
    from adloop.auth import get_credentials_provider
    from adloop.runtime import deployment_mode

    if deployment_mode() == "server":
        return hasattr(get_credentials_provider(), "linkedin_ads_credentials") and (
            "list_linkedin_ad_accounts" in _offered_tool_names()
        )
    return bool(current_config().linkedin_ads.client_id)


@_tool(title="List LinkedIn ad accounts", annotations=_READONLY, tags={"linkedin_ads"})
@_safe
def list_linkedin_ad_accounts() -> dict:
    """List the LinkedIn ad accounts the signed-in LinkedIn member has a role on.

    Per account: ad_account_id (what the other LinkedIn tools take), name,
    currency, status, type, whether it is a test account, and the member's
    role (VIEWER can read only).
    """
    from adloop.linkedin_ads.read import list_linkedin_ad_accounts as _impl

    return _impl(current_config())


@_tool(title="LinkedIn campaign groups", annotations=_READONLY, tags={"linkedin_ads"})
@_safe
def get_linkedin_campaign_groups(ad_account_id: str = "", include_archived: bool = False) -> dict:
    """List LinkedIn campaign groups with status, objective, budget, schedule and serving status.

    Insights flag active groups that cannot serve (billing, review, ended
    schedule).

    Args:
        ad_account_id: LinkedIn ad account id (from list_linkedin_ad_accounts).
            Empty uses linkedin_ads.ad_account_id from the config.
        include_archived: Also list archived and canceled groups.
    """
    from adloop.linkedin_ads.read import get_linkedin_campaign_groups as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, include_archived=include_archived)


@_tool(title="LinkedIn campaigns", annotations=_READONLY, tags={"linkedin_ads"})
@_safe
def get_linkedin_campaigns(
    ad_account_id: str = "",
    campaign_group_id: str = "",
    include_archived: bool = False,
    include_targeting: bool = False,
) -> dict:
    """List LinkedIn campaigns with type, objective, cost type, budgets, bid, schedule and serving status.

    Insights flag active campaigns that cannot serve, campaigns on the
    LinkedIn Audience Network (outside LinkedIn) and campaigns with
    audience expansion.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        campaign_group_id: Limit to one campaign group; empty means all.
        include_archived: Also list archived, completed and canceled campaigns.
        include_targeting: Add each campaign's raw targeting criteria
            (LinkedIn URNs for locations, job functions, industries, ...).
    """
    from adloop.linkedin_ads.read import get_linkedin_campaigns as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_group_id=campaign_group_id,
                 include_archived=include_archived, include_targeting=include_targeting)


@_tool(title="LinkedIn creatives", annotations=_READONLY, tags={"linkedin_ads"})
@_safe
def get_linkedin_creatives(
    ad_account_id: str = "",
    campaign_id: str = "",
    include_copy: bool = False,
    include_archived: bool = False,
) -> dict:
    """List LinkedIn creatives (ads) with status, review status, serving holds and the post they promote.

    Insights flag rejected creatives and active creatives held from serving.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        campaign_id: Limit to one campaign; empty means every campaign.
        include_copy: Also read each creative's headline, introduction text
            and landing page (one call per creative, at most 25).
        include_archived: Also list archived and canceled creatives.
    """
    from adloop.linkedin_ads.read import get_linkedin_creatives as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id,
                 include_copy=include_copy, include_archived=include_archived)


@_tool(title="LinkedIn campaign targeting", annotations=_READONLY, tags={"linkedin_ads"})
@_safe
def get_linkedin_targeting(
    ad_account_id: str = "",
    campaign_id: str = "",
    campaign_group_id: str = "",
    include_archived: bool = False,
) -> dict:
    """Who each LinkedIn campaign targets, in words: locations, job functions, seniorities, titles, skills, industries, company sizes, companies, matched audiences and exclusions, with names.

    Per campaign: a one-sentence summary ("Job functions: Operations,
    Engineering AND Company size: 51-200 employees AND Locations: Germany;
    excluding ..."), the include groups and excludes with each value's
    name, and whether audience expansion or the LinkedIn Audience Network
    widens it. Insights flag campaigns that target only places and
    languages, active campaigns with identical targeting (they bid against
    each other) and campaigns reaching beyond their targeting.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        campaign_id: One campaign; empty means every active, paused and
            draft campaign.
        campaign_group_id: Limit to one campaign group.
        include_archived: Also list archived, completed and canceled campaigns.
    """
    from adloop.linkedin_ads.targeting import get_linkedin_targeting as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id,
                 campaign_group_id=campaign_group_id, include_archived=include_archived)


@_tool(title="LinkedIn conversion tracking audit", annotations=_READONLY, tags={"linkedin_ads"})
@_safe
def get_linkedin_conversion_setup(
    ad_account_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
) -> dict:
    """Is LinkedIn conversion tracking working? The Insight Tag and the sites it was last seen on, every conversion (method, URL rule, attribution windows, value, last recorded, attached campaigns, conversions credited in the window) and the spending campaigns with no conversion attached.

    Insights flag a missing or silent Insight Tag, no conversions defined,
    conversions switched off, never recorded or not recorded for 30 days,
    conversions attached to no campaign, conversions the site sends that no
    ad got credit for, and website campaigns that spent without a
    conversion. Answers whether LinkedIn's conversion figures can be trusted.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        date_range_start: First day for credited conversions and spend,
            YYYY-MM-DD. Empty means 29 days before date_range_end.
        date_range_end: Last day (inclusive). Empty means yesterday.
    """
    from adloop.linkedin_ads.conversions import get_linkedin_conversion_setup as _impl

    return _impl(current_config(), ad_account_id=ad_account_id,
                 date_range_start=date_range_start, date_range_end=date_range_end)


@_tool(title="LinkedIn audiences", annotations=_READONLY, tags={"linkedin_ads"})
@_safe
def get_linkedin_audiences(ad_account_id: str = "", include_archived: bool = False) -> dict:
    """List a LinkedIn ad account's own audiences (uploaded lists, website and ad retargeting, predictive ones) with member count, status, and the campaigns that include or exclude each.

    Insights flag failed or expired audiences, above all those in active
    campaigns, audiences under LinkedIn's 300-member minimum, and ready ones
    no campaign uses.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        include_archived: Also list archived audiences.
    """
    from adloop.linkedin_ads.audiences import get_linkedin_audiences as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, include_archived=include_archived)


@_tool(title="Search LinkedIn targeting", annotations=_READONLY, tags={"linkedin_ads"})
@_safe
def search_linkedin_targeting(facet: str, query: str = "", limit: int = 25) -> dict:
    """Find LinkedIn targeting values (URNs with names) for one facet: places, job titles, skills, companies, industries, functions, seniorities, company sizes, languages and more.

    Facets with a text search (titles, skills, companies, locations,
    industries, schools, groups, interests) are searched by `query`; small
    facets (job_functions, seniorities, company_sizes, languages,
    years_of_experience, genders, age_ranges, company_revenue,
    company_growth) return their whole list, filtered by `query` when
    given. LinkedIn's title and skill search knows the English names.

    Args:
        facet: locations, profile_locations, languages, job_functions,
            seniorities, titles, past_titles, skills, industries,
            company_sizes, companies, past_companies, followed_companies,
            company_revenue, company_growth, company_category, degrees,
            fields_of_study, schools, member_groups, member_traits,
            interests, years_of_experience, age_ranges or genders.
        query: Text to search for ("Munich", "Construction Manager");
            empty lists a small facet whole.
        limit: Values to return (1-100, default 25).
    """
    from adloop.linkedin_ads.planning import search_linkedin_targeting as _impl

    return _impl(current_config(), facet=facet, query=query, limit=limit)


@_tool(title="Estimate a LinkedIn audience", annotations=_READONLY, tags={"linkedin_ads"})
@_safe
def estimate_linkedin_audience(
    ad_account_id: str = "",
    campaign_id: str = "",
    targeting: dict[str, list[str]] | None = None,
    exclude: dict[str, list[str]] | None = None,
    campaign_type: str = "sponsored_content",
    daily_budget: float | None = None,
) -> dict:
    """Size a LinkedIn audience and get LinkedIn's bid and budget guidance before launching or changing a campaign. Creates nothing.

    Returns the targeting as a sentence, the audience size, LinkedIn's
    suggested CPM and CPC bids (range and default), bid limits and daily
    budget limits, and the account's own recent CPM, CPC and CTR. With
    `daily_budget`: impressions and clicks per day and how many days the
    budget needs to reach the audience once. Insights flag audiences under
    LinkedIn's 300-member minimum, below its recommended 50,000, very broad
    ones, and budgets large enough to drive frequency up. LinkedIn returns
    its guidance in USD whatever the account currency; it is labelled, not
    converted.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        campaign_id: Start from this campaign's targeting.
        targeting: Facet → list of URNs from search_linkedin_targeting,
            e.g. {"locations": ["urn:li:geo:101282230"], "seniorities":
            ["urn:li:seniority:5"]}. Values in a facet are OR, facets are
            AND. With campaign_id, each facet given replaces the campaign's
            (an empty list removes it): a what-if. A location is required.
        exclude: Facet → URNs to leave out; with campaign_id it replaces
            that facet's exclusions.
        campaign_type: "sponsored_content" (default), "text_ads" or
            "message_ads" (priced per message sent: the guidance is
            cost_per_send).
        daily_budget: Optional daily budget in the account currency.
    """
    from adloop.linkedin_ads.planning import estimate_linkedin_audience as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, targeting=targeting,
                 exclude=exclude, campaign_type=campaign_type, daily_budget=daily_budget)


@_tool(title="LinkedIn audience demographics", annotations=_READONLY, tags={"linkedin_ads"})
@_safe
def get_linkedin_demographics(
    ad_account_id: str = "",
    dimension: str = "overview",
    date_range_start: str = "",
    date_range_end: str = "",
    campaign_id: str = "",
    limit: int = 25,
) -> dict:
    """Who saw the LinkedIn ads: impressions, clicks and spend by job function, seniority, industry, company size, company, job title, country, region or county, with readable names.

    "overview" returns the top 5 job functions, seniorities, industries and
    company sizes in one call. Per segment: impressions, share of
    impressions, clicks, landing page clicks, spend, conversions, leads,
    CTR; plus the account totals and how much of them the rows cover.
    LinkedIn's demographics are approximate and attribute spend and clicks
    only in part, so compare segments on impressions and share.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        dimension: "overview" (default), "job_function", "seniority",
            "industry", "company_size", "company", "job_title", "country",
            "region" or "county".
        date_range_start: First day, YYYY-MM-DD. Empty means 29 days before
            date_range_end.
        date_range_end: Last day (inclusive). Empty means the day before
            yesterday (demographics arrive 24 to 48 hours late).
        campaign_id: Limit to one campaign; empty means the whole account.
        limit: Rows per dimension (1-100, default 25; overview shows 5).
    """
    from adloop.linkedin_ads.demographics import get_linkedin_demographics as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, dimension=dimension,
                 date_range_start=date_range_start, date_range_end=date_range_end,
                 campaign_id=campaign_id, limit=limit)


@_tool(title="LinkedIn Ads performance", annotations=_READONLY, tags={"linkedin_ads"})
@_safe
def get_linkedin_performance(
    ad_account_id: str = "",
    level: str = "campaign",
    date_range_start: str = "",
    date_range_end: str = "",
    breakdown: str = "",
    campaign_id: str = "",
    compact: bool = False,
) -> dict:
    """LinkedIn Ads performance: spend, impressions, reach, frequency, clicks, CTR, CPC, CPM, conversions, CPA, leads, cost per lead, by day, device, placement or carousel card.

    Rows per entity for the chosen level with names and statuses joined,
    totals and insights (spend without conversions or leads, no conversion
    tracking, spend under paused campaigns, high frequency, spend on
    phones, Audience Network spend and CTR). Rows add average dwell time
    and, where the format ran, video completions, lead form opens and
    completion rate, and message ad sends and opens. Reach and frequency
    exist only for windows of up to 92 days and not per device, placement
    or card; totals carry the window's reach. Days are UTC.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        level: "account", "campaign_group", "campaign" (default) or "creative".
        date_range_start: First day, YYYY-MM-DD. Empty means 29 days before
            date_range_end.
        date_range_end: Last day (inclusive). Empty means yesterday.
        breakdown: Optional "date" (daily rows), "device", "placement"
            (LinkedIn or the Audience Network) or "carousel_card".
        campaign_id: Limit campaign or creative rows to one campaign.
        compact: Totals, top 10 rows by spend and zero-conversion spenders
            instead of every row.
    """
    from adloop.linkedin_ads.read import get_linkedin_performance as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, level=level,
                 date_range_start=date_range_start, date_range_end=date_range_end,
                 breakdown=breakdown, campaign_id=campaign_id, compact=compact)


@_tool(title="Draft pausing a LinkedIn Ads entity", annotations=_WRITE, tags={"linkedin_ads"})
@_safe
def pause_linkedin_entity(ad_account_id: str = "", entity_type: str = "", entity_id: str = "") -> dict:
    """Draft pausing a LinkedIn campaign group, campaign or ad (preview only).

    The preview names the entity and its current status. An ad that is in
    LinkedIn's review can't be paused. The returned plan_id is applied with
    confirm_and_apply, which refuses if the status changed since the preview.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        entity_type: "campaign_group", "campaign" or "creative" (an ad).
        entity_id: The numeric id from the read tools.
    """
    from adloop.linkedin_ads.write import draft_linkedin_status as _impl

    return _impl(current_config(), action="pause", ad_account_id=ad_account_id,
                 entity_type=entity_type, entity_id=entity_id)


@_tool(title="Draft enabling a LinkedIn Ads entity", annotations=_WRITE, tags={"linkedin_ads"})
@_safe
def enable_linkedin_entity(ad_account_id: str = "", entity_type: str = "", entity_id: str = "") -> dict:
    """Draft enabling a paused LinkedIn campaign group, campaign or ad, or launching a draft (preview only).

    Warnings name a paused parent or a serving hold (billing, review) that
    would still keep it from delivering. Launching a DRAFT campaign or ad
    needs a double confirmation. The returned plan_id is applied with
    confirm_and_apply, which refuses if the status changed since the preview.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        entity_type: "campaign_group", "campaign" or "creative" (an ad).
        entity_id: The numeric id from the read tools.
    """
    from adloop.linkedin_ads.write import draft_linkedin_status as _impl

    return _impl(current_config(), action="enable", ad_account_id=ad_account_id,
                 entity_type=entity_type, entity_id=entity_id)


@_tool(title="Draft LinkedIn campaign changes", annotations=_WRITE, tags={"linkedin_ads"})
@_safe
def update_linkedin_campaign(
    ad_account_id: str = "",
    campaign_id: str = "",
    daily_budget: float | None = None,
    total_budget: float | None = None,
    bid: float | None = None,
    end_date: str = "",
    remove_total_budget: bool = False,
    remove_end_date: bool = False,
) -> dict:
    """Draft a new daily budget, total budget, bid or end date for a LinkedIn campaign (preview only).

    Only the fields given change. The daily budget is capped by
    max_daily_budget and LinkedIn may spend up to 150 % of it on a strong
    day. A bid raise is capped by max_bid_increase_pct; campaigns on
    automated bidding (Maximum delivery) have no bid to set. Removing the
    total budget or the end date needs a double confirmation. LinkedIn's
    days are UTC: the campaign runs until the end of end_date in UTC.
    confirm_and_apply refuses if any of these fields changed in LinkedIn
    since the preview.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        campaign_id: The campaign's id (get_linkedin_campaigns).
        daily_budget: New daily budget in the account currency.
        total_budget: New lifetime budget in the account currency. On a
            campaign without a daily budget, its share per day until the end
            date is checked against the daily cap.
        bid: New bid, target cost or cost cap per the campaign's bidding,
            in the account currency.
        end_date: New last day, YYYY-MM-DD.
        remove_total_budget: Remove the lifetime budget (no lifetime limit).
        remove_end_date: Remove the end date (runs until paused).
    """
    from adloop.linkedin_ads.write import draft_linkedin_campaign_update as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id,
                 daily_budget=daily_budget, total_budget=total_budget, bid=bid, end_date=end_date,
                 remove_total_budget=remove_total_budget, remove_end_date=remove_end_date)


@_tool(title="Draft LinkedIn campaign group changes", annotations=_WRITE, tags={"linkedin_ads"})
@_safe
def update_linkedin_campaign_group(
    ad_account_id: str = "",
    campaign_group_id: str = "",
    total_budget: float | None = None,
    end_date: str = "",
    remove_end_date: bool = False,
) -> dict:
    """Draft a new total budget or end date for a LinkedIn campaign group (preview only).

    The group's total budget caps all its campaigns together; its end date
    stops all of them at the end of that day in UTC. Removing the end date
    needs a double confirmation. confirm_and_apply refuses if the budget or
    schedule changed in LinkedIn since the preview.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        campaign_group_id: The group's id (get_linkedin_campaign_groups).
        total_budget: New total budget in the account currency. In a group
            with budget optimization, its share per day until the end date is
            checked against the daily cap.
        end_date: New last day, YYYY-MM-DD.
        remove_end_date: Remove the end date.
    """
    from adloop.linkedin_ads.write import draft_linkedin_campaign_group_update as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_group_id=campaign_group_id,
                 total_budget=total_budget, end_date=end_date, remove_end_date=remove_end_date)


@_tool(title="Draft a LinkedIn campaign group", annotations=_WRITE, tags={"linkedin_ads"})
@_safe
def draft_linkedin_campaign_group(
    ad_account_id: str = "",
    name: str = "",
    start_date: str = "",
    end_date: str = "",
    total_budget: float | None = None,
) -> dict:
    """Draft a new LinkedIn campaign group (created as a draft; preview only).

    A group bundles campaigns under one schedule and, optionally, one total
    budget (LinkedIn needs an end date with it). It is created in DRAFT and
    runs nothing until it is launched with enable_linkedin_entity.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        name: The group's name.
        start_date: First day, YYYY-MM-DD (UTC). Empty starts in a few minutes.
        end_date: Optional last day, YYYY-MM-DD; required with total_budget.
        total_budget: Optional total for all the group's campaigns, in the
            account currency.
    """
    from adloop.linkedin_ads.create import draft_linkedin_campaign_group as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, name=name, start_date=start_date,
                 end_date=end_date, total_budget=total_budget)


@_tool(title="Draft a LinkedIn campaign", annotations=_WRITE, tags={"linkedin_ads"})
@_safe
def draft_linkedin_campaign(
    ad_account_id: str = "",
    campaign_group_id: str = "",
    name: str = "",
    objective: str = "",
    ad_format: str = "single_image",
    targeting: dict | None = None,
    exclude: dict | None = None,
    language: str = "en",
    country: str = "",
    daily_budget: float | None = None,
    total_budget: float | None = None,
    bidding: str = "automated",
    bid: float | None = None,
    cost_type: str = "",
    start_date: str = "",
    end_date: str = "",
    audience_network: bool = False,
    audience_expansion: bool = False,
    organization_id: str = "",
) -> dict:
    """Draft a new LinkedIn campaign with targeting, budget and bidding (created as a draft; preview only).

    Build the targeting with search_linkedin_targeting and size it with
    estimate_linkedin_audience first; a location is required, and the
    LinkedIn interface language targeted is `language`/`country` unless
    targeting sets it. LinkedIn allows one per campaign; members who use
    LinkedIn in English need a second campaign, which the preview says. The campaign is created in DRAFT inside an existing group and
    runs nothing until it and an ad are launched with enable_linkedin_entity.
    The LinkedIn Audience Network and audience expansion stay off unless
    asked for. The daily budget is capped by max_daily_budget. Sponsored
    Content runs under the ad account's company page (organization_id to
    choose another).

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        campaign_group_id: The group (get_linkedin_campaign_groups or
            draft_linkedin_campaign_group).
        name: The campaign's name.
        objective: "brand_awareness", "website_visits", "engagement",
            "lead_generation", "website_conversions" or "video_views".
        ad_format: "single_image" (default), "video", "carousel", "document"
            (Sponsored Content promoting a company page post) or "text_ad".
        targeting: Facet → list of URNs, e.g. {"locations":
            ["urn:li:geo:101282230"], "job_functions": [...], "seniorities": [...]}.
        exclude: Facet → URNs to exclude.
        language: Two-letter language of the ads (de, en).
        country: Two-letter country of the locale (DE, US); empty picks the
            usual one for the language.
        daily_budget: Daily budget in the account currency.
        total_budget: Optional lifetime budget (with an end_date when there
            is no daily budget; its share per day is then checked against the
            daily cap).
        bidding: "automated" (default, LinkedIn bids for the objective),
            "manual" (your bid per click or per 1,000 impressions) or
            "target_cost" (website visits and engagement).
        bid: The bid for manual or target cost bidding.
        cost_type: "CPC" or "CPM" for manual bidding (default CPC, CPM for
            brand awareness).
        start_date: First day, YYYY-MM-DD (UTC). Empty starts in a few minutes
            once launched.
        end_date: Optional last day, YYYY-MM-DD.
        audience_network: Also show in LinkedIn's partner apps and sites.
        audience_expansion: Also reach people similar to the targeting.
        organization_id: Company page id for Sponsored Content when it is not
            the ad account's own.
    """
    from adloop.linkedin_ads.create import draft_linkedin_campaign as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_group_id=campaign_group_id, name=name,
                 objective=objective, ad_format=ad_format, targeting=targeting, exclude=exclude,
                 language=language, country=country, daily_budget=daily_budget, total_budget=total_budget,
                 bidding=bidding, bid=bid, cost_type=cost_type, start_date=start_date, end_date=end_date,
                 audience_network=audience_network, audience_expansion=audience_expansion,
                 organization_id=organization_id)


@_tool(title="Draft a LinkedIn ad", annotations=_WRITE, tags={"linkedin_ads"})
@_safe
def draft_linkedin_ad(
    ad_account_id: str = "",
    campaign_id: str = "",
    name: str = "",
    post: str = "",
    headline: str = "",
    description: str = "",
    landing_page: str = "",
    lead_form_id: str = "",
    call_to_action: str = "LEARN_MORE",
) -> dict:
    """Draft a LinkedIn ad (created as a draft; preview only).

    Sponsored Content promotes an existing company page post: give `post`
    as urn:li:share:<id> or urn:li:ugcPost:<id> (or a link containing one);
    its text and link come from the post. In a lead generation campaign the
    ad also opens a lead form (`lead_form_id`, button `call_to_action`). A
    text ad takes `headline` (at most 25 characters), `description` (at
    most 75) and a reachable `landing_page`. The ad is created in DRAFT and
    runs nothing until it is launched with enable_linkedin_entity.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        campaign_id: The campaign (get_linkedin_campaigns or draft_linkedin_campaign).
        name: Optional name shown in Campaign Manager.
        post: The company page post to promote (Sponsored Content).
        headline: Text ad headline.
        description: Text ad description.
        landing_page: Text ad landing page.
        lead_form_id: Lead form for a lead generation campaign
            (get_linkedin_lead_forms or draft_linkedin_lead_form).
        call_to_action: The form button: APPLY, DOWNLOAD, VIEW_QUOTE,
            LEARN_MORE (default), SIGN_UP, SUBSCRIBE, REGISTER, JOIN, ATTEND
            or REQUEST_DEMO.
    """
    from adloop.linkedin_ads.create import draft_linkedin_ad as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, name=name, post=post,
                 headline=headline, description=description, landing_page=landing_page,
                 lead_form_id=lead_form_id, call_to_action=call_to_action)


@_tool(title="LinkedIn lead forms", annotations=_READONLY, tags={"linkedin_ads"})
@_safe
def get_linkedin_lead_forms(ad_account_id: str = "", include_archived: bool = False) -> dict:
    """The ad account's lead forms: state, headline, questions, privacy link and thank-you page.

    Submitted leads are not read here; that needs LinkedIn's separate Lead
    Sync product.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        include_archived: Also list archived forms.
    """
    from adloop.linkedin_ads.lead_forms import get_linkedin_lead_forms as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, include_archived=include_archived)


@_tool(title="Draft a LinkedIn lead form", annotations=_WRITE, tags={"linkedin_ads"})
@_safe
def draft_linkedin_lead_form(
    ad_account_id: str = "",
    name: str = "",
    headline: str = "",
    description: str = "",
    questions: list | None = None,
    privacy_policy_url: str = "",
    thank_you_message: str = "",
    thank_you_link: str = "",
    language: str = "en",
    country: str = "",
    consent_text: str = "",
) -> dict:
    """Draft a new LinkedIn lead form (preview only).

    Questions are predefined fields LinkedIn fills from the member's
    profile (first_name, last_name, email, work_email, phone, work_phone,
    company, job_title, job_function, seniority, company_size, industry,
    country, city, state, zip_code, linkedin_profile) or custom ones as
    {"text": "...", "options": [...]} (options make it multiple choice),
    at most 12. A privacy policy link is required. The form shows nowhere
    until a launched lead generation ad opens it, and stays fully editable
    until then.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        name: Internal name (Campaign Manager).
        headline: Shown at the top of the form, at most 60 characters.
        description: Optional text under it, at most 160 characters.
        questions: The questions, in order.
        privacy_policy_url: Your privacy policy.
        thank_you_message: Optional message after submitting, at most 300 characters.
        thank_you_link: Optional link on the thank-you screen.
        language: Two-letter language of the form (de, en).
        country: Two-letter country of the locale; empty picks the usual one.
        consent_text: Optional checkbox text, e.g. agreeing to be contacted.
    """
    from adloop.linkedin_ads.lead_forms import draft_linkedin_lead_form as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, name=name, headline=headline,
                 description=description, questions=questions, privacy_policy_url=privacy_policy_url,
                 thank_you_message=thank_you_message, thank_you_link=thank_you_link, language=language,
                 country=country, consent_text=consent_text)


@_tool(title="Draft LinkedIn lead form changes", annotations=_WRITE, tags={"linkedin_ads"})
@_safe
def update_linkedin_lead_form(
    ad_account_id: str = "",
    lead_form_id: str = "",
    headline: str = "",
    description: str = "",
    privacy_policy_url: str = "",
    thank_you_message: str = "",
    thank_you_link: str = "",
    archive: bool = False,
) -> dict:
    """Draft changes to a LinkedIn lead form's texts and links, or archive it (preview only).

    These fields stay editable after ads use the form. Archiving stops it
    collecting leads, can't be undone and needs a double confirmation.
    confirm_and_apply refuses if the form changed since the preview.

    Args:
        ad_account_id: LinkedIn ad account id. Empty uses the config default.
        lead_form_id: The form (get_linkedin_lead_forms).
        headline: New headline, at most 60 characters.
        description: New description, at most 160 characters.
        privacy_policy_url: New privacy policy link.
        thank_you_message: New thank-you message.
        thank_you_link: New link on the thank-you screen.
        archive: Archive the form (on its own, without other changes).
    """
    from adloop.linkedin_ads.lead_forms import draft_linkedin_lead_form_update as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, lead_form_id=lead_form_id, headline=headline,
                 description=description, privacy_policy_url=privacy_policy_url,
                 thank_you_message=thank_you_message, thank_you_link=thank_you_link, archive=archive)


# ---------------------------------------------------------------------------
# Meta Ads Tools
# ---------------------------------------------------------------------------
# Marketing API on the Graph API. ``ad_account_id`` falls back to
# meta_ads.ad_account_id.


def _meta_ads_set_up(config) -> bool:
    """Self-hosted: a token was stored, or the config names an account or app."""
    from adloop.config import _resolve_path

    cfg = config.meta_ads
    return bool(cfg.app_id or cfg.ad_account_id) or _resolve_path(cfg.token_path).is_file()


def _meta_ads_configured() -> bool:
    """Set up here: hosted, the provider must support Meta and the runtime
    must offer its tools to this caller; self-hosted, see _meta_ads_set_up."""
    from adloop.auth import get_credentials_provider
    from adloop.runtime import deployment_mode

    if deployment_mode() == "server":
        return hasattr(get_credentials_provider(), "meta_ads_credentials") and (
            "list_meta_ad_accounts" in _offered_tool_names()
        )
    return _meta_ads_set_up(current_config())


@_tool(title="List Meta ad accounts", annotations=_READONLY, tags={"meta_ads"})
@_safe
def list_meta_ad_accounts() -> dict:
    """List the Meta (Facebook and Instagram) ad accounts the access token reaches.

    Per account: ad_account_id (what the other Meta tools take), name,
    business, currency, time zone, status with the reason when Meta disabled
    it, and the account spending limit. Insights flag accounts that cannot
    deliver.
    """
    from adloop.meta_ads.read import list_meta_ad_accounts as _impl

    return _impl(current_config())


@_tool(title="Meta campaigns", annotations=_READONLY, tags={"meta_ads"})
@_safe
def get_meta_campaigns(ad_account_id: str = "", include_archived: bool = False) -> dict:
    """List Meta campaigns with objective, status, delivery status, budget, bid strategy, dates and issues.

    budget_level says whether the campaign holds the budget or its ad sets
    do. Insights flag campaigns with delivery issues, campaigns past their
    end date and special ad categories.

    Args:
        ad_account_id: Meta ad account id, with or without act_ (from
            list_meta_ad_accounts). Empty uses meta_ads.ad_account_id from
            the config.
        include_archived: Also list archived campaigns.
    """
    from adloop.meta_ads.read import get_meta_campaigns as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, include_archived=include_archived)


@_tool(title="Meta ad sets", annotations=_READONLY, tags={"meta_ads"})
@_safe
def get_meta_ad_sets(
    ad_account_id: str = "",
    campaign_id: str = "",
    include_archived: bool = False,
    include_targeting: bool = False,
) -> dict:
    """List Meta ad sets with optimization goal, conversion event, budget, bid, dates, optimization window, learning stage and who they target, in words.

    The targeting summary names locations, ages, genders, custom audiences,
    interests, placements and exclusions. Insights flag delivery issues,
    ad sets in the learning phase or learning limited, and Advantage+
    audience, which lets Meta go beyond the chosen audience.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        campaign_id: Limit to one campaign; empty means every campaign.
        include_archived: Also list archived ad sets.
        include_targeting: Add each ad set's raw targeting as Meta stores it.
    """
    from adloop.meta_ads.read import get_meta_ad_sets as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id,
                 include_archived=include_archived, include_targeting=include_targeting)


@_tool(title="Meta ads", annotations=_READONLY, tags={"meta_ads"})
@_safe
def get_meta_ads(
    ad_account_id: str = "",
    campaign_id: str = "",
    ad_set_id: str = "",
    include_copy: bool = False,
    include_archived: bool = False,
) -> dict:
    """List Meta ads with status, delivery status, review feedback and issues, and their texts and links on request.

    Insights flag rejected ads with the reason, ads with delivery issues and
    ads still in review.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        campaign_id: Limit to one campaign.
        ad_set_id: Limit to one ad set (in place of campaign_id).
        include_copy: Add each ad's primary texts, headlines, descriptions,
            links, call to action and preview image address.
        include_archived: Also list archived ads.
    """
    from adloop.meta_ads.read import get_meta_ads as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, ad_set_id=ad_set_id,
                 include_copy=include_copy, include_archived=include_archived)


@_tool(title="Meta performance", annotations=_READONLY, tags={"meta_ads"})
@_safe
def get_meta_performance(
    ad_account_id: str = "",
    level: str = "campaign",
    date_range_start: str = "",
    date_range_end: str = "",
    breakdown: str = "",
    campaign_id: str = "",
    ad_set_id: str = "",
    compact: bool = False,
) -> dict:
    """Meta Ads results per account, campaign, ad set or ad: spend, impressions, reach, frequency, link clicks, CPM, results and cost per result, purchases, purchase value and ROAS, leads and cost per lead.

    Totals cover the whole window as Meta counts them, with reach of the
    window rather than a sum. result_type and action_types name the event
    behind each conversion figure, and attribution_settings the click and
    view windows it was counted in. Insights flag spend without results, high
    frequency, ads ranked below average, spend on the Audience Network and
    mixed attribution settings. The figures cover Meta only and are reported
    separately from other ad platforms.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        level: account, campaign, ad_set or ad.
        date_range_start: First day, YYYY-MM-DD, in the account's time zone.
            Empty means 29 days before date_range_end. Meta keeps 37 months.
        date_range_end: Last day (inclusive). Empty means yesterday.
        breakdown: Split each row by date (one row per day), age, gender,
            age_gender, country, region, placement or device. Empty means one
            row per entity.
        campaign_id: Limit campaign, ad_set and ad reports to one campaign.
        ad_set_id: Limit ad_set and ad reports to one ad set.
        compact: Return the ten rows with the most spend and the ten
            spending rows without a result in place of every row.
    """
    from adloop.meta_ads.read import get_meta_performance as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, level=level,
                 date_range_start=date_range_start, date_range_end=date_range_end, breakdown=breakdown,
                 campaign_id=campaign_id, ad_set_id=ad_set_id, compact=compact)


@_tool(title="Meta change history", annotations=_READONLY, tags={"meta_ads"})
@_safe
def get_meta_change_history(
    ad_account_id: str = "",
    campaign_id: str = "",
    ad_set_id: str = "",
    category: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    limit: int = 100,
) -> dict:
    """Who changed what in a Meta ad account, and when: budgets, bids, targeting, statuses, ads, with old and new value, the person and the tool.

    Newest first, in the account's time zone. by_meta marks what Meta did
    itself, such as review results. Insights flag budget and bid changes, ad
    sets edited in the last 7 days in a way that can restart the learning
    phase, and rejected ads. Start here when spend or results moved.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        campaign_id: Only this campaign with its ad sets and ads.
        ad_set_id: Only this ad set with its ads (in place of campaign_id).
        category: Only account, campaign, ad_set, ad, budget, bid, status,
            targeting, audience or dates.
        date_range_start: First day, YYYY-MM-DD, in the account's time zone.
            Empty means 29 days before date_range_end.
        date_range_end: Last day (inclusive). Empty means today.
        limit: Changes to return (1-1000, default 100).
    """
    from adloop.meta_ads.history import get_meta_change_history as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, ad_set_id=ad_set_id,
                 category=category, date_range_start=date_range_start, date_range_end=date_range_end, limit=limit)


@_tool(title="Meta conversion tracking audit", annotations=_READONLY, tags={"meta_ads"})
@_safe
def get_meta_conversion_setup(ad_account_id: str = "") -> dict:
    """Is Meta conversion tracking working? The pixels with the last event Meta received, custom conversions with their rule, the events ad sets optimize for, and the website events credited to the ads in the last 30 days.

    Insights flag a missing pixel, pixels that never sent an event or fell
    silent for 7 days, active ad sets optimizing for such a pixel, custom
    conversions never recorded, and spend without a single website event.
    Which events a pixel receives, and their quality, is only in Meta's
    Events Manager.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
    """
    from adloop.meta_ads.conversions import get_meta_conversion_setup as _impl

    return _impl(current_config(), ad_account_id=ad_account_id)


@_tool(title="Meta audiences", annotations=_READONLY, tags={"meta_ads"})
@_safe
def get_meta_audiences(ad_account_id: str = "") -> dict:
    """List a Meta ad account's custom, lookalike and saved audiences with size, whether ads can use them, what a lookalike is based on, and the ad sets that include or exclude each.

    Sizes are Meta's rounded ranges; no member of an audience is ever read.
    Insights flag audiences ads cannot use, above all those set in active ad
    sets, audiences whose last update had a problem, and unused ones.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
    """
    from adloop.meta_ads.audiences import get_meta_audiences as _impl

    return _impl(current_config(), ad_account_id=ad_account_id)


@_tool(title="Search Meta targeting", annotations=_READONLY, tags={"meta_ads"})
@_safe
def search_meta_targeting(
    query: str = "",
    kind: str = "detailed",
    country: str = "",
    related_to: list[dict[str, str]] | None = None,
    limit: int = 25,
    ad_account_id: str = "",
) -> dict:
    """Find Meta targeting values by name: interests, behaviors, job titles, employers, industries, places and languages, with the ids estimate_meta_audience takes.

    Args:
        query: Text to search for ("running shoes", "Berlin"). Optional with
            related_to.
        kind: detailed (every interest, behavior and demographic value,
            default) or one of interests, behaviors, job_titles, employers,
            industries, life_events, fields_of_study, schools,
            education_level, family_status, relationship_status, income;
            places, countries, regions, cities, zips; or languages.
        country: Two-letter code that narrows places ("DE").
        related_to: Get values related to these instead of searching, as
            [{"type": "interests", "id": "6003526234370"}].
        limit: Values to return (1-100, default 25).
        ad_account_id: Meta ad account id. Empty uses the config default.
    """
    from adloop.meta_ads.planning import search_meta_targeting as _impl

    return _impl(current_config(), query=query, kind=kind, country=country, related_to=related_to, limit=limit,
                 ad_account_id=ad_account_id)


@_tool(title="Estimate a Meta audience", annotations=_READONLY, tags={"meta_ads"})
@_safe
def estimate_meta_audience(
    ad_account_id: str = "",
    ad_set_id: str = "",
    countries: list[str] | None = None,
    locations: list[dict[str, Any]] | None = None,
    exclude_locations: list[dict[str, Any]] | None = None,
    age_min: int = 18,
    age_max: int = 65,
    gender: str = "",
    languages: list[int] | None = None,
    detailed: list[dict[str, str]] | None = None,
    also_match: list[dict[str, str]] | None = None,
    exclude_detailed: list[dict[str, str]] | None = None,
    custom_audiences: list[str] | None = None,
    exclude_custom_audiences: list[str] | None = None,
    platforms: list[str] | None = None,
    daily_budget: float | None = None,
) -> dict:
    """How many people a Meta targeting reaches, before an ad set exists or for one that does. Creates nothing.

    Returns Meta's range of people and the targeting in Meta's own words, so
    a misunderstanding shows. With `daily_budget`: impressions and link
    clicks per day at the prices this ad account paid in the last 90 days.
    Meta never reports fewer than 1,000 people. Values Meta no longer offers
    are refused by name.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        ad_set_id: Size this ad set's own targeting; leave the other
            targeting arguments out.
        countries: Two-letter codes, e.g. ["DE", "AT"].
        locations: Smaller places from search_meta_targeting, e.g.
            [{"type": "city", "key": "576134", "radius_km": 25}]; radius_km
            (17-80) is for cities. Don't add a place inside a country that is
            in `countries`: Meta refuses overlaps.
        exclude_locations: Places to leave out, in the same form.
        age_min: 13 to 65, default 18.
        age_max: 13 to 65, where 65 means 65 and older.
        gender: "men" or "women"; empty means all.
        languages: Keys from search_meta_targeting with kind "languages".
        detailed: Interests, behaviors and demographics, e.g.
            [{"type": "interests", "id": "6003526234370"}]. A person matching
            any of them counts.
        also_match: A second list: people must match one of these as well.
        exclude_detailed: People matching any of these are left out.
        custom_audiences: Audience ids from get_meta_audiences.
        exclude_custom_audiences: Audience ids to leave out.
        platforms: facebook, instagram, messenger, audience_network, threads
            or whatsapp; empty means all that Meta picks.
        daily_budget: Optional daily budget in the account currency.
    """
    from adloop.meta_ads.planning import estimate_meta_audience as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, ad_set_id=ad_set_id, countries=countries,
                 locations=locations, exclude_locations=exclude_locations, age_min=age_min, age_max=age_max,
                 gender=gender, languages=languages, detailed=detailed, also_match=also_match,
                 exclude_detailed=exclude_detailed, custom_audiences=custom_audiences,
                 exclude_custom_audiences=exclude_custom_audiences, platforms=platforms, daily_budget=daily_budget)


@_tool(title="Meta recommendations", annotations=_READONLY, tags={"meta_ads"})
@_safe
def get_meta_recommendations(ad_account_id: str = "") -> dict:
    """Meta's own recommendations for an ad account and its opportunity score, with what each one applies to.

    The score says how far the account follows Meta's suggestions, not how
    well its ads perform, and many suggestions raise the budget or hand
    decisions to Meta: check each against get_meta_performance before
    repeating it as advice. They are applied in Meta's Ads Manager.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
    """
    from adloop.meta_ads.recommendations import get_meta_recommendations as _impl

    return _impl(current_config(), ad_account_id=ad_account_id)


@_tool(title="Draft pausing a Meta Ads entity", annotations=_WRITE, tags={"meta_ads"})
@_safe
def pause_meta_entity(ad_account_id: str = "", entity_type: str = "", entity_id: str = "") -> dict:
    """Draft pausing a Meta campaign, ad set or ad (preview only).

    Pausing a campaign or ad set stops every ad in it. The returned plan_id
    is applied with confirm_and_apply, which refuses if the status changed
    since the preview. Needs a token with the ads_management permission.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        entity_type: "campaign", "ad_set" or "ad".
        entity_id: The numeric id from the read tools.
    """
    from adloop.meta_ads.write import draft_meta_status as _impl

    return _impl(current_config(), action="pause", ad_account_id=ad_account_id,
                 entity_type=entity_type, entity_id=entity_id)


@_tool(title="Draft enabling a Meta Ads entity", annotations=_WRITE, tags={"meta_ads"})
@_safe
def enable_meta_entity(ad_account_id: str = "", entity_type: str = "", entity_id: str = "") -> dict:
    """Draft enabling a paused Meta campaign, ad set or ad (preview only).

    The preview names the budget that starts to spend. Warnings name a
    paused parent, a passed end date, a rejected ad or a billing problem
    that would still keep it from delivering. The returned plan_id is
    applied with confirm_and_apply, which refuses if the status changed
    since the preview. Needs a token with the ads_management permission.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        entity_type: "campaign", "ad_set" or "ad".
        entity_id: The numeric id from the read tools.
    """
    from adloop.meta_ads.write import draft_meta_status as _impl

    return _impl(current_config(), action="enable", ad_account_id=ad_account_id,
                 entity_type=entity_type, entity_id=entity_id)


@_tool(title="Draft Meta campaign changes", annotations=_WRITE, tags={"meta_ads"})
@_safe
def update_meta_campaign(
    ad_account_id: str = "",
    campaign_id: str = "",
    daily_budget: float | None = None,
    lifetime_budget: float | None = None,
    spending_limit: float | None = None,
    remove_spending_limit: bool = False,
    name: str = "",
) -> dict:
    """Draft a new budget, spending limit or name for a Meta campaign (preview only).

    A budget only for a campaign that holds its own budget (budget_level "campaign"
    in get_meta_campaigns); otherwise use update_meta_ad_set. Daily stays
    daily and lifetime stays lifetime. The daily budget is capped by
    max_daily_budget, and so is what is left of a lifetime budget per day
    until the end. confirm_and_apply refuses if these fields changed at Meta
    since the preview. Needs a token with the ads_management permission.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        campaign_id: The campaign's id (get_meta_campaigns).
        daily_budget: New daily budget in the account currency.
        lifetime_budget: New lifetime budget in the account currency, at
            least 10 % above what is spent already.
        spending_limit: Most the campaign may spend in all, in the account
            currency. Not for lifetime budgets: they already are that limit.
        remove_spending_limit: Remove that limit (double confirmation).
        name: New campaign name.
    """
    from adloop.meta_ads.write import draft_meta_campaign_update as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id,
                 daily_budget=daily_budget, lifetime_budget=lifetime_budget, spending_limit=spending_limit,
                 remove_spending_limit=remove_spending_limit, name=name)


@_tool(title="Draft Meta ad set changes", annotations=_WRITE, tags={"meta_ads"})
@_safe
def update_meta_ad_set(
    ad_account_id: str = "",
    ad_set_id: str = "",
    daily_budget: float | None = None,
    lifetime_budget: float | None = None,
    bid: float | None = None,
    end_date: str = "",
    remove_end_date: bool = False,
    name: str = "",
) -> dict:
    """Draft a new budget, bid, end date or name for a Meta ad set (preview only).

    Only the fields given change. A budget only for an ad set that holds its
    own (budget_level "ad_set" in get_meta_ad_sets); otherwise use
    update_meta_campaign. A bid only where the bid strategy takes one (cost
    cap or bid cap), raised by at most max_bid_increase_pct. Larger changes
    can put the ad set back into the learning phase. confirm_and_apply
    refuses if these fields changed at Meta since the preview. Needs a token
    with the ads_management permission. The audience is changed with
    update_meta_ad_set_audience.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        ad_set_id: The ad set's id (get_meta_ad_sets).
        daily_budget: New daily budget in the account currency, capped by
            max_daily_budget.
        lifetime_budget: New lifetime budget in the account currency, at
            least 10 % above what is spent already; what is left per day
            until the end counts against the same cap.
        bid: New cost cap or bid cap in the account currency.
        end_date: New last day, YYYY-MM-DD, in the account's time zone.
        remove_end_date: Run until paused (double confirmation; not with a
            lifetime budget).
        name: New ad set name.
    """
    from adloop.meta_ads.write import draft_meta_ad_set_update as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, ad_set_id=ad_set_id, daily_budget=daily_budget,
                 lifetime_budget=lifetime_budget, bid=bid, end_date=end_date, remove_end_date=remove_end_date, name=name)


@_tool(title="Draft a new audience for a Meta ad set", annotations=_WRITE, tags={"meta_ads"})
@_safe
def update_meta_ad_set_audience(
    ad_account_id: str = "",
    ad_set_id: str = "",
    countries: list[str] | None = None,
    locations: list[dict[str, Any]] | None = None,
    exclude_locations: list[dict[str, Any]] | None = None,
    age_min: int | None = None,
    age_max: int | None = None,
    gender: str = "",
    languages: list[int] | None = None,
    detailed: list[dict[str, str]] | None = None,
    also_match: list[dict[str, str]] | None = None,
    exclude_detailed: list[dict[str, str]] | None = None,
    custom_audiences: list[str] | None = None,
    exclude_custom_audiences: list[str] | None = None,
    advantage_audience: bool | None = None,
    platforms: list[str] | None = None,
    beneficiary: str = "",
    payer: str = "",
) -> dict:
    """Draft a new audience or new platforms for an existing Meta ad set (preview only).

    Only the parts given change; each one replaces what is there, and an
    empty list clears it. countries and locations are one part, detailed and
    also_match another. The preview shows the audience before and after in
    Meta's own words. The change puts the ad set back into the learning
    phase; a copy (copy_meta_entity) keeps the old audience running next to
    it. confirm_and_apply refuses if the audience changed at Meta since the
    preview. Needs a token with the ads_management permission.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        ad_set_id: The ad set's id (get_meta_ad_sets).
        countries: Two-letter codes, e.g. ["DE", "AT"].
        locations: Smaller places from search_meta_targeting, e.g.
            [{"type": "city", "key": "576134", "radius_km": 25}].
        exclude_locations: Places to leave out, in the same form.
        age_min: 13 to 65.
        age_max: 13 to 65, where 65 means 65 and older.
        gender: "men", "women" or "all".
        languages: Keys from search_meta_targeting with kind "languages".
        detailed: Interests, behaviors and demographics, e.g.
            [{"type": "interests", "id": "6003526234370"}].
        also_match: A second list: people must match one of these as well.
        exclude_detailed: People matching any of these are left out.
        custom_audiences: Audience ids from get_meta_audiences.
        exclude_custom_audiences: Audience ids to leave out.
        advantage_audience: Whether Meta may also reach people outside the
            chosen age, gender and interests.
        platforms: facebook, instagram, messenger, audience_network or
            threads; an empty list leaves the placements to Meta.
        beneficiary: Who the ads are for, required for people in the EU:
            only needed when the ad set doesn't name one yet.
        payer: Who pays for the ads; same rule.
    """
    from adloop.meta_ads.edit import draft_meta_targeting_update as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, ad_set_id=ad_set_id, beneficiary=beneficiary, payer=payer,
                 countries=countries, locations=locations, exclude_locations=exclude_locations, age_min=age_min,
                 age_max=age_max, gender=gender, languages=languages, detailed=detailed, also_match=also_match,
                 exclude_detailed=exclude_detailed, custom_audiences=custom_audiences,
                 exclude_custom_audiences=exclude_custom_audiences, advantage_audience=advantage_audience,
                 platforms=platforms)


@_tool(title="Draft changes to a Meta ad", annotations=_WRITE, tags={"meta_ads"})
@_safe
def update_meta_ad(
    ad_account_id: str = "",
    ad_id: str = "",
    message: str = "",
    headline: str = "",
    description: str = "",
    link: str = "",
    call_to_action: str = "",
    image: str = "",
    url_tags: str = "",
    name: str = "",
) -> dict:
    """Draft new texts, link, button, picture or name for an existing Meta ad (preview only).

    Only the fields given change. Meta doesn't edit an ad's content: the
    apply gives the ad a new version, which Meta reviews again, and likes
    and comments stay with the old one. Works for ads with one picture or
    video; in a carousel only message and url_tags. Existing posts, catalog
    ads and ads with several text variants need a new ad (draft_meta_ad). The
    dry run lets Meta check the new content. Needs a token with the
    ads_management, pages_show_list and pages_read_engagement permissions.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        ad_id: The ad's id (get_meta_ads).
        message: New primary text, about 125 characters before Meta cuts it
            off.
        headline: About 40 characters.
        description: About 30 characters; not shown everywhere.
        link: New landing page.
        call_to_action: Button, as in draft_meta_ad.
        image: Public image URL or "upload:<upload_id>" from upload_images.
            For a video ad: its new cover.
        url_tags: Tags added to every link, replacing the current ones.
        name: New ad name, shown in Ads Manager only.
    """
    from adloop.meta_ads.edit import draft_meta_ad_update as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, ad_id=ad_id, name=name, message=message, headline=headline,
                 description=description, link=link, call_to_action=call_to_action, image=image, url_tags=url_tags)


@_tool(title="Draft a copy of a Meta campaign, ad set or ad", annotations=_WRITE, tags={"meta_ads"})
@_safe
def copy_meta_entity(
    ad_account_id: str = "",
    entity_type: str = "",
    entity_id: str = "",
    name_suffix: str = "(copy)",
    campaign_id: str = "",
    ad_set_id: str = "",
    start_date: str = "",
    end_date: str = "",
) -> dict:
    """Draft a copy of a Meta campaign, ad set or ad with everything in it (preview only). The copy is created paused.

    A campaign is copied with its ad sets and ads, an ad set with its ads, up
    to 25 objects in one go. Budgets, audience and texts come along; results
    and learning don't. What is inside the copy keeps its on/off status, so
    enabling the copy starts what is on in the original. The plan is refused
    when the original changed since the preview. Needs a token with the
    ads_management permission, for ads also access to their page.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        entity_type: "campaign", "ad_set" or "ad".
        entity_id: The numeric id from the read tools.
        name_suffix: Added to the name of the copy.
        campaign_id: For an ad set: another campaign to copy it into, with
            the same objective. Empty stays in its own.
        ad_set_id: For an ad: another ad set to copy it into. Empty stays in
            its own.
        start_date: For a campaign or ad set: first day of the ad sets in the
            copy, YYYY-MM-DD, in the account's time zone.
        end_date: Their last day. Empty keeps the original's dates.
    """
    from adloop.meta_ads.copies import draft_meta_copy as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, entity_type=entity_type, entity_id=entity_id,
                 name_suffix=name_suffix, campaign_id=campaign_id, ad_set_id=ad_set_id, start_date=start_date,
                 end_date=end_date)


@_tool(title="Meta automated rules and scheduled budgets", annotations=_READONLY, tags={"meta_ads"})
@_safe
def get_meta_automation(ad_account_id: str = "") -> dict:
    """What changes a Meta ad account by itself: automated rules and scheduled budget increases.

    Each rule shows what it does (pause, enable, change a budget or bid,
    notify), under which conditions and how often it is checked. Insights
    name the active rules that change budgets, bids or statuses without
    approval. Rules are created and changed in Meta's Ads Manager only.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
    """
    from adloop.meta_ads.automation import get_meta_automation as _impl

    return _impl(current_config(), ad_account_id=ad_account_id)


@_tool(title="Draft a scheduled Meta budget increase", annotations=_WRITE, tags={"meta_ads"})
@_safe
def draft_meta_budget_increase(
    ad_account_id: str = "",
    entity_type: str = "",
    entity_id: str = "",
    extra_per_day: float | None = None,
    start: str = "",
    end: str = "",
) -> dict:
    """Draft a higher daily budget for a limited time, for a sale or an event (preview only).

    Meta adds the amount to the daily budget from start to end and goes back
    by itself. Only for a campaign or ad set with a daily budget of its own.
    Budget and increase together are capped by max_daily_budget and by eight
    times the daily budget. Planned increases are listed by
    get_meta_automation; end_meta_budget_increase takes one back. Needs a
    token with the ads_management permission.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        entity_type: "campaign" or "ad_set", whichever holds the budget.
        entity_id: The numeric id from the read tools.
        extra_per_day: Amount on top of the daily budget, in the account
            currency.
        start: YYYY-MM-DD HH:MM in the account's time zone.
        end: In the same form, at least three hours later.
    """
    from adloop.meta_ads.automation import draft_meta_budget_increase as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, entity_type=entity_type, entity_id=entity_id,
                 extra_per_day=extra_per_day, start=start, end=end)


@_tool(title="Draft taking back a Meta budget increase", annotations=_WRITE, tags={"meta_ads"})
@_safe
def end_meta_budget_increase(
    ad_account_id: str = "",
    entity_type: str = "",
    entity_id: str = "",
    schedule_id: str = "",
) -> dict:
    """Draft taking back a planned or running Meta budget increase (preview only).

    The daily budget itself stays as it is. Needs a token with the
    ads_management permission.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        entity_type: "campaign" or "ad_set", whichever has the increase.
        entity_id: Its numeric id.
        schedule_id: The increase's id (get_meta_automation).
    """
    from adloop.meta_ads.automation import draft_meta_end_budget_increase as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, entity_type=entity_type, entity_id=entity_id,
                 schedule_id=schedule_id)


@_tool(title="Draft a Meta audience", annotations=_WRITE, tags={"meta_ads"})
@_safe
def draft_meta_audience(
    ad_account_id: str = "",
    name: str = "",
    source: str = "",
    description: str = "",
    days: int | None = None,
    pixel_id: str = "",
    visited_urls: list[str] | None = None,
    event: str = "",
    page_id: str = "",
    instagram_account_id: str = "",
    activity: str = "",
    source_audience_id: str = "",
    percent: int | None = None,
    from_percent: int | None = None,
) -> dict:
    """Draft a Meta audience of website visitors, page or Instagram contacts, or a lookalike (preview only).

    Customer lists with personal data are not supported. For website
    audiences, Meta's Business Tools Terms have to be accepted once by a
    person with access to the ad account. A lookalike names no country: the ad set's
    locations decide. An audience reaches nobody until an ad set uses it.
    Needs a token with the ads_management permission, for a page also
    pages_show_list and pages_read_engagement.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        name: Audience name.
        source: website, page, instagram or lookalike.
        description: Optional note, shown in Ads Manager.
        days: How far back people count: up to 180 for website (default 30),
            up to 730 for page and instagram (default 365).
        pixel_id: website: the pixel; may be left out when there is one
            (get_meta_conversion_setup).
        visited_urls: website: parts of addresses, e.g. ["/pricing"]; one
            match is enough. Empty means every visitor.
        event: website: only people with this event, e.g. purchase,
            add_to_cart or lead.
        page_id: page: the Facebook page (list_meta_pages).
        instagram_account_id: instagram: the professional account.
        activity: page and instagram: any (default), visited, post_or_ad,
            messaged or saved; for a page also clicked_button and follows.
        source_audience_id: lookalike: the audience to resemble, with at
            least 100 people (get_meta_audiences).
        percent: lookalike: share of the country's people, 1 (closest,
            default) to 20.
        from_percent: lookalike: leave out the closest part, e.g. 1 with
            percent 3 for the people from 1 to 3 percent.
    """
    from adloop.meta_ads.audience_write import draft_meta_audience as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, name=name, source=source, description=description, days=days,
                 pixel_id=pixel_id, visited_urls=visited_urls, event=event, page_id=page_id,
                 instagram_account_id=instagram_account_id, activity=activity, source_audience_id=source_audience_id,
                 percent=percent, from_percent=from_percent)


@_tool(title="Draft a Meta custom conversion", annotations=_WRITE, tags={"meta_ads"})
@_safe
def draft_meta_custom_conversion(
    ad_account_id: str = "",
    name: str = "",
    pixel_id: str = "",
    visited_urls: list[str] | None = None,
    event: str = "",
    category: str = "",
    value: float | None = None,
    description: str = "",
) -> dict:
    """Draft a Meta conversion defined by a page address or an event of the pixel (preview only).

    For a website whose pixel sends page views but no event for the goal: a
    visit of the thank-you page then counts as the conversion. It counts
    from its creation on, and pixel and rule can't be changed later. An ad
    set can work toward it (custom_conversion_id in draft_meta_ad_set).
    Needs a token with the ads_management permission.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        name: Name of the conversion, unique in the account.
        pixel_id: The pixel; may be left out when the account has one.
        visited_urls: Parts of addresses, e.g. ["/thank-you"]; one match is
            enough.
        event: Only this event counts, e.g. lead. Empty counts page views.
        category: What it stands for: purchase, lead,
            complete_registration, contact, other and so on. Empty takes the
            event, or other.
        value: Default value of one conversion in the account currency.
        description: Optional note.
    """
    from adloop.meta_ads.audience_write import draft_meta_custom_conversion as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, name=name, pixel_id=pixel_id, visited_urls=visited_urls,
                 event=event, category=category, value=value, description=description)


@_tool(title="Meta A/B tests", annotations=_READONLY, tags={"meta_ads"})
@_safe
def get_meta_ab_tests(ad_account_id: str = "", ab_test_id: str = "") -> dict:
    """A/B tests of a Meta ad account: versions, shares, dates and status, and the figures of one test.

    With ab_test_id every version shows its figures for the test's own
    period, and insights compare the cost per result. Meta's own verdict on
    the winner is shown in Ads Manager only.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        ab_test_id: One test, with figures. Empty lists all of them.
    """
    from adloop.meta_ads.ab_tests import get_meta_ab_tests as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, ab_test_id=ab_test_id)


@_tool(title="Draft a Meta A/B test", annotations=_WRITE, tags={"meta_ads"})
@_safe
def draft_meta_ab_test(
    ad_account_id: str = "",
    name: str = "",
    entity_type: str = "ad_set",
    entity_ids: list[str] | None = None,
    start_date: str = "",
    end_date: str = "",
) -> dict:
    """Draft an A/B test between 2 to 5 existing Meta campaigns or ad sets (preview only).

    Meta splits the audience into equal parts, so nobody sees two versions.
    The usual way: copy an ad set (copy_meta_entity), change one thing in the
    copy, then test both. The test switches nothing on or off. Start and
    shares are fixed once it runs. Needs a token with the ads_management
    permission.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        name: Name of the test.
        entity_type: "ad_set" (default) or "campaign".
        entity_ids: The ids to compare, one per version.
        start_date: First day, YYYY-MM-DD, in the account's time zone;
            tomorrow or later. Empty means tomorrow.
        end_date: Last day, at most 30 days in all. A week or more covers
            every weekday.
    """
    from adloop.meta_ads.ab_tests import draft_meta_ab_test as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, name=name, entity_type=entity_type, entity_ids=entity_ids,
                 start_date=start_date, end_date=end_date)


@_tool(title="Draft ending a Meta A/B test", annotations=_WRITE, tags={"meta_ads"})
@_safe
def end_meta_ab_test(ad_account_id: str = "", ab_test_id: str = "") -> dict:
    """Draft the early end of a running Meta A/B test, or delete one that hasn't started (preview only).

    The campaigns or ad sets in it stay as they are. It can't be started
    again. Needs a token with the ads_management permission.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        ab_test_id: The test's id (get_meta_ab_tests).
    """
    from adloop.meta_ads.ab_tests import draft_meta_end_ab_test as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, ab_test_id=ab_test_id)


@_tool(title="Meta pages", annotations=_READONLY, tags={"meta_ads"})
@_safe
def list_meta_pages(ad_account_id: str = "") -> dict:
    """Facebook pages and Instagram accounts a Meta ad account may advertise with.

    Every ad names a page, so take its id from here before drafting one.
    Needs a token with the pages_show_list permission.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
    """
    from adloop.meta_ads.pages import list_meta_pages as _impl

    return _impl(current_config(), ad_account_id=ad_account_id)


@_tool(title="Draft a Meta campaign", annotations=_WRITE, tags={"meta_ads"})
@_safe
def draft_meta_campaign(
    ad_account_id: str = "",
    name: str = "",
    objective: str = "",
    daily_budget: float | None = None,
    bid_strategy: str = "",
    spending_limit: float | None = None,
    special_ad_categories: list[str] | None = None,
    special_ad_countries: list[str] | None = None,
) -> dict:
    """Draft a new Meta campaign (preview only). It is created paused.

    A campaign holds the objective and, if you want, the budget for all its
    ad sets. Next steps: draft_meta_ad_set, then draft_meta_ad. Meta requires
    a declaration for ads about housing, jobs, or loans, insurance and other
    financial products; only the advertiser knows whether it applies. Needs
    a token with the ads_management permission.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        name: Campaign name.
        objective: awareness, traffic, engagement, leads or sales.
        daily_budget: Budget for the whole campaign in the account currency,
            which Meta spreads over the ad sets; capped by max_daily_budget.
            Leave it out to give every ad set its own budget.
        bid_strategy: Only with daily_budget: highest_volume (default),
            cost_cap or bid_cap. The last two need a bid on every ad set.
        spending_limit: Most the campaign may spend in all.
        special_ad_categories: housing, employment or financial.
        special_ad_countries: Two-letter codes of the countries those ads
            run in; required with a special ad category.
    """
    from adloop.meta_ads.create import draft_meta_campaign as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, name=name, objective=objective,
                 daily_budget=daily_budget, bid_strategy=bid_strategy, spending_limit=spending_limit,
                 special_ad_categories=special_ad_categories, special_ad_countries=special_ad_countries)


@_tool(title="Draft a Meta ad set", annotations=_WRITE, tags={"meta_ads"})
@_safe
def draft_meta_ad_set(
    ad_account_id: str = "",
    campaign_id: str = "",
    name: str = "",
    goal: str = "",
    daily_budget: float | None = None,
    lifetime_budget: float | None = None,
    start_date: str = "",
    end_date: str = "",
    countries: list[str] | None = None,
    locations: list[dict[str, Any]] | None = None,
    exclude_locations: list[dict[str, Any]] | None = None,
    age_min: int = 18,
    age_max: int = 65,
    gender: str = "",
    languages: list[int] | None = None,
    detailed: list[dict[str, str]] | None = None,
    also_match: list[dict[str, str]] | None = None,
    exclude_detailed: list[dict[str, str]] | None = None,
    custom_audiences: list[str] | None = None,
    exclude_custom_audiences: list[str] | None = None,
    advantage_audience: bool = False,
    platforms: list[str] | None = None,
    pixel_id: str = "",
    conversion_event: str = "",
    custom_conversion_id: str = "",
    attribution: str = "",
    page_id: str = "",
    bid_strategy: str = "",
    bid: float | None = None,
    beneficiary: str = "",
    payer: str = "",
) -> dict:
    """Draft a new ad set in a Meta campaign (preview only): goal, audience, budget, dates. It is created paused.

    The targeting arguments are those of estimate_meta_audience: size the
    audience there first and pass the same values. The preview shows the
    targeting in Meta's own words. The dry run lets Meta check the exact
    request. Needs a token with the ads_management permission.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        campaign_id: The campaign (get_meta_campaigns or draft_meta_campaign).
        name: Ad set name.
        goal: What Meta works toward, by campaign objective, the first being
            the default. awareness: reach, impressions, ad_recall,
            video_views. traffic: landing_page_views, link_clicks, reach,
            impressions. engagement: post_engagement, video_views,
            conversions. leads: conversions, landing_page_views, link_clicks.
            sales: conversions, value, landing_page_views, link_clicks. Only
            conversions and value need a pixel.
        daily_budget: In the account currency, capped by max_daily_budget.
            Leave both budgets out when the campaign holds the budget.
        lifetime_budget: For the whole run; needs end_date, and its share per
            day counts against the same cap.
        start_date: First day, YYYY-MM-DD, in the account's time zone. Empty
            starts as soon as it is enabled.
        end_date: Last day, YYYY-MM-DD. Empty runs until paused.
        countries: Two-letter codes, e.g. ["DE", "AT"].
        locations: Smaller places from search_meta_targeting, e.g.
            [{"type": "city", "key": "576134", "radius_km": 25}].
        exclude_locations: Places to leave out, in the same form.
        age_min: 13 to 65, default 18.
        age_max: 13 to 65, where 65 means 65 and older.
        gender: "men" or "women"; empty means all.
        languages: Keys from search_meta_targeting with kind "languages".
        detailed: Interests, behaviors and demographics, e.g.
            [{"type": "interests", "id": "6003526234370"}].
        also_match: A second list: people must match one of these as well.
        exclude_detailed: People matching any of these are left out.
        custom_audiences: Audience ids from get_meta_audiences.
        exclude_custom_audiences: Audience ids to leave out.
        advantage_audience: Let Meta also reach people outside the chosen
            age, gender and interests. Off by default.
        platforms: facebook, instagram, messenger, audience_network or
            threads; empty leaves the placements to Meta.
        pixel_id: For goals that count conversions; may be left out when the
            account has one pixel (get_meta_conversion_setup).
        conversion_event: For those goals: purchase, lead,
            complete_registration, add_to_cart, initiate_checkout,
            start_trial, subscribe, contact, schedule and others.
        custom_conversion_id: Instead of pixel_id and conversion_event: a
            custom conversion (get_meta_conversion_setup).
        attribution: For the goals conversions and value: 1d_click,
            7d_click, 1d_click_1d_view or 7d_click_1d_view.
        page_id: For awareness goals: the page the ads are for
            (list_meta_pages).
        bid_strategy: highest_volume (default), cost_cap or bid_cap; only
            when the ad set holds the budget.
        bid: Cost goal or highest bid, for cost_cap and bid_cap.
        beneficiary: Who the ads are for, required for people in the EU and
            shown publicly by Meta: a name the advertiser gives. Empty uses
            the account's default at Meta.
        payer: Who pays for the ads; same rule.
    """
    from adloop.meta_ads.create import draft_meta_ad_set as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, name=name, goal=goal,
                 daily_budget=daily_budget, lifetime_budget=lifetime_budget, start_date=start_date, end_date=end_date,
                 countries=countries, locations=locations, exclude_locations=exclude_locations, age_min=age_min,
                 age_max=age_max, gender=gender, languages=languages, detailed=detailed, also_match=also_match,
                 exclude_detailed=exclude_detailed, custom_audiences=custom_audiences,
                 exclude_custom_audiences=exclude_custom_audiences, advantage_audience=advantage_audience,
                 platforms=platforms, pixel_id=pixel_id, conversion_event=conversion_event,
                 custom_conversion_id=custom_conversion_id, attribution=attribution,
                 page_id=page_id, bid_strategy=bid_strategy, bid=bid, beneficiary=beneficiary, payer=payer)


@_tool(title="Draft a Meta ad", annotations=_WRITE, tags={"meta_ads"})
@_safe
def draft_meta_ad(
    ad_account_id: str = "",
    ad_set_id: str = "",
    name: str = "",
    page_id: str = "",
    instagram_account_id: str = "",
    threads_account_id: str = "",
    message: str = "",
    headline: str = "",
    description: str = "",
    link: str = "",
    call_to_action: str = "",
    image: str = "",
    video: str = "",
    video_id: str = "",
    carousel_cards: list[dict[str, str]] | None = None,
    existing_post: str = "",
    url_tags: str = "",
    meta_enhancements: bool = False,
) -> dict:
    """Draft a new ad in a Meta ad set (preview only): one image, a video, a carousel or an existing page post. It is created paused.

    Meta reviews the ad before it runs. Its automatic changes to pictures
    and texts are switched off unless meta_enhancements is set, so the ad
    runs as previewed. Needs a token with the ads_management,
    pages_show_list and pages_read_engagement permissions.

    Args:
        ad_account_id: Meta ad account id. Empty uses the config default.
        ad_set_id: The ad set (get_meta_ad_sets or draft_meta_ad_set).
        name: Ad name, shown in Ads Manager only.
        page_id: The Facebook page the ad speaks for (list_meta_pages).
        instagram_account_id: The Instagram account the ad runs under there.
            Empty uses the one linked to the page; the preview names it.
        threads_account_id: The Threads account behind that Instagram
            account, for ad sets that name Threads. Empty looks it up; Meta
            answers only a token that also has instagram_basic and
            threads_business_basic.
        message: Primary text, about 125 characters before Meta cuts it off.
        headline: About 40 characters.
        description: About 30 characters; not shown everywhere.
        link: Landing page.
        call_to_action: Button: LEARN_MORE (default), SHOP_NOW, SIGN_UP,
            SUBSCRIBE, DOWNLOAD, GET_OFFER, GET_QUOTE, CONTACT_US, BOOK_NOW,
            APPLY_NOW, ORDER_NOW, BUY_NOW or NO_BUTTON.
        image: Public image URL or "upload:<upload_id>" from upload_images
            (self-hosted also a file path). JPEG or PNG, 1080 pixels wide or
            more; square or 4:5 fits most places. With a video: its cover.
        video: Public https URL of a video file, sent to Meta when applied.
        video_id: A video already in the ad account's library.
        carousel_cards: 2 to 10 cards, e.g. [{"image": "https://...",
            "headline": "...", "description": "...", "link": "..."}]. link
            and call_to_action default to those of the ad.
        existing_post: A published page post as "<page id>_<post id>"; it
            brings its own text, picture and link.
        url_tags: Tags added to every link, e.g.
            "utm_source=meta&utm_medium=paid_social&utm_campaign=spring".
        meta_enhancements: Allow Meta to adapt the ad and to show it next to
            other advertisers' ads.
    """
    from adloop.meta_ads.create import draft_meta_ad as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, ad_set_id=ad_set_id, name=name, page_id=page_id,
                 instagram_account_id=instagram_account_id, threads_account_id=threads_account_id,
                 message=message, headline=headline,
                 description=description, link=link, call_to_action=call_to_action, image=image, video=video,
                 video_id=video_id, carousel_cards=carousel_cards, existing_post=existing_post, url_tags=url_tags,
                 meta_enhancements=meta_enhancements)


# ---------------------------------------------------------------------------
# Microsoft Advertising Tools
# ---------------------------------------------------------------------------
# Another ad platform (REST API v13). ``ad_account_id`` falls back to
# microsoft_ads.ad_account_id; the CustomerId header comes from
# microsoft_ads.customer_id or the account's manager.


def _microsoft_ads_configured() -> bool:
    """Set up here: hosted, the credentials provider must support Microsoft
    and the runtime must offer its tools to this caller (a hosted runtime
    may offer them only to workspaces that connected Microsoft);
    self-hosted, the config names a developer token or an app."""
    from adloop.auth import get_credentials_provider
    from adloop.runtime import deployment_mode

    if deployment_mode() == "server":
        return hasattr(get_credentials_provider(), "microsoft_ads_credentials") and (
            "list_microsoft_ads_accounts" in _offered_tool_names()
        )
    cfg = current_config().microsoft_ads
    return bool(cfg.developer_token or cfg.client_id)



@_tool(title="List Microsoft Advertising accounts", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def list_microsoft_ads_accounts() -> dict:
    """List the Microsoft Advertising (Bing) ad accounts the signed-in user can reach.

    Returns the user, their customers (manager accounts) with roles, and per
    ad account the ad_account_id, customer_id, name, number, currency, time
    zone and status that the other Microsoft tools take.
    """
    from adloop.microsoft_ads.read import list_microsoft_ads_accounts as _impl

    return _impl(current_config())


@_tool(title="Microsoft Advertising campaigns", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def get_microsoft_campaigns(ad_account_id: str = "", include_targeting: bool = True) -> dict:
    """List Microsoft Advertising campaigns with status, daily budget, bidding, languages and location targeting.

    Location targeting lists the included and excluded locations and the
    location intent (people in the area, or also people searching about it).
    Insights flag an inactive account, budget-paused or suspended campaigns,
    campaigns without locations, intent that reaches beyond the area, and
    shared budgets.

    Args:
        ad_account_id: Microsoft ad account id (from list_microsoft_ads_accounts).
            Empty uses microsoft_ads.ad_account_id from the config.
        include_targeting: Read each campaign's location criteria (three
            calls per campaign); default true.
    """
    from adloop.microsoft_ads.read import get_microsoft_campaigns as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, include_targeting=include_targeting)


@_tool(title="Microsoft Advertising ad groups", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def get_microsoft_ad_groups(ad_account_id: str = "", campaign_id: str = "") -> dict:
    """List Microsoft Advertising ad groups with bid, network, language, dates and campaign status.

    Insights flag ad groups that also run on syndicated search partners,
    ad groups that can show on the Microsoft Audience Network, and expired
    ad groups.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Campaign id (from get_microsoft_campaigns); empty means
            every campaign.
    """
    from adloop.microsoft_ads.read import get_microsoft_ad_groups as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id)


@_tool(title="Microsoft Advertising keywords", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def get_microsoft_keywords(ad_account_id: str = "", campaign_id: str = "", ad_group_id: str = "") -> dict:
    """List Microsoft Advertising keywords with match type, bid, status and editorial review, plus the status of their ad group and campaign.

    Insights flag disapproved keywords and active broad-match keywords in
    campaigns without conversion-based bidding (manual bids or Maximize Clicks).
    A large account is read in parts: `truncated` with `not_read` names the
    campaigns to ask for next.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Limit to one campaign; empty means every campaign.
        ad_group_id: Limit to one ad group; empty means every ad group.
    """
    from adloop.microsoft_ads.read import get_microsoft_keywords as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id,
                 ad_group_id=ad_group_id)


@_tool(title="Microsoft Advertising ads", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def get_microsoft_ads(ad_account_id: str = "", campaign_id: str = "", ad_group_id: str = "") -> dict:
    """List Microsoft Advertising ads with headlines, descriptions, paths, final URLs, status and editorial review.

    Insights flag disapproved ads and ad groups without an active ad. A large
    account is read in parts: `truncated` with `not_read` names the campaigns
    to ask for next.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Limit to one campaign; empty means every campaign.
        ad_group_id: Limit to one ad group; empty means every ad group.
    """
    from adloop.microsoft_ads.read import get_microsoft_ads as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id,
                 ad_group_id=ad_group_id)


@_tool(title="Microsoft Advertising performance", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def get_microsoft_performance(
    ad_account_id: str = "",
    level: str = "campaign",
    date_range_start: str = "",
    date_range_end: str = "",
    breakdown: str = "",
    campaign_id: str = "",
    compact: bool = False,
) -> dict:
    """Microsoft Advertising performance: spend, impressions, clicks, CTR, CPC, conversions, CPA, revenue, impression share.

    Rows per entity for the chosen level with the status of each level,
    totals and insights (zero-conversion spenders, converters losing
    impressions to budget, spend under paused levels). Campaign and ad
    group rows without a breakdown include impression share and the share
    lost to budget and to rank. Built from a Microsoft report, which takes a
    few seconds.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        level: "account", "campaign" (default), "ad_group", "keyword" or "ad".
        date_range_start: First day, YYYY-MM-DD, account time zone. Empty
            means 29 days before date_range_end.
        date_range_end: Last day (inclusive). Empty means yesterday.
        breakdown: Optional "date" (daily rows) or "device".
        campaign_id: Limit to one campaign; empty means the whole account.
        compact: Totals, top 10 rows by spend and zero-conversion spenders
            instead of every row.
    """
    from adloop.microsoft_ads.read import get_microsoft_performance as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, level=level,
                 date_range_start=date_range_start, date_range_end=date_range_end,
                 breakdown=breakdown, campaign_id=campaign_id, compact=compact)


@_tool(title="Microsoft Advertising search terms", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def get_microsoft_search_terms(
    ad_account_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    campaign_id: str = "",
    min_clicks: int = 2,
    compact: bool = False,
) -> dict:
    """Microsoft Advertising search terms: what people typed, the keyword and match type it matched, clicks, spend and conversions.

    Insights name terms with clicks and no conversion (negative keyword
    candidates) and exact/phrase keywords matching broadly as close
    variants. compact returns the top 25 terms by spend, the waste
    candidates and the top converters.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        date_range_start: First day, YYYY-MM-DD. Empty means 29 days before
            date_range_end.
        date_range_end: Last day (inclusive). Empty means yesterday.
        campaign_id: Limit to one campaign; empty means the whole account.
        min_clicks: Clicks from which a term without conversions counts as a
            waste candidate (default 2).
        compact: Summary instead of every term.
    """
    from adloop.microsoft_ads.read import get_microsoft_search_terms as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, date_range_start=date_range_start,
                 date_range_end=date_range_end, campaign_id=campaign_id, min_clicks=min_clicks,
                 compact=compact)


@_tool(title="Microsoft Advertising location report", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def get_microsoft_location_performance(
    ad_account_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    campaign_id: str = "",
    group_by: str = "city",
) -> dict:
    """Where Microsoft Advertising clicks and spend came from, split into people physically there and people searching about the place.

    Rows per location with impressions, clicks, spend and conversions, and
    the share of spend from 'location of interest' traffic (people elsewhere
    searching about the area), which a local service business usually does
    not want.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        date_range_start: First day, YYYY-MM-DD. Empty means 29 days before
            date_range_end.
        date_range_end: Last day (inclusive). Empty means yesterday.
        campaign_id: Limit to one campaign; empty means the whole account.
        group_by: "city" (default), "metro", "state", "postal_code" or
            "most_specific".
    """
    from adloop.microsoft_ads.read import get_microsoft_location_performance as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, date_range_start=date_range_start,
                 date_range_end=date_range_end, campaign_id=campaign_id, group_by=group_by)


@_tool(title="Microsoft Advertising change history", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def get_microsoft_change_history(
    ad_account_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    campaign_id: str = "",
    item: str = "",
    how: str = "",
    changed_by: str = "",
    limit: int = 200,
) -> dict:
    """What changed in a Microsoft Advertising account, who changed it and with which tool, newest first.

    Each change has its time (account time zone), the user (an email; "Administrator"
    means Microsoft itself, e.g. an editorial review), the tool (API, web client,
    Editor, scripts, ...), the item and attribute, how (Added, Changed, Removed) and
    the old and new value. Counts by item, user, tool and day, and insights on
    budget, bid and status changes. The first stop for "what changed before the
    drop?". Changes appear about an hour after they are made.

    Built from Microsoft's change history report, which takes a few seconds:
    https://learn.microsoft.com/advertising/reporting-service/searchcampaignchangehistoryreportrequest

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        date_range_start: First day, YYYY-MM-DD. Empty means 29 days before the end.
        date_range_end: Last day (inclusive). Empty means today.
        campaign_id: Limit to one campaign; empty means the whole account.
        item: Only one kind: campaign, ad_group, ad, keyword, audience, extension,
            negative_keyword or account.
        how: Only added, changed or removed.
        changed_by: Only changes by users whose name or email contains this text.
        limit: How many changes to return, newest first (at most 2000).
    """
    from adloop.microsoft_ads.history import get_microsoft_change_history as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, date_range_start=date_range_start,
                 date_range_end=date_range_end, campaign_id=campaign_id, item=item, how=how,
                 changed_by=changed_by, limit=limit)


@_tool(title="Microsoft Advertising conversion setup audit", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def get_microsoft_conversion_setup(
    ad_account_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    min_clicks: int = 30,
) -> dict:
    """Audit Microsoft Advertising conversion tracking: UET tags, conversion goals, campaign goals and conversions against clicks.

    Returns a verdict (ok, needs attention, broken) with checks[]: a UET tag
    exists and is active; active goals exist, record conversions and count in
    Conversions (not only All conversions); campaign-level goals; campaigns
    with many clicks and no conversion. Also returns the tags, goals and
    per-campaign clicks and conversions.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        date_range_start: First day of the activity window, YYYY-MM-DD.
        date_range_end: Last day (inclusive). Empty means yesterday.
        min_clicks: Clicks from which a campaign without conversions is
            flagged (default 30).
    """
    from adloop.microsoft_ads.read import get_microsoft_conversion_setup as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, date_range_start=date_range_start,
                 date_range_end=date_range_end, min_clicks=min_clicks)


@_tool(title="Draft a Microsoft Advertising campaign budget", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def update_microsoft_campaign_budget(ad_account_id: str = "", campaign_id: str = "", daily_budget: float = 0.0) -> dict:
    """Draft a new daily budget for a Microsoft Advertising campaign (preview only; nothing changes yet).

    Shows the current and new budget and the monthly maximum (30.4 × daily).
    Refuses campaigns on a shared budget and amounts above the configured
    safety cap (max_daily_budget). The returned plan_id is applied with
    confirm_and_apply; a dry run re-reads the campaign and sends nothing, and
    the apply refuses if the budget changed since the preview.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Campaign id (from get_microsoft_campaigns).
        daily_budget: New daily budget in the account currency.
    """
    from adloop.microsoft_ads.write import draft_microsoft_campaign_budget as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id,
                 daily_budget=daily_budget)


@_tool(title="Draft pausing a Microsoft Advertising entity", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def pause_microsoft_entity(ad_account_id: str = "", entity_type: str = "", entity_id: str = "", parent_id: str = "") -> dict:
    """Draft pausing a Microsoft Advertising campaign, ad group, keyword or ad (preview only).

    The preview names the entity, its campaign and ad group, and its current
    status. The returned plan_id is applied with confirm_and_apply, which
    refuses if the status changed since the preview.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        entity_type: "campaign", "ad_group", "keyword" or "ad".
        entity_id: The entity's id (from the read tools).
        parent_id: Optional: the campaign id of an ad group, or the ad group
            id of a keyword or ad, to find it faster.
    """
    from adloop.microsoft_ads.write import draft_microsoft_status as _impl

    return _impl(current_config(), action="pause", ad_account_id=ad_account_id,
                 entity_type=entity_type, entity_id=entity_id, parent_id=parent_id)


@_tool(title="Draft enabling a Microsoft Advertising entity", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def enable_microsoft_entity(ad_account_id: str = "", entity_type: str = "", entity_id: str = "", parent_id: str = "") -> dict:
    """Draft enabling a paused Microsoft Advertising campaign, ad group, keyword or ad (preview only).

    Warnings name a paused parent or an editorial rejection that would still
    keep it from serving. The returned plan_id is applied with
    confirm_and_apply, which refuses if the status changed since the preview.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        entity_type: "campaign", "ad_group", "keyword" or "ad".
        entity_id: The entity's id (from the read tools).
        parent_id: Optional: the campaign id of an ad group, or the ad group
            id of a keyword or ad, to find it faster.
    """
    from adloop.microsoft_ads.write import draft_microsoft_status as _impl

    return _impl(current_config(), action="enable", ad_account_id=ad_account_id,
                 entity_type=entity_type, entity_id=entity_id, parent_id=parent_id)


@_tool(title="Search Microsoft Advertising locations", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def search_microsoft_locations(ad_account_id: str = "", query: str = "", location_type: str = "", limit: int = 20) -> dict:
    """Find Microsoft Advertising location ids (countries, states, metros, cities, postal codes) by name.

    Reads Microsoft's geographic location file (cached until Microsoft
    publishes a new version) and returns location_id, name, type and
    status, the ids the targeting and new-campaign tools take.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        query: Name or postal code, e.g. "Chicago" or "60601".
        location_type: Optional filter such as "City", "Metro", "State" or "PostalCode".
        limit: Most results (1–100).
    """
    from adloop.microsoft_ads.read import search_microsoft_locations as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, query=query, location_type=location_type, limit=limit)


@_tool(title="Microsoft Advertising negative keywords", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def get_microsoft_negative_keywords(ad_account_id: str = "", campaign_id: str = "") -> dict:
    """List Microsoft Advertising negative keywords: those directly on campaigns and the shared negative keyword lists.

    Each list shows its keywords, the campaigns it is attached to and a
    remove_id per keyword; direct negatives also carry a remove_id.
    Insights flag direct negatives and lists attached to nothing.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Limit to one campaign and the lists attached to it.
    """
    from adloop.microsoft_ads.manage import get_microsoft_negative_keywords as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id)


@_tool(title="Microsoft Advertising ad extensions", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def get_microsoft_ad_extensions(ad_account_id: str = "", campaign_id: str = "") -> dict:
    """List sitelinks, callouts, structured snippets, call and image extensions on Microsoft Advertising ad groups, campaigns and the account.

    Each row has the level (account, campaign or ad_group), type, content,
    final URLs, editorial status and the remove_id that unlinks it. Image
    rows add alt_text, display_text, layouts, media_ids and images: each
    image's media type, size and a url that opens the picture, so a photo
    can be checked before its link is removed. Insights flag campaigns
    without sitelinks, disapproved extensions and accounts without image
    extensions.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Limit to one campaign.
    """
    from adloop.microsoft_ads.manage import get_microsoft_ad_extensions as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id)


@_tool(title="Draft Microsoft Advertising campaign settings", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def update_microsoft_campaign(
    ad_account_id: str = "",
    campaign_id: str = "",
    name: str = "",
    bidding_strategy: str = "",
    target_cpa: float | None = None,
    max_cpc: float | None = None,
    tracking_url_template: str | None = None,
    final_url_suffix: str | None = None,
) -> dict:
    """Draft Microsoft Advertising campaign setting changes: name, bid strategy and targets, tracking template, final URL suffix.

    Bid strategies: EnhancedCpc, MaxClicks, MaxConversions (with an optional
    target_cpa; TargetCpa is accepted and becomes MaxConversions, as Microsoft
    now does). Microsoft retired manual CPC for search campaigns and stores it
    as EnhancedCpc, so ManualCpc is drafted as EnhancedCpc with a note. Moving to a strategy that is not conversion-based
    (manual bids or MaxClicks) is refused while the campaign has active
    broad-match keywords, and moving to MaxConversions is refused while the
    account has no active conversion goal. The daily budget has its own
    tool, update_microsoft_campaign_budget. The returned plan_id is applied
    with confirm_and_apply, which refuses if a changed setting was edited
    after the preview.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Campaign id.
        name: New name (at most 128 characters, unique in the account).
        bidding_strategy: EnhancedCpc, MaxClicks or MaxConversions (ManualCpc becomes EnhancedCpc).
        target_cpa: Target cost per conversion for MaxConversions.
        max_cpc: Maximum CPC for MaxClicks / MaxConversions (only changes an existing cap).
        tracking_url_template: New template ({lpurl}...); "" removes it.
        final_url_suffix: New suffix (e.g. utm parameters); "" removes it.
    """
    from adloop.microsoft_ads.manage import update_microsoft_campaign as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, name=name,
                 bidding_strategy=bidding_strategy, target_cpa=target_cpa, max_cpc=max_cpc,
                 tracking_url_template=tracking_url_template, final_url_suffix=final_url_suffix)


@_tool(title="Draft Microsoft Advertising targeting changes", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def update_microsoft_campaign_targeting(
    ad_account_id: str = "",
    campaign_id: str = "",
    location_ids: _StrListOpt = None,
    excluded_location_ids: _StrListOpt = None,
    location_intent: str = "",
    ad_schedule: _DictListOpt = None,
) -> dict:
    """Draft Microsoft Advertising campaign targeting: included and excluded locations, location intent, ad schedule.

    Location lists are the full new sets; the preview shows what is added
    and removed. location_intent PeopleIn keeps ads to people in the
    locations. ad_schedule replaces every window ([] serves at all hours);
    the hours follow the account time zone, or each searcher's own when the
    campaign uses AdScheduleUseSearcherTimeZone (the preview says which), and
    a campaign's first schedule needs a double confirmation because it
    switches all other hours off.
    The returned plan_id is applied with confirm_and_apply, which refuses if
    the targeting changed after the preview.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Campaign id.
        location_ids: Full new list of included location ids (search_microsoft_locations); cannot be empty.
        excluded_location_ids: Full new list of excluded location ids.
        location_intent: PeopleIn or PeopleInOrSearchingForOrViewingPages.
        ad_schedule: Windows like {"day_of_week": "Monday", "start_hour": 8, "end_hour": 17,
            "start_minute": 0, "end_minute": 0} (minutes 0/15/30/45).
    """
    from adloop.microsoft_ads.manage import update_microsoft_campaign_targeting as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, location_ids=location_ids,
                 excluded_location_ids=excluded_location_ids, location_intent=location_intent, ad_schedule=ad_schedule)


@_tool(title="Microsoft Advertising bid adjustments", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def get_microsoft_bid_adjustments(ad_account_id: str = "", campaign_id: str = "") -> dict:
    """A Microsoft Advertising campaign's bid adjustments for devices, targeted locations and ad schedule windows.

    Each entry carries adjustment_pct (20 is +20%, -30 is -30%, 0 is none,
    -100 on a device means no ads there) and the id draft_microsoft_bid_adjustments
    takes (device name, location_id, schedule_id). insights say when the
    campaign has no device settings yet and when its bid strategy sets bids
    itself, where Microsoft's documentation does not say whether the
    adjustments are used.

    Reads the campaign's target criteria through the Microsoft Advertising API:
    https://learn.microsoft.com/advertising/campaign-management-service/bidmultiplier

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Campaign id.
    """
    from adloop.microsoft_ads.manage import get_microsoft_bid_adjustments as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id)


@_tool(title="Draft Microsoft Advertising bid adjustments", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def draft_microsoft_bid_adjustments(ad_account_id: str = "", campaign_id: str = "", adjustments: _DictListOpt = None) -> dict:
    """Draft bid adjustments for a Microsoft Advertising campaign's devices, locations or ad schedule windows (preview only).

    An adjustment raises or lowers bids for one device, one targeted location
    or one schedule window: device -100 to 900 percent, location and schedule
    -90 to 900. A device at -100 gets no ads at all, which needs a double
    confirmation; setting all three devices to -100 is refused. A raise above
    safety.max_bid_increase_pct in one step is refused. Microsoft adds device
    settings only as a set of three, so a campaign without them gets all three
    (0 for the ones not named). The returned plan_id is applied with
    confirm_and_apply, which refuses if the adjustments changed after the preview.

    Changes the campaign's target criteria through the Microsoft Advertising API:
    https://learn.microsoft.com/advertising/campaign-management-service/bidmultiplier

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Campaign id.
        adjustments: List of objects, each naming one target and its adjustment_pct:
            {"device": "Smartphones", "adjustment_pct": -20} (Computers, Smartphones, Tablets),
            {"location_id": "190", "adjustment_pct": 15} (a location the campaign targets) or
            {"schedule_id": "...", "adjustment_pct": 20} (a window from get_microsoft_bid_adjustments).
            0 removes an adjustment.
    """
    from adloop.microsoft_ads.manage import draft_microsoft_bid_adjustments as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, adjustments=adjustments)


@_tool(title="Microsoft Advertising audiences", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def get_microsoft_audiences(ad_account_id: str = "") -> dict:
    """The Microsoft Advertising account's own audiences and its UET tags.

    Remarketing lists (with their rule, UET tag and tag status), custom and
    customer lists, similar and combined lists, each with search and
    Audience Network size. insights flag a missing or inactive UET tag and
    lists below the 1,000 members Microsoft needs before it serves them.
    Microsoft's own in-market audiences are not listed; search_microsoft_audiences
    finds them by name.

    Reads audiences and UET tags through the Microsoft Advertising API:
    https://learn.microsoft.com/advertising/campaign-management-service/getaudiencesbyids

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
    """
    from adloop.microsoft_ads.manage import get_microsoft_audiences as _impl

    return _impl(current_config(), ad_account_id=ad_account_id)


@_tool(title="Search Microsoft Advertising audiences", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def search_microsoft_audiences(ad_account_id: str = "", query: str = "", kind: str = "in_market", limit: int = 25) -> dict:
    """Find Microsoft Advertising audiences by name, with the audience_id to attach.

    kind in_market searches Microsoft's predefined in-market audiences
    (English category paths such as "/Software/Business & Productivity
    Software"), own the account's lists, all both. Largest first.

    Reads audiences through the Microsoft Advertising API:
    https://learn.microsoft.com/advertising/campaign-management-service/getaudiencesbyids

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        query: Text the name contains, case-insensitive (English).
        kind: in_market (default), own or all.
        limit: How many to return, 1 to 100.
    """
    from adloop.microsoft_ads.manage import search_microsoft_audiences as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, query=query, kind=kind, limit=limit)


@_tool(title="Microsoft Advertising audience targeting", annotations=_READONLY, tags={"microsoft_ads"})
@_safe
def get_microsoft_audience_targeting(ad_account_id: str = "", campaign_id: str = "", ad_group_id: str = "") -> dict:
    """Audiences attached to a Microsoft Advertising campaign or ad group, with bid adjustments and exclusions.

    For an ad group the campaign's audiences are listed too (exclusions at
    both levels add up), and audience_mode says whether the ad group is bid
    only (Microsoft's default: everyone sees the ads, audiences change bids)
    or target and bid (only the audiences see the ads).

    Reads audience criteria through the Microsoft Advertising API:
    https://learn.microsoft.com/advertising/campaign-management-service/audiencecriterion

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Campaign id (or pass ad_group_id).
        ad_group_id: Ad group id (or pass campaign_id).
    """
    from adloop.microsoft_ads.manage import get_microsoft_audience_targeting as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, ad_group_id=ad_group_id)


@_tool(title="Draft a Microsoft Advertising remarketing list", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def draft_microsoft_remarketing_list(
    ad_account_id: str = "",
    name: str = "",
    url_contains: _StrListOpt = None,
    exclude_url_contains: _StrListOpt = None,
    custom_event_action: str = "",
    custom_event_category: str = "",
    custom_event_label: str = "",
    membership_days: int = 30,
    tag_id: str = "",
    description: str = "",
) -> dict:
    """Draft a Microsoft Advertising remarketing list filled by the account's UET tag (preview only).

    Either page visitors (url_contains: any of these, optionally minus
    exclude_url_contains, e.g. visited /pricing but not /signup/thanks) or a
    custom UET event (custom_event_action, _category, _label, each Equals).
    The list fills from now on, serves from 1,000 members, and only counts
    visitors the UET tag sees. The returned plan_id is applied with
    confirm_and_apply; attach the list with draft_microsoft_audience_attachment.

    Creates the list through the Microsoft Advertising API:
    https://learn.microsoft.com/advertising/campaign-management-service/remarketinglist

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        name: List name (at most 128 characters, unique among the account's lists).
        url_contains: Page address parts; a visitor of any of them joins.
        exclude_url_contains: Page address parts whose visitors are left out.
        custom_event_action: UET custom event action to match.
        custom_event_category: UET custom event category to match.
        custom_event_label: UET custom event label to match.
        membership_days: How long a visitor stays on the list, 1 to 180 (default 30).
        tag_id: UET tag id; needed only when the account has several.
        description: Optional note.
    """
    from adloop.microsoft_ads.manage import draft_microsoft_remarketing_list as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, name=name, url_contains=url_contains,
                 exclude_url_contains=exclude_url_contains, custom_event_action=custom_event_action,
                 custom_event_category=custom_event_category, custom_event_label=custom_event_label,
                 membership_days=membership_days, tag_id=tag_id, description=description)


@_tool(title="Draft Microsoft Advertising audience changes", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def draft_microsoft_audience_attachment(
    ad_account_id: str = "",
    campaign_id: str = "",
    ad_group_id: str = "",
    audience_ids: _StrListOpt = None,
    action: str = "attach",
    bid_adjustment_pct: float = 0,
    mode: str = "",
) -> dict:
    """Draft attaching, excluding or detaching audiences on a Microsoft Advertising campaign or ad group (preview only).

    attach adds the audiences with one bid adjustment (-90 to 900; again on
    an attached audience changes its adjustment), exclude keeps their
    members from the ads, detach removes them. Microsoft allows attached
    audiences on the campaign or on its ad groups, not both. mode (ad groups
    only): bid_only keeps the ads open to everyone, target_and_bid limits them
    to the attached audiences and needs a double confirmation. The returned
    plan_id is applied with confirm_and_apply, which refuses if the
    audiences changed after the preview.

    Changes audience criteria through the Microsoft Advertising API:
    https://learn.microsoft.com/advertising/campaign-management-service/audiencecriterion

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Campaign id (or pass ad_group_id).
        ad_group_id: Ad group id (or pass campaign_id).
        audience_ids: Audience ids from get_microsoft_audiences or search_microsoft_audiences.
        action: attach (default), exclude or detach.
        bid_adjustment_pct: Bid adjustment for attach, e.g. 20 for +20%.
        mode: bid_only or target_and_bid (ad group only); empty leaves it.
    """
    from adloop.microsoft_ads.manage import draft_microsoft_audience_attachment as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, ad_group_id=ad_group_id,
                 audience_ids=audience_ids, action=action, bid_adjustment_pct=bid_adjustment_pct, mode=mode)


@_tool(title="Draft a Microsoft Advertising campaign", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def draft_microsoft_campaign(
    ad_account_id: str = "",
    name: str = "",
    daily_budget: float = 0.0,
    bidding_strategy: str = "MaxConversions",
    target_cpa: float | None = None,
    languages: _StrListOpt = None,
    location_ids: _StrListOpt = None,
    excluded_location_ids: _StrListOpt = None,
    location_intent: str = "PeopleIn",
    tracking_url_template: str = "",
    final_url_suffix: str = "",
) -> dict:
    """Draft a new Microsoft Advertising Search campaign, created PAUSED with its locations (preview only).

    Requires a daily budget (capped by max_daily_budget), languages and
    included locations (languages=["All"] is refused). Defaults to
    MaxConversions and PeopleIn; MaxConversions is refused while no active
    conversion goal counts toward Conversions, because Microsoft refuses the
    campaign then (pass MaxClicks or EnhancedCpc; Microsoft stores manual CPC as
    EnhancedCpc, so ManualCpc is drafted as EnhancedCpc). The apply creates the
    campaign, then its location criteria, and names what was created if the
    second step fails. The returned plan_id is applied with confirm_and_apply.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        name: Campaign name (unique, at most 128 characters).
        daily_budget: Daily budget in the account currency.
        bidding_strategy: MaxConversions (default), MaxClicks or EnhancedCpc (ManualCpc becomes EnhancedCpc).
        target_cpa: Optional target cost per conversion.
        languages: Ad languages, e.g. ["English"].
        location_ids: Included location ids (search_microsoft_locations).
        excluded_location_ids: Excluded location ids.
        location_intent: PeopleIn (default) or PeopleInOrSearchingForOrViewingPages.
        tracking_url_template: Optional tracking template.
        final_url_suffix: Optional final URL suffix (e.g. utm parameters).
    """
    from adloop.microsoft_ads.manage import draft_microsoft_campaign as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, name=name, daily_budget=daily_budget,
                 bidding_strategy=bidding_strategy, target_cpa=target_cpa, languages=languages,
                 location_ids=location_ids, excluded_location_ids=excluded_location_ids,
                 location_intent=location_intent, tracking_url_template=tracking_url_template,
                 final_url_suffix=final_url_suffix)


@_tool(title="Draft a Microsoft Advertising ad group", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def draft_microsoft_ad_group(
    ad_account_id: str = "",
    campaign_id: str = "",
    name: str = "",
    cpc_bid: float | None = None,
    network: str = "OwnedAndOperatedOnly",
    keywords: _StrOrDictListOpt = None,
) -> dict:
    """Draft a new Microsoft Advertising ad group, optionally with keywords (preview only).

    The ad group is created active but serves only once one of its ads (new
    ads are paused) is enabled. Manual-bid campaigns need cpc_bid; broad
    match is refused unless the campaign uses conversion-based bidding
    (MaxConversions, MaxConversionValue or a target CPA/ROAS). network
    OwnedAndOperatedOnly (default) keeps ads off syndicated partner sites.
    The returned plan_id is applied with confirm_and_apply.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Parent campaign id.
        name: Ad group name (unique in the campaign).
        cpc_bid: Default max CPC in the account currency.
        network: OwnedAndOperatedOnly or OwnedAndOperatedAndSyndicatedSearch.
        keywords: Keywords as text or {"text", "match_type": Exact|Phrase|Broad, "bid"}; text defaults to Phrase.
    """
    from adloop.microsoft_ads.manage import draft_microsoft_ad_group as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, name=name,
                 cpc_bid=cpc_bid, network=network, keywords=keywords)


@_tool(title="Draft Microsoft Advertising ad group changes", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def update_microsoft_ad_group(
    ad_account_id: str = "",
    ad_group_id: str = "",
    name: str = "",
    cpc_bid: float | None = None,
    network: str = "",
    audience_ads_bid_adjustment: int | None = None,
) -> dict:
    """Draft Microsoft Advertising ad group changes: name, default bid, search network, Audience Network adjustment.

    A bid raise is capped by max_bid_increase_pct. audience_ads_bid_adjustment
    -100 keeps the ad group off the Microsoft Audience Network. The returned
    plan_id is applied with confirm_and_apply, which refuses if a changed
    setting was edited after the preview.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        ad_group_id: Ad group id.
        name: New name.
        cpc_bid: New default max CPC.
        network: OwnedAndOperatedOnly or OwnedAndOperatedAndSyndicatedSearch.
        audience_ads_bid_adjustment: -100 (off) to 900 percent.
    """
    from adloop.microsoft_ads.manage import update_microsoft_ad_group as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, ad_group_id=ad_group_id, name=name,
                 cpc_bid=cpc_bid, network=network, audience_ads_bid_adjustment=audience_ads_bid_adjustment)


@_tool(title="Draft Microsoft Advertising keywords", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def draft_microsoft_keywords(ad_account_id: str = "", ad_group_id: str = "", keywords: _StrOrDictListOpt = None) -> dict:
    """Draft adding keywords to a Microsoft Advertising ad group (preview only).

    Keywords already in the ad group are skipped; broad match is refused
    unless the campaign uses conversion-based bidding (MaxConversions,
    MaxConversionValue or a target CPA/ROAS). The returned plan_id is
    applied with confirm_and_apply.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        ad_group_id: Ad group id.
        keywords: Text or {"text", "match_type": Exact|Phrase|Broad, "bid"}; text defaults to Phrase.
    """
    from adloop.microsoft_ads.manage import draft_microsoft_keywords as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, ad_group_id=ad_group_id, keywords=keywords)


@_tool(title="Draft Microsoft Advertising keyword bids", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def update_microsoft_keyword_bids(ad_account_id: str = "", ad_group_id: str = "", bids: _DictListOpt = None) -> dict:
    """Draft keyword bid changes in one Microsoft Advertising ad group (preview only).

    Each raise is capped by max_bid_increase_pct against the keyword's
    current bid (or the ad group default). A null bid removes the keyword's
    own bid so the ad group default applies. The returned plan_id is applied
    with confirm_and_apply, which refuses if a bid changed after the preview.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        ad_group_id: Ad group id.
        bids: [{"keyword_id", "bid"}].
    """
    from adloop.microsoft_ads.manage import update_microsoft_keyword_bids as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, ad_group_id=ad_group_id, bids=bids)


@_tool(title="Draft Microsoft Advertising negative keywords", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def add_microsoft_negative_keywords(
    ad_account_id: str = "",
    campaign_id: str = "",
    ad_group_id: str = "",
    keywords: _StrListOpt = None,
    match_type: str = "Phrase",
) -> dict:
    """Draft negative keywords directly on one Microsoft Advertising campaign or ad group (preview only).

    Negatives already there are skipped, and the preview names active
    keywords they would block. A shared list (propose_microsoft_negative_keyword_list)
    is the reusable alternative. The returned plan_id is applied with
    confirm_and_apply.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Campaign id (or ad_group_id, not both).
        ad_group_id: Ad group id.
        keywords: Negative keyword texts.
        match_type: Phrase (default) or Exact.
    """
    from adloop.microsoft_ads.manage import add_microsoft_negative_keywords as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, ad_group_id=ad_group_id,
                 keywords=keywords, match_type=match_type)


@_tool(title="Draft a Microsoft Advertising negative keyword list", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def propose_microsoft_negative_keyword_list(
    ad_account_id: str = "",
    list_name: str = "",
    keywords: _StrListOpt = None,
    match_type: str = "Phrase",
    campaign_ids: _StrListOpt = None,
) -> dict:
    """Draft a new shared Microsoft Advertising negative keyword list and attach it to campaigns (preview only).

    Refuses a name that already exists (add_to_microsoft_negative_keyword_list
    appends to it) and campaigns already at Microsoft's 20-list limit; the
    preview names active keywords the negatives would block. The returned
    plan_id is applied with confirm_and_apply.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        list_name: List name.
        keywords: Negative keyword texts (up to 5,000).
        match_type: Phrase (default) or Exact.
        campaign_ids: Campaigns to attach the list to.
    """
    from adloop.microsoft_ads.manage import propose_microsoft_negative_keyword_list as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, list_name=list_name, keywords=keywords,
                 match_type=match_type, campaign_ids=campaign_ids)


@_tool(title="Draft adding to a Microsoft Advertising negative list", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def add_to_microsoft_negative_keyword_list(
    ad_account_id: str = "", list_id: str = "", keywords: _StrListOpt = None, match_type: str = "Phrase",
) -> dict:
    """Draft appending negatives to an existing Microsoft Advertising negative keyword list (preview only).

    Items already in the list are skipped; the preview names active
    keywords in attached campaigns that the new negatives would block. The
    returned plan_id is applied with confirm_and_apply.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        list_id: Shared list id (get_microsoft_negative_keywords).
        keywords: Negative keyword texts.
        match_type: Phrase (default) or Exact.
    """
    from adloop.microsoft_ads.manage import add_to_microsoft_negative_keyword_list as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, list_id=list_id, keywords=keywords, match_type=match_type)


@_tool(title="Draft attaching a Microsoft Advertising negative list", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def attach_microsoft_negative_keyword_list(ad_account_id: str = "", list_id: str = "", campaign_ids: _StrListOpt = None) -> dict:
    """Draft attaching a shared Microsoft Advertising negative keyword list to campaigns (preview only).

    Campaigns already attached are skipped. The returned plan_id is applied
    with confirm_and_apply.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        list_id: Shared list id.
        campaign_ids: Campaign ids.
    """
    from adloop.microsoft_ads.manage import attach_microsoft_negative_keyword_list as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, list_id=list_id, campaign_ids=campaign_ids)


@_tool(title="Draft detaching a Microsoft Advertising negative list", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def detach_microsoft_negative_keyword_list(ad_account_id: str = "", list_id: str = "", campaign_ids: _StrListOpt = None) -> dict:
    """Draft detaching a shared Microsoft Advertising negative keyword list from campaigns; the list stays (preview only).

    The returned plan_id is applied with confirm_and_apply.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        list_id: Shared list id.
        campaign_ids: Campaign ids.
    """
    from adloop.microsoft_ads.manage import detach_microsoft_negative_keyword_list as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, list_id=list_id, campaign_ids=campaign_ids)


@_tool(title="Draft a Microsoft Advertising responsive search ad", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def draft_microsoft_responsive_search_ad(
    ad_account_id: str = "",
    ad_group_id: str = "",
    headlines: _StrOrDictListOpt = None,
    descriptions: _StrOrDictListOpt = None,
    final_url: str = "",
    path1: str = "",
    path2: str = "",
) -> dict:
    """Draft a Microsoft Advertising responsive search ad, created PAUSED (preview only).

    Checks 3–15 headlines of at most 30 characters, 2–4 descriptions of at
    most 90, display paths of at most 15, pin slots that stay fillable and a
    reachable landing page. The returned plan_id is applied with
    confirm_and_apply; the dry run refuses an identical ad already in the
    ad group.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        ad_group_id: Ad group id.
        headlines: Text or {"text", "pinned_field": HEADLINE_1|HEADLINE_2|HEADLINE_3}.
        descriptions: Text or {"text", "pinned_field": DESCRIPTION_1|DESCRIPTION_2}.
        final_url: Landing page.
        path1: First display path.
        path2: Second display path (needs path1).
    """
    from adloop.microsoft_ads.manage import draft_microsoft_responsive_search_ad as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, ad_group_id=ad_group_id, headlines=headlines,
                 descriptions=descriptions, final_url=final_url, path1=path1, path2=path2)


@_tool(title="Draft Microsoft Advertising responsive search ad changes", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def update_microsoft_responsive_search_ad(
    ad_account_id: str = "",
    ad_id: str = "",
    headlines: _StrOrDictListOpt = None,
    descriptions: _StrOrDictListOpt = None,
    final_url: str = "",
    path1: str | None = None,
    path2: str | None = None,
) -> dict:
    """Draft changes to a Microsoft Advertising responsive search ad (preview only).

    headlines or descriptions replace that whole list; paths "" remove
    them. Edited ads go back to editorial review. The returned plan_id is
    applied with confirm_and_apply, which refuses if the ad changed after
    the preview.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        ad_id: Ad id.
        headlines: Full new list (text or {"text", "pinned_field"}).
        descriptions: Full new list.
        final_url: New landing page.
        path1: New first display path; "" removes it.
        path2: New second display path; "" removes it.
    """
    from adloop.microsoft_ads.manage import update_microsoft_responsive_search_ad as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, ad_id=ad_id, headlines=headlines,
                 descriptions=descriptions, final_url=final_url, path1=path1, path2=path2)


@_tool(title="Draft Microsoft Advertising sitelinks", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def draft_microsoft_sitelinks(ad_account_id: str = "", campaign_id: str = "", scope: str = "", sitelinks: _DictListOpt = None) -> dict:
    """Draft sitelinks for a Microsoft Advertising campaign or the account (preview only).

    Link text is at most 25 characters with descriptions (35 without);
    descriptions come in pairs of at most 35; every URL is checked.
    Sitelinks already linked are skipped. The returned plan_id is applied
    with confirm_and_apply.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Campaign id (or scope="account").
        scope: "account" links them to every campaign without its own.
        sitelinks: [{"link_text", "final_url", "description1", "description2"}].
    """
    from adloop.microsoft_ads.manage import draft_microsoft_sitelinks as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, scope=scope, sitelinks=sitelinks)


@_tool(title="Draft Microsoft Advertising callouts", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def draft_microsoft_callouts(ad_account_id: str = "", campaign_id: str = "", scope: str = "", callouts: _StrListOpt = None) -> dict:
    """Draft callouts (at most 25 characters each) for a Microsoft Advertising campaign or the account (preview only).

    Callouts already linked are skipped. The returned plan_id is applied
    with confirm_and_apply.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Campaign id (or scope="account").
        scope: "account" links them account-wide.
        callouts: Callout texts.
    """
    from adloop.microsoft_ads.manage import draft_microsoft_callouts as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, scope=scope, callouts=callouts)


@_tool(title="Draft a Microsoft Advertising structured snippet", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def draft_microsoft_structured_snippet(
    ad_account_id: str = "", campaign_id: str = "", scope: str = "", header: str = "", values: _StrListOpt = None,
) -> dict:
    """Draft a structured snippet (a header and 3–10 values) for a Microsoft Advertising campaign or the account (preview only).

    The returned plan_id is applied with confirm_and_apply.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Campaign id (or scope="account").
        scope: "account" links it account-wide.
        header: Microsoft header such as Services, Brands, Types.
        values: 3–10 values of at most 25 characters.
    """
    from adloop.microsoft_ads.manage import draft_microsoft_structured_snippet as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, scope=scope, header=header, values=values)


@_tool(title="Draft a Microsoft Advertising call extension", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def draft_microsoft_call_extension(ad_account_id: str = "", campaign_id: str = "", phone_number: str = "", country_code: str = "") -> dict:
    """Draft a call extension (phone number shown with the ads) for one Microsoft Advertising campaign (preview only).

    Microsoft allows one per campaign; a campaign that already has one is
    refused. The returned plan_id is applied with confirm_and_apply.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Campaign id.
        phone_number: The number to show (usually a call-tracking number).
        country_code: Two-letter country of the number, e.g. US.
    """
    from adloop.microsoft_ads.manage import draft_microsoft_call_extension as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, phone_number=phone_number,
                 country_code=country_code)


@_tool(title="Draft Microsoft Advertising image extensions", annotations=_WRITE, tags={"microsoft_ads"})
@_safe
def draft_microsoft_image_extension(
    ad_account_id: str = "",
    campaign_id: str = "",
    ad_group_id: str = "",
    scope: str = "",
    image_paths: _StrList = [],  # noqa: B006
    image_urls: _StrList = [],  # noqa: B006
    upload_ids: _StrList = [],  # noqa: B006
    alt_text: str = "",
    display_text: str = "",
    final_url: str = "",
) -> dict:
    """Draft image extensions (photos shown with Microsoft search ads) for a campaign, an ad group or the account (preview only).

    One image extension per image, up to 10 images. Each image is checked
    now against Microsoft's requirements: JPEG, PNG or non-animated GIF, at
    most 5 MB, a 1.91:1 aspect ratio (e.g. 1200x628), at least 703x368 and
    at most 2592 wide and 2048 high; a bad image is refused with the reason.
    Applying uploads the images to the account's media library, creates the
    extensions and links them; the dry run reads every image again and
    refuses one that changed. Image extensions can also take the ads into
    native placements on the Microsoft Audience Network. The returned
    plan_id is applied with confirm_and_apply.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        campaign_id: Campaign id (or ad_group_id, or scope="account").
        ad_group_id: Ad group id (from get_microsoft_ad_groups).
        scope: "account" links them to the whole account.
        image_paths: Local image files on the machine running AdLoop (not on
            a hosted server).
        image_urls: Public http(s) image URLs; private or internal addresses
            are refused.
        upload_ids: Ids of uploaded images (up_..., from upload_images or
            list_uploads), for images without a public URL.
        alt_text: Required, at most 35 characters: describes the image for
            screen readers and shows on hover. Used for every image.
        display_text: Optional caption (at most 35 characters) shown under each
            image in the multi-image layout; passing it makes the extensions
            eligible for that layout too.
        final_url: Optional landing page for clicks on the image (checked);
            empty uses the ad's own final URL.
    """
    from adloop.microsoft_ads.manage import draft_microsoft_image_extension as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, campaign_id=campaign_id, ad_group_id=ad_group_id,
                 scope=scope, image_paths=image_paths, image_urls=image_urls, upload_ids=upload_ids,
                 alt_text=alt_text, display_text=display_text, final_url=final_url)


@_tool(title="Draft removing a Microsoft Advertising entity", annotations=_DESTRUCTIVE, tags={"microsoft_ads"})
@_safe
def remove_microsoft_entity(ad_account_id: str = "", entity_type: str = "", entity_id: str = "") -> dict:
    """Draft deleting a Microsoft Advertising entity: irreversible, double confirmation (preview only).

    Removes a campaign, ad group, ad or keyword by id, or (by the remove_id
    the read tools return) a direct negative keyword, a negative list item,
    a location or schedule criterion, or an extension link (account,
    campaign or ad group, image extensions included). A criterion is read
    and named first; the last targeted location is refused (the campaign
    would serve everywhere; update_microsoft_campaign_targeting replaces
    the whole list). Pausing keeps
    history and can be undone. The returned plan_id is applied with
    confirm_and_apply.

    Args:
        ad_account_id: Microsoft ad account id. Empty uses the config default.
        entity_type: campaign, ad_group, ad, keyword, negative_keyword,
            negative_list_item, campaign_criterion or extension_association.
        entity_id: The id, or the remove_id for the composite types.
    """
    from adloop.microsoft_ads.manage import remove_microsoft_entity as _impl

    return _impl(current_config(), ad_account_id=ad_account_id, entity_type=entity_type, entity_id=entity_id)


# ---------------------------------------------------------------------------
# Tracking Tools
# ---------------------------------------------------------------------------


@_tool(title="Draft an Analytics key event", annotations=_WRITE, tags={"ga4"})
@_safe
def draft_key_event(
    event_name: str,
    counting_method: str = "ONCE_PER_EVENT",
    property_id: str = "",
    default_value: float | None = None,
    currency_code: str = "",
) -> dict:
    """Draft marking a GA4 event as a key event (conversion), or changing an existing one — returns a PREVIEW.

    The fix for "the event fires but isn't tracked as a conversion":
    attribution_check / validate_tracking diagnose it, this closes the loop.
    When the event already is a key event, the plan changes its counting
    method or default value instead and the preview shows before and after;
    nothing to change returns NO_CHANGE. Applies to future data only.
    Returns a preview with a plan_id and warnings; nothing changes until
    confirm_and_apply applies it.

    Args:
        event_name: Name of the GA4 event to mark as a key event, exactly as it
            fires (e.g. "sign_up", "purchase"). Required.
        counting_method: ONCE_PER_EVENT (counts every occurrence, e.g.
            purchases) or ONCE_PER_SESSION (counts once per session, e.g.
            sign-ups). Defaults to ONCE_PER_EVENT.
        property_id: Numeric GA4 property ID, with or without the "properties/"
            prefix. If empty, uses the default from config.
        default_value: Value GA4 gives each key event when the event sends
            no value parameter, e.g. 20 for a lead. Needs currency_code.
        currency_code: Three-letter currency of default_value, e.g. "EUR".
    """
    from adloop.ga4.write import draft_key_event as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
        event_name=event_name,
        counting_method=counting_method,
        default_value=default_value,
        currency_code=currency_code,
    )


@_tool(title="Draft removing an Analytics key event", annotations=_DESTRUCTIVE, tags={"ga4"})
@_safe
def draft_delete_key_event(
    event_name: str,
    property_id: str = "",
) -> dict:
    """Draft removing a GA4 key event so the event no longer counts as a conversion, returning a PREVIEW.

    The event itself keeps firing and stays in event reports; only its
    key-event status goes, for future data (key events already recorded are
    not reclassified). The draft resolves the event name against the
    property's key events (keyEvents.list), so the preview names the exact
    key event, its counting method and create time; an unknown name returns
    the existing key events, and one GA4 marks as not deletable is refused.
    Returns a preview with a plan_id and warnings; nothing changes until
    confirm_and_apply applies it (GA4 Admin API keyEvents.delete).

    Args:
        event_name: Event name of the key event to remove, exactly as listed
            by list_key_events (e.g. "sign_up"). Required.
        property_id: Numeric GA4 property ID, with or without the "properties/"
            prefix. If empty, uses the default from config.
    """
    from adloop.ga4.write import draft_delete_key_event as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
        event_name=event_name,
    )


@_tool(title="Draft an Analytics annotation", annotations=_DESTRUCTIVE, tags={"ga4"})
@_safe
def draft_ga4_annotation(
    action: str = "create",
    title: str = "",
    date: str = "",
    end_date: str = "",
    description: str | None = None,
    color: str = "",
    annotation: str = "",
    property_id: str = "",
) -> dict:
    """Draft creating, changing or deleting a GA4 annotation (a note on a date or date range in GA4's charts), returning a PREVIEW.

    Use it to mark what explains a change in the data: a site relaunch, a
    price change, a campaign start, a tracking fix. Create needs title and
    date; update and delete need the annotation's ID from
    list_ga4_annotations, and an update changes only the fields passed (the
    preview shows before and after). Annotations Google created itself
    cannot be changed. Nothing changes until confirm_and_apply applies it;
    the dry run re-reads the annotation and refuses if it was changed in
    GA4 after the preview. GA4 Admin API v1alpha (reportingDataAnnotations).

    Args:
        action: "create" (default), "update" or "delete".
        title: Up to 60 characters. Required for create.
        date: The day as YYYY-MM-DD, or the first day of a range together
            with end_date. Required for create.
        end_date: Last day of a range (YYYY-MM-DD); leave empty for one day.
        description: Up to 150 characters. On update, "" clears it.
        color: BLUE (default on create), GREEN, RED, PURPLE, BROWN or CYAN.
        annotation: ID or resource name of the annotation to update or
            delete (list_ga4_annotations).
        property_id: Numeric GA4 property ID, with or without the
            "properties/" prefix. If empty, uses the default from config.
    """
    from adloop.ga4.annotations import draft_ga4_annotation as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
        action=action,
        annotation=annotation,
        title=title,
        date_=date,
        end_date=end_date,
        description=description,
        color=color,
    )


@_tool(title="Draft an Analytics audience", annotations=_DESTRUCTIVE, tags={"ga4"})
@_safe
def draft_ga4_audience(
    action: str = "create",
    display_name: str = "",
    include_events: _StrList = [],  # noqa: B006
    exclude_events: _StrList = [],  # noqa: B006
    membership_duration_days: int = 30,
    exclude_permanently: bool = False,
    description: str | None = None,
    audience: str = "",
    property_id: str = "",
    include_pages: _StrList = [],  # noqa: B006
    exclude_pages: _StrList = [],  # noqa: B006
    sequence: _StrOrDictListOpt = None,
) -> dict:
    """Draft creating, renaming or archiving a GA4 audience — returns a PREVIEW.

    An audience is the users who sent certain events, viewed certain
    pages, or did a sequence of both in order. A linked Google Ads
    account receives it as a remarketing list within one to two days, to
    attach to campaigns with draft_audience_attachment: this is how to
    build a list of site visitors, of buyers, of visitors who did not
    buy, or of people who saw the pricing page without signing up. GA4
    fixes the conditions and the membership duration at creation;
    afterwards only the name and description can change, and archiving is
    permanent (it needs a double confirmation). The draft refuses a taken
    name and a full property, and the preview warns when the property's
    audiences would not reach Google Ads (see list_ga4_audiences). Nothing
    changes until confirm_and_apply applies the plan_id.

    Args:
        action: "create" (default), "update" (name and description only) or
            "archive".
        display_name: Name of the audience; required for create, the new
            name for update.
        include_events: Create only. Users who sent ANY of these events
            join, e.g. ["session_start"] for every visitor, ["purchase"]
            for buyers, ["sign_up", "generate_lead"] for leads. Together
            with include_pages it is still "any of".
        exclude_events: Create only. Users who sent any of these are kept
            out, e.g. include ["session_start"] and exclude ["purchase"]
            for visitors who did not buy.
        include_pages: Create only. Users who viewed a page whose full
            URL contains ANY of these texts join, e.g. ["/pricing"]
            (also matches /pricing/enterprise and /en/pricing). Not case
            sensitive.
        exclude_pages: Create only. Users who viewed such a page are kept
            out, e.g. ["/thank-you"].
        sequence: Create only, instead of include_events / include_pages.
            2 to 10 steps the user must do in this order. Each is an event
            name ("begin_checkout") or an object: {"event": "..."} or
            {"page": "/pricing"}, optionally with "directly_followed": true
            (no other event in between) and "within_minutes": 30 (after
            the step before). Exclusions can be added as usual.
        membership_duration_days: Create only. Days a user stays after
            last meeting the conditions, 1 to 540 (default 30).
        exclude_permanently: Create only. True keeps users out for good
            once they sent an excluded event; False (default) only while
            they keep meeting the exclusion within the membership window.
        description: Optional for create (one is written from the events);
            the new description for update.
        audience: For update and archive: the audience's display name or
            resource name from list_ga4_audiences.
        property_id: GA4 property as "properties/123456789" or the bare
            numeric ID. If empty, uses the default from config.
    """
    from adloop.ga4.audiences import draft_ga4_audience as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
        action=action,
        display_name=display_name,
        description=description,
        include_events=include_events,
        exclude_events=exclude_events,
        membership_duration_days=membership_duration_days,
        exclude_permanently=exclude_permanently,
        audience=audience,
        include_pages=include_pages,
        exclude_pages=exclude_pages,
        sequence=sequence,
    )


@_tool(title="Draft an Analytics custom dimension", annotations=_DESTRUCTIVE, tags={"ga4"})
@_safe
def draft_ga4_custom_dimension(
    action: str = "create",
    parameter_name: str = "",
    scope: str = "EVENT",
    display_name: str = "",
    description: str | None = None,
    disallow_ads_personalization: bool | None = None,
    custom_dimension: str = "",
    property_id: str = "",
) -> dict:
    """Draft registering, changing or archiving a GA4 custom dimension, returning a PREVIEW.

    Registering makes an event parameter (EVENT scope), a user property
    (USER) or an ecommerce item parameter (ITEM) reportable as a dimension.
    Before anything reaches Google the draft refuses a parameter that is
    already registered, a taken display name and a full property (see
    list_ga4_custom_definitions), and the preview warns that GA4 fills the
    dimension only from now on and that parameter_name and scope cannot
    change later. Update changes display_name, description or (USER scope)
    disallow_ads_personalization; archive removes it from reports and frees
    the slot, cannot be undone and needs a double confirmation. Nothing
    changes until confirm_and_apply applies it. GA4 Admin API
    (customDimensions).

    Args:
        action: "create" (default), "update" or "archive".
        parameter_name: The event parameter or user property name exactly as
            sent, e.g. "plan_type". Required for create; identifies the
            dimension for update and archive.
        scope: EVENT (default), USER or ITEM.
        display_name: Name shown in GA4; defaults to parameter_name on create.
        description: Up to 150 characters. On update, "" clears it.
        disallow_ads_personalization: USER scope only: keep this dimension out
            of ads personalization.
        custom_dimension: Resource name, instead of parameter_name, for update
            or archive.
        property_id: Numeric GA4 property ID, with or without the
            "properties/" prefix. If empty, uses the default from config.
    """
    from adloop.ga4.definitions import draft_ga4_custom_dimension as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
        action=action,
        parameter_name=parameter_name,
        scope=scope,
        display_name=display_name,
        description=description,
        disallow_ads_personalization=disallow_ads_personalization,
        custom_dimension=custom_dimension,
    )


@_tool(title="Draft an Analytics custom metric", annotations=_DESTRUCTIVE, tags={"ga4"})
@_safe
def draft_ga4_custom_metric(
    action: str = "create",
    parameter_name: str = "",
    display_name: str = "",
    description: str | None = None,
    measurement_unit: str = "",
    restricted_metric_type: _StrListOpt = None,
    custom_metric: str = "",
    property_id: str = "",
) -> dict:
    """Draft registering, changing or archiving a GA4 custom metric, returning a PREVIEW.

    Registering makes a numeric event parameter reportable as a metric. The
    draft refuses a parameter that is already registered, a taken display
    name and a full property (see list_ga4_custom_definitions), and the
    preview warns that GA4 fills the metric only from now on. Update changes
    display_name, description, measurement_unit or restricted_metric_type;
    archive removes it from reports, cannot be undone and needs a double
    confirmation. Nothing changes until confirm_and_apply applies it. GA4
    Admin API (customMetrics).

    Args:
        action: "create" (default), "update" or "archive".
        parameter_name: The numeric event parameter exactly as sent, e.g.
            "discount_amount". Required for create; identifies the metric for
            update and archive.
        display_name: Name shown in GA4; defaults to parameter_name on create.
        description: Up to 150 characters. On update, "" clears it.
        measurement_unit: STANDARD (default on create), CURRENCY, FEET,
            METERS, KILOMETERS, MILES, MILLISECONDS, SECONDS, MINUTES or HOURS.
        restricted_metric_type: For CURRENCY metrics, required: ["COST_DATA"]
            or ["REVENUE_DATA"] (or both).
        custom_metric: Resource name, instead of parameter_name, for update or
            archive.
        property_id: Numeric GA4 property ID, with or without the
            "properties/" prefix. If empty, uses the default from config.
    """
    from adloop.ga4.definitions import draft_ga4_custom_metric as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
        action=action,
        parameter_name=parameter_name,
        display_name=display_name,
        description=description,
        measurement_unit=measurement_unit,
        restricted_metric_type=restricted_metric_type,
        custom_metric=custom_metric,
    )


@_tool(title="Draft an Analytics data retention change", annotations=_DESTRUCTIVE, tags={"ga4"})
@_safe
def draft_ga4_data_retention(
    event_data_retention: str = "",
    user_data_retention: str = "",
    reset_user_data_on_new_activity: bool | None = None,
    property_id: str = "",
) -> dict:
    """Draft a change to how long GA4 keeps event- and user-level data, returning a PREVIEW.

    GA4 defaults to 2 months, which cuts explorations, funnels and other
    user-level reports short; standard properties allow 14 months, GA4 360
    up to 50. Standard reports are aggregated and not affected. Lengthening
    applies from now on (data already deleted does not come back);
    shortening deletes older data for good and needs a double confirmation.
    The preview shows before and after and reminds the user that a privacy
    policy naming a retention period must match. NO_CHANGE when the settings
    already match. Nothing changes until confirm_and_apply applies it; the
    dry run re-reads the settings and refuses if they changed in GA4 after
    the preview.

    Args:
        event_data_retention: Months to keep event-level data: 2, 14, 26, 38
            or 50 (or TWO_MONTHS, FOURTEEN_MONTHS, ...). Empty leaves it.
        user_data_retention: Months to keep user-level data, same values.
            Empty leaves it.
        reset_user_data_on_new_activity: True restarts a user's retention
            period with each new event from that user. Empty leaves it.
        property_id: Numeric GA4 property ID, with or without the
            "properties/" prefix. If empty, uses the default from config.
    """
    from adloop.ga4.retention import draft_ga4_data_retention as _impl

    return _impl(
        current_config(),
        property_id=property_id or current_config().ga4.property_id,
        event_data_retention=event_data_retention,
        user_data_retention=user_data_retention,
        reset_user_data_on_new_activity=reset_user_data_on_new_activity,
    )


@_tool(title="Draft a conversion action", annotations=_WRITE, tags={"ads"})
@_safe
def draft_create_conversion_action(
    name: str,
    type_: str,
    category: str = "DEFAULT",
    default_value: float = 0,
    currency_code: str = "USD",
    always_use_default_value: bool = False,
    counting_type: str = "ONE_PER_CLICK",
    phone_call_duration_seconds: int = 0,
    primary_for_goal: bool = True,
    include_in_conversions_metric: bool = True,
    click_through_window_days: int = 0,
    view_through_window_days: int = 0,
    attribution_model: str = "",
    customer_id: str = "",
) -> dict:
    """Draft a new Google Ads ConversionAction — returns a PREVIEW.

    Returns a preview with a plan_id (plus warnings where relevant); nothing
    changes until confirm_and_apply applies it. SMART_CAMPAIGN_* and
    GOOGLE_HOSTED types are auto-managed by Google and rejected with
    MUTATE_NOT_ALLOWED.

    Args:
        name: Conversion action name as it appears in Google Ads. Required.
        type_: ConversionActionType enum value, e.g. AD_CALL, WEBSITE_CALL,
            WEBPAGE, WEBPAGE_CODELESS, GOOGLE_ANALYTICS_4_CUSTOM,
            GOOGLE_ANALYTICS_4_PURCHASE, UPLOAD_CALLS, UPLOAD_CLICKS.
        category: ConversionActionCategory enum value, e.g. PHONE_CALL_LEAD,
            SUBMIT_LEAD_FORM, PURCHASE, ... (default DEFAULT).
        default_value: Value attributed to each conversion, in currency_code
            units (not micros). Must be >= 0. A positive default_value with
            always_use_default_value=False is a legal "fallback" config: the
            preview warns but does NOT flip the flag.
        currency_code: 3-letter ISO 4217 currency code for default_value
            (default USD).
        always_use_default_value: True ignores transaction values from the
            tag/import and always uses default_value; False uses default_value
            only as a fallback when no value is supplied.
        counting_type: ONE_PER_CLICK (default; one conversion per click, typical
            for lead gen) or MANY_PER_CLICK (every conversion counts, typical
            for ecommerce).
        phone_call_duration_seconds: Minimum call length in seconds for a call
            to count; only meaningful for call conversions (PHONE_CALL_LEAD
            category). 0 leaves Google's default.
        primary_for_goal: True (default) makes it a Primary action that Smart
            Bidding optimizes toward; False makes it Secondary (recorded only,
            unless a campaign's custom conversion goal includes it).
        include_in_conversions_metric: Never sent, and False is refused: Google
            answers IMMUTABLE_FIELD for any value set directly. It derives the
            value from primary_for_goal and the category's goal; pass
            primary_for_goal=False to create a Secondary action.
        click_through_window_days: Click-through attribution window in days,
            1-90. 0 leaves Google's default.
        view_through_window_days: View-through attribution window in days,
            1-30. 0 leaves Google's default.
        attribution_model: AttributionModel enum value, e.g.
            GOOGLE_SEARCH_ATTRIBUTION_DATA_DRIVEN. Empty leaves Google's default.
        customer_id: Google Ads customer ID (digits, dashes allowed). Defaults
            to the configured account.
    """
    from adloop.ads.conversion_actions import (
        draft_create_conversion_action as _impl,
    )

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        name=name,
        type_=type_,
        category=category,
        default_value=default_value,
        currency_code=currency_code,
        always_use_default_value=always_use_default_value,
        counting_type=counting_type,
        phone_call_duration_seconds=phone_call_duration_seconds,
        primary_for_goal=primary_for_goal,
        include_in_conversions_metric=include_in_conversions_metric,
        click_through_window_days=click_through_window_days,
        view_through_window_days=view_through_window_days,
        attribution_model=attribution_model,
    )


@_tool(title="Draft conversion action changes", annotations=_WRITE, tags={"ads"})
@_safe
def draft_update_conversion_action(
    conversion_action_id: str,
    name: str = "",
    primary_for_goal: bool | None = None,
    default_value: float = 0,
    currency_code: str = "",
    always_use_default_value: bool | None = None,
    counting_type: str = "",
    phone_call_duration_seconds: int = 0,
    include_in_conversions_metric: bool | None = None,
    click_through_window_days: int = 0,
    view_through_window_days: int = 0,
    attribution_model: str = "",
    customer_id: str = "",
    category: str = "",
) -> dict:
    """Draft a partial UPDATE of an existing ConversionAction — returns PREVIEW.

    Only parameters passed non-empty/non-default are sent to the API.
    Covers renaming, demoting a Primary to Secondary, changing value,
    adjusting the call-duration threshold, changing attribution, or moving
    the action to another goal with category.
    SMART_CAMPAIGN_* and GOOGLE_HOSTED types reject mutations with
    MUTATE_NOT_ALLOWED at apply time. Returns a preview with a plan_id (plus
    warnings where relevant); nothing changes until confirm_and_apply applies
    it.

    Args:
        conversion_action_id: Numeric ConversionAction ID. It comes from:
            SELECT conversion_action.id, conversion_action.name FROM
            conversion_action.
        name: New name. Empty keeps the current name.
        primary_for_goal: True makes it Primary (Smart Bidding optimizes toward
            it); False demotes it to Secondary. Omit to leave unchanged.
        default_value: New default value in the action's currency (not micros),
            >= 0. 0 leaves it unchanged.
        currency_code: New 3-letter ISO 4217 currency code. Empty leaves it
            unchanged.
        always_use_default_value: True always uses default_value; False uses
            it only as a fallback when the tag/import supplies no value (the
            preview warns when combined with a positive default_value). Omit to
            leave unchanged.
        counting_type: ONE_PER_CLICK or MANY_PER_CLICK. Empty leaves it
            unchanged.
        phone_call_duration_seconds: Minimum call length in seconds for a call
            to count. 0 leaves it unchanged.
        include_in_conversions_metric: Refused when passed: Google answers
            IMMUTABLE_FIELD at apply, and a dry run does not catch it. It derives
            the value from primary_for_goal and whether the goal of the action's
            category is biddable; use those instead.
        click_through_window_days: Click-through attribution window in days,
            1-90. 0 leaves it unchanged.
        view_through_window_days: View-through attribution window in days,
            1-30. 0 leaves it unchanged.
        attribution_model: AttributionModel enum value, e.g.
            GOOGLE_SEARCH_ATTRIBUTION_DATA_DRIVEN. Empty leaves it unchanged.
        customer_id: Google Ads customer ID (digits, dashes allowed). Defaults
            to the configured account.
        category: ConversionActionCategory to move the action to, e.g.
            PHONE_CALL_LEAD; that decides which goal it belongs to. The preview
            pins the current one (current_category); if the category is changed
            in Google Ads before the apply, nothing is sent. Empty leaves it
            unchanged.
    """
    from adloop.ads.conversion_actions import (
        draft_update_conversion_action as _impl,
    )

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        conversion_action_id=conversion_action_id,
        name=name,
        primary_for_goal=primary_for_goal,
        default_value=default_value,
        currency_code=currency_code,
        always_use_default_value=always_use_default_value,
        counting_type=counting_type,
        phone_call_duration_seconds=phone_call_duration_seconds,
        include_in_conversions_metric=include_in_conversions_metric,
        click_through_window_days=click_through_window_days,
        view_through_window_days=view_through_window_days,
        attribution_model=attribution_model,
        category=category,
    )


@_tool(title="Draft removing a conversion action", annotations=_WRITE, tags={"ads"})
@_safe
def draft_remove_conversion_action(
    conversion_action_id: str,
    customer_id: str = "",
) -> dict:
    """Draft a REMOVAL of a ConversionAction — returns a PREVIEW.

    Removal stops counting and drops the action from goal lists; historical
    data is preserved. AdLoop cannot undo it: a removed action can only be
    re-enabled by hand in the Google Ads interface. SMART_CAMPAIGN_* and
    GOOGLE_HOSTED types reject removal with MUTATE_NOT_ALLOWED. Returns a
    preview with a plan_id; nothing changes until confirm_and_apply applies it.

    Args:
        conversion_action_id: Numeric ConversionAction ID, e.g. from SELECT
            conversion_action.id, conversion_action.name FROM conversion_action.
        customer_id: Google Ads customer ID (digits, dashes allowed). Defaults
            to the configured account.
    """
    from adloop.ads.conversion_actions import (
        draft_remove_conversion_action as _impl,
    )

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        conversion_action_id=conversion_action_id,
    )


@_tool(title="Draft call conversion upload", annotations=_DESTRUCTIVE, tags={"ads"})
@_safe
def draft_upload_call_conversions(
    csv_path: str = "",
    upload_id: str = "",
    default_region: str = "",
    consent: dict | None = None,
    customer_id: str = "",
) -> dict:
    """Draft an offline CALL-conversion upload from a CSV — returns a PREVIEW.

    Uploads call conversions via ConversionUploadService.UploadCallConversions,
    matching the call against the ad click by the caller's phone number.
    The CSV must have columns: Caller's Phone Number,
    Call Start Time, Conversion Name, Conversion Time, Conversion Value,
    Conversion Currency. The Conversion Name must match an existing
    UPLOAD_CALLS-type conversion action — verified against the account while
    drafting, so a typo fails here rather than after the upload. Optional
    `Ad User Data` and `Ad Personalization` columns carry consent per row.

    The CSV comes from csv_path (a file on the machine running AdLoop) or
    from upload_id (a file uploaded with upload_conversion_csv, the only way
    on AdLoop Cloud). An uploaded file is deleted once the draft has read it.

    PII: the caller phone number is required RAW by Google (it cannot be
    hashed), so it lives in the plan's apply-only payload — the preview shows
    redacted ids and counts, the audit log and `plan.changes` show neither.
    Apply uploads exactly what you previewed (no CSV re-read).

    Phone numbers are normalized with libphonenumber semantics: a number
    carries no country code needs ``default_region``, an extension is dropped,
    and the German trunk marker in "+49 (0)89 …" is handled. Rows whose number
    stays unusable are skipped and reported in `skipped_rows` instead of being
    uploaded to no effect.

    Rows that repeat inside one file are named in `dedup_warnings`. A call
    upload has no dedup key at Google, so each of them still goes out as its
    own conversion — the warning is the only place that says so.

    Returns a preview with a plan_id, the row counts, the consent the rows
    actually carry (`consent_summary`) and the skipped rows; nothing is
    uploaded until that preview is confirmed.

    Args:
        csv_path: Path of the CSV file holding the upload rows, read on the
            machine that runs AdLoop. Refused on the hosted server; use
            upload_id there.
        upload_id: Id of a CSV uploaded with upload_conversion_csv (up_...),
            instead of csv_path.
        default_region: ISO 3166-1 alpha-2 country assumed for phone numbers
            that carry no country code, e.g. "DE" for "0151 12345678". Empty
            leaves such numbers unusable and the row is skipped.
        consent: Consent signals for GDPR/EEA, as an object with "ad_user_data"
            and/or "ad_personalization", each "GRANTED", "DENIED" or
            "UNSPECIFIED". None sends UNSPECIFIED. A row whose own "Ad User
            Data" / "Ad Personalization" columns are filled in overrides this
            for that row; empty cells fall back to it.
        customer_id: Google Ads customer ID (digits, e.g. "1234567890"). Empty
            uses the configured default account.
    """
    from adloop.ads.conversion_actions import (
        draft_upload_call_conversions as _impl,
    )

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        csv_path=csv_path,
        upload_id=upload_id,
        default_region=default_region,
        consent=consent,
    )


@_tool(title="Draft enhanced conversions upload", annotations=_DESTRUCTIVE, tags={"ads"})
@_safe
def draft_upload_enhanced_conversions_for_leads(
    csv_path: str = "",
    upload_id: str = "",
    default_region: str = "",
    consent: dict | None = None,
    customer_id: str = "",
) -> dict:
    """Draft an Enhanced Conversions for LEADS upload from a CSV — PREVIEW.

    Uploads lead conversions via
    ConversionUploadService.UploadClickConversions with user_identifiers,
    matching hashed customer PII back to the Google users who clicked the ads.
    The CSV holds RAW PII in columns: Email, Phone
    Number, First Name, Last Name (plus Conversion Name, Conversion Time,
    Conversion Value, Conversion Currency; optional Order ID dedup key, and
    optional `Ad User Data` / `Ad Personalization` consent columns).

    PII is normalized and SHA-256-hashed AT PREVIEW TIME — only the hashes are
    stored in the plan. Raw email/phone/name never land in the plan or the
    audit log. A cell that already is a SHA-256 hex digest (a CRM export that
    hashes before writing) is used as it is. The target conversion action must
    be UPLOAD_CLICKS-type.

    An Order ID column makes re-uploads dedup instead of double-counting.

    Rows that repeat inside one file are named in `dedup_warnings`. Rows
    sharing an Order ID count once at Google; two rows with different Order
    IDs are two real orders and are not reported.

    The CSV comes from csv_path (a file on the machine running AdLoop) or
    from upload_id (a file uploaded with upload_conversion_csv, the only way
    on AdLoop Cloud). An uploaded file is deleted once the draft has read it.

    Returns a preview with a plan_id, the row counts, the consent the rows
    actually carry (`consent_summary`) and the skipped rows; nothing is
    uploaded until that preview is confirmed.

    Args:
        csv_path: Path of the CSV file holding the upload rows, read on the
            machine that runs AdLoop. Refused on the hosted server; use
            upload_id there.
        upload_id: Id of a CSV uploaded with upload_conversion_csv (up_...),
            instead of csv_path.
        default_region: ISO 3166-1 alpha-2 country assumed for phone numbers
            that carry no country code, e.g. "DE" for "0151 12345678". Empty
            leaves such numbers unusable; the row still uploads when its email
            or its complete address identifies the lead.
        consent: Consent signals for GDPR/EEA, as an object with "ad_user_data"
            and/or "ad_personalization", each "GRANTED", "DENIED" or
            "UNSPECIFIED". None sends UNSPECIFIED. A row whose own "Ad User
            Data" / "Ad Personalization" columns are filled in overrides this
            for that row; empty cells fall back to it.
        customer_id: Google Ads customer ID (digits, e.g. "1234567890"). Empty
            uses the configured default account.
    """
    from adloop.ads.conversion_actions import (
        draft_upload_enhanced_conversions_for_leads as _impl,
    )

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        csv_path=csv_path,
        upload_id=upload_id,
        default_region=default_region,
        consent=consent,
    )


@_tool(title="Validate tracking", annotations=_READONLY, tags={"tracking"})
@_safe
def validate_tracking(
    expected_events: _StrList,
    property_id: str = "",
    date_range_start: str = "28daysAgo",
    date_range_end: str = "today",
) -> dict:
    """Compare tracking events found in the codebase against actual GA4 data.

    Takes the event names found in the codebase's gtag('event', ...) or
    dataLayer.push calls and checks which ones actually fire in GA4.

    Returns matched events with their GA4 counts, events missing from GA4,
    unexpected GA4 events, auto-collected events (page_view, session_start,
    etc.), insights on likely causes, and the date range.

    Args:
        expected_events: Event names found in the codebase, e.g. ["sign_up",
            "purchase"].
        property_id: GA4 property as "properties/123456789" (see
            get_account_summaries). If empty, uses the default from config.
        date_range_start: Start date: "today", "yesterday", "NdaysAgo" (e.g.
            "28daysAgo"), or "YYYY-MM-DD".
        date_range_end: End date, same formats as date_range_start.
    """
    from adloop.tracking import validate_tracking as _impl

    return _impl(
        current_config(),
        expected_events=expected_events,
        property_id=property_id or current_config().ga4.property_id,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
    )


@_tool(title="Generate tracking code", annotations=_READONLY, tags={"tracking"})
@_safe
def generate_tracking_code(
    event_name: str,
    event_params: dict | None = None,
    trigger: str = "",
    property_id: str = "",
    check_existing: bool = True,
) -> dict:
    """Generate a GA4 event tracking JavaScript snippet.

    Produces ready-to-paste gtag code for the specified event. Includes
    recommended parameters for well-known GA4 events (sign_up, purchase, etc.).
    Optionally checks GA4 to warn if the event already fires. Returns the
    javascript snippet, already_exists / existing_count from GA4, and notes
    (duplicates, marking it as a key event, GDPR consent).

    Args:
        event_name: GA4 event name for the snippet, e.g. "sign_up" or
            "generate_lead".
        event_params: Event parameters as a name-to-value object, e.g.
            {"method": "email"}. Missing recommended parameters for well-known
            events are added as typed placeholders.
        trigger: "form_submit", "button_click", or "page_load" — wraps the gtag
            call in an appropriate event listener (with a YOUR_SELECTOR
            placeholder for forms and buttons). Empty = bare gtag call.
        property_id: GA4 property as "properties/123456789" used for the
            existing-event check. If empty, uses the default from config.
        check_existing: When true (default), looks up the last 28 days of GA4
            events to report whether this event already fires.
    """
    from adloop.tracking import generate_tracking_code as _impl

    return _impl(
        current_config(),
        event_name=event_name,
        event_params=event_params,
        trigger=trigger,
        property_id=property_id or current_config().ga4.property_id,
        check_existing=check_existing,
    )


# ---------------------------------------------------------------------------
# Planning Tools
# ---------------------------------------------------------------------------


@_tool(title="Budget forecast", annotations=_READONLY, tags={"ads"})
@_safe
def estimate_budget(
    keywords: _DictList,
    daily_budget: float = 0,
    geo_target_id: str = "2276",
    language_id: str = "1000",
    forecast_days: int = 30,
    customer_id: str = "",
) -> dict:
    """Forecast clicks, cost, and conversions for a set of keywords.

    Uses Google Ads Keyword Planner to estimate campaign performance without
    creating anything. Essential for budget planning before launching campaigns.
    Per-keyword max_cpc values are collapsed to a campaign-level manual CPC
    cap (the highest one) — the Ads API forecast takes no per-keyword bids.
    Returns estimated clicks, cost, avg CPC, conversions and avg CPA for the
    forecast period, daily estimates, and insights.

    Args:
        keywords: List of {"text": "keyword", "match_type": "EXACT|PHRASE|BROAD",
            "max_cpc": 1.50}. match_type defaults to BROAD; max_cpc is optional
            (defaults to 1.00 in account currency, not micros). At least one
            keyword is required.
        daily_budget: Daily budget in account currency. If provided, insights
            will show what % of traffic the budget captures. 0 = no budget
            comparison.
        geo_target_id: Geo target constant ID (2276=Germany, 2840=USA, 2826=UK,
            2250=France). Defaults to 2276.
        language_id: Language constant ID (1000=English, 1001=German,
            1002=French, 1003=Spanish). Defaults to 1000.
        forecast_days: Forecast horizon in days, starting tomorrow (default 30).
        customer_id: Google Ads customer ID (digits, dashes allowed). Defaults
            to the configured account.
    """
    from adloop.ads.forecast import estimate_budget as _impl

    return _impl(
        current_config(),
        keywords=keywords,
        daily_budget=daily_budget,
        geo_target_id=geo_target_id,
        language_id=language_id,
        forecast_days=forecast_days,
        customer_id=customer_id or current_config().ads.customer_id,
    )


@_tool(title="Keyword ideas", annotations=_READONLY, tags={"ads"})
@_safe
def discover_keywords(
    seed_keywords: _StrList = [],  # noqa: B006
    url: str = "",
    geo_target_id: str = "2276",
    language_id: str = "1000",
    page_size: int = 50,
    customer_id: str = "",
    include_monthly_volumes: bool = False,
) -> dict:
    """Discover new keyword ideas using Google Ads Keyword Planner.

    Mirrors the "Discover new keywords" UI in Keyword Planner: start with
    keywords (seed_keywords), start with a website (url), or both together
    for more targeted ideas. At least one of seed_keywords or url is required.

    Returns keyword ideas sorted by avg monthly search volume, with
    competition level (LOW/MEDIUM/HIGH) and top-of-page bid range, plus the
    seeds used and insights.

    Args:
        seed_keywords: Seed terms, e.g. ["running shoes", "trail running"].
        url: A landing page or site URL to extract ideas from, e.g.
            "https://example.com/products".
        geo_target_id: Geo target constant ID (2276=Germany, 2840=USA, 2826=UK).
            Defaults to 2276.
        language_id: Language constant ID (1000=English, 1001=German,
            1002=French). Defaults to 1000.
        page_size: Max keyword ideas to return (default 50, clamped to 1-1000),
            highest search volume first. ideas_available in the result says
            how many Google has.
        customer_id: Google Ads customer ID (digits, dashes allowed). Defaults
            to the configured account.
        include_monthly_volumes: true adds per-month search history (last 24
            months, top-20 ideas) plus a seasonality insight — relevant to
            questions about demand trends, seasonality, or "when should I ramp
            budget".
    """
    from adloop.ads.forecast import discover_keywords as _impl

    return _impl(
        current_config(),
        seed_keywords=seed_keywords,
        url=url,
        geo_target_id=geo_target_id,
        language_id=language_id,
        page_size=page_size,
        customer_id=customer_id or current_config().ads.customer_id,
        include_monthly_volumes=include_monthly_volumes,
    )


# ---------------------------------------------------------------------------
# Google Ads — Brand Tools
# ---------------------------------------------------------------------------


@_tool(title="Suggest brands", annotations=_READONLY, tags={"ads"})
@_safe
def suggest_brands(
    brand_prefix: str,
    selected_brand_ids: _StrList = [],  # noqa: B006
    customer_id: str = "",
) -> dict:
    """Resolve a brand name to the brands Google recognizes for it.

    Mirrors the brand picker in the Google Ads UI
    (BrandSuggestionService.SuggestBrands): takes a free-text name such as
    "EscapeGame München" or "NoWayOut" and returns the matching brands with
    their ID, display name, state, and associated URLs.

    The returned brand ID is the Commercial Knowledge Graph ID. Brand
    criteria — brand lists, brand exclusions — target that ID, not a display
    name, so a name is resolved here before it can go into a brand list.

    Args:
        brand_prefix: The brand name to look up, free text (e.g. "NoWayOut").
        selected_brand_ids: Commercial Knowledge Graph MIDs already picked,
            handed back so Google keeps them in the suggestion set while the
            prefix narrows. Optional.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.brands import suggest_brands as _impl

    return _impl(
        current_config(),
        brand_prefix=brand_prefix,
        selected_brand_ids=selected_brand_ids,
        customer_id=customer_id or current_config().ads.customer_id,
    )


@_tool(title="Check brand names", annotations=_READONLY, tags={"ads"})
@_safe
def check_brand_names(
    brand_names: _StrList,
    customer_id: str = "",
) -> dict:
    """Check a list of brand names against Google's brand knowledge graph.

    One SuggestBrands call per name, for the case where a shortlist has to be
    triaged instead of a single name resolved: which of these brands does
    Google know at all, and what is the ID of each?

    Returns checked / matched / no_match counts and one result per name with
    status "matched" (with a best-match brand plus all candidates) or
    "no_match" (empty candidate list — a normal answer, not an error).
    exact_match marks a candidate whose name matches the query apart from case
    and punctuation; anything else is a Google suggestion, not a guarantee.

    Args:
        brand_names: The names to triage, at most 25 per call — the API
            resolves one prefix per request, so longer lists take several calls.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.brands import check_brand_names as _impl

    return _impl(
        current_config(),
        brand_names=brand_names,
        customer_id=customer_id or current_config().ads.customer_id,
    )

@_tool(title="List brand lists", annotations=_READONLY, tags={"ads"})
@_safe
def get_brand_lists(
    customer_id: str = "",
) -> dict:
    """List all brand lists (SharedSets of type BRANDS) in the account.

    Returns each list's ID, name, status, and member count, plus the total —
    the basis for reusing an existing list with add_to_brand_list instead of
    duplicating it with propose_brand_list.

    Args:
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.brands import get_brand_lists as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
    )

@_tool(title="Brands in a brand list", annotations=_READONLY, tags={"ads"})
@_safe
def get_brand_list_brands(
    shared_set_id: str,
    customer_id: str = "",
) -> dict:
    """List the brands inside a brand list.

    Returns the brands and their total. Each entry carries brand.entity_id
    (the Commercial KG MID that suggest_brands returns as id), the display
    name, primary URL, status and a criterion_id — the latter is what
    remove_from_brand_list needs.

    Args:
        shared_set_id: Numeric list ID from get_brand_lists (shared_set.id).
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.brands import get_brand_list_brands as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        shared_set_id=shared_set_id,
    )

@_tool(title="Campaigns using a brand list", annotations=_READONLY, tags={"ads"})
@_safe
def get_brand_list_campaigns(
    shared_set_id: str = "",
    customer_id: str = "",
) -> dict:
    """List which campaigns a brand list is attached to.

    Brand lists attach as CampaignCriterion rows of type BRAND_LIST (not as
    CampaignSharedSet like negative keyword lists). Returns each attachment's
    campaign ID, name and status, the criterion, and `role`: "excluded" when
    the criterion is negative, "targeted" when it restricts targeting to the
    list.

    Args:
        shared_set_id: Numeric list ID from get_brand_lists. When omitted,
            all brand-list attachments in the account are returned.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.brands import get_brand_list_campaigns as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        shared_set_id=shared_set_id,
    )

@_tool(title="Draft a brand list", annotations=_WRITE, tags={"ads"})
@_safe
def propose_brand_list(
    list_name: str,
    brand_ids: _StrList,
    campaign_ids: _StrList = [],  # noqa: B006
    negative: bool = True,
    customer_id: str = "",
) -> dict:
    """Draft a brand list and optionally attach it to campaigns — returns a PREVIEW.

    Creates a SharedSet of type BRANDS, fills it with brands, and — when
    campaign_ids is given — attaches it to those campaigns.

    Returns a preview with a plan_id; nothing changes until the returned
    plan_id is applied with confirm_and_apply.

    Args:
        list_name: Name for the new list, as it should appear in Google Ads.
        brand_ids: Commercial Knowledge Graph MIDs — the `id` field from
            suggest_brands / check_brand_names, which resolve names; a
            display name alone cannot be written. Duplicates are dropped.
        campaign_ids: Optional numeric campaign IDs. When omitted, the list is
            created without being used yet; attach_brand_list_to_campaigns
            attaches it later.
        negative: True (default) excludes the brands from those campaigns;
            False restricts targeting to them instead.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.write import propose_brand_list as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        list_name=list_name,
        brand_ids=brand_ids,
        campaign_ids=campaign_ids,
        negative=negative,
    )

@_tool(title="Draft additions to a brand list", annotations=_WRITE, tags={"ads"})
@_safe
def add_to_brand_list(
    shared_set_id: str,
    brand_ids: _StrList,
    customer_id: str = "",
) -> dict:
    """Append brands to an EXISTING brand list — returns a PREVIEW.

    For a list that already exists and only needs more brands
    (propose_brand_list creates a new list instead). The shared_set_id comes
    from get_brand_lists; get_brand_list_brands shows the brands already in
    the list, which makes a brand that would be added twice visible.

    Returns a preview with a plan_id; nothing changes until the returned
    plan_id is applied with confirm_and_apply.

    Args:
        shared_set_id: Numeric list ID from get_brand_lists.
        brand_ids: Commercial Knowledge Graph MIDs from suggest_brands.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.write import add_to_brand_list as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        shared_set_id=shared_set_id,
        brand_ids=brand_ids,
    )

@_tool(title="Draft removing brands from a list", annotations=_DESTRUCTIVE, tags={"ads"})
@_safe
def remove_from_brand_list(
    shared_set_id: str,
    criterion_ids: _StrList,
    customer_id: str = "",
) -> dict:
    """Remove brands from a brand list — returns a PREVIEW.

    SharedCriteria have no status field, so removal is the only way to take a
    brand out of a list — there is nothing to pause. Removing a brand does not
    detach the list from any campaign.

    Returns a preview with a plan_id; nothing changes until the returned
    plan_id is applied with confirm_and_apply.

    Args:
        shared_set_id: Numeric list ID from get_brand_lists.
        criterion_ids: Numeric criterion_id values from get_brand_list_brands.
            This is irreversible — the brand leaves the list immediately.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.write import remove_from_brand_list as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        shared_set_id=shared_set_id,
        criterion_ids=criterion_ids,
    )

@_tool(title="Draft attaching a brand list", annotations=_WRITE, tags={"ads"})
@_safe
def attach_brand_list_to_campaigns(
    shared_set_id: str,
    campaign_ids: _StrList,
    negative: bool = True,
    customer_id: str = "",
) -> dict:
    """Attach an existing brand list to one or more campaigns — returns a PREVIEW.

    Creates a CampaignCriterion.brand_list per campaign. This is NOT the
    CampaignSharedSet linkage used for negative keyword lists — brand lists are
    criteria, and `negative` decides the role. The shared_set_id comes from
    get_brand_lists; get_brand_list_campaigns lists existing attachments.

    Returns a preview with a plan_id; nothing changes until the returned
    plan_id is applied with confirm_and_apply.

    Args:
        shared_set_id: Numeric list ID from get_brand_lists.
        campaign_ids: Numeric campaign IDs to attach the list to.
        negative: True (default) excludes the brands from those campaigns;
            False restricts targeting to them instead.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.write import attach_brand_list_to_campaigns as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        shared_set_id=shared_set_id,
        campaign_ids=campaign_ids,
        negative=negative,
    )

@_tool(title="Draft detaching a brand list", annotations=_DESTRUCTIVE, tags={"ads"})
@_safe
def detach_brand_list_from_campaigns(
    shared_set_id: str,
    campaign_ids: _StrList,
    customer_id: str = "",
) -> dict:
    """Detach a brand list from one or more campaigns — returns a PREVIEW.

    Removes the CampaignCriterion rows linking the list to those campaigns; the
    list itself and its brands are unchanged. get_brand_list_campaigns lists
    the existing attachments.

    Returns a preview with a plan_id; nothing changes until the returned
    plan_id is applied with confirm_and_apply.

    Args:
        shared_set_id: Numeric list ID from get_brand_lists.
        campaign_ids: Numeric campaign IDs to detach the list from. Campaigns
            that do not carry the list are reported as `not_attached` in the
            apply result instead of failing the batch.
        customer_id: Ads account ID. Defaults to the configured account.
    """
    from adloop.ads.write import detach_brand_list_from_campaigns as _impl

    return _impl(
        current_config(),
        customer_id=customer_id or current_config().ads.customer_id,
        shared_set_id=shared_set_id,
        campaign_ids=campaign_ids,
    )


# ---------------------------------------------------------------------------
# Optional local-only debug tools (not shipped in git).
# ---------------------------------------------------------------------------
# Activated by ``ADLOOP_DEBUG_TOOLS=1``. The module file is .gitignored and
# only present on developer machines doing MCP-host stress testing.

import os as _os  # noqa: E402

if _os.getenv("ADLOOP_DEBUG_TOOLS", "").lower() in ("1", "true", "yes", "on"):
    try:
        from adloop import _debug_tools  # noqa: F401
    except ImportError:
        # _debug_tools.py is intentionally absent in released builds.
        pass


def _apply_toolsets_env() -> None:
    """Expose only the toolsets named in ``ADLOOP_TOOLSETS`` (comma-separated).

    Unset/empty = the full catalog. Core tools (health_check,
    confirm_and_apply) survive every selection. A smaller tools/list costs
    less context in MCP clients that load all tool schemas upfront. Besides
    the toolsets, the ads subsets (ads:read, ads:write, ads:plan) narrow
    Google Ads further; ads:write brings ads:read along, because a draft
    needs the reads first (IDs, bidding strategy).
    """
    raw = _os.getenv("ADLOOP_TOOLSETS", "").strip()
    if not raw:
        return
    requested = {part.strip().lower() for part in raw.split(",") if part.strip()}
    unknown = sorted(requested - set(TOOLSETS) - set(ADS_SUBSETS))
    if unknown:
        raise ValueError(
            f"ADLOOP_TOOLSETS names unknown toolset(s): {', '.join(unknown)}. "
            f"Valid toolsets: {', '.join([*TOOLSETS, *ADS_SUBSETS])}. "
            "Example: ADLOOP_TOOLSETS=ads,ga4 or ADLOOP_TOOLSETS=ads:read,ga4"
        )
    if "ads:write" in requested:
        requested.add("ads:read")
    global _ENABLED_TAGS
    _ENABLED_TAGS = requested | {"core"}
    mcp.enable(tags=_ENABLED_TAGS, only=True)


_apply_toolsets_env()


def _reddit_configured(config) -> bool:
    return bool(config.reddit.client_id or config.reddit.ad_account_id)


# Platforms whose tools a local server hides until they are set up, so a
# setup without them doesn't carry their tool schemas into every session:
# toolset -> (is it set up in this config?, how to set it up). Google is not
# listed: it can sign in through Application Default Credentials with
# nothing in the config, so "not set up" can't be told from the config alone.
_PLATFORM_SETUP: dict[str, tuple[Callable, str]] = {
    "reddit": (
        _reddit_configured,
        "Reddit Ads: run `adloop init` and complete the Reddit Ads step.",
    ),
    "linkedin_ads": (
        lambda config: bool(config.linkedin_ads.client_id),
        "LinkedIn Ads: add a `linkedin_ads` section with your LinkedIn app's client_id and "
        "client_secret to the config (see config.yaml.example), then run `adloop linkedin-login`.",
    ),
    "meta_ads": (
        _meta_ads_set_up,
        "Meta Ads: run `adloop meta-login` and paste an access token with the ads_read permission, "
        "then set meta_ads.ad_account_id in the config (see config.yaml.example).",
    ),
    "microsoft_ads": (
        lambda config: bool(config.microsoft_ads.developer_token or config.microsoft_ads.client_id),
        "Microsoft Advertising: add a `microsoft_ads` section with your developer token and "
        "Entra app's client_id to the config (see config.yaml.example), then run "
        "`adloop microsoft-login`.",
    ),
}


def hide_unconfigured_platforms(config) -> list[str]:
    """Hide the tools of every platform this config doesn't set up.

    Called by the local entry point (``adloop``), never on import: an
    embedding server decides per request which tools to show, and has no
    single config to judge by. An explicit ADLOOP_TOOLSETS selection is left
    alone, so naming a platform there still shows its tools (health_check
    then reports it as not configured). Returns the hidden toolsets.
    """
    if _ENABLED_TAGS is not None:
        return []
    hidden = sorted(
        toolset
        for toolset, (configured, _how) in _PLATFORM_SETUP.items()
        if not configured(config)
    )
    if hidden:
        _HIDDEN_TAGS.update(hidden)
        # A later visibility rule wins over the ADLOOP_TOOLSETS allowlist.
        mcp.disable(tags=set(hidden))
    return hidden
