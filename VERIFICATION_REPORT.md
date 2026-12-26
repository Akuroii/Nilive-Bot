# PR #196 — verification report (rewritten during packaging cleanup)

Branch: `arena/84dcde06-nilive-bot`
Base: `main` at `31f522459d1571d65debbe9406f73fa7dd3bac68`
Implementation head reviewed: `da37ac06b72fb3c845fd545bdfe0e48f4f6ffbbb`
(`da37ac0` "Add files via upload (#197)", on top of `5705bb0` and `e1127cd`)

> This file was rewritten in the packaging/doc cleanup commit on top of
> `da37ac0`. That cleanup commit also removes
> `patch/0001-fix-afk-embeds-single-handler-AFK-return-button-foot.patch`.
> It changes no production code and no tests.
>
> An earlier version of this report was stale: it referenced a commit that
> does not exist in this repository's history, stated that the fixes were
> "not pushed" and that the remote branch was still at `e1127cd`, and claimed
> that only tests differed from `main`. All three statements were incorrect
> for `da37ac0` and have been removed. The deleted `.patch` file under
> `patch/` was the leftover workflow artifact of that earlier version
> (`git am patch/*.patch`); it duplicated history that is already on the
> branch.

## What actually changed vs `main` (at `da37ac0`)

15 files, +2334 / −155 at `da37ac0` (before this cleanup). Production files:

| File | Change |
|---|---|
| `cogs/afk.py` | AFK lifecycle rework; see "AFK" below |
| `cogs/embedbuilder.py` | Integer colors; shared embed-shape conversion; stored-template footer guard |
| `dashboard/api/embedbuilder.py` | Footer validation on send and on template save |
| `dashboard/api/minigames.py` | Footer validation in minigame embed validation |
| `dashboard/static/js/embed-composer.js` | Footer Icon field, preview, client-side footer validation, API-shape import |
| `dashboard/templates/manage/embedbuilder.html` | Block send / save-template when the client footer check fails |
| `dashboard/templates/systems/minigame_builder.html` | Client footer check in minigame embed validation |
| `utils/command_gating.py` | Shared `check_command_cooldown` helper reused by AFK |
| `utils/embed_schema.py` | Shared footer rule, `footer_error`, `flatten_embed_shape` |
| `utils/minigame_engine.py` | Flatten composer embed shape; validated http(s) footer icon URL |

Test files:

| File | Change |
|---|---|
| `scripts/test_afk.py` | Expanded AFK suite (incl. real `ViewStore` dispatch test) |
| `scripts/test_embed_footer_icon.js` | New executable Embed Composer runtime checks |
| `tests/test_embed_footer_paths.py` | New path tests: save, send, `/embed_send`, minigames |

Non-production artifacts present at `da37ac0`:

- `VERIFICATION_REPORT.md` — this file (rewritten by the cleanup commit).
- `patch/0001-fix-afk-embeds-single-handler-AFK-return-button-foot.patch` —
  removed by the cleanup commit; do not re-add.

Commit range on the PR branch at `da37ac0`:

