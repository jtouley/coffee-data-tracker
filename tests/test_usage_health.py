"""The weekly usage check (usage-health.yml): is the collector storing events, and did the check itself run?
`coffeedata usage-build` reads the usage dataset's event file names first; `python -m coffeedata.triage usage` opens
the issues. Offline: a local folder stands for the dataset, and no issue is created."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

from coffeedata import cli, triage, usage_build

from .test_triage import FakeGitHub

ROOT = Path(__file__).resolve().parents[1]


def _dataset(root: Path, *days: str) -> Path:
    for day in days:
        folder = root / "events" / f"day={day}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "batch=a.parquet").write_bytes(b"")  # names only: no file is ever opened
    (root / "events" / "day=0000-00-00").mkdir(parents=True, exist_ok=True)
    (root / "events" / "day=0000-00-00" / "batch=schema.parquet").write_bytes(b"")  # not a stored day
    (root / "geo").mkdir(exist_ok=True)
    (root / "geo" / "cities.parquet").write_bytes(b"")  # not an event
    return root


def test_the_stored_days_are_read_from_file_names(tmp_path):
    assert usage_build.events_state(str(_dataset(tmp_path / "empty"))) == {"days": 0, "newest": None}
    got = usage_build.events_state(str(_dataset(tmp_path / "some", "2026-11-19", "2026-11-21", "2026-11-20")))
    assert got == {"days": 3, "newest": "2026-11-21"}
    assert usage_build.events_state(str(tmp_path / "no-such-folder")) == {"days": 0, "newest": None}


def test_a_remote_dataset_that_cant_be_listed_says_why_and_names_nothing(monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    with pytest.raises(usage_build.NotListed, match="no Hub token") as e:
        usage_build.events_state("hf://datasets/someone/private-usage")
    assert "someone" not in str(e.value)


def test_a_collector_that_stored_nothing_opens_an_issue_that_says_so():
    """The collector had stored nothing since it was switched on, and nothing said so: the only trace was a log
    line. The alert carries a day and statuses, never a count of events."""
    alert = usage_build.events_alert({"days": 0, "newest": None}, "2026-11-24")
    assert alert["key"] == "prod:usage-events" and alert["firing"] and alert["severity"] == "warning"
    assert "holds no event file: the collector has stored nothing" in alert["summary"]
    assert [c["status"] for c in alert["checks"]] == ["warning", "warning"]
    gh = FakeGitHub()
    assert triage.sync([alert], gh, now="2026-11-24") == [("opened", "prod:usage-events", 1)]
    body = gh.store[0]["body"]
    assert "usage: the collector isn't storing events" in gh.store[0]["title"]
    assert "Read the collector's log in Cloud Logging" in body and "newest stored day: none" in body
    # events arrive: the next check closes it
    fresh = usage_build.events_alert({"days": 2, "newest": "2026-11-30"}, "2026-12-01")
    assert not fresh["firing"] and fresh["summary"] == ""
    assert triage.sync([fresh], gh, now="2026-12-01") == [("closed", "prod:usage-events", 1)]


@pytest.mark.parametrize(
    ("newest", "today", "fires"),
    [
        ("2026-11-21", "2026-11-24", False),
        ("2026-11-20", "2026-11-24", True),
        ("2026-11-24", "2026-11-24", False),
    ],
)
def test_a_collector_that_stopped_storing_fires_after_three_days(newest, today, fires):
    alert = usage_build.events_alert({"days": 5, "newest": newest}, today)
    assert alert["firing"] == fires
    if fires:
        assert f"The newest stored usage event is from {newest}, 4 days before this check" in alert["summary"]
        assert [c["status"] for c in alert["checks"]] == ["ok", "warning"]


def test_the_alerts_window_is_dbts_freshness_window():
    sql = (ROOT / "dbt_usage" / "tests" / "usage_events_are_fresh.sql").read_text()
    assert f"date '{{{{ var('today') }}}}' - {usage_build.EVENTS_FRESH_DAYS}" in sql


def test_usage_build_reports_an_empty_dataset_and_doesnt_try_to_build(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(usage_build, "ROOT", tmp_path.resolve())
    monkeypatch.setenv("COFFEEDATA_USAGE", str(_dataset(tmp_path / "usage")))
    monkeypatch.setattr(usage_build, "build", lambda **kw: pytest.fail("nothing to build from"))
    alerts = tmp_path / "alerts.json"
    cli.main(["usage-build", "--alerts-out", str(alerts)])  # returns: exit 0, the alert carries it
    (alert,) = json.loads(alerts.read_text())  # no detector alert: it measured nothing, and says nothing
    assert alert["key"] == "prod:usage-events" and alert["firing"]
    assert "not attempted: no event is stored" in capsys.readouterr().out


def test_usage_build_exits_non_zero_and_writes_no_alerts_when_the_dataset_cant_be_listed(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(usage_build, "ROOT", tmp_path.resolve())
    monkeypatch.setenv("COFFEEDATA_USAGE", "hf://datasets/someone/private-usage")
    monkeypatch.delenv("HF_TOKEN", raising=False)
    alerts = tmp_path / "alerts.json"
    with pytest.raises(SystemExit, match="couldn't be listed: no Hub token") as e:
        cli.main(["usage-build", "--alerts-out", str(alerts)])
    assert not alerts.exists() and "someone" not in str(e.value)


@pytest.mark.parametrize("error", ["HfHubHTTPError", "ConnectError"])
def test_a_failed_hub_call_is_one_line_with_the_errors_type_only(monkeypatch, error):
    monkeypatch.setenv("HF_TOKEN", "hf_x")

    def fail(*a, **kw):
        raise type(error, (Exception,), {})("401 for https://huggingface.co/datasets/someone/private-usage")

    monkeypatch.setattr("coffeedata.importers._hub", fail)
    with pytest.raises(usage_build.NotListed) as e:
        usage_build.events_state("hf://datasets/someone/private-usage")
    assert str(e.value) == f"the Hub call failed ({error})"


def _run_build(tmp_path, monkeypatch, newest: str = "2026-11-01") -> list[dict]:
    """The alerts a usage-build that fails leaves behind, over a dataset with events."""
    monkeypatch.setattr(usage_build, "ROOT", tmp_path.resolve())
    monkeypatch.setattr(cli, "_today", lambda: "2026-11-24")
    monkeypatch.setenv("COFFEEDATA_USAGE", str(_dataset(tmp_path / "usage", newest)))
    alerts = tmp_path / "alerts.json"
    with pytest.raises((Exception, SystemExit)):
        cli.main(["usage-build", "--alerts-out", str(alerts)])
    return json.loads(alerts.read_text())


def test_a_missing_geo_file_is_named_and_the_stale_events_alert_survives_it(tmp_path, monkeypatch):
    """Issue #267: the locked geo files weren't in the dataset, the build raised before any alert was written, and
    for five weeks the issue said the dataset couldn't be listed and pointed at the token."""
    events, built = _run_build(tmp_path, monkeypatch)
    assert events["key"] == "prod:usage-events" and events["firing"]  # 23 days old: still reported
    name = usage_build.geo.read_lock()[usage_build.geo.DBIP]["file"]
    assert built["key"] == "prod:usage-build" and built["firing"]
    assert f"{name}, pinned in config/geo.lock, is not in the usage dataset" in built["summary"]
    assert str(tmp_path) not in json.dumps(built)
    out = _triage_usage(tmp_path / "alerts.json")
    assert "2 alert(s) firing: prod:usage-events, prod:usage-build" in out
    assert "pipeline:usage-health" not in out and "HF_READ_TOKEN" not in out


