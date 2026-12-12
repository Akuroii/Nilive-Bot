"""Optional offline Chromium check: python tests/verify_mvp_boost_browser.py.

Requires Playwright, CHROMIUM_EXECUTABLE and the pinned dashboard CDN
packages in NODE_PATH. Missing browser/dependencies are errors, not passes.
Requests go to the real Flask test client; never open a port or call Discord.
"""
import asyncio
from datetime import datetime
import os
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse

from playwright.async_api import async_playwright, expect
from test_dashboard_streak_prestige_mvp import DB, G1, client, rows
from utils import mvp_engine

ASSETS = Path(os.environ['NODE_PATH'].split(os.pathsep)[0])
CDN = {'htmx.org@1.9.10': 'htmx.org/dist/htmx.min.js',
       'jquery.min.js': 'jquery/dist/jquery.min.js',
       'select2.min.js': 'select2/dist/js/select2.min.js',
       'select2.min.css': 'select2/dist/css/select2.min.css'}
MVP = (777000000000000001, 888000000000000001)
BOOST = (771000000000000001, 772000000000000001, 889000000000000001)
SITE = 'https://dashboard.test'


async def check(browser, system, case, clock):
    mvp = system == 'mvp'
    url = '/mvp' if mvp else '/config/boost'
    save = '/api/mvp/config' if mvp else '/api/settings/boost'
    button = '#mvp-save-btn' if mvp else '#save-btn'
    ids = ['mvp-role-picker', 'mvp-channel-picker'] if mvp else [
        'boost-role-one', 'boost-role-two', 'boost-announce-channel']
    saved = MVP if mvp else BOOST
    # Also exercise a partial clear while the *other* list is still pending.
    cleared = {'clear': ids, 'clearRole': ids[:1], 'clearChannel': ids[-1:]}.get(case, [])
    waiting = {'early': ids, 'clearRole': ids[-1:], 'clearChannel': ids[:-1]}.get(case, [])
    with sqlite3.connect(DB) as db:
        db.execute('INSERT OR REPLACE INTO mvp_config(guild_id,mvp_role_id,announce_channel_id,'
                   'winner_ranks,rank_rewards) VALUES(?,?,?,3,\'[150,100,50]\')', (G1, *MVP))
        db.execute('INSERT OR REPLACE INTO boost_config(guild_id,boost1_role_id,boost2_role_id,'
                   'boost2_channel_id) VALUES (?,?,?,?)', (G1, *BOOST))
    c = client(G1)
    gate = asyncio.Event()
    page = await browser.new_page()
    page.set_default_timeout(7000)
    errors = []
    failed_lists = set()
    page.on('pageerror', lambda exc: errors.append(str(exc)))

    async def serve(route):
        req = route.request
        path = urlparse(req.url).path
        asset = CDN.get(path.rsplit('/', 1)[-1])
        if asset:
            return await route.fulfill(path=ASSETS / asset, headers={'Access-Control-Allow-Origin': '*'})
        if not req.url.startswith(SITE + '/'):
            return await route.fulfill(body='', content_type='text/css')  # external fonts
        if path in ('/api/guild/roles', '/api/guild/channels'):
            fields = ids[:-1] if path.endswith('roles') else ids[-1:]
            if case == 'lateOptions' or fields[0] in waiting:
                await gate.wait()
            if case == 'failedOptions':
                failed_lists.add(path)
                return await route.fulfill(status=503, json={'error': 'simulated outage'})
            options = saved[:-1] if path.endswith('roles') else saved[-1:]
            if case == 'unavailable':
                options = (456,)
            return await route.fulfill(json={'results': [{'id': str(n), 'text': str(n)} for n in options]})
        if path == save and req.method == 'GET' and case == 'lateConfig':
            await gate.wait()
        headers = {k: v for k, v in req.headers.items() if k.startswith('x-') or k == 'content-type'}
        res = c.open(path, method=req.method, headers=headers, data=req.post_data)
        if res.status_code != 200:
            errors.append((path, res.status_code))
        await route.fulfill(status=res.status_code, body=res.data, content_type=res.content_type)
        res.close()

    await page.route('**/*', serve)
    try:
        await page.goto(SITE + url)
        assert await page.evaluate('!!(window.htmx && window.NeroSelect && window.jQuery?.fn.select2)')
        if case == 'board':
            await verify_board(page, clock)
        else:
            if mvp:
                await page.click('#tab-config')
            if case == 'lateConfig':
                await page.wait_for_selector('#mvp-channel-picker.select2-hidden-accessible', state='attached')
                await page.wait_for_selector('#mvp-role-picker.select2-hidden-accessible', state='attached')
                await expect(page.locator(button)).to_be_disabled()
                gate.set()
            await expect(page.locator(button)).to_be_enabled()
            if case == 'lateOptions':
                await page.wait_for_timeout(1050)  # past the former 800 ms timer
                gate.set()
            for field in ids:
                if field in waiting:
                    await expect(page.locator('#' + field)).to_have_attribute('data-ns-fetching', '1')
                elif case == 'failedOptions':
                    await expect(page.locator('#' + field)).not_to_have_attribute('data-ns-fetching', '1')
                    await expect(page.locator('#' + field + ' option')).to_have_count(0)
                else:
                    await page.wait_for_selector('#' + field + '.select2-hidden-accessible', state='attached')
                if field in cleared:
                    await page.click('#' + field + ' + .select2 .select2-selection__clear')
                    await page.keyboard.press('Escape')
                    await expect(page.locator('#' + field)).to_have_value('')
            if case == 'failedOptions':
                assert failed_lists == {'/api/guild/roles', '/api/guild/channels'}
            async with page.expect_response(lambda r: r.url == SITE + save and r.request.method == 'POST') as sent:
                await page.click(button)
            response = await sent.value
            assert response.status == 200 and (await response.json())['success']
            gate.set()
            query = ('mvp_role_id,announce_channel_id FROM mvp_config' if mvp else
                     'boost1_role_id,boost2_role_id,boost2_channel_id FROM boost_config')
            result = rows('SELECT ' + query + ' WHERE guild_id=?', G1)
            print(system, case, response.status, result, flush=True)
            expected = tuple(None if field in cleared else n for field, n in zip(ids, saved))
            assert result == [expected], result
            if case not in ('failedOptions', 'unavailable'):
                for field, n in zip(ids, expected):
                    await expect(page.locator('#' + field)).to_have_value(str(n) if n else '')
        assert not errors, errors
    finally:
        gate.set()
        await page.close()


