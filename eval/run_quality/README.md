# Run quality: which batch counts for a roaster-week

The field is the batch `stg_run_walk` counts for each roaster-week (the week's newest successful batch, unless an
override pins one), and so `stg_run_quality`'s suspect flag, `stg_runs`, `is_current` and prices in the release.
Changes that alter which batches exist or count are measured here.

**Running total (CLAUDE.md step 9): 0 products** since this field's last full evaluation (the drop rule, 2026-12-28,
below).
#93 (the fetch-health check) ships with re-fetch off (`COFFEEDATA_DQ_REFETCH` unset), and off no crawl pass reads
its list, so the week's output is `main`'s: 0 changed products. Its mapping of `main`'s partial, quarantined and
challenged fetches only changes what the check reports, never a batch: still 0. Add each later change's count here.

**Before re-fetch is turned on:** it would change up to 346 products in a weekly run (below), over 50, and it changes
how a rule decides (which batch counts), so CLAUDE.md's full process (steps 2 to 7) is required first: a held-out
split grouped by roaster, labels made against a written definition of a good batch, and `main` against re-fetch on
the sealed test set with Wilson intervals. Turning it on without that is not allowed; when it is turned on, add its
measured count to the running total above.

## The drop rule: when a short or empty week counts (full evaluation, 2026-12-28)

`stg_run_walk` holds a week out of history when it came back far too short (`suspect_run`). Until this change nothing
but a person's override ended that, so a store whose catalog shrank or vanished for good kept its old coffees listed
and in stock. An empty read of a store with under 20 products was never held, so one bad read removed its coffees and
the next relisted them. Nothing ended the listing of a store whose fetches all fail either.

**The reference** is what the store did next, not a label: a drop is `false` if a later complete fetch was back at a
size the rule accepts, `real` if it stayed down for four or more complete fetches in a row and never came back,
`open` otherwise (left out). The error is a store-week listed wrongly: gone coffees kept, or coffees the store still
had, delisted.

**The split**: roasters by `sha256("run-quality-drops-1:<roaster_id>") % 10`: 0-5 train, 6-7 validation, 8-9 test.
**It isn't a sealed test**: how long drops last had been looked at over all the history, as totals, before the split
was drawn. The three sets agree, and the next weeks' crawls are the first unseen data. 9 crawled weeks and a few
part-week runs, 2026-10-26 to 2026-12-21; complete ok fetches only.

| Rule | Train (24 drops) | Validation (11) | Test (7) | Gone coffees kept / delisted wrongly, all sets |
|---|---|---|---|---|
| Before: held for good, an empty small store counts | 49/72, 68% [57, 78] | 28/38, 74% [58, 85] | 13/30, 43% [27, 61] | 73 / 17 |
| Empty held at any size, counted at week 2 | 12/72, 17% [10, 27] | 7/38, 18% [9, 33] | 6/30, 20% [10, 37] | 20 / 5 |
| **The same, counted at week 3 (this change)** | 20/72, 28% [19, 39] | 12/38, 32% [19, 47] | 9/30, 30% [17, 48] | 40 / 1 |
| The same, counted at week 4 | 30/72, 42% [31, 53] | 18/38, 47% [32, 63] | 12/30, 40% [25, 58] | 60 / 0 |

Store-weeks listed wrongly, Wilson 95% intervals (weeks of one store aren't independent, so they are a little too
narrow). Week 2 has fewer errors in all, but five of them are the confident kind: coffees a store still sells,
delisted, with removal and relisting events in its history. Week 3 has one, against 17 before.

```sh
python eval/run_quality/replay_drops.py <lake copy>   # prints totals only
```

**A store with no successful fetch** (`unread_delist_weeks`): of the runs of consecutive weeks without one, 43 of 98
that lasted 2 weeks or more ended in a read with products, 5 of 55 that lasted 3, and 0 of 45 that lasted 4. So 4.

