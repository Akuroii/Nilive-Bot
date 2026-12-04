"""Persistent Discord runtime for Action Select Menus and Action Sets.

Action Select Menus are Discord String Select Menus (custom_id prefix ``act_sel_``)
whose options execute configured Action Sets. They are completely separate from
Role Select Menus (``rr_sel_``) and never modify member roles.
"""
from __future__ import annotations

import asyncio
import traceback
from typing import Any, Awaitable, Callable

import discord
from discord.ext import commands

from utils.action_menus import (
    ACTION_SELECT_CUSTOM_ID_PREFIX,
    CUSTOM_EMOJI_RE,
    get_action_set,
    get_published_action_menu_binding,
    list_all_published_action_menu_rows,
    parse_action_select_custom_id,
    validate_action_set_payload,
    validate_published_binding_record,
)


def build_allowed_mentions(allow_role_mentions: bool) -> discord.AllowedMentions:
    """Construct explicit Discord AllowedMentions for Action Set messages.

    ``@everyone`` and ``@here`` are ALWAYS disabled. Role mentions are enabled
    only when ``allow_role_mentions`` is explicitly True for that action.
    """
    return discord.AllowedMentions(
        everyone=False,
        users=True,
        roles=bool(allow_role_mentions),
        replied_user=False,
    )


async def _send_safe_ephemeral(interaction: discord.Interaction, content: str) -> None:
    """Best-effort ephemeral notification without risking unhandled exceptions."""
    safe_mentions = discord.AllowedMentions.none()
    try:
        if interaction.response.is_done():
            await interaction.followup.send(
                content=content,
                ephemeral=True,
                allowed_mentions=safe_mentions,
            )
        else:
            await interaction.response.send_message(
                content=content,
                ephemeral=True,
                allowed_mentions=safe_mentions,
            )
    except Exception as exc:
        print(f"[ACTION_MENUS] Failed to send ephemeral response: {type(exc).__name__}: {exc}")


async def _record_runtime_error(source: str, tb: str) -> None:
    try:
        from cogs.health import record_error
        await record_error(source, tb)
    except Exception:
        pass


# ── Extensible Action Type Registry ────────────────────────────────────

ActionHandler = Callable[[discord.Interaction, dict[str, Any]], Awaitable[None]]


async def _execute_send_message(interaction: discord.Interaction, action: dict[str, Any]) -> None:
    message = str(action["message"])
    is_public = bool(action.get("public", False))
    allow_role_mentions = bool(action.get("allow_role_mentions", False))
    allowed_mentions = build_allowed_mentions(allow_role_mentions)

    if not interaction.response.is_done():
        await interaction.response.send_message(
            content=message,
            ephemeral=not is_public,
            allowed_mentions=allowed_mentions,
        )
    else:
        await interaction.followup.send(
            content=message,
            ephemeral=not is_public,
            allowed_mentions=allowed_mentions,
        )


ACTION_HANDLERS: dict[str, ActionHandler] = {
    "send_message": _execute_send_message,
}


