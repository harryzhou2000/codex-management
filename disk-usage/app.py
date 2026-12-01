"""Serve the local Disk Atlas GUI. Run with python app.py --help."""
import argparse
import json
import logging
import os
import re
import signal
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import index

STATIC = Path(__file__).with_name("static")
ASSETS = {"/": ("index.html", "text/html"), "/style.css": ("style.css", "text/css"),
          "/app.js": ("app.js", "text/javascript")}
LOOPBACK_HOST = re.compile(r"(?:localhost\.?|127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?", re.ASCII | re.IGNORECASE)


class Monitor:
    def __init__(self, root, cache, interval):
        self.root = root
        self.db_path = cache / "usage.sqlite3"
        info = cache.stat()
        self.excluded = (info.st_dev, info.st_ino)
        self.interval = interval
        self.condition = threading.Condition()
        self.pending = None
        self.stopping = False
        self.next_scan = time.monotonic()
        self.state = dict(active=False, scope=1, folders=0, trail=[], last_full=None, error=None)
        index.initialize(self.db_path, root)
        self.worker = threading.Thread(target=self.run, daemon=True)

    def refresh(self, node):
        with self.condition:
            # Coalesce repeated requests; a queued whole-root scan covers every folder.
            if self.pending != 1:
                self.pending = node if self.pending in (None, node) else 1
            self.condition.notify()

    def status(self):
        with self.condition:
            return dict(self.state, pending=self.pending, interval=self.interval,
                        root=str(self.root), home=self.root == Path.home().resolve())

    def next_job(self):
        with self.condition:
            while not self.stopping:
                if self.next_scan <= time.monotonic():
                    self.pending = None
                    node = 1
                elif self.pending is not None:
                    node, self.pending = self.pending, None
                else:
                    delay = self.next_scan-time.monotonic() if self.interval else None
                    self.condition.wait(delay)
                    continue
                self.state.update(active=True, scope=node, folders=0, trail=[], error=None)
                return node
        return None

    def run(self):
        with closing(index.connect(self.db_path)) as db:
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA temp_store=FILE")
            db.executescript(index.WORK_TABLES)
            while (node := self.next_job()) is not None:
                folders = 0
                try:
                    db.execute("DELETE FROM queue")
                    db.execute("INSERT INTO queue(node) VALUES (?)", (node,))
                    root_fd = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        checkpoint = time.monotonic()

                        def publish(chain):
                            nonlocal checkpoint
                            db.commit()
                            with self.condition:
                                self.state.update(folders=folders, trail=[
                                    dict(id=row["id"], name=index.display(row["name"])) for row in chain
                                ])
                            checkpoint = time.monotonic()

                        while not self.stopping:
                            job = db.execute("SELECT seq,node FROM queue ORDER BY seq LIMIT 1").fetchone()
                            if job is None:
                                break
                            db.execute("DELETE FROM queue WHERE seq=?", (job["seq"],))
                            chain = index.scan(db, root_fd, job["node"], self.excluded, publish)
                            folders += 1
                            if time.monotonic() - checkpoint >= index.PUBLISH_INTERVAL or folders == 1:
                                publish(chain)
                        db.commit()
                    finally:
                        os.close(root_fd)
                    with self.condition:
                        if node == 1 and not self.stopping:
                            self.state["last_full"] = time.time()
                except (OSError, sqlite3.Error) as exc:
                    db.rollback()
                    logging.exception("Scan failed")
                    with self.condition:
                        self.state["error"] = str(exc)
                finally:
                    with self.condition:
                        self.state.update(active=False, folders=folders, trail=[])
                        if node == 1:
                            self.next_scan = time.monotonic()+self.interval if self.interval else float("inf")

    def stop(self):
        with self.condition:
            self.stopping = True
            self.condition.notify()
        self.worker.join()


def handler(monitor):
    class Handler(BaseHTTPRequestHandler):
        def log_request(self, *args):
            pass

        def respond(self, code, body, media="application/json"):
            if media == "application/json":
                body = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", media + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (ConnectionError, BrokenPipeError):
                pass

        def local(self):
            # A tunnel can preserve the browser's local port in the Host header.
            hosts = self.headers.get_all("Host", [])
            if len(hosts) == 1:
                match = LOOPBACK_HOST.fullmatch(hosts[0])
                if match and (match[1] is None or 1 <= int(match[1]) <= 65535):
                    return True
            self.respond(403, {"error": "Open Disk Atlas using a localhost or loopback URL."})
            return False

        def route(self, post=False):
            if not self.local():
                return
            route = urlsplit(self.path)
            if not post and route.path in ASSETS:
                filename, media = ASSETS[route.path]
                return self.respond(200, (STATIC / filename).read_bytes(), media)
            if route.path != ("/api/refresh" if post else "/api/view"):
                return self.respond(404, {"error": "Unknown route"})
            if post and self.headers.get("X-Disk-Atlas") != "refresh":
                return self.respond(403, {"error": "Use the refresh button."})
            query = parse_qs(route.query)
            try:
                node = int(query.get("id", ["1"])[0])
                offset = int(query.get("offset", ["0"])[0])
                if not (1 <= node < 2**63 and 0 <= offset < 2**63):
                    raise ValueError
            except ValueError:
                return self.respond(400, {"error": "Invalid folder or offset"})
            with closing(index.connect(monitor.db_path)) as db:
                db.execute("BEGIN")
                if post:
                    if not db.execute("SELECT 1 FROM nodes WHERE id=? AND kind='folder'", (node,)).fetchone():
                        return self.respond(404, {"error": "Folder is no longer indexed"})
                    monitor.refresh(node)
                    return self.respond(202, {"queued": True})
                folder = index.view(db, node, offset)
                if folder is None:
                    return self.respond(404, {"error": "Folder is no longer indexed"})
                issues = db.execute("SELECT count(*) FROM nodes WHERE issue IS NOT NULL").fetchone()[0]
                examples = []
                for row in db.execute("SELECT id,issue FROM nodes WHERE issue IS NOT NULL LIMIT 25"):
                    parts = [index.display(p["name"]) for p in index.ancestry(db, row["id"])[1:]]
                    examples.append(dict(path=str(monitor.root.joinpath(*parts)), issue=row["issue"]))
                self.respond(200, dict(folder=folder, scan=monitor.status(), issues=issues, examples=examples))

        def do_GET(self):
            self.route()

        def do_POST(self):
            self.route(post=True)
    return Handler


def main():
    parser = argparse.ArgumentParser(description="Inspect allocated disk space in a local web browser.")
    parser.add_argument("--root", type=Path, default=Path.home(), help="scan root (default: home)")
    parser.add_argument("--port", type=int, default=8765, help="loopback port (default: 8765)")
    parser.add_argument("--interval", type=int, default=300,
                        help="seconds after each full pass; 0 for manual refresh only (default: 300)")
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    if not root.is_dir() or args.interval < 0 or not 0 <= args.port <= 65535:
        parser.error("Use an existing directory, a nonnegative interval, and a valid port.")
    def terminate(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    with tempfile.TemporaryDirectory(prefix="disk-atlas-") as temp:
        monitor = Monitor(root, Path(temp), args.interval)
        with ThreadingHTTPServer(("127.0.0.1", args.port), handler(monitor)) as server:
            monitor.worker.start()
            print(f"Disk Atlas · http://127.0.0.1:{server.server_port} · {root}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                monitor.stop()


if __name__ == "__main__":
    main()