@pytest.mark.parametrize(
    ("error", "said"),
    [
        ("RemoteEntryNotFoundError", "geo/a.parquet, pinned in config/geo.lock, is not in the usage dataset"),
        ("LocalEntryNotFoundError", "geo/a.parquet couldn't be downloaded (LocalEntryNotFoundError)"),
        ("GatedRepoError", "geo/a.parquet couldn't be downloaded (GatedRepoError)"),
    ],
)
def test_only_the_hubs_404_says_a_geo_file_is_missing(tmp_path, monkeypatch, error, said):
    """An outage raises LocalEntryNotFoundError, a kind of EntryNotFoundError: it isn't a missing file."""
    from huggingface_hub import errors

    kind = getattr(errors, error)

    def fails(**kw):
        raise kind.__new__(kind, "https://huggingface.co/datasets/someone/private-usage")

    monkeypatch.setattr("huggingface_hub.hf_hub_download", fails)
    with pytest.raises(usage_build.geo.GeoFileError) as e:
        usage_build.fetcher("hf://datasets/someone/private-usage")("geo/a.parquet", tmp_path / "a.parquet")
    assert str(e.value) == said


def test_a_build_that_raises_reports_the_errors_type_and_never_its_text(tmp_path, monkeypatch):
    def crash(**kw):
        raise RuntimeError("query failed on canary@example.com")

    monkeypatch.setattr(usage_build, "build", crash)
    _events, built = _run_build(tmp_path, monkeypatch, "2026-11-24")
    assert built["summary"] == "The usage reports weren't built: the build stopped with RuntimeError."
    assert "canary" not in (tmp_path / "alerts.json").read_text()


