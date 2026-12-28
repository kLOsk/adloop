"""Tests for server error formatting and MCP instructions field."""

import pytest

from adloop.ads.gaql import _parse_gaql_error
from adloop.server import (
    _build_orchestration_instructions,
    _coerce_json_string_to_list,
    _structured_error,
)


def test_structured_error_steers_deleted_oauth_client_to_cloud_or_byo():
    """Users on <= v0.9 bundled credentials hit this the moment the retired
    shared OAuth project is deleted — the error must route them to AdLoop
    Cloud or their own project, not leave a raw Google error."""
    error = Exception(
        "('deleted_client: The OAuth client was deleted.', "
        "{'error': 'deleted_client', "
        "'error_description': 'The OAuth client was deleted.'})"
    )

    result = _structured_error("get_campaign_performance", error)

    assert result["auth_error"] == "OAUTH_CLIENT_DELETED_OR_INVALID"
    assert "getadloop.com" in result["hint"]
    assert "adloop init" in result["hint"]


def test_deleted_oauth_client_on_a_hosted_server_says_reconnect_not_buy():
    """A hosted user has no OAuth client of their own, and an ad for the
    product they are already using is noise (and directories forbid it)."""
    from adloop import runtime

    error = Exception("invalid_client: The OAuth client was not found.")
    runtime.set_deployment_mode("server")
    try:
        result = _structured_error("get_campaign_performance", error)
    finally:
        runtime.set_deployment_mode("local")

    assert result["auth_error"] == "OAUTH_CLIENT_DELETED_OR_INVALID"
    assert "Reconnect Google" in result["hint"]
    assert "getadloop.com" not in result["hint"]
    assert "adloop init" not in result["hint"]


def test_structured_error_detects_invalid_client_secret():
    error = Exception(
        "('invalid_client: Unauthorized', {'error': 'invalid_client', "
        "'error_description': 'Unauthorized'})"
    )

    result = _structured_error("run_ga4_report", error)

    assert result["auth_error"] == "OAUTH_CLIENT_DELETED_OR_INVALID"
    assert "credentials.json" in result["hint"]


def test_structured_error_detects_invalid_developer_token():
    error = Exception(
        "errors { error_code { authentication_error: DEVELOPER_TOKEN_INVALID } "
        'message: "The developer token is not valid." }'
    )

    result = _structured_error("list_accounts", error)

    assert result["error"] == "Google Ads authentication failed — the configured developer token is invalid."
    assert result["auth_error"] == "DEVELOPER_TOKEN_INVALID"
    # The fix is to drop the token, not to replace it.
    assert "remove `ads.developer_token`" in result["hint"]


def test_structured_error_points_test_level_projects_at_the_cloud_console():
    # v25+ names the project; older API versions keep the token wording.
    # Both mean the same thing since developer tokens were sunset.
    for error in (
        Exception(
            "errors { error_code { authorization_error: CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION } "
            'message: "The Google Cloud project is not approved for production accounts." }'
        ),
        Exception(
            "errors { error_code { authorization_error: DEVELOPER_TOKEN_NOT_APPROVED } "
            'message: "The developer token is only approved for use with test accounts." }'
        ),
    ):
        result = _structured_error("list_accounts", error)

        assert result["auth_error"] == "CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION"
        assert "access level (Test)" in result["error"]
        assert "console.cloud.google.com/google/ads-apis/overview" in result["hint"]
        assert "Explorer" in result["hint"]


def test_structured_error_detects_revoked_oauth_token():
    error = Exception("invalid_grant: Token has been expired or revoked.")

    result = _structured_error("health_check", error)

    assert result["error"] == "Authentication failed — OAuth token expired or revoked."
    assert result["auth_error"] == "INVALID_GRANT"
    assert "~/.adloop/token.json" in result["hint"]


def test_parse_gaql_error_detects_invalid_developer_token():
    error = Exception(
        "errors { error_code { authentication_error: DEVELOPER_TOKEN_INVALID } "
        'message: "The developer token is not valid." }'
    )

    result = _parse_gaql_error(error)

    assert result.startswith("DEVELOPER_TOKEN_INVALID:")
    assert "ads.developer_token" in result


def test_parse_gaql_error_points_test_level_access_at_the_cloud_console():
    for code in ("DEVELOPER_TOKEN_NOT_APPROVED", "CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION"):
        error = Exception(
            f"errors {{ error_code {{ authorization_error: {code} }} "
            'message: "Not approved for production accounts." }'
        )

        result = _parse_gaql_error(error)

        assert result.startswith(f"{code}:")
        assert "Google Ads API Overview" in result
        assert "production" in result


# ---------------------------------------------------------------------------
# MCP InitializeResult.instructions — orchestration hint
# ---------------------------------------------------------------------------


