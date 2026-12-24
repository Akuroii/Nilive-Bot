# Repository cleanup manifest (branch `cleanup/repo-dead-code`)

Every path below is recoverable from git history (`git log --all -- <path>`). Evidence standard: a file was removed only if (a) nothing imports/loads it, (b) it is byte-identical to, or a proven older snapshot of, a live canonical file, or it is a generated/delivery artifact, and (c) the full test suite matches the pre-cleanup baseline.

Runtime entry points (verified): `start.sh` -> `main.py` (loads `cogs.*` by string) and `dashboard/app.py` (Flask `dashboard/templates` + `dashboard/static`). Root-level `.py` copies were never importable by bare name.


## A. Tracked junk / upload leftovers (11)

| Path | Reason |
|---|---|
| `__init__ (1).py` | empty upload-duplicate of `__init__.py` |
| `__pycache__/database.cpython-312.pyc` | tracked bytecode (already in .gitignore) |
| `__pycache__/main.cpython-312.pyc` | tracked bytecode (already in .gitignore) |
| `dashboard/__pycache__/app.cpython-312.pyc` | tracked bytecode (already in .gitignore) |
| `download` | stray 36-byte copy of `.gitignore` text |
| `image-Photoroom (17).png` | unreferenced image |
| `leveling (1).py` | exact older snapshot of `dashboard/api/leveling.py` |
| `mailbox_asset.png` | byte-identical to `assets/rank_card/mailbox.png`; unreferenced |
| `rank.png` | sample output; code only uses "rank.png" as an attachment filename |
| `shoppublisher.html` | stale copy of legacy Shop Publisher page removed in the D1 decision (test asserts removal) |
| `varsity_regular.ttf` | unreferenced font (no code/template/CSS reference) |

## B. Byte-identical duplicates of canonical files (48)

| Path | Reason |
|---|---|
| `403.html` | byte-identical to `dashboard/templates/errors/403.html` |
| `404.html` | byte-identical to `dashboard/templates/errors/404.html` |
| `500.html` | byte-identical to `dashboard/templates/errors/500.html` |
| `actionbar.js` | byte-identical to `dashboard/static/js/embed/views/actionbar.js` |
| `asset-store.js` | byte-identical to `dashboard/static/js/embed/asset-store.js` |
| `assets.js` | byte-identical to `dashboard/static/js/embed/assets.js` |
| `avatar_ring.png` | byte-identical to `assets/rank_card/avatar_ring.png` |
| `discord-markdown.js` | byte-identical to `dashboard/static/js/embed/discord-markdown.js` |
| `drafts.js` | byte-identical to `dashboard/static/js/embed/drafts.js` |
| `inspector.js` | byte-identical to `dashboard/static/js/embed/views/inspector.js` |
| `mailbox.png` | byte-identical to `assets/rank_card/mailbox.png` |
| `mailbox_frame.svg` | byte-identical to `utils/assets/rank_card/mailbox_frame.svg` |
| `mailbox_wordmark.png` | byte-identical to `utils/assets/rank_card/mailbox_wordmark.png` |
| `message-builder-page.js` | byte-identical to `dashboard/static/js/embed/message-builder-page.js` |
| `message-builder.css` | byte-identical to `dashboard/static/css/message-builder.css` |
| `message_builder.html` | byte-identical to `dashboard/templates/manage/message_builder.html` |
| `model.js` | byte-identical to `dashboard/static/js/embed/model.js` |
| `nav-lifecycle.js` | byte-identical to `dashboard/static/js/nav-lifecycle.js` |
| `nero-alias-input.js` | byte-identical to `dashboard/static/js/nero-alias-input.js` |
| `nero_icon.png` | byte-identical to `utils/assets/rank_card/nero_icon.png` |
| `p0_env.py` | byte-identical to `tools/alias_probes/p0_env.py` |
| `p11_dashboard_htmx.js` | byte-identical to `tools/alias_probes/p11_dashboard_htmx.js` |
| `p13_picker_render.js` | byte-identical to `tools/alias_probes/p13_picker_render.js` |
| `p9_chips_dom.js` | byte-identical to `tools/alias_probes/p9_chips_dom.js` |
| `prestige_crystal_active.png` | byte-identical to `assets/rank_card/prestige_crystal_active.png` |
| `prestige_crystal_inactive.png` | byte-identical to `assets/rank_card/prestige_crystal_inactive.png` |
| `preview.js` | byte-identical to `dashboard/static/js/embed/preview.js` |
| `rail.js` | byte-identical to `dashboard/static/js/embed/views/rail.js` |
| `run_all.sh` | byte-identical to `tools/alias_probes/run_all.sh` |
| `run_js_tests.sh` | byte-identical to `scripts/run_js_tests.sh` |
| `sparkle_emoji.png` | byte-identical to `utils/assets/rank_card/sparkle_emoji.png` |
| `stat_icon_games.png` | byte-identical to `assets/rank_card/stat_icon_games.png` |
| `stat_icon_messages.png` | byte-identical to `assets/rank_card/stat_icon_messages.png` |
| `stat_icon_voice.png` | byte-identical to `assets/rank_card/stat_icon_voice.png` |
| `statusbar.js` | byte-identical to `dashboard/static/js/embed/views/statusbar.js` |
| `store.js` | byte-identical to `dashboard/static/js/embed/store.js` |
| `test_currency_icon.js` | byte-identical to `scripts/test_currency_icon.js` |
| `test_embed_attachments.js` | byte-identical to `scripts/test_embed_attachments.js` |
| `test_embed_composer.js` | byte-identical to `scripts/test_embed_composer.js` |
| `test_message_builder_layout.js` | byte-identical to `scripts/test_message_builder_layout.js` |
| `test_phase1_runtime.py` | byte-identical to `scripts/test_phase1_runtime.py` |
| `user_identity.html` | byte-identical to `dashboard/templates/macros/user_identity.html` |
| `utils/assets/rank_card/mailbox_frame.svg` | byte-identical to `assets/rank_card/mailbox_frame.svg`; never read (renderer uses repo-root `assets/`) |
| `utils/assets/rank_card/mailbox_wordmark.png` | byte-identical to `assets/rank_card/mailbox_wordmark.png`; never read (renderer uses repo-root `assets/`) |
| `utils/assets/rank_card/nero_icon.png` | byte-identical to `assets/rank_card/nero_icon.png`; never read (renderer uses repo-root `assets/`) |
| `utils/assets/rank_card/sparkle_emoji.png` | byte-identical to `assets/rank_card/sparkle_emoji.png`; never read (renderer uses repo-root `assets/`) |
| `validate.js` | byte-identical to `dashboard/static/js/embed/validate.js` |
| `xp_potion.png` | byte-identical to `assets/rank_card/xp_potion.png` |

