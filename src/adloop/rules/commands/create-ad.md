---
description: Create a responsive search ad with pre-write validation and safety checks
allowed-tools: ["mcp"]
---

Create a Google Ads responsive search ad.

Request: $ARGUMENTS

## 1. Research

- `get_campaign_performance`: the campaign, its ID and its bidding strategy
- The ad group IDs: `run_gaql` with the query for a campaign's ad groups (`get_gaql_reference` has it)
- `get_ad_performance`: the ads that exist, their headlines and how they perform
- `get_tracking_events`: is conversion tracking in place?

## 2. Check before drafting

- Manual CPC campaigns: say that the bidding needs fixing before more ads help
- Significant spend and no conversions: say that tracking or setup needs fixing first
- All quality scores below 5: the problem is relevance and the landing page, not the number of ads
- If you find a systemic problem, tell the user before drafting

## 3. Landing page

- Make sure the final URL loads: from the route definitions in the code, or by checking the page
- Take the value propositions from the page
- Write in the page's language; if it is unclear, ask before writing any copy

## 4. Write the copy

- 8 to 10 different headlines, at most 30 characters each; count every one, aim for about 25
- 3 or 4 descriptions, at most 90 characters each
- Display paths (`path1`, `path2`, at most 15 characters each) from the URL structure or the offer
- Pin only for a real requirement (brand, compliance); pinning lowers ad strength

## 5. Draft

- `draft_responsive_search_ad` with the copy. The ad is created paused.

## Approve

- Show the full preview, including its warnings, and wait for the user's decision.
- Where the app shows AdLoop's approval card, the user applies the change there with Test run and Apply. Otherwise run `confirm_and_apply` with `dry_run=true` first, and with `dry_run=false` only after the user explicitly says to apply it.
- One change at a time: draft, approve, apply, then the next one.

## Next

- Suggest sitelinks with `draft_sitelinks` (at least four) if the campaign has none
- Remind the user to enable the ad with `enable_entity` after review
