from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest
import requests

from disbott.bot.tracker import ArchiveTrackerStore
from disbott.models import StagingChunk, StagingManifest
from disbott.uploader import (
    LocalUploadServer,
    discover_staging_manifests,
    generate_discord_paste_script,
    resolve_staging_manifest,
)

TRUSTED_ID = "555000000000000001"

_NODE = shutil.which("node")
_JS_HARNESS = Path(__file__).parent / "test_uploader_js_dom.mjs"


def _create_sample_staging(tmp_path: Path) -> tuple[StagingManifest, Path]:
    job_dir = tmp_path / "staging" / "demo"
    job_dir.mkdir(parents=True)

    c1 = job_dir / "demo.7z.001"
    c2 = job_dir / "demo.7z.002"
    c1.write_bytes(b"chunk-one-bytes")
    c2.write_bytes(b"chunk-two-bytes")

    manifest = StagingManifest(
        archive_name="demo",
        archive_filename="demo.7z",
        original_name="source.bin",
        original_size=30,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=2,
        bitwarden_item_name="demo.7z",
        bitwarden_item_id="bw-demo-1",
        staging_dir=str(job_dir),
        chunks=[
            StagingChunk(index=1, filename="demo.7z.001", size=c1.stat().st_size, sha256="a" * 64),
            StagingChunk(index=2, filename="demo.7z.002", size=c2.stat().st_size, sha256="b" * 64),
        ],
    )
    manifest_path = job_dir / "demo.staging.json"
    manifest.save(manifest_path)
    return manifest, manifest_path


def test_resolve_and_discover_staging_manifests(tmp_path: Path) -> None:
    manifest, manifest_path = _create_sample_staging(tmp_path)
    loaded, resolved_path = resolve_staging_manifest(manifest_path.parent)
    assert resolved_path == manifest_path
    assert loaded.archive_filename == manifest.archive_filename

    discovered = discover_staging_manifests(tmp_path / "staging")
    assert len(discovered) == 1
    assert discovered[0][1] == manifest_path


def test_generate_discord_paste_script_contains_owo_paste_and_real_upload_checks() -> None:
    script = generate_discord_paste_script(port=45678, token="tok_abc", delay_ms=1200)
    assert '[data-slate-editor="true"][role="textbox"]:not([aria-label*="Search" i])' in script
    assert "bottom:20px" in script
    assert "waitForForumOrComposer" in script
    assert "new DataTransfer()" in script
    assert "new ClipboardEvent('paste'" in script
    assert "new KeyboardEvent('keydown'" in script
    assert "new KeyboardEvent('keypress'" in script
    assert "uploadArea" not in script
    assert "isMessageStillUploading" in script
    assert "detectDiscordError" in script
    assert "showDirectoryPicker" in script
    assert "/bot-confirm" in script
    assert "Local network access" in script


