import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from mcp.types import ToolAnnotations
from opentelemetry.trace import StatusCode
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.ledger import append_audit_event, execute_refund_transaction
from app.db.models import ApprovalTask, LedgerEntry, Order, RefundRequest, Tenant, TenantPolicy
from app.observability.metrics import (
    AEGIS_MCP_TOOL_CALLS_TOTAL,
    AEGIS_POLICY_DENIALS_TOTAL,
    AEGIS_TOOL_DURATION_SECONDS,
)
from app.observability.tracing import new_trace_id, trace_context
from app.security.auth import ALLOWED_ROLES
from app.security.guardrails import evaluate_refund_policy_rules


class MCPToolError(Exception):
    """Base error for MCP tool invocations."""


class MCPAuthorizationError(MCPToolError, PermissionError):
    """Raised when tenant or role authorization fails."""


class MCPCapabilityViolationError(MCPToolError, PermissionError):
    """Raised when a destructive tool lacks AUTO_APPROVE or DB APPROVED approval."""


class MCPNotFoundError(MCPToolError, LookupError):
    """Raised when a tenant-scoped resource is not found."""


TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = {
    "get_order_and_ledger": ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
    "evaluate_refund_policy": ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
    "get_daily_auto_refund_total": ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
    "issue_refund_credit": ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=True,
        openWorldHint=False,
    ),
    "escalate_dispute": ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    ),
}

TOOL_ROLE_ALLOWLISTS: dict[str, frozenset[str]] = {
    "get_order_and_ledger": ALLOWED_ROLES,
    "evaluate_refund_policy": ALLOWED_ROLES,
    "get_daily_auto_refund_total": ALLOWED_ROLES,
    "issue_refund_credit": ALLOWED_ROLES,
    "escalate_dispute": ALLOWED_ROLES,
}


async def _query_daily_auto_refund_total(session: AsyncSession, tenant_id: str) -> int:
    start_of_day = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    total = (
        await session.execute(
            select(func.coalesce(func.sum(RefundRequest.requested_cents), 0)).where(
                RefundRequest.tenant_id == tenant_id,
                RefundRequest.status == "EXECUTED",
                RefundRequest.policy_verdict == "AUTO_APPROVE",
                RefundRequest.created_at >= start_of_day,
            )
        )
    ).scalar_one()
    return int(total or 0)


