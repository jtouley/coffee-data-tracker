"""Rule settings: code defines the rule types, the admin's settings configure them (docs/design/admin-registry.md
§2.3-2.4).

A rule raises **flags** about a product in the build (dbt `flag_<id>`, together in `dec_flags`). Each
flag has a **polarity**: `supports` a removal, `doubts` one, or argues to `restore` a product. Polarity is never
implied: a doubt is never counted as a vote to remove (the review's M1).

- **Readiness** (`readiness.removal`): a removal is ready only with `supports` flags from `supports_min` distinct
  families, no open `doubts` or coverage problem (dbt), and a live check of the store (the admin).

Flags change nothing public by themselves: a removal is the owner's decision, published by a draft. (A guard that
kept doubted classifier removals public was evaluated and cut: eval/guard/RESULTS.md.)

Adding a rule type touches four places: its `RuleType` entry here; its model `flag_<id>`, a table in
`contracts/models/decisions.odcs.yaml`, which returns one row per flag (coffee_id, roaster_id, direction ('' for a
rule with one), evidence (JSON text, shown on the Case page) and evidence_key (the evidence without the product's
identity, so equal evidence groups)); its part of `dec_flags`' source, with its settings in `covenant.yaml`; and its
default in `dbt_project.yml`'s `rules` var (tests/test_flags.py checks it matches DEFAULTS). The settings schema,
the defaults, the Queue and the Case come from the entry.

Settings travel in the admin's snapshot (coffeedata.decisions), so a build reads them without the database; a build
without a snapshot uses DEFAULTS.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = 1
POLARITIES = ("supports", "doubts", "restore")
FAMILIES = ("classifier", "catalog", "listing")
PROPOSALS = ("exclude", "include")
NAME = re.compile(r"[a-z0-9][a-z0-9 &-]{0,59}")  # a listed name reaches dbt's SQL: nothing to escape


class SettingsError(ValueError):
    """Settings the deployed code can't read: every problem, one per line."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Param:
    kind: type  # int or list (of str)
    default: Any
    lo: int = 1
    hi: int = 10_000
    doc: str = ""


@dataclass(frozen=True)
class RuleType:
    id: str
    family: str
    doc: str
    polarity: dict[str, str]  # direction -> default polarity; '' for a rule with one direction
    params: dict[str, Param] = field(default_factory=dict)
    proposes: str | None = None  # the decision the Queue offers for its subjects


RULE_TYPES: dict[str, RuleType] = {
    r.id: r
    for r in (
        RuleType(
            "verdict_flip", "classifier",
            "The classifier's answer differs from the served release: `removed` (it was public, now isn't coffee) "
            "or `added` (seen before the served release, not public there, now coffee).",
            {"added": "supports", "removed": "restore"},
        ),
        RuleType(
            "shared_body", "catalog",
            "The description, or a paragraph of it of at least min_chars characters, is the same on min_products "
            "or more of the roaster's products: pasted text, which a classifier can read as the product's own.",
            {"": "doubts"}, {"min_products": Param(int, 3, 2, 1000), "min_chars": Param(int, 60, 10, 2000)},
        ),
        RuleType(
            "non_coffee_type", "listing",
            "The store's own product type names a kind of product that isn't coffee (a whole word, singular or "
            "plural).",
            {"": "supports"}, {"types": Param(list, ["drink mix", "nuts", "books", "parts"], 1, 50)}, "exclude",
        ),
    )
}  # fmt: skip

# Numbers of the release gate that the owner may set: top-level keys of the settings.
LIMITS: dict[str, Param] = {
    "opt_outs_a_build": Param(
        int, 25, 0, 1000,
        "The most roaster ids whose rows one build may leave out for an opt-out without being held: a whole number "
        "from 0 to 1000, and 0 holds any build that loses more than a table's limit allows. Past it none are "
        "excused, and the held build is served by hand. Change it in the admin (Queue, Rule settings); it takes "
        "effect once a draft that carries it is published.",
    ),
}  # fmt: skip

