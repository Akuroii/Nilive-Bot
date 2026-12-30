# Nilive Bot

A Discord bot with a Flask web dashboard. Python, discord.py, Flask and SQLite; deployed on Railway from the Dockerfile.

## What runs

`start.sh` is the container entry point. It runs the startup barrier and OAuth-vault preflight, then supervises:
- the bot: `main.py`, loading `cogs/*.py`;
- the dashboard: `dashboard/app.py`, serving `dashboard/templates` and `dashboard/static`.

Both use SQLite at `DATABASE_PATH` (default `/app/data/nero.db`).

## Required environment

| Variable | Needed by |
|---|---|
| `DISCORD_TOKEN` | Bot |
| `OWNER_ID` | Bot and dashboard owner access |
| `SECRET_KEY` | Dashboard sessions |

`DEV_ID`, `DATABASE_PATH`, `PORT`, Discord OAuth settings and optional integrations are also read from the environment. See `DEBUG_GUIDE.md`, `STAGING.md` and `dashboard/app.py`.

**Never point a development or test process at the production database.** Use the isolated test runner described in `docs/TESTING.md`.

## Repository layout

| Path | Contents |
|---|---|
| `main.py`, `database.py`, `start.sh`, `Dockerfile` | Entry points and deployment |
| `cogs/` | Discord bot features |
| `utils/` | Shared bot and dashboard logic |
| `dashboard/` | Flask app, API blueprints, templates and static assets |
| `assets/` | Fonts, images and art |
| `tests/`, `scripts/` | Automated tests and operator scripts |
| `docs/`, `REVIEW/` | Documentation and audit reports |

## Nero message editor

The new block editor is available at `/embed-builder/preview` to dashboard owners. The existing `/embed-builder` remains the default; this PR does not replace it or add a navigation link.

The preview editor currently supports **Classic message sending** through the existing `POST /api/embedbuilder/send` route. The browser asks for confirmation before sending. The server independently checks owner permission, destination, payload, role assignments and upload limits.

The patch author reports mocked-Discord checks for text, a small attachment, and a 19 MiB cloud upload. This is not evidence of a live Discord send. Role buttons, role selects and Action Select Menus have not yet been verified end-to-end from the new editor. V2 sending and V2 template persistence are not included. Do not treat this editor as feature-parity complete.

A deployed Send click creates a real Discord message after confirmation. Use a dedicated test guild and bot for manual verification.

## Development and tests

```bash
pip install -r requirements-dev.txt
npm install --no-package-lock
python scripts/run_python_tests.py -j 4 --timeout 300
npm test
```

Details and known test-environment caveats: [`docs/TESTING.md`](docs/TESTING.md).

## More documentation

- [`STATUS.md`](STATUS.md) — implementation notes
- [`docs/UNFINISHED_FEATURES.md`](docs/UNFINISHED_FEATURES.md) — unfinished features
- [`docs/CLEANUP_MANIFEST.md`](docs/CLEANUP_MANIFEST.md) — repository cleanup record
- [`AGENTS.md`](AGENTS.md) — contributor and agent rules
