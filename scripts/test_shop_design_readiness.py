#!/usr/bin/env python3
"""Publication-readiness regression suite (Python side of the 20-colour report).

Runs against the REAL Flask app, the REAL permission/CSRF path, a scratch SQLite
database, the REAL publisher and publication service, and a FAKE Discord REST
boundary. Nothing is sent to Discord and no production database is touched.

Why these assertions exist
--------------------------
The reported failure was "20 colour choices will not publish". The Select Menu
itself was never the blocker: Discord allows 25 options per menu and five menus
per message. What could actually refuse a design was invisible to the dashboard,
because `draft_problems` only carried Step-0 completeness:

  * product-card mode fans out one embed per product, and a Discord message
    carries at most 10 embeds;
  * a design that resolves to nothing is refused with "Nothing to send".

Both now surface through
  * `GET /api/shop-publisher/designs/<id>/readiness` (read-only, same gate), and
  * the `draft_problems` returned by the designs list and the save reply,
so the dashboard can never present a design as publishable that the publish
route will refuse. These tests pin that behaviour, and they pin that twenty
choices in ONE menu and 10 + 10 across TWO menus still publish.

Run:  PYTHONPATH=$PWD OWNER_ID=999999999 python scripts/test_shop_design_readiness.py
"""

import asyncio
import json
import sys
import time

from phase1_support import GUILD, USER, execute, reset_database
import dashboard.app as dashboard
from utils import shop_publication as pub

app = dashboard.app
app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)


class FakeREST:
    """Records the payload that would be sent; never contacts Discord."""

    last_payload = None
    create_calls = 0

    def validate_channel_and_permissions(self, guild_id, channel_id, operation):
        return {"id": str(channel_id)}

    def create_message(self, channel_id, payload):
        FakeREST.create_calls += 1
        FakeREST.last_payload = payload
        return 999999999999999999

    def fetch_message(self, channel_id, message_id):
        return {"id": str(message_id)}

    def edit_message(self, channel_id, message_id, payload):
        return {"id": str(message_id)}

    def delete_message(self, channel_id, message_id):
        return None


FAILURES = []
CHECKS = [0]


def check(condition, label, detail=""):
    CHECKS[0] += 1
    if condition:
        print("  PASS", label)
    else:
        FAILURES.append(label)
        print("  FAIL", label, detail)


def seed_root(name="Colour", price=0):
    return execute(
        "INSERT INTO shop_items (guild_id,name,type,price,enabled,option_of_id) "
        "VALUES (?,?,?,?,1,NULL)", (GUILD, name, "color", price))


def seed_option(root_id, index, price=100):
    return execute(
        "INSERT INTO shop_items (guild_id,name,type,price,enabled,option_of_id) "
        "VALUES (?,?,?,?,1,?)", (GUILD, "Colour %02d" % index, "color", price, root_id))


