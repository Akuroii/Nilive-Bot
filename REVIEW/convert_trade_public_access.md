# PR — Enable `/convert` and `/trade` for all members

**Base:** `0e3e9db52476636c5caf1963df13476c91d7f931` (`main`)
**Branch:** `arena/bdaab454-nilive-bot`
**Scope:** `/convert` and `/trade` only. No Command Visibility UI redesign, no
schema changes, no allowlist expansion beyond these two names, no direct
production SQL.

**Verdict: GO (code + local verification) — pending Akuroi's review and
production application of the per-guild visibility policy.**

---

## 1. Confirmed cause (what was actually denying members)

`NeroCommandTree.PUBLIC_SLASH_COMMANDS` in `main.py` is the single source of
truth for two independent layers:

| Layer | Code | Effect when a name is missing |
|---|---|---|
| Discord registration | `NeroCommandTree.add_command()` → `root.default_permissions = discord.Permissions()` | `default_member_permissions = 0` → command is **Administrator-only** in the `/` picker |
| Runtime gate | `utils/command_gating.resolve_command_default_access()` → `_load_authoritative_public_slash_commands()` (reads the same set, from the module or via AST) | resolves to `"admin_only"`; with no `command_access_policies` row, `_evaluate_default_access_gate()` rejects the member with **"You don't have permission to use this command."** |

Neither command has an `@app_commands.checks.has_permissions(...)` decorator
(`cogs/economy.py:134`, `cogs/trade.py:590`), and both are **Category E**
(`CATEGORY_E_DELEGABLE = frozenset({"boostcolor_list", "boosters", "convert",
"give", ...})` in `dashboard/utils/discord_command_permissions.py`) since
2026-12-04. The static matrix allowed them; the tree allowlist did not. That
contradiction is the bug.

Measured on the base commit (scratch DB, isolated subprocess):

```
/convert  default_permissions=Permissions(0)  payload default_member_permissions=0
/trade    default_permissions=Permissions(0)  payload default_member_permissions=0
resolve_command_default_access("convert") -> "admin_only"
resolve_command_default_access("trade")   -> "admin_only"
```

## 2. The change

### `main.py`

```diff
         "missions",
         "richest",
+        "convert",
+        "trade",
     })
```

Two names, plus a comment explaining why they belong there. Nothing else in
`add_command()` changed: groups and every other command still receive
`discord.Permissions()` (fail closed).

### `tests/test_slash_command_default_permissions.py`

- `EXPECTED_PUBLIC_SLASH_COMMANDS` → 11 names, with `PREVIOUSLY_APPROVED_PUBLIC_SLASH_COMMANDS`
  kept as a literal frozen nine so accidental future widening fails loudly.
- `EXPECTED_PUBLIC_SLASH_COUNT = 11`, `EXPECTED_RESTRICTED_SLASH_COUNT = 85`
  (`96` slash commands unchanged, `97` total app commands, `1` context menu).
- The isolated live probe now also evaluates the **real runtime gate**
  (`evaluate_toggle_row` with a `command_obj`-derived `default_access`) for
  every registered command, and records:
  - `default_access` per command (public / admin_only),
  - an ordinary non-administrator member's verdict,
  - a member holding only `manage_messages` (Category C permission, not admin),
  - an Administrator's verdict.
- New assertions: `default_member_permissions` serializes as `null` for both,
  both resolve `"public"`, an ordinary member is allowed with no advanced
  restriction, administrators keep access, **every other command still resolves
  non-public and still denies the ordinary member**, and the allowlist growth is
  exactly `{convert, trade}`.

### `tests/test_convert_trade_public_access.py` (new)

20 focused tests, no live boot required: AST-isolated tree payloads, the AST
fallback path used by aliases, `evaluate_toggle_row` with real toggle-row shapes,
and the audit helper's verdicts. Explicitly proves the independent restrictions
are **preserved** (see §4).

