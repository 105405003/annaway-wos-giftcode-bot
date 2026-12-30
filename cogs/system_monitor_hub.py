"""Mobile system monitoring center and opt-in, rate-limited operational alerts."""
import asyncio
import logging
import sqlite3
from datetime import datetime,timezone
import discord
from utils.panel_navigation import check_current, return_button, resume, check_version
from utils.discord_panel import TZ, defer_private
from .member_hub import permission_scope, notice, clean, COLOR
from .gift_hub import respond, full_admin
from utils.system_monitor import MonitorStore, runtime_state, issues, issue_records
from utils import monitor_preferences as preferences
from utils.health_monitor import inspect_channel
from utils.gift_dashboard import LABELS
from utils.member_management_v2 import RosterError, page_slice

PREFIX="annaway_gifts:monitor:"
STORE=MonitorStore()
log=logging.getLogger(__name__)
TABS={"summary":"總覽","schedule":"排程紀錄","sources":"收碼來源","alerts":"異常通知"}
STATUS={"running":"運作中","stopped":"已停止","failed":"失敗","unavailable":"無法確認",
        "completed":"執行完畢","idle":"無待處理項目","deferred":"缺合格驗證成員","partial":"部分步驟異常","interrupted":"中斷待確認"}
TRIGGER={"scheduled":"定期","startup":"啟動補掃","manual":"手動"}
KINDS={"validation":"定期驗證","recovery":"自動恢復"}
SOURCE={"ok":"可確認權限","uncached":"尚未取得快取","outside":"綁定不在本伺服器","unsupported":"不支援",
        "no_view":"無查看權限","no_history":"無歷史讀取權限","no_reply":"無回覆權限","unknown":"權限無法確認"}

def stamp(epoch):
    if epoch is None:
        return "尚無紀錄"
    try:
        return datetime.fromtimestamp(epoch,timezone.utc).astimezone(TZ).strftime("%m/%d %H:%M")
    except (TypeError,ValueError,OverflowError,OSError):
        return "時間未知"

def channel_label(channel,interaction):
    try:
        if channel and channel.permissions_for(interaction.user).view_channel:
            return "#"+clean(channel.name,50)
    except (AttributeError,TypeError):
        pass
    return "頻道名稱不顯示"

def inspect_sources(bot,guild,data):
    rows=[]
    for cid,source in data["sources"].items():
        info=inspect_channel(bot,cid,guild,"intake")
        rows.append({**source,**info,"global":cid==data["global_id"]})
    cid=data["global_id"]
    if cid and cid not in data["sources"]:
        info=inspect_channel(bot,cid,guild,"intake")
        # Never expose presence or details of another server's global source.
        if info["channel"] is not None and getattr(getattr(info["channel"],"guild",None),"id",None)==guild:
            rows.append({"alliance_count":0,"activity":data["global_activity"],**info,"global":True})
    return rows

