import path from 'node:path'
import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig, type Plugin } from 'vite'

// The page holds window.pywebview.api (bot token, Bitwarden session, Discord deletes), so only
// the app's own files may run in it (security audit N1). Checked on WebView2: pywebview's
// injected bridge works under this policy, and inline scripts are blocked. Only added to builds:
// the Vite dev server needs an inline React-refresh script.
const CONTENT_SECURITY_POLICY = [
  "default-src 'self'",
  "script-src 'self'",
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  "font-src 'self' data:",
  "connect-src 'self'",
  "object-src 'none'",
  "base-uri 'none'",
  "form-action 'none'",
  "frame-src 'none'",
  "worker-src 'none'",
].join('; ')

function contentSecurityPolicy(): Plugin {
  return {
    name: 'disbott-csp',
    apply: 'build',
    transformIndexHtml() {
      return [
        {
          tag: 'meta',
          attrs: { 'http-equiv': 'Content-Security-Policy', content: CONTENT_SECURITY_POLICY },
          injectTo: 'head-prepend',
        },
      ]
    },
  }
}

// Built files are loaded by pywebview from disk, so asset URLs must be relative.
export default defineConfig({
  base: './',
  plugins: [react(), tailwindcss(), contentSecurityPolicy()],
  resolve: {
    alias: { '@': path.resolve(__dirname, './src') },
  },
})
