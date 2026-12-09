from __future__ import annotations

import dataclasses
import pathlib
import queue
import threading
from typing import Any

import rclpy
from diagnostic_msgs.msg import DiagnosticArray, DiagnosticStatus, KeyValue
from rclpy.node import Node

from time_sync_monitor.core import (
    Finding,
    HealthLevel,
    MonitorConfig,
    MonitorSnapshot,
    MonitorWorker,
    WorkerError,
    find_source,
)


LEVEL_MAP: dict[HealthLevel, bytes] = {
    HealthLevel.OK: DiagnosticStatus.OK,
    HealthLevel.WARN: DiagnosticStatus.WARN,
    HealthLevel.ERROR: DiagnosticStatus.ERROR,
    HealthLevel.UNKNOWN: DiagnosticStatus.STALE,
}


def key_value(key: str, value: Any) -> KeyValue:
    """Convert a Python value to a diagnostic KeyValue message."""
    message = KeyValue()
    message.key = key

    if value is None:
        message.value = "unknown"
    elif isinstance(value, float):
        message.value = f"{value:.9g}"
    else:
        message.value = str(value)

    return message


class TimeSyncMonitorNode(Node):
    def __init__(self) -> None:
        super().__init__("time_sync_monitor")

        self._declare_parameters()
        self._config = self._load_config()

        self._publisher = self.create_publisher(
            DiagnosticArray,
            "/diagnostics",
            10,
        )

        self._output_queue: queue.Queue[
            MonitorSnapshot | WorkerError
        ] = queue.Queue(maxsize=4)

        # These are the same synchronization objects used by the GUI.
        self._stop_event = threading.Event()
        self._refresh_event = threading.Event()

        self._worker = MonitorWorker(
            self._config,
            self._output_queue,
            self._stop_event,
            self._refresh_event,
        )
        self._worker.start()

        # This timer does not perform monitoring. It only checks the queue.
        self._queue_timer = self.create_timer(
            0.1,
            self._process_worker_messages,
        )

        self.get_logger().info(
            "Time-sync monitor started: "
            f"sample_period={self._config.sample_period_s:.3f}s, "
            f"pps_device={self._config.pps_device}, "
            f"pps_sysfs_name={self._config.pps_sysfs_name!r}"
        )

    def _declare_parameters(self) -> None:
        """
        Declare all ROS parameters used by the time-sync monitor.

        MonitorConfig provides the authoritative defaults. ROS parameters support
        primitive types, so pathlib.Path values must be declared as strings.
        """
        defaults = MonitorConfig()

        # Sampling and startup behavior.
        self.declare_parameter(
            "sample_period_s",
            defaults.sample_period_s,
        )
        self.declare_parameter(
            "chronyc_timeout_s",
            defaults.chronyc_timeout_s,
        )
        self.declare_parameter(
            "startup_grace_s",
            defaults.startup_grace_s,
        )

        # PPS and Chrony source identification.
        self.declare_parameter(
            "pps_device",
            str(defaults.pps_device),
        )
        self.declare_parameter(
            "pps_sysfs_name",
            defaults.pps_sysfs_name,
        )
        self.declare_parameter(
            "pps_source_name",
            defaults.pps_source_name,
        )
        self.declare_parameter(
            "nmea_source_name",
            defaults.nmea_source_name,
        )
        self.declare_parameter(
            "require_nmea",
            defaults.require_nmea,
        )

        # Health-level hysteresis.
        self.declare_parameter(
            "consecutive_failures",
            defaults.consecutive_failures,
        )
        self.declare_parameter(
            "consecutive_recoveries",
            defaults.consecutive_recoveries,
        )

        # Kernel PPS freshness.
        self.declare_parameter(
            "kernel_pps_warn_age_s",
            defaults.kernel_pps_warn_age_s,
        )
        self.declare_parameter(
            "kernel_pps_error_age_s",
            defaults.kernel_pps_error_age_s,
        )

        # Chrony PPS freshness.
        self.declare_parameter(
            "chrony_pps_warn_age_s",
            defaults.chrony_pps_warn_age_s,
        )
        self.declare_parameter(
            "chrony_pps_error_age_s",
            defaults.chrony_pps_error_age_s,
        )

        # Chrony NMEA freshness.
        self.declare_parameter(
            "nmea_warn_age_s",
            defaults.nmea_warn_age_s,
        )
        self.declare_parameter(
            "nmea_error_age_s",
            defaults.nmea_error_age_s,
        )

        # Current system offset thresholds.
        self.declare_parameter(
            "offset_warn_s",
            defaults.offset_warn_s,
        )
        self.declare_parameter(
            "offset_error_s",
            defaults.offset_error_s,
        )
        self.declare_parameter(
            "offset_critical_s",
            defaults.offset_critical_s,
        )

        # RMS offset thresholds.
        self.declare_parameter(
            "rms_offset_warn_s",
            defaults.rms_offset_warn_s,
        )
        self.declare_parameter(
            "rms_offset_error_s",
            defaults.rms_offset_error_s,
        )

        # Root-dispersion thresholds.
        self.declare_parameter(
            "root_dispersion_warn_s",
            defaults.root_dispersion_warn_s,
        )
        self.declare_parameter(
            "root_dispersion_error_s",
            defaults.root_dispersion_error_s,
        )
        self.declare_parameter(
            "root_dispersion_critical_s",
            defaults.root_dispersion_critical_s,
        )

        # PPS source standard-deviation thresholds.
        self.declare_parameter(
            "pps_stddev_warn_s",
            defaults.pps_stddev_warn_s,
        )
        self.declare_parameter(
            "pps_stddev_error_s",
            defaults.pps_stddev_error_s,
        )

        # Independent NTP-source consensus thresholds.
        self.declare_parameter(
            "ntp_consensus_min_sources",
            defaults.ntp_consensus_min_sources,
        )
        self.declare_parameter(
            "ntp_consensus_warn_s",
            defaults.ntp_consensus_warn_s,
        )
        self.declare_parameter(
            "ntp_consensus_error_s",
            defaults.ntp_consensus_error_s,
        )
        self.declare_parameter(
            "integer_second_tolerance_s",
            defaults.integer_second_tolerance_s,
        )

        # ROS diagnostic metadata; this is not a MonitorConfig field.
        self.declare_parameter(
            "hardware_id",
            "vn310",
        )

    def _load_config(self) -> MonitorConfig:
        """
        Load declared ROS parameters into MonitorConfig.

        ROS parameters contain primitive values. Convert pps_device back to
        pathlib.Path because that is the type expected by MonitorConfig.
        """
        defaults = MonitorConfig()

        return dataclasses.replace(
            defaults,
            sample_period_s=float(
                self.get_parameter("sample_period_s").value
            ),
            chronyc_timeout_s=float(
                self.get_parameter("chronyc_timeout_s").value
            ),
            startup_grace_s=float(
                self.get_parameter("startup_grace_s").value
            ),
            pps_device=pathlib.Path(
                str(self.get_parameter("pps_device").value)
            ),
            pps_sysfs_name=str(
                self.get_parameter("pps_sysfs_name").value
            ),
            pps_source_name=str(
                self.get_parameter("pps_source_name").value
            ),
            nmea_source_name=str(
                self.get_parameter("nmea_source_name").value
            ),
            require_nmea=bool(
                self.get_parameter("require_nmea").value
            ),
            consecutive_failures=int(
                self.get_parameter("consecutive_failures").value
            ),
            consecutive_recoveries=int(
                self.get_parameter("consecutive_recoveries").value
            ),
            kernel_pps_warn_age_s=float(
                self.get_parameter("kernel_pps_warn_age_s").value
            ),
            kernel_pps_error_age_s=float(
                self.get_parameter("kernel_pps_error_age_s").value
            ),
            chrony_pps_warn_age_s=float(
                self.get_parameter("chrony_pps_warn_age_s").value
            ),
            chrony_pps_error_age_s=float(
                self.get_parameter("chrony_pps_error_age_s").value
            ),
            nmea_warn_age_s=float(
                self.get_parameter("nmea_warn_age_s").value
            ),
            nmea_error_age_s=float(
                self.get_parameter("nmea_error_age_s").value
            ),
            offset_warn_s=float(
                self.get_parameter("offset_warn_s").value
            ),
            offset_error_s=float(
                self.get_parameter("offset_error_s").value
            ),
            offset_critical_s=float(
                self.get_parameter("offset_critical_s").value
            ),
            rms_offset_warn_s=float(
                self.get_parameter("rms_offset_warn_s").value
            ),
            rms_offset_error_s=float(
                self.get_parameter("rms_offset_error_s").value
            ),
            root_dispersion_warn_s=float(
                self.get_parameter("root_dispersion_warn_s").value
            ),
            root_dispersion_error_s=float(
                self.get_parameter("root_dispersion_error_s").value
            ),
            root_dispersion_critical_s=float(
                self.get_parameter("root_dispersion_critical_s").value
            ),
            pps_stddev_warn_s=float(
                self.get_parameter("pps_stddev_warn_s").value
            ),
            pps_stddev_error_s=float(
                self.get_parameter("pps_stddev_error_s").value
            ),
            ntp_consensus_min_sources=int(
                self.get_parameter("ntp_consensus_min_sources").value
            ),
            ntp_consensus_warn_s=float(
                self.get_parameter("ntp_consensus_warn_s").value
            ),
            ntp_consensus_error_s=float(
                self.get_parameter("ntp_consensus_error_s").value
            ),
            integer_second_tolerance_s=float(
                self.get_parameter("integer_second_tolerance_s").value
            ),
        )

    def _process_worker_messages(self) -> None:
        """
        Drain the worker queue without blocking the ROS executor.

        MonitorWorker performs the potentially slow work. This callback only
        converts completed results into ROS messages.
        """
        latest: MonitorSnapshot | WorkerError | None = None

        while True:
            try:
                latest = self._output_queue.get_nowait()
            except queue.Empty:
                break

        if latest is None:
            return

        if isinstance(latest, WorkerError):
            self._publish_worker_error(latest)
        else:
            self._publish_snapshot(latest)

    def _publish_snapshot(self, snapshot: MonitorSnapshot) -> None:
        message = DiagnosticArray()
        message.header.stamp = self.get_clock().now().to_msg()
        message.status = [
            self._make_overall_status(snapshot),
            self._make_kernel_pps_status(snapshot),
            self._make_chrony_status(snapshot),
            self._make_chrony_pps_status(snapshot),
            self._make_chrony_nmea_status(snapshot),
            self._make_ntp_consensus_status(snapshot),
        ]

        self._publisher.publish(message)

    def _hardware_id(self) -> str:
        return str(self.get_parameter("hardware_id").value)


    def _make_status(
        self,
        *,
        name: str,
        level: bytes,
        message: str,
        values: list[KeyValue],
    ) -> DiagnosticStatus:
        status = DiagnosticStatus()
        status.name = name
        status.hardware_id = self._hardware_id()
        status.level = level
        status.message = message
        status.values = values
        return status


    def _status_from_findings(
        self,
        *,
        name: str,
        healthy_message: str,
        findings: list[Finding],
        values: list[KeyValue],
    ) -> DiagnosticStatus:
        if not findings:
            return self._make_status(
                name=name,
                level=DiagnosticStatus.OK,
                message=healthy_message,
                values=values,
            )

        level: bytes

        if any(
            finding.level == HealthLevel.ERROR
            for finding in findings
        ):
            level = DiagnosticStatus.ERROR
        elif any(
            finding.level == HealthLevel.WARN
            for finding in findings
        ):
            level = DiagnosticStatus.WARN
        else:
            level = DiagnosticStatus.STALE

        message = "; ".join(
            finding.message
            for finding in findings
        )

        return self._make_status(
            name=name,
            level=level,
            message=message,
            values=values,
        )


    def _select_findings(
        self,
        snapshot: MonitorSnapshot,
        names: set[str],
    ) -> list[Finding]:
        return [
            finding
            for finding in snapshot.raw_findings
            if finding.name in names
        ]


    def _make_overall_status(
        self,
        snapshot: MonitorSnapshot,
    ) -> DiagnosticStatus:
        status = DiagnosticStatus()
        status.name = "time_sync/overall"
        status.hardware_id = self._hardware_id()
        status.level = LEVEL_MAP.get(
            snapshot.level,
            DiagnosticStatus.STALE,
        )
        status.message = snapshot.summary

        pps = snapshot.kernel_pps
        tracking = snapshot.tracking

        values = [
            key_value("captured_at", snapshot.captured_at),
            key_value("runtime_s", snapshot.runtime_s),
            key_value(
                "in_startup_grace",
                snapshot.in_startup_grace,
            ),
            key_value(
                "chrony.available",
                snapshot.chrony_available,
            ),
            key_value(
                "chrony.error",
                snapshot.chrony_error,
            ),
            key_value(
                "pps.requested_device",
                pps.requested_device,
            ),
            key_value(
                "pps.device_exists",
                pps.device_exists,
            ),
            key_value(
                "pps.resolved_device",
                pps.resolved_device,
            ),
            key_value(
                "pps.sysfs_directory",
                pps.sysfs_directory,
            ),
            key_value(
                "pps.sysfs_name",
                pps.sysfs_name,
            ),
            key_value(
                "pps.freshest_edge",
                pps.freshest_edge,
            ),
            key_value(
                "pps.freshest_age_s",
                pps.freshest_age_s,
            ),
            key_value(
                "pps.assert_sequence",
                pps.assert_edge.sequence,
            ),
            key_value(
                "pps.assert_age_s",
                pps.assert_edge.age_s,
            ),
            key_value(
                "pps.clear_sequence",
                pps.clear_edge.sequence,
            ),
            key_value(
                "pps.clear_age_s",
                pps.clear_edge.age_s,
            ),
            key_value(
                "pps.sequence_advancing",
                pps.sequence_advancing,
            ),
            key_value(
                "pps.seconds_since_sequence_change",
                pps.seconds_since_sequence_change,
            ),
            key_value(
                "ntp.median_offset_s",
                snapshot.ntp_median_offset_s,
            ),
            key_value(
                "ntp.consensus_sources",
                snapshot.ntp_consensus_sources,
            ),
        ]

        if tracking is not None:
            values.extend(
                [
                    key_value(
                        "chrony.reference_id",
                        tracking.reference_id,
                    ),
                    key_value(
                        "chrony.stratum",
                        tracking.stratum,
                    ),
                    key_value(
                        "chrony.leap_status",
                        tracking.leap_status,
                    ),
                    key_value(
                        "chrony.system_time_s",
                        tracking.system_time_s,
                    ),
                    key_value(
                        "chrony.rms_offset_s",
                        tracking.rms_offset_s,
                    ),
                    key_value(
                        "chrony.root_dispersion_s",
                        tracking.root_dispersion_s,
                    ),
                ]
            )

        pps_source = find_source(
            snapshot.sources,
            self._config.pps_source_name,
        )
        if pps_source is not None:
            values.extend(
                [
                    key_value(
                        "chrony.pps_state",
                        pps_source.state,
                    ),
                    key_value(
                        "chrony.pps_reach",
                        pps_source.reach_text,
                    ),
                    key_value(
                        "chrony.pps_last_rx_s",
                        pps_source.last_rx_s,
                    ),
                ]
            )

        nmea_source = find_source(
            snapshot.sources,
            self._config.nmea_source_name,
        )
        if nmea_source is not None:
            values.extend(
                [
                    key_value(
                        "chrony.nmea_state",
                        nmea_source.state,
                    ),
                    key_value(
                        "chrony.nmea_reach",
                        nmea_source.reach_text,
                    ),
                    key_value(
                        "chrony.nmea_last_rx_s",
                        nmea_source.last_rx_s,
                    ),
                ]
            )

        for index, finding in enumerate(snapshot.raw_findings):
            values.extend(
                [
                    key_value(
                        f"finding.{index}.level",
                        finding.level.label,
                    ),
                    key_value(
                        f"finding.{index}.name",
                        finding.name,
                    ),
                    key_value(
                        f"finding.{index}.message",
                        finding.message,
                    ),
                ]
            )

        status.values = values
        return status

    def _make_kernel_pps_status(
        self,
        snapshot: MonitorSnapshot,
    ) -> DiagnosticStatus:
        pps = snapshot.kernel_pps

        findings = self._select_findings(
            snapshot,
            {
                "PPS device",
                "Kernel PPS",
                "Kernel PPS event",
                "Kernel PPS sequence",
            },
        )

        values = [
            key_value("captured_at", snapshot.captured_at),
            key_value("requested_device", pps.requested_device),
            key_value("device_exists", pps.device_exists),
            key_value("resolved_device", pps.resolved_device),
            key_value("sysfs_directory", pps.sysfs_directory),
            key_value("sysfs_name", pps.sysfs_name),
            key_value("freshest_edge", pps.freshest_edge),
            key_value("freshest_age_s", pps.freshest_age_s),
            key_value("assert_sequence", pps.assert_edge.sequence),
            key_value("assert_age_s", pps.assert_edge.age_s),
            key_value("clear_sequence", pps.clear_edge.sequence),
            key_value("clear_age_s", pps.clear_edge.age_s),
            key_value(
                "sequence_advancing",
                pps.sequence_advancing,
            ),
            key_value(
                "seconds_since_sequence_change",
                pps.seconds_since_sequence_change,
            ),
            key_value("error", pps.error),
        ]

        return self._status_from_findings(
            name="time_sync/kernel_pps",
            healthy_message="Kernel PPS events are fresh and advancing",
            findings=findings,
            values=values,
        )

    def _make_chrony_status(
        self,
        snapshot: MonitorSnapshot,
    ) -> DiagnosticStatus:
        findings = self._select_findings(
            snapshot,
            {
                "chronyd",
                "Leap status",
                "System time offset",
                "RMS offset",
                "Root dispersion",
            },
        )

        values = [
            key_value("captured_at", snapshot.captured_at),
            key_value("available", snapshot.chrony_available),
            key_value("error", snapshot.chrony_error),
        ]

        tracking = snapshot.tracking

        if tracking is not None:
            values.extend(
                [
                    key_value(
                        "reference_id",
                        tracking.reference_id,
                    ),
                    key_value("stratum", tracking.stratum),
                    key_value(
                        "reference_time",
                        tracking.reference_time,
                    ),
                    key_value(
                        "leap_status",
                        tracking.leap_status,
                    ),
                    key_value(
                        "system_time_s",
                        tracking.system_time_s,
                    ),
                    key_value(
                        "last_offset_s",
                        tracking.last_offset_s,
                    ),
                    key_value(
                        "rms_offset_s",
                        tracking.rms_offset_s,
                    ),
                    key_value(
                        "root_delay_s",
                        tracking.root_delay_s,
                    ),
                    key_value(
                        "root_dispersion_s",
                        tracking.root_dispersion_s,
                    ),
                ]
            )

        if not snapshot.chrony_available:
            return self._make_status(
                name="time_sync/chrony",
                level=DiagnosticStatus.ERROR,
                message=(
                    snapshot.chrony_error
                    or "chronyc could not communicate with chronyd"
                ),
                values=values,
            )

        if tracking is None:
            return self._make_status(
                name="time_sync/chrony",
                level=DiagnosticStatus.STALE,
                message="Chrony tracking data is unavailable",
                values=values,
            )

        return self._status_from_findings(
            name="time_sync/chrony",
            healthy_message="Chrony tracking is healthy",
            findings=findings,
            values=values,
        )

    def _make_chrony_pps_status(
        self,
        snapshot: MonitorSnapshot,
    ) -> DiagnosticStatus:
        findings = self._select_findings(
            snapshot,
            {
                "Chrony PPS",
                "Chrony PPS reach",
                "Chrony PPS age",
                "Chrony PPS selection",
                "PPS statistics",
                "PPS standard deviation",
            },
        )

        pps_source = find_source(
            snapshot.sources,
            self._config.pps_source_name,
        )

        values = [
            key_value("captured_at", snapshot.captured_at),
            key_value(
                "configured_source_name",
                self._config.pps_source_name,
            ),
        ]

        if pps_source is not None:
            values.extend(
                [
                    key_value("state", pps_source.state),
                    key_value("stratum", pps_source.stratum),
                    key_value("poll", pps_source.poll),
                    key_value("reach", pps_source.reach_text),
                    key_value("last_rx_s", pps_source.last_rx_s),
                    key_value(
                        "adjusted_offset_s",
                        pps_source.adjusted_offset_s,
                    ),
                    key_value(
                        "measured_offset_s",
                        pps_source.measured_offset_s,
                    ),
                    key_value(
                        "estimated_error_s",
                        pps_source.estimated_error_s,
                    ),
                ]
            )

        if not snapshot.chrony_available:
            return self._make_status(
                name="time_sync/chrony_pps",
                level=DiagnosticStatus.STALE,
                message="PPS refclock cannot be evaluated because Chrony is unavailable",
                values=values,
            )

        return self._status_from_findings(
            name="time_sync/chrony_pps",
            healthy_message="Chrony PPS refclock is healthy and selected",
            findings=findings,
            values=values,
        )

    def _make_chrony_nmea_status(
        self,
        snapshot: MonitorSnapshot,
    ) -> DiagnosticStatus:
        findings = self._select_findings(
            snapshot,
            {
                "NMEA",
                "NMEA reach",
                "NMEA age",
                "NMEA statistics",
            },
        )

        nmea_source = find_source(
            snapshot.sources,
            self._config.nmea_source_name,
        )

        values = [
            key_value("captured_at", snapshot.captured_at),
            key_value("required", self._config.require_nmea),
            key_value(
                "configured_source_name",
                self._config.nmea_source_name,
            ),
        ]

        if nmea_source is not None:
            values.extend(
                [
                    key_value("state", nmea_source.state),
                    key_value("stratum", nmea_source.stratum),
                    key_value("poll", nmea_source.poll),
                    key_value("reach", nmea_source.reach_text),
                    key_value(
                        "last_rx_s",
                        nmea_source.last_rx_s,
                    ),
                    key_value(
                        "adjusted_offset_s",
                        nmea_source.adjusted_offset_s,
                    ),
                    key_value(
                        "measured_offset_s",
                        nmea_source.measured_offset_s,
                    ),
                    key_value(
                        "estimated_error_s",
                        nmea_source.estimated_error_s,
                    ),
                ]
            )

        if not self._config.require_nmea:
            return self._make_status(
                name="time_sync/chrony_nmea",
                level=DiagnosticStatus.OK,
                message="NMEA monitoring is disabled",
                values=values,
            )

        if not snapshot.chrony_available:
            return self._make_status(
                name="time_sync/chrony_nmea",
                level=DiagnosticStatus.STALE,
                message="NMEA refclock cannot be evaluated because Chrony is unavailable",
                values=values,
            )

        return self._status_from_findings(
            name="time_sync/chrony_nmea",
            healthy_message="Chrony NMEA refclock is healthy",
            findings=findings,
            values=values,
        )

    def _make_ntp_consensus_status(
        self,
        snapshot: MonitorSnapshot,
    ) -> DiagnosticStatus:
        findings = self._select_findings(
            snapshot,
            {
                "NTP consensus",
            },
        )

        values = [
            key_value("captured_at", snapshot.captured_at),
            key_value(
                "median_offset_s",
                snapshot.ntp_median_offset_s,
            ),
            key_value(
                "consensus_sources",
                snapshot.ntp_consensus_sources,
            ),
            key_value(
                "minimum_sources",
                self._config.ntp_consensus_min_sources,
            ),
            key_value(
                "warn_threshold_s",
                self._config.ntp_consensus_warn_s,
            ),
            key_value(
                "error_threshold_s",
                self._config.ntp_consensus_error_s,
            ),
            key_value(
                "integer_second_tolerance_s",
                self._config.integer_second_tolerance_s,
            ),
        ]

        if not snapshot.chrony_available:
            return self._make_status(
                name="time_sync/ntp_consensus",
                level=DiagnosticStatus.STALE,
                message="NTP consensus cannot be evaluated because Chrony is unavailable",
                values=values,
            )

        if (
            snapshot.ntp_consensus_sources
            < self._config.ntp_consensus_min_sources
        ):
            return self._make_status(
                name="time_sync/ntp_consensus",
                level=DiagnosticStatus.STALE,
                message=(
                    "Insufficient eligible network sources: "
                    f"{snapshot.ntp_consensus_sources}/"
                    f"{self._config.ntp_consensus_min_sources}"
                ),
                values=values,
            )

        return self._status_from_findings(
            name="time_sync/ntp_consensus",
            healthy_message="Independent NTP sources agree",
            findings=findings,
            values=values,
        )
    
    def _publish_worker_error(self, error: WorkerError) -> None:
        message = DiagnosticArray()
        message.header.stamp = self.get_clock().now().to_msg()

        common_values = [
            key_value("captured_at", error.captured_at),
            key_value("worker_error", error.message),
        ]

        message.status = [
            self._make_status(
                name="time_sync/overall",
                level=DiagnosticStatus.ERROR,
                message=error.message,
                values=list(common_values),
            ),
            self._make_status(
                name="time_sync/kernel_pps",
                level=DiagnosticStatus.STALE,
                message="Monitor worker failed; status unavailable",
                values=list(common_values),
            ),
            self._make_status(
                name="time_sync/chrony",
                level=DiagnosticStatus.STALE,
                message="Monitor worker failed; status unavailable",
                values=list(common_values),
            ),
            self._make_status(
                name="time_sync/chrony_pps",
                level=DiagnosticStatus.STALE,
                message="Monitor worker failed; status unavailable",
                values=list(common_values),
            ),
            self._make_status(
                name="time_sync/chrony_nmea",
                level=DiagnosticStatus.STALE,
                message="Monitor worker failed; status unavailable",
                values=list(common_values),
            ),
            self._make_status(
                name="time_sync/ntp_consensus",
                level=DiagnosticStatus.STALE,
                message="Monitor worker failed; status unavailable",
                values=list(common_values),
            ),
        ]

        self._publisher.publish(message)

    def destroy_node(self) -> None:
        self.get_logger().info("Stopping time-sync monitor worker")

        self._stop_event.set()
        self._refresh_event.set()

        if self._worker.is_alive():
            self._worker.join(
                timeout=max(2.0, self._config.chronyc_timeout_s * 4.0)
            )

        super().destroy_node()


def main(args: list[str] | None = None) -> None:
    rclpy.init(args=args)
    node = TimeSyncMonitorNode()

    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()

        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()