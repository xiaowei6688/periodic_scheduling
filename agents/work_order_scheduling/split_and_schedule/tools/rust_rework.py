"""Optional ctypes adapter for the Rust chain-rework engine."""

from __future__ import annotations

import ctypes
import os
import sys
import time
from functools import lru_cache
from pathlib import Path
from typing import Any


def _default_library() -> Path:
    root = Path(__file__).resolve().parents[4]
    name = (
        "libscheduler_core.dylib" if sys.platform == "darwin"
        else "scheduler_core.dll" if sys.platform == "win32"
        else "libscheduler_core.so"
    )
    return root / "rust" / "scheduler_core" / "target" / "release" / name


@lru_cache(maxsize=1)
def _chain_function():
    path = Path(os.getenv("SCHEDULE_RUST_LIBRARY") or _default_library())
    if not path.is_file():
        raise FileNotFoundError(f"Rust排班动态库不存在: {path}")
    function = ctypes.CDLL(str(path)).scheduler_chain_search
    i32p = ctypes.POINTER(ctypes.c_int32)
    u8p = ctypes.POINTER(ctypes.c_uint8)
    sizep = ctypes.POINTER(ctypes.c_size_t)
    function.argtypes = [
        ctypes.c_size_t, ctypes.c_size_t,
        i32p, i32p, i32p, u8p, i32p, u8p,
        sizep, i32p, i32p, ctypes.c_size_t,
        i32p, sizep, i32p, i32p, ctypes.c_size_t,
        ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_uint64,
        i32p, sizep, i32p, i32p, ctypes.c_size_t,
        sizep, sizep, sizep, i32p, i32p, i32p, i32p, i32p, i32p,
        ctypes.c_size_t, sizep, u8p,
    ]
    function.restype = ctypes.c_int32
    return function


def _array(ctype, values):
    values = list(values)
    return (ctype * max(1, len(values)))(*(values or [0]))


def _record_timing(metrics: dict[str, float] | None, key: str, started: float) -> None:
    if metrics is not None:
        metrics[key] = metrics.get(key, 0.0) + time.perf_counter() - started