def test_local_upload_server_manifest_skip_uploaded_and_bot_confirm(tmp_path: Path) -> None:
    manifest, manifest_path = _create_sample_staging(tmp_path)
    bot_data = tmp_path / "bot_data"
    store = ArchiveTrackerStore(bot_data / "tracker_state.json")
    store.register_staging_manifest(manifest, guild_id="1", channel_id="2")
    store.record_uploaded_attachment(
        filename="demo.7z.001",
        size=manifest.chunks[0].size,
        message_id="msg-1",
        channel_id="2",
        guild_id="1",
        attachment_url="https://cdn.example/1",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )

    events: list[str] = []
    progress_vals: list[float] = []
    server = LocalUploadServer(
        manifest,
        manifest_path,
        bot_data_dir=bot_data,
        skip_uploaded=True,
        status_cb=events.append,
        progress_cb=progress_vals.append,
    )
    port = server.start()
    try:
        base = f"http://127.0.0.1:{port}"
        hdrs = {"Origin": "https://discord.com", "X-Disbott-Token": server.token}
        assert requests.get(f"{base}/manifest", headers={"Origin": "https://discord.com"}, timeout=5).status_code == 403
        assert requests.get(f"{base}/manifest", params={"token": server.token}, timeout=5).status_code == 403
        # A token in the query string is no longer accepted, even with a valid Origin (audit M4)
        assert requests.get(f"{base}/manifest", params={"token": server.token}, headers={"Origin": "https://discord.com"}, timeout=5).status_code == 403

        opt = requests.options(f"{base}/manifest", headers=hdrs, timeout=5)
        assert opt.status_code == 204
        assert opt.headers.get("Access-Control-Allow-Private-Network") == "true"
        assert opt.headers.get("Access-Control-Max-Age") == "600"
        assert opt.headers.get("Connection", "").lower() == "close"

        res = requests.get(f"{base}/manifest", headers=hdrs, timeout=5)
        assert res.status_code == 200
        assert res.headers.get("Connection", "").lower() == "close"
        assert server.last_contact_at > 0
        body = res.json()
        assert body["thread_id"] == "2"
        assert body["resume_url"] == "https://discord.com/channels/1/2"
        files = body["files"]
        assert [(f["name"], f["already_uploaded"]) for f in files] == [
            ("demo.staging.json", True),
            ("demo.7z.001", True),
            ("demo.7z.002", False),
        ]

        c1 = requests.get(
            f"{base}/bot-confirm",
            params={"filename": "demo.7z.001"},
            headers=hdrs,
            timeout=5,
        ).json()
        c2 = requests.get(
            f"{base}/bot-confirm",
            params={"filename": "demo.7z.002"},
            headers=hdrs,
            timeout=5,
        ).json()
        assert c1["confirmed"] is True
        assert c2["confirmed"] is False

        f_res = requests.get(f"{base}/files/demo.7z.002", headers=hdrs, timeout=5)
        assert f_res.status_code == 200
        assert f_res.content == b"chunk-two-bytes"
        assert requests.get(f"{base}/files/../secret.txt", headers=hdrs, timeout=5).status_code == 404
    finally:
        server.stop()


