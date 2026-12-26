"""Mission channel ownership validation (F2).

A mission can be restricted to one channel. Before this module existed the
dashboard accepted whatever id the browser sent, so an admin (or anyone able
to post to that route with a valid session) could bind a mission to a channel
in a *different* server, or to a channel id that doesn't exist at all. Either
way the mission silently never counts and the server it was meant for gets no
feedback beyond "saved".

How the check stays trustworthy:

* The guild is the one on the session (``get_session_guild_id``), never a
  ``guild_id`` from the request body — the client cannot aim the lookup.
* The channel list is fetched from Discord with the bot's own token for that
  guild, so membership *is* the ownership proof: an id from another guild is
  simply not in the list. Nothing is trusted from the client but the id, and
  the id is only ever compared as a string against the fetched list.
* The channel kind must be one the mission type can actually count in, using
  the shared rule in ``utils.mission_engine`` (``MISSION_CHANNEL_KINDS``) that
  the /mission_create slash command uses too — a text mission bound to a voice
  channel would never progress, on either surface.
* **Fail closed.** No bot token, Discord unreachable, a malformed payload, an
  unparseable channel type — every one of them refuses the write with an
  actionable 400. There is no "assume it's fine" branch: an unverified channel
  is never stored. The only non-Discord source is the explicit demo-login mode
  (``DASHBOARD_DEMO_LOGIN=1`` *and* the demo guild id), whose synthetic channel
  list is checked by the same code path.

Errors returned here are safe to show to a guild admin: they name the channel
and what to do about it, and never include the bot token or a stack trace.

Same shape as dashboard/utils/role_validation.py, deliberately: one shared
idea ("verify the Discord object belongs to this guild before storing it")
expressed the same way in both places.
"""
from __future__ import annotations

import os

import requests as _req

DISCORD_API = "https://discord.com/api/v10"
_TIMEOUT_SECONDS = 8
NO_TOKEN = "BOT_TOKEN not configured"

# Discord channel types we accept, keyed to the abstract kinds in
# utils.mission_engine.MISSION_CHANNEL_KINDS.
# https://discord.com/developers/docs/resources/channel#channel-object-channel-types
KIND_BY_TYPE = {
    0: "text",
    2: "voice",
    5: "announcement",
    10: "thread",
    11: "thread",
    12: "thread",
    13: "stage",
    15: "forum",
    16: "media",
}
CATEGORY_TYPE = 4

_TYPE_LABEL = {
    0: "a text channel",
    2: "a voice channel",
    5: "an announcement channel",
    10: "a thread",
    11: "a thread",
    12: "a thread",
    13: "a stage channel",
    15: "a forum channel",
    16: "a media channel",
}


def _demo_channels() -> list[dict]:
    """Channels the demo-login mode pretends the demo guild has.

    Kept in step with dashboard/api/core.py's demo branch: if the picker can
    show a channel in demo mode, creating a mission on it must still work
    without a Discord token. This is the demo deployment's own channel list —
    it is not a bypass for any real guild, and it is checked below like any
    other list (the id must be in it and the kind must be usable).
    """
    return [
        {"id": "980000000000000001", "name": "general", "type": 0},
        {"id": "980000000000000002", "name": "announcements", "type": 5},
    ]


def _demo_mode(guild_id) -> bool:
    return (os.getenv("DASHBOARD_DEMO_LOGIN") == "1"
            and str(guild_id) == os.getenv("DASHBOARD_DEMO_GUILD_ID",
                                           "900000000000000001"))


