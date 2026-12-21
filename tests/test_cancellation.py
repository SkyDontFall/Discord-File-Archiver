"""Cancel support for long jobs: 7-Zip kill, staging rollback, resumable downloads, bridge + CLI wiring."""

from __future__ import annotations

from pathlib import Path
import sys
import threading
import time
from typing import Any

import pytest

from disbott.config import AppConfig
from disbott.exceptions import OperationCancelledError, raise_if_cancelled
from disbott.sevenzip import SevenZipClient
from disbott.staging import prepare_and_stage


class _Bw:
    """Minimal in-memory Bitwarden double that records rollbacks."""

    def __init__(self) -> None:
        self.created: list[str] = []
        self.deleted: list[str] = []
        self.session_key = "sess"

    def ensure_unlocked(self) -> None:
        return None

    def archive_item_exists(self, _name: str) -> bool:
        return False

    def generate_password(self, length: int = 32) -> str:
        return "Pw!" + "x" * (length - 3)

    def create_archive_item(self, archive_filename: str, password: str, notes: str, *, item_name: str | None = None) -> dict[str, Any]:
        item_id = f"bw-{len(self.created) + 1}"
        self.created.append(item_id)
        return {"id": item_id}

    def update_item_notes(self, item_id: str, notes: str) -> dict[str, Any]:
        return {"id": item_id}

    def delete_item(self, item_id: str) -> None:
        self.deleted.append(item_id)


def test_raise_if_cancelled_is_noop_without_event() -> None:
    raise_if_cancelled(None)
    ev = threading.Event()
    raise_if_cancelled(ev)
    ev.set()
    with pytest.raises(OperationCancelledError) as info:
        raise_if_cancelled(ev, "Thing")
    assert info.value.code == "ERR_CANCELLED"
    assert info.value.retryable is False


def test_cancel_kills_running_7zip_process_promptly(tmp_path: Path) -> None:
    """The watcher must terminate the child (no orphaned 7z.exe) and raise instead of returning an exit code."""
    client = SevenZipClient(Path(sys.executable))
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(OperationCancelledError):
        client._run_with_stdin_password(
            [sys.executable, "-c", "import sys, time; sys.stdin.readline(); time.sleep(60)"],
            password="pw",
            cancel_event=cancel,
        )
    assert time.monotonic() - started < 10


def test_7zip_runner_refuses_to_start_when_already_cancelled(tmp_path: Path) -> None:
    client = SevenZipClient(Path(sys.executable))
    cancel = threading.Event()
    cancel.set()
    marker = tmp_path / "ran.txt"
    with pytest.raises(OperationCancelledError):
        client._run_with_stdin_password(
            [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"],
            password="pw",
            cancel_event=cancel,
        )
    assert not marker.exists()


def _stage_with(tmp_path: Path, sz: Any, cancel: threading.Event) -> tuple[_Bw, Path]:
    cfg = AppConfig(base_dir=tmp_path, private_title_mode=False)
    src = tmp_path / "Report.txt"
    src.write_bytes(b"payload" * 100)
    bw = _Bw()
    with pytest.raises(OperationCancelledError):
        prepare_and_stage(src, cfg, bw_client=bw, sz_client=sz, volume_spec="800b", cancel_event=cancel)  # type: ignore[arg-type]
    return bw, cfg.resolved_staging_dir()


def test_cancel_during_7zip_rolls_back_without_retrying(tmp_path: Path) -> None:
    cancel = threading.Event()
    calls = {"create": 0}

    class _Sz:
        def create_split_archive(self, *, archive_base_path: Path, cancel_event: threading.Event | None = None, **_kw: Any) -> list[Path]:
            calls["create"] += 1
            archive_base_path.parent.mkdir(parents=True, exist_ok=True)
            Path(f"{archive_base_path}.001").write_bytes(b"partial")
            cancel.set()  # user clicks Cancel while 7-Zip is writing volumes
            raise_if_cancelled(cancel_event, "7-Zip")
            return []

        def test_archive(self, *_a: Any, **_kw: Any) -> None:
            raise AssertionError("must not verify after cancel")

    bw, staging_root = _stage_with(tmp_path, _Sz(), cancel)
    assert calls["create"] == 1, "a cancelled job must not be retried"
    assert bw.created == ["bw-1"] and bw.deleted == ["bw-1"], "Bitwarden entry must be rolled back"
    assert not any(staging_root.glob("*/*.7z.*")), "partial volumes must be removed"


def test_cancel_during_chunk_hashing_also_rolls_back(tmp_path: Path) -> None:
    """Chunk hashing used to run outside the rollback block, leaving volumes + Bitwarden entry behind."""
    cancel = threading.Event()

    class _Sz:
        def create_split_archive(self, *, archive_base_path: Path, **_kw: Any) -> list[Path]:
            archive_base_path.parent.mkdir(parents=True, exist_ok=True)
            vol = Path(f"{archive_base_path}.001")
            vol.write_bytes(b"encrypted")
            return [vol]

        def test_archive(self, *_a: Any, **_kw: Any) -> None:
            cancel.set()  # cancel lands just as verification finishes, before hashing

    bw, staging_root = _stage_with(tmp_path, _Sz(), cancel)
    assert bw.deleted == ["bw-1"]
    assert not any(staging_root.glob("*/*.7z.*"))
    assert not any(staging_root.glob("*/*.staging.json"))


def test_cancelled_download_keeps_part_file_and_skips_network(tmp_path: Path) -> None:
    from disbott.downloader import download_chunk_with_resume

    dest = tmp_path / "chunks" / "A.7z.001"
    dest.parent.mkdir(parents=True)
    part = dest.with_suffix(dest.suffix + ".part")
    part.write_bytes(b"half")
    cancel = threading.Event()
    cancel.set()

    def _url() -> str:
        raise AssertionError("no network request after cancel")

    with pytest.raises(OperationCancelledError):
        download_chunk_with_resume(_url, dest, expected_size=8, cancel_event=cancel)
    assert part.read_bytes() == b"half", "partial download must stay for Range resume"


# ---------------------------------------------------------------- web bridge


class _ReadyBw:
    session_key = "sess"

    def __init__(self, *_a: Any, **_kw: Any) -> None: ...

    def status(self) -> Any:
        from disbott.bitwarden import BitwardenStatus

        return BitwardenStatus(status="unlocked")


def _bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[dict[str, Any]]]:
    from disbott import web_api

    monkeypatch.setattr(web_api, "BitwardenClient", _ReadyBw)
    events: list[dict[str, Any]] = []

    class _Dialogs:
        file: str | None = None

        def pick_file(self, *_a: Any, **_k: Any) -> str | None:
            return self.file

        def pick_folder(self, *_a: Any) -> str | None:
            return None

        def pick_folders(self, *_a: Any) -> list[str]:
            return []

    dialogs = _Dialogs()
    api = web_api.DisbottWebApi(tmp_path, emit=events.append, dialogs=dialogs, open_path=lambda _p: None, start_security_thread=False)
    assert api.auth_submit("Cancel!Bridge2026", "Cancel!Bridge2026", 15)["ok"]
    src = tmp_path / "doc.txt"
    src.write_text("hello")
    dialogs.file = str(src)
    api.pick_source("file")
    return api, events


