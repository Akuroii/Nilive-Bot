"""The new editor's page is a normal page: a session, a permission, a server.

`/embed-builder/preview` is the block-list editor that will replace
`/embed-builder` once the owner accepts it. It sits next to the two existing
builders, so it has to obey the same rule as every other dashboard page:

  * no session  -> redirect to /login (never a rendered page);
  * session without the `embedbuilder` permission -> the usual refusal;
  * session with it -> the page renders, for the session's own server.

The page itself sends nothing and writes no row; these tests only pin the
route's guards, because the preview build used to have none.
"""
import os
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DASHBOARD_TESTING"] = "1"
os.environ["OWNER_ID"] = "999999999"

from scripts.phase1_support import GUILD, USER, reset_database, execute  # noqa: E402

PAGE = "/embed-builder/preview"


class TestEditorPageGuard(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        self.guild_id = GUILD
        self.user_id = USER
        import dashboard.app as dash
        self.app = dash.app
        self.app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
        self.client = self.app.test_client()

    def sign_in(self, level="owner"):
        execute(
            "INSERT OR REPLACE INTO dashboard_users (guild_id, user_id, permission_level, enabled) "
            "VALUES (?, ?, ?, 1)",
            (self.guild_id, self.user_id, level),
        )
        with self.client.session_transaction() as sess:
            sess.update(
                user={"id": str(self.user_id), "username": "EditorOwner", "avatar": None},
                guild_id=self.guild_id,
                expires_at=time.time() + 7200,
                csrf_token="editor-csrf",
            )

    async def test_no_session_goes_to_login(self):
        response = self.client.get(PAGE)
        self.assertIn(response.status_code, (301, 302))
        self.assertIn("/login", response.headers.get("Location", ""))

    async def test_a_signed_in_owner_without_the_permission_is_refused(self):
        self.sign_in(level="member")
        response = self.client.get(PAGE)
        self.assertIn(response.status_code, (301, 302, 403))
        self.assertNotEqual(response.status_code, 200)

    async def test_the_route_is_behind_a_permission_check(self):
        """A page with no @require_page shows up here.

        The dashboard's own audit walks url_map; this keeps a copy of that rule
        next to the page it protects, so removing the decorator fails loudly.
        """
        import dashboard.app as dash
        view = dash.app.view_functions.get("embed_builder_preview")
        self.assertIsNotNone(view, "the preview page route disappeared")
        self.assertEqual(getattr(view, "__name__", ""), "embed_builder_preview")
        source = dash.app.view_functions["embed_builder_preview"]
        wrapper = getattr(source, "__wrapped__", None)
        self.assertIsNotNone(wrapper, "embed_builder_preview lost its require_page wrapper")

    async def test_an_owner_gets_the_page_for_their_own_server(self):
        self.sign_in()
        response = self.client.get(PAGE)
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        # The page carries the session's server, not a made-up one.
        self.assertIn('data-guild-id="{}"'.format(self.guild_id), page)
        # ...and none of the preview build's scaffolding.
        for gone in ("NERO_PREVIEW_BUILD", "run_preview_server", "Preview reviewer",
                     "Nero Preview Server", "editor-fixtures.js"):
            self.assertNotIn(gone, page)

    async def test_the_old_and_new_builders_are_different_pages(self):
        self.sign_in()
        for route in ("/embed-builder", "/embed-builder/v2"):
            response = self.client.get(route)
            self.assertNotEqual(response.status_code, 404, route)
        # /embed-builder stays the default: nothing redirects it to the new page.
        response = self.client.get("/embed-builder")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(PAGE, response.headers.get("Location", ""))


if __name__ == "__main__":
    unittest.main()
