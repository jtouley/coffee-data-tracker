"""admin.registry.coffee: the owner's command center (docs/admin/README.md).

Six pages behind passkey sign-in (auth.py): Week (did it land, what failed), Queue (the build's flags by product,
each product's case, and the rule settings), Jobs (start, watch and cancel the pipeline's Cloud Run jobs), Release
(a build's gate and changes; draft, Publish, Roll back), Catalog (every product; include or exclude it), Log (every
write). Every route but PUBLIC needs a live session, checked in one place
(`gate`) before any route runs, so a route added later is signed-in by default, and an unknown path answers 401 like
a known one. A misconfigured service answers 503 to everything. The lake is opened read-only and never written:
writes go to the control plane, and the lake changes only through the pipeline's jobs (writes.py).

Run it with `uvicorn --factory admin.main:create_app` (`make admin` locally; docs/admin/README.md).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import mimetypes
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from jinja2 import Environment, FileSystemLoader, select_autoescape

from coffeedata import decisions, quality, rules, verdict
from coffeedata.classify import KeywordFilter
from coffeedata.lake import Lake, no_files

from . import jobs, logs, queries
from .auth import SESSION_S, Auth, AuthError, AuthUnavailable, Session
from .catalog import FACETS, Catalog, Filters, PrefilterReader
from .config import Settings, from_env
from .controlplane import Conflict, ControlPlaneError
from .health import flags as crawl_health
from .lakecopy import DEADLINE, open_lake
from .logs import emit
from .runjobs import JobsError
from .sources import CHAIN_STORES, COLUMNS, SORTS, SourceFilters, SourceList
from .store import StoreError
from .writes import StartedUnrecorded, Writes

HERE = Path(__file__).parent
APP_STATIC = HERE.parent / "app" / "static"
COOKIE_SECURE = "__Host-admin"  # host-only, Secure, path=/
COOKIE_LOCAL = "admin_session"  # http://localhost only
PAGES = ("week", "queue", "filters", "jobs", "release", "catalog", "sources", "log")
# What each page's data region reads, named on its loading state.
READS = {
    "week": "job_manifests, fetches, builds and serving_log",
    "queue": "mart_flags, fetches and the rule settings",
    "filters": "the keyword filters, the served build's product_decisions and the weekly sample's verdicts",
    "jobs": "job_runs and Cloud Run executions",
    "release": "builds, release_changes, serving_log and drafts",
    "catalog": "product_decisions, dim_coffee and decisions",
    "sources": "candidates, the served release's dim_roaster and the source flags",
    "log": "the control plane's audit",
}
AUDITED = ("job_start", "job_cancel", "decide", "undo", "publish", "discard", "evaluation", "settings", "crawl_flag", "chain_flag",
           "source_flag", "source_flag_undo", "keyword_filter", "keyword_filter_undo", "prefilter_review")  # fmt: skip
WRITES_PER_10_MIN = 60
SLOW_S = 8  # the page says the lake is slow after this long (admin.js)
# What to set when the page says "Actions are off" (runbook/troubleshooting.md).
RUNBOOK_OFF = ("https://github.com/jtouley/coffee-data-tracker/blob/main/runbook/troubleshooting.md"
               "#the-admin-says-actions-are-off")  # fmt: skip
WEEK_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
BUILD_RE = re.compile(r"^[0-9A-Za-z-]{1,80}$")

# Reachable signed out. Everything else needs a session (tests/test_admin.py walks every route).
PUBLIC = {
    ("GET", "/health"),
    ("GET", "/signin"),
    ("GET", "/enroll"),
    ("GET", "/recover"),
    ("POST", "/api/auth/signin/begin"),
    ("POST", "/api/auth/signin/finish"),
    ("POST", "/api/auth/enroll/begin"),
    ("POST", "/api/auth/enroll/finish"),
    ("POST", "/api/auth/recover/begin"),
    ("POST", "/api/auth/recover/finish"),
}
PUBLIC_PREFIX = "/static/"

CSP = "; ".join(
    [
        "default-src 'none'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)


def secure_headers(response: Response, static: bool = False) -> None:
    h = response.headers
    h["Content-Security-Policy"] = CSP
    h["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
    h["X-Content-Type-Options"] = "nosniff"
    h["Referrer-Policy"] = "same-origin"
    h["Cross-Origin-Opener-Policy"] = "same-origin"
    h["Cross-Origin-Resource-Policy"] = "same-origin"
    h["Permissions-Policy"] = (
        "camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()"
    )
    h["X-Robots-Tag"] = "noindex, nofollow"
    if not static:
        h["Cache-Control"] = "no-store"


class Assets:
    """The app's stylesheet and fonts (the same look) and the admin's own files, under content-hashed names."""

    def __init__(self) -> None:
        self.url: dict[str, str] = {}
        self.files: dict[str, tuple[bytes, str]] = {}
        sources = [
            (APP_STATIC / "fonts", "fonts"),
            (APP_STATIC / "app.css", "app.css"),
            (HERE / "static", ""),
        ]
        paths: list[tuple[str, Path]] = []
        for src, rel in sources:
            if src.is_file():
                paths.append((rel, src))
            else:
                paths += [
                    ((f"{rel}/" if rel else "") + p.relative_to(src).as_posix(), p)
                    for p in src.rglob("*")
                    if p.is_file()
                ]
        for rel, p in sorted(paths, key=lambda x: (x[0].endswith(".css"), x[0])):
            data = p.read_bytes()
            if rel.endswith(".css"):
                text = data.decode()
                for name, url in self.url.items():
                    text = text.replace(f"url(/static/{name})", f"url({url})")
                data = text.encode()
            stem, _, ext = rel.rpartition(".")
            hashed = f"/static/{stem}.{hashlib.sha256(data).hexdigest()[:10]}.{ext}"
            self.url[rel] = hashed
            self.files[hashed] = (data, mimetypes.guess_type(p.name)[0] or "application/octet-stream")

    def __call__(self, rel: str) -> str:
        return self.url[rel]


class LakeTimeout(Exception):
    pass


class Reader:
    """Runs a query function (lake, con, *args) on the lake's own small thread pool, so slow reads never hold the
    threads sign-in uses. All the reads of one page part share one DEADLINE (`timeout_s` from the part's start), well
    under Cloud Run's request timeout; at the deadline DuckDB is interrupted and the part shows its timeout state.
    Query functions read through `con`, so the interrupt reaches them. `before` runs first in the thread: tests use it
    to make the lake slow or broken."""

    def __init__(self, lake: Lake, timeout_s: float = 25.0, before: Callable[[], None] | None = None):
        self.lake, self.timeout_s, self.before = lake, timeout_s, before
        self._listed = time.monotonic()
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="lake")

    def start(self) -> None:
        DEADLINE.set(time.monotonic() + self.timeout_s)

    async def run(self, fn: Callable, *args) -> Any:
        deadline = DEADLINE.get() or time.monotonic() + self.timeout_s
        left = deadline - time.monotonic()
        if left <= 0:
            raise LakeTimeout(f"the lake didn't answer in {self.timeout_s:g} s")
        if self.lake.remote and time.monotonic() - self._listed > 300:  # see releases written since
            quality.forget_listings()
            self._listed = time.monotonic()
        con = self.lake.connect()

        def call():
            DEADLINE.set(deadline)  # this thread's: a copy in progress stops then too (lakecopy)
            if self.before:
                self.before()
            try:
                return fn(self.lake, con, *args)
            finally:
                with contextlib.suppress(Exception):
                    con.close()

        work = self.pool.submit(call)
        future = asyncio.wrap_future(work)
        try:
            return await asyncio.wait_for(future, left)
        except TimeoutError as e:
            with contextlib.suppress(Exception):
                con.interrupt()  # the thread closes the connection when the query stops
            raise LakeTimeout(f"the lake didn't answer in {self.timeout_s:g} s") from e
        except asyncio.CancelledError:  # a sibling read failed (`together`): free the pool's thread now
            with contextlib.suppress(Exception):
                if work.cancel() or work.cancelled():  # never started: `call` won't close it
                    con.close()
                else:
                    con.interrupt()
            raise


async def softly(read: Awaitable[Any], default: Any) -> tuple[Any, str | None]:
    """A read whose failure costs only its own block of the page: (its value, None), or (default, the reason). A
    timeout still fails the part: the deadline is the whole part's."""
    try:
        return await read, None
    except LakeTimeout:
        raise
    except Exception as e:  # noqa: BLE001 - shown in its block as the error's class and message
        emit("ERROR", event="admin_read_failed", page="week", error=type(e).__name__)
        return default, _reason(e)


async def together(*reads: Awaitable[Any]) -> list[Any]:
    """Reads at once, as asyncio.gather, but the first failure cancels the others, so they don't hold the lake's
    four threads until the part's deadline."""
    tasks = [asyncio.ensure_future(r) for r in reads]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        raise


def _client_ip(request: Request, hops: int) -> str:
    if hops > 0:
        chain = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
        if len(chain) >= hops:
            return chain[-hops]
    return request.client.host if request.client else ""


def _short(build_id: str) -> str:
    """A build's id as a page shows it: covenant's is 70 characters, wider than a phone. Links keep all of it."""
    return f"{build_id[:18]}…" if build_id.startswith("build-") and len(build_id) > 19 else build_id


def _fmt_n(v: Any) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:,.2f}" if abs(v) < 1000 else f"{v:,.0f}"
    if isinstance(v, int):
        return f"{v:,}"
    return str(v)


