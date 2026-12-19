"""The shot-logging app. Run locally with `make app`; it reads and writes the lake in COFFEEDATA_LAKE (./lake).

Screens are server-rendered HTML with a little JavaScript (static/app.js) and no build step. Every write is a
JSON POST that the phone first puts in an IndexedDB outbox, with an id it generated, so a retry is safe.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import time
from collections import OrderedDict
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from coffeedata import beacon, shots
from coffeedata.lake import Lake
from coffeedata.models import SAFE_ID
from coffeedata.site import APP
from coffeedata.site import links as site_links

from . import labels, logs, mail, photos, rules, views, web
from .accounts import RETRY_AFTER_S, AccountError, Busy
from .auth import (
    COOKIE,
    Auth,
    RequireSession,
    Sessions,
    User,
    clean_secrets,
    current_user,
    from_env,
    hosted,
    missing_secrets,
)
from .limits import Windows
from .store import Erasures, Invalid, NotFound, NotInTest, Store, Unavailable, coffee_key

HERE = Path(__file__).parent
STARTED = (
    time.monotonic()
)  # when this module was imported, close to the process start: cold starts are logged from it
MAX_BODY = 64 * 1024  # JSON writes are a few hundred bytes
READS_PER_DAY = 10  # label reads per account per day (PLAN, "Cost")
PHOTO_MISS_TTL = 300  # seconds an unknown photo id answers 404 without another lookup
RECENTLY_FINISHED_DAYS = 30  # a correction can move a shot to a bag finished this recently
# Coffee ratings and answers to the picks, together, per account per hour. The test needs about a dozen in all; a
# record that was already stored (a resend) isn't counted. In memory, like the other limits (app/limits.py).
RECS_PER_HOUR = 60
# The label reads, replies and daily read counts kept in memory for the photo routes, each capped like the photo
# cache: past the cap the least recently used entry goes. A dropped read or reply only means a late bag or a resend
# pays for a fresh read; a dropped count is for someone who hasn't read a label since thousands of others have.
PHOTO_READS_KEPT = 2048
REPLIES_KEPT = 2048
READ_COUNTS_KEPT = 10_000
log = logging.getLogger(__name__)


def bounded_put[K, V](m: OrderedDict[K, V], key: K, value: V, cap: int) -> None:
    """Set m[key] as its most recent entry, then drop the least recently used past `cap`."""
    m[key] = value
    m.move_to_end(key)
    while len(m) > cap:
        m.popitem(last=False)


class SignIn(Exception):
    """A screen asked for while signed out: go to the sign-in screen."""


class Agree(Exception):
    """A screen asked for by someone who hasn't accepted the current Terms and Privacy Policy: go to /agree."""


# Instagram's and Facebook's in-app browsers (spec §9): their own autofill sheet can cover the form, and they don't
# keep the sign-in. Instagram; Facebook as FBAN/FBAV on iOS and FB_IAB on Android; Messenger.
IN_APP = re.compile(r"\b(Instagram)\b|(FBAN/|FBAV/|FB_IAB/|FBIOS)|(MessengerForiOS)")
# Paths someone who still has to accept the new terms may write to.
AGREE_FREE = {"/api/agree", "/api/signout", "/api/signout-everywhere"}
FORGOT_FLOOR = 2.0  # seconds every /api/forgot answer takes: the lookup fits well inside; never the send
NUDGE_COOKIE = "nudge-email"  # "Not now" on Today's add-an-email prompt, for 90 days (spec §5)


def in_app_browser(user_agent: str | None) -> str | None:
    """The name of the in-app browser a User-Agent belongs to, or None."""
    m = IN_APP.search(user_agent or "")
    if not m:
        return None
    return "Instagram" if m.group(1) else "Facebook" if m.group(2) else "Messenger"


def not_configured(missing: list[str]) -> FastAPI:
    """What the hosted app shows until its secrets are set: their names, never their values."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    text = (
        "This app isn't set up yet. Fix these settings (Secret Manager, see docs/app/RUNNING.md), then deploy "
        "again: " + ", ".join(missing) + "."
    )

    @app.middleware("http")
    async def everything(request: Request, call_next: Any) -> Response:
        response = PlainTextResponse(text, 503)
        web.secure_headers(response, request.url.path)
        return response

    return app


def gear_counts(shots_: list) -> dict[str, int]:
    """Shots per piece of equipment, from one pass over one user's shots."""
    out: dict[str, int] = {}
    for sh in shots_:
        for e in {sh.grinder_id, sh.machine_id, sh.basket_id} - {None}:
            out[e] = out.get(e, 0) + 1
    return out


