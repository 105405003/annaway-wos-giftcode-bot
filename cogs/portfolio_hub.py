"""Phase 16–18 bilingual private multi-code overview and review workbench."""
import asyncio
import logging
import secrets
import sqlite3

import discord
from utils.panel_navigation import check_current, visit, return_button, resume
from utils.discord_panel import defer_private
from .member_hub import permission_scope,notice,clean,COLOR
from .gift_hub import respond,GiftSession
from utils.member_management_v2 import RosterError,page_slice,positive
from utils.portfolio_dashboard import PortfolioStore, technical_actions, order_issues
from utils.system_monitor import runtime_state

STORE=PortfolioStore()
PREFIX="annaway_portfolio:"
log=logging.getLogger(__name__)
TABS={"codes":("禮品碼","Gift codes"),"alliances":("聯盟","Alliances"),"review":("處理建議","Review")}
ISSUES={
    "unknown":("送出結果不明","Outcome unknown","先向玩家核對領取結果；不要自動重送。","Verify in game with the player; never automatically resend.","critical"),
    "identity":("角色／州別資料待確認","Player or state needs review","先核對 FID 與實際州別；不要直接重送。","Verify FID and current state before any retry.","review"),
    "legacy":("舊紀錄待核對","Legacy record needs review","核對舊紀錄的州別與聯盟；不要直接重送。","Check legacy scope and result; do not blindly resend.","review"),
    "auto_off":("自動兌換已停用","Auto-redemption off","若是預期設定，無須變更；否則至聯盟設定確認。","If intentional, no action; otherwise review alliance settings.","review"),
    "missing_state":("成員尚無有效州別","Missing member state","至成員中心核對實際州別，不猜測或批次覆蓋有效資料。","Verify actual states in Members; never guess or overwrite valid states.","review"),
    "queue_unavailable":("佇列資料不可讀","Queue unavailable","至系統監控檢查資料庫，不代表遊戲 API 異常。","Inspect the local database in System monitor; this does not prove an API outage.","critical"),
    "queue_malformed":("部分工作內容無法讀取","Unreadable job payloads","至任務中心核對；不要重建或重送原工作。","Inspect Jobs; do not reconstruct or resend original jobs.","critical"),
    "overdue":("等待工作逾期且處理器未運行","Overdue jobs with inactive worker","工作已等待超過 30 分鐘；至任務中心與系統監控檢查，勿重複入列。","Jobs are overdue by over 30 minutes. Check Jobs and Monitor; do not enqueue duplicates.","critical"),
    "stale":("執行工作長時間未更新","Long-running jobs","超過 2 小時未更新；可能是限流或處理延遲，不代表兌換失敗。","No update for over 2 hours. Review throttling or delay; this does not prove failure.","review"),
    "schedule_recovery":("自動恢復排程停止／失敗","Recovery schedule stopped","至系統監控檢查排程，不手動重送未知結果。","Inspect the schedule in Monitor; never blindly resend unknown outcomes.","critical"),
    "schedule_validation":("定期驗證排程停止／失敗","Validation schedule stopped","至系統監控查看排程狀態，未確認前不要判定碼失效。","Inspect schedule state in Monitor; do not infer code invalidity.","critical"),
    "attention":("近 24 小時歷史工作待確認","Recent jobs need review","先查看任務中心；歷史工作待確認不等於現有成員失敗。","Review Jobs; historical attention does not prove current member failure.","review"),
    "retry":("暫時性錯誤","Temporary errors","先確認等待／執行中的工作；只對符合條件的有效碼使用既有重試流程。","Check queued/running jobs first. Use existing retry only for eligible validated codes.","routine"),
    "other":("其他結果待確認","Other results need review","開啟未領詳情逐一核對原因；不直接重試。","Inspect unconfirmed results individually; do not blindly retry.","review"),
    "new":("尚無兌換紀錄","No redemption record","不是失敗；有效碼且資料合格才可首次兌換。先確認佇列與排程。","Not a failure. Check queue/schedule; first claims only for eligible codes.","routine"),
}
SEVERITY={"critical":("優先安全檢查","Safety first"),"review":("建議核對","Needs review"),"routine":("一般待辦","Routine")}
ISSUE_FILTERS={"all":("全部建議","All actions"),"critical":("優先安全檢查","Safety first"),"review":("建議核對","Needs review"),"routine":("一般待辦","Routine")}

