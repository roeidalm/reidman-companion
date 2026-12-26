"""Single-process worker with encrypted per-account provider state and transient OTPs."""

import base64
import json
import os
import re
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from queue import Empty, Queue

import jwt
from cryptography.fernet import Fernet

from . import academic, campus, ingest, store, sync, tickets
from .scheduling import Scheduler, account_lock

SCHEMA = (
    sync.SCHEMA
    + academic.SCHEMA
    + """
CREATE TRIGGER IF NOT EXISTS disconnect_agents AFTER DELETE ON sync_profile
    BEGIN DELETE FROM agent_connection WHERE account=OLD.account; END;
CREATE TABLE IF NOT EXISTS integration(
    account TEXT REFERENCES sync_profile ON DELETE CASCADE,
    name TEXT NOT NULL, data BLOB, status TEXT NOT NULL, checked INTEGER, issues INTEGER DEFAULT 0, next_check INTEGER,
    PRIMARY KEY(account,name));
CREATE TABLE IF NOT EXISTS portal_request(
    account TEXT PRIMARY KEY REFERENCES sync_profile ON DELETE CASCADE,
    requested INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS consent(
    state TEXT PRIMARY KEY, account TEXT REFERENCES sync_profile ON DELETE CASCADE,
    verifier TEXT, expires INTEGER NOT NULL);
"""
)
TOKEN = "https://oauth2.googleapis.com/token"
USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"
EVENTS = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
SCOPE = "openid email https://www.googleapis.com/auth/calendar.events.owned"
MOODLE = "https://moodle.reidman.co.il/calendar/export_execute.php"
SCHEDULE = Scheduler()
INTERVAL = 1800
PORTAL_INTERVAL = 1200
CODE_WINDOW = 180
CHALLENGES = {}
CHALLENGE_LOCK = threading.Lock()
RETRY = set()


class Reconnect(Exception):
    pass


def enabled():
    return os.getenv("CLOUD_SYNC") == "1"


def config(name):
    return (Path(os.getenv("CONFIG_DIR", "/run/reidman")) / name).read_text().strip()


def box():
    return Fernet(config("key").encode())


def initialize():
    if enabled():
        box()
        if not re.fullmatch(r"https://[a-z0-9.-]+", os.environ["PUBLIC_ORIGIN"]):
            raise ValueError("Invalid public origin")
        with store.db() as conn:
            conn.executescript(SCHEMA)
            tickets.encrypt_existing(conn)
            if "origin" not in [r["name"] for r in conn.execute("PRAGMA table_info(consent)")]:
                conn.execute("ALTER TABLE consent ADD COLUMN origin TEXT")
            if "next_check" not in [r["name"] for r in conn.execute("PRAGMA table_info(integration)")]:
                conn.execute("ALTER TABLE integration ADD COLUMN next_check INTEGER")
                # Legacy scans stored completion only. Allow for scan time on the first cycle.
                conn.execute(
                    """UPDATE integration SET next_check=checked+
                    CASE WHEN name='portal' THEN ? ELSE ? END
                    WHERE status IN ('ok','review')""",
                    (PORTAL_INTERVAL - 120, INTERVAL),
                )


def profile(conn, uid):
    if enabled():
        return conn.execute("SELECT target FROM sync_profile WHERE account=?", (uid,)).fetchone()


@lru_cache(maxsize=2)
def keys(issuer):
    return jwt.PyJWKClient(issuer + "/cdn-cgi/access/certs", timeout=6)


def access_user(conn, assertion):
    team = os.environ["ACCESS_TEAM"]
    if not enabled() or not assertion or not re.fullmatch("[a-z0-9-]+", team):
        raise ValueError()
    issuer = f"https://{team}.cloudflareaccess.com"
    key = keys(issuer).get_signing_key_from_jwt(assertion)
    claims = jwt.decode(
        assertion,
        key.key,
        algorithms=["RS256"],
        issuer=issuer,
        audience=config("audience"),
        options={"require": ["exp", "sub", "email", "iat"]},
    )
    if claims.get("type") != "app":
        raise ValueError()
    return conn.execute(
        """SELECT account FROM sync_profile JOIN account ON account.id=sync_profile.account
        WHERE active=1 AND demo=0 AND target=?""",
        (store.digest(claims["email"].lower()),),
    ).fetchone()[0]


