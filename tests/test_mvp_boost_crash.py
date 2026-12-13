"""Process-death regressions. Run: python tests/test_mvp_boost_crash.py.

Only the SQLite file and a simulated Discord receipt log survive each child.
No live account or connection. os._exit deliberately bypasses Python cleanup.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import multiprocessing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

GID, UID, RID = 41005, 31005, 51005
WHEN = datetime(2026, 11, 18, 3, 15, tzinfo=timezone.utc)


def child(directory, system, fault):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.update(DATABASE_PATH=str(directory / 'test.db'), NERO_ENVIRONMENT='production', OWNER_ID='1')
    from utils.startup_barrier import reserve_bot_database
    reserve_bot_database()
    asyncio.run(run(directory, system, fault))


async def run(directory, system, fault):
    from database import DB_PATH, init_db
    from utils import mvp_engine, reward_engine
    from cogs.boost import Boost

    assert Path(DB_PATH) == directory / 'test.db'
    await init_db()
    log = directory / 'remote'
    role = NS(id=RID, name='award', position=1, managed=False)
    held = log.exists() and 'add' in log.read_text().splitlines()
    # Even an apparently complete cache can lag the successful MVP add.
    member = NS(id=UID, display_name='winner', display_avatar=None, mention='winner',
                roles=[role] if held and system == 'boost' else [],
                premium_since=WHEN if system == 'boost' else None)

    def applied(event):
        with log.open('a') as out:
            print(event, file=out)

    async def add_roles(r, *, reason):
        if fault == 'request':
            os._exit(91)  # claimed, no evidence of application
        applied('add')
        if fault == 'add':
            os._exit(92)  # remote succeeded, no local acknowledgement
        member.roles.append(r)

    async def send(**kwargs):
        applied('send')
        if fault == 'send':
            os._exit(93)  # remote succeeded but acknowledgement lost

    async def fetch_member(uid):
        assert uid == UID
        snapshot = NS(**vars(member))
        snapshot.roles = [role] if log.exists() and 'add' in log.read_text().splitlines() else []
        return snapshot

    member.add_roles = add_roles
    guild = member.guild = NS(
        id=GID, get_member=lambda uid: member if uid == UID else None, fetch_member=fetch_member,
        get_role=lambda rid: role if rid == RID else None, get_channel=lambda cid: NS(send=send),
        members=[member], member_count=1, me=NS(top_role=NS(position=10),
                                               guild_permissions=NS(manage_roles=True)))
    bot = NS(guilds=[guild], get_guild=lambda gid: guild)
    if fault:
        with sqlite3.connect(DB_PATH) as db:
            if system == 'mvp':
                db.execute("INSERT INTO mvp_config(guild_id,mvp_role_id,announce_channel_id,rank_rewards) "
                           "VALUES(?,?,9,'[135]')", (GID, RID))
            else:
                db.execute('INSERT INTO boost_config(guild_id,boost1_role_id,boost2_channel_id) VALUES(?,?,9)',
                           (GID, RID))

    if system == 'mvp':
        if fault:
            await mvp_engine.record_activity(GID, UID, now=WHEN, message_score=9.5)
        reward = reward_engine.give_reward
        reconcile = mvp_engine.reconcile_mvp_role

        async def pay(*args, **kwargs):
            result = await reward(*args, **kwargs)
            if fault == 'payment':
                os._exit(94)  # still inside BEGIN IMMEDIATE
            return result

        async def roles(g):
            if fault == 'commit':
                os._exit(95)  # committed, before the first attempted add
            return await reconcile(g)

        with patch.object(reward_engine, 'give_reward', pay), patch.object(mvp_engine, 'reconcile_mvp_role', roles):
            for _ in range(2):
                await mvp_engine.settle_cycle(bot, guild, now=WHEN+timedelta(minutes=45))
                await reconcile(guild)
    else:
        cog = Boost(bot)
        cog._reconcile_prestige = AsyncMock()
        if fault == 'pending':
            await cog._sync_rewards(guild, member, WHEN.isoformat(), new_session=True, deliver=False)
            os._exit(96)
        if not fault:
            await cog.on_ready()
        for _ in range(2):
            await cog.on_member_update(NS(premium_since=None, roles=[]), member)
            await cog.reconcile_guild_boost_ledger(guild)


class ProcessRecovery(unittest.TestCase):
    def restart(self, directory, system, fault=None, expected=0):
        p = multiprocessing.get_context('spawn').Process(target=child, args=(directory, system, fault))
        p.start()
        p.join(25)
        if p.is_alive():
            p.kill()
            p.join()
            self.fail(f'{system} {fault} did not terminate')
        self.assertEqual(p.exitcode, expected)
        with sqlite3.connect(directory / 'test.db') as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_payout_and_announcement(self):
        for step, status in [('payment', 94), ('commit', 95), ('add', 92), ('send', 93)]:
            with self.subTest(step=step), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                self.restart(directory, 'mvp', step, status)
                with sqlite3.connect(directory / 'test.db') as db:
                    for table in ('mvp_payouts', 'mvp_history', 'economy', 'transaction_ledger'):
                        self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0],
                                         0 if step == 'payment' else 1)
                self.restart(directory, 'mvp')
                self.restart(directory, 'mvp')
                with sqlite3.connect(directory / 'test.db') as db:
                    self.assertEqual(db.execute('SELECT user_id,coins_credited FROM mvp_payouts').fetchall(), [(UID, 135)])
                    self.assertEqual(db.execute('SELECT balance FROM economy').fetchall(), [(135,)])
                    self.assertEqual(db.execute('SELECT amount FROM transaction_ledger').fetchall(), [(135,)])
                    self.assertEqual(db.execute('SELECT score FROM mvp_history').fetchall(), [(9.5,)])
                    self.assertEqual(db.execute('SELECT cycle_start,last_settled_end FROM mvp_cycle_state').fetchall(),
                                     [('2026-11-18T04:00:00+00:00',)*2])
                events = (directory / 'remote').read_text().splitlines()
                self.assertEqual(events, ['add', 'send'] if step in ('payment', 'send') else ['add'])

    def test_booster_grant_and_welcome(self):
        for step, status in [('pending', 96), ('request', 91), ('add', 92), ('send', 93)]:
            with self.subTest(step=step), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                self.restart(directory, 'boost', step, status)
                self.restart(directory, 'boost')
                self.restart(directory, 'boost')
                with sqlite3.connect(directory / 'test.db') as db:
                    self.assertEqual(db.execute('SELECT status FROM member_boost_role_state').fetchall(),
                                     [('in_flight' if step == 'request' else 'delivered',)])
                events = (directory / 'remote').read_text().splitlines()
                self.assertEqual(events, ['send'] if step == 'request' else ['add', 'send'])


if __name__ == '__main__':
    unittest.main()
