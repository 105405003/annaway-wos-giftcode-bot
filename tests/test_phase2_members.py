"""Offline tests with real SQLite and a deliberately minimal Discord interaction double."""
import ast
import importlib.util
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock

from utils.member_management_v2 import MemberStore, RosterError, filtered_members, page_slice

ROOT = Path(__file__).resolve().parents[1]


class Fixture:
    def setup_roster(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.previous = Path.cwd()
        os.chdir(self.root)
        Path("db").mkdir()
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.executescript("CREATE TABLE alliance_list(alliance_id INTEGER PRIMARY KEY,name TEXT,discord_server_id INTEGER);"
                            "INSERT INTO alliance_list VALUES(1,'KOR',101),(2,'ICE',101),(3,'OTHER',202)")
        with sqlite3.connect("db/users.sqlite") as c:
            c.executescript("CREATE TABLE users(fid INTEGER PRIMARY KEY,nickname TEXT,furnace_lv INTEGER DEFAULT 0,kid INTEGER,stove_lv_content TEXT,alliance TEXT);"
                            "INSERT INTO users VALUES(100,'Anna',35,4534,'old','1'),(101,'Snow',0,NULL,NULL,'1'),(200,'Other',5,5001,NULL,'3')")
        with sqlite3.connect("db/settings.sqlite") as c:
            c.executescript("CREATE TABLE admin(id INTEGER PRIMARY KEY,is_initial INTEGER);"
                            "CREATE TABLE adminserver(admin INTEGER,alliances_id INTEGER);"
                            "INSERT INTO admin VALUES(8,1)")
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.executescript("CREATE TABLE giftcodecontrol(alliance_id INTEGER,status INTEGER); INSERT INTO giftcodecontrol VALUES(1,1); CREATE TABLE user_giftcodes(fid INTEGER,giftcode TEXT,status TEXT);"
                            "INSERT INTO user_giftcodes VALUES(100,'TEST','SUCCESS')")
        self.store = MemberStore()

    def cleanup_roster(self):
        os.chdir(self.previous)
        self.tmp.cleanup()


class StoreTests(Fixture, unittest.TestCase):
    def setUp(self):
        self.setup_roster()

    def tearDown(self):
        self.cleanup_roster()

    def test_guild_scope(self):
        self.assertEqual([r["alliance_id"] for r in self.store.alliances_for(101)], [2,1])
        with self.assertRaises(RosterError):
            self.store.members(101,3)
        with self.assertRaises(RosterError):
            self.store.add(101,3,333,"Test",4534)
        with self.assertRaises(RosterError):
            self.store.edit(101,3,200,"Secret",4534)
        with self.assertRaises(RosterError):
            self.store.remove(101,3,200,"200")

    def test_add_and_no_overwrite(self):
        self.store.add(101,1,555,"New",4534)
        self.assertEqual(self.store.members(101,1)[1][1]["kid"],4534)
        for fid in (100,200):
            with self.assertRaisesRegex(RosterError, "已登記"):
                self.store.add(101,2,fid,"Replacement",4534)
        self.assertEqual(self.store.members(202,3)[1][0]["nickname"],"Other")
        self.assertEqual(self.store.members(101,1)[1][0]["nickname"],"Anna")

    def test_unknown_and_invalid_state(self):
        for state in ("", "?", 0,-1,"4534.5","９",2**64):
            with self.assertRaises(RosterError):
                self.store.add(101,1,555,"New",state)
        self.assertEqual(len(self.store.members(101,1)[1]),2)

    def test_edit_only_selected_member_preserves_other_fields(self):
        old = self.store.members(101,1)[1][0]
        self.store.edit(101,1,100,"NewName",4531,expected=old)
        with sqlite3.connect("db/users.sqlite") as conn:
            self.assertEqual(conn.execute("SELECT nickname,kid,furnace_lv,stove_lv_content FROM users WHERE fid=100").fetchone(),("NewName",4531,35,"old"))
            self.assertIsNone(conn.execute("SELECT kid FROM users WHERE fid=101").fetchone()[0])
        with self.assertRaisesRegex(RosterError,"更新"):
            self.store.edit(101,1,100,"Stale",4534,expected=old)

    def test_transfer_only_with_current_scope(self):
        for target, allowed in ((3,None),(2,{1}),(1,None)):
            with self.assertRaises(RosterError):
                self.store.transfer(101,1,target,100,allowed)
        self.store.transfer(101,1,2,100,{1,2})
        self.assertEqual(self.store.members(101,2)[1][0]["kid"],4534)
        with self.assertRaises(RosterError):
            self.store.transfer(101,1,2,100)

    def test_remove_confirm_and_history(self):
        with self.assertRaises(RosterError):
            self.store.remove(101,1,100,"101")
        self.store.remove(101,1,100,"100")
        self.assertEqual(len(self.store.members(101,1)[1]),1)
        with sqlite3.connect("db/giftcode.sqlite") as conn:
            self.assertEqual(conn.execute("SELECT status FROM user_giftcodes WHERE fid=100").fetchone()[0],"SUCCESS")

    def test_search_and_missing_and_pages(self):
        rows=self.store.members(101,1)[1]
        self.assertEqual([r["fid"] for r in filtered_members(rows,"anna")],[100])
        self.assertEqual([r["fid"] for r in filtered_members(rows,"#4534")],[100])
        self.assertEqual([r["fid"] for r in filtered_members(rows,"10",True)],[101])
        self.assertEqual(page_slice(list(range(26)), 9, 10), (list(range(20,26)),2,3))
        self.assertEqual(page_slice([], -3),([],0,1))

    def test_alliance_exact_name_and_numeric_id(self):
        self.assertEqual(self.store.resolve_alliance(101,"kor"),1)
        self.assertEqual(self.store.resolve_alliance(101,"2"),2)
        with self.assertRaises(RosterError):
            self.store.resolve_alliance(101,"OTHER")

    def test_missing_db_does_not_create_database(self):
        with self.assertRaises(sqlite3.Error):
            MemberStore("missing.sqlite","db/alliance.sqlite").alliances_for(101)
        self.assertFalse(Path("missing.sqlite").exists())


class Item:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)
        self.values=[]
        self.value=kwargs.get("value",kwargs.get("default") or "")