## C. Obsolete older copies of live files (110)

| Path | Reason |
|---|---|
| `access.html` | exact older snapshot of `dashboard/templates/config/access.html` (blob found in its git history); live copy is newer |
| `activity_engine.py` | exact older snapshot of `cogs/activity_engine.py` (blob found in its git history); live copy is newer |
| `announcements.html` | exact older snapshot of `dashboard/templates/config/announcements.html` (blob found in its git history); live copy is newer |
| `app.py` | older version of `dashboard/app.py`; post-copy edits all present in live copy |
| `auditlog.html` | exact older snapshot of `dashboard/templates/general/auditlog.html` (blob found in its git history); live copy is newer |
| `auth.py` | exact older snapshot of `dashboard/auth.py` (blob found in its git history); live copy is newer |
| `backups.html` | exact older snapshot of `dashboard/templates/general/backups.html` (blob found in its git history); live copy is newer |
| `base.html` | exact older snapshot of `dashboard/templates/base.html` (blob found in its git history); live copy is newer |
| `boost.html` | exact older snapshot of `dashboard/templates/config/boost.html` (blob found in its git history); live copy is newer |
| `boost.py` | exact older snapshot of `cogs/boost.py` (blob found in its git history); live copy is newer |
| `bot_profile.py` | exact older snapshot of `utils/bot_profile.py` (blob found in its git history); live copy is newer |
| `botprofile.html` | exact older snapshot of `dashboard/templates/config/botprofile.html` (blob found in its git history); live copy is newer |
| `commands.html` | exact older snapshot of `dashboard/templates/manage/commands.html` (blob found in its git history); live copy is newer |
| `core.py` | exact older snapshot of `dashboard/api/core.py` (blob found in its git history); live copy is newer |
| `creator.html` | exact older snapshot of `dashboard/templates/config/creator.html` (blob found in its git history); live copy is newer |
| `creator.py` | exact older snapshot of `dashboard/api/creator.py` (blob found in its git history); live copy is newer |
| `customcommands.html` | exact older snapshot of `dashboard/templates/manage/customcommands.html` (blob found in its git history); live copy is newer |
| `daily_engine.py` | exact older snapshot of `utils/daily_engine.py` (blob found in its git history); live copy is newer |
| `dashboard.js` | exact older snapshot of `dashboard/static/js/dashboard.js` (blob found in its git history); live copy is newer |
| `dom_stub.js` | exact older snapshot of `scripts/support/dom_stub.js` (blob found in its git history); live copy is newer |
| `economy.html` | exact older snapshot of `dashboard/templates/systems/economy.html` (blob found in its git history); live copy is newer |
| `economy_safe.py` | exact older snapshot of `utils/economy_safe.py` (blob found in its git history); live copy is newer |
| `economy_shop.py` | exact older snapshot of `dashboard/api/economy_shop.py` (blob found in its git history); live copy is newer |
| `embed-composer.css` | exact older snapshot of `dashboard/static/css/embed-composer.css` (blob found in its git history); live copy is newer |
| `embed-composer.js` | exact older snapshot of `dashboard/static/js/embed-composer.js` (blob found in its git history); live copy is newer |
| `embedbuilder.html` | exact older snapshot of `dashboard/templates/manage/embedbuilder.html` (blob found in its git history); live copy is newer |
| `equip_engine.py` | exact older snapshot of `utils/equip_engine.py` (blob found in its git history); live copy is newer |
| `events.html` | exact older snapshot of `dashboard/templates/systems/events.html` (blob found in its git history); live copy is newer |
| `events.py` | exact older snapshot of `cogs/events.py` (blob found in its git history); live copy is newer |
| `general.html` | exact older snapshot of `dashboard/templates/config/general.html` (blob found in its git history); live copy is newer |
| `health.html` | exact older snapshot of `dashboard/templates/general/health.html` (blob found in its git history); live copy is newer |
| `inventory.html` | exact older snapshot of `dashboard/templates/systems/inventory.html` (blob found in its git history); live copy is newer |
| `inventory.py` | older version of `utils/inventory.py`; post-copy edits all present in live copy |
| `ledger.html` | exact older snapshot of `dashboard/templates/systems/ledger.html` (blob found in its git history); live copy is newer |
| `ledger.py` | exact older snapshot of `utils/ledger.py` (blob found in its git history); live copy is newer |
| `level_claims.py` | exact older snapshot of `utils/level_claims.py` (blob found in its git history); live copy is newer |
| `leveling.html` | exact older snapshot of `dashboard/templates/systems/leveling.html` (blob found in its git history); live copy is newer |
| `leveling.py` | exact older snapshot of `cogs/leveling.py` (blob found in its git history); live copy is newer |
| `login.html` | exact older snapshot of `dashboard/templates/login.html` (blob found in its git history); live copy is newer |
| `main.css` | exact older snapshot of `dashboard/static/css/main.css` (blob found in its git history); live copy is newer |
| `member_profile.html` | exact older snapshot of `dashboard/templates/general/member_profile.html` (blob found in its git history); live copy is newer |
| `members.html` | exact older snapshot of `dashboard/templates/general/members.html` (blob found in its git history); live copy is newer |
| `minigame_builder.html` | exact older snapshot of `dashboard/templates/systems/minigame_builder.html` (blob found in its git history); live copy is newer |
| `minigame_engine.py` | exact older snapshot of `utils/minigame_engine.py` (blob found in its git history); live copy is newer |
| `minigame_store.py` | exact older snapshot of `utils/minigame_store.py` (blob found in its git history); live copy is newer |
| `minigames.html` | exact older snapshot of `dashboard/templates/systems/minigames.html` (blob found in its git history); live copy is newer |
| `misc.py` | exact older snapshot of `dashboard/api/misc.py` (blob found in its git history); live copy is newer |
| `mission_engine.py` | exact older snapshot of `utils/mission_engine.py` (blob found in its git history); live copy is newer |
| `missions.html` | exact older snapshot of `dashboard/templates/systems/missions.html` (blob found in its git history); live copy is newer |
| `moderation.html` | exact older snapshot of `dashboard/templates/manage/moderation.html` (blob found in its git history); live copy is newer |
| `mvp.html` | exact older snapshot of `dashboard/templates/systems/mvp.html` (blob found in its git history); live copy is newer |
| `mvp.py` | exact older snapshot of `cogs/mvp.py` (blob found in its git history); live copy is newer |
| `nero-select.js` | exact older snapshot of `dashboard/static/js/nero-select.js` (blob found in its git history); live copy is newer |
| `overview.html` | exact older snapshot of `dashboard/templates/general/overview.html` (blob found in its git history); live copy is newer |
| `permissions.py` | exact older snapshot of `dashboard/permissions.py` (blob found in its git history); live copy is newer |
| `potion_engine.py` | exact older snapshot of `utils/potion_engine.py` (blob found in its git history); live copy is newer |
| `prestige.py` | exact older snapshot of `utils/prestige.py` (blob found in its git history); live copy is newer |
| `preview_minigames_dashboard.py` | exact older snapshot of `scripts/preview_minigames_dashboard.py` (blob found in its git history); live copy is newer |
| `rank_card_data.py` | older version of `utils/rank_card_data.py`; post-copy edits all present in live copy |
| `reactionroles.html` | exact older snapshot of `dashboard/templates/manage/reactionroles.html` (blob found in its git history); live copy is newer |
| `reactionroles.py` | exact older snapshot of `cogs/reactionroles.py` (blob found in its git history); live copy is newer |
| `reports.html` | exact older snapshot of `dashboard/templates/general/reports.html` (blob found in its git history); live copy is newer |
| `reward_engine.py` | exact older snapshot of `utils/reward_engine.py` (blob found in its git history); live copy is newer |
| `scheduler.py` | exact older snapshot of `cogs/scheduler.py` (blob found in its git history); live copy is newer |
| `server_select.html` | exact older snapshot of `dashboard/templates/server_select.html` (blob found in its git history); live copy is newer |
| `shop-designer.css` | exact older snapshot of `dashboard/static/css/shop-designer.css` (blob found in its git history); live copy is newer |
| `shop-designer.js` | exact older snapshot of `dashboard/static/js/shop-designer.js` (blob found in its git history); live copy is newer |
| `shop-publications.js` | exact older snapshot of `dashboard/static/js/shop-publications.js` (blob found in its git history); live copy is newer |
| `shop-publisher.css` | exact older snapshot of `dashboard/static/css/shop-publisher.css` (blob found in its git history); live copy is newer |
| `shop-publisher.js` | exact older snapshot of `dashboard/static/js/shop-publisher.js` (blob found in its git history); live copy is newer |
| `shop.html` | exact older snapshot of `dashboard/templates/systems/shop.html` (blob found in its git history); live copy is newer |
| `shop.py` | exact older snapshot of `cogs/shop.py` (blob found in its git history); live copy is newer |
| `shop_designs.py` | exact older snapshot of `dashboard/api/shop_designs.py` (blob found in its git history); live copy is newer |
| `shop_publication.py` | exact older snapshot of `utils/shop_publication.py` (blob found in its git history); live copy is newer |
| `shop_publications.py` | exact older snapshot of `dashboard/api/shop_publications.py` (blob found in its git history); live copy is newer |
| `shop_publisher.py` | exact older snapshot of `dashboard/api/shop_publisher.py` (blob found in its git history); live copy is newer |
| `shop_validation.py` | exact older snapshot of `utils/shop_validation.py` (blob found in its git history); live copy is newer |
| `shopdesigner.html` | exact older snapshot of `dashboard/templates/manage/shopdesigner.html` (blob found in its git history); live copy is newer |
| `tagmissions.html` | exact older snapshot of `dashboard/templates/systems/tagmissions.html` (blob found in its git history); live copy is newer |
| `tagmissions.py` | exact older snapshot of `cogs/tagmissions.py` (blob found in its git history); live copy is newer |
| `tagpartners.html` | exact older snapshot of `dashboard/templates/systems/tagpartners.html` (blob found in its git history); live copy is newer |
| `tagpartners.py` | exact older snapshot of `cogs/tagpartners.py` (blob found in its git history); live copy is newer |
| `test_booster_rewards.py` | exact older snapshot of `scripts/test_booster_rewards.py` (blob found in its git history); live copy is newer |
| `test_embedbuilder_attachment_logic.js` | exact older snapshot of `scripts/test_embedbuilder_attachment_logic.js` (blob found in its git history); live copy is newer |
| `test_phase2_backend.py` | exact older snapshot of `scripts/test_phase2_backend.py` (blob found in its git history); live copy is newer |
| `test_shop_designer_actions.js` | exact older snapshot of `scripts/test_shop_designer_actions.js` (blob found in its git history); live copy is newer |
| `test_shop_designer_catalog.js` | exact older snapshot of `scripts/test_shop_designer_catalog.js` (blob found in its git history); live copy is newer |
| `test_shop_designer_persistence.js` | exact older snapshot of `scripts/test_shop_designer_persistence.js` (blob found in its git history); live copy is newer |
| `test_shop_designer_presentation.js` | exact older snapshot of `scripts/test_shop_designer_presentation.js` (blob found in its git history); live copy is newer |
| `test_shop_designer_preview.js` | exact older snapshot of `scripts/test_shop_designer_preview.js` (blob found in its git history); live copy is newer |
| `test_shop_designs_api.py` | exact older snapshot of `scripts/test_shop_designs_api.py` (blob found in its git history); live copy is newer |
| `test_shop_publications_ui.js` | exact older snapshot of `scripts/test_shop_publications_ui.js` (blob found in its git history); live copy is newer |
| `test_shop_publisher.py` | exact older snapshot of `scripts/test_shop_publisher.py` (blob found in its git history); live copy is newer |
| `test_shop_publisher_api.py` | exact older snapshot of `scripts/test_shop_publisher_api.py` (blob found in its git history); live copy is newer |
| `test_shop_publisher_form.js` | exact older snapshot of `scripts/test_shop_publisher_form.js` (blob found in its git history); live copy is newer |
| `test_slice1_leveling_gate.py` | older version of `scripts/test_slice1_leveling_gate.py`; post-copy edits all present in live copy |
| `test_slice2_level_claims.py` | older version of `scripts/test_slice2_level_claims.py`; post-copy edits all present in live copy |
| `test_slice3_shop_claims.py` | exact older snapshot of `scripts/test_slice3_shop_claims.py` (blob found in its git history); live copy is newer |
| `test_slice4_boost_claims.py` | exact older snapshot of `scripts/test_slice4_boost_claims.py` (blob found in its git history); live copy is newer |
| `test_vi_shop_form.js` | exact older snapshot of `scripts/test_vi_shop_form.js` (blob found in its git history); live copy is newer |
| `tickets.html` | exact older snapshot of `dashboard/templates/manage/tickets.html` (blob found in its git history); live copy is newer |
| `title_engine.py` | exact older snapshot of `utils/title_engine.py` (blob found in its git history); live copy is newer |
| `trade.html` | exact older snapshot of `dashboard/templates/systems/trade.html` (blob found in its git history); live copy is newer |
| `trade_engine.py` | exact older snapshot of `utils/trade_engine.py` (blob found in its git history); live copy is newer |
| `triggers.html` | exact older snapshot of `dashboard/templates/manage/triggers.html` (blob found in its git history); live copy is newer |
| `twitch.py` | exact older snapshot of `cogs/twitch.py` (blob found in its git history); live copy is newer |
| `wallet.py` | older version of `cogs/wallet.py`; post-copy edits all present in live copy |
| `welcome.html` | exact older snapshot of `dashboard/templates/config/welcome.html` (blob found in its git history); live copy is newer |
| `welcome.py` | exact older snapshot of `cogs/welcome.py` (blob found in its git history); live copy is newer |
| `xp_calculator.py` | exact older snapshot of `utils/xp_calculator.py` (blob found in its git history); live copy is newer |

