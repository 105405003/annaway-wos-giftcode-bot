"""Ephemeral diagnostic center. Refresh and report never contact game APIs."""
import asyncio
import logging
import secrets
import sqlite3
from datetime import datetime, timezone

import discord
from utils.panel_navigation import check_current, check_destination, visit, return_button, resume, check_version, panel_version

from .member_hub import permission_scope, notice, clean, COLOR, HubSession
from .gift_hub import GiftSession, full_admin, respond, VALIDATION, local_time
from utils.member_management_v2 import RosterError, positive, page_slice
from utils.discord_panel import TZ, defer_private
from utils.gift_dashboard import LABELS
from utils.gift_redemption_v2 import SUCCESS_STATUSES, RETRYABLE_STATUSES
from utils.health_monitor import (HealthStore, runtime_snapshot, inspect_channel,
                                  resolve_progress_channel, recommendations, KINDS, REASONS)

PREFIX="annaway_health:"
STORE=HealthStore()
log=logging.getLogger(__name__)
CHANNEL_LABELS={
    "unset":"未設定", "uncached":"設定存在，快取無法確認", "outside":"不在此 Discord 伺服器",
    "unknown":"權限未能確認", "unsupported":"不是可發送文字訊息的頻道", "no_view":"機器人無法查看", "no_send":"缺少發送訊息或嵌入權限",
    "no_history":"缺少讀取歷史權限（不等於無法即時收碼）", "no_reply":"可查看，缺少回報權限",
    "ok":"可使用（依目前 Discord 權限）"
}
TASK_LABELS={"running":"排程運行中","stopped":"已停止","failed":"排程失敗","unavailable":"未知"}


def duration(seconds):
    if seconds is None:
        return "未知"
    if seconds>=86400:
        return f"{seconds//86400} 天 {(seconds%86400)//3600} 小時"
    if seconds>=3600:
        return f"{seconds//3600} 小時 {(seconds%3600)//60} 分"
    if seconds>=60:
        return f"{seconds//60} 分 {seconds%60} 秒"
    return f"{seconds} 秒"


def event_time(value):
    try:
        return datetime.fromtimestamp(value,timezone.utc).astimezone(TZ).strftime("%m/%d %H:%M")
    except (TypeError,ValueError,OverflowError,OSError):
        return "未知時間"


def channel_name(channel,interaction):
    if channel is None:
        return ""
    try:
        if channel.permissions_for(interaction.user).view_channel:
            return f" · #{clean(channel.name,45)}"
    except (AttributeError,TypeError):
        pass
    return " · 頻道名稱不公開"


def channel_line(info,interaction):
    return CHANNEL_LABELS.get(info["status"],"未知")+channel_name(info["channel"],interaction)


async def defer_read(interaction):
    # Slow SQLite reads should never miss Discord's initial interaction deadline.
    await defer_private(interaction)


