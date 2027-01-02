"""`coffeedata heal ...` (docs/HEAL.md).

watch [--source S] [--investigate] -- CMD...   run a pipeline command; its failures become incidents
ingest EVENTS.jsonl                            events from elsewhere ({source, command, message} per line)
incidents [--all]                              the open incidents (--all: closed ones too)
show ID                                        one incident and its attempts
investigate (ID... | --all)                    sandbox, reproduce, fix, gate, review, approve, ship, learn
resolve ID...                                  close incidents (fixed by hand, or not worth fixing)
guides [TEXT]                                  the guides, or the ones most like TEXT
sql QUERY                                      read-only SQL over the (sandbox) lake
demo [--agent scripted|claude] [--keep]        the whole loop on a throwaway repository
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tomllib
from dataclasses import asdict
from pathlib import Path
from typing import Any

import duckdb

from . import agents, guides, loop, sql
from .events import Event, parse_output
from .sandbox import git
from .store import Store, default_dir


def load_config(path: Path | None, repo: Path) -> dict[str, Any]:
    path = path or repo / "config" / "heal.toml"
    return tomllib.loads(path.read_text())


def _repo() -> Path:
    return Path(git(Path.cwd(), "rev-parse", "--show-toplevel"))


def _ctx(args: argparse.Namespace) -> loop.Ctx:
    repo = _repo()
    cfg = load_config(args.config, repo)
    base = args.base or git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    return loop.Ctx(
        repo=repo,
        store=Store(args.state or default_dir(repo)),
        cfg=cfg,
        base=base,
        lake_src=os.environ.get("COFFEEDATA_LAKE", "lake" if (repo / "lake").exists() else None),
        lake_copy=getattr(args, "lake_copy", None),
        ship=getattr(args, "ship", None) or cfg.get("ship", {}).get("mode", "branch"),
        keep=getattr(args, "keep", False),
        webhook=os.environ.get("COFFEEDATA_HEAL_WEBHOOK"),
    )


def _print_records(records: list[tuple[Any, str]]) -> None:
    for inc, how in records:
        print(f"  {how:8} -> {inc.id} [{inc.action}/{inc.status}] x{inc.count}: {inc.message[:100]}")


def _tee(cmd: list[str]) -> tuple[int, str]:
    """Run the command, streaming its output, and keep a copy."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    assert p.stdout is not None
    chunks = []
    for line in p.stdout:
        sys.stdout.write(line)
        chunks.append(line)
    return p.wait(), "".join(chunks)


def cmd_watch(args: argparse.Namespace) -> int:
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not cmd:
        raise SystemExit("heal watch: give a command after --")
    ctx = _ctx(args)
    code, output = _tee(cmd)
    events = parse_output(args.source or Path(cmd[0]).name, " ".join(cmd), code, output)
    print(f"\nheal: exit {code}, {len(events)} error event(s)")
    records = loop.record(ctx.store, ctx.cfg, events, agents.tiebreaker(ctx.cfg))
    _print_records(records)
    if args.investigate:
        todo = {i.id: i for i, how in records if how in ("new", "storm")}
        for inc in todo.values():
            if inc.merged_into is None and inc.status == "new":  # not one a storm folded in
                loop.investigate(ctx, inc)
    return code


def cmd_ingest(args: argparse.Namespace) -> int:
    ctx = _ctx(args)
    lines = Path(args.file).read_text().splitlines()
    events = [Event.from_dict(json.loads(x)) for x in lines if x.strip()]
    _print_records(loop.record(ctx.store, ctx.cfg, events, agents.tiebreaker(ctx.cfg)))
    return 0


