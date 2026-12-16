"""LinkedIn lead forms: list, create and edit the forms lead generation ads open.

Forms belong to the ad account (``owner.sponsoredAccount``). ``r_ads`` reads
them and ``rw_ads`` creates and edits them; the submitted leads need
LinkedIn's separate Lead Sync product and are not read here.

A form can be edited completely while no live ad uses it (LinkedIn's
pre-published state); once an ad that isn't a draft opens it, only the
headline, description, privacy policy, thank-you message and its link can
change, plus archiving. Every text is localized under the form's locale
(``de_DE``).
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from adloop.linkedin_ads.client import li_get, li_write, urn, urn_id
from adloop.linkedin_ads.read import account_meta
from adloop.linkedin_ads.write import _blocked, _store, _validation_error

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig
    from adloop.safety.preview import ChangePlan

OPERATIONS = ("linkedin_create_lead_form", "linkedin_update_lead_form")

# Friendly name → (LinkedIn predefined field, English label, German label).
# Predefined fields are filled from the member's profile and localized by
# LinkedIn, which is why they convert better than custom questions.
PREDEFINED = {
    "first_name": ("FIRST_NAME", "First name", "Vorname"),
    "last_name": ("LAST_NAME", "Last name", "Nachname"),
    "email": ("EMAIL", "Email address", "E-Mail-Adresse"),
    "work_email": ("WORK_EMAIL", "Work email", "Geschäftliche E-Mail"),
    "phone": ("PHONE_NUMBER", "Phone number", "Telefonnummer"),
    "work_phone": ("WORK_PHONE_NUMBER", "Work phone", "Geschäftliche Telefonnummer"),
    "company": ("COMPANY_NAME", "Company name", "Unternehmen"),
    "job_title": ("JOB_TITLE", "Job title", "Position"),
    "job_function": ("JOB_FUNCTION", "Job function", "Tätigkeitsbereich"),
    "seniority": ("SENIORITY", "Seniority", "Karrierestufe"),
    "company_size": ("COMPANY_SIZE", "Company size", "Unternehmensgröße"),
    "industry": ("INDUSTRY", "Industry", "Branche"),
    "country": ("COUNTRY", "Country", "Land"),
    "city": ("CITY", "City", "Stadt"),
    "state": ("STATE", "State", "Bundesland"),
    "zip_code": ("ZIP_CODE", "Postal code", "Postleitzahl"),
    "linkedin_profile": ("LINKEDIN_PROFILE_LINK", "LinkedIn profile", "LinkedIn-Profil"),
}
MAX_QUESTIONS = 12
HEADLINE_MAX = 60
DESCRIPTION_MAX = 160
MESSAGE_MAX = 300
_CUSTOM_OPTIONS_MAX = 15
_DEFAULT_COUNTRY = {"de": "DE", "en": "US", "fr": "FR", "es": "ES", "it": "IT", "nl": "NL"}


def _localized(text: str, locale_key: str) -> dict:
    return {"localized": {locale_key: text}}


def _first_text(block: Any) -> str:
    localized = (block or {}).get("localized") if isinstance(block, dict) else None
    if isinstance(localized, dict) and localized:
        return str(next(iter(localized.values())))
    return ""


def _owner(account: str) -> str:
    return f"(sponsoredAccount:{urn('sponsoredAccount', account).replace(':', '%3A')})"


def _form_row(form: dict) -> dict:
    content = form.get("content") or {}
    questions = content.get("questions") or []
    post = content.get("postSubmissionInfo") or {}
    target = ((post.get("callToAction") or {}).get("callToActionTarget") or {})
    created = form.get("created") or form.get("createdAt")
    try:
        created_day = datetime.fromtimestamp(int(created) / 1000, tz=timezone.utc).date().isoformat() if created else None
    except (TypeError, ValueError, OSError):
        created_day = None
    locale = form.get("creationLocale") or {}
    return {
        "lead_form_id": str(form.get("id") or ""),
        "name": form.get("name"),
        "state": form.get("state"),
        "locale": f"{locale.get('language', '')}_{locale.get('country', '')}".strip("_") or None,
        "headline": _first_text(content.get("headline")),
        "description": _first_text(content.get("description")) or None,
        "questions": [q.get("predefinedField") or _first_text(q.get("question")) for q in questions if isinstance(q, dict)],
        "privacy_policy_url": (content.get("legalInfo") or {}).get("privacyPolicyUrl"),
        "thank_you_message": _first_text(post.get("message")) or None,
        "thank_you_link": target.get("landingPageUrl"),
        "created": created_day,
    }


def get_linkedin_lead_forms(config: AdLoopConfig, *, ad_account_id: str = "", include_archived: bool = False) -> dict:
    """The ad account's lead forms with their questions, privacy link and thank-you page."""
    meta = account_meta(config, ad_account_id)
    account = str(meta["ad_account_id"])
    forms: list[dict] = []
    start = 0
    for _ in range(20):
        payload = li_get(config, "leadForms", {"q": "owner", "owner": _owner(account), "count": 100, "start": start})
        batch = [e for e in payload.get("elements") or [] if isinstance(e, dict)]
        forms.extend(batch)
        if len(batch) < 100:
            break
        start += 100
    rows = [_form_row(f) for f in forms]
    if not include_archived:
        rows = [r for r in rows if r.get("state") != "ARCHIVED"]
    rows.sort(key=lambda r: (r.get("state") != "PUBLISHED", str(r.get("name") or "")))
    return {
        "ad_account_id": account,
        "lead_forms": rows,
        "total": len(rows),
        "note": "Submitted leads are not read here: that needs LinkedIn's Lead Sync product.",
    }