def test_a_build_killed_part_way_still_opens_its_issue(tmp_path, monkeypatch):
    def killed(**kw):
        raise KeyboardInterrupt  # nothing after the build runs, as when the runner stops it

    monkeypatch.setattr(usage_build, "build", killed)
    monkeypatch.setattr(usage_build, "ROOT", tmp_path.resolve())
    monkeypatch.setattr(cli, "_today", lambda: "2026-11-24")
    monkeypatch.setenv("COFFEEDATA_USAGE", str(_dataset(tmp_path / "usage", "2026-11-24")))
    with pytest.raises(KeyboardInterrupt):
        cli.main(["usage-build", "--alerts-out", str(tmp_path / "alerts.json")])
    events, built = json.loads((tmp_path / "alerts.json").read_text())
    assert not events["firing"] and built["firing"] and "stopped before it finished" in built["summary"]


@pytest.mark.parametrize(
    ("status", "detected", "says"),
    [
        ({"cities_meet_floors": "fail", usage_build.DETECTOR: "fail"}, [("2026-11-16", "email", 1)],
         "These report checks failed: cities_meet_floors."),
        ({usage_build.DETECTOR: "fail"}, [("2026-11-16", "email", 1)], ""),  # the detector's own alert carries it
        ({"cities_meet_floors": "fail", usage_build.DETECTOR: "error"}, None,  # both are said, not only the first
         "The search-text detector couldn't run, so no search was checked. "
         "These report checks failed: cities_meet_floors."),
        ({}, [], "The report checks didn't all run."),
        (None, [("2026-11-16", "email", 1)], "The report checks didn't all run."),  # dbt test killed: no results
    ],
)  # fmt: skip
def test_a_failed_check_is_named_and_an_unmeasured_detector_never_blames_the_models(
    tmp_path, monkeypatch, status, detected, says
):
    def built(**kw):
        (tmp_path / usage_build.DB).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / usage_build.DB).write_bytes(b"")
        results = [
            {"unique_id": f"test.usage.{n}", "status": s, "message": "canary@example.com"}
            for n, s in (status or {}).items()
        ]
        if status is not None:
            (kw["target"] / "run_results.tests.json").write_text(json.dumps({"results": results}))
        return False

    def counted(*a):
        if detected is None:
            raise ValueError("no compiled SQL")
        return detected

    monkeypatch.setattr(usage_build, "build", built)
    monkeypatch.setattr(usage_build, "detector_counts", counted)
    _events, build, *detector = _run_build(tmp_path, monkeypatch, "2026-11-24")
    assert build["summary"] == says and build["firing"] == bool(says) and "canary" not in json.dumps(build)
    assert bool(detector) == (detected is not None)


