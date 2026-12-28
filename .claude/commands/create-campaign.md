---
description: Create a new Google Ads search campaign with safety checks
allowed-tools: ["mcp"]
---

Create a new Google Ads Search campaign.

Request: $ARGUMENTS

## 1. Research the account

- `get_campaign_performance`: the campaigns that exist (avoid duplicate names) and their bidding strategies
- `attribution_check`: is conversion tracking working? With no conversions anywhere, say that a new campaign won't help until tracking is fixed

## 2. Keywords and budget

- No keywords yet: `discover_keywords` for ideas with search volumes
- No budget yet: `estimate_budget` with the proposed keywords
- Ask for the countries if they are not clear (common: 2276 Germany, 2840 USA, 2826 UK). Search campaigns take no language targeting since Google retired it in late September 2026: confirm the language of the ads and the landing page instead

## 3. Check before drafting

- Bidding: Maximize conversions by default; manual CPC only if the user asks for it and knows the trade-offs
- BROAD match only with Smart Bidding (Maximize conversions, target CPA or target ROAS); otherwise PHRASE or EXACT
- The daily budget must stay under the maximum daily budget; ideally at least five times the target cost per conversion
- `get_negative_keyword_lists`: is there a shared negative list the campaign should get?

## 4. Draft the campaign

- `draft_campaign` with the campaign name, daily budget, bidding strategy, countries (`geo_target_ids`) or a radius around the business's address (`radius_targets`), one of them required, and the first ad group with its keywords
- Review the warnings: budget, bidding, match types
- The campaign is created paused

## Approve

- Show the full preview, including its warnings, and wait for the user's decision.
- Where the app shows AdLoop's approval card, the user applies the change there with Test run and Apply. Otherwise run `confirm_and_apply` with `dry_run=true` first, and with `dry_run=false` only after the user explicitly says to apply it.
- One change at a time: draft, approve, apply, then the next one.

## Next

After the campaign exists:
1. Ads with `draft_responsive_search_ad` (the create-ad command), with display paths
2. At least four sitelinks with `draft_sitelinks`
3. `attach_shared_set_to_campaigns` for an existing shared negative keyword list; new campaigns don't inherit it
4. More ad groups for other keyword themes with `draft_ad_group`
5. `enable_entity` once ads and sitelinks are in place and the user has reviewed everything
