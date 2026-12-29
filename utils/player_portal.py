"""Phase 14: local, consent-based player identity and read-only reward history."""
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from utils.member_management_v2 import MemberStore, RosterError, positive, member_fields
from utils.gift_redemption_v2 import SUCCESS_STATUSES, normalize_state
from utils.gift_dashboard import table_exists, classify_member
from utils import roster_audit

REQUEST_TTL=7*86400
MAX_PENDING=5
MAX_DAILY=10
MAX_CODES=50
MAX_LINKS=10

class PlayerStore:
    def __init__(self, roster=None, gifts="db/giftcode.sqlite"):
        self.roster=roster or MemberStore()
        self.gifts=Path(gifts).resolve()

    def ensure(self):
        with self.roster.connect(True) as c:
            c.execute("""CREATE TABLE IF NOT EXISTS annaway_player_requests(
                id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, alliance_id INTEGER NOT NULL,
                discord_id INTEGER NOT NULL, fid INTEGER NOT NULL, nickname TEXT NOT NULL,
                kid INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                created REAL NOT NULL, resolved REAL, reviewer INTEGER)""")
            c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS annaway_player_pending_actor
                ON annaway_player_requests(guild_id,discord_id,fid) WHERE status='pending'""")
            c.execute("""CREATE INDEX IF NOT EXISTS annaway_player_request_scope
                ON annaway_player_requests(guild_id,alliance_id,status,created)""")
            c.execute("""CREATE TABLE IF NOT EXISTS annaway_player_links(
                fid INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, alliance_id INTEGER NOT NULL,
                discord_id INTEGER NOT NULL, kid INTEGER NOT NULL, verified REAL NOT NULL,
                reviewer INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1,
                ended REAL, ended_by INTEGER)""")
            c.execute("""CREATE INDEX IF NOT EXISTS annaway_player_links_owner
                ON annaway_player_links(guild_id,discord_id,active)""")
            # Revoke only the new link metadata, not existing member/reward rows.
            # AFTER INSERT also fences legacy INSERT OR REPLACE without relying
            # on SQLite recursive_triggers. The approved link is written after
            # creating a roster entry, in the same transaction.
            for name,event,ref,when in (
                ("annaway_player_roster_delete","DELETE","OLD",""),
                ("annaway_player_roster_insert","INSERT","NEW",""),
                ("annaway_player_roster_change","UPDATE OF fid,alliance,kid","OLD",
                 " WHEN OLD.fid IS NOT NEW.fid OR OLD.alliance IS NOT NEW.alliance OR OLD.kid IS NOT NEW.kid"),
            ):
                c.execute(f"""CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} ON users{when}
                    BEGIN UPDATE annaway_player_links SET active=0,ended=CAST(strftime('%s','now') AS REAL),ended_by=NULL
                    WHERE active=1 AND (fid={ref}.fid{ " OR fid=NEW.fid" if name=="annaway_player_roster_change" else ""}); END""")

    @staticmethod
    def ready(c):
        return all(table_exists(c,t) for t in ("annaway_player_requests","annaway_player_links"))

    @staticmethod
    def require_ready(c):
        if not PlayerStore.ready(c):
            raise RosterError("玩家中心尚未就緒，請聯絡管理員。")

    def assert_ready(self):
        with self.roster.connect() as c:
            self.require_ready(c)

    @staticmethod
    def expire(c,now):
        c.execute("UPDATE annaway_player_requests SET status='expired',resolved=? WHERE status='pending' AND created<=?",
                  (now,now-REQUEST_TTL))

    def submit(self,guild,aid,actor,fid,name,state,now=None):
        now=time.time() if now is None else now
        fid=positive(fid,"FID"); actor=positive(actor,"Discord 帳號")
        name,state,_=member_fields(name,state)
        with self.roster.connect(True) as c:
            self.require_ready(c); self.roster.check_alliance(c,guild,aid)
            self.expire(c,now)
            mine=c.execute("SELECT id FROM annaway_player_requests WHERE guild_id=? AND discord_id=? AND fid=? AND status='pending'",
                           (guild,actor,fid)).fetchone()
            if mine:return "pending"
            if c.execute("SELECT COUNT(*) FROM annaway_player_requests WHERE discord_id=? AND status='pending'",(actor,)).fetchone()[0]>=MAX_PENDING:
                raise RosterError("待審申請已達上限，請先撤回或等待審核。")
            if c.execute("SELECT COUNT(*) FROM annaway_player_requests WHERE discord_id=? AND created>?",(actor,now-86400)).fetchone()[0]>=MAX_DAILY:
                raise RosterError("今日申請次數已達上限，請稍後再試。")
            # Do not check/return another person's FID or whether it exists.
            c.execute("""INSERT INTO annaway_player_requests(guild_id,alliance_id,discord_id,fid,nickname,kid,created)
                         VALUES(?,?,?,?,?,?,?)""",(guild,aid,actor,fid,name,state,now))
            return "submitted"

    def requests(self,guild,actor,now=None):
        now=time.time() if now is None else now
        with self.roster.connect() as c:
            self.require_ready(c)
            rows=c.execute("""SELECT r.id,r.fid,r.nickname,r.kid,r.status,r.created,a.name AS alliance
                FROM annaway_player_requests r LEFT JOIN roster_alliances.alliance_list a
                ON a.alliance_id=r.alliance_id AND a.discord_server_id=r.guild_id
                WHERE r.guild_id=? AND r.discord_id=? ORDER BY r.created DESC,r.id DESC LIMIT 50""",(guild,actor)).fetchall()
            return [dict(r)|{"status":"expired" if r["status"]=="pending" and r["created"]<=now-REQUEST_TTL else r["status"]} for r in rows]

    def cancel(self,guild,actor,rid,now=None):
        now=time.time() if now is None else now
        with self.roster.connect(True) as c:
            self.require_ready(c)
            n=c.execute("""UPDATE annaway_player_requests SET status='cancelled',resolved=?
                WHERE id=? AND guild_id=? AND discord_id=? AND status='pending' AND created>?""",
                (now,rid,guild,actor,now-REQUEST_TTL)).rowcount
            if not n:raise RosterError("申請已處理、逾期或不存在。")

    def review_rows(self,guild,allowed=None,now=None):
        now=time.time() if now is None else now
        with self.roster.connect() as c:
            # Old installation/failed initialization: member hub can still open.
            if not self.ready(c):return []
            rows=c.execute("""SELECT r.id,r.fid,r.nickname,r.kid,r.discord_id,r.alliance_id,a.name AS alliance
                FROM annaway_player_requests r JOIN roster_alliances.alliance_list a
                ON a.alliance_id=r.alliance_id AND a.discord_server_id=r.guild_id
                WHERE r.guild_id=? AND r.status='pending' AND r.created>? ORDER BY r.created,r.id""",
                (guild,now-REQUEST_TTL)).fetchall()
            return [dict(r) for r in rows if allowed is None or r["alliance_id"] in allowed]

    def review_history(self,guild,allowed=None,now=None):
        """Latest 50 resolved applications in the reviewer's live alliance scope."""
        now=time.time() if now is None else now
        with self.roster.connect() as c:
            self.require_ready(c)
            rows=c.execute("""SELECT r.id,r.fid,r.nickname,r.kid,r.discord_id,r.alliance_id,
                    r.status,r.created,r.resolved,r.reviewer,a.name AS alliance
                FROM annaway_player_requests r JOIN roster_alliances.alliance_list a
                ON a.alliance_id=r.alliance_id AND a.discord_server_id=r.guild_id
                WHERE r.guild_id=? AND (r.status<>'pending' OR r.created<=?)
                ORDER BY COALESCE(r.resolved,r.created+?) DESC,r.id DESC""",
                (guild,now-REQUEST_TTL,REQUEST_TTL))
            result=[]
            for r in rows:
                if allowed is not None and r["alliance_id"] not in allowed:continue
                result.append(dict(r)|{"status":"expired" if r["status"]=="pending" else r["status"]})
                if len(result)>=50:break
            return result

    def review(self,guild,rid,actor,allowed=None,*,approve,verified=False,now=None):
        now=time.time() if now is None else now
        actor=positive(actor,"審核者")
        with self.roster.connect(True) as c:
            self.require_ready(c)
            r=c.execute("SELECT * FROM annaway_player_requests WHERE id=? AND guild_id=? AND status='pending' AND created>?",
                        (rid,guild,now-REQUEST_TTL)).fetchone()
            if not r:raise RosterError("申請已處理、逾期或不存在。")
            self.roster.check_alliance(c,guild,r["alliance_id"],allowed)
            if approve and (not verified or actor==r["discord_id"]):
                raise RosterError("必須由另一位有權限管理員核實本人身分後才能核准。")
            if not approve:
                c.execute("UPDATE annaway_player_requests SET status='rejected',resolved=?,reviewer=? WHERE id=?",(now,actor,rid))
                return "rejected"
            current=self.roster.current_fid(c,r["fid"])
            if current is not None and (str(current["alliance"])!=str(r["alliance_id"]) or normalize_state(current["kid"])!=r["kid"]):
                raise RosterError("名單資料不符，請使用既有成員編輯／移轉流程確認後再審核。")
            old=c.execute("SELECT * FROM annaway_player_links WHERE fid=? AND active=1",(r["fid"],)).fetchone()
            if old:
                # Whole-alliance guild reassignment does not touch users.sqlite.
                # A link that no longer grants access must not block a manually
                # verified new registration in the current owning guild.
                old_binding=self.roster.current_binding(c,old["alliance_id"])
                live=(current is not None and str(current["alliance"])==str(old["alliance_id"])
                      and normalize_state(current["kid"])==old["kid"] and old_binding is not None
                      and old_binding["discord_server_id"]==old["guild_id"])
                if live and (old["discord_id"]!=r["discord_id"] or old["guild_id"]!=guild or old["alliance_id"]!=r["alliance_id"]):
                    raise RosterError("無法核准此綁定；需先由原有權限方或本人解除現有綁定。")
                if not live:
                    c.execute("UPDATE annaway_player_links SET active=0,ended=?,ended_by=? WHERE fid=?",(now,actor,r["fid"]))
            count=c.execute("""SELECT COUNT(*) FROM annaway_player_links l JOIN users u ON u.fid=l.fid
                JOIN roster_alliances.alliance_list a ON a.alliance_id=l.alliance_id
                WHERE l.discord_id=? AND l.active=1 AND l.fid<>? AND a.discord_server_id=l.guild_id
                AND CAST(u.alliance AS TEXT)=CAST(l.alliance_id AS TEXT) AND CAST(u.kid AS TEXT)=CAST(l.kid AS TEXT)""",
                (r["discord_id"],r["fid"])).fetchone()[0]
            if count>=MAX_LINKS:raise RosterError("已達綁定角色上限，請先解除不用的角色。")
            if current is None:
                if table_exists(c,"member_move_requests") and c.execute(
                    "SELECT 1 FROM member_move_requests WHERE fid=? AND status='pending'",(r["fid"],)).fetchone():
                    raise RosterError("名單需先完成既有登記／移轉審核。")
                c.execute("INSERT INTO users(fid,nickname,kid,furnace_lv,alliance) VALUES(?,?,?,?,?)",
                          (r["fid"],r["nickname"],r["kid"],0,str(r["alliance_id"])))
                roster_audit.record(c,None,self.roster.current_fid(c,r["fid"]),source="player_review",actor=actor,actor_guild=guild)
            # Never silently edits a pre-existing roster, or overwrites another active link.
            c.execute("""INSERT INTO annaway_player_links(fid,guild_id,alliance_id,discord_id,kid,verified,reviewer,active)
                VALUES(?,?,?,?,?,?,?,1) ON CONFLICT(fid) DO UPDATE SET guild_id=excluded.guild_id,
                alliance_id=excluded.alliance_id,discord_id=excluded.discord_id,kid=excluded.kid,verified=excluded.verified,
                reviewer=excluded.reviewer,active=1,ended=NULL,ended_by=NULL""",
                (r["fid"],guild,r["alliance_id"],r["discord_id"],r["kid"],now,actor))
            c.execute("UPDATE annaway_player_requests SET status='approved',resolved=?,reviewer=? WHERE id=?",(now,actor,rid))
            return "approved"

    def links(self,guild,actor):
        with self.roster.connect() as c:
            self.require_ready(c)
            return self._links(c,guild,actor=actor)

    @staticmethod
    def _links(c,guild,actor=None,allowed=None):
        sql="""SELECT l.fid,l.discord_id,l.alliance_id,l.kid,l.verified,u.nickname,a.name AS alliance
            FROM annaway_player_links l JOIN users u ON u.fid=l.fid
            JOIN roster_alliances.alliance_list a ON a.alliance_id=l.alliance_id
            WHERE l.guild_id=? AND a.discord_server_id=l.guild_id AND l.active=1
            AND CAST(u.alliance AS TEXT)=CAST(l.alliance_id AS TEXT) AND CAST(u.kid AS TEXT)=CAST(l.kid AS TEXT)"""
        args=[guild]
        if actor is not None:sql+=" AND l.discord_id=?";args.append(actor)
        return [dict(r) for r in c.execute(sql+" ORDER BY u.nickname,l.fid",args)
                if allowed is None or r["alliance_id"] in allowed]

    def admin_links(self,guild,allowed=None):
        with self.roster.connect() as c:
            if not self.ready(c):return []
            return self._links(c,guild,allowed=allowed)

    def unlink(self,guild,actor,fid,*,admin=False,allowed=None,now=None):
        now=time.time() if now is None else now
        with self.roster.connect(True) as c:
            self.require_ready(c)
            # For admins check current scope and alliance live; a player may revoke
            # any of their own active links in this guild even if the roster is stale.
            r=c.execute("SELECT * FROM annaway_player_links WHERE fid=? AND guild_id=? AND active=1",(fid,guild)).fetchone()
            if not r:raise RosterError("綁定已解除或不存在。")
            if admin:self.roster.check_alliance(c,guild,r["alliance_id"],allowed)
            elif r["discord_id"]!=actor:raise RosterError("綁定已解除或不存在。")
            c.execute("UPDATE annaway_player_links SET active=0,ended=?,ended_by=? WHERE fid=?",(now,actor,fid))

    def history(self,guild,actor,fid):
        # Authorize in the same read transaction as the read-only gift history.
        # FID is always an exact key, never a public arbitrary lookup.
        with self.roster.connect() as c:
            self.require_ready(c)
            mine=next((r for r in self._links(c,guild,actor=actor) if r["fid"]==fid),None)
            if mine is None:raise RosterError("角色尚未綁定或名單已變更，請重新申請。")
            with closing(sqlite3.connect(self.gifts.as_uri()+"?mode=ro",uri=True,timeout=2)) as g:
                g.execute("BEGIN")
                codes=g.execute("SELECT giftcode,date,validation_status FROM gift_codes ORDER BY date DESC,giftcode LIMIT ?",(MAX_CODES,)).fetchall()
                cache={};attempts={};fences=set()
                if table_exists(g,"user_giftcodes"):
                    cache=dict(g.execute("SELECT giftcode,status FROM user_giftcodes WHERE fid=?",(fid,)).fetchall())
                if table_exists(g,"gift_redemption_attempts"):
                    for code,status,aid,kid in g.execute("SELECT giftcode,status,alliance_id,kid FROM gift_redemption_attempts WHERE fid=?",(fid,)):
                        if status in SUCCESS_STATUSES:cache[code]=status
                        if aid==mine["alliance_id"] and normalize_state(kid)==mine["kid"]:attempts[code]=status
                if table_exists(g,"annaway_claims"):
                    for code,status in g.execute("SELECT giftcode,status FROM annaway_claims WHERE fid=?",(fid,)):
                        if status in SUCCESS_STATUSES:cache[code]=status
                        elif status in {"SENDING","OUTCOME_UNKNOWN"}:fences.add(code)
                results=[]
                for code,date,validation in codes:
                    mapped={(fid,mine["kid"]):attempts[code]} if code in attempts else {}
                    status=classify_member(mine,cache.get(code),mapped)
                    if status not in SUCCESS_STATUSES and code in fences:status="OUTCOME_UNKNOWN"
                    results.append({"code":code,"date":date,"validation":validation or "pending","status":status})
                return mine,results
