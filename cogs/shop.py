import asyncio
import discord
from discord.ext import commands, tasks
from discord import app_commands
import aiosqlite
import json
from datetime import datetime, timezone
from database import DB_PATH
from utils.formatters import snapshot_user, now_iso
from utils.economy_safe import safe_deduct, safe_decrement_stock, InsufficientBalance
from utils.currency import get_currency_config, for_currency
from utils.emoji import CHECK_EMOJI
from utils.discord_limits import COMPONENT_ROWS_MAX
from utils.timed_ownership import (
    open_purchase, update_purchase, claim_purchase_transition,
    refund_purchase, format_remaining, parse_time, CATEGORY_COLOR,
    PURCHASE_PENDING, PURCHASE_DELIVERING, PURCHASE_DELIVERED, PURCHASE_UNCERTAIN,
    PURCHASE_FAILED,
    live_purchase_scope, begin_delivery_intent, settle_delivery_intent,
    mark_provenance_tracked, INTENT_KIND_DISCORD_ROLE, INTENT_ABSENT, INTENT_RECORDED,
)
from utils.task_lifecycle import ensure_started, wait_until_client_ready

SHOP_COLOR = 0x7c5cbf


class BuyView(discord.ui.View):
    def __init__(self, item_id: int, item_name: str, price: int):
        super().__init__(timeout=60)
        self.item_id   = item_id
        self.item_name = item_name
        self.price     = price

    @discord.ui.button(label="Buy", style=discord.ButtonStyle.green,
                       emoji="🛒")
    async def buy(self, interaction: discord.Interaction,
                  button: discord.ui.Button):
        await process_purchase(interaction, self.item_id)


# Rank Card foundation / Equip system: lets a member pick which owned
# role/temp_role item to wear from /inventory. Shares equip_role()
# (utils/equip_engine.py) with the auto-equip-on-grant path in
# utils/reward_engine.py — this is purely the manual-swap entry point,
# same underlying logic either way.
class InventoryEquipSelect(discord.ui.Select):
    def __init__(self, guild_id: int, user_id: int,
                 role_items: list[dict], equipped_name: str | None):
        options = []
        for it in role_items[:25]:
            label = it["item_name"]
            # The "equipped" marker goes in the option's emoji field, not in
            # its label: select-option labels are plain text, so a custom
            # emoji token there would render as the literal text
            # <a:check:id> instead of the glyph.
            equipped_emoji = None
            if it["item_name"] == equipped_name:
                label = f"{label} (equipped)"
                equipped_emoji = CHECK_EMOJI
            options.append(discord.SelectOption(
                label=label[:100], value=it["item_name"][:100],
                emoji=equipped_emoji))
        super().__init__(
            placeholder="Equip a role...", options=options,
            custom_id="inventory_equip_select")
        self.guild_id = guild_id
        self.user_id  = user_id

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "This isn't your inventory.", ephemeral=True)
            return
        from utils.equip_engine import equip_role
        result = await equip_role(
            interaction.client, self.guild_id, self.user_id, self.values[0])
        if result.get("success"):
            await interaction.response.send_message(
                f"Equipped role: **{result['role_name']}**",
                ephemeral=True)
        else:
            await interaction.response.send_message(
                f"Could not equip that role — {result.get('error', 'something went wrong.')}",
                ephemeral=True)


class InventoryEquipView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int,
                 role_items: list[dict], equipped_name: str | None):
        super().__init__(timeout=120)
        self.add_item(InventoryEquipSelect(
            guild_id, user_id, role_items, equipped_name))


async def process_purchase(interaction: discord.Interaction,
                            item_id: int, *, confirmed: bool = False,
                            expected_terms: tuple | None = None):
    """Run one purchase. Operations opened inside are live in this process.

    The reconciler never parks a live delivery as stranded, however slow it is;
    the scope releases them on every exit path, including cancellation.

    Published Designs may require one purchase confirmation. The design is
    resolved from the clicked message, not from the product id, so the same
    product can be offered with different confirmation policies. Confirmation
    only gates entry to the canonical executor; that executor reloads and
    revalidates the product before any charge or delivery.
    """
    if not confirmed:
        policy = await _published_purchase_policy(interaction, item_id)
        if policy is not None:
            if policy["error"]:
                await interaction.response.send_message(
                    policy["error"], ephemeral=True)
                return
            if policy["requires_confirmation"]:
                await _send_purchase_confirmation(interaction, policy["context"])
                return
    with live_purchase_scope():
        if confirmed:
            return await _process_purchase(
                interaction, item_id, confirmed=True, expected_terms=expected_terms)
        return await _process_purchase(interaction, item_id)


async def _edit_prestige_response(interaction: discord.Interaction, **kwargs):
    """Edit the ephemeral Prestige response before or after acknowledgement."""
    if interaction.response.is_done():
        edit = getattr(interaction, "edit_original_response", None)
        if callable(edit):
            await edit(**kwargs)
            return
    await interaction.response.edit_message(**kwargs)


async def _complete_prestige_purchase(interaction: discord.Interaction, *,
                                      guild_id: int, user_id: int, item_id: int,
                                      item_name: str, tier: int, price: int):
    """Runs the confirmed I-V purchase and answers the Confirm-button click.
    Prestige purchase is manual-equip only: it never grants Discord role automatically.
    Member must equip via /inventory Prestige tab.
    """
    from utils.prestige import (
        purchase_prestige, PrestigeError, tier_label,
    )
    try:
        result = await purchase_prestige(
            guild_id, user_id, tier, price,
            item_name=item_name, item_id=item_id,
            display_name=interaction.user.display_name,
        )
    except PrestigeError as e:
        await _edit_prestige_response(interaction, content=str(e), embed=None, view=None)
        return

    cur = await get_currency_config(guild_id)
    cc = cur["coins"]
    embed = discord.Embed(
        title="⭐ Prestige Unlocked",
        description=(
            f"{interaction.user.mention} is now **Prestige "
            f"{tier_label(result['new_tier'])}**."),
        color=0xFFD700)
    embed.add_field(
        name=f"{cc['name']} reset",
        value=f"Your {cc['emoji']} **{cc['name']}** were reset to **0**.",
        inline=False)
    embed.add_field(
        name=f"Level / XP / {cur['diamonds']['name']}",
        value=(f"**Untouched** — your level, XP and "
               f"{cur['diamonds']['emoji']} {cur['diamonds']['name']} are safe."),
        inline=False)
    await _edit_prestige_response(interaction, content=None, embed=embed, view=None)


