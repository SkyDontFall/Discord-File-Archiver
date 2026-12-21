"""Discord Archive Tracker Bot built on discord.py."""

from __future__ import annotations

import asyncio
import io
import json
import logging
from typing import Any, Callable

import discord
from discord import app_commands

from ..config import AppConfig
from ..dpapi import ensure_private_dir
from ..exceptions import DiscordAuthError, ManifestError
from ..logging_utils import configure_logging
from ..models import StagingManifest, validate_safe_filename
from ..trust import NO_TRUSTED_UPLOADERS_HINT, owner_ids_from_application
from .tracker import ArchiveEvaluation, ArchiveTrackerStore, TrackedArchive, parse_chunk_filename

_LOG = logging.getLogger("disbott.bot")


class DisbottTrackerBot(discord.Client):
    """Official Discord Bot that monitors uploaded archive chunks and exports index manifests."""

    def __init__(
        self,
        config: AppConfig,
        *,
        on_ready_cb: Callable[[str], None] | None = None,
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.guilds = True
        super().__init__(intents=intents)

        self.config = config
        self.on_ready_cb = on_ready_cb
        self.bot_data_dir = config.resolved_bot_data_dir()
        self.indexes_dir = self.bot_data_dir / "indexes"
        ensure_private_dir(self.bot_data_dir)
        self.store = ArchiveTrackerStore(self.bot_data_dir / "tracker_state.json")
        self.tree = app_commands.CommandTree(self)
        self._lock = asyncio.Lock()
        # Bot application owner/team IDs, used as trusted uploaders when none are configured.
        self._owner_ids: set[str] = set()
        self._warned_untrusted: set[str] = set()
        self._warned_no_trusted = False
        self._register_commands()

    def trusted_uploader_ids(self) -> set[str]:
        """Configured trusted uploader IDs, or the bot application's owner(s) when none are set."""
        configured = {str(i) for i in (self.config.trusted_uploader_ids or [])}
        return configured or set(self._owner_ids)

    def _is_trusted_author(self, author: Any) -> bool:
        if author is None or getattr(author, "bot", False):
            return False
        trusted = self.trusted_uploader_ids()
        if not trusted:
            if not self._warned_no_trusted:
                self._warned_no_trusted = True
                _LOG.warning(NO_TRUSTED_UPLOADERS_HINT)
            return False
        uid = str(getattr(author, "id", "") or "")
        if uid in trusted:
            return True
        if uid not in self._warned_untrusted:
            self._warned_untrusted.add(uid)
            _LOG.warning(
                "Ignoring backup files posted by Discord user %s: not a trusted uploader. "
                "Add the ID under Settings -> Trusted uploader IDs if this is you.",
                uid or "?",
            )
        return False

    async def _load_owner_ids(self) -> None:
        try:
            app = await self.application_info()
        except Exception as exc:
            _LOG.warning("Could not read the bot application's owner (%s).", exc)
            return
        data: dict[str, Any] = {}
        owner = getattr(app, "owner", None)
        if owner is not None:
            data["owner"] = {"id": str(getattr(owner, "id", ""))}
        team = getattr(app, "team", None)
        if team is not None:
            data["team"] = {
                "members": [
                    {
                        "user": {"id": str(getattr(m, "id", ""))},
                        "membership_state": int(getattr(getattr(m, "membership_state", None), "value", 2) or 2),
                    }
                    for m in getattr(team, "members", []) or []
                ]
            }
        self._owner_ids = owner_ids_from_application(data)

    async def setup_hook(self) -> None:
        await self._load_owner_ids()
        if self.config.discord_guild_id:
            try:
                guild = discord.Object(id=int(self.config.discord_guild_id))
                self.tree.copy_global_to(guild=guild)
                await self.tree.sync(guild=guild)
                _LOG.info("Synced slash commands to guild %s", self.config.discord_guild_id)
                return
            except Exception as exc:
                _LOG.warning("Guild command sync failed (%s); falling back to global sync.", exc)
        await self.tree.sync()

    async def on_ready(self) -> None:
        msg = f"[Bot] Online as {self.user} | Watching channel ID: {self.config.discord_channel_id or 'ALL'}"
        _LOG.info("Discord Tracker Bot online as %s (id=%s)", self.user, getattr(self.user, "id", "?"))
        print(msg)
        if self.on_ready_cb is not None:
            try:
                self.on_ready_cb(msg)
            except Exception:
                pass
        await self._check_configured_channel_permissions()

    async def _check_configured_channel_permissions(self) -> None:
        """Warn immediately on startup if the bot role lacks required channel permissions."""
        raw_cid = str(self.config.discord_channel_id or "").strip()
        if not raw_cid or not raw_cid.isdigit():
            return
        cid = int(raw_cid)
        channel: Any = self.get_channel(cid)
        if channel is None:
            try:
                channel = await self.fetch_channel(cid)
            except Exception as exc:
                _LOG.warning(
                    "Cannot access configured channel ID %s (%s). Verify 'View Channel' permission.",
                    raw_cid,
                    exc,
                )
                return
        guild = getattr(channel, "guild", None)
        me = getattr(guild, "me", None) if guild is not None else None
        if me is None and guild is not None and self.user is not None:
            me = guild.get_member(self.user.id)
        missing = _missing_channel_permissions(channel, me)
        if missing:
            ch_name = getattr(channel, "name", raw_cid)
            _LOG.warning(
                "Missing Discord permission(s) in #%s: %s. Update the bot role in Server Settings -> Roles "
                "or re-invite using 'Copy / Open Bot Invite Link' in Settings.",
                ch_name,
                ", ".join(missing),
            )

    def _channel_matches(
        self,
        channel_id: int,
        guild_id: int | None = None,
        parent_id: int | None = None,
    ) -> bool:
        if self.config.discord_guild_id and guild_id is not None:
            if str(guild_id) != str(self.config.discord_guild_id):
                return False
        if not self.config.discord_channel_id:
            return False
        target = str(self.config.discord_channel_id)
        if str(channel_id) == target:
            return True
        if parent_id is not None and str(parent_id) == target:
            return True
        return False

    def _interaction_authorized(self, interaction: discord.Interaction) -> str | None:
        """Verify guild/channel scope and Manage Server permission for slash commands."""
        guild_id = interaction.guild_id
        channel_id = interaction.channel_id
        parent_id = getattr(interaction.channel, "parent_id", None)
        if channel_id is None or not self._channel_matches(channel_id, guild_id, parent_id=parent_id):
            return "This command is only enabled in the configured Disbott backup channel/forum."
        user = interaction.user
        if str(getattr(user, "id", "")) in self.trusted_uploader_ids():
            return None
        perms = getattr(user, "guild_permissions", None)
        # Fail closed: no readable guild permissions (DM, partial User object) means no access.
        if perms is None or not (getattr(perms, "manage_guild", False) or getattr(perms, "administrator", False)):
            return "You need the Manage Server permission to run Disbott commands."
        return None

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        channel = self.get_channel(payload.channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(payload.channel_id)
            except Exception:
                channel = None
        parent_id = getattr(channel, "parent_id", None)
        if not self._channel_matches(payload.channel_id, payload.guild_id, parent_id=parent_id):
            return
        async with self._lock:
            affected = self.store.remove_message_chunks(str(payload.message_id))
        if not affected:
            return

        if channel is not None and hasattr(channel, "send"):
            for archive_name in affected:
                try:
                    _LOG.warning(
                        "Discord message %s was deleted; marked segment(s) of '%s' missing.",
                        payload.message_id,
                        archive_name,
                    )
                    await self._publish_status_update(channel, archive_name)  # type: ignore[arg-type]
                except Exception as exc:
                    _LOG.warning("Failed to refresh status after delete for '%s': %s", archive_name, exc)

    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        if not self._channel_matches(payload.thread_id, payload.guild_id, parent_id=payload.parent_id):
            return
        async with self._lock:
            affected = self.store.remove_channel_chunks(str(payload.thread_id))
        if affected:
            _LOG.warning(
                "Discord thread %s was deleted; cleared recorded segment(s) for %s.",
                payload.thread_id,
                ", ".join(f"'{name}'" for name in affected),
            )

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        guild_id = message.guild.id if message.guild else None
        parent_id = getattr(message.channel, "parent_id", None)
        if not self._channel_matches(message.channel.id, guild_id, parent_id=parent_id):
            return
        if not message.attachments:
            return

        async with self._lock:
            touched_archives = await self._ingest_message_attachments(message)

        for archive_name in touched_archives:
            try:
                await self._publish_status_update(message.channel, archive_name)
            except Exception as exc:
                _LOG.warning("Failed to publish status update for '%s': %s", archive_name, exc)

    async def _ingest_message_attachments(self, message: discord.Message) -> set[str]:
        touched: set[str] = set()
        if not message.attachments or not self._is_trusted_author(message.author):
            return touched
        author_id = str(message.author.id)
        trusted = self.trusted_uploader_ids()
        guild_id = str(message.guild.id) if message.guild else "@me"
        channel_id = str(message.channel.id)
        msg_id = str(message.id)
        uploaded_at = message.created_at.isoformat()

        for att in message.attachments:
            if att.filename.lower().endswith(".staging.json") and att.size <= 5 * 1024 * 1024:
                try:
                    raw_bytes = await att.read()
                    staging = StagingManifest.from_dict(json.loads(raw_bytes.decode("utf-8")))
                    outcome = self.store.ingest_staging_manifest(
                        staging,
                        author_id=author_id,
                        trusted_ids=trusted,
                        guild_id=guild_id,
                        channel_id=channel_id,
                    )
                    if outcome == "conflict":
                        _LOG.error(
                            "Staging manifest for '%s' belongs to a DIFFERENT backup than the one already "
                            "tracked under that name; ignoring it. Re-stage the source to get a unique name.",
                            staging.archive_name,
                        )
                        continue
                    if outcome != "registered":
                        _LOG.debug("Staging manifest for '%s' not registered: %s.", staging.archive_name, outcome)
                        continue
                    touched.add(staging.archive_name)
                    _LOG.info("Registered staging manifest for '%s' (%d chunks)", staging.archive_name, staging.total_chunks)
                except Exception as exc:
                    _LOG.warning("Failed to parse uploaded staging manifest %s: %s", att.filename, exc)
                continue

            if parse_chunk_filename(att.filename) is not None:
                res = self.store.record_uploaded_attachment(
                    filename=att.filename,
                    size=att.size,
                    message_id=msg_id,
                    channel_id=channel_id,
                    guild_id=guild_id,
                    attachment_url=att.url,
                    uploaded_at=uploaded_at,
                    author_id=author_id,
                    trusted_ids=trusted,
                )
                if res is not None:
                    entry, chunk = res
                    touched.add(entry.archive_name)
                    _LOG.info("Recorded chunk %s -> %s", chunk.filename, chunk.message_url)

        return touched

    async def _publish_status_update(
        self,
        channel: discord.abc.Messageable,
        archive_name: str,
    ) -> None:
        ev = self.store.evaluate(archive_name)
        entry = self.store.get_archive(archive_name)
        if ev is None or entry is None:
            return

        embed = _build_status_embed(entry, ev)
        plain_text = _build_status_text(entry, ev)
        guild = getattr(channel, "guild", None)
        me = getattr(guild, "me", None) if guild is not None else None
        missing_perms = _missing_channel_permissions(channel, me)
        can_embed = "Embed Links" not in missing_perms

        # Try updating existing live status message in the channel if we have one
        updated = False
        if entry.status_message_id and hasattr(channel, "fetch_message"):
            try:
                old_msg = await channel.fetch_message(int(entry.status_message_id))
                if can_embed:
                    try:
                        await old_msg.edit(embed=embed)
                    except discord.Forbidden:
                        can_embed = False
                        await old_msg.edit(content=plain_text, embed=None)
                else:
                    await old_msg.edit(content=plain_text, embed=None)
                updated = True
            except Exception:
                updated = False

        if not updated:
            sent = None
            if can_embed:
                try:
                    sent = await channel.send(embed=embed)
                except discord.Forbidden as exc:
                    can_embed = False
                    _LOG.warning(
                        "Cannot send status embed for '%s' (%s) — missing 'Embed Links' permission. "
                        "Falling back to plain-text status; grant 'Embed Links' to the bot role.",
                        archive_name,
                        exc,
                    )
            else:
                _LOG.warning(
                    "Missing permission(s) [%s] for '%s' — falling back to plain-text status.",
                    ", ".join(missing_perms),
                    archive_name,
                )

            if sent is None:
                try:
                    sent = await channel.send(content=plain_text)
                except discord.Forbidden as exc:
                    _LOG.warning(
                        "Cannot post status message for '%s' (%s). Verify 'Send Messages in Threads' / 'Send Messages'.",
                        archive_name,
                        exc,
                    )
            if sent is not None:
                entry.status_message_id = str(sent.id)
                self.store.save()

        if ev.is_complete and not entry.auto_exported:
            index_path = self.store.export_index_file(archive_name, self.indexes_dir)
            if index_path is not None:
                entry.auto_exported = True
                self.store.save()
                try:
                    await channel.send(
                        content=(
                            f"🎉 All **{ev.expected_total}** segments for `{entry.archive_filename}` are uploaded "
                            f"and verified! Import the attached index file into Disbott to manage or restore."
                        ),
                        file=self._public_index_file(archive_name, index_path.name),
                    )
                except discord.Forbidden as exc:
                    _LOG.warning(
                        "Exported index locally to %s, but could not attach it in Discord (%s). "
                        "Grant 'Attach Files' and 'Send Messages in Threads' permissions.",
                        index_path,
                        exc,
                    )

    def _public_index_file(self, archive_name: str, filename: str) -> discord.File:
        """The index as a Discord attachment, without the source hash (the exported file keeps it)."""
        index = self.store.build_index_manifest(archive_name)
        assert index is not None  # callers have just exported it
        return discord.File(io.BytesIO(index.public_bytes()), filename=filename)

    def _register_commands(self) -> None:
        @self.tree.command(name="track", description="Register expected chunk count for an archive.")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.describe(
            archive_name="Archive base name (without .7z)",
            total_chunks="Total number of split volumes (.001 to .NNN)",
        )
        async def cmd_track(interaction: discord.Interaction, archive_name: str, total_chunks: int) -> None:
            auth_err = self._interaction_authorized(interaction)
            if auth_err:
                await interaction.response.send_message(auth_err, ephemeral=True)
                return
            if total_chunks < 1:
                await interaction.response.send_message("`total_chunks` must be >= 1.", ephemeral=True)
                return
            try:
                clean_name = validate_safe_filename(archive_name.removesuffix(".7z"), "archive_name")
            except ManifestError as exc:
                await interaction.response.send_message(exc.message, ephemeral=True)
                return
            async with self._lock:
                self.store.register_total_chunks(
                    clean_name,
                    total_chunks,
                    guild_id=str(interaction.guild_id or ""),
                    channel_id=str(interaction.channel_id or ""),
                )
                ev = self.store.evaluate(clean_name)
                entry = self.store.get_archive(clean_name)
            assert ev is not None and entry is not None
            await interaction.response.send_message(embed=_build_status_embed(entry, ev))
            if ev.is_complete and not entry.auto_exported and interaction.channel is not None:
                index_path = self.store.export_index_file(clean_name, self.indexes_dir)
                if index_path is not None:
                    entry.auto_exported = True
                    self.store.save()
                    await interaction.followup.send(
                        content=(
                            f"🎉 All **{ev.expected_total}** segments for `{entry.archive_filename}` are uploaded "
                            "and verified!"
                        ),
                        file=self._public_index_file(clean_name, index_path.name),
                    )

        @self.tree.command(name="status", description="Check uploaded vs missing segments for an archive.")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.describe(archive_name="Archive base name (leave empty to list all tracked archives)")
        async def cmd_status(interaction: discord.Interaction, archive_name: str | None = None) -> None:
            auth_err = self._interaction_authorized(interaction)
            if auth_err:
                await interaction.response.send_message(auth_err, ephemeral=True)
                return
            if archive_name:
                try:
                    clean = validate_safe_filename(archive_name.removesuffix(".7z"), "archive_name")
                except ManifestError as exc:
                    await interaction.response.send_message(exc.message, ephemeral=True)
                    return
                ev = self.store.evaluate(clean)
                entry = self.store.get_archive(clean)
                if ev is None or entry is None:
                    await interaction.response.send_message(
                        f"No tracked archive named `{clean}` found.", ephemeral=True
                    )
                    return
                await interaction.response.send_message(embed=_build_status_embed(entry, ev), ephemeral=True)
                return

            if not self.store.archives:
                await interaction.response.send_message("No archives are currently tracked.", ephemeral=True)
                return

            lines: list[str] = []
            for key, entry in self.store.archives.items():
                ev = self.store.evaluate(key)
                if ev:
                    lines.append(ev.format_summary_text())
            await interaction.response.send_message("\n\n".join(lines)[:1950], ephemeral=True)

        @self.tree.command(name="scan", description="Scan channel or thread history to catch previously uploaded chunks.")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.describe(limit="Number of recent messages per channel/thread to scan (default 200)")
        async def cmd_scan(interaction: discord.Interaction, limit: int = 200) -> None:
            auth_err = self._interaction_authorized(interaction)
            if auth_err:
                await interaction.response.send_message(auth_err, ephemeral=True)
                return
            await interaction.response.defer(thinking=True)
            channel = interaction.channel
            if channel is None:
                await interaction.followup.send("Cannot read message history in this channel.")
                return

            per_limit = min(max(1, limit), 1000)
            touched: set[str] = set()
            scanned = 0
            if hasattr(channel, "history"):
                async with self._lock:
                    async for msg in channel.history(limit=per_limit):
                        scanned += 1
                        if msg.attachments:
                            touched.update(await self._ingest_message_attachments(msg))
            elif hasattr(channel, "threads"):
                threads_to_scan = list(getattr(channel, "threads", []))
                if hasattr(channel, "archived_threads"):
                    try:
                        async for archived in channel.archived_threads(limit=None):
                            threads_to_scan.append(archived)
                    except Exception:
                        pass
                async with self._lock:
                    for th in threads_to_scan:
                        async for msg in th.history(limit=per_limit):
                            scanned += 1
                            if msg.attachments:
                                touched.update(await self._ingest_message_attachments(msg))
            else:
                await interaction.followup.send("Cannot read message history in this channel.")
                return

            if not touched:
                await interaction.followup.send(f"Scanned {scanned} messages. No `.7z.NNN` chunks found.")
                return

            summaries = []
            for name in sorted(touched):
                ev = self.store.evaluate(name)
                if ev:
                    summaries.append(ev.format_summary_text())
            await interaction.followup.send(
                f"Scanned **{scanned}** messages.\n\n" + "\n\n".join(summaries)[:1800]
            )

        @self.tree.command(name="export", description="Export the .index.json location file for an archive.")
        @app_commands.guild_only()
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.describe(archive_name="Archive base name (without .7z)")
        async def cmd_export(interaction: discord.Interaction, archive_name: str) -> None:
            auth_err = self._interaction_authorized(interaction)
            if auth_err:
                await interaction.response.send_message(auth_err, ephemeral=True)
                return
            try:
                clean = validate_safe_filename(archive_name.removesuffix(".7z"), "archive_name")
            except ManifestError as exc:
                await interaction.response.send_message(exc.message, ephemeral=True)
                return
            async with self._lock:
                ev = self.store.evaluate(clean)
                out_path = self.store.export_index_file(clean, self.indexes_dir)
            if out_path is None or ev is None:
                await interaction.response.send_message(
                    f"Archive `{clean}` not found. Upload chunks or run `/scan` first.",
                    ephemeral=True,
                )
                return

            note = (
                "✅ All segments verified!"
                if ev.is_complete
                else f"⚠️ Warning: Archive is incomplete ({ev.uploaded_count}/{ev.expected_total or '?'} chunks)."
            )
            await interaction.response.send_message(
                content=f"{note}\nImport `{out_path.name}` into Disbott.",
                file=self._public_index_file(clean, out_path.name),
                ephemeral=True,
            )


def _join_bounded(lines: list[str], *, max_chars: int = 960, overflow_label: str = "more") -> str:
    """Join lines safely within Discord's 1024-char embed field limit."""
    out: list[str] = []
    used = 0
    for idx, line in enumerate(lines):
        addition = len(line) + (1 if out else 0)
        if used + addition > max_chars:
            remaining = len(lines) - idx
            out.append(f"... and {remaining} {overflow_label}")
            break
        out.append(line)
        used += addition
    return "\n".join(out)[:1020]


def _build_status_embed(entry: TrackedArchive, ev: ArchiveEvaluation) -> discord.Embed:
    color = discord.Color.green() if ev.is_complete else discord.Color.orange()
    total_str = str(ev.expected_total) if ev.expected_total is not None else "?"
    sizes_known = all(rec.get("status") != "UNVERIFIED" for rec in entry.recorded_chunks.values())
    complete_label = "✅ Complete & Verified" if sizes_known else "✅ Complete (no manifest to check sizes against)"
    embed = discord.Embed(
        title=f"📦 Archive Tracker: {entry.archive_filename}"[:250],
        color=color,
    )
    embed.add_field(
        name="Progress",
        value=f"{ev.uploaded_count} / {total_str} chunks uploaded",
        inline=True,
    )
    embed.add_field(
        name="Status",
        value=complete_label if ev.is_complete else "⏳ Waiting for segments",
        inline=True,
    )
    if ev.missing_filenames:
        missing_lines = [f"• `{f}`" for f in ev.missing_filenames]
        embed.add_field(
            name="⚠️ Missing Segments",
            value=_join_bounded(missing_lines, max_chars=950, overflow_label="more missing"),
            inline=False,
        )

    # Show recent uploaded locations bounded to <= 1024 chars
    recent_lines = []
    for idx in ev.uploaded_indices[-8:]:
        rec = entry.recorded_chunks[str(idx)]
        recent_lines.append(f"• `{rec['filename']}` → [Jump to Message]({rec['message_url']})")
    if recent_lines:
        embed.add_field(
            name="Recent Locations",
            value=_join_bounded(recent_lines, max_chars=950, overflow_label="more"),
            inline=False,
        )

    if ev.duplicate_warnings or ev.size_warnings:
        warn_lines = ev.duplicate_warnings + ev.size_warnings
        embed.add_field(
            name="Warnings",
            value=_join_bounded(warn_lines, max_chars=950, overflow_label="more warnings"),
            inline=False,
        )

    return embed


def _missing_channel_permissions(channel: Any, member: Any) -> list[str]:
    """Return human-readable names of required Disbott bot permissions missing on `channel`."""
    if channel is None or member is None or not hasattr(channel, "permissions_for"):
        return []
    try:
        perms = channel.permissions_for(member)
    except Exception:
        return []
    is_forum_or_thread = (
        getattr(channel, "parent_id", None) is not None
        or hasattr(channel, "threads")
        or str(getattr(channel, "type", "")).endswith(("forum", "thread"))
    )
    checks = [
        ("view_channel", "View Channel"),
        ("read_message_history", "Read Message History"),
        ("send_messages_in_threads" if is_forum_or_thread else "send_messages", "Send Messages in Threads" if is_forum_or_thread else "Send Messages"),
        ("embed_links", "Embed Links"),
        ("attach_files", "Attach Files"),
    ]
    return [label for attr, label in checks if not bool(getattr(perms, attr, True))]


def _build_status_text(entry: TrackedArchive, ev: ArchiveEvaluation) -> str:
    """Plain-text status fallback used when the bot lacks Embed Links permission."""
    lines = [ev.format_summary_text()]
    recent = [
        f"• `{entry.recorded_chunks[str(idx)]['filename']}` → {entry.recorded_chunks[str(idx)]['message_url']}"
        for idx in ev.uploaded_indices[-5:]
        if str(idx) in entry.recorded_chunks
    ]
    if recent:
        lines.append("**Recent Locations:**\n" + "\n".join(recent))
    return "\n\n".join(lines)[:1950]


def run_bot(config: AppConfig) -> None:
    """Start the Discord Tracker Bot blocking event loop (for CLI / run_bot.py)."""
    configure_logging(config.resolved_logs_dir())
    if not config.discord_bot_token:
        raise DiscordAuthError(
            "Cannot start Discord Tracker Bot without a Bot Token.",
            remediation="Configure your Discord Bot Token in Settings or config.json first.",
        )
    from .runner import BotProcessLock

    pid_lock = BotProcessLock(config.resolved_bot_data_dir() / "bot.pid")
    pid_lock.acquire()
    try:
        client = DisbottTrackerBot(config)
        client.run(config.discord_bot_token, log_handler=None)
    finally:
        pid_lock.release()
