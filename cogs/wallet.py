import discord
from pathlib import Path
from discord.ext import commands
from discord import app_commands

from utils.daily_engine import (
    DailyAlreadyClaimed, perform_streak_claim, get_streak_preview,
    get_streak_state, format_remaining,
)
from utils.economy_safe import get_balance
from utils.currency import (
    get_currency_config, for_currency, DEFAULT_COIN_EMOJI, DEFAULT_DIAMOND_EMOJI,
)
from utils.emoji import as_partial_emoji
from utils.inventory import get_inventory, get_inventory_entries, find_entry
from utils.equip_engine import get_equipped, equip_role, unequip_role
from utils.timed_ownership import is_role_equippable_entry
from utils.title_engine import (
    TITLE_ITEM_TYPE, get_equipped_title, equip_title, unequip_title,
    cleanup_unowned_title,
)
from utils.potion_engine import (
    POTION_ITEM_TYPE, use_potion, describe as describe_potion,
    is_usable as potion_is_usable, get_active_effects,
)
from utils.item_catalog import get_catalog_entry, item_sort_key
from utils.ledger import get_user_ledger_page, count_user_ledger
from utils.formatters import format_relative

# ═══════════════════════════════════════════════════════════════════════
# WALLET — private, user-only economy hub
#
# Design notes (ours, not copied from any reference bot):
#
# * ONE ephemeral message, edited in place. Every panel — hub, streak,
#   inventory tabs, item detail, receipts — is a
#   re-render of the same message rather than a new reply. Discord's
#   ephemeral messages cannot be deleted by the user, so spawning a
#   fresh reply per click leaves a trail of stale, still-clickable
#   panels in the channel; editing keeps exactly one live surface and
#   makes "Back" mean something.
#
# * Ownership is enforced twice: the command is ephemeral (only the
#   invoker can see it) AND every component re-checks
#   interaction.user.id against the owner recorded on the view. The
#   second check is not redundant — ephemeral only controls
#   visibility, and a view left open in a shared context must never
#   act on someone else's wallet.
#
# * Views are ephemeral-lifetime with a long timeout, NOT persistent.
#   The project's persistent components (shop_buy_*) are stateless
#   custom_id lookups; a wallet panel carries per-user navigation
#   state, which is exactly what must NOT survive a bot restart.
#   on_timeout disables controls so a stale panel fails visibly
#   rather than silently.
#
# * The hub shows counts, not lists — inspired by wallet-card UIs in
#   bots like Tatsu but with our own typography and branding (the
#   title is the bot name, the member's identity is in the author
#   line). Currency names and icons come from guild settings, never
#   hardcoded, so admins can fully rename/re-icon both coins and
#   diamonds.
#
# * Item actions derive from type and state, so a potion never offers
#   Equip and an equipped title offers Unequip. There is no member-facing
#   way to destroy an owned stack.
# ═══════════════════════════════════════════════════════════════════════

WALLET_COLOR = 0x7c5cbf
STREAK_COLOR = 0xF0883E
RECEIPTS_PER_PAGE = 8
VIEW_TIMEOUT = 1800  # 30 minutes — long enough to browse comfortably
INVENTORY_COLOR = 15000312
INVENTORY_PAGE_SIZE = 15
INVENTORY_AUTHOR_ICON = "https://message.style/cdn/images/f21f9f7c3e914d9b9533f4399bfdfadf7447c85627034cbd00cd0e8d29df0d8f.png"
INVENTORY_FOOTER_TEXT = "-ˋˏ ༺❀ 𝙽𝚒𝚕𝚒𝚟𝚎 𝚃𝚎𝚊𝚖 ❀༻ˎˊ-"
INVENTORY_FOOTER_ICON = "https://message.style/cdn/images/b5b0bf7153118e3c82fc0229a1548dbf5fefdf1691fc0a73b01f45b90ce44b06.gif"

# Inventory tabs. Roles/temp_roles are grouped under "Items" because
# from the member's side they are "things I own and can wear"; the
# split that matters is equippable vs consumable vs cosmetic label,
# not which table the role_id lives in.
TAB_ITEMS = "items"
TAB_COLORS = "colors"
TAB_POTIONS = "potions"
TAB_TITLES = "titles"
TAB_PRESTIGE = "prestige"
TAB_EQUIPPED = "equipped"
TAB_HISTORY = "history"

EQUIPPABLE_TYPES = ("role", "temp_role")
# Prestige is multi-equip inventory (independent per tier), not the single-slot role system.
PRESTIGE_ITEM_TYPE = "prestige"
PRESTIGE_TIERS = (1, 2, 3, 4, 5, 6)
_PRESTIGE_ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV", 5: "V", 6: "VI"}
TAB_ORDER = (TAB_ITEMS, TAB_COLORS, TAB_POTIONS, TAB_TITLES, TAB_PRESTIGE, TAB_EQUIPPED, TAB_HISTORY)

def _prestige_tier_label(tier: int) -> str:
    return _PRESTIGE_ROMAN.get(int(tier), str(tier))

def _prestige_meta(it: dict) -> dict:
    m = it.get("metadata")
    if isinstance(m, dict):
        return m
    if isinstance(m, str) and m:
        try:
            import json
            return json.loads(m) or {}
        except Exception:
            return {}
    return {}

def _prestige_tier_of(it: dict) -> int | None:
    try:
        return int(_prestige_meta(it).get("prestige_tier"))
    except Exception:
        return None

def _prestige_is_equipped(it: dict) -> bool:
    return bool(_prestige_meta(it).get("equipped"))

def _is_prestige_entry(it: dict) -> bool:
    return it.get("item_type") == PRESTIGE_ITEM_TYPE

# `label`  -- plain text (logs, accessibility, empty states).
# `smallcaps` -- the stylized category label the tab buttons wear.
# `singular` -- used in the select placeholder.
TAB_META = {
    TAB_ITEMS:    {"label": "Items",    "smallcaps": "ɪᴛᴇᴍꜱ",   "singular": "item",  "emoji": "<:Teko_Item:1570928394454040597>"},
    TAB_COLORS:   {"label": "Colors",   "smallcaps": "ᴄᴏʟᴏʀꜱ",  "singular": "color", "emoji": "<:colorsbuttnonero:1577807407646507038>"},
    TAB_POTIONS:  {"label": "Potions",  "smallcaps": "ᴘᴏᴛɪᴏɴꜱ", "singular": "potion", "emoji": "<:xp_potion:1576417373206872065>"},
    TAB_TITLES:   {"label": "Titles",   "smallcaps": "ᴛɪᴛʟᴇꜱ",  "singular": "title", "emoji": "<:NameTag:1562903247998427156>"},
    TAB_PRESTIGE: {"label": "Prestige", "smallcaps": "ᴘʀᴇꜱᴛɪɢᴇ", "singular": "prestige", "emoji": "<:PRESTIGEVI:1575899124119773355>"},
    TAB_EQUIPPED: {"label": "Equipped", "smallcaps": "ᴇǫᴜɪᴘᴘᴇᴅ", "singular": "entry", "emoji": "<:equip:1585828875802517514>"},
    TAB_HISTORY:  {"label": "History",  "smallcaps": "ʜɪꜱᴛᴏʀʏ", "singular": "event", "emoji": "<:history:1585826244438528101>"},
}

# Author-line words are NOT the tab button labels: the buttons use the
# `smallcaps` labels above, the identity line uses the owner's supplied
# display words verbatim (restored from the agreed panel template).
TAB_AUTHOR_WORD = {
    TAB_ITEMS:    "𝐈𝐓𝐄𝐌𝐒",
    TAB_COLORS:   "ᴄᴏʟᴏʀꜱ",
    TAB_POTIONS:  "𝐩𝐨𝐭𝐢𝐨𝐧𝐬",
    TAB_TITLES:   "𝐓𝐈𝐓𝐋𝐄𝐒",
    TAB_PRESTIGE: "ᴘʀᴇꜱᴛɪɢᴇ",
    TAB_EQUIPPED: "ᴇǫᴜɪᴘᴘᴇᴅ",
    TAB_HISTORY:  "ʜɪꜱᴛᴏʀʏ",
}

# Rarity glyphs used when an item has no custom emoji or http image,
# so the inline list still has a visual anchor per rarity tier.
RARITY_GLYPH = {
    "common":    "⚪",
    "rare":      "🔵",
    "epic":      "🟣",
    "legendary": "🟡",
    "mythical":  "🟠",
    "secret":    "🔴",
}

# Ledger `source` values in use across the project, mapped to what a
# member sees. Anything unmapped falls back to a title-cased version
# of the raw source rather than being hidden — an unlabelled
# transaction is still money that moved, and silently dropping it
# would make the receipts lie about the balance.
SOURCE_LABELS = {
    "daily": "Daily reward",
    "shop": "Shop purchase",
    "give": "Transfer",
    "convert": "Exchange",
    "admin": "Staff adjustment",
    "leveling": "Level reward",
    "minigame": "Minigame",
    "mission": "Mission",
    "tag_mission": "Tag mission",
    "tag_partner": "Partner reward",
    "event": "Event",
    "trade": "Trade",
    "ledger": "Correction",
    "system": "System",
    "potion": "Potion",
}


def _rarity_label(rarity: str) -> str:
    return (rarity or "common").title()


def _rarity_glyph(rarity: str) -> str:
    return RARITY_GLYPH.get((rarity or "common").lower(), RARITY_GLYPH["common"])


def _item_display(catalog: dict, fallback_glyph: str) -> str:
    """
    Chooses the best inline representation for an item in a list:
      1. A custom emoji the admin configured (icon_url = "<:name:id>").
         Discord renders these inline inside embed field text.
      2. Otherwise, the fallback glyph (rarity dot or tab emoji) so
         every line still has a visual anchor. HTTP image URLs cannot
         be rendered inline in field values, so those are reserved for
         the embed thumbnail on the item's detail view (the one place
         Discord actually renders them).
    """
    prepared = (catalog.get("app_emoji") or "").strip()
    if prepared:
        return prepared
    raw = (catalog.get("icon_url") or "").strip()
    if raw.startswith("<") and raw.endswith(">"):
        return raw
    return fallback_glyph


def _item_thumbnail_url(catalog: dict) -> str | None:
    """HTTP(s) image URL for an item, if the admin configured one."""
    raw = (catalog.get("icon_url") or "").strip()
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    return None


