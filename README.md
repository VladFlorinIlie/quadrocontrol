# Quadro Control

A self-hosted web interface and control service for the **Aqua Computer QUADRO** fan controller on Linux.

Quadro Control communicates with the device directly over USB HID (`hidraw`). It reads and writes the same settings report as the vendor software. Fan modes, curves and limits are programmed into the controller itself, and the service adds monitoring, history, alarms and host-sensor-driven fan curves on top.

![Overview](docs/screenshots/overview.png)

> [!WARNING]
> This project is not affiliated with or endorsed by Aqua Computer GmbH & Co. KG. The USB protocol is reverse-engineered. Incorrect cooling settings can cause hardware to overheat. Use at your own risk.

## Features

**Device control (stored on and executed by the QUADRO)**
- Manual power, 16-point curve controller and target-temperature (PID) controller for each of the four fan outputs
- Minimum, maximum and fallback power, maximum RPM, *hold minimum power* and *start boost*
- Temperature sensor offsets and flow sensor calibration
- Unknown regions of the settings report, such as RGB configuration, are preserved byte-for-byte

**Software control**
- Fan curves driven by any host `hwmon` sensor (CPU, NVMe, drives, chipset) or by QUADRO sensors, using the maximum or average of several inputs
- Hysteresis, minimum change and minimum write interval to limit device writes
- Configurable failsafe power and shutdown behavior: hand back to the on-device curve, set a fixed power, or keep the last value

**Monitoring**
- Live temperatures, flow, 12 V supply, and per-fan RPM, output, voltage, current and power
- Sensor/fan channels: each fan output is shown with the sensor its controller follows. The pairing is read from the device on first connect; later differences between the device and the app are reported with a choice to adopt the device's setting, queue the app's setting for the device, or ignore it
- Device settings are re-read every 30 s, so changes made by other tools are detected
- History stored in SQLite: 5 s resolution for 48 h, 1 min for 30 days and 15 min for 1 year
- Alarms for high temperature, fan stall, disconnected sensors and low flow, with notifications via Gotify or a generic JSON webhook
- Prometheus endpoint at `/metrics`

**Safe change management**
- All edits are queued and applied with a single **Send to QUADRO** action, after a review of every change
- Each send is one settings write: back up, write, read back, verify
- The queue is stored server-side and shared between browsers, with conflict detection
- Every device write is logged with the affected areas and a link to the backup taken before it
- Profiles: save and load complete four-fan configurations
- Backup and restore of the raw settings report; restore also accepts the `settings` blob from vendor profile exports

## Screenshots

| Curve controller | Software curve |
|---|---|
| ![Curve controller](docs/screenshots/curve-editor.png) | ![Software curve](docs/screenshots/software-curve.png) |

| Review and send | History |
|---|---|
| ![Review and send](docs/screenshots/review.png) | ![History](docs/screenshots/history.png) |

![Device write log](docs/screenshots/log.png)

## How it works

| Mode | Runs on | Survives service/host shutdown | Inputs |
|---|---|---|---|
| Manual | QUADRO | yes | — |
| Curve controller | QUADRO | yes | QUADRO temperature sensors, QUADRO software sensors |
| Target temperature | QUADRO | yes | QUADRO temperature sensors, QUADRO software sensors |
| Software curve | Quadro Control | no (see *Shutdown behavior*) | any host `hwmon` sensor or QUADRO sensor |

On-device modes are recommended whenever the input is one of the QUADRO's own temperature probes. They behave exactly like a configuration written by the vendor software and do not depend on the service.

Software curves compute a target power and write it to the fan as a manual value. Every update rewrites the controller's settings report, and the device most likely stores it in non-volatile memory. Writes are therefore rate-limited:
- an update is sent only when the target moves by at least the configured *minimum change* (default 3 %)
- and no more often than the *minimum interval* (default 30 s)
- increases of 15 % or more are sent immediately

The total number of writes is shown in the UI and exported as a metric.

**Shutdown behavior.** On a graceful stop (`SIGTERM`), every fan under software control is switched according to its exit policy. The default switches it back to the on-device curve controller on its paired sensor. After a hard crash, the fan keeps its last power.

