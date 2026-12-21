"""app/static/app.js type-checks: TypeScript reads it as served (plain JavaScript with JSDoc types, app/tsconfig.json)
and emits nothing. Uses the TypeScript pinned in tests/browser/package.json (`npm ci` there); skipped where it isn't
installed, except in CI (REQUIRE_BROWSER=1), where a skip would hide a failure."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
TSC = ROOT / "tests" / "browser" / "node_modules" / ".bin" / "tsc"


@pytest.mark.skipif(
    not TSC.exists() and not os.environ.get("REQUIRE_BROWSER"),
    reason="TypeScript not installed (npm ci in tests/browser)",
)
def test_app_js_type_checks() -> None:
    assert TSC.exists(), "TypeScript isn't installed: run npm ci in tests/browser"
    r = subprocess.run(
        [str(TSC), "-p", str(ROOT / "app" / "tsconfig.json")], capture_output=True, text=True, timeout=120
    )
    assert r.returncode == 0, r.stdout + r.stderr
