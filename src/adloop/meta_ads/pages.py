"""The Facebook pages and Instagram accounts an ad account may advertise with.

Every Meta ad speaks for a page, so drafting one starts here.

- ``act_{id}/promote_pages``: pages the ad account may promote. Meta asks for
  the ``pages_show_list`` and ``pages_manage_ads`` permissions.
- ``act_{id}/connected_instagram_accounts``: Instagram accounts it may use.

Nothing is posted or changed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from adloop.meta_ads.auth import MetaAdsApiError
from adloop.meta_ads.client import read_rows
from adloop.meta_ads.read import _dict, resolve_account

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

# What an ad that names a page needs besides ads_management.
PAGE_SCOPES = ("pages_show_list", "pages_read_engagement", "pages_manage_ads")
_BASICS = ("id", "name")
_MORE = ("link", "is_published")
_INSTAGRAM = ("connected_instagram_account{id,username}", "instagram_business_account{id,username}")


def account_pages(config: AdLoopConfig, account: str) -> list[dict]:
    """Pages the ad account may promote, with the Instagram account linked to each."""
    path = f"act_{account}/promote_pages"
    try:
        found = read_rows(config, path, {}, fields=_BASICS, optional=_MORE + _INSTAGRAM, limit=100)
    except MetaAdsApiError as exc:
        # The linked Instagram account takes more access to the page than its name.
        if exc.kind != "permission":
            raise
        found = read_rows(config, path, {}, fields=_BASICS, limit=100)
    rows = []
    for p in found.rows:
        linked = _dict(p.get("connected_instagram_account")) or _dict(p.get("instagram_business_account"))
        rows.append({
            "page_id": str(p.get("id") or ""),
            "name": p.get("name"),
            "link": p.get("link"),
            "published": p.get("is_published"),
            "instagram_account_id": str(linked.get("id") or "") or None,
            "instagram_name": linked.get("username"),
        })
    return rows


def instagram_accounts(config: AdLoopConfig, account: str) -> list[dict] | None:
    """Instagram accounts the ad account may use; None when Meta does not tell."""
    try:
        found = read_rows(config, f"act_{account}/connected_instagram_accounts", {}, fields=("id",),
                          optional=("username",), limit=100)
    except MetaAdsApiError as exc:
        if exc.kind == "rate_limited":
            raise
        return None
    return [{"instagram_account_id": str(i.get("id") or ""), "name": i.get("username")} for i in found.rows]


def list_meta_pages(config: AdLoopConfig, *, ad_account_id: str = "") -> dict:
    """Pages and Instagram accounts an ad account may advertise with."""
    account = resolve_account(config, ad_account_id)
    pages = account_pages(config, account)
    instagram = instagram_accounts(config, account)
    insights = []
    if not pages:
        insights.append("The ad account may not advertise with any page this sign-in reaches. Connect the page to the "
                        "business and give the sign-in access to it in Meta's business settings.")
    hidden = [str(p["name"]) for p in pages if p["published"] is False]
    if hidden:
        insights.append(f"Not published, so ads for them won't run: {', '.join(hidden[:5])}.")
    result: dict[str, Any] = {"ad_account_id": account, "pages": pages, "total": len(pages), "insights": insights}
    if instagram is not None:
        result["instagram_accounts"] = instagram
    return result


__all__ = ["PAGE_SCOPES", "account_pages", "instagram_accounts", "list_meta_pages"]
