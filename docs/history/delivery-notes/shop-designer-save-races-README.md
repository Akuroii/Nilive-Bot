# Shop Designer — save race fixes

- Base: `main` @ `84a4dec8e10671c557b8e5e965056554281e6f30`
- Branch: `fix/shop-designer-save-races` @ `f15109b2c2bfeffee57a394755e812aa9f8eee4a` (local, not pushed)

## Fixes (reimplemented from ideas in `shop-designer-fixes.zip`, not copied)

1. **Duplicate Design on create.** A new design's auto-save (or the Save button) sent a second
   create POST while the first create was still pending (no id yet) → two `shop_designs` rows.
   Now no save is sent while a create is pending; the create's reply re-checks dirty state and
   auto-saves newer edits onto the created id.
2. **Late save reply overwrote another Design.** A save of design A answering after design B was
   loaded rebound the editor to A's id while showing B; the next auto-save then wrote B's content
   into A (data loss). Now a reply from an older editor generation only updates the saved list.

## Changed files

- `dashboard/static/js/shop-designer.js` — fix
- `scripts/test_shop_designer_persistence.js` — 18 new race checks (`saveRaceChecks`); harness
  tags `ctx.fetch` calls (`via: 'fetch'`) so server-side POSTs are counted once

## Apply

Copy files over the repo at the same paths. Static JS only: no backend, schema, dependency,
command or permission change. Hard-refresh the dashboard after deploy.

## Verification

- New race checks: 12 of 18 FAILED on unmodified main (both bugs reproduced); all pass with fix.
- All 13 `scripts/test_shop_designer_*.js` suites pass (persistence 100/100).
- Python: `test_shop_designer_draft_cycle`, `test_shop_designs_api`, `test_shop_design_readiness`,
  `test_shop_select_menu_persistence`, `test_shop_publisher_api` pass.
- Not run: `test_shop_publications.py` (needs bot env config; backend-only, untouched).
- Not verified in a real browser.
