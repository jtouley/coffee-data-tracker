from pathlib import Path

import duckdb
import pytest

from coffeedata import registry

from .lakehelp import probe, product, run

SEED = Path(__file__).parent / "fixtures" / "roasters.csv"


def test_normalize_domain():
    assert registry.normalize_domain("https://WWW.Example.com/shop?x=1") == "example.com"
    assert registry.normalize_domain("locations.dutchbros.com") == "dutchbros.com"


@pytest.mark.parametrize(
    "host,ok",
    [
        ("joes.business.site", False),
        ("shop.square.site", False),
        ("x.order.online", False),
        ("instagram.com", False),
        ("linktr.ee", False),
        ("onyxcoffeelab.com", True),
        ("squareonecoffee.com", True),
        ("nodot", False),
    ],
)
def test_storefront_hosts(host, ok):
    assert registry.is_storefront_host(host) is ok


def test_seed_file_is_valid():
    rows = registry.load_seed()
    assert len(rows) > 1000 and len({r["roaster_id"] for r in rows}) == len(rows)


def status(lake, rid):
    return {s.roaster.roaster_id: s for s in registry.current(lake, SEED)}[rid]


def test_state_from_history(lake):
    rid = "onyxcoffeelab.com"
    assert status(lake, rid).status == "pending"  # seed platform, never fetched
    run(lake, "2026-10-26", rid, [product("1")])
    assert status(lake, rid).status == "active"
    # A failed probe never erases a known platform (review finding 10).
    probe(lake, "2026-11-01", rid, status="unreachable")
    s = status(lake, rid)
    assert s.status == "active" and s.roaster.platform == "shopify"
    # Unreachable only after 3 failed *runs*; retries inside one run don't count extra.
    for d in ("2026-11-02", "2026-11-02", "2026-11-09"):
        run(lake, d, rid, None, hour=12 + len(d) % 3)
    assert status(lake, rid).status == "active"
    run(lake, "2026-11-16", rid, None)
    assert status(lake, rid).status == "unreachable"
    run(lake, "2026-11-23", rid, [product("1", coffee=False)])
    assert status(lake, rid).status == "no_coffee"


def test_opt_out_via_lake(lake):
    from datetime import UTC, datetime

    lake.write(
        "registry",
        "registry/source=manual/x.parquet",
        [
            {
                "added_at": datetime.now(UTC),
                "source": "manual",
                "roaster_id": "vividcoffee.com",
                "opted_out": True,
            }
        ],
    )
    assert status(lake, "vividcoffee.com").status == "opted_out"


def test_state_codes_from_the_issue_form():
    import pytest

    from coffeedata.discover import state_code

    assert state_code("or") == "OR"
    assert state_code("Oregon") == "OR"
    assert state_code("Washington, DC") == "DC"
    assert state_code("D.C.") == "DC"
    assert state_code("Puerto Rico") == "PR"
    assert state_code("Washington") == "WA"
    assert state_code("  ") == ""
    for bad in ("Ontario", "XX", "Pu"):
        with pytest.raises(ValueError):
            state_code(bad)


def test_a_probe_without_robots_txt_is_not_an_answer(lake):
    rid = "onyxcoffeelab.com"
    probe(lake, "2026-11-01", rid)
    probe(lake, "2026-11-08", rid, status="robots_unavailable", platform="")
    s = status(lake, rid)
    # last_probed is what stale-probe selection reads: the roaster is probed again next run, not in 28 days
    assert s.last_probed == "2026-11-01" and s.roaster.platform == "shopify"


@pytest.mark.parametrize("pause", ["http_429", "http_430", "pause_503", "pause_500"])
def test_a_probe_a_pause_stopped_is_not_an_answer(lake, pause):
    # #255's review (M2): a 429 or 430 (Shopify's is IP-wide), or a 5xx that asked us to wait (pause_<code>, #208), is
    # a pause, not an answer about the site. It doesn't
    # count as probed, so the place is asked again at the normal cadence instead of waiting out the 7/14/28-day
    # backoff of an unreachable one
    rid = "onyxcoffeelab.com"
    probe(lake, "2026-11-01", rid)
    probe(lake, "2026-11-08", rid, status=pause, platform="")
    s = status(lake, rid)
    assert s.last_probed == "2026-11-01" and s.roaster.platform == "shopify" and s.failed_probes == 0


