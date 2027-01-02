#!/usr/bin/env python3
"""Run the project's Python tests the way each file expects to be run.

The test files come in two styles and neither works with a blanket
``python file.py`` or a blanket ``pytest``:

* script style  - has an ``if __name__ == "__main__"`` guard, or runs its
                  checks at import time  -> ``python <file>``
* pytest style  - ``test_*`` functions / ``TestCase`` classes and NO runner;
                  ``python <file>`` runs nothing and "passes" vacuously
                  -> ``python -m pytest <file>``

Every file runs with the repository root on PYTHONPATH (several import
``database`` / ``cogs`` / ``utils`` without adjusting ``sys.path``). Pytest
style files also get throw-away ``OWNER_ID`` / ``DEV_ID`` / ``SECRET_KEY``
defaults, because ``database.py`` refuses to import without ``OWNER_ID``.

``scripts/test_expectations.txt`` records files that are skipped or already
failing, so a run reports *new* failures separately from known ones.
Isolation: ``database.py`` defaults to the production path ``/app/data/nero.db``
and many tests do not set their own. So each file runs with DATABASE_PATH and
STAGING_DATABASE_PATH pointing into a fresh temp directory, NERO_ENVIRONMENT
reset, and real credentials (DISCORD_TOKEN, client/API secrets, backup dir)
removed from its environment. Use --no-isolate only if you know why.

Usage (from anywhere):
    python scripts/run_python_tests.py                 # everything
    python scripts/run_python_tests.py -j 6            # in parallel
    python scripts/run_python_tests.py shop emoji      # path contains all words
    python scripts/run_python_tests.py --list          # show style per file
    python scripts/run_python_tests.py --results out.txt --budget 240
        # resumable: skips files already in out.txt, stops starting new files
        # after 240 s (re-run the same command until it reports 0 remaining)
Exit status is 1 only for failures not listed as known.
"""
import argparse
import ast
import concurrent.futures as cf
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPECT = ROOT / "scripts" / "test_expectations.txt"


def discover():
    found = []
    for pattern in ("test_*.py", "tests/test_*.py", "scripts/test_*.py"):
        found += sorted(p.relative_to(ROOT).as_posix() for p in ROOT.glob(pattern))
    return found


