"""One scheduler for the single-process service. All deadlines are per account and source."""

import threading
from collections import defaultdict
from weakref import WeakValueDictionary

from . import store

SOURCES = frozenset({"portal", "google", "moodle"})
GUARD = threading.Lock()
LOCKS = WeakValueDictionary()


def account_lock(uid):
    with GUARD:
        return LOCKS.setdefault(uid, threading.RLock())


def request_portal(conn, uid):
    """Let an operator request a regular refresh in the running service, never a second writer."""
    return bool(
        conn.execute(
            """
        INSERT INTO portal_request(account,requested)
        SELECT i.account,? FROM integration i JOIN account a ON a.id=i.account
        WHERE i.account=? AND i.name='portal' AND i.status IN ('ok','review')
            AND i.data IS NOT NULL AND a.active=1 AND a.demo=0
        ON CONFLICT(account) DO UPDATE SET requested=excluded.requested""",
            (store.now(), uid),
        ).rowcount
    )


class Scheduler:
    def __init__(self):
        self.wake = threading.Event()
        self.guard = threading.Lock()
        self.pending = defaultdict(set)
        self.running = {}
        self.backoff = {}

    def request(self, uid, names=SOURCES, *, changed=False):
        # A second click joins a running read. New inputs must be processed even
        # when an older read is in flight.
        with self.guard:
            needed = set(names)
            if not changed:
                needed.difference_update(self.running.get(uid, ()))
            if not needed:
                return False
            self.pending[uid].update(needed)
            self.wake.set()
            return True

    def reserve(self):
        """Return a batch to start now, plus a bounded sleep for profile discovery."""
        with self.guard:
            if len(self.running) >= 2:
                return [], 60
            with store.db() as conn:
                rows = conn.execute("""
                    SELECT p.account, i.name, i.next_check, i.status, q.requested
                    FROM sync_profile p JOIN account a ON a.id=p.account
                    LEFT JOIN integration i ON i.account=p.account
                        AND (i.name='worker' OR (i.name IN ('portal','google','moodle','gmail') AND i.data IS NOT NULL))
                    LEFT JOIN portal_request q ON q.account=i.account AND i.name='portal'
                    WHERE a.active=1 AND a.demo=0
                    ORDER BY i.next_check, p.account""").fetchall()
            now = store.now()
            wait = 60
            active = {r["account"] for r in rows}
            for uid in (self.pending.keys() | self.backoff.keys()) - active:
                self.pending.pop(uid, None)
                self.backoff.pop(uid, None)
            jobs = defaultdict(set)
            for uid, name, deadline, status, requested in rows:
                if uid in self.running:
                    continue
                if self.backoff.get(uid, 0) > now:
                    wait = min(wait, self.backoff[uid] - now)
                    continue
                if uid in self.pending:
                    jobs[uid].update(self.pending[uid])
                if name in ("portal", "gmail") and status == "reauth":
                    continue
                if not deadline or deadline <= now or (requested and now - requested < 300):
                    jobs[uid].add(name or "worker")
                else:
                    wait = min(wait, deadline - now)
            batch = []
            for uid, names in jobs.items():
                self.pending.pop(uid, None)
                self.running[uid] = names
                batch.append((uid, names))
                if len(self.running) >= 2:
                    break
            return batch, wait

    def execute(self, run, uid, names):
        failed = False
        try:
            run(uid, names)
        except Exception:
            failed = True
            print("Cloud cycle failed. Check private storage.", flush=True)
        finally:
            with self.guard:
                if failed:
                    self.backoff[uid] = store.now() + 60
                else:
                    self.backoff.pop(uid, None)
                self.running.pop(uid, None)
                self.wake.set()

    def serve(self, stop, run):
        while not stop.is_set():
            self.wake.clear()
            try:
                batch, delay = self.reserve()
                for uid, names in batch:
                    if stop.is_set():
                        return
                    threading.Thread(target=self.execute, args=(run, uid, names), daemon=True).start()
            except Exception:
                print("Cloud cycle failed. Check private storage.", flush=True)
                delay = 30
            if not stop.is_set():
                self.wake.wait(delay)
