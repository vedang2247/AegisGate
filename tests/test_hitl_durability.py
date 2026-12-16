import uuid

import pytest
from app.agent.graph import build_aegis_graph
from app.config import get_settings
from app.db.models import ApprovalTask, LedgerEntry, Order, RefundRequest
from app.db.session import get_session_factory
from app.observability.tracing import new_trace_id
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import func, select


@pytest.mark.asyncio
async def test_hitl_pause_survives_graph_restart_and_approves(seeded_db: None) -> None:
    """Pause $120 refund at hitl_gate, recompile brand-new graph, and resume to EXECUTED."""
    settings = get_settings()
    tenant_id = "globex_saas"
    order_id = "GLX-2001"  # $150 total, auto_approve_limit_cents = 3000 ($30)
    refund_request_id = uuid.uuid4()
    trace_id = new_trace_id()
    thread_id = f"{tenant_id}:{refund_request_id}"
    config = {"configurable": {"thread_id": thread_id}}

    factory = get_session_factory()
    async with factory() as session, session.begin():
        session.add(
            RefundRequest(
                id=refund_request_id,
                tenant_id=tenant_id,
                order_id=order_id,
                idempotency_key="hitl-approve-120",
                requested_cents=12000,
                reason="Enterprise seat downgrade prorated refund",
                actor_role="agent",
                status="PENDING",
                guardrail_flags=[],
                trace_id=trace_id,
            )
        )

    initial_state = {
        "tenant_id": tenant_id,
        "actor_role": "agent",
        "refund_request_id": str(refund_request_id),
        "order_id": order_id,
        "idempotency_key": "hitl-approve-120",
        "trace_id": trace_id,
        "requested_cents": 12000,
        "reason": "Enterprise seat downgrade prorated refund",
    }

    # First graph instance: run until hitl_gate interrupt, then tear down pool/graph completely.
    async with AsyncConnectionPool(
        conninfo=settings.checkpoint_database_url,
        min_size=1,
        max_size=4,
        kwargs={"autocommit": True, "row_factory": dict_row},
    ) as pool_1:
        checkpointer_1 = AsyncPostgresSaver(pool_1)
        await checkpointer_1.setup()
        graph_1 = build_aegis_graph(checkpointer_1)
        paused = await graph_1.ainvoke(initial_state, config=config)

    assert "__interrupt__" in paused

    async with factory() as session:
        req = (
            await session.execute(
                select(RefundRequest).where(RefundRequest.id == refund_request_id)
            )
        ).scalar_one()
        assert req.status == "AWAITING_HITL"

        tasks = (
            await session.execute(
                select(ApprovalTask).where(
                    ApprovalTask.tenant_id == tenant_id,
                    ApprovalTask.refund_request_id == refund_request_id,
                )
            )
        ).scalars().all()
        assert len(tasks) == 1
        assert tasks[0].status == "PENDING"
        approval_task_id = tasks[0].id

    # Mark ApprovalTask APPROVED in DB (simulating /approvals/{id}/decision)
    async with factory() as session, session.begin():
        task = await session.get(ApprovalTask, approval_task_id)
        assert task is not None
        task.status = "APPROVED"
        task.decided_by_role = "approver"
        task.decision_note = "Verified"

    # Second brand-new graph instance against same Postgres checkpointer (simulated restart).
    async with AsyncConnectionPool(
        conninfo=settings.checkpoint_database_url,
        min_size=1,
        max_size=4,
        kwargs={"autocommit": True, "row_factory": dict_row},
    ) as pool_2:
        checkpointer_2 = AsyncPostgresSaver(pool_2)
        await checkpointer_2.setup()
        graph_2 = build_aegis_graph(checkpointer_2)
        resumed = await graph_2.ainvoke(
            Command(
                resume={
                    "approved": True,
                    "decided_by": "ops_lead",
                    "decision_note": "Verified",
                }
            ),
            config=config,
        )

    assert resumed["final_status"] == "EXECUTED"
    assert resumed["journal_id"] is not None

    async with factory() as session:
        task_count = (
            await session.execute(
                select(func.count())
                .select_from(ApprovalTask)
                .where(ApprovalTask.refund_request_id == refund_request_id)
            )
        ).scalar_one()
        assert task_count == 1

        entries = (
            await session.execute(
                select(LedgerEntry).where(LedgerEntry.refund_request_id == refund_request_id)
            )
        ).scalars().all()
        assert len(entries) == 2
        assert sum(e.amount_cents for e in entries if e.entry_type == "DEBIT") == 12000
        assert sum(e.amount_cents for e in entries if e.entry_type == "CREDIT") == 12000

        order = (
            await session.execute(
                select(Order).where(Order.tenant_id == tenant_id, Order.id == order_id)
            )
        ).scalar_one()
        assert order.refunded_cents == 12000
        assert order.status == "PARTIALLY_REFUNDED"


@pytest.mark.asyncio
async def test_hitl_rejected_resume_writes_zero_ledger_rows(seeded_db: None) -> None:
    """Resuming a paused HITL task with approved=False marks REJECTED with zero ledger rows."""
    settings = get_settings()
    tenant_id = "acme_retail"
    order_id = "ORD-1001"
    refund_request_id = uuid.uuid4()
    trace_id = new_trace_id()
    thread_id = f"{tenant_id}:{refund_request_id}"
    config = {"configurable": {"thread_id": thread_id}}

    factory = get_session_factory()
    async with factory() as session, session.begin():
        session.add(
            RefundRequest(
                id=refund_request_id,
                tenant_id=tenant_id,
                order_id=order_id,
                idempotency_key="hitl-reject-80",
                requested_cents=8000,
                reason="Customer requested $80 partial refund",
                actor_role="agent",
                status="PENDING",
                guardrail_flags=[],
                trace_id=trace_id,
            )
        )

    initial_state = {
        "tenant_id": tenant_id,
        "actor_role": "agent",
        "refund_request_id": str(refund_request_id),
        "order_id": order_id,
        "idempotency_key": "hitl-reject-80",
        "trace_id": trace_id,
        "requested_cents": 8000,
        "reason": "Customer requested $80 partial refund",
    }

    async with AsyncConnectionPool(
        conninfo=settings.checkpoint_database_url,
        min_size=1,
        max_size=4,
        kwargs={"autocommit": True, "row_factory": dict_row},
    ) as pool:
        checkpointer = AsyncPostgresSaver(pool)
        await checkpointer.setup()
        graph = build_aegis_graph(checkpointer)
        paused = await graph.ainvoke(initial_state, config=config)
        assert "__interrupt__" in paused

        async with factory() as session, session.begin():
            task = (
                await session.execute(
                    select(ApprovalTask).where(ApprovalTask.refund_request_id == refund_request_id)
                )
            ).scalar_one()
            task.status = "REJECTED"
            task.decided_by_role = "approver"
            task.decision_note = "Insufficient return proof"

        resumed = await graph.ainvoke(
            Command(
                resume={
                    "approved": False,
                    "decided_by": "ops_lead",
                    "decision_note": "Insufficient return proof",
                }
            ),
            config=config,
        )

    assert resumed["final_status"] == "REJECTED"
    assert resumed["journal_id"] is None

    async with factory() as session:
        req = (
            await session.execute(
                select(RefundRequest).where(RefundRequest.id == refund_request_id)
            )
        ).scalar_one()
        assert req.status == "REJECTED"

        ledger_count = (
            await session.execute(
                select(func.count())
                .select_from(LedgerEntry)
                .where(LedgerEntry.refund_request_id == refund_request_id)
            )
        ).scalar_one()
        assert ledger_count == 0
