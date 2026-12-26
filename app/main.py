import os
import re
import threading
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from . import cloud, course_links, ingest, mail, push, scheduling, store, tickets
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
        cloud.SCHEDULE.wake.set()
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
        upload = request.method == "POST" and re.fullmatch(r"/api/drafts/[a-f0-9]{32}/send", request.url.path)
        if not size.isdigit() or len(size) > 7 or int(size) > (2850000 if upload else 524288):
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
        """SELECT id,demo,coalesce(category,'all') AS scope FROM account JOIN grant_key ON account.id=grant_key.account
              LEFT JOIN agent_policy USING(digest)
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
    drafts = tickets.listing(conn, uid)
    grants = conn.execute(
        """SELECT substr(digest,1,24) AS id,expires,coalesce(label,'') AS label,
        coalesce(category,'all') AS category,0 AS renewable
        FROM grant_key LEFT JOIN agent_policy USING(digest)
        WHERE account=? AND kind='schedule:read' AND expires>?
        UNION ALL SELECT id,expires,client,category,1 FROM agent_connection
        WHERE account=? ORDER BY expires DESC, label, category""",
        (uid, store.now(), uid),
    )
    directory = []
    missing = []
    state = cloud.status(conn, uid, directory=directory, missing=missing)
    return {
        "demo": bool(who["demo"]),
        "topics": TOPICS,
        "cloud": state,
        "missing_links": missing,
        "courses": directory,
        "events": store.events(conn, uid),
        "calendar_links": managed,
        "drafts": drafts,
        "grants": [dict(row) for row in grants],
        "changes": store.changes(conn, uid),
        "alerts": store.alerts(conn, uid),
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
    is_new = draft_id is None
    if is_new:
        draft_id = store.new_id()
    subject, body = tickets.draft_fields(conn, who["id"], draft_id, payload.subject, payload.body)
    fields = (payload.category, subject, body, store.now(), who["id"])
    if is_new:
        conn.execute(
            "INSERT INTO draft(category,subject,body,updated,account,id) VALUES(?,?,?,?,?,?)",
            (*fields, draft_id),
        )
    elif not conn.execute(
        """UPDATE draft SET category=?,subject=?,body=?,updated=?
                      WHERE account=? AND id=? AND NOT EXISTS (
                          SELECT 1 FROM ticket t WHERE t.account=draft.account AND t.id=draft.id)
                      AND NOT EXISTS(SELECT 1 FROM dispatch a WHERE a.account=draft.account AND a.id=draft.id)""",
        (*fields, draft_id),
    ).rowcount:
        raise HTTPException(404)
    return {"id": draft_id}


class Tracking(Payload):
    reference: str = Field(min_length=1, max_length=64)
    state: Literal["submitted", "processing", "answered", "closed"]


@app.post("/api/drafts/{draft_id}/tracking")
def track(draft_id: str, payload: Tracking, who=Depends(user), conn=Depends(connection)):
    uid = who["id"]
    conn.execute("BEGIN IMMEDIATE")
    if conn.execute(
        """SELECT 1 FROM dispatch WHERE account=? AND id=?
           AND (result='submitted' OR (result='unknown' AND started>?))""",
        (uid, draft_id, store.now() - 90),
    ).fetchone():
        raise HTTPException(409)
    if conn.execute(
        "SELECT 1 FROM ticket WHERE account=? AND id!=? AND upper(reference)=upper(?)",
        (uid, draft_id, payload.reference),
    ).fetchone():
        raise HTTPException(409)
    existing = conn.execute(
        "SELECT reference FROM ticket WHERE account=? AND id=?", (uid, draft_id)
    ).fetchone()
    reference = payload.reference
    if existing and existing["reference"]:
        if existing["reference"].upper() == reference.upper():
            reference = existing["reference"]
        elif conn.execute("SELECT 1 FROM ticket_update WHERE account=? AND id=?", (uid, draft_id)).fetchone():
            # Reassigning history to a different case would misattribute replies.
            raise HTTPException(409)
    if not conn.execute(
        """INSERT INTO ticket(account,id,reference,state,updated)
        SELECT account,id,?,?,? FROM draft WHERE account=? AND id=?
        ON CONFLICT(account,id) DO UPDATE SET reference=excluded.reference,
            state=excluded.state,updated=excluded.updated""",
        (reference, payload.state, store.now(), who["id"], draft_id),
    ).rowcount:
        raise HTTPException(404)
    return {"ok": True}


@app.delete("/api/drafts/{draft_id}/tracking")
def untrack(draft_id: str, who=Depends(user), conn=Depends(connection)):
    if conn.execute(
        "SELECT 1 FROM dispatch WHERE account=? AND id=? AND result='submitted'", (who["id"], draft_id)
    ).fetchone():
        raise HTTPException(409)
    if not conn.execute("DELETE FROM ticket WHERE account=? AND id=?", (who["id"], draft_id)).rowcount:
        raise HTTPException(404)
    return {"ok": True}


@app.delete("/api/drafts/{draft_id}")
def discard(draft_id: str, who=Depends(user), conn=Depends(connection)):
    if not conn.execute(
        """DELETE FROM draft WHERE account=? AND id=? AND NOT EXISTS
    (SELECT 1 FROM dispatch a WHERE a.account=draft.account AND a.id=draft.id AND a.started>?)""",
        (who["id"], draft_id, store.now() - 90),
    ).rowcount:
        raise HTTPException(404)
    return {"ok": True}


class AgentGrant(Payload):
    label: str = Field(default="", max_length=40)
    category: Literal[
        "all",
        "lesson",
        "exam",
        "deadline",
        "changes",
        "courses",
        "tickets",
        "health",
        "grades",
        "messages",
        "documents",
    ] = "all"
    minutes: Literal[15, 60, 1440] = 60


@app.post("/api/grants")
def allow(payload: AgentGrant, who=Depends(user), conn=Depends(connection)):
    ttl = payload.minutes * 60
    token = store.grant(conn, who["id"], "schedule:read", ttl)
    conn.execute(
        "INSERT INTO agent_policy VALUES(?,?,?)", (store.digest(token), payload.label, payload.category)
    )
    resource = payload.category if payload.category not in SCHEDULE_SCOPES else "schedule"
    return {"token": token, "expires_in": ttl, "endpoint": "/api/agent/" + resource}


@app.delete("/api/grants/{grant_id}")
def revoke(grant_id: str, who=Depends(user), conn=Depends(connection)):
    if conn.execute("DELETE FROM agent_connection WHERE account=? AND id=?", (who["id"], grant_id)).rowcount:
        return {"ok": True}
    if not conn.execute(
        """DELETE FROM grant_key WHERE account=? AND kind='schedule:read'
                          AND substr(digest,1,24)=?""",
        (who["id"], grant_id),
    ).rowcount:
        raise HTTPException(404)
    return {"ok": True}


SCHEDULE_SCOPES = ("all", "lesson", "exam", "deadline")


def agent(request: Request, conn=Depends(connection)):
    scheme, _, raw = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not raw:
        raise HTTPException(401)
    if cloud.enabled():
        key, now = store.digest(raw), store.now()
        managed = conn.execute(
            """SELECT a.id,a.demo,c.category AS scope FROM agent_connection c
            JOIN account a ON a.id=c.account JOIN sync_profile p ON p.account=c.account
            WHERE a.active=1 AND a.demo=0 AND
            ((c.digest=? AND c.expires>?) OR (c.previous=? AND c.previous_until>?))""",
            (key, now, key, now),
        ).fetchone()
        if managed:
            return managed
    return lookup(conn, raw, "schedule:read")


@app.get("/api/agent/schedule")
def schedule(
    who=Depends(agent),
    conn=Depends(connection),
    *,
    kind: Literal["lesson", "exam", "deadline"] | None = None,
    start: date | None = None,
    through: date | None = None,
    upcoming: bool = False,
    limit: int | None = Query(default=None, ge=1, le=100),
):
    if who["scope"] not in SCHEDULE_SCOPES:
        raise HTTPException(403)
    if start and through and through < start:
        raise HTTPException(422)
    category = who["scope"]
    if category != "all" and kind and category != kind:
        raise HTTPException(403)
    selected = kind if category == "all" else category
    now = store.now()
    entries = []
    for row in store.events(conn, who["id"]):
        if selected and row["kind"] != selected:
            continue
        day = datetime.fromisoformat(row["start"]).astimezone(store.TZ).date()
        if (start and day < start) or (through and day > through):
            continue
        if upcoming and (
            row["status"] != "confirmed" or datetime.fromisoformat(row["end"]).timestamp() < now
        ):
            continue
        entries.append(row)
    sources = {row["source"] for row in entries}
    freshness = {}
    if cloud.profile(conn, who["id"]):
        for name, status, checked in conn.execute(
            """SELECT name,status,checked FROM integration
            WHERE account=? AND name IN ('portal','courses','moodle')""",
            (who["id"],),
        ):
            if name == "courses" and selected not in (None, "deadline"):
                continue
            age = {
                "portal": cloud.PORTAL_INTERVAL,
                "moodle": cloud.INTERVAL,
                "courses": 6 * 3600 + cloud.PORTAL_INTERVAL,
            }[name]
            freshness[name] = {
                "checked": checked,
                "needs_review": status != "ok" or not checked or now - checked > age,
            }
    return {
        "freshness": freshness,
        "count": len(entries),
        "scope": category,
        "source": "demo"
        if who["demo"]
        else next(iter(sources))
        if len(sources) == 1
        else ("mixed" if sources else "empty"),
        "live": False,
        "timezone": "Asia/Jerusalem",
        "events": [
            {key: r[key] for key in ("kind", "title", "start", "end", "status")} for r in entries[:limit]
        ],
    }


@app.get("/api/agent/{resource}")
def agent_view(
    resource: Literal["changes", "courses", "tickets", "health", "grades", "messages", "documents"],
    who=Depends(agent),
    conn=Depends(connection),
    limit: int = Query(default=100, ge=1, le=100),
):
    if resource != who["scope"]:
        raise HTTPException(403)
    uid = who["id"]
    if resource in ("grades", "messages", "documents"):
        if not cloud.profile(conn, uid):
            raise HTTPException(403)
        return cloud.record_view(conn, uid, resource, limit)
    result = dict(scope=resource, live=False, timezone="Asia/Jerusalem")
    rows = []
    if resource == "changes":
        rows = [
            dict(r)
            for r in conn.execute(
                """
            SELECT e.kind,e.title,c.action,c.seen,c.start,c.end,c.old_start,c.old_end,c.moved,c.renamed
            FROM event_change c JOIN event e USING(account,id)
            WHERE c.account=? ORDER BY c.seq DESC LIMIT 100""",
                (uid,),
            )
        ]
    elif resource == "tickets":
        rows = [
            dict(r)
            for r in conn.execute(
                """
            SELECT t.id,t.state,t.updated,count(u.seq) AS updates
            FROM ticket t LEFT JOIN ticket_update u USING(account,id)
            WHERE t.account=? GROUP BY t.id ORDER BY t.updated DESC,t.id""",
                (uid,),
            )
        ]
    elif cloud.profile(conn, uid):
        if resource == "health":
            rows = [
                dict(r)
                for r in conn.execute(
                    """
                SELECT name,status,checked,issues,next_check FROM integration
                WHERE account=? AND name IN ('portal','google','courses','moodle','inbox','worker')
                ORDER BY name""",
                    (uid,),
                )
            ]
        else:
            data = cloud.read(conn, uid, "portal") or {}
            result["missing_courses"] = [course_links.public(link) for link in data.get("missing_links", [])]
            result["coverage"] = {
                k: v
                for k, v in data.get("coverage", {}).items()
                if k
                in (
                    "gap",
                    "undated",
                    "full_checked",
                    "course_failed",
                    "quiz_checked",
                    "preview_failed",
                    "missing_courses",
                    "catalog_recovered",
                    "portal_only",
                )
            }
            for entry in data.get("directory", []):
                course = {k: entry[k] for k in ("name", "deadlines", "undated")}
                course["activities"] = [
                    {k: a.get(k) for k in ("kind", "title", "checked")} for a in entry.get("activities", [])
                ]
                rows.append(course)
            for item in result["missing_courses"]:
                if item.get("source") == "portal":
                    rows.append(dict(item, deadlines=None, undated=None, activities=[]))
    return {**result, "count": len(rows), resource: rows[:limit]}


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
            cloud.SCHEDULE.request(uid, {"google"}, changed=True)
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


@app.get("/api/records/{area}")
def records(area: Literal["grades", "messages", "documents"], uid=Depends(owner), conn=Depends(connection)):
    return cloud.record_view(conn, uid, area, 500)


class ReadAlerts(Payload):
    through: int = Field(ge=1, le=9223372036854775807)


@app.post("/api/alerts/read")
def mark_alerts(payload: ReadAlerts, who=Depends(user), conn=Depends(connection)):
    conn.execute("UPDATE alert SET unread=0 WHERE account=? AND seq<=?", (who["id"], payload.through))
    return {"ok": True}


class Device(Payload):
    endpoint: str = Field(min_length=30, max_length=2048)


@app.post("/api/alerts/key")
def push_key(uid=Depends(owner), conn=Depends(connection)):
    return {"key": push.identity(conn, uid, create=True)[1]}


@app.post("/api/alerts/device")
def enable_device(payload: Device, uid=Depends(owner), conn=Depends(connection)):
    try:
        push.subscribe(conn, uid, payload.endpoint)
    except ValueError:
        raise HTTPException(422) from None
    return {"ok": True}


@app.post("/api/alerts/remove")
def remove_device(payload: Device, uid=Depends(owner), conn=Depends(connection)):
    conn.execute(
        "DELETE FROM push_device WHERE digest=? AND account=?", (store.digest(payload.endpoint), uid)
    )
    return {"ok": True}


@app.get("/api/alerts/devices")
def devices(uid=Depends(owner), conn=Depends(connection)):
    return {
        "devices": [
            dict(id=r[0], delayed=r[1] > 0)
            for r in conn.execute("SELECT digest,failures FROM push_device WHERE account=?", (uid,))
        ]
    }


@app.delete("/api/alerts/devices")
def remove_devices(uid=Depends(owner), conn=Depends(connection)):
    conn.execute("DELETE FROM push_device WHERE account=?", (uid,))
    return {"ok": True}


@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse(
        dict(
            name="עלה · לוח הלימודים שלי",
            short_name="עלה",
            start_url="/",
            scope="/",
            display="standalone",
            dir="rtl",
            lang="he",
            theme_color="#123f3c",
            background_color="#f6f9f8",
        ),
        media_type="application/manifest+json",
    )


class SelectedMessage(Payload):
    content: str = Field(min_length=1, max_length=500000)


@app.post("/api/drafts/{draft_id}/email-preview")
def preview_email(draft_id: str, payload: SelectedMessage, uid=Depends(owner), conn=Depends(connection)):
    row = conn.execute(
        """SELECT t.reference FROM draft d LEFT JOIN ticket t USING(account,id)
        LEFT JOIN dispatch a USING(account,id) WHERE d.account=? AND d.id=?
        AND (t.id IS NOT NULL OR a.result IN ('acknowledged','unknown'))""",
        (uid, draft_id),
    ).fetchone()
    if not row:
        raise HTTPException(404)
    try:
        return mail.preview(payload.content, row["reference"])
    except Exception:
        raise HTTPException(422) from None


class ReceivedReply(Payload):
    reference: str = Field(max_length=64)
    link_reference: str | None = Field(default=None, min_length=3, max_length=36)
    channel: Literal["app", "email", "phone", "sms"]
    state: Literal["submitted", "processing", "answered", "closed"]
    body: str = Field(min_length=1, max_length=5000)


@app.post("/api/drafts/{draft_id}/reply")
def record_reply(draft_id: str, payload: ReceivedReply, uid=Depends(owner), conn=Depends(connection)):
    tickets.record_reply(conn, uid, draft_id, payload)
    return {"ok": True}


class Attachment(Payload):
    extension: Literal["doc", "docx", "pdf", "jpg", "png", "jpeg"]
    content: str = Field(min_length=1, max_length=2796204)
    confirmed: Literal[True]


class Dispatch(Payload):
    attachment: Attachment | None = None
    proof: str = Field(min_length=40, max_length=16000)
    consent: Literal[True]
    confirm: Literal[True]
    firstName: str = Field(min_length=1, max_length=70, pattern=r"^[^<>\x00-\x1f]+$")
    lastName: str = Field(min_length=1, max_length=70, pattern=r"^[^<>\x00-\x1f]+$")
    email: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    phone: str = Field(pattern=r"^0[0-9]{8,9}$")
    campus: str = Field(min_length=1, max_length=65)
    extras: dict[str, str] = Field(default_factory=dict, max_length=3)


@app.post("/api/drafts/{draft_id}/prepare")
def prepare_send(draft_id: str, uid=Depends(owner), conn=Depends(connection)):
    return tickets.prepare(conn, uid, draft_id)


@app.post("/api/drafts/{draft_id}/send")
def deliver(draft_id: str, payload: Dispatch, uid=Depends(owner), conn=Depends(connection)):
    if any(len(v) > 140 or "\n" in v for v in payload.extras.values()):
        raise HTTPException(422)
    return tickets.deliver(conn, uid, draft_id, payload)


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
    with cloud.account_lock(uid):
        cloud.save(conn, uid, "moodle", dict(url=url, kind=payload.kind))
        conn.commit()
    cloud.SCHEDULE.request(uid, {"moodle", "google"}, changed=True)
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
    cloud.SCHEDULE.request(uid, {"portal"}, changed=True)
    return {"ok": True}


@app.delete("/api/calendar/link/{name}")
def unlink(name: Literal["google", "moodle", "portal"], uid=Depends(owner), conn=Depends(connection)):
    with cloud.account_lock(uid):
        conn.execute("DELETE FROM integration WHERE account=? AND name=?", (uid, name))
        if name == "google":
            conn.execute("DELETE FROM consent WHERE account=?", (uid,))
        if name == "portal":
            conn.execute(
                "DELETE FROM integration WHERE account=? AND name IN ('courses','inbox','grades','messages','documents')",
                (uid,),
            )
            conn.execute("DELETE FROM portal_request WHERE account=?", (uid,))
            with cloud.CHALLENGE_LOCK:
                cloud.RETRY.discard(uid)
        conn.commit()
    return {"ok": True}


@app.post("/api/calendar/check")
def check(uid=Depends(owner), portal_only: bool = False):
    names = {"portal"} if portal_only else scheduling.SOURCES
    return {"ok": True, "queued": cloud.SCHEDULE.request(uid, names)}


app.mount("/", StaticFiles(directory=Path(__file__).resolve().parents[1] / "ui", html=True))