def test_models_that_fail_open_the_build_alert_and_leave_the_detectors_issue_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(usage_build, "build", lambda **kw: False)  # no database: dbt's models failed
    events, built = _run_build(tmp_path, monkeypatch, "2026-11-24")
    assert not events["firing"] and built["firing"] and "dbt's models failed" in built["summary"]
    gh = FakeGitHub()
    assert triage.sync([built], gh, now="2026-11-24") == [("opened", "prod:usage-build", 1)]
    # the next week the models build and a privacy check fails: the issue gets a comment, not a silent edit
    passed = {"passed": False, "built": True, "found": []}
    leak = usage_build.build_alert(usage_build.build_stages(**passed, bad=["no_city_with_query_or_roaster"]))
    assert triage.fingerprint(leak) != triage.fingerprint(built)
    triage.sync([leak], gh, now="2026-12-01")
    # everything passes: it closes
    fine = usage_build.build_alert(usage_build.build_stages(True, True, [], []))
    assert triage.sync([fine], gh, now="2026-12-08") == [("closed", "prod:usage-build", 1)]


def _serve(lake: Path, build: str = "20261116T060000-abcdef", tables=("dim_roaster", "dim_coffee")) -> Path:
    """A local lake that serves one release, with a column the usage build doesn't read."""
    (lake / "marts").mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table({"build_id": [build]}), lake / "marts/release.parquet")
    folder = lake / "releases" / "run_date=2026-11-16" / f"build={build}"
    folder.mkdir(parents=True)
    for table in tables:
        row = {c: ["x"] for c in usage_build.CATALOG_COLUMNS[table]} | {"price": [1.0]}
        pq.write_table(pa.table(row), folder / f"{table}.parquet")
    return lake


def test_the_served_releases_catalog_is_copied_with_only_the_columns_the_reports_read(tmp_path, monkeypatch):
    monkeypatch.setenv("COFFEEDATA_LAKE", str(_serve(tmp_path / "lake")))
    files, problem = usage_build.served_catalog(tmp_path / "o'neil")
    assert problem is None and set(files) == {"dim_roaster", "dim_coffee"}
    asked = yaml.safe_load((ROOT / "dbt_usage/contracts/handed_files.odcs.yaml").read_text())["schema"]
    asked = {t["name"]: tuple(c["name"] for c in t["properties"]) for t in asked}
    for table, name in (("dim_roaster", "catalog_roasters"), ("dim_coffee", "catalog_coffees")):
        assert tuple(pq.read_schema(files[table]).names) == usage_build.CATALOG_COLUMNS[table] == asked[name]


@pytest.mark.parametrize("tables", [(), ("dim_roaster",), None])
def test_a_catalog_that_cant_be_read_opens_the_build_issue_and_the_detector_still_runs(
    tmp_path, monkeypatch, tables
):
    lake = tmp_path / "secret-lake"
    if tables is not None:
        _serve(lake, tables=tables)
    monkeypatch.setenv("COFFEEDATA_LAKE", str(lake))
    given = []

    def built(**kw):
        given.append(kw["catalog"])
        (tmp_path / usage_build.DB).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / usage_build.DB).write_bytes(b"")
        (kw["target"] / "run_results.tests.json").write_text(json.dumps({"results": [
            {"unique_id": "test.usage.usage_events_are_fresh", "status": "warn"}]}))  # fmt: skip
        return True

    monkeypatch.setattr(usage_build, "build", built)
    monkeypatch.setattr(usage_build, "detector_counts", lambda *a: [])
    monkeypatch.setattr(usage_build, "ROOT", tmp_path.resolve())
    monkeypatch.setattr(cli, "_today", lambda: "2026-11-24")
    monkeypatch.setenv("COFFEEDATA_USAGE", str(_dataset(tmp_path / "usage", "2026-11-24")))
    said = []
    monkeypatch.setattr(cli, "_print", said.append)
    cli.main(["usage-build", "--served", "--alerts-out", str(tmp_path / "alerts.json")])
    _events, outcome, detector = json.loads((tmp_path / "alerts.json").read_text())
    assert given == [{}] and outcome["firing"] and "no click was checked" in outcome["summary"]
    assert str(tmp_path) not in json.dumps(outcome) and "secret-lake" not in json.dumps(outcome)
    assert outcome["checks"][0] == {"name": usage_build.CATALOG, "status": "warning"}
    assert detector["key"] == usage_build.ALERT_KEY and said[0]["warnings"] == "usage_events_are_fresh"