class MonitorSession:
    def __init__(self,cog,interaction):
        self.cog=cog; self.guild=interaction.guild_id; self.owner=interaction.user.id
        self.tab="summary"; self.page=0; self.lock=asyncio.Lock()

    def scope(self,interaction):
        check_current(self)
        return permission_scope(interaction,self.owner,self.guild)

    async def show(self,interaction,status=None):
        allowed=self.scope(interaction)
        await defer_private(interaction)
        data=await asyncio.to_thread(STORE.snapshot,self.guild,allowed)
        if self.scope(interaction)!=allowed:
            raise RosterError("管理範圍已變更。")
        runtime=runtime_state(self.cog)
        sources=inspect_sources(self.cog.bot,self.guild,data)
        warnings=issues(data,runtime,[x["status"] for x in sources])
        is_admin=full_admin(interaction)
        embed=discord.Embed(title="系統監控中心",color=0xF0B65F if warnings else COLOR,
            description=f"可管理聯盟 {data['alliance_count']} 個｜台灣時間 {stamp(data['now'])}"+("\n"+status if status else ""))
        view=MonitorView(self)
        if self.tab=="summary":
            q=data["queue"]; c=q["counts"]
            latency=str(runtime["latency"])+" ms" if runtime["latency"] is not None else "未知"
            conn="已就緒" if runtime["ready"] else "未就緒／未知"
            embed.add_field(name="Discord 與工作處理器",value=f"{conn}｜Gateway {latency}\n處理器 {'執行中' if runtime['worker'] else '閒置／停止'}",inline=False)
            embed.add_field(name="持久化工作",value=f"等待 {c.get('queued',0)}｜執行 {c.get('running',0)}｜近24小時歷史待確認 {c.get('attention',0)}" if q["available"] else "資料不可用",inline=False)
            embed.add_field(name="送出狀態（現有成員）",value=f"結果不明 {data['unknown']}｜送出中 {data['sending']}" if data["unknown"] is not None else "資料不可用",inline=False)
            for key,label in KINDS.items():
                v=runtime[key]
                embed.add_field(name=label,value=f"{STATUS.get(v['status'],'未知')}｜下次 {stamp(v['next'])}",inline=False)
            recent=data["recent"]
            known="、".join(f"{LABELS.get(k,'其他狀態')} {v}" for k,v in recent.most_common(8))
            embed.add_field(name="近24小時本機送出結果",value=(known or "尚無近期紀錄，不代表遊戲 API 異常。")[:1024],inline=False)
            embed.add_field(name="需要檢查",value=("\n".join("• "+x for x in warnings) or "未發現已設定規則的異常；不等同即時遊戲 API 測試。")[:1024],inline=False)
        elif self.tab=="schedule":
            embed.add_field(name="自動恢復固定時段",value="台灣 08:00／20:00（UTC 00:00／12:00）\n啟動時另補掃一次；執行排程不等於全員成功。",inline=False)
            for key,label in KINDS.items():
                v=runtime[key]
                rows=[f"{stamp(start)}｜{TRIGGER.get(trigger,'未知')} · {STATUS.get(state,'未知')}"+(f" → {stamp(end)}" if end else "") for kind,trigger,start,end,state in data["history"] if kind==key]
                embed.add_field(name=label,value=f"{STATUS.get(v['status'],'未知')}｜下次 {stamp(v['next'])}\n"+("\n".join(rows) or "尚無新版排程紀錄。"),inline=False)
            embed.set_footer(text="共用執行程序技術紀錄，不含任何伺服器、聯盟或成員資料。")
        elif self.tab=="sources":
            ok=sum(r["status"]=="ok" for r in sources)
            embed.add_field(name="本伺服器可見收碼來源",value=f"權限可確認 {ok}/{len(sources)}｜沒有本地來源仍可使用共用碼庫。\n尚無收碼紀錄不代表來源失效。",inline=False)
            distribution=data.get("distribution")
            if distribution is None:
                value="尚未建立紀錄或資料不可用。"
            else:
                value=(f"近期確認 {distribution['confirmed']}｜暫緩 {distribution['waiting']}｜保留待核對 {distribution['uncertain']}"
                       "\n僅對外分享碼庫，非遊戲兌換。")
                if distribution["pause"]:
                    value+=f"\n對外分享暫緩至 {stamp(distribution['pause'])}（台灣時間）"
                elif distribution["next"]:
                    value+=f"\n最早可再確認 {stamp(distribution['next'])}（非預定執行時間）"
            embed.add_field(name="共用碼庫｜對外同步",value=value,inline=False)
            page,self.page,pages=page_slice(sources,self.page,6)
            for r in page:
                activity=r["activity"]
                label=channel_label(r["channel"],interaction)
                value=f"{SOURCE.get(r['status'],'未知')}｜綁定聯盟 {r['alliance_count']}"+("｜全域來源" if r["global"] else "")
                if activity:
                    seen,queued,count,dups=activity
                    value+=f"\n最近偵測 {stamp(seen)}｜最近入列 {stamp(queued)}\n新增排程 {count}｜未新增 {dups}（新版累計）"
                else:
                    value+="\n尚無新版收碼紀錄"
                embed.add_field(name=label,value=value,inline=False)
            view.button("上一頁","prev",2,disabled=self.page==0)
            view.button("下一頁","next",2,disabled=self.page+1>=pages)
            embed.set_footer(text=f"第 {self.page+1}/{pages} 頁｜依 Discord 快取與本機入列紀錄；非即時探測")
        elif self.tab=="alerts":
            if not is_admin:
                embed.add_field(name="異常通知",value="僅伺服器管理員可以查閱及修改通知設定。",inline=False)
            else:
                row=data["alert"]
                channel_id=row[0] if row else None
                channel=inspect_channel(self.cog.bot,channel_id,self.guild,"progress") if channel_id else None
                embed.add_field(name="主動通知",value=("已啟用｜"+channel_label(channel["channel"],interaction)+"\n上次通知嘗試："+stamp(row[1])) if channel else "未啟用",inline=False)
                prefs=await asyncio.to_thread(STORE.alert_preferences,self.guild)
                if self.scope(interaction)!=allowed or not full_admin(interaction):
                    raise RosterError("管理權限已變更。")
                view.pref_snapshot=prefs
                embed.add_field(name="通知規則",value="每15分鐘檢查；同一伺服器每6小時最多嘗試一次。全等級包含安全與一般檢查；只收安全警示包含結果不明、佇列不可讀、處理器逾期、排程停止／失敗。不因無新禮品碼而通知。",inline=False)
                embed.add_field(name="通知偏好",value=f"語言：{'English' if prefs.language=='en' else '繁體中文'}｜等級：{'只收安全警示' if prefs.level=='critical' else '全部異常'}\n停用通知時仍可預先設定，不會自動啟用。",inline=False)
                embed.add_field(name="設定方式",value="在你希望接收管理警示的文字頻道開啟此頁，再啟用。只會發布彙整警示，無 FID、禮品碼、個人或跨伺服器資訊。",inline=False)
                view.button("使用目前頻道啟用","enable",2,style=discord.ButtonStyle.primary)
                view.button("停用通知","disable",2,disabled=not channel_id)
                view.button("切換繁中／English","alert_language",3)
                view.button("只收安全警示" if prefs.level=="all" else "接收全部異常","alert_level",3)
        for k,label in TABS.items():
            view.button(label,k,0,style=discord.ButtonStyle.primary if k==self.tab else discord.ButtonStyle.secondary)
        view.button("重新整理","refresh",1)
        if not return_button(self,view,1):view.button("返回總覽","back",1)
        await respond(interaction,embed,view,private=True)