## D. Generated preview/verification images (15)

| Path | Reason |
|---|---|
| `preview_normal_prestige.png` | generated preview/verification PNG output (written by scripts; no references) |
| `preview_p3_empty.png` | generated preview/verification PNG output (written by scripts; no references) |
| `preview_p3_normal.png` | generated preview/verification PNG output (written by scripts; no references) |
| `preview_p3_populated_booster_x2.png` | generated preview/verification PNG output (written by scripts; no references) |
| `preview_p4_custom_currency.png` | generated preview/verification PNG output (written by scripts; no references) |
| `preview_p4_integration_booster.png` | generated preview/verification PNG output (written by scripts; no references) |
| `preview_p4_integration_booster_noact.png` | generated preview/verification PNG output (written by scripts; no references) |
| `preview_p4_integration_normal.png` | generated preview/verification PNG output (written by scripts; no references) |
| `preview_p4_integration_notitle.png` | generated preview/verification PNG output (written by scripts; no references) |
| `rank_preview_normal.png` | generated preview/verification PNG output (written by scripts; no references) |
| `rank_preview_prestigeVI.png` | generated preview/verification PNG output (written by scripts; no references) |
| `verify_currency_font_color_a.png` | generated preview/verification PNG output (written by scripts; no references) |
| `verify_currency_font_color_b.png` | generated preview/verification PNG output (written by scripts; no references) |
| `verify_rank_normal.png` | generated preview/verification PNG output (written by scripts; no references) |
| `verify_rank_vi.png` | generated preview/verification PNG output (written by scripts; no references) |