class TestOrchestrationInstructions:
    """The MCP `instructions` field is sent during the initialize handshake
    and (per spec) MAY be injected into the LLM's system prompt by clients
    that honor it. We send a compact must-knows summary, NOT the full ruleset.
    """

    def test_instructions_cover_safety_essentials(self):
        text = _build_orchestration_instructions()

        # Must mention the two-step write pattern.
        assert "PREVIEW" in text or "preview" in text
        assert "plan_id" in text
        assert "confirm_and_apply" in text

        # Must mention dry_run defaults.
        assert "dry_run" in text

    def test_instructions_put_the_explanation_before_the_card(self):
        # The card is drawn where the write tool is called, so the "what and
        # why" has to come first and the call last.
        text = _build_orchestration_instructions()
        assert "BEFORE the call" in text
        assert "last step of your turn" in text
        assert "one short line pointing to the card" in text

    def test_instructions_cover_pre_write_checks(self):
        text = _build_orchestration_instructions()
        # Most expensive mistake we want to prevent.
        assert "BROAD" in text and "Smart Bidding" in text
        # Second-most expensive: dead URLs.
        assert "final_url" in text or "URL" in text
        # Avoid throwing budget at broken tracking.
        assert "tracking" in text.lower() or "conversions" in text.lower()

    def test_instructions_cover_data_literacy(self):
        text = _build_orchestration_instructions()
        # GDPR consent gap is the #1 source of misdiagnosed "tracking issues".
        assert "GDPR" in text or "consent" in text.lower()
        # Geo targeting is mandatory; language is explained (Search takes none).
        assert "geo" in text.lower()
        assert "language" in text.lower()

    def test_instructions_point_at_no_outside_rules_files(self):
        # Connector directories reject references to external instruction
        # sources; the rules files stay documented in the README instead.
        text = _build_orchestration_instructions()
        for reference in (".mdc", "CLAUDE.md", "install-rules", "rules file"):
            assert reference not in text, reference

    def test_instructions_are_compact_not_full_rules(self):
        # Spec describes `instructions` as a "hint" — not a manual.
        # Hard cap so we don't accidentally regress to dumping 50KB through
        # the handshake.
        text = _build_orchestration_instructions()
        assert len(text) < 5_000, (
            f"instructions field is {len(text)} bytes — should be a compact "
            f"hint (<5KB)."
        )

    @pytest.mark.asyncio
    async def test_server_reports_its_own_version_not_the_frameworks(self):
        # What a connected app reads as serverInfo.version has to be the
        # release of AdLoop, the number the registry entry carries too.
        import fastmcp
        from fastmcp import Client

        import adloop
        from adloop.server import mcp

        async with Client(mcp) as client:
            info = client.server_info

        assert info.name == "AdLoop"
        assert info.version == adloop.__version__
        assert info.version != fastmcp.__version__

    def test_instructions_are_attached_to_mcp_server(self):
        # FastMCP forwards the constructor arg into the wire-protocol
        # InitializeResult.instructions. Sanity check it's actually wired.
        from adloop.server import mcp

        instructions = getattr(mcp, "instructions", None)
        assert instructions is not None
        assert isinstance(instructions, str)
        assert len(instructions) > 100, (
            "MCP instructions field should be the compact orchestration hint, "
            "not a placeholder"
        )


class TestListParamJsonStringCoercion:
    """Regression for issue #28 — some MCP clients (e.g. Cowork) serialize
    list-typed tool arguments as JSON-encoded strings rather than native
    arrays, causing Pydantic to reject the call with ``Input should be a
    valid list``. ``_coerce_json_string_to_list`` runs as a ``BeforeValidator``
    on every tool param annotated with ``_StrList``/``_StrListOpt``/
    ``_DictList``/``_DictListOpt`` and decodes the JSON before the standard
    list validator runs.
    """

    def test_passes_through_native_list(self):
        assert _coerce_json_string_to_list(["a", "b"]) == ["a", "b"]

    def test_passes_through_none(self):
        assert _coerce_json_string_to_list(None) is None

    def test_decodes_json_encoded_str_list_of_strings(self):
        assert _coerce_json_string_to_list('["pagePath"]') == ["pagePath"]

    def test_decodes_json_encoded_str_list_with_multiple_metrics(self):
        encoded = '["sessions", "totalUsers", "screenPageViews", "bounceRate"]'
        assert _coerce_json_string_to_list(encoded) == [
            "sessions",
            "totalUsers",
            "screenPageViews",
            "bounceRate",
        ]

    def test_decodes_json_encoded_str_list_of_dicts(self):
        encoded = '[{"text": "shoes", "match_type": "EXACT"}]'
        assert _coerce_json_string_to_list(encoded) == [
            {"text": "shoes", "match_type": "EXACT"}
        ]

    def test_non_list_json_string_passes_through_unchanged(self):
        # ``'42'`` and ``'"pagePath"'`` decode to non-list values. We must
        # NOT pretend they're lists — let Pydantic's normal list validator
        # raise the standard error so the client sees a useful schema
        # violation rather than a silently-mangled payload.
        assert _coerce_json_string_to_list("42") == "42"
        assert _coerce_json_string_to_list('"pagePath"') == '"pagePath"'

    def test_invalid_json_string_passes_through_unchanged(self):
        # Bare strings like ``pagePath`` aren't valid JSON. Pass them through
        # so Pydantic emits the standard ``Input should be a valid list``
        # error (which is the correct response — that input is genuinely
        # not a list, JSON-encoded or otherwise).
        assert _coerce_json_string_to_list("pagePath") == "pagePath"

    def test_empty_string_passes_through_unchanged(self):
        assert _coerce_json_string_to_list("") == ""