def add(lake, *rids):
    """Roasters discovery added to the lake registry (the fixture seed lists six)."""
    from datetime import UTC, datetime

    lake.write(
        "registry",
        f"registry/source=overture/{rids[0]}.parquet",
        [
            {"added_at": datetime(2026, 10, 1, tzinfo=UTC), "source": "overture", "roaster_id": r, "name": r}
            for r in rids
        ],
    )


HOSTS = [
    "www.Jonescoffeeroasters.com",  # Jones (eval/roaster_dedup): a capital J
    "jonescoffeeroasters.com",
    "shop.magnumcoffee.com:443",
    "https://WWW.Example.com/shop?x=1",
    "http://store.example.com.",
    ".www2.example.com",
    "locations.dutchbros.com",
    "Example.COM/path/to",
    "north-fork-coffee-roasters.myshopify.com",
    " www.example.com ",
    "shop.example.com?ref=1",
    "example.com:8080/x",
]


def test_host_key_is_one_store_whatever_the_case():
    assert registry.host_key("www.Jonescoffeeroasters.com") == registry.host_key("jonescoffeeroasters.com")
    assert registry.host_key("shop.magnumcoffee.com:443") == "magnumcoffee.com"


@pytest.mark.parametrize("host", HOSTS)
def test_the_sql_host_key_is_registry_host_key(host):
    """One rule (review of #137, L3): dbt's host_key macro, which STATE_SQL renders too, gives registry.host_key's
    key (normalize_domain) for every spelling of a host."""
    import duckdb

    sql = registry.alias_macros().host_key("?")
    got = duckdb.connect().execute(f"select {sql}", [host]).fetchall()[0][0]
    assert got == registry.host_key(host)


def test_shared_hosts_are_one_list():
    """dbt's seed shared_hosts is registry's list: NOT_A_ROASTER_SITE is its not_a_roaster rows."""
    rows = registry._shared_hosts()
    assert {r["kind"] for r in rows} <= {"not_a_roaster", "platform", "parked", "shortener", "directory"}
    assert len({r["host"] for r in rows}) == len(rows)
    assert {"facebook.com", "orderspoon.com"} <= set(registry.NOT_A_ROASTER_SITE)
    assert (
        "hugedomains.com" not in registry.NOT_A_ROASTER_SITE
    )  # parked: never groups, but discovery may list it


def test_the_probe_names_domains_that_became_aliases(lake):
    """The probe's same_store report is the crawl's own rule (registry.current after the probe, review of #137 M5): a
    rebrand and a newcomer that resolve to a store are listed; a roaster that is itself, a parked domain, a white
    label and an alias already known before the probe are not."""
    add(lake, "wonderstate.com", "bluechipcoffeeroaster.com", "jonescoffee.com", "jonescoffeeroasters.com",
        "kickapoocoffee.com", "parked.com", "deadshop.com", "piatanoirroast.com")  # fmt: skip
    run(lake, "2026-11-02", "wonderstate.com", [product("1")])
    run(lake, "2026-11-02", "bluechipcoffeeroaster.com", [product("1")])
    probe(lake, "2026-11-01", "jonescoffee.com", final_host="www.jonescoffeeroasters.com")
    probe(lake, "2026-11-01", "jonescoffeeroasters.com", final_host="jonescoffeeroasters.com")
    before = registry.current(lake, SEED)
    probe(lake, "2026-11-08", "kickapoocoffee.com", final_host="WonderState.com")  # a rebrand
    probe(lake, "2026-11-08", "wonderstate.com", final_host="wonderstate.com")  # itself
    probe(lake, "2026-11-08", "parked.com", final_host="expireddomains.com")  # a parked domain
    probe(lake, "2026-11-08", "deadshop.com", final_host="www.expireddomains.com")
    probe(lake, "2026-11-08", "piatanoirroast.com", final_host="piatanoirroast.com")  # white label
    probe(lake, "2026-11-08", "jonescoffee.com", final_host="www.jonescoffeeroasters.com")  # known alias
    after = registry.current(lake, SEED)
    probed = ["kickapoocoffee.com", "wonderstate.com", "parked.com", "deadshop.com", "piatanoirroast.com",
              "jonescoffee.com"]  # fmt: skip
    assert registry.same_store(probed, before, after) == {"kickapoocoffee.com": "wonderstate.com"}


