# =============================================================================
# HYDRA-UMC-BRIDGE-UAV - One receiver thread for a MAVLink connection
# Copyright (C) 2026 JuanenRac (Electro Hobby 3D) <electrohobby3d@gmail.com>
# GPL-3.0-or-later - see LICENSE
# =============================================================================

"""A single reader of a MAVLink connection that feeds the link watchdog.

Reading a connection from two places (the heartbeat watchdog and the wait for
a COMMAND_ACK) makes them steal each other's messages. `MavlinkLink` is the one
reader: a thread takes every message from the connection, every vehicle
HEARTBEAT refreshes the `HeartbeatMonitor`, and every other message is kept per
type so `recv_match()` (the same signature `MavlinkFlightControl` already waits
on) can hand it out. If the connection fails, the thread stops and the monitor
stops being refreshed, so the link goes LOST: it never reports a link it can
no longer read.
"""

from __future__ import annotations

from collections import defaultdict, deque
import threading
import time
from typing import Callable, Protocol

from .heartbeat import HeartbeatMonitor

# MAV_TYPE_GCS: a ground station's own heartbeat is not the vehicle's.
_MAV_TYPE_GCS = 6
# MAV_AUTOPILOT_INVALID: a component that is not an autopilot (a gimbal, a camera, a companion computer) says so in its HEARTBEAT.
_MAV_AUTOPILOT_INVALID = 8
_QUEUE_DEPTH = 64


class _Reader(Protocol):
    def recv_match(self, type: str | None, blocking: bool, timeout: float) -> object | None: ...


class MavlinkLink:
    """Reads a MAVLink connection on one thread and routes what it hears."""

    def __init__(
        self,
        connection: _Reader,
        monitor: HeartbeatMonitor,
        clock: Callable[[], float] = time.monotonic,
        poll_s: float = 0.1,
    ) -> None:
        if poll_s <= 0:
            raise ValueError("poll_s must be positive")
        self._connection = connection
        self._monitor = monitor
        self._clock = clock
        self._poll_s = poll_s
        self._queues: dict[str, deque[object]] = defaultdict(lambda: deque(maxlen=_QUEUE_DEPTH))
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.error: BaseException | None = None

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("the link is already started")
        self._thread = threading.Thread(target=self._run, name="mavlink-link", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                message = self._connection.recv_match(type=None, blocking=True, timeout=self._poll_s)
            except Exception as error:  # a failed link must end the thread, not be retried silently
                self.error = error
                with self._cond:
                    self._cond.notify_all()
                return
            if message is None:
                continue
            self._dispatch(message)

    def _is_vehicle_heartbeat(self, message: object) -> bool:
        """True for the HEARTBEAT of the vehicle's autopilot: not a ground station, not a component that is no autopilot, and (when both ends
        say which system they are) not another system on the same link. Only these keep the watchdog alive."""

        if getattr(message, "type", None) == _MAV_TYPE_GCS:
            return False
        if getattr(message, "autopilot", None) == _MAV_AUTOPILOT_INVALID:
            return False
        target = getattr(self._connection, "target_system", None)
        source_of = getattr(message, "get_srcSystem", None)
        if isinstance(target, int) and not isinstance(target, bool) and target > 0 and callable(source_of):
            try:
                return source_of() == target
            except Exception:  # noqa: BLE001
                return True
        return True

    def _dispatch(self, message: object) -> None:
        get_type = getattr(message, "get_type", None)
        kind = get_type() if callable(get_type) else None
        if not isinstance(kind, str):
            return
        if kind == "HEARTBEAT":
            if self._is_vehicle_heartbeat(message):
                self._monitor.observe(self._clock())
            return
        with self._cond:
            self._queues[kind].append(message)
            self._cond.notify_all()

    def discard(self, type: str) -> None:
        """Forget the kept messages of `type`: an answer heard before a command was sent is not the answer to it."""
        with self._cond:
            self._queues.pop(type, None)

    def recv_match(self, type: str | list[str], blocking: bool, timeout: float) -> object | None:
        """The oldest kept message of `type` (a name, or several in order of preference), waiting up to `timeout` seconds when `blocking`."""

        kinds = [type] if isinstance(type, str) else list(type)

        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while True:
                for kind in kinds:
                    queue = self._queues.get(kind)
                    if queue:
                        return queue.popleft()
                if not blocking or self.error is not None or self._stop.is_set():
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)


class LinkedSink:
    """A command sink whose receiving goes through a `MavlinkLink`.

    Sending (``command_long_send``, ``command_int_send``, ``heartbeat_send``, ``target_system``, ...) is passed to the
    underlying sink; ``recv_match`` is answered by the link's one reader, so a wait for a ``COMMAND_ACK`` and the heartbeat
    watchdog no longer take messages from each other. ``start()`` starts the reader, ``close()`` stops it and closes the sink.
    """

    def __init__(self, sink: object, monitor: HeartbeatMonitor, clock: Callable[[], float] = time.monotonic, poll_s: float = 0.1) -> None:
        self._sink = sink
        self.monitor = monitor
        self.link = MavlinkLink(sink, monitor, clock=clock, poll_s=poll_s)  # type: ignore[arg-type]
        self._clock = clock

    def start(self) -> "LinkedSink":
        self.link.start()
        return self

    def recv_match(self, type: str | list[str], blocking: bool, timeout: float) -> object | None:
        return self.link.recv_match(type, blocking, timeout)

    def discard_pending(self, type: str) -> None:
        self.link.discard(type)

    def link_state(self) -> dict[str, object]:
        """What the watchdog says now, as plain data for a status line: the status, the silence in seconds and the failsafe it would ask for."""
        state = self.monitor.read(self._clock)
        seconds = state.seconds_since_last_heartbeat
        return {
            "status": state.status.value,
            "seconds_since_heartbeat": None if seconds == float("inf") else round(seconds, 2),
            "failsafe_action": state.failsafe_action,
            "reader_running": self.link.running,
            "reader_error": None if self.link.error is None else str(self.link.error),
        }

    def close(self) -> None:
        self.link.stop()
        close = getattr(self._sink, "close", None)
        if callable(close):
            close()

    def __getattr__(self, name: str) -> object:
        # everything that is not receiving is the underlying sink's (only called for names not found on this object)
        return getattr(self._sink, name)
