"""Owner-only correspondence. Only matching records leave the portal reader."""

import json
import re
import threading
from collections import Counter
from contextlib import contextmanager

from fastapi import HTTPException

from . import campus, desk, store

FORM_SLOT = threading.BoundedSemaphore(1)
MATCH = re.compile(r"(?i)[a-z0-9][a-z0-9-]{2,35}")
STATES = {
    "נקלטה": "submitted",
    "התקבלה": "submitted",
    "הוגשה": "submitted",
    "פתוחה": "submitted",
    "בטיפול": "processing",
    "ממתינה לטיפול": "processing",
    "הועברה לטיפול": "processing",
    "נענתה": "answered",
    "התקבל מענה": "answered",
    "נסגרה": "closed",
    "סגורה": "closed",
    "הסתיים הטיפול": "closed",
}


def seal(uid, key, kind, value):
    from . import cloud

    return cloud.box().encrypt(json.dumps([uid, key, kind, value]).encode())


def reveal(uid, key, kind, blob, ttl=None):
    from . import cloud

    owner, record, field, value = json.loads(cloud.box().decrypt(blob, ttl=ttl))
    if (owner, record, field) != (uid, key, kind):
        raise ValueError()
    return value


def draft_fields(conn, uid, key, subject, body):
    from . import cloud

    if cloud.profile(conn, uid):
        return seal(uid, key, "subject", subject), seal(uid, key, "body", body)
    return subject, body


def encrypt_existing(conn):
    for uid, key, subject, body in conn.execute("""SELECT d.account,d.id,d.subject,d.body
        FROM draft d JOIN sync_profile p ON d.account=p.account WHERE typeof(d.body)='text'""").fetchall():
        conn.execute(
            "UPDATE draft SET subject=?,body=? WHERE account=? AND id=?",
            (*draft_fields(conn, uid, key, subject, body), uid, key),
        )


def clear(uid, row):
    data = dict(row)
    for key in ("subject", "body"):
        if isinstance(data[key], bytes):
            data[key] = reveal(uid, data["id"], key, data[key])
    return data


def listing(conn, uid):
    active = set(targets(conn, uid).values())
    rows = conn.execute(
        """SELECT d.id,d.category,d.subject,d.body,t.reference,t.state,t.updated AS tracked_at,
        a.result AS delivery,a.started AS attempted
        FROM draft d LEFT JOIN ticket t USING(account,id) LEFT JOIN dispatch a USING(account,id)
        WHERE d.account=? ORDER BY coalesce(t.updated,a.started,d.updated) DESC""",
        (uid,),
    )
    entries = {}
    for row in rows:
        item = clear(uid, row)
        item["auto_tracking"] = item["id"] in active
        item["can_prepare"] = bool(desk.labels(item["category"])) and not (item["delivery"] or item["state"])
        item["history"] = []
        entries[item["id"]] = item
    for r in conn.execute(
        """SELECT id,source,seen,payload FROM ticket_update
        WHERE account=? ORDER BY seq DESC""",
        (uid,),
    ):
        key = r["id"]
        if key in entries and len(entries[key]["history"]) < 30:
            incoming = reveal(uid, key, "update", r["payload"])
            # A personally recorded reply can predate the college's receipt.
            if incoming["reference"] == entries[key]["reference"] or (
                not incoming["reference"] and r["source"].startswith("manual-")
            ):
                entries[key]["history"].append(dict(incoming, source=r["source"], seen=r["seen"]))
    return list(entries.values())


def candidate(conn, uid, key):
    row = conn.execute(
        """SELECT d.id,d.subject,d.body,d.category FROM draft d
        JOIN account u ON u.id=d.account JOIN sync_profile p ON u.id=p.account
        LEFT JOIN ticket t ON t.account=d.account AND t.id=d.id
        LEFT JOIN dispatch a ON a.account=d.account AND a.id=d.id
        WHERE d.account=? AND d.id=? AND u.active=1 AND u.demo=0 AND t.id IS NULL AND a.id IS NULL""",
        (uid, key),
    ).fetchone()
    if row is None:
        raise HTTPException(409)
    data = clear(uid, row)
    if not desk.labels(data["category"]):
        raise HTTPException(422)
    data["text"] = data["subject"] + "\n\n" + data["body"]
    data["digest"] = store.digest(json.dumps([uid, data["category"], data["text"]]))
    return data


def identity(conn, uid):
    from . import cloud

    data = cloud.read(conn, uid, "portal") or {}
    identifier = (data.get("credentials") or {}).get("username", "")
    if not re.fullmatch("[0-9]{9}", identifier):
        raise HTTPException(409)
    return identifier


@contextmanager
def form_session():
    if not FORM_SLOT.acquire(blocking=False):
        raise HTTPException(429)
    try:
        with desk.browser_form() as page:
            yield page
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503) from None
    finally:
        FORM_SLOT.release()


