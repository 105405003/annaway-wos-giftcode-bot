import json
import aiohttp
import asyncio
import sqlite3
import re
import random
from datetime import datetime
import discord
import ssl
import logging
import time
from utils.distribution_backoff import DistributionGuard
from utils.gift_redemption_v2 import retry_after_seconds

logger = logging.getLogger("gift_operationsapi")

class GiftCodeAPI:
    def __init__(self, bot):
        self.bot = bot
        self.api_url = "http://gift-code-api.whiteout-bot.com/giftcode_api.php"
        self.api_key = "super_secret_bot_token_nobody_will_ever_find"
        
        # Random 5-10min check interval to help reduce API load
        self.min_check_interval = 300
        self.max_check_interval = 600
        self.check_interval = random.randint(self.min_check_interval, self.max_check_interval)
        
        # Rate limiting controls
        self.last_api_call = 0
        self.min_api_call_interval = 3
        self.error_backoff_time = 30
        self.cloudflare_backoff_time = 15
        self.max_backoff_time = 300
        self.current_backoff = self.error_backoff_time
        
        if hasattr(bot, 'conn'):
            self.conn = bot.conn
            self.cursor = self.conn.cursor()
        else:
            self.conn = sqlite3.connect('db/giftcode.sqlite', timeout=30.0)
            self.cursor = self.conn.cursor()
            
        self.settings_conn = sqlite3.connect('db/settings.sqlite', timeout=30.0)
        self.settings_cursor = self.settings_conn.cursor()
        
        self.users_conn = sqlite3.connect('db/users.sqlite', timeout=30.0)
        self.users_cursor = self.users_conn.cursor()
        
        # Configure SQLite for better concurrent access, avoid DB locks
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA cache_size=10000")
        self.conn.execute("PRAGMA temp_store=MEMORY")
        self.conn.commit()
        
        self.ssl_context = ssl.create_default_context()
        self.ssl_context.check_hostname = False
        self.ssl_context.verify_mode = ssl.CERT_NONE
        
        self.logger = logging.getLogger("gift_operationsapi")
        self._rate_lock = asyncio.Lock()
        self.distribution_guard = None
        try:
            self.distribution_guard = DistributionGuard()
            self.logger.info("GiftCodeAPI: Phase 13 durable distribution guard ready")
        except (sqlite3.Error, OSError):
            self.logger.warning("GiftCodeAPI: distribution guard unavailable; outgoing publication paused")

        asyncio.create_task(self.start_api_check())

    async def _execute_with_retry(self, operation, *args, max_retries=3, delay=0.1):
        """Execute a database operation with retry logic for handling locks."""
        for attempt in range(max_retries):
            try:
                return operation(*args)
            except sqlite3.OperationalError as e:
                if "database is locked" in str(e) and attempt < max_retries - 1:
                    self.logger.warning(f"Database locked, retrying in {delay}s (attempt {attempt + 1}/{max_retries})")
                    await asyncio.sleep(delay)
                    delay *= 2  # Exponential backoff
                else:
                    raise

    async def _safe_commit(self, conn, operation_name="operation"):
        """Safely commit database changes with retry logic."""
        try:
            await self._execute_with_retry(conn.commit)
        except sqlite3.OperationalError as e:
            self.logger.error(f"Failed to commit {operation_name}: {e}")
            raise

    async def start_api_check(self):
        """Start periodic API synchronization with exponential backoff on failures."""
        try:
            await asyncio.sleep(60)
            
            while True:
                try:
                    success = await self.sync_with_api()
                    
                    if success: # Reset backoff on success
                        self.current_backoff = self.error_backoff_time
                        self.check_interval = random.randint(self.min_check_interval, self.max_check_interval)
                        await asyncio.sleep(self.check_interval)
                    else: # Added jitter on failure to prevent thundering herd
                        jitter = random.uniform(0.75, 1.25)
                        backoff_time = min(self.current_backoff * jitter, self.max_backoff_time)
                        self.logger.warning(f"API sync failed, backing off for {backoff_time:.1f} seconds")
                        await asyncio.sleep(backoff_time)
                        self.current_backoff = min(self.current_backoff * 2, self.max_backoff_time)
                
                except Exception as e:
                    self.logger.exception(f"Error in API check loop: {e}")
                    sleep_time = min(self.current_backoff * random.uniform(0.75, 1.25), self.max_backoff_time)
                    await asyncio.sleep(sleep_time)
                    self.current_backoff = min(self.current_backoff * 2, self.max_backoff_time)
                    
        except Exception as e:
            self.logger.exception(f"Fatal error in API check loop: {e}")

    def __del__(self):
        """Clean up database connections."""
        try:
            self.conn.close()
            self.settings_conn.close()
            self.users_conn.close()
        except:
            pass
    
    async def _wait_for_rate_limit(self):
        """Serialize the shared catalogue request spacing across tasks."""
        async with self._rate_lock:
            elapsed=time.monotonic()-self.last_api_call
            if elapsed<self.min_api_call_interval:
                await asyncio.sleep(self.min_api_call_interval-elapsed+random.uniform(0,0.5))
            self.last_api_call=time.monotonic()

    async def _handle_api_error(self, response, response_text):
        """Handle API errors with appropriate backoff strategies."""
        if response.status == 429 or response.status == 1015: # Rate limit triggered - standard backoff
            self.logger.warning(f"Rate limit triggered: {response.status}")
            backoff = max(self.cloudflare_backoff_time, self.current_backoff)
            backoff *= random.uniform(1.0, 1.5)
            self.current_backoff = min(self.current_backoff * 2, self.max_backoff_time)
            return backoff
        elif response.status in [502, 503, 504]: # Server errors - back off with increasing delay
            self.logger.warning(f"Server error: {response.status}")
            backoff = self.current_backoff * random.uniform(0.75, 1.25)
            self.current_backoff = min(self.current_backoff * 2, self.max_backoff_time)
            return backoff
        else: # Other errors - standard backoff
            self.logger.error(f"API error: {response.status}, {response_text[:200]}")
            return self.current_backoff * random.uniform(0.75, 1.25)
                
    async def sync_with_api(self):
        """Synchronize gift codes with the API."""
        try:
            self.logger.info("Starting API synchronization")
            self.cursor.execute("SELECT giftcode, date, validation_status FROM gift_codes")
            db_codes = {row[0]: (row[1], row[2]) for row in self.cursor.fetchall()}
            
            connector = aiohttp.TCPConnector(ssl=self.ssl_context)
            async with aiohttp.ClientSession(connector=connector) as session:
                headers = {
                    'X-API-Key': self.api_key,
                    'Content-Type': 'application/json'
                }
                
                await self._wait_for_rate_limit()
                
                try:
                    async with session.get(self.api_url, headers=headers) as response:
                        response_text = await response.text()
                        
                        if response.status != 200:
                            backoff_time = await self._handle_api_error(response, response_text)
                            self.logger.warning(f"API request failed, backing off for {backoff_time:.1f} seconds")
                            await asyncio.sleep(backoff_time)
                            return False
                        
                        try:
                            result = json.loads(response_text)
                            if not isinstance(result,dict) or not isinstance(result.get('codes'),list) or not all(isinstance(x,str) for x in result['codes']):
                                self.logger.warning('GiftCodeAPI: malformed catalogue list; synchronization skipped')
                                return False
                            if 'error' in result or 'detail' in result:
                                error_msg = result.get('error', result.get('detail', 'Unknown error'))
                                self.logger.error(f"API returned error: {error_msg}")
                                return False
                            
                            api_giftcodes = result['codes']
                            self.logger.info(f"Received {len(api_giftcodes)} codes from API")
                            
                            valid_codes = []
                            invalid_codes = []
                            for code_line in api_giftcodes:
                                parts = code_line.strip().split()
                                if len(parts) != 2:
                                    invalid_codes.append(code_line)
                                    continue
                                    
                                code, date_str = parts
                                if not re.match("^[a-zA-Z0-9]+$", code):
                                    invalid_codes.append(code_line)
                                    continue
                                    
                                try:
                                    date_obj = datetime.strptime(date_str, "%d.%m.%Y")
                                    valid_codes.append((code, date_obj))
                                except ValueError:
                                    invalid_codes.append(code_line)
                                    continue
                            
                            if invalid_codes: # Report invalid codes for cleanup
                                self.logger.warning(f"Found {len(invalid_codes)} invalid code formats from API")
                                
                                for invalid_code in invalid_codes:
                                    try:
                                        code = invalid_code.split()[0] if ' ' in invalid_code else invalid_code.strip()
                                        data = {'code': code}
                                        
                                        await self._wait_for_rate_limit()
                                        
                                        async with session.delete(self.api_url, json=data, headers=headers) as del_response:
                                            if del_response.status != 200:
                                                self.logger.warning(f"Failed to delete invalid code {code}: {del_response.status}")
                                                backoff_time = await self._handle_api_error(del_response, await del_response.text())
                                                await asyncio.sleep(backoff_time)
                                            else:
                                                self.logger.info(f"Successfully deleted invalid code format: {code}")
                                        
                                    except Exception as e:
                                        self.logger.exception(f"Error deleting invalid code {invalid_code}: {e}")

                            new_codes = []
                            for code, date_obj in valid_codes:
                                formatted_date = date_obj.strftime("%Y-%m-%d")
                                if code not in db_codes:
                                    try:
                                        # First add as pending
                                        self.cursor.execute(
                                            "INSERT OR IGNORE INTO gift_codes (giftcode, date, validation_status) VALUES (?, ?, ?)",
                                            (code, formatted_date, "pending")
                                        )
                                        new_codes.append((code, formatted_date))
                                    except Exception as e:
                                        self.logger.exception(f"Error inserting new code {code}: {e}")

                            try:
                                await self._safe_commit(self.conn, "new codes insertion")

                                if new_codes: # Notify and process new codes
                                    self.logger.info(f"Added {len(new_codes)} new codes from API - validating...")
                                    
                                    # Validate new codes immediately
                                    valid_codes_count = 0
                                    invalid_codes_count = 0
                                    
                                    for code, formatted_date in new_codes:
                                        try:
                                            # Get GiftOperations cog to validate
                                            gift_operations = self.bot.get_cog('GiftOperations')
                                            if gift_operations:
                                                is_valid, validation_msg = await gift_operations.validate_gift_code_immediately(code, "api")
                                                
                                                if is_valid:
                                                    valid_codes_count += 1
                                                    self.logger.info(f"API code '{code}' validated successfully")
                                                    # Check for auto-use
                                                    self.cursor.execute("SELECT alliance_id FROM giftcodecontrol WHERE status = 1")
                                                    auto_alliances = self.cursor.fetchall() or []
                                                    validation_status = "✅ Validated"
                                                elif is_valid is False:
                                                    invalid_codes_count += 1
                                                    self.logger.warning(f"API code '{code}' is invalid: {validation_msg}")
                                                    validation_status = f"❌ Invalid: {validation_msg}"
                                                    auto_alliances = []  # Don't auto-use invalid codes
                                                else:
                                                    self.logger.warning(f"API code '{code}' validation inconclusive: {validation_msg}")
                                                    validation_status = f"⚠️ Pending: {validation_msg}"
                                                    auto_alliances = []  # Don't auto-use pending codes
                                            else:
                                                self.logger.error("GiftOperations cog not found for validation!")
                                                validation_status = "⚠️ Validation unavailable"
                                                auto_alliances = []

                                            self.settings_cursor.execute("SELECT id FROM admin WHERE is_initial = 1")
                                            admin_ids = self.settings_cursor.fetchall()
                                            if admin_ids:
                                                admin_embed = discord.Embed(
                                                    title="🎁 New Gift Code Found!",
                                                    description=(
                                                        f"**Gift Code Details**\n"
                                                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                                                        f"🎁 **Code:** `{code}`\n"
                                                        f"📅 **Date:** `{formatted_date}`\n"
                                                        f"📝 **Status:** `Retrieved from Bot API`\n"
                                                        f"⏰ **Time:** <t:{int(datetime.now().timestamp())}:R>\n"
                                                        f"🔄 **Auto Alliance Count:** `{len(auto_alliances)}`\n"
                                                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                                                    ),
                                                    color=discord.Color.green()
                                                )

                                                for admin_id in admin_ids:
                                                    try:
                                                        admin_user = await self.bot.fetch_user(admin_id[0])
                                                        if admin_user:
                                                            await admin_user.send(embed=admin_embed)
                                                    except Exception as e:
                                                        self.logger.exception(f"Error sending notification to admin {admin_id[0]}: {e}")

                                            if auto_alliances:
                                                gift_operations = self.bot.get_cog('GiftOperations')
                                                if gift_operations:
                                                    self.logger.info(f"Queueing auto-distribution for code {code} to {len(auto_alliances)} alliances")
                                                    for alliance in auto_alliances:
                                                        try:  # Use the queue system
                                                            await gift_operations.add_to_validation_queue(
                                                                giftcode=code,
                                                                source='api-auto',
                                                                operation_type='redemption',
                                                                alliance_id=alliance[0],
                                                                interaction=None
                                                            )
                                                        except Exception as e:
                                                            self.logger.exception(f"Error queueing auto-distribution for code {code} to alliance {alliance[0]}: {e}")
                                                else:
                                                    self.logger.error("GiftOperations cog not found!")
                                        except Exception as e:
                                            self.logger.exception(f"Error processing new code {code}: {e}")
                            except Exception as e:
                                self.logger.exception(f"Error committing new codes: {e}")
                            
                            api_code_set = {code for code, _ in valid_codes}
                            # Only validated local codes may be published. The guard
                            # re-reads current status after the network operations.
                            for db_code, (_, db_status) in db_codes.items():
                                if db_status=="validated" and db_code not in api_code_set:
                                    await self._publish_distribution_code(session,headers,db_code)

                            self.current_backoff = self.error_backoff_time
                            self.logger.info("API synchronization completed successfully")
                            return True
                            
                        except json.JSONDecodeError as e:
                            self.logger.exception(f"JSON decode error: {e}, Response: {response_text[:200]}")
                            return False
                            
                except aiohttp.ClientError as e:
                    self.logger.exception(f"HTTP request error: {e}")
                    return False
            
        except Exception as e:
            self.logger.exception(f"Unexpected error in sync_with_api: {e}")
            return False
            
    async def _publish_distribution_code(self, session, headers, code):
        """Publish only to the existing catalogue service; never claim game rewards.

        A durable reservation is committed before the first network call.
        A crash/cancellation, uncertain lookup, or failed POST holds the code
        for at least one hour. A later attempt first checks remote existence.
        """
        token=None
        try:
            if self.distribution_guard is None:
                self.distribution_guard=DistributionGuard()
            guard=self.distribution_guard
            entry=guard.reserve(code)
            if not entry:
                return False
            token,local_date=entry
            # Legacy dates may include time; do not invent a new date.
            try:
                formatted_date=datetime.fromisoformat(str(local_date)).strftime("%d.%m.%Y")
            except (ValueError,TypeError):
                guard.finish(code,token,"deferred","local_changed")
                return False
            await self._wait_for_rate_limit()
            if not guard.still_valid(code,token):
                guard.finish(code,token,"deferred","local_changed")
                return False
            async with session.get(self.api_url,params={"action":"check","giftcode":code},headers=headers,
                                   timeout=aiohttp.ClientTimeout(total=30)) as checked:
                delay=retry_after_seconds(checked.headers.get("Retry-After"))
                if checked.status!=200:
                    guard.finish(code,token,"deferred","rate_limit" if (checked.status==429 or (checked.status==503 and delay>0)) else "check_uncertain",delay)
                    return False
                try:
                    body=await checked.json()
                except (ValueError,aiohttp.ClientError):
                    body=None
                exists=body.get("exists") if isinstance(body,dict) and not ("error" in body or "detail" in body) else None
                if exists is True:
                    return guard.finish(code,token,"confirmed","remote_present")
                if exists is not False:
                    guard.finish(code,token,"deferred","check_uncertain",delay)
                    return False
            await self._wait_for_rate_limit()
            # The local code may have been invalidated during the remote lookup.
            if not guard.still_valid(code,token):
                guard.finish(code,token,"deferred","local_changed")
                return False
            async with session.post(self.api_url,json={"code":code,"date":formatted_date},headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=30)) as response:
                delay=retry_after_seconds(response.headers.get("Retry-After"))
                if response.status==200:
                    try:
                        body=await response.json()
                    except (ValueError,aiohttp.ClientError):
                        body=None
                    if isinstance(body,dict) and body.get("success") is True:
                        return guard.finish(code,token,"confirmed","published")
                reason="rate_limit" if (response.status==429 or (response.status==503 and delay>0)) else ("rejected" if response.status==400 else "push_uncertain")
                # The external distribution API is not authoritative for game
                # validity; even rejection must not invalidate the local code.
                guard.finish(code,token,"deferred",reason,delay)
                self.logger.warning("GiftCodeAPI: outbound publication deferred (%s)",reason)
                return False
        except (sqlite3.Error,OSError,ValueError,TypeError,OverflowError,aiohttp.ClientError,asyncio.TimeoutError):
            if token is not None:
                try:
                    self.distribution_guard.finish(code,token,"deferred","transport")
                except (sqlite3.Error,OSError):
                    pass # The pre-committed reservation is retained.
            self.logger.warning("GiftCodeAPI: outbound publication unavailable; no local validity change")
            return False

    async def add_giftcode(self, giftcode: str) -> bool:
        """Share an already locally validated code through one durable path."""
        try:
            connector=aiohttp.TCPConnector(ssl=self.ssl_context)
            async with aiohttp.ClientSession(connector=connector) as session:
                headers={"Content-Type":"application/json","X-API-Key":self.api_key}
                return await self._publish_distribution_code(session,headers,giftcode)
        except (aiohttp.ClientError,OSError,asyncio.TimeoutError):
            self.logger.warning("GiftCodeAPI: outbound session unavailable")
            return False

    async def remove_giftcode(self, giftcode: str, from_validation: bool = False) -> bool:
        """Remove a gift code from the API."""
        try:
            if not from_validation:
                self.logger.warning(f"Attempted to remove code {giftcode} without validation flag")
                return False
            
            exists_in_api = await self.check_giftcode(giftcode)
            if not exists_in_api: # Make sure we don't bother API with DELETE if it's not needed
                self.logger.info(f"Code {giftcode} not found in API - no need to remove")
                self.cursor.execute("UPDATE gift_codes SET validation_status = 'invalid' WHERE giftcode = ?", (giftcode,))
                await self._safe_commit(self.conn, "mark code invalid")
                return True
            
            self.logger.info(f"Removing invalid code {giftcode} from API")
            connector = aiohttp.TCPConnector(ssl=self.ssl_context)
            async with aiohttp.ClientSession(connector=connector) as session:
                headers = {
                    'Content-Type': 'application/json',
                    'X-API-Key': self.api_key
                }
                data = {'code': giftcode}
                
                await self._wait_for_rate_limit()
                
                try:
                    async with session.delete(self.api_url, json=data, headers=headers) as response:
                        response_text = await response.text()
                        
                        if response.status == 200:
                            try:
                                result = json.loads(response_text)
                                if result.get('success') == True:
                                    self.logger.info(f"Successfully removed code {giftcode} from API")
                                    self.cursor.execute("UPDATE gift_codes SET validation_status = 'invalid' WHERE giftcode = ?", (giftcode,))
                                    await self._safe_commit(self.conn, "remove giftcode")
                                    return True
                                else:
                                    self.logger.warning(f"API didn't confirm removal of code {giftcode}: {response_text[:200]}")
                                    return False
                            except json.JSONDecodeError:
                                self.logger.warning(f"Invalid JSON response when removing code {giftcode}: {response_text[:200]}")
                                return False
                        else:
                            self.logger.warning(f"Failed to remove code {giftcode} from API: {response.status}, {response_text[:200]}")
                            backoff_time = await self._handle_api_error(response, response_text)
                            await asyncio.sleep(backoff_time)
                            return False
                except aiohttp.ClientError as e:
                    self.logger.exception(f"HTTP error removing code {giftcode}: {e}")
                    return False
        except Exception as e:
            self.logger.exception(f"Unexpected error removing code {giftcode}: {e}")
            return False
            
    async def check_giftcode(self, giftcode: str) -> bool:
        """Check if a gift code exists in the API."""
        try:
            connector = aiohttp.TCPConnector(ssl=self.ssl_context)
            async with aiohttp.ClientSession(connector=connector) as session:
                headers = {
                    'X-API-Key': self.api_key
                }
                
                await self._wait_for_rate_limit()
                
                try:
                    async with session.get(f"{self.api_url}?action=check&giftcode={giftcode}", headers=headers) as response:
                        if response.status == 200:
                            try:
                                result = await response.json()
                                return result.get('exists', False)
                            except json.JSONDecodeError:
                                self.logger.warning(f"Invalid JSON response when checking code {giftcode}")
                                return False
                        else:
                            self.logger.warning(f"Failed to check code {giftcode}: {response.status}")
                            backoff_time = await self._handle_api_error(response, await response.text())
                            await asyncio.sleep(backoff_time)
                            return False
                except aiohttp.ClientError as e:
                    self.logger.exception(f"HTTP error checking code {giftcode}: {e}")
                    return False
        except Exception as e:
            self.logger.exception(f"Unexpected error checking code {giftcode}: {e}")
            return False 

    async def validate_and_clean_giftcode_file(self):
        """Validate all stored gift codes and clean invalid ones."""
        try:
            self.logger.info("Starting validation of all stored gift codes")
            self.cursor.execute("SELECT giftcode FROM gift_codes WHERE validation_status != 'invalid'")
            codes = self.cursor.fetchall()
            
            if not codes:
                self.logger.info("No codes to validate")
                return
            
            gift_operations = self.bot.get_cog('GiftOperations')
            if not gift_operations:
                self.logger.warning("GiftOperations unavailable; postponing code validation")
                return
            test_fid, source = await gift_operations.get_validation_fid()
            if test_fid is None:
                self.logger.warning("No enrolled member with known state; postponing code validation")
                return
           
            self.logger.info(f"Validating {len(codes)} stored gift codes")
            validated_count = 0
            invalid_count = 0
                    
            for code_row in codes:
                code = code_row[0]
                try:
                    gift_operations = self.bot.get_cog('GiftOperations')
                    if gift_operations:
                        status = await gift_operations.claim_giftcode_rewards_wos(test_fid, code, skip_cache=True)
                        
                        if status in ["TIME_ERROR", "CDK_NOT_FOUND", "USAGE_LIMIT"]:
                            exists_in_api = await self.check_giftcode(code)
                            if exists_in_api:
                                self.logger.info(f"Code {code} is invalid (status: {status}), removing from API")
                                await self.remove_giftcode(code, from_validation=True)
                            else:
                                self.logger.info(f"Code {code} is invalid (status: {status}) but not in API - only updating local status")
                                self.cursor.execute("UPDATE gift_codes SET validation_status = 'invalid' WHERE giftcode = ?", (code,))
                                await self._safe_commit(self.conn, "mark code invalid")
                            invalid_count += 1
                        elif status in ["SUCCESS", "RECEIVED", "SAME TYPE EXCHANGE", "TOO_SMALL_SPEND_MORE", "TOO_POOR_SPEND_MORE"]:
                            validated_count += 1
                        else:
                            self.logger.info("Code validation inconclusive (%s); retaining status", status)
                        
                        await asyncio.sleep(60)
                    else:
                        self.logger.error("GiftOperations cog not found!")
                        break

                except Exception as e:
                    self.logger.exception(f"Error validating code {code}: {e}")
                    await asyncio.sleep(5) # Backoff just in case if we hit an error
            
            self.logger.info(f"Validation complete: {validated_count} valid, {invalid_count} invalid")
                    
        except Exception as e:
            self.logger.exception(f"Unexpected error in validate_and_clean_giftcode_file: {e}")
