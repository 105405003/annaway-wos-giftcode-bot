# Annaway WOS Redeemer

在 Discord 管理《寒霜啟示錄》的聯盟成員、禮品碼與兌換進度。由 Annaway Studio 維護。

## 在 Discord 開始使用

- `/player`　登記角色、查看申請進度與自己的兌換紀錄。
- `/operations`　查看多個聯盟的禮品碼進度與優先處理建議。
- `/gifts`　查看單一禮品碼的兌換結果與待確認名單。
- `/members`　搜尋成員、確認州別或管理名單。

管理功能依伺服器與聯盟權限開放。需要協助時，請聯絡機器人管理員，勿在公開頻道張貼成員名單或憑證。

## Quick Start

```bash
# Install
python -m venv bot_venv
bot_venv\Scripts\activate  # Windows
# or: source bot_venv/bin/activate  # Linux/Mac
pip install -r requirements.txt

# Configure
cp bot_config.env.example bot_config.env
# Edit bot_config.env with your Discord token

# Run
python main.py
```

**Important:** Create `Annaway_Admin` and `Annaway_Manager` roles in your Discord server before using the bot.

## Documentation

- **[Complete Setup Guide](README_ANNAWAY.md)** - Full installation and configuration
- **[Refactoring Documentation](ANNAWAY_REFACTORING.md)** - Technical details of changes
- **[Permission System](PERMISSION_SYSTEM.md)** - Role-based access control
- **[Guild Isolation](migrations/002_complete_guild_isolation.sql)** - Multi-guild architecture

## Key Features

- 🏰 Alliance management per Discord server
- 👥 Member tracking and management
- 🎁 Automatic gift code redemption
- 📊 Statistics and reporting
- 🔐 Simple role-based permissions
- 🌍 Multi-guild data isolation

## ⏰ Gift Code Refresh Schedule

Gift codes are refreshed **twice per day**:

- **00:00 UTC** (08:00 Taiwan time / UTC+8)
- **12:00 UTC** (20:00 Taiwan time / UTC+8)

The bot automatically validates and updates gift code status at these times.

## 🧹 Maintenance

### Cleaning Temporary ZIP Files on Server

After multiple deployments, temporary ZIP files may accumulate on the VM. To clean them:

```bash
# Remove ZIP files from home directory
find ~ -maxdepth 2 -type f -name "wos_bot*.zip" -delete
find ~ -maxdepth 2 -type f -name "hotfix*.zip" -delete

# Remove ZIP files from bot directory
find ~/wos_bot -type f -name "*.zip" -delete
```

**Note:** Always keep a backup of your database before cleaning or updating:

```bash
cp -r ~/wos_bot/db/ ~/wos_bot_backup_$(date +%Y%m%d)/
```

## Migration from Original

If you're upgrading from the original bot:

1. Back up your database: `cp -r db/ db_backup/`
2. Run migration: `python migrations/001_add_guild_isolation.py`
3. Create required Discord roles: `Annaway_Admin`, `Annaway_Manager`
4. Verify guild isolation: Test in multiple servers

## License and attribution

Annaway WOS Redeemer is a modified derivative maintained by Annaway Studio.
See the [original project and author credits](ANNAWAY_NOTICE.md) and [license terms](LICENSE).

---

**Maintained by Annaway Studio**

For issues with Annaway WOS Redeemer, please open a GitHub issue.
