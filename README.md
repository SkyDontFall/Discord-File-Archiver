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
  - **Argon2id** (or `scrypt` fallback) app password with brute-force lockout and idle/minimize auto-lock.
  - Bot token and tracker state encrypted with **Windows DPAPI plus a key unwrapped by the app password**, so another program running as you cannot read them while Disbott is locked. Retrieval state uses plain DPAPI.
  - Private files (`config.json`, `auth.json`, `bot_data/`, the Playwright profile) get an **owner-only ACL** when they are created.
  - **Trusted uploaders**: only files posted by your own Discord account count as uploaded, so another forum member cannot fake an upload and get your only local copy deleted.
  - **Private Title Mode** (on by default for new installs) hides source names in Forum post titles and archive filenames, and the exact source size.
  - The **source SHA-256 is never posted on Discord**: a hash of a well-known file would prove what the backup contains. It stays in the Bitwarden notes and in the local `.staging.json`, and a restore reads it from Bitwarden. Posts made by older versions still contain it, so delete and re-upload those backups if that matters to you. Do not post files from the staging folder by hand: the `.staging.json` there is the private copy.
  - Secrets passed strictly via `stdin` or transient subprocess `env` (never CLI arguments) and scrubbed from `logs/`.
  - The desktop window runs under a strict Content Security Policy and cannot navigate away from the local UI.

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

