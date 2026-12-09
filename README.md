# ROS2 Node Startup

### If needed, rebuild docker image

From the repo root:

```bash
sudo docker build \
    --network=host \
    --file docker/Dockerfile \
    --tag time-sync-monitor:jazzy \
    .
```

### Find the host PPS device

Run on the host:

```bash
PPS_SYSFS="$(
    grep -lx 'serial0' /sys/class/pps/pps*/name 2>/dev/null |
    head -n 1
)"

if [ -z "$PPS_SYSFS" ]; then
    echo "ERROR: no PPS source named serial0 found"
else
    PPS_DEVICE="/dev/$(basename "$(dirname "$PPS_SYSFS")")"
    echo "PPS_DEVICE=$PPS_DEVICE"
fi
```

Validate:
```bash
test -n "$PPS_DEVICE" &&
test -c "$PPS_DEVICE" &&
echo "Valid PPS device: $PPS_DEVICE"
```

### Start a new container

```bash
sudo docker run --rm -it \
    --name time-sync-monitor \
    --network host \
    --device "${PPS_DEVICE}:/dev/pps_vn310" \
    time-sync-monitor:jazzy
```

### Source ROS inside container

```bash
source /opt/ros/jazzy/setup.bash
source /ros2_ws/install/setup.bash
```

Confirm packages installed:
```bash
ros2 pkg list | grep '^time_sync_monitor$'
ros2 pkg executables time_sync_monitor
```

### Verify PPS Mapping

```bash
ls -l /dev/pps_vn310
test -c /dev/pps_vn310 &&
    echo "PPS device mapping successful"
```

Inspect Serial:
```bash
for path in /sys/class/pps/pps*; do
    printf '%s: ' "$path"
    cat "$path/name"
done
```

### Launch Node
```bash
ros2 launch time_sync_monitor time_sync_monitor.launch.py
```

# Check Diagnostics

### Open container

```bash
sudo docker exec -it time-sync-monitor bash
```

Source ROS:
```bash
source /opt/ros/jazzy/setup.bash
source /ros2_ws/install/setup.bash
```

### Verify node loaded params
```bash
ros2 node list
```

List parameters:
```bash
ros2 param list /time_sync_monitor | sort
```

Dump alues:
```bash
ros2 param dump /time_sync_monitor
```

### Verify /diagnostics

```bash
ros2 topic echo /diagnostics --once
ros2 topic hz /diagnostics
```

# Simple program executable

```bash
sudo apt update
sudo apt install python3-tk chrony

chmod +x timeSync_monitor.py
./timeSync_monitor.py
```

For the current VN-310 configuration:
```bash
./timeSync_monitor.py \
--pps-device /dev/pps_vn310 \
--pps-sysfs-name serial0 \
--pps-source-name PPS \
--nmea-source-name NMEA \
--startup-grace 120
```

If NMEA has not yet been added to chrony
```bash
./timeSync_monitor.py --no-require-nmea
```

The program deliberately uses:

    chronyc -c -n tracking
    chronyc -c -n sources
    chronyc -c -n sourcestats
    /sys/class/pps/pps*/assert
    /sys/class/pps/pps*/clear

# VN-310 Time Synchronization Health Monitor

A Python 3 graphical application for monitoring the health of a Linux time-synchronization stack built around:

- A VectorNav VN-310 GNSS/INS
- A 1 PPS signal received through a serial port's DCD input
- Linux PPS line discipline (`pps_ldisc`)
- A stable PPS device link such as `/dev/pps_vn310`
- Chrony/`chronyd`
- A serial time-of-day source such as NMEA

The monitor combines low-level kernel PPS observations with Chrony's synchronization state. It detects missing devices, stale PPS events, stopped sequence counters, degraded Chrony reachability, excessive clock offsets, unavailable NMEA, and disagreement with network time sources.

The application is implemented with Python's standard-library `tkinter` GUI toolkit. Chrony commands run in a background worker thread so that a slow or failed `chronyc` invocation does not freeze the interface.

---

## Table of Contents

