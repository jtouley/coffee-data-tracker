"""How often the rules for short and missing weeks are right: replay them over a read-only copy of the lake's fetches
(README.md, "When a short, empty or missing week counts").

    python eval/run_quality/replay_drops.py <lake copy>

Prints totals only: no roaster is named. Roasters are split by a salted hash of their id (train 60%, validation 20%,
test 20%). The reference is what the store did next, so a spell that is still going and shorter than REAL_WEEKS is
left out: it is too recent to say.
"""

from __future__ import annotations

import hashlib
import statistics
import sys
from collections import defaultdict
from typing import NamedTuple

import duckdb

SALT = "run-quality-drops-1"
RATIO, MIN_PRODUCTS = 0.5, 20  # dbt vars suspect_drop_ratio, suspect_min_products
REAL_WEEKS = 4  # the reference's, not a rule's: a spell this long that never ended is taken as real
SETS = ("train", "validation", "test")
QUERY = """
    select roaster_id, date_trunc('week', run_date)::date as week,
        arg_max(products, (not coalesce(partial, false), fetched_at, batch_id)) filter (where status = 'ok') as products,
        coalesce(arg_max(partial, (not coalesce(partial, false), fetched_at, batch_id)) filter (where status = 'ok'), false)
    from read_parquet(?, union_by_name = true, hive_partitioning = false)
    where roaster_id is not null group by 1, 2 order by 1, 2
"""  # one row per roaster and week it was asked in; products is null when every fetch failed


class Spell(NamedTuple):
    weeks: int
    came_back: bool
    delisted_at_once: bool = (
        False  # today: an empty read of a store with fewer than MIN_PRODUCTS counts at once
    )

    @property
    def known(self) -> bool:
        return self.came_back or self.weeks >= REAL_WEEKS


def split(roaster_id: str) -> str:
    n = int(hashlib.sha256(f"{SALT}:{roaster_id}".encode()).hexdigest(), 16) % 10
    return "train" if n < 6 else "validation" if n < 8 else "test"


def wilson(k: int, n: int, z: float = 1.96) -> str:
    if not n:
        return "none"
    p, d = k / n, 1 + z * z / n
    mid, half = (p + z * z / (2 * n)) / d, z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return f"{k}/{n} = {p:.0%} [{max(0, mid - half):.0%}, {min(1, mid + half):.0%}]"


def short_spells(products: list[int]) -> list[Spell]:
    """Runs of weeks that read some products, but under half the usual, at a store with MIN_PRODUCTS or more."""
    out, history, held = [], [], 0
    for n in products:
        usual = statistics.median(history) if history else 0
        if usual >= MIN_PRODUCTS and n < RATIO * usual:
            held += 1
            continue
        if held:
            out.append(Spell(held, True))
        held, history = 0, [*history, n][-4:]
    return out + ([Spell(held, False)] if held else [])


def unread_spells(products: list[int | None]) -> list[Spell]:
    """Runs of weeks with no product read (every fetch failed, or the catalog came back empty) at a store that had
    some, among the weeks it was asked in: an id the crawl no longer asks (an alias) isn't waited for."""
    out, usual, gone, at_once = [], 0, 0, False
    for n in products:
        if n:
            if gone:
                out.append(Spell(gone, True, at_once))
            usual, gone, at_once = n, 0, False
        elif usual:
            gone += 1
            at_once = at_once or (n == 0 and usual < MIN_PRODUCTS)
    return out + ([Spell(gone, False, at_once)] if gone else [])


def score(spells: list[Spell], accept: int | None, at_once: bool = False) -> str:
    """Store-weeks listed wrongly by a rule that ends the old listing in the accept'th week of a spell (None: never).
    at_once: an empty read of a store with fewer than MIN_PRODUCTS still ends it at once, as today."""
    known = [s for s in spells if s.known]
    kept = dropped = 0
    for s in known:
        end = 0 if at_once and s.delisted_at_once else s.weeks if accept is None else min(s.weeks, accept - 1)
        kept, dropped = (kept, dropped + s.weeks - end) if s.came_back else (kept + end, dropped)
    return f"wrong {wilson(kept + dropped, sum(s.weeks for s in known))}: kept {kept}, taken off {dropped}"


def report(title: str, found: dict[str, list[Spell]], rules: dict[str, tuple[int | None, bool]]) -> None:
    print(f"\n== {title}")
    for name in SETS:
        spells = [s for s in found[name] if s.known]
        print(f"{name}: {len(spells)} spells, {sum(s.came_back for s in spells)} came back; "
              f"{len(found[name]) - len(spells)} too recent")  # fmt: skip
        for rule, (accept, at_once) in rules.items():
            print(f"  {rule}:", score(found[name], accept, at_once))
    every = [s for name in SETS for s in found[name]]
    for n in range(1, 6):
        lasted = [s for s in every if s.weeks >= n]
        print(
            f"lasted {n}+ weeks, all sets: came back {wilson(sum(s.came_back for s in lasted), len(lasted))}"
        )


def main(root: str) -> None:
    stores = defaultdict(list)
    for roaster_id, _, products, partial in (
        duckdb.connect().execute(QUERY, [f"{root}/fetches/*/*.parquet"]).fetchall()
    ):
        stores[roaster_id].append((products, partial))
    short, unread = defaultdict(list), defaultdict(list)
    for roaster_id, weeks in stores.items():
        short[split(roaster_id)] += short_spells([n for n, partial in weeks if n and not partial])
        unread[split(roaster_id)] += unread_spells([n for n, _ in weeks])
    weeks = (2, 3, 4, 5)
    report("weeks with nothing read (unread_delist_weeks)", unread,
           {"before": (None, True), **{f"ended in week {n}": (n, True) for n in weeks},
            "held back, empty reads held at any size": (None, False),
            **{f"held back, that and ended in week {n}": (n, False) for n in weeks}})  # fmt: skip
    report("held back: short weeks", short,
           {"before": (None, False), **{f"ended in week {n}": (n, False) for n in weeks}})  # fmt: skip


if __name__ == "__main__":
    main(sys.argv[1])
