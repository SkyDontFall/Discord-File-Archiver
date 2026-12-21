import {
  BookOpenIcon,
  CheckCircle2Icon,
  CheckIcon,
  CircleXIcon,
  KeyRoundIcon,
  LinkIcon,
  ListTreeIcon,
  Loader2Icon,
  RotateCcwIcon,
  ShieldCheckIcon,
  StethoscopeIcon,
  TriangleAlertIcon,
  UserCheckIcon,
} from "lucide-react"
import { useEffect, useState, type ReactNode } from "react"
import { toast } from "sonner"

import { PageHeader } from "@/components/page-header"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Slider } from "@/components/ui/slider"
import { Switch } from "@/components/ui/switch"
import { useDisbott } from "@/lib/store"
import type { Result, Settings } from "@/lib/types"
import { cn } from "@/lib/utils"

const DEFAULT_BW_FORMAT = "DissBot - {datetime} - {original_name} - {encrypted_name}"

type Dlg = null | "token" | "channels" | "guide" | "password" | "preflight" | "sevenZipPath" | "bitwardenPath"

export function SettingsPage() {
  const { state, run, applyState } = useDisbott()
  const s = state.settings
  const advanced = state.advanced
  const [dialog, setDialog] = useState<Dlg>(null)
  const save = (patch: Partial<Settings>) => {
    applyState({ settings: { ...s, ...patch } })
    return run("update_settings", patch)
  }

  return (
    <>
      <PageHeader
        title="Settings"
        description="Changes are saved as you make them."
        actions={
          <Button variant="outline" onClick={() => setDialog("preflight")}>
            <StethoscopeIcon /> Run checks
          </Button>
        }
      />
      <div className="grid max-w-5xl gap-5">
        <Section title="Discord" description="Where backups are posted, and the bot that keeps track of them.">
          <Row label="Forum channel link" hint="In Discord, right-click your forum channel and choose Copy Link.">
            <div className="flex gap-2">
              <CommitInput value={s.forumLink} placeholder="https://discord.com/channels/…" onCommit={(v) => save({ forumLink: v })} className="font-mono text-xs" />
              <Button variant="outline" onClick={() => setDialog("channels")} disabled={!s.botTokenSet} title="Pick from the servers your bot is in">
                <ListTreeIcon /> Choose…
              </Button>
              <Button variant="outline" onClick={() => void run("verify_forum")} disabled={!s.botTokenSet || !s.channelId}>
                <CheckIcon /> Verify
              </Button>
            </div>
          </Row>
          <Row label="Bot token" hint="Stored encrypted with Windows DPAPI. It never leaves this PC except to talk to Discord.">
            <div className="flex items-center gap-2">
              {s.botTokenSet ? <Badge variant="secondary">Saved</Badge> : <Badge variant="outline">Not set</Badge>}
              <Button variant="outline" onClick={() => setDialog("token")}>
                <KeyRoundIcon /> {s.botTokenSet ? "Replace…" : "Add token…"}
              </Button>
            </div>
          </Row>
          <Row
            label="Trusted uploader IDs"
            hint={
              "Only backup files posted by these Discord accounts count as uploaded, and only their posts can be deleted. " +
              ((s.trustedUploaderIds ?? []).length
                ? "Separate several IDs with commas."
                : (s.trustedUploaderFallback ?? []).length
                  ? `Empty: the bot's owner (${(s.trustedUploaderFallback ?? []).join(", ")}) is trusted.`
                  : "Empty: the bot's owner is trusted.")
            }
          >
            <div className="flex gap-2">
              <CommitInput
                value={(s.trustedUploaderIds ?? []).join(", ")}
                placeholder="Your Discord user ID"
                onCommit={(v) => save({ trustedUploaderIds: v.split(/[\s,;]+/).filter(Boolean) })}
                className="font-mono text-xs"
              />
              <Button
                variant="outline"
                disabled={!s.botTokenSet}
                title="Look up the Discord account that owns your bot"
                onClick={async () => {
                  const res = await run("detect_trusted_uploader")
                  const ids = (res.ids as string[] | undefined) ?? []
                  if (res.ok && ids.length) void save({ trustedUploaderIds: ids })
                }}
              >
                <UserCheckIcon /> Use bot owner
              </Button>
            </div>
          </Row>
          {advanced && (
            <Row label="Server / channel IDs" hint="Filled in from the forum link.">
              <div className="grid grid-cols-2 gap-2">
                <CommitInput value={s.guildId} onCommit={(v) => save({ guildId: v })} className="font-mono text-xs" />
                <CommitInput value={s.channelId} onCommit={(v) => save({ channelId: v })} className="font-mono text-xs" />
              </div>
            </Row>
          )}
          <div className="flex flex-wrap gap-2 pt-3">
            <Button variant="ghost" size="sm" onClick={() => void run("bot_invite")} disabled={!s.botTokenSet}>
              <LinkIcon /> Invite bot to a server
            </Button>
            <Button variant="ghost" size="sm" onClick={() => setDialog("guide")}>
              <BookOpenIcon /> Setup guide
            </Button>
          </div>
        </Section>

        <Section title="Archives" description="How backups are split and encrypted.">
          <Row label="Chunk size" hint="Discord's Nitro upload limit is 1 GB. 950 MB leaves a safe margin.">
            <ChunkSlider value={s.chunkSizeMb} onCommit={(v) => save({ chunkSizeMb: v })} />
          </Row>
          <Row label="Password length" hint="Length of each archive's random password (12–128).">
            <CommitInput type="number" value={String(s.passwordLength)} onCommit={(v) => save({ passwordLength: Number(v) })} className="w-28" />
          </Row>
          <Row label="Private titles by default" hint="New backups hide the original file name in Discord.">
            <Switch checked={s.privateTitleDefault} onCheckedChange={(v) => save({ privateTitleDefault: v })} />
          </Row>
          <Row label="Staging folder" hint="Encrypted chunks wait here until they're uploaded.">
            <PathInput value={s.stagingDir} settingKey="stagingDir" onCommit={(v) => save({ stagingDir: v })} />
          </Row>
          <Row label="Restore folder">
            <PathInput value={s.restoreDir} settingKey="restoreDir" onCommit={(v) => save({ restoreDir: v })} />
          </Row>
          <Row label="Resume uploads" hint="Skip chunks the bot has already confirmed.">
            <Switch checked={s.skipUploaded} onCheckedChange={(v) => save({ skipUploaded: v })} />
          </Row>
        </Section>

        <Section title="Bitwarden" description="Each backup's password is saved as a login item in your vault.">
          <Row label="Item name format">
            <BitwardenFormat value={s.bitwardenItemFormat} placeholders={s.bitwardenPlaceholders} onCommit={(v) => save({ bitwardenItemFormat: v })} />
          </Row>
        </Section>

        <Section title="Security" description="When Disbott locks itself.">
          <Row label="Auto-lock after idle">
            <div className="flex items-center gap-2">
              <CommitInput type="number" value={String(s.idleLockMin)} onCommit={(v) => save({ idleLockMin: Number(v) })} className="w-20" />
              <span className="text-sm text-muted-foreground">minutes</span>
            </div>
          </Row>
          <Row label="Lock when minimized">
            <Switch checked={s.lockOnMinimize} onCheckedChange={(v) => save({ lockOnMinimize: v })} />
          </Row>
          <Row label="Lock when Windows locks">
            <Switch checked={s.lockOnSessionLock} onCheckedChange={(v) => save({ lockOnSessionLock: v })} />
          </Row>
          <Row label="App password">
            <Button variant="outline" onClick={() => setDialog("password")}>
              <ShieldCheckIcon /> Change password…
            </Button>
          </Row>
        </Section>

        {advanced && (
          <Section title="Tools" description="Where Disbott finds its helper programs, and upload timing.">
            <Row label="7-Zip" hint={s.resolvedSevenZip ? `Using ${s.resolvedSevenZip}` : "Not found. Install 7-Zip or point to 7z.exe."}>
              <ProgramPath value={s.sevenZipPath} trusted={s.sevenZipPathTrusted !== false} note={s.sevenZipNote} blocked={s.sevenZipBlocked} onChange={() => setDialog("sevenZipPath")} />
            </Row>
            <Row label="Bitwarden CLI" hint={s.resolvedBitwarden ? `Using ${s.resolvedBitwarden}` : "Not found. Install with winget install Bitwarden.CLI."}>
              <ProgramPath value={s.bitwardenPath} trusted={s.bitwardenPathTrusted !== false} note={s.bitwardenNote} blocked={s.bitwardenBlocked} onChange={() => setDialog("bitwardenPath")} />
            </Row>
            <Row label="Paste delay" hint="Pause between chunk uploads in Discord Web (this session only).">
              <div className="flex items-center gap-2">
                <CommitInput type="number" value={String(s.pasteDelayMs)} onCommit={(v) => save({ pasteDelayMs: Number(v) })} className="w-24" />
                <span className="text-sm text-muted-foreground">ms</span>
              </div>
            </Row>
          </Section>
        )}
      </div>

      <TokenDialog open={dialog === "token"} onClose={() => setDialog(null)} />
      <ChannelDialog open={dialog === "channels"} onClose={() => setDialog(null)} />
      <GuideDialog open={dialog === "guide"} onClose={() => setDialog(null)} />
      <PasswordDialog open={dialog === "password"} onClose={() => setDialog(null)} />
      <PreflightDialog open={dialog === "preflight"} onClose={() => setDialog(null)} />
      <ProgramPathDialog
        kind={dialog === "sevenZipPath" || dialog === "bitwardenPath" ? dialog : null}
        current={dialog === "bitwardenPath" ? s.bitwardenPath : s.sevenZipPath}
        needsApproval={!!(dialog === "bitwardenPath" ? s.bitwardenNeedsApproval : s.sevenZipNeedsApproval)}
        onClose={() => setDialog(null)}
      />
    </>
  )
}