async def execute_action_set(
    interaction: discord.Interaction,
    action_set: dict[str, Any],
) -> bool:
    """Execute all actions in an Action Set sequentially in configured order.

    Returns True if all actions succeeded, False if validation failed or a step
    errored (partial failures are reported honestly without claiming rollback).
    """
    validated, err = validate_action_set_payload(action_set, require_id=True)
    if err or not validated:
        print(f"[ACTION_MENUS] Refusing to execute invalid Action Set: {err}")
        await _send_safe_ephemeral(
            interaction,
            "⚠️ The configured Action Set is invalid or malformed. Please contact a server administrator.",
        )
        return False

    actions = validated["actions"]
    completed_count = 0
    for idx, action in enumerate(actions):
        action_type = action["type"]
        handler = ACTION_HANDLERS.get(action_type)
        if handler is None:
            print(f"[ACTION_MENUS] Unsupported action type '{action_type}' in set '{validated['id']}'")
            if completed_count > 0:
                await _send_safe_ephemeral(
                    interaction,
                    f"⚠️ Action #{idx + 1} uses an unsupported action type. "
                    f"Earlier message(s) were already sent; remaining actions were stopped.",
                )
            else:
                await _send_safe_ephemeral(
                    interaction,
                    "⚠️ This option's configured action type is not supported. Please contact a server administrator.",
                )
            return False

        try:
            await handler(interaction, action)
            completed_count += 1
        except Exception as exc:
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            print(
                f"[ACTION_MENUS] Action #{idx + 1} ({action_type}) failed for set "
                f"'{validated['id']}': {type(exc).__name__}: {exc}"
            )
            await _record_runtime_error(f"action_menus:{validated['id']}", tb)
            if completed_count > 0:
                await _send_safe_ephemeral(
                    interaction,
                    f"⚠️ Action #{idx + 1} failed to execute. "
                    f"Earlier message(s) were already sent; remaining actions were stopped.",
                )
            else:
                await _send_safe_ephemeral(
                    interaction,
                    "⚠️ Failed to execute the configured action. Please contact a server administrator.",
                )
            return False

    return True


async def execute_action_select_interaction(
    interaction: discord.Interaction,
    *,
    message_id: int | None,
    custom_id: str,
    selected_values: list[str] | tuple[str, ...],
    db_path: str | None = None,
) -> bool:
    """Resolve the selected option to its guild-scoped Action Set and execute it."""
    guild = getattr(interaction, "guild", None)
    guild_id = getattr(guild, "id", None) or getattr(interaction, "guild_id", None)
    if not guild_id:
        await _send_safe_ephemeral(
            interaction,
            "⚠️ This menu can only be used inside a server.",
        )
        return False
    guild_id = int(guild_id)

    if not selected_values:
        await _send_safe_ephemeral(interaction, "⚠️ No option was selected.")
        return False
    selected_value = str(selected_values[0])

    parsed_msg_id, parsed_row_idx = parse_action_select_custom_id(custom_id)
    resolved_message_id = int(message_id) if message_id else parsed_msg_id
    if not resolved_message_id:
        await _send_safe_ephemeral(
            interaction,
            "⚠️ Unable to identify this menu message. Please contact a server administrator.",
        )
        return False

    try:
        binding = await get_published_action_menu_binding(
            guild_id, resolved_message_id, db_path=db_path
        )
    except Exception as exc:
        print(
            f"[ACTION_MENUS] DB error loading binding for guild={guild_id} "
            f"message={resolved_message_id}: {exc}"
        )
        await _send_safe_ephemeral(
            interaction,
            "⚠️ Could not load this menu's configuration right now. Please try again later.",
        )
        return False

    if not binding:
        await _send_safe_ephemeral(
            interaction,
            "⚠️ This Action Select Menu is no longer configured or active.",
        )
        return False

    # Match the exact menu row on this message by custom_id (fallback: row_index for draft IDs)
    target_menu = None
    for menu in binding["menus"]:
        if menu["custom_id"] == custom_id:
            target_menu = menu
            break
    if target_menu is None and parsed_row_idx is not None and "_draft_" in custom_id:
        for menu in binding["menus"]:
            if int(menu["row_index"]) == parsed_row_idx:
                target_menu = menu
                break

    if target_menu is None:
        await _send_safe_ephemeral(
            interaction,
            "⚠️ This Action Select Menu configuration could not be found.",
        )
        return False

    # Match ONLY the exact selected option value in this menu
    target_option = None
    for opt in target_menu["options"]:
        if opt["value"] == selected_value:
            target_option = opt
            break

    if target_option is None:
        await _send_safe_ephemeral(
            interaction,
            "⚠️ That menu option is no longer configured.",
        )
        return False

    action_set_id = target_option["action_set_id"]
    try:
        action_set = await get_action_set(guild_id, action_set_id, db_path=db_path)
    except Exception as exc:
        print(
            f"[ACTION_MENUS] DB error loading Action Set '{action_set_id}' "
            f"for guild={guild_id}: {exc}"
        )
        await _send_safe_ephemeral(
            interaction,
            "⚠️ Could not load the action for this option right now. Please try again later.",
        )
        return False

    if not action_set:
        await _send_safe_ephemeral(
            interaction,
            "⚠️ The Action Set assigned to this option is missing or has been deleted. "
            "Please contact a server administrator.",
        )
        return False

    return await execute_action_set(interaction, action_set)