class TestListParamJsonStringCoercionEndToEnd:
    """End-to-end: the BeforeValidator must fire through Pydantic when the
    annotated types are used in a model. If this ever breaks (e.g. because
    we accidentally drop the ``Annotated`` wrapper), the unit-level tests
    above would still pass but the real-world fix would be silently gone.
    """

    def _model_with_str_list(self):
        from pydantic import BaseModel

        from adloop.server import _StrList, _StrListOpt

        class _M(BaseModel):
            required: _StrList
            optional: _StrListOpt = None

        return _M

    def test_pydantic_accepts_json_encoded_string_for_required_list(self):
        model_cls = self._model_with_str_list()
        m = model_cls(required='["pagePath"]')
        assert m.required == ["pagePath"]

    def test_pydantic_accepts_json_encoded_string_for_optional_list(self):
        model_cls = self._model_with_str_list()
        m = model_cls(required=["a"], optional='["b", "c"]')
        assert m.optional == ["b", "c"]

    def test_pydantic_still_rejects_non_list_strings(self):
        model_cls = self._model_with_str_list()
        with pytest.raises(Exception, match="valid list"):
            model_cls(required="pagePath")  # bare string, not JSON

    def test_pydantic_still_accepts_native_arrays(self):
        model_cls = self._model_with_str_list()
        m = model_cls(required=["a", "b"])
        assert m.required == ["a", "b"]


class TestNoStaleModuleConfig:
    """The multi-tenant runtime refactor removed the module-level ``_config``
    global from server.py — every tool must resolve config per-call via
    ``current_config()``. A contribution written against the old architecture
    merges textually clean and then NameErrors at call time (swallowed into an
    error dict by ``_safe``), which is exactly how add_negative_locations
    shipped broken. Guard the whole class of bug statically, plus one
    behavioral call-through of the affected tool.
    """

    def test_server_module_has_no_stale_config_references(self):
        import inspect
        import re

        import adloop.server as server_module

        source = inspect.getsource(server_module)
        stale = [
            f"line {source[: m.start()].count(chr(10)) + 1}"
            for m in re.finditer(r"(?<![A-Za-z0-9_])_config\b", source)
        ]
        assert not stale, (
            "server.py references the removed module-level _config global at "
            f"{', '.join(stale)}; use current_config() instead"
        )

    @pytest.mark.asyncio
    async def test_add_negative_locations_tool_resolves_runtime_config(self):
        from adloop import runtime
        from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
        from adloop.safety import preview as preview_store
        from adloop.safety.preview import InMemoryPlanStore
        from adloop.server import mcp

        preview_store.set_plan_store(InMemoryPlanStore())
        runtime.set_default_config(
            AdLoopConfig(
                ads=AdsConfig(customer_id="123-456-7890"),
                safety=SafetyConfig(require_dry_run=True),
            )
        )
        try:
            tool = await mcp.get_tool("add_negative_locations")
            result = tool.fn(campaign_id="1001", geo_target_ids=["2840"])
            assert "error" not in result, result.get("error")
            assert result["operation"] == "add_negative_locations"
            assert result["plan_id"]
        finally:
            runtime.set_default_config(None)
            preview_store.set_plan_store(InMemoryPlanStore())

    @pytest.mark.asyncio
    async def test_update_responsive_search_ad_tool_resolves_runtime_config(self):
        from adloop import runtime
        from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
        from adloop.safety import preview as preview_store
        from adloop.safety.preview import InMemoryPlanStore
        from adloop.server import mcp

        preview_store.set_plan_store(InMemoryPlanStore())
        runtime.set_default_config(
            AdLoopConfig(
                ads=AdsConfig(customer_id="123-456-7890"),
                safety=SafetyConfig(require_dry_run=True),
            )
        )
        try:
            tool = await mcp.get_tool("update_responsive_search_ad")
            # A path-only edit avoids URL reachability checks and the
            # learning-reset warning — keeps the call-through hermetic.
            result = tool.fn(ad_id="999", path1="Pricing")
            assert "error" not in result, result.get("error")
            assert result["operation"] == "update_responsive_search_ad"
            assert result["plan_id"]
            # headlines/descriptions accept both plain strings and pinned dicts
            # via the _StrOrDictListOpt coercion alias.
            result2 = tool.fn(
                ad_id="1000",
                headlines=[
                    "Fast Free Shipping",
                    {"text": "Shop the Sale", "pinned_field": "HEADLINE_1"},
                    "Save 20% Now",
                ],
            )
            assert "error" not in result2, result2.get("error")
            assert result2.get("warnings"), "text replace must warn"
        finally:
            runtime.set_default_config(None)
            preview_store.set_plan_store(InMemoryPlanStore())


