import asyncio
import uuid
import copy
from datetime import datetime, timedelta, timezone
import discord
from discord.ext import commands
from discord import app_commands
from database import DB_PATH
from utils.trade_engine import (
    ensure_trade_table, execute_trade, _empty_offer, TradeError,
    MAX_ITEM_LINES_PER_SIDE, count_week_trades,
)
from utils.timezone import cairo_week_bounds
from utils.inventory import has_item, get_inventory
from utils.economy_safe import get_balance
from utils.currency import (
    get_currency_config, for_currency, currency_label, currency_amount,
)
from utils.emoji import CHECK_EMOJI, as_partial_emoji as _as_button_emoji

TRADE_TIMEOUT_SECONDS = 600  # 10 minutes

# Security gate on /trade: new members can't trade right away, and no one
# can trade an unlimited number of times per week. Both are checked for
# BOTH participants (initiator and target) before a trade session opens.
MIN_SERVER_MEMBERSHIP_DAYS = 7
WEEKLY_TRADE_LIMIT = 4
# The limit is a Cairo calendar week: Saturday 00:00 Cairo -> next
# Saturday 00:00 Cairo (utils.trade_engine.cairo_week_window), shared by
# the whole guild per member, with no carry-over of unused slots. It used
# to be a rolling WEEKLY_TRADE_WINDOW_DAYS (7) day window, which is why
# utils/trade_engine.py still keeps a rolling count_recent_trades() helper.


def _meets_membership_age(member: discord.Member) -> bool:
    """True once ``member`` has been in the server at least
    MIN_SERVER_MEMBERSHIP_DAYS. Fails closed (returns False) if Discord
    didn't give us a joined_at — a slash command's target Member should
    always have one, but a missing value is treated as "not eligible yet"
    rather than silently allowed."""
    joined_at = getattr(member, "joined_at", None)
    if joined_at is None:
        return False
    return (datetime.now(timezone.utc) - joined_at) >= timedelta(days=MIN_SERVER_MEMBERSHIP_DAYS)

# guild-scoped active-session guard — one open trade per pair of users
# at a time, mirroring how cogs/reactionroles.py/etc keep transient UI
# state in memory rather than the DB (the DB only ever sees the final
# completed trade, via trade_history).
_active_trades: dict[tuple[int, frozenset], "TradeSession"] = {}


def _discord_ts(when) -> str:
    """Discord relative timestamp for an aware datetime or ISO string."""
    if isinstance(when, str):
        try:
            when = datetime.fromisoformat(when)
        except ValueError:
            return "next week"
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return f"<t:{int(when.timestamp())}:R>"


def _open_session_count(guild_id: int, user_id: int) -> int:
    """Trades the member has already claimed a slot for but not settled.

    A session that is open (posted, not finished) is a slot the member is
    holding: counting it at open time stops one member from opening a
    session with every other member and settling them all. Settled trades
    are counted from trade_history instead, never from here, so no single
    trade is ever counted twice.
    """
    return sum(
        1 for (gid, pair), session in _active_trades.items()
        if gid == guild_id and not session.finished and user_id in pair
    )


