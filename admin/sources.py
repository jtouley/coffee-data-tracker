"""The Sources page: every roaster the registry lists (the served release's dim_roaster: the curated seed, issue
forms, discovery's roasteries), each inheriting the roaster flag, and discovery's whole source list (lake
`candidates`: every place a discovery run read, roasters and cafés), one row per place, with the owner's flag on it. Copied once per discovery run and served release into a local
DuckDB file and searched there, like the Catalog. Nothing here fetches any site: the hints are what discovery
recorded (the place's tag, "roast" in its name), and a hint never flags anything."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import cast

import duckdb
import pyarrow as pa

from coffeedata import quality
from coffeedata.lake import Lake, no_files
from coffeedata.registry import is_storefront_host, normalize_domain

from .catalog import FACET_VALUES, PAGE, Filters, _one
from .queries import safe_url, store_url

CACHE_VERSION = "v4"  # v4: the review list (found, why)
# A registry roaster with more stores than this is a chain unless the owner flags it otherwise: dbt's var
# chain_store_threshold (int_roaster_state.is_chain), which tests/test_admin_chains.py holds this to.
CHAIN_STORES = 20
# A registry roaster's chain status on the page (the column `chain`, a facet): the served release's (dim_roaster
# .is_chain: what customers get now) against the next Publish's (the owner's flag, else the store count). Codes, not
# words: the page words them (part_sources.html), so a wording change never touches the logic.
#   chain         a chain now and after the next Publish
#   to_chain      public now; a chain from the next Publish
#   to_not_chain  a chain now; not one from the next Publish
#   not_chain     flagged not a chain, and not one now
CHAIN_CODES = ("chain", "to_chain", "to_not_chain", "not_chain")
# The places a check couldn't settle, for the owner to decide (the Needs review view): what it found and why that
# wasn't enough. Evidence only: the owner's answer is a flag in the control plane, never an edit here.
REVIEW_FILE = Path(__file__).parent / "review_places.json"
REVIEW_FIELDS = ("roaster_id", "name", "city", "state", "found", "why", "checked")


def review_places(path: Path = REVIEW_FILE) -> tuple[dict, ...]:
    """The review list, checked: every field filled, one row per normalized storefront domain."""
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ValueError(f"{path.name}: not a list of places")
    for r in rows:
        date.fromisoformat(
            str(r.get("checked") or "1")
        )  # the day the evidence was read; ValueError when it isn't one
        d = str(r.get("roaster_id") or "")
        if (set(r) != set(REVIEW_FIELDS) or not all(isinstance(v, str) and v.strip() for v in r.values())
                or d != normalize_domain(d) or not is_storefront_host(d)):  # fmt: skip
            raise ValueError(f"{path.name}: not a place to review: {d or r}")
    if len({r["roaster_id"] for r in rows}) != len(rows):
        raise ValueError(f"{path.name}: a place is listed twice")
    return tuple(rows)


EMPTY = ("(select null::timestamptz as added_at, null::varchar as source, null::varchar as roaster_id, "
         "null::varchar as name, null::varchar as city, null::varchar as state, null::varchar as website, "
         "null::varchar[] as tags, null::boolean as roast_in_name where false)")  # fmt: skip


# The table's columns a click on the header sorts by (desktop), with the column each reads; `status` sorts the places
# to review first (and those with a hint first). Ties go by name, then domain.
COLUMNS = {"name": ("Name", "name"), "domain": ("Domain", "roaster_id"), "city": ("City", "city"),
           "state": ("State", "state"), "tag": ("Tag", "tag"), "hint": ("Hints", "hint"),
           "status": ("Status", "status"), "first_seen": ("First seen", "first_seen")}  # fmt: skip
# The phone sheet's sort options: (column, direction) each.
SORTS = {"status": ("Status, to review first", "status", "asc"), "name": ("Name", "name", "asc"),
         "state": ("State, then city", "state", "asc"), "newest": ("Newest listed", "first_seen", "desc")}  # fmt: skip


TO_REVIEW = "status in ('needs review', 'unreviewed')"


def order_by(sort: str, desc: bool) -> str:
    """SQL order for a column and direction."""
    if sort == "status":
        first = (
            f"{TO_REVIEW} asc, status desc"
            if desc
            else f"{TO_REVIEW} desc, status = 'needs review' desc, hint is null"
        )
    else:
        first = f"{COLUMNS[sort][1]} {'desc' if desc else 'asc'} nulls last"
        if sort == "state":
            first += ", city nulls last"
    return f"{first}, name, roaster_id"


@dataclass
class SourceFilters(Filters):
    FACETS = ("status", "chain", "origin", "tag", "state", "city")
    COLUMN = {f: f for f in FACETS}
    SEARCH = ("name", "roaster_id", "coalesce(city, '')")
    PRICES = False
    sort: str = "status"
    desc: bool = False
    review: bool = (
        False  # the Needs review view (?view=review): the review list alone, whatever else is asked
    )

    @classmethod
    def from_query(cls, params) -> SourceFilters:
        """A pasted address finds its place: `https://www.example.com/shop` searches for `example.com`."""
        f = cast(SourceFilters, super().from_query(params))
        if "://" in f.q or f.q.lower().startswith("www."):
            f.q = normalize_domain(f.q)
        sort, direction = params.get("sort") or "status", params.get("dir")
        if sort in SORTS:  # the phone sheet's options
            _, sort, default = SORTS[sort]
            direction = direction or default
        f.sort = sort if sort in COLUMNS else "status"
        f.desc = direction == "desc"
        f.review = params.get("view") == "review"
        return f

    def sheet_sort(self) -> str | None:
        """The phone sheet's option for this order, if it is one."""
        return next((k for k, (_, c, d) in SORTS.items() if (c, d == "desc") == (self.sort, self.desc)), None)

    def in_use(self) -> int:
        """How many filters and orders the panel has applied (the button's count)."""
        return len(self.values) + (self.sort != "status" or self.desc)


