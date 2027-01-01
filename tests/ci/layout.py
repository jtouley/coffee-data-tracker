"""Keep new tests under their feature until Covenant ships the placement check (jtouley/covenant#132)."""

from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]


def violations(tests: Path, allowed: set[str]) -> list[str]:
    flat = {p.name for pattern in ("test_*.py", "*_test.py") for p in tests.glob(pattern) if p.is_file()}
    return [f"Move tests/{name} into its feature directory" for name in sorted(flat - allowed)] + [
        f"Remove {name} from tests/ci/flat_modules.txt" for name in sorted(allowed - flat)
    ]


if __name__ == "__main__":
    baseline = Path(__file__).with_name("flat_modules.txt")
    if errors := violations(TESTS, set(baseline.read_text().splitlines())):
        raise SystemExit("\n".join(errors))
