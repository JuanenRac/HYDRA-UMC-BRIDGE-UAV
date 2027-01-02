# =============================================================================
# HYDRA-UMC-BRIDGE-UAV - Link, confirmation and send hardening tests
# Copyright (C) 2026 JuanenRac (Electro Hobby 3D) <electrohobby3d@gmail.com>
# GPL-3.0-or-later - see LICENSE
# =============================================================================
"""An old answer is not the answer, coming home is repeated, what was validated is what goes out, and an old reading is not sent as the present."""

import json
import sqlite3
import unittest
from unittest import mock

from hydra_umc_bridge_uav import UavCoordinator, UavDispatch
from hydra_umc_bridge_uav.heartbeat import HeartbeatMonitor, LinkStatus
from hydra_umc_bridge_uav.mavlink_link import LinkedSink, MavlinkLink
from hydra_umc_bridge_uav.mavlink_transport import MavlinkFlightControl
from hydra_umc_bridge_uav.settings import TwinSettings
from hydra_umc_bridge_uav.twin_telemetry import TwinFeed
from hydra_umc_sdk.bridge_contract import CellState
from hydra_umc_sdk.job_intake import IdempotencyStore

RTL, LAND, TAKEOFF = 20, 21, 22


class Message:
    def __init__(self, kind: str, system: int = 1, component: int = 1, **fields: object) -> None:
        self._kind, self._system, self._component = kind, system, component
        self.__dict__.update(fields)

    def get_type(self) -> str:
        return self._kind

    def get_srcSystem(self) -> int:
        return self._system

    def get_srcComponent(self) -> int:
        return self._component


class Mute:
    """A vehicle that answers nothing."""

    def __init__(self) -> None:
        self.sent: list[tuple] = []

    def command_long_send(self, *args: object) -> None:
        self.sent.append(args)

    def recv_match(self, type: object, blocking: bool, timeout: float) -> object | None:
        return None


class HeartbeatTests(unittest.TestCase):
    def test_a_beat_heard_between_the_clock_and_the_reading_does_not_raise(self) -> None:
        monitor = HeartbeatMonitor(5.0)
        times = iter([10.0, 11.0])
        monitor.observe(next(times))
        self.assertEqual(monitor.read(lambda: next(times)).status, LinkStatus.OK)


class LinkTests(unittest.TestCase):
    def test_several_kinds_can_be_asked_for_at_once(self) -> None:
        link = MavlinkLink(Mute(), HeartbeatMonitor(5.0))  # type: ignore[arg-type]
        link._dispatch(Message("MISSION_ACK"))
        self.assertIsNotNone(link.recv_match(["MISSION_REQUEST_INT", "MISSION_ACK"], False, 0.0))

    def test_an_answer_heard_before_the_command_is_not_its_confirmation(self) -> None:
        linked = LinkedSink(Mute(), HeartbeatMonitor(5.0))
        linked.link._dispatch(Message("COMMAND_ACK", command=RTL, result=0))
        result = MavlinkFlightControl().send(linked, 1, 1, UavDispatch(True, "RETURN_TO_LAUNCH", "ok"), ack_timeout_seconds=0.01, safe_retries=0)
        self.assertFalse(result.sent)

    def test_the_answer_of_another_component_is_not_the_confirmation(self) -> None:
        class Other(Mute):
            def recv_match(self, type: object, blocking: bool, timeout: float) -> object | None:
                return Message("COMMAND_ACK", component=190, command=LAND, result=0) if self.sent else None

        result = MavlinkFlightControl().send(Other(), 1, 1, UavDispatch(True, "LAND", "ok"), ack_timeout_seconds=0.01, safe_retries=0)
        self.assertFalse(result.sent)


class RetryTests(unittest.TestCase):
    def test_coming_home_is_repeated_counting_the_repetitions(self) -> None:
        sink = Mute()
        MavlinkFlightControl().send(sink, 1, 1, UavDispatch(True, "RETURN_TO_LAUNCH", "ok"), ack_timeout_seconds=0.01)
        self.assertEqual([args[3] for args in sink.sent], [0, 1, 2])

    def test_a_takeoff_is_never_repeated(self) -> None:
        sink = Mute()
        MavlinkFlightControl().send(sink, 1, 1, UavDispatch(True, "TAKEOFF", "ok"), ack_timeout_seconds=0.01)
        self.assertEqual(len(sink.sent), 1)

    def test_the_validated_altitude_is_the_one_sent(self) -> None:
        sink = Mute()
        dispatch = UavDispatch(True, "TAKEOFF", "ok", parameters=(("takeoff_altitude_m", 5.0),))
        MavlinkFlightControl().send(sink, 1, 1, dispatch, ack_timeout_seconds=0.01)
        self.assertEqual(sink.sent[0][-1], 5.0)


class StoreTests(unittest.TestCase):
    def test_an_abort_is_decided_even_with_the_key_file_locked(self) -> None:
        store = IdempotencyStore()
        job = {"schema_version": "1.0", "job_id": "j", "idempotency_key": "k", "source": "orchestrator", "phase": "ABORT", "machine_state": "IDLE", "parameters": {}}
        with mock.patch.object(store, "remember", side_effect=sqlite3.OperationalError("database is locked")):
            dispatch = UavCoordinator(store).handle_message(job, CellState.READY, None)
        self.assertTrue(dispatch.accepted, dispatch.reason)


class HeartbeatOfAnAutopilotTests(unittest.TestCase):
    def test_a_ground_station_that_beats_first_is_passed_over(self) -> None:
        class Connection:
            beats = [Message("HEARTBEAT", system=255, type=6, autopilot=8), Message("HEARTBEAT", system=7, type=2, autopilot=12)]

            def wait_heartbeat(self, timeout: float) -> object | None:
                return self.beats.pop(0) if self.beats else None

        from hydra_umc_bridge_uav.mavlink_transport import _wait_autopilot_heartbeat

        connection = Connection()
        self.assertIsNotNone(_wait_autopilot_heartbeat(connection, 1.0, None))
        self.assertEqual(connection.target_system, 7)  # type: ignore[attr-defined]


class TwinAgeTests(unittest.TestCase):
    def test_a_position_that_stopped_arriving_is_not_sent_as_current(self) -> None:
        now = [1000.0]
        feed = TwinFeed(38.0, -1.0, TwinSettings(), clock=lambda: now[0])
        feed.observe(Message("GLOBAL_POSITION_INT", lat=380000000, lon=-10000000, relative_alt=1000))
        now[0] += 60.0
        self.assertIsNone(feed.observe(Message("ATTITUDE", roll=0.0, pitch=0.0, yaw=0.0)))


if __name__ == "__main__":
    unittest.main()
