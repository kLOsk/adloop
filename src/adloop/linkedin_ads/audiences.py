"""LinkedIn matched and predictive audiences: size, status, and the campaigns using them.

``adSegments?q=accounts`` lists the audiences an ad account can target
(readable with ``r_ads``): uploaded lists, website and ad retargeting,
audiences from a marketing tool, and predictive ones, with LinkedIn's member
count. Which campaigns use one is only in each campaign's targeting, under the
facets ``audienceMatchingSegments`` and ``dynamicSegments``.

The lists behind uploaded audiences (``dmpSegments``: match counts, uploads)
need a permission of their own and are not read.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from adloop.linkedin_ads.client import li_get, urn, urn_id

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

_TYPES = {
    "BULK": "uploaded list",
    "RETARGETING": "retargeting (website or ad engagement)",
    "MARKET_AUTOMATION": "from a marketing tool",
    "BUSINESS_OBJECTIVE_BASED_AUDIENCE": "predictive",
}
_STATUSES = {
    "BUILDING": "being built",
    "CREATION_PENDING": "waiting to be built",
    "UPDATING": "being updated",
    "READY": "ready",
    "FAILED": "failed",
    "ARCHIVED": "archived",
    "EXPIRED": "expired",
}
_UNUSABLE = {"FAILED", "EXPIRED", "ARCHIVED"}
_MINIMUM = 300  # members LinkedIn needs before a campaign delivers
_PAGE = 100
_MAX_PAGES = 20


def _segments(config: AdLoopConfig, account: str) -> tuple[list[dict], bool]:
    """Every audience of the account, and whether some were left out."""
    elements: list[dict] = []
    for page in range(_MAX_PAGES):
        payload = li_get(config, "adSegments", {
            "q": "accounts", "accounts": f"List({quote(urn('sponsoredAccount', account), safe='')})",
            "start": page * _PAGE, "count": _PAGE,
        })
        batch = [e for e in payload.get("elements") or [] if isinstance(e, dict)]
        elements += batch
        if len(batch) < _PAGE:
            return elements, False
    return elements, True


def _day(stamp: Any) -> str | None:
    """The date of an audit stamp (``{"time": ms}``) or of plain milliseconds."""
    value = stamp.get("time") if isinstance(stamp, dict) else stamp
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _segment_ids(groups: list[dict[str, list[str]]]) -> set[str]:
    return {urn_id(v) for g in groups for values in g.values() for v in values if ":adSegment:" in v}


def _usage(config: AdLoopConfig, account: str) -> dict[str, dict[str, list[dict]]]:
    """audience id → the campaigns that include or exclude it."""
    from adloop.linkedin_ads.read import _CAMPAIGN_STATUSES, _campaigns
    from adloop.linkedin_ads.targeting import _groups

    used: dict[str, dict[str, list[dict]]] = {}
    for c in _campaigns(config, account, _CAMPAIGN_STATUSES):
        include, exclude = _groups(c.get("targetingCriteria"))
        ref = {"campaign_id": str(c.get("id")), "name": c.get("name"), "status": c.get("status")}
        for side, ids in (("included_by", _segment_ids(include)), ("excluded_by", _segment_ids([exclude]))):
            for segment in ids:
                used.setdefault(segment, {"included_by": [], "excluded_by": []})[side].append(ref)
    return used


def _names(rows: list[dict], extra: str = "") -> str:
    parts = [f"{r['name']}" + (f" ({r[extra]})" if extra and r.get(extra) not in (None, "") else "") for r in rows[:5]]
    return ", ".join(parts) + (f" and {len(rows) - 5} more" if len(rows) > 5 else "")


def get_linkedin_audiences(
    config: AdLoopConfig, *, ad_account_id: str = "", include_archived: bool = False
) -> dict:
    """The ad account's audiences with size, status and the campaigns using them."""
    from adloop.linkedin_ads.read import account_meta

    account = account_meta(config, ad_account_id)["ad_account_id"]
    segments, truncated = _segments(config, account)
    used = _usage(config, account)
    rows = []
    for s in segments:
        status = str(s.get("status") or "")
        if status == "ARCHIVED" and not include_archived:
            continue
        kind = str(s.get("type") or "")
        members = s.get("approximateMemberCount")
        rows.append({
            "audience_id": str(s.get("id") or ""),
            "name": s.get("name"),
            "type": _TYPES.get(kind, kind.replace("_", " ").lower() or None),
            "description": s.get("description") or None,
            "status": status or None,
            "status_label": _STATUSES.get(status, status.replace("_", " ").lower() or None),
            "members": int(members) if isinstance(members, (int, float)) and members >= 0 else None,
            "created": _day(s.get("created")),
            "updated": _day(s.get("lastModified")),
            **used.get(str(s.get("id") or ""), {"included_by": [], "excluded_by": []}),
        })
    rows.sort(key=lambda r: -(r["members"] or 0))

    insights: list[str] = []
    if not rows:
        insights.append(
            "The ad account has no audiences of its own (uploaded lists, website or ad retargeting), so its "
            "campaigns can neither address known people again nor leave customers out. They are created in Campaign "
            "Manager under Audiences."
        )

    def active(row: dict) -> bool:
        return any(c["status"] == "ACTIVE" for c in row["included_by"])

    broken = [r for r in rows if r["status"] in _UNUSABLE and active(r)]
    if broken:
        insights.append(f"{len(broken)} audience(s) that LinkedIn can no longer use are set in active campaigns: "
                        f"{_names(broken, 'status_label')}.")
    lost = [r for r in rows if r["status"] in ("FAILED", "EXPIRED") and r not in broken]
    if lost:
        insights.append(f"{len(lost)} audience(s) failed or expired: {_names(lost, 'status_label')}. They have to be "
                        "built again in Campaign Manager.")
    small = [r for r in rows if r["status"] == "READY" and r["members"] is not None and r["members"] < _MINIMUM]
    if small:
        insights.append(f"{len(small)} audience(s) hold fewer than the {_MINIMUM} members LinkedIn needs to deliver "
                        f"a campaign: {_names(small, 'members')}.")
    unused = [r for r in rows if r["status"] == "READY" and not r["included_by"] and not r["excluded_by"]]
    if unused:
        insights.append(f"{len(unused)} audience(s) are ready but in no campaign: {_names(unused)}.")

    result: dict[str, Any] = {
        "ad_account_id": account,
        "audiences": rows,
        "total": len(rows),
        "insights": insights,
        "note": (
            "members is LinkedIn's approximate count of matched members; a campaign's other targeting makes the "
            "real audience smaller (estimate_linkedin_audience). included_by and excluded_by leave out archived "
            "and completed campaigns. Uploads and match rates are in Campaign Manager under Audiences."
        ),
    }
    if truncated:
        result["truncated"] = True
    return result


__all__ = ["get_linkedin_audiences"]
