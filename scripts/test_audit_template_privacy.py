#!/usr/bin/env python3
"""The template audit must report names and counts only, and never write."""
import hashlib, sqlite3, subprocess, sys, tempfile, json
from pathlib import Path

SCRIPT = Path(__file__).with_name("audit_template_roundtrip.py")
SECRET = "SECRET-TEMPLATE-TEXT"
rows = {
    "plain": json.dumps({"content": SECRET, "embeds": []}),
    # six menus: one cannot fit, so this row is reported as changing
    "too-many": json.dumps({"content": SECRET, "embeds": [], "select_menus": [
        {"id": f"s{i}", "placeholder": SECRET, "options": [{"label": SECRET, "role_id": "1"}]} for i in range(6)]}),
    "broken": SECRET + " {not json",
}
with tempfile.TemporaryDirectory() as folder:
    db = Path(folder) / "copy.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE embed_templates (guild_id INTEGER, name TEXT, data TEXT)")
    con.executemany("INSERT INTO embed_templates VALUES (1, ?, ?)", rows.items())
    con.commit()
    con.close()
    digest = hashlib.sha256(db.read_bytes()).hexdigest()
    for extra in ([], ["--json"]):
        run = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db), *extra], capture_output=True, text=True)
        output = run.stdout + run.stderr
        assert run.returncode == 1, (run.returncode, output)
        assert "too-many" in output and "broken" in output, output
        assert SECRET not in output, "template contents were printed"
    assert hashlib.sha256(db.read_bytes()).hexdigest() == digest, "the input database changed"
print("PASS: audit reports names and counts only; input unchanged")
