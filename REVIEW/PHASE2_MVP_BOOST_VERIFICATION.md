# Phase 4 · MVP and Booster verification

**12 December 2026 UTC · READY FOR PR REVIEW for one guarded gateway per local Linux SQLite file. Not a deployment sign-off.** Both Phase 3 blockers have a tested resolution within that model. A mixed score is **held, not settled**; the next clean interval can pay. A competing bot is **refused at launch**, not made safe to run in parallel. There is no multi-writer or lossless-ingestion claim.

| Decision | Evidence on this candidate |
|---|---|
| Legacy cutover | Reproduced both a visible crossing and an old write that hid the crossing. Preserved the entire ranking, issued no award for it and credited only later clean winners. Interrupted the cursor move on both sides of commit. |
| Writer exclusion | Direct and supervised launches, simultaneous starts, aliases, paused and killed owners, restarts and a working dashboard. The losing launcher exited nonzero before migration, auth reset or Discord. Deliberately bypassing startup still reproduces the wrong winner. |
| Payment, roles and messages | Real SQLite transactions, process death and two fresh restarts per fault. No duplicate credit or simulated role grant/send in the checked sequences. **A send can be lost.** Ambiguous Booster operations are not permission to retry. |
| Dashboard | Real Chromium, HTMX, Select2 and Flask routes. **15** saves verified by SQLite readback; hidden old key → tied leaders → next period → empty, with history intact. Discord and guild option responses were simulated. |
| Regression scope | **18/18 focused commands exited 0**. Same 11 commands failed on both full comparison runs: **108/119** clean vs **109/120** patched. All 48 patched failure diagnostics reproduced on clean code, three in timing controls. Two separate browser failures and an intermittent shutdown hang also reproduce on clean code. **Not an all-green suite.** |

No commit, push, PR, merge or deployment. No production data inspected or changed; no live Discord mutation. No new command, permission expansion, runtime dependency or Phase 4 schema change. This report supersedes the archived Phase 3 decision below.

