"""Read-only, guild-scoped multi-alliance operations summaries.

Current roster coverage uses the existing redemption classifications.
Queue state is read from the durable database, never the memory snapshot.
Historical attention is not counted as a current failed member.
"""
import json
import math
import time
from collections import Counter
from contextlib import closing

from utils.gift_dashboard import GiftDashboardStore, table_exists
from utils.gift_redemption_v2 import SUCCESS_STATUSES, RETRYABLE_STATUSES, normalize_state
from utils.member_management_v2 import RosterError, positive

OPS_FILTERS={"all","incomplete","disabled","complete"}
JOB_STATES={"queued","running","attention"}


def safe_number(value):
    try:
        number=float(value)
        return number if math.isfinite(number) and number>=0 else None
    except (TypeError,ValueError,OverflowError):
        return None


def summarize_alliance(result, code):
    total=result["total"]
    counts=result.get("counts",Counter())
    held=sum(counts.get(status,0) for status in SUCCESS_STATUSES) if code else None
    new=counts.get("NO_RECORD",0)
    retry=sum(counts.get(status,0) for status in RETRYABLE_STATUSES)
    missing=counts.get("NO_STATE",0)
    other=total-held-new-retry-missing if held is not None else None
    return {"aid":result["alliance"]["alliance_id"],"name":result["alliance"]["name"],
            "total":total,"missing":result["missing"],"auto":result["auto"],"held":held,
            "new":new,"retry":retry,"missing_unheld":missing,"other":other,
            "unknown":counts.get("OUTCOME_UNKNOWN",0),
            "complete":held is not None and total>0 and held==total}


def filter_alliances(rows, mode):
    if mode not in OPS_FILTERS:
        raise RosterError("未知聯盟篩選。")
    if mode=="disabled":
        return [r for r in rows if not r["auto"]]
    if mode=="complete":
        return [r for r in rows if r["complete"]]
    if mode=="incomplete":
        return [r for r in rows if r["held"] is not None and r["held"]<r["total"]]
    return list(rows)


class OpsDashboardStore:
    def __init__(self, dashboard=None):
        self.dashboard=dashboard or GiftDashboardStore()

    def _scoped_alliances(self,guild,allowed):
        if guild is None:
            raise RosterError("請在伺服器中開啟營運總覽。")
        return self.dashboard.roster.alliances_for(guild,allowed)

    def queue_snapshot(self,guild,allowed=None,code=None,now=None):
        """Return current active jobs and attention records updated in the past 24 h.

        Never show shared/global or other-guild jobs, raw JSON, actors or FIDs.
        """
        now=time.time() if now is None else now
        names={r["alliance_id"]:r["name"] for r in self._scoped_alliances(guild,allowed)}
        jobs=[]
        counts=Counter()
        unreadable=0
        with closing(self.dashboard.connect()) as conn:
            conn.execute("BEGIN")
            if not table_exists(conn,"annaway_jobs"):
                return {"available":False,"jobs":[],"counts":counts,"unreadable":0}
            aids=list(names)
            for start in range(0,len(aids),200):
                chunk=aids[start:start+200]
                sql="SELECT id,alliance_id,state,reason,due,updated,retries,payload FROM annaway_jobs WHERE guild_id=? AND alliance_id IN ("+",".join("?"*len(chunk))+") AND (state IN ('queued','running') OR (state='attention' AND updated>=?))"
                for jid,aid,state,reason,due,updated,retries,payload in conn.execute(sql,(guild,*chunk,now-86400)):
                    if state not in JOB_STATES:
                        continue
                    try:
                        data=json.loads(payload)
                        if not isinstance(data,dict) or data.get("alliance_id")!=aid or data.get("expected_guild")!=guild:
                            raise ValueError("invalid scope")
                        job_code=data.get("giftcode")
                        if not isinstance(job_code,str) or not job_code:
                            raise ValueError("invalid code")
                    except (ValueError,TypeError):
                        unreadable+=1
                        # Keep malformed jobs visible only in the all-code summary.
                        job_code=None
                    if code is not None and job_code!=code:
                        continue
                    counts[state]+=1
                    jobs.append({"id":jid,"aid":aid,"name":names[aid],"state":state,"reason":reason,
                                 "code":job_code,"due":safe_number(due),"updated":safe_number(updated),
                                 "retries":int(retries) if isinstance(retries,int) and retries>=0 else 0})
        def order(r):
            if r["state"]=="running":
                return (0,r["updated"] or 0,r["id"])
            if r["state"]=="queued":
                return (1,r["due"] if r["due"] is not None else float("inf"),r["id"])
            return (2,-(r["updated"] or 0),-r["id"])
        jobs.sort(key=order)
        return {"available":True,"jobs":jobs,"counts":counts,"unreadable":unreadable}

    def collect(self,guild,allowed=None,code=None,state=None,now=None):
        if state is not None:
            state=positive(state,"州別")
        alliances=self._scoped_alliances(guild,allowed)
        codes=self.dashboard.codes() if alliances else []
        code_map={r["code"]:r for r in codes}
        if code not in code_map:
            code=next((r["code"] for r in codes if r["validation"]=="validated"),codes[0]["code"] if codes else None)
        rows=[]
        for alliance in alliances:
            aid=alliance["alliance_id"]
            result=self.dashboard.overview(guild,aid,code,allowed)
            if state is not None:
                if code is not None:
                    counts=result["states"].get(state,Counter())
                    result=dict(result,counts=counts,total=sum(counts.values()),missing=0)
                else:
                    _,members=self.dashboard.roster.members(guild,aid,allowed)
                    result=dict(result,total=sum(normalize_state(r["kid"])==state for r in members),missing=0)
                if not result["total"]:
                    continue
            rows.append(summarize_alliance(result,code))
        queue_scope={row["aid"] for row in rows}
        queue=self.queue_snapshot(guild,queue_scope,code,now)
        by_aid={}
        for job in queue["jobs"]:
            by_aid.setdefault(job["aid"],Counter())[job["state"]]+=1
        for row in rows:
            q=by_aid.get(row["aid"],Counter())
            row["queued"]=q.get("queued",0) if queue["available"] else None
            row["running"]=q.get("running",0) if queue["available"] else None
        total=sum(r["total"] for r in rows)
        return {"code":code,"state":state,"codes":codes,"validation":code_map[code]["validation"] if code is not None else None,
                "rows":rows,"total":total,"auto":sum(r["auto"] for r in rows),
                "held":sum(r["held"] for r in rows) if code is not None else None,
                "complete":sum(r["complete"] for r in rows),"missing":sum(r["missing"] for r in rows),
                "new":sum(r["new"] for r in rows),"retry":sum(r["retry"] for r in rows),
                "missing_unheld":sum(r["missing_unheld"] for r in rows),
                "other":sum(r["other"] or 0 for r in rows),
                "unknown":sum(r["unknown"] for r in rows),"queue":queue}
