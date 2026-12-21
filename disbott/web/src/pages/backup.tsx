import {
  CheckCircle2Icon,
  CheckIcon,
  CircleDashedIcon,
  CircleXIcon,
  ClipboardCopyIcon,
  CloudUploadIcon,
  FileIcon,
  FolderIcon,
  FolderOpenIcon,
  FolderPlusIcon,
  HistoryIcon,
  Loader2Icon,
  LockIcon,
  RotateCcwIcon,
  ShieldCheckIcon,
  SquareIcon,
  XIcon,
} from "lucide-react"
import { useEffect, useState } from "react"

import { PageHeader } from "@/components/page-header"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Progress } from "@/components/ui/progress"
import { Switch } from "@/components/ui/switch"
import { baseName, formatBytes, relativeTime, shortHash } from "@/lib/format"
import { useDisbott } from "@/lib/store"
import type { Chunk, PipelineStep } from "@/lib/types"
import { cn } from "@/lib/utils"

const steps: { id: PipelineStep; label: string; detail: string }[] = [
  { id: "source", label: "Choose", detail: "File or folder" },
  { id: "stage", label: "Encrypt", detail: "7-Zip + Bitwarden" },
  { id: "upload", label: "Upload", detail: "Discord forum post" },
  { id: "verify", label: "Verify", detail: "Content check on Discord" },
]

export function BackupPage() {
  const { state } = useDisbott()
  const { backup } = state

  return (
    <>
      <PageHeader title="Backup" description="Encrypt a file or folder, split it into chunks and upload it to your private Discord forum." />
      <Stepper current={backup.step} busy={backup.busy} />
      {backup.step === "source" && backup.pending.length > 0 && <PendingCard />}
      <div className="mt-6 grid gap-5 xl:grid-cols-[minmax(0,1fr)_minmax(0,1.15fr)]">
        <SourceCard />
        <ChunksCard />
      </div>
    </>
  )
}

function Stepper({ current, busy }: { current: PipelineStep; busy: boolean }) {
  const currentIdx = steps.findIndex((s) => s.id === current)
  return (
    <ol className="grid grid-cols-4 gap-2">
      {steps.map((s, i) => {
        const done = i < currentIdx
        const active = i === currentIdx
        return (
          <li
            key={s.id}
            className={cn(
              "relative flex items-center gap-3 overflow-hidden rounded-xl border border-border bg-card/50 px-3.5 py-3 transition-colors",
              active && "border-primary/40 bg-primary/8",
            )}
          >
            <span
              className={cn(
                "flex size-7 shrink-0 items-center justify-center rounded-full border text-xs font-semibold",
                done && "border-success/40 bg-success/15 text-success",
                active && "border-primary/50 bg-primary/20 text-primary",
                !done && !active && "border-border text-muted-foreground",
              )}
            >
              {done ? <CheckIcon className="size-3.5" /> : active && busy ? <Loader2Icon className="size-3.5 animate-spin" /> : i + 1}
            </span>
            <div className="min-w-0 leading-tight">
              <div className={cn("text-sm font-medium", !done && !active && "text-muted-foreground")}>{s.label}</div>
              <div className="truncate text-xs text-muted-foreground">{s.detail}</div>
            </div>
          </li>
        )
      })}
    </ol>
  )
}

function PendingCard() {
  const { state, run } = useDisbott()
  return (
    <div className="mt-4 flex flex-col gap-2 rounded-xl border border-warning/25 bg-warning/5 p-3.5">
      <div className="flex items-center gap-2 text-sm font-medium">
        <HistoryIcon className="size-4 text-warning" />
        Unfinished backups in your staging folder
      </div>
      {state.backup.pending.map((p) => (
        <div key={p.path} className="flex items-center gap-3 rounded-lg bg-background/40 px-3 py-2">
          <div className="min-w-0 flex-1">
            <div className="truncate text-sm">{p.originalName}</div>
            <div className="text-xs text-muted-foreground">
              {p.chunks} chunk{p.chunks === 1 ? "" : "s"} · {formatBytes(p.sizeBytes)} · staged {relativeTime(p.createdAt)}
            </div>
          </div>
          <Button size="sm" variant="outline" onClick={() => void run("resume_staged", p.path)}>
            Resume upload
          </Button>
        </div>
      ))}
    </div>
  )
}

