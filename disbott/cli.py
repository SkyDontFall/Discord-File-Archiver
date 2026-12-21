"""Rich CLI interface for Disbott staging, bot tracking, inspection, and retrieval."""

from __future__ import annotations

import argparse
from functools import partial
from getpass import getpass
from pathlib import Path
import subprocess
import sys
import threading
from typing import Callable, TypeVar
import webbrowser

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from . import signatures
from .auth import AppAuthManager, verify_cli_auth_if_configured
from .bitwarden import BitwardenClient
from .bot.discord_bot import run_bot
from .browser_runner import BrowserUploadRunner
from .config import AppConfig, resolve_app_home
from .discord_api import (
    DiscordRestClient,
    parse_discord_channel_url,
    parse_discord_url_details,
    validate_discord_channel_url,
)
from .exceptions import DisbottError, OperationCancelledError
from .guides import BOT_SETUP_GUIDE, CONSOLE_PASTE_GUIDE
from .hashing import format_bytes
from .logging_utils import configure_logging
from .models import IndexManifest
from .preflight import run_preflight_checks
from .retrieval import retrieve_and_restore
from .scan import sync_archive_with_discord
from .staging import cleanup_verified_staging, prepare_and_stage, verify_staging_against_index
from .trust import parse_user_ids, trusted_ids_for_config
from .uploader import LocalUploadServer, resolve_staging_manifest

_CONSOLE = Console()


def _unlock_bw_interactively(config: AppConfig) -> BitwardenClient:
    bw = BitwardenClient(config.require_bitwarden(), verify=partial(config.ensure_program_allowed, "bitwarden"))
    st = bw.status()
    if st.status == "unauthenticated":
        raise DisbottError(
            "Bitwarden CLI is not logged in.",
            code="ERR_BW_AUTH",
            remediation="Run 'bw login' in PowerShell first, then re-run Disbott.",
        )
    if st.status == "locked":
        _CONSOLE.print(
            "[yellow]Bitwarden vault is locked.[/yellow] Disbott does not prompt for or use your "
            "Bitwarden master password.\n"
            "Unlock your vault using the Bitwarden CLI in another terminal:\n"
            "  [bold cyan]bw unlock --raw[/bold cyan]\n"
            "Or set BW_SESSION in your shell before running Disbott:\n"
            "  [bold cyan]$env:BW_SESSION = (bw unlock --raw)[/bold cyan]"
        )
        session_key = getpass("Paste BW_SESSION key from 'bw unlock --raw': ")
        bw.set_session_key(session_key)
        _CONSOLE.print("[green]✔ Bitwarden session verified for this run.[/green]")
    return bw


def _cmd_preflight(config: AppConfig, args: argparse.Namespace) -> int:
    src = Path(args.source) if args.source else None
    results = run_preflight_checks(
        config,
        source_path=src,
        require_bw_unlocked=False,
        require_discord=args.discord,
    )
    table = Table(title="Disbott Pre-Flight Diagnostics")
    table.add_column("Check", style="cyan")
    table.add_column("Status", style="bold")
    table.add_column("Details")
    table.add_column("Remediation", style="yellow")

    all_ok = True
    for r in results:
        status_txt = "[green]PASS[/green]" if r.passed else "[red]FAIL[/red]"
        if not r.passed:
            all_ok = False
        table.add_row(r.name, status_txt, r.summary, r.remediation)

    _CONSOLE.print(table)
    return 0 if all_ok else 1


def _read_token_from_stdin() -> str:
    """Read a secret from stdin (one line), so it never appears in argv or shell history (audit N3)."""
    if sys.stdin is None:
        return ""
    if sys.stdin.isatty():
        return getpass("Discord Bot Token (hidden): ").strip()
    return sys.stdin.readline().strip()


def _ensure_app_password_for_secrets(config: AppConfig) -> None:
    """Storing a secret needs an app password, otherwise it could not be bound to one (audit H2)."""
    mgr = AppAuthManager(config.base_dir)
    if mgr.is_configured():
        return
    _CONSOLE.print("[yellow]Set a Disbott app password first; it protects the stored bot token.[/yellow]")
    first = getpass("New Disbott app password: ")
    second = getpass("Repeat the app password: ")
    if first != second:
        raise DisbottError("The passwords do not match.", code="ERR_AUTH_MISMATCH")
    mgr.setup_password(first)


