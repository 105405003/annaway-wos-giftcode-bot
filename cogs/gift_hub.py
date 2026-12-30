"""Mobile-first gift management center with scoped current-roster statistics."""
import asyncio
import logging
import re
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import discord
from utils.panel_navigation import check_current, check_destination, visit, return_button, resume, check_version, panel_version

from .member_hub import permission_scope, notice, clean, COLOR
from utils.member_management_v2 import RosterError, page_slice
from utils.discord_panel import TZ, defer_private, render_private
from utils.operations_home import OperationsHomeStore
from utils.permissions import has_admin_role
from utils.gift_dashboard import GiftDashboardStore, LABELS, eligible_status
from utils.gift_redemption_v2 import SUCCESS_STATUSES, RETRYABLE_STATUSES
from utils.redemption_diagnostics import FILTERS as DETAIL_FILTERS, REASONS as DETAIL_REASONS, reason_key, reason_label, reason_counts, select_rows, next_step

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
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).astimezone(TZ).strftime("%m/%d %H:%M")
    except (ValueError,TypeError):
        return "時間未知"


def successful(counts):
    return sum(counts.get(x,0) for x in SUCCESS_STATUSES)


async def respond(interaction,embed,view,private=True):
    # All management views are private by design, not just member details.
    await render_private(interaction,embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())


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
        self.reason_filter=None
        self.detail_query=""
        self.active_confirmation=None
        self.scoped_unknown=False

    def reset_details(self,mode="all"):
        self.scoped_unknown=False
        self.dpage=0
        self.filter=mode
        self.reason_filter=None
        self.state_filter=None
        self.detail_query=""

    def scope(self,interaction):
        check_current(self)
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
        self.active_confirmation=None
        await defer_private(interaction)
        if self.scope(interaction) != allowed:
            raise RosterError("管理權限已變更，請重新開啟禮品碼中心。")
        alliances=STORE.roster.alliances_for(self.guild,allowed)
        available = {a["alliance_id"] for a in alliances}
        check_destination(self, self.aid, available)
        if self.aid not in available:
            self.aid=None
            self.code=None
        if self.aid is None and len(alliances)==1:
            self.aid=alliances[0]["alliance_id"]
        view=GiftView(self)
        embed=discord.Embed(title="禮品碼管理中心",description="選擇要管理的聯盟。",color=COLOR)
        if self.aid is None:
            view.button("多碼工作台","portfolio",0)
            page,self.apage,pages=page_slice(alliances,self.apage,25)
            if page:
                view.select("選擇聯盟",[discord.SelectOption(label=str(r["name"] or "未命名")[:100],value=str(r["alliance_id"])) for r in page],"alliance",1)
                if pages > 1:
                    view.button("上一頁","aprev",2,disabled=self.apage==0)
                    view.button("下一頁","anext",2,disabled=self.apage+1>=pages)
            else:
                embed.description="沒有可管理的聯盟。"
        else:
            codes=STORE.codes()
            available_codes = {r["code"] for r in codes}
            check_destination(self, self.code, available_codes)
            if self.code not in available_codes:
                # Prefer the latest validated code, never imply pending/invalid is usable.
                self.code=next((r["code"] for r in codes if r["validation"]=="validated"),codes[0]["code"] if codes and self.code_filter=="all" else None)
            result=STORE.overview(self.guild,self.aid,self.code,allowed)
            embed.title=f"{clean(result['alliance']['name'])}｜禮品碼中心"
            queued,running=await self.queue_counts(allowed)
            if self.scope(interaction)!=allowed or self.aid not in {
                    row["alliance_id"] for row in STORE.roster.alliances_for(self.guild,allowed)}:
                raise RosterError("管理範圍已變更，請重新開啟 /gifts。")
            queue_text=f"{queued} 等待／{running} 處理中" if queued is not None else "資料不可用"
            embed.description=f"成員 {result['total']} 人 · 待補州別 {result['missing']} 人\n自動兌換：{'已啟用' if result['auto'] else '已停用'} · 任務：{queue_text}"
            view.button("新增共用碼","add",0,style=discord.ButtonStyle.success)
            view.button("聯盟總覽","server",0)
            view.button("兌換設定","settings",0)
            view.button("多碼工作台","portfolio",0)
            shown=[r for r in codes if self.code_filter=="all" or r["validation"]==self.code_filter]
            page,self.cpage,pages=page_slice(shown,self.cpage,20)
            if page:
                view.select(f"選擇禮品碼（{self.cpage+1}/{pages} 頁）",[discord.SelectOption(label=str(r["code"])[:100],value=str(r["code"])[:100],
                    description=f"{VALIDATION.get(r['validation'],'未知')} · {r['date'] or '日期未知'}"[:100],default=r["code"]==self.code) for r in page],"code",1)
            if pages > 1:
                view.button("上一頁","cprev",2,disabled=self.cpage==0)
                view.button("下一頁","cnext",2,disabled=self.cpage+1>=pages)
            view.button("顯示所有碼" if self.code_filter=="validated" else "只看曾驗證碼","codefilter",2)
            if self.code:
                counts=result["counts"]
                ok=successful(counts)
                no=counts.get("NO_RECORD",0)
                missing=counts.get("NO_STATE",0)
                fail=result["total"]-ok-no-missing
                percent=("100%" if ok==result["total"] else f"{min(99.9,ok/result['total']*100):.1f}%") if result["total"] else "—"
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
                view.button(f"重試 ({retry})","retry",3,disabled=not valid or retry==0,style=discord.ButtonStyle.primary)
                view.button(f"待處理 ({result['total']-ok})","diagnostics",3,style=discord.ButtonStyle.primary if result['total']>ok else discord.ButtonStyle.secondary)
                view.button("全部成員","details",3)
                embed.set_footer(text=f"最後紀錄（台灣）：{local_time(result['last'])}｜目前名單統計，非即時遊戲狀態")
            else:
                embed.add_field(name="禮品碼",value="沒有符合篩選的曾驗證碼；切換「顯示所有碼」查看待驗證或無效碼。" if codes else "尚無禮品碼。可新增一個共用碼進行驗證。",inline=False)
        if self.aid is not None:
            view.button("系統健康","health",4)
        view.button("重新整理","refresh",4)
        if not return_button(self,view,4):
            view.button("返回設定","back",4)
        if status:
            embed.description+="\n\n"+status
        await respond(interaction,embed,view)

    async def details(self,interaction):
        # Never put member names or FIDs into a public Discord message.
        if not self.code or self.aid is None:
            raise RosterError("請先選擇聯盟與禮品碼。")
        allowed=self.scope(interaction)
        self.active_confirmation=None
        aid,code=self.aid,self.code
        selection=(self.filter,self.state_filter,self.reason_filter,self.detail_query,self.dpage,self.scoped_unknown)
        # Real Discord: acknowledge before SQLite reads; use a new private reply
        # for public-origin controls. A private source is updated in place.
        await defer_private(interaction)
        read = OperationsHomeStore(STORE).unknown_details if self.scoped_unknown else STORE.overview
        result=await asyncio.to_thread(read,self.guild,aid,code,allowed)
        # The dashboard groups in-flight and settled unknown claims together.
        # Only settled claims for this exact alliance and state are reviewable.
        settled = result if self.scoped_unknown else None
        if settled is None and any(r["status"]=="OUTCOME_UNKNOWN" for r in result["details"]):
            try:
                settled = await asyncio.to_thread(OperationsHomeStore(STORE).unknown_details,
                                                  self.guild,aid,code,allowed)
            except sqlite3.Error:
                # Older/partially unavailable claim journals are read-only.
                settled = None
        if self.scope(interaction)!=allowed or (self.aid,self.code)!=(aid,code) or selection!=(self.filter,self.state_filter,self.reason_filter,self.detail_query,self.dpage,self.scoped_unknown):
            raise RosterError("管理範圍或篩選已變更，請重新整理。")
        # Recheck scope immediately before rendering, including changed roster
        # ownership of the alliance after the asynchronous lookup.
        if aid not in {r["alliance_id"] for r in STORE.roster.alliances_for(self.guild,allowed)}:
            raise RosterError("聯盟管理範圍已變更。")
        matching=select_rows(result["details"],self.filter,self.state_filter,self.detail_query)
        counts=reason_counts(matching)
        details=[r for r in matching if self.reason_filter is None or reason_key(r)==self.reason_filter]
        page,self.dpage,pages=page_slice(details,self.dpage,8)
        view=GiftView(self)
        suffix=(f" · #{self.state_filter}" if self.state_filter is not None else "")+(f" · 搜尋：{clean(self.detail_query,32)}" if self.detail_query else "")
        embed=discord.Embed(title=f"{clean(result['alliance']['name'],35)}｜{clean(code,40)}",
            description=f"{DETAIL_FILTERS[self.filter]} · {len(details)}/{result['total']} 人"+suffix+
            (f" · {DETAIL_REASONS[self.reason_filter]}" if self.reason_filter else ""),color=COLOR)
        if self.scoped_unknown:
            embed.description=f"現有聯盟與州別相符 · 結果不明 {len(details)}/{result['total']} 筆"+suffix
            if not result["listed"]:
                embed.add_field(name="歷史紀錄",value="此碼已不在共用碼庫，僅供核對。請勿重送。",inline=False)
        if self.reason_filter:
            embed.add_field(name="處理建議",value=next_step(self.reason_filter),inline=False)
        elif counts:
            summary=" · ".join(f"{DETAIL_REASONS[key]} {n}" for key,n in counts)
            embed.add_field(name="依原因分類",value=summary[:1024],inline=False)
        if page:
            # Consecutive same-reason members share a header. Keep bounded
            # fields regardless of names, glyphs, or the number of records.
            groups={}
            for r in page:
                groups.setdefault(reason_key(r),[]).append(r)
            for key,rows in groups.items():
                lines=[f"{clean(r['nickname'],35)} · FID {r['fid']} · "+(f"#{r['state']}" if r["state"] else "待補州別") for r in rows]
                embed.add_field(name=DETAIL_REASONS[key],value="\n".join(lines)[:1024],inline=False)
        else:
            embed.add_field(name="成員",value="沒有符合目前篩選的成員。",inline=False)
        if not self.scoped_unknown:
            for key,label in (("unheld","未領／待確認"),("new","無紀錄"),("retry","可重試"),("all","全部")):
                view.button(label,"detail_"+key,0,style=discord.ButtonStyle.primary if self.filter==key else discord.ButtonStyle.secondary)
        # 24 defined statuses plus the catch-all; including "all" would
        # exceed Discord's 25-option limit in the worst case. Under 'all',
        # use a separate reset button, and list only matching statuses.
        options=[discord.SelectOption(label=f"{DETAIL_REASONS[key]} ({n})"[:100],value=key,default=key==self.reason_filter) for key,n in counts]
        if self.reason_filter and self.reason_filter not in {k for k,_ in counts}:
            options.append(discord.SelectOption(label=f"{DETAIL_REASONS[self.reason_filter]} (0)"[:100],value=self.reason_filter,default=True))
        if options and not self.scoped_unknown:
            view.select("依原因篩選",options,"detail_reason",1)
        view.button("搜尋成員","detail_search",2)
        view.button("篩選州別","state_filter",2)
        if self.state_filter is not None or (self.reason_filter and not self.scoped_unknown) or self.detail_query:
            view.button("清除篩選","detail_clear",2)
        if pages > 1:
            view.button("上一頁","dprev",3,disabled=self.dpage==0)
            view.button("下一頁","dnext",3,disabled=self.dpage+1>=pages)
        view.button("重新整理","detail_refresh",3)
        candidates = {(r["fid"],r["state"]) for r in page if r["status"]=="OUTCOME_UNKNOWN"}
        if candidates and settled and settled["listed"]:
            view.reviewable = frozenset(candidates.intersection(
                (r["fid"],r["state"]) for r in settled["details"]))
        if view.reviewable:
            view.button("人工核對結果","reconcile",4,disabled=not full_admin(interaction))
        if candidates - view.reviewable and result.get("listed",True):
            embed.add_field(name="核對限制",value="送出中、州別或聯盟不符、紀錄未確認時，無法解除保護。請勿重送。",inline=False)
        if not self.scoped_unknown:
            view.button("返回中心","home",4)
        return_button(self,view,4)
        embed.set_footer(text=f"{self.dpage+1}/{pages} 頁 · 本機目前名單／不會送出兌換請求")
        await respond(interaction,embed,view,private=True)

    async def settings(self,interaction):
        if getattr(self, "navigation", None):
            ids = {a["alliance_id"] for a in STORE.roster.alliances_for(self.guild, self.scope(interaction))}
            check_destination(self, self.aid, ids)
            check_destination(self, self.code, {row["code"] for row in STORE.codes()})
        result=self.current(interaction)
        self.active_confirmation=None
        view=GiftView(self)
        view.from_settings=True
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
        target = self.aid, self.code
        await defer_private(interaction)
        if self.scope(interaction) != allowed or (self.aid, self.code) != target:
            raise RosterError("權限或選取範圍已變更，請重新確認。")
        result=STORE.overview(self.guild,self.aid,self.code,allowed)
        targets=[r for r in result["details"] if result["validation"]=="validated" and r["state"] is not None and eligible_status(r["status"],store_mode)]
        fids=[r["fid"] for r in targets]
        if not fids:
            raise RosterError("目前沒有符合條件的成員或禮品碼未驗證。")
        title="首次兌換" if store_mode=="new" else "暫時失敗重試"
        embed=discord.Embed(title=f"確認{title}",description=f"聯盟：{clean(result['alliance']['name'])}\n禮品碼：{clean(self.code)}\n符合條件：{len(fids)} 人\n僅處理目前聯盟的合格成員（不限州別），執行時再次檢查州別、成功紀錄與權限。",color=COLOR)
        names="\n".join(f"{clean(r['nickname'],35)} · FID {r['fid']}" for r in targets[:10])
        if len(targets)>10:
            names+=f"\n另有 {len(targets)-10} 位符合條件成員"
        embed.add_field(name="本次候選名單（最多顯示10人）",value=names[:1024],inline=False)
        embed.add_field(name="安全範圍",value="不受明細搜尋或州別篩選影響；已領及送出結果不明者不會加入。",inline=False)
        view=ConfirmGiftView(self,store_mode,self.aid,self.code,fids)
        self.active_confirmation=view
        view.button("確認加入佇列","confirm",0,style=discord.ButtonStyle.success)
        view.button("取消","home",0)
        await respond(interaction,embed,view,private=True)


