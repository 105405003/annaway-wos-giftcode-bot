"""Private, read-only operations landing page with scoped drill-downs."""
import asyncio
from datetime import datetime
import logging
import secrets
import sqlite3

import discord

from .member_hub import COLOR, HubSession, clean, notice, permission_scope
from utils.discord_panel import TZ, defer_private, render_private, fit_text
from utils.member_management_v2 import RosterError, page_slice
from utils.operations_home import OperationsHomeStore
from utils.panel_navigation import Navigation, check_current, visit
from utils.portfolio_dashboard import technical_actions
from utils.system_monitor import runtime_state

HOME_VERSION = "20.2.1"
STORE = OperationsHomeStore()
LOG = logging.getLogger(__name__)
PREFIX = "annaway_home:"
WARNING = 0xC07A31
LISTS = {
    "unknown": ("送出結果不明", "Unknown outcomes"),
    "missing": ("待補州別", "Missing states"),
}
HOME = ("營運首頁", "home")


class HomeSession:
    def __init__(self, cog, interaction):
        self.cog = cog
        self.owner, self.guild = interaction.user.id, interaction.guild_id
        self.lang = "zh"
        self.section, self.page = "home", 0
        self.revision = 0
        self.lock = asyncio.Lock()
        self.navigation = Navigation(self)

    def t(self, zh, en):
        return en if self.lang == "en" else zh

    def scope(self, interaction):
        return permission_scope(interaction, self.owner, self.guild)

    async def read(self, interaction):
        allowed = self.scope(interaction)
        await defer_private(interaction)
        data = await asyncio.to_thread(STORE.collect, self.guild, allowed)
        if self.scope(interaction) != allowed:
            raise RosterError(self.t("管理權限已變更，請重新開啟 /operations。",
                                     "Your access changed. Reopen /operations."))
        return data

    async def show(self, interaction, *, data=None, message=None):
        check_current(self)
        if data is None:
            data = await self.read(interaction)
        if not data["scope"]:
            self.section, self.page = "home", 0
        view = HomeView(self, self.revision + 1)
        if self.section == "home":
            embed = self.overview(data, view)
        else:
            embed = self.listing(data, view)
        if message:
            embed.description = message + "\n" + embed.description
        stamp = datetime.fromtimestamp(data["now"], TZ).strftime("%m/%d %H:%M")
        embed.set_footer(text=self.t(f"v{HOME_VERSION} · 台灣 {stamp} · 逾時重開 /operations",
                                     f"v{HOME_VERSION} · {stamp} Taipei · Reopen /operations"))
        view.button(self.t("重新整理", "Refresh"), "refresh", 4)
        view.button("中文" if self.lang == "en" else "EN", "language", 4)
        if self.section == "home":
            view.button(self.t("設定", "Settings"), "settings", 4)
        else:
            view.button(self.t("返回營運首頁", "Back to home"), "home", 4)
        await render_private(interaction, embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        self.revision = view.revision

    def overview(self, data, view):
        t = self.t
        n = len(data["scope"])
        embed = discord.Embed(title=t("營運首頁", "Operations home"), color=COLOR,
                              description=t(f"管理 **{n}** 個聯盟 · **{data['members']}** 位成員",
                                            f"**{n}** managed alliances · **{data['members']}** current members"))
        if not n:
            embed.description = t("目前沒有可管理的聯盟。請從設定建立聯盟，或請管理員確認你的管理範圍。",
                                  "No alliances in scope. Create one in Settings or ask an admin to check your access.")
            return embed

        queue = data["queue"]
        counts = queue["counts"]
        tasks = []
        warnings = []
        unknown = data["unknown"]
        if unknown:
            warnings.append(t(f"**{unknown}** 筆送出結果不明，請先向玩家核對，勿重送。",
                              f"**{unknown}** unknown outcomes. Verify with players before taking action. Do not resend."))
            tasks.append(("unknown", t(f"核對送出結果 · {unknown} 筆", f"Review unknown outcomes · {unknown}")))
        if unknown is None:
            warnings.append(t("無法讀取送出紀錄，請檢查系統監控。", "Claim records unavailable. Check Monitor."))
        if not queue["available"]:
            warnings.append(t("無法讀取任務佇列。", "Job queue unavailable."))
        elif queue["unreadable"]:
            warnings.append(t(f"有 {queue['unreadable']} 筆工作內容無法讀取。", f"{queue['unreadable']} unreadable jobs."))
        signals = {row["kind"]: row["count"] for row in technical_actions(data, runtime_state(self.cog))}
        if "overdue" in signals:
            warnings.append(t(f"{signals['overdue']} 筆任務逾期超過 30 分鐘，處理器未運行。",
                              f"{signals['overdue']} jobs over 30 minutes late. Worker inactive."))
        for key, zh, en in (("recovery", "自動補兌換", "Recovery"), ("validation", "禮品碼驗證", "Code validation")):
            if "schedule_" + key in signals:
                warnings.append(t(zh + "排程已停止或失敗。", en + " schedule stopped or failed."))
        if warnings:
            embed.color = WARNING
            embed.add_field(name=t("優先核對", "Check first"), value="\n".join(warnings), inline=False)
            if len(warnings) > int(bool(unknown)):
                tasks.append(("monitor", t("檢查系統與排程", "Inspect system and schedules")))
        # Put work the operator can do now ahead of transfers waiting on others.
        waiting = data.get("waiting_moves") or 0
        pending = []
        if queue["available"]:
            queued, running, attention = (counts.get(k, 0) for k in ("queued", "running", "attention"))
            if queue["stale"]:
                pending.append(t(f"**{queue['stale']}** 筆任務超過 2 小時未更新",
                                 f"**{queue['stale']}** jobs without updates for 2 h"))
                tasks.append(("running", t("檢查執行中任務", "Check running jobs")))
            if attention:
                pending.append(t(f"近 24 小時待確認 **{attention}** 筆", f"Jobs to check (24 h) **{attention}**"))
                tasks.append(("attention", t(f"查看待確認任務 · {attention} 筆", f"Review jobs (24 h) · {attention}")))
        moves = data["moves"]
        local = None if moves is None else moves - waiting
        for kind, count, zh, en in (("players", data["players"], "審核玩家身分", "Review identities"),
                                    ("moves", local, "審核移轉", "Review transfers"),
                                    ("missing", data["missing"], "補登州別", "Check missing states")):
            if count is None:
                pending.append(t(zh + " · 無法讀取", en + " · Unavailable"))
            elif count:
                pending.append(f"{t(zh, en)} **{count}**")
                tasks.append((kind, f"{t(zh,en)} · {count}"))
        if waiting:
            pending.append(t(f"等待對方核准的移轉 **{waiting}** 筆",
                             f"Transfers waiting on the other side **{waiting}**"))
            if not local:
                tasks.append(("moves", t(f"查看移轉進度 · 等待對方 {waiting} 筆",
                                         f"Awaiting the other side · {waiting}")))
        if pending:
            embed.add_field(name=t("待辦與追蹤", "Review and follow-up"),
                            value="\n".join(pending), inline=False)
        elif not warnings and data["latest"] is not None:
            embed.description += t("\n目前沒有需要人工處理的項目。", "\nNo items currently need manual review.")
        if queue["available"]:
            if running or queued:
                line = t(f"執行中 **{running}** · 等待 **{queued}**", f"Running **{running}** · Queued **{queued}**")
                embed.add_field(name=t("所有禮品碼的任務", "Jobs across all codes"), value=line, inline=False)
            elif not attention:
                embed.description += t("\n目前沒有排隊或執行中的任務。", "\nNo queued or running jobs.")
        latest = data["latest"]
        coverage = data.get("coverage")
        title = t("近期禮品碼", "Recent codes")
        if latest:
            lines, options = [], []
            if coverage is None:
                title += t(" · 進度無法讀取", " · Progress unavailable")
            elif not data["members"]:
                title += t(" · 目前沒有成員", " · No members in scope")
            else:
                title += t(" · 已領／現有成員", " · Claimed / roster")
            for row in latest:
                code = row["code"]
                date = clean(row["date"], 16) if row["date"] else "—"
                detail = date
                if coverage is not None and data["members"]:
                    held = coverage[code]
                    progress = f"{held}/{data['members']}"
                    detail = t(f"已領 {progress} · {date}", f"Claimed {progress} · {date}")
                    lines.append(f"**{clean(code, 42)}** · {progress}")
                else:
                    lines.append(f"**{clean(code, 42)}** · {date}")
                options.append((code, code, detail))
            lines.append(t("僅依本機紀錄，禮品碼可能已到期。",
                           "Local records only. Codes may have expired."))
            value = "\n".join(lines)
            view.choose(t("選擇禮品碼查看聯盟進度", "Choose a code for alliance progress"),
                        "code", options, 2)
        else:
            value = (t("暫時無法讀取碼庫。", "Catalogue unavailable.") if latest is None else
                     t("尚無曾驗證的禮品碼。", "No previously validated codes."))
        embed.add_field(name=title, value=value, inline=False)
        if len(tasks) == 1:
            view.shortcut, label = tasks[0]
            view.button(label, "quick", 0, primary=True)
        elif tasks:
            view.choose(t(f"待辦 {len(tasks)} 類 · 優先處理 {tasks[0][1]}",
                          f"{len(tasks)} categories · {tasks[0][1]} first"), "task", tasks, 0)
        view.button(t("成員中心", "Members"), "members", 1)
        view.button(t("單碼總覽", "One code"), "gifts", 1)
        view.button(t("多碼工作台", "Multi-code"), "portfolio", 1, primary=not tasks)
        view.button(t("任務中心", "Jobs"), "jobs", 3)
        view.button(t("聯盟健康", "Health"), "health", 3)
        view.button(t("系統監控", "Monitor"), "monitor", 3)
        return embed

    def listing(self, data, view):
        t = self.t
        unknown = self.section == "unknown"
        items = data[self.section + "_rows"]
        page, self.page, pages = page_slice(items, self.page, 6)
        title = t(*LISTS[self.section])
        unit = t("筆", "records") if unknown else t("人", "members")
        if data[self.section] is None:
            description = t("紀錄暫時無法讀取，請重新整理。", "Records unavailable. Refresh to retry.")
        elif not items:
            description = t("目前沒有待處理項目。", "No items to review.")
        else:
            description = f"**{data[self.section]}** {unit} · {self.page+1}/{pages} " + t("頁", "pages")
            if unknown:
                description += t("\n僅計入現有聯盟、州別相符的紀錄。請先核對，勿重送。",
                                 "\nCurrent alliance and state matches only. Verify first. Do not resend.")
        embed = discord.Embed(title=title, description=description, color=WARNING if unknown and items else COLOR)
        choices = []
        for offset, row in enumerate(page):
            name = clean(row["name"], 42)
            code = row.get("code")
            label = f"{name} · {clean(code,40)}" if unknown else name
            index = self.page * 6 + offset + 1
            choices.append(((row["aid"], code), f"{index}. {label} · {row['count']}"))
            embed.add_field(name=f"{index}. {label}", value=f"{row['count']} {unit}", inline=False)
        if choices:
            view.choose(t("選擇要核對的聯盟與禮品碼", "Choose an alliance and code") if unknown else
                        t("選擇要補登的聯盟", "Choose an alliance"), "target", choices, 0)
        if pages > 1:
            view.button(t("上一頁", "Previous"), "prev", 1, disabled=self.page == 0)
            view.button(t("下一頁", "Next"), "next", 1, disabled=self.page + 1 == pages)
        return embed


class HomeView(discord.ui.View):
    def __init__(self, session, revision):
        super().__init__(timeout=600)
        self.s, self.revision = session, revision
        # Discord dispatches by message and custom ID. Fresh IDs prevent a
        # delayed choice from being applied to a newer list at the same index.
        self.prefix = f"{PREFIX}{secrets.token_hex(6)}:"
        self.values, self.buttons = {}, set()
        self.shortcut = None

    def button(self, label, action, row, *, disabled=False, primary=False):
        item = discord.ui.Button(label=label, row=row, disabled=disabled, custom_id=self.prefix+action,
                                 style=discord.ButtonStyle.primary if primary else discord.ButtonStyle.secondary)
        if not disabled:
            self.buttons.add(action)
        async def callback(i):
            await self.action(i, action)
        item.callback = callback
        self.add_item(item)

    def choose(self, placeholder, action, pairs, row):
        options = []
        for n, (value, label, *details) in enumerate(pairs):
            token = f"{action}:{n}"
            self.values[token] = value
            options.append(discord.SelectOption(
                value=token, label=fit_text(" ".join(str(label).split()) or "—", 100),
                description=fit_text(details[0], 100) if details else None))
        item = discord.ui.Select(placeholder=placeholder, options=options, row=row, custom_id=self.prefix+action)
        async def callback(i):
            await self.action(i, action, item.values[0] if len(item.values) == 1 else None)
        item.callback = callback
        self.add_item(item)

    def check(self, i):
        s = self.s
        check_current(s)
        if i.guild_id != s.guild or i.user.id != s.owner or s.revision != self.revision:
            raise RosterError(s.t("請使用最新畫面，或重新開啟自己的 /operations。",
                                  "Use your latest panel or reopen /operations."))
        s.scope(i)

    async def interaction_check(self, i):
        try:
            self.check(i)
            return True
        except (RosterError, sqlite3.Error):
            await notice(i, self.s.t("權限或畫面已變更，請重新開啟 /operations。",
                                     "Access or panel changed. Reopen /operations."))
            return False

    async def on_error(self, i, error, item):
        LOG.warning("Operations home failed (%s)", type(error).__name__)
        await notice(i, self.s.t("無法載入，請重新開啟 /operations。", "Could not load. Reopen /operations."))

    async def action(self, i, action, token=None):
        s = self.s
        try:
            if s.lock.locked():
                raise RosterError(s.t("正在更新，請稍候。", "Refresh in progress."))
            async with s.lock:
                self.check(i)
                value = None
                if action in {"code", "task", "target"}:
                    if token not in self.values or not token.startswith(action + ":"):
                        raise RosterError(s.t("選項已失效，請重新整理。", "Invalid option. Refresh the panel."))
                    value = self.values[token]
                    if action == "task":
                        action = value
                elif action not in self.buttons:
                    raise RosterError(s.t("請使用目前畫面的選項。", "Use the current controls."))
                if action == "quick":
                    # Resolve the exact action bound to this render, never a new top task.
                    action = self.shortcut
                if action == "settings":
                    alliance = i.client.get_cog("Alliance")
                    if alliance is None:
                        raise RosterError(s.t("設定暫時無法開啟，請稍後再試。",
                                              "Settings are unavailable. Try again later."))
                    if await alliance._show_settings_menu(i, from_button=True):
                        s.revision += 1
                    return
                data = await s.read(i)
                if data["scope"] and ((action in {"moves", "players", "missing", "unknown"}
                                      and data[action] is None) or
                                     (action in {"running", "attention"} and not data["queue"]["available"])):
                    await s.show(i, data=data, message=s.t("這項資料暫時無法讀取，請稍後重新整理。",
                                                            "This information is unavailable. Refresh to retry."))
                    return
                if data["scope"] and ((action in {"moves", "players", "missing", "unknown"} and data[action] == 0)
                                      or (action == "running" and not data["queue"]["stale"])
                                      or (action == "attention" and not data["queue"]["counts"].get("attention"))):
                    await s.show(i, data=data, message=s.t("這項待辦已處理，首頁已更新。",
                                                            "This task is resolved. Home refreshed."))
                    return
                if not data["scope"] or action in {"home","language","refresh","prev","next","unknown","missing"}:
                    previous = s.lang, s.section, s.page
                    if action == "language":
                        s.lang = "en" if s.lang == "zh" else "zh"
                    elif action in {"home", "unknown", "missing"}:
                        s.section, s.page = action, 0
                    elif action in {"prev", "next"}:
                        s.page += 1 if action == "next" else -1
                    try:
                        await s.show(i, data=data)
                    except BaseException:
                        s.lang, s.section, s.page = previous
                        raise
                    return
                await self.open_target(i, data, action, value)
        except (RosterError, sqlite3.Error, ValueError) as exc:
            await notice(i, str(exc) if isinstance(exc, RosterError) else
                         s.t("無法讀取資料，請重新整理。", "Data unavailable. Refresh to retry."))

    async def open_target(self, i, data, action, value):
        s = self.s
        label = HOME if s.section == "home" else LISTS[s.section]
        method = "show"
        if action == "target":
            row = next((r for r in data[s.section + "_rows"] if (r["aid"],r.get("code")) == value), None)
            if row is None:
                await s.show(i, data=data, message=s.t("項目已變更，清單已更新。", "Item changed. List refreshed."))
                return
            if s.section == "missing":
                child = HubSession(i)
                child.aid, child.missing = row["aid"], True
            else:
                from .gift_hub import GiftSession
                child = GiftSession(s.cog, i)
                child.aid, child.code = row["aid"], row["code"]
                child.reset_details("unheld")
                child.reason_filter = "OUTCOME_UNKNOWN"
                child.scoped_unknown = True
                method = "details"
        elif action == "members":
            child = HubSession(i)
        elif action == "moves":
            child = HubSession(i)
            method = "requests"
        elif action == "players":
            from .player_hub import Session
            child = Session(i, admin=True)
        elif action == "portfolio":
            from .portfolio_hub import PortfolioSession
            child = PortfolioSession(s.cog, i)
        elif action == "health":
            from .health_hub import HealthSession
            child = HealthSession(s.cog, i)
        elif action == "monitor":
            from .system_monitor_hub import MonitorSession
            child = MonitorSession(s.cog, i)
        elif action in {"jobs", "attention", "running", "gifts", "code"}:
            from .ops_hub import OpsSession
            if action == "code" and value not in {x["code"] for x in data["latest"] or []}:
                await s.show(i, data=data, message=s.t("碼庫已更新，請重新選擇。", "Catalogue changed. Select a code again."))
                return
            child = OpsSession(s.cog, i, value if action == "code" else None)
            if action in {"jobs", "attention", "running"}:
                method = "jobs"
                child.job_filter = "active" if action == "jobs" else action
        else:
            raise RosterError(s.t("請重新整理。", "Refresh the panel."))
        await visit(s, child, i, label, method=method)
        s.revision += 1


async def open_operations_home(cog, interaction):
    try:
        await HomeSession(cog, interaction).show(interaction)
    except (RosterError, sqlite3.Error, ValueError) as exc:
        await notice(interaction, str(exc) if isinstance(exc, RosterError)
                     else "營運資料暫時無法讀取，請稍後再試 /operations。")
