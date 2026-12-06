# Group-first Command Manager — implementation and verification

Reviewed base: `d8402387c68dc70101b0ff5581d0e476ea65b8a3` (also remote main when implementation started and before submission).

## User flow

The existing `/commands` page starts with Restricted Roles / Command groups. Expand a group, edit its roles once, preview counts (affected, matching, preserved exceptions, locked), then apply. Select multiple commands to customize or return to their group. A group can also return to existing safe defaults. Individual exceptions are never implicitly converted because their role lists happen to match.

Source and synchronization are separate: Inherited / Custom Exception / Safe Default vs confirmed, pending, failed, authorization required, conflict or unconfirmed. System-locked commands cannot be selected. Required native permissions and command caveats remain visible. This does not reduce Discord registration or the Administrator picker.

Command behavior settings remain in the same page, using one inert editor template mounted on demand. Aliases, blocked roles, channels, cooldowns and save-readiness protections remain supported. There are no per-command hidden editor instances in the initial DOM. The controller mounts on direct load and HTMX navigation, and rejects detached-root, older-revision and previous-guild responses.

## Persistence and enforcement

Priority: **system rules -> explicit command exception -> group policy -> existing safe default**.

- `command_access_policies` remains the bot's applied local access source. The bot never authorizes against a pending group intention. Callback checks, ownership checks, disabled commands, deny lists, channels and cooldowns still apply. No permission-decision cache was introduced.
- `guild_settings_kv`, key `command_access.groups.v1`, contains versioned group intentions, exact applied-row provenance and one resumable operation per guild. Existing policy rows without exact matching provenance are explicit exceptions. A changed row invalidates its inherited marker rather than becoming eligible for silent replacement.
- The journal contains the initiating actor, command identity, local and remote preview baselines, intended policy, unique save marker, per-item outcome and retry time. No OAuth token is stored there. Only the initiating authenticated user can apply/resume/cancel that operation; authorization is rechecked on writes. Cancel does not roll back already applied items or mislabel an incomplete group as synchronized.
- `command_toggles` retains existing behavior restrictions. New group access does not write legacy role allowlists. Existing endpoints retain their superseded-allowlist guards.
- Returning to an unconfigured group's safe default verifies clearing command-specific Discord overrides and deletes the local individual policy using a baseline check. It does not invent an equivalent administrator policy. Application-wide Integrations settings still exist independently.

No schema/table changes or data reset/migration were implemented. KV data is created only when the feature is used (and the bot publishes its runtime manifest).

## Runtime catalog

`utils/command_catalog.py` contains functional labels, not command registration. The bot publishes a manifest from its actual slash tree after successful synchronization. Developer extension reload invalidates the manifest before tree mutation and requires a subsequent successful synchronization; a changed on-disk source revision requires a full bot restart first. Prefix commands and context menus are not slash members; groups are not automatically treated as audited standalone commands even if their name collides.

The dashboard intersects the bot snapshot, Discord's registered command identities and the audited eligibility matrix. An absent/dead-process/source-mismatched snapshot or an unknown classification locks access writes, including the individual compatibility endpoint. New known commands pick up the group's desired policy and show pending synchronization until an authorized user applies it; the bot does not retain a user token to grant access autonomously.

The behavior library reuses functional labels, removes retired `daily`/`shop` entries, includes `dev_leave_guild`, `level_reconcile`, `xp_rollback`, and keeps AFK in a separate prefix section. Its labels are not used as proof of live slash registration.

## Applying and resuming

Each bounded request processes at most one command, using the existing OAuth/live-authority/role-hierarchy/conflict/confirmation/verification/compensation path. It is not the disabled Discord batch endpoint and not a browser loop over individual editors.

- Normalize live overrides and skip PUT when they already match. Local provenance can still need reconciliation.
- One-second minimum step pacing; honor upstream `retry_after`, including preflight rate limits. Failures stop automatic client continuation; retries are explicit and bounded by the step rate limit.
- A 401/step-up requirement stops remaining pending items until reauthorization. A 403 is not blindly retried.
- An interrupted applying item is reread from both SQLite and Discord. The original local baseline or that item's uniquely stamped committed result can be reconciled. A third remote state or newer local row becomes a conflict, not an overwrite.
- Previously confirmed items are rechecked against the fresh snapshot while a batch is resumed. A newer individual edit cannot leave the batch falsely reporting complete success.
- User/channel replacement confirmation is scoped to a live override fingerprint and checked again inside the shared apply primitive.
- Ambiguous SQLite commits are reread before compensation. A newer local row suppresses stale rollback; compensation also refuses to replace a third-party Discord state that no longer matches the intended write.