def bar(held,total):
    if not total:return "—"
    filled=min(10,max(0,int(10*held/total)))
    pct="100%" if held==total else f"{min(99.9,held/total*100):.1f}%"
    return "▰"*filled+"▱"*(10-filled)+" "+pct

def shorten(value,limit=80):
    return clean(value,limit)[:limit]

def review_code(value):
    raw=str(value)
    if len(raw)<=30:return shorten(raw,30)
    return shorten(raw[:18],18)+"…"+shorten(raw[-10:],10)

class PortfolioSession:
    def __init__(self,cog,i):
        self.cog=cog;self.owner=i.user.id;self.guild=i.guild_id
        self.tab="codes";self.lang="zh";self.state=None
        self.code_page=0;self.page=0;self.filter="all";self.rev=0;self.lock=asyncio.Lock()
    def t(self,zh,en):return en if self.lang=="en" else zh
    def label(self,p):return self.t(*p)
    def scope(self,i):
        check_current(self)
        return permission_scope(i,self.owner,self.guild)
    def check(self,i,rev):
        scope=self.scope(i)
        if rev!=self.rev:raise RosterError(self.t("畫面已更新，請使用最新畫面。","This view is stale. Use the latest view."))
        return scope
    def counts(self,r):
        return self.t(f"無紀錄 {r['new']}｜暫時錯誤 {r['retry']}｜結果不明 {r['unknown']}｜待補州 {r['missing']}｜其他 {r['other']}",
                      f"No record {r['new']} · Temporary {r['retry']} · Unknown {r['unknown']} · State missing {r['missing']} · Other {r['other']}")
    def queue(self,q):
        c=q["counts"]
        if not q["available"]:return self.t("佇列資料不可用","Queue unavailable")
        return self.t(f"等待 {c.get('queued',0)}｜執行 {c.get('running',0)}｜近24小時歷史待確認 {c.get('attention',0)}",
                      f"Queued {c.get('queued',0)} · Running {c.get('running',0)} · Historical attention (24h) {c.get('attention',0)}")
    async def show(self,i):
        allowed=self.scope(i);await defer_private(i)
        data=await asyncio.to_thread(STORE.collect,self.guild,allowed,self.code_page,self.state)
        if self.scope(i)!=allowed:raise RosterError(self.t("管理範圍已變更，請重新開啟。","Permissions changed. Reopen the dashboard."))
        self.code_page=data["code_page"];self.rev+=1
        v=PortfolioView(self,self.rev)
        routed = getattr(self, "navigation", None) is not None
        title=self.t("跨聯盟營運工作台","Alliance operations")
        scope=self.t("全部州別","All states") if self.state is None else f"#{self.state}"
        embed=discord.Embed(title=title,description=f"{self.label(TABS[self.tab])} · {scope}",color=COLOR)
        if not data["scope"]:
            embed.add_field(name=self.t("沒有可管理聯盟","No manageable alliances"),value=self.t("僅顯示你目前有權限的聯盟。","Only alliances you can currently manage are shown."),inline=False)
            self.page=0;pages=1
        else:
            n=len(data["codes"]);valid=data["catalogue"]["validated"];tot=data["totals"];opp=data["opportunities"]
            if self.tab=="codes":
                embed.add_field(name=self.t("已領紀錄／本頁成員碼組合","Held / member-code pairs"),
                    value=f"**{tot['held']}/{opp}** · {bar(tot['held'],opp)}\n"+self.t(f"{data['members']} 人 · {n} 碼 · {len(data['rows'])} 個聯盟（空／無符合州別 {data['empty']}）",
                    f"{data['members']} members · {n} codes · {len(data['rows'])} alliances ({data['empty']} empty in scope)"),inline=False)
                embed.add_field(name=self.t("共用碼庫","Shared catalogue"),value=self.t(f"曾驗證 {valid}｜待驗證 {data['catalogue']['pending']}｜無效 {data['catalogue']['invalid']}",
                    f"Previously validated {valid} · Pending {data['catalogue']['pending']} · Invalid {data['catalogue']['invalid']}"),inline=False)
                for r in data["codes"]:
                    embed.add_field(name=shorten(r["code"],70),value=f"**{r['held']}/{r['total']}** · {bar(r['held'],r['total'])}\n{self.counts(r)}",inline=False)
                if not n:embed.add_field(name=self.t("尚無曾驗證有效碼","No validated codes"),value=self.t("本頁不把待驗證或無效碼算入成員碼組合。","Pending and invalid codes are excluded."),inline=False)
                v.select(self.t("查看單碼全聯盟進度","Open one code across alliances"),[(shorten(r["code"],70),r["code"]) for r in data["codes"]],"code",1)
                self.page=0;pages=1
            elif self.tab=="alliances":
                embed.add_field(name=self.t("聯盟現況","Alliance status"),
                    value=self.t(f"成員 {data['members']}｜自動啟用 {data['auto']}/{len(data['rows'])}｜待補州 {data['missing_states']}\n本頁 {n} 個曾驗證碼；工作佇列為所有碼、整個聯盟。",
                    f"Members {data['members']} · Auto on {data['auto']}/{len(data['rows'])} · Missing state {data['missing_states']}\n{n} validated codes on this page; jobs cover all codes and all states in the alliance."),inline=False)
                rows=sorted(data["rows"],key=lambda r:(not bool(r["unknown"]),r["total"]==0,not (r["held"]<r["opportunities"]),r["auto"],str(r["name"] or "").casefold(),r["aid"]))
                selected,self.page,pages=page_slice(rows,self.page,5)
                for r in selected:
                    name=shorten(r["name"],55)
                    value=self.t(f"{r['total']} 人｜自動 {'開' if r['auto'] else '關'}｜待補州 {r['missing']}",
                                 f"{r['total']} members · Auto {'on' if r['auto'] else 'off'} · Missing state {r['missing']}")
                    if r["opportunities"]:value+=f"\n**{r['held']}/{r['opportunities']}** · {bar(r['held'],r['opportunities'])}\n{self.counts(r)}"
                    elif r["total"]==0:value+="\n"+self.t("目前範圍無成員","No members in scope")
                    else:value+="\n"+self.t("尚無曾驗證碼","No validated codes")
                    if r["queued"] is not None and (r["queued"] or r["running"]):
                        value+="\n"+self.t(f"等待 {r['queued']} · 執行 {r['running']}",f"Queued {r['queued']} · Running {r['running']}")
                    embed.add_field(name=name,value=value,inline=False)
                v.select(self.t("前往聯盟禮品碼中心","Open alliance gift center"),[(shorten(r["name"],60),r["aid"]) for r in selected],"alliance",1)
            else:
                total_issues=order_issues(data["issues"]+technical_actions(data,runtime_state(self.cog)))
                filtered=[r for r in total_issues if self.filter=="all" or ISSUES[r["kind"]][4]==self.filter]
                selected,self.page,pages=page_slice(filtered,self.page,5)
                sc={k:sum(ISSUES[x["kind"]][4]==k for x in total_issues) for k in SEVERITY}
                embed.add_field(name=self.t("依重要性排列","Prioritized by urgency"),value=self.t(
                    f"安全 {sc['critical']}｜核對 {sc['review']}｜一般 {sc['routine']} 組建議\n本頁禮品碼＋現況；不同建議可涉及同一成員，不能相加。",
                    f"Safety {sc['critical']} · Review {sc['review']} · Routine {sc['routine']} action groups\nCurrent code page + local settings. Groups can overlap; do not sum as unique players."),inline=False)
                issue_options=[]
                for number,r in enumerate(selected,1):
                    z,e,zh,en,severity=ISSUES[r["kind"]]
                    unit=self.t("組合","pairs") if r["code"] is not None else (self.t("人","members") if r["aid"] is not None else self.t("筆／項","items"))
                    alliance=shorten(r["name"],25) if r["aid"] is not None else self.t("系統","System")
                    reason=self.t(z,e)
                    detail=f"{reason} · {r['count']} {unit}"
                    # Match the visible card and the dropdown, even if long names
                    # collide when truncated. Put code first to distinguish repeats
                    # in a narrow mobile menu; keep exact target in the opaque token.
                    subject=f"{review_code(r['code'])} · {alliance}" if r["code"] is not None else f"{alliance} · {reason}"
                    label=f"{number}. {subject}"
                    embed.add_field(name=(label+" · "+detail if r["code"] is not None else label+f" · {r['count']} {unit}")[:256],value=self.t(zh,en),inline=False)
                    issue_options.append((label,r,detail if r["code"] is not None else f"{r['count']} {unit}"))
                if not selected:embed.add_field(name=self.t("沒有符合本篩選的建議","No actions in this filter"),value=self.t("這不代表即時 API 正常，也不是全碼庫驗收。","This is not a live API test or full-catalogue verification."),inline=False)
                v.select(self.t("依編號開啟檢查頁","Open review by number"),issue_options,"issue",1)
                v.select(self.t("篩選建議類型","Filter actions"),[(self.label(z),k) for k,z in ISSUE_FILTERS.items()],"filter",2)
            embed.add_field(name=self.t("全部碼｜目前聯盟工作","All codes · scoped alliance jobs"),value=self.queue(data["queue"]),inline=False)
            embed.set_footer(text=self.t(f"禮品碼 {self.code_page+1}/{data['code_pages']} 頁 · 清單 {self.page+1}/{pages} 頁｜僅本機紀錄；曾驗證 ≠ 仍有效",
                                        f"Codes {self.code_page+1}/{data['code_pages']} · List {self.page+1}/{pages} · Local records only; validated ≠ still valid"))
            if data["code_pages"] > 1 or not routed:
                v.button(self.t("碼庫◀","Codes ◀"),"cprev",3,disabled=self.code_page==0)
                v.button(self.t("碼庫▶","Codes ▶"),"cnext",3,disabled=self.code_page+1>=data["code_pages"])
            if pages > 1 or not routed:
                v.button(self.t("清單◀","List ◀"),"prev",3,disabled=self.page==0)
                v.button(self.t("清單▶","List ▶"),"next",3,disabled=self.page+1>=pages)
        for k,label in TABS.items():v.button(self.label(label),k,0,style=discord.ButtonStyle.primary if self.tab==k else discord.ButtonStyle.secondary)
        v.button("EN" if self.lang=="zh" else "中文","language",3 if routed else 0)
        return_button(self,v,0)
        v.button(self.t("州別篩選","State filter") if self.state is None else f"#{self.state}","state",4)
        if self.state is not None or not routed:
            v.button(self.t("清除州別","Clear state"),"clear",4,disabled=self.state is None)
        v.button(self.t("重新整理","Refresh"),"refresh",4)
        v.button(self.t("單碼總覽","Single-code"),"back",4)
        v.button(self.t("系統監控","Monitor"),"monitor",4)
        await respond(i,embed,v,private=True)

