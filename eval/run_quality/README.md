# Run quality: which batch counts for a roaster-week

The field is the batch `stg_run_walk` counts for each roaster-week (the week's newest successful batch, unless an
override pins one), and so `stg_run_quality`'s suspect flag, `stg_runs`, `is_current` and prices in the release.
Changes that alter which batches exist or count are measured here.

**Running total (CLAUDE.md step 9): about 655 products** since this field's last full evaluation (it has had none):
the 655 coffees below, whose listing changed with the rules for short, empty and missing weeks (2026-12-28).
#93 (the fetch-health check) ships with re-fetch off (`COFFEEDATA_DQ_REFETCH` unset), and off no crawl pass reads
its list, so the week's output is `main`'s: 0 changed products. Its mapping of `main`'s partial, quarantined and
challenged fetches only changes what the check reports, never a batch: still 0. Add each later change's count here.

**Before re-fetch is turned on:** it would change up to 346 products in a weekly run (below), over 50, and it changes
how a rule decides (which batch counts), so CLAUDE.md's full process (steps 2 to 7) is required first: a held-out
split grouped by roaster, labels made against a written definition of a good batch, and `main` against re-fetch on
the sealed test set with Wilson intervals. Turning it on without that is not allowed; when it is turned on, add its
measured count to the running total above.

## When a short, empty or missing week counts (2026-12-28)

`stg_run_walk` holds a week out of history when it came back far too short (`suspect_run`). Until this change nothing
but a person's override ended that, so a store whose catalog shrank for good kept its old coffees listed and in stock;
so did one whose fetches all fail. An empty read of a store with under 20 products was never held, so one bad read
removed its coffees and the next relisted them. Now a short week counts once the drop has lasted
`suspect_accept_weeks` (3) weeks; an empty one is held at any size and never counts by itself; and a store
with no week that counts for `unread_delist_weeks` (4) crawled weeks lists nothing, with no removal events.

**Why an empty read is no read, not a new catalog.** At six of the eight stores with 20 or more products that
now read empty, the crawl had moved to the generic adapter after a probe, which finds nothing there. The records
can't tell a closed store from one we can't read any more, so nothing may say its coffees were removed.

**The reference** is what the store did next, not a label: a spell of short (or unread) weeks either ended in a normal
read, or lasted 4 weeks and hasn't ended, or is left out as too recent. It says a store didn't come back to us, not
why. The error is a store-week listed wrongly: `kept`, the old listing stood in a spell that never ended; `taken off`,
it ended in one that did. The replay times each rule alone: it doesn't model
a spell that mixes short and unread weeks, or an override.

**This isn't a full evaluation (CLAUDE.md steps 2 to 7).** Roasters are split by
`sha256("run-quality-drops-1:<roaster_id>") % 10` (0-5 train, 6-7 validation, 8-9 test), but the test set isn't sealed:
totals over all the history had been seen before the split was drawn. There are no labels, few spells, and the weeks
of one store aren't independent, so the intervals are too narrow. History: 2026-10-26 to 2026-12-21.

Nothing read (every fetch failed, or empty), Wilson 95% intervals:

| The old listing ends | Train (165 spells) | Validation (60) | Test (57) | Kept / taken off, all sets |
|---|---|---|---|---|
| Before: never, or at once if empty and under 20 products | 36/225, 16% [12, 21] | 20/95, 21% [14, 30] | 5/78, 6% [3, 14] | 39 / 22 |
| in week 2 | 43/225, 19% [15, 25] | 17/95, 18% [11, 27] | 11/78, 14% [8, 24] | 15 / 56 |
| in week 3 | 18/225, 8% [5, 12] | 12/95, 13% [7, 21] | 8/78, 10% [5, 19] | 30 / 8 |
| **in week 4 (this change)** | 20/225, 9% [6, 13] | 18/95, 19% [12, 28] | 10/78, 13% [7, 22] | 45 / 3 |
| in week 5 | 25/225, 11% [8, 16] | 24/95, 25% [18, 35] | 12/78, 15% [9, 25] | 60 / 1 |

Of the spells that lasted 2 weeks or more 48 of 80 came back, 3 or more 5 of 29, 4 or more 2 of 17 (12% [3, 34]).
Week 4 takes a store off wrongly least often (3 store-weeks against 22) short of waiting longer still. **On the test
set it has more errors in all than before (10 against 5)**: all but one are gone coffees kept for the three weeks it
waits, where before a small store's empty read counted at once. The table also stops at the end of the history, while
before this change a store kept its listing for good.

Short, but not empty (stores that usually have 20 products or more): only 6 spells are old enough to judge and none
is in the test set. Ending them in week 3 leaves 8 of 23 store-weeks wrong against 21 before, none of them taken off
wrongly. Of 12 spells 2 came back, both after one week; none of the 8 that lasted two. At one of the stores the
adapter had changed too, so some of its removal events may be products the new adapter doesn't find.

```sh
python eval/run_quality/replay_drops.py <lake copy>   # prints totals only
```

**On the 2026-12-21 lake**, full builds of the code before and after, every gate test passing in both: 578 coffees at
20 stores are no longer listed (359 at 11 stores with nothing read for 4 weeks, 219 at 9 whose catalog shrank), 45 at 6
small stores are listed again (empty for a week or two), and 32 coffees at 3 stores appear that were only in held-out
weeks. Listed coffees last seen before that week: 1,198 before, 512 after.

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