class TradeSession:
    def __init__(self, guild_id: int, user_a: discord.Member, user_b: discord.Member):
        self.guild_id = guild_id
        self.user_a = user_a
        self.user_b = user_b
        self.offers: dict[int, dict] = {
            user_a.id: _empty_offer(),
            user_b.id: _empty_offer(),
        }
        self.ready: set[int] = set()
        self.message: discord.Message | None = None
        self.finished = False
        # Stable across receipt-edit retries in this session.
        self.idempotency_key = uuid.uuid4().hex
        # Serializes offer mutations, public renders, Ready changes, and settlement.
        self.lock = asyncio.Lock()

    def other(self, user_id: int) -> discord.Member:
        return self.user_b if user_id == self.user_a.id else self.user_a

    def key(self) -> tuple[int, frozenset]:
        return (self.guild_id, frozenset({self.user_a.id, self.user_b.id}))

    def reset_ready(self):
        self.ready.clear()

    async def build_embed(self, cur: dict) -> discord.Embed:
        embed = discord.Embed(
            title="🤝 Trade Offer",
            description="Both sides add what they are offering, then click **Ready**. "
                        "Changing your offer clears both Ready states.",
            color=0x57F287 if len(self.ready) == 2 else 0x7c5cbf)
        cc, cd = cur["coins"], cur["diamonds"]
        # Offer lines resolve name + emoji from the same config the buttons
        # and the dashboard use, so a renamed currency reads identically
        # everywhere in this panel.
        for user in (self.user_a, self.user_b):
            offer = self.offers[user.id]
            lines = []
            if offer["coins"]:
                lines.append(f"{cc['emoji']} {offer['coins']:,} {cc['name']}")
            if offer["diamonds"]:
                lines.append(f"{cd['emoji']} {offer['diamonds']:,} {cd['name']}")
            for name, qty in offer["items"].items():
                lines.append(f"🎁 {name} ×{qty}")
            if not lines:
                lines.append("*(nothing offered yet)*")
            ready_mark = f" {CHECK_EMOJI}" if user.id in self.ready else ""
            embed.add_field(
                name=f"{user.display_name}'s offer{ready_mark}",
                value="\n".join(lines), inline=True)
        return embed


class AddCoinsModal(discord.ui.Modal):
    amount = discord.ui.TextInput(label="Amount", placeholder="e.g. 500", required=True)

    def __init__(self, view: "TradeView"):
        # Title carries the configured currency name. `discord.ui.Modal`'s
        # title is a normal instance attribute, so it can be set per-open —
        # the decorator form cannot, because it is evaluated once at class
        # definition and would freeze the default name server-wide.
        info = for_currency(view.cur, "coins")
        super().__init__(title=f"Offer {info['name']}")
        self.view_ref = view

    async def on_submit(self, interaction: discord.Interaction):
        try:
            amt = int(self.amount.value)
        except ValueError:
            await interaction.response.send_message("Enter a whole number.", ephemeral=True)
            return
        if amt < 0:
            await interaction.response.send_message("Amount cannot be negative.", ephemeral=True)
            return
        if not await self.view_ref._acknowledge(interaction):
            return
        try:
            bal = await get_balance(self.view_ref.session.guild_id, interaction.user.id, currency="balance")
        except Exception as exc:
            print(f"[TRADE] Coin balance check failed ({type(exc).__name__}).")
            await self.view_ref._private_error(interaction, "Could not verify your coin balance. Please try again.")
            return
        if amt > bal:
            cc = self.view_ref.cur["coins"]
            await self.view_ref._private_error(
                interaction, f"You only have {bal:,} {cc['emoji']} — cannot offer {amt:,}.")
            return
        await self.view_ref.refresh_public_trade(
            interaction, lambda: self._set_offer(interaction.user.id, amt))

    def _set_offer(self, user_id: int, amount: int):
        self.view_ref.session.offers[user_id]["coins"] = amount
        self.view_ref.session.reset_ready()


class AddDiamondsModal(discord.ui.Modal):
    amount = discord.ui.TextInput(label="Amount", placeholder="e.g. 10", required=True)

    def __init__(self, view: "TradeView"):
        info = for_currency(view.cur, "diamonds")
        super().__init__(title=f"Offer {info['name']}")
        self.view_ref = view

    async def on_submit(self, interaction: discord.Interaction):
        try:
            amt = int(self.amount.value)
        except ValueError:
            await interaction.response.send_message("Enter a whole number.", ephemeral=True)
            return
        if amt < 0:
            await interaction.response.send_message("Amount cannot be negative.", ephemeral=True)
            return
        if not await self.view_ref._acknowledge(interaction):
            return
        try:
            gems = await get_balance(self.view_ref.session.guild_id, interaction.user.id, currency="diamonds")
        except Exception as exc:
            print(f"[TRADE] Diamond balance check failed ({type(exc).__name__}).")
            await self.view_ref._private_error(interaction, "Could not verify your diamond balance. Please try again.")
            return
        if amt > gems:
            cd = self.view_ref.cur["diamonds"]
            await self.view_ref._private_error(
                interaction, f"You only have {gems:,} {cd['emoji']} — cannot offer {amt:,}.")
            return
        await self.view_ref.refresh_public_trade(
            interaction, lambda: self._set_offer(interaction.user.id, amt))

    def _set_offer(self, user_id: int, amount: int):
        self.view_ref.session.offers[user_id]["diamonds"] = amount
        self.view_ref.session.reset_ready()