DEFAULTS: dict = {
    "schema": SCHEMA_VERSION,
    **{k: spec.default for k, spec in LIMITS.items()},
    "rules": [
        {"id": r.id, "family": r.family,
         "polarity": r.polarity[""] if list(r.polarity) == [""] else dict(r.polarity),
         **({"params": {k: p.default for k, p in r.params.items()}} if r.params else {}),
         **({"proposes": r.proposes} if r.proposes else {})}
        for r in RULE_TYPES.values()
    ],
    "readiness": {"removal": {"supports_min": 2, "distinct_families": True, "live_check": "required",
                              "blocked_by": ["doubts", "coverage"]}},
}  # fmt: skip


# Evaluations on main, by the part of the settings a deciding change touches (decides(): a rule's id or
# "readiness"): the folder (its README, RESULTS.md and SHA256SUMS; tests/test_flags.py checks they exist) and the
# exact value of that part that was evaluated (deciding_part). The admin's Publish refuses a draft whose settings
# change how a rule decides to a value not evaluated here, so an entry lands only with its reviewed evaluation
# (CLAUDE.md steps 2-7).
EVALUATED: dict[str, dict] = {}


def deciding_part(doc: dict, name: str) -> Any:
    """The part of the settings that decides, for one name of decides(): a rule's family, polarity and proposal, or
    readiness."""
    s = check(doc, strict=False)
    if name == "readiness":
        return s["readiness"]
    r = next(r for r in s["rules"] if r["id"] == name)
    return {k: r.get(k) for k in ("family", "polarity", "proposes")}


def evaluation_needed(old: dict, new: dict) -> list[str]:
    """The parts whose deciding change from `old` to `new` has no evaluation of the new value in EVALUATED. A return
    to the defaults' value (main's behaviour, what every evaluation is measured against) never needs one, so a
    change can always be undone."""
    names = sorted({c.split(".")[0] for c in decides(old, new)})
    return [
        n for n in names
        if deciding_part(new, n) != deciding_part(DEFAULTS, n)
        and (EVALUATED.get(n) or {}).get("settings") != deciding_part(new, n)
    ]  # fmt: skip


def check(doc: object, strict: bool = True) -> dict:
    try:
        return _check(doc, strict)
    except (TypeError, AttributeError) as e:  # a shape the checks below didn't expect: a problem, never a 500
        raise SettingsError([f"the settings have the wrong shape ({type(e).__name__})"]) from e


