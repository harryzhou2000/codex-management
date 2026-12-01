#!/home/harry/anaconda3/envs/torch/bin/python
"""Occupy one CUDA device with random data and keep filling new gaps.

Every allocation is filled with random bytes before it is held. The script
starts with --chunk-mib allocations, halves the request when CUDA reports OOM,
and keeps trying down to one byte by default so the final gap is filled as far
as the allocator allows. During the hold it polls for newly freed memory and
tries to grab that too. By default it holds until interrupted.

Examples:
    ./occupy_gpu_memory.py --device 1
    ./occupy_gpu_memory.py --device 1 --reserve-mib 1024
    ./occupy_gpu_memory.py --device 1 --cycles 0 --hold-seconds 60

Uses the existing conda environment:
    /home/harry/anaconda3/envs/torch  (PyTorch 2.11.0+cu130)
"""
from __future__ import annotations

import argparse
import math
import signal
import sys
import threading
import time
from typing import Any

_GIB = 1024 ** 3
_STOP = threading.Event()


def _handle_stop(_signum: int, _frame: Any) -> None:
    _STOP.set()


def _gib(value: int) -> str:
    return f"{value / _GIB:.2f} GiB"


def _log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return value


def _non_negative_int(raw: str) -> int:
    value = int(raw)
    if value < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return value


def _non_negative_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value) or value < 0.0:
        raise argparse.ArgumentTypeError("must be a finite, non-negative number")
    return value


def _hold_seconds(raw: str) -> float:
    value = float(raw)
    if math.isnan(value) or value < 0.0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return value


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Occupy free memory on one CUDA device with random data, "
            "filling new gaps while holding."
        ),
        epilog=(
            "This starves other CUDA processes on the selected device. "
            "Running it while a shared service uses that GPU can make the "
            "service fail its next allocation."
        ),
    )
    parser.add_argument(
        "--device", type=int, default=0, help="CUDA ordinal (default: 0)"
    )
    parser.add_argument(
        "--cycles",
        type=int,
        default=1,
        help="fill/hold/release cycles; 0 repeats until interrupted (default: 1)",
    )
    parser.add_argument(
        "--chunk-mib",
        type=_positive_int,
        default=512,
        help="initial allocation size in MiB (default: 512)",
    )
    parser.add_argument(
        "--min-chunk-mib",
        type=_non_negative_int,
        default=0,
        help="smallest allocation attempted; 0 means one byte (default: 0)",
    )
    parser.add_argument(
        "--reserve-mib",
        type=_non_negative_int,
        default=0,
        help="free memory to leave untouched in MiB (default: 0)",
    )
    parser.add_argument(
        "--hold-seconds",
        type=_hold_seconds,
        default=math.inf,
        help="seconds to hold; inf holds until interrupted (default: inf)",
    )
    parser.add_argument(
        "--topup-interval",
        type=_non_negative_float,
        default=2.0,
        help=(
            "seconds between attempts to grab newly free memory; "
            "0 disables (default: 2)"
        ),
    )
    parser.add_argument(
        "--cooldown-seconds",
        type=_non_negative_float,
        default=5.0,
        help="seconds between cycles (default: 5)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="optional CUDA random seed for the fill data",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the plan without importing torch or touching the GPU",
    )
    args = parser.parse_args()
    if args.device < 0:
        parser.error("--device must be 0 or greater")
    if args.cycles < 0:
        parser.error("--cycles must be 0 or greater")
    if args.min_chunk_mib > args.chunk_mib:
        parser.error("--min-chunk-mib cannot exceed --chunk-mib")
    return args


def _print_plan(args: argparse.Namespace) -> None:
    cycles = "until interrupted" if args.cycles == 0 else str(args.cycles)
    hold = (
        "until interrupted"
        if math.isinf(args.hold_seconds)
        else f"{args.hold_seconds:g}s"
    )
    topup = (
        "disabled"
        if args.topup_interval == 0.0
        else f"every {args.topup_interval:g}s"
    )
    seed = "random" if args.seed is None else str(args.seed)
    min_chunk = (
        "1 byte" if args.min_chunk_mib == 0 else f"{args.min_chunk_mib} MiB"
    )
    target_free = "0 B" if args.reserve_mib == 0 else f"{args.reserve_mib} MiB"
    _log(
        f"plan: device={args.device}, cycles={cycles}, "
        f"chunk={args.chunk_mib} MiB, min-chunk={min_chunk}, "
        f"target-free={target_free}, hold={hold}, top-up={topup}, "
        f"seed={seed}"
    )


def _wait(seconds: float) -> None:
    if seconds <= 0.0:
        return
    deadline = time.monotonic() + seconds
    while not _STOP.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return
        _STOP.wait(min(remaining, 0.5))


