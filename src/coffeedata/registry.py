"""Which roasters exist (seed list + lake additions) and what state each is in (derived from history).

`config/roasters.csv` is the curated seed: one row per roaster website, keyed by its normalized domain
(`roaster_id`). Its `platform`/`final_host`/`last_probed` columns are the probe results from when the seed was
built; any probe recorded in the lake supersedes them. Nothing here is mutated by a pipeline run.
"""

from __future__ import annotations

import csv
import logging
import re
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from . import classify, dbt_sql, products
from .lake import SCHEMAS, Lake, retry_transient
from .models import Roaster

log = logging.getLogger(__name__)
SEED = Path("config/roasters.csv")
SEED_FIELDS = [
    "roaster_id",
    "name",
    "city",
    "state",
    "sources",
    # the store count (US Overture roastery places listing the site, discover.overture): dbt's dec_roaster_crawl calls
    # a roaster with more than chain_store_threshold of them a chain, unless config/seeds/chain_overrides.csv says not
    "locations",
    "confidence",
    "tagged_roastery",
    "roast_in_name",
    "opted_out",
    "final_host",
    "platform",
    "last_probed",
    "country",  # ISO 3166-1 alpha-2 (US unless a hand-checked correction says otherwise); dbt publishes US only
    "alias_of",  # hand-checked: the roaster_id that serves this same store (a rebrand that doesn't redirect)
]

ROOT = Path(__file__).resolve().parents[2]
# Hosts many unrelated domains resolve to, one list for dbt and the crawl: dbt's seed shared_hosts (kinds
# not_a_roaster, platform, parked, shortener, directory; a host covers its subdomains). Sharing one is no evidence of
# one store, so such a host never groups roasters (dbt/macros/roaster_alias.sql).
SHARED_HOSTS_CSV = ROOT / "config" / "seeds" / "shared_hosts.csv"


# The roasters called a chain, or none, by hand. The build reads the published chain flags in its place, once there are any.
CHAINS_CSV = ROOT / "config" / "seeds" / "chain_overrides.csv"


def _shared_hosts() -> list[dict]:
    with SHARED_HOSTS_CSV.open(newline="") as f:
        return list(csv.DictReader(f))


# Hosts that are never a roaster's own storefront (full suffixes): the seed's not_a_roaster rows (social, listing and
# ordering sites; its note column says why an entry is there).
NOT_A_ROASTER_SITE = tuple(r["host"] for r in _shared_hosts() if r["kind"] == "not_a_roaster")

MAX_FAILURES = 3


def normalize_domain(d: str) -> str:
    d = d.strip().lower()
    d = re.sub(r"^[a-z]+://", "", d).split("/")[0].split("?")[0].split(":")[0].strip(".")
    return re.sub(r"^(www\d?|locations|shop|store)\.", "", d)


def host_key(host: str) -> str:
    """One store's key from a resolved host: normalize_domain (www.Jonescoffeeroasters.com and jonescoffeeroasters.com
    are one store). dbt's host_key macro (dbt/macros/roaster_alias.sql) is the same rule in SQL; tests/test_registry.py
    checks the two agree."""
    return normalize_domain(host)


def within(host: str, hosts: Collection[str]) -> bool:
    """The host is one of `hosts` (host_keys), or under one: order.roaster.com is roaster.com's."""
    labels = host_key(host).split(".")
    return any(".".join(labels[i:]) in hosts for i in range(len(labels)))


def not_a_roaster_site(domain: str) -> bool:
    """The domain is, or is under, a NOT_A_ROASTER_SITE host."""
    return any(domain == s or domain.endswith("." + s) for s in NOT_A_ROASTER_SITE)


def is_storefront_host(domain: str) -> bool:
    """A domain that can be a roaster's own storefront: not a NOT_A_ROASTER_SITE host, and never a host only the
    scheduled importers job may fetch (http.schedule_only_host: Royal Coffee), so discovery and add-roaster refuse it.
    Never an IP address either (netguard.ip_literal): a roaster has a name, and the crawler refuses addresses."""
    from .http import schedule_only_host
    from .netguard import ip_literal

    return (
        "." in domain
        and not ip_literal(domain)
        and not not_a_roaster_site(domain)
        and not schedule_only_host(domain)
    )


def load_seed(path: Path = SEED) -> list[dict]:
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


# --- current state -----------------------------------------------------------------------------------

