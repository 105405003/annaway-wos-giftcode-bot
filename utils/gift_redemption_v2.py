"""Annaway compatibility helpers for the state-aware redemption protocol.

Based on the state-aware API contract in whiteout-project/bot v2.3.1,
cogs/gift_redemption.py (original project: Reloisback). See LICENSE.
No CAPTCHA handling, player discovery, or automatic state guessing.
"""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

SUCCESS_STATUSES = frozenset(("SUCCESS", "RECEIVED", "SAME TYPE EXCHANGE"))
INVALID_CODE_STATUSES = frozenset(("TIME_ERROR", "CDK_NOT_FOUND", "USAGE_LIMIT"))
RETRYABLE_STATUSES = frozenset(("TIMEOUT_RETRY", "CONNECTION_ERROR", "DB_UNAVAILABLE"))


def normalize_state(value):
    """Accept a positive integer state from the existing roster, never guess."""
    if isinstance(value, bool) or value is None:
        return None
    s = str(value).strip()
    return int(s) if s.isascii() and s.isdecimal() and int(s) > 0 else None


def classify_response(http_status, body):
    """Classify a documented upstream response; unknown responses are not invalid codes."""
    if http_status in (401, 403):
        return "ACCESS_DENIED"
    if http_status == 429 or 500 <= http_status <= 599:
        return "TIMEOUT_RETRY"
    if not isinstance(body, dict) or not 200 <= http_status <= 299:
        return "UNKNOWN_API_RESPONSE"
    msg = str(body.get("msg", "")).strip().rstrip(".").upper()
    try:
        err = int(body.get("err_code"))
    except (ValueError, TypeError):
        err = None
    if msg == "SUCCESS":
        return "SUCCESS"
    if err == 40001 and "NOT EXIST" in msg:
        return "ROLE_NOT_EXIST"
    if "SIGN ERROR" in msg:
        return "SIGN_ERROR"
    if msg == "NOT LOGIN":
        return "LOGIN_EXPIRED_MID_PROCESS"
    return {
        ("RECEIVED", 40008): "RECEIVED",
        ("SAME TYPE EXCHANGE", 40011): "SAME TYPE EXCHANGE",
        ("TIME ERROR", 40007): "TIME_ERROR",
        ("CDK NOT FOUND", 40014): "CDK_NOT_FOUND",
        ("USED", 40005): "USAGE_LIMIT",
        ("TIMEOUT RETRY", 40004): "TIMEOUT_RETRY",
        ("TOO FREQUENT", 40019): "TIMEOUT_RETRY",
        ("USER INFO ERROR", 40020): "STATE_MISMATCH",
        ("STOVE_LV ERROR", 40006): "TOO_SMALL_SPEND_MORE",
        ("RECHARGE_MONEY ERROR", 40017): "TOO_POOR_SPEND_MORE",
        ("RECHARGE_MONEY_VIP ERROR", 40018): "TOO_POOR_SPEND_MORE",
    }.get((msg, err), "UNKNOWN_API_RESPONSE")


def retry_after_seconds(value, now=None):
    """Respect Retry-After (seconds or an HTTP date); never shorten server cooldown."""
    if value is None:
        return 0.0
    try:
        return max(0.0, float(int(str(value).strip())))
    except (ValueError, TypeError, OverflowError):
        try:
            target = parsedate_to_datetime(str(value))
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            return max(0.0, (target - (now or datetime.now(timezone.utc))).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 0.0


def fill_missing_member_states(conn, alliance_id, state):
    """Fill only unknown/invalid states within one explicitly selected alliance.

    Caller must first verify admin permission, guild ownership and explicit
    confirmation that the chosen state is accurate for every missing member.
    No existing valid state is overwritten.
    """
    state = normalize_state(state)
    if state is None:
        raise ValueError("A positive verified state is required")
    rows = conn.execute("SELECT fid, kid FROM users WHERE alliance = ?", (str(alliance_id),)).fetchall()
    changed = 0
    with conn:
        for fid, old in rows:
            if normalize_state(old) is None:
                cursor = conn.execute(
                    "UPDATE users SET kid = ? WHERE fid = ? AND alliance = ? AND kid IS ?",
                    (state, fid, str(alliance_id), old),
                )
                changed += cursor.rowcount
    return changed
