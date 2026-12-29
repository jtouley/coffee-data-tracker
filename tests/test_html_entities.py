"""dbt's decode_html_entities macro (dbt/macros/html_entities.sql), rendered and run in DuckDB, against Python's
html.unescape: every numeric reference, every name in its map, and the text the real lake has."""

import html
import html.entities
import random
import re
from pathlib import Path

import duckdb
import pytest

from coffeedata import products

jinja2 = pytest.importorskip("jinja2")

MACROS = (Path(__file__).parent.parent / "dbt" / "macros" / "html_entities.sql").read_text()


MODELS = Path(__file__).parent.parent / "dbt" / "models" / "intermediate"


def render_text(text: str) -> str:
    """`text` with the macros, and with a ref() that gives the model's name."""
    env = jinja2.Environment(extensions=["jinja2.ext.do"])
    return env.from_string(MACROS + text).render(ref=lambda model: model)


def render(call: str) -> str:
    return render_text("{{ " + call + " }}")


@pytest.fixture(scope="module")
def con():
    return duckdb.connect()


def decode(con, texts: list[str | None], passes: int = 1) -> list[str | None]:
    expr = render(f"decode_html_entities('x', {passes})")
    sql = f"select {expr} from unnest(?::varchar[]) with ordinality t(x, i) order by i"
    return [r[0] for r in con.execute(sql, [texts]).fetchall()]


def test_every_numeric_reference_decodes_as_html_unescape_does(con):
    """Decimal and hex, every code point and past the last one, with Python's replacements: U+FFFD for 0, a
    surrogate or past U+10FFFF, windows-1252 for 0x80-0x9F, nothing for other control and non-characters."""
    cps = list(range(0x110000)) + [0x110000, 0x7FFFFFFF, 10**30]
    refs = [f"&#{n};" for n in cps] + [f"&#x{n:X};" for n in cps] + [f"&#x{n:06x};" for n in cps[:300]]
    assert decode(con, refs) == [html.unescape(r) for r in refs]


def test_every_named_reference_in_the_map_decodes_as_html_unescape_does(con):
    names = re.findall(r"'(\w+)': ", render("html_entity_names()"))
    assert len(names) == len(set(names)) == 110
    refs = [f"&{n};" for n in names]
    assert (
        decode(con, refs) == [html.entities.html5[f"{n};"] for n in names] == [html.unescape(r) for r in refs]
    )


@pytest.mark.parametrize(
    "raw, want",
    [
        # As the lake has them (WooCommerce term names; a Shopify store's tags escaped twice).
        ("Parts &amp; Equipment", "Parts & Equipment"),
        ("Coffee &gt; Blend &gt; Espresso Blend", "Coffee > Blend > Espresso Blend"),
        ("Education &amp;amp; Display", "Education & Display"),
        ("Light &#8211; Medium", "Light – Medium"),
        ("Caf&eacute; &#X2013; Bar", "Café – Bar"),
        # Left as they are: a bare '&', an unknown name, a reference without its ';' (html.unescape decodes it).
        ("R&D && more &", "R&D && more &"),
        ("&bogus; &amp", "&bogus; &amp"),
        ("", ""),
        (None, None),
        # Exactly three rounds, like titles (models.CatalogItem): a fourth level of escaping keeps one.
        ("&amp;amp;amp;amp;", "&amp;"),
        # Case: the uppercase names HTML accepts decode; others are different characters or unknown.
        ("&AMP; &LT;b&GT; &QUOT;&COPY;&REG;&TRADE;", '& <b> "©®™'),
        ("&Ecirc; &ecirc; &Gt; &gt;", "Ê ê ≫ >"),
        ("&Amp; &aMP;", "&Amp; &aMP;"),
    ],
)
def test_text_decodes_in_up_to_three_rounds(con, raw, want):
    assert decode(con, [raw], passes=3) == [want]


@pytest.mark.parametrize(
    "raw, want",
    [
        ("Parts&nbsp;", "Parts\u00a0"),
        ("Education &amp;amp;amp;amp;amp; Display", "Education & Display"),  # past the build's three rounds
        ("Origin&colon; &Omega;", "Origin: Ω"),  # names the build's map lacks
        ("R&D && &amp &notes; &#; &", "R&D && &amp &notes; &#; &"),  # no reference
        ("&am&#112;&#59;lt;", "<"),  # one made by decoding another
        ("&#" + "9" * 5000 + ";", "\ufffd"),
    ],
)
def test_the_rules_read_a_tag_decoded(raw, want):
    assert products.item("t", "", [raw], [], "", "").tags == [want]


def test_a_raw_tag_and_the_builds_decoded_one_are_read_alike(con):
    """registry.py, enrich.py, verdict.py and screen_rules.py give the rules the lake's raw tags, int_products and
    int_crawl_rule_coffees the build's decoded ones. The rules read the same text of both, however the build's decoding
    stops short: every name of its map, every number of one byte, and 20,000 tags put together from the parts that
    decoding makes references of."""
    names = re.findall(r"'(\w+)': ", render("html_entity_names()"))
    parts = [f"&{n};" for n in [*names, "Omega", "colon", "semi", "num", "bogus"]]
    parts += [f"&#{n};" for n in range(256)] + ["&", "#", ";", "amp", "lt", "x26", "38", "&#", " ", "Coffee"]
    pick = random.Random(1)
    raw = parts + [
        "".join(pick.choices(parts[-10:] + ["&amp;", pick.choice(parts)], k=9)) for _ in range(20_000)
    ]
    built = decode(con, raw, passes=3)
    assert sum(a != b for a, b in zip(raw, built, strict=True)) > 10_000
    assert products.decoded_tags(built) == products.decoded_tags(raw)


