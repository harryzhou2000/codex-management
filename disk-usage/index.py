"""A disk-backed index of allocated bytes on a single POSIX filesystem."""
import os
import sqlite3
import stat
import time
from collections import Counter
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent INTEGER REFERENCES nodes(id) ON DELETE CASCADE,
    name BLOB NOT NULL, kind TEXT NOT NULL,
    blocks INTEGER NOT NULL, total INTEGER NOT NULL,
    hardkey TEXT, issue TEXT,
    UNIQUE(parent, name)
);
CREATE INDEX ranked ON nodes(parent, total DESC, name);
CREATE INDEX links ON nodes(hardkey, id) WHERE hardkey IS NOT NULL;
CREATE INDEX problems ON nodes(id) WHERE issue IS NOT NULL;
"""
WORK_TABLES = """
CREATE TEMP TABLE observed (
    name BLOB PRIMARY KEY, kind TEXT, blocks INTEGER, hardkey TEXT, issue TEXT
) WITHOUT ROWID;
CREATE TEMP TABLE seen (name BLOB PRIMARY KEY) WITHOUT ROWID;
CREATE TEMP TABLE affected (hardkey TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TEMP TABLE queue (seq INTEGER PRIMARY KEY, node INTEGER);
CREATE TEMP TABLE removed AS SELECT id,kind,hardkey,total FROM nodes WHERE 0;
CREATE TEMP TABLE added AS SELECT * FROM observed WHERE 0;
"""
ANCESTORS = """
WITH RECURSIVE chain(id, parent, name, depth) AS (
    SELECT id, parent, name, 0 FROM nodes WHERE id=?
    UNION ALL
    SELECT n.id, n.parent, n.name, c.depth+1
    FROM nodes n JOIN chain c ON n.id=c.parent
)
"""

def connect(path):
    db = sqlite3.connect(path, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA cache_size=-4096")
    return db


def initialize(path, root):
    with connect(path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        size = root.stat().st_blocks * 512
        db.execute("INSERT INTO nodes VALUES (1,NULL,?,'folder',?,?,NULL,NULL)",
                   (os.fsencode(root.name or "/"), size, size))
    db.close()


def ancestry(db, node):
    return db.execute(ANCESTORS + "SELECT id,name FROM chain ORDER BY depth DESC", (node,)).fetchall()


@contextmanager
def open_folder(root_fd, parts):
    """Open every component relative to its parent without following symlinks."""
    fd = os.dup(root_fd)
    try:
        root_stat = os.fstat(fd)
        visited = {root_stat.st_ino}
        for part in parts:
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_dev != root_stat.st_dev or info.st_ino in visited:
                raise OSError("Mount boundary or directory cycle")
            visited.add(info.st_ino)
        yield fd
    finally:
        os.close(fd)


def entries(fd, device, excluded):
    with os.scandir(fd) as listing:
        for entry in listing:
            name = os.fsencode(entry.name)
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as exc:
                yield name, "unknown", 0, None, exc.strerror
                continue
            if info.st_dev != device or (info.st_dev, info.st_ino) == excluded:
                continue
            mode = info.st_mode
            if stat.S_ISDIR(mode):
                kind = "folder"
            elif stat.S_ISREG(mode):
                kind = "file"
            elif stat.S_ISLNK(mode):
                kind = "link"
            else:
                kind = "special"
            key = str(info.st_ino) if kind != "folder" and info.st_nlink > 1 else None
            yield name, kind, info.st_blocks * 512, key, None


def note_removed_links(db, node, kind, key):
    if kind == "folder":
        db.execute("""
            WITH RECURSIVE branch(id) AS (
                SELECT ? UNION ALL SELECT n.id FROM nodes n JOIN branch b ON n.parent=b.id
            )
            INSERT OR IGNORE INTO affected SELECT hardkey FROM nodes JOIN branch USING(id)
            WHERE hardkey IS NOT NULL
        """, (node,))
    elif key is not None:
        db.execute("INSERT OR IGNORE INTO affected VALUES (?)", (key,))


def reconcile(db, parent, own, complete):
    """Apply measured entries. Only a complete listing can establish deletions."""
    deltas = Counter()
    db.execute("DELETE FROM affected")
    old_own = db.execute("SELECT blocks FROM nodes WHERE id=?", (parent,)).fetchone()[0]
    deltas[parent] += own - old_own
    db.execute("""UPDATE nodes SET blocks=?,issue=CASE WHEN ? THEN NULL ELSE issue END
                  WHERE id=? AND (blocks!=? OR (? AND issue IS NOT NULL))""",
               (own, complete, parent, own, complete))

    # Stage removals before editing the table being iterated.
    db.execute("DELETE FROM removed")
    db.execute("""INSERT INTO removed SELECT n.id,n.kind,n.hardkey,n.total
                  FROM observed o CROSS JOIN nodes n ON n.parent=? AND n.name=o.name
                  WHERE n.kind!=o.kind""", (parent,))
    if complete:
        db.execute("""INSERT INTO removed SELECT id,kind,hardkey,total FROM nodes n
                      WHERE parent=? AND name NOT IN (SELECT name FROM seen)
                      AND name NOT IN (SELECT name FROM observed)""", (parent,))
    for old in db.execute("SELECT * FROM removed"):
        note_removed_links(db, old["id"], old["kind"], old["hardkey"])
        deltas[parent] -= old["total"]
        db.execute("DELETE FROM nodes WHERE id=?", (old["id"],))

    # Most entries are ordinary new files during the first traversal. Insert in bulk.
    db.execute("DELETE FROM added")
    db.execute("""INSERT INTO added SELECT o.* FROM observed o WHERE NOT EXISTS
                  (SELECT 1 FROM nodes n WHERE n.parent=? AND n.name=o.name)""", (parent,))
    db.execute("INSERT OR IGNORE INTO affected SELECT hardkey FROM added WHERE hardkey IS NOT NULL")
    deltas[parent] += db.execute(
        "SELECT coalesce(sum(blocks),0) FROM added WHERE hardkey IS NULL").fetchone()[0]

    changed = db.execute("""
        SELECT n.id,n.blocks,n.total,n.hardkey,o.blocks AS measured,o.hardkey AS newkey,o.issue
        FROM observed o CROSS JOIN nodes n ON n.parent=? AND n.name=o.name
        WHERE o.blocks!=n.blocks OR o.hardkey IS NOT n.hardkey
           OR (n.kind!='folder' AND o.issue IS NOT n.issue)
    """, (parent,))
    for row in changed:
        for key in (row["hardkey"], row["newkey"]):
            if key is not None:
                db.execute("INSERT OR IGNORE INTO affected VALUES (?)", (key,))
        # Keep descendant totals on a directory whose own allocation changed.
        if row["newkey"] is None:
            old_credit = row["blocks"] if row["hardkey"] is None else row["total"]
            delta = row["measured"] - old_credit
        else:
            delta = -row["total"]
        deltas[parent] += delta
        db.execute("""UPDATE nodes SET blocks=?,total=total+?,hardkey=?,
                      issue=CASE WHEN kind='folder' THEN issue ELSE ? END WHERE id=?""",
                   (row["measured"], delta, row["newkey"], row["issue"], row["id"]))
    db.execute("""INSERT INTO nodes(parent,name,kind,blocks,total,hardkey,issue)
                  SELECT ?,name,kind,blocks,iif(hardkey IS NULL,blocks,0),hardkey,issue
                  FROM added""", (parent,))

    # A hard-linked inode has exactly one credited name, including across folders.
    # Reassign credit if its owner disappeared or lost its last extra link.
    credits = db.execute("""
        SELECT n.id,n.parent,n.total,
            CASE WHEN n.id=(SELECT min(m.id) FROM nodes m WHERE m.hardkey=a.hardkey)
                 THEN n.blocks ELSE 0 END AS credit
        FROM affected a CROSS JOIN nodes n ON n.hardkey=a.hardkey
        WHERE credit!=n.total
    """)
    for link in credits:
        deltas[link["parent"]] += link["credit"] - link["total"]
        db.execute("UPDATE nodes SET total=? WHERE id=?", (link["credit"], link["id"]))
    for node, delta in deltas.items():
        if delta:
            db.execute(ANCESTORS + "UPDATE nodes SET total=total+? WHERE id IN (SELECT id FROM chain)",
                       (node, delta))


PUBLISH_INTERVAL = 0.4


def listing_batches(db, records):
    """Stage bounded chunks, yielding partial listings only when enumeration is slow."""
    insert = "INSERT OR REPLACE INTO observed VALUES (?,?,?,?,?)"
    db.execute("DELETE FROM observed")
    db.execute("DELETE FROM seen")
    deadline = time.monotonic() + PUBLISH_INTERVAL
    buffer = []
    for record in records:
        buffer.append(record)
        publish = time.monotonic() >= deadline
        if publish or len(buffer) >= 256:
            db.executemany(insert, buffer)
            buffer.clear()
        if publish:
            db.execute("INSERT OR IGNORE INTO seen SELECT name FROM observed")
            yield False
            db.execute("DELETE FROM observed")
            deadline = time.monotonic() + PUBLISH_INTERVAL
    db.executemany(insert, buffer)
    yield True


def scan(db, root_fd, node, excluded, publish=None):
    chain = ancestry(db, node)
    if not chain:
        return chain
    try:
        with open_folder(root_fd, (row["name"] for row in chain[1:])) as fd:
            info = os.fstat(fd)
            for complete in listing_batches(db, entries(fd, info.st_dev, excluded)):
                reconcile(db, node, info.st_blocks * 512, complete)
                if not complete and publish:
                    publish(chain)
    except OSError as exc:
        # A failed listing cannot establish which former entries still exist.
        db.execute("UPDATE nodes SET issue=? WHERE id=?", (exc.strerror or str(exc), node))
        return chain
    db.execute("INSERT INTO queue(node) SELECT id FROM nodes WHERE parent=? AND kind='folder'", (node,))
    return chain


def display(raw):
    return raw.decode(errors="replace")


def view(db, node, offset):
    folder = db.execute("SELECT * FROM nodes WHERE id=? AND kind='folder'", (node,)).fetchone()
    if folder is None:
        return None
    count = db.execute("SELECT count(*) FROM nodes WHERE parent=?", (node,)).fetchone()[0]
    order = "FROM nodes WHERE parent=? ORDER BY total DESC,name LIMIT ? OFFSET ?"
    def items(limit, start):
        return [dict(id=r["id"], name=display(r["name"]), kind=r["kind"], size=r["total"],
                     issue=r["issue"], shared=r["hardkey"] is not None and r["total"]==0 and r["blocks"]>0)
                for r in db.execute("SELECT * " + order, (node, limit, start))]
    top = items(19, 0)
    offset = min(offset, max(0, (count-1)//50*50))
    return dict(id=node, name=display(folder["name"]), size=folder["total"], own=folder["blocks"],
                count=count, issue=folder["issue"], top=top, offset=offset, rows=items(50, offset),
                other=max(0, folder["total"]-folder["blocks"]-sum(r["size"] for r in top)),
                crumbs=[dict(id=r["id"], name=display(r["name"])) for r in ancestry(db, node)])
