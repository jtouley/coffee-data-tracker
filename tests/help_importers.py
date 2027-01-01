"""Shared importers test setup."""

from __future__ import annotations

import types
from datetime import UTC, date, datetime
from pathlib import Path

import httpx

from coffeedata import importers
from coffeedata.http import PoliteClient
from coffeedata.lake import IMPORTER_TABLES, Lake

FIXTURES = Path(__file__).parent / "fixtures" / "importers"
CI_HTML = (FIXTURES / "cafeimports.html").read_text()
IA_HTML = (FIXTURES / "interamerican.html").read_text()
NOW = datetime(2026, 11, 11, 17, 37, 5, 123, tzinfo=UTC)  # a Wednesday
MON = date(2026, 11, 9)  # its week
NEXT = datetime(2026, 11, 18, 17, 37, tzinfo=UTC)  # the next week


def _client(pages: dict[str, str], calls: list[str]) -> PoliteClient:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        return httpx.Response(200, text=pages[str(request.url)], headers={"content-type": "text/html"})

    return PoliteClient(min_interval=0, retries=1, transport=httpx.MockTransport(handler))


def _pages(ci: str = CI_HTML, ia: str = IA_HTML) -> dict[str, str]:
    return {importers.IMPORTERS["cafe_imports"].url: ci, importers.IMPORTERS["interamerican"].url: ia}


def _local(tmp_path) -> Lake:
    return Lake(str(tmp_path / "importers"), tables=IMPORTER_TABLES)


class FakeApi:
    def __init__(self, private: bool = True, existing: tuple[str, ...] = (), exists: bool = False):
        self.private, self.existing, self.calls, self.exists = (
            private,
            set(existing),
            [],
            exists or bool(existing),
        )
        self.messages: list[str] = []
        self.store = Path(".")  # set by _remote

    def repo_exists(self, repo_id, repo_type):
        return self.exists

    def create_repo(self, repo_id, repo_type, private, exist_ok):
        self.calls.append(("create", repo_id, private, exist_ok))
        self.exists = True

    def dataset_info(self, repo_id):
        return types.SimpleNamespace(private=self.private)

    def list_repo_files(self, repo_id, repo_type):
        return sorted(self.existing)

    def get_paths_info(self, repo_id, paths, repo_type):
        import hashlib

        def blob_id(p):  # git's blob id of a file this fake holds (None, "unknown", for one it only lists)
            f = self.store / p
            data = f.read_bytes() if f.is_file() else None
            return None if data is None else hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()

        return [
            types.SimpleNamespace(path=p, lfs=None, blob_id=blob_id(p)) for p in paths if p in self.existing
        ]

    def upload_file(self, path_or_fileobj, path_in_repo, repo_id, repo_type, commit_message):
        import shutil

        self.calls.append(("card", path_in_repo) if path_in_repo == "README.md" else ("upload", path_in_repo))
        self.existing.add(path_in_repo)
        (self.store / path_in_repo).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(path_or_fileobj, self.store / path_in_repo)
        self.messages.append(commit_message)

    def hf_hub_download(self, repo_id, filename, repo_type, local_dir):
        return str(self.store / filename)

    def create_commit(self, repo_id, repo_type, operations, commit_message):
        import shutil

        self.calls.append(("commit", sorted(op.path_in_repo for op in operations)))
        for op in operations:
            self.existing.add(op.path_in_repo)
            (self.store / op.path_in_repo).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(op.path_or_fileobj, self.store / op.path_in_repo)


def _remote(tmp_path, monkeypatch, api: FakeApi, repo: str = "someone/importers") -> Lake:
    import huggingface_hub

    api.store = tmp_path / "hub"
    monkeypatch.setattr(huggingface_hub, "HfApi", lambda token=None: api)
    monkeypatch.setattr(importers, "HUB_RETRY_WAITS", ())
    for var in importers.OTHER_DATASETS:
        monkeypatch.delenv(var, raising=False)
    return Lake(f"hf://datasets/{repo}", staging=tmp_path / "staging", tables=IMPORTER_TABLES)


def _two_weeks(tmp_path) -> Lake:
    lake = _local(tmp_path)
    with _client(_pages(), []) as client:
        importers.snapshot(lake, client, now=lambda: NOW)
        importers.snapshot(lake, client, now=lambda: NEXT)
    return lake
