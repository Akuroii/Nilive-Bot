# Testing

Every command below was run for this document (2026-12-24, Python 3.12.3, Node 22.24.0). Production runs Python 3.11 (`Dockerfile`: `python:3.11-slim`); the suite has not been run on 3.11.

## Setup

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt        # production deps + pytest, pytest-asyncio, beautifulsoup4 (all pinned)
npm install --no-package-lock              # jsdom 31.3.0 (devDependency); needed for the DOM tests
```

`requirements-dev.txt` is never read by the Dockerfile, so production images are unaffected.

## Python tests: use the runner

```bash
python scripts/run_python_tests.py -j 4 --timeout 300     # everything
python scripts/run_python_tests.py shop emoji             # files whose path contains every word
python scripts/run_python_tests.py --list                 # style and expectation for each file
```

The exit status is 1 only for failures that are **not** listed in `scripts/test_expectations.txt`.

Why a runner instead of `python file.py` or plain `pytest`: the 186 test files come in two styles.

| Style | How to recognise it | Correct invocation |
|---|---|---|
| script | has an `if __name__ == "__main__"` guard, or runs its checks at import | `python <file>` |
| pytest | `test_*` functions or `TestCase` classes and **no** runner | `python -m pytest <file>` |

A pytest-style file run with `python <file>` executes nothing and exits 0 (17 files are affected, e.g. `test_pr105_fixes.py`, `test_boost_role_race.py`). The runner detects the style from the source and also:
- puts the repository root on `PYTHONPATH` (several files import `database`/`cogs`/`utils` without adjusting `sys.path`);
- sets throw-away `OWNER_ID`, `DEV_ID` and `SECRET_KEY` for pytest-style files (`database.py` refuses to import without `OWNER_ID`);
- **isolates every file from real data**: `database.py` defaults `DATABASE_PATH` to the production path `/app/data/nero.db`, and many tests set no path of their own. Each file gets a temp `DATABASE_PATH`/`STAGING_DATABASE_PATH`, and `NERO_ENVIRONMENT`, the backup dir and Discord/Twitch/YouTube secrets are removed from its environment. Use `--no-isolate` only if you know why.

**Do not run test files directly on a machine or container where `/app/data/nero.db` is real** (for example the Railway container). Use the runner.

Running one file by hand, if you must:

```bash
PYTHONPATH=. python scripts/test_something.py                      # script style
OWNER_ID=1 DEV_ID=2 SECRET_KEY=$(python -c "print('k'*40)") DATABASE_PATH=/tmp/t.db \
  PYTHONPATH=. python -m pytest scripts/test_shop_emoji.py         # pytest style
```

Long runs: the tool-friendly mode is resumable. `--results out.txt --budget 120` skips files already recorded in `out.txt` and stops starting new files after 120 s; repeat the same command until it prints `remaining 0`.

### Known state (2026-12-24)

`python scripts/run_python_tests.py` on `main` plus this cleanup: 167 pass, 17 known failures, 0 new, 2 skipped. The same 17 fail on the pre-cleanup tree, so none came from the cleanup. They are listed in `scripts/test_expectations.txt`. Causes are not investigated, except `scripts/test_afk_dashboard.py`, whose `ast` call rejects a dict comprehension (a bug in the test). When you fix one, delete its line; the runner says when a "known" file passes.

Two skipped on purpose: `scripts/test_dashboard_xss_browser_server_2026-12-09.py` (starts a Flask server for a browser test and never exits) and `scripts/test_action_menus_e2e_browser.py` (needs a Chromium binary and `playwright`: `pip install playwright`, then `export CHROMIUM_EXECUTABLE=/path/to/chromium`). Those browser paths were not run in the audit environment.

Slow files (several minutes, longer under `-j`): `scripts/test_inventory_concurrency_audit.py` (~3.5 min), `test_timed_ownership.py` (~4 min), `test_pr105_fixes.py` (~1.5 min). Use `--timeout 300`.

`tests/test_command_groups.py` reads an old commit with `git show d8402387…`, so it needs a real clone with history. It fails on a `git archive` export or a shallow clone.

## JavaScript tests

```bash
npm test               # scripts/run_js_tests.sh: node --check + every scripts/test_*.js harness
npm run test:dom       # tests/test_command_groups_ui.js (needs jsdom)
```

- `npm test` runs only `scripts/*.js`. Some harnesses shell out to `python3`, so **activate the project venv first** (`test_shop_designer_token_catalog.js` fails with `No module named 'emoji'` otherwise). With the venv active, two harnesses fail on `main` and on the pre-cleanup tree alike: `test_dashboard_streak_prestige_mvp.js` and `test_moderation_smooth_navigation.js`. Their causes are not investigated.
- `tests/test_command_shared_editor.js` is not a standalone test: `tests/test_command_groups.py` feeds it JSON on stdin. With jsdom installed that Python file runs 26 tests; without it, 25 pass and 1 is skipped.

## Generated files

`scripts/test_rank_integration.py` and `scripts/verify_currency_font_color.py` write PNGs into the current directory; `.gitignore` covers them (`/preview_p4_*.png`, `/verify_*.png`). Test runs should leave `git status` clean.

## Helper modules

`scripts/phase1_support.py` is the shared fixture helper (temp database, environment, Guild-Install-gate fixtures). The root `phase1_support.py` is only a shim that loads it, so tests that put the repo root first on `sys.path` use the same code.
