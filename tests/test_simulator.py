"""Simulator semantics: admission follows the effective limit, and lowering
a quota never deletes pods."""

from __future__ import annotations


def create_pod(sim, namespace: str, name: str):
    return sim.post(f"/api/v1/namespaces/{namespace}/pods", json={"metadata": {"name": name}})


def quota(sim, namespace: str, name: str = "pods-quota"):
    response = sim.get(f"/api/v1/namespaces/{namespace}/resourcequotas/{name}")
    assert response.status_code == 200
    return response.json()


def test_new_pods_admitted_by_effective_limit(sim):
    # batch-b: effective limit 10, seeded with 3 pods -> 7 more fit.
    for index in range(7):
        response = create_pod(sim, "batch-b", f"extra-{index}")
        assert response.status_code == 201, response.text
    response = create_pod(sim, "batch-b", "one-too-many")
    assert response.status_code == 403
    assert "exceeded quota" in response.json()["message"]


def test_raised_spec_does_not_admit_until_effective(sim):
    # Operator raises the set limit; admission still follows the effective one.
    sim.post("/api/sim/quotas/batch-b/pods-quota/spec", json={"pods": 12})
    for index in range(7):
        assert create_pod(sim, "batch-b", f"extra-{index}").status_code == 201
    assert create_pod(sim, "batch-b", "still-too-many").status_code == 403

    sim.post("/api/sim/quotas/batch-b/pods-quota/reconcile")
    assert create_pod(sim, "batch-b", "now-it-fits").status_code == 201
    assert create_pod(sim, "batch-b", "and-another").status_code == 201
    assert create_pod(sim, "batch-b", "no-more").status_code == 403


def test_lowering_quota_keeps_existing_pods(sim):
    before = sim.get("/api/v1/namespaces/batch-a/pods").json()["items"]
    assert len(before) == 6

    sim.post("/api/sim/quotas/batch-a/pods-quota/spec", json={"pods": 2})
    sim.post("/api/sim/quotas/batch-a/pods-quota/reconcile")

    body = quota(sim, "batch-a")
    assert body["status"]["hard"]["pods"] == "2"
    assert body["status"]["used"]["pods"] == "6"  # 降额不删除已有 Pod
    after = sim.get("/api/v1/namespaces/batch-a/pods").json()["items"]
    assert len(after) == 6

    # Usage is above the effective limit: new pods are refused until some leave.
    assert create_pod(sim, "batch-a", "blocked").status_code == 403
    sim.delete("/api/v1/namespaces/batch-a/pods/worker-0")
    sim.delete("/api/v1/namespaces/batch-a/pods/worker-1")
    sim.delete("/api/v1/namespaces/batch-a/pods/worker-2")
    sim.delete("/api/v1/namespaces/batch-a/pods/worker-3")
    sim.delete("/api/v1/namespaces/batch-a/pods/worker-4")
    assert create_pod(sim, "batch-a", "fits-again").status_code == 201


def test_lost_response_saves_but_answers_500(sim, kube):
    sim.post("/api/sim/quota-writes/drop-next")
    response = sim.patch(
        "/api/v1/namespaces/batch-a/resourcequotas/pods-quota",
        json={"spec": {"hard": {"pods": "7"}}},
    )
    assert response.status_code == 500
    # ... but the value was saved.
    assert quota(sim, "batch-a")["spec"]["hard"]["pods"] == "7"
    # One-shot: the next write answers normally.
    response = sim.patch(
        "/api/v1/namespaces/batch-a/resourcequotas/pods-quota",
        json={"spec": {"hard": {"pods": "9"}}},
    )
    assert response.status_code == 200
    assert quota(sim, "batch-a")["spec"]["hard"]["pods"] == "9"


def test_quota_patch_validation(sim):
    response = sim.patch(
        "/api/v1/namespaces/batch-a/resourcequotas/pods-quota",
        json={"spec": {"hard": {"pods": "-1"}}},
    )
    assert response.status_code == 422
    response = sim.patch(
        "/api/v1/namespaces/batch-a/resourcequotas/pods-quota",
        json={"spec": {"hard": {"pods": "lots"}}},
    )
    assert response.status_code == 400
