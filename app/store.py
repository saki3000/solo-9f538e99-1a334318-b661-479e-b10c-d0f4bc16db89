"""Optional on-disk persistence of transfer orders.

The cluster is the source of truth for the quotas themselves.  What the
console must not lose across a restart is the *decision record*: the order
id, the direction, the absolute targets and the step it reached.  Without
that record an operator who restarts the console mid-transfer would have
no way to resume the original order — and a resubmitted form could not be
recognised as a duplicate.

Set ``QUOTA_STATE_FILE`` to enable persistence.  Writes are atomic
(temp file + replace) and best effort: a persistence failure never blocks
a transfer, because the cluster state is authoritative either way.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .models import Order, OrderPhase


def order_to_dict(order: Order) -> dict:
    return {
        "order_id": order.order_id,
        "request_id": order.request_id,
        "direction": order.direction,
        "amount": order.amount,
        "source_target": order.source_target,
        "dest_target": order.dest_target,
        "phase": order.phase.value,
        "error": order.error,
        "error_step": order.error_step,
        "log": list(order.log),
        "created_at": order.created_at,
        "updated_at": order.updated_at,
        "completed_at": order.completed_at,
    }


def order_from_dict(data: dict) -> Order:
    return Order(
        order_id=data["order_id"],
        request_id=data.get("request_id", ""),
        direction=data["direction"],
        amount=int(data["amount"]),
        source_target=int(data["source_target"]),
        dest_target=int(data["dest_target"]),
        phase=OrderPhase(data["phase"]),
        error=data.get("error", ""),
        error_step=data.get("error_step", ""),
        log=list(data.get("log", [])),
        created_at=data.get("created_at", ""),
        updated_at=data.get("updated_at", ""),
        completed_at=data.get("completed_at"),
    )


class OrderStore:
    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)

    @classmethod
    def from_env(cls) -> "OrderStore | None":
        path = os.environ.get("QUOTA_STATE_FILE")
        return cls(path) if path else None

    def load(self) -> dict[str, Order]:
        try:
            raw = self.path.read_text()
        except FileNotFoundError:
            return {}
        except OSError:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        orders: dict[str, Order] = {}
        for item in data.get("orders", []):
            try:
                order = order_from_dict(item)
            except (KeyError, ValueError, TypeError):
                continue
            # An order marked busy was interrupted mid-request; it can never
            # still be busy in this new process.
            order.busy = False
            orders[order.order_id] = order
        return orders

    def save(self, orders: dict[str, Order]) -> None:
        payload = {"version": 1, "orders": [order_to_dict(o) for o in orders.values()]}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".orders-")
            with os.fdopen(fd, "w") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError:
            # Persistence is a convenience; the cluster remains authoritative.
            pass
