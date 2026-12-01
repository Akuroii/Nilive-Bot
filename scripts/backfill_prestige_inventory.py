#!/usr/bin/env python3
"""
Idempotent backfill for Prestige inventory ownership.

Proof source: purchase_history.item_id -> shop_items.prestige_tier (when shop listing exists).
- Creates inventory_items row per (guild_id, user_id, tier) with item_type='prestige', quantity 1,
  metadata={"prestige_tier": tier, "equipped": False}, source='backfill'.
- Only for tiers I-V and VI where purchase_history proves purchase via shop listing.
- Never invents ownership from levels.prestige alone; that is reported as audit discrepancy.
- Preserves existing rows: if inventory row for that tier already exists, it is left untouched
  (equipped flag not reset, quantity not changed). Idempotent: re-running produces no duplicates.
- Dry-run by default: prints what would be created. Pass --apply to write.

Usage:
  python scripts/backfill_prestige_inventory.py            # dry-run
  python scripts/backfill_prestige_inventory.py --apply    # apply
  python scripts/backfill_prestige_inventory.py --apply --guild 123456789
"""

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from collections import defaultdict

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from database import DB_PATH  # noqa: E402

ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV", 5: "V", 6: "VI"}
CANONICAL = {t: f"Prestige {ROMAN[t]}" for t in ROMAN}

def tier_label(t):
    return ROMAN.get(int(t), str(t))

def parse_args():
    p = argparse.ArgumentParser(description="Backfill prestige inventory from purchase_history proof")
    p.add_argument("--apply", action="store_true", help="Actually write to DB (default dry-run)")
    p.add_argument("--guild", type=int, default=None, help="Only process one guild_id")
    p.add_argument("--db", type=str, default=None, help="Override DATABASE_PATH")
    return p.parse_args()

