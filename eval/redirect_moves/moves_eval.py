"""Cross-domain moves: does the crawl adopt a host on another domain? (README.md, GUIDE.md)

    python -I eval/redirect_moves/moves_eval.py fetch-lake <dir>                       # read-only copy, pinned
    python -I eval/redirect_moves/moves_eval.py state  <checkout> <lake> <out.csv>     # a checkout's registry state
    python -I eval/redirect_moves/moves_eval.py items  <lake> <main_state.csv> <data_dir>
    python -I eval/redirect_moves/moves_eval.py score  <set> <main_state.csv> <change_state.csv> [<lake>]
    python -I eval/redirect_moves/moves_eval.py final  <main_state.csv> <change_state.csv> [<lake>]

`state` runs that checkout's own `registry.current` over a read-only lake copy (no network; nothing written).
`items` builds the population from `main`'s state: every roaster whose host is off its own site, split by a salted
hash of its roaster_id (one item per roaster, so a roaster never sits on two sides). It writes the item keys
(`items/<set>_keys.txt`, in git) and the label inputs (`<data_dir>/inputs_<set>.jsonl`: names, hosts and stored
product titles from the private lake, out of git). `score` prints one set's table; `final` scores the sealed test
set and prints only totals and intervals.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SALT = "redirect-moves-2026-12-20"
SETS = ("train", "validation", "test")
HELD = "moved_unconfirmed"
# The lake revision the population was drawn from (2026-12-15 06:32 UTC, "weekly build": crawls 2026-10-26 to 12-14).
LAKE_REPO, LAKE_REVISION = "jtouley/coffee-data", "bb92a3d23d0018de27ac201f31635fa779dfeb31"
LAKE_TABLES = (
    "fetches",
    "probes",
    "snapshots",
    "registry",
    "candidates",
    "run_manifests",
    "bodies",
    "serving_log",
    "builds",
    "run_overrides",
    "releases",
    "marts",
    "screens",
    "screen_products",
    "verdicts",
    "enrichments",
    "llm_batches",
    "verdict_batches",
    "screen_verdicts",
    "screen_verdict_batches",
    "job_manifests",
    "prefilter_samples",
)


def split(roaster_id: str) -> str:
    b = int(hashlib.sha256(f"{SALT}:{roaster_id}".encode()).hexdigest()[:8], 16) % 100
    return "train" if b < 60 else "validation" if b < 80 else "test"


def host_key(h: str) -> str:
    sys.path.insert(0, str(HERE.parents[1] / "src"))
    from coffeedata.registry import host_key as hk

    return hk(h or "")


def on_site(host: str, roaster_id: str) -> bool:
    """The change's same-site rule (macro roaster_alias.on_own_site): the host's key is the roaster's, or under it."""
    h, r = host_key(host), host_key(roaster_id)
    return bool(r) and (h == r or h.endswith("." + r))


def wilson(k: int, n: int) -> tuple[float, float]:
    if n == 0:
        return (float("nan"), float("nan"))
    p, z = k / n, 1.96
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - m), min(1.0, c + m))


def read_state(path: str) -> dict[str, dict]:
    with open(path, newline="") as f:
        return {r["roaster_id"]: r for r in csv.DictReader(f)}


def cmd_fetch_lake(out: str) -> None:
    """A read-only local copy of the tables the registry state reads, at LAKE_REVISION (needs HF_TOKEN; reads only)."""
    from huggingface_hub import snapshot_download

    snapshot_download(LAKE_REPO, repo_type="dataset", revision=LAKE_REVISION, local_dir=out,
                      allow_patterns=[f"{t}/**" for t in LAKE_TABLES])  # fmt: skip


# --- state ------------------------------------------------------------------------------------------------------------


def cmd_state(checkout: str, lake_dir: str, out: str) -> None:
    sys.path.insert(0, str(Path(checkout) / "src"))
    import coffeedata
    from coffeedata import registry
    from coffeedata.lake import Lake

    assert Path(coffeedata.__file__).resolve().is_relative_to(Path(checkout).resolve()), coffeedata.__file__
    states = registry.current(Lake(lake_dir, read_only=True), seed=Path(checkout) / "config" / "roasters.csv")
    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["roaster_id", "host", "platform", "status", "canonical", "name", "city", "state"])
        for s in states:
            r = s.roaster
            w.writerow(
                [r.roaster_id, r.host, r.platform, s.status, s.canonical_roaster_id, r.name, r.city, r.state]
            )
    print(len(states), "roasters")


# --- items ------------------------------------------------------------------------------------------------------------


