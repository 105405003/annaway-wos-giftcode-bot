"""Read-only operational diagnosis and bounded, privacy-scoped queue telemetry.

No live HTTP probes, raw logs, credentials, player names or FIDs in health reports.
"""
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import math
import sqlite3
import time

from utils.member_management_v2 import MemberStore, RosterError, state_valid, positive
from utils.gift_dashboard import GiftDashboardStore, LABELS, table_exists
from utils.gift_redemption_v2 import SUCCESS_STATUSES, RETRYABLE_STATUSES, normalize_state

EVENT_KINDS = {"queued", "started", "finished", "error", "cancelled"}
REASONS = {
    "queued":"已排程", "started":"開始執行", "handler_returned":"處理程序結束（未回報結果）",
    "validated":"驗證成功", "pending":"待驗證／結果未定", "invalid":"驗證無效",
    "known_valid":"使用既有有效紀錄", "existing_pending":"既有待驗證", "existing_invalid":"既有無效碼",
    "complete":"兌換批次完成", "incomplete":"批次未完全成功", "no_eligible":"無符合條件的成員",
    "auto_disabled":"自動兌換已停用", "scope_changed":"權限、名單或聯盟綁定已變更",
    "database_unavailable":"資料庫暫時無法讀取", "handler_error":"處理程序出錯",
    "cancelled":"處理被取消", "review_required":"尚有成員需要核對", "unknown":"未分類"
}
KINDS = {"queued":"排程", "started":"開始", "finished":"結束", "error":"錯誤", "cancelled":"取消"}


def db_uri(path, write=False):
    return Path(path).resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")


def safe_int(value):
    try:
        return positive(value,"ID")
    except (RosterError, ValueError, TypeError):
        return None


def record_event(path, kind, reason, guild=None, alliance=None, now=None):
    """Journal only classified events; bound the diagnostic journal to 5000 rows.

    Scoped events require both IDs. Shared validation events contain neither.
    Caller catches storage failures so observability never blocks redemption.
    """
    if kind not in EVENT_KINDS:
        raise ValueError("unknown health event")
    if (guild is None) != (alliance is None):
        raise ValueError("health event scope incomplete")
    if guild is not None:
        guild,alliance=safe_int(guild),safe_int(alliance)
        if guild is None or alliance is None:
            raise ValueError("invalid health event scope")
    reason=reason if reason in REASONS else "unknown"
    with closing(sqlite3.connect(db_uri(path,True),uri=True,timeout=0.3)) as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS ops_health_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL,
            guild_id INTEGER, alliance_id INTEGER, kind TEXT NOT NULL, reason TEXT NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS ops_health_events_scope ON ops_health_events(guild_id,alliance_id,id)")
        conn.execute("INSERT INTO ops_health_events(at,guild_id,alliance_id,kind,reason) VALUES(?,?,?,?,?)",
                     (int(time.time() if now is None else now),guild,alliance,kind,reason))
        conn.execute("DELETE FROM ops_health_events WHERE id <= (SELECT MAX(id)-5000 FROM ops_health_events)")


def event_for_job(cog,item,kind,reason):
    """Best effort. Never publish item code, interaction, message, or exception text."""
    try:
        aid=safe_int(item.get("alliance_id"))
        if item.get("alliance_id") is not None and aid is None:
            return
        if aid is None:
            if item.get("operation_type")!="automatic":
                return
            guild=None
        else:
            row=cog.alliance_cursor.execute("SELECT discord_server_id FROM alliance_list WHERE alliance_id=?",(aid,)).fetchone()
            guild=safe_int(row[0]) if row else None
            expected=safe_int(item.get("expected_guild"))
            interaction=item.get("interaction")
            if interaction is not None:
                expected=safe_int(getattr(interaction,"guild_id",None))
                if expected is None:
                    return
            if guild is None or (expected is not None and expected!=guild):
                return
        record_event("db/giftcode.sqlite",kind,reason,guild,aid)
    except (sqlite3.Error,ValueError,AttributeError,TypeError):
        # Diagnostics must never prevent a queued job from running.
        return