def _wait(pred: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.02)


def test_bridge_cancel_staging_returns_to_source_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from disbott import web_api

    started = threading.Event()

    def _fake_stage(*_a: Any, cancel_event: threading.Event | None = None, **_k: Any) -> Any:
        assert cancel_event is not None
        started.set()
        cancel_event.wait(5)
        raise_if_cancelled(cancel_event, "Staging")
        raise AssertionError("cancel_event was never set")

    monkeypatch.setattr(web_api, "prepare_and_stage", _fake_stage)
    api, events = _bridge(tmp_path, monkeypatch)

    assert api.cancel_staging()["ok"] is False, "nothing to cancel yet"
    assert api.start_staging()["ok"]
    assert started.wait(5)
    assert api.get_state()["backup"]["canCancelStaging"] is True
    assert api.cancel_staging()["ok"]
    _wait(lambda: any(e.get("type") == "toast" and e["title"] == "Staging cancelled" for e in events))
    backup = api.get_state()["backup"]
    assert backup["step"] == "source"
    assert backup["busy"] is False and backup["canCancelStaging"] is False
    toasts = [e for e in events if e.get("type") == "toast"]
    assert any(t["title"] == "Staging cancelled" and t["level"] == "info" for t in toasts)
    assert not any(t["level"] == "error" for t in toasts), "cancel is not an error"


def test_bridge_cancel_restore_and_close_cancels_running_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from disbott import web_api

    started = threading.Event()
    seen: dict[str, threading.Event] = {}

    def _fake_restore(*_a: Any, cancel_event: threading.Event | None = None, **_k: Any) -> Path:
        assert cancel_event is not None
        seen["ev"] = cancel_event
        started.set()
        cancel_event.wait(5)
        raise_if_cancelled(cancel_event, "Restore")
        return tmp_path

    monkeypatch.setattr(web_api, "retrieve_and_restore", _fake_restore)
    api, events = _bridge(tmp_path, monkeypatch)
    idx = tmp_path / "A.index.json"
    idx.write_text("{}")
    api._index_path = idx

    assert api.cancel_restore()["ok"] is False
    assert api.start_restore()["ok"]
    assert started.wait(5)
    assert api.cancel_restore()["ok"]
    _wait(lambda: any(e.get("type") == "toast" and e["title"] == "Restore cancelled" for e in events))
    restore = api.get_state()["restore"]
    assert restore["busy"] is False and restore["phase"] == "idle" and restore["cancelling"] is False

    # Closing the window mid-restore must cancel (and wait for) the job so 7z.exe is not orphaned.
    started.clear()
    assert api.start_restore()["ok"]
    assert started.wait(5)
    api._on_closing()
    assert seen["ev"].is_set()
    assert api._restore_thread is not None and not api._restore_thread.is_alive()


# ---------------------------------------------------------------- CLI


def test_cli_ctrl_c_sets_cancel_event_and_waits_for_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    from disbott import cli

    cleaned = threading.Event()

    def _job(cancel_event: threading.Event) -> str:
        cancel_event.wait(5)
        cleaned.set()  # rollback runs before the CLI returns
        raise_if_cancelled(cancel_event, "Staging")
        return "never"

    real_join = threading.Thread.join
    calls = {"n": 0}

    def _join(self: threading.Thread, timeout: float | None = None) -> None:
        if self.name == "disbott-cli-job" and calls["n"] == 0:
            calls["n"] += 1
            raise KeyboardInterrupt  # simulate Ctrl+C on the main thread
        real_join(self, timeout)

    monkeypatch.setattr(threading.Thread, "join", _join)
    with pytest.raises(OperationCancelledError):
        cli._run_cancellable(_job)
    assert cleaned.is_set()
