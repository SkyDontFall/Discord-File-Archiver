# Security Fix Plan (2026-12-21)

Implementation plan for every finding in [SECURITY_AUDIT_2026-12-19.md](SECURITY_AUDIT_2026-12-19.md): 18 audited
(H1-H2, M1-M5, L1-L6, N1-N5) plus 2 found while planning (A1-A2). **It replaces the audit's work plans.**

## Status (2026-12-22)

The plan was written against `main` while most of the fixes already existed as uncommitted work elsewhere. That work
is now one PR; the gaps it left are separate PRs on top. Details per finding: the audit's *Fix status* table.

| Findings | State |
|---|---|
| L1, L3, L4, L5, L6, M1, M3, M4, M5, N1, N3, N4, N5, A1, H2 part 1 | Done |
| H1, N2 | Done. The full download and hash check is mandatory (decision 1 below) |
| L2, A2 | Open: the uploaded manifest and the bot's index still carry the source hash and size |
| M2 | Partly: location allowlist and password re-check are in, signature checks are not |
| H2 part 2 | Partly: bot token and tracker state are in the vault, private titles and restore state are not |

Where the code differs from the text below: the vault uses DPAPI with a password-wrapped key as extra entropy instead of
AES-GCM (phase 7), and the strict CSP works in WebView2 without `'unsafe-eval'` (phase 4).

## What changed from the audit

| Topic | Audit says | Actual |
|---|---|---|
| H1 cleanup gate | Compare the record's `sha256` with the local manifest | **Does not work.** `record_uploaded_attachment()` copies the *expected* hash into the record, so a forged chunk always matches. Reproduced: junk with the right name and size gave `verified_complete`, and `cleanup_verified_staging()` deleted the good copy. |
| H1 allowlist | Filter in `on_message` | Not enough. Both functions in `scan.py` ingest over REST and never look at the author. `/scan` bypasses `on_message` too. |
| H1 deletion | After upload | `_backup_state()` also deletes staging as a side effect of drawing the page. |
| L2 | Drop the SHA from the post body | Not enough. The uploaded `.staging.json` and the bot's `.index.json` also carry it. |
| N1 CSP | `script-src 'self'` | Likely breaks the UI. pywebview 6.2.1 builds the API with `new Function` and returns results through `eval`. `frame-ancestors` is also ignored in a `<meta>` CSP. |
| M5 | Move the script behind Advanced mode | The button is already Advanced-only. The backend check and the warning are missing. |

**A1 (High) - `run_bot.py` uses the wrong folder.** Since `b0c4cc7`, state lives in `default_data_dir()`, but `run_bot.py`
still passes the repo root to `AppConfig.load()` and `verify_cli_auth_if_configured()`. After migration it finds no
`auth.json` (password gate skipped) and no token (the bot cannot start).

**A2 (Medium) - Private Title mode still publishes the source hash and size.** `prepare_and_stage()` puts the real
`original_sha256` and `original_size` in the manifest, and `to_dict(strip_local_paths=True)` does not mask them.

## Phase 1 - Safety net and one-line fixes (S)

Windows CI comes first: DPAPI, ACL and WebView2 code cannot be tested on Linux.

1. **L5a** `.github/workflows/ci.yml`: `windows-latest`, `pytest -v` including the Node DOM test. Mark
   `test_set_bot_token_is_saved_encrypted` Windows-only (it fails elsewhere by design).
2. **A1** `run_bot.py`: use `resolve_app_home(_ROOT)` for config, logs and auth.
3. **M1** `_interaction_authorized()`: deny when `guild_permissions` is `None`.
4. **M4** `uploader.py`: remove the `?token=` path; compare tokens as bytes (non-ASCII input raises `TypeError` today);
   cap concurrent requests at 8. Test whether the `local-network-access` grant alone is enough, and drop
   `--ip-address-space-overrides` if so; otherwise document why it stays.