def inspect_channel(bot, channel_id, guild_id, purpose):
    """Never reveal names/IDs for inaccessible or foreign guild channels."""
    if channel_id is None:
        return {"status":"unset","channel":None}
    channel=bot.get_channel(safe_int(channel_id)) if safe_int(channel_id) else None
    if channel is None:
        return {"status":"uncached","channel":None}
    if getattr(getattr(channel,"guild",None),"id",None)!=guild_id:
        return {"status":"outside","channel":None}
    if not callable(getattr(channel,"send",None)):
        return {"status":"unsupported","channel":channel}
    if not hasattr(channel,"permissions_for"):
        return {"status":"unknown","channel":channel}
    member=getattr(channel.guild,"me",None)
    if member is None:
        return {"status":"unknown","channel":channel}
    try:
        p=channel.permissions_for(member)
        if not getattr(p,"view_channel",False):
            return {"status":"no_view","channel":channel}
        if purpose=="progress":
            if not getattr(p,"send_messages",False) or not getattr(p,"embed_links",False):
                return {"status":"no_send","channel":channel}
        elif purpose=="intake":
            if not getattr(p,"read_message_history",False):
                return {"status":"no_history","channel":channel}
            if not getattr(p,"send_messages",False) or not getattr(p,"embed_links",False):
                return {"status":"no_reply","channel":channel}
        return {"status":"ok","channel":channel}
    except (TypeError,AttributeError):
        return {"status":"unknown","channel":channel}


def resolve_progress_channel(bot, guild_id, local_id, global_id):
    """Per-alliance progress channel first, then same-guild global fallback."""
    for cid in (local_id,global_id):
        info=inspect_channel(bot,cid,guild_id,"progress")
        if info["status"] in {"ok","unknown"}:
            return info["channel"]
    return None


def task_status(loop):
    if loop is None:
        return {"status":"unavailable","next":None}
    try:
        if loop.failed():
            return {"status":"failed","next":None}
        running=loop.is_running()
        next_at=loop.next_iteration if running else None
        return {"status":"running" if running else "stopped","next":next_at}
    except (AttributeError,RuntimeError):
        return {"status":"unavailable","next":None}


def elapsed_since(stamp, now=None):
    if not isinstance(stamp,(int,float)) or not math.isfinite(stamp):
        return None
    return max(0,int((time.monotonic() if now is None else now)-stamp))


async def runtime_snapshot(cog, aid):
    now=time.monotonic()
    async with cog.validation_queue_lock:
        def matches(item):
            return bool(item and safe_int(item.get("alliance_id"))==aid)
        scoped=[item for item in cog.validation_queue if matches(item)]
        active=getattr(cog,"active_queue_item",None)
        task=getattr(cog,"validation_queue_task",None)
        worker=bool(task and not task.done())
        waiting=len(scoped)
        active_ours=matches(active)
        ages=[elapsed_since(x.get("queued_monotonic"),now) for x in scoped]
        oldest=max((x for x in ages if x is not None),default=None)
        active_age=elapsed_since(active.get("started_monotonic"),now) if active_ours else None
    bot=cog.bot
    try:
        latency=float(bot.latency)*1000
        latency=round(latency) if math.isfinite(latency) and latency>=0 else None
        ready=bool(bot.is_ready())
    except (TypeError,ValueError,AttributeError):
        ready,latency=None,None
    cooldown=getattr(cog,"_redemption_not_before",0)
    return {"waiting":waiting,"active":bool(active_ours),"oldest_wait":oldest,
            "active_age":active_age,"worker":worker,"worker_busy":bool(active),
            "bot_ready":ready,"latency_ms":latency,
            "uptime":elapsed_since(getattr(cog,"health_started_monotonic",None),now),
            "cooldown":max(0,math.ceil(cooldown-now)) if isinstance(cooldown,(float,int)) and math.isfinite(cooldown) else None,
            "validation":task_status(getattr(cog,"periodic_validation_loop",None)),
            "recovery":task_status(getattr(cog,"auto_retry_redemption_loop",None)),
            "message_content":getattr(getattr(bot,"intents",None),"message_content",None)}