# A place's status, over `places p left join flags f`. Every registry roaster inherits the roaster flag; an explicit
# flag, either way, wins. An unflagged place on the review list needs the owner's review.
STATUS = """case when f.flag = 'not_roaster' then 'not a roaster' when f.flag = 'roaster' then 'roaster'
                 when p.in_registry then 'roaster (inherited)' when p.why is not null then 'needs review'
                 else 'unreviewed' end"""


def _flags(con: duckdb.DuckDBPyConnection, flags: dict[str, dict]) -> None:
    """The control plane's latest flag per place, as the table `flags`."""
    con.register("flags", pa.table({
        "roaster_id": list(flags), "flag": [v["flag"] for v in flags.values()],
        "batch_id": [v["batch_id"] for v in flags.values()],
    }, schema=pa.schema([("roaster_id", pa.string()), ("flag", pa.string()), ("batch_id", pa.string())])))  # fmt: skip


class SourceList:
    """One local DuckDB file per discovery run and served release, made on first use."""

    def __init__(self, lake: Lake, cache_dir: Path, review: tuple[dict, ...] = ()):
        self.lake, self.dir, self.places = lake, Path(cache_dir), review
        self.lock = threading.Lock()

    def _files(self, con) -> list[str]:
        """The candidates files, from one listing per source (no read of them): the copy's key and its input."""
        files: list[str] = []
        for pattern in self.lake.sources("candidates"):
            try:
                files += [r[0] for r in con.execute("select file from glob(?)", [pattern]).fetchall()]
            except Exception as e:  # noqa: BLE001 - duckdb.IOException; the table has no files yet
                if not (no_files(e) or "HTTP 404" in str(e)):
                    raise
        return sorted(files)

    def ensure(self, served: str | None) -> Path:
        con = self.lake.connect()
        try:
            files = self._files(con)
        finally:
            con.close()
        review = json.dumps(self.places, sort_keys=True)
        key = hashlib.sha256(f"{CACHE_VERSION}|{'|'.join(files)}|{served}|{review}".encode()).hexdigest()[:16]
        path = self.dir / f"sources-{key}.duckdb"
        with self.lock:
            if path.exists():
                os.utime(path)
            else:
                self._make(path, served, files)
        return path

    def _make(self, path: Path, served: str | None, files: list[str]) -> None:
        """places: one row per domain of the source list, its latest record, when it was first and last listed,
        whether the latest run added it (new) or dropped it (gone), and whether the served release lists it."""
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.unlink(missing_ok=True)
        roasters = (quality.release_files(self.lake, served) if served else {}).get("dim_roaster")
        con = self.lake.connect(str(tmp))
        try:
            con.register("review", pa.table({c: [r[c] for r in self.places] for c in REVIEW_FIELDS},
                                            schema=pa.schema([(c, pa.string()) for c in REVIEW_FIELDS])))  # fmt: skip
            listed = ", ".join("'" + f.replace("'", "''") + "'" for f in files)
            scan = (
                f"read_parquet([{listed}], union_by_name = true, hive_partitioning = false)"
                if files
                else EMPTY
            )
            con.execute(f"create table c as select * from {scan} where roaster_id is not null")
            latest = _one(con, "select max(added_at)::varchar from c")
            reg = "select null::varchar as roaster_id, null::varchar as name, null::varchar as city, " \
                  "null::varchar as state, null::varchar as sources, null::integer as locations, " \
                  "null::bigint as coffees_listed, null::boolean as is_chain where false"  # fmt: skip
            if roasters:
                # the store count and the listed coffees, where the release has them (a release from before
                # dim_roaster carried them reads null: no count, so no chain by count)
                src = f"read_parquet('{roasters.replace(chr(39), chr(39) * 2)}', hive_partitioning = false)"
                have = {r[0] for r in con.execute(f"describe select * from {src}").fetchall()}
                more = ", ".join(f"{c}::{t} as {c}" if c in have else f"null::{t} as {c}"
                                 for c, t in (("locations", "integer"), ("coffees_listed", "bigint"),
                                              ("is_chain", "boolean")))  # fmt: skip
                reg = f"select roaster_id, roaster_name as name, city, state, sources, {more} from {src}"
            con.execute(f"""
                create table places as
                with runs as (select distinct added_at from c),
                last2 as (select max(added_at) as latest,
                                 (select max(added_at) from runs where added_at < (select max(added_at) from runs))
                                     as previous from runs),
                cand as (
                    select l.*, s.first_seen, s.last_seen from (
                        select * from c qualify row_number() over (partition by roaster_id
                                                                   order by added_at desc, source) = 1) l
                    join (select roaster_id, min(added_at) as first_seen, max(added_at) as last_seen
                          from c group by roaster_id) s using (roaster_id)),
                reg as ({reg})
                select coalesce(k.roaster_id, g.roaster_id, v.roaster_id) as roaster_id,
                       coalesce(g.name, k.name, v.name) as name, coalesce(g.city, k.city, v.city) as city,
                       coalesce(g.state, k.state, v.state) as state, k.website, v.found, v.why, v.checked,
                       case when list_contains(k.tags, 'coffee_roastery') then 'coffee_roastery'
                            when list_contains(k.tags, 'coffee_shop') then 'coffee_shop'
                            when list_contains(k.tags, 'cafe') then 'cafe' end as tag,
                       if(k.roast_in_name, 'roast in the name', null) as hint,
                       -- where it came from: the registry's sources (the seed's curated or manual, discovery's
                       -- overture or osm, ...) for a registry roaster, else the discovery run's; origin, the kinds
                       coalesce(g.sources, k.source, 'roast-check') as sources,
                       array_to_string(list_sort(list_distinct(list_transform(
                           string_split(coalesce(g.sources, k.source, 'roast-check'), '+'),
                           lambda x: regexp_replace(x, '-[0-9].*$', '')))), '+') as origin,
                       k.first_seen, k.last_seen,
                       case when k.first_seen = r.latest and r.previous is not null then 'new'
                            when k.last_seen < r.latest and k.last_seen >= r.previous then 'gone' end as change,
                       g.roaster_id is not null as in_registry, k.roaster_id is not null as listed, g.locations as stores, g.coffees_listed,
                       coalesce(g.is_chain, false) as published_chain
                from cand k full outer join reg g using (roaster_id)
                full outer join review v on v.roaster_id = coalesce(k.roaster_id, g.roaster_id)
                cross join last2 r""")
            con.execute("drop table c")
            con.execute("create table meta as select ? as latest_run, ? as served", [latest, served])
            con.execute("checkpoint")
        finally:
            con.close()
        os.replace(tmp, path)
        for p in sorted(self.dir.glob("sources-*.duckdb"), key=lambda p: p.stat().st_mtime, reverse=True)[2:]:
            if p != path:
                p.unlink(missing_ok=True)

    def review(self, served: str | None, flags: dict[str, dict] | None) -> dict:
        """The review list by name, each place with its status, and how many still need the owner's review. A place
        keeps its line once it is decided, so the answer shows and can be changed. `flags`: as in search()."""
        con = duckdb.connect(str(self.ensure(served)), read_only=True)
        try:
            _flags(con, flags or {})
            cur = con.execute(
                f"""select p.roaster_id, p.name, p.city, p.state, p.website, p.found, p.why, p.checked, p.listed, p.in_registry,
                           f.batch_id, {STATUS if flags is not None else "null::varchar"} as status
                    from places p left join flags f using (roaster_id) where p.why is not null order by 2, 1"""
            )
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
        finally:
            con.close()
        for r in rows:
            r["url"] = safe_url(r["website"]) or store_url(r["roaster_id"])
            r["checked"] = f"{date.fromisoformat(r['checked']):%d %b %Y}"
        return {"rows": rows, "review": True, "left": sum(r["status"] == "needs review" for r in rows)}

    def search(self, served: str | None, f: SourceFilters, flags: dict[str, dict] | None,
               chains: dict[str, dict] | None = None) -> dict:  # fmt: skip
        """The places matching `f` (a page of them), counts by status and of the latest run's changes, and each
        facet's values. `flags`: the control plane's latest flag per place; None when it couldn't be read, and then
        no place has a status (an inherited or unreviewed label could be wrong). `chains`: the owner's chain flags
        (control plane); None when they couldn't be read, and then no registry roaster says whether it is a chain."""
        if f.review:
            return self.review(served, flags)
        known = flags is not None
        if flags is None:
            flags = {}
            f.values.pop("status", None)
        if chains is None or not known:
            chains = None
            f.values.pop("chain", None)
        path = self.ensure(served)
        con = duckdb.connect(str(path), read_only=True)
        try:
            _flags(con, flags)
            con.register("chains", pa.table({
                "roaster_id": list(chains or {}), "chain_flag": [v["flag"] for v in (chains or {}).values()],
                "chain_reason": [v["reason"] for v in (chains or {}).values()],
            }, schema=pa.schema([("roaster_id", pa.string()), ("chain_flag", pa.string()), ("chain_reason", pa.string())])))  # fmt: skip
            # A registry roaster's chain status (CHAIN_CODES): the served release's against the next Publish's (the
            # owner's flag, else its store count, CHAIN_STORES). Only a chain, or a flagged non-chain, has one.
            nxt = f"coalesce(h.chain_flag = 'chain', p.stores > {CHAIN_STORES}, false)"
            chain = (f"""case when not p.in_registry then null
                             when p.published_chain and {nxt} then 'chain'
                             when {nxt} then 'to_chain'
                             when p.published_chain then 'to_not_chain'
                             when h.chain_flag = 'not_chain' then 'not_chain' end"""
                     if chains is not None else "null::varchar")  # fmt: skip
            status = STATUS if known else "null::varchar"
            view = (f"(select p.*, f.batch_id, {status} as status, {chain} as chain, h.chain_flag, h.chain_reason "
                    "from places p left join flags f using (roaster_id) left join chains h using (roaster_id))")  # fmt: skip
            where, params = f.where()
            total = _one(con, f"select count(*) from {view}")
            matching = _one(con, f"select count(*) from {view} {where}", params)
            cur = con.execute(
                f"""select roaster_id, name, city, state, website, tag, hint, sources, status, change, batch_id,
                           in_registry, listed, first_seen, last_seen, stores, coffees_listed, published_chain, chain,
                           chain_flag, chain_reason from {view} {where}
                    order by {order_by(f.sort, f.desc)}
                    limit {PAGE} offset {(f.page - 1) * PAGE}""",
                params,
            )
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
            for r in rows:
                r["url"] = safe_url(r["website"]) or store_url(r["roaster_id"])
            facets = {}
            for name in SourceFilters.FACETS:
                w, p = f.where(skip=name)
                facets[name] = con.execute(
                    f"""select coalesce({name}::varchar, '(none)'), count(*) as n from {view} {w}
                        group by 1 order by n desc, 1 limit {FACET_VALUES}""",
                    p,
                ).fetchall()
            # a chain status is a word on a few registry roasters, so "(none)" (every other place) is no facet value
            facets["chain"] = [(v, k) for v, k in facets["chain"] if v != "(none)"]
            counts = {k: dict(con.execute(f"select coalesce({k}, ''), count(*) from {view} group by 1").fetchall())
                      for k in ("status", "change", "chain")}  # fmt: skip
            latest_run, served_build = con.execute("select * from meta").fetchone() or (None, None)
            reviewed = _one(con, f"select count(*) from {view} where why is not null") if known else 0
            meta = {"latest_run": latest_run, "served": served_build}
            return {"total": total, "matching": matching, "rows": rows, "facets": facets, "counts": counts,
                    "meta": meta, "reviewed": reviewed, "page": f.page, "pages": max(1, -(-matching // PAGE))}  # fmt: skip
        finally:
            con.close()
