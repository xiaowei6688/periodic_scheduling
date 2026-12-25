"""Benchmark the complete Python and Rust recursive rework searches.

This compares the real ``_try_place`` and ``try_place_rust`` entry points and
checks their result, final calendar and rework chain for exact parity.
"""

from __future__ import annotations

import argparse
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from statistics import mean

from agents.work_order_scheduling.split_and_schedule.tools.rework_algorithm import (
    ReworkSearchBudget,
    Scheduler,
    _occupy_existing,
    _try_place,
)
from agents.work_order_scheduling.split_and_schedule.tools.rust_rework import (
    try_place_rust,
)


ROOT = Path(__file__).resolve().parents[1]
CRATE = ROOT / "rust" / "scheduler_core"
DAY_SECONDS = 9 * 3600
SHORT_SECONDS = 2 * 3600


@dataclass
class Scenario:
    name: str
    window_start: str
    window_end: str
    orders: list[dict]
    incoming_guid: str


def _stamp(day: datetime, hour: int, minute: int = 0) -> str:
    return day.replace(hour=hour, minute=minute).strftime("%Y-%m-%d %H:%M:%S")


def _order(
    guid: str,
    seconds: int,
    start: str | None,
    pre_start: str,
    pre_end: str,
) -> dict:
    end = None
    if start is not None:
        end = (
            datetime.strptime(start, "%Y-%m-%d %H:%M:%S")
            + timedelta(seconds=seconds)
        ).strftime("%Y-%m-%d %H:%M:%S")
    return {
        "guid": guid,
        "work_order_no": guid,
        "plan_guid": f"plan-{guid}",
        "airport": "AP",
        "seconds": seconds,
        "limit": None,
        "inspection": "1",
        "speciality": "tms",
        "work_nature": "1",
        "work_nature_sub": "t-rcxs",
        "one_day": 1,
        "time_period": "08:30:00-17:30:00",
        "pre_start": pre_start,
        "pre_end": pre_end,
        "start": start,
        "end": end,
        "real_start": None,
        "source": "new" if start is None else "existing",
        "status": None if start is None else "9",
        "order_source": None,
        "raw": {},
    }


def _short_chain() -> Scenario:
    base = datetime(2026, 12, 1)
    window_end = _stamp(base + timedelta(days=9), 23, 59)
    orders = [
        _order("F1", DAY_SECONDS, _stamp(base, 8, 30), _stamp(base, 0), window_end),
        _order("F2", 7 * 3600, _stamp(base + timedelta(days=1), 8, 30), _stamp(base, 0), window_end),
        _order("F3", DAY_SECONDS, _stamp(base + timedelta(days=2), 8, 30), _stamp(base, 0), window_end),
        _order("F4", 7 * 3600, _stamp(base + timedelta(days=3), 8, 30), _stamp(base, 0), window_end),
        _order("B", SHORT_SECONDS, _stamp(base + timedelta(days=1), 15, 30), _stamp(base, 0), _stamp(base + timedelta(days=3), 23, 59)),
        _order("D", SHORT_SECONDS, _stamp(base + timedelta(days=3), 15, 30), _stamp(base + timedelta(days=3), 0), _stamp(base + timedelta(days=7), 23, 59)),
        _order("C", SHORT_SECONDS, None, _stamp(base + timedelta(days=1), 0), _stamp(base + timedelta(days=1), 23, 59)),
    ]
    return Scenario("short-chain", _stamp(base, 0), window_end, orders, "C")


def _dense_no_solution(day_count: int) -> Scenario:
    base = datetime(2026, 12, 1)
    window_end = _stamp(base + timedelta(days=day_count - 1), 23, 59)
    orders = [
        _order(
            f"O{index}", DAY_SECONDS,
            _stamp(base + timedelta(days=index), 8, 30),
            _stamp(base, 0), window_end,
        )
        for index in range(day_count)
    ]
    orders.append(_order("N", DAY_SECONDS, None, _stamp(base, 0), window_end))
    return Scenario("dense-no-solution", _stamp(base, 0), window_end, orders, "N")


def _deep_chain(chain_length: int) -> Scenario:
    base = datetime(2026, 12, 1)
    final_day = base + timedelta(days=chain_length)
    window_end = _stamp(final_day, 23, 59)
    orders: list[dict] = []
    for index in range(chain_length + 1):
        day = base + timedelta(days=index)
        orders.append(
            _order(f"F{index}", 7 * 3600, _stamp(day, 8, 30), _stamp(day, 0), _stamp(day, 23, 59))
        )
    for index in range(chain_length):
        day = base + timedelta(days=index)
        next_day = day + timedelta(days=1)
        orders.append(
            _order(
                f"O{index}", SHORT_SECONDS, _stamp(day, 15, 30),
                _stamp(day, 0), _stamp(next_day, 23, 59),
            )
        )
    orders.append(
        _order("N", SHORT_SECONDS, None, _stamp(base, 0), _stamp(base, 23, 59))
    )
    return Scenario("deep-chain", _stamp(base, 0), window_end, orders, "N")