// ---------------------------------------------------------------- building blocks

function Section({ title, description, children }: { title: string; description: string; children: ReactNode }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>{title}</CardTitle>
        <CardDescription>{description}</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col divide-y divide-border">{children}</CardContent>
    </Card>
  )
}

function Row({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return (
    <div className="grid items-center gap-x-6 gap-y-2 py-3.5 first:pt-0 last:pb-0 md:grid-cols-[220px_minmax(0,1fr)]">
      <div className="min-w-0">
        <Label>{label}</Label>
        {hint && <p className="mt-1 text-xs break-words text-muted-foreground">{hint}</p>}
      </div>
      <div className="min-w-0">{children}</div>
    </div>
  )
}

/** Text input that saves on blur or Enter, and resets if the saved value changes underneath. */
function CommitInput({ value, onCommit, ...props }: { value: string; onCommit: (v: string) => unknown } & Omit<React.ComponentProps<typeof Input>, "value" | "onChange">) {
  const [draft, setDraft] = useState(value)
  useEffect(() => setDraft(value), [value])
  const commit = () => draft !== value && onCommit(draft)
  return (
    <Input
      {...props}
      value={draft}
      onChange={(e) => setDraft(e.target.value)}
      onBlur={commit}
      onKeyDown={(e) => {
        if (e.key === "Enter") commit()
        if (e.key === "Escape") setDraft(value)
      }}
    />
  )
}

function PathInput({ value, settingKey, onCommit, placeholder }: { value: string; settingKey: string; onCommit: (v: string) => unknown; placeholder?: string }) {
  const { run } = useDisbott()
  return (
    <div className="flex gap-2">
      <CommitInput value={value} placeholder={placeholder} onCommit={onCommit} />
      <Button variant="outline" onClick={() => void run("browse", settingKey)}>
        Browse…
      </Button>
    </div>
  )
}

/** Read-only program path with a Change button: changing it needs the app password (audit M2). */
function ProgramPath({
  value,
  trusted,
  note,
  blocked,
  onChange,
}: {
  value: string
  trusted: boolean
  note?: string
  blocked?: boolean
  onChange: () => void
}) {
  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex gap-2">
        <Input readOnly value={value} placeholder="Auto-detect" className="font-mono text-xs" />
        <Button variant="outline" onClick={onChange}>
          Change…
        </Button>
      </div>
      {!trusted && (
        <p className="flex items-center gap-1.5 text-xs text-destructive">
          <TriangleAlertIcon className="size-3.5" /> This path is outside the standard install folders, so it is ignored.
        </p>
      )}
      {note && (
        <p className={cn("flex items-start gap-1.5 text-xs", blocked ? "text-destructive" : "text-warning")}>
          <TriangleAlertIcon className="mt-px size-3.5 shrink-0" /> {note}
        </p>
      )}
    </div>
  )
}

