import discord
from discord.ext import commands
from discord import app_commands
import aiosqlite
import emoji as _emoji_lib
import json
import re
from datetime import datetime, timedelta, timezone
from database import DB_PATH
from utils.permissions import check_bot_role_position
from utils.emoji import as_partial_emoji

class EmbedBuilder(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        # CLEANUP (dark-fixes pass #2): "embed_templates" is already
        # created by database.py's central init_db() before the bot
        # comes online, so having every slash command in this cog
        # re-run ensure_table() first was a harmless but pointless
        # duplicate schema source (same table defined in two places).
        # Not a hot-path perf issue like triggers.py/customcommands.py
        # (these are low-frequency slash commands, not on_message), so
        # this is cleanup only, not a fix. The per-command calls below
        # are left in place deliberately as defense-in-depth cheap
        # insurance, since IF NOT EXISTS makes them free no-ops now.
        await self.ensure_table()

    async def ensure_table(self):
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS embed_templates (
                    guild_id INTEGER,
                    name TEXT,
                    data TEXT,
                    PRIMARY KEY (guild_id, name)
                )
            """)
            await db.commit()

    def parse_color(self, color) -> discord.Color:
        if isinstance(color, int) and not isinstance(color, bool):
            if 0 <= color <= 0xFFFFFF:
                return discord.Color(color)
            return discord.Color.blurple()
        if not isinstance(color, str):
            return discord.Color.blurple()
        color = color.strip().lower()
        colors = {
            "red": discord.Color.red(), "blue": discord.Color.blue(),
            "green": discord.Color.green(), "gold": discord.Color.gold(),
            "purple": discord.Color.purple(), "orange": discord.Color.orange(),
            "pink": discord.Color.pink(), "white": discord.Color.from_rgb(255, 255, 255),
            "black": discord.Color.from_rgb(0, 0, 0), "blurple": discord.Color.blurple(),
            "teal": discord.Color.teal(), "yellow": discord.Color.yellow(),
        }
        if color in colors:
            return colors[color]
        try:
            color = color.lstrip("#")
            return discord.Color(int(color, 16))
        except Exception:
            return discord.Color.blurple()

    def build_embed(self, data: dict) -> discord.Embed:
        embed = discord.Embed()
        if not isinstance(data, dict):
            return embed
        if data.get("title"):
            embed.title = data["title"]
        if data.get("description"):
            embed.description = data["description"]
        if data.get("url"):
            embed.url = data["url"]
        if data.get("color") is not None:
            embed.color = self.parse_color(data["color"])

        footer = data.get("footer")
        if isinstance(footer, dict):
            if footer.get("text") or footer.get("icon_url"):
                embed.set_footer(text=footer.get("text") or "", icon_url=footer.get("icon_url"))
        elif footer:
            embed.set_footer(text=footer, icon_url=data.get("footer_icon"))

        image = data.get("image")
        if isinstance(image, dict):
            if image.get("url"):
                embed.set_image(url=image["url"])
        elif image:
            embed.set_image(url=image)

        thumbnail = data.get("thumbnail")
        if isinstance(thumbnail, dict):
            if thumbnail.get("url"):
                embed.set_thumbnail(url=thumbnail["url"])
        elif thumbnail:
            embed.set_thumbnail(url=thumbnail)

        author = data.get("author")
        if isinstance(author, dict):
            if author.get("name"):
                embed.set_author(
                    name=author["name"],
                    url=author.get("url"),
                    icon_url=author.get("icon_url"),
                )
        elif author:
            embed.set_author(name=author, icon_url=data.get("author_icon"))

        ts = data.get("timestamp")
        if ts:
            try:
                embed.timestamp = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            except Exception:
                pass

        if data.get("fields"):
            for field in data["fields"]:
                if isinstance(field, dict):
                    embed.add_field(
                        name=field.get("name", "Field"),
                        value=field.get("value", "Value"),
                        inline=field.get("inline", False),
                    )
        return embed

    def _doc_to_message_spec(self, raw: str):
        try:
            doc = json.loads(raw)
        except Exception:
            return None, [], [], [], {}, None

        if isinstance(doc, dict) and any(k in doc for k in ("embeds", "content", "buttons", "select_menus", "components")):
            content = doc.get("content") or None
            embeds = [self.build_embed(e) for e in (doc.get("embeds") or [])]
            buttons = doc.get("buttons") or []
            select_menus = doc.get("select_menus") or []
            panel_config = doc.get("panel_config") or {}
            unsupported = None

            if doc.get("components") and not buttons and not select_menus:
                unsupported = "This template contains raw Discord components that are not supported by /embed_send. Please send it from the Dashboard Message & Role Studio."
            elif not isinstance(buttons, list) or not isinstance(select_menus, list) or not isinstance(panel_config, dict):
                unsupported = "This template has malformed component configuration."
            else:
                for btn in buttons:
                    if not isinstance(btn, dict):
                        unsupported = "This template has malformed button data."
                        break
                    if str(btn.get("color") or "").lower() == "link" or btn.get("style") == 5 or (btn.get("url") and not (btn.get("role_id") or btn.get("role"))):
                        unsupported = "This template contains link buttons that cannot be managed via /embed_send. Please send it from the Dashboard Message & Role Studio."
                        break

            return content, embeds, buttons, select_menus, panel_config, unsupported

        return None, [self.build_embed(doc)], [], [], {}, None

    def _doc_to_content_and_embeds(self, raw: str) -> tuple[str | None, list[discord.Embed]]:
        """
        Embed Builder v2: embed_templates.data now stores the WHOLE
        message as {"content": "...", "embeds": [ {...}, {...} ]}
        (dashboard/api/embedbuilder.py's save route). Older templates
        saved before that change are still just a single embed dict —
        those are treated as a one-embed, no-content message so every
        template saved before this pass keeps working exactly as it
        did.
        """
        content, embeds, _, _, _, _ = self._doc_to_message_spec(raw)
        return content, embeds

    @staticmethod
    def _validate_component_emoji(raw_emoji) -> tuple[bool, str | None]:
        if raw_emoji is None:
            return True, None
        raw_em = str(raw_emoji).strip()
        if not raw_em:
            return True, None
        if re.match(r"^<(a?):(\w+):(\d+)>$", raw_em):
            return True, None
        if raw_em.isascii() and raw_em.isdigit() and 15 <= len(raw_em) <= 22:
            return True, None
        if _emoji_lib.is_emoji(raw_em):
            return True, None
        return False, f"Invalid emoji `{raw_em}`"

    def _validate_role_target(self, interaction: discord.Interaction, raw_role_id, label: str) -> tuple[int | None, str | None]:
        role_str = str(raw_role_id or "").strip()
        if not role_str.isdigit():
            return None, f"{label} is missing a valid role ID."
        role_id = int(role_str)
        role = interaction.guild.get_role(role_id)
        if not role:
            return None, f"{label}: role `{role_id}` was not found in this server."
        if role.is_default():
            return None, f"{label}: cannot assign the `@everyone` role."
        if role.managed:
            return None, f"{label}: cannot assign managed integration role `{role.name}`."
        if role.permissions.administrator:
            return None, f"{label}: cannot assign role `{role.name}` with Administrator permission."
        can_bot, bot_err = check_bot_role_position(interaction.guild, role)
        if not can_bot:
            return None, f"{label}: {bot_err}"
        if interaction.user.id != interaction.guild.owner_id and role >= interaction.user.top_role:
            return None, f"{label}: role `{role.name}` is at or above your highest role."
        return role_id, None

    def _build_draft_view(self, buttons: list, select_menus: list) -> discord.ui.View:
        color_map = {
            "blurple": discord.ButtonStyle.primary, "primary": discord.ButtonStyle.primary, 1: discord.ButtonStyle.primary,
            "gray": discord.ButtonStyle.secondary, "grey": discord.ButtonStyle.secondary, "secondary": discord.ButtonStyle.secondary, 2: discord.ButtonStyle.secondary,
            "green": discord.ButtonStyle.success, "success": discord.ButtonStyle.success, 3: discord.ButtonStyle.success,
            "red": discord.ButtonStyle.danger, "danger": discord.ButtonStyle.danger, 4: discord.ButtonStyle.danger,
        }
        view = discord.ui.View(timeout=None)
        for chunk_idx, i in enumerate(range(0, min(len(buttons), 25), 5)):
            for b_idx, btn in enumerate(buttons[i:i+5]):
                b_role = str(btn.get("role_id") or btn.get("role") or "").strip()
                b_label = (str(btn.get("label") or "").strip() or "Role")[:80]
                b_style = color_map.get(btn.get("color") or btn.get("style"), discord.ButtonStyle.primary)
                b_emoji = as_partial_emoji(btn.get("emoji")) if btn.get("emoji") else None
                view.add_item(discord.ui.Button(
                    label=b_label,
                    emoji=b_emoji,
                    style=b_style,
                    custom_id=f"rr_{b_role}_draft_{chunk_idx}_{b_idx}",
                ))
        btn_rows = (len(buttons) + 4) // 5 if buttons else 0
        for s_idx, sm in enumerate(select_menus):
            row_idx = btn_rows + s_idx
            opts = []
            for opt in (sm.get("options") or [])[:25]:
                o_role = str(opt.get("role_id") or opt.get("value") or "").strip()
                o_label = (str(opt.get("label") or "").strip() or "Role Option")[:100]
                o_desc = str(opt.get("description") or "").strip()[:100] if opt.get("description") else None
                o_emoji = as_partial_emoji(opt.get("emoji")) if opt.get("emoji") else None
                opts.append(discord.SelectOption(label=o_label, value=o_role, description=o_desc, emoji=o_emoji))
            view.add_item(discord.ui.Select(
                custom_id=f"rr_sel_draft_{row_idx}",
                placeholder=(str(sm.get("placeholder") or "").strip() or "Select a role...")[:150],
                min_values=1,
                max_values=1,
                options=opts,
                row=row_idx,
            ))
        return view

    @app_commands.command(name="embed_create", description="Create and send a custom embed")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def embed_create(self, interaction: discord.Interaction, channel: discord.TextChannel,
                           title: str = None, description: str = None, color: str = "blurple",
                           footer: str = None, image: str = None, thumbnail: str = None,
                           author: str = None, save_as: str = None):
        await self.ensure_table()
        data = {"title": title, "description": description, "color": color,
                "footer": footer, "image": image, "thumbnail": thumbnail, "author": author}
        embed = self.build_embed(data)
        if not title and not description:
            await interaction.response.send_message("You need at least a title or description.", ephemeral=True)
            return
        msg = await channel.send(embed=embed)
        if save_as:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("""
                    INSERT OR REPLACE INTO embed_templates (guild_id, name, data) VALUES (?, ?, ?)
                """, (interaction.guild.id, save_as.lower(), json.dumps(data)))
                await db.commit()
            await interaction.response.send_message(
                f"Embed sent to {channel.mention} and saved as `{save_as}`!\nMessage ID: `{msg.id}`", ephemeral=True)
        else:
            await interaction.response.send_message(
                f"Embed sent to {channel.mention}!\nMessage ID: `{msg.id}`", ephemeral=True)

    @app_commands.command(name="embed_field", description="Add a field to an existing embed")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def embed_field(self, interaction: discord.Interaction, message_id: str,
                          field_name: str, field_value: str, inline: bool = False):
        msg_id = int(message_id)
        for ch in interaction.guild.text_channels:
            try:
                msg = await ch.fetch_message(msg_id)
                if not msg.embeds:
                    await interaction.response.send_message("No embed found on that message.", ephemeral=True)
                    return
                embed = msg.embeds[0]
                embed.add_field(name=field_name, value=field_value, inline=inline)
                await msg.edit(embed=embed)
                await interaction.response.send_message("Field added.", ephemeral=True)
                return
            except:
                continue
        await interaction.response.send_message("Message not found.", ephemeral=True)

    @app_commands.command(name="embed_edit", description="Edit an existing embed sent by the bot")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def embed_edit(self, interaction: discord.Interaction, message_id: str,
                         title: str = None, description: str = None, color: str = None,
                         footer: str = None, image: str = None, thumbnail: str = None):
        msg_id = int(message_id)
        for ch in interaction.guild.text_channels:
            try:
                msg = await ch.fetch_message(msg_id)
                if not msg.embeds:
                    await interaction.response.send_message("No embed found.", ephemeral=True)
                    return
                embed = msg.embeds[0].copy()
                if title: embed.title = title
                if description: embed.description = description
                if color: embed.color = self.parse_color(color)
                if footer: embed.set_footer(text=footer)
                if image: embed.set_image(url=image)
                if thumbnail: embed.set_thumbnail(url=thumbnail)
                await msg.edit(embed=embed)
                await interaction.response.send_message("Embed updated.", ephemeral=True)
                return
            except:
                continue
        await interaction.response.send_message("Message not found.", ephemeral=True)

    @app_commands.command(name="embed_send", description="Send a saved embed template to a channel")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def embed_send(self, interaction: discord.Interaction, name: str, channel: discord.TextChannel):
        await self.ensure_table()
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT data FROM embed_templates WHERE guild_id=? AND name=?",
                (interaction.guild.id, name.lower()))
            row = await cursor.fetchone()
        if not row:
            await interaction.response.send_message(f"No template found with name `{name}`.", ephemeral=True)
            return

        content, embeds, buttons, select_menus, panel_config, unsupported = self._doc_to_message_spec(row[0])
        if unsupported:
            await interaction.response.send_message(unsupported, ephemeral=True)
            return

        if not content and not embeds and not buttons and not select_menus:
            await interaction.response.send_message(
                f"Template `{name}` is empty or corrupted.", ephemeral=True)
            return
        # Discord's own per-message cap — a template saved with more
        # than 10 embeds (shouldn't happen, dashboard enforces this,
        # but defends against a hand-edited row) is trimmed rather
        # than rejected outright.
        embeds = embeds[:10]

        if not buttons and not select_menus:
            await channel.send(content=content, embeds=embeds or None)
            await interaction.response.send_message(f"Template `{name}` sent to {channel.mention}.", ephemeral=True)
            return

        perms = interaction.user.guild_permissions
        if not (perms.administrator or perms.manage_roles):
            await interaction.response.send_message(
                "Templates with interactive role controls require **Manage Roles** or **Administrator** permission.",
                ephemeral=True,
            )
            return

        if len(buttons) > 25:
            await interaction.response.send_message("Template exceeds Discord's 25-button limit.", ephemeral=True)
            return
        if len(select_menus) > 5:
            await interaction.response.send_message("Template exceeds Discord's 5-select-menu limit.", ephemeral=True)
            return
        btn_rows = (len(buttons) + 4) // 5 if buttons else 0
        if btn_rows + len(select_menus) > 5:
            await interaction.response.send_message(
                f"Template exceeds Discord's 5 Action Row limit ({btn_rows + len(select_menus)} rows).",
                ephemeral=True,
            )
            return

        for b_idx, btn in enumerate(buttons):
            _, err = self._validate_role_target(interaction, btn.get("role_id") or btn.get("role"), f"Button #{b_idx + 1}")
            if err:
                await interaction.response.send_message(err, ephemeral=True)
                return
            em_ok, em_err = self._validate_component_emoji(btn.get("emoji"))
            if not em_ok:
                await interaction.response.send_message(f"Button #{b_idx + 1}: {em_err}", ephemeral=True)
                return

        for s_idx, sm in enumerate(select_menus):
            opts = sm.get("options") or []
            if not isinstance(opts, list) or not opts:
                await interaction.response.send_message(f"Select menu #{s_idx + 1} has no options.", ephemeral=True)
                return
            if len(opts) > 25:
                await interaction.response.send_message(f"Select menu #{s_idx + 1} exceeds 25 options.", ephemeral=True)
                return
            for o_idx, opt in enumerate(opts):
                if not isinstance(opt, dict):
                    await interaction.response.send_message(f"Select menu #{s_idx + 1}, option #{o_idx + 1} is malformed.", ephemeral=True)
                    return
                _, err = self._validate_role_target(
                    interaction,
                    opt.get("role_id") or opt.get("value"),
                    f"Select menu #{s_idx + 1}, option #{o_idx + 1}",
                )
                if err:
                    await interaction.response.send_message(err, ephemeral=True)
                    return
                em_ok, em_err = self._validate_component_emoji(opt.get("emoji"))
                if not em_ok:
                    await interaction.response.send_message(f"Select menu #{s_idx + 1}, option #{o_idx + 1}: {em_err}", ephemeral=True)
                    return

        rr_cog = self.bot.get_cog("ReactionRoles")
        if not rr_cog:
            await interaction.response.send_message(
                "Reaction Roles system is currently unavailable; template was not sent.",
                ephemeral=True,
            )
            return

        await rr_cog.ensure_table()
        draft_view = self._build_draft_view(buttons, select_menus)
        msg = await channel.send(content=content, embeds=embeds or None, view=draft_view)

        try:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("""
                    INSERT OR REPLACE INTO reaction_role_panels
                    (message_id, guild_id, exclusive, max_roles, require_confirmation)
                    VALUES (?, ?, ?, ?, ?)
                """, (
                    msg.id,
                    interaction.guild.id,
                    int(bool(panel_config.get("exclusive"))),
                    int(panel_config.get("max_roles") or 0),
                    int(bool(panel_config.get("require_confirmation"))),
                ))

                await db.execute("DELETE FROM reaction_role_select_options WHERE message_id = ?", (msg.id,))
                await db.execute("DELETE FROM reaction_role_selects WHERE message_id = ?", (msg.id,))
                await db.execute("DELETE FROM reaction_roles WHERE message_id = ?", (msg.id,))
                await db.execute("DELETE FROM reaction_role_expiry WHERE message_id = ? AND user_id = 0", (msg.id,))

                for chunk_idx, i in enumerate(range(0, min(len(buttons), 25), 5)):
                    for b_idx, btn in enumerate(buttons[i:i+5]):
                        b_role = int(str(btn.get("role_id") or btn.get("role")).strip())
                        b_label = (str(btn.get("label") or "").strip() or "Role")[:80]
                        b_emoji = str(btn.get("emoji") or "").strip() or None
                        b_color = str(btn.get("color") or "blurple").lower()
                        b_booster = int(bool(btn.get("booster_only")))
                        raw_req = btn.get("required_role_id")
                        b_req = int(str(raw_req).strip()) if raw_req and str(raw_req).strip().isdigit() else None
                        b_expiry = int(btn.get("expiry_days") or 0)
                        b_custom_id = f"rr_{b_role}_{msg.id}_{chunk_idx}_{b_idx}"

                        await db.execute("""
                            INSERT INTO reaction_roles
                            (guild_id, channel_id, message_id, button_label, button_emoji,
                             button_color, role_id, booster_only, required_role_id,
                             row_index, button_index, custom_id)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            interaction.guild.id, channel.id, msg.id, b_label, b_emoji,
                            b_color, b_role, b_booster, b_req, chunk_idx, b_idx, b_custom_id,
                        ))
                        if b_expiry > 0:
                            expires_str = (datetime.now(timezone.utc) + timedelta(days=b_expiry)).isoformat()
                            await db.execute("""
                                INSERT OR REPLACE INTO reaction_role_expiry
                                (guild_id, user_id, role_id, message_id, expires_at)
                                VALUES (?, 0, ?, ?, ?)
                            """, (interaction.guild.id, b_role, msg.id, expires_str))

                for s_idx, sm in enumerate(select_menus):
                    row_idx = btn_rows + s_idx
                    s_custom_id = f"rr_sel_{msg.id}_{row_idx}"
                    s_placeholder = (str(sm.get("placeholder") or "").strip() or "Select a role...")[:150]
                    cursor = await db.execute("""
                        INSERT INTO reaction_role_selects
                        (guild_id, channel_id, message_id, row_index, custom_id, placeholder, min_values, max_values)
                        VALUES (?, ?, ?, ?, ?, ?, 1, 1)
                    """, (interaction.guild.id, channel.id, msg.id, row_idx, s_custom_id, s_placeholder))
                    select_id = cursor.lastrowid

                    for opt_pos, opt in enumerate(sm.get("options") or []):
                        opt_role = int(str(opt.get("role_id") or opt.get("value")).strip())
                        opt_label = (str(opt.get("label") or "").strip() or "Role Option")[:100]
                        opt_desc = str(opt.get("description") or "").strip()[:100] or None
                        opt_emoji = str(opt.get("emoji") or "").strip() or None
                        opt_booster = int(bool(opt.get("booster_only")))
                        raw_req = opt.get("required_role_id")
                        opt_req = int(str(raw_req).strip()) if raw_req and str(raw_req).strip().isdigit() else None
                        opt_expiry = int(opt.get("expiry_days") or 0)
                        await db.execute("""
                            INSERT INTO reaction_role_select_options
                            (select_id, message_id, role_id, label, description, emoji, booster_only, required_role_id, expiry_days, position)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (select_id, msg.id, opt_role, opt_label, opt_desc, opt_emoji, opt_booster, opt_req, opt_expiry, opt_pos))
                        if opt_expiry > 0:
                            expires_str = (datetime.now(timezone.utc) + timedelta(days=opt_expiry)).isoformat()
                            await db.execute("""
                                INSERT OR REPLACE INTO reaction_role_expiry
                                (guild_id, user_id, role_id, message_id, expires_at)
                                VALUES (?, 0, ?, ?, ?)
                            """, (interaction.guild.id, opt_role, msg.id, expires_str))

                await db.commit()

            canonical_view = await rr_cog.build_view(msg.id)
            await msg.edit(view=canonical_view)
            self.bot.add_view(canonical_view, message_id=msg.id)
        except Exception as exc:
            try:
                async with aiosqlite.connect(DB_PATH) as db:
                    await db.execute("DELETE FROM reaction_role_select_options WHERE message_id = ?", (msg.id,))
                    await db.execute("DELETE FROM reaction_role_selects WHERE message_id = ?", (msg.id,))
                    await db.execute("DELETE FROM reaction_roles WHERE message_id = ?", (msg.id,))
                    await db.execute("DELETE FROM reaction_role_panels WHERE message_id = ?", (msg.id,))
                    await db.execute("DELETE FROM reaction_role_expiry WHERE message_id = ? AND user_id = 0", (msg.id,))
                    await db.commit()
            except Exception:
                pass
            try:
                await msg.delete()
            except Exception:
                pass
            await interaction.response.send_message(
                f"Failed to register interactive controls for template `{name}` ({exc}). Message was rolled back.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            f"Template `{name}` sent to {channel.mention} with interactive reaction role controls!",
            ephemeral=True,
        )

    @app_commands.command(name="embed_list", description="List all saved embed templates")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def embed_list(self, interaction: discord.Interaction):
        await self.ensure_table()
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("SELECT name FROM embed_templates WHERE guild_id=?", (interaction.guild.id,))
            rows = await cursor.fetchall()
        if not rows:
            await interaction.response.send_message("No saved templates yet.", ephemeral=True)
            return
        embed = discord.Embed(title="Saved Embed Templates", color=discord.Color.blurple())
        embed.description = "\n".join(f"• `{row[0]}`" for row in rows)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="embed_delete_template", description="Delete a saved embed template")
    @app_commands.checks.has_permissions(administrator=True)
    async def embed_delete_template(self, interaction: discord.Interaction, name: str):
        await self.ensure_table()
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("DELETE FROM embed_templates WHERE guild_id=? AND name=?",
                            (interaction.guild.id, name.lower()))
            await db.commit()
        await interaction.response.send_message(f"Template `{name}` deleted.", ephemeral=True)

async def setup(bot):
    await bot.add_cog(EmbedBuilder(bot))
