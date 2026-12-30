"""Shared reply routing for private management panels.

A Discord component's deferred message update targets its source message.
Setting ephemeral=True alone does NOT make that source private.
"""
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from utils.panel_navigation import prepare_panel


def taipei_time():
    try:
        return ZoneInfo("Asia/Taipei")
    except ZoneInfoNotFoundError:
        # Some minimal hosts have no IANA database. These panels display
        # contemporary bot activity, for which Taiwan uses UTC+08 year-round.
        return timezone(timedelta(hours=8), "Taipei")


TZ = taipei_time()


def private_origin(interaction):
    return bool(getattr(getattr(getattr(interaction, "message", None), "flags", None), "ephemeral", False))


async def defer_private(interaction):
    """Acknowledge slow reads without exposing a private management panel."""
    if not interaction.response.is_done() and hasattr(interaction.response, "defer"):
        if private_origin(interaction):
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)


async def render_private(interaction, *, embed, view, allowed_mentions):
    prepared = prepare_panel(view)
    kwargs = dict(embed=embed, view=view, allowed_mentions=allowed_mentions)
    if interaction.response.is_done():
        response_type = getattr(getattr(interaction.response, "type", None), "name", None)
        # Legacy callers can arrive after a public-source message update was
        # deferred. Its original response is the public message, not a new DM.
        if response_type in {"deferred_message_update", "message_update"} and not private_origin(interaction):
            await interaction.followup.send(ephemeral=True, **kwargs)
        else:
            await interaction.edit_original_response(content=None, **kwargs)
    elif private_origin(interaction):
        await interaction.response.edit_message(content=None, **kwargs)
    else:
        await interaction.response.send_message(ephemeral=True, **kwargs)
    if prepared:
        nav, version = prepared
        nav.version = version


def fit_text(value, limit):
    """Bound final rendered copy, including escaped Markdown and ellipsis."""
    value = str(value)
    return value if len(value) <= limit else value[:limit-1] + "…"


def visible_lines(lines, limit=1024):
    """Never cut a record in half or silently omit rows on a Discord embed."""
    lines = list(lines)
    if len("\n".join(lines)) <= limit:
        return "\n".join(lines)
    for count in range(len(lines)-1, -1, -1):
        suffix = f"另有 {len(lines)-count} 筆，請使用下方選單查看。"
        result = "\n".join(lines[:count] + [suffix])
        if len(result) <= limit:
            return result
    return fit_text(f"共 {len(lines)} 筆，請使用下方選單。", limit)
