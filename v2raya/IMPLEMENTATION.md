# v2rayA watchdog implementation notes

## Scope

This directory contains local tooling for the running v2rayA instance on this host.
The inspected deployment is v2rayA 2.3.3 using the Xray core, with its API and web UI
bound to http://127.0.0.1:2017 and its HTTP proxy listening on http://127.0.0.1:20171.

## Files

- `generate-token.sh` prompts for v2rayA credentials and prints a JWT from
  `POST /api/login`. The token is stored in the repository-root `.env` as
  `V2RAYA_TOKEN`, and `.env` is ignored by Git.
- `watchdog.py` implements the health probe, filter evaluation, ping selection,
  add-then-remove reconnection, and core startup check.
- `watchdog.toml` contains the live configuration. It sets
  `check_interval_sec = 1800` so the service checks the proxy every 30 minutes.
- `v2raya-watchdog.service` is the local user systemd unit that runs the watchdog
  with `/usr/bin/python3` and loads the repository-root `.env`.
- `README.md` documents day-to-day usage and service installation.

## Filter model

The configuration accepts multiple `[[filters]]` tables. Their matches are combined
as a union and deduplicated using the subscription index and server ID. Each filter
can match the subscription remarks, address, or host with `subscription_regex`, filter
server names with `server_include_regex` and `server_exclude_regex`, and optionally
disable case-insensitive matching.

The shipped filter is configured for the `lajiaoyun.xyz` subscription, includes server
names containing `美国`, and excludes names matching `x[34]` case-insensitively. That
exclusion also removes names containing `IEPLx4`. On the inspected subscription the
filter produced 9 entries from the US server list. The pool is rebuilt from
`GET /api/touch` at startup and at each failover, so subscription refreshes and server ID
changes are picked up automatically.

## Health check

The watchdog invokes curl through `http://127.0.0.1:20171` against `http://google.com/`.
A probe passes only when the HTTP response body matches `The document has moved`.
The probe uses an explicit proxy, ignores proxy environment variables inherited by the
service, and has configurable connect and total timeouts. A timeout, a curl error, or
any other body is a failed check.

Failures are counted consecutively. A passing check resets the counter. Once the
counter reaches `fail_threshold` (default `1`), the watchdog starts a failover.

## Failover sequence

1. Read `GET /api/touch` and rebuild the filtered pool.
2. Ping every pool server with `GET /api/pingLatency?whiches=...`.
3. Choose the server with the smallest numeric millisecond latency. Timeout and
   non-numeric results are ignored. If no server returns a valid latency, keep the
   current connection unchanged.
4. Add the selected server with `POST /api/connection` before deleting anything.
   If this request fails, old connections are left untouched.
5. Remove every previous connection for the configured outbound with
   `DELETE /api/connection`. The selected server is preserved, duplicates are avoided,
   and a verification pass retries any leftover connections.
6. Query `GET /api/touch` again. If the core is not running, call `POST /api/v2ray`
   to start it, then verify that exactly the selected server remains connected.

If the selected server is already the only connection, the script does not disconnect
and re-add it. If it is already present among several connections, it skips the duplicate
add and removes the other connections.

## Verification performed

- Mock API and proxy integration tests covered healthy probes, unexpected-body failures,
  timeout classification, selection of the lowest latency, add-before-delete ordering,
  removal of multiple old connections, preserving old connections when adding fails,
  skipping a duplicate add, and starting a stopped core.
- An isolated v2rayA 2.3.3 lite instance was run with a temporary configuration directory
  and custom API and proxy ports. A local mock subscription containing three US server
  entries was imported, an excluded server was connected while the core was stopped, and
  the watchdog was run against that instance. It filtered the pool to two servers, pinged
  them, added the selected server, removed the excluded connection, started Xray, and
  ended with one connection and `running: true`.
- The isolated instance and its child processes were stopped after testing. During
  implementation the live v2rayA process, live ports, and live selected connection were
  not changed by the watchdog tests.

## Deployment

The live configuration uses a 30-minute check interval. To install and start the local
user service:

```bash
mkdir -p ~/.config/systemd/user
ln -sf ~/projects/management/v2raya/v2raya-watchdog.service \
  ~/.config/systemd/user/v2raya-watchdog.service
systemctl --user daemon-reload
systemctl --user enable --now v2raya-watchdog.service
journalctl --user -u v2raya-watchdog.service -f
```

The JWT for the v2rayA API expires after 30 days. Regenerate it with
`./generate-token.sh` and update `.env` when needed.