async def _attach_prepared_app_emojis(guild_id: int,
                                      entries: list[dict], *,
                                      application_id=None) -> None:
    """Resolve already-prepared Shop emoji for owned entries. READ-ONLY.

    Inventory rows are keyed by item_name and carry no Shop product id,
    so the source of truth for an entry's icon is the catalog row
    (get_catalog_entry), whose `icon_url` is the URL Shop preparation
    aliased — when that row exists and is current.

    A catalog row can also be stale: `item_catalog` is written when a
    Shop item is SAVED, and a listing saved before that write path (or
    whose source image was later replaced) keeps an OLD, non-empty URL
    while the prepared emoji is aliased against the listing's CURRENT
    one. A non-empty catalog URL must therefore never end the lookup:
    every entry still unresolved after the catalog pass is retried
    against its exact, unambiguous, guild-scoped `shop_items` icon_url.

    Both passes go through attach_prepared_emojis(), so the lookup uses
    the same canonicalisation, guild alias and `ready` asset the Shop
    preview uses — no second emoji mechanism, no guessed emoji name/ID.
    The interaction client's authenticated application_id scopes the read;
    the shared helper falls back to DISCORD_CLIENT_ID for non-bot callers.

    Only batched SELECTs run here. No image download, no upload, no
    delete, no recovery/preparation, no DDL: if the tables are missing
    or nothing is prepared, `app_emoji` simply stays empty and the
    caller falls back. The source URL may change later in Shop; this
    deliberately reads the mapping that exists NOW rather than fetching
    new bytes during navigation.
    """
    if not entries:
        return
    products = [{"icon_url": entry.get("icon_url")} for entry in entries]
    try:
        import aiosqlite

        from database import DB_PATH
        from utils.shop_emoji import attach_prepared_emojis, find_listing_icon_urls

        async with aiosqlite.connect(DB_PATH) as db:
            await attach_prepared_emojis(db, guild_id, products,
                                         application_id=application_id)
            unresolved = [index for index, product in enumerate(products)
                          if not (product.get("app_emoji") or "").strip()]
            if unresolved:
                found = await find_listing_icon_urls(
                    db, guild_id, [entries[index]["item_name"] for index in unresolved])
                listing_products = [
                    {"icon_url": found.get(entries[index]["item_name"], "")}
                    for index in unresolved]
                await attach_prepared_emojis(db, guild_id, listing_products,
                                             application_id=application_id)
                for index, product in zip(unresolved, listing_products):
                    products[index]["app_emoji"] = product.get("app_emoji") or ""
    except Exception:
        # An unprepared/unreadable mapping is an ordinary state, never a
        # reason for Inventory to fail or to start preparing.
        pass
    for entry, product in zip(entries, products):
        entry["app_emoji"] = (product.get("app_emoji") or "").strip()


async def _decorate(guild_id: int, items: list[dict], *,
                    application_id=None) -> list[dict]:
    """Attach catalog metadata + sort rarity-first."""
    out = []
    for it in items:
        catalog = await get_catalog_entry(guild_id, it["item_name"])
        out.append({
            **it,
            "icon_url": catalog["icon_url"],
            "rarity": catalog["rarity"],
            "_sort": item_sort_key(
                catalog["rarity"], catalog["value_currency"],
                catalog["value_amount"]),
        })
    await _attach_prepared_app_emojis(guild_id, out, application_id=application_id)
    out.sort(key=lambda x: (x["_sort"], x["item_name"]), reverse=True)
    return out


async def load_wallet_snapshot(guild_id: int, user_id: int) -> dict:
    """
    Everything the hub shows, in one place. Kept as a plain function
    (not a view method) so every panel can refresh from the same
    source after an action mutates state.
    """
    await cleanup_unowned_title(guild_id, user_id)

    items = await get_inventory(guild_id, user_id, include_empty=False)
    total_items = sum(int(it["quantity"] or 0) for it in items)

    state = await get_streak_state(guild_id, user_id)
    currency = await get_currency_config(guild_id)

    return {
        "coins": await get_balance(guild_id, user_id, currency="balance"),
        "diamonds": await get_balance(guild_id, user_id, currency="diamonds"),
        "items": items,
        "total_items": total_items,
        "streak": state["streak"],
        "claimed_today": state["claimed_today"],
        "seconds_remaining": state["seconds_remaining"],
        "currency": currency,
    }


def split_by_tab(items: list[dict]) -> dict:
    return {
        TAB_ITEMS: [it for it in items
                    if it["item_type"] not in (POTION_ITEM_TYPE, TITLE_ITEM_TYPE, PRESTIGE_ITEM_TYPE)
                    and str(it.get("category") or (it.get("metadata") or {}).get("category") or "").lower() not in ("color", "colors")
                    and it["item_type"] != PRESTIGE_ITEM_TYPE],
        TAB_COLORS: [it for it in items
                     if str(it.get("category") or (it.get("metadata") or {}).get("category") or "").lower() in ("color", "colors")
                     and it["item_type"] != PRESTIGE_ITEM_TYPE],
        TAB_POTIONS: [it for it in items
                      if it["item_type"] == POTION_ITEM_TYPE],
        TAB_TITLES: [it for it in items
                     if it["item_type"] == TITLE_ITEM_TYPE],
        TAB_PRESTIGE: [it for it in items
                       if it["item_type"] == PRESTIGE_ITEM_TYPE],
    }


# ─── Base view ──────────────────────────────────────────────────────────

class WalletBaseView(discord.ui.View):
    """
    Shared ownership guard + timeout behaviour for every wallet panel.
    interaction_check runs before any component callback, so the
    per-callback code never has to repeat the owner check — one
    guard, impossible to forget on a new button.
    """

    def __init__(self, guild_id: int, user_id: int):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.guild_id = guild_id
        self.user_id = user_id
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if (interaction.user.id != self.user_id or
                getattr(interaction, "guild_id", self.guild_id) != self.guild_id):
            await interaction.response.send_message(
                "This is not your wallet — run `/wallet` to open your own.",
                ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                # Ephemeral messages expire on their own; a failed edit
                # here is cosmetic and must never raise into the loop.
                pass


# ─── Hub ────────────────────────────────────────────────────────────────

def build_hub_embed(snap: dict) -> discord.Embed:
    """
    NERO-branded wallet card. The bot name, not the member name, sits
    in the title (the member identity is still shown via set_author so
    ownership is unambiguous). Layout inspiration comes from Tatsu's
    wallet card — a strong wordmark, two currencies stacked vertically,
    summary stats below — but the color palette, typography, field
    layout and labels are our own.
    """
    cc = snap["currency"]["coins"]
    cd = snap["currency"]["diamonds"]

    embed = discord.Embed(
        title="✦ WALLET ✦",
        color=WALLET_COLOR)
    embed.set_author(name="NERO")

    # Currency block — vertical stack, the visual focus of the card.
    coins_line = f"{cc['emoji']} **{snap['coins']:,}** {cc['name']}"
    diamonds_line = f"{cd['emoji']} **{snap['diamonds']:,}** {cd['name']}"
    embed.add_field(
        name="Currency",
        value=f"{coins_line}\n{diamonds_line}",
        inline=False)

    # Summary stats in one row.
    if snap["claimed_today"]:
        streak_value = (f"Day **{snap['streak']}** · next in "
                        f"{format_remaining(snap['seconds_remaining'])}")
    elif snap["streak"]:
        streak_value = f"Day **{snap['streak']}** · ready to claim"
    else:
        streak_value = "Ready to start"

    embed.add_field(
        name="Items",
        value=f"**{snap['total_items']:,}**", inline=True)
    embed.add_field(
        name="Streak",
        value=streak_value, inline=True)

    return embed


class WalletHubView(WalletBaseView):
    def __init__(self, guild_id: int, user_id: int, claimed_today: bool):
        super().__init__(guild_id, user_id)
        # The streak button reflects live state before it is ever
        # clicked: nothing to claim reads as a muted secondary button,
        # a ready claim is a green call to action. The member can
        # still open it either way to see their timer and bonus.
        self.streak_button.style = (
            discord.ButtonStyle.secondary if claimed_today
            else discord.ButtonStyle.success)

    @discord.ui.button(label="Streak", emoji="🔥", row=0)
    async def streak_button(self, interaction: discord.Interaction,
                            button: discord.ui.Button):
        await open_streak_panel(interaction, self.guild_id, self.user_id)

    @discord.ui.button(label="Inventory", emoji="🎒",
                       style=discord.ButtonStyle.primary, row=0)
    async def inventory_button(self, interaction: discord.Interaction,
                               button: discord.ui.Button):
        await open_inventory_panel(
            interaction, self.guild_id, self.user_id, TAB_ITEMS)

    @discord.ui.button(label="Receipts", emoji="🧾",
                       style=discord.ButtonStyle.secondary, row=1)
    async def receipts_button(self, interaction: discord.Interaction,
                              button: discord.ui.Button):
        await open_receipts_panel(
            interaction, self.guild_id, self.user_id, "balance", 0)

    @discord.ui.button(label="Vote", emoji="🗳️",
                       style=discord.ButtonStyle.secondary, row=1,
                       disabled=True)
    async def vote_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button):
        # Vote is a planned feature. The slot is reserved and disabled
        # so the hub's final layout is visible without shipping a
        # half-feature or a button that lies.
        await interaction.response.defer()


async def render_hub(interaction: discord.Interaction, guild_id: int,
                     user_id: int, *, first: bool = False):
    snap = await load_wallet_snapshot(guild_id, user_id)
    embed = build_hub_embed(snap)
    view = WalletHubView(guild_id, user_id, snap["claimed_today"])

    if first:
        await interaction.response.send_message(
            embed=embed, view=view, ephemeral=True)
        view.message = await interaction.original_response()
    else:
        await interaction.response.edit_message(embed=embed, view=view)
        view.message = interaction.message


# ─── Streak ─────────────────────────────────────────────────────────────

STREAK_STAGE_FILENAMES = {
    1: "streak_2.gif",
    2: "streak_3.gif",
    3: "streak_4.gif",
    4: "streak_5.gif",
    5: "streak_6.gif",
    6: "streak_7.gif",
}
STREAK_ASSET_DIR = Path(__file__).resolve().parents[1] / "assets" / "streak"


def streak_stage_path(stage: int, asset_dir: Path | None = None) -> Path | None:
    stage = min(6, max(1, int(stage)))
    path = (asset_dir or STREAK_ASSET_DIR) / STREAK_STAGE_FILENAMES[stage]
    return path if path.is_file() and path.stat().st_size > 0 else None


def _apply_stage_image(embed: discord.Embed, stage: int) -> None:
    filename = STREAK_STAGE_FILENAMES[min(6, max(1, int(stage)))]
    if streak_stage_path(stage):
        embed.set_image(url=f"attachment://{filename}")


