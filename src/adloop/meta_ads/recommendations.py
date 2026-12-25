"""Meta's own recommendations and opportunity score for an ad account.

``act_{id}/recommendations`` answers with one wrapper holding a list:
``type``, ``object_ids``, ``recommendation_content`` (``body``,
``lift_estimate``, ``opportunity_score_lift``) and a link into Ads Manager.
The score is a field on the ad account. Meta has no public reference page for
either; the shape was read live in December 2026.

These are Meta's suggestions, and the score measures how many of them the
account follows. Nothing here says that a campaign performs well or badly.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from adloop.meta_ads.auth import MetaAdsApiError
from adloop.meta_ads.client import meta_get
from adloop.meta_ads.read import _dict, _dicts, _num, account_meta

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

_MAX_TEXT = 600
_MAX_ROWS = 100
_MAX_NAMES = 50


def _names(config: AdLoopConfig, account: str, ids: list[str]) -> dict[str, str]:
    """Names for ad, ad set and campaign ids; an id alone does not say which it is."""
    wanted = [i for i in dict.fromkeys(ids) if i.isascii() and i.isdigit()][:_MAX_NAMES]
    names: dict[str, str] = {}
    for edge in ("ads", "adsets", "campaigns"):
        missing = [i for i in wanted if i not in names]
        if not missing:
            break
        try:
            payload = meta_get(config, f"act_{account}/{edge}", {
                "fields": "id,name", "limit": _MAX_NAMES,
                "filtering": [{"field": "id", "operator": "IN", "value": missing}],
            })
        except MetaAdsApiError as exc:
            if exc.kind == "invalid_request":
                continue
            break  # a name is a convenience: stop asking, keep the recommendations
        names |= {str(e.get("id")): str(e["name"]) for e in _dicts(payload.get("data")) if e.get("name")}
    return names


def get_meta_recommendations(config: AdLoopConfig, *, ad_account_id: str = "") -> dict:
    """What Meta suggests for the account, and its opportunity score."""
    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    try:
        score = _num(meta_get(config, f"act_{account}", {"fields": "opportunity_score"}).get("opportunity_score"))
    except MetaAdsApiError as exc:
        if exc.kind != "invalid_request":
            raise
        score = None
    payload = meta_get(config, f"act_{account}/recommendations", {})
    raw = [r for wrapper in _dicts(payload.get("data")) for r in _dicts(wrapper.get("recommendations"))]
    names = _names(config, account, [str(i) for r in raw for i in r.get("object_ids") or []])

    rows = []
    for r in raw[:_MAX_ROWS]:
        content = _dict(r.get("recommendation_content"))
        rows.append({
            "type": r.get("type"),
            "text": str(content.get("body") or "")[:_MAX_TEXT] or None,
            "estimate": str(content.get("lift_estimate") or "")[:_MAX_TEXT] or None,
            "score_points": _num(content.get("opportunity_score_lift")),
            "applies_to": [{"id": str(i), "name": names.get(str(i))} for i in (r.get("object_ids") or [])[:20]],
            "ads_manager_url": r.get("url"),
        })
    rows.sort(key=lambda r: -(r["score_points"] or 0))
    result: dict[str, Any] = {
        "ad_account_id": account,
        "opportunity_score": score,
        "recommendations": rows,
        "total": len(raw),
        "insights": [] if rows else ["Meta has no recommendations for this account at the moment."],
        "note": (
            "Written by Meta. opportunity_score (0 to 100) and score_points say how far the account follows Meta's "
            "suggestions, not how well its ads perform; many suggestions raise the budget or let Meta change the "
            "ads or the audience by itself. Weigh each against get_meta_performance. They are applied in Meta's "
            "Ads Manager."
        ),
    }
    if len(raw) > len(rows):
        result["truncated"] = True
    return result


__all__ = ["get_meta_recommendations"]
