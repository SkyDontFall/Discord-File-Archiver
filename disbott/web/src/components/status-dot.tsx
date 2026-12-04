import { cn } from "@/lib/utils"

export type Tone = "ok" | "warn" | "bad" | "idle" | "busy"

const toneClass: Record<Tone, string> = {
  ok: "bg-success",
  warn: "bg-warning",
  bad: "bg-destructive",
  idle: "bg-muted-foreground/50",
  busy: "bg-primary",
}

export function StatusDot({ tone, pulse, className }: { tone: Tone; pulse?: boolean; className?: string }) {
  return (
    <span className={cn("relative inline-flex size-2 shrink-0", className)}>
      {pulse && <span className={cn("absolute inset-0 animate-ping rounded-full opacity-60", toneClass[tone])} />}
      <span className={cn("relative inline-flex size-2 rounded-full", toneClass[tone])} />
    </span>
  )
}