@pytest.mark.skipif(_NODE is None, reason="Node.js is not installed")
def test_js_paste_script_dom_lifecycle_waits_for_real_upload_completion(tmp_path: Path) -> None:
    manifest, manifest_path = _create_sample_staging(tmp_path)
    bot_data = tmp_path / "bot_data"
    store = ArchiveTrackerStore(bot_data / "tracker_state.json")
    store.register_staging_manifest(manifest, guild_id="1", channel_id="2")
    # Mark chunk 001 uploaded so resume skips 001 + .staging.json and sends only 002 (or test 2 files)
    # Leave all 3 files pending to verify sequential completion waiting across multiple files!
    events: list[str] = []
    chunk_pcts: list[tuple[str, float]] = []
    server = LocalUploadServer(
        manifest,
        manifest_path,
        skip_uploaded=False,
        status_cb=events.append,
        chunk_progress_cb=lambda fn, pct: chunk_pcts.append((fn, pct)),
    )
    server.start()
    try:
        js_file = tmp_path / "paste.js"
        js_file.write_text(server.build_paste_script(delay_ms=50), encoding="utf-8")

        proc = subprocess.run(
            [_NODE, str(_JS_HARNESS), str(js_file), "upload_success"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"Node harness failed: {proc.stderr}\n{proc.stdout}"
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["ok"] is True
        assert len(out["uploadTimings"]) == 3
        # Each file must wait >= 200ms while fake Discord message progressbar is active!
        assert all(t["elapsedMs"] >= 180 for t in out["uploadTimings"])
        assert server.done_event.wait(timeout=2)
        assert server.error_message is None
        assert any("Verified sent (3/3): demo.7z.002" in e for e in events)
        dom_pcts = [pct for fn, pct in chunk_pcts if fn == "demo.7z.002"]
        assert 25.0 in dom_pcts
    finally:
        server.stop()


@pytest.mark.skipif(_NODE is None, reason="Node.js is not installed")
def test_js_paste_script_detects_discord_size_error_modal_and_hud_stop(tmp_path: Path) -> None:
    manifest, manifest_path = _create_sample_staging(tmp_path)

    # 1. Size error modal aborts cleanly and notifies Python
    server1 = LocalUploadServer(manifest, manifest_path, skip_uploaded=False)
    server1.start()
    try:
        js1 = tmp_path / "paste_err.js"
        js1.write_text(server1.build_paste_script(delay_ms=50), encoding="utf-8")
        proc1 = subprocess.run(
            [_NODE, str(_JS_HARNESS), str(js1), "error_modal"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc1.returncode == 0, proc1.stderr
        assert server1.done_event.wait(timeout=2)
        assert server1.error_message is not None and "too powerful" in server1.error_message
    finally:
        server1.stop()

    # 2. HUD Stop button aborts active upload cleanly and notifies Python
    server2 = LocalUploadServer(manifest, manifest_path, skip_uploaded=False)
    server2.start()
    try:
        js2 = tmp_path / "paste_stop.js"
        js2.write_text(server2.build_paste_script(delay_ms=50), encoding="utf-8")
        proc2 = subprocess.run(
            [_NODE, str(_JS_HARNESS), str(js2), "hud_stop"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc2.returncode == 0, proc2.stderr
        assert server2.done_event.wait(timeout=2)
        assert server2.stopped_by_user is True
    finally:
        server2.stop()


def test_local_upload_server_byte_weighted_and_live_file_progress(tmp_path: Path) -> None:
    staging_dir = tmp_path / "staging" / "BigOne"
    staging_dir.mkdir(parents=True)
    c1 = staging_dir / "BigOne.7z.001"
    c2 = staging_dir / "BigOne.7z.002"
    c1.write_bytes(b"a" * 10000)
    c2.write_bytes(b"b" * 10000)
    manifest = StagingManifest(
        archive_name="BigOne",
        archive_filename="BigOne.7z",
        original_name="big.bin",
        original_size=20000,
        original_sha256="a" * 64,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=2,
        bitwarden_item_name="BigOne.7z",
        bitwarden_item_id="bw-big",
        staging_dir=str(staging_dir),
        chunks=[
            StagingChunk(1, c1.name, 10000, "1" * 64),
            StagingChunk(2, c2.name, 10000, "2" * 64),
        ],
    )
    mpath = staging_dir / "BigOne.staging.json"
    manifest.save(mpath)

    bot_data = tmp_path / "bot_data"
    store = ArchiveTrackerStore(bot_data / "tracker_state.json")
    store.register_staging_manifest(manifest, guild_id="1", channel_id="2")
    store.record_uploaded_attachment(
        filename=c1.name,
        size=10000,
        message_id="m1",
        channel_id="2",
        guild_id="1",
        attachment_url="https://cdn.example/1",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )

    overall: list[float] = []
    per_chunk: list[tuple[str, float]] = []
    server = LocalUploadServer(
        manifest,
        mpath,
        bot_data_dir=bot_data,
        skip_uploaded=True,
        progress_cb=overall.append,
        chunk_progress_cb=lambda fn, pct: per_chunk.append((fn, pct)),
    )
    port = server.start()
    try:
        base = f"http://127.0.0.1:{port}"
        hdrs = {"Origin": "https://discord.com", "X-Disbott-Token": server.token}
        # Fetching manifest initializes already_uploaded chunks (~50%) instead of 0%
        assert requests.get(f"{base}/manifest", headers=hdrs, timeout=5).status_code == 200
        assert overall and 45.0 <= overall[-1] <= 55.0

        # 'start' preserves already-uploaded progress instead of resetting to 0%
        requests.post(
            f"{base}/status",
            headers=hdrs,
            json={"event": "start", "total": 1},
            timeout=5,
        )
        assert overall[-1] >= 45.0

        # Live file_progress advances both chunk and overall progress smoothly
        requests.post(
            f"{base}/status",
            headers=hdrs,
            json={"event": "file_progress", "filename": c2.name, "index": 1, "total": 1, "percent": 50},
            timeout=5,
        )
        assert per_chunk[-1] == (c2.name, 50.0)
        assert 70.0 <= overall[-1] <= 80.0
    finally:
        server.stop()


@pytest.mark.skipif(_NODE is None, reason="Node.js is not installed")
def test_js_paste_script_creates_forum_post_and_uploads_inside_thread(tmp_path: Path) -> None:
    manifest, manifest_path = _create_sample_staging(tmp_path)
    server = LocalUploadServer(manifest, manifest_path, skip_uploaded=False)
    server.start()
    try:
        js_file = tmp_path / "paste_forum.js"
        js_file.write_text(server.build_paste_script(delay_ms=50), encoding="utf-8")

        proc = subprocess.run(
            [_NODE, str(_JS_HARNESS), str(js_file), "forum_post"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"Node harness failed: {proc.stderr}\n{proc.stdout}"
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["ok"] is True
        assert out["forumTitle"] == "source.bin"
        assert len(out["uploadTimings"]) == 3
        assert server.done_event.wait(timeout=2)
        assert server.error_message is None
    finally:
        server.stop()


def test_build_forum_post_body_public_vs_private(tmp_path: Path) -> None:
    from disbott.uploader import build_forum_post_body

    manifest, _ = _create_sample_staging(tmp_path)
    pub_body = build_forum_post_body(manifest)
    assert "Source Name: source.bin" in pub_body
    # The source hash is not posted publicly any more (audit L1): it lets anyone confirm a guess of the content.
    assert "Source SHA-256:" not in pub_body
    if manifest.original_sha256:
        assert manifest.original_sha256 not in pub_body
    assert "Source Type: Single File" in pub_body

    manifest.private_title = True
    manifest.is_directory = True
    priv_body = build_forum_post_body(manifest)
    assert "Source Name:" not in priv_body
    assert "Source SHA-256:" not in priv_body
    assert "source.bin" not in priv_body
    assert "Source Type: Folder" in priv_body
    assert "Total Chunks: 2" in priv_body


def test_local_upload_server_range_and_normalized_manifest_skip(tmp_path: Path) -> None:
    job_dir = tmp_path / "staging" / "Pentum_(Test)"
    job_dir.mkdir(parents=True)
    c1 = job_dir / "Pentum_(Test).7z.001"
    c2 = job_dir / "Pentum_(Test).7z.002"
    c1.write_bytes(b"0123456789ABCDEF")
    c2.write_bytes(b"chunk-two-payload")
    manifest = StagingManifest(
        archive_name="Pentum_(Test)",
        archive_filename="Pentum_(Test).7z",
        original_name="Pentum (Test)",
        original_size=33,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=2,
        bitwarden_item_name="Pentum_(Test).7z",
        bitwarden_item_id="bw-p1",
        staging_dir=str(job_dir),
        chunks=[
            StagingChunk(index=1, filename="Pentum_(Test).7z.001", size=16, sha256="a" * 64),
            StagingChunk(index=2, filename="Pentum_(Test).7z.002", size=17, sha256="b" * 64),
        ],
    )
    mp = job_dir / "Pentum_(Test).staging.json"
    manifest.save(mp)

    bot_data = tmp_path / "bot_data"
    store = ArchiveTrackerStore(bot_data / "tracker_state.json")
    store.register_staging_manifest(manifest, guild_id="111", channel_id="222")
    store.record_uploaded_attachment(
        filename="Pentum_Test.7z.001",
        size=16,
        message_id="msg-1",
        channel_id="222",
        guild_id="111",
        attachment_url="https://cdn.example/1",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )

    server = LocalUploadServer(
        manifest,
        mp,
        bot_data_dir=bot_data,
        skip_uploaded=True,
        staging_live_override=False,
    )
    port = server.start()
    try:
        base = f"http://127.0.0.1:{port}"
        hdrs = {"Origin": "https://discord.com", "X-Disbott-Token": server.token}
        opt = requests.options(f"{base}/files/Pentum_(Test).7z.002", headers=hdrs, timeout=5)
        assert opt.status_code == 204
        assert "Range" in opt.headers.get("Access-Control-Allow-Headers", "")

        m_res = requests.get(f"{base}/manifest", headers=hdrs, timeout=5).json()
        assert m_res["thread_id"] == "222"
        assert [(f["name"], f["already_uploaded"]) for f in m_res["files"]] == [
            ("Pentum_(Test).staging.json", False),
            ("Pentum_(Test).7z.001", True),
            ("Pentum_(Test).7z.002", False),
        ]

        part = requests.get(
            f"{base}/files/Pentum_(Test).7z.001",
            headers={**hdrs, "Range": "bytes=4-9"},
            timeout=5,
        )
        assert part.status_code == 206
        assert part.content == b"456789"
        assert part.headers.get("Content-Range") == "bytes 4-9/16"
        assert part.headers.get("Connection", "").lower() == "close"

        bad_range = requests.get(
            f"{base}/files/Pentum_(Test).7z.001",
            headers={**hdrs, "Range": "bytes=100-200"},
            timeout=5,
        )
        assert bad_range.status_code == 416
    finally:
        server.stop()


@pytest.mark.skipif(_NODE is None, reason="Node.js is not installed")
@pytest.mark.parametrize("dom_mode", ["keypress_submit", "ctrl_enter_submit", "forum_split_view"])
def test_js_paste_script_submits_via_keypress_and_ctrl_enter_fallback(tmp_path: Path, dom_mode: str) -> None:
    manifest, manifest_path = _create_sample_staging(tmp_path)
    server = LocalUploadServer(manifest, manifest_path, skip_uploaded=False)
    server.start()
    try:
        js_file = tmp_path / f"paste_{dom_mode}.js"
        js_file.write_text(server.build_paste_script(delay_ms=50), encoding="utf-8")

        proc = subprocess.run(
            [_NODE, str(_JS_HARNESS), str(js_file), dom_mode],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"Node harness ({dom_mode}) failed: {proc.stderr}\n{proc.stdout}"
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["ok"] is True
        assert len(out["uploadTimings"]) == 3
        assert server.done_event.wait(timeout=2)
        assert server.error_message is None
    finally:
        server.stop()


def test_build_forum_post_body_public_vs_private(tmp_path: Path) -> None:
    from disbott.uploader import build_forum_post_body

    manifest, _ = _create_sample_staging(tmp_path)
    pub_body = build_forum_post_body(manifest)
    assert "Source Name: source.bin" in pub_body
    # The source hash is not posted publicly any more (audit L1): it lets anyone confirm a guess of the content.
    assert "Source SHA-256:" not in pub_body
    if manifest.original_sha256:
        assert manifest.original_sha256 not in pub_body
    assert "Source Type: Single File" in pub_body

    manifest.private_title = True
    manifest.is_directory = True
    priv_body = build_forum_post_body(manifest)
    assert "Source Name:" not in priv_body
    assert "Source SHA-256:" not in priv_body
    assert "source.bin" not in priv_body
    assert "Source Type: Folder" in priv_body
    assert "Total Chunks: 2" in priv_body


def test_local_upload_server_range_and_normalized_manifest_skip(tmp_path: Path) -> None:
    job_dir = tmp_path / "staging" / "Pentum_(Test)"
    job_dir.mkdir(parents=True)
    c1 = job_dir / "Pentum_(Test).7z.001"
    c2 = job_dir / "Pentum_(Test).7z.002"
    c1.write_bytes(b"0123456789ABCDEF")
    c2.write_bytes(b"chunk-two-payload")
    manifest = StagingManifest(
        archive_name="Pentum_(Test)",
        archive_filename="Pentum_(Test).7z",
        original_name="Pentum (Test)",
        original_size=33,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=2,
        bitwarden_item_name="Pentum_(Test).7z",
        bitwarden_item_id="bw-p1",
        staging_dir=str(job_dir),
        chunks=[
            StagingChunk(index=1, filename="Pentum_(Test).7z.001", size=16, sha256="a" * 64),
            StagingChunk(index=2, filename="Pentum_(Test).7z.002", size=17, sha256="b" * 64),
        ],
    )
    mp = job_dir / "Pentum_(Test).staging.json"
    manifest.save(mp)

    bot_data = tmp_path / "bot_data"
    store = ArchiveTrackerStore(bot_data / "tracker_state.json")
    store.register_staging_manifest(manifest, guild_id="111", channel_id="222")
    store.record_uploaded_attachment(
        filename="Pentum_Test.7z.001",
        size=16,
        message_id="msg-1",
        channel_id="222",
        guild_id="111",
        attachment_url="https://cdn.example/1",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )

    server = LocalUploadServer(
        manifest,
        mp,
        bot_data_dir=bot_data,
        skip_uploaded=True,
        staging_live_override=False,
    )
    port = server.start()
    try:
        base = f"http://127.0.0.1:{port}"
        hdrs = {"Origin": "https://discord.com", "X-Disbott-Token": server.token}
        opt = requests.options(f"{base}/files/Pentum_(Test).7z.002", headers=hdrs, timeout=5)
        assert opt.status_code == 204
        assert "Range" in opt.headers.get("Access-Control-Allow-Headers", "")

        m_res = requests.get(f"{base}/manifest", headers=hdrs, timeout=5).json()
        assert m_res["thread_id"] == "222"
        assert [(f["name"], f["already_uploaded"]) for f in m_res["files"]] == [
            ("Pentum_(Test).staging.json", False),
            ("Pentum_(Test).7z.001", True),
            ("Pentum_(Test).7z.002", False),
        ]

        part = requests.get(
            f"{base}/files/Pentum_(Test).7z.001",
            headers={**hdrs, "Range": "bytes=4-9"},
            timeout=5,
        )
        assert part.status_code == 206
        assert part.content == b"456789"
        assert part.headers.get("Content-Range") == "bytes 4-9/16"
        assert part.headers.get("Connection", "").lower() == "close"

        bad_range = requests.get(
            f"{base}/files/Pentum_(Test).7z.001",
            headers={**hdrs, "Range": "bytes=100-200"},
            timeout=5,
        )
        assert bad_range.status_code == 416
    finally:
        server.stop()



@pytest.mark.skipif(_NODE is None, reason="Node.js is not installed")
def test_js_paste_script_waits_for_resumed_thread_composer_in_split_view(tmp_path: Path) -> None:
    manifest, manifest_path = _create_sample_staging(tmp_path)
    bot_data = tmp_path / "bot_data"
    store = ArchiveTrackerStore(bot_data / "tracker_state.json")
    store.register_staging_manifest(manifest, guild_id="1", channel_id="2")
    store.record_uploaded_attachment(
        filename="demo.7z.001",
        size=manifest.chunks[0].size,
        message_id="msg-1",
        channel_id="2",
        guild_id="1",
        attachment_url="https://cdn.example/1",
        author_id=TRUSTED_ID,
        trusted_ids={TRUSTED_ID},
    )

    server = LocalUploadServer(manifest, manifest_path, bot_data_dir=bot_data, skip_uploaded=True)
    server.start()
    try:
        js_file = tmp_path / "paste_resume.js"
        js_file.write_text(server.build_paste_script(delay_ms=50), encoding="utf-8")

        proc = subprocess.run(
            [_NODE, str(_JS_HARNESS), str(js_file), "thread_resume_split_view"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"Node harness failed: {proc.stderr}\n{proc.stdout}"
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["ok"] is True
        assert [t["fname"] for t in out["uploadTimings"]] == ["demo.7z.002"]
        assert server.done_event.wait(timeout=2)
        assert server.error_message is None
    finally:
        server.stop()


def test_paste_script_lives_in_plain_js_file_with_single_pass_placeholders() -> None:
    """The script is plain JS (no f-string brace doubling); injected values are JSON and never re-scanned."""
    from disbott.uploader import _PASTE_SCRIPT_PATH, _PASTE_SCRIPT_PLACEHOLDERS, _load_paste_script_template

    template = _load_paste_script_template()
    assert _PASTE_SCRIPT_PATH.name == "uploader.js"
    assert "{{" not in template.split("\n", 6)[5]  # f-string escaping is gone from the JS source
    for placeholder in _PASTE_SCRIPT_PLACEHOLDERS:
        assert template.count(placeholder) == 1

    tricky = '__DISBOTT_DELAY_MS__"</script>\\'
    script = generate_discord_paste_script(port=8080, token=tricky, delay_ms=750, skip_uploaded=False)
    assert "__DISBOTT_" not in script.replace(json.dumps(tricky), "")
    assert f"const TOKEN = {json.dumps(tricky)};" in script
    assert 'const BASE = "http://127.0.0.1:8080";' in script
    assert "const DELAY_MS = 750;" in script
    assert "const SKIP_UPLOADED = false;" in script
    assert script.startswith("(async () => {") and script.endswith("})();")