def save(conn, uid, name, data, status="waiting"):
    encrypted = box().encrypt(json.dumps([uid, name, data]).encode())
    conn.execute(
        """INSERT OR REPLACE INTO integration(account,name,data,status)
        VALUES(?,?,?,?)""",
        (uid, name, encrypted, status),
    )


def read(conn, uid, name):
    row = conn.execute("SELECT data FROM integration WHERE account=? AND name=?", (uid, name)).fetchone()
    if not row or not row[0]:
        return None
    owner, source, data = json.loads(box().decrypt(row[0]))
    if (owner, source) != (uid, name):
        raise ValueError()
    return data


def report(conn, uid, name, status, issues=0, *, due=None):
    store.connection_alert(conn, uid, name, status)
    conn.execute(
        """INSERT INTO integration(account,name,status,checked,issues,next_check) VALUES(?,?,?,?,?,?)
    ON CONFLICT(account,name) DO UPDATE SET status=excluded.status,checked=excluded.checked,
    issues=excluded.issues,next_check=excluded.next_check""",
        (uid, name, status, store.now(), issues, due),
    )


def status(conn, uid, *, directory=None, missing=None):
    if not profile(conn, uid):
        return None
    rows = {
        r["name"]: dict(r)
        for r in conn.execute(
            "SELECT name,status,checked,issues,next_check FROM integration WHERE account=?", (uid,)
        )
    }
    rows["latest_alert"] = conn.execute(
        "SELECT coalesce(max(seq),0) FROM alert WHERE account=? AND unread=1", (uid,)
    ).fetchone()[0]
    rows["client"] = (
        "oauth" in rows or (Path(os.getenv("CONFIG_DIR", "/run/reidman")) / "google.json").is_file()
    )
    if not rows["client"]:
        rows["setup_client"] = provisioned_id(conn, uid)
    if "portal" in rows:
        data = read(conn, uid, "portal") or {}
        if directory is not None:
            directory.extend(data.get("directory", []))
        if missing is not None:
            missing.extend(
                dict(position=item["position"], name=item.get("row_name", ""))
                for item in data.get("missing_links", [])
            )
        rows["coverage"] = data.get("coverage", {})
        portal = rows["portal"]
        portal["last_success"] = rows["coverage"].get("last_success")
        if not portal["last_success"] and portal["status"] in ("ok", "review"):
            portal["last_success"] = portal["checked"]
        with CHALLENGE_LOCK:
            rows["challenge"] = uid in CHALLENGES and portal["status"] == "otp"
            if rows["challenge"]:
                rows["challenge_until"] = portal["checked"] + CODE_WINDOW
            rows["retry_login"] = bool(
                data.get("blocked")
                and data.get("credentials")
                and rows["portal"]["status"] in ("reauth", "error")
                and uid not in RETRY
            )
    return rows


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(url, *, fields=None, token=None, body=None, method=None, etag=None, raw=False):
    headers = {}
    data = None
    if fields:
        data = urllib.parse.urlencode(fields).encode()
    if token:
        headers["Authorization"] = "Bearer " + token
    if body:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    if etag:
        headers["If-Match"] = etag
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    limit = 400000 if raw else 4000000
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=15) as response:
            result = response.read(limit + 1)
    except urllib.error.HTTPError as exc:
        if (
            exc.code == 401
            or (url == TOKEN and exc.code == 400)
            or (raw and exc.code in (301, 302, 303, 403))
        ):
            raise Reconnect() from None
        raise
    if len(result) > limit:
        raise ValueError()
    if raw:
        if not result.lstrip().upper().startswith(b"BEGIN:VCALENDAR"):
            raise Reconnect()
        return result.decode()
    return json.loads(result) if result else {}