class TestToolsets:
    """ADLOOP_TOOLSETS taxonomy + filtering (shared contract with AdLoop Cloud)."""

    def test_toolset_slugs_match_the_cross_repo_contract(self):
        from adloop.server import TOOLSETS

        assert list(TOOLSETS) == [
            "ads", "ga4", "tracking", "gtm", "gsc", "web", "merchant", "reddit",
            "microsoft_ads", "linkedin_ads", "meta_ads",
        ]

    @pytest.mark.asyncio
    async def test_every_tool_carries_exactly_one_toolset_tag(self):
        """New tools MUST be tagged — untagged tools would silently vanish
        for every ADLOOP_TOOLSETS user and every restricted cloud key."""
        from adloop.server import TOOLSETS, mcp

        known = set(TOOLSETS) | {"core"}
        for tool in await mcp.list_tools():
            hits = (tool.tags or set()) & known
            assert len(hits) == 1, f"{tool.name}: toolset tags {hits or 'MISSING'}"

    @pytest.mark.asyncio
    async def test_every_ads_tool_carries_exactly_one_matching_ads_subset(self):
        """ads:read / ads:write / ads:plan must cover every Ads tool, or a new
        tool would fall out of all three (issue #56)."""
        from adloop.server import ADS_SUBSETS, mcp

        for tool in await mcp.list_tools():
            tags = tool.tags or set()
            subsets = tags & set(ADS_SUBSETS)
            if "ads" in tags:
                assert len(subsets) == 1, f"{tool.name}: ads subsets {subsets or 'MISSING'}"
                writes = not (tool.annotations and tool.annotations.readOnlyHint)
                assert ("ads:write" in subsets) == writes, f"{tool.name}: {subsets} vs readOnly"
            else:
                # Only tracking tools borrow an Ads subset: the Ads/Analytics
                # cross-checks ads:read, the conversion setup (which changes
                # Google Ads) ads:write.
                assert len(subsets) <= 1, f"{tool.name}: {subsets}"
                if subsets:
                    assert "tracking" in tags, tool.name
                    writes = not (tool.annotations and tool.annotations.readOnlyHint)
                    assert subsets == ({"ads:write"} if writes else {"ads:read"}), f"{tool.name}: {subsets}"

    @pytest.mark.asyncio
    async def test_ads_read_selection_has_reports_and_cross_checks_but_no_writes(self, monkeypatch):
        from adloop import server

        monkeypatch.setenv("ADLOOP_TOOLSETS", "ads:read")
        saved = list(server.mcp._transforms)
        server._apply_toolsets_env()
        try:
            tools = {t.name: t for t in await server.mcp.list_tools()}
            assert {"get_campaign_performance", "run_gaql", "attribution_check", "health_check", "confirm_and_apply"} <= set(tools)
            assert "draft_campaign" not in tools
            assert "discover_keywords" not in tools
            assert "run_ga4_report" not in tools
            writes = {n for n, t in tools.items() if not t.annotations.readOnlyHint}
            # Core tools: they act on a draft, and this selection has none to make.
            assert writes == {"confirm_and_apply", "discard_change"}
        finally:
            server.mcp._transforms[:] = saved

    @pytest.mark.asyncio
    async def test_cards_survive_a_toolset_selection(self, monkeypatch):
        from adloop import server
        from adloop.safety.approval import CARD_URI
        from adloop.uploads import UPLOAD_CARD_URI
        from adloop.views import VIEW_URI

        monkeypatch.setenv("ADLOOP_TOOLSETS", "ads,ga4")
        saved = list(server.mcp._transforms)
        server._apply_toolsets_env()
        try:
            uris = {str(r.uri) for r in await server.mcp.list_resources()}
            # Write tools point at the approval card; without it the app shows
            # "Couldn't load this widget".
            assert {CARD_URI, UPLOAD_CARD_URI, VIEW_URI} <= uris
        finally:
            server.mcp._transforms[:] = saved

    @pytest.mark.asyncio
    async def test_ads_write_brings_the_reads_along(self, monkeypatch):
        from adloop import server

        monkeypatch.setenv("ADLOOP_TOOLSETS", "ads:write")
        saved = list(server.mcp._transforms)
        server._apply_toolsets_env()
        try:
            names = {t.name for t in await server.mcp.list_tools()}
            assert {"draft_campaign", "pause_entity", "get_campaign_performance"} <= names
            assert "discover_keywords" not in names
        finally:
            server.mcp._transforms[:] = saved

    @pytest.mark.asyncio
    async def test_ads_plan_is_just_the_planning_tools_plus_core(self, monkeypatch):
        from adloop import server

        monkeypatch.setenv("ADLOOP_TOOLSETS", "ads:plan")
        saved = list(server.mcp._transforms)
        server._apply_toolsets_env()
        try:
            names = {t.name for t in await server.mcp.list_tools()}
            assert {"discover_keywords", "estimate_budget"} <= names
            assert "get_campaign_performance" not in names
            assert names <= {"discover_keywords", "estimate_budget"} | {
                t for t, tags in server._TOOL_TAGS.items() if "core" in tags
            }
        finally:
            server.mcp._transforms[:] = saved

    @pytest.mark.asyncio
    async def test_every_tool_keeps_the_title_its_decorator_set(self):
        """A stray @mcp.tool above another one registers the tool twice.

        FastMCP keys by name, so the second registration wins and the tool
        silently loses the title the real decorator set — the only visible sign
        of the doubled decorator, since a name-based duplicate check cannot see
        it.
        """
        from adloop.server import mcp

        untitled = sorted(t.name for t in await mcp.list_tools() if not t.title)
        assert untitled == [], untitled

    @pytest.mark.asyncio
    async def test_selection_exposes_chosen_sets_plus_core(self, monkeypatch):
        from adloop import server

        monkeypatch.setenv("ADLOOP_TOOLSETS", "ga4")
        saved = list(server.mcp._transforms)
        server._apply_toolsets_env()
        try:
            names = {t.name for t in await server.mcp.list_tools()}
            assert "run_ga4_report" in names
            assert "draft_key_event" in names
            # Core survives every selection.
            assert "health_check" in names
            assert "confirm_and_apply" in names
            # Everything else is gone.
            assert "get_campaign_performance" not in names
            assert "list_gtm_accounts" not in names
        finally:
            server.mcp._transforms[:] = saved

    def test_unknown_slug_fails_loudly_with_the_valid_list(self, monkeypatch):
        from adloop import server

        monkeypatch.setenv("ADLOOP_TOOLSETS", "ads,anlytics")
        with pytest.raises(ValueError, match="anlytics") as exc:
            server._apply_toolsets_env()
        assert "ads, ga4, tracking" in str(exc.value)

    def test_unset_env_leaves_the_full_catalog(self, monkeypatch):
        from adloop import server

        monkeypatch.delenv("ADLOOP_TOOLSETS", raising=False)
        before = list(server.mcp._transforms)
        server._apply_toolsets_env()
        assert server.mcp._transforms == before