def try_place_rust(
    sched: Any,
    order: dict,
    steps: list[Any],
    budget: Any,
    *,
    metrics: dict[str, float] | None = None,
) -> bool | None:
    """Run one complete recursive placement, mutating Python state only on success.

    ``metrics`` is intended for benchmarks and records library loading, argument
    preparation, native search and result decoding separately.
    """
    from . import rework_algorithm as algorithm

    load_started = time.perf_counter()
    chain_function = _chain_function()
    _record_timing(metrics, "library_load_seconds", load_started)
    prepare_started = time.perf_counter()
    calendar = sched._cal_by_order(order)
    guids = list(calendar.slots)
    if order["guid"] not in guids:
        guids.append(order["guid"])
    orders = [sched.orders[guid] for guid in guids]
    index = {guid: position for position, guid in enumerate(guids)}
    days = algorithm.iter_days(sched.window_start, sched.window_end)
    if not days:
        raise ValueError("排班日期窗口为空")
    day_index = {day: position for position, day in enumerate(days)}

    windows: list[tuple[int, int]] = []
    window_offsets = [0]
    allowed_days: list[int] = []
    preferred: list[int] = []
    quotas: list[int] = []
    for current in orders:
        current_windows = algorithm.parse_time_windows(
            algorithm.effective_time_period(current)
        )
        if not current_windows:
            raise ValueError(f"工单{current['guid']}没有有效作业时段")
        windows.extend(current_windows)
        window_offsets.append(len(windows))
        start, end = algorithm.movable_window(
            current, sched.window_start, sched.window_end,
        )
        movable = set(algorithm.iter_days(start, end))
        allowed_days.extend(
            int(day in movable and not sched._skip(day)) for day in days
        )
        infrared = algorithm.is_airport_infrared(
            current.get("work_nature_sub") or ""
        )
        preferred.append(
            algorithm.SMS_VISIBLE_START
            if (current.get("speciality") or "") == "sms" and not infrared
            else -1
        )
        quotas.append(algorithm.budget(infrared) if sched.enforce_quota else -1)

    sorted_guids = sorted(guids, key=lambda guid: algorithm._priority(sched.orders[guid]))
    ranks = {guid: rank for rank, guid in enumerate(sorted_guids)}
    slot_days: list[int] = []
    fragment_offsets = [0]
    fragment_starts: list[int] = []
    fragment_ends: list[int] = []
    for guid in guids:
        slot = calendar.slots.get(guid)
        slot_days.append(day_index.get(slot["date"], -1) if slot else -1)
        for start, end in (slot or {}).get("frags", []):
            fragment_starts.append(start)
            fragment_ends.append(end)
        fragment_offsets.append(len(fragment_starts))

    count = len(guids)
    day_count = len(days)
    fragment_capacity = max(1, len(fragment_starts) + count * (len(windows) + 1))
    step_capacity = max(1, budget.max_branches)
    out_slot_days = _array(ctypes.c_int32, [-1] * count)
    out_fragment_offsets = _array(ctypes.c_size_t, [0] * (count + 1))
    out_fragment_starts = _array(ctypes.c_int32, [0] * fragment_capacity)
    out_fragment_ends = _array(ctypes.c_int32, [0] * fragment_capacity)
    out_step_count = ctypes.c_size_t()
    out_step_preempted = _array(ctypes.c_size_t, [0] * step_capacity)
    out_step_moved = _array(ctypes.c_size_t, [0] * step_capacity)
    out_step_old_day = _array(ctypes.c_int32, [0] * step_capacity)
    out_step_old_start = _array(ctypes.c_int32, [0] * step_capacity)
    out_step_old_end = _array(ctypes.c_int32, [0] * step_capacity)
    out_step_new_day = _array(ctypes.c_int32, [0] * step_capacity)
    out_step_new_start = _array(ctypes.c_int32, [0] * step_capacity)
    out_step_new_end = _array(ctypes.c_int32, [0] * step_capacity)
    out_visited = ctypes.c_size_t()
    out_exhausted = ctypes.c_uint8()
    remaining_ms = max(
        0,
        int(((budget.deadline or time.monotonic()) - time.monotonic()) * 1000),
    )

    seconds_array = _array(ctypes.c_int32, (item["seconds"] for item in orders))
    quotas_array = _array(ctypes.c_int32, quotas)
    preferred_array = _array(ctypes.c_int32, preferred)
    reworkable_array = _array(
        ctypes.c_uint8,
        (int(guid in sched.reworkable_guids) for guid in guids),
    )
    ranks_array = _array(ctypes.c_int32, (ranks[guid] for guid in guids))
    allowed_days_array = _array(ctypes.c_uint8, allowed_days)
    window_offsets_array = _array(ctypes.c_size_t, window_offsets)
    window_starts_array = _array(ctypes.c_int32, (start for start, _ in windows))
    window_ends_array = _array(ctypes.c_int32, (end for _, end in windows))
    slot_days_array = _array(ctypes.c_int32, slot_days)
    fragment_offsets_array = _array(ctypes.c_size_t, fragment_offsets)
    fragment_starts_array = _array(ctypes.c_int32, fragment_starts)
    fragment_ends_array = _array(ctypes.c_int32, fragment_ends)
    _record_timing(metrics, "prepare_seconds", prepare_started)

    search_started = time.perf_counter()
    status = chain_function(
        count, day_count,
        seconds_array, quotas_array, preferred_array,
        reworkable_array, ranks_array, allowed_days_array,
        window_offsets_array, window_starts_array, window_ends_array, len(windows),
        slot_days_array, fragment_offsets_array,
        fragment_starts_array, fragment_ends_array, len(fragment_starts),
        index[order["guid"]], budget.max_branches, budget.max_depth, remaining_ms,
        out_slot_days, out_fragment_offsets, out_fragment_starts,
        out_fragment_ends, fragment_capacity,
        ctypes.byref(out_step_count), out_step_preempted, out_step_moved,
        out_step_old_day, out_step_old_start, out_step_old_end,
        out_step_new_day, out_step_new_start, out_step_new_end,
        step_capacity, ctypes.byref(out_visited), ctypes.byref(out_exhausted),
    )
    _record_timing(metrics, "rust_search_seconds", search_started)
    decode_started = time.perf_counter()
    if status < 0:
        raise RuntimeError("Rust链式搜索拒绝了输入或输出容量不足")
    budget.visited_branches = out_visited.value
    budget.exhausted = bool(out_exhausted.value)
    if status == 0:
        _record_timing(metrics, "decode_seconds", decode_started)
        return None

    for guid in guids:
        calendar.slots.pop(guid, None)
    for position, guid in enumerate(guids):
        day_position = out_slot_days[position]
        if day_position < 0:
            continue
        start_offset = out_fragment_offsets[position]
        end_offset = out_fragment_offsets[position + 1]
        fragments = [
            (out_fragment_starts[item], out_fragment_ends[item])
            for item in range(start_offset, end_offset)
        ]
        calendar.place(
            guid, days[day_position], fragments, sched.orders[guid]["seconds"],
        )
    for position in range(out_step_count.value):
        old_start = algorithm.dt_str(algorithm.seconds_to_dt(
            days[out_step_old_day[position]], out_step_old_start[position],
        ))
        old_end = algorithm.dt_str(algorithm.seconds_to_dt(
            days[out_step_old_day[position]], out_step_old_end[position],
        ))
        new_start = algorithm.dt_str(algorithm.seconds_to_dt(
            days[out_step_new_day[position]], out_step_new_start[position],
        ))
        new_end = algorithm.dt_str(algorithm.seconds_to_dt(
            days[out_step_new_day[position]], out_step_new_end[position],
        ))
        steps.append(algorithm.ReworkStep(
            preempted_by=guids[out_step_preempted[position]],
            moved_guid=guids[out_step_moved[position]],
            old_start=old_start, old_end=old_end,
            new_start=new_start, new_end=new_end,
        ))
    _record_timing(metrics, "decode_seconds", decode_started)
    return True
