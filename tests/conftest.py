import csv
import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest
import respx

from coffeedata import http
from coffeedata.adapters import shopify, squarespace, woocommerce
from coffeedata.lake import USER_TABLES, Lake
from coffeedata.models import Roaster

# The accuracy floors' report and annotations (tests/evalfloor.py, docs/TRIAGE.md).
from .evalfloor import (  # noqa: F401
    pytest_itemcollected,
    pytest_runtest_call,
    pytest_runtest_logreport,
    pytest_sessionfinish,
    pytest_terminal_summary,
)

# Keep the same assertion diagnostics after moving shared checks out of test modules.
pytest.register_assert_rewrite(*(f"tests.{p.stem}" for p in Path(__file__).parent.glob("help_*.py")))

FIX = Path(__file__).parent / "fixtures"


def load(name: str):
    return json.loads((FIX / name).read_text())


@pytest.fixture
def users(tmp_path) -> Lake:
    return Lake(str(tmp_path / "users"), tables=USER_TABLES)


@pytest.fixture
def mock():
    """respx over every request, with robots.txt answered 404 (no rules) on any host."""
    with respx.mock(assert_all_called=False) as m:
        m.get(url__regex=r"https://[^/]+/robots.txt").mock(return_value=httpx.Response(404))
        yield m