def provisioned_id(conn, uid):
    try:
        target, identifier = config("google-bootstrap").split()
    except (FileNotFoundError, ValueError):
        return None
    if profile(conn, uid)[0] == target and re.fullmatch(
        r"[0-9]+-[a-z0-9]+\.apps\.googleusercontent\.com", identifier
    ):
        return identifier


def setup(conn, uid, secret):
    conn.execute("BEGIN IMMEDIATE")
    identifier = provisioned_id(conn, uid)
    if not identifier or status(conn, uid)["client"] or not re.fullmatch(r"[a-zA-Z0-9_-]{20,200}", secret):
        raise ValueError()
    save(conn, uid, "oauth", dict(client_id=identifier, client_secret=secret), "ok")


def client(conn, uid):
    dedicated = read(conn, uid, "oauth")
    if dedicated:
        return dedicated
    data = json.loads(config("google.json"))["web"]
    return {k: data[k] for k in ("client_id", "client_secret")}


def redirect(origin):
    if (
        origin not in (os.environ["PUBLIC_ORIGIN"], os.getenv("RECOVERY_ORIGIN"))
        or not origin
        or not re.fullmatch(r"https://[a-z0-9.-]+(?::[0-9]{1,5})?", origin)
    ):
        raise ValueError()
    return origin + "/api/calendar/google/callback"


def begin(conn, uid, origin=None):
    origin = origin or os.environ["PUBLIC_ORIGIN"]
    redirect(origin)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(bytes.fromhex(store.digest(verifier))).decode().rstrip("=")
    conn.execute("DELETE FROM consent WHERE account=? OR expires<=?", (uid, store.now()))
    conn.execute(
        "INSERT INTO consent(state,account,verifier,expires,origin) VALUES(?,?,?,?,?)",
        (store.digest(state), uid, verifier, store.now() + 600, origin),
    )
    params = dict(
        client_id=client(conn, uid)["client_id"],
        redirect_uri=redirect(origin),
        response_type="code",
        access_type="offline",
        prompt="consent",
        scope=SCOPE,
        include_granted_scopes="false",
        state=state,
        code_challenge=challenge,
        code_challenge_method="S256",
    )
    return state, "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)


def check_owner(conn, uid, token):
    identity = request(USERINFO, token=token)
    if (
        identity.get("email_verified") is not True
        or store.digest(identity["email"].lower()) != profile(conn, uid)[0]
    ):
        raise Reconnect()


def finish(conn, state, cookie, code):
    if not state or not code or not secrets.compare_digest(cookie, state):
        raise ValueError()
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute(
        """DELETE FROM consent WHERE state=? AND expires>?
    RETURNING account,verifier,origin""",
        (store.digest(state), store.now()),
    ).fetchone()
    conn.commit()
    if not row:
        raise ValueError()
    uid = row["account"]
    with account_lock(uid):
        exchange(conn, uid, row, code)


def exchange(conn, uid, row, code):
    tokens = request(
        TOKEN,
        fields=dict(
            **client(conn, uid),
            code=code,
            grant_type="authorization_code",
            redirect_uri=redirect(row["origin"]),
            code_verifier=row["verifier"],
        ),
    )
    check_owner(conn, uid, tokens["access_token"])
    if not tokens.get("refresh_token"):
        raise Reconnect()
    save(conn, uid, "google", tokens["refresh_token"])
    conn.commit()
    SCHEDULE.request(uid, {"google"}, changed=True)


def moodle_url(url):
    parsed = urllib.parse.urlsplit(url)
    if not url.startswith(MOODLE + "?") or parsed.fragment or not parsed.query:
        raise ValueError()
    parameters = urllib.parse.parse_qs(parsed.query, strict_parsing=True, max_num_fields=12)
    if not {"userid", "authtoken", "preset_what", "preset_time"} <= parameters.keys() or any(
        len(v) != 1 for v in parameters.values()
    ):
        raise ValueError()
    if not parameters["userid"][0].isdigit() or not re.fullmatch(
        r"[a-zA-Z0-9_-]{16,256}", parameters["authtoken"][0]
    ):
        raise ValueError()
    return url


