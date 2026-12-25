"""The admin's lake, with local copies of the small log tables its pages read whole.

These tables are hundreds of small files (one per job attempt, crawl batch, build or serving). Read in place, DuckDB
asks the Hub about each file again on every query, which took longer than a page waits. A lake file never changes once
published, so each is downloaded once, into the admin's cache folder, and only new ones after that. A read that runs
out of time stops there and keeps what it downloaded, so the retry starts further on.

The Hub's listing decides which files a read sees: a file removed from the lake is no longer read, and a replaced one
(a table's schema file) has a new blob id, so it is downloaded again. Every other table is read in place.
"""

from __future__ import annotations

import contextvars
import os
import threading
import time
import uuid
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path

import httpx
from huggingface_hub import hf_hub_url

from coffeedata.lake import SCHEMA_FILES, Lake

HUB = "https://huggingface.co"
COPIED = ("job_manifests", "fetches", "builds", "serving_log")
LISTED_S = 10.0  # one page's reads share a listing; the next page sees files published since
DOWNLOADS = 32  # at once: small files, so the wait is the network's
WAITS = (0.5, 2.0)  # seconds before each retry; a Retry-After is honoured up to RETRY_AFTER_MAX
RETRY_AFTER_MAX = 5.0
REQUEST_S = 10.0
READ_S = 25.0  # a read outside a page part

# When (time.monotonic) the page part being read gives up. Reader (main.py) sets it, also in the thread that reads.
DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("admin_deadline", default=None)


class CopyError(Exception):
    """The Hub didn't give a listing or a file. The page shows the message, so it has no address (the file store's
    carries a signature), and it never reads as "no files yet" (queries._empty_ok), which would show an empty week."""


@dataclass(frozen=True)
class HubFile:
    path: str
    blob: str
    size: int


