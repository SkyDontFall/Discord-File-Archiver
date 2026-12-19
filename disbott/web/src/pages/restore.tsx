import { CheckCircle2Icon, DownloadIcon, FileJsonIcon, FolderOpenIcon, Loader2Icon, SparklesIcon, SquareIcon, XIcon } from "lucide-react"
import { useEffect, useState } from "react"

import { PageHeader } from "@/components/page-header"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Progress } from "@/components/ui/progress"
import { formatBytes, relativeTime } from "@/lib/format"
import { useDisbott } from "@/lib/store"
import type { RestoreState } from "@/lib/types"

const phases: { id: RestoreState["phase"]; label: string }[] = [
  { id: "links", label: "Refresh Discord links" },
  { id: "download", label: "Download & verify chunks" },
  { id: "extract", label: "Fetch key from Bitwarden & decrypt" },
]

export function RestorePage() {
  const { state, run, setPage } = useDisbott()
  const { restore, archives, advanced } = state
  const index = restore.index
  const [outDir, setOutDir] = useState(restore.outputDir)
  useEffect(() => setOutDir(restore.outputDir), [restore.outputDir])
  const phaseIdx = restore.done ? phases.length : phases.findIndex((p) => p.id === restore.phase)
  const restorable = archives.filter((a) => a.status === "complete").slice(0, 4)

  return (
    <>
      <PageHeader title="Restore" description="Download a backup from Discord, check every chunk and decrypt it to a folder." />
      <div className="grid gap-5 xl:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
        <Card>
          <CardHeader>
            <CardTitle>What to restore</CardTitle>
            <CardDescription>Pick a backup the tracker knows about, or import an .index.json file.</CardDescription>
          </CardHeader>
          <CardContent className="flex flex-col gap-5">
            {index ? (
              <div className="flex items-center gap-3 rounded-xl border border-border bg-muted/40 p-3.5">
                <div className="flex size-10 shrink-0 items-center justify-center rounded-lg bg-primary/15 text-primary">
                  <FileJsonIcon className="size-5" />
                </div>
                <div className="min-w-0 flex-1">
                  <div className="truncate text-sm font-medium">{index.originalName}</div>
                  <div className="truncate text-xs text-muted-foreground">
                    {index.chunks}/{index.totalChunks} chunks · {formatBytes(index.sizeBytes)}
                    {advanced && <> · {index.archiveFilename}</>}
                  </div>
                </div>
                {index.complete ? <Badge variant="secondary">Complete</Badge> : <Badge variant="destructive">{index.missing.length} missing</Badge>}
              </div>
            ) : restorable.length > 0 ? (
              <div className="flex flex-col gap-2">
                {restorable.map((a) => (
                  <button
                    key={a.name}
                    type="button"
                    onClick={() => void run("select_restore", a.name)}
                    className="flex items-center gap-3 rounded-lg border border-border px-3 py-2.5 text-left transition-colors hover:border-primary/40 hover:bg-primary/5"
                  >
                    <FileJsonIcon className="size-4 text-muted-foreground" />
                    <span className="min-w-0 flex-1 truncate text-sm">{a.originalName}</span>
                    <span className="text-xs text-muted-foreground">{formatBytes(a.sizeBytes)}</span>
                    <span className="w-24 text-right text-xs text-muted-foreground">{relativeTime(a.updatedAt)}</span>
                  </button>
                ))}
              </div>
            ) : (
              <div className="rounded-xl border border-dashed border-border px-4 py-8 text-center text-sm text-muted-foreground">
                No complete backups tracked yet.{" "}
                <button type="button" className="text-primary hover:underline" onClick={() => setPage("tracker")}>
                  Scan Discord
                </button>{" "}
                to find existing ones.
              </div>
            )}

            <div className="flex flex-wrap gap-2">
              <Button variant="outline" disabled={restore.busy} onClick={() => void run("latest_index")}>
                <SparklesIcon /> Latest export
              </Button>
              <Button variant="outline" disabled={restore.busy} onClick={() => void run("import_index")}>
                <FileJsonIcon /> Import .index.json…
              </Button>
              {index && !restore.busy && archives.length > 1 && (
                <Button variant="ghost" onClick={() => setPage("tracker")}>
                  <XIcon /> Choose another
                </Button>
              )}
            </div>

            <div className="flex flex-col gap-2">
              <Label htmlFor="restore-dir">Restore to</Label>
              <div className="flex gap-2">
                <Input
                  id="restore-dir"
                  value={outDir}
                  disabled={restore.busy}
                  onChange={(e) => setOutDir(e.target.value)}
                  onBlur={() => outDir !== restore.outputDir && void run("set_restore_dir", outDir)}
                />
                <Button variant="outline" disabled={restore.busy} onClick={() => void run("pick_restore_dir")}>
                  Browse…
                </Button>
              </div>
            </div>

            <div className="flex items-center gap-2 border-t border-border pt-5">
              <Button size="lg" disabled={!index || restore.busy || !index.complete} onClick={() => void run("start_restore")}>
                {restore.busy ? <Loader2Icon className="animate-spin" /> : <DownloadIcon />}
                {restore.busy ? "Restoring…" : "Download & decrypt"}
              </Button>
              {restore.busy && (
                <Button
                  size="lg"
                  variant="destructive"
                  disabled={restore.cancelling}
                  onClick={() => void run("cancel_restore")}
                  title="Stop the restore; downloaded chunks are kept so starting again resumes"
                >
                  <SquareIcon /> {restore.cancelling ? "Cancelling…" : "Cancel"}
                </Button>
              )}
              {restore.done && (
                <Button size="lg" variant="ghost" onClick={() => void run("open_restore_folder")}>
                  <FolderOpenIcon /> Open folder
                </Button>
              )}
              {index && !index.complete && <span className="text-xs text-destructive">Some chunks are missing on Discord, so this can't be restored.</span>}
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Progress</CardTitle>
            <CardDescription>Discord's file links expire, so Disbott refreshes them before downloading.</CardDescription>
          </CardHeader>
          <CardContent className="flex flex-col gap-5">
            <div className="flex flex-col gap-2 rounded-xl bg-muted/40 p-3.5">
              <div className="flex items-baseline justify-between gap-3 text-sm">
                <span className="truncate font-medium">{restore.done ? "Done" : restore.busy ? restore.label : "Not started"}</span>
                <span className="font-mono text-xs text-muted-foreground tabular-nums">{Math.floor(restore.progress)}%</span>
              </div>
              <Progress value={restore.progress} />
            </div>
            <ol className="flex flex-col gap-3">
              {phases.map((p, i) => {
                const done = i < phaseIdx
                const active = restore.busy && i === phaseIdx
                return (
                  <li key={p.id} className="flex items-center gap-3 text-sm">
                    {done ? (
                      <CheckCircle2Icon className="size-4 text-success" />
                    ) : active ? (
                      <Loader2Icon className="size-4 animate-spin text-primary" />
                    ) : (
                      <span className="size-4 rounded-full border border-border" />
                    )}
                    <span className={done || active ? "" : "text-muted-foreground"}>{p.label}</span>
                  </li>
                )
              })}
            </ol>
            {restore.done && restore.finalDir && (
              <div className="rounded-lg border border-success/25 bg-success/5 px-3 py-2.5 text-sm">
                Restored to <span className="font-mono text-xs break-all">{restore.finalDir}</span>
              </div>
            )}
            {advanced && index && (
              <div className="rounded-lg bg-muted/50 px-3 py-2 font-mono text-[11px] leading-relaxed break-all text-muted-foreground">
                {restore.indexPath} · thread {index.threadId} · bitwarden "{index.bitwardenItem}"
              </div>
            )}
          </CardContent>
        </Card>
      </div>
    </>
  )
}
