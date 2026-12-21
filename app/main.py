import os
import threading
from contextlib import asynccontextmanager
from datetime import UTC
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from . import cloud, ingest, store
from .calendar import snapshot
from .topics import TOPICS, valid_topic


@asynccontextmanager
async def lifecycle(app):
    store.init()
    cloud.initialize()
    if not cloud.enabled():
        yield
        return
    stop = threading.Event()
    worker = threading.Thread(target=cloud.serve, args=(stop,), daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        cloud.WAKE.set()
        worker.join(3)


app = FastAPI(lifespan=lifecycle, docs_url=None, redoc_url=None, openapi_url=None)


def demo_enabled():
    return os.getenv("ALLOW_DEMO") == "1"


def secure():
    return os.getenv("LOCAL_HTTP") != "1"


@app.middleware("http")
async def privacy(request: Request, call_next):
    if request.method not in ("GET", "HEAD") and (
        request.headers.get("x-companion") != "1"
        or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
        or request.headers.get("content-type", "").split(";")[0] != "application/json"
    ):
        return Response(status_code=403)
    if request.method not in ("GET", "HEAD"):
        size = request.headers.get("content-length", "0" if request.method == "DELETE" else "")
        if not size.isdigit() or len(size) > 6 or int(size) > 524288:
            return Response(status_code=413)
    response = await call_next(request)
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex",
        }
    )
    return response


@app.exception_handler(RequestValidationError)
async def invalid(request, error):
    return JSONResponse({"detail": "invalid input"}, status_code=422)


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Invite(Payload):
    code: str = Field(min_length=32, max_length=100)


class Event(Payload):
    kind: Literal["lesson", "exam", "deadline"]
    title: str = Field(min_length=1, max_length=120)
    start: AwareDatetime
    end: AwareDatetime
    location: str = Field(default="", max_length=120)


class Draft(Payload):
    category: str = Field(max_length=90)
    subject: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=3000)


def connection():
    with store.db() as conn:
        yield conn


def lookup(conn, raw, kind):
    row = conn.execute(
        """SELECT id,demo FROM account JOIN grant_key ON account.id=grant_key.account
              WHERE digest=? AND kind=? AND expires>? AND active=1
              AND (demo=0 OR created>?)""",
        (store.digest(raw), kind, store.now(), store.now() - 86400),
    ).fetchone()
    if not row or (row["demo"] and not demo_enabled()):
        raise HTTPException(401)
    return row


def user(request: Request, conn=Depends(connection)):
    if request.headers.get("authorization"):
        raise HTTPException(403)
    return lookup(conn, request.cookies.get("campus", ""), "session")


def issue(conn, uid, response):
    response.set_cookie(
        "campus",
        store.grant(conn, uid, "session", 86400),
        httponly=True,
        max_age=86400,
        samesite="strict",
        secure=secure(),
    )
    return {"ok": True}


@app.get("/api/health")
def health(request: Request):
    return {
        "ok": True,
        "demo": demo_enabled(),
        **(
            {"cloud": True, "access": bool(request.headers.get("cf-access-jwt-assertion"))}
            if cloud.enabled()
            else {}
        ),
    }


@app.post("/api/demo")
def demo(response: Response, conn=Depends(connection)):
    if not demo_enabled():
        raise HTTPException(404)
    store.cleanup(conn)
    return issue(conn, store.create(conn, demo=True), response)


@app.post("/api/login")
def login(payload: Invite, response: Response, conn=Depends(connection)):
    conn.execute("BEGIN IMMEDIATE")
    row = lookup(conn, payload.code, "invite")
    conn.execute("DELETE FROM grant_key WHERE digest=?", (store.digest(payload.code),))
    return issue(conn, row["id"], response)


@app.post("/api/logout")
def logout(request: Request, response: Response, who=Depends(user), conn=Depends(connection)):
    conn.execute("DELETE FROM grant_key WHERE digest=?", (store.digest(request.cookies["campus"]),))
    if who["demo"]:
        conn.execute("DELETE FROM account WHERE id=?", (who["id"],))
    response.delete_cookie("campus")
    return {"ok": True}


@app.get("/api/home")
def home(who=Depends(user), conn=Depends(connection)):
    uid = who["id"]
    managed = {}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_link'").fetchone():
        for row in conn.execute("SELECT id,remote,pending FROM sync_link WHERE account=?", (uid,)):
            managed[row["id"]] = "linked" if row["remote"] and not row["pending"] else "pending"
    drafts = conn.execute(
        "SELECT id,category,subject,body FROM draft WHERE account=? ORDER BY updated DESC", (uid,)
    )
    grants = conn.execute(
        "SELECT digest,expires FROM grant_key WHERE account=? AND kind='schedule:read' AND expires>?",
        (uid, store.now()),
    )
    return {
        "demo": bool(who["demo"]),
        "topics": TOPICS,
        "cloud": cloud.status(conn, uid),
        "events": store.events(conn, uid),
        "calendar_links": managed,
        "drafts": [dict(row) for row in drafts],
        "grants": [{"id": row["digest"][:24], "expires": row["expires"]} for row in grants],
    }


