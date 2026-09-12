"""Deterministic controlled-lab telemetry generator for the v3 pipeline.

Produces a SQLite database with the same `metrics` schema the dashboard
writes, plus a ground-truth JSON of the exact event intervals that were
injected.  Nothing here starts processes or changes the real system: every
value is synthesized.  Labels derived from this data by labeling_v3 can be
checked against the injected ground truth, which makes the generator a
labeler validation harness as well as a training source.

Provenance of any model trained only on this database is CONTROLLED_LAB.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Tuple

import numpy as np

CADENCE_SECONDS = 5.0
CPU_ENTER = 80.0
MEM_ENTER = 85.0
MEM_EXHAUSTION = 95.0
DISK_FLOOR = 5.0


@dataclass
class Scenario:
    name: str
    duration_seconds: float
    cpu_range: Tuple[float, float] = (10.0, 30.0)
    mem_range: Tuple[float, float] = (50.0, 62.0)
    disk: float = 60.0
    net_range: Tuple[float, float] = (0.0, 60.0)
    processes: Tuple[float, float] = (140.0, 160.0)
    top_cpu_range: Tuple[float, float] = (1.0, 8.0)
    top_mem_range: Tuple[float, float] = (60.0, 150.0)
    # events: list of (start_offset_s, end_offset_s, type)
    events: List[Tuple[float, float, str]] = field(default_factory=list)
    # Realistic events rarely start abruptly: for ramp_seconds before the
    # first event, cpu/mem/disk/top_mem climb from the quiet band into the
    # event band.  Gives the predictor a genuine precursor to learn.
    ramp_seconds: float = 0.0


QUIET_CPU = (10.0, 30.0)
QUIET_MEM = (50.0, 62.0)
QUIET_DISK = 60.0
QUIET_TOP_MEM = (60.0, 150.0)


def quiet(duration: float) -> Scenario:
    return Scenario("quiet", duration)


def scenario_sequence() -> List[Scenario]:
    """Six interleaved hours: events appear in every chronological role."""
    return [
        quiet(1500.0),
        Scenario(
            "cpu_sustained", 900.0,
            cpu_range=(82.0, 97.0), mem_range=(55.0, 68.0), top_cpu_range=(55.0, 85.0),
            events=[(320.0, 820.0, "CPU_SATURATED")],
            ramp_seconds=240.0,
        ),
        quiet(1200.0),
        Scenario(
            "memory_pressure", 1200.0,
            mem_range=(86.0, 93.0), cpu_range=(20.0, 45.0), top_mem_range=(500.0, 900.0),
            events=[(420.0, 1120.0, "MEM_SATURATED")],
            ramp_seconds=300.0,
        ),
        quiet(1500.0),
        Scenario(
            "memory_exhaustion", 900.0,
            mem_range=(88.0, 97.0), cpu_range=(30.0, 60.0), top_mem_range=(700.0, 1400.0),
            events=[(400.0, 830.0, "MEM_SATURATED"), (560.0, 830.0, "MEM_EXHAUSTION")],
            ramp_seconds=300.0,
        ),
        quiet(1200.0),
        Scenario(
            "net_storm", 600.0,
            net_range=(8000.0, 45000.0), cpu_range=(25.0, 55.0),
            events=[],  # heavy network is NOT a labeled event: false-alarm probe
        ),
        quiet(1200.0),
        Scenario(
            "disk_fill", 900.0,
            disk=4.0, cpu_range=(15.0, 40.0),
            events=[(320.0, 830.0, "DISK_EXHAUSTION")],
            ramp_seconds=240.0,
        ),
        quiet(1500.0),
        Scenario(
            "mixed_pressure", 1200.0,
            cpu_range=(81.0, 95.0), mem_range=(84.0, 92.0), top_cpu_range=(50.0, 80.0),
            events=[(420.0, 1150.0, "CPU_SATURATED"), (520.0, 1150.0, "MEM_SATURATED")],
            ramp_seconds=300.0,
        ),
        quiet(1500.0),
        Scenario(
            "cpu_burst_short", 600.0,
            cpu_range=(70.0, 79.0),
            events=[],  # stays below the entry threshold: near-miss probe
        ),
        quiet(1500.0),
        Scenario(
            "late_memory", 1200.0,
            mem_range=(86.0, 94.0), cpu_range=(18.0, 38.0), top_mem_range=(520.0, 980.0),
            events=[(620.0, 1150.0, "MEM_SATURATED")],
            ramp_seconds=300.0,
        ),
        quiet(1200.0),
        Scenario(
            "test_region_cpu", 900.0,
            cpu_range=(82.0, 96.0), mem_range=(55.0, 66.0), top_cpu_range=(55.0, 82.0),
            events=[(320.0, 830.0, "CPU_SATURATED")],
            ramp_seconds=240.0,
        ),
        quiet(900.0),
        Scenario(
            "test_region_memory", 1200.0,
            mem_range=(86.0, 93.0), cpu_range=(20.0, 42.0), top_mem_range=(500.0, 900.0),
            events=[(420.0, 1120.0, "MEM_SATURATED")],
            ramp_seconds=300.0,
        ),
        quiet(1500.0),
    ]


def _walk_towards(
    centers: np.ndarray,
    half_spreads: np.ndarray,
    rng: np.random.Generator,
) -> np.ndarray:
    """Random walk pulled toward a time-varying band centre."""
    steps = len(centers)
    values = np.empty(steps, dtype=float)
    value = float(centers[0])
    noise = rng.normal(0.0, 1.0, steps)
    for index in range(steps):
        scale = max(0.2, float(half_spreads[index]) * 0.35)
        value += 0.12 * (float(centers[index]) - value) + noise[index] * scale
        values[index] = value
    return np.clip(values, centers - half_spreads, centers + half_spreads)


def _ramp_profile(
    scenario: Scenario,
    steps: int,
    quiet_band: Tuple[float, float],
    event_band: Tuple[float, float],
) -> Tuple[np.ndarray, np.ndarray]:
    """Per-step band centre/half-spread easing from quiet into event values."""
    first_event = min((start for start, _, _ in scenario.events), default=0.0)
    ramp_start = max(0.0, first_event - scenario.ramp_seconds)
    offsets = np.arange(steps) * CADENCE_SECONDS
    progress = np.clip((offsets - ramp_start) / max(1.0, scenario.ramp_seconds), 0.0, 1.0)
    smooth = progress * progress * (3.0 - 2.0 * progress)

    quiet_center = (quiet_band[0] + quiet_band[1]) / 2.0
    event_center = (event_band[0] + event_band[1]) / 2.0
    quiet_half = max(0.5, (quiet_band[1] - quiet_band[0]) / 2.0)
    event_half = max(0.5, (event_band[1] - event_band[0]) / 2.0)
    centers = quiet_center + (event_center - quiet_center) * smooth
    spreads = quiet_half + (event_half - quiet_half) * smooth
    return centers, spreads


def render(scenario: Scenario, start_time: float, seed_sequence: np.random.Generator) -> Tuple[dict, dict]:
    steps = int(scenario.duration_seconds / CADENCE_SECONDS)
    times = start_time + np.arange(steps) * CADENCE_SECONDS

    if scenario.ramp_seconds > 0.0 and scenario.events:
        cpu_centers, cpu_spreads = _ramp_profile(scenario, steps, QUIET_CPU, scenario.cpu_range)
        cpu = _walk_towards(cpu_centers, cpu_spreads, seed_sequence)
        mem_centers, mem_spreads = _ramp_profile(scenario, steps, QUIET_MEM, scenario.mem_range)
        mem = _walk_towards(mem_centers, mem_spreads, seed_sequence)
        disk_centers, disk_spreads = _ramp_profile(
            scenario, steps, (QUIET_DISK, QUIET_DISK + 0.8), (scenario.disk, scenario.disk + 0.8)
        )
        disk = _walk_towards(disk_centers, disk_spreads, seed_sequence)
        top_mem_centers, top_mem_spreads = _ramp_profile(scenario, steps, QUIET_TOP_MEM, scenario.top_mem_range)
        top_mem = _walk_towards(top_mem_centers, top_mem_spreads, seed_sequence)
    else:
        cpu = _walk_range(scenario.cpu_range, steps, seed_sequence)
        mem = _walk_range(scenario.mem_range, steps, seed_sequence)
        disk = np.full(steps, scenario.disk, dtype=float) + seed_sequence.normal(0.0, 0.2, steps)
        top_mem = _walk_range(scenario.top_mem_range, steps, seed_sequence)

    net = _walk_range(scenario.net_range, steps, seed_sequence)
    processes = _walk_range(scenario.processes, steps, seed_sequence)
    top_cpu = _walk_range(scenario.top_cpu_range, steps, seed_sequence)

    net_up = np.clip(net * 0.05, 0.0, None)

    ground_truth = {
        "scenario": scenario.name,
        "start_time": float(start_time),
        "end_time": float(times[-1]),
        "events": [
            {
                "type": event_type,
                "start_time": float(start_time + event_start),
                "end_time": float(start_time + event_end),
            }
            for event_start, event_end, event_type in scenario.events
        ],
    }
    return (
        {
            "time": times,
            "cpu": cpu,
            "mem": mem,
            "disk": disk,
            "net": net,
            "process_count": processes,
            "top_process_cpu": top_cpu,
            "top_process_mem": top_mem,
        },
        ground_truth,
    )


def _walk_range(band: Tuple[float, float], steps: int, rng: np.random.Generator) -> np.ndarray:
    low, high = band
    target = (low + high) / 2.0
    half_spread = max(0.5, (high - low) / 2.0)
    values = np.empty(steps, dtype=float)
    value = target
    noise = rng.normal(0.0, max(0.3, half_spread * 0.35), steps)
    for index in range(steps):
        value += 0.08 * (target - value) + noise[index]
        value = float(np.clip(value, low, high))
        values[index] = value
    return values


def generate(output_db: str, output_truth: str, seed: int = 20260907) -> dict:
    rng = np.random.default_rng(seed)
    scenarios = scenario_sequence()
    total_seconds = sum(scenario.duration_seconds for scenario in scenarios)
    start_time = 1_800_000_000.0

    frames = []
    truth = {"seed": seed, "cadence_seconds": CADENCE_SECONDS, "scenarios": []}
    cursor = start_time
    for scenario in scenarios:
        frame, ground_truth = render(scenario, cursor, rng)
        frames.append(frame)
        truth["scenarios"].append(ground_truth)
        cursor += scenario.duration_seconds + CADENCE_SECONDS
    truth["total_seconds"] = total_seconds

    all_events = [
        event
        for scenario_truth in truth["scenarios"]
        for event in scenario_truth["events"]
    ]
    truth["events"] = all_events

    conn = sqlite3.connect(output_db)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS metrics (
                time INTEGER, cpu REAL, mem REAL, disk REAL,
                net_down_kbps REAL, net_up_kbps REAL,
                process_count INTEGER, top_process TEXT,
                top_process_cpu REAL, top_process_mem REAL
            )
            """
        )
        rows = []
        for frame in frames:
            for index in range(len(frame["time"])):
                rows.append(
                    (
                        int(frame["time"][index]),
                        float(frame["cpu"][index]),
                        float(frame["mem"][index]),
                        float(frame["disk"][index]),
                        float(frame["net"][index]),
                        float(frame["net"][index] * 0.05),
                        int(round(frame["process_count"][index])),
                        "lab_synthetic.exe",
                        float(frame["top_process_cpu"][index]),
                        float(frame["top_process_mem"][index]),
                    )
                )
        conn.executemany("INSERT INTO metrics VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)

        # Measured QoE journal: input latency and paging degrade inside event
        # windows only, so QOE_DEGRADED labels have genuine ground truth.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS qoe_samples (
                timestamp_ms INTEGER, workload TEXT, foreground_pid INTEGER,
                foreground_process TEXT, input_response_ms REAL,
                page_reads_per_sec REAL, disk_queue REAL,
                context_switches_per_sec REAL, foreground_cpu_progress_ms REAL,
                foreground_faults_per_sec REAL, frame_rate REAL,
                dropped_frames_per_sec REAL, overhead_ms REAL,
                sample_interval_ms REAL, within_budget INTEGER,
                backend TEXT, availability TEXT
            )
            """
        )
        qoe_rows = []
        for scenario, frame in zip(scenarios, frames):
            for index in range(len(frame["time"])):
                offset = index * CADENCE_SECONDS
                degraded = any(start <= offset <= end for start, end, _ in scenario.events)
                if degraded:
                    input_ms = 38.0 + (offset % 7.0)
                    page_reads = 3200.0 + (offset % 400.0)
                    dropped = 0.8
                else:
                    input_ms = 0.2 + (offset % 0.3)
                    page_reads = 90.0 + (offset % 60.0)
                    dropped = 0.0
                qoe_rows.append(
                    (
                        int(frame["time"][index] * 1000.0),
                        "lab", 0, "lab_synthetic.exe",
                        input_ms, page_reads, 0.5 if degraded else 0.1,
                        8000.0, 100.0, 20.0, 60.0, dropped, 1.5,
                        int(CADENCE_SECONDS * 1000), 1, "pdh", "OK",
                    )
                )
        conn.executemany("INSERT INTO qoe_samples VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", qoe_rows)
        conn.commit()
    finally:
        conn.close()

    Path(output_truth).write_text(json.dumps(truth, indent=2), encoding="utf-8")
    return truth


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="build/lab_dataset.db")
    parser.add_argument("--truth", default="build/lab_dataset_truth.json")
    parser.add_argument("--seed", type=int, default=20260907)
    args = parser.parse_args()

    Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    truth = generate(args.db, args.truth, args.seed)
    print(f"Scenarios: {len(truth['scenarios'])}")
    print(f"Injected events: {len(truth['events'])}")
    print(f"Wrote {args.db} and {args.truth}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
