// Connection to the Python bridge. In the desktop app pywebview injects window.pywebview.api;
// in a plain browser (npm run dev) a mock backend with fake data stands in so the UI can be
// developed and screenshot-tested without Python.
import type { BridgeEvent, Result } from "./types"
import { createMockBackend } from "./mock-backend"

export interface Backend {
  readonly kind: "pywebview" | "mock"
  call<T = Result>(method: string, ...args: unknown[]): Promise<T>
  subscribe(listener: (events: BridgeEvent[]) => void): () => void
}

type PyApi = Record<string, (...args: unknown[]) => Promise<unknown>>

declare global {
  interface Window {
    pywebview?: { api: PyApi }
    __disbottReceive?: (events: BridgeEvent[]) => void
  }
}

function createPywebviewBackend(): Backend {
  const listeners = new Set<(events: BridgeEvent[]) => void>()
  window.__disbottReceive = (events) => listeners.forEach((l) => l(events))
  return {
    kind: "pywebview",
    async call<T>(method: string, ...args: unknown[]) {
      const fn = window.pywebview?.api?.[method]
      if (!fn) throw new Error(`Bridge method ${method} is not available`)
      return (await fn(...args)) as T
    },
    subscribe(listener) {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
  }
}

/** Resolves once pywebview has injected its API, or with the mock after a short wait. */
export function connectBackend(): Promise<Backend> {
  if (window.pywebview?.api) return Promise.resolve(createPywebviewBackend())
  return new Promise((resolve) => {
    const done = (b: Backend) => {
      window.removeEventListener("pywebviewready", onReady)
      clearTimeout(timer)
      resolve(b)
    }
    const onReady = () => done(createPywebviewBackend())
    window.addEventListener("pywebviewready", onReady)
    // file:// or vite dev: no pywebview will ever appear.
    const timer = window.setTimeout(() => done(createMockBackend()), import.meta.env.DEV ? 50 : 1500)
  })
}