def test_a_dropped_roaster_never_groups(lake):
    """A roaster the caller drops (the admin's "not a roaster" flag, review of #137 M1) is left out before the stores
    are decided: its other domain is its own store, not an alias of a roaster that isn't there."""
    add(lake, "wonderstate.com", "kickapoocoffee.com")
    run(lake, "2026-11-02", "wonderstate.com", [product("1")])
    # its catalog was read at the host it redirects to (a product's url is on the host the crawl read), so its move
    # is grandfathered and it is crawled once wonderstate.com is dropped
    run(
        lake,
        "2026-11-02",
        "kickapoocoffee.com",
        [product("1") | {"url": "https://wonderstate.com/products/h1"}],
    )
    probe(lake, "2026-11-01", "kickapoocoffee.com", final_host="wonderstate.com")
    states = {s.roaster.roaster_id: s for s in registry.current(lake, SEED)}
    assert (states["kickapoocoffee.com"].status, states["kickapoocoffee.com"].canonical_roaster_id) == (
        "alias",
        "wonderstate.com",
    )
    states = {s.roaster.roaster_id: s for s in registry.current(lake, SEED, dropped={"wonderstate.com"})}
    assert "wonderstate.com" not in states
    assert (states["kickapoocoffee.com"].status, states["kickapoocoffee.com"].canonical_roaster_id) == (
        "active",
        "kickapoocoffee.com",
    )


def test_only_and_a_retry_never_crawl_an_alias(lake):
    """`--only` ("Pull now") and a roaster already tried this run never crawl an alias (review of #137, L6)."""
    from coffeedata import ingest

    add(lake, "wonderstate.com", "kickapoocoffee.com")
    run(lake, "2026-11-02", "wonderstate.com", [product("1")])
    probe(lake, "2026-11-01", "kickapoocoffee.com", final_host="wonderstate.com")
    states, mode = ingest.select_states(lake, "2026-11-09", only="kickapoocoffee.com")
    assert (states, mode) == ([], "only")
    alias = next(s for s in registry.current(lake) if s.roaster.roaster_id == "kickapoocoffee.com")
    assert not ingest.crawlable(alias, {"kickapoocoffee.com"})


def test_an_alias_is_never_crawled():
    from coffeedata import ingest

    assert "alias" not in ingest.INGESTABLE


@pytest.mark.parametrize(
    "sources, roaster_open, record_open",
    [
        ("overture", True, True),
        ("overture-2026-09-17.0", True, True),
        ("curated", True, True),
        ("manual", True, True),
        ("curated+overture", True, False),
        # open only through its overture part: as a record's source it is not open (stg_registry_records)
        ("overture+osm", True, False),
        ("osm+overture-2026-09-17.0", True, False),
        ("osm", False, False),
        # a name that only starts like an open source is not one (#90)
        ("manual-osm-import", False, False),
        ("curated-from-osm", False, False),
        ("osm+manual-osm-import", False, False),
        ("xmanual", False, False),
        ("", False, False),
        (None, False, False),
    ],
)
def test_open_sources_match_whole_names(sources, roaster_open, record_open):
    """macros/roaster_alias.sql: is_open_source (a roaster's sources, joined with +: public_roaster's rule and
    stg_registry's) and is_open_record_source (one registry record's source) match whole source names only."""
    m = registry.alias_macros()
    con = duckdb.connect()
    got = con.execute(f"select {m.is_open_source('?')}, {m.is_open_record_source('?')}", [sources, sources])
    assert got.fetchone() == (roaster_open, record_open)


