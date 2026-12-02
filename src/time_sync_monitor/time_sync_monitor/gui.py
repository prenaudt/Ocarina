from __future__ import annotations

import argparse
import json
import pathlib
import queue
import sys
import tkinter as tk

from tkinter import filedialog, messagebox, ttk
from typing import Any

from time_sync_monitor.core import (
    ChronySource,
    HealthLevel,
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