def build_streak_embed(preview: dict, currency: dict,
                       member_name: str | None = None) -> discord.Embed:
    """Private current-state/next-claim panel with the active stage GIF."""
    cc = currency["coins"]
    stage = int(preview.get("stage") or min(6, max(1, preview.get("next_streak", 1))))
    embed = discord.Embed(title="🔥 STREAK", color=STREAK_COLOR)
    if member_name:
        embed.set_author(name=f"{member_name} · Streak")
    _apply_stage_image(embed, stage)

    if preview.get("broken"):
        last_date = preview.get("last_claim_date") or "Unknown"
        elapsed = preview.get("days_since_last_claim")
        elapsed_text = f"{elapsed} Cairo calendar days" if elapsed is not None else "unknown"
        embed.description = (
            "Your Streak is **broken** because a full Cairo calendar day was missed. "
            "Your next successful claim starts at **Stage 1**."
        )
        embed.add_field(name="Current Streak", value="**0 days**", inline=True)
        embed.add_field(name="Last successful claim", value=last_date, inline=True)
        embed.add_field(name="Days since last claim", value=elapsed_text, inline=True)
        return embed

    if preview["claimed_today"]:
        embed.add_field(name="Current Streak",
                        value=f"**{preview['streak']} days** · Stage **{stage}**", inline=True)
        embed.add_field(name="Daily Reward", value="Already claimed today", inline=True)
        embed.add_field(name="Next claim", value=f"**{format_remaining(preview['seconds_remaining'])}**", inline=True)
        return embed

    daily_low = int(preview.get("daily_min", 0))
    daily_high = int(preview.get("daily_max", 0))
    total_low = int(preview.get("next_total_min", daily_low))
    total_high = int(preview.get("next_total_max", daily_high))
    bonus_low = int(preview.get("next_bonus_min", preview.get("next_bonus", 0)) or 0)
    bonus_high = int(preview.get("next_bonus_max", preview.get("next_bonus", 0)) or 0)
    embed.add_field(
        name="Current Streak",
        value=f"**{preview['streak']} days**" if preview["streak"] else "**0 days**",
        inline=True)
    embed.add_field(
        name="Next Claim",
        value=f"Day **{preview['next_streak']}** · Stage **{stage}**",
        inline=True)
    if preview.get("v2_enabled"):
        reward_text = (f"{daily_low:,}–{daily_high:,}" if daily_low != daily_high
                       else f"{daily_high:,}")
        embed.add_field(
            name=f"Stage {stage} Reward · before Prestige",
            value=f"{cc['emoji']} **{reward_text}** {cc['name']}",
            inline=True)
        if preview.get("last_claim_date"):
            embed.set_footer(text=f"Last successful claim: {preview['last_claim_date']} · Africa/Cairo")
        return embed
    embed.add_field(
        name="Daily Rewards · Base roll",
        value=f"{cc['emoji']} **{daily_low:,}–{daily_high:,}** {cc['name']}",
        inline=True)
    bonus_text = (f"{bonus_low:,}–{bonus_high:,}" if bonus_low != bonus_high
                  else f"{bonus_high:,}")
    embed.add_field(
        name="Current legacy Streak bonus",
        value=f"+**{bonus_text}** {cc['name']} · before Prestige",
        inline=True)
    embed.add_field(
        name="Estimated total · pre-Prestige",
        value=f"{cc['emoji']} **{total_low:,}–{total_high:,}** {cc['name']}",
        inline=True)
    if preview.get("last_claim_date"):
        embed.set_footer(text=f"Last successful claim: {preview['last_claim_date']} · Africa/Cairo")
    return embed


def build_claim_embed(result: dict, currency: dict,
                      member_name: str | None = None,
                      public_copy_sent: bool | None = None) -> discord.Embed:
    """Claim receipt whose pre-Prestige breakdown exactly reconciles to credit."""
    cc = currency["coins"]
    credited = int(result.get("credited_total", result["amount"]))
    base = int(result["base"])
    bonus = int(result.get("streak_bonus") or 0)
    subtotal = int(result.get("pre_prestige_total", base + bonus))
    multiplier = float(result.get("multiplier", 1.0))
    name = member_name or result.get("member_name") or "Member"
    mention = (f"<@{int(result['user_id'])}>" if result.get("user_id") else "")
    identity = f"{name} · {mention}" if mention else name
    embed = discord.Embed(
        title="🔥 Daily Streak Reward",
        description=f"{identity} claimed their daily Streak reward.",
        color=STREAK_COLOR,
    )
    if result.get("v2_enabled"):
        embed.add_field(
            name=f"Stage {result['stage']} Reward",
            value=f"{cc['emoji']} **{base:,}** {cc['name']} · before Prestige",
            inline=True,
        )
        embed.add_field(
            name="Reward calculation",
            value=(f"Stage reward {base:,} × Prestige ×{multiplier:g} → "
                   f"**{credited:,} {cc['name']} credited**"),
            inline=False,
        )
    else:
        embed.add_field(
            name="Daily Rewards",
            value=f"{cc['emoji']} **{base:,}** {cc['name']} (base roll)",
            inline=True,
        )
        embed.add_field(
            name=f"Streak Bonus · Stage {result['stage']}",
            value=f"+**{bonus:,}** {cc['name']}",
            inline=True,
        )
        embed.add_field(
            name="Reward calculation",
            value=(f"({base:,} + {bonus:,}) = {subtotal:,} before Prestige\n"
                   f"Prestige ×{multiplier:g} → **{credited:,} {cc['name']} credited**"),
            inline=False,
        )
    embed.add_field(
        name="Current Streak",
        value=f"Day **{result['streak']}** · Stage **{result['stage']}**",
        inline=True,
    )
    embed.add_field(
        name="Next claim",
        value=f"**{format_remaining(result['next_reset_seconds'])}**",
        inline=True,
    )
    if public_copy_sent is False:
        embed.add_field(
            name="Public receipt",
            value="The configured channel was unavailable; your reward is still credited.",
            inline=False,
        )
    _apply_stage_image(embed, int(result["stage"]))
    return embed


def build_public_only_ack_embed(result: dict, public_copy_sent: bool,
                                currency: dict) -> discord.Embed:
    """Private Wallet-panel acknowledgement when the guild selected Public only."""
    cc = currency["coins"]
    credited = int(result.get("credited_total", result["amount"]))
    embed = discord.Embed(title="🔥 Streak claim complete", color=STREAK_COLOR)
    if public_copy_sent:
        embed.description = (
            f"**{credited:,} {cc['name']}** credited. The full receipt was posted "
            "in the configured channel."
        )
    else:
        embed.description = (
            f"**{credited:,} {cc['name']}** credited, but the configured receipt "
            "channel could not be reached. No alternate channel was used."
        )
    embed.add_field(name="Current Streak",
                    value=f"Day **{result['streak']}** · Stage **{result['stage']}**", inline=True)
    embed.add_field(name="Next claim",
                    value=f"**{format_remaining(result['next_reset_seconds'])}**", inline=True)
    _apply_stage_image(embed, int(result["stage"]))
    return embed


def build_streak_already_claimed_embed(seconds_remaining: int,
                                       preview: dict,
                                       currency: dict) -> discord.Embed:
    """Rendered if Claim loses a race (e.g. claimed from another entry point)."""
    embed = discord.Embed(
        title="🔥 STREAK",
        description="Already claimed today.",
        color=STREAK_COLOR)
    embed.add_field(name="Current Streak",
                    value=f"Day **{preview['streak']}** · Stage **{preview.get('stage', 1)}**", inline=True)
    embed.add_field(name="Next claim",
                    value=f"**{format_remaining(seconds_remaining)}**", inline=True)
    _apply_stage_image(embed, int(preview.get("stage") or 1))
    return embed


def _stage_file(stage: int) -> discord.File | None:
    path = streak_stage_path(stage)
    if path is None:
        return None
    try:
        return discord.File(str(path), filename=STREAK_STAGE_FILENAMES[min(6, max(1, int(stage)))])
    except (OSError, ValueError):
        return None


async def send_public_claim_receipt(bot, result: dict, currency: dict) -> bool:
    """Render a separate public copy of the already-calculated claim result.

    Returns True only when the receipt was actually delivered. Every reason it
    can fail is logged: the caller distinguishes "credited + delivered" from
    "credited + not delivered", and silently returning False left operators
    with no way to tell "no channel configured" from "Discord rejected it".
    """
    if not result.get("receipt_public"):
        return False
    channel_id = result.get("receipt_channel_id")
    if not channel_id:
        # Reachable from settings saved before the channel requirement below
        # existed (validation now rejects the combination at save time).
        print(f"[STREAK] public receipt NOT sent for guild={result.get('guild_id')} "
              f"user={result.get('user_id')}: Public/Both is configured but no "
              f"receipt channel is stored. Set one in Dashboard > Economy > Streak.")
        return False
    try:
        channel = bot.get_channel(int(channel_id))
        if channel is None:
            channel = await bot.fetch_channel(int(channel_id))
    except Exception as exc:
        print(f"[STREAK] public receipt NOT sent for guild={result.get('guild_id')}: "
              f"channel {channel_id} could not be resolved "
              f"({type(exc).__name__}: {exc}). Claim remains credited.")
        return False
    guild = getattr(channel, "guild", None)
    if guild is None or int(guild.id) != int(result.get("guild_id", 0)):
        print(f"[STREAK] public receipt NOT sent: channel {channel_id} does not "
              f"belong to guild {result.get('guild_id')}. Claim remains credited.")
        return False
    # Check the permission up front so a Forbidden produces an actionable log
    # line instead of a generic send failure.
    try:
        me = getattr(guild, "me", None)
        perms = getattr(me, "guild_permissions", None)
        if perms is not None and not perms.send_messages:
            print(f"[STREAK] public receipt NOT sent: bot lacks Send Messages in "
                  f"channel {channel_id} (guild={result.get('guild_id')}). "
                  f"Claim remains credited.")
            return False
    except Exception:
        pass  # never block delivery on a permission *probe*
    try:
        embed = build_claim_embed(result, currency)
        file = _stage_file(int(result["stage"]))
        kwargs = {"embed": embed, "allowed_mentions": discord.AllowedMentions.none()}
        if file is not None:
            kwargs["file"] = file
        await channel.send(**kwargs)
        return True
    except Exception as exc:
        print(f"[STREAK] public receipt delivery FAILED for guild={result.get('guild_id')} "
              f"channel={channel_id} ({type(exc).__name__}: {exc}). "
              f"Claim remains credited.")
        return False


