# Roaster locations: state and city

A roaster's `state` and `city` are cleaned once, in `int_registry`, before anything serves them (dim_roaster,
public_roaster, public_coffee.roaster_state, the site's State filter, city labels and search, the app). The picks
stay in `int_registry` as `state_raw` and `city_raw`, with `city_match` saying how each city was cleaned.

## The rule

- **state** (macro `usps_state`, dbt/macros/roaster_alias.sql): a US roaster's value with a leading `US-` stripped.
  Overture's places give ISO 3166-2 (`US-MI`); the seed and the issue form give the USPS code (`MI`). Discovery
  now writes the code itself (`discover.usps_state`); the lake's older records keep Overture's form and the macro
  reads them. A roaster outside the US keeps its value as written (the seven in the 2026-12-14 lake all carry a US
  place's `US-XX` under a hand-checked seed country); the public tables leave them out.
- **city** (`int_city_tidied`, `int_city_exact`, `int_city_candidates` and `int_city_fuzzy`, then `int_registry`; key:
  macro `city_key`):
  1. tidy, always: trim, collapse inner whitespace, strip a trailing `, USA` and a trailing state (the roaster's own
     state's code or name: `Detroit, MI`, `Detroit MI`, `Detroit, Michigan`), title-case a value written all in
     capitals or all in lower case, read `St ` as `St. `; empty text is null;
  2. exact: the key (lower case, accents and punctuation dropped, Saint/Mount/Fort as St/Mt/Ft, spaces dropped)
     equals exactly one place in the roaster's state in the Census Gazetteer (config/seeds/us_places.csv): that place's
     spelling, unless the tidied value carries letters the Gazetteer's lacks (Kapaʻa stays Kapaʻa);
  3. otherwise the tidied value (abstain). Never matched against another state; no state, no match.

  A fuzzy step (Jaro-Winkler, a single candidate in the same state, at or above `city_fuzzy_min`) exists behind the
  dbt var `city_fuzzy_min` and is **off**. See "Fuzzy matching" below.

Reference lists, as seeds: `usps_states` (50 states, DC, AS, GU, MP, PR, VI), `iso_3166_1` (countries, already in
the repo) and `us_places` (Census Bureau 2024 Gazetteer places, public domain; scripts/us_places_seed.py writes it).

## Gates (error severity)

- `tests/public_states_are_usps.sql`: a US roaster's `public_roaster.state` and `public_coffee.roaster_state` are null
  or a USPS code (`^[A-Z]{2}$` and in `usps_states`).
- `tests/roaster_countries_are_iso.sql`: every `dim_roaster.country` is an ISO 3166-1 alpha-2 code.
- `tests/public_cities_are_clean.sql`: a published city has no leading or trailing whitespace, no double space and
  no trailing state code.

tests/test_dbt.py breaks each on purpose (GUARD_BREAKS) and checks the cleaning end to end
(test_locations_are_cleaned_once_before_they_are_served).

## Measured on the served release (2026-12-14, build 20261215T062402-6419f9)

The macros rendered over dim_roaster's picks from that build (the read-only lake copy). Nothing was written to the
lake.

| | Before | After |
|---|---|---|
| public_roaster: state not a USPS code | 1,766 of 1,900 | 0 |
| public_coffee: roaster_state not a USPS code | 43,203 of 49,533 | 0 |
| Michigan on the site's State filter (roasters / coffees) | 4 / 91 | 52 / 1,387 |
| States the filter offers | 39 | 51 (50 states + DC) |
| public_roaster: distinct cities | 1,077 | 1,069 |
| public_roaster: one place spelled two ways (same key, same state) | 8 groups | 1 (Kailua Kona / Kailua-Kona: no Census place, abstained) |
| public_roaster: city changed | | 35 roasters (606 coffees show it) |
| dim_roaster (all 3,316): city changed | | 64 (7 of them empty text to null) |

`city_match` over public_roaster: 1,803 exact (35 of them change the spelling), 97 none (kept as written: Brooklyn,
Staten Island, Boise, which Census calls Boise City, Honolulu, which it calls Urban Honolulu, "Twp" names).

### Every changed city, checked by hand

All 64 changes in dim_roaster were read one by one (the owner's step for 50 or fewer per surface; public_roaster has
35). Each is the same place, in the same state, spelled as the Census Bureau spells it:

- St/Saint: Saint Louis, St Louis → St. Louis (MO, 8); Saint Paul, St Paul → St. Paul (MN, 6); St Augustine, Saint
  Augustine → St. Augustine (FL, 4); St Petersburg → St. Petersburg (FL, 2); St Charles → St. Charles (MO, IL); St
  Clair Shores, St Louis Park (2), North St Paul, Port St Lucie, Marine on St Croix (2) likewise;
- Mt → Mount: Mt Pleasant (SC 3, TX, MI), Mt Vernon (MO, IA), Mt Hood (OR), Mt Horeb (WI), Mt Shasta (CA); Ft
  Lauderdale → Fort Lauderdale;
- capitals: WACO, SPRING, JACKSONVILLE, NASHVILLE, PHOENIX, OAKLAND, RIVERSIDE, NEWPORT, YORK → title case;
- spelling: Coeur D'Alene, Coeur D Alene → Coeur d'Alene (ID, 3); Du Bois → DuBois (PA); Opa Locka → Opa-locka (FL);
  Seatac → SeaTac (WA); Marina Del Rey → Marina del Rey (CA); Whitehouse Station → White House Station (NJ: the
  Census spelling; USPS writes Whitehouse Station, so this one is a matter of reference, not a fix);
- 7 empty strings → null (none public).

No change crosses a state; none is a different place.

### Fuzzy matching

Looked at on the whole served release, **before any split** (a departure from CLAUDE.md step 2, stated here): on
public_roaster, a single same-state candidate at Jaro-Winkler ≥ 0.95 changed 4 cities after the exact step, all
wrong (Havertown → Shavertown, Ottsville → Pottsville, West Chester OH → West Manchester, W Coxsackie → Coxsackie);
at ≥ 0.90, 28, of which none is clearly right (Boise → Boise City, Bronx → Bronxville, Kailua Kona → Kailua). The
real near-misses (Du Bois, Coeur D Alene, Whitehouse Station) were spacing and punctuation, which the exact key now
handles. So the fuzzy step ships off and nothing here depends on it: what ships is deterministic tidying plus an
exact lookup, which needs the counts and the hand check above, not a sealed set. Turning it on is a change to how
the rule decides and needs the full process: a salted hash split of roasters 60/20/20 (salt to be recorded here),
labels, and a sealed test score.

## Running total (CLAUDE.md step 9)

Products (roasters) whose `city` output changed since the last full evaluation: **64** (this change, all
hand-checked; no full evaluation has been made, as the change is a deterministic format and an exact lookup).
`state`: a format fix, 3,017 roasters, no evaluation needed. Add each later change's count here.
