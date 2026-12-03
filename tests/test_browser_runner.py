"""Unit tests for agent-free Playwright BrowserUploadRunner with mocked Playwright."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from disbott.bot.tracker import ArchiveTrackerStore
from disbott.browser_runner import BrowserUploadRunner, _detect_resume_thread_url, _verify_page_origin
from disbott.exceptions import BrowserUploadError, DiscordAPIError
from disbott.models import StagingChunk, StagingManifest
from disbott.uploader import LocalUploadServer


class _FakePage:
    def __init__(self, states: list[dict[str, Any]], *, url: str = "https://discord.com/channels/111/222") -> None:
        self._states = list(states)
        self.url = url
        self.goto_calls: list[str] = []
        self.evaluated: list[str] = []

    def goto(self, url: str, **_kwargs: Any) -> None:
        self.goto_calls.append(url)
        self.url = url

    def evaluate(self, script: str, arg: Any = None) -> Any:
        self.evaluated.append(script)
        if "window.location.href" in script:
            if len(self._states) > 1:
                return self._states.pop(0)
            return self._states[0]
        if arg is not None:
            self.evaluated.append(str(arg))
        return None

    def wait_for_timeout(self, _ms: int) -> None:
        return None


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self.pages = [page]
        self.closed = False

    def on(self, _event: str, _handler: Any) -> None:
        return None

    def new_page(self) -> _FakePage:
        return self.pages[0]

    def close(self) -> None:
        self.closed = True


class _FakePlaywrightCM:
    def __init__(self, context: _FakeContext) -> None:
        self.context = context
        self.launch_kwargs: dict[str, Any] = {}
        self.chromium = self

    def __enter__(self) -> "_FakePlaywrightCM":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def launch_persistent_context(self, **kwargs: Any) -> _FakeContext:
        self.launch_kwargs = kwargs
        return self.context


def test_browser_runner_login_pause_and_resume(tmp_path: Path) -> None:
    page = _FakePage(
        [
            {"status": "login_required", "href": "https://discord.com/login"},
            {"status": "ready", "href": "https://discord.com/channels/111/222"},
        ]
    )
    ctx = _FakeContext(page)
    pw_cm = _FakePlaywrightCM(ctx)
    prompts: list[str] = []

    runner = BrowserUploadRunner(tmp_path / "profile", playwright_factory=lambda: pw_cm)
    ok = runner.verify_discord_session(
        "https://discord.com/channels/111/222",
        login_prompt_cb=lambda msg: (prompts.append(msg) or True),
    )
    assert ok is True
    assert len(prompts) == 1
    assert pw_cm.launch_kwargs["headless"] is False
    assert pw_cm.launch_kwargs["permissions"] == []
    assert ctx.closed is True


def test_browser_runner_rejects_untrusted_urls_and_origins(tmp_path: Path) -> None:
    runner = BrowserUploadRunner(tmp_path / "profile")
    with pytest.raises(DiscordAPIError):
        runner.verify_discord_session("https://evil.example/channels/1/2")
    with pytest.raises(BrowserUploadError):
        _verify_page_origin("https://evil.example/channels/1/2")


def test_browser_runner_resumes_existing_forum_thread_and_injects_script(tmp_path: Path) -> None:
    job_dir = tmp_path / "staging" / "demo"
    job_dir.mkdir(parents=True)
    c1 = job_dir / "demo.7z.001"
    c1.write_bytes(b"chunk1")
    mp = job_dir / "demo.staging.json"
    manifest = StagingManifest(
        archive_name="demo",
        archive_filename="demo.7z",
        original_name="demo.bin",
        original_size=6,
        original_sha256=None,
        is_directory=False,
        chunk_size_mb=950,
        total_chunks=1,
        bitwarden_item_name="demo.7z",
        bitwarden_item_id="bw-1",
        staging_dir=".",
        chunks=[StagingChunk(1, "demo.7z.001", 6, "a" * 64)],
    )
    manifest.save(mp)

    bot_data = tmp_path / "bot_data"
    store = ArchiveTrackerStore(bot_data / "tracker_state.json")
    store.register_staging_manifest(manifest, guild_id="1100000000000000001", channel_id="1200000000000000003")

    server = LocalUploadServer(manifest, mp, bot_data_dir=bot_data, skip_uploaded=True)
    server.start()
    try:
        resume_url = _detect_resume_thread_url(
            server, "https://discord.com/channels/1100000000000000001/1200000000000000002"
        )
        assert resume_url == "https://discord.com/channels/1100000000000000001/1200000000000000003"

        page = _FakePage([{"status": "ready", "href": resume_url}])
        ctx = _FakeContext(page)
        pw_cm = _FakePlaywrightCM(ctx)
        runner = BrowserUploadRunner(tmp_path / "profile", playwright_factory=lambda: pw_cm)
        server.done_event.set()
        runner.run_upload(
            server,
            "https://discord.com/channels/1100000000000000001/1200000000000000002",
        )
        assert page.goto_calls[0] == resume_url
        assert any("ClipboardEvent" in item for item in page.evaluated)
    finally:
        server.stop()


def test_browser_runner_open_interactive_session_closes_cleanly(tmp_path: Path) -> None:
    url = "https://discord.com/channels/1100000000000000001/1200000000000000002"
    page = _FakePage([{"status": "ready", "href": url}])
    page.is_closed = lambda: True  # Simulate user closing the window immediately
    ctx = _FakeContext(page)
    pw_cm = _FakePlaywrightCM(ctx)
    runner = BrowserUploadRunner(tmp_path / "profile", playwright_factory=lambda: pw_cm)
    runner.open_interactive_session(url)
    assert page.goto_calls == [url]
    assert runner.is_running is False
