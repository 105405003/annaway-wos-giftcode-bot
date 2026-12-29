"""Guided setup for both new and existing alliances."""
import logging
import secrets
import sqlite3

import discord

from .member_hub import COLOR, clean, notice, permission_scope, HubSession
from .gift_hub import full_admin, GiftSession
from utils.alliance_setup import AllianceSetupStore
from utils.health_monitor import inspect_channel
from utils.member_management_v2 import RosterError

log=logging.getLogger(__name__)
STORE=AllianceSetupStore()


class AllianceSetupView(discord.ui.View):
    def __init__(self,interaction,aid=None,name=None,kid=None):
        super().__init__(timeout=600)
        self.owner=interaction.user.id
        self.guild=interaction.guild_id
        self.aid=aid
        self.name=name
        self.kid=kid
        self.finished=False
        self.token=secrets.token_hex(4)
        self.expected=None
        self.intake=self.progress=None
        self.shared_only=False
        allowed=self.authorize(interaction)
        if aid is not None:
            self.expected=STORE.load(self.guild,aid,allowed)
            self.name,self.intake,self.progress,enabled=self.expected
            self.shared_only=bool(enabled and self.intake is None)
        else:
            self.name,self.kid=STORE.identity(name,kid)

    def authorize(self,interaction):
        allowed=permission_scope(interaction,self.owner,self.guild)
        if not full_admin(interaction):
            raise RosterError("只有管理員可修改聯盟設定。")
        return allowed

    def validate_channel(self,interaction,cid,purpose):
        info=inspect_channel(interaction.client,cid,self.guild,purpose)
        channel=info["channel"]
        if not isinstance(channel,discord.TextChannel) or info["status"]!="ok":
            raise RosterError("請選擇本伺服器可用的文字頻道；機器人須能查看、發送訊息與嵌入內容，收碼另需讀取歷史。")
        if not channel.permissions_for(interaction.user).view_channel:
            raise RosterError("你沒有查看此頻道的權限。")
        return channel

    def line(self,interaction,cid,purpose):
        if cid is None:
            return "僅用共用碼庫（不綁本地收碼）" if purpose=="intake" and self.shared_only else "尚未選擇"
        try:
            return "#"+clean(self.validate_channel(interaction,cid,purpose).name,60)
        except RosterError:
            return "原設定不可確認，請重新選擇或清除"

    def button(self,label,action,row,style=discord.ButtonStyle.secondary,disabled=False):
        item=discord.ui.Button(label=label,style=style,row=row,disabled=disabled,custom_id=f"annaway_setup:{self.token}:{action}")
        async def callback(i):
            await self.action(i,action)
        item.callback=callback
        self.add_item(item)

    def selector(self,label,purpose,row):
        item=discord.ui.ChannelSelect(placeholder=label,channel_types=[discord.ChannelType.text],
            min_values=1,max_values=1,row=row,custom_id=f"annaway_setup:{self.token}:{purpose}")
        async def callback(i):
            await self.action(i,purpose,item.values[0].id)
        item.callback=callback
        self.add_item(item)

    async def interaction_check(self,interaction):
        try:
            self.authorize(interaction)
            return True
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "無法確認管理權限。")
            return False

    async def on_error(self,interaction,error,item):
        log.error("Alliance setup component error: %s",type(error).__name__)
        await notice(interaction,"設定精靈遇到錯誤；請重新開啟確認已儲存的狀態。")

    async def show(self,interaction,initial=False):
        self.authorize(interaction)
        self.clear_items()
        new=self.aid is None
        embed=discord.Embed(title=f"{clean(self.name)}｜{'建立聯盟' if new else '設定精靈'}",
            description=("選擇頻道並決定是否開啟自動兌換；按下儲存才會建立聯盟。" if new else
                         "選擇頻道並確認自動兌換；按下儲存前不會修改既有設定。"),color=COLOR)
        if new:
            embed.add_field(name="參考州別",value=f"#{self.kid}" if self.kid else "未指定",inline=False)
        embed.add_field(name="收碼方式",value=self.line(interaction,self.intake,"intake")+"\n可指定頻道（與其他聯盟共用），或僅接收共用碼庫；後者需有其他有效收碼來源。",inline=False)
        embed.add_field(name="進度頻道",value=self.line(interaction,self.progress,"progress")+"\n顯示兌換進度與結果。可與收碼頻道或其他聯盟共用。",inline=False)
        before="尚未建立" if new else ("已啟用" if self.expected[3] else "已停用")
        embed.add_field(name="自動兌換",value=f"目前：{before}\n啟用後會依現有佇列與排程處理；停用不會取消已送出請求。",inline=False)
        self.selector("選擇收碼頻道","intake",0)
        self.selector("選擇進度頻道","progress",1)
        self.button("兩者使用目前頻道","current",2,disabled=not isinstance(interaction.channel,discord.TextChannel))
        self.button("僅用共用碼庫","shared",2,style=discord.ButtonStyle.primary if self.shared_only else discord.ButtonStyle.secondary)
        self.button("清除收碼","clear_intake",2,disabled=self.intake is None and not self.shared_only)
        self.button("清除進度","clear_progress",2,disabled=self.progress is None)
        self.button("儲存並啟用","enable",3,discord.ButtonStyle.success,disabled=(self.intake is None and not self.shared_only) or self.progress is None)
        self.button("儲存但停用","disable",3)
        self.button("取消","cancel",4)
        embed.set_footer(text="未確認不會送出兌換請求；稍後可從禮品碼中心重新設定。")
        kwargs=dict(embed=embed,view=self,allowed_mentions=discord.AllowedMentions.none())
        if initial:
            await interaction.response.send_message(ephemeral=True,**kwargs)
        else:
            await interaction.response.edit_message(**kwargs)

    async def action(self,interaction,action,value=None):
        try:
            allowed=self.authorize(interaction)
            if self.finished:
                if action=="members":
                    hub=HubSession(interaction)
                    hub.aid=self.aid
                    await hub.show(interaction)
                elif action=="gifts":
                    hub=GiftSession(interaction.client.get_cog("GiftOperations"),interaction)
                    hub.aid=self.aid
                    await hub.show(interaction)
                else:
                    await notice(interaction,"此設定已完成，請重新開啟。")
                return
            if action=="cancel":
                self.finished=True
                self.stop()
                await interaction.response.edit_message(embed=discord.Embed(title="已取消",description="未儲存任何變更。",color=COLOR),view=None)
                return
            if action in {"intake","progress"}:
                self.validate_channel(interaction,value,action)
                setattr(self,action,int(value))
                if action=="intake":
                    self.shared_only=False
            elif action=="current":
                cid=interaction.channel.id
                self.validate_channel(interaction,cid,"intake")
                self.validate_channel(interaction,cid,"progress")
                self.intake=self.progress=cid
                self.shared_only=False
            elif action=="shared":
                self.intake=None
                self.shared_only=True
            elif action in {"clear_intake","clear_progress"}:
                setattr(self,action.removeprefix("clear_"),None)
                if action=="clear_intake":
                    self.shared_only=False
            elif action in {"enable","disable"}:
                for purpose in ("intake","progress"):
                    cid=getattr(self,purpose)
                    if cid is not None:
                        self.validate_channel(interaction,cid,purpose)
                enabled=action=="enable"
                if self.aid is None:
                    self.aid=STORE.create(self.guild,self.name,self.kid,self.intake,self.progress,enabled,allowed,shared_only=self.shared_only)
                else:
                    STORE.save(self.guild,self.aid,self.expected,self.intake,self.progress,enabled,allowed,shared_only=self.shared_only)
                self.finished=True
                self.clear_items()
                self.button("前往成員中心","members",0)
                self.button("前往禮品碼中心","gifts",0)
                embed=discord.Embed(title=f"{clean(self.name)}｜設定已儲存",color=discord.Color.green(),
                    description=f"自動兌換：{'已啟用' if enabled else '已停用'}\n收碼：{self.line(interaction,self.intake,'intake')}\n進度：{self.line(interaction,self.progress,'progress')}")
                if not enabled:
                    embed.description+="\n可稍後重新開啟設定精靈，確認後啟用。"
                await interaction.response.edit_message(embed=embed,view=self,allowed_mentions=discord.AllowedMentions.none())
                return
            else:
                raise RosterError("未知操作，請重新開啟設定精靈。")
            await self.show(interaction)
        except (RosterError,sqlite3.Error) as exc:
            await notice(interaction,str(exc) if isinstance(exc,RosterError) else "資料庫無法儲存設定，請重新開啟確認。")


async def open_alliance_setup(interaction,aid=None,name=None,kid=None):
    try:
        await AllianceSetupView(interaction,aid,name,kid).show(interaction,initial=True)
    except (RosterError,sqlite3.Error) as exc:
        await notice(interaction,str(exc) if isinstance(exc,RosterError) else "無法開啟設定精靈，請稍後重試。")
