"""Private, mobile-first self-service player centre and scoped identity review."""
import asyncio
import logging
import secrets
import sqlite3
from datetime import datetime, timezone

import discord
from utils.panel_navigation import check_current, return_button, resume
from utils.discord_panel import TZ, defer_private, render_private

from .member_hub import notice, clean, permission_scope, COLOR
from utils.member_management_v2 import RosterError, page_slice
from utils.player_portal import PlayerStore, MAX_CODES
from utils.gift_dashboard import LABELS
from utils.gift_redemption_v2 import SUCCESS_STATUSES

log=logging.getLogger(__name__)
STORE=PlayerStore()
PREFIX="annaway_player:"
STATUS={"pending":"待審核","approved":"已核准","rejected":"未核准","cancelled":"已撤回","expired":"已逾期"}
VALIDATION={"validated":"曾驗證有效","invalid":"無效／過期","pending":"待驗證"}

def stamp(epoch):
    if epoch is None:return "尚無紀錄"
    try:return datetime.fromtimestamp(epoch,timezone.utc).astimezone(TZ).strftime("%m/%d %H:%M")
    except (ValueError,OverflowError,OSError,TypeError):return "時間未知"

async def render(i,embed,view):
    await render_private(i,embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())

def label(value,limit=80):
    return str(value or "未命名").replace("\n"," ")[:limit]

def options(rows,key,selected,title,desc=None):
    return [discord.SelectOption(label=label(title(r),100),value=str(r[key]),
        description=label(desc(r),100) if desc else None,default=r[key]==selected) for r in rows]

