"""Deliver a content-free Web Push wake-up. Details stay behind the owner session."""

import base64
import os
import re
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec

from . import cloud, store, tickets

ENDPOINT = re.compile(
    r"https://(?:fcm\.googleapis\.com/fcm/send/|updates\.push\.services\.mozilla\.com/wpush/v[12]/|web\.push\.apple\.com/)[A-Za-z0-9_:.-]{16,1800}"
)


def identity(db, uid, *, create=False):
    row = db.execute("SELECT secret FROM push_identity WHERE account=?", (uid,)).fetchone()
    if not row and create:
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()).decode()
        db.execute(
            "INSERT OR IGNORE INTO push_identity VALUES(?,?)", (uid, tickets.seal(uid, "push", "key", pem))
        )
        return identity(db, uid)
    if not row:
        raise ValueError()
    pem = tickets.reveal(uid, "push", "key", row[0])
    key = ser.load_pem_private_key(pem.encode(), None)
    raw = key.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint)
    return key, base64.urlsafe_b64encode(raw).decode().rstrip("=")


def subscribe(db, uid, endpoint):
    if not ENDPOINT.fullmatch(endpoint):
        raise ValueError()
    db.execute("BEGIN IMMEDIATE")
    identity(db, uid)
    digest = store.digest(endpoint)
    prior = db.execute("SELECT account FROM push_device WHERE digest=?", (digest,)).fetchone()
    if prior:
        if prior[0] != uid:
            raise ValueError()
        return digest
    if db.execute("SELECT count(*) FROM push_device WHERE account=?", (uid,)).fetchone()[0] >= 5:
        raise ValueError()
    cursor = db.execute("SELECT coalesce(max(seq),0) FROM alert WHERE account=?", (uid,)).fetchone()[0]
    db.execute(
        "INSERT INTO push_device(digest,account,endpoint,cursor) VALUES(?,?,?,?)",
        (digest, uid, tickets.seal(uid, digest, "endpoint", endpoint), cursor),
    )
    return digest


def send(endpoint, identity_pair):
    if not ENDPOINT.fullmatch(endpoint):
        raise ValueError()
    key, public = identity_pair
    token = jwt.encode(
        {
            "aud": "https://" + urlsplit(endpoint).netloc,
            "exp": store.now() + 900,
            "sub": os.environ["PUBLIC_ORIGIN"],
        },
        key,
        algorithm="ES256",
    )
    req = urllib.request.Request(
        endpoint,
        method="POST",
        data=b"",
        headers={
            "Authorization": f"vapid t={token}, k={public}",
            "TTL": "300",
            "Urgency": "high",
            "Topic": "student-updates",
        },
    )
    try:
        with urllib.request.build_opener(cloud.NoRedirect()).open(req, timeout=6) as response:
            return response.status
    except urllib.error.HTTPError as e:
        return e.code


def deliver():
    with store.db() as db:
        devices = db.execute(
            """SELECT d.*, max(a.seq) AS target FROM push_device d
            JOIN account u ON d.account=u.id JOIN sync_profile p ON p.account=d.account
            JOIN alert a ON a.account=d.account AND a.seq>d.cursor AND a.unread=1
            WHERE u.active=1 AND u.demo=0 AND d.retry<=?
            GROUP BY d.digest ORDER BY d.retry LIMIT 20""",
            (store.now(),),
        ).fetchall()
        for item in devices:
            uid, digest = item["account"], item["digest"]
            try:
                endpoint = tickets.reveal(uid, digest, "endpoint", item["endpoint"])
                status = send(endpoint, identity(db, uid))
            except Exception:
                status = 0
            if status in (404, 410):
                db.execute("DELETE FROM push_device WHERE digest=? AND account=?", (digest, uid))
            elif 200 <= status < 300:
                db.execute(
                    "UPDATE push_device SET cursor=?,failures=0,retry=0 WHERE digest=? AND account=?",
                    (item["target"], digest, uid),
                )
            else:
                retry = store.now() + min(3600, 30 * 2 ** min(7, item["failures"]))
                db.execute(
                    "UPDATE push_device SET retry=?,failures=failures+1 WHERE digest=? AND account=?",
                    (retry, digest, uid),
                )
            db.commit()


def serve(stop):
    while not stop.wait(15):
        try:
            deliver()
        except Exception:
            print("Notification delivery unavailable.", flush=True)
