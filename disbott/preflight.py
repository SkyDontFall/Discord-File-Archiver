"""Pre-flight validation gates for dependencies, disk space, Bitwarden, and Discord."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from pathlib import Path
import shutil

from .bitwarden import BitwardenClient
from .config import AppConfig
from .discord_api import DiscordRestClient
from .exceptions import DiskSpaceError, DisbottError
from .hashing import compute_directory_size, format_bytes
from .sevenzip import SevenZipClient


@dataclass
class CheckResult:
    """Single pre-flight health check status."""

    name: str
    passed: bool
    summary: str
    remediation: str = ""


def check_disk_space(target_dir: Path, required_bytes: int, safety_factor: float = 1.25) -> CheckResult:
    """Verify destination drive has sufficient free space before processing large files."""
    target_dir.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(target_dir)
    needed = int(required_bytes * safety_factor)
    if usage.free < needed:
        raise DiskSpaceError(
            (
                f"Insufficient disk space at {target_dir}: need at least {format_bytes(needed)} "
                f"(including {int((safety_factor - 1) * 100)}% headroom), "
                f"but only {format_bytes(usage.free)} is available."
            ),
            remediation="Free disk space or choose a Staging/Restore directory on a larger drive.",
            details={"required_bytes": needed, "available_bytes": usage.free},
        )
    return CheckResult(
        name="Disk Space",
        passed=True,
        summary=f"{format_bytes(usage.free)} available (need {format_bytes(needed)})",
    )


def run_preflight_checks(
    config: AppConfig,
    *,
    source_path: Path | None = None,
    dest_dir: Path | None = None,
    expected_bytes: int | None = None,
    require_bw_unlocked: bool = False,
    require_discord: bool = False,
    bw_client: BitwardenClient | None = None,
) -> list[CheckResult]:
    """Run all applicable pre-flight checks and return detailed status records."""
    results: list[CheckResult] = []

    # 1. 7-Zip
    try:
        sz = SevenZipClient(config.require_sevenzip())
        ver = sz.get_version()
        results.append(CheckResult("7-Zip CLI", True, f"{ver} ({sz.exe_path})"))
    except DisbottError as exc:
        results.append(CheckResult("7-Zip CLI", False, exc.message, exc.remediation))

    # 2. Bitwarden
    try:
        bw = bw_client or BitwardenClient(config.require_bitwarden(), verify=partial(config.ensure_program_allowed, "bitwarden"))
        st = bw.status()
        if require_bw_unlocked and st.status != "unlocked":
            results.append(
                CheckResult(
                    "Bitwarden CLI",
                    False,
                    f"Vault status is '{st.status}' ({bw.exe_path})",
                    "Run 'bw login' / 'bw unlock --raw' in your terminal and provide BW_SESSION in Settings or your environment.",
                )
            )
        else:
            user_info = f" ({st.user_email})" if st.user_email else ""
            results.append(
                CheckResult(
                    "Bitwarden CLI",
                    True,
                    f"Status: {st.status}{user_info} [{bw.exe_path}]",
                )
            )
    except DisbottError as exc:
        results.append(CheckResult("Bitwarden CLI", False, exc.message, exc.remediation))

    # 3. Chunk Size Safety
    if config.chunk_size_mb <= 950:
        results.append(
            CheckResult(
                "Chunk Size",
                True,
                f"{config.chunk_size_mb} MiB (<= 996 MB decimal, safe for 1 GB Nitro uploads)",
            )
        )
    elif config.chunk_size_mb <= 1000:
        results.append(
            CheckResult(
                "Chunk Size",
                True,
                f"{config.chunk_size_mb} MiB (~{config.chunk_size_mb * 1.048576:.1f} MB decimal — may exceed 1,000,000,000 B limit; 950 MiB recommended)",
                "Consider lowering Chunk Size to 950 MB in Settings to avoid Discord 'too powerful' rejections.",
            )
        )
    else:
        results.append(
            CheckResult(
                "Chunk Size",
                False,
                f"{config.chunk_size_mb} MiB exceeds 1 GB Nitro upload cap.",
                "Set Chunk Size to 950 MB (max 1000) in Settings.",
            )
        )

    # 4. Disk Space
    bytes_needed = expected_bytes
    if bytes_needed is None and source_path is not None and source_path.exists():
        bytes_needed = compute_directory_size(source_path)
    if bytes_needed is not None:
        target = dest_dir or config.resolved_staging_dir()
        try:
            results.append(check_disk_space(target, bytes_needed))
        except DisbottError as exc:
            results.append(CheckResult("Disk Space", False, exc.message, exc.remediation))

    # 4. Discord Bot API (optional or required for retrieval/bot)
    if require_discord or (config.discord_bot_token and config.discord_channel_id):
        if not config.discord_bot_token or not config.discord_channel_id:
            results.append(
                CheckResult(
                    "Discord Bot",
                    False,
                    "Discord Bot Token or Target Channel ID is not configured.",
                    "Configure Bot Token and Channel ID in Settings.",
                )
            )
        else:
            try:
                dc = DiscordRestClient(config.discord_bot_token)
                verifier = getattr(dc, "verify_forum_channel_access", dc.verify_channel_access)
                channel = verifier(config.discord_channel_id)
                cname = channel.get("name", config.discord_channel_id)
                ch_type = channel.get("type")
                thread_meta = channel.get("_resolved_from_thread")
                if ch_type is not None and int(ch_type) not in (15, 16):
                    results.append(
                        CheckResult(
                            "Discord Bot",
                            False,
                            f"Channel #{cname} (type={ch_type}) is not a Forum channel.",
                            "Select a Discord Forum channel (type 15) in Settings so each backup creates its own post.",
                        )
                    )
                else:
                    label = f"Forum #{cname}" if ch_type in (15, 16) else f"#{cname}"
                    if isinstance(thread_meta, dict) and thread_meta.get("name"):
                        label += f" (via thread '{thread_meta['name']}')"
                    results.append(CheckResult("Discord Bot", True, f"Connected to {label}"))
            except DisbottError as exc:
                results.append(CheckResult("Discord Bot", False, exc.message, exc.remediation))

    return results
