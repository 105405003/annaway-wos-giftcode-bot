"""Cold restart, actual process loss and duplicate-submission safety (offline)."""
import ast
import asyncio
import os
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from collections import deque
from test_phase3_centers import DashboardFixture
import test_phase1_redemption as phase1
from utils.durable_redemption import (QueueStore, begin_claim, finish_claim, reconcile_unknown,
                                      acquire_worker_lock, SCHEDULE, read_cooldown)
from utils.member_management_v2 import RosterError
from utils.health_monitor import HealthStore
ROOT=Path(__file__).resolve().parents[1]

def item(code="TEST",aid=1,guild=101,**kw):
    return dict(giftcode=code,source="test",operation_type="dashboard_redemption",alliance_id=aid,
                expected_guild=guild,target_mode="new",target_fids=[303,304],actor_id=7,**kw)

class DurableTests(DashboardFixture,unittest.TestCase):
    def setUp(self):
        self.setup_dashboard()
        self.queue=QueueStore()
    def tearDown(self): self.cleanup_roster()

    def test_durable_ack_and_cross_process_duplicate(self):
        first=self.queue.enqueue(item(),now=100)
        other=QueueStore()
        self.assertIsNone(other.enqueue(item(),now=101))
        self.assertTrue(other.start(first,now=101))
        self.assertIsNone(self.queue.enqueue(item(),now=102))
        self.assertEqual(other.recover(now=103),1)
        restored=QueueStore().queued()[0]
        self.assertEqual(restored["job_id"],first)
        self.assertEqual(restored["target_fids"],[303,304])
        self.assertEqual(restored["actor_id"],7)
        self.assertTrue(restored["resumed"])
        self.assertIsNone(other.enqueue(item(),now=104))
        self.assertIsNotNone(other.enqueue(item(aid=2,guild=101),now=104))

    def test_actual_subprocess_exit_keeps_success_unknown_and_unattempted(self):
        env=dict(os.environ,PYTHONPATH=str(ROOT))
        # Child process exits without finally/cleanup after committing one receipt
        # and fencing the second. Third has never been submitted.
        code="""import os,sqlite3
from utils.durable_redemption import QueueStore,begin_claim,finish_claim
q=QueueStore()
i=q.enqueue(dict(giftcode='TEST',source='test',operation_type='dashboard_redemption',alliance_id=1,expected_guild=101,target_mode='new',target_fids=[301,303,304],actor_id=7))
assert q.start(i)
with sqlite3.connect('db/giftcode.sqlite') as c:
    assert begin_claim(c,301,'TEST',1,4534) is None
    finish_claim(c,301,'TEST',1,4534,'SUCCESS')
    assert begin_claim(c,303,'TEST',1,4534) is None
    os._exit(17)
"""
        result=subprocess.run([sys.executable,"-c",code],env=env,capture_output=True,timeout=15)
        self.assertEqual(result.returncode,17,result.stderr.decode())
        self.assertEqual(self.queue.recover(),1)
        jobs=self.queue.queued()
        self.assertEqual(jobs[0]["target_fids"],[301,303,304])
        self.assertEqual(self.gifts.eligible(101,1,"TEST","recover"),[304])
        with sqlite3.connect("db/giftcode.sqlite") as c:
            self.assertEqual(begin_claim(c,301,"TEST",1,4534),"SUCCESS")
            self.assertEqual(begin_claim(c,303,"TEST",1,4534),"OUTCOME_UNKNOWN")
            self.assertIsNone(begin_claim(c,304,"TEST",1,4534))
            finish_claim(c,304,"TEST",1,4534,"SUCCESS")
        self.assertEqual(self.gifts.eligible(101,1,"TEST","recover"),[])
        health=HealthStore().observation(101,1)
        self.assertEqual(health["unknown"],1)
        self.assertEqual(health["durable"]["queued"],1)

    def test_success_and_hold_follow_fid_after_move(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            self.assertIsNone(begin_claim(c,303,"TEST",1,4534))
            finish_claim(c,303,"TEST",1,4534,"OUTCOME_UNKNOWN")
        self.store.register(101,2,303,"Moved",4531,actor=7,admin=True)
        self.assertEqual(self.gifts.overview(101,2,"TEST")["counts"]["OUTCOME_UNKNOWN"],1)
        with sqlite3.connect("db/giftcode.sqlite") as c:
            self.assertEqual(begin_claim(c,303,"TEST",2,4531),"OUTCOME_UNKNOWN")

    def test_manual_confirm_and_audit_no_http(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            begin_claim(c,303,"TEST",1,4534)
            with self.assertRaises(RosterError):
                reconcile_unknown(self.gifts,101,1,"TEST",303,7,False)
            finish_claim(c,303,"TEST",1,4534,"OUTCOME_UNKNOWN")
        with self.assertRaises(RosterError):
            reconcile_unknown(self.gifts,202,1,"TEST",303,7,False)
        self.assertEqual(reconcile_unknown(self.gifts,101,1,"TEST",303,7,False),"TIMEOUT_RETRY")
        self.assertIn(303,self.gifts.eligible(101,1,"TEST","retry"))
        with sqlite3.connect("db/giftcode.sqlite") as c:
            self.assertIsNone(begin_claim(c,303,"TEST",1,4534))
            finish_claim(c,303,"TEST",1,4534,"OUTCOME_UNKNOWN")
        self.assertEqual(reconcile_unknown(self.gifts,101,1,"TEST",303,7,True),"RECEIVED")
        self.assertNotIn(303,self.gifts.eligible(101,1,"TEST","recover"))
        with sqlite3.connect("db/giftcode.sqlite") as c:
            self.assertEqual(begin_claim(c,303,"TEST",1,4534),"RECEIVED")
            self.assertEqual(c.execute("SELECT COUNT(*) FROM annaway_claim_review").fetchone()[0],2)

    def test_legacy_success_and_history_survive_cache_clear(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            self.assertEqual(begin_claim(c,100,"TEST",1,4534),"SUCCESS")
            self.assertIsNone(begin_claim(c,303,"TEST",1,4534))
            finish_claim(c,303,"TEST",1,4534,"SUCCESS")
            c.execute("DELETE FROM user_giftcodes WHERE fid=303")
        with sqlite3.connect("db/giftcode.sqlite") as c:
            self.assertEqual(begin_claim(c,303,"TEST",2,4531),"SUCCESS")

    def test_delayed_retries_and_alert_dedup(self):
        j=self.queue.enqueue(item(),now=100)
        now=100
        for delay in (300,900,1800):
            self.assertTrue(self.queue.start(j,now=now))
            self.assertEqual(self.queue.finish(j,"incomplete",now=now),"queued")
            self.assertFalse(self.queue.start(j,now=now+delay-1))
            now+=delay
        self.assertTrue(self.queue.start(j,now=now))
        self.assertEqual(self.queue.finish(j,"incomplete",now=now),"attention")
        self.assertTrue(self.queue.claim_alert(j))
        self.assertFalse(self.queue.claim_alert(j))
        j2=self.queue.enqueue(item(),now=now)
        self.assertTrue(self.queue.start(j2,now=now))
        self.queue.finish(j2,"incomplete",now=now)
        # The next job must be terminal with the same reason for daily suppression.
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("UPDATE annaway_jobs SET state='attention' WHERE id=?",(j2,))
        self.assertFalse(self.queue.claim_alert(j2))

    def test_retry_after_cooldown_survives_new_connection(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            begin_claim(c,303,"TEST",1,4534)
            finish_claim(c,303,"TEST",1,4534,"TIMEOUT_RETRY",120)
        with sqlite3.connect("db/giftcode.sqlite") as c:
            self.assertGreater(read_cooldown(c),110)

    def test_single_worker_lock(self):
        handle=acquire_worker_lock("db/giftcode.sqlite")
        try:
            with self.assertRaises(BlockingIOError):
                acquire_worker_lock("db/giftcode.sqlite")
        finally:
            handle.close()
        handle=acquire_worker_lock("db/giftcode.sqlite");handle.close()

    def test_absolute_schedule(self):
        self.assertEqual([x.hour for x in SCHEDULE],[0,12])
        tree=ast.parse((ROOT/"cogs/gift_operations.py").read_text())
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="GiftOperations")
        loop=next(n for n in cls.body if getattr(n,"name",None)=="auto_retry_redemption_loop")
        self.assertEqual(loop.decorator_list[0].keywords[0].arg,"time")
        self.assertEqual([e.args[0].value for e in loop.decorator_list[0].keywords[0].value.elts],[0,12])

class HTTPFenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self): await phase1.TestRedemption.asyncSetUp(self)
    async def asyncTearDown(self): await phase1.TestRedemption.asyncTearDown(self)
    async def test_gateway_ambiguity_no_resend(self):
        self.responses["10101"]=phase1.FakeResponse(503)
        self.assertEqual(await self.cog.claim_giftcode_rewards_wos(10101,"TEST"),"OUTCOME_UNKNOWN")
        self.assertEqual(await self.cog.claim_giftcode_rewards_wos(10101,"TEST",skip_cache=True),"OUTCOME_UNKNOWN")
        self.assertEqual(len(self.calls),1)

    async def test_result_commit_failure_retains_sending_fence(self):
        with patch("utils.durable_redemption.finish_claim",side_effect=sqlite3.OperationalError("simulated disk error")):
            self.assertEqual(await self.cog.claim_giftcode_rewards_wos(10101,"TEST"),"OUTCOME_UNKNOWN")
        self.assertEqual(await self.cog.claim_giftcode_rewards_wos(10101,"TEST"),"OUTCOME_UNKNOWN")
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.gifts.execute("SELECT status FROM annaway_claims").fetchone()[0],"SENDING")

    async def test_cancel_after_send_fence(self):
        async def interrupted(*a,**k): raise asyncio.CancelledError()
        with patch("asyncio.to_thread",side_effect=interrupted):
            with self.assertRaises(asyncio.CancelledError):
                await self.cog.claim_giftcode_rewards_wos(10101,"TEST")
        self.assertEqual(await self.cog.claim_giftcode_rewards_wos(10101,"TEST"),"OUTCOME_UNKNOWN")
        self.assertEqual(self.calls,[])