1. `5705bb0` feat(afk, embeds): complete AFK lifecycle and footer icon URL
2. `e1127cd` fix(afk, embeds): reuse shared command_gating cooldown and execute EmbedComposer runtime tests
3. `da37ac0` Add files via upload (#197) — carries the reviewed H1/H2 fixes
   (DynamicItem-only return view, `flatten_embed_shape`, the footer
   validation chain, `minigame_engine._web_url`). The commit subject names
   the wrong PR (#197) and gives no description; it is left as-is because
   history is not to be rewritten, but reviewers should diff `e1127cd..da37ac0`
   rather than rely on the subject.

## AFK changes (verified against `da37ac0` source)

- Return button is a single `discord.ui.DynamicItem`
  (`AFKMentionsDynamicButton`, `cogs/afk.py:363`). `build_return_view`
  (`cogs/afk.py:423`) sends only that DynamicItem, and
  `register_persistent_views` (`cogs/afk.py:449`) registers it once via
  `add_dynamic_items`. There is no remaining per-session
  `add_view(AFKMentionsView)` registration.
- With discord.py 2.7.1 `ViewStore`, a DynamicItem-only view registers no
  per-message entry, so one click dispatches to exactly one handler (H1).
- Cooldown: `cogs/afk.py:618` reuses
  `utils/command_gating.py:498` `check_command_cooldown`. The already-AFK
  early return (`cogs/afk.py:564`) runs before the cooldown gate, so the
  cooldown applies only to new AFK sessions.
- Mention dedup: `register_mention` uses `INSERT OR IGNORE`; new-insert
  alerts are controlled by `new_only` for both message edits
  (`on_message_edit`, `cogs/afk.py:895`) and concurrent edits.
- Member leave: `on_raw_member_remove` (`cogs/afk.py:884`) clears active AFK
  state for that guild, including uncached-member cases, while retaining
  ended-session history and mention snapshots for the historical button.
- Historical sessions: legacy `afk_state` / `afk_mentions` rows self-heal;
  old return buttons keep working with no TTL added.

## Embed Builder / Footer Icon changes

Shared rule: `utils/embed_schema.py:252` `_check_footer` and
`:293` `footer_error`; `:273` `flatten_embed_shape` converts Discord/API
object shapes (`footer`, `author`, `image`, `thumbnail` objects) to the flat
composer shape. Integer colors (0..0xFFFFFF) are accepted by
`cogs/embedbuilder.py:38` `parse_color`, and `build_embed`
(`cogs/embedbuilder.py:60`) flattens before constructing the embed.

Footer-icon validation is enforced at each layer:

- Client: `dashboard/static/js/embed-composer.js:52` `footerError` /
  `:61` `footerErrorForEmbeds`; footer text is required when an icon is set
  and the icon must be http(s) or `attachment://`. Wired into send and
  save-template in `dashboard/templates/manage/embedbuilder.html:2592,2704`
  and into minigame client validation in
  `dashboard/templates/systems/minigame_builder.html:653`.
  `embedFromApi` (`embed-composer.js:887`) now extracts `footer.icon_url`
  (`:899`) instead of stringifying the footer object.
- Dashboard API send: `dashboard/api/embedbuilder.py:88` `_footer_errors`,
  enforced at `:323` before any Discord call.
- Dashboard API template save: `:1051` `_footer_errors(embeds, None)`
  (attachment existence check skipped when saving without files).
- `/embed_send`: `cogs/embedbuilder.py:105` `_template_footer_error`,
  enforced at `:205`. This guard applies to sending stored templates;
  `embed_create` is unguarded by design.
- Minigames: `dashboard/api/minigames.py:54` `_validate_embed` calls
  `footer_error` (`:85`); `utils/minigame_engine.py:155` `_web_url` accepts
  only http(s) footer icons and `:243` flattens the snapshot embed shape.

## Test evidence — read this section carefully

Two different sources of test results are recorded here and must not be
conflated.

### A. Independently executed during the read-only final review

These were reproduced by the reviewer on the extracted `da37ac0` tree with
real discord.py 2.7.1 (not mocks) and are the authoritative counts for
`da37ac0`:

| Check | Result |
|---|---|
| `scripts/test_afk.py` (real 2.7.1 `ViewStore`; PR code, PR tree) | 207/207 passed |
| `tests/test_embed_footer_paths.py` (real `dashboard.app` + cogs) | 9/9 passed |
| `scripts/test_embed_footer_icon.js` (Node, vm sandbox) | 8/8 passed |
| `py_compile` on all changed `.py` files | clean |
| `node --check` on changed `.js` files | clean |
| `git diff --check` (production files) | clean |

The AFK H1 test instantiates a real `ViewStore`, mirrors the send path, and
counts started handler tasks, which is what makes the one-handler-per-click
claim evidence rather than assertion.

### B. Implementation-agent reports (provenance only)

Earlier counts reported by the implementation agent at intermediate heads —
for example 198/198 for `scripts/test_afk.py` and 5/5 for
`scripts/test_embed_footer_icon.js` in the original PR description at
`e1127cd` — are superseded by the independently reproduced counts in (A) for
`da37ac0`. They are kept here only so old references remain traceable.

The implementation agent also reported baseline failures that are identical
on `main` and were not introduced by this PR:

- 7 pytest tests in 4 files (as reported);
- `scripts/test_afk_dashboard.py` (pre-existing AST `DictComp` failure);
- `tests/test_slash_command_default_permissions.py` (pre-existing);
- `scripts/test_command_shared_editor.js` and
  `scripts/test_moderation_smooth_navigation.js` (pre-existing).

These baseline items are implementation-reported; the independent review in
(A) did not re-run the full repository baseline suite.

## Known limitations and deferred findings (preserved)

Functional / product limitations, unchanged by the cleanup commit:

- Edits of uncached messages: there is no "before" state to detect newly
  added mentions.
- Departures while the bot is offline: clearing stale AFK state would need
  startup reconciliation.
- Re-adding a mention on the same message in a later session: would need a
  change to the `UNIQUE` dedup key (database schema) — deliberately not done.
- Leading spaces before an AFK reason are stripped by discord.py parsing;
  changing that alters parsing. Product decision, left as-is.
- A failed AFK DM leaves the original command message in place (deleting it
  would remove the reason text with no explanation delivered). Kept as-is.
- No live-Discord or real-browser test has been run; the new send/save/
  minigame toasts are covered by syntax and logic tests only.
- URL validation follows the repository's lenient rule, so some malformed
  URLs (e.g. a space in the host) can still pass client/API checks.
- Stored templates whose footer has an icon but no text are now refused at
  send time until edited.
- The legacy `/api/save-embed-template` route is not footer-validated;
  `/embed_send` validates its rows when sending.
- `attachment://` references other than footer icons in saved templates
  still cannot resolve inside `/embed_send`.

Code-quality note (pre-existing, low severity, not introduced by this PR):

- `utils/minigame_engine.py:266,271,276,286` catch
  `discord.InvalidArgument`, which does not exist in discord.py 2.x (only
  `discord.errors.InvalidData`). Those `except` clauses are therefore dead
  code. They are currently harmless because the guarded calls now receive
  flattening-validated http(s) values, but they should be removed or
  corrected in separate follow-up work. This cleanup commit does not touch
  production code.

## Cleanup commit scope

The commit that rewrites this report:

- deletes `patch/0001-fix-afk-embeds-single-handler-AFK-return-button-foot.patch`;
- rewrites `VERIFICATION_REPORT.md` (this file);
- changes no production source files and no test files;
- does not amend, rebase, or rewrite existing history (the `da37ac0` commit
  is retained as-is).

## Status

Packaging/documentation cleanup only. This report does not declare the PR
approved or merge-ready; Akuroi performs the final review.