def fetch_guild_channels(guild_id) -> tuple[list[dict] | None, str | None]:
    """``(channels, error)`` for the guild the session already belongs to.

    Uses the same process-local TTL cache as /api/guild/channels (kind
    "channels"), so validating a create costs no extra Discord call when the
    page has just loaded its picker. A missing token is an error, not a
    reason to skip validation.
    """
    bot_token = os.getenv("DISCORD_TOKEN", "").strip()
    if not bot_token:
        if _demo_mode(guild_id):
            return _demo_channels(), None
        return None, NO_TOKEN

    from dashboard.utils.discord_guild_cache import get_or_load

    def load():
        try:
            resp = _req.get(
                f"{DISCORD_API}/guilds/{guild_id}/channels",
                headers={"Authorization": f"Bot {bot_token}"},
                timeout=_TIMEOUT_SECONDS,
            )
            if resp.status_code != 200:
                return (None, f"Discord {resp.status_code}"), False
            payload = resp.json()
            if not isinstance(payload, list) or any(
                    not isinstance(ch, dict) or "id" not in ch
                    for ch in payload):
                return (None, "Malformed channels payload"), False
            return (payload, None), True
        except Exception as exc:                      # noqa: BLE001 — never leak
            return (None, f"Network error ({type(exc).__name__})"), False

    return get_or_load("channels", guild_id, bot_token, load)


def validate_mission_channel(guild_id, channel_id, mission_type) -> tuple[bool, str | None]:
    """``(ok, error)`` for binding a mission to ``channel_id``.

    * empty / None channel means "any channel" — valid, nothing to check
    * a mission type that isn't channel-bound is not checked (nothing stored)
    * otherwise the id must exist in THIS guild and be a usable kind, and every
      failure — including "couldn't ask Discord" — is a refusal
    """
    if channel_id in (None, ""):
        return True, None

    str_channel = str(channel_id).strip()
    if not str_channel:
        return True, None
    if not str_channel.isascii() or not str_channel.isdigit() or int(str_channel) <= 0:
        return False, "The selected channel is not a valid channel ID."

    from utils.mission_engine import channel_kind_allowed, expected_channel_kinds
    mtype = str(mission_type or "").strip().lower()
    allowed_kinds = expected_channel_kinds(mtype)
    if not allowed_kinds:
        # Not channel-bound (daily_completions) or not a known type yet: the
        # engine's own validation answers for the type, and no channel is
        # stored for a non-channel-bound mission.
        return True, None

    channels, err = fetch_guild_channels(guild_id)
    if err:
        if err == NO_TOKEN:
            return False, (
                "A channel restriction cannot be verified right now: the "
                "dashboard has no bot token, so it cannot confirm that channel "
                "belongs to this server. Nothing was saved — remove the "
                "channel restriction or configure the bot token first.")
        return False, (f"Unable to verify that channel with Discord ({err}). "
                       f"Nothing was saved — try again in a moment.")

    by_id = {str(ch.get("id")): ch for ch in (channels or [])}
    channel = by_id.get(str_channel)
    if channel is None:
        return False, ("That channel was not found in this server. "
                       "Pick a channel from the list.")

    try:
        raw_type = int(channel.get("type"))
    except (TypeError, ValueError):
        raw_type = -1
    if raw_type == CATEGORY_TYPE:
        return False, "A category cannot be used as a mission channel."
    kind = KIND_BY_TYPE.get(raw_type)
    name = channel.get("name") or "That channel"
    if kind is None:
        return False, (f"Mission channels must be a text, announcement, forum, "
                       f"media, voice or stage channel — {name} is "
                       f"{_TYPE_LABEL.get(raw_type, 'an unsupported channel type')}.")
    if kind == "thread":
        return False, (f"{name} is a thread. Pick its parent channel — a thread "
                       f"counts as part of that channel's activity.")
    if not channel_kind_allowed(mtype, kind):
        wants_voice = "voice_minutes" in (mtype,)
        if wants_voice:
            return False, (f"This mission counts voice minutes, so it must point "
                           f"at a voice or stage channel — {name} is "
                           f"{_TYPE_LABEL.get(raw_type, 'another channel type')}.")
        return False, (f"This mission counts messages/words, so it must point "
                       f"at a text, announcement, forum or media channel — "
                       f"{name} is {_TYPE_LABEL.get(raw_type, 'another channel type')}.")
    return True, None