def create_app(
    lake: Lake | None = None,
    auth: Auth | None = None,
    photos_lake: Lake | None = None,
    labels_client: Any = None,
    mailer: mail.Mailer | None = None,
    usage_collector: str | None = None,  # the collector's origin; None reads config/usage.toml, "" means none
) -> FastAPI:
    if auth is None:
        clean_secrets()
        missing = missing_secrets()
        if missing:
            log.error("not configured; missing secrets: %s", ", ".join(missing))
            return not_configured(missing)
        auth = from_env()
        mailer = mailer or mail.from_env(hosted())
    lake = lake or Lake()
    # Records from before accounts (user_id null) belong to the owner.
    store = Store(lake, shots.owner_user_id())
    logs.event("started", shots=len(store.shots), bags=len(store.bags), equipment=len(store.equipment),
               lake=lake.url, auth=getattr(auth, "name", type(auth).__name__))  # fmt: skip
    sessions = auth if isinstance(auth, Sessions) else None
    app = FastAPI(title="registry.coffee", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store = store
    # Email features show only with a key to seal addresses (EMAIL_KEY) and a way to send (spec §5).
    email_on = bool(sessions and sessions.accounts.email_on and mailer is not None)
    # Links in emails are built on the app's fixed address, never the request's Host header (OWASP Forgot Password,
    # "Host Header Injection").
    app_url = (os.environ.get("APP_URL") or APP).rstrip("/")
    # Emails go out inside the request (review H1), with one exception: Cloud Run gives an instance CPU only while
    # it serves a request (cpu_idle), so work left for after the reply could stall until the next request, or be lost
    # when the instance stops. The exception is forgot's reset link. Its reply mustn't say whether a link went, so
    # the send starts during the reply's fixed floor but the reply never waits for it (mail.later); a send slower
    # than the floor runs on after the reply and can arrive late or be lost, and the person can ask again. The other
    # place a reply mustn't say so (an address verified on another account) waits about as long as a send instead
    # (mail.pad).
    app.state.forgot_floor = FORGOT_FLOOR
    app.state.mailer = mailer
    assets = web.Assets()
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals.update(g=views.g, ratio=views.ratio, shots_n=views.n_shots, asset=assets)
    # The public site's address and the beta-invite email, from the same settings the site is built with.
    site = site_links()
    templates.env.globals.update(site=site)
    templates.env.globals.update(rules=rules.for_page())  # the sign-up rules, for the page script (rules.py)
    templates.env.globals.update(email_on=email_on)
    templates.env.filters["referral"] = beacon.with_referral  # utm_source=registry.coffee on links to a store
    # The usage collector (config/usage.toml): app.js counts only when it has an address, and the CSP allows it.
    collector = beacon.collector_url() if usage_collector is None else usage_collector or None
    templates.env.globals.update(usage_url=beacon.events_url(collector))
    # Added innermost first: the body limit, then compression, then (outermost) the headers every response gets.
    app.add_middleware(web.LimitBody, default=MAX_BODY, limits={"/api/photos/": photos.MAX_UPLOAD})
    app.add_middleware(GZipMiddleware, minimum_size=500)
    # Default deny: outside the body limit, so a signed-out request is refused before its body is read.
    app.add_middleware(RequireSession, routes=lambda: app.router.routes, auth=auth, tag=logs.set_user)

    async def on_error(request: Request) -> Response:
        log.exception("%s %s failed", request.method, request.url.path)  # no headers or body: no tokens
        if wants_html(request):
            return page(request, "error.html", status=500, code=500)
        return JSONResponse({"detail": "Something went wrong on the server."}, 500)

    renew = sessions.set_cookie if sessions else None
    policy = web.csp(collector)
    app.middleware("http")(web.middleware(renew, COOKIE, on_error, policy))  # type: ignore[arg-type]
    app.middleware("http")(logs.middleware)  # it sees the final status, error pages included
    app.add_middleware(web.RejectProbes)  # outermost: scanner paths stop here, unlogged
    hops = int(os.environ.get("COFFEEDATA_PROXY_HOPS") or 0)

    def ip(request: Request) -> str:
        return web.client_ip(request, hops)

    # RequireSession has already refused anyone signed out; these check again, from the same lookup.
    def user(request: Request) -> User:
        u = current_user(auth, request)
        if u is None:
            raise HTTPException(401, "sign in first")
        logs.set_user(u.user_id)
        return u

    def must_agree(u: User) -> bool:
        """If the check itself fails, the answer is yes: nothing is shown until acceptance can be confirmed."""
        if sessions is None:
            return False
        try:
            return sessions.accounts.needs_agree(u.user_id)
        except Exception:  # noqa: BLE001 - fail closed
            log.exception("checking the terms acceptance failed")
            return True

    def screen_user(request: Request) -> User:
        u = current_user(auth, request)
        if u is None:
            raise SignIn()
        logs.set_user(u.user_id)
        if must_agree(u):
            raise Agree()
        return u

    def same_origin(request: Request, x_requested_with: str | None) -> None:
        """CSRF: a cross-site form can't set X-Requested-With, and the browser says where a request came from.
        On top of SameSite=Lax cookies."""
        if not x_requested_with:
            raise HTTPException(403, "missing X-Requested-With")
        if request.headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
            raise HTTPException(403, "cross-site request")
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host"):
            raise HTTPException(403, "cross-site request")

    def writer(request: Request, x_requested_with: Annotated[str | None, Header()] = None) -> User:
        """Until the current terms are accepted, writes answer 403, which the phone's outbox keeps and sends again
        (Held in app.js)."""
        same_origin(request, x_requested_with)
        u = user(request)
        if request.url.path not in AGREE_FREE and must_agree(u):
            raise HTTPException(
                403, "Accept the updated Terms and Privacy Policy first. This is kept and sent then."
            )
        return u

    def outbox_writer(
        request: Request,
        x_requested_with: Annotated[str | None, Header()] = None,
        x_expected_user: Annotated[str | None, Header()] = None,
    ) -> User:
        """Bind a phone's queued write to the account that created it, including across browser tabs."""
        me = writer(request, x_requested_with)
        if not x_expected_user or x_expected_user != me.user_id:
            raise HTTPException(403, "Sign in as the person who made this save to sync it.")
        return me

    def anyone(request: Request, x_requested_with: Annotated[str | None, Header()] = None) -> None:
        same_origin(request, x_requested_with)

    Me = Annotated[User, Depends(screen_user)]
    Writer = Annotated[User, Depends(writer)]
    OutboxWriter = Annotated[User, Depends(outbox_writer)]

    def tz(request: Request) -> tzinfo:
        # The phone writes its zone URL-encoded ("America%2FNew_York"), and cookies arrive as written.
        try:
            return ZoneInfo(unquote(request.cookies.get("tz") or "") or "UTC")
        except (ZoneInfoNotFoundError, ValueError):
            return UTC

    def page(request: Request, template: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        can_signup = bool(site["signup"] and sessions and not sessions.accounts.needs_owner)
        ctx = (
            {
                "can_signup": can_signup,
                "self_service": bool(can_signup and request.query_params.get("start") == "1"),
                "me": None,
                "theme": request.cookies.get("theme", "auto"),
                "hand": request.cookies.get("hand", "right"),
            }
            | ctx
            | {"now": datetime.now(tz(request))}
        )
        return templates.TemplateResponse(request, template, ctx, status_code=status)

    # --- errors --------------------------------------------------------------------------------------

    def wants_html(request: Request) -> bool:
        return not request.url.path.startswith("/api/") and "text/html" in request.headers.get("accept", "")

    @app.exception_handler(SignIn)
    async def to_sign_in(request: Request, exc: SignIn) -> Response:
        return RedirectResponse("/signin", 303)

    @app.exception_handler(Agree)
    async def to_agree(request: Request, exc: Agree) -> Response:
        return RedirectResponse("/agree", 303)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if wants_html(request):
            return page(request, "error.html", status=exc.status_code, code=exc.status_code)
        return JSONResponse({"detail": exc.detail}, exc.status_code, headers=getattr(exc, "headers", None))

    @app.exception_handler(Busy)
    async def busy(request: Request, exc: Busy) -> Response:
        """Too many password checks running or waiting (app/accounts.py, HashGate). Only the /api/ routes check
        passwords; the forms show the detail and say to try again (app.js, Busy)."""
        return JSONResponse({"detail": str(exc)}, 503, headers={"Retry-After": str(RETRY_AFTER_S)})

    @app.exception_handler(RequestValidationError)
    async def bad_request(request: Request, exc: RequestValidationError) -> Response:
        return JSONResponse({"detail": [e["msg"] for e in exc.errors()]}, 422)

    # --- the shell -----------------------------------------------------------------------------------

    @app.get("/static/{path:path}")
    def static(path: str) -> Response:
        return assets.response(f"/static/{path}")

    fonts = ("archivo", "archivo-ext", "newsreader", "newsreader-ext")
    shell = [assets(f) for f in ("app.css", "app.js", *(f"fonts/{f}.woff2" for f in fonts))]
    sw = (
        (HERE / "sw.js")
        .read_text()
        .replace("__SHELL__", json.dumps(shell + ["/offline"]))
        .replace("__VERSION__", hashlib.sha256("|".join(shell).encode()).hexdigest()[:10])
    )

    @app.get("/sw.js")
    def service_worker() -> Response:
        # Unhashed and never cached, so a new deploy's worker (with the new asset names) is picked up.
        return Response(sw, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    manifest = json.dumps(
        {
            "name": "registry.coffee",
            "short_name": "Coffee",
            "description": "Log espresso shots at the machine and see how each bag dials in.",
            "id": "/",
            "start_url": "/",
            "scope": "/",
            "display": "standalone",
            "orientation": "portrait",
            "background_color": "#f6f5f2",
            "theme_color": "#f6f5f2",
            "icons": [
                {
                    "src": assets("icons/icon-192.png"),
                    "sizes": "192x192",
                    "type": "image/png",
                    "purpose": "any",
                },
                {
                    "src": assets("icons/icon-512.png"),
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "any",
                },
                {
                    "src": assets("icons/icon-512.png"),
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "maskable",
                },
            ],
        }
    )

    @app.get("/.well-known/assetlinks.json")
    def android_links() -> JSONResponse:
        headers = {"Cache-Control": "public, max-age=300"}
        fingerprint = os.environ.get("PLAY_SIGNING_SHA256", "").strip().upper()
        if not re.fullmatch(r"(?:[A-F0-9]{2}:){31}[A-F0-9]{2}", fingerprint):
            if fingerprint:
                log.warning("PLAY_SIGNING_SHA256 is malformed; serving empty assetlinks.json")
            return JSONResponse([], headers=headers)
        return JSONResponse(
            [
                {
                    "relation": ["delegate_permission/common.handle_all_urls"],
                    "target": {
                        "namespace": "android_app",
                        "package_name": "coffee.registry.app",
                        "sha256_cert_fingerprints": [fingerprint],
                    },
                }
            ],
            headers=headers,
        )

    @app.get("/manifest.webmanifest")
    def web_manifest() -> Response:
        return Response(manifest, media_type="application/manifest+json")

    @app.get("/robots.txt")
    def robots() -> PlainTextResponse:
        # Crawlers may look: every page but sign-in needs an account, so there's nothing for them to see.
        return PlainTextResponse("User-agent: *\nAllow: /\n")

    # /health for the uptime check: Google's front end answers any path ending in "z" itself (a 404 that never reaches
    # the app). /healthz stays for Cloud Run's startup probe, which calls the container directly.
    @app.get("/health")
    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    @app.get("/offline", response_class=HTMLResponse)
    def offline(request: Request) -> HTMLResponse:
        return page(request, "offline.html")

    # --- signing in ----------------------------------------------------------------------------------

    def accounts_only() -> Sessions:
        if sessions is None:
            raise HTTPException(404, "sign-in is off in local development")
        return sessions

    @app.get("/signin", response_class=HTMLResponse, response_model=None)
    def signin(request: Request) -> HTMLResponse | RedirectResponse:
        if current_user(auth, request):
            return RedirectResponse("/", 303)
        s = accounts_only()
        # A cookie that no longer signs anyone in: say why they're here. It's left alone (signing in replaces
        # it): during a deploy a new revision may not know an account the old one just made.
        ended = None
        if request.cookies.get(COOKIE):
            ended = "failed" if getattr(request.state, "auth_failed", False) else "ended"
        # After a sign-out that couldn't end the other sessions (post_signout), the screen says so.
        others = request.query_params.get("others") == "kept"
        response = page(
            request, "signin.html", owner_setup=s.accounts.needs_owner, ended=ended, others=others
        )
        if ended == "failed":
            # the service worker clears the kept pages on this screen, except here: the session may still be good
            response.headers["X-Session"] = "unchecked"
        return response

    @app.post("/api/signin", dependencies=[Depends(anyone)])
    def post_signin(body: dict, request: Request) -> Response:
        s = accounts_only()
        username, password = str(body.get("username") or ""), str(body.get("password") or "")
        try:
            if s.accounts.needs_owner:
                acct = s.accounts.create_owner(
                    str(body.get("setup_code") or ""),
                    username,
                    password,
                    ip(request),
                    agree=body.get("agree") is True,
                )
            else:
                acct = s.accounts.sign_in(username, password, ip(request))
        except AccountError as e:
            raise HTTPException(e.status, e.detail) from None
        response = JSONResponse({"ok": True})
        s.set_cookie(response, acct)
        return response

    @app.get("/agree", response_class=HTMLResponse, response_model=None)
    def agree_page(request: Request) -> HTMLResponse | RedirectResponse:
        """The Terms or Privacy Policy changed since this account last accepted them: Accept, or Sign out."""
        s = accounts_only()
        u = current_user(auth, request)
        if u is None:
            return RedirectResponse("/signin", 303)
        if not must_agree(u):
            return RedirectResponse("/", 303)
        return page(request, "agree.html", updated=s.accounts.legal)

    @app.post("/api/agree")
    def post_agree(body: dict, me: Writer) -> dict:
        s = accounts_only()
        if body.get("agree") is not True:
            raise HTTPException(400, [rules.error("terms", rules.TERMS_AGAIN)])
        s.accounts.accept(me.user_id)
        return {"ok": True}

    @app.post("/api/signout")
    def post_signout(me: Writer) -> Response:
        """Ends every session of this account, not just this phone's: sessions are stateless signed tokens, so
        clearing the cookie alone left a copy of it valid for up to 90 days (review 2026-11-21, F6). Costs the
        person's other devices their sessions: they sign in again. This phone is signed out whatever happens: if
        ending the other sessions fails (the users dataset's commit), the cookie still goes and the reply says so."""
        s = accounts_only()
        try:
            s.accounts.sign_out_everywhere(me.user_id)
            everywhere = True
        except Exception as e:  # noqa: BLE001 - Lake.publish's error, whatever it is: reported, never a 500
            log.warning("sign-out: ending the other sessions failed (%s)", type(e).__name__)
            everywhere = False
        response = JSONResponse({"ok": True, "everywhere": everywhere})
        s.clear_cookie(response)
        return response

    @app.post("/api/signout-everywhere")
    def post_signout_everywhere(me: Writer) -> Response:
        s = accounts_only()
        s.accounts.sign_out_everywhere(me.user_id)
        response = JSONResponse({"ok": True})
        s.clear_cookie(response)
        return response

    @app.post("/api/password")
    def post_password(body: dict, me: Writer) -> Response:
        s = accounts_only()
        try:
            acct = s.accounts.change_password(
                me.user_id, str(body.get("current") or ""), str(body.get("new") or "")
            )
        except AccountError as e:
            raise HTTPException(e.status, e.detail) from None
        response = JSONResponse({"ok": True})
        s.set_cookie(response, acct)  # this phone stays signed in; the others don't
        return response

    def coffee_name(bag: Any, coffee_id: str | None, freetext: str | None) -> tuple[str, str]:
        """The serif name and the line under it."""
        c = store.coffee(coffee_id)
        if c:
            facts = ", ".join(x for x in (c.get("origin_country"), c.get("process")) if x)
            return c.get("title") or "", " · ".join(x for x in (c.get("roaster_name"), facts) if x)
        return freetext or (bag and bag.coffee_freetext) or "Unnamed coffee", "Not matched to the catalog"

    # --- invites, joining and resetting --------------------------------------------------------------

    @app.get("/join", response_class=HTMLResponse)
    def join_page(request: Request) -> HTMLResponse:
        # The code is after # in the link, so it never reaches the server or its logs; the page's script reads it.
        accounts_only()
        return page(request, "join.html", in_app=in_app_browser(request.headers.get("user-agent")))

    @app.get("/reset", response_class=HTMLResponse)
    def reset_page(request: Request) -> HTMLResponse:
        accounts_only()
        return page(request, "reset.html", in_app=in_app_browser(request.headers.get("user-agent")))

    # A native submit of a form app.js didn't wire (it failed to load, or threw first). The forms post, so the
    # password never goes in a URL; it is dropped here, unread. The page comes back with a notice and the username
    # as typed, never the password or a code. Nothing is signed in, created or changed.
    async def typed_username(request: Request) -> str:
        try:
            value = (await request.form()).get("username")
        except Exception:  # noqa: BLE001 - not a form: nothing to keep
            return ""
        return value[:64] if isinstance(value, str) else ""

    @app.post("/signin", response_class=HTMLResponse)
    async def signin_unwired(request: Request) -> HTMLResponse:
        s = accounts_only()
        username = await typed_username(request)
        return page(
            request,
            "signin.html",
            400,
            owner_setup=s.accounts.needs_owner,
            unloaded="you’re not signed in yet. Enter your password and sign in again",
            username=username,
        )

    @app.post("/join", response_class=HTMLResponse)
    async def join_unwired(request: Request) -> HTMLResponse:
        accounts_only()
        return page(request, "join.html", 400, in_app=in_app_browser(request.headers.get("user-agent")),
                    unloaded="your account wasn’t created. Fill in the form and create it again", username=await typed_username(request))  # fmt: skip

    @app.post("/reset", response_class=HTMLResponse)
    async def reset_unwired(request: Request) -> HTMLResponse:
        accounts_only()
        return page(request, "reset.html", 400, in_app=in_app_browser(request.headers.get("user-agent")),
                    unloaded="your password wasn’t set. Enter the code and a new password again")  # fmt: skip

    @app.post("/api/invites/check", dependencies=[Depends(anyone)])
    def check_invite(body: dict, request: Request) -> dict:
        s = accounts_only()
        try:
            inv = s.accounts.lookup(str(body.get("code") or ""), ip(request))
        except AccountError as e:
            raise HTTPException(e.status, e.detail) from None
        exp = inv.expires_at.astimezone(tz(request))  # the viewer's day, as on the invite screen
        return {"kind": inv.kind, "expires": f"{exp:%B} {exp.day}"}

    # --- email: sending, recovery and verification (spec §4, §5) ---------------------------------------

    def send_verify(user_id: str, link: tuple[str, str] | None, asked: bool = True) -> None:
        """The verify email. `asked` but no link (the address is verified on another account): wait about as long
        as a send takes instead, so the reply's timing doesn't say so either (review M2)."""
        if not email_on:
            return
        if link:
            address, token = link
            accounts = accounts_only().accounts
            acct = accounts.get(user_id)
            # Apply the same budget on signup, email changes and resends, even after signup closes.
            public = acct is not None and acct.role == "member" and acct.invite_id is None
            now = time.monotonic()
            if public and not accounts.windows.take(
                {"verify:public": (mail.PUBLIC_VERIFY_DAILY_CAP, 86400)}, now
            ):
                mail.log.warning(
                    "email not sent: public verification limit reached",
                    extra={"fields": {"kind": "verify", "user_id": user_id}},
                )
                if asked:
                    mail.pad()
                return
            sent = mail.deliver(
                mailer,
                "verify",
                address,
                user_id,
                link=f"{app_url}/verify#{token}",
                notices_only=bool(acct and acct.role == "owner"),
            )
            if public and not sent:
                accounts.windows.refund("verify:public", now)
        elif asked:
            mail.pad()

    def send_changed(acct: Any) -> None:
        """NIST 800-63B §4.2: account recovery notifies the account's verified address."""
        if not email_on:
            return
        address = accounts_only().accounts.verified_email(acct.user_id)
        if address:
            mail.deliver(mailer, "changed", address, acct.user_id, username=acct.username, app=app_url)

    def send_email_changed(acct: Any, previous: str | None, removed: bool, by_owner: bool = False) -> None:
        """The address that was on the account hears when it's changed or removed (review M3), so a change made
        from a stolen session doesn't go unnoticed."""
        if previous and email_on:
            mail.deliver(mailer, "email_changed", previous, acct.user_id, username=acct.username,
                         removed=removed, by_owner=by_owner)  # fmt: skip

    def send_reset(user_id: str) -> None:
        accounts = accounts_only().accounts
        hit = accounts.reset_link(user_id)
        if hit:
            address, acct, token, issued = hit
            if mail.deliver(mailer, "reset", address, acct.user_id, username=acct.username,
                            link=f"{app_url}/reset#{token}"):  # fmt: skip
                accounts.link_sent(acct.user_id, issued)

    def email_only() -> Sessions:
        s = accounts_only()
        if not email_on:
            raise HTTPException(404, "email isn’t set up on this app")
        return s

    @app.post("/api/join", dependencies=[Depends(anyone)])
    def post_join(body: dict, request: Request) -> Response:
        s = accounts_only()
        public = body.get("signup") == "public" and not body.get("code")
        if public and not site["signup"]:
            raise HTTPException(403, "Registration is closed. Use an invite or sign in.")
        try:
            acct, link = s.accounts.join_sending(
                str(body.get("code") or ""),
                str(body.get("username") or ""),
                str(body.get("password") or ""),
                ip(request),
                agree=body.get("agree") is True,
                email=str(body.get("email") or "") if email_on else "",
                marketing=body.get("marketing") is True,
                public_signup=public,
            )
        except AccountError as e:
            raise HTTPException(e.status, e.detail) from None
        # One reply whether or not a link went (review M2): an address verified on another account gets none.
        send_verify(acct.user_id, link, asked=bool(email_on and str(body.get("email") or "").strip()))
        response = JSONResponse({"ok": True})
        s.set_cookie(response, acct)
        return response

    @app.post("/api/reset", dependencies=[Depends(anyone)])
    def post_reset(body: dict, request: Request) -> Response:
        """An owner's reset link signs in, as it always has. One from email ends on sign-in instead, with the
        username filled in (OWASP Forgot Password: don't sign in automatically)."""
        s = accounts_only()
        try:
            acct, by_email = s.accounts.reset_by(
                str(body.get("code") or ""), str(body.get("password") or ""), ip(request)
            )
        except AccountError as e:
            raise HTTPException(e.status, e.detail) from None
        send_changed(acct)
        if by_email:
            return JSONResponse({"ok": True, "signin": acct.username})
        response = JSONResponse({"ok": True})
        s.set_cookie(response, acct)
        return response

    @app.get("/forgot", response_class=HTMLResponse)
    def forgot_page(request: Request) -> HTMLResponse:
        accounts_only()
        return page(request, "forgot.html", in_app=in_app_browser(request.headers.get("user-agent")))

    @app.post("/forgot", response_class=HTMLResponse)
    async def forgot_unwired(request: Request) -> HTMLResponse:
        """The forgot form submitted natively (app.js didn't wire it): nothing is looked up or sent."""
        accounts_only()
        return page(request, "forgot.html", 400, in_app=in_app_browser(request.headers.get("user-agent")),
                    unloaded="no link was sent. Enter your username or email and send it again")  # fmt: skip

    @app.post("/api/forgot", dependencies=[Depends(anyone)])
    async def post_forgot(body: dict, request: Request) -> dict:
        """A username or an email. One reply for an account with a verified email and for no account at all; an
        account with no verified email is told so on the form (owner decision; see Accounts.forgot). Every answer
        that gets past the limits is held to the same floor (FORGOT_FLOOR), counted from the lookup alone. The
        link's send starts during the floor, while the request still has CPU (review H1), but the reply never waits
        for it (mail.later): however slow or failed the send, the reply's time doesn't change. The floor is an
        async sleep and the work runs in the thread pool, so a burst of requests holds no worker thread while it
        waits (final review N1). An answer refused by a limit comes back at once, with the same words."""
        s = email_only()
        started = time.monotonic()
        who = str(body.get("account") or "")
        if not who.strip():
            raise HTTPException(400, [rules.error("f.required")])
        if "@" in who and rules.check_email(who):  # not an address: says nothing about any account
            raise HTTPException(400, [rules.error("e.syntax") | {"field": "account"}])
        answer, acct = await run_in_threadpool(s.accounts.forgot, who, ip(request))
        if answer == "limited":
            return {"ok": True}
        try:
            if answer == "send" and acct is not None:
                mail.later("reset", acct.user_id, send_reset)  # the reply never waits for the send
        finally:
            await asyncio.sleep(max(0.0, app.state.forgot_floor - (time.monotonic() - started)))
        if answer == "no_email":
            message = None
            if site["signup"] or (acct and acct.role == "member" and acct.invite_id is None):
                message = f"This account has no verified email. Contact {site['support']} for a reset link."
            raise HTTPException(400, [rules.error("f.no_email", message)])
        return {"ok": True}

    @app.get("/verify", response_class=HTMLResponse)
    def verify_page(request: Request) -> HTMLResponse:
        # The token is after # in the link: the page's script posts it, so it never reaches a log.
        accounts_only()
        return page(request, "verify.html", me=current_user(auth, request))

    @app.post("/api/verify", dependencies=[Depends(anyone)])
    def post_verify(body: dict, request: Request) -> dict:
        s = email_only()
        try:
            acct = s.accounts.verify_email(str(body.get("token") or ""), ip(request))
        except AccountError as e:
            raise HTTPException(e.status, e.detail) from None
        # The owner's email is for notices only: the owner resets with the setup code (owner decision, N9).
        return {"ok": True, "notices_only": True} if acct.role == "owner" else {"ok": True}

    @app.post("/api/email")
    def post_email(body: dict, me: Writer) -> dict:
        """Add or change your email, with your current password (review M3). The reply is the same whether or not
        the address is on another account. The previous verified address is told."""
        s = email_only()
        try:
            link, previous = s.accounts.set_email(
                me.user_id, str(body.get("email") or ""), str(body.get("current") or "")
            )
        except AccountError as e:
            raise HTTPException(e.status, e.detail) from None
        send_verify(me.user_id, link)
        send_email_changed(me, previous, removed=False)
        view = s.accounts.email(me.user_id)
        return {"email": view.address if view else None, "verified": bool(view and view.verified)}

    @app.post("/api/email/resend")
    def resend_email(me: Writer) -> dict:
        s = email_only()
        try:
            link = s.accounts.resend_verify(me.user_id)
        except AccountError as e:
            raise HTTPException(e.status, e.detail) from None
        send_verify(me.user_id, link)
        return {"ok": True}

    @app.post("/api/email/remove")
    def remove_email(body: dict, me: Writer) -> dict:
        """Remove your email, with your current password (review M3); the address is told it was removed."""
        s = email_only()
        try:
            previous = s.accounts.remove_email(me.user_id, me.user_id, str(body.get("current") or ""))
        except AccountError as e:
            raise HTTPException(e.status, e.detail) from None
        send_email_changed(me, previous, removed=True)
        return {"ok": True}

    @app.post("/api/people/{user_id}/email/remove")
    def remove_member_email(user_id: str, me: Writer) -> dict:
        """The owner removes a member's email (spec §6). The member's address is told who did it."""
        s = email_only()
        target = s.accounts.get(user_id)
        previous = owner_call(s.accounts.remove_email, me.user_id, user_id)
        if target is not None:
            send_email_changed(target, previous, removed=True, by_owner=True)
        return {"ok": True}

    @app.post("/api/insights")
    def post_insights(body: dict, me: Writer) -> dict:
        """ "Include my shots in roaster insights" (privacy policy). Not tied to email: every member has it."""
        s = accounts_only()
        if not isinstance(body.get("insights"), bool):
            raise HTTPException(422, "insights must be true or false")
        s.accounts.set_insights(me.user_id, body["insights"])
        return {"insights": body["insights"]}

    @app.post("/api/marketing")
    def post_marketing(body: dict, me: Writer) -> dict:
        s = email_only()
        if not isinstance(body.get("marketing"), bool):
            raise HTTPException(422, "marketing must be true or false")
        s.accounts.set_marketing(me.user_id, body["marketing"])
        return {"marketing": body["marketing"]}

    @app.get("/invite", response_class=HTMLResponse)
    def invite_page(request: Request, me: Me) -> HTMLResponse:
        s = accounts_only()
        if me.role != "owner":
            raise HTTPException(404, "not found")
        z = tz(request)
        mine = counts_by_user()
        return page(
            request,
            "invite.html",
            me=me,
            people=[a for a in s.accounts.people() if a.role != "owner"],
            log=s.accounts.invite_log(),
            shots_of=lambda uid: mine.get(uid, 0),
            email_of=s.accounts.email if email_on else (lambda uid: None),
            date=lambda d: f"{d.astimezone(z):%A, %B} {d.astimezone(z).day}",
            short=lambda d: f"{d.astimezone(z):%b} {d.astimezone(z).day}",
        )

    def counts_by_user() -> dict[str, int]:
        out: dict[str, int] = {}
        for r in list(store.shots.values()):  # a copy: another request may add a shot meanwhile
            if not r.deleted:
                out[r.item.user_id] = out.get(r.item.user_id, 0) + 1
        return out

    def owner_call(fn: Any, *args: Any) -> Any:
        try:
            return fn(*args)
        except AccountError as e:
            raise HTTPException(e.status, e.detail) from None

    def code_reply(request: Request, inv: Any, code: str) -> dict:
        z = tz(request)
        e = inv.expires_at.astimezone(z)
        return {
            "invite_id": inv.invite_id,
            "kind": inv.kind,
            "code": code,
            "expires": f"{e:%A, %B} {e.day}",
            "for_label": inv.for_label,
        }

    @app.post("/api/invites")
    def post_invite(body: dict, request: Request, me: Writer) -> dict:
        s = accounts_only()
        kind = "reset" if body.get("kind") == "reset" else "join"
        inv, code = owner_call(
            s.accounts.invite, me.user_id, kind, body.get("for_user_id"), body.get("for_label")
        )
        return code_reply(request, inv, code)

    @app.post("/api/invites/{invite_id}/label")
    def label_invite(invite_id: str, body: dict, me: Writer) -> dict:
        inv = owner_call(accounts_only().accounts.set_label, me.user_id, invite_id, body.get("for_label"))
        return {"invite_id": inv.invite_id, "for_label": inv.for_label}

    @app.post("/api/invites/{invite_id}/renew")
    def renew_invite(invite_id: str, request: Request, me: Writer) -> dict:
        inv, code = owner_call(accounts_only().accounts.renew, me.user_id, invite_id)
        return code_reply(request, inv, code)

    @app.post("/api/invites/{invite_id}/revoke")
    def revoke_invite(invite_id: str, me: Writer) -> dict:
        owner_call(accounts_only().accounts.revoke, me.user_id, invite_id)
        return {"ok": True}

    @app.post("/api/people/{user_id}")
    def set_person(user_id: str, body: dict, me: Writer) -> dict:
        acct = owner_call(
            accounts_only().accounts.set_disabled, me.user_id, user_id, bool(body.get("disabled"))
        )
        return {"user_id": acct.user_id, "disabled": acct.disabled}

    # --- screens -------------------------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def today(request: Request, me: Me) -> HTMLResponse:
        p = store.prefill(me.user_id, bag_id=request.cookies.get("selected_bag"))
        bag, last = p["bag"], p["last"]
        nudge = (
            email_on
            and sessions is not None
            and not request.cookies.get(NUDGE_COOKIE)
            and not sessions.accounts.contacts.get(me.user_id)
            and me.role != "owner"  # the owner resets with the setup code, not by email (N9)
        )
        if not bag and not last:
            return page(
                request, "first_run.html", me=me, grinder=p["grinder"], basket=p["basket"], nudge=nudge
            )
        name, facts = coffee_name(bag, p["coffee_id"], p["coffee_freetext"])
        pulled = store.bag_shots(me.user_id, bag, last)
        z = tz(request)
        prev = pulled[-2] if len(pulled) > 1 else None
        return page(
            request,
            "today.html",
            open_bags=[b for b in store.bags_of(me.user_id) if not b.finished_on],
            p=p,
            name=name,
            facts=facts,
            shots=pulled,
            earlier=list(reversed(pulled[:-1]))[:3],
            target=views.target_svg(pulled) if pulled else "",
            summary=views.summary(pulled[-1], prev, z) if pulled else "",
            me=me,
            nudge=nudge,
            grinder_of=lambda s: store.gear(me.user_id, s.grinder_id),
            days_off=(datetime.now(z).date() - bag.roast_date).days if bag and bag.roast_date else None,
            day=lambda d: views.day(d, z),
            clock=lambda d: views.clock(d, z),
            # "7:06" today, "Sun 14:04" on an earlier day
            when=lambda d: (
                views.clock(d, z) if d.astimezone(z).date() == datetime.now(z).date() else views.day(d, z)
            ),
        )

    @app.get("/bags/switch", response_class=HTMLResponse)
    def switch_bag(request: Request, me: Me) -> HTMLResponse:
        bags = [b for b in store.bags_of(me.user_id) if not b.finished_on]
        selected = store.prefill(me.user_id, bag_id=request.cookies.get("selected_bag"))["bag"]
        lines = [bag_line(b, []) for b in bags]
        return page(request, "switch_bag.html", me=me, lines=lines, selected=selected)

    @app.get("/bag/{bag_id}/use")
    def use_bag_page(bag_id: str, me: Me) -> RedirectResponse:
        """No longer selects anything (a GET mustn't change state: review 2026-11-21, F10): a link followed without
        the app's script, or after its POST failed, lands on Switch coffee."""
        return RedirectResponse("/bags/switch", status_code=303)

    @app.post("/bag/{bag_id}/use")
    def use_bag(request: Request, bag_id: str, me: Writer, next: str = "today") -> RedirectResponse:
        """Selects an open bag for this phone (the selected_bag cookie), through the same-origin check of every
        write."""
        bag = store.bag(me.user_id, bag_id)
        if not bag or bag.finished_on:
            raise HTTPException(404, "no such open bag")
        response = RedirectResponse("/log" if next == "log" else "/", status_code=303)
        response.set_cookie(
            "selected_bag",
            bag.bag_id,
            max_age=365 * 24 * 3600,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
        )
        return response

    @app.get("/log", response_class=HTMLResponse, response_model=None)
    def log_shot(
        request: Request,
        me: Me,
        grinder: str | None = None,
        basket: str | None = None,
        machine: str | None = None,
        correct: str | None = None,
        bag: str | None = None,
    ) -> HTMLResponse | RedirectResponse:
        fixing = fixing_bag = None
        if (
            correct
        ):  # Correct: the same form, filled from that shot, saved under its id (a new record, latest wins)
            try:
                fixing = store.shot(me.user_id, correct)
            except NotFound:
                raise HTTPException(404, "no such shot") from None
            grinder, basket, machine = fixing.grinder_id, fixing.basket_id, fixing.machine_id
        p = store.prefill(me.user_id, grinder, basket, machine, request.cookies.get("selected_bag"))
        if not p["grinder"] or not p["basket"]:
            return RedirectResponse("/setup", 303)
        if not p["bag"] and not p["last"]:
            return RedirectResponse("/bag/new", 303)
        name, _ = coffee_name(p["bag"], p["coffee_id"], p["coffee_freetext"])
        if fixing:
            # The shot's own gear, even retired; prefill would swap in the current defaults.
            for kind, gid in (
                ("grinder", fixing.grinder_id),
                ("basket", fixing.basket_id),
                ("machine", fixing.machine_id),
            ):
                p[kind] = store.gear(me.user_id, gid) or (p[kind] if kind != "machine" else None)
        g = p["grinder"]
        form = {
            "bag_id": p["bag"] and p["bag"].bag_id,
            "coffee_id": p["coffee_id"],
            "coffee_freetext": p["coffee_freetext"],
            "grinder_id": g.equipment_id,
            "basket_id": p["basket"].equipment_id,
            "machine_id": p["machine"] and p["machine"].equipment_id,
            "dose_g": p["dose_g"],
            "yield_g": p["yield_g"],
            "grinder_setting": p["grinder_setting"],
            "water_temp_c": p["water_temp_c"],
            "brew_method": p["brew_method"],
            "is_milk_drink": p["is_milk_drink"],
            "last_time_s": p["last_time_s"],
            "same_as_last": p["same_as_last"],
            "grind": {"min": g.scale_min, "max": g.scale_max, "step": g.scale_step},
        }
        if fixing:
            form |= {
                "bag_id": fixing.bag_id,
                "coffee_id": fixing.coffee_id,
                "coffee_freetext": fixing.coffee_freetext,
                "dose_g": fixing.dose_g,
                "yield_g": fixing.yield_g,
                "grinder_setting": fixing.grinder_setting,
                "water_temp_c": fixing.water_temp_c,
                "brew_method": fixing.brew_method,
                "is_milk_drink": fixing.is_milk_drink,
                "grinder_id": fixing.grinder_id,
                "basket_id": fixing.basket_id,
                "machine_id": fixing.machine_id,
                "correct": {
                    "shot_id": fixing.shot_id,
                    "brewed_at": fixing.brewed_at.isoformat(),
                    "time_s": fixing.time_s,
                    "taste": fixing.taste,
                    "rating": fixing.rating,
                    "notes": fixing.notes,
                },
            }
            fixing_bag = store.bag(me.user_id, fixing.bag_id)
            name, _ = coffee_name(fixing_bag, fixing.coffee_id, fixing.coffee_freetext)
            if bag and bag != fixing.bag_id:  # moved to another bag: its coffee follows the bag
                fixing_bag = store.bag(me.user_id, bag)
                if fixing_bag is None:
                    raise HTTPException(404, "no such bag")
                form |= {
                    "bag_id": bag,
                    "coffee_id": fixing_bag.coffee_id,
                    "coffee_freetext": fixing_bag.coffee_freetext,
                }
                name, _ = coffee_name(fixing_bag, fixing_bag.coffee_id, fixing_bag.coffee_freetext)
        z = tz(request)
        when = f"{views.date(fixing.brewed_at, z)}, {views.clock(fixing.brewed_at, z)}" if fixing else None
        # A shot can move to an open bag or one finished lately: the shot was often pulled before it ran out.
        recent = datetime.now(z).date() - timedelta(days=RECENTLY_FINISHED_DAYS)
        return page(
            request, "log.html", me=me, p=p, name=name, form=form, fixing=fixing, fixing_when=when,
            fixing_bag=fixing_bag,
            bag_lines=[
                bag_line(b, [])
                for b in store.bags_of(me.user_id)
                if not b.finished_on
                or b.finished_on >= recent
                or b.bag_id in (fixing.bag_id, fixing_bag and fixing_bag.bag_id)
            ]
            if fixing
            else [],
        )  # fmt: skip

    @app.get("/saved/{shot_id}", response_class=HTMLResponse)
    def saved(request: Request, shot_id: str, me: Me, new: bool = False) -> HTMLResponse:
        try:
            shot = store.shot(me.user_id, shot_id)
        except NotFound:
            raise HTTPException(404, "no such shot") from None
        bag = store.bag(me.user_id, shot.bag_id)
        pulled = [s for s in store.bag_shots(me.user_id, bag, shot) if s.brewed_at <= shot.brewed_at]
        prev = pulled[-2] if len(pulled) > 1 else None
        name, _ = coffee_name(bag, shot.coffee_id, shot.coffee_freetext)
        z = tz(request)
        return page(
            request,
            "saved.html",
            me=me,
            shot=shot,
            name=name,
            new=new,
            grinder=store.gear(me.user_id, shot.grinder_id),
            target=views.target_svg(pulled, 196),
            sequence=views.sequence(pulled),
            summary=views.summary(shot, prev, z),
            has_prev=prev is not None,
            clock=views.clock(shot.brewed_at, z),
        )

    # --- coffees, history, one coffee, one shot -------------------------------------------------------

    def bag_line(bag: Any, shots_: list) -> dict:
        name, facts = coffee_name(bag, bag.coffee_id, bag.coffee_freetext)
        best = store.best(shots_)
        return {"bag": bag, "name": name, "facts": facts, "shots": shots_, "best": best}

    @app.get("/coffees", response_class=HTMLResponse)
    def coffees(request: Request, me: Me) -> HTMLResponse:
        mine = store.shots_of(me.user_id)
        per_bag: dict[str | None, list] = {}
        for s in mine:
            per_bag.setdefault(s.bag_id, []).append(s)
        lines = [bag_line(b, per_bag.get(b.bag_id, [])) for b in store.bags_of(me.user_id)]
        z = tz(request)
        return page(request, "coffees.html", me=me, lines=lines, loose=[s for s in mine if not s.bag_id],
                    date=lambda d: views.date(d, z))  # fmt: skip

    @app.get("/history", response_class=HTMLResponse)
    def history(request: Request, me: Me) -> HTMLResponse:
        """Every shot, newest first, grouped by bag."""
        mine = store.shots_of(me.user_id)
        by_key: dict[str, dict] = {}  # insertion order: the group whose newest shot is newest comes first
        for sh in reversed(mine):
            key = sh.bag_id or coffee_key(sh)
            if key not in by_key:
                bag = store.bag(me.user_id, sh.bag_id)
                name, _ = coffee_name(bag, sh.coffee_id, sh.coffee_freetext)
                by_key[key] = {"key": key, "bag": bag, "name": name, "shots": []}
            by_key[key]["shots"].append(sh)
        groups = list(by_key.values())
        z = tz(request)
        return page(request, "history.html", me=me, groups=groups, day=lambda d: views.day(d, z))

    @app.get("/coffee/{bag_id}", response_class=HTMLResponse)
    def coffee_page(request: Request, bag_id: str, me: Me) -> HTMLResponse:
        bag = store.bag(me.user_id, bag_id)
        if bag is None:
            raise HTTPException(404, "no such bag")
        everything = store.coffee_shots(me.user_id, bag)
        this_bag = [s for s in everything if s.bag_id == bag.bag_id]
        # Numbered in the order they were opened, which doesn't change as you switch between them.
        siblings = sorted(
            (b for b in store.bags_of(me.user_id) if coffee_key(b) == coffee_key(bag)),
            key=lambda b: (b.opened_on or date.min, b.bag_id),
        )
        name, facts = coffee_name(bag, bag.coffee_id, bag.coffee_freetext)
        if c := store.coffee(bag.coffee_id):
            facts = c.get("roaster_name") or ""  # the origin is under From the catalog
        z = tz(request)
        return page(
            request,
            "coffee.html",
            me=me,
            bag=bag,
            name=name,
            facts=facts,
            catalog=describe(bag.coffee_id),
            raw=store.coffee(bag.coffee_id) or {},
            best=store.best(everything),
            chart=views.target_svg(
                everything, 196, label="Every shot of this coffee by time and ratio", sequence=False
            )
            if everything
            else "",
            n_all=len(everything),
            tastes={s.taste or "none" for s in everything},  # the key shows only the marks on the chart
            shots=list(reversed(this_bag)),
            siblings=siblings,
            index=next((i for i, b in enumerate(siblings, 1) if b.bag_id == bag.bag_id), 1),
            grinder_of=lambda s: store.gear(me.user_id, s.grinder_id),
            days_off=((bag.finished_on or datetime.now(z).date()) - bag.roast_date).days
            if bag.roast_date
            else None,
            day=lambda d: views.day(d, z),
            date=lambda d: views.date(d, z),
        )

    @app.get("/shot/{shot_id}", response_class=HTMLResponse)
    def shot_page(
        request: Request, shot_id: str, me: Me, from_: str = Query("", alias="from")
    ) -> HTMLResponse:
        try:
            shot = store.shot(me.user_id, shot_id)
        except NotFound:
            raise HTTPException(404, "no such shot") from None
        bag = store.bag(me.user_id, shot.bag_id)
        name, _ = coffee_name(bag, shot.coffee_id, shot.coffee_freetext)
        z = tz(request)
        # Back to where it was opened from: Today, History, else the bag's coffee page; the tab it sits under.
        if from_ == "today":
            back, tab = ("/", "Today"), "today"
        elif from_ == "history" or not bag:
            back, tab = ("/history", "History"), "coffees"
        else:
            back, tab = (f"/coffee/{bag.bag_id}", name), "coffees"
        return page(request, "shot.html", me=me, shot=shot, bag=bag, name=name, back=back, tab=tab, grinder=store.gear(me.user_id, shot.grinder_id),
                    basket=store.gear(me.user_id, shot.basket_id), machine=store.gear(me.user_id, shot.machine_id),
                    when=f"{views.date(shot.brewed_at, z)}, {views.clock(shot.brewed_at, z)}")  # fmt: skip

    # The most recently viewed photos (least recently used out first), and ids recently found missing, so a bad id
    # or a long list of thumbnails doesn't mean a remote read per request.
    photo_cache: OrderedDict[str, tuple[str, bytes]] = OrderedDict()
    photo_misses: OrderedDict[str, float] = OrderedDict()

    @app.get("/photos/{photo_id}")
    async def photo(photo_id: str, me: Me) -> Response:
        """A bag photo, to its owner only. Never stored by the browser or anything between it and the app."""
        if not SAFE_ID.fullmatch(photo_id):
            raise HTTPException(404, "not found")
        hit = photo_cache.get(photo_id)
        if hit is None:
            if time.monotonic() - photo_misses.get(photo_id, -PHOTO_MISS_TTL) < PHOTO_MISS_TTL:
                raise HTTPException(404, "not found")
            hit = await run_in_threadpool(photos.load, photo_lake, photo_id)
            if hit is None:
                photo_misses[photo_id] = time.monotonic()
                if len(photo_misses) > 1024:
                    photo_misses.popitem(last=False)
                raise HTTPException(404, "not found")
            photo_cache[photo_id] = hit
            if len(photo_cache) > 32:
                photo_cache.popitem(last=False)
        photo_cache.move_to_end(photo_id)
        if hit[0] != me.user_id:
            raise HTTPException(404, "not found")
        return Response(hit[1], media_type="image/jpeg", headers={"Cache-Control": web.PRIVATE})

    def counts(user_id: str) -> dict[str, int]:
        return gear_counts(store.shots_of(user_id))

    def setup_page(request: Request, me: User, unloaded: str = "") -> HTMLResponse:
        return page(
            request,
            "setup.html",
            400 if unloaded else 200,
            me=me,
            auth_name=getattr(auth, "name", ""),
            email=sessions.accounts.email(me.user_id) if email_on and sessions else None,
            marketing=sessions.accounts.marketing(me.user_id) if email_on and sessions else None,
            insights=sessions.accounts.insights(me.user_id) if sessions else True,
            gear={k: store.equipment_of(me.user_id, k) for k in ("grinder", "machine", "basket")},
            counts=counts(me.user_id),
            unloaded=unloaded,
        )

    @app.get("/setup", response_class=HTMLResponse)
    def setup(request: Request, me: Me) -> HTMLResponse:
        return setup_page(request, me)

    @app.post("/setup", response_class=HTMLResponse)
    def setup_unwired(request: Request, me: Me, form: str = "") -> HTMLResponse:
        """Change password's form, or the email forms (?form=email), unwired (see signin_unwired): what was typed,
        passwords included, is dropped, unread."""
        if form == "email":
            return setup_page(
                request, me, unloaded="your email wasn’t changed. Enter it and your password again"
            )
        return setup_page(
            request, me, unloaded="your password wasn’t changed. Enter both passwords and change it again"
        )

    @app.get("/setup/gear/{equipment_id}", response_class=HTMLResponse)
    def gear_page(
        request: Request, equipment_id: str, me: Me, kind: str = "grinder", next: str = "/setup"
    ) -> HTMLResponse:
        """Add (`new`) or change one grinder, machine or basket; saving returns to `next`, the screen it was
        opened from (Setup, first run, the gear picker on Log shot)."""
        back = views.back_to(next)
        item = None if equipment_id == "new" else store.gear(me.user_id, equipment_id)
        if equipment_id != "new" and item is None:
            raise HTTPException(404, "no such equipment")
        if kind not in ("grinder", "machine", "basket"):
            kind = "grinder"
        kind = item.kind if item else kind
        others = [
            e for e in store.equipment_of(me.user_id, kind) if not item or e.equipment_id != item.equipment_id
        ]
        return page(request, "gear.html", me=me, item=item, kind=kind, others=others, back=back,
                    shots=counts(me.user_id).get(equipment_id, 0))  # fmt: skip

    @app.get("/log/gear", response_class=HTMLResponse)
    def pick_gear(
        request: Request,
        me: Me,
        grinder: str | None = None,
        basket: str | None = None,
        machine: str | None = None,
    ) -> HTMLResponse:
        """The chip on Log shot: which grinder, machine and basket this shot is on."""
        p = store.prefill(me.user_id, grinder, basket, machine, request.cookies.get("selected_bag"))
        return page(
            request,
            "pick_gear.html",
            me=me,
            grinders=store.equipment_of(me.user_id, "grinder"),
            baskets=store.equipment_of(me.user_id, "basket"),
            machines=store.equipment_of(me.user_id, "machine"),
            grinder=p["grinder"],
            basket=p["basket"],
            machine=p["machine"],
            here=request.url.path
            + (f"?{request.url.query}" if request.url.query else ""),  # gear added here returns here
        )

    @app.get("/bag/{bag_id}/edit", response_class=HTMLResponse)
    def edit_bag(request: Request, bag_id: str, me: Me, from_: str = Query("", alias="from")) -> HTMLResponse:
        """Change a saved bag: coffee, roast date, weight, finished. Saved as a new record under the same id."""
        bag = store.bag(me.user_id, bag_id)
        if bag is None:
            raise HTTPException(404, "no such bag")
        name, _ = coffee_name(bag, bag.coffee_id, bag.coffee_freetext)
        back = ("/", "Today") if from_ == "today" else (f"/coffee/{bag.bag_id}", name)
        record = bag.model_dump(mode="json", exclude={"user_id"})
        return page(request, "bag_edit.html", me=me, bag=bag, name=name, back=back, record=record)

    @app.get("/bag/new", response_class=HTMLResponse)
    def new_bag(request: Request, me: Me) -> HTMLResponse:
        return page(request, "bag.html", me=me, reading=labels_client is not None or labels.available())

    # --- writes --------------------------------------------------------------------------------------

    def run(fn: Any, *args: Any) -> Any:
        try:
            return fn(*args)
        except ValidationError as e:
            raise HTTPException(422, [err["msg"] for err in e.errors()]) from None
        except NotFound:
            raise HTTPException(404, "not found") from None
        except Invalid as e:
            raise HTTPException(422, str(e)) from None
        except Unavailable as e:
            raise HTTPException(503, str(e)) from None
        except NotInTest:
            raise HTTPException(
                409, "Your test answers were deleted. Join the “Your next bag” test again to take part."
            ) from None

    @app.post("/api/shots")
    def post_shot(body: dict, me: OutboxWriter) -> dict:
        shot, written = run(store.save_shot, me.user_id, body)
        return {"shot_id": shot.shot_id, "written": written}

    @app.post("/api/shots/{shot_id}/retract")
    def retract(shot_id: str, me: OutboxWriter) -> dict:
        return {"shot_id": shot_id, "written": run(store.retract_shot, me.user_id, shot_id)}

    @app.post("/api/shots/{shot_id}/restore")
    def restore(shot_id: str, me: OutboxWriter) -> dict:
        return {"shot_id": shot_id, "written": run(store.restore_shot, me.user_id, shot_id)}

    @app.post("/api/equipment")
    def post_equipment(body: dict, me: OutboxWriter) -> dict:
        return {"equipment_id": run(store.save_equipment, me.user_id, body).equipment_id}

    # --- the "Your next bag" recommendation test: coffee ratings and answers to the picks -----------------------

    rec_windows = Windows()
    if sessions is not None:  # erasures live in the users dataset, beside the consents they're compared with
        store.use_erasures(Erasures(sessions.accounts.lake), sessions.accounts.experiment_since)

    def in_test(me: User) -> None:
        """Ratings and answers are kept only for members who joined the test (an `experiment` consent). Without
        accounts (local development) there's no one else to ask."""
        if sessions is not None and not sessions.accounts.experiment(me.user_id):
            raise HTTPException(409, "Join the “Your next bag” test first. Nothing was saved.")

    def counted(me: User, fn: Any, *args: Any) -> tuple[Any, bool]:
        """Run a write under the per-account limit. Over it: 429, which the phone's outbox keeps and sends again.
        A refusal (4xx) counts, so made-up coffees can't cost unlimited catalog reads; a resend that wrote nothing
        and our own failures (5xx, try again) don't."""
        key, at = f"recs:{me.user_id}", time.monotonic()
        if not rec_windows.take({key: (RECS_PER_HOUR, 3600)}, at):
            raise HTTPException(
                429, "Too many saves for now. They’re kept on this phone and sent again later."
            )
        try:
            item, written = run(fn, me.user_id, *args)
        except HTTPException as e:
            if e.status_code >= 500:
                rec_windows.refund(key, at)
            raise
        except BaseException:
            rec_windows.refund(key, at)
            raise
        if not written:
            rec_windows.refund(key, at)
        return item, written

    @app.post("/api/experiment")
    def post_experiment(body: dict, me: Writer) -> dict:
        """Join or leave the test. Leaving stops new ratings and answers; deleting them is a deletion request."""
        s = accounts_only()
        if not isinstance(body.get("experiment"), bool):
            raise HTTPException(422, "experiment must be true or false")
        # A joining after an erasure is recorded after it; leaving needs no read, so it never waits on one (S9).
        erased = run(store.erased_at, me.user_id) if body["experiment"] else None
        s.accounts.set_experiment(me.user_id, body["experiment"], after=erased)
        return {"experiment": body["experiment"]}

    @app.post("/api/ratings")
    def post_rating(body: dict, me: OutboxWriter) -> dict:
        in_test(me)
        rating, written = counted(me, store.save_rating, body)
        return {"rating_id": rating.rating_id, "written": written}

    @app.post("/api/ratings/{rating_id}/retract")
    def retract_rating(rating_id: str, me: OutboxWriter) -> dict:
        # Undo works after leaving the test too: it only takes a rating back.
        return {"rating_id": rating_id, "written": run(store.retract_rating, me.user_id, rating_id)}

    @app.post("/api/rec-responses")
    def post_rec_response(body: dict, me: OutboxWriter) -> dict:
        in_test(me)
        item, written = counted(me, store.save_rec_response, body)
        return {"slate_id": item.slate_id, "coffee_id": item.coffee_id, "written": written}

    photo_lake = photos_lake or Lake.photos()
    # (user, date) -> label reads; in memory, so a restart resets it
    reads_today: OrderedDict[tuple[str, str], int] = OrderedDict()
    # photo_id -> (user, matched coffee_id, score, raw read, roast date): in memory, for the offline hand-off
    photo_reads: OrderedDict[str, tuple[str, str | None, int | None, str | None, str | None]] = OrderedDict()
    last_reply: OrderedDict[str, tuple[str, dict]] = (
        OrderedDict()
    )  # photo_id -> (owner, reply): a resend isn't read twice
    app.state.photo_maps = {"reads_today": reads_today, "photo_reads": photo_reads, "last_reply": last_reply}
    # One upload of a photo at a time: two copies in flight together (the outbox resending one still on its way)
    # would both miss last_reply and pay for two reads. The second waits, then gets the first's reply. A photo's
    # lock goes once no upload of it is in flight, whichever way the last one ended (reply, limit, 409, error).
    reading: dict[str, tuple[asyncio.Lock, int]] = {}  # photo_id -> (lock, uploads holding or waiting on it)
    app.state.photo_locks = reading

    @contextlib.asynccontextmanager
    async def one_at_a_time(photo_id: str) -> AsyncIterator[None]:
        lock, n = reading.get(photo_id) or (asyncio.Lock(), 0)
        reading[photo_id] = (lock, n + 1)
        try:
            async with lock:
                yield
        finally:
            lock, n = reading[photo_id]
            if n == 1:
                del reading[photo_id]
            else:
                reading[photo_id] = (lock, n - 1)

    def describe(coffee_id: str | None) -> dict | None:
        c = store.coffee(coffee_id)
        if not c:
            return None
        notes = c.get("tasting_notes")
        # "Ethiopia, washed": the process rides along with a place, never stands in for one (a catalog row with no
        # country showed "Origin: honey").
        place = [x for x in (c.get("origin_country"), c.get("origin_region")) if x]
        return {
            "coffee_id": coffee_id,
            "title": c.get("title"),
            "roaster": " · ".join(x for x in (c.get("roaster_name"), c.get("roaster_state")) if x),
            "origin": ", ".join(place + [c["process"]] if place and c.get("process") else place),
            "past": c.get("catalog_status") == "archived",  # no longer listed by the roaster
            "notes": ", ".join(str(n) for n in notes) if notes is not None and len(notes) else None,
            "price": f"${c['price_per_100g']:.2f} / 100 g" if c.get("price_per_100g") else None,
            "in_stock": c.get("in_stock"),
        }

    @app.get("/api/coffees/search")
    def search_coffees(me: Me, q: str = Query("", max_length=120)) -> dict:
        """Offer catalog candidates for an explicit choice; never silently change a bag's match."""
        query = q.strip()
        if len(query) < 2:
            return {"coffees": []}
        unavailable = "The catalog isn’t available right now. Try again shortly."
        try:
            candidates = shots.search_catalog(query, limit=12, lake=lake)
        except RuntimeError:
            raise HTTPException(503, unavailable) from None
        coffees = [describe(m["coffee_id"]) for m in candidates]
        if None in coffees:  # in the catalog's index, but its facts couldn't be read
            raise HTTPException(503, unavailable)
        return {"coffees": coffees}

    @app.post("/api/photos/{photo_id}")
    async def post_photo(photo_id: str, request: Request, me: OutboxWriter) -> dict:
        """A bag photo: checked, re-encoded without metadata, saved, then read by Claude and matched in Python.
        Reading needs ANTHROPIC_API_KEY and is capped per account per day; without either, the person types it."""
        if not SAFE_ID.fullmatch(photo_id):
            raise HTTPException(422, "bad photo id")
        if request.headers.get("content-type", "").split(";")[0] not in (
            "image/jpeg",
            "image/png",
            "image/webp",
        ):
            raise HTTPException(415, "Send the photo as JPEG, PNG or WebP.")
        try:
            # Decoding, resizing and encoding take a moment of CPU: off the event loop, like the save and the read.
            photo = await run_in_threadpool(photos.normalize, await request.body())
        except photos.BadPhoto as e:
            raise HTTPException(422, str(e)) from None
        async with one_at_a_time(photo_id):
            if photo_id in last_reply:  # a resend from the outbox: the same reply, without a second read
                owner, reply = last_reply[photo_id]
                if owner != me.user_id:
                    raise HTTPException(409, "That photo id is taken.")
                last_reply.move_to_end(photo_id)
                return reply
            key = (me.user_id, datetime.now(UTC).date().isoformat())
            if reads_today.get(key, 0) >= READS_PER_DAY:
                # Past the day's reads the photo isn't kept either, so uploads can't fill the dataset.
                return {"photo_id": None, "status": "limit", "label": None, "raw": None}
            bounded_put(reads_today, key, reads_today.get(key, 0) + 1, READ_COUNTS_KEPT)
            # The dataset commit (which can retry for a while) and the label read run side by side.
            saved, result = await asyncio.gather(
                run_in_threadpool(photos.save, photo_lake, photo_id, me.user_id, photo),
                run_in_threadpool(labels.read, photo.jpeg, None, labels_client),
            )
            if (
                saved is False
                and (await run_in_threadpool(photos.load, photo_lake, photo_id) or ("",))[0] != me.user_id
            ):
                raise HTTPException(409, "That photo id is taken.")  # someone else's, from before a restart
            photo_misses.pop(photo_id, None)
            out: dict[str, Any] = {
                "photo_id": photo_id,
                "status": result.status,
                "label": result.label,
                "raw": result.raw,
            }
            if result.status == "read" and result.label:
                out |= await run_in_threadpool(matched, result)
                # Kept so a bag that cites this photo can use the read, whichever of the two reaches the server first
                # (offline, the photo and the bag wait in the outbox together).
                coffee_id = (out["match"] or {}).get("coffee_id")
                kept = (me.user_id, coffee_id, out["score"], result.raw, out["roast_date"])
                bounded_put(photo_reads, photo_id, kept, PHOTO_READS_KEPT)
                await run_in_threadpool(apply_read, me.user_id, photo_id)
            bounded_put(last_reply, photo_id, (me.user_id, out), REPLIES_KEPT)
            return out

    def apply_read(user_id: str, photo_id: str) -> None:
        """A bag saved before its photo was read (typed while offline) takes the read's match, if there was one
        and the typed text matched nothing."""
        hit = photo_reads.get(photo_id)
        if not hit or hit[0] != user_id or not hit[1]:
            return
        with contextlib.suppress(KeyError):  # another request may have dropped it since the read above
            photo_reads.move_to_end(photo_id)  # used: last to go
        for bag in store.bags_of(user_id):
            if bag.photo_id == photo_id and not bag.coffee_id:
                update = {"coffee_id": hit[1], "match_score": hit[2], "read_json": bag.read_json or hit[3]}
                if not bag.roast_date and hit[4]:
                    update["roast_date"] = hit[4]
                store.save_bag(user_id, bag.model_dump(exclude={"user_id"}) | update)

    def matched(result: labels.Read) -> dict[str, Any]:
        """The catalog match for a read label, described for the screen."""
        label = result.label or {}
        coffee_id, candidates = shots.match_bag(label.get("roaster"), label.get("coffee"), lake)
        described = [(describe(m["coffee_id"]), m["score"]) for m in candidates]  # ties: sold now first
        roast = result.roast_date()
        return {
            "match": describe(coffee_id),
            "score": candidates[0]["score"] if coffee_id and candidates else None,
            "candidates": [d | {"score": score} for d, score in described if d],
            "roast_date": roast.isoformat() if roast else None,
        }

    @app.post("/api/bags")
    def post_bag(body: dict, me: OutboxWriter) -> dict:
        # Only a bag typed before its photo was read (offline) takes the photo's match. A bag typed after seeing the
        # read chose not to use it, and keeps what was typed (#20-1).
        pending = bool(body.pop("read_pending", False))
        bag, matches = run(store.save_bag, me.user_id, body)
        if pending and bag.photo_id and not bag.coffee_id:
            apply_read(me.user_id, bag.photo_id)  # the photo got here first and was read
            bag = store.bag(me.user_id, bag.bag_id) or bag
        return {"bag_id": bag.bag_id, "coffee_id": bag.coffee_id, "matches": matches}

    # Cold starts (spec §10): how long from this module's import to a built app, the lake and the accounts read.
    logs.event("ready", seconds=round(time.monotonic() - STARTED, 2))
    return app


def __getattr__(name: str) -> FastAPI:
    # `uvicorn app.main:app` builds the app on first use, so importing this module (tests) has no side effects.
    if name == "app":
        if logs.wanted():
            logs.setup()
        globals()["app"] = a = create_app()
        return a
    raise AttributeError(name)
