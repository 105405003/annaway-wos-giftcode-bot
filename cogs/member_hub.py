"""Mobile-first, ephemeral Discord roster management hub."""
import logging
import sqlite3
import secrets
from contextlib import closing
from collections import Counter

import discord
from utils.panel_navigation import check_current, check_destination, visit, return_button, resume, check_version, panel_version

from utils.member_management_v2 import MemberStore, RosterError, filtered_members, page_slice, state_valid
from utils.permissions import has_annaway_role, has_admin_role
from utils.player_portal import PlayerStore
from utils.discord_panel import defer_private, render_private, fit_text, visible_lines

log = logging.getLogger(__name__)
PREFIX = "annaway_member:"
COLOR = 0x416C87
MEMBER_PAGE_SIZE = 8
STORE = MemberStore()


def auto_status(aid):
    try:
        with closing(sqlite3.connect("file:db/giftcode.sqlite?mode=ro", uri=True, timeout=2)) as conn:
            row = conn.execute("SELECT status FROM giftcodecontrol WHERE alliance_id=?", (aid,)).fetchone()
            return "已啟用" if row and row[0] == 1 else "未啟用"
    except sqlite3.Error:
        return "無法讀取"


def clean(value, limit=80):
    return fit_text(discord.utils.escape_mentions(discord.utils.escape_markdown(str(value or "未填").replace("\n", " "))), limit)


def directory_matches(guild, alliances, query):
    """Search a single read transaction, never fetching out-of-scope accounts."""
    rows = []
    with STORE.connect() as db:
        for start in range(0, len(alliances), 250):
            aids = [a["alliance_id"] for a in alliances[start:start + 250]]
            placeholders = ",".join("?" for _ in aids)
            scoped = db.execute(
                "SELECT u.fid, u.nickname, u.kid, a.alliance_id AS aid, a.name AS team "
                "FROM users u JOIN roster_alliances.alliance_list a "
                "ON u.alliance = CAST(a.alliance_id AS TEXT) "
                f"WHERE a.discord_server_id=? AND a.alliance_id IN ({placeholders})",
                (guild, *aids),
            )
            rows.extend(filtered_members(scoped, query))
    needle = query.casefold()
    def rank(row):
        name = str(row["nickname"] or "").casefold()
        return (str(row["fid"]) != needle, name != needle, name,
                str(row["team"] or "").casefold(), row["aid"], row["fid"])
    return sorted(rows, key=rank)


def registration_notice(outcome):
    return {
        "created":"✅ 成員已登記。",
        "updated":"✅ 已更新既有成員，FID 與兌換歷史保留。",
        "moved":"✅ 已自動轉移至目標聯盟，並更新州別；兌換歷史保留。",
        "pending":"🕒 此 FID 已有登記；申請等待管理員審核。審核前不變更既有資料。",
        "already_pending":"🕒 此 FID 已有待審核申請，未新增重複申請。請聯絡管理員。",
    }[outcome]


async def notice(interaction, text):
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


def permission_scope(interaction, owner=None, guild=None):
    """Return current allowed IDs (None = all in current guild); deny stale/cross-guild sessions."""
    if interaction.guild_id is None or (guild is not None and interaction.guild_id != guild):
        raise RosterError("請在原本的伺服器使用此功能。")
    if owner is not None and interaction.user.id != owner:
        raise RosterError("請使用 /members 開啟自己的成員中心。")
    with closing(sqlite3.connect("file:db/settings.sqlite?mode=ro", uri=True, timeout=2)) as conn:
        row = conn.execute("SELECT is_initial FROM admin WHERE id=?", (interaction.user.id,)).fetchone()
        if has_admin_role(interaction.user) or (row and row[0] == 1):
            return None
        if not has_annaway_role(interaction.user):
            raise RosterError("需要 Annaway 管理員或 Manager 權限。")
        restricted = conn.execute("SELECT alliances_id FROM adminserver WHERE admin=?", (interaction.user.id,)).fetchall()
        return {int(r[0]) for r in restricted} if restricted else None