def stage(conn, uid, rows, commit):
    """Only explicit, versioned cancellations of a linked UID can reach Google."""
    changes = []
    conn.execute("SAVEPOINT imports")
    for item in rows:
        item = dict(item)
        modified = item.pop("modified", None)
        key = "ical/" + item["id"]
        old = conn.execute(
            """SELECT * FROM sync_link JOIN event USING(account,id)
            WHERE account=? AND logical=?""",
            (uid, key),
        ).fetchone()
        same = old and all(old[k] == item[k] for k in ("kind", "title", "start", "end", "location", "status"))
        action = "review"
        if same:
            action = "unchanged"
        elif (
            not old
            and conn.execute(
                """SELECT 1 FROM event WHERE account=? AND status='confirmed' AND start=?
               AND (kind=? OR title=?)""",
                (uid, item["start"], item["kind"], item["title"]),
            ).fetchone()
        ):
            # A feed UID can refer to a deadline already found on a course page.
            action = "review"
        elif (not old or modified) and (item["status"] != "cancelled" or modified):
            version = modified or datetime.now(UTC).isoformat()
            data = dict(item, key=key, version=version, explicit=True)
            try:
                if sync.receive(conn, uid, data) == "accepted":
                    action = "update" if old else "create"
            except ValueError:
                pass
        changes.append(dict(item, action=action))
    if not commit:
        conn.execute("ROLLBACK TO imports")
    conn.execute("RELEASE imports")
    return changes


def run_feed(conn, uid, source):
    content = request(moodle_url(source["url"]), raw=True)
    rows, skipped = ingest.parse(content, "moodle", uid, source["kind"], versions=True)
    changes = stage(conn, uid, rows, True)
    return skipped + sum(r["action"] == "review" for r in changes)


def event(raw):
    return dict(
        id=raw["id"],
        summary=raw.get("summary", ""),
        description=raw.get("description", ""),
        start=raw.get("start", {}).get("dateTime"),
        end=raw.get("end", {}).get("dateTime"),
        start_date=raw.get("start", {}).get("date"),
        location=raw.get("location", ""),
        owned=raw.get("organizer", {}).get("self") is True,
        visibility=raw.get("visibility"),
        guests=bool(raw.get("attendees") or raw.get("attendeesOmitted")),
        locked=bool(
            raw.get("locked") or raw.get("recurrence") or raw.get("eventType", "default") != "default"
        ),
        status=raw.get("status"),
        recurring_event_id=raw.get("recurringEventId"),
        etag=raw.get("etag"),
    )


def listing(token, rows):
    times = [datetime.fromisoformat(r[k]) for r in rows for k in ("start", "end")]
    params = dict(
        timeMin=(min(times) - timedelta(days=1)).isoformat(),
        timeMax=(max(times) + timedelta(days=1)).isoformat(),
        singleEvents="true",
        maxResults=500,
        fields="nextPageToken,items(id,etag,status,summary,description,location,start,end,organizer(self),visibility,locked,recurrence,recurringEventId,attendees(self),attendeesOmitted,eventType)",
    )
    by_id = {}
    for _ in range(100):
        page = request(EVENTS + "?" + urllib.parse.urlencode(params), token=token)
        for raw in page.get("items", []):
            by_id[raw["id"]] = event(raw)
        if not page.get("nextPageToken"):
            break
        params["pageToken"] = page["nextPageToken"]
    else:
        raise ValueError()
    gone = set()
    for row in rows:
        remote = row["remote"]
        if not remote or remote in by_id:
            continue
        try:
            found = request(EVENTS + "/" + urllib.parse.quote(remote, safe=""), token=token)
            if found["status"] == "cancelled":
                gone.add(remote)
            else:
                by_id[remote] = event(found)
        except urllib.error.HTTPError as exc:
            if exc.code not in (404, 410):
                raise
            gone.add(remote)
    return dict(calendar=list(by_id.values()), complete=True, gone=gone)