# --- cross-domain moves (eval/redirect_moves): held until the owner confirms them ----------------------------------


def read_at(host: str, pid: str = "1") -> dict:
    """A product the crawl read at `host` (its url is on the host it read, as the adapters write it)."""
    return product(pid) | {"url": f"https://{host}/products/h{pid}"}


def moved(snapshot_moves=None):
    """A served snapshot confirming `snapshot_moves` ([{roaster_id, host}]), as the admin's draft carries them."""
    from coffeedata import decisions

    return decisions.snapshot("s1", "2026-12-20T00:00:00Z", [], chains=[], moves=snapshot_moves or [])


def test_a_redirect_to_a_domain_someone_took_over_is_held_and_never_crawled(lake):
    """2026-12-14: kairoscoffeeroaster.com's home page redirected to a gambling site, and the crawl read that site as
    the roaster's. A move to a host off the roaster's own site, never confirmed and never read, is held now: status
    moved_unconfirmed, never crawled, not even by Pull now, and no request goes to the new host."""
    from coffeedata import ingest

    rid = "kairoscoffeeroaster.com"
    add(lake, rid)
    run(lake, "2026-11-02", rid, [read_at("kairoscoffeeroaster.com")])
    probe(lake, "2026-12-07", rid, final_host="pgslotauto.game")
    s = status(lake, rid)
    assert (s.status, s.roaster.host) == ("moved_unconfirmed", "pgslotauto.game")
    assert not ingest.crawlable(s, {rid})  # not even a roaster already tried this run
    assert ingest.select_states(lake, "2026-12-14", only=rid) == ([], "only")
    assert rid not in {x.roaster.roaster_id for x in ingest.select_states(lake, "2026-12-14")[0]}


def test_a_seed_host_off_the_roasters_site_is_held_too(lake, tmp_path):
    """The seed's final_host holds hijacks as well (beanmeuproastery.com to onetough10k.org): it is no confirmation."""
    import csv

    seed = tmp_path / "roasters.csv"
    with seed.open("w", newline="") as f:
        w = csv.DictWriter(f, registry.SEED_FIELDS)
        w.writeheader()
        w.writerow({"roaster_id": "beanmeuproastery.com", "name": "Bean Me Up", "sources": "curated",
                    "final_host": "onetough10k.org", "platform": "other", "last_probed": "2026-10-26"})  # fmt: skip
    s = {x.roaster.roaster_id: x for x in registry.current(lake, seed)}["beanmeuproastery.com"]
    assert (s.status, s.roaster.host) == ("moved_unconfirmed", "onetough10k.org")


def test_a_move_the_owner_confirmed_is_crawled_at_its_new_host(lake):
    """A confirmed move (the admin's POST /api/roasters/{roaster_id}/move, in the served snapshot's `moves`) is
    crawled at the host it moved to; taking the confirmation back holds it again."""
    from coffeedata import ingest

    rid = "coastalcoffeecollective.com"
    add(lake, rid)
    run(lake, "2026-11-02", rid, [read_at(rid)])
    probe(lake, "2026-12-07", rid, final_host="www.roomservicecoffee.com")
    assert status(lake, rid).status == "moved_unconfirmed"
    doc = moved([{"roaster_id": rid, "host": "roomservicecoffee.com"}])
    s = {x.roaster.roaster_id: x for x in registry.current(lake, SEED, doc=doc)}[rid]
    assert (s.status, s.roaster.host) == ("active", "www.roomservicecoffee.com")
    assert ingest.crawlable(s, set())
    # a confirmation names one host: a later move to another is held again
    probe(lake, "2026-12-14", rid, final_host="elsewhere.example")
    assert {x.roaster.roaster_id: x for x in registry.current(lake, SEED, doc=doc)}[
        rid
    ].status == "moved_unconfirmed"
    # an unreadable served snapshot (False) confirms nothing: the move is held, never adopted
    probe(lake, "2026-12-15", rid, final_host="roomservicecoffee.com")
    assert {x.roaster.roaster_id: x for x in registry.current(lake, SEED, doc=False)}[rid].status == (
        "moved_unconfirmed"
    )


