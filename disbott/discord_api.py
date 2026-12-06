"""Discord REST API client for verifying channels and refreshing expiring CDN URLs."""

from __future__ import annotations

import logging
import re
from typing import Any, Iterator
from urllib.parse import quote, urlparse

import requests

from .exceptions import (
    DiscordAPIError,
    DiscordAuthError,
    DiscordNotFoundError,
    DiscordRateLimitError,
)
from .logging_utils import register_secret
from .retry import RetryPolicy, execute_with_retry

DISCORD_CDN_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})
_DISCORD_CDN_HOSTS = DISCORD_CDN_HOSTS
_LOG = logging.getLogger("disbott.discord_api")
_BASE_URL = "https://discord.com/api/v10"

# View Channels (1024) + Send Messages (2048) + Embed Links (16384)
# + Attach Files (32768) + Read Message History (65536) + Send Messages in Threads (274877906944)
DISCORD_BOT_PERMISSIONS = 274878024704

_CHANNEL_URL_RE = re.compile(
    r"https?://(?:(?:ptb|canary)\.)?(?:discord|discordapp)\.com/channels/(\d+|@me)/(\d+)(?:/threads/(\d+)|/(\d+))?",
    re.IGNORECASE,
)
_STRICT_DISCORD_NAV_URL_RE = re.compile(
    r"^https://discord\.com/channels/\d+/\d+(?:/threads/\d+)?$"
)
_STRICT_DISCORD_PERMALINK_RE = re.compile(
    r"^https://discord\.com/channels/\d+/\d+(?:/threads/\d+|/\d+)?$"
)
_SNOWFLAKE_RE = re.compile(r"^\d{1,32}$")


def _validate_snowflake(value: str, field_name: str) -> str:
    cleaned = str(value or "").strip()
    if not _SNOWFLAKE_RE.match(cleaned):
        raise DiscordAPIError(
            f"Invalid Discord {field_name}: '{cleaned}' (must be a numeric ID).",
            code="ERR_DISCORD_INVALID_ID",
            remediation="Verify your numeric Channel ID, Guild ID, or Message ID.",
        )
    return cleaned


def validate_snowflake(value: str, field_name: str) -> str:
    """Validate that a Discord Guild/Channel/Message ID is a numeric snowflake."""
    return _validate_snowflake(value, field_name)


def validate_discord_cdn_url(url: str, *, allow_insecure_localhost: bool = False) -> str:
    """Validate that url is an HTTPS Discord CDN attachment URL (never arbitrary hosts or file://)."""
    cleaned = str(url or "").strip()
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if allow_insecure_localhost and scheme in ("http", "https") and host in ("127.0.0.1", "localhost"):
        return cleaned
    if scheme != "https" or host not in DISCORD_CDN_HOSTS:
        raise DiscordAPIError(
            f"Refusing untrusted attachment URL (scheme={parsed.scheme!r}, host={parsed.hostname!r}).",
            code="ERR_UNSAFE_URL",
            retryable=False,
            remediation="Ensure attachment URLs are valid https://cdn.discordapp.com or https://media.discordapp.net links.",
        )
    return cleaned


def parse_discord_url_details(text: str) -> tuple[str, str, str | None] | None:
    """Extract (guild_id, channel_id, thread_id) from a Discord channel, thread, or message URL."""
    match = _CHANNEL_URL_RE.search(text.strip())
    if not match:
        return None
    guild_id = "" if match.group(1) == "@me" else match.group(1)
    channel_id = match.group(2)
    thread_id = match.group(3)
    return guild_id, channel_id, thread_id


def parse_discord_channel_url(text: str) -> tuple[str, str] | None:
    """Extract (guild_id, channel_id) from a Discord channel, thread, or message URL, or None."""
    details = parse_discord_url_details(text)
    if details is None:
        return None
    return details[0], details[1]


def validate_discord_channel_url(url: str) -> str:
    """Strictly allowlist canonical https://discord.com/channels/<guild>/<channel>(/threads/<thread>)? URLs."""
    cleaned = str(url or "").strip()
    if not _STRICT_DISCORD_NAV_URL_RE.match(cleaned):
        raise DiscordAPIError(
            f"Refusing untrusted or malformed Discord URL: '{cleaned}'",
            code="ERR_UNSAFE_URL",
            remediation="Provide a valid https://discord.com/channels/<guild_id>/<forum_id> link.",
        )
    return cleaned