class GiftView(discord.ui.View):
    def __init__(self,session):
        super().__init__(timeout=600)
        self.session=session
        self.reviewable = frozenset()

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
            await notice(interaction,"目前沒有此管理權限，請重新開啟 /gifts。")
            return False

    async def on_error(self,interaction,error,item):
        log.exception("Gift hub error",exc_info=error)
        await notice(interaction,"操作未能完成，請重新開啟 /gifts。")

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
            if action=="alliance":
                aid=int(value)
                STORE.roster.members(s.guild,aid,allowed)
                s.aid,s.code,s.cpage=aid,None,0
                s.reset_details()
            elif action=="portfolio":
                from .portfolio_hub import PortfolioSession
                await visit(s,PortfolioSession(s.cog,interaction),interaction,("禮品碼中心","gifts"))
                return
            elif action in {"switch","server"}:
                from .ops_hub import OpsSession
                await visit(s,OpsSession(s.cog,interaction,s.code),interaction,("禮品碼中心","gifts"))
                return
            elif action=="aprev":
                s.apage-=1
            elif action=="anext":
                s.apage+=1
            elif action=="code":
                STORE.overview(s.guild,s.aid,value,allowed)
                s.code=value
                s.reset_details()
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
                        s.reset_details()
            elif action=="health":
                from .health_hub import HealthSession
                settings = getattr(self, "from_settings", False)
                await visit(s,HealthSession(s.cog,interaction,s.aid,s.code,s.state_filter),interaction,
                            ("兌換設定","gift settings") if settings else ("禮品碼中心","gifts"),
                            return_method="settings" if settings else "show")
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
                if not self.reviewable:
                    raise RosterError("此頁沒有可人工核對的紀錄，請重新整理。")
                await interaction.response.send_modal(ReconcileModal(s,self.reviewable))
                return
            elif action=="state_filter":
                await interaction.response.send_modal(StateFilterModal(s))
                return
            elif action=="detail_search":
                await interaction.response.send_modal(DetailSearchModal(s))
                return
            elif action in {"details","diagnostics","detail_reason","detail_clear","detail_refresh","dprev","dnext","state_clear"} or action.removeprefix("detail_") in DETAIL_FILTERS and action.startswith("detail_"):
                if action in {"details","diagnostics"}:
                    s.reset_details("unheld" if action=="diagnostics" else "all")
                elif action=="detail_reason":
                    if value not in DETAIL_REASONS:
                        raise RosterError("未知原因，請重新整理。")
                    s.reason_filter=value
                    s.dpage=0
                elif action=="detail_clear":
                    if s.scoped_unknown:
                        s.state_filter,s.detail_query,s.dpage=None,"",0
                    else:
                        s.reset_details(s.filter)
                elif action=="state_clear":
                    s.state_filter=None
                    s.dpage=0
                elif action=="dprev":
                    s.dpage-=1
                elif action=="dnext":
                    s.dpage+=1
                elif action!="detail_refresh":
                    s.scoped_unknown=False
                    s.filter=action.removeprefix("detail_")
                    s.reason_filter=None
                    s.dpage=0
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
                    result=s.current(interaction)
                    if not result["auto"]:
                        await s.settings(interaction)
                        return
                    view=ConfirmDisableView(s,s.aid)
                    s.active_confirmation=view
                    embed=discord.Embed(title="確認停用自動兌換",color=COLOR,
                        description=f"聯盟：{clean(result['alliance']['name'])}\n停用後不會自動安排新兌換；尚未執行的自動工作會再次檢查設定。已送出的請求不能撤回，手動排程不一定取消。\n確認後可從聯盟設定精靈再次啟用。")
                    view.button("確認停用","disable_confirm",0,style=discord.ButtonStyle.danger)
                    view.button("取消","cancel",0)
                    await respond(interaction,embed,view)
                    return
                await s.settings(interaction)
                return
            await s.show(interaction)
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫忙碌，請重新整理。")