class View:
    def __init__(self, **kwargs): self.children=[]
    def add_item(self,item):
        self.children.append(item)
        self.validate()
    def remove_item(self,item): self.children.remove(item)
    def clear_items(self): self.children.clear()
    def validate(self):
        for i in range(5):
            row=[x for x in self.children if getattr(x,"row",None)==i]
            if any(isinstance(x,Select) for x in row): assert len(row)==1
            assert len(row)<=5
        for x in self.children:
            if isinstance(x,Select): assert 1<=len(x.options)<=25


class Select(Item): pass
class Button(Item): pass
class Modal(View):
    def add_item(self,item): self.children.append(item)
class Embed:
    def __init__(self, **kwargs): self.__dict__.update(kwargs); self.fields=[]
    def add_field(self, **kwargs):
        assert len(kwargs["value"])<=1024
        self.fields.append(kwargs)
    def set_footer(self, **kwargs): self.footer=kwargs
class Response:
    def __init__(self,interaction): self.i=interaction; self.done=False
    def is_done(self): return self.done
    async def send_message(self, **kwargs): self.i.last=kwargs; self.done=True
    async def edit_message(self, **kwargs): self.i.last=kwargs; self.done=True
    async def send_modal(self, modal): self.i.modal=modal; self.done=True


def fake_discord():
    return types.SimpleNamespace(ui=types.SimpleNamespace(View=View,Button=Button,Select=Select,Modal=Modal,TextInput=Item),
        ButtonStyle=types.SimpleNamespace(secondary=1,primary=2,success=3,danger=4),
        Embed=Embed,SelectOption=Item,AllowedMentions=types.SimpleNamespace(none=lambda: None),
        utils=types.SimpleNamespace(escape_markdown=lambda x:x,escape_mentions=lambda x:x),Interaction=object)


def load_hub():
    permissions=types.SimpleNamespace(has_annaway_role=lambda u: u.role in {"manager","admin"},has_admin_role=lambda u:u.role=="admin")
    spec=importlib.util.spec_from_file_location("test_hub",ROOT/"cogs/member_hub.py")
    hub=importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules,{"discord":fake_discord(),"utils.permissions":permissions}):
        spec.loader.exec_module(hub)
    return hub


def interaction(guild=101, uid=7, role="manager", is_component=True):
    obj=types.SimpleNamespace(guild_id=guild,user=types.SimpleNamespace(id=uid,role=role),
                              message=object() if is_component else None,followup=types.SimpleNamespace(send=AsyncMock()))
    obj.response=Response(obj)
    # Support positional notice calls.
    async def send(*args,**kw): obj.last=kw|{"content":args[0] if args else kw.get("content")}; obj.response.done=True
    obj.response.send_message=send
    obj.edit_original_response=AsyncMock()
    return obj


