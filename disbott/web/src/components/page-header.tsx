import type { ReactNode } from "react"

import { Switch } from "@/components/ui/switch"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { useDisbott } from "@/lib/store"

export function PageHeader({ title, description, actions }: { title: string; description: string; actions?: ReactNode }) {
  const { state, run, applyState } = useDisbott()
  return (
    <header className="flex items-start gap-4 pb-6">
      <div className="min-w-0">
        <h1 className="text-xl font-semibold tracking-tight">{title}</h1>
        <p className="mt-1 text-sm text-muted-foreground">{description}</p>
      </div>
      <div className="ml-auto flex shrink-0 items-center gap-3">
        {actions}
        <Tooltip>
          <TooltipTrigger
            render={
              <label className="flex cursor-pointer items-center gap-2 rounded-md border border-border px-2.5 py-1.5 text-xs text-muted-foreground select-none">
                <Switch
                  size="sm"
                  checked={state.advanced}
                  onCheckedChange={(v) => {
                    applyState({ advanced: v })
                    void run("set_advanced", v)
                  }}
                />
                Advanced
              </label>
            }
          />
          <TooltipContent>Show hashes, CLI flags, thread IDs and detailed logs</TooltipContent>
        </Tooltip>
      </div>
    </header>
  )
}
