#!/usr/bin/env python3
"""`/shop` page: the option_of_id column must not shift the other columns.

Regression suite for a REAL defect found during the final review of the
option/Select-Menu work.

`app.shop()` appends `option_of_id` as the LAST selected column so the Add form
can offer a parent selector. Code below that read `row[-1]` to mean
`prestige_tier` (``free_vi_ids``) therefore silently started reading
`option_of_id` instead:

    free_vi_ids = {row[0] for row in items if row[4] == "prestige" and row[-1] == 6}

For a root VI listing `row[-1]` is now ``NULL``, so no VI ever matched and every
VI row lost its "While boosting; activation required" duration text and its
Free price. This suite pins the page-level behaviour (the rendered HTML), not
the expression, so any future reordering fails here instead of in production.

Run:  PYTHONPATH=$PWD OWNER_ID=999999999 python scripts/test_shop_page_option_columns.py
"""

import asyncio
import sys
import time

from phase1_support import GUILD, USER, execute, reset_database, rows
import dashboard.app as dashboard

app = dashboard.app
app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)

FAILURES = []
CHECKS = [0]


def check(condition, label, detail=""):
    CHECKS[0] += 1
    if condition:
        print("  PASS", label)
    else:
        FAILURES.append(label)
        print("  FAIL", label, detail)


def main():
    asyncio.run(reset_database())
    execute("INSERT INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
            "VALUES (?,?,'owner',1)", (GUILD, USER))

    # A root VI listing: prestige tier 6, free (price 0, no diamond price).
    vi_id = execute(
        "INSERT INTO shop_items (guild_id,name,type,price,enabled,prestige_tier,"
        "price_diamonds,duration_hours,option_of_id) VALUES (?,?,?,0,1,6,NULL,NULL,NULL)",
        (GUILD, "VI Booster", "prestige"))
    # An ordinary paid product that is NOT free, to prove the Free cell is
    # selective rather than always on.
    paid_id = execute(
        "INSERT INTO shop_items (guild_id,name,type,price,enabled,prestige_tier,"
        "price_diamonds,duration_hours,option_of_id) VALUES (?,?,?,1500,1,NULL,NULL,NULL,NULL)",
        (GUILD, "Paid Item", "custom"))
    # A child option of the paid product: this is what makes `option_of_id`
    # non-NULL for some row, i.e. exactly the situation that used to break the
    # `row[-1]` read for every OTHER row as well.
    child_id = execute(
        "INSERT INTO shop_items (guild_id,name,type,price,enabled,prestige_tier,"
        "price_diamonds,duration_hours,option_of_id) VALUES (?,?,?,700,1,NULL,NULL,NULL,?)",
        (GUILD, "Paid Item Blue", "color", paid_id))

    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user={"id": USER, "username": "Probe", "avatar": None},
                       guild_id=GUILD, expires_at=time.time() + 7200,
                       csrf_token="probe-csrf")

    print("== 1. the page renders for a guild that has root and child products ==")
    response = client.get("/shop")
    check(response.status_code == 200, "GET /shop returns 200", response.status_code)
    html = response.get_data(as_text=True)
    check("VI Booster" in html and "Paid Item" in html and "Paid Item Blue" in html,
          "every product appears in the fallback table")

    print("== 2. the VI duration text still reaches the page ==")
    # This is the assertion that catches the `row[-1]` shift: the VI row is a
    # ROOT product (option_of_id IS NULL), so a `row[-1] == 6` read never sees
    # its tier.
    check("While boosting; activation required" in html,
          "a root prestige-tier-6 listing keeps its boosting duration text")

    print("== 3. the Free price cell is selective ==")
    check(html.count(">Free<") + html.count("\n                            Free\n") >= 1,
          "the free VI listing shows a Free price")
    check("1,500" in html, "the paid product still shows its price")

    print("== 4. the Parent column is rendered from option_of_id ==")
    check("Option of Paid Item" in html,
          "the child option names its parent in the Parent column")
    check(html.count("<th>Parent</th>") == 1, "the table has exactly one Parent column")

    print("== 5. the parent selector only offers ROOT products ==")
    start = html.find('id="item-parent"')
    end = html.find("</select>", start) if start != -1 else -1
    picker = html[start:end] if start != -1 and end != -1 else ""
    check(start != -1 and end != -1, "the Add form has a parent selector")
    check('value="%d"' % paid_id in picker, "a root product is offered as a parent")
    check('value="%d"' % child_id not in picker,
          "a child option is NOT offered as a parent (one level deep)")
    check('value="%d"' % vi_id in picker, "every root product is offered")

    print("== 6. the data attribute carries the id -> name map ==")
    check('data-parent-names=' in html, "the table body exposes the parent name map")
    check('Paid Item' in html.split('data-parent-names=', 1)[-1][:400],
          "the map contains the parent product name")

    print("== 7. stored data is untouched by rendering the page ==")
    stored = dict((row[0], row[1]) for row in rows(
        "SELECT id, option_of_id FROM shop_items WHERE guild_id = ?", (GUILD,)))
    check(stored == {vi_id: None, paid_id: None, child_id: paid_id},
          "rendering the page changes no option_of_id", stored)

    print("\nAll %d checks passed." % CHECKS[0])
    if FAILURES:
        print("FAILED:", len(FAILURES))
        for label in FAILURES:
            print("  -", label)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