def cmd_incidents(args: argparse.Namespace) -> int:
    store = Store(args.state or default_dir(_repo()))
    rows = store.incidents.values() if args.all else store.open_incidents()
    for i in rows:
        tag = " storm" if i.storm else ""
        print(f"{i.id}  {i.status:15} {i.action:7} x{i.count:<4}{tag} {i.source}: {i.message[:90]}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    store = Store(args.state or default_dir(_repo()))
    print(json.dumps(asdict(store.get(args.id)), indent=1))
    return 0


def cmd_investigate(args: argparse.Namespace) -> int:
    ctx = _ctx(args)
    if args.all:
        todo = [
            i
            for i in ctx.store.open_incidents()
            if i.action == "fix" and i.status in ("new", "rejected", "failed")
        ]
    else:
        todo = [ctx.store.get(x) for x in args.ids]
    results = [loop.investigate(ctx, inc, force=args.force) for inc in todo[: args.max]]
    return 0 if all(r in ("shipped", "fixed", "not-reproduced") for r in results) else 1


def cmd_resolve(args: argparse.Namespace) -> int:
    store = Store(args.state or default_dir(_repo()))
    for x in args.ids:
        store.get(x).status = "resolved"
    store.save()
    return 0


def cmd_guides(args: argparse.Namespace) -> int:
    store = Store(args.state or default_dir(_repo()))
    if args.text:
        print("\n\n".join(guides.search(store.guides, " ".join(args.text))) or "no similar guide")
    else:
        for p in sorted(store.guides.glob("*.md")):
            print(p.read_text().splitlines()[0], f"({p})")
    return 0


def cmd_sql(args: argparse.Namespace) -> int:
    try:
        cols, rows = sql.query(args.query, args.lake, args.limit)
    except sql.QueryRefused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    except duckdb.Error as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(sql.render(cols, rows))
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    from .demo import run_demo

    return run_demo(args.agent, args.keep)


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--state", type=Path, help="state directory (default $COFFEEDATA_HEAL_STATE or ~/.local/state)"
    )
    p.add_argument("--config", type=Path, help="default config/heal.toml")
    p.add_argument(
        "--base", help="the branch fixes start from and ship against (default: the current branch)"
    )


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="coffeedata heal", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = p.add_subparsers(required=True)

    def add(name: str, fn: Any, help_: str) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_)
        sp.set_defaults(fn=fn)
        _common(sp)
        return sp

    w = add("watch", cmd_watch, "run a command; its failures become incidents")
    w.add_argument("--source", help="the pipeline's name (default: the command's)")
    w.add_argument("--investigate", action="store_true", help="investigate new fix incidents straight away")
    w.add_argument("cmd", nargs=argparse.REMAINDER)
    add("ingest", cmd_ingest, "classify events from a JSONL file").add_argument("file")
    add("incidents", cmd_incidents, "list incidents").add_argument("--all", action="store_true")
    add("show", cmd_show, "one incident").add_argument("id")
    inv = add("investigate", cmd_investigate, "attempt fixes")
    inv.add_argument("ids", nargs="*")
    inv.add_argument("--all", action="store_true", help="every open fix incident not yet shipped")
    inv.add_argument("--max", type=int, default=3, help="at most this many incidents, one at a time")
    inv.add_argument(
        "--force", action="store_true", help="investigate even when the policy says monitor or human"
    )
    inv.add_argument("--lake-copy", type=Path, help="a local, read-only lake copy to clone into the sandbox")
    inv.add_argument("--ship", choices=("branch", "pr", "none"), help="default: config ship.mode")
    inv.add_argument("--keep", action="store_true", help="keep the sandbox for inspection")
    add("resolve", cmd_resolve, "close incidents").add_argument("ids", nargs="+")
    add("guides", cmd_guides, "list or search guides").add_argument("text", nargs="*")
    s = add("sql", cmd_sql, "read-only SQL over the local lake")
    s.add_argument("query")
    s.add_argument("--lake", help="default $COFFEEDATA_LAKE")
    s.add_argument("--limit", type=int, default=50)
    d = add("demo", cmd_demo, "the whole loop on a throwaway repository")
    d.add_argument("--agent", choices=("scripted", "claude"), default="scripted")
    d.add_argument("--keep", action="store_true", help="keep the demo repository")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
