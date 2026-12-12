# README-APPLY — Make /convert and /trade public by default

## Commits

- **Base:** `0e3e9db52476636c5caf1963df13476c91d7f931` (`origin/main`,
  "Add files via upload (#175)") — confirmed identical to current
  `origin/main` at packaging time; PR #178 is not merged into `main` and is
  not part of this base or this diff.
- **Tested commit:** `3981fe6` on local, unpushed branch
  `fix/public-convert-trade` (one commit on top of the base above).

## Root cause

`main.py`'s `NeroCommandTree.PUBLIC_SLASH_COMMANDS` omitted `convert` and
`trade`. `NeroCommandTree.add_command()` therefore assigned
`discord.Permissions()` (value `0`) to both at registration — Discord's
admin-only default — and `utils/command_gating.py`'s
`resolve_command_default_access()` independently agreed with `admin_only`
via the same allowlist. Neither command has an
`@app_commands.checks.has_permissions` decorator. Both were already
classified `CATEGORY_E_DELEGABLE` in
`dashboard/utils/discord_command_permissions.py` (the same tier as `give`,
`wallet`, `streak`, etc.) — this was drift between that intended
classification and the actual registration allowlist, not a disagreement
about whether these commands should be public.

## Files included and why they changed

| File | Change |
|---|---|
| `main.py` | Adds `"convert"` and `"trade"` to `NeroCommandTree.PUBLIC_SLASH_COMMANDS` — 2 lines, nothing else touched. |
| `tests/test_slash_command_default_permissions.py` | `EXPECTED_PUBLIC_SLASH_COMMANDS` grows from 9 to 11 (adds `convert`, `trade`); `EXPECTED_RESTRICTED_SLASH_COUNT` becomes 85 (was 87); `EXPECTED_SLASH_COUNT` (96) and `EXPECTED_TOTAL_APP_COMMANDS` (97) are unchanged. The existing generic per-command loop in `test_public_commands_unrestricted_and_unchanged` already asserts `default_permissions_is_none` and `payload_default_member_permissions is None` for every name in that set, so it now covers both commands automatically. |
| `tests/test_public_convert_trade.py` (new) | Focused coverage for what the file above doesn't check: `resolve_command_default_access()` resolves both commands to `"public"`; an ordinary non-administrator member with no stored `command_toggles`/`command_access_policies` row is allowed to run either; an independent advanced restriction (a disabled-role blacklist) on the same row is still enforced — this fix does not bypass it. |

No schema change, no change to `utils/command_gating.py`'s evaluation logic,
no change to `dashboard/utils/discord_command_permissions.py`'s
classification matrix, and no change to any other command's allowlist
membership.

## Test results (run fresh at packaging time)

Environment: the same isolated venv (Python 3.12.3, `pip install -r
requirements.txt pytest`) used throughout this work.

- `tests/test_public_convert_trade.py` — **9 passed**.
- `tests/test_slash_command_default_permissions.py` — **16 passed**
  (this is the subprocess-isolated, full-tree-registration harness; it is
  the authoritative check for the 96-total / 11-public / 85-restricted
  counts and for both commands serializing
  `default_member_permissions = null`).

Related regression suites (`test_command_groups.py`,
`test_command_access_engine.py`, `test_command_access_manager_ui.py`,
`test_owner_dev_tiers.py`, `test_only_server_owner.py`) were run against
this same branch in the prior turn of this session and passed (170 passed,
1 skipped, 32 subtests passed) — included here for the record, not re-run
in this packaging pass since none of those three files changed again.

## Verification performed before delivery

1. **Diff scope:** `git diff 0e3e9db fix/public-convert-trade` touches
   exactly these 3 files (`main.py` +2/-0, `tests/test_slash_command_default_permissions.py`
   +4/-2, new `tests/test_public_convert_trade.py`) — nothing else, confirmed
   by both `--stat` and a full content diff read before packaging.
2. Tests re-run fresh on the branch (see above).
3. **Byte-for-byte extraction check:** this ZIP's 3 files were extracted onto
   a clean checkout of base commit `0e3e9db` and diffed against the tested
   branch (`fix/public-convert-trade` at `3981fe6`) working tree — identical,
   no differences.
4. Manifest and `SHA256SUMS.txt` generated from the final staged files (see
   below); checksums re-verified by recomputation after the ZIP was built.
5. Confirmed `origin/main` is still at `0e3e9db` (PR #178 has not merged),
   so this base is current and nothing from #178 is or could be in this
   diff.

## Important: what this patch does and does not guarantee

This patch changes the **default**. It does not read, write, or clear:

- Any existing **explicit per-guild `command_access_policies` /
  `command_toggles` row** for `convert` or `trade` — if a guild already has
  one (e.g. an admin previously set it to "Administrators only" or a
  specific role list as a workaround for this bug), that row is untouched
  and continues to take precedence over the new public default, exactly as
  it already did over the old admin-only default. `evaluate_toggle_row`'s
  access-policy branch is unmodified.
- Any **Discord-side, guild-specific command permission override** a server
  owner/admin may have set directly in that guild's own Discord Integrations
  settings, independent of this bot's registration. This bot cannot read or
  clear those from here, and this patch does not attempt to.

In short: after this patch, members with no special configuration will be
able to use `/convert` and `/trade`. A guild that already has its own
explicit restriction on either command — set in the bot's dashboard or
directly in Discord — will keep that restriction until someone changes it
there. Nothing here silently overwrites it.

## Known limitations (unchanged from the prior report)

- No production database or live Discord access was available from this
  sandbox, so no existing `owner_only`/`command_access_policies` rows or
  guild-specific Discord permission overrides for `convert`/`trade` could be
  inspected. Query to check after deploying:

  ```sql
  SELECT guild_id, command_name, owner_only FROM command_toggles
  WHERE command_name IN ('convert', 'trade');
  SELECT guild_id, command_name, access_mode, role_ids FROM command_access_policies
  WHERE command_name IN ('convert', 'trade');
  ```

- Discord will not show the new default to members until the bot's normal
  `tree.sync()` (already runs once at startup, in `sync_startup_commands()`)
  executes after this code is deployed.

## Application order / instructions

No special order — these 3 files simply overwrite the same paths in the
latest project. No DB migration, no restart-order dependency beyond a
normal bot restart so `tree.sync()` picks up the new registration.

## Boundaries honored

Nothing was pushed, no PR was created or updated, nothing was merged or
deployed, no production data or live Discord permissions were touched, and
nothing from PR #178 is included (confirmed: `origin/main` is still at the
same commit this package is based on).
