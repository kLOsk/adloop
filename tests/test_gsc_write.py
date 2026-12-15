"""Tests for the Search Console write path (adloop.gsc.write).

The searchconsole client is replaced by an in-memory fake, so the drafts,
the dry run (preflight) and the apply run end to end through
confirm_and_apply without network access.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from adloop.config import AdLoopConfig, GscConfig, SafetyConfig
from adloop.safety import preview as preview_store
from adloop.safety.preview import InMemoryPlanStore

SITE = "https://example.com/"
SITEMAP = "https://example.com/sitemap.xml"


class _Req:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class _HttpError(Exception):
    def __init__(self, status: int, message: str = ""):
        super().__init__(message or f"HTTP {status}")
        self.resp = type("Resp", (), {"status": status})()


class FakeGSC:
    def __init__(self):
        self.sites_list = {SITE: "siteOwner"}
        self.sitemaps_by_path: dict[str, dict] = {}
        self.submit_error: Exception | None = None
        self.calls: list[tuple] = []

    def sites(self):
        fake = self

        class _Sites:
            def list(self):
                return _Req(lambda: {"siteEntry": [
                    {"siteUrl": u, "permissionLevel": p} for u, p in fake.sites_list.items()
                ]})

            def add(self, siteUrl):
                def run():
                    fake.calls.append(("sites.add", siteUrl))
                    fake.sites_list[siteUrl] = "siteUnverifiedUser"
                    return {}
                return _Req(run)

            def delete(self, siteUrl):
                def run():
                    fake.calls.append(("sites.delete", siteUrl))
                    fake.sites_list.pop(siteUrl, None)
                    return {}
                return _Req(run)

        return _Sites()

    def sitemaps(self):
        fake = self

        class _Sitemaps:
            def get(self, siteUrl, feedpath):
                def run():
                    if feedpath not in fake.sitemaps_by_path:
                        raise _HttpError(404)
                    return fake.sitemaps_by_path[feedpath]
                return _Req(run)

            def submit(self, siteUrl, feedpath):
                def run():
                    if fake.submit_error is not None:
                        raise fake.submit_error
                    fake.calls.append(("sitemaps.submit", siteUrl, feedpath))
                    fake.sitemaps_by_path[feedpath] = {
                        "path": feedpath, "isPending": True,
                        "lastSubmitted": "2026-12-10T00:00:00Z",
                    }
                    return {}
                return _Req(run)

            def delete(self, siteUrl, feedpath):
                def run():
                    fake.calls.append(("sitemaps.delete", siteUrl, feedpath))
                    fake.sitemaps_by_path.pop(feedpath, None)
                    return {}
                return _Req(run)

        return _Sitemaps()


@pytest.fixture(autouse=True)
def _fresh_plan_store():
    preview_store.set_plan_store(InMemoryPlanStore())
    yield
    preview_store.set_plan_store(InMemoryPlanStore())


@pytest.fixture
def fake():
    f = FakeGSC()
    with patch("adloop.gsc.client.get_gsc_write_client", return_value=f), \
         patch("adloop.ads.write._validate_urls", return_value=({}, {})):
        yield f


def _config(tmp_path, *, write=True, blocked=None, require_dry_run=False):
    return AdLoopConfig(
        gsc=GscConfig(site_url=SITE, write_enabled=write),
        safety=SafetyConfig(
            require_dry_run=require_dry_run,
            log_file=str(tmp_path / "audit.log"),
            blocked_operations=blocked or [],
        ),
    )


def _apply(config, plan_id, dry_run=False):
    from adloop.ads.write import confirm_and_apply

    return confirm_and_apply(config, plan_id=plan_id, dry_run=dry_run)


# ---------------------------------------------------------------------------
# Opt-in: config gate + OAuth scopes
# ---------------------------------------------------------------------------


class TestOptIn:
    def test_flag_defaults_off_and_parses(self, tmp_path):
        from adloop.config import load_config

        assert GscConfig().write_enabled is False
        path = tmp_path / "config.yaml"
        path.write_text("gsc:\n  site_url: https://example.com/\n  write_enabled: true\n")
        assert load_config(str(path)).gsc.write_enabled is True

    def test_drafts_refused_when_disabled(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        cfg = _config(tmp_path, write=False)
        with pytest.raises(RuntimeError, match="write_enabled"):
            draft_gsc_sitemap(cfg, sitemap_url=SITEMAP)
        assert fake.calls == []

    def test_write_scope_only_requested_when_enabled(self):
        from adloop.auth import _GSC_WRITE_SCOPES, _requested_scopes

        assert not set(_GSC_WRITE_SCOPES) & set(_requested_scopes(AdLoopConfig()))
        enabled = AdLoopConfig(gsc=GscConfig(write_enabled=True))
        assert set(_GSC_WRITE_SCOPES) <= set(_requested_scopes(enabled))

    def test_write_credentials_refused_when_disabled(self):
        from adloop import auth

        with pytest.raises(RuntimeError, match="write_enabled"):
            auth.get_gsc_write_credentials(AdLoopConfig())

    def test_provider_without_write_support_gets_capability_error(self):
        from adloop import auth

        class ReadOnlyProvider:
            def gsc_credentials(self, config):
                return object()

        with patch.object(auth, "_active_provider", ReadOnlyProvider()):
            with pytest.raises(RuntimeError, match="gsc_write_credentials"):
                auth.get_gsc_write_credentials(AdLoopConfig(gsc=GscConfig(write_enabled=True)))

    def test_apply_refused_when_flag_switched_off_after_draft(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        preview = draft_gsc_sitemap(_config(tmp_path), sitemap_url=SITEMAP)
        result = _apply(_config(tmp_path, write=False), preview["plan_id"])
        assert "write_enabled" in result["error"]
        assert fake.calls == []


# ---------------------------------------------------------------------------
# Sitemaps
# ---------------------------------------------------------------------------


class TestSubmitSitemap:
    def test_preview_then_apply(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        cfg = _config(tmp_path)
        preview = draft_gsc_sitemap(cfg, sitemap_url=SITEMAP)
        assert preview["status"] == "PENDING_CONFIRMATION"
        assert preview["platform"] == "gsc"
        assert preview["operation"] == "gsc_submit_sitemap"
        assert preview["changes"]["already_submitted"] is False
        assert preview["requires_double_confirm"] is False
        assert fake.calls == []

        result = _apply(cfg, preview["plan_id"])
        assert fake.calls == [("sitemaps.submit", SITE, SITEMAP)]
        assert result["status"] == "APPLIED", result
        assert "get_gsc_sitemap" in json.dumps(result)

    def test_resubmit_says_so(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        fake.sitemaps_by_path[SITEMAP] = {"path": SITEMAP, "lastSubmitted": "2026-11-01T00:00:00Z",
                                          "errors": "2"}
        preview = draft_gsc_sitemap(_config(tmp_path), sitemap_url=SITEMAP)
        assert preview["changes"]["already_submitted"] is True
        assert preview["changes"]["current"]["errors"] == 2
        assert any("already submitted" in w for w in preview["warnings"])

    def test_unreachable_sitemap_refused(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        with patch("adloop.ads.write._validate_urls", return_value=({SITEMAP: "HTTP 404"}, {})):
            result = draft_gsc_sitemap(_config(tmp_path), sitemap_url=SITEMAP)
        assert "not reachable" in result["error"]

    def test_sitemap_outside_property_refused(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        result = draft_gsc_sitemap(_config(tmp_path), sitemap_url="https://cdn.other.com/s.xml")
        assert "not part of the Search Console property" in result["error"]

    def test_restricted_user_refused(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        fake.sites_list[SITE] = "siteRestrictedUser"
        result = draft_gsc_sitemap(_config(tmp_path), sitemap_url=SITEMAP)
        assert "Owner or Full user" in result["error"]

    def test_blocked_operation(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        cfg = _config(tmp_path, blocked=["gsc_submit_sitemap"])
        assert "blocked" in draft_gsc_sitemap(cfg, sitemap_url=SITEMAP)["error"]

    def test_dry_run_rereads_and_writes_nothing(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        cfg = _config(tmp_path)
        preview = draft_gsc_sitemap(cfg, sitemap_url=SITEMAP)
        result = _apply(cfg, preview["plan_id"], dry_run=True)
        assert result["status"] == "DRY_RUN_SUCCESS"
        assert result["checks"]["permission"] == "siteOwner"
        assert "Google Search Console has no validate-only mode" in result["note"]
        assert fake.calls == []

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_sitemap_gone_since_the_preview_is_refused(self, tmp_path, fake, dry_run):
        from adloop.gsc.write import draft_gsc_sitemap

        cfg = _config(tmp_path)
        preview = draft_gsc_sitemap(cfg, sitemap_url=SITEMAP)
        with patch("adloop.ads.write._validate_urls", return_value=({SITEMAP: "HTTP 404"}, {})):
            result = _apply(cfg, preview["plan_id"], dry_run=dry_run)
        assert "not reachable" in json.dumps(result)
        assert "SUCCESS" not in result.get("status", "")
        assert fake.calls == []

    def test_inconclusive_check_is_shown_but_does_not_block(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        cfg = _config(tmp_path)
        preview = draft_gsc_sitemap(cfg, sitemap_url=SITEMAP)
        with patch("adloop.ads.write._validate_urls",
                   return_value=({SITEMAP: None}, {SITEMAP: "answered HTTP 429"})):
            result = _apply(cfg, preview["plan_id"], dry_run=True)
        assert result["status"] == "DRY_RUN_SUCCESS"
        assert "429" in result["checks"]["sitemap_reachable"]

    def test_server_mode_refusal_points_to_search_console(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        with patch("adloop.runtime.deployment_mode", return_value="server"), \
             pytest.raises(RuntimeError, match="not offered on this deployment"):
            draft_gsc_sitemap(_config(tmp_path, write=False), sitemap_url=SITEMAP)

    def test_dry_run_fails_when_permission_was_lost(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        cfg = _config(tmp_path)
        preview = draft_gsc_sitemap(cfg, sitemap_url=SITEMAP)
        fake.sites_list[SITE] = "siteRestrictedUser"
        result = _apply(cfg, preview["plan_id"], dry_run=True)
        assert result["status"] == "DRY_RUN_FAILED"
        assert "Google Search Console" in result["message"]


class TestDeleteSitemap:
    def _submitted(self, fake):
        fake.sitemaps_by_path[SITEMAP] = {"path": SITEMAP, "lastSubmitted": "2026-11-01T00:00:00Z"}

    def test_needs_double_confirm_and_pins_state(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        self._submitted(fake)
        preview = draft_gsc_sitemap(_config(tmp_path), sitemap_url=SITEMAP, action="delete")
        assert preview["operation"] == "gsc_delete_sitemap"
        assert preview["requires_double_confirm"] is True
        assert preview["changes"]["pinned_last_submitted"] == "2026-11-01T00:00:00Z"
        assert any("stay in Google's index" in w for w in preview["warnings"])

    def test_not_submitted_is_refused(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        result = draft_gsc_sitemap(_config(tmp_path), sitemap_url=SITEMAP, action="delete")
        assert "nothing to remove" in result["error"]

    def test_apply_removes(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        self._submitted(fake)
        cfg = _config(tmp_path)
        preview = draft_gsc_sitemap(cfg, sitemap_url=SITEMAP, action="delete")
        _apply(cfg, preview["plan_id"])
        assert fake.calls == [("sitemaps.delete", SITE, SITEMAP)]

    def test_apply_refuses_after_resubmit(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        self._submitted(fake)
        cfg = _config(tmp_path)
        preview = draft_gsc_sitemap(cfg, sitemap_url=SITEMAP, action="delete")
        fake.sitemaps_by_path[SITEMAP]["lastSubmitted"] = "2026-12-09T00:00:00Z"
        result = _apply(cfg, preview["plan_id"])
        assert "resubmitted since the preview" in result["error"]
        assert fake.calls == []

    def test_invalid_action(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        assert "action" in draft_gsc_sitemap(_config(tmp_path), sitemap_url=SITEMAP,
                                             action="ping")["error"]


# ---------------------------------------------------------------------------
# Error translation, audit log, server registration
# ---------------------------------------------------------------------------


class TestIntegration:
    def test_insufficient_scope_error_is_actionable(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        cfg = _config(tmp_path)
        preview = draft_gsc_sitemap(cfg, sitemap_url=SITEMAP)

        fake.submit_error = Exception(
            "<HttpError 403: Request had insufficient authentication scopes.>"
        )
        with patch("adloop.auth._get_credentials_path", return_value=tmp_path / "client.json"):
            result = _apply(cfg, preview["plan_id"])
        assert "token.json" in result["error"]
        assert "lack the Search Console read-write scope" in result["error"]

    def test_insufficient_scope_with_gcloud_credentials_names_the_command(self, tmp_path, fake):
        # Seen live: AdLoop running on Application Default Credentials made by
        # gcloud has no token.json to delete; the scopes are fixed at login.
        from adloop.gsc.write import draft_gsc_sitemap

        cfg = _config(tmp_path)
        preview = draft_gsc_sitemap(cfg, sitemap_url=SITEMAP)
        fake.submit_error = Exception(
            "<HttpError 403: Request had insufficient authentication scopes.>"
        )
        with patch("adloop.auth._get_credentials_path", return_value=None):
            result = _apply(cfg, preview["plan_id"])
        assert "token.json" not in result["error"]
        assert "gcloud auth application-default login --scopes=" in result["error"]
        scopes = result["error"].split("--scopes=")[1].split()[0].split(",")
        assert "https://www.googleapis.com/auth/webmasters" in scopes
        assert "https://www.googleapis.com/auth/cloud-platform" in scopes

    def test_permission_error_is_not_called_a_scope_problem(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        cfg = _config(tmp_path)
        preview = draft_gsc_sitemap(cfg, sitemap_url=SITEMAP)
        fake.submit_error = Exception(
            "<HttpError 403: User does not have sufficient permission for site.>"
        )
        result = _apply(cfg, preview["plan_id"])
        assert "lacks permission" in result["error"]
        assert "scope" not in result["error"]

    def test_applied_write_is_audit_logged(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        cfg = _config(tmp_path)
        preview = draft_gsc_sitemap(cfg, sitemap_url=SITEMAP)
        _apply(cfg, preview["plan_id"])
        entry = json.loads((tmp_path / "audit.log").read_text().strip().splitlines()[-1])
        assert entry["operation"] == "gsc_submit_sitemap"

    def test_require_dry_run_forces_a_dry_run(self, tmp_path, fake):
        from adloop.gsc.write import draft_gsc_sitemap

        cfg = _config(tmp_path, require_dry_run=True)
        preview = draft_gsc_sitemap(cfg, sitemap_url=SITEMAP)
        result = _apply(cfg, preview["plan_id"])
        assert result["status"] == "DRY_RUN_SUCCESS"
        assert fake.calls == []

    def test_tools_registered_under_gsc(self):
        import asyncio

        from adloop import server

        tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
        for name in ("inspect_gsc_url", "check_gsc_indexing", "list_gsc_sitemaps",
                     "get_gsc_sitemap", "compare_gsc_periods", "diagnose_gsc_traffic_drop",
                     "draft_gsc_sitemap"):
            assert server._TOOL_TAGS[name] == frozenset({"gsc"}), name
        assert tools["draft_gsc_sitemap"].annotations.destructive_hint
        assert tools["inspect_gsc_url"].annotations.read_only_hint
        # Property add/remove is account management and stays in Search Console.
        assert "draft_gsc_site" not in tools

    def test_approval_label(self):
        from adloop.safety.approval import _PLATFORM_LABELS

        assert _PLATFORM_LABELS["gsc"] == "Google Search Console"
