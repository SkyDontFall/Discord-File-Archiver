"""Local HTTP staging bridge + Discord Web DevTools Console paste uploader.

Adapts owo-helper-pro.js's Slate editor ClipboardEvent('paste') + KeyboardEvent('keydown', Enter)
pattern so uploads run inside the user's own Discord Web DevTools console (Ctrl+Shift+I) while the
Discord Bot remains strictly passive on the server.
"""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from .bot.tracker import ArchiveTrackerStore, parse_chunk_filename
from .exceptions import BrowserUploadError, DisbottError
from .hashing import format_bytes
from .logging_utils import register_secret, scrub_text
from .models import StagingManifest, validate_safe_filename

_LOG = logging.getLogger("disbott.uploader")
_STREAM_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_MAX_STATUS_BODY_BYTES = 64 * 1024  # 64 KiB
_ALLOWED_CORS_ORIGINS = frozenset({
    "https://discord.com",
    "https://ptb.discord.com",
    "https://canary.discord.com",
})


def resolve_staging_manifest(target: Path) -> tuple[StagingManifest, Path]:
    """Resolve a .staging.json path or staging job directory into (StagingManifest, manifest_path)."""
    if target.is_dir():
        candidates = sorted(target.glob("*.staging.json"))
        if not candidates:
            raise DisbottError(
                f"No *.staging.json manifest found in directory: {target}",
                code="ERR_STAGING_MANIFEST_MISSING",
                remediation="Run 'Encrypt & Stage' first or select the .staging.json file directly.",
            )
        if len(candidates) > 1:
            raise DisbottError(
                f"Multiple *.staging.json files found in {target}; specify one directly.",
                code="ERR_STAGING_MANIFEST_AMBIGUOUS",
            )
        manifest_path = candidates[0]
    else:
        manifest_path = target

    if not manifest_path.is_file():
        raise DisbottError(
            f"Staging manifest not found: {manifest_path}",
            code="ERR_STAGING_MANIFEST_MISSING",
        )

    manifest = StagingManifest.load(manifest_path)
    return manifest, manifest_path


def discover_staging_manifests(staging_root: Path) -> list[tuple[StagingManifest, Path]]:
    """Find all valid *.staging.json manifests under staging_root sorted newest first."""
    if not staging_root.exists():
        return []
    found: list[tuple[float, StagingManifest, Path]] = []
    for path in staging_root.rglob("*.staging.json"):
        try:
            manifest = StagingManifest.load(path)
            found.append((path.stat().st_mtime, manifest, path))
        except Exception:
            continue
    found.sort(key=lambda item: item[0], reverse=True)
    return [(m, p) for _ts, m, p in found]


def collect_upload_files(manifest: StagingManifest, manifest_path: Path) -> list[Path]:
    """Return ordered list of verified staging files (.staging.json + .7z.NNN chunks)."""
    raw_dir = str(manifest.staging_dir or ".").strip()
    if raw_dir in ("", ".") or not Path(raw_dir).is_absolute():
        staging_dir = manifest_path.parent.resolve()
    else:
        staging_dir = Path(raw_dir).resolve()
    files: list[Path] = [manifest_path.resolve()]
    for chunk in sorted(manifest.chunks, key=lambda c: c.index):
        validate_safe_filename(chunk.filename, "chunk.filename")
        parsed = parse_chunk_filename(chunk.filename)
        if parsed is None or parsed[0].lower() != manifest.archive_name.lower():
            raise DisbottError(
                f"Staging manifest references unexpected file '{chunk.filename}'.",
                code="ERR_UNSAFE_PATH",
            )
        chunk_path = (staging_dir / chunk.filename).resolve()
        if not chunk_path.is_relative_to(staging_dir):
            raise DisbottError(
                f"Chunk path escapes staging directory: {chunk.filename}",
                code="ERR_UNSAFE_PATH",
            )
        if not chunk_path.is_file():
            raise DisbottError(
                f"Staged chunk file missing: {chunk_path}",
                code="ERR_STAGED_CHUNK_MISSING",
                remediation="Re-run staging or verify the staging directory contents.",
            )
        files.append(chunk_path)
    return files


