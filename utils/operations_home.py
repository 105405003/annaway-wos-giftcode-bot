"""Read-only, guild-scoped data for the operations landing page.

Roster membership and scope are required. Optional sources fail independently,
so an unavailable journal cannot turn into a misleading zero or hide reviews.
"""
from collections import Counter
from contextlib import closing
import sqlite3
import time

from utils.gift_dashboard import GiftDashboardStore, table_exists
from utils.gift_redemption_v2 import SUCCESS_STATUSES, normalize_state
from utils.member_management_v2 import RosterError
from utils.ops_dashboard import OpsDashboardStore
from utils.player_portal import PlayerStore


def _state(value):
    try:
        return normalize_state(value)
    except (OverflowError, ValueError):
        return None


def _batches(values):
    values = list(values)
    for start in range(0, len(values), 250):
        yield values[start:start + 250]


def _rank(row):
    return -row["count"], str(row["name"] or "").casefold(), row["aid"], row.get("code", "")


def _empty_queue():
    return {"available": False, "counts": Counter(), "unreadable": 0, "overdue": 0, "stale": 0}


class OperationsHomeStore:
    def __init__(self, dashboard=None):
        self.dashboard = dashboard or GiftDashboardStore()
        self.roster = self.dashboard.roster
        self.players = PlayerStore(roster=self.roster)
        self.ops = OpsDashboardStore(self.dashboard)

    def _roster(self, guild, allowed):
        names, current, missing = {}, {}, Counter()
        with self.roster.connect() as conn:
            for aid, name in conn.execute(
                "SELECT alliance_id,name FROM roster_alliances.alliance_list WHERE discord_server_id=?",
                (guild,),
            ):
                if allowed is None or aid in allowed:
                    names[aid] = name
            # The roster uses text alliance IDs. Only fetch IDs + state for the
            # current scope. Player identifiers never leave collect().
            for aids in _batches(names):
                placeholders = ",".join("?" * len(aids))
                rows = conn.execute(
                    f"SELECT alliance,fid,kid FROM users WHERE alliance IN ({placeholders})",
                    tuple(str(aid) for aid in aids),
                )
                for alliance, fid, kid in rows:
                    aid, state = int(alliance), _state(kid)
                    current[fid] = (aid, state)
                    if state is None:
                        missing[aid] += 1
        missing_rows = [{"aid": aid, "name": names[aid], "count": n} for aid, n in missing.items()]
        return names, current, sorted(missing_rows, key=_rank)

    def _unknown(self, current, names):
        # Same semantics as MonitorStore.snapshot. Only settled unknown outcomes
        # count, even if older than 24 hours or outside the recent catalogue.
        groups = Counter()
        with closing(self.dashboard.connect()) as conn:
            conn.execute("BEGIN")
            if not table_exists(conn, "annaway_claims"):
                return None, []
            for fids in _batches(current):
                placeholders = ",".join("?" * len(fids))
                claims = conn.execute(
                    "SELECT fid,alliance_id,kid,giftcode FROM annaway_claims "
                    f"WHERE status='OUTCOME_UNKNOWN' AND fid IN ({placeholders})",
                    fids,
                )
                for fid, aid, kid, code in claims:
                    current_aid, state = current[fid]
                    if state is not None and current_aid == aid and state == _state(kid):
                        if not isinstance(code, str) or not code.strip():
                            return None, []
                        groups[aid, code] += 1
        rows = [{"aid": aid, "name": names[aid], "code": code, "count": n}
                for (aid, code), n in groups.items()]
        return sum(groups.values()), sorted(rows, key=_rank)

    def unknown_details(self, guild, aid, code, allowed=None):
        """Private drill-down. Match exactly the claims counted on the home.

        The standard gift view deliberately fences outstanding submissions and
        transferred accounts. Those are not settled, local unknown outcomes.
        Preserve even archived codes here, without enabling new work.
        """
        alliance, members = self.roster.members(guild, aid, allowed)
        by_fid = {r["fid"]: r for r in members}
        details = []
        with closing(self.dashboard.connect()) as conn:
            conn.execute("BEGIN")
            listed = table_exists(conn, "gift_codes") and bool(conn.execute(
                "SELECT 1 FROM gift_codes WHERE giftcode=?", (code,)).fetchone())
            for fid, state in conn.execute(
                "SELECT fid,kid FROM annaway_claims WHERE alliance_id=? AND giftcode=? "
                "AND status='OUTCOME_UNKNOWN' ORDER BY fid", (aid, code)
            ):
                member = by_fid.get(fid)
                if member and _state(state) is not None and _state(member["kid"]) == _state(state):
                    details.append(dict(member, status="OUTCOME_UNKNOWN", state=_state(state)))
        return {"alliance": alliance, "total": len(details), "details": details, "listed": listed}

    def _latest(self):
        with closing(self.dashboard.connect()) as conn:
            rows = conn.execute(
                "SELECT giftcode,date FROM gift_codes WHERE validation_status='validated' "
                "AND typeof(giftcode)='text' AND length(trim(giftcode))>0 "
                "ORDER BY date DESC,giftcode LIMIT 3"
            )
            return [{"code": code, "date": date} for code, date in rows]

    def _coverage(self, current, latest):
        """Count distinct holders for the displayed codes in this roster only.

        A successful FID stays redeemed after a transfer. A pending claim or
        an unsuccessful attempt is never proof of receipt. Use one read
        transaction and bounded groups across the same sources as the details.
        """
        counts = {item["code"]: 0 for item in latest}
        if not counts or not current:
            return counts
        with closing(self.dashboard.connect()) as conn:
            conn.execute("BEGIN")
            tables = ["user_giftcodes"]
            tables.extend(t for t in ("annaway_claims", "gift_redemption_attempts")
                          if table_exists(conn, t))
            for batch in _batches(current):
                values = (*batch, *counts, *sorted(SUCCESS_STATUSES))
                match = " AND ".join(f"{column} IN ({','.join('?' for _ in group)})"
                                     for column, group in (("fid", batch), ("giftcode", counts),
                                                           ("status", SUCCESS_STATUSES)))
                # Only constant table names and placeholders are interpolated.
                query = " UNION ".join(f"SELECT fid,giftcode FROM {table} WHERE {match}"
                                       for table in tables)
                seen = set()
                for fid, code in conn.execute(query, values * len(tables)):
                    if code in counts and fid in current and (fid, code) not in seen:
                        counts[code] += 1
                        seen.add((fid, code))
        return counts

    def _queue(self, guild, scope, now):
        queue = self.ops.queue_snapshot(guild, scope, now=now)
        if not queue["available"]:
            return _empty_queue()
        return {
            "available": True, "counts": queue["counts"], "unreadable": queue["unreadable"],
            "overdue": sum(job["state"] == "queued" and job["due"] is not None and now - job["due"] > 1800
                           for job in queue["jobs"]),
            "stale": sum(job["state"] == "running" and job["updated"] is not None and now - job["updated"] > 7200
                         for job in queue["jobs"]),
        }

    def collect(self, guild, allowed=None):
        if guild is None:
            raise RosterError("請在伺服器開啟營運首頁。")
        now = time.time()
        names, current, missing_rows = self._roster(guild, allowed)
        scope = set(names)
        data = {
            "scope": scope, "members": len(current), "missing_rows": missing_rows,
            "missing": sum(row["count"] for row in missing_rows),
            "players": 0, "moves": 0, "waiting_moves": 0, "unknown": 0, "unknown_rows": [],
            "queue": _empty_queue(), "latest": [], "coverage": None, "now": now,
        }
        if not scope:
            return data

        try:
            self.players.assert_ready()
            data["players"] = len(self.players.review_rows(guild, scope, now=now))
        except (RosterError, sqlite3.Error):
            data["players"] = None
        try:
            # Transfer requests are created lazily. A pending request visible
            # from both sides is a single item in the existing review list.
            moves = self.roster.pending_requests(guild, scope)
            data["moves"] = len(moves)
            data["waiting_moves"] = sum(
                all(row[side + "_by"] is not None for side in row["sides"]) for row in moves
            )
        except sqlite3.Error:
            data["moves"] = data["waiting_moves"] = None
        try:
            data["unknown"], data["unknown_rows"] = self._unknown(current, names)
        except sqlite3.Error:
            data["unknown"] = None
        try:
            data["queue"] = self._queue(guild, scope, now)
        except sqlite3.Error:
            data["queue"] = _empty_queue()
        try:
            data["latest"] = self._latest()
        except sqlite3.Error:
            data["latest"] = None

        if data["latest"]:
            try:
                data["coverage"] = self._coverage(current, data["latest"])
            except sqlite3.Error:
                # Keep the code picker available, never turn a failed read into zero.
                pass

        # Check current guild ownership outside the roster read transaction.
        if {row["alliance_id"] for row in self.roster.alliances_for(guild, allowed)} != scope:
            raise RosterError("聯盟管理範圍已變更，請重新整理。")
        return data
