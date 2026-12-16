---
description: Analyze Google Ads + GA4 performance with cross-channel insights
allowed-tools: ["mcp"]
---

Analyze Google Ads and GA4 performance.

Request: $ARGUMENTS

If nothing specific was named, cover the whole account for the last 30 days.

## 1. Pull data

- `get_campaign_performance` with `compact=true`: totals, top campaigns and the ready-made lists (spend without conversions, converting campaigns that lose impressions to budget, impression share lost to budget and rank)
- Performance Max campaigns in the account: `get_pmax_performance` for asset group ad strength and the network split
- `analyze_campaign_conversions`: Google Ads and GA4 side by side, paid against organic, with the consent gap taken into account
- If keywords matter for the question: `get_keyword_performance` and `get_search_terms`, both with `compact=true`
- Switch to full mode only to drill into a specific campaign or keyword

## 2. Look for causes

- Spend, clicks or conversions moved sharply: `get_change_history` for the days before (budgets, bids, paused keywords or ads, recommendations Google applied by itself)
- `get_ad_performance` for disapproved or limited ads, which stop serving silently
- Conversion problems: `attribution_check`. Landing page problems: `landing_page_analysis`

## 3. Analyze

- Spend, clicks, conversions, cost per conversion and CTR per campaign
- Paid against organic
- Consent gap: two to five Google Ads clicks per GA4 session is normal for EU traffic, not broken tracking
- Flag: zero conversions with significant spend, cost per conversion above three times the target, quality scores below 5, wasteful search terms
- Maximize conversions or conversion value without a target: the budget-lost share is not a reliable signal there

## 4. Present results

- Summary table of the campaigns with the key metrics
- What works and what doesn't
- Ranked list of actions with priority and estimated impact
- If search terms show waste, the amount, and the negatives to add
- Offer `get_recommendations` for Google's own suggestions