def _check(doc: object, strict: bool) -> dict:
    """Settings the deployed code can read, normalized, or SettingsError with every problem. Normalized: each rule's
    params filled from its type's defaults, and a rule type the settings don't list (one added to the code after
    they were saved) given its defaults, so adding a rule never invalidates a saved version or a served snapshot.
    A rule the code no longer has, or a setting it no longer reads (an old `guard`), is an error in an edit (strict),
    and left out when reading a saved document."""
    p: list[str] = []
    if not isinstance(doc, dict):
        raise SettingsError(["settings must be an object"])
    if doc.get("schema") != SCHEMA_VERSION:
        p.append(f"schema must be {SCHEMA_VERSION}")
    extra = set(doc) - {"schema", "rules", "readiness", *LIMITS}
    if extra and strict:
        p.append(f"unknown keys: {', '.join(sorted(extra))}")
    out: dict = {"schema": SCHEMA_VERSION, "rules": []}
    rules = doc.get("rules")
    if not isinstance(rules, list):
        p.append("rules must be a list")
        rules = []
    seen = set()
    for i, r in enumerate(rules):
        where = f"rules[{i}]"
        if not isinstance(r, dict) or not isinstance(r.get("id"), str) or r["id"] not in RULE_TYPES:
            if strict or not isinstance(r, dict):
                p.append(f"{where}: id must be one of {', '.join(RULE_TYPES)}")
            continue
        t = RULE_TYPES[r["id"]]
        where = r["id"]
        if t.id in seen:
            p.append(f"{where}: listed twice")
        seen.add(t.id)
        unknown = set(r) - {"id", "family", "polarity", "params", "proposes"}
        if unknown and strict:  # a retired rule-level setting: an error in an edit, left out when reading
            p.append(f"{where}: unknown keys {', '.join(sorted(unknown))}")
        if r.get("family") not in FAMILIES:
            p.append(f"{where}: family must be one of {', '.join(FAMILIES)}")
        pol = r.get("polarity")
        dirs = list(t.polarity)
        if dirs == [""]:
            if pol not in POLARITIES:
                p.append(f"{where}: polarity is required: one of {', '.join(POLARITIES)}")
            pol = {"": pol}
        elif (
            not isinstance(pol, dict)
            or set(pol) != set(dirs)
            or not all(v in POLARITIES for v in pol.values())
        ):
            p.append(
                f"{where}: polarity is required for each of {', '.join(dirs)}: one of {', '.join(POLARITIES)}"
            )
            pol = {}
        params = r.get("params") or {}
        if not isinstance(params, dict) or (strict and set(params) - set(t.params)):
            p.append(f"{where}: params may only be {', '.join(t.params) or 'none'}")
            params = {}
        params = {
            k: v for k, v in params.items() if k in t.params
        }  # a retired param, read from an old document
        norm = {}
        for k, spec in t.params.items():
            v = params.get(k, spec.default)
            if spec.kind is int and not (type(v) is int and spec.lo <= v <= spec.hi):
                p.append(f"{where}: {k} must be a whole number from {spec.lo} to {spec.hi}")
            if spec.kind is list and not (
                isinstance(v, list) and spec.lo <= len(v) <= spec.hi
                and all(isinstance(x, str) and NAME.fullmatch(x.strip().lower()) for x in v)
            ):  # fmt: skip
                p.append(
                    f"{where}: {k} must be a list of {spec.lo} to {spec.hi} names (letters, digits, spaces, & and -)"
                )
            norm[k] = [x.strip().lower() for x in v] if spec.kind is list and isinstance(v, list) else v
        proposes = r.get("proposes", t.proposes)
        if proposes is not None and proposes not in PROPOSALS:
            p.append(f"{where}: proposes must be one of {', '.join(PROPOSALS)}")
        out["rules"].append({"id": t.id, "family": r.get("family"), "polarity": pol if dirs != [""] else pol.get(""),
                             **({"params": norm} if t.params else {}),
                             **({"proposes": proposes} if proposes else {})})  # fmt: skip
    out["rules"] += [
        copy.deepcopy(d) for d in DEFAULTS["rules"] if d["id"] not in seen and d["id"] in RULE_TYPES
    ]
    order = list(RULE_TYPES)
    out["rules"].sort(key=lambda r: order.index(r["id"]))
    ready = (doc.get("readiness") or {}).get("removal") if isinstance(doc.get("readiness"), dict) else None
    if not isinstance(ready, dict):
        p.append("readiness.removal is required")
        ready = {}
    if not (type(ready.get("supports_min")) is int and 1 <= ready["supports_min"] <= len(FAMILIES)):
        p.append(f"readiness.removal.supports_min must be 1 to {len(FAMILIES)}")
    if not isinstance(ready.get("distinct_families"), bool):
        p.append("readiness.removal.distinct_families must be true or false")
    if ready.get("live_check") != "required":
        p.append("readiness.removal.live_check must be 'required'")
    blocked = ready.get("blocked_by")
    if not (isinstance(blocked, list) and all(isinstance(b, str) for b in blocked)
            and set(blocked) <= {"doubts", "coverage"} and "doubts" in blocked):  # fmt: skip
        p.append("readiness.removal.blocked_by must include doubts, and may include coverage")
    out["readiness"] = {"removal": {k: ready.get(k) for k in ("supports_min", "distinct_families", "live_check",
                                                               "blocked_by")}}  # fmt: skip
    out |= _limits(doc, p)
    if p:
        raise SettingsError(p)
    return out


def _limits(doc: dict, problems: list[str]) -> dict[str, Any]:
    """Each of LIMITS as the settings give it, else its default (a version saved before it was one)."""
    held = {k: doc.get(k, spec.default) for k, spec in LIMITS.items()}
    problems += [
        f"{k} must be a whole number from {LIMITS[k].lo} to {LIMITS[k].hi}"
        for k, v in held.items()
        if not (type(v) is int and LIMITS[k].lo <= v <= LIMITS[k].hi)
    ]
    return held


