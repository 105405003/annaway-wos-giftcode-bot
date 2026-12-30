"""Mobile operations center; scoped read-only overview and durable job viewer."""
import asyncio
import logging
import secrets
import sqlite3
from datetime import datetime, timezone

import discord
from utils.panel_navigation import check_current, check_destination, visit, return_button, resume, check_version, panel_version

from .member_hub import permission_scope, notice, clean, COLOR
from .gift_hub import GiftSession, respond, VALIDATION
from utils.member_management_v2 import RosterError, page_slice, positive
from utils.ops_dashboard import OpsDashboardStore, filter_alliances
from utils.health_monitor import REASONS
from utils.discord_panel import TZ, defer_private

PREFIX="annaway_gifts:ops:"
STORE=OpsDashboardStore()
log=logging.getLogger(__name__)
FILTERS={"all":"全部聯盟","incomplete":"尚未全員領取","disabled":"未開啟自動兌換","complete":"全員已領取"}
JOB_FILTERS={"active":"等待／執行中","attention":"近 24 小時待確認","all":"全部（含近 24 小時待確認）"}


def timing(value):
    if value is None:
        return "未知"
    try:
        return datetime.fromtimestamp(value,timezone.utc).astimezone(TZ).strftime("%m/%d %H:%M")
    except (ValueError,OverflowError,OSError):
        return "未知"


def queue_line(q):
    if not q["available"]:
        return "持久化佇列資料不可用"
    c=q["counts"]
    return f"等待 {c.get('queued',0)}｜執行 {c.get('running',0)}｜近 24 小時待確認 {c.get('attention',0)}"