# ─── Item picker (replaces free-text item-name entry) ───────────────────
#
# Previously "Offer Item" opened a modal with a raw text field for the
# item name — a member had to know/type the exact name (case, spacing,
# etc. all had to match inventory_items.item_name exactly, since
# has_item() does a literal lookup). This is the carry-forward gap
# flagged since pass #15 ("Item autocomplete/picker for Trade UI — not
# yet built"). Discord slash-command autocomplete only works on command
# options, not modal text inputs, so a modal can't offer live
# suggestions — the fix is a Select menu instead: fetch the member's
# actual inventory first, list what they hold as pickable options, and
# only ask for a quantity (via a small modal) once they've picked a
# real item they own. This makes offering a nonexistent/misspelled item
# structurally impossible instead of just validated-and-rejected.
#
# Discord caps a Select at 25 options — if a member holds more than 25
# distinct items, this shows their 25 highest-quantity ones. That's a
# real (if unlikely) limitation for very item-heavy inventories; not
# solved here since it would need pagination UI, which is out of scope
# for this pass.

class ItemQuantityModal(discord.ui.Modal):
    quantity = discord.ui.TextInput(label="Quantity", default="1", required=True)

    def __init__(self, view: "TradeView", item_name: str, available_qty: int):
        super().__init__(title=f"Offer: {item_name}"[:45])
        self.view_ref = view
        self.item_name = item_name
        self.quantity.placeholder = f"You have {available_qty}"

    async def on_submit(self, interaction: discord.Interaction):
        try:
            qty = int(self.quantity.value)
        except ValueError:
            await interaction.response.send_message("Quantity must be a whole number.", ephemeral=True)
            return
        if qty <= 0:
            await interaction.response.send_message("Quantity must be positive.", ephemeral=True)
            return
        # Re-checked live (not just against the snapshot the Select was
        # built from) — the same "trust nothing older than this click"
        # rule execute_trade() itself follows at execution time.
        if not await self.view_ref._acknowledge(interaction):
            return
        try:
            owns = await has_item(self.view_ref.session.guild_id, interaction.user.id, self.item_name, qty)
        except Exception as exc:
            print(f"[TRADE] Item ownership check failed ({type(exc).__name__}).")
            await self.view_ref._private_error(interaction, "Could not verify your inventory. Please try again.")
            return
        if not owns:
            await self.view_ref._private_error(
                interaction, f"You don't have {qty}x **{self.item_name}** to offer.")
            return
        def mutate():
            offer = self.view_ref.session.offers[interaction.user.id]
            if self.item_name not in offer["items"] and len(offer["items"]) >= MAX_ITEM_LINES_PER_SIDE:
                return f"Max {MAX_ITEM_LINES_PER_SIDE} distinct items per side."
            offer["items"][self.item_name] = qty
            self.view_ref.session.reset_ready()
        await self.view_ref.refresh_public_trade(interaction, mutate)


class ItemPickerSelect(discord.ui.Select):
    def __init__(self, view: "TradeView", items: list[dict]):
        options = [
            discord.SelectOption(
                label=f"{it['item_name']} (×{it['quantity']})"[:100],
                value=it["item_name"][:100],
                description=it.get("item_type") or None,
            )
            for it in items
        ]
        super().__init__(placeholder="Choose an item to offer...", options=options)
        self.view_ref = view
        self._qty_by_name = {it["item_name"]: it["quantity"] for it in items}

    async def callback(self, interaction: discord.Interaction):
        item_name = self.values[0]
        available = self._qty_by_name.get(item_name, 0)
        await interaction.response.send_modal(
            ItemQuantityModal(self.view_ref, item_name, available))


