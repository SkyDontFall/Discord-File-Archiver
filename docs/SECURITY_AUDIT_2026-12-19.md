# Disbott Security & Vulnerability Audit — 2026-12-19

Scope: all Python in `disbott/`, `disbott/js/uploader.js`, the React bridge (`web_api.py` / `web_gui.py`), launchers, and dependencies.
Method: manual review against OWASP ASVS / secure-desktop-app practice, and dependency scans (`npm audit`, `pip-audit -r requirements.lock`).
This builds on the hardening logged on 2026-12-07 in `docs/WIKI.md`. Controls that already exist are listed at the end so nobody spends time re-doing them.

**Dependency scan:** `npm audit` found 0 issues and `pip-audit` found 0 known vulnerabilities in the pinned lock file (scanned 2026-12-19).

---

## Findings

| ID | Severity | Title |
|---|---|---|
| H1 | **High** | Any forum member can mark chunks "VERIFIED", which leads to local staging being deleted (data loss) |
| H2 | **High** | The app password is a UI gate only: deleting `auth.json` gets past it, and secrets don't depend on it |
| M1 | Medium | Slash-command permission check fails open when `guild_permissions` is missing |
| M2 | Medium | 7-Zip and Bitwarden executable paths can be changed from the UI or config with weak trust checks |
| M3 | Medium | File ACL hardening is fragile (PATH lookup of `icacls`, `USERNAME` instead of the SID, a TOCTOU window, failures are silent) |
| M4 | Medium | The upload token is accepted in the URL query string, and Chromium's loopback protection is turned off for the bridge port |
| M5 | Medium | The DevTools "copy paste script" flow trains users to paste code into the Discord console (self-XSS pattern) |
| L1 | Low | On Windows the config loader still accepts a plaintext `discord_bot_token` |
| L2 | Low | Public forum posts leak the source name, size and SHA-256 by default (`private_title_mode=False`) |
| L3 | Low | Malformed `config.json` crashes startup; `compression_level` has no bounds |
| L4 | Low | Extraction uses `-y` into a directory that may already hold files (silent overwrite) |
| L5 | Low | Supply chain: the lock file has no hashes, the committed `web/dist` is unverified, there is no CI |
| L6 | Info | Product risk: browser automation of a user account may break Discord's ToS |

---

### H1 — Tracker poisoning leads to staging deletion (data loss)

- `bot/discord_bot.py` `on_message` skips only `message.author.bot`. **Any human** who can post in the configured forum gets their `.staging.json` ingested and their `.7z.NNN` attachments recorded.
- `bot/tracker.py:354-357` marks a chunk `VERIFIED` when its filename and **size** match.
- `staging.verify_staging_against_index()` / `cleanup_verified_staging()` (`staging.py:425-468`) delete the local staging files based only on filename, size and `VERIFIED`.
- **Scenario:** another member (or a compromised account) posts `Docs_ab12.7z.003` of the same size before the real upload. The uploader's `/manifest` and `/bot-confirm` report it as already uploaded, so the real chunk is skipped. The index says `verified_complete`, auto verify-and-clean deletes the only good copy, and the restore later fails.
- A forged `.staging.json` can also replace `bitwarden_item_id`, the chunk list and the hashes for an archive name that isn't registered yet.

