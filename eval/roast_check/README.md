# Roast check: does a coffee shop on the map roast and sell its own coffee?

A spike, in no pipeline. Discovery only suggests a map place tagged as a roastery or with "roast" in its name, so a
café that roasts is missed. This check looks at the places it leaves out. It decides nothing in production.

**The rule** (`roast_flag.flag`) flags a shop when both hold:

1. **The coffee it sells carries its own name.** At least half of the coffees on the first page of its product list name
   the shop, or its web address, as their brand (`whose_coffee.py`). Coffee under any other name is never flagged.
2. **It roasts.** The site says so, or a web search does. When the coffee carries no name at all (WooCommerce lists have no
   brand, and some Shopify stores leave "My Store"), the web search has to say so.

`site_check.py` reads at most four pages of the site, `product_check.py` one page of its product list, and
`SEARCH_PROMPT.md` is the search's instructions (sha256 `45dee093743d5478f422d1bca662152965a051865a807bcb78288cf22643845a`),
answered by a Claude Haiku model. Only shops with a store are asked for products or searched.

### Whose name

The rule first frozen here took a shop system on the site (Shopify or WooCommerce) for "sells bags". It never read whose
coffee was sold, or that coffee was sold at all. The owner asked for the name to be the critical step, so step 1 was added
on 2026-12-30: while the sealed places' sites were being read, before any was labeled or scored, and before any of
their products were read. It was tuned on train. The first rule is scored beside it.

## Sets

- **Labels** follow `../roaster_screen/GUIDE.md`: in scope is a roaster that sells its own bags online. Train and
  validation are `../roaster_screen`'s, unchanged (labeled in November from the live sites).
- **Split:** `../roaster_screen`'s rule and salt, by business (`roast_flag.group`).
- **Sealed test:** `items_test.json`, drawn by `roast_flag.py draw` after the first rule was frozen, from the test part of
  48,565 US domains that Overture (release of 2026-12-16) calls a coffee shop or café and the registry didn't hold on 2026-12-30. That
  frame is out of git, sha256 `8b71b50e9228d0a4d1cd23cbf03007e8110f202c62aa017ca64c452b26fd611b`. Left out: every place in
  #130's three sets, and all of Michigan and DC, whose names were read while this was developed.
- **Strata** (`strata_test.json`): coffee shops with a coffee word in the name or address, by how many places share the
  site (one, two to five, more), and the rest.
- **Enlarged once, before any label:** the first 1,300 places gave too few flagged ones (62)
  to show 95% with a lower bound of 88%. The draw was extended in the same order to 2,682, the
  first 1,300 included. Only the number flagged was known, not how many were right.
- **What gets labeled:** every flagged place and a random part of the others, mixed, with no answer beside them. Each
  stands for the candidates it was drawn from, so the shares are for all the candidates.

## The bar, set before the test is scored

| | Needed |
|---|---|
| Flagged places in scope | at least 95%, lower bound at least 88% |
| Flagged cafés and resellers | at most 3%, upper bound at most 8% |
| In-scope places flagged | at least 40% |

It is the roaster screen's bar without its review tier, which this check doesn't have. `main` flags none of these
places. Intervals are Wilson's, on the effective sample size. The test is scored once.

## Train and validation

| | Train | Validation |
|---|---|---|
| Web search alone, flagged in scope | 23 of 25 | 27 of 37 |
| The first rule (no name read), flagged in scope | 24 of 25, 96.0% [80.5%, 99.3%] | 22 of 23, 95.7% [79.0%, 99.2%] |
| **The rule, flagged in scope** | **22 of 22, 100% [85.1%, 100%]** | **20 of 21, 95.2% [77.3%, 99.2%]** |
| The rule, flagged cafés and resellers | 0 of 22 [0.0%, 14.9%] | 0 of 21 [0.0%, 15.5%] |
| The rule, in-scope places flagged | 22 of 29, 75.9% | 20 of 36, 55.6% [39.6%, 70.5%] |

