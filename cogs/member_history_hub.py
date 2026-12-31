"""Phase 15 private, mobile-first member change history."""
import asyncio
import logging
import secrets
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import discord
from .member_hub import STORE, COLOR, clean, notice, permission_scope
from utils.member_management_v2 import RosterError, page_slice
from utils.gift_redemption_v2 import normalize_state

log=logging.getLogger(__name__)
PREFIX="annaway_history:"
TZ=ZoneInfo("Asia/Taipei")
KIND={"added":"新增","edited":"資料修改","arrived":"轉入","departed":"轉出","removed":"移除"}
SOURCE={"legacy_registration":"簡易登記","registration":"成員登記","member_add":"新增成員",
        "member_edit":"成員編輯","member_transfer":"管理員移轉","member_remove":"移除成員",
        "move_review":"移轉審核","player_review":"玩家身分審核","state_fill":"批次補州別"}
CATEGORIES={"all":"全部異動","add":"新增","move":"轉入／轉出","edit":"資料修改","remove":"移除"}
PERIODS=(7,30,90,None)

def local_time(value):
    try:return datetime.fromtimestamp(float(value),timezone.utc).astimezone(TZ).strftime("%Y/%m/%d %H:%M")
    except (ValueError,TypeError,OverflowError,OSError):return "時間不明"

def state(value):
    try:
        n=normalize_state(value)
        return f"#{n}" if n else "未填／待確認"
    except (ValueError,TypeError,OverflowError):return "未填／待確認"

def name(value, limit=80):
    # Keep history cards on one readable line per label. Retain both ends of
    # long legacy names and visibly indicate any shortening.
    value=" ".join(str(value or "").split()) or "未填暱稱"
    if len(value)>limit:
        tail=limit//3
        value=value[:limit-tail-1]+"…"+value[-tail:]
    return discord.utils.escape_mentions(discord.utils.escape_markdown(value))

def card_name(row):
    side="before" if row["kind"] in {"departed","removed"} else "after"
    return row[side+"_name"]

def card_title(row):
    return f"{name(card_name(row),36)}｜{KIND.get(row['kind'],'異動')}"

def furnace(value):return clean(str(value),12) if value not in (None,"",0,"0") else "未知"

def details(row):
    kind=row["kind"]
    result=[f"FID {row['fid']}"]
    # Nickname is already the card title; only repeat it when extra detail is
    # needed. Always preserve both sides of a rename in the body.
    renamed=kind=="edited" and row["before_name"]!=row["after_name"]
    if not renamed and name(card_name(row),36)!=name(card_name(row)):
        result.append(f"暱稱：{name(card_name(row))}")
    if kind=="edited":
        if renamed:result.append(f"暱稱：{name(row['before_name'])} → {name(row['after_name'])}")
        if row["before_state"]!=row["after_state"]:result.append(f"州別：{state(row['before_state'])} → {state(row['after_state'])}")
        if row["before_furnace"]!=row["after_furnace"]:result.append(f"熔爐：{furnace(row['before_furnace'])} → {furnace(row['after_furnace'])}")
    else:
        side="after" if kind in {"added","arrived"} else "before"
        result.append(f"州別 {state(row[side+'_state'])}｜熔爐 {furnace(row[side+'_furnace'])}")
    result.append(f"{local_time(row['created'])}｜{SOURCE.get(row['source'],'名單異動')}")
    result.append(("審核者 " if row["source"] in {"move_review","player_review"} else "操作者 ")+
                  (f"`{row['actor']}`" if row["actor"] is not None else "未記錄於此聯盟"))
    return "\n".join(result)[:1024]

def private_origin(i):
    return bool(i.message is not None and getattr(getattr(i.message,"flags",None),"ephemeral",False))

async def defer_private(i):
    if not i.response.is_done() and hasattr(i.response,"defer"):
        if private_origin(i):await i.response.defer()
        else:await i.response.defer(ephemeral=True,thinking=True)

