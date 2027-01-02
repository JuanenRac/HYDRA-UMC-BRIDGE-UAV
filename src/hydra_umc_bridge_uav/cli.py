# =============================================================================
# HYDRA-UMC-BRIDGE-UAV - Command line: cli.py
# Copyright (C) 2026 JuanenRac (Electro Hobby 3D) <electrohobby3d@gmail.com>
# GPL-3.0-or-later - see LICENSE
# =============================================================================
"""`hydra-umc-bridge-uav run`: open the MAVLink link and keep the bridge's ground-station heartbeat going.

The heartbeat is what lets the autopilot's own failsafe (ArduPilot `FS_GCS_ENABLE`, PX4 `NAV_DLL_ACT`) tell a dead
bridge from a quiet one, so it has to be running whenever the bridge is. `run` does only that: it opens the link
(`--connection`, pymavlink's own URL), starts the heartbeat at the configured rate, prints one status line every
few seconds and stops cleanly on Ctrl-C or SIGTERM (or after `--duration` seconds). It sends nothing else to the
vehicle: commands still only leave through the gate in front of `MavlinkFlightControl`.

Exit codes: 0 stopped normally, 1 the link could not be opened or no heartbeat could be sent, 2 a bad option.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from typing import Any, Callable, Sequence, TextIO

from .broker_watch import BrokerWatch
from .finite import plain_number
from .gcs_heartbeat import ENVIRONMENT_VARIABLE, GcsHeartbeat, parse_rate_hz, rate_from_environment
from .heartbeat import HeartbeatMonitor
from .mavlink_link import LinkedSink

EXIT_OK = 0
EXIT_LINK = 1
EXIT_USAGE = 2


SIGNING_KEY_ENVIRONMENT = "HYDRA_UMC_BRIDGE_UAV_SIGNING_KEY_FILE"
SIGNING_ALLOW_UNSIGNED_ENVIRONMENT = "HYDRA_UMC_BRIDGE_UAV_SIGNING_ALLOW_UNSIGNED"
SERVER_CONFIG_ENVIRONMENT = "HYDRA_UMC_BRIDGE_UAV_SERVER_CONFIG"
LINK_MONITOR_ENVIRONMENT = "HYDRA_UMC_BRIDGE_UAV_LINK_MONITOR"
LINK_TIMEOUT_ENVIRONMENT = "HYDRA_UMC_BRIDGE_UAV_LINK_TIMEOUT_SECONDS"
DEFAULT_LINK_TIMEOUT_S = 5.0


def read_server_signing(path: str) -> tuple[str | None, bool | None]:
    """The MAVLink signing options an administrator saved in the Server's configuration file (`mavlink` section).

    Returns (key file or None, accept-unsigned or None). The file is the Server's own `data/server-config.json`; only
    the path of the key file is in it, never the key. A file that is named but cannot be read, or whose `mavlink` section
    is malformed, is an error: the bridge never falls back to "no signing" because it could not read what was asked.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError) as error:
        raise ValueError(f"the server configuration file cannot be read: {getattr(error, 'strerror', None) or error}") from error
    if not isinstance(document, dict):
        raise ValueError("the server configuration file must hold a JSON object")
    section = document.get("mavlink")
    if section is None:
        return None, None
    if not isinstance(section, dict):
        raise ValueError("the mavlink section of the server configuration must be an object")
    key_file = section.get("signingKeyFile")
    if key_file is not None and not isinstance(key_file, str):
        raise ValueError("mavlink.signingKeyFile in the server configuration must be a file path")
    allow = section.get("signingAllowUnsigned")
    if allow is not None and not isinstance(allow, bool):
        raise ValueError("mavlink.signingAllowUnsigned in the server configuration must be true or false")
    return (key_file.strip() or None) if key_file is not None else None, allow


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hydra-umc-bridge-uav", description="Fail-safe HYDRA-UMC to UAV coordination boundary.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="open the MAVLink link and keep the bridge's own ground-station heartbeat going")
    run.add_argument("--connection", required=True, help="pymavlink connection URL, e.g. udpin:0.0.0.0:14550 or /dev/ttyUSB0")
    run.add_argument(
        "--heartbeat-hz", default=None,
        help=f"heartbeat rate, 0.1 to 10 Hz (default: {ENVIRONMENT_VARIABLE}, else 1); 0 would send nothing and is refused here",
    )
    run.add_argument("--heartbeat-timeout", type=float, default=10.0, help="seconds to wait for the vehicle's first heartbeat (default 10)")
    run.add_argument("--status-every", type=float, default=10.0, help="seconds between status lines; 0 prints none (default 10)")
    run.add_argument("--duration", type=float, default=0.0, help="stop after this many seconds; 0 runs until stopped (default 0)")
    run.add_argument(
        "--signing-key-file", default=None,
        help=f"MAVLink 2 signing: a file with the 32-byte key (raw or 64 hexadecimal characters); default: the file named by {SIGNING_KEY_ENVIRONMENT}, else no signing",
    )
    run.add_argument(
        "--signing-allow-unsigned", action="store_true",
        help=f"with a signing key, still accept messages that are not signed (a vehicle that does not sign yet); default: {SIGNING_ALLOW_UNSIGNED_ENVIRONMENT}=1, else the server configuration, else refuse them",
    )
    run.add_argument(
        "--server-config", default=None,
        help=f"the Server's data/server-config.json: its mavlink section (set from Server Admin) gives the signing key file and whether unsigned messages are accepted when neither the option nor the environment says; default: the file named by {SERVER_CONFIG_ENVIRONMENT}, else none",
    )
    run.add_argument("--target-system", type=int, default=None, help="MAVLink system id of the vehicle, 1 to 255 (default: the first autopilot heard)")
    run.add_argument("--no-link-monitor", action="store_true", help="do not watch the vehicle's heartbeat (ignored while jobs are taken over MQTT)")
    run.add_argument(
        "--link-monitor", action="store_true",
        help=f"also read the link on one thread and watch the vehicle's own heartbeat (a LOST link shows in the status lines; it only reports, it commands nothing); default: on, {LINK_MONITOR_ENVIRONMENT}=0 turns it off",
    )
    run.add_argument(
        "--link-timeout", type=float, default=None,
        help=f"seconds of silence after which the link is LOST (default: {LINK_TIMEOUT_ENVIRONMENT}, else {DEFAULT_LINK_TIMEOUT_S:g})",
    )
    run.add_argument("--settings", default=None, help="config/uav.json (default: none, so every switch is at its default, off)")
    run.add_argument(
        "--mqtt-host", default=None,
        help="MQTT broker to receive jobs from (hydra/bridges/uav/cmd/job); used only when job_entry.enabled is true in the settings (or HYDRA_UMC_BRIDGE_UAV_JOB_ENTRY=1). Plan-only: the answers say what the gate decided and no job is sent to the vehicle (an announced global stop asks it to hold its position; HYDRA_UMC_UAV_GLOBAL_STOP=0 switches following it off)",
    )
    run.add_argument("--mqtt-port", type=int, default=1883, help="MQTT broker port (default 1883)")
    return parser


