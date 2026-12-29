"""Ask Google about an asset change before its preview is shown.

Google limits how many assets of one type a campaign, an ad group or an
account can carry (20 callouts per campaign, for example), and its help pages
do not state these limits. The API does, in the error it answers with. So the
drafts that create or link assets send their change with ``validate_only``
once, which changes nothing, and return Google's refusal instead of a preview
nobody could apply. The test run before the apply stays as it is.

Only a refusal of the change itself counts. When Google cannot be asked (no
connection, a quota, a missing permission), the preview comes as before and
the test run reports the problem.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig
    from adloop.safety.preview import ChangePlan

# Error families that say something about the account's access or about Google,
# not about the change.
_NOT_ABOUT_THE_CHANGE = frozenset({
    "authentication_error", "authorization_error", "database_error", "internal_error",
    "operation_access_denied_error", "quota_error",
})
_LEVELS = {"CUSTOMER": "account", "CAMPAIGN": "campaign", "AD_GROUP": "ad group"}
_NOUNS = {
    "BUSINESS_LOGO": "business logos",
    "BUSINESS_NAME": "business names",
    "CALL": "phone numbers",
    "CALLOUT": "callouts",
    "PRICE": "price lists",
    "PROMOTION": "promotions",
    "SITELINK": "sitelinks",
    "STRUCTURED_SNIPPET": "structured snippets",
}
# CALLOUT_CAMPAIGN_ASSETS_PER_CAMPAIGN -> callouts, campaign
_ASSET_LIMIT = re.compile(r"^(?P<kind>.+?)_(?P<level>CUSTOMER|CAMPAIGN|AD_GROUP)_ASSETS_PER_(?P=level)$")


def _errors(exc: Exception) -> list[tuple[str, object]]:
    """``(error family, protobuf error)`` for each error of a Google Ads refusal."""
    try:
        from google.ads.googleads.errors import GoogleAdsException
    except ImportError:
        return []
    if not isinstance(exc, GoogleAdsException) or not exc.failure:
        return []
    found = []
    for error in exc.failure.errors:
        raw = type(error).pb(error) if hasattr(type(error), "pb") else error
        found.append((raw.error_code.WhichOneof("error_code") or "", raw))
    return found


def _place_name(plan: ChangePlan, level: str, place_id: str) -> str:
    """What the user knows the full campaign or ad group by."""
    if level == "account":
        return "this account"
    key = level.replace(" ", "_")
    for place in plan.changes.get(f"{key}s") or []:
        if str(place.get(f"{key}_id")) == place_id and place.get(f"{key}_name"):
            return f"{level} '{place[f'{key}_name']}'"
    return f"{level} {place_id}" if place_id else f"this {level}"


def _limit_reached(error: object) -> tuple[str, str, int, str] | None:
    """``(asset type, level, limit, id of the place)``, or None when the error names no limit we can put in words."""
    if not error.HasField("details") or not error.details.HasField("resource_count_details"):
        return None
    details = error.details.resource_count_details
    kind = details.DESCRIPTOR.fields_by_name["limit_type"].enum_type.values_by_number.get(details.limit_type)
    match = _ASSET_LIMIT.match(kind.name if kind else "")
    if not match or not details.limit:
        return None
    return match["kind"], match["level"], details.limit, details.enclosing_id


def _linked_now(
    config: AdLoopConfig, customer_id: str, kind: str, level: str, place_ids: list[str]
) -> Counter | None:
    """How many links of the type each place has, read from the account; None when that could not be read.

    The error carries a count too, but Google counts the links of the refused
    request in it: 21 callouts for an empty campaign come back as "20 exist".
    """
    from adloop.ads.gaql import execute_query

    if kind not in _NOUNS or not all(place_id.isdigit() for place_id in place_ids):
        return None
    resource, place = f"{level.lower()}_asset", f"{level.lower()}.id"
    query = (
        f"SELECT {place}, {resource}.resource_name FROM {resource} "
        f"WHERE {resource}.field_type = '{kind}' AND {resource}.status != 'REMOVED'"
    )
    if level != "CUSTOMER":
        query += f" AND {place} IN ({', '.join(place_ids)})"
    try:
        return Counter(str(row.get(place)) for row in execute_query(config, customer_id, query))
    except Exception:  # noqa: BLE001 - the limit is worth saying without the count
        return None


def _limit_texts(config: AdLoopConfig, plan: ChangePlan, errors: list[tuple[str, object]]) -> list[str]:
    """Each limit the change runs into, with what the place has now and what still fits."""
    reached: dict[tuple[str, str, int], list[str]] = {}
    for _, error in errors:
        if found := _limit_reached(error):
            places = reached.setdefault(found[:3], [])
            if found[3] not in places:
                places.append(found[3])
    texts = []
    for (kind, level, limit), place_ids in reached.items():
        noun = _NOUNS.get(kind, f"{kind.lower().replace('_', ' ')} assets")
        linked = _linked_now(config, plan.customer_id, kind, level, place_ids)
        make_room = (
            "remove a link the user no longer wants first (remove_entity with "
            f'entity_type="{level.lower()}_asset")'
        )
        for place_id in place_ids:
            name = _place_name(plan, _LEVELS[level], place_id)
            rule = f"Google allows at most {limit} {noun} per {_LEVELS[level]}"
            if linked is None:
                texts.append(f"{rule}, and with this change {name} would have more. Add fewer, or {make_room}.")
                continue
            count = sum(linked.values()) if level == "CUSTOMER" else linked[place_id]
            room = limit - count
            if room <= 0:
                texts.append(f"{rule}; {name} has {count}. To make room, {make_room}.")
            else:
                advice = f"Add fewer, or {make_room}." if count else "Add fewer."
                texts.append(f"{rule}; {name} has {count}, so {room} more {'fits' if room == 1 else 'fit'}. {advice}")
    return texts


def refused_by_google(config: AdLoopConfig, plan: ChangePlan) -> dict | None:
    """Google's refusal of *plan* as the answer to its draft, or None to go on."""
    from adloop.ads import write
    from adloop.ads.policy import policy_findings, refusal_fields

    try:
        write._validate_with_google(config, plan)
        return None
    except Exception as exc:  # noqa: BLE001 - whatever went wrong, the draft itself is fine
        errors = _errors(exc)
        if not errors or any(family in _NOT_ABOUT_THE_CHANGE for family, _ in errors):
            return None
        limits = _limit_texts(config, plan, errors)
        plan.policy_refusal = policy_findings(exc)
        return {
            "error": "Google refuses this change, so there is no preview. Nothing was changed.",
            "details": limits or [write._extract_error_message(exc)],
            **refusal_fields(plan),
        }