class HubTests(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_roster()
        self.hub=load_hub()
        self.session=self.hub.HubSession(interaction())
        self.session.aid=1

    async def asyncTearDown(self):
        self.cleanup_roster()

    async def test_hub_renders_status_and_navigation(self):
        i=interaction()
        await self.session.show(i)
        embed,view=i.last["embed"],i.last["view"]
        self.assertIn("待補州別",embed.description)
        self.assertTrue(any(f["name"]=="需要處理" for f in embed.fields))
        self.assertTrue(any(f["name"]=="自動禮品碼兌換" and f["value"]=="已啟用" for f in embed.fields))
        self.assertTrue(any("#4534: 1" in f["value"] for f in embed.fields))
        self.assertTrue(any(x.custom_id=="annaway_member:filter" for x in view.children))
        await view.action(interaction(),"filter")
        self.assertTrue(self.session.missing)

    async def test_permission_revalidated_and_scope(self):
        with self.assertRaises(RosterError): self.session.scope(interaction(uid=9))
        with self.assertRaises(RosterError): self.session.scope(interaction(guild=202))
        with self.assertRaises(RosterError): self.session.scope(interaction(role="ordinary"))
        with sqlite3.connect("db/settings.sqlite") as conn: conn.execute("INSERT INTO adminserver VALUES(7,2)")
        self.assertEqual(self.session.scope(interaction()),{2})
        i=interaction()
        await self.session.show(i)
        self.assertEqual(self.session.aid,2)
        self.assertNotIn("Anna",str(i.last["embed"].fields))

    async def test_add_modal_and_stale_edit(self):
        ui=self.hub.HubView(self.session)
        i=interaction()
        await ui.action(i,"add")
        modal=i.modal
        modal.fid.value="888";modal.name.value="Friend";modal.state.value="4534"
        await modal.on_submit(interaction())
        self.assertTrue(any(r["fid"]==888 for r in self.store.members(101,1)[1]))
        self.session.selected=100
        i=interaction()
        await ui.action(i,"edit")
        self.store.edit(101,1,100,"Newer",4534)
        i.modal.name.value="Stale"
        j=interaction()
        await i.modal.on_submit(j)
        self.assertIn("更新",j.last["content"])
        self.assertEqual(self.store.members(101,1)[1][-2]["nickname"],"Newer")

    async def test_transfer_confirmation(self):
        self.session.selected=100
        i=interaction()
        await self.hub.HubView(self.session).action(i,"transfer")
        view=i.last["view"]
        choice=interaction()
        await view.action(choice,"target","2")
        self.assertEqual(len(self.store.members(101,2)[1]),0)
        # A delayed click from before selecting a destination cannot transfer.
        await view.action(interaction(),"confirm")
        self.assertEqual(len(self.store.members(101,2)[1]),0)
        fresh=choice.last["view"]
        self.assertTrue(set(c.custom_id for c in view.children).isdisjoint(c.custom_id for c in fresh.children))
        await fresh.action(interaction(),"confirm")
        self.assertEqual(self.store.members(101,2)[1][0]["fid"],100)

    async def test_long_list_component_limits(self):
        for k in range(20):
            self.store.add(101,1,1000+k,"A"*80+"" ,4534)
        i=interaction()
        await self.session.show(i)
        view=i.last["view"]
        self.assertEqual(len(next(x for x in view.children if isinstance(x,Select)).options),8)
        await view.action(interaction(),"next")
        self.assertEqual(self.session.page,1)


class GiftSelectorTests(Fixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_roster()
        source = (ROOT/"cogs/alliance_member_operations.py").read_text()
        node=next(n for n in ast.parse(source).body if isinstance(n,ast.ClassDef) and n.name=="AllianceSelectView")
        node.body=[n for n in node.body if getattr(n,"name",None) in {"__init__","update_select_menu"}]
        ns={"discord":fake_discord(),"STORE":self.store,"permission_scope":lambda i:None,
            "notice":AsyncMock(),"open_member_hub":AsyncMock()}
        exec(compile(ast.Module(body=[node],type_ignores=[]),str(ROOT/"cogs/alliance_member_operations.py"),"exec"),ns)
        self.selector=ns["AllianceSelectView"];self.ns=ns

    async def asyncTearDown(self):
        self.cleanup_roster()

    async def test_bulk_options_and_callback_survive_pagination(self):
        with sqlite3.connect("db/alliance.sqlite") as conn:
            conn.executemany("INSERT INTO alliance_list VALUES(?,?,101)",[(k,f"Alliance {k}") for k in range(10,38)])
        data=[(a["alliance_id"],a["name"],0) for a in self.store.alliances_for(101)]
        view=self.selector(data)
        for val in ("enable_all","disable_all"):
            view.current_select.options.insert(0,Item(label=val,value=val))
        view.callback=AsyncMock()
        self.assertEqual(len(view.current_select.options),25)
        view.page=1
        view.update_select_menu()
        self.assertEqual({o.value for o in view.current_select.options if not o.value.isdigit()},
                         {"enable_all","disable_all"})
        view.current_select.values=["enable_all"]
        await view.current_select.callback(interaction())
        view.callback.assert_awaited_once()

    async def test_selector_rejects_cross_guild_stale_choice(self):
        view=self.selector([(1,"KOR",2),(3,"OTHER",1)])
        view.callback=AsyncMock()
        view.current_select.values=["3"]
        await view.current_select.callback(interaction())
        view.callback.assert_not_awaited()
        self.ns["notice"].assert_awaited_once()