def _status_line(heartbeat: GcsHeartbeat, out: TextIO, linked: LinkedSink | None = None) -> None:
    status = heartbeat.status()
    line: dict[str, object] = {
        "heartbeat": {"running": status.running, "rate_hz": status.rate_hz, "sent": status.sent, "failed": status.failed, "last_error": status.last_error, "withheld": status.withheld},
    }
    if linked is not None:
        line["link"] = linked.link_state()
    out.write(json.dumps(line) + "\n")
    out.flush()


def _open_job_entry(args: argparse.Namespace, host: str, linked: LinkedSink | None, mqtt_opener: Callable[..., object] | None, watch: Any = None) -> object | None:
    """Start the MQTT job entry when the settings (or the environment) switch it on; None while it is off. Plan-only: no job is sent to the vehicle (only the hold of a global stop)."""
    from hydra_umc_sdk.bridge_contract import CellState
    from hydra_umc_sdk.job_intake import IdempotencyStore

    from .coordinator import UavCoordinator
    from .flight_policy import FlightPolicy
    from .job_entry import UavJobEntry, enabled_from_environment
    from .settings import load_settings, with_server_switches

    # the switches of Server Admin (only when the host allows remote settings and names the server configuration file); the flight-policy ones only tighten
    server_config = getattr(args, "server_config", None)
    server_config = (server_config if isinstance(server_config, str) and server_config else None) or os.environ.get(SERVER_CONFIG_ENVIRONMENT, "").strip() or None
    settings = with_server_switches(load_settings(getattr(args, "settings", None)), server_config)
    if not (settings.job_entry.enabled or enabled_from_environment()):
        return None

    reader = None
    if settings.cell_state.source != "none":
        from .cell_source import build_cell_source

        reader = build_cell_source(settings.cell_state)

    def cell_state() -> CellState:
        # the bridge cannot vouch for a vehicle it has lost: with the link monitor on, a LOST link is a fault
        if linked is not None and linked.link_state().get("status") == "LOST":
            return CellState.FAULT
        if reader is not None:
            return CellState(reader.read())
        return CellState.READY

    # the state the autopilot reported is not mapped from its heartbeat yet, so the gate (fail-closed) refuses every flight phase here; only the requests that bring the vehicle to a safe state are answered as accepted
    # the flight policy comes from the settings and is on by default: no flight request is accepted without the envelope and a confirmation signed by the server
    verifier = None
    if settings.confirmation.required and settings.confirmation.key_file.strip():
        from .human_confirmation import ConfirmationVerifier, load_key

        verifier = ConfirmationVerifier(
            load_key(settings.confirmation.key_file),
            max_ttl_s=settings.confirmation.max_ttl_s,
            max_clock_skew_s=settings.confirmation.max_clock_skew_s,
            used_file=settings.confirmation.used_file,
        )
    policy = FlightPolicy(settings.envelope, settings.confirmation, settings.phases, verifier)
    # the one thing sent from here: when the global stop is followed and announced, the vehicle is asked to hold its position
    hold: Callable[[], object] | None = None
    if linked is not None and settings.global_stop.hold_position:
        link: Any = linked  # a LinkedSink forwards the sending side of the sink it wraps

        def hold() -> object:
            from .mavlink_transport import MavlinkFlightControl

            return MavlinkFlightControl().hold(link, link.target_system, link.target_component)
    store = IdempotencyStore(settings.job_entry.idempotency_file) if settings.job_entry.idempotency_file else None
    entry = UavJobEntry(UavCoordinator(store), cell_state, lambda: None, None, enabled=True, policy=policy, cell_source=settings.cell_state.source, hold=hold)
    # the watch exists only when the settings ask for the heartbeat to stop with the broker (off by default): without it the openers are called as before
    extra: dict[str, object] = {}
    if watch is not None and settings.job_entry.broker_loss_stops_heartbeat_s > 0:
        watch.stop_after_s = float(settings.job_entry.broker_loss_stops_heartbeat_s)
        extra["broker_watch"] = watch
    if mqtt_opener is None:
        from .mqtt_transport import open_mqtt_client  # lazy: paho-mqtt is optional

        return open_mqtt_client(host, args.mqtt_port, job_entry=entry, **extra)  # type: ignore[arg-type]
    return mqtt_opener(host, args.mqtt_port, job_entry=entry, **extra)


