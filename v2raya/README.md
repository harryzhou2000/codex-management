# v2rayA tooling

## Token generation

`./generate-token.sh` prompts for the v2rayA username and password and prints a JWT.
Store it as `V2RAYA_TOKEN` in the repository-root `.env` file. The file is gitignored.

The token expires after 30 days, so regenerate it and update `.env` when the watchdog
logs authentication errors.

## Failover watchdog

`watchdog.py` monitors the local v2rayA HTTP proxy every `check_interval_sec` seconds by
running curl through `proxy_url` against `probe_url`. A response passes only when its body
matches `probe_body_regex`. Timeouts, curl errors, and unexpected bodies count as failures.
The shipped configuration sets `check_interval_sec = 1800`, which is a 30-minute interval.

After `fail_threshold` consecutive failures (default `1`), the watchdog:

1. Reads `GET /api/touch` and builds the pool from the configured `[[filters]]` entries.
2. Pings every pool server with `GET /api/pingLatency`.
3. Chooses the reachable server with the lowest latency.
4. Adds the selected server with `POST /api/connection` before removing any old server.
5. Removes every previous connection for the configured outbound with
   `DELETE /api/connection`, leaving only the selected server.
6. Starts the v2ray core with `POST /api/v2ray` if it is not running.

Multiple `[[filters]]` entries are combined as a union and deduplicated. Each filter
supports:

- `subscription_regex` against the subscription remarks, address, and host
- `server_include_regex` against the server name
- `server_exclude_regex` against the server name
- `ignore_case` (default `true`)

The default filter selects servers from the subscription matching `lajiaoyun.xyz`, whose
name contains `美国`, and excludes names matching `x3` or `x4` case-insensitively
(`x[34]`). This also excludes names containing `IEPLx4`. Adjust `server_exclude_regex`
if those should stay in the pool.

### Usage

List the current filtered pool without changing anything:

```bash
./watchdog.py --list-pool
```

Run one health-check cycle without mutating v2rayA:

```bash
./watchdog.py --once --dry-run
```

Run continuously in the foreground:

```bash
./watchdog.py
```

Set `V2RAYA_TOKEN` in the environment or repository-root `.env` before running.

### User systemd service

The repository includes `v2raya-watchdog.service` for a local user service. It assumes the
repository is at `~/projects/management` and uses `/usr/bin/python3`. Edit the paths if
needed, then link and start it:

```bash
mkdir -p ~/.config/systemd/user
ln -sf ~/projects/management/v2raya/v2raya-watchdog.service \
  ~/.config/systemd/user/v2raya-watchdog.service
systemctl --user daemon-reload
systemctl --user enable --now v2raya-watchdog.service
journalctl --user -u v2raya-watchdog.service -f
```

To keep the user service running without an active login session, enable lingering for
the user if it is not already enabled:

```bash
loginctl enable-linger "$USER"
```

