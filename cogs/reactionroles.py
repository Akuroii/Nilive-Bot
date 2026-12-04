import discord
from discord.ext import commands
from discord import app_commands
import aiosqlite
from database import DB_PATH
from datetime import datetime, timezone, timedelta
import re
from discord.ext import tasks
from utils.permissions import check_bot_role_position
from utils.task_lifecycle import ensure_started, wait_until_client_ready
from utils.emoji import as_partial_emoji


async def _resolve_member_expiry_iso(
    guild_id: int, message_id: int, role_id: int, expiry_days: int = 0
) -> str | None:
    """Compute per-claimant expiry ISO timestamp from expiry_days or sentinel row."""
    if expiry_days and int(expiry_days) > 0:
        return (datetime.now(timezone.utc) + timedelta(days=int(expiry_days))).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("""
            SELECT o.expiry_days
            FROM reaction_role_select_options o
            JOIN reaction_role_selects s ON s.id = o.select_id
            WHERE s.guild_id = ? AND o.message_id = ? AND o.role_id = ?
            LIMIT 1
        """, (guild_id, message_id, role_id))
        opt_row = await cursor.fetchone()
        if opt_row and opt_row[0] and int(opt_row[0]) > 0:
            return (datetime.now(timezone.utc) + timedelta(days=int(opt_row[0]))).isoformat()

        cursor = await db.execute("""
            SELECT expires_at FROM reaction_role_expiry
            WHERE guild_id=? AND user_id=0 AND role_id=? AND message_id=?
        """, (guild_id, role_id, message_id))
        expiry = await cursor.fetchone()
        if expiry and expiry[0]:
            return expiry[0]
    return None


