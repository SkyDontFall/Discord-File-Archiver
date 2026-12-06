import { DownloadIcon, ExternalLinkIcon, FileDownIcon, FileIcon, FolderIcon, RadarIcon, RefreshCwIcon, SearchIcon, Trash2Icon } from "lucide-react"
import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react"

import { PageHeader } from "@/components/page-header"
import { StatusDot } from "@/components/status-dot"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent } from "@/components/ui/card"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { formatBytes, relativeTime } from "@/lib/format"
import { useDisbott } from "@/lib/store"

type ColKey = "backup" | "status" | "chunks" | "size" | "updated" | "thread" | "actions"

const COL_STORAGE_KEY = "disbott.archives.colWidths.v1"

const DEFAULT_WIDTHS: Record<Exclude<ColKey, "backup">, number> = {
  status: 120,
  chunks: 84,
  size: 96,
  updated: 112,
  thread: 168,
  actions: 144,
}

const MIN_WIDTHS: Record<ColKey, number> = {
  backup: 180,
  status: 84,
  chunks: 68,
  size: 72,
  updated: 84,
  thread: 96,
  actions: 132,
}

let sessionColWidths: Partial<Record<ColKey, number>> | null = null

function loadColWidths(): Partial<Record<ColKey, number>> {
  if (sessionColWidths) return sessionColWidths
  try {
    const raw = window.localStorage.getItem(COL_STORAGE_KEY)
    if (raw) {
      const parsed = JSON.parse(raw) as Record<string, unknown>
      const out: Partial<Record<ColKey, number>> = {}
      for (const k of Object.keys(MIN_WIDTHS) as ColKey[]) {
        const v = parsed[k]
        if (typeof v === "number" && Number.isFinite(v) && v >= MIN_WIDTHS[k]) {
          out[k] = v
        }
      }
      sessionColWidths = out
      return out
    }
  } catch {
    // private WebView / restricted storage fallback uses in-memory session cache
  }
  sessionColWidths = {}
  return sessionColWidths
}

function saveColWidths(next: Partial<Record<ColKey, number>>) {
  sessionColWidths = next
  try {
    window.localStorage.setItem(COL_STORAGE_KEY, JSON.stringify(next))
  } catch {
    // ignore storage errors in private mode
  }
}

