# Nilive Bot

A Discord bot with a Flask web dashboard. Python, `discord.py`, Flask, `aiosqlite`/SQLite; deployed on Railway from the `Dockerfile` (`python:3.11-slim`).

## What runs

`start.sh` is the container entry point. It runs the startup barrier and the dashboard OAuth-vault step, then supervises two processes:

- the bot: `main.py`, which loads every `cogs/*.py` extension;
- the dashboard: `dashboard/app.py` (templates in `dashboard/templates`, static files in `dashboard/static`).

Both use the SQLite database at `DATABASE_PATH` (default `/app/data/nero.db`, the production volume path).

## Required environment

The processes refuse to start without:

| Variable | Needed by |
|---|---|
| `DISCORD_TOKEN` | bot (`main.py`) |
| `OWNER_ID` (comma-separated list allowed) | bot and dashboard (`database.py`) |
| `SECRET_KEY` (32+ characters advised) | dashboard |

`DEV_ID`, `DATABASE_PATH`, `PORT`, the Discord OAuth settings and the optional integrations (Twitch, YouTube, backups, staging) are read from the environment too; see `DEBUG_GUIDE.md`, `STAGING.md` and `dashboard/app.py`.

**Never point a development or test process at the production database.** The test runner isolates itself automatically; see `docs/TESTING.md`.

## Layout

| Path | Contents |
|---|---|
| `main.py`, `database.py`, `start.sh`, `Dockerfile` | entry points and deployment |
| `cogs/` | bot features, one extension per file |
| `utils/` | shared bot/dashboard logic (rank cards, leveling, inventory, minigame engine, startup barrier) |
| `dashboard/` | Flask app, API blueprints (`dashboard/api/`), templates, static JS/CSS |
| `assets/` | rank-card fonts and images, streak art |
| `tests/`, `scripts/test_*` | tests; run them with `scripts/run_python_tests.py` |
| `tools/`, `scripts/` | operator scripts and probes |
| `docs/`, `REVIEW/` | documentation and historical audit reports |

## Development

```bash
pip install -r requirements-dev.txt && npm install --no-package-lock
python scripts/run_python_tests.py -j 4 --timeout 300
npm test
```

Details, known failures and caveats: [`docs/TESTING.md`](docs/TESTING.md).

## More documentation

- [`STATUS.md`](STATUS.md) - current implementation notes
- [`docs/UNFINISHED_FEATURES.md`](docs/UNFINISHED_FEATURES.md) - Ticket, Tag and Minigames/Events state
- [`docs/CLEANUP_MANIFEST.md`](docs/CLEANUP_MANIFEST.md) - the December 2026 repository cleanup
- [`AGENTS.md`](AGENTS.md) - working rules for contributors and agents
