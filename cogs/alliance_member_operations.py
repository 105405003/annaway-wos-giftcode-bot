import discord
from discord.ext import commands
from discord import app_commands
import sqlite3
import asyncio
import logging
from i18n_manager import i18n, _
from utils.permissions import requires_annaway_role, requires_annaway_role_button
from .login_handler import LoginHandler
from .member_hub import open_member_hub, notice, STORE, permission_scope, registration_notice
from utils.member_management_v2 import RosterError
from utils.player_portal import PlayerStore

class AllianceMemberOperations(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        
        # 連接資料庫
        self.conn_alliance = sqlite3.connect('db/alliance.sqlite')
        self.c_alliance = self.conn_alliance.cursor()
        
        self.conn_users = sqlite3.connect('db/users.sqlite')
        self.c_users = self.conn_users.cursor()
        
        self.conn_settings = sqlite3.connect('db/settings.sqlite')
        self.c_settings = self.conn_settings.cursor()
        
        # Additive identity metadata only; existing member commands remain usable if unavailable.
        try:
            PlayerStore().ensure()
            logging.getLogger(__name__).info("Phase 14 player portal ready")
        except (sqlite3.Error, OSError):
            logging.getLogger(__name__).warning("Phase 14 player portal unavailable; existing roster unchanged")

        try:
            STORE.ensure_audit()
            logging.getLogger(__name__).info("Phase 15 roster audit ready")
        except (sqlite3.Error, OSError):
            logging.getLogger(__name__).warning("Phase 15 audit unavailable; managed mutations require audit on write")

        # 初始化 LoginHandler
        self.login_handler = LoginHandler()
        
        # 熔爐等級映射
        self.level_mapping = {
            31: "30-1", 32: "30-2", 33: "30-3", 34: "30-4",
            35: "FC 1", 36: "FC 1 - 1", 37: "FC 1 - 2", 38: "FC 1 - 3", 39: "FC 1 - 4",
            40: "FC 2", 41: "FC 2 - 1", 42: "FC 2 - 2", 43: "FC 2 - 3", 44: "FC 2 - 4",
            45: "FC 3", 46: "FC 3 - 1", 47: "FC 3 - 2", 48: "FC 3 - 3", 49: "FC 3 - 4",
            50: "FC 4", 51: "FC 4 - 1", 52: "FC 4 - 2", 53: "FC 4 - 3", 54: "FC 4 - 4",
            55: "FC 5", 56: "FC 5 - 1", 57: "FC 5 - 2", 58: "FC 5 - 3", 59: "FC 5 - 4",
            60: "FC 6", 61: "FC 6 - 1", 62: "FC 6 - 2", 63: "FC 6 - 3", 64: "FC 6 - 4",
            65: "FC 7", 66: "FC 7 - 1", 67: "FC 7 - 2", 68: "FC 7 - 3", 69: "FC 7 - 4",
            70: "FC 8", 71: "FC 8 - 1", 72: "FC 8 - 2", 73: "FC 8 - 3", 74: "FC 8 - 4",
            75: "FC 9", 76: "FC 9 - 1", 77: "FC 9 - 2", 78: "FC 9 - 3", 79: "FC 9 - 4",
            80: "FC 10", 81: "FC 10 - 1", 82: "FC 10 - 2", 83: "FC 10 - 3", 84: "FC 10 - 4"
        }
    
    @app_commands.command(name="add", description="新增成員到聯盟（所有人都可以使用）")
    @app_commands.describe(
        oper1="聯盟簡稱或名稱",
        oper2="玩家 FID", state="目前州別（必填，例 4534）", nickname="遊戲暱稱"
    )
    async def add_command(self, interaction: discord.Interaction, oper1: str, oper2: str, state: str = "", nickname: str = ""):
        """New registration or authorized transfer / review request."""
        try:
            if interaction.guild_id is None:
                raise RosterError("請在伺服器頻道使用 /add。")
            aid = STORE.resolve_alliance(interaction.guild_id, oper1)
            if not nickname:
                outcome = STORE.register_legacy(interaction.guild_id, aid, oper2, state or None, actor=interaction.user.id)
                await notice(interaction, "此 FID 已在聯盟登記。" if outcome=="existing" else "✅ 已登記州別；暱稱待補，可於 /members 編輯。")
                return
            if not state:
                raise RosterError("請填寫實際州別；不使用聯盟州別猜測。")
            try:
                allowed = permission_scope(interaction)
                admin = True
            except RosterError:
                admin, allowed = False, None
            outcome = STORE.register(interaction.guild_id, aid, oper2, nickname, state,
                                     actor=interaction.user.id, admin=admin, allowed=allowed)
            await notice(interaction, registration_notice(outcome))
        except (RosterError, sqlite3.Error) as exc:
            await notice(interaction, str(exc) if isinstance(exc, RosterError) else "資料庫暫時無法寫入，請稍後重試。")

    @app_commands.command(name="members", description="成員中心：搜尋、州別、新增與管理")
    async def members_command(self, interaction: discord.Interaction):
        await open_member_hub(interaction)

    @app_commands.command(name="member_history", description="成員異動紀錄：新增、移轉、編輯及移除（管理員）")
    async def member_history_command(self, interaction: discord.Interaction):
        from .member_history_hub import open_member_history
        await open_member_history(interaction)

    @app_commands.command(name="player", description="我的玩家中心：登記角色、申請進度與本人禮品碼紀錄")
    async def player_command(self, interaction: discord.Interaction):
        from .player_hub import open_player_hub
        await open_player_hub(interaction)

    @app_commands.command(name="player_review", description="玩家身分審核與綁定管理（管理員）")
    async def player_review_command(self, interaction: discord.Interaction):
        from .player_hub import open_player_hub
        await open_player_hub(interaction, admin=True)

    async def get_admin_alliances(self, user_id: int, guild_id: int):
        """Legacy callers use the same guild-scoped roster policy."""
        from types import SimpleNamespace
        guild = self.bot.get_guild(guild_id)
        member = guild.get_member(user_id) if guild else None
        if member is None:
            return [], [], False
        try:
            allowed = permission_scope(SimpleNamespace(user=member, guild_id=guild_id))
            alliances = [(r["alliance_id"], r["name"]) for r in STORE.alliances_for(guild_id, allowed)]
            return alliances, alliances if allowed is not None else [], allowed is None
        except (RosterError, sqlite3.Error):
            return [], [], False

    async def handle_member_operations(self, interaction: discord.Interaction):
        await open_member_hub(interaction)


class MemberOperationsView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=300)
        self.cog = cog
        self.bot = cog.bot

    @discord.ui.button(label=_("add_member", "BUTTON"), emoji="➕", style=discord.ButtonStyle.success, row=0)
    async def add_member_button(self, button_interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_alliance_selection(button_interaction, "add")

    @discord.ui.button(label=_("remove_member", "BUTTON"), emoji="➖", style=discord.ButtonStyle.danger, row=0)
    async def remove_member_button(self, button_interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_alliance_selection(button_interaction, "remove")

    @discord.ui.button(label=_("transfer_member", "BUTTON"), emoji="🔄", style=discord.ButtonStyle.primary, row=0)
    async def transfer_member_button(self, button_interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_alliance_selection(button_interaction, "transfer")

    @discord.ui.button(label=_("view_members", "BUTTON"), emoji="📋", style=discord.ButtonStyle.primary, row=1)
    async def view_members_button(self, button_interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_alliance_selection(button_interaction, "view")

    @discord.ui.button(label=_("update_member_info", "BUTTON"), emoji="🔄", style=discord.ButtonStyle.secondary, row=1)
    async def update_members_button(self, button_interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_alliance_selection(button_interaction, "update")

    @discord.ui.button(label=_("main_menu", "BUTTON"), emoji="🏠", style=discord.ButtonStyle.secondary, row=2)
    async def main_menu_button(self, button_interaction: discord.Interaction, button: discord.ui.Button):
        try:
            alliance_cog = button_interaction.client.get_cog("Alliance")
            if alliance_cog:
                await alliance_cog._show_settings_menu(button_interaction, from_button=True)
            else:
                await button_interaction.response.send_message(
                    "❌ 無法載入主選單",
                    ephemeral=True
                )
        except Exception as e:
            if not any(error_code in str(e) for error_code in ["10062", "40060", "InteractionResponded"]):
                print(f"Error in main_menu_button: {e}")
            pass

    async def _handle_alliance_selection(self, button_interaction, context):
        """處理聯盟選擇"""
        try:
            # Defer immediately to prevent timeout
            if not button_interaction.response.is_done():
                await button_interaction.response.defer(ephemeral=True)
            
            alliances, _, _ = await self.cog.get_admin_alliances(
                button_interaction.user.id,
                button_interaction.guild_id
            )
            
            if not alliances:
                await button_interaction.followup.send(
                    "❌ 沒有可用的聯盟",
                    ephemeral=True
                )
                return
            
            # 為每個聯盟添加成員數量
            alliances_with_counts = []
            for alliance_id, name in alliances:
                self.cog.c_users.execute(
                    "SELECT COUNT(*) FROM users WHERE alliance = ?",
                    (str(alliance_id),)
                )
                count = self.cog.c_users.fetchone()[0]
                alliances_with_counts.append((alliance_id, name, count))
            
            # 創建選擇聯盟的介面
            view = AllianceSelectView(alliances_with_counts, self.cog, context=context)
            
            title_map = {
                "add": "➕ 新增成員",
                "remove": "➖ 移除成員",
                "transfer": "🔄 轉移成員",
                "view": "📋 查看成員",
                "update": "🔄 更新成員資訊"
            }
            
            embed = discord.Embed(
                title=title_map.get(context, "👥 成員操作"),
                description="請選擇聯盟：",
                color=discord.Color.blue()
            )
            await button_interaction.followup.send(embed=embed, view=view, ephemeral=True)
            
        except Exception as e:
            print(f"Error in _handle_alliance_selection: {e}")
            import traceback
            traceback.print_exc()
            error_msg = "❌ 處理時發生錯誤"
            try:
                if not button_interaction.response.is_done():
                    await button_interaction.response.send_message(error_msg, ephemeral=True)
                else:
                    await button_interaction.followup.send(error_msg, ephemeral=True)
            except Exception:
                # 避免 nested 錯誤
                pass


class AllianceSelectView(discord.ui.View):
    def __init__(self, alliances_with_counts, cog=None, page=0, context="add"):
        super().__init__(timeout=300)
        self.alliances = alliances_with_counts
        self.cog = cog
        self.page = page
        self.context = context
        self.max_page = (len(alliances_with_counts) - 1) // 23 if alliances_with_counts else 0
        self.current_select = None
        self.callback = None
        self.update_select_menu()

    def update_select_menu(self):
        # Keep up to two gift-workflow bulk options on every page.
        extra = [o for o in self.current_select.options if not str(o.value).isdigit()] if self.current_select else []
        # 移除舊的選單
        for item in self.children[:]:
            if isinstance(item, discord.ui.Select):
                self.remove_item(item)

        start_idx = self.page * 23
        end_idx = min(start_idx + 23, len(self.alliances))
        current_alliances = self.alliances[start_idx:end_idx]

        select = discord.ui.Select(
            placeholder=f"🏰 選擇聯盟... (第 {self.page + 1}/{self.max_page + 1} 頁)",
            options=extra[:2] + [
                discord.SelectOption(
                    label=f"{name[:50]}",
                    value=str(alliance_id),
                    description=f"ID: {alliance_id} | 成員: {count}",
                    emoji="🏰"
                ) for alliance_id, name, count in current_alliances
            ]
        )
        
        async def select_callback(interaction: discord.Interaction):
            try:
                if self.callback is not None:
                    allowed = permission_scope(interaction)
                    current = {a["alliance_id"] for a in STORE.alliances_for(interaction.guild_id, allowed)}
                    value = select.values[0]
                    if (value.isdigit() and int(value) not in current) or (not value.isdigit() and not {a[0] for a in self.alliances} <= current):
                        await notice(interaction, "聯盟權限或名單已變更，請重新開啟選單。")
                        return
                    await self.callback(interaction)
                else:
                    await open_member_hub(interaction)

            except Exception as e:
                print(f"Error in select_callback: {e}")
                if not interaction.response.is_done():
                    await interaction.response.send_message(
                        "❌ 處理選擇時發生錯誤",
                        ephemeral=True
                    )
        
        select.callback = select_callback
        self.current_select = select
        self.add_item(select)
        
        # 更新翻頁按鈕狀態
        if hasattr(self, 'prev_button'):
            self.prev_button.disabled = self.page == 0
        if hasattr(self, 'next_button'):
            self.next_button.disabled = self.page == self.max_page
    
    @discord.ui.button(label="◀️", style=discord.ButtonStyle.secondary, row=1)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        """上一頁按鈕"""
        self.page = max(0, self.page - 1)
        self.update_select_menu()
        await interaction.response.edit_message(view=self)
    
    @discord.ui.button(label="▶️", style=discord.ButtonStyle.secondary, row=1)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        """下一頁按鈕"""
        self.page = min(self.max_page, self.page + 1)
        self.update_select_menu()
        await interaction.response.edit_message(view=self)

    async def show_members_for_alliance(self, interaction, alliance_id):
        """顯示特定聯盟的成員列表"""
        try:
            cog = interaction.client.get_cog("AllianceMemberOperations")
            if not cog:
                await interaction.response.send_message(
                    "❌ 系統錯誤",
                    ephemeral=True
                )
                return
            
            # 獲取聯盟名稱（驗證 guild）
            guild_id = interaction.guild.id if interaction.guild else -1
            cog.c_alliance.execute(
                "SELECT name FROM alliance_list WHERE alliance_id = ? AND discord_server_id = ?",
                (alliance_id, guild_id)
            )
            alliance_result = cog.c_alliance.fetchone()
            if not alliance_result:
                await interaction.response.send_message("❌ 找不到聯盟或您無權查看", ephemeral=True)
                return
            alliance_name = alliance_result[0]
            
            # 獲取成員列表
            cog.c_users.execute(
                "SELECT fid, nickname, furnace_lv FROM users WHERE alliance = ? ORDER BY furnace_lv DESC, nickname",
                (str(alliance_id),)
            )
            members = cog.c_users.fetchall()
            
            if not members:
                await interaction.response.send_message(
                    f"ℹ️ 聯盟 **{alliance_name}** 目前沒有成員",
                    ephemeral=True
                )
                return
            
            # 使用分頁視圖顯示成員
            view = MemberListPaginationView(members, alliance_name, cog)
            embed = view.create_embed()
            
            await interaction.response.edit_message(embed=embed, view=view)
            
        except Exception as e:
            print(f"Error showing members: {e}")
            import traceback
            traceback.print_exc()
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message(
                        "❌ 查看成員時發生錯誤",
                        ephemeral=True
                    )
            except:
                pass
    
    async def show_members_for_removal(self, interaction, alliance_id):
        """顯示可移除的成員列表"""
        try:
            cog = interaction.client.get_cog("AllianceMemberOperations")
            if not cog:
                await interaction.response.send_message(
                    "❌ 系統錯誤",
                    ephemeral=True
                )
                return
            
            # 獲取聯盟名稱（驗證 guild）
            guild_id = interaction.guild.id if interaction.guild else -1
            cog.c_alliance.execute(
                "SELECT name FROM alliance_list WHERE alliance_id = ? AND discord_server_id = ?",
                (alliance_id, guild_id)
            )
            alliance_result = cog.c_alliance.fetchone()
            if not alliance_result:
                await interaction.response.send_message("❌ 找不到聯盟或您無權操作", ephemeral=True)
                return
            alliance_name = alliance_result[0]
            
            # 獲取成員列表
            cog.c_users.execute(
                "SELECT fid, nickname, furnace_lv FROM users WHERE alliance = ? ORDER BY furnace_lv DESC, nickname",
                (str(alliance_id),)
            )
            members = cog.c_users.fetchall()
            
            if not members:
                await interaction.response.send_message(
                    f"ℹ️ 聯盟 **{alliance_name}** 目前沒有成員",
                    ephemeral=True
                )
                return
            
            # 創建成員選擇介面
            view = MemberSelectView(members, alliance_name, alliance_id, cog, context="remove")
            embed = discord.Embed(
                title=f"➖ {alliance_name} - 選擇要移除的成員",
                description=f"共有 {len(members)} 名成員\n請選擇要移除的成員：",
                color=discord.Color.red()
            )
            
            await interaction.response.edit_message(embed=embed, view=view)
            
        except Exception as e:
            print(f"Error showing members for removal: {e}")
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ 載入成員列表時發生錯誤",
                    ephemeral=True
                )
    
    async def show_members_for_transfer(self, interaction, alliance_id):
        """顯示可轉移的成員列表"""
        try:
            cog = interaction.client.get_cog("AllianceMemberOperations")
            if not cog:
                await interaction.response.send_message(
                    "❌ 系統錯誤",
                    ephemeral=True
                )
                return
            
            # 獲取聯盟名稱（驗證 guild）
            guild_id = interaction.guild.id if interaction.guild else -1
            cog.c_alliance.execute(
                "SELECT name FROM alliance_list WHERE alliance_id = ? AND discord_server_id = ?",
                (alliance_id, guild_id)
            )
            alliance_result = cog.c_alliance.fetchone()
            if not alliance_result:
                await interaction.response.send_message("❌ 找不到聯盟或您無權操作", ephemeral=True)
                return
            alliance_name = alliance_result[0]
            
            # 獲取成員列表
            cog.c_users.execute(
                "SELECT fid, nickname, furnace_lv FROM users WHERE alliance = ? ORDER BY furnace_lv DESC, nickname",
                (str(alliance_id),)
            )
            members = cog.c_users.fetchall()
            
            if not members:
                await interaction.response.send_message(
                    f"ℹ️ 聯盟 **{alliance_name}** 目前沒有成員",
                    ephemeral=True
                )
                return
            
            # 創建成員選擇介面
            view = MemberSelectView(members, alliance_name, alliance_id, cog, context="transfer")
            embed = discord.Embed(
                title=f"🔄 {alliance_name} - 選擇要轉移的成員",
                description=f"共有 {len(members)} 名成員\n請選擇要轉移的成員：",
                color=discord.Color.blue()
            )
            
            await interaction.response.edit_message(embed=embed, view=view)
            
        except Exception as e:
            print(f"Error showing members for transfer: {e}")
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ 載入成員列表時發生錯誤",
                    ephemeral=True
                )
    
    async def update_alliance_members(self, interaction, alliance_id):
        await open_member_hub(interaction)


class AddMemberModal(discord.ui.Modal):
    def __init__(self, alliance_id):
        super().__init__(title=_("add_member", "BUTTON"))
        self.alliance_id = alliance_id
        
        self.uid_input = discord.ui.TextInput(
            label=_("fid_player_id", "LABEL"),
            placeholder="多個 FID 請用逗號分隔，例如: 12345,67890,11111",
            required=True,
            min_length=1,
            max_length=500,
            style=discord.TextStyle.paragraph
        )
        self.add_item(self.uid_input)
    
    async def on_submit(self, interaction: discord.Interaction):
        await notice(interaction, "此舊版表單已停用。請使用 /members 重新登記成員。")


class MemberSelectView(discord.ui.View):
    def __init__(self, members, alliance_name, alliance_id, cog, page=0, context="remove"):
        super().__init__(timeout=300)
        self.members = members
        self.alliance_name = alliance_name
        self.alliance_id = alliance_id
        self.cog = cog
        self.page = page
        self.context = context
        self.max_page = (len(members) - 1) // 25 if members else 0
        self.update_select_menu()
    
    def update_select_menu(self):
        # 移除舊的選單
        for item in self.children[:]:
            if isinstance(item, discord.ui.Select):
                self.remove_item(item)
        
        start_idx = self.page * 25
        end_idx = min(start_idx + 25, len(self.members))
        current_members = self.members[start_idx:end_idx]
        
        select = discord.ui.Select(
            placeholder=f"👤 選擇成員... (第 {self.page + 1}/{self.max_page + 1} 頁)",
            options=[
                discord.SelectOption(
                    label=f"{nickname if nickname else f'玩家 {fid}'}",
                    value=str(fid),
                    description=f"FID: {fid} | Lv: {furnace_lv if furnace_lv else 'N/A'}",
                    emoji="👤"
                ) for fid, nickname, furnace_lv in current_members
            ]
        )
        
        async def select_callback(interaction: discord.Interaction):
            try:
                selected_fid = int(select.values[0])
                
                if self.context == "remove":
                    await self.handle_remove(interaction, selected_fid)
                elif self.context == "transfer":
                    await self.handle_transfer(interaction, selected_fid)
                    
            except Exception as e:
                print(f"Error in member select_callback: {e}")
                if not interaction.response.is_done():
                    await interaction.response.send_message(
                        "❌ 處理選擇時發生錯誤",
                        ephemeral=True
                    )
        
        select.callback = select_callback
        self.add_item(select)
        
        # 更新翻頁按鈕狀態
        if hasattr(self, 'prev_button'):
            self.prev_button.disabled = self.page == 0
        if hasattr(self, 'next_button'):
            self.next_button.disabled = self.page == self.max_page
    
    @discord.ui.button(label="◀️", style=discord.ButtonStyle.secondary, row=1)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        """上一頁按鈕"""
        self.page = max(0, self.page - 1)
        self.update_select_menu()
        await interaction.response.edit_message(view=self)
    
    @discord.ui.button(label="▶️", style=discord.ButtonStyle.secondary, row=1)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        """下一頁按鈕"""
        self.page = min(self.max_page, self.page + 1)
        self.update_select_menu()
        await interaction.response.edit_message(view=self)
    
    async def handle_remove(self, interaction, fid):
        """處理移除成員"""
        try:
            # 獲取成員資訊
            self.cog.c_users.execute(
                "SELECT nickname FROM users WHERE fid = ?",
                (fid,)
            )
            result = self.cog.c_users.fetchone()
            member_name = result[0] if result and result[0] else f"玩家 {fid}"
            
            # 創建確認介面
            embed = discord.Embed(
                title="⚠️ 確認移除",
                description=f"確定要從 **{self.alliance_name}** 移除以下成員嗎？\n\n👤 **{member_name}**\n🆔 **FID:** {fid}",
                color=discord.Color.orange()
            )
            
            view = ConfirmView(fid, self.alliance_id, self.cog, member_name, context="remove")
            await interaction.response.edit_message(embed=embed, view=view)
            
        except Exception as e:
            print(f"Error in handle_remove: {e}")
            await interaction.response.send_message(
                "❌ 處理移除時發生錯誤",
                ephemeral=True
            )
    
    async def handle_transfer(self, interaction, fid):
        """處理轉移成員"""
        try:
            # 獲取成員資訊
            self.cog.c_users.execute(
                "SELECT nickname FROM users WHERE fid = ?",
                (fid,)
            )
            result = self.cog.c_users.fetchone()
            member_name = result[0] if result and result[0] else f"玩家 {fid}"
            
            # 獲取所有聯盟（排除當前聯盟）
            alliances, _, _ = await self.cog.get_admin_alliances(
                interaction.user.id,
                interaction.guild_id
            )
            
            # 過濾掉當前聯盟並添加成員數量
            target_alliances_with_counts = []
            for alliance_id, name in alliances:
                if alliance_id != self.alliance_id:
                    # 獲取成員數量
                    self.cog.c_users.execute(
                        "SELECT COUNT(*) FROM users WHERE alliance = ?",
                        (str(alliance_id),)
                    )
                    count = self.cog.c_users.fetchone()[0]
                    target_alliances_with_counts.append((alliance_id, name, count))
            
            if not target_alliances_with_counts:
                await interaction.response.send_message(
                    "❌ 沒有其他可轉移的聯盟",
                    ephemeral=True
                )
                return
            
            # 創建目標聯盟選擇介面
            embed = discord.Embed(
                title="🔄 選擇目標聯盟",
                description=f"將 **{member_name}** (FID: {fid}) 轉移到：",
                color=discord.Color.blue()
            )
            
            view = TargetAllianceSelectView(target_alliances_with_counts, fid, self.alliance_id, self.cog, member_name)
            await interaction.response.edit_message(embed=embed, view=view)
            
        except Exception as e:
            print(f"Error in handle_transfer: {e}")
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ 處理轉移時發生錯誤",
                    ephemeral=True
                )


class ConfirmView(discord.ui.View):
    def __init__(self, fid, alliance_id, cog, member_name, context="remove"):
        super().__init__(timeout=60)
        self.fid = fid
        self.alliance_id = alliance_id
        self.cog = cog
        self.member_name = member_name
        self.context = context
    
    @discord.ui.button(label=_("confirm", "BUTTON"), style=discord.ButtonStyle.danger, emoji="✅")
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await notice(interaction, "舊版移除表單已停用。請使用 /members 重新確認成員。")
    
    @discord.ui.button(label=_("cancel", "BUTTON"), style=discord.ButtonStyle.secondary, emoji="❌")
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title=_("operation_cancelled", "TITLE"),
            description=_("remove_operation_cancelled", "DESCRIPTION"),
            color=discord.Color.grey()
        )
        await interaction.response.edit_message(embed=embed, view=None)


class TargetAllianceSelectView(discord.ui.View):
    def __init__(self, alliances, fid, source_alliance_id, cog, member_name, page=0):
        super().__init__(timeout=300)
        self.alliances = alliances
        self.fid = fid
        self.source_alliance_id = source_alliance_id
        self.cog = cog
        self.member_name = member_name
        self.page = page
        self.max_page = (len(alliances) - 1) // 25 if alliances else 0
        self.update_select_menu()
    
    def update_select_menu(self):
        self.clear_items()
        button = discord.ui.Button(label="開啟成員中心", style=discord.ButtonStyle.primary, custom_id="annaway_member:legacy_transfer")
        async def callback(interaction):
            await open_member_hub(interaction)
        button.callback = callback
        self.add_item(button)


class MemberListPaginationView(discord.ui.View):
    """成員列表分頁視圖"""
    def __init__(self, members, alliance_name, cog, page=0):
        super().__init__(timeout=300)
        self.members = members
        self.alliance_name = alliance_name
        self.cog = cog
        self.page = page
        self.items_per_page = 15
        self.max_page = (len(members) - 1) // self.items_per_page if members else 0
        self.update_buttons()
    
    def create_embed(self):
        """創建當前頁的 embed"""
        start_idx = self.page * self.items_per_page
        end_idx = min(start_idx + self.items_per_page, len(self.members))
        current_members = self.members[start_idx:end_idx]
        
        # 創建成員列表
        member_list = []
        for idx, (fid, nickname, furnace_lv) in enumerate(current_members, start=start_idx + 1):
            name = nickname if nickname else f"玩家 {fid}"
            level_display = self.cog.level_mapping.get(furnace_lv, str(furnace_lv)) if furnace_lv else "N/A"
            member_list.append(f"**{idx:02d}.** 👤 {name}\n└ 🔥 `{level_display}` | 🆔 `{fid}`\n")
        
        embed = discord.Embed(
            title=f"📋 {self.alliance_name} - 成員列表",
            description="".join(member_list) if member_list else "沒有成員",
            color=discord.Color.blue()
        )
        
        if self.max_page > 0:
            embed.set_footer(text=f"第 {self.page + 1}/{self.max_page + 1} 頁 | 總共 {len(self.members)} 名成員")
        else:
            embed.set_footer(text=f"總共 {len(self.members)} 名成員")
        
        return embed
    
    def update_buttons(self):
        """更新按鈕狀態"""
        # 清除舊按鈕
        self.clear_items()
        
        # 只有當有多頁時才顯示翻頁按鈕
        if self.max_page > 0:
            prev_button = discord.ui.Button(
                label="◀️",
                style=discord.ButtonStyle.secondary,
                disabled=(self.page == 0)
            )
            prev_button.callback = self.prev_page
            self.add_item(prev_button)
            
            next_button = discord.ui.Button(
                label="▶️",
                style=discord.ButtonStyle.secondary,
                disabled=(self.page == self.max_page)
            )
            next_button.callback = self.next_page
            self.add_item(next_button)
    
    async def prev_page(self, interaction: discord.Interaction):
        """上一頁"""
        self.page = max(0, self.page - 1)
        self.update_buttons()
        embed = self.create_embed()
        await interaction.response.edit_message(embed=embed, view=self)
    
    async def next_page(self, interaction: discord.Interaction):
        """下一頁"""
        self.page = min(self.max_page, self.page + 1)
        self.update_buttons()
        embed = self.create_embed()
        await interaction.response.edit_message(embed=embed, view=self)


async def setup(bot):
    await bot.add_cog(AllianceMemberOperations(bot))


