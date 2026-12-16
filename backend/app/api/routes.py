import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from langgraph.types import Command
from pydantic import BaseModel, Field, StrictBool, StrictInt
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.ledger import append_audit_event
from app.db.models import ApprovalTask, LedgerEntry, Order, RefundRequest, TraceSpan
from app.db.session import get_db_session, get_session_factory
from app.observability.logging import bind_request_context
from app.observability.metrics import AEGIS_REQUESTS_TOTAL, expose_metrics
from app.observability.tracing import new_trace_id, persist_trace_spans, trace_context
from app.security.auth import AuthContext, get_auth_context, require_approver_role

router = APIRouter()


class CreateDisputeRequest(BaseModel):
    order_id: str = Field(min_length=1, max_length=64)
    requested_cents: StrictInt = Field(gt=0)
    reason: str = Field(min_length=1, max_length=4000)


class DisputeResponse(BaseModel):
    refund_request_id: str
    status: str
    policy_verdict: str | None
    guardrail_flags: list[str]
    approval_task_id: str | None
    journal_id: str | None
    trace_id: str


class ApprovalDecisionRequest(BaseModel):
    approved: StrictBool
    decision_note: str = Field(default="", max_length=1000)


def _record_request_metric(tenant_id: str, method: str, endpoint: str, status_code: int) -> None:
    AEGIS_REQUESTS_TOTAL.labels(
        tenant_id=tenant_id,
        method=method,
        endpoint=endpoint,
        status_code=str(status_code),
    ).inc()


@router.get("/health")
async def health_check(session: AsyncSession = Depends(get_db_session)) -> dict[str, str]:
    await session.execute(text("SELECT 1"))
    return {"status": "ok", "db": "connected"}


@router.get("/metrics")
async def prometheus_metrics() -> Response:
    payload, media_type = expose_metrics()
    return Response(content=payload, media_type=media_type)