def _fmt_delta(v: int | None) -> str:
    """A change on last week, signed: +12, −3 (a minus sign), ±0."""
    if v is None:
        return ""
    return f"+{v:,}" if v > 0 else f"\u2212{-v:,}" if v < 0 else "\u00b10"


def _fmt_t(v: Any) -> str:
    if v is None:
        return "—"
    if isinstance(v, str):  # an ISO time (the account's passkeys): shown like every other time
        try:
            v = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return v
    if isinstance(v, datetime):
        return v.astimezone(UTC).strftime("%a %d %b %H:%M")
    return str(v)


def _page_at(offset: int, size: int, total: int | None = None) -> int:
    """The first row of the page a (hand-edited) offset falls in: snapped down to its page, never negative, and with
    `total` known, no later than the last page's. The rows read and the pager's label both use it."""
    at = max(0, offset) // size * size
    return min(at, (total - 1) // size * size) if total else at


def create_app(
    settings: Settings | None = None,
    reader: Reader | None = None,
    slow_s: float = SLOW_S,
    now: Callable[[], datetime] | None = None,
) -> FastAPI:
    """The admin app. `reader`, `slow_s` and `now` are for tests (a slow or broken lake, a fixed clock); the service
    uses the defaults. `now` is the one clock for what depends on the date: the scheduled windows, the week a job
    defaults to, and the times a snapshot records."""
    settings = settings or from_env()
    clock = now or (lambda: datetime.now(UTC))
    logs.setup()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    assets = Assets()
    env = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=select_autoescape(["html"]))
    env.filters["short"] = _short
    env.globals |= {
        "asset": assets,
        "pages": PAGES,
        "n": _fmt_n,
        "t": _fmt_t,
        "delta": _fmt_delta,
        "slow_s": slow_s,
        "new_key": new_key,
        "off_parts": settings.off_parts,
        "RUNBOOK_OFF": RUNBOOK_OFF,
    }
    cookie = COOKIE_SECURE if settings.secure_cookies else COOKIE_LOCAL
    auth: Auth | None = None
    if not settings.problems:
        assert settings.store is not None
        auth = Auth(
            settings.store, settings.session_secret, settings.enroll_token, settings.rp_id, settings.origin
        )
    else:
        emit("ERROR", event="admin_switched_off", problems=settings.problems)
    lake = open_lake(settings.lake_url, settings.cache_dir / "lake")
    reader = reader or Reader(lake, settings.lake_timeout_s)
    catalog = Catalog(reader.lake, settings.cache_dir)
    sources = SourceList(reader.lake, settings.cache_dir, settings.review_places)
    writes: Writes | None = None
    if not settings.writes_off:
        assert settings.control and settings.jobs and settings.snapshots
        writes = Writes(settings.control, settings.jobs, settings.snapshots, reader.run, catalog=catalog,
                        secret=settings.session_secret, now=clock)  # fmt: skip
    else:
        emit("WARNING", event="admin_writes_off", reasons=settings.writes_off)
    limiter = Limiter()
    app.state.settings, app.state.auth, app.state.reader, app.state.writes = settings, auth, reader, writes

    def page(name: str, status: int = 200, **ctx) -> HTMLResponse:
        return HTMLResponse(env.get_template(name).render(**ctx), status)

    def audit(event: str, request: Request, outcome: str) -> None:
        emit(
            "INFO" if outcome == "ok" else "WARNING",
            event="admin_auth",
            action=event,
            outcome=outcome,
            ip=_client_ip(request, settings.proxy_hops),
        )

    # --- the gate: every request, before any route ------------------------------------------------------

    @app.middleware("http")
    async def gate(request: Request, call_next):
        path, method = request.url.path, request.method
        static = path.startswith(PUBLIC_PREFIX)
        if auth is None:  # switched off: fail closed, say why without values
            if static:
                response = await call_next(request)
            elif path == "/health":
                response = JSONResponse({"ok": False, "detail": "misconfigured"}, 503)
            elif method == "GET" and not path.startswith(("/api/", "/part/")):
                response = page("off.html", 503, problems=settings.problems)
            else:
                response = JSONResponse({"detail": "The admin is switched off."}, 503)
            secure_headers(response, static)
            return response
        request.state.session = None
        public = static or (method, path) in PUBLIC or (method == "HEAD" and ("GET", path) in PUBLIC)
        try:
            if method == "POST" and not _same_origin(request):
                response = JSONResponse({"detail": "Refused: not from this site."}, 403)
            elif public:
                if (method, path) in {("GET", "/signin"), ("GET", "/enroll"), ("GET", "/recover")}:
                    request.state.session = await asyncio.to_thread(auth.session, request.cookies.get(cookie))
                response = await call_next(request)
            else:
                s = await asyncio.to_thread(auth.session, request.cookies.get(cookie))
                if s is None:
                    response = _signed_out(request, ended=bool(request.cookies.get(cookie)))
                else:
                    request.state.session = s
                    response = await call_next(request)
        except AuthUnavailable as e:
            emit("ERROR", event="admin_auth_unavailable", error=str(e))
            response = (
                page("off.html", 503, problems=[], unavailable=True)
                if method == "GET" and not path.startswith(("/api/", "/part/"))
                else JSONResponse({"detail": "Sign-in is unavailable. Try again shortly."}, 503)
            )
        secure_headers(response, static)
        return response

    def _same_origin(request: Request) -> bool:
        """The app's CSRF rule: a fetch from this origin (header, Fetch Metadata and Origin all agree)."""
        if request.headers.get("x-requested-with") != "fetch":
            return False
        if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            return False
        return request.headers.get("origin", "").rstrip("/") == settings.origin

    def _signed_out(request: Request, ended: bool) -> Response:
        path = request.url.path
        if request.method == "GET" and not path.startswith(("/api/", "/part/")):
            q = {"next": path + (f"?{request.url.query}" if request.url.query else "")}
            if ended:
                q["ended"] = "1"
            r: Response = RedirectResponse(f"/signin?{urlencode(q)}", 303)
        else:
            r = JSONResponse({"detail": "Sign in first.", "ended": ended}, 401)
        if ended:
            r.delete_cookie(
                cookie, path="/", secure=settings.secure_cookies, httponly=True, samesite="strict"
            )
        return r

    def _set_session(response: Response, value: str) -> None:
        response.set_cookie(cookie, value, max_age=SESSION_S, path="/", secure=settings.secure_cookies,
                            httponly=True, samesite="strict")  # fmt: skip

    def _next(raw: object) -> str:
        """Only a path on this site: never another origin (`//evil`, `https://…`)."""
        if (
            isinstance(raw, str)
            and raw
            and raw.startswith("/")
            and not raw.startswith("//")
            and "\\" not in raw
        ):
            u = urlsplit(raw)
            if not u.scheme and not u.netloc:
                return raw
        return "/week"

    # --- public -------------------------------------------------------------------------------------------

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/static/{rest:path}")
    async def static(rest: str):
        hit = assets.files.get(f"/static/{rest}")
        if hit is None:
            return Response(b"", 404)
        data, media = hit
        return Response(
            data, media_type=media, headers={"Cache-Control": "public, max-age=31536000, immutable"}
        )

    @app.get("/signin", response_class=HTMLResponse)
    async def signin(request: Request, next: str | None = None, ended: str | None = None):
        assert auth is not None
        if request.state.session:
            return RedirectResponse(_next(next), 303)
        if await asyncio.to_thread(auth.enroll_open):
            return RedirectResponse("/enroll", 303)
        return page("signin.html", ended=bool(ended), next=_next(next), title="Sign in")

    @app.get("/enroll", response_class=HTMLResponse)
    async def enroll(request: Request):
        assert auth is not None
        is_open = await asyncio.to_thread(auth.enroll_open)
        return page("enroll.html", open=is_open, signed_in=bool(request.state.session), title="Enroll")

    @app.get("/recover", response_class=HTMLResponse)
    async def recover(request: Request):
        return page("recover.html", title="Recover")

    async def _json(request: Request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise AuthError("Bad request.")
        return body

    async def _auth_call(request: Request, action: str, fn: Callable[[dict], Any]) -> Response:
        try:
            body = await _json(request)
            result = await asyncio.to_thread(fn, body)
        except AuthError as e:
            audit(action, request, "refused")
            return JSONResponse({"detail": e.message}, e.status)
        audit(action, request, "ok")
        return result

    def _session_response(value: str, extra: dict | None = None, to: str = "/week") -> JSONResponse:
        r = JSONResponse({"ok": True, "next": to} | (extra or {}))
        _set_session(r, value)
        return r

    def ip(request: Request) -> str:
        return _client_ip(request, settings.proxy_hops)

    @app.post("/api/auth/signin/begin")
    async def signin_begin(request: Request):
        assert auth is not None
        return await _auth_call(
            request, "signin_begin", lambda b: JSONResponse(auth.signin_begin(ip(request)))
        )

    @app.post("/api/auth/signin/finish")
    async def signin_finish(request: Request):
        assert auth is not None
        return await _auth_call(
            request,
            "signin",
            lambda b: _session_response(
                auth.signin_finish(str(b.get("ceremony", "")), b.get("credential") or {}, ip(request)),
                to=_next(b.get("next")),
            ),
        )

    @app.post("/api/auth/enroll/begin")
    async def enroll_begin(request: Request):
        assert auth is not None
        return await _auth_call(
            request,
            "enroll_begin",
            lambda b: JSONResponse(auth.enroll_begin(str(b.get("token", "")), ip(request))),
        )

    @app.post("/api/auth/enroll/finish")
    async def enroll_finish(request: Request):
        assert auth is not None

        def go(b):
            value, codes = auth.enroll_finish(str(b.get("ceremony", "")), b.get("credential") or {})
            return _session_response(value, {"codes": codes})

        return await _auth_call(request, "enroll", go)

    @app.post("/api/auth/recover/begin")
    async def recover_begin(request: Request):
        assert auth is not None
        return await _auth_call(
            request,
            "recover_begin",
            lambda b: JSONResponse(auth.recover_begin(str(b.get("code", "")), ip(request))),
        )

    @app.post("/api/auth/recover/finish")
    async def recover_finish(request: Request):
        assert auth is not None
        return await _auth_call(
            request,
            "recover",
            lambda b: _session_response(
                auth.recover_finish(str(b.get("ceremony", "")), b.get("credential") or {})
            ),
        )

    # --- signed in: account -------------------------------------------------------------------------------

    @app.get("/", include_in_schema=False)
    async def home():
        return RedirectResponse("/week", 303)

    @app.get("/account", response_class=HTMLResponse)
    async def account(request: Request):
        assert auth is not None
        s: Session = request.state.session
        creds = await asyncio.to_thread(auth.credentials)
        rule = await asyncio.to_thread(auth.add_rule, s)
        left = await asyncio.to_thread(auth.recovery_left)
        return page("account.html", creds=list(creds.values()), rule=rule, session=s, title="Account", codes_left=left,
                    expires=datetime.fromtimestamp(s.expires_at, UTC), on="account")  # fmt: skip

    @app.post("/api/auth/add/begin")
    async def add_begin(request: Request):
        assert auth is not None
        s = request.state.session
        return await _auth_call(
            request, "add_begin", lambda b: JSONResponse(auth.add_begin(s, b.get("code"), ip(request)))
        )

    @app.post("/api/auth/add/finish")
    async def add_finish(request: Request):
        assert auth is not None
        s = request.state.session
        return await _auth_call(
            request,
            "add_passkey",
            lambda b: (
                auth.add_finish(s, str(b.get("ceremony", "")), b.get("credential") or {}),
                JSONResponse({"ok": True}),
            )[1],
        )

    @app.post("/api/auth/signout")
    async def signout(request: Request):
        assert auth is not None
        await asyncio.to_thread(auth.revoke, request.state.session)
        audit("signout", request, "ok")
        r = JSONResponse({"ok": True, "next": "/signin"})
        r.delete_cookie(cookie, path="/", secure=settings.secure_cookies, httponly=True, samesite="strict")
        return r

    @app.post("/api/auth/signout-all")
    async def signout_all(request: Request):
        assert auth is not None
        await asyncio.to_thread(auth.revoke_all)
        audit("signout_all", request, "ok")
        r = JSONResponse({"ok": True, "next": "/signin"})
        r.delete_cookie(cookie, path="/", secure=settings.secure_cookies, httponly=True, samesite="strict")
        return r

    # --- signed in: pages ---------------------------------------------------------------------------------
    # Each page is a shell that renders at once (no lake read) and a part (/part/<page>) that admin.js loads into
    # it, so the page shows the loading, slow and error states while the lake is read. The writes (jobs, decisions,
    # drafts, Publish) go through `write`, below.

    def _week_arg(v: str | None) -> str | None:
        return v if v and WEEK_RE.match(v) else None

    def _build_arg(v: str | None) -> str | None:
        return v if v and BUILD_RE.match(v) else None

    def shell(request: Request, name: str) -> HTMLResponse:
        q = request.url.query
        return page("shell.html", on=name, part=f"/part/{name}" + (f"?{q}" if q else ""), reading=READS[name],
                    title=name.capitalize(), writes_off=settings.writes_off)  # fmt: skip

    def shell_route(name: str) -> Callable:
        async def route(request: Request) -> HTMLResponse:
            return shell(request, name)

        return route

    for name in PAGES:  # one shell route per page, all alike
        app.add_api_route(f"/{name}", shell_route(name), methods=["GET"], response_class=HTMLResponse)

    async def part(name: str, build: Callable, files: str | None = None) -> HTMLResponse:
        """A page's data region: its template with the query's result, or the error state."""
        files = files or READS[name]
        started = datetime.now(UTC)
        reader.start()  # one deadline for all of this part's reads
        try:
            ctx = await build()
        except LakeTimeout as e:
            return page("part_error.html", 504, files=files, error=str(e))
        except ControlPlaneError as e:
            emit("ERROR", event="admin_control_plane_failed", page=name, error=str(e)[:200])
            return page("part_error.html", 503, files="the control plane", error=_reason(e), control=True)
        except Exception as e:  # noqa: BLE001 - shown as the error state; the class only, never a trace
            emit("ERROR", event="admin_read_failed", page=name, error=type(e).__name__)
            return page("part_error.html", 502, files=files, error=_reason(e))
        return page(
            f"part_{name}.html", read_at=started, files=files, **({"writes_off": settings.writes_off} | ctx)
        )

    DOWN = "the control plane can’t be read right now, so decisions, drafts and runs aren’t shown"

    async def plane(read: Callable[[], Awaitable[Any]], default: Any, down: list[str]) -> Any:
        """A control-plane read for a page that also reads the lake: on an outage the page keeps the lake's part,
        says so once, and offers no action (`down` gets the reason)."""
        try:
            return await read()
        except ControlPlaneError as e:
            emit("ERROR", event="admin_control_plane_failed", error=str(e)[:200])
            if DOWN not in down:
                down.append(DOWN)
            return default

    async def common(week: str | None) -> dict:
        weeks, served = await together(reader.run(queries.weeks), reader.run(queries.served))
        chosen = week if week in weeks else (weeks[0] if weeks else week)
        stale = None
        if served and weeks and str(served.get("run_date"))[:10] < weeks[0]:
            stale = {"served": str(served.get("run_date"))[:10], "latest": weeks[0]}
        return {"weeks": weeks, "week": chosen, "served": served, "stale": stale}

    KEEP = 10  # stores that keep failing, a page at a time (each is several lines on a phone)

    @app.get("/part/week", response_class=HTMLResponse)
    async def week_part(week: str | None = None, keep: int = 0):
        async def build():
            c = await common(_week_arg(week))
            w = c["week"]
            if not w:
                return c | {"data": None, "failures": None, "trend": await reader.run(queries.failure_trend)}
            last_week = (date.fromisoformat(w) - timedelta(days=7)).isoformat()
            # independent reads at once (the lake's pool has four threads): a slow lake costs two waits, not five
            # last week and the streaks are extras: either failing leaves its own block empty, with the reason
            data, (last, last_error), fails, trend, (streaks, streaks_error) = await together(
                reader.run(queries.week, w), softly(reader.run(queries.week, last_week), None),
                reader.run(queries.failures, w), reader.run(queries.failure_trend),
                softly(reader.run(queries.failing_streaks, w), []))  # fmt: skip
            at = _page_at(keep, KEEP, len(streaks))
            return c | {
                "data": data,
                "health": crawl_health(data, last if last and last["rows"] else None, c["served"], clock()),
                "last_error": last_error,
                "streaks_error": streaks_error,
                "failures": fails,
                "trend": trend,
                "streaks": streaks[at : at + KEEP],
                "streaks_total": len(streaks),
                "keep_at": at,
                "keep_size": KEEP,
                "connectors": jobs.FIELDS["connector"].choices,
            }

        return await part("week", build)

    @app.get("/part/release", response_class=HTMLResponse)
    async def release_part(request: Request, build: str | None = None):
        p = request.query_params

        async def make():
            off = list(settings.writes_off)
            rel = await reader.run(queries.releases)
            served = await reader.run(queries.served)  # read once: pending and readiness are given it
            all_builds = rel["builds"]
            ids = [b["build_id"] for b in all_builds]
            runs, drafts, pending = {}, [], None
            if writes:
                runs = {r["run_id"]: r for r in await plane(lambda: writes.runs(20), [], off)}
                drafts = await plane(lambda: asyncio.to_thread(writes.control.drafts, 20), [], off)
                pending = await plane(lambda: writes.pending(served, drafts), None, off)
            chosen = _build_arg(build)
            if chosen not in ids:  # the newest draft that was built, else the served build, else the newest
                built = [rel["by_draft"][d["draft_id"]] for d in drafts if d["draft_id"] in rel["by_draft"]]
                chosen = (
                    (built[0] if built else None)
                    or (served or {}).get("build_id")
                    or (ids[0] if ids else None)
                )
            info = next((b for b in all_builds if b["build_id"] == chosen), None)
            draft = next((d for d in drafts if info and d["draft_id"] == info["draft_id"]), None)
            ready = (
                await plane(lambda: writes.readiness(draft, rel, served), None, off)
                if writes and draft
                else None
            )
            try:
                offset = _page_at(int(p.get("offset") or 0), 200)
            except ValueError:
                offset = 0
            gate = await reader.run(queries.gate, chosen) if chosen else None

            async def read_changes(at: int):
                return await reader.run(queries.changes, chosen, p.get("table") or None, p.get("change") or None,
                                        p.get("reason") or None, 200, at)  # fmt: skip

            changes = await read_changes(offset) if chosen else None
            # an offset past the end reads the last page
            if changes and changes.get("matching") and offset >= changes["matching"]:
                offset = _page_at(offset, 200, changes["matching"])
                changes = await read_changes(offset)
            for d in drafts:
                b = rel["by_draft"].get(d["draft_id"])
                bi = next((x for x in all_builds if x["build_id"] == b), None)
                d["build_id"], d["state"] = b, _draft_state(d, bi, served, runs.get(d["run_id"]))
            return {"builds": all_builds, "build": chosen, "info": info, "served": served, "drafts": drafts,
                    "draft": draft, "ready": ready, "pending": pending, "gate": gate, "changes": changes,
                    "filters": dict(p), "offset": offset, "writes_off": off}  # fmt: skip

        return await part("release", make)

    @app.get("/part/queue", response_class=HTMLResponse)
    async def queue_part(request: Request):
        """The served build's open flags by product, or one product's case (?case=<coffee_id>), and the rule
        settings. Decisions, live checks and crawl flags come from the control plane; the flags from the build."""
        p = request.query_params
        f = {k: (p.get(k) or "").strip()[:200] or None for k in ("roaster", "rule", "state", "case")}
        f["rule"] = f["rule"] if f["rule"] in rules.RULE_TYPES else None
        f["state"] = f["state"] if f["state"] in queries.QUEUE_STATES else None
        try:
            offset = _page_at(int(p.get("offset") or 0), queries.QUEUE_PAGE)
        except ValueError:
            offset = 0

        async def make():
            served = await reader.run(queries.served)
            build = (served or {}).get("build_id")
            off = list(settings.writes_off)
            ctx: dict = {"served": served, "build": build, "f": f,
                         "states": queries.QUEUE_STATES, "writes_off": off,
                         "settings": {"version_id": None, "doc": rules.default()}}  # fmt: skip
            if not build:
                return ctx

            async def cp(fn, *args, default=None):  # a control-plane read; on an outage the page reads on
                async def read():
                    await writes.ready()
                    return await asyncio.to_thread(fn, *args)

                return await plane(read, default, off) if writes else default

            if f["case"]:
                c = await reader.run(queries.case, build, f["case"])
                ctx["case"], ctx["connectors"] = c, jobs.FIELDS["connector"].choices
                if c:
                    c["product"]["url"] = queries.safe_url(c["product"]["url"])
                if c and writes:
                    pr = c["product"]
                    _with_latest([c["summary"]], await cp(writes.control.latest, [pr["coffee_id"]],
                                 [pr["input_hash"]] if pr["input_hash"] else [],
                                 default={"coffee_id": {}, "input_hash": {}}), "decided")  # fmt: skip
                    ctx["crawl"] = ((await cp(writes.control.roaster_states, [pr["roaster_id"]], default={}))
                                    .get(pr["roaster_id"]))  # fmt: skip
                    test = await cp(writes.control.recent_test, pr["roaster_id"], 7 * 24)
                    ctx["test"] = test
                    if test:
                        ctx["answers"] = (await reader.run(queries.test_results, [test["test_id"]])).get(
                            test["test_id"], [])  # fmt: skip
                return ctx
            q = await reader.run(queries.queue, build, f["roaster"], f["rule"], f["state"], offset)
            if q.get("matching") and offset >= q["matching"]:  # past the end: the last page
                last = _page_at(offset, queries.QUEUE_PAGE, q["matching"])
                q = await reader.run(queries.queue, build, f["roaster"], f["rule"], f["state"], last)
            ctx["q"], ctx["paging"] = q, [(k, f[k]) for k in ("roaster", "rule", "state") if f[k]]
            if (
                q.get("rows") and writes
            ):  # decided in the control plane since the build: say so, offer no decision
                latest = await cp(writes.control.latest, [r["coffee_id"] for r in q["rows"]],
                                  [r["input_hash"] for r in q["rows"] if r["input_hash"]],
                                  default={"coffee_id": {}, "input_hash": {}})  # fmt: skip
                _with_latest(q["rows"], latest, "decided")
            ctx["settings"] = (
                await cp(writes.control.settings, default=ctx["settings"]) if writes else ctx["settings"]
            )
            ctx["history"] = await cp(writes.control.settings_history, 5, default=[]) if writes else []
            # the params as the deployed code reads them: a rule type retired since it was saved is left out
            ctx["rule_params"] = [
                {"id": r["id"], "params": [{"name": k, "number": spec.kind is int, "lo": spec.lo, "hi": spec.hi,
                                            "value": r["params"][k]}
                                           for k, spec in rules.RULE_TYPES[r["id"]].params.items()]}
                for r in rules.check(ctx["settings"]["doc"], strict=False)["rules"] if rules.RULE_TYPES[r["id"]].params
            ]  # fmt: skip
            doc = rules.check(ctx["settings"]["doc"], strict=False)
            ctx["limits"] = [{"name": k, "doc": s.doc, "lo": s.lo, "hi": s.hi, "value": doc[k]}
                             for k, s in rules.LIMITS.items()]  # fmt: skip
            return ctx

        return await part("queue", make)

    @app.get("/part/filters", response_class=HTMLResponse)
    async def filters_part():
        """The owner's keyword filters (the control plane), each with how many of the served build's products it
        matches, and the products any of them matches: the page's one line."""

        async def make():
            served = await reader.run(queries.served)
            build = (served or {}).get("build_id")
            off = list(settings.writes_off)
            ctx: dict = {"served": served, "build": build, "writes_off": off, "kf": None, "kf_history": [],
                         "excluded": None, "in_draft": 0, "sample": verdict.SHADOW_SAMPLE}  # fmt: skip
            if not writes:
                return ctx

            async def read(fn, *args):
                await writes.ready()
                return await asyncio.to_thread(fn, *args)

            kf = await plane(lambda: read(writes.control.keyword_filters), None, off)
            ctx["kf"] = kf
            if kf is None:
                return ctx
            ctx["kf_history"] = await plane(lambda: read(writes.control.filter_history, 8), [], off)
            if kf["filters"] and build:
                pf = PrefilterReader(catalog, build)
                fs = [KeywordFilter(x["phrase"], x["field"]) for x in kf["filters"]]
                # Published: in the served release's snapshot. A filter only in the control plane takes nothing
                # out yet: it would, from the next published draft.
                pinned = await reader.run(queries.build_snapshot, build)
                served_kf = set(decisions.prefilter((pinned or {}).get("doc")))
                counts, _all = await reader.run(lambda _l, _c: pf.counts(fs))
                live = [one for one in fs if one in served_kf]
                ctx["excluded"] = (await reader.run(lambda _l, _c: pf.counts(live)))[1] if live else 0
                ctx["in_draft"] = sum(one not in served_kf for one in fs)
                checks = await reader.run(queries.prefilter_checks)  # the weekly sample sent to Claude anyway
                for x, one in zip(kf["filters"], fs, strict=True):
                    x["matches"], x["check"], x["published"] = (
                        counts[one],
                        checks.get(one.name),
                        one in served_kf,
                    )
            return ctx

        return await part("filters", make)

    @app.get("/part/jobs", response_class=HTMLResponse)
    async def jobs_part(request: Request):
        async def make():
            off = list(settings.writes_off)
            runs = await plane(lambda: writes.runs(30), None, off) if writes else None  # None: unknown
            return {"writes_off": off, "actions": [a for a in jobs.ACTIONS.values() if a.page == "jobs"], "fields": jobs.FIELDS,
                    "labels": {k: a.label for k, a in jobs.ACTIONS.items()},
                    "runs": runs, "running": any(r["status"] in ("pending", "running") for r in runs or []),
                    "prefill": dict(request.query_params),
                    "today": clock().date().isoformat()}  # fmt: skip

        return await part("jobs", make, "job_runs and Cloud Run executions")

    @app.get("/part/catalog", response_class=HTMLResponse)
    async def catalog_part(request: Request, build: str | None = None):
        f = Filters.from_query(request.query_params)

        async def make():
            rel = await reader.run(queries.releases)
            served = (await reader.run(queries.served)) or {}
            ids = [b["build_id"] for b in rel["builds"]]
            chosen = _build_arg(build)
            chosen = chosen if chosen in ids else served.get("build_id") or (ids[0] if ids else None)
            data = await reader.run(lambda _lake, _con: catalog.search(chosen, f)) if chosen else None
            off = list(settings.writes_off)
            if data and writes:  # each row's latest decision, by coffee and by version
                latest = await plane(lambda: asyncio.to_thread(
                    writes.control.latest, [r["coffee_id"] for r in data["rows"]],
                    [r["input_hash"] for r in data["rows"] if r.get("input_hash")]),
                    {"coffee_id": {}, "input_hash": {}}, off)  # fmt: skip
                _with_latest(data["rows"], latest, "decision")
            return {"builds": rel["builds"], "build": chosen, "data": data, "f": f, "facets": FACETS,
                    "qs": _qs(request, f, chosen), "writes_off": off}  # fmt: skip

        return await part("catalog", make)

    @app.get("/part/sources", response_class=HTMLResponse)
    async def sources_part(request: Request):
        """Discovery's source list, with the owner's flags (the control plane) and whether the served release lists
        each place; or, with ?view=review, the places a check left for the owner to decide. Reads the lake's
        candidates once per discovery run (sources.SourceList)."""
        f = SourceFilters.from_query(request.query_params)

        async def make():
            served = (await reader.run(queries.served)) or {}
            off = list(settings.writes_off)

            async def flags():
                await on().ready()
                return await asyncio.gather(asyncio.to_thread(on().control.source_flags),
                                            asyncio.to_thread(on().control.chain_flags))  # fmt: skip

            # None: not read, so no status and no chain flag is shown (an inherited or a counted label could be wrong)
            marks, chains = (await plane(flags, None, off) if writes else None) or (None, None)
            try:
                data = await reader.run(
                    lambda _lake, _con: sources.search(served.get("build_id"), f, marks, chains)
                )
            except Exception as e:  # noqa: BLE001 - no discovery run has written the source list yet
                if not (no_files(e) or "HTTP 404" in str(e)):
                    raise
                data = None
            facets = (
                SourceFilters.FACETS
                if marks is not None
                else tuple(x for x in SourceFilters.FACETS if x not in ("status", "chain"))
            )
            return {"data": data, "f": f, "facets": facets, "writes_off": off, "flags_read": marks is not None,
                    "chains_read": chains is not None and marks is not None, "chain_stores": CHAIN_STORES,
                    "sorts": SORTS, "columns": COLUMNS,
                    "qs": _qs(request, f, None, "/sources")}  # fmt: skip

        return await part("sources", make)

    @app.get("/part/log", response_class=HTMLResponse)
    async def log_part(action: str | None = None, offset: int = 0):
        async def make():
            if not writes:  # no control plane: what it recorded is unknown, never 0
                return {"rows": [], "total": None, "action": None, "offset": 0, "actions": AUDITED}
            a, at = action if action in AUDITED else None, _page_at(offset, 100)
            rows, total = await asyncio.to_thread(writes.control.audit_log, 100, at, a)
            if total and at >= total:  # past the end: the last page
                at = _page_at(at, 100, total)
                rows, total = await asyncio.to_thread(writes.control.audit_log, 100, at, a)
            return {"rows": rows, "total": total, "action": a, "offset": at, "actions": AUDITED}

        return await part("log", make, "the control plane's audit")

    # --- signed in: writes --------------------------------------------------------------------------------------
    # Every write: the gate's CSRF check (POST, same origin) and session first; then writes on, the per-session
    # limit, a JSON body with an idempotency key, and the write itself, which records its audit row in the same
    # transaction (writes.py). Refusals say why; nothing is half done.

    def actor(request: Request) -> str:
        """Who wrote: the owner (the only account; a write needs a session, which `write` checked)."""
        assert request.state.session is not None
        return "owner"

    def on() -> Writes:
        """The writes, inside `write` (which has answered 503 already when they are off)."""
        assert writes is not None
        return writes

    async def write(
        request: Request, fn: Callable[[str, str, dict], Awaitable[Any]], replay: bool = True
    ) -> Response:
        if writes is None:
            return JSONResponse({"detail": "Writes are off: " + "; ".join(settings.writes_off) + "."}, 503)
        if not limiter.allow(request.state.session.key):
            return JSONResponse({"detail": "Too many writes in a few minutes. Wait, then try again."}, 429)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("key"), str):
            return JSONResponse({"detail": "Bad request."}, 400)
        try:
            # A key already used (a double submit, a retry): its first answer, before any check that the first
            # write's own effect would now fail (the job it started is running).
            key = f"{request.url.path}:{body['key']}"  # one write's key never replays another write's answer
            first = await on().replay(key) if replay else None
            out = first if first is not None else await fn(actor(request), key, body)
        except jobs.Refused as e:
            return JSONResponse(
                {"detail": "Refused.", "reasons": e.reasons, "overridable": e.overridable}, 409
            )
        except Conflict as e:
            return JSONResponse({"detail": str(e)}, 409)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, 400)
        except (ControlPlaneError, StoreError) as e:
            emit("ERROR", event="admin_write_failed", path=request.url.path, error=str(e)[:200])
            return JSONResponse({"detail": "The control plane couldn't record this, so nothing was done. "
                                           "Try again shortly."}, 503)  # fmt: skip
        except StartedUnrecorded as e:
            return JSONResponse({"detail": f"Cloud Run {e.verb} {e}, but the control plane couldn't record it. "
                                           "See Jobs and Cloud Run before trying again."}, 500)  # fmt: skip
        except JobsError as e:
            emit("ERROR", event="admin_write_failed", path=request.url.path, error=str(e)[:200])
            return JSONResponse({"detail": str(e)}, 502)
        return JSONResponse(out)

    @app.post("/api/jobs/{action}/plan")
    async def job_plan(request: Request, action: str):
        async def go(_actor, _key, body):
            p = await on().plan(action, body)
            return {"steps": [{"job": s.job, "args": s.args} for s in p.steps], "refusals": p.refusals,
                    "window": p.window, "params": p.params}  # fmt: skip

        return await write(request, go, replay=False)  # a preview acts on nothing

    @app.post("/api/jobs/{action}/runs")
    async def job_start(request: Request, action: str):
        return await write(request, lambda a, k, b: on().start(a, k, action, b, b.get("override") or None))

    @app.post("/api/jobs/runs/{run_id}/cancel")
    async def job_cancel(request: Request, run_id: str):
        return await write(request, lambda a, k, b: on().cancel(a, k, run_id))

    @app.post("/api/decisions")
    async def decide(request: Request):
        return await write(request, lambda a, k, b: on().decide(a, k, b))

    @app.post("/api/decisions/{target}/undo")
    async def undo(request: Request, target: str):
        return await write(request, lambda a, k, b: on().undo(a, k, target, b.get("reason")))

    @app.post("/api/sources/flags")
    async def source_flags(request: Request):
        return await write(request, lambda a, k, b: on().flag_sources(a, k, b))

    @app.post("/api/sources/flags/{batch}/undo")
    async def source_flags_undo(request: Request, batch: str):
        return await write(request, lambda a, k, b: on().undo_flags(a, k, batch))

    @app.post("/api/settings/check")
    async def settings_check(request: Request):
        return await write(request, lambda _a, _k, b: on().check_settings(b), replay=False)

    @app.post("/api/settings")
    async def settings_save(request: Request):
        return await write(request, lambda a, k, b: on().save_settings(a, k, b))

    @app.post("/api/prefilter/check")
    async def prefilter_check(request: Request):
        return await write(
            request, lambda a, _k, b: on().prefilter_check(a, b), replay=False
        )  # a preview acts on nothing

    @app.post("/api/prefilter")
    async def prefilter_save(request: Request):
        return await write(request, lambda a, k, b: on().prefilter_save(a, k, b))

    @app.post("/api/prefilter/{change}/undo")
    async def prefilter_undo(request: Request, change: str):
        return await write(request, lambda a, k, b: on().prefilter_undo(a, k, change, b))

    @app.post("/api/prefilter/reviews")
    async def prefilter_review(request: Request):
        return await write(request, lambda a, k, b: on().prefilter_review(a, k, b))

    @app.post("/api/drafts/{draft_id}/classify/plan")
    async def classify_review_plan(request: Request, draft_id: str):
        async def go(_actor, _key, _body):
            plan, n = await on().classify_review_plan(draft_id)
            word = "product" if n == 1 else "products"
            lines = [f"Sends {n:,} {word} to Claude in one batch, at the batch price (about half the usual price per "
                     "product): the ones this draft’s keyword filters take out that Claude hasn’t seen.",
                     "Claude answers within a day. Then build the draft again: they join the review list with "
                     "Claude’s call."]  # fmt: skip
            if plan.window:
                lines.append(f"Now is inside {plan.window}. Starting needs a reason, which is recorded.")
            return {"lines": lines, "details": [f"{s.job}: {' '.join(s.args or [])}" for s in plan.steps],
                    "refusals": plan.refusals, "window": plan.window}  # fmt: skip

        return await write(request, go, replay=False)  # a preview acts on nothing

    @app.post("/api/drafts/{draft_id}/classify")
    async def classify_review(request: Request, draft_id: str):
        return await write(
            request, lambda a, k, b: on().classify_review(a, k, draft_id, b.get("override") or None)
        )

    @app.post("/api/roasters/{roaster_id}/chain")
    async def chain_flag(request: Request, roaster_id: str):
        return await write(request, lambda a, k, b: on().set_chain(a, k, roaster_id, b))

    @app.post("/api/roasters/{roaster_id}/crawl")
    async def crawl_flag(request: Request, roaster_id: str):
        return await write(request, lambda a, k, b: on().set_crawl(a, k, roaster_id, b))

    @app.post("/api/drafts")
    async def draft(request: Request):
        return await write(request, lambda a, k, b: on().build_draft(a, k, b.get("override") or None))

    @app.post("/api/drafts/{draft_id}/publish")
    async def publish(request: Request, draft_id: str):
        return await write(
            request,
            lambda a, k, b: on().publish(
                a, k, draft_id, b.get("typed"), b.get("reason"), b.get("override") or None
            ),
        )

    @app.post("/api/evaluations")
    async def evaluation(request: Request):
        return await write(
            request, lambda a, k, b: on().evaluation(a, k, str(b.get("path") or ""), b.get("reason"))
        )

    @app.post("/api/drafts/{draft_id}/discard")
    async def discard(request: Request, draft_id: str):
        return await write(request, lambda a, k, b: on().discard(a, k, draft_id))

    @app.post("/api/releases/{build_id}/rollback")
    async def rollback(request: Request, build_id: str):
        return await write(
            request, lambda a, k, b: on().rollback(a, k, build_id, b.get("reason"), b.get("override") or None)
        )

    @app.get("/api/decisions/export")
    async def export(request: Request):
        """The effective decisions as a snapshot document: the input of `coffeedata decide export-labels`."""
        if writes is None:
            return JSONResponse({"detail": "Writes are off: no control plane."}, 503)
        try:
            await writes.ready()
            effective = await asyncio.to_thread(writes.control.effective)
            served = await reader.run(queries.served)
            hashes = [d["subject"] for d in effective if d["subject_kind"] == "input_hash"]
            if (
                hashes and served
            ):  # each version's coffees, so export-labels checks every one against held-out sets
                members = await reader.run(lambda _l, _c: catalog.members(served["build_id"], [], hashes))
                for d in effective:
                    if d["subject_kind"] == "input_hash":
                        d["coffee_ids"] = sorted(
                            m["coffee_id"] for m in members if m["input_hash"] == d["subject"]
                        )
        except ControlPlaneError:
            return JSONResponse({"detail": "The control plane can't be read right now."}, 503)
        doc = decisions.snapshot("export", clock().strftime("%Y-%m-%dT%H:%M:%SZ"), effective)
        return JSONResponse(doc, headers={"Content-Disposition": 'attachment; filename="decisions.json"'})

    @app.exception_handler(404)
    async def not_found(request: Request, exc):
        return page("error.html", 404, message="There is no such page.", title="Not found")

    return app


