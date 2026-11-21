"""Domain model for pod-quota transfer orders.

The console owns exactly two numbers in the cluster: ``spec.hard.pods`` of
the two pre-registered ResourceQuotas.  Everything else — the effective
limits in ``status.hard.pods`` and the usage in ``status.used.pods`` — is
read from the cluster and never written by the console.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class OrderPhase(str, Enum):
    """The ordered steps of a transfer.

    Writes happen in ``LOWER_SOURCE`` and ``RAISE_DEST``; the ``AWAIT_*``
    phases re-read the cluster until the effective limit catches up with
    the set limit.
    """

    LOWER_SOURCE = "lower_source"
    AWAIT_SOURCE = "await_source"
    RAISE_DEST = "raise_dest"
    AWAIT_DEST = "await_dest"
    COMPLETE = "complete"

    @property
    def label(self) -> str:
        return {
            OrderPhase.LOWER_SOURCE: "降低转出端设定上限",
            OrderPhase.AWAIT_SOURCE: "等待转出端生效上限下降",
            OrderPhase.RAISE_DEST: "提高转入端设定上限",
            OrderPhase.AWAIT_DEST: "等待转入端生效上限上升",
            OrderPhase.COMPLETE: "完成",
        }[self]


ORDER_STEPS: list[OrderPhase] = [
    OrderPhase.LOWER_SOURCE,
    OrderPhase.AWAIT_SOURCE,
    OrderPhase.RAISE_DEST,
    OrderPhase.AWAIT_DEST,
    OrderPhase.COMPLETE,
]


@dataclass(frozen=True)
class QuotaSide:
    """One of the two pre-registered ResourceQuotas the console may touch."""

    key: str  # "a" | "b"
    label: str
    namespace: str
    name: str

    @property
    def ref(self) -> str:
        return f"{self.namespace}/{self.name}"

    @property
    def display(self) -> str:
        return f"{self.label}（{self.ref}）"


@dataclass
class Quota:
    """Live view of one ResourceQuota's pods limit."""

    namespace: str
    name: str
    spec_pods: int | None  # 设定上限 spec.hard.pods
    status_pods: int | None  # 生效上限 status.hard.pods
    used_pods: int = 0  # 已用 status.used.pods

    @property
    def settled(self) -> bool:
        """Set limit and effective limit agree."""
        return self.spec_pods is not None and self.spec_pods == self.status_pods


@dataclass
class Order:
    """One quota transfer.

    ``source_target`` / ``dest_target`` are absolute values fixed at
    submission.  Every write the console makes is "set spec.hard.pods to
    the target", which is what makes a retry after a lost response safe:
    the same write twice changes nothing the second time.
    """

    order_id: str
    request_id: str  # idempotency key from the submit form
    direction: str  # "a_to_b" | "b_to_a"
    amount: int
    source_target: int
    dest_target: int
    phase: OrderPhase = OrderPhase.LOWER_SOURCE
    error: str = ""
    error_step: str = ""
    log: list[str] = field(default_factory=list)
    busy: bool = False
    created_at: str = ""
    updated_at: str = ""
    completed_at: str | None = None

    @property
    def unfinished(self) -> bool:
        return self.phase is not OrderPhase.COMPLETE

    @property
    def step_index(self) -> int:
        return ORDER_STEPS.index(self.phase)
