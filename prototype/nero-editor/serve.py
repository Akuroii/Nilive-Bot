#!/usr/bin/env python3
"""Serve the Nero message-editor prototype locally.

The prototype is static: no Flask, no database, no Discord token. It is
served from the REPOSITORY ROOT because it loads the dashboard's real,
unchanged `discord-markdown.js` from `dashboard/static/js/embed/`.

    python prototype/nero-editor/serve.py --port 8123

Then open http://localhost:8123/prototype/nero-editor/index.html
(or http://<your-computer-lan-ip>:8123/... from a phone on the same network).

Nothing in this file is imported by the dashboard.
"""

from __future__ import annotations

import argparse
import functools
import http.server
import os
import socketserver
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ENTRY = "/prototype/nero-editor/index.html"


class Handler(http.server.SimpleHTTPRequestHandler):
    """Quiet static handler rooted at the repository."""

    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".html": "text/html; charset=utf-8",
        ".json": "application/json",
        ".svg": "image/svg+xml",
    }

    def log_message(self, fmt: str, *args) -> None:  # noqa: D102 - quiet by design
        if os.environ.get("NERO_PROTO_VERBOSE") == "1":
            super().log_message(fmt, *args)

    def end_headers(self) -> None:
        # The prototype is local-only; never let a stale draft hide a change.
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> int:
    parser = argparse.ArgumentParser(description="Serve the Nero message-editor prototype.")
    parser.add_argument("--port", type=int, default=8123)
    parser.add_argument("--host", default="0.0.0.0", help="0.0.0.0 exposes it to your LAN (phone testing)")
    args = parser.parse_args()

    if not os.path.isfile(os.path.join(REPO_ROOT, "prototype", "nero-editor", "index.html")):
        print("Run this from a checkout that contains prototype/nero-editor/index.html", file=sys.stderr)
        return 2

    handler = functools.partial(Handler, directory=REPO_ROOT)
    with Server((args.host, args.port), handler) as httpd:
        print(f"Prototype: http://localhost:{args.port}{ENTRY}")
        print(f"Phone (same Wi-Fi): http://<this-computer-ip>:{args.port}{ENTRY}")
        print("Ctrl+C to stop.")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nstopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