def _sample(hosts: dict[str, list], pred, n: int) -> tuple[list[dict], int]:
    """Up to n distinct titles stored under the hosts `pred` takes, newest first, and how many distinct titles."""
    items = sorted((x for k, v in hosts.items() if pred(k) for x in v), reverse=True)
    seen, keep = set(), []
    for _last, title, vendor, ptype in items:
        if title in seen:
            continue
        seen.add(title)
        keep.append({"title": title, "vendor": vendor, "type": ptype})
        if len(keep) == n:
            break
    return keep, len({x[1] for k, v in hosts.items() if pred(k) for x in v})


def cmd_items(lake_dir: str, main_state: str, data_dir: str) -> None:
    import duckdb

    st = read_state(main_state)
    moves = {rid: r for rid, r in st.items() if not on_site(r["host"], rid)}
    data = Path(data_dir)
    data.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    snap = (
        f"read_parquet('{lake_dir}/snapshots/**/*.parquet', union_by_name = true, hive_partitioning = false)"
    )
    fetches = (
        f"read_parquet('{lake_dir}/fetches/**/*.parquet', union_by_name = true, hive_partitioning = false)"
    )
    ids = ", ".join(f"'{r}'" for r in moves)
    rows = con.execute(f"""
        select roaster_id, lower(regexp_extract(url, '^[a-z]+://([^/?#]+)', 1)) as url_host, title, vendor,
               product_type, max(run_date) as last_run
        from {snap} where roaster_id in ({ids}) group by all
    """).fetchall()
    by: dict[str, dict[str, list]] = {}
    for rid, uh, title, vendor, ptype, last in rows:
        by.setdefault(rid, {}).setdefault(host_key(uh or ""), []).append((str(last), title, vendor, ptype))
    last_fetch = {
        rid: (str(d), s, int(p or 0), (e or "")[:140])
        for rid, d, s, p, e in con.execute(f"""
            select roaster_id, run_date, status, products, error from {fetches} where roaster_id in ({ids})
            qualify row_number() over (partition by roaster_id order by fetched_at desc) = 1
        """).fetchall()
    }
    names_by_key: dict[str, list[str]] = {}
    for rid, r in st.items():
        names_by_key.setdefault(host_key(rid), []).append(f"{rid} ({r['name']})")
    out: dict[str, list[dict]] = {s: [] for s in SETS}
    for rid, r in sorted(moves.items()):
        target = host_key(r["host"])
        hosts = by.get(rid, {})

        tgt, n_tgt = _sample(hosts, lambda k, t=target: k == t or k.endswith("." + t), 10)
        own, n_own = _sample(hosts, lambda k, r=rid: on_site(k, r), 6)
        other = sorted(
            k for k in hosts if not on_site(k, rid) and not (k == target or k.endswith("." + target))
        )
        lf = last_fetch.get(rid)
        out[split(rid)].append(
            {
                "key": rid,
                "roaster": {"roaster_id": rid, "name": r["name"], "city": r["city"], "state": r["state"]},
                "target": r["host"],
                "target_is_registry_roaster": [
                    n for n in names_by_key.get(target, []) if not n.startswith(rid + " ")
                ],
                "products_under_target": {"distinct_titles": n_tgt, "sample": tgt},
                "products_under_own_host": {"distinct_titles": n_own, "sample": own},
                "other_product_hosts": other,
                "last_fetch": lf and {"run_date": lf[0], "status": lf[1], "products": lf[2], "error": lf[3]},
            }
        )
    (HERE / "items").mkdir(exist_ok=True)
    for s in SETS:
        with open(data / f"inputs_{s}.jsonl", "w") as f:
            for it in out[s]:
                f.write(json.dumps(it, ensure_ascii=False) + "\n")
        keys_file = (HERE / "sealed" / "test_keys.txt") if s == "test" else (HERE / "items" / f"{s}_keys.txt")
        keys_file.parent.mkdir(exist_ok=True)
        keys_file.write_text("".join(it["key"] + "\n" for it in out[s]))
        print(s, len(out[s]))


# --- score ------------------------------------------------------------------------------------------------------------


def final_labels(set_name: str) -> dict[str, str]:
    """The settled label per key: the two labelers' when they agree on same or not, else the third's; unsure → not."""
    d = HERE / ("sealed" if set_name == "test" else "labels")
    a = {r["key"]: r["label"] for r in json.loads((d / f"{set_name}_A.json").read_text())}
    b = {r["key"]: r["label"] for r in json.loads((d / f"{set_name}_B.json").read_text())}
    cfile = d / f"{set_name}_C.json"
    c = {r["key"]: r["label"] for r in json.loads(cfile.read_text())} if cfile.exists() else {}
    out = {}
    for k in a:
        lab = a[k] if a[k] == b.get(k) and a[k] != "unsure" else c.get(k)
        if lab is None:
            raise SystemExit(f"{set_name}: {k} has no settled label")
        out[k] = "same" if lab == "same" else "not"
    return out


