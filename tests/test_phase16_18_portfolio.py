"""Offline real SQLite and Discord doubles for cross-code review and alert preferences."""
import asyncio
import importlib.util
import sqlite3
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch,AsyncMock

from test_phase2_members import fake_discord,interaction,load_hub
from test_phase9_operations import OpsFixture
from test_phase11_system_monitor import MonitorFixture
from utils.portfolio_dashboard import PortfolioStore,pair_summary,technical_actions,order_issues
from utils.gift_dashboard import record_attempt
from utils.member_management_v2 import RosterError
from utils.durable_redemption import ensure_claims
from utils import monitor_preferences as prefs
from utils.system_monitor import MonitorStore,issue_records
from utils.gift_redemption_v2 import SUCCESS_STATUSES

ROOT=Path(__file__).resolve().parents[1]

class PortfolioFixture(OpsFixture):
    def setup_portfolio(self):
        self.setup_ops()
        self.portfolio=PortfolioStore(self.gifts)
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("INSERT INTO gift_codes VALUES('NEXT','2026-12-30','validated')")
            c.execute("INSERT INTO user_giftcodes VALUES(100,'NEXT','RECEIVED')")
            c.execute("INSERT INTO user_giftcodes VALUES(501,'NEXT','SUCCESS')")
            ensure_claims(c)
            c.execute("INSERT INTO annaway_claims VALUES(?,?,?,?,?,?)",(303,"NEXT",1,4531,"OUTCOME_UNKNOWN",self.now))
    def add_codes(self,n=7):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.executemany("INSERT INTO gift_codes VALUES(?,?,'validated')",[(f"CODE{i}",f"2026-12-{1+i:02}") for i in range(n)])