## E. Delivery artifacts of already-merged work (16)

| Path | Reason |
|---|---|
| `DELETED_FILES.txt` | list of an earlier deletion round; superseded by this manifest (earlier round already applied) |
| `MANIFEST.sha256` | checksums of an old bundle; stale vs HEAD |
| `README_INSTALL.txt` | install notes for an old patch bundle (applied) |
| `SHA256SUMS` | checksums of an old bundle; 19 of 20 listed hashes no longer match HEAD |
| `SHA256SUMS.txt` | checksums of an old bundle; stale vs HEAD |
| `_install/FILES.sha256` | checksums for the old designer-publication installer; stale |
| `_install/README.md` | installer notes for `designer-publication-fixes.patch` (96-100% of its added lines are in HEAD) |
| `_install/designer-publication-fixes.patch` | already integrated (added lines present in HEAD) |
| `batch1-deletions.patch` | cleanup batch 1; its 4 deletions (3 tracked `.pyc` files and `__init__ (1).py`) are performed here |
| `batch1-manifest.md` | cleanup batch 1 notes; folded into this manifest |
| `changes.patch` | already integrated (>=96% of added lines present in HEAD) |
| `install.sh` | applies the removed old patch bundle |
| `nilive-bot-cleanup-batch2-changes.zip` | cleanup batch 2 bundle; its 74 deletions were verified already applied in HEAD |
| `nilive-bot-pr106-fixes-v1.patch` | already integrated (>=96% of added lines present in HEAD) |
| `nilive-bot-session-updates.patch` | already integrated (>=96% of added lines present in HEAD) |
| `prestige_one_free.patch` | already integrated (>=96% of added lines present in HEAD) |

