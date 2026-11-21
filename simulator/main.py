"""A small, stateful Kubernetes API look-alike for rehearsing quota transfers.

It is not a Kubernetes distribution.  It implements only the handful of
endpoints the transfer console uses, but it implements their *semantics*
faithfully where the exercise depends on them:

* ``GET`` / ``PATCH /api/v1/namespaces/{ns}/resourcequotas/{name}`` — the
  console reads the quota and sets ``spec.hard.pods`` (设定上限) with a
  merge patch.
* The control-plane half of a ResourceQuota: ``status.hard.pods`` (生效上限)
  does **not** move when spec is written.  It advances only when the
  rehearsal console reconciles that quota — each quota separately, on
  demand.
* ``POST /api/v1/namespaces/{ns}/pods`` — pod creation is admitted against
  the *effective* limit (``status.hard.pods``), exactly like the real
  admission plugin.  Lowering a quota never deletes existing pods, so usage
  may exceed the limit.
* A one-shot lost response: the next quota PATCH saves the new value but
  answers with a 500, so the caller cannot tell whether the write landed.

The ``/api/sim`` endpoints and the page at ``/`` let an operator reconcile a
quota, arm the lost response, create or delete pods, and reset the scene.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

SEED_QUOTAS = {
    ("batch-a", "pods-quota"): (20, 20),
    ("batch-b", "pods-quota"): (10, 10),
}
SEED_PODS = {"batch-a": 6, "batch-b": 3}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_uid() -> str:
    return uuid.uuid4().hex


@dataclass
class SimQuota:
    namespace: str
    name: str
    spec_pods: int  # 设定上限 spec.hard.pods
    status_pods: int  # 生效上限 status.hard.pods
    uid: str = field(default_factory=_new_uid)
    resource_version: int = 1

    @property
    def key(self) -> tuple[str, str]:
        return (self.namespace, self.name)


@dataclass
class SimPod:
    namespace: str
    name: str
    uid: str = field(default_factory=_new_uid)
    phase: str = "Running"
    resource_version: int = 1

    @property
    def key(self) -> tuple[str, str]:
        return (self.namespace, self.name)


class ClusterState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.quotas: dict[tuple[str, str], SimQuota] = {}
        self.pods: dict[tuple[str, str], SimPod] = {}
        self.drop_next_quota_write = False
        self.events: list[dict[str, Any]] = []
        self.reset()

    # -- seed --------------------------------------------------------------
    def reset(self) -> None:
        with self.lock:
            self.quotas = {
                (ns, name): SimQuota(
                    namespace=ns, name=name, spec_pods=spec, status_pods=status
                )
                for (ns, name), (spec, status) in SEED_QUOTAS.items()
            }
            self.pods = {}
            for namespace, count in SEED_PODS.items():
                for index in range(count):
                    pod = SimPod(namespace=namespace, name=f"worker-{index}")
                    self.pods[pod.key] = pod
            self.drop_next_quota_write = False
            self.events = []
            self._event("reset", "演练环境已恢复到初始状态")

    def _event(self, kind: str, message: str, **extra: Any) -> None:
        self.events.insert(0, {"at": _now_iso(), "kind": kind, "message": message, **extra})
        del self.events[200:]

    # -- serialisation -----------------------------------------------------
    def used_pods(self, namespace: str) -> int:
        return sum(1 for pod in self.pods.values() if pod.namespace == namespace)

    def quota_json(self, quota: SimQuota) -> dict[str, Any]:
        return {
            "apiVersion": "v1",
            "kind": "ResourceQuota",
            "metadata": {
                "name": quota.name,
                "namespace": quota.namespace,
                "uid": quota.uid,
                "resourceVersion": str(quota.resource_version),
                "creationTimestamp": "2026-01-01T00:00:00Z",
            },
            "spec": {"hard": {"pods": str(quota.spec_pods)}},
            "status": {
                "hard": {"pods": str(quota.status_pods)},
                "used": {"pods": str(self.used_pods(quota.namespace))},
            },
        }

    def pod_json(self, pod: SimPod) -> dict[str, Any]:
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": pod.name,
                "namespace": pod.namespace,
                "uid": pod.uid,
                "resourceVersion": str(pod.resource_version),
                "creationTimestamp": "2026-01-01T00:00:00Z",
            },
            "spec": {"containers": [{"name": "app", "image": "registry.local/app:1.0"}]},
            "status": {"phase": pod.phase},
        }


STATE = ClusterState()
app = FastAPI(title="quota transfer rehearsal simulator", docs_url=None, redoc_url=None)


# -- helpers ---------------------------------------------------------------
def status_response(code: int, reason: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=code,
        content={
            "apiVersion": "v1",
            "kind": "Status",
            "status": "Failure" if code >= 400 else "Success",
            "message": message,
            "reason": reason,
            "code": code,
        },
        media_type="application/json",
    )


# -- Kubernetes API surface: ResourceQuota -------------------------------------
@app.get("/api/v1/namespaces/{namespace}/resourcequotas")
def list_quotas(namespace: str) -> dict[str, Any]:
    with STATE.lock:
        items = [
            STATE.quota_json(quota)
            for quota in STATE.quotas.values()
            if quota.namespace == namespace
        ]
    return {
        "apiVersion": "v1",
        "kind": "ResourceQuotaList",
        "metadata": {"resourceVersion": "1"},
        "items": items,
    }


@app.get("/api/v1/namespaces/{namespace}/resourcequotas/{name}")
def read_quota(namespace: str, name: str) -> Response:
    with STATE.lock:
        quota = STATE.quotas.get((namespace, name))
        if quota is None:
            return status_response(
                404, "NotFound", f'resourcequotas "{name}" not found in namespace "{namespace}"'
            )
        return JSONResponse(STATE.quota_json(quota))


@app.patch("/api/v1/namespaces/{namespace}/resourcequotas/{name}")
async def patch_quota(namespace: str, name: str, request: Request) -> Response:
    """Merge-patch the quota.  Only ``spec.hard.pods`` is writable here.

    The effective limit in ``status.hard.pods`` is the control plane's job
    and never moves in this handler; use the rehearsal console to reconcile.
    When the one-shot lost response is armed, the new value is saved but the
    answer is a 500 — the caller cannot tell the write landed.
    """
    body = await request.json()
    with STATE.lock:
        quota = STATE.quotas.get((namespace, name))
        if quota is None:
            return status_response(
                404, "NotFound", f'resourcequotas "{name}" not found in namespace "{namespace}"'
            )
        hard = (body.get("spec") or {}).get("hard") or {}
        if "pods" in hard:
            try:
                value = int(str(hard["pods"]))
            except (TypeError, ValueError):
                return status_response(400, "BadRequest", "pods 上限必须是整数")
            if value < 0:
                return status_response(422, "Invalid", "pods 上限不能为负")
            quota.spec_pods = value
            quota.resource_version += 1
            STATE._event(
                "quota-spec",
                f"配额 {namespace}/{name} 设定上限写为 {value}"
                f"（生效上限仍为 {quota.status_pods}，待推进生效）",
            )
        if STATE.drop_next_quota_write:
            STATE.drop_next_quota_write = False
            STATE._event(
                "quota-lost",
                f"配额 {namespace}/{name} 的更新已保存，但应答被丢弃（调用方看到 500）",
            )
            return status_response(
                500, "InternalError", "quota update saved but the response was lost (rehearsal)"
            )
        return JSONResponse(STATE.quota_json(quota))


# -- Kubernetes API surface: Pods ----------------------------------------------
@app.get("/api/v1/namespaces/{namespace}/pods")
def list_pods(namespace: str) -> dict[str, Any]:
    with STATE.lock:
        items = [
            STATE.pod_json(pod) for pod in STATE.pods.values() if pod.namespace == namespace
        ]
    return {
        "apiVersion": "v1",
        "kind": "PodList",
        "metadata": {"resourceVersion": "1"},
        "items": items,
    }


@app.post("/api/v1/namespaces/{namespace}/pods")
async def create_pod(namespace: str, request: Request) -> Response:
    """Create a pod, admitted against the *effective* limit of the namespace.

    Lowering a quota below the current usage never deletes pods; it only
    blocks new ones until usage drops below the effective limit again.
    """
    body = await request.json()
    metadata = body.get("metadata") or {}
    name = str(metadata.get("name") or body.get("name") or "")
    if not name:
        return status_response(422, "Invalid", "需要 metadata.name")
    with STATE.lock:
        if (namespace, name) in STATE.pods:
            return status_response(409, "AlreadyExists", f'pods "{name}" already exists')
        used = STATE.used_pods(namespace)
        for quota in STATE.quotas.values():
            if quota.namespace != namespace:
                continue
            if used + 1 > quota.status_pods:
                STATE._event(
                    "pod-denied",
                    f"Pod {namespace}/{name} 超出 {quota.name} 的生效上限 "
                    f"{quota.status_pods}（当前已用 {used}），被拒绝",
                )
                return status_response(
                    403,
                    "Forbidden",
                    f'pods "{name}" is forbidden: exceeded quota: {quota.name}, '
                    f"requested: pods=1, used: pods={used}, limited: pods={quota.status_pods}",
                )
        pod = SimPod(namespace=namespace, name=name)
        STATE.pods[pod.key] = pod
        STATE._event(
            "pod-create",
            f"Pod {namespace}/{name} 已创建（{namespace} 用量 {used + 1}）",
        )
        return JSONResponse(STATE.pod_json(pod), status_code=201)


@app.delete("/api/v1/namespaces/{namespace}/pods/{name}")
def delete_pod(namespace: str, name: str) -> Response:
    with STATE.lock:
        pod = STATE.pods.pop((namespace, name), None)
        if pod is None:
            return status_response(
                404, "NotFound", f'pods "{name}" not found in namespace "{namespace}"'
            )
        STATE._event(
            "pod-delete",
            f"Pod {namespace}/{name} 已删除（{namespace} 用量 {STATE.used_pods(namespace)}）",
        )
        return JSONResponse(STATE.pod_json(pod))


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


# -- rehearsal controls --------------------------------------------------------
@app.get("/api/sim/state")
def sim_state() -> dict[str, Any]:
    with STATE.lock:
        return {
            "quotas": [
                {
                    "namespace": quota.namespace,
                    "name": quota.name,
                    "spec_pods": quota.spec_pods,
                    "status_pods": quota.status_pods,
                    "used_pods": STATE.used_pods(quota.namespace),
                    "settled": quota.spec_pods == quota.status_pods,
                }
                for quota in sorted(STATE.quotas.values(), key=lambda q: q.key)
            ],
            "pods": [
                {"namespace": pod.namespace, "name": pod.name, "uid": pod.uid}
                for pod in sorted(STATE.pods.values(), key=lambda p: p.key)
            ],
            "drop_next_quota_write": STATE.drop_next_quota_write,
            "events": STATE.events[:40],
        }


@app.post("/api/sim/quotas/{namespace}/{name}/reconcile")
def reconcile_quota(namespace: str, name: str) -> Response:
    """Advance the effective limit to the set limit — the control-plane half."""
    with STATE.lock:
        quota = STATE.quotas.get((namespace, name))
        if quota is None:
            return status_response(404, "NotFound", f'resourcequotas "{name}" not found')
        quota.status_pods = quota.spec_pods
        quota.resource_version += 1
        STATE._event(
            "quota-reconcile",
            f"配额 {namespace}/{name} 生效上限已推进为 {quota.status_pods}",
        )
        return JSONResponse(STATE.quota_json(quota))


@app.post("/api/sim/quotas/{namespace}/{name}/spec")
async def set_quota_spec(namespace: str, name: str, request: Request) -> Response:
    """Set the spec directly, to prepare a rehearsal scene (e.g. unsettled)."""
    body = await request.json()
    with STATE.lock:
        quota = STATE.quotas.get((namespace, name))
        if quota is None:
            return status_response(404, "NotFound", f'resourcequotas "{name}" not found')
        try:
            value = int(str(body.get("pods")))
        except (TypeError, ValueError):
            return status_response(400, "BadRequest", "pods 上限必须是整数")
        if value < 0:
            return status_response(422, "Invalid", "pods 上限不能为负")
        quota.spec_pods = value
        quota.resource_version += 1
        STATE._event(
            "quota-spec",
            f"（演练准备）配额 {namespace}/{name} 设定上限直接写为 {value}",
        )
        return JSONResponse(STATE.quota_json(quota))


@app.post("/api/sim/quota-writes/drop-next")
def drop_next_quota_write() -> dict[str, Any]:
    """Arm a one-shot lost response: the next quota PATCH saves but answers 500."""
    with STATE.lock:
        STATE.drop_next_quota_write = True
        STATE._event("quota-lost-armed", "已布设：下一次配额更新将保存后丢应答")
        return {"armed": True}


@app.post("/api/sim/reset")
def reset_cluster() -> dict[str, str]:
    STATE.reset()
    return {"status": "reset"}


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "sim.html", {"request": request})


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8080)
