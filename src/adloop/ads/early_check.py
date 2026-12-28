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


def _limit_reached(plan: ChangePlan, error: object) -> str:
    """The limit in words, or "" when the error does not carry one we can name."""
    if not error.HasField("details") or not error.details.HasField("resource_count_details"):
        return ""
    details = error.details.resource_count_details
    kind = details.DESCRIPTOR.fields_by_name["limit_type"].enum_type.values_by_number.get(details.limit_type)
    match = _ASSET_LIMIT.match(kind.name if kind else "")
    if not match or not details.limit:
        return ""
    noun = _NOUNS.get(match["kind"], f"{match['kind'].lower().replace('_', ' ')} assets")
    level = _LEVELS[match["level"]]
    text = f"Google allows at most {details.limit} {noun} per {level}"
    if details.existing_count:
        text += f"; {_place_name(plan, level, details.enclosing_id)} has {details.existing_count}"
    return (
        f"{text}. To make room, remove a link the user no longer wants first (remove_entity with "
        f"entity_type=\"{match['level'].lower()}_asset\"), or add fewer."
    )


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
        limits = list(dict.fromkeys(text for _, error in errors if (text := _limit_reached(plan, error))))
        plan.policy_refusal = policy_findings(exc)
        return {
            "error": "Google refuses this change, so there is no preview. Nothing was changed.",
            "details": limits or [write._extract_error_message(exc)],
            **refusal_fields(plan),
        }
