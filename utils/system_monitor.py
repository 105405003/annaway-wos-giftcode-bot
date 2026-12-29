"""Phase 11 local operational telemetry; never sends game requests or mutates claims/jobs."""
import math
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from utils.gift_dashboard import GiftDashboardStore, table_exists
from utils.ops_dashboard import OpsDashboardStore
from utils.health_monitor import db_uri
from utils.member_management_v2 import RosterError
from utils.gift_redemption_v2 import normalize_state
from utils.distribution_backoff import summary as distribution_summary
from utils import monitor_preferences as preferences

KINDS={"validation","recovery"}
TRIGGERS={"scheduled","startup","manual"}
RUN_STATES={"completed","idle","deferred","partial","failed","interrupted"}
ALERT_INTERVAL=6*3600

class MonitorStore:
    def __init__(self,dashboard=None,settings="db/settings.sqlite"):
        self.dashboard=dashboard or GiftDashboardStore()
        self.ops=OpsDashboardStore(self.dashboard)
        self.settings=settings

    def ensure(self):
        with closing(self.dashboard.connect(True)) as c,c:
            c.execute("""CREATE TABLE IF NOT EXISTS annaway_schedule_runs(
                id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, trigger TEXT NOT NULL,
                started REAL NOT NULL, ended REAL, status TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS annaway_intake_activity(
                guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, last_seen REAL NOT NULL,
                last_queued REAL, queued_count INTEGER NOT NULL, duplicate_count INTEGER NOT NULL,
                PRIMARY KEY(guild_id,channel_id))""")
            c.execute("""CREATE TABLE IF NOT EXISTS annaway_monitor_alerts(
                guild_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, last_attempt REAL)""")
            preferences.ensure(c)

    def recover(self,now=None):
        """Called once after acquiring existing single-worker lock."""
        now=time.time() if now is None else now
        with closing(self.dashboard.connect(True)) as c,c:
            c.execute("UPDATE annaway_schedule_runs SET status='interrupted',ended=? WHERE status='running'",(now,))

    def start(self,kind,trigger,now=None):
        if kind not in KINDS or trigger not in TRIGGERS:
            raise ValueError("unknown schedule kind")
        now=time.time() if now is None else now
        with closing(self.dashboard.connect(True)) as c,c:
            jid=c.execute("INSERT INTO annaway_schedule_runs(kind,trigger,started,status) VALUES(?,?,?,'running')",(kind,trigger,now)).lastrowid
            c.execute("DELETE FROM annaway_schedule_runs WHERE id<=? AND status!='running'",(jid-500,))
            return jid

    def finish(self,jid,result,now=None):
        if result not in RUN_STATES:
            raise ValueError("unknown result")
        with closing(self.dashboard.connect(True)) as c,c:
            c.execute("UPDATE annaway_schedule_runs SET status=?,ended=? WHERE id=? AND status='running'",(result,time.time() if now is None else now,jid))

    def record_intake(self,guild,channel,queued,now=None):
        if not isinstance(guild,int) or not isinstance(channel,int) or guild<=0 or channel<=0:
            raise ValueError("invalid intake scope")
        now=time.time() if now is None else now
        with closing(self.dashboard.connect(True)) as c,c:
            c.execute("""INSERT INTO annaway_intake_activity VALUES(?,?,?,?,?,?)
                ON CONFLICT(guild_id,channel_id) DO UPDATE SET
                last_seen=excluded.last_seen,last_queued=COALESCE(excluded.last_queued,annaway_intake_activity.last_queued),
                queued_count=annaway_intake_activity.queued_count+excluded.queued_count,
                duplicate_count=annaway_intake_activity.duplicate_count+excluded.duplicate_count""",
                (guild,channel,now,now if queued else None,int(queued),int(not queued)))
            # Keep only recent historical channel rows; current config remains intact.
            c.execute("DELETE FROM annaway_intake_activity WHERE last_seen<?",(now-90*86400,))

    def alert_channel(self,guild):
        with closing(self.dashboard.connect()) as c:
            if not table_exists(c,"annaway_monitor_alerts"):
                return None
            row=c.execute("SELECT channel_id FROM annaway_monitor_alerts WHERE guild_id=?",(guild,)).fetchone()
            return row[0] if row else None

    def configure_alert(self,guild,channel):
        if not isinstance(guild,int) or guild<=0 or (channel is not None and (not isinstance(channel,int) or channel<=0)):
            raise ValueError("invalid alert scope")
        self.ensure()
        with closing(self.dashboard.connect(True)) as c,c:
            if channel is None:
                # Keep the rate-limit timestamp when disabled; channel=0 means off.
                c.execute("""INSERT INTO annaway_monitor_alerts VALUES(?,0,NULL)
                    ON CONFLICT(guild_id) DO UPDATE SET channel_id=0""",(guild,))
            else:
                c.execute("""INSERT INTO annaway_monitor_alerts VALUES(?,?,NULL)
                    ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id""",(guild,channel))

    def enabled_alerts(self):
        with closing(self.dashboard.connect()) as c:
            if not table_exists(c,"annaway_monitor_alerts"):
                return []
            return c.execute("SELECT guild_id,channel_id FROM annaway_monitor_alerts WHERE channel_id>0").fetchall()

    def alert_preferences(self,guild):
        with closing(self.dashboard.connect()) as c:
            return preferences.read(c,guild)

    def configure_preferences(self,guild,language,level,expected=None):
        with closing(self.dashboard.connect(True)) as c,c:
            c.execute("BEGIN IMMEDIATE")
            return preferences.write(c,guild,language,level,expected)

    def reserve_alert(self,guild,channel,now=None,expected_preferences=None):
        """At most one alert attempt every six hours per guild (even ambiguous send)."""
        now=time.time() if now is None else now
        with closing(self.dashboard.connect(True)) as c,c:
            c.execute("PRAGMA synchronous=FULL")
            c.execute("BEGIN IMMEDIATE")
            if expected_preferences is not None and preferences.read(c,guild)!=expected_preferences:
                return False
            return c.execute("""UPDATE annaway_monitor_alerts SET last_attempt=?
                WHERE guild_id=? AND channel_id=? AND channel_id>0
                AND (last_attempt IS NULL OR last_attempt<=?)""",(now,guild,channel,now-ALERT_INTERVAL)).rowcount==1

    def snapshot(self,guild,allowed=None,now=None):
        now=time.time() if now is None else now
        alliances=self.dashboard.roster.alliances_for(guild,allowed)
        aids={r["alliance_id"] for r in alliances}
        if not aids:
            raise RosterError("沒有可管理的聯盟。")
        current={}
        for aid in aids:
            _,members=self.dashboard.roster.members(guild,aid,allowed)
            current[aid]={r["fid"]:normalize_state(r["kid"]) for r in members}
        queue=self.ops.queue_snapshot(guild,aids,now=now)
        sources=defaultdict(set)
        recent=Counter()
        unknown=sending=0
        journal={}
        with closing(self.dashboard.connect()) as c:
            if table_exists(c,"giftcode_channel"):
                for aid,cid in c.execute("SELECT alliance_id,channel_id FROM giftcode_channel"):
                    if aid in aids and cid:
                        sources[cid].add(aid)
            if table_exists(c,"annaway_claims"):
                for aid,members in current.items():
                    fids=list(members)
                    for i in range(0,len(fids),200):
                        chunk=fids[i:i+200]
                        sql="SELECT fid,kid,status,updated FROM annaway_claims WHERE alliance_id=? AND fid IN ("+",".join("?"*len(chunk))+") AND (updated>=? OR status IN ('SENDING','OUTCOME_UNKNOWN'))"
                        for fid,kid,status,updated in c.execute(sql,(aid,*chunk,now-86400)):
                            if members.get(fid)!=normalize_state(kid) or members.get(fid) is None:
                                continue
                            if status=="OUTCOME_UNKNOWN": unknown+=1
                            if status=="SENDING": sending+=1
                            if isinstance(updated,(int,float)) and now-86400<=updated<=now:
                                recent[status]+=1
            else:
                unknown=sending=None
            if table_exists(c,"annaway_intake_activity"):
                journal={cid:(seen,queued,count,dups) for cid,seen,queued,count,dups in c.execute(
                    "SELECT channel_id,last_seen,last_queued,queued_count,duplicate_count FROM annaway_intake_activity WHERE guild_id=?",(guild,))}
            history=[]
            if table_exists(c,"annaway_schedule_runs"):
                # Technical scheduler state is global, with no code, guild, alliance or counts.
                for kind in sorted(KINDS):
                    history.extend(c.execute("SELECT kind,trigger,started,ended,status FROM annaway_schedule_runs WHERE kind=? ORDER BY id DESC LIMIT 5",(kind,)).fetchall())
            alert=c.execute("SELECT channel_id,last_attempt FROM annaway_monitor_alerts WHERE guild_id=?",(guild,)).fetchone() if table_exists(c,"annaway_monitor_alerts") else None
        global_id=None
        with closing(sqlite3.connect(db_uri(self.settings),uri=True,timeout=2)) as c:
            if table_exists(c,"botsettings"):
                row=c.execute("SELECT global_gift_code_channel FROM botsettings WHERE id=1").fetchone()
                global_id=row[0] if row else None
        try:
            distribution=distribution_summary(self.dashboard.gifts,now)
        except (sqlite3.Error,OSError,ValueError):
            distribution=None
        # User-visible source rows will be restricted to current same-guild cache.
        return {"alliance_count":len(aids),"queue":queue,"unknown":unknown,"sending":sending,
                "recent":recent,"history":sorted(history,key=lambda x:x[2],reverse=True),
                "sources":{cid:{"alliance_count":len(bound),"activity":journal.get(cid)} for cid,bound in sources.items()},
                "distribution":distribution,"global_id":global_id,"global_activity":journal.get(global_id),"alert":alert,"now":now}

