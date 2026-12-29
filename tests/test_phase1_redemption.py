"""Offline regression tests for the actual Phase 1 cog methods.

Compile selected methods from the cog AST without loading Discord, models,
or the network. SQLite files and the redemption HTTP response are synthetic.
Run: python -m unittest discover -s tests -p 'test_phase1_redemption.py' -v
"""
import ast
import asyncio
import importlib.util
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import types
import unittest
from contextlib import closing
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("phase1_helpers", ROOT / "utils/gift_redemption_v2.py")
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)

class Color:
    blue = green = orange = red = staticmethod(lambda: 0)

class FakeEmbed:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)

class FakeResponse:
    def __init__(self, status=200, msg="SUCCESS", err=None, headers=None):
        self.status_code = status
        self.body = {"msg": msg, "err_code": err}
        self.headers = headers or {}
    def json(self):
        return self.body

class FakeChannel:
    def __init__(self, gid, fail=False):
        self.guild = types.SimpleNamespace(id=gid)
        self.sent = []
        self.fail = fail
    async def send(self, **kw):
        if self.fail:
            raise RuntimeError("missing Discord permissions")
        self.sent.append(kw["embed"])
        return types.SimpleNamespace(edit=AsyncMock())

class FakeBot:
    def __init__(self):
        self.guilds = {101, 202}
        self.channels = {}
    def get_guild(self, gid):
        return types.SimpleNamespace(id=gid) if gid in self.guilds else None
    def get_channel(self, cid):
        return self.channels.get(cid)

def load_cog_methods():
    source = (ROOT / "cogs/gift_operations.py").read_text()
    parsed = ast.parse(source)
    cog = next(x for x in parsed.body if isinstance(x, ast.ClassDef) and x.name == "GiftOperations")
    names = {"get_test_fid", "get_validation_fid", "claim_giftcode_rewards_wos", "use_giftcode_for_alliance", "_process_queue_item", "clean_gift_code"}
    result = {}
    ns = dict(globals())
    ns.update(vars(helper))
    ns["discord"] = types.SimpleNamespace(Embed=FakeEmbed, Color=Color)
    ns["requests"] = types.SimpleNamespace(exceptions=types.SimpleNamespace(RequestException=RuntimeError))
    for node in cog.body:
        if getattr(node, "name", None) in names:
            mod = ast.Module(body=[node], type_ignores=[])
            exec(compile(mod, str(ROOT / "cogs/gift_operations.py"), "exec"), ns)
            result[node.name] = ns[node.name]
    return types.SimpleNamespace(**result), ns