SQLite reservations (`command_access.writer.v1` plus command-scoped keys) serialize group steps against individual saves across Dashboard processes. Unrelated individual commands can still proceed concurrently. Transactions are short; no database write lock spans HTTP. Commits compare the baseline row atomically. KV state uses monotonic revisions. A live process's reservation is never stolen merely because a timer elapsed. Dead-process recovery waits at least 60 seconds and the journal forces reconciliation before resend.

## File map

- `dashboard/app.py`: shared apply primitive, individual reservation, conditional local writes, native-default restoration, stronger compensation check, corrected behavior labels.
- `dashboard/utils/command_access_service.py`: KV state, SQLite coordination, preview, provenance, completed/uncertain-result reconciliation.
- `dashboard/utils/command_access_routes.py`: authenticated group read/preview/one-step apply/retry/cancel endpoints.
- `utils/command_catalog.py`, `main.py`: live-tree manifest and shared functional labels; no command registration changes.
- `utils/command_gating.py`: unknown default cannot be widened by a saved policy; existing applied-row authorization remains unchanged.
- `dashboard/templates/manage/commands.html`: group-first management and single lazy behavior editor, scoped settings cache and stale-response guards.
- `dashboard/static/js/command-groups.js`: group UX, explicit preview/apply/progress, role request coalescing, context/revision guards and HTMX mount.
- `dashboard/static/js/nero-select.js`: guild-scoped picker caches and shared active-page role loading.
- `dashboard/templates/base.html`: loads the group controller once so HTMX fragments do not race asynchronous external script loading.
- `tests/test_command_groups.py`, `tests/test_command_groups_ui.js`, `tests/test_command_shared_editor.js`: integration, multiprocess, crash and real DOM coverage.
- Existing command access/UI/startup tests: live-manifest fixture, stateful compensation mock, shared-editor and request-coalescing expectations. No authorization assertions were removed.

No stale root duplicates, production requirements, database schema, cog callbacks or command names were edited.

## Executed validation

Dependencies were installed only in `/tmp/nero-command-env` and `/tmp/nero-command-js`. Test DBs and fake Discord credentials are isolated from production. All command-permission HTTP writes in the suites are mocked.

Commands below were executed against the implementation worktree based on the reviewed SHA; results are not attributed to the clean base commit. They were also rerun on the final committed implementation before submission.

| Command (Python prefix `/tmp/nero-command-env/bin/python`) | Actual result |
|---|---|
| `tests/test_command_access_engine.py` | exit 0; 62 tests, OK |
| `NODE_PATH=/tmp/nero-command-js/node_modules python tests/test_command_groups.py` | exit 0; 23 tests, OK, including the real rendered-page DOM/HTMX harness; no skips |
| `-m pytest tests/test_command_access_manager_ui.py tests/test_slash_command_default_permissions.py tests/test_startup_command_sync.py -q` | exit 0; 57 passed |
| `scripts/test_phase1_runtime.py` | exit 0; 7 tests, OK |
| `scripts/test_guild_install_only.py` | exit 0; 63 tests, OK |
| `NODE_PATH=/tmp/nero-command-js/node_modules node tests/test_command_groups_ui.js` | exit 0; multiselect, roles reuse, revision/guild races, partial-result assertions passed |
| `node --check` on both changed/new standalone JS files; `git diff --check` | exit 0 |

Coverage includes inheritance, individual/multi exceptions, reset with/without group policy, old rows preserved, locked/unknown commands, no-op PUT suppression, 429/401/403/timeout, fingerprint confirmation, interruption before/after SQLite commit, newer local/remote edits, revalidation of previous successes, two-process exclusion through the actual individual/group routes, and retained callback/install/role/channel/cooldown behavior.