On these sets the name costs a few real roasters and prevents one wrong flag, so they don't show that it is better.
It is kept because it is what the question asks: a café with Madcap on its shelf isn't a roaster, whatever its site says.
The search prompt was tuned on train (its second version). Ten rules without the name and six with it were compared on
validation, on totals only. A strict own-name rule found 14 of 36 there, because so much coffee carries no brand. These
sets were sampled by the older strata and are shown unweighted.

## The sealed test: it fails the bar

Scored once, on 2026-12-30, with the rule frozen in a35a7391. 349 places labeled: all 116 flagged, all those the first
rule flagged, and a random part of the rest. Shares are weighted to the candidates.

| | Needed | The rule | The first rule |
|---|---|---|---|
| Flagged places in scope | 95%, lower bound 88% | **91.9% [84.6%, 95.9%]** (102 of 109) | 87.6% [80.2%, 92.5%] (116 of 131) |
| Flagged cafés and resellers | 3%, upper bound 8% | **6.1% [2.8%, 12.8%]** (5 of 109) | 7.6% [4.0%, 14.1%] (9 of 131) |
| In-scope places flagged | 40% | 49.7% [30.8%, 68.7%] | 56.2% [36.5%, 74.1%] |

Another 7 flagged places were labeled unsure and are left out. **So the rule can't add a roaster on its own word.**

**Why, read after scoring** (these numbers explain; they prove nothing, because the set was open by then):

- **No product list.** Where the shop's product list couldn't be read, 14 of 18 flags were right. Where it was, 88 of 91.
- **Own name, someone else's roasting.** The other three wrong flags sell their own label, roasted by a partner. Two say so
  on their own site, which the rule doesn't read for.
- Reading the coffee's name dropped 8 places that were out of scope and 14 that were in scope.

**Labels.** A is a Claude Opus model, B a Claude Sonnet model; they gave the same label to 326 of 349 (kappa 0.88). They agreed in
full on 292; a fresh Claude Sonnet pass settled the other 57 without seeing either label, so it shares a model with
B. No labeler saw the check's answers. All of them were shown the owner's request that the coffee carry the shop's own
name, which the guide already asks for. The set is now spent: a changed rule needs a new one.

**Evidence, out of git (sha256):** site `2b9333e7b6e7aa5e9b75d4794100255d3b09c8502f9ad9c408126a61700a365a`, products `7da4edb0887be69f36102161bb8fae4d4b0d2577bb8e7c8dc0f97b40f630ecd8`, search
`3d04fe00f98d09216351adb5aa501f83e8c8595dbc9bf4cd1ebc9d18507aca49`, page text `c56345657e54231cdbe33e4eaed35ab2aa85550764e47e0f99ffa491790a6e02`.

## Limits

- The test's labelers read the page text and products the check saved and may search the web. They don't open the sites, so a
  page the check didn't read is one they don't see either.
- Labels are Claude's, by two different models with a third pass on disagreements. A person's spot-check is still to come.
- A site that refuses us or is down is never flagged. It isn't evidence that the shop doesn't roast.
- An own name on the bag doesn't prove who roasted it (private label), and Shopify fills in the store's name as the brand
  when nobody types one. That is why step 2 stays.
- A roaster whose coffee brand differs from both its name on the map and its web address is missed.

## Commands

    python eval/roast_check/site_check.py IN.jsonl SITE.jsonl [TEXT.jsonl]
    python -m eval.roast_check.roast_flag shops SITE.jsonl SHOPS.jsonl
    python eval/roast_check/product_check.py SHOPS.jsonl PRODUCTS.jsonl
    python -m eval.roast_check.roast_flag score SITE.jsonl PRODUCTS.jsonl SEARCH.jsonl validation
    python -m eval.roast_check.roast_flag final SITE.jsonl PRODUCTS.jsonl SEARCH.jsonl settled_test.json   # once
    cd eval/roast_check && sha256sum -c SHA256SUMS