@app.post("/api/events")
def add(payload: Event, who=Depends(user), conn=Depends(connection)):
    if payload.end.astimezone(UTC) <= payload.start.astimezone(UTC):
        raise HTTPException(422)
    uid = who["id"]
    start = payload.start.astimezone(store.TZ)
    end = payload.end.astimezone(store.TZ)
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute(
        """SELECT id FROM event WHERE account=? AND title=? AND kind=?
                         AND start=? AND status='confirmed'""",
        (uid, payload.title, payload.kind, start.isoformat()),
    ).fetchone()
    if row:
        raise HTTPException(409)
    return {
        "id": store.add_event(
            conn,
            uid,
            payload.kind,
            payload.title,
            start,
            end,
            payload.location,
            "demo" if who["demo"] else "manual",
        )
    }


@app.post("/api/events/{event_id}/cancel")
def cancel(event_id: str, who=Depends(user), conn=Depends(connection)):
    if (
        cloud.profile(conn, who["id"])
        and conn.execute("SELECT 1 FROM sync_link WHERE account=? AND id=?", (who["id"], event_id)).fetchone()
    ):
        raise HTTPException(409)
    if not conn.execute(
        """UPDATE event SET status='cancelled',revision=revision+1
                       WHERE account=? AND id=? AND status='confirmed'""",
        (who["id"], event_id),
    ).rowcount:
        raise HTTPException(404)
    return {"ok": True}


@app.get("/api/calendar.ics")
def export(event_id: str | None = None, who=Depends(user), conn=Depends(connection)):
    items = [
        r
        for r in store.events(conn, who["id"])
        if (r["id"] == event_id if event_id is not None else r["status"] == "confirmed")
    ]
    if not items:
        raise HTTPException(404)
    return Response(
        content=snapshot(items),
        media_type="text/calendar",
        headers={"Content-Disposition": 'attachment; filename="schedule.ics"'},
    )


@app.post("/api/drafts")
def save(payload: Draft, draft_id: str | None = None, who=Depends(user), conn=Depends(connection)):
    if not valid_topic(payload.category):
        raise HTTPException(422)
    fields = (payload.category, payload.subject, payload.body, store.now(), who["id"])
    if draft_id is None:
        draft_id = store.new_id()
        conn.execute(
            "INSERT INTO draft(category,subject,body,updated,account,id) VALUES(?,?,?,?,?,?)",
            (*fields, draft_id),
        )
    elif not conn.execute(
        """UPDATE draft SET category=?,subject=?,body=?,updated=?
                      WHERE account=? AND id=?""",
        (*fields, draft_id),
    ).rowcount:
        raise HTTPException(404)
    return {"id": draft_id}


@app.delete("/api/drafts/{draft_id}")
def discard(draft_id: str, who=Depends(user), conn=Depends(connection)):
    if not conn.execute("DELETE FROM draft WHERE account=? AND id=?", (who["id"], draft_id)).rowcount:
        raise HTTPException(404)
    return {"ok": True}


@app.post("/api/grants")
def allow(who=Depends(user), conn=Depends(connection)):
    return {"token": store.grant(conn, who["id"], "schedule:read", 3600), "expires_in": 3600}


@app.delete("/api/grants/{grant_id}")
def revoke(grant_id: str, who=Depends(user), conn=Depends(connection)):
    if not conn.execute(
        """DELETE FROM grant_key WHERE account=? AND kind='schedule:read'
                          AND substr(digest,1,24)=?""",
        (who["id"], grant_id),
    ).rowcount:
        raise HTTPException(404)
    return {"ok": True}


@app.get("/api/agent/schedule")
def schedule(request: Request, conn=Depends(connection)):
    scheme, _, raw = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not raw:
        raise HTTPException(401)
    who = lookup(conn, raw, "schedule:read")
    entries = store.events(conn, who["id"])
    sources = {row["source"] for row in entries}
    return {
        "source": "demo"
        if who["demo"]
        else next(iter(sources))
        if len(sources) == 1
        else ("mixed" if sources else "empty"),
        "live": False,
        "timezone": "Asia/Jerusalem",
        "events": [{key: r[key] for key in ("kind", "title", "start", "end", "status")} for r in entries],
    }


class Import(Payload):
    source: Literal["portal", "moodle", "app"]
    kind: Literal["lesson", "exam", "deadline"]
    content: str = Field(min_length=20, max_length=400000)
    preview_key: str | None = None


