#!/usr/bin/env python3
"""Read-only verification of the LIVE application-command payloads.

Run AFTER the security hotfix is deployed and the bot has synced
(``!sync`` or the automatic on-ready sync), against the real Discord API:

    DISCORD_TOKEN="<bot token>" python scripts/verify_command_install_contexts.py

Asserts that every global command Discord actually serves carries

    contexts          = [0]  (GUILD context only)
    integration_types = [0]  (Guild-Install only)

which is what stops user-installed copies of the application from seeing or
invoking any command, independent of the Developer Portal toggles.

This script is READ-ONLY: it performs two GET requests
(``/oauth2/applications/@me`` and ``/applications/{id}/commands``), never
writes anything, never syncs, and never contacts guilds.  Exit code 0 means
every command is guild-only; exit code 1 lists the offenders.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

API = "https://discord.com/api/v10"
EXPECTED_CONTEXTS = [0]           # InteractionContextType.GUILD
EXPECTED_INTEGRATION_TYPES = [0]  # InstallationType.GUILD_INSTALL


def _get(path: str, token: str) -> object:
    request = urllib.request.Request(
        API + path,
        headers={"Authorization": f"Bot {token}",
                 "User-Agent": "Nilive-Security-Verify (post-deploy, read-only)"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def main() -> int:
    token = (os.environ.get("DISCORD_TOKEN") or "").strip()
    if not token:
        print("FATAL: DISCORD_TOKEN is not set.", file=sys.stderr)
        return 2

    try:
        application = _get("/oauth2/applications/@me", token)
        commands = _get(
            f"/applications/{application['id']}/commands", token)
    except urllib.error.HTTPError as exc:
        print(f"FATAL: Discord API returned HTTP {exc.code}: {exc.reason}",
              file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 — report, do not crash
        print(f"FATAL: {exc!r}", file=sys.stderr)
        return 2

    print(f"application={application.get('name')} id={application['id']}")
    print(f"global commands={len(commands)}")

    offenders = []
    for command in commands:
        contexts = command.get("contexts")
        integration_types = command.get("integration_types")
        ok = (contexts == EXPECTED_CONTEXTS
              and integration_types == EXPECTED_INTEGRATION_TYPES)
        mark = "OK " if ok else "BAD"
        print(f"  [{mark}] /{command.get('name')} "
              f"contexts={contexts} integration_types={integration_types}")
        if not ok:
            offenders.append(command.get("name"))

    if offenders:
        print("\nFAILED: commands still visible to user installs or "
              f"non-guild contexts: {offenders}", file=sys.stderr)
        print("Re-run the bot's !sync (or redeploy) and check that "
              "NeroCommandTree.__init__ still pins allowed_contexts / "
              "allowed_installs.", file=sys.stderr)
        return 1

    print("\nPASSED: every command is Guild-Install only, guild context only.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