async def render(i,embed,view):
    args=dict(embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
    if i.response.is_done():await i.edit_original_response(content=None,**args)
    elif private_origin(i):await i.response.edit_message(content=None,**args)
    else:await i.response.send_message(ephemeral=True,**args)

class AuditSession:
    def __init__(self,i,aid=None):
        self.owner=i.user.id;self.guild=i.guild_id;self.aid=aid
        self.category="all";self.days=30;self.query="";self.page=0;self.alliance_page=0
        self.revision=0;self.lock=asyncio.Lock()

    def scope(self,i):return permission_scope(i,self.owner,self.guild)

    def check(self,i,revision):
        allowed=self.scope(i)
        if revision!=self.revision:raise RosterError("畫面已更新，請使用最新畫面。")
        return allowed

    async def show(self,i,message=None):
        allowed=self.scope(i)
        await defer_private(i)
        alliances=await asyncio.to_thread(STORE.alliances_for,self.guild,allowed)
        valid_ids={a["alliance_id"] for a in alliances}
        if self.aid is None and len(alliances)==1:self.aid=alliances[0]["alliance_id"]
        if self.aid not in valid_ids:self.aid=None
        self.revision+=1
        v=AuditView(self,self.revision)
        embed=discord.Embed(title="成員異動紀錄",color=COLOR,description=message or None)
        if self.aid is None:
            page,self.alliance_page,pages=page_slice(alliances,self.alliance_page,25)
            embed.description="選擇聯盟查看自本功能啟用後的名單異動。"
            if page:
                v.select("選擇聯盟",[discord.SelectOption(label=str(a["name"] or "未命名")[:100],value=str(a["alliance_id"])) for a in page],"alliance",0)
                v.button("上一頁","aprev",1,disabled=self.alliance_page==0)
                v.button("下一頁","anext",1,disabled=self.alliance_page+1>=pages)
            else:embed.add_field(name="沒有可管理聯盟",value="若需要權限，請聯絡管理員。",inline=False)
            v.button("成員中心","back",4)
        else:
            alliance,result=await asyncio.to_thread(STORE.audit_history,self.guild,self.aid,allowed,
                                   category=self.category,query=self.query,days=self.days,index=self.page,size=5)
            self.page=result["page"];counts=result["counts"]
            embed.title=f"{clean(alliance['name'],60)}｜成員異動紀錄"
            period=f"近 {self.days} 天" if self.days else "全部期間"
            embed.description=f"{period}｜{CATEGORIES[self.category]} · {result['total']} 筆"+(f"\n搜尋：{clean(self.query,45)}" if self.query else "")+(f"\n{message}" if message else "")
            embed.add_field(name="篩選範圍內異動",value=f"新增 {counts.get('added',0)}｜轉入 {counts.get('arrived',0)}｜轉出 {counts.get('departed',0)}\n修改 {counts.get('edited',0)}｜移除 {counts.get('removed',0)}",inline=False)
            for row in result["rows"]:
                embed.add_field(name=card_title(row),value=details(row),inline=False)
            if not result["rows"]:embed.add_field(name="尚無符合紀錄",value="本功能啟用前的歷史不會被推測或回填。",inline=False)
            v.select("篩選異動類型",[discord.SelectOption(label=label,value=key,default=key==self.category) for key,label in CATEGORIES.items()],"category",0)
            v.button("搜尋","search",1)
            v.button(period,"period",1)
            v.button("切換聯盟","switch",1,disabled=len(alliances)<2)
            v.button("上一頁","prev",2,disabled=self.page==0)
            v.button("下一頁","next",2,disabled=self.page+1>=result["pages"])
            v.button("重新整理","refresh",2)
            v.button("清除篩選","clear",3,disabled=self.category=="all" and self.days==30 and not self.query)
            v.button("成員中心","back",4)
            embed.set_footer(text=f"第 {self.page+1}/{result['pages']} 頁 · 台灣時間 · 僅已完成的受監管名單異動")
        if self.scope(i)!=allowed:raise RosterError("權限已變更，請重新開啟。")
        await render(i,embed,v)

class AuditView(discord.ui.View):
    def __init__(self,s,revision):
        super().__init__(timeout=600);self.s=s;self.revision=revision
    def button(self,label,action,row,disabled=False):
        b=discord.ui.Button(label=label,custom_id=PREFIX+action,row=row,disabled=disabled,style=discord.ButtonStyle.secondary)
        async def callback(i):await self.action(i,action)
        b.callback=callback;self.add_item(b)
    def select(self,placeholder,options,action,row):
        m=discord.ui.Select(placeholder=placeholder,options=options,custom_id=PREFIX+action,row=row)
        async def callback(i):await self.action(i,action,m.values[0])
        m.callback=callback;self.add_item(m)
    async def interaction_check(self,i):
        try:self.s.check(i,self.revision);return True
        except (RosterError,sqlite3.Error) as e:
            await notice(i,str(e) if isinstance(e,RosterError) else "暫時無法確認權限。");return False
    async def action(self,i,action,value=None):
        s=self.s
        try:
            async with s.lock:
                allowed=s.check(i,self.revision)
                if action=="search":
                    if s.aid is None:raise RosterError("請先選擇聯盟。")
                    await i.response.send_modal(SearchModal(s,self.revision));return
                await defer_private(i)
                if action=="back":
                    from .member_hub import open_member_hub
                    s.revision+=1;await open_member_hub(i);return
                if action=="alliance":
                    aid=int(value)
                    ids={a["alliance_id"] for a in await asyncio.to_thread(STORE.alliances_for,s.guild,allowed)}
                    if aid not in ids:raise RosterError("已無法存取此聯盟。")
                    s.aid=aid;s.page=0
                elif action=="switch":s.aid=None;s.page=0;s.alliance_page=0;s.query=""
                elif action=="category" and value in CATEGORIES:s.category=value;s.page=0
                elif action=="period":s.days=PERIODS[(PERIODS.index(s.days)+1)%len(PERIODS)];s.page=0
                elif action=="clear":s.category="all";s.days=30;s.query="";s.page=0
                elif action in {"prev","next"}:s.page+=-1 if action=="prev" else 1
                elif action in {"aprev","anext"}:s.alliance_page+=-1 if action=="aprev" else 1
                elif action!="refresh":raise RosterError("請使用最新畫面。")
                await s.show(i)
        except (ValueError,sqlite3.Error) as e:
            await notice(i,str(e) if isinstance(e,RosterError) else "暫時無法讀取紀錄。")
    async def on_error(self,i,error,item):
        log.warning("Member history failed (%s)",type(error).__name__);await notice(i,"操作未完成，請重新開啟 /member_history。")

class SearchModal(discord.ui.Modal):
    def __init__(self,s,revision):
        super().__init__(title="搜尋成員異動",custom_id=PREFIX+"search:"+secrets.token_hex(8),timeout=300)
        self.s=s;self.revision=revision
        self.query=discord.ui.TextInput(label="完整 FID 或暱稱",default=s.query or None,required=False,max_length=80)
        self.add_item(self.query)
    async def on_submit(self,i):
        try:
            async with self.s.lock:
                self.s.check(i,self.revision);self.s.query=self.query.value.strip();self.s.page=0
                await self.s.show(i)
        except (ValueError,sqlite3.Error) as e:await notice(i,str(e) if isinstance(e,RosterError) else "暫時無法讀取紀錄。")

async def open_member_history(i,aid=None):
    try:await AuditSession(i,aid).show(i)
    except (ValueError,sqlite3.Error) as e:await notice(i,str(e) if isinstance(e,RosterError) else "暫時無法讀取紀錄。")
