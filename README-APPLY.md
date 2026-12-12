# README-APPLY — /trade security gate (membership age + weekly limit)

## Commits

- **Base:** `8019bb352e2f2d1f0a89e2f24b5e5fd0cf2fbfb3` (`origin/main`, "Add
  files via upload (#179)") — this is the commit you merged from the
  prior convert/trade package, reconfirmed as current `origin/main` at
  packaging time.
- **Tested commit:** `7b453e3` on a local, unpushed branch
  `feat/trade-security-gate` (one commit on top of the base above).

## What this adds

`/trade` now refuses to open a session unless **both** the initiator and
the target member pass two checks:

1. **Minimum server membership age — 7 days.** Checked against
   `discord.Member.joined_at`. If Discord doesn't supply `joined_at` for
   some reason, the check fails closed (treated as not-yet-eligible) —
   it never silently allows.
2. **Weekly trade limit — 4 trades per rolling 7-day window.** Counted
   from the existing `trade_history` table — no schema change. This is a
   **rolling window**, not a fixed calendar-week counter: as each of a
   user's trades ages past 7 days old, that slot frees up on its own,
   one at a time, rather than all four resetting together on a fixed
   weekly boundary. I chose this over adding a separate per-user counter
   + reset-timestamp because it needs no new table/column and has no
   "forgot to reset" failure mode — it's always a live read of real
   trade history.

Either check failing sends a single ephemeral message naming which
participant and which rule, and returns immediately — no `TradeSession`
is created, no DB write happens, nothing else about the trade flow is
touched.

## Files included and why they changed

| File | Change |
|---|---|
| `cogs/trade.py` | Adds `MIN_SERVER_MEMBERSHIP_DAYS = 7`, `WEEKLY_TRADE_LIMIT = 4`, `WEEKLY_TRADE_WINDOW_DAYS = 7`, a `_meets_membership_age()` helper, and the two gate loops (membership age, then weekly count) at the top of the `trade()` command, before the existing active-session check. |
| `utils/trade_engine.py` | New `count_recent_trades(guild_id, user_id, days=7)` — a rolling-window `COUNT(*)` against `trade_history` where the user appears as either `user_a` or `user_b`, filtered to `created_at >= datetime('now', '-N days')`. |
| `tests/test_trade_security_gate.py` (new) | Membership-age gate: blocks a too-new initiator; blocks a too-new target even when the initiator is fine; allows at exactly 7 days; fails closed when `joined_at` is missing. Weekly-limit gate: blocks either participant at 4 recent trades, allows at 3. `count_recent_trades()` itself against a real `trade_history` table: counts a row whichever slot the user is in, excludes a row outside the window, excludes an unrelated pair's trade. |

Not touched: `/convert` (this request was specifically about `/trade`),
`/trade_history` (a separate, read-only command), the dashboard's
read-only Trade history page, and `utils/command_gating.py`'s unrelated
admin-configurable per-command cooldown (that's a different, generic
mechanism — this is a purpose-built rule inside the trade command
itself).

**Pre-existing, unrelated, not touched:** there's a stray, orphaned
top-level `trade_engine.py` file (not `utils/trade_engine.py`) that's an
older, out-of-date copy of this module — nothing imports it (confirmed
by searching the whole repo), so it's dead code, not a second source of
truth in use. I left it alone; flagging it here in case you want it
deleted separately, since that's outside this fix's scope.

## Test results (run fresh at packaging time)

Environment: isolated venv, Python 3.12.3, same `requirements.txt` +
`pytest` as before, plus `pytest-asyncio` (needed for this file's
`@pytest.mark.asyncio` tests and async fixture — it isn't in
`requirements.txt`; `tests/test_trade_public_refresh.py` already uses the
same marker, so this is a pre-existing gap in the project's test
dependencies, not something this change introduces).

- `tests/test_trade_security_gate.py` — **8 passed**.
- `tests/test_trade_security_gate.py` + `tests/test_trade_public_refresh.py`
  together — **24 passed** — confirms the new gate doesn't disturb the
  existing trade-session/UI tests, which exercise `TradeView` directly
  and never go through the new gate at all.

## Verification performed before delivery

1. **Diff scope:** `git diff 8019bb3 feat/trade-security-gate` touches
   exactly these 3 files (`cogs/trade.py` +41/-1, `utils/trade_engine.py`
   +24/-0, new `tests/test_trade_security_gate.py`) — confirmed by both
   `--stat` and a full content read before packaging.
2. Tests re-run fresh on the branch (above).
3. **Byte-for-byte extraction check:** this ZIP's 3 files were extracted
   onto a clean checkout of base commit `8019bb3` and diffed against the
   tested branch's working tree — identical.
4. Manifest and `SHA256SUMS.txt` generated from the final staged files,
   then independently recomputed and checked (`sha256sum -c`) after the
   ZIP was built.
5. As the strongest check: ran `tests/test_trade_security_gate.py` and
   `tests/test_trade_public_refresh.py` directly from the freshly-patched
   clean-base checkout (not the branch worktree) — same pass count,
   confirming the package is self-contained and correct on its own.

## Important: existing policies and Discord-side settings are not touched

This feature adds a new rule inside the `/trade` command itself. It does
not read, write, or interact with:

- Any per-guild `command_access_policies`/`command_toggles` row for
  `trade` (from the earlier Command Visibility / public-access work) —
  whatever audience a guild has configured there (Everyone, specific
  roles, Only Server Owner, etc.) is evaluated exactly as before, by the
  existing unrelated gate in `utils/command_gating.py`, before a member
  ever reaches this new code. This feature is an **additional** rule on
  top of that, not a replacement for it.
- Any guild-specific Discord-side permission override set directly in a
  server's own Integrations settings — this bot cannot read or clear
  those from here.

In short: this patch can only make `/trade` **more** restrictive for
members who are new or have traded a lot this week. It never loosens or
overwrites anything a guild has already configured elsewhere.

## Known limitations

- No production database or live Discord access from this sandbox, so no
  real guild's current trade frequency or member-age distribution was
  inspected — this is new logic evaluated against live data only once
  deployed.
- The weekly limit is a rolling 7-day window, not a fixed calendar-week
  reset (Mon–Sun or similar). If you specifically want a hard reset on a
  fixed day instead of the gradual roll-off described above, say so —
  that needs a small added state table (a reset timestamp per user) and
  is a different, slightly larger change.
- `pytest-asyncio` is needed to run this test file and isn't currently in
  `requirements.txt` (pre-existing gap, not introduced by this change —
  see "Test results" above).

## Application order / instructions

No special order — these 3 files overwrite the same paths in your latest
project. No DB migration, no restart-order dependency beyond a normal bot
restart.

## Boundaries honored

Nothing was pushed, no PR was created or updated, nothing was merged or
deployed, no production data or live Discord permissions were touched,
and nothing from PR #178 (or any other open PR) is included.