function ProgramPathDialog({
  kind,
  current,
  needsApproval,
  onClose,
}: {
  kind: "sevenZipPath" | "bitwardenPath" | null
  current: string
  needsApproval: boolean
  onClose: () => void
}) {
  const { query } = useDisbott()
  const [path, setPath] = useState(current)
  const [password, setPassword] = useState("")
  const [error, setError] = useState("")
  const [approve, setApprove] = useState(false)
  // The path the backend refused because it is unsigned: approval is offered for that path only.
  const [refused, setRefused] = useState<string | null>(null)
  useEffect(() => {
    if (kind) setPath(current)
  }, [kind, current])
  const canApprove = path === refused || (needsApproval && path === current)
  const close = () => {
    setPassword("")
    setApprove(false)
    setRefused(null)
    setError("")
    onClose()
  }
  const label = kind === "bitwardenPath" ? "Bitwarden CLI" : "7-Zip"
  return (
    <Dialog open={kind !== null} onOpenChange={(o) => !o && close()}>
      <DialogContent className="sm:max-w-md">
        <form
          className="contents"
          onSubmit={async (e) => {
            e.preventDefault()
            const res = await query<Result>("set_program_path", kind, path, password, canApprove && approve)
            setPassword("")
            if (res.ok) {
              toast.success(`${label} path saved`)
              close()
            } else {
              setError(res.error ?? "Could not save the path.")
              if (res.needsApproval) setRefused(path)
            }
          }}
        >
          <DialogHeader>
            <DialogTitle>Change the {label} program</DialogTitle>
            <DialogDescription>
              This program receives your archive passwords{kind === "bitwardenPath" ? " and Bitwarden session" : ""}, so changing it needs your app
              password. Only programs in standard install folders (Program Files, %LOCALAPPDATA%\Programs, WinGet, npm, or Disbott's tools folder)
              are accepted, and a program its publisher did not sign needs your approval. Leave the path empty to detect it automatically.
            </DialogDescription>
          </DialogHeader>
          <div className="flex gap-2">
            <Input value={path} placeholder="Auto-detect" onChange={(e) => setPath(e.target.value)} className="font-mono text-xs" />
            <Button
              type="button"
              variant="outline"
              onClick={async () => {
                const res = await query<Result>("browse", kind)
                if (res.ok && typeof res.path === "string") setPath(res.path)
              }}
            >
              Browse…
            </Button>
          </div>
          {canApprove && (
            <Label className="items-start gap-3 text-sm font-normal">
              <Switch checked={approve} onCheckedChange={setApprove} />
              <span>
                Run it although it is not signed by its publisher. Only do this if you installed it yourself from the official source. This covers
                exactly this file; an update needs a new approval.
              </span>
            </Label>
          )}
          <Input type="password" placeholder="App password" value={password} onChange={(e) => setPassword(e.target.value)} />
          {error && <p className="text-sm text-destructive">{error}</p>}
          <DialogFooter>
            <Button type="submit" disabled={!password}>
              Save
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

function ChunkSlider({ value, onCommit }: { value: number; onCommit: (v: number) => unknown }) {
  const [draft, setDraft] = useState(value)
  useEffect(() => setDraft(value), [value])
  return (
    <div className="flex items-center gap-4">
      <Slider
        value={draft}
        min={8}
        max={1000}
        step={1}
        onValueChange={(v) => setDraft(Array.isArray(v) ? v[0] : v)}
        onValueCommitted={(v) => onCommit(Array.isArray(v) ? v[0] : v)}
        className="max-w-sm flex-1"
      />
      <span className={cn("w-16 text-right font-mono text-sm tabular-nums", draft > 950 && "text-warning")}>{draft} MB</span>
      <Button variant="ghost" size="icon-sm" title="Reset to 950 MB" onClick={() => onCommit(950)}>
        <RotateCcwIcon />
      </Button>
    </div>
  )
}

function BitwardenFormat({ value, placeholders, onCommit }: { value: string; placeholders: string[]; onCommit: (v: string) => unknown }) {
  const { query } = useDisbott()
  const [draft, setDraft] = useState(value)
  const [preview, setPreview] = useState("")
  useEffect(() => setDraft(value), [value])
  useEffect(() => {
    const t = setTimeout(() => query<string>("bitwarden_preview", draft).then(setPreview).catch(() => undefined), 150)
    return () => clearTimeout(t)
  }, [draft, query])
  const commit = (v = draft) => v !== value && onCommit(v)
  return (
    <div className="flex flex-col gap-2">
      <div className="flex gap-2">
        <Input value={draft} onChange={(e) => setDraft(e.target.value)} onBlur={() => commit()} onKeyDown={(e) => e.key === "Enter" && commit()} className="font-mono text-xs" />
        <Button variant="ghost" size="icon" title="Reset to default" onClick={() => commit(DEFAULT_BW_FORMAT)}>
          <RotateCcwIcon />
        </Button>
      </div>
      <div className="flex flex-wrap gap-1.5">
        {placeholders.map((p) => (
          <button
            key={p}
            type="button"
            onClick={() => {
              const next = `${draft} ${p}`.trim()
              setDraft(next)
              commit(next)
            }}
            className="rounded-md border border-border bg-muted/40 px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground hover:text-foreground"
          >
            {p}
          </button>
        ))}
      </div>
      <div className="text-xs text-muted-foreground">
        Preview: <span className="break-all text-foreground">{preview}</span>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------- dialogs

function TokenDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { run } = useDisbott()
  const [token, setToken] = useState("")
  const close = () => {
    setToken("")
    onClose()
  }
  return (
    <Dialog open={open} onOpenChange={(o) => !o && close()}>
      <DialogContent className="sm:max-w-md">
        <form
          className="contents"
          onSubmit={async (e) => {
            e.preventDefault()
            if ((await run("set_bot_token", token)).ok) {
              toast.success("Bot token saved")
              close()
            }
          }}
        >
          <DialogHeader>
            <DialogTitle>Discord bot token</DialogTitle>
            <DialogDescription>From the Discord Developer Portal: your application → Bot → Reset Token. It's encrypted with Windows DPAPI before it's saved.</DialogDescription>
          </DialogHeader>
          <Input autoFocus type="password" placeholder="Paste bot token" value={token} onChange={(e) => setToken(e.target.value)} className="h-10 font-mono" />
          <DialogFooter>
            <Button type="submit" disabled={!token.trim()}>
              Save token
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

interface Guild {
  id: string
  name: string
  channels: { id: string; name: string; category: string }[]
}

function ChannelDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { query, run } = useDisbott()
  const [data, setData] = useState<{ botName?: string; guilds: Guild[] } | null>(null)
  const [error, setError] = useState("")
  useEffect(() => {
    if (!open) return
    setData(null)
    setError("")
    query<Result & { botName?: string; guilds?: Guild[] }>("discover_channels")
      .then((r) => (r.ok ? setData({ botName: r.botName, guilds: r.guilds ?? [] }) : setError(r.error ?? "Discovery failed")))
      .catch((e) => setError(String(e)))
  }, [open, query])
  const any = data?.guilds.some((g) => g.channels.length > 0)
  return (
    <Dialog open={open} onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>Choose a forum channel</DialogTitle>
          <DialogDescription>{data?.botName ? `Forum channels ${data.botName} can see.` : "Looking up the servers your bot is in…"}</DialogDescription>
        </DialogHeader>
        <div className="-mx-1 flex max-h-80 flex-col gap-4 overflow-y-auto px-1">
          {!data && !error && (
            <div className="flex items-center gap-2 py-6 text-sm text-muted-foreground">
              <Loader2Icon className="size-4 animate-spin" /> Asking Discord…
            </div>
          )}
          {error && <p className="text-sm text-destructive">{error}</p>}
          {data && !any && <p className="text-sm text-muted-foreground">No forum channels found. Create a Forum channel, or invite the bot to your server, and try again.</p>}
          {data?.guilds
            .filter((g) => g.channels.length)
            .map((g) => (
              <div key={g.id} className="flex flex-col gap-1">
                <div className="text-xs font-medium text-muted-foreground">{g.name}</div>
                {g.channels.map((c) => (
                  <button
                    key={c.id}
                    type="button"
                    onClick={async () => {
                      if ((await run("select_channel", g.id, c.id, c.name)).ok) {
                        toast.success(`Using #${c.name}`)
                        onClose()
                      }
                    }}
                    className="flex items-center gap-2 rounded-lg border border-border px-3 py-2 text-left text-sm transition-colors hover:border-primary/40 hover:bg-primary/5"
                  >
                    <span className="text-muted-foreground">#</span>
                    {c.name}
                    {c.category && <span className="ml-auto text-xs text-muted-foreground">{c.category}</span>}
                  </button>
                ))}
              </div>
            ))}
        </div>
      </DialogContent>
    </Dialog>
  )
}

function GuideDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { query, run } = useDisbott()
  const [guide, setGuide] = useState<{ title: string; text: string; portalUrl?: string } | null>(null)
  useEffect(() => {
    if (open) query<Result & { title: string; text: string; portalUrl?: string }>("get_guide", "bot").then(setGuide)
  }, [open, query])
  return (
    <Dialog open={open} onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>{guide?.title ?? "Setup guide"}</DialogTitle>
        </DialogHeader>
        <pre className="max-h-[60vh] overflow-y-auto rounded-lg bg-muted/50 p-4 font-mono text-xs leading-relaxed whitespace-pre-wrap select-text">{guide?.text}</pre>
        <DialogFooter>
          {guide?.portalUrl && (
            <Button variant="outline" onClick={() => void run("open_external", guide.portalUrl)}>
              Open Developer Portal
            </Button>
          )}
          <Button onClick={onClose}>Done</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function PasswordDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { query } = useDisbott()
  const [cur, setCur] = useState("")
  const [next, setNext] = useState("")
  const [confirm, setConfirm] = useState("")
  const [error, setError] = useState("")
  const close = () => {
    setCur("")
    setNext("")
    setConfirm("")
    setError("")
    onClose()
  }
  return (
    <Dialog open={open} onOpenChange={(o) => !o && close()}>
      <DialogContent className="sm:max-w-sm">
        <form
          className="contents"
          onSubmit={async (e) => {
            e.preventDefault()
            const res = await query<Result>("change_password", cur, next, confirm)
            if (res.ok) {
              toast.success("App password changed")
              close()
            } else setError(res.error ?? "Could not change the password.")
          }}
        >
          <DialogHeader>
            <DialogTitle>Change app password</DialogTitle>
          </DialogHeader>
          <Input autoFocus type="password" placeholder="Current password" value={cur} onChange={(e) => setCur(e.target.value)} />
          <Input type="password" placeholder="New password" value={next} onChange={(e) => setNext(e.target.value)} />
          <Input type="password" placeholder="Confirm new password" value={confirm} onChange={(e) => setConfirm(e.target.value)} />
          {error && <p className="text-sm text-destructive">{error}</p>}
          <DialogFooter>
            <Button type="submit" disabled={!cur || !next || !confirm}>
              Change password
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

function PreflightDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { run } = useDisbott()
  const [results, setResults] = useState<{ name: string; passed: boolean; summary: string; remediation: string }[] | null>(null)
  useEffect(() => {
    if (!open) return
    setResults(null)
    run("run_preflight").then((r) => setResults(r.ok ? ((r.results as typeof results) ?? []) : []))
  }, [open, run])
  return (
    <Dialog open={open} onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>Pre-flight checks</DialogTitle>
          <DialogDescription>Makes sure everything a backup needs is in place.</DialogDescription>
        </DialogHeader>
        <ul className="flex max-h-96 flex-col gap-2 overflow-y-auto">
          {!results && (
            <li className="flex items-center gap-2 py-4 text-sm text-muted-foreground">
              <Loader2Icon className="size-4 animate-spin" /> Checking…
            </li>
          )}
          {results?.map((r) => (
            <li key={r.name} className="flex gap-3 rounded-lg border border-border px-3 py-2.5">
              {r.passed ? <CheckCircle2Icon className="mt-0.5 size-4 shrink-0 text-success" /> : <CircleXIcon className="mt-0.5 size-4 shrink-0 text-destructive" />}
              <div className="min-w-0 text-sm">
                <div className="font-medium">{r.name}</div>
                <div className="text-xs break-words text-muted-foreground">{r.summary}</div>
                {!r.passed && r.remediation && <div className="mt-1 text-xs break-words text-warning">{r.remediation}</div>}
              </div>
            </li>
          ))}
        </ul>
        <DialogFooter>
          <Button onClick={onClose}>Done</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