class ItemPickerView(discord.ui.View):
    def __init__(self, trade_view: "TradeView", items: list[dict]):
        super().__init__(timeout=60)
        self.add_item(ItemPickerSelect(trade_view, items))


class AddItemModal(discord.ui.Modal, title="Offer an Item"):
    """
    Manual-entry fallback — kept for the >25-distinct-items case (where
    a Select can't list everything) and for anyone who'd rather just
    type the exact name. The picker above is the default path from the
    "Offer Item" button; this is reached only when there are too many
    items to list.
    """
    item_name = discord.ui.TextInput(label="Item name (exact)", required=True)
    quantity = discord.ui.TextInput(label="Quantity", default="1", required=True)

    def __init__(self, view: "TradeView"):
        super().__init__()
        self.view_ref = view

    async def on_submit(self, interaction: discord.Interaction):
        try:
            qty = int(self.quantity.value)
        except ValueError:
            await interaction.response.send_message("Quantity must be a whole number.", ephemeral=True)
            return
        if qty <= 0:
            await interaction.response.send_message("Quantity must be positive.", ephemeral=True)
            return
        name = str(self.item_name.value).strip()
        if not await self.view_ref._acknowledge(interaction):
            return
        try:
            owns = await has_item(self.view_ref.session.guild_id, interaction.user.id, name, qty)
        except Exception as exc:
            print(f"[TRADE] Item ownership check failed ({type(exc).__name__}).")
            await self.view_ref._private_error(interaction, "Could not verify your inventory. Please try again.")
            return
        if not owns:
            await self.view_ref._private_error(
                interaction, f"You don't have {qty}x **{name}** to offer.")
            return

        def mutate():
            offer = self.view_ref.session.offers[interaction.user.id]
            if name not in offer["items"] and len(offer["items"]) >= MAX_ITEM_LINES_PER_SIDE:
                return f"Max {MAX_ITEM_LINES_PER_SIDE} distinct items per side."
            offer["items"][name] = qty
            self.view_ref.session.reset_ready()
        await self.view_ref.refresh_public_trade(interaction, mutate)