class PortfolioTests(PortfolioFixture,unittest.TestCase):
    def setUp(self):self.setup_portfolio()
    def tearDown(self):self.cleanup_roster()
    def test_matrix_matches_existing_single_code_classification(self):
        d=self.portfolio.collect(101)
        self.assertEqual((d["members"],d["opportunities"],d["totals"]["held"]),(7,14,4))
        self.assertEqual(d["catalogue"],{"validated":2,"pending":1,"invalid":1})
        self.assertEqual(sum(d["totals"].values()),d["opportunities"])
        self.assertEqual(d["totals"]["unknown"],1)
        self.assertEqual([x["code"] for x in d["codes"]],["NEXT","TEST"])
        for code in d["codes"]:
            stats={k:0 for k in d["totals"]}
            for a in (1,2):
                for k,v in pair_summary(self.gifts.overview(101,a,code["code"])["counts"]).items():stats[k]+=v
            self.assertEqual(stats,{k:code[k] for k in stats})
        self.assertNotIn("Anna",str(d));self.assertNotIn("Wrong state",str(d))
        self.assertNotIn("fid",str(d).lower())
    def test_state_exact_and_scope(self):
        d=self.portfolio.collect(101,{1},state=4531)
        self.assertEqual((d["members"],d["opportunities"],d["totals"]["unknown"]),(2,4,1))
        self.assertEqual([a["aid"] for a in d["rows"]],[1])
        self.assertEqual(self.portfolio.collect(101,{2})["totals"]["held"],2)
        self.assertEqual(self.portfolio.collect(101,{3})["codes"],[])
        self.assertEqual(self.portfolio.collect(202,{3})["members"],1)
        with self.assertRaises(RosterError):self.portfolio.collect(101,state=0)
    def test_pages_no_pending_invalid_or_duplicates(self):
        self.add_codes()
        a=self.portfolio.collect(101);b=self.portfolio.collect(101,code_page=99)
        self.assertEqual((a["code_page"],a["code_pages"],len(a["codes"])),(0,2,5))
        self.assertEqual((b["code_page"],len(b["codes"])),(1,4))
        self.assertFalse({r["code"] for r in a["codes"]}&{r["code"] for r in b["codes"]})
        self.assertNotIn("OLD",{r["code"] for r in a["codes"]+b["codes"]})
    def test_queue_all_codes_not_state_subset(self):
        self.enqueue(1,101,"OLD");self.enqueue(2,101,"NEXT");self.enqueue(3,202,"TEST")
        d=self.portfolio.collect(101,{1},state=4531)
        self.assertEqual(d["queue"]["counts"]["queued"],1)
        self.assertEqual(d["rows"][0]["queued"],1)
        self.assertNotIn("987654321",str(d))
    def test_priority_actions_are_evidence_not_failure(self):
        d=self.portfolio.collect(101)
        self.assertEqual(d["issues"][0]["kind"],"unknown")
        u=d["issues"][0];self.assertEqual((u["aid"],u["code"],u["reasons"]),(1,"NEXT",("OUTCOME_UNKNOWN",)))
        self.assertIn("auto_off",{r["kind"] for r in d["issues"]})
        self.assertIn("new",{r["kind"] for r in d["issues"]})
        self.assertIn("identity",{r["kind"] for r in d["issues"]})
        self.assertNotIn("OUTCOME_UNKNOWN",self.gifts.eligible(101,1,"NEXT","recover"))
        self.assertNotIn(303,self.gifts.eligible(101,1,"NEXT","recover"))
    def test_queue_age_and_runtime_signals_distinguish_delayed_jobs(self):
        a=self.enqueue(1,101,"TEST");b=self.enqueue(2,101,"NEXT")
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("UPDATE annaway_jobs SET due=? WHERE id=?",(self.now-1900,a))
            c.execute("UPDATE annaway_jobs SET state='running',updated=? WHERE id=?",(self.now-7300,b))
        d=self.portfolio.collect(101)
        runtime={"ready":True,"worker":False,"recovery":{"status":"failed"},"validation":{"status":"running"}}
        self.assertEqual({r["kind"] for r in technical_actions(d,runtime)},{"overdue","stale","schedule_recovery"})
        runtime["ready"]=None
        self.assertEqual([r["kind"] for r in technical_actions(d,runtime)],["stale"])
        self.assertEqual(order_issues(d["issues"]+technical_actions(d,runtime))[0]["kind"],"unknown")
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("UPDATE annaway_jobs SET due=? WHERE id=?",(self.now+1900,a))
        runtime["ready"]=True
        self.assertNotIn("overdue",{r["kind"] for r in technical_actions(self.portfolio.collect(101),runtime)})
    def test_empty_unknown_queue_and_no_codes(self):
        with sqlite3.connect("db/users.sqlite") as c:c.execute("DELETE FROM users WHERE alliance='2'")
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("UPDATE gift_codes SET validation_status='invalid'")
            c.execute("DROP TABLE annaway_jobs")
        d=self.portfolio.collect(101,{2})
        self.assertEqual((d["members"],d["opportunities"],d["empty"]),(0,0,1))
        self.assertEqual(d["codes"],[])
        self.assertEqual([r["kind"] for r in d["issues"]],["queue_unavailable"])
    def test_large_fixture_14_alliances_1400_members(self):
        # Replace fixture roster with a synthetic load, not production data.
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.execute("DELETE FROM alliance_list")
            c.executemany("INSERT INTO alliance_list VALUES(?,?,101)",[(a,f"Alliance{a}") for a in range(1,15)])
        with sqlite3.connect("db/users.sqlite") as c:
            c.execute("DELETE FROM users")
            c.executemany("INSERT INTO users(fid,nickname,furnace_lv,kid,alliance) VALUES(?,?,35,4534,?)",
                [(a*1000+i,"Member",str(a)) for a in range(1,15) for i in range(100)])
        self.add_codes(7)
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("DELETE FROM user_giftcodes")
            c.executemany("INSERT INTO user_giftcodes VALUES(?,?,'SUCCESS')",
                [(a*1000+i,code) for a in range(1,15) for i in range(100) for code in ("TEST","NEXT","CODE6","CODE5","CODE4")])
        d=self.portfolio.collect(101)
        self.assertEqual((d["members"],len(d["rows"]),d["opportunities"],d["totals"]["held"]),(1400,14,7000,7000))
        self.assertEqual(d["empty"],0)
    def test_readonly_and_binding_recheck(self):
        before={p.name:p.read_bytes() for p in Path("db").glob("*.sqlite")}
        self.portfolio.collect(101);self.portfolio.collect(101,{1},state=4534)
        self.assertEqual(before,{p.name:p.read_bytes() for p in Path("db").glob("*.sqlite")})
        original=self.store.alliances_for
        # Queue uses alliances_for once, then final current scope revalidation.
        with patch.object(self.gifts.roster,"alliances_for",side_effect=[original(101),original(101,{1})]):
            with self.assertRaisesRegex(RosterError,"範圍"):self.portfolio.collect(101)