@pytest.fixture(autouse=True)
def restore_visibility():
    """Undo whatever a test does to the shared server's tool visibility:
    the visibility rules, the ADLOOP_TOOLSETS selection and hidden platforms."""
    from adloop import server

    saved = list(server.mcp._transforms)
    saved_enabled = server._ENABLED_TAGS
    saved_hidden = set(server._HIDDEN_TAGS)
    yield server
    server.mcp._transforms[:] = saved
    server._ENABLED_TAGS = saved_enabled
    server._HIDDEN_TAGS.clear()
    server._HIDDEN_TAGS.update(saved_hidden)


class TestUnconfiguredPlatforms:
    """A local server hides the tools of a platform that isn't set up."""

    @pytest.mark.asyncio
    async def test_importing_the_server_hides_nothing(self):
        # Embedders (a hosted runtime) import the module and decide
        # visibility per request; the startup step is the entry point's.
        from adloop import server

        assert server._HIDDEN_TAGS == set()
        names = {t.name for t in await server.mcp.list_tools()}
        assert "get_reddit_campaigns" in names

    @pytest.mark.asyncio
    async def test_reddit_without_an_app_is_hidden(self, restore_visibility):
        server = restore_visibility
        from adloop.config import AdLoopConfig

        assert server.hide_unconfigured_platforms(AdLoopConfig()) == [
            "linkedin_ads", "meta_ads", "microsoft_ads", "reddit"]

        names = {t.name for t in await server.mcp.list_tools()}
        assert not {n for n in names if "reddit" in n}
        assert {"get_campaign_performance", "run_ga4_report", "health_check", "confirm_and_apply"} <= names
        assert "get_reddit_campaigns" not in server._offered_tool_names()

    @pytest.mark.asyncio
    async def test_reddit_with_an_app_stays(self, restore_visibility):
        server = restore_visibility
        from adloop.config import AdLoopConfig, RedditConfig

        config = AdLoopConfig(reddit=RedditConfig(client_id="app"))
        assert server.hide_unconfigured_platforms(config) == ["linkedin_ads", "meta_ads", "microsoft_ads"]
        names = {t.name for t in await server.mcp.list_tools()}
        assert "get_reddit_campaigns" in names
        assert "get_microsoft_campaigns" not in names

    @pytest.mark.asyncio
    async def test_microsoft_with_a_developer_token_stays(self, restore_visibility):
        server = restore_visibility
        from adloop.config import AdLoopConfig, MicrosoftAdsConfig

        config = AdLoopConfig(microsoft_ads=MicrosoftAdsConfig(developer_token="dev"))
        assert server.hide_unconfigured_platforms(config) == ["linkedin_ads", "meta_ads", "reddit"]
        names = {t.name for t in await server.mcp.list_tools()}
        assert "get_microsoft_campaigns" in names

    @pytest.mark.asyncio
    async def test_naming_a_platform_in_adloop_toolsets_shows_it_anyway(self, monkeypatch, restore_visibility):
        server = restore_visibility
        from adloop.config import AdLoopConfig

        monkeypatch.setenv("ADLOOP_TOOLSETS", "reddit")
        server._apply_toolsets_env()
        assert server.hide_unconfigured_platforms(AdLoopConfig()) == []
        names = {t.name for t in await server.mcp.list_tools()}
        assert "get_reddit_campaigns" in names
        assert "get_campaign_performance" not in names

    def test_every_hidden_platform_is_a_toolset_with_setup_steps(self):
        from adloop import server

        for toolset, (configured, how) in server._PLATFORM_SETUP.items():
            assert toolset in server.TOOLSETS
            assert callable(configured) and how.strip()

    @pytest.mark.asyncio
    async def test_the_local_entry_point_hides_them(self, monkeypatch, tmp_path, restore_visibility):
        server = restore_visibility
        import adloop
        from adloop import diagnostics, runtime
        from adloop.config import AdLoopConfig

        ran = []
        monkeypatch.setattr(adloop.sys, "argv", ["adloop"])
        monkeypatch.setattr(diagnostics, "install", lambda: None)
        monkeypatch.setattr(adloop, "install_runtime_patches", lambda: None)
        monkeypatch.setattr(server.mcp, "run", lambda *a, **k: ran.append(True))
        runtime.set_default_config(AdLoopConfig())
        try:
            adloop.main()
        finally:
            runtime.set_default_config(None)

        assert ran == [True]
        assert server._HIDDEN_TAGS == {"linkedin_ads", "meta_ads", "microsoft_ads", "reddit"}
        names = {t.name for t in await server.mcp.list_tools()}
        assert "get_reddit_campaigns" not in names
        assert "get_microsoft_campaigns" not in names
        assert "get_linkedin_campaigns" not in names
        assert "get_meta_campaigns" not in names

    @pytest.mark.asyncio
    async def test_linkedin_with_an_app_stays(self, restore_visibility):
        server = restore_visibility
        from adloop.config import AdLoopConfig, LinkedInAdsConfig

        config = AdLoopConfig(linkedin_ads=LinkedInAdsConfig(client_id="app"))
        assert server.hide_unconfigured_platforms(config) == ["meta_ads", "microsoft_ads", "reddit"]
        names = {t.name for t in await server.mcp.list_tools()}
        assert "get_linkedin_performance" in names

    @pytest.mark.asyncio
    async def test_meta_with_an_account_stays(self, restore_visibility):
        server = restore_visibility
        from adloop.config import AdLoopConfig, MetaAdsConfig

        config = AdLoopConfig(meta_ads=MetaAdsConfig(ad_account_id="100"))
        assert server.hide_unconfigured_platforms(config) == ["linkedin_ads", "microsoft_ads", "reddit"]
        names = {t.name for t in await server.mcp.list_tools()}
        assert "get_meta_performance" in names