export function ArchivesPage() {
  const { state, run, setPage } = useDisbott()
  const { archives, health, advanced, settings, scanReconcile } = state
  const [q, setQ] = useState("")
  const [deleteTarget, setDeleteTarget] = useState<string | null>(null)
  const [colWidths, setColWidths] = useState<Partial<Record<ColKey, number>>>(() => loadColWidths())
  const headerRefs = useRef<Partial<Record<ColKey, HTMLTableCellElement | null>>>({})
  const dragCleanupRef = useRef<(() => void) | null>(null)

  useEffect(() => () => dragCleanupRef.current?.(), [])

  const startResize = (key: ColKey, e: ReactPointerEvent<HTMLDivElement>) => {
    e.preventDefault()
    e.stopPropagation()
    dragCleanupRef.current?.()
    const th = headerRefs.current[key]
    const fallback = key === "backup" ? 360 : DEFAULT_WIDTHS[key]
    const startW = th ? th.getBoundingClientRect().width : (colWidths[key] ?? fallback)
    const startX = e.clientX
    const prevCursor = document.body.style.cursor
    document.body.style.cursor = "col-resize"

    const onMove = (ev: PointerEvent) => {
      const nextW = Math.max(MIN_WIDTHS[key], Math.round(startW + (ev.clientX - startX)))
      setColWidths((prev) => {
        const next = { ...prev, [key]: nextW }
        saveColWidths(next)
        return next
      })
    }
    const onUp = () => {
      cleanup()
    }
    const cleanup = () => {
      document.body.style.cursor = prevCursor
      window.removeEventListener("pointermove", onMove)
      window.removeEventListener("pointerup", onUp)
      window.removeEventListener("pointercancel", onUp)
      dragCleanupRef.current = null
    }
    dragCleanupRef.current = cleanup
    window.addEventListener("pointermove", onMove)
    window.addEventListener("pointerup", onUp)
    window.addEventListener("pointercancel", onUp)
  }

  const resetColumn = (key: ColKey) => {
    setColWidths((prev) => {
      const next = { ...prev }
      delete next[key]
      saveColWidths(next)
      return next
    })
  }

  const colWidth = (key: Exclude<ColKey, "backup">) => colWidths[key] ?? DEFAULT_WIDTHS[key]

  const colStyle = (key: ColKey) => {
    const w = colWidths[key] ?? (key === "backup" ? undefined : DEFAULT_WIDTHS[key])
    return w ? { width: `${w}px` } : undefined
  }

  const explicitTableWidth = colWidths.backup
    ? colWidths.backup +
      colWidth("status") +
      colWidth("chunks") +
      colWidth("size") +
      colWidth("updated") +
      (advanced ? colWidth("thread") : 0) +
      colWidth("actions")
    : undefined

  const reconcileItem = scanReconcile?.[0] ?? null
  const rows = archives.filter((a) => `${a.name} ${a.originalName}`.toLowerCase().includes(q.toLowerCase()))
  const totalBytes = archives.reduce((s, a) => s + a.sizeBytes, 0)
  const totalChunks = archives.reduce((s, a) => s + a.chunks, 0)
  const needAttention = archives.filter((a) => a.status !== "complete").length
  const canScan = settings.botTokenSet && !!settings.channelId

  return (
    <>
      <PageHeader
        title="Archives"
        description="Every backup the tracker bot has seen in your Discord forum."
        actions={
          <>
            <Button variant="ghost" size="icon" onClick={() => void run("refresh_archives")} title="Reload from tracker">
              <RefreshCwIcon />
            </Button>
            <Button variant="outline" onClick={() => void run("scan")} disabled={!canScan} title="Read the whole forum and rebuild the tracker (works on a new PC too)">
              <RadarIcon /> Scan Discord
            </Button>
          </>
        }
      />

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <Stat label="Backups" value={String(archives.length)} />
        <Stat label="Stored on Discord" value={formatBytes(totalBytes)} />
        <Stat label="Chunks" value={String(totalChunks)} />
        <Stat label="Need attention" value={String(needAttention)} tone={needAttention ? "warn" : undefined} />
      </div>

      <Card className="mt-5 gap-0 py-0">
        <div className="flex items-center gap-3 border-b border-border p-3">
          <div className="relative w-72">
            <SearchIcon className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-muted-foreground" />
            <Input placeholder="Search backups" className="pl-8" value={q} onChange={(e) => setQ(e.target.value)} />
          </div>
          <span className="ml-auto text-xs text-muted-foreground">{health.forum ?? "No forum configured"}</span>
        </div>
        <CardContent className="px-0">
          {archives.length === 0 ? (
            <div className="flex flex-col items-center gap-3 px-6 py-14 text-center">
              <div className="text-sm font-medium">No backups tracked yet</div>
              <div className="max-w-sm text-xs text-muted-foreground">
                Back something up, or run Scan Discord to rebuild the list from your forum (useful on a new PC).
              </div>
              {canScan ? (
                <Button variant="outline" size="sm" onClick={() => void run("scan")}>
                  <RadarIcon /> Scan Discord
                </Button>
              ) : (
                <Button variant="outline" size="sm" onClick={() => setPage("settings")}>
                  Set up Discord
                </Button>
              )}
            </div>
          ) : (
            <Table
              className="table-fixed"
              style={explicitTableWidth ? { width: `${explicitTableWidth}px`, minWidth: "100%" } : undefined}
            >
              <colgroup>
                <col style={colStyle("backup")} />
                <col style={colStyle("status")} />
                <col style={colStyle("chunks")} />
                <col style={colStyle("size")} />
                <col style={colStyle("updated")} />
                {advanced && <col style={colStyle("thread")} />}
                <col style={colStyle("actions")} />
              </colgroup>
              <TableHeader>
                <TableRow className="hover:bg-transparent">
                  <ResizableHead
                    colKey="backup"
                    label="Backup"
                    className="pl-4"
                    setRef={(el) => {
                      headerRefs.current.backup = el
                    }}
                    onResizeStart={startResize}
                    onReset={resetColumn}
                  >
                    Backup
                  </ResizableHead>
                  <ResizableHead
                    colKey="status"
                    label="Status"
                    setRef={(el) => {
                      headerRefs.current.status = el
                    }}
                    onResizeStart={startResize}
                    onReset={resetColumn}
                  >
                    Status
                  </ResizableHead>
                  <ResizableHead
                    colKey="chunks"
                    label="Chunks"
                    className="text-right"
                    setRef={(el) => {
                      headerRefs.current.chunks = el
                    }}
                    onResizeStart={startResize}
                    onReset={resetColumn}
                  >
                    Chunks
                  </ResizableHead>
                  <ResizableHead
                    colKey="size"
                    label="Size"
                    className="text-right"
                    setRef={(el) => {
                      headerRefs.current.size = el
                    }}
                    onResizeStart={startResize}
                    onReset={resetColumn}
                  >
                    Size
                  </ResizableHead>
                  <ResizableHead
                    colKey="updated"
                    label="Updated"
                    setRef={(el) => {
                      headerRefs.current.updated = el
                    }}
                    onResizeStart={startResize}
                    onReset={resetColumn}
                  >
                    Updated
                  </ResizableHead>
                  {advanced && (
                    <ResizableHead
                      colKey="thread"
                      label="Thread"
                      setRef={(el) => {
                        headerRefs.current.thread = el
                      }}
                      onResizeStart={startResize}
                      onReset={resetColumn}
                    >
                      Thread
                    </ResizableHead>
                  )}
                  <TableHead className="pr-4" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((a) => (
                  <TableRow key={a.name} className="group">
                    <TableCell className="min-w-0 overflow-hidden pl-4">
                      <div className="flex min-w-0 items-center gap-2">
                        <span className="min-w-0 truncate font-medium" title={a.originalName}>
                          {a.originalName}
                        </span>
                        {a.sourceKind && (
                          <Badge variant="outline" className="shrink-0 gap-1 px-1.5 py-0 text-[10px] font-normal text-muted-foreground">
                            {a.sourceKind === "folder" ? <FolderIcon className="size-3" /> : <FileIcon className="size-3" />}
                            {a.sourceKind === "folder" ? "Folder" : "Single file"}
                          </Badge>
                        )}
                      </div>
                      <div className="truncate font-mono text-[11px] text-muted-foreground" title={a.name}>
                        {a.name}
                      </div>
                    </TableCell>
                    <TableCell className="overflow-hidden">
                      {a.status === "complete" ? (
                        <span className="flex items-center gap-2 truncate text-xs">
                          <StatusDot tone="ok" /> Complete
                        </span>
                      ) : a.expectedChunks == null ? (
                        <Badge variant="outline">Unknown total</Badge>
                      ) : (
                        <Badge variant="destructive">{a.missing} missing</Badge>
                      )}
                    </TableCell>
                    <TableCell className="truncate text-right tabular-nums">
                      {a.chunks}/{a.expectedChunks ?? "?"}
                    </TableCell>
                    <TableCell className="truncate text-right tabular-nums">{formatBytes(a.sizeBytes)}</TableCell>
                    <TableCell className="truncate text-muted-foreground">{relativeTime(a.updatedAt)}</TableCell>
                    {advanced && (
                      <TableCell className="truncate font-mono text-[11px] text-muted-foreground" title={a.threadId}>
                        {a.threadId}
                      </TableCell>
                    )}
                    <TableCell className="pr-4">
                      <div className="flex justify-end gap-1 opacity-0 transition-opacity group-focus-within:opacity-100 group-hover:opacity-100">
                        <Button
                          variant="ghost"
                          size="icon-sm"
                          title="Restore"
                          disabled={a.status !== "complete"}
                          onClick={async () => {
                            if ((await run("select_restore", a.name)).ok) setPage("restore")
                          }}
                        >
                          <DownloadIcon />
                        </Button>
                        <Button variant="ghost" size="icon-sm" title="Export .index.json" onClick={() => void run("export_index", a.name)}>
                          <FileDownIcon />
                        </Button>
                        <Button variant="ghost" size="icon-sm" title="Open thread in Discord" disabled={!a.threadUrl} onClick={() => void run("open_thread", a.name)}>
                          <ExternalLinkIcon />
                        </Button>
                        <Button
                          variant="ghost"
                          size="icon-sm"
                          title="Delete from tracker"
                          className="text-muted-foreground hover:text-destructive"
                          onClick={() => setDeleteTarget(a.name)}
                        >
                          <Trash2Icon />
                        </Button>
                      </div>
                    </TableCell>
                  </TableRow>
                ))}
                {rows.length === 0 && (
                  <TableRow>
                    <TableCell colSpan={advanced ? 7 : 6} className="py-10 text-center text-muted-foreground">
                      No backups match “{q}”.
                    </TableCell>
                  </TableRow>
                )}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      <Dialog open={!!deleteTarget} onOpenChange={(o) => !o && setDeleteTarget(null)}>
        <DialogContent className="sm:max-w-md" showCloseButton={false}>
          <DialogHeader>
            <DialogTitle>Delete tracker entry?</DialogTitle>
            <DialogDescription>
              This removes <span className="font-mono text-foreground">{deleteTarget}</span> from Disbott&apos;s local tracker.
              Your Discord messages and Bitwarden entry are not deleted, and Scan Discord can re-import it later.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeleteTarget(null)}>
              Cancel
            </Button>
            <Button
              variant="destructive"
              onClick={async () => {
                const target = deleteTarget
                setDeleteTarget(null)
                if (target) await run("delete_archive", target)
              }}
            >
              Delete entry
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={!!reconcileItem} onOpenChange={(o) => !o && reconcileItem && void run("dismiss_scan_reconcile", reconcileItem.name)}>
        <DialogContent className="sm:max-w-lg" showCloseButton={false}>
          {reconcileItem && (
            <>
              <DialogHeader>
                <DialogTitle>Missing files detected on Discord</DialogTitle>
                <DialogDescription className="space-y-2">
                  <span className="block">
                    <span className="font-medium text-foreground">{reconcileItem.originalName}</span> (
                    <span className="font-mono text-xs">{reconcileItem.name}</span>) has{" "}
                    <span className="font-medium text-destructive">{reconcileItem.missingCount}</span> deleted chunk(s) on
                    Discord ({reconcileItem.remainingCount}/{reconcileItem.totalChunks ?? "?"} remaining).
                  </span>
                  {!reconcileItem.hasLocalStaging && (
                    <span className="block text-xs text-muted-foreground">
                      Local staging files were already cleaned up, so re-uploading is unavailable without re-staging.
                    </span>
                  )}
                </DialogDescription>
              </DialogHeader>
              <DialogFooter className="flex-col gap-2 sm:flex-row sm:justify-end">
                <Button variant="outline" onClick={() => void run("dismiss_scan_reconcile", reconcileItem.name)}>
                  Keep as-is
                </Button>
                <Button variant="destructive" onClick={() => void run("purge_archive_everywhere", reconcileItem.name)}>
                  Delete files, thread &amp; entry
                </Button>
                <Button
                  disabled={!reconcileItem.hasLocalStaging}
                  onClick={async () => {
                    const res = await run("reupload_missing_archive", reconcileItem.name)
                    if (res.ok) setPage("backup")
                  }}
                >
                  Re-upload missing files
                </Button>
              </DialogFooter>
            </>
          )}
        </DialogContent>
      </Dialog>
    </>
  )
}