class TestRedemption(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp.name)
        Path("db").mkdir()
        self.users = sqlite3.connect("db/users.sqlite")
        self.users.execute("CREATE TABLE users (fid INTEGER PRIMARY KEY,nickname TEXT,kid INTEGER,alliance TEXT)")
        self.users.executemany("INSERT INTO users VALUES (?,?,?,?)", [
            (10101, "A", 4534, "1"), (10102, "B", 4534, "1"), (20201, "C", 5001, "2")
        ])
        self.users.commit()
        self.alliance = sqlite3.connect("db/alliance.sqlite")
        self.alliance.executescript("CREATE TABLE alliance_list (alliance_id INTEGER PRIMARY KEY, name TEXT, discord_server_id INTEGER); CREATE TABLE alliancesettings (alliance_id INTEGER, channel_id INTEGER); INSERT INTO alliance_list VALUES (1,'Test4534',101),(2,'Other',202); INSERT INTO alliancesettings VALUES(1,NULL),(2,NULL)")
        self.alliance.commit()
        self.settings = sqlite3.connect("db/settings.sqlite")
        self.settings.executescript("CREATE TABLE botsettings (id INTEGER, global_gift_code_channel INTEGER); INSERT INTO botsettings VALUES(1,NULL); CREATE TABLE test_fid_settings (id INTEGER PRIMARY KEY,test_fid TEXT); INSERT INTO test_fid_settings VALUES(1,'999999999')")
        self.settings.commit()
        self.gifts = sqlite3.connect(":memory:")
        self.gifts.executescript("CREATE TABLE gift_codes(giftcode TEXT PRIMARY KEY,validation_status TEXT); INSERT INTO gift_codes VALUES('TEST','validated'); CREATE TABLE user_giftcodes(fid INTEGER,giftcode TEXT,status TEXT,PRIMARY KEY(fid,giftcode)); CREATE TABLE giftcodecontrol(alliance_id INTEGER,status INTEGER); INSERT INTO giftcodecontrol VALUES(1,1),(2,0);")
        methods, ns = load_cog_methods()
        self.ns = ns
        self.cog = types.SimpleNamespace(
            logger=logging.getLogger("test"), giftlog=logging.getLogger("test"),
            cursor=self.gifts.cursor(), conn=self.gifts, alliance_cursor=self.alliance.cursor(),
            settings_cursor=self.settings.cursor(), bot=FakeBot(),
            wos_api_headers={}, wos_giftcode_url="mock://test-only",
            _redemption_lock=asyncio.Lock(), _redemption_not_before=0.0,
            processing_stats={"redemption_submissions":0,"total_processing_time":0.0,"total_fids_processed":0},
            encode_data=lambda payload: dict(payload),
        )
        for name, fn in vars(methods).items():
            setattr(self.cog, name, types.MethodType(fn, self.cog))
        def insert(records):
            self.gifts.executemany("INSERT OR REPLACE INTO user_giftcodes VALUES(?,?,?)", records)
            self.gifts.commit()
        self.cog.batch_insert_user_giftcodes = insert
        self.cog.batch_update_gift_codes_validation = Mock()
        self.calls = []
        self.responses = {}
        owner = self
        class Session:
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def post(self, url, data, timeout):
                owner.calls.append(dict(data))
                return owner.responses.get(data["fid"], FakeResponse())
        ns["requests"].Session = Session
        self.sleep_patch = patch.object(asyncio, "sleep", new=AsyncMock())
        self.sleep_patch.start()

    async def asyncTearDown(self):
        self.sleep_patch.stop()
        for con in (self.users, self.settings, self.alliance, self.gifts):
            con.close()
        os.chdir(self.old_cwd)
        self.tmp.cleanup()

    async def test_4534_no_channel_still_redeems(self):
        self.assertTrue(await self.cog.use_giftcode_for_alliance(1, "TEST"))
        self.assertEqual([x["fid"] for x in self.calls], ["10101", "10102"])
        self.assertEqual({x["kid"] for x in self.calls}, {"4534"})
        self.assertEqual({x["cdk"] for x in self.calls}, {"TEST"})
        self.assertTrue(all("captcha" not in x for x in self.calls))
        self.assertTrue(all(abs(int(x["time"]) - int(time.time())) < 10 for x in self.calls))

    async def test_cross_guild_channel_never_receives_messages(self):
        self.settings.execute("UPDATE botsettings SET global_gift_code_channel=90")
        self.settings.commit()
        self.cog.bot.channels[90] = FakeChannel(202)
        self.assertTrue(await self.cog.use_giftcode_for_alliance(1, "TEST"))
        self.assertEqual(self.cog.bot.channels[90].sent, [])
        self.assertEqual(len(self.calls), 2)

    async def test_discord_post_failure_does_not_cancel_redemption(self):
        self.alliance.execute("UPDATE alliancesettings SET channel_id=91 WHERE alliance_id=1")
        self.alliance.commit()
        self.cog.bot.channels[91] = FakeChannel(101, fail=True)
        self.assertTrue(await self.cog.use_giftcode_for_alliance(1, "TEST"))
        self.assertEqual(len(self.calls), 2)

    async def test_missing_guild_stops_safely(self):
        self.cog.bot.guilds.remove(101)
        self.assertFalse(await self.cog.use_giftcode_for_alliance(1, "TEST"))
        self.assertEqual(self.calls, [])

    async def test_unknown_state_no_network_or_deletion(self):
        self.users.execute("UPDATE users SET kid=NULL WHERE fid=10101")
        self.users.commit()
        self.assertEqual(await self.cog.claim_giftcode_rewards_wos(10101,"TEST"), "NO_STATE")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.users.execute("SELECT COUNT(*) FROM users").fetchone()[0],3)

    async def test_moved_member_not_redeemed_for_old_alliance(self):
        self.users.execute("UPDATE users SET alliance='2' WHERE fid=10101")
        self.users.commit()
        self.assertEqual(await self.cog.claim_giftcode_rewards_wos(10101,"TEST",expected_alliance_id=1),"MEMBER_NOT_IN_ALLIANCE")
        self.assertEqual(self.calls, [])

    async def test_role_not_exist_twice_keeps_member(self):
        self.responses["10101"] = FakeResponse(200,"ROLE NOT EXIST",40001)
        for _ in range(2):
            self.assertEqual(await self.cog.claim_giftcode_rewards_wos(10101,"TEST"),"ROLE_NOT_EXIST")
        self.assertEqual(self.users.execute("SELECT COUNT(*) FROM users WHERE fid=10101").fetchone()[0],1)

    async def test_wrong_state_continues_other_members_and_reports_failure(self):
        self.responses["10101"] = FakeResponse(200,"USER INFO ERROR",40020)
        self.assertFalse(await self.cog.use_giftcode_for_alliance(1,"TEST"))
        self.assertEqual(len(self.calls),2)
        self.assertEqual(self.gifts.execute("SELECT validation_status FROM gift_codes WHERE giftcode='TEST'").fetchone()[0],"validated")
        self.assertEqual(self.users.execute("SELECT kid FROM users WHERE fid=10101").fetchone()[0],4534)

    async def test_success_cache_blocks_even_revalidation(self):
        self.gifts.execute("INSERT INTO user_giftcodes VALUES(10101,'TEST','TIME_ERROR')")
        self.gifts.commit()
        self.assertEqual(await self.cog.claim_giftcode_rewards_wos(10101,"TEST"),"SUCCESS")
        self.assertEqual(await self.cog.claim_giftcode_rewards_wos(10101,"TEST"),"SUCCESS")
        self.assertEqual(len(self.calls),1)
        self.assertEqual(await self.cog.claim_giftcode_rewards_wos(10101,"TEST",skip_cache=True),"SUCCESS")
        self.assertEqual(len(self.calls),1)

    async def test_rate_limit_retry_bounded(self):
        self.responses["10101"] = FakeResponse(429,headers={"Retry-After":"120"})
        self.assertFalse(await self.cog.use_giftcode_for_alliance(1,"TEST"))
        self.assertEqual(sum(x["fid"]=="10101" for x in self.calls),3)
        self.assertEqual(sum(x["fid"]=="10102" for x in self.calls),1)

    async def test_access_denied_stops_without_retry(self):
        self.responses["10101"] = FakeResponse(403)
        self.assertFalse(await self.cog.use_giftcode_for_alliance(1,"TEST"))
        self.assertEqual(len(self.calls),1)

    async def test_fill_missing_states_is_selective(self):
        self.users.execute("UPDATE users SET kid=NULL WHERE fid IN (10101,20201)")
        self.users.execute("UPDATE users SET kid=4550 WHERE fid=10102")
        self.users.commit()
        self.assertEqual(helper.fill_missing_member_states(self.users,1,4534),1)
        rows=dict(self.users.execute("SELECT fid,kid FROM users"))
        self.assertEqual(rows,{10101:4534,10102:4550,20201:None})
        self.assertEqual(helper.fill_missing_member_states(self.users,1,4534),0)
        with self.assertRaises(ValueError):
            helper.fill_missing_member_states(self.users,1,0)

    async def test_validation_only_opts_in_known_roster(self):
        self.assertEqual(await self.cog.get_validation_fid(),(10101,"alliance_member"))
        self.gifts.execute("UPDATE giftcodecontrol SET status=0")
        self.assertEqual(await self.cog.get_validation_fid(),(None,"no_enabled_alliance"))

    async def test_manual_cross_guild_queue_rejected(self):
        interaction=types.SimpleNamespace(guild_id=202,followup=types.SimpleNamespace(send=AsyncMock()))
        await self.cog._process_queue_item(dict(giftcode="TEST",source="manual",operation_type="redemption",alliance_id=1,interaction=interaction))
        self.assertEqual(self.calls, [])
        interaction.followup.send.assert_not_awaited()

    async def test_manual_failure_never_shows_success(self):
        self.responses["10101"] = FakeResponse(403)
        progress=types.SimpleNamespace(edit=AsyncMock())
        interaction=types.SimpleNamespace(guild_id=101,followup=types.SimpleNamespace(send=AsyncMock(return_value=progress)))
        await self.cog._process_queue_item(dict(giftcode="TEST",source="manual",operation_type="redemption",alliance_id=1,interaction=interaction))
        self.assertIn("Incomplete",progress.edit.call_args.kwargs["embed"].title)

    async def test_new_attempt_failure_is_persisted_without_success_cache(self):
        self.responses["10101"] = FakeResponse(200,"USER INFO ERROR",40020)
        self.assertEqual(await self.cog.claim_giftcode_rewards_wos(10101,"TEST",expected_alliance_id=1),"STATE_MISMATCH")
        self.assertEqual(self.gifts.execute("SELECT alliance_id,kid,status FROM gift_redemption_attempts WHERE fid=10101").fetchone(),(1,4534,"STATE_MISMATCH"))
        self.assertIsNone(self.gifts.execute("SELECT status FROM user_giftcodes WHERE fid=10101").fetchone())

    async def test_move_during_cooldown_rechecks_before_submit(self):
        self.cog._redemption_not_before=self.ns["time"].monotonic()+100
        async def move(*args,**kwargs):
            self.users.execute("UPDATE users SET alliance='2',kid=5001 WHERE fid=10101")
            self.users.commit()
        with patch.object(asyncio,"sleep",side_effect=move):
            result=await self.cog.claim_giftcode_rewards_wos(10101,"TEST",expected_alliance_id=1)
        self.assertEqual(result,"MEMBER_NOT_IN_ALLIANCE")
        self.assertEqual(self.calls,[])

    async def test_targeted_retry_only_retries_confirmed_current_failures(self):
        from utils.gift_dashboard import record_attempt
        self.users.execute("ALTER TABLE users ADD COLUMN furnace_lv INTEGER DEFAULT 0")
        self.users.commit()
        self.gifts.execute("ALTER TABLE gift_codes ADD COLUMN date TEXT")
        record_attempt(self.gifts,10101,"TEST",1,4534,"TIMEOUT_RETRY")
        with sqlite3.connect("db/giftcode.sqlite") as disk:
            self.gifts.backup(disk)
        self.assertTrue(await self.cog.use_giftcode_for_alliance(1,"TEST",target_mode="retry",target_fids={10101,10102},expected_guild=101))
        self.assertEqual([x["fid"] for x in self.calls],["10101"])
        self.calls.clear()
        self.assertFalse(await self.cog.use_giftcode_for_alliance(1,"TEST",target_mode="retry",target_fids={10101},expected_guild=202))
        self.assertEqual(self.calls,[])

