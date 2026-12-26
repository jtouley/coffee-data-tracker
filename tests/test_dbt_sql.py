"""The build's models run outside a build (coffeedata.dbt_sql), as the crawl and rollback run them."""

import duckdb
import pytest

from coffeedata import dbt_sql


def _project(tmp_path, monkeypatch, **models):
    (tmp_path / "models" / "staging").mkdir(parents=True)
    (tmp_path / "macros").mkdir()
    (tmp_path / "seeds").mkdir()
    (tmp_path / "seeds" / "colors.csv").write_text("name\nred\nblue\n")
    (tmp_path / "dbt_project.yml").write_text("vars: {limit_to: red}\n")
    for m in dbt_sql.MACROS:
        (tmp_path / "macros" / f"{m}.sql").parent.mkdir(exist_ok=True)
        (tmp_path / "macros" / f"{m}.sql").write_text("")
    for name, sql in models.items():
        (tmp_path / "models" / "staging" / f"{name}.sql").write_text(sql)
    monkeypatch.setattr(dbt_sql, "DBT", tmp_path)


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
    assert models.made == {"stg_raw", "out"}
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
    with pytest.raises(ValueError, match="no seed called nothing"):
        models.make("c")
    with pytest.raises(jinja2.UndefinedError, match="some_macro"):
        models.make("d")
