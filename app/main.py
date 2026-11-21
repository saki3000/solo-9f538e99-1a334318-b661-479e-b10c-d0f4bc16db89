"""FastAPI web front end for pod-quota transfers.

Routes are intentionally thin: all cluster semantics live in
``app.transfer.TransferManager``.  Every mutating action is a POST followed
by a redirect, so a browser refresh never repeats a write; the hidden
``request_id`` on the submit form makes even a repeated POST harmless.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .config import Settings, build_client
from .kube import KubeError
from .models import ORDER_STEPS, OrderPhase
from .store import OrderStore
from .transfer import TransferError, TransferManager

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def create_app(manager: TransferManager | None = None) -> FastAPI:
    settings = Settings.from_env()
    app = FastAPI(title=settings.title, docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
    app.state.settings = settings
    app.state.manager = manager
    app.state.startup_error = ""

    def get_manager(request: Request) -> TransferManager:
        if request.app.state.manager is None:
            try:
                request.app.state.manager = TransferManager(
                    build_client(request.app.state.settings),
                    request.app.state.settings.sides,
                    OrderStore.from_env(),
                )
            except Exception as exc:  # surfaced on the page instead of a 500
                request.app.state.startup_error = str(exc)
                raise
        return request.app.state.manager

    def render(request: Request, template: str, **context) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            template,
            {
                "request": request,
                "title": request.app.state.settings.title,
                "simulator_url": os.environ.get("QUOTA_SIM_URL", ""),
                "sides": request.app.state.settings.sides,
                "steps": ORDER_STEPS,
                "phase": OrderPhase,
                **context,
            },
        )

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        try:
            manager = get_manager(request)
            snap = manager.snapshots()
            orders = manager.list_orders()
            accepting, not_accepting_reason = manager.acceptance(snap)
            unfinished = manager.unfinished_order()
            error = ""
        except Exception as exc:
            snap, orders, error = {}, [], str(exc)
            accepting, not_accepting_reason, unfinished = False, "", None
        return render(
            request,
            "index.html",
            snap=snap,
            orders=orders,
            accepting=accepting,
            not_accepting_reason=not_accepting_reason,
            unfinished=unfinished,
            request_id=uuid.uuid4().hex,
            direction_text=(
                manager.direction_text if error == "" else (lambda order: order.direction)
            ),
            error=error,
        )

    @app.post("/orders")
    def create_order(
        request: Request,
        direction: str = Form(...),
        amount: str = Form(...),
        request_id: str = Form(""),
    ) -> RedirectResponse:
        try:
            manager = get_manager(request)
            try:
                amount_int = int(amount.strip())
            except (ValueError, AttributeError):
                raise TransferError("名额必须是正整数")
            order = manager.create(request_id, direction, amount_int)
        except (TransferError, KubeError) as exc:
            return RedirectResponse(f"/?error={quote(str(exc))}", status_code=303)
        return RedirectResponse(f"/orders/{order.order_id}", status_code=303)

    def _quota_rows(manager: TransferManager, order, snap):
        source, dest = manager.sides_of(order)
        rows = []
        for side, role, target, reached in (
            (
                source,
                "转出端",
                order.source_target,
                snap[source.key].status_pods is not None
                and snap[source.key].status_pods <= order.source_target,
            ),
            (
                dest,
                "转入端",
                order.dest_target,
                snap[dest.key].status_pods is not None
                and snap[dest.key].status_pods >= order.dest_target,
            ),
        ):
            rows.append(
                {
                    "side": side,
                    "role": role,
                    "quota": snap[side.key],
                    "target": target,
                    "reached": reached,
                }
            )
        return rows

    @app.get("/orders/{order_id}", response_class=HTMLResponse)
    def order_page(request: Request, order_id: str) -> HTMLResponse:
        try:
            manager = get_manager(request)
        except Exception as exc:
            return render(request, "missing.html", order_id=order_id, error=str(exc))  # type: ignore[arg-type]
        order = manager.get(order_id)
        if order is None:
            return render(request, "missing.html", order_id=order_id)  # type: ignore[arg-type]
        # Reflection only; it never writes a quota.  This keeps the shown
        # effective limits — and the "完成" verdict — honest on refresh.
        manager.observe(order_id)
        try:
            snap = manager.snapshots()
            quota_rows = _quota_rows(manager, order, snap)
            snap_error = ""
        except KubeError as exc:
            snap, quota_rows, snap_error = {}, [], str(exc)
        return render(
            request,
            "order.html",
            order=order,
            direction_text=manager.direction_text(order),
            quota_rows=quota_rows,
            snap_error=snap_error,
            error=request.query_params.get("error", ""),
        )

    @app.post("/orders/{order_id}/advance")
    def advance_order(request: Request, order_id: str) -> RedirectResponse:
        try:
            manager = get_manager(request)
            manager.advance(order_id)
        except (TransferError, KubeError) as exc:
            return RedirectResponse(
                f"/orders/{order_id}?error={quote(str(exc))}", status_code=303
            )
        return RedirectResponse(f"/orders/{order_id}", status_code=303)

    @app.get("/api/orders", response_class=JSONResponse)
    def api_orders(request: Request):
        try:
            manager = get_manager(request)
        except Exception:
            return JSONResponse({"error": request.app.state.startup_error}, status_code=503)
        return [
            {
                "order_id": order.order_id,
                "request_id": order.request_id,
                "direction": order.direction,
                "amount": order.amount,
                "source_target": order.source_target,
                "dest_target": order.dest_target,
                "phase": order.phase.value,
                "phase_label": order.phase.label,
                "error": order.error,
                "error_step": order.error_step,
                "created_at": order.created_at,
                "updated_at": order.updated_at,
                "completed_at": order.completed_at,
                "log": list(order.log),
            }
            for order in manager.list_orders()
        ]

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    return app


app = create_app()