class TestProtocol(unittest.TestCase):
    def test_known_response_codes(self):
        for msg, error, expected in [
            ("SUCCESS",None,"SUCCESS"),("RECEIVED",40008,"RECEIVED"),
            ("SAME TYPE EXCHANGE",40011,"SAME TYPE EXCHANGE"),("TIME ERROR",40007,"TIME_ERROR"),
            ("CDK NOT FOUND",40014,"CDK_NOT_FOUND"),("USED",40005,"USAGE_LIMIT"),
            ("USER INFO ERROR",40020,"STATE_MISMATCH"),("ROLE NOT EXIST",40001,"ROLE_NOT_EXIST"),
            ("TOO FREQUENT",40019,"TIMEOUT_RETRY"),("anything",9999,"UNKNOWN_API_RESPONSE"),
        ]:
            self.assertEqual(helper.classify_response(200,{"msg":msg,"err_code":error}),expected)
        self.assertEqual(helper.classify_response(403,{"msg":"SUCCESS"}),"ACCESS_DENIED")
        self.assertEqual(helper.classify_response(503,None),"TIMEOUT_RETRY")

    def test_state_validation_and_cooldown(self):
        self.assertEqual(helper.normalize_state(4534),4534)
        self.assertEqual(helper.normalize_state("4534"),4534)
        for x in (None,0,-1,"unknown",True,"4534x"):
            self.assertIsNone(helper.normalize_state(x))
        self.assertEqual(helper.retry_after_seconds("120"),120)
        self.assertEqual(helper.retry_after_seconds("Thu, 01 Jan 2026 00:02:00 GMT",datetime(2026,1,1,tzinfo=timezone.utc)),120)

if __name__ == "__main__":
    unittest.main()
