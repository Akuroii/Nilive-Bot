"""Role Replacement listener & bounded bot-side reconciliation worker.

Discord dispatches ``on_member_update`` and ``on_member_join`` concurrently, so
this cog does the minimum possible in the event path: one indexed rules read
(empty for guilds without configuration), and verified removal work only when a
rule matches. All judgement lives in :mod:`utils.role_replacement`.

Existing-member reconciliation is owned exclusively by the bot process via
``reconcile_loop``, which advances one bounded page of members per guild per
tick using ``role_replacement_reconcile_state``. A pass is armed whenever rules
are created, edited, enabled, disabled or deleted, and every pass that already
COMPLETED is re-armed once per bot process after READY (``rearm_completed_scans``)
so role changes made while the bot was offline are reconciled too. An
interrupted pass is never reset: it resumes from its persisted cursor.

No slash commands: the feature is configured from the dashboard only, so this
cog adds nothing to command synchronization.
"""
import discord
from discord.ext import commands, tasks

from utils.role_replacement import (
    describe,
    process_member_update,
    rearm_completed_scans,
    reconcile_member,
    reconcile_pending_guilds,
    retry_pending,
)
from utils.task_lifecycle import ensure_started, wait_until_client_ready


class RoleReplacement(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # One startup catch-up per process. Deliberately NOT on_ready: Discord
        # re-dispatches that after a reconnect, and re-arming there would keep
        # resetting a scan that is legitimately in progress.
        self._rearmed_for_process = False
        ensure_started(self.retry_loop)
        ensure_started(self.reconcile_loop)

    def cog_unload(self):
        self.retry_loop.cancel()
        self.reconcile_loop.cancel()

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if getattr(member, "bot", False) or member.guild is None:
            return
        try:
            result = await reconcile_member(self.bot, member)
        except Exception as exc:
            print(f"[ROLE REPLACEMENT] join guild={getattr(member.guild, 'id', '?')} "
                  f"user={member.id}: {exc}")
            return
        for line in describe(result):
            print(f"{line} guild={member.guild.id} user={member.id} (join)")

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member,
                               after: discord.Member):
        if getattr(after, "bot", False) or after.guild is None:
            return
        try:
            result = await process_member_update(self.bot, before, after)
        except Exception as exc:
            # A role-replacement failure must never break role processing for
            # the rest of the bot (or discord.py's event loop).
            print(f"[ROLE REPLACEMENT] guild={getattr(after.guild, 'id', '?')} "
                  f"user={after.id}: {exc}")
            return
        for line in describe(result):
            print(f"{line} guild={after.guild.id} user={after.id}")

    async def rearm_once(self) -> None:
        """Run the startup catch-up at most once per process.

        A failure leaves the flag unset so the next tick retries it: the
        catch-up is an UPDATE, not a scan, so retrying it is free.
        """
        if self._rearmed_for_process:
            return
        summary = await rearm_completed_scans()
        self._rearmed_for_process = True
        if summary.get("rearmed"):
            print(f"[ROLE REPLACEMENT] re-armed existing-member reconciliation "
                  f"for {summary['rearmed']} guild(s) after startup")

    @tasks.loop(seconds=15)
    async def reconcile_loop(self):
        """Advance bounded existing-member reconciliation for guilds with
        active or newly edited Role Replacement rules.
        """
        try:
            await self.rearm_once()
        except Exception as exc:
            print(f"[ROLE REPLACEMENT] startup re-arm failed (will retry): {exc}")
        try:
            summary = await reconcile_pending_guilds(self.bot)
        except Exception as exc:
            print(f"[ROLE REPLACEMENT] reconcile sweep failed: {exc}")
            return
        if (summary.get("removed") or summary.get("failed")
                or summary.get("config_changed_in_flight")):
            print(f"[ROLE REPLACEMENT] reconcile sweep: {summary}")

    @reconcile_loop.before_loop
    async def before_reconcile(self):
        await wait_until_client_ready(self.bot)

    @tasks.loop(minutes=10)
    async def retry_loop(self):
        """Retry removals Discord never confirmed.

        The row itself is the retry marker (same contract as the Shop's
        temp-role sweep): it is deleted only after the member's Discord state
        proves the role is gone. Rows wait out an exponential backoff
        (``retry_delay``) counted from their last failed attempt.
        """
        try:
            summary = await retry_pending(self.bot)
        except Exception as exc:
            print(f"[ROLE REPLACEMENT] retry sweep failed: {exc}")
            return
        if summary.get("removed") or summary.get("cleared") or summary.get("retired"):
            print(f"[ROLE REPLACEMENT] retry sweep: {summary}")

    @retry_loop.before_loop
    async def before_retry(self):
        # Poll is_ready() instead of awaiting wait_until_ready(): this cog is
        # loaded before login(), where wait_until_ready() raises and kills the
        # loop task on arrival (see utils/task_lifecycle.py).
        await wait_until_client_ready(self.bot)


async def setup(bot):
    await bot.add_cog(RoleReplacement(bot))