def style(rel):
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    has_main = any(
        isinstance(n, ast.If) and isinstance(n.test, ast.Compare)
        and isinstance(n.test.left, ast.Name) and n.test.left.id == "__name__"
        for n in tree.body)
    has_tests = any(
        (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_"))
        or (isinstance(n, ast.ClassDef) and any("TestCase" in ast.unparse(b) for b in n.bases))
        for n in ast.walk(tree))
    return "pytest" if has_tests and not has_main else "script"


def expectations():
    skip, known = {}, {}
    if EXPECT.exists():
        for line in EXPECT.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            body, _, why = line.partition("#")
            kind, path = body.split()[:2]
            (skip if kind == "skip" else known)[path] = why.strip()
    return skip, known


# Variables that can point a test at real data or real services.
SCRUB = ("DATABASE_PATH", "STAGING_DATABASE_PATH", "NERO_ENVIRONMENT", "SECONDARY_BACKUP_DIR",
         "DISCORD_TOKEN", "DISCORD_CLIENT_SECRET", "TWITCH_CLIENT_SECRET", "YOUTUBE_API_KEY",
         "DASHBOARD_TOKEN_ENCRYPTION_KEYS")


def run_one(rel, timeout, isolate=True):
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
    scratch = None
    if isolate:
        for name in SCRUB:
            env.pop(name, None)
        scratch = tempfile.mkdtemp(prefix="nilive_runner_")
        env["DATABASE_PATH"] = os.path.join(scratch, "nero.db")
        env["STAGING_DATABASE_PATH"] = os.path.join(scratch, "nero_staging.db")
        # Give every file its own temp directory too. Several modules keep a
        # process-wide guard in tempfile.gettempdir() — the Embed Builder upload
        # lock (dashboard/api/embedbuilder.py) is an flock on a fixed filename —
        # so under -j > 1 two unrelated files collide and one answers 429
        # instead of its real status. That is a harness artifact, not a
        # product failure, and it made scripts/test_dashboard_stabilization_audit.py
        # fail intermittently in parallel runs while passing 6/6 serially.
        tdir = os.path.join(scratch, "tmp")
        os.makedirs(tdir, exist_ok=True)
        env["TMPDIR"] = tdir
        env["TEMP"] = tdir
        env["TMP"] = tdir
    kind = style(rel)
    if kind == "pytest":
        env.setdefault("OWNER_ID", "999999999")
        env.setdefault("DEV_ID", "888888888")
        env.setdefault("SECRET_KEY", "k" * 40)
        cmd = [sys.executable, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider", rel]
    else:
        cmd = [sys.executable, rel]
    t0 = time.time()
    try:
        done = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True,
                              timeout=timeout)
        status = "pass" if done.returncode == 0 else "fail"
        tail = (done.stdout + done.stderr).strip().splitlines()[-1:] or [""]
    except subprocess.TimeoutExpired:
        status, tail = "timeout", [f"timed out after {timeout}s"]
    finally:
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)
    return rel, kind, status, round(time.time() - t0, 1), tail[0][:100]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("words", nargs="*", help="only files whose path contains all words")
    ap.add_argument("-j", "--jobs", type=int, default=1)
    ap.add_argument("--timeout", type=int, default=300, help="per-file seconds")
    ap.add_argument("--no-isolate", action="store_true",
                    help="keep DATABASE_PATH and credentials from the environment (not recommended)")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--results", help="append 'status path' lines; skip files already there")
    ap.add_argument("--budget", type=int, help="stop starting new files after N seconds")
    args = ap.parse_args()

    files = [f for f in discover() if all(w in f for w in args.words)]
    skip, known = expectations()
    if args.list:
        for f in files:
            tag = "skip" if f in skip else ("known-fail" if f in known else "")
            print(f"{style(f):7} {f}  {tag}")
        return 0
    done_before = {}
    if args.results and Path(args.results).exists():
        for line in Path(args.results).read_text().splitlines():
            st, _, rel = line.partition(" ")
            done_before[rel] = st
    todo = [f for f in files if f not in skip and f not in done_before]
    start = time.time()
    results = dict(done_before)

    def record(rel, status):
        results[rel] = status
        if args.results:
            with open(args.results, "a", encoding="utf-8") as fh:
                fh.write(f"{status} {rel}\n")

    with cf.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        pending = list(todo)
        running = {}
        while pending or running:
            while pending and len(running) < args.jobs and not (
                    args.budget and time.time() - start > args.budget):
                rel = pending.pop(0)
                running[pool.submit(run_one, rel, args.timeout, not args.no_isolate)] = rel
            if not running:
                break
            finished, _ = cf.wait(running, return_when=cf.FIRST_COMPLETED)
            for fut in finished:
                running.pop(fut)
                rel, kind, status, secs, tail = fut.result()
                record(rel, status)
                print(f"{status.upper():7} {kind:7} {secs:6}s {rel}  {tail if status != 'pass' else ''}",
                      flush=True)
            if args.budget and time.time() - start > args.budget and not running:
                break

    remaining = [f for f in files if f not in skip and f not in results]
    bad = {f: s for f, s in results.items() if f in files and s != "pass"}
    new = {f: s for f, s in bad.items() if f not in known}
    fixed = [f for f in known if f in files and results.get(f) == "pass"]
    print(f"\n{len(files)} files | skipped {sum(f in skip for f in files)} | "
          f"passed {sum(s == 'pass' for f, s in results.items() if f in files)} | "
          f"known failing {sum(f in known for f in bad)} | NEW failing {len(new)} | "
          f"remaining {len(remaining)}")
    for f, s in sorted(new.items()):
        print(f"  NEW {s}: {f}")
    for f in fixed:
        print(f"  now passing (remove from test_expectations.txt): {f}")
    if remaining:
        print("  (budget reached - re-run the same command to continue)")
    return 1 if new else 0


if __name__ == "__main__":
    sys.exit(main())
