# Unfinished features — preservation notes

Written during the repository cleanup (`docs/CLEANUP_MANIFEST.md`). Nothing here was changed, completed or removed. All live files below are loaded/served by the running app; only stale root-level duplicates of them were deleted.

Facts below come from reading the repository. Statements marked **(owner)** come from the project owner, not from code. Where the code does not show a problem, none is claimed.

## 1. Ticket system

**Where it lives**
- Bot: `cogs/tickets.py` (700 lines; loaded in `main.py`).
- Dashboard: `dashboard/api/tickets.py`, `dashboard/templates/manage/tickets.html`.
- Tables (created in `database.py`): `tickets`, `ticket_settings`, `ticket_categories`, `ticket_panels`, `ticket_ratings`.
- Tests: `scripts/test_events_tickets_scheduler_remediation.py` (shared with events).

**What looks present:** category select, per-category viewer/closer/auto-assign roles, embed templates with placeholders, panels, ratings.

**Open points**
- **(owner)** not considered stable enough to ship.
- Only one dedicated test file, shared with events/scheduler; no end-to-end test of open -> claim -> close -> rating.

**Before resuming:** list the specific unstable behaviors (none are recorded in the repo), add tests for the full ticket lifecycle, review panel/category permission handling.

## 2. Tag system (Tag Missions + Tag Partners)

**Where it lives**
- Bot: `cogs/tagmissions.py` (284), `cogs/tagpartners.py` (118).
- Dashboard: `dashboard/api/tagmissions.py`, `dashboard/api/tagpartners.py`, `dashboard/templates/systems/tagmissions.html`, `dashboard/templates/systems/tagpartners.html`.
- Tables: `tag_missions`, `tag_mission_participants`, `tag_partner_rewards`, `tag_join_reward_log`.
- Tests: `scripts/test_tagmissions_save.py`, `tests/test_tagpartners_primary_guild.py`.

**Known dependencies:** rewards flow through the shared role/item grant path. `STATUS.md` records that any cosmetic-role reward (including tag missions/partners) uses the single-equipped-slot swap. Items created only by these rewards have no `item_catalog` row, so they default to `rarity='common'` and no icon until an admin adds one (no admin editor exists; `STATUS.md`).
- `cogs/tagpartners.py` deliberately skips the welcome message when a reward may not have been delivered yet.

**Open points**
- **(owner)** not considered stable enough to ship.
- No admin catalog editor for tag-reward items.
- Tests cover save and primary-guild behavior only.

**Before resuming:** exercise the reward grant end to end on a test guild, add catalog rows or the missing editor for reward-only items, confirm join-reward logging cannot double-grant.

## 3. Minigames / Events

**Where it lives**
- Minigames: `cogs/minigames.py` (617), `utils/minigame_engine.py` (986), `utils/minigame_store.py` (1374), `dashboard/api/minigames.py` (936), `dashboard/templates/systems/minigames.html`, `minigame_builder.html`.
- Events: `cogs/events.py` (545; `/event_create`, `/event_list`, button-race view), `dashboard/templates/systems/events.html` (38 lines), route `/events` in `dashboard/app.py`.
- Tables: `events`, `event_winners`, plus the minigame store tables.
- Plan: `MINIGAMES_V2_PLAN.md` (914 lines).
- Tests: `scripts/test_minigame_{api,engines,migration,spawn,store}.py`, `scripts/preview_minigames_dashboard.py` (a preview helper, not a test).

**Status**
- Minigames have substantial engine, store, API and test code. `MINIGAMES_V2_PLAN.md` still says "No code has been written or modified yet", which was out of date when written; a status banner now says so (original text kept). Phase 6 and decision conformance are still unverified.
- Events are thinner. The dashboard page is read-only, and its own text says events "will be fully configurable in Phase 5".
- `utils/minigame_engine.py` has abstract hooks that raise `NotImplementedError` (base-class contract, not a gap by itself).
- **(owner)** the Event System is blocked by a dependency chain: Economy Base Repair -> Economy v2 -> Engines -> Event System. Not verifiable from code.

**Before resuming:** verify Phase 6 and decisions D1–D11 against the code, decide Events scope, finish the Economy chain first, then build the Events dashboard.

## 4. Other items found during the audit

- **Unmerged rank-card render offload.** `docs/preserved/rank_card_renderer_threaded_snapshot.py` is an older renderer snapshot that runs the Pillow work through `asyncio.to_thread`; the live `utils/rank_card_renderer.py` does not, and `cogs/leveling.py` awaits it directly (so rendering can block the event loop). It was preserved, not merged, because merging changes runtime behavior. Compare the two before porting.
- **Unapplied dashboard tweak.** `docs/preserved/economy-currency-livereload.patch` was never applied: it makes the Economy page update the currency icon without a reload.
- **Two shop-options tests.** Root `test_shop_options.py` and `scripts/test_shop_options.py` assert different things (the scripts version was rewritten for the legacy-shop removal). Reconcile them before deleting either.
- **Test harness quirk.** `tests/test_boost_delivery.py` and `tests/test_boost_tamper_warning.py` use the root `phase1_support.py`, an older variant of `scripts/phase1_support.py`. Unifying them means migrating the root test cluster.