## F. Moved, not deleted (34)

| From | To |
|---|---|
| `Amira-Typo.ttf` | `assets/rank_card/fonts/Amira-Typo.ttf` |
| `Amiri-Bold.ttf` | `assets/rank_card/fonts/Amiri-Bold.ttf` |
| `Amiri-Regular.ttf` | `assets/rank_card/fonts/Amiri-Regular.ttf` |
| `Cinzel-Variable.ttf` | `assets/rank_card/fonts/Cinzel-Variable.ttf` |
| `FortunerHeavyPersonalUse.otf` | `assets/rank_card/fonts/FortunerHeavyPersonalUse.otf` |
| `Outfit-Variable.ttf` | `assets/rank_card/fonts/Outfit-Variable.ttf` |
| `STENCIL.TTF` | `assets/rank_card/fonts/STENCIL.TTF` |
| `Tajawal-Bold.ttf` | `assets/rank_card/fonts/Tajawal-Bold.ttf` |
| `Tajawal-Medium.ttf` | `assets/rank_card/fonts/Tajawal-Medium.ttf` |
| `Tajawal-Regular.ttf` | `assets/rank_card/fonts/Tajawal-Regular.ttf` |
| `ZillaSlab-Bold.ttf` | `assets/rank_card/fonts/ZillaSlab-Bold.ttf` |
| `BOOSTER_DASHBOARD_SECURITY_AUDIT.md` | `docs/history/BOOSTER_DASHBOARD_SECURITY_AUDIT.md` |
| `DASHBOARD_ARCHITECTURE_AUDIT.md` | `docs/history/DASHBOARD_ARCHITECTURE_AUDIT.md` |
| `HANDOFF_CREATOR_NOTIFY_SESSION2.md` | `docs/history/HANDOFF_CREATOR_NOTIFY_SESSION2.md` |
| `INVENTORY_CORRECTED_2026-10-21.md` | `docs/history/INVENTORY_CORRECTED_2026-10-21.md` |
| `LEVELING_DASHBOARD_INVESTIGATION.md` | `docs/history/LEVELING_DASHBOARD_INVESTIGATION.md` |
| `LEVELING_IMPLEMENTATION_REPORT.md` | `docs/history/LEVELING_IMPLEMENTATION_REPORT.md` |
| `PRESTIGE_BOOST_FIX_VERIFICATION.md` | `docs/history/PRESTIGE_BOOST_FIX_VERIFICATION.md` |
| `ROLE_REPLACEMENT_AUDIT.md` | `docs/history/ROLE_REPLACEMENT_AUDIT.md` |
| `SHOP_ICON_URL_AUDIT.md` | `docs/history/SHOP_ICON_URL_AUDIT.md` |
| `WALLET_HANDOFF.md` | `docs/history/WALLET_HANDOFF.md` |
| `CHANGES.md` | `docs/history/delivery-notes/CHANGES.md` |
| `CHANGE_MANIFEST.md` | `docs/history/delivery-notes/CHANGE_MANIFEST.md` |
| `CHANGE_MANIFEST.txt` | `docs/history/delivery-notes/CHANGE_MANIFEST.txt` |
| `CHANGE_REPORT.md` | `docs/history/delivery-notes/CHANGE_REPORT.md` |
| `DELIVERY_MANIFEST.txt` | `docs/history/delivery-notes/DELIVERY_MANIFEST.txt` |
| `MANIFEST.txt` | `docs/history/delivery-notes/MANIFEST.txt` |
| `README-APPLY.md` | `docs/history/delivery-notes/README-APPLY.md` |
| `SUMMARY.txt` | `docs/history/delivery-notes/SUMMARY.txt` |
| `TASK4_README.md` | `docs/history/delivery-notes/TASK4_README.md` |
| `deliverable/MANIFEST.md` | `docs/history/delivery-notes/shop-repair-MANIFEST.md` |
| `deliverable/REPORT.md` | `docs/history/delivery-notes/shop-repair-REPORT.md` |
| `economy-currency-livereload.patch` | `docs/preserved/economy-currency-livereload.patch` |
| `rank_card_renderer.py` | `docs/preserved/rank_card_renderer_threaded_snapshot.py` |


