"""The build's models run outside a build (coffeedata.dbt_sql), as the crawl and rollback run them."""

import duckdb
import pytest

from coffeedata import dbt_sql


def _project(tmp_path, monkeypatch, **models):
    dbt = tmp_path / "dbt"
    (dbt / "models" / "staging").mkdir(parents=True)
    (dbt / "macros").mkdir()
    (tmp_path / "config" / "seeds").mkdir(parents=True)
    (tmp_path / "config" / "seeds" / "colors.csv").write_text("name\nred\nblue\n")
    (dbt / "dbt_project.yml").write_text("vars: {limit_to: red}\n")
    for m in dbt_sql.MACROS:
        (dbt / "macros" / f"{m}.sql").parent.mkdir(exist_ok=True)
        (dbt / "macros" / f"{m}.sql").write_text("")
    # a seed, as covenant writes the model that reads its file: by a path in the repository, not from the folder run in
    seed = "select * from read_csv('{{ env_var('COVENANT_PROJECT', '..') }}/config/seeds/colors.csv', header = true)"
    for name, sql in (models | {"colors": seed}).items():
        (dbt / "models" / "staging" / f"{name}.sql").write_text(sql)
    monkeypatch.setattr(dbt_sql, "DBT", dbt)


@pytest.fixture(autouse=True)
def _forget():
    """The project's files are read once per process: the test's are read here, the repository's again after."""
    caches = (dbt_sql._macros, dbt_sql._files, dbt_sql.project_vars)
    for f in caches:
        f.cache_clear()
    yield
    for f in caches:
        f.cache_clear()


def test_a_model_runs_with_what_it_reads(tmp_path, monkeypatch):
    _project(
        tmp_path,
        monkeypatch,
        base_raw="never read: a raw table comes from the lake",
        stg_raw="{{ config(materialized='table') }} select name, n from {{ ref('base_raw') }}",
        out="select r.n from {{ ref('stg_raw') }} r join {{ ref('colors') }} c using (name) "
        "where name = '{{ var('limit_to') }}'",
    )
    raw = {"raw": "(values ('red', 1), ('blue', 2), ('green', 3)) t(name, n)"}.__getitem__
    con = duckdb.connect()
    models = dbt_sql.Models(con, raw, {})
    assert con.execute(f"select * from {models.make('out')}").fetchall() == [(1,)]
    assert models.made == {"stg_raw", "colors", "out"}
    # a var the caller gives stands over the project's, and only what is made anew sees it
    models.vars["limit_to"] = "blue"
    models.make("out")
    assert con.execute("select * from out").fetchall() == [(1,)]
    models.again("out")
    assert con.execute(f"select * from {models.make('out')}").fetchall() == [(2,)]


def test_what_dbt_does_not_know_is_an_error(tmp_path, monkeypatch):
    import jinja2

    _project(
        tmp_path,
        monkeypatch,
        a="select * from {{ ref('b') }}",
        b="select * from {{ ref('a') }}",
        c="select * from {{ ref('nothing') }}",
        d="select {{ some_macro('x') }}",
    )
    models = dbt_sql.Models(duckdb.connect(), str, {})
    with pytest.raises(ValueError, match="a reads itself: a > b > a"):
        models.make("a")
    with pytest.raises(ValueError, match="no SQL model called nothing"):
        models.make("c")
    with pytest.raises(jinja2.UndefinedError, match="some_macro"):
        models.make("d")


def test_the_macros_that_covenant_ships_are_known_without_a_list(tmp_path, monkeypatch):
    """What a contract's `$setting` and `$build_id` become in a model's SQL, from the files `make contracts` copies."""
    shipped = dbt_sql.DBT / "macros" / "covenant"
    _project(
        tmp_path,
        monkeypatch,
        out="select {{ covenant_setting(var('n'), 'n', 'INTEGER') }}, "
        "{{ covenant_setting_list(var('ids'), 'ids', 'VARCHAR[]') }}, "
        "{{ covenant_setting_or_null(var('day'), 'day', 'DATE') }}, {{ covenant_build_id() }}",
    )
    (tmp_path / "dbt" / "macros" / "covenant").symlink_to(shipped)
    monkeypatch.delenv("COVENANT_BUILD_ID", raising=False)
    models = dbt_sql.Models(duckdb.connect(), str, {"n": 3, "ids": ["o'neil", "b"], "day": ""})
    assert models.con.execute(f"from {models.make('out')}").fetchall() == [(3, ["o'neil", "b"], None, None)]
    models.vars["n"] = 2.5  # a value its type would round is refused, as in a build
    models.again("out")
    with pytest.raises(ValueError, match=r"the setting \$n is 2.5"):
        models.make("out")


def test_an_origin_name_that_is_no_choice_stops_the_model():
    """var origin_names picks the name an origin is shown by, ISO's or a common one. Any other value is an error with
    the var's name, never an origin without a name."""

    def shown(names: str) -> list[tuple]:
        con = duckdb.connect()
        con.execute(
            "create table int_origin_codes as select 'Tanzania' as raw_value, 'country' as kind, 'TZ' as alpha2, "
            "'TZA' as alpha3, 'Tanzania, United Republic of' as iso_short_name, null as region"
        )
        con.execute("create table origin_display_name as select 'TZ' as alpha2, 'Tanzania' as display_name")
        models = dbt_sql.Models(
            con, str, {"origin_names": names}, {"int_origin_codes", "origin_display_name"}
        )
        return con.execute(f"select display_name from {models.make('int_origin_country')}").fetchall()

    assert shown("common") == [("Tanzania",)]
    assert shown("iso") == [("Tanzania, United Republic of",)]
    with pytest.raises(duckdb.Error, match="var origin_names is neither iso nor common"):
        shown("ISO")
