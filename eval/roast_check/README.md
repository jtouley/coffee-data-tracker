# Roast check: does a coffee shop on the map roast and sell its own coffee?

A spike, in no pipeline. Discovery only suggests a map place tagged as a roastery or with "roast" in its name, so a
café that roasts is missed. This check looks at the places it leaves out. It decides nothing in production.

**The rule** (`roast_flag.flag`): the shop's site opens and sells bags of coffee, **and** the site says it roasts, or a
web search does. `site_check.py` reads at most four pages of the site; `SEARCH_PROMPT.md` is the search's instructions
(sha256 `45dee093743d5478f422d1bca662152965a051865a807bcb78288cf22643845a`), answered by claude-haiku-5-5. The search is only
needed when the site sells bags and doesn't say it roasts, about one place in five.

## Sets

- **Labels** follow `../roaster_screen/GUIDE.md`: in scope is a roaster that sells its own bags online. Train and
  validation are `../roaster_screen`'s, unchanged (labeled in November from the live sites).
- **Split:** `../roaster_screen`'s rule and salt, by business (`roast_flag.group`).
- **Sealed test:** `items_test.json`, drawn by `roast_flag.py draw` after the rule was frozen, from the test part of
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
| **The rule, flagged in scope** | **24 of 25, 96.0% [80.5%, 99.3%]** | **22 of 23, 95.7% [79.0%, 99.2%]** |
| Flagged cafés and resellers | 1 of 25 | 0 of 23 [0.0%, 14.3%] |
| In-scope places flagged | 24 of 29, 82.8% | 22 of 36, 61.1% [44.9%, 75.2%] |

The search prompt was tuned on train (its second version). Ten rules were compared on validation, on totals only. This
one had the best share in scope among those that find at least 60%. Any two of three signals (site says it roasts, sells
bags, search says it roasts) found more, 25 of 36, with 25 of 27 in scope. These sets were sampled by the older strata and
are shown unweighted.

## Limits

- The test's labelers read the page text `site_check.py` saved and may search the web. They don't open the sites, so a
  page the check didn't read is one they don't see either.
- Labels are Claude's, by two different models with a third pass on disagreements. A person's spot-check is still to come.
- A site that refuses us or is down is never flagged. It isn't evidence that the shop doesn't roast.

## Commands

    python eval/roast_check/site_check.py IN.jsonl SITE.jsonl [TEXT.jsonl]
    python eval/roast_check/roast_flag.py score SITE.jsonl SEARCH.jsonl validation
    python eval/roast_check/roast_flag.py final SITE.jsonl SEARCH.jsonl settled_test.json   # once
    cd eval/roast_check && sha256sum -c SHA256SUMS
