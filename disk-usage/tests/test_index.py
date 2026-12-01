import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import index


class DiskIndexTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "home"
        self.root.mkdir()
        self.database = Path(temp.name) / "index.sqlite3"
        index.initialize(self.database, self.root)
        self.db = index.connect(self.database)
        self.addCleanup(self.db.close)
        self.db.executescript(index.WORK_TABLES)

    def walk(self, node=1):
        fd = os.open(self.root, os.O_DIRECTORY)
        try:
            self.db.execute("INSERT INTO queue(node) VALUES (?)", (node,))
            while row := self.db.execute("SELECT * FROM queue ORDER BY seq LIMIT 1").fetchone():
                self.db.execute("DELETE FROM queue WHERE seq=?", (row["seq"],))
                index.scan(self.db, fd, row["node"], None)
            self.db.commit()
        finally:
            os.close(fd)

    def check_total(self):
        du = int(subprocess.check_output(["du", "-x", "-B1", "-s", self.root]).split()[0])
        self.assertEqual(index.view(self.db, 1, 0)["size"], du)
        for row in self.db.execute("SELECT * FROM nodes WHERE kind='folder'"):
            children = self.db.execute("SELECT coalesce(sum(total),0) FROM nodes WHERE parent=?",
                                       (row["id"],)).fetchone()[0]
            self.assertEqual(row["total"], row["blocks"] + children)

    def child(self, name, parent=1):
        return self.db.execute("SELECT id FROM nodes WHERE name=? AND parent=?",
                               (os.fsencode(name), parent)).fetchone()[0]

    def test_changes_propagate_and_unchanged_entries_are_not_rewritten(self):
        nested = self.root / "a" / "b"
        nested.mkdir(parents=True)
        (self.root / "unrelated").mkdir()
        (nested / "data").write_bytes(b"x"*9000)
        with (nested / "sparse").open("wb") as sparse:
            sparse.truncate(10**8)
        os.symlink(self.root, nested / "loop")
        self.walk()
        self.check_total()
        subtree = self.child("a")
        self.db.executescript("""
            CREATE TEMP TABLE changed(id);
            CREATE TEMP TRIGGER log_update AFTER UPDATE ON nodes
            BEGIN INSERT INTO changed VALUES (NEW.id); END;
        """)
        self.walk()
        self.assertEqual(self.db.execute("SELECT count(*) FROM changed").fetchone()[0], 0)
        (nested / "data").write_bytes(b"z"*15000)
        (nested / "sparse").unlink()
        (nested / "dir").mkdir()
        self.walk(subtree)
        self.check_total()
        self.assertNotIn(self.child("unrelated"), [r[0] for r in self.db.execute("SELECT id FROM changed")])
        (nested / "data").unlink()
        (nested / "data").mkdir()
        self.walk(subtree)
        self.check_total()

    def test_hardlink_owner_removal_and_directory_moves(self):
        branches = [self.root / name for name in ("a", "b", "c")]
        for p in branches:
            p.mkdir()
        (branches[0] / "data").write_bytes(b"x"*131072)
        for p in branches[1:]:
            os.link(branches[0] / "data", p / "copy")
        self.walk()
        self.check_total()
        owner = self.db.execute("SELECT parent FROM nodes WHERE hardkey IS NOT NULL AND total>0").fetchone()[0]
        name = self.db.execute("SELECT name FROM nodes WHERE id=?", (owner,)).fetchone()[0]
        shutil.rmtree(self.root / os.fsdecode(name))
        self.walk()
        self.check_total()
        remaining = list(self.root.iterdir())
        remaining[0].rename(self.root / "moved")
        self.walk()
        self.check_total()
        shutil.rmtree(remaining[1])
        self.walk()
        self.check_total()

    def test_ranking_paging_and_unusual_names(self):
        for i in range(75):
            (self.root / str(i)).write_bytes(b"x"*(4096*i))
        with open(os.fsencode(self.root) + b"/bad-\xff\n", "wb") as f:
            f.write(b"x")
        self.walk()
        view = index.view(self.db, 1, 50)
        self.assertEqual((len(view["top"]), len(view["rows"]), view["count"]), (19, 26, 76))
        self.assertEqual(view["size"], view["own"] + view["other"] + sum(r["size"] for r in view["top"]))
        self.assertEqual(view["top"][0]["name"], "74")
        self.check_total()

    def test_interrupted_partial_listing_keeps_unseen_entries(self):
        old = self.root / "old"
        old.write_bytes(b"x" * 4096)
        self.walk()
        old.unlink()
        new = self.root / "new"
        new.write_bytes(b"y" * 8192)
        os.link(new, self.root / "link")
        entries = index.entries

        def interrupted(*args):
            yield from entries(*args)
            raise PermissionError("listing interrupted")

        with patch.object(index, "PUBLISH_INTERVAL", 0), patch.object(index, "entries", interrupted):
            self.walk()
        partial = index.view(self.db, 1, 0)
        self.assertTrue(partial["issue"])
        self.assertEqual({r["name"] for r in partial["rows"]}, {"old", "new", "link"})
        self.assertEqual(sum(r["size"] for r in partial["rows"] if r["name"] != "old"),
                         new.stat().st_blocks * 512)
        self.walk()
        self.assertIsNone(index.view(self.db, 1, 0)["issue"])
        self.check_total()

    @unittest.skipIf(os.geteuid() == 0, "root bypasses permission bits")
    def test_failed_then_recovered_listing(self):
        sub = self.root / "protected"
        sub.mkdir()
        (sub / "payload").write_bytes(b"x"*8192)
        self.walk()
        sub.chmod(0)
        try:
            self.walk()
            view = index.view(self.db, self.child("protected"), 0)
            self.assertTrue(view["issue"])
            self.assertEqual(view["count"], 1)  # preserve last known data
        finally:
            sub.chmod(0o700)
        self.walk()
        self.assertIsNone(index.view(self.db, self.child("protected"), 0)["issue"])
        self.check_total()


if __name__ == "__main__":
    unittest.main()