class StreakPanelView(WalletBaseView):
    def __init__(self, guild_id: int, user_id: int, can_claim: bool):
        super().__init__(guild_id, user_id)
        self.claim_button.disabled = not can_claim

    @discord.ui.button(label="Claim", emoji="🔥",
                       style=discord.ButtonStyle.success)
    async def claim_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button):
        # Acknowledge the component before DB/Prestige work; the original
        # Wallet/Streak message is already private and remains private.
        await interaction.response.defer()
        currency = await get_currency_config(self.guild_id)
        try:
            result = await perform_streak_claim(
                interaction.client, self.guild_id, self.user_id,
                member=interaction.user)
        except DailyAlreadyClaimed as e:
            for child in self.children:
                child.disabled = True
            preview = await get_streak_preview(self.guild_id, self.user_id)
            await interaction.edit_original_response(
                embed=build_streak_already_claimed_embed(
                    e.seconds_remaining, preview, currency),
                view=self,
                attachments=list(getattr(interaction.message, "attachments", [])),
            )
            return
        except Exception as exc:
            # The reward transaction rolls back on a failed credit. Keep the
            # button available so the member can retry after the problem clears.
            print(f"[STREAK] claim failed and rolled back (guild={self.guild_id} user={self.user_id}): {exc}")
            await interaction.edit_original_response(
                embed=discord.Embed(
                    title="Streak claim not completed",
                    description="The reward could not be processed. No claim was recorded; please try again.",
                    color=0xE74C3C),
                view=self,
                attachments=list(getattr(interaction.message, "attachments", [])),
            )
            return

        result["guild_id"] = self.guild_id
        public_sent = None
        if result.get("receipt_public"):
            public_sent = await send_public_claim_receipt(
                interaction.client, result, currency)

        for child in self.children:
            child.disabled = True
        if result.get("receipt_private"):
            receipt = build_claim_embed(
                result, currency, member_name=interaction.user.display_name,
                public_copy_sent=public_sent)
        else:
            receipt = build_public_only_ack_embed(
                result, public_copy_sent=bool(public_sent), currency=currency)
        await interaction.edit_original_response(
            embed=receipt,
            view=self,
            attachments=list(getattr(interaction.message, "attachments", [])),
        )

    @discord.ui.button(label="Back", emoji="◀",
                       style=discord.ButtonStyle.secondary)
    async def back_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button):
        await render_hub(interaction, self.guild_id, self.user_id)


async def open_streak_panel(interaction: discord.Interaction,
                            guild_id: int, user_id: int,
                            *, first: bool = False):
    """
    Opens the streak panel. Used by BOTH the Wallet Streak button
    (first=False → edit_message) and the /streak slash command
    (first=True → send_message as a fresh ephemeral message). There
    is exactly ONE render path and ONE view for streak; the command
    and the button are identical surfaces.
    """
    preview = await get_streak_preview(guild_id, user_id)
    currency = await get_currency_config(guild_id)
    view = StreakPanelView(
        guild_id, user_id, can_claim=not preview["claimed_today"])
    member_name = getattr(interaction.user, "display_name", None)
    embed = build_streak_embed(preview, currency, member_name=member_name)
    stage = int(preview.get("stage") or 1)
    file = _stage_file(stage)
    if first:
        kwargs = {"embed": embed, "view": view, "ephemeral": True}
        if file is not None:
            kwargs["file"] = file
        await interaction.response.send_message(**kwargs)
        view.message = await interaction.original_response()
    else:
        prior = [
            attachment for attachment in getattr(interaction.message, "attachments", [])
            if attachment.filename not in set(STREAK_STAGE_FILENAMES.values())
        ]
        attachments = prior + ([file] if file is not None else [])
        await interaction.response.edit_message(
            embed=embed, view=view, attachments=attachments)
        view.message = interaction.message


# ─── Inventory ──────────────────────────────────────────────────────────
#
# ONE template, six tabs. The embed carries exactly what the agreed panel
# specified — author line, description lines, colour, footer — and
# nothing else: a title or extra fields would compete with the item list
# that IS the panel. (The Equipped tab is the one exception: its two
# slot fields ARE the content.)
#
# Every value is live (bot account name, member account username,
# guild-configured currency names/icons, real inventory rows); none of
# it is a sample. Prepared Shop emoji are resolved READ-ONLY; an
# unprepared icon is an ordinary state (legacy custom emoji, then the
# rarity glyph). A raw http(s) URL is never emitted as inline content.

def _inventory_author_icon(user) -> str:
    """The invoking member's avatar, or the configured Author Icon URL.

    The panel's author line names the member whose Inventory it is, so their
    own avatar belongs there. `INVENTORY_AUTHOR_ICON` stays the configured
    fallback and is unchanged: it is used whenever the member has no usable
    avatar URL (a DM context, a partial user, a webhook author), so the panel
    never loses its author image. `display_avatar` is preferred because it is
    never None in discord.py and already resolves guild/preset avatars; the
    plain `avatar`/`default_avatar` properties are tried next.
    """
    for attr in ("display_avatar", "avatar", "default_avatar"):
        candidate = getattr(user, attr, None)
        url = getattr(candidate, "url", None)
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            return url
    return INVENTORY_AUTHOR_ICON


def _brand_inventory(embed: discord.Embed, interaction, tab: str,
                     footer: str | None = None) -> None:
    """Author line + branded footer, exactly as agreed.

    The six-tab panel passes NO footer suffix: the agreed template's footer
    is the branded line alone (no `Page n/m`, no coverage note). The item
    detail panel still passes a short descriptor, which is unchanged
    behaviour from before this repair.
    """
    bot_user = getattr(getattr(interaction, "client", None), "user", None)
    bot_name = getattr(bot_user, "name", None) or "Nilive"
    user = getattr(interaction, "user", None)
    # The member's actual ACCOUNT name first, exactly as the original
    # _inventory_identity() did — a nick is not an identity.
    username = getattr(user, "name", None) or getattr(user, "display_name", None) or "Inventory"
    embed.color = INVENTORY_COLOR
    embed.set_author(name=f"{bot_name}: {TAB_AUTHOR_WORD[tab]} {username}"[:256],
                     icon_url=_inventory_author_icon(user))
    text = f"{INVENTORY_FOOTER_TEXT} · {footer}" if footer else INVENTORY_FOOTER_TEXT
    embed.set_footer(text=text[:2048], icon_url=INVENTORY_FOOTER_ICON)


def _role_entry_is_equipped(entry: dict, equipped_role: str | None) -> bool:
    if not equipped_role:
        return False
    if equipped_role.startswith(("i:", "h:")):
        return entry.get("entry_key") == equipped_role
    return not entry.get("timed") and entry.get("item_name") == equipped_role


# A list row's name column is capped at 48 characters (with a trailing
# ellipsis) exactly as the original implementation did, so one pathological
# name cannot blow the 4096-char description budget. Items are never
# dropped for it. Select options have their own, separate 100-char limit
# (Discord's hard cap on SelectOption.label) and are handled in
# InventoryItemSelect, not here.
LIST_NAME_LIMIT = 48


def _code_name(name: str, limit: int | None = None) -> str:
    """Item name inside an inline code span (the agreed decorated-row style).

    Discord renders inline code literally — markdown is inert there, so
    markdown-escaping would only leak backslashes. Only the code-span
    delimiters themselves need neutralising; mentions are likewise inert
    inside code and are left untouched so copy/paste stays clean.

    `limit` truncates with a trailing ellipsis; list rows pass
    LIST_NAME_LIMIT (48), detail titles pass nothing.
    """
    clean = " ".join((name or "").split()).replace("`", "'")
    if limit is not None and len(clean) > limit:
        clean = clean[:max(1, limit - 1)].rstrip() + "…"
    return clean or "—"


def _expiry_dt(entry: dict):
    if not entry.get("timed"):
        return None
    from utils.timed_ownership import parse_time
    return parse_time(entry.get("expires_at"))


def _entry_emoji(item: dict) -> str:
    return _item_display(item, _rarity_glyph(item["rarity"]))


def _is_equipped_entry(it: dict, equipped_role: str | None,
                       equipped_title_name: str | None) -> bool:
    if is_role_equippable_entry(it) and _role_entry_is_equipped(it, equipped_role):
        return True
    return (it["item_type"] == TITLE_ITEM_TYPE and it["item_name"] == equipped_title_name)


def _inventory_line(emoji: str, quantity, name, suffix: str | None = None) -> str:
    """`> - {emoji} • ` {quantity} ` • ` {name} `` — the agreed row template."""
    line = (f"> - {emoji} • ` {int(quantity or 0):,} ` • "
            f"` {_code_name(name, LIST_NAME_LIMIT)} `")
    if suffix:
        line += f" • {suffix}"
    return line


def _prestige_row(it: dict) -> str:
    emoji = _entry_emoji(it)
    tier = _prestige_tier_of(it)
    tier_s = f"Prestige {_prestige_tier_label(tier)}" if tier else "Prestige"
    equipped = _prestige_is_equipped(it)
    status = "*✅ Equipped*" if equipped else "*Not equipped*"
    return _inventory_line(emoji, it.get("quantity"), it["item_name"], f"{tier_s} · {status} · *{_rarity_label(it['rarity'])}*")


def _entry_notes(it: dict, tab: str, equipped_role: str | None,
                 equipped_title_name: str | None) -> str:
    """The trailing decoration of one row: effect, ownership, rarity, expiry.

    Rarity and the equipped/ownership mark are data the member needs; the
    expiry is a relative Discord timestamp (rendered by the client, never
    a raw database string). All of it sits OUTSIDE the inline-code spans so
    Discord still parses the mention/timestamp tokens.
    """
    notes = []
    if tab == TAB_PRESTIGE:
        equipped = _prestige_is_equipped(it)
        notes.append("*✅ Equipped*" if equipped else "*Not equipped*")
        tier = _prestige_tier_of(it)
        if tier:
            notes.insert(0, f"Prestige {_prestige_tier_label(tier)}")
    elif tab == TAB_POTIONS:
        notes.append(describe_potion(it.get("metadata")))
        if not potion_is_usable(it.get("metadata")):
            notes.append("*Setup needed*")
    elif _is_equipped_entry(it, equipped_role, equipped_title_name):
        notes.append("*✅ Equipped*")
    notes.append(f"*{_rarity_label(it['rarity'])}*")
    expiry = _expiry_dt(it)
    if expiry is not None:
        notes.append(f"expires {discord.utils.format_dt(expiry, 'R')}")
    elif it.get("timed"):
        notes.append("expires *unknown*")
    return " · ".join(notes)


def _color_row(it: dict, equipped_role: str | None,
               equipped_title_name: str | None) -> str:
    """Colors row: the role is rendered as a real mention pill.

    `<@&id>` only becomes a pill outside inline code, so the name column is
    the mention itself. A role entry with no resolvable role id falls back
    to the plain row rather than inventing an id.
    """
    role_id = it.get("role_id") or (it.get("metadata") or {}).get("role_id")
    if not role_id:
        return _product_row(it, TAB_COLORS, equipped_role, equipped_title_name)
    try:
        mention = f"<@&{int(role_id)}>"
    except (TypeError, ValueError):
        return _product_row(it, TAB_COLORS, equipped_role, equipped_title_name)
    emoji = _entry_emoji(it)
    line = f"> - {emoji} • ` {int(it.get('quantity') or 0):,} ` • {mention}"
    return f"{line} • {_entry_notes(it, TAB_COLORS, equipped_role, equipped_title_name)}"


