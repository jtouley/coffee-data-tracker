# Run quality: which batch counts for a roaster-week

The field is the batch `int_run_walk` counts for each roaster-week (the week's newest successful batch, unless an
override pins one), and so `int_run_quality`'s suspect flag, `int_runs`, `is_current` and prices in the release.
Changes that alter which batches exist or count are measured here.

**Running total (CLAUDE.md step 9): 359 products** since this field's last full evaluation (it has had none): the
coffees the 4-week rule below takes off the list (2026-12-29), under an exception the owner made for it.
#93 (the fetch-health check) ships with re-fetch off (`COFFEEDATA_DQ_REFETCH` unset), and off no crawl pass reads
its list, so the week's output is `main`'s: 0 changed products. Its mapping of `main`'s partial, quarantined and
challenged fetches only changes what the check reports, never a batch: still 0. Add each later change's count here.

**Before re-fetch is turned on:** it would change up to 346 products in a weekly run (below), over 50, and it changes
how a rule decides (which batch counts), so CLAUDE.md's full process (steps 2 to 7) is required first: a held-out
split grouped by roaster, labels made against a written definition of a good batch, and `main` against re-fetch on
the sealed test set with Wilson intervals. Turning it on without that is not allowed; when it is turned on, add its
measured count to the running total above.

## When a store we can't read stops being listed (2026-12-29)

A failed fetch, and an empty one `int_run_walk` holds out as suspect, leave the last catalog in place, and nothing but
a person's override ended that: a store that closed, moved or refuses us stayed listed and in stock for good. Now a
store with no product read for `unread_delist_weeks` (4) crawled weeks lists nothing, with no removal events: the
records can't tell a closed store from one we can't read any more, so nothing may say its coffees were removed.

**The reference** is what the store did next, not a label: a spell of weeks with nothing read either ended in a read,
or lasted 4 weeks and hasn't ended, or is left out as too recent. It says a store didn't come back to us, not why. The
error is a store-week listed wrongly: `kept`, the old listing stood in a spell that never ended; `taken off`, it ended
in one that did. The replay counts
the weeks a store was asked in, and doesn't model overrides.

**This isn't a full evaluation (CLAUDE.md steps 2 to 7).** Roasters are split by
`sha256("run-quality-drops-1:<roaster_id>") % 10` (0-5 train, 6-7 validation, 8-9 test), but the test set isn't sealed:
totals over all the history had been seen before the split was drawn, and an earlier version of this change was scored
on it. There are no labels, few spells, and the weeks of one store aren't independent, so the intervals are too
narrow. History: 2026-10-26 to 2026-12-21.

**The owner made an exception to CLAUDE.md's measuring rule for this one rule, the 4 weeks (2026-12-29)**: it ships
without a sealed test or independent labels. The exception doesn't cover the two rules held back below.

Store-weeks wrong, Wilson 95% intervals:

| The old listing ends | Train (165 spells) | Validation (60) | Test (57) | Kept / taken off, all sets |
|---|---|---|---|---|
| Before: never, or at once if empty and under 20 products | 36/225, 16% [12, 21] | 20/95, 21% [14, 30] | 5/78, 6% [3, 14] | 39 / 22 |
| as before, or in week 3 | 25/225, 11% [8, 16] | 11/95, 12% [7, 20] | 5/78, 6% [3, 14] | 16 / 25 |
| **as before, or in week 4 (this change)** | 27/225, 12% [8, 17] | 14/95, 15% [9, 23] | 5/78, 6% [3, 14] | 24 / 22 |
| as before, or in week 5 | 32/225, 14% [10, 19] | 17/95, 18% [11, 27] | 5/78, 6% [3, 14] | 32 / 22 |

Of the spells that lasted 3 weeks or more 5 of 29 came back, 4 or more 2 of 17 (12% [3, 34]). Week 3 scores a little
better in all, but takes more stores off wrongly.

**Held back until scored on weeks nobody has seen.** Two more rules were measured with this one and left out. Their settings
are frozen as written here, for one score on crawls after 2026-12-28:
- *An empty read is held out at a store of any size* (today one under 20 products is delisted at once). With week 4:
  20/225 on train, 18/95 on validation, 10/78 on test: better than this change on train only.
- *A far too short week counts once the drop has lasted 3 weeks.* Wrong 8 of 23 store-weeks against 21, but on 6
  spells, none in the test set.

```sh
python eval/run_quality/replay_drops.py <lake copy>   # prints totals only
```

**On the 2026-12-21 lake**, full builds of the code before and after, every gate test passing in both: 359 coffees at 11
stores are no longer listed. Nothing else changes: no price event, no other store. Listed coffees last seen before
that week: 1,198 before, 839 after.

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
