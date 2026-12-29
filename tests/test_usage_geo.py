"""Putting the pinned geo files in the usage dataset (geo.publish, `coffeedata geo-publish`, usage-geo.yml): add only,
two files, by the workflow on main. Offline: a fake Hub stands for the dataset."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from huggingface_hub.hf_api import RepoFile

from coffeedata import cli, geo

ROOT = Path(__file__).resolve().parents[1]
FILES = ("geo/dbip-city-lite-2026-12.parquet", "geo/geonames-2026-12-28.parquet")


@pytest.fixture
def out(tmp_path) -> Path:
    (tmp_path / "geo").mkdir()
    for name in FILES:
        (tmp_path / name).write_bytes(name.encode())
    return tmp_path


@pytest.fixture
def hub(monkeypatch):
    """The dataset's files as {path: sha256}; commits are recorded and applied."""
    held: dict[str, str] = {}
    commits: list[dict] = []

    class Api:
        def __init__(self, token=None):
            assert token == "hf_x"

        def get_paths_info(self, repo, paths, repo_type):
            assert repo_type == "dataset"
            return [
                RepoFile(path=p, size=1, oid="x", lfs={"size": 1, "oid": held[p], "pointerSize": 1})
                for p in paths
                if p in held
            ]

        def create_commit(self, repo_id, repo_type, commit_message, operations):
            commits.append({"repo": repo_id, "files": [o.path_in_repo for o in operations]})
            held.update({o.path_in_repo: geo.sha256(Path(o.path_or_fileobj)) for o in operations})

    monkeypatch.setenv("HF_TOKEN", "hf_x")
    monkeypatch.setattr("huggingface_hub.HfApi", Api)
    return SimpleNamespace(held=held, commits=commits)


def test_the_two_files_go_up_in_one_commit_and_a_second_run_sends_nothing(out, hub, monkeypatch, capsys):
    monkeypatch.setenv("COFFEEDATA_USAGE", "hf://datasets/someone/usage")
    cli.main(["geo-publish", "--out", str(out)])
    assert hub.commits == [{"repo": "someone/usage", "files": list(FILES)}]
    assert set(geo.publish("someone/usage", out).values()) == {"already there"} and len(hub.commits) == 1


def test_a_file_the_dataset_holds_with_other_contents_is_never_replaced(out, hub):
    hub.held[FILES[1]] = "0" * 64
    with pytest.raises(ValueError, match="never replaced"):
        geo.publish("someone/usage", out)
    assert hub.commits == []  # the other file isn't sent either


def test_only_a_prepared_pair_is_sent_and_only_to_a_hub_dataset(out, hub, monkeypatch):
    monkeypatch.setenv("COFFEEDATA_USAGE", str(out))
    with pytest.raises(SystemExit, match="hf://datasets/"):
        cli.main(["geo-publish", "--out", str(out)])
    (out / FILES[0]).unlink()
    with pytest.raises(ValueError, match="found 1"):
        geo.publish("someone/usage", out)
    assert hub.commits == []


def test_the_workflow_runs_by_hand_on_main_with_the_token_on_the_upload_alone():
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "usage-geo.yml").read_text())
    assert list(wf[True]) == ["workflow_dispatch"] and wf["permissions"] == {"contents": "read"}
    (job,) = wf["jobs"].values()
    assert job["if"] == "github.ref == 'refs/heads/main'" and "permissions" not in job
    held = [s for s in job["steps"] if "secrets." in str(s)]
    assert [s["run"] for s in held] == ['uv run coffeedata geo-publish --out "$RUNNER_TEMP/geo"']
    names = [s.get("name") for s in job["steps"]]
    assert names.index("Add them to the usage dataset") < names.index("The lock to pin, in a PR")