async def _clear_member_expiry(
    guild_id: int, user_id: int, role_id: int, message_id: int | None = None
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        if message_id is not None:
            await db.execute("""
                DELETE FROM reaction_role_expiry
                WHERE guild_id=? AND user_id=? AND role_id=? AND message_id=?
            """, (guild_id, user_id, role_id, message_id))
        else:
            await db.execute("""
                DELETE FROM reaction_role_expiry
                WHERE guild_id=? AND user_id=? AND role_id=?
            """, (guild_id, user_id, role_id))
        await db.commit()


async def _apply_reaction_role_remove(
    guild: discord.Guild, member: discord.Member, role: discord.Role,
    message_id: int | None = None, *, reason: str = "Reaction role removed"
) -> tuple[str, str | None]:
    """Safely remove a reaction role under slot_lock & shared-ownership checks.

    Returns ``("removed" | "preserved" | "blocked" | "error", detail)``.
    """
    can, warn = check_bot_role_position(guild, role)
    if not can:
        return "blocked", warn

    from utils.equip_engine import slot_lock
    from utils.timed_ownership import role_removal_blocked

    async with slot_lock(guild.id, member.id):
        if role not in (getattr(member, "roles", None) or []):
            await _clear_member_expiry(guild.id, member.id, role.id, message_id)
            return "removed", None
        kept = await role_removal_blocked(
            guild.id, member.id, role.id,
            retiring="reaction_role", member=member
        )
        if kept:
            await _clear_member_expiry(guild.id, member.id, role.id, message_id)
            return "preserved", kept
        try:
            await member.remove_roles(role)
        except discord.Forbidden:
            return "error", "⚠️ Nero lacks permission to remove this role. Please notify an administrator."
        except Exception:
            return "error", "⚠️ An error occurred while removing the role."
        await _clear_member_expiry(guild.id, member.id, role.id, message_id)
    return "removed", None


async def _apply_reaction_role_add(
    guild: discord.Guild,
    member: discord.Member,
    role: discord.Role,
    message_id: int,
    *,
    exclusive: bool = False,
    current_panel_roles: list | None = None,
    expiry_days: int = 0,
) -> tuple[bool, str]:
    """Add a reaction role (and retire exclusive panel siblings after success)."""
    can, warn = check_bot_role_position(guild, role)
    if not can:
        return False, warn

    from utils.equip_engine import slot_lock
    from utils.timed_ownership import role_removal_blocked

    removed_names: list[str] = []
    preserved_names: list[str] = []
    panel_siblings = [
        r for r in (current_panel_roles or [])
        if r is not None and getattr(r, "id", None) != role.id
    ]

    async with slot_lock(guild.id, member.id):
        try:
            await member.add_roles(role)
        except discord.Forbidden:
            return False, "⚠️ Nero lacks permission to assign this role. Please notify an administrator."
        except Exception:
            return False, "⚠️ An error occurred while assigning the role."

        if exclusive and panel_siblings:
            for r in panel_siblings:
                can_rem, _ = check_bot_role_position(guild, r)
                if not can_rem:
                    continue
                kept = await role_removal_blocked(
                    guild.id, member.id, r.id,
                    retiring="reaction_role", member=member
                )
                if kept:
                    await _clear_member_expiry(guild.id, member.id, r.id, message_id)
                    preserved_names.append(r.name)
                    continue
                try:
                    await member.remove_roles(r)
                    await _clear_member_expiry(guild.id, member.id, r.id, message_id)
                    removed_names.append(r.name)
                except Exception:
                    pass

        expires_iso = await _resolve_member_expiry_iso(
            guild.id, message_id, role.id, expiry_days=expiry_days
        )
        if expires_iso:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("""
                    INSERT OR REPLACE INTO reaction_role_expiry
                    (guild_id, user_id, role_id, message_id, expires_at)
                    VALUES (?, ?, ?, ?, ?)
                """, (guild.id, member.id, role.id, message_id, expires_iso))
                await db.commit()

    msg = f"Gave you **{role.name}**."
    if removed_names:
        msg += f"\nRemoved: {', '.join(removed_names)}"
    elif preserved_names:
        msg += f"\nKept {', '.join(preserved_names)} (still owned from another system)."
    return True, msg


async def handle_role_toggle(
    interaction: discord.Interaction,
    message_id: int,
    role_id: int,
    booster_only: bool = False,
    required_role_id: int | None = None,
    exclusive: bool = False,
    max_roles: int = 0,
    require_confirmation: bool = False,
    expiry_days: int = 0,
):
    member = interaction.user
    guild = interaction.guild
    role = guild.get_role(role_id) if guild else None

    if not role:
        await interaction.response.send_message("Role not found.", ephemeral=True)
        return

    if booster_only and not getattr(member, "premium_since", None):
        await interaction.response.send_message(
            "This role is for boosters only! Boost the server to unlock it.",
            ephemeral=True)
        return

    if required_role_id:
        required = guild.get_role(required_role_id)
        if required and required not in member.roles:
            await interaction.response.send_message(
                f"You need the **{required.name}** role to get this.",
                ephemeral=True)
            return

    async with aiosqlite.connect(DB_PATH) as db:
        cursor_btn = await db.execute("""
            SELECT role_id FROM reaction_roles WHERE message_id=?
        """, (message_id,))
        panel_roles = [row[0] for row in await cursor_btn.fetchall()]
        cursor_sel = await db.execute("""
            SELECT role_id FROM reaction_role_select_options WHERE message_id=?
        """, (message_id,))
        panel_roles.extend([row[0] for row in await cursor_sel.fetchall()])

    current_panel_roles = [
        guild.get_role(rid) for rid in set(panel_roles)
        if guild.get_role(rid) and guild.get_role(rid) in member.roles
    ]

    if role in member.roles:
        if require_confirmation:
            view = ConfirmView(
                role, action="remove", message_id=message_id,
                expiry_days=expiry_days, requester_id=member.id)
            await interaction.response.send_message(
                f"Remove **{role.name}**?", view=view, ephemeral=True)
            return
        status, detail = await _apply_reaction_role_remove(
            guild, member, role, message_id)
        if status in ("blocked", "error"):
            await interaction.response.send_message(detail, ephemeral=True)
            return
        if status == "preserved":
            await interaction.response.send_message(
                f"Cleared your panel selection for **{role.name}**, "
                f"but kept the role because it is still {detail}.",
                ephemeral=True)
            return
        await interaction.response.send_message(
            f"Removed **{role.name}**.", ephemeral=True)
        return

    if max_roles > 0 and len(current_panel_roles) >= max_roles:
        await interaction.response.send_message(
            f"You can only have **{max_roles}** role(s) from this panel.",
            ephemeral=True)
        return

    if require_confirmation:
        view = ConfirmView(
            role, action="add",
            exclusive=exclusive,
            current_roles=current_panel_roles if exclusive else [],
            message_id=message_id,
            expiry_days=expiry_days,
            requester_id=member.id,
            booster_only=booster_only,
            required_role_id=required_role_id,
            max_roles=max_roles,
        )
        await interaction.response.send_message(
            f"Get **{role.name}**?", view=view, ephemeral=True)
        return

    ok, msg = await _apply_reaction_role_add(
        guild, member, role, message_id,
        exclusive=exclusive,
        current_panel_roles=current_panel_roles,
        expiry_days=expiry_days,
    )
    await interaction.response.send_message(msg, ephemeral=True)


class ReactionRoles(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        ensure_started(self.expiry_check)

    def cog_unload(self):
        self.expiry_check.cancel()

    async def ensure_table(self):
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS reaction_roles (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id         INTEGER,
                    channel_id       INTEGER,
                    message_id       INTEGER,
                    button_label     TEXT,
                    button_emoji     TEXT,
                    button_color     TEXT DEFAULT 'blurple',
                    role_id          INTEGER,
                    booster_only     INTEGER DEFAULT 0,
                    required_role_id INTEGER DEFAULT NULL,
                    row_index        INTEGER DEFAULT 0,
                    button_index     INTEGER DEFAULT 0,
                    custom_id        TEXT DEFAULT NULL
                )
            """)
            try:
                cursor = await db.execute("PRAGMA table_info(reaction_roles)")
                rr_cols = [c[1] for c in await cursor.fetchall()]
                if "row_index" not in rr_cols:
                    await db.execute("ALTER TABLE reaction_roles ADD COLUMN row_index INTEGER DEFAULT 0")
                if "button_index" not in rr_cols:
                    await db.execute("ALTER TABLE reaction_roles ADD COLUMN button_index INTEGER DEFAULT 0")
                if "custom_id" not in rr_cols:
                    await db.execute("ALTER TABLE reaction_roles ADD COLUMN custom_id TEXT DEFAULT NULL")
            except Exception:
                pass
            await db.execute("""
                CREATE TABLE IF NOT EXISTS reaction_role_panels (
                    message_id INTEGER PRIMARY KEY,
                    guild_id INTEGER,
                    exclusive INTEGER DEFAULT 0,
                    max_roles INTEGER DEFAULT 0,
                    require_confirmation INTEGER DEFAULT 0
                )
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS reaction_role_expiry (
                    guild_id INTEGER,
                    user_id INTEGER,
                    role_id INTEGER,
                    message_id INTEGER NOT NULL DEFAULT 0,
                    expires_at TEXT,
                    PRIMARY KEY (guild_id, user_id, role_id, message_id)
                )
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS reaction_role_selects (
                    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id             INTEGER NOT NULL,
                    channel_id           INTEGER NOT NULL,
                    message_id           INTEGER NOT NULL,
                    row_index            INTEGER NOT NULL DEFAULT 0,
                    custom_id            TEXT NOT NULL,
                    placeholder          TEXT,
                    min_values           INTEGER NOT NULL DEFAULT 1,
                    max_values           INTEGER NOT NULL DEFAULT 1,
                    disabled             INTEGER NOT NULL DEFAULT 0
                )
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS reaction_role_select_options (
                    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                    select_id            INTEGER NOT NULL,
                    message_id           INTEGER NOT NULL,
                    role_id              INTEGER NOT NULL,
                    label                TEXT NOT NULL,
                    description          TEXT,
                    emoji                TEXT,
                    booster_only         INTEGER NOT NULL DEFAULT 0,
                    required_role_id     INTEGER DEFAULT NULL,
                    expiry_days          INTEGER NOT NULL DEFAULT 0,
                    position             INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY (select_id) REFERENCES reaction_role_selects(id) ON DELETE CASCADE
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_rr_selects_msg ON reaction_role_selects(message_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_rr_selects_guild ON reaction_role_selects(guild_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_rr_select_opts_sel ON reaction_role_select_options(select_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_rr_select_opts_msg ON reaction_role_select_options(message_id, role_id)")
            await db.execute("""
                CREATE TRIGGER IF NOT EXISTS trg_delete_reaction_role_select_options
                AFTER DELETE ON reaction_role_selects
                BEGIN
                    DELETE FROM reaction_role_select_options WHERE select_id = OLD.id;
                END;
            """)
            await db.commit()

    @commands.Cog.listener()
    async def on_ready(self):
        await self.ensure_table()
        await self.restore_views()

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        """Fallback dynamic dispatcher for reaction role interactions created from web or before view restoration."""
        if interaction.type != discord.InteractionType.component:
            return
        if interaction.response.is_done():
            return
        custom_id = interaction.data.get("custom_id", "")
        if not custom_id.startswith("rr_"):
            return

        # Handle Select Menu dynamic fallback
        if custom_id.startswith("rr_sel_") or custom_id.startswith("rr_select_") or interaction.data.get("component_type") == 3:
            values = interaction.data.get("values", [])
            if not values:
                return
            try:
                role_id = int(values[0])
            except (ValueError, TypeError):
                return

            message_id = interaction.message.id if interaction.message else None
            if not message_id:
                parts = custom_id.split("_")
                if len(parts) >= 3 and parts[2].isdigit():
                    message_id = int(parts[2])

            if not message_id:
                return

            if "_draft_" not in custom_id:
                view_store = getattr(getattr(self.bot, "_connection", None), "_view_store", None)
                if view_store and hasattr(view_store, "is_message_tracked") and callable(view_store.is_message_tracked):
                    if view_store.is_message_tracked(message_id) is True:
                        return

            async with aiosqlite.connect(DB_PATH) as db:
                opt_row = None
                if custom_id and "_draft_" not in custom_id:
                    opt_cursor = await db.execute("""
                        SELECT o.booster_only, o.required_role_id, o.expiry_days
                        FROM reaction_role_select_options o
                        JOIN reaction_role_selects s ON s.id = o.select_id
                        WHERE s.message_id=? AND s.custom_id=? AND o.role_id=?
                        LIMIT 1
                    """, (message_id, custom_id, role_id))
                    opt_row = await opt_cursor.fetchone()
                if not opt_row:
                    opt_cursor = await db.execute("""
                        SELECT booster_only, required_role_id, expiry_days
                        FROM reaction_role_select_options WHERE message_id=? AND role_id=?
                        LIMIT 1
                    """, (message_id, role_id))
                    opt_row = await opt_cursor.fetchone()
                if not opt_row:
                    try:
                        await interaction.response.send_message(
                            "⚠️ This option is unconfigured or no longer active.", ephemeral=True)
                    except Exception:
                        pass
                    return

                panel_cursor = await db.execute("""
                    SELECT exclusive, max_roles, require_confirmation
                    FROM reaction_role_panels WHERE message_id=?
                """, (message_id,))
                panel_row = await panel_cursor.fetchone()

            exclusive = panel_row[0] if panel_row else 0
            max_roles = panel_row[1] if panel_row else 0
            require_confirmation = panel_row[2] if panel_row else 0
            booster_only = opt_row[0]
            required_role_id = opt_row[1]
            expiry_days = int(opt_row[2] or 0)

            await handle_role_toggle(
                interaction=interaction,
                message_id=message_id,
                role_id=role_id,
                booster_only=bool(booster_only),
                required_role_id=required_role_id,
                exclusive=bool(exclusive),
                max_roles=max_roles,
                require_confirmation=bool(require_confirmation),
                expiry_days=expiry_days,
            )
            return

        # Handle Button dynamic fallback
        parts = custom_id.split("_")
        if len(parts) < 2:
            return
        try:
            role_id = int(parts[1])
        except (ValueError, TypeError):
            return

        message_id = interaction.message.id if interaction.message else None
        if not message_id and len(parts) >= 3 and parts[2].isdigit():
            message_id = int(parts[2])

        if not message_id:
            return

        if "_draft_" not in custom_id:
            view_store = getattr(getattr(self.bot, "_connection", None), "_view_store", None)
            if view_store and hasattr(view_store, "is_message_tracked") and callable(view_store.is_message_tracked):
                if view_store.is_message_tracked(message_id) is True:
                    return

        # Query exact component by row/button index if present in custom_id
        row_idx = None
        btn_idx = None
        if len(parts) >= 5 and parts[3].isdigit() and parts[4].isdigit():
            row_idx = int(parts[3])
            btn_idx = int(parts[4])

        async with aiosqlite.connect(DB_PATH) as db:
            role_row = None
            if row_idx is not None and btn_idx is not None:
                cursor = await db.execute("""
                    SELECT button_label, button_emoji, button_color, booster_only, required_role_id
                    FROM reaction_roles WHERE message_id=? AND row_index=? AND button_index=?
                """, (message_id, row_idx, btn_idx))
                role_row = await cursor.fetchone()

            if not role_row:
                cursor = await db.execute("""
                    SELECT button_label, button_emoji, button_color, booster_only, required_role_id
                    FROM reaction_roles WHERE message_id=? AND role_id=?
                """, (message_id, role_id))
                role_row = await cursor.fetchone()

            if not role_row:
                try:
                    await interaction.response.send_message(
                        "⚠️ This button is unconfigured or no longer active.", ephemeral=True)
                except Exception:
                    pass
                return

            panel_cursor = await db.execute("""
                SELECT exclusive, max_roles, require_confirmation
                FROM reaction_role_panels WHERE message_id=?
            """, (message_id,))
            panel_row = await panel_cursor.fetchone()

        exclusive = panel_row[0] if panel_row else 0
        max_roles = panel_row[1] if panel_row else 0
        require_confirmation = panel_row[2] if panel_row else 0
        booster_only = role_row[3]
        required_role_id = role_row[4]

        await handle_role_toggle(
            interaction=interaction,
            message_id=message_id,
            role_id=role_id,
            booster_only=bool(booster_only),
            required_role_id=required_role_id,
            exclusive=bool(exclusive),
            max_roles=max_roles,
            require_confirmation=bool(require_confirmation)
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if getattr(after, "guild", None) is None:
            return
        removed_roles = set(r.id for r in before.roles) - set(r.id for r in after.roles)
        if not removed_roles:
            return
        guild = after.guild
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT DISTINCT required_role_id FROM reaction_roles
                WHERE guild_id = ? AND required_role_id IS NOT NULL
                UNION
                SELECT DISTINCT o.required_role_id
                FROM reaction_role_select_options o
                JOIN reaction_role_selects s ON s.id = o.select_id
                WHERE s.guild_id = ? AND o.required_role_id IS NOT NULL
            """, (guild.id, guild.id))
            required_role_ids = {row[0] for row in await cursor.fetchall() if row[0] is not None}
        triggered_required = removed_roles & required_role_ids
        if not triggered_required:
            return

        placeholders = ",".join("?" for _ in triggered_required)
        req_params = tuple(triggered_required)
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(f"""
                SELECT DISTINCT role_id FROM reaction_roles
                WHERE guild_id = ? AND required_role_id IN ({placeholders})
                UNION
                SELECT DISTINCT o.role_id
                FROM reaction_role_select_options o
                JOIN reaction_role_selects s ON s.id = o.select_id
                WHERE s.guild_id = ? AND o.required_role_id IN ({placeholders})
            """, (guild.id, *req_params, guild.id, *req_params))
            dependent_role_ids = [int(row[0]) for row in await cursor.fetchall() if row[0] is not None]

        from utils.equip_engine import slot_lock
        from utils.timed_ownership import role_removal_blocked

        for role_id in dependent_role_ids:
            role = guild.get_role(role_id)
            if not role or role not in after.roles:
                continue
            can, _ = check_bot_role_position(guild, role)
            if not can:
                continue
            async with slot_lock(guild.id, after.id):
                if role not in after.roles:
                    continue
                kept = await role_removal_blocked(
                    guild.id, after.id, role_id,
                    retiring="reaction_role", bot=self.bot, member=after
                )
                if kept:
                    await _clear_member_expiry(guild.id, after.id, role_id)
                    continue
                try:
                    await after.remove_roles(role)
                    await _clear_member_expiry(guild.id, after.id, role_id)
                    print(f"Removed {role.name} from {after} — required role lost")
                except Exception as e:
                    print(f"Could not remove {role.name}: {e}")

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        # Member is gone from the guild entirely — clear every expiry
        # obligation for them regardless of which panel/message it
        # came from, so message_id is intentionally NOT part of this
        # WHERE clause.
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                DELETE FROM reaction_role_expiry
                WHERE guild_id=? AND user_id=?
            """, (member.guild.id, member.id))
            await db.commit()

    async def restore_views(self):
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT DISTINCT guild_id, channel_id, message_id FROM reaction_roles
                UNION
                SELECT DISTINCT guild_id, channel_id, message_id FROM reaction_role_selects
            """)
            messages = await cursor.fetchall()
        for guild_id, channel_id, message_id in messages:
            try:
                view = await self.build_view(message_id)
                if view.children:
                    self.bot.add_view(view, message_id=message_id)
            except Exception as exc:
                print(f"[RR] Failed to restore view for message {message_id} in guild {guild_id}: {exc}")

    async def build_view(self, message_id: int) -> discord.ui.View:
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT role_id, button_label, button_emoji, button_color,
                       booster_only, required_role_id, row_index, button_index, custom_id
                FROM reaction_roles WHERE message_id=?
                ORDER BY row_index ASC, button_index ASC, id ASC
            """, (message_id,))
            button_rows = await cursor.fetchall()

            select_cursor = await db.execute("""
                SELECT id, row_index, custom_id, placeholder, min_values, max_values
                FROM reaction_role_selects WHERE message_id=? ORDER BY row_index ASC, id ASC
            """, (message_id,))
            select_rows = await select_cursor.fetchall()

            panel_cursor = await db.execute("""
                SELECT exclusive, max_roles, require_confirmation
                FROM reaction_role_panels WHERE message_id=?
            """, (message_id,))
            panel = await panel_cursor.fetchone()

        exclusive = panel[0] if panel else 0
        max_roles = panel[1] if panel else 0
        require_confirmation = panel[2] if panel else 0
        view = discord.ui.View(timeout=None)

        for role_id, label, emoji, color, booster_only, required_role_id, r_idx, btn_idx, b_custom_id in button_rows:
            color_map = {
                "blurple": discord.ButtonStyle.primary,
                "gray": discord.ButtonStyle.secondary,
                "green": discord.ButtonStyle.success,
                "red": discord.ButtonStyle.danger,
            }
            style = color_map.get(color, discord.ButtonStyle.primary)
            if b_custom_id:
                cid = b_custom_id
            elif (r_idx or 0) == 0 and (btn_idx or 0) == 0:
                cid = f"rr_{role_id}_{message_id}"
            else:
                cid = f"rr_{role_id}_{message_id}_{r_idx or 0}_{btn_idx or 0}"
            em_obj = as_partial_emoji(emoji) if emoji else None
            button = RoleButton(
                role_id=role_id,
                label=label or "Role",
                emoji=em_obj,
                style=style,
                booster_only=bool(booster_only),
                required_role_id=required_role_id,
                exclusive=bool(exclusive),
                max_roles=max_roles,
                require_confirmation=bool(require_confirmation),
                message_id=message_id,
                custom_id=cid
            )
            view.add_item(button)

        if select_rows:
            async with aiosqlite.connect(DB_PATH) as db:
                for s_id, s_row_idx, s_custom_id, s_placeholder, s_min, s_max in select_rows:
                    opt_cursor = await db.execute("""
                        SELECT role_id, label, description, emoji, booster_only, required_role_id, expiry_days
                        FROM reaction_role_select_options WHERE select_id=? ORDER BY position ASC, id ASC
                    """, (s_id,))
                    opt_rows = await opt_cursor.fetchall()
                    if not opt_rows:
                        continue

                    discord_options = []
                    options_meta = {}
                    for r_id, o_label, o_desc, o_emoji, o_booster, o_req, o_exp in opt_rows:
                        em_obj = as_partial_emoji(o_emoji) if o_emoji else None

                        discord_options.append(discord.SelectOption(
                            label=(str(o_label).strip() or "Role Option")[:100],
                            value=str(r_id),
                            description=str(o_desc)[:100] if o_desc else None,
                            emoji=em_obj
                        ))
                        options_meta[r_id] = {
                            "booster_only": bool(o_booster),
                            "required_role_id": o_req,
                            "expiry_days": o_exp
                        }

                    select_comp = RoleSelect(
                        message_id=message_id,
                        row_index=min(max(s_row_idx, 0), 4),
                        custom_id=s_custom_id or f"rr_sel_{message_id}_{s_row_idx}",
                        placeholder=s_placeholder or "Select a role...",
                        min_values=s_min,
                        max_values=s_max,
                        options=discord_options[:25],
                        options_metadata=options_meta,
                        exclusive=bool(exclusive),
                        max_roles=max_roles,
                        require_confirmation=bool(require_confirmation)
                    )
                    view.add_item(select_comp)

        return view

    @tasks.loop(minutes=30)
    async def expiry_check(self):
        """
        PHASE 2 FIX: this used to try/except-and-pass the role
        removal, then unconditionally DELETE the expiry row right
        after regardless of whether the removal actually worked. If
        remove_roles() failed (rate limit, missing permission,
        network blip), the row was deleted anyway and the role
        obligation silently vanished forever — the role just stayed
        on the member with no record left to retry against. The
        delete is now conditional on the removal actually succeeding
        (or there being nothing to remove), and each entry is
        isolated in its own try/except so one bad row can't stop the
        rest of the batch — or the whole 30-minute loop — from
        running. Same pattern as cogs/shop.py's temp_role_cleanup.

        PHASE 5 TAIL FIX (two changes):

        1. reaction_role_expiry rows are now keyed by (guild_id,
           user_id, role_id, message_id) instead of just (guild_id,
           user_id, role_id) — the old key let the same role added to
           two different panels with two different expiry periods
           collide, so a member claiming the role from either panel
           could silently pick up the wrong panel's expiry. message_id
           disambiguates which panel a given row belongs to, and the
           SELECT/DELETE below now carry it through.

        2. This loop used to sweep up user_id=0 sentinel rows (the
           per-panel "template" expiry written by /reactionrole_add)
           as if they were real member obligations. guild.get_member(0)
           is always None, so the role-removal branch was always
           skipped for a sentinel row — but removal_ok stayed True
           regardless, so the sentinel got DELETEd anyway once its own
           expires_at passed. That silently broke the feature: a
           role's configured expiry stopped applying to any NEW
           claimant after the first expiry_days window elapsed, since
           the template row RoleButton.callback reads from was gone.
           Sentinel rows are now explicitly excluded here — they're
           metadata for a button click to read, not an obligation for
           this loop to clean up.
        """
        now = datetime.now(timezone.utc).isoformat()
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT guild_id, user_id, role_id, message_id
                FROM reaction_role_expiry
                WHERE expires_at <= ? AND user_id != 0
            """, (now,))
            expired = await cursor.fetchall()

        for guild_id, user_id, role_id, message_id in expired:
            try:
                guild = self.bot.get_guild(guild_id)
                removal_ok = True
                if guild:
                    member = guild.get_member(user_id)
                    role = guild.get_role(role_id)
                    if member and role and role in member.roles:
                        can, warn = check_bot_role_position(guild, role)
                        if not can:
                            print(f"[RR] Cannot remove expired role {role_id} "
                                  f"in {guild_id}: {warn}")
                            removal_ok = False
                        else:
                            from utils.equip_engine import slot_lock
                            from utils.timed_ownership import role_removal_blocked
                            async with slot_lock(guild_id, user_id):
                                if role in member.roles:
                                    kept = await role_removal_blocked(
                                        guild_id, user_id, role_id,
                                        retiring="reaction_role",
                                        bot=self.bot, member=member
                                    )
                                    if kept:
                                        print(f"[RR] Keeping expired reaction role "
                                              f"{role_id} for {user_id} in "
                                              f"{guild_id}: still {kept}")
                                    else:
                                        try:
                                            await member.remove_roles(role)
                                        except Exception as e:
                                            print(f"[RR] Failed to remove expired role "
                                                  f"{role_id} from {user_id} in "
                                                  f"{guild_id}: {e}")
                                            removal_ok = False
                else:
                    # Bot isn't in this guild right now — keep the
                    # row so it's retried once it rejoins.
                    removal_ok = False

                if removal_ok:
                    async with aiosqlite.connect(DB_PATH) as db:
                        await db.execute("""
                            DELETE FROM reaction_role_expiry
                            WHERE guild_id=? AND user_id=? AND role_id=? AND message_id=?
                        """, (guild_id, user_id, role_id, message_id))
                        await db.commit()
            except Exception as e:
                print(f"[RR] expiry_check error for {user_id}/{role_id} "
                      f"in {guild_id}: {e}")

    @expiry_check.before_loop
    async def before_expiry_check(self):
        await wait_until_client_ready(self.bot)

    @app_commands.command(name="reactionrole_create", description="Create a reaction role message with buttons")
    @app_commands.checks.has_permissions(administrator=True)
    async def reactionrole_create(self, interaction: discord.Interaction,
                                   channel: discord.TextChannel,
                                   title: str,
                                   description: str,
                                   exclusive: bool = False,
                                   max_roles: int = 0,
                                   require_confirmation: bool = False):
        await self.ensure_table()
        embed = discord.Embed(
            title=title,
            description=description,
            color=discord.Color.blurple())
        embed.set_footer(text="Click a button to get or remove a role.")
        view = discord.ui.View(timeout=None)
        msg = await channel.send(embed=embed, view=view)
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT OR REPLACE INTO reaction_role_panels
                (message_id, guild_id, exclusive, max_roles, require_confirmation)
                VALUES (?, ?, ?, ?, ?)
            """, (msg.id, interaction.guild.id, int(exclusive),
                  max_roles, int(require_confirmation)))
            await db.commit()
        settings = []
        if exclusive:
            settings.append("exclusive")
        if max_roles:
            settings.append(f"max {max_roles} roles")
        if require_confirmation:
            settings.append("confirmation required")
        await interaction.response.send_message(
            f"Reaction role message created in {channel.mention}!\n"
            f"Message ID: `{msg.id}`\n"
            f"Settings: {', '.join(settings) if settings else 'default'}\n"
            f"Now use `/reactionrole_add` to add buttons.",
            ephemeral=True)

    @app_commands.command(name="reactionrole_add", description="Add a role button to a reaction role message")
    @app_commands.checks.has_permissions(administrator=True)
    async def reactionrole_add(self, interaction: discord.Interaction,
                                message_id: str,
                                role: discord.Role,
                                label: str,
                                color: str = "blurple",
                                emoji: str = None,
                                booster_only: bool = False,
                                required_role: discord.Role = None,
                                expiry_days: int = 0):
        await self.ensure_table()
        color = color.lower()
        if color not in ["blurple", "gray", "green", "red"]:
            await interaction.response.send_message(
                "Color must be: blurple, gray, green, or red", ephemeral=True)
            return
        msg_id = int(message_id)
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT channel_id FROM reaction_roles WHERE message_id=?",
                (msg_id,))
            row = await cursor.fetchone()
            channel_id = row[0] if row else interaction.channel.id
            await db.execute("""
                INSERT OR REPLACE INTO reaction_roles
                (guild_id, channel_id, message_id, button_label, button_emoji,
                 button_color, role_id, booster_only, required_role_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (interaction.guild.id, channel_id, msg_id, label, emoji,
                  color, role.id, int(booster_only),
                  required_role.id if required_role else None))
            if expiry_days > 0:
                # PHASE 5 TAIL FIX: message_id is now part of both the
                # key and the row itself. This sentinel row (user_id=0)
                # is THIS panel's template expiry for this role —
                # previously keyed only on (guild_id, role_id), adding
                # the same role to a second panel with a different
                # expiry_days would silently overwrite this row instead
                # of coexisting alongside it.
                expires = (datetime.utcnow() + timedelta(days=expiry_days)).isoformat()
                await db.execute("""
                    INSERT OR REPLACE INTO reaction_role_expiry
                    (guild_id, user_id, role_id, message_id, expires_at)
                    VALUES (?, 0, ?, ?, ?)
                """, (interaction.guild.id, role.id, msg_id, expires))
            await db.commit()
        for ch in interaction.guild.text_channels:
            try:
                msg = await ch.fetch_message(msg_id)
                view = await self.build_view(msg_id)
                await msg.edit(view=view)
                self.bot.add_view(view, message_id=msg_id)
                info = []
                if booster_only:
                    info.append("boosters only")
                if required_role:
                    info.append(f"requires {required_role.name}")
                if expiry_days:
                    info.append(f"expires in {expiry_days} days")
                await interaction.response.send_message(
                    f"Added button **{label}** → {role.mention}"
                    + (f" ({', '.join(info)})" if info else ""),
                    ephemeral=True)
                return
            except:
                continue
        await interaction.response.send_message("Message not found.", ephemeral=True)

    @app_commands.command(name="reactionrole_remove", description="Remove a role button from a reaction role message")
    @app_commands.checks.has_permissions(administrator=True)
    async def reactionrole_remove(self, interaction: discord.Interaction,
                                   message_id: str,
                                   role: discord.Role):
        msg_id = int(message_id)
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "DELETE FROM reaction_roles WHERE message_id=? AND role_id=?",
                (msg_id, role.id))
            # PHASE 5 TAIL FIX: also clean up this panel's own sentinel
            # expiry row (and any per-member rows tied to this specific
            # panel) now that message_id disambiguates them — otherwise
            # a removed button's expiry metadata would linger forever
            # since nothing else ever cleans up user_id=0 rows.
            await db.execute(
                "DELETE FROM reaction_role_expiry "
                "WHERE guild_id=? AND role_id=? AND message_id=?",
                (interaction.guild.id, role.id, msg_id))
            await db.commit()
        for ch in interaction.guild.text_channels:
            try:
                msg = await ch.fetch_message(msg_id)
                view = await self.build_view(msg_id)
                await msg.edit(view=view)
                await interaction.response.send_message(
                    f"Removed button for {role.mention}", ephemeral=True)
                return
            except:
                continue
        await interaction.response.send_message("Message not found.", ephemeral=True)

    @app_commands.command(name="reactionrole_list", description="List all reaction role messages")
    @app_commands.checks.has_permissions(administrator=True)
    async def reactionrole_list(self, interaction: discord.Interaction):
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT DISTINCT src.message_id, src.channel_id, p.exclusive, p.max_roles
                FROM (
                    SELECT message_id, channel_id, guild_id FROM reaction_roles
                    UNION
                    SELECT message_id, channel_id, guild_id FROM reaction_role_selects
                ) src
                LEFT JOIN reaction_role_panels p ON src.message_id = p.message_id
                WHERE src.guild_id=?
            """, (interaction.guild.id,))
            rows = await cursor.fetchall()
        if not rows:
            await interaction.response.send_message(
                "No reaction role messages found.", ephemeral=True)
            return
        embed = discord.Embed(
            title="Reaction Role Messages",
            color=discord.Color.blurple())
        for msg_id, ch_id, exclusive, max_roles in rows:
            info = []
            if exclusive:
                info.append("exclusive")
            if max_roles:
                info.append(f"max {max_roles}")
            embed.add_field(
                name=f"Message: {msg_id}",
                value=f"<#{ch_id}>" + (f" — {', '.join(info)}" if info else ""),
                inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

class RoleButton(discord.ui.Button):
    def __init__(self, role_id, label, emoji, style, booster_only,
                 required_role_id, exclusive, max_roles,
                 require_confirmation, message_id, custom_id=None):
        btn_custom_id = custom_id or f"rr_{role_id}_{message_id}"
        super().__init__(label=label, emoji=emoji, style=style,
                        custom_id=btn_custom_id)
        self.role_id = role_id
        self.booster_only = booster_only
        self.required_role_id = required_role_id
        self.exclusive = exclusive
        self.max_roles = max_roles
        self.require_confirmation = require_confirmation
        self.message_id = message_id

    async def callback(self, interaction: discord.Interaction):
        await handle_role_toggle(
            interaction=interaction,
            message_id=self.message_id,
            role_id=self.role_id,
            booster_only=self.booster_only,
            required_role_id=self.required_role_id,
            exclusive=self.exclusive,
            max_roles=self.max_roles,
            require_confirmation=self.require_confirmation
        )


class RoleSelect(discord.ui.Select):
    def __init__(self, message_id, row_index, custom_id, placeholder,
                 min_values, max_values, options, options_metadata,
                 exclusive, max_roles, require_confirmation):
        super().__init__(
            custom_id=custom_id,
            placeholder=placeholder or "Select a role...",
            min_values=min_values,
            max_values=max_values,
            options=options,
            row=row_index
        )
        self.message_id = message_id
        self.options_metadata = options_metadata
        self.exclusive = exclusive
        self.max_roles = max_roles
        self.require_confirmation = require_confirmation

    async def callback(self, interaction: discord.Interaction):
        if not self.values:
            return
        try:
            role_id = int(self.values[0])
        except (ValueError, TypeError):
            await interaction.response.send_message("Invalid role option selected.", ephemeral=True)
            return

        meta = self.options_metadata.get(role_id, {})
        await handle_role_toggle(
            interaction=interaction,
            message_id=self.message_id,
            role_id=role_id,
            booster_only=meta.get("booster_only", False),
            required_role_id=meta.get("required_role_id"),
            exclusive=self.exclusive,
            max_roles=self.max_roles,
            require_confirmation=self.require_confirmation,
            expiry_days=int(meta.get("expiry_days") or 0),
        )


class ConfirmView(discord.ui.View):
    def __init__(self, role, action, exclusive=False, current_roles=None,
                 message_id: int = 0, expiry_days: int = 0,
                 requester_id: int | None = None,
                 booster_only: bool = False,
                 required_role_id: int | None = None,
                 max_roles: int = 0):
        super().__init__(timeout=30)
        self.role = role
        self.action = action
        self.exclusive = exclusive
        self.current_roles = current_roles or []
        self.message_id = int(message_id or 0)
        self.expiry_days = int(expiry_days or 0)
        self.requester_id = int(requester_id) if requester_id is not None else None
        self.booster_only = bool(booster_only)
        self.required_role_id = int(required_role_id) if required_role_id is not None else None
        self.max_roles = int(max_roles or 0)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.requester_id is not None and getattr(interaction.user, "id", None) != self.requester_id:
            try:
                await interaction.response.send_message(
                    "Only the member who requested this confirmation can use these buttons.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                pass
            return False
        return True

    @staticmethod
    async def _safe_edit(interaction: discord.Interaction, content: str):
        try:
            await interaction.response.edit_message(content=content, view=None)
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction,
                      button: discord.ui.Button):
        if self.requester_id is not None and getattr(interaction.user, "id", None) != self.requester_id:
            await self.interaction_check(interaction)
            return
        member = interaction.user
        guild = interaction.guild
        if self.action == "remove":
            status, detail = await _apply_reaction_role_remove(
                guild, member, self.role,
                self.message_id if self.message_id else None)
            if status in ("blocked", "error"):
                await self._safe_edit(interaction, detail)
            elif status == "preserved":
                await self._safe_edit(
                    interaction,
                    f"Cleared your panel selection for **{self.role.name}**, "
                    f"but kept the role because it is still {detail}.",
                )
            else:
                await self._safe_edit(interaction, f"Removed **{self.role.name}**.")
        else:
            if self.booster_only and not getattr(member, "premium_since", None):
                await self._safe_edit(
                    interaction,
                    "This role is for boosters only! Boost the server to unlock it.",
                )
                return
            if self.required_role_id and guild:
                required = guild.get_role(self.required_role_id)
                if required and required not in (getattr(member, "roles", None) or []):
                    await self._safe_edit(
                        interaction,
                        f"You need the **{required.name}** role to get this.",
                    )
                    return

            live_panel_roles = list(self.current_roles)
            if self.message_id and guild and (self.exclusive or self.max_roles > 0):
                async with aiosqlite.connect(DB_PATH) as db:
                    c_btn = await db.execute(
                        "SELECT role_id FROM reaction_roles WHERE message_id=?",
                        (self.message_id,))
                    p_ids = [r[0] for r in await c_btn.fetchall()]
                    c_sel = await db.execute(
                        "SELECT role_id FROM reaction_role_select_options WHERE message_id=?",
                        (self.message_id,))
                    p_ids.extend([r[0] for r in await c_sel.fetchall()])
                if p_ids:
                    live_panel_roles = [
                        guild.get_role(rid) for rid in set(p_ids)
                        if guild.get_role(rid)
                        and guild.get_role(rid) in (getattr(member, "roles", None) or [])
                    ]
                if self.max_roles > 0 and self.role not in (getattr(member, "roles", None) or []):
                    if len(live_panel_roles) >= self.max_roles:
                        await self._safe_edit(
                            interaction,
                            f"You can only have **{self.max_roles}** role(s) from this panel.",
                        )
                        return

            ok, msg = await _apply_reaction_role_add(
                guild, member, self.role, self.message_id,
                exclusive=self.exclusive,
                current_panel_roles=live_panel_roles if self.exclusive else [],
                expiry_days=self.expiry_days,
            )
            await self._safe_edit(interaction, msg)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction,
                     button: discord.ui.Button):
        if self.requester_id is not None and getattr(interaction.user, "id", None) != self.requester_id:
            await self.interaction_check(interaction)
            return
        await self._safe_edit(interaction, "Cancelled.")
        self.stop()


async def setup(bot):
    await bot.add_cog(ReactionRoles(bot))
