"""The usage reports by place hide what they say they hide (docs/usage/README.md). Every way a small week's events can
fall is a week of its own; the models dbt compiled are run over all of them, and then each is read as someone who knows
the rules, every place's events and the totals other reports publish: a hidden count that only one of the weeks with
the same reports can have is one worked out."""

import itertools
import json
from collections import defaultdict
from datetime import date, timedelta

import duckdb
import pyarrow as pa
import pytest

from coffeedata import usage_build

from . import unit_chain
from .test_usage_dbt import needs_dbt

CELL, SPLIT = 3, 6  # small floors, so every table can be tried
MONDAY = date(2000, 1, 3)
GIVEN = {"int_usage_event_places", "int_usage_events"}
MARTS = ("mart_usage_locations_weekly", "mart_usage_city_facets_weekly")


def _splits(events: int, values: int) -> list[tuple[int, ...]]:
    return [c for c in itertools.product(range(events + 1), repeat=values) if sum(c) == events]


def _chain(models: dict) -> list[str]:
    """Every model behind the two reports, in the order they are built, from the events and their places."""
    order: list[str] = []

    def visit(name: str) -> None:
        for ref in models[name][1]:
            if ref not in GIVEN and ref not in order:
                visit(ref)
        order.append(name)

    for mart in MARTS:
        visit(mart)
    return order


def _write_events(con, weeks: list[tuple], page_view: str) -> None:
    """One event per count: its device is the value it counts under, and `page_view` says which are page views."""
    cells = [
        {"week": MONDAY + timedelta(weeks=w), "place": p, "value": v, "n": n}
        for w, week in enumerate(weeks)
        for p, row in enumerate(week)
        for v, n in enumerate(row)
    ]
    con.register("cells", pa.Table.from_pylist(cells))
    con.execute(
        "create table one as select row_number() over () as event_id, week, place, value from cells, range(n)"
    )
    absent = ("query", "query_norm", "origin", "process", "state", "sort", "source_kind", "source", "utm_medium",
              "utm_campaign", "country", "region", "city", "roaster_id", "coffee_id", "release")  # fmt: skip
    con.execute(f"""create table usage.main.int_usage_events as
        select cast(event_id as varchar) as event_id, week, week as received_date, false as bot,
            case when {page_view} then 'page_view' else 'click_out' end as event, 'catalog' as surface,
            concat('d', value) as device, null::boolean as in_stock, null::boolean as zero_results,
            null::boolean as query_words_known, null::varchar[] as cities, null::varchar[] as states,
            null::integer as rank, null::integer as results_n,
            {", ".join(f"null::varchar as {column}" for column in absent)}
        from one""")
    con.execute("""create table usage.main.int_usage_event_places as
        select cast(event_id as varchar) as event_id, 'US' as country, 'CO' as region, concat('p', place) as city
        from one""")


def _reports(tmp_path, weeks: list[tuple], page_view: str) -> tuple[dict, dict]:
    """What each week's reports show: (place -> page views, or None; place -> {device: events})."""
    variables = {"city_cell_min_events": CELL, "city_split_min_events": SPLIT}
    models = unit_chain._models(unit_chain.compiled(usage_build.PROJECT, tmp_path / "compiled", variables))
    number = f"cast(date_diff('week', date '{MONDAY}', week) as integer), city"
    views: dict = defaultdict(dict)
    cells: dict = defaultdict(lambda: defaultdict(dict))
    with duckdb.connect() as con:
        con.execute("attach ':memory:' as usage")
        _write_events(con, weeks, page_view)
        for name in _chain(models):
            con.execute(f"create table usage.main.{name} as {models[name][0]}")
        places, facets = (f"usage.main.{mart}" for mart in MARTS)
        for w, city, n in con.execute(f"select {number}, page_views from {places}").fetchall():
            views[w][city] = n
        shown = con.execute(f"select {number}, facet_value, events from {facets} where facet = 'device'")
        for w, city, value, n in shown.fetchall():
            cells[w][city][value] = n
    return views, cells


def _worked_out(weeks: list[tuple], shown: list[str]) -> list[tuple]:
    """The weeks in which a small count has one value left, though the totals alone leave more."""
    same_totals, same_reports = defaultdict(list), defaultdict(list)
    for week, report in zip(weeks, shown, strict=True):
        totals = (tuple(map(sum, week)), tuple(map(sum, zip(*week, strict=True))))
        same_totals[totals].append(week)
        same_reports[(*totals, report)].append(week)
    return [
        (group[0], p, v, report)
        for (places, values, report), group in same_reports.items()
        for p, v in itertools.product(range(len(places)), range(len(values)))
        if 0 < group[0][p][v] < CELL
        and len({week[p][v] for week in group}) == 1
        and len({week[p][v] for week in same_totals[(places, values)]}) > 1
    ]


@needs_dbt
def test_no_small_count_of_page_views_can_be_worked_out(tmp_path):
    sizes = [s for n in (2, 3) for s in itertools.combinations_with_replacement((1, 2, 5, 6, 7, 8), n)]
    weeks = [w for s in sizes for w in itertools.product(*(_splits(e, 2) for e in s))]
    views, _ = _reports(tmp_path, weeks, "value = 0")
    assert _worked_out(weeks, [json.dumps(views.get(i), sort_keys=True) for i in range(len(weeks))]) == []
    assert any(n is not None for week in views.values() for n in week.values())  # some are shown


@needs_dbt
@pytest.mark.parametrize("sizes, values", [(((6, 6), (6, 8), (2, 3, 8), (1, 2, 9), (4, 4, 7), (6, 6, 6)), 2),
                                           (((6, 7), (9, 9), (4, 4, 6)), 3)])  # fmt: skip
def test_no_small_cell_of_a_facet_can_be_worked_out(tmp_path, sizes, values):
    weeks = [w for s in sizes for w in itertools.product(*(_splits(e, values) for e in s))]
    _, cells = _reports(tmp_path, weeks, "event_id % 2 = 0")
    assert _worked_out(weeks, [json.dumps(cells.get(i), sort_keys=True) for i in range(len(weeks))]) == []
    assert all(n >= CELL for week in cells.values() for row in week.values() for n in row.values())
    assert any("(other)" in row for week in cells.values() for row in week.values()) == (values > 2)
    assert cells


def test_the_reader_works_out_what_the_rule_before_left():
    """The test's own reader, on the rule there was: each place's page views were held back when small, and a second
    place's with a lone one. Two places held back were then both small, and one split is all their sum leaves: 2 and 2
    here, 9 and 9 at a floor of 10."""

    def before(week: tuple) -> str:
        small = [a < CELL or b < CELL for a, b in week]
        if sum(small) == 1:
            small[max(i for i, s in enumerate(small) if not s)] = (
                True  # the last is no named city: it goes first
            )
        return str([None if s else a for s, (a, _b) in zip(small, week, strict=True)])

    weeks = [*itertools.product(_splits(9, 2), _splits(9, 2), _splits(6, 2))]
    assert ((2, 7), (2, 7), (3, 3)) in [w for w, *_ in _worked_out(weeks, [before(w) for w in weeks])]
