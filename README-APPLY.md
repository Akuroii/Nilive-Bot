# README-APPLY — Command Visibility + Only Server Owner (ported to latest main)

## Base commit

- **Base:** `d8f94bb38ae00db40313837cd8892f3177a8d9e7` — "Add files via upload (#174)"
  — this is `origin/main` on `Akuroii/Nilive-Bot` at the time this package was
  built (fresh clone, working tree clean, no unpushed local commits found).
- The two feature commits were applied on top of that base in an isolated
  local branch (`feat/unified-command-visibility-ported`), never pushed, never
  merged:
  - `0f63840` — dashboard(commands): one unified Command Visibility surface
  - `18e638a` — feat(commands): Only Server Owner audience tier (execution
    gate + config authority)

These are the same two commits that originally made up
`feat/unified-command-visibility` (old tip `cd1515a1`, old base `6adf1cc7`,
merge commit for PR #163). The old base (`6adf1cc7`) is an ancestor of the
current main, so this was a straight port, not a reconciliation of diverged
history.

## What changed on main since the old implementation, and how it was handled

Between the old base and the current base, only one file in the feature's
footprint changed on main: `dashboard/app.py`, via the Shop/Shop-Designer
work (`fa3146a`, with an intermediate revert/reapply `0e3362c`/`1c0e68e`
touching the same function). That change is in the unrelated `shop()` route
(adding an `option_of_id` column to the items query and a parent/child
picker) — a completely different function from the ones this feature edits
(`commands_dashboard()`, `_is_actual_guild_owner()`,
`api_command_owner_only_save()`, `api_command_settings_save()`). A cherry-pick
of both commits onto current main applied cleanly with only line-number
context shifts; the resulting diff content is byte-identical to the original
feature diff. No manual conflict resolution in `app.py` was required.

The other seven files in the feature's footprint (`database.py`,
`utils/command_gating.py`, the two JS files, the CSS file, and the template)
had **zero** commits touching them on main between the old base and the
current base, so they ported verbatim.

## Files included and why they changed

| File | Why |
|---|---|
| `dashboard/app.py` | `commands_dashboard()` now computes and passes `is_actual_guild_owner`; new `_is_actual_guild_owner()` helper (reads `bot_guilds.owner_id`, fails closed); new `POST /api/commands/owner-only/<command>` endpoint, gated to the real guild owner only, that writes `command_toggles.owner_only` in a single-column upsert. |
| `database.py` | Ensures the `command_toggles.owner_only` column/schema path used by the above exists (no new table, no destructive migration — see "Schema" below). |
| `utils/command_gating.py` | `evaluate_toggle_row()` gains the "Only Server Owner" execution branch: real guild owner → allow; explicit `DEV_ID` → allow; `OWNER_ID` alone → deny; all other Discord Administrators → deny; DM invocation → deny (no guild owner to resolve). Channel restrictions, cooldowns, bot-permission and target-hierarchy checks are untouched and still apply. |
| `dashboard/templates/manage/commands.html` | Replaces the old Command Groups box + per-command Visibility section + per-category "Restrict" role field with one Command Visibility surface: category selector, search, flat command list, one audience selector per row (Everyone / Administrators only / Specific roles / Only Server Owner), role picker revealed only for "Specific roles," multi-select + bulk apply. Blocked Roles and Allowed/Blocked Channels remain as a separate, collapsed-by-default "Advanced restrictions" block with an active-state indicator. No role-first grid, no "Viewing as," no duplicate Group-first panel. |
| `dashboard/static/js/command-groups.js` | Client logic for the above: multi-select state, shared editor, role-picker fetch/reuse, optimistic UI with revision ordering, and partial-failure handling on bulk apply. |
| `dashboard/static/css/command-manager.css` | Styling for the new single-surface layout and the collapsed Advanced-restrictions indicator. |
| `tests/test_command_groups_ui.js` | Updated/extended UI-level test for the above (multi-selection, shared editor, role-request reuse, revision ordering, guild race, partial-failure UI). |
| `tests/test_only_server_owner.py` (new) | New test file: unit tests for the `evaluate_toggle_row()` execution gate (guild owner, DEV_ID, OWNER_ID-alone, other admins, DM, channel/cooldown/hierarchy interaction) plus Flask-test-client tests for the configuration-authority gate on `/api/commands/owner-only/<command>`. |

