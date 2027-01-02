# =============================================================================
# HYDRA-UMC-BRIDGE-UAV - Limit and failure tests of the twin feed and the flight policy
# Copyright (C) 2026 JuanenRac (Electro Hobby 3D) <electrohobby3d@gmail.com>
# GPL-3.0-or-later - see LICENSE
# =============================================================================
"""Deterministic edge and failure cases: readings at the edge of the allowed range, readings that must be refused, parameters that are not numbers.

Simulator evidence only: nothing has flown.
"""
from __future__ import annotations

import unittest
from unittest import mock

from hydra_umc_sdk.bridge_contract import MachineState

from hydra_umc_bridge_uav import twin_telemetry
from hydra_umc_bridge_uav.flight_policy import FlightPolicy, PolicyVerdict
from hydra_umc_bridge_uav.settings import ConfirmationSettings, EnvelopeSettings, TwinSettings
from hydra_umc_bridge_uav.twin_telemetry import TwinFeed, from_mapping

HOME = (38.0, -1.0)
ENVELOPE = EnvelopeSettings(home_lat=HOME[0], home_lon=HOME[1])


class Reading:
    """A message with a type and the fields it is given."""

    def __init__(self, kind: str, **fields: object) -> None:
        self._kind = kind
        for name, value in fields.items():
            setattr(self, name, value)

    def get_type(self) -> str:
        return self._kind


def position(lat: object = 380000000, lon: object = -10000000, rel: object = 1500) -> Reading:
    return Reading("GLOBAL_POSITION_INT", lat=lat, lon=lon, relative_alt=rel)


def attitude(roll: object = 0.0, pitch: object = 0.0, yaw: object = 0.0) -> Reading:
    return Reading("ATTITUDE", roll=roll, pitch=pitch, yaw=yaw)


def feed() -> TwinFeed:
    return TwinFeed(*HOME, TwinSettings(min_interval_s=0.0), clock=lambda: 10.0)


