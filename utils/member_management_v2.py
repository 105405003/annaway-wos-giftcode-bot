"""Scoped member roster operations. No remote player lookup or schema migration."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from utils.gift_redemption_v2 import normalize_state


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
        conn = sqlite3.connect(self.users.as_uri() + "?mode=rw", uri=True, timeout=2)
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

    def members(self, guild, aid, allowed=None):
        with self.connect() as conn:
            alliance = self.check_alliance(conn, guild, aid, allowed)
            rows = conn.execute("SELECT fid,nickname,kid,furnace_lv FROM users WHERE alliance=? "
                                "ORDER BY nickname COLLATE NOCASE,fid", (str(aid),)).fetchall()
            return dict(alliance), [dict(r) for r in rows]

    def add(self, guild, aid, fid, name, state, furnace=None, allowed=None):
        fid = positive(fid, "FID")
        name, state, furnace = member_fields(name, state, furnace)
        with self.connect(True) as conn:
            self.check_alliance(conn, guild, aid, allowed)
            if conn.execute("SELECT 1 FROM users WHERE fid=?", (fid,)).fetchone():
                raise RosterError("此 FID 已登記；未變更任何資料。請聯絡管理員確認。")
            conn.execute("INSERT INTO users (fid,nickname,kid,furnace_lv,alliance) VALUES (?,?,?,?,?)",
                         (fid, name, state, furnace or 0, str(aid)))

    @staticmethod
    def check_member(conn, aid, fid):
        row = conn.execute("SELECT fid,nickname,kid,furnace_lv FROM users WHERE fid=? AND alliance=?",
                           (fid, str(aid))).fetchone()
        if row is None:
            raise RosterError("成員已變更或離開此聯盟，請重新整理。")
        return row

    def edit(self, guild, aid, fid, name, state, furnace=None, allowed=None, expected=None):
        fid = positive(fid, "FID")
        name, state, furnace = member_fields(name, state, furnace)
        with self.connect(True) as conn:
            self.check_alliance(conn, guild, aid, allowed)
            current = self.check_member(conn, aid, fid)
            if expected is not None and dict(current) != expected:
                raise RosterError("資料已被其他操作更新，請重新整理後再修改。")
            conn.execute("UPDATE users SET nickname=?,kid=?,furnace_lv=COALESCE(?,furnace_lv) WHERE fid=? AND alliance=?",
                         (name, state, furnace, fid, str(aid)))

    def transfer(self, guild, source, target, fid, allowed=None):
        fid = positive(fid, "FID")
        if source == target:
            raise RosterError("請選擇其他聯盟。")
        with self.connect(True) as conn:
            self.check_alliance(conn, guild, source, allowed)
            self.check_alliance(conn, guild, target, allowed)
            self.check_member(conn, source, fid)
            conn.execute("UPDATE users SET alliance=? WHERE fid=? AND alliance=?", (str(target), fid, str(source)))

    def remove(self, guild, aid, fid, confirmation, allowed=None):
        fid = positive(fid, "FID")
        if str(confirmation).strip() != str(fid):
            raise RosterError("確認 FID 不符，沒有移除任何成員。")
        with self.connect(True) as conn:
            self.check_alliance(conn, guild, aid, allowed)
            self.check_member(conn, aid, fid)
            conn.execute("DELETE FROM users WHERE fid=? AND alliance=?", (fid, str(aid)))


def filtered_members(rows, query="", missing=False):
    query = str(query).strip().casefold()
    return [r for r in rows if (not missing or not state_valid(r["kid"]))
            and (not query or (state_valid(r["kid"]) and query == "#" + str(normalize_state(r["kid"])))
                 or query in str(r["fid"]) or query in str(r["nickname"] or "").casefold())]


def page_slice(rows, page, size=10):
    pages = max(1, (len(rows) + size - 1) // size)
    page = max(0, min(page, pages - 1))
    return rows[page * size:(page + 1) * size], page, pages
