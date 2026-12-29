"""Offline checks for legacy roster registration and alliance-state compatibility."""
import ast
import sqlite3
import unittest
from pathlib import Path
from test_phase2_members import Fixture
from utils.member_management_v2 import RosterError

ROOT=Path(__file__).resolve().parents[1]

def parser():
    tree=ast.parse((ROOT/"cogs/id_channel.py").read_text())
    node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=="parse_registration_message")
    ns={"RosterError":RosterError}
    exec(compile(ast.Module(body=[node],type_ignores=[]),"parser","exec"),ns)
    return ns[node.name]

class CompatibilityTests(Fixture,unittest.TestCase):
    def setUp(self): self.setup_roster()
    def tearDown(self): self.cleanup_roster()
    def test_default_state_read_legacy(self):
        self.assertIsNone(self.store.alliance_default_state(101,1))
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.execute("ALTER TABLE alliance_list ADD COLUMN kid INTEGER")
            c.execute("UPDATE alliance_list SET kid=4534 WHERE alliance_id=1")
        self.assertEqual(self.store.alliance_default_state(101,1),4534)
        self.assertIsNone(self.store.alliance_default_state(101,2))
        with self.assertRaises(RosterError): self.store.alliance_default_state(202,1)
    def test_new_legacy_explicit_state(self):
        self.assertEqual(self.store.register_legacy(101,1,555,4534,actor=9),"created_placeholder")
        row=next(r for r in self.store.members(101,1)[1] if r["fid"]==555)
        self.assertEqual(row["kid"],4534)
        self.assertIn("待補暱稱",row["nickname"])
    def test_fid_only_never_guesses_state(self):
        with self.assertRaises(RosterError): self.store.register_legacy(101,1,555,actor=9)
        self.assertEqual(len(self.store.members(101,1)[1]),2)
    def test_fid_only_existing_unchanged(self):
        self.assertEqual(self.store.register_legacy(101,1,100,actor=9),"existing")
        self.assertEqual(self.store.register_legacy(101,1,100,4534,actor=9),"existing")
        self.assertEqual(self.store.members(101,1)[1][0]["nickname"],"Anna")
    def test_different_scope_and_state_never_moves(self):
        for guild,aid,fid,state in [(101,2,100,4534),(202,3,100,4534),(101,1,100,4531),(101,1,101,4534),(202,1,555,4534)]:
            with self.assertRaises(RosterError): self.store.register_legacy(guild,aid,fid,state,actor=9)
        self.assertEqual(len(self.store.members(101,1)[1]),2)
    def test_parser_formats(self):
        parse=parser()
        self.assertEqual(parse("4534 100"),("legacy","100","4534",None))
        self.assertEqual(parse("4534,100"),("legacy","100","4534",None))
        self.assertEqual(parse("100"),("legacy","100",None,None))
        self.assertEqual(parse("100 | 4534 | Anna"),("full","100","4534","Anna"))
        for invalid in ("", "foo", "100 200 300", "100||Anna"):
            with self.assertRaises(RosterError): parse(invalid)
    def test_existing_legacy_success_cache_untouched(self):
        self.store.register_legacy(101,1,100,4534,actor=9)
        with sqlite3.connect("db/giftcode.sqlite") as c:
            self.assertEqual(c.execute("SELECT status FROM user_giftcodes WHERE fid=100").fetchone(),("SUCCESS",))
    def test_alliance_default_never_backfills(self):
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.execute("ALTER TABLE alliance_list ADD COLUMN kid INTEGER")
            c.execute("UPDATE alliance_list SET kid=4534 WHERE alliance_id=1")
        self.assertEqual(self.store.alliance_default_state(101,1),4534)
        with self.assertRaises(RosterError): self.store.register_legacy(101,1,555,actor=9)
        with sqlite3.connect("db/users.sqlite") as c:
            self.assertIsNone(c.execute("SELECT kid FROM users WHERE fid=101").fetchone()[0])
