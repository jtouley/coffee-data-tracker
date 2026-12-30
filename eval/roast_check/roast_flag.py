"""The roast check's rule, and its evaluation (README.md).

    python -m eval.roast_check.roast_flag score  SITE PRODUCTS SEARCH SET        train or validation, aggregates only
    python -m eval.roast_check.roast_flag draw   FRAME                           draw the sealed test set from the candidates
    python -m eval.roast_check.roast_flag shops  SITE OUT [PLACES]               the places to ask for a product list
    python -m eval.roast_check.roast_flag search SITE PRODUCTS OUT               the places that need a web search
    python -m eval.roast_check.roast_flag sample SITE PRODUCTS SEARCH OUT        the test places to label: ids, no answer beside them
    python -m eval.roast_check.roast_flag final  SITE PRODUCTS SEARCH SETTLED    the sealed score, once: totals and intervals only

SITE is site_check.py's output, PRODUCTS product_check.py's, SEARCH the answers SEARCH_PROMPT.md asks for (JSON lines).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from coffeedata import registry, screen_rules

from .whose_coffee import whose

D = Path(__file__).resolve().parent
OLD = D.parent / "roaster_screen"
SPENT = D.parents[1] / "tests/fixtures/roaster_screen_130/items_test.json"
SALT = "coffeedata-screen-eval-2026-11-07"
PLATFORMS = (
    "myshopify.com", "wixsite.com", "square.site", "squarespace.com", "godaddysites.com", "business.site",
    "weebly.com", "wordpress.com", "webflow.io", "bigcartel.com", "company.site", "mystrikingly.com", "carrd.co",
    "square.online", "myspreadshop.com",
)  # fmt: skip
SEEN_STATES = {"MI", "DC"}  # their names were read while the method was developed
SAMPLE = {"multi": 320, "single": 1100, "big": 62, "rest": 1200}
UNFLAGGED = {"multi": 40, "single": 80, "big": 10, "rest": 80}  # labeled beside every flagged place
IN_SCOPE, WRONG, FOUND = "flagged places in scope", "flagged cafes and resellers", "in-scope places flagged"
UNNAMED = ("none", "no_list")  # no brand on the coffee, or no product list to read it from
WORDS = re.compile(r"coffee|roast|espresso|java|bean|brew|mocha|latte|grind|perk", re.I)


def sells(site: dict) -> bool:
    return site["outcome"] == "read" and bool(site["sells_bags"])


def needs_search(site: dict, name: str) -> bool:
    """A shop whose coffee isn't another roaster's, where the site doesn't say it roasts or no name is on the coffee."""
    return sells(site) and (name in UNNAMED or (name == "own" and not site["roast_phrases"]))


def flag(site: dict, search: dict | None, name: str) -> bool:
    """The rule. The shop sells coffee under its own name, and the site or a web search says it roasts. When no name
    is on the coffee, the web search has to say so. Coffee under another name is never flagged."""
    if not sells(site) or not (name == "own" or name in UNNAMED):
        return False
    said = (search or {}).get("roasts") == "yes"
    return said or (name == "own" and bool(site["roast_phrases"]))


def first_flag(site: dict, search: dict | None) -> bool:
    """The rule before the coffee's name was read, kept to compare."""
    return sells(site) and (bool(site["roast_phrases"]) or (search or {}).get("roasts") == "yes")


def names(site: dict, products: dict, places: list[dict]) -> dict[str, str]:
    """Whose name is on each shop's coffee (whose_coffee.whose); "no_list" where no product list was read."""
    known = screen_rules.KnownRoasters(r["name"] for r in registry.load_seed())
    out = {}
    for i in places:
        got = products.get(i["id"])
        if not sells(site[i["id"]]):
            out[i["id"]] = "no_shop"
        elif got and got["outcome"] == "read":
            out[i["id"]] = whose(got["products"], i["name"], group(i["domain"]), known)
        else:
            out[i["id"]] = "no_list"
    return out


def group(host: str) -> str:
    """The business a host belongs to (roaster_screen/README.md, "Split")."""
    parts = host.split(".")
    for p in PLATFORMS:
        if host.endswith("." + p):
            return f"{parts[-p.count('.') - 2]}.{p}"
    n = 3 if len(parts) > 2 and len(parts[-1]) == 2 and parts[-2] in ("co", "com", "org", "net") else 2
    return ".".join(parts[-n:])


