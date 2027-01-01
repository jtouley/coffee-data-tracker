"""Shared dbt test setup."""

import copy
import io
import json
import os
import subprocess
import tempfile
from collections.abc import Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path

import duckdb

ROOT = Path(__file__).parent.parent
FIX = Path(__file__).parent / "fixtures"
# Every model of the private importers project, which only its own database file may hold.
PRIVATE_MODELS = {p.stem for p in (ROOT / "dbt_importers/models").rglob("*") if p.suffix in (".sql", ".py")}
_IN_PROCESS_COMMANDS = frozenset({"build", "run", "test"})
_PARSED_MANIFEST = None


@contextmanager
def _temp_env(overrides: dict[str, str]):
    old = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _invoke_dbt(args: list[str], env: dict[str, str], manifest=None):
    """Run dbt in-process via dbtRunner, capturing log lines and closing DuckDB connections on exit."""
    from dbt.adapters.duckdb.connections import DuckDBConnectionManager
    from dbt.cli.main import dbtRunner

    lines: list[str] = []

    def _capture(event) -> None:
        msg = getattr(event.info, "msg", "")
        if msg:
            lines.append(msg)

    buf_out, buf_err = io.StringIO(), io.StringIO()
    old_cwd = os.getcwd()
    with _temp_env(env):
        os.chdir(ROOT)
        try:
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                res = dbtRunner(manifest=manifest, callbacks=[_capture]).invoke(args)
        finally:
            os.chdir(old_cwd)
            DuckDBConnectionManager.close_all_connections()
    return res, "\n".join(lines), buf_out.getvalue(), buf_err.getvalue()


def _cached_manifest():
    """Parse dbt/ once per pytest worker with catalog name `coffee` (matching tmp_path / 'coffee.duckdb')."""
    global _PARSED_MANIFEST
    if _PARSED_MANIFEST is not None:
        return _PARSED_MANIFEST
    with tempfile.TemporaryDirectory() as td:
        tp = Path(td)
        env = {
            "COVENANT_PROJECT": str(ROOT),
            "COVENANT_STAGED": str(tp / "lake"),
            "COVENANT_WAREHOUSE": str(tp / "coffee.duckdb"),
            "COVENANT_BUILD_ID": "",
            "COVENANT_SERVED": "",
            "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
        }
        args = [
            "parse",
            "--no-use-colors",
            "--project-dir",
            "dbt",
            "--profiles-dir",
            "dbt",
            "--vars",
            json.dumps({"config_dir": str(FIX)}),
            "--target-path",
            str(tp / "target"),
            "--log-path",
            str(tp / "logs"),
        ]
        res, log, out, err = _invoke_dbt(args, env)
        if not res.success or res.result is None:
            raise RuntimeError(f"dbt parse failed: {res.exception}\n{log}\n{out}\n{err}")
        _PARSED_MANIFEST = res.result
    return _PARSED_MANIFEST


def run_dbt(lake, tmp_path, *args, build_id="", served="", **extra_vars):
    """dbt over a lake as covenant runs it: the lake's folders are its files, and the build's id is in the
    environment, with the folder of what is served now (lakehelp.served_now), if anything is."""
    cli_args = [
        *args,
        "--no-use-colors",
        "--project-dir",
        "dbt",
        "--profiles-dir",
        "dbt",
        "--vars",
        json.dumps({"config_dir": str(FIX)} | extra_vars),
        "--target-path",
        str(tmp_path / "target"),
        "--log-path",
        str(tmp_path / "logs"),
    ]
    env = {
        "COVENANT_PROJECT": str(ROOT),
        "COVENANT_STAGED": str(lake.root),
        "COVENANT_WAREHOUSE": str(tmp_path / "coffee.duckdb"),
        "COVENANT_BUILD_ID": build_id,
        "COVENANT_SERVED": str(served),
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    }
    if not args or args[0] not in _IN_PROCESS_COMMANDS:
        return subprocess.run(
            ["dbt", *cli_args], cwd=ROOT, env=os.environ | env, capture_output=True, text=True
        )
    res, log, out, err = _invoke_dbt(cli_args, env, manifest=copy.deepcopy(_cached_manifest()))
    # What the console would have shown, once: dbt prints each event and also hands it to the callback.
    stdout = out or log
    stderr = err if not res.exception else f"{err}\n{res.exception}".strip()
    return subprocess.CompletedProcess(["dbt", *cli_args], 0 if res.success else 1, stdout, stderr)


def build(
    lake, tmp_path, check=True, *, select: str | Sequence[str] | None = None, tests: bool = True, **extra_vars
):
    db = tmp_path / "coffee.duckdb"
    if db.exists():
        db.unlink()
    sel = [select] if isinstance(select, str) else list(select or ())
    # Like the weekly build, without dbt's unit tests: test_dbt_unit_tests runs those.
    # Always use `build` (never `run`) so seed dependencies (usps_states, iso_3166_1, ...) load too.
    cmd = (
        ["build", "--exclude", "resource_type:unit_test"]
        if tests
        else [
            "build",
            "--exclude",
            "resource_type:test",
            "resource_type:unit_test",
        ]
    )
    if sel:
        cmd.extend(["--select", *sel])
        if tests:
            cmd.extend(["--indirect-selection", "empty"])
    r = run_dbt(lake, tmp_path, *cmd, **extra_vars)
    if not check:
        return r
    assert r.returncode == 0, r.stdout[-4000:]
    con = duckdb.connect(str(db), read_only=True)
    # The main build's database (what the release, the site, the exports and the MCP server read) never holds a table
    # of the private importers project (dbt_importers/).
    built = {t for (t,) in con.execute("select table_name from information_schema.tables").fetchall()}
    assert not built & PRIVATE_MODELS, built & PRIVATE_MODELS
    assert not any("importer" in t or "royal" in t for t in built), built
    return con
