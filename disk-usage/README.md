# Disk Atlas

A local, read-only disk usage explorer for Linux. Open a folder in the treemap to see which of its children occupies the most disk space. The ranked table includes every entry, including empty files and folders too small to label on the map.

## Run

From the repository root:

```sh
uv run --directory disk-usage python app.py
```

Open **http://127.0.0.1:8765**. The initial scan starts at your home directory and publishes results while it runs. Use Ctrl+C to stop. Python 3.10+ and its standard library are sufficient. You can also launch it directly:

```sh
python3 disk-usage/app.py --root /path/to/inspect --port 8766 --interval 600
```

The interval is in seconds. Set it to `0` for an initial scan followed by manual refreshes. Port `0` chooses an available port and prints the URL. The server binds to IPv4 loopback. When using port forwarding, open the localhost URL supplied by the forwarder. All assets are served locally.

## Explore and refresh

- Tile area shows allocated space. Select a folder to drill down. Use the breadcrumb trail or the browser’s Back and Forward buttons to navigate.
- Each level gives the 19 largest entries individual tiles. **Other** represents rank 20 onward and takes you to the first grouped entry in the table. The table has 50 entries per page. Select a file to see its exact allocated byte count.
- **Refresh folder** reconciles the displayed subtree and updates its ancestors. From the root, it requests a full pass. One scanner handles requests in sequence. A refresh requested during a pass queues behind it, and repeated requests coalesce.
- During a scan, the open map and table update in place as measurements arrive. The map outlines the branch being checked and shows its path underneath. Slow directory listings publish entries in batches. Previously indexed entries remain visible until a complete listing confirms their removal.
- A full pass runs again five minutes after the previous full pass finishes. Each pass checks metadata breadth-first, including hidden entries. The scanner compares one directory listing at a time, applies additions, removals and size changes, and propagates byte differences up the tree. Readers see committed batches during the scan. Totals during a pass can contain measurements taken at different times.
- Inaccessible paths appear above the map. A failed directory listing retains its last known children and marks that folder incomplete. Newly inaccessible folders have only their known metadata allocation. The warning shows a count and up to 25 paths.

## Accounting and storage

Sizes use POSIX allocated blocks (`st_blocks × 512`), including directory metadata. Each treemap divides the space occupied by the children. The directory’s own allocation appears below it. Hard-linked entries share one allocation, credited to one indexed name. Sparse files contribute the blocks they actually occupy. The scanner stays on the root device and inspects symlink entries without following their targets. Reflinked or compressed files follow the filesystem’s reported block accounting.

The monitor uses periodic metadata scans so edits to file contents are detected even when the parent directory timestamp stays unchanged. This avoids installing a filesystem watch per directory or relying on complete event delivery. Automatic passes revisit every accessible entry. A manual subtree scan limits that work to the selected branch. Changes elsewhere, including moves or hard links crossing the branch boundary, settle on the next full pass.

A private, temporary SQLite database holds the complete index on disk, including file names and sizes at every depth. Python streams directory entries into a staging table. The traversal queue also lives in SQLite. The browser receives one directory’s top entries and one page of rows. Index storage grows with entry count. The system temporary directory must have sufficient space and can be selected with `TMPDIR`. The scanner excludes its own temporary directory. A clean exit removes the index, and the next launch builds a fresh one.

## Verify

```sh
cd disk-usage
uv run --offline python -m unittest discover -s tests -v
```

The tests compare fixture totals with GNU `du -x -B1 -s` and exercise incremental ancestor updates, no-op passes, hard-link ownership transfers, sparse files, directory replacement, permission recovery and ranking.
