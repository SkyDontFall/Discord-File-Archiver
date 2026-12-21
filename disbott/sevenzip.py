"""7-Zip subprocess wrapper with stdin password handling, progress parsing, and error mapping."""

from __future__ import annotations

import logging
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import subprocess
import threading
from typing import Callable, Sequence

from .exceptions import (
    ArchiveIntegrityError,
    MissingDependencyError,
    OperationCancelledError,
    SevenZipError,
    raise_if_cancelled,
)
from .logging_utils import scrub_text

_LOG = logging.getLogger("disbott.sevenzip")
_PROGRESS_RE = re.compile(r"(?:^|[\r\n])\s*(\d{1,3})%")
_VOLUME_SPEC_RE = re.compile(r"^[1-9]\d*[bkmgBKMG]?$")


def _sanitized_child_env() -> dict[str, str]:
    """Return environment copy stripped of sensitive vault/app tokens for child processes like 7z."""
    env = os.environ.copy()
    for key in ("BW_SESSION", "BW_MASTER_PASS", "BW_PASSWORD", "DISBOTT_BOT_TOKEN"):
        env.pop(key, None)
    return env


def _safe_cli_path(path: Path) -> str:
    resolved = str(path.resolve())
    if resolved.startswith(("-", "@")):
        raise SevenZipError(
            f"Refusing unsafe path argument starting with '-' or '@': {resolved}",
            code="ERR_UNSAFE_PATH",
        )
    return resolved


def _validate_stdin_password(password: str) -> None:
    if not password:
        raise SevenZipError("Encryption password cannot be empty.", code="ERR_EMPTY_PASSWORD")
    if "\n" in password or "\r" in password:
        raise SevenZipError(
            "Password must not contain newline characters.",
            code="ERR_INVALID_PASSWORD",
        )

_EXIT_CODE_HINTS: dict[int, tuple[str, str, bool]] = {
    1: (
        "7-Zip completed with non-fatal warnings (for example, locked files could not be read).",
        "Close applications holding locks on source files and verify the staging archive before uploading.",
        False,
    ),
    2: (
        "7-Zip encountered a fatal error (corrupted archive, wrong password, or disk I/O failure).",
        "Verify source file readability, destination disk health, and decryption password.",
        False,
    ),
    7: (
        "7-Zip rejected the command-line arguments.",
        "Check archive names and paths for invalid characters.",
        False,
    ),
    8: (
        "7-Zip ran out of memory during compression or extraction.",
        "Close memory-intensive applications or lower compression level in Settings.",
        True,
    ),
    255: (
        "7-Zip process was stopped by the user or terminated externally.",
        "Re-run the operation when ready.",
        False,
    ),
}


def find_split_volumes(archive_base_path: Path) -> list[Path]:
    """Return sorted split archive volumes matching '<archive_base_path>.NNN'."""
    parent = archive_base_path.parent
    prefix = archive_base_path.name + "."
    volumes: list[tuple[int, Path]] = []
    if not parent.exists():
        return []
    for entry in parent.iterdir():
        if entry.is_file() and entry.name.startswith(prefix):
            suffix = entry.name[len(prefix) :]
            if suffix.isdigit():
                volumes.append((int(suffix), entry))
    volumes.sort(key=lambda item: item[0])
    return [item[1] for item in volumes]


