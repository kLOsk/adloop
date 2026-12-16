---
description: Diagnose tracking and conversion issues across Google Ads and GA4
allowed-tools: ["mcp"]
---

Diagnose tracking and conversion issues.

Request: $ARGUMENTS

## 1. Consent first

- More Google Ads clicks than GA4 sessions is usually cookie consent, not a bug: two to five clicks per session is normal for EU traffic
- Say this before any deeper investigation

## 2. Compare Google Ads with GA4

- `attribution_check` with the relevant `conversion_events` (for example sign_up, purchase, generate_lead)
- Read its `insights[]`: they already allow for the consent gap
- Continue only if they point to a real tracking problem

## 3. Check the GA4 property and the link to Google Ads

- `audit_ga4_property`: data retention, the Google Ads link, data streams that stopped sending, key events that never fire
- `check_key_event_imports`: which key events Google Ads imports, which are imported but receive nothing, which only count as secondary

## 4. Compare the code with GA4

- If the website's code is available: find the events it sends (`gtag('event'` and `dataLayer.push` calls) and whether Consent Mode is set up (`gtag('consent'`)
- `validate_tracking` with the event names: matched (working), missing (in the code but not arriving), unexpected (arriving from elsewhere, often a tag manager)
- With Google Tag Manager: `audit_event_coverage` compares code, live tags and GA4 in one table

## 5. Landing pages

- `landing_page_analysis` for pages with paid traffic and no conversions

## 6. Diagnosis and fix

- Call tracking broken only when consent can't explain the gap: no sessions for any source, organic traffic also off, events in the code that never arrive
- Missing links in the chain (GA4 to Google Ads link, key events, auto-tagging, imported conversion actions, using them for bidding): `draft_conversion_tracking_setup` plans them in one change
- Events the site doesn't send yet: `generate_tracking_code` for the snippet, `run_realtime_report` to confirm it arrives after deploying

## Approve

- Show the full preview, including its warnings, and wait for the user's decision.
- Where the app shows AdLoop's approval card, the user applies the change there with Test run and Apply. Otherwise run `confirm_and_apply` with `dry_run=true` first, and with `dry_run=false` only after the user explicitly says to apply it.
- One change at a time: draft, approve, apply, then the next one.

Present one diagnosis: the consent impact, the tracking status and the specific next steps.
