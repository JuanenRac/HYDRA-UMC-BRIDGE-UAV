# =============================================================================
# HYDRA-UMC-BRIDGE-UAV - Entry point for jobs (cmd/job)
# Copyright (C) 2026 JuanenRac (Electro Hobby 3D) <electrohobby3d@gmail.com>
# GPL-3.0-or-later - see LICENSE
# =============================================================================
"""The entry point that receives jobs over MQTT, like the other bridges, and decides them with `UavCoordinator`.

`hydra/bridges/uav/cmd/job` carries one `BridgeJob` (the `job_to_dict` shape). A retained replay is ignored, a message that is too large, unreadable or malformed is
refused, and a repeated idempotency key is not run twice (a request that only brings the vehicle to a safe state is the exception, see `UavCoordinator.handle_message`).
The answer goes to `hydra/bridges/uav/cmd/job/result`.

The entry decides; it does not fly. Without a `sender` the answer says `sent: false` and `mode: plan-only`. With a `sender` (a function that takes the accepted
`UavDispatch` and returns the `MavlinkSendResult`) the request is handed to it, and `ARM` is never confirmed here: the sender owns that opt-in.

Off by default (`job_entry.enabled` in `config/uav.json`, or `HYDRA_UMC_BRIDGE_UAV_JOB_ENTRY=1`): when off the bridge subscribes to nothing and answers nothing.

It also follows the global stop of the server (`HYDRA_UMC_UAV_GLOBAL_STOP=0`, false, no or off switches that off; the topic is `HYDRA_UMC_UAV_GLOBAL_STOP_TOPIC`, `HYDRA_UMC_UAV_GLOBAL_STOP_STRICT=1` also refuses
before the first announcement). While the last announcement says `SAFE_STOP`, or cannot be read, every job that asks the vehicle to do something (arm, take off, go to a point,
hover and capture) is refused with the reason and does not use up its idempotency key; the requests that only bring it to a safe state (return to launch, land, disarm) go through, because
a vehicle in the air must always be able to come home. Only a clear `READY` ends the refusal.
With a `hold` function, an announced stop also calls it once, so that a vehicle in flight stays where it is (`global_stop.hold_position` in `config/uav.json`,
on by default); nothing is resumed when the stop ends.
Not run against a real broker or vehicle.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import threading
from dataclasses import replace
from typing import Callable, Protocol

from hydra_umc_sdk.bridge_contract import CellState, MachineState
from hydra_umc_sdk.global_stop import GlobalStopGuard, GlobalStopSettings, settings_from_environment

from .coordinator import UavCoordinator, UavDispatch
from .flight_policy import FlightPolicy, validated_parameters

_LOG = logging.getLogger(__name__)

TOPIC_PREFIX = "hydra/bridges/uav/"
JOB_TOPIC = f"{TOPIC_PREFIX}cmd/job"
RESULT_TOPIC = f"{JOB_TOPIC}/result"
ENABLE_ENVIRONMENT = "HYDRA_UMC_BRIDGE_UAV_JOB_ENTRY"
MAX_PAYLOAD_BYTES = 16 * 1024
GLOBAL_STOP_ENVIRONMENT_NAME = "UAV"

# Obeying the global stop is the factory setting: a host switches it off with one of these words in HYDRA_UMC_UAV_GLOBAL_STOP.
GLOBAL_STOP_OFF_WORDS = frozenset({"0", "false", "no", "off"})


def global_stop_settings_from_environment() -> GlobalStopSettings:
    """The `HYDRA_UMC_UAV_GLOBAL_STOP*` switches of the host, with the stop obeyed unless the first one says 0, false, no or off."""
    value = os.environ.get(f"HYDRA_UMC_{GLOBAL_STOP_ENVIRONMENT_NAME}_GLOBAL_STOP", "").strip().lower()
    return dataclasses.replace(settings_from_environment(GLOBAL_STOP_ENVIRONMENT_NAME), enabled=value not in GLOBAL_STOP_OFF_WORDS)


class MqttPublisher(Protocol):
    def publish(self, topic: str, payload: str) -> object: ...


def enabled_from_environment() -> bool:
    return os.environ.get(ENABLE_ENVIRONMENT, "").strip() == "1"


class UavJobEntry:
    """Receives the jobs of `cmd/job`, decides them with the coordinator and, only when a sender was given, forwards what the gate accepted."""

    def __init__(
        self,
        coordinator: UavCoordinator,
        cell_state: Callable[[], CellState],
        machine_state: Callable[[], MachineState | None],
        sender: Callable[[UavDispatch], object] | None = None,
        *,
        enabled: bool | None = None,
        global_stop: GlobalStopGuard | GlobalStopSettings | None = None,
        policy: FlightPolicy | None = None,
        cell_source: str = "none",
        hold: Callable[[], object] | None = None,
    ) -> None:
        """`cell_state` and `machine_state` are read for every job; the second one must be what the autopilot reported (None when unknown: the gate refuses flight phases)."""
        self._coordinator = coordinator
        self._cell_state = cell_state
        self._machine_state = machine_state
        self._sender = sender
        # asks the vehicle to stay where it is when a global stop is announced; it runs on a thread of its own so that the network loop is not held
        self._hold = hold
        self._held = False
        self.hold_thread: threading.Thread | None = None
        # where the cell state comes from, said in every answer: "none" is the built-in reading (READY, or FAULT while the link is lost), the others are the sources of the settings
        self._cell_source = cell_source
        # the flight policy (required envelope, human confirmation, chaining in flight); None keeps the entry as it was, the command line always builds one from the settings
        self._policy = policy
        self.enabled = enabled_from_environment() if enabled is None else bool(enabled)
        # follows the global stop that the server announces (hydra_umc_sdk.global_stop); on unless HYDRA_UMC_UAV_GLOBAL_STOP says 0, false, no or off, or a guard is given
        if isinstance(global_stop, GlobalStopGuard):
            self.global_stop = global_stop
        elif global_stop is not None:
            self.global_stop = GlobalStopGuard(global_stop)
        else:
            self.global_stop = GlobalStopGuard(global_stop_settings_from_environment())

    def subscriptions(self) -> list[tuple[str, int]]:
        if not self.enabled:
            return []
        subscriptions = [(JOB_TOPIC, 1)]
        if self.global_stop.enabled:
            subscriptions.append((self.global_stop.topic, 1))
        return subscriptions

    def handles(self, topic: str) -> bool:
        if not self.enabled:
            return False
        return topic == JOB_TOPIC or (self.global_stop.enabled and topic == self.global_stop.topic)

    def on_message(self, client: MqttPublisher, topic: str, payload: bytes, *, retained: bool = False) -> dict[str, object] | None:
        """Handle one message of `cmd/job`; publish the answer and return it (None when there is nothing to answer). Never raises."""
        if not self.handles(topic):
            return None
        if topic == self.global_stop.topic and topic != JOB_TOPIC:
            # the announcement is retained on purpose: it is the state, not a replay of an order, so it is read whatever the flag says
            self.global_stop.observe(payload)
            self._hold_if_stopped()
            return None
        if retained:
            return None
        try:
            answer = self._decide(payload)
        except Exception as error:  # noqa: BLE001 - nothing a message does may end the loop
            _LOG.exception("could not handle %s", topic)
            answer = {"allowed": False, "reason": f"the job could not be handled: {type(error).__name__}", "sent": False}
        answer.setdefault("cell_source", self._cell_source)
        try:
            client.publish(RESULT_TOPIC, json.dumps(answer))
        except Exception:  # noqa: BLE001 - a broker that is gone must not end the loop either
            _LOG.exception("could not publish the answer")
        return answer

    def _hold_if_stopped(self) -> None:
        if not self.global_stop.blocks():
            self._held = False
            return
        # once per stop: a return to launch or a landing ordered during the stop is not overridden by a repeated announcement
        if self._hold is None or self._held:
            return
        self._held = True
        self.hold_thread = threading.Thread(target=self._send_hold, name="uav-global-stop-hold", daemon=True)
        self.hold_thread.start()

    def _send_hold(self) -> None:
        assert self._hold is not None
        try:
            result = self._hold()
        except Exception:  # noqa: BLE001 - reported, and tried again at the next announcement
            _LOG.exception("the global stop could not ask the vehicle to hold")
            self._held = False
            return
        if not getattr(result, "sent", False):
            _LOG.error("the vehicle did not take the hold of the global stop: %s", getattr(result, "reason", "no answer"))
            self._held = False

    def _decide(self, payload: bytes) -> dict[str, object]:
        if len(payload) > MAX_PAYLOAD_BYTES:
            return {"allowed": False, "reason": f"payload is larger than {MAX_PAYLOAD_BYTES} bytes", "sent": False}
        try:
            raw = json.loads(payload)
        except (ValueError, UnicodeDecodeError) as error:
            return {"allowed": False, "reason": f"malformed job payload: {error}", "sent": False}
        if not isinstance(raw, dict):
            return {"allowed": False, "reason": "malformed job payload: not an object", "sent": False}
        job_id = raw.get("job_id")
        if self.global_stop.blocks() and self._coordinator.moves_the_vehicle(raw):
            # refused before the coordinator sees it: the idempotency key stays free, so the same job can be sent again once the server announces READY
            refused: dict[str, object] = {"allowed": False, "reason": self.global_stop.reason(), "request": "none", "mode": "refused", "sent": False}
            if isinstance(job_id, str):
                refused["job_id"] = job_id
            return refused
        machine_state = self._machine_state()
        verdict = None
        if self._policy is not None:
            verdict = self._policy.review(raw, self._coordinator.request_for(raw), machine_state)
            if not verdict.accepted:
                # refused before the coordinator sees it: the idempotency key stays free, so the same job can be sent again with what was missing
                refused = {"allowed": False, "reason": verdict.reason, "request": verdict.request or "none", "mode": "refused", "sent": False}
                if isinstance(job_id, str):
                    refused["job_id"] = job_id
                return refused
            if verdict.machine_state is not None:
                machine_state = verdict.machine_state
        dispatch = self._coordinator.handle_message(raw, self._cell_state(), machine_state)
        if dispatch.accepted and self._policy is not None:
            dispatch = replace(dispatch, parameters=validated_parameters(raw, dispatch.request))
        answer: dict[str, object] = {"allowed": dispatch.accepted, "reason": dispatch.reason, "request": dispatch.request, "mode": dispatch.mode, "sent": False}
        if isinstance(job_id, str):
            answer["job_id"] = job_id
        if dispatch.accepted and self._policy is not None and verdict is not None:
            used = self._policy.use_confirmation(verdict)
            if used is not None:
                answer["allowed"] = False
                answer["reason"] = used
                return answer
        if dispatch.accepted and self._sender is not None:
            result = self._sender(dispatch)
            sent = bool(getattr(result, "sent", getattr(result, "ok", False)))
            answer["sent"] = sent
            answer["mode"] = "send"
            if not sent:
                answer["allowed"] = False
                answer["reason"] = str(getattr(result, "reason", "the vehicle did not take the request"))
        if dispatch.accepted and self._policy is not None and verdict is not None:
            self._policy.note_flight(verdict, sent=bool(answer["sent"]) or self._sender is None)
        return answer
