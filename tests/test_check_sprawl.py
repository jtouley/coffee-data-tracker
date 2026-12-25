"""scripts/check_sprawl.py and scripts/check_jscpd_baseline.py on throwaway projects: the ways a baseline could
hide new sprawl."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def project(root: Path, checks: list[str], tests: dict[str, str], baseline: dict[str, object]) -> Path:
    (root / "pyproject.toml").write_text(
        "[tool.check_sprawl]\n"
        f"checks = {json.dumps(checks)}\n"
        "pytest_args = ['-p', 'no:randomly', '-p', 'no:xdist']\n"
        "[tool.pytest.ini_options]\naddopts = ''\n"
    )
    (root / ".sprawl-baseline.json").write_text(json.dumps(baseline))
    for name, body in tests.items():
        (root / "tests" / name).parent.mkdir(parents=True, exist_ok=True)
        (root / "tests" / name).write_text(body)
    (root / "tests").mkdir(exist_ok=True)
    return root


def run(
    root: Path, script: str, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script), *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def sprawl(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return run(root, "check_sprawl.py", *args)


def baseline(root: Path) -> dict[str, object]:
    return dict(json.loads((root / ".sprawl-baseline.json").read_text()))


def test_a_module_that_fails_to_import_fails_dead_fixtures(tmp_path: Path) -> None:
    root = project(
        tmp_path,
        ["dead-fixtures"],
        {
            "conftest.py": "import pytest\n\n\n@pytest.fixture\ndef only_for_broken():\n    return 1\n",
            "test_broken.py": "import no_such_module\n\n\ndef test_x(only_for_broken):\n    assert only_for_broken\n",
        },
        {"dead-fixtures": []},
    )
    proc = sprawl(root, "--ci")
    assert proc.returncode != 0
    assert "pytest --dead-fixtures failed" in proc.stdout + proc.stderr


def test_an_unknown_check_name_fails(tmp_path: Path) -> None:
    proc = sprawl(project(tmp_path, ["test-imports", "dead-fixturez"], {}, {}))
    assert proc.returncode != 0
    assert "dead-fixturez" in proc.stderr


def test_only_real_test_modules_count_as_test_imports(tmp_path: Path) -> None:
    root = project(
        tmp_path,
        ["test-imports"],
        {
            "__init__.py": "",
            "test_a.py": "X = 1\n",
            "test_rel.py": "from .test_a import X\n",
            "test_dyn.py": "import importlib\n\nA = importlib.import_module('tests.test_a')\n",
            "helper.py": "from tests import test_a\n",
            "test_fn.py": "from pkg.health import test_connection\n",
        },
        {"test-imports": []},
    )
    found = sprawl(root).stdout
    for importer in ("test_rel.py", "test_dyn.py", "helper.py"):
        assert f"+ tests/{importer} -> test_a" in found
    assert "test_fn.py" not in found


def test_update_only_drops_and_accept_new_adds_loudly(tmp_path: Path) -> None:
    root = project(
        tmp_path,
        ["test-imports"],
        {"test_a.py": "X = 1\n", "test_b.py": "from test_a import X\n"},
        {"test-imports": ["tests/test_gone.py -> test_a"]},
    )
    update = sprawl(root, "--update")
    assert update.returncode == 0
    assert "- tests/test_gone.py -> test_a" in update.stdout
    assert "NOT added" in update.stdout
    assert baseline(root)["test-imports"] == []

    accept = sprawl(root, "--accept-new")
    assert "+ tests/test_b.py -> test_a   <-- NEW DEBT ACCEPTED" in accept.stdout
    assert baseline(root)["test-imports"] == ["tests/test_b.py -> test_a"]
    assert sprawl(root).returncode == 0


def test_changing_the_settings_fails_until_accepted(tmp_path: Path) -> None:
    root = project(tmp_path, ["test-imports"], {}, {"test-imports": []})
    sprawl(root, "--accept-new")
    assert sprawl(root).returncode == 0
    with (root / "pyproject.toml").open("a") as f:
        f.write("[tool.vulture]\nmin_confidence = 100\n")
    loosened = sprawl(root)
    assert loosened.returncode == 1
    assert "settings" in loosened.stdout
    sprawl(root, "--update")
    assert sprawl(root).returncode == 1, "--update must not record a new settings digest"


def test_a_deleted_settings_digest_fails_and_update_does_not_restore_it(tmp_path: Path) -> None:
    root = project(tmp_path, ["test-imports"], {}, {"test-imports": []})
    sprawl(root, "--accept-new")
    with (root / "pyproject.toml").open("a") as f:
        f.write("[tool.vulture]\nmin_confidence = 100\n")
    stripped = {k: v for k, v in baseline(root).items() if k != "_settings_sha256"}
    (root / ".sprawl-baseline.json").write_text(json.dumps(stripped))
    missing = sprawl(root)
    assert missing.returncode == 1
    assert "is missing from" in missing.stdout
    sprawl(root, "--update")
    assert "_settings_sha256" not in baseline(root), "--update must not record a digest"
    assert sprawl(root).returncode == 1
    sprawl(root, "--accept-new")
    assert sprawl(root).returncode == 0


def test_a_test_import_by_a_name_that_ends_the_importers_name_is_flagged(tmp_path: Path) -> None:
    root = project(
        tmp_path,
        ["test-imports"],
        {"test_app.py": "X = 1\n", "smoke_test_app.py": "import test_app\n"},
        {"test-imports": []},
    )
    assert "+ tests/smoke_test_app.py -> test_app" in sprawl(root).stdout


def test_repeated_dead_code_messages_stay_distinct() -> None:
    sys.path.insert(0, str(SCRIPTS))
    try:
        import check_sprawl
    finally:
        sys.path.remove(str(SCRIPTS))
    assert check_sprawl.numbered(["f.py: unreachable code", "f.py: unreachable code", "g.py: x"]) == {
        "f.py: unreachable code",
        "f.py: unreachable code #2",
        "g.py: x",
    }


FAKE_NPX = """#!{python}
import json, sys
path = sys.argv[sys.argv.index("--baseline") + 1]
json.dump({{"version": 2, "fingerprints": json.load(open("current.json"))}}, open(path, "w"))
"""


def test_a_fixed_clone_left_in_the_jscpd_baseline_fails(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    npx = bin_dir / "npx"
    npx.write_text(FAKE_NPX.format(python=sys.executable))
    npx.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    recorded = {"aaa": 2, "bbb": 1}
    (tmp_path / ".jscpd-baseline.json").write_text(json.dumps({"version": 2, "fingerprints": recorded}))

    (tmp_path / "current.json").write_text(json.dumps({**recorded, "ccc": 1}))
    assert run(tmp_path, "check_jscpd_baseline.py", env=env).returncode == 0, "new clones are the hook's job"

    (tmp_path / "current.json").write_text(json.dumps({"aaa": 1}))
    stale = run(tmp_path, "check_jscpd_baseline.py", env=env)
    assert stale.returncode == 1
    assert "  - aaa\n  - bbb" in stale.stdout, "one copy of aaa fixed counts as stale too"