def _is_link_or_reparse_point(path: Path) -> bool:
    """True for symlinks and, on Windows, any reparse point (junctions, mount points, symlinks)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _reject_links_and_reparse_points(root: Path) -> None:
    """Post-extraction guard (audit L4): no symlink, junction or other reparse point may survive.

    ``is_symlink()`` alone misses NTFS junctions, which can point anywhere on disk. The walk never
    follows links, so nothing outside ``root`` is touched.
    """
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in list(dirnames) + list(filenames):
            entry = Path(dirpath) / name
            if _is_link_or_reparse_point(entry):
                try:
                    if entry.is_dir() and not entry.is_symlink():
                        os.rmdir(entry)  # removes the junction itself, never its target
                    else:
                        entry.unlink(missing_ok=True)
                except OSError:
                    pass
                raise SevenZipError(
                    f"Blocked a link or junction in the extracted files: {entry.name}",
                    code="ERR_UNSAFE_SYMLINK",
                    remediation="Inspect the archive contents manually in 7-Zip before extracting.",
                )


class SevenZipClient:
    """Wrapper around 7z.exe using stdin piping to keep secrets off CLI arguments."""

    def __init__(self, exe_path: Path | None) -> None:
        if exe_path is None or not exe_path.is_file():
            raise MissingDependencyError(
                "7-Zip executable (7z.exe) was not found.",
                remediation="Install 7-Zip (https://www.7-zip.org/) or set its path in Settings.",
            )
        self.exe_path = exe_path

    def get_version(self) -> str:
        """Return the 7-Zip banner line (version string)."""
        res = subprocess.run(
            [str(self.exe_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        for line in res.stdout.splitlines():
            stripped = line.strip()
            if stripped:
                return stripped
        return "7-Zip (unknown version)"

    def create_split_archive(
        self,
        source_path: Path | Sequence[Path],
        archive_base_path: Path,
        password: str,
        *,
        volume_size_mb: int = 990,
        compression_level: int = 5,
        volume_spec: str | None = None,
        progress_cb: Callable[[int], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[Path]:
        """Encrypt and split source_path (or multiple paths) into encrypted .7z.NNN volumes in staging."""
        sources = [source_path] if isinstance(source_path, Path) else list(source_path)
        if not sources:
            raise SevenZipError(
                "No source paths provided.",
                code="ERR_SOURCE_MISSING",
                remediation="Select an existing file or folder before starting encryption.",
            )
        for src in sources:
            if not src.exists():
                raise SevenZipError(
                    f"Source path does not exist: {src}",
                    code="ERR_SOURCE_MISSING",
                    remediation="Select an existing file or folder before starting encryption.",
                )
        _validate_stdin_password(password)
        if not (0 <= int(compression_level) <= 9):
            raise SevenZipError(
                f"Invalid compression level: {compression_level} (must be 0-9).",
                code="ERR_INVALID_ARGS",
            )

        archive_base_path.parent.mkdir(parents=True, exist_ok=True)
        for existing in find_split_volumes(archive_base_path):
            existing.unlink(missing_ok=True)

        vol_arg = volume_spec or f"{volume_size_mb}m"
        if not _VOLUME_SPEC_RE.match(vol_arg):
            raise SevenZipError(
                f"Invalid 7-Zip volume size specification: '{vol_arg}'",
                code="ERR_INVALID_ARGS",
            )
        cmd = [
            str(self.exe_path),
            "a",
            "-t7z",
            f"-mx={int(compression_level)}",
            "-mhe=on",
            "-bsp1",
            f"-v{vol_arg}",
            "-p",  # Bare -p prompts once on stdin for archive creation
            _safe_cli_path(archive_base_path),
            *(_safe_cli_path(src) for src in sources),
        ]

        _LOG.info(
            "Creating split encrypted archive %s from %s (volume=%s, mx=%d)",
            archive_base_path,
            source_path,
            vol_arg,
            compression_level,
        )
        code, _stdout, stderr = self._run_with_stdin_password(
            cmd, password=password, progress_cb=progress_cb, cancel_event=cancel_event
        )
        if code != 0:
            raise self._map_exit_error("Archive creation", code, stderr)

        volumes = find_split_volumes(archive_base_path)
        if not volumes:
            single = archive_base_path
            if single.is_file():
                # Extremely small test edge case if -v was larger than output, rename to .001 only if missing
                raise SevenZipError(
                    "7-Zip succeeded but produced no split volume files.",
                    code="ERR_NO_VOLUMES",
                )
            raise SevenZipError(
                f"No split volumes found at {archive_base_path}.*",
                code="ERR_NO_VOLUMES",
            )
        return volumes

    def test_archive(
        self,
        first_volume_path: Path,
        password: str,
        *,
        progress_cb: Callable[[int], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Verify integrity and decryptability of a split 7z archive via 7z t."""
        if not first_volume_path.is_file():
            raise ArchiveIntegrityError(
                f"First archive volume is missing: {first_volume_path}",
                remediation="Ensure .7z.001 and all subsequent volumes are present in the folder.",
            )

        _validate_stdin_password(password)
        # Note: For 't' and 'x', omitting -p causes 7z.exe to read the password from stdin.
        cmd = [
            str(self.exe_path),
            "t",
            "-bsp1",
            _safe_cli_path(first_volume_path),
        ]
        _LOG.info("Testing archive integrity: %s", first_volume_path)
        code, _stdout, stderr = self._run_with_stdin_password(
            cmd, password=password, progress_cb=progress_cb, cancel_event=cancel_event
        )
        if code != 0:
            err = self._map_exit_error("Archive integrity test", code, stderr)
            raise ArchiveIntegrityError(
                err.message,
                exit_code=code,
                remediation=(
                    "Archive failed integrity verification or password did not match. "
                    "Verify all chunks are complete and undamaged."
                ),
                details=err.details,
            )

    def _inspect_archive_entries(
        self,
        first_volume_path: Path,
        password: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Inspect archive entries via '7z l -slt' before extraction to block symlinks and path traversal."""
        cmd = [
            str(self.exe_path),
            "l",
            "-slt",
            _safe_cli_path(first_volume_path),
        ]
        code, stdout_text, stderr_text = self._run_with_stdin_password(
            cmd, password=password, cancel_event=cancel_event
        )
        if code != 0:
            raise self._map_exit_error("Archive entry inspection", code, stderr_text)

        in_entries = False
        current: dict[str, str] = {}

        def _check_entry(entry: dict[str, str]) -> None:
            if not entry:
                return
            entry_path = entry.get("Path", "")
            if entry_path:
                norm = entry_path.replace("\\", "/")
                parts = [p for p in norm.split("/") if p]
                if (
                    norm.startswith("/")
                    or PureWindowsPath(entry_path).is_absolute()
                    or ".." in parts
                ):
                    raise SevenZipError(
                        f"Blocked unsafe archive member path before extraction: {entry_path}",
                        code="ERR_UNSAFE_PATH",
                        remediation="Inspect the archive contents manually before extracting.",
                    )
            attrs = entry.get("Attributes", "")
            mode = entry.get("Mode", "")
            if (
                "Symbolic Link" in entry
                or "Hard Link" in entry
                or "L" in attrs.split()[0:1]
                or mode.lower().startswith("l")
                or (attrs and "L" in attrs and not attrs.startswith("D"))
            ):
                raise SevenZipError(
                    f"Blocked unsafe symlink/link entry before extraction: {entry_path or '<unknown>'}",
                    code="ERR_UNSAFE_SYMLINK",
                    remediation="Inspect the archive contents manually in 7-Zip before extracting.",
                )

        for raw_line in stdout_text.splitlines():
            line = raw_line.rstrip("\r\n")
            if not in_entries:
                if line.strip() == "----------":
                    in_entries = True
                continue
            if not line.strip():
                _check_entry(current)
                current = {}
                continue
            if " = " in line:
                k, v = line.split(" = ", 1)
                current[k.strip()] = v.strip()
        _check_entry(current)

    def extract_archive(
        self,
        first_volume_path: Path,
        output_dir: Path,
        password: str,
        *,
        progress_cb: Callable[[int], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Extract and decrypt a split 7z archive into output_dir."""
        if not first_volume_path.is_file():
            raise SevenZipError(
                f"First archive volume is missing: {first_volume_path}",
                code="ERR_MISSING_VOLUME",
                remediation="Verify all downloaded .7z.NNN chunks are stored in the same restore directory.",
            )
        _validate_stdin_password(password)
        self._inspect_archive_entries(first_volume_path, password, cancel_event=cancel_event)
        output_dir.mkdir(parents=True, exist_ok=True)
        resolved_out = output_dir.resolve()
        cmd = [
            str(self.exe_path),
            "x",
            "-y",
            "-bsp1",
            f"-o{_safe_cli_path(resolved_out)}",
            _safe_cli_path(first_volume_path),
        ]
        _LOG.info("Extracting archive %s -> %s", first_volume_path, resolved_out)
        code, _stdout, stderr = self._run_with_stdin_password(
            cmd, password=password, progress_cb=progress_cb, cancel_event=cancel_event
        )
        if code != 0:
            raise self._map_exit_error("Archive extraction", code, stderr)

        _reject_links_and_reparse_points(resolved_out)

    def _run_with_stdin_password(
        self,
        cmd: list[str],
        *,
        password: str,
        progress_cb: Callable[[int], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[int, str, str]:
        """Run 7z with the password on stdin. Setting ``cancel_event`` kills the process and raises
        OperationCancelledError (never a retryable 7-Zip error, so callers roll back instead of retrying)."""
        raise_if_cancelled(cancel_event, "7-Zip")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_sanitized_child_env(),
            creationflags=creationflags,
        )
        assert proc.stdin is not None
        assert proc.stdout is not None
        assert proc.stderr is not None

        stderr_chunks: list[bytes] = []

        def _drain_stderr() -> None:
            while True:
                data = proc.stderr.read(4096)
                if not data:
                    break
                stderr_chunks.append(data)

        err_thread = threading.Thread(target=_drain_stderr, daemon=True)
        err_thread.start()

        proc_done = threading.Event()
        if cancel_event is not None:

            def _watch_cancel() -> None:
                while not proc_done.is_set():
                    if cancel_event.wait(0.2):
                        if proc.poll() is None:
                            _LOG.info("Cancel requested; terminating 7-Zip (pid=%s).", proc.pid)
                            try:
                                proc.kill()
                            except OSError:
                                pass
                        return

            threading.Thread(target=_watch_cancel, name="disbott-7z-cancel", daemon=True).start()

        try:
            proc.stdin.write((password + "\n").encode("utf-8"))
            proc.stdin.flush()
            proc.stdin.close()
        except BrokenPipeError:
            pass

        stdout_chunks: list[str] = []
        last_pct = -1
        buf = ""
        read_stdout = getattr(proc.stdout, "read1", proc.stdout.read)
        while True:
            raw = read_stdout(256)
            if not raw:
                break
            text = raw.decode("utf-8", errors="replace")
            stdout_chunks.append(text)
            buf = (buf + text)[-128:]
            if progress_cb is not None:
                matches = _PROGRESS_RE.findall(buf)
                if matches:
                    pct = min(100, max(0, int(matches[-1])))
                    if pct != last_pct:
                        last_pct = pct
                        progress_cb(pct)

        proc.wait()
        proc_done.set()
        err_thread.join(timeout=5)
        if cancel_event is not None and cancel_event.is_set():
            raise OperationCancelledError(
                "7-Zip was cancelled before it finished.",
                remediation="Start the job again when ready.",
            )
        stderr_text = scrub_text(b"".join(stderr_chunks).decode("utf-8", errors="replace").strip())
        stdout_text = scrub_text("".join(stdout_chunks))
        return proc.returncode, stdout_text, stderr_text

    def _map_exit_error(self, stage: str, code: int, stderr: str) -> SevenZipError:
        hint, remediation, retryable = _EXIT_CODE_HINTS.get(
            code,
            (
                f"7-Zip failed with unexpected exit code {code}.",
                "Inspect logs/error.log for detailed 7-Zip stderr output.",
                False,
            ),
        )
        detail_msg = f"{stage} failed (exit={code}): {hint}"
        if stderr:
            detail_msg += f" | 7z stderr: {stderr}"
        return SevenZipError(
            detail_msg,
            exit_code=code,
            remediation=remediation,
            retryable=retryable,
            details={"stage": stage},
        )