class ConfirmDisableView(GiftView):
    def __init__(self,session,aid):
        super().__init__(session)
        self.aid=aid
        self.finished=False

    async def action(self,interaction,action,value=None):
        s=self.session
        try:
            check_version(self.session, self)
            allowed=s.scope(interaction)
            if not full_admin(interaction) or s.aid!=self.aid or self.finished or s.active_confirmation is not self:
                raise RosterError("權限或確認畫面已變更，請重新開啟兌換設定。")
            if action not in {"cancel","disable_confirm"}:
                raise RosterError("請使用確認畫面的按鈕。")
            self.finished=True
            if action=="disable_confirm":
                STORE.set_auto(s.guild,self.aid,False,allowed)
            await s.settings(interaction)
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫忙碌，請重新整理確認設定。")


class ConfirmGiftView(GiftView):
    def __init__(self,session,mode,aid,code,fids):
        super().__init__(session)
        self.mode,self.aid,self.code,self.fids=mode,aid,code,set(fids)
        self.finished=False
        self.confirm_lock=asyncio.Lock()

    async def action(self,interaction,action,value=None):
        s=self.session
        try:
            check_version(self.session, self)
            allowed=s.scope(interaction)
            if self.finished or self.confirm_lock.locked() or s.active_confirmation is not self:
                raise RosterError("此確認畫面已處理或正在處理，請使用最新畫面。")
            async with self.confirm_lock:
                if (s.aid,s.code)!=(self.aid,self.code):
                    raise RosterError("管理範圍已改變，請重新確認。")
                if action=="home":
                    self.finished=True
                    await s.show(interaction,"已取消，本次未建立兌換工作。")
                    return
                if action!="confirm":
                    raise RosterError("請使用確認畫面的按鈕。")
                eligible=set(STORE.eligible(s.guild,self.aid,self.code,self.mode,allowed)) & self.fids
                if not eligible:
                    raise RosterError("合格成員已變更，沒有工作加入佇列。")
                # Consume before any external await. A late double click or a
                # rendering failure cannot re-submit the same confirmation.
                self.finished=True
                queued=await s.cog.add_to_validation_queue(self.code,"gift-dashboard",operation_type="dashboard_redemption",
                    alliance_id=self.aid,interaction=interaction,target_mode=self.mode,target_fids=eligible,expected_guild=s.guild)
                await s.show(interaction,f"✅ 已加入佇列，最多 {len(eligible)} 位符合條件成員。" if queued else "此聯盟及禮品碼已有排程，未重複加入。")
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫忙碌，請先重新整理確認是否入列。")


