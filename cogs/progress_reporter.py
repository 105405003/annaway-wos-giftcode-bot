"""One editable progress embed per code, guild and reporting channel/group."""
import asyncio
import time
from collections import OrderedDict
from datetime import datetime,timezone
import discord
from utils.progress_reports import ProgressStore

def safe(value,limit=60):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(value).replace("\n"," ")[:limit]))

def render(data,individual=False):
    total,held=data["total"],data["held"]
    q=data["queue"]
    counts=q["counts"]
    active=counts.get("queued",0)+counts.get("running",0)
    complete=total>0 and held==total
    color=discord.Color.blue() if active else (discord.Color.green() if complete else discord.Color.orange())
    title="禮品碼｜聯盟進度" if individual else "禮品碼｜共用頻道進度"
    embed=discord.Embed(title=title,color=color,timestamp=datetime.now(timezone.utc))
    pct=f"{held/total:.1%}" if total else "—"
    populated=[r for r in data["rows"] if r["total"]>0]
    empty=len(data["rows"])-len(populated)
    embed.description=f"**{safe(data['code'])}**\n已領取 **{held}/{total}**（{pct}）\n有成員聯盟 {data['complete']}/{len(populated)} 全員已領｜空聯盟 {empty}"
    if not populated:
        embed.description+="\n尚無成員可統計。"
    if data["validation"]!="validated":
        embed.description+="\n此碼未驗證或已無效；僅顯示本機歷史。"
    if q["available"]:
        queue=f"等待 {counts.get('queued',0)}｜執行 {counts.get('running',0)}｜近24小時歷史待確認 {counts.get('attention',0)}"
    else:
        queue="任務資料不可用，請至 /gifts 確認。"
    if q["unreadable"]:
        queue+="\n部分工作資料不可讀。"
    embed.add_field(name="工作佇列",value=queue,inline=False)
    if any(data[k] for k in ("new","retry","missing_unheld","other","unknown")):
        embed.add_field(name="尚未全員領取的原因",value=f"無紀錄 {data['new']}｜暫時失敗 {data['retry']}｜待補州 {data['missing_unheld']}｜其他 {data['other']}（結果不明 {data['unknown']}）",inline=False)
    rows=sorted(populated,key=lambda r:(r["complete"],str(r["name"] or "").casefold(),r["aid"]))
    lines=[]
    for r in rows[:20]:
        status="✅" if r["complete"] else ("🔄" if r["running"] else ("⏳" if r["queued"] else "○"))
        lines.append(f"{status} {safe(r['name'],25)} · {r['held']}/{r['total']}"+("（自動停用）" if not r["auto"] else ""))
    for i in range(0,len(lines),8):
        embed.add_field(name="聯盟進度" if i==0 else "聯盟進度（續）",value="\n".join(lines[i:i+8]),inline=False)
    if len(rows)>20:
        embed.add_field(name="更多聯盟",value=f"另有 {len(rows)-20} 個聯盟，請到 /gifts 查閱完整名單。",inline=False)
    if empty:
        names=[safe(r["name"],25) for r in data["rows"] if r["total"]==0]
        embed.add_field(name=f"尚無成員的聯盟（{empty}）",value="、".join(names[:20])[:950]+(f" 等 {empty} 個" if empty>20 else ""),inline=False)
    embed.set_footer(text="目前名單；已領不等於本次新成功。空佇列不等於人人已領。")
    return embed

class ProgressReporter:
    def __init__(self,bot,store=None):
        self.bot=bot
        self.store=store or ProgressStore()
        self.lock=asyncio.Lock()
        self.updated=OrderedDict()

    async def publish(self,guild,aid,code,*,force=False):
        if not guild or not aid or not isinstance(code,str) or not code:
            return
        async with self.lock:
            routes=self.store.routes(self.bot,guild)
            if aid not in routes:
                return
            channel,scope=routes[aid]
            key=(guild,channel.id,code,scope)
            now=time.monotonic()
            if not force and now-self.updated.get(key,-1000000)<20:
                return
            self.updated[key]=now
            self.updated.move_to_end(key)
            if len(self.updated)>256:
                self.updated.popitem(last=False)
            aids={a for a,(c,s) in routes.items() if c.id==channel.id and s==scope}
            known,message_id=self.store.reference(key)
            if known and message_id is None:
                return
            data=await asyncio.to_thread(self.store.snapshot,guild,aids,code)
            current=self.store.routes(self.bot,guild)
            current_aids={a for a,(c,s) in current.items() if c.id==channel.id and s==scope}
            if current_aids!=aids or aid not in current_aids:
                return
            embed=render(data,bool(scope))
            kwargs=dict(embed=embed,allowed_mentions=discord.AllowedMentions.none())
            if known:
                await asyncio.wait_for(channel.get_partial_message(message_id).edit(**kwargs),8)
                return True
            elif self.store.reserve(key):
                msg=await asyncio.wait_for(channel.send(**kwargs),8)
                self.store.save_reference(key,msg.id)
                return True

async def publish_progress(cog,guild,aid,code,*,force=False):
    reporter=getattr(cog,"progress_reporter",None)
    if reporter is None:
        return
    try:
        return await reporter.publish(guild,aid,code,force=force)
    except Exception as exc:
        cog.logger.warning("GiftOps: Phase 10 notification unavailable; redemption unchanged: %s",type(exc).__name__)