class TestDirectoryReadiness:
    """What the Claude and ChatGPT connector directories check on every tool."""

    @pytest.mark.asyncio
    async def test_every_tool_is_titled_and_fully_annotated(self):
        from adloop.server import mcp

        for tool in await mcp.list_tools():
            ann = tool.annotations
            assert tool.title, tool.name
            assert ann is not None, tool.name
            # Claude's connector portal reads the title from the annotations.
            assert ann.title == tool.title, tool.name
            assert ann.read_only_hint is not None, tool.name
            assert ann.destructive_hint is not None, tool.name
            assert ann.open_world_hint is True, tool.name
            assert len(tool.name) <= 64, tool.name

    @pytest.mark.asyncio
    async def test_free_form_query_tools_link_the_api_they_query(self):
        from adloop.server import mcp

        tools = {t.name: t for t in await mcp.list_tools()}
        for name, docs in {
            "run_gaql": "https://developers.google.com/google-ads/api/docs/query/overview",
            "run_ga4_report": "https://developers.google.com/analytics/devguides/reporting/data/v1/api-schema",
            "run_gsc_report": "https://developers.google.com/webmaster-tools/v1/searchanalytics/query",
            "run_reddit_report": "https://ads-api.reddit.com/docs/v3/",
            "get_change_history": "https://developers.google.com/google-ads/api/docs/change-event",
        }.items():
            assert docs in tools[name].description, name

    @pytest.mark.asyncio
    async def test_every_description_links_the_api_it_calls(self):
        """Directory reviews ask each tool to reference its target API."""
        from adloop.server import mcp

        for tool in await mcp.list_tools():
            assert "https://" in (tool.description or ""), tool.name

    @pytest.mark.asyncio
    async def test_docstring_args_stay_in_the_schema_not_the_description(self):
        from adloop.server import mcp

        tools = {t.name: t for t in await mcp.list_tools()}
        tool = tools["draft_ai_max_settings"]
        assert "Args:" not in tool.description
        assert "description" in tool.parameters["properties"]["campaign_id"]

    @pytest.mark.asyncio
    async def test_every_parameter_has_a_schema_description(self):
        """Directory quality scores rate tools with undocumented parameters
        low; FastMCP fills these from each docstring's Args: section."""
        from adloop.server import mcp

        undocumented = []
        for tool in await mcp.list_tools():
            assert "Args:" not in (tool.description or ""), tool.name
            for name, prop in (tool.parameters.get("properties") or {}).items():
                text = (prop.get("description") or "").strip()
                if not text or "Args:" in text:
                    undocumented.append(f"{tool.name}.{name}")
        assert not undocumented, "\n".join(undocumented)

    # Phrasings that instruct the model instead of documenting the tool.
    # Directory policy: descriptions carry no instructions about model
    # behavior, other tools, or external instruction sources.
    _DIRECTIVE_PATTERNS = (
        r"\byou must\b",
        r"\byou need\b",
        r"\bcall (this tool|it|[a-z_]+) (again|first)\b",
        # A sentence opening with "Call <tool>" (not "gtag call in ...").
        r"(\A|[.:;!]\s+|\n\s*\n)\s*call [a-z_]+",
        r"\bcall [a-z_]+ (to|with|for)\b",
        r"\brun this first\b",
        r"\brun (it|this) before\b",
        r"\bdo not stop\b",
        r"\bstop retrying\b",
        r"\balways call\b",
        r"\bshow (it|the preview) to the user\b",
        r"\bsurface (it|those|them)\b",
        r"\buse this (tool )?(for|when|before|after|to|as)\b",
        r"\buse (to|after|on)\b",
        r"\bask the user\b",
        r"\bnever point\b",
        r"\bprefer [a-z_]+ unless\b",
        r"\bfollow up with\b",
        r"cursor rules",
        r"\.mdc\b",
        r"claude\.md",
        r"install-rules",
    )

    @staticmethod
    def _described_texts(tool):
        """The tool description plus every parameter description it exposes."""
        yield "description", tool.description or ""
        for name, prop in (tool.parameters.get("properties") or {}).items():
            yield f"param {name}", prop.get("description") or ""

    @pytest.mark.asyncio
    async def test_descriptions_point_at_no_outside_instructions(self):
        from adloop.server import mcp

        for tool in await mcp.list_tools():
            text = (tool.description or "").lower()
            assert "cursor rules" not in text, tool.name
            assert "always call" not in text, tool.name

    @pytest.mark.asyncio
    async def test_descriptions_neither_judge_nor_compare(self):
        """Directory reviews reject descriptions that disparage a platform or
        compare AdLoop with alternatives."""
        import re

        from adloop.server import mcp

        judging = re.compile(
            r"self-serving|\b(better|worse) than\b|\bunlike (other|google|reddit)\b"
            r"|\binstead of (the )?(google|reddit) ui\b",
            re.IGNORECASE,
        )
        for tool in await mcp.list_tools():
            assert not judging.search(tool.description or ""), tool.name

    @pytest.mark.asyncio
    async def test_tool_names_say_what_they_return(self):
        """get_asset_performance returned PMax asset details, not performance."""
        from adloop.server import mcp

        names = {tool.name for tool in await mcp.list_tools()}
        assert "get_pmax_assets" in names
        assert "get_asset_performance" not in names

    @pytest.mark.asyncio
    async def test_descriptions_document_instead_of_instruct(self):
        import re

        from adloop.server import mcp

        offenders = []
        for tool in await mcp.list_tools():
            for where, text in self._described_texts(tool):
                for pattern in self._DIRECTIVE_PATTERNS:
                    match = re.search(pattern, text, re.IGNORECASE)
                    if match:
                        offenders.append(f"{tool.name} ({where}): {match.group(0)!r}")
        assert not offenders, "\n".join(offenders)

    def test_directive_patterns_catch_the_phrasings_they_target(self):
        import re

        for phrase in (
            "You MUST explicitly pass dry_run=false",
            "call this tool again with a much higher limit",
            "Call confirm_and_apply with the returned plan_id to execute.",
            "Run this first if other tools are failing.",
            "do not stop at the truncated list",
            "Pass the remediation on to the user and stop retrying",
            "Always call health_check",
            "Run the dry run, show it to the user, then apply.",
            "surface those verbatim",
            "Use this for advanced queries not covered by the other tools.",
            "never point ads at unverified pages",
            "the full ruleset lives in `.cursor/rules/adloop.mdc`",
            "or `~/.claude/CLAUDE.md`",
        ):
            assert any(
                re.search(p, phrase, re.IGNORECASE)
                for p in self._DIRECTIVE_PATTERNS
            ), phrase

    def test_server_instructions_reference_no_outside_rules_files(self):
        from adloop.server import mcp

        for reference in (".mdc", "CLAUDE.md", "install-rules"):
            assert reference not in mcp.instructions, reference