class MonitorView(discord.ui.View):
    def __init__(self,s):
        super().__init__(timeout=600)
        self.session=s; self.pref_snapshot=None
    def button(self,label,action,row,disabled=False,style=discord.ButtonStyle.secondary):
        b=discord.ui.Button(label=label,custom_id=PREFIX+action,row=row,disabled=disabled,style=style)
        async def callback(interaction): await self.action(interaction,action)
        b.callback=callback
        self.add_item(b)

    async def interaction_check(self,interaction):
        try:
            check_version(self.session, self)
            self.session.scope(interaction)
            return True
        except (RosterError,sqlite3.Error):
            await notice(interaction,"沒有此管理權限，請重新開啟。")
            return False

    async def on_error(self,interaction,error,item):
        log.warning("Monitor UI error: %s",type(error).__name__)
        await notice(interaction,"操作未能完成，請重新開啟系統監控。")

    async def action(self,interaction,action):
        s=self.session
        try:
            check_version(self.session, self)
            s.scope(interaction)
            if s.lock.locked():
                await notice(interaction,"監控中心更新中，請稍候。")
                return
            async with s.lock:
                if action=="resume":
                    await resume(s,interaction)
                    return
                if action=="back":
                    from .ops_hub import open_ops_hub
                    await open_ops_hub(s.cog,interaction)
                    return
                if action in TABS: s.tab,s.page=action,0
                elif action=="prev": s.page-=1
                elif action=="next": s.page+=1
                elif action in {"alert_language","alert_level"}:
                    if s.tab!="alerts" or self.pref_snapshot is None or not full_admin(interaction):
                        raise RosterError("僅管理員可在最新通知設定畫面修改偏好。")
                    old=self.pref_snapshot
                    language=("en" if old.language=="zh" else "zh") if action=="alert_language" else old.language
                    level=("critical" if old.level=="all" else "all") if action=="alert_level" else old.level
                    if not STORE.configure_preferences(s.guild,language,level,old):
                        raise RosterError("通知偏好已被更新，請重新整理。")
                    await s.show(interaction,"通知偏好已儲存；啟用狀態不變。")
                    return
                elif action in {"enable","disable"}:
                    if not full_admin(interaction):
                        raise RosterError("只有管理員可修改警示通知。")
                    cid=None
                    if action=="enable":
                        cid=getattr(interaction.channel,"id",None)
                        info=inspect_channel(s.cog.bot,cid,s.guild,"progress")
                        if info["status"]!="ok" or not info["channel"].permissions_for(interaction.user).view_channel:
                            raise RosterError("請在此伺服器內可查看、發送嵌入訊息的頻道啟用。")
                    STORE.configure_alert(s.guild,cid)
                    await s.show(interaction,"異常通知設定已儲存。")
                    return
                elif action!="refresh":
                    raise RosterError("未知操作。")
                await s.show(interaction)
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫暫時不可用，請稍後再試。")