**Before rollout:** stop older writers, verify the host supports the documented lock and WAL model, and run the [read-only inventory](#operator-checklist-and-read-only-inventory) on a consistent authorized copy. A legitimate but unprovable first interval can also be held. No compensation was inferred or applied.

## What was tested

Branch `arena/bceba1ce-nilive-bot`, base and local HEAD `10415a2f456ef20825c6aff3fc594f446399a364`. All changes are local and unstaged. The results are **not** results for the clean commit alone.

| Snapshot | Identity (report excluded) |
|---|---|
| Clean baseline | Fresh `git archive` of HEAD, 778 files. Not a claim about the current remote tip. |
| Preserved Phase 3 | 33 paths, 284,906 bytes, SHA-256 `938ec4bbd310707f0b5bae1e9bc1e804a8ebc2cf640402465c0ad0fb1b7a67b1`. Verified all 781 files. Prior report: 49,981 bytes, `df96974f7eb53fe330dfa48b26601779afdc8a7b5bc7c5105966a70b76ed2d14`. |
| Tested Phase 4 | **40 paths** (34 tracked changes + 6 new), **348,366 patch bytes**, SHA-256 **`1a296fe4c9d7950edcabb17bf6889598ab3bd7c2bf62a57ca2b37a96f302ffab`**. Reapplied with `git apply --whitespace=error` to a separate fresh archive. Matched contents and executable bits of all 784 files to the checkout. This report is path 41. |

**17 paths changed since Phase 3.** Runtime: `main.py`, `start.sh`, `database.py`, `utils/{startup_barrier,mvp_engine,mvp_roles}.py`, `cogs/boost.py`. Operating model: `STAGING.md`. Regression work: `test_timed_ownership.py`, `tests/{test_boost_delivery,test_boost_event_path,test_bot_writer,test_dashboard_streak_prestige_mvp,test_mvp_boost_crash,test_mvp_phase3,test_mvp_post_restart_settlement,verify_mvp_boost_browser}.py`. The earlier dashboard fixes are retained; this round expanded their verification.

`$Q` denotes the isolated test area `/tmp/nilive-phase4.7Cx4JTz8`. Its local fault scripts, archives and logs are scratch evidence, **not** dependencies or deliverables. Repository tests are named separately. All tables report observed exit codes and output summaries; repeats and filtered tests are not added to the comparison totals.

### Same regressions before and after

Rebuilt the Phase 3 implementation and put **only** the five test files addressed by these commands on top of it. Verified their bytes against the final tests and the remaining files against Phase 3. Clean HEAD, Phase 3 plus these tests, and the complete Phase 4 candidate are distinct controls.

| Command | Phase 3 + same tests | Phase 4 |
|---|---|---|
| `python tests/test_bot_writer.py -k direct_aliases -k supervisor_keeps -k incompatible_migration` | 1 · Ran 3, FAILED (failures=3) | 0 · Ran 3, OK |
| `python -m pytest -q tests/test_mvp_phase3.py -k "legacy_hold or legacy_aggregate or first_clean_key or early_force_overlap or recovery_does_not_grant"` | 1 · 9 failed, 49 deselected, 1 warning | 0 · 9 passed, 49 deselected, 1 warning |
| `python -m unittest tests.test_dashboard_streak_prestige_mvp.MvpBoard` | 1 · Ran 2, FAILED (failures=1) | 0 · Ran 2, OK |
| `python tests/test_boost_event_path.py` | 1 · 15/16 checks passed | 0 · 16/16 checks passed |
| `python tests/test_boost_delivery.py -k ambiguous_welcome` | 1 · Ran 1, FAILED (failures=1) | 0 · Ran 1, OK |

The old launchers admitted two owners, and an incompatible migration logged a fatal error but returned 0. The old board included `81121`. Re-delivery sent two Booster messages, cancellation plus retries attempted three, and a stale cache caused a second MVP role request. The nine selected MVP failures include new invariants such as first-key provenance; they do not represent nine different incidents.

## 1. Legacy MVP intervals no longer block later payouts

**Why the last timestamp is insufficient.** HEAD accumulated totals on the rolling cursor and overwrote `last_activity_at` on each upsert. In a database created with that code, 1 point before **06:00 Cairo**, 100 just after, then a delayed 1 stamped one microsecond before 06:00 produced **102** with a perfectly plausible pre-cut timestamp. The other member had 40. Phase 3 displayed 102, recorded it as the winner ending 06:00 and paid 50. Even an aligned midnight start did not make that payment valid. The DB cannot reconstruct the split, and discarding just the suspect member would invent a different ranking.

**Decision in `utils/mvp_engine.py`:**

1. `_needs_review` checks an existing hold, missing/invalid/out-of-window timestamps **and** the origin of a populated cursor. Without `last_settled_end` or a matching `mvp:initial-key`, that populated open key is unproved. This deliberately also holds **apparently clean** legacy totals. The old writer did not partition events into future keys. Empty keys are not automatically holds.
2. `record_activity` stamps the first clean open key in the **same transaction** as the score. A queued later score cannot certify the old key. `_write_keys` caches one validated DB/key/duration per guild only after commit; it never authorizes reads or payment. `active_scores` hides the entire suspect key from the slash command, dashboard, refresh and count. An attempt to append to that interval returns `False` and logs it. **Until the cut, that activity gets no MVP credit.** Nothing is shifted to a later key as compensation.
3. Before the real Cairo boundary, an early force cannot discard or pay the old key. Once due, `_commit_cycle` rechecks the cursor, rows, hold status, config and pending work. In one `BEGIN IMMEDIATE` transaction it records `guild_settings_kv(guild_id, 'mvp:legacy-hold:' + exact_start, end_utc)` and moves past the interval. The marker and raw `mvp_cycle_scores` rows survive. No split, deletion, payout, new history, ledger entry, balance change, role award or announcement **for the hold**. Existing history or payout at the proposed end remains an error, not automatic recovery.
4. A hold is **not a winnerless settlement**. Preserve the previous checkpoint, including a verified empty one; if absent, only history ending exactly at the old cursor can preserve a legacy award. Never use the latest old history by itself. Otherwise the checkpoint stays NULL and the clean successor is marked. `utils/mvp_roles.current_award` and `utils/timed_ownership.mvp_role_entitled` agree. The loop can still repair the prior verified award. The next real empty settlement clears it.
5. The hold logs `preserved for manual review, no settlement` and returns `None`. It ends that catch-up pass; subsequent passes can settle the clean backlog. The generic no-close reply from `/mvp_force` is **not** a receipt; check the log and inventory. The five-minute loop processes at most eight settlements per guild per pass. Already-scored later keys are drained before a duration change could strand or backdate them. Unscored gaps do not get fictional winners. A genuine early-force race defers instead of writing a hold.

**Regression coverage:** the `legacy_hold*`, `legacy_aggregate*`, `first_clean_key*`, `early_force_overlap*`, duration, membership, force and queued-writer cases in `tests/test_mvp_phase3.py`; both `MvpBoard` cases in `tests/test_dashboard_streak_prestige_mvp.py`. The payable restart and timed-ownership fixtures now call the real writer instead of inserting an unproved first aggregate. Valid board fixtures supply `last_activity_at`; role doubles support a fresh lookup. The negative tests use raw inherited aggregates. No Phase 3 named test was dropped or new skip/xfail added in the changed harnesses.

| Additional command | Exit · observation |
|---|---|
| `python $Q/legacy.py` | 0 · ordinary and forced upgrade from HEAD, guild 41004. `03:05–04:00 UTC`, totals 101 and 40 (141). Child death 82 before commit left the old cursor and no marker; death 83 after left the next cursor, marker and NULL checkpoint. Same original rows, balances, payout/history/ledger counts in both. Then 06–12 and 12–18 Cairo winners scored 7.5 and 20, **one** 50-coin credit, grant and send per clean interval. Legacy daily score 2,200 unchanged. |
| `python $Q/hidden.py` and `python $Q/hidden.py grid force` | Phase 3 **1 each**, `payouts [(50,)] history [(102,)]`. Final **0 each**: no old board, history or payment; 102 and 40 preserved; next score 10 wins 50. |
| `python $Q/hidden.py grid` and `python $Q/hidden.py force` | 0 each · same result for the other grid/force combinations. |
| `python $Q/edge4.py` | 0 · queued three writes during the cursor move: rollback, retain all three, retry once, pay the two due periods, show the third. Concurrent disable/6→3 edit aborted the stale hold; re-enable used the old cut then a 3-hour period. Prior tie and prior empty checkpoints survived reinit and retry; entitlements agreed; a later verified empty cycle cleared the role. |
| `python $Q/cairo.py` | 0 · 11,688 six-hour windows in 2023–30: 11,672 normal, 8 five-hour and 8 seven-hour. 46,752 probes and 11,688 shortened-cycle anchors. 61,824 UTC/naive pairs around 16 DST transitions for lengths 1–168 hours. |
| `python $Q/readtests.py` | 0 · inventory before and after migration, held/open/empty/already closed and malformed fixtures; DB content hashes unchanged. |

### Operator checklist and read-only inventory

1. **Before any authorized rollout**, identify all writers and the exact SQLite file. Obtain a protected, consistent offline backup using a WAL-aware backup procedure. Do not copy only the main file from a live WAL database. Run the inspection on the **copy**, from an isolated copy of this candidate with its Python dependencies and no `.env`. The number of affected real guilds is unknown.
2. Compare each listed guild, exact start, end and totals with the source rows, `mvp_history`, `mvp_payouts`, balances and `transaction_ledger`. Keep the original backup and an audit of any adjudication. An invalid cursor, conflicting existing payment, missing table or failed check needs investigation, **not** a retry loop or manual cursor edit. This is not a repair script or a general corruption scanner.
3. After the boundary and a successful enabled, available guild pass, `unprocessed` should become `held`. Check that later clean periods progress and credit once. Preserve the marker and original rows. Only a trustworthy external event record could justify reconstructing a split; otherwise any compensation needs a separate explicit decision. Do not force, clear a marker, overwrite timestamps or rerun old code to manufacture a payout.

The following uses **the candidate's own decision rule**, a read-only URI, `query_only` and a single read snapshot. It neither calls `init_db()` nor uses an application database path for the input. Set `COPY` to the existing offline copy. It prints `guild start end state row_count total`; a blank result is not proof that already closed intervals were correct.

```bash
env -i PATH="$PATH" OWNER_ID=1 DATABASE_PATH=:memory: python -B - "$COPY" <<'PY'
import asyncio, sys, aiosqlite
from pathlib import Path
from utils import mvp_engine as m

async def inspect(file):
    uri = Path(file).resolve(strict=True).as_uri() + '?mode=ro'
    async with aiosqlite.connect(uri, uri=True) as db:
        await db.execute('PRAGMA query_only=ON')
        await db.execute('BEGIN')
        cols = {r[1] for r in await (await db.execute('PRAGMA table_info(mvp_cycle_state)')).fetchall()}
        found = {(g, k[len(m._HOLD):]): ('held', end) for g, k, end in await (await db.execute(
            "SELECT guild_id,key,value FROM guild_settings_kv WHERE key GLOB 'mvp:legacy-hold:*'")).fetchall()}
        async with db.execute('SELECT guild_id,cycle_start,cycle_hours FROM mvp_cycle_state') as c:
            async for g, k, h in c:
                if (g, k) in found:
                    continue
                try:
                    end = m._iso(m.cycle_bounds(m._parse(k), h)[1])
                    scores = await (await db.execute('SELECT NULL,NULL,last_activity_at FROM mvp_cycle_scores '
                        'WHERE guild_id=? AND cycle_start=?', (g, k))).fetchall()
                    if scores and ('last_settled_end' not in cols or await m._needs_review(db, g, k, h, scores)):
                        found[g, k] = ('unprocessed', end)
                except (ValueError, TypeError, OverflowError, ZeroDivisionError):
                    found[g, k] = ('invalid cursor; investigate', None)
        for (g, k), (state, end) in sorted(found.items()):
            n, total = await (await db.execute('SELECT COUNT(*),SUM(total_score) FROM mvp_cycle_scores '
                'WHERE guild_id=? AND cycle_start=?', (g, k))).fetchone()
            print(g, k, end, state, n, total)

asyncio.run(inspect(sys.argv[1]))
PY
```

Example from the scratch upgrade: `41004 2026-11-18T03:05:00+00:00 2026-11-18T04:00:00+00:00 held 2 141.0`. Before the move the same line said `unprocessed`. Disabled guilds are included in the inventory even if not currently being settled.

## 2. A second gateway cannot enter through the supported launchers

`Dockerfile` calls `bash start.sh`. The supervisor runs one `main.py` gateway plus `dashboard/app.py`. The dashboard initializes SQLite and writes configuration, **not** gateway scores or settlements. The gateway's observation and member locks are local to one event loop. SQLite cannot see another process's waiting Python task. The chosen control is therefore **exclusion before startup**, not a delay or a claim that transactions order unseen events.

- `utils/startup_barrier.py::reserve_bot_database` takes a nonblocking exclusive Linux `flock` on the configured **regular file**, checks the descriptor against the path, and fails closed on invalid or unavailable reservations. `main.py::main` takes it before initialization and cog loading, also for direct launches. Fatal initialization now exits 1. `database.init_db` handles a bare relative filename via its absolute parent directory.
- `start.sh` resolves the selector with dotenv, opens FD 9 and passes that same open file description through the first barrier, pre/post-exit barriers, bot and shutdown. A child verifies and locks it; the environment flag alone is not admission. No child explicitly unlocks it. The dashboard closes FD 9 before exec. A losing supervisor cannot clear `guilds_synced` or purge `bot_sync_lease` on the live owner. SQLite's own POSIX locks and the dashboard continue to work.
- **Scope and handoff:** follow `STAGING.md`. Stop old unguarded services and wait for exit **before** starting one new supervisor, or one direct bot with a separate dashboard. No rolling overlap. Keep a stable path and inode, one WAL namespace, local Linux lock support and one gateway loop. No network filesystems, replicas, SQLite URIs, memory DBs, DB swaps or independent scoring workers. Never unlink a database to break a lock. The last owner exiting releases it. Staging path separation checks absolute names, not inode aliases. Use separate physical files and separate test identities.
- **Rollback:** stop all owners first. Do not run the old rolling writer against the new data: it neither honors the reservation nor understands held or already partitioned scores. Preserve the current snapshot. Rehearse recovery offline and reconcile post-backup payments and remote effects before choosing a restore; restoring a stale DB alone can replay effects.

| Command | Exit · observation |
|---|---|
| `python tests/test_bot_writer.py` | 0 · Ran 4, OK. Direct/supervised contenders, symlink and hardlink, surviving auth lease, independent staging file, real Flask config POST/GET, SIGKILL takeover, supervised restart gap, bad FD/URI/memory and two incompatible migration boots. Discord login and Flask listening socket stubbed. |
| `python $Q/relative.py` | HEAD 1 · empty parent `FileNotFoundError`; patch 0 · `separate OK`. |
| `python $Q/overlap.py` and `python $Q/overlap.py force` | HEAD and Phase 3 **1 each**: second gateway admitted; the 5-point user got 100, the 22-point pre-cut writer was orphaned on HEAD or rejected on Phase 3. Final **0 each**: rival exited 1 before init, including during payment. On the owner, writes at cut−1 µs, cut and cut+1 µs caused rollback, then one payment of 100 to user 2 (22); user 3 had 25 in the next interval. |
| `python $Q/overlap.py early` | 0 · no cut committed; stale force deferred, no bogus hold, a fresh force one minute later paid the 25-point leader once. Next boundary still 06:00 Cairo. |
| `python $Q/supercrash.py` | 0 · actual `/proc` FD info showed `FLOCK WRITE` on the bot, no flock on the dashboard. Paused owner kept the reservation past 5 seconds. After killing the master, then the supervisor loop, the surviving gateway still excluded rivals. Once it died, dashboard alone did not block a direct replacement. |
| `python $Q/overlap.py raw` and `python $Q/overlap.py force raw` | **1 each on the candidate**, intentional negative controls. A custom process calling the engine without launcher admission still produced the wrong payment to user 1. This is an advisory launch guard, **not** distributed event ordering. |

The overlap probe uses `main.main()` with cog loading and the network stubbed, the actual reward path and a pause inside the write transaction. `tests/test_bot_writer.py` separately exercises the real entry scripts and cog loading. The local pending fence covers events observed before submission of COMMIT. It cannot recover in-memory events lost to death or retroactively credit a late arrival after a period is closed. If overlapping writers or lossless replay are required, **do not use this design for that deployment**. That needs an agreed durable ingress and cutoff protocol.

## 3. Restart and Discord effects

**MVP.** Payment, ledger, payout, history and checkpoint commit as a unit. `utils/mvp_roles.py` now fetches the member before a missing-winner grant, then rechecks the award and cache. An apparently complete but stale cache is not sufficient to repeat an already-applied grant. See `test_recovery_does_not_grant_again_on_stale_gateway_absence`, the actual ledger-abort, cancellation, partial-enumeration, conflict and role-repair cases. The configured MVP role remains **exclusive**; use a dedicated role. Other systems' ownership records are not erased. No proof of an award means no guessed winner or blanket strip.

**Booster.** `cogs/boost.py::_claim_welcome` conditionally commits one attempted-send watermark per guild/member (`boost:welcome:<user_id>`) for the normalized `premium_since`. It checks enabled config and channel, then the live session before sending. Same/older sessions, restarts, concurrent handlers and announcement-only configs cannot re-earn a send by losing the response. A newer session can. See `tests/test_boost_event_path.py` and `test_restart_after_ambiguous_welcome_does_not_reannounce`. This is at-most-one **application attempt**, not a durable outbox. Both types of announcement can be lost; neither Discord transport behavior nor exactly-once remote delivery was proven.

`python tests/test_mvp_boost_crash.py` → **0 · Ran 2, OK**. Eight fault points, each followed by two spawned clean processes on the same scratch DB. `os._exit` bypassed Python cleanup. A separate file simulated remote receipts. Checked SQLite integrity and foreign keys after each child.

| Fault injected | Result after recovery |
|---|---|
| MVP during payment (94), just after commit (95), after remote add (92), after send (93) | Death 94 rolled back all four payment-side tables; the other deaths left one row each. Every scenario ended with one payout/balance/ledger of **135**, one history score **9.5**, checkpoint **04:00 UTC**, and one add. Sends: 1, 0, 0, 1 respectively. Role recovery does not replay the announcement. |
| Booster after reservation (96), after claim without proof (91), remote add (92), send (93) | Pending repaired; unknown request stayed `in_flight` with no blind add; applied grant became `delivered`. Adds: 1, 0, 1, 1. With the transition redelivered, each case recorded one simulated welcome. |

`utils/boost_ledger.py` and `utils/boost_roles.py` still distinguish positive session evidence from permission to grant. The delivery, ledger, member-level and role-race checks cover manual removal, suppression across restart, reboost, history replay, deterministic vs uncertain HTTP, current configuration, shared claims, managed/native roles and guild isolation. An undocumented absence needs review. Missing messages and guild-wide counts do not establish a member's 2→1 change. Check `[BOOST]` and `[MVP]` diagnostics, current membership, permissions and role mappings before intervention.

## 4. Storage and dashboard

**Storage.** `python $Q/storage.py` → **0**. Compared every seeded row and `sqlite_master` object. HEAD: 257 objects (114 tables, 138 indexes, 5 triggers); 22 serialized rows including internal rows, SHA-256 `b5bc109fa233f64b3eb2dd50b49abac2a24faab9a4ab958d2662d0adf047b9b8` for this final run. Fresh and upgraded schemas matched at 259 objects (115/139/5). Only the approved nullable `mvp_cycle_state.last_settled_end TEXT`, `member_boost_role_state` and its automatic primary-key index differ. New evidence uses **existing** guild-scoped KV storage. No award backfill or balance rewrite.

Direct upgrade, death 83 or injected DDL error 1 before delivery-table creation, and both partial orders all converged after two inits; existing values retained, new checkpoint NULL. Synchronized **2- and 6-process** fresh and seeded initialization succeeded. WAL, `integrity_check=ok`, no FK violations. Wrong checkpoint type/nullability and a five-part delivery key failed initialization (child 1) without discarding existing rows. `test_db_migration_concurrency` covers the compatibility checks and legacy claim-column races; this is not a validator for every manual DDL variant. Parallel DB initialization does **not** imply parallel gateways are supported.

**Browser.** `python tests/verify_mvp_boost_browser.py` → **0**, Chromium 140.0.7339.0. Same byte-for-byte external harness `python $Q/browser/controls4.py` → **1** on HEAD and **1** on Phase 3. HEAD lost MVP role/channel on late config or late options and Booster values on early save, absent/503 lists and partial clears. Phase 3 retained the saves but exposed the mixed board. The final run passed the previously failing cases. No production credentials, OAuth or external Discord calls in this probe.

- Eight MVP saves: pending lists, options after 1,050 ms, late config, missing selected options, HTTP 503 on lists, clear all, clear role, clear channel. Seven Booster saves: same except server-rendered config. All 15 POSTs returned **200 + success**, then read the expected 18-digit IDs or intentional NULLs in SQLite. Clearing one field while the other list was still pending retained the untouched selection. The JS regression also covers edit paths.
- The real `/mvp` and `/api/mvp/scores` refresh hid old `42120`; at 04:00 UTC `42122` and `42124` shared gold; at 10:00 only `42123`; at 16:00 empty, including after reload. History showed 49.5 points, 150 coins and 06–12 Cairo. Config showed 6 hours and 3 ranks. `active_scores` also supplies the overview count and slash list. It is a board, not the final membership and threshold filter.

## 5. Focused results

Eighteen separate candidate commands. Clean comparators come from the clean matrix or separate invocations for the three filtered commands, JS and minigame migration. A filter passing does not green its full suite.

| Command | Clean HEAD | Phase 4 |
|---|---|---|
| `python -m pytest -q tests/test_mvp_phase3.py` | 0 · 17 passed, 1 warning | 0 · 58 passed, 1 warning |
| `python tests/test_boost_delivery.py` | — | 0 · Ran 40, OK |
| `python -m unittest test_db_migration_concurrency` | 0 · Ran 9, OK | 0 · Ran 16, OK |
| `python tests/test_mvp_post_restart_settlement.py` | 0 · 5/5 checks passed | 0 · 8/8 checks passed |
| `python -m unittest tests.test_dashboard_streak_prestige_mvp` | 0 · Ran 15, OK | 0 · Ran 17, OK |
| `node scripts/test_dashboard_streak_prestige_mvp.js` | 0 · 20 JS checks passed | 0 · 23 JS checks passed |
| `python test_timed_ownership.py -k booster -k unboost -k boost1 -k boostcolour -k BoosterColour -k boost_role -k mvp -k rollover` | 0 · Ran 30, OK | 0 · Ran 30, OK |
| `python scripts/test_vi_lifecycle.py -k boost_listener -k new_boost -k departure -k reconnect -k still_boosting` | 0 · Ran 10, OK | 0 · Ran 10, OK |
| `python scripts/test_inventory_concurrency_audit.py -k mvp -k booster -k recorded_entitlement` | 0 · Ran 13, OK | 0 · Ran 13, OK |
| `python -m unittest test_boost_role_race` | 0 · Ran 10, OK | 0 · Ran 10, OK |
| `python scripts/test_boost_ledger.py` | 0 · Ran 10, OK | 0 · Ran 10, OK |
| `python tests/test_boost_dashboard_fix.py` | 0 · Ran 10, OK | 0 · Ran 10, OK |
| `python tests/test_boost_event_path.py` | 0 · 15/15 checks passed | 0 · 16/16 checks passed |
| `python tests/test_boost_member_level.py` | 0 · 18/18 checks passed | 0 · 18/18 checks passed |
| `python tests/test_dashboard_boost_security.py` | 0 · Ran 11, OK | 0 · Ran 11, OK |
| `python scripts/test_booster_rewards.py` | 0 · ALL BOOSTER REWARD CHECKS PASSED | 0 · ALL BOOSTER REWARD CHECKS PASSED |
| `python scripts/test_minigame_migration.py` | 0 · ALL MIGRATION TESTS PASSED | 0 · ALL MIGRATION TESTS PASSED |
| `python tests/test_slash_command_default_permissions.py` | 0 · Ran 16, OK | 0 · Ran 16, OK |

The serial safety batch also recorded `python tests/test_supervisor_start_sh.py` **0 · Ran 6, OK**, `python tests/test_oauth_token_vault.py` **0 · Ran 22, OK** and `python tests/test_guild_lifecycle_production.py` **0 · Ran 16, OK**. Overall **11/12** zero in that batch, not 12/12: its last process required termination as detailed below.

## 6. What remains nonzero

Both broad runs used the same 119 commands, plus the candidate-only Booster delivery harness. **All 119 shared exit codes matched**, including 11 exits of 1. The extra zero is a new harness, not a repaired baseline failure. The three additional Phase 4 repository checks for launchers, process death and Chromium are reported separately, outside these 120 commands.

`python -B $Q/compare4.py` → **0**: `direct 45 timing controls 3 unmatched 0 clean only 0`. Compared test/subtest IDs, test frames and assertion text, error payloads and line-oriented failures. Normalized variable times but preserved differing timestamp deltas. Compared the AFK expression's AST independently. A matching filename alone did not establish equivalence. These failures remain open; a baseline reproduction is **not** a waiver.

| Command (full invocations in the matrix) | Clean vs candidate and interpretation |
|---|---|
| `test_timed_ownership.py` | Both 5 failures/247. Prestige removals 6521, 9704, 9833 and missing tier-1 keep logs for 9704, 9831. Same assertions; targeted MVP/Booster subset 30 OK. |
| `scripts/test_leveling_voice_hard_blocks.py` | Both 9 identical guard-OFF legacy tick/minute mismatches: alone, bot, separate channels, server/self deaf, AFK with one/two humans, alone+muted, deaf+muted. The harness expects filtering even with the guard off; both engines dispatch those minutes. Not the XP assertion. No change to this eligibility policy. |
| `scripts/test_prestige_rank_and_item_identity.py` | Both 4 failures/24. Auto-wear, stored inventory and equip-surface expectations. |
| `scripts/test_phase1_prestige.py` | Both 1 failure/37. Expected no VI inventory entry, found one. |
| `scripts/test_vi_lifecycle.py` | 3 → 4 failures/38. Both expect role 303 restored but see `[]`; activation and stock 0 change inventory. Extra `stock='invalid'` is a one-second `updated_at` difference, reproduced below. |
| `scripts/test_phase2_backend.py` | 15 failures + 1 error → **16 failures + 2 errors**/39. Shared 11 canonical, 3 no-write and stock 0 inventory comparisons, `KeyError: 'embed'` at −1. Extra `stock='garbage'` difference and `stock=0.5` missing embed reproduced together. The no-write comparison fails on an inventory row, not proof of an extra debit. |
| `tests/test_prestige_phase2.py` | Both 1 failed, 18 passed. Shop confirmation `edited[0]` raises `IndexError` at 256. |
| `tests/test_streak_v2_prototype.py` | Both 2 failed, 26 passed. Cases 04 and 20 require a public receipt channel (`ValueError`). |
| `scripts/test_afk_dashboard.py` | Both `ast.literal_eval` failures on `COMMAND_CATEGORIES`, an identical `ast.DictComp` at `dashboard/app.py` 2321 → 2320. Harness incompatibility. |
| Root `test_booster_rewards.py` | Both blocked at 173 by `Invalid Reward Role` / Discord `SSLError`. This is **not** `scripts/test_booster_rewards.py`, which passed. See the offline control below. |
| `test_pr105_fixes` | Both 2 failures/74. Legacy role 400 vs 200 due to SSL; separately a title with `xp_boost_multiplier: 2` returns 200 vs 400. The latter is **not** explained by SSL. |

**Timing controls.** `python scripts/test_vi_lifecycle.py -k test_stock_level_and_role_fields` and `python scripts/test_phase2_backend.py -k test_shop_ignores_invalid_stock` ran ten paired times each, plus 32 additional clean backend runs. All **72 exited 1** with at least the stock 0 assertion. Clean VI run 1 reproduced `'invalid'` at lines 90/43 (`17:53:42→43` vs patch `17:52:44→45`). Clean backend run 16 reproduced `'garbage'` at 84 (`17:55:36→37` vs patch `17:52:26→27`), then missing `embed` at 88 on 0.5. A failed inventory assertion can skip the intervening activation cleanup and affect the next subtest. All 38 patched filtered diagnostics had clean counterparts. Full-run failures were not replaced by reruns.

**Offline role control.** Supplied synthetic `fetch_guild_roles_and_bot_member` data only. `python -m unittest test_pr105_fixes.LegacyRoleApiTests` → **0 · Ran 1, OK** on each. `python test_booster_rewards.py` → **1** on each, now at 297: expected English retry/lock text, got the Arabic footer with one retryable failure and two locked. The separate `scripts/` version supplies roles and checks Arabic. No change to validation.

**Two npm skips are not passes.** Both `npm test` logs report 39 harnesses, two skipping browser automation. Ran those scripts separately on both trees against `python scripts/preview_minigames_dashboard.py 5377` with a disposable synced demo guild, local CDN scripts and real Chromium. `node scripts/test_moderation_smooth_navigation.js` → **1 each**, line 161: quick action counter `0 !== 1` in a tokenless fixture (HTTP 200 alone does not imply success). `node scripts/test_studio_select_ui_browser.js` → **1 each**, line 205: page overflow at 320 px. No assertion changes. Both temporary servers stopped. These are outside the MVP/Boost browser check.

**Shutdown variation.** Matrix `python tests/test_background_task_lifecycle.py` exited **0 · 36/36** on both. A separate serial `python -u tests/test_background_task_lifecycle.py` printed 36/36 then hung on candidate shutdown: terminated after ~45 s (child **−15**, batch **241**), **not** counted as a pass. An earlier interrupted run was also discarded. With thread-origin tracing and a 14-second bound (`python -u $Q/observe.py taskwatch 6 head candidate`), HEAD had 4 zero/2 timeouts and candidate 5 zero/1 timeout; all printed 36/36. Both showed a non-daemon aiosqlite worker from `cogs/youtube.py:251` still running with no assigned connection at `threading._shutdown`; a clean timeout also implicated the RoleReplacement path. Consistent with cancellation during connection startup; not a proven fix. Separate uninstrumented `timeout -k 4 20 python -u tests/test_background_task_lifecycle.py` → **0 · 36/36** on each. The inconclusive Shop emoji lookup in the offline harness is not a verified live operation.

## 7. Reproduction and integrity

Linux, Git 2.39.5, Python 3.11.2, SQLite 3.40.1, discord.py 2.7.1, aiosqlite 0.19.0, Flask 3.0.0. Isolated venv with repository requirements, pytest 9.2.0, pytest-asyncio 1.5.0 and Beautiful Soup 4.15.0. Node 22.22.3, npm 10.9.8, separate jsdom 26.1.0 and acorn 8.19.2. Browser-only dependencies isolated from the npm matrix: Playwright Python and JS 1.55.0, `@sparticuz/chromium` 140.0.0, `htmx.org` 1.9.10, `jquery` 3.7.1, `select2` 4.1.0-rc.0. For `tests/verify_mvp_boost_browser.py`, provide Python Playwright, `CHROMIUM_EXECUTABLE`, any required library path and the directory containing those npm assets **first** in `NODE_PATH`; missing automation is an error.

Broad runs: `env --default-signal=INT PAR=3 python -u $Q/check.py head baseline` and `env --default-signal=INT PAR=3 python -u $Q/check.py candidate matrix`, **exit 1 each**. Separate subprocess and scratch `HOME`, `TMPDIR`, `DATABASE_PATH` for every invocation, no `.env`, venv first on `PATH`, `PYTHONPATH=<tree>:<tree>/tests`, JS packages via `NODE_PATH`. Some harnesses then choose their own temp files. `OWNER_ID=1` for inventory/shop flows and purchase-grant tests. Only `tests/test_command_groups.py` used `GIT_DIR` for the historical object `d8402387c68dc70101b0ff5581d0e476ea65b8a3`. Ran script harnesses directly, captured the child's return code plus stdout/stderr, not a pipeline status. The matrix is broad selected coverage, not exhaustive test discovery. Pytest warnings include `audioop` deprecation.

`python -B $Q/static4.py` → **0**: checked archived source bytes/modes, challenge inputs, unchanged requirements, rules, DB selector, Dockerfile, runtime catalog, command signatures/checks and all five Activity Engine dispatch calls. Phase 4 adds no DDL. `python -B $Q/snapshot.py candidate verify` → **0**, patch, manifest, file/mode comparison, changed Python compilation, status and whitespace checks. `git diff --check HEAD`, `cmp -s AGENTS.md CLAUDE.md`, `bash -n start.sh` → **0**, no output. `python -m pip check` in the venv → **0**, no broken requirements.

`python -B $Q/reviewcheck.py REVIEW/PHASE2_MVP_BOOST_VERIFICATION.md` → **0**. Checked the 5/18/120 command tables against the original logs, the preserved Phase 3 report, filtered controls, and both embedded snippets. The inventory returned `unprocessed` on old and migrated copies, no output on a fresh DB, and `held` on both cutovers. All five files kept their hashes.

Recompute the implementation/test/documentation fingerprint from the working repository with these Git defaults. The untracked report is intentionally separate; exit 1 from `--no-index` means a new file differs from `/dev/null`.

```python
from hashlib import sha256
from subprocess import check_output, run, PIPE
base = '10415a2f456ef20825c6aff3fc594f446399a364'
new = ['tests/test_boost_delivery.py', 'tests/test_bot_writer.py',
       'tests/test_mvp_boost_crash.py', 'tests/verify_mvp_boost_browser.py',
       'utils/boost_roles.py', 'utils/mvp_roles.py']
exclude = new + ['REVIEW/PHASE2_MVP_BOOST_VERIFICATION.md']
patch = check_output(['git', 'diff', '--no-ext-diff', '--binary', base, '--', '.',
                      *(':(exclude)' + f for f in exclude)])
for name in new:
    p = run(['git', 'diff', '--no-ext-diff', '--binary', '--no-index', '--',
             '/dev/null', name], stdout=PIPE)
    assert p.returncode == 1 and p.stdout
    patch += p.stdout
print(len(patch), sha256(patch).hexdigest())
```

<details>
<summary><strong>Phase 4 command matrix · 119 clean / 120 patched</strong> (expand for every command)</summary>

Each cell = exit code · console summary. `—` = no such harness on clean HEAD. The changed counts include new regressions and updated fixtures. The comparison does not pretend the two trees' tests are byte-identical.

| Command | Clean HEAD | Phase 4 |
|---|---|---|
| `cd scripts && python test_dashboard_page_scripts.py` | 0 · DASHBOARD PAGE SCRIPTS: 182 passed, 0 failed (36 routes) | 0 · DASHBOARD PAGE SCRIPTS: 182 passed, 0 failed (36 routes) |
| `cd scripts && python test_level_reward_role_progression.py` | 0 · LEVEL ROLE PROGRESSION: 46 passed, 0 failed | 0 · LEVEL ROLE PROGRESSION: 46 passed, 0 failed |
| `cd scripts && python test_leveling_reset_config.py` | 0 · LEVELING RESET/CONFIG: 17 passed, 0 failed | 0 · LEVELING RESET/CONFIG: 17 passed, 0 failed |
| `cd scripts && python test_slice2_level_claims.py` | 0 · ALL SLICE 2 CHECKS PASSED | 0 · ALL SLICE 2 CHECKS PASSED |
| `cd scripts && python test_slice4_boost_claims.py` | 0 · ALL SLICE 4 CHECKS PASSED | 0 · ALL SLICE 4 CHECKS PASSED |
| `cd scripts && python test_xp_safety_audit.py` | 0 · XP SAFETY AUDIT: 122 passed, 0 failed | 0 · XP SAFETY AUDIT: 122 passed, 0 failed |
| `node tests/test_command_groups_ui.js` | 0 · PASS · shared editor & roles | 0 · PASS · shared editor & roles |
| `node tests/test_config_loss_guard.js` | 0 · 12/12 checks passed | 0 · 12/12 checks passed |
| `node tests/test_streak_config_loss_guard.js` | 0 · 24/24 checks passed | 0 · 24/24 checks passed |
| `npm run lint:js` | 0 · node --check ×4 | 0 · node --check ×4 |
| `npm test` | 0 · 39 harnesses, **2 browser skips** | 0 · 39 harnesses, **2 browser skips** |
| `python -m pytest -q test_purchase_grant_ledger.py` | 0 · 29 passed, 1 warning | 0 · 29 passed, 1 warning |
| `python -m pytest -q tests/test_command_access_manager_ui.py` | 0 · 38 passed | 0 · 38 passed |
| `python -m pytest -q tests/test_discord_guild_cache.py` | 0 · 8 passed, 1 warning | 0 · 8 passed, 1 warning |
| `python -m pytest -q tests/test_inventory_shop_flows.py` | 0 · 11 passed, 1 warning | 0 · 11 passed, 1 warning |
| `python -m pytest -q tests/test_message_diagnostics_privacy.py` | 0 · 2 passed | 0 · 2 passed |
| `python -m pytest -q tests/test_mvp_phase3.py` | 0 · 17 passed, 1 warning | 0 · 58 passed, 1 warning |
| `python -m pytest -q tests/test_prestige_blocker_fixes.py` | 0 · 10 passed, 1 warning | 0 · 10 passed, 1 warning |
| `python -m pytest -q tests/test_prestige_multiplier_audit.py` | 0 · 5 passed, 1 warning | 0 · 5 passed, 1 warning |
| `python -m pytest -q tests/test_prestige_phase2.py` | 1 · 1 failed, 18 passed, 1 warning | 1 · 1 failed, 18 passed, 1 warning |
| `python -m pytest -q tests/test_prestige_verified_member.py` | 0 · 5 passed, 1 warning | 0 · 5 passed, 1 warning |
| `python -m pytest -q tests/test_startup_command_sync.py` | 0 · 5 passed, 2 warnings | 0 · 5 passed, 2 warnings |
| `python -m pytest -q tests/test_streak_v2_prototype.py` | 1 · 2 failed, 26 passed, 1 warning | 1 · 2 failed, 26 passed, 1 warning |
| `python -m pytest -q tests/test_trade_public_refresh.py` | 0 · 16 passed, 1 warning | 0 · 16 passed, 1 warning |
| `python -m pytest -q tests/test_trade_security_gate.py` | 0 · 8 passed, 1 warning | 0 · 8 passed, 1 warning |
| `python -m unittest test_boost_role_race` | 0 · Ran 10, OK | 0 · Ran 10, OK |
| `python -m unittest test_db_migration_concurrency` | 0 · Ran 9, OK | 0 · Ran 16, OK |
| `python -m unittest test_inventory_timed_expiry` | 0 · Ran 5, OK | 0 · Ran 5, OK |
| `python -m unittest test_pr105_fixes` | 1 · Ran 74, FAILED (failures=2) | 1 · Ran 74, FAILED (failures=2) |
| `python -m unittest test_pr107_slot_races` | 0 · Ran 11, OK | 0 · Ran 11, OK |
| `python -m unittest tests.test_dashboard_streak_prestige_mvp` | 0 · Ran 15, OK | 0 · Ran 17, OK |
| `python -m unittest tests.test_tagpartners_primary_guild` | 0 · Ran 5, OK | 0 · Ran 5, OK |
| `python scripts/test_activity_voice_startup.py` | 0 · Ran 4, OK | 0 · Ran 4, OK |
| `python scripts/test_afk_dashboard.py` | 1 · ValueError · ast.DictComp | 1 · ValueError · ast.DictComp |
| `python scripts/test_blacklist_bot_sweep.py` | 0 · Ran 19, OK | 0 · Ran 19, OK |
| `python scripts/test_blacklist_shared_roles.py` | 0 · Ran 14, OK | 0 · Ran 14, OK |
| `python scripts/test_boost_ledger.py` | 0 · Ran 10, OK | 0 · Ran 10, OK |
| `python scripts/test_booster_rewards.py` | 0 · ALL BOOSTER REWARD CHECKS PASSED | 0 · ALL BOOSTER REWARD CHECKS PASSED |
| `python scripts/test_correction_lease_fence.py` | 0 · ALL CORRECTION-LEASE FENCE CHECKS PASSED | 0 · ALL CORRECTION-LEASE FENCE CHECKS PASSED |
| `python scripts/test_currency_reversal_consistency.py` | 0 · ALL CURRENCY REVERSAL CONSISTENCY CHECKS PASSED | 0 · ALL CURRENCY REVERSAL CONSISTENCY CHECKS PASSED |
| `python scripts/test_dashboard_redesign.py` | 0 · Ran 3, OK | 0 · Ran 3, OK |
| `python scripts/test_dashboard_stabilization_audit.py` | 0 · Ran 24, OK | 0 · Ran 24, OK |
| `python scripts/test_free_shop_items.py` | 0 · Ran 24, OK | 0 · Ran 24, OK |
| `python scripts/test_guild_install_only.py` | 0 · Ran 63, OK | 0 · Ran 63, OK |
| `python scripts/test_inflight_role_correction.py` | 0 · ALL IN-FLIGHT ROLE CORRECTION CHECKS PASSED | 0 · ALL IN-FLIGHT ROLE CORRECTION CHECKS PASSED |
| `python scripts/test_inventory_actions.py` | 0 · Ran 36, OK | 0 · Ran 36, OK |
| `python scripts/test_inventory_concurrency_audit.py` | 0 · Ran 148, OK | 0 · Ran 148, OK |
| `python scripts/test_lease_expiry_role_recovery.py` | 0 · ALL LEASE-EXPIRY ROLE RECOVERY CHECKS PASSED | 0 · ALL LEASE-EXPIRY ROLE RECOVERY CHECKS PASSED |
| `python scripts/test_level_card_fixes.py` | 0 · ALL LEVEL CARD FIX CHECKS PASSED | 0 · ALL LEVEL CARD FIX CHECKS PASSED |
| `python scripts/test_level_card_visuals.py` | 0 · ALL LEVEL CARD VISUAL CHECKS PASSED | 0 · ALL LEVEL CARD VISUAL CHECKS PASSED |
| `python scripts/test_level_ops_provenance.py` | 0 · ALL PROVENANCE CHECKS PASSED | 0 · ALL PROVENANCE CHECKS PASSED |
| `python scripts/test_level_test_reset.py` | 0 · ALL LEVEL TEST RESET CHECKS PASSED | 0 · ALL LEVEL TEST RESET CHECKS PASSED |
| `python scripts/test_leveling_caller_integrations.py` | 0 · ALL FIVE XP CALLER INTEGRATIONS PASSED | 0 · ALL FIVE XP CALLER INTEGRATIONS PASSED |
| `python scripts/test_leveling_claim_all_d2.py` | 0 · ALL D2 / CLAIM ALL CHECKS PASSED | 0 · ALL D2 / CLAIM ALL CHECKS PASSED |
| `python scripts/test_leveling_config_migration.py` | 0 · ALL LEVELING CONFIG MIGRATION CHECKS PASSED | 0 · ALL LEVELING CONFIG MIGRATION CHECKS PASSED |
| `python scripts/test_leveling_final_fixes.py` | 0 · ALL REJOIN / VALIDATION CHECKS PASSED | 0 · ALL REJOIN / VALIDATION CHECKS PASSED |
| `python scripts/test_leveling_reward_e2e.py` | 0 · ALL LEVELING REWARD E2E CHECKS PASSED | 0 · ALL LEVELING REWARD E2E CHECKS PASSED |
| `python scripts/test_leveling_runtime.py` | 0 · ALL LEVELING RUNTIME CHECKS PASSED | 0 · ALL LEVELING RUNTIME CHECKS PASSED |
| `python scripts/test_leveling_runtime_contract.py` | 0 · ALL LEVELING RUNTIME CONTRACT CHECKS PASSED | 0 · ALL LEVELING RUNTIME CONTRACT CHECKS PASSED |
| `python scripts/test_leveling_voice_hard_blocks.py` | 1 · 9 guard-off failures | 1 · 9 guard-off failures |
| `python scripts/test_member_blacklist_d3.py` | 0 · Ran 15, OK | 0 · Ran 15, OK |
| `python scripts/test_minigame_api.py` | 0 · ALL MINIGAMES API TESTS PASSED | 0 · ALL MINIGAMES API TESTS PASSED |
| `python scripts/test_missions_v2.py` | 0 · RESULT: all 149 checks passed | 0 · RESULT: all 149 checks passed |
| `python scripts/test_one_shot_xp_durability.py` | 0 · ALL ONE-SHOT XP DURABILITY CHECKS PASSED | 0 · ALL ONE-SHOT XP DURABILITY CHECKS PASSED |
| `python scripts/test_phase1_prestige.py` | 1 · Ran 37, FAILED (failures=1) | 1 · Ran 37, FAILED (failures=1) |
| `python scripts/test_phase1_runtime.py` | 0 · Ran 7, OK | 0 · Ran 7, OK |
| `python scripts/test_phase2_backend.py` | 1 · Ran 39, FAILED (failures=15, errors=1) | 1 · Ran 39, FAILED (failures=16, errors=2) |
| `python scripts/test_prestige.py` | 0 · RESULTS: 74 passed, 0 failed | 0 · RESULTS: 74 passed, 0 failed |
| `python scripts/test_prestige_api.py` | 0 · ALL PRESTIGE API TESTS PASSED | 0 · ALL PRESTIGE API TESTS PASSED |
| `python scripts/test_prestige_one_free.py` | 0 · Ran 13, OK | 0 · Ran 13, OK |
| `python scripts/test_prestige_rank_and_item_identity.py` | 1 · Ran 24, FAILED (failures=4) | 1 · Ran 24, FAILED (failures=4) |
| `python scripts/test_reaction_roles_migration.py` | 0 · Ran 10, OK | 0 · Ran 10, OK |
| `python scripts/test_rejoin_reconciliation.py` | 0 · ALL AUTOMATIC REJOIN RECONCILIATION CHECKS PASSED | 0 · ALL AUTOMATIC REJOIN RECONCILIATION CHECKS PASSED |
| `python scripts/test_reward_name_conflicts.py` | 0 · Ran 48, OK | 0 · Ran 48, OK |
| `python scripts/test_role_replacement.py` | 0 · ROLE REPLACEMENT RUNTIME: ALL CHECKS PASSED | 0 · ROLE REPLACEMENT RUNTIME: ALL CHECKS PASSED |
| `python scripts/test_role_replacement_dashboard.py` | 0 · ROLE REPLACEMENT DASHBOARD: ALL CHECKS PASSED | 0 · ROLE REPLACEMENT DASHBOARD: ALL CHECKS PASSED |
| `python scripts/test_role_systems_hardening.py` | 0 · Ran 5, OK | 0 · Ran 5, OK |
| `python scripts/test_select_roles_acceptance.py` | 0 · Ran 21, OK | 0 · Ran 21, OK |
| `python scripts/test_setlevel_admin.py` | 0 · ALL /SETLEVEL CHECKS PASSED | 0 · ALL /SETLEVEL CHECKS PASSED |
| `python scripts/test_shop_product_management.py` | 0 · Ran 50, OK | 0 · Ran 50, OK |
| `python scripts/test_slice1_leveling_gate.py` | 0 · ALL INDEPENDENT XP SOURCE CHECKS PASSED | 0 · ALL INDEPENDENT XP SOURCE CHECKS PASSED |
| `python scripts/test_studio_acceptance.py` | 0 · Ran 17, OK | 0 · Ran 17, OK |
| `python scripts/test_vi_lifecycle.py` | 1 · Ran 38, FAILED (failures=3) | 1 · Ran 38, FAILED (failures=4) |
| `python scripts/test_vi_shop_api.py` | 0 · Ran 6, OK | 0 · Ran 6, OK |
| `python scripts/test_workstream2_acceptance.py` | 0 · Ran 4, OK | 0 · Ran 4, OK |
| `python scripts/test_workstream2_roles_acceptance.py` | 0 · Ran 16, OK | 0 · Ran 16, OK |
| `python scripts/test_workstream3_tables_acceptance.py` | 0 · Ran 4, OK | 0 · Ran 4, OK |
| `python scripts/test_workstream4_tabs_acceptance.py` | 0 · Ran 3, OK | 0 · Ran 3, OK |
| `python scripts/test_xp_rollback.py` | 0 · ALL XP ROLLBACK CHECKS PASSED | 0 · ALL XP ROLLBACK CHECKS PASSED |
| `python test_booster_rewards.py` | 1 · Invalid Reward Role · SSLError | 1 · Invalid Reward Role · SSLError |
| `python test_delivery_safety.py` | 0 · Ran 16, OK | 0 · Ran 16, OK |
| `python test_role_retention.py` | 0 · Ran 25, OK | 0 · Ran 25, OK |
| `python test_timed_ownership.py` | 1 · Ran 247, FAILED (failures=5) | 1 · Ran 247, FAILED (failures=5) |
| `python tests/test_action_select_menus.py` | 0 · Ran 17, OK | 0 · Ran 17, OK |
| `python tests/test_background_task_lifecycle.py` | 0 · 36/36 checks passed | 0 · 36/36 checks passed |
| `python tests/test_boost_dashboard_fix.py` | 0 · Ran 10, OK | 0 · Ran 10, OK |
| `python tests/test_boost_delivery.py` | — | 0 · Ran 40, OK |
| `python tests/test_boost_event_path.py` | 0 · 15/15 checks passed | 0 · 16/16 checks passed |
| `python tests/test_boost_member_level.py` | 0 · 18/18 checks passed | 0 · 18/18 checks passed |
| `python tests/test_command_access_engine.py` | 0 · Ran 62, OK | 0 · Ran 62, OK |
| `python tests/test_command_groups.py` | 0 · Ran 26, OK | 0 · Ran 26, OK |
| `python tests/test_dashboard_boost_security.py` | 0 · Ran 11, OK | 0 · Ran 11, OK |
| `python tests/test_dashboard_developer_gate.py` | 0 · Ran 7, OK | 0 · Ran 7, OK |
| `python tests/test_developer_guild_access.py` | 0 · Ran 12, OK | 0 · Ran 12, OK |
| `python tests/test_f01_f03_role_reconciliation_and_purchase.py` | 0 · Ran 13, OK | 0 · Ran 13, OK |
| `python tests/test_f02_level_claim_conflicts.py` | 0 · Ran 4, OK | 0 · Ran 4, OK |
| `python tests/test_gateway_authorization_recovery.py` | 0 · 14/14 checks passed | 0 · 14/14 checks passed |
| `python tests/test_guild_blocklist.py` | 0 · Ran 18, OK | 0 · Ran 18, OK |
| `python tests/test_guild_lifecycle_production.py` | 0 · Ran 16, OK | 0 · Ran 16, OK |
| `python tests/test_mvp_post_restart_settlement.py` | 0 · 5/5 checks passed | 0 · 8/8 checks passed |
| `python tests/test_oauth_token_vault.py` | 0 · Ran 22, OK | 0 · Ran 22, OK |
| `python tests/test_only_server_owner.py` | 0 · Ran 22, OK | 0 · Ran 22, OK |
| `python tests/test_owner_dev_tiers.py` | 0 · Ran 23, OK | 0 · Ran 23, OK |
| `python tests/test_prestige_inventory_fix.py` | 0 · Ran 22, OK | 0 · Ran 22, OK |
| `python tests/test_prestige_sync_fix.py` | 0 · Ran 15, OK | 0 · Ran 15, OK |
| `python tests/test_public_convert_trade.py` | 0 · Ran 9, OK | 0 · Ran 9, OK |
| `python tests/test_role_linked_shop_items.py` | 0 · Ran 11, OK | 0 · Ran 11, OK |
| `python tests/test_slash_command_default_permissions.py` | 0 · Ran 16, OK | 0 · Ran 16, OK |
| `python tests/test_streak_public_receipt.py` | 0 · 22/22 checks passed | 0 · 22/22 checks passed |
| `python tests/test_supervisor_start_sh.py` | 0 · Ran 6, OK | 0 · Ran 6, OK |

</details>

---

<details>
<summary><strong>Historical Phase 3 record · preserved verbatim, superseded</strong> — its verdict, paths, hashes and test counts describe the earlier patch only.</summary>

# Phase 3 · Independent verification of MVP cycles and custom Booster roles

**12 December 2026 UTC · NOT READY FOR PR.** The final patch prevents a demonstrated backdated payment, but a guild with mixed legacy scores can remain stuck indefinitely. Before rollout, decide how to handle those scores. A separate two-bot test still loses an event; the ordering fix covers the single bot process started by `start.sh`, not overlapping writers for a guild.

All work is local and unstaged on `arena/bceba1ce-nilive-bot`. No commit, push, PR, merge, deployment, production DB inspection or live Discord mutation. The tests use synthetic databases, simulated Discord and isolated clients. No new command or runtime dependency. Only the two approved Phase 2 schema additions.

## Decision and scope

| Gate | Result on the final patch |
|---|---|
| Normal intervals, force, delayed settlement, same-process queued activity | Exercised with real SQLite and discord.py dispatch. No timer drift or cross-period spill in the tested cases. |
| Atomic payment, retries, restart recovery | Payout, balance, ledger, history and checkpoint were consistent across the tested faults. Role repair does not repay or reannounce. A crash can still **lose** the announcement. |
| Upgrade of an open, mixed legacy interval | **Blocked.** Both ordinary and forced settlement abstain, preserving the data. Later intervals can collect scores but cannot settle past this cursor. |
| Simultaneous independent bot writers | **Not safe in all orderings.** Committed score changes are revalidated. A pre-cut event queued behind another process's open payout transaction is not visible to it. |
| Exclusive MVP role, custom Booster delivery and ownership | Added failure-path regressions and checked recovery under simulated Discord. Unknown legacy absences and ambiguous HTTP outcomes are not permission to retry. |
| Dashboard | Checked SSR, HTMX refresh, history and role/channel saves in Chromium, including reversed response order. No live guild integration. |
| Wider regression comparison | **109/120 commands exited 0** vs 107/119 on clean HEAD. No previously successful command failed. 11 remain nonzero; two npm browser scripts skipped automation. This is **not** a green full suite. |

`$A` below denotes the temporary audit directory `/tmp/nilive-audit.wyvzc4Qt`. Its local diagnostic scripts and logs are not part of the patch; the repository tests do not depend on it.

### 1. Resolve the legacy cutover before rollout

The old writer added everything to the open key, not to a log of individual events. In a DB made by clean HEAD, a six-hour key opened at **05:05 Cairo** on 18 November. User 1 received 1 point before 06:00 and 100 at 06:04; user 2 received 40 at 05:30. Only totals `101` and `40` and last timestamps survived. At 06:47 the incoming implementation paid user 1 **50 coins** with a history score of `101` ending **06:00**. It was paying points from the future. The correct pre-cut split cannot be recovered from that row alone.

- `utils/mvp_engine.py::_commit_cycle` now rejects a score whose stored last activity reaches/passes the proposed end. On the same fixture the final code returned `None`, made no payment or history, and retained both totals. `test_legacy_aggregate_crossing_cutoff_cannot_be_backdated` also checks force, no role/announcement, unchanged cursor and a separately readable later score.
- **Operational effect:** a permanent overlap will keep logging `[MVP] ... overlaps cutoff ... not backdating payment`. Retrying `/mvp_force`, restarting or changing cycle duration is not a repair. The last verified award can persist. Other guilds are independent. A competing early force can also give a transient overlap; distinguish that from a persistent old key.
- **Before deployment:** on an authorized read-only backup, join the open `mvp_cycle_state` key to `mvp_cycle_scores` by guild and exact start. For each guild compare parsed UTC `last_activity_at` to the end from `cycle_bounds(parsed_start, stored_cycle_hours)`. Review missing/invalid times and any inconsistent payout/history separately. This detects evidence of overlap; old last-write timestamps are not a proof of completeness. The number of affected production guilds is unknown.
- **Decision requested:** prefer reconstructing the split from a trustworthy external event record, if one exists. Otherwise choose an explicit, audited one-time legacy close using the whole aggregate at a non-backdated transition (changes fairness at the boundary), or keep payment on hold and adjudicate the interval manually (delays rewards). Either needs reconciliation with already partitioned later scores and existing payouts. No split, forfeiture, credit, backfill or cursor rewrite was guessed here.

### 2. Do not overlap bot writers for one guild

`start.sh` starts one supervised bot plus a dashboard; the dashboard can read scores and update settings, not ingest activity. Pending observations and member slot locks are process-local. SQLite fences the **committed** state, not another process's waiting tasks.

`python $A/foreign.py` exited **1** on clean HEAD, incoming and final. The parent blocked one process after `give_reward` but before commit, then had a different process enter its write with a 22-point event timestamped `end − 1 μs`. The scheduler paid the existing 5-point user 100 coins. Clean HEAD left the 22 points orphaned in the old bucket. Incoming and final logged `late event for closed cycle` and returned `False`; neither counted it. No double credit, but the wrong winner under the stronger two-writer requirement. This test is **outside** the command matrix, not a pass.

Confirm a single active gateway writer per guild, including during handoff. If overlap or guaranteed recovery of late/in-memory events is required, design a shared ingress ordering mechanism with a durable event record and a defined settlement cutoff before release. That is a separate coordination/storage decision, not a reason to add a sleep or retroactively change a paid interval. No such change was made.

## What was challenged and fixed

The incoming implementation was preserved before editing. For a controlled rerun, a separate copy of the incoming tree received **only** the four final repository test files named below. Production code in that control stayed unchanged. The same commands then ran on the final archive. This distinguishes defects in the incoming code from clean-HEAD failures and from positive controls. The paired challenge commands are not extra test counts to add to the main matrix.

| Exact command | Incoming code + final tests | Final patch |
|---|---|---|
| `python -m pytest -q tests/test_mvp_phase3.py -k "dispatched_voice or partial_enumeration or message_waiting or queued_while or fractional_winner or commit_survives_stop or actual_ledger or departure_while or membership_count_change or config_changed_while or legacy_aggregate or inconsistent_existing"` | 1 · 9 failed, 3 passed, 38 deselected, 1 warning | 0 · 12 passed, 38 deselected, 1 warning |
| `python tests/test_boost_delivery.py -k rapid_reboost -k unboost_entitlement -k removal_seen_during -k http_request_timeout -k stop_after_applied -k successful_http -k delayed_member_remove -k disable_after_claim -k full_unboost_respects -k preupgrade_skew` | 1 · Ran 10, FAILED (failures=10) (two subtests in one case; one separate control passed) | 0 · Ran 10, OK |
| `python -m unittest test_db_migration_concurrency -k incompatible_partial -k nonnullable_checkpoint -k parallel_claim -k delivery_table_requires` | 1 · Ran 5, FAILED (failures=3, errors=2) | 0 · Ran 5, OK |
| `node scripts/test_dashboard_streak_prestige_mvp.js` | 1 · 20 JS checks passed, 3 failed | 0 · 23 JS checks passed |
| `python $A/foreign.py` | 1 · paid user 1; queued user 2 rejected | 1 · paid user 1; queued user 2 rejected |

### MVP scoring, settlement and roles

- **Real timing path.** `cogs/activity_engine.py` → `cogs/mvp.py` → `utils/mvp_engine.py`. A message created just before the cut waited for config while the incoming code paid the wrong member 300. A paused transaction accepted only one of two waiting writers (`[False, True]`); delayed voice listeners lost both rows. `pending_activity` now tracks observation across stats/config waits, dispatch and direct writes. The first cursor accounts for earlier work and `_commit_cycle` checks again before submitting COMMIT, including skipped gaps. The queued writer test now credits user 2 once and leaves user 3 in the next bucket. See `test_message_waiting_for_config_cannot_be_overtaken_by_settlement`, `test_writers_queued_while_payout_transaction_is_open`, `test_dispatched_voice_minute_keeps_observation_time_and_legacy_flags`.
- **Time contract.** Half-open `[start,end)` Cairo wall-clock intervals, UTC storage, stored duration for the open key. For lengths not dividing 24, the grid continues from local 2000-01-01. Late 06:47 closes 06:00, not 06:47; next end is 12:00. Early force at 09:15 shortens just that interval. An overdue force closes the due one. The background loop drains up to eight populated/due periods per pass and skips unrecorded gaps without inventing winners. An existing old-grid backlog is not discarded on a duration change. See `test_late_0647_tick_routes_boundary_events_before_payout_and_anchors_noon`, `test_force_0915_shortens_one_period_only_and_preserves_archive`, the duration-change and bounded-catchup cases in `tests/test_mvp_phase3.py`.
- **Payout identity and eligibility.** `_resolve_winners` excludes confirmed departures and below-threshold members before dense ranking; ties share rank and receive each rank's full reward. It defers on uncertain membership. The final check catches a cached contender disappearing/rejoining during multiplier resolution. Score `0.75` is no longer truncated to `0` in history. A stale cursor with a payout under a different rank previously allowed another payment. Existing payout **or** history at the same guild/end now aborts before a second result. See the `departure_while`, `fractional_winner` and `inconsistent_existing_payout` tests.
- **Transaction and recovery.** Resolve contenders and Prestige before taking the SQLite write lock. `utils/reward_engine.py` accepts a frozen multiplier only for an MVP coin reward on a supplied transaction; the existing raw-amount fallback on multiplier lookup error remains. Cursor, scores, config and availability are rechecked. Credit, transaction ledger, payout key/amount, winner history and checkpoint commit together; a verified empty cycle advances the checkpoint without winners. `test_actual_ledger_insert_abort_is_not_a_successful_payment` uses a real SQLite abort trigger, not a success mock. That test, postcommit cancellation and the config-change test were already passing on incoming; they are controls, not new repairs.
- **Exclusive role.** `utils/mvp_roles.py::current_award` and `utils/timed_ownership.py::mvp_role_entitled` share one award definition. It is the last checkpoint's winners, including tied/lower ranks, **not** the live board or `MAX(history)`. Without a checkpoint only a history end exactly equal to the open cursor proves a legacy award. Without proof, reconciliation abstains. A verified winnerless checkpoint clears the role.
- **Partial enumeration.** Incoming removed a known nonwinner even when a member page was interrupted. The reconciler now allows provable grants but defers stripping on incomplete enumeration or a changed count. It rechecks the award, availability and hierarchy under the member slot lock. `test_partial_enumeration_keeps_known_holders_until_complete` and `test_membership_count_change_while_waiting_on_award_blocks_removal` exercise that distinction. Failed grants/removals are retried independently. `test_exclusive_award_reports_overlapping_features_without_erasing_their_records` and the Shop/Twitch rollover tests cover conflicts: the configured MVP role is exclusive, **not** a general override of independent ownership. Other systems' records survive. Use a dedicated role; administrators or another feature can reassign it between passes. No cleanup of an old, no-longer-configured role is inferred.

### Booster evidence, delivery and retirement

- **Positive evidence only.** `utils/boost_ledger.py` uses Discord system message types 8–11 and guild/message deduplication, not the guild-wide subscription count. One event does not prove two or a partial downgrade. A live message cannot advance the contiguous history checkpoint. A fast reboost with a cached historical author replayed an older event inside the scan lookback: incoming returned `(2, True)` instead of `(1, False)`. Credit now starts at the session timestamp floored to snowflake milliseconds. `_session_totals` ignores earlier imported rows without deleting them. The scan lookback is not a credit window. This can conservatively miss a genuine message timestamped before the session. See `test_rapid_reboost_history_using_current_cached_author_cannot_replay` and `test_preupgrade_skew_row_is_preserved_but_is_not_tier_evidence` in `tests/test_boost_delivery.py`.
- **Restart state.** `utils/boost_roles.py` keys each custom reward by guild, member, role and normalized `premium_since`. Undocumented absence (`unverified`) is not permission to add; `waiting` tracks a witnessed tier not yet earned. New eligibility or known undelivered work can become `pending`. SQLite claims precede HTTP, with status/timestamp-conditional completion. `delivered` then missing, or a witnessed removal, suppresses regrant for that session (`suppressed`). `removing`/`retired` distinguish cleanup from an opt-out. A new session is a new key. History alone cannot convert an undocumented absence into permission. There is no new command to override this.
- **Race and HTTP behavior.** `cogs/boost.py` captures loss before awaits and records observations separately from locked Discord mutations. A removal during REST previously still allowed an add. Successful HTTP followed by removal previously stuck at `in_flight`; it now becomes `suppressed` on observation. Definite rejection such as 403 can retry, but HTTP 408 or ambiguous failure without confirmation cannot be blindly reissued. A pending add or stamped removal invalidated by config immediately after claim commit is stopped by `_claim_current`. See `removal_seen_during`, `successful_http_then_admin_removal`, `http_request_timeout`, `disable_after_claim` and the deterministic rejection and restart controls.
- **Unboost and other claims.** A delayed departure with stale negative cache previously erased a live ledger row. `on_member_remove` requires confirmation and scopes clearing to the ended session. `retire_locked` checks independent ownership **after** the REST wait; incoming stripped a newly live Twitch grant and two independent timed button/select grants. `_independent_reaction_hold` checks the member, guild, message, role, expiry and non-Booster option. A panel definition, template row, expired grant or Booster-only option is not such evidence. See `delayed_member_remove`, `unboost_entitlement_appearing_during_rest_fetch` and `full_unboost_respects_live_independent_button_and_select_claims`. An untimed choice with no durable ownership record cannot be reconstructed from a mapping alone.
- **Role safety.** `utils/permissions.py` and `dashboard/utils/role_validation.py` recognize managed roles, the native Server Booster role and the null-valued REST tag. Runtime checks still matter for saved mappings. The custom role paths, colour picker, Prestige VI and Level/retention cleanup check authority and current state. VI cleanup revalidates after the lock; custom rewards neither issue VI ownership nor require its activation. See the managed/native, colour, stale-session, shared reward, guild-isolation and VI cases in `tests/test_boost_delivery.py`, plus `scripts/test_boost_ledger.py`, the role race and targeted ownership suites below.

### Storage and startup

- `database.init_db` adds only nullable `mvp_cycle_state.last_settled_end TEXT` with no award backfill, and `member_boost_role_state` with checked statuses and a four-column primary key. No payout, daily-score or balance table was repurposed. Existing objects with the right name but truncated columns, a fifth primary-key component, or a nonnullable integer checkpoint previously passed initialization. Required column shape and key checks now fail with `OperationalError` rather than silently rebuilding or deleting rows. This is not a validator for every possible hand-edited constraint.
- A real two-initializer run also hit `duplicate column name: operation_id` in the final claims initialization. The same race was reproduced for older `source`-less tables. Both also failed on clean HEAD. `utils/level_claims.py::ensure_tables` now uses the existing verified `add_column_if_missing` helper for the **existing** columns, without changing their definitions. The five selected `test_db_migration_concurrency` cases above exercise all three shape failures and both races.
- A clean-HEAD synthetic DB had **257 objects, 114 tables, 138 indexes and 23 rows including `sqlite_sequence`**. The fresh and upgraded candidate schemas matched at **259 objects**: only the checkpoint changed an existing object; the delivery table and its automatic index are new. SHA-256 of the final probe's serialized seed rows: `d8240f9d3bf302a5967c60946de08e0d10b76272e3fd9b41fde033b00c33caf4`. Compared old data including balances, transaction ledger, legacy daily and cycle scores, history, payouts, Boost events/scan and VI, plus existing delivery/checkpoint evidence on partial upgrades.
- Independent **2- and 6-process** fresh and seeded startups all returned 0 in the final probe. Checked WAL, integrity, foreign keys, uniqueness, invalid status, repeat initialization and both partial orders. An abrupt exit 83 and injected DDL error exit 1 between additions left the checkpoint but no delivery table; both resumed cleanly twice. Incompatible fixtures intentionally exited 1. An earlier incoming fresh-start run logged a transient WAL lock warning; the final storage probe did not. This does not establish behavior on production data or storage.

### Dashboard, commands and test integrity

- `utils/mvp_engine.py::active_scores` is the read-only live source for `/mvp_scores` (10), `dashboard/app.py` `/mvp` and `dashboard/api/mvp.py` `/api/mvp/scores` (20), and the overview count. A refresh neither opens nor settles a period. The board uses the same six-decimal dense tie rule as settlement, not its final membership/threshold filter. The legacy daily `mvp_scores` table is not the live source. History renders winners separately, including rank, score, credited coins and Cairo times. `MvpBoard.test_refresh_active_cycle_only_history_retained_after_boundary` checks active/old/daily isolation in two guilds.
- **Settings loss reproduced on clean HEAD and incoming.** With network order controlled in Chromium, saving after the old 800 ms timer but before options had been selected, or immediately after a late config response, nulled MVP `(777,888)`. Saving before Booster options returned nulled `(771,772,889)`. All returned HTTP 200. `dashboard/templates/systems/mvp.html` now passes `data-value` to NeroSelect and immediately selects already-present options. `dashboard/templates/config/boost.html` preserves unavailable bindings without treating an empty list as a deliberate clear. `scripts/test_dashboard_streak_prestige_mvp.js` adds both MVP response orders and Booster pending/unavailable/edit/clear cases. All seven browser payloads were replayed against scratch Flask POST handlers and checked in SQLite, including explicit clears. The browser network was intercepted; this was not a live Discord login. `python $A/browser/pickers.py` exited **1** on both clean and incoming with the three data-loss cases above; `python $A/legacy.py` exited **1** on incoming with the backdated result in §1. Both exited **0** on final.
- Static comparison (`python $A/static.py`, **0**): unchanged Activity Engine dispatch arguments, unchanged MVP/Boost slash names, parameters and checks, command catalog, `main.py`, `start.sh`, production requirements and rules. `tests/test_slash_command_default_permissions.py` checks extension registration and the 96-command count. No incoming Python test names disappeared in the changed harnesses and no skip/xfail was added. This is a diff check, not a pass count.
- The clean-to-patch harnesses are **not byte-identical**. Phase 2 replaced one rolling-time expectation with the Cairo-grid case and two former shared-role retention expectations with explicit exclusive rollover, conflict reporting **and** preservation of Twitch/Shop records. Scanning now distinguishes known pending work from a legacy undocumented absence. Role doubles supply current configuration, fetches, hierarchy and verifiable award checkpoints. The five pre-existing Prestige failures in the full timed-ownership suite remain visible below.

## Supplemental verification on the exact patch

All **nine** focused commands exited 0. These include filtered subsets of otherwise nonzero suites. They are not a replacement for the full comparison below.

| Focused rerun | Exit · result |
|---|---|
| `python -m pytest -q tests/test_mvp_phase3.py` | 0 · 50 passed, 1 warning |
| `python tests/test_boost_delivery.py` | 0 · Ran 39, OK |
| `python -m unittest test_db_migration_concurrency` | 0 · Ran 16, OK |
| `python tests/test_mvp_post_restart_settlement.py` | 0 · 8/8 checks passed |
| `python -m unittest tests.test_dashboard_streak_prestige_mvp` | 0 · Ran 16, OK |
| `node scripts/test_dashboard_streak_prestige_mvp.js` | 0 · 23 JS checks passed |
| `python test_timed_ownership.py -k booster -k unboost -k boost1 -k boostcolour -k BoosterColour -k boost_role -k mvp -k rollover` | 0 · Ran 30, OK |
| `python scripts/test_vi_lifecycle.py -k boost_listener -k new_boost -k departure -k reconnect -k still_boosting` | 0 · Ran 10, OK |
| `python scripts/test_inventory_concurrency_audit.py -k mvp -k booster -k recorded_entitlement` | 0 · Ran 13, OK |

These probes are local experiments, not installed test entry points. The repository regression commands above are the durable checks. Child exit codes below describe deliberate failure injection; the parent checks asserted the resulting state.

| Additional probe or serial rerun | Exit · result |
|---|---|
| `python $A/cairo.py` | 0 · 11,688 windows; all 1–168h near DST OK |
| `python $A/browser/mvp.py` | 0 · 9 × 200; active list, history, config, HTMX refresh and reload OK |
| `python $A/legacy.py` | 0 · HEAD → final; totals retained, no backdated credit |
| `python $A/process_faults.py` | 0 · 7 process scenarios OK |
| `python $A/storage.py` | 0 · fresh/upgrade/interrupt/parallel integrity checks OK |
| `python $A/storage.py malformed` | 0 · two incompatible startups refused as expected |
| `python $A/claim_start.py Boot.test_parallel_claim_table_operation_id_add_during_init` | 0 · Ran 1, OK |
| `python $A/boot_edge.py Boot.test_concurrent_legacy_source Boot.test_incompatible_delivery_key` | 0 · Ran 2, OK |
| `python $A/browser/pickers.py` | 0 · 7 payload/readback comparisons OK |
| `python scripts/test_blacklist_shared_roles.py` | 0 · Ran 14, OK |

- **Cairo:** independent wall-cut enumeration using round trips of both folds, advancing through nonexistent local times. For 2023–2030: 11,688 six-hour windows (11,672 normal, eight 5-hour, eight 7-hour), 46,752 boundary/interior checks and 11,688 early-force anchors. Another 61,824 checks covered 1–168 hours near 16 DST changes, including adjacency and naive UTC. No production clocks changed.
- **MVP restart:** the pre-READY task harness observed a single 10-coin payout/ledger/history and one announcement despite a simulated role timeout. A new client repaired the role without moving the cursor or repeating payment or announcement. In the separate process probe, normal and forced readers paused before taking the write lock; a third process committed `end−1 μs`, `end`, `end+1 μs` writes. Both stale attempts deferred. A competing retry paid user 8202 (score 10); 8203 retained 20 points in the next period. Death 93 after reward but before commit left no payment. Death 94 after commit but before roles left durable payment and **no** announcement; restart repaired the role. Each scenario finished with one 135-coin balance/ledger/payout, one history row and one checkpoint. This committed-write race is different from the failing two-writer schedule at the top.
- **Booster restart:** death 90 after durable reservation left `pending` with no HTTP. Two claimants, death during add (91), after application (92), and before storing a successful response (95) were separate scenarios. Repeated scans produced one simulated add per first session. Confirmed delivery followed by manual removal became `suppressed`; when application was unknowable and the role absent, `in_flight` remained for review. Reboost produced one new delivery, not a retry on the old key. SQLite integrity/foreign-key checks held.
- **Browser:** Chromium 140.0.7339.0 with Playwright Core 1.55.0 and local HTMX 1.9.10, jQuery 3.7.1, Select2 4.1.0-rc.0. Nine scratch Flask page/config/fragment GETs returned 200. Real HTMX loaded two tied gold members, then refresh showed only the new member and then the empty state; reload stayed empty. History retained a separate `49.5` score, `150` coins and `06:00 → 12:00` Cairo. Config loaded 6 hours and 3 ranks. No uncaught page error. The role/channel timing experiment used separate pages and synthetic option responses, captured posts and checked persistence as described above.

## Limits beyond the two release decisions

Discord cannot provide a dependable individual 2→1 signal while `premium_since` persists. Missing/deleted messages do not prove a downgrade. Unknown legacy absences, uncertain HTTP operations, stale or incomplete membership, permissions, past assignments and role conflicts can need operator action. Inspect `[MVP]` / `[BOOST]` diagnostics and the actual session before intervening. There is no durable announcement outbox or automatic repair for an ambiguous request. Remote changes can race even the last local check. The tests do not establish real Discord delivery, live permissions, absence of all concurrency bugs, load capacity, or a safe production migration without inspection.

## Broad comparison: failures, not just exit rates

Clean HEAD: **107 zero / 12 nonzero** in 119 commands. On those same 119 commands the final tree had **108 zero / 11 nonzero**; the extra `python tests/test_boost_delivery.py` returned **0 · Ran 39 · OK**, bringing it to **109 zero / 11 nonzero in 120 commands**. Every shared nonzero command exited 1 on both trees. No previously successful command regressed. The difference in zero exits includes a fluctuating lock failure, **not** a claimed fix.

Compared **test and subtest names, failing assertions and error payloads**, not just totals. For unittest, compared the assertion text and exception/diff; for pytest, failed IDs, failing statements and errors; for line-oriented harnesses, the actual failure lines. Normalized variable timestamps and the AFK AST object's memory address; checked the AST independently. Of 46 final failure/error diagnostics (including subtests and individual guard checks), 45 matched the broad clean run and one matched a separate clean timing control. Nothing was classified by a matching suite name alone. The following failures remain open. “Also on HEAD” is evidence of prior behavior, **not** a waiver.

| Command or harness (full invocation below) | Observed output and assessment |
|---|---|
| `test_timed_ownership.py` | 5 failures / 247 on each tree. Same old Prestige tier expectations: 6521 and 9704 not removed, missing “Keeping tier 1 role” messages for 9704 and 9831, and 9833 not removed. Actual role IDs, missing log assertions and failure classes match. No additional MVP or Booster failure in this run. |
| `scripts/test_leveling_voice_hard_blocks.py` | 9 identical `[FAIL]` lines at the guard-off legacy tick/minute check, not the XP comparison. Alone, bot, separate channels, server/self deaf, AFK (one/two humans), alone+muted, deaf+muted. Recipients and minutes match clean HEAD exactly; the harness is unchanged. The dispatch test separately verifies five legacy flag keys. |
| `scripts/test_prestige_rank_and_item_identity.py` | 4 failures / 24 on both: expected automatic tier wear (`[9801]` vs `[9804]` or `[]`), storage without inventory rows, and no equip surface. |
| `scripts/test_vi_lifecycle.py` | 38 tests, HEAD 3 failures; final 4. Shared: VI cleanup expected role 303 but saw `[]`; inventory changed on free activation and `stock=0`. Extra `stock='invalid'` was a **one-second** `inventory_items` update, also reproduced on clean HEAD. Controls below. |
| `scripts/test_phase1_prestige.py` | 1 failure / 37 on both: `test_vi_in_stock_booster_preserves_stock_and_all_balances` expected no VI inventory entry, found one. |
| `scripts/test_phase2_backend.py` | 39 tests, 15 failures and 1 error on each final comparison run. Same 11 `test_canonical_ignores_*`, 3 `test_no_write_to_*` and `stock=0` VI inventory comparisons, plus `KeyError: 'embed'` at line 88 (`stock=-1`). The comparison involving `test_no_write_to_economy` failed on the inventory row, not evidence of a new currency debit. |
| `tests/test_prestige_phase2.py` | 1 failure, 18 passed on both. `test_shop_flow_confirmation_and_per_guild_prices` at 256 accesses `edited[0]` and raises `IndexError`. |
| `tests/test_streak_v2_prototype.py` | 2 failures, 26 passed on both. Cases 04 and 20 (`142`, `440`) raise `ValueError` for missing receipt channel for Public/Both. |
| `scripts/test_afk_dashboard.py` | Both reject `COMMAND_CATEGORIES` in `ast.literal_eval`: `ast.DictComp`, `dashboard/app.py` line 2321 → 2320. `ast.dump` of the value is identical. Harness incompatibility, not an MVP query failure. |
| Root `test_booster_rewards.py` | Both stop at line 173: `Invalid Reward Role` / `SSLError` fetching Discord roles. This is a different file from the successful `scripts/test_booster_rewards.py` entry point. Additional compatibility issue below. |
| `test_pr105_fixes` | 2 failures / 74 on both. Legacy duration role: 400 rather than 200, same Discord SSL dependency. **Separate validation failure**: a title with `xp_boost_multiplier: 2` returned 200 instead of 400. Not explained by SSL. |

**Additional controls (not substitutions for matrix rows):**

- `python scripts/test_blacklist_shared_roles.py`: clean broad run **1**, 14 tests, one `sqlite3.OperationalError: database is locked` in `test_slot_lock_serializes_blacklist_against_concurrent_equip`, `simulated_equip` line 161 → `scripts/phase1_support.py:34`. Final broad run **0**. Separate `PAR=1` runs on both: **0 · Ran 14 · OK**. No blacklist fix claimed.
- `python scripts/test_vi_lifecycle.py -k test_stock_level_and_role_fields`: eight paired invocations per tree, **all exited 1**. Every invocation failed `stock=0`. Additional timing-sensitive subtests in order: clean `None, -1, -1, 99, None, 99, 'invalid', —`; final `None, 'invalid', —, 99, -1, 99, 'invalid', None` (`—` = no additional failure). Clean run 7 shows the exact extra assertion at lines 90/43, same row and `04:57:52 → 04:57:53` vs final broad `04:56:32 → 04:56:33`. Not a new failure identity or an improvement. An intermediate patch also showed `stock=None` in the separate backend harness; `python scripts/test_phase2_backend.py -k test_shop_ignores_invalid_stock` exited **1** in all nine clean controls; run 9 showed the identical one-second discrepancy. Neither variable failure was hidden by replacing the full run with a rerun.
- With an isolated `sitecustomize.py` supplying synthetic data **only** for `fetch_guild_roles_and_bot_member`, `python -m unittest test_pr105_fixes.LegacyRoleApiTests` returned **0 · Ran 1 · OK** on both. Under that same setup `python test_booster_rewards.py` got past definitions but returned **1 on both**, now at `locked and failed are reported separately` (297): the obsolete root harness looks for English strings, the actual footer reports retryable 1, locked 2 in Arabic. The script under `scripts/` uses synthetic roles and checks the Arabic wording. These diagnostics neither change production validation nor prove live access.
- Both `npm test` runs reported 39 harnesses. `scripts/test_moderation_smooth_navigation.js` and `scripts/test_studio_select_ui_browser.js` printed `Playwright not installed, skipping browser automation test.` Neither is verified. The separate, isolated Chromium probes did not enable or replace those scripts. pytest emitted deprecation warnings including `audioop`.

## Tested snapshots and reproduction

- **Clean baseline:** `10415a2f456ef20825c6aff3fc594f446399a364` on `arena/bceba1ce-nilive-bot`, tested from an independent `git archive`. Not a claim about latest remote `main`.
- **Preserved incoming Phase 2:** 32 paths, 237,559 patch bytes, SHA-256 `8c6ffe8e5b04828321a74e0b08eb83aa9bb468f9b3af16e7386af57ec941f912`. Prior report SHA-256 `44489ba3c53a0001ed1adf3bf9483f6415d37fd60acdebb1fb3f229e65ed5e80`. Its historical 109/120 zero exits are not used as the current run. An intermediate 32-path candidate (`c2b46a099d13a7c95a36843cac177e78ac3c35e3f6b5e0653365e9e3bd768fa6`) was superseded after the picker and migration edge checks.
- **Final verified implementation and tests:** 33 paths (30 tracked modifications + three untracked files), **284,906 patch bytes**, SHA-256 **`938ec4bbd310707f0b5bae1e9bc1e804a8ebc2cf640402465c0ad0fb1b7a67b1`**. The report is a separate 34th path excluded from this hash. These results must not be attributed to the clean commit alone. Reapplied to a fresh archive with `git apply --whitespace=error`, checked bytes and executable bits of all 781 files against the checkout, and compiled changed Python. `git diff --check HEAD` and `cmp -s AGENTS.md CLAUDE.md` returned 0 without output. The three new implementation/test files and the report were also checked separately for whitespace.
- **Phase 3 changes relative to incoming:** `cogs/{activity_engine,boost,mvp}.py`, `utils/{mvp_engine,mvp_roles,boost_ledger,boost_roles,level_claims,timed_ownership}.py`, `database.py`, `dashboard/templates/{config/boost,systems/mvp}.html`, `scripts/test_dashboard_streak_prestige_mvp.js`, `test_db_migration_concurrency.py`, `tests/{test_boost_delivery,test_mvp_phase3}.py`. Other Phase 2 changes retained.

Recreate the fingerprint from the repository root with the sandbox Git defaults. The new files are deliberately serialized in the order shown; `git diff --no-index` status 1 means the new file differs from `/dev/null`.

```python
from hashlib import sha256
from subprocess import check_output, run, PIPE
base = '10415a2f456ef20825c6aff3fc594f446399a364'
new = ['tests/test_boost_delivery.py', 'utils/boost_roles.py', 'utils/mvp_roles.py']
exclude = new + ['REVIEW/PHASE2_MVP_BOOST_VERIFICATION.md']
patch = check_output(['git', 'diff', '--no-ext-diff', '--binary', base, '--', '.',
                      *(':(exclude)' + name for name in exclude)])
for name in new:
    p = run(['git', 'diff', '--no-ext-diff', '--binary', '--no-index', '--',
             '/dev/null', name], stdout=PIPE)
    assert p.returncode == 1 and p.stdout
    patch += p.stdout
print(len(patch), sha256(patch).hexdigest())
```

### Execution conditions

Python 3.11.2, SQLite 3.40.1, discord.py 2.7.1, aiosqlite 0.19.0, Flask 3.0.0, pytest 9.2.0, pytest-asyncio 1.5.0, Node v22.22.3, npm 10.9.8. Dependencies installed outside the repository. A fresh subprocess for each command with separate temporary `HOME`, `TMPDIR` and `DATABASE_PATH`, no `.env`, venv first on `PATH`, `PYTHONPATH=<archive>:<archive>/tests`, scratch JS dependencies via `NODE_PATH`. `OWNER_ID=1` for the inventory/shop flow and purchase-grant pytest files. `tests/test_command_groups.py` used the historical template object `d8402387c68dc70101b0ff5581d0e476ea65b8a3` via `GIT_DIR` and isolated jsdom. Beautiful Soup was available to workstream 2; launcher used `env --default-signal=INT` for supervisor checks. Script tests used their own entry points. Subprocess status was captured directly with combined stdout/stderr, never from a `tail` pipeline.

### Command matrix

Each cell is **exit code · actual output summary**, not a test-function count. `—` means the new harness does not exist at clean HEAD. Selected comparison, not exhaustive repository discovery. Supplemental, fault-injection and filtered runs above are excluded from these totals.

| Command | Clean HEAD | Tested patch |
|---|---|---|
| `cd scripts && python test_dashboard_page_scripts.py` | 0 · DASHBOARD PAGE SCRIPTS: 182 passed, 0 failed (36 routes) | 0 · DASHBOARD PAGE SCRIPTS: 182 passed, 0 failed (36 routes) |
| `cd scripts && python test_level_reward_role_progression.py` | 0 · LEVEL ROLE PROGRESSION: 46 passed, 0 failed | 0 · LEVEL ROLE PROGRESSION: 46 passed, 0 failed |
| `cd scripts && python test_leveling_reset_config.py` | 0 · LEVELING RESET/CONFIG: 17 passed, 0 failed | 0 · LEVELING RESET/CONFIG: 17 passed, 0 failed |
| `cd scripts && python test_slice2_level_claims.py` | 0 · ALL SLICE 2 CHECKS PASSED | 0 · ALL SLICE 2 CHECKS PASSED |
| `cd scripts && python test_slice4_boost_claims.py` | 0 · ALL SLICE 4 CHECKS PASSED | 0 · ALL SLICE 4 CHECKS PASSED |
| `cd scripts && python test_xp_safety_audit.py` | 0 · XP SAFETY AUDIT: 122 passed, 0 failed | 0 · XP SAFETY AUDIT: 122 passed, 0 failed |
| `node tests/test_command_groups_ui.js` | 0 · PASS · shared editor & roles | 0 · PASS · shared editor & roles |
| `node tests/test_config_loss_guard.js` | 0 · 12/12 checks passed | 0 · 12/12 checks passed |
| `node tests/test_streak_config_loss_guard.js` | 0 · 24/24 checks passed | 0 · 24/24 checks passed |
| `npm run lint:js` | 0 · node --check ×2 | 0 · node --check ×2 |
| `npm test` | 0 · 39 harnesses, **2 browser skips** | 0 · 39 harnesses, **2 browser skips** |
| `python -m pytest -q test_purchase_grant_ledger.py` | 0 · 29 passed, 1 warning | 0 · 29 passed, 1 warning |
| `python -m pytest -q tests/test_command_access_manager_ui.py` | 0 · 38 passed | 0 · 38 passed |
| `python -m pytest -q tests/test_discord_guild_cache.py` | 0 · 8 passed, 1 warning | 0 · 8 passed, 1 warning |
| `python -m pytest -q tests/test_inventory_shop_flows.py` | 0 · 11 passed, 1 warning | 0 · 11 passed, 1 warning |
| `python -m pytest -q tests/test_message_diagnostics_privacy.py` | 0 · 2 passed | 0 · 2 passed |
| `python -m pytest -q tests/test_mvp_phase3.py` | 0 · 17 passed, 1 warning | 0 · 50 passed, 1 warning |
| `python -m pytest -q tests/test_prestige_blocker_fixes.py` | 0 · 10 passed, 1 warning | 0 · 10 passed, 1 warning |
| `python -m pytest -q tests/test_prestige_multiplier_audit.py` | 0 · 5 passed, 1 warning | 0 · 5 passed, 1 warning |
| `python -m pytest -q tests/test_prestige_phase2.py` | 1 · 1 failed, 18 passed, 1 warning | 1 · 1 failed, 18 passed, 1 warning |
| `python -m pytest -q tests/test_prestige_verified_member.py` | 0 · 5 passed, 1 warning | 0 · 5 passed, 1 warning |
| `python -m pytest -q tests/test_startup_command_sync.py` | 0 · 5 passed, 2 warnings | 0 · 5 passed, 2 warnings |
| `python -m pytest -q tests/test_streak_v2_prototype.py` | 1 · 2 failed, 26 passed, 1 warning | 1 · 2 failed, 26 passed, 1 warning |
| `python -m pytest -q tests/test_trade_public_refresh.py` | 0 · 16 passed, 1 warning | 0 · 16 passed, 1 warning |
| `python -m pytest -q tests/test_trade_security_gate.py` | 0 · 8 passed, 1 warning | 0 · 8 passed, 1 warning |
| `python -m unittest test_boost_role_race` | 0 · Ran 10, OK | 0 · Ran 10, OK |
| `python -m unittest test_db_migration_concurrency` | 0 · Ran 9, OK | 0 · Ran 16, OK |
| `python -m unittest test_inventory_timed_expiry` | 0 · Ran 5, OK | 0 · Ran 5, OK |
| `python -m unittest test_pr105_fixes` | 1 · Ran 74, FAILED (failures=2) | 1 · Ran 74, FAILED (failures=2) |
| `python -m unittest test_pr107_slot_races` | 0 · Ran 11, OK | 0 · Ran 11, OK |
| `python -m unittest tests.test_dashboard_streak_prestige_mvp` | 0 · Ran 15, OK | 0 · Ran 16, OK |
| `python -m unittest tests.test_tagpartners_primary_guild` | 0 · Ran 5, OK | 0 · Ran 5, OK |
| `python scripts/test_activity_voice_startup.py` | 0 · Ran 4, OK | 0 · Ran 4, OK |
| `python scripts/test_afk_dashboard.py` | 1 · ValueError · DictComp | 1 · ValueError · DictComp |
| `python scripts/test_blacklist_bot_sweep.py` | 0 · Ran 19, OK | 0 · Ran 19, OK |
| `python scripts/test_blacklist_shared_roles.py` | 1 · Ran 14, FAILED (errors=1) | 0 · Ran 14, OK |
| `python scripts/test_boost_ledger.py` | 0 · Ran 10, OK | 0 · Ran 10, OK |
| `python scripts/test_booster_rewards.py` | 0 · ALL BOOSTER REWARD CHECKS PASSED | 0 · ALL BOOSTER REWARD CHECKS PASSED |
| `python scripts/test_correction_lease_fence.py` | 0 · ALL CORRECTION-LEASE FENCE CHECKS PASSED | 0 · ALL CORRECTION-LEASE FENCE CHECKS PASSED |
| `python scripts/test_currency_reversal_consistency.py` | 0 · ALL CURRENCY REVERSAL CONSISTENCY CHECKS PASSED | 0 · ALL CURRENCY REVERSAL CONSISTENCY CHECKS PASSED |
| `python scripts/test_dashboard_redesign.py` | 0 · Ran 3, OK | 0 · Ran 3, OK |
| `python scripts/test_dashboard_stabilization_audit.py` | 0 · Ran 24, OK | 0 · Ran 24, OK |
| `python scripts/test_free_shop_items.py` | 0 · Ran 24, OK | 0 · Ran 24, OK |
| `python scripts/test_guild_install_only.py` | 0 · Ran 63, OK | 0 · Ran 63, OK |
| `python scripts/test_inflight_role_correction.py` | 0 · ALL IN-FLIGHT ROLE CORRECTION CHECKS PASSED | 0 · ALL IN-FLIGHT ROLE CORRECTION CHECKS PASSED |
| `python scripts/test_inventory_actions.py` | 0 · Ran 36, OK | 0 · Ran 36, OK |
| `python scripts/test_inventory_concurrency_audit.py` | 0 · Ran 148, OK | 0 · Ran 148, OK |
| `python scripts/test_lease_expiry_role_recovery.py` | 0 · ALL LEASE-EXPIRY ROLE RECOVERY CHECKS PASSED | 0 · ALL LEASE-EXPIRY ROLE RECOVERY CHECKS PASSED |
| `python scripts/test_level_card_fixes.py` | 0 · ALL LEVEL CARD FIX CHECKS PASSED | 0 · ALL LEVEL CARD FIX CHECKS PASSED |
| `python scripts/test_level_card_visuals.py` | 0 · ALL LEVEL CARD VISUAL CHECKS PASSED | 0 · ALL LEVEL CARD VISUAL CHECKS PASSED |
| `python scripts/test_level_ops_provenance.py` | 0 · ALL PROVENANCE CHECKS PASSED | 0 · ALL PROVENANCE CHECKS PASSED |
| `python scripts/test_level_test_reset.py` | 0 · ALL LEVEL TEST RESET CHECKS PASSED | 0 · ALL LEVEL TEST RESET CHECKS PASSED |
| `python scripts/test_leveling_caller_integrations.py` | 0 · ALL FIVE XP CALLER INTEGRATIONS PASSED | 0 · ALL FIVE XP CALLER INTEGRATIONS PASSED |
| `python scripts/test_leveling_claim_all_d2.py` | 0 · ALL D2 / CLAIM ALL CHECKS PASSED | 0 · ALL D2 / CLAIM ALL CHECKS PASSED |
| `python scripts/test_leveling_config_migration.py` | 0 · ALL LEVELING CONFIG MIGRATION CHECKS PASSED | 0 · ALL LEVELING CONFIG MIGRATION CHECKS PASSED |
| `python scripts/test_leveling_final_fixes.py` | 0 · ALL REJOIN / VALIDATION CHECKS PASSED | 0 · ALL REJOIN / VALIDATION CHECKS PASSED |
| `python scripts/test_leveling_reward_e2e.py` | 0 · ALL LEVELING REWARD E2E CHECKS PASSED | 0 · ALL LEVELING REWARD E2E CHECKS PASSED |
| `python scripts/test_leveling_runtime.py` | 0 · ALL LEVELING RUNTIME CHECKS PASSED | 0 · ALL LEVELING RUNTIME CHECKS PASSED |
| `python scripts/test_leveling_runtime_contract.py` | 0 · ALL LEVELING RUNTIME CONTRACT CHECKS PASSED | 0 · ALL LEVELING RUNTIME CONTRACT CHECKS PASSED |
| `python scripts/test_leveling_voice_hard_blocks.py` | 1 · 9 guard-off failures | 1 · 9 guard-off failures |
| `python scripts/test_member_blacklist_d3.py` | 0 · Ran 15, OK | 0 · Ran 15, OK |
| `python scripts/test_minigame_api.py` | 0 · ALL MINIGAMES API TESTS PASSED | 0 · ALL MINIGAMES API TESTS PASSED |
| `python scripts/test_missions_v2.py` | 0 · RESULT: all 149 checks passed | 0 · RESULT: all 149 checks passed |
| `python scripts/test_one_shot_xp_durability.py` | 0 · ALL ONE-SHOT XP DURABILITY CHECKS PASSED | 0 · ALL ONE-SHOT XP DURABILITY CHECKS PASSED |
| `python scripts/test_phase1_prestige.py` | 1 · Ran 37, FAILED (failures=1) | 1 · Ran 37, FAILED (failures=1) |
| `python scripts/test_phase1_runtime.py` | 0 · Ran 7, OK | 0 · Ran 7, OK |
| `python scripts/test_phase2_backend.py` | 1 · Ran 39, FAILED (failures=15, errors=1) | 1 · Ran 39, FAILED (failures=15, errors=1) |
| `python scripts/test_prestige.py` | 0 · RESULTS: 74 passed, 0 failed | 0 · RESULTS: 74 passed, 0 failed |
| `python scripts/test_prestige_api.py` | 0 · ALL PRESTIGE API TESTS PASSED | 0 · ALL PRESTIGE API TESTS PASSED |
| `python scripts/test_prestige_one_free.py` | 0 · Ran 13, OK | 0 · Ran 13, OK |
| `python scripts/test_prestige_rank_and_item_identity.py` | 1 · Ran 24, FAILED (failures=4) | 1 · Ran 24, FAILED (failures=4) |
| `python scripts/test_reaction_roles_migration.py` | 0 · Ran 10, OK | 0 · Ran 10, OK |
| `python scripts/test_rejoin_reconciliation.py` | 0 · ALL AUTOMATIC REJOIN RECONCILIATION CHECKS PASSED | 0 · ALL AUTOMATIC REJOIN RECONCILIATION CHECKS PASSED |
| `python scripts/test_reward_name_conflicts.py` | 0 · Ran 48, OK | 0 · Ran 48, OK |
| `python scripts/test_role_replacement.py` | 0 · ROLE REPLACEMENT RUNTIME: ALL CHECKS PASSED | 0 · ROLE REPLACEMENT RUNTIME: ALL CHECKS PASSED |
| `python scripts/test_role_replacement_dashboard.py` | 0 · ROLE REPLACEMENT DASHBOARD: ALL CHECKS PASSED | 0 · ROLE REPLACEMENT DASHBOARD: ALL CHECKS PASSED |
| `python scripts/test_role_systems_hardening.py` | 0 · Ran 5, OK | 0 · Ran 5, OK |
| `python scripts/test_select_roles_acceptance.py` | 0 · Ran 21, OK | 0 · Ran 21, OK |
| `python scripts/test_setlevel_admin.py` | 0 · ALL /SETLEVEL CHECKS PASSED | 0 · ALL /SETLEVEL CHECKS PASSED |
| `python scripts/test_shop_product_management.py` | 0 · Ran 50, OK | 0 · Ran 50, OK |
| `python scripts/test_slice1_leveling_gate.py` | 0 · ALL INDEPENDENT XP SOURCE CHECKS PASSED | 0 · ALL INDEPENDENT XP SOURCE CHECKS PASSED |
| `python scripts/test_studio_acceptance.py` | 0 · Ran 17, OK | 0 · Ran 17, OK |
| `python scripts/test_vi_lifecycle.py` | 1 · Ran 38, FAILED (failures=3) | 1 · Ran 38, FAILED (failures=4) |
| `python scripts/test_vi_shop_api.py` | 0 · Ran 6, OK | 0 · Ran 6, OK |
| `python scripts/test_workstream2_acceptance.py` | 0 · Ran 4, OK | 0 · Ran 4, OK |
| `python scripts/test_workstream2_roles_acceptance.py` | 0 · Ran 16, OK | 0 · Ran 16, OK |
| `python scripts/test_workstream3_tables_acceptance.py` | 0 · Ran 4, OK | 0 · Ran 4, OK |
| `python scripts/test_workstream4_tabs_acceptance.py` | 0 · Ran 3, OK | 0 · Ran 3, OK |
| `python scripts/test_xp_rollback.py` | 0 · ALL XP ROLLBACK CHECKS PASSED | 0 · ALL XP ROLLBACK CHECKS PASSED |
| `python test_booster_rewards.py` | 1 · Invalid Reward Role · SSLError | 1 · Invalid Reward Role · SSLError |
| `python test_delivery_safety.py` | 0 · Ran 16, OK | 0 · Ran 16, OK |
| `python test_role_retention.py` | 0 · Ran 25, OK | 0 · Ran 25, OK |
| `python test_timed_ownership.py` | 1 · Ran 247, FAILED (failures=5) | 1 · Ran 247, FAILED (failures=5) |
| `python tests/test_action_select_menus.py` | 0 · Ran 17, OK | 0 · Ran 17, OK |
| `python tests/test_background_task_lifecycle.py` | 0 · 36/36 checks passed | 0 · 36/36 checks passed |
| `python tests/test_boost_dashboard_fix.py` | 0 · Ran 10, OK | 0 · Ran 10, OK |
| `python tests/test_boost_delivery.py` | — | 0 · Ran 39, OK |
| `python tests/test_boost_event_path.py` | 0 · 15/15 checks passed | 0 · 15/15 checks passed |
| `python tests/test_boost_member_level.py` | 0 · 18/18 checks passed | 0 · 18/18 checks passed |
| `python tests/test_command_access_engine.py` | 0 · Ran 62, OK | 0 · Ran 62, OK |
| `python tests/test_command_groups.py` | 0 · Ran 26, OK | 0 · Ran 26, OK |
| `python tests/test_dashboard_boost_security.py` | 0 · Ran 11, OK | 0 · Ran 11, OK |
| `python tests/test_dashboard_developer_gate.py` | 0 · Ran 7, OK | 0 · Ran 7, OK |
| `python tests/test_developer_guild_access.py` | 0 · Ran 12, OK | 0 · Ran 12, OK |
| `python tests/test_f01_f03_role_reconciliation_and_purchase.py` | 0 · Ran 13, OK | 0 · Ran 13, OK |
| `python tests/test_f02_level_claim_conflicts.py` | 0 · Ran 4, OK | 0 · Ran 4, OK |
| `python tests/test_gateway_authorization_recovery.py` | 0 · 14/14 checks passed | 0 · 14/14 checks passed |
| `python tests/test_guild_blocklist.py` | 0 · Ran 18, OK | 0 · Ran 18, OK |
| `python tests/test_guild_lifecycle_production.py` | 0 · Ran 16, OK | 0 · Ran 16, OK |
| `python tests/test_mvp_post_restart_settlement.py` | 0 · 5/5 checks passed | 0 · 8/8 checks passed |
| `python tests/test_oauth_token_vault.py` | 0 · Ran 22, OK | 0 · Ran 22, OK |
| `python tests/test_only_server_owner.py` | 0 · Ran 22, OK | 0 · Ran 22, OK |
| `python tests/test_owner_dev_tiers.py` | 0 · Ran 23, OK | 0 · Ran 23, OK |
| `python tests/test_prestige_inventory_fix.py` | 0 · Ran 22, OK | 0 · Ran 22, OK |
| `python tests/test_prestige_sync_fix.py` | 0 · Ran 15, OK | 0 · Ran 15, OK |
| `python tests/test_public_convert_trade.py` | 0 · Ran 9, OK | 0 · Ran 9, OK |
| `python tests/test_role_linked_shop_items.py` | 0 · Ran 11, OK | 0 · Ran 11, OK |
| `python tests/test_slash_command_default_permissions.py` | 0 · Ran 16, OK | 0 · Ran 16, OK |
| `python tests/test_streak_public_receipt.py` | 0 · 22/22 checks passed | 0 · 22/22 checks passed |
| `python tests/test_supervisor_start_sh.py` | 0 · Ran 6, OK | 0 · Ran 6, OK |

**Verdict: NOT READY FOR PR.** Resolve the legacy cutover. Confirm single-writer operation or approve a stronger ordering design. No deployment or integration action taken.

</details>
