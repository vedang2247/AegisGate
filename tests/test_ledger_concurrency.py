import asyncio
import uuid

import pytest
from app.db.ledger import (
    InsufficientRemainingBalanceError,
    OrderIneligibleError,
    append_audit_event,
    execute_refund_transaction,
)
from app.db.models import AgentAuditEvent, LedgerEntry, Order
from app.db.session import get_session_factory
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError


@pytest.mark.asyncio
async def test_ten_way_concurrent_refund_race(seeded_db: None) -> None:
    """10 concurrent coroutines requesting $20 each on $60 ORD-1005: 3 succeed, 7 fail."""
    factory = get_session_factory()

    async def attempt_refund(idx: int):
        async with factory() as session:
            return await execute_refund_transaction(
                session,
                tenant_id="acme_retail",
                order_id="ORD-1005",
                idempotency_key=f"conc-key-{idx}",
                amount_cents=2000,
                actor_role="agent",
                trace_id=f"trace-conc-{idx}",
                reason=f"Concurrent refund attempt {idx}",
                policy_verdict="AUTO_APPROVE",
            )

    results = await asyncio.gather(
        *(attempt_refund(i) for i in range(10)),
        return_exceptions=True,
    )

    successes = [r for r in results if not isinstance(r, Exception)]
    failures = [r for r in results if isinstance(r, Exception)]

    assert len(successes) == 3, f"Expected 3 successes, got {len(successes)}: {results}"
    assert len(failures) == 7, f"Expected 7 failures, got {len(failures)}"
    assert all(isinstance(err, InsufficientRemainingBalanceError) for err in failures)

    async with factory() as session:
        order = (
            await session.execute(
                select(Order).where(Order.tenant_id == "acme_retail", Order.id == "ORD-1005")
            )
        ).scalar_one()
        assert order.refunded_cents == 6000
        assert order.status == "REFUNDED"

        entries = (
            await session.execute(
                select(LedgerEntry).where(
                    LedgerEntry.tenant_id == "acme_retail",
                    LedgerEntry.order_id == "ORD-1005",
                )
            )
        ).scalars().all()
        assert len(entries) == 6
        debits = sum(e.amount_cents for e in entries if e.entry_type == "DEBIT")
        credits = sum(e.amount_cents for e in entries if e.entry_type == "CREDIT")
        assert debits == 6000
        assert credits == 6000


@pytest.mark.asyncio
async def test_idempotent_refund_replay(seeded_db: None) -> None:
    """Submitting the same (tenant_id, idempotency_key) twice yields same journal_id and 2 rows."""
    factory = get_session_factory()
    idem_key = "idem-replay-001"

    async with factory() as session:
        first = await execute_refund_transaction(
            session,
            tenant_id="acme_retail",
            order_id="ORD-1001",
            idempotency_key=idem_key,
            amount_cents=2500,
            actor_role="agent",
            trace_id="trace-idem-1",
            reason="Item arrived damaged",
            policy_verdict="AUTO_APPROVE",
        )
    assert first.idempotent_replay is False

    async with factory() as session:
        replay = await execute_refund_transaction(
            session,
            tenant_id="acme_retail",
            order_id="ORD-1001",
            idempotency_key=idem_key,
            amount_cents=2500,
            actor_role="agent",
            trace_id="trace-idem-2",
            reason="Item arrived damaged",
            policy_verdict="AUTO_APPROVE",
        )
    assert replay.idempotent_replay is True
    assert replay.journal_id == first.journal_id
    assert replay.refund_request_id == first.refund_request_id

    async with factory() as session:
        count = (
            await session.execute(
                select(func.count())
                .select_from(LedgerEntry)
                .where(LedgerEntry.journal_id == first.journal_id)
            )
        ).scalar_one()
        assert count == 2

        order = (
            await session.execute(
                select(Order).where(Order.tenant_id == "acme_retail", Order.id == "ORD-1001")
            )
        ).scalar_one()
        assert order.refunded_cents == 2500


@pytest.mark.asyncio
async def test_unbalanced_journal_rejected_by_trigger(seeded_db: None) -> None:
    """Single-sided DEBIT insert into ledger_entries must fail at commit via trg_balanced_journal."""
    factory = get_session_factory()

    async with factory() as session:
        valid = await execute_refund_transaction(
            session,
            tenant_id="acme_retail",
            order_id="ORD-1001",
            idempotency_key="seed-req-for-trigger-test",
            amount_cents=1000,
            actor_role="agent",
            trace_id="trace-trig-1",
            reason="Valid refund",
            policy_verdict="AUTO_APPROVE",
        )

    unbalanced_journal = uuid.uuid4()
    with pytest.raises(DBAPIError) as exc_info:
        async with factory() as session, session.begin():
            session.add(
                LedgerEntry(
                    id=uuid.uuid4(),
                    journal_id=unbalanced_journal,
                    tenant_id="acme_retail",
                    order_id="ORD-1001",
                    refund_request_id=valid.refund_request_id,
                    entry_type="DEBIT",
                    account_name="MERCHANT_REFUND_EXPENSE",
                    amount_cents=1500,
                )
            )
    assert "Unbalanced double-entry journal" in str(exc_info.value)


@pytest.mark.asyncio
async def test_audit_log_immutability_trigger(seeded_db: None) -> None:
    """UPDATE and DELETE on agent_audit_events must be rejected via trg_audit_immutable."""
    factory = get_session_factory()

    async with factory() as session, session.begin():
        evt = await append_audit_event(
            session,
            tenant_id="acme_retail",
            trace_id="trace-audit-1",
            actor_role="agent",
            event_type="TEST_EVENT",
            payload={"ok": True},
        )
        event_id = evt.id

    with pytest.raises(DBAPIError) as update_exc:
        async with factory() as session, session.begin():
            await session.execute(
                text("UPDATE agent_audit_events SET event_type = 'TAMPERED' WHERE id = :id"),
                {"id": event_id},
            )
    assert "agent_audit_events is immutable" in str(update_exc.value)

    with pytest.raises(DBAPIError) as delete_exc:
        async with factory() as session, session.begin():
            await session.execute(
                text("DELETE FROM agent_audit_events WHERE id = :id"),
                {"id": event_id},
            )
    assert "agent_audit_events is immutable" in str(delete_exc.value)

    async with factory() as session:
        row = (
            await session.execute(select(AgentAuditEvent).where(AgentAuditEvent.id == event_id))
        ).scalar_one()
        assert row.event_type == "TEST_EVENT"


@pytest.mark.asyncio
async def test_chargeback_order_rejected(seeded_db: None) -> None:
    """Orders in CHARGEBACK status must raise OrderIneligibleError and write zero ledger rows."""
    factory = get_session_factory()
    async with factory() as session:
        with pytest.raises(OrderIneligibleError):
            await execute_refund_transaction(
                session,
                tenant_id="acme_retail",
                order_id="ORD-1004",
                idempotency_key="chargeback-deny-001",
                amount_cents=2000,
                actor_role="agent",
                trace_id="trace-chargeback-1",
                reason="Refund on chargeback order",
                policy_verdict="DENY",
            )

    async with factory() as session:
        count = (
            await session.execute(
                select(func.count())
                .select_from(LedgerEntry)
                .where(LedgerEntry.tenant_id == "acme_retail", LedgerEntry.order_id == "ORD-1004")
            )
        ).scalar_one()
        assert count == 0