def _product_row(it: dict, tab: str, equipped_role: str | None,
                 equipped_title_name: str | None) -> str:
    """One inventory line: prepared emoji + quantity + backticked name + notes."""
    return _inventory_line(
        _entry_emoji(it), it.get("quantity"), it["item_name"],
        _entry_notes(it, tab, equipped_role, equipped_title_name))


async def currency_balance_rows(guild_id: int, user_id: int) -> list[dict]:
    """Real configured currency balances, read through the economy API.

    Names/icons come from the guild's currency configuration (never a
    hardcoded label) and the amount from get_balance() (never an
    inventory_items row — a balance is not an owned item).
    """
    currency = await get_currency_config(guild_id)
    defaults = {"balance": DEFAULT_COIN_EMOJI, "diamonds": DEFAULT_DIAMOND_EMOJI}
    rows = []
    for currency_key in ("balance", "diamonds"):
        info = for_currency(currency, currency_key)
        emoji = (info["emoji"] or "").strip()
        # A URL is never valid inline content; the module default is the
        # honest glyph for a currency whose icon is misconfigured.
        if emoji.lower().startswith(("http://", "https://")):
            emoji = defaults[currency_key]
        rows.append({
            "emoji": emoji or defaults[currency_key],
            "name": info["name"],
            "quantity": await get_balance(guild_id, user_id, currency=currency_key),
        })
    return rows


ACTIVE_EFFECT_LINES = 5


def _active_effect_lines(effects: list[dict] | None) -> list[str]:
    """Running XP boosts as `multiplier · ends <relative time>` lines.

    `effects` is utils.potion_engine.get_active_effects(): the unexpired
    leveling_active_boosts rows, i.e. exactly what XP math reads. The engine
    applies the HIGHEST running multiplier (boosts never add up), so the
    strongest one is listed first and marked as the one in force.
    """
    from utils.timed_ownership import parse_time
    ordered = sorted(effects or [],
                     key=lambda fx: (-float(fx.get("multiplier") or 0),
                                     str(fx.get("expires_at") or "")))
    lines = []
    for index, fx in enumerate(ordered[:ACTIVE_EFFECT_LINES]):
        expiry = parse_time(fx.get("expires_at"))
        ends = discord.utils.format_dt(expiry, "R") if expiry else "*unknown*"
        line = f"**{float(fx.get('multiplier') or 0):g}× XP** · ends {ends}"
        if index == 0 and len(ordered) > 1:
            line += " · *in effect*"
        lines.append(line)
    if len(ordered) > ACTIVE_EFFECT_LINES:
        lines.append(f"…and {len(ordered) - ACTIVE_EFFECT_LINES} more")
    return lines


PENDING_REWARD_LINES = 3


def _pending_reward_note(pending: list[dict] | None) -> str:
    """Earned rewards that are waiting for a name clash to clear.

    utils.pending_rewards rows. Shown so a member who completed a mission can
    see the reward was kept, why it has not arrived, and what frees it.
    """
    if not pending:
        return ""
    lines = ["-# ⏳ Reward waiting — you own a different item with the same "
             "name. It arrives by itself once that item is used up or gone."]
    for row in pending[:PENDING_REWARD_LINES]:
        review = " — being checked by staff" if row.get("needs_review") else ""
        lines.append(f"-# • {row['label']}{review}")
    if len(pending) > PENDING_REWARD_LINES:
        lines.append(f"-# …and {len(pending) - PENDING_REWARD_LINES} more")
    return "\n\n" + "\n".join(lines)


def build_inventory_embed(tab: str, entries: list[dict],
                          equipped_role: str | None,
                          equipped_title_name: str | None,
                          *, slots: dict | None = None,
                          currency_rows: list[dict] | None = None,
                          active_effects: list[dict] | None = None,
                          pending_rewards: list[dict] | None = None) -> discord.Embed:
    embed = discord.Embed(color=INVENTORY_COLOR)
    # Potions tab only: what is running right now and when it ends, as a
    # trailing footnote of the description (same device as the History
    # coverage note). Shown even when the bag is empty — using the last
    # potion must not hide the effect it just started.
    effect_note = ""
    if tab == TAB_POTIONS and active_effects:
        effect_note = "\n\n" + "\n".join(
            ["-# 🧪 Active XP boost"]
            + [f"-# {line}" for line in _active_effect_lines(active_effects)])

    if tab == TAB_EQUIPPED:
        return _build_equipped_embed(embed, entries, equipped_role,
                                     equipped_title_name, slots)

    lines = []
    # Currency balances belong to the Items view only, are never
    # selectable, and never count toward INVENTORY_PAGE_SIZE.
    if tab == TAB_ITEMS:
        for row in currency_rows or []:
            lines.append(_inventory_line(row["emoji"], row["quantity"], row["name"]))

    if not entries and not lines:
        empty = {
            TAB_ITEMS: "No items yet — check the server shop.",
            TAB_COLORS: "No colors yet — check the server shop.",
            TAB_POTIONS: "No potions yet — check the server shop.",
            TAB_TITLES: "No titles yet — check the server shop.",
            TAB_PRESTIGE: "No prestige yet — earn I–V in the shop or boost for VI.",
        }[tab]
        embed.description = empty + effect_note + _pending_reward_note(pending_rewards)
        return embed

    # No thumbnail here, deliberately: the agreed panel is author line +
    # description lines + colour + footer, and none of the four standard
    # list tabs carried one in the original implementation (dbf772f /
    # 016186f). Per-item imagery belongs to the item-detail view.
    if tab == TAB_COLORS:
        lines.extend(_color_row(it, equipped_role, equipped_title_name)
                     for it in entries)
    elif tab == TAB_PRESTIGE:
        lines.extend(_prestige_row(it) for it in entries)
    else:
        lines.extend(_product_row(it, tab, equipped_role, equipped_title_name)
                     for it in entries)
    embed.description = ("\n".join(lines) + effect_note
                         + _pending_reward_note(pending_rewards))
    return embed


def _slot_row(marker: str, slot: dict | None) -> str:
    """One equipped slot as a `> -` row, the same shape as every other tab.

    The two equipped slots are the ONLY rows this view draws: the row
    carries the slot marker, the prepared Shop emoji (or the rarity glyph
    when nothing was prepared), the item name, rarity, the real role
    mention when there is one, and a relative expiry for timed holdings.
    Nothing else from the collection appears here.
    """
    if not slot:
        return f"> - {marker} • *Nothing equipped*"
    emoji = slot.get("emoji") or _rarity_glyph(slot.get("rarity") or "common")
    bits = [f"> - {marker} • {emoji} • ` {_code_name(slot['name'], LIST_NAME_LIMIT)} `"]
    if slot.get("rarity"):
        bits.append(f"*{_rarity_label(slot['rarity'])}*")
    if slot.get("mention"):
        bits.append(slot["mention"])
    if slot.get("expires") is not None:
        bits.append(f"expires {discord.utils.format_dt(slot['expires'], 'R')}")
    elif slot.get("timed"):
        bits.append("expires *unknown*")
    return " · ".join(bits)


def _build_equipped_embed(embed: discord.Embed, entries: list[dict],
                          equipped_role: str | None,
                          equipped_title_name: str | None,
                          slots: dict | None) -> discord.Embed:
    """The Equipped tab: the two worn slots as description rows.

    Deliberately NO embed fields and NO thumbnail, matching the agreed
    panel shape used by the other five tabs (author line + description +
    colour + footer). Only the currently equipped Role and Title are
    drawn -- never the wider collection, which lives in its own tabs.
    """
    slots = slots or {"role": None, "title": None}
    role_slot, title_slot = slots.get("role"), slots.get("title")

    if not role_slot and not title_slot:
        embed.description = (
            "Nothing equipped right now.\n"
            "Equip a role, a color or a title and it will appear here.")
        return embed

    # Both slots are always drawn once anything is worn, so the panel has a
    # stable shape and an empty slot says so instead of silently vanishing.
    rows = [_slot_row("🎭 **Role**", role_slot),
            _slot_row("🏷️ **Title**", title_slot)]
    embed.description = (
        "-# What you're wearing right now — your full collection lives in the other tabs.\n"
        + "\n".join(rows))
    return embed


def _select_description(it: dict, equipped: bool) -> str:
    if it.get("item_type") == PRESTIGE_ITEM_TYPE:
        tier = _prestige_tier_of(it)
        tier_s = f"Prestige {_prestige_tier_label(tier)}" if tier else "Prestige"
        bits = [tier_s, f"×{int(it['quantity'] or 0)}"]
        if _prestige_is_equipped(it):
            bits.append("Equipped")
        else:
            bits.append("Not equipped")
        bits.append(_rarity_label(it["rarity"]))
        return " · ".join(bits)[:100]
    bits = [f"×{int(it['quantity'] or 0)}", _rarity_label(it["rarity"])]
    expiry = _expiry_dt(it)
    if expiry is not None:
        bits.append(f"until {expiry.strftime('%Y-%m-%d')}")
    elif it.get("timed"):
        bits.append("timed")
    else:
        bits.append("Permanent")
    if equipped:
        bits.append("Equipped")
    return " · ".join(bits)[:100]


class InventoryItemSelect(discord.ui.Select):
    def __init__(self, guild_id: int, user_id: int, tab: str,
                 entries: list[dict], equipped_role: str | None,
                 equipped_title_name: str | None, page: int = 0):
        options = []
        for it in entries[:25]:
            name = it["item_name"]
            if it.get("item_type") == PRESTIGE_ITEM_TYPE:
                equipped = _prestige_is_equipped(it)
            else:
                equipped = _is_equipped_entry(it, equipped_role, equipped_title_name)
            # Discord caps SelectOption.label at 100 chars. This is a
            # SEPARATE limit from the 48-char list-row column: a select
            # label is plain text, so the row ellipsis does not apply.
            options.append(discord.SelectOption(
                label=" ".join(str(name).split())[:100] or "—",
                description=_select_description(it, equipped),
                value=it.get("entry_key") or name[:100],
                # The product's OWN prepared emoji, the same one the
                # action entries of a published Shop use. Empty until
                # prepared — never a substituted stand-in.
                emoji=as_partial_emoji(it.get("app_emoji") or "")))
        super().__init__(
            placeholder=f"Select a {TAB_META[tab]['singular']}…",
            options=options or [discord.SelectOption(label="—", value="—")],
            disabled=not options)
        self.guild_id = guild_id
        self.user_id = user_id
        self.tab = tab
        self.page = page

    async def callback(self, interaction: discord.Interaction):
        await open_item_panel(
            interaction, self.guild_id, self.user_id,
            self.tab, self.values[0], page=self.page)


