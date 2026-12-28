"""Policy findings of Google Ads: say what Google refused, and ask for an exception.

Google checks an ad or a keyword when it is sent, in a test run too, and
refuses it with a list of findings:

- keywords: ``PolicyViolationError`` with ``policy_violation_details``. Google
  marks each finding as open to an exception or not (``is_exemptible``).
- ads: ``PolicyFindingError`` with ``policy_finding_details``, one entry per
  topic. Google does not say in advance which topics accept an exception.

An exception is asked for by sending the same change again with exactly the
findings Google reported
(https://developers.google.com/google-ads/api/docs/policy-exemption/overview).
That submits it for review. Google then saves the ad or keyword but does not
show it unless a review, a policy change or a certificate allows it.

``draft_policy_exception`` therefore takes no free text and no list of
policies: only a plan Google has refused, and only what it was refused for.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig
    from adloop.safety.preview import ChangePlan

# Its own name on safety.blocked_operations, next to the operation it repeats.
BLOCK_NAME = "request_policy_exception"
_KEYWORDS = "add_keywords"
_ADS = frozenset({"create_responsive_search_ad", "update_responsive_search_ad"})

_LIMITS = {
    "country_constraint_list": "not allowed in some countries",
    "reseller_constraint": "limited to resellers and informational sites",
    "certificate_missing_in_country_list": "a Google certificate is missing",
    "certificate_domain_mismatch_in_country_list": "the Google certificate is for another website",
}
_REVIEW_WARNING = (
    "This asks Google to review something its check refused. Only apply it if the text follows the "
    "policy named here; if it does not, change the text instead."
)
_SAVED_WARNING = (
    "Google saves it but does not show it at first. It can start to show after a review, or once a "
    "required Google certificate is in place; Google can also keep it disapproved."
)
_AD_WARNING = (
    "Google does not say in advance which findings accept an exception. The test run shows it: a finding "
    "that stays has to be fixed in the text or on the page."
)


def _raw(message: object) -> object:
    return type(message).pb(message) if hasattr(type(message), "pb") else message


def _enum_name(message: object, field: str) -> str:
    value = message.DESCRIPTOR.fields_by_name[field].enum_type.values_by_number.get(getattr(message, field))
    return value.name if value else ""


def _evidence(entry: object) -> list[str]:
    """The words, addresses and problems Google names for a topic."""
    found: list[str] = []
    for evidence in entry.evidences:
        kind = evidence.WhichOneof("value")
        if kind == "text_list":
            found += evidence.text_list.texts
        elif kind == "website_list":
            found += evidence.website_list.websites
        elif kind == "destination_text_list":
            found += evidence.destination_text_list.destination_texts
        elif kind == "language_code":
            found.append(evidence.language_code)
        elif kind == "destination_not_working":
            page = evidence.destination_not_working
            code = page.http_error_code if page.WhichOneof("reason") == "http_error_code" else 0
            found.append(page.expanded_url + (f" (HTTP {code})" if code else ""))
    return list(dict.fromkeys(text for text in found if text))


def findings_of(error: object) -> list[dict]:
    """The policy findings one Google Ads error carries, in plain fields."""
    error = _raw(error)
    if not error.HasField("details"):
        return []
    details = error.details
    if details.HasField("policy_violation_details"):
        violation = details.policy_violation_details
        index = next(
            (e.index for e in error.location.field_path_elements
             if e.field_name == "operations" and e.HasField("index")), None,
        )
        finding = {
            "policy": violation.external_policy_name or violation.key.policy_name,
            "text": violation.key.violating_text,
            "description": violation.external_policy_description,
            "exception_possible": bool(violation.is_exemptible),
            "policy_name": violation.key.policy_name,
        }
        if index is not None:
            finding["operation_index"] = index
        return [finding]
    if details.HasField("policy_finding_details"):
        findings = []
        for entry in details.policy_finding_details.policy_topic_entries:
            finding = {"policy": entry.topic, "effect": _enum_name(entry, "type_")}
            if texts := _evidence(entry):
                finding["text"] = ", ".join(texts)
            if limits := [_LIMITS[kind] for c in entry.constraints if (kind := c.WhichOneof("value")) in _LIMITS]:
                finding["limits"] = list(dict.fromkeys(limits))
            findings.append(finding)
        return findings
    return []


def policy_findings(exc: Exception) -> list[dict]:
    """Every policy finding in a Google Ads exception; never raises."""
    try:
        return [finding for error in exc.failure.errors for finding in findings_of(error)]
    except Exception:  # noqa: BLE001 - the error itself is reported either way
        return []


def in_words(findings: list[dict]) -> str:
    """The findings in one line, for an error message and the change log."""
    parts = []
    for finding in findings:
        part = f"policy: {finding['policy']}"
        if finding.get("text"):
            part += f", text: {finding['text']}"
        if finding.get("limits"):
            part += f", {', '.join(finding['limits'])}"
        if "exception_possible" in finding:
            part += ", exception possible" if finding["exception_possible"] else ", no exception possible"
        parts.append(part)
    return "; ".join(parts)


def refusal_fields(plan: ChangePlan) -> dict:
    """What the answer to a refused test run or apply adds: the findings and the ways out."""
    findings = plan.policy_refusal
    if not findings:
        return {}
    shown = [{k: v for k, v in f.items() if k not in ("policy_name", "operation_index")} for f in findings]
    fix = (
        "Tell the user which policy and which words Google names, and offer to change them first. "
    )
    if plan.operation != _KEYWORDS and plan.operation not in _ADS:
        way = "AdLoop can ask for an exception only for new keywords and for responsive search ads."
        if plan.changes.get("keywords"):
            way += " Leave the refused keywords out here and add them with draft_keywords afterwards."
    elif any(f.get("exception_possible") is False for f in findings):
        way = "Google allows no exception for at least one of these, so that text has to change or go."
    else:
        way = (
            "Only if the user says that the text follows the policy: "
            f"draft_policy_exception(plan_id='{plan.plan_id}') asks Google for an exception."
        )
    return {"policy_findings": shown, "policy_next_step": fix + way}


def draft_policy_exception(config: AdLoopConfig, *, plan_id: str = "") -> dict:
    """Draft a refused change again, with a request for an exception: returns a PREVIEW."""
    from adloop.safety.guards import blocked_operation_error, store_draft
    from adloop.safety.preview import ChangePlan, get_plan

    if blocked := blocked_operation_error(BLOCK_NAME, config.safety):
        return blocked
    refused = get_plan(str(plan_id or "").strip())
    if refused is None:
        return {"error": f"No pending plan found with id '{plan_id}'. Draft the ad or keywords again and test them."}
    if blocked := blocked_operation_error(refused.operation, config.safety):
        return blocked
    findings = refused.policy_refusal
    if not findings:
        return {
            "error": "Google has not refused this plan for a policy reason",
            "details": [
                "An exception can only be asked for findings Google has reported for exactly this change. "
                f"Run confirm_and_apply(plan_id='{refused.plan_id}', dry_run=true) first."
            ],
        }
    if refused.operation != _KEYWORDS and refused.operation not in _ADS:
        return {
            "error": "An exception can only be asked for new keywords and for responsive search ads",
            "details": [refusal_fields(refused)["policy_next_step"]],
        }

    earlier = (refused.apply_only_payload or {}).get("policy_exemption") or {}
    rows = list(refused.changes.get("policy_exceptions") or [])
    warnings = [_REVIEW_WARNING, _SAVED_WARNING]
    if refused.operation == _KEYWORDS:
        fixed = [f for f in findings if not f.get("exception_possible")]
        if fixed:
            return {
                "error": "Google allows no exception for part of this change",
                "details": [
                    f"'{f.get('text') or f['policy']}' ({f['policy']}): change it or leave it out, and draft again."
                    for f in fixed
                ],
            }
        keywords = refused.changes.get("keywords") or []
        keys = list(earlier.get("keys") or [])
        for finding in findings:
            index = finding.get("operation_index", 0 if len(keywords) == 1 else None)
            if not isinstance(index, int) or not 0 <= index < len(keywords):
                return {
                    "error": "Google did not say which keyword it refused",
                    "details": ["Test the keywords one at a time, then ask for the exception."],
                }
            keys.append({
                "index": index, "policy_name": finding["policy_name"], "violating_text": finding.get("text") or "",
            })
            rows.append({"keyword": keywords[index].get("text") or "", **_row(finding)})
        exemption: dict = {"keys": _unique(keys)}
    else:
        exemption = {"topics": list(dict.fromkeys([*(earlier.get("topics") or []), *(f["policy"] for f in findings)]))}
        rows += [_row(f) for f in findings]
        warnings.append(_AD_WARNING)

    plan = ChangePlan(
        operation=refused.operation,
        entity_type=refused.entity_type,
        entity_id=refused.entity_id,
        customer_id=refused.customer_id,
        changes={"policy_exceptions": _unique(rows),
                 **{k: v for k, v in refused.changes.items() if k != "policy_exceptions"}},
        apply_only_payload={**(refused.apply_only_payload or {}), "policy_exemption": exemption},
        requires_double_confirm=True,
    )
    return store_draft(plan, warnings=warnings)


def _row(finding: dict) -> dict:
    row = {"policy": finding["policy"]}
    if finding.get("text"):
        row["text"] = finding["text"]
    if finding.get("limits"):
        row["limits"] = ", ".join(finding["limits"])
    return row


def _unique(items: list[dict]) -> list[dict]:
    out: list[dict] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def ask_for_keyword(client: object, operation: object, index: int, changes: dict) -> None:
    """Add the exception keys Google reported for this keyword to its operation."""
    for key in (changes.get("policy_exemption") or {}).get("keys") or []:
        if key["index"] == index:
            exempt = client.get_type("PolicyViolationKey")
            exempt.policy_name = key["policy_name"]
            exempt.violating_text = key["violating_text"]
            operation.exempt_policy_violation_keys.append(exempt)


def ask_for_ad(operation: object, changes: dict) -> None:
    """Add the topics Google reported for this ad to its operation."""
    if topics := (changes.get("policy_exemption") or {}).get("topics"):
        operation.policy_validation_parameter.ignorable_policy_topics.extend(topics)