def validate_discord_permalink_url(url: str) -> str:
    """Strictly allowlist canonical Discord channel, thread, or message permalinks."""
    cleaned = str(url or "").strip()
    if not _STRICT_DISCORD_PERMALINK_RE.match(cleaned):
        raise DiscordAPIError(
            f"Refusing untrusted or malformed Discord permalink URL: '{cleaned}'",
            code="ERR_UNSAFE_URL",
            remediation="Provide a valid https://discord.com/channels/<guild_id>/<channel_id>/<message_id> link.",
        )
    return cleaned


def build_bot_invite_url(application_id: str, permissions: int = DISCORD_BOT_PERMISSIONS) -> str:
    """Build the OAuth2 bot invite URL with Disbott's required permissions & slash-command scope."""
    client_id = quote(application_id.strip())
    return (
        f"https://discord.com/oauth2/authorize?client_id={client_id}"
        f"&permissions={int(permissions)}&scope=bot%20applications.commands"
    )


class DiscordRestClient:
    """Thin REST client using an official Bot Token to inspect channel messages."""

    def __init__(self, bot_token: str, *, base_url: str = _BASE_URL, timeout: float = 20.0) -> None:
        if not bot_token:
            raise DiscordAuthError(
                "Discord Bot Token is not configured.",
                remediation="Enter your Discord Bot Token in Settings or config.json.",
            )
        register_secret(bot_token)
        self.bot_token = bot_token
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bot {bot_token}",
                "User-Agent": "Disbott/1.0 (Windows Archive Tracker)",
            }
        )

    def _request_json(self, method: str, path: str) -> Any:
        url = f"{self.base_url}{path}"

        def _do_req() -> Any:
            try:
                resp = self.session.request(method, url, timeout=self.timeout)
            except requests.RequestException as exc:
                raise DiscordAPIError(
                    f"Network error contacting Discord API ({path}): {exc}",
                    retryable=True,
                    remediation="Verify internet connectivity and retry.",
                ) from exc

            if resp.status_code == 429:
                retry_after = 5.0
                try:
                    retry_after = float(resp.json().get("retry_after", retry_after))
                except Exception:
                    header_val = resp.headers.get("Retry-After")
                    if header_val:
                        retry_after = float(header_val)
                raise DiscordRateLimitError(
                    f"Discord API rate limit hit on {path}.",
                    status_code=429,
                    retry_after=retry_after,
                    retryable=True,
                    remediation=f"Wait {retry_after:.1f}s for Discord rate-limit cooldown.",
                )

            if resp.status_code in (401, 403):
                raise DiscordAuthError(
                    f"Discord rejected Bot credentials or channel permissions (HTTP {resp.status_code}).",
                    status_code=resp.status_code,
                    remediation=(
                        "Check that your Bot Token is valid and the bot has View Channel & "
                        "Read Message History permissions in the target channel."
                    ),
                )

            if resp.status_code == 404:
                raise DiscordNotFoundError(
                    f"Discord resource not found: {path} (HTTP 404).",
                    status_code=404,
                    remediation="The message or channel may have been deleted or the ID is incorrect.",
                )

            if resp.status_code >= 500:
                raise DiscordAPIError(
                    f"Discord server error HTTP {resp.status_code} on {path}.",
                    status_code=resp.status_code,
                    retryable=True,
                )

            if not resp.ok:
                raise DiscordAPIError(
                    f"Discord API error HTTP {resp.status_code}: {resp.text[:300]}",
                    status_code=resp.status_code,
                )

            if resp.status_code == 204 or not resp.content:
                return None
            return resp.json()

        return execute_with_retry(
            _do_req,
            policy=RetryPolicy(max_attempts=4, base_delay=2.0),
            operation_name=f"Discord {method} {path}",
        )

    def verify_channel_access(self, channel_id: str) -> dict[str, Any]:
        """Verify bot token validity and read access to the configured channel."""
        cid = _validate_snowflake(channel_id, "channel_id")
        return self._request_json("GET", f"/channels/{cid}")

    def verify_forum_channel_access(self, channel_id: str) -> dict[str, Any]:
        """Verify channel access and resolve parent Forum channel if channel_id is a thread."""
        ch = self.verify_channel_access(channel_id)
        ch_type = ch.get("type")
        if ch_type is not None and int(ch_type) in (11, 12) and ch.get("parent_id"):
            parent = self.verify_channel_access(str(ch["parent_id"]))
            enriched = dict(parent)
            enriched["_resolved_from_thread"] = {
                "id": str(ch.get("id", channel_id)),
                "name": str(ch.get("name", channel_id)),
                "type": int(ch_type),
            }
            return enriched
        return ch

    def get_current_application(self) -> dict[str, Any]:
        """Fetch current bot application metadata (including application id)."""
        return self._request_json("GET", "/oauth2/applications/@me")

    def get_bot_user(self) -> dict[str, Any]:
        """Fetch current bot user profile (@me)."""
        return self._request_json("GET", "/users/@me")

    def list_guilds(self) -> list[dict[str, Any]]:
        """List all Discord servers (guilds) that this bot has been invited to."""
        data = self._request_json("GET", "/users/@me/guilds")
        return list(data) if isinstance(data, list) else []

    def list_guild_text_channels(self, guild_id: str, *, forum_only: bool = False) -> list[dict[str, Any]]:
        """List text-capable channels in guild_id sorted by position with category labels."""
        gid = _validate_snowflake(guild_id, "guild_id")
        raw = self._request_json("GET", f"/guilds/{gid}/channels")
        if not isinstance(raw, list):
            return []
        categories = {
            str(ch["id"]): str(ch.get("name", ""))
            for ch in raw
            if ch.get("type") == 4 and ch.get("id")
        }
        allowed_types = (15, 16) if forum_only else (0, 5, 15, 16)
        text_channels = [ch for ch in raw if ch.get("type") in allowed_types]
        text_channels.sort(key=lambda ch: (int(ch.get("position", 0)), str(ch.get("name", ""))))
        enriched: list[dict[str, Any]] = []
        for ch in text_channels:
            parent_id = ch.get("parent_id")
            cat_name = categories.get(str(parent_id), "") if parent_id else ""
            ch_type = int(ch.get("type", 0))
            enriched.append(
                {
                    "id": str(ch["id"]),
                    "name": str(ch.get("name", ch["id"])),
                    "category": cat_name,
                    "type": ch_type,
                    "kind": "forum" if ch_type in (15, 16) else "text",
                }
            )
        return enriched

    def discover_servers_and_channels(self, *, forum_only: bool = False) -> dict[str, Any]:
        """Return bot identity, invite URL, and all accessible servers with text/forum channels."""
        app = self.get_current_application()
        bot_user = self.get_bot_user()
        app_id = str(app.get("id") or bot_user.get("id") or "")
        bot_name = str(bot_user.get("username") or app.get("name") or "DisbottBot")
        invite_url = build_bot_invite_url(app_id) if app_id else ""

        guilds_out: list[dict[str, Any]] = []
        for g in self.list_guilds():
            gid = str(g["id"])
            gname = str(g.get("name", gid))
            try:
                channels = self.list_guild_text_channels(gid, forum_only=forum_only)
            except DiscordAPIError as exc:
                channels = []
                _LOG.warning("Could not list channels for guild %s (%s): %s", gname, gid, exc)
            guilds_out.append({"id": gid, "name": gname, "channels": channels})

        return {
            "application_id": app_id,
            "bot_username": bot_name,
            "invite_url": invite_url,
            "guilds": guilds_out,
        }

    def get_message(self, channel_id: str, message_id: str) -> dict[str, Any]:
        """Fetch a channel message to obtain fresh signed CDN attachment URLs."""
        cid = _validate_snowflake(channel_id, "channel_id")
        mid = _validate_snowflake(message_id, "message_id")
        return self._request_json("GET", f"/channels/{cid}/messages/{mid}")

    def list_channel_messages(
        self,
        channel_id: str,
        *,
        limit: int = 100,
        before: str | None = None,
    ) -> list[dict[str, Any]]:
        """List messages in a Discord channel or thread (newest first, capped 1..100 per call)."""
        cid = _validate_snowflake(channel_id, "channel_id")
        capped = min(max(1, int(limit)), 100)
        path = f"/channels/{cid}/messages?limit={capped}"
        if before:
            path += f"&before={_validate_snowflake(before, 'before')}"
        data = self._request_json("GET", path)
        return list(data) if isinstance(data, list) else []

    def iter_channel_messages(self, channel_id: str, *, max_messages: int = 10_000) -> Iterator[dict[str, Any]]:
        """Yield every message in a channel/thread (newest first), paging 100 at a time."""
        before: str | None = None
        yielded = 0
        while yielded < max_messages:
            page = self.list_channel_messages(channel_id, limit=100, before=before)
            if not page:
                return
            for msg in page:
                yield msg
                yielded += 1
            if len(page) < 100:
                return
            before = str(page[-1].get("id") or "")
            if not before:
                return

    def list_forum_threads(self, guild_id: str, forum_channel_id: str) -> list[dict[str, Any]]:
        """Return active and public archived threads belonging to forum_channel_id."""
        gid = _validate_snowflake(guild_id, "guild_id")
        fid = _validate_snowflake(forum_channel_id, "forum_channel_id")
        seen: dict[str, dict[str, Any]] = {}
        try:
            active = self._request_json("GET", f"/guilds/{gid}/threads/active")
            for th in (active or {}).get("threads", []):
                if str(th.get("parent_id", "")) == fid and th.get("id"):
                    seen[str(th["id"])] = th
        except DiscordAPIError as exc:
            _LOG.warning("Active thread listing failed for guild %s: %s", gid, exc)
        # Forum posts auto-archive after inactivity, so older backups live here. Page through all of them.
        before: str | None = None
        for _page in range(200):
            path = f"/channels/{fid}/threads/archived/public?limit=100"
            if before:
                path += f"&before={quote(before, safe='')}"
            try:
                archived = self._request_json("GET", path) or {}
            except DiscordAPIError as exc:
                _LOG.warning("Archived thread listing failed for forum %s: %s", fid, exc)
                break
            threads = archived.get("threads", []) or []
            for th in threads:
                if th.get("id"):
                    seen[str(th["id"])] = th
            stamps = [
                str((th.get("thread_metadata") or {}).get("archive_timestamp") or "")
                for th in threads
            ]
            stamps = [st for st in stamps if st]
            if not archived.get("has_more") or not stamps or min(stamps) == before:
                break
            before = min(stamps)
        return list(seen.values())

    def fetch_attachment_bytes(self, url: str, *, max_bytes: int = 5 * 1024 * 1024) -> bytes:
        """Download a small Discord attachment (e.g. a .staging.json) from the Discord CDN."""
        current_url = validate_discord_cdn_url(url)
        try:
            for _hop in range(4):
                with requests.get(current_url, stream=True, timeout=self.timeout, allow_redirects=False) as resp:
                    if 300 <= resp.status_code < 400:
                        loc = resp.headers.get("Location")
                        if not loc:
                            raise DiscordAPIError("Redirect without Location from Discord CDN.", retryable=False)
                        current_url = validate_discord_cdn_url(loc)
                        continue
                    resp.raise_for_status()
                    buf = bytearray()
                    for block in resp.iter_content(chunk_size=64 * 1024):
                        buf.extend(block)
                        if len(buf) > max_bytes:
                            raise DiscordAPIError("Attachment is larger than expected; skipping.", retryable=False)
                    return bytes(buf)
            raise DiscordAPIError("Too many redirects downloading Discord attachment.", retryable=False)
        except DiscordAPIError:
            raise
        except requests.RequestException as exc:
            raise DiscordAPIError(f"Failed to download attachment: {exc}", retryable=True) from exc

    def resolve_attachment_url(
        self,
        channel_id: str,
        message_id: str,
        expected_filename: str,
    ) -> str:
        """Look up a specific attachment's current fresh CDN URL from its Discord message."""
        msg = self.get_message(channel_id, message_id)
        for att in msg.get("attachments", []):
            if att.get("filename") == expected_filename and att.get("url"):
                return str(att["url"])
        raise DiscordNotFoundError(
            f"Attachment '{expected_filename}' was not found inside message {message_id}.",
            status_code=404,
            remediation="Verify the file was not removed from the Discord message.",
        )

    def delete_message(self, channel_id: str, message_id: str) -> bool:
        """Delete a single Discord message. Returns True if deleted, False if already missing (404)."""
        cid = _validate_snowflake(channel_id, "channel_id")
        mid = _validate_snowflake(message_id, "message_id")
        try:
            self._request_json("DELETE", f"/channels/{cid}/messages/{mid}")
            return True
        except DiscordNotFoundError:
            return False

    def delete_channel_or_thread(self, channel_id: str) -> bool:
        """Delete a Discord channel or Forum thread/post. Returns True if deleted, False if already missing (404)."""
        cid = _validate_snowflake(channel_id, "channel_id")
        try:
            self._request_json("DELETE", f"/channels/{cid}")
            return True
        except DiscordNotFoundError:
            return False
