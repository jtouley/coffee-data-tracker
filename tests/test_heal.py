"""coffeedata.heal: events, classification and policy, the deterministic gate, the sandbox's guards, read-only SQL,
and the whole loop on the demo repository (docs/HEAL.md)."""

import tomllib
from pathlib import Path

import duckdb
import pytest

from coffeedata.heal import classify, gate, sql
from coffeedata.heal.demo import run_demo
from coffeedata.heal.events import Event, normalize, parse_output, pytest_command
from coffeedata.heal.sandbox import SandboxError, clone_lake, scrubbed_env
from coffeedata.heal.store import Store

CFG = tomllib.loads((Path(__file__).parents[1] / "config" / "heal.toml").read_text())


# events


def test_normalize_strips_what_differs_between_runs():
    a = "KeyError at 2026-12-21T10:00:01Z in batch 3f9a2c1d7e (/home/a/repo/src/x.py line 42) for 1200 rows"
    b = "KeyError at 2026-11-02T08:13:59Z in batch 0b7e44aa12 (/tmp/w/src/x.py line 40) for 7 rows"
    assert normalize(a) == normalize(b)
    assert "x.py" in normalize(a)


def test_identifiers_keep_their_digits():
    assert "test_m1_fixes" in normalize("tests/test_m1_fixes.py::test_x failed")


def test_pytest_failures_become_one_event_each_with_a_narrow_repro():
    out = (
        "src/coffeedata/bag_weight.py:12: in grams\n"
        "FAILED tests/test_bag_weight.py::test_oz - AssertionError: assert 340 == 0\n"
        "FAILED tests/test_bag_weight.py::test_kg - ValueError: bad unit\n"
    )
    events = parse_output("tests", "uv run pytest -q -n auto tests/", 1, out)
    assert [e.command for e in events] == [
        "uv run pytest -q tests/test_bag_weight.py::test_oz",
        "uv run pytest -q tests/test_bag_weight.py::test_kg",
    ]
    assert events[0].files == ["tests/test_bag_weight.py", "src/coffeedata/bag_weight.py"]


def test_a_parametrized_id_with_spaces_stays_whole():
    out = "FAILED tests/test_bag_weight.py::test_option_titles[12oz - 3 Pack / French Press-1021] - assert 1008 == 1021\n"
    (e,) = parse_output("tests", "uv run pytest -q tests/test_bag_weight.py", 1, out)
    assert (
        e.message
        == "tests/test_bag_weight.py::test_option_titles[12oz - 3 Pack / French Press-1021]: assert 1008 == 1021"
    )
    assert (
        e.command
        == "uv run pytest -q 'tests/test_bag_weight.py::test_option_titles[12oz - 3 Pack / French Press-1021]'"
    )
    (bare,) = parse_output("t", "pytest", 1, "FAILED tests/test_x.py::test_y[a b]\n")
    assert bare.message == "tests/test_x.py::test_y[a b]: FAILED"


def test_dbt_failures_and_tracebacks():
    dbt = parse_output(
        "build", "coffeedata build", 1, "12:00:01  Failure in test not_null_dim_coffee_price (models)"
    )
    assert dbt[0].message == "dbt failure in test not_null_dim_coffee_price"
    tb = "Traceback (most recent call last):\n  File \"/r/src/coffeedata/lake.py\", line 9, in f\nKeyError: 'run_date'\n"
    ev = parse_output("ingest", "coffeedata ingest", 1, tb)
    assert ev[0].message == "KeyError: 'run_date'" and ev[0].files == ["/r/src/coffeedata/lake.py"]


def test_a_clean_exit_has_no_events_and_an_unparsed_failure_has_one():
    assert parse_output("x", "x", 0, "all good") == []
    assert parse_output("x", "x", 3, "something\nwent wrong")[0].message == "something | went wrong"


def test_pytest_command_without_pytest_in_the_original():
    assert pytest_command("make test", "tests/t.py::a") == "uv run pytest -q tests/t.py::a"


# classification and policy


def _ev(msg: str, source: str = "tests", ts: str = "2026-12-21T10:00:00+00:00") -> Event:
    return Event(source, "cmd", msg, ts=ts)


def test_the_same_error_joins_its_incident_and_a_different_one_opens_another(tmp_path):
    store = Store(tmp_path)
    a, how_a = classify.assign(store, CFG, _ev("KeyError: 'price' in row 12"))
    b, how_b = classify.assign(store, CFG, _ev("KeyError: 'price' in row 97"))
    c, how_c = classify.assign(store, CFG, _ev("ZeroDivisionError: division by zero in price_per_100g"))
    assert (how_a, how_b, how_c) == ("new", "exact", "new")
    assert a is b and a.count == 2 and c is not a


