# =============================================================================
# HYDRA-UMC-BRIDGE-UAV - UAV flight-request coordinator
# Copyright (C) 2026 JuanenRac (Electro Hobby 3D) <electrohobby3d@gmail.com>
# GPL-3.0-or-later - see LICENSE
# =============================================================================
"""Map a correlated cell job onto a named high-level flight request.

This module deliberately never computes flight control, stabilization or a
real trajectory - it validates and forwards a small, named vocabulary of
flight requests, mirroring what a real flight controller (Pixhawk/PX4 over
MAVLink, or a DJI OSDK-class SDK) already exposes at its own high level.
Real-time stabilization, and the actual RTL/Hover failsafe execution, stay
the flight controller's own independent authority - see heartbeat.py for
this bridge's own, separate link-loss signal, which is a coordination-layer
concern, not a replacement for it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

from hydra_umc_sdk.bridge_contract import BridgeJob, CellState, JobPhase, MachineState
from hydra_umc_sdk.job_intake import IdempotencyStore, JobIntake
from hydra_umc_sdk.signed_commands import CommandVerifier
from hydra_umc_sdk.phase_coordinator import PhaseCoordinator

IN_DOUBT_CONSULT_ENVIRONMENT = "HYDRA_UMC_UAV_IN_DOUBT_CONSULT"
# what is stored for a job whose first attempt left no answer and that was answered with a reading of the vehicle
IN_DOUBT_PREFIX = "in doubt: none: "


@dataclass(frozen=True)
class UavDispatch:
    accepted: bool
    request: str
    reason: str
    mode: str = "plan-only"
    # the numbers the flight policy validated; the sender uses these and not its own defaults
    parameters: tuple[tuple[str, float], ...] = ()


@dataclass(frozen=True)
class UavRequestPlan:
    """Static evidence of the real flight-request vocabulary."""

    schema_version: str
    mode: str
    requests: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {"schema_version": self.schema_version, "mode": self.mode, "requests": list(self.requests)}


class UavCoordinator:
    """Gate jobs before a future MAVLink/OSDK transport adapter reaches a real UAV."""

    # This constant is named ARM, not PRE_FLIGHT_CHECK: the real
    # MAVLink command it maps to (mavlink_transport.py's own
    # MAV_CMD_COMPONENT_ARM_DISARM, param1=1) genuinely arms the vehicle -
    # real flight stacks (PX4/ArduPilot) run their own pre-arm check suite
    # AS PART OF processing an arm request, and there is no separate,
    # real, standard MAVLink command in the common message set that runs
    # those checks WITHOUT arming. A name like "PRE_FLIGHT_CHECK" would make a
    # real arm command sound like an inert, read-only query, so it is
    # named for what it actually does. mavlink_transport.py's own
    # send() also requires an explicit confirm_arm=True to actually
    # send it - "specific authorization for arming", not a bare gate
    # decision alone.
    ARM = "ARM"
    TAKEOFF = "TAKEOFF"
    GOTO_WAYPOINT = "GOTO_WAYPOINT"
    HOVER_AND_CAPTURE = "HOVER_AND_CAPTURE"
    RETURN_TO_LAUNCH = "RETURN_TO_LAUNCH"
    # Real, separate MAVLink command (MAV_CMD_NAV_LAND, distinct from
    # MAV_CMD_NAV_RETURN_TO_LAUNCH - see mavlink.io/en/messages/common.html)
    # this coordinator never modeled at all before: land in place, rather
    # than fly back to the launch point first. A real, genuine operational
    # gap RTL alone can't cover - low battery over unlandable terrain
    # between here and home, or a lost RTL path, both call for landing
    # NOW rather than attempting the flight home. Not wired into any
    # JobPhase (an operator/failsafe policy decision about WHICH descent
    # is safe belongs outside this coordinator's own phase-driven flow,
    # same reasoning as heartbeat.py's own separate, standalone signal) -
    # exposed as its own real, explicit request instead.
    LAND = "LAND"
    # Disarm on the ground (MAV_CMD_COMPONENT_ARM_DISARM, param1=0, not forced:
    # the autopilot itself refuses it in flight). Like LAND it is standalone,
    # outside the JobPhase flow: ARM followed by a refused TAKEOFF must not
    # leave the propellers armed on the ground.
    DISARM = "DISARM"

    # The requests that bring the vehicle to a safe state. Nothing - not a
    # cell that is not READY, not a machine that is not IDLE - may stop them
    # from being dispatched or sent: the simulated vehicle and the MAVLink
    # transport both read this one set.
    SAFE_STATE_REQUESTS = frozenset({RETURN_TO_LAUNCH, LAND, DISARM})

    # ABORT maps to the real, standard UAV failsafe action name
    # (RTL/"Return to Launch") - the same action a link-loss failsafe
    # would trigger, matching the pasted architecture note this project
    # started from: "if it loses connection for more than N seconds, RTL
    # or autonomous hover".
    _phase_requests = {
        JobPhase.PREPARE: ARM,
        JobPhase.LOAD: TAKEOFF,
        JobPhase.PROCESS: GOTO_WAYPOINT,
        JobPhase.UNLOAD: HOVER_AND_CAPTURE,
        JobPhase.COMPLETE: RETURN_TO_LAUNCH,
        JobPhase.ABORT: RETURN_TO_LAUNCH,
    }

    def __init__(self, store: IdempotencyStore | None = None, *, in_doubt_consult: bool | None = None) -> None:
        # what arrives as a message (handle_message) goes through the shared intake: retained and malformed messages stop there and a repeated idempotency key is not run twice.
        # Without a file-backed store the keys live in memory and are lost at a restart; pass an IdempotencyStore(path) to keep them.
        self._store = store if store is not None else IdempotencyStore()
        # a repeated key whose first attempt left no answer is refused, or (HYDRA_UMC_UAV_IN_DOUBT_CONSULT=1, off by default) answered with what the vehicle reports now; it is never run again
        consult = in_doubt_consult if in_doubt_consult is not None else os.environ.get(IN_DOUBT_CONSULT_ENVIRONMENT, "").strip() == "1"
        self._observed_now: MachineState | None = None
        self._intake = JobIntake(self._store, CommandVerifier.from_environment("UAV"), in_doubt_policy="consult" if consult else "refuse", status_query=self._report_for_job_in_doubt)
        # the table of phases, the gate and the requests that are always forwarded are the shared coordinator of the SDK
        self._phases = PhaseCoordinator(self._phase_requests, safe_actions=self.SAFE_STATE_REQUESTS, extra_actions=(self.LAND, self.DISARM))

    def request_plan(self) -> UavRequestPlan:
        """Return the static flight-request vocabulary without opening any real transport."""

        return UavRequestPlan("1.1", "plan-only", self._phases.vocabulary())

    def dispatch(self, job: BridgeJob, cell_state: CellState, observed_machine_state: MachineState | None = None) -> UavDispatch:
        request = self._phases.action_for(job.phase)
        if request is None:
            return UavDispatch(False, "none", "job phase has no mapped flight request")
        # `observed_machine_state` is what the autopilot reported about the vehicle; the claim written in the job is not a reading, so without it the SDK gate refuses every flight phase (fail-closed). Coming home (SAFE_STATE_REQUESTS) is forwarded regardless: the gate is for starting work, never for coming back
        decision = self._phases.decide(job, cell_state, observed_machine_state)
        return UavDispatch(decision.accepted, request, decision.reason)

    def handle_message(self, payload: Mapping[str, object], cell_state: CellState, observed_machine_state: MachineState | None = None, *, retained: bool = False) -> UavDispatch:
        """The entry point for a job that arrived as a message: retained and malformed ones are refused, a repeat of an idempotency key is not run a second time.

        A request that only brings the vehicle to a safe state (return to launch, land, disarm) is the exception: it is forwarded again, because repeating it is
        harmless and a first attempt that died half way must not leave the vehicle without it. The answer given for a key is stored with it.
        """

        intake = self._intake.accept(payload, retained=retained, topic="hydra/bridges/uav/cmd/job")
        if intake.job is None:
            return UavDispatch(False, "none", intake.reason)
        job = intake.job
        if not intake.accepted:
            request = self._phases.action_for(job.phase)
            if request in self.SAFE_STATE_REQUESTS:
                return self.dispatch(job, cell_state, observed_machine_state)
            if intake.in_doubt:
                self._observed_now = observed_machine_state
                try:
                    answer = self._intake.resolve_in_doubt(job)
                finally:
                    self._observed_now = None
                if answer is not None:
                    return UavDispatch(False, "none", answer.removeprefix(IN_DOUBT_PREFIX))
            else:
                stored = self._intake.recall(job.idempotency_key)
                if stored is not None and stored.startswith(IN_DOUBT_PREFIX):
                    return UavDispatch(False, "none", stored.removeprefix(IN_DOUBT_PREFIX))
            return UavDispatch(False, "none", intake.reason)
        result = self.dispatch(job, cell_state, observed_machine_state)
        self._intake_remember(job.idempotency_key, result)
        return result

    def _report_for_job_in_doubt(self, job: BridgeJob) -> str | None:
        """What the vehicle says now about a job whose first attempt left no answer (the `status_query` of the shared intake).

        It is a reading, not a decision: the job is not evaluated and nothing is sent. The reading is the state the autopilot reported with the repeat; without one there is no answer and the repeat stays refused.
        """

        state = self._observed_now
        if state is None:
            return None
        return f"{IN_DOUBT_PREFIX}the first attempt of this job left no answer; the vehicle now reports {state.value} and the job is not run again"

    def _intake_remember(self, key: str, result: UavDispatch) -> None:
        # the intake's own remember: a locked or broken key file is logged and never takes back a request already decided
        self._intake.remember(key, f"{'accepted' if result.accepted else 'refused'}: {result.request}: {result.reason}")

    def moves_the_vehicle(self, payload: Mapping[str, object]) -> bool:
        """True when the job in `payload` asks for anything but a safe-state request (return to launch, land, disarm).

        Used to refuse work while the global stop of the server is active. A phase that cannot be read counts as moving, so the doubt is never resolved in favour of flying.
        """

        phase = payload.get("phase")
        if not isinstance(phase, str):
            return True
        try:
            request = self._phases.action_for(JobPhase(phase.strip().upper()))
        except ValueError:
            return True
        return request is not None and request not in self.SAFE_STATE_REQUESTS

    def request_for(self, payload: Mapping[str, object]) -> str | None:
        """The name of the flight request a job in `payload` maps onto (None when the phase cannot be read or has none)."""

        phase = payload.get("phase")
        if not isinstance(phase, str):
            return None
        try:
            return self._phases.action_for(JobPhase(phase.strip().upper()))
        except ValueError:
            return None

    def emergency_land_request(self) -> UavDispatch:
        """Real, standalone LAND request - see the LAND constant's own
        comment for why this is deliberately outside the JobPhase-driven
        dispatch() flow above. Always allowed: the same "an operator must
        always be able to request a controlled descent" reasoning
        evaluate_job() already applies to ABORT/RTL, applied here to the
        one real MAVLink command this coordinator never exposed at all."""

        decision = self._phases.always_forwarded(self.LAND, "emergency land requested")
        return UavDispatch(decision.accepted, self.LAND, decision.reason)

    def disarm_request(self) -> UavDispatch:
        """Real, standalone DISARM request (not forced; only effective on the
        ground). Always allowed: it only ever takes the vehicle to the safe state."""

        decision = self._phases.always_forwarded(self.DISARM, "disarm requested")
        return UavDispatch(decision.accepted, self.DISARM, decision.reason)