def prepare(conn, uid, key):
    row = candidate(conn, uid, key)
    personal = identity(conn, uid)
    with form_session() as page:
        model = desk.inspect_form(page, row["category"])
    # Signed, short-lived proof binds a preview to this owner, form and draft.
    proof = seal(uid, key, "preview", [row["digest"], store.digest(personal), model]).decode()
    return dict(form=model, proof=proof, description=row["text"], policy=desk.POLICY)


def deliver(conn, uid, key, payload):
    from . import cloud

    row = candidate(conn, uid, key)
    try:
        digest, binding, model = reveal(uid, key, "preview", payload.proof.encode(), ttl=600)
    except Exception:
        raise HTTPException(409) from None
    personal = identity(conn, uid)
    if digest != row["digest"] or binding != store.digest(personal):
        raise HTTPException(409)
    if store.digest(payload.email.lower()) != cloud.profile(conn, uid)[0]:
        raise HTTPException(422)
    if payload.campus not in model["campuses"] or set(payload.extras) - {f["key"] for f in model["extras"]}:
        raise HTTPException(422)
    for spec in model["extras"]:
        value = payload.extras.get(spec["key"], "")
        if (not value and spec["required"]) or (value and spec["options"] and value not in spec["options"]):
            raise HTTPException(422)
    try:
        document = desk.attachment_buffer(model.get("attachments"), payload.attachment)
    except ValueError:
        raise HTTPException(422) from None
    details = dict(
        payload.model_dump(exclude={"proof", "consent", "confirm", "attachment"}), idNumber=personal
    )
    with form_session() as page:
        actual = desk.inspect_form(page, row["category"])
        if actual != model:
            raise HTTPException(409)
        desk.fill(page, model, details, row["text"])
        if document:
            desk.attach(page, document)
        conn.execute("BEGIN IMMEDIATE")
        if (
            candidate(conn, uid, key)["digest"] != digest
            or identity(conn, uid) != personal
            or conn.execute(
                """SELECT 1 FROM dispatch WHERE account=? AND digest=? AND started>?""",
                (uid, digest, store.now() - 86400),
            ).fetchone()
        ):
            raise HTTPException(409)
        # A crash after this durable fence must never cause a second submission.
        conn.execute("INSERT INTO dispatch VALUES(?,?,?,?,?)", (uid, key, digest, store.now(), "unknown"))
        conn.commit()
        try:
            ref = desk.submit(page)
        except Exception:
            return {"result": "unknown"}
        if not ref:
            if ref == "":
                conn.execute("UPDATE dispatch SET result='acknowledged' WHERE account=? AND id=?", (uid, key))
                conn.commit()
            return {"result": "acknowledged" if ref == "" else "unknown"}
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO ticket VALUES(?,?,?,?,?)", (uid, key, ref, "submitted", store.now()))
        conn.execute("UPDATE dispatch SET result='submitted' WHERE account=? AND id=?", (uid, key))
        conn.commit()
        return {"result": "submitted", "reference": ref}


def targets(conn, uid):
    found = [
        (key, ref.upper(), state)
        for key, ref, state in conn.execute("SELECT id,reference,state FROM ticket WHERE account=?", (uid,))
        if MATCH.fullmatch(ref) and any(c.isdigit() for c in ref)
    ]
    counts = Counter(ref for _, ref, _ in found)
    return {ref: key for key, ref, state in found if counts[ref] == 1 and state != "closed"}


def match(text, wanted):
    refs = desk.refs(text)
    return next(iter(refs)) if len(refs) == 1 and refs <= wanted.keys() else None


def status_label(text):
    states = {
        STATES[line]
        for raw in text.splitlines()
        if (line := re.sub(r"^(?:מצב|סטטוס)(?: הפניי?ה| הבקשה)?\s*[:\-]\s*", "", raw.strip())) in STATES
    }
    return next(iter(states)) if len(states) == 1 else None


def appeals(page, wanted):
    campus.open_portal(page, "forumappeal", page.get_by_text("בקשות שהוגשו", exact=True))
    empty = page.get_by_text("לא נמצאו נתונים", exact=True)
    rows = page.locator(
        ".student-forum-appeal .list-wrapper r-collapse:visible, .student-forum-appeal tbody tr:visible"
    )
    rows.first.or_(empty).first.wait_for(timeout=8500)
    if empty.first.is_visible():
        return []
    results = []
    for text in rows.all_inner_texts()[:100]:
        ref = match(text, wanted)
        if ref:
            state = status_label(text)
            response = re.search(r"(?:^|\n)(?:תשוב[הת]|מענה|תגובת המזכירות)\s*[:\-]\s*(.+)", text, re.S)
            if state or response:
                results.append(
                    (ref, "portal", state or "answered", response[1].strip()[:5000] if response else "")
                )
    return results


