"""Hermetic group access integration: real Flask/SQLite, stateful fake Discord."""

from __future__ import annotations
import asyncio
import discord
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_command_access_engine as base
from dashboard.utils import command_access_service as svc
from dashboard.utils import command_access_routes as routes
from utils.command_catalog import (
    COMMAND_GROUP,
    publish_runtime_catalog,
    read_runtime_catalog,
)
from types import SimpleNamespace


def hold_writer(path, guild, ready, release):
    with svc.writer(path, guild):
        ready.set()
        release.wait(30)


class GroupAccessTests(base._BasePhase2TestCase):
    def setUp(self):
        super().setUp()
        self.csrf = self._login_session()
        self.headers = {"X-Guild-ID": str(base.GUILD_A), "X-CSRF-Token": self.csrf}
        self.runtime = {
            c["name"]: {"name": c["name"], "group": COMMAND_GROUP.get(c["name"])}
            for c in base._default_live_commands()
            if c["type"] == 1
        }
        self.runtime_patch = patch.object(
            routes, "read_runtime_catalog", return_value=self.runtime
        )
        self.runtime_patch.start()
        self.addCleanup(self.runtime_patch.stop)
        get, put, self.gets, self.puts = self._mock_discord_router(stateful=True)
        for name, handler in [("get", get), ("put", put)]:
            p = patch.object(base.dcp._req, name, side_effect=handler)
            p.start()
            self.addCleanup(p.stop)

    def state(self):
        response = self.client.get("/api/commands/groups", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def preview(self, action="group", names=None, mode="roles", group="Economy"):
        response = self.client.post(
            "/api/commands/groups/preview",
            headers=self.headers,
            json={
                "action": action,
                "group": group,
                "names": names,
                "mode": mode,
                "role_ids": [base.ROLE_MOD] if mode == "roles" else [],
                "revision": self.state()["group_state"]["revision"],
            },
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def step(self, **extra):
        state = svc.load_state(self.db_path, base.GUILD_A)
        state["operation"]["next_at"] = 0
        svc.save_state(self.db_path, base.GUILD_A, state, state["revision"])
        response = self.client.post(
            "/api/commands/groups/step",
            headers=self.headers,
            json={
                "operation_id": state["operation"]["id"],
                "revision": state["revision"],
                "apply": True,
                **extra,
            },
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def finish(self):
        for _ in range(10):
            result = self.step()
            if result["operation"]["status"] != "pending":
                return result
        self.fail("Operation never completed")

    def test_revoked_live_membership_cannot_read_preview_or_cancel(self):
        preview = self.preview()
        before = svc.load_state(self.db_path, base.GUILD_A)
        denied = base.dcp.CommandAccessValidationError(403, 'discord_not_guild_member', 'Member removed')
        with patch.object(base.dcp, 'fetch_live_guild_auth_snapshot', side_effect=denied):
            read = self.client.get('/api/commands/groups', headers=self.headers)
            individual_read = self.client.get('/api/commands/access', headers=self.headers)
            create = self.client.post('/api/commands/groups/preview', headers=self.headers,
                json={'action':'group','group':'Economy','mode':'everyone','role_ids':[], 'revision':before['revision']})
            resume = self.client.post('/api/commands/groups/step', headers=self.headers,
                json={'operation_id':preview['operation']['id'], 'revision':before['revision'], 'apply':True})
            cancel = self.client.post('/api/commands/groups/step', headers=self.headers,
                json={'operation_id':preview['operation']['id'], 'revision':before['revision'], 'cancel':True})
        self.assertEqual([read.status_code, individual_read.status_code, create.status_code, resume.status_code, cancel.status_code], [403,403,403,403,403])
        self.assertEqual(svc.load_state(self.db_path, base.GUILD_A), before)
        self.assertEqual(self.puts, [])

    def test_revoked_discord_management_permissions_cannot_mutate_group_intent(self):
        before = svc.load_state(self.db_path, base.GUILD_A)
        real_fetch = base.dcp.fetch_live_guild_auth_snapshot
        def demoted(*args, **kwargs):
            value = real_fetch(*args, **kwargs)
            value['member']['roles'] = [base.ROLE_MEMBER]
            return value
        with patch.object(base.dcp, 'fetch_live_guild_auth_snapshot', side_effect=demoted):
            response = self.client.post('/api/commands/groups/preview', headers=self.headers,
                json={'action':'group','group':'Economy','mode':'everyone','role_ids':[], 'revision':before['revision']})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(svc.load_state(self.db_path, base.GUILD_A), before)

    def test_manifest_cannot_relabel_loaded_tree_with_new_on_disk_source(self):
        bot = SimpleNamespace(tree=SimpleNamespace(get_commands=lambda: []),
            _command_catalog_source_revision='loaded-source')
        with patch('utils.command_catalog.source_revision', return_value='different-disk-source'):
            with self.assertRaises(RuntimeError):
                asyncio.run(publish_runtime_catalog(bot, self.db_path))
        self.assertIsNone(read_runtime_catalog(self.db_path))

    def test_group_inheritance_multi_exception_and_return(self):
        p = self.preview()
        self.assertEqual(p["operation"]["counts"]["locked"], 1)  # addcoins
        self.assertEqual(len(p["operation"]["items"]), 2)  # give + balance
        done = self.finish()
        self.assertTrue(done["success"])
        commands = {c["command_name"]: c for c in self.state()["commands"]}
        for name in ["give", "balance"]:
            self.assertEqual(commands[name]["source"], "inherited")
            self.assertEqual(commands[name]["sync_status"], "in_sync")
        self.preview("exception", ["give", "balance"], "administrators")
        self.assertTrue(self.finish()["success"])
        self.assertEqual(
            {
                c["source"]
                for c in self.state()["commands"]
                if c["command_name"] in ["give", "balance"]
            },
            {"exception"},
        )
        self.preview("inherit", ["give", "balance"])
        self.assertTrue(self.finish()["success"])
        self.assertEqual(
            {
                c["source"]
                for c in self.state()["commands"]
                if c["command_name"] in ["give", "balance"]
            },
            {"inherited"},
        )
        self.assertNotIn("addcoins", svc.policy_rows(self.db_path, base.GUILD_A))

    def test_existing_policy_preserved_no_reset_or_implicit_conversion(self):
        r = self.client.post(
            "/api/commands/access/give",
            headers=self.headers,
            json={"mode": "administrators"},
        )
        self.assertEqual(r.status_code, 200)
        before = svc.policy_rows(self.db_path, base.GUILD_A)["give"]
        p = self.preview()
        self.assertEqual(p["operation"]["counts"]["exceptions"], 1)
        self.finish()
        self.assertEqual(svc.policy_rows(self.db_path, base.GUILD_A)["give"], before)

    def test_matching_discord_permissions_never_put_again(self):
        self.preview()
        self.finish()
        count = len(self.puts)
        p = self.preview()
        self.assertEqual(p["operation"]["counts"]["matching"], 2)
        self.finish()
        self.assertEqual(len(self.puts), count)

    def test_return_without_group_removes_policy_and_discord_override(self):
        self.preview("exception", ["give"], "administrators")
        self.finish()
        self.preview("inherit", ["give"])
        self.finish()
        self.assertNotIn("give", svc.policy_rows(self.db_path, base.GUILD_A))
        give = next(c for c in self.state()["commands"] if c["command_name"] == "give")
        self.assertEqual(give["source"], "default")
        self.assertEqual(give["discord_overrides"], [])

    def test_individual_api_cannot_bypass_runtime_verification(self):
        with patch("utils.command_catalog.read_runtime_catalog", return_value=None):
            result = self.client.post(
                "/api/commands/access/give",
                headers=self.headers,
                json={"mode": "everyone"},
            )
        self.assertEqual(result.status_code, 409)
        self.assertEqual(self.puts, [])
        self.assertEqual(svc.policy_rows(self.db_path, base.GUILD_A), {})

    def test_unknown_default_cannot_be_widened_by_a_stored_policy(self):
        allowed, _ = base.command_gating.evaluate_toggle_row(
            None,
            base.GUILD_A,
            "future_unknown",
            SimpleNamespace(id=base.ADMIN_USER_ID),
            1,
            base.GUILD_OWNER_ID,
            {},
            access_policy=("everyone", "[]"),
            default_access="unknown",
        )
        self.assertFalse(allowed)

    def test_unclassified_and_missing_runtime_locked(self):
        values = self.state()["commands"]
        self.assertFalse(
            next(c for c in values if c["command_name"] == "future_unclassified_cmd")[
                "configurable"
            ]
        )
        with patch.object(routes, "read_runtime_catalog", return_value=None):
            self.assertTrue(
                all(not c["configurable"] for c in self.state()["commands"])
            )

    def test_new_known_command_is_pending_not_synced(self):
        self.preview()
        self.finish()
        state = svc.load_state(self.db_path, base.GUILD_A)
        state["inherited"].pop("give")
        with svc.connect(self.db_path) as db:
            db.execute(
                "DELETE FROM command_access_policies WHERE command_name=?", ("give",)
            )
        svc.save_state(self.db_path, base.GUILD_A, state, state["revision"])
        command = next(
            c for c in self.state()["commands"] if c["command_name"] == "give"
        )
        self.assertEqual(command["source"], "inherited")
        self.assertEqual(command["sync_status"], "pending_group_sync")

    def test_newer_discord_override_since_preview_is_not_overwritten(self):
        import copy

        preview = self.preview()
        item = preview["operation"]["items"][0]
        real_fetch = base.dcp.fetch_guild_command_permissions

        def external_edit(*args, **kwargs):
            value = copy.deepcopy(real_fetch(*args, **kwargs))
            value["command_overrides"][item["command_id"]] = [
                {"id": str(base.GUILD_A), "type": 1, "permission": True}
            ]
            return value

        with patch.object(
            base.dcp, "fetch_guild_command_permissions", side_effect=external_edit
        ):
            result = self.step()
        self.assertFalse(result["success"])
        self.assertEqual(result["operation"]["items"][0]["status"], "conflict")
        self.assertEqual(self.puts, [])
        self.assertEqual(svc.policy_rows(self.db_path, base.GUILD_A), {})

    def test_user_override_requires_explicit_fingerprint_confirmation(self):
        import copy

        real_fetch = base.dcp.fetch_guild_command_permissions

        def existing_override(*args, **kwargs):
            value = copy.deepcopy(real_fetch(*args, **kwargs))
            value["command_overrides"][base.CMD_GIVE_ID] = [
                {"id": str(base.REGULAR_USER_ID), "type": 2, "permission": True}
            ]
            return value

        with patch.object(
            base.dcp, "fetch_guild_command_permissions", side_effect=existing_override
        ):
            self.preview("exception", ["give"])
            result = self.step()
            item = result["operation"]["items"][0]
            self.assertEqual(item["code"], "confirm_replace_required")
            self.assertEqual(self.puts, [])
            confirmed = self.step(
                retry=True,
                confirm_command="give",
                confirm_overrides=item["confirmation_overrides"],
            )
        self.assertTrue(confirmed["success"])
        self.assertEqual(len(self.puts), 1)

    def test_partial_failure_429_retry_only_failed(self):
        self.preview()
        first = self.step()
        self.assertFalse(first["success"])
        with patch.object(
            base.dcp._req, "put", return_value=base._fake_resp(429, {"retry_after": 2})
        ):
            failed = self.step()
        self.assertEqual(failed["operation"]["status"], "partial_failure")
        self.assertEqual(
            sum(i["status"] == "synced" for i in failed["operation"]["items"]), 1
        )
        synced = next(
            i["name"] for i in failed["operation"]["items"] if i["status"] == "synced"
        )
        count = len(self.puts)
        done = self.step(retry=True)
        self.assertTrue(done["success"])
        self.assertEqual(len(self.puts), count + 1)
        self.assertNotEqual(done["operation"]["items"][-1]["name"], synced)

    def test_oauth_401_stops_batch_until_reauthorized(self):
        self.preview()
        with patch.object(
            base.dcp._req,
            "put",
            return_value=base._fake_resp(401, {"message": "revoked"}),
        ):
            result = self.step()
        self.assertFalse(result["success"])
        self.assertTrue(
            all(
                i["status"] == "needs_authorization"
                for i in result["operation"]["items"]
            )
        )
        # Re-login stores a fresh token, not a journal credential.
        self.csrf = self._login_session()
        self.headers["X-CSRF-Token"] = self.csrf
        self.assertNotIn(
            base.USER_BEARER_SECRET,
            json.dumps(svc.load_state(self.db_path, base.GUILD_A)),
        )
        self.step(retry=True)
        self.assertTrue(self.finish()["success"])

    def test_403_and_timeout_never_claim_success(self):
        import requests

        for outcome, expected in [
            (base._fake_resp(403, {}), "failed"),
            (requests.Timeout(), "indeterminate"),
        ]:
            self.preview()
            with patch.object(
                base.dcp._req,
                "put",
                **(
                    {"side_effect": outcome}
                    if isinstance(outcome, Exception)
                    else {"return_value": outcome}
                ),
            ):
                result = self.step()
            self.assertFalse(result["success"])
            self.assertEqual(result["operation"]["items"][0]["status"], expected)
            self.step(cancel=True)

    def test_interrupted_after_discord_before_sqlite_reconciles_without_put(self):
        self.preview()
        real_run = base.dash_app.run_async

        def crash_before_commit(coro):
            if (
                getattr(coro, "cr_code", None)
                and coro.cr_code.co_name == "_upsert_command_access_policy_db"
            ):
                coro.close()
                raise KeyboardInterrupt()
            return real_run(coro)

        # Crash in the request thread, never kill the shared async runner thread.
        with patch.object(base.dash_app, "run_async", side_effect=crash_before_commit):
            with self.assertRaises(KeyboardInterrupt):
                self.step()
        count = len(self.puts)
        result = self.step()
        self.assertEqual(len(self.puts), count)
        self.assertEqual(result["operation"]["items"][0]["status"], "synced")

    def test_interrupted_after_sqlite_before_provenance_reconciles(self):
        self.preview()
        with patch.object(svc, "complete_item", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.step()
        count = len(self.puts)
        result = self.step()
        self.assertEqual(len(self.puts), count)
        self.assertEqual(result["operation"]["items"][0]["status"], "synced")
        command = next(
            c
            for c in self.state()["commands"]
            if c["command_name"] == result["operation"]["items"][0]["name"]
        )
        self.assertEqual(command["source"], "inherited")

    def test_resuming_does_not_claim_previous_success_still_synced_after_newer_edit(
        self,
    ):
        self.preview()
        partial = self.step()
        done = next(i for i in partial["operation"]["items"] if i["status"] == "synced")
        response = self.client.post(
            "/api/commands/access/" + done["name"],
            headers=self.headers,
            json={"mode": "administrators"},
        )
        self.assertEqual(response.status_code, 200)
        result = self.step()
        self.assertFalse(result["success"])
        self.assertEqual(
            next(i for i in result["operation"]["items"] if i["name"] == done["name"])[
                "status"
            ],
            "conflict",
        )
        self.assertEqual(
            svc.policy_rows(self.db_path, base.GUILD_A)[done["name"]][1],
            "administrators",
        )

    def test_newer_individual_change_not_overwritten(self):
        self.preview()
        r = self.client.post(
            "/api/commands/access/give",
            headers=self.headers,
            json={"mode": "administrators"},
        )
        self.assertEqual(r.status_code, 200)
        result = self.finish()
        self.assertFalse(result["success"])
        self.assertEqual(
            next(i for i in result["operation"]["items"] if i["name"] == "give")[
                "status"
            ],
            "conflict",
        )
        self.assertEqual(
            svc.policy_rows(self.db_path, base.GUILD_A)["give"][1], "administrators"
        )

    def test_cross_process_reservation_blocks_individual_and_group_write(self):
        preview = self.preview()
        ctx = multiprocessing.get_context("fork")
        ready, release = ctx.Event(), ctx.Event()
        process = ctx.Process(
            target=hold_writer, args=(self.db_path, base.GUILD_A, ready, release)
        )
        process.start()
        try:
            self.assertTrue(ready.wait(5))
            individual = self.client.post(
                "/api/commands/access/give",
                headers=self.headers,
                json={"mode": "administrators"},
            )
            self.assertEqual(individual.status_code, 409)
            group = self.client.post(
                "/api/commands/groups/step",
                headers=self.headers,
                json={
                    "operation_id": preview["operation"]["id"],
                    "revision": preview["revision"],
                    "apply": True,
                },
            )
            self.assertEqual(group.status_code, 409)
            self.assertEqual(self.puts, [])
            self.assertEqual(svc.policy_rows(self.db_path, base.GUILD_A), {})
        finally:
            release.set()
            process.join(5)
        self.assertEqual(process.exitcode, 0)
        with svc.writer(self.db_path, base.GUILD_A):
            pass

    def test_stale_revision_wrong_guild_and_different_actor_rejected(self):
        p = self.preview()
        response = self.client.post(
            "/api/commands/groups/step",
            headers=self.headers,
            json={"operation_id": p["operation"]["id"], "revision": 0, "apply": True},
        )
        self.assertEqual(response.status_code, 409)
        response = self.client.post(
            "/api/commands/groups/step",
            headers={**self.headers, "X-Guild-ID": str(base.GUILD_B)},
            json={},
        )
        self.assertEqual(response.status_code, 409)
        self.csrf = self._login_session(user_id=base.GUILD_OWNER_ID)
        response = self.client.post(
            "/api/commands/groups/step",
            headers={**self.headers, "X-CSRF-Token": self.csrf},
            json={
                "operation_id": p["operation"]["id"],
                "revision": p["revision"],
                "apply": True,
            },
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.puts, [])

    def test_remove_group_policy_restores_defaults_without_touching_exceptions(self):
        self.preview()
        self.finish()
        self.preview("exception", ["give"], "administrators")
        self.finish()
        before = svc.policy_rows(self.db_path, base.GUILD_A)["give"]
        self.preview(mode="default")
        self.assertTrue(self.finish()["success"])
        self.assertNotIn("Economy", self.state()["group_state"]["groups"])
        rows = svc.policy_rows(self.db_path, base.GUILD_A)
        self.assertEqual(rows["give"], before)
        self.assertNotIn("balance", rows)

    def test_real_rendered_shared_editor_lifecycle(self):
        import subprocess

        if subprocess.run(
            ["node", "-e", "require('jsdom')"], capture_output=True
        ).returncode:
            self.skipTest(
                "Install test-only jsdom and set NODE_PATH for real DOM lifecycle test"
            )
        rendered = self.client.get("/commands").get_data(as_text=True)
        result = subprocess.run(
            ["node", "tests/test_command_shared_editor.js"],
            input=json.dumps({"html": rendered, "payload": self.state()}),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        print(result.stdout.strip())

    def test_rendered_dom_editor_reduction(self):
        """The shared editor must be one inert template, not one panel per row.

        The baseline is the pre-shared-editor template, kept as a fixture under
        tests/fixtures/ instead of being read out of git history: this clone is
        squashed to a single commit, so ``git show <old-sha>:<path>`` cannot
        resolve the old template and the test failed with a git error rather
        than measuring anything. The fixture is the real historical file.
        """
        from html.parser import HTMLParser
        import re

        from flask import render_template_string

        class Count(HTMLParser):
            def __init__(self):
                super().__init__()
                self.inert = 0
                self.elements = 0
                self.editors = 0

            def handle_starttag(self, tag, attrs):
                if tag == "template":
                    self.inert += 1
                if not self.inert:
                    self.elements += 1
                    if "cmd-edit-panel" in dict(attrs).get("class", "").split():
                        self.editors += 1

            def handle_endtag(self, tag):
                if tag == "template":
                    self.inert -= 1

        baseline_path = (
            Path(__file__).resolve().parent
            / "fixtures"
            / "commands_html_pre_shared_editor.html"
        )
        self.assertTrue(baseline_path.is_file(),
                        f"missing baseline fixture: {baseline_path}")
        baseline = baseline_path.read_text(encoding="utf-8")

        def render_baseline(_name, **ctx):
            return render_template_string(baseline, **ctx)

        with patch.object(base.dash_app, "render", side_effect=render_baseline):
            old = self.client.get("/commands").data
        new = self.client.get("/commands").data
        a, b = Count(), Count()
        a.feed(old.decode())
        b.feed(new.decode())

        # Derived from the LIVE page rather than hard-coded: every command row
        # must have had exactly one mounted editor in the old template, and
        # none in the new one.
        rows = len(re.findall(r'class="cmd-row[ "]', new.decode()))
        self.assertGreater(rows, 0, "the commands page rendered no command rows")
        self.assertEqual(
            a.editors, rows,
            "the baseline template did not render one editor per command row",
        )
        self.assertEqual(
            b.editors, 0
        )  # one inert template, no mounted editor until requested
        self.assertIn(b'id="command-shared-editor"', new)
        self.assertLess(b.elements, a.elements * 0.5)
        print(
            f"COMMAND_DOM baseline_bytes={len(old)} new_bytes={len(new)} baseline_elements={a.elements} new_elements={b.elements} baseline_editors={a.editors} initial_mounted_editors={b.editors}"
        )

    def test_runtime_snapshot_excludes_context_menu_and_source_mismatch(self):
        import discord

        @discord.app_commands.command(name="give")
        async def give(interaction):
            pass

        @discord.app_commands.context_menu(name="Context")
        async def context(interaction, message: discord.Message):
            pass

        bot = SimpleNamespace(
            tree=SimpleNamespace(get_commands=lambda: [give, context])
        )
        asyncio.run(publish_runtime_catalog(bot, self.db_path))
        runtime = read_runtime_catalog(self.db_path)
        self.assertEqual(set(runtime), {"give"})
        self.assertEqual(runtime["give"]["group"], "Economy")
        with patch("utils.command_catalog.source_revision", return_value="new-code"):
            self.assertIsNone(read_runtime_catalog(self.db_path))


if __name__ == "__main__":
    unittest.main()