def run(
    args: argparse.Namespace,
    *,
    opener: Callable[..., object] | None = None,
    mqtt_opener: Callable[..., object] | None = None,
    stop: threading.Event | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    install_signals: bool = True,
) -> int:
    """The `run` command. `opener`, `stop`, `out` and `err` are injectable for the tests."""
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        rate = parse_rate_hz(args.heartbeat_hz) if args.heartbeat_hz is not None else rate_from_environment()
    except ValueError as error:
        err.write(f"error: {error}\n")
        return EXIT_USAGE
    if rate == 0:
        err.write("error: the heartbeat rate is 0 (off); `run` has nothing to do. Unset it or give a rate between 0.1 and 10 Hz.\n")
        return EXIT_USAGE
    if args.duration < 0 or args.status_every < 0 or args.heartbeat_timeout <= 0:
        err.write("error: --duration and --status-every cannot be negative and --heartbeat-timeout must be positive\n")
        return EXIT_USAGE

    link_monitor = bool(getattr(args, "link_monitor", False)) or (not getattr(args, "no_link_monitor", False) and os.environ.get(LINK_MONITOR_ENVIRONMENT, "").strip() != "0")
    target_system = getattr(args, "target_system", None)
    if target_system is not None and not 1 <= target_system <= 255:
        err.write("error: --target-system must be from 1 to 255\n")
        return EXIT_USAGE
    settings_path = getattr(args, "settings", None)
    if settings_path and not os.path.isfile(settings_path):
        err.write(f"error: --settings: {settings_path} does not exist\n")
        return EXIT_USAGE
    if not link_monitor and getattr(args, "mqtt_host", None):
        err.write("warning: the link monitor stays on while jobs are taken over MQTT\n")
        link_monitor = True
    link_timeout = DEFAULT_LINK_TIMEOUT_S
    if link_monitor:
        raw_timeout = getattr(args, "link_timeout", None)
        if raw_timeout is None and os.environ.get(LINK_TIMEOUT_ENVIRONMENT, "").strip():
            raw_timeout = plain_number(os.environ[LINK_TIMEOUT_ENVIRONMENT])
            if raw_timeout is None:
                err.write(f"error: {LINK_TIMEOUT_ENVIRONMENT} must be a number of seconds\n")
                return EXIT_USAGE
        if raw_timeout is not None:
            link_timeout = raw_timeout
        try:
            HeartbeatMonitor(link_timeout)  # refuses a timeout that is not a positive finite number
        except ValueError as error:
            err.write(f"error: --link-timeout: {error}\n")
            return EXIT_USAGE

    # order: the option, the environment of the deployment, then what an administrator saved in the Server's configuration
    key_file = getattr(args, "signing_key_file", None) or os.environ.get(SIGNING_KEY_ENVIRONMENT, "").strip() or None
    environment_unsigned = os.environ.get(SIGNING_ALLOW_UNSIGNED_ENVIRONMENT, "").strip()
    allow_unsigned: bool | None = True if getattr(args, "signing_allow_unsigned", False) else (environment_unsigned == "1" if environment_unsigned else None)
    server_config = getattr(args, "server_config", None) or os.environ.get(SERVER_CONFIG_ENVIRONMENT, "").strip() or None
    if server_config is not None and (key_file is None or allow_unsigned is None):
        try:
            saved_key_file, saved_unsigned = read_server_signing(server_config)
        except ValueError as error:
            err.write(f"error: {error}\n")
            return EXIT_USAGE
        if key_file is None:
            key_file = saved_key_file
        if allow_unsigned is None:
            allow_unsigned = saved_unsigned
    signing: dict[str, object] = {}
    if key_file is not None:
        from .mavlink_transport import load_signing_key  # lazy: nothing else here needs the transport module

        try:
            signing = {"signing_key": load_signing_key(key_file), "allow_unsigned": bool(allow_unsigned)}
        except ValueError as error:
            err.write(f"error: {error}\n")
            return EXIT_USAGE

    if opener is None:
        from .mavlink_transport import open_mavlink_connection as opener  # lazy: pymavlink is optional

    stop = stop or threading.Event()
    if install_signals and threading.current_thread() is threading.main_thread():
        for name in ("SIGINT", "SIGTERM"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), lambda *_a: stop.set())

    try:
        vehicle: dict[str, object] = {} if target_system is None else {"target_system": target_system}
        sink = opener(args.connection, heartbeat_timeout_seconds=args.heartbeat_timeout, **signing, **vehicle)  # type: ignore[misc]
    except Exception as error:  # noqa: BLE001 - any failure to open the link is reported, not a traceback
        err.write(f"error: the MAVLink link could not be opened: {error}\n")
        return EXIT_LINK

    linked: LinkedSink | None = None
    if link_monitor and callable(getattr(sink, "recv_match", None)):  # a sink that cannot receive has nothing to watch
        linked = LinkedSink(sink, HeartbeatMonitor(link_timeout)).start()
        sink = linked
    mqtt_client = None
    watch = BrokerWatch()
    mqtt_host = getattr(args, "mqtt_host", None)
    if mqtt_host:
        try:
            mqtt_client = _open_job_entry(args, mqtt_host, linked, mqtt_opener, watch)
            if mqtt_client is None:
                err.write("warning: --mqtt-host is given but the job entry is off (job_entry.enabled): no job is taken\n")
        except (ValueError, RuntimeError, OSError) as error:
            err.write(f"error: the job entry could not be started: {error}\n")
            close = getattr(sink, "close", None)
            if callable(close):
                close()
            return EXIT_USAGE
    def healthy() -> bool:
        # a station whose reader died hears nothing: it must not go on telling the autopilot that it is there
        return watch.healthy() and (linked is None or linked.link.error is None)

    heartbeat = GcsHeartbeat(sink, rate, healthy=healthy)  # type: ignore[arg-type]
    heartbeat.start()
    out.write(f"HEARTBEAT_RUNNING connection={args.connection} rate_hz={rate:g}\n")
    out.flush()
    waited = 0.0
    step = min([1.0] + [value for value in (args.status_every, args.duration) if value > 0])
    since_status = 0.0
    try:
        while not stop.is_set():
            if stop.wait(step):
                break
            waited += step
            since_status += step
            if args.status_every > 0 and since_status >= args.status_every:
                try:
                    _status_line(heartbeat, out, linked)
                except Exception as error:  # noqa: BLE001 - a status line must never stop the station heartbeat
                    err.write(f"warning: the status line could not be written: {error}\n")
                since_status = 0.0
            if args.duration > 0 and waited >= args.duration:
                break
    finally:
        heartbeat.stop()
        if mqtt_client is not None:
            for name in ("loop_stop", "disconnect"):
                action = getattr(mqtt_client, name, None)
                if callable(action):
                    action()
        close = getattr(sink, "close", None)
        if callable(close):
            close()
    _status_line(heartbeat, out, linked)
    final = heartbeat.status()
    out.write("HEARTBEAT_STOPPED\n")
    out.flush()
    return EXIT_OK if final.sent > 0 else EXIT_LINK


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exit_request:
        return int(exit_request.code or 0)
    if args.command == "run":
        return run(args)
    return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
