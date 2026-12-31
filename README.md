**English** · [فارسی](README.fa.md)

<img src="docs/icon.png" width="120" alt="Verna SSH Bot">

# Verna SSH Bot

Manage your Linux servers from Telegram, over SSH and SFTP. Admins only, private chat only. The bot's interface is in Persian.

> This bot is a remote shell on your servers. Anyone who holds the bot token and `secret.key` controls all of them.

| Area | What it does |
|---|---|
| Dashboard | CPU, RAM, swap, disk, load, uptime, failed services, busiest processes |
| Terminal | Runs what you type and keeps the current folder; long output becomes a file |
| Files | Browse, view, upload, download, rename, delete, download a folder as an archive |
| Services | Status, logs, start, stop and restart, limited to a list you allow |
| Live log | `journalctl` or any command, updated in place every 3 seconds |
| Firewall | List, open and close ports; the SSH port is never closed |
| Custom buttons | Your own frequent commands, run once or live |

## Security

- Server credentials are encrypted with Fernet. The key is a separate file, `secret.key`.
- Host keys are pinned on first connection. If one changes, the connection is refused with a warning.
- Messages that contain a password or key are deleted right away.
- Anyone who is not an admin is ignored and written to `audit.log`.

## Install

```bash
git clone https://github.com/VernaTeam/verna-ssh-bot.git /opt/sshbot && cd /opt/sshbot
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
cp .env.example .env && nano .env      # BOT_TOKEN and ADMIN_IDS
chmod 600 .env
./venv/bin/python bot.py
```

To keep it running, use the included `sshbot.service` unit.

## Limits

- Interactive programs such as `nano` and `htop` are not supported.
- Telegram's cloud API allows 20 MB from you to the bot and 50 MB back. A local Bot API server raises both.

Most modules have an offline self-test: `python -m db`, `python -m crypto` and so on.

Built with Python, aiogram 3 and asyncssh.

MIT © 2026 Verna