@app.post("/api/import")
def ingest_calendar(payload: Import, who=Depends(user), conn=Depends(connection)):
    if who["demo"]:
        raise HTTPException(403)
    uid = who["id"]
    try:
        managed = bool(cloud.profile(conn, uid))
        rows, skipped = ingest.parse(payload.content, payload.source, uid, payload.kind, versions=managed)
    except Exception:
        raise HTTPException(422) from None
    conn.execute("BEGIN IMMEDIATE")
    apply = cloud.stage if managed else ingest.apply
    changes = apply(conn, uid, rows, False)
    key = store.digest(str(changes) + str(skipped) + uid)
    if payload.preview_key is not None:
        if payload.preview_key != key:
            raise HTTPException(409)
        apply(conn, uid, rows, True)
        if managed:
            conn.commit()
            cloud.WAKE.set()
    return {"changes": changes, "skipped": skipped, "preview_key": key}


@app.post("/api/access")
def access(request: Request, response: Response, conn=Depends(connection)):
    try:
        uid = cloud.access_user(conn, request.headers.get("Cf-Access-Jwt-Assertion"))
    except Exception:
        raise HTTPException(401) from None
    return issue(conn, uid, response)


def owner(who=Depends(user), conn=Depends(connection)):
    if not cloud.profile(conn, who["id"]) or not secure():
        raise HTTPException(403)
    return who["id"]


class ClientSetup(Payload):
    client_secret: str = Field(min_length=20, max_length=200)


@app.post("/api/calendar/google/setup")
def google_setup(payload: ClientSetup, uid=Depends(owner), conn=Depends(connection)):
    try:
        cloud.setup(conn, uid, payload.client_secret)
    except ValueError:
        raise HTTPException(403) from None
    return {"ok": True}


@app.post("/api/calendar/google/start")
def google_start(request: Request, response: Response, uid=Depends(owner), conn=Depends(connection)):
    try:
        state, url = cloud.begin(conn, uid, request.headers.get("origin"))
    except Exception:
        raise HTTPException(503) from None
    response.set_cookie("__Host-consent", state, secure=True, httponly=True, samesite="lax", max_age=600)
    return {"url": url}


@app.get("/api/calendar/google/callback")
def callback(request: Request, conn=Depends(connection)):
    if not cloud.enabled() or not secure():
        raise HTTPException(404)
    try:
        with cloud.LOCK:
            cloud.finish(
                conn,
                request.query_params.get("state", ""),
                request.cookies.get("__Host-consent", ""),
                request.query_params.get("code", ""),
            )
        response = RedirectResponse("/#connect", 303)
    except Exception:
        conn.rollback()
        response = RedirectResponse("/?consent=failed#connect", 303)
    response.delete_cookie("__Host-consent", secure=True, httponly=True, samesite="lax")
    return response


class Feed(Payload):
    url: str = Field(min_length=30, max_length=2048)
    kind: Literal["auto", "lesson", "exam", "deadline"]


@app.post("/api/calendar/moodle")
def feed(payload: Feed, uid=Depends(owner), conn=Depends(connection)):
    try:
        url = cloud.moodle_url(payload.url)
    except ValueError:
        raise HTTPException(422) from None
    with cloud.LOCK:
        cloud.save(conn, uid, "moodle", dict(url=url, kind=payload.kind))
        conn.commit()
    cloud.WAKE.set()
    return {"ok": True}


class PortalCode(Payload):
    code: str = Field(pattern=r"^[0-9]{6}$")


@app.get("/api/calendar/status")
def calendar_status(uid=Depends(owner), conn=Depends(connection)):
    return cloud.status(conn, uid)


@app.post("/api/calendar/portal/code")
def portal_code(payload: PortalCode, uid=Depends(owner)):
    try:
        cloud.submit_code(uid, payload.code)
    except ValueError:
        raise HTTPException(409) from None
    return {"ok": True}


@app.post("/api/calendar/portal/retry")
def portal_retry(uid=Depends(owner), conn=Depends(connection)):
    if not cloud.status(conn, uid).get("retry_login"):
        raise HTTPException(409)
    with cloud.CHALLENGE_LOCK:
        if uid in cloud.CHALLENGES or uid in cloud.RETRY:
            raise HTTPException(409)
        cloud.RETRY.add(uid)
    cloud.WAKE.set()
    return {"ok": True}


@app.delete("/api/calendar/link/{name}")
def unlink(name: Literal["google", "moodle", "portal"], uid=Depends(owner), conn=Depends(connection)):
    with cloud.LOCK:
        conn.execute("DELETE FROM integration WHERE account=? AND name=?", (uid, name))
        if name == "google":
            conn.execute("DELETE FROM consent WHERE account=?", (uid,))
        if name == "portal":
            conn.execute("DELETE FROM integration WHERE account=? AND name='courses'", (uid,))
            with cloud.CHALLENGE_LOCK:
                cloud.RETRY.discard(uid)
        conn.commit()
    return {"ok": True}


@app.post("/api/calendar/check")
def check(uid=Depends(owner)):
    cloud.WAKE.set()
    return {"ok": True}


app.mount("/", StaticFiles(directory=Path(__file__).resolve().parents[1] / "ui", html=True))