**Protocol.** The settings layout has been cross-checked against the mainline Linux [`aquacomputer_d5next`](https://docs.kernel.org/hwmon/aquacomputer_d5next.html) driver, [liquidctl](https://github.com/liquidctl/liquidctl) and [quadroctl](https://github.com/TimSC/quadroctl), whose documentation covers firmware 1033. Reports are CRC-checked in both directions. A report with an invalid checksum is never decoded or written.

## Requirements

- A Linux host with the QUADRO connected over USB and `hidraw` support (standard on all mainstream kernels)
- Docker, or Python 3.11+
- No other software controlling the device at the same time, such as the vendor software in a VM with USB passthrough, or another fan-control daemon

The mainline `aquacomputer_d5next` hwmon driver may stay loaded; both can access the device side by side.

## Installation

### Docker Compose

```yaml
services:
  quadro-control:
    image: ghcr.io/vladflorinilie/quadrocontrol:latest
    container_name: quadro-control
    restart: unless-stopped
    privileged: true            # see "Device access" for a narrower alternative
    volumes:
      - /dev:/dev
      - ./data:/config
    ports:
      - "8095:8095"
    environment:
      TZ: UTC
      QUADRO_AUTH_USER: admin
      QUADRO_AUTH_PASSWORD: change-me      # or QUADRO_AUTH_PASSWORD_FILE with a Docker secret
    stop_grace_period: 30s      # allows the shutdown policy to be applied
```

```sh
docker compose up -d
```

The UI is then available at `http://<host>:8095`.

### Building the image

```sh
docker build -t quadro-control .
```

Prebuilt images are published to `ghcr.io/vladflorinilie/quadrocontrol` by the included GitHub Actions workflow: `latest` from the default branch, a semantic-version tag for every `v*` release tag, and a short-SHA tag for every build. Pull requests are tested but not published.

### From source

```sh
pip install -r requirements.txt
CONFIG_DIR=./data uvicorn quadrocontrol.main:api --host 0.0.0.0 --port 8095
```

When running as a non-root user, grant access to the device with a udev rule:

```
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="0c70", ATTRS{idProduct}=="f00d", MODE="0660", GROUP="plugdev"
```

### Device access

The QUADRO appears as `/dev/hidrawN`. The number can change across reboots and reconnects, which is why the default configuration bind-mounts `/dev` into the container. Instead of `privileged: true`, access can be limited to hidraw devices:

```yaml
    device_cgroup_rules:
      - "c 243:* rmw"     # replace 243 with the major number shown by: ls -l /dev/hidraw*
    volumes:
      - /dev:/dev
```

To pin a specific node, set `QUADRO_HIDRAW=/dev/hidrawN`.

### Trying it without hardware

```sh
docker run --rm -p 8095:8095 -e QUADRO_SIMULATE=1 quadro-control
```

Simulator mode emulates a QUADRO with a full settings report and plausible sensor readings. No hardware is accessed.

## Configuration

All functional settings are managed from the web interface. The service itself is configured through environment variables:

| Variable | Default | Description |
|---|---|---|
| `PORT` | `8095` | HTTP port |
| `CONFIG_DIR` | `/config` | Data directory |
| `QUADRO_HIDRAW` | auto-detect | Path of the hidraw node to use |
| `QUADRO_SIMULATE` | `0` | `1` enables the built-in simulator |
| `HISTORY_RAW_HOURS` | `48` | Retention of 5 s samples |
| `HISTORY_1M_DAYS` | `30` | Retention of 1 min averages |
| `HISTORY_15M_DAYS` | `365` | Retention of 15 min averages |
| `HISTORY_FLUSH_SECONDS` | `300` | How often buffered samples are written to disk (one transaction per flush) |
| `QUADRO_AUTH_USER` | `admin` | User name for HTTP Basic authentication |
| `QUADRO_AUTH_PASSWORD` | unset | Password or token. When set, every request requires Basic authentication |
| `QUADRO_AUTH_PASSWORD_FILE` | unset | Read the password from a file instead (e.g. a Docker secret) |
| `LOG_LEVEL` | `INFO` | Python log level |

## Data

All state is kept in `CONFIG_DIR`:

| Path | Contents |
|---|---|
| `config.json` | Channel names and pairing, software curves, alarms, notification targets, profiles. Human-editable; changes made while the service is running are picked up within 30 s, and invalid edits are rejected and logged. |
| `quadro.db` | SQLite database (WAL mode): sensor history, event and alarm log, device-write log, pending change queue. About 19 MB at full retention. Samples are buffered in memory and written once per flush interval, which keeps disk writes around 8 MB per day; a graceful stop writes the buffer, a crash can lose up to one interval of history. |
| `backups/` | Raw settings report captured before every write. The 200 most recent are kept. |

## HTTP API

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/state` | Live readings, decoded device settings, software-control state, alarms, pending queue |
| `GET` | `/api/history?minutes=&points=&series=` | History, downsampled server-side |
| `GET` | `/api/sources` | All available input sensors (QUADRO and host) |
| `GET`, `PUT` | `/api/pending` | Pending change queue (`{data, version}`; `409` on version conflict) |
| `POST` | `/api/pending/send` | Apply the queue as a single device write |
| `POST` | `/api/commit` | Apply a change set directly: `{fans, software, global}` |
| `PUT` | `/api/fans/{n}/device` | Change a single fan's on-device settings |
| `PUT` | `/api/fans/{n}/software` | Configure a single fan's software curve |
| `PUT` | `/api/global` | Temperature offsets and flow calibration |
| `GET`, `PUT` | `/api/config` | Names, pairing, alarms, notifications |
| `GET`, `POST`, `DELETE` | `/api/profiles[/{name}]` | Profiles |
| `GET` | `/api/backups[/{name}]`, `/api/backups/current` | List and download settings backups |
| `POST` | `/api/restore` | Restore a settings backup (multipart upload) |
| `GET` | `/api/log` | Events and device-write log |
| `GET` | `/metrics` | Prometheus metrics |
| `GET` | `/healthz` | Liveness probe (no authentication, no data) |

Interactive API documentation is served at `/docs`.

### Metrics

`quadro_up`, `quadro_temperature_celsius`, `quadro_fan_rpm`, `quadro_fan_output_percent`, `quadro_fan_voltage_volts`, `quadro_fan_current_amps`, `quadro_fan_power_watts`, `quadro_flow_lph`, `quadro_supply_volts`, `quadro_alarms_active`, `quadro_settings_writes_total`.

## Security

Set `QUADRO_AUTH_PASSWORD` to protect the web interface, the API and `/metrics`. Requests are accepted with either HTTP Basic authentication (`QUADRO_AUTH_USER` and the password) or a bearer token (`Authorization: Bearer <password>`), which is convenient for scripts and home-automation integrations. Credentials are compared in constant time. Only `/healthz`, which returns no data, stays open for container health checks. Without a password the service is open to anyone who can reach it and logs a warning at startup.

Basic authentication sends credentials with every request, so terminate TLS in front of the service (for example with a reverse proxy) when it is reachable beyond a trusted network. Prometheus can scrape `/metrics` with `basic_auth` or `authorization` (bearer) in its scrape configuration.

```sh
curl -u admin:<password> http://<host>:8095/api/state
curl -H "Authorization: Bearer <password>" http://<host>:8095/api/state
```

## Limitations

- RGB lighting is not supported; its configuration is left untouched.
- Feeding values into the QUADRO's software sensors (vendor bulk protocol) is not implemented.
- The *follow another fan* controller mode is shown but cannot be configured.
- Device-side alarms and names stored on the device are not read or written. Names are managed by Quadro Control.
- The settings layout is verified for firmware 1033. Other firmware versions are untested.
- Only the QUADRO is supported. Other Aqua Computer devices use different report layouts.

## Development

```sh
pip install -r requirements.txt httpx pytest
python -m pytest -q
QUADRO_SIMULATE=1 CONFIG_DIR=/tmp/quadro uvicorn quadrocontrol.main:api --reload --port 8095
```

The unit tests cover the report layout exhaustively: every editable field is re-encoded from its decoded value across hundreds of randomized settings reports without changing a byte, each field is shown to touch only its own bytes, and live data captured from real hardware is reproduced from the decoded settings.

An end-to-end browser test exercises every page and action against the simulator. It refuses to run against real hardware:

```sh
pip install playwright && playwright install chromium
QUADRO_SIMULATE=1 CONFIG_DIR=/tmp/qc-e2e uvicorn quadrocontrol.main:api --port 8099 &
python tests/e2e_ui.py http://127.0.0.1:8099
```

To run it with authentication enabled, start the server with `QUADRO_AUTH_PASSWORD` set and export the same variables for the test.

| Module | Responsibility |
|---|---|
| `quadrocontrol/protocol.py` | Report layout, decoding, validated patching, CRC |
| `quadrocontrol/transport.py` | hidraw access and simulator |
| `quadrocontrol/device.py` | Status reader, paced read-modify-write with backup and verification |
| `quadrocontrol/service.py` | Software curves, alarms, profiles, configuration |
| `quadrocontrol/db.py` | SQLite history tiers, logs, change queue |
| `quadrocontrol/main.py` | HTTP API |
| `quadrocontrol/web/` | Web interface (plain HTML, CSS and JavaScript, no build step) |

## Acknowledgements

The protocol work builds on the reverse engineering by the authors of the Linux `aquacomputer_d5next` driver (Aleksa Savic, Leonard Anderweit and contributors), the liquidctl project, and Tim Sheerman-Chase's quadroctl documentation.

QUADRO and aquasuite are trademarks of Aqua Computer GmbH & Co. KG.

## License

Copyright (C) 2026 Vlad Florin Ilie

This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version. It is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See [LICENSE](LICENSE) for the full text.