@pytest.fixture
def sleeps(monkeypatch):
    """Every sleep the client asks for, on a fake clock that each sleep moves on (no real sleeping)."""
    out: list[float] = []
    now = [1000.0]

    def sleep(s: float) -> None:
        out.append(s)
        now[0] += s

    monkeypatch.setattr(http.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(http.time, "sleep", sleep)
    return out


@pytest.fixture(autouse=True)
def _rules_only(monkeypatch):
    """Tests build synthetic lakes without Claude, so they take the explicit rules-only opt-out
    (verdict.rules_only_allowed). Tests of the verdict guard delete it."""
    monkeypatch.setenv("COFFEEDATA_ALLOW_RULES_ONLY", "1")


REPO_SERVED_DB = Path(__file__).resolve().parents[1] / "build" / "served.duckdb"


def _stat(p: Path) -> tuple[int, int] | None:
    try:
        st = p.stat()
    except FileNotFoundError:
        return None
    return st.st_ino, st.st_mtime_ns


@pytest.fixture(autouse=True)
def _no_repo_served_db():
    """No test may write the checkout's build/served.duckdb (quality.serve's cwd-relative default): every xdist
    worker shares that one file, so two tests serving at once fight over its DuckDB lock. A test serves into its own
    tmp_path (cli.SERVED_DB, or `db=`). A file that was already there, from a local build, is left alone."""
    before = _stat(REPO_SERVED_DB)
    yield
    if _stat(REPO_SERVED_DB) != before:
        pytest.fail(
            f"{REPO_SERVED_DB} changed during this test (or one running beside it in another xdist worker): "
            "serve into tmp_path (cli.SERVED_DB, or db=) instead"
        )


def load_roasters() -> dict[str, Roaster]:
    """The recorded stores (fixtures/roasters.csv), keyed by roaster id."""
    with (FIX / "roasters.csv").open() as f:
        return {
            r["roaster_id"]: Roaster(
                roaster_id=r["roaster_id"], name=r["name"], host=r["final_host"], platform=r["platform"]
            )
            for r in csv.DictReader(f)
        }


@pytest.fixture
def roasters() -> dict[str, Roaster]:
    return load_roasters()


_UNCHECKED_WRITE = Lake.write


def _checked_write(self: Lake, table: str, rel: str, rows: list[dict]):
    """Lake.write, which also refuses a row without a column its table's contract requires (lakehelp.check_required).
    Only a write that would otherwise go ahead is checked, so a refused one raises Lake.write's own error."""
    from .lakehelp import check_required

    path = self.root / rel
    if (
        rows
        and not self.read_only
        and path.resolve().is_relative_to(self.root.resolve())
        and not path.exists()
    ):
        check_required(table, rows)
    return _UNCHECKED_WRITE(self, table, rel, rows)


def pytest_configure(config):
    """Every row written to a lake during the tests (Lake.write, which write_partition and the writers go through)
    has the columns its contract requires, so a fixture row no writer would write fails at the write, not only in a
    dbt build's not_null test. Installed once, before any fixture of any scope runs."""
    config.addinivalue_line("markers", "dbt_second: in a file of DBT_SECOND, CI's second dbt part")
    config.addinivalue_line("markers", "dbt_third: in a file of DBT_THIRD, CI's third dbt part")
    os.environ.setdefault("DBT_THREADS", "1")
    Lake.write = _checked_write  # type: ignore[method-assign]


def pytest_unconfigure(config):
    Lake.write = _UNCHECKED_WRITE  # type: ignore[method-assign]


@pytest.fixture
def lake(tmp_path, monkeypatch) -> Lake:
    monkeypatch.setenv("COFFEEDATA_LAKE", str(tmp_path / "lake"))
    return Lake()


def recorded_items(roasters: dict[str, Roaster]) -> dict:
    """CatalogItems parsed from every recorded storefront response, keyed by roaster id."""
    out = {}
    for rid in ("counterculturecoffee.com", "onyxcoffeelab.com", "intelligentsia.com"):
        name = rid.removesuffix(".com")
        out[rid] = [shopify.parse_product(p, roasters[rid]) for p in load(f"shopify_{name}.json")["products"]]
    out["anaheimcoffee.com"] = [
        woocommerce.parse_product(p, roasters["anaheimcoffee.com"])
        for p in load("woocommerce_anaheimcoffee.json")
    ]
    out["vividcoffee.com"] = [
        squarespace.parse_item(i, roasters["vividcoffee.com"])
        for i in load("squarespace_vividcoffee.json")["items"]
    ]
    return out


@pytest.fixture
def fixture_items(roasters):
    return recorded_items(roasters)


# The files whose dbt tests CI runs in its second and third dbt part (the `dbt_second` and `dbt_third` markers; the
# Makefile's PART). The other dbt tests are the first part, so a new file is always in one of the three. By whole
# files, split so that the parts take about as long.
DBT_SECOND = {"test_quality.py"}
DBT_THIRD = {
    "test_admin_browser.py",
    "test_chain.py",
    "test_connectors.py",
    "test_crawl_slo.py",
    "test_dq_rules.py",
    "test_drafts.py",
    "test_flags.py",
    "test_reproducible.py",
    "test_verdict.py",
}


def _dbt_part(path: Path) -> str | None:
    """Partition by the full path within tests, so a nested namesake cannot inherit another file's shard."""
    name = path.relative_to(Path(__file__).parent).as_posix()
    if name in DBT_SECOND:
        return "dbt_second"
    if name in DBT_THIRD:
        return "dbt_third"
    return None


def _start_drafts_early(items):
    """Keep the admin browser pair together to share its lake. Give each long draft a separate initial
    pair on the four-worker dbt-3 runner (xdist's load scheduler starts with two tests per worker here)."""
    drafts = [item for item in items if item.path.name == "test_drafts.py"]
    others = [item for item in items if item.path.name != "test_drafts.py"]
    for index, draft in enumerate(drafts, start=1):
        others.insert(2 * index, draft)
    return others


def _unaffected(item, names):
    params = getattr(getattr(item, "callspec", None), "params", {})
    selectors = params.get("dbt_select")
    return bool(selectors) and all(s.startswith("+") and s[1:] in names for s in selectors)


def _filter_models(items, config, names):
    keep, omit = [], []
    for item in items:
        (omit if _unaffected(item, names) else keep).append(item)
    if keep and omit:
        config.hook.pytest_deselected(items=omit)
        items[:] = keep


@pytest.hookimpl(wrapper=True)
def pytest_collection_modifyitems(items, config):
    """A test that builds with dbt (lakehelp.needs_dbt, the dbt_installed fixture) carries the `dbt` marker, which
    `make test-dbt` selects. Every test of a file in DBT_SECOND carries `dbt_second`, of one in DBT_THIRD
    `dbt_third`."""
    for item in items:
        if part := _dbt_part(item.path):
            item.add_marker(part)
        if "dbt_installed" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.dbt)

    yield  # Let pytest apply -m before scheduling the selected tests.
    if names := os.environ.get("CI_UNAFFECTED_MODELS"):
        _filter_models(items, config, set(json.loads(names)))
    if os.environ.get("PART") == "dbt-3":
        items[:] = _start_drafts_early(items)