def _questions(questions: list, language: str, locale_key: str, errors: list[str]) -> list[dict]:
    built: list[dict] = []
    custom = 0
    for item in questions or []:
        if isinstance(item, str):
            key = item.strip().lower()
            if key not in PREDEFINED:
                errors.append(f"Unknown question '{item}': use one of {sorted(PREDEFINED)} or a custom question {{\"text\": ...}}.")
                continue
            field, english, german = PREDEFINED[key]
            label = german if language == "de" else english
            built.append({"question": _localized(label, locale_key), "name": key,
                          "questionDetails": {"textQuestionDetails": {}}, "predefinedField": field})
        elif isinstance(item, dict) and str(item.get("text") or "").strip():
            custom += 1
            text = str(item["text"]).strip()
            options = [str(o).strip() for o in item.get("options") or [] if str(o).strip()]
            if options and not 2 <= len(options) <= _CUSTOM_OPTIONS_MAX:
                errors.append(f"A multiple choice question needs 2 to {_CUSTOM_OPTIONS_MAX} options: '{text}'.")
                continue
            details = (
                {"multipleChoiceQuestionDetails": {"options": [{"id": i, "text": _localized(o, locale_key)} for i, o in enumerate(options, start=1)]}}
                if options else {"textQuestionDetails": {}}
            )
            built.append({"question": _localized(text, locale_key), "name": f"custom_{custom}", "questionDetails": details})
        else:
            errors.append(f"A question must be a predefined field name or {{\"text\": ..., \"options\": [...]}}, got {item!r}.")
    names = [q["name"] for q in built]
    if len(set(names)) != len(names):
        errors.append("A question appears twice.")
    if not built:
        errors.append("Give at least one question, for example ['first_name', 'last_name', 'work_email', 'company'].")
    if len(built) > MAX_QUESTIONS:
        errors.append(f"LinkedIn allows at most {MAX_QUESTIONS} questions; there are {len(built)}.")
    return built


def _check_text(value: str, name: str, limit: int, errors: list[str], *, required: bool = False) -> str:
    value = (value or "").strip()
    if required and not value:
        errors.append(f"{name} is required")
    if len(value) > limit:
        errors.append(f"{name} has {len(value)} characters; LinkedIn allows {limit}.")
    return value


def _check_link(url: str, name: str, errors: list[str], warnings: list[str]) -> str:
    url = (url or "").strip()
    if url:
        from adloop.microsoft_ads.manage._common import _check_url

        _check_url(url, errors, warnings, field=name)
    return url