> **Discord Terms of Service.** The upload step drives *your own* Discord account in a browser
> (Playwright, or a script pasted into the DevTools console). Discord's Terms of Service do not allow
> automating user accounts, so using it may get your account limited or banned. The tracker bot is a
> normal bot account and is not affected. Use Disbott at your own risk, and keep backups elsewhere too.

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
.\.venv\Scripts\python.exe -m pip install --require-hashes -r requirements.lock
.\.venv\Scripts\playwright.exe install chromium
```

`requirements.lock` pins every package to an exact version and file hash; `--require-hashes` makes
pip refuse anything that does not match.

---

## Quick Start

### Desktop GUI

Double-click `Launch_Disbott.bat` or run:

```powershell
.\.venv\Scripts\python.exe run_gui.py
```

The app opens in a native window (pywebview + Edge WebView2, built into Windows 10/11) with four pages:
1. **Backup** — Pick a file or folder, then Encrypt & stage → Upload to Discord → Verify & clean up. The last step downloads every chunk from Discord and compares its SHA-256 with your local files before it removes them, so it takes about as long as a restore. Nothing is deleted until you start it.
2. **Restore** — Pick a tracked backup (or import `<archive>.index.json`) and download, verify and decrypt it.
3. **Archives** — Every backup the tracker bot has seen; Scan Discord rebuilds the list on a new PC.
4. **Settings** — Bot token, Forum channel link, chunk size, Bitwarden item naming, auto-lock, and pre-flight checks.

The sidebar shows the tracker bot, Bitwarden and 7-Zip status (click to start the bot or unlock Bitwarden).
If pywebview or the built UI (`disbott/web/dist`) is missing, `run_gui.py` shows an error explaining how to fix it.

#### Security settings

- **App password.** Set on first start. It unlocks the stored bot token and tracker state. If `auth.json`
  is deleted while a token or tracker state is still stored, the lock screen will not let you set a new
  password until you choose **Reset stored secrets**: this wipes the token, tracker state, private titles and
  the Discord sign-in of the upload browser (run **Scan
  Discord** afterwards to rebuild the tracker, and enter the token again).
- **Trusted uploader IDs** (Settings → Discord). Discord user IDs whose uploads count. If empty, the owner
  of the bot application is trusted (**Use bot owner** shows who that is). Uploads from anyone else are
  ignored and never allow local staging files to be deleted. To find your ID: Discord → User Settings →
  Advanced → Developer Mode, then right-click your name → Copy User ID. Backups tracked before this
  setting existed need one **Scan Discord** so the uploader of each chunk is known.
- **7-Zip / Bitwarden CLI paths** (Settings → Tools, Advanced mode). Changing them asks for the app
  password, and the program must be in a standard install folder (Program Files,
  `%LOCALAPPDATA%\Programs`, WinGet, npm, Chocolatey, Scoop) or in Disbott's own `tools\` folder. A path
  outside those folders in `config.json` is ignored. The signature is checked before the program runs:
  a broken signature is always refused, and an unsigned program outside Program Files (npm's `bw.cmd`,
  Scoop, `tools\`) runs only after you approve that exact file there or with
  `disbott config --approve-program bitwarden`. For `bw.cmd` this covers the script, not the Node files
  it starts; `winget install Bitwarden.CLI` gives you the signed program. The official 7-Zip is not
  signed, so Settings always shows a note about it.
- **Developer tools** in the window are off. They only turn on with `run_gui.py --debug` **and** the
  environment variable `DISBOTT_WEB_DEBUG=1`, because DevTools can call every bridge function.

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

# 2. Save Bot Token (asked for at a hidden prompt, or piped on stdin; never a command-line argument)
#    and the target Forum channel. Saving a token needs an app password: you are asked to create one.
.\.venv\Scripts\python.exe -m disbott config --bot-token-stdin
.\.venv\Scripts\python.exe -m disbott config --channel-url "https://discord.com/channels/GUILD_ID/CHANNEL_ID"
#    Optional: whose uploads count (default: the bot application's owner)
.\.venv\Scripts\python.exe -m disbott config --trusted-uploader 123456789012345678

# Or auto-discover servers/channels and generate a bot invite link
.\.venv\Scripts\python.exe -m disbott discover --open-invite

# 3. Verify environment readiness
.\.venv\Scripts\python.exe -m disbott preflight --discord

# 4. Encrypt, stage, and upload to Discord Web
.\.venv\Scripts\python.exe -m disbott stage "D:\Backups\MyFolder" --name MyBackup --upload

# 5. Run the passive Tracker Bot (in a separate terminal or via GUI)
.\.venv\Scripts\python.exe run_bot.py

# 6. Inspect exported index; download and hash every chunk, then clean local staging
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
| `config` | Set Bot Token (`--bot-token-stdin`), Guild/Channel ID or URL, `--trusted-uploader`, chunk size (`--chunk-mb`), `--private-title`/`--no-private-title`, and folders |
| `discover` | Verify Bot Token, print OAuth2 invite URL, and list accessible Guilds/Forum channels (`--bot-token-stdin` to test another token) |
| `stage <source>` | Encrypt and split a file/folder with Bitwarden + 7-Zip (`--upload`, `--manual-console`, `--private-title`) |
| `upload <target>` | Upload an existing `<archive>.staging.json` or job folder to Discord Web |
| `inspect <index>` | Inspect an exported `.index.json` and optionally `--clean-staging` |
| `restore <index>` | Download chunks, refresh CDN URLs, verify SHA-256, and decrypt via Bitwarden + 7-Zip |
| `bot` | Run the Discord Archive Tracker Bot |
| `guide` | Print the step-by-step setup guide |

</details>

### Discord Bot Slash Commands

Slash commands work for trusted uploaders and for members with **Manage Server** in the configured channel.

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
│   ├── auth.py           # Argon2id/scrypt app lock, vault key wrapping, reset of stored secrets
│   ├── bitwarden.py      # Bitwarden CLI wrapper (stdin/env secret passing)
│   ├── browser_runner.py # Playwright Discord Web upload automation
│   ├── cli.py            # Rich CLI entrypoints
│   ├── config.py         # Config & executable discovery
│   ├── discord_api.py    # Guild/Forum/Thread discovery & CDN URL refresh
│   ├── downloader.py     # Resumable HTTP Range chunk downloader
│   ├── dpapi.py          # Windows DPAPI encryption + owner-only ACL helpers
│   ├── trust.py          # Trusted uploader IDs (who may register chunks)
│   ├── vault.py          # In-memory vault key, held only while the app is unlocked
│   ├── web/              # React + shadcn/ui desktop UI (built into web/dist)
│   ├── web_api.py        # Python bridge the web UI calls (pywebview js_api)
│   ├── web_gui.py        # Native pywebview window + event pump
│   ├── retrieval.py      # End-to-end download, SHA-256 check, and 7z extraction
│   ├── sevenzip.py       # 7-Zip CLI wrapper (stdin password handling)
│   ├── staging.py        # Bitwarden + 7-Zip staging pipeline & rollback
│   └── uploader.py       # Hardened LocalUploadServer & DevTools Console JS generator
├── docs/WIKI.md          # Developer architecture & platform invariants
├── .github/workflows/    # CI: tests, web build check, pip-audit, bandit, npm audit, gitleaks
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
CI (`.github/workflows/ci.yml`) runs it on Windows, checks that `disbott/web/dist` matches a fresh build,
and runs `pip-audit`, `bandit`, `npm audit` and `gitleaks`.

## Where your secrets live

Config (DPAPI-encrypted bot token), `auth.json`, `bot_data/`, `browser_profile/`, `logs/` and default `staging/`/`restore/` folders are stored in a per-user data folder **outside the git checkout**: `%LOCALAPPDATA%\Disbott` on Windows (`~/.local/share/disbott` elsewhere). Set `DISBOTT_HOME` to choose another location. Files left in the repo folder by older versions are moved there automatically on first launch.