class PrestigeConfirmView(discord.ui.View):
    """Confirm/Cancel for Prestige I-V. Only the buyer can press it. VI never uses this view."""

    def __init__(self, user_id: int, guild_id: int, item_id: int,
                 item_name: str, tier: int, price: int):
        super().__init__(timeout=60)
        self.user_id, self.guild_id = user_id, guild_id
        self.item_id, self.item_name = item_id, item_name
        self.tier, self.price = tier, price
        self._used = False
        self.message: discord.Message | None = None

    async def on_timeout(self):
        # Disable both buttons on expiry so stale confirm can't be clicked.
        # For discord.py 2.7.1 the correct API is Message.edit with the disabled View;
        # for ephemeral original responses the stored Message from original_response() supports edit().
        # Make expiry visibly clear by replacing the embed with a bilingual expired notice.
        for child in self.children:
            child.disabled = True
        self._used = True
        expired = discord.Embed(
            title="<a:warning:1576409585596760177> Confirmation expired — انتهت صلاحية التأكيد",
            description=(
                "This confirmation has expired. Nothing was changed. Please run the purchase again to get a new confirmation.\n"
                "انتهت صلاحية هذا التأكيد. لم يتم تغيير أي شيء. يرجى إعادة محاولة الشراء للحصول على تأكيد جديد."
            ),
            color=0x95A5A6,
        )
        expired.set_footer(text="Expired after 60 seconds. | منتهي بعد 60 ثانية.")
        if self.message:
            try:
                await self.message.edit(embed=expired, view=self)
            except Exception:
                pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "This confirmation belongs to someone else.", ephemeral=True)
            return False
        if self._used:
            await interaction.response.send_message("Already processed.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm & reset Coins", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self._used:
            await interaction.response.send_message(
                "Already processed.", ephemeral=True)
            return
        self._used = True
        # Disable both buttons immediately to guard double-click race
        for child in self.children:
            child.disabled = True
        try:
            await interaction.response.defer()
        except Exception:
            pass
        self.stop()
        # Use edit_message after defer if needed, but _complete handles response edit
        # We need to handle both deferred and not: try edit via followup
        try:
            await _complete_prestige_purchase(
                interaction, guild_id=self.guild_id, user_id=self.user_id,
                item_id=self.item_id, item_name=self.item_name,
                tier=self.tier, price=self.price)
        except Exception as e:
            print(f"[SHOP] Prestige confirm failed: {e}")
            try:
                await interaction.followup.send(str(e), ephemeral=True)
            except Exception:
                pass

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self._used:
            await interaction.response.send_message("Already processed.", ephemeral=True)
            return
        self._used = True
        for child in self.children:
            child.disabled = True
        self.stop()
        try:
            await interaction.response.edit_message(
                content="Purchase cancelled. Nothing was changed.", embed=None, view=None)
        except Exception:
            try:
                await interaction.followup.send("Purchase cancelled.", ephemeral=True)
            except Exception:
                pass


_PURCHASE_TERM_FIELDS = (
    "name", "price", "price_diamonds", "type", "prestige_tier", "option_of_id",
    "role_id", "duration_hours", "required_level", "required_role_id",
    "xp_boost_multiplier",
)


def _purchase_terms(item: dict) -> tuple:
    return tuple(item.get(field) for field in _PURCHASE_TERM_FIELDS)


def _design_entry_ids(design: dict) -> set[int]:
    action = design.get("action") if isinstance(design, dict) else None
    entries = action.get("entries") if isinstance(action, dict) else None
    ids = set()
    for entry in entries if isinstance(entries, list) else []:
        value = entry.get("product_id") if isinstance(entry, dict) else None
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            ids.add(value)
    return ids


def _design_roster_ids(design: dict) -> set[int]:
    products = design.get("products") if isinstance(design, dict) else None
    return {
        value for value in products if isinstance(value, int)
        and not isinstance(value, bool) and value > 0
    } if isinstance(products, list) else set()


def _positive_id(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = int(value)
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


async def _published_design_context(guild_id, shop_message_id, item_id, *,
                                     publication_id=None, design_id=None):
    """Load the Publication, its current saved Design, and authoritative item.

    Publication rows retain the public message id through update/replacement
    states. The exact message id is therefore the runtime binding; legacy Shop
    messages without a Publication keep their existing immediate behavior.
    """
    guild_id = _positive_id(guild_id)
    shop_message_id = _positive_id(shop_message_id)
    item_id = _positive_id(item_id)
    publication_id = _positive_id(publication_id)
    design_id = _positive_id(design_id)
    if guild_id is None or shop_message_id is None or item_id is None:
        return None

    where = ["p.guild_id=?", "p.message_id=?"]
    params = [item_id, guild_id, shop_message_id]
    if publication_id is not None:
        where.append("p.id=?")
        params.append(publication_id)
    if design_id is not None:
        where.append("p.design_id=?")
        params.append(design_id)

    query = """
        SELECT p.guild_id, p.id AS publication_id, p.design_id,
               p.channel_id, p.message_id AS shop_message_id,
               d.design_json,
               i.id AS item_id, i.name, i.price, i.price_diamonds, i.type,
               i.prestige_tier, i.option_of_id, i.role_id, i.duration_hours,
               i.required_level, i.required_role_id, i.xp_boost_multiplier,
               i.enabled AS item_enabled,
               parent.id AS parent_id, parent.enabled AS parent_enabled,
               parent.option_of_id AS parent_option_of_id
        FROM shop_publications p
        LEFT JOIN shop_designs d
          ON d.id = p.design_id AND d.guild_id = p.guild_id
        LEFT JOIN shop_items i
          ON i.id = ? AND i.guild_id = p.guild_id
        LEFT JOIN shop_items parent
          ON parent.id = i.option_of_id AND parent.guild_id = i.guild_id
        WHERE %s
        ORDER BY p.id DESC LIMIT 1
    """ % " AND ".join(where)

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(query, params)
        row = await cursor.fetchone()
    if row is None:
        return None
    context = dict(row)
    raw_design = context.pop("design_json", None)
    try:
        context["design"] = json.loads(raw_design) if raw_design else None
    except (TypeError, ValueError):
        context["design"] = None
    return context


def _published_policy_from_context(context: dict | None, item_id: int):
    if context is None:
        return None
    design = context.get("design")
    item_available = context.get("item_id") is not None and bool(context.get("item_enabled"))
    error = None
    if not isinstance(design, dict):
        error = "This published Shop design is no longer available. Nothing was purchased."
    elif not item_available:
        error = "This item is no longer available. Nothing was purchased."
    elif item_id not in _design_entry_ids(design):
        error = "This purchase is not part of the published Shop design. Nothing was purchased."
    elif context.get("option_of_id") is not None:
        parent_ok = (
            context.get("parent_id") is not None
            and bool(context.get("parent_enabled"))
            and context.get("parent_option_of_id") is None
            and context.get("option_of_id") in _design_roster_ids(design)
        )
        if not parent_ok:
            error = "This option is no longer available. Nothing was purchased."
    elif item_id not in _design_roster_ids(design):
        error = "This purchase is not part of the published Shop design. Nothing was purchased."
    action = design.get("action") if isinstance(design, dict) else None
    if (error is None and isinstance(action, dict)
            and "require_confirmation" in action
            and not isinstance(action.get("require_confirmation"), bool)):
        error = "This published Shop design has an invalid confirmation setting. Nothing was purchased."
    return {
        "context": context,
        "requires_confirmation": (
            isinstance(action, dict) and action.get("require_confirmation") is True),
        "error": error,
    }


async def _published_purchase_policy(interaction: discord.Interaction, item_id: int):
    guild_id = _positive_id(getattr(interaction.guild, "id", None))
    message = getattr(interaction, "message", None)
    message_id = message.get("id") if isinstance(message, dict) else getattr(message, "id", None)
    message_id = _positive_id(message_id)
    if guild_id is None or message_id is None:
        return None
    context = await _published_design_context(guild_id, message_id, item_id)
    return _published_policy_from_context(context, item_id)


async def _send_purchase_confirmation(interaction: discord.Interaction,
                                      context: dict):
    cur = await get_currency_config(interaction.guild.id)
    if context.get("price_diamonds"):
        amount = int(context.get("price_diamonds") or 0)
        unit = cur["diamonds"]
        price_text = f"{unit['emoji']} **{amount:,} {unit['name']}**"
    elif context.get("price"):
        amount = int(context.get("price") or 0)
        unit = cur["coins"]
        price_text = f"{unit['emoji']} **{amount:,} {unit['name']}**"
    else:
        price_text = "**Free**"

    item_id = int(context["item_id"])
    description = (
        f"Confirm purchasing **{context.get('name') or ('Product #' + str(item_id))}** "
        f"for {price_text}.\n\nNothing has been charged. Confirm within 60 seconds, "
        "or cancel to keep your balance and stock unchanged.")
    if context.get("type") == "prestige" and context.get("prestige_tier") in (1, 2, 3, 4, 5):
        coins, diamonds = cur["coins"], cur["diamonds"]
        description += (
            f"\n\nThis Prestige purchase resets your {coins['emoji']} **{coins['name']}** "
            f"to **0**. Your level, XP, {diamonds['emoji']} {diamonds['name']}, "
            "streak and daily claims are unchanged.")
    embed = discord.Embed(
        title="Confirm purchase", description=description, color=0xE67E22)
    embed.set_footer(text="Cannot be undone · Confirm within 60 seconds")
    view = PurchaseConfirmView(interaction.user.id, context)
    await interaction.response.send_message(
        embed=embed, ephemeral=True, view=view)
    try:
        view.message = await interaction.original_response()
        view._message_binding_ready = _positive_id(getattr(view.message, "id", None)) is not None
    except Exception:
        pass


class PurchaseConfirmView(discord.ui.View):
    """One buyer-only, context-bound confirmation for a Design purchase."""

    def __init__(self, user_id: int, context: dict):
        super().__init__(timeout=60)
        self.user_id = int(user_id)
        self.guild_id = int(context["guild_id"])
        self.publication_id = int(context["publication_id"])
        self.design_id = int(context["design_id"])
        self.channel_id = int(context["channel_id"])
        self.shop_message_id = int(context["shop_message_id"])
        self.item_id = int(context["item_id"])
        self.terms = _purchase_terms(context)
        self._used = False
        self._lock = asyncio.Lock()
        self._message_binding_ready = False
        self.message: discord.Message | None = None

    def _disable_controls(self):
        for child in self.children:
            child.disabled = True

    async def _claim(self) -> bool:
        # The lock makes the check-and-consume transition explicit. A second
        # callback can wait here, but it can never observe an unused view after
        # the first callback has claimed it.
        async with self._lock:
            if self._used:
                return False
            self._used = True
            self._disable_controls()
            self.stop()
            return True

    def _binding_error(self, interaction: discord.Interaction) -> str | None:
        if interaction.user.id != self.user_id:
            return "This confirmation belongs to someone else."
        if _positive_id(getattr(interaction.guild, "id", None)) != self.guild_id:
            return "This confirmation belongs to another server."
        if not self._message_binding_ready:
            return "This confirmation could not be verified."
        if self.message is not None:
            expected = _positive_id(getattr(self.message, "id", None))
            actual = _positive_id(getattr(interaction.message, "id", None))
            if expected is not None and actual != expected:
                return "This confirmation is not the one that was issued."
        channel_id = _positive_id(getattr(interaction, "channel_id", None))
        if channel_id is not None and channel_id != self.channel_id:
            return "This confirmation belongs to another channel."
        return None

    async def _reject(self, interaction: discord.Interaction, message: str):
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except Exception:
            pass

    async def _finish_with_error(self, interaction: discord.Interaction, message: str):
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.edit_message(
                    content=message, embed=None, view=None)
        except Exception:
            pass

    async def _remove_message_controls(self, interaction: discord.Interaction):
        if not interaction.response.is_done():
            return
        edit = getattr(interaction, "edit_original_response", None)
        if callable(edit):
            try:
                await edit(view=None)
                return
            except Exception:
                pass
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass

    async def on_timeout(self):
        if not await self._claim():
            return
        if self.message:
            try:
                await self.message.edit(
                    content="This confirmation expired. Nothing was purchased.",
                    embed=None, view=self)
            except Exception:
                pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        error = self._binding_error(interaction)
        if error:
            await self._reject(interaction, error)
            return False
        if self._used:
            await self._reject(interaction, "Already processed.")
            return False
        return True

    @discord.ui.button(label="Confirm purchase", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        error = self._binding_error(interaction)
        if error:
            await self._reject(interaction, error)
            return
        if not await self._claim():
            await self._reject(interaction, "Already processed.")
            return
        try:
            context = await _published_design_context(
                self.guild_id, self.shop_message_id, self.item_id,
                publication_id=self.publication_id, design_id=self.design_id)
            policy = _published_policy_from_context(context, self.item_id)
            if policy is None or policy["error"]:
                await self._finish_with_error(
                    interaction,
                    policy["error"] if policy and policy["error"] else
                    "This confirmation is no longer valid. Nothing was charged.")
                return
            if _purchase_terms(context) != self.terms:
                await self._finish_with_error(
                    interaction,
                    "The price or purchase details changed. Nothing was charged. "
                    "Click the Shop purchase again to review the current price "
                    "and confirm it.")
                return
            # The canonical executor reloads the item again and compares these
            # approved terms before any defer, charge, stock claim, or reward.
            await process_purchase(
                interaction, self.item_id, confirmed=True,
                expected_terms=self.terms)
            await self._remove_message_controls(interaction)
        except Exception as exc:
            print(f"[SHOP] Design purchase confirm failed: {exc}")
            await self._remove_message_controls(interaction)
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(
                        "The confirmation could not be completed. Check your purchase "
                        "history before trying again.", ephemeral=True)
                else:
                    await interaction.response.send_message(
                        "The confirmation could not be completed. Check your purchase "
                        "history before trying again.", ephemeral=True)
            except Exception:
                pass

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        error = self._binding_error(interaction)
        if error:
            await self._reject(interaction, error)
            return
        if not await self._claim():
            await self._reject(interaction, "Already processed.")
            return
        try:
            await interaction.response.edit_message(
                content="Purchase cancelled. Nothing was charged.", embed=None, view=None)
        except Exception:
            try:
                await interaction.followup.send(
                    "Purchase cancelled. Nothing was charged.", ephemeral=True)
            except Exception:
                pass


async def _check_role_purchase_block(interaction: discord.Interaction,
                                     guild_id: int, user_id: int,
                                     role_id: int) -> str | None:
    """Refuse a role purchase BEFORE charging or starting any timer when the
    member's role state is currently suspended or unconfirmed.
    """
    from utils.level_ops import _now as _ops_now
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            cur = await db.execute(
                "SELECT operation_id, holder FROM level_op_locks "
                "WHERE guild_id=? AND user_id=? AND expires_at > ? LIMIT 1",
                (guild_id, user_id, _ops_now()),
            )
            lock_row = await cur.fetchone()
            if lock_row:
                return (
                    "Another role or level operation is still running for your "
                    "account. Nothing was charged — please wait a moment and try again."
                )
        except Exception as exc:
            if "no such table" not in str(exc).lower():
                return (
                    "Could not verify active role operations right now. "
                    "Nothing was charged — please try again."
                )

        try:
            cur = await db.execute(
                "SELECT op.op_id, op.status, op.delivery_intent, si.type "
                "FROM shop_purchase_operations op "
                "LEFT JOIN shop_items si ON si.id = op.item_id AND si.guild_id = op.guild_id "
                "WHERE op.guild_id=? AND op.user_id=? "
                "AND op.status = 'delivering' "
                "AND COALESCE(op.refunded, 0) = 0",
                (guild_id, user_id),
            )
            open_ops = await cur.fetchall()
            for stuck_op_id, _st, raw_intent, si_type in open_ops:
                is_role_op = si_type in ("role", "temp_role", "color")
                if not is_role_op and raw_intent:
                    try:
                        parsed = json.loads(raw_intent) or {}
                        is_role_op = parsed.get("kind") == "discord_role"
                    except (TypeError, ValueError, AttributeError):
                        pass
                if is_role_op:
                    return (
                        f"Another role purchase (`{stuck_op_id}`) is still "
                        f"being delivered. Nothing was charged — please wait "
                        f"a moment and try again."
                    )
        except Exception as exc:
            if "no such table" not in str(exc).lower():
                return (
                    "Could not verify in-flight role purchases right now. "
                    "Nothing was charged — please try again."
                )

        try:
            cur = await db.execute(
                "SELECT reward_type, payload FROM pending_rewards "
                "WHERE guild_id=? AND user_id=? "
                "AND status = 'delivering' "
                "AND reward_type IN ('role', 'temp_role', 'level_claim')",
                (guild_id, user_id),
            )
            for pr_type, raw_pr_payload in await cur.fetchall():
                has_role = pr_type in ("role", "temp_role")
                if not has_role and raw_pr_payload:
                    try:
                        parsed_pr = json.loads(raw_pr_payload) or {}
                        has_role = bool(parsed_pr.get("role_id"))
                    except (TypeError, ValueError, AttributeError):
                        has_role = False
                if has_role:
                    return (
                        "A role reward is currently being delivered to your account. "
                        "Nothing was charged — please wait a moment and try again."
                    )
        except Exception as exc:
            if "no such table" not in str(exc).lower():
                return (
                    "Could not verify pending role rewards right now. "
                    "Nothing was charged — please try again."
                )

    from utils.equip_engine import (
        _MemberRoleView,
        get_equipped,
        observed_role_state,
        reconcile_legacy_slot_observation,
    )
    try:
        current = await get_equipped(guild_id, user_id)
    except Exception:
        return (
            "Could not read your currently equipped role right now. "
            "Nothing was charged — please try again."
        )
    if not current:
        return None
    try:
        old_role_id = int(current["role_id"])
    except (KeyError, TypeError, ValueError):
        return (
            "Your current equipped role slot has invalid metadata. "
            "Nothing was charged — ask an admin to inspect it."
        )
    if old_role_id == int(role_id):
        return None

    state = observed_role_state(current)
    if state is None and (
        current.get("role_added") is None
        and current.get("role_added_role_id") is None
    ):
        state = await reconcile_legacy_slot_observation(guild_id, user_id, current)
    if state is not None:
        return None

    guild = interaction.guild
    if guild is None:
        return (
            "Could not verify your current roles with Discord. "
            "Nothing was charged — please try again."
        )
    old_role = guild.get_role(old_role_id)
    if old_role is None:
        return None

    fetch = getattr(guild, "fetch_member", None)
    if not callable(fetch):
        return (
            "Could not verify your current roles with Discord. "
            "Nothing was charged — please try again."
        )
    try:
        verified_member = await fetch(user_id)
    except Exception:
        return (
            "Could not verify your current roles with Discord. "
            "Nothing was charged — please try again."
        )
    if verified_member is None:
        return (
            "Could not verify your current roles with Discord. "
            "Nothing was charged — please try again."
        )
    if old_role not in (getattr(verified_member, "roles", None) or ()):
        return None

    if current.get("role_added") is None and current.get("role_added_role_id") is None:
        from utils.timed_ownership import non_slot_role_entitlement
        try:
            entitled = await non_slot_role_entitlement(
                guild_id, user_id, old_role_id,
                bot=interaction.client,
                member=_MemberRoleView(verified_member, old_role, worn=False),
            )
        except Exception:
            entitled = None
        if entitled:
            return None

    return (
        f"Your currently equipped role (<@&{old_role_id}>) has an unresolved "
        f"ownership state, so it cannot be swapped out automatically. "
        f"Nothing was charged and no timer was started — ask an admin to "
        f"remove the role by hand, then run Unequip in `/inventory`."
    )


async def _process_purchase(interaction: discord.Interaction,
                            item_id: int, *, confirmed: bool = False,
                            expected_terms: tuple | None = None):
    guild_id = interaction.guild.id
    user_id  = interaction.user.id

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("""
            SELECT i.id, i.name, i.price, i.type, i.role_id,
                   i.duration_hours, i.required_level,
                   i.required_role_id, i.enabled,
                   i.price_diamonds,
                   i.xp_boost_multiplier, i.prestige_tier, i.option_of_id,
                   parent.id AS parent_id, parent.enabled AS parent_enabled,
                   parent.option_of_id AS parent_option_of_id
            FROM shop_items i
            LEFT JOIN shop_items parent
              ON parent.id = i.option_of_id AND parent.guild_id = i.guild_id
            WHERE i.id = ? AND i.guild_id = ? AND i.enabled = 1
        """, (item_id, guild_id))
        item = await cursor.fetchone()

    if not item:
        await interaction.response.send_message(
            "Item not found or disabled.", ephemeral=True)
        return

    (iid, name, price, itype, role_id, duration_hours,
     req_level, req_role_id, enabled,
     price_diamonds, xp_boost_multiplier, prestige_tier, option_of_id,
     parent_id, parent_enabled, parent_option_of_id) = item

    if option_of_id is not None and (
            parent_id is None or not parent_enabled or parent_option_of_id is not None):
        await interaction.response.send_message(
            "This option is no longer available.", ephemeral=True)
        return

    current_terms = _purchase_terms({
        "name": name, "price": price, "price_diamonds": price_diamonds,
        "type": itype, "prestige_tier": prestige_tier,
        "option_of_id": option_of_id, "role_id": role_id,
        "duration_hours": duration_hours, "required_level": req_level,
        "required_role_id": req_role_id,
        "xp_boost_multiplier": xp_boost_multiplier,
    })
    if expected_terms is not None and current_terms != expected_terms:
        await interaction.response.send_message(
            "The price or purchase details changed. Nothing was charged. "
            "Click the Shop purchase again to review the current price and confirm it.",
            ephemeral=True)
        return

    # ── Prestige VI: Booster-only shop tier ────────────────────
    # Never written to levels.prestige; activation lives in
    # prestige_vi_activations and is only effective while boosting.
    # Server-side gate: the disabled button for non-boosters is UX,
    # this check is the actual enforcement.
    if itype == "prestige" and prestige_tier == 6:
        from utils.prestige import (
            activate_booster_prestige, PrestigeError, tier_label,
            sync_prestige_roles, is_booster,
        )
        if not is_booster(interaction.user):
            await interaction.response.send_message(
                "Prestige VI is a Booster-only tier.", ephemeral=True)
            return
        try:
            result = await activate_booster_prestige(
                guild_id, user_id, price,
                item_name=name, item_id=iid,
                display_name=interaction.user.display_name,
                bot=interaction.client,
            )
        except PrestigeError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        try:
            await sync_prestige_roles(
                interaction.client, interaction.guild, interaction.user)
        except Exception as e:
            print(f"[SHOP] Prestige VI role sync failed: {e}")
        embed = discord.Embed(
            title="⭐ Prestige VI Active",
            description=(
                f"{interaction.user.mention} activated **Prestige "
                f"{tier_label(6)}** for **Free** (Booster). No Coins were changed."),
            color=0xFFD700)
        embed.add_field(
            name="While boosting",
            value="Prestige VI stays active as long as your Server "
                  "Boost lasts; when it ends you return to your "
                  "permanent Prestige and VI activation is removed. "
                  "After re-boosting, activate again for Free.",
            inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)
        return


    if itype == "prestige":
        from utils.shop_validation import integer, ShopValidationError
        try:
            req_level = integer(req_level if req_level is not None else 0, "Required level")
            if req_role_id not in (None, "", 0):
                req_role_id = integer(req_role_id, "Required role", minimum=1)
        except ShopValidationError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

    # Phase 5 / Economy v2: an item is diamond-priced when
    # price_diamonds is set (nullable column — see database.py
    # migration). Coins-priced items are untouched, same as before.
    pay_currency = "diamonds" if price_diamonds else "balance"
    pay_amount   = price_diamonds if price_diamonds else price

    if req_level and req_level > 0:
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT level FROM levels
                WHERE guild_id = ? AND user_id = ?
            """, (guild_id, user_id))
            row = await cursor.fetchone()
        user_level = row[0] if row else 0
        if user_level < req_level:
            await interaction.response.send_message(
                f"You need Level {req_level} to buy this.",
                ephemeral=True)
            return

    if req_role_id:
        req_role = interaction.guild.get_role(int(req_role_id))
        if req_role and req_role not in interaction.user.roles:
            await interaction.response.send_message(
                f"You need {req_role.mention} to buy this.",
                ephemeral=True)
            return

    # Wallet pass: a potion carries the SAME effect parameters an
    # xp_boost item does (multiplier + duration) — the difference is
    # only that the effect is stored in inventory and fired on use
    # instead of at purchase. Validated up front with the same
    # strictness, and for the same reason: an unusable potion sitting
    # in someone's bag is worse than a refused purchase, because the
    # member only discovers it's broken after they've paid.
    if itype == "potion":
        if not xp_boost_multiplier or xp_boost_multiplier <= 1.0:
            await interaction.response.send_message(
                "This potion isn't configured correctly "
                "(missing or invalid effect multiplier). Ask an admin to fix it.",
                ephemeral=True)
            return
        if not duration_hours or duration_hours <= 0:
            await interaction.response.send_message(
                "This potion isn't configured correctly "
                "(missing effect duration). Ask an admin to fix it.",
                ephemeral=True)
            return

    # Phase 5 / Leveling expansion: an xp_boost item must have both a
    # multiplier and a duration configured — without both there's
    # nothing meaningful to grant. Checked before any balance/stock
    # is touched, same as the level/role gates above.
    if itype == "xp_boost":
        if not xp_boost_multiplier or xp_boost_multiplier <= 1.0:
            await interaction.response.send_message(
                "This XP boost item isn't configured correctly "
                "(missing or invalid multiplier). Ask an admin to fix it.",
                ephemeral=True)
            return
        if not duration_hours or duration_hours <= 0:
            await interaction.response.send_message(
                "This XP boost item isn't configured correctly "
                "(missing duration). Ask an admin to fix it.",
                ephemeral=True)
            return

    # ── Finalized Prestige purchase (I–V) ──────────────────────────
    # Prestige is not an inventory item and is never delivered through the
    # reward engine. The shop item's coin `price` is the MINIMUM balance
    # required; purchasing sets the Coins balance to 0 and never touches
    # Level/XP/Diamonds. Sequential + no-rebuy enforcement lives on the
    # backend in utils/prestige.purchase_prestige().
    if itype == "prestige":
        if price_diamonds:
            # Only reached on a misconfigured item, so the config read
            # stays on this error path instead of costing every purchase.
            cur_cfg = await get_currency_config(guild_id)
            await interaction.response.send_message(
                f"Prestige is purchased with {cur_cfg['coins']['name']}; "
                f"this item can't have a {cur_cfg['diamonds']['name']} "
                f"price. Ask an admin to fix it.",
                ephemeral=True)
            return
        from utils.shop_validation import prestige_terms, ShopValidationError
        try:
            price, prestige_tier = prestige_terms(price, prestige_tier, price_diamonds)
        except ShopValidationError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        # I-V reset Coins, so the member must confirm first. Nothing is
        # written until the Confirm button; the backend still enforces
        # sequence/no-rebuy/balance when it runs. A Design-level confirmation
        # already supplied that consent (including the reset warning), so do not
        # ask a second time; legacy direct purchases keep PrestigeConfirmView.
        if confirmed:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
            await _complete_prestige_purchase(
                interaction, guild_id=guild_id, user_id=user_id,
                item_id=iid, item_name=name, tier=int(prestige_tier), price=price)
            return
        from utils.prestige import tier_label
        cur = await get_currency_config(guild_id)
        cc = cur["coins"]
        async with aiosqlite.connect(DB_PATH) as db:
            row = await (await db.execute(
                "SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
                (guild_id, user_id))).fetchone()
        balance = int(row[0]) if row and row[0] else 0
        roman = tier_label(int(prestige_tier))
        coin = f"{cc['emoji']} **{cc['name']}**"
        dia = f"{cur['diamonds']['emoji']} {cur['diamonds']['name']}"
        warning = discord.Embed(
            title=f"<a:warning:1576409585596760177> Confirm Prestige {roman} — تأكيد برستيج {roman}",
            description=(
                f"**EN:** This purchase will reset your {coin} to **0**.\n"
                f"Balance: **{balance:,}**\n\n"
                f"**AR:** سيؤدي شراء **برستيج {roman}** إلى تصفير {coin} إلى **0**.\n"
                f"رصيدك: **{balance:,}**."),
            color=0xE67E22)
        warning.add_field(
            name="Not affected | غير المتأثر",
            value=(
                f"EN: Level, XP, {dia}, Streak and daily claims are unchanged.\n"
                f"AR: المستوى، نقاط الخبرة، {dia}، التتابع والمطالبات اليومية تبقى كما هي."),
            inline=False)
        warning.set_footer(
            text="Cannot be undone · Confirm within 60 seconds | "
                 "لا يمكن التراجع · أكد خلال 60 ثانية")
        view = PrestigeConfirmView(user_id, guild_id, iid, name, int(prestige_tier), price)
        await interaction.response.send_message(
            embed=warning, ephemeral=True, view=view)
        try:
            view.message = await interaction.original_response()
        except Exception:
            pass
        return

    # ── Non-Prestige purchase: defer before slow DB/network work to avoid 3s deadline
    if not interaction.response.is_done():
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            pass

    async def _shop_reply(*args, **kwargs):
        try:
            if interaction.response.is_done():
                await interaction.followup.send(*args, **kwargs)
            else:
                await interaction.response.send_message(*args, **kwargs)
        except Exception as e:
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(*args, **kwargs)
                else:
                    await interaction.response.send_message(*args, **kwargs)
            except Exception:
                print(f"[SHOP] reply failed: {e}")

    async with aiosqlite.connect(DB_PATH) as db:
        stock_row = await (await db.execute(
            "SELECT max_stock,current_stock FROM shop_items WHERE id=? AND guild_id=?",
            (iid, guild_id))).fetchone()
    if stock_row is None:
        await _shop_reply("Item not found.", ephemeral=True)
        return
    max_stock, curr_stock = stock_row
    # Price validation, unchanged in what it refuses: a NULL/negative/
    # non-integer charge is still a misconfigured listing, never a free one.
    # Free is detected explicitly as pay_amount == 0 (never `<= 0`, never
    # truthiness) and is the ONLY difference in what follows: no balance is
    # read or written for it.
    if pay_amount is None or not isinstance(pay_amount, int) or pay_amount < 0:
        await _shop_reply("Paid Shop items require a positive price.", ephemeral=True)
        return
    free = pay_amount == 0

    if itype in ("role", "temp_role", "color"):
        if not role_id:
            await _shop_reply(
                "This listing has no role configured.", ephemeral=True)
            return
        block_reason = await _check_role_purchase_block(
            interaction, int(guild_id), int(user_id), int(role_id))
        if block_reason:
            await _shop_reply(block_reason, ephemeral=True)
            return
    elif itype in ("custom", "shop_custom", "item") and role_id not in (None, "", 0):
        linked_rid = int(role_id)
        guild_obj = interaction.guild
        if guild_obj is None and getattr(interaction, "client", None) is not None:
            guild_obj = interaction.client.get_guild(int(guild_id))
        if guild_obj is None:
            await _shop_reply(
                "Could not verify this item's role on the server right now. "
                "Nothing was charged — please try again.",
                ephemeral=True,
            )
            return
        from utils.timed_ownership import _resolve_guild_role
        from utils.permissions import check_bot_role_position
        role_obj, role_deleted, role_lookup_err = await _resolve_guild_role(
            guild_obj, linked_rid,
        )
        if role_lookup_err is not None:
            await _shop_reply(
                "Could not verify this item's role with Discord right now. "
                "Nothing was charged — please try again.",
                ephemeral=True,
            )
            return
        if role_deleted or role_obj is None:
            await _shop_reply(
                f"**{name}**'s linked role no longer exists or cannot be "
                f"verified on this server. Nothing was charged — ask an admin "
                f"to check its setup.",
                ephemeral=True,
            )
            return
        can_assign, warning = check_bot_role_position(guild_obj, role_obj)
        if not can_assign:
            await _shop_reply(warning, ephemeral=True)
            return

    # ── Purchase saga ───────────────────────────────────────────────────
    # What used to happen: stock was claimed, money was deducted and a
    # purchase_history row was written BEFORE delivery, every delivery failure
    # was swallowed with print(), and the success embed was sent regardless. A
    # member could be charged for a product they never received and be told the
    # purchase succeeded.
    #
    # Now every purchase is an explicit operation with a journal row written
    # BEFORE anything moves, and the success message is gated on delivery:
    #
    #   pending ──► delivering ──► delivered   (delivery succeeded, history written)
    #                   │
    #                   ├──────► failed ──► refunded  (known failure: money + stock once)
    #                   └──────► uncertain            (outcome unknown: keep state, review)
    #
    # `pending -> delivering` is ONE transaction with the stock reservation and
    # the charge, so a refund can never race a live delivery. A `delivering` row
    # whose worker died is parked as `uncertain` by the reconciler - never
    # refunded because it is old.
    #
    # The ordering constraint that cannot be swapped: delivery must not happen
    # before the charge, or a failed payment would hand out free goods. So the
    # fix is compensation, not reordering.
    op_id = await open_purchase(
        guild_id, user_id, item_id=iid, item_name=name,
        currency=pay_currency, amount=0 if free else pay_amount)

    # The journal row already exists. One write transaction claims the
    # operation, reserves stock, charges (unless free), and records delivery
    # ownership. Other processes must not refund a delivering operation.
    stock_ok = False
    commit_started = False
    rollback_confirmed = False
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await db.execute(
                    "SELECT status, stock_reserved, charged, refunded, stock_returned, "
                    "delivery_rollback FROM shop_purchase_operations WHERE op_id=?", (op_id,))
                state = await cursor.fetchone()
                if not state or state != (PURCHASE_PENDING, 0, 0, 0, 0, None):
                    await db.rollback()
                    await _shop_reply(
                        f"Purchase needs a check; reference: `{op_id}`.", ephemeral=True)
                    return
                stock_ok = await safe_decrement_stock(iid, db=db)
                if not stock_ok:
                    await db.rollback()
                    rollback_confirmed = True
                else:
                    if not await update_purchase(op_id, stock_reserved=1, db=db):
                        raise RuntimeError("Could not record stock reservation")
                    if not free:
                        # safe_deduct permits a missing legacy ledger table.
                        # Shop payments require the ledger in the same tx.
                        await db.execute("SELECT id FROM transaction_ledger LIMIT 0")
                        await safe_deduct(
                            guild_id, user_id, pay_amount, currency=pay_currency,
                            reason=f"Shop purchase: {name}", source="shop", db=db)
                        if not await update_purchase(op_id, charged=1, db=db):
                            raise RuntimeError("Could not record charge")
                    # From here on every good this delivery creates carries
                    # `op_id`; recorded in the same transaction as the claim.
                    if not await mark_provenance_tracked(op_id, db=db):
                        raise RuntimeError("Could not record delivery protocol")
                    if not await claim_purchase_transition(
                            op_id, from_statuses=(PURCHASE_PENDING,),
                            to_status=PURCHASE_DELIVERING,
                            require_uncompensated=True, db=db):
                        raise RuntimeError("Purchase lost delivery ownership")
                    commit_started = True
                    await db.commit()
            except Exception:
                try:
                    await db.rollback()
                    rollback_confirmed = not commit_started
                except Exception:
                    pass
                raise
    except InsufficientBalance:
        if not rollback_confirmed:
            raise
        await claim_purchase_transition(
            op_id, from_statuses=(PURCHASE_PENDING,),
            to_status=PURCHASE_FAILED, detail="insufficient balance")
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                f"SELECT {pay_currency} FROM economy WHERE guild_id=? AND user_id=?",
                (guild_id, user_id))
            row = await cursor.fetchone()
        bal = row[0] if row else 0
        cur = await get_currency_config(guild_id)
        cinfo = for_currency(cur, pay_currency)
        await _shop_reply(
            f"You need {pay_amount:,} {cinfo['emoji']} but only have {bal:,}.",
            ephemeral=True)
        return
    except Exception as exc:
        if rollback_confirmed:
            await claim_purchase_transition(
                op_id, from_statuses=(PURCHASE_PENDING,),
                to_status=PURCHASE_FAILED, detail=f"payment error: {exc}")
        else:
            # A commit error can be raised after the commit. Read the durable
            # journal on a fresh connection; never retry or begin delivery.
            # A committed delivering row stays quarantined. If still pending,
            # move it to uncertain so no new payment/delivery can begin.
            try:
                async with aiosqlite.connect(DB_PATH) as check:
                    await check.execute("BEGIN IMMEDIATE")
                    row = await (await check.execute(
                        "SELECT status, stock_reserved, charged, refunded, stock_returned "
                        "FROM shop_purchase_operations WHERE op_id=?", (op_id,))).fetchone()
                    await (await check.execute(
                        "SELECT current_stock FROM shop_items WHERE id=?", (iid,))).fetchone()
                    await (await check.execute(
                        f"SELECT {pay_currency} FROM economy WHERE guild_id=? AND user_id=?",
                        (guild_id, user_id))).fetchone()
                    if row and row[0] == PURCHASE_PENDING:
                        await claim_purchase_transition(
                            op_id, from_statuses=(PURCHASE_PENDING,),
                            to_status=PURCHASE_UNCERTAIN,
                            detail="payment commit outcome needs review", db=check)
                    await check.commit()
            except Exception as check_exc:
                print(f"[SHOP] Could not inspect uncertain payment {op_id}: {check_exc}")
        raise

    if not stock_ok:
        await claim_purchase_transition(
            op_id, from_statuses=(PURCHASE_PENDING,),
            to_status=PURCHASE_FAILED, detail="out of stock")
        await _shop_reply("This item is out of stock.", ephemeral=True)
        return

    # `color` is a Shop CATEGORY, not a reward type: internally a permanent
    # Colour is the existing `role` grant and a timed Colour is a timed role
    # holding. Nothing new is introduced on the delivery side, so every role
    # path (equip, entitlement checks, boost/prestige role guards) keeps
    # working unchanged.
    if itype == "color":
        internal_type = "temp_role" if duration_hours else "role"
        category = CATEGORY_COLOR
    else:
        internal_type = itype
        category = None

    delivery = await _deliver_purchase(
        interaction, guild_id=guild_id, user_id=user_id,
        itype=internal_type, listing_type=itype, name=name,
        role_id=role_id, duration_hours=duration_hours,
        multiplier=xp_boost_multiplier,
        category=category, product_id=iid, source="shop", op_id=str(op_id))

    if not delivery["success"]:
        await _compensate_failed_purchase(
            interaction, op_id=op_id, delivery=delivery, name=name,
            pay_amount=pay_amount, pay_currency=pay_currency, free=free)
        return

    # Receipt LAST: purchase_history now records finalized purchases only, and
    # the receipt insert + `pending -> delivered` transition execute atomically
    # inside one `BEGIN IMMEDIATE` transaction guarded by `refunded=0 AND
    # stock_returned=0`. If the operation left `pending` while delivery was in
    # flight (for example, parked as `uncertain` and refunded by an operator),
    # the transaction rolls back so no receipt row is persisted and `status` is
    # never overwritten into `delivered`.
    snap = snapshot_user(interaction.user)
    finalized = False
    history_id = None
    was_compensated = False
    persisted_descriptor = False
    late_rollback_spec = {
        "op_id": str(op_id),
        "guild_id": int(guild_id),
        "user_id": int(user_id),
        "item_id": int(item_id) if item_id is not None else None,
        "item_name": str(delivery.get("item_name") or name),
        "internal_type": str(internal_type),
        "category": str(category) if category is not None else None,
        "role_id": int(role_id) if role_id is not None else None,
        "entry_key": str(delivery["entry_key"]) if delivery.get("entry_key") else None,
        "role_added": bool(
            delivery.get("role_added", internal_type in ("role", "temp_role"))
        ),
        "prior_inventory": (
            list(delivery["prior_inventory"])
            if delivery.get("prior_inventory") is not None else None
        ),
        "delivered_inventory": (
            list(delivery["delivered_inventory"])
            if delivery.get("delivered_inventory") is not None else None
        ),
        "boost_id": delivery.get("boost_id"),
        "boost_expires_at": delivery.get("boost_expires_at"),
        "boost_source": delivery.get("boost_source"),
        "inventory_rolled_back": False,
        "equip_reconciled": False,
        "role_reconciled": False,
        "retry_entry_key": None,
    }
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            history_id = await _write_purchase_history(
                guild_id, user_id, snap["display_name"], iid, name,
                pay_amount, delivery.get("expires_at"), pay_currency,
                db=db)

            finalized = await claim_purchase_transition(
                op_id,
                from_statuses=(PURCHASE_DELIVERING,),
                to_status=PURCHASE_DELIVERED,
                detail=delivery.get("detail") or None,
                history_id=history_id,
                require_uncompensated=True,
                db=db,
            )
            if finalized:
                await db.commit()
            else:
                await db.execute("ROLLBACK")
                try:
                    from utils.timed_ownership import (
                        PURCHASE_REFUNDED,
                        record_pending_delivery_rollback,
                    )
                    cur = await db.execute(
                        "SELECT status, refunded, stock_returned "
                        "FROM shop_purchase_operations WHERE op_id=?",
                        (op_id,),
                    )
                    op_state = await cur.fetchone()
                    was_compensated = bool(
                        op_state and (
                            op_state[0] in (PURCHASE_REFUNDED, PURCHASE_FAILED)
                            or op_state[1]
                            or op_state[2]
                        )
                    )
                    if was_compensated:
                        staged_ok = await record_pending_delivery_rollback(
                            op_id,
                            late_rollback_spec,
                            bot=interaction.client,
                            db=db,
                        )
                        if staged_ok:
                            await db.commit()
                            persisted_descriptor = True
                        else:
                            await db.execute("ROLLBACK")
                except Exception as stage_exc:
                    persisted_descriptor = False
                    print(
                        f"[SHOP] Pre-compensation descriptor write failed "
                        f"for op_id={op_id}: {stage_exc}"
                    )
                    try:
                        await db.execute("ROLLBACK")
                    except Exception:
                        pass
        except Exception:
            try:
                await db.execute("ROLLBACK")
            except Exception:
                pass
            raise

    if not finalized:
        comp_res = {
            "complete": True,
            "durable_persisted": persisted_descriptor,
            "error": None,
        }
        try:
            from utils.timed_ownership import (
                PURCHASE_REFUNDED,
                compensate_late_delivery,
                get_purchase,
                record_pending_delivery_rollback,
            )
            if not was_compensated:
                cur_op = await get_purchase(op_id)
                was_compensated = bool(
                    cur_op and (
                        cur_op.get("status") in (PURCHASE_REFUNDED, PURCHASE_FAILED)
                        or cur_op.get("refunded")
                        or cur_op.get("stock_returned")
                    )
                )
            if was_compensated:
                if not persisted_descriptor:
                    persisted_descriptor = bool(
                        await record_pending_delivery_rollback(
                            op_id, late_rollback_spec, bot=interaction.client
                        )
                    )
                comp_res = await compensate_late_delivery(
                    op_id,
                    late_rollback_spec,
                    bot=interaction.client,
                    interaction=interaction,
                )
        except Exception as cleanup_exc:
            comp_res = {
                "complete": False,
                "durable_persisted": persisted_descriptor,
                "error": str(cleanup_exc),
            }
            print(f"[SHOP] Late delivery cleanup failed for {op_id}: {cleanup_exc}")
        embed = discord.Embed(
            title="⚠️ Purchase needs a check",
            description=(
                f"The purchase for **{name}** could not be finalized because "
                f"operation `{op_id}` was already updated or refunded while "
                f"delivery was in progress."
            ),
            color=0xFAA61A,
        )
        if was_compensated and not comp_res.get("complete", False):
            if comp_res.get("durable_persisted", False):
                embed.add_field(
                    name="Rollback pending reconciliation",
                    value=(
                        f"Late-delivery rollback for `{op_id}` did not complete "
                        f"immediately and has been queued for automatic reconciliation."
                    ),
                    inline=False,
                )
            else:
                print(
                    f"[SHOP] ERROR: Late-delivery rollback incomplete and durable "
                    f"recovery state could not be saved for op_id={op_id}: "
                    f"{comp_res.get('error')}"
                )
                embed.add_field(
                    name="Manual recovery required",
                    value=(
                        f"Late-delivery rollback for operation `{op_id}` did not "
                        f"complete and durable recovery state could not be saved "
                        f"to the database. Automatic recovery after a restart is "
                        f"not guaranteed; please contact staff with operation ID "
                        f"`{op_id}` to inspect and reconcile the remaining delivery state."
                    ),
                    inline=False,
                )
        await _shop_reply(embed=embed, ephemeral=True)
        return

    cur = await get_currency_config(guild_id)
    cinfo = for_currency(cur, pay_currency)
    # Zero reads as Free, never as "0 Coins". Paid wording is unchanged.
    price_line = ("**Free**" if free
                  else f"**{pay_amount:,}** {cinfo['emoji']} {cinfo['name']}")
    embed = discord.Embed(
        title=f"{CHECK_EMOJI} Purchase successful",
        description=f"You bought **{name}** for {price_line}.",
        color=0x57F287)
    if itype == "xp_boost" and delivery.get("boost_expires_at"):
        embed.add_field(
            name="⚡ XP boost active",
            value=f"{xp_boost_multiplier:g}× XP for the next {duration_hours} hours")
    elif itype == "potion":
        # A potion's duration_hours describes its EFFECT once used,
        # not an expiry on the item itself.
        embed.add_field(
            name="🧪 Added to your bag",
            value=(f"Activate it from `/wallet` → Inventory → Potions "
                   f"to get **{xp_boost_multiplier:g}× XP for "
                   f"{duration_hours}h**."))
    elif itype == "title":
        embed.add_field(
            name="🏷️ Title unlocked",
            value="Equip it from `/wallet` → Inventory → Titles.")
    else:
        if itype == "custom" and role_id:
            embed.add_field(
                name="🎭 Role-linked item",
                value="Open `/inventory` → **Items** to manually equip or unequip its role.",
                inline=False,
            )
        if delivery.get("expires_at"):
            # The countdown is read back from the ownership record, so what the
            # buyer sees is exactly what the cleanup loop will act on.
            embed.add_field(
                name="⏳ Temporary ownership",
                value=(f"Remaining: **{format_remaining(delivery['expires_at'])}** "
                       f"(<t:{_expiry_epoch(delivery['expires_at'])}:R>). "
                       f"The duration starts at this delivery."))
        elif duration_hours:
            embed.set_footer(text=f"This role expires in {duration_hours} hours")
    if delivery.get("warning"):
        embed.add_field(name="Note", value=delivery["warning"], inline=False)
    await _shop_reply(embed=embed, ephemeral=True)


def _expiry_epoch(expires_at) -> int:
    """Discord relative-timestamp integer for a stored ISO expiry."""
    parsed = parse_time(expires_at)
    return int(parsed.timestamp()) if parsed else 0


async def _write_purchase_history(guild_id: int, user_id: int,
                                 display_name: str, item_id: int,
                                 item_name: str, price_paid: int,
                                 expires_at: str | None,
                                 currency: str | None, *,
                                 db: aiosqlite.Connection | None = None) -> int:
    """Insert the receipt row and return its id.

    A Free item records the normal receipt with a zero value, exactly as the
    Prestige VI activation does: price_paid = 0 with the same currency key a
    paid purchase of this listing would have used. No ledger row is written
    because no ledger movement occurred.

    When `db` is supplied, joins the caller's open transaction without
    committing so the receipt and the journal transition commit atomically.
    """
    sql = """
        INSERT INTO purchase_history
            (guild_id, user_id, user_display_name,
             item_id, item_name, price_paid, expires_at,
             currency_paid)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """
    params = (guild_id, user_id, display_name,
              item_id, item_name, price_paid, expires_at, currency)
    if db is not None:
        cursor = await db.execute(sql, params)
        return cursor.lastrowid
    async with aiosqlite.connect(DB_PATH) as conn:
        cursor = await conn.execute(sql, params)
        await conn.commit()
        return cursor.lastrowid


async def _deliver_purchase(interaction: discord.Interaction, **kwargs) -> dict:
    """Journal a Discord role grant BEFORE sending it, then deliver.

    A role request that times out, is cancelled, or loses its process may have
    been applied by Discord anyway. The write-ahead intent is what lets the
    refund guard and the reconciler treat that as unresolved instead of absent.
    Only a delivery that reports a CERTAIN failure marks the intent absent.
    """
    itype = kwargs.get("itype")
    role_id = kwargs.get("role_id")
    op_id = kwargs.get("op_id")
    wrote = False
    if itype in ("role", "temp_role") and role_id and op_id:
        present_before = None
        try:
            guild = interaction.guild
            member = guild.get_member(int(kwargs["user_id"])) if guild else None
            role = guild.get_role(int(role_id)) if guild else None
            if member is not None and role is not None:
                present_before = role in member.roles
        except Exception:
            present_before = None
        try:
            outcome = await begin_delivery_intent(
                str(op_id), kind=INTENT_KIND_DISCORD_ROLE,
                guild_id=int(kwargs["guild_id"]), user_id=int(kwargs["user_id"]),
                role_id=int(role_id), role_present_before=present_before)
        except Exception as exc:
            # Nothing was sent to Discord: a certain, compensable failure.
            return {"success": False, "expires_at": None, "warning": None,
                    "detail": None, "boost_expires_at": None, "uncertain": False,
                    "entry_key": None,
                    "error": f"Could not journal the role grant: {exc}"}
        if outcome == "refused":
            return {"success": False, "expires_at": None, "warning": None,
                    "detail": None, "boost_expires_at": None, "uncertain": False,
                    "entry_key": None,
                    "error": "Purchase is no longer deliverable."}
        wrote = outcome == "written"
    result = await _deliver_purchase_effects(interaction, **kwargs)
    if wrote:
        # Best effort: if this write is lost the intent stays `started`, which
        # only ever makes a later refund more conservative.
        try:
            if result.get("success"):
                await settle_delivery_intent(str(op_id), INTENT_RECORDED)
            elif not result.get("uncertain"):
                await settle_delivery_intent(
                    str(op_id), INTENT_ABSENT, note="certain delivery failure")
        except Exception as exc:
            print(f"[SHOP] Could not settle delivery intent for {op_id}: {exc}")
    return result


async def _deliver_purchase_effects(interaction: discord.Interaction, *,
                            guild_id: int, user_id: int,
                            itype: str, listing_type: str, name: str,
                            role_id=None, duration_hours=None,
                            multiplier=None, category: str | None = None,
                            product_id: int | None = None,
                            source: str = "shop",
                            op_id: str | None = None) -> dict:
    """Deliver one purchased product; returns a result dict, never raises.

    Every branch reports success explicitly. There is no "unknown type"
    fall-through: a listing whose type cannot be delivered fails, is
    compensated, and never produces a success message.

    `duration_hours` selects timed ownership for the branches that support it
    (Colors, Items). Potion/Title/xp_boost keep their dedicated semantics — a
    potion's duration is its effect once activated, a title has no expiry and
    an XP boost is applied immediately.

    `op_id` is passed to the timed-holding grants so each holding records the
    purchase operation that created it. Without that, a late-delivery rollback
    could only compare the holding's member, and one member's second purchase
    of the same product is indistinguishable from the first.
    """
    result = {"success": False, "expires_at": None, "warning": None,
              "detail": None, "boost_expires_at": None, "error": None,
              "uncertain": False, "entry_key": None}
    timed = bool(duration_hours)
    bot = interaction.client

    if itype in ("role", "temp_role"):
        if not role_id:
            result["error"] = "This listing has no role configured."
            return result
        if timed:
            from utils.timed_ownership import grant_timed_product
            granted = await grant_timed_product(
                bot, guild_id, user_id, item_name=name,
                duration_hours=duration_hours, item_type="temp_role",
                category=category, product_id=product_id,
                role_id=role_id, source=source, op_id=op_id,
                reason=f"Shop purchase: {name}")
            if not granted["success"]:
                result.update(error=granted.get("error"),
                              uncertain=granted.get("uncertain", False))
                if granted.get("uncertain"):
                    result["warning"] = (
                        "The role was applied but the ownership record could "
                        "not be saved; an admin should check this purchase.")
                return result
            result.update(success=True, expires_at=granted.get("expires_at"),
                          entry_key=granted.get("entry_key"),
                          role_added=bool(granted.get("role_added")),
                          detail=f"holding {granted.get('entry_key')}")
            if granted.get("equipped") is False:
                if op_id:
                    from utils.timed_ownership import delete_timed_holding
                    entry_key = granted.get("entry_key")
                    removed_holding = False
                    if entry_key:
                        try:
                            removed_holding = await delete_timed_holding(
                                entry_key, event_type=None,
                                guild_id=guild_id, user_id=user_id,
                            )
                        except Exception as del_exc:
                            print(f"[SHOP] Could not roll back unequipped timed "
                                  f"holding {entry_key} for op {op_id}: {del_exc}")
                            removed_holding = False
                        if removed_holding:
                            try:
                                hid = int(str(entry_key).split(":", 1)[1])
                                async with aiosqlite.connect(DB_PATH) as clean_db:
                                    await clean_db.execute(
                                        "DELETE FROM inventory_activity "
                                        "WHERE guild_id=? AND user_id=? AND event_key=?",
                                        (guild_id, user_id, f"timed-grant:{hid}"),
                                    )
                                    await clean_db.commit()
                            except Exception:
                                pass
                    uncertain_outcome = (
                        bool(granted.get("equip_uncertain"))
                        or bool(granted.get("role_added"))
                        or (bool(entry_key) and not removed_holding)
                    )
                    result.update(
                        success=False,
                        expires_at=None,
                        entry_key=None,
                        detail=None,
                        role_added=bool(granted.get("role_added")),
                        uncertain=uncertain_outcome,
                        error=(granted.get("equip_warning")
                               or "The timed role could not be equipped."),
                    )
                    if uncertain_outcome:
                        result["warning"] = (
                            granted.get("equip_warning")
                            or "The role swap outcome could not be confirmed; "
                               "an admin should check this purchase."
                        )
                    return result
                # Non-saga / direct helper call (op_id is None): preserve legacy contract.
                result["warning"] = granted.get("equip_warning") or (
                    "This item is in your inventory, but it could not be "
                    "equipped.")
            elif granted.get("equip_warning"):
                result["warning"] = granted["equip_warning"]
            if granted.get("equip_uncertain"):
                result["equip_uncertain"] = True
            return result

        from utils.reward_engine import give_reward
        extra: dict = {}
        if category:
            extra["category"] = category
        if product_id is not None:
            extra["product_id"] = int(product_id)
        granted = await give_reward(
            bot, guild_id, user_id, "role", role_id=role_id,
            reason=f"Shop purchase: {name}", source=source,
            item_name=name, metadata_extra=extra or None, op_id=str(op_id) if op_id else None)
        if not granted.get("success"):
            result.update(
                error=granted.get("error") or "Role delivery failed.",
                uncertain=bool(granted.get("uncertain", False)),
            )
            if granted.get("uncertain"):
                result["warning"] = (
                    "The role or ownership state could not be cleanly "
                    "rolled back; an admin should check this purchase.")
            return result
        result.update(
            success=True,
            entry_key=granted.get("entry_key"),
            item_name=granted.get("item_name") or name,
            role_added=bool(granted.get("role_added")),
            prior_inventory=granted.get("prior_inventory"),
            delivered_inventory=granted.get("delivered_inventory"),
            detail=(f"permanent role ({granted['entry_key']})"
                    if granted.get("entry_key") else "permanent role"),
        )
        if granted.get("equipped") is False:
            # PATCH 5 / E: delivered and owned, but not worn. The purchase
            # stands - the caller must NOT refund it - and the wording is the
            # PURCHASE one, never "granted as a reward".
            result["keep_unequipped"] = bool(granted.get("keep_unequipped"))
            result["warning"] = granted.get("warning") or (
                f"**{result['item_name']}** was purchased and is in your "
                f"inventory, but it could not be equipped. Open it from "
                f"`/inventory` to equip it.")
        return result

    if itype == "xp_boost":
        # Legacy path kept intact: existing listings still deliver the
        # immediate, non-inventory boost they always did. New listings cannot
        # be created with this type (see utils/shop_validation.py).
        from utils.xp_calculator import grant_xp_boost_details
        try:
            boost_grant = await grant_xp_boost_details(
                guild_id, user_id, multiplier, duration_hours, source=source,
                op_id=str(op_id) if op_id else None)
        except Exception as exc:
            result["error"] = f"XP boost grant failed: {exc}"
            return result
        boost_expires_at = (boost_grant or {}).get("expires_at")
        if not boost_expires_at:
            result["error"] = "XP boost grant failed."
            return result
        # The exact inserted row id, so the late-delivery rollback can remove
        # this purchase's boost instead of re-selecting by
        # (source, expires_at), which is not unique.
        boost_id = (boost_grant or {}).get("boost_id")
        if boost_id is None:
            # Fallback only, for a grant path that could not report
            # `lastrowid`: a hint, not a proven identity.
            try:
                async with aiosqlite.connect(DB_PATH) as db:
                    cursor = await db.execute(
                        "SELECT id FROM leveling_active_boosts "
                        "WHERE guild_id=? AND user_id=? AND expires_at=? AND source=? "
                        "AND origin_op_id=? "
                        "ORDER BY id DESC LIMIT 1",
                        (guild_id, user_id, boost_expires_at, source,
                         str(op_id) if op_id else None))
                    b_row = await cursor.fetchone()
                    if b_row:
                        boost_id = int(b_row[0])
            except Exception:
                boost_id = None
        result.update(
            success=True,
            boost_expires_at=boost_expires_at,
            boost_id=boost_id,
            # The row's `source` is a hint only: the durable link back to THIS
            # purchase is `leveling_active_boosts.origin_op_id`, written by the
            # grant above. A `level_claim` or `potion` boost that happens to
            # share the same expiry is never removed by a Shop rollback.
            boost_source=source,
        )
        return result

    if itype == "potion":
        # Delivered into inventory as a consumable rather than applied now.
        # The effect parameters ride along in the row's `metadata` JSON column,
        # so the potion stays usable even if the listing is edited or deleted.
        from utils.reward_engine import give_reward
        from utils.potion_engine import (
            POTION_ITEM_TYPE, EFFECT_XP_BOOST, build_metadata,
        )
        granted = await give_reward(
            bot, guild_id, user_id, "item",
            amount=1, item_name=name, item_type=POTION_ITEM_TYPE,
            item_metadata=build_metadata(
                EFFECT_XP_BOOST, multiplier, duration_hours),
            reason=f"Shop purchase: {name}", source=source,
            op_id=str(op_id) if op_id else None)
        if not granted.get("success"):
            result.update(
                error=granted.get("error") or "Potion delivery failed.",
                uncertain=bool(granted.get("uncertain", False)),
            )
            return result
        result.update(
            success=True,
            item_name=granted.get("item_name") or name,
            prior_inventory=granted.get("prior_inventory"),
            delivered_inventory=granted.get("delivered_inventory"),
        )
        return result

    if itype == "title":
        # A title is a cosmetic, DB-only label — no Discord role is created or
        # assigned (that is the whole point of the Title slot being independent
        # from the Role slot).
        from utils.reward_engine import give_reward
        from utils.title_engine import TITLE_ITEM_TYPE
        granted = await give_reward(
            bot, guild_id, user_id, "item",
            amount=1, item_name=name, item_type=TITLE_ITEM_TYPE,
            reason=f"Shop purchase: {name}", source=source,
            op_id=str(op_id) if op_id else None)
        if not granted.get("success"):
            result.update(
                error=granted.get("error") or "Title delivery failed.",
                uncertain=bool(granted.get("uncertain", False)),
            )
            return result
        result.update(
            success=True,
            item_name=granted.get("item_name") or name,
            prior_inventory=granted.get("prior_inventory"),
            delivered_inventory=granted.get("delivered_inventory"),
        )
        return result

    if itype in ("custom", "shop_custom", "item"):
        linked_role_id = int(role_id) if role_id not in (None, "", 0) else None
        if timed:
            from utils.timed_ownership import grant_timed_product
            granted = await grant_timed_product(
                bot, guild_id, user_id, item_name=name,
                duration_hours=duration_hours, item_type="shop_custom",
                category=category, product_id=product_id,
                role_id=linked_role_id, assign_role_now=False,
                source=source, op_id=op_id, reason=f"Shop purchase: {name}")
            if not granted["success"]:
                result.update(error=granted.get("error"),
                              role_added=False,
                              uncertain=granted.get("uncertain", False))
                return result
            result.update(success=True, expires_at=granted.get("expires_at"),
                          entry_key=granted.get("entry_key"),
                          role_added=False,
                          detail=f"holding {granted.get('entry_key')}")
            if granted.get("equipped") is False:
                result["warning"] = granted.get("equip_warning") or (
                    "This item is in your inventory, but it could not be "
                    "equipped.")
            elif granted.get("equip_warning"):
                result["warning"] = granted["equip_warning"]
            if granted.get("equip_uncertain"):
                result["equip_uncertain"] = True
            return result

        from utils.reward_engine import give_reward
        custom_meta = None
        if linked_role_id is not None:
            custom_meta = {"role_id": linked_role_id}
            if product_id is not None:
                custom_meta["product_id"] = int(product_id)
        granted = await give_reward(
            bot, guild_id, user_id, "item",
            amount=1, item_name=name, item_type="shop_custom",
            item_metadata=custom_meta,
            reason=f"Shop purchase: {name}", source=source,
            op_id=str(op_id) if op_id else None)
        if not granted.get("success"):
            result.update(
                error=granted.get("error") or "Item delivery failed.",
                role_added=False,
                uncertain=bool(granted.get("uncertain", False)),
            )
            return result
        result.update(
            success=True,
            item_name=granted.get("item_name") or name,
            role_added=False,
            prior_inventory=granted.get("prior_inventory"),
            delivered_inventory=granted.get("delivered_inventory"),
        )
        return result

    result["error"] = f"Unsupported listing type: {listing_type}"
    return result


async def _compensate_failed_purchase(interaction: discord.Interaction, *,
                                      op_id: str, delivery: dict, name: str,
                                      pay_amount: int, pay_currency: str,
                                      free: bool) -> None:
    """React to a failed delivery without ever lying to the buyer.

    Three outcomes, deliberately distinct:

    * certain failure        → journal `failed`, money and stock returned once,
                               buyer told the purchase did not go through.
    * uncertain outcome      → journal `uncertain`, nothing returned, buyer told
                               to contact an admin. Refunding here could hand
                               out a product for free.
    * compensation half-done → the journal keeps the outstanding flag and the
                               reconciliation loop finishes it (only for
                               `failed`/`refunded` operations; `uncertain`
                               operations require manual admin review).
    """
    reason = delivery.get("error") or "Delivery failed."

    async def _reply(*args, **kwargs):
        # The canonical executor defers before delivery. Once acknowledged,
        # the initial response is closed; compensation must use a followup.
        if interaction.response.is_done():
            await interaction.followup.send(*args, **kwargs)
        else:
            await interaction.response.send_message(*args, **kwargs)

    if delivery.get("uncertain"):
        await claim_purchase_transition(
            op_id,
            from_statuses=(PURCHASE_DELIVERING,),
            to_status=PURCHASE_UNCERTAIN,
            detail=reason,
            require_uncompensated=True,
        )
        embed = discord.Embed(
            title="⚠️ Purchase needs a check",
            description=(f"The payment for **{name}** went through, but the "
                         f"delivery could not be confirmed. Nothing else was "
                         f"charged. Please contact an admin with this "
                         f"reference: `{op_id}`."),
            color=0xFAA61A)
        await _reply(embed=embed, ephemeral=True)
        return

    from utils.timed_ownership import get_purchase, PURCHASE_REFUNDED
    outcome = {"refunded": False, "stock_returned": False, "complete": False,
               "error": None}
    op_status = PURCHASE_FAILED
    stock_ok = not free
    if await claim_purchase_transition(
            op_id, from_statuses=(PURCHASE_DELIVERING,),
            to_status=PURCHASE_FAILED, detail=reason):
        outcome = await refund_purchase(op_id)
        try:
            cur_op = await get_purchase(op_id)
        except Exception:
            cur_op = None
        if cur_op is not None:
            op_status = cur_op.get("status") or PURCHASE_FAILED
            stock_ok = bool(
                cur_op.get("stock_returned") or not cur_op.get("stock_reserved")
            )
        else:
            stock_ok = bool(outcome.get("complete") or outcome.get("stock_returned"))
    else:
        try:
            cur_op = await get_purchase(op_id)
        except Exception as exc:
            cur_op = None
            outcome["error"] = str(exc)
        if cur_op is not None:
            op_status = cur_op.get("status")
            refunded_ok = bool(cur_op.get("refunded") or not cur_op.get("charged"))
            stock_ok = bool(
                cur_op.get("stock_returned") or not cur_op.get("stock_reserved")
            )
            outcome = {
                "refunded": bool(cur_op.get("refunded")),
                "stock_returned": bool(cur_op.get("stock_returned")),
                "complete": (
                    refunded_ok and stock_ok
                    and op_status in (PURCHASE_FAILED, PURCHASE_REFUNDED)
                ),
                "error": None,
            }
        else:
            op_status = None
            stock_ok = False

    auto_retried = op_status in (PURCHASE_FAILED, PURCHASE_REFUNDED)

    if free:
        if outcome.get("complete") and stock_ok:
            # Nothing was charged and no stock reservation remains held.
            description = (f"**{name}** could not be delivered, so the purchase "
                           f"was cancelled. You were not charged.")
        else:
            description = (
                f"**{name}** could not be delivered. You were not charged, "
                f"but its stock reservation is still held (reference: `{op_id}`).")
    elif outcome.get("refunded"):
        description = (
            f"**{name}** could not be delivered, so the purchase was "
            f"cancelled and your {pay_amount:,} payment was returned.")
    else:
        description = (
            f"**{name}** could not be delivered, so the purchase was "
            f"cancelled. Your {pay_amount:,} payment has not been returned yet "
            f"(reference: `{op_id}`).")
    embed = discord.Embed(
        title="❌ Purchase not completed",
        description=description,
        color=0xED4245)
    embed.add_field(name="Reason", value=reason, inline=False)
    if free:
        if not (outcome.get("complete") and stock_ok):
            if auto_retried:
                embed.add_field(
                    name="Stock release pending",
                    value=("The reserved stock could not be released yet. It is "
                           "retried automatically; keep this reference if you "
                           f"need support: `{op_id}`"),
                    inline=False)
            else:
                embed.add_field(
                    name="Manual review required",
                    value=(f"This purchase is marked `{op_status or PURCHASE_UNCERTAIN}` "
                           "and requires manual admin review (it will not be "
                           "released automatically). Please contact an admin with "
                           f"reference: `{op_id}`"),
                    inline=False)
    elif not outcome.get("complete") or not outcome.get("refunded"):
        if auto_retried:
            embed.add_field(
                name="Refund pending",
                value=("Part of the refund could not be applied yet. It is retried "
                       "automatically; keep this reference if you need support: "
                       f"`{op_id}`"),
                inline=False)
        else:
            embed.add_field(
                name="Manual review required",
                value=(f"This purchase is marked `{op_status or PURCHASE_UNCERTAIN}` "
                       "and requires manual admin review (it will not be refunded "
                       "automatically). Please contact an admin with reference: "
                       f"`{op_id}`"),
                inline=False)
    await _reply(embed=embed, ephemeral=True)


# ─── /shop rendering ────────────────────────────────────────────────────
# Discord allows 5 buttons per row and 25 embed fields per message, so a shop
# with more products than one message can hold is shown in pages. Up to
# SHOP_BUTTON_LIMIT products keep the original one-button-per-product layout;
# beyond that a page carries a Select whose values are the same
# `shop_buy_<id>` handle the buttons use, so every purchase still goes through
# Shop.on_interaction -> process_purchase and nothing about buying changes.
SHOP_BUTTON_LIMIT = 5
SHOP_PAGE_SIZE = 10
SHOP_EMBED_BUDGET = 5000   # Discord caps one embed at 6000 characters in total

_SHOP_ITEMS_SQL = """
    SELECT id, name, description, price,
           type, duration_hours, featured,
           CASE WHEN type='prestige' AND prestige_tier=6 THEN 0 ELSE required_level END,
           CASE WHEN type='prestige' AND prestige_tier=6 THEN NULL ELSE max_stock END,
           CASE WHEN type='prestige' AND prestige_tier=6 THEN NULL ELSE current_stock END,
           price_diamonds, xp_boost_multiplier, prestige_tier
    FROM shop_items
    WHERE guild_id = ? AND enabled = 1
      AND option_of_id IS NULL
    ORDER BY featured DESC, price ASC
"""


def _shop_entry(row, cc: dict, cd: dict) -> dict:
    """One product's embed field and purchase-control data."""
    (iid, name, desc, price, itype, dur, featured, req_lvl, max_s, curr_s,
     price_diamonds, boost_mult, prestige_tier) = row
    vi = itype == "prestige" and prestige_tier == 6
    stock_info = ""
    if not vi and max_s:
        stock_info = (f" • {curr_s or 0}/{max_s} left"
                      if curr_s else " • **Out of stock**")
    if itype == "xp_boost" and boost_mult:
        dur_info = f" • {boost_mult:g}× XP for {dur}h" if dur else f" • {boost_mult:g}× XP"
    elif itype == "prestige" and prestige_tier:
        from utils.prestige import tier_label
        dur_info = f" • Prestige {tier_label(prestige_tier)}"
        if int(prestige_tier) == 6:
            dur_info += " • Booster only"
    else:
        dur_info = f" • {dur}h temp" if dur else ""
    lvl_info = f" • Req. Level {req_lvl}" if req_lvl else ""
    # Free = zero charge: no diamond price and an explicit coin price
    # of 0, plus Prestige VI by its own rule. Explicit comparison, not
    # truthiness, so nothing else can drift into looking free.
    free = vi or (not price_diamonds and price == 0)
    price_str = "Free" if free else (f"{price_diamonds:,} {cd['emoji']}" if price_diamonds
                 else f"{price:,} {cc['emoji']} {cc['name']}")
    return {
        "id": iid, "name": name, "vi": vi, "free": free, "price_str": price_str,
        "in_stock": vi or not max_s or bool(curr_s),
        # Discord rejects an embed field over these sizes.
        "field_name": f"{'⭐ ' if featured else ''}{name} — {price_str}"[:256],
        "field_value": (f"{desc or ''}{dur_info}{lvl_info}{stock_info}")[:1024] or "\u200b",
    }


def _shop_pages(entries: list, title: str = "") -> list:
    """Split products into pages that fit one Discord message each."""
    pages, current, used = [], [], len(title) + 40   # 40: footer + slack
    for entry in entries:
        cost = len(entry["field_name"]) + len(entry["field_value"])
        if current and (len(current) >= SHOP_PAGE_SIZE
                        or used + cost > SHOP_EMBED_BUDGET):
            pages.append(current)
            current, used = [], len(title) + 40
        current.append(entry)
        used += cost
    if current:
        pages.append(current)
    return pages


def _shop_button(entry: dict, user) -> discord.ui.Button:
    # Label only — the custom_id (the purchase handle) is untouched.
    if entry["vi"]:
        label = f"Activate {entry['name']} — Free"
    elif entry["free"]:
        label = f"Buy {entry['name']} — Free"
    else:
        label = f"Buy {entry['name']}"
    btn = discord.ui.Button(label=label, style=discord.ButtonStyle.green,
                            custom_id=f"shop_buy_{entry['id']}")
    if entry["vi"]:
        from utils.prestige import is_booster
        if not is_booster(user):
            btn.disabled = True
            btn.style = discord.ButtonStyle.gray
            btn.label = f"{entry['name']} — Booster only"
    return btn


class _ShopNavButton(discord.ui.Button):
    def __init__(self, label: str, target: int, disabled: bool):
        super().__init__(label=label, style=discord.ButtonStyle.secondary,
                         disabled=disabled)
        self.target = target

    async def callback(self, interaction: discord.Interaction):
        await _show_shop_page(interaction, self.target, edit=True)


async def _show_shop_page(interaction: discord.Interaction, page: int, *,
                          edit: bool = False):
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(_SHOP_ITEMS_SQL, (interaction.guild.id,))
        items = await cursor.fetchall()

    if not items:
        await interaction.response.send_message(
            "The shop is empty right now.", ephemeral=True)
        return

    cur = await get_currency_config(interaction.guild.id)
    cc, cd = cur["coins"], cur["diamonds"]
    entries = [_shop_entry(row, cc, cd) for row in items]
    title = f"🛒 {interaction.guild.name} Shop"
    embed = discord.Embed(title=title, color=SHOP_COLOR)
    view = discord.ui.View()

    if len(entries) <= SHOP_BUTTON_LIMIT:
        for e in entries:
            embed.add_field(name=e["field_name"], value=e["field_value"], inline=False)
        for e in entries:
            if not e["in_stock"]:
                continue
            view.add_item(_shop_button(e, interaction.user))
    else:
        pages = _shop_pages(entries, title)
        page = max(0, min(page, len(pages) - 1))
        shown = pages[page]
        for e in shown:
            embed.add_field(name=e["field_name"], value=e["field_value"], inline=False)
        embed.set_footer(text=f"Page {page + 1}/{len(pages)} · {len(entries)} products")
        from utils.prestige import is_booster
        options = [
            discord.SelectOption(label=e["name"][:100], value=f"shop_buy_{e['id']}",
                                 description=e["price_str"][:100])
            for e in shown
            if e["in_stock"] and not (e["vi"] and not is_booster(interaction.user))
        ]
        if options:
            view.add_item(discord.ui.Select(
                custom_id=f"shop_buy_sel_{page}", placeholder="Choose a product to buy…",
                options=options))
        if len(pages) > 1:
            view.add_item(_ShopNavButton("◀ Prev", page - 1, page == 0))
            view.add_item(_ShopNavButton("Next ▶", page + 1, page >= len(pages) - 1))

    if edit:
        await interaction.response.edit_message(embed=embed, view=view)
    else:
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


class Shop(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        ensure_started(self.temp_role_cleanup)

    def cog_unload(self):
        self.temp_role_cleanup.cancel()

    # ─── TEMP ROLE CLEANUP ──────────────────────────────
    async def _retire_expired_temp_role(self, entry_id, guild_id, user_id,
                                        role_id):
        """Remove one expired legacy temp role and catch its bookkeeping up.

        Called under the member's equip-slot lock by `temp_role_cleanup`. The
        body is the original sweep step unchanged: only the caller's boundary
        moved, so a concurrent grant or equip cannot interleave with the
        presence check, the `remove_roles` call, or the slot cleanup that
        follows it.
        """
        guild = self.bot.get_guild(guild_id)
        removal_ok = True
        if guild:
            member = guild.get_member(user_id)
            if member is None and hasattr(guild, "fetch_member"):
                try:
                    member = await guild.fetch_member(user_id)
                except discord.NotFound:
                    member = None
                except Exception as e:
                    print(f"[SHOP] Failed to fetch member {user_id} "
                          f"for expired role {role_id} in {guild_id}: {e}")
                    removal_ok = False
            role = guild.get_role(role_id)
            if removal_ok and member and role and role in member.roles:
                try:
                    from utils.timed_ownership import role_still_entitled
                    still_entitled = await role_still_entitled(
                        guild_id, user_id, role_id,
                        bot=self.bot, member=member)
                except Exception as e:
                    print(f"[SHOP] Failed to verify role entitlement "
                          f"for expired role {role_id} on {user_id} in "
                          f"{guild_id}: {e}")
                    removal_ok = False
                else:
                    if not still_entitled:
                        try:
                            await member.remove_roles(
                                role, reason="Temp role expired")
                        except Exception as e:
                            print(f"[SHOP] Failed to remove expired "
                                  f"role {role_id} from {user_id} in "
                                  f"{guild_id}: {e}")
                            removal_ok = False
        else:
            # Bot isn't in this guild right now — keep the
            # row so it's retried once it rejoins.
            removal_ok = False

        if removal_ok:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    "DELETE FROM temp_roles WHERE id = ?",
                    (entry_id,))
                await db.commit()

            # Rank Card foundation / Equip system: the role's
            # inventory row (and equipped_roles entry, if this
            # was the equipped one) need to catch up now that
            # the Discord role is actually gone — otherwise
            # /inventory and the rank card would keep showing
            # an item the member no longer has.
            try:
                from utils.equip_engine import cleanup_expired_role_item
                await cleanup_expired_role_item(
                    guild_id, user_id, role_id)
            except Exception as e:
                print(f"[SHOP] temp_role inventory cleanup "
                      f"failed for entry {entry_id} "
                      f"(user={user_id} role={role_id}): {e}")

    @tasks.loop(minutes=10)
    async def temp_role_cleanup(self):
        """
        Removes expired temp roles every 10 minutes.

        PHASE 2 FIX: previously the DELETE FROM temp_roles fired
        unconditionally right after the remove_roles try/except-pass,
        regardless of whether the removal actually succeeded. A
        transient failure (rate limit, missing permission, network
        blip) meant the row was deleted anyway and the temp role just
        stayed on the member forever with no record left to retry
        against. The delete is now conditional on the removal
        actually succeeding (or there being nothing to remove), and
        each entry is isolated in its own try/except so one bad row
        can't take out the rest of the batch or the whole loop.

        Phase 5 / Leveling expansion: also sweeps expired
        leveling_active_boosts rows in the same tick — same
        "expires_at has passed" shape as temp_roles, and boosts have
        no permission/Discord-API side effect to retry on failure
        (it's a pure DB row), so this half is a plain unconditional
        cleanup rather than needing its own try/except-per-row.
        """
        now = datetime.now(timezone.utc).isoformat()
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute("""
                SELECT id, guild_id, user_id, role_id
                FROM temp_roles
                WHERE expires_at <= ?
            """, (now,))
            expired = await cursor.fetchall()

        for (entry_id, guild_id, user_id, role_id) in expired:
            try:
                # One member, one gate. The sweep is the third path that reads
                # "is this role still needed?", removes the Discord role and then
                # reconciles the single `equipped_roles` row, so it takes the
                # same lock as `equip_role`, `unequip_role`, expiry and a
                # role-bearing grant. Acquiring it HERE - before the member and
                # entitlement lookups - is what matters: a lock taken only inside
                # `cleanup_expired_role_item` would be far too late, because by
                # then `remove_roles` has already run. The lock is per member and
                # per row, so the guild-wide sweep is not serialised.
                from utils.equip_engine import slot_lock
                async with slot_lock(guild_id, user_id):
                    await self._retire_expired_temp_role(
                        entry_id, guild_id, user_id, role_id)
            except Exception as e:
                print(f"[SHOP] temp_role_cleanup error for entry "
                      f"{entry_id}: {e}")

        try:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    "DELETE FROM leveling_active_boosts WHERE expires_at <= ?",
                    (now,))
                await db.commit()
        except Exception as e:
            print(f"[SHOP] xp_boost cleanup error: {e}")

        # ── Timed ownership reconciliation ──────────────────────────
        # Same 10-minute tick as the legacy temp_roles sweep above, so a
        # timed Color/Item is retired by one loop instead of a second timer
        # drifting against it. The legacy sweep stays: it owns the OLD
        # temp_roles rows, which are still the retry marker for roles granted
        # before timed_holdings existed. Both are safe to run in either order
        # — the holding is only deleted after its own role removal succeeded,
        # and `role_still_entitled()` keeps a role the member is independently
        # entitled to.
        #
        # Real-world delay, stated plainly: Discord only removes the role up to
        # ~10 minutes after the stored expiry, because this loop runs every
        # 10 minutes. Reads (/inventory, /rank) already treat the entry as
        # expired at the exact deadline; only the Discord role lags.
        try:
            from utils.timed_ownership import cleanup_expired_holdings
            stats = await cleanup_expired_holdings(self.bot)
            if stats.get("removed") or stats.get("retained") or stats.get("errors"):
                print(f"[SHOP] timed ownership cleanup: {stats}")
        except Exception as e:
            print(f"[SHOP] timed ownership cleanup error: {e}")

        # ── Purchase journal reconciliation ─────────────────────────
        # Finishes any compensation that was interrupted (money back but stock
        # not yet restored) and parks purchases that died before a delivery
        # result as `uncertain` for a human. It never auto-refunds an uncertain
        # purchase: that is the one decision this loop must not guess.
        try:
            from utils.timed_ownership import reconcile_purchases
            try:
                stats = await reconcile_purchases(bot=self.bot)
            except TypeError:
                stats = await reconcile_purchases()
            if any(stats.values()):
                print(f"[SHOP] purchase reconciliation: {stats}")
        except Exception as e:
            print(f"[SHOP] purchase reconciliation error: {e}")

    @temp_role_cleanup.before_loop
    async def before_cleanup(self):
        # Poll is_ready() instead of awaiting wait_until_ready(): this cog is
        # loaded before login(), where wait_until_ready() raises and kills the
        # loop task on arrival (see utils/task_lifecycle.py).
        await wait_until_client_ready(self.bot)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return

        data = interaction.data if isinstance(interaction.data, dict) else {}
        custom_id = data.get("custom_id", "")
        if not isinstance(custom_id, str):
            return

        select_prefix = "shop_buy_sel_"
        if custom_id.startswith(select_prefix):
            # context_id identifies the Select component; the selected value
            # remains the existing shop_buy_<item_id> purchase handle.
            context_id = custom_id[len(select_prefix):]
            context_parts = context_id.split("_")
            if (len(context_parts) not in (1, 2)
                    or not all(part.isascii() and part.isdigit() for part in context_parts)
                    or (len(context_parts) == 2 and
                        (int(context_parts[1]) >= COMPONENT_ROWS_MAX
                         or context_parts[1] != str(int(context_parts[1]))))):
                return

            values = data.get("values")
            if not isinstance(values, list) or len(values) != 1:
                return
            value = values[0]
            value_prefix = "shop_buy_"
            if not isinstance(value, str) or not value.startswith(value_prefix):
                return
            item_id_text = value[len(value_prefix):]
            if not item_id_text.isascii() or not item_id_text.isdigit():
                return

            await process_purchase(interaction, int(item_id_text))
            return

        if custom_id.startswith("shop_buy_"):
            item_id = int(custom_id.replace("shop_buy_", ""))
            await process_purchase(interaction, item_id)

    # ─── INVENTORY ──────────────────────────────────────
    @app_commands.command(name="inventory",
                          description="Open your inventory")
    async def inventory(self, interaction: discord.Interaction):
        # /inventory opens the Inventory panel DIRECTLY (Items tab),
        # not the Wallet hub. It shares one renderer/view with Wallet's
        # Inventory button — the only difference is `first=True`, which
        # sends a fresh ephemeral message instead of editing the one
        # the button was clicked on. One template, one interaction
        # logic, one ownership guard (WalletBaseView).
        from cogs.wallet import TAB_ITEMS, open_inventory_panel
        await open_inventory_panel(
            interaction, interaction.guild.id, interaction.user.id,
            TAB_ITEMS, first=True)


async def setup(bot):
    await bot.add_cog(Shop(bot))