def _to_partial_emoji(raw_emoji: str | None) -> discord.PartialEmoji | None:
    if not raw_emoji:
        return None
    s = str(raw_emoji).strip()
    if not s:
        return None
    m = CUSTOM_EMOJI_RE.match(s)
    if m:
        return discord.PartialEmoji(
            name=m.group(2),
            id=int(m.group(3)),
            animated=bool(m.group(1)),
        )
    try:
        return discord.PartialEmoji.from_str(s)
    except Exception:
        return None


class ActionSelect(discord.ui.Select):
    """Persistent Discord String Select component for a single Action Select Menu row."""

    def __init__(
        self,
        *,
        guild_id: int,
        message_id: int,
        menu_config: dict[str, Any],
        db_path: str | None = None,
    ):
        self.guild_id = int(guild_id)
        self.message_id = int(message_id)
        self.db_path = db_path
        self.option_action_map: dict[str, str] = {}

        discord_options: list[discord.SelectOption] = []
        for opt in menu_config["options"][:25]:
            self.option_action_map[opt["value"]] = opt["action_set_id"]
            discord_options.append(
                discord.SelectOption(
                    label=opt["label"][:100],
                    value=opt["value"][:100],
                    description=opt.get("description", None),
                    emoji=_to_partial_emoji(opt.get("emoji")),
                )
            )

        super().__init__(
            custom_id=menu_config["custom_id"],
            placeholder=menu_config.get("placeholder") or "Choose an option...",
            min_values=1,
            max_values=1,
            options=discord_options,
            row=min(max(int(menu_config["row_index"]), 0), 4),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await execute_action_select_interaction(
            interaction,
            message_id=self.message_id,
            custom_id=self.custom_id,
            selected_values=list(self.values),
            db_path=self.db_path,
        )


class ActionMenuView(discord.ui.View):
    """Persistent (timeout=None) View holding all Action Select Menus for one message."""

    def __init__(self, binding: dict[str, Any], *, db_path: str | None = None):
        super().__init__(timeout=None)
        self.guild_id = int(binding["guild_id"])
        self.message_id = int(binding["message_id"])
        self.custom_ids: list[str] = []

        for menu_cfg in binding["menus"]:
            select = ActionSelect(
                guild_id=self.guild_id,
                message_id=self.message_id,
                menu_config=menu_cfg,
                db_path=db_path,
            )
            self.add_item(select)
            self.custom_ids.append(menu_cfg["custom_id"])

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
    ) -> None:
        tb = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        print(f"[ACTION_MENUS] Unhandled View error on message {self.message_id}: {tb}")
        await _record_runtime_error(f"action_menus:view:{self.message_id}", tb)
        await _send_safe_ephemeral(
            interaction,
            "⚠️ Something went wrong processing that selection. The error has been logged.",
        )


