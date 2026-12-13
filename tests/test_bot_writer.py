"""Run: python tests/test_bot_writer.py (Linux, scratch files only).

Exercise the actual main.py, Docker supervisor, SQLite and Flask startup.
Substitute the Discord connection and Flask's listening socket, not the lock.
"""
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]

HOOKS = '''
import os, sqlite3, sys, time
from pathlib import Path

if sys.argv[0].endswith('main.py'):
    import asyncio
    from discord.ext import commands

    async def gateway(bot, token):
        from database import DB_PATH
        from utils.mvp_engine import record_activity
        pid = os.getpid()
        assert await record_activity(101, pid, message_score=5)
        with sqlite3.connect(DB_PATH) as db:
            db.execute("INSERT OR REPLACE INTO bot_sync_state VALUES ('guilds_synced','1','ok')")
            db.execute("INSERT OR REPLACE INTO bot_sync_state VALUES ('bot_sync_lease',?,'ok')", (str(pid),))
        Path(f'bot-{pid}').touch()
        await asyncio.Event().wait()

    commands.Bot.start = gateway
elif sys.argv[0].endswith('app.py'):
    import flask

    def client(app, **kwargs):
        from database import DB_PATH
        with sqlite3.connect(DB_PATH) as db:
            db.execute("INSERT OR REPLACE INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
                       "VALUES (101,2,'admin',1)")
        c = app.test_client()
        with c.session_transaction() as s:
            s.update(user={'id': 2, 'username': 'tester', 'avatar': None}, guild_id=101,
                     expires_at=time.time()+3600, csrf_token='test')
        r = c.post('/api/mvp/config', json={'cycle_hours': 6, 'rank_rewards': [30]},
                   headers={'X-CSRF-Token': 'test'})
        assert r.status_code == 200 and r.get_json()['success'], r.get_data(as_text=True)
        assert c.get('/api/mvp/config').get_json()['config']['cycle_hours'] == 6
        Path(f'dashboard-{os.getpid()}').touch()
        time.sleep(90)

    flask.Flask.run = client
'''