class HealthSession:
    def __init__(self,cog,interaction,aid=None,code=None,state=None):
        self.cog=cog
        self.owner=interaction.user.id
        self.guild=interaction.guild_id
        self.aid=aid
        self.state=state
        self.code=code
        self.page=0
        self.tab="overview"

    def scope(self,interaction):
        check_current(self)
        return permission_scope(interaction,self.owner,self.guild)

    async def collect(self,interaction):
        allowed=self.scope(interaction)
        aid,code,state=self.aid,self.code,self.state
        config=await asyncio.to_thread(STORE.config,self.guild,aid,allowed)
        try:
            obs=await asyncio.to_thread(STORE.observation,self.guild,aid,state,code,allowed)
        except RosterError:
            # A selected code may have been removed since opening the gift center.
            if code is None or (self.aid,self.code,self.state)!=(aid,code,state):
                raise
            check_destination(self, code, set())
            self.code=code=None
            obs=await asyncio.to_thread(STORE.observation,self.guild,aid,state,None,allowed)
        except sqlite3.Error:
            obs={"counts":{},"current_known":config["states"].get(state,0) if state is not None else sum(config["states"].values()),
                 "latest":None,"events":[],"shared":[],"code":None,"unavailable":True,"journal_available":False}
        runtime=await runtime_snapshot(self.cog,aid)
        # Do not mix results if multiple interactions change the session concurrently.
        if (self.aid,self.code,self.state)!=(aid,code,state):
            raise RosterError("診斷範圍已切換，請重新整理。")
        allowed=self.scope(interaction)
        await asyncio.to_thread(STORE.roster.members,self.guild,aid,allowed)
        if (self.aid,self.code,self.state)!=(aid,code,state):
            raise RosterError("診斷範圍已切換，請重新整理。")
        latest_allowed=self.scope(interaction)
        if latest_allowed is not None and aid not in latest_allowed:
            raise RosterError("無法存取此聯盟。")
        channels={
            "intake":inspect_channel(self.cog.bot,config["intake_id"],self.guild,"intake"),
            "global_intake":inspect_channel(self.cog.bot,config["global_id"],self.guild,"intake"),
            "local_progress":inspect_channel(self.cog.bot,config["progress_id"],self.guild,"progress"),
            "global_progress":inspect_channel(self.cog.bot,config["global_id"],self.guild,"progress"),
            "progress":resolve_progress_channel(self.cog.bot,self.guild,config["progress_id"],config["global_id"]),
        }
        suggestions=recommendations(config,obs,runtime,channels,self.state)
        if obs.get("unavailable"):
            suggestions=[x for x in suggestions if "最近 24 小時沒有" not in x]
            suggestions.append("結果紀錄資料庫暫時無法讀取，無法判定近況。")
        return config,obs,runtime,channels,suggestions

    async def show(self,interaction,status=None):
        allowed=self.scope(interaction)
        await defer_read(interaction)
        alliances=await asyncio.to_thread(STORE.roster.alliances_for,self.guild,allowed)
        if self.scope(interaction) != allowed:
            raise RosterError("管理權限已變更，請重新開啟健康中心。")
        available = {a["alliance_id"] for a in alliances}
        check_destination(self, self.aid, available)
        if self.aid not in available:
            self.aid=self.state=self.code=None
        if self.aid is None and len(alliances)==1:
            self.aid=alliances[0]["alliance_id"]
        view=HealthView(self)
        embed=discord.Embed(title="系統健康中心",description="選擇聯盟，查看可觀測的系統狀態。",color=COLOR)
        if self.aid is None:
            page,self.page,pages=page_slice(alliances,self.page,25)
            if page:
                view.select("選擇診斷聯盟",[discord.SelectOption(label=str(r["name"] or "未命名")[:100],value=str(r["alliance_id"])) for r in page],"alliance",0)
                view.button("上一頁","prev",1,disabled=self.page==0)
                view.button("下一頁","next",1,disabled=self.page+1>=pages)
            else:
                embed.description="目前沒有你可管理的聯盟。"
        else:
            config,obs,runtime,channels,suggestions=await self.collect(interaction)
            embed.title=f"{clean(config['alliance']['name'])}｜系統健康"
            scope=f"#{self.state}" if self.state is not None else "全部州別"
            code=f" · {clean(self.code,40)}" if self.code else " · 所有禮品碼"
            embed.description=f"診斷範圍：{scope}{code}\n讀取本機資料與 Discord 狀態，不送出遊戲兌換請求。"
            if self.tab=="overview":
                auto="已啟用" if config["auto"] else "已停用" if config["auto"] is False else "無法讀取"
                embed.add_field(name="成員與州別",value=f"全聯盟 {config['total']} 人｜已知州別 {config['total']-config['missing']} 人｜待補 {config['missing']} 人\n符合目前州別：{obs['current_known']} 人",inline=False)
                states=" · ".join(f"#{kid}: {count}" for kid,count in sorted(config["states"].items())[:8])
                if states:
                    embed.add_field(name="州別分布",value=states[:1024],inline=False)
                embed.add_field(name="自動兌換與佇列",value=f"{auto}｜等待 {runtime['waiting']} 批｜執行 {'1 批' if runtime['active'] else '0 批'}\nAPI 共用冷卻：{duration(runtime['cooldown'])}",inline=False)
                if config["codes"] is not None:
                    embed.add_field(name="共用碼庫（已存狀態）",value=f"曾驗證有效 {config['codes'].get('validated',0)}｜待驗證 {config['codes'].get('pending',0)}｜無效 {config['codes'].get('invalid',0)}",inline=False)
                embed.add_field(name="優先檢查",value="\n".join("• "+x for x in suggestions[:6])[:1024],inline=False)
                self.add_code_snapshot(embed,obs)
            elif self.tab=="results":
                if obs.get("unavailable"):
                    recent="結果資料庫無法讀取。"
                elif not obs["counts"]:
                    recent="沒有符合範圍的新版紀錄；不是 API 連線測試。"
                else:
                    recent="\n".join(f"{LABELS.get(k,'未知')}: {v}" for k,v in obs["counts"].most_common())[:1024]
                embed.add_field(name="最近 24 小時｜現有成員最新紀錄",value=recent,inline=False)
                embed.add_field(name="最後紀錄（台灣）",value=local_time(obs["latest"]),inline=False)
                self.add_code_snapshot(embed,obs)
                lines=[f"{event_time(at)} · {KINDS.get(k,'未知')}｜{REASONS.get(r,'未知')}" for at,k,r in obs["events"]]
                embed.add_field(name="近期聯盟排程事件（不限州別）",value="\n".join(lines)[:1024] or "尚無新版排程事件。",inline=False)
                embed.add_field(name="下一步",value="\n".join("• "+x for x in suggestions)[:1024],inline=False)
            elif self.tab=="runtime":
                latency=f"{runtime['latency_ms']} ms" if runtime["latency_ms"] is not None else "未知"
                ready="已就緒" if runtime["bot_ready"] else "未就緒" if runtime["bot_ready"] is not None else "未知"
                embed.add_field(name="Discord 連線",value=f"{ready}｜Gateway 延遲 {latency}\n本模組啟用時間：{duration(runtime['uptime'])}",inline=False)
                embed.add_field(name="目前聯盟佇列",value=f"等待 {runtime['waiting']} 批｜執行 {'1 批' if runtime['active'] else '0 批'}\n最久等待：{duration(runtime['oldest_wait']) if runtime['waiting'] else '—'}｜目前執行：{duration(runtime['active_age']) if runtime['active'] else '—'}",inline=False)
                durable=obs.get("durable")
                if durable is not None:
                    embed.add_field(name="持久化工作",value=f"待執行 {durable.get('queued',0)}｜執行中 {durable.get('running',0)}｜保留待確認 {durable.get('attention',0)}\n重啟後接續處理；歷史待確認保留供查閱。",inline=False)
                    lines=[f"#{jid} · {REASONS.get(reason,'需確認')}" for jid,reason in durable.get("recent_attention",[])]
                    if lines:
                        embed.add_field(name="近期待確認批次（不限州別）",value="\n".join(lines),inline=False)
                if obs.get("unknown"):
                    embed.add_field(name="送出結果不明",value=f"{obs['unknown']} 筆 FID × 禮品碼紀錄已鎖定，請由管理員核對遊戲結果。",inline=False)
                worker="執行中" if runtime["worker"] else "閒置／未啟動"
                if runtime["waiting"] and not runtime["worker"]:
                    worker="⚠️ 有待處理工作但處理器未執行"
                embed.add_field(name="共用處理器",value=f"{worker}\n共用 API 冷卻：{duration(runtime['cooldown'])}",inline=False)
                for key,label in (("validation","定期驗證"),("recovery","自動恢復（台灣 08:00／20:00）")):
                    task=runtime[key]
                    next_at=task["next"]
                    timing=next_at.astimezone(TZ).strftime("%m/%d %H:%M") if next_at else "未知"
                    embed.add_field(name=label,value=f"{TASK_LABELS.get(task['status'],'未知')}｜下次 {timing}",inline=False)
                shared=obs["shared"]
                if shared:
                    at,kind,reason=shared[0]
                    embed.add_field(name="最近共用驗證事件（不含代碼或其他聯盟資料）",value=f"{event_time(at)} · {KINDS.get(kind,'未知')}｜{REASONS.get(reason,'未知')}",inline=False)
                else:
                    embed.add_field(name="共用驗證事件",value="尚無新版紀錄。",inline=False)
                embed.add_field(name="訊息內容 Intent",value="程式已要求（Portal 授權仍需人工確認）" if runtime["message_content"] else "未開啟或無法確認",inline=False)
            elif self.tab=="channels":
                self.add_channel_fields(embed,config,channels,interaction)
                view.button("設定收碼頻道","intake_config",2,disabled=not full_admin(interaction))
                view.button("設定進度頻道","progress_config",2,disabled=not full_admin(interaction))
                view.button("聯盟設定精靈","setup",2,disabled=not full_admin(interaction))
                embed.add_field(name="收碼方式",value="聯盟收碼頻道可共用，可貼單行代碼或 Code: 代碼；全域收碼頻道使用 Code: 代碼。禮品碼進入共用碼庫，所有已啟用自動兌換的聯盟依合格成員處理。",inline=False)
            view.button("切換聯盟","switch",0,disabled=len(alliances)<2)
            view.button("篩選州別","state",0)
            view.button("清除州別","clear_state",0,disabled=self.state is None)
            for key,label in (("overview","總覽"),("results","近期結果"),("runtime","系統／佇列"),("channels","頻道設定")):
                view.button(label,"tab_"+key,1,style=discord.ButtonStyle.primary if self.tab==key else discord.ButtonStyle.secondary)
            view.button("成員中心","members",3)
            view.button("禮品碼中心","gifts",3)
            view.button("聯盟總覽","ops",3)
            view.button("系統監控","monitor",3)
            view.button("診斷摘要","report",4)
            embed.set_footer(text="僅觀測現有資料；未執行即時遊戲 API 探測。")
        if status:
            embed.description+="\n\n"+status
        view.button("重新整理","refresh",4)
        if not return_button(self,view,4):
            view.button("返回設定","back",4)
        await respond(interaction,embed,view)

    @staticmethod
    def add_code_snapshot(embed,obs):
        if not obs["code"]:
            return
        data=obs["code"]
        counts=data["counts"]
        success=sum(counts.get(x,0) for x in SUCCESS_STATUSES)
        retry=sum(counts.get(x,0) for x in RETRYABLE_STATUSES)
        embed.add_field(name="所選禮品碼｜目前名單",value=f"{VALIDATION.get(data['validation'],'未知')}｜{success}/{data['total']} 已領\n{counts.get('NO_RECORD',0)} 無紀錄｜{retry} 暫時失敗可供檢查｜{counts.get('NO_STATE',0)} 待補州別",inline=False)

    @staticmethod
    def add_channel_fields(embed,config,channels,interaction):
        embed.add_field(name="聯盟收碼頻道",value=channel_line(channels["intake"],interaction),inline=False)
        embed.add_field(name="共用收碼頻道",value=channel_line(channels["global_intake"],interaction),inline=False)
        embed.add_field(name="聯盟進度頻道",value=channel_line(channels["local_progress"],interaction),inline=False)
        embed.add_field(name="共用進度備援",value=channel_line(channels["global_progress"],interaction),inline=False)
        effective=channels["progress"]
        embed.add_field(name="預計回報路徑（依快取）",value=("聯盟優先，無可用則共用備援"+channel_name(effective,interaction)) if effective else "沒有可確認的回報頻道；不會阻擋兌換。",inline=False)
        if config["issues"]:
            embed.add_field(name="設定讀取提示",value="\n".join(config["issues"]),inline=False)

    async def report(self,interaction):
        await defer_read(interaction)
        config,obs,runtime,channels,suggestions=await self.collect(interaction)
        lines=["**Annaway 診斷摘要｜"+datetime.now(TZ).strftime("%Y-%m-%d %H:%M")+"（台灣）**",
               f"聯盟：{clean(config['alliance']['name'])}｜州別：{self.state if self.state else '全部'}",
               f"已知州別 {config['total']-config['missing']}／{config['total']}｜待補 {config['missing']}",
               f"佇列等待 {runtime['waiting']}，執行 {int(runtime['active'])}｜冷卻 {duration(runtime['cooldown'])}",
               "近24h 最新符合範圍結果："+("、".join(f"{LABELS.get(k,'未知')} {v}" for k,v in obs["counts"].items()) or ("無法讀取" if obs.get("unavailable") else "無紀錄"))]
        lines.extend("• "+x for x in suggestions)
        lines.append("僅本機觀測，未送出遊戲兌換請求。")
        await notice(interaction,"\n".join(lines)[:1900])