def _cmd_config(config: AppConfig, args: argparse.Namespace) -> int:
    if getattr(args, "bot_token_stdin", False):
        tok = _read_token_from_stdin()
        if not tok:
            raise DisbottError("No bot token was provided on stdin.", code="ERR_CONFIG")
        config.discord_bot_token = tok
    if getattr(args, "trusted_uploader", None) is not None:
        try:
            config.trusted_uploader_ids = parse_user_ids(args.trusted_uploader)
        except ValueError as exc:
            raise DisbottError(str(exc), code="ERR_CONFIG") from exc
    if getattr(args, "channel_url", None):
        details = parse_discord_url_details(args.channel_url)
        if details is None:
            raise DisbottError(
                f"Could not parse Guild ID / Channel ID from URL: {args.channel_url}",
                code="ERR_INVALID_CHANNEL_URL",
                remediation="Right-click a Discord Forum channel -> Copy Link (e.g. https://discord.com/channels/123/456).",
            )
        parsed_guild, parsed_channel, parsed_thread = details
        if parsed_guild:
            config.discord_guild_id = parsed_guild
        config.discord_channel_id = parsed_channel
        if parsed_guild and parsed_channel:
            base = f"https://discord.com/channels/{parsed_guild}/{parsed_channel}"
            config.discord_channel_url = f"{base}/threads/{parsed_thread}" if parsed_thread else base
        else:
            config.discord_channel_url = args.channel_url.strip()
    if args.channel_id is not None:
        config.discord_channel_id = args.channel_id
    if args.guild_id is not None:
        config.discord_guild_id = args.guild_id
    if getattr(args, "private_title", None) is not None:
        config.private_title_mode = bool(args.private_title)
    if args.chunk_mb is not None:
        config.chunk_size_mb = args.chunk_mb
    if getattr(args, "approve_program", None):
        kind = {"7zip": signatures.SEVENZIP, "bitwarden": signatures.BITWARDEN}[args.approve_program]
        trust = config.check_program(kind)
        if trust is None:
            raise DisbottError(f"{signatures.PROGRAM_LABELS[kind]} was not found.", code="ERR_CONFIG")
        if trust.needs_approval:
            config.approve_program(kind, trust.path)
            _CONSOLE.print(f"[yellow]Approved {trust.path}. Any change to this file needs a new approval.[/yellow]")
        elif trust.allowed:
            _CONSOLE.print(f"{trust.path} needs no approval. {trust.note}")
        else:
            raise DisbottError(trust.note, code="ERR_PROGRAM_SIGNATURE")
    if args.staging_dir is not None:
        config.staging_dir = args.staging_dir
    if args.restore_dir is not None:
        config.restore_dir = args.restore_dir

    if args.interactive:
        _CONSOLE.print(Panel("Interactive Disbott Configuration (Enter to keep current value)"))
        ch = input(f"Discord Channel ID [{config.discord_channel_id}]: ").strip()
        if ch:
            config.discord_channel_id = ch
        gd = input(f"Discord Guild/Server ID [{config.discord_guild_id}]: ").strip()
        if gd:
            config.discord_guild_id = gd
        tok = getpass("Discord Bot Token (hidden, leave blank to keep existing): ").strip()
        if tok:
            config.discord_bot_token = tok
        mb = input(f"Chunk Size MB [{config.chunk_size_mb}]: ").strip()
        if mb.isdigit():
            config.chunk_size_mb = int(mb)

    if config.discord_bot_token:
        _ensure_app_password_for_secrets(config)
    saved = config.save()
    _CONSOLE.print(f"[green]✔ Configuration saved to {saved} (Bot token DPAPI-encrypted on Windows).[/green]")
    return 0


_T = TypeVar("_T")


def _run_cancellable(job: Callable[[threading.Event], _T]) -> _T:
    """Run ``job(cancel_event)`` on a worker thread so Ctrl+C cancels it cleanly.

    7-Zip runs without a console (CREATE_NO_WINDOW), so it never sees Ctrl+C itself; setting the
    event kills it and lets staging roll back instead of orphaning 7z.exe and the Bitwarden item.
    """
    cancel_event = threading.Event()
    box: dict[str, object] = {}

    def _target() -> None:
        try:
            box["result"] = job(cancel_event)
        except BaseException as exc:  # re-raised on the main thread below
            box["error"] = exc

    worker = threading.Thread(target=_target, name="disbott-cli-job", daemon=True)
    worker.start()
    try:
        while worker.is_alive():
            worker.join(0.2)
    except KeyboardInterrupt:
        cancel_event.set()
        _CONSOLE.print("\n[yellow]Cancelling… cleaning up (press Ctrl+C again to force quit).[/yellow]")
        while worker.is_alive():
            worker.join(0.2)
    if "error" in box:
        raise box["error"]  # type: ignore[misc]
    return box["result"]  # type: ignore[return-value]


