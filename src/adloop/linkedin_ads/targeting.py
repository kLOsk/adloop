"""Readable LinkedIn campaign targeting.

A campaign's ``targetingCriteria`` is an AND of OR groups, each keyed by a
facet URN (``urn:li:adTargetingFacet:jobFunctions``) with value URNs
(``urn:li:function:18``), plus an optional exclude block. LinkedIn's
``adTargetingEntities?q=urns`` finder names any of those values in one
call, whatever the facet (places, functions, industries, company sizes,
languages, skills, companies, ...), so one lookup serves every campaign.
Names of public taxonomy are cached per process, names an ad account gave
(matched audiences) per account owner; a value LinkedIn does not name keeps
its URN.
"""

from __future__ import annotations

import re
import threading
from typing import TYPE_CHECKING, Any

from adloop.linkedin_ads.client import li_get, restli_list, urn_id

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

_FACET_LABELS = {
    "locations": "Locations",
    "profileLocations": "Profile locations",
    "ipLocations": "IP locations",
    "interfaceLocales": "Profile language",
    "jobFunctions": "Job functions",
    "seniorities": "Seniorities",
    "titles": "Job titles",
    "titlesPast": "Past job titles",
    "skills": "Skills",
    "industries": "Industries",
    "staffCountRanges": "Company size",
    "employers": "Companies",
    "employersPast": "Past companies",
    "followedCompanies": "Company followers",
    "revenue": "Company revenue",
    "growthRate": "Company growth rate",
    "companyCategory": "Company category",
    "degrees": "Degrees",
    "fieldsOfStudy": "Fields of study",
    "schools": "Schools",
    "groups": "Member groups",
    "memberBehaviors": "Member traits",
    "interests": "Member interests",
    "yearsOfExperienceRanges": "Years of experience",
    "ageRanges": "Member age",
    "genders": "Member gender",
    "audienceMatchingSegments": "Matched audiences",
    "dynamicSegments": "Predictive and dynamic audiences",
}
# Facets that only say where and in which language: a campaign targeting
# nothing else reaches every LinkedIn member there.
_PLACE_FACETS = {"locations", "profileLocations", "ipLocations", "interfaceLocales"}
_BATCH = 50
_MAX_CACHED = 20_000

# Value URNs whose name is the same for everyone. Any other kind is taken for
# account data, like urn:li:adSegment, and never crosses tenants.
_PUBLIC_KINDS = frozenset({
    "geo", "country", "region", "locale", "function", "seniority", "title", "skill", "industry",
    "staffCountRange", "organization", "company", "revenue", "growthRate", "companyCategory", "degree",
    "fieldOfStudy", "school", "group", "memberBehavior", "interest", "yearsOfExperienceRange", "ageRange",
    "gender",
})

_names: dict[str, str] = {}
_lock = threading.Lock()


def _cache_key(value: str) -> str:
    from adloop.runtime import current_tenant

    parts = value.split(":")
    public = len(parts) > 3 and parts[2] in _PUBLIC_KINDS
    return value if public else f"{current_tenant()}|{value}"


def remember_names(names: dict[str, str]) -> None:
    with _lock:
        _names.update({_cache_key(urn): name for urn, name in names.items() if name})


def reset_name_cache() -> None:
    with _lock:
        _names.clear()


def facet_name(facet_urn: str) -> str:
    return urn_id(facet_urn)


def facet_label(facet_urn: str) -> str:
    name = facet_name(facet_urn)
    if name in _FACET_LABELS:
        return _FACET_LABELS[name]
    words = re.sub(r"(?<!^)(?=[A-Z])", " ", name).lower()
    return words[:1].upper() + words[1:]


def _segment_name(config: AdLoopConfig, value: str) -> str:
    """Matched audiences (adSegment) are account data, not taxonomy: one GET each."""
    try:
        payload = li_get(config, f"adSegments/{urn_id(value)}")
    except Exception:  # noqa: BLE001: a name is a convenience
        return ""
    return str(payload.get("name") or "")


