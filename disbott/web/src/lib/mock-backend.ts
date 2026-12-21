// Fake backend for `npm run dev` and screenshot tests. It mimics disbott/web_api.py closely
// enough to click through every screen; nothing here touches real files or services.
import type { Backend } from "./backend"
import type { AppState, BridgeEvent, Chunk, LogEntry, Result, TrackedArchive } from "./types"

const GB = 1024 ** 3
const MB = 1024 ** 2
const hash = () => Array.from({ length: 64 }, () => "0123456789abcdef"[Math.floor(Math.random() * 16)]).join("")
const daysAgo = (d: number) => new Date(Date.now() - d * 86400_000).toISOString()

const archives: TrackedArchive[] = [
  { name: "Photos_2025_a8f3", originalName: "Photos 2025", sourceKind: "folder", chunks: 7, expectedChunks: 7, missing: 0, sizeBytes: 6.4 * GB, originalSizeBytes: 8.1 * GB, compressedSizeBytes: 6.4 * GB, status: "complete", updatedAt: daysAgo(2), threadId: "1313422907112837120", threadUrl: "https://discord.com/channels/1/2" },
  { name: "Projects_backup_77c1", originalName: "Projects", sourceKind: "folder", chunks: 3, expectedChunks: 3, missing: 0, sizeBytes: 2.1 * GB, originalSizeBytes: 3.4 * GB, compressedSizeBytes: 2.1 * GB, status: "complete", updatedAt: daysAgo(5), threadId: "1312009553001234432", threadUrl: "https://discord.com/channels/1/2" },
  { name: "GameClips_e19d", originalName: "Game Clips", sourceKind: "file", chunks: 11, expectedChunks: 12, missing: 1, sizeBytes: 11.2 * GB, originalSizeBytes: 12.6 * GB, compressedSizeBytes: 11.2 * GB, status: "incomplete", updatedAt: daysAgo(8), threadId: "1309885012345678848", threadUrl: "https://discord.com/channels/1/2" },
  { name: "Documents_2026-11-28_0912", originalName: "Documents", sourceKind: "folder", chunks: 1, expectedChunks: 1, missing: 0, sizeBytes: 412 * MB, originalSizeBytes: 640 * MB, compressedSizeBytes: 412 * MB, status: "complete", updatedAt: daysAgo(9), threadId: "1308201234567890944", threadUrl: "https://discord.com/channels/1/2" },
]

function initialState(): AppState {
  return {
    locked: true,
    auth: { configured: true, notice: "", lockoutSeconds: 0 },
    advanced: false,
    health: { bot: "online", botError: null, bitwarden: "locked", sevenZip: "ok", forum: "#backups", uploadPort: null, uploading: false },
    settings: {
      forumLink: "https://discord.com/channels/1180000000000000000/1312000000000000000",
      botTokenSet: true,
      guildId: "1180000000000000000",
      channelId: "1312000000000000000",
      chunkSizeMb: 950,
      passwordLength: 32,
      bitwardenItemFormat: "DissBot - {datetime} - {original_name} - {encrypted_name}",
      bitwardenPlaceholders: ["{datetime}", "{date}", "{time}", "{original_name}", "{encrypted_name}", "{archive_name}", "{size}"],
      stagingDir: "staging",
      restoreDir: "restore",
      pasteDelayMs: 1500,
      idleLockMin: 15,
      lockOnMinimize: false,
      lockOnSessionLock: true,
      skipUploaded: true,
      privateTitleDefault: true,
      sevenZipPath: "",
      bitwardenPath: "",
      resolvedSevenZip: "C:\\Program Files\\7-Zip\\7z.exe",
      resolvedBitwarden: "C:\\Users\\you\\AppData\\Roaming\\npm\\bw.exe",
      sevenZipPathTrusted: true,
      sevenZipNote: "This 7-Zip is not signed. It is accepted because only an administrator can change that folder.",
      bitwardenPathTrusted: true,
      trustedUploaderIds: [],
      trustedUploaderFallback: ["123456789012345678"],
    },
    backup: {
      sourcePath: null, sourceKind: null, sourceSizeBytes: 0, archiveName: "", privateTitle: true, autoUpload: false, step: "source", busy: false,
      stageProgress: 0, stageLabel: "", uploadProgress: 0, chunkSizeMb: 950, chunks: [], stagingDir: null, archiveFilename: null,
      pending: [{ path: "staging/Music_Library/Music_Library.staging.json", name: "Music_Library", originalName: "Music Library", chunks: 2, sizeBytes: 1.4 * GB, createdAt: daysAgo(1) }],
    },
    archives,
    restore: { indexPath: null, index: null, outputDir: "C:\\Users\\you\\Disbott\\restore", progress: 0, phase: "idle", busy: false, done: false, finalDir: null, label: "" },
  }
}

