import discord
from discord.ext import commands
from i18n_manager import i18n, _

class SupportOperations(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def show_support_menu(self, interaction: discord.Interaction):
        support_menu_embed = discord.Embed(
            title=_("support_operations", "MENU"),
            description=(
                f"{_('please_select_operation', 'SUPPORT_OPS')}\n\n"
                f"**{_('available_operations', 'SUPPORT_OPS')}**\n"
                f"{_('separator', 'SUPPORT_OPS')}\n"
                f"📝 **{_('request_support', 'SUPPORT_OPS')}**\n"
                f"└ {_('get_help_support', 'SUPPORT_OPS')}\n\n"
                f"ℹ️ **{_('about_project', 'SUPPORT_OPS')}**\n"
                f"└ {_('project_information', 'SUPPORT_OPS')}\n"
                f"{_('separator', 'SUPPORT_OPS')}"
            ),
            color=discord.Color.blue()
        )

        view = SupportView(self)
        
        try:
            await interaction.response.edit_message(embed=support_menu_embed, view=view)
        except discord.errors.InteractionResponded:
            await interaction.message.edit(embed=support_menu_embed, view=view)

    async def show_support_info(self, interaction: discord.Interaction):
        support_embed = discord.Embed(
            title="Annaway｜使用支援",
            description=(
                "有操作或兌換問題，請聯絡此機器人的管理員。\n"
                "回報時請提供操作名稱、發生時間及錯誤訊息；勿提供 Bot Token 或其他憑證。\n\n"
                "**管理工具**\n"
                "・`/gifts`：禮品碼總覽、成員診斷與持久化任務\n"
                "・`/members`：聯盟成員管理\n"
                "・`/settings`：聯盟與機器人設定\n\n"
                "[Annaway 專案及說明](https://github.com/105405003/annaway-wos-giftcode-bot)"
            ),
            color=discord.Color.blue()
        )
        await interaction.response.send_message(embed=support_embed, ephemeral=True)

class SupportView(discord.ui.View):
    def __init__(self, cog):
        super().__init__()
        self.cog = cog

    @discord.ui.button(
        label=_("request_support", "SUPPORT_OPS"),
        emoji="📝",
        style=discord.ButtonStyle.primary,
        custom_id="request_support"
    )
    async def support_request_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.show_support_info(interaction)

    @discord.ui.button(
        label=_("about_project", "SUPPORT_OPS"),
        emoji="ℹ️",
        style=discord.ButtonStyle.primary,
        custom_id="about_project"
    )
    async def about_project_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        about_embed = discord.Embed(
            title="關於 Annaway WOS Redeemer",
            description=(
                "Annaway Studio 維護的自訂版本。\n\n"
                "・多伺服器與多聯盟管理\n"
                "・禮品碼自動兌換、持久化佇列及防重複處理\n"
                "・共用頻道智慧通知及系統監控\n\n"
                "[專案文件](https://github.com/105405003/annaway-wos-giftcode-bot) · "
                "[授權](https://github.com/105405003/annaway-wos-giftcode-bot/blob/annaway-v2-development/LICENSE) · "
                "[第三方聲明](https://github.com/105405003/annaway-wos-giftcode-bot/blob/annaway-v2-development/ANNAWAY_NOTICE.md)"
            ),
            color=discord.Color.green()
        )
        await interaction.response.send_message(embed=about_embed, ephemeral=True)

    @discord.ui.button(
        label=_("main_menu", "GENERAL"),
        emoji="🏠",
        style=discord.ButtonStyle.secondary,
        custom_id="main_menu"
    )
    async def main_menu_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            alliance_cog = self.cog.bot.get_cog("Alliance")
            if alliance_cog:
                # 正確的寫法：調用內部方法並標記來自按鈕
                await alliance_cog._show_settings_menu(interaction, from_button=True)
            else:
                embed = discord.Embed(
                    title="Annaway｜主選單",
                    description="請使用 `/settings` 指令進入主選單",
                    color=discord.Color.blue()
                )
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except Exception as e:
            print(f"Error in support main_menu_button: {e}")
            embed = discord.Embed(
                title="Annaway｜主選單",
                description="請使用 `/settings` 指令進入主選單",
                color=discord.Color.blue()
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)

async def setup(bot):
    await bot.add_cog(SupportOperations(bot))