def generate_discord_paste_script(
    port: int,
    token: str,
    delay_ms: int = 1500,
    *,
    skip_uploaded: bool = True,
) -> str:
    """Generate the self-contained Discord Web DevTools Console script using ClipboardEvent paste."""
    base_url = f"http://127.0.0.1:{port}"
    skip_flag = "true" if skip_uploaded else "false"
    return f"""(async () => {{
  const BASE = {json.dumps(base_url)};
  const TOKEN = {json.dumps(token)};
  const DELAY_MS = {int(delay_ms)};
  const SKIP_UPLOADED = {skip_flag};
  const BOX_SELECTOR = '[data-slate-editor="true"][role="textbox"]:not([aria-label*="Search" i])';
  const COMPOSER_ATTACH_SELECTOR = '[class*="channelAttachmentArea"], [class*="upload_"], [class*="uploadContainer_"], [aria-label*="Remove Attachment" i]';
  const MSG_SELECTOR = '[id^="chat-messages-"]';

  if (window.__disbottUploadCleanup) {{
    try {{ window.__disbottUploadCleanup(); }} catch (_e) {{}}
  }}

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  let paused = false;
  let stopped = false;
  let activeAbort = null;
  let localDiskHandles = null; // Optional FileSystemFileHandle map from showDirectoryPicker()

  function weightedDelayMs(baseMs) {{
    const r = Math.random();
    const factor = r < 0.7 ? (0.9 + Math.random() * 0.25) : (1.15 + Math.random() * 0.45);
    return Math.max(500, Math.round(baseMs * factor));
  }}

  async function report(payload) {{
    try {{
      await fetch(`${{BASE}}/status`, {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json', 'X-Disbott-Token': TOKEN }},
        body: JSON.stringify(payload),
      }});
    }} catch (_e) {{}}
  }}

  function isBoxReady(el) {{
    if (!el) return false;
    if (el.isConnected === false) return false;
    if (el.getAttribute && el.getAttribute('aria-disabled') === 'true') return false;
    return true;
  }}

  function findForumFormBox(titleInput) {{
    if (!titleInput) return null;
    const form = typeof titleInput.closest === 'function' ? titleInput.closest('form') : null;
    if (form && typeof form.querySelectorAll === 'function') {{
      const formBoxes = Array.from(form.querySelectorAll(BOX_SELECTOR)).filter(isBoxReady);
      if (formBoxes.length > 0) return formBoxes[0];
    }}
    let node = titleInput.parentElement;
    for (let depth = 0; depth < 6 && node; depth += 1) {{
      if (typeof node.querySelectorAll === 'function') {{
        const candidates = Array.from(node.querySelectorAll(BOX_SELECTOR)).filter(isBoxReady);
        if (candidates.length > 0) return candidates[0];
      }}
      node = node.parentElement;
    }}
    return null;
  }}

  function getBox(preferForumForm = false, excludeBoxes = null) {{
    if (preferForumForm) {{
      const formBox = findForumFormBox(findForumTitleInput());
      if (formBox) return formBox;
    }}
    let boxes = Array.from(document.querySelectorAll(BOX_SELECTOR)).filter(isBoxReady);
    if (excludeBoxes && excludeBoxes.size > 0) {{
      const fresh = boxes.filter((el) => !excludeBoxes.has(el));
      if (fresh.length > 0) boxes = fresh;
    }}
    if (boxes.length <= 1) return boxes[0] || null;
    const threadBox = boxes.find((el) =>
      el.closest('[class*="thread" i], [aria-label*="Thread" i], [class*="chatTarget" i]')
    );
    return threadBox || boxes[boxes.length - 1];
  }}

  async function waitForThreadComposerReady(timeoutMs = 15000, excludeBoxes = null) {{
    const start = Date.now();
    while (Date.now() - start < timeoutMs && !stopped) {{
      if (!findForumTitleInput()) {{
        const boxes = Array.from(document.querySelectorAll(BOX_SELECTOR)).filter(isBoxReady);
        const fresh = (excludeBoxes && excludeBoxes.size > 0)
          ? boxes.filter((el) => !excludeBoxes.has(el))
          : boxes;
        if (fresh.length > 0) {{
          const box = getBox(false, excludeBoxes);
          if (box && isBoxReady(box)) {{
            try {{ box.focus(); }} catch (_e) {{}}
            return box;
          }}
        }}
      }}
      await sleep(150);
    }}
    return getBox(false, excludeBoxes);
  }}

  function findForumNewPostButton() {{
    const btns = Array.from(document.querySelectorAll('button, [role="button"]'));
    return btns.find((el) => {{
      if (el.closest('#disbott-hud')) return false;
      const txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim();
      return /^(new|create)\\s+post$/i.test(txt);
    }}) || null;
  }}

  function findForumSearchInput() {{
    const inputs = Array.from(document.querySelectorAll(
      'input[placeholder*="Search or create a post" i], textarea[placeholder*="Search or create a post" i], input[aria-label*="Search or create a post" i], textarea[aria-label*="Search or create a post" i]'
    ));
    return inputs.find((el) => !el.closest('#disbott-hud')) || null;
  }}

  async function waitForForumOrComposer(timeoutMs = 15000) {{
    const start = Date.now();
    while (Date.now() - start < timeoutMs && !stopped) {{
      if (findForumNewPostButton() || findForumTitleInput()) return true;
      const box = getBox();
      if (box && !findForumSearchInput()) return true;
      await sleep(200);
    }}
    return Boolean(getBox() || findForumNewPostButton() || findForumTitleInput());
  }}

  function findForumTitleInput() {{
    const inputs = Array.from(document.querySelectorAll(
      'input[placeholder*="title" i], textarea[placeholder*="title" i], input[aria-label*="title" i], textarea[aria-label*="title" i]'
    ));
    return inputs.find((el) => !el.closest('#disbott-hud')) || null;
  }}

  function findForumPostSubmitButton(titleInput = null) {{
    const form = titleInput && typeof titleInput.closest === 'function' ? titleInput.closest('form') : null;
    const roots = [];
    if (form && typeof form.querySelectorAll === 'function') roots.push(form);
    if (titleInput && titleInput.parentElement) {{
      let node = titleInput.parentElement;
      for (let depth = 0; depth < 6 && node; depth += 1) {{
        if (typeof node.querySelectorAll === 'function' && !roots.includes(node)) roots.push(node);
        node = node.parentElement;
      }}
    }}
    roots.push(document);
    for (const root of roots) {{
      const btns = Array.from(root.querySelectorAll('button[type="submit"], button, [role="button"]'));
      const match = btns.find((el) => {{
        if (el.closest && el.closest('#disbott-hud')) return false;
        const txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim();
        return /^(post|create\\s+post)$/i.test(txt);
      }});
      if (match) return match;
      if (root !== document) {{
        const submitBtns = Array.from(root.querySelectorAll('button[type="submit"]')).filter(
          (el) => !(el.closest && el.closest('#disbott-hud'))
        );
        if (submitBtns.length === 1) return submitBtns[0];
      }}
    }}
    return null;
  }}

  function isButtonDisabled(btn) {{
    if (!btn) return true;
    return Boolean(btn.disabled) || Boolean(btn.getAttribute && btn.getAttribute('aria-disabled') === 'true');
  }}

  function setReactInputValue(el, value) {{
    if (!el) return;
    const proto = el.tagName === 'TEXTAREA'
      ? (window.HTMLTextAreaElement && window.HTMLTextAreaElement.prototype)
      : (window.HTMLInputElement && window.HTMLInputElement.prototype);
    const desc = proto ? Object.getOwnPropertyDescriptor(proto, 'value') : null;
    if (desc && typeof desc.set === 'function') {{
      desc.set.call(el, value);
    }} else {{
      el.value = value;
    }}
    if (typeof Event === 'function') {{
      el.dispatchEvent(new Event('input', {{ bubbles: true }}));
      el.dispatchEvent(new Event('change', {{ bubbles: true }}));
    }}
  }}

  function cssEscape(val) {{
    return (typeof CSS !== 'undefined' && typeof CSS.escape === 'function')
      ? CSS.escape(val)
      : val.replace(/[^a-zA-Z0-9_-]/g, '\\\\$&');
  }}

  function elementMatchesFilename(el, filename) {{
    if (!el || !filename) return false;
    const altName = filename.replace(/\\s+/g, '_');
    const txt = el.innerText || el.textContent || '';
    if (txt.includes(filename) || txt.includes(altName)) return true;
    const esc1 = cssEscape(filename);
    const esc2 = cssEscape(altName);
    const enc1 = encodeURIComponent(filename);
    return !!el.querySelector(
      `a[href*="${{enc1}}"], a[href*="${{esc2}}"], [title*="${{esc1}}"], [title*="${{esc2}}"], [aria-label*="${{esc1}}"], [aria-label*="${{esc2}}"]`
    );
  }}

  function getComposerAttachmentNodes() {{
    return Array.from(document.querySelectorAll(COMPOSER_ATTACH_SELECTOR)).filter(
      (el) => !el.closest || !el.closest('#disbott-hud')
    );
  }}

  function hasComposerAttachment(filename) {{
    const areas = getComposerAttachmentNodes();
    if (areas.length === 0) return false;
    if (!filename) return true;
    return areas.some((area) => elementMatchesFilename(area, filename));
  }}

  function hasNewMessageForFile(filename, beforeIds) {{
    const allMsgs = Array.from(document.querySelectorAll(MSG_SELECTOR));
    return allMsgs.some((el) => !beforeIds.has(el.id) && elementMatchesFilename(el, filename));
  }}

  function detectDiscordError() {{
    const dialogs = Array.from(document.querySelectorAll('[role="dialog"], [class*="modal"], [class*="error"]'));
    for (const d of dialogs) {{
      if (d.closest('#disbott-hud')) continue;
      const txt = (d.innerText || d.textContent || '').trim();
      if (!txt) continue;
      if (/files are too powerful|exceeds maximum size|max file size|cannot upload/i.test(txt)) {{
        return 'Discord rejected file size ("Your files are too powerful"). Lower chunk size to 950 MB.';
      }}
      if (/you are being rate limited|slow down/i.test(txt)) {{
        return 'Discord rate-limited uploads.';
      }}
      if (/upload failed|failed to upload/i.test(txt)) {{
        return 'Discord reported an upload failure.';
      }}
    }}
    return null;
  }}

  function snapshotMessageIds() {{
    return new Set(Array.from(document.querySelectorAll(MSG_SELECTOR)).map((el) => el.id));
  }}

  function findMessageForFile(filename, beforeIds) {{
    const allMsgs = Array.from(document.querySelectorAll(MSG_SELECTOR));
    const candidates = allMsgs.filter((el) => !beforeIds.has(el.id));
    const searchPool = candidates.length ? candidates : allMsgs.slice(-4);
    for (let i = searchPool.length - 1; i >= 0; i--) {{
      const el = searchPool[i];
      if (elementMatchesFilename(el, filename)) {{
        return el;
      }}
    }}
    return null;
  }}

  function parseSizeUnit(val, unit) {{
    const n = parseFloat(val);
    if (!Number.isFinite(n)) return 0;
    const u = String(unit || '').toLowerCase();
    if (u === 'b') return n;
    if (u === 'kb') return n * 1e3;
    if (u === 'kib') return n * 1024;
    if (u === 'mb') return n * 1e6;
    if (u === 'mib') return n * 1024 * 1024;
    if (u === 'gb') return n * 1e9;
    if (u === 'gib') return n * 1024 * 1024 * 1024;
    return n;
  }}

  function hasCompletedAttachmentLink(msgEl) {{
    if (!msgEl) return false;
    const links = typeof msgEl.querySelectorAll === 'function'
      ? Array.from(msgEl.querySelectorAll('a[href]'))
      : (typeof msgEl.querySelector === 'function'
        ? [msgEl.querySelector('a[href*="cdn.discord"], a[href*="media.discord"], a[href*="/attachments/"]')].filter(Boolean)
        : []);
    return links.some((a) => {{
      const href = String((a && (a.href || (typeof a.getAttribute === 'function' && a.getAttribute('href')))) || '');
      return /cdn\\.discord|media\\.discord|\\/attachments\\//i.test(href);
    }});
  }}

  function parseTransformPercent(transformStr) {{
    if (!transformStr) return null;
    const t = String(transformStr);
    const tx = t.match(/translate(?:3d|X)\\(\\s*(-?\\d+(?:\\.\\d+)?)%/i);
    if (tx) {{
      const offset = parseFloat(tx[1]);
      if (Number.isFinite(offset) && offset <= 0 && offset >= -100) {{
        return Math.max(0, Math.min(100, 100 + offset));
      }}
    }}
    const sx = t.match(/scale(?:3d|X)\\(\\s*(\\d+(?:\\.\\d+)?)/i);
    if (sx) {{
      const factor = parseFloat(sx[1]);
      if (Number.isFinite(factor) && factor >= 0 && factor <= 1.01) {{
        return Math.max(0, Math.min(100, factor * 100));
      }}
    }}
    return null;
  }}

  function readMessageUploadPercent(msgEl, filename = '') {{
    if (!msgEl) return null;
    const pbNodes = typeof msgEl.querySelectorAll === 'function'
      ? Array.from(msgEl.querySelectorAll('[role="progressbar"], [aria-valuenow], [class*="progress" i]'))
      : (typeof msgEl.querySelector === 'function'
        ? [msgEl.querySelector('[role="progressbar"], [aria-valuenow], [class*="progress" i]')].filter(Boolean)
        : []);

    // 1. Prefer explicit aria-valuenow attributes
    for (const node of pbNodes) {{
      if (node && typeof node.getAttribute === 'function') {{
        const rawNow = node.getAttribute('aria-valuenow');
        if (rawNow !== null && rawNow !== '') {{
          const now = parseFloat(rawNow);
          const min = parseFloat(node.getAttribute('aria-valuemin') || '0');
          const max = parseFloat(node.getAttribute('aria-valuemax') || '100');
          if (Number.isFinite(now) && Number.isFinite(min) && Number.isFinite(max) && max > min) {{
            return Math.max(0, Math.min(100, ((now - min) / (max - min)) * 100));
          }}
        }}
      }}
    }}

    // 2. Measure actual rendered fill/track pixel ratio (works for width, scaleX, translateX, or CSS vars)
    const checkTrackFill = (trEl, fillEl) => {{
      if (!trEl || !fillEl || typeof trEl.getBoundingClientRect !== 'function' || typeof fillEl.getBoundingClientRect !== 'function') return null;
      const tr = trEl.getBoundingClientRect();
      if (!tr || tr.width < 40 || tr.height <= 0 || tr.height > 28) return null;
      const cr = fillEl.getBoundingClientRect();
      if (!cr || cr.height <= 0 || cr.height > tr.height + 4) return null;
      const visW = Math.max(0, Math.min(cr.right, tr.right) - Math.max(cr.left, tr.left));
      if (visW <= tr.width + 1 && (cr.width < tr.width - 1 || cr.left < tr.left - 1 || cr.right < tr.right - 1)) {{
        return Math.max(0, Math.min(100, (visW / tr.width) * 100));
      }}
      return null;
    }};
    for (const node of pbNodes) {{
      if (node && node.children && node.children.length > 0) {{
        for (const child of Array.from(node.children)) {{
          const ratio = checkTrackFill(node, child);
          if (ratio !== null) return ratio;
        }}
      }}
      if (node && node.parentElement) {{
        const ratio = checkTrackFill(node.parentElement, node);
        if (ratio !== null) return ratio;
      }}
    }}

    // 3. Inspect inline styles on innermost progress/styled nodes first (avoid outer width:100% tracks)
    const styledNodes = typeof msgEl.querySelectorAll === 'function'
      ? Array.from(msgEl.querySelectorAll('[role="progressbar"], [class*="progress" i], [style*="width" i], [style*="transform" i]'))
      : pbNodes;
    for (let idx = styledNodes.length - 1; idx >= 0; idx -= 1) {{
      const node = styledNodes[idx];
      if (!node || !node.style) continue;
      const tPct = parseTransformPercent(node.style.transform);
      if (tPct !== null) return tPct;
      const w = node.style.width ? String(node.style.width) : '';
      const wm = w.match(/^(\\d+(?:\\.\\d+)?)%$/);
      if (wm) {{
        const pct = parseFloat(wm[1]);
        const hasStyledChild = typeof node.querySelector === 'function' && Boolean(node.querySelector('[style*="width" i], [style*="transform" i]'));
        if (Number.isFinite(pct) && !(pct >= 100 && hasStyledChild)) {{
          return Math.max(0, Math.min(100, pct));
        }}
      }}
    }}

    let txt = msgEl.innerText || msgEl.textContent || '';
    if (filename) {{
      txt = txt.split(filename).join('').split(filename.replace(/\\s+/g, '_')).join('');
    }}
    const pctMatch = txt.match(/(\\d+(?:\\.\\d+)?)\\s*%/);
    if (pctMatch) {{
      const pct = parseFloat(pctMatch[1]);
      if (Number.isFinite(pct) && pct >= 0 && pct <= 100) return pct;
    }}
    const ratioMatch = txt.match(/(\\d+(?:\\.\\d+)?)\\s*(B|Ki?B|Mi?B|Gi?B)\\s*(?:of|\\/)\\s*(\\d+(?:\\.\\d+)?)\\s*(B|Ki?B|Mi?B|Gi?B)/i);
    if (ratioMatch) {{
      const done = parseSizeUnit(ratioMatch[1], ratioMatch[2]);
      const tot = parseSizeUnit(ratioMatch[3], ratioMatch[4]);
      if (tot > 0) return Math.max(0, Math.min(100, (done / tot) * 100));
    }}
    return null;
  }}

  function isMessageStillUploading(msgEl) {{
    if (!msgEl) return false;
    const txt = msgEl.innerText || msgEl.textContent || '';
    if (/upload failed|retry upload/i.test(txt)) return false;
    if (msgEl.querySelector('[role="progressbar"], [aria-valuenow], [class*="progress" i], [class*="uploading" i]')) {{
      return true;
    }}
    if (/\\b(Uploading|Sending)\\b/i.test(txt)) return true;
    if (/\\b\\d{{1,3}}%\\s*(uploaded|uploading|complete)?\\b/i.test(txt)) return true;
    const cancelBtn = msgEl.querySelector('[aria-label*="Cancel" i], [aria-label*="Abort" i], [aria-label*="Remove" i]');
    if (cancelBtn) return true;
    if (!hasCompletedAttachmentLink(msgEl)) return true;
    return false;
  }}

  function pasteTextIntoBox(box, text) {{
    if (!box || !text) return;
    box.focus();
    const dt = new DataTransfer();
    if (typeof dt.setData === 'function') {{
      try {{ dt.setData('text/plain', text); }} catch (_e) {{}}
    }}
    box.dispatchEvent(new ClipboardEvent('paste', {{ clipboardData: dt, bubbles: true, cancelable: true }}));
    if (!(box.textContent || '').trim() && typeof document.execCommand === 'function') {{
      try {{ document.execCommand('insertText', false, text); }} catch (_e) {{}}
    }}
  }}

  function dispatchEnter(box, ctrlKey = false) {{
    box.focus();
    const evtInit = {{
      key: 'Enter',
      code: 'Enter',
      keyCode: 13,
      which: 13,
      charCode: 13,
      ctrlKey: Boolean(ctrlKey),
      bubbles: true,
      cancelable: true,
    }};
    box.dispatchEvent(new KeyboardEvent('keydown', evtInit));
    box.dispatchEvent(new KeyboardEvent('keypress', evtInit));
    box.dispatchEvent(new KeyboardEvent('keyup', evtInit));
  }}

  async function waitWhilePaused() {{
    while (paused && !stopped) {{
      await sleep(250);
    }}
  }}

  // ── Floating HUD (modeled on owo-helper-pro.js) ──
  const hud = document.createElement('div');
  hud.id = 'disbott-hud';
  hud.style.cssText = [
    'position:fixed', 'bottom:20px', 'right:20px', 'z-index:100000',
    'width:330px', 'background:#16181d', 'color:#e5e7eb',
    'border:1px solid rgba(255,255,255,0.12)', 'border-radius:12px',
    'box-shadow:0 16px 40px rgba(0,0,0,0.65)', 'padding:12px',
    'font-family:"gg sans",Inter,system-ui,sans-serif', 'font-size:12px',
  ].join(';');
  hud.innerHTML = `
    <div id="disbott-drag" style="display:flex;align-items:center;justify-content:space-between;cursor:grab;margin-bottom:8px;padding-bottom:6px;border-bottom:1px solid rgba(255,255,255,0.08)">
      <b style="color:#fff;font-size:13px">📦 Disbott Paste Uploader</b>
      <span id="disbott-count" style="color:#93c5fd;font-weight:700">0 / 0</span>
    </div>
    <div id="disbott-file" style="color:#d1d5db;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-bottom:4px">Connecting...</div>
    <div id="disbott-phase" style="color:#9ca3af;font-size:11px;margin-bottom:10px">Fetching manifest from Python...</div>
    <div style="display:flex;gap:6px;flex-wrap:wrap">
      <button id="disbott-pause" style="flex:1;padding:6px 8px;border:none;border-radius:7px;background:#f59e0b;color:#1f1503;font-weight:700;cursor:pointer">Pause</button>
      <button id="disbott-stop" style="flex:1;padding:6px 8px;border:none;border-radius:7px;background:#ef4444;color:#fff;font-weight:700;cursor:pointer">Stop</button>
      <button id="disbott-disk" title="Read staged chunks straight from disk without HTTP transfer" style="width:100%;padding:6px 8px;border:1px solid rgba(255,255,255,0.16);border-radius:7px;background:#262a33;color:#e5e7eb;font-weight:600;cursor:pointer">Pick Staging Folder (Zero-Copy Fallback)</button>
    </div>
  `;
  document.body.appendChild(hud);

  const countEl = hud.querySelector('#disbott-count');
  const fileEl = hud.querySelector('#disbott-file');
  const phaseEl = hud.querySelector('#disbott-phase');
  const pauseBtn = hud.querySelector('#disbott-pause');
  const stopBtn = hud.querySelector('#disbott-stop');
  const diskBtn = hud.querySelector('#disbott-disk');

  const setHud = (countTxt, fileTxt, phaseTxt) => {{
    if (countTxt !== null) countEl.textContent = countTxt;
    if (fileTxt !== null) fileEl.textContent = fileTxt;
    if (phaseTxt !== null) phaseEl.textContent = phaseTxt;
  }};

  pauseBtn.onclick = async () => {{
    paused = !paused;
    pauseBtn.textContent = paused ? 'Resume' : 'Pause';
    setHud(null, null, paused ? 'Paused by user' : 'Resuming...');
    await report({{ event: paused ? 'paused' : 'resumed' }});
  }};

  stopBtn.onclick = async () => {{
    stopped = true;
    paused = false;
    if (activeAbort) {{
      try {{ activeAbort.abort(); }} catch (_e) {{}}
    }}
    setHud(null, null, 'Stopped by user');
    await report({{ event: 'stopped', message: 'Stopped from Discord HUD.' }});
    cleanup();
  }};

  diskBtn.onclick = async () => {{
    if (typeof window.showDirectoryPicker !== 'function') {{
      setHud(null, null, 'showDirectoryPicker() not supported in this browser.');
      return;
    }}
    try {{
      const dir = await window.showDirectoryPicker({{ mode: 'read' }});
      const map = new Map();
      for await (const [name, handle] of dir.entries()) {{
        if (handle.kind === 'file') map.set(name, handle);
      }}
      localDiskHandles = map;
      diskBtn.textContent = `Disk Folder Active (${{map.size}} files)`;
      diskBtn.style.background = '#14532d';
    }} catch (_e) {{}}
  }};

  const dragHandle = hud.querySelector('#disbott-drag');
  let dragMoveHandler = null;
  let dragUpHandler = null;
  if (dragHandle && typeof document.addEventListener === 'function') {{
    let dragging = false;
    let offsetX = 0;
    let offsetY = 0;
    dragHandle.onmousedown = (ev) => {{
      if (ev && typeof ev.button === 'number' && ev.button !== 0) return;
      const rect = typeof hud.getBoundingClientRect === 'function'
        ? hud.getBoundingClientRect()
        : {{ left: 20, top: 20, width: 330, height: 180 }};
      dragging = true;
      offsetX = (ev?.clientX || 0) - rect.left;
      offsetY = (ev?.clientY || 0) - rect.top;
      hud.style.left = `${{Math.max(8, rect.left)}}px`;
      hud.style.top = `${{Math.max(8, rect.top)}}px`;
      hud.style.right = 'auto';
      hud.style.bottom = 'auto';
      dragHandle.style.cursor = 'grabbing';
      if (ev && typeof ev.preventDefault === 'function') ev.preventDefault();
    }};
    dragMoveHandler = (ev) => {{
      if (!dragging) return;
      const maxX = Math.max(8, (window.innerWidth || 1280) - (hud.offsetWidth || 330) - 8);
      const maxY = Math.max(8, (window.innerHeight || 720) - (hud.offsetHeight || 160) - 8);
      const nextX = Math.min(maxX, Math.max(8, (ev?.clientX || 0) - offsetX));
      const nextY = Math.min(maxY, Math.max(8, (ev?.clientY || 0) - offsetY));
      hud.style.left = `${{nextX}}px`;
      hud.style.top = `${{nextY}}px`;
    }};
    dragUpHandler = () => {{
      if (!dragging) return;
      dragging = false;
      dragHandle.style.cursor = 'grab';
    }};
    document.addEventListener('mousemove', dragMoveHandler);
    document.addEventListener('mouseup', dragUpHandler);
  }}

  function cleanup() {{
    if (typeof document.removeEventListener === 'function') {{
      if (dragMoveHandler) document.removeEventListener('mousemove', dragMoveHandler);
      if (dragUpHandler) document.removeEventListener('mouseup', dragUpHandler);
    }}
    try {{ hud.remove(); }} catch (_e) {{}}
    window.__disbottUploadCleanup = null;
  }}
  window.__disbottUploadCleanup = () => {{
    stopped = true;
    if (activeAbort) {{ try {{ activeAbort.abort(); }} catch (_e) {{}} }}
    cleanup();
  }};

  setHud('0 / 0', 'Checking Discord UI...', 'Waiting for Forum or thread composer...');
  const composerReady = await waitForForumOrComposer(15000);
  if (!composerReady) {{
    setHud('0 / 0', 'Error', 'Discord forum/thread composer not found. Open your backup Forum channel first.');
    await report({{ event: 'error', message: 'Discord forum/thread composer not found in active tab.' }});
    return;
  }}

  let manifest;
  try {{
    const res = await fetch(`${{BASE}}/manifest`, {{
      headers: {{ 'X-Disbott-Token': TOKEN }},
    }});
    if (!res.ok) throw new Error(`HTTP ${{res.status}}`);
    manifest = await res.json();
  }} catch (err) {{
    const errText = String(err);
    const isNetworkErr = /Failed to fetch|NetworkError|Load failed/i.test(errText);
    const detail = isNetworkErr
      ? `${{errText}} — Allow "Local network access" for discord.com (or verify Disbott is still running)`
      : errText;
    setHud('0 / 0', 'Connection Failed', detail);
    if (typeof console !== 'undefined' && typeof console.error === 'function') {{
      console.error('[Disbott] Manifest fetch failed:', detail);
    }}
    await report({{ event: 'error', message: `Manifest fetch failed: ${{detail}}` }});
    return;
  }}

  const allFiles = manifest.files || [];
  const queue = SKIP_UPLOADED ? allFiles.filter((f) => !f.already_uploaded) : allFiles;
  const skippedCount = allFiles.length - queue.length;

  await report({{
    event: 'start',
    total: queue.length,
    message: `Queue ready (${{queue.length}} pending, ${{skippedCount}} skipped)`,
  }});

  if (queue.length === 0) {{
    setHud(`${{allFiles.length}} / ${{allFiles.length}}`, manifest.archive_filename, 'All chunks already uploaded!');
    await report({{ event: 'done', total: 0, message: 'All chunks already recorded by tracker bot.' }});
    await sleep(2500);
    cleanup();
    return;
  }}

  let creatingForumPost = false;
  const isFirstStaging = Boolean(queue[0] && /\\.staging\\.json$/i.test(queue[0].name));
  // If Split View mounted an existing thread box milliseconds before the Forum header/New Post button,
  // wait briefly for New Post or the Forum post title input before falling back to an existing box.
  if (!manifest.thread_id && isFirstStaging && !findForumNewPostButton() && !findForumTitleInput()) {{
    const btnWaitStart = Date.now();
    const maxForumWaitMs = () => (
      findForumSearchInput() || document.querySelector('[class*="threadSidebar" i], [class*="forum" i]')
    ) ? 5000 : 2000;
    while (Date.now() - btnWaitStart < maxForumWaitMs() && !stopped) {{
      if (findForumNewPostButton() || findForumTitleInput()) break;
      await sleep(150);
    }}
  }} else if (manifest.thread_id && !getBox()) {{
    const threadWaitStart = Date.now();
    while (Date.now() - threadWaitStart < 5000 && !stopped) {{
      if (getBox()) break;
      await sleep(150);
    }}
  }}
  const preExistingBoxes = new Set(Array.from(document.querySelectorAll(BOX_SELECTOR)));
  const newPostBtn = findForumNewPostButton();
  const shouldOpenForumPost = Boolean(newPostBtn) && (!getBox() || (!manifest.thread_id && isFirstStaging && !findForumTitleInput()));
  if (shouldOpenForumPost && newPostBtn) {{
    setHud('0 / ' + queue.length, manifest.original_name || manifest.archive_filename, 'Opening new forum post...');
    newPostBtn.click();
    const openStart = Date.now();
    while (Date.now() - openStart < 5000 && !stopped) {{
      const tIn = findForumTitleInput();
      if (tIn && (findForumFormBox(tIn) || getBox(true))) break;
      await sleep(100);
    }}
  }}
  const titleInput = findForumTitleInput();
  if (titleInput) {{
    creatingForumPost = true;
    const desiredTitle = manifest.forum_title || manifest.original_name || manifest.archive_filename || manifest.archive_name || 'Disbott Archive';
    if (!(titleInput.value || '').trim()) {{
      setReactInputValue(titleInput, desiredTitle);
    }}
    const starterBox = getBox(true);
    if (!starterBox) {{
      setHud('0 / 0', 'Error', 'Discord forum post composer not found.');
      await report({{ event: 'error', message: 'Discord forum post composer not found in active tab.' }});
      return;
    }}
    const starterBody = manifest.forum_post_body || desiredTitle;
    setHud('0 / ' + queue.length, desiredTitle, 'Creating forum post...');
    pasteTextIntoBox(starterBox, starterBody);
    await sleep(250);

    const postBtn = findForumPostSubmitButton(titleInput);
    if (postBtn) {{
      const tagWaitStart = Date.now();
      while (isButtonDisabled(postBtn) && Date.now() - tagWaitStart < 30000 && !stopped) {{
        setHud(null, desiredTitle, 'Select required forum tags to enable Post...');
        await sleep(300);
      }}
      if (!isButtonDisabled(postBtn)) {{
        postBtn.click();
      }} else {{
        await report({{ event: 'error', message: 'Forum Post button stayed disabled (required tags or message missing).' }});
        return;
      }}
    }} else {{
      dispatchEnter(starterBox, true);
    }}

    setHud(null, desiredTitle, 'Waiting for new thread composer...');
    const threadBox = await waitForThreadComposerReady(15000, preExistingBoxes);
    if (!threadBox) {{
      const msg = 'New thread composer did not mount after creating Forum post.';
      setHud(null, desiredTitle, msg);
      await report({{ event: 'error', message: msg }});
      return;
    }}
    creatingForumPost = false;
    await sleep(300);
  }}
  if (!getBox(false, preExistingBoxes)) {{
    setHud('0 / 0', 'Error', 'Discord chat box not found after opening post.');
    await report({{ event: 'error', message: 'Discord chat box not found in active tab.' }});
    return;
  }}

  for (let i = 0; i < queue.length; i++) {{
    if (stopped) return;
    await waitWhilePaused();
    if (stopped) return;

    const meta = queue[i];
    const activeBox = getBox(false, preExistingBoxes);
    if (!activeBox) {{
      await report({{ event: 'error', filename: meta.name, index: i + 1, total: queue.length, message: 'Chat box disappeared.' }});
      setHud(null, meta.name, 'Error: Chat box disappeared.');
      return;
    }}

    setHud(`${{i + 1}} / ${{queue.length}}`, meta.name, 'Fetching file...');
    await report({{ event: 'file_start', filename: meta.name, index: i + 1, total: queue.length }});

    let file = null;
    try {{
      if (localDiskHandles && localDiskHandles.has(meta.name)) {{
        const diskFile = await localDiskHandles.get(meta.name).getFile();
        file = diskFile;
      }} else {{
        const fileUrl = `${{BASE}}/files/${{encodeURIComponent(meta.name)}}`;
        const SLICE_BYTES = 64 * 1024 * 1024;
        const maxAttempts = 3;
        let lastErr = null;
        for (let attempt = 1; attempt <= maxAttempts && !stopped; attempt += 1) {{
          try {{
            activeAbort = new AbortController();
            const useSlices = attempt > 1 && (meta.size || 0) > SLICE_BYTES;
            if (!useSlices) {{
              const fileRes = await fetch(fileUrl, {{
                signal: activeAbort.signal,
                headers: {{ 'X-Disbott-Token': TOKEN }},
              }});
              if (!fileRes.ok) {{
                const err = new Error(`HTTP ${{fileRes.status}}`);
                err.httpStatus = fileRes.status;
                throw err;
              }}
              if (fileRes.body && typeof fileRes.body.getReader === 'function') {{
                const reader = fileRes.body.getReader();
                const parts = [];
                let received = 0;
                const totalBytes = Number(meta.size || (fileRes.headers && typeof fileRes.headers.get === 'function' ? fileRes.headers.get('Content-Length') : 0) || 0);
                let lastFetchReportAt = 0;
                let lastFetchPct = 0;
                while (!stopped) {{
                  const {{ done, value }} = await reader.read();
                  if (done) break;
                  if (value) {{
                    parts.push(value);
                    received += value.byteLength ?? value.length ?? 0;
                    if (totalBytes > 0) {{
                      const fetchPct = Math.max(1, Math.min(2, Math.round((received / totalBytes) * 2)));
                      const now = Date.now();
                      if (fetchPct > lastFetchPct || now - lastFetchReportAt >= 500) {{
                        lastFetchPct = fetchPct;
                        lastFetchReportAt = now;
                        const rawPct = Math.min(100, Math.round((received / totalBytes) * 100));
                        setHud(null, meta.name, `Fetching file (${{rawPct}}%)...`);
                        await report({{ event: 'file_progress', filename: meta.name, index: i + 1, total: queue.length, percent: fetchPct }});
                      }}
                    }}
                  }}
                }}
                if (stopped) return;
                file = new File(parts, meta.name, {{ type: meta.mime || 'application/octet-stream' }});
              }} else {{
                let blob = await fileRes.blob();
                file = new File([blob], meta.name, {{ type: meta.mime || 'application/octet-stream' }});
                blob = null;
              }}
            }} else {{
              const totalSize = Number(meta.size || 0);
              const totalSlices = Math.ceil(totalSize / SLICE_BYTES);
              const parts = [];
              let receivedSlices = 0;
              let lastSliceReportAt = 0;
              for (let sIdx = 0; sIdx < totalSlices && !stopped; sIdx += 1) {{
                const start = sIdx * SLICE_BYTES;
                const end = Math.min(totalSize - 1, start + SLICE_BYTES - 1);
                setHud(null, meta.name, `Fetching slice ${{sIdx + 1}} / ${{totalSlices}} (retry ${{attempt}}/${{maxAttempts}})...`);
                const sliceRes = await fetch(fileUrl, {{
                  signal: activeAbort.signal,
                  headers: {{ Range: `bytes=${{start}}-${{end}}`, 'X-Disbott-Token': TOKEN }},
                }});
                if (!sliceRes.ok) {{
                  const err = new Error(`HTTP ${{sliceRes.status}}`);
                  err.httpStatus = sliceRes.status;
                  throw err;
                }}
                const sliceBlob = await sliceRes.blob();
                parts.push(sliceBlob);
                receivedSlices += sliceBlob.size ?? (end - start + 1);
                if (totalSize > 0) {{
                  const now = Date.now();
                  const fetchPct = Math.max(1, Math.min(2, Math.round((receivedSlices / totalSize) * 2)));
                  if (sIdx === totalSlices - 1 || now - lastSliceReportAt >= 500) {{
                    lastSliceReportAt = now;
                    await report({{ event: 'file_progress', filename: meta.name, index: i + 1, total: queue.length, percent: fetchPct }});
                  }}
                }}
              }}
              if (stopped) return;
              file = new File(parts, meta.name, {{ type: meta.mime || 'application/octet-stream' }});
            }}
            lastErr = null;
            break;
          }} catch (attemptErr) {{
            lastErr = attemptErr;
            if (stopped || (attemptErr && (attemptErr.httpStatus === 403 || attemptErr.httpStatus === 404))) {{
              throw attemptErr;
            }}
            if (attempt < maxAttempts) {{
              setHud(null, meta.name, `Stream interrupted; retrying (${{attempt}}/${{maxAttempts - 1}})...`);
              await sleep(1000 * attempt);
            }}
          }} finally {{
            activeAbort = null;
          }}
        }}
        if (lastErr) throw lastErr;
      }}
    }} catch (err) {{
      if (stopped) return;
      const msg = `Failed to load ${{meta.name}}: ${{err}}`;
      setHud(null, meta.name, msg);
      await report({{ event: 'error', filename: meta.name, index: i + 1, total: queue.length, message: msg }});
      return;
    }} finally {{
      activeAbort = null;
    }}

    // Paste strictly one file per message into Discord's Slate editor (owo-helper-pro.js pattern)
    const beforeAttachCount = getComposerAttachmentNodes().length;
    setHud(null, meta.name, 'Pasting into Discord composer...');
    activeBox.focus();
    const dt = new DataTransfer();
    dt.items.add(file);
    file = null;
    activeBox.dispatchEvent(new ClipboardEvent('paste', {{ clipboardData: dt, bubbles: true, cancelable: true }}));

    // Wait up to 10s for composer attachment preview to show this filename
    let pastedVisible = false;
    const pasteStart = Date.now();
    while (Date.now() - pasteStart < 10000 && !stopped) {{
      const modalErr = detectDiscordError();
      if (modalErr) {{
        setHud(null, meta.name, modalErr);
        await report({{ event: 'error', filename: meta.name, index: i + 1, total: queue.length, message: modalErr }});
        return;
      }}
      if (hasComposerAttachment(meta.name)) {{
        pastedVisible = true;
        break;
      }}
      if (Date.now() - pasteStart >= 1500 && getComposerAttachmentNodes().length > beforeAttachCount) {{
        pastedVisible = true;
        break;
      }}
      await sleep(150);
    }}
    if (stopped) return;
    if (!pastedVisible && getComposerAttachmentNodes().length <= beforeAttachCount) {{
      const msg = `Attachment preview did not appear for ${{meta.name}} after paste.`;
      setHud(null, meta.name, msg);
      await report({{ event: 'error', filename: meta.name, index: i + 1, total: queue.length, message: msg }});
      return;
    }}

    await report({{ event: 'file_pasted', filename: meta.name, index: i + 1, total: queue.length }});
    await sleep(220);

    const beforeIds = snapshotMessageIds();
    dispatchEnter(activeBox, false);

    // Wait up to 8s for composer preview to clear into chat stream (retry Ctrl+Enter / Enter if stuck)
    let submitted = false;
    const subStart = Date.now();
    let lastRetryAt = subStart;
    while (Date.now() - subStart < 8000 && !stopped) {{
      const attachCleared = !hasComposerAttachment(meta.name) && getComposerAttachmentNodes().length <= beforeAttachCount;
      if (attachCleared || hasNewMessageForFile(meta.name, beforeIds)) {{
        submitted = true;
        break;
      }}
      if (Date.now() - subStart > 2200 && Date.now() - lastRetryAt >= 1200) {{
        lastRetryAt = Date.now();
        dispatchEnter(activeBox, true);
        dispatchEnter(activeBox, false);
      }}
      await sleep(200);
    }}
    if (stopped) return;
    if (!submitted) {{
      const msg = `Composer did not submit ${{meta.name}} on Enter.`;
      setHud(null, meta.name, msg);
      await report({{ event: 'error', filename: meta.name, index: i + 1, total: queue.length, message: msg }});
      return;
    }}

    // Wait for REAL upload completion in the Discord message feed (up to 45 min for 950-990 MB)
    setHud(null, meta.name, 'Uploading to Discord servers...');
    await report({{ event: 'file_uploading', filename: meta.name, index: i + 1, total: queue.length }});

    const uploadStart = Date.now();
    let uploadConfirmed = false;
    let botConfirmed = false;
    let botActive = Boolean(manifest.bot_active);
    let lastUploadPct = 2;
    let lastUploadReportAt = 0;
    const minDomSettleMs = 1500;
    while (Date.now() - uploadStart < 2700000 && !stopped) {{
      const modalErr = detectDiscordError();
      if (modalErr) {{
        setHud(null, meta.name, modalErr);
        await report({{ event: 'error', filename: meta.name, index: i + 1, total: queue.length, message: modalErr }});
        return;
      }}

      const msgEl = findMessageForFile(meta.name, beforeIds);
      const domElapsed = Date.now() - uploadStart;
      const domFinished = Boolean(msgEl && !isMessageStillUploading(msgEl));
      if (!domFinished && msgEl) {{
        const domPct = readMessageUploadPercent(msgEl, meta.name);
        if (domPct !== null) {{
          const mappedPct = Math.min(99, Math.max(2, Math.round(domPct * 10) / 10));
          const now = Date.now();
          if (mappedPct > lastUploadPct && (mappedPct - lastUploadPct >= 1 || now - lastUploadReportAt >= 500)) {{
            lastUploadPct = mappedPct;
            lastUploadReportAt = now;
            setHud(null, meta.name, `Uploading to Discord servers (${{Math.round(domPct)}}%)...`);
            await report({{ event: 'file_progress', filename: meta.name, index: i + 1, total: queue.length, percent: mappedPct }});
          }}
        }}
      }}
      if (domFinished) {{
        const failedTxt = (msgEl.innerText || msgEl.textContent || '');
        if (/upload failed|retry upload/i.test(failedTxt)) {{
          const msg = `Discord upload failed on message for ${{meta.name}}.`;
          setHud(null, meta.name, msg);
          await report({{ event: 'error', filename: meta.name, index: i + 1, total: queue.length, message: msg }});
          return;
        }}
        if (botActive && !botConfirmed && lastUploadPct < 99) {{
          lastUploadPct = 99;
          setHud(null, meta.name, 'Waiting for tracker bot confirmation...');
          await report({{ event: 'file_progress', filename: meta.name, index: i + 1, total: queue.length, percent: 99 }});
        }}
      }}

      // Poll passive Discord Bot confirmation
      try {{
        const botRes = await fetch(
          `${{BASE}}/bot-confirm?archive=${{encodeURIComponent(manifest.archive_name)}}&filename=${{encodeURIComponent(meta.name)}}`,
          {{ headers: {{ 'X-Disbott-Token': TOKEN }} }}
        );
        if (botRes.ok) {{
          const botJson = await botRes.json();
          if (typeof botJson.bot_active === 'boolean') {{
            botActive = botJson.bot_active;
          }}
          if (botJson.confirmed) {{
            botConfirmed = true;
            uploadConfirmed = true;
          }}
        }}
      }} catch (_e) {{}}

      if (!botActive && domFinished && domElapsed >= minDomSettleMs) {{
        uploadConfirmed = true;
      }}

      if (uploadConfirmed || botConfirmed) break;
      await sleep(600);
    }}

    if (stopped) return;
    if (!uploadConfirmed) {{
      const msg = `Timed out waiting for Discord to finish uploading ${{meta.name}}.`;
      setHud(null, meta.name, msg);
      await report({{ event: 'error', filename: meta.name, index: i + 1, total: queue.length, message: msg }});
      return;
    }}

    setHud(null, meta.name, 'Uploaded & verified!');
    await report({{ event: 'file_sent', filename: meta.name, index: i + 1, total: queue.length }});

    if (i < queue.length - 1) {{
      const waitMs = weightedDelayMs(DELAY_MS);
      setHud(null, meta.name, `Cooling down (${{(waitMs / 1000).toFixed(1)}}s)...`);
      await sleep(waitMs);
    }}
  }}

  setHud(`${{queue.length}} / ${{queue.length}}`, manifest.archive_filename, 'All staged files uploaded! Finalizing...');
  await sleep(1500);
  await report({{ event: 'done', total: queue.length, message: 'All staged files sent and verified.' }});
  await sleep(3000);
  cleanup();
}})();"""