class TradeView(discord.ui.View):
    def __init__(self, session: TradeSession, cur: dict):
        super().__init__(timeout=TRADE_TIMEOUT_SECONDS)
        self.session = session
        self.cur = cur
        # Apply the guild's configured currency names to the two offer
        # buttons. Discord requires a button's emoji to be a real,
        # bot-usable emoji — an emoji the bot cannot reach renders as the
        # literal token text — so a unicode/plain name falls back to no
        # glyph rather than showing something broken.
        for button, key in ((self.offer_coins, "coins"),
                            (self.offer_diamonds, "diamonds")):
            info = for_currency(cur, key)
            button.label = f"Offer {info['name']}"
            button.emoji = _as_button_emoji(info["emoji"])

    def _active_error(self, interaction: discord.Interaction) -> str | None:
        if interaction.user.id not in (self.session.user_a.id, self.session.user_b.id):
            return "This is not your trade."
        if interaction.guild_id != self.session.guild_id:
            return "This trade is only valid in its original server."
        if self.session.finished or _active_trades.get(self.session.key()) is not self.session:
            return "This trade has already ended."
        return None

    async def _complete_deferred_response(self, interaction: discord.Interaction, message: str):
        """Finish a thinking defer with the follow-up required by discord.py."""
        if not interaction.response.is_done():
            raise RuntimeError("Cannot complete an interaction before acknowledging it")
        try:
            # discord.py 2.7.1 InteractionResponse.defer(thinking=True) docs
            # explicitly require a follow-up to make the thinking state go away.
            await interaction.followup.send(message, ephemeral=True)
        except discord.HTTPException as exc:
            print(f"[TRADE] Deferred interaction completion failed ({type(exc).__name__}).")
            raise

    async def _private_error(self, interaction: discord.Interaction, message: str):
        if interaction.response.is_done():
            await self._complete_deferred_response(interaction, message)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    async def _acknowledge(self, interaction: discord.Interaction) -> bool:
        error = self._active_error(interaction)
        if error:
            await self._private_error(interaction, error)
            return False
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        return True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        error = self._active_error(interaction)
        if error is None and self.session.message is not None:
            if getattr(interaction.message, "id", None) != self.session.message.id:
                error = "This Trade message is no longer current."
        if error:
            await self._private_error(interaction, error)
            return False
        return True

    async def refresh_public_trade(self, interaction: discord.Interaction, mutation=None):
        """Apply one authorized state change and explicitly edit the shared message.

        Modal interactions may originate from ephemeral picker messages; they
        are acknowledged privately, while this method always edits the stored
        public Trade message. The session lock prevents stale renders from
        replacing newer concurrent offer/Ready state.
        """
        if not await self._acknowledge(interaction):
            return False
        async with self.session.lock:
            error = self._active_error(interaction)
            message = self.session.message
            if error:
                await self._private_error(interaction, error)
                return False
            if message is None:
                await self._private_error(interaction, "The shared Trade message is unavailable.")
                return False

            old_offers = copy.deepcopy(self.session.offers)
            old_ready = set(self.session.ready)
            mutation_error = None
            try:
                if mutation is not None:
                    mutation_error = mutation()
                if not mutation_error:
                    embed = await self.session.build_embed(self.cur)
                    await message.edit(embed=embed, view=self)
            except discord.NotFound:
                self.session.offers = old_offers
                self.session.ready = old_ready
                await self._private_error(interaction, "The shared Trade message no longer exists.")
                return False
            except discord.HTTPException as exc:
                self.session.offers = old_offers
                self.session.ready = old_ready
                print(f"[TRADE] Public message refresh failed ({type(exc).__name__}).")
                await self._private_error(interaction, "Could not update the shared Trade message. Please try again.")
                return False
            except Exception as exc:
                self.session.offers = old_offers
                self.session.ready = old_ready
                print(f"[TRADE] Public offer update failed ({type(exc).__name__}).")
                await self._private_error(interaction, "Could not update the shared Trade offer. Please try again.")
                raise

            if mutation_error:
                await self._private_error(interaction, mutation_error)
                return False

            await self._complete_deferred_response(interaction, "Trade offer updated.")
            return True

    async def on_timeout(self):
        async with self.session.lock:
            if self.session.finished:
                return
            self.session.finished = True
            _active_trades.pop(self.session.key(), None)
            for item in self.children:
                item.disabled = True
            if self.session.message:
                try:
                    await self.session.message.edit(
                        content="⌛ Trade timed out — no changes were made.", view=self)
                except Exception:
                    pass

    # Labels/emoji here are PLACEHOLDERS: `discord.ui.button` arguments are
    # evaluated once, at class-definition time, so they cannot hold a
    # per-guild currency name. __init__ overwrites both from the resolved
    # config on every render (same pattern as the Wallet's currency tabs).
    @discord.ui.button(label="Offer", style=discord.ButtonStyle.secondary)
    async def offer_coins(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddCoinsModal(self))

    @discord.ui.button(label="Offer", style=discord.ButtonStyle.secondary)
    async def offer_diamonds(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddDiamondsModal(self))

    @discord.ui.button(label="Offer Item", emoji="🎁", style=discord.ButtonStyle.secondary)
    async def offer_item(self, interaction: discord.Interaction, button: discord.ui.Button):
        items = await get_inventory(self.session.guild_id, interaction.user.id, include_empty=False)
        if not items:
            await interaction.response.send_message(
                "You don't have any items to offer.", ephemeral=True)
            return
        if len(items) > 25:
            # Select is capped at 25 options — fall back to manual
            # entry rather than silently hiding items past the 25th.
            await interaction.response.send_modal(AddItemModal(self))
            return
        view = ItemPickerView(self, items)
        await interaction.response.send_message(
            "Pick an item to offer:", view=view, ephemeral=True)

    @discord.ui.button(label="Clear My Offer", emoji="🔄", style=discord.ButtonStyle.secondary)
    async def clear_offer(self, interaction: discord.Interaction, button: discord.ui.Button):
        def mutate():
            self.session.offers[interaction.user.id] = _empty_offer()
            self.session.reset_ready()
        await self.refresh_public_trade(interaction, mutate)

    @discord.ui.button(label="Ready", emoji=CHECK_EMOJI,
                       style=discord.ButtonStyle.success)
    async def ready(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._acknowledge(interaction):
            return
        async with self.session.lock:
            error = self._active_error(interaction)
            if error:
                await self._private_error(interaction, error)
                return
            message = self.session.message
            if message is None:
                await self._private_error(interaction, "The shared Trade message is unavailable.")
                return
            previous_ready = set(self.session.ready)
            self.session.ready.add(interaction.user.id)
            if len(self.session.ready) < 2:
                try:
                    await message.edit(embed=await self.session.build_embed(self.cur), view=self)
                except discord.HTTPException as exc:
                    self.session.ready = previous_ready
                    print(f"[TRADE] Ready-state message refresh failed ({type(exc).__name__}).")
                    await self._private_error(interaction, "Could not update the shared Trade message. Please try again.")
                    return
                except Exception as exc:
                    self.session.ready = previous_ready
                    print(f"[TRADE] Ready-state update failed ({type(exc).__name__}).")
                    await self._private_error(interaction, "Could not update the shared Trade message. Please try again.")
                    raise
                await self._complete_deferred_response(interaction, "Ready status updated.")
                return

            # The session lock closes the gap between both Ready clicks and
            # settlement; execute_trade still owns the atomic DB transaction.
            a_id, b_id = self.session.user_a.id, self.session.user_b.id
            try:
                result = await execute_trade(
                    self.session.guild_id, a_id, self.session.offers[a_id],
                    b_id, self.session.offers[b_id], reason="Player trade",
                    idempotency_key=self.session.idempotency_key,
                    # Re-checked inside execute_trade's BEGIN IMMEDIATE.
                    # The gate at session open only reserves a slot; several
                    # sessions opened while under the limit (or one held
                    # across the weekly reset) must still not settle a 5th
                    # trade into the same Cairo week.
                    weekly_quota=WEEKLY_TRADE_LIMIT)
            except Exception as exc:
                print(f"[TRADE] Settlement attempt failed ({type(exc).__name__}).")
                try:
                    await message.edit(embed=await self.session.build_embed(self.cur), view=self)
                except Exception as edit_exc:
                    print(f"[TRADE] Ready-state display recovery failed ({type(edit_exc).__name__}).")
                await self._private_error(
                    interaction, "Trade could not be completed. The offers remain open; please try Ready again.")
                return

            quota_block = result.get("quota") if not result.get("success") else None
            if quota_block:
                # Nothing was exchanged: the quota check runs before any leg
                # of the settlement. Keep the session open so the offers are
                # not thrown away, and drop both Ready flags so a retry in
                # the next week needs a fresh confirmation from both sides.
                self.session.ready.clear()
                blocked = quota_block.get("blocked") or []
                who = ", ".join(
                    f"<@{entry['user_id']}> ({entry['used']}/{quota_block['limit']})"
                    for entry in blocked) or "One player"
                embed = discord.Embed(
                    title="❌ Weekly trade limit reached",
                    description=(
                        f"{who} used all {quota_block['limit']} trades for this "
                        f"Cairo week.\nNothing was exchanged and this trade is "
                        f"still open.\nThe limit resets "
                        f"{_discord_ts(quota_block.get('window_end'))} "
                        "(Saturday 00:00 Cairo)."),
                    color=0xED4245)
                try:
                    await message.edit(embed=embed, view=self)
                except Exception as exc:
                    print(f"[TRADE] Quota notice update failed ({type(exc).__name__}).")
                await self._complete_deferred_response(
                    interaction, "Weekly trade limit reached — nothing was exchanged.")
                return

            self.session.finished = True
            _active_trades.pop(self.session.key(), None)
            for item in self.children:
                item.disabled = True

            if not result.get("success"):
                embed = discord.Embed(
                    title="❌ Trade failed",
                    description=result.get("error", "Something changed — trade could not complete."),
                    color=0xED4245)
            else:
                embed = await self.session.build_embed(self.cur)
                embed.title = f"{CHECK_EMOJI} Trade complete"
                embed.color = 0x57F287
                embed.set_footer(text=f"Trade #{result['trade_id']}")
            try:
                await message.edit(embed=embed, view=self)
            except discord.HTTPException as exc:
                print(f"[TRADE] Settlement completed but public receipt edit failed ({type(exc).__name__}).")
                await self._private_error(
                    interaction,
                    "Trade processing finished, but the shared message could not be updated. Check trade history.")
                return
            except Exception as exc:
                print(f"[TRADE] Settlement receipt update failed ({type(exc).__name__}).")
                await self._private_error(
                    interaction,
                    "Trade processing finished, but its shared receipt could not be updated. Check trade history.")
                raise

            if result.get("success"):
                await self._complete_deferred_response(interaction, "Trade completed.")
            else:
                await self._complete_deferred_response(
                    interaction, "Trade failed. Review the shared message for details.")

    @discord.ui.button(label="Cancel", emoji="❌", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._acknowledge(interaction):
            return
        async with self.session.lock:
            error = self._active_error(interaction)
            if error:
                await self._private_error(interaction, error)
                return
            message = self.session.message
            if message is None:
                await self._private_error(interaction, "The shared Trade message is unavailable.")
                return
            self.session.finished = True
            _active_trades.pop(self.session.key(), None)
            for item in self.children:
                item.disabled = True
            embed = discord.Embed(
                description=f"Trade cancelled by {interaction.user.mention}.",
                color=0xED4245)
            if self.session.message:
                try:
                    await self.session.message.edit(embed=embed, view=self)
                except discord.HTTPException as exc:
                    print(f"[TRADE] Cancelled Trade message edit failed ({type(exc).__name__}).")
                    await self._private_error(
                        interaction, "Trade was cancelled, but the shared message could not be updated.")
                    return
                except Exception as exc:
                    print(f"[TRADE] Cancelled Trade display update failed ({type(exc).__name__}).")
                    await self._private_error(
                        interaction, "Trade was cancelled, but the shared message could not be updated.")
                    raise
            await self._complete_deferred_response(interaction, "Trade cancelled.")


class Trade(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        await ensure_trade_table()

    @app_commands.command(name="trade", description="Start a trade with another member")
    @app_commands.guild_only()
    async def trade(self, interaction: discord.Interaction, member: discord.Member):
        if member.id == interaction.user.id:
            await interaction.response.send_message("You cannot trade with yourself.", ephemeral=True)
            return
        if member.bot:
            await interaction.response.send_message("You cannot trade with a bot.", ephemeral=True)
            return

        for participant in (interaction.user, member):
            if not _meets_membership_age(participant):
                await interaction.response.send_message(
                    f"{participant.mention} needs to be a member of this server for at least "
                    f"{MIN_SERVER_MEMBERSHIP_DAYS} days before trading.",
                    ephemeral=True)
                return

        guild_id = interaction.guild.id
        now = datetime.now(timezone.utc)
        _, window_end = cairo_week_bounds(now)

        # Completed trades are the only part of the count that needs I/O, so
        # they are read first; every step after this point is synchronous,
        # which makes the check-and-reserve below one atomic step on the
        # event loop (nothing can interleave) and stops two concurrent
        # /trade invocations from both spending the same free slot.
        settled: dict[int, int] = {}
        for participant in (interaction.user, member):
            settled[participant.id] = await count_week_trades(
                guild_id, participant.id, now=now)

        key = (guild_id, frozenset({interaction.user.id, member.id}))
        denial = None
        if key in _active_trades:
            denial = ("There is already an open trade between you two. "
                      "Finish or let it time out first.")
        else:
            for participant in (interaction.user, member):
                # Completed trades this Cairo week plus the sessions they are
                # holding open right now. The two sets never overlap (an open
                # session has no trade_history row yet), so each trade is
                # counted exactly once.
                held = _open_session_count(guild_id, participant.id)
                if settled[participant.id] + held >= WEEKLY_TRADE_LIMIT:
                    detail = (f"{settled[participant.id]}/{WEEKLY_TRADE_LIMIT} "
                              "completed this week")
                    if held:
                        detail += f" and {held} open"
                    denial = (f"{participant.mention} has reached the weekly "
                              f"trade limit ({detail}). The limit resets "
                              f"{_discord_ts(window_end)} (Saturday 00:00 Cairo) "
                              "— unused trades do not carry over.")
                    break

        if denial is not None:
            await interaction.response.send_message(denial, ephemeral=True)
            return

        session = TradeSession(guild_id, interaction.user, member)
        _active_trades[key] = session
        try:
            cur = await get_currency_config(guild_id)
            view = TradeView(session, cur)
            embed = await session.build_embed(cur)

            await interaction.response.send_message(
                content=f"{interaction.user.mention} 🤝 {member.mention}",
                embed=embed, view=view)
            session.message = await interaction.original_response()
        except Exception as exc:
            # Nothing was posted, so no Ready/Cancel click and no timeout
            # can ever release this session: leaving it in _active_trades
            # would block the pair from trading with each other for the
            # rest of the process lifetime (and hold their quota slot).
            print(f"[TRADE] Trade session could not be opened ({type(exc).__name__}).")
            session.finished = True
            _active_trades.pop(key, None)
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message(
                        "Could not open the trade. Please try again.", ephemeral=True)
                except Exception as send_exc:
                    print(f"[TRADE] Fallback notice failed ({type(send_exc).__name__}).")
            return

    @app_commands.command(name="trade_history", description="View your recent trades")
    @app_commands.guild_only()
    async def trade_history(self, interaction: discord.Interaction, member: discord.Member = None):
        from utils.trade_engine import get_trade_history
        target = member or interaction.user
        rows = await get_trade_history(interaction.guild.id, target.id, limit=10)
        if not rows:
            await interaction.response.send_message(
                f"No trade history for {target.mention}.", ephemeral=True)
            return

        cur = await get_currency_config(interaction.guild.id)
        embed = discord.Embed(title=f"📜 Trade History — {target.display_name}", color=0x7c5cbf)
        for r in rows:
            a_id, b_id = r["user_a"], r["user_b"]
            offer_a, offer_b = r["offer_a"], r["offer_b"]

            def summarize(offer):
                # Historical rows store only the stable keys ('coins' /
                # 'diamonds') plus amounts — never a currency name — so a
                # past trade re-labels itself with whatever the guild's
                # currency is called NOW. Renaming never invalidates
                # history.
                parts = []
                if offer.get("coins"):
                    parts.append(currency_amount(cur, "coins", offer["coins"]))
                if offer.get("diamonds"):
                    parts.append(currency_amount(cur, "diamonds", offer["diamonds"]))
                for name, qty in offer.get("items", {}).items():
                    parts.append(f"{name}×{qty}")
                return ", ".join(parts) or "nothing"

            embed.add_field(
                name=f"#{r['id']} — {str(r['created_at'])[:16]}",
                value=f"<@{a_id}> gave {summarize(offer_a)}\n<@{b_id}> gave {summarize(offer_b)}",
                inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot):
    await bot.add_cog(Trade(bot))
