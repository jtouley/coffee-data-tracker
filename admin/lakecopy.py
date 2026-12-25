"""The admin's lake, with local copies of the small log tables its pages read whole.

These tables are hundreds of small files (one per job attempt, crawl batch, build or serving). Read in place, DuckDB
asks the Hub about each file again on every query, which took longer than a page waits. A lake file never changes once
published, so each is downloaded once, into the admin's cache folder, and only new ones after that. A read that runs
out of time keeps what it downloaded, so the retry starts further on.

The Hub's listing decides which files a read sees: a file removed from the lake is no longer read, and a replaced one
(a table's schema file) has a new blob id, so it is downloaded again. Every other table is read in place.
"""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from huggingface_hub import HfApi, hf_hub_url
from huggingface_hub.errors import EntryNotFoundError
from huggingface_hub.hf_api import RepoFile

from coffeedata.lake import SCHEMA_FILES, Lake

COPIED = ("job_manifests", "fetches", "builds", "serving_log")
LISTED_S = 10.0  # one page's reads share a listing; the next page sees files published since
DOWNLOADS = 32  # at once: small files, so the wait is the network's


class CopiedLake(Lake):
    """A read-only remote Lake whose COPIED tables are read from local copies."""

    def __init__(self, url: str, folder: Path):
        super().__init__(url, read_only=True)
        self.folder = folder
        self.repo, _, rev = self.url.removeprefix("hf://datasets/").partition("@")
        self.rev = rev or "main"
        token = os.environ.get("HF_TOKEN")
        self.api = HfApi(token=token)
        self.http = httpx.Client(
            follow_redirects=True,  # to the Hub's file store; httpx drops the token when the host changes
            timeout=15,
            headers={"authorization": f"Bearer {token}"} if token else {},
            limits=httpx.Limits(max_connections=DOWNLOADS, max_keepalive_connections=DOWNLOADS),
        )
        self.pool = ThreadPoolExecutor(DOWNLOADS, thread_name_prefix="lake-copy")
        self._locks = {
            t: threading.Lock() for t in COPIED
        }  # two reads of a table never download a file twice
        self._listed: dict[str, tuple[float, list[RepoFile]]] = {}

    def _list(self, table: str) -> list[RepoFile]:
        at, files = self._listed.get(table, (0.0, []))
        if table not in self._listed or time.monotonic() - at > LISTED_S:
            try:
                tree = self.api.list_repo_tree(
                    self.repo, table, repo_type="dataset", revision=self.rev, recursive=True
                )
                files = [f for f in tree if isinstance(f, RepoFile) and f.path.endswith(".parquet")]
            except EntryNotFoundError:  # nothing was ever published to this table
                files = []
            self._listed[table] = (time.monotonic(), files)
        return files

    def _copy(self, file: RepoFile) -> str:
        path = self.folder / file.blob_id / file.path
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            part = path.with_suffix(".part")
            part.write_bytes(self._download(file))
            part.rename(path)
        return str(path)

    def _get(self, file: RepoFile) -> tuple[bytes | None, str, bool]:
        """One try at a file: its bytes, or None with what went wrong and whether to try again."""
        try:
            r = self.http.get(hf_hub_url(self.repo, file.path, repo_type="dataset", revision=self.rev))
        except httpx.TransportError as e:
            return None, type(e).__name__, True
        if r.status_code == 200 and len(r.content) == file.size:
            return r.content, "", False
        return None, f"HTTP {r.status_code}, {len(r.content)} bytes of {file.size}", r.status_code // 100 != 4

    def _download(self, file: RepoFile) -> bytes:
        """The file's bytes. Errors name the file and the status only: a page shows them, and the file store's own
        address carries a signature."""
        content, problem, again = self._get(file)
        if again:
            content, problem, _ = self._get(file)
        if content is None:
            raise OSError(f"couldn't copy {file.path}: {problem}")
        return content

    def _copies(self, table: str, week: str | None = None) -> list[str]:
        """Local paths of a table's files, or of one week's and the table's schema file."""
        with self._locks[table]:
            files = self._list(table)
            if week:
                folder = f"{table}/run_date={week}/"
                files = [f for f in files if f.path.startswith(folder) or f.path == SCHEMA_FILES[table]]
            return list(self.pool.map(self._copy, files))

    def names(self, table: str, con) -> list[str]:
        if table not in COPIED:
            return super().names(table, con)
        with self._locks[table]:
            return [f.path for f in self._list(table)]

    def sources(self, table: str) -> list[str]:
        """A table with no files reads in place, so it fails as it would without copies (`no_files`)."""
        return (self._copies(table) if table in COPIED else []) or super().sources(table)

    def week_sources(self, table: str, week: str) -> list[str]:
        return (self._copies(table, week) if table in COPIED else []) or super().week_sources(table, week)


def open_lake(url: str, folder: Path) -> Lake:
    """The admin's lake: a remote one with copies in `folder`, a local one read where it is."""
    return CopiedLake(url, folder) if url.startswith("hf://") else Lake(url, read_only=True)
