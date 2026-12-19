# Disbott

**Zero-trust encrypted split-volume backups to Discord Forum channels on Windows.**

Disbott packages large files and folders into AES-256 encrypted **7-Zip** split volumes (950 MiB safe default under Discord Nitro's 1 GB limit), stores per-archive generated passwords in **Bitwarden**, uploads chunks through your own **Discord Web** session (automated via Playwright or manual DevTools Console JS), tracks every uploaded segment with a **passive official Discord Bot**, and automates one-click retrieval, SHA-256 verification, and decryption.

---

## Features

- **Zero-Trust Encryption & Integrity**: Compresses and encrypts archives with 7-Zip (`-t7z -mhe=on`), verifies every archive with `7z t`, and computes 8 MB-chunked SHA-256 hashes before upload.
- **Bitwarden Password Vault**: Generates high-entropy per-archive passwords via `bw generate` and stores them as Bitwarden Login items (`username = <archive>.7z`).
- **Forum-First Upload Pipeline**: Uploads `.staging.json` and `.7z.NNN` volumes into a Discord Forum channel (`type=15`/`16`) as a dedicated post, supporting both **Playwright Chromium automation** and **manual DevTools Console JS paste** (`Ctrl+Shift+I`) on `https://discord.com/app`.
- **Passive Official Tracker Bot**: Listens to channel and thread messages using an official Bot Token (`Message Content Intent`), detects missing/duplicate/deleted chunks, and exports `<archive>.index.json`.
- **Resumable Retrieval & Decryption**: Refreshes expired Discord CDN links via the Bot API, resumes interrupted downloads with HTTP `Range`, verifies SHA-256 checksums, retrieves the Bitwarden password, and extracts with `7z x`.
- **Windows Security Hardening**:
  - Bot token, tracker state, and retrieval state encrypted at rest via **Windows DPAPI**.
  - Optional **Argon2id** (or `scrypt` fallback) app lock with brute-force lockout and idle/minimize auto-lock.
  - **Private Title Mode** to obfuscate Forum post titles and archive filenames, plus path-stripped `.staging.json` manifests.
  - Secrets passed strictly via `stdin` or transient subprocess `env` (never CLI arguments) and scrubbed from `logs/`.

---

## Architecture

Disbott separates responsibilities across three components so your Discord account never uses self-bot user tokens in Python:

```mermaid
flowchart LR
    A["Local App (disbott)<br/>7-Zip + Bitwarden + DPAPI"] -->|1. Stage & Serve| B["LocalUploadServer<br/>127.0.0.1 (ephemeral port)"]
    B -->|2. Manifest & Chunks| C["Discord Web Session<br/>Playwright or DevTools JS"]
    C -->|3. User Paste Upload| D["Discord Forum Channel"]
    D -->|4. Passive Observation| E["Tracker Bot (discord.py)<br/>Bot Token"]
    E -->|5. Export .index.json| A
```

| Component | Role | Auth / Transport |
|---|---|---|
| **Local App (`disbott`)** | Staging, Bitwarden vault, `LocalUploadServer`, retrieval & extraction | Windows DPAPI, `bw.exe`, `7z.exe` |
| **Browser Uploader (`uploader.py` / `browser_runner.py`)** | Pastes staged files into Discord Web Forum posts | Your own browser session + token-authenticated `127.0.0.1` bridge |
| **Tracker Bot (`disbott/bot/`)** | Passively records message permalinks, flags gaps/duplicates, exports `.index.json` | Official Discord Bot Token (`Message Content Intent`) |

---

## Prerequisites (Windows)

1. **Windows 10/11** with **Python 3.11+**
2. **7-Zip** (`winget install 7zip.7zip`)
3. **Bitwarden CLI** (`winget install Bitwarden.CLI`, then `bw login`)
4. **Node.js** *(optional, only needed to run the JS DOM unit test)*
5. **Discord Bot** (created in the [Discord Developer Portal](https://discord.com/developers/applications)):
   - Enable **Message Content Intent** under **Bot → Privileged Gateway Intents**.
   - Invite the bot to your server with `View Channels`, `Send Messages`, `Send Messages in Threads`, `Read Message History`, and `Attach Files` permissions.
   - Create a **Forum channel** in your server to store backup posts.

---

## Installation

Run the PowerShell setup script to check tools, create `.venv`, install Python dependencies, and install Playwright Chromium:

```powershell
.\setup_tools.ps1
```

Or install manually:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
.\.venv\Scripts\playwright.exe install chromium
```

---

## Quick Start

### Desktop GUI

Double-click `Launch_Disbott.bat` or run:

```powershell
.\.venv\Scripts\python.exe run_gui.py
```

The app opens in a native window (pywebview + Edge WebView2, built into Windows 10/11) with four pages:
1. **Backup** — Pick a file or folder, then Encrypt & stage → Upload to Discord → Verify & clean up.
2. **Restore** — Pick a tracked backup (or import `<archive>.index.json`) and download, verify and decrypt it.
3. **Archives** — Every backup the tracker bot has seen; Scan Discord rebuilds the list on a new PC.
4. **Settings** — Bot token, Forum channel link, chunk size, Bitwarden item naming, auto-lock, and pre-flight checks.

The sidebar shows the tracker bot, Bitwarden and 7-Zip status (click to start the bot or unlock Bitwarden).
If pywebview or the built UI (`disbott/web/dist`) is missing, `run_gui.py` shows an error explaining how to fix it.

#### Changing the UI

The UI is a React + shadcn/ui (Base UI) + Tailwind app in `disbott/web/`. The built files in
`disbott/web/dist/` are committed, so running Disbott does not need Node.js. After editing the UI:

```powershell
cd disbott\web
npm install
npm run dev     # browser preview with fake data at http://localhost:5173
npm run build   # rebuild disbott/web/dist for the desktop app
```

### CLI

```powershell
# 1. View the built-in setup guide
.\.venv\Scripts\python.exe -m disbott guide

# 2. Save Bot Token (DPAPI-encrypted) and target Forum channel
.\.venv\Scripts\python.exe -m disbott config --bot-token "YOUR_BOT_TOKEN"
.\.venv\Scripts\python.exe -m disbott config --channel-url "https://discord.com/channels/GUILD_ID/CHANNEL_ID"

# Or auto-discover servers/channels and generate a bot invite link
.\.venv\Scripts\python.exe -m disbott discover --open-invite

# 3. Verify environment readiness
.\.venv\Scripts\python.exe -m disbott preflight --discord

# 4. Encrypt, stage, and upload to Discord Web
.\.venv\Scripts\python.exe -m disbott stage "D:\Backups\MyFolder" --name MyBackup --upload

# 5. Run the passive Tracker Bot (in a separate terminal or via GUI)
.\.venv\Scripts\python.exe run_bot.py

# 6. Inspect exported index & clean local staging once 100% verified
.\.venv\Scripts\python.exe -m disbott inspect "$env:LOCALAPPDATA\Disbott\bot_data\indexes\MyBackup.index.json" --clean-staging

# 7. Retrieve, verify SHA-256, and decrypt back to disk
.\.venv\Scripts\python.exe -m disbott restore "$env:LOCALAPPDATA\Disbott\bot_data\indexes\MyBackup.index.json"
```

---

## CLI Commands & Bot Slash Commands

<details>
<summary>CLI Subcommands (<code>python -m disbott &lt;command&gt;</code>)</summary>

| Command | Description |
|---|---|
| `preflight` | Check 7-Zip, Bitwarden CLI, disk space, and Discord bot connectivity |
| `config` | Set Bot Token, Guild/Channel ID or URL, chunk size (`--chunk-mb`), `--private-title`, and paths |
| `discover` | Verify Bot Token, print OAuth2 invite URL, and list accessible Guilds/Forum channels |
| `stage <source>` | Encrypt and split a file/folder with Bitwarden + 7-Zip (`--upload`, `--manual-console`, `--private-title`) |
| `upload <target>` | Upload an existing `<archive>.staging.json` or job folder to Discord Web |
| `inspect <index>` | Inspect an exported `.index.json` and optionally `--clean-staging` |
| `restore <index>` | Download chunks, refresh CDN URLs, verify SHA-256, and decrypt via Bitwarden + 7-Zip |
| `bot` | Run the Discord Archive Tracker Bot |
| `guide` | Print the step-by-step setup guide |

</details>

### Discord Bot Slash Commands

- `/track <archive_name> <total_chunks>` — Manually register an expected chunk count if `.staging.json` was not uploaded.
- `/status [archive_name]` — Show uploaded count, missing segments, duplicates, and message links.
- `/scan [limit]` — Scan recent channel/thread history to catch up on chunks uploaded while the bot was offline.
- `/export <archive_name>` — Export and download `<archive_name>.index.json` directly in Discord.

---

## Repository Layout

```text
Disbott/
├── disbott/
│   ├── bot/              # Passive Tracker Bot, state persistence, in-process BotRunner
│   ├── auth.py           # Argon2id/scrypt app lock & DPAPI auth store
│   ├── bitwarden.py      # Bitwarden CLI wrapper (stdin/env secret passing)
│   ├── browser_runner.py # Playwright Discord Web upload automation
│   ├── cli.py            # Rich CLI entrypoints
│   ├── config.py         # Config & executable discovery
│   ├── discord_api.py    # Guild/Forum/Thread discovery & CDN URL refresh
│   ├── downloader.py     # Resumable HTTP Range chunk downloader
│   ├── dpapi.py          # Windows DPAPI encryption helpers
│   ├── web/              # React + shadcn/ui desktop UI (built into web/dist)
│   ├── web_api.py        # Python bridge the web UI calls (pywebview js_api)
│   ├── web_gui.py        # Native pywebview window + event pump
│   ├── retrieval.py      # End-to-end download, SHA-256 check, and 7z extraction
│   ├── sevenzip.py       # 7-Zip CLI wrapper (stdin password handling)
│   ├── staging.py        # Bitwarden + 7-Zip staging pipeline & rollback
│   └── uploader.py       # Hardened LocalUploadServer & DevTools Console JS generator
├── docs/WIKI.md          # Developer architecture & platform invariants
├── tests/                # pytest suite + Node.js JS DOM tests
├── Launch_Disbott.bat    # Windows GUI launcher
├── setup_tools.ps1       # Windows environment & dependency setup
├── run_gui.py            # GUI entrypoint (.venv auto-re-exec)
└── run_bot.py            # Standalone Bot entrypoint (.venv auto-re-exec)
```

---

## Testing

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

The test suite includes unit, security, Playwright runner, and Node.js DevTools JS DOM tests (`tests/test_uploader_js_dom.mjs`).

## Where your secrets live

Config (DPAPI-encrypted bot token), `auth.json`, `bot_data/`, `browser_profile/`, `logs/` and default `staging/`/`restore/` folders are stored in a per-user data folder **outside the git checkout**: `%LOCALAPPDATA%\Disbott` on Windows (`~/.local/share/disbott` elsewhere). Set `DISBOTT_HOME` to choose another location. Files left in the repo folder by older versions are moved there automatically on first launch.
