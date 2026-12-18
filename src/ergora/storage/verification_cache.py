"""Transient, context-local reuse of verified facts within one reader invocation."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_current: ContextVar[dict[tuple, Any] | None] = ContextVar("verification_cache", default=None)


def current() -> dict[tuple, Any] | None:
    """Only immutable facts belong here. Resource owners close their own handles."""
    return _current.get()


@contextmanager
def scope(*, share: bool = False) -> Iterator[None]:
    """Start empty, allowing a nested reader to explicitly join its caller."""
    if share and current() is not None:
        yield
        return
    facts: dict[tuple, Any] = {}
    token = _current.set(facts)
    try:
        yield
    finally:
        facts.clear()
        _current.reset(token)
