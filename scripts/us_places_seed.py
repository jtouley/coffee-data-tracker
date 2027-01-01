"""Write config/seeds/us_places.csv from the Census Bureau's Gazetteer places file (public domain, a US
Government work).

    curl -O https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/2024_Gaz_place_national.zip
    unzip 2024_Gaz_place_national.zip
    uv run python scripts/us_places_seed.py 2024_Gaz_place_national.txt

Each place's name without its legal/statistical area description (LSAD: "Abbeville city" is Abbeville), one row per
(state, name): an alternate name in parentheses ("San Buenaventura (Ventura) city") is a row of its own, and so is
the city of a consolidated government ("Nashville-Davidson metropolitan government (balance)": Nashville). Only the
state and the name are kept: dbt's int_city_exact matches a roaster's city against them within its state.
"""

import csv
import re
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "config" / "seeds" / "us_places.csv"
# The Gazetteer's LSAD codes and the words each adds to a place's name.
LSAD = {"57": "CDP", "25": "city", "43": "town", "47": "village", "21": "borough", "55": "comunidad",
        "62": "zona urbana", "35": "metro township", "37": "municipality", "53": "city and borough",
        "UG": "unified government", "UC": "urban county", "MG": "metropolitan government",
        "CG": "consolidated government", "CN": "corporation", "00": ""}  # fmt: skip
# Consolidated governments: the city is the name before the county's ("Athens-Clarke County", "Louisville/Jefferson
# County metro government").
CONSOLIDATED = {"UG", "UC", "MG", "CG", "00"}


def names(name: str, lsad: str) -> set[str]:
    name = re.sub(r" \(balance\)$", "", name)
    # the row's own LSAD first; a "(balance)" row (LSAD 00) can end in any of them, or in "metro government"
    for suffix in [LSAD[lsad]] + sorted({*LSAD.values(), "metro government"} - {""}, key=len, reverse=True):
        if suffix and name.endswith(" " + suffix):
            name = name[: -len(suffix) - 1]
            break
    out = set()
    m = re.fullmatch(r"(.+?) \((.+)\)", name)
    if m:
        out |= {m.group(1), m.group(2)}
    else:
        out.add(name)
    if lsad in CONSOLIDATED:
        out |= {re.split(r"[-/,]", n)[0].strip() for n in list(out)}
    return {n for n in out if n}


def main(path: str) -> None:
    rows = set()
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            r = {k.strip(): v.strip() for k, v in r.items()}
            rows |= {(r["USPS"], n) for n in names(r["NAME"], r["LSAD"])}
    with OUT.open("w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["state", "name"])
        w.writerows(sorted(rows))
    print(f"{len(rows)} rows -> {OUT}")


if __name__ == "__main__":
    main(sys.argv[1])
