# =============================================================================
# HYDRA-UMC-BRIDGE-UAV - Regression: obeying the global stop is the factory setting
# Copyright (C) 2026 JuanenRac (Electro Hobby 3D) <electrohobby3d@gmail.com>
# GPL-3.0-or-later - see LICENSE
# =============================================================================
"""With nothing configured the bridge follows the announcement of the global stop; 0, false, no or off switches it off; starting while the stop is already announced is safe.

Run against stand-ins only: no machine, broker or vehicle is involved.
"""

import os
import unittest
from unittest import mock

from hydra_umc_sdk.bridge_contract import CellState, MachineState
from hydra_umc_sdk.global_stop import DEFAULT_TOPIC

from hydra_umc_bridge_uav.job_entry import ENABLE_ENVIRONMENT, UavJobEntry, global_stop_settings_from_environment
from hydra_umc_bridge_uav.coordinator import UavCoordinator
from test_global_stop import Client, STOPPED

ENVIRONMENT = "HYDRA_UMC_UAV_GLOBAL_STOP"


def from_environment(value):
    with mock.patch.dict(os.environ):
        for name in (ENVIRONMENT, ENVIRONMENT + "_STRICT", ENVIRONMENT + "_TOPIC"):
            os.environ.pop(name, None)
        if value is not None:
            os.environ[ENVIRONMENT] = value
        return global_stop_settings_from_environment()


class FactorySwitchTests(unittest.TestCase):
    def test_nothing_set_or_not_a_word_for_off_obeys_the_stop(self) -> None:
        for value in (None, "", "1", "true", "yes", "on", "offf"):
            with self.subTest(value=value):
                settings = from_environment(value)
                self.assertTrue(settings.enabled)
                self.assertFalse(settings.strict)
                self.assertEqual(settings.topic, DEFAULT_TOPIC)

    def test_the_words_for_off_switch_it_off(self) -> None:
        for value in ("0", "false", "no", "off", " OFF ", "False"):
            with self.subTest(value=value):
                self.assertFalse(from_environment(value).enabled)


def default_entry(hold=None, *, job_entry_switch="1") -> UavJobEntry:
    with mock.patch.dict(os.environ, {ENABLE_ENVIRONMENT: job_entry_switch}):
        os.environ.pop(ENVIRONMENT, None)
        return UavJobEntry(UavCoordinator(), lambda: CellState.READY, lambda: MachineState.IDLE, hold=hold)


class FactoryEntryTests(unittest.TestCase):
    def test_a_stop_that_was_already_there_at_start_asks_for_one_hold(self) -> None:
        holds: list[str] = []

        def hold() -> object:
            holds.append("hold")
            return mock.Mock(sent=True)

        entry = default_entry(hold)
        self.assertIn((DEFAULT_TOPIC, 1), entry.subscriptions())
        for _ in range(2):
            entry.on_message(Client(), DEFAULT_TOPIC, STOPPED, retained=True)
        assert entry.hold_thread is not None
        entry.hold_thread.join(timeout=5)
        self.assertEqual(holds, ["hold"])

    def test_without_a_vehicle_link_a_stop_sends_nothing(self) -> None:
        entry = default_entry()
        client = Client()
        entry.on_message(client, DEFAULT_TOPIC, STOPPED, retained=True)
        self.assertIsNone(entry.hold_thread)
        self.assertEqual(client.sent, [])

    def test_with_the_job_entry_off_the_stop_is_not_even_listened_to(self) -> None:
        holds: list[str] = []
        entry = default_entry(lambda: holds.append("hold"), job_entry_switch="0")
        self.assertEqual(entry.subscriptions(), [])
        entry.on_message(Client(), DEFAULT_TOPIC, STOPPED)
        self.assertIsNone(entry.hold_thread)
        self.assertEqual(holds, [])


if __name__ == "__main__":
    unittest.main()
