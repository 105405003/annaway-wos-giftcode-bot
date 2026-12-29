"""Private, mobile-first self-service player centre and scoped identity review."""
import asyncio
import logging
import secrets
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import discord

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
TZ=ZoneInfo("Asia/Taipei")

def stamp(epoch):
    if epoch is None:return "尚無紀錄"
    try:return datetime.fromtimestamp(epoch,timezone.utc).astimezone(TZ).strftime("%m/%d %H:%M")
    except (ValueError,OverflowError,OSError,TypeError):return "時間未知"

def private_origin(i):
    return bool(i.message is not None and getattr(getattr(i.message,"flags",None),"ephemeral",False))

async def defer_private(i):
    if not i.response.is_done() and hasattr(i.response,"defer"):
        if private_origin(i):await i.response.defer()
        else:await i.response.defer(ephemeral=True,thinking=True)

async def render(i,embed,view):
    args=dict(embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
    if i.response.is_done():
        await i.edit_original_response(content=None,**args)
    elif private_origin(i):
        await i.response.edit_message(content=None,**args)
    else:
        await i.response.send_message(ephemeral=True,**args)

def label(value,limit=80):
    return str(value or "未命名").replace("\n"," ")[:limit]

def options(rows,key,selected,title,desc=None):
    return [discord.SelectOption(label=label(title(r),100),value=str(r[key]),
        description=label(desc(r),100) if desc else None,default=r[key]==selected) for r in rows]

class Session:
    def __init__(self,i,admin=False):
        self.guild=i.guild_id;self.owner=i.user.id;self.admin=admin
        self.tab="review" if admin else "home";self.page=0;self.selected=None
        self.fid=None;self.aid=None;self.revision=0;self.lock=asyncio.Lock();self.history_filter="all"

    def scope(self,i):
        if self.guild is None or i.guild_id!=self.guild or i.user.id!=self.owner:
            raise RosterError("請在原伺服器開啟自己的玩家中心。")
        if self.admin:return permission_scope(i,self.owner,self.guild)
        return None

    def check(self,i,revision):
        self.scope(i)
        if revision!=self.revision:raise RosterError("畫面已更新，請使用最新畫面。")

    def change(self,tab):
        self.tab=tab;self.page=0;self.selected=None

    async def show(self,i,message=None):
        allowed=self.scope(i)
        await defer_private(i)
        self.revision+=1
        view=PortalView(self,self.revision)
        embed=discord.Embed(title="玩家審核中心" if self.admin else "我的玩家中心",color=COLOR,
                            description=message or None)
        if self.admin:
            await asyncio.to_thread(STORE.assert_ready)
            view.button("待審核","tab_review",0,style=discord.ButtonStyle.primary if self.tab=="review" else None)
            view.button("已綁定","tab_links",0,style=discord.ButtonStyle.primary if self.tab=="links" else None)
            view.button("審核紀錄","tab_audit",0,style=discord.ButtonStyle.primary if self.tab=="audit" else None)
            if self.tab=="review":
                rows=await asyncio.to_thread(STORE.review_rows,self.guild,allowed)
                page,self.page,pages=page_slice(rows,self.page,5)
                selected=next((r for r in page if r["id"]==self.selected),None)
                if selected is None:self.selected=None
                embed.add_field(name=f"待審核 · {len(rows)} 筆",value="\n".join(
                    f"**{clean(r['nickname'],40)}** · {clean(r['alliance'],30)}\nFID `{r['fid']}` · #{r['kid']}" for r in page)[:1024] or "目前沒有申請。",inline=False)
                if page:view.select("選擇要審核的申請",options(page,"id",self.selected,lambda r:r["nickname"],lambda r:f"{r['alliance']} · FID {r['fid']}"),"select",1)
                if selected:
                    embed.add_field(name="核實身分",value=f"Discord 帳號 ID：`{selected['discord_id']}`\nFID：`{selected['fid']}`｜#{selected['kid']}\n請以遊戲內資訊確認申請者本人、聯盟及州別。核准後才可查看紀錄；新 FID 會加入名單，之後依既有自動兌換設定處理。",inline=False)
                view.button("核准申請","approve",2,disabled=selected is None,style=discord.ButtonStyle.success)
                view.button("拒絕","reject",2,disabled=selected is None,style=discord.ButtonStyle.danger)
            elif self.tab=="audit":
                rows=await asyncio.to_thread(STORE.review_history,self.guild,allowed)
                page,self.page,pages=page_slice(rows,self.page,5)
                selected=next((r for r in page if r["id"]==self.selected),None)
                if selected is None:self.selected=None
                embed.add_field(name="最近審核紀錄（最多 50 筆）",value="\n".join(
                    f"**{clean(r['nickname'],40)}** · {STATUS.get(r['status'],'待確認')}\nFID `{r['fid']}` · {clean(r['alliance'],30)}" for r in page)[:1024] or "尚無已處理申請。",inline=False)
                if page:view.select("選擇審核紀錄",options(page,"id",self.selected,lambda r:r["nickname"],lambda r:STATUS.get(r["status"],"待確認")),"select",1)
                if selected:
                    reviewer=f"`{selected['reviewer']}`" if selected["reviewer"] else "無（本人撤回或逾期）"
                    embed.add_field(name="審核詳情",value=f"FID `{selected['fid']}` · #{selected['kid']}\n申請者 `{selected['discord_id']}`｜審核者 {reviewer}\n申請 {stamp(selected['created'])}｜處理 {stamp(selected['resolved'])}（台灣時間）",inline=False)
            else:
                rows=await asyncio.to_thread(STORE.admin_links,self.guild,allowed)
                page,self.page,pages=page_slice(rows,self.page,5)
                selected=next((r for r in page if r["fid"]==self.selected),None)
                if selected is None:self.selected=None
                embed.add_field(name=f"有效綁定 · {len(rows)} 個角色",value="\n".join(
                    f"**{clean(r['nickname'],40)}** · {clean(r['alliance'],30)}\nFID `{r['fid']}` · #{r['kid']}" for r in page)[:1024] or "尚無有效綁定。",inline=False)
                if page:view.select("選擇角色",options(page,"fid",self.selected,lambda r:r["nickname"],lambda r:f"{r['alliance']} · FID {r['fid']}"),"select",1)
                if selected:embed.add_field(name="目前選取",value=f"Discord 帳號 ID：`{selected['discord_id']}`\nFID：`{selected['fid']}`",inline=False)
                view.button("解除綁定","admin_unlink",2,disabled=selected is None,style=discord.ButtonStyle.danger)
            view.pages(self.page,pages,3)
            view.button("成員中心","members",4)
            embed.set_footer(text=f"第 {self.page+1}/{pages} 頁 · 只顯示有管理權限的聯盟")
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
    def button(self,text,action,row,disabled=False,style=None):
        b=discord.ui.Button(label=text,custom_id=PREFIX+action,row=row,disabled=disabled,style=style or discord.ButtonStyle.secondary)
        async def callback(i):await self.action(i,action)
        b.callback=callback;self.add_item(b)
    def select(self,placeholder,opts,action,row):
        m=discord.ui.Select(placeholder=placeholder,options=opts,custom_id=PREFIX+action,row=row)
        async def callback(i):await self.action(i,action,m.values[0])
        m.callback=callback;self.add_item(m)
    def pages(self,page,pages,row):
        self.button("上一頁","prev",row,disabled=page==0)
        self.button("下一頁","next",row,disabled=page+1>=pages)
        self.button("重新整理","refresh",row)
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
                message=None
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
                elif action=="reject" and s.admin and s.tab=="review":
                    await asyncio.to_thread(STORE.review,s.guild,s.selected,s.owner,allowed,approve=False);s.selected=None;message="已拒絕申請，既有名單不變。"
                elif action!="refresh":raise RosterError("請重新開啟玩家中心。")
                await s.show(i,message)
        except (RosterError,sqlite3.Error,ValueError) as exc:
            await notice(i,str(exc) if isinstance(exc,RosterError) else "資料暫時無法讀取，請重新整理。")
    async def on_error(self,i,error,item):
        log.warning("Player centre interaction failed (%s)",type(error).__name__)
        await notice(i,"操作未完成，請重新開啟 /player 或 /player_review。")

class PortalModal(discord.ui.Modal):
    def __init__(self,s,revision,action,key):
        title={"register":"申請綁定角色","approve":"確認本人身分","unlink":"解除我的角色綁定","admin_unlink":"解除玩家綁定"}[action]
        super().__init__(title=title,custom_id=PREFIX+"modal:"+secrets.token_hex(8),timeout=300)
        self.s=s;self.revision=revision;self.action=action;self.key=key
        if action=="register":
            self.fid=discord.ui.TextInput(label="遊戲 FID",max_length=19)
            self.name=discord.ui.TextInput(label="遊戲暱稱",max_length=80)
            self.state=discord.ui.TextInput(label="目前州別（例：4534）",max_length=10)
            for item in (self.fid,self.name,self.state):self.add_item(item)
        else:
            self.confirm=discord.ui.TextInput(label="已核實本人身分，輸入 FID 確認" if action=="approve" else "輸入 FID 確認解除綁定",max_length=19)
            self.add_item(self.confirm)

    async def on_submit(self,i):
        s=self.s
        try:
            async with s.lock:
                s.check(i,self.revision);allowed=s.scope(i)
                await defer_private(i)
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
                    s.selected=None;message="已核准，玩家現在可查看自己的禮品碼紀錄。"
                else:
                    if self.confirm.value.strip()!=str(self.key):raise RosterError("確認 FID 不符。")
                    await asyncio.to_thread(STORE.unlink,s.guild,s.owner,self.key,admin=s.admin,allowed=allowed)
                    s.selected=None;message="已解除綁定，名單與兌換歷史保留。"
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
