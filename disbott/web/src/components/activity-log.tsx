import { ChevronDownIcon, ChevronUpIcon, Trash2Icon } from "lucide-react"
import { useEffect, useRef, useState } from "react"

import { Button } from "@/components/ui/button"
import { useDisbott } from "@/lib/store"
import type { LogLevel } from "@/lib/types"
import { cn } from "@/lib/utils"

const levelClass: Record<LogLevel, string> = {
  info: "text-muted-foreground",
  success: "text-success",
  warn: "text-warning",
  error: "text-destructive",
}

export function ActivityLog() {
  const { logs, clearLogs, state } = useDisbott()
  const advanced = state.advanced
  const [open, setOpen] = useState(true)
  const scroller = useRef<HTMLDivElement>(null)
  const stick = useRef(true)
  const shown = advanced ? logs : logs.filter((l) => !l.verbose)
  const last = shown[shown.length - 1]

  useEffect(() => {
    const el = scroller.current
    if (el && stick.current) el.scrollTop = el.scrollHeight
  }, [shown.length, open, advanced])

  return (
    <section className={cn("flex shrink-0 flex-col border-t border-border bg-sidebar/60 transition-[height] duration-200", open ? "h-52" : "h-10")}>
      <div className="flex h-10 shrink-0 items-center gap-3 px-4">
        <button type="button" onClick={() => setOpen((o) => !o)} className="flex items-center gap-2 text-xs font-medium text-muted-foreground hover:text-foreground">
          {open ? <ChevronDownIcon className="size-3.5" /> : <ChevronUpIcon className="size-3.5" />}
          Activity
        </button>
        {!open && last && <span className={cn("truncate font-mono text-xs", levelClass[last.level])}>{last.message}</span>}
        <span className="ml-auto shrink-0 text-[11px] text-muted-foreground/60">{shown.length} events</span>
        {open && (
          <Button variant="ghost" size="icon-xs" onClick={clearLogs} title="Clear activity">
            <Trash2Icon />
          </Button>
        )}
      </div>
      {open && (
        <div
          ref={scroller}
          onScroll={(e) => {
            const el = e.currentTarget
            stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24
          }}
          className="flex-1 overflow-y-auto px-4 pb-3 font-mono text-xs leading-relaxed select-text"
        >
          {shown.length === 0 && <div className="text-muted-foreground/50">Nothing yet.</div>}
          {shown.map((l) => (
            <div key={l.id} className="flex gap-3">
              <span className="shrink-0 text-muted-foreground/50 tabular-nums">{l.time}</span>
              {advanced && <span className="w-16 shrink-0 text-muted-foreground/60">[{l.source}]</span>}
              <span className={cn("min-w-0 break-words whitespace-pre-wrap", levelClass[l.level])}>{advanced && l.detail ? l.detail : l.message}</span>
            </div>
          ))}
        </div>
      )}
    </section>
  )
}
