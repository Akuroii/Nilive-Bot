#!/usr/bin/env python3
"""Run Classic and print what each open parity control actually does.

Reuses the server and Discord fakes of verify_message_editor_browser.py.
Usage: CHROMIUM_EXECUTABLE=/path python scripts/observe_classic_behaviour.py
"""
import os, runpy, sys
os.environ["ONLY"] = "observe"
runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), "verify_message_editor_browser.py"), run_name="__main__")
