"""Strict 6-state machine: IDLE -> EXPLORING -> PROVING -> AWAITING_APPROVAL -> RE_PROVING -> DONE."""

from enum import Enum
from threading import RLock
from typing import Any
import uuid

from models import PatchProposal, ProofResult, Receipt, TestPlan, utc_now_iso


class EngineState(str, Enum):
    IDLE = "IDLE"
    EXPLORING = "EXPLORING"
    PROVING = "PROVING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    RE_PROVING = "RE_PROVING"
    DONE = "DONE"


ALLOWED_TRANSITIONS: dict[EngineState, frozenset[EngineState]] = {
    EngineState.IDLE: frozenset({EngineState.EXPLORING}),
    EngineState.EXPLORING: frozenset({EngineState.PROVING}),
    EngineState.PROVING: frozenset({EngineState.AWAITING_APPROVAL}),
    EngineState.AWAITING_APPROVAL: frozenset({EngineState.RE_PROVING}),
    EngineState.RE_PROVING: frozenset({EngineState.DONE}),
    EngineState.DONE: frozenset({EngineState.IDLE}),
}


class InvalidStateTransitionError(ValueError):
    """Raised when a state transition violates the locked 6-state sequence."""


class SentinelStateMachine:
    """Thread-safe 6-state machine with strict transition guards and run artifacts."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._state: EngineState = EngineState.IDLE
        self.run_id: str | None = None
        self.test_plan: TestPlan | None = None
        self.initial_proof: ProofResult | None = None
        self.patch_proposal: PatchProposal | None = None
        self.re_proof: ProofResult | None = None
        self.receipt: Receipt | None = None
        self.rejection_count: int = 0
        self.history: list[dict[str, str]] = []

    @property
    def state(self) -> EngineState:
        with self._lock:
            return self._state

    def can_transition(self, target: EngineState) -> bool:
        with self._lock:
            return target in ALLOWED_TRANSITIONS[self._state]

    def transition(self, target: EngineState) -> EngineState:
        with self._lock:
            allowed = ALLOWED_TRANSITIONS[self._state]
            if target not in allowed:
                raise InvalidStateTransitionError(
                    f"Illegal transition {self._state.value} -> {target.value}. "
                    f"Allowed from {self._state.value}: {[s.value for s in sorted(allowed, key=lambda x: x.value)]}"
                )
            previous = self._state
            self._state = target
            if previous == EngineState.IDLE and target == EngineState.EXPLORING:
                self.run_id = f"run-{uuid.uuid4().hex[:10]}"
                self.test_plan = None
                self.initial_proof = None
                self.patch_proposal = None
                self.re_proof = None
                self.receipt = None
                self.rejection_count = 0
            self.history.append(
                {
                    "from": previous.value,
                    "to": target.value,
                    "timestamp": utc_now_iso(),
                }
            )
            return self._state

    def reset(self) -> EngineState:
        """Explicit administrative reset back to IDLE."""
        with self._lock:
            previous = self._state
            self._state = EngineState.IDLE
            self.run_id = None
            self.test_plan = None
            self.initial_proof = None
            self.patch_proposal = None
            self.re_proof = None
            self.receipt = None
            self.rejection_count = 0
            self.history.append(
                {
                    "from": previous.value,
                    "to": EngineState.IDLE.value,
                    "timestamp": utc_now_iso(),
                }
            )
            return self._state

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "state": self._state.value,
                "run_id": self.run_id,
                "planner_source": self.test_plan.planner_source if self.test_plan else None,
                "rejection_count": self.rejection_count,
                "test_plan": self.test_plan.model_dump() if self.test_plan else None,
                "initial_proof": self.initial_proof.model_dump() if self.initial_proof else None,
                "patch_proposal": self.patch_proposal.model_dump() if self.patch_proposal else None,
                "re_proof": self.re_proof.model_dump() if self.re_proof else None,
                "receipt": self.receipt.model_dump() if self.receipt else None,
                "history": list(self.history),
            }


engine_state_machine = SentinelStateMachine()
