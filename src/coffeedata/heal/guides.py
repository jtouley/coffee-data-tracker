"""Guides: what each investigated incident taught, the healer's memory. One markdown file per incident in the
state directory, searched by the normalized error before a fix and written after every attempt (shipped or not:
a rejected fix is worth knowing about too)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from rapidfuzz import fuzz

from .store import Incident

MIN_SCORE = 60


def _normalized_of(text: str) -> str:
    for line in text.splitlines():
        if line.startswith("normalized: "):
            return line.removeprefix("normalized: ")
    return ""


def search(guides: Path, normalized: str, k: int = 3) -> list[str]:
    """The k guides whose errors look most like this one (rapidfuzz token_set_ratio >= MIN_SCORE)."""
    scored = []
    for path in guides.glob("*.md"):
        text = path.read_text()
        score = fuzz.token_set_ratio(normalized, _normalized_of(text))
        if score >= MIN_SCORE:
            scored.append((score, text))
    return [t for _, t in sorted(scored, key=lambda x: -x[0])[:k]]


def write(guides: Path, incident: Incident, report: dict[str, Any]) -> Path:
    steps = report.get("steps", {})
    findings = steps.get("gate", {}).get("findings", [])
    review = steps.get("review", {}).get("reasons", [])
    lines = [
        f"# {incident.id}: {report.get('status')}",
        "",
        f"normalized: {incident.normalized}",
        f"source: {incident.source}",
        f"repro: `{incident.repro}`",
        f"files changed: {', '.join(report.get('files', [])) or 'none'}",
        "",
        "## What happened",
        *[f"- {name}: {step.get('result', '')}" for name, step in steps.items()],
    ]
    if findings:
        lines += ["", "## Gate findings", *[f"- {f}" for f in findings]]
    if review:
        lines += ["", "## Reviewer", *[f"- {r}" for r in review]]
    if diffstat := report.get("diffstat"):
        lines += ["", "## Change", "```", diffstat, "```"]
    path = guides / f"{incident.id}.md"
    path.write_text("\n".join(lines) + "\n")
    return path