def draft_linkedin_lead_form(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    name: str = "",
    headline: str = "",
    description: str = "",
    questions: list | None = None,
    privacy_policy_url: str = "",
    thank_you_message: str = "",
    thank_you_link: str = "",
    language: str = "en",
    country: str = "",
    consent_text: str = "",
) -> dict:
    """Draft a new lead form for the ad account."""
    operation = "linkedin_create_lead_form"
    blocked = _blocked(operation, config)
    if blocked:
        return blocked
    errors: list[str] = []
    warnings: list[str] = []
    language = (language or "en").strip().lower()
    country = (country or _DEFAULT_COUNTRY.get(language, "")).strip().upper()
    if not re.fullmatch(r"[a-z]{2}", language) or not re.fullmatch(r"[A-Z]{2}", country):
        errors.append("language must be a two-letter code (de, en) and country one too (DE, US).")
    locale_key = f"{language}_{country}"
    name = (name or "").strip()
    if not name:
        errors.append("name is required (shown in Campaign Manager, not to members)")
    headline = _check_text(headline, "headline", HEADLINE_MAX, errors, required=True)
    description = _check_text(description, "description", DESCRIPTION_MAX, errors)
    message = _check_text(thank_you_message, "thank_you_message", MESSAGE_MAX, errors)
    consent = _check_text(consent_text, "consent_text", MESSAGE_MAX, errors)
    if not (privacy_policy_url or "").strip():
        errors.append("privacy_policy_url is required: LinkedIn shows it on the form.")
    privacy = _check_link(privacy_policy_url, "privacy_policy_url", errors, warnings)
    link = _check_link(thank_you_link, "thank_you_link", errors, warnings)
    built = _questions(questions or [], language, locale_key, errors)
    if errors:
        return _validation_error(errors)

    meta = account_meta(config, ad_account_id)
    account = str(meta["ad_account_id"])
    content: dict[str, Any] = {
        "headline": _localized(headline, locale_key),
        "questions": built,
        "legalInfo": {"privacyPolicyUrl": privacy},
    }
    if description:
        content["description"] = _localized(description, locale_key)
    if consent:
        content["legalInfo"]["consents"] = [{"id": 1, "checkRequired": False, "consent": _localized(consent, locale_key)}]
    post: dict[str, Any] = {}
    if message:
        post["message"] = _localized(message, locale_key)
    if link:
        post["callToAction"] = {"callToActionTarget": {"landingPageUrl": link}, "callToActionLabel": "VISIT_COMPANY_WEBSITE"}
    if post:
        content["postSubmissionInfo"] = post
    body = {
        "owner": {"sponsoredAccount": urn("sponsoredAccount", account)},
        "creationLocale": {"country": country, "language": language},
        "name": name,
        "state": "PUBLISHED",
        "content": content,
    }
    changes = {
        "entity_name": name,
        "ad_account": f"{meta.get('name')} ({account})",
        "locale": locale_key,
        "headline": headline,
        "description": description or None,
        "questions": [q["name"] if q.get("predefinedField") else _first_text(q["question"]) for q in built],
        "privacy_policy_url": privacy,
        "thank_you_message": message or None,
        "thank_you_link": link or None,
        "consent_text": consent or None,
    }
    warnings.append(
        "The form is usable by ads right away but shows nowhere until a lead generation ad that opens it is "
        "launched. Until then every field can still be edited."
    )
    if not any(q.get("predefinedField") in ("EMAIL", "WORK_EMAIL", "PHONE_NUMBER", "WORK_PHONE_NUMBER") for q in built):
        warnings.append("No email or phone question: you'll have no way to contact the leads.")
    return _store(operation, "lead_form", "", account, changes, {"ad_account_id": account, "body": body},
                  warnings=warnings)


