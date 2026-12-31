import discord
from discord.ext import commands, tasks
from discord import app_commands
import sqlite3
import asyncio
from datetime import datetime
from colorama import Fore, Style
import os
import traceback
import logging
from logging.handlers import RotatingFileHandler
from .login_handler import LoginHandler
from i18n_manager import i18n, _
from utils import PRODUCT_NAME
from permission_manager import permission_manager, PermissionLevel
from utils.permissions import requires_annaway_role

level_mapping = {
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

class Control(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.conn_alliance = sqlite3.connect('db/alliance.sqlite')
        self.conn_users = sqlite3.connect('db/users.sqlite')
        self.conn_changes = sqlite3.connect('db/changes.sqlite')
        self.cursor_changes = self.conn_changes.cursor()
        
        # Setup logger for alliance control
        self.logger = logging.getLogger('alliance_control')
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        
        # Clear existing handlers
        if self.logger.hasHandlers():
            self.logger.handlers.clear()
        
        # Create log directory if it doesn't exist
        os.makedirs('log', exist_ok=True)
        
        # Rotating file handler for alliance control logs
        # maxBytes = 1MB (1024 * 1024), backupCount = 1
        file_handler = RotatingFileHandler(
            'log/alliance_control.txt',
            maxBytes=1024*1024,  # 1MB
            backupCount=1,
            encoding='utf-8'
        )
        file_handler.setLevel(logging.INFO)
        
        # Formatter
        formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
        file_handler.setFormatter(formatter)
        
        self.logger.addHandler(file_handler)
        self.cursor_alliance = self.conn_alliance.cursor()
        self.cursor_users = self.conn_users.cursor()
        self.cursor_changes = self.conn_changes.cursor()
        
        self.conn_settings = sqlite3.connect('db/settings.sqlite')
        self.cursor_settings = self.conn_settings.cursor()
        self.cursor_settings.execute("""
            CREATE TABLE IF NOT EXISTS auto (
                id INTEGER PRIMARY KEY,
                value INTEGER DEFAULT 1
            )
        """)
        
        self.cursor_settings.execute("SELECT COUNT(*) FROM auto")
        if self.cursor_settings.fetchone()[0] == 0:
            self.cursor_settings.execute("INSERT INTO auto (value) VALUES (1)")
        self.conn_settings.commit()
        
        self.db_lock = asyncio.Lock()
        self.proxies = self.load_proxies()
        self.alliance_tasks = {}
        self.is_running = {}
        self.monitor_started = False
        
        # Initialize login handler for centralized queue management
        self.login_handler = LoginHandler()
        
        # Monthly update task
        self.monthly_update_task = None
        self.last_monthly_update = None
        self.monthly_update_in_progress = False

    def load_proxies(self):
        proxies = []
        if os.path.exists('proxy.txt'):
            with open('proxy.txt', 'r') as f:
                proxies = [f"socks4://{line.strip()}" for line in f if line.strip()]
        return proxies

    async def fetch_user_data(self, fid, proxy=None):
        """Fetch user data using the centralized login handler"""
        result = await self.login_handler.fetch_player_data(fid, use_proxy=proxy)
        
        if result['status'] == 'success':
            # Return in the old format for compatibility
            return {'data': result['data']}
        elif result['status'] == 'rate_limited':
            return 429
        elif result['status'] == 'not_found':
            return {'error': 'not_found', 'fid': fid}
        else:
            return {'error': result.get('error_message', 'Unknown error'), 'fid': fid}

    async def remove_invalid_fid(self, fid: str, reason: str):
        # Legacy API errors are not evidence of player deletion.
        self.logger.warning("Automatic member removal disabled; roster is unchanged")
        return False, None

    async def check_agslist(self, channel, alliance_id, interaction=None):
        # No legacy player API requests; do not modify any roster row.
        if interaction is not None:
            from .member_hub import notice
            await notice(interaction, "舊版遊戲資料同步已暫停，請使用 /members 管理實際州別。")
        return False

    async def send_embed(self, channel, title, description, color, footer):
        if isinstance(description, str):
            description = [description]

        current_chunk = []
        current_length = 0

        for desc in description:
            desc_length = len(desc) + 2

            if current_length + desc_length > 2000:
                embed = discord.Embed(
                    title=title,
                    description="\n\n".join(current_chunk),
                    color=color
                )
                embed.set_footer(text=PRODUCT_NAME)
                await channel.send(embed=embed)
                current_chunk = [desc]
                current_length = desc_length
            else:
                current_chunk.append(desc)
                current_length += desc_length

        if current_chunk:
            embed = discord.Embed(
                title=title,
                description="\n\n".join(current_chunk),
                color=color
            )
            embed.set_footer(text=footer)
            await channel.send(embed=embed)

    async def schedule_alliance_check(self, channel, alliance_id, current_interval):
        return

    @commands.Cog.listener()
    async def on_ready(self):
        if not self.monitor_started:
            self.monitor_started = True
            self.logger.info("Legacy player synchronization paused; roster and configured intervals preserved")

    async def start_alliance_checks(self):
        return

    async def cog_load(self):
        try:
            print("[MONITOR] Cog loaded successfully")
        except Exception as e:
            print(f"[ERROR] Error in cog_load: {e}")
            import traceback
            print(traceback.format_exc())

    @tasks.loop(minutes=1)
    async def monitor_alliance_changes(self):
        return

    @monitor_alliance_changes.before_loop
    async def before_monitor_alliance_changes(self):
        await self.bot.wait_until_ready()

    @monitor_alliance_changes.after_loop
    async def after_monitor_alliance_changes(self):
        if self.monitor_alliance_changes.failed():
            print(Fore.RED + "Monitor alliance changes task failed. Restarting..." + Style.RESET_ALL)
            self.monitor_alliance_changes.restart()

    @tasks.loop(hours=24)  # Check daily if it's time for monthly update
    async def monthly_member_update(self):
        return

    @monthly_member_update.before_loop
    async def before_monthly_member_update(self):
        await self.bot.wait_until_ready()

    @monthly_member_update.after_loop
    async def after_monthly_member_update(self):
        if self.monthly_member_update.failed():
            self.logger.error("Monthly member update task failed. Restarting...")
            self.monthly_member_update.restart()

    async def update_all_members_monthly(self):
        self.logger.info("Legacy monthly roster update paused")
        return False

    @app_commands.command(name="update_members", description="手動更新所有成員資訊 (管理員權限)")
    @requires_annaway_role()
    async def manual_update_members(self, interaction: discord.Interaction):
        from .member_hub import notice
        await notice(interaction, "舊版自動同步暫停（避免錯誤州別或刪除成員）。請使用 /members 搜尋與更新。")

    async def execute_manual_update(self, interaction: discord.Interaction):
        from .member_hub import notice
        await notice(interaction, "舊版同步已停用，請使用 /members。")

class ManualUpdateConfirmView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=60)
        self.cog = cog

    @discord.ui.button(
        label=_('confirm', 'CONTROL'), 
        emoji='✅', 
        style=discord.ButtonStyle.success,
        row=0
    )
    async def confirm_update(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=False)
        await self.cog.execute_manual_update(interaction)

    @discord.ui.button(
        label=_('cancel', 'CONTROL'), 
        emoji='❌', 
        style=discord.ButtonStyle.danger,
        row=0
    )
    async def cancel_update(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title=f"❌ {_('update_cancelled', 'CONTROL')}",
            description=_("update_cancelled_by_user", 'CONTROL'),
            color=discord.Color.red()
        )
        await interaction.response.edit_message(embed=embed, view=None)

async def setup(bot):
    control_cog = Control(bot)
    await bot.add_cog(control_cog)
