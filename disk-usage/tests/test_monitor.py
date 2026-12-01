import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from app import Monitor, ThreadingHTTPServer, handler
import index


class MonitorTest(unittest.TestCase):
    def launch(self, interval):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "root"
        cache = self.root / "private-index"
        cache.mkdir(parents=True)
        for name in ("left", "right"):
            (self.root / name).mkdir()
        monitor = Monitor(self.root, cache, interval)
        monitor.worker.start()
        self.addCleanup(monitor.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler(monitor))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.client = build_opener(ProxyHandler({}))
        return self.wait_for(lambda result: result["scan"]["last_full"] is not None)

    def get(self, node=1):
        with self.client.open(self.base + f"/api/view?id={node}", timeout=3) as res:
            return json.load(res)

    def wait_for(self, predicate):
        end = time.monotonic() + 8
        while time.monotonic() < end:
            result = self.get()
            if predicate(result):
                return result
            time.sleep(.025)
        self.fail("Scan did not reach expected state")

    def refresh(self, node):
        req = Request(self.base + f"/api/refresh?id={node}", method="POST",
                      headers={"X-Disk-Atlas": "refresh"})
        with self.client.open(req, timeout=3) as res:
            self.assertEqual(res.status, 202)

    def test_manual_subtree_only_and_private_index_exclusion(self):
        initial = self.launch(0)["folder"]
        self.assertEqual(initial["count"], 2)
        children = {r["name"]: r for r in initial["rows"]}
        left = children["left"]["id"]
        for name in ("left", "right"):
            (self.root / name / "new").write_bytes(b"x" * 16384)
        self.refresh(left)
        self.wait_for(lambda r: not r["scan"]["active"] and r["folder"]["size"] > initial["size"])
        self.assertEqual(self.get(left)["folder"]["count"], 1)
        self.assertEqual(self.get(children["right"]["id"])["folder"]["count"], 0)

    def test_view_updates_before_listing_finishes(self):
        root = self.launch(0)["folder"]
        left = next(r["id"] for r in root["rows"] if r["name"] == "left")
        folder = self.root / "left"
        old = folder / "old"
        old.write_bytes(b"x" * 8192)
        self.refresh(left)
        before = self.wait_for(lambda r: not r["scan"]["active"] and r["folder"]["size"] > root["size"])
        old.unlink()
        new = folder / "new"
        new.write_bytes(b"y" * 65536)

        published = threading.Event()
        resume = threading.Event()
        entries = index.entries

        def slow_listing(fd, device, excluded):
            yield from entries(fd, device, excluded)
            published.set()
            resume.wait(5)

        with patch.object(index, "PUBLISH_INTERVAL", 0), patch.object(index, "entries", slow_listing):
            self.refresh(left)
            try:
                self.assertTrue(published.wait(3))
                partial = self.get(left)
                self.assertTrue(partial["scan"]["active"])
                self.assertEqual(partial["scan"]["trail"][-1]["id"], left)
                self.assertEqual({r["name"] for r in partial["folder"]["rows"]}, {"old", "new"})
                self.assertEqual(self.get()["folder"]["size"] - before["folder"]["size"],
                                 new.stat().st_blocks * 512)
            finally:
                resume.set()
            self.wait_for(lambda r: not r["scan"]["active"])
        final = self.get(left)["folder"]
        self.assertEqual([r["name"] for r in final["rows"]], ["new"])
        self.assertEqual(final["size"], (folder.stat().st_blocks + new.stat().st_blocks) * 512)

    def test_forwarded_loopback_port(self):
        self.launch(0)
        for host in ("localhost:56164", "127.0.0.1:56164", "[::1]:56164", "localhost"):
            with self.subTest(host=host):
                request = Request(self.base + "/api/view", headers={"Host": host})
                with self.client.open(request, timeout=3) as res:
                    self.assertEqual(json.load(res)["folder"]["id"], 1)
        for host in ("example.org:56164", "localhost.example.org", "localhost:65536"):
            with self.subTest(host=host):
                request = Request(self.base + "/", headers={"Host": host})
                with self.assertRaises(HTTPError) as error:
                    self.client.open(request, timeout=3)
                self.assertEqual(error.exception.code, 403)
                error.exception.close()

    def test_automatic_refresh_detects_in_place_growth(self):
        initial = self.launch(1)
        path = self.root / "left" / "growing"
        path.write_bytes(b"a" * 8192)
        added = self.wait_for(lambda r: r["folder"]["size"] > initial["folder"]["size"])
        path.write_bytes(b"b" * 32768)
        self.wait_for(lambda r: r["folder"]["size"] > added["folder"]["size"])


if __name__ == "__main__":
    unittest.main()
