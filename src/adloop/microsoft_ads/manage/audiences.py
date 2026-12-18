"""Audiences: the account's lists, Microsoft's in-market audiences, remarketing
lists from the UET tag, and attaching audiences to campaigns and ad groups.

From the Campaign Management reference (v13):

- ``Audiences/QueryByIds`` takes several types joined by commas (checked
  live; a space-separated list is refused). In-market audiences are
  Microsoft's own, about 1,300 of them, so the account read leaves them out
  and the search tool looks them up by name.
- A remarketing list needs the account's UET tag (``TagId``), a rule and a
  membership duration of 1 to 180 days (default 30). Custom, in-market and
  similar audiences cannot be created through the API.
- An audience is attached as an ``AudienceCriterion`` to an ad group or a
  campaign, biddable (with a bid adjustment, -90 to 900) or negative
  (excluded). Biddable audiences cannot sit at both levels: once a campaign
  has one, its ad groups cannot. Exclusions at both levels add up.
- Bid only is the default: the audience changes bids, and everyone can still
  see the ads. An ad group's ``TargetSetting`` with ``TargetAndBid`` for the
  Audience group limits its ads to the attached audiences.
- Microsoft serves a remarketing list once it has 1,000 members (UET guide);
  sizes stay empty for up to a day while a list is built, and while its tag
  is unverified or inactive.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from adloop.microsoft_ads.auth import MicrosoftAdsApiError
from adloop.microsoft_ads.client import campaign_request
from adloop.microsoft_ads.manage._common import (
    Handler,
    Step,
    _call,
    _clean,
    _ctx,
    _plan,
    _Progress,
    _same,
)
from adloop.microsoft_ads.read import is_negative
from adloop.microsoft_ads.write import _blocked as _guard
from adloop.microsoft_ads.write import _validation_error, find_entity

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

OWN_TYPES = ("RemarketingList", "Custom", "CustomerList", "CombinedList", "SimilarRemarketingList", "Product",
             "ImpressionBasedRemarketingList", "CustomSegment")
# Criterion types an audience association is queried by (Microsoft refuses
# "Audience" in a query; it accepts it on add, update and delete).
_CRITERION_TYPES = ("RemarketingList", "InMarketAudience", "CustomAudience", "ProductAudience",
                    "SimilarRemarketingList", "CombinedList", "CustomerList", "ImpressionBasedRemarketingList")
_joined_criteria = {"refused": False}
SERVE_FROM = 1000
CREATE_LIST = "microsoft_create_remarketing_list"
ATTACH = "microsoft_audience_attachment"
_ACTIONS = ("attach", "exclude", "detach")
_MODES = ("", "bid_only", "target_and_bid")
_KIND = {
    "RemarketingList": "remarketing list", "InMarket": "in-market audience", "Custom": "custom audience",
    "CustomerList": "customer list", "CombinedList": "combined list", "SimilarRemarketingList": "similar audience",
    "Product": "product audience", "ImpressionBasedRemarketingList": "impression-based remarketing list",
    "CustomSegment": "custom segment",
}


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def _audiences(config: AdLoopConfig, account: str, customer: str, types: tuple[str, ...]) -> list[dict]:
    payload = campaign_request(config, "Audiences/QueryByIds", {"AudienceIds": None, "Type": ",".join(types)},
                               account_id=account, customer_id=customer)
    return [a for a in payload.get("Audiences") or [] if isinstance(a, dict)]


def _uet_tags(config: AdLoopConfig, account: str, customer: str) -> list[dict]:
    payload = campaign_request(config, "UetTags/QueryByIds", {"TagIds": None}, account_id=account, customer_id=customer)
    return [t for t in payload.get("UetTags") or [] if isinstance(t, dict)]


def _size(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _rule_summary(rule: dict | None) -> str:
    if not rule:
        return ""
    kind = str(rule.get("Type") or "").removesuffix("Rule")

    def groups(items: list | None) -> str:
        parts = []
        for g in items or []:
            conds = [f"{i.get('Operand', 'Url')} {i.get('Operator', '')} '{i.get('Value', '')}'" for i in g.get("Items") or []]
            parts.append(" and ".join(conds))
        return " or ".join(f"({p})" if " and " in p else p for p in parts)

    if kind == "PageVisitors":
        return f"visited a page where {groups(rule.get('RuleItemGroups'))}"
    if kind == "PageVisitorsWhoVisitedAnotherPage":
        return (f"visited a page where {groups(rule.get('RuleItemGroups'))} and one where "
                f"{groups(rule.get('AnotherRuleItemGroups'))}")
    if kind == "PageVisitorsWhoDidNotVisitAnotherPage":
        return (f"visited a page where {groups(rule.get('IncludeRuleItemGroups'))}, but none where "
                f"{groups(rule.get('ExcludeRuleItemGroups'))}")
    if kind == "CustomEvents":
        parts = [f"{field.lower()} {rule.get(field + 'Operator') or 'Equals'} '{rule[field]}'"
                 for field in ("Category", "Action", "Label") if rule.get(field)]
        return "custom event where " + " and ".join(parts)
    return kind


def _audience_row(a: dict, tags: dict[str, dict]) -> dict:
    tag = tags.get(str(a.get("TagId") or ""))
    row = {
        "audience_id": str(a.get("Id")),
        "name": a.get("Name"),
        "type": a.get("Type"),
        "scope": a.get("Scope"),
        "membership_days": a.get("MembershipDuration"),
        "search_size": _size(a.get("SearchSize")),
        "audience_network_size": _size(a.get("AudienceNetworkSize")),
        "supported_campaign_types": a.get("SupportedCampaignTypes") or [],
    }
    if a.get("Type") == "RemarketingList":
        row["rule"] = _rule_summary(a.get("Rule"))
        row["uet_tag"] = {"tag_id": str(a.get("TagId")), "name": (tag or {}).get("Name"),
                          "status": (tag or {}).get("TrackingStatus")}
    return row


def get_microsoft_audiences(config: AdLoopConfig, *, ad_account_id: str = "") -> dict:
    """The account's own audiences (not Microsoft's in-market ones) and its UET tags."""
    _meta, account, customer = _ctx(config, ad_account_id)
    tags = _uet_tags(config, account, customer)
    by_tag = {str(t.get("Id")): t for t in tags}
    rows = [_audience_row(a, by_tag) for a in _audiences(config, account, customer, OWN_TYPES)]

    insights: list[str] = []
    if not tags:
        insights.append("The account has no UET tag, so it cannot build remarketing lists. Create one in "
                        "Microsoft Advertising (Tools → UET tag) and add it to the website first.")
    for t in tags:
        if t.get("TrackingStatus") != "Active":
            insights.append(f"UET tag '{t.get('Name')}' is {t.get('TrackingStatus')}: lists built on it do not grow "
                            "(Inactive: no data in 24 hours; Unverified: no data received yet).")
    for r in rows:
        size = r["search_size"]
        if r["type"] == "RemarketingList" and size is None:
            insights.append(f"'{r['name']}' has no size yet: a new list takes up to a day, and a list on an "
                            "inactive or unverified tag stays empty.")
        elif r["type"] == "RemarketingList" and size < SERVE_FROM:
            insights.append(f"'{r['name']}' has {size} members on search; Microsoft serves a remarketing list "
                            f"from {SERVE_FROM:,}.")
    insights.append("Microsoft's in-market audiences are not listed here; search_microsoft_audiences finds them by name.")
    return {
        "ad_account_id": account,
        "uet_tags": [{"tag_id": str(t.get("Id")), "name": t.get("Name"), "status": t.get("TrackingStatus")} for t in tags],
        "audiences": rows,
        "total_audiences": len(rows),
        "insights": insights,
    }


def search_microsoft_audiences(
    config: AdLoopConfig, *, ad_account_id: str = "", query: str = "", kind: str = "in_market", limit: int = 25,
) -> dict:
    """Audiences whose name contains ``query``: Microsoft's in-market audiences, the account's own, or both."""
    query = (query or "").strip()
    kind = (kind or "in_market").strip().lower()
    if not query:
        return {"error": "query is required, e.g. 'software' or 'marketing'"}
    if kind not in ("in_market", "own", "all"):
        return {"error": "kind must be in_market, own or all"}
    limit = max(1, min(int(limit or 25), 100))
    _meta, account, customer = _ctx(config, ad_account_id)
    types = {"in_market": ("InMarket",), "own": OWN_TYPES, "all": ("InMarket", *OWN_TYPES)}[kind]
    needle = query.lower()
    found = [a for a in _audiences(config, account, customer, types) if needle in str(a.get("Name") or "").lower()]
    found.sort(key=lambda a: -(_size(a.get("SearchSize")) or 0))
    return {
        "ad_account_id": account,
        "query": query,
        "kind": kind,
        "audiences": [{"audience_id": str(a.get("Id")), "name": a.get("Name"), "type": a.get("Type"),
                       "search_size": _size(a.get("SearchSize")),
                       "audience_network_size": _size(a.get("AudienceNetworkSize"))} for a in found[:limit]],
        "total_matches": len(found),
        "note": "In-market names are Microsoft's English category paths; search in English.",
    }


def _ad_group_criteria(config: AdLoopConfig, account: str, customer: str, ad_group_id: str) -> list[dict]:
    def query(kind: str) -> list[dict]:
        payload = campaign_request(
            config, "AdGroupCriterions/QueryByIds",
            {"AdGroupCriterionIds": None, "AdGroupId": ad_group_id, "CriterionType": kind},
            account_id=account, customer_id=customer,
        )
        return [c for c in payload.get("AdGroupCriterions") or [] if isinstance(c, dict)]

    return _query_audience_criteria(query)


def _campaign_criteria(config: AdLoopConfig, account: str, customer: str, campaign_id: str) -> list[dict]:
    def query(kind: str) -> list[dict]:
        payload = campaign_request(
            config, "CampaignCriterions/QueryByIds",
            {"CampaignCriterionIds": None, "CampaignId": campaign_id, "CriterionType": kind},
            account_id=account, customer_id=customer,
        )
        return [c for c in payload.get("CampaignCriterions") or [] if isinstance(c, dict)]

    return _query_audience_criteria(query)


def _query_audience_criteria(query) -> list[dict]:
    """Audience criteria in one call where Microsoft takes the types joined, else one call per type."""
    rows: list[dict] = []
    if not _joined_criteria["refused"]:
        try:
            rows = query(",".join(_CRITERION_TYPES))
        except MicrosoftAdsApiError as exc:
            if exc.status != 400:
                raise
            _joined_criteria["refused"] = True
        else:
            return [r for r in rows if "Audience" in str((r.get("Criterion") or {}).get("Type") or "")]
    seen: set[str] = set()
    for kind in _CRITERION_TYPES:
        for r in query(kind):
            if str(r.get("Id")) not in seen:
                seen.add(str(r.get("Id")))
                rows.append(r)
    return [r for r in rows if "Audience" in str((r.get("Criterion") or {}).get("Type") or "")]


def _audience_mode(group: dict) -> str:
    """bid_only (Microsoft's default) or target_and_bid, from the ad group's TargetSetting."""
    for setting in group.get("Settings") or []:
        if "Target" not in str(setting.get("Type") or ""):
            continue
        for detail in setting.get("Details") or []:
            if detail.get("CriterionTypeGroup") == "Audience":
                return "target_and_bid" if detail.get("TargetAndBid") else "bid_only"
    return "bid_only"


def _criterion_rows(rows: list[dict], names: dict[str, dict], level: str) -> list[dict]:
    out = []
    for r in rows:
        crit = r.get("Criterion") or {}
        aid = str(crit.get("AudienceId"))
        known = names.get(aid) or {}
        bid = (r.get("CriterionBid") or {}).get("Multiplier")
        out.append({
            "level": level,
            "criterion_id": str(r.get("Id")),
            "audience_id": aid,
            "name": known.get("Name") or f"audience {aid}",
            "type": known.get("Type") or crit.get("AudienceType"),
            "excluded": is_negative(r),
            "bid_adjustment_pct": None if is_negative(r) else float(bid or 0),
            "search_size": _size(known.get("SearchSize")),
        })
    return out


def _all_names(config: AdLoopConfig, account: str, customer: str) -> dict[str, dict]:
    return {str(a.get("Id")): a for a in _audiences(config, account, customer, ("InMarket", *OWN_TYPES))}


def get_microsoft_audience_targeting(
    config: AdLoopConfig, *, ad_account_id: str = "", campaign_id: str = "", ad_group_id: str = "",
) -> dict:
    """Audiences attached to a campaign or ad group (and, for an ad group, to its campaign)."""
    campaign_id, ad_group_id = str(campaign_id or "").strip(), str(ad_group_id or "").strip()
    if bool(campaign_id) == bool(ad_group_id):
        return {"error": "Pass exactly one of campaign_id or ad_group_id."}
    _meta, account, customer = _ctx(config, ad_account_id)
    names = _all_names(config, account, customer)
    if ad_group_id:
        found = find_entity(config, account, customer, "ad_group", ad_group_id, campaign_id=campaign_id)
        if not found:
            return {"error": f"Microsoft ad group '{ad_group_id}' was not found in account {account}."}
        group, campaign = found["entity"], found["campaign"]
        cid = str(campaign.get("Id"))
        rows = (_criterion_rows(_campaign_criteria(config, account, customer, cid), names, "campaign")
                + _criterion_rows(_ad_group_criteria(config, account, customer, ad_group_id), names, "ad_group"))
        mode = _audience_mode(group)
    else:
        found = find_entity(config, account, customer, "campaign", campaign_id)
        if not found:
            return {"error": f"Microsoft campaign '{campaign_id}' was not found in account {account}."}
        campaign, group, cid = found["entity"], None, campaign_id
        rows = _criterion_rows(_campaign_criteria(config, account, customer, cid), names, "campaign")
        mode = None

    insights: list[str] = []
    targeted = [r for r in rows if not r["excluded"]]
    if mode == "target_and_bid":
        insights.append("Target and bid: this ad group's ads only reach the attached audiences.")
    elif ad_group_id and targeted:
        insights.append("Bid only (Microsoft's default): everyone can see the ads; the audiences change the bids.")
    for r in targeted:
        if r["type"] == "RemarketingList" and r["search_size"] is not None and r["search_size"] < SERVE_FROM:
            insights.append(f"'{r['name']}' has {r['search_size']} members; Microsoft serves a remarketing list from {SERVE_FROM:,}.")
    if not rows:
        insights.append("No audiences attached.")
    return {
        "ad_account_id": account,
        "campaign_id": cid,
        "campaign_name": campaign.get("Name"),
        "ad_group_id": ad_group_id or None,
        "ad_group_name": (group or {}).get("Name"),
        "audience_mode": mode,
        "audiences": rows,
        "insights": insights,
    }


# ---------------------------------------------------------------------------
# Creating a remarketing list
# ---------------------------------------------------------------------------


def _items(values: list[str], operator: str) -> list[dict]:
    """One group per value: groups are OR'ed (disjunctive normal form)."""
    return [{"Items": [{"Type": "String", "Operand": "Url", "Operator": operator, "Value": v}]} for v in values]


def draft_microsoft_remarketing_list(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    name: str = "",
    url_contains: list[str] | None = None,
    exclude_url_contains: list[str] | None = None,
    custom_event_action: str = "",
    custom_event_category: str = "",
    custom_event_label: str = "",
    membership_days: int = 30,
    tag_id: str = "",
    description: str = "",
) -> dict:
    """Draft a remarketing list built by the UET tag: page visitors or a custom event (preview only)."""
    blocked = _guard(CREATE_LIST, config)
    if blocked:
        return blocked
    errors: list[str] = []
    name = (name or "").strip()
    if not name:
        errors.append("name is required")
    elif len(name) > 128:
        errors.append("name is at most 128 characters")
    include, exclude = _clean(url_contains), _clean(exclude_url_contains)
    event = {k: (v or "").strip() for k, v in
             (("Action", custom_event_action), ("Category", custom_event_category), ("Label", custom_event_label))}
    has_event = any(event.values())
    if has_event and (include or exclude):
        errors.append("A list is built either from pages (url_contains) or from a custom event, not both.")
    if not has_event and not include:
        errors.append("Pass url_contains (pages people visited) or a custom event (custom_event_action ...).")
    if exclude and not include:
        errors.append("exclude_url_contains needs url_contains: the visitors of those pages minus these.")
    if len(include) > 100 or len(exclude) > 100:
        errors.append("At most 100 values each (Microsoft's limit per rule).")
    try:
        days = int(membership_days)
    except (TypeError, ValueError):
        days = 0
    if not 1 <= days <= 180:
        errors.append("membership_days is 1 to 180 (Microsoft's range).")
    if errors:
        return _validation_error(errors)

    _meta, account, customer = _ctx(config, ad_account_id)
    tags = _uet_tags(config, account, customer)
    tag_id = str(tag_id or "").strip()
    if tag_id:
        tag = next((t for t in tags if str(t.get("Id")) == tag_id), None)
        if tag is None:
            return {"error": f"UET tag {tag_id} was not found; get_microsoft_audiences lists the account's tags."}
    elif len(tags) == 1:
        tag = tags[0]
    elif not tags:
        return {"error": "The account has no UET tag, and a remarketing list is built by one. Create a UET tag in "
                         "Microsoft Advertising (Tools → UET tag) and add it to the website first."}
    else:
        return {"error": "The account has several UET tags; pass tag_id (get_microsoft_audiences lists them).",
                "uet_tags": [{"tag_id": str(t.get("Id")), "name": t.get("Name"), "status": t.get("TrackingStatus")}
                             for t in tags]}
    existing = _audiences(config, account, customer, ("RemarketingList",))
    if any(str(a.get("Name") or "").strip().lower() == name.lower() for a in existing):
        return {"error": f"A remarketing list named '{name}' already exists; pick another name or use that one."}

    if has_event:
        rule: dict[str, Any] = {"Type": "CustomEvents"}
        for field, value in event.items():
            if value:
                rule[field] = value
                rule[f"{field}Operator"] = "Equals"
    elif exclude:
        rule = {"Type": "PageVisitorsWhoDidNotVisitAnotherPage",
                "IncludeRuleItemGroups": _items(include, "Contains"), "ExcludeRuleItemGroups": _items(exclude, "Contains")}
    else:
        rule = {"Type": "PageVisitors", "RuleItemGroups": _items(include, "Contains")}
    audience = {"Type": "RemarketingList", "Name": name, "Scope": "Account", "ParentId": account,
                "TagId": str(tag.get("Id")), "MembershipDuration": days, "Rule": rule}
    if description.strip():
        audience["Description"] = description.strip()[:1024]

    warnings = [
        "The list fills from now on: people who visited before it existed are not in it.",
        f"Microsoft serves a remarketing list once it has {SERVE_FROM:,} members; a small site may take weeks or never get there.",
        "Visitors who decline tracking on the website's consent banner never join.",
        "Pages match when the full address contains the text, so '/pricing' also matches '/en/pricing'.",
    ]
    if tag.get("TrackingStatus") != "Active":
        warnings.append(f"UET tag '{tag.get('Name')}' is {tag.get('TrackingStatus')}: the list stays empty until the tag "
                        "sends data.")
    return _plan(
        CREATE_LIST, "audience", "", account, customer,
        {"name": name, "rule": _rule_summary(rule), "membership_days": days,
         "uet_tag": f"{tag.get('Name')} ({tag.get('TrackingStatus')})", "scope": "this ad account"},
        {"audience": audience},
        warnings=warnings,
    )


def _check_create_list(s: Step) -> None:
    audience = s.c["audience"]
    tags = {str(t.get("Id")) for t in _uet_tags(s.config, s.account, s.customer)}
    if str(audience["TagId"]) not in tags:
        raise ValueError("The UET tag the list is built by no longer exists; draft again.")
    names = {str(a.get("Name") or "").strip().lower() for a in _audiences(s.config, s.account, s.customer, ("RemarketingList",))}
    if audience["Name"].lower() in names:
        raise ValueError(f"A remarketing list named '{audience['Name']}' exists now; nothing was created twice.")


def _apply_create_list(s: Step, progress: _Progress) -> dict:
    payload = _call(s.config, s.c, "POST", "Audiences", {"Audiences": [s.c["audience"]]}, "remarketing list")
    ids = [str(i) for i in payload.get("AudienceIds") or [] if i is not None]
    return {"audience_id": ids[0] if ids else None, "name": s.c["audience"]["Name"],
            "next": "Attach it with draft_microsoft_audience_attachment; it serves from 1,000 members."}


# ---------------------------------------------------------------------------
# Attaching, excluding, detaching
# ---------------------------------------------------------------------------


def _mode_settings(group: dict, target_and_bid: bool) -> list[dict]:
    """The ad group's TargetSetting with the Audience detail set; other groups kept.

    Microsoft replaces the whole detail list on update, so the details it
    has for other criterion groups are sent back unchanged.
    """
    details = []
    for setting in group.get("Settings") or []:
        if "Target" in str(setting.get("Type") or ""):
            details = [d for d in setting.get("Details") or [] if d.get("CriterionTypeGroup") != "Audience"]
    details.append({"CriterionTypeGroup": "Audience", "TargetAndBid": target_and_bid})
    return [{"Type": "TargetSetting", "Details": details}]


def draft_microsoft_audience_attachment(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    campaign_id: str = "",
    ad_group_id: str = "",
    audience_ids: list[str] | None = None,
    action: str = "attach",
    bid_adjustment_pct: float = 0,
    mode: str = "",
) -> dict:
    """Draft attaching (with a bid adjustment), excluding or detaching audiences on a campaign or ad group."""
    from adloop.safety.guards import SafetyViolation, check_bid_increase

    blocked = _guard(ATTACH, config)
    if blocked:
        return blocked
    errors: list[str] = []
    campaign_id, ad_group_id = str(campaign_id or "").strip(), str(ad_group_id or "").strip()
    action, mode = (action or "attach").strip().lower(), (mode or "").strip().lower()
    ids = _clean(audience_ids)
    if bool(campaign_id) == bool(ad_group_id):
        errors.append("Pass exactly one of campaign_id or ad_group_id.")
    if action not in _ACTIONS:
        errors.append(f"action must be one of {list(_ACTIONS)}")
    if mode not in _MODES:
        errors.append("mode is bid_only or target_and_bid")
    if mode and campaign_id:
        errors.append("mode is an ad group setting; pass ad_group_id.")
    if not ids and not mode:
        errors.append("audience_ids is required (search_microsoft_audiences or get_microsoft_audiences give the ids).")
    if any(not i.isdigit() for i in ids):
        errors.append(f"Audience ids are numbers; got {[i for i in ids if not i.isdigit()]}")
    try:
        pct = round(float(bid_adjustment_pct or 0), 2)
    except (TypeError, ValueError):
        pct = None
        errors.append("bid_adjustment_pct must be a number, e.g. 20 for +20%")
    if pct is not None and not -90 <= pct <= 900:
        errors.append("bid_adjustment_pct is between -90 and 900")
    if pct and action != "attach":
        errors.append("bid_adjustment_pct only goes with action attach")
    if errors:
        return _validation_error(errors)

    _meta, account, customer = _ctx(config, ad_account_id)
    if ad_group_id:
        found = find_entity(config, account, customer, "ad_group", ad_group_id)
        if not found:
            return {"error": f"Microsoft ad group '{ad_group_id}' was not found in account {account}."}
        group, campaign = found["entity"], found["campaign"]
        cid = str(campaign.get("Id"))
    else:
        found = find_entity(config, account, customer, "campaign", campaign_id)
        if not found:
            return {"error": f"Microsoft campaign '{campaign_id}' was not found in account {account}."}
        group, campaign, cid = None, found["entity"], campaign_id
    if str(campaign.get("CampaignType") or "") == "PerformanceMax" and action == "attach":
        return {"error": "Performance Max campaigns take audiences only as exclusions (action exclude)."}

    names = _all_names(config, account, customer)
    campaign_rows = _campaign_criteria(config, account, customer, cid)
    group_rows = _ad_group_criteria(config, account, customer, ad_group_id) if ad_group_id else []
    here = group_rows if ad_group_id else campaign_rows
    by_audience = {(str((r.get("Criterion") or {}).get("AudienceId")), is_negative(r)): r for r in here}

    adds: list[dict] = []
    updates: list[dict] = []
    deletes: list[str] = []
    rows: list[dict] = []
    warnings: list[str] = []
    level = "ad group" if ad_group_id else "campaign"
    for aid in ids:
        known = names.get(aid)
        if known is None:
            errors.append(f"Audience {aid} was not found in this account (search_microsoft_audiences lists them).")
            continue
        label = f"{known.get('Name')} ({_KIND.get(known.get('Type'), known.get('Type'))})"
        if action == "detach":
            matches = [r for (a, _neg), r in by_audience.items() if a == aid]
            if not matches:
                errors.append(f"{label} is not attached to this {level}.")
                continue
            deletes += [str(r.get("Id")) for r in matches]
            rows.append({"audience": label, "change": "removed" + (" (exclusion)" if is_negative(matches[0]) else "")})
            continue
        negative = action == "exclude"
        if (aid, not negative) in by_audience:
            errors.append(f"{label} is already {'attached' if negative else 'excluded'} on this {level}; detach it first.")
            continue
        current = by_audience.get((aid, negative))
        if negative:
            if current:
                warnings.append(f"{label} is already excluded; left out.")
                continue
            adds.append({"Type": f"Negative{'AdGroup' if ad_group_id else 'Campaign'}Criterion",
                         **({"AdGroupId": ad_group_id} if ad_group_id else {"CampaignId": cid}),
                         "Criterion": {"Type": "AudienceCriterion", "AudienceId": aid}})
            rows.append({"audience": label, "change": "excluded"})
            continue
        if known.get("Type") in ("Custom", "Product") and str(campaign.get("CampaignType")) == "Search":
            warnings.append(f"{label}: check that Microsoft supports this audience type on Search campaigns "
                            f"(supported: {', '.join(known.get('SupportedCampaignTypes') or []) or 'not stated'}).")
        if current:
            before = float((current.get("CriterionBid") or {}).get("Multiplier") or 0)
            if before == pct:
                warnings.append(f"{label} is already attached with this adjustment; left out.")
                continue
            try:
                check_bid_increase(1 + before / 100, 1 + pct / 100, config.safety)
            except SafetyViolation as exc:
                errors.append(f"{label}: {exc}")
                continue
            updates.append({"Type": f"Biddable{'AdGroup' if ad_group_id else 'Campaign'}Criterion", "Id": str(current.get("Id")),
                            **({"AdGroupId": ad_group_id} if ad_group_id else {"CampaignId": cid}),
                            "CriterionBid": {"Type": "BidMultiplier", "Multiplier": pct}})
            rows.append({"audience": label, "change": f"bid adjustment {before:+g}% → {pct:+g}%"})
            continue
        adds.append({"Type": f"Biddable{'AdGroup' if ad_group_id else 'Campaign'}Criterion",
                     **({"AdGroupId": ad_group_id} if ad_group_id else {"CampaignId": cid}),
                     "Criterion": {"Type": "AudienceCriterion", "AudienceId": aid},
                     "CriterionBid": {"Type": "BidMultiplier", "Multiplier": pct}})
        rows.append({"audience": label, "change": f"attached, bid adjustment {pct:+g}%"})
        size = _size(known.get("SearchSize"))
        if known.get("Type") == "RemarketingList" and (size is None or size < SERVE_FROM):
            warnings.append(f"{label} has {size if size is not None else 'no'} members yet; it serves from {SERVE_FROM:,}.")

    biddable_adds = [a for a in adds if a["Type"].startswith("Biddable")]
    if biddable_adds and ad_group_id and any(not is_negative(r) for r in campaign_rows):
        errors.append("The campaign already has audiences attached, and Microsoft does not allow them at both "
                      "levels; attach these on the campaign, or detach the campaign's first.")
    if biddable_adds and campaign_id:
        groups_with = []
        from adloop.microsoft_ads.read import _ad_groups

        for g in _ad_groups(config, account, customer, cid):
            if any(not is_negative(r) for r in _ad_group_criteria(config, account, customer, str(g.get("Id")))):
                groups_with.append(g.get("Name"))
        if groups_with:
            errors.append(f"Ad group(s) {', '.join(map(str, groups_with))} have audiences attached, and Microsoft does "
                          "not allow them at both levels; attach on those ad groups, or detach theirs first.")
    if errors:
        return _validation_error(errors)

    mode_change = None
    current_mode = _audience_mode(group) if group is not None else None
    if mode and mode != current_mode:
        mode_change = {"from": current_mode, "to": mode}
        if mode == "target_and_bid":
            remaining = [r for r in group_rows if not is_negative(r) and str(r.get("Id")) not in deletes]
            if not remaining and not biddable_adds:
                return _validation_error([("Target and bid with no audience attached would stop the ad group's ads; "
                                          "attach an audience in the same draft.")])
            warnings.append("Target and bid: the ad group's ads will only reach people in the attached audiences.")
    if action == "detach" and current_mode == "target_and_bid" and not mode_change:
        remaining = [r for r in group_rows if not is_negative(r) and str(r.get("Id")) not in deletes]
        if not remaining:
            return _validation_error([("This ad group is on target and bid; detaching its last audience would stop "
                                      "its ads. Switch it to bid_only in the same draft (mode=bid_only).")])
    if not rows and not mode_change:
        return {"status": "NO_CHANGE", "message": "Nothing to change.", "details": warnings}
    if not mode_change and action == "attach" and current_mode != "target_and_bid" and ad_group_id:
        warnings.append("Bid only (Microsoft's default): everyone can still see the ads; the adjustment applies to "
                        "people in the audience. mode=target_and_bid limits the ads to them.")
    if campaign_id and action == "attach":
        warnings.append("On the campaign, the audiences apply to every ad group in it.")

    snapshot = _snapshot(campaign_rows, group_rows, current_mode)
    payload = {"campaign_id": cid, "ad_group_id": ad_group_id, "adds": adds, "updates": updates, "deletes": deletes,
               "before": snapshot}
    if mode_change:
        payload["settings"] = _mode_settings(group, mode == "target_and_bid")
    changes: dict[str, Any] = {"campaign_name": campaign.get("Name"), "audiences": rows}
    if group is not None:
        changes["ad_group_name"] = group.get("Name")
    if mode_change:
        changes["audience_mode"] = mode_change
    return _plan(
        ATTACH, "ad_group" if ad_group_id else "campaign", ad_group_id or cid, account, customer, changes, payload,
        warnings=warnings,
        double=bool(mode_change and mode_change["to"] == "target_and_bid"),
    )


def _snapshot(campaign_rows: list[dict], group_rows: list[dict], mode: str | None) -> dict:
    """What the dry run compares: each audience criterion with its bid, and the ad group's mode."""
    def key(r: dict) -> str:
        return str(r.get("Id")) + (":excluded" if is_negative(r) else f":{(r.get('CriterionBid') or {}).get('Multiplier')}")

    return {"campaign": sorted(key(r) for r in campaign_rows), "ad_group": sorted(key(r) for r in group_rows), "mode": mode}


def _snapshot_now(s: Step) -> dict:
    c = s.c
    campaign_rows = _campaign_criteria(s.config, s.account, s.customer, c["campaign_id"])
    group_rows = _ad_group_criteria(s.config, s.account, s.customer, c["ad_group_id"]) if c["ad_group_id"] else []
    group = s.entity("ad_group", c["ad_group_id"])["entity"] if c["ad_group_id"] else None
    return _snapshot(campaign_rows, group_rows, _audience_mode(group) if group is not None else None)


def _check_attach(s: Step) -> None:
    if not s.c["ad_group_id"]:
        s.entity("campaign", s.c["campaign_id"])
    if not _same(_snapshot_now(s), s.c["before"]):
        raise ValueError("The audiences or the audience setting changed since the draft; draft again.")


def _apply_attach(s: Step, progress: _Progress) -> dict:
    config, c = s.config, s.c
    group_level = bool(c["ad_group_id"])
    path = "AdGroupCriterions" if group_level else "CampaignCriterions"
    key = "AdGroupCriterions" if group_level else "CampaignCriterions"
    # Narrowing last: audiences go on before an ad group switches to target and bid,
    # and it switches back to bid only before its last audience comes off.
    turning_on = c.get("settings") and any(d.get("TargetAndBid") for d in c["settings"][0]["Details"]
                                           if d.get("CriterionTypeGroup") == "Audience")

    def set_mode():
        progress.step("Changing the audience setting", lambda: _call(
            config, c, "PUT", "AdGroups",
            {"CampaignId": c["campaign_id"], "AdGroups": [{"Id": c["ad_group_id"], "Settings": c["settings"]}]},
            "audience setting"))
        progress.done.append("changed the audience setting")

    if c.get("settings") and not turning_on:
        set_mode()
    if c["adds"]:
        progress.step("Attaching audiences", lambda: _call(config, c, "POST", path, {key: c["adds"], "CriterionType": "Audience"},
                                                           "audience attachment"))
        progress.done.append(f"added {len(c['adds'])} audience criterion(s)")
    if c["updates"]:
        progress.step("Updating bid adjustments", lambda: _call(config, c, "PUT", path, {key: c["updates"], "CriterionType": "Audience"},
                                                                "audience bid adjustment"))
        progress.done.append(f"updated {len(c['updates'])} bid adjustment(s)")
    if c["deletes"]:
        ids = [int(x) for x in c["deletes"]]
        body = ({"AdGroupCriterionIds": ids, "AdGroupId": int(c["ad_group_id"])} if group_level
                else {"CampaignCriterionIds": ids, "CampaignId": int(c["campaign_id"])})
        progress.step("Detaching audiences", lambda: _call(config, c, "DELETE", path, {**body, "CriterionType": "Audience"},
                                                           "audience removal"))
        progress.done.append(f"removed {len(c['deletes'])} audience criterion(s)")
    if turning_on:
        set_mode()
    return {"campaign_id": c["campaign_id"], "ad_group_id": c["ad_group_id"] or None, "added": len(c["adds"]),
            "updated": len(c["updates"]), "removed": len(c["deletes"]), "audience_mode_changed": bool(c.get("settings"))}


HANDLERS = {
    CREATE_LIST: Handler(_check_create_list, _apply_create_list),
    ATTACH: Handler(_check_attach, _apply_attach),
}
