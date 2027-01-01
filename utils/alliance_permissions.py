"""Persistent Manager restrictions; zero is reserved, never a real alliance ID.

Legacy role-only Managers (no rows) retain their existing current-guild access.
A revoked last grant retains a zero row, so an explicit empty scope cannot
silently become the legacy default. No schema migration is required.
"""
import sqlite3

NO_ALLIANCE = 0


def explicit_scope(conn: sqlite3.Connection, actor: int):
    """None = no explicit restriction; a set (including empty) = restricted."""
    rows = conn.execute(
        "SELECT alliances_id FROM adminserver WHERE admin=?", (actor,)
    ).fetchall()
    if not rows:
        return None
    return {row[0] for row in rows if type(row[0]) is int and row[0] > 0}


def revoke_alliance_grants(conn: sqlite3.Connection, alliance_id: int, actor=None):
    """Remove one alliance's grants, preserving explicitly empty scopes atomically.

    Pass actor to revoke just that person's grant; omit it when deleting an
    alliance. BEGIN IMMEDIATE acquires SQLite's write lock before checking
    for the final grant. The marker and deletion commit or roll back together. The caller
    must provide a connection with no pending unrelated writes.
    """
    if type(alliance_id) is not int or alliance_id <= 0:
        raise ValueError("聯盟 ID 無效。")
    if conn.in_transaction:
        raise sqlite3.OperationalError("Permission revocation needs a clean transaction.")
    where = "alliances_id=?"
    grant_where = "grant_row.alliances_id=?"
    params = (alliance_id,)
    if actor is not None:
        where += " AND admin=?"
        grant_where += " AND grant_row.admin=?"
        params += (actor,)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            f"""INSERT INTO adminserver(admin, alliances_id)
                SELECT DISTINCT grant_row.admin, ?
                FROM adminserver AS grant_row
                WHERE {grant_where}
                  AND NOT EXISTS (
                    SELECT 1 FROM adminserver AS remaining
                    WHERE remaining.admin=grant_row.admin
                      AND remaining.alliances_id<>?
                  )""",
            (NO_ALLIANCE, *params, alliance_id),
        )
        removed = conn.execute(f"DELETE FROM adminserver WHERE {where}", params).rowcount
        conn.execute("COMMIT")
        return removed
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
