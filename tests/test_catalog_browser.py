"""The catalog's search and filters in a real browser (tests/browser/catalog_flow.js), at 390 px and on desktop, light
and dark, and at 320 px with the charts: the roaster's city and state in the search box (cities and state names,
two-letter codes as whole words only), the State filter, "Show more" past the first 500 rows, a slow catalog.json and a
failed one with Try again. The page is the real template, rendered as the site renders it; its catalog.json is a small one written
here. Needs Node with Playwright (skipped without it, except under REQUIRE_BROWSER, as in CI); axe runs where
axe-core is installed. CATALOG_SCREENSHOTS=<dir> keeps the screenshots."""

import os
import subprocess
import threading
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from coffeedata import site

from .help_app_browser import BROWSER, _playwright
from .help_catalog_browser import KEY, render
from .help_smoke_web import QuietFiles

pytestmark = pytest.mark.skipif(
    not _playwright(axe=False) and not os.environ.get("REQUIRE_BROWSER"),
    reason="Node with Playwright not installed",
)

# (name, city, state): Miami holds "mi", Michigan City sits in Indiana, Oakland's "La Paloma" holds "la", two roasters
# are in the two Kansas Citys, York, PA sits inside "New York", and one roaster has no city.
# main's columns, then the two added at the end


def test_catalog_search_and_state_filter_in_a_browser(tmp_path):
    render(tmp_path / "site")
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietFiles, directory=str(tmp_path / "site")))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    shots = Path(os.environ.get("CATALOG_SCREENSHOTS") or tmp_path / "shots")
    shots.mkdir(parents=True, exist_ok=True)
    try:
        r = subprocess.run(
            ["node", str(BROWSER / "catalog_flow.js"), f"http://127.0.0.1:{server.server_port}", str(shots), KEY],
            capture_output=True, text=True, timeout=300, cwd=BROWSER,
        )  # fmt: skip
    finally:
        server.shutdown()
        thread.join()
    assert r.returncode == 0, r.stderr[-3000:]
    assert {p.name for p in shots.iterdir()} == {
        f"catalog-michigan-{w}-{scheme}.png"
        for w in ("320", "390", "desktop", "zoom200")
        for scheme in ("light", "dark")
    }


def test_state_words_read_the_longest_name_first():
    """ "west virginia" is read as one state before "virginia", and every code has a name to show."""
    names = [name for name, _ in site.STATE_WORDS]
    assert names.index("west virginia") < names.index("virginia")
    assert names.index("district of columbia") < names.index("washington")
    assert site.STATE_TITLES["DC"] == "District of Columbia" and site.STATE_TITLES["NC"] == "North Carolina"
    assert set(site.STATE_TITLES) == set(site.US_STATES)
