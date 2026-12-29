"""Local gift-code dashboard queries and scoped, current-state attempt records."""
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
import sqlite3

from utils.member_management_v2 import MemberStore, RosterError, state_valid
from utils.gift_redemption_v2 import SUCCESS_STATUSES, RETRYABLE_STATUSES, normalize_state

LABELS = {
    "SUCCESS":"成功", "RECEIVED":"已領過", "SAME TYPE EXCHANGE":"同類獎勵已領",
    "NO_RECORD":"尚無紀錄", "NO_STATE":"待補州別", "TIMEOUT_RETRY":"伺服器限流／暫時錯誤",
    "CONNECTION_ERROR":"連線失敗", "DB_UNAVAILABLE":"資料庫暫時不可用",
    "STATE_MISMATCH":"州別不符", "ROLE_NOT_EXIST":"角色待確認", "ACCESS_DENIED":"存取遭拒",
    "SIGN_ERROR":"請求簽名錯誤", "TIME_ERROR":"禮品碼過期", "CDK_NOT_FOUND":"禮品碼不存在",
    "USAGE_LIMIT":"兌換額度用完", "TOO_SMALL_SPEND_MORE":"熔爐等級不足",
    "TOO_POOR_SPEND_MORE":"儲值條件不足", "TOO_POOR_SPEND_MORE_VIP":"VIP 條件不足",
    "UNKNOWN_API_RESPONSE":"未知 API 回應", "ERROR":"其他錯誤", "NO_LONGER_ELIGIBLE":"條件已變更，略過",
    "OUTCOME_UNKNOWN":"送出結果待確認（禁止自動重送）", "LEGACY_REVIEW":"舊紀錄待確認", "LOGIN_EXPIRED_MID_PROCESS":"登入狀態異常"
}


