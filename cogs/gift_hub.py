"""Mobile-first gift management center with scoped current-roster statistics."""
import asyncio
import logging
import re
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import discord

from .member_hub import permission_scope, notice, clean, COLOR
from utils.member_management_v2 import RosterError, page_slice
from utils.permissions import has_admin_role
from utils.gift_dashboard import GiftDashboardStore, LABELS, eligible_status
from utils.gift_redemption_v2 import SUCCESS_STATUSES, RETRYABLE_STATUSES

PREFIX="annaway_gifts:"
STORE=GiftDashboardStore()
log=logging.getLogger(__name__)
VALIDATION={"validated":"曾驗證有效","pending":"待驗證","invalid":"無效／過期"}


def full_admin(interaction):
    if has_admin_role(interaction.user):
        return True
    with closing(sqlite3.connect("file:db/settings.sqlite?mode=ro",uri=True,timeout=2)) as conn:
        row=conn.execute("SELECT is_initial FROM admin WHERE id=?",(interaction.user.id,)).fetchone()
        return bool(row and row[0]==1)


def local_time(value):
    if not value:
        return "尚無新版紀錄"
    try:
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Asia/Taipei")).strftime("%m/%d %H:%M")
    except (ValueError,TypeError):
        return "時間未知"


def successful(counts):
    return sum(counts.get(x,0) for x in SUCCESS_STATUSES)