def _left(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


class CopiedLake(Lake):
    """A read-only remote Lake whose COPIED tables are read from local copies."""

    def __init__(self, url: str, folder: Path):
        super().__init__(url, read_only=True)
        self.folder = folder
        self.repo, _, rev = self.url.removeprefix("hf://datasets/").partition("@")
        self.rev = rev or "main"
        token = os.environ.get("HF_TOKEN")
        self.http = httpx.Client(
            follow_redirects=True,  # to the Hub's file store; httpx drops the token when the host changes
            headers={"authorization": f"Bearer {token}"} if token else {},
            limits=httpx.Limits(max_connections=DOWNLOADS, max_keepalive_connections=DOWNLOADS),
        )
        self.pool = ThreadPoolExecutor(DOWNLOADS, thread_name_prefix="lake-copy")
        # Two locks a table, so the week list (names only) never waits for a copy in progress.
        self._listing = {t: threading.Lock() for t in COPIED}
        self._copying = {t: threading.Lock() for t in COPIED}
        self._listed: dict[str, tuple[float, list[HubFile]]] = {}

    def _get(self, url: str, what: str, deadline: float) -> httpx.Response:
        """The Hub's answer, 200 or 404. A dropped connection, a 408, 429 or 5xx is tried again after a wait, while
        the read that wants it still has time."""
        problem = "out of time"
        for pause in (*WAITS, None):
            asked = 0.0
            left = _left(deadline)
            if not left:
                break
            try:
                r = self.http.get(url, timeout=min(REQUEST_S, left))
                if r.status_code in (200, 404):
                    return r
                problem = f"the Hub answered {r.status_code}"
                if r.status_code not in (408, 429) and r.status_code < 500:
                    break
                after = r.headers.get("retry-after", "")
                asked = min(float(after), RETRY_AFTER_MAX) if after.isdigit() else 0.0
            except httpx.TransportError as e:
                problem = type(e).__name__
            if pause is not None:
                time.sleep(min(max(pause, asked), _left(deadline)))
        raise CopyError(f"couldn't read {what}: {problem}")

    def _tree(self, table: str, deadline: float) -> list[HubFile]:
        files: list[HubFile] = []
        url = f"{HUB}/api/datasets/{self.repo}/tree/{self.rev}/{table}?recursive=true"
        while url:
            r = self._get(url, f"the list of {table}", deadline)
            if r.status_code == 404:  # nothing was ever published to this table
                return []
            files += [
                HubFile(f["path"], f["oid"], f["size"])
                for f in r.json()
                if f["type"] == "file" and f["path"].endswith(".parquet")
            ]
            url = r.links.get("next", {}).get("url", "")
            if url and not url.startswith(f"{HUB}/"):  # the token goes to the Hub only
                raise CopyError(f"couldn't read the list of {table}: its next page isn't on the Hub")
        return files

    def _locked(self, lock: threading.Lock, table: str, deadline: float) -> None:
        if not lock.acquire(timeout=_left(deadline)):
            raise CopyError(f"another read of {table} is still copying it")

    def _files(self, table: str, deadline: float) -> list[HubFile]:
        self._locked(self._listing[table], table, deadline)
        try:
            at, files = self._listed.get(table, (0.0, []))
            if table not in self._listed or time.monotonic() - at > LISTED_S:
                files = self._tree(table, deadline)
                self._listed[table] = (time.monotonic(), files)
            return files
        finally:
            self._listing[table].release()

    def _path(self, file: HubFile) -> Path:
        return self.folder / file.blob / file.path

    def _copy(self, file: HubFile, deadline: float) -> None:
        url = hf_hub_url(self.repo, file.path, repo_type="dataset", revision=self.rev, endpoint=HUB)
        r = self._get(url, file.path, deadline)
        if r.status_code == 404:  # removed since it was listed: the next read lists again
            self._listed.pop(file.path.split("/")[0], None)
            raise CopyError(f"{file.path} was just removed from the lake; try again")
        if len(r.content) != file.size:
            raise CopyError(f"couldn't read {file.path}: got {len(r.content)} bytes of {file.size}")
        path = self._path(file)
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(
            f"{uuid.uuid4().hex}.part"
        )  # its own: a read that gave up may still be writing one
        part.write_bytes(r.content)
        os.replace(part, path)

    def _copies(self, table: str, week: str | None = None) -> list[str]:
        """Local paths of a table's files, or of one week's and the table's schema file. At the deadline the downloads
        not yet started are dropped, so a page that gave up doesn't keep its thread from the next one."""
        deadline = DEADLINE.get() or time.monotonic() + READ_S
        files = self._files(table, deadline)
        if week:
            folder = f"{table}/run_date={week}/"
            files = [f for f in files if f.path.startswith(folder) or f.path == SCHEMA_FILES[table]]
        self._locked(self._copying[table], table, deadline)
        try:
            jobs = [self.pool.submit(self._copy, f, deadline) for f in files if not self._path(f).exists()]
            done, waiting = wait(jobs, timeout=_left(deadline), return_when=FIRST_EXCEPTION)
            for job in waiting:
                job.cancel()
            for job in done:
                job.result()
            if waiting:
                raise CopyError(f"{len(waiting)} files of {table} are still to be copied")
        finally:
            self._copying[table].release()
        return [str(self._path(f)) for f in files]

    def names(self, table: str, con) -> list[str]:
        if table not in COPIED:
            return super().names(table, con)
        return [f.path for f in self._files(table, DEADLINE.get() or time.monotonic() + READ_S)]

    def sources(self, table: str) -> list[str]:
        """A table with no files reads in place, so it fails as it would without copies (`no_files`)."""
        return (self._copies(table) if table in COPIED else []) or super().sources(table)

    def week_sources(self, table: str, week: str) -> list[str]:
        return (self._copies(table, week) if table in COPIED else []) or super().week_sources(table, week)


def open_lake(url: str, folder: Path) -> Lake:
    """The admin's lake: a remote one with copies in `folder`, a local one read where it is."""
    return CopiedLake(url, folder) if url.startswith("hf://") else Lake(url, read_only=True)
