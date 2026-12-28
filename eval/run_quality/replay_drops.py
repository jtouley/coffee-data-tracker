"""How often the drop rule is right: replay it over a read-only copy of the lake's fetches (README.md, "The drop rule").

    python eval/run_quality/replay_drops.py <lake copy>

Prints totals only: no roaster is named. Roasters are split by a salted hash of their id (train 60%, validation 20%,
test 20%). A held week is one the rule kept out of history. The reference is what the store did next: a drop is
`false` if a later complete fetch was back at a size the rule accepts, `real` if it was still down four or more
complete fetches in a row and never came back, else `open` (too recent to say) and left out.
"""

from __future__ import annotations

import hashlib
import statistics
import sys
from collections import Counter, defaultdict
from typing import NamedTuple

import duckdb

SALT = "run-quality-drops-1"
RATIO, MIN_PRODUCTS, REAL_WEEKS = 0.5, 20, 4  # REAL_WEEKS: the reference's, not the rule's


def split(roaster_id: str) -> str:
    n = int(hashlib.sha256(f"{SALT}:{roaster_id}".encode()).hexdigest(), 16) % 10
    return "train" if n < 6 else "validation" if n < 8 else "test"


def wilson(k: int, n: int, z: float = 1.96) -> str:
    if not n:
        return "none"
    p, d = k / n, 1 + z * z / n
    mid, half = (p + z * z / (2 * n)) / d, z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return f"{k}/{n} = {p:.0%} [{max(0, mid - half):.0%}, {min(1, mid + half):.0%}]"


def short(products: int, history: list[int], empty: bool) -> bool:
    if not history:
        return False
    usual = statistics.median(history)
    return (usual >= MIN_PRODUCTS and products < RATIO * usual) or (empty and products == 0 and usual > 0)


class Drop(NamedTuple):
    products: list[int]  # its short weeks in a row
    usual: float  # the median it is judged against
    kind: str  # false, real or open


def drops(weeks: list[int]) -> list[Drop]:
    """Each drop of one roaster, oldest first. After a real one the history starts again."""
    out: list[Drop] = []
    history: list[int] = []
    i = 0
    while i < len(weeks):
        j = i
        while j < len(weeks) and short(weeks[j], history, empty=True):
            j += 1
        if j == i:
            history = [*history, weeks[i]][-4:]
            i += 1
            continue
        kind = "false" if j < len(weeks) else "real" if j - i >= REAL_WEEKS else "open"
        out.append(Drop(weeks[i:j], statistics.median(history), kind))
        i = j
    return out


def wrong_weeks(d: Drop, accept: int | None, empty: bool) -> int:
    """Weeks of one drop the rule listed wrongly: a real drop's weeks held out (gone coffees still listed), or a
    false drop's weeks from the one that counted (coffees the store still had, delisted)."""
    held = 0
    for n in d.products:
        if not short(n, [int(d.usual)], empty) or (accept is not None and held + 1 >= accept):
            break
        held += 1
    return held if d.kind == "real" else len(d.products) - held


RULES: list[tuple[str, int | None, bool]] = [
    ("main: held for good; an empty small store counts at once", None, False),
    *((f"an empty read held at any size; counted at week {n}", n, True) for n in (2, 3, 4)),
]


def main(root: str) -> None:
    rows = (
        duckdb.connect()
        .execute(
            """select roaster_id, products from read_parquet(?, union_by_name = true, hive_partitioning = false)
        where status = 'ok' and roaster_id is not null and not coalesce(partial, false)
        qualify row_number() over (partition by roaster_id, run_date order by fetched_at desc, batch_id desc) = 1
        order by roaster_id, run_date""",
            [f"{root}/fetches/*/*.parquet"],
        )
        .fetchall()
    )
    stores = defaultdict(list)
    for roaster_id, products in rows:
        stores[roaster_id].append(products)
    found = defaultdict(list)
    for roaster_id, weeks in stores.items():
        found[split(roaster_id)] += drops(weeks)
    for name in ("train", "validation", "test"):
        print(
            f"\n{name}: {len(found[name])} drops {dict(sorted(Counter(d.kind for d in found[name]).items()))}"
        )
        known = [d for d in found[name] if d.kind != "open"]
        weeks = sum(len(d.products) for d in known)
        for label, accept, empty in RULES:
            wrong = {
                k: sum(wrong_weeks(d, accept, empty) for d in known if d.kind == k) for k in ("real", "false")
            }
            print(f"  {label}: wrong {wilson(sum(wrong.values()), weeks)}; gone coffees kept {wrong['real']}, "
                  f"coffees delisted wrongly {wrong['false']}")  # fmt: skip


if __name__ == "__main__":
    main(sys.argv[1])
