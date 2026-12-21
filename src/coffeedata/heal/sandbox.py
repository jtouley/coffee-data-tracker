"""The isolated environment an investigation runs in: a git worktree of the base commit and a private copy of a
local lake, with secrets scrubbed from the environment.

- Production code is untouched: the agent edits a worktree on its own branch.
- Production data is untouched: a local lake is copied in (the analogue of a zero-copy clone); a remote lake
  (hf://, s3://) is never read here, so pass --lake-copy with a read-only local copy made by hand (CLAUDE.md,
  step 1).
- No credential reaches a command run in the sandbox (Hub, GitHub, cloud tokens), so it can't write the lake or
  publish, and HF_HUB_OFFLINE is set. The fixer keeps its own Anthropic credentials only.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

SECRET_NAME = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE|CREDENTIAL|_KEY$|_KEY_|^KEY$|COOKIE|SESSION", re.I
)
AGENT_KEEP = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
TAIL_CHARS = 6000


class SandboxError(RuntimeError):
    pass


@dataclass
class Outcome:
    exit_code: int
    output: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def tail(self, chars: int = TAIL_CHARS) -> str:
        return self.output[-chars:]


@dataclass
class Sandbox:
    repo: Path
    root: Path
    worktree: Path
    lake: Path | None
    base_sha: str
    branch: str | None
    venv: Path

    def env(self, agent: bool = False) -> dict[str, str]:
        return scrubbed_env(self.lake, self.venv, agent)

    def run(self, command: str, timeout: int = 1800) -> Outcome:
        return run(shlex.split(command), self.worktree, self.env(), timeout)

    def remove(self) -> None:
        git(self.repo, "worktree", "remove", "--force", str(self.worktree), check=False)
        shutil.rmtree(self.root, ignore_errors=True)
        git(self.repo, "worktree", "prune", check=False)


def git(repo: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise SandboxError(f"git {' '.join(args)}: {p.stderr.strip()[-500:]}")
    return p.stdout.strip()


def run(argv: list[str], cwd: Path, env: dict[str, str], timeout: int, stdin: str | None = None) -> Outcome:
    try:
        p = subprocess.run(
            argv, cwd=cwd, env=env, input=stdin, capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError as e:
        return Outcome(127, f"command not found: {e.filename}")
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        return Outcome(124, out + f"\n[timed out after {timeout}s]")
    return Outcome(p.returncode, (p.stdout or "") + (p.stderr or ""))


def scrubbed_env(lake: Path | None, venv: Path, agent: bool) -> dict[str, str]:
    keep = AGENT_KEEP if agent else ()
    env = {k: v for k, v in os.environ.items() if k in keep or not SECRET_NAME.search(k)}
    env.pop("VIRTUAL_ENV", None)
    env |= {
        "HF_HUB_OFFLINE": "1",
        "COFFEEDATA_HEAL_SANDBOX": "1",
        "COFFEEDATA_ALLOW_RULES_ONLY": "1",
        "UV_PROJECT_ENVIRONMENT": str(venv),
        # nothing a run leaves behind may land in the fix's diff
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPYCACHEPREFIX": str(venv.parent / "pycache"),
        "PYTEST_ADDOPTS": (os.environ.get("PYTEST_ADDOPTS", "") + " -p no:cacheprovider").strip(),
    }
    if lake is not None:
        env["COFFEEDATA_LAKE"] = str(lake)
    else:
        env.pop("COFFEEDATA_LAKE", None)
    return env


def _dir_mb(path: Path) -> float:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) / 1e6


def clone_lake(dest: Path, lake_src: str | None, lake_copy: Path | None, max_mb: float) -> Path | None:
    """The sandbox's own lake: a copy of --lake-copy, else of a local COFFEEDATA_LAKE, else none."""
    src = lake_copy
    if src is None and lake_src:
        if "://" in lake_src:
            raise SandboxError(
                f"the lake is remote ({lake_src.split('://')[0]}://): the healer never reads it. Make a read-only "
                "local copy (CLAUDE.md, step 1) and pass --lake-copy DIR"
            )
        src = Path(lake_src)
    if src is None or not src.exists():
        return None
    if (mb := _dir_mb(src)) > max_mb:
        raise SandboxError(f"the lake copy would be {mb:.0f} MB, over sandbox.max_lake_mb ({max_mb:.0f})")
    shutil.copytree(src, dest, symlinks=False)
    return dest


def create(
    repo: Path,
    sandboxes: Path,
    name: str,
    base: str,
    branch: str | None,
    lake_src: str | None = None,
    lake_copy: Path | None = None,
    max_lake_mb: float = 2048,
) -> Sandbox:
    """A new sandbox under sandboxes/<name>: a worktree at base (on a new branch, or detached) and a lake copy."""
    root = sandboxes / name
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    base_sha = git(repo, "rev-parse", "--verify", f"{base}^{{commit}}")
    wt = root / "worktree"
    if branch:
        git(repo, "worktree", "add", "-q", "-b", branch, str(wt), base_sha)
    else:
        git(repo, "worktree", "add", "-q", "--detach", str(wt), base_sha)
    try:
        lake = clone_lake(root / "lake", lake_src, lake_copy, max_lake_mb)
    except SandboxError:
        git(repo, "worktree", "remove", "--force", str(wt), check=False)
        raise
    return Sandbox(repo, root, wt, lake, base_sha, branch, sandboxes.parent / "venv")
