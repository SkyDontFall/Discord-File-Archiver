// Dialogs driven by the store: Bitwarden unlock/session, and yes/no questions sent from Python.
import { CopyIcon, KeyRoundIcon, RefreshCwIcon } from "lucide-react"
import { useState } from "react"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { useDisbott } from "@/lib/store"

export function BitwardenDialog() {
  const { bitwardenPrompt, closeBitwarden, state, run } = useDisbott()
  const unlocked = state.health.bitwarden === "unlocked"
  const [key, setKey] = useState("")
  const [busy, setBusy] = useState(false)

  async function unlock(e: React.FormEvent) {
    e.preventDefault()
    setBusy(true)
    const res = await run("bitwarden_unlock", key)
    setBusy(false)
    setKey("")
    if (res.ok) {
      const retry = bitwardenPrompt.retry
      closeBitwarden()
      toast.success("Bitwarden unlocked")
      retry?.()
    }
  }

  return (
    <Dialog
      open={bitwardenPrompt.open}
      onOpenChange={(o) => {
        if (!o) {
          setKey("")
          closeBitwarden()
        }
      }}
    >
      <DialogContent className="sm:max-w-md">
        {unlocked ? (
          <>
            <DialogHeader>
              <DialogTitle>Bitwarden is unlocked</DialogTitle>
              <DialogDescription>Disbott holds your BW_SESSION key in memory until you lock the app or forget it here.</DialogDescription>
            </DialogHeader>
            <DialogFooter>
              <Button variant="outline" onClick={async () => (await run("bitwarden_lock")).ok && closeBitwarden()}>
                Forget session
              </Button>
              <Button
                onClick={async () => {
                  setBusy(true)
                  const res = await run("bitwarden_sync")
                  setBusy(false)
                  if (res.ok) toast.success("Vault synced")
                }}
                disabled={busy}
              >
                <RefreshCwIcon className={busy ? "animate-spin" : ""} /> Sync vault
              </Button>
            </DialogFooter>
          </>
        ) : (
          <form onSubmit={unlock} className="contents">
            <DialogHeader>
              <DialogTitle>Unlock Bitwarden</DialogTitle>
              <DialogDescription>
                Each backup's password is stored in your vault. Disbott never asks for your master password. Unlock the vault in a terminal and paste the session key here.
              </DialogDescription>
            </DialogHeader>
            <div className="flex items-center gap-2 rounded-lg bg-muted/60 px-3 py-2 font-mono text-xs">
              <span className="text-muted-foreground">PS&gt;</span> bw unlock --raw
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                className="ml-auto"
                title="Copy command"
                onClick={() => navigator.clipboard?.writeText("bw unlock --raw").then(() => toast("Command copied"))}
              >
                <CopyIcon />
              </Button>
            </div>
            <Input autoFocus type="password" placeholder="Paste BW_SESSION key" value={key} onChange={(e) => setKey(e.target.value)} className="h-10 font-mono" />
            <DialogFooter>
              <Button type="submit" disabled={!key.trim() || busy}>
                <KeyRoundIcon /> Unlock
              </Button>
            </DialogFooter>
          </form>
        )}
      </DialogContent>
    </Dialog>
  )
}

export function ConfirmDialog() {
  const { confirm, answerConfirm } = useDisbott()
  return (
    <Dialog open={!!confirm} onOpenChange={(o) => !o && answerConfirm(false)}>
      <DialogContent className="sm:max-w-md" showCloseButton={false}>
        {confirm && (
          <>
            <DialogHeader>
              <DialogTitle>{confirm.title}</DialogTitle>
              <DialogDescription className="whitespace-pre-line">{confirm.message}</DialogDescription>
            </DialogHeader>
            <DialogFooter>
              <Button variant="outline" onClick={() => answerConfirm(false)}>
                {confirm.cancelLabel}
              </Button>
              <Button autoFocus onClick={() => answerConfirm(true)}>
                {confirm.confirmLabel}
              </Button>
            </DialogFooter>
          </>
        )}
      </DialogContent>
    </Dialog>
  )
}