class ActionMenus(commands.Cog):
    """Restores persistent Action Select Menu views and handles newly published menus."""

    def __init__(self, bot: commands.Bot, *, db_path: str | None = None):
        self.bot = bot
        self._db_path = db_path
        self._restore_lock = asyncio.Lock()
        self._registered_custom_ids: set[str] = set()

    def _is_custom_id_tracked(self, custom_id: str, message_id: int | None = None) -> bool:
        if custom_id in self._registered_custom_ids:
            return True
        view_store = getattr(getattr(self.bot, "_connection", None), "_view_store", None)
        views_map = getattr(view_store, "_views", None)
        if isinstance(views_map, dict):
            key = (discord.ComponentType.select.value, custom_id)
            if key in (views_map.get(None) or {}):
                return True
            if message_id is not None and key in (views_map.get(message_id) or {}):
                return True
        return False

    async def restore_views(self) -> dict[str, int]:
        """Restore persistent views for all published Action Select Menu messages.

        Idempotent on repeated ``on_ready`` calls and isolated per message so one
        malformed binding never stops other menus from restoring.
        """
        async with self._restore_lock:
            stats = {"restored_messages": 0, "restored_menus": 0, "skipped_malformed": 0}
            try:
                raw_rows = await list_all_published_action_menu_rows(db_path=self._db_path)
            except Exception as exc:
                print(f"[ACTION_MENUS] Failed to read published bindings on startup: {exc}")
                return stats

            for guild_id, key, raw_val in raw_rows:
                try:
                    binding = validate_published_binding_record(
                        raw_val, expected_guild_id=guild_id
                    )
                    if not binding:
                        print(
                            f"[ACTION_MENUS] Skipping malformed binding guild={guild_id} key={key}"
                        )
                        stats["skipped_malformed"] += 1
                        continue

                    binding_cids = [m["custom_id"] for m in binding["menus"]]
                    if binding_cids and all(cid in self._registered_custom_ids for cid in binding_cids):
                        continue

                    view = ActionMenuView(binding, db_path=self._db_path)
                    # Register with message_id=None so custom_id (which already
                    # embeds message_id & row_index) dispatches cleanly without
                    # overwriting ReactionRoles' _synced_message_views[message_id].
                    self.bot.add_view(view)
                    for cid in view.custom_ids:
                        self._registered_custom_ids.add(cid)
                    stats["restored_messages"] += 1
                    stats["restored_menus"] += len(view.custom_ids)
                except Exception as exc:
                    print(
                        f"[ACTION_MENUS] Failed restoring binding guild={guild_id} "
                        f"key={key}: {type(exc).__name__}: {exc}"
                    )
                    stats["skipped_malformed"] += 1

            print(
                f"[ACTION_MENUS] Restored {stats['restored_menus']} menu(s) across "
                f"{stats['restored_messages']} message(s) "
                f"(skipped {stats['skipped_malformed']} malformed)."
            )
            return stats

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await self.restore_views()

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Fallback dispatcher for menus published from the dashboard after bot startup."""
        if interaction.type != discord.InteractionType.component:
            return
        if interaction.response.is_done():
            return
        data = interaction.data or {}
        custom_id = str(data.get("custom_id") or "")
        if not custom_id.startswith(ACTION_SELECT_CUSTOM_ID_PREFIX):
            return

        message = getattr(interaction, "message", None)
        message_id = getattr(message, "id", None)
        if not message_id:
            parsed_msg_id, _ = parse_action_select_custom_id(custom_id)
            message_id = parsed_msg_id

        # If a persistent ActionMenuView is already registered for this custom_id,
        # discord.py's ViewStore dispatches ActionSelect.callback directly — do not double-run.
        if self._is_custom_id_tracked(custom_id, message_id):
            return

        values = data.get("values") or []
        try:
            await execute_action_select_interaction(
                interaction,
                message_id=message_id,
                custom_id=custom_id,
                selected_values=list(values),
                db_path=self._db_path,
            )
        except Exception as exc:
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            print(f"[ACTION_MENUS] Unhandled fallback interaction error: {tb}")
            await _record_runtime_error("action_menus:on_interaction", tb)
            await _send_safe_ephemeral(
                interaction,
                "⚠️ Something went wrong processing that selection. The error has been logged.",
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ActionMenus(bot))
