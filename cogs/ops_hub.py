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
FILTERS = {
    "all": ("全部聯盟", "All alliances"),
    "incomplete": ("尚未全員確認已領", "Coverage incomplete"),
    "unknown": ("送出中或結果不明", "Sending or unconfirmed"),
    "missing_unheld": ("未確認已領且缺州別", "Missing state, no claim confirmed"),
    "retry": ("暫時失敗", "Temporary failures"),
    "new": ("尚無兌換紀錄", "No claim record"),
    "disabled": ("未開啟自動兌換", "Auto-redeem off"),
    "complete": ("全員已領取", "Fully claimed"),
    "empty": ("尚無成員", "No members"),
}
# The dashboard uses the same member classifications as the private gift details.
# SENDING and OUTCOME_UNKNOWN share a fence. Neither is a retry candidate.
DRILL = {
    "unknown": ("unheld", "OUTCOME_UNKNOWN"),
    "missing_unheld": ("unheld", "NO_STATE"),
    "retry": ("retry", None),
    "new": ("new", None),
}
JOB_FILTERS = {
    "active": ("等待／執行中", "Active"),
    "queued": ("等待中", "Queued"),
    "running": ("執行中", "Running"),
    "attention": ("近 24 小時待確認", "Needs review · 24 h"),
    "all": ("全部（含近 24 小時待確認）", "All incl. reviews · 24 h"),
}
VALIDATION_EN = {"validated":"Previously verified","pending":"Pending","invalid":"Invalid or expired"}
REASONS_EN = {
    "queued":"Scheduled", "started":"Started", "handler_returned":"No result reported",
    "validated":"Verified", "pending":"Pending verification", "invalid":"Invalid",
    "known_valid":"Previously verified", "existing_pending":"Already pending",
    "existing_invalid":"Previously invalid", "complete":"Batch completed",
    "incomplete":"Batch incomplete", "no_eligible":"No eligible members",
    "auto_disabled":"Auto-redeem off", "scope_changed":"Access or roster changed",
    "database_unavailable":"Database unavailable", "handler_error":"Processing error",
    "cancelled":"Cancelled", "review_required":"Members need review", "unknown":"Unclassified",
}


def matching_alliances(rows, mode):
    if mode in DRILL:
        return [row for row in rows if row[mode]]
    if mode == "empty":
        return [row for row in rows if not row["total"]]
    return filter_alliances(rows, mode)


def timing(value):
    if value is None:
        return "—"
    try:
        return datetime.fromtimestamp(value,timezone.utc).astimezone(TZ).strftime("%m/%d %H:%M")
    except (ValueError,OverflowError,OSError):
        return "—"