No schema changes beyond the existing `command_toggles.owner_only` column
this feature already relies on (per the task's "no schema changes unless
genuinely unavoidable" — none were needed here; this reuses the column and
general-purpose group/sync engine already shipped in PR #163).

## Only Server Owner — identity matrix implemented

| Identity | Can execute |
|---|---|
| Actual Discord guild owner (`bot_guilds.owner_id` for that guild) | YES |
| Explicitly configured `DEV_ID` | YES |
| `OWNER_ID` alone (not independently the guild owner or in `DEV_ID`) | NO |
| Other Discord Administrators | NO |
| Other members | NO |
| DM invocation | NO (no guild owner to resolve) |

Configuration authority (who may flip the Only-Server-Owner toggle itself):
only the real guild owner, verified server-side on every request to
`/api/commands/owner-only/<command>` — `DEV_ID` and `OWNER_ID` alone are
rejected with `403 only_guild_owner_can_change_owner_only`, even though both
pass the page-level `@require_page("commands")` check that lets them into the
rest of the page.

**Not included in this package** (carried over unchanged from the prior
session, flagged there as deliberately deferred, and out of scope for this
port): the Discord-side `DEV_ID` user-permission overwrite for per-command
decorators such as `@app_commands.checks.has_permissions` on
kick/ban/timeout/warn/economy/etc. Those decorators still independently
require the underlying Discord permission and are not touched by this
package. If you want that implemented, say so explicitly — it needs its own
narrowly-scoped exception per decorated command and an OAuth/permission
reconciliation step, which this package intentionally does not add.

## `owner_only = 1` rows on the current project

This port was built and tested in an isolated clone with no access to your
production database (no Railway connection was made, per your working
boundaries). **I could not inspect current `owner_only = 1` row counts** —
the earlier session's count should not be assumed current. After deploying,
check with:

```sql
SELECT guild_id, command_name FROM command_toggles WHERE owner_only = 1;
```

This feature does not reset, rewrite, or touch existing rows on write — the
save endpoint is a single-column upsert — so whatever is already set is
preserved regardless.

## Tests actually run and their results

Environment: fresh venv, `pip install -r requirements.txt pytest`, Python
3.12.3; Node 22.23.5 + `jsdom` for the JS UI test. All run against the
**ported, integrated working tree** (current main + both feature commits),
not the old branch.

- `tests/test_only_server_owner.py` — **22 passed** (execution-gate unit
  tests + Flask-test-client configuration-authority tests).
- `tests/test_command_groups.py`, `test_command_access_engine.py`,
  `test_command_access_manager_ui.py`, `test_owner_dev_tiers.py`,
  `test_slash_command_default_permissions.py` (closely related regression
  suites) — **164 passed, 1 skipped, 32 subtests passed**.
- `tests/test_command_groups_ui.js` (Node + jsdom) — **PASS**: multi-selection,
  shared editor, role-request reuse, revision ordering, guild race,
  partial-failure UI.
- Broader regression pass across the rest of `tests/` (excluding a few
  non-pytest standalone scripts and JS harnesses that need external fixtures)
  — **188 passed** on the ported branch. I re-ran the identical broad pass on
  an unmodified clone of current `main` for comparison: it shows the same
  pre-existing collection errors and the same order of cross-test
  interference when the *entire* suite is run in one process (shared
  temp-dir/socket state across files that aren't designed to run together) —
  213 passed on unmodified main vs. 188 on the ported branch's broad run, but
  **every file group run in isolation passes cleanly on both**, and the
  isolated numbers above (22 + 164 + JS pass) are the ones I'd trust. This is
  an existing characteristic of the test suite, not something this port
  introduced — I did not weaken or remove any assertion to make anything
  pass.
- `tests/test_mvp_post_restart_settlement.py` is a standalone script (calls
  `sys.exit()` at import time), not a pytest module; run directly it passes
  5/5 on both the ported branch and unmodified main. Unrelated to this
  feature.

## Verification before delivery

Extracted this ZIP's files into a clean checkout of base commit
`d8f94bb38ae00db40313837cd8892f3177a8d9e7` and diffed the result against the
tested integrated working tree (base + both commits) — identical. No required
file is missing, nothing unrelated is included.

## Application order / instructions

No special order needed — these 8 files simply overwrite the same paths in
your latest project. There is no interdependency with any file outside this
set. After copying them in:

1. Restart the dashboard process (template/static/py changes need a reload).
2. No DB migration step is required.
3. Recommended smoke check after deploy: open Command Visibility, confirm the
   single surface renders (no Group-first panel), toggle one command to
   "Only Server Owner" as the real guild owner, confirm a non-owner admin is
   denied execution, confirm `DEV_ID` can execute it without an Administrator
   role for commands that don't carry an independent
   `@app_commands.checks.has_permissions` decorator (see "Not included"
   above for the ones that still do).

## Known limitations

- Discord-side `DEV_ID` user-permission overwrite (visibility workaround for
  per-command caller-permission decorators) is **not implemented** in this
  package — deliberately deferred, as it was in the original session.
- Current production `owner_only = 1` row count was not verified (no DB
  access from this sandbox) — check manually post-deploy with the query
  above.
- The full `tests/` directory does not pass cleanly as one giant pytest
  invocation on either branch (pre-existing cross-test interference,
  unrelated to this feature); use the isolated file-group runs listed above
  to judge this change specifically.