# What the crawl alone asks of the build's tables: how often a roaster failed since it last answered, which sets how
# long to wait before probing it again (cli.unreachable_backoff_days). Failed probes: since its last ok one (all of
# them, if none was). Failed runs: since that probe too (since the seed's probe date when the lake has none), since a
# store whose home page answers but whose catalog keeps failing or refusing us backs off as well.
STATE_SQL = """
with failed_probes as (
    select p.roaster_id, count(*) as failed_probes
    from int_site_probes as p
    left join int_last_good_probe as g on g.roaster_id = p.roaster_id
    where p.status <> 'ok' and (g.probed_at is null or p.probed_at > g.probed_at)
    group by p.roaster_id
),
failed_runs as (
    select ru.roaster_id, count(*) as failed_runs
    from int_roaster_runs as ru
    inner join int_registry as r on r.roaster_id = ru.roaster_id
    left join int_last_good_probe as g on g.roaster_id = ru.roaster_id
    where not ru.ok
      and case when g.probed_at is not null then ru.last_at > g.probed_at
               when r.seed_probed is not null then ru.run_date > r.seed_probed
               else true end
    group by ru.roaster_id
)
select
    s.roaster_id, s.roaster_name as name, s.city, s.state, s.locations, s.opted_out, s.host, s.platform,
    s.last_probed, coalesce(p.failed_probes, 0) as failed_probes, coalesce(f.failed_runs, 0) as failed_runs,
    s.status, s.canonical_roaster_id
from dec_roaster_state as s
left join failed_probes as p on p.roaster_id = s.roaster_id
left join failed_runs as f on f.roaster_id = s.roaster_id
order by s.roaster_id
"""


def seed_list(path: Path) -> str:
    """A list kept in this repository as a relation, each value as its text: raw roaster_list or chain_overrides, as
    dbt's macro `lake` reads it."""
    return dbt_sql.macros().handed_file(str(path))


def state_models(
    lake: Lake, seed: Path, sources: list[str] | None = None, dropped: frozenset[str] | set[str] = frozenset()
) -> dbt_sql.Models:
    """The build's roaster state (dec_roaster_state) worked out from the lake as it is now, by the build's own files,
    so the crawl and the build agree on every roaster, its status and its store.

    `sources`: places of the source list (`candidates`) the published snapshot flags as roasters (flagged_sources):
    the registry includes them, as if discovery had added them, so the probe and the crawl pick them up. Any other
    place of the source list is never probed or crawled. `dropped`: roaster_ids the snapshot flags not a roaster,
    left out before the stores are decided."""
    listed = {"roaster_list": seed, "chain_overrides": CHAINS_CSV}
    con = lake.connect()
    con.execute(f"create temp table int_fetch_coffees ({FETCH_COFFEES})")
    given = {"int_fetch_coffees"}
    if not sources:  # no place to look up: the source list is not read, nor missed in a lake without one
        con.register("no_candidates", SCHEMAS["candidates"].empty_table())
        con.execute("create temp table base_candidates as from no_candidates")
        given.add("base_candidates")
    models = dbt_sql.Models(
        con,
        lambda table: seed_list(listed[table]) if table in listed else lake.scan(table),
        {
            "max_failures": MAX_FAILURES,
            "source_roasters": sources or [],
            "not_roasters": sorted(dropped),
        },
        given=given,
    )
    models.make("int_last_ok_fetch")
    if count_last_ok(lake, con):
        models.again("int_fetches", "int_last_ok_fetch")
    models.make("dec_roaster_state")
    return models


FETCH_COFFEES = "roaster_id varchar, batch_id varchar, coffees bigint"

# The products of each roaster's last ok fetch whose crawl recorded no coffee count (fetches.coffees is null: an ELT
# crawl doesn't classify). Older fetches keep the count their crawl recorded.
LAST_OK_PRODUCTS_SQL = r"""
select s.roaster_id, s.batch_id, s.title, s.product_type, s.tags, list_transform(s.variants, lambda v: v.grams) as grams,
       s.body_hash, b.body_text
from {snapshots} s
join int_last_ok_fetch lo on s.roaster_id = lo.roaster_id and s.batch_id = lo.batch_id and lo.coffees is null
left join (select body_hash, min(body_text) as body_text from {bodies} group by body_hash) b on b.body_hash = s.body_hash
-- a batch holds one row per product; the order only makes a repeat pick the same row
qualify row_number() over (
    partition by s.roaster_id, s.product_id order by s.fetched_at desc, md5(cast(to_json(s) as varchar))
) = 1
"""


def count_last_ok(lake: Lake, con) -> int:
    """Fills int_fetch_coffees for the last ok fetches whose crawl recorded no count (ELT), counted as dbt's
    int_fetch_coffees counts them (classify.is_coffee, the rules alone, no verdicts): that model does every fetch,
    which is the build's work and not the crawl's. Returns how many fetches that is."""
    n: Counter = Counter()
    if not con.execute(
        "select count(*) from int_last_ok_fetch where coffees is null and products > 0"
    ).fetchone()[0]:
        return 0
    sql = LAST_OK_PRODUCTS_SQL.format(snapshots=lake.scan("snapshots"), bodies=lake.scan("bodies"))
    for rid, batch, title, ptype, tags, grams, bh, body in con.execute(sql).fetchall():
        n[(rid, batch)] += classify.is_coffee(products.item(title, ptype, tags, grams, bh, body))
    if n:
        con.executemany("insert into int_fetch_coffees values (?, ?, ?)", [(*k, v) for k, v in n.items()])
    return len(n)


