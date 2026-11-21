"""HTTP-level tests: the page states the operator is supposed to see."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

from conftest import reconcile


@pytest.fixture()
def client(simulator_url, monkeypatch):
    monkeypatch.setenv("QUOTA_KUBE_MODE", "host")
    monkeypatch.setenv("QUOTA_KUBE_HOST", simulator_url)
    monkeypatch.delenv("QUOTA_STATE_FILE", raising=False)
    return TestClient(create_app())


def submit(client: TestClient, amount: str = "5", direction: str = "a_to_b") -> str:
    page = client.get("/")
    match = re.search(r'name="request_id" value="([0-9a-f]+)"', page.text)
    assert match, "submit form should render a request_id"
    response = client.post(
        "/orders",
        data={"direction": direction, "amount": amount, "request_id": match.group(1)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    return response.headers["location"]


def test_index_shows_quotas_and_form(client):
    page = client.get("/").text
    assert "batch-a/pods-quota" in page
    assert "batch-b/pods-quota" in page
    assert "划转 Pod 配额" in page
    assert "提交划转单" in page
    assert "设定上限" in page and "生效上限" in page


def test_submit_shows_order_id_and_limits(client):
    location = submit(client)
    page = client.get(location).text
    assert "划转单" in page
    assert "降低转出端设定上限" in page
    assert "等待转出端生效上限下降" in page
    assert "设定上限" in page and "生效上限" in page
    assert "转出端" in page and "转入端" in page


def test_invalid_amount_rejected(client):
    response = client.post(
        "/orders",
        data={"direction": "a_to_b", "amount": "abc", "request_id": "x"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/?error=")
    page = client.get(response.headers["location"]).text
    assert "正整数" in page

    response = client.post(
        "/orders",
        data={"direction": "a_to_b", "amount": "25", "request_id": "y"},
        follow_redirects=False,
    )
    page = client.get(response.headers["location"]).text
    assert "最低为 0" in page


def test_full_flow_through_pages(client, sim):
    location = submit(client)
    order_id = location.rsplit("/", 1)[-1]

    page = client.get(location).text
    assert "等待转出端" in page

    reconcile(sim, "batch-a")
    client.post(f"/orders/{order_id}/advance", follow_redirects=False)
    page = client.get(location).text
    assert "等待转入端" in page

    reconcile(sim, "batch-b")
    client.post(f"/orders/{order_id}/advance", follow_redirects=False)
    page = client.get(location).text
    assert "划转完成" in page
    assert "已达目标" in page

    payload = client.get("/api/orders").json()
    assert payload[0]["phase"] == "complete"


def test_error_step_shown_and_resumed_via_page(client, sim):
    sim.post("/api/sim/quota-writes/drop-next")
    location = submit(client)
    order_id = location.rsplit("/", 1)[-1]

    page = client.get(location).text
    assert "降低转出端设定上限" in page
    assert "按原单续办" in page
    assert "出错" in page

    client.post(f"/orders/{order_id}/advance", follow_redirects=False)
    page = client.get(location).text
    assert "等待转出端" in page


def test_new_order_blocked_until_settled(client, sim):
    sim.post("/api/sim/quotas/batch-a/pods-quota/spec", json={"pods": 18})
    page = client.get("/").text
    assert "暂不接新单" in page
    assert "不一致" in page

    response = client.post(
        "/orders",
        data={"direction": "a_to_b", "amount": "3", "request_id": "z"},
        follow_redirects=False,
    )
    assert response.headers["location"].startswith("/?error=")


def test_double_submit_same_form_transfers_once(client):
    page = client.get("/").text
    request_id = re.search(r'name="request_id" value="([0-9a-f]+)"', page).group(1)
    data = {"direction": "a_to_b", "amount": "5", "request_id": request_id}
    first = client.post("/orders", data=data, follow_redirects=False)
    second = client.post("/orders", data=data, follow_redirects=False)
    assert first.headers["location"] == second.headers["location"]
    assert len(client.get("/api/orders").json()) == 1


def test_unknown_order_renders_notice(client):
    response = client.get("/orders/nope")
    assert response.status_code == 200
    assert "无法显示划转单" in response.text
    assert "不存在" in response.text
