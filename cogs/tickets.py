import discord
from discord.ext import commands
from discord import app_commands
import aiosqlite
import json
from database import DB_PATH
from datetime import datetime, timezone, timedelta
from utils.permissions import check_bot_role_position

class TicketCategory(discord.ui.Select):
    def __init__(self, categories):
        options = [
            discord.SelectOption(label=cat, emoji=emoji)
            for cat, emoji in categories
        ]
        super().__init__(placeholder="Select a category...", options=options, custom_id="ticket_category")

    async def callback(self, interaction: discord.Interaction):
        await create_ticket(interaction, self.values[0])

class TicketCreateView(discord.ui.View):
    def __init__(self, categories):
        super().__init__(timeout=None)
        self.add_item(TicketCategory(categories))

class TicketOpenButton(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Open Ticket", emoji="🎫", style=discord.ButtonStyle.primary, custom_id="open_ticket")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT name, emoji, required_role_id FROM ticket_categories
                WHERE guild_id=? AND enabled=1 ORDER BY sort_order ASC
            """, (interaction.guild.id,))
            rows = await cursor.fetchall()

        if rows:
            # PERMISSIONS FEATURE (TASK 4): a category with
            # required_role_id set is only offered to members holding
            # that role — this is the dashboard Permissions tab's
            # "who can open this ticket type" control. Categories with
            # no required role stay open to everyone, unchanged from
            # before this feature existed.
            member_role_ids = {r.id for r in interaction.user.roles}
            visible = [
                (name, emoji or "🎫") for (name, emoji, req_role) in rows
                if not req_role or int(req_role) in member_role_ids
            ]
            if not visible:
                await interaction.response.send_message(
                    "You don't have permission to open a ticket in any "
                    "available category.", ephemeral=True)
                return
            view = TicketCreateView(visible)
            await interaction.response.send_message("Please select a category:", view=view, ephemeral=True)
        else:
            await create_ticket(interaction, "General Support")

async def _can_manage_ticket_members(interaction) -> bool:
    """Fail closed when staff configuration, role resolution, or DB access fails."""
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT support_role_id FROM ticket_settings WHERE guild_id=?",
                (interaction.guild.id,))
            row = await cursor.fetchone()
        if not row or not row[0]:
            print(f"[TICKETS] Add Member denied: no support role configured "
                  f"for guild={interaction.guild.id}")
            return False
        role_id = int(row[0])
        staff_role = interaction.guild.get_role(role_id)
        if staff_role is None:
            print(f"[TICKETS] Add Member denied: configured support role "
                  f"{role_id} is invalid/deleted in guild={interaction.guild.id}")
            return False
        if staff_role not in interaction.user.roles:
            return False
        return True
    except Exception as exc:
        print(f"[TICKETS] Add Member authorization failed for "
              f"guild={interaction.guild.id}: {type(exc).__name__}: {exc}")
        return False


class TicketControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Close", emoji="🔒", style=discord.ButtonStyle.danger, custom_id="ticket_close")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        await close_ticket(interaction)

    @discord.ui.button(label="Claim", emoji="✋", style=discord.ButtonStyle.success, custom_id="ticket_claim")
    async def claim_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        # P1 #10 FIX: this used to SELECT staff_role_id FROM the legacy
        # ticket_config table, which /ticket_setup no longer writes to
        # (it writes ticket_settings now). That meant the row was always
        # missing, the "staff only" check silently never fired, and any
        # member who could see the ticket channel could claim it.
        # Fixed to read the per-ticket snapshot stored on the tickets
        # row itself, same source create_ticket() used when it opened
        # the channel.
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT staff_role_id FROM tickets WHERE channel_id=?",
                (interaction.channel.id,))
            row = await cursor.fetchone()
        if not row:
            await interaction.response.send_message("Ticket data not found.", ephemeral=True)
            return
        if row[0]:
            staff_role = interaction.guild.get_role(row[0])
            # A configured-but-deleted role is indeterminate, never permission
            # to fall through to the Manage Channels fallback.
            if staff_role is None or staff_role not in interaction.user.roles:
                await interaction.response.send_message("Only staff can claim tickets.", ephemeral=True)
                return
        elif not interaction.user.guild_permissions.manage_channels:
            # SECURITY FIX (dark-fixes pass #8): `row and row[0]` above
            # skipped the staff check ENTIRELY whenever no staff_role_id
            # was configured for this ticket — meaning any member who
            # could see the ticket channel could claim it, not just
            # staff. close_ticket() already falls back to requiring
            # manage_channels (its is_admin check) when no staff role
            # is set; this brings claim in line with that same
            # established fallback instead of defaulting to open access.
            await interaction.response.send_message(
                "Only staff can claim tickets.", ephemeral=True)
            return
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await db.execute(
                    "UPDATE tickets SET claimed_by=? "
                    "WHERE channel_id=? AND status='open' AND claimed_by IS NULL",
                    (interaction.user.id, interaction.channel.id))
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        if cursor.rowcount != 1:
            await interaction.response.send_message(
                "This ticket is already claimed or is no longer open.", ephemeral=True)
            return
        try:
            await interaction.channel.edit(topic=f"Claimed by {interaction.user.display_name}")
        except Exception as exc:
            print(f"[TICKETS] Claim committed but topic update failed for "
                  f"channel={interaction.channel.id}: {type(exc).__name__}: {exc}")
        embed = discord.Embed(
            description=f"Ticket claimed by {interaction.user.mention}",
            color=discord.Color.green())
        await interaction.response.send_message(embed=embed)

    @discord.ui.button(label="Add Member", emoji="➕", style=discord.ButtonStyle.secondary, custom_id="ticket_add")
    async def add_member(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _can_manage_ticket_members(interaction):
            await interaction.response.send_message(
                "Only configured support staff can add members.", ephemeral=True)
            return
        await interaction.response.send_message(
            "Reply with `/ticket_add @member` to add someone to this ticket.", ephemeral=True)

class ClosedTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Reopen", emoji="🔓", style=discord.ButtonStyle.success, custom_id="ticket_reopen")
    async def reopen_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT user_id, staff_role_id, category FROM tickets WHERE channel_id=?",
                (interaction.channel.id,))
            row = await cursor.fetchone()
        if not row:
            await interaction.response.send_message("Ticket data not found.", ephemeral=True)
            return
        user_id, staff_role_id, category = row

        # SECURITY FIX (dark-fixes pass #9): reopen_ticket() previously
        # had NO permission check at all — any member who could see the
        # closed ticket channel could click Reopen. Mirrors
        # close_ticket()'s existing fallback chain exactly (ticket
        # owner, guild-wide support role, the category's own closer
        # roles, or manage_channels) rather than inventing a new
        # permission model — same class of fix as claim_ticket() and
        # delete_ticket() in pass #8.
        async with aiosqlite.connect(DB_PATH) as db:
            settings_cur = await db.execute(
                "SELECT support_role_id FROM ticket_settings WHERE guild_id=?",
                (interaction.guild.id,))
            settings_row = await settings_cur.fetchone()

            viewer_role_ids = []
            closer_role_ids = []
            if category:
                cat_cur = await db.execute(
                    "SELECT viewer_roles, closer_roles FROM ticket_categories WHERE guild_id=? AND name=?",
                    (interaction.guild.id, category))
                cat_row = await cat_cur.fetchone()
                if cat_row:
                    if cat_row[0]:
                        viewer_role_ids = json.loads(cat_row[0])
                    if cat_row[1]:
                        closer_role_ids = json.loads(cat_row[1])

        support_role_id = settings_row[0] if settings_row else staff_role_id

        is_owner = interaction.user.id == user_id
        member_role_ids = {r.id for r in interaction.user.roles}
        is_staff = bool(support_role_id and int(support_role_id) in member_role_ids)
        is_category_closer = bool(member_role_ids & {int(r) for r in closer_role_ids})
        is_admin = interaction.user.guild_permissions.manage_channels

        if not (is_owner or is_staff or is_category_closer or is_admin):
            await interaction.response.send_message(
                "You don't have permission to reopen this ticket.", ephemeral=True)
            return

        member = interaction.guild.get_member(user_id)
        overwrites = {
            interaction.guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, manage_channels=True),
        }
        if member:
            overwrites[member] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True)

        all_viewer_ids = (
            {int(r) for r in viewer_role_ids}
            | {int(r) for r in closer_role_ids}
            | ({int(support_role_id)} if support_role_id else set())
            | ({int(staff_role_id)} if staff_role_id else set())
        )
        for rid in all_viewer_ids:
            role = interaction.guild.get_role(rid)
            if role:
                overwrites[role] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, read_message_history=True)
        await interaction.channel.edit(overwrites=overwrites)
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE tickets SET status='open' WHERE channel_id=?", (interaction.channel.id,))
            await db.commit()
        embed = discord.Embed(description=f"Ticket reopened by {interaction.user.mention}", color=discord.Color.green())
        await interaction.response.send_message(embed=embed, view=TicketControlView())

    @discord.ui.button(label="Delete", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="ticket_delete")
    async def delete_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        # P1 #10 FIX: same dead-table bug as claim_ticket above — this
        # queried the legacy ticket_config table (never populated since
        # the migration to ticket_settings), so the staff check never
        # fired and any member could permanently delete a ticket
        # channel + its transcript. Fixed to use the per-ticket
        # snapshot on the tickets row.
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT staff_role_id FROM tickets WHERE channel_id=?",
                (interaction.channel.id,))
            row = await cursor.fetchone()
        if not row:
            await interaction.response.send_message("Ticket data not found.", ephemeral=True)
            return
        if row[0]:
            staff_role = interaction.guild.get_role(row[0])
            if staff_role is None or staff_role not in interaction.user.roles:
                await interaction.response.send_message("Only staff can delete tickets.", ephemeral=True)
                return
        elif not interaction.user.guild_permissions.manage_channels:
            # SECURITY FIX (dark-fixes pass #8): same open-access gap as
            # claim_ticket above, but worse here — this is a permanent,
            # irreversible channel deletion. No staff_role_id configured
            # previously meant zero permission check at all. Now falls
            # back to manage_channels, matching close_ticket's existing
            # is_admin fallback.
            await interaction.response.send_message(
                "Only staff can delete tickets.", ephemeral=True)
            return
        await save_transcript(interaction.channel, interaction.guild)
        await interaction.channel.delete()

async def create_ticket(interaction: discord.Interaction, category: str):
    guild = interaction.guild
    async with aiosqlite.connect(DB_PATH) as db:
        settings_cur = await db.execute(
            "SELECT support_role_id, max_per_user, name_format FROM ticket_settings WHERE guild_id=?",
            (guild.id,))
        settings = await settings_cur.fetchone()

        cat_cur = await db.execute("""
            SELECT id, name, viewer_roles, closer_roles, auto_assign_roles,
                   open_embed, required_role_id
            FROM ticket_categories
            WHERE guild_id=? AND name=? AND enabled=1
        """, (guild.id, category))
        cat_row = await cat_cur.fetchone()

    if not cat_row:
        # A guild with NO categories configured uses the built-in default
        # (the Open Ticket button passes "General Support"). A guild that has
        # categories but not this one (deleted/disabled) must be refused.
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT COUNT(*) FROM ticket_categories WHERE guild_id=? AND enabled=1",
                (guild.id,))
            has_categories = (await cur.fetchone())[0] > 0
        if has_categories or category != "General Support":
            await interaction.response.send_message(
                "That ticket category is no longer available.", ephemeral=True)
            return
        cat_row = (None, category, None, None, None, None, None)
    # PERMISSIONS FEATURE (TASK 4, defense in depth): open_ticket()'s
    # select menu already filters out categories the member can't
    # access, but this re-checks at creation time too, so the gate
    # holds even if create_ticket() is ever reached another way
    # (e.g. a future slash-command shortcut into a specific category).
    required_role_id = cat_row[6] if cat_row else None
    if required_role_id:
        member_role_ids = {r.id for r in interaction.user.roles}
        if int(required_role_id) not in member_role_ids:
            await interaction.response.send_message(
                "You don't have permission to open this ticket category.",
                ephemeral=True)
            return

    max_per_user = int(settings[1]) if settings and settings[1] is not None else 1
    if max_per_user < 1:
        await interaction.response.send_message(
            "Ticket creation is unavailable: the open-ticket limit is invalid.", ephemeral=True)
        return

    # Reserve capacity before any Discord call. 'creating' counts toward the
    # limit, so concurrent interactions cannot both observe a free slot. An
    # expired reservation from a crashed creator is closed rather than blocking
    # the member forever. No new table/column is required.
    now = datetime.now(timezone.utc)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cutoff = (now - timedelta(minutes=10)).isoformat()
            await db.execute(
                "UPDATE tickets SET status='closed' WHERE guild_id=? AND user_id=? "
                "AND status='creating' AND created_at<?",
                (guild.id, interaction.user.id, cutoff))
            cursor = await db.execute(
                "SELECT COUNT(*) FROM tickets WHERE guild_id=? AND user_id=? "
                "AND status IN ('open','creating')", (guild.id, interaction.user.id))
            open_count = (await cursor.fetchone())[0]
            if open_count >= max_per_user:
                await db.rollback()
                await interaction.response.send_message(
                    f"You already have {open_count} open ticket(s) (max {max_per_user}).",
                    ephemeral=True)
                return
            cursor = await db.execute(
                "SELECT COUNT(*) FROM tickets WHERE guild_id=?", (guild.id,))
            count = (await cursor.fetchone())[0] + 1
            cursor = await db.execute(
                "INSERT INTO tickets (guild_id,user_id,staff_role_id,status,category,created_at) "
                "VALUES (?,?,?,'creating',?,?)",
                (guild.id, interaction.user.id, settings[0] if settings else None,
                 category, now.isoformat()))
            reservation_id = cursor.lastrowid
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    if open_count >= max_per_user:
        await interaction.response.send_message(
            f"You already have {open_count} open ticket(s) (max {max_per_user}).", ephemeral=True)
        return

    staff_role_id = settings[0] if settings else None
    try:
        viewer_role_ids = json.loads(cat_row[2]) if cat_row[2] else []
        closer_role_ids = json.loads(cat_row[3]) if cat_row[3] else []
        auto_assign_ids = json.loads(cat_row[4]) if cat_row[4] else []
        open_embed_data = json.loads(cat_row[5]) if cat_row[5] else {}
        for value in (viewer_role_ids, closer_role_ids, auto_assign_ids):
            if not isinstance(value, list):
                raise ValueError("role lists must be arrays")
        if not isinstance(open_embed_data, dict):
            raise ValueError("embed must be an object")
    except (TypeError, ValueError) as exc:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("DELETE FROM tickets WHERE id=? AND status='creating'", (reservation_id,))
            await db.commit()
        print(f"[TICKETS] Invalid category configuration in guild={guild.id}: {exc}")
        await interaction.response.send_message(
            "This ticket category is misconfigured. Please contact an administrator.",
            ephemeral=True)
        return
    category_id = cat_row[0]

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
        interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
    }
    all_viewer_ids = set(viewer_role_ids) | set(closer_role_ids) | ({staff_role_id} if staff_role_id else set())
    for rid in all_viewer_ids:
        role = guild.get_role(int(rid))
        if role:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

    name_format = settings[2] if settings and settings[2] else "ticket-{number}"
    channel_name = name_format.replace("{number}", f"{count:04d}").replace("{user}", interaction.user.name)[:100]

    channel = None
    try:
        channel = await guild.create_text_channel(
            name=channel_name,
            overwrites=overwrites,
            topic=f"Ticket by {interaction.user.display_name} | Category: {category}"
        )
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await db.execute(
                    "UPDATE tickets SET channel_id=?, status='open' "
                    "WHERE id=? AND status='creating'",
                    (channel.id, reservation_id))
                if cursor.rowcount != 1:
                    raise RuntimeError("ticket reservation expired before channel creation")
                await db.commit()
            except Exception:
                await db.rollback()
                raise
    except Exception as exc:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("DELETE FROM tickets WHERE id=? AND status='creating'", (reservation_id,))
            await db.commit()
        if channel is not None:
            try:
                await channel.delete()
            except Exception as cleanup_exc:
                print(f"[TICKETS] Orphan-channel cleanup failed for {channel.id}: {cleanup_exc}")
        print(f"[TICKETS] Creation failed guild={guild.id} user={interaction.user.id}: "
              f"{type(exc).__name__}: {exc}")
        await interaction.response.send_message(
            "The ticket could not be created. Please try again.", ephemeral=True)
        return

    for rid in auto_assign_ids:
        role = guild.get_role(int(rid))
        if role:
            can_assign, warn = check_bot_role_position(guild, role)
            if not can_assign:
                print(f"[TICKETS ROLE WARNING] guild={guild.id}: {warn}")
                continue
            try:
                await interaction.user.add_roles(role, reason="Ticket opened")
            except Exception as exc:
                print(f"[TICKETS] Failed to auto-assign role {rid} in guild={guild.id}: {exc}")

    # TASK 4 upgrade: embed customization now supports the same
    # placeholders welcome embeds already use (cogs/welcome.py's
    # build_embed), plus footer/thumbnail/image — previously only
    # title/description/color were ever read here, so anything an
    # admin set for those three fields in the dashboard silently did
    # nothing.
    def _ph(text):
        if not text:
            return text
        return (text.replace("{user}", interaction.user.mention)
                    .replace("{name}", interaction.user.display_name)
                    .replace("{server}", guild.name))

    title = _ph(open_embed_data.get("title")) or f"Ticket #{count:04d} — {category}"
    description = _ph(open_embed_data.get("description")) or (
        f"Hello {interaction.user.mention}! Support will be with you shortly.\n\n"
        f"Please describe your issue in detail.")
    color_str = open_embed_data.get("color", "#5865F2")
    try:
        color_int = int(color_str.strip("#"), 16)
    except Exception:
        color_int = discord.Color.blurple().value

    embed = discord.Embed(title=title, description=description, color=color_int)
    if open_embed_data.get("footer"):
        embed.set_footer(text=_ph(open_embed_data["footer"]))
    else:
        embed.set_footer(text=f"Opened by {interaction.user.display_name}")
    if open_embed_data.get("thumbnail"):
        embed.set_thumbnail(url=open_embed_data["thumbnail"])
    if open_embed_data.get("image"):
        embed.set_image(url=open_embed_data["image"])

    ping = interaction.user.mention
    for rid in closer_role_ids or ([staff_role_id] if staff_role_id else []):
        role = guild.get_role(int(rid))
        if role:
            ping += f" | {role.mention}"

    await channel.send(content=ping, embed=embed, view=TicketControlView())

    async with aiosqlite.connect(DB_PATH) as db:
        set_cur = await db.execute(
            "SELECT transcript_channel_id, save_transcripts FROM ticket_settings WHERE guild_id=?",
            (guild.id,))
        set_row = await set_cur.fetchone()
    if set_row and set_row[0]:
        log_channel = guild.get_channel(int(set_row[0]))
        if log_channel:
            log_embed = discord.Embed(title="Ticket Opened", color=discord.Color.green())
            log_embed.add_field(name="User", value=interaction.user.mention)
            log_embed.add_field(name="Category", value=category)
            log_embed.add_field(name="Channel", value=channel.mention)
            await log_channel.send(embed=log_embed)

    await interaction.response.send_message(f"Ticket created! {channel.mention}", ephemeral=True)

async def close_ticket(interaction: discord.Interaction):
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT user_id, staff_role_id, category FROM tickets WHERE channel_id=? AND status='open'",
            (interaction.channel.id,))
        row = await cursor.fetchone()
    if not row:
        await interaction.response.send_message("This is not an open ticket.", ephemeral=True)
        return
    user_id, staff_role_id, category = row

    async with aiosqlite.connect(DB_PATH) as db:
        settings_cur = await db.execute(
            "SELECT support_role_id FROM ticket_settings WHERE guild_id=?",
            (interaction.guild.id,))
        settings_row = await settings_cur.fetchone()

        # P1 #10 ENHANCEMENT: previously only the single guild-wide
        # support_role_id could close a ticket. Categories can define
        # their own closer_roles (dashboard already exposes this per
        # category) — those were being collected for channel view
        # access but never actually checked for close permission.
        closer_role_ids = []
        if category:
            cat_cur = await db.execute(
                "SELECT closer_roles FROM ticket_categories WHERE guild_id=? AND name=?",
                (interaction.guild.id, category))
            cat_row = await cat_cur.fetchone()
            if cat_row and cat_row[0]:
                closer_role_ids = json.loads(cat_row[0])

    support_role_id = settings_row[0] if settings_row else staff_role_id

    is_owner = interaction.user.id == user_id
    member_role_ids = {r.id for r in interaction.user.roles}
    is_staff = bool(support_role_id and int(support_role_id) in member_role_ids)
    is_category_closer = bool(member_role_ids & {int(r) for r in closer_role_ids})
    is_admin = interaction.user.guild_permissions.manage_channels

    if not (is_owner or is_staff or is_category_closer or is_admin):
        await interaction.response.send_message(
            "You don't have permission to close this ticket.", ephemeral=True)
        return

    staff_role = interaction.guild.get_role(staff_role_id) if staff_role_id else None
    overwrites = {
        interaction.guild.default_role: discord.PermissionOverwrite(view_channel=False),
        interaction.guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True),
    }
    if staff_role:
        overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True)
    await interaction.channel.edit(overwrites=overwrites)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE tickets SET status='closed' WHERE channel_id=?",
            (interaction.channel.id,))
        await db.commit()
    embed = discord.Embed(
        description=f"Ticket closed by {interaction.user.mention}",
        color=discord.Color.red())
    await interaction.response.send_message(embed=embed, view=ClosedTicketView())

async def save_transcript(channel: discord.TextChannel, guild: discord.Guild):
    messages = []
    async for msg in channel.history(limit=500, oldest_first=True):
        # Transcript timestamps in Cairo for user-facing consistency
        try:
            from utils.timezone import CAIRO_TZ
            _cairo_ts = msg.created_at.astimezone(CAIRO_TZ).strftime("%Y-%m-%d %H:%M") if msg.created_at.tzinfo else msg.created_at.replace(tzinfo=__import__("datetime", fromlist=["timezone"]).timezone.utc).astimezone(CAIRO_TZ).strftime("%Y-%m-%d %H:%M")
        except Exception:
            _cairo_ts = msg.created_at.strftime("%Y-%m-%d %H:%M")
        messages.append(f"[{_cairo_ts}] {msg.author.display_name}: {msg.content}")
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT transcript_channel_id, save_transcripts FROM ticket_settings WHERE guild_id=?", (guild.id,))
        row = await cursor.fetchone()
    if row and row[0] and row[1]:
        log_channel = guild.get_channel(int(row[0]))
        if log_channel:
            transcript_text = "\n".join(messages)
            file = discord.File(
                fp=__import__('io').StringIO(transcript_text),
                filename=f"transcript-{channel.name}.txt")
            embed = discord.Embed(
                title=f"Transcript — {channel.name}",
                color=discord.Color.blurple())
            await log_channel.send(embed=embed, file=file)

class Tickets(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self):
        self.bot.add_view(TicketOpenButton())
        self.bot.add_view(TicketControlView())
        self.bot.add_view(ClosedTicketView())

    @app_commands.command(name="ticket_setup", description="Set up the ticket system")
    @app_commands.checks.has_permissions(administrator=True)
    async def ticket_setup(self, interaction: discord.Interaction,
                           channel: discord.TextChannel,
                           staff_role: discord.Role,
                           log_channel: discord.TextChannel,
                           ticket_category: discord.CategoryChannel = None,
                           categories: str = "General Support,Report,Ban Appeal,Other"):
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                INSERT INTO ticket_settings
                    (guild_id, enabled, max_per_user, auto_close_hours,
                     save_transcripts, transcript_channel_id, support_role_id, name_format)
                VALUES (?, 1, 1, 0, 1, ?, ?, 'ticket-{number}')
                ON CONFLICT(guild_id) DO UPDATE SET
                    save_transcripts      = 1,
                    transcript_channel_id = excluded.transcript_channel_id,
                    support_role_id       = excluded.support_role_id,
                    updated_at            = CURRENT_TIMESTAMP
            """, (interaction.guild.id, log_channel.id, staff_role.id))

            cat_names = [c.strip() for c in categories.split(",") if c.strip()]
            for i, cat_name in enumerate(cat_names):
                existing = await db.execute(
                    "SELECT id FROM ticket_categories WHERE guild_id=? AND name=?",
                    (interaction.guild.id, cat_name))
                if not await existing.fetchone():
                    await db.execute("""
                        INSERT INTO ticket_categories
                            (guild_id, name, emoji, viewer_roles, closer_roles, sort_order, enabled)
                        VALUES (?, ?, '🎫', ?, ?, ?, 1)
                    """, (interaction.guild.id, cat_name,
                          json.dumps([staff_role.id]), json.dumps([staff_role.id]), i))
            await db.commit()

        embed = discord.Embed(
            title="Ticket System",
            description="Click the button below to open a support ticket.",
            color=discord.Color.blurple())
        embed.set_footer(text="One ticket per user at a time")
        await channel.send(embed=embed, view=TicketOpenButton())
        await interaction.response.send_message(
            f"Ticket system set up in {channel.mention}! Categories: {', '.join(cat_names)}",
            ephemeral=True)

    @app_commands.command(name="ticket_add", description="Add a member to the current ticket")
    @app_commands.checks.has_permissions(manage_channels=True)
    async def ticket_add(self, interaction: discord.Interaction, member: discord.Member):
        if not await _can_manage_ticket_members(interaction):
            await interaction.response.send_message(
                "Only configured support staff can add members.", ephemeral=True)
            return
        try:
            await interaction.channel.set_permissions(
                member, view_channel=True, send_messages=True, read_message_history=True)
        except Exception as exc:
            print(f"[TICKETS] Add Member Discord API failure for "
                  f"guild={interaction.guild.id} channel={interaction.channel.id}: "
                  f"{type(exc).__name__}: {exc}")
            await interaction.response.send_message(
                "Could not add the member because Discord rejected the permission update.",
                ephemeral=True)
            return
        await interaction.response.send_message(f"Added {member.mention} to the ticket.")

    @app_commands.command(name="ticket_remove", description="Remove a member from the current ticket")
    @app_commands.checks.has_permissions(manage_channels=True)
    async def ticket_remove(self, interaction: discord.Interaction, member: discord.Member):
        await interaction.channel.set_permissions(member, view_channel=False)
        await interaction.response.send_message(f"Removed {member.mention} from the ticket.")

    @app_commands.command(name="ticket_close", description="Close the current ticket")
    async def ticket_close(self, interaction: discord.Interaction):
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT id FROM tickets WHERE channel_id=? AND guild_id=?",
                (interaction.channel.id, interaction.guild.id))
            row = await cursor.fetchone()
        if not row:
            await interaction.response.send_message(
                "This command only works inside a ticket channel.", ephemeral=True)
            return
        await close_ticket(interaction)

async def setup(bot):
    await bot.add_cog(Tickets(bot))