def same_store(probed: list[str], before: list[RoasterState], after: list[RoasterState]) -> dict[str, str]:
    """The probe's report of a domain that only adds a store twice: each probed roaster that is an alias in the state
    after the probe (registry.current, so the crawl's own rule) and wasn't one of the same store before, mapped to its
    canonical id. Such a domain (often an old or a cafe domain that redirects to the shop) is never crawled or
    published; the probe job records the list (detail `same_store`) so the owner sees what discovery tried to add. An
    alias probed again and still an alias isn't listed again."""
    was = {s.roaster.roaster_id: s.canonical_roaster_id for s in before if s.status == "alias"}
    now = {s.roaster.roaster_id: s for s in after}
    out = {}
    for rid in probed:
        s = now.get(rid)
        if (
            s is not None
            and s.status == "alias"
            and s.canonical_roaster_id
            and was.get(rid) != s.canonical_roaster_id
        ):
            out[rid] = s.canonical_roaster_id
    return dict(sorted(out.items()))


@dataclass
class RoasterState:
    roaster: Roaster
    status: str
    last_probed: str | None
    # the roaster_id its store is crawled and published under (itself unless status is alias); None where unknown
    canonical_roaster_id: str | None = None
    # probes that failed since its last ok one (all, if none was), and crawl runs that failed since that probe (or
    # the seed's): together, an unreachable roaster's re-probe backoff (cli.unreachable_backoff_days)
    failed_probes: int = 0
    failed_runs: int = 0


UNREAD = object()  # a served snapshot not read yet (read_served reads it)


def read_served(lake: Lake) -> dict | None | bool:
    """The served build's snapshot (None: nothing served), or False when it can't be read (logged): the crawl
    then runs as before the owner's flags. Read once per job and passed down (current, ingest.crawl_off)."""
    from . import decisions

    try:
        return retry_transient(decisions.served_doc, lake)
    except Exception as e:  # noqa: BLE001 - logged; the registry and the crawl stay as they were without the flags
        log.warning("the served snapshot wasn't read (%s): no flags apply", type(e).__name__)
        return False


def current(lake: Lake, seed: Path | None = None, also: list[str] | tuple[str, ...] = (),
            doc: object = UNREAD, dropped: frozenset[str] | set[str] = frozenset()) -> list[RoasterState]:  # fmt: skip
    """Every roaster's state now. Retried on a transient connection error to a remote lake (lake.retry_transient):
    it is each crawl job's first read of the hf:// lake. `also`: places of the source list to include as if flagged
    (the admin's Pull now crawls a place the owner flagged before a draft of it is published). `dropped`: more
    roaster_ids to leave out as not roasters, beside the snapshot's flags."""
    added, flagged = source_flags(lake, doc)
    added = added + [d for d in also if d not in added]
    return retry_transient(_current, lake, seed or SEED, added, flagged | set(dropped))


def source_flags(lake: Lake, doc: object = UNREAD) -> tuple[list[str], set[str]]:
    """The owner's flags from the published snapshot (the admin's Sources page): the source-list places flagged
    roaster, which the registry adds, and the registry roasters flagged not a roaster, which it drops. Every other
    registry roaster inherits the roaster flag, so with no flags the registry is exactly what it was. A snapshot
    that can't be read applies none: the registry as it was before the flags."""
    from . import decisions

    doc = read_served(lake) if doc is UNREAD else doc
    if doc is False:
        return [], set()
    return decisions.source_roasters(doc), set(decisions.not_roasters(doc))  # type: ignore[arg-type]


def _current(
    lake: Lake, seed: Path, added: list[str] | None = None, dropped: frozenset[str] | set[str] = frozenset()
) -> list[RoasterState]:
    cur = state_models(lake, seed, added, dropped).con.execute(STATE_SQL)
    cols = [d[0] for d in cur.description]
    out = []
    from .http import schedule_only_host

    for row in cur.fetchall():
        r = dict(zip(cols, row, strict=True))
        # A platform or vendor site (an older seed, or a lake registry row) is no roaster. dbt keeps it in
        # dim_roaster, but never groups it with a store (dec_on_shared_hosts), so leaving it out here moves no other.
        if not_a_roaster_site(r["roaster_id"]):
            continue
        # a host only the scheduled importers job may fetch is never a roaster, from the seed or a lake addition
        if schedule_only_host(r["roaster_id"]) or schedule_only_host(r["host"]):
            continue
        roaster = Roaster(
            roaster_id=r["roaster_id"],
            name=r["name"] or r["roaster_id"],
            city=r["city"] or "",
            state=r["state"] or "",
            host=r["host"],
            platform=r["platform"] or "",
        )
        out.append(
            RoasterState(
                roaster,
                r["status"],
                str(r["last_probed"]) if r["last_probed"] else None,
                r["canonical_roaster_id"],
                int(r["failed_probes"] or 0),
                int(r["failed_runs"] or 0),
            )
        )
    return out
