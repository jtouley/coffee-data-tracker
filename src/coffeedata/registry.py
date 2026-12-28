"""Which roasters exist (seed list + lake additions) and what state each is in (derived from history).

`config/roasters.csv` is the curated seed: one row per roaster website, keyed by its normalized domain
(`roaster_id`). Its `platform`/`final_host`/`last_probed` columns are the probe results from when the seed was
built; any probe recorded in the lake supersedes them. Nothing here is mutated by a pipeline run.
"""

from __future__ import annotations

import csv
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from . import classify, products
from .lake import Lake, retry_transient
from .models import Roaster

log = logging.getLogger(__name__)
SEED = Path("config/roasters.csv")
SEED_FIELDS = [
    "roaster_id",
    "name",
    "city",
    "state",
    "sources",
    # the store count (US Overture roastery places listing the site, discover.overture): dbt's int_roaster_state calls
    # a roaster with more than chain_store_threshold of them a chain, unless dbt/seeds/chain_overrides.csv says not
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
SHARED_HOSTS_CSV = ROOT / "dbt" / "seeds" / "shared_hosts.csv"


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


ALIAS_MACROS = ROOT / "dbt" / "macros" / "roaster_alias.sql"


def alias_macros():
    """dbt/macros/roaster_alias.sql as a jinja2 module (host_key, is_shared_host, is_publishable, roaster_canonical):
    the one statement of the alias rule, which dbt calls in int_roaster_state and STATE_SQL renders here."""
    import jinja2

    env = jinja2.Environment(undefined=jinja2.StrictUndefined, autoescape=False)
    return env.from_string(ALIAS_MACROS.read_text()).module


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

STATE_SQL = r"""
with seed as (
    select roaster_id, name, coalesce(nullif(city, ''), null) as city, nullif(state, '') as state,
           coalesce(try_cast(locations as integer), 1) as locations, coalesce(opted_out, 'false') = 'true' as opted_out,
           nullif(final_host, '') as final_host,
           nullif(platform, '') as platform, try_cast(nullif(last_probed, '') as date) as last_probed,
           sources, nullif(country, '') as country, nullif(lower(trim(alias_of)), '') as alias_of
    from read_csv(?, header = true, all_varchar = true)
),
added as (
    -- ties broken as in dbt's stg_registry and dim_roaster. The two agree on every roaster's status and canonical id
    -- (tests/test_dbt.py), not on names: dbt takes name, city and state from open sources only for a roaster one
    -- knows (#90), and this, which only picks what to crawl and publishes nothing, takes the newest from any source
    select roaster_id, arg_max(name, (added_at, name)) as name, arg_max(city, (added_at, city)) as city,
           arg_max(state, (added_at, state)) as state, max(locations) as locations, bool_or(opted_out) as opted_out,
           string_agg(distinct source, '+' order by source) as sources, min(added_at) as first_added
    from {registry} where roaster_id is not null group by roaster_id
),
-- Hosts many unrelated domains resolve to (dbt's seed shared_hosts); not_a_roaster ones are never a roaster.
shared_hosts as (select host, kind from read_csv('{shared_hosts}', header = true, all_varchar = true)),
roasters as (
    select coalesce(s.roaster_id, a.roaster_id) as roaster_id, coalesce(a.name, s.name) as name,
           coalesce(a.city, s.city) as city, {usps_state} as state,
           coalesce(s.locations, a.locations, 1) as locations,
           coalesce(a.opted_out, false) or coalesce(s.opted_out, false) as opted_out,
           s.final_host as seed_host, s.platform as seed_platform, s.last_probed as seed_probed,
           concat_ws('+', s.sources, a.sources) as sources, coalesce(s.country, 'US') as country, s.alias_of,
           a.first_added
    from seed s full outer join added a using (roaster_id)
    -- Dropped before the state and the stores are decided, so a dropped roaster never groups, as alias or
    -- canonical: a platform or vendor site (NOT_A_ROASTER_SITE: an older seed or a lake registry row), and any
    -- roaster the caller drops (registry.current's `dropped`: the admin's "not a roaster" flags, which dbt drops in
    -- stg_registry). dbt keeps NOT_A_ROASTER_SITE ids in dim_roaster, but the alias rule never groups them either
    -- (macro roaster_canonical: a shared host), so both sides decide every other roaster's store alike.
    where not exists (
        select 1 from shared_hosts sh
        where sh.kind = 'not_a_roaster'
          and (coalesce(s.roaster_id, a.roaster_id) = sh.host or ends_with(coalesce(s.roaster_id, a.roaster_id), '.' || sh.host))
    ){dropped}
),
-- A probe whose robots.txt didn't answer, or that a pause stopped (http_429, http_430, pause_<code>:
-- discover._refused), is no answer about the site: it doesn't count as probed, so the next probe run (stale-probe
-- selection reads last_probed) tries the roaster again.
probes as (
    select * from {probes}
    where roaster_id is not null and status not in ('robots_unavailable', 'http_429', 'http_430')
      and not starts_with(status, 'pause_')
),
last_probe as (
    select * from probes
    qualify row_number() over (partition by roaster_id order by probed_at desc, status, final_host, platform) = 1
),
last_good_probe as (
    select * from probes where status = 'ok'
    qualify row_number() over (partition by roaster_id order by probed_at desc, final_host, platform) = 1
),
-- Probes that failed since the roaster's last ok one (all of them, if none was ok): the re-probe backoff of an
-- unreachable roaster doubles with each (cli.probe_todo).
failed_probes as (
    select p.roaster_id, count(*) as failed_probes
    from probes p left join last_good_probe g using (roaster_id)
    where p.status <> 'ok' and (g.probed_at is null or p.probed_at > g.probed_at)
    group by p.roaster_id
),
fetches as (select * from {fetches} where roaster_id is not null),
-- Failure streaks count runs, not attempts: a run is ok if any attempt in it succeeded.
runs as (
    select roaster_id, run_date, bool_or(status = 'ok') as ok, max(fetched_at) as last_at,
           max(products) filter (where status = 'ok') as products,
           row_number() over (partition by roaster_id order by run_date desc) as rn
    from fetches group by roaster_id, run_date
),
recent as (
    select roaster_id, count(*) filter (where rn <= {k}) as attempts,
           count(*) filter (where rn <= {k} and not ok) as errors, max(last_at) as last_fetch,
           -- the first run that read a catalog (history: it only ever moves earlier), for the canonical id
           min(run_date) filter (where ok and products > 0) as first_catalog_run
    from runs group by roaster_id
),
-- Crawl runs that failed since the roaster's last ok probe (since the seed's probe date when the lake has none): a
-- store whose home page answers the probe but whose catalog keeps failing or refusing us backs off too.
failed_runs as (
    select r.roaster_id, count(*) as failed_runs
    from roasters r
    join runs ru using (roaster_id)
    left join last_good_probe g using (roaster_id)
    where not ru.ok
      and case when g.probed_at is not null then ru.last_at > g.probed_at
               when r.seed_probed is not null then ru.run_date > r.seed_probed
               else true end
    group by r.roaster_id
),
last_ok as (
    select * from fetches where status = 'ok'
    qualify row_number() over (partition by roaster_id order by fetched_at desc, batch_id desc) = 1
),
base as (
select
    r.roaster_id, r.name, r.city, r.state, r.locations, r.opted_out, r.sources, r.country, r.alias_of,
    r.first_added, rc.first_catalog_run, coalesce(g.final_host, r.seed_host, r.roaster_id) as host,
    -- A failed probe never erases a platform we already know; only fetch history decides unreachability.
    coalesce(g.platform, r.seed_platform) as platform,
    coalesce(cast(lp.probed_at as date), r.seed_probed) as last_probed,
    coalesce(fp.failed_probes, 0) as failed_probes,
    coalesce(fr.failed_runs, 0) as failed_runs,
    case
        when r.opted_out then 'opted_out'
        when rc.attempts >= {k} and rc.errors = rc.attempts
             and (lp.probed_at is null or lp.probed_at < rc.last_fetch or lp.status <> 'ok') then 'unreachable'
        when coalesce(g.platform, r.seed_platform) is null
             or coalesce(g.platform, r.seed_platform) like 'http\_%' escape '\' then 'unreachable'
        when lo.roaster_id is null then 'pending'
        when coalesce(lo.coffees, lc.coffees, 0) > 0 then 'active'  -- as recorded by the crawl, else counted
        when lo.products > 0 then 'no_coffee'
        else 'no_catalog'
    end as status
from roasters r
left join last_probe lp using (roaster_id)
left join last_good_probe g using (roaster_id)
left join failed_probes fp using (roaster_id)
left join failed_runs fr using (roaster_id)
left join recent rc using (roaster_id)
left join last_ok lo using (roaster_id)
left join last_ok_coffees lc using (roaster_id)  -- registered by connect_for_state
),
-- One store, one roaster_id: dbt/macros/roaster_alias.sql, rendered (alias_macros), so dbt's int_roaster_state
-- decides the same. Any roaster but its store's canonical id is an alias: never crawled (ingest.crawlable), still
-- probed, so it becomes its own store again if a later ok probe resolves it elsewhere.
canonical as (
{canonical}
)
select
    b.roaster_id, b.name, b.city, b.state, b.locations, b.opted_out, b.host, b.platform, b.last_probed,
    b.failed_probes, b.failed_runs,
    case when b.status <> 'opted_out' and c.canonical_roaster_id <> b.roaster_id then 'alias' else b.status end
        as status,
    c.canonical_roaster_id
from base b
join canonical c using (roaster_id)
"""


def state_sql(
    lake: Lake, sources: list[str] | None = None, dropped: frozenset[str] | set[str] = frozenset()
) -> str:
    """STATE_SQL over the lake. `sources`: places of the source list (`candidates`) the published snapshot flags as
    roasters (flagged_sources): the registry includes them, as if discovery had added them, so the probe and the
    crawl pick them up. Any other place of the source list is never probed or crawled. `dropped`: roaster_ids the
    snapshot flags not a roaster, left out before the stores are decided."""
    registry = lake.scan("registry")
    if sources:
        listed = ", ".join(f"'{_sql_str(d)}'" for d in sources)
        cols = "added_at, source, roaster_id, name, city, state, locations"
        registry = (f"(select {cols}, opted_out from {registry} "
                    f"union all select {cols}, false as opted_out "
                    f"from {lake.scan('candidates')} c where roaster_id in ({listed}) "
                    f"and not exists (select 1 from {registry} r where r.roaster_id = c.roaster_id "
                    f"and r.source is not distinct from c.source))")  # fmt: skip
    return STATE_SQL.format(
        registry=registry,
        probes=lake.scan("probes"),
        fetches=lake.scan("fetches"),
        k=MAX_FAILURES,
        shared_hosts=_sql_str(str(SHARED_HOSTS_CSV)),
        dropped=(
            "\n    and coalesce(s.roaster_id, a.roaster_id) not in ("
            + ", ".join(f"'{_sql_str(d)}'" for d in sorted(dropped))
            + ")"
            if dropped
            else ""
        ),
        canonical=alias_macros().roaster_canonical("base", "shared_hosts"),
        # the USPS code, as dbt's stg_registry writes it (Overture's older records say US-MI)
        usps_state=alias_macros().usps_state("coalesce(a.state, s.state)", "coalesce(s.country, 'US')"),
    )


def _sql_str(v: str) -> str:
    return v.replace("'", "''")


# The products of each roaster's last ok fetch whose crawl recorded no coffee count (fetches.coffees is null: an ELT
# crawl doesn't classify). Older fetches keep the count their crawl recorded.
LAST_OK_PRODUCTS_SQL = r"""
with last_ok as (
    select roaster_id, batch_id, coffees from {fetches} where roaster_id is not null and status = 'ok'
    qualify row_number() over (partition by roaster_id order by fetched_at desc) = 1
)
select distinct on (s.roaster_id, s.product_id) s.roaster_id, s.product_id, s.title, s.product_type, s.tags,
       list_transform(s.variants, lambda v: v.grams) as grams, s.body_hash, b.body_text
from {snapshots} s
join last_ok lo on s.roaster_id = lo.roaster_id and s.batch_id = lo.batch_id and lo.coffees is null
left join (select body_hash, any_value(body_text) as body_text from {bodies} group by 1) b using (body_hash)
"""


def connect_for_state(lake: Lake):
    """A connection with `last_ok_coffees` (roaster_id, coffees) registered for STATE_SQL: the coffees in each
    roaster's last ok fetch, counted as the crawl used to count them (classify.is_coffee, the rules alone, no
    verdicts), for a fetch whose crawl recorded no count (ELT). dbt's int_fetch_coffees counts the same way."""
    from collections import Counter

    import pyarrow as pa

    con = lake.connect()
    sql = LAST_OK_PRODUCTS_SQL.format(
        fetches=lake.scan("fetches"), snapshots=lake.scan("snapshots"), bodies=lake.scan("bodies")
    )
    n: Counter = Counter()
    for rid, _pid, title, ptype, tags, grams, bh, body in con.execute(sql).fetchall():
        n[rid] += classify.is_coffee(products.item(title, ptype, tags, grams, bh, body))
    schema = pa.schema([("roaster_id", pa.string()), ("coffees", pa.int64())])
    con.register(
        "last_ok_coffees", pa.table({"roaster_id": list(n), "coffees": list(n.values())}, schema=schema)
    )
    return con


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


# The platform connector that last read products from a roaster, when it is a specific one (not the generic crawl) and
# has not failed or come back empty since; and the host it read them at: that of the last ok probe that named the
# platform, else the seed's, if the seed names it.
WORKING_SQL = r"""
with last_read as (
    select roaster_id, arg_max(adapter, (fetched_at, batch_id)) as adapter, max(fetched_at) as read_at
    from {fetches} where status = 'ok' and products > 0 and adapter is not null group by roaster_id
)
select w.roaster_id, w.adapter, coalesce(
    (select arg_max(p.final_host, p.probed_at) from {probes} p
     where p.roaster_id = w.roaster_id and p.status = 'ok' and rtrim(p.platform, '?') = w.adapter),
    (select any_value(nullif(s.final_host, '')) from read_csv(?, header = true, all_varchar = true) s
     where s.roaster_id = w.roaster_id and rtrim(s.platform, '?') = w.adapter)
) as host
from last_read w
where w.adapter in ('shopify', 'woocommerce', 'squarespace', 'square_online')
  and not exists (
      select 1 from {fetches} f
      where f.roaster_id = w.roaster_id and f.adapter = w.adapter and f.fetched_at > w.read_at
  )
"""


def _keep_working(r: Roaster, working: dict[str, tuple[str, str | None]]) -> Roaster:
    """The roaster on the connector that works for it, when its latest probe would move it to the generic crawl. A
    probe names a store generic when the platform's catalog API didn't answer it, a passing timeout or refusal
    included, and the generic crawl often finds nothing there: four stores went from a full catalog to an empty one
    that way. The old connector is asked until it fails or reads nothing; then the probe's answer stands."""
    if r.adapter != "generic" or r.roaster_id not in working:
        return r
    adapter, host = working[r.roaster_id]
    return r.model_copy(update={"platform": adapter, "host": host or r.host})


def _current(
    lake: Lake, seed: Path, added: list[str] | None = None, dropped: frozenset[str] | set[str] = frozenset()
) -> list[RoasterState]:
    con = connect_for_state(lake)
    # the owner's not-a-roaster flags are dropped in the SQL, before the stores are decided (never probed or crawled)
    cur = con.execute(state_sql(lake, added, dropped) + " order by roaster_id", [str(seed)])
    cols = [d[0] for d in cur.description]
    rows = cur.fetchall()
    working_sql = WORKING_SQL.format(fetches=lake.scan("fetches"), probes=lake.scan("probes"))
    working = {
        rid: (adapter, host) for rid, adapter, host in con.execute(working_sql, [str(seed)]).fetchall()
    }
    out = []
    from .http import schedule_only_host

    for row in rows:
        r = dict(zip(cols, row, strict=True))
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
                _keep_working(roaster, working),
                r["status"],
                str(r["last_probed"]) if r["last_probed"] else None,
                r["canonical_roaster_id"],
                int(r["failed_probes"] or 0),
                int(r["failed_runs"] or 0),
            )
        )
    return out
