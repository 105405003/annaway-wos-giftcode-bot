"""Explicit, guild-scoped alliance onboarding. No redemption or queue mutations."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from utils.member_management_v2 import RosterError, positive


class AllianceSetupStore:
    def __init__(self, alliances="db/alliance.sqlite", gifts="db/giftcode.sqlite"):
        self.alliances = Path(alliances).resolve()
        self.gifts = Path(gifts).resolve()

    @contextmanager
    def connect(self, write=False):
        mode = "rw" if write else "ro"
        conn = sqlite3.connect(self.alliances.as_uri()+"?mode="+mode, uri=True, timeout=2)
        try:
            conn.execute("ATTACH DATABASE ? AS setup_gifts", (self.gifts.as_uri()+"?mode="+mode,))
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def identity(name, kid):
        name = str(name).strip()
        if not name or len(name)>80 or any(ord(c)<32 for c in name):
            raise RosterError("請輸入 1–80 字的聯盟名稱。")
        return name, positive(kid,"參考州別") if kid is not None else None

    @staticmethod
    def snapshot(conn, guild, aid):
        row = conn.execute("SELECT name FROM alliance_list WHERE alliance_id=? AND discord_server_id=?", (aid,guild)).fetchone()
        if not row:
            raise RosterError("找不到此伺服器的聯盟，請重新開啟設定。")
        intake = conn.execute("SELECT channel_id FROM setup_gifts.giftcode_channel WHERE alliance_id=?", (aid,)).fetchone()
        progress = conn.execute("SELECT channel_id FROM alliancesettings WHERE alliance_id=?", (aid,)).fetchone()
        auto = conn.execute("SELECT status FROM setup_gifts.giftcodecontrol WHERE alliance_id=?", (aid,)).fetchone()
        return (row[0], intake[0] or None if intake else None, progress[0] or None if progress else None,
                bool(auto and auto[0]==1))

    def load(self, guild, aid, allowed=None):
        self.scope(guild,aid,allowed)
        with self.connect() as conn:
            return self.snapshot(conn,guild,aid)

    @staticmethod
    def scope(guild,aid,allowed):
        if guild is None or (allowed is not None and aid not in allowed):
            raise RosterError("無法存取此聯盟。")

    @staticmethod
    def choices(intake, progress, enabled, *, shared_only=False):
        intake = positive(intake,"收碼頻道") if intake is not None else None
        progress = positive(progress,"進度頻道") if progress is not None else None
        if shared_only and intake is not None:
            raise RosterError("共用碼庫模式不能同時選擇本地收碼頻道。")
        if enabled and (progress is None or (intake is None and not shared_only)):
            raise RosterError("請選擇收碼頻道或僅用共用碼庫，並選擇進度頻道；也可儲存為停用。")
        return intake,progress

    @staticmethod
    def write(conn,aid,intake,progress,enabled):
        if intake is None:
            conn.execute("DELETE FROM setup_gifts.giftcode_channel WHERE alliance_id=?",(aid,))
        elif not conn.execute("UPDATE setup_gifts.giftcode_channel SET channel_id=? WHERE alliance_id=?",(intake,aid)).rowcount:
            conn.execute("INSERT INTO setup_gifts.giftcode_channel(alliance_id,channel_id) VALUES(?,?)",(aid,intake))
        if not conn.execute("UPDATE alliancesettings SET channel_id=? WHERE alliance_id=?",(progress,aid)).rowcount:
            conn.execute("INSERT INTO alliancesettings(alliance_id,channel_id,interval) VALUES(?,?,0)",(aid,progress))
        if not conn.execute("UPDATE setup_gifts.giftcodecontrol SET status=? WHERE alliance_id=?",(int(bool(enabled)),aid)).rowcount:
            conn.execute("INSERT INTO setup_gifts.giftcodecontrol(alliance_id,status) VALUES(?,?)",(aid,int(bool(enabled))))

    def create(self,guild,name,kid,intake,progress,enabled,allowed=None,*,shared_only=False):
        if guild is None or allowed is not None:
            raise RosterError("只有管理員可以建立聯盟。")
        name,kid=self.identity(name,kid)
        intake,progress=self.choices(intake,progress,enabled,shared_only=shared_only)
        with self.connect(True) as conn:
            if conn.execute("SELECT 1 FROM alliance_list WHERE name=? COLLATE NOCASE",(name,)).fetchone():
                raise RosterError("聯盟名稱已存在，請使用不同名稱。")
            aid=conn.execute("INSERT INTO alliance_list(name,discord_server_id,kid) VALUES(?,?,?)",(name,guild,kid)).lastrowid
            self.write(conn,aid,intake,progress,enabled)
            return aid

    def save(self,guild,aid,expected,intake,progress,enabled,allowed=None,*,shared_only=False):
        self.scope(guild,aid,allowed)
        intake,progress=self.choices(intake,progress,enabled,shared_only=shared_only)
        with self.connect(True) as conn:
            if self.snapshot(conn,guild,aid)!=expected:
                raise RosterError("設定已由其他操作更新，請重新開啟設定精靈。")
            self.write(conn,aid,intake,progress,enabled)
