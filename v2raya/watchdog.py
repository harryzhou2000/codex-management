#!/usr/bin/env python3
"""v2rayA proxy health watchdog and filtered server-pool failover.

The script periodically checks the local v2rayA HTTP proxy and, after a
configurable number of consecutive failures, pings the servers selected by
[[filters]] in the config, connects the lowest-latency server first, removes
all previous connections for the configured outbound, and starts the v2ray
core if it is not running.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
LOG = logging.getLogger("v2raya-watchdog")
LATENCY_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*ms\s*$")


class ConfigError(RuntimeError):
    pass


class V2RayAError(RuntimeError):
    pass


@dataclass(frozen=True)
class FilterConfig:
    name: str
    subscription_re: re.Pattern[str]
    include_re: re.Pattern[str] | None
    exclude_re: re.Pattern[str] | None


@dataclass(frozen=True)
class Settings:
    api_base: str
    proxy_url: str
    probe_url: str
    probe_body_re: re.Pattern[str]
    probe_timeout: float
    check_interval: float
    fail_threshold: int
    outbound: str
    curl_bin: str
    api_timeout: float
    ping_timeout: float
    filters: tuple[FilterConfig, ...]


@dataclass(frozen=True)
class PoolEntry:
    sub_index: int
    server_id: int
    name: str
    protocol: str
    address: str
    subscription: str
    outbound: str

    @property
    def key(self) -> tuple[str, int, int, str]:
        return ("subscriptionServer", self.server_id, self.sub_index, self.outbound)

    @property
    def which(self) -> dict[str, Any]:
        return {
            "_type": "subscriptionServer",
            "id": self.server_id,
            "sub": self.sub_index,
            "outbound": self.outbound,
        }


def load_dotenv(path: Path) -> None:
    """Load simple KEY=VALUE entries without overriding the process env."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


def compile_pattern(
    pattern: Any,
    label: str,
    *,
    flags: int = 0,
    default: re.Pattern[str] | None = None,
) -> re.Pattern[str] | None:
    if pattern is None:
        return default
    pattern = str(pattern)
    if pattern == "":
        return default
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise ConfigError(f"invalid regex for {label}: {exc}") from exc


def load_settings(path: Path) -> Settings:
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc

    wd = raw.get("watchdog") or {}
    if not isinstance(wd, dict):
        raise ConfigError("[watchdog] must be a table")

    filters_raw = raw.get("filters") or []
    if not isinstance(filters_raw, list) or not filters_raw:
        raise ConfigError("config requires at least one [[filters]] entry")

    filters: list[FilterConfig] = []
    for index, item in enumerate(filters_raw):
        if not isinstance(item, dict):
            raise ConfigError(f"filters entry {index + 1} must be a table")
        name = str(item.get("name") or f"filter-{index + 1}")
        flags = re.IGNORECASE if bool(item.get("ignore_case", True)) else 0
        filters.append(
            FilterConfig(
                name=name,
                subscription_re=compile_pattern(
                    item.get("subscription_regex", ""),
                    f"{name}.subscription_regex",
                    flags=flags,
                    default=re.compile(".*", flags),
                ),
                include_re=compile_pattern(
                    item.get("server_include_regex", ""),
                    f"{name}.server_include_regex",
                    flags=flags,
                ),
                exclude_re=compile_pattern(
                    item.get("server_exclude_regex", ""),
                    f"{name}.server_exclude_regex",
                    flags=flags,
                ),
            )
        )

    probe_body_re = compile_pattern(
        wd.get("probe_body_regex", "The document has moved"),
        "watchdog.probe_body_regex",
    )
    if probe_body_re is None:
        raise ConfigError("watchdog.probe_body_regex must not be empty")

    try:
        fail_threshold = int(wd.get("fail_threshold", 1))
        probe_timeout = float(wd.get("probe_timeout_sec", 10))
        check_interval = float(wd.get("check_interval_sec", 30))
        api_timeout = float(wd.get("api_timeout_sec", 15))
        ping_timeout = float(wd.get("ping_timeout_sec", 60))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"invalid numeric setting: {exc}") from exc
    if fail_threshold < 1:
        raise ConfigError("watchdog.fail_threshold must be >= 1")
    if min(probe_timeout, check_interval, api_timeout, ping_timeout) <= 0:
        raise ConfigError("timeouts and check interval must be > 0")

    api_base = str(wd.get("api_base", "http://127.0.0.1:2017/api")).rstrip("/")
    if not api_base:
        raise ConfigError("watchdog.api_base must not be empty")
    proxy_url = str(wd.get("proxy_url", "http://127.0.0.1:20171"))
    probe_url = str(wd.get("probe_url", "http://google.com/"))
    outbound = str(wd.get("outbound", "proxy") or "proxy")
    curl_bin = str(wd.get("curl_bin", "curl"))

    return Settings(
        api_base=api_base,
        proxy_url=proxy_url,
        probe_url=probe_url,
        probe_body_re=probe_body_re,
        probe_timeout=probe_timeout,
        check_interval=check_interval,
        fail_threshold=fail_threshold,
        outbound=outbound,
        curl_bin=curl_bin,
        api_timeout=api_timeout,
        ping_timeout=ping_timeout,
        filters=tuple(filters),
    )


