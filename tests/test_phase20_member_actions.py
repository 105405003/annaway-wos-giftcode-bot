"""Writes and cancellations in private member workflows launched from /operations."""
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace

from test_phase2_members import interaction
import test_phase20_home_ui as home
import test_phase20_navigation as navigation


class MemberActions(home.MonitorFixture, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = home.HomeUI.asyncSetUp
    open = home.HomeUI.open
    click = home.HomeUI.click
    item = home.HomeUI.item
    choose = navigation.NavigationTests.choose

    def members(self, aid=1):
        return {row["fid"]: row for row in self.store.members(101, aid)[1]}

    async def select_member(self, fid):
        teams = await self.click(await self.open(), "members")
        roster = await self.choose(teams, "alliance", "1")
        return await self.choose(roster, "member", str(fid))

    async def player_request(self):
        reviews = await self.click(await self.open(), "task", "players")
        rid = self.players.requests(101, 44)[0]["id"]
        return await self.choose(reviews, "select", str(rid))

    async def form(self, panel, action, **fields):
        i = interaction()
        self.assertTrue(await panel["view"].interaction_check(i))
        btn = self.item(panel, action)
        self.assertFalse(btn.disabled)
        await btn.callback(i)
        for key, value in fields.items():
            getattr(i.modal, key).value = value
        return i.modal

    async def submit(self, form, role="manager"):
        i = interaction(role=role)
        await form.on_submit(i)
        self.assertTrue(i.last["ephemeral"])
        return i.last

    def restrict(self, aid):
        with sqlite3.connect("db/settings.sqlite") as db:
            db.execute("INSERT INTO adminserver VALUES(7,?)", (aid,))

    def revoke_during_defer(self, aid):
        i = interaction()
        i.message = SimpleNamespace(flags=SimpleNamespace(ephemeral=True))

        async def defer(**kwargs):
            i.response.done = True
            self.restrict(aid)
        i.response.defer = defer
        return i

    async def test_identity_verify_deny_wrong_fid_then_approve_unlink(self):
        selected = await self.player_request()
        wrong = await self.submit(await self.form(selected, "approve", confirm="111"))
        self.assertIn("不符", wrong["content"])
        self.assertNotIn(900, self.members())
        form = await self.form(selected, "approve", confirm="900")
        result = await self.submit(form)
        self.assertIn("已核准", result["embed"].description)
        self.assertEqual(self.players.links(101, 44)[0]["fid"], 900)
        self.assertEqual(self.members()[900]["nickname"], "Private player")
        self.assertNotIn("embed", await self.submit(form))  # old modal cannot submit twice
        linked = await self.click(result, "tab_links")
        selected = await self.choose(linked, "select", "900")
        done = await self.submit(await self.form(selected, "admin_unlink", confirm="900"))
        self.assertFalse(self.players.links(101, 44))
        self.assertIn(900, self.members())
        refreshed = await self.click(done, "resume")
        self.assertNotIn("players", refreshed["view"].values.values())
        self.assertIn("**8**", refreshed["embed"].description)

    async def test_reject_player_review_retains_roster_and_removes_home_task(self):
        before = self.members()
        confirm = await self.click(await self.player_request(), "reject")
        self.assertEqual(self.players.requests(101, 44)[0]["status"], "pending")
        rejected = await self.click(confirm, "confirm_reject")
        self.assertEqual(self.players.requests(101, 44)[0]["status"], "rejected")
        self.assertEqual(self.members(), before)
        refreshed = await self.click(rejected, "resume")
        self.assertNotIn("players", refreshed["view"].values.values())
        self.assertIn("moves", refreshed["view"].values.values())

    async def test_role_loss_then_navigation_invalidates_player_approval(self):
        selected = await self.player_request()
        form = await self.form(selected, "approve", confirm="900")
        self.assertNotIn("embed", await self.submit(form, role="ordinary"))
        await self.click(selected, "resume")
        self.assertNotIn("embed", await self.submit(form))
        self.assertEqual(self.players.requests(101, 44)[0]["status"], "pending")
        self.assertNotIn(900, self.members())

    async def test_revoked_during_rejection_does_not_change_identity_request(self):
        selected = await self.player_request()
        i = self.revoke_during_defer(2)
        await self.item(selected, "reject").callback(i)
        self.assertEqual(self.players.requests(101, 44)[0]["status"], "pending")
        i.edit_original_response.assert_not_awaited()
        i.followup.send.assert_awaited_once()
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])

    async def test_revoked_during_member_refresh_releases_no_roster(self):
        selected = await self.select_member(100)
        i = self.revoke_during_defer(2)
        await self.item(selected, "refresh").callback(i)
        i.edit_original_response.assert_not_awaited()
        i.followup.send.assert_awaited_once()
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
        self.assertNotIn("Anna", str(i.followup.send.await_args))

    async def test_real_member_edit_clears_missing_list_and_home_task(self):
        listing = await self.click(await self.open(), "task", "missing")
        roster = await self.click(listing, "target", (1, None))
        selected = await self.choose(roster, "member", "101")
        done = await self.submit(await self.form(selected, "edit", name="Snow", state="4534"))
        self.assertEqual(self.members()[101]["kid"], 4534)
        self.assertIn("已更新", done["embed"].description)
        self.assertIsNone(done["view"].session.selected)
        listing = await self.click(done, "resume")
        self.assertIn("沒有待處理", listing["embed"].description)
        dashboard = await self.click(listing, "home")
        self.assertNotIn("missing", dashboard["view"].values.values())

    async def test_add_member_and_remove_only_after_exact_fid(self):
        roster = await self.choose(await self.click(await self.open(), "members"), "alliance", "1")
        added = await self.submit(await self.form(roster, "add", fid="888", name="New player", state="4534"))
        self.assertEqual(added["view"].session.selected, 888)
        wrong = await self.submit(await self.form(added, "remove", confirm="100"))
        self.assertIn("不符", wrong["content"])
        self.assertIn(888, self.members())
        done = await self.submit(await self.form(added, "remove", confirm="888"))
        self.assertNotIn(888, self.members())
        self.assertIn(100, self.members())
        self.assertIn("**7**", (await self.click(done, "resume"))["embed"].description)

    async def test_member_edit_blocked_when_access_changes_before_submission(self):
        selected = await self.select_member(100)
        form = await self.form(selected, "edit", name="Forbidden", state="5000")
        self.restrict(2)
        self.assertNotIn("embed", await self.submit(form))
        self.assertEqual(self.members()[100]["nickname"], "Anna")

    async def test_manual_transfer_cancel_late_click_then_confirm_keep_history(self):
        history = Path("db/giftcode.sqlite").read_bytes()
        selected = await self.select_member(100)
        transfer = await self.click(selected, "transfer")
        target = await self.choose(transfer, "target", "2")
        late = self.item(target, "confirm")
        cancelled = await self.click(target, "cancel")
        await late.callback(interaction())
        self.assertIn(100, self.members())
        transfer = await self.click(cancelled, "transfer")
        target = await self.choose(transfer, "target", "2")
        done = await self.click(target, "confirm")
        self.assertNotIn(100, self.members())
        self.assertEqual(self.members(2)[100]["kid"], 4534)
        self.assertEqual(Path("db/giftcode.sqlite").read_bytes(), history)
        dashboard = await self.click(done, "resume")
        self.assertNotIn("moves", dashboard["view"].values.values())

    async def test_manual_transfer_stale_confirmation_cannot_move_to_new_target(self):
        with sqlite3.connect("db/alliance.sqlite") as db:
            db.execute("INSERT INTO alliance_list VALUES(4,'NEW',101)")
        transfer = await self.click(await self.select_member(100), "transfer")
        first = await self.choose(transfer, "target", "2")
        late = self.item(first, "confirm")
        second = await self.choose(first, "target", "4")
        await late.callback(interaction())
        self.assertIn(100, self.members())
        await self.click(second, "confirm")
        self.assertIn(100, self.members(4))

    async def test_transfer_cannot_finish_after_target_access_revoked(self):
        transfer = await self.click(await self.select_member(100), "transfer")
        target = await self.choose(transfer, "target", "2")
        self.restrict(1)
        denied = await self.click(target, "confirm")
        self.assertNotIn("embed", denied)
        self.assertIn(100, self.members())
        self.assertNotIn(100, self.members(2))

    async def test_approve_transfer_updates_both_teams_and_review_count(self):
        reviews = await self.click(await self.open(), "task", "moves")
        rid = self.store.pending_requests(101)[0]["id"]
        selected = await self.choose(reviews, "request", str(rid))
        done = await self.click(selected, "approve")
        self.assertNotIn(100, self.members())
        self.assertEqual(self.members(2)[100]["nickname"], "Transfer name")
        self.assertFalse(self.store.pending_requests(101))
        dashboard = await self.click(done, "resume")
        self.assertNotIn("moves", dashboard["view"].values.values())
        self.assertIn("players", dashboard["view"].values.values())

    async def test_stale_approval_cannot_approve_another_transfer_request(self):
        self.store.register(101, 2, 301, "Second move", 4534, actor=51)
        reviews = await self.click(await self.open(), "task", "moves")
        a, b = self.store.pending_requests(101)
        first = await self.choose(reviews, "request", str(a["id"]))
        late = self.item(first, "approve")
        second = await self.choose(first, "request", str(b["id"]))
        await late.callback(interaction())
        self.assertEqual(self.store.pending_requests(101), [a, b])
        await self.click(second, "reject")
        self.assertEqual(self.store.pending_requests(101), [a])
        self.assertIn(301, self.members())