class OpsSession:
    def __init__(self,cog,interaction,code=None):
        self.cog=cog
        self.owner=interaction.user.id
        self.guild=interaction.guild_id
        self.code=code
        self.state=None
        self.filter="all"
        self.page=self.code_page=self.job_page=0
        self.job_filter="active"
        self.job_all_codes=True
        self.lock=asyncio.Lock()

    def scope(self,interaction):
        check_current(self)
        return permission_scope(interaction,self.owner,self.guild)

    async def _read(self,interaction,func,*args):
        allowed=self.scope(interaction)
        await defer_private(interaction)
        result=await asyncio.to_thread(func,self.guild,allowed,*args)
        if self.scope(interaction)!=allowed:
            raise RosterError("管理範圍已變更，請重新開啟 /gifts。")
        return result

    async def show(self,interaction):
        data=await self._read(interaction,STORE.collect,self.code,self.state)
        check_destination(self, self.code, {data["code"]})
        self.code=data["code"]
        rows=data["rows"]
        shown=filter_alliances(rows,self.filter)
        # Prioritize populated incomplete alliances; keep empty alliances visible at the end.
        shown.sort(key=lambda r:(r["total"]==0,r["complete"],r["auto"],r["name"].casefold() if r["name"] else "",r["aid"]))
        page,self.page,pages=page_slice(shown,self.page,5)
        view=OpsView(self)
        embed=discord.Embed(title="聯盟營運總覽",color=COLOR,
            description=f"{'所有州別' if self.state is None else '#'+str(self.state)} · 聯盟 {len(rows)} 個｜自動兌換 {data['auto']} 個\n現有成員 {data['total']} 人")
        if self.code is not None:
            held,total=data["held"],data["total"]
            pct=("100%" if held==total else f"{min(99.9,held/total*100):.1f}%") if total else "—"
            embed.add_field(name=f"{clean(self.code,50)}｜{VALIDATION.get(data['validation'],'未知')}",
                value=f"已領 {held}/{total} · {pct}\n有成員聯盟 {data['complete']}/{sum(r['total']>0 for r in rows)} 全員已領｜空聯盟 {sum(r['total']==0 for r in rows)}\n"
                      f"無紀錄 {data['new']}｜暫時失敗 {data['retry']}｜未領待補州 {data['missing_unheld']}｜其他待確認 {data['other']}",
                inline=False)
            if data["validation"]!="validated":
                embed.add_field(name="歷史檢視",value="此碼尚未驗證或已無效，不代表可兌換。",inline=False)
            if data["unknown"]:
                embed.add_field(name="送出結果不明",value=f"{data['unknown']} 人需人工核對，禁止自動重送。",inline=False)
        else:
            embed.add_field(name="共用碼庫",value="尚無禮品碼；可選擇聯盟新增。",inline=False)
        embed.add_field(name="所選禮品碼的持久化工作" if self.code else "持久化工作",value=queue_line(data["queue"])+("\n工作按聯盟統計，不依州別切分。" if self.state is not None else ""),inline=False)
        if data["queue"]["unreadable"]:
            embed.add_field(name="工作資料異常",value="有無法讀取的工作內容，請至任務中心查看。",inline=False)
        for row in page:
            if row["held"] is not None:
                coverage=f"{row['held']}/{row['total']} 已領" if row["total"] else "尚無成員"
            else:
                coverage=f"{row['total']} 人"
            auto="自動啟用" if row["auto"] else "自動停用"
            status="✅ 全員已領" if row["complete"] else ("尚未全員領取" if row["total"] and self.code else "")
            work=f"｜等待 {row['queued']}／執行 {row['running']}" if row["queued"] is not None and (row["queued"] or row["running"]) else ""
            embed.add_field(name=f"{clean(row['name'],50)} · {coverage}",
                            value=f"{auto}｜待補州 {row['missing']}{work}"+(f"\n{status}" if status else ""),inline=False)
        if not page:
            embed.add_field(name="聯盟",value="此篩選沒有符合的聯盟。",inline=False)
        codes,self.code_page,code_pages=page_slice(data["codes"],self.code_page,20)
        if codes:
            options=[discord.SelectOption(label=clean(row["code"],100),value=row["code"],description=VALIDATION.get(row["validation"],"未知"),default=row["code"]==self.code)
                for row in codes if isinstance(row["code"],str) and 0<len(row["code"])<=100]
            if options:
                view.select(f"切換禮品碼（{self.code_page+1}/{code_pages} 頁）",options,"code",0)
        if page:
            view.select("選擇聯盟管理",[
                discord.SelectOption(label=clean(row["name"],100)[:100],value=str(row["aid"]),description=("尚無成員" if not row["total"] else (f"{row['held']}/{row['total']} 已領" if row["held"] is not None else f"{row['total']} 人"))) for row in page],"alliance",1)
        view.select("篩選聯盟",[discord.SelectOption(label=label,value=key,default=self.filter==key) for key,label in FILTERS.items()],"filter",2)
        routed = getattr(self, "navigation", None) is not None
        if pages > 1 or not routed:
            view.button("聯盟◀","prev",3,disabled=self.page==0)
            view.button("聯盟▶","next",3,disabled=self.page+1>=pages)
        if code_pages > 1 or not routed:
            view.button("碼庫◀","cprev",3,disabled=self.code_page==0)
            view.button("碼庫▶","cnext",3,disabled=self.code_page+1>=code_pages)
        view.button("更新","refresh",3)
        view.button("任務中心","jobs",4,style=discord.ButtonStyle.primary)
        view.button("篩選州別" if self.state is None else f"州別 #{self.state}","state",4)
        view.button("多碼工作台","portfolio",4)
        view.button("系統監控","monitor",3 if routed and (pages == 1 or code_pages == 1) else 4)
        if not return_button(self,view,4):
            view.button("返回設定","back",4)
        embed.set_footer(text=f"{FILTERS[self.filter]} · 聯盟 {self.page+1}/{pages} 頁 · 碼庫 {self.code_page+1}/{code_pages} 頁｜本機資料；非即時遊戲狀態")
        await respond(interaction,embed,view)

    async def jobs(self,interaction):
        selected=None if self.job_all_codes else self.code
        data=await self._read(interaction,STORE.queue_snapshot,selected)
        view=OpsView(self)
        description=("所有禮品碼" if self.job_all_codes else f"所選禮品碼：{clean(self.code)}")+" · 可管理聯盟（不限州別）\n"+queue_line(data)
        embed=discord.Embed(title="聯盟任務中心",description=description,color=COLOR)
        jobs=data["jobs"]
        if self.job_filter=="active":
            jobs=[r for r in jobs if r["state"] in {"queued","running"}]
        elif self.job_filter=="attention":
            jobs=[r for r in jobs if r["state"]=="attention"]
        page,self.job_page,pages=page_slice(jobs,self.job_page,6)
        for job in page:
            state={"queued":"等待","running":"執行中","attention":"保留待確認"}[job["state"]]
            stamp="可執行時間 "+timing(job["due"]) if job["state"]=="queued" else "最後更新 "+timing(job["updated"])
            embed.add_field(name=f"#{job['id']} · {clean(job['name'],40)} · {state}",
                value=f"{clean(job['code'],40) if job['code'] else '代碼資料異常'}｜{stamp}\n"
                      f"重試次數 {job['retries']}｜{REASONS.get(job['reason'],'尚無原因／需確認')}",inline=False)
        if not page:
            embed.add_field(name="任務",value="目前沒有符合篩選的工作。" if data["available"] else "工作資料無法讀取。",inline=False)
        if data["unreadable"]:
            embed.add_field(name="資料異常",value=f"{data['unreadable']} 筆工作內容不可讀；不會自動重新送出。",inline=False)
        view.select("篩選任務",[discord.SelectOption(label=label,value=key,default=self.job_filter==key) for key,label in JOB_FILTERS.items()],"job_filter",0)
        routed = getattr(self, "navigation", None) is not None
        if self.code is not None or not routed:
            view.button("所有碼" if not self.job_all_codes else "僅所選碼","job_code",1,disabled=self.code is None)
        if pages > 1 or not routed:
            view.button("上一頁","job_prev",1,disabled=self.job_page==0)
            view.button("下一頁","job_next",1,disabled=self.job_page+1>=pages)
        view.button("更新","job_refresh",1)
        view.button("單碼總覽","overview",2,style=discord.ButtonStyle.primary)
        return_button(self,view,2)
        embed.set_footer(text=f"{self.job_page+1}/{pages} 頁｜不含共用驗證與其他聯盟工作；歷史待確認不等於目前兌換失敗。")
        await respond(interaction,embed,view)


