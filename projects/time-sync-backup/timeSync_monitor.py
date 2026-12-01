#!/usr/bin/env python3
"""
VN-310 / chrony time-synchronization health monitor.

Features
--------
- Tkinter GUI using only the Python standard library.
- Runs chronyc in a background thread so the GUI remains responsive.
- Reads chrony tracking, sources, and sourcestats CSV output.
- Monitors kernel PPS timestamps and sequence counters through sysfs.
- Locates the PPS device by sysfs name, normally "serial0".
- Verifies /dev/pps_vn310 when configured.
- Detects:
    * chronyd communication failures
    * missing or stale kernel PPS
    * stopped PPS sequence counters
    * PPS not selected by chrony
    * degraded PPS/NMEA reach
    * stale PPS/NMEA samples
    * abnormal chrony leap status
    * excessive system offset or root dispersion
    * approximate +/-1-second disagreement with network NTP sources
- Supports startup grace periods, persistence, and recovery hysteresis.
- Provides a detailed event log and JSON snapshot export.

This program is intended as a standalone prototype before implementing the
same monitoring contract as a ROS 2 diagnostic node.
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import datetime as dt
import enum
import json
import math
import pathlib
import queue
import statistics
import subprocess
import sys
import threading
import time
import tkinter as tk
from collections.abc import Iterable
from tkinter import filedialog, messagebox, ttk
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


def format_float(value: float | None, precision: int = 3) -> str:
    return "—" if value is None else f"{value:.{precision}f}"


def format_integer(value: int | None) -> str:
    return "—" if value is None else str(value)


def format_reach(source: ChronySource | None) -> str:
    if source is None:
        return "—"
    return source.reach_text or "—"


def status_symbol(level: HealthLevel) -> str:
    return {
        HealthLevel.OK: "●",
        HealthLevel.WARN: "▲",
        HealthLevel.ERROR: "✖",
        HealthLevel.UNKNOWN: "?",
    }[level]


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def dataclass_to_jsonable(value: Any) -> Any:
    if dataclasses.is_dataclass(value):
        return {
            field.name: dataclass_to_jsonable(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }

    if isinstance(value, enum.Enum):
        return value.name

    if isinstance(value, pathlib.Path):
        return str(value)

    if isinstance(value, tuple):
        return [dataclass_to_jsonable(item) for item in value]

    if isinstance(value, list):
        return [dataclass_to_jsonable(item) for item in value]

    if isinstance(value, dict):
        return {
            str(key): dataclass_to_jsonable(item)
            for key, item in value.items()
        }

    return value


# ---------------------------------------------------------------------------
# chronyc interface
# ---------------------------------------------------------------------------


class ChronyClient:
    def __init__(self, timeout_s: float) -> None:
        self._timeout_s = timeout_s

    def run(self, command: str) -> str:
        try:
            result = subprocess.run(
                ["chronyc", "-c", "-n", command],
                text=True,
                capture_output=True,
                timeout=self._timeout_s,
                check=False,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                "chronyc was not found; install chrony or correct PATH"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"chronyc {command!r} timed out after {self._timeout_s:.1f} s"
            ) from exc
        except OSError as exc:
            raise RuntimeError(f"failed to execute chronyc: {exc}") from exc

        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip()
            raise RuntimeError(
                f"chronyc {command!r} failed with status "
                f"{result.returncode}: {detail or 'no diagnostic output'}"
            )

        return result.stdout.strip()

    @staticmethod
    def rows(text: str) -> list[list[str]]:
        return [
            [column.strip() for column in row]
            for row in csv.reader(text.splitlines())
            if row and any(column.strip() for column in row)
        ]

    def tracking(self) -> TrackingStatus:
        rows = self.rows(self.run("tracking"))
        if not rows:
            raise RuntimeError("chronyc tracking returned no CSV rows")

        fields = rows[0]

        # Some chronyc versions insert a reference-name column after reference ID:
        #
        # Legacy:
        #   ref_id, stratum, ref_time, system_time, ...
        #
        # Newer:
        #   ref_id, ref_name, stratum, ref_time, system_time, ...
        #
        has_reference_name = (
            len(fields) >= 14
            and safe_int(fields[1]) is None
            and safe_int(fields[2]) is not None
        )
        shift = 1 if has_reference_name else 0

        required_columns = 13 + shift
        if len(fields) < required_columns:
            raise RuntimeError(
                "unexpected chronyc tracking CSV format: "
                f"expected at least {required_columns} columns, "
                f"received {len(fields)}: {fields!r}"
            )

        return TrackingStatus(
            reference_id=fields[0],
            stratum=safe_int(fields[1 + shift]),
            reference_time=fields[2 + shift],
            system_time_s=safe_float(fields[3 + shift]),
            last_offset_s=safe_float(fields[4 + shift]),
            rms_offset_s=safe_float(fields[5 + shift]),
            frequency_ppm=safe_float(fields[6 + shift]),
            residual_frequency_ppm=safe_float(fields[7 + shift]),
            skew_ppm=safe_float(fields[8 + shift]),
            root_delay_s=safe_float(fields[9 + shift]),
            root_dispersion_s=safe_float(fields[10 + shift]),
            update_interval_s=safe_float(fields[11 + shift]),
            leap_status=normalize_leap_status(fields[-1]),
        )

    def sources(self) -> tuple[ChronySource, ...]:
        parsed: list[ChronySource] = []

        for fields in self.rows(self.run("sources")):
            if len(fields) < 10:
                raise RuntimeError(
                    "unexpected chronyc sources CSV format: "
                    f"expected at least 10 columns, received "
                    f"{len(fields)}: {fields!r}"
                )

            parsed.append(
                ChronySource(
                    mode=fields[0],
                    state=fields[1],
                    name=fields[2],
                    stratum=safe_int(fields[3]),
                    poll=safe_int(fields[4]),
                    reach_text=fields[5],
                    reach=parse_reach(fields[5]),
                    last_rx_s=parse_last_rx(fields[6]),
                    adjusted_offset_s=safe_float(fields[7]),
                    measured_offset_s=safe_float(fields[8]),
                    estimated_error_s=safe_float(fields[9]),
                )
            )

        return tuple(parsed)

    def source_stats(self) -> tuple[SourceStats, ...]:
        parsed: list[SourceStats] = []

        for fields in self.rows(self.run("sourcestats")):
            if len(fields) < 8:
                raise RuntimeError(
                    "unexpected chronyc sourcestats CSV format: "
                    f"expected at least 8 columns, received "
                    f"{len(fields)}: {fields!r}"
                )

            parsed.append(
                SourceStats(
                    name=fields[0],
                    sample_count=safe_int(fields[1]),
                    run_count=safe_int(fields[2]),
                    span_s=safe_float(fields[3]),
                    frequency_ppm=safe_float(fields[4]),
                    frequency_skew_ppm=safe_float(fields[5]),
                    offset_s=safe_float(fields[6]),
                    stddev_s=safe_float(fields[7]),
                )
            )

        return tuple(parsed)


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


# ---------------------------------------------------------------------------
# Kernel PPS monitor
# ---------------------------------------------------------------------------


class KernelPpsMonitor:
    def __init__(self, config: MonitorConfig) -> None:
        self._config = config
        self._previous_assert_sequence: int | None = None
        self._previous_clear_sequence: int | None = None
        self._last_sequence_change_monotonic: float | None = None

    @staticmethod
    def parse_pps_timestamp(text: str) -> tuple[float | None, int | None]:
        """
        Parse a sysfs PPS timestamp such as:

            1795190400.123456789#42
        """
        text = text.strip()

        if "#" not in text:
            return None, None

        timestamp_text, sequence_text = text.rsplit("#", 1)
        timestamp = safe_float(timestamp_text)
        sequence = safe_int(sequence_text)
        return timestamp, sequence

    def find_sysfs_source(self) -> pathlib.Path | None:
        for pps_directory in sorted(pathlib.Path("/sys/class/pps").glob("pps*")):
            try:
                name = (pps_directory / "name").read_text().strip()
            except OSError:
                continue

            if name == self._config.pps_sysfs_name:
                return pps_directory

        return None

    def sample(self) -> KernelPpsStatus:
        requested_device = self._config.pps_device
        device_exists = requested_device.exists()
        resolved_device: str | None = None
        errors: list[str] = []

        if device_exists:
            try:
                resolved_device = str(requested_device.resolve(strict=True))
            except OSError as exc:
                errors.append(f"cannot resolve {requested_device}: {exc}")

        pps_directory = self.find_sysfs_source()

        if pps_directory is None:
            return KernelPpsStatus(
                requested_device=str(requested_device),
                device_exists=device_exists,
                resolved_device=resolved_device,
                sysfs_directory=None,
                sysfs_name=None,
                assert_edge=PpsEdge(None, None, None),
                clear_edge=PpsEdge(None, None, None),
                freshest_edge=None,
                freshest_age_s=None,
                sequence_advancing=False,
                seconds_since_sequence_change=None,
                error=(
                    f"no /sys/class/pps source named "
                    f"{self._config.pps_sysfs_name!r}"
                ),
            )

        try:
            sysfs_name = (pps_directory / "name").read_text().strip()
            assert_timestamp, assert_sequence = self.parse_pps_timestamp(
                (pps_directory / "assert").read_text()
            )
            clear_timestamp, clear_sequence = self.parse_pps_timestamp(
                (pps_directory / "clear").read_text()
            )
        except OSError as exc:
            return KernelPpsStatus(
                requested_device=str(requested_device),
                device_exists=device_exists,
                resolved_device=resolved_device,
                sysfs_directory=str(pps_directory),
                sysfs_name=None,
                assert_edge=PpsEdge(None, None, None),
                clear_edge=PpsEdge(None, None, None),
                freshest_edge=None,
                freshest_age_s=None,
                sequence_advancing=False,
                seconds_since_sequence_change=None,
                error=f"failed reading kernel PPS sysfs data: {exc}",
            )

        realtime_now = time.time()
        monotonic_now = time.monotonic()

        assert_age = (
            None
            if assert_timestamp is None
            else max(0.0, realtime_now - assert_timestamp)
        )
        clear_age = (
            None
            if clear_timestamp is None
            else max(0.0, realtime_now - clear_timestamp)
        )

        sequence_advancing = False

        if self._previous_assert_sequence is not None:
            assert_advanced = (
                assert_sequence is not None
                and assert_sequence > self._previous_assert_sequence
            )
            clear_advanced = (
                clear_sequence is not None
                and self._previous_clear_sequence is not None
                and clear_sequence > self._previous_clear_sequence
            )
            sequence_advancing = assert_advanced or clear_advanced

            if sequence_advancing:
                self._last_sequence_change_monotonic = monotonic_now
        else:
            # First sample establishes the baseline. A recent PPS timestamp
            # proves reception, but advancement is confirmed on the next cycle.
            if assert_sequence is not None or clear_sequence is not None:
                self._last_sequence_change_monotonic = monotonic_now

        self._previous_assert_sequence = assert_sequence
        self._previous_clear_sequence = clear_sequence

        seconds_since_change = (
            None
            if self._last_sequence_change_monotonic is None
            else monotonic_now - self._last_sequence_change_monotonic
        )

        edge_ages = {
            "assert": assert_age,
            "clear": clear_age,
        }
        valid_edge_ages = {
            name: age for name, age in edge_ages.items() if age is not None
        }

        if valid_edge_ages:
            freshest_edge = min(
                valid_edge_ages,
                key=lambda name: valid_edge_ages[name],
            )
            freshest_age = valid_edge_ages[freshest_edge]
        else:
            freshest_edge = None
            freshest_age = None

        return KernelPpsStatus(
            requested_device=str(requested_device),
            device_exists=device_exists,
            resolved_device=resolved_device,
            sysfs_directory=str(pps_directory),
            sysfs_name=sysfs_name,
            assert_edge=PpsEdge(
                assert_timestamp,
                assert_sequence,
                assert_age,
            ),
            clear_edge=PpsEdge(
                clear_timestamp,
                clear_sequence,
                clear_age,
            ),
            freshest_edge=freshest_edge,
            freshest_age_s=freshest_age,
            sequence_advancing=sequence_advancing,
            seconds_since_sequence_change=seconds_since_change,
            error="; ".join(errors) if errors else None,
        )


# ---------------------------------------------------------------------------
# Health evaluation
# ---------------------------------------------------------------------------


def find_source(
    sources: Iterable[ChronySource],
    expected_name: str,
) -> ChronySource | None:
    expected = expected_name.casefold()

    for source in sources:
        if source.name.casefold() == expected:
            return source

    return None


def find_stats(
    stats: Iterable[SourceStats],
    expected_name: str,
) -> SourceStats | None:
    expected = expected_name.casefold()

    for item in stats:
        if item.name.casefold() == expected:
            return item

    return None


def is_network_source(source: ChronySource) -> bool:
    mode = source.mode.strip().casefold()
    return mode in {"^", "server", "peer", "="}


def source_is_selected(source: ChronySource) -> bool:
    return source.state.strip() == "*"


def source_is_accepted(source: ChronySource) -> bool:
    return source.state.strip() in {"*", "+", "-"}


def evaluate_ntp_consensus(
    sources: Iterable[ChronySource],
    config: MonitorConfig,
) -> tuple[float | None, int, list[Finding]]:
    offsets = [
        source.adjusted_offset_s
        for source in sources
        if (
            is_network_source(source)
            and source.reach is not None
            and source.reach > 0
            and source.adjusted_offset_s is not None
            and source.state.strip() not in {"?", "x", "~"}
        )
    ]

    if len(offsets) < config.ntp_consensus_min_sources:
        return None, len(offsets), []

    median_offset = statistics.median(offsets)
    findings: list[Finding] = []
    absolute_median = abs(median_offset)

    near_positive_second = (
        abs(median_offset - 1.0) <= config.integer_second_tolerance_s
    )
    near_negative_second = (
        abs(median_offset + 1.0) <= config.integer_second_tolerance_s
    )

    if near_positive_second or near_negative_second:
        findings.append(
            Finding(
                HealthLevel.ERROR,
                "NTP consensus",
                f"{len(offsets)} network sources indicate an approximate "
                f"one-second disagreement; median offset is "
                f"{format_duration(median_offset)}",
                immediate=True,
            )
        )
    elif absolute_median > config.ntp_consensus_error_s:
        findings.append(
            Finding(
                HealthLevel.ERROR,
                "NTP consensus",
                f"{len(offsets)} network sources have median offset "
                f"{format_duration(median_offset)}",
                immediate=True,
            )
        )
    elif absolute_median > config.ntp_consensus_warn_s:
        findings.append(
            Finding(
                HealthLevel.WARN,
                "NTP consensus",
                f"{len(offsets)} network sources have median offset "
                f"{format_duration(median_offset)}",
            )
        )

    return median_offset, len(offsets), findings


def evaluate_health(
    *,
    config: MonitorConfig,
    runtime_s: float,
    chrony_available: bool,
    chrony_error: str | None,
    kernel_pps: KernelPpsStatus,
    tracking: TrackingStatus | None,
    sources: tuple[ChronySource, ...],
    source_stats: tuple[SourceStats, ...],
) -> tuple[
    tuple[Finding, ...],
    HealthLevel,
    str,
    float | None,
    int,
]:
    findings: list[Finding] = []
    in_grace = runtime_s < config.startup_grace_s

    if not chrony_available:
        findings.append(
            Finding(
                HealthLevel.ERROR,
                "chronyd",
                chrony_error or "chronyc could not communicate with chronyd",
                immediate=True,
            )
        )

    if not kernel_pps.device_exists:
        findings.append(
            Finding(
                HealthLevel.ERROR,
                "PPS device",
                f"{kernel_pps.requested_device} does not exist",
                immediate=True,
            )
        )

    if kernel_pps.sysfs_directory is None:
        findings.append(
            Finding(
                HealthLevel.ERROR,
                "Kernel PPS",
                kernel_pps.error
                or f"kernel PPS source {config.pps_sysfs_name!r} was not found",
                immediate=True,
            )
        )
    else:
        if kernel_pps.freshest_age_s is None:
            findings.append(
                Finding(
                    HealthLevel.ERROR,
                    "Kernel PPS event",
                    "no valid assert or clear timestamp is available",
                    immediate=True,
                )
            )
        elif kernel_pps.freshest_age_s > config.kernel_pps_error_age_s:
            findings.append(
                Finding(
                    HealthLevel.ERROR,
                    "Kernel PPS event",
                    f"freshest {kernel_pps.freshest_edge} event is "
                    f"{format_age(kernel_pps.freshest_age_s)} old",
                    immediate=True,
                )
            )
        elif kernel_pps.freshest_age_s > config.kernel_pps_warn_age_s:
            findings.append(
                Finding(
                    HealthLevel.WARN,
                    "Kernel PPS event",
                    f"freshest {kernel_pps.freshest_edge} event is "
                    f"{format_age(kernel_pps.freshest_age_s)} old",
                )
            )

        if (
            kernel_pps.seconds_since_sequence_change is not None
            and kernel_pps.seconds_since_sequence_change
            > config.kernel_pps_error_age_s
        ):
            findings.append(
                Finding(
                    HealthLevel.ERROR,
                    "Kernel PPS sequence",
                    "PPS sequence has not advanced for "
                    f"{format_age(kernel_pps.seconds_since_sequence_change)}",
                    immediate=True,
                )
            )

    if kernel_pps.error and kernel_pps.sysfs_directory is not None:
        findings.append(
            Finding(
                HealthLevel.WARN,
                "Kernel PPS",
                kernel_pps.error,
            )
        )

    pps_source = find_source(sources, config.pps_source_name)
    nmea_source = find_source(sources, config.nmea_source_name)
    pps_stats = find_stats(source_stats, config.pps_source_name)
    nmea_stats = find_stats(source_stats, config.nmea_source_name)

    if chrony_available and tracking is not None:
        if tracking.leap_status.casefold() != "normal":
            findings.append(
                Finding(
                    HealthLevel.ERROR,
                    "Leap status",
                    f"chrony leap status is {tracking.leap_status!r}",
                    immediate=True,
                )
            )

        if tracking.system_time_s is not None:
            absolute = abs(tracking.system_time_s)

            if absolute > config.offset_critical_s:
                findings.append(
                    Finding(
                        HealthLevel.ERROR,
                        "System time offset",
                        f"system time offset is "
                        f"{format_duration(tracking.system_time_s)}",
                        immediate=True,
                    )
                )
            elif absolute > config.offset_error_s:
                findings.append(
                    Finding(
                        HealthLevel.ERROR,
                        "System time offset",
                        f"system time offset is "
                        f"{format_duration(tracking.system_time_s)}",
                    )
                )
            elif absolute > config.offset_warn_s:
                findings.append(
                    Finding(
                        HealthLevel.WARN,
                        "System time offset",
                        f"system time offset is "
                        f"{format_duration(tracking.system_time_s)}",
                    )
                )

        if tracking.rms_offset_s is not None:
            absolute = abs(tracking.rms_offset_s)

            if absolute > config.rms_offset_error_s:
                findings.append(
                    Finding(
                        HealthLevel.ERROR,
                        "RMS offset",
                        f"RMS offset is "
                        f"{format_duration(tracking.rms_offset_s)}",
                    )
                )
            elif absolute > config.rms_offset_warn_s:
                findings.append(
                    Finding(
                        HealthLevel.WARN,
                        "RMS offset",
                        f"RMS offset is "
                        f"{format_duration(tracking.rms_offset_s)}",
                    )
                )

        if tracking.root_dispersion_s is not None:
            dispersion = tracking.root_dispersion_s

            if dispersion > config.root_dispersion_critical_s:
                findings.append(
                    Finding(
                        HealthLevel.ERROR,
                        "Root dispersion",
                        f"root dispersion is {format_duration(dispersion)}",
                        immediate=True,
                    )
                )
            elif dispersion > config.root_dispersion_error_s:
                findings.append(
                    Finding(
                        HealthLevel.ERROR,
                        "Root dispersion",
                        f"root dispersion is {format_duration(dispersion)}",
                    )
                )
            elif dispersion > config.root_dispersion_warn_s:
                findings.append(
                    Finding(
                        HealthLevel.WARN,
                        "Root dispersion",
                        f"root dispersion is {format_duration(dispersion)}",
                    )
                )

    if chrony_available:
        if pps_source is None:
            findings.append(
                Finding(
                    HealthLevel.ERROR,
                    "Chrony PPS",
                    f"chrony source {config.pps_source_name!r} was not found",
                    immediate=not in_grace,
                )
            )
        else:
            if pps_source.reach in {None, 0}:
                findings.append(
                    Finding(
                        HealthLevel.ERROR if not in_grace else HealthLevel.WARN,
                        "Chrony PPS reach",
                        f"PPS reach is {format_reach(pps_source)}",
                    )
                )
            elif pps_source.reach != 0o377:
                findings.append(
                    Finding(
                        HealthLevel.WARN,
                        "Chrony PPS reach",
                        f"PPS reach is {pps_source.reach_text}; "
                        "healthy steady-state reach is 377",
                    )
                )

            if pps_source.last_rx_s is None:
                findings.append(
                    Finding(
                        HealthLevel.ERROR if not in_grace else HealthLevel.WARN,
                        "Chrony PPS age",
                        "PPS LastRx is unavailable",
                    )
                )
            elif pps_source.last_rx_s > config.chrony_pps_error_age_s:
                findings.append(
                    Finding(
                        HealthLevel.ERROR,
                        "Chrony PPS age",
                        f"PPS LastRx is "
                        f"{format_age(pps_source.last_rx_s)}",
                    )
                )
            elif pps_source.last_rx_s > config.chrony_pps_warn_age_s:
                findings.append(
                    Finding(
                        HealthLevel.WARN,
                        "Chrony PPS age",
                        f"PPS LastRx is "
                        f"{format_age(pps_source.last_rx_s)}",
                    )
                )

            if not source_is_selected(pps_source):
                level = (
                    HealthLevel.WARN
                    if in_grace or source_is_accepted(pps_source)
                    else HealthLevel.ERROR
                )
                findings.append(
                    Finding(
                        level,
                        "Chrony PPS selection",
                        f"PPS source state is "
                        f"{pps_source.state!r}, not selected '*'",
                    )
                )

        if pps_stats is not None:
            if (
                pps_stats.sample_count is not None
                and pps_stats.sample_count == 0
                and not in_grace
            ):
                findings.append(
                    Finding(
                        HealthLevel.ERROR,
                        "PPS statistics",
                        "chrony has retained zero PPS samples",
                    )
                )

            if pps_stats.stddev_s is not None:
                if pps_stats.stddev_s > config.pps_stddev_error_s:
                    findings.append(
                        Finding(
                            HealthLevel.ERROR,
                            "PPS standard deviation",
                            f"PPS standard deviation is "
                            f"{format_duration(pps_stats.stddev_s)}",
                        )
                    )
                elif pps_stats.stddev_s > config.pps_stddev_warn_s:
                    findings.append(
                        Finding(
                            HealthLevel.WARN,
                            "PPS standard deviation",
                            f"PPS standard deviation is "
                            f"{format_duration(pps_stats.stddev_s)}",
                        )
                    )

        if config.require_nmea:
            if nmea_source is None:
                findings.append(
                    Finding(
                        HealthLevel.ERROR if not in_grace else HealthLevel.WARN,
                        "NMEA",
                        f"chrony source {config.nmea_source_name!r} "
                        "was not found",
                    )
                )
            else:
                if nmea_source.reach in {None, 0}:
                    findings.append(
                        Finding(
                            HealthLevel.ERROR
                            if not in_grace
                            else HealthLevel.WARN,
                            "NMEA reach",
                            f"NMEA reach is {format_reach(nmea_source)}",
                        )
                    )
                elif nmea_source.reach != 0o377:
                    findings.append(
                        Finding(
                            HealthLevel.WARN,
                            "NMEA reach",
                            f"NMEA reach is {nmea_source.reach_text}; "
                            "healthy steady-state reach is 377",
                        )
                    )

                if nmea_source.last_rx_s is None:
                    findings.append(
                        Finding(
                            HealthLevel.ERROR
                            if not in_grace
                            else HealthLevel.WARN,
                            "NMEA age",
                            "NMEA LastRx is unavailable",
                        )
                    )
                elif nmea_source.last_rx_s > config.nmea_error_age_s:
                    findings.append(
                        Finding(
                            HealthLevel.ERROR,
                            "NMEA age",
                            f"NMEA LastRx is "
                            f"{format_age(nmea_source.last_rx_s)}",
                        )
                    )
                elif nmea_source.last_rx_s > config.nmea_warn_age_s:
                    findings.append(
                        Finding(
                            HealthLevel.WARN,
                            "NMEA age",
                            f"NMEA LastRx is "
                            f"{format_age(nmea_source.last_rx_s)}",
                        )
                    )

                # A noselect NMEA source can legitimately have '?' state.
                # Its reach, freshness, and retained samples matter instead.

            if (
                nmea_stats is not None
                and nmea_stats.sample_count is not None
                and nmea_stats.sample_count == 0
                and not in_grace
            ):
                findings.append(
                    Finding(
                        HealthLevel.ERROR,
                        "NMEA statistics",
                        "chrony has retained zero NMEA samples",
                    )
                )

    median_offset, consensus_count, consensus_findings = (
        evaluate_ntp_consensus(sources, config)
    )
    findings.extend(consensus_findings)

    if not findings:
        findings.append(
            Finding(
                HealthLevel.OK,
                "Time synchronization",
                "PPS and chrony synchronization are healthy",
            )
        )

    raw_level = max((finding.level for finding in findings), default=HealthLevel.OK)

    if raw_level == HealthLevel.OK:
        summary = "Time synchronization healthy"
    elif raw_level == HealthLevel.WARN:
        summary = next(
            finding.message
            for finding in findings
            if finding.level == HealthLevel.WARN
        )
    else:
        summary = next(
            finding.message
            for finding in findings
            if finding.level == HealthLevel.ERROR
        )

    return (
        tuple(findings),
        raw_level,
        summary,
        median_offset,
        consensus_count,
    )


# ---------------------------------------------------------------------------
# Hysteresis
# ---------------------------------------------------------------------------


class LevelHysteresis:
    def __init__(
        self,
        consecutive_failures: int,
        consecutive_recoveries: int,
    ) -> None:
        self._consecutive_failures = max(1, consecutive_failures)
        self._consecutive_recoveries = max(1, consecutive_recoveries)
        self._reported_level = HealthLevel.UNKNOWN
        self._pending_level: HealthLevel | None = None
        self._pending_count = 0

    @property
    def reported_level(self) -> HealthLevel:
        return self._reported_level

    def update(
        self,
        requested_level: HealthLevel,
        immediate: bool,
    ) -> HealthLevel:
        if self._reported_level == HealthLevel.UNKNOWN:
            self._reported_level = requested_level
            self._pending_level = None
            self._pending_count = 0
            return self._reported_level

        if requested_level == self._reported_level:
            self._pending_level = None
            self._pending_count = 0
            return self._reported_level

        if immediate:
            self._reported_level = requested_level
            self._pending_level = None
            self._pending_count = 0
            return self._reported_level

        if requested_level != self._pending_level:
            self._pending_level = requested_level
            self._pending_count = 1
        else:
            self._pending_count += 1

        worsening = requested_level > self._reported_level
        required = (
            self._consecutive_failures
            if worsening
            else self._consecutive_recoveries
        )

        if self._pending_count >= required:
            self._reported_level = requested_level
            self._pending_level = None
            self._pending_count = 0

        return self._reported_level


# ---------------------------------------------------------------------------
# Background monitoring worker
# ---------------------------------------------------------------------------


class TimeSyncMonitor:
    def __init__(self, config: MonitorConfig) -> None:
        self._config = config
        self._chrony = ChronyClient(config.chronyc_timeout_s)
        self._kernel_pps = KernelPpsMonitor(config)
        self._started_monotonic = time.monotonic()
        self._hysteresis = LevelHysteresis(
            config.consecutive_failures,
            config.consecutive_recoveries,
        )

    def sample(self) -> MonitorSnapshot:
        runtime_s = time.monotonic() - self._started_monotonic
        kernel_pps = self._kernel_pps.sample()

        chrony_available = True
        chrony_error: str | None = None
        tracking: TrackingStatus | None = None
        sources: tuple[ChronySource, ...] = ()
        source_stats: tuple[SourceStats, ...] = ()

        try:
            # Perform all three reads. A partial result can be misleading when
            # evaluating selection, quality, and synchronization together.
            tracking = self._chrony.tracking()
            sources = self._chrony.sources()
            source_stats = self._chrony.source_stats()
        except Exception as exc:
            chrony_available = False
            chrony_error = str(exc)

        (
            findings,
            raw_level,
            raw_summary,
            ntp_median_offset,
            consensus_count,
        ) = evaluate_health(
            config=self._config,
            runtime_s=runtime_s,
            chrony_available=chrony_available,
            chrony_error=chrony_error,
            kernel_pps=kernel_pps,
            tracking=tracking,
            sources=sources,
            source_stats=source_stats,
        )

        immediate = any(
            finding.immediate and finding.level == raw_level
            for finding in findings
        )
        reported_level = self._hysteresis.update(raw_level, immediate)

        if reported_level == raw_level:
            summary = raw_summary
        else:
            summary = (
                f"{self._hysteresis.reported_level.label}: "
                f"waiting for hysteresis; current sample is "
                f"{raw_level.label} — {raw_summary}"
            )

        captured_timestamp_s = time.time()

        return MonitorSnapshot(
            captured_at=dt.datetime.fromtimestamp(
                captured_timestamp_s
            ).astimezone().isoformat(timespec="milliseconds"),
            captured_timestamp_s=captured_timestamp_s,
            runtime_s=runtime_s,
            in_startup_grace=runtime_s < self._config.startup_grace_s,
            chrony_available=chrony_available,
            chrony_error=chrony_error,
            kernel_pps=kernel_pps,
            tracking=tracking,
            sources=sources,
            source_stats=source_stats,
            raw_findings=findings,
            level=reported_level,
            summary=summary,
            ntp_median_offset_s=ntp_median_offset,
            ntp_consensus_sources=consensus_count,
        )


class MonitorWorker(threading.Thread):
    def __init__(
        self,
        config: MonitorConfig,
        output_queue: queue.Queue[MonitorSnapshot | WorkerError],
        stop_event: threading.Event,
        refresh_event: threading.Event,
    ) -> None:
        super().__init__(name="time-sync-monitor", daemon=True)
        self._config = config
        self._output_queue = output_queue
        self._stop_event = stop_event
        self._refresh_event = refresh_event
        self._monitor = TimeSyncMonitor(config)

    def run(self) -> None:
        next_sample = time.monotonic()

        while not self._stop_event.is_set():
            now = time.monotonic()
            forced = self._refresh_event.is_set()

            if now >= next_sample or forced:
                self._refresh_event.clear()

                try:
                    item: MonitorSnapshot | WorkerError = self._monitor.sample()
                except Exception as exc:
                    item = WorkerError(
                        captured_at=now_iso(),
                        message=f"unexpected monitor failure: {exc}",
                    )

                self._put_latest(item)
                next_sample = time.monotonic() + self._config.sample_period_s

            wait_s = max(0.05, min(0.2, next_sample - time.monotonic()))
            self._stop_event.wait(wait_s)

    def _put_latest(self, item: MonitorSnapshot | WorkerError) -> None:
        try:
            self._output_queue.put_nowait(item)
            return
        except queue.Full:
            pass

        try:
            self._output_queue.get_nowait()
        except queue.Empty:
            pass

        try:
            self._output_queue.put_nowait(item)
        except queue.Full:
            pass


# ---------------------------------------------------------------------------
# Tkinter GUI
# ---------------------------------------------------------------------------


class TimeSyncGui:
    COLORS = {
        HealthLevel.OK: ("#166534", "#dcfce7"),
        HealthLevel.WARN: ("#92400e", "#fef3c7"),
        HealthLevel.ERROR: ("#991b1b", "#fee2e2"),
        HealthLevel.UNKNOWN: ("#374151", "#e5e7eb"),
    }

    def __init__(self, root: tk.Tk, config: MonitorConfig) -> None:
        self.root = root
        self.config = config

        self.root.title("VN-310 Time Synchronization Health Monitor")
        self.root.geometry("1360x900")
        self.root.minsize(1050, 700)

        self.output_queue: queue.Queue[
            MonitorSnapshot | WorkerError
        ] = queue.Queue(maxsize=4)
        self.stop_event = threading.Event()
        self.refresh_event = threading.Event()
        self.worker = MonitorWorker(
            config,
            self.output_queue,
            self.stop_event,
            self.refresh_event,
        )

        self.latest_snapshot: MonitorSnapshot | None = None
        self.previous_event_signature: tuple[Any, ...] | None = None

        self._configure_style()
        self._build_ui()

        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.worker.start()
        self.root.after(100, self._process_worker_messages)

    def _configure_style(self) -> None:
        style = ttk.Style(self.root)

        if "clam" in style.theme_names():
            style.theme_use("clam")

        style.configure("Title.TLabel", font=("TkDefaultFont", 16, "bold"))
        style.configure("Heading.TLabel", font=("TkDefaultFont", 10, "bold"))
        style.configure("MetricName.TLabel", foreground="#4b5563")
        style.configure("MetricValue.TLabel", font=("TkFixedFont", 10))
        style.configure("Treeview", rowheight=24)
        style.configure("Treeview.Heading", font=("TkDefaultFont", 9, "bold"))

    def _build_ui(self) -> None:
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)

        self._build_status_header()

        notebook = ttk.Notebook(self.root)
        notebook.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 8))

        self.overview_tab = ttk.Frame(notebook, padding=10)
        self.sources_tab = ttk.Frame(notebook, padding=10)
        self.findings_tab = ttk.Frame(notebook, padding=10)
        self.log_tab = ttk.Frame(notebook, padding=10)
        self.config_tab = ttk.Frame(notebook, padding=10)

        notebook.add(self.overview_tab, text="Overview")
        notebook.add(self.sources_tab, text="Chrony Sources")
        notebook.add(self.findings_tab, text="Health Findings")
        notebook.add(self.log_tab, text="Event Log")
        notebook.add(self.config_tab, text="Configuration")

        self._build_overview_tab()
        self._build_sources_tab()
        self._build_findings_tab()
        self._build_log_tab()
        self._build_config_tab()
        self._build_footer()

    def _build_status_header(self) -> None:
        self.header = tk.Frame(
            self.root,
            background="#e5e7eb",
            padx=14,
            pady=12,
        )
        self.header.grid(row=0, column=0, sticky="ew", padx=10, pady=10)
        self.header.columnconfigure(1, weight=1)

        self.status_icon = tk.Label(
            self.header,
            text="?",
            font=("TkDefaultFont", 30, "bold"),
            background="#e5e7eb",
            foreground="#374151",
            width=2,
        )
        self.status_icon.grid(row=0, column=0, rowspan=2, padx=(0, 12))

        self.status_title = tk.Label(
            self.header,
            text="Starting monitor…",
            font=("TkDefaultFont", 17, "bold"),
            anchor="w",
            background="#e5e7eb",
            foreground="#374151",
        )
        self.status_title.grid(row=0, column=1, sticky="ew")

        self.status_summary = tk.Label(
            self.header,
            text="Waiting for the first sample",
            anchor="w",
            background="#e5e7eb",
            foreground="#374151",
        )
        self.status_summary.grid(row=1, column=1, sticky="ew")

        button_frame = tk.Frame(self.header, background="#e5e7eb")
        button_frame.grid(row=0, column=2, rowspan=2, padx=(12, 0))

        ttk.Button(
            button_frame,
            text="Refresh Now",
            command=self.request_refresh,
        ).pack(side=tk.LEFT, padx=3)

        ttk.Button(
            button_frame,
            text="Save Snapshot",
            command=self.save_snapshot,
        ).pack(side=tk.LEFT, padx=3)

    def _build_overview_tab(self) -> None:
        self.overview_tab.columnconfigure(0, weight=1)
        self.overview_tab.columnconfigure(1, weight=1)
        self.overview_tab.rowconfigure(1, weight=1)

        capture_frame = ttk.LabelFrame(
            self.overview_tab,
            text="Monitor",
            padding=10,
        )
        capture_frame.grid(
            row=0,
            column=0,
            columnspan=2,
            sticky="ew",
            pady=(0, 8),
        )
        capture_frame.columnconfigure(1, weight=1)
        capture_frame.columnconfigure(3, weight=1)

        self.monitor_values: dict[str, ttk.Label] = {}
        self._metric(capture_frame, 0, 0, "Captured", "captured")
        self._metric(capture_frame, 0, 2, "Runtime", "runtime")
        self._metric(capture_frame, 1, 0, "Startup grace", "grace")
        self._metric(capture_frame, 1, 2, "chronyd", "chronyd")

        pps_frame = ttk.LabelFrame(
            self.overview_tab,
            text="Kernel PPS",
            padding=10,
        )
        pps_frame.grid(
            row=1,
            column=0,
            sticky="nsew",
            padx=(0, 4),
        )
        pps_frame.columnconfigure(1, weight=1)

        self.pps_values: dict[str, ttk.Label] = {}
        pps_metrics = [
            ("Requested device", "device"),
            ("Resolved device", "resolved"),
            ("sysfs source", "sysfs"),
            ("sysfs name", "sysfs_name"),
            ("Assert sequence", "assert_sequence"),
            ("Assert event age", "assert_age"),
            ("Clear sequence", "clear_sequence"),
            ("Clear event age", "clear_age"),
            ("Freshest edge", "freshest_edge"),
            ("Freshest event age", "freshest_age"),
            ("Sequence advanced", "advancing"),
            ("Time since sequence change", "since_change"),
        ]

        for row, (label, key) in enumerate(pps_metrics):
            self._metric(
                pps_frame,
                row,
                0,
                label,
                key,
                destination=self.pps_values,
            )

        chrony_frame = ttk.LabelFrame(
            self.overview_tab,
            text="Chrony Tracking",
            padding=10,
        )
        chrony_frame.grid(
            row=1,
            column=1,
            sticky="nsew",
            padx=(4, 0),
        )
        chrony_frame.columnconfigure(1, weight=1)

        self.tracking_values: dict[str, ttk.Label] = {}
        tracking_metrics = [
            ("Reference ID", "reference"),
            ("Stratum", "stratum"),
            ("Leap status", "leap"),
            ("System time", "system_time"),
            ("Last offset", "last_offset"),
            ("RMS offset", "rms_offset"),
            ("Root delay", "root_delay"),
            ("Root dispersion", "root_dispersion"),
            ("Frequency", "frequency"),
            ("Residual frequency", "residual_frequency"),
            ("Skew", "skew"),
            ("Update interval", "update_interval"),
            ("NTP median offset", "ntp_median"),
            ("NTP consensus sources", "ntp_count"),
        ]

        for row, (label, key) in enumerate(tracking_metrics):
            self._metric(
                chrony_frame,
                row,
                0,
                label,
                key,
                destination=self.tracking_values,
            )

    def _metric(
        self,
        parent: ttk.Frame,
        row: int,
        column: int,
        label: str,
        key: str,
        destination: dict[str, ttk.Label] | None = None,
    ) -> None:
        ttk.Label(
            parent,
            text=f"{label}:",
            style="MetricName.TLabel",
        ).grid(
            row=row,
            column=column,
            sticky="w",
            padx=(0, 8),
            pady=2,
        )

        value = ttk.Label(
            parent,
            text="—",
            style="MetricValue.TLabel",
        )
        value.grid(
            row=row,
            column=column + 1,
            sticky="w",
            padx=(0, 20),
            pady=2,
        )

        if destination is None:
            destination = self.monitor_values

        destination[key] = value

    def _build_sources_tab(self) -> None:
        self.sources_tab.columnconfigure(0, weight=1)
        self.sources_tab.rowconfigure(0, weight=3)
        self.sources_tab.rowconfigure(1, weight=2)

        source_frame = ttk.LabelFrame(
            self.sources_tab,
            text="chronyc sources",
            padding=6,
        )
        source_frame.grid(row=0, column=0, sticky="nsew", pady=(0, 6))
        source_frame.columnconfigure(0, weight=1)
        source_frame.rowconfigure(0, weight=1)

        source_columns = (
            "mode",
            "state",
            "name",
            "stratum",
            "poll",
            "reach",
            "last_rx",
            "adjusted",
            "measured",
            "error",
        )
        self.source_tree = ttk.Treeview(
            source_frame,
            columns=source_columns,
            show="headings",
        )
        source_headings = {
            "mode": "Mode",
            "state": "State",
            "name": "Name/IP",
            "stratum": "Stratum",
            "poll": "Poll",
            "reach": "Reach",
            "last_rx": "LastRx",
            "adjusted": "Adjusted Offset",
            "measured": "Measured Offset",
            "error": "Estimated Error",
        }
        source_widths = {
            "mode": 60,
            "state": 60,
            "name": 240,
            "stratum": 70,
            "poll": 60,
            "reach": 70,
            "last_rx": 90,
            "adjusted": 130,
            "measured": 130,
            "error": 130,
        }

        for column in source_columns:
            self.source_tree.heading(column, text=source_headings[column])
            self.source_tree.column(
                column,
                width=source_widths[column],
                anchor=tk.CENTER if column != "name" else tk.W,
            )

        source_y_scroll = ttk.Scrollbar(
            source_frame,
            orient=tk.VERTICAL,
            command=self.source_tree.yview,
        )
        source_x_scroll = ttk.Scrollbar(
            source_frame,
            orient=tk.HORIZONTAL,
            command=self.source_tree.xview,
        )
        self.source_tree.configure(
            yscrollcommand=source_y_scroll.set,
            xscrollcommand=source_x_scroll.set,
        )

        self.source_tree.grid(row=0, column=0, sticky="nsew")
        source_y_scroll.grid(row=0, column=1, sticky="ns")
        source_x_scroll.grid(row=1, column=0, sticky="ew")

        stats_frame = ttk.LabelFrame(
            self.sources_tab,
            text="chronyc sourcestats",
            padding=6,
        )
        stats_frame.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        stats_frame.columnconfigure(0, weight=1)
        stats_frame.rowconfigure(0, weight=1)

        stats_columns = (
            "name",
            "np",
            "nr",
            "span",
            "frequency",
            "freq_skew",
            "offset",
            "stddev",
        )
        self.stats_tree = ttk.Treeview(
            stats_frame,
            columns=stats_columns,
            show="headings",
        )
        stats_headings = {
            "name": "Name/IP",
            "np": "NP",
            "nr": "NR",
            "span": "Span",
            "frequency": "Frequency",
            "freq_skew": "Freq Skew",
            "offset": "Offset",
            "stddev": "Std Dev",
        }
        stats_widths = {
            "name": 250,
            "np": 65,
            "nr": 65,
            "span": 90,
            "frequency": 110,
            "freq_skew": 110,
            "offset": 130,
            "stddev": 130,
        }

        for column in stats_columns:
            self.stats_tree.heading(column, text=stats_headings[column])
            self.stats_tree.column(
                column,
                width=stats_widths[column],
                anchor=tk.CENTER if column != "name" else tk.W,
            )

        stats_y_scroll = ttk.Scrollbar(
            stats_frame,
            orient=tk.VERTICAL,
            command=self.stats_tree.yview,
        )
        stats_x_scroll = ttk.Scrollbar(
            stats_frame,
            orient=tk.HORIZONTAL,
            command=self.stats_tree.xview,
        )
        self.stats_tree.configure(
            yscrollcommand=stats_y_scroll.set,
            xscrollcommand=stats_x_scroll.set,
        )

        self.stats_tree.grid(row=0, column=0, sticky="nsew")
        stats_y_scroll.grid(row=0, column=1, sticky="ns")
        stats_x_scroll.grid(row=1, column=0, sticky="ew")

    def _build_findings_tab(self) -> None:
        self.findings_tab.columnconfigure(0, weight=1)
        self.findings_tab.rowconfigure(0, weight=1)

        columns = ("level", "check", "message")
        self.findings_tree = ttk.Treeview(
            self.findings_tab,
            columns=columns,
            show="headings",
        )
        self.findings_tree.heading("level", text="Level")
        self.findings_tree.heading("check", text="Check")
        self.findings_tree.heading("message", text="Message")

        self.findings_tree.column("level", width=90, anchor=tk.CENTER)
        self.findings_tree.column("check", width=190, anchor=tk.W)
        self.findings_tree.column("message", width=850, anchor=tk.W)

        self.findings_tree.tag_configure(
            "OK",
            foreground="#166534",
            background="#f0fdf4",
        )
        self.findings_tree.tag_configure(
            "WARN",
            foreground="#92400e",
            background="#fffbeb",
        )
        self.findings_tree.tag_configure(
            "ERROR",
            foreground="#991b1b",
            background="#fef2f2",
        )

        scrollbar = ttk.Scrollbar(
            self.findings_tab,
            orient=tk.VERTICAL,
            command=self.findings_tree.yview,
        )
        self.findings_tree.configure(yscrollcommand=scrollbar.set)

        self.findings_tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")

    def _build_log_tab(self) -> None:
        self.log_tab.columnconfigure(0, weight=1)
        self.log_tab.rowconfigure(0, weight=1)

        self.log_text = tk.Text(
            self.log_tab,
            wrap=tk.WORD,
            state=tk.DISABLED,
            font=("TkFixedFont", 10),
        )
        scrollbar = ttk.Scrollbar(
            self.log_tab,
            orient=tk.VERTICAL,
            command=self.log_text.yview,
        )
        self.log_text.configure(yscrollcommand=scrollbar.set)

        self.log_text.tag_configure("OK", foreground="#166534")
        self.log_text.tag_configure("WARN", foreground="#92400e")
        self.log_text.tag_configure("ERROR", foreground="#991b1b")
        self.log_text.tag_configure("INFO", foreground="#1f2937")

        self.log_text.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")

        button_frame = ttk.Frame(self.log_tab)
        button_frame.grid(row=1, column=0, sticky="e", pady=(6, 0))

        ttk.Button(
            button_frame,
            text="Clear Log",
            command=self.clear_log,
        ).pack(side=tk.LEFT, padx=3)

        ttk.Button(
            button_frame,
            text="Save Log",
            command=self.save_log,
        ).pack(side=tk.LEFT, padx=3)

    def _build_config_tab(self) -> None:
        self.config_tab.columnconfigure(0, weight=1)
        self.config_tab.rowconfigure(0, weight=1)

        canvas = tk.Canvas(self.config_tab, highlightthickness=0)
        scrollbar = ttk.Scrollbar(
            self.config_tab,
            orient=tk.VERTICAL,
            command=canvas.yview,
        )
        content = ttk.Frame(canvas, padding=6)

        content.bind(
            "<Configure>",
            lambda event: canvas.configure(
                scrollregion=canvas.bbox("all")
            ),
        )

        window_id = canvas.create_window(
            (0, 0),
            window=content,
            anchor="nw",
        )

        canvas.bind(
            "<Configure>",
            lambda event: canvas.itemconfigure(
                window_id,
                width=event.width,
            ),
        )
        canvas.configure(yscrollcommand=scrollbar.set)

        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")

        fields = dataclasses.asdict(self.config)

        for row, (name, value) in enumerate(fields.items()):
            ttk.Label(
                content,
                text=name,
                style="MetricName.TLabel",
            ).grid(
                row=row,
                column=0,
                sticky="w",
                padx=(0, 20),
                pady=3,
            )
            ttk.Label(
                content,
                text=str(value),
                style="MetricValue.TLabel",
            ).grid(
                row=row,
                column=1,
                sticky="w",
                pady=3,
            )

        ttk.Label(
            content,
            text=(
                "Configuration is fixed for this process. Restart the program "
                "with command-line options to change device names or timing."
            ),
            wraplength=900,
        ).grid(
            row=len(fields),
            column=0,
            columnspan=2,
            sticky="w",
            pady=(18, 4),
        )

    def _build_footer(self) -> None:
        footer = ttk.Frame(self.root, padding=(10, 0, 10, 8))
        footer.grid(row=2, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)

        self.footer_text = ttk.Label(
            footer,
            text="Monitor starting…",
        )
        self.footer_text.grid(row=0, column=0, sticky="w")

        ttk.Label(
            footer,
            text=f"Update period: {self.config.sample_period_s:.1f} s",
        ).grid(row=0, column=1, sticky="e")

    def request_refresh(self) -> None:
        self.refresh_event.set()
        self.footer_text.configure(text="Manual refresh requested…")

    def _process_worker_messages(self) -> None:
        newest: MonitorSnapshot | WorkerError | None = None

        while True:
            try:
                newest = self.output_queue.get_nowait()
            except queue.Empty:
                break

        if isinstance(newest, MonitorSnapshot):
            self.latest_snapshot = newest
            self._render_snapshot(newest)
        elif isinstance(newest, WorkerError):
            self._render_worker_error(newest)

        if not self.stop_event.is_set():
            self.root.after(100, self._process_worker_messages)

    def _render_snapshot(self, snapshot: MonitorSnapshot) -> None:
        self._render_header(snapshot)
        self._render_monitor_metrics(snapshot)
        self._render_pps(snapshot.kernel_pps)
        self._render_tracking(snapshot)
        self._render_sources(snapshot.sources)
        self._render_stats(snapshot.source_stats)
        self._render_findings(snapshot.raw_findings)

        self.footer_text.configure(
            text=f"Last update: {snapshot.captured_at}"
        )
        self._append_event_if_changed(snapshot)

    def _render_header(self, snapshot: MonitorSnapshot) -> None:
        foreground, background = self.COLORS[snapshot.level]
        self.header.configure(background=background)

        for widget in (
            self.status_icon,
            self.status_title,
            self.status_summary,
        ):
            widget.configure(
                background=background,
                foreground=foreground,
            )

        # The button container is the last child created in the header.
        for child in self.header.winfo_children():
            if isinstance(child, tk.Frame):
                child.configure(background=background)

        self.status_icon.configure(text=status_symbol(snapshot.level))
        self.status_title.configure(
            text=f"{snapshot.level.label}: Time Synchronization"
        )
        self.status_summary.configure(text=snapshot.summary)

    def _render_monitor_metrics(self, snapshot: MonitorSnapshot) -> None:
        values = {
            "captured": snapshot.captured_at,
            "runtime": format_age(snapshot.runtime_s),
            "grace": (
                f"active; {max(0.0, self.config.startup_grace_s - snapshot.runtime_s):.1f} s remaining"
                if snapshot.in_startup_grace
                else "complete"
            ),
            "chronyd": (
                "reachable"
                if snapshot.chrony_available
                else f"unreachable: {snapshot.chrony_error or 'unknown error'}"
            ),
        }

        for key, value in values.items():
            self.monitor_values[key].configure(text=value)

    def _render_pps(self, status: KernelPpsStatus) -> None:
        values = {
            "device": (
                f"{status.requested_device} "
                f"({'exists' if status.device_exists else 'missing'})"
            ),
            "resolved": status.resolved_device or "—",
            "sysfs": status.sysfs_directory or "—",
            "sysfs_name": status.sysfs_name or "—",
            "assert_sequence": format_integer(status.assert_edge.sequence),
            "assert_age": format_age(status.assert_edge.age_s),
            "clear_sequence": format_integer(status.clear_edge.sequence),
            "clear_age": format_age(status.clear_edge.age_s),
            "freshest_edge": status.freshest_edge or "—",
            "freshest_age": format_age(status.freshest_age_s),
            "advancing": "yes" if status.sequence_advancing else "not this sample",
            "since_change": format_age(status.seconds_since_sequence_change),
        }

        for key, value in values.items():
            self.pps_values[key].configure(text=value)

    def _render_tracking(self, snapshot: MonitorSnapshot) -> None:
        tracking = snapshot.tracking

        if tracking is None:
            values = {
                key: "—" for key in self.tracking_values
            }
        else:
            values = {
                "reference": tracking.reference_id or "—",
                "stratum": format_integer(tracking.stratum),
                "leap": tracking.leap_status,
                "system_time": format_duration(tracking.system_time_s),
                "last_offset": format_duration(tracking.last_offset_s),
                "rms_offset": format_duration(tracking.rms_offset_s),
                "root_delay": format_duration(tracking.root_delay_s),
                "root_dispersion": format_duration(
                    tracking.root_dispersion_s
                ),
                "frequency": (
                    "—"
                    if tracking.frequency_ppm is None
                    else f"{tracking.frequency_ppm:+.6f} ppm"
                ),
                "residual_frequency": (
                    "—"
                    if tracking.residual_frequency_ppm is None
                    else f"{tracking.residual_frequency_ppm:+.6f} ppm"
                ),
                "skew": (
                    "—"
                    if tracking.skew_ppm is None
                    else f"{tracking.skew_ppm:.6f} ppm"
                ),
                "update_interval": format_age(
                    tracking.update_interval_s
                ),
                "ntp_median": format_duration(
                    snapshot.ntp_median_offset_s
                ),
                "ntp_count": str(snapshot.ntp_consensus_sources),
            }

        for key, value in values.items():
            self.tracking_values[key].configure(text=value)

    def _render_sources(
        self,
        sources: tuple[ChronySource, ...],
    ) -> None:
        self.source_tree.delete(*self.source_tree.get_children())

        for source in sources:
            self.source_tree.insert(
                "",
                tk.END,
                values=(
                    source.mode,
                    source.state,
                    source.name,
                    format_integer(source.stratum),
                    format_integer(source.poll),
                    source.reach_text,
                    format_age(source.last_rx_s),
                    format_duration(source.adjusted_offset_s),
                    format_duration(source.measured_offset_s),
                    format_duration(source.estimated_error_s),
                ),
            )

    def _render_stats(
        self,
        stats: tuple[SourceStats, ...],
    ) -> None:
        self.stats_tree.delete(*self.stats_tree.get_children())

        for item in stats:
            self.stats_tree.insert(
                "",
                tk.END,
                values=(
                    item.name,
                    format_integer(item.sample_count),
                    format_integer(item.run_count),
                    format_age(item.span_s),
                    (
                        "—"
                        if item.frequency_ppm is None
                        else f"{item.frequency_ppm:+.6f} ppm"
                    ),
                    (
                        "—"
                        if item.frequency_skew_ppm is None
                        else f"{item.frequency_skew_ppm:.6f} ppm"
                    ),
                    format_duration(item.offset_s),
                    format_duration(item.stddev_s),
                ),
            )

    def _render_findings(
        self,
        findings: tuple[Finding, ...],
    ) -> None:
        self.findings_tree.delete(*self.findings_tree.get_children())

        ordered = sorted(
            findings,
            key=lambda finding: (-int(finding.level), finding.name),
        )

        for finding in ordered:
            self.findings_tree.insert(
                "",
                tk.END,
                values=(
                    finding.level.label,
                    finding.name,
                    finding.message,
                ),
                tags=(finding.level.label,),
            )

    def _append_event_if_changed(
        self,
        snapshot: MonitorSnapshot,
    ) -> None:
        signature = (
            snapshot.level,
            snapshot.summary,
            tuple(
                (finding.level, finding.name, finding.message)
                for finding in snapshot.raw_findings
            ),
        )

        if signature == self.previous_event_signature:
            return

        self.previous_event_signature = signature

        details = "; ".join(
            f"{finding.level.label} {finding.name}: {finding.message}"
            for finding in snapshot.raw_findings
        )

        self._append_log(
            f"{snapshot.captured_at} "
            f"[{snapshot.level.label}] {snapshot.summary}\n"
            f"    {details}\n",
            snapshot.level.label,
        )

    def _append_log(self, text: str, tag: str = "INFO") -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, text, tag)
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _render_worker_error(self, error: WorkerError) -> None:
        foreground, background = self.COLORS[HealthLevel.ERROR]
        self.header.configure(background=background)

        for widget in (
            self.status_icon,
            self.status_title,
            self.status_summary,
        ):
            widget.configure(
                background=background,
                foreground=foreground,
            )

        self.status_icon.configure(text=status_symbol(HealthLevel.ERROR))
        self.status_title.configure(text="ERROR: Monitor Failure")
        self.status_summary.configure(text=error.message)
        self.footer_text.configure(text=f"Failure at {error.captured_at}")
        self._append_log(
            f"{error.captured_at} [ERROR] {error.message}\n",
            "ERROR",
        )

    def clear_log(self) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def save_log(self) -> None:
        filename = filedialog.asksaveasfilename(
            title="Save event log",
            defaultextension=".log",
            filetypes=(
                ("Log files", "*.log"),
                ("Text files", "*.txt"),
                ("All files", "*"),
            ),
        )

        if not filename:
            return

        text = self.log_text.get("1.0", tk.END)

        try:
            pathlib.Path(filename).write_text(text, encoding="utf-8")
        except OSError as exc:
            messagebox.showerror("Save failed", str(exc))
            return

        self.footer_text.configure(text=f"Saved log to {filename}")

    def save_snapshot(self) -> None:
        if self.latest_snapshot is None:
            messagebox.showinfo(
                "No snapshot",
                "The monitor has not received its first snapshot yet.",
            )
            return

        suggested = (
            "time-sync-"
            + dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            + ".json"
        )
        filename = filedialog.asksaveasfilename(
            title="Save monitor snapshot",
            initialfile=suggested,
            defaultextension=".json",
            filetypes=(
                ("JSON files", "*.json"),
                ("All files", "*"),
            ),
        )

        if not filename:
            return

        document = {
            "program": "VN-310 Time Synchronization Health Monitor",
            "configuration": dataclass_to_jsonable(self.config),
            "snapshot": dataclass_to_jsonable(self.latest_snapshot),
        }

        try:
            pathlib.Path(filename).write_text(
                json.dumps(document, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            messagebox.showerror("Save failed", str(exc))
            return

        self.footer_text.configure(text=f"Saved snapshot to {filename}")

    def close(self) -> None:
        self.stop_event.set()

        if self.worker.is_alive():
            self.worker.join(timeout=2.5)

        self.root.destroy()


# ---------------------------------------------------------------------------
# Command-line interface
# ---------------------------------------------------------------------------


def positive_float(value: str) -> float:
    number = float(value)

    if number <= 0:
        raise argparse.ArgumentTypeError("value must be greater than zero")

    return number


def nonnegative_float(value: str) -> float:
    number = float(value)

    if number < 0:
        raise argparse.ArgumentTypeError("value must not be negative")

    return number


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Graphical VN-310 PPS, NMEA, and chrony time-sync "
            "health monitor"
        ),
    )
    parser.add_argument(
        "--sample-period",
        type=positive_float,
        default=1.0,
        metavar="SECONDS",
        help="monitor sampling interval; default: 1.0",
    )
    parser.add_argument(
        "--chronyc-timeout",
        type=positive_float,
        default=2.0,
        metavar="SECONDS",
        help="timeout for each chronyc invocation; default: 2.0",
    )
    parser.add_argument(
        "--startup-grace",
        type=nonnegative_float,
        default=120.0,
        metavar="SECONDS",
        help="acquisition grace period; default: 120",
    )
    parser.add_argument(
        "--pps-device",
        type=pathlib.Path,
        default=pathlib.Path("/dev/pps_vn310"),
        help="stable PPS device/symlink; default: /dev/pps_vn310",
    )
    parser.add_argument(
        "--pps-sysfs-name",
        default="serial0",
        help="expected /sys/class/pps/*/name value; default: serial0",
    )
    parser.add_argument(
        "--pps-source-name",
        default="PPS",
        help="chrony PPS source name/refid; default: PPS",
    )
    parser.add_argument(
        "--nmea-source-name",
        default="NMEA",
        help="chrony NMEA source name/refid; default: NMEA",
    )
    parser.add_argument(
        "--no-require-nmea",
        action="store_true",
        help="do not treat a missing/stale NMEA source as a fault",
    )
    return parser


def main() -> int:
    parser = build_argument_parser()
    args = parser.parse_args()

    config = MonitorConfig(
        sample_period_s=args.sample_period,
        chronyc_timeout_s=args.chronyc_timeout,
        startup_grace_s=args.startup_grace,
        pps_device=args.pps_device,
        pps_sysfs_name=args.pps_sysfs_name,
        pps_source_name=args.pps_source_name,
        nmea_source_name=args.nmea_source_name,
        require_nmea=not args.no_require_nmea,
    )

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"Failed to initialize Tk: {exc}", file=sys.stderr)
        print(
            "Ensure python3-tk is installed and a graphical DISPLAY is "
            "available.",
            file=sys.stderr,
        )
        return 1

    TimeSyncGui(root, config)

    try:
        root.mainloop()
    except KeyboardInterrupt:
        root.destroy()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())