class TwinFeedLimitTests(unittest.TestCase):
    def test_a_message_without_a_type_is_ignored(self) -> None:
        twin = feed()
        self.assertIsNone(twin.observe(object()))
        self.assertIsNone(twin.observe(Reading("HEARTBEAT")))
        self.assertEqual(twin.refused, 0)
        self.assertIsNone(twin.state())

    def test_a_non_callable_get_type_is_ignored(self) -> None:
        message = Reading("ATTITUDE")
        message.get_type = "ATTITUDE"  # type: ignore[assignment]
        self.assertIsNone(feed().observe(message))

    def test_position_fields_that_are_not_integers_are_refused(self) -> None:
        for bad in (38.0, True, None, "380000000"):
            twin = feed()
            self.assertIsNone(twin.observe(position(lat=bad)))
            self.assertEqual(twin.refused, 1, bad)
            self.assertIsNone(twin.state())

    def test_position_outside_the_globe_is_refused(self) -> None:
        for lat, lon in ((900000001, 0), (-900000001, 0), (0, 1800000001), (0, -1800000001)):
            twin = feed()
            twin.observe(position(lat=lat, lon=lon))
            self.assertEqual(twin.refused, 1, (lat, lon))
            self.assertIsNone(twin.state())

    def test_position_exactly_on_the_edge_of_the_globe_is_taken(self) -> None:
        twin = feed()
        twin.observe(position(lat=900000000, lon=1800000000))
        self.assertEqual(twin.refused, 0)

    def test_a_refused_position_keeps_the_last_good_one(self) -> None:
        twin = feed()
        twin.observe(position())
        twin.observe(position(lat=2 * 10**9))
        twin.observe(attitude())
        state = twin.state()
        self.assertIsNotNone(state)
        self.assertEqual(twin.refused, 1)

    def test_attitude_that_is_not_finite_is_refused(self) -> None:
        for bad in (float("nan"), float("inf"), -float("inf"), True, None, "0.1"):
            twin = feed()
            self.assertIsNone(twin.observe(attitude(roll=bad)))
            self.assertEqual(twin.refused, 1, bad)
            self.assertIsNone(twin.state())

    def test_nothing_is_sent_until_both_readings_are_known(self) -> None:
        sent: list[dict[str, object]] = []
        twin = TwinFeed(*HOME, TwinSettings(min_interval_s=0.0), sent.append, lambda: 10.0)
        self.assertIsNone(twin.observe(position()))
        self.assertEqual(sent, [])
        self.assertIsNotNone(twin.observe(attitude()))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["sequence"], 0)

    def test_the_interval_limits_the_rate_and_the_sequence_counts_only_sent_states(self) -> None:
        now = [100.0]
        twin = TwinFeed(*HOME, TwinSettings(min_interval_s=1.0), clock=lambda: now[0])
        twin.observe(position())
        self.assertIsNotNone(twin.observe(attitude()))
        now[0] = 100.5
        self.assertIsNone(twin.observe(attitude()))
        now[0] = 101.0
        state = twin.observe(attitude())
        self.assertIsNotNone(state)
        self.assertEqual(state["sequence"], 1)  # type: ignore[index]

    def test_a_state_that_breaks_the_contract_is_refused_and_not_sent(self) -> None:
        sent: list[dict[str, object]] = []
        twin = TwinFeed(*HOME, TwinSettings(min_interval_s=0.0), sent.append, lambda: 10.0)
        twin.observe(position())
        with mock.patch.object(twin_telemetry, "validate_twin_state", side_effect=twin_telemetry.ContractValidationError("bad")):
            self.assertIsNone(twin.observe(attitude()))
        self.assertEqual(twin.refused, 1)
        self.assertEqual(sent, [])
        self.assertIsNotNone(twin.observe(attitude()))  # the refusal did not use the interval or the sequence
        self.assertEqual(sent[0]["sequence"], 0)

    def test_the_home_point_is_checked(self) -> None:
        for lat, lon in ((90.1, 0.0), (-90.1, 0.0), (0.0, 180.1), (0.0, -180.1), (float("nan"), 0.0), (0.0, float("inf")), (True, 0.0)):
            with self.assertRaises(ValueError, msg=(lat, lon)):
                TwinFeed(lat, lon)  # type: ignore[arg-type]
        TwinFeed(90.0, 180.0)
        TwinFeed(-90.0, -180.0)

    def test_settings_that_are_not_valid_stop_the_feed(self) -> None:
        with self.assertRaises(ValueError):
            TwinFeed(*HOME, TwinSettings(min_interval_s=-1.0))

    def test_home_from_a_mapping_needs_finite_numbers(self) -> None:
        self.assertEqual(from_mapping({"home_lat": 1, "home_lon": 2.5}), (1.0, 2.5))
        for values in ({}, {"home_lat": 1}, {"home_lat": "1", "home_lon": 2}, {"home_lat": float("nan"), "home_lon": 2}, {"home_lat": 1, "home_lon": float("inf")}, {"home_lat": None, "home_lon": None}):
            with self.assertRaises(ValueError, msg=values):
                from_mapping(values)


def job(request: str, **parameters: object) -> dict[str, object]:
    return {"job_id": "job-1", "parameters": parameters}