def _cmd_stage(config: AppConfig, args: argparse.Namespace) -> int:
    bw = _unlock_bw_interactively(config)
    manifest, manifest_path = _run_cancellable(
        lambda cancel_event: prepare_and_stage(
            Path(args.source),
            config,
            archive_name=args.name,
            private_title_mode=True if getattr(args, "private_title", False) else None,
            bw_client=bw,
            status_cb=lambda msg: _CONSOLE.print(f"[cyan]•[/cyan] {msg}"),
            cancel_event=cancel_event,
        )
    )

    table = Table(title=f"Staged Archive: {manifest.archive_filename}")
    table.add_column("#", justify="right")
    table.add_column("Filename", style="bold")
    table.add_column("Size", justify="right")
    table.add_column("SHA-256 (prefix)")
    for c in manifest.chunks:
        table.add_row(str(c.index), c.filename, format_bytes(c.size), c.sha256[:16] + "...")

    _CONSOLE.print(table)
    if getattr(args, "upload", False):
        return _run_paste_upload(
            manifest_path,
            config=config,
            delay_ms=getattr(args, "delay_ms", 1500),
            manual_console=getattr(args, "manual_console", False),
        )

    _CONSOLE.print(
        Panel(
            f"[bold green]Staging Ready![/bold green]\n"
            f"Folder: [cyan]{manifest.staging_dir}[/cyan]\n"
            f"Staging Manifest: [cyan]{manifest_path.name}[/cyan]\n"
            f"Bitwarden Entry Name: [yellow]{manifest.bitwarden_item_name}[/yellow]\n"
            f"Bitwarden Entry Username: [yellow]{manifest.archive_filename}[/yellow]\n\n"
            f"Next Steps:\n"
            f"1. Run [bold]disbott upload \"{manifest_path}\"[/bold] (or click 'Auto-Upload via Discord Paste' in the GUI) "
            f"to paste & send all {manifest.total_chunks} `.7z.NNN` chunks + `{manifest_path.name}` in Discord Web.\n"
            f"2. Wait for the Disbott tracker bot to confirm 100% completion and export `{manifest.archive_name}.index.json`.",
            title="Upload Instructions",
        )
    )
    return 0


def _try_copy_clipboard(text: str) -> bool:
    if sys.platform == "win32":
        try:
            subprocess.run(["clip.exe"], input=text.encode("utf-16-le"), check=True)
            return True
        except Exception:
            return False
    return False