def build_forum_post_body(manifest: StagingManifest) -> str:
    """Build starter Forum post text: Bitwarden-style details when public, minimal unidentifiable info when private."""
    source_kind = "Folder" if manifest.is_directory else "Single File"
    if manifest.private_title:
        total_compressed = sum(c.size for c in manifest.chunks)
        return (
            "Disbott Encrypted Archive (Private)\n"
            f"Archive File: {manifest.archive_filename}\n"
            f"Source Type: {source_kind}\n"
            f"Total Chunks: {manifest.total_chunks} ({manifest.chunk_size_mb} MB split)\n"
            f"Compressed Size: {total_compressed} bytes ({format_bytes(total_compressed)})\n"
            f"Created: {manifest.created_at}"
        )
    sha_label = manifest.original_sha256 or "N/A"
    if manifest.original_sha256 and manifest.is_directory:
        sha_label = f"{manifest.original_sha256} (directory tree)"
    size_line = (
        f"Source Size: {manifest.original_size} bytes ({format_bytes(manifest.original_size)})\n"
        if manifest.original_size is not None
        else ""
    )
    return (
        "Disbott Encrypted Archive\n"
        f"Archive File: {manifest.archive_filename}\n"
        f"Source Name: {manifest.original_name or manifest.archive_name}\n"
        f"Source Type: {source_kind}\n"
        f"{size_line}"
        f"Source SHA-256: {sha_label}\n"
        f"Total Chunks: {manifest.total_chunks} ({manifest.chunk_size_mb} MB split)\n"
        f"Created: {manifest.created_at}"
    )


