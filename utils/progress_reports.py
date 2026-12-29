"""Scoped, durable Discord progress-message references. No redemption mutations."""
import sqlite3
import time
from contextlib import closing
from utils.gift_dashboard import GiftDashboardStore, table_exists
from utils.health_monitor import db_uri, resolve_progress_channel, inspect_channel
from utils.ops_dashboard import OpsDashboardStore
from utils.member_management_v2 import RosterError

MODES={"shared":"頻道彙整","individual":"聯盟獨立"}

class ProgressStore:
    def __init__(self,dashboard=None,alliance="db/alliance.sqlite",settings="db/settings.sqlite"):
        self.dashboard=dashboard or GiftDashboardStore()
        self.ops=OpsDashboardStore(self.dashboard)
        self.alliance,self.settings=alliance,settings

    def ensure(self):
        with closing(self.dashboard.connect(True)) as c,c:
            c.execute("""CREATE TABLE IF NOT EXISTS annaway_progress_modes(
                guild_id INTEGER NOT NULL, alliance_id INTEGER NOT NULL, mode TEXT NOT NULL,
                PRIMARY KEY(guild_id,alliance_id))""")
            c.execute("""CREATE TABLE IF NOT EXISTS annaway_progress_messages(
                guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, giftcode TEXT NOT NULL,
                scope_aid INTEGER NOT NULL, message_id INTEGER, reserved REAL NOT NULL,
                PRIMARY KEY(guild_id,channel_id,giftcode,scope_aid))""")

    def mode(self,guild,aid,allowed=None):
        self.dashboard.roster.members(guild,aid,allowed)
        with closing(self.dashboard.connect()) as c:
            if not table_exists(c,"annaway_progress_modes"):
                return "shared"
            row=c.execute("SELECT mode FROM annaway_progress_modes WHERE guild_id=? AND alliance_id=?",(guild,aid)).fetchone()
        return row[0] if row and row[0] in MODES else "shared"

    def set_mode(self,guild,aid,mode,allowed=None):
        if mode not in MODES:
            raise RosterError("未知通知模式。")
        self.dashboard.roster.members(guild,aid,allowed)
        self.ensure()
        with closing(self.dashboard.connect(True)) as c,c:
            c.execute("""INSERT INTO annaway_progress_modes VALUES(?,?,?)
                ON CONFLICT(guild_id,alliance_id) DO UPDATE SET mode=excluded.mode""",(guild,aid,mode))

    def routes(self,bot,guild):
        """Only current guild bindings and reachable, permitted progress channels."""
        visible={r["alliance_id"] for r in self.dashboard.roster.alliances_for(guild,None)}
        with closing(sqlite3.connect(db_uri(self.alliance),uri=True,timeout=2)) as c:
            rows=c.execute("SELECT alliance_id,channel_id FROM alliancesettings").fetchall()
        local=dict(rows)
        global_id=None
        with closing(sqlite3.connect(db_uri(self.settings),uri=True,timeout=2)) as c:
            if table_exists(c,"botsettings"):
                row=c.execute("SELECT global_gift_code_channel FROM botsettings WHERE id=1").fetchone()
                global_id=row[0] if row else None
        with closing(self.dashboard.connect()) as c:
            modes=dict(c.execute("SELECT alliance_id,mode FROM annaway_progress_modes WHERE guild_id=?",(guild,))) if table_exists(c,"annaway_progress_modes") else {}
        result={}
        for aid in visible:
            channel=resolve_progress_channel(bot,guild,local.get(aid),global_id)
            cid=getattr(channel,"id",None)
            if cid and inspect_channel(bot,cid,guild,"progress")["status"]=="ok":
                result[aid]=(channel,aid if modes.get(aid)=="individual" else 0)
        return result

    def snapshot(self,guild,aids,code):
        data=self.ops.collect(guild,set(aids),code=code)
        if data["code"]!=code or {r["aid"] for r in data["rows"]}!=set(aids):
            raise RosterError("通知範圍已變更。")
        return data

    def reference(self,key):
        with closing(self.dashboard.connect()) as c:
            row=c.execute("SELECT message_id FROM annaway_progress_messages WHERE guild_id=? AND channel_id=? AND giftcode=? AND scope_aid=?",key).fetchone()
            return (True,row[0]) if row else (False,None)

    def reserve(self,key):
        """Claim before send. Ambiguous send/crash is never blindly retried."""
        with closing(self.dashboard.connect(True)) as c,c:
            c.execute("PRAGMA synchronous=FULL")
            c.execute("BEGIN IMMEDIATE")
            return c.execute("INSERT OR IGNORE INTO annaway_progress_messages VALUES(?,?,?,?,NULL,?)",(*key,time.time())).rowcount==1

    def save_reference(self,key,message_id):
        if not isinstance(message_id,int) or message_id<=0:
            raise ValueError("invalid Discord message")
        with closing(self.dashboard.connect(True)) as c,c:
            c.execute("PRAGMA synchronous=FULL")
            n=c.execute("UPDATE annaway_progress_messages SET message_id=? WHERE guild_id=? AND channel_id=? AND giftcode=? AND scope_aid=? AND message_id IS NULL",(message_id,*key)).rowcount
            if n!=1:
                raise RuntimeError("message reservation unavailable")
