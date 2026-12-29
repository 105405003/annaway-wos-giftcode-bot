"""Phase 18 guild-scoped, versioned alert preferences and bilingual issue wording."""
from collections import namedtuple
from utils.gift_dashboard import table_exists

Preferences=namedtuple("Preferences","language level revision")
DEFAULT=Preferences("zh","all",0)
LANGUAGES={"zh","en"}
LEVELS={"all","critical"}
TABLE="annaway_alert_preferences"

def ensure(c):
    c.execute("""CREATE TABLE IF NOT EXISTS annaway_alert_preferences(
        guild_id INTEGER PRIMARY KEY,
        language TEXT NOT NULL CHECK(language IN ('zh','en')),
        level TEXT NOT NULL CHECK(level IN ('all','critical')),
        revision INTEGER NOT NULL CHECK(revision>0)
    )""")

def read(c,guild):
    if not table_exists(c,TABLE):return DEFAULT
    row=c.execute("SELECT language,level,revision FROM annaway_alert_preferences WHERE guild_id=?",(guild,)).fetchone()
    if row is None:return DEFAULT
    if row[0] not in LANGUAGES or row[1] not in LEVELS or not isinstance(row[2],int) or row[2]<1:
        raise ValueError("Invalid alert preferences")
    return Preferences(*row)

def write(c,guild,language,level,expected=None):
    if not isinstance(guild,int) or guild<=0 or language not in LANGUAGES or level not in LEVELS:raise ValueError("Invalid alert preference")
    ensure(c)
    old=read(c,guild)
    if expected is not None and old!=expected:return False
    if (old.language,old.level)==(language,level):return True
    c.execute("""INSERT INTO annaway_alert_preferences VALUES(?,?,?,?)
        ON CONFLICT(guild_id) DO UPDATE SET language=excluded.language,level=excluded.level,revision=excluded.revision""",
        (guild,language,level,old.revision+1))
    return True

ISSUES={
 "queue_unavailable":("critical","持久化工作資料不可讀","Durable queue data is unavailable"),
 "queue_unreadable":("critical","部分工作內容無法讀取","Some job payloads cannot be read"),
 "unknown":("critical","{n} 筆送出結果不明（禁止自動重送）","{n} unknown redemption outcomes (do not automatically resend)"),
 "api_errors":("review","近24小時有 {n} 筆 API 拒絕、簽章或未知回應紀錄（請檢查）","{n} API access/signature/unknown response records in the past 24 hours (review)"),
 "overdue":("critical","{n} 批工作逾期超過30分鐘且處理器未運行","{n} jobs overdue by over 30 minutes while worker inactive"),
 "stale":("review","{n} 批執行超過2小時（請檢查是否限流或卡住）","{n} jobs running over 2 hours (review throttling or stalled processing)"),
 "recovery":("critical","自動恢復排程已停止或失敗","Automatic recovery schedule stopped or failed"),
 "validation":("critical","定期驗證排程已停止或失敗","Periodic validation schedule stopped or failed"),
 "sources":("review","{n} 個本地收碼設定需要檢查","{n} local intake configurations need review"),
}

def message(record,language="zh"):
    severity,zh,en=ISSUES[record["kind"]]
    return (en if language=="en" else zh).format(n=record.get("count",0))

def filtered(records,prefs):
    return [r for r in records if prefs.level=="all" or ISSUES[r["kind"]][0]=="critical"]
