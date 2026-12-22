"""Shared active-time and provider-token budget for observation and replay."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field


@dataclass
class ObserverBudget:
    """A single active-time and provider-token allowance shared by observation and both replays."""

    deadline: float
    tokens: int
    wall_cap: float | None = None
    deployment: dict = field(default_factory=dict)
    verified_deployments: dict = field(default_factory=dict)

    def pin_deployment(self, pins: dict) -> None:
        self.deployment = dict(pins)
        self.verified_deployments.clear()

    @classmethod
    def from_task(cls, wall_seconds, tokens, wall_share, cost_share):
        for share in (wall_share, cost_share):
            if type(share) not in (int, float) or not 0 < share <= 1:
                raise ValueError("Explicit wall and cost shares must be greater than zero and at most one")
        if type(tokens) is not int or tokens <= 0:
            raise ValueError("Original provider token cost is incomplete")
        if type(wall_seconds) not in (int, float) or not math.isfinite(wall_seconds) or wall_seconds <= 0:
            raise ValueError("Original task wall time is incomplete")
        cap = wall_seconds * wall_share
        budget = cls(time.monotonic() + cap, int(tokens * cost_share), cap)
        budget.remaining()
        return budget

    def remaining(self, *, require_tokens: bool = True) -> float:
        """An exact final spend permits offline validation and commit, never another invocation."""
        seconds = self.deadline - time.monotonic()
        if seconds <= 0 or self.tokens < (1 if require_tokens else 0):
            raise ValueError("Retrospective wall or cost cap exhausted")
        return min(seconds, self.wall_cap) if self.wall_cap is not None else seconds

    def reserve(self, tokens: int):
        self.remaining()
        if type(tokens) is not int or not 0 < tokens <= self.tokens:
            raise ValueError("Retrospective cost cap cannot fund the frozen replay leaf allowance")
        self.tokens -= tokens
        return ObserverBudget(self.deadline, tokens, self.wall_cap, self.deployment, self.verified_deployments)

    def invoke(self, send, request: dict) -> dict:
        # The trusted data-only transport owns metering and enforces the total request cap.
        deployment = self.deployment if request.get("operation") == "replay-leaf" else {}
        reply = send({**request, **deployment, "max_total_tokens": self.tokens, "timeout_seconds": self.remaining()})
        if deployment:
            if not isinstance(reply, dict) or any(reply.get(k) != v for k, v in deployment.items()):
                raise ValueError("Metered reply differs from the pinned model revision, reasoning mode or effort")
            self.verified_deployments[request["instance"]] = deployment
            reply = {k: v for k, v in reply.items() if k not in deployment}
        if not isinstance(reply, dict) or set(reply) != {"response", "tokens"} or type(reply["tokens"]) is not int:
            raise ValueError("Incomplete data-only service cost receipt")
        if not 0 < reply["tokens"] <= self.tokens or not isinstance(reply["response"], dict):
            raise ValueError("Invalid data-only service response or token cost")
        self.tokens -= reply["tokens"]
        if time.monotonic() >= self.deadline:
            raise ValueError("Retrospective wall or cost cap exhausted")
        return reply["response"]
