# Agent Instructions — Disbott

Welcome! Before modifying any files or answering questions about this repository, **read [docs/WIKI.md](docs/WIKI.md)** completely.

## Key Rules for All Future Agents
1. **Consult & Maintain the Info Wiki**:
   - Read [docs/WIKI.md](docs/WIKI.md) at the start of every task for architecture decisions, Windows-specific quirks, and past bug fixes.
   - At the end of any session that makes architectural changes, fixes non-trivial bugs, or uncovers new platform/Discord/7-Zip/Bitwarden facts, **append a dated entry to the Session Log in [docs/WIKI.md](docs/WIKI.md)**.
2. **Strict Role Separation**:
   - **Never** add Discord User-Token self-botting (`Authorization: <user_token>`) to Python code.
   - **Browser DevTools JS** (`disbott/js/uploader.js`, filled in and served by `disbott/uploader.py`; adapted from `owo-helper-pro.js`) runs inside the user's `Ctrl+Shift+I` DevTools console to paste & upload files as the user's own session.
   - **Discord Bot** (`disbott/bot/discord_bot.py`) is strictly a passive listener/tracker (`on_message`, `on_raw_message_delete`, `/track`, `/status`, `/scan`, `/export`) using an official Bot Token.
3. **Never Commit/Log Secrets**:
   - Bot tokens are stored via Windows DPAPI (`disbott/dpapi.py`), never plaintext.
   - 7-Zip and Bitwarden secrets pass strictly via `stdin` or transient subprocess `env`, never CLI args.
4. **Verify Before Declaring Done**:
   - Always run `.\.venv\Scripts\python.exe -m pytest -v` and Node.js JS verification (`tests/test_uploader_js_dom.mjs` via `pytest`) after edits.
