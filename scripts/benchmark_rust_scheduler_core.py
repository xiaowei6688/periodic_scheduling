"""Correctness and throughput comparison for the isolated Rust slot-search prototype."""

from __future__ import annotations

import argparse
import ctypes
import random
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CRATE = ROOT / "rust" / "scheduler_core"


def library_path() -> Path:
    if sys.platform == "darwin":
        name = "libscheduler_core.dylib"
    elif sys.platform == "win32":
        name = "scheduler_core.dll"
    else:
        name = "libscheduler_core.so"
    return CRATE / "target" / "release" / name


def python_find_slot(
    day_count: int,
    occupied: list[tuple[int, int, int]],
    loads: list[int],
    windows: list[tuple[int, int]],
    order_seconds: int,
    quota_limit: int,
    preferred_start: int,
) -> tuple[int, list[tuple[int, int]]] | None:
    for day in range(day_count):
        if quota_limit >= 0 and loads[day] + order_seconds > quota_limit:
            continue
        day_occupied = sorted(
            (start, end) for occ_day, start, end in occupied if occ_day == day
        )
        free: list[tuple[int, int]] = []
        for window_start, window_end in windows:
            cursor = window_start
            for occupied_start, occupied_end in day_occupied:
                if occupied_end <= cursor:
                    continue
                if occupied_start >= window_end:
                    break
                if occupied_start > cursor:
                    free.append((cursor, min(occupied_start, window_end)))
                cursor = max(cursor, occupied_end)
                if cursor >= window_end:
                    break
            if cursor < window_end:
                free.append((cursor, window_end))
        merged: list[tuple[int, int]] = []
        for start, end in free:
            if merged and merged[-1][1] >= start:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))

        fragments: list[tuple[int, int]] = []
        remaining = order_seconds
        for start, end in merged:
            if remaining <= 0:
                break
            begin = max(preferred_start, start) if preferred_start >= 0 else start
            span = end - begin
            if span <= 0:
                continue
            take = min(span, remaining)
            fragments.append((begin, begin + take))
            remaining -= take
        if remaining > 0:
            continue
        if not fragments:
            anchor = preferred_start if preferred_start >= 0 else windows[0][0]
            fragments = [(anchor, anchor)]
        if preferred_start >= 0 and fragments[0][0] != preferred_start:
            continue
        return day, fragments
    return None


class RustCore:
    def __init__(self, path: Path) -> None:
        self.library = ctypes.CDLL(str(path))
        self.find_slot = self.library.scheduler_find_slot
        pointer = ctypes.POINTER(ctypes.c_int32)
        self.find_slot.argtypes = [
            ctypes.c_size_t, ctypes.c_size_t,
            pointer, pointer, pointer, pointer,
            ctypes.c_size_t, pointer, pointer,
            ctypes.c_int32, ctypes.c_int32, ctypes.c_int32,
            pointer, ctypes.POINTER(ctypes.c_size_t), pointer, pointer,
            ctypes.c_size_t,
        ]
        self.find_slot.restype = ctypes.c_int32

    def call(
        self,
        day_count: int,
        occupied: list[tuple[int, int, int]],
        loads: list[int],
        windows: list[tuple[int, int]],
        order_seconds: int,
        quota_limit: int,
        preferred_start: int,
    ) -> tuple[int, list[tuple[int, int]]] | None:
        int_array = ctypes.c_int32 * max(1, len(occupied))
        occ_days = int_array(*([item[0] for item in occupied] or [0]))
        occ_starts = int_array(*([item[1] for item in occupied] or [0]))
        occ_ends = int_array(*([item[2] for item in occupied] or [0]))
        loads_array = (ctypes.c_int32 * day_count)(*loads)
        window_array = ctypes.c_int32 * len(windows)
        window_starts = window_array(*(item[0] for item in windows))
        window_ends = window_array(*(item[1] for item in windows))
        capacity = len(windows) + len(occupied) + 1
        out_starts = (ctypes.c_int32 * capacity)()
        out_ends = (ctypes.c_int32 * capacity)()
        out_day = ctypes.c_int32(-1)
        out_count = ctypes.c_size_t(0)
        status = self.find_slot(
            day_count, len(occupied), occ_days, occ_starts, occ_ends,
            loads_array, len(windows), window_starts, window_ends,
            order_seconds, quota_limit, preferred_start,
            ctypes.byref(out_day), ctypes.byref(out_count),
            out_starts, out_ends, capacity,
        )
        if status < 0:
            raise RuntimeError("Rust slot search rejected its arguments")
        if status == 0:
            return None
        return out_day.value, [
            (out_starts[index], out_ends[index])
            for index in range(out_count.value)
        ]


def scenario(seed: int, days: int, occupied_count: int):
    rng = random.Random(seed)
    windows = [(8 * 3600 + 30 * 60, 12 * 3600), (13 * 3600, 17 * 3600 + 30 * 60)]
    occupied = []
    loads = [0] * days
    for _ in range(occupied_count):
        day = rng.randrange(days)
        start = rng.randrange(8 * 3600 + 30 * 60, 17 * 3600, 300)
        end = min(start + rng.randrange(300, 3601, 300), 17 * 3600 + 30 * 60)
        occupied.append((day, start, end))
        loads[day] += end - start
    return occupied, loads, windows


def verify_randomized(core: RustCore, cases: int = 250) -> tuple[int, int]:
    found = 0
    not_found = 0
    for seed in range(cases):
        days = 1 + seed % 31
        occupied, loads, windows = scenario(seed, days, seed % 120)
        order_seconds = (seed % 16) * 300
        quota_limit = -1 if seed % 3 == 0 else 8 * 3600
        preferred_start = windows[0][0] if seed % 5 == 0 else -1
        call_args = (
            days, occupied, loads, windows, order_seconds,
            quota_limit, preferred_start,
        )
        expected = python_find_slot(*call_args)
        actual = core.call(*call_args)
        if actual != expected:
            raise AssertionError(
                f"Rust result differs for seed={seed}: "
                f"expected={expected}, actual={actual}"
            )
        if actual is None:
            not_found += 1
        else:
            found += 1
    return found, not_found


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=500)
    parser.add_argument("--days", type=int, default=31)
    parser.add_argument("--occupied", type=int, default=3000)
    args = parser.parse_args()
    subprocess.run(["cargo", "build", "--release"], cwd=CRATE, check=True)
    core = RustCore(library_path())
    found, not_found = verify_randomized(core)
    occupied, loads, windows = scenario(20261225, args.days, args.occupied)
    call_args = (args.days, occupied, loads, windows, 1800, 10**9, -1)

    expected = python_find_slot(*call_args)
    actual = core.call(*call_args)
    if actual != expected:
        raise AssertionError(f"Rust result differs: expected={expected}, actual={actual}")

    started = time.perf_counter()
    for _ in range(args.iterations):
        python_find_slot(*call_args)
    python_seconds = time.perf_counter() - started

    started = time.perf_counter()
    for _ in range(args.iterations):
        core.call(*call_args)
    rust_seconds = time.perf_counter() - started
    print(
        "correctness: PASS "
        f"(randomized found={found}, not_found={not_found}; benchmark={actual})"
    )
    print(f"scenario: days={args.days}, occupied={args.occupied}, iterations={args.iterations}")
    print(f"python: {python_seconds:.6f}s ({args.iterations / python_seconds:.1f} searches/s)")
    print(f"rust:   {rust_seconds:.6f}s ({args.iterations / rust_seconds:.1f} searches/s)")
    print(f"speedup: {python_seconds / rust_seconds:.2f}x")


if __name__ == "__main__":
    main()