## G. Edited in the cleanup (1 file)

| Path | Change |
|---|---|
| `scripts/test_legacy_shop_entrypoints_removed.py` | removed `test_shop_publisher_route_removed_from_app_py`, which read the deleted stale root `app.py`. The identical assertion for the real `dashboard/app.py` remains in the next test. |

## H. Kept on purpose (state after the maintenance pass)

| Path | Why kept |
|---|---|
| root `phase1_support.py` | now a shim that loads `scripts/phase1_support.py` under the same name (section J). Kept because `tests/test_boost_delivery.py`, `tests/test_boost_tamper_warning.py` and the root tests put the repo root first on `sys.path`. |
| root tests with no `scripts/`/`tests/` twin: `test_boost_role_race.py`, `test_db_migration_concurrency.py`, `test_delivery_safety.py`, `test_inventory_timed_expiry.py`, `test_pr105_fixes.py`, `test_pr107_slot_races.py`, `test_role_retention.py`, `test_purchase_grant_ledger.py`, `test_free_shop_items.py`, `test_phase1_api.py`, `test_timed_ownership.py` | unique regression coverage. Note: the unguarded ones among them run nothing under `python file.py`; use pytest or `scripts/run_python_tests.py`. `test_pr105_fixes.py` imports four of the others. |
| `Discord ring.png`, `mailbox_trimmed.png` (root) | named as fallbacks in `utils/rank_card_renderer.py`. Unreachable while `assets/rank_card/` is present, but removing them leaves dangling code references. |
| `check_emoji_probe.py` (root) | standalone operator diagnostic, unreferenced but unique. |
| `__init__.py` (root) | repo-root package marker; left alone to avoid changing pytest/import behavior. |
| root docs referenced from code comments (`CURRENCY_AUDIT.md`, `ALIAS_INVESTIGATION.md`, `DEBUG_GUIDE.md`, `INVENTORY_ACTIVITY_STATUS.md`, `LEVELING_FOLLOWUP_AUDIT.md`, `MANIFEST.md`, `MINIGAMES_V2_PLAN.md`, `STATUS.md`, `XP_PACING_SIMULATION.md`, `STAGING.md`) | referenced by source or still current. |
| `REVIEW/`, `docs/`, `tools/`, `scripts/` | documentation, probes and harnesses; no dead-module evidence. |
| `python-Levenshtein` in `requirements.txt` | not imported by the project; `thefuzz` 0.22.1 depends only on `rapidfuzz`. In a clean venv built from `requirements.txt` without it: `pip check` clean, all 117 `cogs`/`utils`/`dashboard.api` modules import, `dashboard.app` loads (261 routes) and both call sites (`cogs/triggers.py`, `dashboard/app.py`) run `fuzz.partial_ratio`. **No Docker build was possible** (no Docker in the audit sandbox), so it is not removed. An earlier draft of this manifest wrongly called it a possible `thefuzz` accelerator. |
| the 11 rank-card fonts | live runtime assets, moved to `assets/rank_card/fonts/`; all 11 font names verified to resolve. |