**Fix plan**
1. Add `AppConfig.trusted_uploader_ids` (the user's own Discord user ID, captured once during setup). The bot ignores messages from anyone else and logs them as a warning.
2. Before cleanup, cross-check each record's `sha256` against the **local** `.staging.json`, not only the size. For chunks the bot has seen, have the bot (or `verify_and_clean`) stream-hash the CDN attachment, or at least compare Discord's `attachment.id` and `message.author.id`.
3. Ignore a `.staging.json` whose `bitwarden_item_id` or `archive_name` conflicts with a local manifest. Never let a remote manifest overwrite a registered entry.
4. Tests: a chunk from an untrusted author is ignored; a SHA mismatch blocks cleanup.

### H2 — The app lock can be bypassed and protects nothing cryptographically

- `web_api.auth_submit()`: if `auth.json` is missing (`is_configured()` returns False), the page offers **first-run setup**, and the attacker picks a new password and gets full access. The bot token in `config.json` and `tracker_state.json` still decrypt, because DPAPI is bound to the Windows user, not to the app password.
- `auth.verify_cli_auth_if_configured()` returns silently when `auth.json` is missing, so the CLI and `run_bot.py` skip the gate.
- The lockout counter is stored in the same file, so deleting or restoring the file resets it.

**Fix plan**
1. Envelope encryption: derive a KEK from the app password (Argon2id, which you already run) and use it to encrypt the bot token and tracker state, *then* DPAPI-wrap the result. Without the password, the secrets can't be read.
   - If a full KEK is out of scope, write a **sentinel** (`secrets_initialized: true`) into DPAPI-protected `config.json`. When the sentinel is present and `auth.json` is missing, **refuse** first-run setup and offer "reset = wipe the stored secrets".
2. `verify_cli_auth_if_configured` must fail closed when a sentinel or stored secrets exist without `auth.json`.
3. Write down in `WIKI.md` that the lock protects against a casual person at an unlocked PC, not against malware running as the same user.

### M1 — Slash-command auth fails open
`discord_bot.py:125-127`: `if perms is not None and not (...)`. When `guild_permissions` is missing (DM or `User` object), access is **granted**. Change it to `if perms is None or not (perms.manage_guild or perms.administrator): deny`, and add a test with `perms=None`. Also allow the `trusted_uploader_ids` from H1.

### M2 — Executable path trust
- `update_settings` accepts any `sevenZipPath` / `bitwardenPath`. `find_executable` only requires the path to be absolute, to be a file, and for its parent not to be the current directory exactly (`_is_in_cwd` checks only the direct parent, so `cwd/tools/x.exe` passes). `find_bitwarden` prefers `base_dir/tools/bw.exe`.
- Whoever controls the page or `config.json` picks the binary that receives the 7-Zip passwords and `BW_SESSION`.

**Fix plan:** require the app password again when these paths change. Check the Authenticode signer on Windows (`WinVerifyTrust`, publisher "Igor Pavlov" / "Bitwarden Inc."), or at least require the binary to be under `Program Files` / `%LOCALAPPDATA%\Programs` and owned by an admin or the current user. Make `_is_in_cwd` check "inside cwd" (`is_relative_to`). Warn loudly in the UI when a non-default path is used.

### M3 — ACL hardening
`dpapi.apply_restrictive_permissions`:
- calls `icacls` through the PATH; use `%SystemRoot%\System32\icacls.exe`
- grants to `%USERNAME%`, which is spoofable through the environment and ambiguous for domain or Microsoft accounts; use the current user's SID (`*S-1-5-...`) through `GetTokenInformation`, or set the DACL directly with `pywin32` / `ctypes` `SetNamedSecurityInfoW`
- swallows every failure; log a warning and surface it in Health
- runs *after* `save_json_atomic` has written the file, and temp files inherit the parent's ACL; create sensitive directories (`bot_data`, the profile, `logs`) with the restrictive DACL **first**, so files inherit it

### M4 — Local upload bridge
- `uploader.py` `_check_auth` accepts `?token=`, but the JS only uses the `X-Disbott-Token` header. Remove the query path so the token never appears in URLs, history or proxy logs.
- `browser_runner.py` adds `--ip-address-space-overrides=127.0.0.1:<port>=public`, which disables Private Network Access for that port in the whole browser profile. Keep it only if the `local-network-access` grant alone really fails, write down why, and make sure the token stays mandatory on every route (today it is).
- Add a cap on concurrent connections (for example a semaphore of 8) so a local process can't exhaust threads.
- `Origin` checks don't stop non-browser local clients; the token is the real control. Keep the token random (it is, at 128 bits) and rotate it per upload (it is).

### M5 — Self-XSS normalisation
`copy_paste_script` puts a script that carries a token on the clipboard for pasting into Discord DevTools. Users who learn to "paste this into the console" become targets for account-takeover scams. Make the Playwright runner the only default path, hide the fallback behind Advanced mode, and show a warning: "Only paste scripts produced by this app on this PC. Never paste console code from anyone else." (The 60-second clipboard clear is already done.)

### L1 — Plaintext token fallback
`config.load()` reads `discord_bot_token` in plaintext when `_enc` is missing, even on Windows. This contradicts the WIKI. On Windows, migrate it (encrypt, re-save, remove the plaintext key) or refuse it. Off Windows, write down that it's plaintext and keep `0o600`.

### L2 — Metadata privacy
`build_forum_post_body` in public mode posts the source name, exact size and source SHA-256. A hash of a known file confirms what the backup holds. Make `private_title_mode` default to `True` for new installs, and leave the source SHA-256 out of public posts (keep it in Bitwarden only).

### L3 — Config robustness
`AppConfig.load` calls `int()` with no try/except, so a corrupt value bricks startup. Clamp `compression_level` to 0–9 and `idle_lock_minutes` to 1–1440 (the UI already does). Wrap the load and fall back to defaults with a visible warning.

### L4 — Extraction overwrite
`7z x -y -o<dir>` overwrites existing files in a restore directory the user chose. Extract into a fresh `restore/<archive>_<ts>.partial/` and rename it into place after the SHA-256 verify, or refuse a restore directory that isn't empty. Also check junctions and reparse points after extraction, not only `is_symlink()`.

### L5 — Supply chain & CI
- Generate `requirements.lock` with hashes (`pip-compile --generate-hashes`) and install with `--require-hashes`.
- Use `npm ci` and add a CI job that rebuilds `disbott/web/dist` and diffs it against the committed copy.
- Add a GitHub Actions workflow (Windows runner) that runs `pytest`, `pip-audit`, `npm audit`, `bandit -r disbott` and `gitleaks`. The repo has no CI today.

### L6 — Platform risk (not a code bug)
Driving the user's own Discord session with Playwright and injected JS is automation of a user account. Discord may treat it as self-botting under its ToS. Put this in the README so users accept the risk knowingly.

---

## Already in place (verified, no action needed)
- Secrets go to 7-Zip and `bw` through stdin or `env`; `BW_SESSION` and similar keys are stripped from the 7-Zip and Chromium child environments.
- Leading `-`/`@` path arguments are refused, and `cmd.exe` metacharacters are checked for `bw.cmd`.
- Before extraction, `7z l -slt` checks for traversal and links; a symlink escape check runs after.
- Downloads are limited to HTTPS on Discord CDN hosts, and cross-host redirects are refused.
- Snowflake IDs are validated before Discord REST calls; `open_external` only opens Discord links.
- The bridge has Host and Origin allowlists, a `secrets.compare_digest` token check, a 64 KiB status body cap, a Range check, and a file map limited to manifest files.
- Argon2id (t=3, m=64 MiB, p=2) with lockout; the strength policy applies.
- The log redactor covers registered secrets, `Authorization`, `BW_SESSION`, query tokens and CDN signatures.
- No `innerHTML` with dynamic data in `uploader.js`; no `dangerouslySetInnerHTML` in the React app.
- No Discord tokens or `BW_SESSION` values found in the git history (regex scan).

---

## Work plan (in priority order)

| # | Item | Findings | Effort | Files |
|---|---|---|---|---|
| 1 | Trusted uploader allowlist and SHA-based cleanup gate | H1 | M (1–2 d) | `bot/discord_bot.py`, `bot/tracker.py`, `staging.py`, `config.py`, `web_api.py`, settings UI, tests |
| 2 | Fail-closed auth: secrets sentinel, CLI gate, reset-wipes-secrets | H2 (part 1) | S (0.5 d) | `auth.py`, `web_api.py`, `cli.py`, `run_bot.py`, tests |
| 3 | Slash-command permission check fails closed | M1 | XS | `bot/discord_bot.py`, tests |
| 4 | Remove the query-string token; cap bridge concurrency | M4 | XS | `uploader.py`, `tests/test_security.py` |
| 5 | ACL rewrite (absolute icacls or SetNamedSecurityInfo, SID, pre-created dirs, logged failures) | M3 | S | `dpapi.py`, `models.save_json_atomic`, tests |
| 6 | Executable trust (re-auth on change, signature or location check, `_is_in_cwd` fix) | M2 | S–M | `config.py`, `web_api.update_settings`, `gui.py`, tests |
| 7 | Config load hardening and plaintext-token migration | L1, L3 | XS | `config.py`, tests |
| 8 | Privacy defaults (private title on, no SHA in public posts); README ToS note | L2, L6 | XS | `config.py`, `uploader.build_forum_post_body`, `README.md` |
| 9 | Safe restore: fresh partial dir, reparse-point check | L4 | S | `retrieval.py`, `sevenzip.py`, tests |
| 10 | Paste-script fallback moved to Advanced with a warning | M5 | XS | `web/src/pages/backup.tsx`, `gui.py`, rebuild `web/dist` |
| 11 | Password-derived envelope encryption of stored secrets | H2 (part 2) | L (2–3 d) | `auth.py`, `config.py`, `bot/tracker.py`, `models.py`, migration |
| 12 | CI: pytest, pip-audit, npm audit, bandit, gitleaks, dist reproducibility; hashed lock file | L5 | S | `.github/workflows/`, `requirements.lock`, `setup_tools.ps1` |

Done means: `.\.venv\Scripts\python.exe -m pytest -v` passes, including the JS DOM test; every fix has a regression test in `tests/test_security.py` or the module's own test file; and `docs/WIKI.md` gets a Session Log entry.

---

## Re-audit addendum (later on 2026-12-19, after the Tk UI was removed)

Scope: the same code, re-checked against current `HEAD` now that `web_api.py` + pywebview is the only UI.

### Status of the original findings
H1, H2, M1, M2, M3, M4, M5, L1, L3, L4 and L5 are all **still present, unchanged** (spot-checked: `discord_bot.py:126` still fails open; `uploader.py:414` still reads `?token=`; `browser_runner.py:140` still sets the loopback override; `dpapi.py:22-26` still uses `USERNAME` and the PATH `icacls`; `config.py:24` `_is_in_cwd` still checks only the direct parent; `config.py:186` `compression_level` is still unclamped and `config.py:208` still reads a plaintext token). L2 and L6 are unchanged by design. Work-plan rows that named `gui.py` now apply to `web_api.py` / `disbott/web/src` only.

### New findings

| ID | Severity | Title |
|---|---|---|
| N1 | Medium | The privileged pywebview page has no Content-Security-Policy |
| N2 | Medium | `purge_archive_everywhere` deletes messages and threads using IDs taken from tracker state (amplifies H1) |
| N3 | Low | `--bot-token` is accepted as a CLI argument |
| N4 | Low | `DISBOTT_WEB_DEBUG=1` turns on WebView DevTools with no other gate |
| N5 | Low | Unexpected exceptions are returned to the page verbatim (`str(exc)`) |

**N1 — No CSP on the privileged page.** `web/index.html` (and so `web/dist/index.html`) has no CSP, and the page holds `window.pywebview.api`: every method (bot token, Bitwarden session, deleting archives on Discord, changing the 7-Zip/`bw` path) is one call away. React escaping and no `dangerouslySetInnerHTML` keep XSS unlikely today, but a single injected script would get the whole API. Archive names, thread names and log text come from Discord (attacker-controlled under H1) and are shown in the UI.
*Fix:* add `<meta http-equiv="Content-Security-Policy" content="default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'">` and check that the pywebview bridge still loads. Also keep `webview` navigation pinned to the local server (refuse other `url`s on `loaded`).

**N2 — Purge trusts tracker IDs.** `web_api.purge_archive_everywhere` calls `delete_message(channel_id, message_id)` for every `recorded_chunks` entry and `delete_channel_or_thread(entry.channel_id)` (only the forum ID itself is excluded). The records come from whatever the bot saw (H1), so a poisoned entry can make the user's bot delete other people's messages or threads it has permission over.
*Fix:* only delete messages whose recorded `author_id` is a trusted uploader and whose channel is a thread whose `parent_id` is the configured forum; re-fetch each message and check author and filename before deleting; show the count in the confirm dialog.

**N3 — Secret on the command line.** `cli.py:462,495` take `--bot-token`, which ends up in shell history and is visible to other processes (`wmic process`). This goes against the project rule that secrets never go in CLI args.
*Fix:* drop the value form; read the token with `getpass` or from stdin (`--bot-token-stdin`).

**N4 — Debug switch.** `web_gui.py:154` opens WebView DevTools when an environment variable is set. Anyone who can set user environment variables already owns the account, so the risk is low, but it makes the app lock trivial to inspect around. *Fix:* also require a `--debug` CLI flag, and log a warning when DevTools is on.

**N5 — Raw exception text to the page.** `_requires_unlock` returns `str(exc)` for unexpected errors. Paths and internal details reach the UI (the log redactor covers logs but not this return value). *Fix:* return a generic message plus a log reference, and run the text through the redactor.

### Revised work plan (supersedes the table above)

| # | Item | Findings | Effort |
|---|---|---|---|
| 1 | Trusted-uploader allowlist + SHA-based cleanup gate; purge only verified own messages in forum threads | H1, N2 | M (1–2 d) |
| 2 | Fail-closed auth: secrets sentinel, CLI gate, reset wipes secrets | H2 pt 1 | S |
| 3 | Slash-command check fails closed | M1 | XS |
| 4 | CSP on the web UI + navigation pinning; generic error text to page | N1, N5 | XS–S |
| 5 | Remove `?token=`; cap bridge concurrency; document or remove the loopback override | M4 | XS |
| 6 | ACL rewrite (absolute icacls/SetNamedSecurityInfo, SID, pre-created dirs, logged failures) | M3 | S |
| 7 | Executable trust (re-auth on change, signature/location check, `is_relative_to` fix) | M2 | S–M |
| 8 | Config hardening: clamp/try-except load, migrate plaintext token; `--bot-token` via stdin/getpass; gate debug DevTools | L1, L3, N3, N4 | XS–S |
| 9 | Privacy defaults + README ToS note | L2, L6 | XS |
| 10 | Safe restore into a fresh `.partial` dir; reparse-point check | L4 | S |
| 11 | Paste-script fallback behind Advanced with warning | M5 | XS |
| 12 | Password-derived envelope encryption of stored secrets | H2 pt 2 | L (2–3 d) |
| 13 | CI (pytest incl. JS DOM, pip-audit, npm audit, bandit, gitleaks, dist rebuild diff); hashed lock file | L5 | S |

Done means the same as above: full `pytest -v` (Windows venv) passes, every fix has a regression test, and `docs/WIKI.md` gets a Session Log entry.

---

## Fix status (2026-12-19, branch `claude/security-fixes`)

All 13 work-plan items are implemented. Regression tests are in `tests/test_security_fixes.py` unless noted. Full `pytest -v` passes (172 tests, JS DOM tests included).

| ID | Status | What changed |
|---|---|---|
| H1 | Fixed | Only *trusted uploaders* count: `AppConfig.trusted_uploader_ids`, or the bot application's owner/team when that is empty (`disbott/trust.py`). `ArchiveTrackerStore` itself rejects everyone else, so the bot, `/scan`, Scan Discord and the pre-upload sync all obey it. The manifest staged on this PC is registered before an upload starts and one from Discord never replaces it. The hash copied from a manifest is stored as `expected_sha256`; `sha256` is set only after the bytes were hashed. **Cleanup** re-fetches every message (author, forum, file name, size) and then downloads and hashes every chunk against the **local** `.staging.json` (`disbott/remote_proof.py`). Any doubt or network error keeps the files. It runs only when the user starts it; drawing the page or finishing an upload no longer deletes anything. |
| H2 pt 1 | Fixed | If `auth.json` is missing while a token or tracker state exists, web setup is refused (`needsReset`) and the CLI fails closed (`ERR_AUTH_MISSING`). The lock screen's **Reset stored secrets** (type RESET) wipes the token, tracker state, private-title map, damaged config copies and the signed-in browser profile before a new password can be set. |
| H2 pt 2 | Fixed | The bot token, tracker state, private-title map, restore journal and program approvals are sealed with DPAPI plus a 32-byte data key used as DPAPI entropy (`dpapi+k1:`). The key is wrapped in `auth.json` under an Argon2id-derived key (`dpapi+kek:`) and is held in memory (`disbott/vault.py`) only while unlocked. A password change re-wraps the same key. Legacy files are re-sealed on the first unlock. Limit: malware running as the user *while Disbott is unlocked* can still read process memory; this protects the locked state. |
| M1 | Fixed | `_interaction_authorized` fails closed when `guild_permissions` is missing. Trusted uploaders are allowed. |
| M2 | Fixed | Explicit 7-Zip/`bw` paths are used only inside standard install folders or `<app>/tools`; anything else is ignored with a warning. The UI changes them only through `set_program_path`, which re-checks the app password; `update_settings` refuses them. `_is_in_cwd` now uses `is_relative_to`. The Authenticode signature is checked with `WinVerifyTrust` right before use (`disbott/signatures.py`): a broken signature is always refused, the expected publisher is accepted, and anything else runs only from Program Files or after an approval of that exact file (path and SHA-256, sealed with the app password). Settings keeps showing a note for programs without their publisher's signature. Limit: for npm's `bw.cmd` the approval covers the script, not the Node files behind it. |
| M3 | Fixed | Owner-only DACL by user SID (`SetNamedSecurityInfoW`, falling back to the absolute `System32\icacls.exe` with `*SID`). Private files are created with the DACL (`CreateFileW` + SECURITY_ATTRIBUTES), so there is no TOCTOU window. Folders are pre-created with `ensure_private_dir`, and failures are logged. |
| M4 | Fixed (partly by design) | Token accepted in the `X-Disbott-Token` header only. At most 8 concurrent connections per bridge. Chromium's loopback override flag is **kept**: Discord's page needs it to reach `127.0.0.1` under Local Network Access. The comment in `browser_runner.py` explains this, and the bridge stays protected by the token, Host and Origin checks. |
| M5 | Fixed | The console paste script is Advanced-mode only and comes with a warning (UI tooltip, `CONSOLE_PASTE_GUIDE`, CLI `--manual-console`). |
| L1 | Fixed | A plaintext token in `config.json` is accepted once and encrypted on the next save. |
| L2, A2 | Fixed | The source SHA-256 is no longer in anything posted on Discord: not in the post body, the uploaded `.staging.json` or the index the bot attaches (`public_bytes()` in `models.py`). Private Title backups also leave out the exact source size. The local files and the Bitwarden notes keep both, and restore reads them from the notes, then from the index. `private_title_mode` is on for new installs; a config without the key keeps it off. Old posts keep their hashes. |
| L3 | Fixed | Integer settings are clamped. A corrupt `config.json` is moved to `config.json.corrupt-<time>` and defaults are used. A token DPAPI cannot decrypt is kept and reported, and the app still starts. |
| L4 | Fixed | Restore extracts into `.<name>.partial-<time>`, checks the SHA-256 there, then moves files in without replacing anything (`ERR_RESTORE_TARGET_EXISTS`). Symlinks, junctions and other reparse points anywhere in the extracted tree are rejected. |
| L5 | Fixed | `.github/workflows/ci.yml`: Windows pytest, fresh `npm ci && npm run build` compared with the committed `dist`, `pip-audit`, `bandit -ll`, `npm audit`, `gitleaks`; actions pinned by commit SHA. `requirements.lock` now has hashes (same versions) and is installed with `--require-hashes`. |
| L6 | Documented | README warns that automating a user account is against Discord's Terms of Service. |
| N1 | Fixed | Strict CSP injected into `web/dist/index.html` at build time (`script-src 'self'`, no `unsafe-eval`, `object-src`/`base-uri`/`frame-src` `'none'`). Verified in WebView2 that the pywebview bridge works under it. Top-level navigation away from the local origin is cancelled, external links open in the browser, and downloads are off. |
| N2 | Fixed | Purge needs the configured forum and trusted IDs. It re-fetches each message (author and file name must match) and each thread (`parent_id` must be the forum, `owner_id` trusted, and nobody but trusted uploaders and this bot may have posted in it), then asks the user with the real counts before deleting anything. A network error stops it, and a failed delete keeps the tracker entry so it can be repeated. |
| N3 | Fixed | `--bot-token` removed; `config`/`discover` take `--bot-token-stdin`, with a hidden prompt when run interactively. |
| N4 | Fixed | DevTools need `run_gui.py --debug` **and** `DISBOTT_WEB_DEBUG=1`, and log a warning. |
| N5 | Fixed | Non-Disbott exceptions reach the page as "Something went wrong (ref XXXXXX)"; the redacted traceback is logged under that reference. |

Not verified here: the CI workflow has not run yet (it runs on the first push to GitHub).
