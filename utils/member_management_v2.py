"""Scoped roster operations, with additive local approval records."""
import sqlite3
import json
from contextlib import contextmanager
from pathlib import Path

from utils.gift_redemption_v2 import normalize_state
from utils import roster_audit


class RosterError(ValueError):
    pass


def positive(value, label):
    value = str(value).strip()
    if not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise RosterError(f"{label} 必須是正整數。")
    number = int(value)
    if not 0 < number <= 9223372036854775807:
        raise RosterError(f"{label} 超出有效範圍。")
    return number


def member_fields(name, state, furnace=None):
    name = str(name).strip()
    if not name or len(name) > 80 or any(ord(c) < 32 for c in name):
        raise RosterError("請輸入 1–80 字的遊戲暱稱。")
    state = positive(state, "州別")
    if furnace is not None and str(furnace).strip():
        raw = str(furnace).strip()
        furnace = 0 if raw == "0" else positive(raw, "熔爐等級")
        if furnace > 200:
            raise RosterError("熔爐等級資料不合理，請確認後重試。")
    else:
        furnace = None
    return name, state, furnace


def state_valid(value):
    try:
        return normalize_state(value) is not None
    except (ValueError, OverflowError):
        return False


class MemberStore:
    def __init__(self, users="db/users.sqlite", alliances="db/alliance.sqlite"):
        self.users = Path(users).resolve()
        self.alliances = Path(alliances).resolve()

    @contextmanager
    def connect(self, write=False):
        conn = sqlite3.connect(self.users.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("ATTACH DATABASE ? AS roster_alliances", (self.alliances.as_uri() + "?mode=ro",))
            if write:
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.execute("BEGIN")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def ensure_audit(self):
        with self.connect(True) as conn:
            roster_audit.ensure(conn)

    def audit_history(self, guild, aid, allowed=None, **filters):
        with self.connect() as conn:
            alliance=self.check_alliance(conn,guild,aid,allowed)
            result=roster_audit.page(conn,guild,aid,**filters)
            return dict(alliance),result

    def fill_missing_states(self,guild,aid,state,*,actor,allowed=None):
        actor=positive(actor,"操作者")
        state=positive(state,"州別")
        with self.connect(True) as conn:
            self.check_alliance(conn,guild,aid,allowed)
            rows=conn.execute("SELECT fid,nickname,kid,furnace_lv,alliance FROM users WHERE alliance=?",(str(aid),)).fetchall()
            changed=0
            for before in rows:
                if state_valid(before["kid"]):continue
                conn.execute("UPDATE users SET kid=? WHERE fid=? AND alliance=?",(state,before["fid"],str(aid)))
                self.supersede_pending(conn,before["fid"])
                roster_audit.record(conn,before,self.current_fid(conn,before["fid"]),
                                    source="state_fill",actor=actor,actor_guild=guild)
                changed+=1
            return changed

    @staticmethod
    def check_alliance(conn, guild, aid, allowed=None):
        if guild is None or (allowed is not None and aid not in allowed):
            raise RosterError("無法存取此聯盟，請重新開啟成員中心。")
        row = conn.execute("SELECT alliance_id,name FROM roster_alliances.alliance_list "
                           "WHERE alliance_id=? AND discord_server_id=?", (aid, guild)).fetchone()
        if row is None:
            raise RosterError("無法存取此聯盟，請重新開啟成員中心。")
        return row

    def alliances_for(self, guild, allowed=None):
        if guild is None:
            return []
        with self.connect() as conn:
            rows = conn.execute("SELECT alliance_id,name FROM roster_alliances.alliance_list "
                                "WHERE discord_server_id=? ORDER BY name,alliance_id", (guild,)).fetchall()
            return [dict(r) for r in rows if allowed is None or r["alliance_id"] in allowed]

    def resolve_alliance(self, guild, name):
        matches = [r for r in self.alliances_for(guild) if str(r["name"]).casefold() == str(name).strip().casefold() or str(r["alliance_id"]) == str(name).strip()]
        if len(matches) != 1:
            raise RosterError("找不到唯一聯盟，請確認聯盟完整名稱或聯絡管理員。")
        return matches[0]["alliance_id"]

    def alliance_default_state(self, guild, aid, allowed=None):
        """Legacy alliance_list.kid is a reference only; never a member state."""
        with self.connect() as conn:
            self.check_alliance(conn, guild, aid, allowed)
            columns = {r[1] for r in conn.execute("PRAGMA roster_alliances.table_info(alliance_list)")}
            if "kid" not in columns:
                return None
            row = conn.execute("SELECT kid FROM roster_alliances.alliance_list WHERE alliance_id=? AND discord_server_id=?",
                               (aid, guild)).fetchone()
            return normalize_state(row[0]) if row else None

    def register_legacy(self, guild, aid, fid, state=None, *, actor):
        """Support explicit 'state FID' legacy messages without external lookup.
        FID-only is an acknowledgment for an existing same-alliance member.
        Never move/update an existing FID from incomplete public input."""
        fid = positive(fid, "FID")
        actor = positive(actor, "登記者")
        state = positive(state, "州別") if state is not None and str(state).strip() else None
        with self.connect(True) as conn:
            self.check_alliance(conn, guild, aid)
            current = self.current_fid(conn, fid)
            if current:
                if str(current["alliance"]) == str(aid) and state_valid(current["kid"]) and (
                    state is None or state == normalize_state(current["kid"])
                ):
                    return "existing"
                raise RosterError("此 FID 需完整登記或管理員確認；請使用 FID | 州別 | 遊戲暱稱。")
            if state is None:
                raise RosterError("請提供實際州別，例如 4534 FID，或 FID | 州別 | 遊戲暱稱。")
            conn.execute("INSERT INTO users (fid,nickname,kid,furnace_lv,alliance) VALUES (?,?,?,?,?)",
                         (fid, f"FID {fid}（待補暱稱）", state, 0, str(aid)))
            roster_audit.record(conn,None,self.current_fid(conn,fid),source="legacy_registration",actor=actor,actor_guild=guild)
            return "created_placeholder"

    def members(self, guild, aid, allowed=None):
        with self.connect() as conn:
            alliance = self.check_alliance(conn, guild, aid, allowed)
            rows = conn.execute("SELECT fid,nickname,kid,furnace_lv FROM users WHERE alliance=? "
                                "ORDER BY nickname COLLATE NOCASE,fid", (str(aid),)).fetchall()
            return dict(alliance), [dict(r) for r in rows]

    def add(self, guild, aid, fid, name, state, furnace=None, allowed=None, *, actor=None):
        fid = positive(fid, "FID")
        name, state, furnace = member_fields(name, state, furnace)
        actor=positive(actor,"操作者") if actor is not None else None
        with self.connect(True) as conn:
            self.check_alliance(conn, guild, aid, allowed)
            if conn.execute("SELECT 1 FROM users WHERE fid=?", (fid,)).fetchone():
                raise RosterError("此 FID 已登記；未變更任何資料。請聯絡管理員確認。")
            conn.execute("INSERT INTO users (fid,nickname,kid,furnace_lv,alliance) VALUES (?,?,?,?,?)",
                         (fid, name, state, furnace or 0, str(aid)))
            roster_audit.record(conn,None,self.current_fid(conn,fid),source="member_add",actor=actor,actor_guild=guild)


    @staticmethod
    def ensure_requests(conn):
        conn.execute("""CREATE TABLE IF NOT EXISTS member_move_requests (
            id INTEGER PRIMARY KEY, fid INTEGER NOT NULL, source_aid INTEGER NOT NULL,
            source_guild INTEGER NOT NULL, target_aid INTEGER NOT NULL, target_guild INTEGER NOT NULL,
            nickname TEXT NOT NULL, kid INTEGER NOT NULL, furnace INTEGER, snapshot TEXT NOT NULL,
            requested_by INTEGER NOT NULL, source_by INTEGER, target_by INTEGER,
            status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            resolved_by INTEGER, resolved_at TEXT
        )""")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_pending_move_per_fid "
                     "ON member_move_requests(fid) WHERE status='pending'")

    @staticmethod
    def snapshot(row):
        return json.dumps(dict(row), sort_keys=True, ensure_ascii=False, default=str)

    @staticmethod
    def can_manage(guild, aid, owner_guild, allowed):
        return guild == owner_guild and (allowed is None or aid in allowed)

    @staticmethod
    def current_fid(conn, fid):
        return conn.execute("SELECT fid,nickname,kid,furnace_lv,alliance FROM users WHERE fid=?", (fid,)).fetchone()

    @staticmethod
    def current_binding(conn, aid):
        return conn.execute("SELECT alliance_id,discord_server_id FROM roster_alliances.alliance_list WHERE alliance_id=?", (aid,)).fetchone()

    @staticmethod
    def update_registration(conn, fid, aid, name, state, furnace):
        conn.execute("UPDATE users SET alliance=?,nickname=?,kid=?,furnace_lv=COALESCE(?,furnace_lv) WHERE fid=?",
                     (str(aid), name, state, furnace, fid))

    def register(self, guild, target, fid, name, state, furnace=None, *, actor, admin=False, allowed=None):
        """Atomically create, update/move within scope, or request approval.

        Public registration never changes an existing FID without approval.
        An administrator may directly move only between alliances in their current
        guild and current scope. Two separately scoped approvals cover other moves.
        """
        fid = positive(fid, "FID")
        name, state, furnace = member_fields(name, state, furnace)
        actor = positive(actor, "登記者")
        with self.connect(True) as conn:
            self.check_alliance(conn, guild, target, allowed if admin else None)
            self.ensure_requests(conn)
            current = self.current_fid(conn, fid)
            if current is None:
                conn.execute("INSERT INTO users (fid,nickname,kid,furnace_lv,alliance) VALUES (?,?,?,?,?)",
                             (fid,name,state,furnace or 0,str(target)))
                roster_audit.record(conn,None,self.current_fid(conn,fid),source="registration",actor=actor,actor_guild=guild)
                return "created"
            source = self.current_binding(conn, current["alliance"])
            if not source or not source["discord_server_id"]:
                raise RosterError("既有登記需由管理員確認；未變更任何資料。")
            source_aid, source_guild = source["alliance_id"], source["discord_server_id"]
            if admin and self.can_manage(guild, source_aid, source_guild, allowed):
                self.update_registration(conn, fid, target, name, state, furnace)
                conn.execute("UPDATE member_move_requests SET status='superseded',resolved_by=?,resolved_at=CURRENT_TIMESTAMP "
                             "WHERE fid=? AND status='pending'", (actor,fid))
                roster_audit.record(conn,current,self.current_fid(conn,fid),source="registration",actor=actor,actor_guild=guild)
                return "updated" if source_aid == target else "moved"
            if conn.execute("SELECT 1 FROM member_move_requests WHERE fid=? AND status='pending'",(fid,)).fetchone():
                return "already_pending"
            conn.execute("""INSERT INTO member_move_requests
                (fid,source_aid,source_guild,target_aid,target_guild,nickname,kid,furnace,snapshot,requested_by)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (fid,source_aid,source_guild,target,guild,name,state,furnace,self.snapshot(current),actor))
            return "pending"

    def pending_requests(self, guild, allowed=None):
        with self.connect() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='member_move_requests'").fetchone():
                return []
            rows = conn.execute("SELECT * FROM member_move_requests WHERE status='pending' AND (source_guild=? OR target_guild=?) ORDER BY id",
                                (guild,guild)).fetchall()
            result = []
            for r in rows:
                sides = self.request_sides(conn,r,guild,allowed)
                if not sides:
                    continue
                # Only submitted data and review sides are exposed; never the source snapshot or other guild identity.
                result.append({k:r[k] for k in ("id","fid","nickname","kid","source_by","target_by","created_at")} |
                              {"sides":sides})
            return result

    def request_sides(self, conn, row, guild, allowed):
        sides = []
        for side in ("source","target"):
            aid, owner = row[side+"_aid"], row[side+"_guild"]
            binding = self.current_binding(conn,aid)
            if binding and binding["discord_server_id"] == owner and self.can_manage(guild,aid,owner,allowed):
                sides.append(side)
        return sides

    def review_request(self, guild, request_id, *, actor, allowed=None, approve=True):
        actor = positive(actor, "審核者")
        with self.connect(True) as conn:
            self.ensure_requests(conn)
            r = conn.execute("SELECT * FROM member_move_requests WHERE id=? AND status='pending'",(request_id,)).fetchone()
            if not r:
                raise RosterError("申請已處理或不存在，請重新整理。")
            sides = self.request_sides(conn,r,guild,allowed)
            if not sides:
                raise RosterError("你沒有此申請的審核權限。")
            if not approve:
                conn.execute("UPDATE member_move_requests SET status='rejected',resolved_by=?,resolved_at=CURRENT_TIMESTAMP WHERE id=?",(actor,request_id))
                return "rejected"
            current = self.current_fid(conn,r["fid"])
            source, target = self.current_binding(conn,r["source_aid"]), self.current_binding(conn,r["target_aid"])
            if not current or self.snapshot(current) != r["snapshot"] or not source or not target or source["discord_server_id"] != r["source_guild"] or target["discord_server_id"] != r["target_guild"]:
                conn.execute("UPDATE member_move_requests SET status='stale',resolved_by=?,resolved_at=CURRENT_TIMESTAMP WHERE id=?",(actor,request_id))
                return "stale"
            for side in sides:
                # A side is set only when the reviewer currently controls that side.
                conn.execute(f"UPDATE member_move_requests SET {side}_by=COALESCE({side}_by,?) WHERE id=?",
                             (actor,request_id))
            now = conn.execute("SELECT source_by,target_by FROM member_move_requests WHERE id=?",(request_id,)).fetchone()
            if now["source_by"] and now["target_by"]:
                self.update_registration(conn,r["fid"],r["target_aid"],r["nickname"],r["kid"],r["furnace"])
                conn.execute("UPDATE member_move_requests SET status='approved',resolved_by=?,resolved_at=CURRENT_TIMESTAMP WHERE id=?",(actor,request_id))
                actors={(r["source_guild"],r["source_aid"]):now["source_by"],(r["target_guild"],r["target_aid"]):now["target_by"]}
                roster_audit.record(conn,current,self.current_fid(conn,r["fid"]),source="move_review",side_actors=actors)
                return "approved"
            return "waiting"

    @staticmethod
    def supersede_pending(conn, fid):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='member_move_requests'").fetchone():
            conn.execute("UPDATE member_move_requests SET status='superseded',resolved_at=CURRENT_TIMESTAMP WHERE fid=? AND status='pending'",(fid,))

    @staticmethod
    def check_member(conn, aid, fid):
        row = conn.execute("SELECT fid,nickname,kid,furnace_lv FROM users WHERE fid=? AND alliance=?",
                           (fid, str(aid))).fetchone()
        if row is None:
            raise RosterError("成員已變更或離開此聯盟，請重新整理。")
        return row

    def edit(self, guild, aid, fid, name, state, furnace=None, allowed=None, expected=None, *, actor=None):
        fid = positive(fid, "FID")
        name, state, furnace = member_fields(name, state, furnace)
        with self.connect(True) as conn:
            self.check_alliance(conn, guild, aid, allowed)
            current = self.check_member(conn, aid, fid)
            before = self.current_fid(conn,fid)
            if expected is not None and dict(current) != expected:
                raise RosterError("資料已被其他操作更新，請重新整理後再修改。")
            conn.execute("UPDATE users SET nickname=?,kid=?,furnace_lv=COALESCE(?,furnace_lv) WHERE fid=? AND alliance=?",
                         (name, state, furnace, fid, str(aid)))
            self.supersede_pending(conn,fid)
            roster_audit.record(conn,before,self.current_fid(conn,fid),source="member_edit",actor=positive(actor,"操作者") if actor is not None else None,actor_guild=guild)

    def transfer(self, guild, source, target, fid, allowed=None, *, actor=None, expected=None):
        fid = positive(fid, "FID")
        if source == target:
            raise RosterError("請選擇其他聯盟。")
        with self.connect(True) as conn:
            self.check_alliance(conn, guild, source, allowed)
            self.check_alliance(conn, guild, target, allowed)
            current=self.check_member(conn, source, fid)
            if expected is not None and dict(current)!=expected:
                raise RosterError("資料已被其他操作更新，請重新整理後再移轉。")
            before=self.current_fid(conn,fid)
            conn.execute("UPDATE users SET alliance=? WHERE fid=? AND alliance=?", (str(target), fid, str(source)))
            self.supersede_pending(conn,fid)
            roster_audit.record(conn,before,self.current_fid(conn,fid),source="member_transfer",actor=positive(actor,"操作者") if actor is not None else None,actor_guild=guild)

    def remove(self, guild, aid, fid, confirmation, allowed=None, *, actor=None, expected=None):
        fid = positive(fid, "FID")
        if str(confirmation).strip() != str(fid):
            raise RosterError("確認 FID 不符，沒有移除任何成員。")
        with self.connect(True) as conn:
            self.check_alliance(conn, guild, aid, allowed)
            current=self.check_member(conn, aid, fid)
            if expected is not None and dict(current)!=expected:
                raise RosterError("資料已被其他操作更新，請重新整理後再移除。")
            before=self.current_fid(conn,fid)
            conn.execute("DELETE FROM users WHERE fid=? AND alliance=?", (fid, str(aid)))
            self.supersede_pending(conn,fid)
            roster_audit.record(conn,before,None,source="member_remove",actor=positive(actor,"操作者") if actor is not None else None,actor_guild=guild)


def filtered_members(rows, query="", missing=False):
    query = str(query).strip().casefold()
    return [r for r in rows if (not missing or not state_valid(r["kid"]))
            and (not query or (state_valid(r["kid"]) and query == "#" + str(normalize_state(r["kid"])))
                 or query in str(r["fid"]) or query in str(r["nickname"] or "").casefold())]


def page_slice(rows, page, size=10):
    pages = max(1, (len(rows) + size - 1) // size)
    page = max(0, min(page, pages - 1))
    return rows[page * size:(page + 1) * size], page, pages