async def verify_board(page, clock):
    table = page.locator('#mvp-scores-tbody')
    await expect(table).to_contain_text('No activity in the active cycle')
    await page.click('#tab-history')
    history = page.locator('#tab-content-history')
    for text in ('Previous', '49.5', '150', '2026-11-17 · 06:00', '2026-11-17 · 12:00'):
        await expect(history).to_contain_text(text)
    await page.click('#tab-config')
    await expect(page.locator('#mvp-cycle')).to_have_value('6')
    await expect(page.locator('#mvp-ranks')).to_have_value('3')
    await page.click('#tab-scores')
    refresh = page.locator('button[hx-target="#mvp-scores-tbody"]')
    clock.now.return_value = datetime.fromisoformat('2026-11-18T04:00:00+00:00')
    await refresh.click()
    await expect(table).to_contain_text('42122')
    await expect(table).to_contain_text('42124')
    await expect(table.locator('tr')).to_have_count(2)
    assert (await table.inner_text()).count('🥇') == 2
    clock.now.return_value = datetime.fromisoformat('2026-11-18T10:00:00+00:00')
    await refresh.click()
    await expect(table).to_contain_text('42123')
    await expect(table.locator('tr')).to_have_count(1)
    clock.now.return_value = datetime.fromisoformat('2026-11-18T16:00:00+00:00')
    await refresh.click()
    await expect(table).to_contain_text('No activity in the active cycle')
    await page.reload()
    await expect(table).to_contain_text('No activity in the active cycle')
    await expect(history).to_contain_text('Previous')
    print('MVP mixed key hidden; tied gold → next → empty; history, Cairo times, config and reload OK')


async def main():
    with sqlite3.connect(DB) as db:
        opened, cut = '2026-11-18T03:05:00+00:00', '2026-11-18T04:00:00+00:00'
        later = '2026-11-18T10:00:00+00:00'
        db.execute('INSERT INTO mvp_cycle_state(guild_id,cycle_start,cycle_hours) VALUES(?,?,6)', (G1, opened))
        for uid, key, last in ((42120, opened, cut), (42122, cut, cut), (42124, cut, cut), (42123, later, later)):
            db.execute('INSERT INTO mvp_cycle_scores(guild_id,cycle_start,user_id,total_score,last_activity_at) '
                       'VALUES (?,?,?,9.5,?)', (G1, key, uid, last))
        end = '2026-11-17T10:00:00+00:00'
        db.execute("INSERT INTO mvp_history(guild_id,user_id,user_display_name,score,cycle_start,cycle_end,rank) "
                   "VALUES (?,42121,'Previous',49.5,'2026-11-17T04:00:00+00:00',?,1)", (G1, end))
        db.execute('INSERT INTO mvp_payouts(guild_id,cycle_end,rank,user_id,coins_credited) '
                   'VALUES(?,?,1,42121,150)', (G1, end))
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.environ['CHROMIUM_EXECUTABLE'],
                                           args=['--disable-dev-shm-usage', '--disable-gpu'])
        print('Chromium', browser.version)
        failures = []
        with patch('utils.discord_user_cache.resolve_users', AsyncMock(return_value={})), \
             patch('utils.boost_ledger.inspect_dashboard_boost_health', return_value={'warnings': []}), \
             patch.object(mvp_engine, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat('2026-11-18T03:47:00+00:00')
            for system in ('mvp', 'boost'):
                for case in ('early', 'lateOptions', 'lateConfig', 'unavailable', 'failedOptions',
                             'clear', 'clearRole', 'clearChannel'):
                    if system == 'boost' and case == 'lateConfig':  # config is server-rendered
                        continue
                    try:
                        await check(browser, system, case, clock)
                    except AssertionError as exc:
                        failures.append((system, case, str(exc)))
            try:
                await check(browser, 'mvp', 'board', clock)
            except AssertionError as exc:
                failures.append(('mvp', 'board', str(exc)))
        await browser.close()
        assert not failures, failures


if __name__ == '__main__':
    asyncio.run(main())