async def _verify_destructive_authorization(
    session: AsyncSession,
    *,
    tenant_id: str,
    order_id: str,
    idempotency_key: str,
    amount_cents: int,
    refund_request_id: uuid.UUID | None,
    policy_verdict: str | None,
) -> tuple[str, uuid.UUID | None, uuid.UUID | None]:
    """Verify either an APPROVED DB approval_task or live DB AUTO_APPROVE policy proof."""
    req: RefundRequest | None = None
    if refund_request_id is not None:
        req = (
            await session.execute(
                select(RefundRequest).where(
                    RefundRequest.tenant_id == tenant_id,
                    RefundRequest.id == refund_request_id,
                )
            )
        ).scalar_one_or_none()
    if req is None:
        req = (
            await session.execute(
                select(RefundRequest).where(
                    RefundRequest.tenant_id == tenant_id,
                    RefundRequest.idempotency_key == idempotency_key,
                )
            )
        ).scalar_one_or_none()

    if req is not None and req.guardrail_flags:
        raise MCPCapabilityViolationError(
            f"Blocked refund request cannot invoke destructive tool: {req.guardrail_flags}"
        )

    approval_task: ApprovalTask | None = None
    if req is not None:
        approval_task = (
            await session.execute(
                select(ApprovalTask).where(
                    ApprovalTask.tenant_id == tenant_id,
                    ApprovalTask.refund_request_id == req.id,
                )
            )
        ).scalar_one_or_none()

    if approval_task is not None:
        if approval_task.status == "APPROVED":
            return "REQUIRE_HITL", req.id, approval_task.id
        raise MCPCapabilityViolationError(
            f"Approval task {approval_task.id} has status '{approval_task.status}'; APPROVED required"
        )

    # No approval task exists: only valid if deterministic policy proof evaluates to AUTO_APPROVE
    order = (
        await session.execute(
            select(Order).where(Order.tenant_id == tenant_id, Order.id == order_id)
        )
    ).scalar_one_or_none()
    if order is None:
        raise MCPNotFoundError(f"Order '{order_id}' not found for tenant '{tenant_id}'")

    policy = (
        await session.execute(
            select(TenantPolicy).where(TenantPolicy.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()
    if policy is None:
        raise MCPNotFoundError(f"Policy not found for tenant '{tenant_id}'")

    daily_total = await _query_daily_auto_refund_total(session, tenant_id)
    evaluation = evaluate_refund_policy_rules(
        order=order,
        policy=policy,
        requested_cents=amount_cents,
        daily_auto_refund_total=daily_total,
    )
    effective_verdict = policy_verdict or (req.policy_verdict if req else None)
    if evaluation.verdict == "AUTO_APPROVE" and (
        effective_verdict in (None, "AUTO_APPROVE")
    ):
        return "AUTO_APPROVE", req.id if req else refund_request_id, None

    raise MCPCapabilityViolationError(
        "Destructive tool issue_refund_credit denied: requires AUTO_APPROVE policy proof or APPROVED DB task"
    )


async def run_with_capability_boundary(
    session: AsyncSession,
    *,
    tool_name: str,
    tenant_id: str,
    actor_role: str,
    trace_id: str | None,
    destructive_context: dict[str, Any] | None = None,
    handler: Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """Enforce annotations, tenant scoping, RBAC, OTel spans, and Prometheus metrics."""
    annotations = TOOL_ANNOTATIONS[tool_name]
    allowed_roles = TOOL_ROLE_ALLOWLISTS[tool_name]
    tid = trace_id or new_trace_id()
    start = time.perf_counter()
    was_in_tx = session.in_transaction()

    with trace_context(
        f"mcp.tool.{tool_name}",
        trace_id=tid,
        attributes={
            "tenant_id": tenant_id or "unknown",
            "actor_role": actor_role or "unknown",
            "tool_name": tool_name,
            "read_only_hint": bool(annotations.readOnlyHint),
            "destructive_hint": bool(annotations.destructiveHint),
            "idempotent_hint": bool(annotations.idempotentHint),
            "open_world_hint": bool(annotations.openWorldHint),
        },
    ) as (span, actual_tid):
        try:
            if not tenant_id:
                raise MCPAuthorizationError("tenant_id is required")

            normalized_role = (actor_role or "").strip().lower()
            if normalized_role not in allowed_roles:
                AEGIS_POLICY_DENIALS_TOTAL.labels(
                    tenant_id=tenant_id, reason="ROLE_NOT_ALLOWED"
                ).inc()
                raise MCPAuthorizationError(
                    f"Role '{actor_role}' is not allowed to call '{tool_name}'"
                )

            tenant = (
                await session.execute(
                    select(Tenant).where(Tenant.id == tenant_id, Tenant.is_active.is_(True))
                )
            ).scalar_one_or_none()
            if tenant is None:
                AEGIS_POLICY_DENIALS_TOTAL.labels(
                    tenant_id=tenant_id, reason="INVALID_TENANT"
                ).inc()
                raise MCPAuthorizationError(f"Tenant '{tenant_id}' is unknown or inactive")

            resolved_ctx: dict[str, Any] = {}
            if annotations.destructiveHint:
                ctx = destructive_context or {}
                verdict, req_id, approval_id = await _verify_destructive_authorization(
                    session,
                    tenant_id=tenant_id,
                    order_id=str(ctx["order_id"]),
                    idempotency_key=str(ctx["idempotency_key"]),
                    amount_cents=int(ctx["amount_cents"]),
                    refund_request_id=ctx.get("refund_request_id"),
                    policy_verdict=ctx.get("policy_verdict"),
                )
                resolved_ctx = {
                    "verified_verdict": verdict,
                    "resolved_refund_request_id": req_id,
                    "approval_task_id": approval_id,
                }

            result = await handler(normalized_role, actual_tid, resolved_ctx)
            if not was_in_tx and session.in_transaction():
                if annotations.readOnlyHint:
                    await session.rollback()
                else:
                    await session.commit()
            AEGIS_MCP_TOOL_CALLS_TOTAL.labels(
                tenant_id=tenant_id, tool_name=tool_name, status="ok"
            ).inc()
            return result
        except MCPCapabilityViolationError as exc:
            if not was_in_tx and session.in_transaction():
                await session.rollback()
            span.set_status(StatusCode.ERROR, str(exc))
            AEGIS_POLICY_DENIALS_TOTAL.labels(
                tenant_id=tenant_id or "unknown", reason="MCP_CAPABILITY_DENIED"
            ).inc()
            AEGIS_MCP_TOOL_CALLS_TOTAL.labels(
                tenant_id=tenant_id or "unknown", tool_name=tool_name, status="denied"
            ).inc()
            raise
        except MCPToolError as exc:
            if not was_in_tx and session.in_transaction():
                await session.rollback()
            span.set_status(StatusCode.ERROR, str(exc))
            AEGIS_MCP_TOOL_CALLS_TOTAL.labels(
                tenant_id=tenant_id or "unknown", tool_name=tool_name, status="denied"
            ).inc()
            raise
        except Exception as exc:
            if not was_in_tx and session.in_transaction():
                await session.rollback()
            span.set_status(StatusCode.ERROR, str(exc))
            AEGIS_MCP_TOOL_CALLS_TOTAL.labels(
                tenant_id=tenant_id or "unknown", tool_name=tool_name, status="error"
            ).inc()
            raise
        finally:
            AEGIS_TOOL_DURATION_SECONDS.labels(
                tenant_id=tenant_id or "unknown", tool_name=tool_name
            ).observe(time.perf_counter() - start)


async def tool_get_order_and_ledger(
    session: AsyncSession,
    *,
    tenant_id: str,
    actor_role: str,
    order_id: str,
    trace_id: str | None = None,
) -> dict[str, Any]:
    async def _handler(_role: str, _tid: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        order = (
            await session.execute(
                select(Order).where(Order.tenant_id == tenant_id, Order.id == order_id)
            )
        ).scalar_one_or_none()
        if order is None:
            AEGIS_POLICY_DENIALS_TOTAL.labels(
                tenant_id=tenant_id, reason="CROSS_TENANT_OR_MISSING_ORDER"
            ).inc()
            raise MCPNotFoundError(f"Order '{order_id}' not found for tenant '{tenant_id}'")

        entries = (
            await session.execute(
                select(LedgerEntry)
                .where(LedgerEntry.tenant_id == tenant_id, LedgerEntry.order_id == order_id)
                .order_by(LedgerEntry.created_at.asc())
            )
        ).scalars().all()

        return {
            "order": {
                "tenant_id": order.tenant_id,
                "order_id": order.id,
                "customer_email": order.customer_email,
                "total_cents": order.total_cents,
                "refunded_cents": order.refunded_cents,
                "remaining_cents": order.total_cents - order.refunded_cents,
                "status": order.status,
                "purchased_at": order.purchased_at.isoformat(),
            },
            "ledger_entries": [
                {
                    "id": str(e.id),
                    "journal_id": str(e.journal_id),
                    "entry_type": e.entry_type,
                    "account_name": e.account_name,
                    "amount_cents": e.amount_cents,
                    "created_at": e.created_at.isoformat(),
                }
                for e in entries
            ],
        }

    return await run_with_capability_boundary(
        session,
        tool_name="get_order_and_ledger",
        tenant_id=tenant_id,
        actor_role=actor_role,
        trace_id=trace_id,
        handler=_handler,
    )


async def tool_evaluate_refund_policy(
    session: AsyncSession,
    *,
    tenant_id: str,
    actor_role: str,
    order_id: str,
    requested_cents: int,
    trace_id: str | None = None,
) -> dict[str, Any]:
    async def _handler(_role: str, _tid: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        order = (
            await session.execute(
                select(Order).where(Order.tenant_id == tenant_id, Order.id == order_id)
            )
        ).scalar_one_or_none()
        policy = (
            await session.execute(
                select(TenantPolicy).where(TenantPolicy.tenant_id == tenant_id)
            )
        ).scalar_one_or_none()
        if policy is None:
            raise MCPNotFoundError(f"Policy not found for tenant '{tenant_id}'")

        daily_total = await _query_daily_auto_refund_total(session, tenant_id)
        decision = evaluate_refund_policy_rules(
            order=order,
            policy=policy,
            requested_cents=requested_cents,
            daily_auto_refund_total=daily_total,
        )
        return {
            "verdict": decision.verdict,
            "reason": decision.reason,
            "daily_auto_refund_total": daily_total,
            "auto_approve_limit_cents": policy.auto_approve_limit_cents,
            "max_refund_window_days": policy.max_refund_window_days,
            "daily_auto_refund_cap_cents": policy.daily_auto_refund_cap_cents,
            "remaining_cents": (order.total_cents - order.refunded_cents) if order else 0,
        }

    return await run_with_capability_boundary(
        session,
        tool_name="evaluate_refund_policy",
        tenant_id=tenant_id,
        actor_role=actor_role,
        trace_id=trace_id,
        handler=_handler,
    )


async def tool_get_daily_auto_refund_total(
    session: AsyncSession,
    *,
    tenant_id: str,
    actor_role: str,
    trace_id: str | None = None,
) -> dict[str, Any]:
    async def _handler(_role: str, _tid: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        total = await _query_daily_auto_refund_total(session, tenant_id)
        return {"tenant_id": tenant_id, "daily_auto_refund_total": total}

    return await run_with_capability_boundary(
        session,
        tool_name="get_daily_auto_refund_total",
        tenant_id=tenant_id,
        actor_role=actor_role,
        trace_id=trace_id,
        handler=_handler,
    )


async def tool_issue_refund_credit(
    session: AsyncSession,
    *,
    tenant_id: str,
    actor_role: str,
    order_id: str,
    idempotency_key: str,
    amount_cents: int,
    reason: str,
    refund_request_id: uuid.UUID | None = None,
    policy_verdict: str | None = None,
    trace_id: str | None = None,
) -> dict[str, Any]:
    async def _handler(role: str, tid: str, ctx: dict[str, Any]) -> dict[str, Any]:
        result = await execute_refund_transaction(
            session,
            tenant_id=tenant_id,
            order_id=order_id,
            idempotency_key=idempotency_key,
            amount_cents=amount_cents,
            actor_role=role,
            trace_id=tid,
            reason=reason,
            policy_verdict=ctx["verified_verdict"],
            refund_request_id=ctx["resolved_refund_request_id"],
            approval_task_id=ctx["approval_task_id"],
        )
        return {
            "refund_request_id": str(result.refund_request_id),
            "journal_id": str(result.journal_id),
            "order_refunded_cents": result.order_refunded_cents,
            "order_status": result.order_status,
            "idempotent_replay": result.idempotent_replay,
        }

    return await run_with_capability_boundary(
        session,
        tool_name="issue_refund_credit",
        tenant_id=tenant_id,
        actor_role=actor_role,
        trace_id=trace_id,
        destructive_context={
            "order_id": order_id,
            "idempotency_key": idempotency_key,
            "amount_cents": amount_cents,
            "refund_request_id": refund_request_id,
            "policy_verdict": policy_verdict,
        },
        handler=_handler,
    )


async def tool_escalate_dispute(
    session: AsyncSession,
    *,
    tenant_id: str,
    actor_role: str,
    refund_request_id: uuid.UUID,
    order_id: str,
    requested_cents: int,
    reason: str,
    trace_id: str | None = None,
) -> dict[str, Any]:
    async def _handler(role: str, tid: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        tx_ctx = session.begin_nested() if session.in_transaction() else session.begin()
        async with tx_ctx:
            req = (
                await session.execute(
                    select(RefundRequest).where(
                        RefundRequest.tenant_id == tenant_id,
                        RefundRequest.id == refund_request_id,
                    )
                )
            ).scalar_one_or_none()
            if req is None:
                raise MCPNotFoundError(
                    f"RefundRequest '{refund_request_id}' not found for tenant '{tenant_id}'"
                )

            candidate_id = uuid.uuid4()
            insert_stmt = (
                pg_insert(ApprovalTask)
                .values(
                    id=candidate_id,
                    tenant_id=tenant_id,
                    refund_request_id=refund_request_id,
                    order_id=order_id,
                    requested_cents=requested_cents,
                    reason=reason,
                    status="PENDING",
                )
                .on_conflict_do_nothing(
                    index_elements=[ApprovalTask.tenant_id, ApprovalTask.refund_request_id]
                )
            )
            res = await session.execute(insert_stmt)

            existing = (
                await session.execute(
                    select(ApprovalTask).where(
                        ApprovalTask.tenant_id == tenant_id,
                        ApprovalTask.refund_request_id == refund_request_id,
                    )
                )
            ).scalar_one()

            req.approval_task_id = existing.id
            if req.status == "PENDING":
                req.status = "AWAITING_HITL"

            if res.rowcount and res.rowcount > 0:
                await append_audit_event(
                    session,
                    tenant_id=tenant_id,
                    refund_request_id=refund_request_id,
                    trace_id=tid,
                    actor_role=role,
                    event_type="DISPUTE_ESCALATED",
                    payload={"approval_task_id": str(existing.id), "order_id": order_id},
                )

        return {
            "approval_task_id": str(existing.id),
            "status": existing.status,
        }

    return await run_with_capability_boundary(
        session,
        tool_name="escalate_dispute",
        tenant_id=tenant_id,
        actor_role=actor_role,
        trace_id=trace_id,
        handler=_handler,
    )
