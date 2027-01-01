import discord
from discord import app_commands
from discord.ext import commands
import sqlite3  
import asyncio
from datetime import datetime
from i18n_manager import i18n, _
from permission_manager import permission_manager, PermissionLevel
from utils.member_management_v2 import positive, RosterError
from utils.discord_panel import render_private, defer_private
from utils.alliance_permissions import revoke_alliance_grants
from utils.permissions import (
    requires_annaway_role,
    requires_annaway_role_button,
    check_permission,
    check_guild_context,
)


# The release channel ships this cog, but not the legacy SupportOperations cog
# or its translation files. Keep the deployed pages and their callbacks together.
def _support_embed(about):
    if about:
        docs = "https://github.com/105405003/annaway-wos-giftcode-bot/blob/annaway-v2-development"
        embed = discord.Embed(
            title="關於 Annaway WOS Redeemer",
            description=(
                "由 Annaway Studio 維護。\n\n"
                "・多伺服器與多聯盟管理\n"
                "・禮品碼自動兌換、持久化佇列及防重複處理\n"
                "・共用頻道智慧通知及系統監控\n\n"
                f"[授權]({docs}/LICENSE) · [第三方聲明]({docs}/ANNAWAY_NOTICE.md)"
            ),
            color=discord.Color.green(),
        )
    else:
        embed = discord.Embed(
            title="Annaway｜使用支援",
            description=(
                "**Annaway WOS Redeemer**\n"
                "在伺服器輸入 `/player` 開啟我的玩家中心。\n\n"
                "**登記角色**\n"
                "點「登記角色」→「選擇聯盟」→「填寫登記資料」。送出後可到「申請紀錄」查看進度。\n\n"
                "**查詢兌換進度**\n"
                "綁定後選擇角色，點「禮品碼紀錄」。若結果不明，請先聯絡管理員，避免重複送出。\n\n"
                "**管理工具**\n"
                "`/operations` 營運總覽 · `/gifts` 禮品碼\n"
                "`/members` 成員管理 · `/settings` 設定\n\n"
                "需要協助時，請私訊本伺服器管理員，附上操作名稱、時間與錯誤訊息。請勿提供密碼或憑證。"
            ),
            color=discord.Color.blue(),
        )
    embed.set_footer(text="選單逾時請重新輸入 /settings")
    return embed


class AllianceModal(discord.ui.Modal):
    def __init__(self, title: str, default_name: str = "", default_interval: str = "0", default_kid: str = "", creation: bool = False):
        super().__init__(title=title, timeout=120)
        
        self.name = discord.ui.TextInput(
            label=_("alliance_name", "LABEL"),
            placeholder=_("enter_alliance_name", "PLACEHOLDER"),
            default=default_name,
            required=True
        )
        self.add_item(self.name)
        
        self.interval = discord.ui.TextInput(
            label="舊同步間隔（目前暫停）",
            placeholder=_("enter_interval_or_zero", "PLACEHOLDER"),
            default=default_interval,
            required=True
        )
        if not creation:
            self.add_item(self.interval)
        self.kid = discord.ui.TextInput(
            label="聯盟參考州別（選填）", placeholder="例如 4534；不會自動覆蓋成員州別",
            default=default_kid or None, required=False, max_length=19
        )
        self.add_item(self.kid)

    def get_kid(self):
        value = self.kid.value.strip()
        return positive(value, "州別") if value else None

    async def on_submit(self, interaction: discord.Interaction):
        self.interaction = interaction
        
