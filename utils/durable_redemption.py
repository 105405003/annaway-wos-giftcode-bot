"""Durable local SQLite queue and per-FID submission fence.

Designed for one bot process on one persistent filesystem. No Discord objects,
interaction tokens or API credentials are serialized. Uncertain submissions
remain fenced until independently reconciled; no automatic replay.
"""
import json
import sqlite3
import time
from pathlib import Path
from contextlib import closing
from datetime import datetime, timezone, time as clock_time
from utils.gift_redemption_v2 import SUCCESS_STATUSES
from utils.gift_dashboard import ensure_attempts, table_exists

SCHEDULE = (clock_time(0, tzinfo=timezone.utc), clock_time(12, tzinfo=timezone.utc))
RETRY_DELAYS = (300, 900, 1800)
RETRY_RESULTS = {"database_unavailable", "handler_error", "incomplete", "pending"}
DONE_RESULTS = {"complete", "no_eligible", "validated", "known_valid", "invalid", "existing_invalid", "existing_pending"}

def acquire_worker_lock(path):
    """Reject a second bot sharing the local DB, rather than replay its live jobs."""
    import fcntl
    handle = open(str(Path(path).resolve())+".annaway-worker.lock", "a")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        handle.close()
        raise
    return handle

class QueueStore:
    def __init__(self,path="db/giftcode.sqlite"):
        self.path=Path(path).resolve()
        with closing(self.connect()) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS annaway_jobs(
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_key TEXT NOT NULL,
                payload TEXT NOT NULL, guild_id INTEGER, alliance_id INTEGER,
                state TEXT NOT NULL, reason TEXT, created REAL NOT NULL,
                due REAL NOT NULL, updated REAL NOT NULL, retries INTEGER NOT NULL DEFAULT 0
            )""")
            conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS annaway_active_job
                ON annaway_jobs(job_key) WHERE state IN ('queued','running')""")
            conn.execute("CREATE INDEX IF NOT EXISTS annaway_jobs_scope ON annaway_jobs(guild_id,alliance_id,state)")
            conn.execute("""CREATE TABLE IF NOT EXISTS annaway_alerts(
                 job_id INTEGER PRIMARY KEY, claimed_at REAL NOT NULL
            )""")
    def connect(self):
        conn=sqlite3.connect(self.path.as_uri()+"?mode=rw",uri=True,timeout=3)
        conn.execute("PRAGMA synchronous=FULL")
        return conn
    @staticmethod
    def key(item):
        return json.dumps([item["giftcode"],item.get("alliance_id"),item.get("expected_guild")],ensure_ascii=False,separators=(",",":"))
    def enqueue(self,item,now=None):
        now=time.time() if now is None else now
        payload={k:item.get(k) for k in ("giftcode","source","operation_type","alliance_id","target_mode","target_fids","expected_guild","actor_id")}
        with closing(self.connect()) as conn,conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM annaway_jobs WHERE job_key=? AND state IN ('queued','running')",(self.key(item),)).fetchone():
                return None
            cur=conn.execute("""INSERT INTO annaway_jobs(job_key,payload,guild_id,alliance_id,state,created,due,updated)
                               VALUES(?,?,?,?,'queued',?,?,?)""",
                             (self.key(item),json.dumps(payload,ensure_ascii=False),payload["expected_guild"],payload["alliance_id"],now,now,now))
            return cur.lastrowid
    def recover(self,now=None):
        now=time.time() if now is None else now
        with closing(self.connect()) as conn,conn:
            count=conn.execute("UPDATE annaway_jobs SET state='queued',due=?,updated=?,reason='restart' WHERE state='running'",(now,now)).rowcount
            ensure_claims(conn)
            conn.execute("UPDATE annaway_claims SET status='OUTCOME_UNKNOWN',updated=? WHERE status='SENDING'",(now,))
            return count
    def queued(self):
        with closing(self.connect()) as conn:
            rows=conn.execute("SELECT id,payload,created,due,retries,reason FROM annaway_jobs WHERE state='queued' ORDER BY due,id").fetchall()
        result=[]
        for jid,payload,created,due,retries,reason in rows:
            item=json.loads(payload)
            item.update(job_id=jid,timestamp=datetime.fromtimestamp(created),queued_monotonic=time.monotonic()-max(0,time.time()-created),
                        due=due,retries=retries,resumed=reason=="restart" or retries>0,status="queued")
            result.append(item)
        return result
    def start(self,jid,now=None):
        now=time.time() if now is None else now
        with closing(self.connect()) as conn,conn:
            return conn.execute("UPDATE annaway_jobs SET state='running',updated=? WHERE id=? AND state='queued' AND due<=?",(now,jid,now)).rowcount==1
    def finish(self,jid,result,now=None):
        now=time.time() if now is None else now
        with closing(self.connect()) as conn,conn:
            conn.execute("BEGIN IMMEDIATE")
            row=conn.execute("SELECT retries FROM annaway_jobs WHERE id=? AND state='running'",(jid,)).fetchone()
            if not row:
                raise RuntimeError("job no longer running")
            retries=row[0]
            if result in RETRY_RESULTS and retries<len(RETRY_DELAYS):
                conn.execute("UPDATE annaway_jobs SET state='queued',reason=?,retries=?,due=?,updated=? WHERE id=?",
                             (result,retries+1,now+RETRY_DELAYS[retries],now,jid))
                return "queued"
            state="done" if result in DONE_RESULTS else "attention"
            conn.execute("UPDATE annaway_jobs SET state=?,reason=?,updated=? WHERE id=?",(state,result,now,jid))
            return state
    def claim_alert(self,jid):
        # At-most-once notification attempt; if Discord is unavailable, health
        # still exposes attention. Never retry a possibly delivered message.
        with closing(self.connect()) as conn,conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("""SELECT 1 FROM annaway_alerts a JOIN annaway_jobs j ON j.id=a.job_id
                JOIN annaway_jobs current ON current.id=? WHERE j.job_key=current.job_key
                AND j.reason=current.reason AND a.claimed_at>?""",(jid,time.time()-86400)).fetchone():
                return False
            return conn.execute("INSERT OR IGNORE INTO annaway_alerts VALUES(?,?)",(jid,time.time())).rowcount==1