def messages(page, wanted):
    campus.open_portal(page, "messages", page.get_by_text("הודעות אישיות", exact=True))
    current = page.locator(".messages mat-button-toggle.mat-button-toggle-checked")
    if "הודעות אישיות" not in current.inner_text():
        raise ValueError()
    titles = page.locator(".messages .list .item .message .title:visible")
    empty = page.get_by_text(re.compile("^(אין הודעות|לא נמצאו נתונים|לא קיימות הודעות)"))
    titles.first.or_(empty).first.wait_for(timeout=7000)
    results = []
    subjects = titles.all_inner_texts()[:100]
    counts = Counter(title.strip() for title in subjects)
    for i, title in enumerate(subjects):
        ref = match(title, wanted)
        if not ref:
            continue
        # Multiple replies to one request can have identical subjects. Open
        # each match and only accept a different subject once its body changes.
        view = page.locator(".messages .view")
        body = view.locator(".body")
        before = body.inner_text() if body.count() else ""
        selected = view.locator(".title")
        same = selected.count() and selected.inner_text().strip() == title.strip()
        if not same or counts[title.strip()] > 1:
            if titles.nth(i).inner_text() != title:
                continue
            titles.nth(i).click()
            page.wait_for_timeout(600)
            campus.check_session(page)
            if not same and body.inner_text() == before:
                continue
        if selected.inner_text().strip() != title.strip():
            continue
        text = body.inner_text().strip()
        if text and not (desk.refs(text) - {ref}):
            state = status_label(text)
            if not state and re.search(
                r"^(?:תשובה ל|מענה ל|התקבל מענה)|(?<!טרם )(?<!לא )נענתה[.!]?$", title.strip()
            ):
                state = "answered"
            record = (ref, "messages", state, text[:5000])
            if record not in results:
                results.append(record)
    return results


def inbox(page, wanted):
    records = []
    failures = 0
    for reader in (appeals, messages):
        try:
            records.extend(reader(page, wanted))
        except campus.SignInRequired:
            raise
        except Exception:
            failures += 1
    return records, failures


def record_reply(conn, uid, key, payload):
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute(
        """SELECT t.reference, a.result, a.started FROM draft d
        LEFT JOIN ticket t USING(account,id) LEFT JOIN dispatch a USING(account,id)
        WHERE d.account=? AND d.id=?""",
        (uid, key),
    ).fetchone()
    if not row:
        raise HTTPException(404)
    if row["reference"] is None:
        if row["result"] not in ("unknown", "acknowledged") or payload.reference:
            raise HTTPException(409)
        if row["result"] == "unknown" and row["started"] > store.now() - 90:
            raise HTTPException(409)
        conn.execute("INSERT INTO ticket VALUES(?,?,?,?,?)", (uid, key, "", payload.state, store.now()))
    elif row["reference"] != payload.reference:
        raise HTTPException(409)
    ref = payload.reference.upper()
    if payload.link_reference:
        if (
            ref
            or payload.channel != "email"
            or not MATCH.fullmatch(payload.link_reference)
            or not any(c.isdigit() for c in payload.link_reference)
        ):
            raise HTTPException(422)
        ref = payload.link_reference.upper()
        if conn.execute("SELECT 1 FROM ticket WHERE account=? AND upper(reference)=?", (uid, ref)).fetchone():
            raise HTTPException(409)
        conn.execute("UPDATE ticket SET reference=? WHERE account=? AND id=?", (ref, uid, key))
    if desk.refs(payload.body) - {ref}:
        raise HTTPException(422)
    persist(conn, uid, {ref: key}, [(ref, "manual-" + payload.channel, payload.state, payload.body)])


def persist(conn, uid, wanted, records):
    order = {"submitted": 0, "processing": 1, "answered": 2, "closed": 3}
    for ref, source, state, body in records:
        key = wanted.get(ref)
        if not key:
            continue
        row = conn.execute(
            "SELECT reference,state FROM ticket WHERE account=? AND id=?", (uid, key)
        ).fetchone()
        if not row or row["reference"].upper() != ref:
            continue
        data = dict(reference=row["reference"], state=state, body=body)
        digest = store.digest(json.dumps([uid, key, source, data]))
        cursor = conn.execute(
            """INSERT OR IGNORE INTO ticket_update(account,id,digest,source,seen,payload)
                VALUES(?,?,?,?,?,?)""",
            (uid, key, digest, source, store.now(), seal(uid, key, "update", data)),
        )
        if cursor.rowcount:
            if source in ("portal", "messages"):
                store.alert(conn, uid, "inbox", "reply")
            new_state = state if order.get(state, -1) > order.get(row["state"], -1) else row["state"]
            conn.execute(
                "UPDATE ticket SET state=?,updated=? WHERE account=? AND id=?",
                (new_state, store.now(), uid, key),
            )
