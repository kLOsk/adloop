"""LinkedIn conversion tracking audit: Insight Tag, conversions, campaign links.

Reads, all with r_ads / r_ads_reporting:

- ``insightTags?q=account``: the account's Insight Tag (partner id) and
  ``insightTagDomains?q=account``: the sites it was seen on, with the last
  time LinkedIn received it there.
- ``conversions?q=account``: conversion rules with method (Insight Tag URL
  rule, event, Conversions API), attribution windows, value, the campaigns
  each is attached to and ``lastCallbackAt`` (the last event LinkedIn got).
- ``adAnalytics`` pivoted by CONVERSION and by CAMPAIGN: what each
  conversion was credited with, and which campaigns spent in the window.

A conversion only counts for a campaign it is attached to, so the most
common gap is a spending campaign without one.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from adloop.linkedin_ads.client import li_get, restli_list, urn, urn_id

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

_METHODS = {
    "INSIGHT_TAG_URL_MATCH_RULES": "Insight Tag, page URL rule",
    "INSIGHT_TAG_EVENT_SPECIFIC": "Insight Tag, event on the page",
    "CONVERSIONS_API": "Conversions API (server)",
}
# Objectives that are judged on what happens on the website.
_SITE_OBJECTIVES = {"WEBSITE_CONVERSION", "WEBSITE_VISIT", None, ""}
_STALE_DAYS = 7
_PAGE = 100


def _ms(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _day(moment: datetime | None) -> str | None:
    return moment.date().isoformat() if moment else None


def _by_account(config: AdLoopConfig, path: str, account: str) -> list[dict]:
    """Every element of a ``q=account`` finder (start/count paging)."""
    elements: list[dict] = []
    start = 0
    for _ in range(20):
        payload = li_get(config, path, {
            "q": "account", "account": quote(urn("sponsoredAccount", account), safe=""),
            "start": start, "count": _PAGE,
        })
        batch = [e for e in payload.get("elements") or [] if isinstance(e, dict)]
        elements.extend(batch)
        if len(batch) < _PAGE:
            break
        start += _PAGE
    return elements


def _url_rules(expression: Any) -> str | None:
    """``[[rule, rule], [rule]]``: inner lists AND, outer list OR."""
    if not isinstance(expression, list) or not expression:
        return None
    alternatives = []
    for group in expression:
        rules = [f"URL {str(r.get('matchType', '')).lower().replace('_', ' ')} {r.get('matchValue')}"
                 for r in group or [] if isinstance(r, dict)]
        if rules:
            alternatives.append(" and ".join(rules))
    return " OR ".join(alternatives) or None


def _credited(config: AdLoopConfig, account: str, start: date, end: date) -> dict[str, dict]:
    from adloop.linkedin_ads.read import _restli_date

    payload = li_get(config, "adAnalytics", {
        "q": "analytics",
        "pivot": "CONVERSION",
        "timeGranularity": "ALL",
        "dateRange": f"(start:{_restli_date(start)},end:{_restli_date(end)})",
        "accounts": restli_list([urn("sponsoredAccount", account)]),
        "fields": "pivotValues,externalWebsiteConversions,externalWebsitePostClickConversions,"
                  "externalWebsitePostViewConversions,conversionValueInLocalCurrency",
    })
    out = {}
    for e in payload.get("elements") or []:
        if not isinstance(e, dict):
            continue
        cid = urn_id(next(iter(e.get("pivotValues") or []), ""))
        value = e.get("conversionValueInLocalCurrency")
        out[cid] = {
            "conversions": round(float(e.get("externalWebsiteConversions") or 0), 2),
            "post_click": round(float(e.get("externalWebsitePostClickConversions") or 0), 2),
            "post_view": round(float(e.get("externalWebsitePostViewConversions") or 0), 2),
            "value": round(float(value), 2) if value not in (None, "") else None,
        }
    return out


def get_linkedin_conversion_setup(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
) -> dict:
    from adloop.linkedin_ads.read import (
        _ALL_CAMPAIGN_STATUSES, _campaigns, _money, account_meta, analytics, report_window,
    )

    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    currency = meta["currency"]
    start, end = report_window(date_range_start, date_range_end)
    now = datetime.now(timezone.utc)
    stale_before = now - timedelta(days=_STALE_DAYS)

    tags = _by_account(config, "insightTags", account)
    domains = _by_account(config, "insightTagDomains", account)
    conversions = _by_account(config, "conversions", account)
    credited = _credited(config, account, start, end)
    campaigns = {str(c.get("id")): c for c in _campaigns(config, account, _ALL_CAMPAIGN_STATUSES)}
    spend = {
        urn_id(next(iter(e.get("pivotValues") or []), "")): round(float(e.get("costInLocalCurrency") or 0), 2)
        for e in analytics(config, account=account, pivot="CAMPAIGN", start=start, end=end)
    }

    def campaign_ref(cid: str) -> dict:
        c = campaigns.get(cid) or {}
        return {"campaign_id": cid, "name": c.get("name"), "status": c.get("status")}

    tag_rows = [{
        "insight_tag_id": str(t.get("id")),
        "first_party_cookie": t.get("firstPartyTrackingEnabled"),
    } for t in tags]
    domain_rows = []
    for d in domains:
        seen = _ms(d.get("lastCallbackAt"))
        domain_rows.append({
            "domain": d.get("domainName"),
            "last_seen": _day(seen),
            "blocked": bool(d.get("blocked")),
            "_seen": seen,
        })

    rows = []
    for c in conversions:
        cid = str(c.get("id"))
        fired = _ms(c.get("lastCallbackAt"))
        attached = [urn_id(x) for x in c.get("campaigns") or []]
        method = str(c.get("conversionMethod") or "")
        rows.append({
            "conversion_id": cid,
            "name": c.get("name"),
            "type": c.get("type"),
            "enabled": bool(c.get("enabled")),
            "method": method or None,
            "method_label": _METHODS.get(method, method.replace("_", " ").lower() or None),
            "url_rule": _url_rules(c.get("urlMatchRuleExpression")),
            "attribution": c.get("attributionType"),
            "post_click_window_days": c.get("postClickAttributionWindowSize"),
            "view_through_window_days": c.get("viewThroughAttributionWindowSize"),
            "value_type": c.get("valueType"),
            "value": _money(c.get("value")),
            "last_recorded": _day(fired),
            "campaigns": [campaign_ref(x) for x in attached],
            "credited_in_window": credited.get(cid, {"conversions": 0.0, "post_click": 0.0, "post_view": 0.0,
                                                     "value": None}),
            "_fired": fired,
        })

    insights: list[str] = []
    if not tags:
        insights.append(
            "The account has no Insight Tag, so LinkedIn cannot see website visits or conversions. Create it in "
            "Campaign Manager and add it to every page of the site."
        )
    elif not domain_rows:
        insights.append("The Insight Tag exists but LinkedIn has never received it from a website: it is not on the site yet.")
    else:
        quiet = [d for d in domain_rows if not d["_seen"] or d["_seen"] < stale_before]
        if quiet and len(quiet) == len(domain_rows):
            insights.append(
                f"LinkedIn has not received the Insight Tag from any site in the last {_STALE_DAYS} days (last: "
                + ", ".join(f"{d['domain']} {d['last_seen'] or 'never'}" for d in quiet[:5])
                + "). Check that the tag is still on the pages and allowed by the consent banner."
            )
        elif quiet:
            insights.append(
                f"No Insight Tag from {', '.join(str(d['domain']) for d in quiet[:5])} in the last {_STALE_DAYS} days; "
                "the other domains still send it."
            )
        blocked = [d for d in domain_rows if d["blocked"]]
        if blocked:
            insights.append("LinkedIn blocks the Insight Tag on: " + ", ".join(str(d["domain"]) for d in blocked) + ".")

    if not rows:
        insights.append(
            "No conversions are defined, so LinkedIn reports clicks but no results from the website. Create one "
            "per goal (sign-up, purchase, lead) in Campaign Manager and attach it to the campaigns."
        )
    enabled = [r for r in rows if r["enabled"]]
    off = [r for r in rows if not r["enabled"]]
    if off:
        insights.append(f"{len(off)} conversion(s) are switched off and record nothing: "
                        + ", ".join(str(r["name"]) for r in off[:5]) + ".")
    never = [r for r in enabled if not r["_fired"]]
    if never:
        insights.append(
            f"{len(never)} conversion(s) have never been recorded: " + ", ".join(str(r["name"]) for r in never[:5])
            + ". Check the URL rule or event against the site."
        )
    old = [r for r in enabled if r["_fired"] and r["_fired"] < now - timedelta(days=30)]
    if old:
        insights.append(
            f"{len(old)} conversion(s) were last recorded more than 30 days ago: "
            + ", ".join(f"{r['name']} ({r['last_recorded']})" for r in old[:5]) + "."
        )
    loose = [r for r in enabled if not r["campaigns"]]
    if loose:
        insights.append(
            f"{len(loose)} conversion(s) are attached to no campaign, so no ad can get credit for them: "
            + ", ".join(str(r["name"]) for r in loose[:5]) + "."
        )
    window_start = datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc)
    uncredited = [r for r in enabled if r["campaigns"] and r["_fired"] and r["_fired"] >= window_start
                  and not r["credited_in_window"]["conversions"]]
    if uncredited:
        insights.append(
            "The site sends " + ", ".join(str(r["name"]) for r in uncredited[:5])
            + " (recorded in this window), but LinkedIn credited none of them to the ads: no recorded conversion "
            "followed a click on or view of an ad within the attribution window. The tracking reaches LinkedIn."
        )

    tracked = {cid for r in enabled for cid in (c["campaign_id"] for c in r["campaigns"])}
    untracked = [
        (cid, amount) for cid, amount in spend.items()
        if amount > 0 and cid not in tracked
        and (campaigns.get(cid) or {}).get("objectiveType") in _SITE_OBJECTIVES
    ]
    if untracked and rows:
        insights.append(
            f"{len(untracked)} campaign(s) spent {round(sum(a for _, a in untracked), 2)} {currency} in this window "
            "with no enabled conversion attached: "
            + ", ".join(str((campaigns.get(cid) or {}).get("name") or cid) for cid, _ in untracked[:5])
            + ". Attach the conversions to them in Campaign Manager."
        )
    total_credited = sum(r["credited_in_window"]["conversions"] for r in rows)
    post_view = sum(r["credited_in_window"]["post_view"] for r in rows)
    if post_view:
        insights.append(
            f"{round(post_view, 2)} of {round(total_credited, 2)} credited conversions are view-through: people who "
            "saw an ad without clicking and converted later. Weigh them lower than post-click conversions."
        )

    for d in domain_rows:
        del d["_seen"]
    for r in rows:
        del r["_fired"]
    return {
        "ad_account_id": account,
        "date_range": {"start": start.isoformat(), "end": end.isoformat(), "time_zone": "UTC"},
        "currency": currency,
        "insight_tags": tag_rows,
        "tag_domains": domain_rows,
        "conversions": rows,
        "campaigns_without_conversion": [dict(campaign_ref(cid), spend=amount) for cid, amount in untracked],
        "insights": insights,
        "note": (
            "last_seen and last_recorded are the last time LinkedIn received the tag or the event from the site, "
            "from any visitor; credited_in_window counts only conversions LinkedIn attributes to the ads. "
            "Where the site loads the tag only after consent, visitors who decline are not counted."
        ),
    }
