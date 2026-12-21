import { ArchiveIcon, BotIcon, DownloadIcon, GlobeIcon, KeyRoundIcon, LockIcon, PackageIcon, SettingsIcon, UploadIcon } from "lucide-react"

import { Button } from "@/components/ui/button"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { useDisbott, type Page } from "@/lib/store"
import { cn } from "@/lib/utils"
import { StatusDot, type Tone } from "./status-dot"

const nav: { id: Page; label: string; icon: typeof UploadIcon; hint: string }[] = [
  { id: "backup", label: "Backup", icon: UploadIcon, hint: "Encrypt files and upload them to Discord" },
  { id: "restore", label: "Restore", icon: DownloadIcon, hint: "Download and decrypt a backup" },
  { id: "tracker", label: "Archives", icon: ArchiveIcon, hint: "Everything the tracker bot has seen" },
  { id: "settings", label: "Settings", icon: SettingsIcon, hint: "Discord, Bitwarden and security options" },
]

export function AppSidebar() {
  const { state, page, setPage, run, openBitwarden, backend } = useDisbott()
  const { health, backup, restore } = state

  const botTone: Tone = health.bot === "online" ? "ok" : health.bot === "offline" ? "bad" : "busy"
  const botLabel = { online: "Online", offline: "Offline", starting: "Starting…", stopping: "Stopping…" }[health.bot]
  const bwTone: Tone = health.bitwarden === "unlocked" ? "ok" : health.bitwarden === "locked" ? "warn" : "bad"
  const bwLabel = { unlocked: "Unlocked", locked: "Locked", missing: "Not found", blocked: "Needs approval" }[health.bitwarden]

  return (
    <aside className="flex w-60 shrink-0 flex-col border-r border-sidebar-border bg-sidebar">
      <div className="flex h-14 items-center gap-2.5 px-4">
        <div className="flex size-8 items-center justify-center rounded-lg bg-primary text-primary-foreground shadow-[0_0_24px_-4px] shadow-primary/60">
          <PackageIcon className="size-4.5" />
        </div>
        <div className="leading-tight">
          <div className="text-sm font-semibold tracking-tight">Disbott</div>
          <div className="text-[11px] text-muted-foreground">Encrypted Discord backups</div>
        </div>
      </div>

      <nav className="flex flex-col gap-0.5 px-2 pt-2">
        {nav.map((item) => {
          const active = page === item.id
          const busy = (item.id === "backup" && backup.busy) || (item.id === "restore" && restore.busy)
          return (
            <button
              key={item.id}
              type="button"
              onClick={() => setPage(item.id)}
              title={item.hint}
              className={cn(
                "group flex h-9 items-center gap-2.5 rounded-md px-2.5 text-sm font-medium text-muted-foreground transition-colors hover:bg-sidebar-accent/60 hover:text-foreground",
                active && "bg-sidebar-accent text-foreground",
              )}
            >
              <item.icon className={cn("size-4", active && "text-primary")} />
              {item.label}
              {busy && <StatusDot tone="busy" pulse className="ml-auto" />}
            </button>
          )
        })}
      </nav>

      <div className="mt-auto flex flex-col gap-1 p-2">
        <div className="px-2.5 pb-1 text-[11px] font-medium tracking-wide text-muted-foreground/70 uppercase">Status</div>
        <StatusRow
          icon={BotIcon}
          label="Tracker bot"
          value={botLabel}
          tone={botTone}
          hint={health.botError ?? (health.bot === "offline" ? "Click to start the tracker bot" : "Click to stop the tracker bot")}
          onClick={health.bot === "starting" || health.bot === "stopping" ? undefined : () => void run("toggle_bot")}
        />
        <StatusRow
          icon={KeyRoundIcon}
          label="Bitwarden"
          value={bwLabel}
          tone={bwTone}
          hint={
            health.bitwarden === "missing"
              ? "Install the Bitwarden CLI (winget install Bitwarden.CLI) or set its path in Settings"
              : health.bitwarden === "blocked"
                ? "Disbott will not run this Bitwarden CLI. See Settings → Tools (Advanced mode)"
              : health.bitwarden === "unlocked"
                ? "Click to sync or forget the session"
                : "Click to unlock with a BW_SESSION key"
          }
          onClick={health.bitwarden === "missing" || health.bitwarden === "blocked" ? undefined : () => openBitwarden()}
        />
        <StatusRow
          icon={ArchiveIcon}
          label="7-Zip"
          value={{ ok: "Ready", missing: "Not found", blocked: "Needs approval" }[health.sevenZip]}
          tone={health.sevenZip === "ok" ? "ok" : "bad"}
          hint={
            {
              ok: undefined,
              missing: "Install 7-Zip or set its path in Settings",
              blocked: "Disbott will not run this 7-Zip. See Settings → Tools (Advanced mode)",
            }[health.sevenZip]
          }
        />
        <div className="mt-2 flex flex-col gap-0.5">
          <Button variant="ghost" size="sm" className="justify-start gap-2.5 px-2.5 text-muted-foreground" onClick={() => void run("open_discord_web")}>
            <GlobeIcon />
            Open Discord Web
          </Button>
          <Button variant="ghost" size="sm" className="justify-start gap-2.5 px-2.5 text-muted-foreground" onClick={() => void run("lock")}>
            <LockIcon />
            Lock app
          </Button>
        </div>
        {backend.kind === "mock" && <div className="px-2.5 pt-1 text-[10px] text-warning/80">Preview mode · fake data</div>}
      </div>
    </aside>
  )
}

function StatusRow({
  icon: Icon,
  label,
  value,
  tone,
  hint,
  onClick,
}: {
  icon: typeof BotIcon
  label: string
  value: string
  tone: Tone
  hint?: string
  onClick?: () => void
}) {
  const row = (
    <div
      role={onClick ? "button" : undefined}
      tabIndex={onClick ? 0 : undefined}
      onClick={onClick}
      onKeyDown={(e) => onClick && (e.key === "Enter" || e.key === " ") && onClick()}
      className={cn(
        "flex h-8 items-center gap-2.5 rounded-md px-2.5 text-sm",
        onClick && "cursor-pointer transition-colors hover:bg-sidebar-accent/60",
      )}
    >
      <Icon className="size-4 text-muted-foreground" />
      <span className="text-muted-foreground">{label}</span>
      <span className="ml-auto flex items-center gap-1.5 text-xs font-medium">
        {value}
        <StatusDot tone={tone} pulse={tone === "busy"} />
      </span>
    </div>
  )
  if (!hint) return row
  return (
    <Tooltip>
      <TooltipTrigger render={row} />
      <TooltipContent side="right" className="max-w-64">
        {hint}
      </TooltipContent>
    </Tooltip>
  )
}