def _run_paste_upload(
    target: Path,
    *,
    config: AppConfig | None = None,
    bot_data_dir: Path | None = None,
    delay_ms: int = 1500,
    manual_console: bool = False,
) -> int:
    manifest, manifest_path = resolve_staging_manifest(target)
    resolved_bot_data = bot_data_dir or (config.resolved_bot_data_dir() if config else None)
    server = LocalUploadServer(
        manifest,
        manifest_path,
        bot_data_dir=resolved_bot_data,
        skip_uploaded=True,
        status_cb=lambda msg: _CONSOLE.print(f"[cyan]•[/cyan] {msg}"),
    )
    port = server.start()

    try:
        if config is not None and config.discord_bot_token and config.discord_channel_id and resolved_bot_data is not None:
            try:
                sync_res = sync_archive_with_discord(
                    manifest,
                    token=config.discord_bot_token,
                    channel_id=config.discord_channel_id,
                    guild_id=config.discord_guild_id,
                    state_file=resolved_bot_data / "tracker_state.json",
                    status_cb=lambda msg: _CONSOLE.print(f"[cyan]•[/cyan] {msg}"),
                    trusted_ids=trusted_ids_for_config(config),
                )
                server.staging_live_override = sync_res.staging_live
                _CONSOLE.print(
                    f"[cyan]•[/cyan] Live Discord check: {len(sync_res.confirmed_filenames)}/{manifest.total_chunks} chunk(s) already live."
                )
            except Exception as exc:
                _CONSOLE.print(f"[yellow]Live Discord check warning: {exc}[/yellow]")
        target_url = config.resolved_discord_url() if config else ""
        if not manual_console and target_url:
            safe_url = validate_discord_channel_url(target_url)
            runner = BrowserUploadRunner((config.base_dir if config else resolve_app_home()) / "browser_profile")
            _CONSOLE.print(
                Panel(
                    f"[bold green]Automated Discord Forum Uploader[/bold green]\n"
                    f"Target: [cyan]{safe_url}[/cyan]\n"
                    f"Local Bridge: [cyan]http://127.0.0.1:{port}[/cyan]\n"
                    f"Files queued: [yellow]{len(server.files)}[/yellow] ({manifest.archive_filename})",
                    title="Disbott Browser Runner",
                )
            )
            runner.run_upload(
                server,
                safe_url,
                delay_ms=delay_ms,
                status_cb=lambda msg: _CONSOLE.print(f"[cyan]•[/cyan] {msg}"),
                login_prompt_cb=lambda msg: (
                    _CONSOLE.print(f"[yellow]{msg}[/yellow]") or True
                ),
            )
            if server.error_message:
                _CONSOLE.print(f"[bold red]Upload failed:[/bold red] {server.error_message}")
                return 1
            return 0

        _CONSOLE.print(
            "[bold yellow]Only paste scripts that this app printed on this PC. Never paste console code "
            "from anyone else: that is how Discord accounts get stolen.[/bold yellow]"
        )
        script = server.build_paste_script(delay_ms=delay_ms)
        copied = _try_copy_clipboard(script)
        _CONSOLE.print(
            Panel(
                f"[bold green]Discord Auto-Paste Server Running[/bold green]\n"
                f"Listening on: [cyan]http://127.0.0.1:{port}[/cyan]\n"
                f"Files queued: [yellow]{len(server.files)}[/yellow] ({manifest.archive_filename})\n"
                f"Clipboard: {'[green]Paste script copied![/green]' if copied else '[yellow]Copy the script below manually[/yellow]'}\n\n"
                f"1. Open Discord Web in your browser and go to your target channel.\n"
                f"2. Open DevTools Console (Ctrl+Shift+I -> Console; type 'allow pasting' if prompted).\n"
                f"3. Paste the script and press Enter. Your browser session performs the upload; the Bot stays passive.",
                title="Discord Paste Uploader",
            )
        )
        if not copied:
            _CONSOLE.print(script)

        while not server.done_event.wait(timeout=0.5):
            pass

        if server.error_message:
            _CONSOLE.print(f"[bold red]Upload failed:[/bold red] {server.error_message}")
            return 1
        return 0
    finally:
        server.stop()


def _cmd_upload(config: AppConfig, args: argparse.Namespace) -> int:
    return _run_paste_upload(
        Path(args.target),
        config=config,
        delay_ms=args.delay_ms,
        manual_console=getattr(args, "manual_console", False),
    )


def _cmd_inspect(config: AppConfig, args: argparse.Namespace) -> int:
    index_path = Path(args.index_file)
    index = IndexManifest.load(index_path)

    table = Table(title=f"Discord Index Map: {index.archive_filename}")
    table.add_column("Part", justify="right")
    table.add_column("Filename", style="bold")
    table.add_column("Size", justify="right")
    table.add_column("Status")
    table.add_column("Discord Message Location")

    for chunk in index.chunks:
        st_color = "green" if chunk.status == "VERIFIED" else "red"
        table.add_row(
            f"{chunk.index:03d}",
            chunk.filename,
            format_bytes(chunk.size),
            f"[{st_color}]{chunk.status}[/{st_color}]",
            chunk.message_url,
        )

    _CONSOLE.print(table)
    trusted = trusted_ids_for_config(config)
    ok, problems = verify_staging_against_index(index, config.resolved_staging_dir(), trusted_ids=trusted)
    if ok:
        _CONSOLE.print("[green]✔ Index is complete and matches the local staging manifest.[/green]")
        if args.clean_staging:
            _CONSOLE.print("Downloading every chunk from Discord to compare its content before deleting anything...")
            removed = _run_cancellable(
                lambda cancel_event: cleanup_verified_staging(
                    index,
                    config.resolved_staging_dir(),
                    trusted_ids=trusted,
                    discord=DiscordRestClient(config.discord_bot_token),
                    forum_id=config.discord_channel_id,
                    status_cb=lambda msg: _CONSOLE.print(f"[cyan]-[/cyan] {msg}"),
                    cancel_event=cancel_event,
                )
            )
            _CONSOLE.print(f"[green]✔ Safely removed local staging folder: {removed}[/green]")
    else:
        _CONSOLE.print("[yellow]⚠️ Verification issues detected:[/yellow]")
        for p in problems:
            _CONSOLE.print(f"   - {p}")
        return 1
    return 0


