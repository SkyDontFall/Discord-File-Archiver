// State and events shared with the Python bridge (disbott/web_api.py). Python owns the state;
// the page renders it and calls API methods. Keep these shapes in sync with web_api.py.

export type LogLevel = "info" | "success" | "warn" | "error"

export interface LogEntry {
  id: number
  time: string
  level: LogLevel
  source: "stage" | "upload" | "bot" | "restore" | "app"
  message: string
  detail?: string | null // longer technical version, shown in Advanced mode
  verbose?: boolean // only shown in Advanced mode
}

export type ChunkState = "pending" | "staged" | "uploading" | "uploaded" | "confirmed" | "failed"

export interface Chunk {
  name: string
  sizeBytes: number
  sha256: string
  state: ChunkState
  progress: number
}

export type PipelineStep = "source" | "stage" | "upload" | "verify"

export interface PendingStage {
  path: string
  name: string
  originalName: string
  chunks: number
  sizeBytes: number
  createdAt: string
}

export interface SubfolderEntry {
  name: string
  path: string
  selected: boolean
}

export interface BackupState {
  sourcePath: string | null
  sourcePaths?: string[]
  parentFolder?: string | null
  subfolders?: SubfolderEntry[]
  sourceKind: "file" | "folder" | null
  sourceSizeBytes: number
  archiveName: string
  privateTitle: boolean
  autoUpload: boolean
  step: PipelineStep
  busy: boolean
  /** True while staging runs and can be cancelled (Python `cancel_staging`). */
  canCancelStaging?: boolean
  cancellingStaging?: boolean
  stageProgress: number
  stageLabel?: string
  uploadProgress: number
  /** True while chunks are downloaded and hashed before the local files are removed (`cancel_verify`). */
  verifying?: boolean
  cancellingVerify?: boolean
  verifyProgress?: number
  chunkSizeMb: number
  chunks: Chunk[]
  stagingDir: string | null
  archiveFilename: string | null
  pending: PendingStage[]
}

export interface TrackedArchive {
  name: string
  originalName: string
  sourceKind?: "file" | "folder" | null
  chunks: number
  expectedChunks: number | null
  missing: number
  sizeBytes: number
  originalSizeBytes?: number | null
  compressedSizeBytes?: number
  status: "complete" | "incomplete"
  updatedAt: string
  threadId: string
  threadUrl: string | null
}

export interface Health {
  bot: "online" | "offline" | "starting" | "stopping"
  botError: string | null
  /** "blocked": installed, but its signature is broken or it still needs approval. */
  bitwarden: "unlocked" | "locked" | "missing" | "blocked"
  sevenZip: "ok" | "missing" | "blocked"
  forum: string | null
  uploadPort: number | null
  uploading: boolean
}

export interface Settings {
  forumLink: string
  botTokenSet: boolean
  guildId: string
  channelId: string
  chunkSizeMb: number
  passwordLength: number
  bitwardenItemFormat: string
  bitwardenPlaceholders: string[]
  stagingDir: string
  restoreDir: string
  pasteDelayMs: number
  idleLockMin: number
  lockOnMinimize: boolean
  lockOnSessionLock: boolean
  skipUploaded: boolean
  privateTitleDefault: boolean
  sevenZipPath: string
  bitwardenPath: string
  resolvedSevenZip: string
  resolvedBitwarden: string
  /** False when the configured path is outside the standard install folders (it is then ignored). */
  sevenZipPathTrusted?: boolean
  bitwardenPathTrusted?: boolean
  /** Why the program is accepted without its publisher's signature, or why it is refused. */
  sevenZipNote?: string
  bitwardenNote?: string
  sevenZipBlocked?: boolean
  bitwardenBlocked?: boolean
  /** The app password can approve exactly this file (`set_program_path(..., approve)`). */
  sevenZipNeedsApproval?: boolean
  bitwardenNeedsApproval?: boolean
  /** Discord user IDs whose uploads count. Empty = the bot application's owner. */
  trustedUploaderIds?: string[]
  /** The bot owner's ID(s) in use while trustedUploaderIds is empty (once looked up). */
  trustedUploaderFallback?: string[]
}

export interface RestoreIndex {
  archiveName: string
  archiveFilename: string
  originalName: string
  chunks: number
  totalChunks: number
  sizeBytes: number
  complete: boolean
  bitwardenItem: string
  missing: number[]
  threadId: string
}

export interface RestoreState {
  indexPath: string | null
  index: RestoreIndex | null
  outputDir: string
  progress: number
  phase: "idle" | "links" | "download" | "extract" | "done"
  busy: boolean
  /** Cancel requested (Python `cancel_restore`); waiting for the job to stop. */
  cancelling?: boolean
  done: boolean
  finalDir: string | null
  label: string
}

export interface AuthState {
  configured: boolean
  notice: string
  lockoutSeconds: number
  /** auth.json is missing but a bot token / tracker state is stored: reset before setup. */
  secretsWithoutPassword?: boolean
}

export interface ScanReconcileItem {
  name: string
  originalName: string
  threadId: string
  remainingCount: number
  totalChunks: number | null
  missingCount: number
  hasLocalStaging: boolean
}

export interface AppState {
  locked: boolean
  auth: AuthState
  advanced: boolean
  health: Health
  settings: Settings
  backup: BackupState
  archives: TrackedArchive[]
  restore: RestoreState
  scanReconcile?: ScanReconcileItem[]
}

export interface ConfirmRequest {
  id: string
  title: string
  message: string
  confirmLabel: string
  cancelLabel: string
}

export type BridgeEvent =
  | { type: "state"; state: Partial<AppState> }
  | { type: "log"; entry: LogEntry }
  | { type: "toast"; level: "success" | "error" | "info" | "warning"; title: string; description?: string }
  | ({ type: "confirm" } & ConfirmRequest)

export interface Result {
  ok: boolean
  error?: string
  needs?: "bitwarden" | "settings"
  cancelled?: boolean
  locked?: boolean
  [key: string]: unknown
}
