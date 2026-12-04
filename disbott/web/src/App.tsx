import { Loader2Icon } from "lucide-react"

import { ActivityLog } from "@/components/activity-log"
import { AppSidebar } from "@/components/app-sidebar"
import { BitwardenDialog, ConfirmDialog } from "@/components/dialogs"
import { LockScreen } from "@/components/lock-screen"
import { Toaster } from "@/components/ui/sonner"
import { TooltipProvider } from "@/components/ui/tooltip"
import { DisbottProvider, useDisbott } from "@/lib/store"
import { ArchivesPage } from "@/pages/archives"
import { BackupPage } from "@/pages/backup"
import { RestorePage } from "@/pages/restore"
import { SettingsPage } from "@/pages/settings"

function Shell() {
  const { state, page } = useDisbott()

  if (state.locked) return <LockScreen />

  return (
    <div className="flex h-full">
      <AppSidebar />
      <div className="flex min-w-0 flex-1 flex-col">
        <main className="flex-1 overflow-y-auto">
          <div className="mx-auto max-w-6xl px-8 py-7">
            {page === "backup" && <BackupPage />}
            {page === "restore" && <RestorePage />}
            {page === "tracker" && <ArchivesPage />}
            {page === "settings" && <SettingsPage />}
          </div>
        </main>
        <ActivityLog />
      </div>
      <BitwardenDialog />
      <ConfirmDialog />
    </div>
  )
}

const Loading = (
  <div className="flex h-full items-center justify-center text-muted-foreground">
    <Loader2Icon className="size-5 animate-spin" />
  </div>
)

export default function App() {
  return (
    <TooltipProvider delay={300}>
      <DisbottProvider loading={Loading}>
        <Shell />
      </DisbottProvider>
      <Toaster position="bottom-right" offset={{ bottom: 64, right: 16 }} />
    </TooltipProvider>
  )
}