def which_key(which: dict[str, Any]) -> tuple[str, int, int, str]:
    try:
        server_id = int(which.get("id", 0))
    except (TypeError, ValueError):
        server_id = 0
    try:
        sub = int(which.get("sub", 0) or 0)
    except (TypeError, ValueError):
        sub = 0
    outbound = str(which.get("outbound") or "proxy")
    return (str(which.get("_type") or ""), server_id, sub, outbound)


def normalize_which(which: dict[str, Any]) -> dict[str, Any]:
    wtype, server_id, sub, outbound = which_key(which)
    return {"_type": wtype, "id": server_id, "sub": sub, "outbound": outbound}


def parse_latency_ms(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    match = LATENCY_RE.match(value)
    if not match:
        return None
    return float(match.group(1))


def server_matches_filter(filter_cfg: FilterConfig, name: str) -> bool:
    if filter_cfg.include_re is not None and not filter_cfg.include_re.search(name):
        return False
    if filter_cfg.exclude_re is not None and filter_cfg.exclude_re.search(name):
        return False
    return True


def build_pool(touch: dict[str, Any], settings: Settings) -> list[PoolEntry]:
    entries: list[PoolEntry] = []
    seen: set[tuple[int, int]] = set()
    subscriptions = touch.get("subscriptions") or []
    for sub_index, subscription in enumerate(subscriptions):
        if not isinstance(subscription, dict):
            continue
        remarks = str(subscription.get("remarks") or "")
        address = str(subscription.get("address") or "")
        host = str(subscription.get("host") or "")
        subscription_text = "\n".join((remarks, address, host))
        matched_filters = [
            filter_cfg
            for filter_cfg in settings.filters
            if filter_cfg.subscription_re.search(subscription_text)
        ]
        if not matched_filters:
            continue
        for server in subscription.get("servers") or []:
            if not isinstance(server, dict):
                continue
            name = str(server.get("name") or "")
            if not any(server_matches_filter(f, name) for f in matched_filters):
                continue
            try:
                server_id = int(server.get("id"))
            except (TypeError, ValueError):
                continue
            key = (sub_index, server_id)
            if key in seen:
                continue
            seen.add(key)
            entries.append(
                PoolEntry(
                    sub_index=sub_index,
                    server_id=server_id,
                    name=name,
                    protocol=str(server.get("net") or ""),
                    address=str(server.get("address") or ""),
                    subscription=remarks,
                    outbound=settings.outbound,
                )
            )
    entries.sort(key=lambda entry: (entry.sub_index, entry.server_id))
    return entries


def connected_for_outbound(touch: dict[str, Any], outbound: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for which in touch.get("connectedServer") or []:
        if not isinstance(which, dict):
            continue
        if str(which.get("outbound") or "proxy") == outbound:
            result.append(which)
    return result


class V2RayAClient:
    def __init__(self, settings: Settings, token: str):
        self.settings = settings
        self.token = token

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        query: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        url = f"{self.settings.api_base}/{path.lstrip('/')}"
        if query:
            url = f"{url}?{urlparse.urlencode(query)}"
        data = None
        headers = {"Authorization": self.token, "Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urlrequest.Request(url, data=data, headers=headers, method=method)
        request_timeout = timeout if timeout is not None else self.settings.api_timeout
        try:
            with urlrequest.urlopen(req, timeout=request_timeout) as response:
                raw = response.read()
        except urlerror.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            raise V2RayAError(
                f"{method} {path} returned HTTP {exc.code}: {detail}"
            ) from exc
        except (urlerror.URLError, TimeoutError, OSError) as exc:
            raise V2RayAError(f"{method} {path} failed: {exc}") from exc
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise V2RayAError(f"{method} {path} returned non-JSON data") from exc
        if not isinstance(payload, dict) or payload.get("code") != "SUCCESS":
            message = payload.get("message") if isinstance(payload, dict) else None
            raise V2RayAError(f"{method} {path} failed: {message or 'unknown error'}")
        return payload.get("data")

    def get_touch(self) -> dict[str, Any]:
        data = self._request("GET", "touch")
        if not isinstance(data, dict) or not isinstance(data.get("touch"), dict):
            raise V2RayAError("GET /touch returned unexpected data")
        return data

    def ping_latency(self, whiches: list[dict[str, Any]]) -> list[dict[str, Any]]:
        whiches_json = json.dumps(whiches, ensure_ascii=False, separators=(",", ":"))
        data = self._request(
            "GET",
            "pingLatency",
            query={"whiches": whiches_json},
            timeout=self.settings.ping_timeout,
        )
        if not isinstance(data, dict) or not isinstance(data.get("whiches"), list):
            raise V2RayAError("GET /pingLatency returned unexpected data")
        return data["whiches"]

    def connect(self, which: dict[str, Any]) -> None:
        self._request("POST", "connection", body=which)

    def disconnect(self, which: dict[str, Any]) -> None:
        self._request("DELETE", "connection", body=which)

    def start_core(self) -> None:
        self._request("POST", "v2ray", body={})


def probe_health(settings: Settings) -> tuple[bool, str]:
    cmd = [
        settings.curl_bin,
        "-sS",
        "--max-time",
        f"{settings.probe_timeout:g}",
        "--connect-timeout",
        f"{settings.probe_timeout:g}",
        "--proxy",
        settings.proxy_url,
        "-w",
        "\n%{http_code}",
        settings.probe_url,
    ]
    env = os.environ.copy()
    for key in (
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "no_proxy",
        "NO_PROXY",
    ):
        env.pop(key, None)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=settings.probe_timeout + 5,
            env=env,
        )
    except FileNotFoundError as exc:
        raise ConfigError(f"curl binary not found: {settings.curl_bin}") from exc
    except subprocess.TimeoutExpired:
        return False, "timeout"
    if proc.returncode == 28:
        return False, "timeout"
    if proc.returncode != 0:
        stderr = proc.stderr.strip().replace("\n", " ")[:200]
        return False, f"curl error rc={proc.returncode}: {stderr}"
    output = proc.stdout
    if "\n" in output:
        body, status = output.rsplit("\n", 1)
    else:
        body, status = "", output
    status = status.strip()
    if not settings.probe_body_re.search(body):
        return False, f"unexpected body (HTTP {status}, {len(body)} bytes)"
    return True, f"HTTP {status}, body matched"


def log_pool(pool: list[PoolEntry]) -> None:
    LOG.info("filtered pool has %d server(s)", len(pool))
    for entry in pool:
        LOG.info(
            "pool: sub[%d] id=%d %s | %s | %s",
            entry.sub_index,
            entry.server_id,
            entry.name,
            entry.protocol,
            entry.address,
        )


def run_failover(client: V2RayAClient, settings: Settings) -> bool:
    state = client.get_touch()
    touch = state.get("touch") or {}
    pool = build_pool(touch, settings)
    log_pool(pool)
    if not pool:
        LOG.warning("failover skipped: filter produced an empty pool")
        return False

    ping_results = client.ping_latency([entry.which for entry in pool])
    by_key = {
        which_key(which): which
        for which in ping_results
        if isinstance(which, dict)
    }
    candidates: list[tuple[float, int, int, PoolEntry]] = []
    for entry in pool:
        result = by_key.get(entry.key)
        latency_text = result.get("pingLatency") if result else None
        latency_ms = parse_latency_ms(latency_text)
        LOG.info(
            "ping: sub[%d] id=%d %s -> %s",
            entry.sub_index,
            entry.server_id,
            entry.name,
            latency_text if latency_text else "MISSING",
        )
        if latency_ms is not None:
            candidates.append((latency_ms, entry.sub_index, entry.server_id, entry))

    if not candidates:
        LOG.error("failover skipped: no pool server returned a valid ping latency")
        return False
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    best_latency, _, _, best = candidates[0]
    LOG.info(
        "selected lowest-latency server: sub[%d] id=%d %s (%gms)",
        best.sub_index,
        best.server_id,
        best.name,
        best_latency,
    )

    current = connected_for_outbound(touch, settings.outbound)
    current_keys = {which_key(which) for which in current}
    LOG.info("current %s connections: %d", settings.outbound, len(current))

    if best.key not in current_keys:
        client.connect(best.which)
        LOG.info("connected new server before removing old connections")
    else:
        LOG.info("selected server is already connected; skipping duplicate add")

    delete_failed = False
    for old_which in current:
        if which_key(old_which) == best.key:
            continue
        try:
            client.disconnect(normalize_which(old_which))
            LOG.info(
                "removed old connection: %s",
                which_key(old_which),
            )
        except V2RayAError as exc:
            delete_failed = True
            LOG.error("failed to remove old connection %s: %s", which_key(old_which), exc)

    state_after = client.get_touch()
    touch_after = state_after.get("touch") or {}
    extras = [
        which
        for which in connected_for_outbound(touch_after, settings.outbound)
        if which_key(which) != best.key
    ]
    if extras:
        LOG.warning("retrying removal of %d leftover connection(s)", len(extras))
        for extra in extras:
            try:
                client.disconnect(normalize_which(extra))
                LOG.info("removed leftover connection: %s", which_key(extra))
            except V2RayAError as exc:
                delete_failed = True
                LOG.error("failed to remove leftover connection %s: %s", which_key(extra), exc)
        state_after = client.get_touch()
        touch_after = state_after.get("touch") or {}

    if not bool(state_after.get("running")):
        LOG.info("v2ray core is not running; starting it")
        client.start_core()
        state_after = client.get_touch()
        touch_after = state_after.get("touch") or {}

    final_connections = connected_for_outbound(touch_after, settings.outbound)
    final_keys = [which_key(which) for which in final_connections]
    running = bool(state_after.get("running"))
    if final_keys == [best.key] and running:
        LOG.info(
            "failover complete: only sub[%d] id=%d is connected and core is running",
            best.sub_index,
            best.server_id,
        )
        return True
    LOG.warning(
        "failover finished with state running=%s %s_connections=%s delete_failed=%s",
        running,
        settings.outbound,
        final_keys,
        delete_failed,
    )
    return False


def run_service(
    settings: Settings,
    client: V2RayAClient,
    *,
    once: bool = False,
    dry_run: bool = False,
) -> int:
    stop_event = threading.Event()

    def handle_signal(signum: int, _frame: Any) -> None:
        LOG.info("received signal %s; stopping", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    LOG.info(
        "watchdog starting: api=%s proxy=%s probe=%s threshold=%d interval=%gs dry_run=%s",
        settings.api_base,
        settings.proxy_url,
        settings.probe_url,
        settings.fail_threshold,
        settings.check_interval,
        dry_run,
    )
    try:
        initial_state = client.get_touch()
        log_pool(build_pool(initial_state.get("touch") or {}, settings))
    except V2RayAError as exc:
        LOG.error("initial API query failed: %s", exc)

    consecutive_failures = 0
    last_result_ok = True
    while not stop_event.is_set():
        healthy, detail = probe_health(settings)
        if healthy:
            if consecutive_failures:
                LOG.info(
                    "proxy health recovered after %d failure(s): %s",
                    consecutive_failures,
                    detail,
                )
            else:
                LOG.debug("proxy health check passed: %s", detail)
            consecutive_failures = 0
            last_result_ok = True
        else:
            consecutive_failures += 1
            LOG.warning(
                "proxy health check failed (%d/%d): %s",
                consecutive_failures,
                settings.fail_threshold,
                detail,
            )
            if consecutive_failures >= settings.fail_threshold:
                LOG.info("failure threshold reached; running failover")
                if dry_run:
                    try:
                        state = client.get_touch()
                        pool = build_pool(state.get("touch") or {}, settings)
                        log_pool(pool)
                    except V2RayAError as exc:
                        LOG.error("dry-run API query failed: %s", exc)
                    LOG.info("dry-run: skipping ping, connect, disconnect, and core start")
                    last_result_ok = False
                else:
                    try:
                        last_result_ok = run_failover(client, settings)
                    except V2RayAError as exc:
                        LOG.error("failover failed: %s", exc)
                        last_result_ok = False
                consecutive_failures = 0

        if once:
            break
        stop_event.wait(settings.check_interval)

    return 0 if last_result_ok else 1


def print_pool(pool: list[PoolEntry]) -> None:
    for entry in pool:
        print(
            f"sub[{entry.sub_index}] id={entry.server_id} "
            f"{entry.name} | {entry.protocol} | {entry.address}"
        )
    print(f"total: {len(pool)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Monitor v2rayA proxy health and fail over within a filtered server pool."
    )
    parser.add_argument(
        "--config",
        default=str(SCRIPT_DIR / "watchdog.toml"),
        help="path to TOML config (default: watchdog.toml next to this script)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="run one health-check cycle and exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="do not call ping/connect/disconnect/start endpoints",
    )
    parser.add_argument(
        "--list-pool",
        action="store_true",
        help="print the filtered pool from GET /api/touch and exit",
    )
    parser.add_argument("--verbose", action="store_true", help="enable debug logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stderr,
    )
    try:
        load_dotenv(REPO_ROOT / ".env")
        settings = load_settings(Path(args.config))
        token = os.environ.get("V2RAYA_TOKEN", "").strip()
        if not token:
            raise ConfigError(
                "V2RAYA_TOKEN is not set; export it or place it in the repository .env"
            )
        client = V2RayAClient(settings, token)
        if args.list_pool:
            state = client.get_touch()
            pool = build_pool(state.get("touch") or {}, settings)
            print_pool(pool)
            return 0
        return run_service(settings, client, once=args.once, dry_run=args.dry_run)
    except (ConfigError, V2RayAError) as exc:
        LOG.error("%s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

