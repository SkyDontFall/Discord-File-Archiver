# Disbott Bento Dashboard UI Specification

> **Visual Reference:** `disbott_bento_v8.html` (in conversation artifacts)
> **Target Modules:** `disbott/theme.py`, `disbott/gui.py`
> **Minimum Window Size:** `640x480` (`root.minsize(640, 480)`)

---

## 1. Layout Architecture (Bento Grid)

1. **Top Header Bar (Clean, Minimal)**
   - Left: App title (`Disbott`) + subtle badge.
   - Right: **In-app `Simplified / Advanced` toggle** (persisted user preference).
     - **Both modes expose all the same setting parameters** — nothing is hidden in Simplified mode.
     - **Simplified**: plain-language status labels and essential progress/info.
     - **Advanced**: exposes underlying technical details (`7z` CLI flags `-t7z -mhe=on -v950m`, `BW_SESSION` env status, `LocalUploadServer` `127.0.0.1:<port>`, SHA-256 hashes, Forum thread IDs, and verbose scrubbed logs).

2. **Main Bento Grid (Locked Heights — Zero Layout Jumping)**
   - **Desktop / Wide (`>= 1024px`)**: 2-column Bento split (`2/3` left, `1/3` right), `grid-rows-1`, filling the window height.
   - **Narrow / Stacked (`< 1024px`)**: `grid-rows-[1fr_268px]` so the top workspace takes `1fr` and **Live Telemetry** stays locked at a fixed bottom height without jumping when switching tabs.
   - **Spacing:** Balanced padding/gaps (`16px` grid gap, `16px` card padding) — no user-facing spacing toggle.

3. **Left Column (2/3 width)**
   - **Quick Actions Card (Dedicated Section, top):**
     - `Open Discord Web` (opens/focuses the Discord Web session so the user can watch live chunk uploads).
     - `BW: Unlocked / Locked` (Bitwarden CLI `BW_SESSION` unlock/status modal).
     - `Lock App` (locks Disbott behind the Argon2id + DPAPI auth gate).
   - **Active Workspace Card (fills remaining height, internal scroll if needed):**
     - Horizontal view tabs: `Backup`, `Retrieve`, `Tracker Bot`, `Settings`.
     - **Consistent box size**: switching between views must never resize the Workspace card or shift the Live Telemetry panel.
     - **Tracker Bot buttons**: clean labels **without leading slashes** (`Scan`, `Status`, `Export Index`).

4. **Right Column (1/3 width) — Full-Height Live Telemetry**
   - Stretches to the bottom of the window.
   - **Health Summary**: compact status tiles (`Bot Online`, `Bitwarden`, `7-Zip / Auth`).
   - **Pipeline Logs Box**:
     - Always displays **at least 3 log lines** at all times (`min-height` sized for `>= 3` lines + header).
     - **Expand Logs** button: expands the logs panel to **fill the app window** (`#bento-grid`), *not* OS-level fullscreen, with a **Back to Dashboard** button to restore.

5. **Tooltips**
   - Add clear hover tooltips on non-obvious controls and indicators (`Simplified / Advanced`, `Open Discord Web`, `BW_SESSION`, `Lock App`, `Expand Logs`, `Scan` / `Status` / `Export Index`, `Private Title Mode`, `DPAPI` / `Argon2id` statuses).
