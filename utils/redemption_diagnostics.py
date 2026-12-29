"""Read-only member diagnosis. Unknown responses are deliberately not retryable."""
from collections import Counter
from utils.gift_dashboard import LABELS, eligible_status
from utils.gift_redemption_v2 import SUCCESS_STATUSES

FILTERS = {"all": "全部", "unheld": "尚未確認已領", "new": "無紀錄", "retry": "可重試", "review": "待處理"}
# Unknown/legacy transmissions precede routine work. The raw unrecognized status
# never becomes a Discord option or gets echoed back to users.
OTHER = "OTHER_STATUS"
REASONS = {
    k: LABELS[k] for k in (
        "OUTCOME_UNKNOWN", "LEGACY_REVIEW", "NO_STATE", "STATE_MISMATCH",
        "ROLE_NOT_EXIST", "ACCESS_DENIED", "SIGN_ERROR", "TIMEOUT_RETRY",
        "CONNECTION_ERROR", "DB_UNAVAILABLE", "UNKNOWN_API_RESPONSE",
        "LOGIN_EXPIRED_MID_PROCESS", "TIME_ERROR", "CDK_NOT_FOUND", "USAGE_LIMIT",
        "TOO_SMALL_SPEND_MORE", "TOO_POOR_SPEND_MORE", "TOO_POOR_SPEND_MORE_VIP",
        "NO_LONGER_ELIGIBLE", "ERROR", "NO_RECORD", "SUCCESS", "RECEIVED",
        "SAME TYPE EXCHANGE"
    )
}
REASONS[OTHER] = "其他／未知狀態"
ORDER = {key: index for index, key in enumerate(REASONS)}

def reason_key(row):
    value = row.get("status")
    return value if isinstance(value, str) and value in REASONS else OTHER

def reason_label(row):
    return REASONS[reason_key(row)]

def select_rows(rows, mode="all", state=None, query=""):
    if mode not in FILTERS:
        raise ValueError("invalid diagnostic filter")
    query = str(query or "").strip().casefold()
    result = []
    for row in rows:
        status = reason_key(row)
        if state is not None and row["state"] != state:
            continue
        if mode == "unheld" and status in SUCCESS_STATUSES:
            continue
        if mode == "new" and status != "NO_RECORD":
            continue
        if mode == "retry" and not eligible_status(status, "retry"):
            continue
        if mode == "review" and (status in SUCCESS_STATUSES or status == "NO_RECORD"):
            continue
        if query and query not in str(row["fid"]) and query not in str(row.get("nickname") or "").casefold() and query != ("#"+str(row["state"])):
            continue
        result.append(row)
    return sorted(result, key=lambda r: (ORDER[reason_key(r)], r["state"] is None,
        r["state"] or 0, str(r.get("nickname") or "").casefold(), r["fid"]))

def reason_counts(rows):
    counts = Counter(reason_key(row) for row in rows)
    return [(key, counts[key]) for key in REASONS if counts[key]]

def next_step(reason):
    if reason == "OUTCOME_UNKNOWN":
        return "先向玩家核對遊戲結果；禁止自動重送。"
    if reason == "LEGACY_REVIEW":
        return "舊紀錄缺少可確認的州別或聯盟資訊；請核對後處理。"
    if reason in {"NO_STATE", "STATE_MISMATCH", "ROLE_NOT_EXIST"}:
        return "先核對 FID、州別或角色資料，不應直接重送。"
    if eligible_status(reason, "retry"):
        return "屬暫時性錯誤；符合條件時可由中心的重試功能處理。"
    if reason == "NO_RECORD":
        return "目前沒有兌換紀錄；僅有效碼且資料合格者可首次兌換。"
    if reason in SUCCESS_STATUSES:
        return "已有領取紀錄，不需再兌換。"
    return "先核對錯誤原因或遊戲條件；不列入自動重試。"
