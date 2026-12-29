#!/usr/bin/env python3
"""Phase 6: read-only deployment checks and explicitly gated SQLite backup.

Never starts/stops a bot, installs software, sends Discord/game requests,
prints credentials, copies keys to another service, or restores databases.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

CORE_SCHEMA = {
    "users.sqlite": {"users": {"fid", "nickname", "kid", "alliance"}},
    "alliance.sqlite": {"alliance_list": {"alliance_id", "name", "discord_server_id"},
                        "alliancesettings": {"alliance_id", "channel_id"}},
    "giftcode.sqlite": {"gift_codes": {"giftcode", "date", "validation_status"},
                        "user_giftcodes": {"fid", "giftcode", "status"},
                        "giftcodecontrol": {"alliance_id", "status"}},
    "settings.sqlite": {"botsettings": {"id", "global_gift_code_channel"},
                         "admin": {"id", "is_initial"}},
    "changes.sqlite": {"nickname_changes": {"fid"}, "furnace_changes": {"fid"}},
}
CANDIDATE_FILES = ("main.py", "cogs/gift_operations.py", "cogs/member_hub.py", "cogs/gift_hub.py",
                   "cogs/health_hub.py", "utils/durable_redemption.py", "utils/gift_dashboard.py",
                   "utils/health_monitor.py", "utils/member_management_v2.py",
                   "utils/wos_api_headers.py", "requirements.txt")
SAFE_STATUSES = {"SUCCESS","RECEIVED","SAME TYPE EXCHANGE","TIMEOUT_RETRY","DB_UNAVAILABLE",
                 "CONNECTION_ERROR","STATE_MISMATCH","ROLE_NOT_EXIST","ACCESS_DENIED","SIGN_ERROR",
                 "CDK_NOT_FOUND","TIME_ERROR","USAGE_LIMIT","OUTCOME_UNKNOWN","SENDING",
                 "TOO_SMALL_SPEND_MORE","TOO_POOR_SPEND_MORE","TOO_POOR_SPEND_MORE_VIP",
                 "UNKNOWN_API_RESPONSE","ERROR","NO_STATE","NO_LONGER_ELIGIBLE"}


def command(args):
    try:
        r = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           text=True, timeout=10, check=False)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def service_status(name):
    if not re.fullmatch(r"[A-Za-z0-9_.@-]+", name) or name.startswith("-"):
        raise ValueError("Invalid service name.")
    output = command(["systemctl", "show", "--no-pager", "--property=LoadState,ActiveState,SubState,MainPID,WorkingDirectory", name])
    if output is None:
        return {"known": False}
    data = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    return {"known": data.get("LoadState")=="loaded",
            "active": data.get("ActiveState"), "substate": data.get("SubState"),
            "pid": int(data["MainPID"]) if data.get("MainPID", "").isdigit() else None,
            "working_directory": data.get("WorkingDirectory")}


def matching_service(status, root):
    return (status.get("known") and status.get("working_directory")
            and Path(status["working_directory"]).resolve() == root)


def git_revision(root):
    top = command(["git","-C",str(root),"rev-parse","--show-toplevel"])
    if not top or Path(top).resolve() != root:
        return None
    rev = command(["git","-C",str(root),"rev-parse","HEAD"])
    return rev if rev and re.fullmatch(r"[0-9a-f]{40}",rev) else None


def connect_ro(path):
    if not path.is_file():
        raise FileNotFoundError(path.name)
    return sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=2)


def table_exists(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def check_db(path, tables):
    result = {"present": path.is_file(), "integrity": "not_checked", "missing_schema": []}
    if not result["present"]:
        return result
    try:
        with closing(connect_ro(path)) as conn:
            result["integrity"] = "ok" if conn.execute("PRAGMA quick_check(1)").fetchone()==("ok",) else "failed"
            for table, fields in tables.items():
                # table names are fixed constants, never user-supplied SQL.
                if not table_exists(conn,table):
                    result["missing_schema"].append(table)
                    continue
                present = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
                result["missing_schema"] += [table+"."+f for f in sorted(fields-present)]
    except (sqlite3.Error,OSError):
        result["integrity"]="unavailable"
    return result


def state_number(x):
    value = str(x).strip()
    return int(value) if value.isascii() and value.isdecimal() and int(value)>0 else None


def state_summary(db, state):
    """Aggregate state counts without names, FIDs, gift codes, or Discord IDs."""
    with closing(connect_ro(db/"users.sqlite")) as users, closing(connect_ro(db/"alliance.sqlite")) as alliances, closing(connect_ro(db/"giftcode.sqlite")) as gifts:
        bindings = {str(x): bool(y and str(y).isdigit() and int(y)>0) for x,y in alliances.execute("SELECT alliance_id,discord_server_id FROM alliance_list")}
        enabled = {str(x) for x,y in gifts.execute("SELECT alliance_id,status FROM giftcodecontrol") if y==1}
        result = {"state": state, "registered":0,"in_bound_alliance":0,"auto_enabled_and_bound":0,
                  "missing_state_all_members":0,"codes":{}, "state_attempt_results":None, "durable_jobs":None,
                  "unknown_outcome_total":None}
        for kid,aid,count in users.execute("SELECT kid,alliance,COUNT(*) FROM users GROUP BY kid,alliance"):
            number=state_number(kid)
            if number is None:
                result["missing_state_all_members"]+=count
            if number != state:
                continue
            result["registered"]+=count
            if bindings.get(str(aid)):
                result["in_bound_alliance"]+=count
                if str(aid) in enabled:
                    result["auto_enabled_and_bound"]+=count
        for status,n in gifts.execute("SELECT validation_status,COUNT(*) FROM gift_codes GROUP BY validation_status"):
            key=status if status in ("pending","validated","invalid") else "unknown"
            result["codes"][key]=result["codes"].get(key,0)+n
        if table_exists(gifts,"gift_redemption_attempts"):
            counts=Counter()
            # Historical records for the specified attempted state (not a current roster claim).
            for status,n in gifts.execute("SELECT status,COUNT(*) FROM gift_redemption_attempts WHERE kid=? GROUP BY status",(state,)):
                counts[status if status in SAFE_STATUSES else "OTHER"]+=n
            result["state_attempt_results"]=dict(counts)
        if table_exists(gifts,"annaway_jobs"):
            counts=Counter()
            for status,n in gifts.execute("SELECT state,COUNT(*) FROM annaway_jobs GROUP BY state"):
                counts[status if status in {"queued","running","done","attention"} else "other"]+=n
            result["durable_jobs"]=dict(counts)
        if table_exists(gifts,"annaway_claims"):
            result["unknown_outcome_total"]=gifts.execute("SELECT COUNT(*) FROM annaway_claims WHERE status IN ('SENDING','OUTCOME_UNKNOWN')").fetchone()[0]
        return result


def candidate_check(candidate):
    missing=[]; syntax=[]
    for name in CANDIDATE_FILES:
        p=candidate/name
        if not p.is_file():
            missing.append(name)
        elif name.endswith(".py"):
            try:
                compile(p.read_bytes(),name,"exec")
            except (SyntaxError,OSError):
                syntax.append(name)
    for directory in ("cogs","utils","ops"):
        for p in (candidate/directory).rglob("*.py"):
            name=str(p.relative_to(candidate))
            if name in CANDIDATE_FILES:
                continue
            try:
                compile(p.read_bytes(),name,"exec")
            except (SyntaxError,OSError):
                syntax.append(name)
    return {"revision":git_revision(candidate),"missing":missing,"syntax_errors":syntax,
            "ok":not missing and not syntax}


def preflight(root, service, state, candidate=None):
    if not (root/"main.py").is_file():
        raise ValueError("Bot root missing main.py; do not guess a deployment path.")
    db=root/"db"
    status=service_status(service)
    scope_matches=bool(matching_service(status,root))
    databases={name:check_db(db/name,tables) for name,tables in CORE_SCHEMA.items()}
    # A real production disk needs verification in GCP: local filesystem type alone
    # cannot establish attachment, deletion policy, backups, or persistence.
    filesystem=command(["findmnt","-n","-o","FSTYPE","--target",str(db)]) if db.is_dir() else None
    report={"mode":"read_only","root":str(root),"revision":git_revision(root),
            "python":sys.version.split()[0],"service":status,"service_root_matches":scope_matches,
            "db_filesystem":filesystem,"cloud_disk_persistence_verified":False,
            "db_free_bytes":shutil.disk_usage(db).free if db.is_dir() else None,
            "databases":databases,"configuration_files_present":{
                "bot_config.env":(root/"bot_config.env").is_file(),
                "bot_token.txt":(root/"bot_token.txt").is_file()},
            "state_summary":None,"candidate":candidate_check(candidate) if candidate else None,
            "ready_to_deploy":False}
    if all(v["present"] and v["integrity"]=="ok" and not v["missing_schema"] for v in databases.values()):
        try:
            report["state_summary"]=state_summary(db,state)
        except (sqlite3.Error,OSError,ValueError):
            report["state_summary_error"]="not_available"
    report["requires_operator_confirmation"]=[
        "GCP disk persistence and exact VM", "old queue drained and no other bot processes",
        "actual Discord credential/intents and runtime dependencies", "verified backup", "explicit cutover"
    ]
    return report


def assert_stopped(root,service):
    status=service_status(service)
    if not matching_service(status,root) or status.get("active") not in ("inactive","failed") or status.get("pid")!=0:
        raise RuntimeError("Refusing backup: exact service root and stopped process must be verified.")
    return status


def digest(path):
    h=hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""):
            h.update(chunk)
    return h.hexdigest()


def backup(root, service, dest, confirmed_drained=False):
    """Offline, verified SQLite backups. No restore/copy/replace into production."""
    if not confirmed_drained:
        raise RuntimeError("Explicit queue-drained / no-other-process attestation required.")
    if not (root/"main.py").is_file():
        raise RuntimeError("Invalid bot root.")
    assert_stopped(root,service)
    db=root/"db"
    if not db.is_dir() or not all((db/name).is_file() for name in CORE_SCHEMA):
        raise RuntimeError("Core database absent; refusing backup of an incomplete deployment.")
    sources=sorted(p for p in db.iterdir() if p.is_file() and p.suffix in {".sqlite",".sqlite3",".db"})
    if dest==root or root in dest.parents or dest==db.resolve() or db.resolve() in dest.parents:
        raise RuntimeError("Backup destination must be outside the deployment/database directory.")
    if dest.exists():
        raise RuntimeError("Backup destination already exists; never overwriting.")
    dest.mkdir(mode=0o700)
    manifest={"status":"incomplete","created_utc":datetime.now(timezone.utc).isoformat(),
              "source_revision":git_revision(root),"files":[]}
    mpath=dest/"manifest.json"
    def write_manifest():
        with mpath.open("w",encoding="utf-8") as f:
            json.dump(manifest,f,indent=2)
        mpath.chmod(0o600)
    write_manifest()
    for src in sources:
        assert_stopped(root,service)
        target=dest/src.name
        # Exclusive creation avoids accidentally overwriting previous data.
        fd=os.open(target,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        os.close(fd)
        deadline=time.monotonic()+120
        def progress(status,remaining,total):
            if time.monotonic()>deadline:
                raise RuntimeError("SQLite backup timed out; incomplete copy retained.")
        with closing(connect_ro(src)) as origin, closing(sqlite3.connect(target)) as copy:
            origin.backup(copy,pages=256,progress=progress,sleep=0.1)
            if copy.execute("PRAGMA integrity_check").fetchone()!=("ok",):
                raise RuntimeError("Backup integrity check failed; incomplete copy retained.")
        manifest["files"].append({"name":src.name,"bytes":target.stat().st_size,"sha256":digest(target)})
        write_manifest()
    assert_stopped(root,service)
    manifest["status"]="verified"
    write_manifest()
    return manifest


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",required=True,type=Path,help="Actual current bot working directory")
    parser.add_argument("--service",default="wos-bot.service")
    parser.add_argument("--state",default=4534,type=int)
    parser.add_argument("--candidate",type=Path,help="Optional staged release directory, syntax check only")
    parser.add_argument("--backup",type=Path,help="New private directory outside bot root; requires stopped service")
    parser.add_argument("--confirm-drained",action="store_true",help="Operator verified queue drained and no other bot processes")
    args=parser.parse_args(argv)
    if args.state<=0:
        parser.error("state must be positive")
    try:
        root=args.root.resolve()
        if args.backup:
            result=backup(root,args.service,args.backup.resolve(),args.confirm_drained)
        else:
            result=preflight(root,args.service,args.state,args.candidate.resolve() if args.candidate else None)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    except (ValueError,RuntimeError) as exc:
        # Messages are fixed operational explanations, never SQLite rows or secrets.
        print(str(exc),file=sys.stderr)
        return 2
    except (OSError,sqlite3.Error):
        print("Preflight/backup failed; inspect locally. No source database was intentionally modified.",file=sys.stderr)
        return 2


if __name__=="__main__":
    raise SystemExit(main())
