"""Scoped cross-alliance search through real callbacks and local SQLite."""
import sqlite3
import unittest

from test_phase2_members import interaction
import test_phase20_home_ui as home
import test_phase20_navigation as nav


class Directory(home.MonitorFixture, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = home.HomeUI.asyncSetUp
    open = home.HomeUI.open
    item = home.HomeUI.item
    click = home.HomeUI.click
    modal = nav.NavigationTests.modal
    choose = nav.NavigationTests.choose
    check_limits = nav.NavigationTests.check_limits

    async def search(self, query, panel=None):
        panel = panel or await self.click(await self.open(), "members")
        return await self.modal(panel, "find", "query", query)

    async def test_exact_id_first_duplicate_names_scoped_no_writes(self):
        self.store.add(101, 2, 1001, "Anna", 4534)
        before = home.HomeUI.database_bytes()
        found = await self.search("100")
        opts = self.item(found, "match").options
        self.assertEqual(found["view"].matches[opts[0].value], (1, 100))
        self.assertNotIn("1001", opts[0].description)
        names = await self.search("  aNNa  ", found)
        self.assertEqual(set(names["view"].matches.values()), {(1, 100), (2, 1001)})
        self.assertIn("KOR", str(names["embed"].fields))
        self.assertIn("ICE", str(names["embed"].fields))
        empty = await self.search("#5001", names)
        self.assertFalse(empty["view"].matches)
        self.assertIn("找不到", empty["embed"].description)
        self.assertNotIn("Other", str(empty["embed"].fields))
        self.assertEqual(before, home.HomeUI.database_bytes())
        for p in (found, names, empty):
            self.check_limits(p)
            self.assertTrue(p["ephemeral"])

    async def test_deep_result_and_return_preserve_page(self):
        for k in range(19):
            self.store.add(101, 2, 5000+k, f"Needle{k:02}", 4534)
        first = await self.search("Needle")
        second = await self.click(first, "dnext")
        key = self.item(second, "match").options[0].value
        selected = await self.choose(second, "match", key)
        session = selected["view"].session
        self.assertEqual((session.aid, session.page, session.selected), (2, 1, 5008))
        self.assertTrue(self.item(selected, "member").options[0].default)
        self.assertFalse(await second["view"].interaction_check(interaction()))
        restored = await self.click(selected, "results")
        self.assertEqual(restored["embed"].fields, second["embed"].fields)
        self.assertEqual((await self.click(restored, "dprev"))["embed"].fields, first["embed"].fields)
        self.check_limits(selected)
        self.check_limits(restored)

    async def test_revoked_result_shows_only_remaining_scope(self):
        found = await self.search("anna")
        key = self.item(found, "match").options[0].value
        with sqlite3.connect("db/settings.sqlite") as db:
            db.execute("INSERT INTO adminserver VALUES(7,2)")
        refreshed = await self.choose(found, "match", key)
        self.assertFalse(refreshed["view"].matches)
        self.assertNotIn("KOR", str(refreshed["embed"].fields))
        self.assertNotIn("Anna", str(refreshed["embed"].fields))
        self.assertIsNone(refreshed["view"].session.selected)

    async def test_transferred_after_search_does_not_auto_open(self):
        found = await self.search("anna")
        key = self.item(found, "match").options[0].value
        self.store.transfer(101, 1, 2, 100)
        refreshed = await self.choose(found, "match", key)
        self.assertIsNone(refreshed["view"].session.selected)
        self.assertIn("已變更", refreshed["embed"].description)
        self.assertEqual(list(refreshed["view"].matches.values()), [(2, 100)])
        denied = interaction()
        await refreshed["view"].action(denied, "match", key)
        self.assertIn("最新搜尋結果", denied.last["content"])
        self.assertTrue(denied.last["ephemeral"])

    async def test_english_state_search_edit_and_exit(self):
        en = await self.click(await self.open(), "language")
        members = await self.click(en, "members")
        found = await self.search("#4534", members)
        self.assertIn("Find a member", found["embed"].title)
        self.assertIn((1, 100), found["view"].matches.values())
        self.assertNotIn((1, 303), found["view"].matches.values())
        empty = await self.search("Nobody", found)
        self.assertIn("No matches", empty["embed"].description)
        teams = await self.click(empty, "switch")
        self.assertEqual(teams["view"].session.directory, "")
        self.assertEqual((await self.click(teams, "resume"))["embed"].title, "Operations home")

    async def test_renamed_member_follows_sort_order(self):
        for k in range(15):
            self.store.add(101, 2, 6000+k, f"Test{k:02}", 4534)
        teams = await self.click(await self.open(), "members")
        roster = await self.choose(teams, "alliance", "2")
        picked = await self.choose(roster, "member", "6000")
        changed = await self.modal(picked, "edit", "name", "Zebra")
        self.assertEqual(changed["view"].session.page, 1)
        self.assertEqual(changed["view"].session.selected, 6000)
        self.assertTrue(self.item(changed, "member").options[-1].default)

    async def test_search_scope_rechecked_on_submit_and_restriction(self):
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.execute("INSERT INTO alliance_list VALUES(4,'OTHER MANAGED TEAM',101)")
        self.store.add(101, 2, 777, "Anna", 4534)
        teams = await self.click(await self.open(), "members")
        i = interaction()
        await self.item(teams, "find").callback(i)
        i.modal.query.value = "Anna"
        with sqlite3.connect("db/settings.sqlite") as c:
            c.executemany("INSERT INTO adminserver VALUES(7,?)", [(2,), (4,)])
        blocked = interaction(uid=31)
        await i.modal.on_submit(blocked)
        self.assertNotIn("embed", blocked.last)
        self.assertTrue(blocked.last["ephemeral"])
        done = interaction()
        await i.modal.on_submit(done)
        self.assertEqual(list(done.last["view"].matches.values()), [(2, 777)])
        self.assertNotIn("KOR", str(done.last["embed"].fields))
        self.check_limits(done.last)

    async def test_blank_or_stale_form_cannot_replace_current_results(self):
        teams = await self.click(await self.open(), "members")
        bad = await self.modal(teams, "find", "query", "   ")
        self.assertIn("請輸入", bad["content"])
        i = interaction()
        await self.item(teams, "find").callback(i)
        i.modal.query.value = "Anna"
        found = await self.search("Snow", teams)
        stale = interaction()
        await i.modal.on_submit(stale)
        self.assertIn("已更新", stale.last["content"])
        self.assertEqual(found["view"].session.directory, "Snow")
        self.assertEqual(list(found["view"].matches.values()), [(1, 101)])

    async def test_failed_member_render_cannot_retarget_actions_or_forms(self):
        import sys
        from unittest.mock import patch

        found = await self.search("Anna")
        panel = await self.choose(found, "match", self.item(found,"match").options[0].value)
        self.assertEqual(panel["view"].session.selected,100)
        before = home.HomeUI.database_bytes()
        forms = {}
        for action in ("edit", "remove", "add"):
            i = interaction()
            await self.item(panel,action).callback(i)
            forms[action] = i.modal
        forms["edit"].name.value = "Wrong target"
        forms["remove"].confirm.value = "100"
        forms["add"].fid.value = "901"
        forms["add"].name.value = "Unconfirmed"
        forms["add"].state.value = "4534"
        with patch.object(sys.modules["cogs.member_hub"], "render_private", side_effect=RuntimeError("reply failed")):
            with self.assertRaises(RuntimeError):
                await self.choose(panel,"member","101")
        self.assertEqual(panel["view"].session.selected,101)
        for action in ("edit","remove","transfer","add"):
            denied = await self.click(panel,action)
            self.assertIn("選取已變更",denied["content"])
            self.assertTrue(denied["ephemeral"])
        for form in forms.values():
            denied = interaction()
            await form.on_submit(denied)
            self.assertIn("選取已變更",denied.last["content"])
        self.assertEqual(home.HomeUI.database_bytes(),before)
        current = await self.click(panel,"refresh")
        self.assertEqual([o.value for o in self.item(current,"member").options if o.default],["101"])
        latest = interaction()
        await self.item(current,"edit").callback(latest)
        self.assertEqual(latest.modal.member["fid"],101)

    async def test_transfer_destination_and_confirmation_recheck_original_fid(self):
        found = await self.search("Anna")
        panel = await self.choose(found,"match",self.item(found,"match").options[0].value)
        transfer = await self.click(panel,"transfer")
        session = transfer["view"].session
        session.selected = 101
        blocked = await self.choose(transfer,"target","2")
        self.assertIn("選取已變更",blocked["content"])
        session.selected = 100
        confirm = await self.choose(transfer,"target","2")
        session.selected = 101
        before = home.HomeUI.database_bytes()
        blocked = await self.click(confirm,"confirm")
        self.assertIn("選取已變更",blocked["content"])
        self.assertEqual(home.HomeUI.database_bytes(),before)