1. [Purpose](#purpose)
2. [System Context](#system-context)
3. [What the Program Monitors](#what-the-program-monitors)
4. [Requirements](#requirements)
5. [Installation](#installation)
6. [Running the Program](#running-the-program)
7. [Command-Line Options](#command-line-options)
8. [GUI Tabs](#gui-tabs)
9. [Health Levels](#health-levels)
10. [Health Checks and Thresholds](#health-checks-and-thresholds)
11. [Program Architecture](#program-architecture)
12. [Main Program Components](#main-program-components)
13. [Kernel PPS Monitoring](#kernel-pps-monitoring)
14. [Chrony Monitoring](#chrony-monitoring)
15. [NTP Consensus Check](#ntp-consensus-check)
16. [Startup Grace and Hysteresis](#startup-grace-and-hysteresis)
17. [Snapshot and Event-Log Export](#snapshot-and-event-log-export)
18. [Expected System Configuration](#expected-system-configuration)
19. [Validation Procedures](#validation-procedures)
20. [Troubleshooting](#troubleshooting)
21. [Known Limitations](#known-limitations)
22. [Safety and Operational Notes](#safety-and-operational-notes)
23. [Development and Testing](#development-and-testing)
24. [Future ROS 2 Integration](#future-ros-2-integration)

---

## Purpose

A time-synchronization system can fail at several independent layers:

1. The VN-310 may stop generating PPS.
2. The electrical PPS signal may not reach the host.
3. The UART may see DCD changes but fail to expose them as PPS events.
4. `pps_ldisc` or `ldattach` may not be active.
5. The stable device link may be absent or point to the wrong PPS device.
6. Chrony may not be reading PPS.
7. Chrony may read PPS but fail to select it.
8. The NMEA source used to identify the UTC second may be missing.
9. The system clock may remain inaccurate despite apparently active sources.
10. Independent network sources may disagree with the GNSS-derived time.

No single command covers all of those layers. This program combines:

- `/dev/pps_vn310` device checks
- `/sys/class/pps` kernel PPS data
- `chronyc tracking`
- `chronyc sources`
- `chronyc sourcestats`

The result is a single operator-facing health state with supporting diagnostic detail.

---

## System Context

The expected data path is:

```text
VN-310 GPS_PPS
    │
    ▼
MAX3232 level conversion and inversion
    │
    ▼
Neousys COM1 DCD
    │
    ▼
Linux serial driver
    │
    ▼
pps_ldisc / ldattach
    │
    ▼
/dev/ppsN
    │
    ├── stable udev link: /dev/pps_vn310
    │
    ▼
chronyd PPS refclock
    │
    ├── locked to NMEA time-of-day
    │
    └── disciplines CLOCK_REALTIME
```

The MAX3232 inverts the signal. In the observed installation, DCD goes low at the first edge and returns high about 100 ms later. Therefore, the kernel PPS `clear` event is expected to represent the on-time edge, while the other edge occurs approximately 100 ms later [1].

Verify this on the actual vehicle before relying on the assumption. The correct edge is the one closest to a UTC integer-second boundary.

A PPS source supplies an accurate second boundary, but it normally cannot determine which UTC second that boundary represents. A time-of-day source, such as the VN-310 NMEA output, is therefore required for an unambiguous UTC solution. Chrony can lock PPS to an NMEA refclock using a configuration such as:

```conf
refclock PPS /dev/pps_vn310:clear refid PPS lock NMEA trust prefer poll 2
```

Only use `lock NMEA` when a corresponding Chrony source is configured with `refid NMEA`.

---

## What the Program Monitors

### Kernel PPS state

The application checks:

- Whether `/dev/pps_vn310` exists
- Where `/dev/pps_vn310` resolves
- Whether `/sys/class/pps/pps*/name` contains the expected source name
- Assert timestamp and sequence number
- Clear timestamp and sequence number
- Age of each edge
- Freshest available PPS edge
- Whether either sequence counter is advancing
- How long it has been since a sequence changed

The numeric PPS device name is deliberately not hard-coded. Linux may assign a different `/dev/ppsN` number after reboot or when another PPS source is added. The program finds the device whose sysfs `name` matches `serial0`.

### Chrony tracking state

The application reads:

- Reference ID
- Stratum
- Reference time
- System-time offset
- Last offset
- RMS offset
- Frequency correction
- Residual frequency
- Clock skew
- Root delay
- Root dispersion
- Update interval
- Leap status

### Chrony source state

For each source, the application displays:

- Source mode
- Selection state
- Name or numeric address
- Stratum
- Poll interval
- Reachability register
- Age of the most recent sample
- Adjusted offset
- Measured offset
- Estimated error

### Chrony source statistics

For each source, the application displays:

- Number of retained samples
- Number of regression runs
- Sample span
- Estimated frequency
- Frequency skew
- Estimated offset
- Standard deviation

### Cross-source checks

The monitor also:

- Locates the configured PPS source by name
- Locates the configured NMEA source by name
- Checks PPS selection state
- Checks PPS and NMEA reachability
- Checks retained sample counts
- Evaluates PPS standard deviation
- Calculates the median offset of usable network time sources
- Detects an approximate one-second disagreement between network time and the current clock

---

## Requirements

### Operating system

The application is intended for Linux because it depends on:

- `/sys/class/pps`
- `/dev/pps*`
- Linux PPS sequence counters
- `chronyc`
- A running `chronyd` process

It is not portable to Windows or macOS without replacing the PPS and Chrony back ends.

### Software

Required:

- Python 3.10 or newer
- Tkinter
- Chrony
- A graphical display server
- Linux kernel PPS support

Recommended:

- `pps-tools`
- `systemd`
- `udev`
- `pps_core`
- `pps_ldisc`

Install the normal runtime dependencies on Ubuntu:

```bash
sudo apt update
sudo apt install python3 python3-tk chrony pps-tools
```

Check Python:

```bash
python3 --version
```

Check Tkinter:

```bash
python3 -m tkinter
```

A small Tk demonstration window should open.

Check Chrony:

```bash
chronyc tracking
chronyc sources -v
chronyc sourcestats -v
```

Check PPS support:

```bash
grep -w pps /proc/tty/ldiscs
lsmod | grep -E '(^|_)pps'
```

---

## Installation

Assuming the application is saved as `timeSync_monitor.py`:

```bash
mkdir -p ~/vn310-time-monitor
cp timeSync_monitor.py ~/vn310-time-monitor/
cd ~/vn310-time-monitor

chmod +x timeSync_monitor.py
```

Run a syntax check:

```bash
python3 -m py_compile timeSync_monitor.py
```

Display command-line help:

```bash
./timeSync_monitor.py --help
```

No third-party Python packages are required.

### Optional system-wide installation

```bash
sudo install -m 0755 timeSync_monitor.py \
    /usr/local/bin/vn310-time-monitor
```

Run it with:

```bash
vn310-time-monitor
```

---

## Running the Program

### Default configuration

```bash
./timeSync_monitor.py
```

The defaults expect:

```text
PPS device:        /dev/pps_vn310
PPS sysfs name:    serial0
Chrony PPS refid:  PPS
Chrony NMEA refid: NMEA
Sampling period:   1 second
Startup grace:     120 seconds
```

### Explicit configuration

```bash
./timeSync_monitor.py \
    --pps-device /dev/pps_vn310 \
    --pps-sysfs-name serial0 \
    --pps-source-name PPS \
    --nmea-source-name NMEA \
    --sample-period 1.0 \
    --chronyc-timeout 2.0 \
    --startup-grace 120
```

### Run without requiring NMEA

Use this only when the system intentionally does not have an NMEA refclock:

```bash
./timeSync_monitor.py --no-require-nmea
```

This suppresses NMEA-specific health faults. It does not solve the fundamental ambiguity of using PPS without a time-of-day source.

### Remote or headless operation

Tkinter requires a graphical display. When using SSH with X11 forwarding:

```bash
ssh -X user@vehicle-computer
./timeSync_monitor.py
```

If Tk cannot connect to a display, it reports an error similar to:

```text
Failed to initialize Tk: no display name and no $DISPLAY environment variable
```

For permanently headless monitoring, the collection and health-evaluation classes should be reused in a CLI daemon or ROS 2 diagnostic node rather than running the Tk interface.

---

## Command-Line Options

Display all options:

```bash
./timeSync_monitor.py --help
```

### `--sample-period SECONDS`

Time between monitoring cycles.

Default:

```text
1.0
```

Example:

```bash
./timeSync_monitor.py --sample-period 0.5
```

Each monitoring cycle invokes three `chronyc` commands, so extremely short periods can create unnecessary process and Chrony control-socket activity.

### `--chronyc-timeout SECONDS`

Maximum duration allowed for each `chronyc` command.

Default:

```text
2.0
```

Example:

```bash
./timeSync_monitor.py --chronyc-timeout 5
```

A timeout is reported as a Chrony availability failure.

### `--startup-grace SECONDS`

Duration after program startup during which source acquisition failures may be downgraded.

Default:

```text
120
```

Example:

```bash
./timeSync_monitor.py --startup-grace 60
```

### `--pps-device PATH`

Expected stable PPS device or symbolic link.

Default:

```text
/dev/pps_vn310
```

Example:

```bash
./timeSync_monitor.py --pps-device /dev/pps0
```

A stable udev link is preferable to a numeric `/dev/ppsN` path because the numeric assignment can change.

### `--pps-sysfs-name NAME`

Value expected in:

```text
/sys/class/pps/pps*/name
```

Default:

```text
serial0
```

The application searches all PPS sysfs directories and selects the one with the matching name.

### `--pps-source-name NAME`

Chrony source name or refid used to identify the PPS source.

Default:

```text
PPS
```

This must match the source name shown by:

```bash
chronyc -n sources
```

### `--nmea-source-name NAME`

Chrony source name or refid used to identify the NMEA source.

Default:

```text
NMEA
```

### `--no-require-nmea`

Disables faults for a missing or stale NMEA source.

This is a flag and takes no value:

```bash
./timeSync_monitor.py --no-require-nmea
```

---

## GUI Tabs

## Status Header

The colored header provides the current reported health level:

- Green: `OK`
- Amber: `WARN`
- Red: `ERROR`
- Gray: `UNKNOWN`

It also contains:

- A concise health summary
- A **Refresh Now** button
- A **Save Snapshot** button

`Refresh Now` requests an immediate monitoring cycle. It does not restart Chrony, restart `ldattach`, or modify system configuration.

## Overview

The Overview tab contains three sections.

### Monitor

Shows:

- Capture time
- Program runtime
- Startup-grace status
- Chrony communication status

### Kernel PPS

Shows:

- Requested device
- Resolved device
- Matched sysfs directory
- Sysfs source name
- Assert and clear sequence counters
- Assert and clear event ages
- Freshest edge
- Freshest event age
- Whether a sequence advanced during the current sample
- Time since the last observed sequence change

`Sequence advanced: not this sample` is not automatically a failure. Sampling and PPS events are asynchronous, so a one-second sample can occasionally occur before the next PPS edge. The health evaluator instead faults when the sequence has remained unchanged beyond the configured timeout.

### Chrony Tracking

Shows:

- Active reference
- Stratum
- Leap state
- System-time offset
- Last and RMS offsets
- Root delay and dispersion
- Frequency correction
- Residual frequency
- Skew
- Update interval
- Median network-source offset
- Number of sources included in the network consensus

## Chrony Sources

The upper table displays the parsed result of:

```bash
chronyc -c -n sources
```

The lower table displays:

```bash
chronyc -c -n sourcestats
```

The `-c` option requests comma-separated output. The `-n` option prevents reverse DNS lookups and avoids delays or changing source labels caused by DNS.

## Health Findings

This tab lists every finding from the current monitoring cycle.

Columns:

- Level
- Check name
- Diagnostic message

The overall status is the most severe active finding after health-state hysteresis is applied.

## Event Log

The event log records health-state changes and changes in active findings. Identical samples are not appended repeatedly.

Available actions:

- **Clear Log**
- **Save Log**

Clearing the on-screen log does not affect Chrony or the saved snapshot.

## Configuration

This tab displays the effective immutable configuration for the current process, including thresholds that are defined in `MonitorConfig`.

To change command-line settings, restart the program with different options. Thresholds that are not exposed through the CLI must currently be changed in the `MonitorConfig` dataclass.

---

## Health Levels

### `OK`

All required checks pass.

Typical healthy conditions include:

- `/dev/pps_vn310` exists
- A sysfs PPS source named `serial0` exists
- PPS timestamps are recent
- PPS sequence counters continue advancing
- Chrony is reachable
- Chrony leap status is normal
- PPS reach is healthy
- PPS is selected
- NMEA is available when required
- Clock offsets and root dispersion are below warning thresholds

### `WARN`

Synchronization is operating, but one or more indicators are degraded.

Examples:

- PPS reach is not yet `377`
- PPS is usable but not selected
- The latest PPS event is older than expected but not yet stale
- System offset exceeds its warning threshold
- Root dispersion is elevated
- The monitor is still inside its startup-grace period

### `ERROR`

A condition indicates loss of synchronization, invalid time, or a major degradation.

Examples:

- `/dev/pps_vn310` is missing
- No matching kernel PPS source exists
- PPS sequence counters have stopped
- Chrony cannot be queried
- Leap status is `Not synchronized`
- PPS or NMEA is stale
- PPS is unavailable or rejected
- Clock offset or root dispersion is excessive
- Multiple network sources indicate an approximately one-second error

### `UNKNOWN`

Used before the first valid monitoring result is available.

---

## Health Checks and Thresholds

The defaults are defined in `MonitorConfig`.

| Check | Warning | Error | Immediate |
|---|---:|---:|---|
| Kernel PPS event age | `> 1.5 s` | `> 2.5 s` | Error |
| Kernel PPS sequence unchanged | — | `> 2.5 s` | Error |
| Chrony PPS `LastRx` | `> 8 s` | `> 12 s` | No |
| NMEA `LastRx` | `> 3 s` | `> 10 s` | No |
| Absolute system offset | `> 20 µs` | `> 100 µs` | `> 1 ms` |
| RMS offset | `> 25 µs` | `> 100 µs` | No |
| Root dispersion | `> 150 µs` | `> 500 µs` | `> 1 ms` |
| PPS standard deviation | `> 10 µs` | `> 50 µs` | No |
| Median NTP disagreement | `> 250 ms` | `> 500 ms` | Large errors |
| Approximate integer-second error | — | Within `±150 ms` of `±1 s` | Yes |

These are engineering defaults, not universal Chrony requirements. Validate them against:

- Vehicle compute load
- UART interrupt behavior
- Kernel version
- Chrony polling configuration
- Required timestamp accuracy
- Expected network quality
- GNSS antenna and reception conditions

### Reachability

Chrony displays source reachability as an octal shift register.

```text
377
```

means all eight recent polls were successful. A lower nonzero value can occur during startup or after intermittent loss. A reach value of zero means no recent polls succeeded.

### Source selection symbols

Important Chrony source states include:

| Symbol | Meaning |
|---|---|
| `*` | Current synchronization source |
| `+` | Combined with the selected source |
| `-` | Acceptable but excluded from combination |
| `?` | Unreachable, insufficient samples, or otherwise unusable |
| `x` | Falseticker |
| `~` | Excessive variability |

For the PPS source, the monitor expects `*` in steady state. A NMEA source configured with `noselect` may legitimately show `?`, so the application primarily evaluates its reach, freshness, and retained samples rather than requiring it to be selected.

---

## Program Architecture

The application separates collection, evaluation, state filtering, and presentation:

```text
Tkinter main thread
    │
    ├── draws widgets
    ├── handles buttons
    ├── exports snapshots and logs
    └── polls a thread-safe queue
              ▲
              │ MonitorSnapshot / WorkerError
              │
Background MonitorWorker
    │
    ├── KernelPpsMonitor.sample()
    ├── ChronyClient.tracking()
    ├── ChronyClient.sources()
    ├── ChronyClient.source_stats()
    ├── evaluate_health()
    └── LevelHysteresis.update()
```

The design avoids executing `chronyc` in the Tk main thread. Blocking the main thread would cause window repainting and button handling to stop until the subprocess returned.

### Data flow

One monitoring cycle performs the following:

1. Read kernel PPS state.
2. Run `chronyc tracking`.
3. Run `chronyc sources`.
4. Run `chronyc sourcestats`.
5. Convert command output into typed dataclasses.
6. Evaluate health findings.
7. Apply state hysteresis.
8. Package the result in a `MonitorSnapshot`.
9. Place the snapshot into a bounded queue.
10. Let the Tk main thread render the newest available snapshot.

The queue is intentionally bounded. If the GUI temporarily falls behind, stale snapshots are discarded rather than accumulating indefinitely.

---

## Main Program Components

## `MonitorConfig`

`MonitorConfig` is an immutable dataclass containing:

- Sampling settings
- Device and source names
- Startup-grace duration
- Failure and recovery persistence
- PPS freshness limits
- NMEA freshness limits
- Clock-quality limits
- NTP consensus parameters

Because the dataclass is frozen, worker code cannot accidentally alter the active configuration.

Example:

```python
config = MonitorConfig(
    sample_period_s=1.0,
    pps_device=pathlib.Path("/dev/pps_vn310"),
    pps_sysfs_name="serial0",
    pps_source_name="PPS",
    nmea_source_name="NMEA",
)
```

## `HealthLevel`

An integer-backed enumeration:

```python
class HealthLevel(enum.IntEnum):
    OK = 0
    WARN = 1
    ERROR = 2
    UNKNOWN = 3
```

The evaluator compares levels to determine the most severe finding. `UNKNOWN` is primarily a display state used before monitoring begins.

## `Finding`

Represents one health result:

```python
Finding(
    level=HealthLevel.ERROR,
    name="Kernel PPS sequence",
    message="PPS sequence has not advanced for 3.0 s",
    immediate=True,
)
```

The `immediate` flag allows severe failures to bypass normal persistence filtering.

## PPS dataclasses

`PpsEdge` contains:

- Timestamp
- Sequence number
- Event age

`KernelPpsStatus` contains:

- Requested and resolved devices
- Sysfs identity
- Assert and clear edges
- Freshest event
- Sequence-progress state
- Error text

## Chrony dataclasses

`ChronySource` represents a row from `chronyc sources`.

`SourceStats` represents a row from `chronyc sourcestats`.

`TrackingStatus` represents `chronyc tracking`.

These dataclasses keep parsing logic separate from the GUI.

## `MonitorSnapshot`

`MonitorSnapshot` is the complete immutable result of one monitoring cycle. It contains:

- Capture time
- Runtime
- Startup state
- Kernel PPS state
- Chrony state
- Source tables
- Findings
- Reported health level
- Summary
- Network-source consensus

The same snapshot drives both GUI rendering and JSON export.

## `WorkerError`

Contains an unexpected background-worker failure that could not be represented as a normal snapshot.

## Parsing and formatting helpers

Important helpers include:

- `safe_float()`
- `safe_int()`
- `parse_reach()`
- `parse_last_rx()`
- `format_duration()`
- `format_age()`
- `dataclass_to_jsonable()`

`safe_float()` and `safe_int()` return `None` for missing or invalid fields instead of raising an exception. This lets the health evaluator report unavailable values cleanly.

---

## Kernel PPS Monitoring

The `KernelPpsMonitor` class handles Linux PPS inspection.

### Finding the correct source

The program iterates over:

```text
/sys/class/pps/pps*
```

It reads each source's `name` file and selects the directory whose value matches:

```text
serial0
```

This follows the recommended approach of identifying the PPS device by origin instead of relying on a mutable numeric assignment [1].

Equivalent shell inspection:

```bash
for p in /sys/class/pps/pps*; do
    printf '%s: name=%s\n' \
        "$(basename "$p")" \
        "$(cat "$p/name")"
done
```

### Reading timestamps

The kernel exposes values such as:

```text
1763500000.746825000#42
```

The portion before `#` is the event timestamp. The portion after `#` is the sequence number.

The program parses both:

```text
timestamp = 1763500000.746825000
sequence  = 42
```

### Calculating event age

The event age is calculated using:

```python
time.time() - event_timestamp
```

Both values use the real-time clock.

The code clamps negative results to zero. A future kernel timestamp would normally suggest a transient clock step, inconsistent clock domains, or malformed data; the current GUI does not expose the unclamped negative value.

### Detecting stopped PPS

The monitor stores previous assert and clear sequence values. A PPS update is observed when either counter increases.

The program also records monotonic time when a sequence last changed. `time.monotonic()` is used for elapsed-time detection so a system-clock correction does not distort the stopped-sequence timer.

### Assert versus clear

The GUI displays both edges, even though Chrony may use only one.

For this MAX3232-inverted path, `clear` is expected to be the on-time event. The other edge is expected approximately 100 ms later [1]. Confirm this by examining several events:

```bash
PPS_SYSFS=$(
    for p in /sys/class/pps/pps*; do
        [ "$(cat "$p/name")" = "serial0" ] && echo "$p"
    done
)

for i in $(seq 1 10); do
    printf 'assert: '
    cat "$PPS_SYSFS/assert"

    printf 'clear:  '
    cat "$PPS_SYSFS/clear"

    echo
    sleep 1
done
```

The edge whose fractional timestamp is closest to `.000000000` is normally the UTC second boundary.

---

## Chrony Monitoring

## `ChronyClient`

`ChronyClient` invokes commands using:

```python
subprocess.run(
    ["chronyc", "-c", "-n", command],
    text=True,
    capture_output=True,
    timeout=...,
)
```

### Why CSV output is used

The `-c` option makes Chrony produce comma-separated output. This is more stable to parse than column-aligned human-readable text.

### Why numeric output is used

The `-n` option prevents reverse-DNS lookup. This provides:

- More predictable source identifiers
- Lower latency
- No dependency on DNS availability

### Timeout behavior

Each invocation has an independent timeout. If one of the three required commands fails, the cycle marks Chrony as unavailable.

This is intentionally conservative: a partial result could show stale tracking information without the source details needed to explain it.

### Chrony version compatibility

The parser validates minimum column counts, but Chrony output formats can differ between versions or distributions. If the GUI reports an unexpected CSV format, capture:

```bash
chronyc -c -n tracking
chronyc -c -n sources
chronyc -c -n sourcestats
chronyc --version
```

Then compare those rows with the parser in `ChronyClient`.

### Leap-status normalization

Chrony may return textual or numeric leap status. The application maps:

```text
0 → Normal
1 → Insert second
2 → Delete second
3 → Not synchronized
```

Any state other than `Normal` is treated as an error by the current health policy.

---

## NTP Consensus Check

The program uses ordinary network sources as an independent reasonableness check.

Eligible sources must:

- Be network-server or peer sources
- Have nonzero reach
- Have an adjusted offset
- Not be marked unusable, falseticker, or excessively variable

If at least three eligible sources exist, the program calculates their median adjusted offset.

The median is used because it is less sensitive than a mean to one bad source.

### Approximate one-second fault detection

A median source offset near either:

```text
+1 second
-1 second
```

is treated as an immediate error when it lies within the configured `150 ms` tolerance.

This is intended to detect cases where PPS frequency and phase appear stable but the system has associated the pulse with the wrong UTC second.

This check is only as trustworthy as the network sources. It should be treated as corroborating evidence rather than a replacement for a properly locked NMEA/PPS configuration.

---

## Startup Grace and Hysteresis

Time sources often require several samples before Chrony can select them. The monitor avoids treating every acquisition-stage condition as an immediate steady-state failure.

## Startup grace

Default:

```text
120 seconds
```

During startup grace:

- Missing PPS/NMEA Chrony source conditions can be downgraded
- Zero reach can be reported as a warning
- Unselected PPS can be reported less severely

Startup grace does **not** suppress fundamental infrastructure faults such as:

- Missing `/dev/pps_vn310`
- Missing kernel PPS source
- Stale kernel PPS timestamps
- Chrony command failure
- Invalid leap status
- A major clock offset
- Approximate one-second disagreement

The grace period starts when the GUI starts, not when the machine or Chrony starts.

## Hysteresis

Health hysteresis prevents the header from rapidly switching between states due to one borderline sample.

Defaults:

```text
Consecutive failures:  3
Consecutive recoveries: 5
```

For non-immediate findings:

- A worsening state must persist for three cycles.
- A recovery must persist for five cycles.

Immediate faults bypass the counter.

The Findings tab always shows findings from the latest raw sample. The header shows the hysteresis-filtered state. During a pending transition, these can temporarily differ.

---

## Snapshot and Event-Log Export

## JSON snapshot

Use:

```text
Save Snapshot
```

The output contains:

```json
{
  "program": "VN-310 Time Synchronization Health Monitor",
  "configuration": {
    "...": "..."
  },
  "snapshot": {
    "...": "..."
  }
}
```

The snapshot includes:

- Effective configuration
- Raw PPS information
- Chrony tracking
- Chrony source rows
- Source statistics
- All findings
- Reported health state
- Consensus calculations

Suggested use cases:

- Attach to a test report
- Compare healthy and failed runs
- Archive vehicle commissioning results
- Supply evidence for debugging
- Use as a prototype schema for ROS 2 diagnostics

## Event log

The event log records changes, not every sample. This keeps the file compact during long healthy runs.

Use **Save Log** to write the current on-screen log to disk.

The log is not automatically persisted. Closing the program without saving discards it.

---

## Expected System Configuration

The GUI is a passive monitor. It does not create the PPS device or configure Chrony.

Before starting the GUI, the host should already have:

1. A functioning UART DCD input
2. `pps_ldisc` support
3. One supervised `ldattach` process
4. A kernel PPS device named `serial0`
5. A stable `/dev/pps_vn310` link
6. A working Chrony configuration
7. An NMEA time-of-day source when required

## Example `ldattach` service

```ini
[Unit]
Description=VN-310 PPS on COM1 DCD
Documentation=man:ldattach(8)
After=dev-ttyS0.device
Requires=dev-ttyS0.device
Before=chrony.service
Conflicts=serial-getty@ttyS0.service

[Service]
Type=simple

ExecStartPre=/usr/sbin/modprobe pps_ldisc
ExecStartPre=/usr/bin/stty -F /dev/ttyS0 \
    115200 clocal -hupcl -crtscts

ExecStart=/usr/sbin/ldattach -d 18 /dev/ttyS0

ExecStartPost=/bin/sh -c \
    'for i in $(seq 1 50); do \
        test -e /dev/pps_vn310 && exit 0; \
        sleep 0.1; \
     done; \
     exit 1'

Restart=always
RestartSec=1

[Install]
WantedBy=multi-user.target
```

`ldattach -d` remains in the foreground, allowing systemd to supervise and restart the process reliably [1].

Enable it:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now pps-vn310.service
```

Verify exactly one process is running:

```bash
systemctl status pps-vn310.service --no-pager
pgrep -a ldattach
```

## Example udev rule

```udev
SUBSYSTEM=="pps", ATTR{name}=="serial0*", \
    SYMLINK+="pps_vn310", MODE="0666"
```

Install it as:

```text
/etc/udev/rules.d/99-pps-vn310.rules
```

Reload and trigger:

```bash
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=pps
sudo udevadm settle
```

Verify:

```bash
ls -l /dev/pps_vn310
readlink -f /dev/pps_vn310
```

For production, prefer group-based permissions over world-writable `MODE="0666"` where practical.

## Chrony service dependency

A systemd drop-in can explicitly require PPS setup before Chrony:

```bash
sudo mkdir -p /etc/systemd/system/chrony.service.d

sudo tee \
    /etc/systemd/system/chrony.service.d/pps-vn310.conf \
    >/dev/null <<'EOF'
[Unit]
Requires=pps-vn310.service
After=pps-vn310.service
EOF

sudo systemctl daemon-reload
```

If the distribution uses `chronyd.service` instead of `chrony.service`, place the drop-in under the corresponding service name.

## Example Chrony PPS configuration

When `clear` is confirmed as the integer-second edge:

```conf
refclock PPS /dev/pps_vn310:clear \
    refid PPS \
    lock NMEA \
    trust \
    prefer \
    poll 2
```

Do not combine `:clear` with `offset 0.100` merely to compensate for the 100 ms pulse width. Selecting the on-time edge and then adding 100 ms would likely double-compensate the signal [1].

If assert is confirmed as the integer-second edge, use the default edge without the 100 ms offset:

```conf
refclock PPS /dev/pps_vn310 \
    refid PPS \
    lock NMEA \
    trust \
    prefer \
    poll 2
```

Inspect the active configuration:

```bash
grep -RniE 'refclock|pps_vn310|offset|lock' \
    /etc/chrony /etc/chrony.conf 2>/dev/null
```

---

## Validation Procedures

Complete these checks before relying on the GUI's status.

## 1. Verify the service

```bash
systemctl status pps-vn310.service --no-pager
pgrep -a ldattach
```

Expected:

```text
/usr/sbin/ldattach -d 18 /dev/ttyS0
```

There should be exactly one `ldattach` process.

## 2. Verify line discipline 18

```bash
sudo python3 - <<'PY'
import array
import fcntl
import os

TIOCGETD = 0x5424

fd = os.open("/dev/ttyS0", os.O_RDONLY | os.O_NONBLOCK)
ldisc = array.array("i", [0])
fcntl.ioctl(fd, TIOCGETD, ldisc, True)

print("Active line discipline:", ldisc[0])
os.close(fd)
PY
```

Expected:

```text
Active line discipline: 18
```

## 3. Identify kernel PPS sources

```bash
for p in /sys/class/pps/pps*; do
    printf '%s: name=%-8s assert=%s clear=%s\n' \
        "$(basename "$p")" \
        "$(cat "$p/name")" \
        "$(cat "$p/assert")" \
        "$(cat "$p/clear")"
done
```

Expected: one source has:

```text
name=serial0
```

## 4. Verify the stable link

```bash
ls -l /dev/pps_vn310
readlink -f /dev/pps_vn310
```

The result must point to the numeric device associated with `serial0`.

## 5. Verify events

```bash
sudo timeout 5 ppstest /dev/pps_vn310
```

At least one sequence counter should advance once per second. Depending on kernel behavior, both assert and clear may be captured.

## 6. Verify Chrony

```bash
chronyc sources -v
chronyc sourcestats -v
chronyc tracking
```

Healthy output should eventually show:

- PPS reachable
- PPS usable or selected
- NMEA producing samples when required
- Normal leap status
- Small system-time offset
- Small root dispersion

## 7. Start the GUI

```bash
./timeSync_monitor.py
```

Allow the acquisition process to finish before judging non-immediate warning conditions.

---

## Troubleshooting

## GUI fails to open

Error:

```text
Failed to initialize Tk
```

Check:

```bash
python3 -m tkinter
echo "$DISPLAY"
```

Install Tk:

```bash
sudo apt install python3-tk
```

If connected remotely, use X11 forwarding or run the program from the local graphical session.

## `chronyc` is not found

Check:

```bash
command -v chronyc
```

Install Chrony:

```bash
sudo apt install chrony
```

The application expects `chronyc` to be available through `PATH`.

## Chrony is reported unreachable

Run:

```bash
systemctl status chrony.service chronyd.service --no-pager
chronyc tracking
```

Inspect logs:

```bash
journalctl -u chrony -b --no-pager
journalctl -u chronyd -b --no-pager
```

Possible causes:

- `chronyd` is not running
- Control-socket permissions deny access
- A command timed out
- Chrony returned an unexpected CSV format

## `/dev/pps_vn310` is missing

Check all PPS devices:

```bash
ls -l /dev/pps* 2>/dev/null

for p in /sys/class/pps/pps*; do
    echo "$p: name=$(cat "$p/name")"
done
```

Check the service:

```bash
systemctl status pps-vn310.service --no-pager
journalctl -u pps-vn310.service -b --no-pager
```

Reload udev:

```bash
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=pps
sudo udevadm settle
```

## The device exists, but sequence numbers remain `#0`

Check whether DCD-change notifications work:

```bash
sudo python3 - <<'PY'
import fcntl
import os
import time

TIOCMIWAIT = 0x545C
TIOCM_CD = 0x040

fd = os.open("/dev/ttyS0", os.O_RDONLY | os.O_NONBLOCK)
print("Waiting for DCD changes...", flush=True)

while True:
    fcntl.ioctl(fd, TIOCMIWAIT, TIOCM_CD)
    print(f"{time.monotonic():.6f}: DCD changed", flush=True)
PY
```

A 1 Hz pulse with a 100 ms width should generate two DCD transitions per second.

Interpretation:

- DCD events appear and PPS counters advance: the path works.
- DCD events appear but PPS counters remain zero: inspect `pps_ldisc`, line discipline 18, and kernel logs.
- No DCD events appear: investigate UART modem-status interrupt handling, wiring, COM-port selection, and BIOS serial configuration.

Check kernel messages:

```bash
sudo dmesg --ctime |
    grep -iE 'pps|ttyS0|serial' |
    tail -n 100
```

## Kernel PPS is healthy, but Chrony PPS is stale

Check Chrony's configured device:

```bash
grep -RniE 'refclock|pps_vn310|PPS' \
    /etc/chrony /etc/chrony.conf 2>/dev/null
```

Check source output:

```bash
chronyc sources -v
chronyc sourcestats -v
```

Possible causes:

- Chrony points to the wrong device
- Device permissions deny Chrony access
- Chrony started before the PPS device existed
- The configured edge is wrong
- The source is missing its required NMEA lock source
- The `refid` does not match the GUI's `--pps-source-name`

## PPS is present but not selected

Run:

```bash
chronyc selectdata
chronyc sources -v
chronyc sourcestats -v
chronyc tracking
```

Check for:

- Insufficient retained samples
- `?`, `x`, or `~` source state
- Missing lock source
- Excessive offset
- Excessive jitter
- Conflicting trusted sources
- Incorrect edge selection
- Incorrect fixed offset

Do not add a fixed `0.100` second offset solely because the pulse width is approximately 100 ms. Pulse width is not capture latency [1].

## NMEA is missing

Check that NMEA messages are actually reaching the configured serial interface and that Chrony has a matching refclock.

Inspect configuration:

```bash
grep -RniE 'NMEA|SHM|SOCK|refclock' \
    /etc/chrony /etc/chrony.conf 2>/dev/null
```

Inspect source names:

```bash
chronyc -n sources
```

If the source name is not `NMEA`, pass the actual name:

```bash
./timeSync_monitor.py --nmea-source-name ACTUAL_NAME
```

If the system intentionally has no NMEA source:

```bash
./timeSync_monitor.py --no-require-nmea
```

## Program reports an unexpected Chrony CSV format

Capture the exact output:

```bash
chronyc --version
chronyc -c -n tracking
chronyc -c -n sources
chronyc -c -n sourcestats
```

The current parser assumes the field ordering used by the Chrony version against which it was developed. Adjust the corresponding parser if the installed version differs.

## `Sequence advanced` often says `not this sample`

This can be normal when the GUI's one-second sampling cycle is close in frequency and phase to the one-second PPS signal.

The health check does not fail from a single unchanged sample. It measures elapsed monotonic time since the last observed sequence change.

If errors occur repeatedly, reduce the sample period slightly:

```bash
./timeSync_monitor.py --sample-period 0.8
```

or inspect the raw counters directly:

```bash
watch -n 0.2 '
for p in /sys/class/pps/pps*; do
    [ "$(cat "$p/name")" = serial0 ] || continue
    printf "assert: "
    cat "$p/assert"
    printf "clear:  "
    cat "$p/clear"
done
'
```

## Permission denied

Check:

```bash
ls -l /dev/pps_vn310
ls -l "$(readlink -f /dev/pps_vn310)"
```

The current GUI reads sysfs and checks the device path but does not open the PPS character device. Chrony itself must have permission to open it.

Prefer a dedicated group:

```udev
SUBSYSTEM=="pps", ATTR{name}=="serial0*", \
    SYMLINK+="pps_vn310", GROUP="chrony", MODE="0660"
```

The correct group name varies by distribution.

---

## Known Limitations

### No direct PPS API access

The program reads PPS timestamps from sysfs rather than opening `/dev/pps_vn310` through the RFC 2783 PPS API.

Advantages:

- No third-party Python module
- No `ctypes` definitions
- No change to active PPS capture parameters
- Straightforward read-only monitoring

Limitations:

- It cannot block waiting for the next event
- It does not inspect PPS capabilities or active API mode
- It can miss intermediate sequence increments when sampling slowly
- Sysfs formatting is Linux-specific

### Chrony output compatibility

The parser depends on `chronyc -c` field ordering. Test against the Chrony version deployed to all vehicles.

### No service control

The GUI does not:

- Restart Chrony
- Restart `pps-vn310.service`
- Load kernel modules
- Attach a line discipline
- Change Chrony configuration
- Change the system clock
- Run `makestep`

This is intentional. A health-monitoring GUI should not silently modify the timing system it is observing.

### No persistent internal history

Only the latest snapshot is retained. The event log is held in memory until saved.

### No plots

The application displays current values rather than maintaining time-series charts.

### System-time steps can affect age calculations

PPS event age is based on `CLOCK_REALTIME` because kernel PPS timestamps use real time. A large system clock step can temporarily distort event age. Sequence-stall detection uses monotonic time and is therefore more robust to clock correction.

### Source matching is name-based

The application compares source names case-insensitively. If Chrony's numeric output does not expose the expected `PPS` or `NMEA` identifier, configure the actual names through command-line options.

### NTP consensus is heuristic

The network median check is a diagnostic safeguard, not a formal fault-tolerant time algorithm. Network asymmetry, bad upstream clocks, or a small number of sources can produce misleading results.

---

## Safety and Operational Notes

### Do not run `ppstest` continuously beside Chrony without understanding its behavior

Some PPS utilities can inspect or alter PPS capture parameters. The GUI avoids invoking `ppstest` during normal monitoring and reads sysfs instead.

Use `ppstest` as a short diagnostic command.

### Do not run multiple `ldattach` instances

Only one process should own and configure the serial PPS line discipline:

```bash
pgrep -a ldattach
```

Expected: exactly one process.

### Do not use both `:clear` and `offset 0.100` without measured justification

If clear is already the on-time edge, adding 100 ms introduces a 100 ms error rather than correcting one [1].

### Pulse width is not capture latency

The approximately 100 ms separation between assert and clear is the pulse width. It is not the delay between the physical edge and kernel timestamp creation [1].

### Avoid hard-coding `/dev/pps0`

Use `/dev/pps_vn310` and validate that it points to the source named `serial0`.

### Treat red status as an operational fault

Before autonomous operation that depends on cross-vehicle timestamp alignment, investigate:

- Missing PPS
- Stopped PPS sequence
- Not-synchronized leap status
- Excessive clock offset
- Approximate integer-second disagreement

The monitor provides evidence but does not define the complete vehicle safety policy.

---

## Development and Testing

## Static checks

```bash
python3 -m py_compile timeSync_monitor.py
```

Optional tools:

```bash
python3 -m pip install --user ruff mypy
ruff check timeSync_monitor.py
mypy timeSync_monitor.py
```

Tkinter type coverage may require additional stubs or targeted exclusions.

## Unit-test candidates

The following functions are suitable for isolated tests:

- `safe_float`
- `safe_int`
- `parse_reach`
- `parse_last_rx`
- `format_duration`
- `KernelPpsMonitor.parse_pps_timestamp`
- `normalize_leap_status`
- `evaluate_ntp_consensus`
- `evaluate_health`
- `LevelHysteresis.update`
- `dataclass_to_jsonable`

Example PPS parser test:

```python
def test_parse_pps_timestamp():
    timestamp, sequence = KernelPpsMonitor.parse_pps_timestamp(
        "1763500000.123456789#42"
    )

    assert timestamp == 1763500000.123456789
    assert sequence == 42
```

Example reachability test:

```python
def test_parse_reach_uses_octal():
    assert parse_reach("377") == 0o377
    assert parse_reach("001") == 1
    assert parse_reach("-") is None
```

## Hardware-in-the-loop test cases

### Healthy steady state

Expected:

- Device exists
- Sequence changes every second
- PPS reach reaches `377`
- PPS state becomes `*`
- Leap status is `Normal`
- Header becomes green

### Disconnect PPS

Expected:

- Kernel event age increases
- Sequence-stall error occurs
- Chrony PPS `LastRx` eventually becomes stale
- Header becomes red

### Stop `pps-vn310.service`

```bash
sudo systemctl stop pps-vn310.service
```

Expected:

- PPS sequence stops
- Device may disappear
- Kernel PPS check fails

Restore:

```bash
sudo systemctl start pps-vn310.service
```

### Stop Chrony

```bash
sudo systemctl stop chrony
```

Expected:

- Chrony availability error
- Kernel PPS can remain healthy
- Header becomes red

Restore:

```bash
sudo systemctl start chrony
```

### Remove or disable NMEA

Expected:

- NMEA freshness or reach error after acquisition grace
- PPS may remain electrically healthy
- Chrony may be unable to resolve the correct second

### Restart test

```bash
sudo systemctl restart pps-vn310.service
sleep 2
sudo systemctl restart chrony
```

Expected:

- A temporary acquisition state
- Recovery after sufficient source samples
- Event log records state transitions

### Reboot test

```bash
sudo reboot
```

After reboot:

```bash
systemctl status pps-vn310.service --no-pager
ls -l /dev/pps_vn310
sudo timeout 5 ppstest /dev/pps_vn310
chronyc sources -v
chronyc tracking
```

Then launch the GUI and verify steady-state recovery.

---

## Future ROS 2 Integration

The existing separation between monitoring and presentation is intended to support later ROS 2 integration.

A ROS 2 node can reuse the following concepts:

- `MonitorConfig`
- `KernelPpsMonitor`
- `ChronyClient`
- `evaluate_health`
- `LevelHysteresis`
- `MonitorSnapshot`

A future node could publish:

```text
/diagnostics
/time_sync/status
/time_sync/pps
/time_sync/chrony_tracking
```

Recommended ROS 2 diagnostic mapping:

| GUI level | ROS diagnostic level |
|---|---|
| `OK` | `DiagnosticStatus.OK` |
| `WARN` | `DiagnosticStatus.WARN` |
| `ERROR` | `DiagnosticStatus.ERROR` |
| `UNKNOWN` | `DiagnosticStatus.STALE` |

Useful diagnostic key/value fields include:

```text
pps.device
pps.sysfs_name
pps.freshest_edge
pps.freshest_age_s
pps.assert_sequence
pps.clear_sequence
pps.seconds_since_sequence_change
chrony.reference_id
chrony.stratum
chrony.leap_status
chrony.system_time_s
chrony.rms_offset_s
chrony.root_dispersion_s
chrony.pps_reach
chrony.pps_last_rx_s
chrony.nmea_reach
chrony.nmea_last_rx_s
ntp.median_offset_s
ntp.consensus_sources
```

For ROS 2 Jazzy, the monitor can be implemented with `rclpy` and `diagnostic_msgs/msg/DiagnosticArray`. Chrony subprocess execution should remain outside time-critical callbacks, either through a worker thread, a timer plus executor-safe future, or a dedicated collection process.

The GUI can then become one of several consumers rather than the owner of the monitoring logic:

```text
Kernel PPS + Chrony
        │
        ▼
ROS 2 time-sync diagnostic node
        │
        ├── /diagnostics
        ├── rosbag recording
        ├── fleet supervisor
        └── operator GUI
```

This permits the same health contract to be used consistently across multiple autonomous vehicles.

---

## Quick Reference

Start the GUI:

```bash
./timeSync_monitor.py
```

Run with explicit VN-310 settings:

```bash
./timeSync_monitor.py \
    --pps-device /dev/pps_vn310 \
    --pps-sysfs-name serial0 \
    --pps-source-name PPS \
    --nmea-source-name NMEA
```

Check PPS service:

```bash
systemctl status pps-vn310.service --no-pager
pgrep -a ldattach
```

Check device identity:

```bash
for p in /sys/class/pps/pps*; do
    echo "$p: $(cat "$p/name")"
done

readlink -f /dev/pps_vn310
```

Check PPS events:

```bash
sudo timeout 5 ppstest /dev/pps_vn310
```

Check Chrony:

```bash
chronyc sources -v
chronyc sourcestats -v
chronyc tracking
```

Inspect configuration:

```bash
grep -RniE 'refclock|pps_vn310|offset|lock' \
    /etc/chrony /etc/chrony.conf 2>/dev/null
```

A healthy system should have:

- Exactly one supervised `ldattach`
- Active line discipline 18
- A kernel PPS source named `serial0`
- `/dev/pps_vn310` pointing to that source
- Advancing PPS sequence counters
- A fresh PPS sample in Chrony
- A valid NMEA source when required
- Normal leap status
- Small clock offset and root dispersion
- No integer-second disagreement with independent sources
```