function SourceCard() {
  const { state, run, applyState } = useDisbott()
  const { backup, health, advanced } = state
  const locked = backup.step !== "source" || backup.busy
  const [name, setName] = useState(backup.archiveName)
  useEffect(() => setName(backup.archiveName), [backup.archiveName])

  return (
    <Card>
      <CardHeader>
        <CardTitle>Source</CardTitle>
        <CardDescription>What you want to back up.</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-5">
        {backup.sourcePath ? (
          <div className="flex flex-col gap-3">
            <div className="flex items-center gap-3 rounded-xl border border-border bg-muted/40 p-3.5">
              <div className="flex size-10 shrink-0 items-center justify-center rounded-lg bg-primary/15 text-primary">
                {backup.sourceKind === "folder" ? <FolderIcon className="size-5" /> : <FileIcon className="size-5" />}
              </div>
              <div className="min-w-0 flex-1">
                <div className="truncate text-sm font-medium">{baseName(backup.sourcePath)}</div>
                <div className="truncate text-xs text-muted-foreground">
                  {formatBytes(backup.sourceSizeBytes)} · {(backup.sourcePaths?.length ?? 0) > 1 ? `${backup.sourcePaths!.length} folders selected` : backup.sourcePath}
                </div>
              </div>
              {!locked && backup.sourceKind === "folder" && (
                <Button variant="outline" size="sm" onClick={() => void run("pick_source", "add_folder")} title="Add another folder to this archive">
                  <FolderPlusIcon /> Add folder
                </Button>
              )}
              {!backup.busy && (
                <Button variant="ghost" size="icon-sm" onClick={() => void run("reset_backup")} title={backup.step === "source" ? "Clear source" : "Start over"}>
                  <XIcon />
                </Button>
              )}
            </div>
            {!locked && (backup.subfolders?.length ?? 0) > 0 && (
              <div className="rounded-xl border border-border bg-muted/20 p-3">
                <div className="mb-2 flex items-center justify-between gap-2">
                  <span className="text-xs font-medium text-muted-foreground">
                    Select folders inside {backup.parentFolder ? baseName(backup.parentFolder) : "folder"} (optional)
                  </span>
                  {backup.subfolders!.some((sf) => sf.selected) && (
                    <button
                      type="button"
                      className="text-xs text-primary hover:underline"
                      onClick={() => void run("set_subfolders", [])}
                    >
                      Use whole folder
                    </button>
                  )}
                </div>
                <div className="flex max-h-36 flex-wrap gap-1.5 overflow-y-auto">
                  {backup.subfolders!.map((sf) => {
                    const nextPaths = sf.selected
                      ? backup.subfolders!.filter((x) => x.selected && x.path !== sf.path).map((x) => x.path)
                      : [...backup.subfolders!.filter((x) => x.selected).map((x) => x.path), sf.path]
                    return (
                      <button
                        key={sf.path}
                        type="button"
                        onClick={() => void run("set_subfolders", nextPaths)}
                        className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs transition-colors ${
                          sf.selected
                            ? "border-primary bg-primary/15 font-medium text-primary"
                            : "border-border bg-background/60 text-muted-foreground hover:text-foreground"
                        }`}
                      >
                        <FolderIcon className="size-3.5" />
                        {sf.name}
                      </button>
                    )
                  })}
                </div>
              </div>
            )}
          </div>
        ) : (
          <div className="flex flex-col items-center gap-4 rounded-xl border border-dashed border-border bg-muted/20 px-6 py-10 text-center">
            <div className="flex size-12 items-center justify-center rounded-full bg-primary/12 text-primary">
              <CloudUploadIcon className="size-6" />
            </div>
            <div>
              <div className="text-sm font-medium">Pick something to back up</div>
              <div className="mt-1 text-xs text-muted-foreground">It's encrypted on this PC before anything is uploaded.</div>
            </div>
            <div className="flex gap-2">
              <Button variant="outline" onClick={() => void run("pick_source", "file")}>
                <FileIcon /> File
              </Button>
              <Button variant="outline" onClick={() => void run("pick_source", "folder")} title="Choose one or more folders (Ctrl+Click to multi-select)">
                <FolderIcon /> Folder(s)
              </Button>
            </div>
          </div>
        )}

        <div className="grid gap-4 sm:grid-cols-2">
          <div className="flex flex-col gap-2">
            <Label htmlFor="archive-name">Archive name</Label>
            <Input
              id="archive-name"
              value={name}
              disabled={!backup.sourcePath || locked}
              placeholder="Set after choosing a source"
              onChange={(e) => setName(e.target.value.replaceAll(" ", "_"))}
              onBlur={() => name !== backup.archiveName && void run("set_backup", { archiveName: name })}
            />
          </div>
          <div className="flex flex-col gap-2">
            <Label>Chunk size</Label>
            <div className="flex h-8 items-center rounded-lg border border-input bg-input/20 px-2.5 text-sm text-muted-foreground">
              {backup.chunkSizeMb} MB per message
            </div>
          </div>
        </div>

        <label className="flex items-start gap-3 rounded-xl border border-border p-3.5">
          <Switch
            checked={backup.privateTitle}
            disabled={locked}
            onCheckedChange={(v) => {
              applyState({ backup: { ...backup, privateTitle: v } })
              void run("set_backup", { privateTitle: v })
            }}
            className="mt-0.5"
          />
          <div>
            <div className="text-sm font-medium">Private title</div>
            <div className="text-xs text-muted-foreground">Hide the original file name in Discord. The forum post shows only the archive name.</div>
          </div>
        </label>

        <label className="flex items-start gap-3 rounded-xl border border-border p-3.5">
          <Switch
            checked={backup.autoUpload}
            disabled={locked}
            onCheckedChange={(v) => {
              applyState({ backup: { ...backup, autoUpload: v } })
              void run("set_backup", { autoUpload: v })
            }}
            className="mt-0.5"
          />
          <div>
            <div className="text-sm font-medium">Auto-upload after staging</div>
            <div className="text-xs text-muted-foreground">Automatically start uploading chunks to Discord once encryption and verification finish.</div>
          </div>
        </label>

        {advanced && (
          <div className="rounded-lg bg-muted/50 px-3 py-2 font-mono text-[11px] leading-relaxed break-all text-muted-foreground">
            7z a -t7z -mhe=on -v{backup.chunkSizeMb}m -p (stdin)
            {backup.stagingDir && <> · {backup.stagingDir}</>}
            {health.uploadPort && <> · bridge 127.0.0.1:{health.uploadPort}</>}
          </div>
        )}

        <div className="flex flex-wrap items-center gap-2 border-t border-border pt-5">
          {backup.step === "source" && (
            <Button size="lg" disabled={!backup.sourcePath || backup.busy} onClick={() => void run("start_staging")}>
              <LockIcon /> {backup.autoUpload ? "Encrypt & upload" : "Encrypt & stage"}
            </Button>
          )}
          {backup.step === "stage" && (
            <>
              <Button size="lg" disabled>
                <Loader2Icon className="animate-spin" /> {backup.stageLabel ? `${backup.stageLabel}…` : "Staging…"}
              </Button>
              {backup.canCancelStaging && (
                <Button
                  size="lg"
                  variant="destructive"
                  disabled={backup.cancellingStaging}
                  onClick={() => void run("cancel_staging")}
                  title="Stop encrypting; partial files and the Bitwarden entry are removed"
                >
                  <SquareIcon /> {backup.cancellingStaging ? "Cancelling…" : "Cancel"}
                </Button>
              )}
            </>
          )}
          {backup.step === "upload" &&
            (backup.busy ? (
              <>
                <Button size="lg" variant="destructive" onClick={() => void run("stop_upload")}>
                  <SquareIcon /> Stop upload
                </Button>
                <Button size="lg" variant="outline" onClick={() => void run("restart_upload")} title="Restart uploading from .staging.json and all .7z chunks">
                  <RotateCcwIcon /> Restart upload
                </Button>
              </>
            ) : (
              <>
                <Button size="lg" onClick={() => void run("start_upload")}>
                  <CloudUploadIcon /> Upload to Discord
                </Button>
                <Button size="lg" variant="outline" onClick={() => void run("restart_upload")} title="Restart uploading from .staging.json and all .7z chunks">
                  <RotateCcwIcon /> Restart upload
                </Button>
              </>
            ))}
          {backup.step === "verify" && (
            <>
              {!backup.verifying && (
                <>
                  <Button
                    size="lg"
                    disabled={backup.busy}
                    onClick={() => void run("verify_and_clean")}
                    title="Downloads every chunk from Discord, compares it with your files, then removes the local staging files"
                  >
                    <ShieldCheckIcon /> Verify & clean up
                  </Button>
                  <Button size="lg" variant="ghost" onClick={() => void run("reset_backup")} title="Start a new backup and keep the local files">
                    <XIcon /> Start over
                  </Button>
                </>
              )}
            </>
          )}
          {backup.verifying && (
            <Button size="lg" variant="destructive" disabled={backup.cancellingVerify} onClick={() => void run("cancel_verify")} title="Stop checking; the local files are kept">
              <SquareIcon /> {backup.cancellingVerify ? "Cancelling…" : "Cancel check"}
            </Button>
          )}
          {backup.step !== "source" && (
            <Button size="lg" variant="ghost" onClick={() => void run("open_staging_folder")}>
              <FolderOpenIcon /> Open staging folder
            </Button>
          )}
          {advanced && backup.step === "upload" && backup.busy && (
            <Button size="lg" variant="ghost" onClick={() => void run("copy_paste_script")} title="Fallback if automation can't drive Discord. Only paste scripts Disbott made on this PC; never paste console code from anyone else.">
              <ClipboardCopyIcon /> Copy console script
            </Button>
          )}
          {backup.step === "source" && backup.sourcePath && health.bitwarden === "locked" && (
            <span className="text-xs text-warning">You'll be asked to unlock Bitwarden.</span>
          )}
          {backup.step === "verify" && !backup.verifying && (
            <span className="text-xs text-muted-foreground">
              Downloads {formatBytes(backup.chunks.reduce((sum, c) => sum + c.sizeBytes, 0))} to compare every byte before the local files are removed.
            </span>
          )}
          {backup.step === "verify" && health.bot !== "online" && (
            <span className="text-xs text-warning">Start the tracker bot so it can confirm the chunks.</span>
          )}
        </div>
      </CardContent>
    </Card>
  )
}

function ChunksCard() {
  const { state } = useDisbott()
  const { backup, advanced } = state
  const confirmed = backup.chunks.filter((c) => c.state === "confirmed").length
  const total = backup.chunks.length
  const staging = backup.step === "stage"

  return (
    <Card className="min-h-80">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          Chunks
          {total > 0 && (
            <Badge variant="secondary" className="tabular-nums">
              {confirmed}/{total} uploaded
            </Badge>
          )}
        </CardTitle>
        <CardDescription>Each chunk is posted as one message in a new forum thread.</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-1 flex-col gap-4">
        {staging && <OverallBar label={backup.stageLabel || "Staging"} value={backup.stageProgress} />}
        {backup.verifying && <OverallBar label="Checking content on Discord" value={backup.verifyProgress ?? 0} />}
        {!staging && !backup.verifying && total > 0 && backup.step !== "source" && (backup.busy || backup.uploadProgress > 0) && <OverallBar label={backup.busy ? "Uploading" : "Uploaded"} value={backup.uploadProgress} />}
        {total === 0 ? (
          !staging && (
            <div className="flex flex-1 flex-col items-center justify-center gap-2 rounded-xl border border-dashed border-border py-12 text-center">
              <CircleDashedIcon className="size-8 text-muted-foreground/40" />
              <div className="text-sm text-muted-foreground">No chunks yet</div>
              <div className="text-xs text-muted-foreground/70">They'll appear here once the archive is encrypted.</div>
            </div>
          )
        ) : (
          <ul className="flex flex-col gap-1.5">
            {backup.chunks.map((c) => (
              <ChunkRow key={c.name} chunk={c} advanced={advanced} />
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  )
}

function OverallBar({ label, value }: { label: string; value: number }) {
  return (
    <div className="flex flex-col gap-2 rounded-xl bg-muted/40 p-3.5">
      <div className="flex items-baseline justify-between text-sm">
        <span className="font-medium">{label}</span>
        <span className="font-mono text-xs text-muted-foreground tabular-nums">{Math.floor(value)}%</span>
      </div>
      <Progress value={value} />
    </div>
  )
}

const stateMeta: Record<Chunk["state"], { label: string; className: string }> = {
  pending: { label: "Waiting", className: "text-muted-foreground" },
  staged: { label: "Ready", className: "text-muted-foreground" },
  uploading: { label: "Uploading", className: "text-primary" },
  uploaded: { label: "Posted", className: "text-primary" },
  confirmed: { label: "Uploaded", className: "text-success" },
  failed: { label: "Failed", className: "text-destructive" },
}

function ChunkRow({ chunk, advanced }: { chunk: Chunk; advanced: boolean }) {
  const meta = stateMeta[chunk.state]
  return (
    <li className="flex items-center gap-3 rounded-lg border border-border/60 px-3 py-2.5">
      <span className={cn("shrink-0", meta.className)}>
        {chunk.state === "confirmed" ? (
          <CheckCircle2Icon className="size-4" />
        ) : chunk.state === "uploading" ? (
          <Loader2Icon className="size-4 animate-spin" />
        ) : chunk.state === "failed" ? (
          <CircleXIcon className="size-4" />
        ) : (
          <CircleDashedIcon className="size-4" />
        )}
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <span className="truncate font-mono text-xs">{chunk.name}</span>
          <span className="ml-auto shrink-0 text-xs text-muted-foreground tabular-nums">{formatBytes(chunk.sizeBytes)}</span>
        </div>
        {chunk.state === "uploading" && <Progress value={chunk.progress} className="mt-2" />}
        {advanced && <div className="mt-1 font-mono text-[10px] text-muted-foreground/70">sha256 {shortHash(chunk.sha256)}</div>}
      </div>
      <span className={cn("w-24 shrink-0 text-right text-xs font-medium tabular-nums", meta.className)}>
        {chunk.state === "uploading" ? `${Math.floor(chunk.progress)}%` : meta.label}
      </span>
    </li>
  )
}