### `scripts/audit_public_command_access.py` (new)

Read-only production audit. SQLite is opened with `file:...?mode=ro`
(no writes possible), Discord is contacted with `GET` only, no bot/dashboard
process is started. It reports, per guild:

- live `default_member_permissions` for `/convert` and `/trade`;
- every guild-level permission override and application-level ("Integrations")
  override inherited by them;
- the `command_access_policies` + `command_toggles` rows for exactly those two
  commands, plus counts/names of all other rows (so unrelated data is provably
  untouched);
- which toggle rows are actually restrictive vs. harmless (`enabled=1`,
  `owner_only=0`, no lists, no cooldown);
- with `--member`, the layer-by-layer verdict for a concrete member.

## 3. Test evidence (actually executed)

Python 3.11 in a throwaway venv at `/tmp/nero-env` with `requirements.txt`
installed. All databases are scratch files under `/tmp`; no production DB or
Discord token was used.

| Command | Result |
|---|---|
| `tests/test_slash_command_default_permissions.py` | **exit 0 — 23 tests, OK** |
| `tests/test_convert_trade_public_access.py` | **exit 0 — 20 tests, OK** |
| `tests/test_command_access_engine.py` | **exit 0 — 62 tests, OK** |
| `tests/test_command_access_manager_ui.py` | **exit 0 — 38 passed** |
| `tests/test_trade_public_refresh.py` | **exit 0 — 16 passed** |
| `tests/test_startup_command_sync.py` | **exit 0 — 5 passed** (needs `pytest-asyncio`) |
| `scripts/test_guild_install_only.py` | **exit 0 — 63 tests, OK** |
| `tests/test_only_server_owner.py` | **exit 0 — 22 tests, OK** |
| `scripts/test_phase1_runtime.py` | **exit 0 — 7 tests, OK** |
| `python -c "compileall ..."` | **exit 0** |
| `git diff --check` | **clean** |
| full `scripts/test_*.py` sweep (121 files) | **identical results to the base commit** |

### Pre-existing failures, reproduced on the base (not caused by this change)

Verified by extracting the base with `git archive 0e3e9db | tar -x -C /tmp/baseline`
and re-running the same commands:

- `scripts/test_phase2_backend.py`: 15 failures + 1 error on **both** trees —
  failure/error names diff **identical**.
