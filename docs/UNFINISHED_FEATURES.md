# Unfinished features: what the code actually contains

Last verified against the repository on 2026-12-24 (`maintenance/test-infra-and-docs`). Nothing here was changed, completed or removed by the cleanup; only stale root-level duplicates of these files were deleted (`docs/CLEANUP_MANIFEST.md`).

How to read this:
- **Confirmed** = checked in the code, schema or tests, with the file named.
- **Owner-stated** = told to the maintainers by the project owner. The code can neither confirm nor contradict it.
- **Not verifiable** = cannot be settled from the repository.

Test status below comes from `python scripts/run_python_tests.py` (see `docs/TESTING.md`).

## 1. Ticket system

**Owner-stated:** not considered stable enough to ship. No specific instability is recorded anywhere in the repository.

**Confirmed: implemented in the bot** (`cogs/tickets.py`, 700 lines, loaded by `main.py`)
- Slash commands `/ticket_setup`, `/ticket_add`, `/ticket_remove`.
- A category select and an Open Ticket button, plus Close, Claim, Add Member, Reopen and Delete controls.
- Per-category viewer, closer and auto-assign roles. Category-closer permission is checked, and a deleted staff role fails closed on claim.
- `max_per_user`, `name_format`, `support_role_id`, transcripts (`save_transcripts`, `transcript_channel_id`) and per-category `open_embed` with the same placeholders welcome embeds use.

**Confirmed: dashboard** (`dashboard/api/tickets.py`, `dashboard/templates/manage/tickets.html`): list, settings, categories (CRUD and reorder), panels (CRUD).

**Confirmed: stored or shown but not wired to the bot**
- `ticket_settings.auto_close_hours`: editable in the dashboard and saved, but nothing in the repository reads it to close tickets. The bot only inserts the default.
- `ticket_panels`: the dashboard saves panel name, channel, embed and buttons, but `cogs/tickets.py` never reads the table. Whether a saved panel can be posted to Discord from anywhere is **not confirmed**; posting goes through `/ticket_setup`.
- `ticket_ratings`: the table exists and the dashboard reads averages from it (`dashboard/api/tickets.py:399`, `dashboard/app.py:1318`), but no code in the repository inserts a rating. The rating feature has a reader and no writer.

**Tables:** `tickets`, `ticket_settings`, `ticket_categories`, `ticket_panels`, `ticket_ratings`.

**Tests:** one ticket-specific test (`scripts/test_events_tickets_scheduler_remediation.py::test_deleted_staff_role_fails_closed_for_ticket_claim`, passes). Others only mention tickets incidentally. No test covers open, close, reopen or transcript flows.

**Before resuming:** decide whether `auto_close_hours`, panels and ratings are in scope (each is a dashboard control without a bot counterpart); add lifecycle tests; reproduce the instability the owner has in mind.

## 2. Tag system (Tag Missions and Tag Partners)

**Owner-stated:** not considered stable enough to ship.

**Confirmed: implemented**
- `cogs/tagmissions.py` (284 lines): a 5-minute `tasks.loop` and a confirmation view; reads the Discord server tag through `Member.primary_guild` (discord.py 2.6+). `cogs/tagpartners.py` (118 lines): an `on_member_join` listener that grants rewards by the same mechanism.
- Dashboard: `dashboard/api/tagmissions.py` (list, save, cancel, delete), `dashboard/api/tagpartners.py` (list, save, delete), plus `systems/tagmissions.html` and `systems/tagpartners.html`.
- Rewards go through `utils/reward_engine.give_reward` (both cogs). The `cogs/tagpartners.py` docstring says `tag_join_reward_log` makes a join reward one-time, and the cog skips the welcome text when a reward may not have been delivered yet.
- Tables: `tag_missions`, `tag_mission_participants`, `tag_partner_rewards`, `tag_join_reward_log`.

**Confirmed gap (`STATUS.md`, owner decision "not now"):** there is no admin catalog editor for non-shop items. A reward item that exists only through tag missions, tag partners, events, minigames or missions has no `item_catalog` row until someone adds one, and falls back to `rarity='common'` with no icon.

**Tests (both pass):** `scripts/test_tagmissions_save.py` covers saving a mission only (no reward code); `tests/test_tagpartners_primary_guild.py` references the reward path (8 mentions; not checked whether it is stubbed). No test is known to run a real grant against a database.

**Before resuming:** run a reward grant end to end on a test guild, resolve the catalog gap, and add a test that a repeat join cannot grant twice (the docstring says it cannot; no test is known to check it).

## 3. Minigames and Events

**Owner-stated:** not considered stable enough to ship; the Event System is blocked by the chain Economy Base Repair -> Economy v2 -> Engines -> Event System. **Not verifiable** from the code.

### Minigames: substantial implementation
- `utils/minigame_store.py` (1374 lines, defines the seven `minigame*` tables: `minigames_config`, `minigame_categories`, `minigame_templates`, `minigame_rewards`, `minigame_spawn_requests`, `minigame_bag_state`, `minigames_log`), `utils/minigame_engine.py` (986 lines; Quick Click, Wheel, Multiple Choice and Rock-Paper-Scissors engines), `cogs/minigames.py` (617 lines; `/minigames_setup`, `/minigames_spawn`, `/minigames_stats`, a check loop and a spawn-request poller), `dashboard/api/minigames.py` (936 lines), `systems/minigames.html`, `systems/minigame_builder.html`.
- The two `NotImplementedError`s in `utils/minigame_engine.py` are abstract hooks on the `MinigameEngine` base class, overridden by every engine class; they are not missing features.
- All five minigame tests pass: `scripts/test_minigame_{store,engines,api,migration,spawn}.py`.
- `MINIGAMES_V2_PLAN.md` carries a status note: its "no code written" line predates the implementation. **Not verifiable:** whether Phase 6 (production migration and tier-code retirement) happened, and whether every decision D1-D11 matches the code.

### Events: thinner
- Bot: `cogs/events.py` (545 lines) with `/event_create`, `/event_list` and `ButtonRaceView`. Tables: `events`, `event_winners`.
- Dashboard: only a read-only list. `/events` in `dashboard/app.py` renders `systems/events.html` (38 lines), which says "Events will be fully configurable in Phase 5" and shows existing rows. There is no events API module under `dashboard/api/`.
- Tests: `scripts/test_events_tickets_scheduler_remediation.py` (passes) covers atomic capacity and duplicate checks, durable item rewards for winners, and scheduled events being disabled only after a verified launch.

**Before resuming:** verify Phase 6 and D1-D11 against the code, decide the Events scope, finish the Economy chain the owner describes, then build the Events dashboard.

## 4. Other items found during the audit

- **Unmerged rank-card render offload (confirmed).** `docs/preserved/rank_card_renderer_threaded_snapshot.py` offloads the Pillow work with `asyncio.to_thread`. The live `utils/rank_card_renderer.py` does not, and `cogs/leveling.py` awaits `render_rank_card` directly. Preserved, not merged, because merging changes runtime behavior.
- **Unapplied dashboard tweak (confirmed).** `docs/preserved/economy-currency-livereload.patch` was never applied: it would update the currency icon on the Economy page without a reload.
- **Test failures that predate the cleanup.** 17 test files fail on `main` and on the pre-cleanup tree alike (`scripts/test_expectations.txt`), including prestige, voice-guard and shop-lifecycle tests.