def runtime_state(cog):
    from utils.health_monitor import task_status
    def stamp(task):
        state=task_status(task)
        n=state["next"]
        return {"status":state["status"],"next":n.timestamp() if n and n.tzinfo is not None else None}
    try:
        ready=bool(cog.bot.is_ready())
        latency=float(cog.bot.latency)*1000
        latency=round(latency) if math.isfinite(latency) and latency>=0 else None
    except (TypeError,ValueError,AttributeError):
        ready,latency=None,None
    worker=getattr(cog,"validation_queue_task",None)
    return {"ready":ready,"latency":latency,"worker":bool(worker and not worker.done()),
            "validation":stamp(getattr(cog,"periodic_validation_loop",None)),
            "recovery":stamp(getattr(cog,"auto_retry_redemption_loop",None))}

def issue_records(data,runtime,source_states):
    """Structured, language-independent local review signals, not a live API test."""
    q=data["queue"];result=[]
    def add(kind,count=1):
        result.append({"kind":kind,"count":count})
    if not q["available"]:add("queue_unavailable")
    elif q["unreadable"]:add("queue_unreadable",q["unreadable"])
    if data["unknown"]:add("unknown",data["unknown"])
    api_errors=sum(data.get("recent",{}).get(status,0) for status in ("ACCESS_DENIED","SIGN_ERROR","UNKNOWN_API_RESPONSE"))
    if api_errors:add("api_errors",api_errors)
    if q["available"]:
        now=data["now"]
        overdue=sum(j["state"]=="queued" and j["due"] is not None and now-j["due"]>1800 for j in q["jobs"])
        stale=sum(j["state"]=="running" and j["updated"] is not None and now-j["updated"]>7200 for j in q["jobs"])
        if overdue and not runtime["worker"]:add("overdue",overdue)
        if stale:add("stale",stale)
    if runtime["ready"]:
        for key in ("recovery","validation"):
            if runtime[key]["status"] in {"stopped","failed"}:add(key)
    bad=sum(s in {"outside","no_view","no_history","no_reply","unsupported"} for s in source_states)
    if bad:add("sources",bad)
    return result

def issues(data,runtime,source_states):
    return [preferences.message(r) for r in issue_records(data,runtime,source_states)]

def begin_run(cog,kind,trigger):
    try:
        store=getattr(cog,"monitor_store",None)
        return store.start(kind,trigger) if store else None
    except Exception:
        cog.logger.warning("GiftOps: schedule telemetry unavailable")
        return None

def end_run(cog,jid,result):
    if jid is not None:
        try:
            cog.monitor_store.finish(jid,result)
        except Exception:
            cog.logger.warning("GiftOps: schedule telemetry commit unavailable")

def intake_event(cog,guild,channel,queued):
    try:
        store=getattr(cog,"monitor_store",None)
        if store and isinstance(queued,bool):
            store.record_intake(guild,channel,queued)
    except Exception:
        cog.logger.warning("GiftOps: intake telemetry unavailable")
