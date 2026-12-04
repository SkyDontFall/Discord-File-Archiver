import { LockKeyholeIcon, ShieldPlusIcon } from "lucide-react"
import { useState } from "react"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { useDisbott } from "@/lib/store"
import type { AppState } from "@/lib/types"

export function LockScreen() {
  const { state, query, applyState } = useDisbott()
  const setup = !state.auth.configured
  const [pw, setPw] = useState("")
  const [pw2, setPw2] = useState("")
  const [idle, setIdle] = useState("15")
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)
  const notice = error || state.auth.notice

  async function submit(e: React.FormEvent) {
    e.preventDefault()
    setBusy(true)
    try {
      const res = await query<{ ok: boolean; error?: string; state?: AppState }>(
        "auth_submit",
        pw,
        setup ? pw2 : null,
        setup ? Number(idle) || 15 : null,
      )
      if (res.ok && res.state) applyState(res.state)
      else setError(res.error ?? "Could not unlock.")
    } finally {
      setPw("")
      setPw2("")
      setBusy(false)
    }
  }

  return (
    <div className="relative flex h-full items-center justify-center overflow-hidden bg-background">
      <div className="pointer-events-none absolute top-1/2 left-1/2 size-[640px] -translate-x-1/2 -translate-y-1/2 rounded-full bg-primary/15 blur-[120px]" />
      <form onSubmit={submit} className="relative flex w-[340px] flex-col items-center gap-5 rounded-2xl border border-border bg-card/80 p-8 shadow-2xl backdrop-blur">
        <div className="flex size-12 items-center justify-center rounded-xl bg-primary/15 text-primary">
          {setup ? <ShieldPlusIcon className="size-6" /> : <LockKeyholeIcon className="size-6" />}
        </div>
        <div className="text-center">
          <h1 className="text-lg font-semibold tracking-tight">{setup ? "Welcome to Disbott" : "Disbott is locked"}</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            {setup
              ? "Create an app password. Use at least 10 characters, mixing letters with numbers or symbols."
              : "Enter your app password to continue."}
          </p>
        </div>
        <div className="flex w-full flex-col gap-3">
          <Input
            autoFocus
            type="password"
            placeholder={setup ? "New app password" : "App password"}
            value={pw}
            aria-invalid={!!error || undefined}
            onChange={(e) => {
              setPw(e.target.value)
              setError("")
            }}
            className="h-10"
          />
          {setup && (
            <>
              <Input type="password" placeholder="Confirm password" value={pw2} onChange={(e) => setPw2(e.target.value)} className="h-10" />
              <div className="flex items-center justify-between gap-3">
                <Label htmlFor="idle" className="text-muted-foreground">
                  Auto-lock after (minutes)
                </Label>
                <Input id="idle" type="number" min={1} value={idle} onChange={(e) => setIdle(e.target.value)} className="w-20" />
              </div>
            </>
          )}
        </div>
        {notice && <p className={error ? "-my-1 w-full text-sm text-destructive" : "-my-1 w-full text-sm text-muted-foreground"}>{notice}</p>}
        <Button type="submit" className="h-10 w-full" disabled={busy || !pw}>
          {setup ? "Create password & unlock" : "Unlock"}
        </Button>
        <p className="text-[11px] text-muted-foreground/70">Protected with Argon2id + Windows DPAPI</p>
      </form>
    </div>
  )
}
