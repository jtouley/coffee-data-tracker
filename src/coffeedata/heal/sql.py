"""Ad hoc, read-only SQL over a local lake, the fixer's data tool: `coffeedata heal sql "<query>"`.

One read statement (SELECT, WITH, FROM, DESCRIBE, SUMMARIZE, SHOW), file paths relative to the lake, no extension
loading (so no http or hf:// reads), at most `limit` rows printed tab-separated.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import duckdb

READ = re.compile(r"^\s*(select|with|from|describe|summarize|show)\b", re.I)


class QueryRefused(ValueError):
    pass


def check(query: str) -> str:
    q = query.strip().rstrip(";").strip()
    if not READ.match(q):
        raise QueryRefused("only one read statement: SELECT, WITH, FROM, DESCRIBE, SUMMARIZE or SHOW")
    if ";" in q:
        raise QueryRefused("one statement at a time")
    if re.search(
        r"\b(copy|attach|install|load|export|pragma|set|create|insert|update|delete|drop|alter)\b", q, re.I
    ):
        raise QueryRefused("the query names a statement that writes, attaches or loads")
    return q


def lake_dir(lake: str | None) -> Path:
    lake = lake or os.environ.get("COFFEEDATA_LAKE") or "lake"
    if "://" in lake:
        raise QueryRefused("the lake is remote: heal sql reads only a local copy")
    return Path(lake).resolve()


def query(sql: str, lake: str | None = None, limit: int = 50) -> tuple[list[str], list[tuple[object, ...]]]:
    q = check(sql)
    con = duckdb.connect(
        ":memory:", config={"autoinstall_known_extensions": False, "autoload_known_extensions": False}
    )
    try:
        con.execute(f"SET file_search_path = '{str(lake_dir(lake)).replace(chr(39), '')}'")
        cur = con.execute(q)
        cols = [d[0] for d in cur.description or []]
        return cols, cur.fetchmany(limit)
    finally:
        con.close()


def render(cols: list[str], rows: list[tuple[object, ...]]) -> str:
    return "\n".join(["\t".join(cols), *("\t".join("" if v is None else str(v) for v in r) for r in rows)])