def ensure_claims(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS annaway_claims(
        fid INTEGER NOT NULL,giftcode TEXT NOT NULL,alliance_id INTEGER NOT NULL,
        kid INTEGER NOT NULL,status TEXT NOT NULL,updated REAL NOT NULL,
        PRIMARY KEY(fid,giftcode)
    )""")

def begin_claim(conn,fid,code,aid,kid):
    """Atomic preflight. Return a durable success/hold or commit SENDING before HTTP."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_claims(conn)
        cached=conn.execute("SELECT status FROM user_giftcodes WHERE fid=? AND giftcode=?",(fid,code)).fetchone()
        if cached and cached[0] in SUCCESS_STATUSES:
            return cached[0]
        if table_exists(conn,"gift_redemption_attempts"):
            saved=conn.execute("SELECT status FROM gift_redemption_attempts WHERE fid=? AND giftcode=? AND status IN ('SUCCESS','RECEIVED','SAME TYPE EXCHANGE') LIMIT 1",(fid,code)).fetchone()
            if saved:
                return saved[0]
        row=conn.execute("SELECT status FROM annaway_claims WHERE fid=? AND giftcode=?",(fid,code)).fetchone()
        if row and row[0] in SUCCESS_STATUSES:
            return row[0]
        if row and row[0] in {"SENDING","OUTCOME_UNKNOWN"}:
            return "OUTCOME_UNKNOWN"
        conn.execute("""INSERT INTO annaway_claims VALUES(?,?,?,?,?,?) ON CONFLICT(fid,giftcode)
                     DO UPDATE SET alliance_id=excluded.alliance_id,kid=excluded.kid,status=excluded.status,updated=excluded.updated""",
                     (fid,code,int(aid),kid,"SENDING",time.time()))
    return None

def finish_claim(conn,fid,code,aid,kid,status,delay=0):
    """Commit result, attempt history and legacy success cache in one transaction."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_claims(conn)
        n=conn.execute("UPDATE annaway_claims SET status=?,updated=? WHERE fid=? AND giftcode=? AND status='SENDING'",
                       (status,time.time(),fid,code)).rowcount
        if n!=1:
            raise RuntimeError("submission fence missing")
        ensure_attempts(conn)
        conn.execute("""INSERT INTO gift_redemption_attempts(fid,giftcode,alliance_id,kid,status)
                     VALUES(?,?,?,?,?) ON CONFLICT(fid,giftcode,alliance_id,kid)
                     DO UPDATE SET status=excluded.status,updated_at=CURRENT_TIMESTAMP
                     WHERE gift_redemption_attempts.status NOT IN ('SUCCESS','RECEIVED','SAME TYPE EXCHANGE')""",
                     (fid,code,int(aid),kid,status))
        if status in SUCCESS_STATUSES:
            conn.execute("INSERT OR REPLACE INTO user_giftcodes(fid,giftcode,status) VALUES(?,?,?)",(fid,code,status))
        if delay>0:
            conn.execute("CREATE TABLE IF NOT EXISTS annaway_cooldown(id INTEGER PRIMARY KEY, until REAL NOT NULL)")
            conn.execute("INSERT INTO annaway_cooldown VALUES(1,?) ON CONFLICT(id) DO UPDATE SET until=MAX(annaway_cooldown.until,excluded.until)",(time.time()+delay,))

def read_cooldown(conn):
    if not table_exists(conn,"annaway_cooldown"):
        return 0.0
    row=conn.execute("SELECT until FROM annaway_cooldown WHERE id=1").fetchone()
    return max(0.0,row[0]-time.time()) if row else 0.0

def reconcile_unknown(store,guild,aid,code,fid,actor,received,allowed=None):
    """Explicit operator attestation after independent game verification.
    Never clears SENDING (an outstanding HTTP call may still be running).
    Caller must enforce full admin and current Discord scope.
    """
    from utils.member_management_v2 import RosterError
    from utils.gift_redemption_v2 import normalize_state
    result=store.overview(guild,aid,code,allowed)
    member=next((r for r in result["details"] if r["fid"]==fid),None)
    if not member or member["status"]!="OUTCOME_UNKNOWN" or not normalize_state(member["kid"]):
        raise RosterError("此 FID 不在目前聯盟的待確認名單，或州別尚未確認。")
    kid=normalize_state(member["kid"])
    with closing(store.connect(True)) as conn,conn:
        conn.execute("BEGIN IMMEDIATE")
        row=conn.execute("SELECT status FROM annaway_claims WHERE fid=? AND giftcode=?",(fid,code)).fetchone()
        if not row or row[0]!="OUTCOME_UNKNOWN":
            raise RosterError("結果已變更或請求可能仍在執行，不能解除保護。")
        prior=conn.execute("SELECT status FROM user_giftcodes WHERE fid=? AND giftcode=?",(fid,code)).fetchone()
        if prior and prior[0] in SUCCESS_STATUSES:
            raise RosterError("已存在成功紀錄，無需解除保護。")
        ensure_attempts(conn)
        if conn.execute("SELECT 1 FROM gift_redemption_attempts WHERE fid=? AND giftcode=? AND status IN ('SUCCESS','RECEIVED','SAME TYPE EXCHANGE')",(fid,code)).fetchone():
            raise RosterError("已存在成功紀錄，無需解除保護。")
        status="RECEIVED" if received else "TIMEOUT_RETRY"
        conn.execute("UPDATE annaway_claims SET status=?,alliance_id=?,kid=?,updated=? WHERE fid=? AND giftcode=?",
                     (status,aid,kid,time.time(),fid,code))
        conn.execute("""INSERT INTO gift_redemption_attempts(fid,giftcode,alliance_id,kid,status)
            VALUES(?,?,?,?,?) ON CONFLICT(fid,giftcode,alliance_id,kid)
            DO UPDATE SET status=excluded.status,updated_at=CURRENT_TIMESTAMP""",(fid,code,aid,kid,status))
        if received:
            conn.execute("INSERT OR REPLACE INTO user_giftcodes(fid,giftcode,status) VALUES(?,?,?)",(fid,code,status))
        conn.execute("""CREATE TABLE IF NOT EXISTS annaway_claim_review(
            id INTEGER PRIMARY KEY AUTOINCREMENT, fid INTEGER,giftcode TEXT,guild_id INTEGER,
            alliance_id INTEGER,actor_id INTEGER,result TEXT,reviewed REAL
        )""")
        conn.execute("INSERT INTO annaway_claim_review(fid,giftcode,guild_id,alliance_id,actor_id,result,reviewed) VALUES(?,?,?,?,?,?,?)",
                     (fid,code,guild,aid,actor,status,time.time()))
    return status