function ResizableHead({
  colKey,
  label,
  className,
  setRef,
  onResizeStart,
  onReset,
  children,
}: {
  colKey: ColKey
  label: string
  className?: string
  setRef: (el: HTMLTableCellElement | null) => void
  onResizeStart: (key: ColKey, e: ReactPointerEvent<HTMLDivElement>) => void
  onReset: (key: ColKey) => void
  children: React.ReactNode
}) {
  return (
    <TableHead ref={setRef} className={`relative select-none pr-3 ${className ?? ""}`}>
      <span className="block truncate">{children}</span>
      <div
        role="separator"
        aria-orientation="vertical"
        aria-label={`Resize ${label} column`}
        title="Drag to resize · Double-click to reset"
        onPointerDown={(e) => onResizeStart(colKey, e)}
        onDoubleClick={() => onReset(colKey)}
        className="absolute top-1.5 right-0 bottom-1.5 w-2 cursor-col-resize touch-none after:absolute after:top-1 after:bottom-1 after:right-0.5 after:w-px after:bg-border/60 after:transition-colors hover:after:w-0.5 hover:after:bg-primary"
      />
    </TableHead>
  )
}

function Stat({ label, value, tone }: { label: string; value: string; tone?: "warn" }) {
  return (
    <div className="rounded-xl border border-border bg-card px-4 py-3.5">
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className={`mt-1 text-2xl font-semibold tracking-tight tabular-nums ${tone === "warn" ? "text-warning" : ""}`}>{value}</div>
    </div>
  )
}
