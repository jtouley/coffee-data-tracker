"""Claude's verdict on whether each product version is a coffee, stored in the lake.

The rules (classify.py) measure about 94% on products labeled by hand; the long tail of things roasters sell next to
their beans (seeds, salt, rubs, canisters, oils, drinks) is more than rules can list. So every product version the
rules don't exclude outright is shown to Claude with the same written definition the labels were made against
(coffee_definition.md), and the answer is stored like any fetched fact. int_products uses it when present, the rules
otherwise, so a build stays a pure function of the lake.

Model: claude-haiku-5-5, chosen as the cheapest model at or above 98% on the validation set (eval/validation/).
Required: `coffeedata classify` and `coffeedata build` expect COFFEEDATA_VERDICT_MODEL and Anthropic credentials, and
fail without them (classify exits non-zero; the build's verdicts_cover_catalog test fails), because a release built
by the rules alone measures about 10.7% non-coffee among the coffees it keeps, against 2.7% with verdicts. Local and
dev runs opt out explicitly: COFFEEDATA_ALLOW_RULES_ONLY=1, or `--allow-rules-only`. Work is derived, not tracked: a
product version is pending when it has no verdict for this model and definition and isn't in an open batch.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import UTC, date, datetime
from importlib import resources
from typing import cast

from . import classify, extract, products
from .classify import excluded
from .lake import Lake, new_batch_id
from .models import CatalogItem, Variant

log = logging.getLogger(__name__)

DEFINITION = resources.files("coffeedata").joinpath("coffee_definition.md").read_text()
# Verdicts are kept per definition: changing the definition makes every product pending again.
DEFINITION_VERSION = hashlib.sha256(DEFINITION.encode()).hexdigest()[:12]
LABELS = ("coffee", "not_coffee", "unsure")
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["label"],
    "properties": {"label": {"type": "string", "enum": list(LABELS)}},
}
SYSTEM = (
    "You decide whether a product from a US coffee roaster's online store belongs in a catalog of coffees. "
    "Apply this definition exactly and answer with one label.\n\n" + DEFINITION
)

# The same key int_snapshots computes, so verdicts join to snapshots in dbt.
INPUT_HASH = (
    "md5(to_json(struct_pack(s.title, s.product_type, s.tags, s.body_hash, "
    "grams := list_transform(s.variants, lambda v: v.grams))))"
)
PENDING_SQL = """
with v as (
    select distinct on (input_hash) {input_hash} as input_hash, s.title, s.product_type, s.tags, s.body_hash,
           list_transform(s.variants, lambda v: v.grams) as grams, s.roaster_id,
           min(s.run_date) over (partition by {input_hash}) as first_seen
    from {snapshots} s
    order by input_hash, s.roaster_id  -- a version two stores list: always the same roaster
),
done as (select distinct input_hash from {verdicts} where model = $model and definition = $definition),
b as (select * from {verdict_batches} where model = $model and definition = $definition),
in_flight as (
    select distinct custom_id as input_hash from b where state = 'submitted'
      and batch_id not in (select batch_id from b where state = 'collected')
)
select v.*, bo.body_text
from v
left join (select body_hash, any_value(body_text) as body_text from {bodies} group by 1) bo using (body_hash)
anti join done using (input_hash)
anti join in_flight using (input_hash)
order by input_hash
"""


def model() -> str | None:
    return os.environ.get("COFFEEDATA_VERDICT_MODEL") or None


RULES_ONLY_ENV = "COFFEEDATA_ALLOW_RULES_ONLY"


def refuse_on_remote(override: str, lake_url: str | None = None) -> str:
    """The override, if the lake is local. A remote lake (any `://` URL: hf://, s3://, gs://) is one that is
    published and served, so rules only is refused there whatever asks for it: a SystemExit naming the override.
    Deliberately stricter than Lake.remote (hf:// only): any scheme, file:// included, fails safe. `lake_url` is
    the Lake in use's URL where the caller has one, else COFFEEDATA_LAKE, as Lake() reads it."""
    url = os.environ.get("COFFEEDATA_LAKE", "") if lake_url is None else lake_url
    if "://" in url:
        raise SystemExit(
            f"rules only ({override}) is refused on a remote lake ({url}): every release built or served there "
            "needs Claude's verdicts. The override is for a local lake and tests only (docs/ingestion/RUNBOOK.md, "
            "verdicts)."
        )
    return override


def rules_only_allowed(lake_url: str | None = None) -> bool:
    """The explicit opt-out for local and dev runs (COFFEEDATA_ALLOW_RULES_ONLY=1): classify skips without a model
    or credentials, and the build's verdict gate is off. Never set in production: on a remote lake it is refused
    (refuse_on_remote)."""
    if os.environ.get(RULES_ONLY_ENV, "").strip().lower() not in ("1", "true", "yes"):
        return False
    refuse_on_remote(f"{RULES_ONLY_ENV}=1", lake_url)
    return True


def rules_only_override(flag: bool = False, lake_url: str | None = None) -> str | None:
    """The named opt-out that lets a build without Claude's verdicts pass and be served, or None in production:
    which switch allowed it (`--allow-rules-only`, or COFFEEDATA_ALLOW_RULES_ONLY=1). The build record and the
    serving log carry it, so a rules-only release always says why it was allowed. Refused on a remote lake."""
    if flag:
        return refuse_on_remote("--allow-rules-only", lake_url)
    if rules_only_allowed(lake_url):
        return f"{RULES_ONLY_ENV}=1"
    return None


# The build record's verdict guard: the gate's test, as dbt names it in run_results.
GATE_TEST = "test.coffeedata.verdicts_cover_catalog"


def gate_problem(model_id: str | None, require_verdicts: object, gate_status: str | None) -> str | None:
    """Why a build can't be served for want of verdicts, or None when its verdicts were checked: a verdict model was
    set, the verdict gate was on (require_verdicts) and verdicts_cover_catalog ran and passed. The 2026-11-09 build
    ran an image without the model and without the gate, passed every test it had, and was served for a week."""
    if not model_id:
        return "no verdict model (COFFEEDATA_VERDICT_MODEL was empty)"
    if require_verdicts is not True:
        return "the verdict gate was off (require_verdicts was not set)"
    if gate_status != "pass":
        return f"verdicts_cover_catalog {'did not run' if gate_status is None else gate_status}"
    return None


IMAGE_ENV = "COFFEEDATA_INGEST_IMAGE"


def image() -> str | None:
    """The ingest image the job is configured with (`<repo>/ingest@sha256:<digest>`): Terraform's ingest_image,
    passed to every Cloud Run job as COFFEEDATA_INGEST_IMAGE (src/terraform/ingestion.tf). It is what Terraform set,
    not proof of what ran: a job whose image was changed outside Terraform still reports the configured one, and an
    image older than this field reports nothing. What code ran is builds.git_sha, stamped into the image at build
    time (#124). None outside the jobs."""
    return os.environ.get(IMAGE_ENV) or None


def in_flight(lake: Lake) -> int:
    """Product versions sent to Claude for this model and definition whose batch isn't collected yet: a build now
    classifies them by the rules (verdicts_cover_catalog still judges the share), and records how many."""
    model_id = model()
    if not model_id:
        return 0
    vb = lake.scan("verdict_batches")
    row = (
        lake.connect()
        .execute(
            f"""with b as (select * from {vb} where model = $model and definition = $definition)
            select count(distinct custom_id) from b where state = 'submitted'
              and batch_id not in (select batch_id from b where state = 'collected')""",
            {"model": model_id, "definition": DEFINITION_VERSION},
        )
        .fetchone()
    )
    return int(row[0]) if row else 0


def missing() -> list[str]:
    """What classify needs and doesn't have: the verdict model, Anthropic credentials, or both."""
    out = [] if model() else ["COFFEEDATA_VERDICT_MODEL"]
    if not extract.llm_enabled():
        out.append(
            "Anthropic credentials (COFFEEDATA_ANTHROPIC_API_KEY, ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN)"
        )
    return out


def require(allow_rules_only: bool = False) -> bool:
    """Whether verdicts can run. Without a model or credentials: False when rules only is allowed (the flag or
    COFFEEDATA_ALLOW_RULES_ONLY), else a SystemExit that names what is missing."""
    if allow_rules_only:  # refused on a remote lake before anything else, whether or not verdicts could run
        refuse_on_remote("--allow-rules-only")
    gaps = missing()
    if not gaps:
        return True
    if allow_rules_only or rules_only_allowed():
        return False
    raise SystemExit(
        f"Claude's verdicts are expected but can't run: no {' and no '.join(gaps)}. Without them the release is "
        "classified by the rules alone (docs/ingestion/RUNBOOK.md, verdicts). For a local or dev build, opt out "
        f"with --allow-rules-only or {RULES_ONLY_ENV}=1."
    )


def item(r: dict) -> CatalogItem:
    """A version as Claude is shown it: its tags as the store sent them. The rules read `as_read`."""
    return CatalogItem(
        roaster_id="",
        product_id="",
        handle="",
        url="",
        title=r["title"] or "",
        platform="",
        product_type=r["product_type"] or "",
        tags=r["tags"] or [],
        variants=[Variant(variant_id=str(i), grams=g) for i, g in enumerate(r["grams"] or [])],
        body_text=r.get("body_text") or "",
    )


def as_read(r: dict) -> CatalogItem:
    """A version as the rules read it, here as in the build: its tags decoded (products.item)."""
    return products.item(
        r["title"], r["product_type"], r["tags"], r["grams"], r.get("body_hash"), r.get("body_text")
    )


def listing(it: CatalogItem) -> str:
    sizes = sorted({v.grams for v in it.variants if v.grams})
    return (
        f"Title: {it.title}\nProduct type: {it.product_type}\nTags: {', '.join(it.tags)}\n"
        f"Bag sizes (g): {', '.join(map(str, sizes)) or 'not stated'}\n\nDescription:\n{it.body_text[:1500]}"
    )


def request(it: CatalogItem, model_id: str, ttl: str = "5m") -> dict:
    """The definition is a fixed system prefix with a cache breakpoint, so every request after the first reads it
    from the prompt cache; only the listing is new input. Batches use a 1-hour TTL because a batch can take longer
    than five minutes to work through; one 2x write is shared by the whole batch."""
    return {
        "model": model_id,
        "max_tokens": 1024,
        "system": [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral", "ttl": ttl}}],
        "output_config": {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
        "messages": [{"role": "user", "content": listing(it)}],
    }


USAGE_FIELDS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")


def _add_usage(total: dict[str, int], msg: object) -> None:
    """Sum token usage, so a run's log shows whether the definition was read from the cache."""
    u = getattr(msg, "usage", None)
    for f in USAGE_FIELDS:
        total[f] = total.get(f, 0) + (getattr(u, f, 0) or 0)


def parse(msg: object) -> str | None:
    if getattr(msg, "stop_reason", None) in ("refusal", "max_tokens"):
        return None
    text = next((b.text for b in msg.content if b.type == "text"), "")  # type: ignore[attr-defined]
    try:
        label = json.loads(text).get("label")
    except (ValueError, AttributeError):
        return None
    return label if label in LABELS else None


def _pending_rows(lake: Lake, model_id: str):
    """Every product version with no verdict for this model and definition and none in an open batch."""
    sql = PENDING_SQL.format(
        input_hash=INPUT_HASH,
        **{t: lake.scan(t) for t in ("snapshots", "bodies", "verdicts", "verdict_batches")},
    )
    cur = lake.connect().execute(sql, {"model": model_id, "definition": DEFINITION_VERSION})
    cols = [d[0] for d in cur.description]
    for row in cur.fetchall():
        yield dict(zip(cols, row, strict=True))


def pending(lake: Lake, model_id: str, limit: int, filters: tuple | None = None) -> list[dict]:
    """Product versions with no verdict for this model and definition, none in an open batch, that the rules and the
    owner's keyword filters don't exclude. `filters`: the published snapshot's (decisions.served_prefilter) unless
    given; a draft's filters reach Claude only once published."""
    from . import decisions

    if filters is None:
        filters = decisions.served_prefilter(lake)
    out = []
    for r in _pending_rows(lake, model_id):
        if not excluded(as_read(r), filters):
            out.append(r)
            if len(out) >= limit:
                break
    return out


# --- keyword filters: the weekly check, and a draft's review ---------------------------------------------------------

# Each weekly classify run sends this many of the versions the published keyword filters excluded to Claude anyway,
# so the Filters page can show how often a filter excludes something Claude calls coffee (eval/prefilter/README.md).
# Claude's answer is stored as any verdict, and never changes the exclusion (the filter decides first).
SHADOW_SAMPLE = 20
SHADOW_SALT = "prefilter-shadow-v1"


def _salted(*parts: str) -> str:
    return hashlib.sha256("|".join((SHADOW_SALT, *parts)).encode()).hexdigest()


def split_pending(lake: Lake, model_id: str, filters, limit: int) -> tuple[list[dict], list[dict]]:
    """One pass over the pending versions (no verdict, none in flight): those the rules and `filters` don't exclude
    (up to `limit`: what classify sends), and those a filter of `filters` excludes and no rule of the code does,
    each with `prefilter`, the filter's name (the weekly sample's population)."""
    todo: list[dict] = []
    excluded_by_filter: list[dict] = []
    for r in _pending_rows(lake, model_id):
        it = as_read(r)
        if classify.exclusion(it) is not None:
            continue
        if hit := classify.keyword_match(it, filters):
            excluded_by_filter.append(r | {"prefilter": hit.name})
        elif len(todo) < limit:
            todo.append(r)
    return todo, excluded_by_filter


def this_week(rows: list[dict], week: str) -> list[dict]:
    """The rows first seen in the run's week (a version new this week; an older one already had its chance)."""
    start = date.fromisoformat(week)
    return [r for r in rows if r.get("first_seen") is not None and r["first_seen"] >= start]


def strata(rows: list[dict]) -> dict[tuple[str, str], int]:
    """Each (filter, roaster)'s count of excluded versions: the sizes the weekly check weights its estimate by."""
    out: dict[tuple[str, str], int] = {}
    for r in rows:
        k = (r["prefilter"], r.get("roaster_id") or "")
        out[k] = out.get(k, 0) + 1
    return out


def review_rows(lake: Lake, model_id: str, build_id: str) -> list[dict]:
    """Exactly what a draft's Classify these sends: the versions its census (the draft build's eval_prefilter) lists
    as taken out by a new filter with no verdict at all, that are still pending (none in flight since). The admin's
    confirm counts the same census rows, so what it says is what is sent."""
    import duckdb

    from . import quality

    f = quality.ops_files(lake, build_id).get("eval_prefilter")
    if not f:
        return []
    src = f"read_parquet('{f.replace(chr(39), chr(39) * 2)}', hive_partitioning = false)"
    with duckdb.connect() as con:
        want = {h for (h,) in con.execute(
            f"select distinct input_hash from {src} where direction = 'excluded' and claude = 'no_verdict' "
            "and verdict_label is null").fetchall()}  # fmt: skip
    return [r for r in _pending_rows(lake, model_id) if r["input_hash"] in want]


def shadow_sample(rows: list[dict], week: str, n: int = SHADOW_SAMPLE) -> list[dict]:
    """A deterministic random sample of `rows`, spread across roasters: each roaster's versions in the order of a
    salted hash of the version (input_hash), the roasters in the order of a salted hash of the roaster, then one
    version per roaster in turn until `n`. The week is in the salt, so each week draws afresh."""
    by_roaster: dict[str, list[dict]] = {}
    for r in rows:
        by_roaster.setdefault(r.get("roaster_id") or "", []).append(r)
    queues = [sorted(v, key=lambda r: _salted(week, r["input_hash"]))
              for _k, v in sorted(by_roaster.items(), key=lambda kv: _salted(week, kv[0]))]  # fmt: skip
    out: list[dict] = []
    while len(out) < n and any(queues):
        for q in queues:
            if q and len(out) < n:
                out.append(q.pop(0))
    return out


# The Batches API takes at most 100,000 requests or 256 MB per batch; each request repeats the definition and up
# to 1,500 characters of description (about 5 KB), so 10,000 keeps a batch near 50 MB.
BATCH_SIZE = 10_000


def submit(
    lake: Lake, limit: int = 100_000, only: list[dict] | None = None, run_date: str | None = None
) -> dict:
    """Send pending product versions to Claude in Message Batches (half price; results within a day). With `only`,
    exactly those versions (a draft's review: cli `classify --prefilter-build`, review_rows); otherwise every pending
    version, plus a sample of the versions first seen this week that the published keyword filters excluded
    (SHADOW_SAMPLE), recorded in prefilter_samples with each (filter, roaster)'s count, which the estimate weights
    by. The sample only reports: a failure drawing or recording it is logged and returned, never raised."""
    import anthropic
    from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
    from anthropic.types.messages.batch_create_params import Request

    from . import connectors, decisions

    model_id = model()
    if not model_id:
        return {"skipped": "COFFEEDATA_VERDICT_MODEL is not set"}
    shadow: list[dict] = []
    sizes: dict[tuple[str, str], int] = {}
    errors: dict = {}
    if only is not None:
        todo = only[:limit]
    else:
        served = decisions.served_prefilter(lake)
        if not served:
            todo = pending(lake, model_id, limit, ())
        else:
            todo, excluded_by_filter = split_pending(lake, model_id, served, limit)
            # The weekly check only reports, so it fails open: a problem drawing it never stops classify.
            try:
                week = connectors.week_of(run_date or date.today().isoformat())
                population = this_week(excluded_by_filter, week)
                sizes = strata(population)
                shadow = shadow_sample(population, week)
                todo = todo + shadow
            except Exception as e:  # noqa: BLE001 - report only
                log.warning("the keyword filters' weekly sample wasn't drawn: %s", e)
                errors["prefilter_sample_error"] = f"{type(e).__name__}: {e}"[:300]
    if not todo:
        return {"pending": 0}
    client = extract.client()
    out: dict = {"pending": len(todo), "submitted": 0, "batch_ids": []} | errors
    for start in range(0, len(todo), BATCH_SIZE):
        chunk = todo[start : start + BATCH_SIZE]
        reqs = [
            Request(
                custom_id=r["input_hash"],
                params=cast(MessageCreateParamsNonStreaming, request(item(r), model_id, ttl="1h")),
            )
            for r in chunk
        ]
        try:
            batch = client.messages.batches.create(requests=reqs)
        except anthropic.APIError as e:
            log.warning("verdict batch submit failed: %s", e)
            out["error"] = str(e)
            break
        now = datetime.now(UTC).replace(microsecond=0)
        lake.write(
            "verdict_batches",
            f"verdict_batches/state=submitted/{batch.id}.parquet",
            [
                {"batch_id": batch.id, "state": "submitted", "at": now, "custom_id": r["input_hash"],
                 "model": model_id, "definition": DEFINITION_VERSION}
                for r in chunk
            ],
        )  # fmt: skip
        out["submitted"] += len(reqs)
        out["batch_ids"].append(batch.id)
        sampled = {r["input_hash"] for r in chunk} & {r["input_hash"] for r in shadow}
        if (
            sampled
        ):  # the week's check of the keyword filters: which versions, for which filter, from how many
            try:
                lake.write_partition("prefilter_samples", run_date or now.date().isoformat(), batch.id, [
                    {"sampled_at": now, "run_date": date.fromisoformat(run_date) if run_date else now.date(),
                     "input_hash": r["input_hash"], "roaster_id": r.get("roaster_id"), "prefilter": r["prefilter"],
                     "model": model_id, "definition": DEFINITION_VERSION,
                     "stratum_size": sizes.get((r["prefilter"], r.get("roaster_id") or ""), 1)}
                    for r in shadow if r["input_hash"] in sampled])  # fmt: skip
            except Exception as e:  # noqa: BLE001 - report only: the batch is already sent, the rest still goes
                log.warning("the keyword filters' weekly sample wasn't recorded: %s", e)
                out["prefilter_sample_error"] = f"{type(e).__name__}: {e}"[:300]
                continue
            out["prefilter_sampled"] = out.get("prefilter_sampled", 0) + len(sampled)
    return out


def open_batch_ids(lake: Lake) -> set[str]:
    """Batches submitted but not yet collected."""
    vb = lake.scan("verdict_batches")
    return {
        r[0]
        for r in lake.connect()
        .execute(
            f"""select distinct batch_id from {vb} where state = 'submitted'
            and batch_id not in (select batch_id from {vb} where state = 'collected')"""
        )
        .fetchall()
    }


def collect(lake: Lake, run_date: str | None = None) -> dict:
    """Store the verdicts of finished batches, then mark each batch collected. Failed items stay pending.
    A batch the API couldn't be asked about stays open and is named in `errors` (its id, the error's class and HTTP
    status, never its message), so the caller can fail on it: logged and passed over, a batch once sat uncollected
    while every later run reported `collected: 0`. `not_ended` counts the batches Claude is still working through."""
    import anthropic

    con = lake.connect()
    open_batches = con.execute(
        f"""select distinct batch_id, model, definition from {lake.scan("verdict_batches")} where state = 'submitted'
        and batch_id not in (select batch_id from {lake.scan("verdict_batches")} where state = 'collected')"""
    ).fetchall()
    if not open_batches:
        return {"collected": 0}
    client = extract.client()
    run_date = run_date or date.today().isoformat()
    stored = 0
    usage: dict[str, int] = {}
    errors: list[dict] = []
    not_ended = 0
    for batch_id, model_id, definition in open_batches:
        try:
            if client.messages.batches.retrieve(batch_id).processing_status != "ended":
                not_ended += 1
                continue
            results = list(client.messages.batches.results(batch_id))
        except anthropic.APIError as e:
            log.warning("verdict batch %s: %s", batch_id, e)
            errors.append({
                "batch_id": batch_id, "error": type(e).__name__, "http_status": getattr(e, "status_code", None),
            })  # fmt: skip
            continue
        now = datetime.now(UTC).replace(microsecond=0)
        for res in results:
            if res.result.type == "succeeded":
                _add_usage(usage, res.result.message)
        rows = [
            {"decided_at": now, "input_hash": res.custom_id, "model": model_id, "definition": definition,
             "label": label}
            for res in results
            if res.result.type == "succeeded" and (label := parse(res.result.message))
        ]  # fmt: skip
        lake.write_partition("verdicts", run_date, new_batch_id(), rows)
        lake.write(
            "verdict_batches",
            f"verdict_batches/state=collected/{batch_id}.parquet",
            [
                {
                    "batch_id": batch_id,
                    "state": "collected",
                    "at": now,
                    "model": model_id,
                    "definition": definition,
                }
            ],
        )
        stored += len(rows)
    return (
        {"collected": stored}
        | ({"usage": usage} if any(usage.values()) else {})
        | ({"not_ended": not_ended} if not_ended else {})
        | ({"errors": errors} if errors else {})
    )


def judge(
    rows: list[dict], model_id: str, workers: int = 8, usage: dict[str, int] | None = None
) -> dict[int, bool]:
    """Synchronous verdicts for an evaluation set: {row index: is coffee}. Excluded rows and failed calls fall
    back to the rules, exactly as the build does. The first request runs alone so it writes the cache that the
    parallel ones then read; token usage is summed into `usage`."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import anthropic

    from .classify import is_coffee

    client = extract.client()
    total = usage if usage is not None else {}
    lock = threading.Lock()

    def one(i_r: tuple[int, dict]) -> tuple[int, bool]:
        i, r = i_r
        it = as_read(r)
        if excluded(it):
            return i, False
        try:
            msg = client.messages.create(**request(item(r), model_id))
            with lock:
                _add_usage(total, msg)
            label = parse(msg)
        except anthropic.APIError as e:
            log.warning("judge %d failed: %s", i, e)
            label = None
        return i, label == "coffee" if label in ("coffee", "not_coffee") else is_coffee(it)

    indexed = list(enumerate(rows))
    first = next((k for k, (_, r) in enumerate(indexed) if not excluded(as_read(r))), None)
    out = dict([one(indexed.pop(first))]) if first is not None else {}
    with ThreadPoolExecutor(workers) as pool:
        out |= dict(pool.map(one, indexed))
    return out