def ensure_attempts(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS gift_redemption_attempts (
        fid INTEGER NOT NULL, giftcode TEXT NOT NULL, alliance_id INTEGER NOT NULL,
        kid INTEGER NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(fid,giftcode,alliance_id,kid)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS redemption_attempts_alliance_code ON gift_redemption_attempts(alliance_id,giftcode)")


def record_attempt(conn, fid, code, alliance, state, status):
    """Do not overwrite a historical successful claim with a later failure."""
    if not state_valid(state) or not alliance:
        return
    with conn:
        ensure_attempts(conn)
        conn.execute("""INSERT INTO gift_redemption_attempts(fid,giftcode,alliance_id,kid,status)
             VALUES(?,?,?,?,?) ON CONFLICT(fid,giftcode,alliance_id,kid)
             DO UPDATE SET status=excluded.status,updated_at=CURRENT_TIMESTAMP
             WHERE gift_redemption_attempts.status NOT IN ('SUCCESS','RECEIVED','SAME TYPE EXCHANGE')""",
             (fid, code, int(alliance), normalize_state(state), status))


def table_exists(conn,name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone() is not None


def classify_member(row, cached, attempts):
    if cached in SUCCESS_STATUSES:
        return cached
    if not state_valid(row["kid"]):
        return "NO_STATE"
    actual = attempts.get((row["fid"],normalize_state(row["kid"])))
    if actual:
        return actual
    # Older failure rows cannot prove which alliance/state was attempted.
    return "LEGACY_REVIEW" if cached else "NO_RECORD"


def eligible_status(status, mode):
    if mode == "retry":
        return status in RETRYABLE_STATUSES
    if mode == "new":
        return status == "NO_RECORD"
    if mode == "recover":
        return status == "NO_RECORD" or status in RETRYABLE_STATUSES
    return False


class GiftDashboardStore:
    def __init__(self, gifts="db/giftcode.sqlite", roster=None):
        self.gifts = Path(gifts).resolve()
        self.roster = roster or MemberStore()

    def connect(self, write=False):
        return sqlite3.connect(self.gifts.as_uri()+("?mode=rw" if write else "?mode=ro"),uri=True,timeout=2)

    def codes(self):
        with closing(self.connect()) as conn:
            return [{"code":c,"date":d,"validation":v or "pending"} for c,d,v in conn.execute(
                "SELECT giftcode,date,validation_status FROM gift_codes ORDER BY date DESC,giftcode").fetchall()]

    def overview(self, guild, aid, code=None, allowed=None):
        alliance, rows = self.roster.members(guild,aid,allowed)
        with closing(self.connect()) as conn:
            conn.execute("BEGIN")
            return self.snapshot_overview(conn, alliance, rows, code)

    def snapshot_overview(self, conn, alliance, rows, code=None):
        """The same classification for callers with an existing read transaction."""
        aid=alliance["alliance_id"]
        auto=False
        auto_row=conn.execute("SELECT status FROM giftcodecontrol WHERE alliance_id=?",(aid,)).fetchone()
        auto=bool(auto_row and auto_row[0]==1)
        if code is None:
            return {"alliance":alliance,"total":len(rows),"missing":sum(not state_valid(r["kid"]) for r in rows),"auto":auto}
        entry=conn.execute("SELECT date,validation_status FROM gift_codes WHERE giftcode=?",(code,)).fetchone()
        if not entry:
            raise RosterError("禮品碼已不存在，請重新選擇。")
        cached={}
        fids=[r["fid"] for r in rows]
        attempts={}
        has_attempts=table_exists(conn,"gift_redemption_attempts")
        has_fence=table_exists(conn,"annaway_claims")
        fences={}
        for index in range(0,len(fids),300):
            chunk=fids[index:index+300]
            placeholders=",".join("?"*len(chunk))
            cached.update(conn.execute(f"SELECT fid,status FROM user_giftcodes WHERE giftcode=? AND fid IN ({placeholders})",
                                      (code,*chunk)).fetchall())
            if has_attempts:
                # Successful claims are FID-wide even after migration. A success
                # in the attempt journal can recover a missing legacy cache row.
                for fid,status in conn.execute(f"SELECT fid,status FROM gift_redemption_attempts WHERE giftcode=? "
                    f"AND fid IN ({placeholders}) AND status IN ('SUCCESS','RECEIVED','SAME TYPE EXCHANGE')",
                    (code,*chunk)):
                    if cached.get(fid) not in SUCCESS_STATUSES:
                        cached[fid]=status
                for fid,kid,status,updated in conn.execute(f"SELECT fid,kid,status,updated_at FROM gift_redemption_attempts "
                    f"WHERE giftcode=? AND alliance_id=? AND fid IN ({placeholders})",(code,aid,*chunk)):
                    attempts[(fid,kid)]=(status,updated)
            if has_fence:
                for fid,status in conn.execute(f"SELECT fid,status FROM annaway_claims WHERE giftcode=? AND fid IN ({placeholders})",(code,*chunk)):
                    if status in SUCCESS_STATUSES:
                        cached[fid]=status
                    elif status in {"SENDING","OUTCOME_UNKNOWN"}:
                        fences[fid]="OUTCOME_UNKNOWN"
        by_state=defaultdict(Counter)
        details=[]
        last=None
        statuses={k:v[0] for k,v in attempts.items()}
        for r in rows:
            state=normalize_state(r["kid"]) if state_valid(r["kid"]) else None
            status=classify_member(r,cached.get(r["fid"]),statuses)
            if status not in SUCCESS_STATUSES and r["fid"] in fences:
                status=fences[r["fid"]]
            updated=attempts.get((r["fid"],state),(None,None))[1]
            if updated and (last is None or updated>last):
                last=updated
            by_state[state][status]+=1
            details.append(dict(r,status=status,state=state,updated=updated))
        return {"alliance":alliance,"total":len(rows),"auto":auto,"code":code,"date":entry[0],
                "validation":entry[1] or "pending","counts":Counter(r["status"] for r in details),
                "states":dict(by_state),"details":details,"last":last,
                "missing":sum(not state_valid(r["kid"]) for r in rows)}

    def eligible(self,guild,aid,code,mode,allowed=None):
        result=self.overview(guild,aid,code,allowed)
        if result["validation"]!="validated":
            return []
        return [r["fid"] for r in result["details"] if r["state"] is not None and eligible_status(r["status"],mode)]

    def set_auto(self,guild,aid,enabled,allowed=None):
        self.roster.members(guild,aid,allowed)
        with closing(self.connect(True)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("UPDATE giftcodecontrol SET status=? WHERE alliance_id=?",(int(enabled),aid)).rowcount:
                conn.execute("INSERT INTO giftcodecontrol(alliance_id,status) VALUES(?,?)",(aid,int(enabled)))
