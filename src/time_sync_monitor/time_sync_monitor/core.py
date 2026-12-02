from __future__ import annotations

import csv
import dataclasses
import datetime as dt
import enum
import math
import pathlib
import queue
import statistics
import subprocess
import threading
import time

from collections.abc import Iterable
from typing import Any

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class MonitorConfig:
    sample_period_s: float = 1.0
    chronyc_timeout_s: float = 2.0
    startup_grace_s: float = 120.0

    pps_device: pathlib.Path = pathlib.Path("/dev/pps_vn310")
    pps_sysfs_name: str = "serial0"
    pps_source_name: str = "PPS"
    nmea_source_name: str = "NMEA"
    require_nmea: bool = True

    consecutive_failures: int = 3
    consecutive_recoveries: int = 5

    kernel_pps_warn_age_s: float = 1.5
    kernel_pps_error_age_s: float = 2.5

    chrony_pps_warn_age_s: float = 8.0
    chrony_pps_error_age_s: float = 12.0

    nmea_warn_age_s: float = 3.0
    nmea_error_age_s: float = 10.0

    offset_warn_s: float = 20e-6
    offset_error_s: float = 100e-6
    offset_critical_s: float = 1e-3

    rms_offset_warn_s: float = 25e-6
    rms_offset_error_s: float = 100e-6

    root_dispersion_warn_s: float = 150e-6
    root_dispersion_error_s: float = 500e-6
    root_dispersion_critical_s: float = 1e-3

    pps_stddev_warn_s: float = 10e-6
    pps_stddev_error_s: float = 50e-6

    ntp_consensus_min_sources: int = 3
    ntp_consensus_warn_s: float = 0.250
    ntp_consensus_error_s: float = 0.500
    integer_second_tolerance_s: float = 0.150


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


class HealthLevel(enum.IntEnum):
    OK = 0
    WARN = 1
    ERROR = 2
    UNKNOWN = 3

    @property
    def label(self) -> str:
        return self.name


@dataclasses.dataclass(frozen=True)
class Finding:
    level: HealthLevel
    name: str
    message: str
    immediate: bool = False


@dataclasses.dataclass(frozen=True)
class PpsEdge:
    timestamp_s: float | None
    sequence: int | None
    age_s: float | None


@dataclasses.dataclass(frozen=True)
class KernelPpsStatus:
    requested_device: str
    device_exists: bool
    resolved_device: str | None
    sysfs_directory: str | None
    sysfs_name: str | None
    assert_edge: PpsEdge
    clear_edge: PpsEdge
    freshest_edge: str | None
    freshest_age_s: float | None
    sequence_advancing: bool
    seconds_since_sequence_change: float | None
    error: str | None


@dataclasses.dataclass(frozen=True)
class ChronySource:
    mode: str
    state: str
    name: str
    stratum: int | None
    poll: int | None
    reach_text: str
    reach: int | None
    last_rx_s: float | None
    adjusted_offset_s: float | None
    measured_offset_s: float | None
    estimated_error_s: float | None


@dataclasses.dataclass(frozen=True)
class SourceStats:
    name: str
    sample_count: int | None
    run_count: int | None
    span_s: float | None
    frequency_ppm: float | None
    frequency_skew_ppm: float | None
    offset_s: float | None
    stddev_s: float | None


@dataclasses.dataclass(frozen=True)
class TrackingStatus:
    reference_id: str
    stratum: int | None
    reference_time: str
    system_time_s: float | None
    last_offset_s: float | None
    rms_offset_s: float | None
    frequency_ppm: float | None
    residual_frequency_ppm: float | None
    skew_ppm: float | None
    root_delay_s: float | None
    root_dispersion_s: float | None
    update_interval_s: float | None
    leap_status: str


@dataclasses.dataclass(frozen=True)
class MonitorSnapshot:
    captured_at: str
    captured_timestamp_s: float
    runtime_s: float
    in_startup_grace: bool
    chrony_available: bool
    chrony_error: str | None
    kernel_pps: KernelPpsStatus
    tracking: TrackingStatus | None
    sources: tuple[ChronySource, ...]
    source_stats: tuple[SourceStats, ...]
    raw_findings: tuple[Finding, ...]
    level: HealthLevel
    summary: str
    ntp_median_offset_s: float | None
    ntp_consensus_sources: int


@dataclasses.dataclass(frozen=True)
class WorkerError:
    captured_at: str
    message: str

# ---------------------------------------------------------------------------
# Formatting and parsing helpers
# ---------------------------------------------------------------------------


def safe_float(text: str) -> float | None:
    text = text.strip()

    if not text or text in {"-", "?", "N/A", "nan", "NaN"}:
        return None

    try:
        value = float(text)
    except ValueError:
        return None

    return value if math.isfinite(value) else None


def safe_int(text: str) -> int | None:
    text = text.strip()

    if not text or text in {"-", "?", "N/A"}:
        return None

    try:
        return int(text)
    except ValueError:
        return None


def parse_reach(text: str) -> int | None:
    """
    chrony displays reachability as an octal shift register.

    "377" means all eight recent polls succeeded.
    """
    text = text.strip()

    if not text or text in {"-", "?"}:
        return None

    try:
        return int(text, 8)
    except ValueError:
        return None


def parse_last_rx(text: str) -> float | None:
    """
    Parse chrony's LastRx field.

    CSV output normally reports integer seconds. This also accepts suffixes
    that can occur in human-readable output.
    """
    text = text.strip()

    if not text or text in {"-", "?", "N/A"}:
        return None

    multipliers = {
        "ms": 1e-3,
        "us": 1e-6,
        "ns": 1e-9,
        "s": 1.0,
        "m": 60.0,
        "h": 3600.0,
        "d": 86400.0,
    }

    for suffix in ("ms", "us", "ns", "s", "m", "h", "d"):
        if text.endswith(suffix):
            value = safe_float(text[: -len(suffix)])
            return None if value is None else value * multipliers[suffix]

    return safe_float(text)


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"

    absolute = abs(seconds)

    if absolute < 1e-6:
        return f"{seconds * 1e9:+.1f} ns"
    if absolute < 1e-3:
        return f"{seconds * 1e6:+.3f} µs"
    if absolute < 1.0:
        return f"{seconds * 1e3:+.3f} ms"

    return f"{seconds:+.6f} s"


def format_age(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    if seconds < 0:
        return f"{seconds:.3f} s (future)"
    if seconds < 10:
        return f"{seconds:.3f} s"
    return f"{seconds:.1f} s"

def normalize_leap_status(value: str) -> str:
    """
    chronyc -c can report either text or a numeric leap status depending on
    chrony version/build.

    chrony/NTP leap values:
        0 = normal
        1 = insert second
        2 = delete second
        3 = not synchronized
    """
    value = value.strip()
    mapping = {
        "0": "Normal",
        "1": "Insert second",
        "2": "Delete second",
        "3": "Not synchronized",
    }
    return mapping.get(value, value or "Unknown")