def test_a_move_the_crawl_already_read_is_grandfathered(lake):
    """A store whose products were already read under the host it moved to (a real rebrand the crawl followed
    before held moves existed) is crawled there as before: no confirmation needed."""
    rid = "coastalcoffeecollective.com"
    add(lake, rid)
    run(lake, "2026-11-02", rid, [read_at("www.roomservicecoffee.com")])
    probe(lake, "2026-12-07", rid, final_host="roomservicecoffee.com")
    s = status(lake, rid)
    assert (s.status, s.roaster.host) == ("active", "roomservicecoffee.com")


@pytest.mark.parametrize("host", ["www.onyxcoffeelab.com", "shop.onyxcoffeelab.com", "ONYXCOFFEELAB.com",
                                  "eu.onyxcoffeelab.com"])  # fmt: skip
def test_a_move_on_the_roasters_own_site_is_used_as_before(lake, host):
    rid = "onyxcoffeelab.com"
    run(lake, "2026-11-02", rid, [read_at(rid)])
    probe(lake, "2026-12-07", rid, final_host=host)
    s = status(lake, rid)
    assert (s.status, s.roaster.host) == ("active", host)


SITES = [
    ("www.r.com", "r.com", True), ("shop.r.com", "r.com", True), ("r.com", "www.r.com", True),
    ("a.b.r.com", "r.com", True), ("r.co", "r.com", False), ("r.com.evil.net", "r.com", False),
    ("evilr.com", "r.com", False), ("other.com", "r.com", False), ("name.myshopify.com", "name.com", False),
    ("r.com", "shop.r.com", True),  # host keys: shop. is stripped, so the store at shop.r.com is r.com's
]  # fmt: skip


@pytest.mark.parametrize("host,rid,same", SITES)
def test_the_sql_own_site_rule_is_netguards_over_host_keys(host, rid, same):
    """One same-site rule: macro on_own_site is netguard.on_site applied to registry.host_key's keys."""
    from coffeedata import netguard

    sql = registry.alias_macros().on_own_site("$1", "$2")
    got = duckdb.connect().execute(f"select {sql}", [host, rid]).fetchone()[0]
    assert got is netguard.on_site(registry.host_key(host), registry.host_key(rid)) is same


def test_the_snapshot_carries_moves_as_version_3():
    """Confirmed moves ride in the decisions snapshot (version 3), so an older pipeline image refuses it rather than
    build without them; a malformed move is refused."""
    from coffeedata import decisions

    doc = moved(
        [{"roaster_id": "b.example", "host": "c.example"}, {"roaster_id": "a.example", "host": "d.example"}]
    )
    assert doc["version"] == decisions.MOVES_VERSION
    assert decisions.confirmed_moves(doc) == [{"roaster_id": "a.example", "host": "d.example"},
                                              {"roaster_id": "b.example", "host": "c.example"}]  # fmt: skip
    assert (
        decisions.confirmed_moves(None) == []
        and decisions.confirmed_moves(decisions.snapshot("s", "t", [])) == []
    )
    with pytest.raises(ValueError, match="chains too"):
        decisions.snapshot("s", "t", [], moves=[])
    for bad in ([{"roaster_id": "a.example"}], [{"roaster_id": "a.example", "host": "x'; drop table t; --"}],
                [{"roaster_id": "a.example", "host": "c.example"}] * 2):  # fmt: skip
        with pytest.raises(decisions.SnapshotError, match="moves"):
            decisions.check(doc | {"moves": bad})
    with pytest.raises(decisions.SnapshotError, match="version 3"):
        decisions.check({k: v for k, v in doc.items() if k != "moves"})