def resolve_values(config: AdLoopConfig, values: list[str]) -> tuple[dict[str, str], str | None]:
    """Names for targeting value URNs, and a note when a lookup failed."""
    with _lock:
        if len(_names) > _MAX_CACHED:
            _names.clear()
        missing = [v for v in dict.fromkeys(values) if v and _cache_key(v) not in _names]
    note = None
    found: dict[str, str] = {}
    for start in range(0, len(missing), _BATCH):
        chunk = missing[start:start + _BATCH]
        try:
            payload = li_get(config, "adTargetingEntities", {"q": "urns", "urns": restli_list(chunk)})
        except Exception as exc:  # noqa: BLE001: the targeting still shows, with URNs
            note = f"Some targeting names could not be looked up ({str(exc)[:120]}); their LinkedIn ids are shown instead."
            break
        for e in payload.get("elements") or []:
            if isinstance(e, dict) and e.get("urn") and e.get("name"):
                found.setdefault(str(e["urn"]), str(e["name"]))
    for value in missing:
        if value not in found and value.startswith("urn:li:adSegment:"):
            name = _segment_name(config, value)
            if name:
                found[value] = name
    remember_names(found)
    with _lock:
        return {v: _names.get(_cache_key(v), "") for v in values}, note


def _groups(criteria: Any) -> tuple[list[dict[str, list[str]]], dict[str, list[str]]]:
    """(include AND groups, exclude facets) as plain facet → values maps."""
    criteria = criteria if isinstance(criteria, dict) else {}
    include = []
    for clause in ((criteria.get("include") or {}).get("and") or []):
        ors = clause.get("or") if isinstance(clause, dict) else None
        if isinstance(ors, dict):
            include.append({str(k): [str(v) for v in vs or []] for k, vs in ors.items()})
    exclude: dict[str, list[str]] = {}
    ors = (criteria.get("exclude") or {}).get("or")
    if isinstance(ors, dict):
        exclude = {str(k): [str(v) for v in vs or []] for k, vs in ors.items()}
    return include, exclude


def _all_values(include: list[dict[str, list[str]]], exclude: dict[str, list[str]]) -> list[str]:
    values = [v for group in include for vs in group.values() for v in vs]
    values += [v for vs in exclude.values() for v in vs]
    return values


def _named(values: list[str], names: dict[str, str]) -> list[dict]:
    return [{"urn": v, "name": names.get(v) or None} for v in values]


def _text(values: list[str], names: dict[str, str]) -> str:
    return ", ".join(names.get(v) or v for v in values)


def describe(include: list[dict[str, list[str]]], exclude: dict[str, list[str]], names: dict[str, str]) -> str:
    """One sentence: facets inside a group are OR, groups are AND."""
    parts = []
    for group in include:
        pieces = [f"{facet_label(f)}: {_text(vs, names)}" for f, vs in group.items()]
        parts.append(pieces[0] if len(pieces) == 1 else "(" + " OR ".join(pieces) + ")")
    text = " AND ".join(parts) if parts else "No targeting criteria"
    if exclude:
        text += "; excluding " + "; ".join(f"{facet_label(f)}: {_text(vs, names)}" for f, vs in exclude.items())
    return text + "."


def _signature(include: list[dict[str, list[str]]], exclude: dict[str, list[str]]) -> tuple:
    return (
        tuple(sorted(tuple(sorted((f, tuple(sorted(vs))) for f, vs in g.items())) for g in include)),
        tuple(sorted((f, tuple(sorted(vs))) for f, vs in exclude.items())),
    )


