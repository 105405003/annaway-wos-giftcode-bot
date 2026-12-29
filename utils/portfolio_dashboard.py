"""Phase 16/17 bounded, read-only multi-code operational snapshot.

Counts are member-code pairs, not unique players; a validated code is only a
historical validation. The authoritative single-code classification is reused.
No game requests, scheduling, notifications or database writes.
"""
from collections import Counter
from contextlib import closing
import time

from utils.gift_dashboard import GiftDashboardStore
from utils.gift_redemption_v2 import SUCCESS_STATUSES, RETRYABLE_STATUSES, normalize_state
from utils.member_management_v2 import RosterError, positive
from utils.ops_dashboard import OpsDashboardStore

CODE_PAGE=5
PAIR_KEYS=("held","new","retry","missing","unknown","other")
PAIR_GROUPS={
    "unknown":("OUTCOME_UNKNOWN",),
    "identity":("NO_STATE","STATE_MISMATCH","ROLE_NOT_EXIST"),
    "legacy":("LEGACY_REVIEW",),
    "retry":tuple(sorted(RETRYABLE_STATUSES)),
    "new":("NO_RECORD",),
}
PRIORITY={"unknown":0,"identity":2,"legacy":2,"auto_off":2,"missing_state":2,
          "queue_unavailable":1,"queue_malformed":1,"overdue":1,"schedule_recovery":1,"schedule_validation":1,
          "stale":2,"attention":2,"retry":3,"other":2,"new":4}

def pair_summary(counts):
    result={"held":sum(counts.get(x,0) for x in SUCCESS_STATUSES),
            "new":counts.get("NO_RECORD",0),"retry":sum(counts.get(x,0) for x in RETRYABLE_STATUSES),
            "missing":counts.get("NO_STATE",0),"unknown":counts.get("OUTCOME_UNKNOWN",0)}
    result["other"]=sum(counts.values())-sum(result.values())
    return result

def _issue(kind, count, aid=None, name=None, code=None, reasons=()):
    return {"kind":kind,"priority":PRIORITY[kind],"count":count,"aid":aid,
            "name":name,"code":code,"reasons":tuple(reasons)}

def recommended_actions(rows, pairs, queue, *, state=None):
    """No actions are executed; derive explicit evidence, avoid false outages."""
    issues=[]
    for r in rows:
        if r["total"] and not r["auto"]:
            issues.append(_issue("auto_off",r["total"],r["aid"],r["name"]))
        if r["missing"]:
            issues.append(_issue("missing_state",r["missing"],r["aid"],r["name"]))
    for p in pairs:
        counts=p["counts"]
        accounted=set(SUCCESS_STATUSES)
        for kind,reasons in PAIR_GROUPS.items():
            actual=[x for x in reasons if counts.get(x,0)]
            n=sum(counts[x] for x in actual);accounted.update(reasons)
            if n:
                issues.append(_issue(kind,n,p["aid"],p["name"],p["code"],actual))
        other=sum(n for k,n in counts.items() if k not in accounted)
        if other:
            issues.append(_issue("other",other,p["aid"],p["name"],p["code"]))
    if not queue["available"]:
        issues.append(_issue("queue_unavailable",1))
    else:
        if queue["unreadable"]:issues.append(_issue("queue_malformed",queue["unreadable"]))
        if queue["counts"].get("attention"):
            issues.append(_issue("attention",queue["counts"]["attention"]))
    return order_issues(issues)

def order_issues(issues):
    return sorted(issues,key=lambda r:(r["priority"],-r["count"],str(r["name"] or "").casefold(),
                                      r["aid"] or 0,r["code"] or "",r["kind"]))

def technical_actions(data,runtime):
    """Observe current worker/schedule + scoped durable age; no outage inference."""
    if not data["scope"]:return []
    q=data["queue"];result=[]
    if q["available"]:
        if q["overdue"] and runtime["ready"] is True and not runtime["worker"]:
            result.append(_issue("overdue",q["overdue"]))
        if q["stale"]:result.append(_issue("stale",q["stale"]))
    if runtime["ready"] is True:
        for kind in ("recovery","validation"):
            if runtime[kind]["status"] in {"stopped","failed"}:
                result.append(_issue("schedule_"+kind,1))
    return result