def write(token, job, by_id, row):
    action = job["action"]
    path = EVENTS
    etag = None
    if action != "create":
        remote = job["event_id"]
        etag = by_id[remote]["etag"]
        if not etag:
            raise ValueError()
        path += "/" + urllib.parse.quote(remote, safe="")
    if action == "cancel":
        request(path, method="DELETE", token=token, etag=etag)
        return
    src = job["body"]
    if action == "update" and dict(sync.observed(by_id[remote]), visibility=src["visibility"]) == src:
        # Preserve all other Google fields when upgrading a verified legacy event.
        request(path, method="PATCH", body={"visibility": src["visibility"]}, token=token, etag=etag)
        return
    body = dict(
        summary=src["title"],
        visibility=src["visibility"],
        location=src["location"],
        description=src["description"],
        start=dict(dateTime=src["start_time"], timeZone=store.TZ.key),
        end=dict(dateTime=src["end_time"], timeZone=store.TZ.key),
    )
    if action == "create":
        body["id"] = "c" + store.digest(row["id"] + "|" + row["version"])[:40]
    request(path, method="POST" if action == "create" else "PATCH", body=body, token=token, etag=etag)


def run_google(conn, uid, refresh):
    tokens = request(
        TOKEN, fields=dict(**client(conn, uid), refresh_token=refresh, grant_type="refresh_token")
    )
    token = tokens["access_token"]
    check_owner(conn, uid, token)
    if tokens.get("refresh_token"):
        save(conn, uid, "google", tokens["refresh_token"])
        conn.commit()
    rows = sync.events(conn, uid)
    if not rows:
        return 0
    data = listing(token, rows)
    by_id = {e["id"]: e for e in data["calendar"]}
    conn.execute("BEGIN IMMEDIATE")
    if rows != sync.events(conn, uid):
        raise ValueError()
    plan = sync.reconcile(conn, uid, data)
    jobs = [j for j in plan["jobs"] if j["action"] != "review"]
    conn.commit()
    if len(jobs) > 100:
        return len(plan["jobs"])
    for job in jobs:
        row = next(r for r in rows if r["logical"] == job["key"])
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute(
            """UPDATE sync_link SET pending=? WHERE account=? AND id=? AND version=?
        AND pending IS NULL AND EXISTS(SELECT 1 FROM account WHERE id=? AND active=1)""",
            (job["action"], uid, row["id"], row["version"], uid),
        ).rowcount:
            raise ValueError()
        conn.commit()
        write(token, job, by_id, row)
    if jobs:
        after = listing(token, sync.events(conn, uid))
        plan = sync.reconcile(conn, uid, after)
    return len(plan["jobs"])


def challenge(conn, uid):
    queue = Queue(maxsize=1)
    with CHALLENGE_LOCK:
        CHALLENGES[uid] = queue
    try:
        report(conn, uid, "portal", "otp")
        conn.commit()
        print("Portal verification code requested.", flush=True)
        code = queue.get(timeout=CODE_WINDOW)
        report(conn, uid, "portal", "waiting")
        conn.commit()
        return code
    except Empty:
        print("Portal verification window expired.", flush=True)
        raise campus.SignInRequired() from None
    finally:
        with CHALLENGE_LOCK:
            CHALLENGES.pop(uid, None)


def submit_code(uid, code):
    with CHALLENGE_LOCK:
        q = CHALLENGES.pop(uid, None)
        if not q:
            raise ValueError()
        q.put_nowait(code)


def record_updates(conn, uid, results):
    from .records import VIEWS

    for name in VIEWS:
        value = results.get(name)
        if value is None:
            report(conn, uid, name, "error", 1)
        else:
            save(conn, uid, name, value)
            report(conn, uid, name, "ok")