def queue_line(q, t):
    if not q["available"]:
        return t("無法讀取任務佇列", "Job queue unavailable")
    a, b, c = (q["counts"].get(k,0) for k in ("queued","running","attention"))
    return t(f"等待 {a} · 執行 {b} · 近 24 小時待確認 {c}",
             f"Queued {a} · Running {b} · Review (24 h) {c}")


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
        self.lang="zh"
        self.first_overview=True
        self.lock=asyncio.Lock()

    def t(self, zh, en):
        return en if self.lang == "en" else zh

    def validation(self, status):
        return self.t(VALIDATION.get(status,"未知"),VALIDATION_EN.get(status,"Unknown"))

    def scope(self,interaction):
        check_current(self)
        return permission_scope(interaction,self.owner,self.guild)

    async def _read(self,interaction,func,*args):
        allowed=self.scope(interaction)
        await defer_private(interaction)
        # Even when permission_scope returns None, an alliance can move to
        # another server during this read. Pin the IDs and recheck ownership.
        def roster_ids():
            return {r["alliance_id"] for r in STORE.dashboard.roster.alliances_for(self.guild,allowed)}
        scope = await asyncio.to_thread(roster_ids)
        result=await asyncio.to_thread(func,self.guild,scope,*args)
        if self.scope(interaction)!=allowed or roster_ids()!=scope:
            raise RosterError(self.t("管理範圍已變更，請重新開啟 /gifts。",
                                     "Your access or alliances changed. Reopen /gifts."))
        return result

    async def show(self,interaction):
        data=await self._read(interaction,STORE.collect,self.code,self.state)
        check_destination(self, self.code, {data["code"]})
        self.code=data["code"]
        t = self.t
        rows = data["rows"]
        if self.code is None and self.filter in {*DRILL, "complete", "incomplete"}:
            self.filter = "all"
        shown = matching_alliances(rows, self.filter)
        shown.sort(key=lambda r:(r["total"]==0, r["complete"], -r["unknown"], r["auto"],
                                 (r["name"] or "").casefold(), r["aid"]))
        page, self.page, pages = page_slice(shown, self.page, 5)
        view = OpsView(self)
        state = t("所有州別", "All states") if self.state is None else f"#{self.state}"
        scope = t(f"聯盟 {len(rows)} 個 · 成員 {data['total']} 人 · 自動兌換 {data['auto']} 盟",
                  f"{len(rows)} alliances · {data['total']} members · {data['auto']} on auto")
        embed = discord.Embed(title=t("聯盟營運總覽","Alliance overview"),color=COLOR,
                              description=f"{state} · {scope}")
        if self.code is not None:
            held, total = data["held"], data["total"]
            pct = ("100%" if held==total else f"{min(99.9,held/total*100):.1f}%") if total else "—"
            populated = sum(bool(r["total"]) for r in rows)
            coverage = t(f"已領 {held}/{total} · {pct}　全員已領 {data['complete']}/{populated} 盟",
                         f"Claimed {held}/{total} · {pct} · Complete {data['complete']}/{populated} alliances")
            if not total:
                coverage = t("範圍內沒有成員。","No members in this scope.")
            # Keep the categories disjoint. Fenced claims are a subset of 'other'.
            counts = [(data["unknown"], t("送出中或結果不明","Sending or unconfirmed")),
                      (data["missing_unheld"], t("待補州別","Missing state")),
                      (data["retry"], t("暫時失敗","Temporary failures")),
                      (data["new"], t("無紀錄","No record")),
                      (data["other"] - data["unknown"], t("其他待確認","Other reviews"))]
            if total > held:
                coverage += "\n" + t(f"尚未確認已領 {total-held} 人","Unconfirmed claims "+str(total-held))
                coverage += "\n" + " · ".join(f"{label} {n}" for n,label in counts if n)
            if data["unknown"]:
                coverage += t("\n送出中或結果不明的成員請勿重送。","\nDo not resend pending or uncertain claims.")
            if data["validation"]!="validated":
                coverage += t("\n僅供查閱，無法據此判斷可否兌換。","\nFor reference only. Redemption is not confirmed.")
            embed.add_field(name=f"{clean(self.code,50)} · {self.validation(data['validation'])}",
                            value=coverage,inline=False)
        else:
            embed.add_field(name=t("共用碼庫","Catalogue"),
                            value=t("尚無禮品碼，可選擇聯盟新增。","No codes. Choose an alliance to add one."), inline=False)
        work = queue_line(data["queue"], t)
        if self.state is not None:
            work += t("\n僅統計上述聯盟，任務涵蓋所有州別。","\nJobs include all states in the alliances above.")
        if data["queue"]["unreadable"]:
            work += t("\n部分任務無法辨識，請到任務中心查看所有碼。","\nUnreadable jobs. See All codes in Jobs.")
        embed.add_field(name=t("此碼任務","Jobs for this code") if self.code else t("所有任務","Jobs"),
                        value=work,inline=False)
        def detail(row):
            if not row["total"]:
                return t("尚無成員","No members")
            if row["held"] is None:
                return t(f"{row['total']} 人",f"{row['total']} members")
            if self.filter in DRILL:
                return f"{t(*FILTERS[self.filter])} {row[self.filter]}"
            if row["unknown"]:
                return t(f"送出中或結果不明 {row['unknown']}", f"Sending or unconfirmed {row['unknown']}")
            if row["complete"]:
                return t("全員已領","Complete")
            gap = row["total"]-row["held"]
            return t(f"未確認 {gap}",f"Unconfirmed {gap}")
        lines = []
        for row in page:
            parts = [f"**{clean(row['name'],35)}**"]
            if row["held"] is not None and row["total"]:
                parts.append(f"{row['held']}/{row['total']}")
            parts.append(detail(row))
            parts.append(t("自動開","Auto on") if row["auto"] else t("自動關","Auto off"))
            if row["missing"] and self.state is None and self.filter != 'missing_unheld':
                parts.append(t(f"缺州 {row['missing']}",f"No state {row['missing']}"))
            if row["queued"] or row["running"]:
                parts.append(t(f"等待 {row['queued']}／執行 {row['running']}",
                               f"Queued {row['queued']} · Running {row['running']}"))
            lines.append(" · ".join(parts))
        if not lines:
            if self.state is not None and not rows:
                lines.append(t("此州別沒有成員，請切換州別或重設篩選。",
                               "No members in this state. Change state or reset filters."))
            else:
                lines.append(t("沒有符合的聯盟，請切換篩選。","No matches. Choose a different filter."))
        embed.add_field(name=t(f"聯盟清單 · {t(*FILTERS[self.filter])} {len(shown)} 盟",
                               f"List · {t(*FILTERS[self.filter])} ({len(shown)})"),
                        value="\n".join(lines),inline=False)
        if self.first_overview:
            self.code_page = next((i//20 for i,r in enumerate(data["codes"]) if r["code"]==self.code),0)
        codes, self.code_page, code_pages = page_slice(data["codes"], self.code_page, 20)
        options=[discord.SelectOption(label=clean(row["code"],100),value=row["code"],
                    description=self.validation(row["validation"]),default=row["code"]==self.code)
                 for row in codes if isinstance(row["code"],str) and 0<len(row["code"])<=100]
        if options:
            view.select(t(f"切換禮品碼（{self.code_page+1}/{code_pages} 頁）",
                          f"Switch code ({self.code_page+1}/{code_pages})"),options,"code",0)
        if page:
            prompt = (t("選聯盟查看符合條件的成員","Choose alliance to inspect members")
                      if self.filter in DRILL else t("選擇聯盟管理","Manage an alliance"))
            view.select(prompt, [discord.SelectOption(label=clean(r["name"],100),value=str(r["aid"]),
                                description=detail(r)) for r in page], "alliance",1)
        filters = []
        for key,label in FILTERS.items():
            if self.code is None and key in {*DRILL, "complete", "incomplete"}:
                continue
            n = len(matching_alliances(rows,key))
            filters.append(discord.SelectOption(label=f"{t(*label)} · {n}",value=key,default=self.filter==key))
        if self.state is not None:
            filters.insert(0,discord.SelectOption(label=t("重設州別與聯盟篩選","Reset state and alliance filters"),value="reset"))
        view.select(t("篩選聯盟","Filter alliances"),filters,"filter",2)
        if pages > 1:
            view.button(t("聯盟◀","List ◀"),"prev",3,disabled=self.page==0)
            view.button(t("聯盟▶","List ▶"),"next",3,disabled=self.page+1>=pages)
        if code_pages > 1:
            view.button(t("碼庫◀","Codes ◀"),"cprev",3,disabled=self.code_page==0)
            view.button(t("碼庫▶","Codes ▶"),"cnext",3,disabled=self.code_page+1>=code_pages)
        view.button(t("更新","Refresh"),"refresh",3)
        view.button(t("任務中心","Jobs"),"jobs",4,style=discord.ButtonStyle.primary)
        view.button(t("篩選州別","State") if self.state is None else f"#{self.state}","state",4)
        view.button(t("多碼工作台","Codes"),"portfolio",4)
        view.button(t("系統監控","Monitor"),"monitor",3 if pages==1 or code_pages==1 else 4)
        if not return_button(self,view,4):
            view.button(t("返回設定","Settings"),"back",4)
        embed.set_footer(text=t(
            f"聯盟 {self.page+1}/{pages} 頁 · 碼庫 {self.code_page+1}/{code_pages} 頁｜本機紀錄，空聯盟不計入全員已領",
            f"List {self.page+1}/{pages} · Codes {self.code_page+1}/{code_pages} · Local records. Empty alliances excluded from completion."))
        await respond(interaction,embed,view)
        self.first_overview = False

    async def jobs(self,interaction):
        t = self.t
        selected = None if self.job_all_codes else self.code
        data = await self._read(interaction,STORE.queue_snapshot,selected)
        view = OpsView(self)
        scope = t("所有禮品碼","All codes") if selected is None else clean(selected)
        description = scope + t(" · 所有可管理聯盟（不限州別）"," · All managed alliances and states")
        embed = discord.Embed(title=t("聯盟任務中心","Alliance jobs"),
                              description=description+"\n"+queue_line(data,t),color=COLOR)
        jobs = data["jobs"]
        if self.job_filter=="active":
            jobs=[r for r in jobs if r["state"] in {"queued","running"}]
        elif self.job_filter!="all":
            jobs=[r for r in jobs if r["state"]==self.job_filter]
        page,self.job_page,pages=page_slice(jobs,self.job_page,6)
        states={"queued":t("等待","Queued"),"running":t("執行中","Running"),"attention":t("保留待確認","Needs review")}
        for job in page:
            stamp = (t("可執行時間 ","Due ")+timing(job["due"]) if job["state"]=="queued"
                     else t("最後更新 ","Updated ")+timing(job["updated"]))
            code = clean(job["code"],40) if job["code"] else t("代碼資料異常","Unreadable code")
            reason = t(REASONS.get(job["reason"],"尚無原因／需確認"),REASONS_EN.get(job["reason"],"No reason recorded"))
            retry = t(f"重試次數 {job['retries']}",f"Retries {job['retries']}")
            embed.add_field(name=f"#{job['id']} · {clean(job['name'],40)} · {states[job['state']]}",
                            value=f"{code} · {stamp}\n{retry} · {reason}",inline=False)
        if not page:
            empty = t("目前沒有符合篩選的工作。","No matching jobs.")
            if not data["available"]:
                empty = t("工作資料無法讀取。","Job data unavailable.")
            elif self.job_filter=="active" and data["counts"].get("attention",0):
                empty += t("請切到「近 24 小時待確認」。"," Choose Needs review for historical jobs.")
            embed.add_field(name=t("任務","Jobs"),value=empty,inline=False)
        if data["unreadable"]:
            embed.add_field(name=t("資料異常","Data warning"),
                            value=t(f"所有碼中有 {data['unreadable']} 筆無法辨識，請切換至所有碼查看。",
                                    f"{data['unreadable']} unreadable jobs across all codes. Review under All codes."),inline=False)
        counts = dict(data["counts"])
        counts.update(active=counts.get("queued",0)+counts.get("running",0),all=len(data["jobs"]))
        view.select(t("篩選任務","Filter jobs"),[
            discord.SelectOption(label=t(*label)+(f" · {counts.get(key,0)}" if data["available"] else ""),
                                 value=key,default=self.job_filter==key) for key,label in JOB_FILTERS.items()],"job_filter",0)
        if self.code is not None:
            view.button(t("所有碼","All codes") if selected else t("僅所選碼","Selected code"),"job_code",1)
        if pages > 1:
            view.button(t("上一頁","Previous"),"job_prev",1,disabled=self.job_page==0)
            view.button(t("下一頁","Next"),"job_next",1,disabled=self.job_page+1>=pages)
        view.button(t("更新","Refresh"),"job_refresh",1)
        view.button(t("單碼總覽","Overview"),"overview",2,style=discord.ButtonStyle.primary)
        return_button(self,view,2)
        embed.set_footer(text=t(f"第 {self.job_page+1}/{pages} 頁 · 台灣時間｜歷史待確認不等於目前兌換失敗",
                                f"Page {self.job_page+1}/{pages} · Taipei time · Historical reviews do not imply current failure."))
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
            if len(item.values)!=1 or item.values[0] not in {option.value for option in options}:
                await notice(interaction,self.session.t("選項已失效，請更新。","Choice no longer available. Refresh."))
                return
            await self.action(interaction,action,item.values[0])
        item.callback=callback
        self.add_item(item)

    async def interaction_check(self,interaction):
        try:
            check_version(self.session, self)
            self.session.scope(interaction)
            return True
        except (RosterError,sqlite3.Error):
            await notice(interaction,self.session.t("畫面或權限已更新，請使用最新面板。","This panel or your access changed. Use the latest panel."))
            return False

    async def on_error(self,interaction,error,item):
        log.error("Operations hub component error: %s",type(error).__name__)
        await notice(interaction,self.session.t("操作未能完成，請重新開啟 /gifts。","Could not complete. Reopen /gifts."))

    async def action(self,interaction,action,value=None):
        s=self.session
        try:
            check_version(self.session, self)
            allowed=s.scope(interaction)
            # Do not allow old controls to change session state during a refresh.
            if s.lock.locked():
                await notice(interaction,s.t("總覽更新中，請稍候。","Updating. Please wait."))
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
                    if s.filter in DRILL and s.code is not None:
                        mode, reason = DRILL[s.filter]
                        session.reset_details(mode)
                        session.reason_filter, session.state_filter = reason, s.state
                        await visit(s,session,interaction,("單碼總覽","overview"),method="details")
                        return
                    await visit(s,session,interaction,("單碼總覽","overview"),status=s.t("已切換至此聯盟的全部州別。請核對兌換範圍。","Now viewing all states in this alliance. Check the redemption scope.") if s.state is not None else None)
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
                    if value == "reset" and s.state is not None:
                        s.state,s.filter,s.page = None,"all",0
                        await s.show(interaction)
                        return
                    if value not in FILTERS:
                        raise RosterError("未知篩選。")
                    s.filter,s.page=value,0
                elif action=="prev": s.page-=1
                elif action=="next": s.page+=1
                elif action=="cprev": s.code_page-=1
                elif action=="cnext": s.code_page+=1
                elif action=="jobs":
                    # Opening a code's jobs must not silently mix in other gift codes.
                    s.job_all_codes = s.code is None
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
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else s.t("資料庫忙碌，請重新整理。","Data unavailable. Refresh to retry."))


class OpsStateModal(discord.ui.Modal):
    def __init__(self,session):
        super().__init__(title=session.t("營運總覽｜州別篩選","Filter by state"),custom_id=PREFIX+"state:"+secrets.token_hex(6),timeout=300)
        self.session=session
        self.panel_version = panel_version(session)
        self.state=discord.ui.TextInput(label=session.t("州別（留空＝全部）","State (blank for all)"),placeholder=session.t("例如 4534","e.g. 4534"),default=str(session.state) if session.state is not None else None,required=False,max_length=20)
        self.add_item(self.state)

    async def on_submit(self,interaction):
        s=self.session
        try:
            check_version(self.session, self)
            s.scope(interaction)
            if s.lock.locked():
                raise RosterError("總覽更新中，請稍後再試。")
            raw=self.state.value.strip()
            try:
                state=positive(raw.removeprefix("#"),"州別") if raw else None
            except RosterError:
                raise RosterError(s.t("請輸入有效州別，例如 4534。留空顯示全部州別。",
                                      "Enter a state such as 4534, or leave blank for all."))
            async with s.lock:
                s.state,s.page=state,0
                await s.show(interaction)
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else s.t("資料庫忙碌，請重新整理。","Data unavailable. Refresh to retry."))


async def open_ops_hub(cog,interaction,code=None):
    try:
        await OpsSession(cog,interaction,code).show(interaction)
    except (RosterError,sqlite3.Error) as exc:
        await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫暫時無法讀取，請稍後重試。")