class InventoryView(WalletBaseView):
    def __init__(self, guild_id: int, user_id: int, tab: str,
                 entries: list[dict], equipped_role: str | None,
                 equipped_title_name: str | None, page: int = 0, pages: int = 1):
        super().__init__(guild_id, user_id)
        self.tab = tab
        self.page = page
        if tab != TAB_HISTORY:
            self.add_item(InventoryItemSelect(
                guild_id, user_id, tab, entries,
                equipped_role, equipped_title_name, page))
        for key in (TAB_ITEMS, TAB_COLORS, TAB_POTIONS, TAB_TITLES, TAB_PRESTIGE, TAB_EQUIPPED, TAB_HISTORY):
            self.add_item(InventoryTabButton(key, active=(key == tab)))
        self.add_item(InventoryBackButton())
        if page > 0 or page + 1 < pages:
            if page > 0:
                self.add_item(HistoryPageButton(-1))
            if page + 1 < pages:
                self.add_item(HistoryPageButton(1))


class InventoryTabButton(discord.ui.Button):
    def __init__(self, tab: str, active: bool):
        meta = TAB_META[tab]
        # Custom emoji strings like <:name:id> must be parsed to PartialEmoji;
        # an unavailable emoji must not break the view (fallback to None).
        raw_emoji = meta.get("emoji", "")
        try:
            parsed_emoji = as_partial_emoji(raw_emoji) if raw_emoji else None
        except Exception:
            parsed_emoji = None
        super().__init__(
            label=meta["smallcaps"], emoji=parsed_emoji if parsed_emoji is not None else None,
            row=1 if tab in (TAB_ITEMS, TAB_COLORS, TAB_POTIONS) else 2,
            style=(discord.ButtonStyle.primary if active
                   else discord.ButtonStyle.secondary),
            disabled=active)
        self.tab = tab
        # If raw was a custom token but parsing failed (unavailable), keep label only.
        if raw_emoji and parsed_emoji is None and raw_emoji.startswith("<"):
            # No emoji, but button still functional — don't raise.
            pass

    async def callback(self, interaction: discord.Interaction):
        view: InventoryView = self.view
        await open_inventory_panel(
            interaction, view.guild_id, view.user_id, self.tab)


class HistoryPageButton(discord.ui.Button):
    def __init__(self, direction: int):
        super().__init__(label="Previous" if direction < 0 else "Next",
                         style=discord.ButtonStyle.secondary, row=3)
        self.direction = direction

    async def callback(self, interaction: discord.Interaction):
        view: InventoryView = self.view
        await open_inventory_panel(interaction, view.guild_id, view.user_id,
                                   view.tab, page=view.page + self.direction)


class InventoryBackButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Back", emoji="◀", row=3,
                         style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        view: InventoryView = self.view
        await render_hub(interaction, view.guild_id, view.user_id)



# Arrows/moves shown in the History tab. Maps only KNOWN event types —
# anything else falls back to a neutral glyph rather than being hidden.
EVENT_GLYPHS = {
    "acquired": "📥",
    "equipped": "✨",
    "unequipped": "✖",
    "used": "🧪",
    # Display only: the member Drop action was removed, but rows it recorded
    # before that remain real history and keep their glyph.
    "dropped": "🗑️",
    "expired": "⏳",
    "reversed": "↩️",
    "ownership_reversed": "↩️",
    "restored": "♻️",
}


def _event_time(raw):
    """SQLite CURRENT_TIMESTAMP ('YYYY-MM-DD HH:MM:SS', UTC) → Discord relative
    timestamp; unparseable input is shown verbatim (never dropped)."""
    if not raw:
        return "unknown time"
    from datetime import datetime, timezone
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            parsed = datetime.strptime(str(raw)[:26], fmt)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return discord.utils.format_dt(parsed, "R")
        except ValueError:
            continue
    return discord.utils.escape_markdown(str(raw))[:40]


def _coverage_note(started) -> str:
    """One-line, factually bounded coverage statement for the History tab.

    `started` is `inventory_activity_settings.started_at` — the SQLite
    CURRENT_TIMESTAMP (UTC) written when the log table was first created.
    Nothing before that instant can exist, and several mutation paths are
    documented as unrecorded (INVENTORY_ACTIVITY_STATUS.md), so "partial
    coverage" is the accurate claim. An absent row says so instead of
    inventing a date.
    """
    if started:
        return f"-# Partial coverage · recording started {started} UTC"
    return "-# Partial coverage · recording start not recorded"


def build_history_embed(events, started):
    """Append-only activity log — reads as an audit trail, not as money.

    Only real, recorded events are rendered; unknown event types are shown
    with their raw (escaped) name rather than hidden or reinterpreted.

    The coverage statement is a trailing footnote of the DESCRIPTION, never
    part of the footer: the panel footer is the agreed branded line alone.
    """
    embed = discord.Embed(color=INVENTORY_COLOR)
    lines = []
    for event in events:
        raw_type = str(event.get("event_type") or "event").lower()
        glyph = EVENT_GLYPHS.get(raw_type, "•")
        name = _code_name(event.get("item_name") or "?")
        source = discord.utils.escape_mentions(discord.utils.escape_markdown(
            str(event.get("source") or "system")))[:40]
        kind = raw_type.replace("_", " ").title()[:40]
        qty = int(event.get("quantity") or 1)
        head = f"{glyph} **{kind}** · `{name}`"
        if qty > 1:
            head += f" **×{qty}**"
        head += f" · {source}"
        lines.append(f"{head}\n*{_event_time(event.get('created_at'))}*")
    body = ("\n\n".join(lines) if lines
            else "No recorded inventory activity yet.")
    embed.description = f"{body}\n\n{_coverage_note(started)}"
    return embed


def _equipped_slots(decorated_all, equipped, equipped_title_name):
    """Resolve the Role and Title equip slots against the FULL decorated
    inventory (not the page slice), so the Equipped view shows the truth
    even when the equipped entry is paged out."""
    role_slot = None
    if equipped:
        match = None
        role_key = equipped.get("entry_key")
        for it in decorated_all:
            if not is_role_equippable_entry(it):
                continue
            if role_key:
                if it.get("entry_key") == role_key:
                    match = it
                    break
            elif not it.get("timed") and it["item_name"] == equipped.get("item_name"):
                match = it
                break
        if match is not None:
            role_slot = {
                "name": match["item_name"],
                "emoji": _entry_emoji(match),
                "rarity": match.get("rarity"),
                "expires": _expiry_dt(match),
                "timed": bool(match.get("timed")),
                "mention": None,
            }
        else:
            # Equipped but not present in inventory (e.g. an admin removed
            # the stack) — still tell the truth about what is worn.
            role_slot = {
                "name": equipped.get("item_name") or "?",
                "emoji": None,
                "rarity": None,
                "expires": None,
                "timed": False,
                "mention": None,
            }
        role_id = equipped.get("role_id")
        if role_id:
            role_slot["mention"] = f"<@&{int(role_id)}>"
    title_slot = None
    if equipped_title_name:
        match = next(
            (it for it in decorated_all
             if it["item_type"] == TITLE_ITEM_TYPE
             and it["item_name"] == equipped_title_name), None)
        title_slot = {
            "name": equipped_title_name,
            "emoji": _entry_emoji(match) if match else None,
            "rarity": match.get("rarity") if match else None,
            "expires": None,
            "timed": False,
            "mention": None,
        }
    return {"role": role_slot, "title": title_slot}


def _is_emoji_rejection(exc: BaseException) -> bool:
    """True when Discord refused the payload solely over a custom emoji.

    A malformed token never reaches Discord (`as_partial_emoji` drops it), but
    a *well-formed* token for a deleted or unreachable emoji does. Discord
    answers `Invalid emoji` / code 10014, and the whole panel is rejected with
    it — so this is the only signal available for that case.
    """
    if getattr(exc, "code", None) == 10014:
        return True
    text = f"{exc}".lower()
    return "invalid emoji" in text or "10014" in text


def _strip_select_options(view, only=None) -> bool:
    """Remove custom emoji from every `SelectOption`; True if any went.

    A select keeps its options as plain data, so `child.emoji` is only the
    placeholder glyph — stripping `view.children` left a deleted emoji sitting
    inside the option list and the retry failed for exactly the same reason,
    with the same `Invalid emoji` (10014).

    Only id-bearing glyphs are removed: a unicode emoji such as "⭐" cannot be
    deleted from the application and always renders, so flattening it would be
    destroying valid content.
    """
    removed = False
    for child in view.children:
        if only is not None and not isinstance(child, only):
            continue
        options = getattr(child, "options", None)
        if not isinstance(options, (list, tuple)):
            continue
        for option in options:
            if getattr(getattr(option, "emoji", None), "id", None) is None:
                continue
            try:
                # SelectOption is a dataclass; mutate the public field only so
                # label, value and callback identity are all preserved.
                option.emoji = None
            except Exception:
                continue
            removed = True
    return removed


def _strip_view_emoji(view, only=None) -> bool:
    """Remove custom emoji from a view so it can render; True if any went.

    Only *custom* (id-bearing) glyphs are removed. A unicode emoji cannot be
    "deleted from the app" and always renders, so it is left alone — the point
    of the fallback is to remove what Discord actually refused, not to flatten
    the panel into plain text.

    Select options are handled by :func:`_strip_select_options`; this function
    covers the components' own `emoji` attribute (buttons, and a select's
    placeholder icon).
    """
    def _is_custom(glyph) -> bool:
        return getattr(glyph, "id", None) is not None

    removed = False
    for child in view.children:
        if only is not None and not isinstance(child, only):
            continue
        glyph = getattr(child, "emoji", None)
        if glyph is not None and _is_custom(glyph):
            child.emoji = None
            removed = True
    return removed


async def _send_inventory_payload(interaction: discord.Interaction, *,
                                  embed, view, first: bool):
    """Send or edit an Inventory panel, degrading rather than failing.

    Discord only validates a custom emoji when the payload is rendered, so an
    emoji that has been deleted (or is no longer reachable by the bot) can
    reject a perfectly good panel. The decorated payload is always attempted
    first, then the same panel is retried with tab glyphs removed, then with
    every custom glyph removed. Labels, layout, page state and callbacks are
    untouched throughout; only decoration is lost, and only after Discord has
    actually refused it.
    """
    async def _attempt() -> None:
        if first:
            await interaction.response.send_message(
                embed=embed, view=view, ephemeral=True)
        else:
            await interaction.response.edit_message(embed=embed, view=view)

    try:
        await _attempt()
        return
    except Exception as exc:
        if not _is_emoji_rejection(exc):
            raise
        refusal = exc
    # Stage 1 — the panel's own chrome: tab glyphs and the icon inside every
    # SelectOption. Both are bot-supplied decoration, and both are the usual
    # suspects, so they go first and the item/currency icons survive.
    stripped = _strip_view_emoji(view, only=InventoryTabButton)
    stripped = _strip_select_options(view) or stripped
    if not stripped:
        raise refusal
    try:
        await _attempt()
        return
    except Exception as exc:
        if not _is_emoji_rejection(exc):
            raise
    # Stage 2 — every custom glyph left on a component.
    if not _strip_view_emoji(view):
        raise refusal
    await _attempt()