class Limiter:
    """At most `n` writes per session in 10 minutes (design §5.3: write limits per identity)."""

    def __init__(self, n: int = WRITES_PER_10_MIN):
        self.n = n
        self.seen: dict[str, list[float]] = {}

    def allow(self, who: str) -> bool:
        now = time.monotonic()
        recent = [t for t in self.seen.get(who, []) if now - t < 600]
        if len(recent) >= self.n:
            self.seen[who] = recent
            return False
        self.seen[who] = [*recent, now]
        return True


def new_key() -> str:
    """A form's idempotency key: a double submit or a retry of it acts once."""
    return secrets.token_urlsafe(18)


def _draft_state(d: dict, build: dict | None, served: dict | None, run: dict | None) -> str:
    """A draft's state, derived (design §5.1): discarded, building, failed (its build), stale (the served release
    changed since), published (served now or before, from serving_log), or ready to review."""
    if d["last_event"] == "discarded":
        return "discarded"
    if build is None:
        return "failed" if run and run.get("status") in ("failed", "cancelled") else "building"
    if build.get("ever_served"):
        return "published"
    if not build["passed"]:
        return "failed"
    if (served or {}).get("build_id") != d["baseline"]:
        return "stale"
    return "publishing" if d["last_event"] == "publish_started" else "built"