def _scheduler(scenario: Scenario) -> tuple[Scheduler, dict]:
    sched = Scheduler(scenario.window_start, scenario.window_end, enforce_quota=False)
    incoming = None
    warnings: list[str] = []
    for order in scenario.orders:
        sched.orders[order["guid"]] = order
        if order["guid"] == scenario.incoming_guid:
            incoming = order
        else:
            _occupy_existing(sched, order, warnings)
            if order["guid"].startswith("O") or order["guid"] in {"B", "D"}:
                sched.reworkable_guids.add(order["guid"])
    assert incoming is not None
    return sched, incoming


def _run_python(scenario: Scenario, max_branches: int, max_depth: int, seconds: float):
    sched, incoming = _scheduler(scenario)
    steps = []
    budget = ReworkSearchBudget(max_branches, max_depth, time.monotonic() + seconds)
    started = time.perf_counter()
    result = _try_place(sched, incoming, set(), steps, budget)
    elapsed = time.perf_counter() - started
    return result, sched.snapshot(), steps, budget, elapsed


def _run_rust(scenario: Scenario, max_branches: int, max_depth: int, seconds: float):
    sched, incoming = _scheduler(scenario)
    steps = []
    budget = ReworkSearchBudget(max_branches, max_depth, time.monotonic() + seconds)
    metrics: dict[str, float] = {}
    started = time.perf_counter()
    result = try_place_rust(sched, incoming, steps, budget, metrics=metrics)
    elapsed = time.perf_counter() - started
    return result, sched.snapshot(), steps, budget, elapsed, metrics


def benchmark(
    scenario: Scenario,
    iterations: int,
    max_branches: int,
    max_depth: int,
    budget_seconds: float,
) -> None:
    python_times = []
    rust_times = []
    metric_totals: dict[str, float] = {}
    expected = None
    rust_branches = 0
    for _ in range(iterations):
        py = _run_python(scenario, max_branches, max_depth, budget_seconds)
        rs = _run_rust(scenario, max_branches, max_depth, budget_seconds)
        python_value = (py[0], py[1], py[2])
        rust_value = (rs[0], rs[1], rs[2])
        if python_value != rust_value:
            raise AssertionError(
                f"{scenario.name} parity mismatch:\npython={python_value}\nrust={rust_value}"
            )
        if expected is not None and python_value != expected:
            raise AssertionError(f"{scenario.name} is not deterministic")
        expected = python_value
        python_times.append(py[4])
        rust_times.append(rs[4])
        rust_branches = rs[3].visited_branches
        for key, value in rs[5].items():
            metric_totals[key] = metric_totals.get(key, 0.0) + value

    py_mean = mean(python_times)
    rs_mean = mean(rust_times)
    print(
        f"{scenario.name}: result={expected[0]} steps={len(expected[2])} "
        f"branches={rust_branches} parity=PASS"
    )
    print(
        f"  python={py_mean * 1000:.3f}ms rust-total={rs_mean * 1000:.3f}ms "
        f"speedup={py_mean / rs_mean:.2f}x"
    )
    print(
        "  rust-breakdown "
        + " ".join(
            f"{key}={metric_totals.get(key, 0.0) / iterations * 1000:.3f}ms"
            for key in (
                "library_load_seconds", "prepare_seconds",
                "rust_search_seconds", "decode_seconds",
            )
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=20)
    parser.add_argument("--dense-days", type=int, default=20)
    parser.add_argument("--chain-depth", type=int, default=8)
    parser.add_argument("--max-branches", type=int, default=500)
    parser.add_argument("--max-depth", type=int, default=16)
    parser.add_argument("--budget-seconds", type=float, default=2.0)
    parser.add_argument("--skip-build", action="store_true")
    args = parser.parse_args()
    if not args.skip_build:
        subprocess.run(["cargo", "build", "--release"], cwd=CRATE, check=True)

    scenarios = [
        _short_chain(),
        _dense_no_solution(args.dense_days),
        _deep_chain(args.chain_depth),
    ]
    for scenario in scenarios:
        benchmark(
            scenario, args.iterations, args.max_branches,
            args.max_depth, args.budget_seconds,
        )


if __name__ == "__main__":
    main()
