"""Choose work for a PR merge commit. Empty or missing outputs always mean the full suite."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

APP_PARTS = {"app": ["rest"], "admin": ["dbt-3", "rest"]}


def scope(files: list[str]) -> str:
    if files and all(re.fullmatch(r"dbt/(?:models|tests)/(?:\w+/)*\w+\.sql", path) for path in files):
        return "sql"
    if files and all(re.fullmatch(r"(app|admin)/[a-z][a-z_]*\.py", path) for path in files):
        return "admin" if any(path.startswith("admin/") for path in files) else "app"
    return "full"


def modified(base: str) -> list[str]:
    # Compare the checked-out merge result with its exact base. Never treat a rename as a modification.
    data = subprocess.check_output(["git", "diff", "--no-renames", "--name-status", "-z", base, "HEAD"])
    fields = data.decode().split("\0")[:-1]
    if any(status != "M" for status in fields[::2]):
        return []
    return fields[1::2]


def dbt(root: Path, target: Path, *args: str) -> str:
    env = os.environ | {
        "COVENANT_PROJECT": str(root),
        "COVENANT_STAGED": str(target / "lake"),
        "COVENANT_WAREHOUSE": str(target / "coffee.duckdb"),
        "COVENANT_BUILD_ID": "",
        "COVENANT_SERVED": "",
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    }
    return subprocess.check_output(
        [
            "dbt",
            "--quiet",
            *args,
            "--project-dir",
            "dbt",
            "--profiles-dir",
            "dbt",
            "--target-path",
            str(target),
            "--log-path",
            str(target / "logs"),
            "--vars",
            json.dumps({"config_dir": str(root / "tests/fixtures")}),
        ],
        cwd=root,
        env=env,
        text=True,
        timeout=90,
    )


def unaffected(files: list[str], manifest: dict, selected: set[str]) -> list[str]:
    nodes = manifest["nodes"]
    changed = {
        "dbt/" + nodes[uid]["original_file_path"] for uid in selected if uid.startswith(("model.", "test."))
    }
    if not files or not set(files) <= changed:
        return []
    # Only a known model outside dbt's downstream closure can be omitted. Unknown selectors always run.
    affected = {nodes[uid]["name"] for uid in selected if uid.startswith("model.")}
    models = {node["name"] for node in nodes.values() if node["resource_type"] == "model"}
    return sorted(models - affected)


def compare(base: str, files: list[str]) -> list[str]:
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        before, after = root / "before", root / "after"
        checkout = root / "base"
        subprocess.run(["git", "worktree", "add", "--detach", str(checkout), base], check=True)
        try:
            dbt(checkout, before, "parse")
            result = dbt(
                Path.cwd(),
                after,
                "ls",
                "--state",
                str(before),
                "--select",
                "state:modified+",
                "--output-keys",
                "unique_id",
                "--output",
                "json",
            )
            selected = {json.loads(line)["unique_id"] for line in result.splitlines()}
            return unaffected(files, json.loads((after / "manifest.json").read_text()), selected)
        finally:
            subprocess.run(["git", "worktree", "remove", str(checkout)], check=True)


def main() -> None:
    base = os.environ["BASE_SHA"]
    files = modified(base)
    kind = scope(files)
    if sys.argv[1] == "scope":
        print(f"CI scope: {kind}")
        output = f"scope={kind}"
        if kind in APP_PARTS:
            output += "\nparts=" + json.dumps(APP_PARTS[kind])
    elif kind == "sql":
        names = compare(base, files)
        print(f"dbt identified {len(names)} unaffected models")
        output = "unaffected=" + json.dumps(names)
    else:
        return
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
        print(output, file=stream)


if __name__ == "__main__":
    main()
