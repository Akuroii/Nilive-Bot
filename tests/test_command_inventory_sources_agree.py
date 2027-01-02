"""Every source that classifies slash commands must describe the same set.

Regression for the ``/boost_warnchannel`` defect: the command was registered in
``cogs/boost.py`` with ``@app_commands.checks.has_permissions(administrator=True)``
but was missing from ALL three classification sources, so

* ``utils.command_catalog.COMMAND_GROUP`` had no functional group for it
  (the Commands page rendered it as "uncatalogued — locked"),
* ``dashboard/utils/discord_command_permissions`` returned
  ``policy_kind="unclassified_locked"``, so the dashboard answered
  ``403 command_unclassified`` for its visibility editor and the access API
  answered ``409``,
* and ``tests/test_slash_command_default_permissions.py`` failed its count.

The old assertions compared hard-coded totals (96/97), which is how the drift
surfaced but not what the invariant is. These tests compare the SETS, so the
next unclassified command fails with the command's name instead of a number.

No Discord network and no real database: the live inventory is read from the
source AST, exactly like ``test_command_access_engine`` does.

    python -m pytest -q tests/test_command_inventory_sources_agree.py
    python tests/test_command_inventory_sources_agree.py
"""
from __future__ import annotations

import ast
import os
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

# This file has a __main__ guard, so scripts/run_python_tests.py runs it as a
# script and supplies none of the pytest-only env defaults. database.py refuses
# to import without OWNER_ID and defaults to the production DB path, so set the
# scratch values here before any project import (dashboard.app imports
# database).
import tempfile  # noqa: E402

_SCRATCH = tempfile.mkdtemp(prefix="nilive-inv-agree-")
os.environ.setdefault("OWNER_ID", "999999999")
os.environ.setdefault("DEV_ID", "888888888")
os.environ.setdefault("SECRET_KEY", "k" * 40)
os.environ.setdefault("DATABASE_PATH", os.path.join(_SCRATCH, "nero.db"))
os.environ.setdefault("NERO_ENVIRONMENT", "production")

from dashboard.utils import discord_command_permissions as dcp  # noqa: E402
from utils.command_catalog import COMMAND_GROUP  # noqa: E402


def live_slash_declarations() -> dict[str, bool]:
    """``{command_name: is_administrator_only}`` from the live cog sources."""
    files = [REPO / "main.py"]
    files += sorted(p for p in (REPO / "cogs").glob("*.py") if p.name != "__init__.py")
    found: dict[str, bool] = {}
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                continue
            is_slash = False
            admin = False
            name = node.name
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call):
                    continue
                target = ast.unparse(dec.func)
                if target.endswith(("app_commands.command", "tree.command")):
                    is_slash = True
                    for kw in dec.keywords:
                        if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                            name = str(kw.value.value)
                elif target.endswith("checks.has_permissions"):
                    for kw in dec.keywords:
                        if kw.arg == "administrator" and isinstance(kw.value, ast.Constant):
                            admin = bool(kw.value.value)
            if is_slash:
                found[name] = admin
    return found


def matrix_all() -> set[str]:
    return set().union(
        dcp.CATEGORY_A_EXCLUDED,
        dcp.CATEGORY_B_ADMIN_LOCKED,
        set(dcp.CATEGORY_C_REQUIRED_PERMISSIONS),
        set(dcp.CATEGORY_D_CAVEATS),
        dcp.CATEGORY_E_DELEGABLE,
    )


class CommandInventoryAgreementTests(unittest.TestCase):
    def setUp(self):
        self.live = live_slash_declarations()
        self.assertGreater(len(self.live), 0, "AST inventory found no slash commands")

    def test_no_live_slash_command_is_missing_from_the_permission_matrix(self):
        missing = sorted(set(self.live) - matrix_all())
        self.assertEqual(
            missing, [],
            "these live slash commands are unclassified (dashboard reports them "
            "as locked and the access API refuses them): %s" % missing,
        )

    def test_no_matrix_entry_is_stale(self):
        stale = sorted(matrix_all() - set(self.live))
        self.assertEqual(stale, [], f"matrix entries with no live command: {stale}")

    def test_no_live_slash_command_is_missing_from_the_dashboard_catalog(self):
        missing = sorted(set(self.live) - set(COMMAND_GROUP))
        self.assertEqual(
            missing, [],
            "these live slash commands have no functional group, so the "
            "Commands page renders them as 'uncatalogued — locked': %s" % missing,
        )

    def test_no_dashboard_catalog_entry_is_stale(self):
        stale = sorted(set(COMMAND_GROUP) - set(self.live))
        self.assertEqual(stale, [], f"catalog entries with no live command: {stale}")

    def test_every_administrator_only_command_is_admin_locked(self):
        admin_only = {n for n, admin in self.live.items() if admin}
        self.assertTrue(admin_only, "no administrator-only command found")
        self.assertEqual(
            sorted(admin_only - set(dcp.CATEGORY_B_ADMIN_LOCKED)), [],
            "administrator-only commands must be Category B (admin locked)",
        )
        self.assertEqual(
            sorted(set(dcp.CATEGORY_B_ADMIN_LOCKED) - admin_only), [],
            "Category B must contain only administrator-only commands",
        )

    def test_every_live_slash_command_classifies_as_configurable_or_excluded(self):
        # The concrete symptom: anything outside the matrix classifies as "U".
        unclassified = {
            name: dcp.classify_slash_command(name)["policy_kind"]
            for name in sorted(self.live)
            if dcp.classify_slash_command(name)["category"] not in ("A", "B", "C", "D", "E")
        }
        self.assertEqual(unclassified, {})

    def test_dashboard_categories_cover_every_live_command(self):
        # dashboard.app.COMMAND_CATEGORIES is the page's group map; the prefix
        # command "afk" is listed there on purpose and is not a slash command.
        from dashboard import app as dash_app

        categories = {
            name for names in dash_app.COMMAND_CATEGORIES.values() for name in names
        }
        missing = sorted(set(self.live) - categories)
        self.assertEqual(missing, [], f"live commands missing from the page: {missing}")

    def test_unclassified_command_is_rejected_by_the_dashboard(self):
        # Guards the fail-closed behaviour the classification matrix exists for.
        unknown = dcp.classify_slash_command("brand_new_unclassified_cmd")
        self.assertEqual(unknown["category"], "U")
        self.assertFalse(unknown["configurable"])
        self.assertEqual(unknown["allowed_modes"], [])


if __name__ == "__main__":
    unittest.main()
