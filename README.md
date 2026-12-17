# phoros

Python data-acquisition logger with a live web dashboard.

* **DAQ**: Keysight DAQ970A over Ethernet (PyVISA). NI cDAQ-9189 planned.
* **Logger**: an independent background process. Logs continuously to HDF5
  whether or not anyone has the dashboard open.
* **Dashboard**: Dash + Plotly in the browser: live values, selectable graphs,
  DAQ connection and recording status, recorded files.

Status: first milestone (Phase 1 to 3 basics). Runs fully on the built-in
simulated DAQ; **the DAQ970A driver has not yet been run against real
hardware** (see "First run on the DAQ970A").

## Architecture

```
            ┌────────────────────── phoros-logger (process 1) ─────────────────────┐
 DAQ970A ◄──┤ driver ──► acquisition thread ──► 30 s ring buffer ──► HTTP API :8765 ├──► phoros-dashboard
 (LAN)      │  (PyVISA)      │                                                       │    (process 2, Dash :8050)
            │                └──► queue ──► writer thread ──► HDF5 files (rotated)   │        ▲
            └──────────────────────────────────────────────────────────────────────┘        │ browser
```

| Module | Job |
| --- | --- |
| `phoros/drivers/base.py` | `DaqDriver` interface: `connect / identify / configure / read / close` |
| `phoros/drivers/keysight_daq970a.py` | DAQ970A over SCPI (raw socket 5025 or VXI-11) |
| `phoros/drivers/simulated.py` | No-hardware driver for development, tests and demos |
| `phoros/buffer.py` | Thread-safe circular buffer (last `buffer_seconds`) |
| `phoros/storage.py` | HDF5 writer, time-based rotation, size/age retention |
| `phoros/logger.py` | Logger process: acquisition, reconnect with backoff, writer |
| `phoros/api.py` | Logger's local JSON API (`/status`, `/data`, `/files`, `/recording`, `/calibration`, `/channel_setup`) |
| `phoros/calibration.py` | Calibration points, M·x + c fit, named calibrations, units, JSON/CSV files |
| `phoros/dashboard/app.py` | Dash dashboard (only talks to the API, never to the DAQ) |
| `phoros/dashboard/calibration_page.py` | The dashboard's Calibration page |
| `phoros/probe.py` | One-shot hardware check for Phase 1 |

Designed for the later phases:

* **NI cDAQ-9189**: add `drivers/ni_cdaq.py` implementing `DaqDriver`, register
  it in `drivers/__init__.py`, set `driver.type`. Channel `address` is a free
  string so it can hold `cDAQ1Mod1/ai0`.
* **PLC-triggered test recording (Phase 4)**: the ring buffer already holds the
  30 s pre-trigger window; a trigger source will copy it into a test file and
  keep writing for 30 s post-trigger.
* **SQLite test history**: will index test files; the dashboard's file list is
  where it will show up.
* **50 channels**: storage is one `[N, C]` dataset, the buffer and API are
  sized from the channel list.

## Install