def _triage_usage(path: Path) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
    r = subprocess.run(
        [sys.executable, "-m", "coffeedata.triage", "usage", str(path), "--dry-run", "--run-url", "https://x/run/9"],
        capture_output=True, text=True, env=env | {"PYTHONPATH": str(ROOT / "src")}, cwd=ROOT,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_a_check_that_judged_nothing_opens_its_own_issue_and_never_prod_healths(tmp_path):
    out = _triage_usage(tmp_path / "missing.json")
    assert "1 alert(s) firing: pipeline:usage-health" in out and "pipeline:prod-health" not in out
    (tmp_path / "cut.json").write_text("[{")  # a step killed mid-write judged nothing either
    assert "1 alert(s) firing: pipeline:usage-health" in _triage_usage(tmp_path / "cut.json")
    alerts = tmp_path / "alerts.json"
    alerts.write_text(json.dumps([usage_build.events_alert({"days": 0, "newest": None}, "2026-11-24")]))
    out = _triage_usage(alerts)
    assert "1 alert(s) firing: prod:usage-events" in out and "pipeline:prod-health" not in out
    gh = FakeGitHub()
    judged = triage.usage_pipeline_alert(True, None, None)
    assert triage.sync(
        triage.usage_pipeline_alert(False, "https://x/run/9", "abc"), gh, now="2026-11-24"
    ) == [("opened", "pipeline:usage-health", 1)]
    assert "prod-health" in gh.store[0]["labels"] and "HF_READ_TOKEN" in gh.store[0]["body"]
    assert triage.sync(judged, gh, now="2026-12-01") == [("closed", "pipeline:usage-health", 1)]


def test_the_usage_health_workflow_reads_with_the_hub_token_and_alerts_without_it():
    """Weekly, after prod-health; main only; the Hub token on the one step that reads; the alert job holds
    issues: write and no secret; the private database is never uploaded."""
    text = (ROOT / ".github" / "workflows" / "usage-health.yml").read_text()
    wf = yaml.safe_load(text)
    assert wf["permissions"] == {"contents": "read"}
    assert [c["cron"] for c in wf[True]["schedule"]] == ["13 12 * * 2"] and "workflow_dispatch" in wf[True]
    build, alert = wf["jobs"]["build"], wf["jobs"]["alert"]
    assert build["if"] == "github.ref == 'refs/heads/main'" and "permissions" not in build
    reads = [s for s in build["steps"] if "HF_TOKEN" in str(s.get("env"))]
    assert len(reads) == 1 and "coffeedata usage-build --served --alerts-out" in reads[0]["run"]
    assert reads[0]["env"]["COFFEEDATA_LAKE"] == "${{ vars.LAKE_URL }}"  # the release that --served reads
    assert reads[0]["env"]["HF_TOKEN"] == "${{ secrets.HF_READ_TOKEN || secrets.HF_TOKEN }}"
    (upload,) = [s for s in build["steps"] if "upload-artifact" in s.get("uses", "")]
    assert upload["with"]["path"].endswith("/usage/alerts.json")  # one file: never build/ or the database
    assert "usage.duckdb" not in text.replace("(build/usage.duckdb)", "") and "usage-dbt.log" not in text
    assert alert["permissions"] == {"contents": "read", "issues": "write"}
    assert "secrets." not in yaml.safe_dump(alert) and "github.ref == 'refs/heads/main'" in alert["if"]
    assert "coffeedata.triage usage" in alert["steps"][-1]["run"]
    for step in (s for job in wf["jobs"].values() for s in job["steps"] if s.get("uses")):
        assert "@" in step["uses"] and len(step["uses"].split("@")[1]) == 40, step["uses"]  # pinned by commit