5. **N3** `cli.py`: remove `--bot-token VALUE` from `config` and `discover`; add `--bot-token-stdin`, keep the `getpass` prompt.
6. **N4** `web_gui.py`: DevTools need both `DISBOTT_WEB_DEBUG=1` and `--debug`, and log a warning.
7. **N5** `web_api.py`: generic message plus log reference in `_requires_unlock` **and** in the `_thread()` toast.

*Tests:* `perms=None` denied; query token gives 403; `run_bot` prompts when only the data dir has `auth.json`; exception text never reaches the page.

## Phase 2 - Stop data loss and wrong deletions: H1, N2 (M)

1. **Config:** `trusted_uploader_ids`, validated as snowflakes. Settings pre-fills the bot application's owner
   (`GET /applications/@me`); the user confirms or replaces it. If empty, block uploads, cleanup and purge, and show a setup prompt.
2. **One ingest rule:** pass `author_id` through `record_uploaded_attachment()` and `ingest_staging_manifest()`, and enforce
   the allowlist there, so `on_message`, `/scan`, `scan_discord_channel()` and `sync_archive_with_discord()` all obey it. Log rejects.
3. **Local manifest wins:** register it in the tracker when an upload starts. A remote manifest never replaces a registered
   entry, and a missing `bitwarden_item_id` on either side counts as a conflict when chunk hashes differ.
4. **Honest hashes:** store the copied value as `expected_sha256`; only set `sha256` when bytes were actually hashed.
   Chunks with no expected size become `UNVERIFIED`, not `VERIFIED`. Keep reading old state and index files.
5. **Cleanup gate**, shared by all four callers (`_backup_state`, `_try_auto_verify_and_clean`, `verify_and_clean`,
   CLI `inspect --clean-staging`). Before deleting, re-fetch each message and require: trusted author, configured forum
   thread, matching filename and size, and a match with the **local** manifest. Any failure or network error keeps the files.
   Remove deletion from `_backup_state()`.
6. **Optional deep verify:** a button that downloads and hashes every chunk before cleanup.
7. **Purge (N2):** re-fetch each message; delete only trusted-author messages with the expected filename in a thread whose
   `parent_id` is the forum. Delete the thread only if a trusted uploader owns it and nobody else has posted, ignoring the
   bot's own messages. Show the counts in the confirm dialog.

*Migration:* old records have no `author_id`. They cannot be used for cleanup, purge or skip-upload until a scan fills it in.
*Tests:* turn the reproduction above into a regression test; untrusted author rejected on all four ingest paths; network error blocks cleanup; purge leaves others' messages alone.

## Phase 3 - Lock and secrets on disk: H2 part 1, M3, L1, L3 (M)

1. **H2** Add `secrets_present()`: true if a stored token, `tracker_state.json` or the config sentinel exists. If true and
   `auth.json` is missing, `auth_submit()` refuses first-run setup and the CLI and `run_bot.py` stop. The only way on is
   "Reset", which wipes the token, tracker state, private titles and browser profile after a typed confirmation.
   Checking real files means that deleting the sentinel alone does not help. Upgrades that never had a password get a
   one-time setup path only when no sentinel exists and the token is re-entered.
2. **M3** Rewrite `apply_restrictive_permissions()`: `%SystemRoot%\System32\icacls.exe`, grant by the process token's SID,
   check the exit code, log failures and show them in Health. Restrict the data dir **before** writing files into it.
3. **L1** On Windows, load a plaintext token once, re-save it encrypted and drop the plaintext key. If encryption fails, refuse it.
4. **L3** Safe per-field parsing with defaults and a visible warning; clamp compression to 0-9 and idle lock to 1-1440.
   Keep a corrupt file as `config.json.bad` and treat it as "secrets present".

*Tests:* deleting `auth.json`, the sentinel or both never unlocks; corrupt config still starts; ACL checked on Windows CI with a spoofed `USERNAME`.

## Phase 4 - UI and executable trust: N1, M2, M5 (M)