def _with_latest(rows: list[dict], latest: dict[str, dict[str, dict]], into: str) -> None:
    """Each row's latest decision event, by coffee (dc) and by version (dh), and under `into` the approved one in
    effect, if any (the Catalog's and the Queue's rows alike)."""
    for r in rows:
        r["dc"] = latest["coffee_id"].get(r["coffee_id"])
        r["dh"] = latest["input_hash"].get(r.get("input_hash") or "")
        live = [d for d in (r["dc"], r["dh"]) if d and d["event"] == "approved"]
        r[into] = live[0] if live else None


def _reason(e: Exception) -> str:
    """What failed, in a line, without a trace or a path's secrets."""
    msg = str(e).splitlines()[0] if str(e) else ""
    msg = re.sub(r"hf://\S+|https?://\S+", "<lake>", msg)
    return f"{type(e).__name__}: {msg[:200]}" if msg else type(e).__name__


def _qs(request: Request, f: Filters, build: str | None, page: str = "/catalog") -> Callable[..., str]:
    """A link to this Catalog (or Sources) view with one filter changed or removed (None removes it), and the page
    reset."""
    base = {k: v for k, v in request.query_params.items() if k != "page"}
    if build:
        base["build"] = build

    def link(**change) -> str:
        q = dict(base)
        for k, v in change.items():
            if v is None:
                q.pop(k, None)
            else:
                q[k] = str(v)
        return f"{page}?" + urlencode(q)

    return link
