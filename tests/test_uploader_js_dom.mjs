import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const [, , scriptPath, mode = 'syntax'] = process.argv;
if (!scriptPath) {
  console.error('Usage: node test_uploader_js_dom.mjs <script_path> <mode>');
  process.exit(2);
}

const code = fs.readFileSync(scriptPath, 'utf8');

// Always verify syntax cleanly
new vm.Script(code, { filename: 'disbott_paste_script.js' });
if (mode === 'syntax') {
  console.log('SYNTAX_OK');
  process.exit(0);
}

function createFakeDom(testMode) {
  const elements = [];
  const messages = [
    { id: 'chat-messages-old1', innerText: 'previous chat message', textContent: 'previous chat message', querySelector: () => null },
  ];
  let composerAttachmentEl = null;
  let dialogErrorEl = null;
  let msgSeq = 1;
  let hudEl = null;
  const uploadTimings = [];
  let lastPasteAt = 0;

  // Forum-post mode state: starts on Forum overview (no chatBox until New Post clicked)
  // Forum-split-view mode: old thread box + Forum search mount BEFORE New Post button mounts!
  let forumState = testMode === 'forum_post'
    ? 'overview'
    : testMode === 'forum_split_view'
      ? 'split_loading'
      : testMode === 'thread_resume_split_view'
        ? 'resume_hydrating'
        : 'thread';
  let newBtnMounted = testMode !== 'forum_split_view';
  let resumeBoxMounted = testMode !== 'thread_resume_split_view';
  if (testMode === 'forum_split_view') {
    setTimeout(() => { newBtnMounted = true; }, 350);
  }
  if (testMode === 'thread_resume_split_view') {
    setTimeout(() => { resumeBoxMounted = true; }, 350);
  }
  let forumTitle = '';
  const forumSearchInput = { tagName: 'TEXTAREA', placeholder: 'Search or create a post...', closest: () => null };
  const newPostBtn = {
    innerText: 'New Post',
    textContent: 'New Post',
    getAttribute: () => 'New Post',
    closest: () => null,
    click() {
      if (testMode === 'thread_resume_split_view') {
        assert.fail('Must wait for existing resumed thread composer instead of clicking New Post!');
      }
      forumState = 'composing';
    },
  };
  let newPostFormEl = null;
  const titleInputEl = {
    tagName: 'TEXTAREA',
    value: '',
    closest: (sel) => (testMode === 'forum_split_view' && sel === 'form' ? newPostFormEl : null),
    dispatchEvent(evt) {
      if (evt && (evt.type === 'input' || evt.type === 'change')) {
        forumTitle = this.value;
      }
    },
  };
  const postSubmitBtn = {
    innerText: 'Post',
    textContent: 'Post',
    disabled: false,
    closest: () => null,
    click() {
      assert.ok(forumTitle.trim().length > 0, 'Forum post title must be filled before clicking Post');
      const starter = testMode === 'forum_split_view' ? forumStarterBox : chatBox;
      assert.ok((starter.textContent || '').trim().length > 0, 'Forum starter post body must be filled before clicking Post');
      forumState = testMode === 'forum_split_view' ? 'new_thread' : 'thread';
    },
  };

  class FakeDataTransfer {
    constructor() {
      const files = [];
      this.items = {
        add(file) { files.push(file); },
      };
      this.files = files;
      this._data = {};
    }
    setData(type, val) { this._data[type] = String(val); }
    getData(type) { return this._data[type] || ''; }
  }

  class FakeClipboardEvent {
    constructor(type, init = {}) {
      this.type = type;
      this.clipboardData = init.clipboardData;
      this.bubbles = !!init.bubbles;
    }
  }

  class FakeKeyboardEvent {
    constructor(type, init = {}) {
      this.type = type;
      this.key = init.key;
      this.code = init.code;
      this.keyCode = init.keyCode;
      this.ctrlKey = Boolean(init.ctrlKey);
    }
  }

  class FakeFile {
    constructor(parts, name, opts = {}) {
      this.parts = parts;
      this.name = name;
      this.type = opts.type || '';
      this.size = parts.reduce((acc, p) => acc + (p.size ?? p.length ?? 0), 0);
    }
  }

  function makeElement(tag) {
    const children = {};
    const el = {
      tagName: tag.toUpperCase(),
      id: '',
      style: {},
      textContent: '',
      innerText: '',
      _innerHTML: '',
      set innerHTML(val) {
        this._innerHTML = val;
        // Expose HUD controls by ID
        for (const idName of ['disbott-count', 'disbott-file', 'disbott-phase', 'disbott-pause', 'disbott-stop', 'disbott-disk']) {
          children['#' + idName] = makeElement('div');
          children['#' + idName].id = idName;
        }
      },
      get innerHTML() { return this._innerHTML; },
      querySelector(sel) { return children[sel] || null; },
      closest() { return null; },
      remove() {
        const idx = elements.indexOf(el);
        if (idx >= 0) elements.splice(idx, 1);
      },
    };
    return el;
  }

  function makeChatBox({ failOnEvent = false, isThreadClosest = false } = {}) {
    return {
      focused: false,
      isConnected: true,
      closest(sel) {
        if (isThreadClosest && sel.includes('thread')) return { className: 'threadSidebar' };
        return null;
      },
      focus() { this.focused = true; },
      dispatchEvent(evt) {
        if (failOnEvent && (evt.type === 'paste' || evt.type === 'keydown' || evt.type === 'keypress')) {
          assert.fail(`Must not dispatch ${evt.type} to pre-existing Split View thread box!`);
        }
        if (evt.type === 'paste') {
          const files = evt.clipboardData?.files || [];
          const textData = evt.clipboardData?.getData ? evt.clipboardData.getData('text/plain') : '';
          if (files.length === 0 && textData) {
            this.textContent = textData;
            return true;
          }
          assert.equal(files.length, 1, 'Each Discord message must paste strictly one file');
          const file = files[0];
          assert.ok(file, 'ClipboardEvent paste must carry a File in DataTransfer.items');
          lastPasteAt = Date.now();
          if (testMode === 'error_modal') {
            dialogErrorEl = {
              innerText: 'Your files are too powerful! Max file size exceeded.',
              closest: () => null,
            };
            return true;
          }
          composerAttachmentEl = {
            innerText: file.name,
            textContent: file.name,
            querySelector: () => null,
          };
          return true;
        }
        const submitTrigger = testMode === 'keypress_submit'
          ? (evt.type === 'keypress' && evt.key === 'Enter')
          : testMode === 'ctrl_enter_submit'
            ? (evt.type === 'keydown' && evt.key === 'Enter' && evt.ctrlKey)
            : (evt.type === 'keydown' && evt.key === 'Enter');
        if (submitTrigger) {
          if (!composerAttachmentEl) return true;
          const fname = composerAttachmentEl.innerText;
          // Discord clears composer immediately while chat message shows an active upload progressbar!
          composerAttachmentEl = null;
          const msgId = `chat-messages-new${msgSeq++}`;
          const progressEl = {
            role: 'progressbar',
            _pct: '25',
            getAttribute(attr) {
              if (attr === 'aria-valuenow') return this._pct;
              if (attr === 'aria-valuemin') return '0';
              if (attr === 'aria-valuemax') return '100';
              return null;
            },
          };
          const msgNode = {
            id: msgId,
            innerText: `${fname} Uploading...`,
            textContent: `${fname} Uploading...`,
            _uploading: true,
            querySelector(sel) {
              if (sel.includes('progressbar') && this._uploading) return progressEl;
              if (sel.includes('a[href*') && !this._uploading) return { href: `https://cdn.discordapp.com/${fname}` };
              return null;
            },
          };
          messages.push(msgNode);

          if (testMode === 'hud_stop') {
            setTimeout(() => {
              const stopBtn = hudEl?.querySelector('#disbott-stop');
              if (stopBtn && typeof stopBtn.onclick === 'function') {
                stopBtn.onclick();
              }
            }, 80);
          } else {
            setTimeout(() => {
              progressEl._pct = '75';
            }, 90);
            // Keep message in Uploading state for 220ms before completing!
            setTimeout(() => {
              msgNode._uploading = false;
              msgNode.innerText = `${fname}`;
              msgNode.textContent = `${fname}`;
              uploadTimings.push({ fname, elapsedMs: Date.now() - lastPasteAt });
            }, 220);
          }
          return true;
        }
        return true;
      },
    };
  }

  const chatBox = makeChatBox();
  const oldSplitThreadBox = makeChatBox({ failOnEvent: true, isThreadClosest: true });
  const forumStarterBox = makeChatBox();
  const newThreadBox = makeChatBox({ isThreadClosest: true });
  newPostFormEl = {
    querySelectorAll(sel) {
      if (sel.includes('data-slate-editor="true"')) return forumState === 'composing' ? [forumStarterBox] : [];
      if (sel.startsWith('button[type="submit"], button')) return forumState === 'composing' ? [postSubmitBtn] : [];
      return [];
    },
  };

  function currentBoxes() {
    if (testMode === 'forum_split_view') {
      if (forumState === 'split_loading') return [oldSplitThreadBox];
      if (forumState === 'composing') return [forumStarterBox, oldSplitThreadBox];
      if (forumState === 'new_thread') return [oldSplitThreadBox, newThreadBox];
      return [];
    }
    if (testMode === 'thread_resume_split_view') {
      return resumeBoxMounted ? [newThreadBox] : [];
    }
    return forumState === 'overview' ? [] : [chatBox];
  }

  // Always-present Discord uploadArea wrapper that must NOT cause false-positive attachment detection
  const persistentUploadArea = {
    className: 'uploadArea_z_gUBg',
    innerText: '',
    textContent: '',
    querySelector: () => null,
    closest: () => null,
  };

  const document = {
    body: {
      appendChild(el) {
        elements.push(el);
        if (el.id === 'disbott-hud') hudEl = el;
      },
    },
    createElement(tag) {
      return makeElement(tag);
    },
    querySelector(sel) {
      if (sel.includes('data-slate-editor="true"')) return currentBoxes()[0] || null;
      if (sel.includes('uploadArea')) return persistentUploadArea;
      if (sel.includes('channelAttachmentArea')) return composerAttachmentEl;
      return null;
    },
    querySelectorAll(sel) {
      if (sel.includes('data-slate-editor="true"')) return currentBoxes();
      if (sel.includes('uploadArea')) return [persistentUploadArea];
      if (sel.includes('channelAttachmentArea')) return composerAttachmentEl ? [composerAttachmentEl] : [];
      if (sel === 'button, [role="button"]') {
        if (testMode === 'forum_split_view') return (newBtnMounted && forumState === 'split_loading') ? [newPostBtn] : [];
        if (testMode === 'thread_resume_split_view') return [newPostBtn];
        return forumState === 'overview' ? [newPostBtn] : [];
      }
      if (sel.includes('Search or create a post')) return testMode === 'forum_split_view' ? [forumSearchInput] : [];
      if (sel.includes('placeholder*="title"')) return forumState === 'composing' ? [titleInputEl] : [];
      if (sel.startsWith('button[type="submit"], button')) return forumState === 'composing' ? [postSubmitBtn] : [];
      if (sel === '[id^="chat-messages-"]') return messages;
      if (sel.includes('[role="dialog"]')) return dialogErrorEl ? [dialogErrorEl] : [];
      return [];
    },
  };

  return {
    document,
    uploadTimings,
    getForumTitle: () => forumTitle,
    FakeDataTransfer,
    FakeClipboardEvent,
    FakeKeyboardEvent,
    FakeFile,
  };
}

const dom = createFakeDom(mode);
const discordFetch = (url, init = {}) => {
  const headers = Object.assign({}, init.headers || {}, { Origin: 'https://discord.com' });
  return globalThis.fetch(url, Object.assign({}, init, { headers }));
};
const sandbox = {
  window: {},
  document: dom.document,
  DataTransfer: dom.FakeDataTransfer,
  ClipboardEvent: dom.FakeClipboardEvent,
  KeyboardEvent: dom.FakeKeyboardEvent,
  Event: globalThis.Event,
  File: dom.FakeFile,
  CSS: { escape: (s) => s },
  fetch: discordFetch,
  AbortController: globalThis.AbortController,
  setTimeout: globalThis.setTimeout,
  clearTimeout: globalThis.clearTimeout,
  console,
  encodeURIComponent,
  Math,
  Date,
  Set,
  Map,
  Array,
  Error,
  Promise,
};
sandbox.window = sandbox;

vm.createContext(sandbox);
const resultPromise = vm.runInContext(code, sandbox);
await resultPromise;
console.log(JSON.stringify({ ok: true, mode, forumTitle: dom.getForumTitle(), uploadTimings: dom.uploadTimings }));
