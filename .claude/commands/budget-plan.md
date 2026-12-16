---
description: Estimate budget for keywords using Google Ads Keyword Planner
allowed-tools: ["mcp"]
---

Plan a Google Ads budget.

Request: $ARGUMENTS

## 1. Gather inputs

- Keywords: from the request, or ideas from `discover_keywords` (seed keywords and/or the website's address)
- Match types: EXACT or PHRASE; BROAD only with Smart Bidding
- Countries: ask, or take them from the existing account (common: 2276 Germany, 2040 Austria, 2756 Switzerland, 2840 USA, 2826 UK)
- Language: ask, or take it from the landing page (common: 1000 English, 1001 German, 1002 French)
- Daily budget and maximum CPC: optional; with a budget the forecast says whether it is enough

## 2. Run the forecast

- `estimate_budget` with the keywords, match types, countries, language and the optional budget
- Keyword Planner is read-only: the forecast creates nothing

## 3. Present the results

- Estimated daily clicks, impressions, cost and average CPC
- With a budget: does it capture most of the available traffic?
- Keywords that are too expensive, and keywords with too little volume to be worth it
- Seasonal demand: `discover_keywords` with `include_monthly_volumes=true` shows when searches peak

## 4. Recommend

- A daily budget based on the forecast, ideally at least five times the target cost per conversion (AdLoop's rule of thumb; Google suggests two to three times)
- A tight budget: focus on the keywords with the clearest intent, in EXACT match
- The forecast feeds the budget of a new campaign (the create-campaign command)
