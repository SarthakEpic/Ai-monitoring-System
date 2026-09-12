"""Outcome-based event labeling for the v3 predictive pipeline.

The legacy labeler (labeling.py) derives class labels from the same weighted
pressure formula that the runtime fallback and the feature builder use, so a
model trained on it mostly re-learns the hand-tuned thresholds.  This module
labels *events* instead: independent, clinically defined pressure outcomes in
the future window, with hysteresis so a single one-second spike is not an
event but sustained saturation is.  Labels are provenance-tagged; only
measured-QoE or controlled-lab provenance may enter certification data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

EVENT_NONE = "NONE"
EVENT_CPU_SATURATED = "CPU_SATURATED"
EVENT_MEM_SATURATED = "MEM_SATURATED"
EVENT_MEM_EXHAUSTION = "MEM_EXHAUSTION"
EVENT_DISK_EXHAUSTION = "DISK_EXHAUSTION"
EVENT_QOE_DEGRADED = "QOE_DEGRADED"

EVENT_TYPES = (
    EVENT_CPU_SATURATED,
    EVENT_MEM_SATURATED,
    EVENT_MEM_EXHAUSTION,
    EVENT_DISK_EXHAUSTION,
    EVENT_QOE_DEGRADED,
)

# Provenance tiers, aligned with python/dataset_schema_v3.py.
PROVENANCE_WEAK_HEURISTIC = "WEAK_HEURISTIC"
PROVENANCE_MEASURED_QOE = "MEASURED_QOE"
PROVENANCE_CONTROLLED_LAB = "CONTROLLED_LAB"
PROVENANCE_SYNTHETIC = "SYNTHETIC"


@dataclass(frozen=True)
class EventDefinition:
    """Thresholds that define a pressure event.

    ``sustain_count`` / ``sustain_window`` implement hysteresis: the metric
    must breach ``enter`` in at least ``sustain_count`` of the last
    ``sustain_window`` samples (and twice consecutively at minimum) inside the
    horizon before an event is declared.
    """

    cpu_enter: float = 80.0
    cpu_exit_margin: float = 5.0
    mem_enter: float = 85.0
    mem_exit_margin: float = 3.0
    mem_exhaustion: float = 95.0
    disk_floor: float = 5.0
    qoe_input_latency_ms: float = 25.0
    qoe_page_reads: float = 2000.0
    qoe_dropped_frames: float = 0.5
    sustain_count: int = 2
    sustain_window: int = 3

    @classmethod
    def from_thresholds(cls, cpu: int, mem: int, disk: int) -> "EventDefinition":
        return cls(cpu_enter=float(cpu), mem_enter=float(mem), disk_floor=float(min(disk, 5.0)))


@dataclass(frozen=True)
class EventResult:
    """Label outcome for one horizon window."""

    label: int
    event_types: tuple[str, ...] = field(default=())
    # Seconds between the start of the horizon and the first event onset.
    onset_seconds: Optional[float] = None
    horizon_samples: int = 0

    @property
    def is_event(self) -> bool:
        return self.label == 1


def _sustained(breaches: Sequence[bool], count: int, window: int) -> bool:
    """True when `count` breaches occurred within any trailing `window` samples."""
    if not breaches:
        return False
    window = max(window, count)
    running = sum(1 for value in breaches[:window] if value)
    if running >= count:
        return True
    for index in range(window, len(breaches)):
        running += int(breaches[index]) - int(breaches[index - window])
        if running >= count:
            return True
    return False


def _first_sustained_index(values: Sequence[float], enter: float, definition: EventDefinition) -> Optional[int]:
    """Index at which a sustained breach first completes, or None."""
    breaches = [value >= enter for value in values]
    for index in range(len(breaches)):
        start = max(0, index - definition.sustain_window + 1)
        recent = breaches[start : index + 1]
        if sum(recent) >= definition.sustain_count and breaches[index]:
            return index
    return None


def _first_true_index(breaches: Sequence[bool]) -> Optional[int]:
    """Index of the first True, tolerant of numpy scalar elements."""
    for index, breached in enumerate(breaches):
        if bool(breached):
            return index
    return None


def evaluate_horizon(
    times: Sequence[float],
    cpu: Sequence[float],
    mem: Sequence[float],
    disk: Sequence[float],
    qoe_input_latency_ms: Optional[Sequence[float]] = None,
    qoe_page_reads: Optional[Sequence[float]] = None,
    qoe_dropped_frames: Optional[Sequence[float]] = None,
    definition: Optional[EventDefinition] = None,
) -> EventResult:
    """Label one future horizon from independent outcome evidence.

    Times are epoch seconds and must align with the metric sequences.  An
    event is declared at the earliest onset of any sustained breach; a single
    sample spike never fires.
    """
    definition = definition or EventDefinition()
    if not (len(times) == len(cpu) == len(mem) == len(disk)):
        raise ValueError("time and metric sequences must align")
    if qoe_input_latency_ms is not None and len(qoe_input_latency_ms) != len(times):
        raise ValueError("qoe_input_latency_ms must align with the horizon")
    if qoe_page_reads is not None and len(qoe_page_reads) != len(times):
        raise ValueError("qoe_page_reads must align with the horizon")
    if qoe_dropped_frames is not None and len(qoe_dropped_frames) != len(times):
        raise ValueError("qoe_dropped_frames must align with the horizon")

    events: List[str] = []
    onsets: List[float] = []

    cpu_onset = _first_sustained_index(cpu, definition.cpu_enter, definition)
    if cpu_onset is not None:
        events.append(EVENT_CPU_SATURATED)
        onsets.append(float(times[cpu_onset] - times[0]))

    mem_onset = _first_sustained_index(mem, definition.mem_enter, definition)
    if mem_onset is not None:
        events.append(EVENT_MEM_SATURATED)
        onsets.append(float(times[mem_onset] - times[0]))

    exhaustion = [bool(value >= definition.mem_exhaustion) for value in mem]
    first_exhaustion = _first_true_index(exhaustion)
    if first_exhaustion is not None:
        events.append(EVENT_MEM_EXHAUSTION)
        onsets.append(float(times[first_exhaustion] - times[0]))

    disk_breach = [bool(value <= definition.disk_floor) for value in disk]
    first_disk = _first_true_index(disk_breach)
    if first_disk is not None:
        events.append(EVENT_DISK_EXHAUSTION)
        onsets.append(float(times[first_disk] - times[0]))

    if qoe_input_latency_ms is not None and qoe_page_reads is not None:
        qoe_breach = [
            bool(latency >= definition.qoe_input_latency_ms or reads >= definition.qoe_page_reads)
            for latency, reads in zip(qoe_input_latency_ms, qoe_page_reads)
        ]
        if qoe_dropped_frames is not None:
            qoe_breach = [
                breach or bool(frames >= definition.qoe_dropped_frames)
                for breach, frames in zip(qoe_breach, qoe_dropped_frames)
            ]
        if _sustained(qoe_breach, definition.sustain_count, definition.sustain_window):
            events.append(EVENT_QOE_DEGRADED)
            first_qoe = _first_true_index(qoe_breach)
            onsets.append(float(times[first_qoe if first_qoe is not None else 0] - times[0]))

    if not events:
        return EventResult(label=0, event_types=(), onset_seconds=None, horizon_samples=len(times))
    first_onset = min(onsets)
    return EventResult(
        label=1,
        event_types=tuple(events),
        onset_seconds=max(0.0, first_onset),
        horizon_samples=len(times),
    )


def event_counts(event_types: Sequence[str]) -> Dict[str, int]:
    counts = {name: 0 for name in EVENT_TYPES}
    for name in event_types:
        if name in counts:
            counts[name] += 1
    return counts