class HealthView(discord.ui.View):
    def __init__(self,session):
        super().__init__(timeout=600)
        self.session=session

    def button(self,label,action,row,disabled=False,style=discord.ButtonStyle.secondary):
        item=discord.ui.Button(label=label,custom_id=PREFIX+action,row=row,disabled=disabled,style=style)
        async def callback(interaction):
            await self.action(interaction,action)
        item.callback=callback
        self.add_item(item)

    def select(self,placeholder,options,action,row):
        item=discord.ui.Select(placeholder=placeholder,options=options,custom_id=PREFIX+action,row=row)
        async def callback(interaction):
            await self.action(interaction,action,item.values[0])
        item.callback=callback
        self.add_item(item)

    async def interaction_check(self,interaction):
        try:
            check_version(self.session, self)
            self.session.scope(interaction)
            return True
        except (RosterError,sqlite3.Error):
            await notice(interaction,"此診斷無法驗證目前權限，請重新開啟 /health。")
            return False

    async def on_error(self,interaction,error,item):
        log.exception("Health hub error",exc_info=error)
        await notice(interaction,"無法完成診斷，請重新開啟 /health。")

    async def action(self,interaction,action,value=None):
        s=self.session
        try:
            check_version(self.session, self)
            allowed=s.scope(interaction)
            if action=="resume":
                await resume(s,interaction)
                return
            if action=="back":
                await interaction.client.get_cog("Alliance")._show_settings_menu(interaction,from_button=True)
                return
            if action=="monitor":
                from .system_monitor_hub import MonitorSession
                await visit(s,MonitorSession(s.cog,interaction),interaction,("聯盟健康","health"))
                return
            if action=="alliance":
                aid=int(value)
                STORE.roster.members(s.guild,aid,allowed)
                s.aid,s.code,s.state=aid,None,None
            elif action=="switch":
                s.aid,s.state,s.code=None,None,None
            elif action=="prev":
                s.page-=1
            elif action=="next":
                s.page+=1
            elif action.startswith("tab_"):
                s.tab=action.removeprefix("tab_")
            elif action=="state":
                await interaction.response.send_modal(HealthStateModal(s))
                return
            elif action=="clear_state":
                s.state=None
            elif action=="report":
                await s.report(interaction)
                return
            elif action=="ops":
                from .ops_hub import OpsSession
                other=OpsSession(s.cog,interaction,s.code)
                other.state=s.state
                await visit(s,other,interaction,("聯盟健康","health"))
                return
            elif action in {"members","gifts"}:
                STORE.roster.members(s.guild,s.aid,allowed)
                if action=="members":
                    other=HubSession(interaction)
                    other.aid=s.aid
                    if s.state:
                        other.query="#"+str(s.state)
                    await visit(s,other,interaction,("聯盟健康","health"))
                else:
                    other=GiftSession(s.cog,interaction)
                    other.aid,other.code=s.aid,s.code
                    await visit(s,other,interaction,("聯盟健康","health"),status="已切換為聯盟全部州別。" if s.state else None)
                return
            elif action=="setup":
                if not full_admin(interaction) or s.aid is None:
                    raise RosterError("請由管理員選擇聯盟後設定。")
                from .alliance_onboarding import open_alliance_setup
                await open_alliance_setup(interaction,aid=s.aid)
                return
            elif action in {"intake_config","progress_config"}:
                if not full_admin(interaction):
                    raise RosterError("只有管理員可設定頻道。")
                STORE.roster.members(s.guild,s.aid,allowed)
                await ChannelConfigView(s,"intake" if action=="intake_config" else "progress").show(interaction)
                return
            await s.show(interaction)
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫無法讀取，請稍後重試。")


