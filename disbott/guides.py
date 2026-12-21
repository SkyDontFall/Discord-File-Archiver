"""Shared step-by-step setup guides displayed by both the GUI and CLI."""

from __future__ import annotations

DISCORD_DEV_PORTAL_URL = "https://discord.com/developers/applications"

BOT_SETUP_GUIDE = """=== How to Set Up the Disbott Tracker Bot & Find Your IDs ===

1. Create Your Bot (Discord Developer Portal)
   • Open https://discord.com/developers/applications and click "New Application".
   • Name it (e.g., "Disbott Tracker") and open the "Bot" tab on the left.
   • Click "Reset Token" (or "View Token") and copy the Bot Token into Disbott Settings.
     (Tokens are encrypted on disk using Windows DPAPI.)

2. Enable Message Content Intent (REQUIRED)
   • Still inside the "Bot" tab, scroll down to "Privileged Gateway Intents".
   • Turn ON "Message Content Intent" and click "Save Changes".
     Without this intent, the bot cannot start or inspect uploaded attachments.

3. Invite the Bot to Your Server
   • In Disbott Settings, click "Copy / Open Bot Invite Link" (or run `disbott discover --open-invite`).
   • Disbott automatically generates the OAuth2 URL with the exact required permissions
     (View Channels, Send Messages, Send Messages in Threads, Embed Links, Attach Files,
     Read Message History = 274878024704) plus `applications.commands` for `/track`, `/status`, `/scan`, `/export`.
   • Authorize the bot into your private backup server.

4. Find Your Guild (Server) ID & Channel ID — 3 Easy Ways
   • Option A (Fastest): Paste your Bot Token in Settings and click "Discover Servers & Channels"
     (or run `disbott discover`) to pick your server and #channel by name.
   • Option B (1-Click Link): In Discord, right-click your target backup channel -> "Copy Link",
     then click "Paste Channel Link..." in Disbott (or run `disbott config --channel-url <URL>`).
   • Option C (Manual IDs): In Discord Settings -> Advanced -> turn ON "Developer Mode",
     then right-click your Server icon -> "Copy Server ID" (Guild ID) and right-click
     your channel -> "Copy Channel ID" (Channel ID).

5. Bitwarden CLI Setup (First Time Only)
   • Install via PowerShell: `winget install Bitwarden.CLI`
   • Log in once: `bw login`
   • Unlock via CLI when needed (`bw unlock --raw`) and paste the BW_SESSION key when prompted
     (Disbott never asks for or stores your Bitwarden master password).
"""

CONSOLE_PASTE_GUIDE = """=== How to Run the Auto-Upload Script in Discord Web ===

WARNING: Only paste scripts that Disbott produced on this PC, for an upload you just started.
Never paste console code from anyone else (a website, a message, a "support" person): pasting code
into the Discord console is how Discord accounts get stolen. The automated browser upload is the
normal path; this script is an Advanced-mode fallback.

Role Reminder:
• Your logged-in browser session performs the file paste & upload (using your Nitro perk).
• The Discord Bot ONLY watches passively on the server to log locations and detect missing parts.

Steps:
1. Click "Auto-Upload via Discord Paste" in Tab 1 (the JS script is copied to your clipboard).
2. Open Discord Web (https://discord.com/app) in Chrome/Edge and navigate to your backup Forum channel
   (or open an existing thread/post inside it).
   (Note: Discord Desktop disables DevTools by default; use Discord Web in a browser.)
3. Press Ctrl + Shift + I (or F12) and switch to the "Console" tab.
4. If Chromium shows a warning the first time you paste, type:
      allow pasting
   and press Enter.
5. Press Ctrl + V and press Enter.
   • If your browser prompts to allow discord.com to access your local network (127.0.0.1), click "Allow"
     so the script can fetch staged chunks from Disbott.
6. If you are on a Forum channel, Disbott automatically clicks "New Post", titles the post
   with your archive name, posts the first file, and uploads all remaining chunks inside that thread.
   A floating Disbott HUD appears in Discord Web with Pause, Stop, and Pick Folder (zero-copy disk fallback).
   Wait for each chunk to finish uploading before closing the tab.
"""