### Existing unrelated failures, reproduced on the base

A separate `/tmp/nero-reviewed-baseline` was extracted using `git archive d840238...`, without switching branches or modifying this checkout. The following give the same failures there and in the implementation; none was hidden or weakened:

- `python scripts/test_phase2_backend.py`: exit 1; 39 tests, 15 failures and 1 error, in existing shop/prestige entitlement and mutation assertions. Its additional command-gating cases pass. The same full failure set reproduces on the reviewed base.
- `JSDOM_PATH=/tmp/nero-command-js/node_modules node tools/alias_probes/p13_picker_render.js`: exit 1, two pre-existing expectations of a speech-bubble icon vs the current hash fallback. The same two fail on the base.
- `JSDOM_PATH=/tmp/nero-command-js/node_modules/jsdom node tools/alias_probes/p11_dashboard_htmx.js`: exit 2, existing raw-Jinja script-extraction SyntaxError, also on the base. The new test executes the real rendered HTML instead and covers direct/HTMX mounting, alias initialization, editor replacement and request reuse.

### Measured dashboard size

Same corrected workload (96 slash library rows plus AFK), baseline template from the reviewed commit vs the new template, same Flask context, uncompressed HTML:

| Metric | Baseline template | New template |
|---|---:|---:|
| HTML bytes | 1,508,260 | 584,671 |
| Initial live HTML elements (excluding inert template contents) | 11,190 | 3,856 |
| Initially mounted full command editors | 97 | 0 |

Approximately **61% less HTML** and **66% fewer initial elements**. One editor is mounted when requested. The rendered-page harness also verifies opening kick/give/kick performs one policy read, one shared role read, and one settings read per distinct command while the display cache is fresh. External JS bytes are not included in the HTML comparison.

These are structural/local measurements, not browser layout/paint p50/p95 or production bot latency. No such timings are invented.

## Operational boundaries / live verification still required

- Current deployment topology is Linux Bot and Dashboard processes sharing SQLite, files and `/proc`. The PID-birth/source manifest and recovery checks intentionally fail closed outside that topology; multi-host deployment is not claimed.
- The bot must publish a matching manifest before access writes are enabled. No live sync/deploy was performed here.
- A group change is not atomic across Discord and SQLite or across all commands. Partial and uncertain states are intentionally visible. The persisted desired group policy can differ from individual applied rows until successful completion.
- Discord offers no conditional permission PUT. Local writers are coordinated and third-state changes are detected on reads, but an external Integrations edit racing strictly between the final read and PUT cannot be made transactional. Refresh detects drift; this must be tested with the real client.
- Application-wide overrides, Administrator behavior, real OAuth expiry, Discord 429 headers and real client permission propagation require a controlled live acceptance test. No live command-permission writes, production DB changes, merge or deployment were performed.
- Pending inherited commands require a valid initiating user's authorization to synchronize. Operation journals do not contain durable credentials and are not autonomous background workers.


## Independent review follow-up

The independent review reproduced and repaired two required fixes on the same PR:

- Dashboard owner credentials alone no longer permit access-policy reads or group preview/apply/resume/cancel after Discord membership or management authority is revoked. These routes perform fresh member/role authority checks before reading or mutating group state. The existing per-command apply additionally retains its command-usability, hierarchy and override-resource checks. No authorization cache was added.
- Reload and sync share the same lock. Both invalidate the previous manifest before mutation/sync; failed sync leaves it unavailable. Reload never publishes an unsynchronized tree. The source revision captured before cog loading must still match disk at publication, preventing a partially reloaded tree from claiming a newer whole-source revision. Changed source requires restart then sync.

Regression evidence: revoked membership/authority and source relabeling failed on the previous implementation. New tests cover denied reads/preview/resume/cancel with unchanged SQLite state and no PUT, source mismatch invalidation, forced-sync failure invalidation, and invalidation before reload without premature publication. Startup orchestration mocks isolate manifest I/O; the group integration suite exercises real SQLite invalidation.

These follow-up changes add no schema or migration and perform no production/Discord writes. Original validation counts above describe the pre-review implementation; the final review report records the rerun counts after these fixes. GitHub checks and Actions must be reported separately from these local suites.
