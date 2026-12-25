"""Compatibility shim: the maintained helper lives in ``scripts/phase1_support.py``.

Tests that put the repository root first on ``sys.path`` (the root-level
``test_*.py`` files and a few ``tests/`` files) import ``phase1_support`` and
land here. Rather than keep a second, diverging copy (the old root copy lacked
the Guild-Install-gate fixtures), this module loads the real helper and
re-exports it under the same module name, so ``from phase1_support import X``
behaves identically from every entry point.

Do not add helpers here; edit ``scripts/phase1_support.py``.
"""
import importlib.util as _ilu
import sys as _sys
from pathlib import Path as _Path

_target = _Path(__file__).resolve().parent / "scripts" / "phase1_support.py"
_spec = _ilu.spec_from_file_location(__name__, _target)
_module = _ilu.module_from_spec(_spec)
# Replace this shim in sys.modules *before* executing, so the helper's
# import-time side effects (temp DB, environment) run exactly once.
_sys.modules[__name__] = _module
_spec.loader.exec_module(_module)