async def respond(interaction,embed,view):
    kwargs=dict(embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
    if interaction.response.is_done():
        await interaction.edit_original_response(content=None,**kwargs)
    elif interaction.message is not None:
        await interaction.response.edit_message(content=None,**kwargs)
    else:
        await interaction.response.send_message(ephemeral=True,**kwargs)


class GiftSession:
    def __init__(self,cog,interaction):
        self.cog=cog
        self.owner=interaction.user.id
        self.guild=interaction.guild_id
        self.aid=None
        self.code=None
        self.apage=self.cpage=self.dpage=0
        self.filter="all"
        self.code_filter="all"
        self.state_filter=None

    def scope(self,interaction):
        return permission_scope(interaction,self.owner,self.guild)

    def current(self,interaction):
        allowed=self.scope(interaction)
        if self.aid is None:
            raise RosterError("請先選擇聯盟。")
        return STORE.overview(self.guild,self.aid,self.code,allowed)

    async def queue_counts(self,allowed):
        from utils.ops_dashboard import OpsDashboardStore
        scoped=await asyncio.to_thread(OpsDashboardStore(STORE).queue_snapshot,self.guild,
                                       {self.aid} if allowed is None else {self.aid}&set(allowed),self.code)
        if not scoped["available"]:
            return None,None
        return scoped["counts"].get("queued",0),scoped["counts"].get("running",0)

    async def show(self,interaction,status=None):
        allowed=self.scope(interaction)
        alliances=STORE.roster.alliances_for(self.guild,allowed)
        if self.aid not in {r["alliance_id"] for r in alliances}:
            self.aid=None
            self.code=None
        if self.aid is None and len(alliances)==1:
            self.aid=alliances[0]["alliance_id"]
        view=GiftView(self)
        embed=discord.Embed(title="禮品碼管理中心",description="選擇要管理的聯盟。",color=COLOR)
        if self.aid is None:
            page,self.apage,pages=page_slice(alliances,self.apage,25)
            if page:
                view.select("選擇聯盟",[discord.SelectOption(label=str(r["name"] or "未命名")[:100],value=str(r["alliance_id"])) for r in page],"alliance",1)
                view.button("上一頁","aprev",2,disabled=self.apage==0)
                view.button("下一頁","anext",2,disabled=self.apage+1>=pages)
            else:
                embed.description="沒有可管理的聯盟。"
        else:
            codes=STORE.codes()
            if self.code not in {r["code"] for r in codes}:
                # Prefer the latest validated code, never imply pending/invalid is usable.
                self.code=next((r["code"] for r in codes if r["validation"]=="validated"),codes[0]["code"] if codes and self.code_filter=="all" else None)
            result=STORE.overview(self.guild,self.aid,self.code,allowed)
            embed.title=f"{clean(result['alliance']['name'])}｜禮品碼中心"
            queued,running=await self.queue_counts(allowed)
            if self.scope(interaction)!=allowed:
                raise RosterError("管理範圍已變更，請重新開啟 /gifts。")
            queue_text=f"{queued} 等待／{running} 處理中" if queued is not None else "資料不可用"
            embed.description=f"成員 {result['total']} 人 · 待補州別 {result['missing']} 人\n自動兌換：{'已啟用' if result['auto'] else '已停用'} · 持久化佇列：{queue_text}"
            view.button("新增共用碼","add",0,style=discord.ButtonStyle.success)
            view.button("聯盟總覽","server",0)
            view.button("兌換設定","settings",0)
            shown=[r for r in codes if self.code_filter=="all" or r["validation"]==self.code_filter]
            page,self.cpage,pages=page_slice(shown,self.cpage,20)
            if page:
                view.select("選擇禮品碼",[discord.SelectOption(label=str(r["code"])[:100],value=str(r["code"])[:100],
                    description=f"{VALIDATION.get(r['validation'],'未知')} · {r['date'] or '日期未知'}"[:100],default=r["code"]==self.code) for r in page],"code",1)
            view.button("上一頁","cprev",2,disabled=self.cpage==0)
            view.button("下一頁","cnext",2,disabled=self.cpage+1>=pages)
            view.button("所有碼" if self.code_filter=="validated" else "只看有效碼","codefilter",2)
            if self.code:
                counts=result["counts"]
                ok=successful(counts)
                no=counts.get("NO_RECORD",0)
                missing=counts.get("NO_STATE",0)
                fail=result["total"]-ok-no-missing
                percent=f"{ok/result['total']:.0%}" if result["total"] else "—"
                embed.add_field(name=f"禮品碼：{clean(self.code)} · {VALIDATION.get(result['validation'],'未知')}",
                    value=f"成功 {counts.get('SUCCESS',0)}｜已領過 {ok-counts.get('SUCCESS',0)}｜尚無紀錄 {no}\n失敗／待確認 {fail}｜待補州別 {missing}\n覆蓋率：{percent}（已領／現有成員）",inline=False)
                states=[]
                for state,group in sorted(result["states"].items(),key=lambda x:(x[0] is None,x[0] or 0))[:8]:
                    n=sum(group.values())
                    states.append(f"{'#'+str(state) if state is not None else '待補州別'}：{successful(group)}/{n} 已領｜{group.get('NO_RECORD',0)} 無紀錄｜{n-successful(group)-group.get('NO_RECORD',0)} 待處理")
                if states:
                    if len(result["states"])>8:
                        states.append("更多州別可查看成員明細。")
                    embed.add_field(name="州別成效",value="\n".join(states),inline=False)
                reasons=[f"{LABELS.get(k,'其他／未知狀態')}：{v}" for k,v in counts.most_common() if k not in SUCCESS_STATUSES|{"NO_RECORD","NO_STATE"}]
                if reasons:
                    embed.add_field(name="失敗／待確認原因",value="\n".join(reasons)[:1024],inline=False)
                retry=sum(counts.get(k,0) for k in RETRYABLE_STATUSES)
                valid=result["validation"]=="validated"
                view.button(f"首次兌換 ({no})","new",3,disabled=not valid or no==0,style=discord.ButtonStyle.primary)
                view.button(f"暫時失敗重試 ({retry})","retry",3,disabled=not valid or retry==0,style=discord.ButtonStyle.primary)
                view.button("成員明細","details",3)
                embed.set_footer(text=f"最後紀錄（台灣）：{local_time(result['last'])}｜目前名單統計，非即時遊戲狀態")
            else:
                embed.add_field(name="禮品碼",value="尚無禮品碼。可新增一個共用碼進行驗證。",inline=False)
        if self.aid is not None:
            view.button("系統健康","health",4)
        view.button("重新整理","refresh",4)
        view.button("返回設定","back",4)
        if status:
            embed.description+="\n\n"+status
        await respond(interaction,embed,view)

    async def details(self,interaction):
        result=self.current(interaction)
        if not self.code:
            raise RosterError("請先選擇禮品碼。")
        details=result["details"]
        if self.state_filter is not None:
            details=[r for r in details if r["state"]==self.state_filter]
        if self.filter=="retry":
            details=[r for r in details if eligible_status(r["status"],"retry")]
        elif self.filter=="review":
            details=[r for r in details if r["status"] not in SUCCESS_STATUSES and r["status"]!="NO_RECORD"]
        elif self.filter=="new":
            details=[r for r in details if r["status"]=="NO_RECORD"]
        page,self.dpage,pages=page_slice(details,self.dpage,8)
        view=GiftView(self)
        labels={"all":"全部","new":"無紀錄","retry":"可重試","review":"待處理"}
        embed=discord.Embed(title=f"{clean(self.code)}｜成員明細",description=f"{labels[self.filter]} · {len(details)} 人" + (f" · #{self.state_filter}" if self.state_filter is not None else ""),color=COLOR)
        for r in page:
            state=f"#{r['state']}" if r["state"] else "待補州別"
            embed.add_field(name=f"{clean(r['nickname'],45)} · FID {r['fid']}",value=f"{state}｜{LABELS.get(r['status'],'其他／未知狀態')}",inline=False)
        for key,label in labels.items():
            view.button(label,"detail_"+key,0,style=discord.ButtonStyle.primary if self.filter==key else discord.ButtonStyle.secondary)
        view.button("篩選州別","state_filter",1)
        view.button("清除州別","state_clear",1,disabled=self.state_filter is None)
        view.button("上一頁","dprev",1,disabled=self.dpage==0)
        view.button("下一頁","dnext",1,disabled=self.dpage+1>=pages)
        if any(r["status"]=="OUTCOME_UNKNOWN" for r in details):
            view.button("人工核對結果","reconcile",2,disabled=not full_admin(interaction))
        view.button("返回中心","home",2)
        embed.set_footer(text=f"{self.dpage+1}/{pages} 頁")
        await respond(interaction,embed,view)

    async def settings(self,interaction):
        result=self.current(interaction)
        view=GiftView(self)
        embed=discord.Embed(title=f"{clean(result['alliance']['name'])}｜兌換設定",description=f"自動兌換：{'已啟用' if result['auto'] else '已停用'}\n待補州別：{result['missing']} 人\n停用自動兌換不會取消已送出的請求。",color=COLOR)
        is_admin=full_admin(interaction)
        from utils.progress_reports import ProgressStore, MODES
        mode=ProgressStore(STORE).mode(self.guild,self.aid,self.scope(interaction))
        embed.add_field(name="進度通知",value=MODES[mode]+"｜同一禮品碼持續更新原訊息；設定適用於後續通知。",inline=False)
        view.button("聯盟設定精靈","setup",0,style=discord.ButtonStyle.primary,disabled=not is_admin)
        if result["auto"]:
            view.button("停用自動兌換","disable",0,disabled=not is_admin,style=discord.ButtonStyle.danger)
        view.button("頻道與健康診斷","health",1)
        view.button("進階舊設定","advanced",1,disabled=not is_admin)
        view.button("返回中心","home",1)
        view.button("改用頻道彙整","notify_shared",2,disabled=not is_admin or mode=="shared")
        view.button("改用聯盟獨立","notify_individual",2,disabled=not is_admin or mode=="individual")
        view.button("更新頻道進度","notify_publish",2,style=discord.ButtonStyle.primary,disabled=not is_admin or self.code is None)
        await respond(interaction,embed,view)

    async def confirm(self,interaction,store_mode):
        allowed=self.scope(interaction)
        fids=STORE.eligible(self.guild,self.aid,self.code,store_mode,allowed)
        if not fids:
            raise RosterError("目前沒有符合條件的成員或禮品碼未驗證。")
        title="首次兌換" if store_mode=="new" else "暫時失敗重試"
        embed=discord.Embed(title=f"確認{title}",description=f"禮品碼：{clean(self.code)}\n符合條件：{len(fids)} 人\n僅處理目前聯盟的合格成員（不限州別），執行時再次檢查州別、成功紀錄與權限。",color=COLOR)
        view=ConfirmGiftView(self,store_mode,self.aid,self.code,fids)
        view.button("確認加入佇列","confirm",0,style=discord.ButtonStyle.success)
        view.button("取消","home",0)
        await respond(interaction,embed,view)


class GiftView(discord.ui.View):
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
            self.session.scope(interaction)
            return True
        except (RosterError,sqlite3.Error):
            await notice(interaction,"目前沒有此管理權限，請重新開啟 /gifts。")
            return False

    async def on_error(self,interaction,error,item):
        log.exception("Gift hub error",exc_info=error)
        await notice(interaction,"操作未能完成，請重新開啟 /gifts。")

    async def action(self,interaction,action,value=None):
        s=self.session
        try:
            allowed=s.scope(interaction)
            if action=="back":
                await interaction.client.get_cog("Alliance")._show_settings_menu(interaction,from_button=True)
                return
            if action=="alliance":
                aid=int(value)
                STORE.roster.members(s.guild,aid,allowed)
                s.aid,s.code,s.cpage=aid,None,0
            elif action in {"switch","server"}:
                from .ops_hub import open_ops_hub
                await open_ops_hub(s.cog,interaction,s.code)
                return
            elif action=="aprev":
                s.apage-=1
            elif action=="anext":
                s.apage+=1
            elif action=="code":
                STORE.overview(s.guild,s.aid,value,allowed)
                s.code,s.dpage,s.filter,s.state_filter=value,0,"all",None
            elif action=="cprev":
                s.cpage-=1
            elif action=="cnext":
                s.cpage+=1
            elif action=="codefilter":
                s.code_filter="validated" if s.code_filter=="all" else "all"
                s.cpage=0
                if s.code_filter=="validated":
                    valid=[r["code"] for r in STORE.codes() if r["validation"]=="validated"]
                    if s.code not in valid:
                        s.code=valid[0] if valid else None
            elif action=="health":
                from .health_hub import open_health_hub
                await open_health_hub(s.cog,interaction,s.aid,s.code,s.state_filter)
                return
            elif action=="add":
                await interaction.response.send_modal(AddCodeModal(s))
                return
            elif action in {"new","retry"}:
                await s.confirm(interaction,action)
                return
            elif action=="reconcile":
                if not full_admin(interaction):
                    raise RosterError("只有管理員可以核對送出結果。")
                await interaction.response.send_modal(ReconcileModal(s))
                return
            elif action=="state_filter":
                await interaction.response.send_modal(StateFilterModal(s))
                return
            elif action=="details" or action.startswith("detail_") or action in {"dprev","dnext","state_clear"}:
                if action.startswith("detail_"):
                    s.filter=action.removeprefix("detail_")
                    s.dpage=0
                elif action=="state_clear":
                    s.state_filter=None
                    s.dpage=0
                elif action=="dprev":
                    s.dpage-=1
                elif action=="dnext":
                    s.dpage+=1
                await s.details(interaction)
                return
            elif action in {"setup","enable"}:
                if not full_admin(interaction):
                    raise RosterError("只有管理員可修改兌換設定。")
                from .alliance_onboarding import open_alliance_setup
                if s.aid is None:
                    raise RosterError("請先選擇聯盟。")
                await open_alliance_setup(interaction,aid=s.aid)
                return
            elif action=="notify_publish":
                if not full_admin(interaction) or s.code is None:
                    raise RosterError("只有管理員可更新已選禮品碼的頻道通知。")
                STORE.overview(s.guild,s.aid,s.code,allowed)
                await interaction.response.defer(ephemeral=True)
                if not full_admin(interaction) or s.scope(interaction)!=allowed:
                    raise RosterError("管理權限已變更。")
                from .progress_reporter import publish_progress
                ok=await publish_progress(s.cog,s.guild,s.aid,s.code,force=True)
                await notice(interaction,"已更新頻道進度；未送出遊戲兌換請求。" if ok else "通知未確認；請檢查頻道或既有訊息，未送出遊戲兌換請求。")
                return
            elif action in {"notify_shared","notify_individual"}:
                if not full_admin(interaction):
                    raise RosterError("只有管理員可修改通知模式。")
                from utils.progress_reports import ProgressStore
                ProgressStore(STORE).set_mode(s.guild,s.aid,action.removeprefix("notify_"),allowed)
                await s.settings(interaction)
                return
            elif action in {"settings","disable","advanced"}:
                if action!="settings" and not full_admin(interaction):
                    raise RosterError("只有管理員可修改兌換設定。")
                if action=="advanced":
                    await s.cog.show_settings_menu(interaction)
                    return
                if action=="disable":
                    STORE.set_auto(s.guild,s.aid,False,allowed)
                await s.settings(interaction)
                return
            await s.show(interaction)
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫忙碌，請重新整理。")


class ConfirmGiftView(GiftView):
    def __init__(self,session,mode,aid,code,fids):
        super().__init__(session)
        self.mode,self.aid,self.code,self.fids=mode,aid,code,set(fids)

    async def action(self,interaction,action,value=None):
        if action!="confirm":
            await super().action(interaction,action,value)
            return
        s=self.session
        try:
            allowed=s.scope(interaction)
            if (s.aid,s.code)!=(self.aid,self.code):
                raise RosterError("管理範圍已改變，請重新確認。")
            eligible=set(STORE.eligible(s.guild,self.aid,self.code,self.mode,allowed)) & self.fids
            if not eligible:
                raise RosterError("合格成員已變更，沒有工作加入佇列。")
            queued=await s.cog.add_to_validation_queue(self.code,"gift-dashboard",operation_type="dashboard_redemption",
                alliance_id=self.aid,interaction=interaction,target_mode=self.mode,target_fids=eligible,expected_guild=s.guild)
            await s.show(interaction,f"✅ 已加入佇列，最多 {len(eligible)} 位符合條件成員。" if queued else "此聯盟及禮品碼已有排程，未重複加入。")
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫忙碌，請重新整理。")


class StateFilterModal(discord.ui.Modal):
    def __init__(self,session):
        super().__init__(title="篩選州別",custom_id=PREFIX+"state:"+secrets.token_hex(8),timeout=300)
        self.session=session
        self.state=discord.ui.TextInput(label="輸入州別",placeholder="4534 或 #4534",max_length=20)
        self.add_item(self.state)

    async def on_submit(self,interaction):
        try:
            from utils.member_management_v2 import positive
            self.session.scope(interaction)
            self.session.state_filter=positive(self.state.value.strip().lstrip("#"),"州別")
            self.session.dpage=0
            await self.session.details(interaction)
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫忙碌，請重新整理。")


class ReconcileModal(discord.ui.Modal):
    def __init__(self,session):
        super().__init__(title="人工核對兌換結果",custom_id=PREFIX+"reconcile:"+secrets.token_hex(8),timeout=300)
        self.session=session
        self.aid,self.code=session.aid,session.code
        self.fid=discord.ui.TextInput(label="待確認成員 FID",placeholder="請對照遊戲本人帳號",max_length=24)
        self.result=discord.ui.TextInput(label="已確認遊戲結果後，輸入確認已領或確認未領",placeholder="不確定時請取消，勿猜測。",max_length=10)
        self.add_item(self.fid)
        self.add_item(self.result)

    async def on_submit(self,interaction):
        s=self.session
        try:
            allowed=s.scope(interaction)
            if not full_admin(interaction) or (s.aid,s.code)!=(self.aid,self.code):
                raise RosterError("權限或選定範圍已改變，請重新開始。")
            from utils.member_management_v2 import positive
            from utils.durable_redemption import reconcile_unknown
            fid=positive(self.fid.value,"FID")
            outcome=self.result.value.strip()
            if outcome not in {"確認已領","確認未領"}:
                raise RosterError("請先在遊戲確認，再輸入完整確認文字。")
            reconcile_unknown(STORE,s.guild,self.aid,self.code,fid,interaction.user.id,outcome=="確認已領",allowed)
            await notice(interaction,"已保留人工核對紀錄。"+("已標記已領，不再送出。" if outcome=="確認已領" else "已解除保護，可由暫時失敗重試或下一次自動補兌換處理。此操作本身不送出請求。"))
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫忙碌，請稍後再試。")


class AddCodeModal(discord.ui.Modal):
    def __init__(self,session):
        super().__init__(title="新增共用禮品碼",custom_id=PREFIX+"add:"+secrets.token_hex(8),timeout=300)
        self.session=session
        self.code=discord.ui.TextInput(label="禮品碼",placeholder="驗證後依已啟用的聯盟自動兌換",min_length=4,max_length=40)
        self.add_item(self.code)

    async def on_submit(self,interaction):
        s=self.session
        try:
            allowed=s.scope(interaction)
            STORE.roster.members(s.guild,s.aid,allowed)
            code=s.cog.clean_gift_code(self.code.value)
            if not re.fullmatch(r"[A-Za-z0-9_-]{4,40}",code):
                raise RosterError("請輸入有效格式的禮品碼。")
            if any(r["code"]==code for r in STORE.codes()):
                raise RosterError("此禮品碼已存在，請在管理中心選擇，不重複排程。")
            queued=await s.cog.add_to_validation_queue(code,"gift-dashboard",operation_type="automatic")
            await notice(interaction,"✅ 已加入驗證佇列；驗證成功後依既有共用碼自動兌換設定處理。請重新整理 /gifts 查看狀態。" if queued else "此碼已在驗證佇列中，不重複加入。")
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫忙碌，請稍後再試。")


async def open_gift_hub(cog,interaction):
    from .ops_hub import open_ops_hub
    await open_ops_hub(cog,interaction)
