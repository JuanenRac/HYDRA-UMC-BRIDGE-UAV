# =============================================================================
# HYDRA-UMC-BRIDGE-UAV - Holding position on the global stop
# Copyright (C) 2026 JuanenRac (Electro Hobby 3D) <electrohobby3d@gmail.com>
# GPL-3.0-or-later - see LICENSE
# =============================================================================
"""An announced global stop asks the vehicle to stay where it is: once per stop, never a disarm, on by default, switchable off. Fakes only."""

from __future__ import annotations

import argparse
import json
import math
import os
import tempfile
import unittest
from unittest import mock

from hydra_umc_sdk.global_stop import DEFAULT_TOPIC, GlobalStopGuard, GlobalStopSettings

from hydra_umc_bridge_uav import cli
from hydra_umc_bridge_uav.coordinator import UavCoordinator
from hydra_umc_bridge_uav.job_entry import UavJobEntry
from hydra_umc_bridge_uav.mavlink_transport import MavlinkFlightControl, MavlinkSendResult
from hydra_umc_bridge_uav.settings import load_settings

from test_global_stop import READY, STOPPED, Client

PAUSE, LOITER, DISARM_OR_ARM = 193, 17, 400


class Ack:
    def __init__(self, command: int, result: int) -> None:
        self.command, self.result = command, result


class Sink:
    """Answers each command with the result given for it (accepted by default)."""

    target_system, target_component = 1, 1

    def __init__(self, results: dict[int, int] | None = None) -> None:
        self.results = results or {}
        self.sent: list[tuple] = []

    def command_long_send(self, *args) -> None:
        self.sent.append(args)

    def recv_match(self, type, blocking, timeout):
        command = self.sent[-1][2]
        return Ack(command, self.results.get(command, 0))


def entry(hold) -> UavJobEntry:
    guard = GlobalStopGuard(GlobalStopSettings(enabled=True, topic=DEFAULT_TOPIC, strict=False))
    return UavJobEntry(UavCoordinator(), lambda: None, lambda: None, None, enabled=True, global_stop=guard, hold=hold)  # type: ignore[arg-type,return-value]


def announce(e: UavJobEntry, payload: bytes) -> None:
    e.on_message(Client(), DEFAULT_TOPIC, payload)
    if e.hold_thread is not None:
        e.hold_thread.join(5)


class EntryTests(unittest.TestCase):
    def test_one_hold_per_stop(self) -> None:
        calls: list[int] = []
        e = entry(lambda: calls.append(1) or MavlinkSendResult(True, "ok"))
        announce(e, READY)
        self.assertEqual(calls, [])
        announce(e, STOPPED)
        announce(e, STOPPED)
        self.assertEqual(len(calls), 1)
        announce(e, READY)
        announce(e, STOPPED)
        self.assertEqual(len(calls), 2)

    def test_a_hold_that_fails_is_tried_at_the_next_announcement(self) -> None:
        answers: list[object] = [OSError("link"), MavlinkSendResult(False, "no ack"), MavlinkSendResult(True, "ok")]
        calls: list[int] = []

        def hold() -> object:
            calls.append(1)
            result = answers[len(calls) - 1]
            if isinstance(result, Exception):
                raise result
            return result

        e = entry(hold)
        for _ in range(4):
            announce(e, STOPPED)
        self.assertEqual(len(calls), 3)


class CommandTests(unittest.TestCase):
    def test_pause_is_sent_and_the_motors_are_never_touched(self) -> None:
        sink = Sink()
        self.assertTrue(MavlinkFlightControl().hold(sink, 1, 1).sent)
        self.assertEqual([c[2] for c in sink.sent], [PAUSE])
        self.assertEqual(sink.sent[0][4], 0)  # param1=0: pause

    def test_a_refused_pause_falls_back_to_loiter(self) -> None:
        sink = Sink({PAUSE: 3})
        self.assertTrue(MavlinkFlightControl().hold(sink, 1, 1).sent)
        self.assertEqual([c[2] for c in sink.sent], [PAUSE, LOITER])
        self.assertTrue(math.isnan(sink.sent[1][7]))
        self.assertNotIn(DISARM_OR_ARM, [c[2] for c in sink.sent])


class SettingsAndWiringTests(unittest.TestCase):
    def test_on_by_default_and_the_shipped_file_says_so(self) -> None:
        self.assertTrue(load_settings(None).global_stop.hold_position)
        self.assertTrue(load_settings("config/uav.json").global_stop.hold_position)

    def test_a_bad_value_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "uav.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"global_stop": {"hold_position": "no"}}, handle)
            with self.assertRaises(ValueError):
                load_settings(path)

    def opened(self, settings: str | None, linked: object) -> UavJobEntry:
        seen: dict[str, UavJobEntry] = {}
        args = argparse.Namespace(settings=settings, server_config=None, mqtt_port=1883)
        with mock.patch.dict(os.environ, {"HYDRA_UMC_BRIDGE_UAV_JOB_ENTRY": "1", "HYDRA_UMC_UAV_GLOBAL_STOP": "1"}):
            cli._open_job_entry(args, "broker", linked, lambda *a, job_entry, **k: seen.setdefault("entry", job_entry))  # type: ignore[arg-type]
        return seen["entry"]

    def test_run_asks_the_vehicle_on_its_link_to_hold(self) -> None:
        sink = Sink()
        announce(self.opened(None, sink), STOPPED)
        self.assertEqual([c[2] for c in sink.sent], [PAUSE])

    def test_switched_off_nothing_is_sent_and_new_work_is_still_refused(self) -> None:
        sink = Sink()
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "uav.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"global_stop": {"hold_position": False}}, handle)
            e = self.opened(path, sink)
        announce(e, STOPPED)
        self.assertEqual(sink.sent, [])
        self.assertTrue(e.global_stop.blocks())


if __name__ == "__main__":
    unittest.main()
