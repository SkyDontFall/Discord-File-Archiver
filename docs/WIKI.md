# Disbott Knowledge Base & Info Wiki

> **Purpose:** Concise reference of architectural invariants, platform gotchas, security boundaries, and module layout for future agents. Update when behavior, invariants, or architecture change.

---

## 1. Architecture & Strict Role Separation

Disbott backs up large files/folders on Windows to a private Discord channel (using Discord Nitro's 1 GB upload perk) with zero-trust **7-Zip** + **Bitwarden** encryption, without risking account bans from user-token self-botting.

1. **Python Local App (`disbott`)** — Local orchestrator:
   - Creates Bitwarden Login items (`username = <archive_name>.7z`) via `bw.exe`, encrypts/splits via `7z.exe` (`-t7z -mhe=on -v{chunk_size_mb}m`) into `staging/<archive_name>/`, and verifies with `7z t`.
   - Runs `LocalUploadServer` on `127.0.0.1:<ephemeral_port>` to serve manifests/files and receive status from the browser JS.
   - Imports `<archive_name>.index.json`, cleans verified staging files, and handles retrieval + Bitwarden lookup + `7z x`.
2. **Browser DevTools JS (`Ctrl+Shift+I`)** — Uploader (`disbott/uploader.py`):
   - Pasted by the user into **Discord Web** (`https://discord.com/app`; Desktop disables DevTools by default).
   - Uses `ClipboardEvent('paste')` + `KeyboardEvent('keydown', Enter)` on the user's own Nitro session.
3. **Official Discord Tracker Bot (`DisbottTrackerBot`)** — Passive observer:
   - Uses an official **Bot Token** (`Message Content Intent` enabled). Never clicks UI or uploads chunks.
   - Listens to `on_message` / `on_raw_message_delete` (including Forum posts/threads via `parent_id`), tracks `.staging.json` and `.7z.NNN` chunks, flags gaps/duplicates/size mismatches, and exports `<archive_name>.index.json`.

---

## 2. Python <-> Browser JS Handoff

- **Inbound (`JS -> Python`)**:
  - `GET /manifest?token=...`: ordered `[.staging.json, .7z.001, ...]` with `already_uploaded` cross-checked against `bot_data/tracker_state.json`.
  - `GET /files/<filename>?token=...`: streams bytes to build `new File([blob], name)` for `DataTransfer` paste. Floating HUD also offers **Pick Staging Folder** (`window.showDirectoryPicker()`) for zero-copy disk reads.
- **Upload Completion Invariant**: Pressing `Enter` clears Discord's composer tray in <200ms while large files are still uploading in `[id^="chat-messages-"]`. JS must snapshot message IDs before `Enter`, watch for error modals (`"Your files are too powerful"`, `"Upload failed"`, rate limits), wait until the new message has no `[role="progressbar"]` / `"Uploading"` / Cancel button, and poll `GET /bot-confirm`.
- **Forum Channels**: If in a Forum channel (`type=15`/`16`), JS clicks `New Post`, fills the title with `original_name` (falling back to `archive_filename`), posts the starter file, and uploads remaining chunks inside the created thread. Discovery (`gui.py`/`cli.py`) and `preflight.py` enforce Forum channels (`type=15`/`16`).
- **Outbound (`JS -> Python`)**: `POST /status?token=...` drives GUI/CLI progress and logs.

---

## 3. Platform, CLI & Security Invariants

1. **7-Zip `stdin` Password Asymmetry**:
   - `7z a` (create): pass bare `-p` flag and send `password + "\n"` via `stdin`.
   - `7z t` / `7z x` (test/extract): **omit `-p` completely** and send `password + "\n"` via `stdin` (passing `-p` sets an empty password and fails with exit code `2`). Always use `-mhe=on`.
2. **Windows `.venv` Shim (`venvlauncher.exe`)**:
   - `.venv\Scripts\python.exe` spawns a child `python.exe`; `Popen.terminate()` only kills the shim and orphans the bot.
   - `BotRunner` (`disbott/bot/runner.py`) runs the bot in-process on a daemon `asyncio` thread with graceful `await client.close()`, guarded by `BotProcessLock` (`bot_data/bot.pid`).
   - `BotRunner` imports `discord` lazily inside `_thread_main()` so `run_gui.py` / `run_bot.py` can re-exec into `.venv` before importing third-party packages.
3. **Discord Limits & CDN**:
   - `https://discord.com/app` CSP `connect-src` allows `http://127.0.0.1:*`. Chromium 142+ (`chromium-1255` / `159.x`) enforces Local Network Access (`local-network-access`) for `https://discord.com` -> `http://127.0.0.1:*`; `BrowserUploadRunner._launch_hardened_context()` keeps `permissions=[]` globally and calls `context.grant_permissions(["local-network-access"], origin="https://discord.com")`.
   - Default `chunk_size_mb = 950` (950 MiB = ~996 MB, safely under Discord's 1,000,000,000-byte decimal 1 GB limit).
   - CDN URLs expire (~24h); retrieval refreshes links via `GET /channels/{channel_id}/messages/{message_id}` using the Bot Token.
   - Discord Embed fields max out at 1,024 chars (`_join_bounded` caps at <= 950).
   - `sanitize_archive_name()` normalizes spaces to `_` to match Discord CDN's filename renaming.
4. **Bitwarden CLI (`bw.exe`)**:
   - Disbott never prompts for, stores, or passes the Bitwarden master password. Users unlock their vault directly with the Bitwarden CLI (`bw unlock --raw`) and provide `BW_SESSION` (via shell environment or masked session prompt), which is passed in subprocess `env` (never CLI args).
   - Lookup prefers `bitwarden_item_id` (from `.staging.json` / `.index.json`), falling back to `login.username == "<archive>.7z"`.
5. **Security & Secrets**:
   - Bot token is encrypted in `config.json` via Windows DPAPI (`disbott/dpapi.py`); `logging_utils.py` scrubs secrets from `logs/`.
   - Strict filename/path-traversal validation (`validate_safe_filename`, `.is_relative_to()`), `LocalUploadServer` `Host`/CORS/body-size checks, and CLI `--` / scheme guards are enforced and tested in `tests/test_security.py`.

---

## 4. Module Map

| File | Responsibility |
|---|---|
| `disbott/config.py`, `dpapi.py`, `auth.py` | Config persistence, trusted binary discovery, DPAPI token encryption, Argon2id app auth gate |
| `disbott/exceptions.py`, `retry.py`, `logging_utils.py` | Typed errors, backoff/429 retry, secret & CDN-URL scrubbing logs |
| `disbott/models.py`, `hashing.py` | Atomic JSON manifests (`StagingManifest`, `IndexManifest`, `RetrievalState`), path-stripped `.staging.json`, 8 MB SHA-256 |
| `disbott/sevenzip.py`, `bitwarden.py`, `preflight.py` | 7-Zip & Bitwarden CLI wrappers (`stdin`/env secret safety), Forum/thread pre-flight gates |
| `disbott/staging.py` | Phase 1: Bitwarden item -> 7z split -> `7z t` verify -> hashes -> `.staging.json` + Private Title Mode + rollback |
| `disbott/uploader.py`, `browser_runner.py` | Hardened `LocalUploadServer` HTTP bridge + Playwright `BrowserUploadRunner` + sequential 1-file-per-message Forum paste JS |
| `disbott/bot/tracker.py`, `discord_bot.py`, `runner.py` | Passive Tracker Bot, DPAPI `tracker_state.json`, gap/duplicate/deletion tracking, `.index.json` export, `BotRunner` |
| `disbott/discord_api.py`, `downloader.py`, `retrieval.py` | Guild/channel/forum/thread discovery, fresh CDN URLs, resumable `Range` downloads, SHA-256 verify, `7z x` |
| `disbott/gui.py`, `theme.py`, `cli.py`, `run_gui.py`, `run_bot.py` | Auth-gated Dark-mode Bento Dashboard UI (`Simplified`/`Advanced` modes, 4 workspace views + Live Telemetry), Rich CLI (`python -m disbott`), `.venv` launchers |
| `tests/` | `pytest` suite (incl. `test_auth.py`, `test_bento_ui.py`, `test_browser_runner.py`, `test_security.py`, `tests/test_uploader_js_dom.mjs`) |

---

## 5. Session Log

- **2026-11-26 / 2026-11-27**: Initial build (staging, passive tracker bot, retrieval, DPAPI, CLI/GUI); fixed `venvlauncher.exe` orphan bug with in-process `BotRunner`; hardened JS upload completion detection & HUD; fixed 7-Zip `stdin` `-p` asymmetry, embed 950-char cap, and 950 MiB safe chunk default.
- **2026-11-27 (Later)**: Added Discord guild/channel discovery & URL parsing, `.venv` auto-re-exec launchers (`run_gui.py`, `run_bot.py`, `Launch_Disbott.bat`) with lazy `discord` import, space-to-`_` archive sanitization, and `tests/test_security.py` hardening.
- **2026-11-27 (Evening–Night)**: Redesigned GUI to dark-mode sidebar (`disbott/theme.py`, `gui.py`); added Forum (`type=15`/`16`) & thread support in `discord_api.py`, `discord_bot.py` (`parent_id` matching, `Send Messages in Threads` permission), and `uploader.py` (auto `New Post` creation).
- **2026-11-27 (Wiki Audit)**: Condensed `docs/WIKI.md` to remove redundant task-level UI details and keep only durable architecture, platform invariants, and module references.
- **2026-11-27 (Responsive GUI)**: Added `WrapButtonBar`, `ScrollableFrame`, and `bind_auto_wrap` to `disbott/theme.py`, lowered `minsize` to `640x480`, and added collapsible sidebar (`<780px`) + wrapping action bars/labels in `disbott/gui.py`.
- **2026-12-03 (Forum-First Enforcement & Source Title)**: Added `forum_only` filtering in `discord_api.py` (used by `gui.py` and `cli.py`), Forum channel enforcement in `preflight.py`, and `original_name` exposure in `LocalUploadServer` `/manifest` so Forum post titles use the exact source folder/file name.
- **2026-12-03 (Auth Gate, Playwright Browser Runner & Security Hardening)**: Added Argon2id/scrypt + DPAPI `auth.json` gate (`disbott/auth.py`) with brute-force lockout and idle/minimize/session auto-lock in `gui.py` and CLI/`run_bot.py`; added masked Bitwarden unlock modal, primary Discord Forum link input + thread-parent resolution (`discord_api.py`, `preflight.py`), and agent-free Playwright `BrowserUploadRunner` (`disbott/browser_runner.py`) with Discord login verification and existing-thread resume; hardened `LocalUploadServer` (`127.0.0.1` Host + strict Discord Origin on `GET`/`POST`/`OPTIONS` + idle/completion shutdown), stripped local paths from `.staging.json`, added Private Title Mode, DPAPI-encrypted `tracker_state.json`/`RetrievalState`, CWD binary exclusion in `find_executable()`, and CDN/token log scrubbing.
- **2026-12-03 (CLI-Only Bitwarden Unlock)**: Removed Bitwarden master password prompting and `BW_MASTER_PASS` handling from `bitwarden.py`, `cli.py`, and `gui.py`; replaced with `BitwardenClient.set_session_key()` and masked `BW_SESSION` prompts instructing users to unlock their vault directly via `bw unlock --raw`.
- **2026-12-03 (Bento Dashboard UI)**: Implemented `docs/BENTO_UI_SPEC.md` in `disbott/gui.py`, `disbott/theme.py`, and `disbott/config.py`: added persisted `Simplified / Advanced` toggle (`ui_mode`), responsive locked-height Bento grid (`>= 1024px` 2/3+1/3 split, `< 1024px` `1fr/268px` stacked), dedicated Quick Actions card (`Open Discord Web`, `BW: Locked/Unlocked`, `Lock App`), horizontal Workspace tabs (`Backup`, `Retrieve`, `Tracker Bot` with `Scan`/`Status`/`Export Index` via REST helpers in `discord_api.py`, `Settings`), full-height Live Telemetry with health tiles, `>= 3`-line Pipeline Logs, window-level `Expand Logs` / `Back to Dashboard` overlay, and `Tooltip` helper; verified in `tests/test_bento_ui.py`.
- **2026-12-03 (Windows UI Polish & DPI Scaling)**: Added `ui_scale()` / `scaled()` in `disbott/theme.py` (DPI rounded to 25% steps, min 1.0) because Tk scales point-sized fonts with Windows display scaling but not raw pixels; `gui.py` now scales window geometry (clamped to the screen), `minsize`, the `1024px` / `268px` Bento breakpoints, dialog sizes and wraplengths via `DisbottApp._px()`. Theme fixes: unfocused `TEntry` no longer draws the accent border, arrowless slim scrollbars, `tk.Text` `highlightthickness=0` (Windows draws a pale ring otherwise), `ScrollableFrame` auto-hides its scrollbar, scaled checkbox indicators, and status text uses Segoe UI (Consolas kept for logs/hashes). Quick Actions / Expand Logs use plain text labels (Tk 8.6 on Windows renders emoji as boxes); Backup action bar moved directly under the Source form. UI tests assume 96 DPI.
- **2026-12-03 (UI Efficiency & Polish Pass)**: Measured on Linux/Xvfb: ~0.3 s to dashboard, ~47 MB RSS, ~10 ms tab/mode switch; staging/retrieval progress callbacks are already throttled (7-Zip per % change, downloads per chunk). Fixed unbounded Pipeline Logs growth (`_trim_text_lines`, `_MAX_LOG_LINES = 1000` in `gui.py`; RSS now flat after 20k lines). Equalized `TEntry` / `TButton` / coloured button heights, `WrapButtonBar` vertically centres mixed-height rows (no trailing gap), and workspace tabs use an accent underline instead of a filled pill. Decision: stay on Tkinter/ttk (lightest startup & memory); CustomTkinter, PySide6 and pywebview were rejected for speed/memory.
- **2026-12-03 (Archive Name Uniqueness & Restore Disk Check)**: Archive names are the tracker key and chunk filenames, so re-staging the same source (e.g. a weekly "Documents" backup) used to make the uploader skip every chunk as "already uploaded", the bot ignore the second `.staging.json`, and the index keep the first backup's Bitwarden item while reporting `verified_complete`. `staging.choose_unique_archive_name()` now appends `_YYYY-MM-DD_HHMM` (then `_2`, `_3`…) when the name exists in the staging dir, tracker state, or Bitwarden (`BitwardenClient.archive_item_exists`); `LocalUploadServer.start()` refuses (`ERR_ARCHIVE_NAME_CONFLICT`) if the tracker holds the name with a different `bitwarden_item_id`; the bot logs that case as an error. `IndexManifest` / `TrackedArchive` gained optional `original_size`; restore pre-flight checks free space for the uncompressed size (falls back to compressed size for older indexes) and checks the output drive separately when it differs.
- **2026-12-03 (Tracker Single Writer & Discord-Only Recovery)**: `save_json_atomic` now writes a per-process/thread temp file and retries `os.replace` (and `load_json_dict` retries reads) on `PermissionError`, because Windows refuses to replace/read a file another handle has open (the upload JS polls `/bot-confirm` → `tracker_state.json` every 600 ms; antivirus scans fresh writes). The running bot is the only writer of `tracker_state.json`: it keeps state in memory and rewrites the whole file, so GUI Scan now applies its results through `BotRunner.call_with_store()` (on the bot loop, under its lock) and only writes directly when no bot is running. GUI Scan also downloads `.staging.json` attachments (`DiscordRestClient.fetch_attachment_bytes`, Discord CDN hosts only) and registers them via the shared `ArchiveTrackerStore.ingest_staging_manifest()` rule, and pages through all messages (`iter_channel_messages`) and all archived Forum posts; bot `/scan` reads all archived posts. A new PC can now rebuild a complete, restorable index from Discord alone.
- **2026-12-04 (Settings Persistence, Playwright Interactive Window & Uploader HUD Fixes)**: Fixed empty-source `Path("")` -> `Path(".")` staging bug in `gui.py`; added auto-save on Settings focus-out/tab-switch/staging/close, exposed `password_length` (`12–128`) in Settings, renamed `950 MB Safe` to `Reset to 950 MB`, and propagated `chunk_size_mb` to all Backup/Telemetry labels. Added `except Exception` handling + busy state in `_discover_discord_ui`, guarded `Start Automated Upload` (`_has_staged_archive`) when nothing is staged, and added `BrowserUploadRunner.open_interactive_session()` so `Open Discord Web` launches the same Playwright Chromium profile. Moved `#disbott-hud` in `uploader.py` to `bottom:20px; right:20px` with `#disbott-drag` drag listeners, broadened `BOX_SELECTOR` / `findForumNewPostButton`, and added `waitForForumOrComposer(15000)` to wait for Discord SPA hydration.
- **2026-12-04 (Chromium Local Network Access & Console Diagnostics)**: Fixed `TypeError: Failed to fetch` (`Permission was denied for this request to access the \`loopback\` address space`) in Playwright Chromium (`159.0.8154.6`) caused by `permissions=[]` denying `local-network-access`; `BrowserUploadRunner._launch_hardened_context()` now explicitly grants `local-network-access` for `https://discord.com`. Added scrubbed `page.on("console", ...)` loopback/error capture + fast-fail in `BrowserUploadRunner.run_upload()`, registered `LocalUploadServer.token` with `register_secret()`, and clarified the HUD/`CONSOLE_PASTE_GUIDE` Local Network Access instructions (`tests/test_browser_runner.py`, `tests/test_uploader.py`).
- **2026-12-04 (Discord Composer Attachment Detection & Submit Fix)**: Fixed `Composer did not submit ... on Enter.` caused by `[class*="uploadArea"]` matching Discord's persistent `uploadArea_z_gUBg` wrapper (so `hasComposerAttachment()` returned false on filename checks for 10 s and `hasComposerAttachment(null)` stayed true after submission), and by `dispatchEnter()` sending only `keydown` without `keypress` / `Ctrl+Enter` fallback. Removed `[class*="uploadArea"]` from `COMPOSER_ATTACH_SELECTOR`, switched `hasComposerAttachment()` to `querySelectorAll` with `beforeAttachCount` and new-message fallback, added `keypress`/`keyup` + `Ctrl+Enter` retry in `dispatchEnter()`, and scoped `getBox(preferForumForm)` + `shouldOpenForumPost` so Forum New Post creation targets the Forum form even in Split View (`disbott/uploader.py`, `tests/test_uploader_js_dom.mjs`, `tests/test_uploader.py`).
- **2026-12-04 (Forum Split View Race & Tracker Bot 50013 Fallback)**: In Discord Forum Split View, an existing thread's Slate composer hydrates ~150–400 ms before the Forum header's `New Post` button and `Search or create a post...` input, causing `waitForForumOrComposer()` to return early and `uploader.py` to skip `New Post` and upload new backups into the stale thread. Added a post-manifest `New Post` / title wait (`2–5 s`), `titleInput.closest('form')` scoping in `findForumFormBox()` / `findForumPostSubmitButton()`, and `preExistingBoxes` exclusion in `waitForThreadComposerReady()`. In `DisbottTrackerBot`, added startup channel permission diagnostics (`_missing_channel_permissions()`), plain-text status fallback when `Embed Links` is missing (`50013 Missing Permissions`), and decoupled local `.index.json` export from Discord attachment upload errors (`tests/test_tracker_bot.py`, `tests/test_uploader_js_dom.mjs`).
- **2026-12-04 (Configurable Bitwarden Entry Format)**: Added `AppConfig.bitwarden_item_format` (default `"DissBot - {datetime} - {original_name} - {encrypted_name}"`), `format_bitwarden_item_name()` + `BITWARDEN_FORMAT_PLACEHOLDERS` in `disbott/bitwarden.py`, and wired `prepare_and_stage()` to name Bitwarden Login items via the template while keeping `login.username == archive_filename`. Added `Bitwarden Entry Format:` setting with `Reset Default` and live placeholder/preview display in `disbott/gui.py`, and masked `bitwarden_item_name` in `StagingManifest.to_dict(strip_local_paths=True)` when `private_title=True` so uploaded `.staging.json` never leaks the original filename (`tests/test_bitwarden.py`, `tests/test_bento_ui.py`).