Python 3.10+.

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows  (source .venv/bin/activate on Linux)
pip install -e .[dev]
```

For the DAQ970A, install **Keysight IO Libraries Suite** (or NI-VISA). Without
it PyVISA falls back to the pure-Python `pyvisa-py` backend, which also works
for LAN sockets.

## Quick start on Windows

Double-click **`start.bat`**. On first run it creates `.venv`, installs
phoros and copies `config.example.toml` to `config.toml` (simulated DAQ).
It then opens two windows, "phoros logger" and "phoros dashboard", and your
browser at <http://127.0.0.1:8050>. Close the logger window to stop logging.

To use the DAQ970A, edit `config.toml` (see "First run on the DAQ970A") and
run `start.bat` again.

## Run

```bash
copy config.example.toml config.toml   # then edit
phoros-logger    -c config.toml        # terminal 1: keeps running
phoros-dashboard -c config.toml        # terminal 2
```

Open <http://127.0.0.1:8050>. Close the browser or stop the dashboard at any
time: the logger keeps acquiring and writing. With `driver.type = "simulated"`
(the default in the example config) everything runs without hardware.

To view the dashboard from other PCs set `[dashboard] host = "0.0.0.0"`. The
dashboard and API have no login, so do this only on a trusted network.

## First run on the DAQ970A

1. Set the instrument's IP (Utility ▸ I/O ▸ LAN) and check you can ping it.
2. In `config.toml`: `type = "daq970a"`, `resource = "TCPIP0::<ip>::5025::SOCKET"`,
   and the five channels you have wired.
3. Run the probe; it identifies the modules, configures the channels and
   prints a few scans without logging anything:

   ```bash
   phoros-probe -c config.toml --scans 10
   ```

4. Then start `phoros-logger`.

SCPI details written from the documentation but **not yet verified on a
real unit** (marked `VERIFY` in `keysight_daq970a.py`):

* `SYST:CTYP? <slot>` reply format, and how an empty slot answers.
* `FORM:READ:UNIT/CHAN/TIME/ALAR OFF` so `READ?` returns bare numbers.
* `READ?` returns all scan-list channels in ascending channel order on one line.
* Scan time per `READ?` at NPLC 1 (sets the reachable `sample_rate_hz`; the
  status line shows "overruns" if the DAQ is slower than requested).
* Mx+B scaling (`CALC:SCAL:GAIN/OFFS/UNIT/STAT`), its unit-label length, the
  sign of the offset, and the per-channel queries behind "Read from DAQ"
  (`SENS:FUNC?`, `UNIT:TEMP?`, `CALC:SCAL:...?`). Check with
  `phoros-probe -c config.toml --check-scaling`.

## Calibration

Open **Calibration** at the top right of the dashboard
(<http://127.0.0.1:8050/calibration>). One channel at a time: pick it, or step
through with **Prev** / **Next**.

* **Points**: up to 10 rows of raw reading vs reference value. **Capture**
  fills a row with the live raw reading averaged over the last few seconds;
  you type the reference. The straight line y = M·x + c is fitted (least
  squares) as you type, with R², each point's error, the plot of points and
  line, and the DAQ970A commands it becomes.
* **Calibrations**: each channel keeps any number of named calibrations.
  **Save** stores the points; **Save & use** also applies it; **Stop using**
  returns the channel to raw readings.
* **Live reading**: raw and calibrated values side by side.
* **Channel name and units**: give the channel a name (e.g. `Inlet
  pressure`) and its calibrated units (e.g. `bar`), used on both pages and in
  the HDF5 files (`channel_labels`, `channel_units`). The config.toml name
  stays the channel's fixed key. **Read units from DAQ** shows the function,
  measurement units and scaling the instrument reports.
* **Calibration file**: upload a `.json` (as downloaded) or a `.csv`
  (`channel,calibration,raw,reference,units,label`, one row per point; a row
  with only channel, units and label just names the channel; channel by
  config name or address like `101`), or download all channels' calibrations.

Everything is saved by the logger to `calibrations.json` (setting
`[calibration] file`) and survives restarts. `[calibration] apply` chooses
where it is applied:

* `"logger"` (default): the DAQ sends raw readings and the logger scales them.
* `"daq"`: the logger sends gain, offset and units to the DAQ970A
  (`CALC:SCAL:...`) and the DAQ returns calibrated readings. Not yet verified
  on hardware.

Either way the dashboard, the API and the HDF5 files have both the raw and
the calibrated values.

## Data files

`data/phoros_YYYYmmdd_HHMMSS.h5`, a new file every `rotate_minutes`.

* `/time`: float64 UNIX seconds
* `/values`: float32 `[N, channels]`, calibrated, NaN for overload/invalid
* `/raw`: float32 `[N, channels]`, the same readings before calibration
* attributes: channel names, units, raw units, addresses, functions,
  instrument identity (JSON), calibration in force (JSON: gain, offset and
  name per channel, plus the whole calibration file)

Changing a calibration or units starts a new file, so each file has one.

```python
from phoros.storage import read_file
d = read_file("data/phoros_20261216_120000.h5")
d["time"], d["values"], d["channel_names"]
```

The file being written can be opened read-only at the same time
(`h5py.File(path, "r", swmr=True)`). Oldest files are deleted when the folder
passes `max_total_gb` or files pass `max_age_days`.

## Unattended operation

The logger reconnects by itself (exponential backoff up to
`reconnect_max_s`) after a LAN drop or DAQ power cycle, and flushes to disk
every `flush_seconds`. To start it at boot, run `phoros-logger -c <path>` as a
Windows service (e.g. with NSSM or Task Scheduler "At startup") or a systemd
unit on Linux.

## Tests

```bash
pytest
```

Covers config, buffer, HDF5 write/rotation/retention, the DAQ970A driver
against a fake VISA instrument, and the logger end to end on the simulated DAQ
(including link drop and reconnect).

## License

GPL-3.0, see `LICENSE`.