1. **N1** Test in WebView2 first. Switch the event pump to `window.run_js()`. Try the strict policy; if pywebview's bridge fails,
   add only `'unsafe-eval'`, which still blocks inline and remote scripts. Apply it to the production build only (Vite dev
   needs inline scripts), omit `frame-ancestors`, and refuse navigation away from the local origin.
2. **M2** Move the two executable paths out of `update_settings()` into `set_executable_path(kind, path, password)`.
   Verify the Authenticode signature and publisher; unsigned or npm builds (`bw.cmd`) need an explicit override and show a
   permanent warning. Re-check right before use. `_is_in_cwd()` uses `is_relative_to()`.
   Also fix the `tools\bw.exe` mismatch: `setup_tools.ps1` checks the repo, the app now checks the data dir.
3. **M5** `copy_paste_script()` refuses unless Advanced mode is on, and shows the self-XSS warning before copying.

*Tests:* `_is_in_cwd` with nested folders; path change without password refused; script refused in Simplified mode. Manual: every page works with CSP on Windows.

## Phase 5 - Privacy and restore: L2, A2, L4, L6 (M)

1. **L2 + A2** Never publish `original_sha256`: strip it from the uploaded manifest, post body and bot-attached index. In private
   mode also strip `original_size`. Keep both in the local manifest and Bitwarden notes, and let restore read the hash
   from the notes. This needs separate local and upload copies of the manifest. `private_title_mode` defaults to on for new installs only.
2. **L4** Extract into a new `<archive>_<timestamp>.partial` folder, check links **and** Windows reparse points, verify the hash,
   then rename. Never merge into a non-empty folder. Remove the partial folder on cancel; keep chunks for resume.
3. **L6** README: state the Discord ToS risk of automating a user account.

*Limits:* existing Discord posts keep their hashes; the README should say so.
*Tests:* serialized uploads contain no source hash; old manifests still restore with verification; existing files survive a restore.

## Phase 6 - Supply chain: L5b (S)

1. Hashed `requirements.lock` for the supported Windows Python versions; install with `--require-hashes` in `setup_tools.ps1` and CI.
2. CI jobs: `pip-audit`, `npm audit`, `bandit`, `gitleaks`, and `npm ci && npm run build` compared with the committed `web/dist`.
   Pin actions to commit SHAs with `permissions: contents: read`.

## Phase 7 - Password-derived encryption: H2 part 2 (L)

Last because it changes storage formats and depends on phase 3.

1. A random data key encrypts the bot token, tracker state, private titles and retrieval state (AES-GCM, then DPAPI).
   An Argon2id key with its own salt wraps the data key, so changing the password only re-wraps it.
2. The key exists in memory only while unlocked. Migrate atomically on the first successful unlock, and keep the old files until the new ones read back.
3. A forgotten password means Reset, re-entering the token and rebuilding the tracker with Scan Discord. Say so at setup.
4. Document the limit: this does not stop malware running as the same user while the app is unlocked.

## Coverage

| Phase | Findings |
|---|---|
| 1 | L5 (tests), A1, M1, M4, N3, N4, N5 |
| 2 | H1, N2 |
| 3 | H2 (part 1), M3, L1, L3 |
| 4 | N1, M2, M5 |
| 5 | L2, A2, L4, L6 |
| 6 | L5 (rest) |
| 7 | H2 (part 2) |

**Done for each phase:** a regression test per finding, full `pytest -v` green on Windows CI, `web/dist` rebuilt if the UI
changed, findings marked fixed in the audit, and a `docs/WIKI.md` Session Log entry.

## Decisions for the owner

*Decided 2026-12-22:* (1) the content check is mandatory before cleanup; (2) phase 7 goes ahead, keeping the DPAPI vault design.

1. **Cleanup proof (phase 2).** Recommended: live re-check of author, name and size, with deep verify optional. Making deep verify
   mandatory is the only proof of content, but it re-downloads every backup in full.
2. **Phase 7.** Recommended: do it, last. Without it, phase 3 stops casual bypass, but anyone using the Windows account can still decrypt the files.