def draft_linkedin_lead_form_update(
    config: AdLoopConfig,
    *,
    ad_account_id: str = "",
    lead_form_id: str = "",
    headline: str = "",
    description: str = "",
    privacy_policy_url: str = "",
    thank_you_message: str = "",
    thank_you_link: str = "",
    archive: bool = False,
) -> dict:
    """Draft changes to a lead form's texts and links, or archiving it."""
    operation = "linkedin_update_lead_form"
    blocked = _blocked(operation, config)
    if blocked:
        return blocked
    form_id = urn_id(str(lead_form_id or "").strip())
    if not form_id.isdigit():
        return _validation_error(["lead_form_id must be the numeric id from get_linkedin_lead_forms"])
    errors: list[str] = []
    warnings: list[str] = []
    headline = _check_text(headline, "headline", HEADLINE_MAX, errors)
    description = _check_text(description, "description", DESCRIPTION_MAX, errors)
    message = _check_text(thank_you_message, "thank_you_message", MESSAGE_MAX, errors)
    privacy = _check_link(privacy_policy_url, "privacy_policy_url", errors, warnings)
    link = _check_link(thank_you_link, "thank_you_link", errors, warnings)
    if not any((headline, description, message, privacy, link, archive)):
        errors.append("Nothing to change: give headline, description, privacy_policy_url, thank_you_message, thank_you_link or archive.")
    if archive and any((headline, description, message, privacy, link)):
        errors.append("Archive a form on its own, without other changes.")
    if errors:
        return _validation_error(errors)

    meta = account_meta(config, ad_account_id)
    account = str(meta["ad_account_id"])
    form = li_get(config, f"leadForms/{form_id}")
    owner = urn_id((form.get("owner") or {}).get("sponsoredAccount"))
    if owner != account:
        return {"error": f"Lead form {form_id} doesn't belong to ad account {account}."}
    row = _form_row(form)
    if row["state"] == "ARCHIVED":
        return {"error": "The form is archived and can't be changed."}
    locale = form.get("creationLocale") or {}
    locale_key = f"{locale.get('language', 'en')}_{locale.get('country', 'US')}"

    changes: dict[str, Any] = {"entity_name": row["name"], "ad_account": f"{meta.get('name')} ({account})"}
    # LinkedIn takes a form edit only as one top-level $set: the content
    # block goes back whole, with the changed fields replaced.
    patch_set: dict[str, Any] = {}
    if archive:
        patch_set["state"] = "ARCHIVED"
        changes.update({"current_state": row["state"], "new_state": "ARCHIVED"})
        warnings.append("Ads that open this form stop collecting leads; archiving can't be undone.")
    else:
        import copy

        content = copy.deepcopy(form.get("content") or {})
        # Ids LinkedIn assigns itself are read-only in an update.
        (content.get("legalInfo") or {}).pop("legalInfoId", None)
        for question in content.get("questions") or []:
            if isinstance(question, dict):
                question.pop("questionId", None)
        for value, field in ((headline, "headline"), (description, "description")):
            if value:
                content[field] = _localized(value, locale_key)
                changes[f"current_{field}"] = row[field]
                changes[f"new_{field}"] = value
        if privacy:
            content.setdefault("legalInfo", {})["privacyPolicyUrl"] = privacy
            changes.update({"current_privacy_policy_url": row["privacy_policy_url"], "new_privacy_policy_url": privacy})
        if message:
            content.setdefault("postSubmissionInfo", {})["message"] = _localized(message, locale_key)
            changes.update({"current_thank_you_message": row["thank_you_message"], "new_thank_you_message": message})
        if link:
            content.setdefault("postSubmissionInfo", {})["callToAction"] = {
                "callToActionTarget": {"landingPageUrl": link}, "callToActionLabel": "VISIT_COMPANY_WEBSITE",
            }
            changes.update({"current_thank_you_link": row["thank_you_link"], "new_thank_you_link": link})
        patch_set["content"] = content
        warnings.append(
            "If a CRM or marketing tool already imports this form's leads, check its mapping after the change."
        )
    patch = {"$set": patch_set}
    fingerprint = {k: row[k] for k in ("state", "headline", "description", "privacy_policy_url", "thank_you_message", "thank_you_link")}
    return _store(operation, "lead_form", form_id, account, changes,
                  {"ad_account_id": account, "patch": patch, "fingerprint": fingerprint},
                  warnings=warnings, double=archive)


def preflight(config: AdLoopConfig, plan: ChangePlan) -> dict:
    data = plan.apply_payload()
    account = str(data.get("ad_account_id") or plan.customer_id)
    if plan.operation == "linkedin_create_lead_form":
        account_meta(config, account)
        return {"ad_account_id": account, "account_readable": True}
    if plan.operation == "linkedin_update_lead_form":
        row = _form_row(li_get(config, f"leadForms/{plan.entity_id}"))
        for key, before in (data.get("fingerprint") or {}).items():
            if row.get(key) != before:
                raise ValueError(f"The form's {key.replace('_', ' ')} changed since the draft; draft again.")
        return {"ad_account_id": account, "unchanged_since_draft": True}
    raise ValueError(f"Unknown LinkedIn operation: {plan.operation}")


def apply_plan(config: AdLoopConfig, plan: ChangePlan) -> dict:
    preflight(config, plan)
    data = plan.apply_payload()
    if plan.operation == "linkedin_create_lead_form":
        _, headers = li_write(config, "leadForms", data["body"], restli_method="CREATE")
        new_id = next((str(v) for k, v in (headers or {}).items() if k.lower() == "x-restli-id"), "")
        return {"lead_form_id": urn_id(new_id) or None, "name": data.get("entity_name"), "state": "PUBLISHED",
                "next_step": "Use it in a lead generation ad: draft_linkedin_ad with lead_form_id."}
    li_write(config, f"leadForms/{plan.entity_id}", {"patch": data["patch"]})
    return {"lead_form_id": plan.entity_id, "name": data.get("entity_name"),
            **{k: v for k, v in data.items() if k.startswith("new_")}}