class Session:
    def __init__(self,i,admin=False):
        self.guild=i.guild_id;self.owner=i.user.id;self.admin=admin
        self.lang="zh"
        self.tab="review" if admin else "home";self.page=0;self.selected=None
        self.fid=None;self.aid=None;self.revision=0;self.lock=asyncio.Lock();self.history_filter="all"

    def t(self, zh, en):
        return en if self.lang == "en" else zh

    def scope(self,i):
        check_current(self)
        if self.guild is None or i.guild_id!=self.guild or i.user.id!=self.owner:
            raise RosterError("請在原伺服器開啟自己的玩家中心。")
        if self.admin:return permission_scope(i,self.owner,self.guild)
        return None

    def check(self,i,revision):
        self.scope(i)
        if revision!=self.revision:raise RosterError("畫面已更新，請使用最新畫面。")

    def change(self,tab):
        self.tab=tab;self.page=0;self.selected=None

    async def show(self,i,message=None,*,confirm_reject=False):
        t = self.t
        allowed=self.scope(i)
        await defer_private(i)
        self.revision+=1
        view=PortalView(self,self.revision)
        embed=discord.Embed(title=t("玩家審核中心","Identity reviews") if self.admin else "我的玩家中心",color=COLOR,
                            description=message or None)
        if self.admin:
            await asyncio.to_thread(STORE.assert_ready)
            for tab, zh, en in (("review","待審核","Pending"), ("links","已綁定","Linked"),
                                ("audit","審核紀錄","History")):
                view.button(t(zh,en), "tab_"+tab, 0, style=discord.ButtonStyle.primary if self.tab==tab else None)
            fetch = {"review":STORE.review_rows, "links":STORE.admin_links, "audit":STORE.review_history}
            rows=await asyncio.to_thread(fetch[self.tab], self.guild, allowed)
            page,self.page,pages=page_slice(rows,self.page,5)
            key = "fid" if self.tab=="links" else "id"
            selected=next((r for r in page if r[key]==self.selected), None)
            if selected is None:
                self.selected=None
            if self.tab=="review":
                if selected:
                    embed.add_field(name=t("核實身分","Verify identity"),
                        value=f"**{clean(selected['nickname'],40)}** · {clean(selected['alliance'],30)} · #{selected['kid']}\n"
                              f"FID `{selected['fid']}`\n"+t("Discord 帳號 ID","Discord user ID")+f" `{selected['discord_id']}`",
                        inline=False)
                    if confirm_reject:
                        view.reject_key=selected["id"]
                        embed.add_field(name=t("確定拒絕這筆申請？","Reject this request?"),
                            value=t("拒絕後，玩家需重新申請。現有名單與綁定不會變動。",
                                    "The player will have to apply again. Existing links and rosters stay unchanged."),
                            inline=False)
                        view.button(t("取消拒絕","Keep pending"),"keep",2)
                        view.button(t("確認拒絕","Confirm rejection"),"confirm_reject",2,style=discord.ButtonStyle.danger)
                    else:
                        embed.add_field(name=t("核准前請先確認","Before approving"),
                            value=t("請在遊戲內核對本人、聯盟與州別。核准後可查看個人紀錄，新 FID 會加入名單並套用自動兌換設定。",
                                    "Verify the player, alliance and state in game. Approval grants access to personal records. New FIDs join the roster under its redemption settings."),
                            inline=False)
                        view.button(t("核准申請","Approve"),"approve",2,style=discord.ButtonStyle.success)
                        view.button(t("拒絕申請","Reject"),"reject",2)
                else:
                    if confirm_reject:
                        embed.description=t("原申請已變更，未執行拒絕。請重新選擇。",
                                            "Request changed. Nothing was rejected. Select again.")
                    embed.add_field(name=t(f"待審核 · {len(rows)} 筆",f"Pending · {len(rows)}"),
                        value="\n".join(f"**{clean(r['nickname'],40)}** · {clean(r['alliance'],30)}\nFID `{r['fid']}` · #{r['kid']}"
                                        for r in page) or t("目前沒有申請。","No pending requests."),inline=False)
                if page and not confirm_reject:
                    view.select(t("選擇要審核的申請","Choose a request"),
                        options(page,"id",self.selected,lambda r:r["nickname"],lambda r:f"{r['alliance']} · FID {r['fid']}"),"select",1)
            elif self.tab=="audit":
                def state(row):
                    if self.lang == "en":
                        return {"pending":"Pending","approved":"Approved","rejected":"Rejected",
                                "cancelled":"Withdrawn","expired":"Expired"}.get(row["status"],"Unconfirmed")
                    return STATUS.get(row["status"],"待確認")
                embed.add_field(name=t("最近審核紀錄（最多 50 筆）","Recent reviews (up to 50)"),value="\n".join(
                    f"**{clean(r['nickname'],40)}** · {state(r)}\nFID `{r['fid']}` · {clean(r['alliance'],30)}" for r in page)
                    or t("尚無已處理申請。","No resolved requests."),inline=False)
                if page:view.select(t("選擇審核紀錄","Choose a review"),options(page,"id",self.selected,lambda r:r["nickname"],state),"select",1)
                if selected:
                    reviewer=f"`{selected['reviewer']}`" if selected["reviewer"] else t("無（本人撤回或逾期）","None (withdrawn or expired)")
                    embed.add_field(name=t("審核詳情","Review details"),value=f"FID `{selected['fid']}` · #{selected['kid']}\n"+
                        t(f"申請者 `{selected['discord_id']}`｜審核者 {reviewer}\n申請 {stamp(selected['created'])}｜處理 {stamp(selected['resolved'])}（台灣時間）",
                          f"Applicant `{selected['discord_id']}` · Reviewer {reviewer}\nSubmitted {stamp(selected['created'])} · Resolved {stamp(selected['resolved'])} (Taipei)"),inline=False)
            else:
                embed.add_field(name=t(f"有效綁定 · {len(rows)} 個角色", f"Active links · {len(rows)}"),value="\n".join(
                    f"**{clean(r['nickname'],40)}** · {clean(r['alliance'],30)}\nFID `{r['fid']}` · #{r['kid']}" for r in page)
                    or t("尚無有效綁定。","No active links."),inline=False)
                if page:view.select(t("選擇角色","Choose a character"),options(page,"fid",self.selected,lambda r:r["nickname"],lambda r:f"{r['alliance']} · FID {r['fid']}"),"select",1)
                if selected:
                    embed.add_field(name=t("目前選取","Selected"),value=t("Discord 帳號 ID","Discord user ID")+f" `{selected['discord_id']}`\nFID `{selected['fid']}`",inline=False)
                    view.button(t("解除綁定","Unlink"),"admin_unlink",2,style=discord.ButtonStyle.danger)
            if view.reject_key is None:
                view.pages(self.page,pages,3)
            if not return_button(self,view,4):view.button(t("成員中心","Members"),"members",4)
            footer=t("只顯示有管理權限的聯盟","Managed alliances only")
            if pages>1:
                footer=f"{self.page+1}/{pages} · "+footer
            embed.set_footer(text=footer)
        elif self.tab=="join":
            rows=await asyncio.to_thread(STORE.roster.alliances_for,self.guild)
            page,self.page,pages=page_slice(rows,self.page,25)
            chosen=next((r for r in page if r["alliance_id"]==self.selected),None)
            if chosen is None:self.selected=None
            embed.add_field(name="選擇角色目前所在聯盟",value="選擇聯盟後填寫 FID、州別與遊戲暱稱。現有角色若需移盟，請先完成管理員移轉審核。",inline=False)
            if page:view.select("選擇聯盟",options(page,"alliance_id",self.selected,lambda r:r["name"]),"select",1)
            else:embed.add_field(name="目前無可登記聯盟",value="請聯絡本伺服器管理員。",inline=False)
            view.button("填寫登記資料","register",2,disabled=chosen is None,style=discord.ButtonStyle.success)
            view.pages(self.page,pages,3)
            view.button("返回我的角色","tab_home",4)
        elif self.tab=="requests":
            rows=await asyncio.to_thread(STORE.requests,self.guild,self.owner)
            page,self.page,pages=page_slice(rows,self.page,5)
            pending=[r for r in page if r["status"]=="pending"]
            if self.selected not in {r["id"] for r in pending}:self.selected=None
            embed.add_field(name="最近申請",value="\n".join(
                f"**{clean(r['nickname'],35)}** · {STATUS.get(r['status'],'待確認')}\nFID `{r['fid']}` · {clean(r['alliance'] or '聯盟已變更',25)} · #{r['kid']}" for r in page)[:1024] or "尚無申請。",inline=False)
            if pending:view.select("選擇要撤回的待審申請",options(pending,"id",self.selected,lambda r:r["nickname"],lambda r:f"FID {r['fid']} · #{r['kid']}"),"select",1)
            view.button("撤回申請","cancel",2,disabled=self.selected is None,style=discord.ButtonStyle.danger)
            view.pages(self.page,pages,3)
            view.button("我的角色","tab_home",4)
            view.button("登記角色","tab_join",4,style=discord.ButtonStyle.success)
        elif self.tab=="history":
            mine,rows=await asyncio.to_thread(STORE.history,self.guild,self.owner,self.fid)
            valid=[r for r in rows if r["validation"]=="validated"]
            held=sum(r["status"] in SUCCESS_STATUSES for r in valid)
            all_held=sum(r["status"] in SUCCESS_STATUSES for r in rows)
            for kind,title in (("all","全部"),("open","未確認"),("held","已領取")):
                view.button(title,"hist_"+kind,0,style=discord.ButtonStyle.primary if self.history_filter==kind else None)
            shown=rows if self.history_filter=="all" else [r for r in rows if
                (r["status"] in SUCCESS_STATUSES if self.history_filter=="held" else r["status"] not in SUCCESS_STATUSES and r["validation"]!="invalid")]
            page,self.page,pages=page_slice(shown,self.page,6)
            embed.title="我的禮品碼紀錄"
            embed.description=f"**{clean(mine['nickname'])}** · {clean(mine['alliance'])} · #{mine['kid']}\nFID `{mine['fid']}`\n曾驗證有效碼已領 {held}/{len(valid)}｜歷史已領 {all_held} 組（近 {MAX_CODES} 組紀錄）"+("\n"+message if message else "")
            for r in page:
                status=LABELS.get(r["status"],"狀態待確認")
                icon="✅" if r["status"] in SUCCESS_STATUSES else ("⚠️" if r["status"]=="OUTCOME_UNKNOWN" else "○")
                embed.add_field(name=f"{icon} {clean(r['code'],40)}",value=f"{status} · {VALIDATION.get(r['validation'],'狀態未知')}",inline=False)
            if not page:embed.add_field(name="沒有符合紀錄",value="可切換上方篩選查看其他紀錄。",inline=False)
            view.pages(self.page,pages,3)
            view.button("返回我的角色","tab_home",4)
            embed.set_footer(text=f"第 {self.page+1}/{pages} 頁 · 本機紀錄，非遊戲即時查詢；未送出兌換請求")
        else:
            rows=await asyncio.to_thread(STORE.links,self.guild,self.owner)
            page,self.page,pages=page_slice(rows,self.page,5)
            if self.selected not in {r["fid"] for r in page}:self.selected=None
            if len(rows)==1:self.selected=rows[0]["fid"]
            embed.add_field(name=f"我的角色 · {len(rows)} 個",value="\n".join(
                f"**{clean(r['nickname'],32)}** · {clean(r['alliance'],24)} · #{r['kid']}\nFID `{r['fid']}`" for r in page)[:1024] or "尚未綁定角色。登記後由管理員核實本人身分。",inline=False)
            view.button("登記角色","tab_join",0,style=discord.ButtonStyle.success)
            view.button("申請紀錄","tab_requests",0)
            if page:view.select("選擇我的角色",options(page,"fid",self.selected,lambda r:r["nickname"],lambda r:f"{r['alliance']} · #{r['kid']}"),"select",1)
            view.button("禮品碼紀錄","history",2,disabled=self.selected is None,style=discord.ButtonStyle.primary)
            view.button("解除綁定","unlink",2,disabled=self.selected is None)
            view.pages(self.page,pages,3)
            embed.set_footer(text=f"第 {self.page+1}/{pages} 頁 · 解除綁定不刪除名單與兌換紀錄。移盟或州別變動後需重新登記。")
        if self.scope(i)!=allowed:raise RosterError("管理權限已變更，請重新開啟。")
        await render(i,embed,view)