class StateFilterModal(discord.ui.Modal):
    def __init__(self,session):
        super().__init__(title="篩選州別",custom_id=PREFIX+"state:"+secrets.token_hex(8),timeout=300)
        self.session=session
        self.panel_version = panel_version(session)
        self.aid,self.code=session.aid,session.code
        self.state=discord.ui.TextInput(label="州別（留空＝全部）",placeholder="4534 或 #4534",default=str(session.state_filter) if session.state_filter is not None else None,required=False,max_length=20)
        self.add_item(self.state)

    async def on_submit(self,interaction):
        try:
            check_version(self.session, self)
            from utils.member_management_v2 import positive
            self.session.scope(interaction)
            if (self.session.aid,self.session.code)!=(self.aid,self.code):
                raise RosterError("聯盟或禮品碼已變更，請重新篩選。")
            raw=self.state.value.strip().removeprefix("#")
            self.session.state_filter=positive(raw,"州別") if raw else None
            self.session.dpage=0
            await self.session.details(interaction)
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫忙碌，請重新整理。")



class DetailSearchModal(discord.ui.Modal):
    def __init__(self,session):
        super().__init__(title="搜尋兌換成員",custom_id=PREFIX+"detail_search:"+secrets.token_hex(8),timeout=300)
        self.session=session
        self.panel_version = panel_version(session)
        self.aid,self.code=session.aid,session.code
        self.query=discord.ui.TextInput(label="暱稱、FID 或 #州別",placeholder="輸入部分暱稱、FID 或州別",default=session.detail_query or None,max_length=60,required=False)
        self.add_item(self.query)

    async def on_submit(self,interaction):
        s=self.session
        try:
            check_version(self.session, self)
            s.scope(interaction)
            if (s.aid,s.code)!=(self.aid,self.code):
                raise RosterError("聯盟或禮品碼已變更，請重新搜尋。")
            s.detail_query=self.query.value.strip()
            s.dpage=0
            await s.details(interaction)
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫忙碌，請重新整理。")


