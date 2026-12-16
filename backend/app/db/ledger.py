import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AgentAuditEvent, LedgerEntry, Order, RefundRequest


class LedgerError(Exception):
    """Base error for ledger operations."""


class OrderNotFoundError(LedgerError):
    """Raised when the order does not exist for the tenant."""


class OrderIneligibleError(LedgerError):
    """Raised when an order's status cannot be refunded."""


class InsufficientRemainingBalanceError(LedgerError):
    """Raised when requested refund exceeds remaining refundable cents."""


class InvalidAmountError(LedgerError):
    """Raised when monetary amount is not a positive integer."""


@dataclass(frozen=True, slots=True)
class RefundExecutionResult:
    refund_request_id: uuid.UUID
    journal_id: uuid.UUID
    order_refunded_cents: int
    order_status: str
    idempotent_replay: bool


async def append_audit_event(
    session: AsyncSession,
    *,
    tenant_id: str,
    trace_id: str,
    actor_role: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
    refund_request_id: uuid.UUID | None = None,
) -> AgentAuditEvent:
    event = AgentAuditEvent(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        refund_request_id=refund_request_id,
        trace_id=trace_id,
        actor_role=actor_role,
        event_type=event_type,
        payload=payload or {},
    )
    session.add(event)
    return event


async def execute_refund_transaction(
    session: AsyncSession,
    *,
    tenant_id: str,
    order_id: str,
    idempotency_key: str,
    amount_cents: int,
    actor_role: str,
    trace_id: str,
    reason: str,
    policy_verdict: str,
    refund_request_id: uuid.UUID | None = None,
    guardrail_flags: list[str] | None = None,
    approval_task_id: uuid.UUID | None = None,
) -> RefundExecutionResult:
    """Execute a double-entry refund atomically using PostgreSQL SELECT ... FOR UPDATE."""
    if isinstance(amount_cents, bool) or not isinstance(amount_cents, int) or amount_cents <= 0:
        raise InvalidAmountError("amount_cents must be a positive integer")

    tx_ctx = session.begin_nested() if session.in_transaction() else session.begin()
    async with tx_ctx:
        # Serialize competing refunds for the same (tenant_id, order_id) at row lock level.
        order_stmt = (
            select(Order)
            .where(Order.id == order_id, Order.tenant_id == tenant_id)
            .with_for_update()
        )
        order = (await session.execute(order_stmt)).scalar_one_or_none()
        if order is None:
            raise OrderNotFoundError(f"Order {order_id} not found for tenant {tenant_id}")

        req_stmt = select(RefundRequest).where(
            RefundRequest.tenant_id == tenant_id,
            RefundRequest.idempotency_key == idempotency_key,
        )
        existing_req = (await session.execute(req_stmt)).scalar_one_or_none()

        if (
            existing_req is not None
            and existing_req.status == "EXECUTED"
            and existing_req.journal_id is not None
        ):
            return RefundExecutionResult(
                refund_request_id=existing_req.id,
                journal_id=existing_req.journal_id,
                order_refunded_cents=order.refunded_cents,
                order_status=order.status,
                idempotent_replay=True,
            )

        if order.status in ("CHARGEBACK", "CANCELLED"):
            raise OrderIneligibleError(
                f"Order {order_id} has status {order.status} and cannot be refunded"
            )

        remaining_cents = order.total_cents - order.refunded_cents
        if amount_cents > remaining_cents:
            raise InsufficientRemainingBalanceError(
                f"Requested {amount_cents} cents exceeds remaining {remaining_cents} cents on {order_id}"
            )

        if order.status not in ("PAID", "PARTIALLY_REFUNDED"):
            raise OrderIneligibleError(
                f"Order {order_id} has status {order.status} and cannot be refunded"
            )

        journal_id = uuid.uuid4()
        target_req_id = (
            existing_req.id if existing_req is not None else (refund_request_id or uuid.uuid4())
        )

        if existing_req is None:
            req = RefundRequest(
                id=target_req_id,
                tenant_id=tenant_id,
                order_id=order_id,
                idempotency_key=idempotency_key,
                requested_cents=amount_cents,
                reason=reason,
                actor_role=actor_role,
                status="EXECUTED",
                policy_verdict=policy_verdict,
                guardrail_flags=guardrail_flags or [],
                approval_task_id=approval_task_id,
                journal_id=journal_id,
                trace_id=trace_id,
            )
            session.add(req)
            await session.flush()
        else:
            existing_req.status = "EXECUTED"
            existing_req.policy_verdict = policy_verdict
            existing_req.journal_id = journal_id
            if approval_task_id is not None:
                existing_req.approval_task_id = approval_task_id
            await session.flush()

        debit_entry = LedgerEntry(
            id=uuid.uuid4(),
            journal_id=journal_id,
            tenant_id=tenant_id,
            order_id=order_id,
            refund_request_id=target_req_id,
            entry_type="DEBIT",
            account_name="MERCHANT_REFUND_EXPENSE",
            amount_cents=amount_cents,
        )
        credit_entry = LedgerEntry(
            id=uuid.uuid4(),
            journal_id=journal_id,
            tenant_id=tenant_id,
            order_id=order_id,
            refund_request_id=target_req_id,
            entry_type="CREDIT",
            account_name="CUSTOMER_REFUND_PAYABLE",
            amount_cents=amount_cents,
        )
        session.add_all([debit_entry, credit_entry])

        order.refunded_cents = order.refunded_cents + amount_cents
        order.status = (
            "REFUNDED" if order.refunded_cents == order.total_cents else "PARTIALLY_REFUNDED"
        )

        await append_audit_event(
            session,
            tenant_id=tenant_id,
            refund_request_id=target_req_id,
            trace_id=trace_id,
            actor_role=actor_role,
            event_type="REFUND_EXECUTED",
            payload={
                "order_id": order_id,
                "amount_cents": amount_cents,
                "journal_id": str(journal_id),
                "idempotency_key": idempotency_key,
                "policy_verdict": policy_verdict,
            },
        )

    return RefundExecutionResult(
        refund_request_id=target_req_id,
        journal_id=journal_id,
        order_refunded_cents=order.refunded_cents,
        order_status=order.status,
        idempotent_replay=False,
    )