def get_linkedin_targeting(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    campaign_id: str = "",
    campaign_group_id: str = "",
    include_archived: bool = False,
) -> dict:
    from adloop.linkedin_ads.read import (
        _ALL_CAMPAIGN_STATUSES, _ALL_GROUP_STATUSES, _CAMPAIGN_STATUSES, _campaigns, _groups as _campaign_groups,
        account_meta,
    )

    meta = account_meta(config, ad_account_id)
    account = meta["ad_account_id"]
    statuses = _ALL_CAMPAIGN_STATUSES if include_archived or campaign_id else _CAMPAIGN_STATUSES
    campaigns = _campaigns(config, account, statuses, urn_id(campaign_group_id) if campaign_group_id else "")
    if campaign_id:
        wanted = urn_id(campaign_id.strip())
        campaigns = [c for c in campaigns if str(c.get("id")) == wanted]
        if not campaigns:
            raise ValueError(f"Campaign {wanted} is not in ad account {account} (see get_linkedin_campaigns).")
    group_names = {str(g.get("id")): g.get("name") for g in _campaign_groups(config, account, _ALL_GROUP_STATUSES)}

    parsed = [(c, *_groups(c.get("targetingCriteria"))) for c in campaigns]
    names, note = resolve_values(config, [v for _, inc, exc in parsed for v in _all_values(inc, exc)])

    rows = []
    for c, include, exclude in parsed:
        group_id = urn_id(c.get("campaignGroup"))
        rows.append({
            "campaign_id": str(c.get("id")),
            "name": c.get("name"),
            "status": c.get("status"),
            "campaign_group_id": group_id,
            "campaign_group_name": group_names.get(group_id),
            "summary": describe(include, exclude, names),
            "include": [
                [{"facet": facet_name(f), "label": facet_label(f), "values": _named(vs, names)} for f, vs in g.items()]
                for g in include
            ],
            "exclude": [{"facet": facet_name(f), "label": facet_label(f), "values": _named(vs, names)}
                        for f, vs in exclude.items()],
            "audience_expansion": c.get("audienceExpansionEnabled"),
            "linkedin_audience_network": c.get("offsiteDeliveryEnabled"),
            "_signature": _signature(include, exclude),
            "_facets": {facet_name(f) for g in include for f in g},
        })

    insights: list[str] = []
    live = [r for r in rows if r["status"] in ("ACTIVE", "PAUSED", "DRAFT")]
    broad = [r for r in live if r["_facets"] and r["_facets"] <= _PLACE_FACETS]
    if broad:
        insights.append(
            f"{len(broad)} campaign(s) target only places and languages, so they reach every LinkedIn member there: "
            + ", ".join(str(r["name"]) for r in broad[:5]) + "."
        )
    same: dict[tuple, list[dict]] = {}
    for r in (r for r in live if r["status"] == "ACTIVE"):
        same.setdefault(r["_signature"], []).append(r)
    for twins in same.values():
        if len(twins) > 1:
            insights.append(
                "These active campaigns target exactly the same audience and bid against each other in LinkedIn's "
                "auction: " + ", ".join(str(r["name"]) for r in twins[:5]) + "."
            )
    widened = [r for r in live if r["status"] == "ACTIVE" and (r["audience_expansion"] or r["linkedin_audience_network"])]
    if widened:
        insights.append(
            f"{len(widened)} active campaign(s) reach beyond this targeting (audience expansion or the LinkedIn "
            "Audience Network): " + ", ".join(str(r["name"]) for r in widened[:5]) + "."
        )
    matched = [r for r in live if r["_facets"] & {"audienceMatchingSegments", "dynamicSegments"}]
    if matched:
        insights.append(
            f"{len(matched)} campaign(s) use matched or predictive audiences; their size and match rate are in "
            "Campaign Manager under Audiences."
        )
    for r in rows:
        del r["_signature"], r["_facets"]

    result: dict[str, Any] = {
        "ad_account_id": account,
        "campaigns": rows,
        "total": len(rows),
        "insights": insights,
        "note": (
            "Values inside one include group are OR (any of them), groups are AND (all of them); a member who "
            "matches any exclude value is left out."
        ),
    }
    if note:
        result["notes"] = [note]
    return result