class HealthStateModal(discord.ui.Modal):
    def __init__(self,session):
        super().__init__(title="州別診斷",custom_id=PREFIX+"state:"+secrets.token_hex(8),timeout=300)
        self.session=session
        self.panel_version = panel_version(session)
        self.selection=(session.aid,session.code)
        self.state=discord.ui.TextInput(label="州別（留空＝全部）",placeholder="例如 4534",default=str(session.state) if session.state is not None else None,required=False,max_length=20)
        self.add_item(self.state)

    async def on_submit(self,interaction):
        try:
            check_version(self.session, self)
            self.session.scope(interaction)
            if (self.session.aid,self.session.code)!=self.selection:
                raise RosterError("聯盟或禮品碼已切換，請重新篩選。")
            raw=self.state.value.strip().removeprefix("#")
            self.session.state=positive(raw,"州別") if raw else None
            await self.session.show(interaction)
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫無法讀取，請稍後重試。")


class ChannelConfigView(HealthView):
    bind_target = True

    def __init__(self,session,purpose):
        super().__init__(session)
        self.aid=session.aid
        self.purpose=purpose
        self.selected=None

    def validate_channel(self,interaction,channel_id):
        info=inspect_channel(self.session.cog.bot,channel_id,self.session.guild,self.purpose)
        channel=info["channel"]
        if not isinstance(channel,discord.TextChannel):
            raise RosterError("請選擇同一伺服器的可用文字頻道。")
        if info["status"]!="ok":
            raise RosterError("此頻道無法設定："+CHANNEL_LABELS.get(info["status"],"請選擇可用文字頻道。"))
        if not channel.permissions_for(interaction.user).view_channel:
            raise RosterError("你沒有查看選定頻道的權限。")
        return channel

    def authorize(self,interaction):
        allowed=self.session.scope(interaction)
        if not full_admin(interaction) or self.session.aid!=self.aid:
            raise RosterError("管理權限或目標聯盟已變更。")
        STORE.roster.members(self.session.guild,self.aid,allowed)
        return allowed

    async def show(self,interaction):
        self.authorize(interaction)
        self.clear_items()
        title="收碼頻道" if self.purpose=="intake" else "進度頻道"
        description="選擇本伺服器可用的文字頻道，可與其他聯盟共用。確認後只會修改此聯盟的設定。"
        if self.selected is not None:
            channel=self.validate_channel(interaction,self.selected)
            description+=f"\n目前選取：#{clean(channel.name,60)}"
        embed=discord.Embed(title=f"設定{title}",description=description,color=COLOR)
        select=discord.ui.ChannelSelect(placeholder="選擇文字頻道",channel_types=[discord.ChannelType.text],
                min_values=1,max_values=1,row=0,custom_id=PREFIX+"channel:"+secrets.token_hex(4))
        async def callback(i):
            await self.action(i,"select_channel",select.values[0].id)
        select.callback=callback
        self.add_item(select)
        self.button("確認儲存","save",1,disabled=self.selected is None,style=discord.ButtonStyle.success)
        self.button("取消","cancel",1)
        await respond(interaction,embed,self)

    async def action(self,interaction,action,value=None):
        s=self.session
        try:
            check_version(self.session, self)
            allowed=self.authorize(interaction)
            if action=="cancel":
                self.replaced = True
                s.tab="channels"
                await s.show(interaction)
            elif action=="select_channel":
                self.validate_channel(interaction,value)
                # Keep the previous control bound to the channel it displayed.
                fresh = ChannelConfigView(s, self.purpose)
                fresh.selected = int(value)
                self.replaced = True
                await fresh.show(interaction)
            elif action=="save":
                if self.selected is None:
                    raise RosterError("請先選擇頻道。")
                # Recheck Discord channel permissions and current roster scope at write.
                self.validate_channel(interaction,self.selected)
                STORE.save_channel(s.guild,self.aid,self.selected,self.purpose,allowed)
                self.replaced = True
                s.tab="channels"
                await s.show(interaction,"✅ 已儲存此聯盟的頻道設定。")
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "頻道設定未能儲存，請重新整理確認。")


async def open_health_hub(cog,interaction,aid=None,code=None,state=None):
    try:
        await HealthSession(cog,interaction,aid,code,state).show(interaction)
    except (RosterError,sqlite3.Error) as exc:
        await notice(interaction,str(exc) if isinstance(exc,RosterError) else "健康中心無法讀取資料庫，請稍後重試。")