def _cmd_restore(config: AppConfig, args: argparse.Namespace) -> int:
    bw = _unlock_bw_interactively(config)
    out_dir = Path(args.output) if args.output else None
    restored = _run_cancellable(
        lambda cancel_event: retrieve_and_restore(
            Path(args.index_file),
            config,
            output_dir=out_dir,
            bw_client=bw,
            status_cb=lambda msg: _CONSOLE.print(f"[cyan]•[/cyan] {msg}"),
            cancel_event=cancel_event,
        )
    )
    _CONSOLE.print(f"[bold green]🎉 Archive restored successfully to:[/bold green] {restored}")
    return 0


def _cmd_bot(config: AppConfig, _args: argparse.Namespace) -> int:
    _CONSOLE.print("[cyan]Starting Disbott Discord Tracker Bot (Ctrl+C to stop)...[/cyan]")
    run_bot(config)
    return 0


def _cmd_discover(config: AppConfig, args: argparse.Namespace) -> int:
    token = _read_token_from_stdin() if getattr(args, "bot_token_stdin", False) else config.discord_bot_token
    dc = DiscordRestClient(token)
    info = dc.discover_servers_and_channels(forum_only=True)

    _CONSOLE.print(
        Panel(
            f"[bold green]Bot Verified:[/bold green] {info['bot_username']} (App ID: {info['application_id']})\n"
            f"[bold cyan]Bot Invite URL:[/bold cyan]\n{info['invite_url']}",
            title="Discord Bot Discovery",
        )
    )
    if args.open_invite and info["invite_url"]:
        webbrowser.open(info["invite_url"])

    guilds = info["guilds"]
    if not guilds:
        _CONSOLE.print(
            "[yellow]The bot is not in any Discord servers yet. Open the Invite URL above to add it.[/yellow]"
        )
        return 0

    table = Table(title="Accessible Servers & Forum Channels")
    table.add_column("Server (Guild Name)", style="bold")
    table.add_column("Guild ID", style="cyan")
    table.add_column("Forum Channel", style="green")
    table.add_column("Channel ID", style="yellow")
    for g in guilds:
        if not g["channels"]:
            table.add_row(g["name"], g["id"], "(no accessible forum channels)", "-")
            continue
        for ch in g["channels"]:
            prefix = "[Forum] #" if ch.get("kind") == "forum" else "#"
            label = f"{ch['category']} / {prefix}{ch['name']}" if ch["category"] else f"{prefix}{ch['name']}"
            table.add_row(g["name"], g["id"], label, ch["id"])
    _CONSOLE.print(table)
    _CONSOLE.print("Save IDs via: [bold]disbott config --guild-id <GUILD_ID> --channel-id <CHANNEL_ID>[/bold]")
    return 0


