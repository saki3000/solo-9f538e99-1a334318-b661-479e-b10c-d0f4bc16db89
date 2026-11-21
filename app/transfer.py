"""Quota transfer orchestration.

Rules, in order:

1. A new order is accepted only when no unfinished order exists and both
   quotas are settled (``spec.hard.pods`` == ``status.hard.pods`` on each
   side).
2. The order stores absolute targets computed once at submission.  Every
   write is "set ``spec.hard.pods`` to the target", so retrying a step
   after a lost response can never apply the transfer twice.
3. The destination's set limit is raised only after the source's
   *effective* limit (``status.hard.pods``) has dropped to its target.
4. The order is complete only when both effective limits are at target.
5. A write error or a lost response is recorded on the order together with
   the step it happened in; 续办 re-reads the quotas and picks up exactly
   there — also after a console restart, because orders are persisted.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone

from .kube import KubeClient, KubeError
from .models import Order, OrderPhase, Quota, QuotaSide
from .store import OrderStore


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class TransferError(RuntimeError):
    pass


class TransferManager:
    """Owns the order table and the calls to the cluster.

    A single re-entrant lock guards the order dicts.  Network I/O happens
    outside the lock; ``busy`` explains a slow request to the templates.
    """

    def __init__(
        self,
        kube: KubeClient,
        sides: dict[str, QuotaSide],
        store: OrderStore | None = None,
    ):
        if set(sides) != {"a", "b"}:
            raise ValueError("sides 必须包含 'a' 与 'b' 两端")
        self.kube = kube
        self.sides = dict(sides)
        self.store = store
        self._orders: dict[str, Order] = store.load() if store else {}
        self._lock = threading.RLock()

    def _persist(self) -> None:
        """Save the order table.  Must be called with the lock held."""
        if self.store is not None:
            self.store.save(self._orders)

    # -- queries -----------------------------------------------------------
    def list_orders(self) -> list[Order]:
        with self._lock:
            return sorted(self._orders.values(), key=lambda o: o.created_at, reverse=True)

    def get(self, order_id: str) -> Order | None:
        with self._lock:
            return self._orders.get(order_id)

    def unfinished_order(self) -> Order | None:
        with self._lock:
            for order in self._orders.values():
                if order.unfinished:
                    return order
            return None

    def snapshots(self) -> dict[str, Quota]:
        """Live-read both quotas.  Raises KubeError when the cluster is down."""
        result: dict[str, Quota] = {}
        for key, side in self.sides.items():
            quota = self.kube.get_quota(side.namespace, side.name)
            if quota is None:
                raise KubeError(f"配额 {side.ref} 不存在，请先确认预置的 ResourceQuota")
            result[key] = quota
        return result

    def sides_of(self, order_or_direction) -> tuple[QuotaSide, QuotaSide]:
        direction = (
            order_or_direction.direction
            if isinstance(order_or_direction, Order)
            else order_or_direction
        )
        if direction == "a_to_b":
            return self.sides["a"], self.sides["b"]
        if direction == "b_to_a":
            return self.sides["b"], self.sides["a"]
        raise TransferError(f"未知的划转方向：{direction}")

    def direction_text(self, order: Order) -> str:
        source, dest = self.sides_of(order)
        return f"{source.display} → {dest.display}"

    def acceptance(self, snap: dict[str, Quota] | None = None) -> tuple[bool, str]:
        """Whether a new order can be accepted right now, and why not."""
        order = self.unfinished_order()
        if order is not None:
            return False, f"尚有未完成的划转单 {order.order_id}，办结或续办完成后才能接新单。"
        if snap is None:
            try:
                snap = self.snapshots()
            except KubeError as exc:
                return False, f"无法读取配额：{exc}"
        for key, side in self.sides.items():
            quota = snap[key]
            if not quota.settled:
                return False, (
                    f"{side.display} 的设定上限（{quota.spec_pods}）与生效上限"
                    f"（{quota.status_pods}）不一致，待两边各自一致后才接新单。"
                )
        return True, ""

    # -- order lifecycle ---------------------------------------------------
    def create(self, request_id: str, direction: str, amount: int) -> Order:
        """Accept a new order and immediately attempt the first step.

        ``request_id`` is the idempotency key rendered into the submit form:
        re-submitting the same form returns the original order instead of
        transferring twice.
        """
        if direction not in ("a_to_b", "b_to_a"):
            raise TransferError("未知的划转方向")
        if amount <= 0:
            raise TransferError("名额必须是正整数")
        request_id = request_id.strip() or uuid.uuid4().hex
        with self._lock:
            for order in self._orders.values():
                if order.request_id == request_id:
                    # 重复提交同一单：返回原单，不重复划转。
                    return order
            if self.unfinished_order() is not None:
                raise TransferError("尚有未完成的划转单，办结或续办完成后才能接新单。")
        snap = self.snapshots()
        source, dest = self.sides_of(direction)
        for key, side in self.sides.items():
            quota = snap[key]
            if not quota.settled:
                raise TransferError(
                    f"{side.display} 的设定上限（{quota.spec_pods}）与生效上限"
                    f"（{quota.status_pods}）不一致，待两边各自一致后才接新单。"
                )
            if quota.spec_pods is None:
                raise TransferError(
                    f"{side.display} 的 ResourceQuota 没有 pods 上限，"
                    "值班台只管理预置的 pods 上限。"
                )
        source_spec = snap[source.key].spec_pods
        dest_spec = snap[dest.key].spec_pods
        assert source_spec is not None and dest_spec is not None
        if amount > source_spec:
            raise TransferError(
                f"转出端设定上限最低为 0：{source.display} 当前设定上限为 "
                f"{source_spec}，最多可拨出 {source_spec}。"
            )
        order = Order(
            order_id=uuid.uuid4().hex[:12],
            request_id=request_id,
            direction=direction,
            amount=amount,
            source_target=source_spec - amount,
            dest_target=dest_spec + amount,
            created_at=_now(),
            updated_at=_now(),
        )
        order.log.append(
            f"{_now()} 已提交：从 {source.display} 拨出 {amount} 个 Pod 名额到 "
            f"{dest.display}（目标：转出 {order.source_target}，转入 {order.dest_target}）。"
        )
        with self._lock:
            if self.unfinished_order() is not None:
                raise TransferError("尚有未完成的划转单，办结或续办完成后才能接新单。")
            self._orders[order.order_id] = order
            self._persist()
        # The first write happens right away; a failure is recorded on the
        # order and can be resumed from the order page.
        self.advance(order.order_id)
        return order

    # -- the state machine -------------------------------------------------
    def advance(self, order_id: str) -> Order:
        """Do every step that is currently possible, then stop.

        Safe to call repeatedly ("续办"): each step re-reads the cluster and
        writes absolute targets, so a step that already landed is skipped
        instead of applied twice.
        """
        order = self._require(order_id)
        with self._lock:
            if order.busy:
                raise TransferError("本单正在处理中，请稍候")
            if not order.unfinished:
                return order
            order.busy = True
        try:
            self._work(order)
        finally:
            with self._lock:
                order.busy = False
                order.updated_at = _now()
                self._persist()
        return order

    def _work(self, order: Order) -> None:
        source, dest = self.sides_of(order)
        while order.unfinished:
            try:
                snap = self.snapshots()
            except KubeError as exc:
                self._fail(order, exc)
                return
            src, dst = snap[source.key], snap[dest.key]
            if order.phase is OrderPhase.LOWER_SOURCE:
                if src.spec_pods == order.source_target:
                    self._log(
                        order,
                        f"转出端 {source.ref} 设定上限已是 {order.source_target}"
                        "（此前写入已生效），无需重复写入。",
                    )
                    self._set_phase(order, OrderPhase.AWAIT_SOURCE)
                    continue
                try:
                    self.kube.set_quota_pods(
                        source.namespace, source.name, order.source_target
                    )
                except KubeError as exc:
                    self._fail(order, exc, step=OrderPhase.LOWER_SOURCE)
                    return
                self._log(
                    order,
                    f"转出端 {source.ref} 设定上限已降为 {order.source_target}。",
                )
                self._set_phase(order, OrderPhase.AWAIT_SOURCE)
            elif order.phase is OrderPhase.AWAIT_SOURCE:
                if src.status_pods is not None and src.status_pods <= order.source_target:
                    self._log(
                        order,
                        f"转出端生效上限已降到 {src.status_pods}，达到目标 "
                        f"{order.source_target}，开始提高转入端设定上限。",
                    )
                    self._set_phase(order, OrderPhase.RAISE_DEST)
                    continue
                return  # 等转出端生效上限降到目标
            elif order.phase is OrderPhase.RAISE_DEST:
                if dst.spec_pods == order.dest_target:
                    self._log(
                        order,
                        f"转入端 {dest.ref} 设定上限已是 {order.dest_target}"
                        "（此前写入已生效），无需重复写入。",
                    )
                    self._set_phase(order, OrderPhase.AWAIT_DEST)
                    continue
                try:
                    self.kube.set_quota_pods(dest.namespace, dest.name, order.dest_target)
                except KubeError as exc:
                    self._fail(order, exc, step=OrderPhase.RAISE_DEST)
                    return
                self._log(
                    order,
                    f"转入端 {dest.ref} 设定上限已提高为 {order.dest_target}。",
                )
                self._set_phase(order, OrderPhase.AWAIT_DEST)
            elif order.phase is OrderPhase.AWAIT_DEST:
                if (
                    dst.status_pods is not None
                    and dst.status_pods >= order.dest_target
                    and src.status_pods is not None
                    and src.status_pods <= order.source_target
                ):
                    self._complete(order)
                return  # 等两边生效上限都达到目标

    def observe(self, order_id: str) -> None:
        """Reflect cluster reality when a page is opened.

        Read-only with respect to the cluster: it never writes a quota.  The
        only transition it may make is marking the order complete once both
        effective limits are at target.
        """
        order = self.get(order_id)
        if order is None:
            return
        with self._lock:
            if order.busy:
                return
            order.busy = True
        try:
            snap = self.snapshots()
            source, dest = self.sides_of(order)
            src, dst = snap[source.key], snap[dest.key]
            if (
                order.unfinished
                and src.status_pods is not None
                and src.status_pods <= order.source_target
                and dst.status_pods is not None
                and dst.status_pods >= order.dest_target
            ):
                self._complete(order)
                with self._lock:
                    self._persist()
        except KubeError:
            pass  # 页面按已保存的状态展示
        finally:
            with self._lock:
                order.busy = False

    # -- helpers -----------------------------------------------------------
    def _require(self, order_id: str) -> Order:
        order = self.get(order_id)
        if order is None:
            raise TransferError(f"划转单 {order_id} 不存在")
        return order

    def _log(self, order: Order, text: str) -> None:
        with self._lock:
            order.log.append(f"{_now()} {text}")
            order.updated_at = _now()

    def _set_phase(self, order: Order, phase: OrderPhase) -> None:
        with self._lock:
            order.phase = phase
            order.error = ""
            order.error_step = ""
            order.updated_at = _now()

    def _fail(self, order: Order, exc: KubeError, step: OrderPhase | None = None) -> None:
        label = (step or order.phase).label
        with self._lock:
            order.error = str(exc)
            order.error_step = label
            order.log.append(f"{_now()} 「{label}」出错：{exc}。可按原单续办。")
            order.updated_at = _now()

    def _complete(self, order: Order) -> None:
        with self._lock:
            order.phase = OrderPhase.COMPLETE
            order.error = ""
            order.error_step = ""
            order.completed_at = _now()
            order.updated_at = _now()
            order.log.append(
                f"{_now()} 两边生效上限均已达到目标（转出 {order.source_target}，"
                f"转入 {order.dest_target}），划转完成。"
            )