class PortfolioStore:
    def __init__(self,dashboard=None):
        self.dashboard=dashboard or GiftDashboardStore()
        self.ops=OpsDashboardStore(self.dashboard)

    def collect(self,guild,allowed=None,code_page=0,state=None):
        if guild is None:raise RosterError("請在伺服器開啟營運工作台。")
        if state is not None:state=positive(state,"州別")
        roster=self.dashboard.roster
        # Read complete scoped roster once; aggregate only, no personal fields returned.
        with roster.connect() as r:
            alliances=[dict(x) for x in r.execute("SELECT alliance_id,name FROM roster_alliances.alliance_list WHERE discord_server_id=? ORDER BY name,alliance_id",(guild,)) if allowed is None or x["alliance_id"] in allowed]
            members={}
            for a in alliances:
                m=[dict(x) for x in r.execute("SELECT fid,nickname,kid,furnace_lv FROM users WHERE alliance=?",(str(a["alliance_id"]),))]
                members[a["alliance_id"]]=[x for x in m if state is None or normalize_state(x["kid"])==state]
        # Keep all-code queue counts scope-local and independent of current code/state page.
        scope={a["alliance_id"] for a in alliances}
        rows=[];pairs=[];codes=[];catalogue=Counter();page=0;pages=1
        if scope:
            with closing(self.dashboard.connect()) as c:
                c.execute("BEGIN")
                for v,n in c.execute("SELECT validation_status,COUNT(*) FROM gift_codes GROUP BY validation_status"):
                    catalogue[v or "pending"]+=n
                valid=catalogue.get("validated",0)
                pages=max(1,(valid+CODE_PAGE-1)//CODE_PAGE);page=max(0,min(int(code_page),pages-1))
                code_rows=c.execute("SELECT giftcode,date FROM gift_codes WHERE validation_status='validated' ORDER BY date DESC,giftcode LIMIT ? OFFSET ?",(CODE_PAGE,page*CODE_PAGE)).fetchall()
                totals={code:Counter() for code,date in code_rows}
                for a in alliances:
                    aid=a["alliance_id"];m=members[aid]
                    base=self.dashboard.snapshot_overview(c,a,m,None)
                    summary=Counter()
                    for code,date in code_rows:
                        result=self.dashboard.snapshot_overview(c,a,m,code)
                        counts=result["counts"];stats=pair_summary(counts);summary.update(stats);totals[code].update(stats)
                        pairs.append({"aid":aid,"name":a["name"],"code":code,"total":len(m),
                                      "counts":counts,**stats})
                    rows.append({"aid":aid,"name":a["name"],"total":len(m),"missing":base["missing"],"auto":base["auto"],
                                 "opportunities":len(m)*len(code_rows),**{k:summary[k] for k in PAIR_KEYS}})
                total=sum(r["total"] for r in rows)
                codes=[{"code":code,"date":date,"total":total,**{k:totals[code][k] for k in PAIR_KEYS}} for code,date in code_rows]
        now=time.time()
        queue=self.ops.queue_snapshot(guild,scope,now=now) if scope else {"available":False,"counts":Counter(),"unreadable":0,"jobs":[]}
        queue_by_aid={}
        for job in queue["jobs"]:
            queue_by_aid.setdefault(job["aid"],Counter())[job["state"]]+=1
        for row in rows:
            row["queued"]=queue_by_aid.get(row["aid"],{}).get("queued",0) if queue["available"] else None
            row["running"]=queue_by_aid.get(row["aid"],{}).get("running",0) if queue["available"] else None
        # Recheck current bindings, not only the caller's role, after all reads.
        if {a["alliance_id"] for a in roster.alliances_for(guild,allowed)}!=scope:
            raise RosterError("聯盟管理範圍已變更，請重新整理。")
        totals={k:sum(r[k] for r in rows) for k in PAIR_KEYS}
        issues=recommended_actions(rows,pairs,queue,state=state) if scope else []
        overdue=sum(j["state"]=="queued" and j["due"] is not None and now-j["due"]>1800 for j in queue["jobs"])
        stale=sum(j["state"]=="running" and j["updated"] is not None and now-j["updated"]>7200 for j in queue["jobs"])
        return {"rows":rows,"codes":codes,"catalogue":{"validated":catalogue["validated"],"pending":catalogue["pending"],"invalid":catalogue["invalid"]},
                "code_page":page,"code_pages":pages,"state":state,"members":sum(r["total"] for r in rows),
                "empty":sum(r["total"]==0 for r in rows),"auto":sum(r["auto"] for r in rows),
                "missing_states":sum(r["missing"] for r in rows),"opportunities":sum(r["opportunities"] for r in rows),
                "totals":totals,"queue":{"available":queue["available"],"counts":queue["counts"],"unreadable":queue["unreadable"],"overdue":overdue,"stale":stale},
                "issues":issues,"scope":scope}
