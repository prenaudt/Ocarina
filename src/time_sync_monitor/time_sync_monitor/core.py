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
    if seconds > 60:
        minutes, secs = divmod(seconds, 60)
        return f"{minutes}m {secs:.1f}s"
    return f"{seconds:.1f} s"

def format_reach(source: ChronySource | None) -> str:
    if source is None:
        return "—"
    return source.reach_text or "—"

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
        # Kernel PPS timestamps are CLOCK_REALTIME Unix timestamps.
        realtime_now = time.time()
        # Sequence-stall detection must survive system-clock corrections.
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
# Background monitoring worker
# ---------------------------------------------------------------------------

class TimeSyncMonitor:
    def __init__(self, config: MonitorConfig) -> None:
        self._config = config
        self._chrony = ChronyClient(config.chronyc_timeout_s)
        self._kernel_pps = KernelPpsMonitor(config)
        # Startup grace is elapsed process runtime, not wall-clock time.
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
        # Informational wall-clock capture time; never use for deadlines.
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
