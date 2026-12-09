from __future__ import annotations

import argparse
import json
import pathlib
import queue
import sys
import threading
import dataclasses
import datetime as dt
import tkinter as tk

from tkinter import filedialog, messagebox, ttk
from typing import Any

from time_sync_monitor.core import (
    ChronySource,
    Finding,
    HealthLevel,
    KernelPpsStatus,
    MonitorConfig,
    MonitorSnapshot,
    MonitorWorker,
    SourceStats,
    TrackingStatus,
    WorkerError,
    dataclass_to_jsonable,
    find_source,
    find_stats,
    format_age,
    format_duration,
)

# ---------------------------------------------------------------------------
# Formatting and parsing helpers
# ---------------------------------------------------------------------------
def status_symbol(level: HealthLevel) -> str:
    return {
        HealthLevel.OK: "●",
        HealthLevel.WARN: "▲",
        HealthLevel.ERROR: "✖",
        HealthLevel.UNKNOWN: "?",
    }[level]

def format_integer(value: int | None) -> str:
    return "—" if value is None else str(value)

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