def _allocate_gap(
    torch: Any,
    device: Any,
    args: argparse.Namespace,
    held: list[Any],
    verbose: bool,
) -> tuple[int, int, int]:
    base_chunk = args.chunk_mib * 1024 ** 2
    min_chunk = max(1, args.min_chunk_mib * 1024 ** 2)
    reserve = args.reserve_mib * 1024 ** 2
    target = "0 B" if reserve == 0 else _gib(reserve)
    floor = "1 byte" if min_chunk == 1 else _gib(min_chunk)
    free_bytes, total_bytes = torch.cuda.mem_get_info(device)
    if verbose:
        _log(
            f"free {_gib(free_bytes)} of {_gib(total_bytes)}; "
            f"target free {target}; probing down to {floor}"
        )
    if free_bytes - reserve < min_chunk:
        return 0, 0, free_bytes

    chunk = base_chunk
    min_retry_done = False
    added = 0
    count = 0
    started = time.monotonic()
    next_report = 4 * _GIB
    while not _STOP.is_set():
        free_now, _ = torch.cuda.mem_get_info(device)
        available = free_now - reserve
        if available < min_chunk:
            break
        size = min(chunk, available)
        if size < min_chunk:
            break
        try:
            tensor = torch.empty(size, dtype=torch.uint8, device=device)
        except torch.OutOfMemoryError:
            try:
                torch.cuda.empty_cache()
            except RuntimeError:
                pass
            if chunk <= min_chunk:
                if not min_retry_done:
                    min_retry_done = True
                    if verbose:
                        _log(
                            f"CUDA OOM at {_gib(size)}; "
                            "cache emptied, retrying the smallest request"
                        )
                    continue
                if verbose:
                    _log(
                        f"CUDA OOM at {_gib(size)}; "
                        "the remaining gap is not allocatable"
                    )
                break
            chunk = max(min_chunk, chunk // 2)
            if verbose:
                _log(f"CUDA OOM at {_gib(size)}; retrying at {_gib(chunk)}")
            continue
        except RuntimeError as exc:
            if verbose:
                _log(f"allocation failed at {_gib(size)}: {exc}")
            break
        try:
            tensor.random_()
        except RuntimeError as exc:
            del tensor
            if verbose:
                _log(f"random fill failed at {_gib(size)}: {exc}")
            break
        held.append(tensor)
        added += size
        count += 1
        if added >= next_report:
            free_after, _ = torch.cuda.mem_get_info(device)
            _log(
                f"allocated {_gib(added)} in {count} chunks; "
                f"free {_gib(free_after)}"
            )
            next_report += 4 * _GIB

    if count:
        torch.cuda.synchronize(device)
    free_after, _ = torch.cuda.mem_get_info(device)
    if verbose:
        elapsed = time.monotonic() - started
        _log(
            f"filled {_gib(added)} with random bytes in {count} chunks "
            f"in {elapsed:.1f}s; free now {_gib(free_after)}; "
            f"target {target}"
        )
    return added, count, free_after


def _hold_with_topups(
    torch: Any,
    device: Any,
    args: argparse.Namespace,
    held: list[Any],
    allocated: int,
) -> int:
    if math.isinf(args.hold_seconds):
        deadline = math.inf
        hold_text = "until interrupted"
    else:
        deadline = time.monotonic() + args.hold_seconds
        hold_text = f"{args.hold_seconds:g}s"

    if args.topup_interval == 0.0:
        _log(f"holding {_gib(allocated)} {hold_text}; top-ups disabled")
        _wait(args.hold_seconds)
        return allocated

    _log(
        f"holding {_gib(allocated)} {hold_text}; "
        f"top-up every {args.topup_interval:g}s"
    )
    next_topup = time.monotonic() + args.topup_interval
    while not _STOP.is_set():
        now = time.monotonic()
        if now >= deadline:
            break
        wait_until = min(deadline, next_topup)
        _wait(wait_until - now)
        if _STOP.is_set():
            break
        now = time.monotonic()
        if now < next_topup:
            break
        delta, count, free_after = _allocate_gap(
            torch, device, args, held, verbose=False
        )
        if delta:
            allocated += delta
            _log(
                f"top-up: grabbed {_gib(delta)} in {count} chunks; "
                f"held {_gib(allocated)}; free {_gib(free_after)}"
            )
        next_topup = time.monotonic() + args.topup_interval
    return allocated


def _release(torch: Any, held: list[Any]) -> None:
    held.clear()
    try:
        torch.cuda.empty_cache()
    except RuntimeError as exc:
        print(f"warning: could not empty the CUDA cache: {exc}", file=sys.stderr)


def main() -> int:
    args = _parse_args()
    if args.dry_run:
        _print_plan(args)
        return 0

    try:
        import torch
    except ImportError as exc:
        print(f"PyTorch is unavailable in this interpreter: {exc}", file=sys.stderr)
        return 2

    if not torch.cuda.is_available():
        print("CUDA is not available to this PyTorch build.", file=sys.stderr)
        return 2
    device_count = torch.cuda.device_count()
    if args.device >= device_count:
        print(
            f"CUDA device {args.device} does not exist; "
            f"found {device_count} device(s).",
            file=sys.stderr,
        )
        return 2

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    device = torch.device("cuda", args.device)
    torch.cuda.set_device(device)
    if args.seed is not None:
        torch.cuda.manual_seed(args.seed)
    _log(
        f"device {args.device}: {torch.cuda.get_device_name(device)}; "
        f"PyTorch {torch.__version__}"
    )
    _log("press Ctrl+C to stop; held memory is released on a clean exit")

    held: list[Any] = []
    cycle = 0
    try:
        while not _STOP.is_set():
            if args.cycles != 0 and cycle >= args.cycles:
                break
            cycle += 1
            suffix = f"/{args.cycles}" if args.cycles else ""
            _log(f"starting cycle {cycle}{suffix}")
            torch.cuda.empty_cache()
            allocated, _, _ = _allocate_gap(
                torch, device, args, held, verbose=True
            )
            if _STOP.is_set():
                break
            allocated = _hold_with_topups(
                torch, device, args, held, allocated
            )
            _release(torch, held)
            _log("released")
            if _STOP.is_set():
                break
            more = args.cycles == 0 or cycle < args.cycles
            if more:
                _log(f"cooldown {args.cooldown_seconds:g}s")
                _wait(args.cooldown_seconds)
    finally:
        _release(torch, held)

    if _STOP.is_set():
        _log("stopped")
    else:
        _log(f"finished after {cycle} cycle(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
