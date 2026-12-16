import uuid
from typing import Any

from mcp.server.fastmcp import FastMCP

from app.db.session import get_session_factory
from app.mcp_server.tools import (
    TOOL_ANNOTATIONS,
    tool_escalate_dispute,
    tool_evaluate_refund_policy,
    tool_get_daily_auto_refund_total,
    tool_get_order_and_ledger,
    tool_issue_refund_credit,
)

mcp = FastMCP("aegisgate-governance")


@mcp.tool(
    name="get_order_and_ledger",
    annotations=TOOL_ANNOTATIONS["get_order_and_ledger"],
)
async def mcp_get_order_and_ledger(
    tenant_id: str,
    actor_role: str,
    order_id: str,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """Read tenant-scoped order details and double-entry ledger entries."""
    factory = get_session_factory()
    async with factory() as session:
        return await tool_get_order_and_ledger(
            session,
            tenant_id=tenant_id,
            actor_role=actor_role,
            order_id=order_id,
            trace_id=trace_id,
        )


@mcp.tool(
    name="evaluate_refund_policy",
    annotations=TOOL_ANNOTATIONS["evaluate_refund_policy"],
)
async def mcp_evaluate_refund_policy(
    tenant_id: str,
    actor_role: str,
    order_id: str,
    requested_cents: int,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """Deterministically evaluate refund eligibility against tenant policy."""
    factory = get_session_factory()
    async with factory() as session:
        return await tool_evaluate_refund_policy(
            session,
            tenant_id=tenant_id,
            actor_role=actor_role,
            order_id=order_id,
            requested_cents=requested_cents,
            trace_id=trace_id,
        )


@mcp.tool(
    name="get_daily_auto_refund_total",
    annotations=TOOL_ANNOTATIONS["get_daily_auto_refund_total"],
)
async def mcp_get_daily_auto_refund_total(
    tenant_id: str,
    actor_role: str,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """Retrieve today's cumulative auto-approved refund cents for a tenant."""
    factory = get_session_factory()
    async with factory() as session:
        return await tool_get_daily_auto_refund_total(
            session,
            tenant_id=tenant_id,
            actor_role=actor_role,
            trace_id=trace_id,
        )


@mcp.tool(
    name="issue_refund_credit",
    annotations=TOOL_ANNOTATIONS["issue_refund_credit"],
)
async def mcp_issue_refund_credit(
    tenant_id: str,
    actor_role: str,
    order_id: str,
    idempotency_key: str,
    amount_cents: int,
    reason: str,
    refund_request_id: str | None = None,
    policy_verdict: str | None = None,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """Execute a double-entry refund credit (destructive; requires AUTO_APPROVE or APPROVED task)."""
    factory = get_session_factory()
    async with factory() as session:
        return await tool_issue_refund_credit(
            session,
            tenant_id=tenant_id,
            actor_role=actor_role,
            order_id=order_id,
            idempotency_key=idempotency_key,
            amount_cents=amount_cents,
            reason=reason,
            refund_request_id=uuid.UUID(refund_request_id) if refund_request_id else None,
            policy_verdict=policy_verdict,
            trace_id=trace_id,
        )


@mcp.tool(
    name="escalate_dispute",
    annotations=TOOL_ANNOTATIONS["escalate_dispute"],
)
async def mcp_escalate_dispute(
    tenant_id: str,
    actor_role: str,
    refund_request_id: str,
    order_id: str,
    requested_cents: int,
    reason: str,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """Idempotently escalate a refund dispute into the HITL approval queue."""
    factory = get_session_factory()
    async with factory() as session:
        return await tool_escalate_dispute(
            session,
            tenant_id=tenant_id,
            actor_role=actor_role,
            refund_request_id=uuid.UUID(refund_request_id),
            order_id=order_id,
            requested_cents=requested_cents,
            reason=reason,
            trace_id=trace_id,
        )