class TestGa4Tools:
    """The GA4 report options and key-event / metadata tools are registered
    with the annotations their behavior needs."""

    @pytest.mark.asyncio
    async def test_new_ga4_tools_are_tagged_and_annotated(self):
        from adloop.server import mcp

        tools = {t.name: t for t in await mcp.list_tools()}
        expectations = {
            "list_key_events": (True, False),
            "list_ga4_dimensions_and_metrics": (True, False),
            "draft_delete_key_event": (False, True),
        }
        for name, (read_only, destructive) in expectations.items():
            tool = tools[name]
            assert tool.tags == {"ga4"}, name
            assert tool.annotations.read_only_hint is read_only, name
            assert tool.annotations.destructive_hint is destructive, name

    @pytest.mark.asyncio
    async def test_run_ga4_report_exposes_the_optional_report_parameters(self):
        from adloop.server import mcp

        tools = {t.name: t for t in await mcp.list_tools()}
        schema = tools["run_ga4_report"].parameters
        for param in ("dimension_filter", "metric_filter", "order_by", "offset",
                      "compare_start", "compare_end"):
            assert param in schema["properties"], param
            assert param not in schema.get("required", []), param

    @pytest.mark.asyncio
    async def test_run_ga4_report_tool_forwards_the_new_parameters(self, monkeypatch):
        from adloop import runtime, server
        from adloop.config import AdLoopConfig, GA4Config

        captured = {}

        def fake_impl(_config, **kwargs):
            captured.update(kwargs)
            return {"rows": []}

        monkeypatch.setattr("adloop.ga4.reports.run_ga4_report", fake_impl)
        runtime.set_default_config(AdLoopConfig(ga4=GA4Config(property_id="properties/1")))
        try:
            await server.mcp.call_tool("run_ga4_report", {
                "metrics": ["sessions"],
                # JSON-string lists, as some clients send them.
                "dimension_filter": '[{"field": "country", "value": "Germany"}]',
                "order_by": [{"field": "sessions", "desc": True}],
                "offset": 100,
                "compare_start": "2026-08-01",
                "compare_end": "2026-08-31",
            })
        finally:
            runtime.set_default_config(None)

        assert captured["property_id"] == "properties/1"
        assert captured["dimension_filter"] == [{"field": "country", "value": "Germany"}]
        assert captured["order_by"] == [{"field": "sessions", "desc": True}]
        assert captured["offset"] == 100
        assert (captured["compare_start"], captured["compare_end"]) == ("2026-08-01", "2026-08-31")