@router.post("/api/v1/disputes", response_model=DisputeResponse)
async def submit_dispute(
    body: CreateDisputeRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db_session),
) -> DisputeResponse:
    if not idempotency_key or not idempotency_key.strip():
        _record_request_metric(auth.tenant_id, "POST", "/api/v1/disputes", 400)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing required Idempotency-Key header",
        )
    idem_key = idempotency_key.strip()

    # Check existing idempotency record first
    existing = (
        await session.execute(
            select(RefundRequest).where(
                RefundRequest.tenant_id == auth.tenant_id,
                RefundRequest.idempotency_key == idem_key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        _record_request_metric(auth.tenant_id, "POST", "/api/v1/disputes", 200)
        return DisputeResponse(
            refund_request_id=str(existing.id),
            status=existing.status,
            policy_verdict=existing.policy_verdict,
            guardrail_flags=list(existing.guardrail_flags or []),
            approval_task_id=str(existing.approval_task_id) if existing.approval_task_id else None,
            journal_id=str(existing.journal_id) if existing.journal_id else None,
            trace_id=existing.trace_id,
        )

    # Enforce strict tenant ownership on the target order
    order = (
        await session.execute(
            select(Order).where(Order.tenant_id == auth.tenant_id, Order.id == body.order_id)
        )
    ).scalar_one_or_none()
    if order is None:
        _record_request_metric(auth.tenant_id, "POST", "/api/v1/disputes", 404)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Order '{body.order_id}' not found for tenant '{auth.tenant_id}'",
        )

    candidate_id = uuid.uuid4()
    trace_id = new_trace_id()
    log = bind_request_context(
        trace_id=trace_id, tenant_id=auth.tenant_id, actor_role=auth.actor_role
    )

    async with session.begin_nested() if session.in_transaction() else session.begin():
        insert_stmt = (
            pg_insert(RefundRequest)
            .values(
                id=candidate_id,
                tenant_id=auth.tenant_id,
                order_id=body.order_id,
                idempotency_key=idem_key,
                requested_cents=body.requested_cents,
                reason=body.reason,
                actor_role=auth.actor_role,
                status="PENDING",
                guardrail_flags=[],
                trace_id=trace_id,
            )
            .on_conflict_do_nothing(
                index_elements=[RefundRequest.tenant_id, RefundRequest.idempotency_key]
            )
        )
        res = await session.execute(insert_stmt)
        req_row = (
            await session.execute(
                select(RefundRequest).where(
                    RefundRequest.tenant_id == auth.tenant_id,
                    RefundRequest.idempotency_key == idem_key,
                )
            )
        ).scalar_one()
    await session.commit()

    if not res.rowcount or res.rowcount == 0:
        _record_request_metric(auth.tenant_id, "POST", "/api/v1/disputes", 200)
        return DisputeResponse(
            refund_request_id=str(req_row.id),
            status=req_row.status,
            policy_verdict=req_row.policy_verdict,
            guardrail_flags=list(req_row.guardrail_flags or []),
            approval_task_id=str(req_row.approval_task_id) if req_row.approval_task_id else None,
            journal_id=str(req_row.journal_id) if req_row.journal_id else None,
            trace_id=req_row.trace_id,
        )

    refund_request_id = str(req_row.id)
    thread_id = f"{auth.tenant_id}:{refund_request_id}"
    initial_state = {
        "tenant_id": auth.tenant_id,
        "actor_role": auth.actor_role,
        "refund_request_id": refund_request_id,
        "order_id": body.order_id,
        "idempotency_key": idem_key,
        "trace_id": trace_id,
        "requested_cents": body.requested_cents,
        "reason": body.reason,
    }

    with trace_context(
        "api.post_dispute",
        trace_id=trace_id,
        attributes={
            "tenant_id": auth.tenant_id,
            "actor_role": auth.actor_role,
            "order_id": body.order_id,
            "requested_cents": body.requested_cents,
        },
    ):
        await request.app.state.agent_graph.ainvoke(
            initial_state,
            config={"configurable": {"thread_id": thread_id}},
        )

    factory = get_session_factory()
    async with factory() as fresh_session, fresh_session.begin():
        await persist_trace_spans(fresh_session, tenant_id=auth.tenant_id, trace_id=trace_id)
        updated = (
            await fresh_session.execute(
                select(RefundRequest).where(
                    RefundRequest.tenant_id == auth.tenant_id,
                    RefundRequest.id == req_row.id,
                )
            )
        ).scalar_one()

    log.info(
        "dispute_processed",
        refund_request_id=refund_request_id,
        status=updated.status,
        policy_verdict=updated.policy_verdict,
    )
    _record_request_metric(auth.tenant_id, "POST", "/api/v1/disputes", 200)
    return DisputeResponse(
        refund_request_id=str(updated.id),
        status=updated.status,
        policy_verdict=updated.policy_verdict,
        guardrail_flags=list(updated.guardrail_flags or []),
        approval_task_id=str(updated.approval_task_id) if updated.approval_task_id else None,
        journal_id=str(updated.journal_id) if updated.journal_id else None,
        trace_id=updated.trace_id,
    )


@router.get("/api/v1/approvals")
async def list_approvals(
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    stmt = (
        select(ApprovalTask, RefundRequest, Order)
        .join(RefundRequest, ApprovalTask.refund_request_id == RefundRequest.id)
        .join(
            Order,
            (Order.tenant_id == ApprovalTask.tenant_id) & (Order.id == ApprovalTask.order_id),
        )
        .where(ApprovalTask.tenant_id == auth.tenant_id)
        .order_by(ApprovalTask.created_at.desc())
    )
    rows = (await session.execute(stmt)).all()
    _record_request_metric(auth.tenant_id, "GET", "/api/v1/approvals", 200)
    return {
        "tenant_id": auth.tenant_id,
        "approvals": [
            {
                "id": str(task.id),
                "tenant_id": task.tenant_id,
                "refund_request_id": str(task.refund_request_id),
                "order_id": task.order_id,
                "requested_cents": task.requested_cents,
                "order_total_cents": order.total_cents,
                "order_refunded_cents": order.refunded_cents,
                "order_status": order.status,
                "reason": task.reason,
                "status": task.status,
                "policy_verdict": req.policy_verdict,
                "refund_status": req.status,
                "trace_id": req.trace_id,
                "journal_id": str(req.journal_id) if req.journal_id else None,
                "decided_by_role": task.decided_by_role,
                "decision_note": task.decision_note,
                "decided_at": task.decided_at.isoformat() if task.decided_at else None,
                "created_at": task.created_at.isoformat(),
            }
            for task, req, order in rows
        ],
    }


@router.post("/api/v1/approvals/{approval_id}/decision")
async def decide_approval(
    approval_id: uuid.UUID,
    body: ApprovalDecisionRequest,
    request: Request,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    require_approver_role(auth)

    # Close any implicit autobegin transaction from get_auth_context before locking row.
    if session.in_transaction():
        await session.commit()

    async with session.begin():
        task = (
            await session.execute(
                select(ApprovalTask)
                .where(ApprovalTask.id == approval_id)
                .with_for_update()
            )
        ).scalar_one_or_none()

        if task is None:
            _record_request_metric(auth.tenant_id, "POST", "/api/v1/approvals/decision", 404)
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Approval task '{approval_id}' not found",
            )

        if task.tenant_id != auth.tenant_id:
            _record_request_metric(auth.tenant_id, "POST", "/api/v1/approvals/decision", 403)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-tenant approval decision is forbidden",
            )

        if task.status != "PENDING":
            _record_request_metric(auth.tenant_id, "POST", "/api/v1/approvals/decision", 409)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Approval task '{approval_id}' is already {task.status}",
            )

        task.status = "APPROVED" if body.approved else "REJECTED"
        task.decided_by_role = auth.actor_role
        task.decision_note = body.decision_note
        task.decided_at = datetime.now(UTC)

        req = (
            await session.execute(
                select(RefundRequest).where(
                    RefundRequest.tenant_id == auth.tenant_id,
                    RefundRequest.id == task.refund_request_id,
                )
            )
        ).scalar_one()
        refund_request_id = str(req.id)
        trace_id = req.trace_id

        await append_audit_event(
            session,
            tenant_id=auth.tenant_id,
            refund_request_id=req.id,
            trace_id=trace_id,
            actor_role=auth.actor_role,
            event_type="APPROVAL_DECIDED",
            payload={
                "approval_task_id": str(task.id),
                "approved": body.approved,
                "decision_note": body.decision_note,
            },
        )

    thread_id = f"{auth.tenant_id}:{refund_request_id}"
    with trace_context(
        "api.post_approval_decision",
        trace_id=trace_id,
        attributes={
            "tenant_id": auth.tenant_id,
            "actor_role": auth.actor_role,
            "approval_task_id": str(approval_id),
            "approved": body.approved,
        },
    ):
        await request.app.state.agent_graph.ainvoke(
            Command(
                resume={
                    "approved": body.approved,
                    "decided_by": auth.actor_role,
                    "decided_by_role": auth.actor_role,
                    "decision_note": body.decision_note,
                }
            ),
            config={"configurable": {"thread_id": thread_id}},
        )

    factory = get_session_factory()
    async with factory() as fresh_session, fresh_session.begin():
        await persist_trace_spans(fresh_session, tenant_id=auth.tenant_id, trace_id=trace_id)
        updated_req = (
            await fresh_session.execute(
                select(RefundRequest).where(
                    RefundRequest.tenant_id == auth.tenant_id,
                    RefundRequest.id == uuid.UUID(refund_request_id),
                )
            )
        ).scalar_one()
        updated_task = (
            await fresh_session.execute(
                select(ApprovalTask).where(
                    ApprovalTask.tenant_id == auth.tenant_id,
                    ApprovalTask.id == approval_id,
                )
            )
        ).scalar_one()

    _record_request_metric(auth.tenant_id, "POST", "/api/v1/approvals/decision", 200)
    return {
        "approval_task_id": str(updated_task.id),
        "approval_status": updated_task.status,
        "refund_request_id": str(updated_req.id),
        "status": updated_req.status,
        "policy_verdict": updated_req.policy_verdict,
        "journal_id": str(updated_req.journal_id) if updated_req.journal_id else None,
        "trace_id": updated_req.trace_id,
        "refund_request": {
            "id": str(updated_req.id),
            "order_id": updated_req.order_id,
            "requested_cents": updated_req.requested_cents,
            "status": updated_req.status,
            "policy_verdict": updated_req.policy_verdict,
            "journal_id": str(updated_req.journal_id) if updated_req.journal_id else None,
            "denial_reason": updated_req.denial_reason,
        },
    }


@router.get("/api/v1/ledger")
async def get_ledger(
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    orders = (
        await session.execute(
            select(Order)
            .where(Order.tenant_id == auth.tenant_id)
            .order_by(Order.id.asc())
        )
    ).scalars().all()

    entries = (
        await session.execute(
            select(LedgerEntry)
            .where(LedgerEntry.tenant_id == auth.tenant_id)
            .order_by(LedgerEntry.created_at.desc())
        )
    ).scalars().all()

    _record_request_metric(auth.tenant_id, "GET", "/api/v1/ledger", 200)
    return {
        "tenant_id": auth.tenant_id,
        "orders": [
            {
                "id": o.id,
                "customer_email": o.customer_email,
                "total_cents": o.total_cents,
                "refunded_cents": o.refunded_cents,
                "remaining_cents": o.total_cents - o.refunded_cents,
                "status": o.status,
                "purchased_at": o.purchased_at.isoformat(),
            }
            for o in orders
        ],
        "ledger_entries": [
            {
                "id": str(e.id),
                "journal_id": str(e.journal_id),
                "order_id": e.order_id,
                "refund_request_id": str(e.refund_request_id),
                "entry_type": e.entry_type,
                "account_name": e.account_name,
                "amount_cents": e.amount_cents,
                "created_at": e.created_at.isoformat(),
            }
            for e in entries
        ],
    }


@router.get("/api/v1/traces/{trace_id}")
async def get_trace_spans(
    trace_id: str,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    spans = (
        await session.execute(
            select(TraceSpan)
            .where(TraceSpan.tenant_id == auth.tenant_id, TraceSpan.trace_id == trace_id)
            .order_by(TraceSpan.started_at.asc())
        )
    ).scalars().all()

    if not spans:
        _record_request_metric(auth.tenant_id, "GET", "/api/v1/traces", 404)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Trace '{trace_id}' not found for tenant '{auth.tenant_id}'",
        )

    _record_request_metric(auth.tenant_id, "GET", "/api/v1/traces", 200)
    return {
        "tenant_id": auth.tenant_id,
        "trace_id": trace_id,
        "spans": [
            {
                "id": str(s.id),
                "span_id": s.span_id,
                "parent_span_id": s.parent_span_id,
                "name": s.name,
                "status": s.status,
                "attributes": s.attributes,
                "started_at": s.started_at.isoformat(),
                "ended_at": s.ended_at.isoformat(),
                "duration_ms": s.duration_ms,
            }
            for s in spans
        ],
    }
