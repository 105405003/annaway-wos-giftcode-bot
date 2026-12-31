"""Private support pages opened from the Annaway settings menu."""
import discord
from discord.ext import commands

from i18n_manager import _
from permission_manager import permission_manager
from utils.messages import help_message

PROJECT_DOCS = "https://github.com/105405003/annaway-wos-giftcode-bot/blob/annaway-v2-development"


def private_source(interaction):
    return bool(getattr(getattr(interaction.message, "flags", None), "ephemeral", False))


async def notice(interaction, message):
    send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    await send(message, ephemeral=True)


class SupportOperations(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def show_support_menu(self, interaction, *, owner_id, guild_id):
        view = SupportView(self.bot, owner_id, guild_id)
        await view.show(interaction)


class SupportView(discord.ui.View):
    def __init__(self, bot, owner_id, guild_id, *, about=False):
        super().__init__(timeout=600)
        self.bot = bot
        self.owner_id = owner_id
        self.guild_id = guild_id
        self.about = about
        self.button("help" if about else "about",
                    _("request_support" if about else "about_project", "SUPPORT_OPS"), self.switch)
        self.button("back", "返回主選單", self.back)

    def button(self, action, label, callback):
        item = discord.ui.Button(label=label, custom_id="annaway_support:" + action,
                                 style=discord.ButtonStyle.secondary, row=0)
        item.callback = callback
        self.add_item(item)

    async def allowed(self, interaction):
        if (self.guild_id is None or interaction.guild_id != self.guild_id
                or interaction.user.id != self.owner_id):
            await notice(interaction, "請在原伺服器使用 `/settings` 開啟自己的選單。")
            return False
        if (not getattr(interaction.user, "roles", None)
                or not permission_manager.has_permission(interaction.user, "settings_access")):
            await notice(interaction, "你目前沒有開啟設定的權限，請聯絡伺服器管理員。")
            return False
        return True

    async def switch(self, interaction):
        view = SupportView(self.bot, self.owner_id, self.guild_id, about=not self.about)
        await view.show(interaction)

    async def show(self, interaction):
        if not await self.allowed(interaction):
            return
        embed = self.about_embed() if self.about else discord.Embed(
            title=_("support_operations", "MENU"), description=help_message(), color=discord.Color.blue()
        )
        embed.set_footer(text="選單逾時請重新輸入 /settings")
        data = dict(embed=embed, view=self, allowed_mentions=discord.AllowedMentions.none())
        if interaction.response.is_done():
            await interaction.followup.send(ephemeral=True, **data)
        elif private_source(interaction):
            await interaction.response.edit_message(content=None, **data)
        else:
            await interaction.response.send_message(ephemeral=True, **data)

    @staticmethod
    def about_embed():
        return discord.Embed(
            title="關於 Annaway WOS Redeemer",
            description=(
                "由 Annaway Studio 維護。\n\n"
                "・多伺服器與多聯盟管理\n"
                "・禮品碼自動兌換、持久化佇列及防重複處理\n"
                "・共用頻道智慧通知及系統監控\n\n"
                f"[授權]({PROJECT_DOCS}/LICENSE) · "
                f"[第三方聲明]({PROJECT_DOCS}/ANNAWAY_NOTICE.md)"
            ),
            color=discord.Color.green(),
        )

    async def back(self, interaction):
        if not await self.allowed(interaction):
            return
        alliance = self.bot.get_cog("Alliance")
        if alliance is None or interaction.response.is_done():
            await notice(interaction, "請使用 `/settings` 重新開啟主選單。")
            return
        await alliance._show_settings_menu(interaction, from_button=private_source(interaction))


async def setup(bot):
    await bot.add_cog(SupportOperations(bot))