class Alliance(commands.Cog):
    def __init__(self, bot, conn):
        self.bot = bot
        self.conn = conn
        self.c = self.conn.cursor()
        
        self.conn_users = sqlite3.connect('db/users.sqlite')
        self.c_users = self.conn_users.cursor()
        
        self.conn_settings = sqlite3.connect('db/settings.sqlite')
        self.c_settings = self.conn_settings.cursor()
        
        self.conn_giftcode = sqlite3.connect('db/giftcode.sqlite')
        self.c_giftcode = self.conn_giftcode.cursor()

        self._create_table()
        self._check_and_add_column()

    def _create_table(self):
        self.c.execute("""
            CREATE TABLE IF NOT EXISTS alliance_list (
                alliance_id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                discord_server_id INTEGER,
                kid INTEGER
            )
        """)
        self.conn.commit()

    def _check_and_add_column(self):
        self.c.execute("PRAGMA table_info(alliance_list)")
        columns = [info[1] for info in self.c.fetchall()]
        if "discord_server_id" not in columns:
            self.c.execute("ALTER TABLE alliance_list ADD COLUMN discord_server_id INTEGER")
        if "kid" not in columns:
            self.c.execute("ALTER TABLE alliance_list ADD COLUMN kid INTEGER")
        self.conn.commit()

    @requires_annaway_role()
    async def view_alliances(self, interaction: discord.Interaction):
        
        if interaction.guild is None:
            await interaction.response.send_message(_("command_server_only", "ERRORS"), ephemeral=True)
            return

        guild_id = interaction.guild.id

        try:
            from .member_hub import permission_scope
            allowed = permission_scope(interaction)
            # ✨ A1 FIX: 所有用戶（包括 global admin）都只能看到當前 guild 的聯盟
            query = """
                SELECT a.alliance_id, a.name, COALESCE(s.interval, 0) as interval, a.kid
                FROM alliance_list a
                LEFT JOIN alliancesettings s ON a.alliance_id = s.alliance_id
                WHERE a.discord_server_id = ?
                ORDER BY a.alliance_id ASC
            """
            self.c.execute(query, (guild_id,))

            alliances = [row for row in self.c.fetchall() if allowed is None or row[0] in allowed]

            alliance_list = ""
            for alliance_id, name, interval, kid in alliances:
                
                self.c_users.execute("SELECT COUNT(*) FROM users WHERE alliance = ?", (alliance_id,))
                member_count = self.c_users.fetchone()[0]
                
                interval_text = f"{interval} minutes (legacy sync paused)" if interval > 0 else "No automatic control"
                alliance_list += f"🛡️ **{alliance_id}: {name}**\n參考州別：{kid or '未設定'}\n👥 Members: {member_count}\n⏱️ Control Interval: {interval_text}\n\n"

            if not alliance_list:
                alliance_list = "No alliances found."

            embed = discord.Embed(
                title="Existing Alliances",
                description=alliance_list,
                color=discord.Color.blue()
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)

        except Exception as e:
            await interaction.response.send_message(
                "An error occurred while fetching alliances.", 
                ephemeral=True
            )

    async def alliance_autocomplete(self, interaction: discord.Interaction, current: str):
        # ✨ A1 FIX: 只顯示當前 guild 的聯盟
        guild_id = interaction.guild.id if interaction.guild else None
        if guild_id:
            self.c.execute(
                "SELECT alliance_id, name FROM alliance_list WHERE discord_server_id = ?",
                (guild_id,)
            )
        else:
            self.c.execute("SELECT alliance_id, name FROM alliance_list WHERE discord_server_id = -1")
        alliances = self.c.fetchall()
        return [
            app_commands.Choice(name=f"{name} (ID: {alliance_id})", value=str(alliance_id))
            for alliance_id, name in alliances if current.lower() in name.lower()
        ][:25]

    @app_commands.command(name="settings", description=_("open_settings_menu", "SETTINGS"))
    @requires_annaway_role()
    async def settings(self, interaction: discord.Interaction):
        """Slash command entry point for settings"""
        await self._show_settings_menu(interaction, from_button=False)
    
    async def _show_settings_menu(self, interaction: discord.Interaction, from_button: bool = False) -> bool:
        """Return True only after the settings panel has been displayed."""
        try:
            # 機器人不需要 manage_guild 權限，只需要基本的發送訊息權限
            # 權限控制已透過 Annaway_Admin/Manager 角色實現
            
            # 確保 interaction.user 是 Member 類型（在伺服器中）
            member = interaction.user if isinstance(interaction.user, discord.Member) else interaction.guild.get_member(interaction.user.id) if interaction.guild else interaction.user
            
            # 調試輸出
            print(f"[權限調試] 用戶: {member.display_name if hasattr(member, 'display_name') else member.name}")
            print(f"[權限調試] 類型: {type(member)}")
            if isinstance(member, discord.Member):
                print(f"[權限調試] 身分組: {[role.name for role in member.roles]}")
            
            # 檢查用戶權限等級
            user_permission_level = permission_manager.get_user_permission_level(member)
            
            # 根據權限等級顯示相應的功能
            available_functions = permission_manager.get_available_functions(member)
            
            # 權限等級名稱
            level_name = permission_manager.get_permission_level_name(user_permission_level)
            
            print(f"[權限調試] 權限等級: {level_name}")
            print(f"[權限調試] settings_access: {permission_manager.has_permission(member, 'settings_access')}")
            
            # 檢查用戶是否有 settings_access 權限
            if not permission_manager.has_permission(member, "settings_access"):
                message = ("你沒有開啟設定的權限。請聯絡伺服器管理員確認身分組。\n"
                           "玩家登記與查詢請使用 /player。")
                if interaction.response.is_done():
                    await interaction.followup.send(message,ephemeral=True)
                else:
                    await interaction.response.send_message(message,ephemeral=True)
                return False

            embed = discord.Embed(
                title="Annaway｜" + _("settings_menu", "MENU"),
                description=f"{_('your_permission_level', 'LABEL').format(level=level_name)}\n"
                            "查看待辦與跨聯盟進度，請選「營運首頁」或使用 /operations。\n"
                            "玩家登記與查詢請使用 /player。",
                color=0x416C87
            )

            view = discord.ui.View(timeout=None)  # 設置為持久化 View
            button_count = 0  # 用於調試
            
            # 收集所有要添加的按鈕
            buttons_to_add = []
            
            if permission_manager.has_permission(member, "alliance_management"):
                buttons_to_add.append({
                    "label": _("alliance_operations", "BUTTON"),
                    "emoji": "🏰",
                    "style": discord.ButtonStyle.primary,
                    "custom_id": "alliance_operations"
                })
            
            if permission_manager.has_permission(member, "member_management"):
                buttons_to_add.append({
                    "label": "成員中心",
                    "emoji": "👥",
                    "style": discord.ButtonStyle.primary,
                    "custom_id": "member_operations"
                })
            
            if permission_manager.has_permission(member, "gift_code_management"):
                buttons_to_add.append({
                    "label": "禮品碼中心",
                    "emoji": "🎁",
                    "style": discord.ButtonStyle.primary,
                    "custom_id": "gift_code_operations"
                })
            
            if permission_manager.has_permission(member, "gift_code_management"):
                buttons_to_add.append({
                    "label":"系統健康", "emoji":"🩺",
                    "style":discord.ButtonStyle.secondary,"custom_id":"system_health"
                })

            if permission_manager.has_permission(member, "gift_code_management"):
                buttons_to_add.extend([
                    {"label":"營運首頁", "emoji":"📊", "style":discord.ButtonStyle.primary,"custom_id":"annaway_portfolio_entry"},
                    {"label":"系統監控", "emoji":"🖥️", "style":discord.ButtonStyle.secondary,"custom_id":"annaway_monitor_entry"},
                ])

            # 聯盟歷史對所有管理員開放
            buttons_to_add.append({
                "label": _("alliance_history", "BUTTON"),
                "emoji": "📜",
                "style": discord.ButtonStyle.primary,
                "custom_id": "alliance_history"
            })
            
            if permission_manager.has_permission(member, "statistics_view"):
                buttons_to_add.append({
                    "label": _("other_features", "BUTTON"),
                    "emoji": "🔧",
                    "style": discord.ButtonStyle.primary,
                    "custom_id": "other_features"
                })
            
            # 權限管理按鈕（僅全域管理員）
            if permission_manager.has_permission(member, "permission_management"):
                buttons_to_add.append({
                    "label": _("permission_management", "BUTTON"),
                    "emoji": "⚙️",
                    "style": discord.ButtonStyle.danger,
                    "custom_id": "permission_management"
                })
            
            # Two buttons per row for easier mobile tapping.
            buttons_to_add.sort(key=lambda b: {"member_operations":1,"gift_code_operations":2,"annaway_portfolio_entry":0,"annaway_monitor_entry":3,"system_health":4,"alliance_operations":5,"alliance_history":6,"other_features":7,"permission_management":8}.get(b["custom_id"], 9))
            for idx, btn_data in enumerate(buttons_to_add):
                row = idx // 2
                view.add_item(discord.ui.Button(
                    label=btn_data["label"],
                    emoji=btn_data["emoji"],
                    style=btn_data["style"],
                    custom_id=btn_data["custom_id"],
                    row=row
                ))
                button_count += 1
                print(f"[DEBUG] 按鈕 {button_count}: {btn_data['label']}, row={row}")
            
            owner_id, guild_id = interaction.user.id, interaction.guild_id

            async def open_support(click):
                await self._show_support_menu(click, owner_id, guild_id)

            support = discord.ui.Button(
                label="使用支援", emoji="❓", style=discord.ButtonStyle.secondary,
                custom_id="annaway_support:open", row=button_count // 2,
            )
            support.callback = open_support
            view.add_item(support)
            button_count += 1
            print(f"[DEBUG] 主選單按鈕數量: {button_count}, from_button: {from_button}")
            
            # 調試：檢查 View 中的實際按鈕
            print(f"[DEBUG] View 中的組件數量: {len(view.children)}")
            for idx, child in enumerate(view.children):
                if isinstance(child, discord.ui.Button):
                    print(f"[DEBUG] 組件 {idx}: label='{child.label}', custom_id='{child.custom_id}', row={child.row}")

            await render_private(interaction,embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
            return True

        except Exception as e:
            # 只記錄非預期的錯誤
            if not any(error_code in str(e) for error_code in ["10062", "40060", "InteractionResponded"]):
                import traceback
                print(f"Settings command error: {e}")
                traceback.print_exc()
            # 嘗試發送錯誤訊息
            error_message = "設定暫時無法開啟，請稍後再試。"
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message(error_message, ephemeral=True)
                else:
                    await interaction.followup.send(error_message, ephemeral=True)
            except:
                pass  # 靜默失敗
            return False

    async def _show_support_menu(self, interaction, owner_id, guild_id, action="help"):
        """Only callbacks bound to the original private settings panel enter here."""
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        if guild_id is None or interaction.guild_id != guild_id or interaction.user.id != owner_id:
            await send("請在原伺服器使用 `/settings` 開啟自己的選單。", ephemeral=True)
            return
        if (not getattr(interaction.user, "roles", None)
                or not permission_manager.has_permission(interaction.user, "settings_access")):
            await send("你目前沒有開啟設定的權限，請聯絡伺服器管理員。", ephemeral=True)
            return
        if interaction.client.get_cog("Alliance") is not self or interaction.response.is_done():
            await send("請使用 `/settings` 重新開啟主選單。", ephemeral=True)
            return
        if action == "back":
            await self._show_settings_menu(interaction, from_button=True)
            return

        about = action == "about"
        view = discord.ui.View(timeout=600)

        def button(target, label):
            async def callback(click):
                await self._show_support_menu(click, owner_id, guild_id, target)

            item = discord.ui.Button(label=label, custom_id="annaway_support:" + target,
                                     style=discord.ButtonStyle.secondary, row=0)
            item.callback = callback
            view.add_item(item)

        button("help" if about else "about", "使用說明" if about else "關於 Annaway")
        button("back", "返回主選單")
        await render_private(interaction, embed=_support_embed(about), view=view,
                             allowed_mentions=discord.AllowedMentions.none())

    # GiftOperations owns both local and global intake. One Discord message
    # must not be queued twice when a channel is configured for both purposes.

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type == discord.InteractionType.component:
            custom_id = interaction.data.get("custom_id")
            # New roster components own their responses; do not pre-defer them.
            if (custom_id or "").startswith(("annaway_member:","annaway_gifts:","annaway_health:","annaway_setup:",
                                               "annaway_home:","annaway_portfolio:","annaway_player:","annaway_history:",
                                               "annaway_support:")):
                return
            
            # 計算 is_global_admin（僅用於按鈕 disabled 狀態）
            user_id = interaction.user.id
            self.c_settings.execute("SELECT id, is_initial FROM admin WHERE id = ?", (user_id,))
            admin_row = self.c_settings.fetchone()
            is_global_admin = bool(admin_row and admin_row[1] == 1)
            
            # 定義權限等級映射
            admin_only_ids = {
                "add_alliance",
                "edit_alliance", 
                "delete_alliance",
                "permission_management",
            }
            
            manager_ids = {
                "alliance_operations",
                "member_operations",
                "bot_operations",
                "gift_code_operations",
                "system_health",
                "annaway_portfolio_entry",
                "annaway_monitor_entry",
                "alliance_history",
                "other_features",
                "check_alliance",
                "view_alliances",
                "main_menu",
            }
            
            # Ignore components handled by their Discord View (gift/roster/etc.).
            if custom_id not in admin_only_ids | manager_ids:
                return
            # 統一權限檢查
            if custom_id in admin_only_ids:
                if not await check_permission(interaction, admin_only=True):
                    return
            elif custom_id in manager_ids:
                if not await check_permission(interaction, admin_only=False):
                    return
            
            # Modal 操作不需要 defer（會導致無法顯示 modal）
            modal_ids = {"add_alliance", "edit_alliance"}
            
            # Defer immediately after permission check to prevent timeout (except for modals)
            if custom_id not in modal_ids and not interaction.response.is_done():
                if custom_id in {"check_alliance","member_operations","gift_code_operations","system_health","main_menu","annaway_portfolio_entry","annaway_monitor_entry"}:
                    await defer_private(interaction)
                else:
                    await interaction.response.defer(ephemeral=True)
            
            try:
                if custom_id == "alliance_operations":
                    embed = discord.Embed(
                        title=_("alliance_operations", "MENU"),
                        description=(
                            f"{_('please_select_operation', 'ALLIANCE')}\n\n"
                            f"**{_('available_operations', 'ALLIANCE')}**\n"
                            f"{_('separator', 'ALLIANCE')}\n"
                            f"➕ **{_('add_alliance', 'ALLIANCE')}**\n"
                            f"└ {_('create_new_alliance', 'ALLIANCE')}\n\n"
                            f"✏️ **{_('edit_alliance', 'ALLIANCE')}**\n"
                            f"└ {_('modify_alliance_settings', 'ALLIANCE')}\n\n"
                            f"🗑️ **{_('delete_alliance', 'ALLIANCE')}**\n"
                            f"└ {_('remove_existing_alliance', 'ALLIANCE')}\n\n"
                            f"👀 **{_('view_alliances', 'ALLIANCE')}**\n"
                            f"└ {_('list_available_alliances', 'ALLIANCE')}\n"
                            f"{_('separator', 'ALLIANCE')}"
                        ),
                        color=discord.Color.blue()
                    )
                    
                    view = discord.ui.View()
                    view.add_item(discord.ui.Button(
                        label=_("add_alliance", "BUTTON"), 
                        emoji="➕",
                        style=discord.ButtonStyle.success, 
                        custom_id="add_alliance", 
                        disabled=not is_global_admin   # 只讓全域 Admin 點
                    ))
                    view.add_item(discord.ui.Button(
                        label=_("edit_alliance", "BUTTON"), 
                        emoji="✏️",
                        style=discord.ButtonStyle.primary, 
                        custom_id="edit_alliance", 
                        disabled=not is_global_admin   # 只讓全域 Admin 點
                    ))
                    view.add_item(discord.ui.Button(
                        label=_("delete_alliance", "BUTTON"), 
                        emoji="🗑️",
                        style=discord.ButtonStyle.danger, 
                        custom_id="delete_alliance", 
                        disabled=not is_global_admin   # 只讓全域 Admin 點
                    ))
                    view.add_item(discord.ui.Button(
                        label=_("view_alliances", "BUTTON"), 
                        emoji="👀",
                        style=discord.ButtonStyle.primary, 
                        custom_id="view_alliances"
                    ))
                    view.add_item(discord.ui.Button(
                        label="州別檢查", 
                        emoji="🔍",
                        style=discord.ButtonStyle.primary, 
                        custom_id="check_alliance"
                    ))
                    view.add_item(discord.ui.Button(
                        label=_("main_menu", "BUTTON"), 
                        emoji="🏠",
                        style=discord.ButtonStyle.secondary, 
                        custom_id="main_menu"
                    ))

                    # Use edit_original_response since we deferred
                    await interaction.edit_original_response(embed=embed, view=view)

                elif custom_id == "edit_alliance":
                    # 權限已在上面檢查過（admin_only=True）
                    await self.edit_alliance(interaction)

                elif custom_id == "check_alliance":
                    from .member_hub import open_member_hub
                    await open_member_hub(interaction)

                elif custom_id == "member_operations":
                    await self.bot.get_cog("AllianceMemberOperations").handle_member_operations(interaction)

                elif custom_id == "system_health":
                    from .health_hub import open_health_hub
                    cog=self.bot.get_cog("GiftOperations")
                    if cog is None:
                        await interaction.followup.send("禮品碼模組未載入，請檢查服務啟動狀態。",ephemeral=True)
                    else:
                        await open_health_hub(cog,interaction)

                elif custom_id in {"annaway_portfolio_entry","annaway_monitor_entry"}:
                    cog=self.bot.get_cog("GiftOperations")
                    if cog is None:
                        await interaction.followup.send("禮品碼模組未載入，請檢查服務啟動狀態。",ephemeral=True)
                    elif custom_id=="annaway_portfolio_entry":
                        from .operations_home import open_operations_home
                        await open_operations_home(cog,interaction)
                    else:
                        from .system_monitor_hub import open_monitor_hub
                        await open_monitor_hub(cog,interaction)

                elif custom_id == "gift_code_operations":
                    try:
                        gift_ops_cog = interaction.client.get_cog("GiftOperations")
                        if gift_ops_cog:
                            await gift_ops_cog.show_gift_menu(interaction)
                        else:
                            await interaction.response.send_message(
                                "❌ Gift Operations module not found.",
                                ephemeral=True
                            )
                    except Exception as e:
                        print(f"Gift operations error: {e}")
                        if not interaction.response.is_done():
                            await interaction.response.send_message(
                                "An error occurred while loading Gift Operations.",
                                ephemeral=True
                            )
                        else:
                            await interaction.followup.send(
                                "An error occurred while loading Gift Operations.",
                                ephemeral=True
                            )

                elif custom_id == "add_alliance":
                    # 權限已在上面檢查過（admin_only=True）
                    await self.add_alliance(interaction)

                elif custom_id == "delete_alliance":
                    # 暫時放寬權限檢查 - 所有管理員都可以刪除聯盟
                    await self.delete_alliance(interaction)

                elif custom_id == "view_alliances":
                    await self.view_alliances(interaction)

                elif custom_id == "main_menu":
                    await self._show_settings_menu(interaction, from_button=True)


                elif custom_id == "alliance_history":
                    try:
                        changes_cog = interaction.client.get_cog("Changes")
                        if changes_cog:
                            await changes_cog.show_alliance_history_menu(interaction)
                        else:
                            await interaction.response.send_message(
                                "❌ Alliance History module not found.",
                                ephemeral=True
                            )
                    except Exception as e:
                        print(f"Alliance history error: {e}")
                        if not interaction.response.is_done():
                            await interaction.response.send_message(
                                "An error occurred while loading Alliance History.",
                                ephemeral=True
                            )
                        else:
                            await interaction.followup.send(
                                "An error occurred while loading Alliance History.",
                                ephemeral=True
                            )

                elif custom_id == "other_features":
                    try:
                        other_features_cog = interaction.client.get_cog("OtherFeatures")
                        if other_features_cog:
                            await other_features_cog.show_other_features_menu(interaction)
                        else:
                            await interaction.response.send_message(
                                "❌ Other Features module not found.",
                                ephemeral=True
                            )
                    except Exception as e:
                        if not any(error_code in str(e) for error_code in ["10062", "40060"]):
                            print(f"Other features error: {e}")
                        if not interaction.response.is_done():
                            await interaction.response.send_message(
                                "An error occurred while loading Other Features menu.",
                                ephemeral=True
                            )
                        else:
                            await interaction.followup.send(
                                "An error occurred while loading Other Features menu.",
                                ephemeral=True
                            )
                
                elif custom_id == "permission_management":
                    try:
                        permission_cog = interaction.client.get_cog("PermissionManagement")
                        if permission_cog:
                            await permission_cog.show_permission_management_menu(interaction)
                        else:
                            await interaction.response.send_message(
                                "❌ Permission Management module not found.",
                                ephemeral=True
                            )
                    except Exception as e:
                        if not any(error_code in str(e) for error_code in ["10062", "40060"]):
                            print(f"Permission management error: {e}")
                        if not interaction.response.is_done():
                            await interaction.response.send_message(
                                "An error occurred while loading Permission Management menu.",
                                ephemeral=True
                            )
                        else:
                            await interaction.followup.send(
                                "An error occurred while loading Permission Management menu.",
                                ephemeral=True
                            )

            except Exception as e:
                if not any(error_code in str(e) for error_code in ["10062", "40060"]):
                    print(f"Error processing interaction with custom_id '{custom_id}': {e}")
                    await interaction.response.send_message(
                        "An error occurred while processing your request. Please try again.",
                        ephemeral=True
                    )

    @requires_annaway_role(admin_only=True)
    async def add_alliance(self, interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message(_("command_server_only", "ERRORS"), ephemeral=True)
            return

        modal = AllianceModal(title="建立聯盟｜基本資料", creation=True)
        await interaction.response.send_modal(modal)
        if await modal.wait() or not hasattr(modal, "interaction"):
            return
        modal_interaction = modal.interaction
        try:
            # No DB writes until the administrator explicitly saves the setup.
            from .alliance_onboarding import open_alliance_setup
            await open_alliance_setup(modal_interaction, name=modal.name.value, kid=modal.get_kid())
        except RosterError as exc:
            await modal_interaction.response.send_message(str(exc), ephemeral=True)

    @requires_annaway_role(admin_only=True)
    async def edit_alliance(self, interaction: discord.Interaction):
        try:
            self.c.execute("""
                SELECT a.alliance_id, a.name, COALESCE(s.interval, 0) as interval, COALESCE(s.channel_id, 0) as channel_id 
                FROM alliance_list a 
                LEFT JOIN alliancesettings s ON a.alliance_id = s.alliance_id
                ORDER BY a.alliance_id ASC
            """)
            alliances = self.c.fetchall()
            
            if not alliances:
                no_alliance_embed = discord.Embed(
                    title=_("error", "TITLE"),
                    description=_("no_alliances", "DESCRIPTION"),
                    color=discord.Color.red()
                )
                no_alliance_embed.set_footer(text=_("please_create_alliance_first", "FOOTER"))
                return await interaction.response.send_message(embed=no_alliance_embed, ephemeral=True)

            alliance_options = [
                discord.SelectOption(
                    label=f"{name} (ID: {alliance_id})",
                    value=f"{alliance_id})",
                    description=_("interval_minutes", "OPTION_DESC").format(interval=interval)
                ) for alliance_id, name, interval, _ in alliances
            ]
            
            items_per_page = 25
            option_pages = [alliance_options[i:i + items_per_page] for i in range(0, len(alliance_options), items_per_page)]
            total_pages = len(option_pages)

            class PaginatedAllianceEditView(discord.ui.View):
                def __init__(self, pages, original_callback):
                    super().__init__(timeout=7200)
                    self.current_page = 0
                    self.pages = pages
                    self.original_callback = original_callback
                    self.total_pages = len(pages)
                    self.update_view()

                def update_view(self):
                    self.clear_items()
                    
                    select = discord.ui.Select(
                        placeholder=f"選擇要編輯的聯盟 ({self.current_page + 1}/{self.total_pages})",
                        options=self.pages[self.current_page]
                    )
                    select.callback = self.original_callback
                    self.add_item(select)
                    
                    previous_button = discord.ui.Button(
                        label="◀️",
                        style=discord.ButtonStyle.grey,
                        custom_id="previous",
                        disabled=(self.current_page == 0)
                    )
                    previous_button.callback = self.previous_callback
                    self.add_item(previous_button)

                    next_button = discord.ui.Button(
                        label="▶️",
                        style=discord.ButtonStyle.grey,
                        custom_id="next",
                        disabled=(self.current_page == len(self.pages) - 1)
                    )
                    next_button.callback = self.next_callback
                    self.add_item(next_button)

                async def previous_callback(self, interaction: discord.Interaction):
                    self.current_page = (self.current_page - 1) % len(self.pages)
                    self.update_view()
                    
                    embed = interaction.message.embeds[0]
                    embed.description = (
                        "**說明：**\n"
                        "━━━━━━━━━━━━━━━━━━━━━━\n"
                        "1️⃣ 從下拉選單選擇要編輯的聯盟\n"
                        "2️⃣ 使用 ◀️ ▶️ 按鈕瀏覽頁面\n\n"
                        f"**目前頁面：** {self.current_page + 1}/{self.total_pages}\n"
                        f"**總聯盟數：** {sum(len(page) for page in self.pages)}\n"
                        "━━━━━━━━━━━━━━━━━━━━━━"
                    )
                    await interaction.response.edit_message(embed=embed, view=self)

                async def next_callback(self, interaction: discord.Interaction):
                    self.current_page = (self.current_page + 1) % len(self.pages)
                    self.update_view()
                    
                    embed = interaction.message.embeds[0]
                    embed.description = (
                        "**說明：**\n"
                        "━━━━━━━━━━━━━━━━━━━━━━\n"
                        "1️⃣ 從下拉選單選擇要編輯的聯盟\n"
                        "2️⃣ 使用 ◀️ ▶️ 按鈕瀏覽頁面\n\n"
                        f"**目前頁面：** {self.current_page + 1}/{self.total_pages}\n"
                        f"**總聯盟數：** {sum(len(page) for page in self.pages)}\n"
                        "━━━━━━━━━━━━━━━━━━━━━━"
                    )
                    await interaction.response.edit_message(embed=embed, view=self)

            async def select_callback(select_interaction: discord.Interaction):
                try:
                    alliance_id = int(select_interaction.data["values"][0])
                    alliance_data = next(a for a in alliances if a[0] == alliance_id)
                    
                    self.c.execute("""
                        SELECT interval, channel_id 
                        FROM alliancesettings 
                        WHERE alliance_id = ?
                    """, (alliance_id,))
                    settings_data = self.c.fetchone()
                    
                    self.c.execute("SELECT kid FROM alliance_list WHERE alliance_id=? AND discord_server_id=?", (alliance_id, select_interaction.guild_id))
                    kid_row = self.c.fetchone()
                    if kid_row is None:
                        await select_interaction.response.send_message("無法存取此聯盟。", ephemeral=True)
                        return
                    modal = AllianceModal(
                        title=_("edit_alliance", "BUTTON"),
                        default_name=alliance_data[1],
                        default_interval=str(settings_data[0] if settings_data else 0),
                        default_kid=str(kid_row[0]) if kid_row[0] else ""
                    )
                    await select_interaction.response.send_modal(modal)
                    
                    if await modal.wait() or not hasattr(modal, "interaction"):
                        return
                    modal_interaction = modal.interaction

                    try:
                        alliance_name = modal.name.value.strip()
                        interval = int(modal.interval.value.strip())
                        kid = modal.get_kid()

                        # 檢查聯盟名稱是否已存在且不是當前聯盟（同 guild 內）
                        guild_id = interaction.guild.id if interaction.guild else -1
                        self.c.execute("SELECT alliance_id FROM alliance_list WHERE name = ? AND alliance_id != ? AND discord_server_id = ?", (alliance_name, alliance_id, guild_id))
                        existing_alliance = self.c.fetchone()
                        
                        if existing_alliance:
                            error_embed = discord.Embed(
                                title=_("error", "TITLE"),
                                description=_("alliance_name_exists", "ERRORS"),
                                color=discord.Color.red()
                            )
                            await modal_interaction.response.send_message(embed=error_embed, ephemeral=True)
                            return

                        # 使用全域禮品碼頻道設定
                        self.c_settings.execute("SELECT global_gift_code_channel FROM botsettings WHERE id = 1")
                        global_gift_channel = self.c_settings.fetchone()
                        channel_id = global_gift_channel[0] if global_gift_channel and global_gift_channel[0] else None

                        # 更新聯盟名稱
                        self.c.execute("UPDATE alliance_list SET name = ?, kid = COALESCE(?, kid) WHERE alliance_id = ? AND discord_server_id = ?", (alliance_name, kid, alliance_id, guild_id))
                        self.conn.commit()
                        
                        # 更新或創建聯盟設定
                        if settings_data:
                            self.c.execute("""
                                UPDATE alliancesettings 
                                SET channel_id = ?, interval = ? 
                                WHERE alliance_id = ?
                            """, (channel_id, interval, alliance_id))
                        else:
                            self.c.execute("""
                                INSERT INTO alliancesettings (alliance_id, channel_id, interval)
                                VALUES (?, ?, ?)
                            """, (alliance_id, channel_id, interval))
                        
                        self.conn.commit()

                        result_embed = discord.Embed(
                            title="✅ 聯盟更新成功",
                            description="聯盟詳情已更新如下：",
                            color=discord.Color.green()
                        )
                        
                        info_section = (
                            f"**🛡️ 聯盟名稱**\n{alliance_name}\n\n"
                            f"**🔢 聯盟ID**\n{alliance_id}\n\n"
                            f"**聯盟參考州別**\n{kid or kid_row[0] or '未設定'}\n\n"
                            f"**📢 使用頻道**\n{'全域禮品碼頻道' if channel_id else '未設定'}\n\n"
                            f"**⏱️ 控制間隔**\n{interval} 分鐘"
                        )
                        result_embed.add_field(name="聯盟詳情", value=info_section, inline=False)
                        
                        result_embed.set_footer(text="聯盟設定已成功儲存")
                        result_embed.timestamp = discord.utils.utcnow()
                        
                        await modal_interaction.response.send_message(embed=result_embed, ephemeral=True)

                    except ValueError:
                        error_embed = discord.Embed(
                            title="錯誤",
                            description="無效的間隔值，請輸入數字",
                            color=discord.Color.red()
                        )
                        await modal_interaction.response.send_message(embed=error_embed, ephemeral=True)
                    except Exception as e:
                        error_embed = discord.Embed(
                            title="錯誤",
                            description=f"更新聯盟時發生錯誤: {str(e)}",
                            color=discord.Color.red()
                        )
                        await modal_interaction.response.send_message(embed=error_embed, ephemeral=True)

                except Exception as e:
                    print(f"Error in alliance edit callback: {e}")
                    await select_interaction.response.send_message(
                        "編輯聯盟時發生錯誤，請重試",
                        ephemeral=True
                    )

            embed = discord.Embed(
                title="✏️ 編輯聯盟",
                description=(
                    "**說明：**\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    "1️⃣ 從下拉選單選擇要編輯的聯盟\n"
                    "2️⃣ 使用 ◀️ ▶️ 按鈕瀏覽頁面\n\n"
                    f"**目前頁面：** 1/{total_pages}\n"
                    f"**總聯盟數：** {len(alliances)}\n"
                    "━━━━━━━━━━━━━━━━━━━━━━"
                ),
                color=discord.Color.blue()
            )
            embed.set_footer(text="選擇聯盟後可以修改名稱和控制間隔")
            embed.timestamp = discord.utils.utcnow()

            view = PaginatedAllianceEditView(option_pages, select_callback)
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

        except Exception as e:
            print(f"Error in edit_alliance: {e}")
            error_embed = discord.Embed(
                title="❌ 錯誤",
                description="載入編輯選單時發生錯誤",
                color=discord.Color.red()
            )
            await interaction.response.send_message(embed=error_embed, ephemeral=True)

    @requires_annaway_role(admin_only=True)
    async def delete_alliance(self, interaction: discord.Interaction):
        try:
            # ✨ A1 FIX: 只顯示當前 guild 的聯盟供刪除
            guild_id = interaction.guild.id if interaction.guild else None
            if guild_id:
                self.c.execute(
                    "SELECT alliance_id, name FROM alliance_list WHERE discord_server_id = ? ORDER BY name",
                    (guild_id,)
                )
            else:
                self.c.execute("SELECT alliance_id, name FROM alliance_list WHERE discord_server_id = -1 ORDER BY name")
            alliances = self.c.fetchall()
            
            if not alliances:
                no_alliance_embed = discord.Embed(
                    title="❌ No Alliances Found",
                    description="沒有可刪除的聯盟",
                    color=discord.Color.red()
                )
                await interaction.response.send_message(embed=no_alliance_embed, ephemeral=True)
                return

            alliance_members = {}
            for alliance_id, _ in alliances:
                self.c_users.execute("SELECT COUNT(*) FROM users WHERE alliance = ?", (alliance_id,))
                member_count = self.c_users.fetchone()[0]
                alliance_members[alliance_id] = member_count

            items_per_page = 25
            all_options = [
                discord.SelectOption(
                    label=f"{name[:40]} (ID: {alliance_id})",
                    value=f"{alliance_id}",
                    description=f"部落成員: {alliance_members[alliance_id]} | 點擊刪除",
                    emoji="🗑️"
                ) for alliance_id, name in alliances
            ]
            
            option_pages = [all_options[i:i + items_per_page] for i in range(0, len(all_options), items_per_page)]
            
            embed = discord.Embed(
                title=f"🗑️ 刪除聯盟",
                description=(
                    f"**警告：刪除聯盟將移除所有相關數據**\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"1️⃣ 從下拉選單選擇要刪除的聯盟\n"
                    f"2️⃣ 使用 ◀️ ▶️ 按鈕瀏覽頁面\n\n"
                    f"**目前頁面：** 1/{len(option_pages)}\n"
                    f"**總聯盟數：** {len(alliances)}\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━"
                ),
                color=discord.Color.red()
            )
            embed.set_footer(text="警告：刪除聯盟將移除所有相關數據")
            embed.timestamp = discord.utils.utcnow()

            view = PaginatedDeleteView(option_pages, self.alliance_delete_callback)
            
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

        except Exception as e:
            print(f"Error in delete_alliance: {e}")
            error_embed = discord.Embed(
                title="❌ 錯誤",
                description="載入刪除選單時發生錯誤",
                color=discord.Color.red()
            )
            await interaction.response.send_message(embed=error_embed, ephemeral=True)

    async def alliance_delete_callback(self, interaction: discord.Interaction):
        try:
            if not await check_permission(interaction, admin_only=True):
                return
            alliance_id = positive(interaction.data["values"][0], "聯盟 ID")
            if interaction.guild is None:
                await interaction.response.send_message("請於伺服器內操作。", ephemeral=True)
                return
            guild_id = interaction.guild.id
            owner_id = interaction.user.id
            # 確保聯盟屬於當前 guild
            self.c.execute("SELECT name FROM alliance_list WHERE alliance_id = ? AND discord_server_id = ?", (alliance_id, guild_id))
            alliance_data = self.c.fetchone()
            
            if not alliance_data:
                await interaction.response.send_message("找不到聯盟或您無權刪除此聯盟", ephemeral=True)
                return
            
            alliance_name = alliance_data[0]

            self.c.execute("SELECT COUNT(*) FROM alliancesettings WHERE alliance_id = ?", (alliance_id,))
            settings_count = self.c.fetchone()[0]

            self.c_users.execute("SELECT COUNT(*) FROM users WHERE alliance = ?", (alliance_id,))
            users_count = self.c_users.fetchone()[0]

            self.c_settings.execute("SELECT COUNT(*) FROM adminserver WHERE alliances_id = ?", (alliance_id,))
            admin_server_count = self.c_settings.fetchone()[0]

            self.c_giftcode.execute("SELECT COUNT(*) FROM giftcode_channel WHERE alliance_id = ?", (alliance_id,))
            gift_channels_count = self.c_giftcode.fetchone()[0]

            self.c_giftcode.execute("SELECT COUNT(*) FROM giftcodecontrol WHERE alliance_id = ?", (alliance_id,))
            gift_code_control_count = self.c_giftcode.fetchone()[0]

            confirm_embed = discord.Embed(
                title=f"⚠️ {_('confirm_alliance_deletion', 'ALLIANCE')}",
                description=(
                    f"{_('confirm_delete_alliance', 'ALLIANCE')}\n\n"
                    f"**{_('alliance_details', 'ALLIANCE')}:**\n"
                    f"🛡️ **{_('alliance_name', 'ALLIANCE')}:** {alliance_name}\n"
                    f"🔢 **{_('alliance_id', 'ALLIANCE')}:** {alliance_id}\n"
                    f"👥 **{_('members', 'ALLIANCE')}:** {users_count}\n\n"
                    f"**{_('data_to_be_deleted', 'ALLIANCE')}:**\n"
                    f"⚙️ {_('alliance_settings', 'ALLIANCE')}: {settings_count}\n"
                    f"👥 {_('user_records', 'ALLIANCE')}: {users_count}\n"
                    f"🏰 {_('admin_server_records', 'ALLIANCE')}: {admin_server_count}\n"
                    f"📢 {_('gift_channels', 'ALLIANCE')}: {gift_channels_count}\n"
                    f"📊 {_('gift_code_controls', 'ALLIANCE')}: {gift_code_control_count}\n\n"
                    f"**⚠️ {_('warning_action_cannot_be_undone', 'ALLIANCE')}**"
                ),
                color=discord.Color.red()
            )
            
            confirm_view = discord.ui.View(timeout=60)
            
            async def confirm_callback(button_interaction: discord.Interaction):
                try:
                    if (button_interaction.guild_id != guild_id
                            or button_interaction.user.id != owner_id):
                        await button_interaction.response.send_message("請由原操作者於原伺服器重新開啟刪除選單。", ephemeral=True)
                        return
                    if not await check_permission(button_interaction, admin_only=True):
                        return
                    self.c.execute("SELECT name FROM alliance_list WHERE alliance_id=? AND discord_server_id=?", (alliance_id, guild_id))
                    if self.c.fetchone() != (alliance_name,):
                        await button_interaction.response.send_message("聯盟已變更，請重新開啟刪除選單。", ephemeral=True)
                        return
                    # Commit the permission revocation before deleting the alliance.
                    # If a later legacy cleanup fails, access remains restricted.
                    admin_server_count = revoke_alliance_grants(self.conn_settings, alliance_id)
                    self.c.execute("DELETE FROM alliance_list WHERE alliance_id = ? AND discord_server_id = ?", (alliance_id, guild_id))
                    alliance_count = self.c.rowcount
                    if alliance_count != 1:
                        self.conn.rollback()
                        await button_interaction.response.send_message(
                            "聯盟已變更，已停止刪除；請核對授權。", ephemeral=True)
                        return

                    self.c.execute("DELETE FROM alliancesettings WHERE alliance_id = ?", (alliance_id,))
                    admin_settings_count = self.c.rowcount
                    
                    self.conn.commit()

                    self.c_users.execute("DELETE FROM users WHERE alliance = ?", (alliance_id,))
                    users_count_deleted = self.c_users.rowcount
                    self.conn_users.commit()

                    self.c_giftcode.execute("DELETE FROM giftcode_channel WHERE alliance_id = ?", (alliance_id,))
                    gift_channels_count = self.c_giftcode.rowcount

                    self.c_giftcode.execute("DELETE FROM giftcodecontrol WHERE alliance_id = ?", (alliance_id,))
                    gift_code_control_count = self.c_giftcode.rowcount
                    
                    self.conn_giftcode.commit()

                    cleanup_embed = discord.Embed(
                        title=f"✅ {_('alliance_deleted', 'ALLIANCE', alliance_name=alliance_name)}",
                        description=(
                            f"{_('alliance_successfully_deleted', 'ALLIANCE')}\n\n"
                            f"**{_('cleaned_up_data', 'ALLIANCE')}:**\n"
                            f"🛡️ {_('alliance_records', 'ALLIANCE')}: {alliance_count}\n"
                            f"👥 {_('users_removed', 'ALLIANCE')}: {users_count_deleted}\n"
                            f"⚙️ {_('alliance_settings', 'ALLIANCE')}: {admin_settings_count}\n"
                            f"🏰 {_('admin_server_records', 'ALLIANCE')}: {admin_server_count}\n"
                            f"📢 {_('gift_channels', 'ALLIANCE')}: {gift_channels_count}\n"
                            f"📊 {_('gift_code_controls', 'ALLIANCE')}: {gift_code_control_count}"
                        ),
                        color=discord.Color.green()
                    )
                    cleanup_embed.set_footer(text="所有相關數據已成功移除")
                    cleanup_embed.timestamp = discord.utils.utcnow()
                    
                    await button_interaction.response.edit_message(embed=cleanup_embed, view=None)
                    
                except Exception as e:
                    for conn in (self.conn, self.conn_users, self.conn_giftcode):
                        if conn.in_transaction:
                            conn.rollback()
                    print(f"Alliance deletion incomplete: {type(e).__name__}")
                    error_embed = discord.Embed(
                        title="❌ 錯誤",
                        description="刪除聯盟未完整完成。聯盟授權可能已安全撤銷，請先核對資料與權限再操作。",
                        color=discord.Color.red()
                    )
                    await button_interaction.response.edit_message(embed=error_embed, view=None)

            async def cancel_callback(button_interaction: discord.Interaction):
                cancel_embed = discord.Embed(
                    title=f"❌ 刪除已取消",
                    description="聯盟刪除已取消",
                    color=discord.Color.grey()
                )
                await button_interaction.response.edit_message(embed=cancel_embed, view=None)

            confirm_button = discord.ui.Button(
                label="確認", 
                style=discord.ButtonStyle.danger
            )
            cancel_button = discord.ui.Button(
                label="取消", 
                style=discord.ButtonStyle.grey
            )
            confirm_button.callback = confirm_callback
            cancel_button.callback = cancel_callback
            confirm_view.add_item(confirm_button)
            confirm_view.add_item(cancel_button)

            await interaction.response.edit_message(embed=confirm_embed, view=confirm_view)

        except Exception as e:
            print(f"Error in alliance_delete_callback: {e}")
            error_embed = discord.Embed(
                title="❌ 錯誤",
                description="處理刪除時發生錯誤",
                color=discord.Color.red()
            )
            if not interaction.response.is_done():
                await interaction.response.send_message(embed=error_embed, ephemeral=True)
            else:
                await interaction.followup.send(embed=error_embed, ephemeral=True)

    async def show_main_menu(self, interaction: discord.Interaction):
        await self._show_settings_menu(interaction, from_button=True)

    async def set_global_gift_channel(self, interaction: discord.Interaction):
        """設定全域禮品碼頻道 - 所有聯盟共用同一個頻道"""
        try:
            # 先查詢當前設定
            self.c_settings.execute("SELECT global_gift_code_channel FROM botsettings WHERE id = 1")
            result = self.c_settings.fetchone()
            current_channel_id = result[0] if result and result[0] else None
            
            # 顯示當前設定
            if current_channel_id:
                try:
                    current_channel = self.bot.get_channel(int(current_channel_id))
                    channel_info = f"<#{current_channel_id}>" if current_channel else f"ID: {current_channel_id} (頻道已刪除)"
                except:
                    channel_info = f"ID: {current_channel_id}"
            else:
                channel_info = "未設定"
            
            embed = discord.Embed(
                title="🎁 設定全域禮品碼頻道",
                description=(
                    f"**目前設定：** {channel_info}\n\n"
                    f"**功能說明：**\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"• 所有聯盟共用同一個禮品碼頻道\n"
                    f"• 機器人會自動監聽該頻道的禮品碼\n"
                    f"• 自動為所有已啟用的聯盟兌換\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n\n"
                    f"**設定方式：**\n"
                    f"1️⃣ 點擊下方「設定頻道」按鈕\n"
                    f"2️⃣ 在下一則訊息中提及 (#頻道)\n"
                    f"3️⃣ 機器人會自動開始監聽\n\n"
                    f"💡 提示：也可以點擊「清除設定」來取消全域監聽"
                ),
                color=discord.Color.blue()
            )
            
            # 建立按鈕
            view = discord.ui.View(timeout=300)
            
            set_button = discord.ui.Button(
                label="設定頻道",
                emoji="✅",
                style=discord.ButtonStyle.success,
                custom_id="set_global_channel"
            )
            
            clear_button = discord.ui.Button(
                label="清除設定",
                emoji="🗑️",
                style=discord.ButtonStyle.danger,
                custom_id="clear_global_channel",
                disabled=(current_channel_id is None)
            )
            
            back_button = discord.ui.Button(
                label="返回",
                emoji="🔙",
                style=discord.ButtonStyle.secondary,
                custom_id="back_to_other_features"
            )
            
            async def set_callback(button_interaction: discord.Interaction):
                await button_interaction.response.send_message(
                    "請在接下來的訊息中 **提及要監聽的頻道** (例如：#禮品碼頻道)\n\n"
                    "⏱️ 60 秒內有效",
                    ephemeral=True
                )
                
                def check(m):
                    return (m.author.id == button_interaction.user.id and 
                           m.channel.id == button_interaction.channel.id and
                           len(m.channel_mentions) > 0)
                
                try:
                    msg = await self.bot.wait_for('message', timeout=60.0, check=check)
                    channel = msg.channel_mentions[0]
                    
                    # 更新資料庫
                    self.c_settings.execute(
                        "UPDATE botsettings SET global_gift_code_channel = ? WHERE id = 1",
                        (str(channel.id),)
                    )
                    self.conn_settings.commit()
                    
                    success_embed = discord.Embed(
                        title="✅ 設定成功",
                        description=(
                            f"**全域禮品碼頻道已設定為：** {channel.mention}\n\n"
                            f"🤖 機器人現在會監聽此頻道\n"
                            f"🎁 自動為所有啟用的聯盟兌換禮品碼"
                        ),
                        color=discord.Color.green()
                    )
                    
                    await button_interaction.followup.send(embed=success_embed, ephemeral=True)
                    
                    # 刪除用戶的提及訊息
                    try:
                        await msg.delete()
                    except:
                        pass
                    
                    # 重新顯示設定頁面
                    await self.set_global_gift_channel(interaction)
                    
                except TimeoutError:
                    await button_interaction.followup.send("⏰ 操作超時，請重新設定。", ephemeral=True)
                except Exception as e:
                    print(f"Error in set_callback: {e}")
                    await button_interaction.followup.send(f"❌ 設定失敗：{str(e)}", ephemeral=True)
            
            async def clear_callback(button_interaction: discord.Interaction):
                # 清除設定
                self.c_settings.execute(
                    "UPDATE botsettings SET global_gift_code_channel = NULL WHERE id = 1"
                )
                self.conn_settings.commit()
                
                success_embed = discord.Embed(
                    title="✅ 已清除設定",
                    description="全域禮品碼頻道監聽已停用",
                    color=discord.Color.green()
                )
                
                await button_interaction.response.send_message(embed=success_embed, ephemeral=True)
                
                # 重新顯示設定頁面
                await self.set_global_gift_channel(interaction)
            
            async def back_callback(button_interaction: discord.Interaction):
                other_features_cog = self.bot.get_cog("OtherFeatures")
                if other_features_cog:
                    await other_features_cog.show_other_features_menu(button_interaction)
                else:
                    await button_interaction.response.send_message("❌ 無法返回其他功能選單", ephemeral=True)
            
            set_button.callback = set_callback
            clear_button.callback = clear_callback
            back_button.callback = back_callback
            
            view.add_item(set_button)
            view.add_item(clear_button)
            view.add_item(back_button)
            
            try:
                await interaction.response.edit_message(embed=embed, view=view)
            except discord.InteractionResponded:
                await interaction.edit_original_response(embed=embed, view=view)
            except Exception as e:
                print(f"Error in set_global_gift_channel: {e}")
                if not interaction.response.is_done():
                    await interaction.response.send_message(
                        "❌ 顯示設定頁面時發生錯誤",
                        ephemeral=True
                    )
        except Exception as e:
            print(f"Error in set_global_gift_channel: {e}")
            import traceback
            traceback.print_exc()
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    f"❌ 設定全域禮品碼頻道時發生錯誤：{str(e)}",
                    ephemeral=True
                )

class PaginatedDeleteView(discord.ui.View):
    def __init__(self, pages, original_callback):
        super().__init__(timeout=7200)
        self.current_page = 0
        self.pages = pages
        self.original_callback = original_callback
        self.total_pages = len(pages)
        self.update_view()

    def update_view(self):
        self.clear_items()
        
        select = discord.ui.Select(
            placeholder=f"Select alliance to delete ({self.current_page + 1}/{self.total_pages})",
            options=self.pages[self.current_page]
        )
        select.callback = self.original_callback
        self.add_item(select)
        
        previous_button = discord.ui.Button(
            label="◀️",
            style=discord.ButtonStyle.grey,
            custom_id="previous",
            disabled=(self.current_page == 0)
        )
        previous_button.callback = self.previous_callback
        self.add_item(previous_button)

        next_button = discord.ui.Button(
            label="▶️",
            style=discord.ButtonStyle.grey,
            custom_id="next",
            disabled=(self.current_page == len(self.pages) - 1)
        )
        next_button.callback = self.next_callback
        self.add_item(next_button)

    async def previous_callback(self, interaction: discord.Interaction):
        self.current_page = (self.current_page - 1) % len(self.pages)
        self.update_view()
        
        embed = discord.Embed(
            title=f"🗑️ 刪除聯盟",
            description=(
                f"**警告：刪除聯盟將移除所有相關數據**\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"1️⃣ 從下拉選單選擇要刪除的聯盟\n"
                f"2️⃣ 使用 ◀️ ▶️ 按鈕瀏覽頁面\n\n"
                f"**目前頁面：** {self.current_page + 1}/{self.total_pages}\n"
                f"**總聯盟數：** {sum(len(page) for page in self.pages)}\n"
                f"━━━━━━━━━━━━━━━━━━━━━━"
            ),
            color=discord.Color.red()
        )
        embed.set_footer(text=_("warning_deleting_alliance_remove_data", "ALLIANCE"))
        await interaction.response.edit_message(embed=embed, view=self)

    async def next_callback(self, interaction: discord.Interaction):
        self.current_page = (self.current_page + 1) % len(self.pages)
        self.update_view()
        
        embed = discord.Embed(
            title=f"🗑️ 刪除聯盟",
            description=(
                f"**警告：刪除聯盟將移除所有相關數據**\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"1️⃣ 從下拉選單選擇要刪除的聯盟\n"
                f"2️⃣ 使用 ◀️ ▶️ 按鈕瀏覽頁面\n\n"
                f"**目前頁面：** {self.current_page + 1}/{self.total_pages}\n"
                f"**總聯盟數：** {sum(len(page) for page in self.pages)}\n"
                f"━━━━━━━━━━━━━━━━━━━━━━"
            ),
            color=discord.Color.red()
        )
        embed.set_footer(text=_("warning_deleting_alliance_remove_data", "ALLIANCE"))
        await interaction.response.edit_message(embed=embed, view=self)

async def setup(bot):
    """設定 Alliance cog"""
    import sqlite3
    conn = sqlite3.connect('db/alliance.sqlite')
    await bot.add_cog(Alliance(bot, conn))

# 為了其他 cog 的兼容性，添加缺失的 PaginatedChannelView
class PaginatedChannelView(discord.ui.View):
    """
    兼容性類 - 用於其他 cog 的依存關係
    實際功能已被簡化，不再需要複雜的頻道選擇
    """
    def __init__(self, *args, **kwargs):
        super().__init__(timeout=300)
        # 簡單實現以保持兼容性
        pass