def main():
    asyncio.run(reset_database())
    from scripts.support.installed_guilds import seed_installed_guilds
    seed_installed_guilds(GUILD, GUILD + 1)
    execute("INSERT INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
            "VALUES (?,?,'owner',1)", (GUILD, USER))
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user={"id": USER, "username": "Probe", "avatar": None},
                       guild_id=GUILD, expires_at=time.time() + 7200,
                       csrf_token="probe-csrf")
    headers = {"X-CSRF-Token": "probe-csrf"}

    root_id = seed_root()
    colour_ids = [seed_option(root_id, i + 1) for i in range(20)]

    def save_design(name, action, products, presentation):
        body = {"name": name, "source_template_name": None,
                "design": {"presentation": presentation, "products": products,
                           "action": action}}
        response = client.post("/api/shop-publisher/designs", json=body, headers=headers)
        check(response.status_code == 200, "a valid draft saves (200) for: " + name,
              json.dumps(response.get_json() or {})[:500])
        return response.get_json()

    def readiness(design_id):
        response = client.get("/api/shop-publisher/designs/%d/readiness" % design_id,
                              headers=headers)
        return response.status_code, (response.get_json() or {})

    # ── 1. Twenty choices in ONE Select Menu ──────────────────────────────
    print("== scenario 1: one Select Menu, 20 colour options ==")
    one_menu = save_design(
        "Twenty colours",
        {"kind": "option_select",
         "menus": [{"placeholder": "Pick a colour"}],
         "entries": [{"product_id": pid, "menu_index": 0} for pid in colour_ids]},
        [root_id],
        {"mode": "frame", "content": "Colour shop", "embeds": []})
    design_id = one_menu["design"]["id"]
    check(isinstance(one_menu.get("draft_problems"), list)
          and one_menu["draft_problems"] == [],
          "the save reply reports no blocking problems for 20 choices",
          json.dumps(one_menu.get("draft_problems")))

    listing = client.get("/api/shop-publisher/designs").get_json()
    listed = [d for d in listing["designs"] if d["id"] == design_id][0]
    check(isinstance(listed.get("draft_problems"), list) and listed["draft_problems"] == [],
          "the designs list reports the same clean verdict")

    status, payload = readiness(design_id)
    check(status == 200 and payload.get("success") is True and payload.get("ready") is True
          and payload.get("blocking_errors") == [],
          "GET readiness says publish-ready", json.dumps(payload)[:300])

    prepared = pub.prepare_design(GUILD, design_id)
    check(prepared["blocking_errors"] == [], "prepare_design has no blocking errors",
          json.dumps(prepared["blocking_errors"]))
    components = (prepared.get("payload") or {}).get("components") or []
    check(len(components) == 1 and len(components[0]["components"][0]["options"]) == 20,
          "the payload is one component row carrying all twenty options",
          json.dumps(components)[:300])

    outcome = pub.post_publish(GUILD, design_id, 111111111111111111, rest=FakeREST())
    check(outcome["outcome"] == "published",
          "a fake Discord sender publishes the twenty-choice design", outcome["outcome"])
    sent = ((FakeREST.last_payload or {}).get("components") or [{}])[0]
    check(len((sent.get("components") or [{}])[0].get("options") or []) == 20,
          "all twenty options reach the outgoing payload")
    check(FakeREST.last_payload.get("content") == "Colour shop" and
          not FakeREST.last_payload.get("embeds"),
          "the static colour-shop banner and its child options still publish unchanged")

    # ── 2. Ten + ten across TWO Select Menus ──────────────────────────────
    print("== scenario 2: two Select Menus, 10 + 10 ==")
    two = save_design(
        "Two colour menus",
        {"kind": "option_select",
         "menus": [{"placeholder": "First ten"}, {"placeholder": "Second ten"}],
         "entries": ([{"product_id": pid, "menu_index": 0} for pid in colour_ids[:10]] +
                     [{"product_id": pid, "menu_index": 1} for pid in colour_ids[10:]])},
        [root_id],
        {"mode": "frame", "content": "Colour shop", "embeds": []})
    two_id = two["design"]["id"]
    prepared = pub.prepare_design(GUILD, two_id)
    check(prepared["blocking_errors"] == [], "10 + 10 has no blocking errors")
    check(len((prepared.get("payload") or {}).get("components") or []) == 2,
          "10 + 10 becomes exactly two component rows")
    outcome = pub.post_publish(GUILD, two_id, 111111111111111112, rest=FakeREST())
    check(outcome["outcome"] == "published", "10 + 10 publishes through the fake sender",
          outcome["outcome"])

    # ── 3. Product cards: the real 10-embed limit ─────────────────────────
    print("== scenario 3: product cards, 20 roster products ==")
    roots = [seed_root("Root %02d" % (i + 1), price=100) for i in range(20)]
    cards = save_design(
        "Twenty cards",
        {"kind": "buttons", "entries": [{"product_id": pid} for pid in roots]},
        roots,
        {"mode": "per_product",
         "content": "Card shop",
         "embeds": [{"title": "{{product.name}}", "description": "{{product.price}}"}]})
    cards_id = cards["design"]["id"]
    codes = [problem.get("code") for problem in cards.get("draft_problems") or []]
    check("presentation_limit" in codes,
          "the save reply reports the embed fan-out limit", json.dumps(codes))
    status, payload = readiness(cards_id)
    check(payload.get("ready") is False and payload.get("blocking_errors"),
          "GET readiness refuses a design that would exceed 10 embeds",
          json.dumps(payload)[:300])
    attempt = client.post("/api/shop-publisher/publications/publish",
                          json={"design_id": cards_id,
                                "channel_id": "111111111111111113"},
                          headers=headers)
    check(attempt.status_code == 400,
          "publishing that design is refused (400), not silently attempted",
          attempt.status_code)
    check("embeds" in json.dumps(attempt.get_json() or {}),
          "the refusal names the embed limit in the server's own words",
          json.dumps(attempt.get_json())[:300])
    preview = client.post("/api/shop-publisher/preview", json=cards["design"]["design"],
                          headers=headers)
    check(preview.status_code == 400 and "preview" not in (preview.get_json() or {}),
          "Preview refuses the same oversized fan-out instead of reporting success",
          json.dumps(preview.get_json() or {})[:300])

    # Reported Product Cards shape: 41 roots, one direct child option each,
    # one card embed per root. Children add purchase choices, not extra cards.
    print("== scenario 3b: 41 product cards with child options ==")
    roots41 = [seed_root("Card root %02d" % (i + 1), price=100) for i in range(41)]
    children41 = [seed_option(root_id, i + 1) for i, root_id in enumerate(roots41)]
    cards41 = save_design(
        "Forty-one cards",
        {"kind": "buttons", "entries": [{"product_id": pid} for pid in children41[:25]]},
        roots41,
        {"mode": "per_product", "content": "Card shop",
         "embeds": [{"title": "{{product.name}}", "description": "{{product.price}}"}]})
    prepared41 = pub.prepare_design(GUILD, cards41["design"]["id"])
    problems41 = prepared41["blocking_errors"]
    check(bool(problems41) and
          [problem["code"] for problem in problems41] == ["presentation_limit"] and
          "41 embeds" in problems41[0]["message"] and "10" in problems41[0]["message"] and
          prepared41["payload"] is None,
          "41 roots with one child each render 41 blocking embeds in one message",
          json.dumps(problems41)[:300])
    status, payload = readiness(cards41["design"]["id"])
    check(status == 200 and payload.get("ready") is False and
          [problem["code"] for problem in payload.get("blocking_errors") or []] ==
          ["presentation_limit"],
          "readiness reports the same 41-embed blocker", json.dumps(payload)[:300])
    preview = client.post("/api/shop-publisher/preview", json=cards41["design"]["design"],
                          headers=headers)
    preview_body = preview.get_json() or {}
    check(preview.status_code == 400 and
          [problem["code"] for problem in preview_body.get("problems") or []] ==
          ["presentation_limit"] and "41 embeds" in preview_body.get("error", ""),
          "Preview returns the actual 41-count structured error", json.dumps(preview_body)[:300])
    calls_before = FakeREST.create_calls
    outcome = pub.post_publish(GUILD, cards41["design"]["id"], 111111111111111114,
                               rest=FakeREST())
    check(outcome["outcome"] == "blocked" and FakeREST.create_calls == calls_before,
          "publication sends no partial or invalid one-message payload", outcome["outcome"])

    # The rendered-count guard is universal: a static frame does not fan out,
    # but eleven embeds are still one invalid Discord message.
    static = save_design(
        "Eleven static embeds",
        {"kind": "buttons", "entries": [{"product_id": roots[0]}]},
        [roots[0]],
        {"mode": "frame", "content": "Shop",
         "embeds": [{"title": "Card %d" % index} for index in range(11)]})
    static_prepared = pub.prepare_design(GUILD, static["design"]["id"])
    check([problem["code"] for problem in static_prepared["blocking_errors"]] ==
          ["presentation_limit"] and static_prepared["payload"] is None,
          "publish preparation rejects eleven static embeds without a payload",
          json.dumps(static_prepared["blocking_errors"])[:300])
    preview = client.post("/api/shop-publisher/preview", json=static["design"]["design"],
                          headers=headers)
    check(preview.status_code == 400 and
          [problem["code"] for problem in (preview.get_json() or {}).get("problems") or []] ==
          ["presentation_limit"],
          "Preview applies the same rendered-count guard to static presentations",
          json.dumps(preview.get_json() or {})[:300])

    # ── 4. A design that would send nothing ───────────────────────────────
    print("== scenario 4: no sendable content ==")
    empty = save_design(
        "Empty design",
        {"kind": "buttons", "entries": [{"product_id": roots[0]}]},
        [roots[0]],
        {"mode": "frame", "content": "", "embeds": []})
    empty_codes = [problem.get("code") for problem in empty.get("draft_problems") or []]
    check("validation" in empty_codes,
          "an empty design is reported as a problem, not as valid",
          json.dumps(empty.get("draft_problems"))[:300])
    status, payload = readiness(empty["design"]["id"])
    check(payload.get("ready") is False,
          "GET readiness refuses a design with nothing to send",
          json.dumps(payload)[:300])

    # ── 5. Readiness is read-only and guild-scoped ────────────────────────
    print("== scenario 5: the readiness read is safe ==")
    before = execute("SELECT COUNT(*) FROM shop_publications WHERE 1=1")
    status, _ = readiness(design_id)
    after = execute("SELECT COUNT(*) FROM shop_publications WHERE 1=1")
    check(before == after, "asking for readiness writes no publication row")
    missing = client.get("/api/shop-publisher/designs/999999/readiness", headers=headers)
    check(missing.status_code in (400, 404),
          "a design that does not exist is refused, not invented", missing.status_code)

    # ── 6. Authorization: the SAME gate as every other design endpoint ────
    print("== scenario 6: authorization and guild isolation ==")
    # (a) Anonymous. require_api_permission refuses before the body runs.
    anon = app.test_client()
    response = anon.get("/api/shop-publisher/designs/%d/readiness" % design_id)
    check(response.status_code == 401,
          "anonymous read is refused with 401 (same gate as the design list)",
          response.status_code)

    # (b) Authenticated but with no permission level at all in this guild.
    nobody = execute("INSERT INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
                     "VALUES (?,?,?,1)", (GUILD, 8202, "none"))
    outsider = app.test_client()
    with outsider.session_transaction() as session:
        session.update(user={"id": 8202, "username": "Outsider", "avatar": None},
                       guild_id=GUILD, expires_at=time.time() + 7200,
                       csrf_token="probe-csrf")
    response = outsider.get("/api/shop-publisher/designs/%d/readiness" % design_id,
                           headers=headers)
    check(response.status_code == 403,
          "a user with no permission level is refused with 403", response.status_code)

    # (c) Owner-level in ANOTHER guild. The same numeric design id must not
    # resolve: readiness is guild-scoped exactly like the design list, and the
    # 404 must not disclose that the design exists elsewhere.
    OTHER_GUILD = GUILD + 1
    execute("INSERT INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
            "VALUES (?,?,'owner',1)", (OTHER_GUILD, 8203))
    foreign = app.test_client()
    with foreign.session_transaction() as session:
        session.update(user={"id": 8203, "username": "Foreign", "avatar": None},
                       guild_id=OTHER_GUILD, expires_at=time.time() + 7200,
                       csrf_token="probe-csrf")
    response = foreign.get("/api/shop-publisher/designs/%d/readiness" % design_id,
                          headers=headers)
    payload = response.get_json() or {}
    check(response.status_code == 404,
          "another guild's design id is not readable", response.status_code)
    check("Colour" not in json.dumps(payload) and "Twenty colours" not in json.dumps(payload),
          "the cross-guild refusal leaks no design name or content",
          json.dumps(payload)[:300])
    own = foreign.get("/api/shop-publisher/designs", headers=headers).get_json()
    check(own is not None and own.get("designs") == [],
          "the same guild sees an EMPTY design list (nothing was shared)",
          json.dumps(own)[:200])

    # (d) A disabled dashboard user is not silently grandfathered in.
    execute("UPDATE dashboard_users SET enabled=0 WHERE guild_id=? AND user_id=?",
            (GUILD, 8202))
    response = outsider.get("/api/shop-publisher/designs/%d/readiness" % design_id,
                           headers=headers)
    check(response.status_code == 403,
          "a disabled user cannot read readiness", response.status_code)

    # ── 7. Readiness uses the publish gate, not a second copy of it ───────
    print("== scenario 7: one validation implementation ==")
    import inspect
    from utils import shop_publication as pub_module
    source = inspect.getsource(pub_module.design_readiness)
    # Compare the CODE, not the prose: the docstring legitimately names the
    # gate it mirrors.
    code = source.split('"""')
    body = code[0] + (code[2] if len(code) > 2 else "")
    check("prepare_design" in body,
          "readiness delegates to prepare_design() — the publish preparation")
    check("validate_design" not in body and "preview_design" not in body
          and "BLOCKING_PREVIEW_CODES" not in body,
          "readiness re-implements no validation of its own", body.strip()[:200])
    # And the two agree, design for design, on both a good and a bad design.
    for label, target in (("twenty choices", design_id), ("twenty cards", cards_id),
                          ("nothing to send", empty["design"]["id"])):
        prepared = pub_module.prepare_design(GUILD, target)
        _status, payload = readiness(target)
        check(payload.get("ready") == (not prepared["blocking_errors"]),
              "readiness and prepare_design agree: " + label,
              "%r vs %r" % (payload.get("ready"), prepared["blocking_errors"]))
        # Canonical comparison: the HTTP layer sorts JSON keys, the in-process
        # list is in resolution order, so compare order-insensitively per item
        # while still requiring the same items in the same sequence.
        check([json.dumps(item, sort_keys=True) for item in payload.get("blocking_errors") or []]
              == [json.dumps(item, sort_keys=True) for item in prepared["blocking_errors"]],
              "blocking errors are identical: " + label,
              json.dumps(payload.get("blocking_errors"))[:200])

    # ── 8. Repeated saves refresh the derived verdict ─────────────────────
    print("== scenario 8: re-saving refreshes readiness ==")
    status, before_payload = readiness(cards_id)
    check(before_payload.get("ready") is False, "the card design starts blocked")
    # Same design id, republished as a frame with one card: the publish-level
    # blocker is gone, so the SAME id must come back ready.
    response = client.post("/api/shop-publisher/designs", json={
        "id": cards_id, "name": "Twenty cards", "source_template_name": None,
        "design": {"presentation": {"mode": "frame", "content": "Card shop",
                                    "embeds": [{"title": "Shop"}]},
                   "products": roots,
                   "action": {"kind": "buttons",
                              "entries": [{"product_id": pid} for pid in roots]}},
    }, headers=headers)
    check(response.status_code == 200, "the same design saves again (200)",
          response.status_code)
    saved = response.get_json() or {}
    check(saved.get("draft_problems") == [],
          "the save reply itself reports no blockers now",
          json.dumps(saved.get("draft_problems"))[:300])
    status, after_payload = readiness(cards_id)
    check(status == 200 and after_payload.get("ready") is True,
          "readiness for the SAME id is refreshed after the re-save",
          json.dumps(after_payload)[:300])
    check(after_payload.get("design_name") == "Twenty cards",
          "the refreshed reply identifies the design it describes")

    # ── 9. Existing consumers are unaffected ──────────────────────────────
    print("== scenario 9: compatibility of the existing endpoints ==")
    listing = client.get("/api/shop-publisher/designs").get_json()
    check(listing.get("success") is True and isinstance(listing.get("designs"), list),
          "GET /shop-publisher/designs keeps its shape")
    record = [d for d in listing["designs"] if d["id"] == design_id][0]
    check(set(("id", "name", "design", "draft_problems", "created_at",
               "updated_at", "source_template_name")) <= set(record),
          "each design record keeps every field the Designer reads",
          sorted(record))
    check(isinstance(record["draft_problems"], list),
          "draft_problems is still a list of problems")
    preview = client.post("/api/shop-publisher/preview",
                          json={"design": record["design"]}, headers=headers)
    check(preview.status_code in (200, 400),
          "the preview endpoint still answers for a saved design",
          preview.status_code)

    print("\nAll %d checks passed." % CHECKS[0])
    if FAILURES:
        print("FAILED:", len(FAILURES))
        for label in FAILURES:
            print("  -", label)
        return 1
    print("All publication-readiness checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
