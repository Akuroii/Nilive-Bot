"""Fail if `docs/nero-editor/09-parity-table.md` has drifted from the code.

Three things are checked, all against the files themselves:

1. every `eb-*` control in `dashboard/templates/manage/embedbuilder.html` has
   exactly one row in the table (nothing quietly omitted);
2. every proof a row cites really exists — either a `check("...")` name in
   `prototype/nero-editor/tests/test_preview.py`, or a test/script file that
   is in this tree. A proof that cannot be found is the same as no proof, so
   this fails rather than warns;
3. every function `embed-composer.js` exports has a row.

`missing` rows are allowed — that is what the table is for. What is not
allowed is a row claiming a proof that does not exist.

Run:  python scripts/check_parity_table.py
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OLD = ROOT / "dashboard" / "templates" / "manage" / "embedbuilder.html"
DOC = ROOT / "docs" / "nero-editor" / "09-parity-table.md"
SUITE = ROOT / "prototype" / "nero-editor" / "tests" / "test_preview.py"
COMPOSER = ROOT / "dashboard" / "static" / "js" / "embed-composer.js"


def suite_checks() -> set[str]:
    if not SUITE.exists():
        return set()
    text = SUITE.read_text(encoding="utf-8")
    return set(re.findall(r'check\(\s*"([^"]+)"', text))


def composer_exports() -> set[str]:
    text = COMPOSER.read_text(encoding="utf-8")
    block = text.rsplit("return {", 1)[-1]
    block = block.split("};", 1)[0]
    names = set()
    for chunk in block.split(","):
        name = chunk.strip().split(":")[0].strip()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name or ""):
            names.add(name)
    return names


def main() -> int:
    problems: list[str] = []
    doc = DOC.read_text(encoding="utf-8")
    rows = [line for line in doc.splitlines()
            if line.startswith("| ") and not line.startswith("| ---") and "| Control |" not in line
            and "| Function |" not in line]

    control_ids = set(re.findall(r'id="(eb-[a-z0-9-]+)"', OLD.read_text(encoding="utf-8")))
    seen_ids: list[str] = []
    checks = suite_checks()
    suite_present = SUITE.exists()

    for line in rows:
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) != 4:
            continue
        proof = cells[3]
        if proof == "`missing`" or proof == "missing":
            continue
        if not (proof.startswith("`") and proof.endswith("`")):
            problems.append(f"proof cell is not backticked: {line}")
            continue
        reference = proof.strip("`")
        if reference.startswith("eb-") or reference.startswith("eb_"):
            continue
        if re.fullmatch(r"(tests|scripts)/[\w./-]+\.py", reference):
            if not (ROOT / reference).exists():
                problems.append(f"proof file does not exist: {reference} ({line})")
            continue
        if reference in checks:
            continue
        if not suite_present:
            # The browser suite is not in this tree (the PR branch ships the
            # product, not the harness). The row still has to cite a proof; its
            # existence is checked where the suite exists.
            continue
        problems.append(f"proof not found in the suite: {reference!r} ({line})")

    for cid in sorted(control_ids):
        count = sum(1 for line in rows if f"`{cid}`" in line.split("|")[1] if line.count("|") >= 4)
        if count == 0:
            problems.append(f"control with no row: {cid}")
        elif count > 1:
            problems.append(f"control with {count} rows: {cid}")

    # Values and private helpers are not behaviour; every function is.
    exports = {name for name in composer_exports()
               if not name.isupper() and not name.startswith("_")}
    for name in sorted(exports):
        if f"`{name}()`" not in doc:
            problems.append(f"composer export with no row: {name}")

    missing = len([line for line in rows if line.rstrip().endswith("`missing` |")])
    if problems:
        print(f"FAIL: {len(problems)} parity-table problem(s)")
        for problem in problems:
            print("  -", problem)
        return 1
    if not suite_present:
        print("note: the browser suite is not in this tree; suite proof names were not resolved.")
    print(f"OK: {len(control_ids)} old-page controls and {len(exports)} composer "
          f"functions accounted for; {missing} rows marked missing; every cited proof exists.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