def default() -> dict:
    return copy.deepcopy(DEFAULTS)


def decides(old: dict, new: dict) -> list[str]:
    """What an edit changes in *how* rules decide (CLAUDE.md: a change to how a rule decides needs the full
    evaluation whatever it counts): a rule's family, polarity or proposal, or readiness. Params change which
    products a rule finds, not how it decides; and no setting changes public output by itself."""
    a, b = check(old, strict=False), check(new, strict=False)
    out = []
    ra, rb = ({r["id"]: r for r in x["rules"]} for x in (a, b))
    for i in sorted(set(ra) | set(rb)):
        for k in ("family", "polarity", "proposes"):
            if (ra.get(i) or {}).get(k) != (rb.get(i) or {}).get(k):
                out.append(f"{i}.{k}")
    if a["readiness"] != b["readiness"]:
        out.append("readiness")
    return out


def changed(old: dict, new: dict) -> list[str]:
    """Every setting an edit changes, as dotted paths."""

    def flat(x: Any, at: str = "") -> dict[str, str]:
        if isinstance(x, dict):
            return {
                k: v
                for key, val in x.items()
                for k, v in flat(val, f"{at}.{key}" if at else str(key)).items()
            }
        return {at: json.dumps(x, sort_keys=True)}

    fa, fb = flat(_by_id(check(old, strict=False))), flat(_by_id(check(new, strict=False)))
    return sorted(k for k in set(fa) | set(fb) if fa.get(k) != fb.get(k))


def _by_id(doc: dict) -> dict:
    return doc | {"rules": {r["id"]: {k: v for k, v in r.items() if k != "id"} for r in doc["rules"]}}


def dbt_var(doc: dict | None) -> dict:
    """The settings as dbt's var `rules`: {rules: {id: {family, polarity: {direction: polarity}, params}},
    readiness, and each of LIMITS}; a rule whose flags have no direction has one polarity, for `all` of them."""
    s = check(doc if doc is not None else DEFAULTS, strict=False)
    return {
        "rules": {r["id"]: {"family": r["family"], "params": r.get("params", {}),
                            "polarity": r["polarity"] if isinstance(r["polarity"], dict) else {"all": r["polarity"]}}
                  for r in s["rules"]},
        "readiness": s["readiness"]["removal"],
        **{k: s[k] for k in LIMITS},
    }  # fmt: skip


def schema() -> dict:
    """The settings' JSON Schema, generated from RULE_TYPES (shown read-only in the admin; check() enforces it)."""
    pol = {"enum": list(POLARITIES)}
    rules = []
    for t in RULE_TYPES.values():
        dirs = list(t.polarity)
        params = {k: ({"type": "integer", "minimum": s.lo, "maximum": s.hi} if s.kind is int else
                      {"type": "array", "items": {"type": "string"}, "minItems": s.lo, "maxItems": s.hi})
                  for k, s in t.params.items()}  # fmt: skip
        rules.append({"type": "object", "description": t.doc, "required": ["id", "family", "polarity"],
                      "properties": {"id": {"const": t.id}, "family": {"enum": list(FAMILIES)},
                                     "polarity": pol if dirs == [""] else
                                     {"type": "object", "required": dirs, "properties": dict.fromkeys(dirs, pol)},
                                     "params": {"type": "object", "properties": params,
                                                "additionalProperties": False},
                                     "proposes": {"enum": list(PROPOSALS)}}})  # fmt: skip
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["schema", "rules", "readiness"],
        "properties": {
            "schema": {"const": SCHEMA_VERSION},
            "rules": {"type": "array", "items": {"oneOf": rules}},
            "readiness": {"type": "object"},
            **{
                k: {
                    "type": "integer",
                    "minimum": s.lo,
                    "maximum": s.hi,
                    "default": s.default,
                    "description": s.doc,
                }
                for k, s in LIMITS.items()
            },
        },
    }
