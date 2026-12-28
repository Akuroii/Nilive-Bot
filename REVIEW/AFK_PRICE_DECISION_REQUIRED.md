# AFK price — owner decision required (not implemented)

> Final audit, 2026-12-27. The agreement required a numeric AFK price in the
> existing AFK Command Manager config, end to end. **No semantics for it exist
> anywhere in the repository**, so per the audit rules nothing was invented:
> no UI-only input, no schema change, no runtime charging. This note isolates
> the exact decision needed and the precise integration points, so the feature
> can be implemented in one focused pass once the owner decides.

## What was searched (no hits for price/cost/charge semantics)

- `docs/`, `REVIEW/`, root markdown, `docs/history/WALLET_HANDOFF.md`
- PRs #50, #51 (AFK lifecycle), #196 (AFK lifecycle + Footer Icon) bodies
- All GitHub issues (only #157 exists; it is about Action Menus)
- Runtime: `cogs/afk.py` (no price/balance path), wallet/economy utils
  (`utils/economy_safe.py` has `safe_deduct` — never called by AFK)
- Dashboard: `dashboard/app.py` AFK metadata (`params: ["reason"]` only),
  `commands.html` AFK special-casing, `command_toggles` schema (no price column)

## Decision needed from the owner

1. **Currency** — coins, diamonds, or another balance? (existing balances live
   in the economy/wallet tables; `utils/economy_safe.py:safe_deduct` is the
   established debit primitive.)
2. **Default price** — free (0) until configured, or a flat default amount?
3. **Charge point** — at `!afk` activation (before the session starts), at
   return/cancellation, or per saved mention?
4. **Insufficient balance** — refuse activation silently, or with a message?
   Exact Arabic copy needed if a message is shown.
5. **Failure semantics** — if charging succeeds but `set_afk` fails (or the
   reverse), refund/rollback or leave it? Transaction boundary?
6. **Repeated `!afk` while already AFK** — currently an idempotent no-op reply
   (no new session). Confirm: never charged again.
7. **Dashboard toggle off** — when `afk` is disabled for new sessions in the
   Command Manager, price is moot. Confirm no charge path exists there.
8. **Bounds/validation** — integer only? Minimum 0? Maximum cap? Validation
   copy for invalid input (non-numeric, negative, overflow)?
9. **Paid Curiosity thumbnail** — exact thumbnail image URL for the purchase
   embed (none exists in the repo today).
10. **Purchase-button emoji** — custom emoji name **and ID** for the purchase
    button (the approved privacy-response emoji `catto_evil` is a different
    element and must not be assumed to be this one).
11. **Unlock scope** — what paying unlocks (one return-card view? the whole
    session's saved mentions?), expiry, and whether repeat access re-charges.

> Final-completion re-search (2026-12-27, HEAD eb956f7): `git log --all -S
> curiosity/Curiosity/afk_price/"paid curiosity"` returns **zero commits in
> all history**; repo-wide grep for "curiosity" returns only this file;
> GitHub issue/PR search returns nothing (sole open issue #157 is about
> Action Menus). Items 9–11 are therefore as unrecoverable as 1–8: no
> thumbnail URL, button emoji, unlock scope, or purchase wording exists
> anywhere to implement from. Decisions 1–11 above are the complete,
> minimal owner input needed; nothing was invented and no inert price
> field was added.

## Integration points when decided (implementation-ready)

| Layer | Location | Change needed |
|---|---|---|
| Config UI | `dashboard/templates/manage/commands.html` (afk special-case ~line 1222) | Numeric price input shown only for `afk`; client-side bounds mirroring server rules |
| API/metadata | `dashboard/app.py` `COMMAND_METADATA["afk"]` (~line 2416) | Add `price` param descriptor; validate server-side (int, bounds) like other numeric fields |
| Persistence | `command_toggles` (existing per-command config table) **or** `guild_settings_kv` | Needs owner approval if a new column is chosen — zero-schema KV alternative exists but must be confirmed atomic/safe for this use |
| Runtime gate | `utils/command_gating.py` `TOGGLE_SELECT` / `load_toggle_row` | Read price alongside existing toggle row |
| Runtime charge | `cogs/afk.py` `_run_afk` (before `set_afk`, after toggle/cooldown/reason gates) | `safe_deduct(...)`; insufficient → owner-approved refusal; failure after charge → owner-approved rollback |
| Tests | `scripts/test_afk.py` pattern | Normal charge, insufficient balance, invalid config, repeated `!afk` (no double charge), charge/set_afk failure rollback |

## Current AFK state (unchanged, verified)

Lifecycle, mention snapshots with dedup, 10/page pagination, session-bound
persistent return-card button, privacy reply
(`هش هش ناس فضولية <:catto_evil:1438541407743901738>`), and all Arabic copy/
emojis are intact and test-covered (`scripts/test_afk.py` green). The three
cards + mentions panel were re-audited in final-audit screenshots
(`REVIEW/FINAL_AUDIT_2026-12-27/screenshots/`); no presentation defect found.