class ReconcileModal(discord.ui.Modal):
    def __init__(self,session,reviewable):
        super().__init__(title="人工核對兌換結果",custom_id=PREFIX+"reconcile:"+secrets.token_hex(8),timeout=300)
        self.session=session
        self.panel_version = panel_version(session)
        self.aid,self.code=session.aid,session.code
        self.reviewable=reviewable
        self.selection=(session.filter,session.state_filter,session.reason_filter,session.detail_query,
                        session.dpage,session.scoped_unknown)
        self.fid=discord.ui.TextInput(label="本頁待確認成員 FID",placeholder="請對照遊戲本人帳號",max_length=24)
        self.result=discord.ui.TextInput(label="已確認遊戲結果後，輸入確認已領或確認未領",placeholder="不確定時請取消，勿猜測。",max_length=10)
        self.add_item(self.fid)
        self.add_item(self.result)

    async def on_submit(self,interaction):
        s=self.session
        try:
            check_version(self.session, self)
            allowed=s.scope(interaction)
            if not full_admin(interaction) or (s.aid,s.code)!=(self.aid,self.code):
                raise RosterError("權限或選定範圍已改變，請重新開始。")
            from utils.member_management_v2 import positive
            from utils.durable_redemption import reconcile_unknown
            fid=positive(self.fid.value,"FID")
            outcome=self.result.value.strip()
            if outcome not in {"確認已領","確認未領"}:
                raise RosterError("請先在遊戲確認，再輸入完整確認文字。")
            if self.selection != (s.filter,s.state_filter,s.reason_filter,s.detail_query,s.dpage,s.scoped_unknown):
                raise RosterError("篩選範圍已變更，請從最新面板重新操作。")
            current=OperationsHomeStore(STORE).unknown_details(s.guild,self.aid,self.code,allowed)
            visible=select_rows(current["details"],s.filter,s.state_filter,s.detail_query)
            if not current["listed"] or not any(
                    row["fid"] == fid and (fid,row["state"]) in self.reviewable
                    and (s.reason_filter is None or reason_key(row)==s.reason_filter)
                    for row in visible):
                raise RosterError("這個 FID 已不在目前可核對的範圍，請重新整理。")
            reconcile_unknown(STORE,s.guild,self.aid,self.code,fid,interaction.user.id,outcome=="確認已領",allowed)
            await notice(interaction,"已保留人工核對紀錄。"+("已標記已領，不再送出。" if outcome=="確認已領" else "已解除保護，可由暫時失敗重試或下一次自動補兌換處理。此操作本身不送出請求。"))
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫忙碌，請稍後再試。")


class AddCodeModal(discord.ui.Modal):
    def __init__(self,session):
        super().__init__(title="新增共用禮品碼",custom_id=PREFIX+"add:"+secrets.token_hex(8),timeout=300)
        self.session=session
        self.panel_version = panel_version(session)
        self.aid=session.aid
        self.code=discord.ui.TextInput(label="禮品碼",placeholder="驗證後依已啟用的聯盟自動兌換",min_length=4,max_length=40)
        self.add_item(self.code)

    async def on_submit(self,interaction):
        s=self.session
        try:
            check_version(self.session, self)
            allowed=s.scope(interaction)
            if s.aid != self.aid:
                raise RosterError("聯盟已切換，請重新開啟新增禮品碼。")
            STORE.roster.members(s.guild,self.aid,allowed)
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