def last_ok_products(lake_dir: str | None) -> dict[str, int]:
    if not lake_dir:
        return {}
    import duckdb

    f = f"read_parquet('{lake_dir}/fetches/**/*.parquet', union_by_name = true, hive_partitioning = false)"
    return dict(
        duckdb.connect()
        .execute(f"""
        select roaster_id, products from {f} where status = 'ok' and roaster_id is not null
        qualify row_number() over (partition by roaster_id order by fetched_at desc, batch_id desc) = 1
    """)
        .fetchall()
    )


def admitted(state: dict[str, dict], rid: str, target_host: str) -> bool:
    """The rule uses the move's target as the roaster's host: its host is the target and the roaster isn't held."""
    r = state.get(rid)
    return bool(r) and host_key(r["host"]) == host_key(target_host) and r["status"] != HELD


def table(set_name: str, main_state: str, change_state: str, lake_dir: str | None, totals_only: bool) -> None:
    keys_file = (
        (HERE / "sealed" / "test_keys.txt")
        if set_name == "test"
        else (HERE / "items" / f"{set_name}_keys.txt")
    )
    keys = keys_file.read_text().split()
    labels = final_labels(set_name)
    main, change = read_state(main_state), read_state(change_state)
    prods = last_ok_products(lake_dir)
    n_not = sum(labels[k] == "not" for k in keys)
    n_same = len(keys) - n_not
    print(f"## {set_name}: {len(keys)} moves ({n_same} same business, {n_not} not)")
    print("| measure | main | change |")
    print("|---|---|---|")
    res = {}
    for name, side in (("main", main), ("change", change)):
        hij = [k for k in keys if labels[k] == "not" and admitted(side, k, main[k]["host"])]
        held = [k for k in keys if labels[k] == "same" and not admitted(side, k, main[k]["host"])]
        stopped = [
            k for k in keys if admitted(main, k, main[k]["host"]) and not admitted(side, k, main[k]["host"])
        ]
        res[name] = (hij, held, stopped)

    def fmt(k, n):
        lo, hi = wilson(k, n)
        return f"{k}/{n} ({k / n:.1%}; 95% {lo:.1%}–{hi:.1%})" if n else "0/0"

    print(f"| hijacks admitted | {fmt(len(res['main'][0]), n_not)} | {fmt(len(res['change'][0]), n_not)} |")
    print(f"| real moves held | {fmt(len(res['main'][1]), n_same)} | {fmt(len(res['change'][1]), n_same)} |")
    sp = {n: sum(int(prods.get(k) or 0) for k in res[n][2]) for n in res}
    sw = {n: sum(1 for k in res[n][2] if int(prods.get(k) or 0) > 0) for n in res}
    print(f"| roasters that stop being crawled | {len(res['main'][2])} | {len(res['change'][2])} |")
    print(f"| products that stop being crawled (last ok fetch) | {sp['main']} | {sp['change']} |")
    print(f"| ... of which roasters with products > 0 | {fmt(sw['main'], len(keys))} | "
          f"{fmt(sw['change'], len(keys))} |")  # fmt: skip
    new_hij = sorted(set(res["change"][0]) - set(res["main"][0]))
    print(f"| hijacks admitted that main didn't admit | | {len(new_hij)} |")
    if not totals_only:
        print(
            "\nHeld real moves (change):",
            ", ".join(f"{k} ({prods.get(k) or 0})" for k in res["change"][1]) or "none",
        )
        print("Hijacks admitted (change):", ", ".join(res["change"][0]) or "none")


def main(argv: list[str]) -> None:
    cmd, *args = argv
    if cmd == "fetch-lake":
        cmd_fetch_lake(*args)
    elif cmd == "state":
        cmd_state(*args)
    elif cmd == "items":
        cmd_items(*args)
    elif cmd == "score":
        set_name, main_state, change_state, *rest = args
        assert set_name != "test", "the sealed set is scored with `final`"
        table(set_name, main_state, change_state, rest[0] if rest else None, totals_only=False)
    elif cmd == "final":
        main_state, change_state, *rest = args
        table("test", main_state, change_state, rest[0] if rest else None, totals_only=True)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
