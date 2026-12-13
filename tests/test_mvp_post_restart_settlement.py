"""Post-restart MVP settlement: the loop must exist, run, and settle exactly once.

The pre-launch failure was that mvp_cycle_task.start() ran at import time, its
before_loop awaited wait_until_ready() pre-login, and the task died before the
first tick -- so no guild cycle ever settled in production. This asserts the
loop is alive before READY, that it survives the wait, and that the real
utils.mvp_engine.settle_cycle then settles a due cycle exactly once.

Read-only: scratch DB, no Discord network, no role changes.

    python tests/test_mvp_post_restart_settlement.py     # exit 0 = all pass
"""
import asyncio, os, sys, tempfile, traceback
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

# Repository root discovered from this file's location, so the test runs from
# any checkout or working directory rather than one machine's layout.
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
os.environ.update({"DATABASE_PATH": os.path.join(tempfile.mkdtemp(prefix="mvp-"),"s.db"),
    "NERO_ENVIRONMENT":"production","OWNER_ID":"704453350384730237",
    "SECRET_KEY":"m"*48,"DISCORD_TOKEN":"M"*24+"."+"A"*6+"."+"B"*27})
G=1413528046785101865
res=[]
def ck(n,ok,d=""):
    res.append(ok); print(f"[{'PASS' if ok else 'FAIL'}] {n}"+(f" :: {d}" if d else "")); return ok

class G_:
    id=G; name="S"; icon=None; owner_id=704453350384730237; member_count=1
    def __init__(self, fail_add):
        self.sent = asyncio.Event()
        self.announcements = 0
        self.failed_adds = 0
        self.role = SimpleNamespace(id=789, position=1)
        self.me = SimpleNamespace(top_role=SimpleNamespace(position=3),
                                  guild_permissions=SimpleNamespace(manage_roles=True))
        member = SimpleNamespace(id=555, display_name='eligible', roles=[], premium_since=None, guild=self)
        async def add(role, reason):
            if fail_add:
                self.failed_adds += 1
                raise TimeoutError('simulated grant failure')
            member.roles.append(role)
        member.add_roles = add
        self.members = [member]
    def get_member(self, mid): return self.members[0] if mid == 555 else None
    async def fetch_member(self, mid): return self.get_member(mid)
    def get_role(self, rid): return self.role if rid == 789 else None
    def get_channel(self, cid): return self if cid == 987 else None
    async def send(self, **kwargs):
        self.announcements += 1
        self.sent.set()

class Bot:
    def __init__(s, fail_add=True): s.guilds=[G_(fail_add)]; s._r=False
    def is_ready(s): return s._r
    def get_guild(s, gid): return s.guilds[0] if gid == G else None

async def main():
    from utils import mvp_engine as E
    import database, aiosqlite
    from cogs.mvp import MVP
    await database.init_db()
    bot=Bot(); cog=MVP(bot)
    loop=cog.mvp_cycle_task
    ck("mvp_cycle_task is started at cog construction", loop.is_running())
    ck("ensure_started does not double-start it", __import__("utils.task_lifecycle",fromlist=["x"]).ensure_started(loop) is False)

    # pre-READY: loop must be alive but NOT yet ticking
    await asyncio.sleep(0.9)
    _t = loop.get_task()
    ck("loop survives until READY (would have died pre-login before the fix)",
       loop.is_running() and not _t.done())

    # configure a cycle and give the guild a score
    async with aiosqlite.connect(os.environ["DATABASE_PATH"]) as db:
        await db.execute("""INSERT INTO mvp_config (guild_id, enabled, cycle_hours,
            winner_ranks, chat_word_weight, voice_minute_weight,
            min_activity_words, rank_rewards, mvp_role_id, announce_channel_id)
            VALUES (?,1,6,1,1.0,2.0,0,'[10]',789,987)
            ON CONFLICT(guild_id) DO UPDATE SET cycle_hours=6, winner_ranks=1,
            rank_rewards='[10]'""", (G,))
        await db.commit()
    start=(datetime.now(timezone.utc)-timedelta(hours=7)).isoformat()
    async with aiosqlite.connect(os.environ["DATABASE_PATH"]) as db:
        await db.execute("INSERT INTO mvp_cycle_state (guild_id,cycle_start,cycle_hours) VALUES (?,?,6) ON CONFLICT(guild_id) DO UPDATE SET cycle_start=excluded.cycle_start",(G,start))
        await db.commit()
    # The real writer distinguishes a clean first period from an inherited
    # open aggregate, even if the latter has a plausible last timestamp.
    assert await E.record_activity(G, 555, message_score=50, now=datetime.fromisoformat(start))

    bot._r=True                       # let the real task do the first settlement
    await asyncio.wait_for(bot.guilds[0].sent.wait(), timeout=5)
    cog.cog_unload()
    async def snapshot():
        async with aiosqlite.connect(os.environ["DATABASE_PATH"]) as db:
            return await (await db.execute("""SELECT cycle_start,last_settled_end,
                    (SELECT COUNT(*) FROM mvp_payouts), (SELECT COUNT(*) FROM mvp_history),
                    (SELECT COUNT(*) FROM transaction_ledger WHERE source='mvp'),
                    (SELECT balance FROM economy WHERE guild_id=? AND user_id=555)
                FROM mvp_cycle_state WHERE guild_id=?""", (G,G))).fetchone()
    first = await snapshot()
    ck("a due cycle settles after READY with one eligible winner", first[2:] == (1,1,1,10), str(first))
    ck("failed role add did not block the single announcement",
       bot.guilds[0].failed_adds == bot.guilds[0].announcements == 1)
    # New client and Discord objects. The database is the only shared state.
    restarted = Bot(fail_add=False)
    await database.init_db()
    await MVP.mvp_cycle_task.coro(SimpleNamespace(bot=restarted))
    second=await E.settle_cycle(restarted, restarted.guilds[0])
    ck("a second pass does NOT pay twice (idempotent)", second is None, f"second={second}")
    ck("restart repairs the failed grant", restarted.guilds[0].members[0].roles == [restarted.guilds[0].role])
    ck("no repeated announcement, payout, history, or shifted schedule",
       restarted.guilds[0].announcements == 0 and await snapshot() == first)
    print("\n===== %d/%d checks passed =====" % (sum(res),len(res)))
    return 0 if all(res) else 1

try: sys.exit(asyncio.run(main()))
except SystemExit: raise
except Exception: traceback.print_exc(); sys.exit(2)
