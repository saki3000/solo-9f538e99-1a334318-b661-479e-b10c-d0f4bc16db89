"""Manager-level tests against the in-process simulator."""

from __future__ import annotations

import pytest

from app.models import OrderPhase
from app.store import OrderStore
from app.transfer import TransferError, TransferManager

from conftest import SIDES, reconcile


def test_happy_path(manager, kube, sim):
    order = manager.create("req-1", "a_to_b", 5)

    # First step ran immediately: source set limit lowered, dest untouched.
    assert order.phase is OrderPhase.AWAIT_SOURCE
    assert kube.get_quota("batch-a", "pods-quota").spec_pods == 15
    assert kube.get_quota("batch-b", "pods-quota").spec_pods == 10

    # Still waiting for the source's effective limit: advancing is a no-op.
    manager.advance(order.order_id)
    assert order.phase is OrderPhase.AWAIT_SOURCE
    assert kube.get_quota("batch-b", "pods-quota").spec_pods == 10

    # Control plane reconciles the source; now the dest may be raised.
    reconcile(sim, "batch-a")
    manager.advance(order.order_id)
    assert order.phase is OrderPhase.AWAIT_DEST
    assert kube.get_quota("batch-b", "pods-quota").spec_pods == 15

    reconcile(sim, "batch-b")
    manager.advance(order.order_id)
    assert order.phase is OrderPhase.COMPLETE
    assert order.completed_at
    assert kube.get_quota("batch-a", "pods-quota").status_pods == 15
    assert kube.get_quota("batch-b", "pods-quota").status_pods == 15


def test_dest_not_raised_before_source_effective(manager, kube, sim):
    order = manager.create("req-1", "a_to_b", 5)
    # Source effective limit still at 20: dest must stay at 10 no matter
    # how often the operator pushes "推进".
    manager.advance(order.order_id)
    manager.advance(order.order_id)
    assert kube.get_quota("batch-b", "pods-quota").spec_pods == 10
    assert order.phase is OrderPhase.AWAIT_SOURCE


def test_reverse_direction(manager, kube, sim):
    order = manager.create("req-1", "b_to_a", 4)
    assert order.source_target == 6
    assert order.dest_target == 24
    assert kube.get_quota("batch-b", "pods-quota").spec_pods == 6
    assert kube.get_quota("batch-a", "pods-quota").spec_pods == 20


@pytest.mark.parametrize("amount", [0, -3])
def test_amount_must_be_positive(manager, amount):
    with pytest.raises(TransferError, match="正整数"):
        manager.create("req-1", "a_to_b", amount)


def test_amount_limited_by_source_floor_zero(manager):
    with pytest.raises(TransferError, match="最低为 0"):
        manager.create("req-1", "a_to_b", 21)
    # Exactly the current set limit is allowed: the floor is 0.
    order = manager.create("req-2", "a_to_b", 20)
    assert order.source_target == 0


def test_no_new_order_while_unfinished(manager):
    manager.create("req-1", "a_to_b", 5)
    with pytest.raises(TransferError, match="未完成"):
        manager.create("req-2", "a_to_b", 3)


def test_no_new_order_while_unsettled(manager, sim):
    sim.post("/api/sim/quotas/batch-a/pods-quota/spec", json={"pods": 18})
    with pytest.raises(TransferError, match="不一致"):
        manager.create("req-1", "a_to_b", 3)
    ok, reason = manager.acceptance()
    assert not ok
    assert "不一致" in reason


def test_same_request_id_transfers_once(manager, kube):
    first = manager.create("req-dup", "a_to_b", 5)
    second = manager.create("req-dup", "a_to_b", 5)
    assert first.order_id == second.order_id
    # The source set limit moved exactly once: 20 -> 15, not 20 -> 10.
    assert kube.get_quota("batch-a", "pods-quota").spec_pods == 15
    assert len(manager.list_orders()) == 1


def test_lost_response_marks_step_and_resumes(manager, kube, sim):
    sim.post("/api/sim/quota-writes/drop-next")
    order = manager.create("req-1", "a_to_b", 5)

    # The write actually landed (spec is 15) but the response was lost.
    assert order.phase is OrderPhase.LOWER_SOURCE
    assert order.error
    assert order.error_step == "降低转出端设定上限"
    assert kube.get_quota("batch-a", "pods-quota").spec_pods == 15

    # 续办: the landed write is recognised, not repeated; the order moves on.
    manager.advance(order.order_id)
    assert order.phase is OrderPhase.AWAIT_SOURCE
    assert order.error == ""
    assert kube.get_quota("batch-a", "pods-quota").spec_pods == 15

    # Lose the response on the dest raise as well.
    reconcile(sim, "batch-a")
    sim.post("/api/sim/quota-writes/drop-next")
    manager.advance(order.order_id)
    assert order.phase is OrderPhase.RAISE_DEST
    assert order.error_step == "提高转入端设定上限"
    assert kube.get_quota("batch-b", "pods-quota").spec_pods == 15

    manager.advance(order.order_id)
    assert order.phase is OrderPhase.AWAIT_DEST
    # The transfer was applied exactly once on both sides.
    assert kube.get_quota("batch-a", "pods-quota").spec_pods == 15
    assert kube.get_quota("batch-b", "pods-quota").spec_pods == 15


def test_restart_resume(kube, sim, tmp_path):
    store_path = tmp_path / "orders.json"
    manager1 = TransferManager(kube, SIDES, OrderStore(store_path))
    order = manager1.create("req-1", "a_to_b", 5)
    assert order.phase is OrderPhase.AWAIT_SOURCE

    # Console restarts: a new manager over the same state file.
    manager2 = TransferManager(kube, SIDES, OrderStore(store_path))
    restored = manager2.get(order.order_id)
    assert restored is not None
    assert restored.phase is OrderPhase.AWAIT_SOURCE
    assert restored.source_target == 15 and restored.dest_target == 15

    reconcile(sim, "batch-a")
    manager2.advance(order.order_id)
    reconcile(sim, "batch-b")
    manager2.advance(order.order_id)
    assert manager2.get(order.order_id).phase is OrderPhase.COMPLETE


def test_duplicate_submit_after_restart(kube, tmp_path):
    store_path = tmp_path / "orders.json"
    manager1 = TransferManager(kube, SIDES, OrderStore(store_path))
    first = manager1.create("req-dup", "a_to_b", 5)
    manager2 = TransferManager(kube, SIDES, OrderStore(store_path))
    second = manager2.create("req-dup", "a_to_b", 5)
    assert first.order_id == second.order_id
    assert kube.get_quota("batch-a", "pods-quota").spec_pods == 15


def test_completion_requires_both_effective(manager, kube, sim):
    order = manager.create("req-1", "a_to_b", 5)
    reconcile(sim, "batch-a")
    manager.advance(order.order_id)
    assert order.phase is OrderPhase.AWAIT_DEST

    # Dest set limit raised but not yet effective: not complete.
    manager.observe(order.order_id)
    assert order.phase is OrderPhase.AWAIT_DEST

    reconcile(sim, "batch-b")
    manager.observe(order.order_id)  # read-only page open completes the order
    assert order.phase is OrderPhase.COMPLETE
