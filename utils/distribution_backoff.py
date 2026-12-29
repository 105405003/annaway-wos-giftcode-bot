"""Durable per-code fence for external catalogue publication, not game claims."""
import math
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

WAIT_SECONDS = 3600
TABLE = "annaway_distribution_push"
STATES = {"reserved", "deferred", "confirmed"}
REASONS = {"check_uncertain", "push_uncertain", "rate_limit", "transport",
           "rejected", "local_changed", "remote_present", "published"}

class DistributionGuard:
    def __init__(self, path="db/giftcode.sqlite"):
        self.path = Path(path).resolve()
        with closing(self.connect()) as c, c:
            c.execute("""CREATE TABLE IF NOT EXISTS annaway_distribution_push(
                giftcode TEXT PRIMARY KEY, token TEXT NOT NULL,
                status TEXT NOT NULL, reason TEXT, updated REAL NOT NULL,
                next_at REAL NOT NULL)""")

    def connect(self):
        c = sqlite3.connect(self.path.as_uri()+"?mode=rw", uri=True, timeout=2)
        c.execute("PRAGMA synchronous=FULL")
        return c

    def reserve(self, code, now=None):
        """Atomically verify the local code and reserve before any check/POST."""
        now = time.time() if now is None else now
        token = secrets.token_hex(16)
        with closing(self.connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM annaway_distribution_push WHERE reason='rate_limit' AND next_at>? LIMIT 1",(now,)).fetchone():
                return None
            local = c.execute("SELECT date,validation_status FROM gift_codes WHERE giftcode=?", (code,)).fetchone()
            if not local or local[1] != "validated":
                return None
            row = c.execute("SELECT next_at FROM annaway_distribution_push WHERE giftcode=?", (code,)).fetchone()
            if row and row[0] > now:
                return None
            c.execute("""INSERT INTO annaway_distribution_push(giftcode,token,status,reason,updated,next_at)
                VALUES(?,?,'reserved',NULL,?,?)
                ON CONFLICT(giftcode) DO UPDATE SET token=excluded.token,status=excluded.status,
                reason=NULL,updated=excluded.updated,next_at=excluded.next_at""",
                (code,token,now,now+WAIT_SECONDS))
            # Remove old history for no-longer-relevant codes without touching the library.
            c.execute("""DELETE FROM annaway_distribution_push WHERE next_at<=? AND updated<?
                AND NOT EXISTS(SELECT 1 FROM gift_codes g WHERE g.giftcode=annaway_distribution_push.giftcode AND g.validation_status='validated')""",
                (now,now-90*86400))
            return token, local[0]

    def still_valid(self, code, token, now=None):
        now = time.time() if now is None else now
        with closing(self.connect()) as c:
            return c.execute("""SELECT 1 FROM annaway_distribution_push p JOIN gift_codes g ON p.giftcode=g.giftcode
                WHERE p.giftcode=? AND p.token=? AND p.status='reserved' AND p.next_at>?
                AND g.validation_status='validated' AND NOT EXISTS(SELECT 1 FROM annaway_distribution_push
                WHERE reason='rate_limit' AND next_at>?)""",(code,token,now,now)).fetchone() is not None

    def finish(self, code, token, status, reason, retry_after=0, now=None):
        """Stale tasks cannot clear another reservation; never change game validity."""
        if status not in STATES-{"reserved"} or reason not in REASONS:
            raise ValueError("invalid catalogue outcome")
        now = time.time() if now is None else now
        delay=float(retry_after or 0)
        if not math.isfinite(delay) or delay<0:
            delay=0
        with closing(self.connect()) as c, c:
            return c.execute("""UPDATE annaway_distribution_push SET status=?,reason=?,updated=?,next_at=MAX(next_at,?)
                 WHERE giftcode=? AND token=? AND status='reserved'""",
                 (status,reason,now,now+max(WAIT_SECONDS,delay),code,token)).rowcount==1

def summary(path="db/giftcode.sqlite", now=None):
    """Read-only bounded aggregate; never expose code names, tokens or other guilds."""
    now=time.time() if now is None else now
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(TABLE,)).fetchone():
            return None
        rows=c.execute("""SELECT p.status,COUNT(*),MIN(p.next_at) FROM annaway_distribution_push p
            JOIN gift_codes g ON g.giftcode=p.giftcode WHERE g.validation_status='validated' AND p.next_at>?
            GROUP BY p.status""",(now,)).fetchall()
        counts={status:count for status,count,_ in rows if status in STATES}
        next_at=min((due for status,_,due in rows if status in {"reserved","deferred"}),default=None)
        pause=c.execute("SELECT MAX(next_at) FROM annaway_distribution_push WHERE reason='rate_limit' AND next_at>?",(now,)).fetchone()[0]
        return {"pause":pause,"waiting":counts.get("deferred",0),"uncertain":counts.get("reserved",0),
                "confirmed":counts.get("confirmed",0),"next":next_at}