class PortfolioUI(PortfolioFixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_portfolio();self.hub=load_hub();self.d=fake_discord()
        def load(name,modules):
            spec=importlib.util.spec_from_file_location("cogs."+name,ROOT/"cogs"/(name+".py"))
            obj=importlib.util.module_from_spec(spec)
            with patch.dict(sys.modules,modules):spec.loader.exec_module(obj)
            return obj
        common={"discord":self.d,"utils.permissions":types.SimpleNamespace(has_admin_role=lambda u:u.role=="admin"),"cogs.member_hub":self.hub}
        self.gift=load("gift_hub",common)
        self.ui=load("portfolio_hub",common|{"cogs.gift_hub":self.gift})
        self.ui.STORE=self.portfolio
        self.cog=types.SimpleNamespace(add_to_validation_queue=AsyncMock())
        self.session=self.ui.PortfolioSession(self.cog,self.i())
    async def asyncTearDown(self):self.cleanup_roster()
    def i(self,uid=8,role="admin",guild=101):return interaction(uid=uid,guild=guild,role=role,is_component=False)
    async def test_tabs_language_privacy_and_stale(self):
        i=self.i();await self.session.show(i)
        self.assertTrue(i.last["ephemeral"])
        self.assertIn("4/14",str(i.last["embed"].fields))
        v=i.last["view"]
        j=self.i();await v.action(j,"language")
        self.assertEqual(j.last["embed"].title,"Alliance operations")
        self.assertIn("member-code pairs",str(j.last["embed"].fields))
        self.assertFalse(await v.interaction_check(self.i()))
        k=self.i();await j.last["view"].action(k,"alliances")
        self.assertIn("KOR",str(k.last["embed"].fields));self.assertTrue(k.last["ephemeral"])
        self.assertFalse(await k.last["view"].interaction_check(self.i(uid=7)))
        self.assertFalse(await k.last["view"].interaction_check(self.i(guild=202)))
        self.cog.add_to_validation_queue.assert_not_awaited()
    async def test_review_filter_and_targeted_detail(self):
        i=self.i();await self.session.show(i)
        j=self.i();await i.last["view"].action(j,"review")
        v=j.last["view"]
        k=self.i();await v.action(k,"filter","filter:1")
        self.assertIn("送出結果不明",str(k.last["embed"].fields))
        self.assertNotIn("一般待辦",str([f["name"] for f in k.last["embed"].fields]))
        vv=k.last["view"];token=next(t for t,r in vv.values.items() if t.startswith("issue:") and r["kind"]=="unknown")
        x=self.i();await vv.action(x,"issue",token)
        self.assertIn("NEXT",x.last["embed"].title)
        self.assertIn("禁止自動重送",str(x.last["embed"].fields))
        self.assertIn("303",str(x.last["embed"].fields))
        self.assertTrue(x.last["ephemeral"])
        self.cog.add_to_validation_queue.assert_not_awaited()
    async def test_review_menu_same_alliance_same_reason_distinguishes_codes(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("INSERT INTO annaway_claims VALUES(?,?,?,?,?,?)",(303,"TEST",1,4531,"OUTCOME_UNKNOWN",self.now))
        before={p.name:p.read_bytes() for p in Path("db").glob("*.sqlite")}
        for lang,code in (("zh","NEXT"),("en","TEST")):
            s=self.ui.PortfolioSession(self.cog,self.i());s.tab="review";s.filter="critical";s.lang=lang
            i=self.i();await s.show(i)
            v=i.last["view"];menu=next(x for x in v.children if x.custom_id==self.ui.PREFIX+"issue")
            self.assertEqual(len(menu.options),2)
            self.assertEqual(len({o.label for o in menu.options}),2)
            for n,o in enumerate(menu.options,1):
                target=v.values[o.value]
                self.assertEqual(o.label,f"{n}. {target['code']} · KOR")
                self.assertIn("送出結果不明" if lang=="zh" else "Outcome unknown",o.description)
                self.assertTrue(any(f["name"].startswith(o.label+" · ") for f in i.last["embed"].fields))
                self.assertEqual(target["kind"],"unknown")
            self.assertTrue(i.last["ephemeral"])
            self.assertFalse(await v.interaction_check(self.i(uid=7)))
            self.assertFalse(await v.interaction_check(self.i(guild=202)))
            menu.values=[next(o.value for o in menu.options if v.values[o.value]["code"]==code)]
            j=self.i();await menu.callback(j)
            self.assertIn(code,j.last["embed"].title)
            self.assertIn("禁止自動重送",str(j.last["embed"].fields))
            self.assertTrue(j.last["ephemeral"])
            self.assertFalse(await v.interaction_check(self.i()))
        self.assertEqual(before,{p.name:p.read_bytes() for p in Path("db").glob("*.sqlite")})
        self.cog.add_to_validation_queue.assert_not_awaited()

    async def test_review_menu_long_codes_system_scope_and_component_limits(self):
        codes=["A"*60+"FIRST","A"*60+"SECOND"]
        with sqlite3.connect("db/giftcode.sqlite") as c:
            for code in codes:
                c.execute("INSERT INTO gift_codes VALUES(?,?,'validated')",(code,"2026-12-31"))
                c.execute("INSERT INTO annaway_claims VALUES(?,?,?,?,?,?)",(303,code,1,4531,"OUTCOME_UNKNOWN",self.now))
            c.execute("DROP TABLE annaway_jobs")
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.execute("UPDATE alliance_list SET name=? WHERE alliance_id=1",("長聯盟名"*40,))
        for lang in ("zh","en"):
            s=self.ui.PortfolioSession(self.cog,self.i());s.tab="review";s.filter="critical";s.lang=lang
            i=self.i();await s.show(i)
            v=i.last["view"];v.validate()
            menu=next(x for x in v.children if x.custom_id==self.ui.PREFIX+"issue")
            self.assertLessEqual(len(menu.options),5)
            self.assertEqual(len({o.label for o in menu.options}),len(menu.options))
            for n,o in enumerate(menu.options,1):
                t=v.values[o.value]
                self.assertTrue(o.label.startswith(f"{n}. "))
                for value in (o.label,o.description,o.value):
                    self.assertTrue(0<len(value)<=100)
                self.assertTrue(any(f["name"].startswith(o.label+" · ") for f in i.last["embed"].fields))
                if t["code"] in codes:
                    self.assertIn("…",o.label)
                    self.assertIn(t["code"][-10:],o.label)
                if t["kind"]=="queue_unavailable":
                    self.assertIn("系統" if lang=="zh" else "System",o.label)
                    self.assertNotIn("None",o.label)
            self.assertEqual({v.values[o.value]["code"] for o in menu.options if v.values[o.value]["code"] in codes},set(codes))
        self.cog.add_to_validation_queue.assert_not_awaited()

    async def test_deleted_code_stale_selection_cannot_silently_switch(self):
        i=self.i();await self.session.show(i)
        v=i.last["view"];token=next(t for t,value in v.values.items() if t.startswith("code:") and value=="NEXT")
        with sqlite3.connect("db/giftcode.sqlite") as c:c.execute("DELETE FROM gift_codes WHERE giftcode='NEXT'")
        j=self.i();await v.action(j,"code",token)
        self.assertIn("已不存在",j.last["content"])
        self.cog.add_to_validation_queue.assert_not_awaited()
    async def test_revoked_permission_and_state_modal(self):
        i=self.i(uid=7,role="manager");s=self.ui.PortfolioSession(self.cog,i);await s.show(i)
        j=self.i(uid=7,role="manager");await i.last["view"].action(j,"state")
        j.modal.state.value="#4534"
        k=self.i(uid=7,role="manager");await j.modal.on_submit(k)
        self.assertEqual(s.state,4534);self.assertIn("#4534",k.last["embed"].description)
        with sqlite3.connect("db/settings.sqlite") as c:c.execute("INSERT INTO adminserver VALUES(7,2)")
        r=self.i(uid=7,role="manager");await k.last["view"].action(r,"alliances")
        self.assertNotIn("KOR",str(r.last["embed"].fields))
        self.assertIn("ICE",str(r.last["embed"].fields))

class PreferencesTests(MonitorFixture,unittest.TestCase):
    def setUp(self):self.setup_monitor()
    def tearDown(self):self.cleanup_roster()
    def test_defaults_and_persistence_without_enabling(self):
        self.assertEqual(self.monitor.alert_preferences(101),prefs.DEFAULT)
        self.assertTrue(self.monitor.configure_preferences(101,"en","critical",prefs.DEFAULT))
        new=MonitorStore(self.gifts)
        self.assertEqual(new.alert_preferences(101),prefs.Preferences("en","critical",1))
        self.assertEqual(new.alert_preferences(202),prefs.DEFAULT)
        self.assertIsNone(new.alert_channel(101))
        self.assertFalse(new.configure_preferences(101,"zh","all",prefs.DEFAULT))
        self.assertEqual(new.alert_preferences(101).revision,1)
        with self.assertRaises(ValueError):new.configure_preferences(101,"other","all")
    def test_reservation_rejects_stale_and_preserves_global_throttle(self):
        self.monitor.configure_alert(101,11);old=self.monitor.alert_preferences(101)
        self.monitor.configure_preferences(101,"en","all",old);current=self.monitor.alert_preferences(101)
        self.assertFalse(self.monitor.reserve_alert(101,11,1000,expected_preferences=old))
        self.assertTrue(self.monitor.reserve_alert(101,11,1000,expected_preferences=current))
        self.monitor.configure_preferences(101,"zh","critical",current)
        self.monitor.configure_alert(101,None);self.monitor.configure_alert(101,10)
        self.assertFalse(self.monitor.reserve_alert(101,10,1001,expected_preferences=self.monitor.alert_preferences(101)))
        self.assertTrue(self.monitor.reserve_alert(101,10,22600,expected_preferences=self.monitor.alert_preferences(101)))
    def test_critical_level_keeps_uncertain_and_suppresses_review_signals(self):
        rows=[{"kind":"unknown","count":1},{"kind":"sources","count":1},{"kind":"api_errors","count":2},{"kind":"validation","count":1}]
        critical=prefs.filtered(rows,prefs.Preferences("en","critical",1))
        self.assertEqual([r["kind"] for r in critical],["unknown","validation"])
        self.assertIn("do not automatically resend",prefs.message(critical[0],"en"))
        self.assertIn("禁止自動重送",prefs.message(critical[0],"zh"))
        self.assertEqual(prefs.filtered(rows,prefs.DEFAULT),rows)
    def test_readonly_preferences_do_not_materialize_default(self):
        before=Path("db/giftcode.sqlite").read_bytes();self.monitor.alert_preferences(101)
        self.assertEqual(before,Path("db/giftcode.sqlite").read_bytes())

class PreferencesUI(MonitorFixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_monitor();self.hub=load_hub();d=fake_discord()
        spec=importlib.util.spec_from_file_location("cogs.system_monitor_hub",ROOT/"cogs/system_monitor_hub.py")
        self.ui=importlib.util.module_from_spec(spec)
        async def respond(i,embed,view,private=False):i.last={"embed":embed,"view":view,"private":private}
        with patch.dict(sys.modules,{"discord":d,"cogs.member_hub":self.hub,"cogs.gift_hub":types.SimpleNamespace(respond=respond,full_admin=lambda i:i.user.role=="admin")}):
            spec.loader.exec_module(self.ui)
        self.ui.STORE=self.monitor
    async def asyncTearDown(self):self.cleanup_roster()
    def i(self,role="admin",uid=7):
        o=interaction(role=role,uid=uid,is_component=False);o.channel=self.bot.channels[11];return o
    async def test_admin_preferences_stale_and_manager_block(self):
        i=self.i();s=self.ui.MonitorSession(self.cog,i);s.tab="alerts";await s.show(i)
        self.assertTrue(i.last["private"]);old=i.last["view"]
        j=self.i();await old.action(j,"alert_language")
        self.assertEqual(self.monitor.alert_preferences(101).language,"en")
        self.assertIsNone(self.monitor.alert_channel(101))
        k=self.i();await old.action(k,"alert_level")
        self.assertIn("已被更新",k.last["content"])
        r=self.i();await j.last["view"].action(r,"alert_level")
        self.assertEqual(self.monitor.alert_preferences(101).level,"critical")
        manager=self.i(role="manager")
        await r.last["view"].action(manager,"alert_language")
        self.assertEqual(self.monitor.alert_preferences(101).language,"en")
    async def test_critical_english_delivery_and_no_duplicate(self):
        self.monitor.configure_alert(101,11)
        self.monitor.configure_preferences(101,"en","critical")
        self.claim(301,1,4534,"ACCESS_DENIED") # review only
        await self.ui.send_alerts(self.cog)
        ch=self.bot.channels[11];ch.send.assert_not_awaited()
        self.claim(100,1,4534,"OUTCOME_UNKNOWN")
        await self.ui.send_alerts(self.cog)
        await self.ui.send_alerts(self.cog)
        self.assertEqual(ch.send.await_count,1)
        msg=ch.send.call_args.kwargs["embed"]
        self.assertEqual(msg.title,"Annaway | System alert")
        self.assertIn("unknown redemption outcomes",msg.description)
        self.assertNotIn("API access",msg.description)
        self.assertNotIn("TEST",msg.description)
    async def test_prefs_only_no_alert_without_optin(self):
        self.monitor.configure_preferences(101,"en","all")
        self.claim(100,1,4534,"OUTCOME_UNKNOWN")
        await self.ui.send_alerts(self.cog)
        self.bot.channels[11].send.assert_not_awaited()

if __name__=="__main__":unittest.main()