class TestNonFiniteNumbers:
    """JSON has no NaN or Infinity. FastMCP 4.2 fails a call whose result
    holds one, where 4.1 sent null; one such cell from an upstream API must
    not cost the user the whole answer."""

    def test_nan_and_infinity_become_none_at_any_depth(self):
        from adloop.server import _finite

        result = {
            "totals": {"ctr": float("nan"), "cost": 12.5, "roas": float("inf")},
            "rows": [{"cpa": float("-inf"), "clicks": 3}, {"cpa": 4.0}],
            "pair": (1.0, float("nan")),
            "note": "nan",
        }

        assert _finite(result) == {
            "totals": {"ctr": None, "cost": 12.5, "roas": None},
            "rows": [{"cpa": None, "clicks": 3}, {"cpa": 4.0}],
            "pair": (1.0, None),
            "note": "nan",
        }

    def test_a_result_without_them_is_returned_as_it_is(self):
        from adloop.server import _finite

        result = {"rows": [{"cost": 1.5, "name": "a"}], "total": 3, "ok": True, "none": None}

        assert _finite(result) is result
        assert _finite(result)["rows"] is result["rows"]

    def test_a_tool_returns_the_cleaned_result(self):
        from adloop.server import _safe

        @_safe
        def report():
            return {"ctr": float("nan"), "clicks": 2}

        assert report() == {"ctr": None, "clicks": 2}

    @pytest.mark.asyncio
    async def test_a_tool_call_with_such_a_value_answers_instead_of_failing(self, monkeypatch):
        import adloop.ads.read as read
        from adloop.server import mcp

        monkeypatch.setattr(
            read,
            "get_campaign_performance",
            lambda *a, **k: {"campaigns": [{"metrics.ctr": float("nan")}], "total_campaigns": 1},
        )

        result = await mcp.call_tool("get_campaign_performance", {})

        assert result.structured_content["campaigns"] == [{"metrics.ctr": None}]


class TestIrreversibleUploadsAreMarkedDestructive:
    """An offline conversion upload cannot be taken back once applied, so the
    tools that draft one carry destructiveHint, like remove_entity. Directory
    scanners read the description and refuse a tool that says "cannot be
    undone" under destructiveHint false."""

    @pytest.mark.asyncio
    async def test_upload_drafts_are_destructive(self):
        from adloop.server import mcp

        tools = {t.name: t for t in await mcp.list_tools()}

        for name in ("draft_upload_call_conversions", "draft_upload_enhanced_conversions_for_leads"):
            assert tools[name].annotations.destructive_hint is True, name
            assert tools[name].annotations.read_only_hint is False, name