class LocalUploadServer:
    """Ephemeral localhost HTTP bridge streaming staged files to Discord Web's console script."""

    def __init__(
        self,
        manifest: StagingManifest,
        manifest_path: Path,
        *,
        bot_data_dir: Path | None = None,
        skip_uploaded: bool = True,
        idle_timeout_s: float = 1800.0,
        auto_shutdown_on_done: bool = True,
        status_cb: Callable[[str], None] | None = None,
        progress_cb: Callable[[float], None] | None = None,
        event_cb: Callable[[str, str, int, int], None] | None = None,
        chunk_progress_cb: Callable[[str, float], None] | None = None,
        bot_active_fn: Callable[[], bool] | None = None,
        staging_live_override: bool | None = None,
    ) -> None:
        self.manifest = manifest
        self.manifest_path = manifest_path
        self.bot_data_dir = bot_data_dir
        self.skip_uploaded = skip_uploaded
        self.idle_timeout_s = float(idle_timeout_s)
        self.auto_shutdown_on_done = auto_shutdown_on_done
        self.files = collect_upload_files(manifest, manifest_path)
        self._file_map: dict[str, Path] = {p.name: p for p in self.files}
        self._file_sizes: dict[str, int] = {
            p.name: max(1, p.stat().st_size if p.is_file() else 0)
            for p in self.files
        }
        self._file_progress: dict[str, float] = {p.name: 0.0 for p in self.files}
        self.token = secrets.token_urlsafe(16)
        register_secret(self.token)
        self.status_cb = status_cb
        self.progress_cb = progress_cb
        # Structured per-file events (event, filename, index, total) for UIs that show each chunk.
        self.event_cb = event_cb
        self.chunk_progress_cb = chunk_progress_cb
        self.bot_active_fn = bot_active_fn
        self.staging_live_override = staging_live_override
        self.manifest_fetched: bool = False
        self.last_progress_at: float = 0.0
        self.last_contact_at: float = 0.0
        self.done_event = threading.Event()
        self.error_message: str | None = None
        self.stopped_by_user: bool = False
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._idle_timer: threading.Timer | None = None
        self._timer_lock = threading.Lock()
        self._baseline_thread_id: str = ""
        self._baseline_urls: dict[str, str] = {}
        if not self.skip_uploaded:
            _sr, _cf, base_urls, _gid, base_tid = self._load_tracker_confirmed()
            self._baseline_thread_id = base_tid
            self._baseline_urls = {self._discord_norm(k): v for k, v in base_urls.items()}

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("LocalUploadServer is not started.")
        return int(self._server.server_address[1])

    def _emit_status(self, msg: str) -> None:
        _LOG.info(msg)
        if self.status_cb:
            self.status_cb(msg)

    def _emit_progress(self, pct: float) -> None:
        if self.progress_cb:
            self.progress_cb(max(0.0, min(100.0, pct)))

    def _recompute_overall_progress(self) -> float:
        """Compute overall upload percentage weighted by byte size across all staged files."""
        total_bytes = sum(self._file_sizes.values())
        if total_bytes <= 0:
            return 0.0
        done_bytes = sum(
            self._file_sizes[name] * self._file_progress.get(name, 0.0)
            for name in self._file_sizes
        )
        return max(0.0, min(100.0, (done_bytes / total_bytes) * 100.0))

    @staticmethod
    def _discord_norm(name: str) -> str:
        return re.sub(r"[^A-Za-z0-9._-]+", "", name).lower()

    def _load_tracker_confirmed(self) -> tuple[bool, set[str], dict[str, str], str, str]:
        """Read bot tracker_state.json safely to identify already-confirmed files and thread resume target."""
        if self.bot_data_dir is None:
            return False, set(), {}, "", ""
        state_file = self.bot_data_dir / "tracker_state.json"
        if not state_file.is_file():
            return False, set(), {}, "", ""
        try:
            store = ArchiveTrackerStore(state_file)
            entry = store.get_archive(self.manifest.archive_name)
            if entry is None:
                return False, set(), {}, "", ""
            staging_registered = bool(entry.expected_chunks and entry.total_chunks)
            confirmed = {
                str(rec["filename"])
                for rec in entry.recorded_chunks.values()
                if rec.get("status") == "VERIFIED" and rec.get("filename")
            }
            urls = {
                str(rec["filename"]): str(rec["message_url"])
                for rec in entry.recorded_chunks.values()
                if rec.get("filename") and rec.get("message_url")
            }
            thread_id = str(entry.channel_id or "")
            guild_id = str(entry.guild_id or "")
            return staging_registered, confirmed, urls, guild_id, thread_id
        except Exception:
            return False, set(), {}, "", ""

    def _reset_idle_timer(self) -> None:
        if self.idle_timeout_s <= 0:
            return
        with self._timer_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            if self._server is None:
                return
            t = threading.Timer(self.idle_timeout_s, self._on_idle_timeout)
            t.daemon = True
            t.start()
            self._idle_timer = t

    def _on_idle_timeout(self) -> None:
        if self.done_event.is_set():
            return
        self.error_message = f"LocalUploadServer timed out after {int(self.idle_timeout_s)}s of inactivity."
        self._emit_status(self.error_message)
        self.done_event.set()
        self.stop()

    def _schedule_completion_shutdown(self) -> None:
        if not self.auto_shutdown_on_done:
            return
        t = threading.Timer(0.5, self.stop)
        t.daemon = True
        t.start()

    def _check_archive_name_conflict(self) -> None:
        """Refuse to upload if the tracker already holds a *different* archive under this name.

        Both archives would share chunk filenames, so the new chunks would be skipped as
        "already uploaded" and the index would keep the old archive's Bitwarden password.
        """
        if self.bot_data_dir is None:
            return
        state_file = self.bot_data_dir / "tracker_state.json"
        if not state_file.is_file():
            return
        try:
            entry = ArchiveTrackerStore(state_file).get_archive(self.manifest.archive_name)
        except Exception:
            return
        if entry is None:
            return
        new_id = self.manifest.bitwarden_item_id
        old_id = entry.bitwarden_item_id
        if new_id and old_id and new_id != old_id:
            raise BrowserUploadError(
                f"An earlier backup named '{self.manifest.archive_name}' was already uploaded with a different "
                "password. Uploading this one would be skipped as a duplicate.",
                code="ERR_ARCHIVE_NAME_CONFLICT",
                remediation="Encrypt & Stage the source again so it gets a unique archive name, then upload that.",
            )

    def start(self) -> int:
        """Start the localhost server in a background daemon thread and return the bound port."""
        if self._server is not None:
            return self.port
        self._check_archive_name_conflict()

        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 120

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                _LOG.debug("LocalUploadServer: " + format, *args)

            def log_error(self, format: str, *args: Any) -> None:  # noqa: A002
                try:
                    msg = format % args if args else format
                except Exception:
                    msg = str(format)
                _LOG.warning("LocalUploadServer error: %s", scrub_text(msg))

            def _send_cors_headers(self) -> None:
                origin = (self.headers.get("Origin") or "").strip()
                if origin in _ALLOWED_CORS_ORIGINS:
                    self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Disbott-Token, Range")
                self.send_header("Access-Control-Expose-Headers", "Accept-Ranges, Content-Range, Content-Length")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Access-Control-Max-Age", "600")

            def _check_host_and_origin(self) -> bool:
                host = (self.headers.get("Host") or "").strip().lower()
                if host != f"127.0.0.1:{parent.port}":
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Untrusted Host header"})
                    return False
                origin = (self.headers.get("Origin") or "").strip()
                if origin not in _ALLOWED_CORS_ORIGINS:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Untrusted or missing Origin header"})
                    return False
                return True

            def _check_auth(self, parsed_query: dict[str, list[str]]) -> bool:
                if not self._check_host_and_origin():
                    return False
                q_tok = parsed_query.get("token", [""])[0]
                h_tok = self.headers.get("X-Disbott-Token", "")
                if secrets.compare_digest(q_tok, parent.token) or secrets.compare_digest(h_tok, parent.token):
                    parent.last_contact_at = time.monotonic()
                    parent._reset_idle_timer()
                    return True
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid or missing upload token"})
                return False

            def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                try:
                    self.wfile.write(raw)
                    self.wfile.flush()
                except (ConnectionError, TimeoutError):
                    return

            def do_OPTIONS(self) -> None:  # noqa: N802
                if not self._check_host_and_origin():
                    return
                self.send_response(HTTPStatus.NO_CONTENT)
                self._send_cors_headers()
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                if not self._check_auth(query):
                    return

                if parsed.path == "/manifest":
                    parent.manifest_fetched = True
                    staging_reg, confirmed_names, msg_urls, guild_id, thread_id = parent._load_tracker_confirmed()
                    staging_live = (
                        parent.staging_live_override
                        if parent.staging_live_override is not None
                        else staging_reg
                    )
                    norm_confirmed = {parent._discord_norm(c) for c in confirmed_names}
                    norm_urls = {parent._discord_norm(k): v for k, v in msg_urls.items()}
                    items = []
                    for fpath in parent.files:
                        mime, _ = mimetypes.guess_type(fpath.name)
                        is_staging = fpath.name == parent.manifest_path.name
                        fnorm = parent._discord_norm(fpath.name)
                        already_up = (
                            staging_live
                            if is_staging
                            else (fpath.name in confirmed_names or fnorm in norm_confirmed)
                        )
                        is_done = bool(already_up and parent.skip_uploaded)
                        if is_done:
                            parent._file_progress[fpath.name] = 1.0
                        items.append(
                            {
                                "name": fpath.name,
                                "size": fpath.stat().st_size,
                                "mime": mime or "application/octet-stream",
                                "already_uploaded": is_done,
                                "message_url": msg_urls.get(fpath.name) or norm_urls.get(fnorm, ""),
                            }
                        )
                    parent._emit_progress(parent._recompute_overall_progress())
                    has_thread = bool((staging_live or confirmed_names) and guild_id and thread_id)
                    resume_url = (
                        f"https://discord.com/channels/{guild_id}/{thread_id}"
                        if (parent.skip_uploaded and has_thread)
                        else ""
                    )
                    forum_title = (
                        parent.manifest.archive_filename
                        if parent.manifest.private_title
                        else (parent.manifest.original_name or parent.manifest.archive_filename)
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "archive_name": parent.manifest.archive_name,
                            "archive_filename": parent.manifest.archive_filename,
                            "original_name": parent.manifest.original_name,
                            "private_title": parent.manifest.private_title,
                            "forum_title": forum_title,
                            "forum_post_body": build_forum_post_body(parent.manifest),
                            "bot_active": bool(parent.bot_active_fn and parent.bot_active_fn()),
                            "thread_id": thread_id if (staging_live or confirmed_names) else "",
                            "resume_url": resume_url,
                            "total_files": len(items),
                            "files": items,
                        },
                    )
                    return

                if parsed.path == "/bot-confirm":
                    fname = query.get("filename", [""])[0]
                    staging_reg, confirmed_names, msg_urls, _gid, thread_id = parent._load_tracker_confirmed()
                    norm_confirmed = {parent._discord_norm(c) for c in confirmed_names}
                    norm_urls = {parent._discord_norm(k): v for k, v in msg_urls.items()}
                    fname_norm = parent._discord_norm(fname)
                    is_staging = fname == parent.manifest_path.name
                    if not parent.skip_uploaded:
                        if is_staging:
                            confirmed = bool(staging_reg and thread_id and thread_id != parent._baseline_thread_id)
                        else:
                            new_url = norm_urls.get(fname_norm, "")
                            confirmed = bool(
                                fname_norm in norm_confirmed
                                and new_url
                                and new_url != parent._baseline_urls.get(fname_norm, "")
                            )
                    else:
                        confirmed = staging_reg if is_staging else (fname in confirmed_names or fname_norm in norm_confirmed)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "filename": fname,
                            "confirmed": confirmed,
                            "bot_active": bool(parent.bot_active_fn and parent.bot_active_fn()),
                            "message_url": msg_urls.get(fname) or norm_urls.get(fname_norm, ""),
                        },
                    )
                    return

                if parsed.path.startswith("/files/"):
                    filename = unquote(parsed.path[len("/files/"):])
                    fpath = parent._file_map.get(filename)
                    if fpath is None or not fpath.is_file():
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"File not found: {filename}"})
                        return

                    size = fpath.stat().st_size
                    mime, _ = mimetypes.guess_type(fpath.name)
                    range_hdr = (self.headers.get("Range") or "").strip()
                    start = 0
                    end = max(0, size - 1)
                    is_partial = False
                    if range_hdr and size > 0:
                        m_range = re.fullmatch(r"bytes=(\d+)-(\d*)", range_hdr, re.IGNORECASE)
                        if m_range:
                            start = int(m_range.group(1))
                            end = int(m_range.group(2)) if m_range.group(2) else (size - 1)
                            if start >= size or end < start or end >= size:
                                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                                self._send_cors_headers()
                                self.send_header("Content-Range", f"bytes */{size}")
                                self.send_header("Content-Length", "0")
                                self.send_header("Connection", "close")
                                self.end_headers()
                                self.close_connection = True
                                return
                            is_partial = True
                    content_len = (end - start + 1) if size > 0 else 0

                    self.send_response(HTTPStatus.PARTIAL_CONTENT if is_partial else HTTPStatus.OK)
                    self._send_cors_headers()
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Type", mime or "application/octet-stream")
                    if is_partial:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.send_header("Content-Length", str(content_len))
                    # Dedicated connection per chunk avoids stale HTTP/1.1 keep-alive sockets after 90s uploads
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True

                    remaining = content_len
                    try:
                        with fpath.open("rb") as fh:
                            if start > 0:
                                fh.seek(start)
                            while remaining > 0:
                                buf = fh.read(min(_STREAM_CHUNK_BYTES, remaining))
                                if not buf:
                                    break
                                self.wfile.write(buf)
                                remaining -= len(buf)
                                parent.last_contact_at = time.monotonic()
                            self.wfile.flush()
                    except (ConnectionError, TimeoutError):
                        return
                    except OSError as exc:
                        _LOG.warning("LocalUploadServer stream error for %s: %s", filename, exc)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                if not self._check_auth(query):
                    return

                if parsed.path != "/status":
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                    return

                try:
                    length = int(self.headers.get("Content-Length", "0") or 0)
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length"})
                    return
                if length < 0 or length > _MAX_STATUS_BODY_BYTES:
                    self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Status payload too large"})
                    return
                body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    data = json.loads(body.decode("utf-8"))
                except Exception:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
                    return

                event = str(data.get("event", ""))
                filename = str(data.get("filename", ""))
                try:
                    idx = int(data.get("index", 0) or 0)
                    total = int(data.get("total", len(parent.files)) or len(parent.files))
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid index or total"})
                    return
                msg = str(data.get("message", ""))

                if event == "start":
                    parent._emit_status(f"Discord paste uploader connected ({msg or f'{total} file(s)'}).")
                    parent._emit_progress(parent._recompute_overall_progress())
                elif event == "file_start":
                    if filename in parent._file_progress:
                        parent._file_progress[filename] = max(parent._file_progress[filename], 0.01)
                        parent._emit_progress(parent._recompute_overall_progress())
                    parent._emit_status(f"Fetching ({idx}/{total}): {filename}...")
                elif event == "file_pasted":
                    parent.last_progress_at = time.monotonic()
                    if filename in parent._file_progress:
                        parent._file_progress[filename] = max(parent._file_progress[filename], 0.02)
                        parent._emit_progress(parent._recompute_overall_progress())
                    parent._emit_status(f"Pasted into Discord ({idx}/{total}): {filename}")
                elif event == "file_uploading":
                    parent.last_progress_at = time.monotonic()
                    if filename in parent._file_progress:
                        parent._file_progress[filename] = max(parent._file_progress[filename], 0.02)
                        parent._emit_progress(parent._recompute_overall_progress())
                    parent._emit_status(f"Uploading to Discord servers ({idx}/{total}): {filename}...")
                elif event == "file_progress":
                    parent.last_progress_at = time.monotonic()
                    try:
                        pct_val = max(0.0, min(99.0, float(data.get("percent", 0) or 0)))
                    except (TypeError, ValueError):
                        pct_val = 0.0
                    if filename in parent._file_progress:
                        parent._file_progress[filename] = max(
                            parent._file_progress[filename],
                            pct_val / 100.0,
                        )
                        parent._emit_progress(parent._recompute_overall_progress())
                    if parent.chunk_progress_cb is not None and filename:
                        try:
                            parent.chunk_progress_cb(filename, pct_val)
                        except Exception:
                            _LOG.exception("Upload chunk progress callback failed")
                elif event == "file_sent":
                    parent.last_progress_at = time.monotonic()
                    if filename in parent._file_progress:
                        parent._file_progress[filename] = 1.0
                    parent._emit_status(f"Verified sent ({idx}/{total}): {filename}")
                    parent._emit_progress(parent._recompute_overall_progress())
                elif event == "paused":
                    parent._emit_status("Discord paste uploader paused in browser HUD.")
                elif event == "resumed":
                    parent._emit_status("Discord paste uploader resumed.")
                elif event == "stopped":
                    parent.stopped_by_user = True
                    parent._emit_status("Discord paste uploader stopped by user from browser HUD.")
                    parent.done_event.set()
                    parent._schedule_completion_shutdown()
                elif event == "error":
                    parent.error_message = msg or "Unknown browser paste error"
                    parent._emit_status(f"Upload error: {parent.error_message}")
                    parent.done_event.set()
                    parent._schedule_completion_shutdown()
                elif event == "done":
                    for fname in parent._file_progress:
                        parent._file_progress[fname] = 1.0
                    parent._emit_progress(100.0)
                    parent._emit_status(msg or f"All {total} staged file(s) uploaded and verified!")
                    parent.done_event.set()
                    parent._schedule_completion_shutdown()

                if parent.event_cb is not None:
                    try:
                        parent.event_cb(event, filename, idx, total)
                    except Exception:  # a UI callback must never break the upload bridge
                        _LOG.exception("Upload event callback failed")

                self._send_json(HTTPStatus.OK, {"ok": True})

        class _UploadThreadingHTTPServer(ThreadingHTTPServer):
            daemon_threads = True

        self._server = _UploadThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self._reset_idle_timer()
        return self.port

    def build_paste_script(self, delay_ms: int = 1500) -> str:
        """Build the browser paste script bound to this server's port and token."""
        return generate_discord_paste_script(
            self.port,
            self.token,
            delay_ms=delay_ms,
            skip_uploaded=self.skip_uploaded,
        )

    def stop(self) -> None:
        """Shut down the localhost HTTP server cleanly."""
        with self._timer_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
        if self._server is not None:
            srv = self._server
            self._server = None
            self._thread = None
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
