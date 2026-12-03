"""
Local dashboard for the Texas State Parks campsite watcher.

    python server.py            # then open http://localhost:8765

Runs a scan in a background thread and serves a park x weekend availability
grid that fills in live as results arrive. Everything is local - no data
leaves your machine except the searches against reserveamerica.com itself.
"""

from __future__ import annotations

import json
import threading
import time
import traceback
import webbrowser
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import parks as parks_mod
from reserveamerica import DEFAULT_WORKERS, SearchError, scan_grid
from watch import BOOKING_WINDOW_MONTHS, load_config, weekend_dates

HERE = Path(__file__).parent
CACHE_PATH = HERE / "dashboard_cache.json"
PORT = 8765


# --------------------------------------------------------------- scan state

class ScanState:
    """Thread-safe container for the in-progress / last-completed scan."""

    def __init__(self) -> None:
        # Reentrant: _save() takes the lock and is sometimes called from code
        # that already holds it.
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_save = 0.0
        self.data: dict = {
            "running": False,
            "done": 0,
            "total": 0,
            "current": "",
            "started": None,
            "finished": None,
            "parks": [],
            "dates": [],
            "cells": {},
            "filters": {},
            "errors": [],
        }
        self._load()

    def _load(self) -> None:
        if CACHE_PATH.exists():
            try:
                cached = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
                cached["running"] = False
                cached["current"] = ""
                self.data = cached
            except (json.JSONDecodeError, OSError):
                pass

    def _save(self, force: bool = False) -> None:
        """Persist the scan. Rate-limited, since worker threads call it often."""
        with self._lock:
            now = time.time()
            if not force and now - self._last_save < 1.0:
                return
            self._last_save = now
            try:
                CACHE_PATH.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
            except OSError:
                pass

    def snapshot(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self.data))

    def update(self, **kw) -> None:
        with self._lock:
            self.data.update(kw)

    def set_cell(self, key: str, value: dict) -> None:
        with self._lock:
            self.data["cells"][key] = value

    def bump(self, current: str) -> None:
        with self._lock:
            self.data["done"] += 1
            self.data["current"] = current

    def add_error(self, msg: str) -> None:
        with self._lock:
            self.data["errors"].append(msg)

    # -- lifecycle --------------------------------------------------------

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def cancel(self) -> None:
        self._cancel.set()

    def start(self, filters: dict) -> bool:
        if self.running:
            return False
        self._cancel.clear()
        self._thread = threading.Thread(target=self._run, args=(filters,), daemon=True)
        self._thread.start()
        return True

    def _run(self, filters: dict) -> None:
        try:
            self._scan(filters)
        except Exception:
            self.add_error(traceback.format_exc())
        finally:
            with self._lock:
                self.data["running"] = False
                self.data["finished"] = datetime.now().isoformat(timespec="seconds")
                self.data["current"] = ""
                self._save(force=True)

    def _scan(self, filters: dict) -> None:
        targets = parks_mod.resolve(filters["parks"])
        dates = weekend_dates(int(filters["year"]), [int(m) for m in filters["months"]],
                              int(filters["arrive_weekday"]))

        with self._lock:
            self.data.update({
                "running": True,
                "done": 0,
                "total": len(targets) * len(dates),
                "started": datetime.now().isoformat(timespec="seconds"),
                "finished": None,
                "errors": [],
                "cells": {},
                "filters": filters,
                "parks": [{"id": pid, "name": name} for pid, name in targets],
                "dates": [d.isoformat() for d in dates],
            })
            self._save(force=True)

        search_kwargs = dict(
            nights=int(filters["nights"]),
            category=filters["category"],
            min_length=int(filters["min_length"]) or None,
            min_amps=int(filters["min_amps"]) or None,
            need_water=bool(filters["need_water"]),
            need_sewer=bool(filters["need_sewer"]),
            pull_through=bool(filters["pull_through"]),
            pets=bool(filters["pets"]),
        )

        def on_cell(pid, name, day, found, error):
            key = f"{pid}|{day.isoformat()}"
            if error:
                self.set_cell(key, {"count": None, "sites": [], "error": error})
                if error != "cancelled":
                    self.add_error(f"{name} {day:%m/%d}: {error}")
            else:
                self.set_cell(key, {"count": len(found),
                                    "total": getattr(found, "total", None),
                                    "sites": [s.to_dict() for s in found],
                                    "error": None})
            self.bump(f"{name} - {day:%b %d}")
            self._save()

        scan_grid(
            targets, dates, search_kwargs,
            workers=int(filters.get("workers", DEFAULT_WORKERS)),
            min_delay=float(filters.get("request_min_delay", 0.4)),
            max_delay=float(filters.get("request_max_delay", 1.0)),
            on_cell=on_cell,
            should_stop=self._cancel.is_set,
        )
        if self._cancel.is_set():
            self.add_error("Scan cancelled.")


STATE = ScanState()


# ------------------------------------------------------------------ handler

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quieter console
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:
        path = urlparse(self.path).path

        if path in ("/", "/index.html"):
            page = HERE / "dashboard.html"
            if not page.exists():
                self._send(500, b"dashboard.html is missing", "text/plain")
                return
            self._send(200, page.read_bytes(), "text/html; charset=utf-8")

        elif path == "/api/state":
            self._json(STATE.snapshot())

        elif path == "/api/parks":
            self._json([{"id": pid, "name": name}
                        for pid, name in sorted(parks_mod.load_parks().items(),
                                                key=lambda kv: kv[1])])

        elif path == "/api/defaults":
            cfg = load_config(HERE / "config.json")
            cfg["booking_horizon"] = (
                date.today() + timedelta(days=BOOKING_WINDOW_MONTHS * 30)).isoformat()
            self._json(cfg)

        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._json({"ok": False, "error": "bad JSON"}, 400)
            return

        if path == "/api/scan":
            if STATE.running:
                self._json({"ok": False, "error": "a scan is already running"}, 409)
                return
            try:
                parks_mod.resolve(payload.get("parks") or [])
            except SystemExit as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            STATE.start(payload)
            self._json({"ok": True})

        elif path == "/api/stop":
            STATE.cancel()
            self._json({"ok": True})

        else:
            self._send(404, b"not found", "text/plain")


class Server(ThreadingHTTPServer):
    """Refuse to start if the port is taken.

    Python enables SO_REUSEADDR by default, and on Windows that lets a second
    process silently bind a port another server already holds - requests then
    land on whichever one happens to answer. Failing loudly is far easier to
    debug than a dashboard that serves stale code.
    """
    allow_reuse_address = False
    daemon_threads = True


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description="Serve the CampWatch dashboard.")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--no-open", action="store_true",
                    help="don't launch a browser window on startup")
    args = ap.parse_args()

    try:
        server = Server(("127.0.0.1", args.port), Handler)
    except OSError as exc:
        print(f"Could not bind port {args.port}: {exc}\n"
              f"Another CampWatch is probably already running - open "
              f"http://localhost:{args.port} , or use --port to pick another.")
        raise SystemExit(1)
    url = f"http://localhost:{args.port}"
    print(f"CampWatch dashboard -> {url}")
    print("Press Ctrl-C to stop.")
    if not args.no_open:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        STATE.cancel()
        server.shutdown()


if __name__ == "__main__":
    main()
