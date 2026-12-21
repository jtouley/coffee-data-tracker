#!/usr/bin/env python3
"""Keep .jscpd-baseline.json shrink-only, as check_sprawl.py does for .sprawl-baseline.json.

jscpd's own `--fail-on-new-clones` blocks new clones, but a removed clone's fingerprint stays in the baseline,
so the same block could be pasted back later. This runs jscpd `--update-baseline` on a copy and compares.

Usage:
  check_jscpd_baseline.py                fail while the baseline lists a clone that is gone (or fewer copies)
  check_jscpd_baseline.py --update       drop gone clones from the baseline (never adds)
  check_jscpd_baseline.py --accept-new   rewrite it from the current tree, printing each fingerprint added

JSCPD (environment) is the command to run, default "npx --yes jscpd@5.4.4"; .jscpd.json configures it.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path.cwd()
BASELINE = ROOT / ".jscpd-baseline.json"


def load(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or not isinstance(data.get("fingerprints"), dict):
        sys.exit(f"{path.name}: expected {{'fingerprints': {{...}}}}")
    return data


def counts(data: dict[str, object]) -> dict[str, int]:
    fingerprints = data["fingerprints"]
    assert isinstance(fingerprints, dict)
    return {str(k): int(v) for k, v in fingerprints.items()}


def current() -> dict[str, object]:
    """The baseline jscpd would write for the current tree."""
    command = shlex.split(os.environ.get("JSCPD", "npx --yes jscpd@5.4.4"))
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / BASELINE.name
        shutil.copy(BASELINE, copy)
        proc = subprocess.run(
            [*command, "--baseline", str(copy), "--update-baseline"],
            capture_output=True,
            text=True,
            cwd=ROOT,
            check=False,
        )
        if proc.returncode != 0:
            sys.exit(
                f"jscpd --update-baseline failed ({proc.returncode}):\n{proc.stdout[-4000:]}{proc.stderr[-2000:]}"
            )
        return load(copy)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--update", action="store_true", help="drop gone clones from the baseline (never adds)"
    )
    parser.add_argument(
        "--accept-new", action="store_true", help="rewrite the baseline, printing each addition"
    )
    args = parser.parse_args()

    old_data = load(BASELINE)
    new_data = current()
    old, new = counts(old_data), counts(new_data)
    gone = {fp: n - new.get(fp, 0) for fp, n in old.items() if new.get(fp, 0) < n}
    added = {fp: n - old.get(fp, 0) for fp, n in new.items() if old.get(fp, 0) < n}

    if args.accept_new:
        out = new
        for fp, n in sorted(added.items()):
            print(f"jscpd: + {fp} (x{n})   <-- NEW DEBT ACCEPTED")
    elif args.update:
        out = {fp: min(n, new.get(fp, 0)) for fp, n in old.items() if new.get(fp, 0)}
    else:
        for fp, n in sorted(gone.items()):
            print(f"  - {fp} (x{n})")
        if gone:
            print(f"\njscpd: {len(gone)} fixed clone(s) still in {BASELINE.name}; run `make sprawl-update`")
            return 1
        print(f"jscpd baseline: ok ({sum(old.values())} baselined)")
        return 0
    for fp, n in sorted(gone.items()):
        print(f"jscpd: - {fp} (x{n})")
    BASELINE.write_text(json.dumps({**old_data, "fingerprints": dict(sorted(out.items()))}, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