async def open_inventory_panel(interaction: discord.Interaction,
                               guild_id: int, user_id: int, tab: str,
                               *, first: bool = False, page: int = 0):
    if tab == TAB_HISTORY:
        from utils.inventory_activity import count_activity, get_activity_page, get_activity_start
        total = await count_activity(guild_id, user_id)
        pages = max(1, -(-total // INVENTORY_PAGE_SIZE))
        page = max(0, min(page, pages - 1))
        events = await get_activity_page(
            guild_id, user_id,
            offset=page * INVENTORY_PAGE_SIZE, limit=INVENTORY_PAGE_SIZE)
        started = await get_activity_start()
        # The panel footer is the agreed branded line, full stop — no page
        # counter. The coverage statement lives in the embed description
        # (see _coverage_note), so it cannot alter the agreed footer.
        embed = build_history_embed(events, started)
        _brand_inventory(embed, interaction, tab)
        view = InventoryView(guild_id, user_id, tab, [], None, None, page, pages)
        await _send_inventory_payload(interaction, embed=embed, view=view,
                                      first=first)
        if first:
            view.message = await interaction.original_response()
        else:
            view.message = interaction.message
        return
    await cleanup_unowned_title(guild_id, user_id)
    # Opening the Inventory is the member's own retry: a held reward whose
    # name is free now is delivered before the list is read, and whatever is
    # still held is shown with the reason. Never allowed to break the panel.
    pending_rewards = []
    try:
        from utils import pending_rewards as held
        if await held.list_pending(guild_id, user_id):
            await held.retry(getattr(interaction, "client", None),
                             guild_id, user_id)
            pending_rewards = await held.list_pending(guild_id, user_id)
    except Exception as exc:
        print(f"[WALLET] pending-reward retry failed: {exc}")
    items = await get_inventory_entries(guild_id, user_id)
    equipped = await get_equipped(guild_id, user_id)
    equipped_role_name = equipped["item_name"] if equipped else None
    equipped_role = (equipped.get("entry_key") or equipped_role_name) if equipped else None
    equipped_title = await get_equipped_title(guild_id, user_id)
    equipped_title_name = (equipped_title["item_name"]
                           if equipped_title else None)

    application_id = (getattr(interaction, "application_id", None)
                      or getattr(getattr(interaction, "client", None), "application_id", None))
    decorated_all = await _decorate(guild_id, items, application_id=application_id)
    if tab == TAB_EQUIPPED:
        role_key = equipped.get("entry_key") if equipped else None
        entries = [it for it in decorated_all if
                   (equipped and is_role_equippable_entry(it) and (
                       it.get("entry_key") == role_key if role_key else
                       not it.get("timed") and it["item_name"] == equipped_role_name)) or
                   (it["item_type"] == TITLE_ITEM_TYPE and it["item_name"] == equipped_title_name)]
    else:
        entries = split_by_tab(decorated_all)[tab]
    slots = (_equipped_slots(decorated_all, equipped, equipped_title_name)
             if tab == TAB_EQUIPPED else None)
    pages = max(1, -(-len(entries) // INVENTORY_PAGE_SIZE))
    page = max(0, min(page, pages - 1))
    entries = entries[page * INVENTORY_PAGE_SIZE:(page + 1) * INVENTORY_PAGE_SIZE]
    view = InventoryView(guild_id, user_id, tab, entries,
                         equipped_role, equipped_title_name, page, pages)
    currency_rows = (await currency_balance_rows(guild_id, user_id)
                     if tab == TAB_ITEMS else [])
    active_effects = (await get_active_effects(guild_id, user_id)
                      if tab == TAB_POTIONS else None)
    embed = build_inventory_embed(tab, entries, equipped_role, equipped_title_name,
                                  slots=slots, currency_rows=currency_rows,
                                  active_effects=active_effects,
                                  pending_rewards=pending_rewards)
    _brand_inventory(embed, interaction, tab)
    await _send_inventory_payload(interaction, embed=embed, view=view,
                                  first=first)
    if first:
        view.message = await interaction.original_response()
    else:
        view.message = interaction.message


# ─── Item detail / management ───────────────────────────────────────────

def build_item_embed(guild: discord.Guild, tab: str, item: dict,
                     equipped: bool, *,
                     active_effects: list[dict] | None = None) -> discord.Embed:
    thumb = _item_thumbnail_url(item)
    glyph = _rarity_glyph(item["rarity"])
    emoji = _item_display(item, glyph)
    embed = discord.Embed(
        title=f"{emoji} `{_code_name(item['item_name'])}`",
        color=INVENTORY_COLOR)

    embed.add_field(name="Quantity",
                    value=f"×{int(item['quantity'] or 0)}", inline=True)
    embed.add_field(name="Rarity",
                    value=_rarity_label(item["rarity"]), inline=True)

    # By item type, not tab: a potion in the Colors category is also listed
    # there, and its panel still offers Activate, so it must show the effect.
    if item["item_type"] == POTION_ITEM_TYPE:
        embed.add_field(name="Type", value="Consumable", inline=True)
        embed.add_field(name="Effect",
                        value=describe_potion(item.get("metadata")),
                        inline=False)
        if active_effects:
            embed.add_field(name="Active XP boost",
                            value="\n".join(_active_effect_lines(active_effects)),
                            inline=False)
    elif item["item_type"] == PRESTIGE_ITEM_TYPE:
        tier = _prestige_tier_of(item)
        tier_name = f"Prestige {_prestige_tier_label(tier)}" if tier else "Prestige"
        embed.add_field(name="Tier", value=tier_name, inline=True)
        embed.add_field(
            name="Status",
            value=("**Equipped**" if equipped else "Not equipped"),
            inline=True)
    elif item["item_type"] == TITLE_ITEM_TYPE or is_role_equippable_entry(item):
        embed.add_field(
            name="Status",
            value=("**Equipped**" if equipped else "Not equipped"),
            inline=True)
    else:
        # A plain owned item has no equip slot and no effect. Saying
        # "Not equipped" here promised an action the panel does not offer.
        embed.add_field(name="Type", value="Collectible", inline=True)

    # A role item's Discord role is shown as a mention so the member
    # can see what wearing it grants — but the DB row is the source
    # of truth, not the role itself. No "Expires" / "Paid" / "Bought"
    # per spec — that data is admin-side and clutters the member view.
    if is_role_equippable_entry(item):
        role_id = (item.get("metadata") or {}).get("role_id") or item.get("role_id")
        try:
            role = guild.get_role(int(role_id)) if guild and role_id else None
        except (TypeError, ValueError):
            role = None
        embed.add_field(
            name="Role",
            value=(role.mention if role else "*missing — ask an admin*"),
            inline=True)

    if item.get("timed"):
        from utils.timed_ownership import parse_time
        expiry = parse_time(item.get("expires_at"))
        embed.add_field(name="Expires", value=discord.utils.format_dt(expiry, 'R') if expiry else "Unknown", inline=True)
    if thumb:
        embed.set_thumbnail(url=thumb)

    return embed


class ItemPanelView(WalletBaseView):
    """
    Actions are built from the item's type and current state, so the
    member is never offered an action the backend would reject:
      * Potions     -> Activate (disabled if effect is misconfigured)
      * Titles      -> Equip or Unequip, whichever applies
      * Equippables -> Equip or Unequip, whichever applies
      * Plain items (custom / shop_custom / event_drop ...) -> no action;
        they are owned collectibles
      * All items   -> Back
    """

    def __init__(self, guild_id: int, user_id: int, tab: str,
                 item: dict, equipped: bool):
        super().__init__(guild_id, user_id)
        self.tab = tab
        self.item_name = item["item_name"]
        self.item_type = item["item_type"]
        self.role_equippable = is_role_equippable_entry(item)
        self.entry_key = item.get("entry_key")
        self.page = item.get("_page", 0)
        # The stack size this panel was rendered with: Activate sends it back
        # so a second click on the same panel cannot use a second potion.
        self.quantity = int(item.get("quantity") or 0)
        self.slot_checked = item.get("_slot_checked", False)
        self.slot_snapshot = item.get("_slot_snapshot")

        if item["item_type"] == POTION_ITEM_TYPE:
            self.add_item(ActivateButton(
                enabled=potion_is_usable(item.get("metadata"))))
        elif item["item_type"] == PRESTIGE_ITEM_TYPE:
            self.add_item(EquipToggleButton(equipped))
            # stash prestige tier for callback
            self.prestige_tier = _prestige_tier_of(item)
        elif item["item_type"] == TITLE_ITEM_TYPE or self.role_equippable:
            self.add_item(EquipToggleButton(equipped))

        self.add_item(ItemBackButton())


class ActivateButton(discord.ui.Button):
    def __init__(self, enabled: bool):
        super().__init__(label="Activate", emoji="🧪",
                         style=discord.ButtonStyle.success,
                         disabled=not enabled)

    async def callback(self, interaction: discord.Interaction):
        view: ItemPanelView = self.view
        try:
            result = await use_potion(
                view.guild_id, view.user_id, view.item_name, entry_key=view.entry_key,
                expected_quantity=view.quantity)
        except Exception as e:
            # use_potion() is one transaction: an exception means it rolled
            # back, so the potion was neither consumed nor applied. Say that
            # instead of leaving Discord to show "This interaction failed".
            print(f"[WALLET] Potion activation failed for {view.user_id} "
                  f"in {view.guild_id}: {e!r}")
            result = {"success": False,
                      "error": ("the bot is busy right now. Your potion was "
                                "not used; please try again.")}
        if not result.get("success"):
            await interaction.response.send_message(
                f"Could not activate that potion — {result.get('error', 'something went wrong.')}",
                ephemeral=True)
            return
        if result["remaining"] <= 0:
            await open_inventory_panel(
                interaction, view.guild_id, view.user_id, view.tab, page=view.page)
        else:
            await open_item_panel(
                interaction, view.guild_id, view.user_id,
                view.tab, view.entry_key or view.item_name, page=view.page)


class EquipToggleButton(discord.ui.Button):
    def __init__(self, equipped: bool):
        self.equipped = equipped
        if equipped:
            super().__init__(label="Unequip", emoji="✖",
                             style=discord.ButtonStyle.secondary)
        else:
            super().__init__(label="Equip", emoji="✨",
                             style=discord.ButtonStyle.success)

    async def callback(self, interaction: discord.Interaction):
        view: ItemPanelView = self.view
        try:
            result = await self._change_equip_state(interaction, view)
        except Exception as e:
            # Not retried here: a role step may already have happened, so the
            # member is told to reopen the item and look at its real state.
            print(f"[WALLET] Equip change failed for {view.user_id} "
                  f"in {view.guild_id}: {e!r}")
            result = {"success": False,
                      "error": ("the bot is busy right now. Open the item "
                                "again to see its current state.")}

        if not result.get("success"):
            await interaction.response.send_message(
                f"Could not change equip state — {result.get('error', 'something went wrong.')}",
                ephemeral=True)
            return

        await open_item_panel(
            interaction, view.guild_id, view.user_id,
            view.tab, view.entry_key or view.item_name, page=view.page)

    async def _change_equip_state(self, interaction: discord.Interaction,
                                  view: "ItemPanelView") -> dict:
        if view.item_type == PRESTIGE_ITEM_TYPE:
            tier = getattr(view, "prestige_tier", None)
            if tier is None:
                # fallback parse from metadata if not stashed
                try:
                    tier = _prestige_tier_of({"metadata": {}, "item_type": view.item_type})
                except Exception:
                    tier = None
            if tier is None:
                return {"success": False, "error": "Could not determine prestige tier."}
            # Resolve guild/member for prestige equip
            guild = interaction.guild
            member = interaction.user
            # Try to get live guild/member if interaction lacks guild
            if guild is None and hasattr(interaction.client, "get_guild"):
                try:
                    guild = interaction.client.get_guild(view.guild_id)
                    if guild:
                        member = guild.get_member(view.user_id) or member
                except Exception:
                    pass
            from utils.prestige import equip_prestige, unequip_prestige
            if self.equipped:
                result = await unequip_prestige(interaction.client, guild, member, tier)
            else:
                result = await equip_prestige(interaction.client, guild, member, tier)
            return result
        if view.item_type == TITLE_ITEM_TYPE:
            if self.equipped:
                result = await unequip_title(
                    view.guild_id, view.user_id, view.item_name, entry_key=view.entry_key)
            else:
                options = {"entry_key": view.entry_key}
                if view.slot_checked:
                    options["expected_title"] = view.slot_snapshot
                result = await equip_title(
                    view.guild_id, view.user_id, view.item_name, **options)
        elif view.role_equippable:
            if self.equipped:
                result = await unequip_role(
                    interaction.client, view.guild_id, view.user_id,
                    view.item_name, entry_key=view.entry_key)
            else:
                options = {"entry_key": view.entry_key}
                if view.slot_checked:
                    options["expected_slot"] = view.slot_snapshot
                result = await equip_role(
                    interaction.client, view.guild_id, view.user_id,
                    view.item_name, **options)
        else:
            result = {"success": False,
                      "error": "This item cannot be equipped."}
        return result


class ItemBackButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Back", emoji="◀",
                         style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        view: ItemPanelView = self.view
        await open_inventory_panel(
            interaction, view.guild_id, view.user_id, view.tab, page=view.page)


async def open_item_panel(interaction: discord.Interaction, guild_id: int,
                          user_id: int, tab: str, item_name: str, *, page: int = 0):
    items = await get_inventory_entries(guild_id, user_id)
    key = item_name if item_name.startswith(("i:", "h:")) else None
    item = find_entry(items, entry_key=key, item_name=None if key else item_name)
    if not item or (tab != TAB_EQUIPPED and item not in split_by_tab(items).get(tab, [])):
        await interaction.response.send_message("That inventory entry is no longer available.", ephemeral=True)
        return
    application_id = (getattr(interaction, "application_id", None)
                      or getattr(getattr(interaction, "client", None), "application_id", None))
    item = (await _decorate(guild_id, [item], application_id=application_id))[0]
    item["_page"] = page
    if item["item_type"] == PRESTIGE_ITEM_TYPE:
        equipped = _prestige_is_equipped(item)
        item["_slot_checked"] = False
        item["_slot_snapshot"] = None
    elif item["item_type"] == TITLE_ITEM_TYPE:
        current = await get_equipped_title(guild_id, user_id)
        equipped = bool(current and current["item_name"] == item["item_name"])
        item["_slot_checked"] = True
        item["_slot_snapshot"] = current["item_name"] if current else None
    elif is_role_equippable_entry(item):
        from utils.equip_engine import slot_identity
        current = await get_equipped(guild_id, user_id)
        item["_slot_checked"] = True
        item["_slot_snapshot"] = slot_identity(current)
        equipped = bool(current and (current.get("entry_key") == item["entry_key"]
                        if current.get("entry_key") else
                        not item.get("timed") and current["item_name"] == item["item_name"]))
    else:
        equipped = False
    view = ItemPanelView(guild_id, user_id, tab, item, equipped)
    active_effects = (await get_active_effects(guild_id, user_id)
                      if item["item_type"] == POTION_ITEM_TYPE else None)
    embed = build_item_embed(interaction.guild, tab, item, equipped,
                             active_effects=active_effects)
    _brand_inventory(embed, interaction, tab, "Item details")
    await interaction.response.edit_message(embed=embed, view=view)
    view.message = interaction.message


# ─── Receipts ───────────────────────────────────────────────────────────

def _format_entry(entry: dict, cur_cfg: dict) -> str:
    amount = int(entry["amount"] or 0)
    sign = "+" if amount > 0 else "−"
    cinfo = for_currency(cur_cfg, entry["currency"])
    emoji = cinfo["emoji"]
    label = SOURCE_LABELS.get(
        entry["source"],
        (entry["source"] or "system").replace("_", " ").title())

    when = format_relative(entry.get("created_at"))
    reason = (entry["reason"] or "").strip()

    line = f"`{sign}{abs(amount):,}` {emoji} **{label}**"
    if entry["reversed"]:
        line += " · ~~reversed~~"
    line += f"\n*{when}*"
    if reason:
        line += f" · {reason[:80]}"
    return line


def build_receipts_embed(currency_key: str, cur_cfg: dict,
                         entries: list[dict], page: int,
                         total: int) -> discord.Embed:
    pages = max(1, -(-total // RECEIPTS_PER_PAGE))
    cinfo = for_currency(cur_cfg, currency_key)
    embed = discord.Embed(
        title=f"🧾 Receipts · {cinfo['emoji']} {cinfo['name']}",
        color=WALLET_COLOR)

    if not entries:
        embed.description = "No transactions recorded yet."
        return embed

    embed.description = "\n\n".join(
        _format_entry(e, cur_cfg) for e in entries)
    embed.set_footer(text=f"Page {page + 1}/{pages} · {total:,} transactions")
    return embed


class ReceiptsView(WalletBaseView):
    def __init__(self, guild_id: int, user_id: int, currency_key: str,
                 page: int, total: int):
        super().__init__(guild_id, user_id)
        self.currency_key = currency_key
        self.page = page
        self.total = total
        pages = max(1, -(-total // RECEIPTS_PER_PAGE))

        self.prev_page.disabled = page <= 0
        self.next_page.disabled = page >= pages - 1

        self.add_item(CurrencyTabButton(
            "balance", active=(currency_key == "balance")))
        self.add_item(CurrencyTabButton(
            "diamonds", active=(currency_key == "diamonds")))
        self.add_item(ReceiptsBackButton())

    def apply_currency_config(self, cur_cfg: dict):
        """Label the currency tabs from this guild's configured currency
        names/icons. Called immediately after construction, because the
        view is built before the config is awaited."""
        for child in self.children:
            if isinstance(child, CurrencyTabButton):
                info = for_currency(cur_cfg, child.currency_key)
                child.label = info["name"]
                child.emoji = as_partial_emoji(info["emoji"])

    @discord.ui.button(label="Previous", emoji="◀",
                       style=discord.ButtonStyle.secondary, row=0)
    async def prev_page(self, interaction: discord.Interaction,
                        button: discord.ui.Button):
        await open_receipts_panel(
            interaction, self.guild_id, self.user_id,
            self.currency_key, max(0, self.page - 1))

    @discord.ui.button(label="Next", emoji="▶",
                       style=discord.ButtonStyle.secondary, row=0)
    async def next_page(self, interaction: discord.Interaction,
                        button: discord.ui.Button):
        await open_receipts_panel(
            interaction, self.guild_id, self.user_id,
            self.currency_key, self.page + 1)


class CurrencyTabButton(discord.ui.Button):
    def __init__(self, currency_key: str, active: bool):
        # The label/emoji are placeholders — open_receipts_panel() always
        # replaces them with the guild's resolved currency config right
        # after the view is constructed (see the loop over view.children
        # there), so this __init__ must NOT carry its own copy of the
        # default names or icons. It used to, which was a second source of
        # truth for the defaults that could drift from utils/currency.py.
        super().__init__(
            label="…",
            row=1,
            style=(discord.ButtonStyle.primary if active
                   else discord.ButtonStyle.secondary),
            disabled=active)
        self.currency_key = currency_key

    async def callback(self, interaction: discord.Interaction):
        view: ReceiptsView = self.view
        await open_receipts_panel(
            interaction, view.guild_id, view.user_id,
            self.currency_key, 0)


class ReceiptsBackButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Wallet", emoji="✦", row=2,
                         style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        view: ReceiptsView = self.view
        await render_hub(interaction, view.guild_id, view.user_id)


async def open_receipts_panel(interaction: discord.Interaction,
                              guild_id: int, user_id: int,
                              currency_key: str, page: int):
    total = await count_user_ledger(guild_id, user_id, currency=currency_key)
    pages = max(1, -(-total // RECEIPTS_PER_PAGE))
    page = max(0, min(page, pages - 1))

    entries = await get_user_ledger_page(
        guild_id, user_id, currency=currency_key,
        offset=page * RECEIPTS_PER_PAGE, limit=RECEIPTS_PER_PAGE)
    cur_cfg = await get_currency_config(guild_id)

    view = ReceiptsView(guild_id, user_id, currency_key, page, total)
    view.apply_currency_config(cur_cfg)

    await interaction.response.edit_message(
        embed=build_receipts_embed(
            currency_key, cur_cfg, entries, page, total),
        view=view)
    view.message = interaction.message


# ─── Cog ────────────────────────────────────────────────────────────────

class Wallet(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(
        name="wallet",
        description="Open your wallet — balances, streak, inventory and receipts")
    async def wallet(self, interaction: discord.Interaction):
        await render_hub(
            interaction, interaction.guild.id, interaction.user.id,
            first=True)

    @app_commands.command(
        name="streak",
        description="Open your daily streak panel")
    async def streak(self, interaction: discord.Interaction):
        # The /streak command opens the SAME panel the Wallet Streak
        # button opens — not a separate claim embed. Claiming happens
        # exclusively through the [Claim] button inside that panel, so
        # the command and the button share 100% of their logic.
        await open_streak_panel(
            interaction, interaction.guild.id, interaction.user.id,
            first=True)


async def setup(bot):
    await bot.add_cog(Wallet(bot))