## I. Residual items (reviewed 2026-12-24)

Base check: `origin/main` was still `bf8a274` when reviewed (cleanup branch 1 ahead, 0 behind).

| Item | Status |
|---|---|
| root `phase1_support.py` vs `scripts/phase1_support.py` | **Done** (section J). |
| root vs `scripts/test_shop_options.py` | **Done** (section J). The unique assertions were ported and proven by mutation testing. |
| test-only dependencies | **Done**: `requirements-dev.txt` and a `jsdom` devDependency. Browser (Playwright/Chromium) paths remain unvalidated. |
| generated preview PNGs | **Done**: `.gitignore` covers them. |
| `MINIGAMES_V2_PLAN.md` status | **Done** (status note added, original text kept); `docs/UNFINISHED_FEATURES.md` re-verified against the code. |
| `python-Levenshtein` removal | Requires a real Docker build. Owner decision. |
| 17 failing test files | Requires future investigation; recorded in `scripts/test_expectations.txt`. |
| tests still isolated only by the runner | Running a test file directly can still touch the default `/app/data/nero.db`. Fix per file or with a root `conftest.py`. |
| `npm test` coverage | Runs only `scripts/*.js`; needs the project venv active (some harnesses call `python3`); 2 harnesses fail on `main` and on the pre-cleanup tree. |
| root-level test files (11) | Could move to `tests/`; not needed. |
| unmerged remote branches | 186 remote branches. Recent ones overlapping this cleanup touch only root delivery-note files (upload-style PRs). Future upload PRs will recreate that root clutter. |
| `Discord ring.png`, `mailbox_trimmed.png`, `REVIEW/`, `docs/history/`, `docs/preserved/` | Intentionally preserved. |