def record_view(conn, uid, name, limit):
    from .records import VIEWS

    if name not in VIEWS:
        raise ValueError
    row = conn.execute(
        """SELECT r.status,p.status AS portal FROM integration r
        JOIN integration p ON p.account=r.account AND p.name='portal'
        WHERE r.account=? AND r.name=?""",
        (uid, name),
    ).fetchone()
    value = (read(conn, uid, name) if row else None) or {}
    checked = value.get("checked")
    values = value.get("rows", [])
    status = row["status"] if row else "unavailable"
    if status == "ok" and (
        not checked or store.now() - checked > PORTAL_INTERVAL + 180 or row["portal"] not in ("ok", "review")
    ):
        status = "stale"
    return dict(
        scope=name,
        live=False,
        timezone="Asia/Jerusalem",
        checked=checked,
        status=status,
        count=len(values),
        omitted=value.get("omitted", 0),
        partial=status != "ok" or len(values) > limit or bool(value.get("omitted")),
        **{name: values[:limit]},
    )


def run_portal(conn, uid, data):
    from playwright.sync_api import sync_playwright

    with CHALLENGE_LOCK:
        retry = uid in RETRY
        RETRY.discard(uid)
    if data.get("blocked") and not retry:
        return
    if retry:
        report(conn, uid, "portal", "waiting")
        conn.commit()
    started = store.now()
    print("Portal scan started.", flush=True)
    coverage = data.get("coverage", {})
    incomplete = coverage.get("gap", 0) > 0 and (
        "directory" not in data
        or "missing_courses" not in coverage
        or any("row_name" not in item for item in data.get("missing_links", []))
    )
    full = retry or incomplete or started - data.get("last_full", 0) >= 6 * 3600
    wanted = tickets.targets(conn, uid)
    with sync_playwright() as engine:
        browser = campus.browser(engine)
        try:
            try:
                scan = campus.scan(browser, dict(data, _records=True, _tracking=wanted), full)
            except campus.SignInRequired as exc:
                if isinstance(exc, campus.InactivityNotice):
                    print("Portal displayed an inactivity notice.", flush=True)
                else:
                    print("Portal sign-in required.", flush=True)
                if not data.get("credentials"):
                    raise

                # A network failure while loading the form is safe to retry. Once the
                # button is pressed a restart must not cause another SMS.
                def before_submit():
                    data["blocked"] = True
                    save(conn, uid, "portal", data, "waiting")
                    conn.commit()

                page = campus.fresh(browser, {})
                try:
                    campus.sign_in(page, data["credentials"], lambda: challenge(conn, uid), before_submit)
                    campus.open_portal(page, "exams", page.get_by_text(campus.EXAMS, exact=True))
                    data.update(campus.snapshot(page))
                    data.pop("blocked", None)
                    save(conn, uid, "portal", data)
                    conn.commit()
                    print("Portal sign-in completed.", flush=True)
                finally:
                    page.context.close()
                full = True
                scan = campus.scan(browser, dict(data, _records=True, _tracking=wanted), full)
        finally:
            browser.close()
    saved, rows, issues, today, through, stats = scan
    conn.execute("BEGIN IMMEDIATE")
    if not conn.execute("SELECT 1 FROM account WHERE id=? AND active=1", (uid,)).fetchone():
        raise ValueError()
    changes = academic.apply(
        conn,
        uid,
        rows,
        today,
        through,
        scope={"portal", "moodle"} if full and not stats.get("course_failed") else {"portal"},
    )
    if full:
        if not stats.get("course_failed"):
            coverage.pop("course_failed", None)
            data["directory"] = stats.pop("directory", [])
            data["missing_links"] = stats.pop("missing_links", [])
            data["last_full"] = store.now()
            coverage.update(
                full_checked=store.now(), full_lessons=stats["lessons"], full_weeks=stats["weeks"]
            )
        report(
            conn,
            uid,
            "courses",
            "error" if stats.get("course_failed") else "review" if stats["course_issues"] else "ok",
            stats["course_issues"],
        )
    if "_records" in stats:
        record_updates(conn, uid, stats.pop("_records"))
    incoming = stats.pop("_inbox", None)
    if incoming is not None:
        records, failures = incoming
        tickets.persist(conn, uid, wanted, records)
        report(conn, uid, "inbox", "error" if failures == 2 else "review" if failures else "ok", failures)
    coverage.update(stats, last_success=store.now())
    data.update(saved, coverage=coverage)
    data.pop("blocked", None)
    save(conn, uid, "portal", data)
    pending = issues + changes["review"]
    report(conn, uid, "portal", "review" if pending else "ok", pending, due=started + PORTAL_INTERVAL)
    return any(changes[action] for action in ("create", "update", "cancel"))


