// App state lives in Python; this store mirrors it from bridge events and wraps API calls with
// the common handling (error toasts, "unlock Bitwarden first", "go to Settings").
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react"
import { toast } from "sonner"

import { connectBackend, type Backend } from "./backend"
import type { AppState, BridgeEvent, ConfirmRequest, LogEntry, Result } from "./types"

export type Page = "backup" | "restore" | "tracker" | "settings"

const MAX_LOGS = 1000
const HEARTBEAT_MS = 20_000

interface Store {
  backend: Backend
  state: AppState
  logs: LogEntry[]
  page: Page
  setPage: (p: Page) => void
  clearLogs: () => void
  /** Call a bridge method; failures show a toast (or the Bitwarden dialog) and resolve to the result. */
  run: (method: string, ...args: unknown[]) => Promise<Result>
  /** Call a bridge method that returns data rather than a Result. */
  query: <T>(method: string, ...args: unknown[]) => Promise<T>
  applyState: (patch: Partial<AppState>) => void
  confirm: ConfirmRequest | null
  answerConfirm: (value: boolean) => void
  bitwardenPrompt: { open: boolean; retry?: () => void }
  openBitwarden: (retry?: () => void) => void
  closeBitwarden: () => void
}

const Ctx = createContext<Store | null>(null)

export function useDisbott(): Store {
  const s = useContext(Ctx)
  if (!s) throw new Error("useDisbott must be used inside <DisbottProvider>")
  return s
}

export function DisbottProvider({ children, loading }: { children: ReactNode; loading: ReactNode }) {
  const [backend, setBackend] = useState<Backend | null>(null)
  const [state, setState] = useState<AppState | null>(null)
  const [logs, setLogs] = useState<LogEntry[]>([])
  const [page, setPage] = useState<Page>("backup")
  const [confirms, setConfirms] = useState<ConfirmRequest[]>([])
  const [bitwardenPrompt, setBitwardenPrompt] = useState<{ open: boolean; retry?: () => void }>({ open: false })
  const lastBeat = useRef(0)

  const applyState = useCallback((patch: Partial<AppState>) => {
    setState((prev) => (prev ? { ...prev, ...patch } : (patch as AppState)))
  }, [])

  useEffect(() => {
    let unsub = () => {}
    let cancelled = false
    connectBackend().then(async (b) => {
      if (cancelled) return
      unsub = b.subscribe((events: BridgeEvent[]) => {
        for (const ev of events) {
          if (ev.type === "state") {
            if (ev.state.locked) {
              // Drop everything the page knew while unlocked.
              setLogs([])
              setConfirms([])
              setBitwardenPrompt({ open: false })
              setState(ev.state as AppState)
            } else {
              applyState(ev.state)
            }
          } else if (ev.type === "log") {
            setLogs((prev) => (prev.length >= MAX_LOGS ? [...prev.slice(-MAX_LOGS + 1), ev.entry] : [...prev, ev.entry]))
          } else if (ev.type === "toast") {
            const fn = ev.level === "error" ? toast.error : ev.level === "success" ? toast.success : ev.level === "warning" ? toast.warning : toast
            fn(ev.title, ev.description ? { description: ev.description } : undefined)
          } else if (ev.type === "confirm") {
            setConfirms((prev) => [...prev, ev])
          }
        }
      })
      const initial = await b.call<AppState>("get_state")
      if (cancelled) return
      setState(initial)
      setBackend(b)
    })
    return () => {
      cancelled = true
      unsub()
    }
  }, [applyState])

  // Activity heartbeat for the idle auto-lock.
  useEffect(() => {
    if (!backend || !state || state.locked) return
    const beat = () => {
      const now = Date.now()
      if (now - lastBeat.current > HEARTBEAT_MS) {
        lastBeat.current = now
        backend.call("heartbeat").catch(() => undefined)
      }
    }
    const opts = { passive: true, capture: true } as const
    window.addEventListener("keydown", beat, opts)
    window.addEventListener("pointerdown", beat, opts)
    window.addEventListener("pointermove", beat, opts)
    window.addEventListener("wheel", beat, opts)
    return () => {
      window.removeEventListener("keydown", beat, opts)
      window.removeEventListener("pointerdown", beat, opts)
      window.removeEventListener("pointermove", beat, opts)
      window.removeEventListener("wheel", beat, opts)
    }
  }, [backend, state?.locked]) // eslint-disable-line react-hooks/exhaustive-deps

  const query = useCallback(
    async <T,>(method: string, ...args: unknown[]): Promise<T> => {
      if (!backend) throw new Error("Not connected")
      return backend.call<T>(method, ...args)
    },
    [backend],
  )

  const run = useCallback(
    async (method: string, ...args: unknown[]): Promise<Result> => {
      if (!backend) return { ok: false, error: "Not connected" }
      let res: Result
      try {
        res = (await backend.call<Result | null>(method, ...args)) ?? { ok: true }
      } catch (e) {
        res = { ok: false, error: e instanceof Error ? e.message : String(e) }
      }
      if (!res.ok && !res.locked) {
        if (res.needs === "bitwarden") {
          setBitwardenPrompt({ open: true, retry: () => void run(method, ...args) })
        } else {
          toast.error(res.error ?? "Something went wrong")
          if (res.needs === "settings") setPage("settings")
        }
      }
      return res
    },
    [backend],
  )

  const answerConfirm = useCallback(
    (value: boolean) => {
      setConfirms((prev) => {
        const [first, ...rest] = prev
        if (first) backend?.call("answer", first.id, value).catch(() => undefined)
        return rest
      })
    },
    [backend],
  )

  const value = useMemo<Store | null>(
    () =>
      backend && state
        ? {
            backend,
            state,
            logs,
            page,
            setPage,
            clearLogs: () => setLogs([]),
            run,
            query,
            applyState,
            confirm: confirms[0] ?? null,
            answerConfirm,
            bitwardenPrompt,
            openBitwarden: (retry) => setBitwardenPrompt({ open: true, retry }),
            closeBitwarden: () => setBitwardenPrompt({ open: false }),
          }
        : null,
    [backend, state, logs, page, run, query, applyState, confirms, answerConfirm, bitwardenPrompt],
  )

  if (!value) return <>{loading}</>
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>
}