## J. Maintenance pass (branch `maintenance/test-infra-and-docs`)

Changes relative to `cleanup/final-integration` (`3323aec`), one commit each:

| Commit | Change |
|---|---|
| `5854e9c` | root `phase1_support.py` becomes a shim over `scripts/phase1_support.py`; 19 consumers match baseline. |
| `b093661` | root `test_shop_options.py` merged into `scripts/test_shop_options.py` and removed. Mutations tried on `cogs/shop.py`: dropping `option_of_id IS NULL`, dropping `enabled = 1`, renaming the buy-button `custom_id`. Root test and merged test fail on all three; the pre-merge scripts test missed `enabled = 1`. |
| `fae3eed` | `scripts/run_python_tests.py`, `scripts/test_expectations.txt`. |
| `f92b896` | `requirements-dev.txt`, `jsdom` devDependency and `test:dom` script in `package.json`. Production `requirements.txt` and the Dockerfile are untouched. |
| `fd35842` | runner isolates tests from the production DB path and real credentials. |
| `1120e73` | `docs/TESTING.md`; `AGENTS.md` and `CLAUDE.md` rule 7 clarified (the two files stay identical). |
| `2cdcb7f` | the stale root `README.md` (a Shop Designer delivery note) moved to `docs/history/delivery-notes/shop-designer-save-races-README.md`; new factual README. |
| `9aa7be2` | `docs/UNFINISHED_FEATURES.md` re-verified against the code. |

Validation: with the runner, every test file present in both the pre-cleanup tree and this tree gives the same result. Final isolated run: 167 pass, 17 known failures, 0 new, 2 skipped (186 files). Correction to earlier reports: five root tests and 12 other unguarded files ran nothing under `python file.py`, so earlier "matches baseline" statements for them were vacuous; they were re-run under pytest and match.