class PortfolioView(discord.ui.View):
    def __init__(self,s,rev):
        super().__init__(timeout=600);self.s=s;self.rev=rev;self.values={}
    def button(self,label,action,row,disabled=False,style=discord.ButtonStyle.secondary):
        b=discord.ui.Button(label=label,custom_id=PREFIX+action,row=row,style=style,disabled=disabled)
        async def callback(i):await self.action(i,action)
        b.callback=callback;self.add_item(b)
    def select(self,placeholder,options,action,row):
        if not options:return
        choices=[]
        for n,(label,value,*description) in enumerate(options):
            token=f"{action}:{n}";self.values[token]=value
            choices.append(discord.SelectOption(label=str(label)[:100],value=token,
                default=(action=="filter" and value==self.s.filter),description=str(description[0])[:100] if description else None))
        m=discord.ui.Select(placeholder=placeholder,options=choices,row=row,custom_id=PREFIX+action)
        async def callback(i):await self.action(i,action,m.values[0])
        m.callback=callback;self.add_item(m)
    async def interaction_check(self,i):
        try:self.s.check(i,self.rev);return True
        except (RosterError,sqlite3.Error):await notice(i,self.s.t("權限或畫面已變更，請重新開啟。","Permission or view changed. Reopen."));return False
    async def on_error(self,i,error,item):
        log.warning("Portfolio UI unavailable: %s",type(error).__name__)
        await notice(i,self.s.t("操作未完成，請重新開啟 /operations。","Could not complete. Reopen /operations."))
    async def action(self,i,action,token=None):
        s=self.s
        try:
            async with s.lock:
                allowed=s.check(i,self.rev)
                if action=="state":
                    await i.response.send_modal(StateModal(s,self.rev));return
                if action in {"code","alliance","issue","filter"}:
                    if token not in self.values or not token.startswith(action+":"):raise RosterError(s.t("請使用最新選單。","Use the latest menu."))
                    value=self.values[token]
                await defer_private(i)
                if action=="resume":
                    await resume(s,i);s.rev+=1;return
                if action in TABS:s.tab=action;s.page=0
                elif action=="language":
                    s.lang="en" if s.lang=="zh" else "zh"
                    if getattr(s,"navigation",None):s.navigation.root.lang=s.lang
                elif action=="filter":s.filter=value;s.page=0
                elif action=="clear":s.state=None;s.page=0
                elif action in {"cprev","cnext"}:s.code_page+=-1 if action=="cprev" else 1;s.page=0
                elif action in {"prev","next"}:s.page+=-1 if action=="prev" else 1
                elif action in {"back","code"}:
                    if action=="code":
                        alliances=await asyncio.to_thread(STORE.dashboard.roster.alliances_for,s.guild,allowed)
                        if not alliances or value not in {r["code"] for r in await asyncio.to_thread(STORE.dashboard.codes)}:
                            raise RosterError(s.t("禮品碼已不存在，請重新整理。","Code is no longer available. Refresh."))
                        if s.scope(i)!=allowed:raise RosterError(s.t("權限已變更。","Permission changed."))
                    from .ops_hub import OpsSession
                    ns=OpsSession(s.cog,i,value if action=="code" else None);ns.state=s.state
                    await visit(s,ns,i,("工作台","workbench"));s.rev+=1;return
                elif action=="monitor":
                    from .system_monitor_hub import MonitorSession
                    await visit(s,MonitorSession(s.cog,i),i,("工作台","workbench"));s.rev+=1;return
                elif action=="alliance":
                    STORE.dashboard.roster.members(s.guild,value,allowed)
                    ns=GiftSession(s.cog,i);ns.aid=value
                    await visit(s,ns,i,("工作台","workbench"),status=s.t("已切換為聯盟全部州別；兌換以確認頁範圍為準。","Alliance view includes all states; confirm the redemption scope before submitting.") if s.state is not None else None)
                    s.rev+=1;return
                elif action=="issue":
                    await self.open_issue(i,value,allowed);s.rev+=1;return
                elif action!="refresh":raise RosterError(s.t("未知操作。","Unknown action."))
                await s.show(i)
        except (RosterError,sqlite3.Error,ValueError) as exc:
            await notice(i,str(exc) if isinstance(exc,RosterError) else s.t("資料暫時不可用，請稍後再試。","Data unavailable. Try again later."))
    async def open_issue(self,i,r,allowed):
        s=self.s;kind=r["kind"]
        if r["aid"] is None:
            if kind in {"queue_unavailable","schedule_recovery","schedule_validation"}:
                from .system_monitor_hub import MonitorSession
                await visit(s,MonitorSession(s.cog,i),i,("工作台","workbench"))
            else:
                from .ops_hub import OpsSession
                ns=OpsSession(s.cog,i);ns.job_filter="attention" if kind=="attention" else "all"
                await visit(s,ns,i,("工作台","workbench"),method="jobs")
            return
        STORE.dashboard.roster.members(s.guild,r["aid"],allowed)
        if s.scope(i)!=allowed:raise RosterError(s.t("權限已變更。","Permission changed."))
        if kind=="missing_state":
            from .member_hub import HubSession
            ns=HubSession(i);ns.aid=r["aid"];ns.missing=True
            await visit(s,ns,i,("工作台","workbench"));return
        ns=GiftSession(s.cog,i);ns.aid=r["aid"]
        if r["code"] is None:
            await visit(s,ns,i,("工作台","workbench"));return
        ns.code=r["code"];ns.reset_details("retry" if kind=="retry" else "new" if kind=="new" else "unheld")
        ns.state_filter=s.state
        if len(r["reasons"])==1:ns.reason_filter=r["reasons"][0]
        await visit(s,ns,i,("工作台","workbench"),method="details")

class StateModal(discord.ui.Modal):
    def __init__(self,s,rev):
        super().__init__(title=s.t("篩選州別","Filter state"),custom_id=PREFIX+"state:"+secrets.token_hex(6),timeout=300)
        self.s=s;self.rev=rev
        self.state=discord.ui.TextInput(label=s.t("州別（留空＝全部）","State (empty = all)"),default=str(s.state) if s.state else None,required=False,max_length=20)
        self.add_item(self.state)
    async def on_submit(self,i):
        s=self.s
        try:
            async with s.lock:
                s.check(i,self.rev);raw=self.state.value.strip().removeprefix("#")
                s.state=positive(raw,"州別") if raw else None;s.page=0;await s.show(i)
        except (RosterError,sqlite3.Error,ValueError):await notice(i,s.t("州別無效或畫面已更新。","Invalid state or stale view."))

async def open_portfolio_hub(cog,i):
    try:await PortfolioSession(cog,i).show(i)
    except (RosterError,sqlite3.Error,ValueError) as exc:await notice(i,str(exc) if isinstance(exc,RosterError) else "資料暫時不可用，請稍後再試。")
