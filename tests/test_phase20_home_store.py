"""Operations home coverage with isolated SQLite databases and no Discord calls."""
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

from test_phase9_operations import OpsFixture
from utils.durable_redemption import ensure_claims
from utils.member_management_v2 import RosterError
from utils.operations_home import OperationsHomeStore
from utils.player_portal import PlayerStore, REQUEST_TTL
from utils.system_monitor import MonitorStore


class HomeStoreTests(OpsFixture, unittest.TestCase):
    def setUp(self):
        self.setup_ops()
        self.addCleanup(self.cleanup_roster)
        self.players = PlayerStore(self.store)
        self.players.ensure()
        with sqlite3.connect("db/giftcode.sqlite") as c:
            ensure_claims(c)
        self.home = OperationsHomeStore(self.gifts)

    def test_reviews_separate_expired_cross_guild_and_duplicate_sides(self):
        self.players.submit(101, 1, 777, 100, "Private name", 4534)
        self.players.submit(101, 2, 778, 501, "Private name", 4534)
        self.players.submit(202, 3, 779, 200, "Other name", 5001)
        self.players.submit(101, 1, 780, 301, "Expired", 4534, now=self.now - REQUEST_TTL)
        self.store.register(101, 2, 100, "Private move", 4534, actor=12)
        data = self.home.collect(101)
        self.assertEqual((data["scope"], data["members"]), ({1, 2}, 7))
        self.assertEqual((data["players"], data["moves"]), (2, 1))
        self.assertEqual(self.home.collect(101, {1})["players"], 1)
        self.assertEqual(self.home.collect(101, {2})["moves"], 1)
        self.assertEqual(self.home.collect(202)["moves"], 0)
        for word in ("Private", "Expired", "Anna", "fid", "nickname", "discord_id"):
            self.assertNotIn(word, str(data))

    def test_unknown_matches_monitor_across_all_codes_and_old_dates(self):
        old = self.now - 123456
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.executemany("INSERT INTO annaway_claims VALUES(?,?,?,?,?,?)", [
                (303, "ARCHIVED", 1, 4531, "OUTCOME_UNKNOWN", old),
                (304, "ARCHIVED", 1, 4531, "OUTCOME_UNKNOWN", old),
                (303, "OLD", 1, 4531, "OUTCOME_UNKNOWN", old),
                (501, "TEST", 2, 4534, "OUTCOME_UNKNOWN", old),
                (302, "SENDING", 1, 4534, "SENDING", self.now),
                (301, "WRONG_STATE", 1, 4531, "OUTCOME_UNKNOWN", old),
                (301, "WRONG_ALLIANCE", 2, 4534, "OUTCOME_UNKNOWN", old),
                (101, "NO_STATE", 1, 0, "OUTCOME_UNKNOWN", old),
                (200, "FOREIGN", 3, 5001, "OUTCOME_UNKNOWN", old),
            ])
        data = self.home.collect(101)
        self.assertEqual(data["unknown"], 4)
        self.assertEqual(data["unknown"], MonitorStore(self.gifts).snapshot(101)["unknown"])
        self.assertEqual(data["unknown_rows"][0],
                         {"name": "KOR", "aid": 1, "code": "ARCHIVED", "count": 2})
        self.assertEqual(len(data["unknown_rows"]), 3)
        self.assertEqual(self.home.collect(101, {2})["unknown"], 1)
        for word in ("WRONG", "NO_STATE", "SENDING", "FOREIGN"):
            self.assertNotIn(word, str(data["unknown_rows"]))

    def test_missing_states_ranked_and_unknown_lookup_chunked(self):
        with sqlite3.connect("db/users.sqlite") as c:
            c.executemany("INSERT INTO users(fid,kid,alliance) VALUES(?,?,?)",
                          [(i, 4534, "1") for i in range(2000, 2501)] +
                          [(3000, 0, "2"), (3001, "?", "2"), (3002, -4, "3")])
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("INSERT INTO annaway_claims VALUES(2500,'TEST',1,4534,'OUTCOME_UNKNOWN',?)", (self.now,))
        data = self.home.collect(101)
        self.assertEqual(data["missing"], 3)
        self.assertEqual(data["missing_rows"], [
            {"aid": 2, "name": "ICE", "count": 2}, {"aid": 1, "name": "KOR", "count": 1},
        ])
        self.assertEqual(data["unknown"], 1)
        self.assertEqual(data["members"], 510)

    def test_recent_three_validated_codes_stable_order(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.executemany("INSERT INTO gift_codes VALUES(?,?,?)", [
                ("B", "2026-12-30", "validated"), ("A", "2026-12-30", "validated"),
                ("Y", "2026-12-31", "pending"), ("Z", "2026-12-31", "invalid"),
                ("FIRST", "2026-12-31", "validated"),
            ])
        self.assertEqual(self.home.collect(101)["latest"], [
            {"code": "FIRST", "date": "2026-12-31"}, {"code": "A", "date": "2026-12-30"},
            {"code": "B", "date": "2026-12-30"},
        ])

    def test_queue_scoped_overdue_stale_malformed_and_attention_cutoff(self):
        self.enqueue(1, 101, "QUEUED", self.now - 1900)
        job = self.enqueue(2, 101, "STALE", self.now - 7300)
        self.queue.start(job, now=self.now - 7300)
        self.enqueue(3, 202, "FOREIGN")
        self.enqueue(None, None, "GLOBAL")
        for code, age in (("RECENT", 10), ("HISTORY", 90000)):
            jid = self.enqueue(1, 101, code, self.now - age)
            self.queue.start(jid, now=self.now - age)
            self.queue.finish(jid, "attention", now=self.now - age)
        broken = self.enqueue(1, 101, "BROKEN")
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("UPDATE annaway_jobs SET payload='bad' WHERE id=?", (broken,))
        data = self.home.collect(101)
        self.assertEqual(data["queue"], {
            "available": True, "counts": {"queued": 2, "running": 1, "attention": 1},
            "unreadable": 1, "overdue": 1, "stale": 1,
        })
        self.assertEqual(self.home.collect(101, {1})["queue"]["stale"], 0)
        for word in ("987654321", "payload", "GLOBAL", "FOREIGN", "HISTORY", "RECENT"):
            self.assertNotIn(word, str(data))

    def test_no_scope_never_reads_shared_gift_data(self):
        with patch.object(self.gifts, "connect", side_effect=AssertionError("unscoped read")):
            for guild, allowed in ((101, set()), (101, {3}), (999, None)):
                data = self.home.collect(guild, allowed)
                self.assertEqual(data["scope"], set())
                self.assertEqual(data["latest"], [])
                self.assertEqual(data["unknown_rows"], [])
                self.assertEqual(data["members"], 0)
                self.assertFalse(data["queue"]["available"])
        with self.assertRaises(RosterError):
            self.home.collect(None)

    def test_handoff_during_snapshot_fails_closed(self):
        latest = self.home._latest

        def move():
            with sqlite3.connect("db/alliance.sqlite") as c:
                c.execute("UPDATE alliance_list SET discord_server_id=202 WHERE alliance_id=1")
            return latest()

        with patch.object(self.home, "_latest", side_effect=move):
            with self.assertRaises(RosterError):
                self.home.collect(101)

    def test_optional_sources_are_independent(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.executescript("DROP TABLE gift_codes; DROP TABLE annaway_claims;")
        with sqlite3.connect("db/users.sqlite") as c:
            c.execute("DROP TABLE annaway_player_requests")
        data = self.home.collect(101)
        self.assertIsNone(data["players"])
        self.assertIsNone(data["latest"])
        self.assertIsNone(data["unknown"])
        self.assertEqual(data["moves"], 0)
        self.assertTrue(data["queue"]["available"])
        self.assertEqual(data["members"], 7)

    def test_malformed_queue_and_transfer_schema_do_not_erase_other_sources(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.executescript("DROP TABLE annaway_jobs; CREATE TABLE annaway_jobs(id INTEGER);")
        with sqlite3.connect("db/users.sqlite") as c:
            c.executescript("DROP TABLE IF EXISTS member_move_requests; CREATE TABLE member_move_requests(id INTEGER);")
        data = self.home.collect(101)
        self.assertFalse(data["queue"]["available"])
        self.assertIsNone(data["moves"])
        self.assertEqual(data["players"], 0)
        self.assertEqual(data["unknown"], 0)
        self.assertEqual(data["latest"][0]["code"], "TEST")

    def test_read_only_and_missing_database_never_created(self):
        self.enqueue(1, 101, "TEST")
        before = {p: p.read_bytes() for p in Path("db").iterdir()}
        self.home.collect(101)
        self.assertEqual(before, {p: p.read_bytes() for p in Path("db").iterdir()})
        self.gifts.gifts.unlink()
        data = self.home.collect(101)
        self.assertFalse(self.gifts.gifts.exists())
        self.assertEqual(data["members"], 7)
        self.assertFalse(data["queue"]["available"])
        self.assertIsNone(data["latest"])
        self.assertIsNone(data["unknown"])