- `tests/test_command_groups.py`: 1 error
  (`test_rendered_dom_editor_reduction` shells out to
  `git show d840238...:dashboard/templates/manage/commands.html`, and that object
  is not in this repository's history) on **both** trees. Same file is also
  skipped (jsdom absent).
- `tools/alias_probes/p2_real_cog.py`: 34/35 static guards on **both** trees
  (its `"evaluate_toggle_row" in main.py` guard predates the shared-gate refactor).

## 4. Independent restrictions — preserved, not removed

No schema change, no policy row written, no legacy column deleted. Because the
fix only stops *new* denials from the registration default, every other layer
still applies, and the tests pin that behaviour:

| Restriction | Source | Behaviour after the fix |
|---|---|---|
| `owner_only = 1` | `command_toggles` | still denies non-owners ("This command is restricted to the server owner.") |
| `disabled_roles` | `command_toggles` | still denies matching roles |
| `enabled_roles` / `allowed_roles` | `command_toggles` | still narrows when **no** policy row exists; untouched when a policy supersedes it (stored data preserved) |
| `disabled_channels` / channel allowlist | `command_toggles` | still denies in those channels |
| `enabled = 0` | `command_toggles` | still disabled |
| `cooldown_seconds` | `command_toggles` | still rate-limits |
| `command_access_policies` = `administrators` | policy row | still admin-only |
| `command_access_policies` = `roles` | policy row | still role-gated |
| Guild-level Discord overrides | Discord | untouched; still deny/allow |
| Application-level Integrations overrides | Discord | untouched; inherited restrictions still deny |
| Other commands' policies | policy rows | untouched (`test_other_commands_keep_their_admin_only_default_access`) |

**Restrictions that would still stop a member (must be reviewed, not silently
removed):** any `command_access_policies` row for `convert`/`trade` whose
`access_mode` is `administrators` or `roles`, any legacy `owner_only=1`,
`enabled=0`, a `disabled_roles` match, a channel restriction, or a
server-wide Integrations override. The audit script enumerates them per guild;
run it before signing off (see §6).

## 5. "Everyone" audience — how it is satisfied

Requirement: "Make their effective Command Visibility audience explicitly
Everywhere/Everyone using the existing supported command-access service/API."

- **Discord layer:** with the names in the allowlist, `add_command()` no longer
  touches `default_permissions`, so the synced payload carries
  `default_member_permissions: null` — Discord's own "Everyone" default. This is
  verified from the serialized payload, not from the Python constant.
- **Runtime layer:** `resolve_command_default_access()` reads the *registered
  command object first* and only falls back to the allowlist, so the gate and
  Discord cannot disagree.
- **Policy layer:** no `command_access_policies` row is created or modified by
  this PR. Deliberately so — the fix must not overwrite an operator's existing
  audience choice. Where a guild already has a restrictive row, the command
  stays restricted until an authorized owner sets it to **Everyone** through the
  supported path (`POST /api/commands/access/convert` with
  `{"mode": "everyone"}`, or the group preview/step endpoints), which writes
  `access_mode='everyone'` plus a verified Discord override. That is a
  deliberate, audited, per-guild action — not something this PR performs.

Trade-off, stated plainly: adding the names alone yields `null` on Discord and
`public` at the gate, but an existing saved policy row still wins
(`evaluate_toggle_row` checks `access_policy` before `default_access`). The
alternative — auto-writing `access_mode='everyone'` rows on startup — would
silently overwrite operator intent in every guild and needs the OAuth
step-up/verification machinery, so it is **not** included. If Akuroi wants
automation, that is a separate change to the runtime policy layer and should be
decided explicitly (see §6).

## 6. Live verification — exact Discord permissions (blocked in this environment)

There is **no `DISCORD_TOKEN`, `.env`, or production database** in this sandbox,
so no live Discord check could be executed here. This is stated rather than
fabricated. What was verified locally is the *payload Discord would receive*
(`default_member_permissions → null` from `Command.to_dict`), which is the only
thing the registration change controls.

Run this on the host that has the token (read-only; GETs and SQLite `mode=ro`):

```bash
python scripts/audit_public_command_access.py                 # all guilds
python scripts/audit_public_command_access.py --guild <G> --member <non-admin> \
    --channel <channel> --json
```

Expected after the bot's next successful `sync()`:

```
/convert: default_member_permissions=None ('Everyone') guild_overrides=none
/trade:   default_member_permissions=None ('Everyone') guild_overrides=none
convert/trade policy rows: none            <- or the row Akuroi intends
convert/trade restrictive toggle rows: none
member verdict: usable=True discord_visible=True
```

If a guild shows `default_member_permissions='0'`, the running process synced
before the change — `!sync` (developer) or a restart re-syncs.

## 7. Deployment notes

- `bot.tree.sync()` runs on READY, so a restart re-registers both commands with
  `null`. No manual Discord step is required for the default.
- Guild overrides are untouched by the sync, so a guild that previously set an
  admin-only override keeps it — intentionally, per §4/§6.
- Rollback is a one-line revert of the two names; registration returns to
  Admin-only and the runtime gate returns to `admin_only`.

## 8. Files changed

```
 main.py                                          | +2 names, +11 comment lines
 tests/test_slash_command_default_permissions.py  | expectations + 6 new tests, richer probe
 tests/test_convert_trade_public_access.py        | new, 20 tests
 scripts/audit_public_command_access.py           | new, read-only audit
```
