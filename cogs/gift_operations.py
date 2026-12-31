import discord
from discord.ext import commands
from discord import app_commands
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import hashlib
import json
from datetime import datetime, time as utc_clock_time, timezone
import sqlite3
from discord.ext import tasks
import asyncio
import sys
import base64
import re
import os
import traceback
import time
import random
import logging
import logging.handlers
from .alliance_member_operations import AllianceSelectView
from .alliance import PaginatedChannelView
from .gift_operationsapi import GiftCodeAPI
from collections import deque
from i18n_manager import i18n, _
from utils.permissions import requires_annaway_role, check_permission, check_guild_context
from utils.wos_api_headers import wos_giftcode_api_post_headers
from utils.gift_redemption_v2 import (SUCCESS_STATUSES, INVALID_CODE_STATUSES, RETRYABLE_STATUSES, normalize_state, classify_response, retry_after_seconds, fill_missing_member_states)
from contextlib import closing

class GiftOperations(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        
        # Logger Setup for gift_ops.txt
        self.logger = logging.getLogger('gift_ops')
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False  # Prevent propagation to root logger
        log_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')

        log_dir = 'log'
        if not os.path.exists(log_dir):
            os.makedirs(log_dir)
        log_file_path = os.path.join(log_dir, 'gift_ops.txt')
        self.log_directory = log_dir

        file_handler = logging.handlers.RotatingFileHandler(
            log_file_path, maxBytes=3 * 1024 * 1024, backupCount=1, encoding='utf-8'
        )
        file_handler.setFormatter(log_formatter)
        if not self.logger.hasHandlers():
            self.logger.addHandler(file_handler)

        # Logger Setup for giftlog.txt
        self.giftlog = logging.getLogger("giftlog")
        self.giftlog.setLevel(logging.INFO)
        self.giftlog.propagate = False

        giftlog_file = os.path.join(log_dir, 'giftlog.txt')
        giftlog_handler = logging.handlers.RotatingFileHandler(
            giftlog_file, maxBytes=3 * 1024 * 1024, backupCount=1, encoding='utf-8'
        )
        giftlog_handler.setFormatter(logging.Formatter('%(asctime)s - %(message)s'))
        if not self.giftlog.hasHandlers():
            self.giftlog.addHandler(giftlog_handler)

        self.logger.info("GiftOperations Cog initializing...")

        if hasattr(bot, 'conn'):
            self.conn = bot.conn
            self.cursor = self.conn.cursor()
        else:
            if not os.path.exists('db'):
                os.makedirs('db')
            self.conn = sqlite3.connect('db/giftcode.sqlite')
            self.cursor = self.conn.cursor()

        # Claim the single local worker before any API work can start.
        from utils.durable_redemption import QueueStore, acquire_worker_lock, read_cooldown
        self._durable_worker_lock = acquire_worker_lock("db/giftcode.sqlite")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.queue_store = QueueStore()
        self.restored_jobs = self.queue_store.recover()
        self._live_jobs = {}
        # Phase 11 telemetry is additive and cannot block the redemption worker.
        self.monitor_store=None
        try:
            from utils.system_monitor import MonitorStore
            monitor=MonitorStore()
            monitor.ensure()
            monitor.recover()
            self.monitor_store=monitor
        except Exception:
            self.logger.warning("GiftOps: Phase 11 telemetry unavailable; redemption unchanged")
        # Notification references are separate from redemption claims and jobs.
        self.progress_reporter = None
        try:
            from .progress_reporter import ProgressReporter
            reporter=ProgressReporter(bot)
            reporter.store.ensure()
            self.progress_reporter=reporter
            self.logger.info("GiftOps: Phase 10 durable progress reports enabled")
        except Exception:
            self.logger.warning("GiftOps: progress reports unavailable; legacy reporting retained")
        # API Setup
        self.api = GiftCodeAPI(bot)

        # Gift Code Control Table
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS giftcodecontrol (
                alliance_id INTEGER PRIMARY KEY,
                status INTEGER DEFAULT 0
            )
        """)
        self.conn.commit()
        # 追蹤 ROLE_NOT_EXIST 次數，連續兩次才刪除
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS role_not_exist_tracking (
                fid INTEGER PRIMARY KEY,
                fail_count INTEGER DEFAULT 0
            )
        """)
        self.conn.commit()

        # Settings DB Connection
        if not os.path.exists('db'): os.makedirs('db')
        self.settings_conn = sqlite3.connect('db/settings.sqlite')
        self.settings_cursor = self.settings_conn.cursor()

        # Alliance DB Connection
        if not os.path.exists('db'): os.makedirs('db')
        self.alliance_conn = sqlite3.connect('db/alliance.sqlite')
        self.alliance_cursor = self.alliance_conn.cursor()

        # Gift Code Channel Table
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS giftcode_channel (
                alliance_id INTEGER,
                channel_id INTEGER,
                PRIMARY KEY (alliance_id)
            )
        """)
        self.conn.commit()
        
        # Add scan_history column if it doesn't exist (defaults to 0/False)
        try:
            self.cursor.execute("ALTER TABLE giftcode_channel ADD COLUMN scan_history INTEGER DEFAULT 0")
            self.conn.commit()
        except sqlite3.OperationalError:
            # Column already exists
            pass

        # Add validation_status column to gift_codes table if it doesn't exist
        try:
            self.cursor.execute("ALTER TABLE gift_codes ADD COLUMN validation_status TEXT DEFAULT 'pending'")
            self.conn.commit()
        except sqlite3.OperationalError:
            # Column already exists
            pass

        # WOS API URLs and Key
        self.wos_giftcode_url = "https://wos-giftcode-api.centurygame.com/api/gift_code"
        self.wos_encrypt_key = "tB87#kPtkxqOS2"
        self.wos_api_headers = wos_giftcode_api_post_headers()

        # Retry Configuration for Requests
        self.retry_config = Retry(total=0)

        # Initialization of Locks and Cooldowns
        self._validation_lock = asyncio.Lock()
        self.last_validation_attempt_time = 0
        self.validation_cooldown = 5
        self._last_cleanup_date = None  # Track when we last ran cleanup (daily)
        
        # Gift Code Validation Queue System
        self.validation_queue = deque()
        self.validation_in_progress = False
        self.active_queue_item = None
        self.health_started_monotonic = time.monotonic()
        self.validation_queue_lock = asyncio.Lock()
        self.validation_queue_task = None
        self._last_retry_check_date = None  # 追蹤上次重試檢查日期

        self.processing_stats = {
        "total_fids_processed": 0,   # Count of completed claim_giftcode calls
        "total_processing_time": 0.0 # Sum of durations for completed calls
        }

        # v2.1+ official redemption API no longer uses CAPTCHA. Retain existing
        # legacy settings tables/files for rollback, but never initialize solvers.
        self._redemption_lock = asyncio.Lock()
        remaining_cooldown=read_cooldown(self.conn)
        self._redemption_not_before = time.monotonic()+remaining_cooldown
        self.processing_stats["redemption_submissions"] = 0

        # Test FID Settings Table
        try:
            self.settings_cursor.execute("""
                CREATE TABLE IF NOT EXISTS test_fid_settings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    test_fid TEXT NOT NULL
                )
            """)
            
            self.settings_cursor.execute("SELECT test_fid FROM test_fid_settings ORDER BY id DESC LIMIT 1")
            result = self.settings_cursor.fetchone()
            
            self.settings_conn.commit()
        except Exception as e:
            self.logger.exception(f"Error setting up test FID table: {e}")
    
    def clean_gift_code(self, giftcode):
        """Remove invisible Unicode characters (like RLM) that can contaminate gift codes"""
        import unicodedata
        cleaned = ''.join(char for char in giftcode if unicodedata.category(char)[0] != 'C')
        return cleaned.strip()
    
    async def add_to_validation_queue(self, giftcode, source, message=None, channel=None, operation_type='automatic', alliance_id=None, interaction=None, *, target_mode=None, target_fids=None, expected_guild=None):
        """Persist confirmed scope before acknowledging the job."""
        from utils.gift_dashboard import GiftDashboardStore
        async with self.validation_queue_lock:
            actor_id=getattr(getattr(interaction,"user",None),"id",None)
            if alliance_id is not None:
                binding=self.alliance_cursor.execute("SELECT discord_server_id FROM alliance_list WHERE alliance_id=?",(alliance_id,)).fetchone()
                if not binding or not binding[0]:
                    return False
                if interaction is not None and getattr(interaction,"guild_id",None)!=binding[0]:
                    return False
                if expected_guild is not None and expected_guild!=binding[0]:
                    return False
                expected_guild=binding[0]
                if operation_type=="redemption":
                    # All legacy/manual entry points use the same confirmed FID snapshot.
                    allowed=None
                    if interaction is not None:
                        from .member_hub import permission_scope
                        allowed=permission_scope(interaction)
                    else:
                        auto=self.cursor.execute("SELECT status FROM giftcodecontrol WHERE alliance_id=?",(alliance_id,)).fetchone()
                        if not auto or auto[0]!=1:
                            return False
                    target_mode="recover"
                    target_fids=GiftDashboardStore().eligible(expected_guild,alliance_id,giftcode,target_mode,allowed)
                    if not target_fids:
                        return False
                    operation_type="dashboard_redemption" if actor_id is not None else "recovery"
            item={"giftcode":giftcode,"source":source,"operation_type":operation_type,"alliance_id":alliance_id,
                  "target_mode":target_mode,"target_fids":sorted(set(target_fids)) if target_fids is not None else None,
                  "expected_guild":expected_guild,"actor_id":actor_id}
            jid=self.queue_store.enqueue(item)
            # Even a duplicate can wake a stopped worker that has durable work.
            if not self.validation_queue_task or self.validation_queue_task.done():
                self.validation_queue_task=asyncio.create_task(self.process_validation_queue())
            if jid is None:
                return False
            self._live_jobs[jid]={"message":message,"channel":channel,"interaction":interaction}
            try:
                self.validation_queue=deque(self.queue_store.queued())
            except sqlite3.Error:
                self.logger.warning("GiftOps: durable queue saved; UI snapshot unavailable")
            from utils.health_monitor import event_for_job
            event_for_job(self,item,"queued","queued")
            return True

    async def process_validation_queue(self):
        """Database is authoritative; memory contains only an ephemeral UI snapshot."""
        from utils.health_monitor import event_for_job
        await self.bot.wait_until_ready()
        while True:
            try:
                async with self.validation_queue_lock:
                    self.validation_queue=deque(self.queue_store.queued())
                    if not self.validation_queue:
                        self.validation_queue_task=None
                        return
                    item=self.validation_queue[0]
                    if item["due"]>time.time():
                        item=None
                    elif not self.queue_store.start(item["job_id"]):
                        item=None
                    else:
                        self.validation_queue.popleft()
                        item.update(self._live_jobs.pop(item["job_id"],{}))
                        self.active_queue_item=item
                        self.validation_in_progress=True
                        item["started_monotonic"]=time.monotonic()
                if item is None:
                    await asyncio.sleep(5)
                    continue
            except sqlite3.Error:
                self.logger.warning("GiftOps: durable queue read unavailable; retrying")
                await asyncio.sleep(15)
                continue
            event_for_job(self,item,"started","started")
            try:
                result=await self._process_queue_item(item)
                result=result or "handler_returned"
            except asyncio.CancelledError:
                # Running state remains on disk for restart.
                event_for_job(self,item,"cancelled","cancelled")
                raise
            except Exception:
                result="handler_error"
                self.logger.exception("GiftOps: queue handler failed")
            finally:
                self.validation_in_progress=False
                self.active_queue_item=None
            # Do not re-run a completed handler because its job-state commit failed.
            while True:
                try:
                    state=self.queue_store.finish(item["job_id"],result)
                    break
                except sqlite3.Error:
                    self.logger.warning("GiftOps: queue result commit unavailable; retrying commit")
                    await asyncio.sleep(15)
            event_for_job(self,item,"finished",result)
            reported=False
            if getattr(self,"progress_reporter",None) is not None:
                from .progress_reporter import publish_progress
                reported=await publish_progress(self,item.get("expected_guild"),item.get("alliance_id"),item.get("giftcode"),force=True)
            if state=="attention" and not reported:
                try:
                    await self.notify_queue_attention(item,result)
                except Exception:
                    self.logger.warning("GiftOps: attention notification unavailable; retained in health center")
            await asyncio.sleep(0.5)

    async def notify_queue_attention(self,item,result):
        """One scoped alert attempt per terminal job, with no external DM or FID."""
        from utils.health_monitor import resolve_progress_channel, REASONS
        aid,guild=item.get("alliance_id"),item.get("expected_guild")
        if not aid or not guild:
            return
        binding=self.alliance_cursor.execute("SELECT discord_server_id FROM alliance_list WHERE alliance_id=?",(aid,)).fetchone()
        if not binding or binding[0]!=guild:
            return
        row=self.alliance_cursor.execute("SELECT channel_id FROM alliancesettings WHERE alliance_id=?",(aid,)).fetchone()
        global_row=self.settings_cursor.execute("SELECT global_gift_code_channel FROM botsettings WHERE id=1").fetchone()
        channel=resolve_progress_channel(self.bot,guild,row[0] if row else None,global_row[0] if global_row else None)
        if channel and self.queue_store.claim_alert(item["job_id"]):
            await channel.send(embed=discord.Embed(title="⚠️ 兌換工作待確認",
                description=f"禮品碼：`{item['giftcode']}`\n原因：{REASONS.get(result,'需要人工確認')}\n工作 #{item['job_id']} 已保留。請使用 /health 或 /gifts 查閱；結果不明的 FID 不會自動重送。",
                color=discord.Color.orange()))

    async def _process_queue_item(self, queue_item):
        """Process a single queue item."""
        giftcode = queue_item['giftcode']
        source = queue_item['source']
        message = queue_item.get('message')
        channel = queue_item.get('channel')
        operation_type = queue_item.get('operation_type', 'automatic')
        alliance_id = queue_item.get('alliance_id')
        interaction = queue_item.get('interaction')
        
        self.logger.info(f"Processing gift code '{giftcode}' from queue (source: {source}, type: {operation_type})")
        
        # New jobs are constrained to their confirmed alliance, current permissions,
        # current validation status and eligible FIDs at execution time.
        if operation_type in {"dashboard_redemption", "recovery"}:
            from types import SimpleNamespace
            from .member_hub import permission_scope
            from utils.gift_dashboard import GiftDashboardStore
            from utils.member_management_v2 import RosterError
            guild_id = queue_item.get("expected_guild")
            allowed = None
            try:
                current = self.alliance_cursor.execute("SELECT discord_server_id FROM alliance_list WHERE alliance_id=?",(alliance_id,)).fetchone()
                if not current or current[0]!=guild_id:
                    raise RosterError("聯盟已變更")
                if operation_type=="dashboard_redemption":
                    guild = self.bot.get_guild(guild_id)
                    actor = queue_item.get("actor_id") or getattr(getattr(interaction,"user",None),"id",None)
                    member = guild.get_member(actor) if guild and actor is not None else None
                    if member is None:
                        # Cache may be cold after restart. Recheck via Discord, not the old interaction token.
                        if guild and actor is not None and hasattr(guild,"fetch_member"):
                            try:
                                member=await guild.fetch_member(actor)
                            except discord.NotFound:
                                raise RosterError("管理員已離開伺服器")
                            except Exception:
                                return "database_unavailable"
                        else:
                            raise RosterError("無法驗證目前管理權限")
                    allowed=permission_scope(SimpleNamespace(user=member,guild_id=guild_id))
                else:
                    auto=self.cursor.execute("SELECT status FROM giftcodecontrol WHERE alliance_id=?",(alliance_id,)).fetchone()
                    if not auto or auto[0]!=1:
                        return "auto_disabled"
                mode=queue_item.get("target_mode")
                if mode=="new" and queue_item.get("resumed"):
                    mode="recover"  # Only the originally confirmed FIDs; retry known transient outcomes.
                if mode not in {"new","retry","recover"}:
                    raise RosterError("不支援的兌換類型")
                current_fids=set(GiftDashboardStore().eligible(guild_id,alliance_id,giftcode,mode,allowed))
                confirmed=set(queue_item.get("target_fids") or ())
                fids=current_fids & confirmed
                if fids:
                    completed=await self.use_giftcode_for_alliance(alliance_id,giftcode,target_mode=mode,target_fids=fids,expected_guild=guild_id,quiet_progress=bool(queue_item.get("resumed")))
                    if not completed:
                        return "incomplete"
                    overview=GiftDashboardStore().overview(guild_id,alliance_id,giftcode,allowed)
                    if any(r["fid"] in confirmed and r["status"] not in SUCCESS_STATUSES for r in overview["details"]):
                        return "review_required"
                    return "complete"
                overview=GiftDashboardStore().overview(guild_id,alliance_id,giftcode,allowed)
                if any(r["fid"] in confirmed and r["status"] not in SUCCESS_STATUSES for r in overview["details"]):
                    return "review_required"
                return "no_eligible"
            except RosterError:
                self.logger.warning("GiftOps: scoped job cancelled because permission, roster or code changed")
                return "scope_changed"
            except sqlite3.Error:
                self.logger.warning("GiftOps: scoped job database unavailable")
                return "database_unavailable"

        # Handle redemption
        if operation_type == 'redemption':
            if alliance_id:
                try:
                    # Get alliance name
                    self.alliance_cursor.execute("SELECT name FROM alliance_list WHERE alliance_id = ?", (alliance_id,))
                    alliance_result = self.alliance_cursor.fetchone()
                    alliance_name = alliance_result[0] if alliance_result else f"Alliance {alliance_id}"
                    if queue_item.get("expected_guild") is not None:
                        binding=self.alliance_cursor.execute("SELECT discord_server_id FROM alliance_list WHERE alliance_id=?",(alliance_id,)).fetchone()
                        if not binding or binding[0]!=queue_item["expected_guild"]:
                            return "scope_changed"
                    if interaction:
                        binding = self.alliance_cursor.execute("SELECT discord_server_id FROM alliance_list WHERE alliance_id = ?", (alliance_id,)).fetchone()
                        if not binding or str(binding[0]) != str(interaction.guild_id):
                            self.logger.warning("GiftOps: rejected cross-guild queued redemption")
                            return "scope_changed"
                    
                    # Send starting message only if interaction exists
                    progress_message = None
                    if interaction:
                        start_embed = discord.Embed(
                            title="🔄 Processing Redemption",
                            description=f"Starting gift code redemption for **{alliance_name}**...\n"
                                       f"**Gift Code:** `{giftcode}`",
                            color=discord.Color.blue()
                        )
                        try:
                            progress_message = await interaction.followup.send(embed=start_embed, ephemeral=True)
                        except Exception:
                            self.logger.warning('GiftOps: manual progress interaction expired; continuing queued work')
                    
                    # Verify queued manual operation still belongs to the requesting guild.
                    allowed = True
                    if interaction:
                        bound = self.alliance_cursor.execute(
                            "SELECT discord_server_id FROM alliance_list WHERE alliance_id = ?", (alliance_id,)
                        ).fetchone()
                        allowed = bool(bound and bound[0] and str(bound[0]) == str(interaction.guild_id))
                    if allowed and interaction is None:
                        from utils.gift_dashboard import GiftDashboardStore
                        binding=self.alliance_cursor.execute("SELECT discord_server_id FROM alliance_list WHERE alliance_id=?",(alliance_id,)).fetchone()
                        auto=self.cursor.execute("SELECT status FROM giftcodecontrol WHERE alliance_id=?",(alliance_id,)).fetchone()
                        if binding and binding[0] and auto and auto[0]==1:
                            fids=GiftDashboardStore().eligible(binding[0],alliance_id,giftcode,"recover")
                            if not fids:
                                return "no_eligible"
                            completed=await self.use_giftcode_for_alliance(alliance_id,giftcode,target_mode="recover",target_fids=fids,expected_guild=binding[0])
                        else:
                            return "auto_disabled" if binding and binding[0] else "scope_changed"
                    else:
                        completed = await self.use_giftcode_for_alliance(alliance_id, giftcode) if allowed else False
                    
                    # Update the message with completion status if we have a message to update
                    if interaction and progress_message:
                        complete_embed = discord.Embed(
                            title="✅ Redemption Complete" if completed else "⚠️ Redemption Incomplete",
                            description=(f"Gift code redemption completed for **{alliance_name}**.\n" if completed else "Redemption did not finish successfully. Review the alliance settings or log.\n") +
                                       f"**Gift Code:** `{giftcode}`",
                            color=discord.Color.green() if completed else discord.Color.orange()
                        )
                        try:
                            await progress_message.edit(embed=complete_embed)
                        except: # If edit fails, just skip it
                            pass
                    return "complete" if completed else "incomplete"
                except Exception as e:
                    self.logger.exception(f"Error in manual redemption for alliance {alliance_id}: {e}")
                    if interaction:
                        error_embed = discord.Embed(
                            title="❌ Redemption Error",
                            description=f"An error occurred during redemption for **{alliance_name}**: {str(e)}",
                            color=discord.Color.red()
                        )
                        if progress_message:
                            try:
                                await progress_message.edit(embed=error_embed)
                            except: # If edit fails, send a new message
                                await interaction.followup.send(embed=error_embed, ephemeral=True)
                        else:
                            await interaction.followup.send(embed=error_embed, ephemeral=True)
                    return "handler_error"
            return "no_eligible"
        
        # Check if code already exists
        self.cursor.execute("SELECT validation_status FROM gift_codes WHERE giftcode = ?", (giftcode,))
        existing = self.cursor.fetchone()
        if existing:
            self.logger.info(f"Code '{giftcode}' already exists in database.")
            if message and channel:
                try:
                    await self._send_existing_code_response(message, giftcode, channel)
                except Exception:
                    self.logger.warning("GiftOps: existing-code response could not be posted")
            
            # 即使禮品碼已存在，仍然觸發自動兌換（與手動新增一致）
            self.logger.info(f"[_process_queue_item] Triggering auto-use for existing code '{giftcode}'")
            if existing[0] == 'validated':
                await self._process_auto_use(giftcode)
                return "known_valid"
            return "existing_invalid" if existing[0]=="invalid" else "existing_pending"
        
        # Show processing message if from channel
        processing_message = None
        if message and channel:
            processing_embed = discord.Embed(
                title="🔄 Processing Gift Code...",
                description=f"Validating `{giftcode}` (Position in queue: Processing now)",
                color=discord.Color.blue()
            )
            try:
                processing_message = await channel.send(embed=processing_embed)
            except Exception:
                self.logger.warning("GiftOps: validation progress message could not be posted")
        
        # Perform validation
        is_valid, validation_msg = await self.validate_gift_code_immediately(giftcode, source)
        
        # Handle validation result
        if message and channel:
            try:
                await self._send_validation_response(message, giftcode, is_valid, validation_msg, processing_message)
            except Exception:
                self.logger.warning("GiftOps: validation result could not be posted")
        
        # Hold inconclusive codes for periodic revalidation.
        if is_valid is None:
            self.cursor.execute("INSERT OR IGNORE INTO gift_codes (giftcode, date, validation_status) VALUES (?, date('now'), 'pending')", (giftcode,))
            self.conn.commit()
        elif is_valid:
            await self._process_auto_use(giftcode)
        return "pending" if is_valid is None else "validated" if is_valid else "invalid"
    
    async def _send_existing_code_response(self, message, giftcode, channel):
        """Send response for existing gift code."""
        reply_embed = discord.Embed(title="ℹ️ Gift Code Already Known", color=discord.Color.blue())
        reply_embed.description = (
            f"**Gift Code Details**\n━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 **Sender:** {message.author.mention}\n"
            f"🎁 **Gift Code:** `{giftcode}`\n"
            f"📝 **Status:** Already in database.\n"
            f"🔄 **Action:** Starting automatic redemption for all enabled alliances.\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
        )
        await channel.send(embed=reply_embed)
        
        try:
            await message.add_reaction("ℹ️")
        except (discord.Forbidden, discord.NotFound):
            pass
    
    async def _send_validation_response(self, message, giftcode, is_valid, validation_msg, processing_message=None):
        """Send validation response to channel."""
        if is_valid:
            reply_embed = discord.Embed(title="✅ Gift Code Validated", color=discord.Color.green())
            reply_embed.description = (
                f"**Gift Code Details**\n━━━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 **Sender:** {message.author.mention}\n"
                f"🎁 **Gift Code:** `{giftcode}`\n"
                f"✅ **Status:** {validation_msg}\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
            )
            reaction = "✅"
        elif is_valid is False:
            reply_embed = discord.Embed(title="❌ Invalid Gift Code", color=discord.Color.red())
            reply_embed.description = (
                f"**Gift Code Details**\n━━━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 **Sender:** {message.author.mention}\n"
                f"🎁 **Gift Code:** `{giftcode}`\n"
                f"❌ **Status:** {validation_msg}\n"
                f"📝 **Action:** Code not added to database\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
            )
            reaction = "❌"
        else:
            reply_embed = discord.Embed(title="⚠️ Gift Code Added (Pending)", color=discord.Color.yellow())
            reply_embed.description = (
                f"**Gift Code Details**\n━━━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 **Sender:** {message.author.mention}\n"
                f"🎁 **Gift Code:** `{giftcode}`\n"
                f"⚠️ **Status:** {validation_msg}\n"
                f"📝 **Action:** Added for later validation\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
            )
            reaction = "⚠️"
        
        if processing_message:
            await processing_message.edit(embed=reply_embed)
        else:
            await message.channel.send(embed=reply_embed)
        
        try:
            await message.add_reaction(reaction)
        except (discord.Forbidden, discord.NotFound):
            pass
    
    async def _process_auto_use(self, giftcode):
        """Process auto-use for valid gift codes."""
        self.cursor.execute("SELECT alliance_id FROM giftcodecontrol WHERE status = 1")
        auto_alliances = self.cursor.fetchall()
        
        if auto_alliances:
            self.logger.info(f"Queueing auto-use for {len(auto_alliances)} alliances for code '{giftcode}'")
            for alliance in auto_alliances:
                # Add to queue instead of direct execution
                await self.add_to_validation_queue(
                    giftcode=giftcode,
                    source='auto',
                    operation_type='redemption',
                    alliance_id=alliance[0],
                    interaction=None  # No interaction for auto-use
                )

    async def start_automatic_redemption(self, giftcode):
        """Start automatic redemption for all enabled alliances."""
        try:
            self.logger.info(f"[start_automatic_redemption] Called for gift code: {giftcode}")
            
            # 獲取所有啟用自動兌換的聯盟
            self.cursor.execute("SELECT alliance_id FROM giftcodecontrol WHERE status = 1")
            auto_alliances = self.cursor.fetchall()
            
            self.logger.info(f"[start_automatic_redemption] Found {len(auto_alliances)} enabled alliances")
            
            if not auto_alliances:
                self.logger.warning(f"[start_automatic_redemption] No enabled alliances found")
                return "⚠️ 沒有啟用自動兌換的聯盟"
            
            # 為每個聯盟加入兌換佇列
            redeemed_count = 0
            for alliance in auto_alliances:
                alliance_id = alliance[0]
                try:
                    self.logger.info(f"[start_automatic_redemption] Adding to queue: alliance {alliance_id}, code {giftcode}")
                    queued = await self.add_to_validation_queue(
                        giftcode=giftcode,
                        source='manual-create',
                        operation_type='redemption',
                        alliance_id=alliance_id,
                        interaction=None
                    )
                    redeemed_count += int(bool(queued))
                except Exception as e:
                    self.logger.error(f"Error queuing redemption for alliance {alliance_id}: {e}")
            
            # 計算預估時間（每個聯盟平均 2-5 分鐘，取決於成員數量）
            estimated_time = redeemed_count * 3  # 平均每個聯盟 3 分鐘
            result_msg = f"🔄 已為 {redeemed_count} 個聯盟排程兌換\n⏱️ 預計 {estimated_time} 分鐘內完成（依成員數量而定）\n📢 兌換結果將即時發送到設定的頻道"
            self.logger.info(f"[start_automatic_redemption] Completed: {result_msg}")
            return result_msg
            
        except Exception as e:
            self.logger.exception(f"Error in start_automatic_redemption: {e}")
            return "❌ 啟動兌換時發生錯誤"
    
    async def get_queue_status(self):
        """Get current queue status."""
        async with self.validation_queue_lock:
            # Group queue items by gift code
            queue_by_code = {}
            for idx, item in enumerate(self.validation_queue):
                code = item['giftcode']
                if code not in queue_by_code:
                    queue_by_code[code] = []
                queue_by_code[code].append({
                    'position': idx + 1,
                    'alliance_id': item.get('alliance_id'),
                    'source': item.get('source')
                })
            
            return {
                'queue_length': len(self.validation_queue),
                'processing': self.validation_in_progress,
                'items': [{'giftcode': item['giftcode'], 'source': item['source']} for item in self.validation_queue],
                'queue_by_code': queue_by_code
            }
    
    async def add_manual_redemption_to_queue(self, giftcode, alliance_ids, interaction):
        """Add manual redemption requests to validation queue."""
        queued_alliances=[]
        for alliance_id in alliance_ids:
            queued=await self.add_to_validation_queue(giftcode,source="manual",operation_type="redemption",
                                                       alliance_id=alliance_id,interaction=interaction)
            if queued:
                queued_alliances.append(alliance_id)
        return queued_alliances

    @commands.Cog.listener()
    async def on_ready(self):
        """
        Handles cog setup when the bot is ready.
        Validates gift code channels and starts background task loops.
        """
        self.logger.info("GiftOps Cog: on_ready triggered.")
        try:
            self.logger.info("GiftOps: state-aware redemption enabled; legacy CAPTCHA settings retained but unused.")
            self.logger.info("GiftOps: Phase 8 shared local/global intake enabled")

            # Gift Code Channel Validation
            self.logger.info("Validating gift code channels...")
            self.cursor.execute("SELECT channel_id, alliance_id FROM giftcode_channel")
            channel_configs = self.cursor.fetchall()
            self.logger.info(f"Found {len(channel_configs)} gift code channel configurations in DB.")

            invalid_channels = []
            for channel_id, alliance_id in channel_configs:
                channel = self.bot.get_channel(channel_id)
                if not channel:
                    self.logger.warning(f"Channel ID {channel_id} (Alliance: {alliance_id}) is invalid or bot cannot access it. Marking for removal.")
                    invalid_channels.append(channel_id)
                elif not isinstance(channel, discord.TextChannel):
                    self.logger.warning(f"Channel ID {channel_id} (Alliance: {alliance_id}) is not a Text Channel. Marking for removal.")
                    invalid_channels.append(channel_id)
                elif not channel.permissions_for(channel.guild.me).send_messages:
                    self.logger.warning(f"Missing send message permissions in channel {channel_id}. Functionality may be limited.")

            if invalid_channels:
                self.logger.warning("Unreachable gift channels retained for administrator review: %s", invalid_channels)

            # Restore durable pending jobs at startup and on Discord reconnect.
            async with self.validation_queue_lock:
                self.validation_queue=deque(self.queue_store.queued())
                if self.validation_queue and (not self.validation_queue_task or self.validation_queue_task.done()):
                    self.validation_queue_task=asyncio.create_task(self.process_validation_queue())
            # Start periodic validation loop
            if not self.periodic_validation_loop.is_running():
                self.periodic_validation_loop.start()
                self.logger.info("Started periodic validation loop (2 hour interval)")
            
            # Start auto-retry redemption loop
            if not self.auto_retry_redemption_loop.is_running():
                self.auto_retry_redemption_loop.start()
                self.logger.info("Started automatic recovery (UTC 00:00 and 12:00)")
            
            if getattr(self,"progress_reporter",None) is not None:
                self.logger.info("GiftOps: Phase 10 progress ready")
            if getattr(self,"monitor_store",None) is not None:
                if not self.system_monitor_loop.is_running():
                    self.system_monitor_loop.start()
                self.logger.info("GiftOps: Phase 11 monitoring ready")
            # This checks the local command tree on this exact process. A
            # successful Discord sync still needs client-side verification.
            from .operations_home import open_operations_home, HOME_VERSION
            alliance = self.bot.get_cog("Alliance")
            if (HOME_VERSION == "20.2.1" and callable(open_operations_home)
                    and self.bot.tree.get_command("operations") is not None
                    and self.bot.tree.get_command("settings") is not None
                    and callable(getattr(alliance, "_show_settings_menu", None))
                    and callable(getattr(alliance, "_show_support_menu", None))):
                self.logger.info("GiftOps: operations home v%s ready / PID %s", HOME_VERSION, os.getpid())
                # Fixed readiness protocol expected by the installed VM guard.
                self.logger.info("GiftOps: Phase 20.1 operations home ready / PID %s", os.getpid())
            else:
                self.logger.error("GiftOps: operations home or settings support not ready locally")
            self.logger.info("GiftOps Cog: on_ready setup finished successfully.")

        except sqlite3.Error as db_err:
            self.logger.exception(f"DATABASE ERROR during on_ready setup: {db_err}")
        except Exception as e:
            self.logger.exception(f"UNEXPECTED ERROR during on_ready setup: {e}")

    @discord.ext.commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        log_file_path = os.path.join(self.log_directory, 'giftlog.txt')
        try:
            if message.author.bot or not message.guild:
                return

            # A channel may serve multiple alliances. A stale/foreign mapping
            # must not mask another valid mapping. Codes enter a shared library,
            # so one message produces ONE validation job, not one per alliance.
            bindings=self.cursor.execute(
                "SELECT alliance_id FROM giftcode_channel WHERE channel_id=?",
                (message.channel.id,)).fetchall()
            local=False
            for (aid,) in bindings:
                owner=self.alliance_cursor.execute(
                    "SELECT discord_server_id FROM alliance_list WHERE alliance_id=?",(aid,)).fetchone()
                if owner and owner[0]==message.guild.id:
                    local=True
                    break
            global_row=self.settings_cursor.execute(
                "SELECT global_gift_code_channel FROM botsettings WHERE id=1").fetchone()
            global_intake=bool(global_row and global_row[0]==message.channel.id)
            if not local and not global_intake:
                if bindings:
                    self.logger.warning("GiftOps: ignored stale or cross-guild intake channel configuration")
                return

            content = message.content.strip()
            if not content:
                return

            giftcode = None
            if local and re.fullmatch(r"[a-zA-Z0-9]+",content):
                giftcode=content
            elif local:
                code_match=re.search(r"Code:\s*(\S+)",content,re.IGNORECASE)
                if code_match:
                    giftcode=code_match.group(1)
            elif global_intake:
                # Global-only channels require an explicit Code: prefix.
                code_match=re.fullmatch(r"Code:\s*(\S+)",content,re.IGNORECASE)
                if code_match:
                    giftcode=code_match.group(1)
            if giftcode:
                giftcode=self.clean_gift_code(giftcode)
            if not giftcode:
                return

            log_timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            self.logger.info(f"{log_timestamp} GiftOps: [on_message] Detected potential code '{giftcode}' in channel {message.channel.id} (Msg ID: {message.id})")

            # Add to validation queue
            queued=await self.add_to_validation_queue(giftcode, "global_channel" if global_intake else "channel", message, message.channel)
            if getattr(self,"monitor_store",None) is not None:
                from utils.system_monitor import intake_event
                intake_event(self,message.guild.id,message.channel.id,queued)

        except Exception as e:
            self.logger.exception(f"GiftOps: UNEXPECTED Error in on_message handler: {str(e)}")
            traceback.print_exc()
            error_timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            error_details = traceback.format_exc()
            log_message_handler = (
                f"\n--- ERROR in on_message Handler ({error_timestamp}) ---\n"
                f"Message ID: {message.id if 'message' in locals() else 'N/A'}\n"
                f"Channel ID: {message.channel.id if 'message' in locals() else 'N/A'}\n"
                f"Error: {str(e)}\n"
                f"Traceback:\n{error_details}\n"
                f"---------------------------------------------------------\n"
            )
            try:
                self.giftlog.info(log_message_handler.strip())
            except Exception as log_e:
                self.logger.exception(f"GiftOps: CRITICAL - Failed to write on_message handler error log: {log_e}")



    def get_test_fid(self):
        # Legacy configured FID is a preference only, never a hard-coded external player.
        try:
            row = self.settings_cursor.execute(
                "SELECT test_fid FROM test_fid_settings ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return str(row[0]) if row and row[0] else None
        except sqlite3.Error:
            self.logger.exception("GiftOps: test FID settings unavailable")
            return None
    
    async def get_validation_fid(self):
        # Only registered members from alliances that opted into auto-redemption.
        # Never substitute an unrelated, hardcoded FID or guess a player's state.
        preferred = self.get_test_fid()
        try:
            enabled = [str(r[0]) for r in self.cursor.execute(
                "SELECT alliance_id FROM giftcodecontrol WHERE status = 1"
            ).fetchall()]
            if not enabled:
                return None, "no_enabled_alliance"
            valid = {
                str(aid) for aid, gid in self.alliance_cursor.execute(
                    "SELECT alliance_id, discord_server_id FROM alliance_list"
                ).fetchall()
                if normalize_state(gid) is not None and self.bot.get_guild(int(gid))
            }
            enabled = [aid for aid in enabled if aid in valid]
            if not enabled:
                return None, "no_bound_alliance"
            marks = ",".join("?" for _ in enabled)
            with closing(sqlite3.connect("file:db/users.sqlite?mode=ro", uri=True, timeout=10)) as db:
                rows = db.execute(
                    f"SELECT fid, kid FROM users WHERE alliance IN ({marks}) AND kid IS NOT NULL ORDER BY fid",
                    enabled,
                ).fetchall()
            candidates = [fid for fid, kid in rows if normalize_state(kid) is not None]
            if preferred:
                for fid in candidates:
                    if str(fid) == preferred:
                        return fid, "configured_member"
            return (candidates[0], "alliance_member") if candidates else (None, "no_known_state")
        except (sqlite3.Error, ValueError, TypeError):
            self.logger.exception("GiftOps: unable to resolve validation member")
            return None, "db_unavailable"
    
    async def validate_gift_code_immediately(self, giftcode, source="unknown"):
        """Immediately validate a gift code when it's added from any source.
        
        Args:
            giftcode: The gift code to validate
            source: Where the code came from ('api', 'button', 'channel')
            
        Returns:
            tuple: (is_valid, status_message)
        """
        try:
            # Clean the gift code
            giftcode = self.clean_gift_code(giftcode)
            
            # Get the best FID for validation
            validation_fid, fid_source = await self.get_validation_fid()
            
            self.logger.info(f"Validating gift code '{giftcode}' from {source} using {fid_source} FID: {validation_fid}")
            
            # Check if already validated
            self.cursor.execute("SELECT validation_status FROM gift_codes WHERE giftcode = ?", (giftcode,))
            existing = self.cursor.fetchone()
            
            if existing:
                status = existing[0]
                if status == 'invalid':
                    self.logger.info(f"Gift code '{giftcode}' already marked as invalid")
                    return False, "Code already marked as invalid"
                elif status == 'validated':
                    self.logger.info(f"Gift code '{giftcode}' already validated")
                    return True, "Code already validated"
            
            # Perform validation using the selected FID
            if validation_fid is None:
                return None, "No enabled alliance has a member with a known state"
            status = await self.claim_giftcode_rewards_wos(validation_fid, giftcode, skip_cache=True)
            
            # Handle validation results
            if status in ["SUCCESS", "RECEIVED", "SAME TYPE EXCHANGE", "TOO_SMALL_SPEND_MORE", "TOO_POOR_SPEND_MORE"]:
                # Valid code - mark as validated
                self.cursor.execute("""
                    INSERT OR REPLACE INTO gift_codes (giftcode, date, validation_status) 
                    VALUES (?, date('now'), 'validated')
                """, (giftcode,))
                self.conn.commit()
                
                # These statuses mean the code is valid but has requirements
                if status in ["TOO_SMALL_SPEND_MORE", "TOO_POOR_SPEND_MORE"]:
                    validation_msg = f"Code validated (has requirements)"
                    self.logger.info(f"Gift code '{giftcode}' is valid but has requirements: {status}")
                else:
                    validation_msg = f"Code validated successfully ({status})"
                    self.logger.info(f"Gift code '{giftcode}' validated successfully using {fid_source} FID")
                
                return True, validation_msg
                
            elif status in ["TIME_ERROR", "CDK_NOT_FOUND", "USAGE_LIMIT"]:
                # Invalid code - mark as invalid
                self.mark_code_invalid(giftcode)
                
                reason_map = {
                    "TIME_ERROR": "Code has expired",
                    "CDK_NOT_FOUND": "Code not found or incorrect",
                    "USAGE_LIMIT": "Usage limit reached"
                }
                reason = reason_map.get(status, f"Invalid ({status})")
                
                self.logger.warning(f"Gift code '{giftcode}' is invalid: {reason}")
                
                # Remove from API if needed
                if hasattr(self, 'api') and self.api:
                    asyncio.create_task(self.api.remove_giftcode(giftcode, from_validation=True))
                
                return False, reason
                
            else: # Other statuses - don't mark as invalid yet
                self.logger.warning(f"Gift code '{giftcode}' validation returned: {status}")
                return None, f"Validation inconclusive ({status})"
                
        except Exception as e:
            self.logger.exception(f"Error validating gift code '{giftcode}': {e}")
            return None, f"Validation error: {str(e)}"

    def encode_data(self, data, debug_sign_error=False):
        secret = self.wos_encrypt_key
        sorted_keys = sorted(data.keys())
        encoded_data = "&".join(
            [
                f"{key}={json.dumps(data[key]) if isinstance(data[key], dict) else data[key]}"
                for key in sorted_keys
            ]
        )
        sign = hashlib.md5(f"{encoded_data}{secret}".encode()).hexdigest()

        return {"sign": sign, **data}

    def batch_insert_user_giftcodes(self, user_giftcode_data):
        """Batch insert/update user giftcode records for better performance."""
        if not user_giftcode_data:
            return
        
        try: # Executemany for batch operations - much faster than individual inserts
            self.cursor.executemany("""
                INSERT OR REPLACE INTO user_giftcodes (fid, giftcode, status)
                VALUES (?, ?, ?)
            """, user_giftcode_data)
            
            self.conn.commit()
            self.logger.info(f"GiftOps: Batch inserted/updated {len(user_giftcode_data)} user giftcode records")
            
        except Exception as e:
            self.logger.exception(f"GiftOps: Error in batch_insert_user_giftcodes: {e}")
            self.conn.rollback()
            
    def batch_update_gift_codes_validation(self, giftcodes_to_validate):
        """Batch update gift codes validation status."""
        if not giftcodes_to_validate:
            return
            
        try:
            validation_data = [(giftcode,) for giftcode in giftcodes_to_validate]
            self.cursor.executemany("""
                UPDATE gift_codes 
                SET validation_status = 'validated' 
                WHERE giftcode = ? AND validation_status = 'pending'
            """, validation_data)
            
            self.conn.commit()
            updated_count = self.cursor.rowcount
            if updated_count > 0:
                self.logger.info(f"GiftOps: Batch validated {updated_count} gift codes")
            
        except Exception as e:
            self.logger.exception(f"GiftOps: Error in batch_update_gift_codes_validation: {e}")
            self.conn.rollback()
            
    def batch_get_user_giftcode_status(self, giftcode, fids):
        """Batch retrieve user giftcode status for multiple FIDs."""
        if not fids:
            return {}
            
        try:
            placeholders = ','.join('?' * len(fids))
            self.cursor.execute(f"""
                SELECT fid, status FROM user_giftcodes 
                WHERE giftcode = ? AND fid IN ({placeholders})
            """, (giftcode, *fids))
            
            results = dict(self.cursor.fetchall())
            self.logger.debug(f"GiftOps: Batch retrieved {len(results)} user giftcode statuses")
            return results
            
        except Exception as e:
            self.logger.exception(f"GiftOps: Error in batch_get_user_giftcode_status: {e}")
            return {}

    def mark_code_invalid(self, giftcode):
        """Mark a single gift code as invalid."""
        try:
            self.cursor.execute("""
                UPDATE gift_codes 
                SET validation_status = 'invalid' 
                WHERE giftcode = ? AND validation_status != 'invalid'
            """, (giftcode,))
            
            self.conn.commit()
            if self.cursor.rowcount > 0:
                self.logger.info(f"GiftOps: Marked gift code '{giftcode}' as invalid")
                
        except Exception as e:
            self.logger.exception(f"GiftOps: Error marking code '{giftcode}' as invalid: {e}")
            self.conn.rollback()

    def batch_process_alliance_results(self, results_batch):
        """Process a batch of alliance redemption results efficiently."""
        if not results_batch:
            return
        
        try:
            # Separate successful results
            successful_records = []
            codes_to_validate = set()
            
            for fid, giftcode, status in results_batch:
                if status in ["SUCCESS", "RECEIVED", "SAME TYPE EXCHANGE"]:
                    successful_records.append((fid, giftcode, status))
                    codes_to_validate.add(giftcode)
            
            # Batch insert successful records
            if successful_records:
                self.batch_insert_user_giftcodes(successful_records)
                
            # Batch validate codes
            if codes_to_validate:
                self.batch_update_gift_codes_validation(list(codes_to_validate))
                
            self.logger.info(f"GiftOps: Batch processed {len(successful_records)} successful, {len(codes_to_validate)} validated")
            
        except Exception as e:
            self.logger.exception(f"GiftOps: Error in batch_process_alliance_results: {e}")




    async def claim_giftcode_rewards_wos(self, player_id, giftcode, *, skip_cache=False, expected_alliance_id=None, expected_guild=None, target_mode=None):
        """State-aware redemption. No legacy login/CAPTCHA; only roster-backed FIDs."""
        giftcode = self.clean_gift_code(giftcode)
        start = time.monotonic()
        status = "ERROR"
        attempted_alliance = None
        kid = None
        try:
            if player_id is None:
                status = "NO_STATE"
                return status
            # A fresh read also guards against a member moving since queue creation.
            with closing(sqlite3.connect("file:db/users.sqlite?mode=ro", uri=True, timeout=10)) as db:
                row = db.execute("SELECT kid, alliance FROM users WHERE fid = ?", (player_id,)).fetchone()
            if not row or expected_alliance_id is not None and str(row[1]) != str(expected_alliance_id):
                status = "MEMBER_NOT_IN_ALLIANCE"
                return status
            if not skip_cache:
                cached = self.cursor.execute(
                    "SELECT status FROM user_giftcodes WHERE fid = ? AND giftcode = ?",
                    (player_id, giftcode),
                ).fetchone()
                if cached and cached[0] in SUCCESS_STATUSES:
                    status = cached[0]
                    return status
            kid = normalize_state(row[0])
            if kid is None:
                status = "NO_STATE"
                return status
            # One request at a time, honor server Retry-After. Timestamp in seconds.
            async with self._redemption_lock:
                wait = self._redemption_not_before - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                # The cooldown may be long. Re-read the latest roster and cached
                # success under the serialization lock before sending anything.
                with closing(sqlite3.connect("file:db/users.sqlite?mode=ro", uri=True, timeout=10)) as db:
                    row = db.execute("SELECT kid, alliance FROM users WHERE fid = ?", (player_id,)).fetchone()
                if not row or (expected_alliance_id is not None and str(row[1]) != str(expected_alliance_id)):
                    status = "MEMBER_NOT_IN_ALLIANCE"
                    return status
                kid = normalize_state(row[0])
                if kid is None:
                    status = "NO_STATE"
                    return status
                if not skip_cache:
                    cached=self.cursor.execute("SELECT status FROM user_giftcodes WHERE fid=? AND giftcode=?",(player_id,giftcode)).fetchone()
                    if cached and cached[0] in SUCCESS_STATUSES:
                        status=cached[0]
                        return status
                attempted_alliance = row[1]
                if expected_guild is not None:
                    current=self.alliance_cursor.execute("SELECT discord_server_id FROM alliance_list WHERE alliance_id=?",(attempted_alliance,)).fetchone()
                    if not current or current[0]!=expected_guild:
                        status="MEMBER_NOT_IN_ALLIANCE"
                        return status
                if target_mode is not None:
                    from utils.gift_dashboard import eligible_status, classify_member, table_exists
                    previous=self.cursor.execute("SELECT status FROM user_giftcodes WHERE fid=? AND giftcode=?",(player_id,giftcode)).fetchone()
                    attempt={}
                    if table_exists(self.conn,"gift_redemption_attempts"):
                        found=self.cursor.execute("SELECT status FROM gift_redemption_attempts WHERE fid=? AND giftcode=? AND alliance_id=? AND kid=?",
                                                  (player_id,giftcode,attempted_alliance,kid)).fetchone()
                        if found:
                            attempt[(int(player_id),kid)]=found[0]
                    checked=classify_member({"fid":int(player_id),"kid":kid},previous[0] if previous else None,attempt)
                    if not eligible_status(checked,target_mode):
                        status="NO_LONGER_ELIGIBLE"
                        return status
                payload = self.encode_data({
                    "fid": str(player_id), "cdk": giftcode, "kid": str(kid),
                    "time": str(int(time.time())),
                })
                def submit():
                    with requests.Session() as session:
                        session.headers.update(self.wos_api_headers)
                        response = session.post(self.wos_giftcode_url, data=payload, timeout=(10, 30))
                        try:
                            body = response.json()
                        except (ValueError, TypeError):
                            body = {}
                        return response.status_code, body, response.headers.get("Retry-After")
                from utils.durable_redemption import begin_claim, finish_claim
                guarded=begin_claim(self.conn,player_id,giftcode,attempted_alliance,kid)
                if guarded is not None:
                    status=guarded
                    return status
                self.processing_stats["redemption_submissions"] += 1
                try:
                    http_status, body, retry_after = await asyncio.to_thread(submit)
                    status = classify_response(http_status, body)
                    # A gateway error or unrecognized body cannot prove no reward was granted.
                    if http_status>=500 or status=="UNKNOWN_API_RESPONSE":
                        status="OUTCOME_UNKNOWN"
                except asyncio.CancelledError:
                    # Keep SENDING durable. The background HTTP thread may still finish.
                    raise
                except Exception:
                    status="OUTCOME_UNKNOWN"
                    retry_after=None
                delay = retry_after_seconds(retry_after)
                if status in {"TIMEOUT_RETRY","OUTCOME_UNKNOWN"}:
                    delay = max(delay, 60.0)
                self._redemption_not_before = max(self._redemption_not_before, time.monotonic() + delay)
                try:
                    finish_claim(self.conn,player_id,giftcode,attempted_alliance,kid,status,delay)
                except Exception:
                    self.logger.exception("GiftOps: outcome commit unavailable; submission kept fenced")
                    status="OUTCOME_UNKNOWN"
                    return status
            if status in {"STATE_MISMATCH", "ROLE_NOT_EXIST"}:
                self.logger.warning("GiftOps: roster review required (FID %s state %s): %s; member retained",
                                    player_id, kid, status)
            # Log classified outcomes only; never write the signed request or secrets.
            self.giftlog.info("Redemption: FID=%s state=%s status=%s", player_id, kid, status)
        except sqlite3.Error:
            status = "DB_UNAVAILABLE"
            self.logger.exception("GiftOps: redemption database unavailable")
        except requests.exceptions.RequestException as e:
            status = "CONNECTION_ERROR"
            self.logger.warning("GiftOps: redemption request failed: %s", type(e).__name__)
        except Exception:
            status = "ERROR"
            self.logger.exception("GiftOps: unexpected redemption failure")
        finally:
            self.processing_stats["total_fids_processed"] += 1
            self.processing_stats["total_processing_time"] += time.monotonic() - start
            self.logger.info("GiftOps: FID %s code %s completed: %s", player_id, giftcode, status)
        return status
    
    async def scan_historical_messages(self, channel: discord.TextChannel, alliance_id: int) -> dict:
        """Scan historical messages in a channel for gift codes with consolidated results.
        
        Args:
            channel: The Discord channel to scan
            alliance_id: The alliance ID for this channel
            
        Returns:
            dict: Scan results with detailed breakdown
        """
        try:
            fetch_limit = 75  # Limit to prevent excessive scanning
            
            self.logger.info(f"Scanning historical messages in channel {channel.id} for alliance {alliance_id}")
            
            # Collect messages to process
            messages_to_process = []
            async for message in channel.history(limit=fetch_limit, oldest_first=False):
                # Skip bot messages and empty messages
                if message.author == self.bot.user or not message.content:
                    continue
                
                # Check if we've already reacted to this message
                bot_reactions = {str(reaction.emoji) for reaction in message.reactions if reaction.me}
                if bot_reactions.intersection(["✅", "❌", "⚠️", "❓", "ℹ️"]):
                    continue
                
                messages_to_process.append(message)
            
            self.logger.info(f"Found {len(messages_to_process)} messages to process")
            
            # Results tracking
            scan_results = {
                'total_codes_found': 0,
                'new_codes': [],
                'existing_valid': [],
                'existing_invalid': [],
                'existing_pending': [],
                'validation_results': {},
                'messages_scanned': len(messages_to_process)
            }
            
            # Process each message and collect codes
            codes_to_validate = []
            message_code_map = {}
            
            for message in messages_to_process:
                content = message.content.strip()
                giftcode = None
                
                # Check for gift code patterns
                if len(content.split()) == 1:
                    if re.match(r'^[a-zA-Z0-9]+$', content):
                        giftcode = content
                else:
                    code_match = re.search(r'Code:\s*(\S+)', content, re.IGNORECASE)
                    if code_match:
                        potential_code = code_match.group(1)
                        if re.match(r'^[a-zA-Z0-9]+$', potential_code):
                            giftcode = potential_code
                
                if giftcode:
                    giftcode = self.clean_gift_code(giftcode)
                    scan_results['total_codes_found'] += 1
                    message_code_map[giftcode] = message
                    
                    # Check if code already exists
                    self.cursor.execute("SELECT validation_status FROM gift_codes WHERE giftcode = ?", (giftcode,))
                    result = self.cursor.fetchone()
                    
                    if result:
                        # Code exists, categorize by status
                        status = result[0]
                        if status == 'validated':
                            scan_results['existing_valid'].append(giftcode)
                        elif status == 'invalid':
                            scan_results['existing_invalid'].append(giftcode)
                        else:
                            scan_results['existing_pending'].append(giftcode)
                    else:
                        # New code found - will need validation
                        scan_results['new_codes'].append(giftcode)
                        codes_to_validate.append(giftcode)
            
            # Validate new codes in batch without individual messages
            if codes_to_validate:
                self.logger.info(f"Validating {len(codes_to_validate)} new codes from history scan")
                
                for giftcode in codes_to_validate:
                    # Add to database first
                    self.cursor.execute("""
                        INSERT OR IGNORE INTO gift_codes (giftcode, alliance_id, validation_status, created_at)
                        VALUES (?, ?, 'pending', ?)
                    """, (giftcode, alliance_id, datetime.now().isoformat()))
                    self.conn.commit()
                    
                    # Validate the code silently (no individual messages)
                    is_valid = await self._validate_gift_code_silent(giftcode)
                    
                    # Update database with result
                    new_status = 'validated' if is_valid else 'invalid'
                    self.cursor.execute("""
                        UPDATE gift_codes 
                        SET validation_status = ?
                        WHERE giftcode = ?
                    """, (new_status, giftcode))
                    self.conn.commit()
                    
                    # Store validation result
                    scan_results['validation_results'][giftcode] = is_valid
                    
                    # Add appropriate reaction to message
                    if giftcode in message_code_map:
                        message = message_code_map[giftcode]
                        emoji = "✅" if is_valid else "❌"
                        await message.add_reaction(emoji)
                    
                    # Small delay between validations
                    await asyncio.sleep(1.0)
            
            # Add reactions to existing codes
            for giftcode in scan_results['existing_valid']:
                if giftcode in message_code_map:
                    await message_code_map[giftcode].add_reaction("✅")
            
            for giftcode in scan_results['existing_invalid']:
                if giftcode in message_code_map:
                    await message_code_map[giftcode].add_reaction("❌")
                    
            for giftcode in scan_results['existing_pending']:
                if giftcode in message_code_map:
                    await message_code_map[giftcode].add_reaction("⚠️")
            
            # Send consolidated results message
            await self._send_scan_results_message(channel, scan_results, alliance_id)
            
            self.logger.info(f"History scan complete. Results: {scan_results}")
            return scan_results
            
        except Exception as e:
            self.logger.exception(f"Error scanning historical messages: {e}")
            return {'total_codes_found': 0, 'messages_scanned': 0}

    async def _validate_gift_code_silent(self, giftcode: str) -> bool:
        """Validate a gift code silently without sending Discord messages.
        
        Args:
            giftcode: The gift code to validate
            
        Returns:
            bool: True if valid, False if invalid
        """
        try:
            # Use the existing validate_gift_code_immediately method
            is_valid, validation_msg = await self.validate_gift_code_immediately(giftcode, "historical_scan")
            return is_valid
        except Exception as e:
            self.logger.exception(f"Error in silent validation for {giftcode}: {e}")
            return False

    async def _send_scan_results_message(self, channel: discord.TextChannel, results: dict, alliance_id: int):
        """Send a consolidated scan results message to the channel.
        
        Args:
            channel: The Discord channel to send the message to
            results: The scan results dictionary
            alliance_id: The alliance ID
        """
        try:
            # Get alliance name
            self.alliance_cursor.execute("SELECT name FROM alliance_list WHERE alliance_id = ?", (alliance_id,))
            alliance_result = self.alliance_cursor.fetchone()
            alliance_name = alliance_result[0] if alliance_result else f"Alliance {alliance_id}"
            
            # Build results embed
            embed = discord.Embed(
                title="🔍 History Scan Results",
                description=f"**Alliance:** {alliance_name}\n**Channel:** #{channel.name}",
                color=discord.Color.blue()
            )
            
            # Summary stats
            total_found = results['total_codes_found']
            messages_scanned = results['messages_scanned']
            
            embed.add_field(
                name="📊 Scan Summary",
                value=f"**Messages Scanned:** {messages_scanned}\n**Total Codes Found:** {total_found}",
                inline=False
            )
            
            # New codes validation results
            if results['new_codes']:
                new_valid = [code for code, is_valid in results['validation_results'].items() if is_valid]
                new_invalid = [code for code, is_valid in results['validation_results'].items() if not is_valid]
                
                validation_text = ""
                if new_valid:
                    validation_text += f"✅ **Valid Codes ({len(new_valid)}):**\n"
                    for code in new_valid[:5]: # Limit display to avoid message length issues
                        validation_text += f"  • `{code}`\n"
                    if len(new_valid) > 5:
                        validation_text += f"  • ... and {len(new_valid) - 5} more\n"
                    validation_text += "\n"
                
                if new_invalid:
                    validation_text += f"❌ **Invalid Codes ({len(new_invalid)}):**\n"
                    for code in new_invalid[:5]:
                        validation_text += f"  • `{code}`\n"
                    if len(new_invalid) > 5:
                        validation_text += f"  • ... and {len(new_invalid) - 5} more\n"
                
                if validation_text:
                    embed.add_field(
                        name="🆕 New Codes Validated",
                        value=validation_text,
                        inline=False
                    )
            
            # Existing codes summary
            existing_summary = ""
            if results['existing_valid']:
                existing_summary += f"✅ Previously Valid: {len(results['existing_valid'])}\n"
            if results['existing_invalid']:
                existing_summary += f"❌ Previously Invalid: {len(results['existing_invalid'])}\n"
            if results['existing_pending']:
                existing_summary += f"⚠️ Pending Validation: {len(results['existing_pending'])}\n"
            
            if existing_summary:
                embed.add_field(
                    name="📋 Previously Found Codes",
                    value=existing_summary,
                    inline=False
                )
            
            # Add footer
            embed.set_footer(text="History scan complete. Check message reactions for individual code status.")
            
            # Send the message
            await channel.send(embed=embed)
            
        except Exception as e:
            self.logger.exception(f"Error sending scan results message: {e}")

    async def cleanup_old_invalid_codes(self):
        """Remove invalid gift codes older than 7 days from the database."""
        try:
            # Calculate the cutoff date (7 days ago)
            from datetime import datetime, timedelta
            cutoff_date = (datetime.now() - timedelta(days=7)).isoformat()
            
            # Get count of codes that will be deleted for logging
            self.cursor.execute("""
                SELECT COUNT(*) FROM gift_codes 
                WHERE validation_status = 'invalid' 
                AND date < ?
            """, (cutoff_date,))
            delete_count = self.cursor.fetchone()[0]
            
            if delete_count > 0:
                # Delete old invalid codes
                self.cursor.execute("""
                    DELETE FROM gift_codes 
                    WHERE validation_status = 'invalid' 
                    AND date < ?
                """, (cutoff_date,))
                
                # Also clean up any related user_giftcodes entries for deleted codes
                # Keep successful receipts even after a code is removed/re-added.
                self.cursor.execute("""
                    DELETE FROM user_giftcodes
                    WHERE giftcode NOT IN (SELECT giftcode FROM gift_codes)
                      AND status NOT IN ('SUCCESS','RECEIVED','SAME TYPE EXCHANGE')
                """)
                
                self.conn.commit()
                self.logger.info(f"Cleaned up {delete_count} invalid gift codes older than 7 days")
            else:
                self.logger.info("No old invalid gift codes found for cleanup")
                
        except Exception as e:
            self.logger.exception(f"Error during invalid codes cleanup: {e}")

    @tasks.loop(seconds=7200)
    async def periodic_validation_loop(self):
        """Periodically validate existing codes that are marked as 'valid' or 'pending'."""
        loop_start_time = datetime.now()
        self.logger.info(f"\nGiftOps: periodic_validation_loop running at {loop_start_time.strftime('%Y-%m-%d %H:%M:%S')}")

        from utils.system_monitor import begin_run,end_run
        run_id=begin_run(self,"validation","scheduled")
        run_result="interrupted"
        partial=False
        try:
            # Check if we need to run daily cleanup (once per day)
            current_date = loop_start_time.date()
            if self._last_cleanup_date != current_date:
                self.logger.info("Running daily cleanup of old invalid gift codes...")
                await self.cleanup_old_invalid_codes()
                self._last_cleanup_date = current_date
            
            # Check if validation is already in progress to avoid conflicts
            async with self._validation_lock:
                # Get codes that need validation (pending or validated)
                self.cursor.execute("""
                    SELECT giftcode, validation_status 
                    FROM gift_codes 
                    WHERE validation_status IN ('pending', 'validated')
                """)
                codes_to_check = self.cursor.fetchall()
                
                if not codes_to_check:
                    self.logger.info("GiftOps: No codes need periodic validation.")
                    run_result="idle"
                    return
                
                self.logger.info(f"GiftOps: Found {len(codes_to_check)} codes to validate periodically.")
                
                # Get test FID for validation
                test_fid, fid_source = await self.get_validation_fid()
                if test_fid is None:
                    self.logger.warning("GiftOps: no eligible member with known state; validation deferred")
                    run_result="deferred"
                    return
                self.logger.info(f"GiftOps: Using {fid_source} FID {test_fid} for periodic validation.")
                
                codes_checked = 0
                codes_invalidated = 0
                codes_still_valid = 0
                
                for giftcode, current_status in codes_to_check:
                    # Skip if we've checked too many codes (to prevent long-running loops)
                    if codes_checked >= 20:
                        self.logger.info("GiftOps: Reached periodic validation limit of 20 codes per run.")
                        break
                    
                    try:
                        self.logger.info(f"GiftOps: Periodically validating code '{giftcode}' (current status: {current_status})")
                        
                        # Check the code with test FID
                        status = await self.claim_giftcode_rewards_wos(test_fid, giftcode, skip_cache=True)
                        codes_checked += 1
                        
                        if status in ["TIME_ERROR", "CDK_NOT_FOUND", "USAGE_LIMIT"]: # Code is now invalid
                            self.logger.info(f"GiftOps: Code '{giftcode}' is now invalid (status: {status}). Updating database.")
                            
                            self.cursor.execute("UPDATE gift_codes SET validation_status = 'invalid' WHERE giftcode = ?", (giftcode,))
                            # Clear redemption status for the test fid
                            self.conn.commit()
                            
                            codes_invalidated += 1
                            
                            # Remove from API if present
                            if hasattr(self, 'api') and self.api:
                                asyncio.create_task(self.api.remove_giftcode(giftcode, from_validation=True))
                            
                            # Notify admins about invalidated code
                            self.settings_cursor.execute("SELECT id FROM admin WHERE is_initial = 1")
                            admin_ids = [row[0] for row in self.settings_cursor.fetchall()]
                            
                            for admin_id in admin_ids:
                                try:
                                    admin_user = await self.bot.fetch_user(admin_id)
                                    if admin_user:
                                        embed = discord.Embed(
                                            title="❌ Gift Code Invalidated",
                                            description=f"Code `{giftcode}` has been invalidated during periodic validation.\nStatus: {status}",
                                            color=discord.Color.red(),
                                            timestamp=datetime.now()
                                        )
                                        await admin_user.send(embed=embed)
                                except Exception as e:
                                    self.logger.exception(f"Error notifying admin {admin_id}: {e}")
                        
                        elif status in ["SUCCESS", "RECEIVED", "SAME TYPE EXCHANGE", "TOO_SMALL_SPEND_MORE", "TOO_POOR_SPEND_MORE"]:
                            codes_still_valid += 1
                            
                            # Update to validated if it was pending
                            if current_status == 'pending':
                                self.logger.info(f"GiftOps: Code '{giftcode}' confirmed valid. Updating status to 'validated'.")
                                self.cursor.execute("UPDATE gift_codes SET validation_status = 'validated' WHERE giftcode = ? AND validation_status = 'pending'", (giftcode,))
                                self.conn.commit()
                                await self._process_auto_use(giftcode)
                                
                                # Send to API if newly validated
                                if hasattr(self, 'api') and self.api:
                                    asyncio.create_task(self.api.add_giftcode(giftcode))
                        
                        else:
                            partial=True
                            self.logger.info(f"GiftOps: Code '{giftcode}' returned status '{status}' during periodic validation.")
                            
                            # Extra delay for CAPTCHA_TOO_FREQUENT errors
                            if status == "CAPTCHA_TOO_FREQUENT":
                                self.logger.info(f"GiftOps: Encountered CAPTCHA_TOO_FREQUENT, waiting 60-90 seconds before next validation")
                                await asyncio.sleep(random.uniform(60.0, 90.0))
                                continue
                        
                        # Wait between validations to avoid rate limiting
                        await asyncio.sleep(random.uniform(30.0, 60.0))
                        
                    except Exception as e:
                        partial=True
                        self.logger.exception(f"Error validating code '{giftcode}' during periodic check: {e}")
                        await asyncio.sleep(5) # Longer wait on error
                
                self.logger.info(f"GiftOps: Periodic validation complete. Checked: {codes_checked}, Invalidated: {codes_invalidated}, Still valid: {codes_still_valid}")
            
            run_result="partial" if partial else "completed"
            loop_end_time = datetime.now()
            self.logger.info(f"GiftOps: periodic_validation_loop finished at {loop_end_time.strftime('%Y-%m-%d %H:%M:%S')}. Duration: {loop_end_time - loop_start_time}\n")

        except Exception as e:
            run_result="failed"
            self.logger.exception(f"GiftOps: Error in periodic_validation_loop: {str(e)}")
            # Wait before next attempt to avoid rapid error loops
            await asyncio.sleep(60)
        finally:
            end_run(self,run_id,run_result)

    @periodic_validation_loop.before_loop
    async def before_periodic_validation_loop(self):
        self.logger.info("GiftOps: Waiting for bot to be ready before starting periodic_validation_loop...")
        await self.bot.wait_until_ready()
        self.logger.info("GiftOps: Bot is ready, periodic_validation_loop will start.")

    @tasks.loop(time=[utc_clock_time(0,tzinfo=timezone.utc),utc_clock_time(12,tzinfo=timezone.utc)])
    async def auto_retry_redemption_loop(self):
        """Only first attempts and explicitly transient outcomes for enabled alliances."""
        await self._run_recovery("scheduled")

    async def _run_recovery(self,trigger):
        from utils.gift_dashboard import GiftDashboardStore
        from utils.member_management_v2 import RosterError
        from utils.system_monitor import begin_run,end_run
        store=GiftDashboardStore()
        run_id=begin_run(self,"recovery",trigger)
        run_result="interrupted"
        eligible_found=False
        try:
            codes=[r["code"] for r in store.codes() if r["validation"]=="validated"]
            alliances=self.cursor.execute("SELECT alliance_id FROM giftcodecontrol WHERE status=1").fetchall()
            for (aid,) in alliances:
                binding=self.alliance_cursor.execute("SELECT discord_server_id FROM alliance_list WHERE alliance_id=?",(aid,)).fetchone()
                if not binding or not binding[0]:
                    continue
                for code in codes:
                    try:
                        fids=store.eligible(binding[0],aid,code,"recover")
                        if fids:
                            eligible_found=True
                            await self.add_to_validation_queue(code,"auto-recovery",operation_type="recovery",alliance_id=aid,
                                target_mode="recover",target_fids=fids,expected_guild=binding[0])
                    except RosterError:
                        continue
            run_result="completed" if eligible_found else "idle"
        except sqlite3.Error:
            run_result="failed"
            self.logger.exception("GiftOps: recovery queue database unavailable")
        except Exception:
            run_result="failed"
            raise
        finally:
            end_run(self,run_id,run_result)

    @auto_retry_redemption_loop.before_loop
    async def before_auto_retry_loop(self):
        """At startup catch up once, then use Discord's absolute UTC schedule."""
        await self.bot.wait_until_ready()
        await self._run_recovery("startup")

    @tasks.loop(minutes=15)
    async def system_monitor_loop(self):
        from .system_monitor_hub import send_alerts
        try:
            await send_alerts(self)
        except Exception:
            self.logger.warning("GiftOps: monitoring inspection unavailable")

    @system_monitor_loop.before_loop
    async def before_system_monitor(self):
        await self.bot.wait_until_ready()

    async def manual_retry_check(self, interaction: discord.Interaction = None):
        """手動觸發重試檢查（可由管理員調用）"""
        try:
            if interaction:
                await interaction.response.defer(ephemeral=True)
                await interaction.followup.send(
                    "🔄 開始手動重試檢查...\n這可能需要幾分鐘，請查看日誌以獲取詳細資訊。",
                    ephemeral=True
                )
            
            self.logger.info("[手動重試] 管理員觸發手動重試檢查")
            
            # 執行與自動循環相同的邏輯
            await self._run_recovery("manual")
            
            if interaction:
                await interaction.followup.send("✅ 手動重試檢查完成！", ephemeral=True)
        except Exception as e:
            self.logger.exception(f"[手動重試] 手動重試檢查發生錯誤: {e}")
            if interaction:
                await interaction.followup.send(f"❌ 重試檢查失敗: {str(e)}", ephemeral=True)


    async def show_ocr_settings(self, interaction: discord.Interaction):
        # Keep the old callback route stable, but expose only current-guild diagnostics.
        if not await check_permission(interaction, admin_only=True):
            return
        gid = interaction.guild_id
        if not gid:
            return
        rows = self.alliance_cursor.execute(
            "SELECT alliance_id, name FROM alliance_list WHERE discord_server_id = ?", (gid,)
        ).fetchall()
        enabled = {str(r[0]) for r in self.cursor.execute(
            "SELECT alliance_id FROM giftcodecontrol WHERE status = 1"
        ).fetchall()}
        lines = []
        with closing(sqlite3.connect("file:db/users.sqlite?mode=ro", uri=True)) as db:
            for aid, name in rows:
                kids = [r[0] for r in db.execute("SELECT kid FROM users WHERE alliance = ?", (str(aid),))]
                known = sum(normalize_state(k) is not None for k in kids)
                states = sorted({normalize_state(k) for k in kids if normalize_state(k) is not None})
                state_text = ", ".join(map(str, states)) or "未設定"
                lines.append(f"**{name}（聯盟 ID：{aid}）**｜自動兌換：{'開啟' if str(aid) in enabled else '關閉'}"
                             f"｜州別已知 {known}/{len(kids)}｜州：{state_text}")
        embed = discord.Embed(title="🎁 禮品碼兌換診斷",
            description="新版 API 需要玩家 FID 與實際州別，不再使用 CAPTCHA。\n確認為單州聯盟時，可填補缺失州別；現有有效州別不會被覆寫。\n\n" +
                        ("\n".join(lines)[:3500] or "此伺服器尚無聯盟。"),
            color=discord.Color.blue())
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, view=RedemptionDiagnosticsView(self, gid), ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, view=RedemptionDiagnosticsView(self, gid), ephemeral=True)


    async def validate_gift_codes(self):
        try:
            self.cursor.execute("SELECT giftcode, validation_status FROM gift_codes WHERE validation_status != 'invalid'")
            all_codes = self.cursor.fetchall()
            
            self.settings_cursor.execute("SELECT id FROM admin WHERE is_initial = 1")
            admin_ids = [row[0] for row in self.settings_cursor.fetchall()]
            
            if not all_codes:
                self.logger.info("[validate_gift_codes] No codes found needing validation.")
                return

            for giftcode, current_db_status in all_codes:
                if current_db_status == 'invalid':
                    self.logger.info(f"[validate_gift_codes] Skipping already invalid code: {giftcode}")
                    continue

                self.logger.info(f"[validate_gift_codes] Validating code: {giftcode} (current DB status: {current_db_status})")
                test_fid, _source = await self.get_validation_fid()
                status = await self.claim_giftcode_rewards_wos(test_fid, giftcode, skip_cache=True)

                if status in ["TIME_ERROR", "CDK_NOT_FOUND", "USAGE_LIMIT"]:
                    self.logger.info(f"[validate_gift_codes] Code {giftcode} found to be invalid with status: {status}. Updating DB.")
                    
                    self.cursor.execute("UPDATE gift_codes SET validation_status = 'invalid' WHERE giftcode = ?", (giftcode,))
                    self.conn.commit()
                    
                    if hasattr(self, 'api') and self.api:
                        asyncio.create_task(self.api.remove_giftcode(giftcode, from_validation=True))

                    reason_map = {
                        "TIME_ERROR": "Code has expired (TIME_ERROR)",
                        "CDK_NOT_FOUND": "Code not found or incorrect (CDK_NOT_FOUND)",
                        "USAGE_LIMIT": "Usage limit reached (USAGE_LIMIT)"
                    }
                    detailed_reason = reason_map.get(status, f"Code invalid ({status})")

                    admin_embed = discord.Embed(
                        title="🎁 Gift Code Invalidated",
                        description=(
                            f"**Gift Code Details**\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"🎁 **Gift Code:** `{giftcode}`\n"
                            f"❌ **Status:** {detailed_reason}\n"
                            f"📝 **Action:** Code marked as invalid in database\n"
                            f"⏰ **Time:** <t:{int(datetime.now().timestamp())}:R>\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        ),
                        color=discord.Color.orange()
                    )
                    
                    for admin_id in admin_ids:
                        try:
                            admin_user = await self.bot.fetch_user(admin_id)
                            if admin_user:
                                await admin_user.send(embed=admin_embed)
                        except Exception as e:
                            self.logger.exception(f"Error sending message to admin {admin_id}: {str(e)}")
                
                elif status in ["SUCCESS", "RECEIVED", "SAME TYPE EXCHANGE", "TOO_SMALL_SPEND_MORE", "TOO_POOR_SPEND_MORE"] and current_db_status == 'pending':
                    self.logger.info(f"[validate_gift_codes] Code {giftcode} confirmed valid. Updating status to 'validated'.")
                    self.cursor.execute("UPDATE gift_codes SET validation_status = 'validated' WHERE giftcode = ? AND validation_status = 'pending'", (giftcode,))
                    self.conn.commit()

                    if hasattr(self, 'api') and self.api:
                        asyncio.create_task(self.api.add_giftcode(giftcode))
                    
                await asyncio.sleep(60)
                
        except Exception as e:
            self.logger.exception(f"Error in validate_gift_codes: {str(e)}")

    async def handle_success(self, message, giftcode):
        test_fid, _source = await self.get_validation_fid()
        status = await self.claim_giftcode_rewards_wos(test_fid, giftcode, skip_cache=True)
        
        if status in ["SUCCESS", "RECEIVED", "SAME TYPE EXCHANGE"]:
            self.cursor.execute("SELECT 1 FROM gift_codes WHERE giftcode = ?", (giftcode,))
            if not self.cursor.fetchone():
                self.cursor.execute("INSERT INTO gift_codes (giftcode, date) VALUES (?, ?)", (giftcode, datetime.now()))
                self.conn.commit()
                
                try:
                    asyncio.create_task(self.api.add_giftcode(giftcode))
                except:
                    pass
                
                await message.add_reaction("✅")
                await message.reply("Gift code successfully added.", mention_author=False)
        elif status == "TIME_ERROR":
            await self.handle_time_error(message)
        elif status == "CDK_NOT_FOUND":
            await self.handle_cdk_not_found(message)
        elif status == "USAGE_LIMIT":
            await message.add_reaction("❌")
            await message.reply("Usage limit has been reached for this code.", mention_author=False)

    async def handle_already_received(self, message, giftcode):
        test_fid, _source = await self.get_validation_fid()
        status = await self.claim_giftcode_rewards_wos(test_fid, giftcode, skip_cache=True)
        
        if status in ["SUCCESS", "RECEIVED", "SAME TYPE EXCHANGE"]:
            self.cursor.execute("SELECT 1 FROM gift_codes WHERE giftcode = ?", (giftcode,))
            if not self.cursor.fetchone():
                self.cursor.execute("INSERT INTO gift_codes (giftcode, date) VALUES (?, ?)", (giftcode, datetime.now()))
                self.conn.commit()
                
                try:
                    asyncio.create_task(self.api.add_giftcode(giftcode))
                except:
                    pass
                
                await message.add_reaction("✅")
                await message.reply("Gift code successfully added.", mention_author=False)
        elif status == "TIME_ERROR":
            await self.handle_time_error(message)
        elif status == "CDK_NOT_FOUND":
            await self.handle_cdk_not_found(message)
        elif status == "USAGE_LIMIT":
            await message.add_reaction("❌")
            await message.reply("Usage limit has been reached for this code.", mention_author=False)

    async def handle_cdk_not_found(self, message):
        await message.add_reaction("❌")
        await message.reply("The gift code is incorrect.", mention_author=False)

    async def handle_time_error(self, message):
        await message.add_reaction("❌")
        await message.reply("Gift code expired.", mention_author=False)

    async def handle_timeout_retry(self, message, giftcode):
        self.cursor.execute("SELECT 1 FROM gift_codes WHERE giftcode = ?", (giftcode,))
        if not self.cursor.fetchone():
            await message.add_reaction("⏳")

    async def get_admin_info(self, user_id):
        self.settings_cursor.execute("""
            SELECT id, is_initial FROM admin WHERE id = ?
        """, (user_id,))
        return self.settings_cursor.fetchone()

    async def get_alliance_names(self, user_id, is_global=False, guild_id=None):
        """
        Get alliance names for a user.
        
        Args:
            user_id: Discord user ID
            is_global: If True, return all alliances (admin only). Otherwise filter by guild.
            guild_id: Guild ID for filtering (required if not is_global)
        """
        # ALWAYS filter by guild_id to maintain guild isolation
        # Even global admins should only see current guild's alliances
        if guild_id is None:
            return []
        
        if is_global:
            # Global admins see all alliances in THIS guild only
            self.alliance_cursor.execute("""
                SELECT name FROM alliance_list
                WHERE discord_server_id = ?
            """, (guild_id,))
            return [row[0] for row in self.alliance_cursor.fetchall()]
        else:
            # Non-global admins: check adminserver for specific alliance assignments
            self.settings_cursor.execute("""
                SELECT alliances_id FROM adminserver WHERE admin = ?
            """, (user_id,))
            alliance_ids = [row[0] for row in self.settings_cursor.fetchall()]
            
            if alliance_ids:
                placeholders = ','.join('?' * len(alliance_ids))
                # Filter by both alliance_id AND guild_id
                self.alliance_cursor.execute(f"""
                    SELECT name FROM alliance_list 
                    WHERE alliance_id IN ({placeholders})
                    AND discord_server_id = ?
                """, alliance_ids + [guild_id])
                return [row[0] for row in self.alliance_cursor.fetchall()]
            
            # If no special alliances assigned, return all from this guild
            self.alliance_cursor.execute("""
                SELECT name FROM alliance_list
                WHERE discord_server_id = ?
            """, (guild_id,))
            return [row[0] for row in self.alliance_cursor.fetchall()]

    async def get_available_alliances(self, interaction: discord.Interaction):
        """
        Get alliances available to the user in the current guild context.
        
        Args:
            interaction: Discord interaction containing guild context
            
        Returns:
            List of (alliance_id, name) tuples for current guild
        """
        user_id = interaction.user.id
        guild_id = interaction.guild_id if interaction.guild else None
        
        # Require guild context for safety
        if not guild_id:
            return []

        admin_info = await self.get_admin_info(user_id)
        if not admin_info:
            return []

        is_global = admin_info[1] == 1

        if is_global:
            # Even global admins should only see current guild's alliances
            # This maintains proper multi-guild isolation
            self.alliance_cursor.execute("""
                SELECT alliance_id, name FROM alliance_list
                WHERE discord_server_id = ?
            """, (guild_id,))
            return self.alliance_cursor.fetchall()

        # Non-global users: show alliances from current guild only
        if guild_id:
            self.alliance_cursor.execute("""
                SELECT DISTINCT alliance_id, name 
                FROM alliance_list 
                WHERE discord_server_id = ?
            """, (guild_id,))
            guild_alliances = self.alliance_cursor.fetchall()

            self.settings_cursor.execute("""
                SELECT alliances_id FROM adminserver WHERE admin = ?
            """, (user_id,))
            special_alliance_ids = [row[0] for row in self.settings_cursor.fetchall()]

            if special_alliance_ids:
                placeholders = ','.join('?' * len(special_alliance_ids))
                # Filter by both alliance_id AND guild_id to prevent cross-guild leaks
                self.alliance_cursor.execute(f"""
                    SELECT alliance_id, name FROM alliance_list 
                    WHERE alliance_id IN ({placeholders})
                    AND discord_server_id = ?
                """, special_alliance_ids + [guild_id])
                special_alliances = self.alliance_cursor.fetchall()
            else:
                special_alliances = []

            all_alliances = list(set(guild_alliances + special_alliances))
            return all_alliances

        return []

    async def setup_gift_channel(self, interaction: discord.Interaction):
        admin_info = await self.get_admin_info(interaction.user.id)
        if not admin_info:
            await interaction.response.send_message(
                "❌ You are not authorized to perform this action.",
                ephemeral=True
            )
            return

        available_alliances = await self.get_available_alliances(interaction)
        if not available_alliances:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title="❌ No Available Alliances",
                    description="You don't have access to any alliances.",
                    color=discord.Color.red()
                ),
                ephemeral=True
            )
            return

        alliances_with_counts = []
        for alliance_id, name in available_alliances:
            with sqlite3.connect('db/users.sqlite') as users_db:
                cursor = users_db.cursor()
                cursor.execute("SELECT COUNT(*) FROM users WHERE alliance = ?", (alliance_id,))
                member_count = cursor.fetchone()[0]
                alliances_with_counts.append((alliance_id, name, member_count))

        self.cursor.execute("SELECT alliance_id, channel_id FROM giftcode_channel")
        current_channels = dict(self.cursor.fetchall())

        alliance_embed = discord.Embed(
            title="📢 Gift Code Channel Setup",
            description=(
                "Please select an alliance to set up gift code channel:\n\n"
                "**Alliance List**\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                "Select an alliance from the list below:\n"
            ),
            color=discord.Color.blue()
        )

        view = AllianceSelectView(alliances_with_counts, self)

        async def alliance_callback(select_interaction: discord.Interaction):
            try:
                alliance_id = int(view.current_select.values[0])
                
                channel_embed = discord.Embed(
                    title="📢 Gift Code Channel Setup",
                    description=(
                        "**Instructions:**\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        "Please select a channel for gift codes\n\n"
                        "**Page:** 1/1\n"
                        f"**Total Channels:** {len(select_interaction.guild.text_channels)}"
                    ),
                    color=discord.Color.blue()
                )

                async def channel_select_callback(channel_interaction: discord.Interaction):
                    try:
                        channel_id = int(channel_interaction.data["values"][0])
                        
                        self.cursor.execute("""
                            INSERT OR REPLACE INTO giftcode_channel (alliance_id, channel_id)
                            VALUES (?, ?)
                        """, (alliance_id, channel_id))
                        self.conn.commit()

                        alliance_name = next((name for aid, name in available_alliances if aid == alliance_id), "Unknown Alliance")

                        success_embed = discord.Embed(
                            title="✅ Gift Code Channel Set",
                            description=(
                                f"Successfully set gift code channel:\n\n"
                                f"🏰 **Alliance:** {alliance_name}\n"
                                f"📝 **Channel:** <#{channel_id}>\n\n"
                                f"✅ Channel has been configured for gift code monitoring.\n"
                                f"Use **Channel History Scan** in Gift Code Settings to scan historical messages on-demand.\n"
                                f"**Tip:** Follow the official WOS #giftcodes channel in your gift code channel to easily find new codes."
                            ),
                            color=discord.Color.green()
                        )

                        await channel_interaction.response.edit_message(
                            embed=success_embed,
                            view=None
                        )

                    except Exception as e:
                        self.logger.exception(f"Error setting gift code channel: {e}")
                        await channel_interaction.response.send_message(
                            "❌ An error occurred while setting the gift code channel.",
                            ephemeral=True
                        )

                channels = select_interaction.guild.text_channels
                channel_view = PaginatedChannelView(channels, channel_select_callback)

                if not select_interaction.response.is_done():
                    await select_interaction.response.edit_message(
                        embed=channel_embed,
                        view=channel_view
                    )
                else:
                    await select_interaction.message.edit(
                        embed=channel_embed,
                        view=channel_view
                    )

            except Exception as e:
                self.logger.exception(f"Error in alliance selection: {e}")
                if not select_interaction.response.is_done():
                    await select_interaction.response.send_message(
                        "❌ An error occurred while processing your selection.",
                        ephemeral=True
                    )
                else:
                    await select_interaction.followup.send(
                        "❌ An error occurred while processing your selection.",
                        ephemeral=True
                    )

        view.callback = alliance_callback

        await interaction.response.send_message(
            embed=alliance_embed,
            view=view,
            ephemeral=True
        )

    async def show_gift_menu(self, interaction: discord.Interaction):
        from .gift_hub import open_gift_hub
        await open_gift_hub(self, interaction)

    @app_commands.command(name="gifts", description="禮品碼管理中心：州別成效、紀錄與重試")
    async def gifts_command(self, interaction: discord.Interaction):
        await self.show_gift_menu(interaction)

    @app_commands.command(name="operations", description="營運首頁：優先核對、成員審核、禮品碼與任務進度")
    async def operations_command(self, interaction: discord.Interaction):
        from .operations_home import open_operations_home
        await open_operations_home(self, interaction)

    @app_commands.command(name="health", description="系統健康中心：州別、近期結果、佇列及頻道診斷")
    async def health_command(self, interaction: discord.Interaction):
        from .health_hub import open_health_hub
        await open_health_hub(self,interaction)

    async def test_gift_code(self, interaction: discord.Interaction):
        """測試禮品碼功能"""
        modal = TestGiftCodeModal()
        await interaction.response.send_modal(modal)


    async def create_gift_code(self, interaction: discord.Interaction):
        # Permission already checked by check_permission in button callback
        modal = CreateGiftCodeModal(self)
        try:
            await interaction.response.send_modal(modal)
        except Exception as e:
            self.logger.exception(f"Error showing modal: {e}")
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    _("unexpected_error", "ERRORS"),
                    ephemeral=True
                )

    async def list_gift_codes(self, interaction: discord.Interaction):
        self.cursor.execute("""
            SELECT 
                gc.giftcode,
                gc.date,
                COUNT(DISTINCT ugc.fid) as used_count
            FROM gift_codes gc
            LEFT JOIN user_giftcodes ugc ON gc.giftcode = ugc.giftcode
            WHERE gc.validation_status = 'validated'
            GROUP BY gc.giftcode
            ORDER BY gc.date DESC
        """)
        
        codes = self.cursor.fetchall()
        
        if not codes:
            await interaction.response.send_message(
                "No active gift codes found in the database.",
                ephemeral=True
            )
            return

        embed = discord.Embed(
            title="🎁 Active Gift Codes",
            description="Currently active and valid gift codes.",
            color=discord.Color.blue()
        )

        for code, date, used_count in codes:
            embed.add_field(
                name=f"Code: {code}",
                value=f"Created: {date}\nUsed by: {used_count} users",
                inline=False
            )

        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def delete_gift_code(self, interaction: discord.Interaction):
        try:
            # Permission already checked by check_permission / decorator
            self.cursor.execute("""
                SELECT 
                    gc.giftcode,
                    gc.date,
                    gc.validation_status,
                    COUNT(DISTINCT ugc.fid) as used_count
                FROM gift_codes gc
                LEFT JOIN user_giftcodes ugc ON gc.giftcode = ugc.giftcode
                GROUP BY gc.giftcode, gc.date, gc.validation_status
                ORDER BY gc.date DESC
            """)
            
            codes = self.cursor.fetchall()
            
            if not codes:
                await interaction.response.send_message(
                    embed=discord.Embed(
                        title="❌ No Gift Codes",
                        description="There are no gift codes in the database to delete.",
                        color=discord.Color.red()
                    ),
                    ephemeral=True
                )
                return

            select_options = []
            for code, date, validation_status, used_count in codes:
                # Format status for display
                if validation_status == 'validated':
                    status_display = "✅ Valid"
                elif validation_status == 'invalid':
                    status_display = "❌ Invalid"
                elif validation_status == 'pending':
                    status_display = "⚠️ Pending"
                else:
                    status_display = "❓ Unknown"
                
                select_options.append(
                    discord.SelectOption(
                        label=f"Code: {code}",
                        description=f"{status_display} | Created: {date} | Used: {used_count}",
                        value=code
                    )
                )
            
            select = discord.ui.Select(
                placeholder="Select a gift code to delete",
                options=select_options
            )

            async def select_callback(select_interaction):
                selected_code = select_interaction.data["values"][0]
                
                confirm = discord.ui.Button(
                    style=discord.ButtonStyle.danger,
                    label="Confirm Delete",
                    custom_id="confirm"
                )
                cancel = discord.ui.Button(
                    style=discord.ButtonStyle.secondary,
                    label="Cancel",
                    custom_id="cancel"
                )

                async def button_callback(button_interaction):
                    try:
                        if button_interaction.data.get('custom_id') == "confirm":
                            try:
                                self.cursor.execute("DELETE FROM gift_codes WHERE giftcode = ?", (selected_code,))
                                self.cursor.execute("DELETE FROM user_giftcodes WHERE giftcode = ? AND status NOT IN ('SUCCESS','RECEIVED','SAME TYPE EXCHANGE')", (selected_code,))
                                self.conn.commit()
                                
                                success_embed = discord.Embed(
                                    title="✅ Gift Code Deleted",
                                    description=(
                                        f"**Deletion Details**\n"
                                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                                        f"🎁 **Gift Code:** `{selected_code}`\n"
                                        f"👤 **Deleted by:** {button_interaction.user.mention}\n"
                                        f"⏰ **Time:** <t:{int(datetime.now().timestamp())}:R>\n"
                                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                                    ),
                                    color=discord.Color.green()
                                )
                                
                                await button_interaction.response.edit_message(
                                    embed=success_embed,
                                    view=None
                                )
                                
                            except Exception as e:
                                await button_interaction.response.send_message(
                                    "❌ An error occurred while deleting the gift code.",
                                    ephemeral=True
                                )

                        else:
                            cancel_embed = discord.Embed(
                                title="❌ Deletion Cancelled",
                                description="The gift code deletion was cancelled.",
                                color=discord.Color.red()
                            )
                            await button_interaction.response.edit_message(
                                embed=cancel_embed,
                                view=None
                            )

                    except Exception as e:
                        self.logger.exception(f"Button callback error: {str(e)}")
                        try:
                            await button_interaction.response.send_message(
                                "❌ An error occurred while processing the request.",
                                ephemeral=True
                            )
                        except:
                            await button_interaction.followup.send(
                                "❌ An error occurred while processing the request.",
                                ephemeral=True
                            )

                confirm.callback = button_callback
                cancel.callback = button_callback

                confirm_view = discord.ui.View()
                confirm_view.add_item(confirm)
                confirm_view.add_item(cancel)

                confirmation_embed = discord.Embed(
                    title="⚠️ Confirm Deletion",
                    description=(
                        f"**Gift Code Details**\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"🎁 **Selected Code:** `{selected_code}`\n"
                        f"⚠️ **Warning:** This action cannot be undone!\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    ),
                    color=discord.Color.yellow()
                )

                await select_interaction.response.edit_message(
                    embed=confirmation_embed,
                    view=confirm_view
                )

            select.callback = select_callback
            view = discord.ui.View()
            view.add_item(select)

            initial_embed = discord.Embed(
                title="🗑️ Delete Gift Code",
                description=(
                    f"**Instructions**\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"1️⃣ Select a gift code from the menu below\n"
                    f"2️⃣ Confirm your selection\n"
                    f"3️⃣ The code will be permanently deleted\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                ),
                color=discord.Color.blue()
            )

            await interaction.response.send_message(
                embed=initial_embed,
                view=view,
                ephemeral=True
            )

        except Exception as e:
            self.logger.exception(f"Delete gift code error: {str(e)}")
            await interaction.response.send_message(
                "❌ An error occurred while processing the request.",
                ephemeral=True
            )

    async def delete_gift_channel(self, interaction: discord.Interaction):
        admin_info = await self.get_admin_info(interaction.user.id)
        if not admin_info:
            await interaction.response.send_message(
                "❌ You are not authorized to perform this action.",
                ephemeral=True
            )
            return

        available_alliances = await self.get_available_alliances(interaction)
        if not available_alliances:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title="❌ No Available Alliances",
                    description="You don't have access to any alliances.",
                    color=discord.Color.red()
                ),
                ephemeral=True
            )
            return

        self.cursor.execute("SELECT alliance_id, channel_id FROM giftcode_channel")
        current_channels = dict(self.cursor.fetchall())

        alliances_with_counts = []
        for alliance_id, name in available_alliances:
            if alliance_id in current_channels:
                with sqlite3.connect('db/users.sqlite') as users_db:
                    cursor = users_db.cursor()
                    cursor.execute("SELECT COUNT(*) FROM users WHERE alliance = ?", (alliance_id,))
                    member_count = cursor.fetchone()[0]
                    alliances_with_counts.append((alliance_id, name, member_count))

        if not alliances_with_counts:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title="❌ No Channels Set",
                    description="There are no gift code channels set for your alliances.",
                    color=discord.Color.red()
                ),
                ephemeral=True
            )
            return

        remove_embed = discord.Embed(
            title="🗑️ Remove Gift Code Channel",
            description=(
                "Select an alliance to remove its gift code channel:\n\n"
                "**Current Log Channels**\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                "Select an alliance from the list below:\n"
            ),
            color=discord.Color.red()
        )

        view = AllianceSelectView(alliances_with_counts, self)

        async def alliance_callback(select_interaction: discord.Interaction):
            try:
                alliance_id = int(view.current_select.values[0])
                
                self.cursor.execute("SELECT channel_id FROM giftcode_channel WHERE alliance_id = ?", (alliance_id,))
                channel_id = self.cursor.fetchone()[0]
                
                alliance_name = next((name for aid, name in available_alliances if aid == alliance_id), "Unknown Alliance")
                
                confirm_embed = discord.Embed(
                    title="⚠️ Confirm Removal",
                    description=(
                        f"Are you sure you want to remove the gift code channel for:\n\n"
                        f"🏰 **Alliance:** {alliance_name}\n"
                        f"📝 **Channel:** <#{channel_id}>\n\n"
                        "This action cannot be undone!"
                    ),
                    color=discord.Color.yellow()
                )

                confirm_view = discord.ui.View()
                
                async def confirm_callback(button_interaction: discord.Interaction):
                    try:
                        self.cursor.execute("DELETE FROM giftcode_channel WHERE alliance_id = ?", (alliance_id,))
                        self.conn.commit()

                        success_embed = discord.Embed(
                            title="✅ Gift Code Channel Removed",
                            description=(
                                f"Successfully removed gift code channel for:\n\n"
                                f"🏰 **Alliance:** {alliance_name}\n"
                                f"📝 **Channel:** <#{channel_id}>"
                            ),
                            color=discord.Color.green()
                        )

                        await button_interaction.response.edit_message(
                            embed=success_embed,
                            view=None
                        )

                    except Exception as e:
                        self.logger.exception(f"Error removing gift code channel: {e}")
                        await button_interaction.response.send_message(
                            "❌ An error occurred while removing the gift code channel.",
                            ephemeral=True
                        )

                async def cancel_callback(button_interaction: discord.Interaction):
                    cancel_embed = discord.Embed(
                        title="❌ Removal Cancelled",
                        description="The gift code channel removal has been cancelled.",
                        color=discord.Color.red()
                    )
                    await button_interaction.response.edit_message(
                        embed=cancel_embed,
                        view=None
                    )

                confirm_button = discord.ui.Button(
                    label="Confirm",
                    emoji="✅",
                    style=discord.ButtonStyle.danger,
                    custom_id="confirm_remove"
                )
                confirm_button.callback = confirm_callback

                cancel_button = discord.ui.Button(
                    label="Cancel",
                    emoji="❌",
                    style=discord.ButtonStyle.secondary,
                    custom_id="cancel_remove"
                )
                cancel_button.callback = cancel_callback

                confirm_view.add_item(confirm_button)
                confirm_view.add_item(cancel_button)

                if not select_interaction.response.is_done():
                    await select_interaction.response.edit_message(
                        embed=confirm_embed,
                        view=confirm_view
                    )
                else:
                    await select_interaction.message.edit(
                        embed=confirm_embed,
                        view=confirm_view
                    )

            except Exception as e:
                self.logger.exception(f"Error in alliance selection: {e}")
                if not select_interaction.response.is_done():
                    await select_interaction.response.send_message(
                        "❌ An error occurred while processing your selection.",
                        ephemeral=True
                    )
                else:
                    await select_interaction.followup.send(
                        "❌ An error occurred while processing your selection.",
                        ephemeral=True
                    )

        view.callback = alliance_callback

        await interaction.response.send_message(
            embed=remove_embed,
            view=view,
            ephemeral=True
        )
    
    async def delete_gift_channel_for_alliance(self, interaction: discord.Interaction, alliance_id: int):
        """Remove gift code channel setting for a specific alliance"""
        try:
            # Check if channel exists for this alliance
            self.cursor.execute("SELECT channel_id FROM giftcode_channel WHERE alliance_id = ?", (alliance_id,))
            result = self.cursor.fetchone()
            
            if not result:
                await interaction.response.send_message(
                    "❌ No gift code channel is set for this alliance.",
                    ephemeral=True
                )
                return
            
            channel_id = result[0]
            
            # Get alliance name
            available_alliances = await self.get_available_alliances(interaction)
            alliance_name = next((name for aid, name in available_alliances if aid == alliance_id), "Unknown Alliance")
            
            # Create confirmation embed
            confirm_embed = discord.Embed(
                title="⚠️ Confirm Channel Removal",
                description=(
                    f"Are you sure you want to remove the gift code channel setting?\n\n"
                    f"🏰 **Alliance:** {alliance_name}\n"
                    f"📝 **Current Channel:** <#{channel_id}>\n\n"
                    "This action cannot be undone!"
                ),
                color=discord.Color.yellow()
            )
            
            # Create confirmation buttons
            confirm_view = discord.ui.View()
            
            async def confirm_removal(button_interaction: discord.Interaction):
                try:
                    self.cursor.execute("DELETE FROM giftcode_channel WHERE alliance_id = ?", (alliance_id,))
                    self.conn.commit()
                    
                    success_embed = discord.Embed(
                        title="✅ Channel Setting Removed",
                        description=(
                            f"Successfully removed gift code channel setting:\n\n"
                            f"🏰 **Alliance:** {alliance_name}\n"
                            f"📝 **Channel:** <#{channel_id}>\n\n"
                            "You can set a new channel anytime by selecting a channel from the list above."
                        ),
                        color=discord.Color.green()
                    )
                    
                    await button_interaction.response.edit_message(
                        embed=success_embed,
                        view=None
                    )
                    
                except Exception as e:
                    self.logger.exception(f"Error removing gift code channel for alliance {alliance_id}: {e}")
                    await button_interaction.response.send_message(
                        "❌ An error occurred while removing the channel setting.",
                        ephemeral=True
                    )
            
            async def cancel_removal(button_interaction: discord.Interaction):
                cancel_embed = discord.Embed(
                    title="❌ Removal Cancelled",
                    description="The channel setting removal has been cancelled.",
                    color=discord.Color.red()
                )
                await button_interaction.response.edit_message(
                    embed=cancel_embed,
                    view=None
                )
            
            confirm_button = discord.ui.Button(
                label="Remove Setting",
                emoji="🗑️",
                style=discord.ButtonStyle.danger
            )
            confirm_button.callback = confirm_removal
            
            cancel_button = discord.ui.Button(
                label="Cancel",
                emoji="❌",
                style=discord.ButtonStyle.secondary
            )
            cancel_button.callback = cancel_removal
            
            confirm_view.add_item(confirm_button)
            confirm_view.add_item(cancel_button)
            
            await interaction.response.send_message(
                embed=confirm_embed,
                view=confirm_view,
                ephemeral=True
            )
            
        except Exception as e:
            self.logger.exception(f"Error in delete_gift_channel_for_alliance: {e}")
            await interaction.response.send_message(
                "❌ An error occurred while processing the removal request.",
                ephemeral=True
            )

    
    async def show_settings_menu(self, interaction: discord.Interaction):
        """Show unified settings menu with all configuration options."""
        admin_info = await self.get_admin_info(interaction.user.id)
        if not admin_info:
            await interaction.response.send_message(
                "❌ You are not authorized to perform this action.",
                ephemeral=True
            )
            return
        
        settings_embed = discord.Embed(
            title="⚙️ Gift Code Settings",
            description=(
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                "📢 **Channel Management**\n"
                "└ Set up and manage the channel(s) where the bot scans for new codes\n\n"
                "🎁 **Automatic Redemption**\n"
                "└ Enable/disable auto-redemption of new valid gift codes\n\n"
                "🔍 **Channel History Scan**\n"
                "└ Trigger an on-demand scan of existing messages in a gift channel\n\n"
                "🎁 **兌換診斷**\n"
                "└ 檢查各聯盟的自動兌換及玩家州別完整度\n"
                "━━━━━━━━━━━━━━━━━━━━━━"
            ),
            color=discord.Color.blue()
        )
        
        settings_view = SettingsMenuView(self)
        
        await interaction.response.edit_message(
            embed=settings_embed,
            view=settings_view
        )
    
    async def manage_channel_settings(self, interaction: discord.Interaction):
        """Manage gift code channel settings including channel configuration and historical scanning."""
        admin_info = await self.get_admin_info(interaction.user.id)
        if not admin_info:
            await interaction.response.send_message(
                "❌ You are not authorized to perform this action.",
                ephemeral=True
            )
            return
        
        available_alliances = await self.get_available_alliances(interaction)
        if not available_alliances:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title="❌ No Available Alliances",
                    description="You don't have access to any alliances.",
                    color=discord.Color.red()
                ),
                ephemeral=True
            )
            return
        
        # Get alliances with configured channels
        self.cursor.execute("""
            SELECT alliance_id, channel_id 
            FROM giftcode_channel
            ORDER BY alliance_id
        """)
        channel_configs = self.cursor.fetchall()
        
        alliance_names = {aid: name for aid, name in available_alliances}
        main_embed = discord.Embed(
            title="⚙️ Channel Management",
            description="Manage gift code channels for your alliances.",
            color=discord.Color.blue()
        )
        
        # Show configured channels
        if channel_configs:
            configured_text = ""
            for alliance_id, channel_id in channel_configs:
                if alliance_id in alliance_names:
                    alliance_name = alliance_names[alliance_id]
                    channel = self.bot.get_channel(channel_id)
                    channel_name = f"<#{channel_id}>" if channel else f"Unknown Channel ({channel_id})"
                    configured_text += f"🏰 **{alliance_name}**\n📢 Channel: {channel_name}\n\n"
            
            if configured_text:
                main_embed.add_field(
                    name="📋 Current Configurations",
                    value=configured_text,
                    inline=False
                )
        else:
            main_embed.add_field(
                name="📋 Current Configurations",
                value="No gift code channels configured yet.",
                inline=False
            )
        
        main_view = discord.ui.View(timeout=300)
        
        # Configure/Change Channel button
        config_button = discord.ui.Button(
            label="Configure Channel",
            style=discord.ButtonStyle.primary,
            emoji="📢"
        )
        
        async def config_callback(config_interaction: discord.Interaction):
            # Show alliance selection for configuration
            alliance_embed = discord.Embed(
                title="📢 Select Alliance to Configure",
                description="Choose an alliance to set up or change its gift code channel:",
                color=discord.Color.blue()
            )
            
            alliance_options = []
            for alliance_id, name in available_alliances:
                # Check if already configured
                current_channel_id = None
                for aid, cid in channel_configs:
                    if aid == alliance_id:
                        current_channel_id = cid
                        break
                
                if current_channel_id:
                    # Get the actual channel object to display the name
                    channel = self.bot.get_channel(current_channel_id)
                    if channel:
                        description = f"Currently: #{channel.name}"
                    else:
                        description = f"Currently: Unknown Channel ({current_channel_id})"
                else:
                    description = "Not configured"
                
                alliance_options.append(discord.SelectOption(
                    label=name,
                    value=str(alliance_id),
                    description=description,
                    emoji="🏰"
                ))
            
            alliance_select = discord.ui.Select(
                placeholder="Select alliance to configure...",
                options=alliance_options,
                min_values=1,
                max_values=1
            )
            
            async def alliance_select_callback(alliance_interaction: discord.Interaction):
                alliance_id = int(alliance_select.values[0])
                alliance_name = alliance_names[alliance_id]
                
                channel_embed = discord.Embed(
                    title=f"📢 Configure Channel for {alliance_name}",
                    description="Select a channel for gift codes:",
                    color=discord.Color.blue()
                )
                
                # Using PaginatedChannelView from alliance.py for channel selection
                from .alliance import PaginatedChannelView
                
                async def channel_callback(channel_interaction: discord.Interaction):
                    try:
                        channel_id = int(channel_interaction.data["values"][0])
                        
                        self.cursor.execute("""
                            INSERT OR REPLACE INTO giftcode_channel (alliance_id, channel_id)
                            VALUES (?, ?)
                        """, (alliance_id, channel_id))
                        self.conn.commit()
                        
                        success_embed = discord.Embed(
                            title="✅ Channel Configured",
                            description=(
                                f"🏰 **Alliance:** {alliance_name}\n"
                                f"📢 **Channel:** <#{channel_id}>\n\n"
                                f"✅ Channel has been successfully configured for gift code monitoring."
                            ),
                            color=discord.Color.green()
                        )
                        
                        await channel_interaction.response.edit_message(
                            embed=success_embed,
                            view=None
                        )
                        
                    except Exception as e:
                        self.logger.exception(f"Error configuring channel: {e}")
                        await channel_interaction.response.send_message(
                            "❌ An error occurred while configuring the channel.",
                            ephemeral=True
                        )
                
                channel_view = PaginatedChannelView(
                    alliance_interaction.guild.text_channels,
                    channel_callback
                )
                
                await alliance_interaction.response.edit_message(
                    embed=channel_embed,
                    view=channel_view
                )
            
            alliance_select.callback = alliance_select_callback
            alliance_view = discord.ui.View(timeout=300)
            alliance_view.add_item(alliance_select)
            
            await config_interaction.response.edit_message(
                embed=alliance_embed,
                view=alliance_view
            )
        
        config_button.callback = config_callback
        main_view.add_item(config_button)
        
        
        # Remove Channel button (only show if there are configured channels)
        if channel_configs:
            remove_button = discord.ui.Button(
                label="Remove Channel",
                style=discord.ButtonStyle.danger,
                emoji="🗑️"
            )
            
            async def remove_callback(remove_interaction: discord.Interaction):
                # Show alliance selection for removal
                remove_embed = discord.Embed(
                    title="🗑️ Select Alliance to Remove",
                    description="Choose an alliance to remove its gift code channel configuration:",
                    color=discord.Color.red()
                )
                
                remove_options = []
                for alliance_id, channel_id in channel_configs:
                    if alliance_id in alliance_names:
                        name = alliance_names[alliance_id]
                        remove_options.append(discord.SelectOption(
                            label=name,
                            value=str(alliance_id),
                            description=f"Remove channel <#{channel_id}>",
                            emoji="🗑️"
                        ))
                
                remove_select = discord.ui.Select(
                    placeholder="Select alliance to remove channel...",
                    options=remove_options,
                    min_values=1,
                    max_values=1
                )
                
                async def remove_select_callback(remove_select_interaction: discord.Interaction):
                    alliance_id = int(remove_select.values[0])
                    alliance_name = alliance_names[alliance_id]
                    
                    # Get channel info for confirmation
                    self.cursor.execute("SELECT channel_id FROM giftcode_channel WHERE alliance_id = ?", (alliance_id,))
                    result = self.cursor.fetchone()
                    if not result:
                        await remove_select_interaction.response.send_message(
                            "❌ Configuration not found.",
                            ephemeral=True
                        )
                        return
                    
                    channel_id = result[0]
                    
                    # Confirmation embed
                    confirm_embed = discord.Embed(
                        title="⚠️ Confirm Removal",
                        description=(
                            f"Are you sure you want to remove the gift code channel configuration?\n\n"
                            f"🏰 **Alliance:** {alliance_name}\n"
                            f"📢 **Channel:** <#{channel_id}>\n\n"
                            f"⚠️ **Warning:** This will stop the bot from monitoring this channel for gift codes."
                        ),
                        color=discord.Color.red()
                    )
                    
                    confirm_view = discord.ui.View(timeout=60)
                    
                    confirm_button = discord.ui.Button(
                        label="Yes, Remove",
                        style=discord.ButtonStyle.danger,
                        emoji="✅"
                    )
                    
                    cancel_button = discord.ui.Button(
                        label="Cancel",
                        style=discord.ButtonStyle.secondary,
                        emoji="❌"
                    )
                    
                    async def confirm_remove_callback(confirm_interaction: discord.Interaction):
                        try:
                            self.cursor.execute("DELETE FROM giftcode_channel WHERE alliance_id = ?", (alliance_id,))
                            self.conn.commit()
                            
                            success_embed = discord.Embed(
                                title="✅ Channel Configuration Removed",
                                description=(
                                    f"Successfully removed gift code channel configuration:\n\n"
                                    f"🏰 **Alliance:** {alliance_name}\n"
                                    f"📢 **Channel:** <#{channel_id}>"
                                ),
                                color=discord.Color.green()
                            )
                            
                            await confirm_interaction.response.edit_message(
                                embed=success_embed,
                                view=None
                            )
                            
                        except Exception as e:
                            self.logger.exception(f"Error removing channel configuration: {e}")
                            await confirm_interaction.response.send_message(
                                f"❌ Error removing configuration: {str(e)}",
                                ephemeral=True
                            )
                    
                    async def cancel_remove_callback(cancel_interaction: discord.Interaction):
                        await self.manage_channel_settings(cancel_interaction)
                    
                    confirm_button.callback = confirm_remove_callback
                    cancel_button.callback = cancel_remove_callback
                    confirm_view.add_item(confirm_button)
                    confirm_view.add_item(cancel_button)
                    
                    await remove_select_interaction.response.edit_message(
                        embed=confirm_embed,
                        view=confirm_view
                    )
                
                remove_select.callback = remove_select_callback
                remove_view = discord.ui.View(timeout=300)
                remove_view.add_item(remove_select)
                
                await remove_interaction.response.edit_message(
                    embed=remove_embed,
                    view=remove_view
                )
            
            remove_button.callback = remove_callback
            main_view.add_item(remove_button)
        
        await interaction.response.send_message(
            embed=main_embed,
            view=main_view,
            ephemeral=True
        )

    async def channel_history_scan(self, interaction: discord.Interaction):
        """Perform on-demand historical scan of gift code channels."""
        admin_info = await self.get_admin_info(interaction.user.id)
        if not admin_info:
            await interaction.response.send_message(
                "❌ You are not authorized to perform this action.",
                ephemeral=True
            )
            return
        
        available_alliances = await self.get_available_alliances(interaction)
        if not available_alliances:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title="❌ No Available Alliances",
                    description="You don't have access to any alliances.",
                    color=discord.Color.red()
                ),
                ephemeral=True
            )
            return
        
        # Get alliances with configured channels
        self.cursor.execute("""
            SELECT alliance_id, channel_id 
            FROM giftcode_channel
            ORDER BY alliance_id
        """)
        channel_configs = self.cursor.fetchall()
        
        if not channel_configs:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title="❌ No Configured Channels",
                    description="No gift code channels have been configured yet.\nUse **Channel Management** to set up channels first.",
                    color=discord.Color.red()
                ),
                ephemeral=True
            )
            return
        
        alliance_names = {aid: name for aid, name in available_alliances}
        
        # Filter to only show alliances the user has access to
        available_alliance_ids = [aid for aid, _ in available_alliances]
        accessible_configs = []
        for alliance_id, channel_id in channel_configs:
            if alliance_id in available_alliance_ids:
                accessible_configs.append((alliance_id, channel_id))
        
        if not accessible_configs:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title="❌ No Accessible Channels",
                    description="You don't have access to any configured gift code channels.",
                    color=discord.Color.red()
                ),
                ephemeral=True
            )
            return
        
        # Create alliance selection menu
        scan_embed = discord.Embed(
            title="🔍 Channel History Scan",
            description="Select an alliance to scan its message history for potential gift codes:",
            color=discord.Color.blue()
        )
        
        alliance_options = []
        for alliance_id, channel_id in accessible_configs:
            alliance_name = alliance_names[alliance_id]
            channel = self.bot.get_channel(channel_id)
            channel_display = f"#{channel.name}" if channel else f"Unknown Channel ({channel_id})"
            
            alliance_options.append(discord.SelectOption(
                label=alliance_name,
                value=str(alliance_id),
                description=f"Scan {channel_display}",
                emoji="🔍"
            ))
        
        alliance_select = discord.ui.Select(
            placeholder="Select alliance to scan...",
            options=alliance_options,
            min_values=1,
            max_values=1
        )
        
        async def alliance_select_callback(select_interaction: discord.Interaction):
            alliance_id = int(alliance_select.values[0])
            alliance_name = alliance_names[alliance_id]
            
            # Get fresh channel info from database (in case it was recently changed)
            self.cursor.execute("""
                SELECT channel_id FROM giftcode_channel 
                WHERE alliance_id = ?
            """, (alliance_id,))
            result = self.cursor.fetchone()
            
            if not result:
                await select_interaction.response.send_message(
                    embed=discord.Embed(
                        title="❌ No Channel Configured",
                        description=f"No gift code channel is configured for {alliance_name}.",
                        color=discord.Color.red()
                    ),
                    ephemeral=True
                )
                return
            
            channel_id = result[0]
            channel = self.bot.get_channel(channel_id)
            if not channel:
                await select_interaction.response.send_message(
                    embed=discord.Embed(
                        title="❌ Channel Not Found",
                        description="The configured channel could not be found.",
                        color=discord.Color.red()
                    ),
                    ephemeral=True
                )
                return
            
            # Create confirmation dialog
            confirm_embed = discord.Embed(
                title="🔍 Confirm Historical Scan",
                description=(
                    f"**Scan Details**\n"
                    f"──────────────────────\n"
                    f"🏰 **Alliance:** {alliance_name}\n"
                    f"📢 **Channel:** #{channel.name}\n"
                    f"📊 **Scan Limit:** Up to 75 historical messages\n\n"
                    f"⚠️ **Note:** This will scan historical messages in the channel to find "
                    f"potential gift codes. Use this carefully in channels with lots of non-gift-code messages.\n\n"
                    f"Do you want to proceed with the historical scan?"
                ),
                color=discord.Color.yellow()
            )
            
            confirm_view = discord.ui.View(timeout=60)
            
            confirm_button = discord.ui.Button(
                label="Start Scan",
                style=discord.ButtonStyle.success,
                emoji="✅"
            )
            
            cancel_button = discord.ui.Button(
                label="Cancel",
                style=discord.ButtonStyle.secondary,
                emoji="❌"
            )
            
            async def confirm_scan_callback(confirm_interaction: discord.Interaction):
                await confirm_interaction.response.defer()
                
                # Perform the historical scan
                scan_results = await self.scan_historical_messages(channel, alliance_id)
                
                # Build detailed results summary
                total_found = scan_results.get('total_codes_found', 0)
                messages_scanned = scan_results.get('messages_scanned', 0)
                
                # Count validation results
                new_valid = len([code for code, is_valid in scan_results.get('validation_results', {}).items() if is_valid])
                new_invalid = len([code for code, is_valid in scan_results.get('validation_results', {}).items() if not is_valid])
                existing_valid = len(scan_results.get('existing_valid', []))
                existing_invalid = len(scan_results.get('existing_invalid', []))
                existing_pending = len(scan_results.get('existing_pending', []))
                
                results_text = f"**Scan Complete**\n"
                results_text += f"──────────────────────\n"
                results_text += f"🏰 **Alliance:** {alliance_name}\n"
                results_text += f"📢 **Channel:** #{channel.name}\n"
                results_text += f"📊 **Messages Scanned:** {messages_scanned}\n"
                results_text += f"🎁 **Total Codes Found:** {total_found}\n\n"
                
                if total_found > 0:
                    results_text += f"**Validation Results:**\n"
                    if new_valid > 0:
                        results_text += f"✅ New Valid Codes: {new_valid}\n"
                    if new_invalid > 0:
                        results_text += f"❌ New Invalid Codes: {new_invalid}\n"
                    if existing_valid > 0:
                        results_text += f"✅ Previously Valid: {existing_valid}\n"
                    if existing_invalid > 0:
                        results_text += f"❌ Previously Invalid: {existing_invalid}\n"
                    if existing_pending > 0:
                        results_text += f"⚠️ Pending Validation: {existing_pending}\n"
                    
                    results_text += f"\n📝 **Note:** A detailed summary has been posted in #{channel.name}"
                else:
                    results_text += f"No gift codes found in the scanned messages."
                
                await confirm_interaction.edit_original_response(
                    embed=discord.Embed(
                        title="🔍 History Scan Complete",
                        description=results_text,
                        color=discord.Color.green()
                    ),
                    view=None
                )
            
            async def cancel_scan_callback(cancel_interaction: discord.Interaction):
                await cancel_interaction.response.edit_message(
                    embed=discord.Embed(
                        title="❌ Scan Cancelled",
                        description="History scan has been cancelled.",
                        color=discord.Color.red()
                    ),
                    view=None
                )
            
            confirm_button.callback = confirm_scan_callback
            cancel_button.callback = cancel_scan_callback
            confirm_view.add_item(confirm_button)
            confirm_view.add_item(cancel_button)
            
            await select_interaction.response.edit_message(
                embed=confirm_embed,
                view=confirm_view
            )
        
        alliance_select.callback = alliance_select_callback
        alliance_view = discord.ui.View(timeout=300)
        alliance_view.add_item(alliance_select)
        
        await interaction.response.send_message(
            embed=scan_embed,
            view=alliance_view,
            ephemeral=True
        )

    async def setup_giftcode_auto(self, interaction: discord.Interaction):
        admin_info = await self.get_admin_info(interaction.user.id)
        if not admin_info:
            await interaction.response.send_message(
                "❌ You are not authorized to perform this action.",
                ephemeral=True
            )
            return

        available_alliances = await self.get_available_alliances(interaction)
        if not available_alliances:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title="❌ No Available Alliances",
                    description="You don't have access to any alliances.",
                    color=discord.Color.red()
                ),
                ephemeral=True
            )
            return

        self.cursor.execute("SELECT alliance_id, status FROM giftcodecontrol")
        current_status = dict(self.cursor.fetchall())

        alliances_with_counts = []
        for alliance_id, name in available_alliances:
            with sqlite3.connect('db/users.sqlite') as users_db:
                cursor = users_db.cursor()
                cursor.execute("SELECT COUNT(*) FROM users WHERE alliance = ?", (alliance_id,))
                member_count = cursor.fetchone()[0]
                alliances_with_counts.append((alliance_id, name, member_count))

        auto_gift_embed = discord.Embed(
            title="⚙️ Gift Code Settings",
            description=(
                "Select an alliance to configure automatic redemption:\n\n"
                "**Alliance List**\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                "Select an alliance from the list below:\n"
            ),
            color=discord.Color.blue()
        )

        view = AllianceSelectView(alliances_with_counts, self)
        
        view.current_select.options.insert(0, discord.SelectOption(
            label="ENABLE ALL ALLIANCES",
            value="enable_all",
            description="Enable automatic redemption for all alliances",
            emoji="✅"
        ))
        
        view.current_select.options.insert(1, discord.SelectOption(
            label="DISABLE ALL ALLIANCES",
            value="disable_all",
            description="Disable automatic redemption for all alliances",
            emoji="❌"
        ))

        async def alliance_callback(select_interaction: discord.Interaction):
            try:
                selected_value = view.current_select.values[0]
                
                if selected_value in ["enable_all", "disable_all"]:
                    status = 1 if selected_value == "enable_all" else 0
                    
                    for alliance_id, _, _ in alliances_with_counts:
                        self.cursor.execute(
                            """
                            INSERT INTO giftcodecontrol (alliance_id, status) 
                            VALUES (?, ?) 
                            ON CONFLICT(alliance_id) 
                            DO UPDATE SET status = excluded.status
                            """,
                            (alliance_id, status)
                        )
                    self.conn.commit()

                    status_text = "enabled" if status == 1 else "disabled"
                    success_embed = discord.Embed(
                        title="✅ Automatic Redemption Updated",
                        description=(
                            f"**Configuration Details**\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"🌐 **Scope:** All Alliances\n"
                            f"📊 **Status:** Automatic redemption {status_text}\n"
                            f"👤 **Updated by:** {select_interaction.user.mention}\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        ),
                        color=discord.Color.green()
                    )
                    
                    await select_interaction.response.edit_message(
                        embed=success_embed,
                        view=None
                    )
                    return

                alliance_id = int(selected_value)
                alliance_name = next((name for aid, name in available_alliances if aid == alliance_id), "Unknown")

                current_setting = "enabled" if current_status.get(alliance_id, 0) == 1 else "disabled"
                
                confirm_embed = discord.Embed(
                    title="⚙️ Automatic Redemption Configuration",
                    description=(
                        f"**Alliance Details**\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"🏰 **Alliance:** {alliance_name}\n"
                        f"📊 **Current Status:** Automatic redemption is {current_setting}\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n\n"
                        f"Do you want to enable or disable automatic redemption for this alliance?"
                    ),
                    color=discord.Color.yellow()
                )

                confirm_view = discord.ui.View()
                
                async def button_callback(button_interaction: discord.Interaction):
                    try:
                        status = 1 if button_interaction.data['custom_id'] == "confirm" else 0
                        
                        self.cursor.execute(
                            """
                            INSERT INTO giftcodecontrol (alliance_id, status) 
                            VALUES (?, ?) 
                            ON CONFLICT(alliance_id) 
                            DO UPDATE SET status = excluded.status
                            """,
                            (alliance_id, status)
                        )
                        self.conn.commit()

                        status_text = "enabled" if status == 1 else "disabled"
                        success_embed = discord.Embed(
                            title="✅ Automatic Redemption Updated",
                            description=(
                                f"**Configuration Details**\n"
                                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                                f"🏰 **Alliance:** {alliance_name}\n"
                                f"📊 **Status:** Automatic redemption {status_text}\n"
                                f"👤 **Updated by:** {button_interaction.user.mention}\n"
                                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                            ),
                            color=discord.Color.green()
                        )
                        
                        await button_interaction.response.edit_message(
                            embed=success_embed,
                            view=None
                        )

                    except Exception as e:
                        self.logger.exception(f"Button callback error: {str(e)}")
                        if not button_interaction.response.is_done():
                            await button_interaction.response.send_message(
                                "❌ An error occurred while updating the settings.",
                                ephemeral=True
                            )
                        else:
                            await button_interaction.followup.send(
                                "❌ An error occurred while updating the settings.",
                                ephemeral=True
                            )

                confirm_button = discord.ui.Button(
                    label="Enable",
                    emoji="✅",
                    style=discord.ButtonStyle.success,
                    custom_id="confirm"
                )
                confirm_button.callback = button_callback

                deny_button = discord.ui.Button(
                    label="Disable",
                    emoji="❌",
                    style=discord.ButtonStyle.danger,
                    custom_id="deny"
                )
                deny_button.callback = button_callback

                confirm_view.add_item(confirm_button)
                confirm_view.add_item(deny_button)

                if not select_interaction.response.is_done():
                    await select_interaction.response.edit_message(
                        embed=confirm_embed,
                        view=confirm_view
                    )
                else:
                    await select_interaction.message.edit(
                        embed=confirm_embed,
                        view=confirm_view
                    )

            except Exception as e:
                self.logger.exception(f"Error in alliance selection: {e}")
                if not select_interaction.response.is_done():
                    await select_interaction.response.send_message(
                        "❌ An error occurred while processing your selection.",
                        ephemeral=True
                    )
                else:
                    await select_interaction.followup.send(
                        "❌ An error occurred while processing your selection.",
                        ephemeral=True
                    )

        view.callback = alliance_callback

        await interaction.response.send_message(
            embed=auto_gift_embed,
            view=view,
            ephemeral=True
        )

    async def use_giftcode_for_alliance(self, alliance_id, giftcode, *, target_mode=None, target_fids=None, expected_guild=None, quiet_progress=False):
        """Redeem a bound alliance even without a usable progress channel."""
        channel = None
        status_message = None
        async def publish(embed):
            nonlocal status_message
            if channel is None:
                return
            if getattr(self,"progress_reporter",None) is not None:
                from .progress_reporter import publish_progress
                await publish_progress(self,guild_id,alliance_id,giftcode)
                return
            try:
                if status_message is None:
                    status_message = await channel.send(embed=embed)
                else:
                    await status_message.edit(embed=embed)
            except Exception as exc:
                self.logger.warning("GiftOps: progress post failed; redemption continues: %s", type(exc).__name__)
        try:
            row = self.alliance_cursor.execute(
                "SELECT name, discord_server_id FROM alliance_list WHERE alliance_id = ?", (alliance_id,)
            ).fetchone()
            if not row or not row[1] or int(row[1]) <= 0 or not self.bot.get_guild(int(row[1])):
                self.logger.error("GiftOps: alliance %s has no valid current guild; redemption refused", alliance_id)
                return False
            alliance_name, guild_id = row[0], int(row[1])
            if expected_guild is not None and guild_id != expected_guild:
                return False
            # Channel availability must never control reward eligibility. Strictly
            # validate ownership of every possible progress channel before posting.
            from utils.health_monitor import resolve_progress_channel
            global_id=None
            try:
                with closing(sqlite3.connect("file:db/settings.sqlite?mode=ro", uri=True)) as settings:
                    r=settings.execute("SELECT global_gift_code_channel FROM botsettings WHERE id=1").fetchone()
                    global_id=r[0] if r else None
            except sqlite3.Error:
                self.logger.warning("GiftOps: global progress-channel setting unavailable")
            r=self.alliance_cursor.execute("SELECT channel_id FROM alliancesettings WHERE alliance_id=?",(alliance_id,)).fetchone()
            channel=resolve_progress_channel(self.bot,guild_id,r[0] if r else None,global_id)
            if not channel:
                self.logger.warning("GiftOps: alliance %s has no reachable same-guild progress channel; continuing", alliance_id)
            code_row = self.cursor.execute("SELECT validation_status FROM gift_codes WHERE giftcode = ?", (giftcode,)).fetchone()
            if code_row and code_row[0] == "invalid":
                self.logger.warning("GiftOps: stored invalid code %s; administrator revalidation required", giftcode)
                return False
            with closing(sqlite3.connect("file:db/users.sqlite?mode=ro", uri=True, timeout=10)) as db:
                members = db.execute("SELECT fid, nickname FROM users WHERE alliance = ? ORDER BY fid", (str(alliance_id),)).fetchall()
            if target_mode is not None:
                from utils.gift_dashboard import GiftDashboardStore
                eligible = set(GiftDashboardStore().eligible(guild_id,alliance_id,giftcode,target_mode))
                members = [m for m in members if m[0] in eligible and m[0] in set(target_fids or ())]
            if not members:
                self.logger.warning("GiftOps: no members in alliance %s", alliance_id)
                return False
            total = len(members)
            success = already = failed = processed = 0
            failures = {}
            stop_reason = None
            def summary(final=False):
                title = "🎁 禮品碼兌換中"
                if final:
                    title = "✅ 禮品碼兌換完成" if processed == total and failed == 0 else "⚠️ 禮品碼兌換未完全成功"
                desc = (f"聯盟：{alliance_name}\n禮品碼：`{giftcode}`\n"
                        f"處理進度：{processed}/{total}\n成功：{success}｜已兌換：{already}｜失敗：{failed}")
                if failures:
                    desc += "\n\n失敗原因：\n" + "\n".join(f"{k}: {v}" for k, v in sorted(failures.items()))
                if stop_reason:
                    desc += f"\n停止原因：{stop_reason}；尚未處理 {total-processed} 人。"
                color = discord.Color.blue() if not final else (discord.Color.green() if failed == 0 and processed == total else discord.Color.orange())
                return discord.Embed(title=title, description=desc, color=color)
            if not quiet_progress or getattr(self,"progress_reporter",None) is not None:
                await publish(summary())
            last_update = time.monotonic()
            for fid, nickname in members:
                # Scope checked again immediately before each API submission.
                cached = self.cursor.execute("SELECT status FROM user_giftcodes WHERE fid = ? AND giftcode = ?", (fid, giftcode)).fetchone()
                if cached and cached[0] in SUCCESS_STATUSES:
                    already += 1
                    processed += 1
                    continue
                status = "ERROR"
                # Bound retries. No repeated sign/access denials or state probing.
                for attempt in range(3):
                    await asyncio.sleep(1)
                    status = await self.claim_giftcode_rewards_wos(fid, giftcode, expected_alliance_id=alliance_id, expected_guild=guild_id, target_mode=("retry" if attempt else target_mode) if target_mode else None)
                    if status not in RETRYABLE_STATUSES or attempt == 2:
                        break
                    await asyncio.sleep(60 if status == "TIMEOUT_RETRY" else 5)
                processed += 1
                if status == "SUCCESS":
                    success += 1
                elif status in SUCCESS_STATUSES:
                    already += 1
                else:
                    failed += 1
                    failures[status] = failures.get(status, 0) + 1
                # A member's state mismatch/absence must not delete the player or
                # establish global code invalidity. Halt for service-wide failures.
                if status in {"SIGN_ERROR", "ACCESS_DENIED", "OUTCOME_UNKNOWN"} or status in INVALID_CODE_STATUSES:
                    if status in INVALID_CODE_STATUSES:
                        self.mark_code_invalid(giftcode)
                    stop_reason = status
                    break
                if (not quiet_progress or getattr(self,"progress_reporter",None) is not None) and time.monotonic() - last_update >= 5:
                    await publish(summary())
                    last_update = time.monotonic()
            if success or already:
                self.batch_update_gift_codes_validation([giftcode])
            if not quiet_progress or (processed == total and failed == 0):
                await publish(summary(final=True))
            self.logger.info("Redemption Summary: alliance=%s code=%s total=%s processed=%s success=%s already=%s failed=%s reasons=%s stop=%s",
                             alliance_id, giftcode, total, processed, success, already, failed, failures, stop_reason)
            return processed == total and failed == 0
        except Exception:
            self.logger.exception("GiftOps: redemption failed for alliance %s", alliance_id)
            return False

class CreateGiftCodeModal(discord.ui.Modal):
    def __init__(self, cog):
        super().__init__(title=_('add_gift_code', 'GIFT_CODE'))
        self.cog = cog
        
        self.giftcode = discord.ui.TextInput(
            label=_('enter_gift_code', 'GIFT_CODE'),
            placeholder=_('gift_code_placeholder', 'GIFT_CODE'),
            required=True,
            min_length=4,
            max_length=20
        )
        self.add_item(self.giftcode)
    
    async def on_submit(self, interaction: discord.Interaction):
        logger = self.cog.logger
        await interaction.response.defer(ephemeral=True)

        code = self.cog.clean_gift_code(self.giftcode.value)
        logger.info(f"[CreateGiftCodeModal] Code entered: {code}")
        final_embed = discord.Embed(title=f"🎁 {_('gift_code_creation_result', 'GIFT_CODE')}")

        # Check if code already exists
        self.cog.cursor.execute("SELECT 1 FROM gift_codes WHERE giftcode = ?", (code,))
        if self.cog.cursor.fetchone():
            logger.info(f"[CreateGiftCodeModal] Code {code} already exists in DB.")
            
            # 即使代碼已存在，仍然啟動自動兌換
            redemption_status = await self.cog.start_automatic_redemption(code)
            logger.info(f"[CreateGiftCodeModal] Started redemption for existing code {code}: {redemption_status}")
            
            final_embed.title = f"ℹ️ {_('gift_code_already_exists', 'GIFT_CODE')}"
            final_embed.description = (
                f"**{_('gift_code_details', 'GIFT_CODE')}**\n━━━━━━━━━━━━━━━━━━━━━━\n"
                f"🎁 **{_('gift_code_placeholder', 'GIFT_CODE').split('：')[0]}：** `{code}`\n"
                f"✅ **{_('status', 'GIFT_CODE')}：** Code already exists in database.\n"
                f"🔄 **{_('兌換', 'GIFT_CODE')}：** {redemption_status}\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
            )
            final_embed.color = discord.Color.blue()
        else: # Validate the code immediately
            logger.info(f"[CreateGiftCodeModal] Validating code {code} before adding to DB.")
            
            validation_embed = discord.Embed(
                title="🔄 Validating Gift Code...",
                description=f"Checking if `{code}` is valid...",
                color=discord.Color.blue()
            )
            await interaction.edit_original_response(embed=validation_embed)
            
            is_valid, validation_msg = await self.cog.validate_gift_code_immediately(code, "button")
            
            if is_valid: # Valid code - send to API and add to DB, then start redemption
                logger.info(f"[CreateGiftCodeModal] Code '{code}' validated successfully.")
                
                # Add to database first
                try:
                    date = datetime.now().strftime("%Y-%m-%d")
                    self.cog.cursor.execute(
                        "INSERT OR IGNORE INTO gift_codes (giftcode, date, validation_status) VALUES (?, ?, ?)",
                        (code, date, "validated")
                    )
                    self.cog.conn.commit()
                except sqlite3.Error as db_err:
                    logger.exception(f"[CreateGiftCodeModal] DB Error inserting code '{code}': {db_err}")
                
                # Send to API
                if hasattr(self.cog, 'api') and self.cog.api:
                    asyncio.create_task(self.cog.api.add_giftcode(code))
                
                # Start automatic redemption process
                redemption_status = await self.cog.start_automatic_redemption(code)
                
                final_embed.title = "✅ 禮品碼新增並開始兌換"
                final_embed.description = (
                    f"**禮品碼詳情**\n━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🎁 **禮品碼:** `{code}`\n"
                    f"✅ **狀態:** {validation_msg}\n"
                    f"📝 **操作:** 已新增到資料庫並發送到 API\n"
                    f"🔄 **兌換:** {redemption_status}\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                )
                final_embed.color = discord.Color.green()
                
            elif is_valid is False: # Invalid code - do not add
                logger.warning(f"[CreateGiftCodeModal] Code '{code}' is invalid: {validation_msg}")
                
                final_embed.title = "❌ Invalid Gift Code"
                final_embed.description = (
                    f"**Gift Code Details**\n━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🎁 **Gift Code:** `{code}`\n"
                    f"❌ **Status:** {validation_msg}\n"
                    f"📝 **Action:** Code not added to database\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                )
                final_embed.color = discord.Color.red()
                
            else: # Validation inconclusive - add as pending
                logger.warning(f"[CreateGiftCodeModal] Code '{code}' validation inconclusive: {validation_msg}")
                
                try:
                    date = datetime.now().strftime("%Y-%m-%d")
                    self.cog.cursor.execute(
                        "INSERT INTO gift_codes (giftcode, date, validation_status) VALUES (?, ?, ?)",
                        (code, date, "pending")
                    )
                    self.cog.conn.commit()
                    
                    final_embed.title = "⚠️ Gift Code Added (Pending)"
                    final_embed.description = (
                        f"**Gift Code Details**\n━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"🎁 **Gift Code:** `{code}`\n"
                        f"⚠️ **Status:** {validation_msg}\n"
                        f"📝 **Action:** Added for later validation\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    )
                    final_embed.color = discord.Color.yellow()
                    
                except sqlite3.Error as db_err:
                    logger.exception(f"[CreateGiftCodeModal] DB Error inserting code '{code}': {db_err}")
                    final_embed.title = "❌ Database Error"
                    final_embed.description = f"Failed to save gift code `{code}` to the database. Please check logs."
                    final_embed.color = discord.Color.red()

        try:
            await interaction.edit_original_response(embed=final_embed)
            logger.info(f"[CreateGiftCodeModal] Final result embed sent for code {code}.")
        except Exception as final_edit_err:
            logger.exception(f"[CreateGiftCodeModal] Failed to edit interaction with final result for {code}: {final_edit_err}")

class DeleteGiftCodeModal(discord.ui.Modal, title="Delete Gift Code"):
    def __init__(self, cog):
        super().__init__()
        self.cog = cog
        
    giftcode = discord.ui.TextInput(
        label="Gift Code",
        placeholder="Enter the gift code to delete",
        required=True
    )
    
    async def on_submit(self, interaction: discord.Interaction):
        code = self.giftcode.value
        
        self.cog.cursor.execute("SELECT 1 FROM gift_codes WHERE giftcode = ?", (code,))
        if not self.cog.cursor.fetchone():
            await interaction.response.send_message(
                "❌ Gift code not found!",
                ephemeral=True
            )
            return
            
        self.cog.cursor.execute("DELETE FROM gift_codes WHERE giftcode = ?", (code,))
        self.cog.cursor.execute("DELETE FROM user_giftcodes WHERE giftcode = ? AND status NOT IN ('SUCCESS','RECEIVED','SAME TYPE EXCHANGE')", (code,))
        self.cog.conn.commit()
        
        embed = discord.Embed(
            title="✅ Gift Code Deleted",
            description=f"Gift code `{code}` has been deleted successfully.",
            color=discord.Color.green()
        )
        
        await interaction.response.send_message(embed=embed, ephemeral=True)


class SimplifiedGiftView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=7200)
        self.cog = cog

    @discord.ui.button(
        label=_('add_gift_code', 'GIFT_CODE'),
        style=discord.ButtonStyle.success,
        custom_id="create_gift_code",
        emoji="🎁",
        row=0
    )
    async def add_gift_code(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await check_permission(interaction, admin_only=False):
            return
        await self.cog.create_gift_code(interaction)

    @discord.ui.button(
        label=_('main_menu', 'GENERAL'),
        emoji="🏠",
        style=discord.ButtonStyle.secondary,
        custom_id="main_menu_gift",
        row=1
    )
    async def main_menu_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            alliance_cog = self.cog.bot.get_cog("Alliance")
            if alliance_cog:
                await alliance_cog.show_main_menu(interaction)
        except Exception as e:
            print(f"Error returning to main menu: {e}")

class GiftView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=7200)
        self.cog = cog

    @discord.ui.button(
        label="Add Gift Code",
        style=discord.ButtonStyle.green,
        custom_id="create_gift",
        emoji="🎫",
        row=0
    )
    async def create_gift(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await check_permission(interaction, admin_only=False):
            return
        await self.cog.create_gift_code(interaction)
        
    @discord.ui.button(
        label="Gift Code Settings",
        style=discord.ButtonStyle.secondary,
        custom_id="gift_code_settings",
        emoji="⚙️",
        row=1
    )
    async def gift_code_settings_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await check_permission(interaction, admin_only=True):
            return
        await self.cog.show_settings_menu(interaction)

    @discord.ui.button(
        label="List Gift Codes",
        style=discord.ButtonStyle.blurple,
        custom_id="list_gift",
        emoji="📋",
        row=0
    )
    async def list_gift(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await check_permission(interaction, admin_only=False):
            return
        await self.cog.list_gift_codes(interaction)


    @discord.ui.button(
        label="Delete Gift Code",
        emoji="🗑️",
        style=discord.ButtonStyle.danger,
        custom_id="delete_gift",
        row=0
    )
    async def delete_gift_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await check_permission(interaction, admin_only=False):
            return
        try:
            await self.cog.delete_gift_code(interaction)
        except Exception as e:
            self.cog.logger.exception(f"Delete gift button error: {e}")
            await interaction.response.send_message(
                "❌ An error occurred while processing delete request.",
                ephemeral=True
            )

    @discord.ui.button(
        label="Use Gift Code for Alliance",
        emoji="🎯",
        style=discord.ButtonStyle.primary,
        custom_id="use_gift_alliance",
        row=1
    )
    async def use_gift_alliance_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await check_permission(interaction, admin_only=False):
            return
        try:
            admin_info = await self.cog.get_admin_info(interaction.user.id)
            if not admin_info:
                await interaction.response.send_message(
                    "❌ You are not authorized to perform this action.",
                    ephemeral=True
                )
                return

            available_alliances = await self.cog.get_available_alliances(interaction)
            if not available_alliances:
                await interaction.response.send_message(
                    embed=discord.Embed(
                        title="❌ No Available Alliances",
                        description="You don't have access to any alliances.",
                        color=discord.Color.red()
                    ),
                    ephemeral=True
                )
                return

            alliances_with_counts = []
            for alliance_id, name in available_alliances:
                with sqlite3.connect('db/users.sqlite') as users_db:
                    cursor = users_db.cursor()
                    cursor.execute("SELECT COUNT(*) FROM users WHERE alliance = ?", (alliance_id,))
                    member_count = cursor.fetchone()[0]
                    alliances_with_counts.append((alliance_id, name, member_count))

            alliance_embed = discord.Embed(
                title="🎯 Use Gift Code for Alliance",
                description=(
                    "Select an alliance to use gift code:\n\n"
                    "**Alliance List**\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    "Select an alliance from the list below:\n"
                ),
                color=discord.Color.blue()
            )

            view = AllianceSelectView(alliances_with_counts, self.cog)
            
            view.current_select.options.insert(0, discord.SelectOption(
                label="ALL ALLIANCES",
                value="all",
                description=f"Apply to all {len(alliances_with_counts)} alliances",
                emoji="🌐"
            ))

            async def alliance_callback(select_interaction: discord.Interaction):
                try:
                    selected_value = view.current_select.values[0]
                    
                    if selected_value == "all":
                        all_alliances = [aid for aid, name, _ in alliances_with_counts]
                    else:
                        alliance_id = int(selected_value)
                        all_alliances = [alliance_id]
                    
                    self.cog.cursor.execute("""
                        SELECT giftcode, date FROM gift_codes
                        WHERE validation_status != 'invalid'
                        ORDER BY date DESC
                    """)
                    gift_codes = self.cog.cursor.fetchall()

                    if not gift_codes:
                        await select_interaction.response.edit_message(
                            content="No active gift codes available.",
                            embed=None,
                            view=None
                        )
                        return

                    giftcode_embed = discord.Embed(
                        title="🎁 Select Gift Code",
                        description=(
                            "Select a gift code to use:\n\n"
                            "**Gift Code List**\n"
                            "━━━━━━━━━━━━━━━━━━━━━━\n"
                            "Select a gift code from the list below:\n"
                        ),
                        color=discord.Color.blue()
                    )

                    select_giftcode = discord.ui.Select(
                        placeholder="Select a gift code",
                        options=[
                            discord.SelectOption(
                                label=f"Code: {code}",
                                value=code,
                                description=f"Created: {date}",
                                emoji="🎁"
                            ) for code, date in gift_codes
                        ]
                    )

                    async def giftcode_callback(giftcode_interaction: discord.Interaction):
                        try:
                            selected_code = giftcode_interaction.data["values"][0]
                            
                            confirm_embed = discord.Embed(
                                title="⚠️ Confirm Gift Code Usage",
                                description=(
                                    f"Are you sure you want to use this gift code?\n\n"
                                    f"**Details**\n"
                                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                                    f"🎁 **Gift Code:** `{selected_code}`\n"
                                    f"🏰 **Alliances:** {'ALL' if selected_value == 'all' else next((name for aid, name, _ in alliances_with_counts if aid == alliance_id), 'Unknown')}\n"
                                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                                ),
                                color=discord.Color.yellow()
                            )

                            confirm_view = discord.ui.View()
                            
                            async def confirm_callback(button_interaction: discord.Interaction):
                                try:
                                    queued=await self.cog.add_manual_redemption_to_queue(
                                        selected_code, all_alliances, button_interaction)
                                    # Do not expose other guilds' shared queue or claim a duplicate was added.
                                    queue_embed=discord.Embed(
                                        title="已儲存兌換任務" if queued else "沒有新增任務",
                                        description=f"禮品碼：`{selected_code}`\n新增 {len(queued)} 個聯盟批次；略過 {len(all_alliances)-len(queued)} 個（已排程或無符合成員）。\n使用 /gifts 查看管理範圍內的進度。",
                                        color=discord.Color.green() if queued else discord.Color.orange())
                                    await button_interaction.response.edit_message(
                                        embed=queue_embed,
                                        view=None
                                    )

                                except Exception as e:
                                    self.logger.exception(f"Error queueing gift code redemptions: {e}")
                                    await button_interaction.response.send_message(
                                        "❌ An error occurred while queueing the gift code redemptions.",
                                        ephemeral=True
                                    )

                            async def cancel_callback(button_interaction: discord.Interaction):
                                cancel_embed = discord.Embed(
                                    title="❌ Operation Cancelled",
                                    description="The gift code usage has been cancelled.",
                                    color=discord.Color.red()
                                )
                                await button_interaction.response.edit_message(
                                    embed=cancel_embed,
                                    view=None
                                )

                            confirm_button = discord.ui.Button(
                                label="Confirm",
                                emoji="✅",
                                style=discord.ButtonStyle.success,
                                custom_id="confirm"
                            )
                            confirm_button.callback = confirm_callback

                            cancel_button = discord.ui.Button(
                                label="Cancel",
                                emoji="❌",
                                style=discord.ButtonStyle.danger,
                                custom_id="cancel"
                            )
                            cancel_button.callback = cancel_callback

                            confirm_view.add_item(confirm_button)
                            confirm_view.add_item(cancel_button)

                            await giftcode_interaction.response.edit_message(
                                embed=confirm_embed,
                                view=confirm_view
                            )

                        except Exception as e:
                            self.logger.exception(f"Error in gift code selection: {e}")
                            if not giftcode_interaction.response.is_done():
                                await giftcode_interaction.response.send_message(
                                    "❌ An error occurred while processing your selection.",
                                    ephemeral=True
                                )
                            else:
                                await giftcode_interaction.followup.send(
                                    "❌ An error occurred while processing your selection.",
                                    ephemeral=True
                                )

                    select_giftcode.callback = giftcode_callback
                    giftcode_view = discord.ui.View()
                    giftcode_view.add_item(select_giftcode)

                    if not select_interaction.response.is_done():
                        await select_interaction.response.edit_message(
                            embed=giftcode_embed,
                            view=giftcode_view
                        )
                    else:
                        await select_interaction.message.edit(
                            embed=giftcode_embed,
                            view=giftcode_view
                        )

                except Exception as e:
                    self.logger.exception(f"Error in alliance selection: {e}")
                    if not select_interaction.response.is_done():
                        await select_interaction.response.send_message(
                            "❌ An error occurred while processing your selection.",
                            ephemeral=True
                        )
                    else:
                        await select_interaction.followup.send(
                            "❌ An error occurred while processing your selection.",
                            ephemeral=True
                        )

            view.callback = alliance_callback

            await interaction.response.send_message(
                embed=alliance_embed,
                view=view,
                ephemeral=True
            )

        except Exception as e:
            self.logger.exception(f"Error in use_gift_alliance_button: {str(e)}")
            await interaction.response.send_message(
                "❌ An error occurred while processing the request.",
                ephemeral=True
            )

    @discord.ui.button(
        label=_("main_menu", "GENERAL"),
        emoji="🏠",
        style=discord.ButtonStyle.secondary,
        custom_id="main_menu",
        row=2
    )
    async def main_menu_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            alliance_cog = self.cog.bot.get_cog("Alliance")
            if alliance_cog:
                # 正確的寫法：調用內部方法並標記來自按鈕
                await alliance_cog._show_settings_menu(interaction, from_button=True)
            else:
                embed = discord.Embed(
                    title="🏠 Warner of Sins - 主選單",
                    description="請使用 `/settings` 指令進入主選單",
                    color=discord.Color.blue()
                )
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except Exception as e:
            print(f"Error returning to main menu: {e}")
            embed = discord.Embed(
                title="🏠 Warner of Sins - 主選單",
                description="請使用 `/settings` 指令進入主選單",
                color=discord.Color.blue()
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)

class SettingsMenuView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=7200)
        self.cog = cog
    
    @discord.ui.button(
        label="Channel Management",
        style=discord.ButtonStyle.green,
        custom_id="channel_management",
        emoji="📢",
        row=0
    )
    async def channel_management_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await check_permission(interaction, admin_only=True):
            return
        await self.cog.manage_channel_settings(interaction)
    
    @discord.ui.button(
        label="Automatic Redemption",
        style=discord.ButtonStyle.primary,
        custom_id="auto_gift_settings",
        emoji="🎁",
        row=0
    )
    async def auto_gift_settings_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await check_permission(interaction, admin_only=True):
            return
        await self.cog.setup_giftcode_auto(interaction)
    
    @discord.ui.button(
        label="Channel History Scan",
        style=discord.ButtonStyle.secondary,
        custom_id="channel_history_scan",
        emoji="🔍",
        row=1
    )
    async def channel_history_scan_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await check_permission(interaction, admin_only=False):
            return
        await self.cog.channel_history_scan(interaction)
    
    @discord.ui.button(
        label="兌換診斷",
        style=discord.ButtonStyle.secondary,
        custom_id="captcha_settings",
        emoji="⚙️",
        row=1
    )
    async def captcha_settings_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await check_permission(interaction, admin_only=True):
            return
        await self.cog.show_ocr_settings(interaction)
    
    @discord.ui.button(
        label="⬅️ Back",
        style=discord.ButtonStyle.secondary,
        custom_id="back_to_main",
        row=2
    )
    async def back_to_main_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.show_gift_menu(interaction)




class StateFillModal(discord.ui.Modal, title="填補缺失州別"):
    def __init__(self, cog, guild_id):
        super().__init__()
        self.cog = cog
        self.guild_id = guild_id
        self.alliance_id = discord.ui.TextInput(label="聯盟 ID（診斷畫面顯示）", required=True, max_length=20)
        self.state = discord.ui.TextInput(label="已確認的實際州別", placeholder="例如 4534", required=True, max_length=8)
        self.confirmation = discord.ui.TextInput(label="確認缺州別成員皆為此州，輸入「填補」", required=True, max_length=10)
        for field in (self.alliance_id, self.state, self.confirmation):
            self.add_item(field)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.guild_id != self.guild_id or not await check_permission(interaction, admin_only=True):
            return
        aid = self.alliance_id.value.strip()
        state = normalize_state(self.state.value)
        if not aid.isascii() or not aid.isdecimal() or state is None or self.confirmation.value.strip() != "填補":
            await interaction.response.send_message("請填寫有效聯盟 ID、州別及確認文字。", ephemeral=True)
            return
        # Scope again at mutation time, not only when rendering the menu.
        row = self.cog.alliance_cursor.execute(
            "SELECT name FROM alliance_list WHERE alliance_id = ? AND discord_server_id = ?",
            (aid, interaction.guild_id),
        ).fetchone()
        if not row:
            await interaction.response.send_message("找不到此伺服器的指定聯盟，未變更任何資料。", ephemeral=True)
            return
        try:
            from utils.member_management_v2 import MemberStore
            changed = MemberStore().fill_missing_states(interaction.guild_id, int(aid), state, actor=interaction.user.id)
            self.cog.logger.info("GiftOps: guild %s alliance %s filled %s unknown states with %s", interaction.guild_id, aid, changed, state)
            await interaction.response.send_message(
                f"已填補 **{row[0]}** 的 {changed} 名缺失州別成員為 {state}。既有有效州別保持不變；未自動觸發兌換。",
                ephemeral=True)
        except (sqlite3.Error, ValueError):
            self.cog.logger.exception("GiftOps: state fill failed")
            await interaction.response.send_message("填補失敗；請稍後重試或檢查資料庫。", ephemeral=True)


class RedemptionDiagnosticsView(discord.ui.View):
    def __init__(self, cog, guild_id):
        super().__init__(timeout=600)
        self.cog = cog
        self.guild_id = guild_id

    @discord.ui.button(label="填補缺失州別", style=discord.ButtonStyle.primary, emoji="🌍")
    async def fill_states(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild_id != self.guild_id or not await check_permission(interaction, admin_only=True):
            return
        await interaction.response.send_modal(StateFillModal(self.cog, self.guild_id))


async def setup(bot):
    await bot.add_cog(GiftOperations(bot)) 