class OpsView(discord.ui.View):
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
        if not options:
            return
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
            await notice(interaction,"沒有此管理權限，請重新開啟 /gifts。")
            return False

    async def on_error(self,interaction,error,item):
        log.error("Operations hub component error: %s",type(error).__name__)
        await notice(interaction,"操作未能完成，請重新開啟 /gifts。")

    async def action(self,interaction,action,value=None):
        s=self.session
        try:
            check_version(self.session, self)
            allowed=s.scope(interaction)
            # Do not allow old controls to change session state during a refresh.
            if s.lock.locked():
                await notice(interaction,"總覽更新中，請稍候。")
                return
            async with s.lock:
                if action=="resume":
                    await resume(s,interaction)
                    return
                if action=="back":
                    await interaction.client.get_cog("Alliance")._show_settings_menu(interaction,from_button=True)
                    return
                if action=="portfolio":
                    from .portfolio_hub import PortfolioSession
                    ns=PortfolioSession(s.cog,interaction);ns.state=s.state
                    await visit(s,ns,interaction,("單碼總覽","overview"))
                    return
                if action=="monitor":
                    from .system_monitor_hub import MonitorSession
                    await visit(s,MonitorSession(s.cog,interaction),interaction,("單碼總覽","overview"))
                    return
                if action=="alliance":
                    try:
                        aid=int(value)
                    except (ValueError,TypeError):
                        raise RosterError("找不到聯盟。")
                    STORE.dashboard.roster.members(s.guild,aid,allowed)
                    session=GiftSession(s.cog,interaction)
                    session.aid,session.code=aid,s.code
                    await visit(s,session,interaction,("單碼總覽","overview"),status="已切換至此聯盟的全部州別；兌換範圍以確認頁為準。" if s.state is not None else None)
                    return
                if action=="state":
                    await interaction.response.send_modal(OpsStateModal(s))
                    return
                if action=="clear_state":
                    s.state,s.page=None,0
                elif action=="code":
                    if not STORE.dashboard.roster.alliances_for(s.guild,allowed) or value not in {r["code"] for r in STORE.dashboard.codes()}:
                        raise RosterError("禮品碼已不存在，請重新整理。")
                    s.code,s.page=value,0
                elif action=="filter":
                    if value not in FILTERS:
                        raise RosterError("未知篩選。")
                    s.filter,s.page=value,0
                elif action=="prev": s.page-=1
                elif action=="next": s.page+=1
                elif action=="cprev": s.code_page-=1
                elif action=="cnext": s.code_page+=1
                elif action=="jobs":
                    s.job_page=0
                    await s.jobs(interaction)
                    return
                elif action=="job_filter":
                    if value not in JOB_FILTERS:
                        raise RosterError("未知任務篩選。")
                    s.job_filter,s.job_page=value,0
                    await s.jobs(interaction)
                    return
                elif action in {"job_code","job_prev","job_next","job_refresh"}:
                    if action=="job_code":
                        s.job_all_codes,s.job_page=not s.job_all_codes,0
                    elif action=="job_prev": s.job_page-=1
                    elif action=="job_next": s.job_page+=1
                    await s.jobs(interaction)
                    return
                elif action not in {"overview","refresh"}:
                    raise RosterError("未知操作。")
                await s.show(interaction)
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫忙碌，請重新整理。")


class OpsStateModal(discord.ui.Modal):
    def __init__(self,session):
        super().__init__(title="營運總覽｜州別篩選",custom_id=PREFIX+"state:"+secrets.token_hex(6),timeout=300)
        self.session=session
        self.panel_version = panel_version(session)
        self.state=discord.ui.TextInput(label="州別（留空＝全部）",placeholder="例如 4534",default=str(session.state) if session.state is not None else None,required=False,max_length=20)
        self.add_item(self.state)

    async def on_submit(self,interaction):
        s=self.session
        try:
            check_version(self.session, self)
            s.scope(interaction)
            if s.lock.locked():
                raise RosterError("總覽更新中，請稍後再試。")
            raw=self.state.value.strip().removeprefix("#")
            state=positive(raw,"州別") if raw else None
            async with s.lock:
                s.state,s.page=state,0
                await s.show(interaction)
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫忙碌，請重新整理。")


async def open_ops_hub(cog,interaction,code=None):
    try:
        await OpsSession(cog,interaction,code).show(interaction)
    except (RosterError,sqlite3.Error) as exc:
        await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫暫時無法讀取，請稍後重試。")