class HealthStore:
    def __init__(self,gifts="db/giftcode.sqlite",settings="db/settings.sqlite",roster=None):
        self.gifts=Path(gifts).resolve()
        self.settings=Path(settings).resolve()
        self.roster=roster or MemberStore()
        self.dashboard=GiftDashboardStore(self.gifts,self.roster)

    def config(self,guild,aid,allowed=None):
        alliance,rows=self.roster.members(guild,aid,allowed)
        result={"alliance":alliance,"total":len(rows),"missing":sum(not state_valid(r["kid"]) for r in rows),
                "states":dict(Counter(normalize_state(r["kid"]) for r in rows if state_valid(r["kid"]))),
                "auto":None,"intake_id":None,"progress_id":None,"global_id":None,"interval":None,"codes":None,"issues":[]}
        try:
            with closing(sqlite3.connect(db_uri(self.gifts),uri=True,timeout=2)) as db:
                row=db.execute("SELECT status FROM giftcodecontrol WHERE alliance_id=?",(aid,)).fetchone()
                result["auto"]=bool(row and row[0]==1)
                result["codes"]=dict(db.execute("SELECT COALESCE(validation_status,'pending'),COUNT(*) FROM gift_codes GROUP BY COALESCE(validation_status,'pending')"))
                if table_exists(db,"giftcode_channel"):
                    row=db.execute("SELECT channel_id FROM giftcode_channel WHERE alliance_id=?",(aid,)).fetchone()
                    result["intake_id"]=row[0] if row else None
                else:
                    result["issues"].append("收碼頻道資料表尚不存在")
        except sqlite3.Error:
            result["issues"].append("禮品碼設定資料庫無法讀取")
        try:
            with closing(sqlite3.connect(db_uri(self.roster.alliances),uri=True,timeout=2)) as db:
                row=db.execute("SELECT channel_id,interval FROM alliancesettings WHERE alliance_id=?",(aid,)).fetchone()
                if row:
                    result["progress_id"],result["interval"]=row
        except sqlite3.Error:
            result["issues"].append("聯盟進度頻道設定無法讀取")
        try:
            with closing(sqlite3.connect(db_uri(self.settings),uri=True,timeout=2)) as db:
                row=db.execute("SELECT global_gift_code_channel FROM botsettings WHERE id=1").fetchone()
                result["global_id"]=row[0] if row else None
        except sqlite3.Error:
            result["issues"].append("共用頻道設定無法讀取")
        return result

    def observation(self,guild,aid,state=None,code=None,allowed=None,now=None):
        """Aggregate only current members, current state, and 24-hour latest records."""
        _,rows=self.roster.members(guild,aid,allowed)
        current={r["fid"]:normalize_state(r["kid"]) for r in rows if state_valid(r["kid"])}
        if state is not None:
            current={fid:kid for fid,kid in current.items() if kid==state}
        now=time.time() if now is None else now
        cutoff=datetime.fromtimestamp(now-86400,timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        upper=datetime.fromtimestamp(now,timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        counts=Counter()
        latest=None
        events=[]
        shared=[]
        has_table=False
        with closing(sqlite3.connect(db_uri(self.gifts),uri=True,timeout=2)) as db:
            has_table=table_exists(db,"gift_redemption_attempts")
            if has_table and current:
                # Current FIDs in bounded batches; never return individual records.
                for offset in range(0,len(current),300):
                    fids=list(current)[offset:offset+300]
                    qs=",".join("?" for _ in fids)
                    query=f"SELECT fid,kid,status,updated_at FROM gift_redemption_attempts WHERE alliance_id=? AND updated_at>=? AND updated_at<=? AND fid IN ({qs})"
                    args=[aid,cutoff,upper,*fids]
                    if code is not None:
                        query+=" AND giftcode=?"
                        args.append(code)
                    for fid,kid,status,updated in db.execute(query,args):
                        if current.get(fid)!=kid:
                            continue
                        counts[status if status in LABELS else "ERROR"]+=1
                        if updated and (latest is None or updated>latest):
                            latest=updated
            durable=None
            if table_exists(db,"annaway_jobs"):
                durable=dict(db.execute("SELECT state,COUNT(*) FROM annaway_jobs WHERE guild_id=? AND alliance_id=? GROUP BY state",(guild,aid)))
                durable["recent_attention"]=db.execute("SELECT id,reason FROM annaway_jobs WHERE guild_id=? AND alliance_id=? AND state='attention' ORDER BY id DESC LIMIT 5",(guild,aid)).fetchall()
            unknown=0
            if table_exists(db,"annaway_claims") and current:
                fids=list(current)
                for offset in range(0,len(fids),300):
                    chunk=fids[offset:offset+300]
                    qs=",".join("?" for _ in chunk)
                    sql=f"SELECT COUNT(*) FROM annaway_claims WHERE fid IN ({qs}) AND status IN ('SENDING','OUTCOME_UNKNOWN')"
                    params=list(chunk)
                    if code is not None:
                        sql+=" AND giftcode=?"
                        params.append(code)
                    unknown+=db.execute(sql,params).fetchone()[0]
            if table_exists(db,"ops_health_events"):
                events=db.execute("SELECT at,kind,reason FROM ops_health_events WHERE guild_id=? AND alliance_id=? ORDER BY id DESC LIMIT 5",(guild,aid)).fetchall()
                shared=db.execute("SELECT at,kind,reason FROM ops_health_events WHERE guild_id IS NULL AND alliance_id IS NULL ORDER BY id DESC LIMIT 1").fetchall()
        snapshot=None
        if code is not None:
            details=self.dashboard.overview(guild,aid,code,allowed)
            filtered=[r for r in details["details"] if state is None or r["state"]==state]
            snapshot={"code":code,"validation":details["validation"],"total":len(filtered),
                      "counts":Counter(r["status"] for r in filtered)}
        return {"counts":counts,"current_known":len(current),"latest":latest,"journal_available":has_table,
                "events":events,"shared":shared,"code":snapshot,"durable":durable,"unknown":unknown}

    def save_channel(self,guild,aid,channel_id,purpose,allowed=None):
        """Explicit confirmed local channel setting; never writes shared settings."""
        channel_id=positive(channel_id,"頻道 ID")
        if purpose not in {"intake","progress"}:
            raise RosterError("未知的頻道用途。")
        if allowed is not None and aid not in allowed:
            raise RosterError("無法存取此聯盟。")
        self.roster.members(guild,aid,allowed)
        dbpath=self.gifts if purpose=="intake" else self.roster.alliances
        with closing(sqlite3.connect(db_uri(dbpath,True),uri=True,timeout=2)) as db, db:
            if purpose=="intake":
                db.execute("ATTACH DATABASE ? AS health_alliances",(db_uri(self.roster.alliances),))
                owner_table="health_alliances.alliance_list"
            else:
                owner_table="alliance_list"
            db.execute("BEGIN IMMEDIATE")
            row=db.execute(f"SELECT 1 FROM {owner_table} WHERE alliance_id=? AND discord_server_id=?",(aid,guild)).fetchone()
            if row is None:
                raise RosterError("聯盟綁定已變更，請重新整理。")
            if purpose=="intake":
                if db.execute("SELECT 1 FROM giftcode_channel WHERE channel_id=? AND alliance_id<>?",(channel_id,aid)).fetchone():
                    raise RosterError("此頻道已有其他收碼設定，請選擇另一個頻道。")
                if not db.execute("UPDATE giftcode_channel SET channel_id=? WHERE alliance_id=?",(channel_id,aid)).rowcount:
                    db.execute("INSERT INTO giftcode_channel(alliance_id,channel_id) VALUES(?,?)",(aid,channel_id))
            else:
                if not db.execute("UPDATE alliancesettings SET channel_id=? WHERE alliance_id=?",(channel_id,aid)).rowcount:
                    db.execute("INSERT INTO alliancesettings(alliance_id,channel_id,interval) VALUES(?,?,0)",(aid,channel_id))


def recommendations(config, observation, runtime, channels, state=None):
    """Evidence-based next steps, not a diagnosis from absence of records."""
    suggestions=[]
    if observation.get("unknown"):
        suggestions.append("有送出結果待確認紀錄；核對遊戲收件狀況，勿盲目重送。")
    if observation.get("durable") and observation["durable"].get("attention"):
        suggestions.append("有保留的待確認批次，可至系統／佇列查閱。")
    if not config["total"]:
        suggestions.append("聯盟沒有成員：先到成員中心完成登記。")
    elif state is not None and observation["current_known"]==0:
        suggestions.append(f"目前沒有已登記 #{state} 的成員；待補州別不能推定屬於此州。")
    if config["missing"]:
        suggestions.append(f"{config['missing']} 位成員缺少州別：先確認遊戲州別再填寫。")
    if config["auto"] is False:
        suggestions.append("自動兌換已停用；若需要自動處理，請由管理員開啟。手動兌換不受此開關限制。")
    if config["auto"] is None or config["issues"]:
        suggestions.append("部分設定無法讀取：請確認資料庫與機器人部署狀態。")
    if config.get("codes") is not None and not config["codes"].get("validated",0):
        suggestions.append("共用碼庫目前沒有曾驗證有效的代碼；先新增或等待驗證，不代表 4534 州有異常。")
    if runtime["bot_ready"] is False:
        suggestions.append("Discord 連線尚未就緒，請稍後重新整理。")
    if runtime["message_content"] is False:
        suggestions.append("程式未啟用 Message Content Intent；頻道自動收碼可能無法讀取訊息，需檢查 Discord/GCP 設定。")
    if channels["intake"]["status"] in {"unset","uncached","outside","no_view","unsupported"} and channels["global_intake"]["status"] not in {"ok","no_history","no_reply","unknown"}:
        suggestions.append("此伺服器沒有可確認的收碼頻道；可在頻道設定修正。共用碼也可能來自其他已設定來源。")
    if channels["progress"] is None:
        suggestions.append("沒有可確認的結果回報頻道；這不代表兌換未執行，可設定進度頻道。")
    if runtime["waiting"] and not runtime["worker"]:
        suggestions.append("此聯盟有等待工作，但佇列處理器未執行：需要檢查服務，勿重複加入。")
    if runtime["cooldown"]:
        suggestions.append("目前有 API 冷卻限制，應等待冷卻結束，不強制重試。")
    if runtime["active_age"] is not None and runtime["active_age"]>=900:
        suggestions.append("目前批次執行較久，可能仍在處理大量成員或等待限流，不等於卡死。")
    if any(runtime[k]["status"] in {"failed","stopped"} for k in ("validation","recovery")):
        suggestions.append("背景排程停止或失敗，請檢查服務，不要直接重啟後重送所有碼。")
    counts=observation["counts"]
    if counts.get("STATE_MISMATCH",0) or counts.get("ROLE_NOT_EXIST",0):
        suggestions.append("近期有州別不符／角色待確認；核對 FID 與實際州別，不自動刪除成員。")
    if counts.get("SIGN_ERROR",0) or counts.get("ACCESS_DENIED",0):
        suggestions.append("近期有簽名或存取拒絕：請檢查 API 相容性及授權，勿連續重試。")
    if sum(counts.get(k,0) for k in RETRYABLE_STATUSES):
        suggestions.append("近期有暫時性錯誤；冷卻結束後在禮品碼中心核對可重試成員。")
    if any(counts.get(k,0) for k in {"TIME_ERROR","CDK_NOT_FOUND","USAGE_LIMIT"}):
        suggestions.append("有禮品碼過期、找不到或額度耗盡紀錄；核對代碼狀態，而非反覆重試同一碼。")
    if not counts:
        suggestions.append("最近 24 小時沒有符合範圍的新版結果紀錄；尚不能判定 API 可用或不可用。")
    if observation["code"] and observation["code"]["validation"]!="validated":
        suggestions.append("所選禮品碼不是已驗證有效狀態；先驗證，不直接兌換。")
    return suggestions or ["目前所列設定與近期資料沒有明確阻塞；不代表已即時確認遊戲 API。"]