def main():
    args = parse_args()
    db_path = args.db or DB_PATH
    print(f"[BACKFILL] DB: {db_path}  mode: {'APPLY' if args.apply else 'DRY-RUN'}")
    if args.guild:
        print(f"[BACKFILL] Guild filter: {args.guild}")

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row

    # Build shop map: (guild_id, item_id) -> prestige_tier for type prestige
    try:
        cur = con.execute("SELECT guild_id, id, prestige_tier, name FROM shop_items WHERE type='prestige'")
        shop_map = {(r["guild_id"], r["id"]): r["prestige_tier"] for r in cur.fetchall()}
    except Exception as e:
        print(f"[BACKFILL] shop_items read failed: {e}")
        shop_map = {}

    # Find purchase_history proof rows
    try:
        if args.guild:
            cur = con.execute("SELECT guild_id, user_id, item_id, item_name FROM purchase_history WHERE guild_id=?", (args.guild,))
        else:
            cur = con.execute("SELECT guild_id, user_id, item_id, item_name FROM purchase_history")
        ph_rows = cur.fetchall()
    except Exception as e:
        print(f"[BACKFILL] purchase_history read failed: {e}")
        ph_rows = []

    proof_tiers = defaultdict(set)  # (guild,user) -> set(tiers)
    proof_details = []  # list of (guild,user,tier, item_id, item_name)
    orphan_ph = []  # purchase_history without shop proof (item_id 0 or missing shop row)
    for r in ph_rows:
        gid = r["guild_id"]
        uid = r["user_id"]
        iid = r["item_id"]
        # Only guild filter already
        tier = None
        if iid and (gid, iid) in shop_map:
            try:
                tier = int(shop_map[(gid, iid)])
            except Exception:
                tier = None
            if tier and 1 <= tier <= 6:
                proof_tiers[(gid, uid)].add(tier)
                proof_details.append((gid, uid, tier, iid, r["item_name"]))
            else:
                orphan_ph.append((gid, uid, iid, r["item_name"]))
        else:
            # No shop proof: could be item_id 0 legacy or deleted listing
            orphan_ph.append((gid, uid, iid, r["item_name"]))

    print(f"[BACKFILL] Found {len(proof_details)} proof rows distinct covering {len(proof_tiers)} (guild,user) pairs")
    if orphan_ph:
        print(f"[BACKFILL] {len(orphan_ph)} purchase_history rows have no shop proof (item_id missing or shop row deleted) — not backfilled, reported as audit")

    # Existing prestige inventory
    try:
        if args.guild:
            cur = con.execute("SELECT guild_id, user_id, item_name, metadata, quantity FROM inventory_items WHERE guild_id=? AND item_type='prestige'", (args.guild,))
        else:
            cur = con.execute("SELECT guild_id, user_id, item_name, metadata, quantity FROM inventory_items WHERE item_type='prestige'")
        inv_rows = cur.fetchall()
    except Exception as e:
        print(f"[BACKFILL] inventory_items read failed: {e}")
        inv_rows = []

    existing = defaultdict(set)  # (guild,user) -> set(tiers owned)
    for r in inv_rows:
        if not r["quantity"] or int(r["quantity"]) <= 0:
            continue
        try:
            meta = json.loads(r["metadata"]) if r["metadata"] else {}
            t = int(meta.get("prestige_tier"))
            if 1 <= t <= 6:
                existing[(r["guild_id"], r["user_id"])].add(t)
        except Exception:
            continue

    # Audit levels.prestige vs proofs
    try:
        if args.guild:
            cur = con.execute("SELECT guild_id, user_id, prestige FROM levels WHERE guild_id=?", (args.guild,))
        else:
            cur = con.execute("SELECT guild_id, user_id, prestige FROM levels")
        lvl_rows = cur.fetchall()
    except Exception:
        lvl_rows = []

    audit_discrepancies = []
    for r in lvl_rows:
        perm = int(r["prestige"] or 0)
        if perm <= 0:
            continue
        if perm > 5:
            perm = 5
        key = (r["guild_id"], r["user_id"])
        owned = existing.get(key, set())
        proofs = proof_tiers.get(key, set())
        for tier in range(1, perm+1):
            if tier not in owned:
                has_proof = tier in proofs
                audit_discrepancies.append((r["guild_id"], r["user_id"], tier, has_proof, "missing inventory for permanent tier"))

    # Determine what to backfill: for each (guild,user) in proof_tiers, for each tier in set, if not already in existing, create
    to_create = []  # list of (guild,user,tier, item_name)
    for (gid, uid), tiers in proof_tiers.items():
        have = existing.get((gid, uid), set())
        for tier in sorted(tiers):
            if tier not in have:
                # Only I-V and VI with proof? All proofs are 1..6 already
                cname = CANONICAL.get(tier, f"Prestige {tier_label(tier)}")
                to_create.append((gid, uid, tier, cname))

    print(f"[BACKFILL] Existing prestige inventory tiers: {sum(len(v) for v in existing.values())} rows across {len(existing)} users")
    print(f"[BACKFILL] To create (proof-based, unequipped): {len(to_create)} rows")
    for gid, uid, tier, cname in to_create[:20]:
        print(f"  - guild {gid} user {uid} -> {cname} (tier {tier_label(tier)}) equipped=false")
    if len(to_create) > 20:
        print(f"  ... and {len(to_create)-20} more")

    if audit_discrepancies:
        print(f"[AUDIT] levels.prestige without inventory (first 20):")
        for gid, uid, tier, has_proof, msg in audit_discrepancies[:20]:
            proof_str = "has proof" if has_proof else "NO proof (not backfilled)"
            print(f"  guild {gid} user {uid} tier {tier_label(tier)}: {msg} {proof_str}")
        if len(audit_discrepancies) > 20:
            print(f"  ... and {len(audit_discrepancies)-20} more")
        # Also report orphan purchase_history without proof but levels indicates ownership
        if orphan_ph:
            print(f"[AUDIT] Orphan purchase_history without shop proof (first 20):")
            for gid, uid, iid, name in orphan_ph[:20]:
                print(f"  guild {gid} user {uid} item_id {iid} name {name!r}")
            if len(orphan_ph) > 20:
                print(f"  ... and {len(orphan_ph)-20} more")

    if not args.apply:
        print("[BACKFILL] Dry-run only — no writes. Pass --apply to create rows.")
        con.close()
        return

    if not to_create:
        print("[BACKFILL] Nothing to create — already idempotent.")
        con.close()
        return

    created = 0
    for gid, uid, tier, cname in to_create:
        meta = json.dumps({"prestige_tier": tier, "equipped": False})
        try:
            con.execute(
                """INSERT INTO inventory_items (guild_id, user_id, item_name, item_type, quantity, metadata, source, updated_at)
                   VALUES (?, ?, ?, 'prestige', 1, ?, 'backfill', CURRENT_TIMESTAMP)
                   ON CONFLICT(guild_id, user_id, item_name) DO NOTHING""",
                (gid, uid, cname, meta),
            )
            # Check if inserted
            if con.total_changes:
                pass
            created += 1
        except Exception as e:
            print(f"[BACKFILL] Failed to create guild {gid} user {uid} tier {tier}: {e}")

    con.commit()
    # Verify
    # Count rows after
    cur = con.execute("SELECT COUNT(*) FROM inventory_items WHERE item_type='prestige'")
    total = cur.fetchone()[0]
    print(f"[BACKFILL] Applied: attempted {len(to_create)}, total prestige rows now {total}")
    # Idempotency check: re-query would show 0 to_create if run again
    con.close()

if __name__ == "__main__":
    main()
