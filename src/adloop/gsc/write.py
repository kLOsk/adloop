"""Search Console write tools: submit or remove a sitemap.

Same safety model as every other AdLoop write:

    1. ``draft_*`` validates, reads the current state, stores a ChangePlan and
       returns a PREVIEW — nothing is sent to Search Console.
    2. ``confirm_and_apply(plan_id, dry_run=true)`` runs :func:`preflight`.
       Search Console has no validate-only mode, so the dry run re-reads the
       property and the sitemap and re-checks every gate, for a submit also
       that the file is still reachable.
    3. ``confirm_and_apply(plan_id, dry_run=false)`` runs :func:`apply_plan`,
       which re-checks the state it pinned at draft time before writing.

``gsc.write_enabled`` gates all of it: the read-write ``webmasters`` scope is
only requested when it is on (see ``adloop.auth._requested_scopes``), so
people who only read reports never grant AdLoop write access to Search
Console.

What these writes do and do not do:

* Submitting a sitemap asks Google to read it. It does not guarantee crawling
  or indexing. Resubmitting an existing one is allowed and asks for a re-read.
* Removing a sitemap removes it from Search Console's list. Pages stay in the
  index, and Google can still find the file through robots.txt.

Adding and removing properties is deliberately left out: it is account
management, done once in a while in Search Console itself.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig
    from adloop.safety.preview import ChangePlan

PLATFORM = "gsc"

OPERATIONS = frozenset({
    "gsc_submit_sitemap",
    "gsc_delete_sitemap",
})

# Permission levels that may submit and remove sitemaps (Owner, Full user).
_SITEMAP_WRITERS = frozenset({"siteOwner", "siteFullUser"})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _require_writes(config: AdLoopConfig) -> None:
    if config.gsc.write_enabled:
        return
    from adloop.runtime import deployment_mode

    if deployment_mode() == "server":
        raise RuntimeError(
            "Search Console writes are not offered on this deployment. Submit "
            "or remove sitemaps in Search Console itself (Indexing → Sitemaps)."
        )
    raise RuntimeError(
        "Search Console writes are disabled. Set 'write_enabled: true' under "
        "'gsc:' in the AdLoop config and restart the MCP server; the next call "
        "asks you to re-consent with the Search Console read-write scope."
    )


def _blocked(operation: str, config: AdLoopConfig) -> dict | None:
    from adloop.safety.guards import blocked_operation_error

    return blocked_operation_error(operation, config.safety)


def _client(config: AdLoopConfig):
    from adloop.gsc.client import get_gsc_write_client

    return get_gsc_write_client(config)


def _store(operation: str, entity_type: str, entity_id: str, changes: dict,
           *, warnings: list[str] | None = None,
           double_confirm: bool = False) -> dict:
    from adloop.safety.guards import store_draft
    from adloop.safety.preview import ChangePlan

    plan = ChangePlan(
        operation=operation,
        entity_type=entity_type,
        entity_id=str(entity_id),
        customer_id="",
        changes=changes,
        requires_double_confirm=double_confirm,
        platform=PLATFORM,
    )
    return store_draft(plan, warnings=warnings)


def _scope_fix(config: AdLoopConfig) -> str:
    """How to get a token with the read-write scope, for this credential source."""
    from adloop.auth import _get_credentials_path, _requested_scopes

    if _get_credentials_path(config) is not None:
        return (
            "Confirm 'write_enabled: true' under 'gsc:', delete "
            "~/.adloop/token.json and re-run any tool to re-consent."
        )
    # No OAuth client file: AdLoop runs on Application Default Credentials
    # (gcloud or GOOGLE_APPLICATION_CREDENTIALS), whose scopes were fixed
    # when they were created. Re-creating them keeps the other scopes.
    scopes = ",".join(
        ["https://www.googleapis.com/auth/cloud-platform", *_requested_scopes(config)]
    )
    return (
        "AdLoop uses Application Default Credentials here (gcloud), and they "
        "were created without it. Re-create them with every scope AdLoop "
        f"needs: gcloud auth application-default login --scopes={scopes} "
        "(add the --client-id-file you used before, if any)."
    )


def _translate_http_error(exc: Exception, config: AdLoopConfig | None = None) -> Exception:
    """Turn a missing-scope or permission 403 into an actionable error."""
    text = str(exc).lower()
    if "insufficient" in text and "scope" in text:
        fix = _scope_fix(config) if config is not None else (
            "Re-consent with the read-write scope (gsc.write_enabled)."
        )
        return RuntimeError(
            "Search Console rejected the write: the Google credentials lack the "
            "Search Console read-write scope (https://www.googleapis.com/auth/"
            "webmasters); they only carry read access. " + fix
        )
    if "permission" in text and ("insufficient" in text or "does not have" in text):
        return RuntimeError(
            "Search Console rejected the write: the Google account lacks "
            "permission on the property. Submitting or removing sitemaps needs "
            "Owner or Full user permission on the property."
        )
    return exc


def _sites(client) -> dict[str, str]:
    """site_url -> permission level, for every property this account sees."""
    entries = client.sites().list().execute().get("siteEntry", []) or []
    return {e["siteUrl"]: e.get("permissionLevel", "unknown") for e in entries}


def _sitemap(client, site_url: str, sitemap_url: str) -> dict | None:
    """The submitted sitemap, or None when it is not submitted."""
    from adloop.gsc.common import http_status

    try:
        return client.sitemaps().get(siteUrl=site_url, feedpath=sitemap_url).execute()
    except Exception as exc:
        if http_status(exc) == 404:
            return None
        raise


def _check_sitemap_permission(sites: dict[str, str], site_url: str) -> str | None:
    level = sites.get(site_url)
    if level is None:
        return (
            f"This Google account has no access to '{site_url}' in Search "
            "Console (see list_gsc_sites)."
        )
    if level not in _SITEMAP_WRITERS:
        return (
            f"This Google account is '{level}' on '{site_url}'. Submitting or "
            "removing sitemaps needs Owner or Full user permission; an owner can "
            "grant it in Search Console → Settings → Users and permissions."
        )
    return None


def _check_reachable(sitemap_url: str) -> tuple[str | None, list[str]]:
    """(refusal, warnings) for a sitemap Google is about to be asked to read."""
    from adloop.ads.write import _validate_urls

    bad, inconclusive = _validate_urls([sitemap_url])
    if bad.get(sitemap_url):
        return (
            f"sitemap_url '{sitemap_url}' is not reachable: {bad[sitemap_url]}. "
            "Google would fail to read it; publish the file first."
        ), []
    return None, list(inconclusive.values())


# ---------------------------------------------------------------------------
# Draft tools
# ---------------------------------------------------------------------------


def draft_gsc_sitemap(
    config: AdLoopConfig,
    *,
    sitemap_url: str,
    site_url: str = "",
    action: str = "submit",
) -> dict:
    """Submit (or resubmit) a sitemap, or remove it from Search Console."""
    from adloop.gsc.common import property_mismatch_error, resolve_site, url_in_property
    from adloop.gsc.sitemaps import format_sitemap

    _require_writes(config)
    action = (action or "submit").strip().lower()
    if action not in ("submit", "delete"):
        return {"error": "action must be 'submit' or 'delete'."}
    operation = f"gsc_{action}_sitemap"
    blocked = _blocked(operation, config)
    if blocked:
        return blocked

    site_url, error = resolve_site(config, site_url, needs_pages=True)
    if error:
        return error
    sitemap_url = (sitemap_url or "").strip()
    if not sitemap_url:
        return {"error": "sitemap_url is required: the full URL of the sitemap file."}
    if not url_in_property(sitemap_url, site_url):
        return property_mismatch_error(sitemap_url, site_url, field="sitemap_url")

    client = _client(config)
    try:
        refusal = _check_sitemap_permission(_sites(client), site_url)
        if refusal:
            return {"error": refusal}
        existing = _sitemap(client, site_url, sitemap_url)
    except Exception as exc:
        raise _translate_http_error(exc, config) from exc

    changes: dict[str, Any] = {"site_url": site_url, "sitemap_url": sitemap_url, "action": action}
    warnings: list[str] = []

    if action == "submit":
        unreachable, inconclusive = _check_reachable(sitemap_url)
        if unreachable:
            return {"error": unreachable}
        warnings.extend(inconclusive)
        changes["already_submitted"] = existing is not None
        if existing is not None:
            current = format_sitemap(existing)
            changes["current"] = {
                key: current[key]
                for key in ("last_submitted", "last_downloaded", "errors", "warnings", "is_pending")
            }
            warnings.append(
                "This sitemap is already submitted: submitting it again asks "
                "Google to re-read it, nothing else changes."
            )
        warnings.append(
            "Submitting asks Google to read the sitemap. It does not guarantee "
            "that the URLs in it are crawled or indexed."
        )
        return _store(operation, "gsc_sitemap", sitemap_url, changes, warnings=warnings)

    if existing is None:
        return {
            "error": (
                f"'{sitemap_url}' is not submitted for '{site_url}', so there is "
                "nothing to remove (see list_gsc_sitemaps)."
            )
        }
    current = format_sitemap(existing)
    changes["current"] = {
        key: current[key]
        for key in ("last_submitted", "last_downloaded", "is_index", "contents")
    }
    # Pinned: apply refuses when someone resubmitted the sitemap in between.
    changes["pinned_last_submitted"] = current["last_submitted"]
    warnings.append(
        "Removes the sitemap from Search Console's list and its reporting. "
        "Pages stay in Google's index, and Google can still read the file "
        "if robots.txt or another sitemap points to it. Submitting it again "
        "undoes this."
    )
    if current["is_index"]:
        warnings.append(
            "This is a sitemap index: the sitemaps it lists drop out of the "
            "report with it."
        )
    return _store(operation, "gsc_sitemap", sitemap_url, changes,
                  warnings=warnings, double_confirm=True)


# ---------------------------------------------------------------------------
# confirm_and_apply hooks
# ---------------------------------------------------------------------------


def _check_state(client, plan: ChangePlan) -> dict:
    """Re-read what the plan acts on; raise when it changed since the preview."""
    changes = plan.changes
    site_url = changes["site_url"]
    op = plan.operation
    if op not in OPERATIONS:
        raise RuntimeError(f"Unknown Search Console operation '{op}'.")
    sites = _sites(client)
    refusal = _check_sitemap_permission(sites, site_url)
    if refusal:
        raise RuntimeError(refusal)
    existing = _sitemap(client, site_url, changes["sitemap_url"])
    checks: dict[str, Any] = {"permission": sites[site_url]}
    if op == "gsc_delete_sitemap":
        if existing is None:
            raise RuntimeError(
                "The sitemap is no longer submitted; someone removed it "
                "since the preview. Nothing to do."
            )
        if existing.get("lastSubmitted") != changes.get("pinned_last_submitted"):
            raise RuntimeError(
                "The sitemap was resubmitted since the preview. Draft the "
                "removal again so the preview shows its current state."
            )
        checks["sitemap_unchanged"] = True
    else:
        unreachable, inconclusive = _check_reachable(changes["sitemap_url"])
        if unreachable:
            raise RuntimeError(unreachable)
        checks["already_submitted"] = existing is not None
        checks["sitemap_reachable"] = inconclusive[0] if inconclusive else True
    return checks


def preflight(config: AdLoopConfig, plan: ChangePlan) -> dict:
    """Dry run: re-check the gates and re-read the target; nothing is written."""
    _require_writes(config)
    try:
        return _check_state(_client(config), plan)
    except RuntimeError:
        raise
    except Exception as exc:
        raise _translate_http_error(exc, config) from exc


def apply_plan(config: AdLoopConfig, plan: ChangePlan) -> dict:
    """Execute a Search Console plan. Called by ``confirm_and_apply``."""
    _require_writes(config)
    try:
        return _apply(config, plan)
    except RuntimeError:
        raise
    except Exception as exc:
        raise _translate_http_error(exc, config) from exc


def _apply(config: AdLoopConfig, plan: ChangePlan) -> dict:
    from adloop.gsc.sitemaps import format_sitemap

    client = _client(config)
    _check_state(client, plan)
    changes = plan.changes
    site_url = changes["site_url"]
    op = plan.operation

    if op == "gsc_submit_sitemap":
        client.sitemaps().submit(siteUrl=site_url, feedpath=changes["sitemap_url"]).execute()
        result: dict[str, Any] = {"site_url": site_url, "sitemap_url": changes["sitemap_url"],
                                  "submitted": True}
        try:
            # Best effort: Google processes the file asynchronously, so the
            # status right after a submit is usually "pending".
            state = _sitemap(client, site_url, changes["sitemap_url"])
        except Exception:  # noqa: BLE001 — the submit itself succeeded
            state = None
        if state:
            result["sitemap"] = format_sitemap(state)
        result["next_step"] = (
            "Google reads the sitemap asynchronously. Check its status later "
            "with get_gsc_sitemap."
        )
        return result

    if op == "gsc_delete_sitemap":
        client.sitemaps().delete(siteUrl=site_url, feedpath=changes["sitemap_url"]).execute()
        return {"site_url": site_url, "sitemap_url": changes["sitemap_url"], "removed": True}

    raise RuntimeError(f"Unknown Search Console operation '{op}'.")