**On the 2026-12-21 lake**, full builds of the code before and after, every gate test passing in both: 578 coffees at
20 stores are no longer listed (77 at 5 stores not read for 4 weeks, 501 at 15 whose drop lasted), 43 at 5 small
stores are listed again (empty for one or two weeks), and 32 coffees at 3 stores appear that were only in held-out
weeks. Listed coffees last seen before that week: 1,198 before, 510 after.

## #93: the fetch-health check's re-fetches (fetch-health), if re-fetch were on

The check judges fetches (failed, empty, or far fewer products than usual), not the data in them. What follows
measures re-fetch on; #93 ships it off. On `main` a roaster with an ok fetch is never fetched again that week. With
re-fetch on, a crawl pass after the check fetches its `empty` and `suspect` roasters again (not `failed` ones: every pass asks those anyway, as on `main`), and a successful re-fetch becomes the
batch that counts. Only those roasters' products can change.

A real re-fetch can't be simulated offline, so the count is the upper bound: every distinct product the listed
roasters had in the 35 days up to the run (snapshots). New products a re-fetch would find are not in it.

**Replay** (`replay_repulls.py`, the check's dbt step and `fetchhealth.judge` with `attempted_only`): a local copy of
the lake, read only, holding runs 2026-10-26 to 2026-11-02, cut to the run being judged (later `run_date`
partitions removed, so `dim_roaster`, which gives the reconstructed expected set and the fallback adapter, sees the
lake as it stood at that run; `suspect_runs_need_review` itself judges `as_of_run`, which the replay sets).
`HF_HUB_OFFLINE=1`, no token.

| Run | Systemic | Listed | Held back | Re-fetched (empty / suspect) | Products, upper bound |
|---|---|---|---|---|---|
| 2026-10-26 (weekly) | none | 67, all `failed` | 0 | 0 | 0 |
| 2026-10-27 (retry run) | none | 0 | 0 | 0 | 0 |
| 2026-10-28 (Shopify 429s) | `connector` shopify | 46 | 912 | 2 | 56 |
| 2026-11-02 (weekly) | none | 63 | 0 | 11 | 346 |

2026-10-26 is the lake copy's first run: with no earlier weeks the suspect rule can't fire, so it understates a
typical week. 2026-11-02 is the only weekly run with history, and the number cited above for re-fetch on: 11 roasters
(5 empty, 3 suspect, 3 both), 346 products. The roasters' counts at the suspect fetch against their baseline: 0 of
33, 8 of 52, 9 of 22, 0 of 126, 0 of 20, 21 of 55.

Those rows predate the mapping of `main`'s fetch states. **2026-11-02 again, with it** (2026-11-04, after the
review's fixes and the owner's decision that a challenge is an ordinary failed fetch: the read-only copy
`dq-week/lake/` plus its fetches, `dq-week/lake-fetches/`, copied into the replay's own scratch lake; a listing of
both copies' files, sizes and mtimes hashed the same before and after): tests `run_ok_rate` pass,
`adapter_ok_rate` pass, `suspect_runs_need_review` warn. **No systemic finding.** Listed 63, as before the mapping
(52 `failed`, 8 `empty`, 6 `suspect`; 3 both empty and suspect), 0 held back. The 27 WooCommerce stores that failed
with a bare 202 name no edge (these files predate raw 1.4.0's `sg-captcha` field), so they are plain `failed`
entries. 5 generic stores behind Cloudflare are counted in `by_connector.challenged`, but none is on the list,
since none has a known catalog. 0 partial and 0 quarantined: both states are newer than these files. The 11
roasters re-fetch would ask again are the same as above, so the 346 stands. The upper bound wasn't recounted: this
copy holds no snapshots.

Reproduce, from the repo root, with the lake copies cut to `<run_date>` (each root needs every table's schema
file; copy a fetches-only folder into `<out dir>/lake/fetches/` instead of passing it):

```sh
HF_HUB_OFFLINE=1 python eval/run_quality/replay_repulls.py <out dir> <run_date> <lake copy> [<lake copy> ...]
```
