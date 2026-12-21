"""Who counts as an uploader of backup files (audit H1 / N2).

Anyone who can post in the backup forum used to be able to register chunks and manifests, which
could make Disbott skip a real upload and then delete the only good local copy. Now only messages
from *trusted uploaders* are recorded, cleanup re-checks the recorded author, and purge only
deletes messages a trusted uploader posted.

Trusted uploaders are the Discord user IDs in ``AppConfig.trusted_uploader_ids``. When that list
is empty, the owner of the bot application (or its team members) is trusted instead: the person
who created the bot token is almost always the person running Disbott.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Iterable

_USER_ID_RE = re.compile(r"^\d{5,32}$")


def parse_user_ids(raw: Any) -> list[str]:
    """Parse Discord user IDs from a list or a comma/space separated string.

    Raises ValueError naming the first entry that is not a numeric Discord ID.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[\s,;]+", raw)
    elif isinstance(raw, (list, tuple, set, frozenset)):
        parts = [str(p) for p in raw]
    else:
        raise ValueError("Trusted uploader IDs must be a list or a comma-separated string.")
    out: list[str] = []
    for part in parts:
        cleaned = part.strip()
        if not cleaned:
            continue
        if not _USER_ID_RE.match(cleaned):
            raise ValueError(f"'{cleaned}' is not a Discord user ID (it should be a long number).")
        if cleaned not in out:
            out.append(cleaned)
    return out


def owner_ids_from_application(app: dict[str, Any] | None) -> set[str]:
    """Return the bot application's owner ID, or its team members' IDs for team-owned apps."""
    ids: set[str] = set()
    if not isinstance(app, dict):
        return ids
    team = app.get("team")
    if isinstance(team, dict) and team.get("members"):
        for member in team.get("members") or []:
            user = (member or {}).get("user") or {}
            uid = str(user.get("id") or "")
            # membership_state 2 = accepted
            if _USER_ID_RE.match(uid) and int((member or {}).get("membership_state", 2) or 2) == 2:
                ids.add(uid)
        return ids
    owner = app.get("owner") or {}
    uid = str(owner.get("id") or "")
    if _USER_ID_RE.match(uid):
        ids.add(uid)
    return ids


def resolve_trusted_ids(
    configured: Iterable[str],
    fetch_application: Callable[[], dict[str, Any]] | None = None,
) -> frozenset[str]:
    """Configured IDs if any, else the bot application's owner(s) (empty if that lookup fails)."""
    ids = {str(i) for i in configured if _USER_ID_RE.match(str(i))}
    if ids:
        return frozenset(ids)
    if fetch_application is None:
        return frozenset()
    try:
        return frozenset(owner_ids_from_application(fetch_application()))
    except Exception:
        return frozenset()


def _fetch_application(token: str) -> dict[str, Any]:
    from .discord_api import DiscordRestClient

    return DiscordRestClient(token).get_current_application()


def trusted_ids_for_config(config: Any, *, allow_network: bool = True) -> frozenset[str]:
    """Trusted uploader IDs for an ``AppConfig``: configured ones, else the bot owner via Discord REST."""
    configured = list(getattr(config, "trusted_uploader_ids", []) or [])
    token = str(getattr(config, "discord_bot_token", "") or "")
    fetch = None
    if allow_network and token and not configured:
        def fetch() -> dict[str, Any]:
            return _fetch_application(token)

    return resolve_trusted_ids(configured, fetch)


def rest_message_author_id(msg: dict[str, Any]) -> str | None:
    """Author user ID of a Discord REST message object, or None for bots/webhooks/unknown."""
    author = msg.get("author") or {}
    if author.get("bot") or msg.get("webhook_id"):
        return None
    uid = str(author.get("id") or "")
    return uid if _USER_ID_RE.match(uid) else None


def is_trusted_rest_message(msg: dict[str, Any], trusted: Iterable[str]) -> bool:
    uid = rest_message_author_id(msg)
    return uid is not None and uid in set(trusted)


NO_TRUSTED_UPLOADERS_HINT = (
    "No trusted uploader is known, so Discord uploads are being ignored. Add your Discord user ID "
    "under Settings -> Trusted uploader IDs (Discord: User Settings -> Advanced -> Developer Mode, "
    "then right-click your name -> Copy User ID)."
)