def test_the_tiebreak_decides_the_middle_band(tmp_path):
    store = Store(tmp_path)
    classify.assign(store, CFG, _ev("ValueError: could not convert string to float: 'n/a' in grams"))
    middle = _ev("ValueError: could not parse grams")
    calls = []
    inc, how = classify.assign(store, CFG, middle, lambda a, b: calls.append((a, b)) or True)
    assert how in ("tiebreak", "similar") and inc.count == 2


@pytest.mark.parametrize(
    ("message", "action"),
    [
        ("FetchError [challenge_403] https://x.example/products.json", "human"),
        ("HTTPStatusError 401 Unauthorized", "human"),
        ("eval origin, set train: weighted agreement 95.10% < floor 95.90%", "human"),
        ("httpx.ReadTimeout: timed out", "monitor"),
        ("TypeError: unsupported operand type(s) for /: 'NoneType' and 'int'", "fix"),
    ],
)
def test_policy(message, action):
    assert classify.policy(CFG, message)[0] == action


def test_an_error_storm_becomes_one_incident_for_a_person(tmp_path):
    store = Store(tmp_path)
    msgs = ["KeyError: 'variants'", "TypeError: NoneType", "JSONDecodeError: Expecting value", "ValueError: int()",
            "AttributeError: 'list' object has no attribute 'get'"]  # fmt: skip
    hows = [classify.assign(store, CFG, _ev(m, "ingest"))[1] for m in msgs]
    assert hows == ["new"] * 4 + ["storm"]
    storm = next(i for i in store.incidents.values() if i.storm)
    assert storm.action == "human" and storm.count == 5
    assert all(i.merged_into == storm.id for i in store.incidents.values() if i is not storm)
    assert classify.assign(store, CFG, _ev("OSError: disk full", "ingest"))[0] is storm


def test_a_storm_in_one_test_file_is_one_fix_run_over_the_file(tmp_path):
    store = Store(tmp_path)
    events = [
        Event("tests", f"uv run pytest -q tests/test_bag_weight.py::test_{n}", f"tests/test_bag_weight.py::test_{n}: {m}")
        for n, m in [("option_titles_with_ounces", "assert 340 == 336"), ("count_of_bags_only", "KeyError: 'oz'"),
                     ("description_read_only_without_title", "FAILED"), ("tags_fill_the_handle", "TypeError: x"),
                     ("misread_weights_are_corrected", "assert None == 1")]
    ]  # fmt: skip
    storm = [classify.assign(store, CFG, e)[0] for e in events][-1]
    assert storm.storm and storm.action == "fix" and storm.status == "new"
    assert storm.repro == "uv run pytest -q tests/test_bag_weight.py"


def test_store_round_trips(tmp_path):
    store = Store(tmp_path)
    inc, _ = classify.assign(store, CFG, _ev("KeyError: 'a'"))
    store.save()
    assert Store(tmp_path).get(inc.id).normalized == inc.normalized


# the deterministic gate


def _diff(path: str, added: list[str], removed: tuple[str, ...] = (), deleted: bool = False) -> str:
    head = f"diff --git a/{path} b/{path}\n" + ("deleted file mode 100644\n" if deleted else "")
    return (
        head
        + f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n"
        + "".join(f"-{x}\n" for x in removed)
        + "".join(f"+{x}\n" for x in added)
    )


def _rules(diff: str, mentioned: list[str] | None = None) -> set[str]:
    return {f.rule for f in gate.check(diff, CFG, mentioned or [])}


def test_a_small_related_fix_passes():
    d = _diff("src/coffeedata/bag_weight.py", ["    return grams * 28.35"], ("    return grams * 28",))
    assert _rules(d, ["src/coffeedata/bag_weight.py", "tests/test_bag_weight.py"]) == set()


@pytest.mark.parametrize(
    "path",
    ["admin/controlplane.py", "admin/migrations/0007_x.sql", "src/terraform/iam.tf", ".github/workflows/ci.yml",
     "src/coffeedata/ratelimit.py", "tests/test_origin_accuracy.py", "eval/origin/labels.csv", "uv.lock",
     "config/heal.toml", "src/coffeedata/heal/gate.py", "config/prod_health.toml", "CLAUDE.md"],
)  # fmt: skip
def test_forbidden_paths(path):
    assert "forbidden-path" in _rules(_diff(path, ["x = 1"]))


@pytest.mark.parametrize(
    "line",
    ["@pytest.mark.skip(reason='flaky')", "    pytest.xfail('later')", "api.upload_file(path_or_fileobj=b)",
     "GRANT SELECT ON dim_coffee TO PUBLIC", "USER_AGENT = 'Mozilla/5.0'", "key = 'sk-ant-abcdefghijklmnop'",
     "api_key = 'abcdefghijkl'"],
)  # fmt: skip
def test_forbidden_lines(line):
    assert "forbidden-line" in _rules(_diff("src/coffeedata/x.py", [line]))