class BotWriter(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = Path(tmp.name)
        self.db = self.app / 'data' / 'shared db.sqlite'
        self.db.parent.mkdir()
        (self.app / 'sitecustomize.py').write_text(HOOKS)
        shutil.copy(ROOT / 'main.py', self.app)
        for name in ('dashboard', 'utils'):
            (self.app / name).symlink_to(ROOT / name)
        self.logs = {}

    def launch(self, entry='main.py', **extra):
        env = dict(PATH=f'{Path(sys.executable).parent}:{os.environ["PATH"]}', HOME=str(self.app),
                   APP_DIR=str(self.app), PYTHONPATH=f'{self.app}:{ROOT}', PYTHONDONTWRITEBYTECODE='1',
                   DATABASE_PATH=str(self.db), OWNER_ID='1', SECRET_KEY='s'*40, DASHBOARD_DEMO_LOGIN='1',
                   DISCORD_TOKEN='unused.offline.' + 'x'*48)
        env.update(extra)
        args = ['bash', str(ROOT / entry)] if entry == 'start.sh' else [sys.executable, '-u', entry]
        path = self.app / f'log{len(self.logs)}'
        with path.open('w') as log:
            p = subprocess.Popen(args, cwd=self.app, env=env, stdout=log, stderr=subprocess.STDOUT,
                                 start_new_session=True)
        self.logs[p] = path
        self.addCleanup(self.stop, p)
        return p

    def stop(self, p):
        if p.poll() is None:
            p.terminate()
            p.wait(timeout=20)

    def until(self, cond):
        deadline = time.monotonic() + 30
        while not cond():
            if time.monotonic() >= deadline:
                self.fail('\n'.join(f'{p.pid}: {f.read_text()}' for p, f in self.logs.items()))
            time.sleep(.05)

    def assert_rejected(self, p):
        self.assertNotEqual(p.wait(timeout=12), 0)
        log = self.logs[p].read_text()
        self.assertIn('another bot', log, log)
        self.assertNotIn('Initializing database...', log)
        self.assertNotIn('Successfully initialized barrier', log)
        self.assertNotIn('Starting dashboard...', log)

    def winner(self, pair):
        self.until(lambda: any(p.poll() is not None for p in pair) or len(list(self.app.glob('bot-*'))) > 1)
        live = [p for p in pair if p.poll() is None]
        self.assertEqual(len(live), 1)
        self.assert_rejected(next(p for p in pair if p != live[0]))
        self.until(lambda: list(self.app.glob('bot-*')))
        return live[0]

    def lease(self):
        with sqlite3.connect(self.db) as db:
            state = dict(db.execute('SELECT key,value FROM bot_sync_state'))
        self.assertEqual(state['guilds_synced'], '1')
        return int(state['bot_sync_lease'])

    def test_reservation_failure_is_fatal_before_init(self):
        for mode in ({'_NILIVE_SUPERVISOR_FD': '9'}, {'DATABASE_PATH': ':memory:'},
                     {'DATABASE_PATH': self.db.as_uri()}):
            with self.subTest(mode=mode):
                p = self.launch(**mode)
                self.assertNotEqual(p.wait(timeout=10), 0)
                log = self.logs[p].read_text()
                self.assertIn('FATAL:', log)
                self.assertNotIn('Initializing database...', log)
                self.assertFalse(self.db.exists())

    def test_incompatible_migration_does_not_report_success_or_keep_the_lock(self):
        with sqlite3.connect(self.db) as db:
            db.execute('CREATE TABLE mvp_cycle_state(guild_id INTEGER PRIMARY KEY, '
                       'cycle_start TEXT NOT NULL, cycle_hours INTEGER NOT NULL, '
                       'last_settled_end INTEGER NOT NULL DEFAULT 0)')
        for _ in range(2):
            p = self.launch()
            status = p.wait(timeout=15)
            log = self.logs[p].read_text()
            self.assertIn('incompatible mvp_cycle_state.last_settled_end', log, log)
            self.assertNotIn('Loading cogs...', log)
            self.assertNotIn('Attempting Discord connection...', log)
            self.assertNotEqual(status, 0, log)

    def test_direct_aliases_dashboard_and_death(self):
        alias = self.app / 'alias.sqlite'
        alias.symlink_to(self.db)
        bot = self.winner([self.launch(), self.launch(DATABASE_PATH=str(alias))])
        os.link(self.db, self.app / 'hardlink')
        self.assert_rejected(self.launch(DATABASE_PATH='hardlink'))
        self.assert_rejected(self.launch('start.sh'))
        self.assertEqual(self.lease(), bot.pid)  # failed preflight did not invalidate the owner
        dashboard = self.launch('dashboard/app.py')
        self.until(lambda: (self.app / f'dashboard-{dashboard.pid}').exists())
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute('SELECT total_score FROM mvp_cycle_scores').fetchall(), [(5,)])
            self.assertEqual(db.execute('SELECT rank_rewards FROM mvp_config').fetchone(), ('[30]',))
        other = self.launch(NERO_ENVIRONMENT='staging', STAGING_DATABASE_PATH='separate.sqlite')
        self.until(lambda: (self.app / f'bot-{other.pid}').exists())
        bot.kill()
        self.assertEqual(bot.wait(timeout=10), -signal.SIGKILL)
        replacement = self.launch()
        self.until(lambda: (self.app / f'bot-{replacement.pid}').exists())
        self.assertIsNone(dashboard.poll())
        self.assertEqual(self.lease(), replacement.pid)

    def test_supervisor_keeps_reservation_through_restart_and_releases_on_exit(self):
        # Use a file-only environment selector: barriers and services must
        # agree on which database to reserve, even with no exported mode.
        (self.app / '.env').write_text('NERO_ENVIRONMENT=staging\n')
        unused = self.app / 'unused.sqlite'
        pair = [self.launch('start.sh', DATABASE_PATH=str(unused), STAGING_DATABASE_PATH=str(self.db))
                for _ in range(2)]
        supervisor = self.winner(pair)
        self.assertFalse(unused.exists())
        self.until(lambda: list(self.app.glob('dashboard-*')))
        self.assertEqual(len(list(self.app.glob('dashboard-*'))), 1)
        self.assert_rejected(self.launch(NERO_ENVIRONMENT='production'))
        os.kill(self.lease(), signal.SIGKILL)
        self.until(lambda: 'Restarting bot in 5s...' in self.logs[supervisor].read_text())
        self.assert_rejected(self.launch(NERO_ENVIRONMENT='production'))
        self.until(lambda: len(list(self.app.glob('bot-*'))) == 2)
        self.stop(supervisor)
        self.assertEqual(supervisor.returncode, 0)
        replacement = self.launch(NERO_ENVIRONMENT='production')
        self.until(lambda: (self.app / f'bot-{replacement.pid}').exists())
        self.assertEqual(self.lease(), replacement.pid)


if __name__ == '__main__':
    unittest.main()