def _hash(kind: str, key: str) -> str:
    return hashlib.sha256(f"{SALT}:{kind}:{key}".encode()).hexdigest()


def in_test(host: str) -> bool:
    return int(_hash("split", group(host))[:8], 16) % 100 >= 80


def stratum(host: str, places: list) -> str:
    """By how many shops share the site, among coffee shops with a coffee word in the name or address; else rest."""
    named = WORDS.search(host) or any(WORDS.search(p[0]) for p in places)
    if not named or all(p[1] != "coffee_shop" for p in places):
        return "rest"
    return "single" if len(places) == 1 else "multi" if len(places) <= 5 else "big"


def rows(path: str | Path) -> dict[str, dict]:
    out = {}
    for line in Path(path).read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            out[r["id"]] = r
    return out


def items(path: Path) -> list[dict]:
    got = json.loads(path.read_text())
    return got if isinstance(got, list) else list(got.values())


def labels(name: str) -> dict[str, dict]:
    out = {r["id"]: r for r in items(OLD / f"agreed_{name}.json")}
    return out | {r["id"]: r for r in items(OLD / f"settled_{name}.json")}


# --- scoring -----------------------------------------------------------------------------------------------------


def wilson(p: float, n: float, z: float = 1.96) -> tuple[float, float]:
    if not n:
        return 0.0, 1.0
    den = 1 + z * z / n
    mid, half = (p + z * z / (2 * n)) / den, z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return max(0.0, mid - half), min(1.0, mid + half)


def share(pairs: list[tuple[bool, float]]) -> tuple[float, float, float, str]:
    """(weighted share, low, high, text). The interval is Wilson's on Kish's effective sample size, which is below
    the count when the weights differ, so it is the wider of the usual choices."""
    total = sum(w for _, w in pairs)
    if not total:
        return 0.0, 0.0, 1.0, "none"
    p = sum(w for ok, w in pairs if ok) / total
    low, high = wilson(p, total**2 / sum(w * w for _, w in pairs))
    count = f"{sum(ok for ok, _ in pairs)}/{len(pairs)}"
    return p, low, high, f"{100 * p:.1f}% [{100 * low:.1f}%, {100 * high:.1f}%] ({count})"


def report(ref: dict[str, dict], flagged: set[str], weight: dict[str, float]) -> dict[str, tuple]:
    known = [i for i in ref if ref[i]["label"] != "unsure"]
    said = [i for i in known if i in flagged]
    out = {
        IN_SCOPE: share([(ref[i]["label"] == "in_scope", weight[i]) for i in said]),
        "flagged places that roast": share([(ref[i]["kind"] == "roaster", weight[i]) for i in said]),
        WRONG: share([(ref[i]["kind"] in ("cafe", "reseller"), weight[i]) for i in said]),
        FOUND: share([(i in flagged, weight[i]) for i in known if ref[i]["label"] == "in_scope"]),
    }
    for name, got in out.items():
        print(f"{name:30} {got[3]}")
    print(
        f"{'labeled unsure, left out':30} {len(ref) - len(known)}, {len(set(ref) & flagged - set(known))} flagged"
    )
    return out


def flagged_in(site: dict, products: dict, search: dict, places: list[dict]) -> tuple[set[str], set[str]]:
    """The places the rule flags, and those the first rule did."""
    name = names(site, products, places)
    need = {i for i, s in site.items() if needs_search(s, name[i]) or (sells(s) and not s["roast_phrases"])}
    if missing := need - set(search):
        sys.exit(f"{len(missing)} places that need a search have none")
    return (
        {i for i, s in site.items() if flag(s, search.get(i), name[i])},
        {i for i, s in site.items() if first_flag(s, search.get(i))},
    )


# --- the sealed test set -----------------------------------------------------------------------------------------


def draw(frame_path: str) -> None:
    frame = json.loads(Path(frame_path).read_text())
    seen = {group(i["domain"]) for f in ("train", "validation") for i in items(OLD / f"items_{f}.json")}
    seen |= {group(i["domain"]) for i in items(SPENT)}
    pool: dict[str, list[str]] = defaultdict(list)
    taken: set[str] = set()
    for host in sorted(frame, key=lambda h: _hash("roast-check-draw", h)):
        g = group(host)
        if g in taken or g in seen or any(p[4] in SEEN_STATES for p in frame[host]):
            continue
        taken.add(g)
        pool[stratum(host, frame[host])].append(host)
    out, sizes = [], {}
    for s, n in SAMPLE.items():
        test = [h for h in pool[s] if in_test(h)]
        chosen = test[:n]
        sizes[s] = {"population": len(pool[s]), "test_partition": len(test), "drawn": len(chosen)}
        for h in chosen:
            name, _, _, city, state = frame[h][0][:5]
            out.append({"id": "rc-" + _hash("roast-check-id", h)[:8], "domain": h, "name": name, "city": city,
                        "state": state, "stratum": s})  # fmt: skip
    out.sort(key=lambda r: r["id"])
    (D / "items_test.json").write_text(json.dumps(out, indent=0) + "\n")
    (D / "strata_test.json").write_text(json.dumps(sizes, indent=1) + "\n")
    print(sizes)


