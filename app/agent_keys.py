"""Operator-only key handoff over a private pipe. No HTTP enrollment or refresh."""

import json
import re
import secrets
import sys

from . import cloud, store

AREAS = {
    "schedule": "all",
    "changes": "changes",
    "courses": "courses",
    "tickets": "tickets",
    "health": "health",
}
RECORDS = {"grades": "grades", "messages": "messages", "documents": "documents"}
SCOPES = {**AREAS, **RECORDS}
LIFETIME = 86400
RENEW_BEFORE = 3600
OVERLAP = 90


def adopt(db, client, ids, digests, now):
    # Preserve the identifier already displayed to the owner. A label is not proof of a link.
    owners = set()
    for area in ids:
        category = SCOPES[area]
        key = digests.get(area)
        if not key or key[:24] != ids[area]:
            raise ValueError
        row = db.execute(
            """SELECT g.account,g.expires FROM grant_key g JOIN agent_policy USING(digest)
            JOIN account a ON a.id=g.account JOIN sync_profile p ON p.account=g.account
            WHERE digest=? AND label=? AND category=? AND kind='schedule:read'
            AND g.expires>? AND a.active=1 AND a.demo=0""",
            (key, client + " / " + area, category, now),
        ).fetchone()
        if not row:
            raise ValueError
        owners.add(row["account"])
        if len(owners) != 1:
            raise ValueError
        db.execute(
            """INSERT INTO agent_connection(id,account,client,category,digest,expires)
            VALUES(?,?,?,?,?,?)""",
            (ids[area], row["account"], client, category, key, row["expires"]),
        )
        db.execute("DELETE FROM grant_key WHERE digest=?", (key,))


def handoff(db, operation, data):
    client, ids, digests = data["client"], data["ids"], data["digests"]
    if (
        not cloud.enabled()
        or operation not in ("adopt", "rotate", "confirm")
        or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,23}", client)
        or ids.keys() not in (AREAS.keys(), RECORDS.keys(), SCOPES.keys())
        or len(set(ids.values())) != len(ids)
        or not all(re.fullmatch("[a-f0-9]{24}", v) for v in ids.values())
        or not digests.keys() <= ids.keys()
        or not all(re.fullmatch("[a-f0-9]{64}", v) for v in digests.values())
    ):
        raise ValueError
    db.execute("BEGIN IMMEDIATE")
    now = store.now()
    if operation == "adopt":
        adopt(db, client, ids, digests, now)
        return {"adopted": len(ids)}

    result = {"keys": {}, "revoked": [], "pending": []}
    owners = set()
    for area in ids:
        category = SCOPES[area]
        row = db.execute(
            """SELECT c.* FROM agent_connection c JOIN account a ON a.id=c.account
            JOIN sync_profile p ON p.account=c.account
            WHERE c.id=? AND c.client=? AND c.category=? AND a.active=1 AND a.demo=0""",
            (ids[area], client, category),
        ).fetchone()
        if not row:
            result["revoked"].append(area)
            continue
        owners.add(row["account"])
        if len(owners) != 1:
            raise ValueError
        current = digests.get(area) == row["digest"]
        if operation == "confirm":
            if not current or row["expires"] <= now:
                raise ValueError
            db.execute(
                "UPDATE agent_connection SET previous_until=min(previous_until,?) WHERE id=?",
                (now + OVERLAP, row["id"]),
            )
            continue
        # Replace an adopted key on the first timer tick. Later keys rotate on expiry approach.
        if current and row["expires"] > now + RENEW_BEFORE and row["digest"][:24] != row["id"]:
            if (row["previous_until"] or 0) > now + OVERLAP:
                result["pending"].append(area)
            continue
        # An interrupted publish must preserve the key the reader still has, without extending it.
        previous, until = (
            (row["digest"], row["expires"]) if current else (row["previous"], row["previous_until"])
        )
        if (until or 0) <= now:
            previous = until = None
        token = secrets.token_urlsafe(32)
        db.execute(
            """UPDATE agent_connection SET digest=?,expires=?,previous=?,previous_until=? WHERE id=?""",
            (store.digest(token), now + LIFETIME, previous, until, row["id"]),
        )
        result["keys"][area] = token
    return result


def main():
    if sys.stdin.isatty() or sys.stdout.isatty() or len(sys.argv) != 2:
        raise SystemExit("A private input and output pipe is required")
    try:
        data = json.loads(sys.stdin.buffer.read(8192))
        with store.db() as db:
            reply = handoff(db, sys.argv[1], data)
        json.dump(reply, sys.stdout)
    except Exception:
        raise SystemExit("Key handoff failed") from None


if __name__ == "__main__":
    main()