class PortalView(discord.ui.View):
    def __init__(self,session,revision):
        super().__init__(timeout=600);self.s=session;self.revision=revision
        self.reject_key=None
    def button(self,text,action,row,disabled=False,style=None):
        b=discord.ui.Button(label=text,custom_id=PREFIX+action,row=row,disabled=disabled,style=style or discord.ButtonStyle.secondary)
        async def callback(i):await self.action(i,action)
        b.callback=callback;self.add_item(b)
    def select(self,placeholder,opts,action,row):
        m=discord.ui.Select(placeholder=placeholder,options=opts,custom_id=PREFIX+action,row=row)
        async def callback(i):await self.action(i,action,m.values[0])
        m.callback=callback;self.add_item(m)
    def pages(self,page,pages,row):
        if pages > 1:
            self.button(self.s.t("上一頁","Previous"),"prev",row,disabled=page==0)
            self.button(self.s.t("下一頁","Next"),"next",row,disabled=page+1>=pages)
        self.button(self.s.t("重新整理","Refresh"),"refresh",row)
    async def interaction_check(self,i):
        try:self.s.check(i,self.revision);return True
        except (RosterError,sqlite3.Error) as exc:
            await notice(i,str(exc) if isinstance(exc,RosterError) else "暫時無法確認權限。");return False
    async def action(self,i,action,value=None):
        s=self.s
        try:
            async with s.lock:
                s.check(i,self.revision);allowed=s.scope(i)
                # Modal captures exact target; stale modal submission checks revision.
                if action in {"register","approve","unlink","admin_unlink"}:
                    if s.selected is None:raise RosterError("請先選擇項目。")
                    if action=="register" and (s.admin or s.tab!="join"):raise RosterError("請重新選擇聯盟。")
                    if action=="approve" and (not s.admin or s.tab!="review"):raise RosterError("請重新選擇申請。")
                    if action=="admin_unlink" and (not s.admin or s.tab!="links"):raise RosterError("請重新選擇綁定。")
                    if action=="unlink" and (s.admin or s.tab!="home"):raise RosterError("請重新選擇角色。")
                    await i.response.send_modal(PortalModal(s,self.revision,action,s.selected));return
                await defer_private(i)
                if s.scope(i) != allowed:
                    raise RosterError("管理權限已變更，請重新開啟玩家中心。")
                message=None
                if action=="resume" and s.admin:
                    await resume(s,i);s.revision+=1;return
                if action=="members" and s.admin:
                    from .member_hub import open_member_hub
                    await open_member_hub(i);s.revision+=1;return
                elif action.startswith("tab_"):
                    tab=action[4:]
                    if tab not in ({"review","links","audit"} if s.admin else {"home","join","requests"}):raise RosterError("無法開啟此頁。")
                    s.change(tab)
                elif action=="select":s.selected=int(value)
                elif action=="history" and not s.admin and s.tab=="home":
                    s.fid=s.selected;s.history_filter="all";s.change("history")
                elif action in {"hist_all","hist_open","hist_held"} and s.tab=="history" and not s.admin:
                    s.history_filter=action[5:];s.page=0
                elif action in {"prev","next"}:
                    s.page+=-1 if action=="prev" else 1;s.selected=None
                elif action=="cancel" and not s.admin and s.tab=="requests":
                    await asyncio.to_thread(STORE.cancel,s.guild,s.owner,s.selected);s.selected=None;message="申請已撤回。"
                elif action=="reject" and s.admin and s.tab=="review" and s.selected is not None:
                    await s.show(i,confirm_reject=True)
                    return
                elif action in {"confirm_reject","keep"} and s.admin and s.tab=="review":
                    if self.reject_key is None or self.reject_key!=s.selected:
                        raise RosterError(s.t("請先核對這筆申請。","Review this request first."))
                    if action=="confirm_reject":
                        await asyncio.to_thread(STORE.review,s.guild,self.reject_key,s.owner,allowed,approve=False)
                        s.selected=None
                        message=s.t("已拒絕申請，既有名單不變。","Request rejected. Roster unchanged.")
                    else:
                        message=s.t("已取消拒絕，未變更任何申請。","Cancelled. No requests changed.")
                elif action!="refresh":raise RosterError("請重新開啟玩家中心。")
                await s.show(i,message)
        except (RosterError,sqlite3.Error,ValueError) as exc:
            await notice(i,str(exc) if isinstance(exc,RosterError) else "資料暫時無法讀取，請重新整理。")
    async def on_error(self,i,error,item):
        log.warning("Player centre interaction failed (%s)",type(error).__name__)
        await notice(i,"操作未完成，請重新開啟 /player 或 /player_review。")