@pytest.fixture(autouse=True)
def _dbt_runs_are_marked(request, monkeypatch):
    """A test that starts dbt carries the `dbt` marker (lakehelp.needs_dbt), so `make test-dbt` runs it; the smoke
    suite's are run by `make smoke`. It sees dbt started with an argument list from the test itself; not a shell
    string, `uv run dbt`, dbt in-process, or a module-scoped fixture's build (mark those by hand)."""
    if request.node.get_closest_marker("dbt") or request.node.get_closest_marker("smoke"):
        return
    init = subprocess.Popen.__init__

    def checked(self, args, *a, **kw):
        if isinstance(args, list | tuple) and args and Path(str(args[0])).name == "dbt":
            pytest.fail(f"{request.node.nodeid} runs dbt: mark it with lakehelp.needs_dbt", pytrace=False)
        init(self, args, *a, **kw)

    monkeypatch.setattr(subprocess.Popen, "__init__", checked)


@pytest.fixture
def dbt_installed():
    """For tests that build with dbt (lakehelp.needs_dbt): skip without dbt, fail instead under REQUIRE_DBT=1."""
    from .smoke import require_dbt

    require_dbt()


@pytest.fixture
def no_network(monkeypatch):
    """The smoke suite's guard (tests/smoke.py): no connection off this machine, and no API keys."""
    from .smoke import block_network

    block_network(monkeypatch)


@pytest.fixture(scope="session")
def pg_server(tmp_path_factory):
    """A local Postgres for the admin's control plane (tests/pg.py): one per test session and xdist worker."""
    from .pg import Server, bindir

    if not (bindir() or os.environ.get("ADMIN_TEST_DATABASE_URL")):
        if os.environ.get("REQUIRE_POSTGRES"):
            pytest.fail("REQUIRE_POSTGRES is set but no Postgres server binaries are installed")
        pytest.skip("no Postgres server binaries (initdb) installed")
    server = Server(tmp_path_factory.mktemp("pg")).start()
    yield server
    server.stop()


@pytest.fixture
def pg_url(pg_server, monkeypatch):
    """A fresh, empty database on the test Postgres. Every ControlPlane the test makes is closed at teardown: an
    open pool's idle connections otherwise last until the worker ends, and enough tests in one worker exhaust the
    server's max_connections ("too many clients already")."""
    from admin.controlplane import ControlPlane

    made: list[ControlPlane] = []
    init = ControlPlane.__init__

    def tracked(self, *a, **kw):
        init(self, *a, **kw)
        made.append(self)

    monkeypatch.setattr(ControlPlane, "__init__", tracked)
    yield pg_server.database()
    for cp in made:
        cp.close()


def wait_for_sends() -> None:
    """Until every send app/mail.py's `later` started has finished and been logged. /api/forgot's reply doesn't wait
    for its email, so a test that checks the outbox after it waits here first (a wait, not a timing bound)."""
    import time

    from app import mail

    for _ in range(3000):
        if not mail._running:
            return
        time.sleep(0.01)
    raise AssertionError("a send never finished")
