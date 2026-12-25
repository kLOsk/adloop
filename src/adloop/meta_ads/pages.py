"""The Facebook pages and Instagram accounts an ad account may advertise with.

Every Meta ad speaks for a page, so drafting one starts here.

- ``act_{id}/promote_pages``: pages the ad account may promote. Meta wants the
  ``pages_manage_ads`` permission for it, which AdLoop doesn't ask for.
- ``me/accounts``: the pages the sign-in reaches, with ``pages_show_list``
  only. Used when the first one is refused or empty; whether the ad account may use
  such a page is then for Meta to say.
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

# Meta names an account linked only to the page to nobody without another permission, but takes it in an ad.
INSTAGRAM_ID_HINT = ("Its id is shown in Meta's business settings under Accounts > Instagram accounts, and an ad can use it by "
                     "that id")
# What an ad that names a page needs besides ads_management.
PAGE_SCOPES = ("pages_show_list", "pages_read_engagement")
_BASICS = ("id", "name")
_MORE = ("link", "is_published")
_INSTAGRAM = ("connected_instagram_account{id,username}", "instagram_business_account{id,username}")


def _read_pages(config: AdLoopConfig, path: str) -> list[dict]:
    try:
        return read_rows(config, path, {}, fields=_BASICS, optional=_MORE + _INSTAGRAM, limit=100).rows
    except MetaAdsApiError as exc:
        # The linked Instagram account takes more access to the page than its name.
        if exc.kind != "permission":
            raise
        return read_rows(config, path, {}, fields=_BASICS, limit=100).rows


def account_pages(config: AdLoopConfig, account: str) -> tuple[list[dict], bool]:
    """(pages with the Instagram account linked to each, whether the list is the ad account's own)."""
    try:
        found = _read_pages(config, f"act_{account}/promote_pages")
    except MetaAdsApiError as exc:
        if exc.kind != "permission":
            raise
        found = []
    # Without the permission Meta answers with an empty list as often as with an error.
    own = bool(found)
    if not own:
        found = _read_pages(config, "me/accounts")
    rows = []
    for p in found:
        linked = _dict(p.get("connected_instagram_account")) or _dict(p.get("instagram_business_account"))
        rows.append({
            "page_id": str(p.get("id") or ""),
            "name": p.get("name"),
            "link": p.get("link"),
            "published": p.get("is_published"),
            "instagram_account_id": str(linked.get("id") or "") or None,
            "instagram_name": linked.get("username"),
        })
    return rows, own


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
    pages, own = account_pages(config, account)
    instagram = instagram_accounts(config, account)
    insights = []
    if not pages:
        insights.append("This sign-in reaches no Facebook page. Its token needs the pages_show_list permission, and "
                        "the page has to be shared with it in Meta's business settings.")
    elif not own:
        insights.append("These are the pages this sign-in reaches. Meta checks whether the ad account may use one when "
                        "an ad is drafted and test run.")
    hidden = [str(p["name"]) for p in pages if p["published"] is False]
    if hidden:
        insights.append(f"Not published, so ads for them won't run: {', '.join(hidden[:5])}.")
    if pages and not instagram and not any(p["instagram_account_id"] for p in pages):
        insights.append(f"Meta names no Instagram account here, even if one is linked to the page. {INSTAGRAM_ID_HINT} "
                        "(instagram_account_id in draft_meta_ad).")
    result: dict[str, Any] = {"ad_account_id": account, "pages": pages, "total": len(pages), "insights": insights}
    if instagram is not None:
        result["instagram_accounts"] = instagram
    return result


__all__ = ["INSTAGRAM_ID_HINT", "PAGE_SCOPES", "account_pages", "instagram_accounts", "list_meta_pages"]
