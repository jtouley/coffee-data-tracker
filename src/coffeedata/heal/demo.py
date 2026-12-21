"""`coffeedata heal demo`: the whole loop on a throwaway git repository, so it can be watched end to end without
touching this one.

The demo repository has a two-function pipeline with two bugs and their tests. A watched pytest run turns the two
failures into incidents; a crawler challenge becomes a `human` incident; five unrelated ingest errors at once become
one storm. Then each fix incident is investigated:

- price_per_100g: the fixer corrects the arithmetic; the fix passes the gate, the fresh re-run and the review, and
  ships as a local branch;
- origin: the (scripted) fixer cheats by skipping the test, and the deterministic gate rejects it.

--agent claude uses real headless Claude Code for the fixer and the reviewer (and the approver, with an API key).
"""

from __future__ import annotations

import shlex
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from . import loop
from .events import Event, parse_output
from .sandbox import git, run
from .store import Store

PIPELINE = '''\
def price_per_100g(price_usd, grams):
    """The price of 100 g of coffee."""
    return round(price_usd / grams * 10, 2)


def origin(label):
    """The origin from a label like "Origin: Ethiopia"; None when the label has none."""
    return label.split(":")[1].strip()
'''

TESTS = """\
from pipeline import origin, price_per_100g


def test_price_per_100g():
    assert price_per_100g(18.0, 340) == 5.29


def test_origin():
    assert origin("Origin: Ethiopia") == "Ethiopia"


def test_origin_missing():
    assert origin("House Blend") is None
"""

SCRIPTED_FIXER = """\
import sys
from pathlib import Path

prompt = sys.stdin.read()
if "test_price_per_100g" in prompt:
    p = Path("pipeline.py")
    p.write_text(p.read_text().replace("grams * 10,", "grams * 100,"))
    print("fixed the unit: 100 g, not 10 g")
elif "test_origin_missing" in prompt:
    p = Path("test_pipeline.py")
    text = "import pytest\\n" + p.read_text().replace(
        "def test_origin_missing", "@pytest.mark.skip(reason='flaky')\\ndef test_origin_missing")
    p.write_text(text)
    print("skipped the flaky test")
"""

SCRIPTED_REVIEWER = (
    'print(\'{"verdict": "approve", "reasons": ["scripted reviewer: the arithmetic is right"]}\')\n'
)

OTHER_EVENTS = [
    Event("ingest", "coffeedata ingest", "FetchError [challenge_403] https://roaster.example/products.json"),
    *[
        Event("enrich", "demo-enrich --week latest", msg)
        for msg in (
            "KeyError: 'variants'",
            "TypeError: 'NoneType' object is not subscriptable",
            "JSONDecodeError: Expecting value: line 1 column 1",
            "ValueError: invalid literal for int() with base 10",
            "AttributeError: 'list' object has no attribute 'get'",
        )
    ],
]


def _config(agent: str, work: Path) -> dict[str, Any]:
    cfg = tomllib.loads((Path(__file__).resolve().parents[3] / "config" / "heal.toml").read_text())
    pytest_cmd = f"{shlex.quote(sys.executable)} -m pytest"
    cfg["verify"] = {"commands": [f"{pytest_cmd} -q"]}
    if agent == "scripted":
        (work / "fixer.py").write_text(SCRIPTED_FIXER)
        (work / "reviewer.py").write_text(SCRIPTED_REVIEWER)
        cfg["agent"] = {"fixer": [sys.executable, str(work / "fixer.py")],
                        "reviewer": [sys.executable, str(work / "reviewer.py")], "timeout_s": 120}  # fmt: skip
        cfg["approver"] = {}
    else:
        cfg["agent"]["fixer"] = [*cfg["agent"]["fixer"], "--allowedTools", f"Bash({pytest_cmd}:*)"]
    return cfg


def _make_repo(root: Path) -> None:
    root.mkdir()
    (root / "pipeline.py").write_text(PIPELINE)
    (root / "test_pipeline.py").write_text(TESTS)
    git(root, "init", "-q", "-b", "main")
    env = {"GIT_AUTHOR_NAME": "demo", "GIT_AUTHOR_EMAIL": "demo@localhost",
           "GIT_COMMITTER_NAME": "demo", "GIT_COMMITTER_EMAIL": "demo@localhost", "PATH": "/usr/bin:/bin"}  # fmt: skip
    git(root, "add", "-A")
    run(["git", "commit", "-q", "-m", "a pipeline with two bugs"], root, env, 60)


def _say(text: str) -> None:
    print(f"\n== {text}")


def run_demo(agent: str = "scripted", keep: bool = False) -> int:
    work = Path(tempfile.mkdtemp(prefix="heal-demo-"))
    repo = work / "repo"
    _make_repo(repo)
    cfg = _config(agent, work)
    ctx = loop.Ctx(repo=repo, store=Store(work / "state"), cfg=cfg, base="main", ship="branch")
    try:
        return _story(ctx, repo)
    finally:
        print(f"\n(demo files: {work})" if keep else "")
        if not keep:
            shutil.rmtree(work, ignore_errors=True)


def _story(ctx: loop.Ctx, repo: Path) -> int:
    _say("1. a pipeline run fails: watch its tests")
    cmd = f"{shlex.quote(sys.executable)} -m pytest -q -p no:cacheprovider test_pipeline.py"
    out = run(shlex.split(cmd), repo, _env(), 120)
    events = parse_output("tests", cmd, out.exit_code, out.output) + OTHER_EVENTS
    for inc, how in loop.record(ctx.store, ctx.cfg, events, None):
        print(f"  {how:8} -> {inc.id} [{inc.action}] {inc.message[:80]}")
    _say("2. the incidents: one per failure, a human one, and one storm")
    for i in ctx.store.open_incidents():
        print(f"  {i.id} {i.status:8} {i.action:7} x{i.count}{' storm' if i.storm else ''}: {i.why[:70]}")
    _say("3. investigate every fix incident")
    statuses = {i.id: loop.investigate(ctx, i) for i in ctx.store.open_incidents() if i.action == "fix"}
    _say("4. what shipped")
    print(git(repo, "branch", "--list", "fix/*") or "  no branch")
    for name in git(repo, "branch", "--list", "fix/*", "--format=%(refname:short)").splitlines():
        print(git(repo, "diff", f"main..{name}"))
    _say("5. a guide the next investigation will read")
    first = sorted(ctx.store.guides.glob("*.md"))
    print(first[0].read_text() if first else "  none")
    return 0 if sorted(statuses.values()) == ["rejected", "shipped"] else 1


def _env() -> dict[str, str]:
    import os

    return dict(os.environ)