class PolicyParameterTests(unittest.TestCase):
    def policy(self, **kwargs: object) -> FlightPolicy:
        return FlightPolicy(ENVELOPE, ConfirmationSettings(required=False), **kwargs)  # type: ignore[arg-type]

    def test_a_parameter_that_is_not_a_number_is_refused(self) -> None:
        for value in ("high", "", "1,5", "0x10 m"):
            verdict = self.policy().review(job("TAKEOFF", takeoff_altitude_m=value), "TAKEOFF", None)
            self.assertFalse(verdict.accepted, value)
            self.assertIn("takeoff_altitude_m is not a number", verdict.reason)

    def test_a_parameter_that_is_not_finite_is_refused(self) -> None:
        for value in ("nan", "inf", "-inf", float("nan")):
            verdict = self.policy().review(job("TAKEOFF", takeoff_altitude_m=value), "TAKEOFF", None)
            self.assertFalse(verdict.accepted, value)
            self.assertIn("is not a finite number", verdict.reason)

    def test_a_waypoint_with_a_bad_coordinate_is_refused(self) -> None:
        verdict = self.policy().review(job("GOTO_WAYPOINT", waypoint_lat="north", waypoint_lon="-1"), "GOTO_WAYPOINT", None)
        self.assertFalse(verdict.accepted)
        self.assertIn("waypoint_lat", verdict.reason)

    def test_parameters_that_are_not_a_mapping_are_not_checked_by_the_envelope(self) -> None:
        for parameters in (None, [], "takeoff_altitude_m=999", 7):
            verdict = self.policy().review({"job_id": "job-1", "parameters": parameters}, "GOTO_WAYPOINT", None)
            self.assertTrue(verdict.accepted, parameters)

    def test_a_request_without_the_numbers_is_left_to_the_gate(self) -> None:
        self.assertFalse(self.policy().review(job("TAKEOFF"), "TAKEOFF", None).accepted)  # no altitude is assumed
        self.assertTrue(self.policy().review(job("GOTO_WAYPOINT", waypoint_lat=38.0), "GOTO_WAYPOINT", None).accepted)

    def test_a_request_that_the_envelope_does_not_know_passes(self) -> None:
        self.assertTrue(self.policy().review(job("ARM", takeoff_altitude_m="nan"), "ARM", None).accepted)

    def test_the_safe_requests_and_requests_without_a_name_never_go_through_the_policy(self) -> None:
        strict = FlightPolicy(EnvelopeSettings(), ConfirmationSettings(required=True))
        for request in (None, "RETURN_TO_LAUNCH", "LAND", "DISARM"):
            self.assertTrue(strict.review({"parameters": {"takeoff_altitude_m": "nan"}}, request, MachineState.RUNNING).accepted, request)

    def test_a_required_envelope_without_a_home_point_refuses(self) -> None:
        verdict = FlightPolicy(EnvelopeSettings(), ConfirmationSettings(required=False)).review(job("TAKEOFF"), "TAKEOFF", None)
        self.assertFalse(verdict.accepted)
        self.assertIn("no flight envelope is configured", verdict.reason)

    def test_a_required_confirmation_without_a_verifier_refuses(self) -> None:
        verdict = FlightPolicy(ENVELOPE, ConfirmationSettings(required=True)).review(job("TAKEOFF"), "TAKEOFF", None)
        self.assertFalse(verdict.accepted)
        self.assertIn("no confirmation key is configured", verdict.reason)


class PolicyFlightNoteTests(unittest.TestCase):
    def test_a_confirmation_that_cannot_be_used_refuses_the_request(self) -> None:
        class Used:
            def consume(self, confirmation: object) -> bool:
                return False

        policy = FlightPolicy(ENVELOPE, ConfirmationSettings(required=False), verifier=Used())  # type: ignore[arg-type]
        self.assertIsNone(policy.use_confirmation(PolicyVerdict(True, "ok")))
        verdict = PolicyVerdict(True, "ok", confirmation=object())  # type: ignore[arg-type]
        self.assertEqual(policy.use_confirmation(verdict), "this confirmation was already used")

    def test_a_request_to_come_home_ends_the_flight_for_chaining(self) -> None:
        now = [50.0]
        policy = FlightPolicy(ENVELOPE, ConfirmationSettings(required=False), clock=lambda: now[0])
        policy.note_flight(PolicyVerdict(True, "ok", request="GOTO_WAYPOINT"), sent=True)
        self.assertTrue(policy._flight_ok)
        policy.note_flight(PolicyVerdict(True, "ok", request="RETURN_TO_LAUNCH"), sent=True)
        self.assertFalse(policy._flight_ok)

    def test_a_request_that_was_not_sent_does_not_open_the_chain(self) -> None:
        policy = FlightPolicy(ENVELOPE, ConfirmationSettings(required=False))
        policy.note_flight(PolicyVerdict(True, "ok", request="HOVER_AND_CAPTURE"), sent=False)
        self.assertFalse(policy._flight_ok)

    def test_a_verdict_without_a_request_changes_nothing(self) -> None:
        policy = FlightPolicy(ENVELOPE, ConfirmationSettings(required=False))
        policy.note_flight(PolicyVerdict(True, "ok", request="GOTO_WAYPOINT"), sent=True)
        policy.note_flight(PolicyVerdict(True, "ok"), sent=False)
        self.assertTrue(policy._flight_ok)
        policy.reset_flight()
        self.assertFalse(policy._flight_ok)


if __name__ == "__main__":
    unittest.main()