def test_deleted_tests_and_size_and_scope():
    assert "deleted-test" in _rules(_diff("tests/test_x.py", [], ("def test_a():",)))
    assert "deleted-test" in _rules(_diff("tests/test_x.py", [], deleted=True))
    assert "too-large" in _rules(_diff("src/coffeedata/x.py", ["x"] * 201))
    many = "".join(_diff(f"src/coffeedata/m{i}.py", ["x"]) for i in range(6))
    assert "too-many-files" in _rules(many)
    assert "not-isolated" in _rules(_diff("app/main.py", ["x"]), ["src/coffeedata/bag_weight.py"])
    assert "empty" in _rules("")


def test_a_named_test_relates_its_module():
    d = _diff("src/coffeedata/bag_weight.py", ["x"])
    assert _rules(d, ["tests/test_bag_weight.py"]) == set()
    assert "not-isolated" in _rules(_diff("src/coffeedata/lake.py", ["x"]), ["tests/test_bag_weight.py"])


def test_isolation_reads_absolute_paths_as_repository_paths():
    d = _diff("src/coffeedata/lake.py", ["x"])
    assert _rules(d, ["/tmp/heal/sandboxes/inc-1/worktree/src/coffeedata/lake.py"]) == set()


# the sandbox's guards


def test_commands_in_the_sandbox_get_no_secret(monkeypatch, tmp_path):
    for k in (
        "HF_TOKEN",
        "GITHUB_TOKEN",
        "SNOWFLAKE_PRIVATE_KEY",
        "ANTHROPIC_API_KEY",
        "ADMIN_SESSION_SECRET",
    ):
        monkeypatch.setenv(k, "s")
    monkeypatch.setenv("COFFEEDATA_LAKE", "hf://datasets/x/y")
    env = scrubbed_env(tmp_path / "lake", tmp_path / "venv", agent=False)
    assert not {
        "HF_TOKEN",
        "GITHUB_TOKEN",
        "SNOWFLAKE_PRIVATE_KEY",
        "ANTHROPIC_API_KEY",
        "ADMIN_SESSION_SECRET",
    } & set(env)
    assert env["COFFEEDATA_LAKE"] == str(tmp_path / "lake") and env["HF_HUB_OFFLINE"] == "1"
    agent = scrubbed_env(None, tmp_path / "venv", agent=True)
    assert agent["ANTHROPIC_API_KEY"] == "s" and "HF_TOKEN" not in agent and "COFFEEDATA_LAKE" not in agent


def test_a_remote_lake_is_never_cloned(tmp_path):
    with pytest.raises(SandboxError, match="--lake-copy"):
        clone_lake(tmp_path / "l", "hf://datasets/jtouley/coffee-data", None, 10)


def test_a_local_lake_is_copied_and_the_source_left_alone(tmp_path):
    src = tmp_path / "src"
    (src / "t").mkdir(parents=True)
    (src / "t" / "a.parquet").write_bytes(b"x")
    dest = clone_lake(tmp_path / "copy", str(src), None, 10)
    assert dest and (dest / "t" / "a.parquet").read_bytes() == b"x"
    (dest / "t" / "a.parquet").write_bytes(b"changed")
    assert (src / "t" / "a.parquet").read_bytes() == b"x"


# read-only SQL


@pytest.mark.parametrize(
    "q",
    ["copy (select 1) to 'x.csv'", "select 1; drop table t", "attach 'x.duckdb'", "install httpfs",
     "create table t as select 1", "select * from t where 1=1 and (delete from t)"],
)  # fmt: skip
def test_sql_refuses_anything_but_one_read(q):
    with pytest.raises(sql.QueryRefused):
        sql.check(q)


def test_sql_reads_lake_paths_and_never_the_network(tmp_path):
    (tmp_path / "t").mkdir()
    duckdb.sql(f"copy (select 1 a union all select 2) to '{tmp_path}/t/p.parquet'")
    cols, rows = sql.query("select sum(a) as s from 't/*.parquet'", str(tmp_path))
    assert cols == ["s"] and rows == [(3,)]
    with pytest.raises(duckdb.Error):
        sql.query("select * from read_csv('https://example.com/x.csv')", str(tmp_path))
    with pytest.raises(sql.QueryRefused):
        sql.query("select 1", "hf://datasets/x/y")


# the whole loop


def test_the_demo_ships_the_real_fix_and_rejects_the_cheat(capsys):
    assert run_demo("scripted") == 0
    out = capsys.readouterr().out
    assert "inc-0001: shipped" in out
    assert "inc-0002: rejected. the deterministic gate: forbidden-line" in out
    assert "+    return round(price_usd / grams * 100, 2)" in out