class PortalModal(discord.ui.Modal):
    def __init__(self,s,revision,action,key):
        title={"register":"申請綁定角色","approve":s.t("確認本人身分","Verify identity"),"unlink":"解除我的角色綁定","admin_unlink":s.t("解除玩家綁定","Unlink character")}[action]
        super().__init__(title=title,custom_id=PREFIX+"modal:"+secrets.token_hex(8),timeout=300)
        self.s=s;self.revision=revision;self.action=action;self.key=key
        if action=="register":
            self.fid=discord.ui.TextInput(label="遊戲 FID",max_length=19)
            self.name=discord.ui.TextInput(label="遊戲暱稱",max_length=80)
            self.state=discord.ui.TextInput(label="目前州別（例：4534）",max_length=10)
            for item in (self.fid,self.name,self.state):self.add_item(item)
        else:
            self.confirm=discord.ui.TextInput(label=s.t("已核實本人身分，輸入 FID 確認","Identity verified — enter FID") if action=="approve" else s.t("輸入 FID 確認解除綁定","Enter FID to unlink"),max_length=19)
            self.add_item(self.confirm)

    async def on_submit(self,i):
        s=self.s
        try:
            async with s.lock:
                s.check(i,self.revision);allowed=s.scope(i)
                await defer_private(i)
                if s.scope(i) != allowed:
                    raise RosterError("管理權限已變更，請重新開啟玩家中心。")
                if self.action=="register":
                    await asyncio.to_thread(STORE.submit,s.guild,self.key,s.owner,self.fid.value,self.name.value,self.state.value)
                    s.change("requests");message="申請已送出或已有待審申請。核准前不會改動既有名單。"
                elif self.action=="approve":
                    if not s.admin:raise RosterError("需要管理員權限。")
                    rows=await asyncio.to_thread(STORE.review_rows,s.guild,allowed)
                    r=next((r for r in rows if r["id"]==self.key),None)
                    if not r or self.confirm.value.strip()!=str(r["fid"]):raise RosterError("確認 FID 不符或申請已變更。")
                    if s.scope(i)!=allowed:raise RosterError("管理權限已變更。")
                    await asyncio.to_thread(STORE.review,s.guild,self.key,s.owner,allowed,approve=True,verified=True)
                    s.selected=None;message=s.t("已核准，玩家現在可查看自己的禮品碼紀錄。","Approved. The player can now view their history.")
                else:
                    if self.confirm.value.strip()!=str(self.key):raise RosterError("確認 FID 不符。")
                    await asyncio.to_thread(STORE.unlink,s.guild,s.owner,self.key,admin=s.admin,allowed=allowed)
                    s.selected=None;message=s.t("已解除綁定，名單與兌換歷史保留。","Unlinked. Roster and history retained.")
                await s.show(i,message)
        except (RosterError,sqlite3.Error,ValueError) as exc:
            await notice(i,str(exc) if isinstance(exc,RosterError) else "資料暫時無法寫入，請重新整理。")

    async def on_error(self,i,error):
        log.warning("Player centre modal failed (%s)",type(error).__name__)
        await notice(i,"操作未完成，請重新整理。")

async def open_player_hub(i,admin=False):
    try:await Session(i,admin).show(i)
    except (RosterError,sqlite3.Error) as exc:
        await notice(i,str(exc) if isinstance(exc,RosterError) else "玩家中心資料暫時不可用；請稍後重試。")
