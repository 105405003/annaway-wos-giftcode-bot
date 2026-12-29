"""Scoped, additive audit of actual committed roster changes.

This deliberately records managed mutations, not arbitrary legacy database writes.
A transfer is split into two local-only views; neither side stores the other
alliance, its nickname/state, its guild, or its cross-guild actor identity.
"""
import math
import time

TABLE="annaway_roster_audit"
SOURCES={"legacy_registration","registration","member_add","member_edit","member_transfer",
         "member_remove","move_review","player_review","state_fill"}
KINDS={"added","edited","arrived","departed","removed"}
FILTERS={"all":tuple(sorted(KINDS)),"add":("added",),"move":("arrived","departed"),
         "edit":("edited",),"remove":("removed",)}
DAYS={7,30,90,None}

def ensure(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS annaway_roster_audit(
        id INTEGER PRIMARY KEY, created REAL NOT NULL, guild_id INTEGER NOT NULL,
        alliance_id INTEGER NOT NULL, fid INTEGER NOT NULL,
        kind TEXT NOT NULL, source TEXT NOT NULL, actor INTEGER,
        before_name TEXT, after_name TEXT, before_state TEXT, after_state TEXT,
        before_furnace TEXT, after_furnace TEXT
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS annaway_roster_audit_scope
        ON annaway_roster_audit(guild_id,alliance_id,created DESC,id DESC)""")

def ready(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(TABLE,)).fetchone())

def _scope(c,row):
    if row is None:return None
    binding=c.execute("SELECT alliance_id,discord_server_id FROM roster_alliances.alliance_list WHERE alliance_id=?",
                      (row["alliance"],)).fetchone()
    if not binding or not binding[1]:
        raise ValueError("無法確認異動所屬聯盟，未完成操作。")
    return (int(binding[1]),int(binding[0]))

def _val(row,key):
    if row is None or row[key] is None:return None
    return str(row[key])

def _event(c,created,scope,kind,source,actor,before,after):
    local=after if after is not None else before
    c.execute("""INSERT INTO annaway_roster_audit
        (created,guild_id,alliance_id,fid,kind,source,actor,
         before_name,after_name,before_state,after_state,before_furnace,after_furnace)
         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (created,*scope,int(local["fid"]),kind,source,actor,
         _val(before,"nickname"),_val(after,"nickname"),_val(before,"kid"),_val(after,"kid"),
         _val(before,"furnace_lv"),_val(after,"furnace_lv")))

def record(c,before,after,*,source,actor=None,actor_guild=None,side_actors=None,now=None):
    """Call inside the existing roster write transaction (never commit here)."""
    if source not in SOURCES:raise ValueError("Unknown audit source")
    if before is None and after is None:return
    if before is not None and after is not None and all(
        before[k]==after[k] for k in ("fid","nickname","kid","furnace_lv","alliance")):
        return
    old,new=_scope(c,before),_scope(c,after)
    now=time.time() if now is None else now
    ensure(c)
    def local_actor(scope):
        if side_actors is not None:return side_actors.get(scope)
        return actor if actor_guild==scope[0] else None
    if before is None:
        _event(c,now,new,"added",source,local_actor(new),None,after)
    elif after is None:
        _event(c,now,old,"removed",source,local_actor(old),before,None)
    elif old!=new:
        _event(c,now,old,"departed",source,local_actor(old),before,None)
        _event(c,now,new,"arrived",source,local_actor(new),None,after)
    else:
        _event(c,now,new,"edited",source,local_actor(new),before,after)

def page(c,guild,aid,*,category="all",query="",days=30,index=0,size=5,now=None):
    """Caller must check alliance authorization using the same connection."""
    if category not in FILTERS or days not in DAYS or not 1<=size<=10:
        raise ValueError("異動紀錄篩選不正確。")
    if not ready(c):raise ValueError("異動紀錄尚未初始化。")
    now=time.time() if now is None else now
    if not math.isfinite(now):raise ValueError("時間無效")
    base=["guild_id=?","alliance_id=?"];args=[guild,aid]
    if days is not None:
        base.append("created>=?");args.append(now-days*86400)
    query=str(query).strip()[:80]
    if query:
        if query.isascii() and query.isdecimal():
            # Compare as text to avoid SQLite integer overflow on long inputs.
            base.append("CAST(fid AS TEXT)=?");args.append(query.lstrip("0") or "0")
        else:
            base.append("(instr(lower(COALESCE(before_name,'')),lower(?))>0 OR instr(lower(COALESCE(after_name,'')),lower(?))>0)")
            args.extend([query,query])
    where=" AND ".join(base)
    counts={k:n for k,n in c.execute(f"SELECT kind,COUNT(*) FROM {TABLE} WHERE {where} GROUP BY kind",args)}
    kinds=FILTERS[category]
    where+=" AND kind IN ("+",".join("?" for _ in kinds)+")";args.extend(kinds)
    total=c.execute(f"SELECT COUNT(*) FROM {TABLE} WHERE {where}",args).fetchone()[0]
    pages=max(1,(total+size-1)//size);index=max(0,min(int(index),pages-1))
    rows=c.execute(f"""SELECT id,created,fid,kind,source,actor,before_name,after_name,before_state,
        after_state,before_furnace,after_furnace FROM {TABLE} WHERE {where}
        ORDER BY created DESC,id DESC LIMIT ? OFFSET ?""",(*args,size,index*size)).fetchall()
    return {"rows":[dict(r) for r in rows],"total":total,"page":index,"pages":pages,"counts":counts}