def _cmd_guide(_config: AppConfig, _args: argparse.Namespace) -> int:
    _CONSOLE.print(Panel(BOT_SETUP_GUIDE.strip(), title="Bot, IDs & Bitwarden Setup", border_style="cyan"))
    _CONSOLE.print(Panel(CONSOLE_PASTE_GUIDE.strip(), title="Discord Console Upload Guide", border_style="green"))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="disbott",
        description="7-Zip + Bitwarden Staging, Discord Tracker Bot, and Archive Retrieval App",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_pre = sub.add_parser("preflight", help="Check 7-Zip, Bitwarden CLI, disk space, and Discord bot config.")
    p_pre.add_argument("--source", help="Optional source file/folder to estimate required disk space.")
    p_pre.add_argument("--discord", action="store_true", help="Require Discord Bot connectivity check.")

    p_cfg = sub.add_parser("config", help="Configure Discord Bot Token, Channel ID, and paths.")
    p_cfg.add_argument("--interactive", "-i", action="store_true", help="Prompt interactively.")
    p_cfg.add_argument(
        "--bot-token-stdin",
        action="store_true",
        help="Read the Discord Bot Token from stdin (or a hidden prompt); it is never taken as an argument.",
    )
    p_cfg.add_argument(
        "--trusted-uploader",
        help="Comma-separated Discord user ID(s) whose uploads count (default: the bot application's owner).",
    )
    p_cfg.add_argument("--channel-id", help="Target Discord Channel ID.")
    p_cfg.add_argument("--guild-id", help="Target Discord Guild/Server ID.")
    p_cfg.add_argument("--channel-url", help="Discord channel/forum/thread URL to extract Guild ID and Channel ID.")
    p_cfg.add_argument("--private-title", action=argparse.BooleanOptionalAction, default=None, help="Obfuscate Forum post & archive names.")
    p_cfg.add_argument("--chunk-mb", type=int, help="Split chunk size in MB (default 950).")
    p_cfg.add_argument(
        "--approve-program",
        choices=["7zip", "bitwarden"],
        help="Allow an unsigned 7-Zip or Bitwarden CLI outside Program Files (this exact file only).",
    )
    p_cfg.add_argument("--staging-dir", help="Local staging directory.")
    p_cfg.add_argument("--restore-dir", help="Local restore directory.")

    p_stg = sub.add_parser("stage", help="Encrypt and split a file/folder into local staging with Bitwarden.")
    p_stg.add_argument("source", help="Path to source file or folder.")
    p_stg.add_argument("--name", help="Custom archive base name (without .7z).")
    p_stg.add_argument("--private-title", action="store_true", help="Obfuscate Forum post title and archive filename.")
    p_stg.add_argument("--upload", action="store_true", help="Start the Discord paste uploader immediately after staging.")
    p_stg.add_argument("--delay-ms", type=int, default=1500, help="Delay in ms between pasted files (default 1500).")
    p_stg.add_argument("--manual-console", action="store_true", help="Copy DevTools Console script instead of launching Playwright.")

    p_upl = sub.add_parser("upload", help="Upload staged files to Discord Web (automated browser or manual console).")
    p_upl.add_argument("target", help="Path to <archive>.staging.json or its staging job folder.")
    p_upl.add_argument("--delay-ms", type=int, default=1500, help="Delay in ms between pasted files (default 1500).")
    p_upl.add_argument("--manual-console", action="store_true", help="Copy DevTools Console script instead of launching Playwright.")

    p_ins = sub.add_parser("inspect", help="Inspect an exported .index.json file and verify staging completeness.")
    p_ins.add_argument("index_file", help="Path to <archive>.index.json exported by the Discord bot.")
    p_ins.add_argument("--clean-staging", action="store_true", help="Download and hash every chunk from Discord, then delete local staging if all match.")

    p_res = sub.add_parser("restore", help="Download chunks from Discord index, fetch Bitwarden secret, and decrypt.")
    p_res.add_argument("index_file", help="Path to <archive>.index.json exported by the Discord bot.")
    p_res.add_argument("--output", "-o", help="Custom directory to extract decrypted files into.")

    sub.add_parser("bot", help="Run the Discord Archive Tracker Bot.")

    p_dis = sub.add_parser("discover", help="Verify Bot Token, print OAuth2 Invite URL, and list Guild/Channel IDs.")
    p_dis.add_argument(
        "--bot-token-stdin",
        action="store_true",
        help="Read a Discord Bot Token from stdin instead of using the saved one.",
    )
    p_dis.add_argument("--open-invite", action="store_true", help="Open the Bot Invite URL in your default browser.")

    sub.add_parser("guide", help="Show step-by-step setup guide for Bot Token, IDs, Bitwarden, and Console Paste.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    app_home = resolve_app_home()

    handlers = {
        "preflight": _cmd_preflight,
        "config": _cmd_config,
        "stage": _cmd_stage,
        "upload": _cmd_upload,
        "inspect": _cmd_inspect,
        "restore": _cmd_restore,
        "bot": _cmd_bot,
        "discover": _cmd_discover,
        "guide": _cmd_guide,
    }
    _PROTECTED_COMMANDS = {"stage", "upload", "bot", "restore", "inspect", "config", "discover"}
    try:
        if args.command in _PROTECTED_COMMANDS:
            # Gate first: the stored token is bound to the app password and only decrypts afterwards.
            verify_cli_auth_if_configured(app_home)
        config = AppConfig.load(app_home, on_warning=lambda w: _CONSOLE.print(f"[yellow]{w}[/yellow]"))
        configure_logging(config.resolved_logs_dir())
        if config.needs_resave and config.discord_bot_token and args.command in _PROTECTED_COMMANDS:
            config.save()
        return handlers[args.command](config, args)
    except OperationCancelledError as exc:
        _CONSOLE.print(f"[yellow]{exc.message}[/yellow]")
        return 130
    except DisbottError as exc:
        _CONSOLE.print(Panel(exc.format_report(), title="Error", border_style="red"))
        return 1
    except KeyboardInterrupt:
        _CONSOLE.print("\n[yellow]Interrupted by user.[/yellow]")
        return 130