def test_case_follows_html_unescape():
    """The macro's names are case-sensitive as HTML's are: each case variant either decodes as html.unescape does
    or is one html.unescape doesn't know either."""
    names = set(re.findall(r"'(\w+)': ", render("html_entity_names()")))
    for n in names:
        for v in {n.upper(), n.lower(), n.capitalize()} - names:
            assert (
                f"{v};" not in html.entities.html5
                or html.entities.html5[f"{v};"] != html.entities.html5[f"{n};"]
            )


def test_a_list_decodes_each_tag_and_keeps_nulls(con):
    expr = render("decode_html_entities_list('t')")
    sql = f"select {expr} from (select ?::varchar[] as t)"
    assert con.execute(sql, [["A &amp; B", None, "C"]]).fetchone()[0] == ["A & B", None, "C"]
    assert con.execute(sql, [None]).fetchone()[0] is None
    # A tag with no '&' is kept as it is (not decoded at all).
    assert con.execute(sql, [["Kenya", "", "100% Arabica"]]).fetchone()[0] == ["Kenya", "", "100% Arabica"]


@pytest.mark.parametrize(
    "rows",
    [
        [["A &amp; B", None, "C"], None, [], ["Education &amp;amp; Display", "A &amp; B", "R&D", "&AMP;"]],
        [["Kenya"], None, []],  # no tag has a '&': the map is null and every tag is kept
    ],
)
def test_decoding_a_table_through_its_tag_map_matches_decoding_each_row(con, rows):
    """int_snapshots and int_fetch_product_inputs decode each distinct escaped tag once (int_escaped_tags) and look
    tags up (int_tag_map, decode_tags_with): the same tags as decoding every row."""
    con.execute(
        "create or replace temp table snaps as select 'r' as roaster_id, 'b' as batch_id, 'p' || i as product_id, * "
        "from unnest(?::varchar[][]) with ordinality t(tags, i)",
        [rows],
    )
    for model in ("int_listed_tags", "int_escaped_tags", "int_tag_map"):
        sql = (MODELS / f"{model}.sql").read_text().replace("base_snapshots", "snaps")
        con.execute(f"create or replace temp view {model} as {render_text(sql)}")
    by_map = render("decode_tags_with('s.tags', 'm.tag_map')")
    by_row = render("decode_html_entities_list('s.tags')")
    got = con.execute(f"select {by_map} from snaps s cross join int_tag_map m order by i").fetchall()
    want = con.execute(f"select {by_row} from snaps s order by i").fetchall()
    assert got == want


def test_no_row_carries_the_tag_map_through_a_window():
    """int_tag_map is one value that holds every escaped tag. A model that picks rows with a window has to pick before
    it decodes, or to read them decoded (`steps`, views, as the build has it), or the window keeps the whole map once per row: over the real lake that was more than 10 GB, where the
    build has 6 (dbt_project's memory_limit). 40,000 rows and 5,000 tags would be some 10 GB here."""
    steps, model = ["int_uncounted_records", "int_uncounted_products"], "int_fetch_product_inputs"
    macros = (MODELS.parents[1] / "macros" / "products.sql").read_text()
    con = duckdb.connect(config={"memory_limit": "600MB", "threads": 2, "max_temp_directory_size": "0B"})
    con.execute("""
        create table int_tag_map as select 5000 as escaped_tags, map_from_entries(list(struct_pack(
            k := 'tag number ' || i || ' &amp; more', v := 'tag number ' || i || ' & more') order by i)) as tag_map
        from range(5000) t(i);
        create table base_snapshots as select 'r' || i % 100 as roaster_id, 'b' as batch_id, date '2026-12-14' as run_date,
            'p' || i // 2 as product_id, timestamptz '2026-12-14 06:00:00+00' as fetched_at, 'Kenya' as title,
            'Coffee' as product_type, ['Kenya', 'tag number ' || i // 2 % 5000 || ' &amp; more'] as tags, 'h' as body_hash,
            [{'grams': 340}] as variants
        from range(40000) t(i);
        create table stg_fetches as select 'r' || i as roaster_id, 'b' as batch_id, 'ok' as status,
            null::integer as coffees from range(100) t(i)""")  # fmt: skip
    for step in steps:
        con.execute(f"create view {step} as {render_text(macros + (MODELS / f'{step}.sql').read_text())}")
    con.execute(f"create table made as {render_text(macros + (MODELS / f'{model}.sql').read_text())}")
    want = "[Kenya, tag number 7 & more]"
    assert con.execute("select tags::varchar from made where product_id = 'p7'").fetchall()[0] == (want,)
