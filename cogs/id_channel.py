import discord
from discord.ext import commands
import sqlite3
from datetime import datetime, timedelta
import os
import asyncio
import time
import hashlib
import aiohttp
import ssl
from discord.ext import tasks
from utils.permissions import check_permission
from utils.member_management_v2 import MemberStore, RosterError

def parse_registration_message(content):
    """Current pipe format plus the legacy state/FID and FID-only forms."""
    parts = [part.strip() for part in content.split("|", 2)]
    if len(parts) == 3 and all(parts):
        return ("full", parts[0], parts[1], parts[2])
    words = content.replace(",", " ").split()
    if len(words) == 2 and all(word.isascii() and word.isdecimal() for word in words):
        return ("legacy", words[1], words[0], None)
    if len(words) == 1 and words[0].isascii() and words[0].isdecimal():
        return ("legacy", words[0], None, None)
    raise RosterError("請使用 FID | 州別 | 遊戲暱稱，或舊格式：州別 FID。")


class IDChannel(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.setup_database()
        self.log_directory = 'log'
        if not os.path.exists(self.log_directory):
            os.makedirs(self.log_directory)
            
        self.message_listeners = {}
            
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

    def setup_database(self):
        if not os.path.exists('db'):
            os.makedirs('db')
            
        conn = sqlite3.connect('db/id_channel.sqlite')
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS id_channels
                     (guild_id INTEGER, 
                      alliance_id INTEGER,
                      channel_id INTEGER,
                      created_at TEXT,
                      created_by INTEGER,
                      UNIQUE(guild_id, channel_id))''')
        conn.commit()
        conn.close()

    async def log_action(self, action_type: str, user_id: int, guild_id: int, details: dict):
        timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        log_file_path = os.path.join(self.log_directory, 'id_channel_log.txt')
        
        guild = self.bot.get_guild(guild_id)
        guild_name = guild.name if guild else "Unknown Server"
        
        user_name = "Unknown User"
        if guild:
            member = guild.get_member(user_id)
            if member:
                user_name = f"{member.name}#{member.discriminator}" if member.discriminator != '0' else member.name
        
        if user_name == "Unknown User":
            try:
                user = self.bot.get_user(user_id)
                if user:
                    user_name = f"{user.name}#{user.discriminator}" if user.discriminator != '0' else user.name
            except:
                pass
        
        if user_name == "Unknown User":
            try:
                user = await self.bot.fetch_user(user_id)
                if user:
                    user_name = f"{user.name}#{user.discriminator}" if user.discriminator != '0' else user.name
            except:
                pass
        
        with open(log_file_path, 'a', encoding='utf-8') as log_file:
            log_file.write(f"\n{'='*50}\n")
            log_file.write(f"Timestamp: {timestamp}\n")
            log_file.write(f"Action: {action_type}\n")
            log_file.write(f"User: {user_name} (ID: {user_id})\n")
            log_file.write(f"Server: {guild_name} (ID: {guild_id})\n")
            log_file.write("Details:\n")
            for key, value in details.items():
                log_file.write(f"  {key}: {value}\n")
            log_file.write(f"{'='*50}\n")

    @commands.Cog.listener()
    async def on_ready(self):
        # Do not replay old FID-only messages or delete channel configuration.
        return

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return
        try:
            with sqlite3.connect("db/id_channel.sqlite") as db:
                row = db.execute("SELECT alliance_id FROM id_channels WHERE guild_id=? AND channel_id=?",
                                 (message.guild.id, message.channel.id)).fetchone()
            if row is None:
                return
            mode, fid, state, nickname = parse_registration_message(message.content)
            store = MemberStore()
            if mode == "legacy":
                result = store.register_legacy(message.guild.id, row[0], fid, state, actor=message.author.id)
            else:
                result = store.register(message.guild.id, row[0], fid, nickname, state, actor=message.author.id)
            await message.add_reaction("✅" if result in {"created","created_placeholder","existing"} else "🕒")
            if result == "created_placeholder":
                await message.reply("已按你提供的州別登記；暱稱待補，可請管理員於 /members 編輯。", delete_after=30, mention_author=False)
            elif result in {"pending","already_pending"}:
                await message.reply("此 FID 有待審核申請，請管理員至 /members 審核。", delete_after=20, mention_author=False)
        except (RosterError, sqlite3.Error) as exc:
            text = str(exc) if isinstance(exc, RosterError) else "暫時無法登記，請稍後重試。"
            await message.reply(text, delete_after=20, mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    async def process_fid(self, message, fid, alliance_id):
        await message.reply("請以 FID | 州別 | 遊戲暱稱 重新登記；不會自動改動既有成員。", delete_after=20, mention_author=False)

    @tasks.loop(seconds=300)
    async def check_channels_loop(self):
        return

    async def show_id_channel_menu(self, interaction: discord.Interaction):
        try:
            # Check permission via centralized system
            if not await check_permission(interaction, admin_only=False):
                return

            embed = discord.Embed(
                title="🆔 ID Channel Management",
                description=(
                    "Manage your alliance ID channels here:\n\n"
                    "**Available Operations**\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    "➕ Create new ID channel\n"
                    "🗑️ Delete existing ID channel\n"
                    "📋 View active ID channels\n"
                    "━━━━━━━━━━━━━━━━━━━━━━"
                ),
                color=discord.Color.blue()
            )
            
            view = IDChannelView(self)
            
            try:
                await interaction.response.edit_message(embed=embed, view=view)
            except discord.InteractionResponded:
                pass
                
        except Exception as e:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ An error occurred. Please try again.",
                    ephemeral=True
                )

    async def start_channel_listener(self, channel_id: int, alliance_id: int):
        if channel_id in self.message_listeners:
            self.bot.remove_listener(self.message_listeners[channel_id])
            del self.message_listeners[channel_id]

    async def stop_channel_listener(self, channel_id: int):
        if channel_id in self.message_listeners:
            self.bot.remove_listener(self.message_listeners[channel_id])
            del self.message_listeners[channel_id]

class IDChannelView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="View Channels",
        emoji="📋",
        style=discord.ButtonStyle.secondary,
        custom_id="view_id_channels",
        row=1
    )
    async def view_channels_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            channels = []
            with sqlite3.connect('db/id_channel.sqlite') as db:
                cursor = db.cursor()
                cursor.execute("""
                    SELECT channel_id, alliance_id, created_at, created_by
                    FROM id_channels 
                    WHERE guild_id = ?
                """, (interaction.guild_id,))
                id_channels = cursor.fetchall()

            with sqlite3.connect('db/alliance.sqlite') as alliance_db:
                alliance_cursor = alliance_db.cursor()
                for channel_id, alliance_id, created_at, created_by in id_channels:
                    alliance_cursor.execute("SELECT name FROM alliance_list WHERE alliance_id = ?", (alliance_id,))
                    alliance_name = alliance_cursor.fetchone()
                    if alliance_name:
                        channels.append((channel_id, alliance_name[0], created_at, created_by))

            if not channels:
                await interaction.response.send_message(
                    "❌ No active ID channels found in this server.",
                    ephemeral=True
                )
                return

            embed = discord.Embed(
                title="📋 Active ID Channels",
                color=discord.Color.blue()
            )

            for channel_id, alliance_name, created_at, created_by in channels:
                channel = interaction.guild.get_channel(channel_id)
                if channel:
                    creator = None
                    try:
                        creator = await interaction.guild.fetch_member(created_by)
                    except:
                        try:
                            creator = await interaction.client.fetch_user(created_by)
                        except:
                            pass

                    creator_text = creator.mention if creator else f"Unknown (ID: {created_by})"
                    
                    embed.add_field(
                        name=f"#{channel.name}",
                        value=f"**Alliance:** {alliance_name}\n"
                              f"**Created At:** {created_at}\n"
                              f"**Created By:** {creator_text}",
                        inline=False
                    )

            await interaction.response.send_message(embed=embed, ephemeral=True)

        except Exception as e:
            await interaction.response.send_message(
                "❌ An error occurred. Please try again.",
                ephemeral=True
            )

    @discord.ui.button(
        label="Delete Channel",
        emoji="🗑️",
        style=discord.ButtonStyle.danger,
        custom_id="delete_id_channel",
        row=0
    )
    async def delete_channel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            channels = []
            with sqlite3.connect('db/id_channel.sqlite') as db:
                cursor = db.cursor()
                cursor.execute("SELECT channel_id, alliance_id FROM id_channels WHERE guild_id = ?", (interaction.guild_id,))
                id_channels = cursor.fetchall()

            with sqlite3.connect('db/alliance.sqlite') as alliance_db:
                alliance_cursor = alliance_db.cursor()
                for channel_id, alliance_id in id_channels:
                    alliance_cursor.execute("SELECT name FROM alliance_list WHERE alliance_id = ?", (alliance_id,))
                    alliance_name = alliance_cursor.fetchone()
                    if alliance_name:
                        channels.append((channel_id, alliance_name[0]))

            if not channels:
                await interaction.response.send_message(
                    "❌ No active ID channels found in this server.",
                    ephemeral=True
                )
                return

            options = []
            for channel_id, alliance_name in channels:
                channel = interaction.guild.get_channel(channel_id)
                if channel:
                    options.append(
                        discord.SelectOption(
                            label=f"#{channel.name}",
                            value=str(channel_id),
                            description=f"Alliance: {alliance_name}"
                        )
                    )

            class ChannelSelect(discord.ui.Select):
                def __init__(self):
                    super().__init__(
                        placeholder="Select ID channel to delete",
                        options=options,
                        custom_id="delete_channel_select"
                    )

                async def callback(self, select_interaction: discord.Interaction):
                    try:
                        channel_id = int(self.values[0])
                        
                        await self.view.cog.stop_channel_listener(channel_id)

                        with sqlite3.connect('db/id_channel.sqlite') as db:
                            cursor = db.cursor()
                            cursor.execute("DELETE FROM id_channels WHERE channel_id = ?", (channel_id,))
                            db.commit()

                        channel = select_interaction.guild.get_channel(channel_id)
                        
                        await self.view.cog.log_action(
                            "DELETE_CHANNEL",
                            select_interaction.user.id,
                            select_interaction.guild_id,
                            {
                                "channel_id": channel_id,
                                "channel_name": channel.name if channel else "Unknown"
                            }
                        )

                        success_embed = discord.Embed(
                            title="✅ ID Channel Deleted",
                            description=f"**Channel:** {channel.mention if channel else 'Deleted Channel'}\n\n"
                                      f"This channel will no longer be used as an ID channel.",
                            color=discord.Color.green()
                        )
                        
                        if not select_interaction.response.is_done():
                            await select_interaction.response.edit_message(embed=success_embed, view=None)
                        else:
                            await select_interaction.message.edit(embed=success_embed, view=None)
                            
                    except Exception as e:
                        error_embed = discord.Embed(
                            title="❌ Error",
                            description="An error occurred while deleting the channel.",
                            color=discord.Color.red()
                        )
                        if not select_interaction.response.is_done():
                            await select_interaction.response.edit_message(embed=error_embed, view=None)
                        else:
                            await select_interaction.message.edit(embed=error_embed, view=None)

            view = discord.ui.View()
            view.cog = self.cog
            view.add_item(ChannelSelect())
            
            select_embed = discord.Embed(
                title="🗑️ Delete ID Channel",
                description="Select the ID channel you want to delete:",
                color=discord.Color.red()
            )
            
            await interaction.response.send_message(
                embed=select_embed,
                view=view,
                ephemeral=True
            )

        except Exception as e:
            await interaction.response.send_message(
                "❌ An error occurred. Please try again.",
                ephemeral=True
            )

    @discord.ui.button(
        label="Create Channel",
        emoji="➕",
        style=discord.ButtonStyle.success,
        custom_id="create_id_channel",
        row=0
    )
    async def create_channel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            with sqlite3.connect('db/alliance.sqlite') as alliance_db:
                cursor = alliance_db.cursor()
                cursor.execute("SELECT alliance_id, name FROM alliance_list")
                alliances = cursor.fetchall()

            if not alliances:
                await interaction.response.send_message(
                    "❌ No alliances found.", 
                    ephemeral=True
                )
                return

            options = [
                discord.SelectOption(
                    label=name,
                    value=str(alliance_id),
                    description=f"Alliance ID: {alliance_id}"
                ) for alliance_id, name in alliances
            ]

            class AllianceSelect(discord.ui.Select):
                def __init__(self):
                    super().__init__(
                        placeholder="Select an alliance",
                        options=options,
                        custom_id="alliance_select"
                    )

                async def callback(self, select_interaction: discord.Interaction):
                    alliance_id = int(self.values[0])
                    
                    class ChannelSelect(discord.ui.ChannelSelect):
                        def __init__(self):
                            super().__init__(
                                placeholder="Select a channel to use as ID channel",
                                channel_types=[discord.ChannelType.text]
                            )

                        async def callback(self, channel_interaction: discord.Interaction):
                            selected_channel = self.values[0]
                            
                            try:
                                with sqlite3.connect('db/id_channel.sqlite') as db:
                                    cursor = db.cursor()
                                    cursor.execute("""
                                        INSERT INTO id_channels 
                                        (guild_id, alliance_id, channel_id, created_at, created_by)
                                        VALUES (?, ?, ?, ?, ?)
                                    """, (
                                        channel_interaction.guild_id,
                                        alliance_id,
                                        selected_channel.id,
                                        datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                                        channel_interaction.user.id
                                    ))
                                    db.commit()

                                await self.view.cog.start_channel_listener(selected_channel.id, alliance_id)

                                await self.view.cog.log_action(
                                    "CREATE_CHANNEL",
                                    channel_interaction.user.id,
                                    channel_interaction.guild_id,
                                    {
                                        "alliance_id": alliance_id,
                                        "channel_id": selected_channel.id,
                                        "channel_name": selected_channel.name
                                    }
                                )

                                success_embed = discord.Embed(
                                    title="✅ ID Channel Created",
                                    description=f"**Channel:** {selected_channel.mention}\n"
                                              f"**Alliance:** {dict(alliances)[alliance_id]}\n\n"
                                              f"登記格式：FID | 州別 | 遊戲暱稱。既有 FID 不會被覆蓋。",
                                    color=discord.Color.green()
                                )
                                await channel_interaction.response.edit_message(embed=success_embed, view=None)

                            except sqlite3.IntegrityError:
                                error_embed = discord.Embed(
                                    title="❌ Error",
                                    description="This channel is already being used as an ID channel!",
                                    color=discord.Color.red()
                                )
                                await channel_interaction.response.edit_message(embed=error_embed, view=None)
                            except Exception as e:
                                error_embed = discord.Embed(
                                    title="❌ Error",
                                    description="An error occurred while creating the channel.",
                                    color=discord.Color.red()
                                )
                                await channel_interaction.response.edit_message(embed=error_embed, view=None)

                    channel_view = discord.ui.View()
                    channel_view.cog = self.view.cog
                    channel_view.add_item(ChannelSelect())
                    
                    select_embed = discord.Embed(
                        title="🔧 ID Channel Setup",
                        description="Select a channel to use as ID channel:",
                        color=discord.Color.blue()
                    )
                    await select_interaction.response.edit_message(embed=select_embed, view=channel_view)

            alliance_view = discord.ui.View()
            alliance_view.cog = self.cog
            alliance_view.add_item(AllianceSelect())
            
            initial_embed = discord.Embed(
                title="🔧 ID Channel Setup",
                description="Select an alliance for the ID channel:",
                color=discord.Color.blue()
            )
            await interaction.response.send_message(
                embed=initial_embed,
                view=alliance_view,
                ephemeral=True
            )

        except Exception as e:
            await interaction.response.send_message(
                "❌ An error occurred. Please try again.",
                ephemeral=True
            )

    @discord.ui.button(
        label="Back",
        emoji="◀️",
        style=discord.ButtonStyle.secondary,
        custom_id="back_to_other_features",
        row=2
    )
    async def back_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            other_features_cog = self.cog.bot.get_cog("OtherFeatures")
            if other_features_cog:
                await other_features_cog.show_other_features_menu(interaction)
            else:
                await interaction.response.send_message(
                    "❌ Other Features module not found.",
                    ephemeral=True
                )
        except Exception as e:
            await interaction.response.send_message(
                "❌ An error occurred while returning to Other Features menu.",
                ephemeral=True
            )

async def setup(bot):
    await bot.add_cog(IDChannel(bot)) 