async def open_monitor_hub(cog,interaction):
    try:
        await MonitorSession(cog,interaction).show(interaction)
    except (RosterError,sqlite3.Error) as exc:
        await notice(interaction,str(exc) if isinstance(exc,RosterError) else "監控資料暫時不可用。")

async def send_alerts(cog):
    """Only explicitly opted-in guilds. Reservation precedes send, never game API."""
    store=getattr(cog,"monitor_store",None)
    if store is None:
        return
    try:
        configs=await asyncio.to_thread(store.enabled_alerts)
    except Exception:
        cog.logger.warning("GiftOps: monitor alert settings unavailable")
        return
    for guild,cid in configs:
        try:
            info=inspect_channel(cog.bot,cid,guild,"progress")
            if info["status"]!="ok":
                continue
            data=await asyncio.to_thread(store.snapshot,guild,None)
            runtime=runtime_state(cog)
            sources=inspect_sources(cog.bot,guild,data)
            prefs=await asyncio.to_thread(store.alert_preferences,guild)
            records=preferences.filtered(issue_records(data,runtime,[r["status"] for r in sources]),prefs)
            if not records:
                continue
            warnings=[preferences.message(r,prefs.language) for r in records]
            # Recheck current settings and permissions; reservation preserves the existing
            # six-hour attempt limit even if language, level, or channel changes.
            info=inspect_channel(cog.bot,cid,guild,"progress")
            if info["status"]!="ok" or not store.reserve_alert(guild,cid,expected_preferences=prefs):
                continue
            if store.alert_channel(guild)!=cid or store.alert_preferences(guild)!=prefs:
                continue
            info=inspect_channel(cog.bot,cid,guild,"progress")
            if info["status"]!="ok":continue
            english=prefs.language=="en"
            embed=discord.Embed(title="WOS | System alert" if english else "WOS｜系統異常提醒",description="\n".join("• "+x for x in warnings)[:1800],
                color=0xE7A84F)
            embed.set_footer(text="Use /operations → Monitor for local review. No automatic resend." if english else "請以 /operations → 系統監控 查看資料與處理建議；未自動重送。")
            await asyncio.wait_for(info["channel"].send(embed=embed,allowed_mentions=discord.AllowedMentions.none()),8)
        except Exception as exc:
            cog.logger.warning("GiftOps: monitor alert unavailable: %s",type(exc).__name__)
