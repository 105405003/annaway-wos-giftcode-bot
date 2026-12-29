"""Offline preflight and backup tests; never touch a real systemd service."""
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ops.phase6_preflight import (preflight, backup, candidate_check, CORE_SCHEMA,
                                  CANDIDATE_FILES, check_db, state_summary, service_status)

class Phase6Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.base=Path(self.temp.name)
        self.root=self.base/"bot"
        self.root.mkdir()
        (self.root/"main.py").write_text("# synthetic")
        self.db=self.root/"db"
        self.db.mkdir()
        for filename,tables in CORE_SCHEMA.items():
            with sqlite3.connect(self.db/filename) as conn:
                for table,cols in tables.items():
                    conn.execute(f'CREATE TABLE {table} ('+",".join(c+" INTEGER" for c in sorted(cols))+")")
        with sqlite3.connect(self.db/"users.sqlite") as conn:
            conn.executemany("INSERT INTO users(fid,nickname,kid,alliance) VALUES(?,?,?,?)",
              [(987654321,"SecretNickname",4534,1),(987654322,"B",4534,2),(987654323,"C",4534,3),(987654324,"D",4531,1),(987654325,"E",None,1)])
        with sqlite3.connect(self.db/"alliance.sqlite") as conn:
            conn.executemany("INSERT INTO alliance_list(alliance_id,name,discord_server_id) VALUES(?,?,?)",[(1,"SecretAlliance",101),(2,"Off",102),(3,"Unbound",None)])
        with sqlite3.connect(self.db/"giftcode.sqlite") as conn:
            conn.execute("INSERT INTO gift_codes(giftcode,date,validation_status) VALUES('SECRET_CODE','2026-12-29','validated')")
            conn.executemany("INSERT INTO giftcodecontrol VALUES (?,?)",[(1,1),(2,0),(3,1)])
        (self.root/"bot_config.env").write_text("BOT_TOKEN=VERY_SECRET_TOKEN")

    def tearDown(self):
        self.temp.cleanup()

    def status(self,active="inactive",pid=0,root=None):
        return dict(known=True,active=active,pid=pid,working_directory=str(root or self.root))

    def test_readonly_preflight_counts_and_redaction(self):
        before={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in self.db.glob("*.sqlite")}
        with patch("ops.phase6_preflight.service_status",return_value=self.status("active",123)):
            result=preflight(self.root,"wos-bot",4534)
        counts=result["state_summary"]
        self.assertEqual((counts["registered"],counts["in_bound_alliance"],counts["auto_enabled_and_bound"],counts["missing_state_all_members"]),(3,2,1,1))
        self.assertFalse(result["ready_to_deploy"])
        self.assertFalse(result["cloud_disk_persistence_verified"])
        self.assertTrue(result["service_root_matches"])
        data=json.dumps(result)
        for secret in ("SecretNickname","987654321","SecretAlliance","SECRET_CODE","VERY_SECRET_TOKEN"):
            self.assertNotIn(secret,data)
        after={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in self.db.glob("*.sqlite")}
        self.assertEqual(before,after)

    def test_missing_db_not_created_or_mislabeled(self):
        fake=self.db/"absent.sqlite"
        self.assertFalse(check_db(fake,{})["present"])
        self.assertFalse(fake.exists())
        (self.db/"changes.sqlite").unlink()
        with patch("ops.phase6_preflight.service_status",return_value=self.status()):
            report=preflight(self.root,"wos-bot",4534)
        self.assertIsNone(report["state_summary"])
        self.assertFalse((self.db/"changes.sqlite").exists())

    def test_backup_refuses_running_unknown_or_wrong_service(self):
        for status in (self.status("active",9),{"known":False},self.status(root=self.base/"other"),self.status("stopping",0)):
            with patch("ops.phase6_preflight.service_status",return_value=status):
                with self.assertRaises(RuntimeError):
                    backup(self.root,"wos-bot",self.base/"backup",True)
                self.assertFalse((self.base/"backup").exists())

    def test_backup_requires_attestation(self):
        with patch("ops.phase6_preflight.service_status",return_value=self.status()):
            with self.assertRaises(RuntimeError):
                backup(self.root,"wos-bot",self.base/"backup")
        self.assertFalse((self.base/"backup").exists())

    def test_backup_preserves_wal_rows_and_existing_source(self):
        source=self.db/"giftcode.sqlite"
        with sqlite3.connect(source) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("INSERT INTO gift_codes(giftcode,date,validation_status) VALUES('SECOND_SECRET','today','pending')")
            conn.commit()
            self.assertTrue(Path(str(source)+"-wal").exists())
            with patch("ops.phase6_preflight.service_status",return_value=self.status()):
                backup_dir=self.base/"backup"
                manifest=backup(self.root,"wos-bot",backup_dir,True)
                self.assertEqual(manifest["status"],"verified")
                self.assertEqual(len(manifest["files"]),len(CORE_SCHEMA))
                with sqlite3.connect(backup_dir/"giftcode.sqlite") as copy:
                    self.assertEqual(copy.execute("SELECT COUNT(*) FROM gift_codes").fetchone()[0],2)
                self.assertTrue((self.root/"bot_config.env").exists())
                self.assertFalse((backup_dir/"bot_config.env").exists())
                self.assertEqual(backup_dir.stat().st_mode&0o777,0o700)
                for entry in manifest["files"]:
                    path=backup_dir/entry["name"]
                    self.assertEqual(path.stat().st_mode&0o777,0o600)
                    self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),entry["sha256"])
                with self.assertRaises(RuntimeError):
                    backup(self.root,"wos-bot",backup_dir,True)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM gift_codes").fetchone()[0],2)

    def test_backup_refuses_inside_root(self):
        with patch("ops.phase6_preflight.service_status",return_value=self.status()):
            with self.assertRaises(RuntimeError):
                backup(self.root,"wos-bot",self.root/"bad_backup",True)

    def test_backup_detects_service_restart_and_leaves_incomplete_manifest(self):
        status=[self.status(),self.status(),self.status("active",9)]
        with patch("ops.phase6_preflight.service_status",side_effect=status):
            with self.assertRaises(RuntimeError):
                backup(self.root,"wos-bot",self.base/"backup",True)
        self.assertEqual(json.loads((self.base/"backup"/"manifest.json").read_text())["status"],"incomplete")

    def test_candidate_checks_syntax_and_paths_no_import(self):
        candidate=self.base/"staged"
        candidate.mkdir()
        for name in CANDIDATE_FILES:
            p=candidate/name
            p.parent.mkdir(parents=True,exist_ok=True)
            # Any import would throw; pure compile must not execute it.
            p.write_text("raise RuntimeError('MUST NOT EXECUTE')" if p.suffix==".py" else "discord.py>=2.5.2")
        self.assertTrue(candidate_check(candidate)["ok"])
        (candidate/"cogs"/"another.py").write_text("if ???")
        self.assertIn("cogs/another.py",candidate_check(candidate)["syntax_errors"])
        (candidate/"cogs"/"gift_hub.py").unlink()
        self.assertIn("cogs/gift_hub.py",candidate_check(candidate)["missing"])

    def test_state_attempts_and_job_status_aggregates_only(self):
        with sqlite3.connect(self.db/"giftcode.sqlite") as conn:
            conn.executescript("CREATE TABLE gift_redemption_attempts(kid INTEGER,status TEXT); INSERT INTO gift_redemption_attempts VALUES(4534,'SUCCESS'),(4531,'TIMEOUT_RETRY'),(4534,'secret_invalid_status'); CREATE TABLE annaway_jobs(state TEXT); INSERT INTO annaway_jobs VALUES('queued'),('running'),('attention'); CREATE TABLE annaway_claims(status TEXT); INSERT INTO annaway_claims VALUES('SUCCESS'),('OUTCOME_UNKNOWN');")
        summary=state_summary(self.db,4534)
        self.assertEqual(summary["state_attempt_results"],{"SUCCESS":1,"OTHER":1})
        self.assertEqual(summary["durable_jobs"],{"queued":1,"running":1,"attention":1})
        self.assertEqual(summary["unknown_outcome_total"],1)

    def test_systemctl_parser_does_not_read_credentials(self):
        mock="LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=45\nWorkingDirectory=/bot"
        with patch("ops.phase6_preflight.command",return_value=mock) as call:
            result=service_status("wos-bot.service")
        self.assertEqual(result["pid"],45)
        self.assertNotIn("Environment",str(call.call_args))
        with self.assertRaises(ValueError):
            service_status("--dangerous")