class HubSession:
    def __init__(self, interaction):
        self.owner = interaction.user.id
        self.guild = interaction.guild_id
        self.aid = None
        self.page = 0
        self.alliance_page = 0
        self.query = ""
        self.missing = False
        self.selected = None
        self.lang = "zh"
        self.directory = ""
        self.directory_page = 0

    def t(self, zh, en):
        return en if self.lang == "en" else zh

    def show_matches(self, view, alliances):
        t = self.t
        rows = directory_matches(self.guild, alliances, self.directory)
        page, self.directory_page, pages = page_slice(rows, self.directory_page, MEMBER_PAGE_SIZE)
        count = len(rows)
        query = clean(self.directory, 60)
        embed = discord.Embed(title=t("跨聯盟搜尋", "Find a member"), color=COLOR,
            description=t(f"搜尋「{query}」 · **{count}** 筆\n僅搜尋可管理的 {len(alliances)} 個聯盟。",
                          f"“{query}” · **{count}** matches\nOnly your {len(alliances)} managed alliances."))
        if page:
            lines, options = [], []
            for r in page:
                token = secrets.token_hex(8)
                view.matches[token] = (r["aid"], r["fid"])
                state = f"#{r['kid']}" if state_valid(r["kid"]) else t("待補州別", "State missing")
                label = r["nickname"] or t("未填暱稱", "Unnamed")
                team = r["team"] or t("未命名", "Unnamed")
                lines.append(f"**{clean(label, 34)}** · {clean(team, 22)}\nFID `{r['fid']}` · {state}")
                options.append(discord.SelectOption(
                    label=fit_text(f"{team} · {label}".replace("\n", " ").replace("\r", " "), 96),
                    value=token, description=f"FID {r['fid']} · {state}"))
            embed.add_field(name=t("核對聯盟與 FID 後選擇成員", "Check alliance and FID before choosing"),
                            value=visible_lines(lines), inline=False)
            view.select(t("在聯盟名單中開啟", "Open in alliance roster"), options, "match")
            if pages > 1:
                view.button(t("上一頁", "Prev"), "dprev", row=1, disabled=self.directory_page == 0)
                view.button(t("下一頁", "Next"), "dnext", row=1, disabled=self.directory_page + 1 == pages)
            embed.set_footer(text=t(f"第 {self.directory_page+1}/{pages} 頁 · 依登記資料",
                                    f"Page {self.directory_page+1}/{pages} · Local records"))
        else:
            embed.description += t("\n找不到符合的成員。請改用完整 FID、部分暱稱或 #州別。",
                                   "\nNo matches. Try the full FID, part of a name or #state.")
        view.button(t("修改搜尋", "Edit search"), "find", row=2, style=discord.ButtonStyle.primary)
        view.button(t("選擇聯盟", "Alliances"), "switch", row=2)
        return embed

    def scope(self, interaction):
        check_current(self)
        return permission_scope(interaction, self.owner, self.guild)

    async def requests(self, interaction):
        await RequestView(self).show(interaction)

    async def restore_requests(self, interaction):
        view = RequestView(self)
        view.page, view.selected = self.last_request
        await view.show(interaction)

    async def show(self, interaction, status=None, *, match=None):
        t = self.t
        allowed = self.scope(interaction)
        await defer_private(interaction)
        if self.scope(interaction) != allowed:
            raise RosterError("管理權限已變更，請重新開啟成員中心。")
        alliances = STORE.alliances_for(self.guild, allowed)
        available = {a["alliance_id"] for a in alliances}
        check_destination(self, self.aid, available)
        if self.aid not in available:
            self.aid = None
            self.selected = None
        if not alliances:
            self.directory = ""
        matched_roster = None
        if match is not None:
            aid, fid = match
            current = STORE.members(self.guild, aid, allowed) if aid in available else None
            # A transfer or rename after rendering must never redirect the
            # administrator to a different team or another search result.
            if current and self.directory and any(r["fid"] == fid for r in filtered_members(current[1], self.directory)):
                matched_roster = current
                self.aid, self.selected = aid, fid
            else:
                status = t("名單已變更，請重新選擇。", "The roster changed. Select again.")
        if self.aid is None and len(alliances) == 1 and not self.directory:
            self.aid = alliances[0]["alliance_id"]
        view = HubView(self)
        if self.aid is None and self.directory:
            embed = self.show_matches(view, alliances)
            if status:
                embed.description += "\n" + status
            view.button(t("重新整理", "Refresh"), "refresh", row=4)
            if not return_button(self, view, 4):
                view.button(t("返回設定", "Settings"), "back", row=4)
            await render_private(interaction, embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
            return
        pending_count = len(STORE.pending_requests(self.guild, allowed))
        try:
            pending_count += len(PlayerStore(roster=STORE).review_rows(self.guild,allowed))
        except sqlite3.Error:
            pass # Existing move-review hub stays available if player metadata cannot be read.
        if self.aid is None:
            embed = discord.Embed(title=t("成員中心", "Members"), description=(
                t("選擇聯盟查看名單，或直接跨聯盟搜尋暱稱、FID、#州別。",
                  "Choose an alliance or search all managed rosters by name, FID or #state.") if alliances else
                t("此伺服器沒有你可管理的聯盟。請先建立聯盟或向管理員確認權限。",
                  "No managed alliances. Create one or check your access.")), color=COLOR)
            page, self.alliance_page, pages = page_slice(alliances, self.alliance_page, 25)
            if page:
                view.select(t("選擇聯盟", "Choose alliance"), [discord.SelectOption(label=str(a["name"] or t("未命名", "Unnamed"))[:100], value=str(a["alliance_id"])) for a in page], "alliance")
                if pages > 1:
                    view.button(t("上一頁", "Prev"), "aprev", row=1, disabled=self.alliance_page == 0)
                    view.button(t("下一頁", "Next"), "anext", row=1, disabled=self.alliance_page + 1 == pages)
                view.button(t("跨聯盟搜尋", "Find a member"), "find", row=2, style=discord.ButtonStyle.primary)
                embed.set_footer(text=t(f"聯盟 {len(alliances)} 個 · {self.alliance_page + 1}/{pages} 頁",
                                        f"{len(alliances)} alliances · Page {self.alliance_page + 1}/{pages}"))
            view.button(t(f"審核中心 ({pending_count})", f"Reviews ({pending_count})"), "requests", row=3, style=discord.ButtonStyle.primary if pending_count else discord.ButtonStyle.secondary)
            view.button(t("異動紀錄", "History"),"history",row=3)
        else:
            alliance, rows = matched_roster or STORE.members(self.guild, self.aid, allowed)
            missing = sum(not state_valid(r["kid"]) for r in rows)
            matched = filtered_members(rows, self.query, self.missing)
            if self.selected is not None:
                for pos, row in enumerate(matched):
                    if row["fid"] == self.selected:
                        self.page = pos // MEMBER_PAGE_SIZE
                        break
            page, self.page, pages = page_slice(matched, self.page, MEMBER_PAGE_SIZE)
            selected = next((r for r in page if r["fid"] == self.selected), None)
            if selected is None:
                self.selected = None
            embed = discord.Embed(title=f"{clean(alliance['name'])}｜" + t("成員中心", "Members"),
                                  description=t(f"**{len(rows)}** 位成員 · **{len(rows)-missing}** 已填州別 · **{missing}** 待補州別",
                                                f"**{len(rows)}** members · **{len(rows)-missing}** with state · **{missing}** missing"), color=COLOR)
            states = Counter(str(int(r["kid"])) for r in rows if state_valid(r["kid"]))
            state_text = " · ".join(f"#{state}: {count}" for state, count in states.most_common(6)) or t("尚無已填州別", "No states recorded")
            if len(states) > 6:
                state_text += t(f" · 另有 {len(states)-6} 州", f" · {len(states)-6} more")
            default_state = STORE.alliance_default_state(self.guild, self.aid, allowed)
            if default_state is not None:
                state_text += t(f"\n聯盟參考州別：#{default_state}（成員以個別州別為準）",
                                f"\nAlliance reference #{default_state} · Individual states take priority")
            embed.add_field(name=t("州別分布", "States"), value=state_text[:1024], inline=False)
            auto = auto_status(self.aid)
            embed.add_field(name=t("自動禮品碼兌換", "Auto redemption"), value=t(auto, {"已啟用":"Enabled","未啟用":"Disabled"}.get(auto,"Unavailable")), inline=False)
            if missing:
                embed.add_field(name=t("需要處理", "Action needed"), value=t("選取成員後點「編輯成員」補登州別，才能自動兌換。", "Select a member and choose Edit to add the state required for auto redemption."), inline=False)
            filters = (t("待補州別", "Missing states") if self.missing else t("全部成員", "All members")) + (" · " + t("搜尋：","Search · ") + clean(self.query, 40) if self.query else "")
            if page:
                lines = []
                options = []
                for r in page:
                    state = f"#{r['kid']}" if state_valid(r["kid"]) else t("待補州別", "Missing state")
                    lines.append(f"{'▸ ' if self.selected == r['fid'] else ''}**{clean(r['nickname'], 48)}** · {state}\nFID `{r['fid']}`")
                    options.append(discord.SelectOption(label=str(r["nickname"] or "未填暱稱")[:80].replace("\n", " "), value=str(r["fid"]), description=f"{state} · FID {r['fid']}"[:100], default=r["fid"] == self.selected))
                embed.add_field(name=filters, value=visible_lines(lines), inline=False)
                view.select(t("選擇一位成員", "Select a member"), options, "member", row=2)
            else:
                if self.missing and not missing:
                    empty = t("沒有待補州別的成員。", "No members with missing states.")
                elif self.query:
                    empty = t("沒有符合的成員。請修改搜尋或清除篩選。", "No matches. Edit your search or clear filters.")
                else:
                    empty = t("尚無成員。點「新增／登記」建立第一筆資料。", "No members yet. Choose Add to register the first member.")
                embed.add_field(name=filters, value=empty, inline=False)
            embed.set_footer(text=t(f"{len(matched)} 筆 · {self.page+1}/{pages} 頁 · 依登記資料，非即時查詢 · 逾時請 /members",
                                    f"{len(matched)} members · Page {self.page+1}/{pages} · Local records · Reopen with /members"))
            if selected:
                state = selected["kid"] if state_valid(selected["kid"]) else t("待補", "missing")
                level = selected["furnace_lv"] or t("未知", "unknown")
                embed.add_field(name=t("目前選取", "Selected"), value=f"{clean(selected['nickname'])} · `{selected['fid']}`\n" +
                                t(f"州別：{state} · 熔爐原始等級：{level}", f"State {state} · Furnace level {level}"), inline=False)
            # Global actions first; filters precede the member selector;
            # selection-dependent operations are visually separate.
            view.button(t("新增／登記", "Add"), "add", row=0, style=discord.ButtonStyle.success)
            view.button(t(f"審核中心 ({pending_count})", f"Reviews ({pending_count})"), "requests", row=0, style=discord.ButtonStyle.primary if pending_count else discord.ButtonStyle.secondary)
            if len(alliances) > 1:
                view.button(t("切換聯盟", "Switch"), "switch", row=0)
            view.button(t("異動紀錄", "History"),"history",row=0)
            view.button(t("搜尋", "Search"), "search", row=1)
            view.button(t("全部成員", "All") if self.missing else t(f"待補州別 ({missing})", f"Missing ({missing})"), "filter", row=1,
                        style=discord.ButtonStyle.primary if self.missing else discord.ButtonStyle.secondary)
            if self.query or self.missing:
                view.button(t("清除篩選", "Clear"), "clear", row=1)
            if self.directory:
                view.button(t("返回搜尋", "Results"), "results", row=1)
            if selected:
                view.button(t("編輯成員", "Edit"), "edit", row=3)
                if len(alliances) > 1:
                    view.button(t("轉移成員", "Transfer"), "transfer", row=3)
                view.button(t("移除", "Remove"), "remove", row=3, style=discord.ButtonStyle.danger)
            if pages > 1:
                view.button(t("上一頁", "Prev"), "prev", row=4, disabled=self.page == 0)
                view.button(t("下一頁", "Next"), "next", row=4, disabled=self.page + 1 == pages)
        view.button(t("重新整理", "Refresh"), "refresh", row=4)
        if not return_button(self, view, 4):
            view.button("返回設定", "back", row=4)
        if status:
            embed.description = (embed.description or "") + "\n\n" + status
        # Bind to the rendered selection after page clamping. A failed update
        # can leave this view visible while the session points at another FID.
        view.rendered_target = (self.aid, self.selected)
        await render_private(interaction, embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())

    def check_target(self, target):
        if target != (self.aid, self.selected):
            raise RosterError(self.t("聯盟或成員選取已變更，請重新整理並確認對象。",
                                     "Selection changed. Refresh and confirm the member."))

    def current(self, interaction):
        allowed = self.scope(interaction)
        _, rows = STORE.members(self.guild, self.aid, allowed)
        selected = next((r for r in rows if r["fid"] == self.selected), None)
        if selected is None:
            raise RosterError("請先選擇一位仍在此聯盟的成員。")
        return selected


class HubView(discord.ui.View):
    def __init__(self, session):
        super().__init__(timeout=600)
        self.session = session
        self.matches = {}
        self.rendered_target = None

    def button(self, label, action, row, disabled=False, style=discord.ButtonStyle.secondary):
        btn = discord.ui.Button(label=label, custom_id=PREFIX+action, row=row, disabled=disabled, style=style)
        async def callback(interaction):
            await self.action(interaction, action)
        btn.callback = callback
        self.add_item(btn)

    def select(self, placeholder, options, action, row=0):
        menu = discord.ui.Select(placeholder=placeholder, options=options, custom_id=PREFIX+action, row=row)
        async def callback(interaction):
            await self.action(interaction, action, menu.values[0])
        menu.callback = callback
        self.add_item(menu)

    async def interaction_check(self, interaction):
        try:
            check_version(self.session, self)
            self.session.scope(interaction)
            return True
        except (RosterError, sqlite3.Error) as exc:
            await notice(interaction, str(exc) if isinstance(exc, RosterError) else "資料庫暫時無法讀取，請稍後重試。")
            return False

    async def on_error(self, interaction, error, item):
        log.exception("Member hub interaction failed", exc_info=error)
        await notice(interaction, "操作未能完成，請重新開啟 /members 確認資料。")

    async def action(self, interaction, action, value=None):
        s = self.session
        try:
            check_version(self.session, self)
            allowed = s.scope(interaction)
            if action == "resume":
                await resume(s, interaction)
                return
            if action == "back":
                await interaction.client.get_cog("Alliance")._show_settings_menu(interaction, from_button=True)
                return
            if action in {"add", "edit", "remove", "transfer"} and self.rendered_target is not None:
                s.check_target(self.rendered_target)
            if action == "match":
                if value not in self.matches or not s.directory or s.aid is not None:
                    raise RosterError(s.t("請從最新搜尋結果重新選擇。", "Select again from the latest results."))
                await s.show(interaction, match=self.matches[value])
                return
            if action in {"dprev", "dnext"}:
                s.directory_page += 1 if action == "dnext" else -1
            elif action in {"alliance", "switch", "results"}:
                if action == "alliance":
                    aid = int(value)
                    if aid not in {a["alliance_id"] for a in STORE.alliances_for(s.guild, allowed)}:
                        raise RosterError("聯盟已不在可管理範圍。")
                    s.aid = aid
                else:
                    s.aid = None
                if action != "results":
                    s.directory, s.directory_page = "", 0
                s.page = 0
                s.query = ""
                s.missing = False
                s.selected = None
            elif action == "member":
                s.selected = int(value)
                s.current(interaction)
            elif action == "prev":
                s.page -= 1
                s.selected = None
            elif action == "next":
                s.page += 1
                s.selected = None
            elif action == "aprev":
                s.alliance_page -= 1
            elif action == "anext":
                s.alliance_page += 1
            elif action == "filter":
                s.missing = not s.missing
                s.page = 0
                s.selected = None
            elif action == "clear":
                s.missing, s.query, s.page, s.selected = False, "", 0, None
            elif action == "history":
                from .member_history_hub import AuditSession
                await visit(s, AuditSession(interaction, s.aid), interaction, ("成員中心", "members"))
                return
            elif action == "requests":
                await RequestView(s).show(interaction)
                return
            elif action in {"add", "edit", "search", "find", "remove"}:
                selected = s.current(interaction) if action in {"edit", "remove"} else None
                await interaction.response.send_modal(HubModal(s, action, selected))
                return
            elif action == "transfer":
                selected = s.current(interaction)
                await TransferView(s, selected, s.aid).show(interaction)
                return
            await s.show(interaction)
        except (RosterError, sqlite3.Error) as exc:
            await notice(interaction, str(exc) if isinstance(exc, RosterError) else "資料庫暫時無法讀取，請稍後重試。")


class HubModal(discord.ui.Modal):
    def __init__(self, session, action, member=None):
        title = {"add":"新增／登記成員", "edit":"編輯成員", "search":session.t("搜尋成員", "Search roster"),
                 "find":session.t("跨聯盟搜尋", "Find a member"), "remove":"確認移除成員"}[action]
        super().__init__(title=title, custom_id=PREFIX+"modal:"+action+":"+secrets.token_hex(8), timeout=300)
        self.session, self.action, self.member, self.aid = session, action, member, session.aid
        self.panel_version = panel_version(session)
        self.rendered_target = (self.aid, member["fid"] if member is not None else session.selected)
        if action in {"search", "find"}:
            query = session.directory if action == "find" else session.query
            self.query = discord.ui.TextInput(label=session.t("暱稱、FID 或 #州別", "Name, FID or #state"),
                                              placeholder="Anna / 123456789 / #4534",
                                              default=query or None, required=action == "find", max_length=80)
            self.add_item(self.query)
        elif action == "remove":
            self.confirm = discord.ui.TextInput(label=f"輸入 FID {member['fid']} 確認移除", max_length=19)
            self.add_item(self.confirm)
        else:
            if action == "add":
                self.fid = discord.ui.TextInput(label="FID（玩家 ID）", max_length=19)
                self.add_item(self.fid)
            self.name = discord.ui.TextInput(label="遊戲暱稱", default=str(member["nickname"] or "")[:80] if member else None, max_length=80)
            self.state = discord.ui.TextInput(label="當前州別（請確認）", placeholder="例如 4534", default=str(member["kid"]) if member and state_valid(member["kid"]) else None, max_length=19)
            self.furnace = discord.ui.TextInput(label="熔爐原始等級（選填）", required=False, placeholder="不填則保留，新增預設未知", max_length=3)
            for item in (self.name, self.state, self.furnace):
                self.add_item(item)

    async def on_submit(self, interaction):
        s = self.session
        try:
            check_version(self.session, self)
            allowed = s.scope(interaction)
            if s.aid != self.aid:
                raise RosterError("聯盟畫面已切換，請重新選擇成員。")
            if self.action in {"add","edit","remove"}:
                s.check_target(self.rendered_target)
            if self.action == "find":
                query = self.query.value.strip()
                if not query or s.aid is not None:
                    raise RosterError(s.t("請輸入暱稱、FID 或 #州別。", "Enter a name, FID or #state."))
                s.directory, s.directory_page = query, 0
                status = None
            elif self.action == "search":
                s.query, s.page, s.selected = self.query.value.strip(), 0, None
                status = None
            elif self.action == "add":
                outcome = STORE.register(s.guild, self.aid, self.fid.value, self.name.value, self.state.value,
                                         self.furnace.value, actor=interaction.user.id, admin=True, allowed=allowed)
                s.selected = int(self.fid.value) if outcome in {"created","updated","moved"} else None
                s.query, s.missing = "", False
                s.page = 0
                status = registration_notice(outcome)
            elif self.action == "edit":
                STORE.edit(s.guild, self.aid, self.member["fid"], self.name.value, self.state.value, self.furnace.value, allowed, expected=self.member, actor=interaction.user.id)
                status = "✅ 成員資料已更新。"
            else:
                STORE.remove(s.guild, self.aid, self.member["fid"], self.confirm.value, allowed, actor=interaction.user.id, expected=self.member)
                s.selected = None
                status = "✅ 已從聯盟名單移除；兌換歷史保留。"
            # A committed mutation must not be replayed if the reply fails.
            self.replaced = True
            await s.show(interaction, status)
        except (RosterError, sqlite3.Error) as exc:
            await notice(interaction, str(exc) if isinstance(exc, RosterError) else "資料庫暫時無法寫入，請重新整理確認。")

    async def on_error(self, interaction, error):
        log.exception("Member modal failed", exc_info=error)
        await notice(interaction, "操作未能完成，請重新整理確認資料。")


class RequestView(HubView):
    bind_target = True

    def __init__(self, session):
        super().__init__(session)
        self.page, self.selected = 0, None

    async def show(self, interaction, status=None):
        allowed = self.session.scope(interaction)
        rows = STORE.pending_requests(self.session.guild, allowed)
        page, self.page, pages = page_slice(rows, self.page, 8)
        selected = next((r for r in page if r["id"] == self.selected), None)
        if selected is None:
            self.selected = None
        self.clear_items()
        def needs_approval(row):
            return any(row[side + "_by"] is None for side in row["sides"])

        pending = sum(needs_approval(r) for r in rows)
        embed = discord.Embed(title="登記／移轉審核",
                              description=f"未結案 {len(rows)} 筆 · 需我方核准 {pending} 筆 · 等待對方 {len(rows)-pending} 筆。\n跨伺服器需原聯盟及新聯盟雙方核准。",
                              color=COLOR)
        if status:
            embed.description += "\n" + status
        if page:
            lines = []
            options = []
            for r in page:
                side = "／".join("原聯盟" if x=="source" else "新聯盟" for x in r["sides"])
                lines.append(f"**{clean(r['nickname'],40)}** · FID `{r['fid']}` · #{r['kid']}\n{side} · 原方 {'✓' if r['source_by'] else '待審'}／新方 {'✓' if r['target_by'] else '待審'}")
                options.append(discord.SelectOption(label=f"{str(r['nickname'])[:60]} · {r['fid']}"[:100],value=str(r["id"]),default=self.selected==r["id"]))
            embed.add_field(name="申請資料（由登記者提供）",value=visible_lines(lines),inline=False)
            self.select("選擇申請",options,"request")
        else:
            embed.add_field(name="待審核",value="目前沒有待審核申請。",inline=False)
        if selected:
            hint = "請核對遊戲資料後審核。" if needs_approval(selected) else "我方已核准，等待對方審核。"
            embed.add_field(name="已選取",value=f"FID `{selected['fid']}` · #{selected['kid']}\n{hint}",inline=False)
        self.button("核准", "approve", row=1, disabled=selected is None or not needs_approval(selected),style=discord.ButtonStyle.success)
        self.button("拒絕", "reject", row=1, disabled=selected is None,style=discord.ButtonStyle.danger)
        self.button("上一頁","rp",row=2,disabled=self.page==0)
        self.button("下一頁","rn",row=2,disabled=self.page+1==pages)
        self.button("返回成員中心","return",row=2)
        return_button(self.session, self, 2)
        try:
            player_count=len(PlayerStore(roster=STORE).review_rows(self.session.guild,allowed))
        except sqlite3.Error:
            player_count=0
        self.button(f"玩家身分審核 ({player_count})","player_review",row=3,
                    style=discord.ButtonStyle.primary if player_count else discord.ButtonStyle.secondary)
        await render_private(interaction,embed=embed,view=self,allowed_mentions=discord.AllowedMentions.none())

    async def action(self, interaction, action, value=None):
        try:
            check_version(self.session, self)
            allowed = self.session.scope(interaction)
            # Never reuse a view for a different selected application. An
            # already dispatched callback must retain its original target.
            fresh = RequestView(self.session)
            fresh.page, fresh.selected = self.page, self.selected
            status=None
            if action == "resume":
                await resume(self.session, interaction)
                return
            if action == "return":
                self.replaced = True
                await self.session.show(interaction)
                return
            if action == "player_review":
                from .player_hub import Session
                self.session.last_request = (self.page, self.selected)
                await visit(self.session, Session(interaction, admin=True), interaction,
                            ("移轉審核", "transfers"), return_method="restore_requests")
                self.replaced = True
                return
            if action == "request":
                fresh.selected=int(value)
            elif action in {"approve","reject"}:
                if fresh.selected is None:
                    raise RosterError("請先選擇申請。")
                result=STORE.review_request(self.session.guild,fresh.selected,actor=interaction.user.id,
                                            allowed=allowed,approve=action=="approve")
                status={"approved":"✅ 已完成登記／移轉。", "rejected":"已拒絕，原有資料不變。",
                        "waiting":"已核准此方，等待另一方審核。", "stale":"資料已經變更，請重新登記。"}[result]
                fresh.selected=None
            elif action=="rp":
                fresh.page-=1
                fresh.selected=None
            elif action=="rn":
                fresh.page+=1
                fresh.selected=None
            self.replaced = True
            await fresh.show(interaction,status)
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫忙碌，請重新整理。")


class TransferView(HubView):
    bind_target = True

    def __init__(self, session, member, source):
        super().__init__(session)
        self.member, self.source = member, source
        self.target = None
        self.page = 0

    async def show(self, interaction):
        allowed = self.session.scope(interaction)
        alliances = STORE.alliances_for(self.session.guild, allowed)
        if self.source not in {a["alliance_id"] for a in alliances}:
            raise RosterError("已無權管理原聯盟。")
        targets = [a for a in alliances if a["alliance_id"] != self.source]
        self.clear_items()
        page, self.page, pages = page_slice(targets, self.page, 25)
        if self.target not in {a["alliance_id"] for a in targets}:
            self.target = None
        if page:
            self.select("選擇目標聯盟", [discord.SelectOption(label=str(a["name"] or "未命名")[:100], value=str(a["alliance_id"]), default=a["alliance_id"]==self.target) for a in page], "target")
            self.button("上一頁", "tp", row=1, disabled=self.page==0)
            self.button("下一頁", "tn", row=1, disabled=self.page+1==pages)
        target_name = next((clean(a["name"]) for a in targets if a["alliance_id"]==self.target), "尚未選擇")
        embed = discord.Embed(title="轉移成員", description=f"**{clean(self.member['nickname'])}** · FID `{self.member['fid']}`\n目標：{target_name}\n州別及既有兌換歷史不會被修改。", color=COLOR)
        self.button("確認轉移", "confirm", row=2, disabled=self.target is None, style=discord.ButtonStyle.success)
        self.button("取消", "cancel", row=2)
        await render_private(interaction,embed=embed,view=self,allowed_mentions=discord.AllowedMentions.none())

    async def action(self, interaction, action, value=None):
        try:
            check_version(self.session, self)
            allowed = self.session.scope(interaction)
            if action != "cancel":
                self.session.check_target((self.source, self.member["fid"]))
            if action == "cancel":
                self.replaced = True
                await self.session.show(interaction)
            elif action == "confirm":
                if self.target is None:
                    raise RosterError("請先選擇目標聯盟。")
                STORE.transfer(self.session.guild, self.source, self.target, self.member["fid"], allowed, actor=interaction.user.id, expected=self.member)
                self.replaced = True
                self.session.selected = None
                await self.session.show(interaction, "✅ 成員已轉移。")
            else:
                fresh = TransferView(self.session, self.member, self.source)
                fresh.page = self.page
                if action == "target":
                    fresh.target = int(value)
                elif action == "tp":
                    fresh.page -= 1
                elif action == "tn":
                    fresh.page += 1
                self.replaced = True
                await fresh.show(interaction)
        except (RosterError, sqlite3.Error) as exc:
            await notice(interaction, str(exc) if isinstance(exc, RosterError) else "資料庫暫時無法寫入，請重新整理確認。")


async def open_member_hub(interaction):
    try:
        await HubSession(interaction).show(interaction)
    except (RosterError, sqlite3.Error) as exc:
        await notice(interaction, str(exc) if isinstance(exc, RosterError) else "資料庫暫時無法讀取，請稍後重試。")
