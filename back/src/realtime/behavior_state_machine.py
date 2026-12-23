"""Confidence-gated stabilization for CSI behavior predictions."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class BehaviorStateMachine:
    confidence_threshold: float
    consecutive_required: int = 3
    confirmed_state: str | None = None
    _candidate: str | None = None
    _candidate_count: int = 0

    def __post_init__(self) -> None:
        if not 0.0 <= self.confidence_threshold <= 1.0:
            raise ValueError("confidence threshold must be between 0 and 1")
        if self.consecutive_required < 1:
            raise ValueError("consecutive_required must be at least 1")

    def update(self, predicted_class: str, confidence: float) -> str | None:
        candidate = (
            predicted_class
            if confidence >= self.confidence_threshold
            else "UNKNOWN"
        )
        if candidate == self._candidate:
            self._candidate_count += 1
        else:
            self._candidate = candidate
            self._candidate_count = 1
        if self._candidate_count < self.consecutive_required:
            return None
        if candidate == self.confirmed_state:
            return None
        self.confirmed_state = candidate
        return candidate
