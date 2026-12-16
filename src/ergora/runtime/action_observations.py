"""Observe original actions through registered domain-owned native observers."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, Unpack


class FixedCheckJobIdentityError(ValueError):
    """The original native owner rejected the selected Job digest."""


@dataclass(frozen=True)
class FixedCheckStatus:
    operation_id: str
    job_sha256: str | None = None
    verify_pending: bool = False

    def __post_init__(self):
        if type(self.verify_pending) is not bool or (self.verify_pending and self.job_sha256 is None):
            raise ValueError('Pending fixed-check observation requires its exact original Job digest')
        if self.job_sha256 is not None and (not isinstance(self.job_sha256, str)
                or re.fullmatch('[a-f0-9]{64}', self.job_sha256) is None):
            raise ValueError('Candidate check job must be a SHA256 digest')


def require_identity(receipt, expected: dict, description: str) -> None:
    if not isinstance(receipt, dict) or any(receipt.get(key) != value for key, value in expected.items()):
        raise ValueError(f'{description} differs from the selected original action')


_OBSERVERS: dict[type, Callable] = {}


def register_observer(action_type: type, reader: Callable) -> None:
    """Register the domain-owned native observer for a concrete action type."""
    _OBSERVERS[action_type] = reader


class ObservationControls(TypedDict, total=False):
    deadline: float | None
    stop_requested: Callable[[], bool] | None
    supervised_cleanup: Callable[[dict], None] | None


def observe(action: FixedCheckStatus, project: dict, home: Path, **controls: Unpack[ObservationControls]) -> dict:
    """Read the original owner receipt under an already selected project registration.

    Unknown or unregistered action types fail closed before native invocation.
    Domain packages own and register their observers explicitly; the nominated
    reader retains its existing admission, clock and cleanup, and no operation
    renews execution authority.
    """
    allowed = ObservationControls.__required_keys__ | ObservationControls.__optional_keys__
    if not ObservationControls.__required_keys__ <= controls.keys() <= allowed:
        raise TypeError("Unknown original action observation control")
    reader = _OBSERVERS.get(type(action))
    if reader is None:
        raise ValueError('Unsupported original action observation')
    controls.setdefault("deadline", None)
    controls.setdefault("stop_requested", None)
    controls.setdefault("supervised_cleanup", None)
    return reader(action, project, home, **controls)