def _strata() -> tuple[dict[str, str], dict]:
    where = {i["id"]: i["stratum"] for i in items(D / "items_test.json")}
    return where, json.loads((D / "strata_test.json").read_text())


def to_label(flagged: set[str]) -> dict[str, float]:
    """Every flagged place and a random part of the others, each with the candidates it stands for."""
    where, sizes = _strata()
    weight = {}
    for s, size in sizes.items():
        if not size["drawn"]:
            continue
        each = size["population"] / size["drawn"]
        others = sorted(
            (i for i in where if where[i] == s and i not in flagged),
            key=lambda i: _hash("roast-check-label", i),
        )
        part = others[: UNFLAGGED[s]]
        weight |= {i: each for i in flagged if where[i] == s}
        weight |= {i: each * len(others) / len(part) for i in part}  # no others: part is empty too
    return weight


def _write(path: str, lines: list[dict]) -> None:
    Path(path).write_text("".join(json.dumps(x) + "\n" for x in lines))
    print(len(lines), "places")


def shops(site: dict, places: list[dict]) -> list[dict]:
    """The input of product_check.py: the shops on a platform whose product list can be read."""
    return [
        {
            "id": i["id"],
            "domain": i["domain"],
            "host": site[i["id"]]["final_host"],
            "platform": by.split(":")[1],
        }
        for i in places
        if sells(site[i["id"]]) and (by := site[i["id"]]["sells_bags"]["by"]).startswith("catalog:")
    ]


def final(site: dict, products: dict, search: dict, settled: str) -> None:
    flagged, first = flagged_in(site, products, search, items(D / "items_test.json"))
    weight, ref = to_label(flagged | first), {r["id"]: r for r in items(Path(settled))}
    if set(ref) != set(weight):
        sys.exit("the labels aren't those of the places to label")
    where, _ = _strata()
    print("labeled", len(ref), "flagged by stratum", dict(Counter(where[i] for i in flagged)))
    got = report(ref, flagged, weight)
    right, wrong, found = (got[k][:3] for k in (IN_SCOPE, WRONG, FOUND))
    passed = (
        right[0] >= 0.95 and right[1] >= 0.88 and wrong[0] <= 0.03 and wrong[2] <= 0.08 and found[0] >= 0.40
    )
    print("PASS" if passed else "FAIL")
    print("\nthe first rule, to compare")
    report(ref, first, weight)


def main(argv: list[str]) -> None:
    match argv:
        case ["score", site, products, search, name] if name in ("train", "validation"):
            ref, places = labels(name), items(OLD / f"items_{name}.json")
            for flagged in flagged_in(rows(site), rows(products), rows(search), places):
                report(ref, flagged, dict.fromkeys(ref, 1.0))
        case ["draw", frame]:
            draw(frame)
        case ["shops", site, out, *places] if len(places) < 2:
            _write(
                out,
                shops(rows(site), list(rows(places[0]).values()) if places else items(D / "items_test.json")),
            )
        case ["search", site, products, out]:
            got, places = rows(site), items(D / "items_test.json")
            name = names(got, rows(products), places)
            keep = ("id", "name", "city", "state", "domain")
            _write(
                out, [{k: i[k] for k in keep} for i in places if needs_search(got[i["id"]], name[i["id"]])]
            )
        case ["sample", site, products, search, out]:
            both = flagged_in(rows(site), rows(products), rows(search), items(D / "items_test.json"))
            ids = sorted(to_label(both[0] | both[1]))
            Path(out).write_text(json.dumps(ids) + "\n")
            print(len(both[0]), "flagged,", len(both[1]), "by the first rule,", len(ids), "to label")
        case ["final", site, products, search, settled]:
            final(rows(site), rows(products), rows(search), settled)
        case _:
            sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