export function createMockBackend(): Backend {
  const s = initialState()
  const listeners = new Set<(events: BridgeEvent[]) => void>()
  let logId = 0
  const send = (...events: BridgeEvent[]) => setTimeout(() => listeners.forEach((l) => l(events)), 0)
  const push = (...keys: (keyof AppState)[]) =>
    send({ type: "state", state: Object.fromEntries(keys.map((k) => [k, structuredClone(s[k])])) as Partial<AppState> })
  const log = (message: string, level: LogEntry["level"] = "info", source: LogEntry["source"] = "app", detail?: string) =>
    send({ type: "log", entry: { id: ++logId, time: new Date().toTimeString().slice(0, 8), level, source, message, detail } })
  const toast = (level: "success" | "error" | "info" | "warning", title: string, description = "") => send({ type: "toast", level, title, description })
  const every = (ms: number, tick: () => boolean) => {
    const id = window.setInterval(() => tick() && clearInterval(id), ms)
  }
  const ok = (extra: Record<string, unknown> = {}): Result => ({ ok: true, ...extra })
  const fail = (error: string, extra: Record<string, unknown> = {}): Result => ({ ok: false, error, ...extra })
  const b = s.backup

  const loadChunks = (name: string, size: number) => {
    const count = Math.max(1, Math.ceil(size / (s.settings.chunkSizeMb * MB)))
    b.chunks = Array.from({ length: count }, (_, i): Chunk => ({
      name: `${name}.7z.${String(i + 1).padStart(3, "0")}`,
      sizeBytes: i === count - 1 ? size - (count - 1) * s.settings.chunkSizeMb * MB : s.settings.chunkSizeMb * MB,
      sha256: hash(),
      state: "staged",
      progress: 0,
    }))
    b.stagingDir = `staging\\${name}`
    b.archiveFilename = `${name}.7z`
  }

  const finishVerify = () => {
    const compSize = b.chunks.reduce((sum, c) => sum + c.sizeBytes, 0) || b.sourceSizeBytes
    archives.unshift({ name: b.archiveName, originalName: b.sourcePath?.split("\\").pop() ?? b.archiveName, sourceKind: b.sourceKind ?? "file", chunks: b.chunks.length, expectedChunks: b.chunks.length, missing: 0, sizeBytes: compSize, originalSizeBytes: b.sourceSizeBytes, compressedSizeBytes: compSize, status: "complete", updatedAt: new Date().toISOString(), threadId: "1314000000000000000", threadUrl: "https://discord.com/channels/1/2" })
    log("Verified all chunks on Discord and removed the staging folder.", "success", "stage")
    toast("success", "Backup finished", "Your files are safely on Discord.")
    methods.reset_backup()
    push("archives")
  }

  const methods: Record<string, (...a: never[]) => Result | AppState | string> = {
    get_state: () => structuredClone(s),
    heartbeat: () => ok(),
    auth_submit: (pw: string) => {
      if (!pw) return fail("Enter your app password.")
      s.locked = false
      setTimeout(() => {
        log("Disbott unlocked.")
        log("Tracker bot connected, watching #backups.", "success", "bot")
      }, 10)
      return ok({ state: structuredClone(s) })
    },
    lock: () => {
      s.locked = true
      s.health.bitwarden = "locked"
      send({ type: "state", state: { locked: true, auth: { ...s.auth, notice: "Locked manually." } } })
      return ok()
    },
    answer: () => ok(),
    set_advanced: (v: boolean) => ((s.advanced = v), push("advanced"), ok()),
    bitwarden_unlock: (key: string) => {
      if (!key.trim()) return fail("Paste the BW_SESSION key first.")
      s.health.bitwarden = "unlocked"
      log("Bitwarden vault unlocked for this session.", "success")
      push("health")
      return ok()
    },
    bitwarden_lock: () => ((s.health.bitwarden = "locked"), log("Cleared the in-memory Bitwarden session key."), push("health"), ok()),
    bitwarden_sync: () => (log("Bitwarden vault synced with the server.", "success"), ok()),
    pick_source: (kind: string) => {
      const folder = kind === "folder"
      b.sourcePath = folder ? "D:\\Media\\Vacation Videos 2026" : "D:\\Exports\\project-final.mov"
      b.sourceKind = folder ? "folder" : "file"
      b.sourceSizeBytes = folder ? 3.7 * GB : 1.6 * GB
      b.archiveName = folder ? "Vacation_Videos_2026" : "project-final"
      log(`Source selected: ${b.sourcePath.split("\\").pop()}`, "info", "stage", `Source selected: ${b.sourcePath}`)
      push("backup")
      return ok()
    },
    set_backup: (patch: Partial<AppState["backup"]>) => (Object.assign(b, patch), push("backup"), ok()),
    reset_backup: () => {
      Object.assign(b, { sourcePath: null, sourceKind: null, sourceSizeBytes: 0, archiveName: "", step: "source", stageProgress: 0, uploadProgress: 0, chunks: [], stagingDir: null, archiveFilename: null })
      push("backup")
      return ok()
    },
    resume_staged: (path: string) => {
      const p = b.pending.find((x) => x.path === path)
      if (!p) return fail("Not found")
      Object.assign(b, { sourcePath: p.originalName, sourceKind: "folder", sourceSizeBytes: p.sizeBytes, archiveName: p.name, step: "upload", stageProgress: 100 })
      loadChunks(p.name, p.sizeBytes)
      push("backup")
      return ok()
    },
    start_staging: () => {
      if (s.health.bitwarden !== "unlocked") return fail("Unlock Bitwarden first.", { needs: "bitwarden" })
      b.busy = true
      b.step = "stage"
      b.stageProgress = 0
      b.stageLabel = "Encrypting"
      b.canCancelStaging = true
      b.cancellingStaging = false
      log(`Encrypting ${b.sourcePath?.split("\\").pop()}…`, "info", "stage", `Exec: 7z a -t7z -mhe=on -v${s.settings.chunkSizeMb}m (password via stdin)`)
      push("backup")
      every(120, () => {
        if (b.cancellingStaging) {
          Object.assign(b, { busy: false, step: "source", stageProgress: 0, stageLabel: "", canCancelStaging: false, cancellingStaging: false })
          log("Staging cancelled. Partial files and the Bitwarden entry were removed.", "warn", "stage")
          toast("info", "Staging cancelled", "Nothing was kept; start again when ready.")
          push("backup")
          return true
        }
        b.stageProgress = Math.min(100, b.stageProgress + 3 + Math.random() * 3)
        if (b.stageProgress >= 100) {
          loadChunks(b.archiveName, b.sourceSizeBytes)
          Object.assign(b, { busy: false, step: "upload", canCancelStaging: false })
          log(`Staged ${b.archiveFilename}: ${b.chunks.length} encrypted chunk(s), verified.`, "success", "stage")
          toast("success", "Archive staged", `${b.chunks.length} encrypted chunk(s) ready to upload.`)
        }
        push("backup")
        return b.stageProgress >= 100
      })
      return ok()
    },
    start_upload: () => {
      if (!s.settings.forumLink) return fail("Add your Discord forum link in Settings first.", { needs: "settings" })
      b.busy = true
      s.health.uploading = true
      s.health.uploadPort = 52817
      log(`Uploading ${b.archiveFilename} through Discord Web…`, "info", "upload", "LocalUploadServer on 127.0.0.1:52817")
      push("backup", "health")
      let i = 0
      every(110, () => {
        const c = b.chunks[i]
        if (!c) {
          Object.assign(b, { busy: false, step: "verify", uploadProgress: 100 })
          s.health.uploading = false
          s.health.uploadPort = null
          log("All chunks uploaded and verified!", "success", "upload")
          toast("success", "Upload complete", "Every chunk was posted. Verify the content on Discord to remove the local files.")
          push("backup", "health")
          return true
        }
        if (c.state === "staged") Object.assign(c, { state: "uploading", progress: 5 })
        else if (c.progress < 100) c.progress = Math.min(100, c.progress + 8 + Math.random() * 8)
        else {
          c.state = "confirmed"
          i += 1
          log(`Verified sent (${i}/${b.chunks.length}): ${c.name}`, "info", "upload")
        }
        b.uploadProgress = (b.chunks.filter((x) => x.state === "confirmed").length / b.chunks.length) * 100
        push("backup")
        return false
      })
      return ok()
    },
    stop_upload: () => ok(),
    cancel_staging: () => {
      if (b.step !== "stage") return fail("No staging job is running.")
      Object.assign(b, { cancellingStaging: true, stageLabel: "Cancelling" })
      push("backup")
      return ok()
    },
    cancel_restore: () => {
      if (!s.restore.busy) return fail("No restore is running.")
      Object.assign(s.restore, { cancelling: true, label: "Cancelling" })
      push("restore")
      return ok()
    },
    cancel_verify: () => ((b.cancellingVerify = true), push("backup"), ok()),
    verify_and_clean: () => {
      Object.assign(b, { busy: true, verifying: true, cancellingVerify: false, verifyProgress: 0 })
      log("Downloading chunks from Discord to compare them with the local files…", "info", "stage")
      push("backup")
      every(100, () => {
        if (b.cancellingVerify) {
          Object.assign(b, { busy: false, verifying: false, cancellingVerify: false, verifyProgress: 0 })
          log("Verification cancelled. The local files were kept.", "warn", "stage")
          push("backup")
          return true
        }
        b.verifyProgress = Math.min(100, (b.verifyProgress ?? 0) + 4)
        push("backup")
        if (b.verifyProgress < 100) return false
        Object.assign(b, { busy: false, verifying: false, verifyProgress: 0 })
        finishVerify()
        return true
      })
      return ok()
    },
    toggle_bot: () => {
      s.health.bot = s.health.bot === "online" ? "offline" : "online"
      log(s.health.bot === "online" ? "Tracker bot connected." : "Tracker bot stopped.", "info", "bot")
      push("health")
      return ok()
    },
    scan: () => {
      log("Scanning the Discord forum for backups…", "info", "bot")
      setTimeout(() => (log(`Scan complete: 38 message(s), updated ${archives.length} archive(s).`, "success", "bot"), toast("success", "Scan complete")), 900)
      return ok()
    },
    export_index: (name: string) => (log(`Exported ${name}.index.json.`, "success", "bot"), ok()),
    delete_archive: (name: string) => {
      const idx = archives.findIndex((x) => x.name === name)
      if (idx !== -1) archives.splice(idx, 1)
      s.archives = [...archives]
      push("archives")
      log(`Removed '${name}' from tracker.`, "info", "bot")
      return ok()
    },
    dismiss_scan_reconcile: () => ok(),
    reupload_missing_archive: () => ok(),
    purge_archive_everywhere: (name: string) => {
      const idx = archives.findIndex((x) => x.name === name)
      if (idx !== -1) archives.splice(idx, 1)
      s.archives = [...archives]
      push("archives")
      return ok()
    },
    select_restore: (name: string) => {
      const a = archives.find((x) => x.name === name) ?? archives[0]
      s.restore = {
        ...s.restore,
        indexPath: `bot_data\\indexes\\${a.name}.index.json`,
        index: { archiveName: a.name, archiveFilename: `${a.name}.7z`, originalName: a.originalName, chunks: a.chunks, totalChunks: a.expectedChunks ?? a.chunks, sizeBytes: a.sizeBytes, complete: a.status === "complete", bitwardenItem: `DissBot - ${a.originalName}`, missing: a.missing ? [a.chunks + 1] : [], threadId: a.threadId },
        phase: "idle", progress: 0, done: false, finalDir: null,
      }
      push("restore")
      return ok()
    },
    latest_index: () => methods.select_restore(archives[0].name as never),
    import_index: () => methods.select_restore(archives[1].name as never),
    set_restore_dir: (p: string) => ((s.restore.outputDir = p), push("restore"), ok()),
    start_restore: () => {
      if (s.health.bitwarden !== "unlocked") return fail("Unlock Bitwarden first.", { needs: "bitwarden" })
      const r = s.restore
      Object.assign(r, { busy: true, phase: "links", progress: 0, label: "Refreshing Discord links" })
      push("restore")
      every(90, () => {
        if (r.cancelling) {
          Object.assign(r, { busy: false, cancelling: false, phase: "idle", label: "" })
          log("Restore cancelled. Downloaded chunks are kept, so starting again resumes.", "warn", "restore")
          toast("info", "Restore cancelled", "Downloaded chunks are kept for resuming.")
          push("restore")
          return true
        }
        r.progress = Math.min(100, r.progress + 1.5 + Math.random() * 2)
        r.phase = r.progress < 5 ? "links" : r.progress < 70 ? "download" : "extract"
        r.label = r.phase === "download" ? `Downloading chunk ${Math.ceil((r.progress / 70) * (r.index?.chunks ?? 1))}` : r.phase === "extract" ? "Decrypting and extracting" : r.label
        if (r.progress >= 100) Object.assign(r, { busy: false, phase: "done", done: true, finalDir: `${r.outputDir}\\${r.index?.originalName}`, label: "" })
        push("restore")
        if (r.done) toast("success", "Restore complete", r.finalDir ?? "")
        return r.done
      })
      return ok()
    },
    update_settings: (patch: Partial<AppState["settings"]>) => {
      Object.assign(s.settings, patch)
      if ("chunkSizeMb" in patch) b.chunkSizeMb = s.settings.chunkSizeMb
      push("settings", "backup")
      return ok()
    },
    set_program_path: (kind: string, path: string, pw: string, approve?: boolean) => {
      if (!pw) return fail("Incorrect app password.")
      const note = `This ${kind === "sevenZipPath" ? "7-Zip" : "Bitwarden CLI"} is not signed`
      if (path && !approve) return { ok: false, error: `${note}, so it needs your approval before it can run.`, needsApproval: true }
      if (kind === "sevenZipPath") s.settings.sevenZipNote = path ? `${note}. You approved exactly this file.` : ""
      else s.settings.bitwardenNote = path ? `${note}. You approved exactly this file.` : ""
      if (kind === "sevenZipPath") s.settings.sevenZipPath = path
      else s.settings.bitwardenPath = path
      push("settings")
      return ok()
    },
    detect_trusted_uploader: () => ok({ ids: ["123456789012345678"] }),
    reset_stored_secrets: (text: string) => {
      if (String(text).trim().toUpperCase() !== "RESET") return fail("Type RESET to confirm.")
      s.auth = { configured: false, notice: "Stored secrets were wiped. Set a new app password.", lockoutSeconds: 0 }
      return ok({ state: { locked: true, auth: structuredClone(s.auth) } })
    },
    set_bot_token: (t: string) => (t ? ((s.settings.botTokenSet = true), push("settings"), ok()) : fail("Paste a bot token first.")),
    verify_forum: () => (setTimeout(() => (log("[PASS] Verified forum #backups.", "success"), toast("success", "Forum verified", "#backups")), 500), ok()),
    discover_channels: () =>
      ok({
        botName: "Disbott#4821",
        guilds: [
          { id: "1180000000000000000", name: "My Archive Server", channels: [{ id: "1312000000000000000", name: "backups", category: "Storage" }, { id: "1312000000000000001", name: "photos", category: "Storage" }] },
          { id: "1190000000000000000", name: "Friends", channels: [] },
        ],
      }),
    select_channel: (g: string, c: string, name: string) => {
      s.settings.forumLink = `https://discord.com/channels/${g}/${c}`
      s.health.forum = `#${name}`
      push("settings", "health")
      return ok()
    },
    get_guide: (kind: string) => ok({ title: kind === "paste" ? "Console upload script" : "Bot setup guide", text: "=== Guide ===\n\n1. Open the Discord Developer Portal.\n2. Create an application and add a bot.\n3. Enable the Message Content intent.\n4. Copy the token into Disbott → Settings.", portalUrl: "https://discord.com/developers/applications" }),
    bitwarden_preview: (fmt: string) =>
      fmt.replaceAll("{datetime}", new Date().toISOString().slice(0, 19).replace("T", " ")).replaceAll("{date}", new Date().toISOString().slice(0, 10)).replaceAll("{time}", new Date().toTimeString().slice(0, 8)).replaceAll("{original_name}", "Vacation Videos").replaceAll("{encrypted_name}", "Vacation_Videos.7z").replaceAll("{archive_name}", "Vacation_Videos").replaceAll("{size}", "3.00 GiB"),
    change_password: (cur: string, n: string, c: string) => (!cur ? fail("Enter your current password.") : n !== c ? fail("The new passwords don't match.") : ok()),
    run_preflight: () =>
      ok({
        results: [
          { name: "7-Zip", passed: true, summary: "7z.exe 24.08 found", remediation: "" },
          { name: "Bitwarden CLI", passed: true, summary: "bw.exe found, logged in", remediation: "" },
          { name: "Discord forum", passed: true, summary: "#backups is a Forum channel the bot can post in", remediation: "" },
          { name: "Disk space", passed: true, summary: "412 GB free in staging", remediation: "" },
        ],
      }),
    browse: (kind: string) => ok({ path: kind, cancelled: true }),
  }

  return {
    kind: "mock",
    async call<T>(method: string, ...args: unknown[]) {
      const fn = methods[method] as ((...a: unknown[]) => unknown) | undefined
      return (fn ? fn(...args) : ok()) as T
    },
    subscribe(listener) {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
  }
}