def poll_portal(conn, uid):
    def current_state():
        row = conn.execute(
            "SELECT status FROM integration WHERE account=? AND name='portal'", (uid,)
        ).fetchone()
        return row[0] if row else None

    previous = current_state()
    if not previous:
        return
    deadline = conn.execute(
        "SELECT next_check FROM integration WHERE account=? AND name='portal'", (uid,)
    ).fetchone()[0]
    changed = None
    data = None
    try:
        data = read(conn, uid, "portal")
        if data:
            # Preserve the time of the actual attempt across blocked polling cycles.
            if data.get("blocked") and previous != "reauth":
                report(conn, uid, "portal", "reauth")
                conn.commit()
            changed = run_portal(conn, uid, data)
        else:
            report(conn, uid, "portal", "reauth")
    except campus.SignInRequired:
        conn.rollback()
        report(conn, uid, "portal", "reauth")
    except Exception:
        conn.rollback()
        if data and data.get("blocked"):
            report(conn, uid, "portal", "reauth")
        else:
            # A failed manual check cannot postpone an earlier scheduled read.
            now = store.now()
            due = min(now + 300, deadline) if deadline and deadline > now else now + 300
            report(conn, uid, "portal", "error", due=due)
    conn.execute("DELETE FROM portal_request WHERE account=?", (uid,))
    conn.commit()
    if changed is not None:
        print("Portal scan completed.", flush=True)
    current = current_state()
    if current != previous and {current, previous} & {"reauth", "error"}:
        warn_portal(current)
    return changed


def warn_portal(state):
    # Log only a generic change in service state, never an account or a request.
    if state == "reauth":
        print("Portal updates paused. Renew access on the private connections page.", flush=True)
    elif state == "error":
        print("Portal update failed. Check the private connections page.", flush=True)
    elif state in ("ok", "review"):
        print("Portal updates resumed.", flush=True)


def sync_account(uid, names):
    with account_lock(uid), store.db() as conn:
        if not conn.execute(
            """SELECT 1 FROM sync_profile p JOIN account a ON a.id=p.account
                WHERE p.account=? AND active=1 AND demo=0""",
            (uid,),
        ).fetchone():
            return
        changed = "portal" in names and poll_portal(conn, uid)
        for name, run in (("moodle", run_feed), ("google", run_google)):
            if name not in names and not (name == "google" and changed):
                continue
            due = store.now() + INTERVAL
            try:
                data = read(conn, uid, name)
                if not data:
                    continue
                before = conn.total_changes
                issues = run(conn, uid, data)
                if name == "moodle" and conn.total_changes > before:
                    changed = True
                report(conn, uid, name, "review" if issues else "ok", issues, due=due)
            except Reconnect:
                conn.rollback()
                report(conn, uid, name, "reauth", due=due)
            except Exception:
                conn.rollback()
                report(conn, uid, name, "error", due=due)
            conn.commit()
        report(conn, uid, "worker", "ok", due=store.now() + PORTAL_INTERVAL)
        conn.execute("DELETE FROM consent WHERE expires<=?", (store.now(),))


def cycle(*, portal=True, providers=True):
    """Explicit operator pass. The service dispatches only due sources."""
    names = ({"portal"} if portal else set()) | ({"moodle", "google"} if providers else set())
    with store.db() as conn:
        accounts = conn.execute("""SELECT account FROM sync_profile JOIN account ON account.id=sync_profile.account
            WHERE active=1 AND demo=0""").fetchall()
    for (uid,) in accounts:
        sync_account(uid, names)


def serve(stop):
    from . import push

    threading.Thread(target=push.serve, args=(stop,), daemon=True).start()
    SCHEDULE.serve(stop, sync_account)
