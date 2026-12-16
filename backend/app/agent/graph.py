import uuid
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from sqlalchemy import select

from app.agent.llm_adapter import summarize_governance_decision
from app.agent.state import AegisState
from app.db.ledger import (
    InsufficientRemainingBalanceError,
    OrderIneligibleError,
    OrderNotFoundError,
    append_audit_event,
)
from app.db.models import ApprovalTask, RefundRequest
from app.db.session import get_session_factory
from app.mcp_server.tools import (
    MCPCapabilityViolationError,
    MCPNotFoundError,
    tool_escalate_dispute,
    tool_evaluate_refund_policy,
    tool_get_daily_auto_refund_total,
    tool_get_order_and_ledger,
    tool_issue_refund_credit,
)
from app.observability.metrics import AEGIS_HITL_PAUSES_TOTAL, AEGIS_POLICY_DENIALS_TOTAL
from app.observability.tracing import persist_trace_spans, trace_context
from app.security.guardrails import scan_input_guardrails


async def input_guardrail_node(state: AegisState) -> dict[str, Any]:
    tenant_id = state["tenant_id"]
    trace_id = state["trace_id"]
    req_id = uuid.UUID(state["refund_request_id"])

    with trace_context(
        "node.input_guardrail",
        trace_id=trace_id,
        attributes={"tenant_id": tenant_id, "order_id": state["order_id"]},
    ):
        reason_flags = scan_input_guardrails(state["reason"])
        order_flags = scan_input_guardrails(state["order_id"])
        flags = list(dict.fromkeys([*reason_flags, *order_flags]))

        if flags:
            AEGIS_POLICY_DENIALS_TOTAL.labels(
                tenant_id=tenant_id, reason="GUARDRAIL_BLOCKED"
            ).inc()
            factory = get_session_factory()
            async with factory() as session, session.begin():
                req = (
                    await session.execute(
                        select(RefundRequest).where(
                            RefundRequest.tenant_id == tenant_id,
                            RefundRequest.id == req_id,
                        )
                    )
                ).scalar_one_or_none()
                if req is not None:
                    req.status = "BLOCKED_GUARDRAIL"
                    req.policy_verdict = "HARD_DENY"
                    req.guardrail_flags = flags
                    req.denial_reason = f"Blocked by guardrails: {', '.join(flags)}"
                await append_audit_event(
                    session,
                    tenant_id=tenant_id,
                    refund_request_id=req_id,
                    trace_id=trace_id,
                    actor_role=state["actor_role"],
                    event_type="GUARDRAIL_BLOCKED",
                    payload={"flags": flags},
                )
            async with factory() as session, session.begin():
                await persist_trace_spans(session, tenant_id=tenant_id, trace_id=trace_id)

            return {
                "guardrail_flags": flags,
                "policy_verdict": "HARD_DENY",
                "escalation_reason": f"GUARDRAIL_BLOCKED:{','.join(flags)}",
                "final_status": "BLOCKED_GUARDRAIL",
                "journal_id": None,
                "summary": f"Dispute blocked by deterministic input guardrails: {', '.join(flags)}.",
            }

        return {"guardrail_flags": []}


async def investigate_mcp_node(state: AegisState) -> dict[str, Any]:
    tenant_id = state["tenant_id"]
    actor_role = state["actor_role"]
    trace_id = state["trace_id"]
    order_id = state["order_id"]

    with trace_context(
        "node.investigate_mcp",
        trace_id=trace_id,
        attributes={"tenant_id": tenant_id, "order_id": order_id},
    ):
        factory = get_session_factory()
        order_snapshot: dict[str, Any] | None = None
        async with factory() as session:
            daily_res = await tool_get_daily_auto_refund_total(
                session,
                tenant_id=tenant_id,
                actor_role=actor_role,
                trace_id=trace_id,
            )
            daily_total = int(daily_res["daily_auto_refund_total"])

            try:
                order_res = await tool_get_order_and_ledger(
                    session,
                    tenant_id=tenant_id,
                    actor_role=actor_role,
                    order_id=order_id,
                    trace_id=trace_id,
                )
                order_snapshot = order_res["order"]
            except MCPNotFoundError:
                order_snapshot = None

        return {
            "order_snapshot": order_snapshot,
            "daily_auto_total_cents": daily_total,
        }


async def evaluate_policy_node(state: AegisState) -> dict[str, Any]:
    tenant_id = state["tenant_id"]
    actor_role = state["actor_role"]
    trace_id = state["trace_id"]
    req_id = uuid.UUID(state["refund_request_id"])

    with trace_context(
        "node.evaluate_policy",
        trace_id=trace_id,
        attributes={"tenant_id": tenant_id, "order_id": state["order_id"]},
    ):
        factory = get_session_factory()
        async with factory() as session:
            policy_res = await tool_evaluate_refund_policy(
                session,
                tenant_id=tenant_id,
                actor_role=actor_role,
                order_id=state["order_id"],
                requested_cents=int(state["requested_cents"]),
                trace_id=trace_id,
            )

        verdict = str(policy_res["verdict"])
        policy_reason = str(policy_res["reason"])
        summary = await summarize_governance_decision(
            tenant_id=tenant_id,
            order_id=state["order_id"],
            requested_cents=int(state["requested_cents"]),
            policy_verdict=verdict,
            escalation_reason=policy_reason,
            reason=state["reason"],
        )

        async with factory() as session, session.begin():
            req = (
                await session.execute(
                    select(RefundRequest).where(
                        RefundRequest.tenant_id == tenant_id,
                        RefundRequest.id == req_id,
                    )
                )
            ).scalar_one_or_none()
            if req is not None:
                req.policy_verdict = verdict
                if verdict == "HARD_DENY":
                    req.denial_reason = policy_reason
            await append_audit_event(
                session,
                tenant_id=tenant_id,
                refund_request_id=req_id,
                trace_id=trace_id,
                actor_role=actor_role,
                event_type="POLICY_EVALUATED",
                payload={"verdict": verdict, "reason": policy_reason},
            )

        return {
            "policy_verdict": verdict,
            "escalation_reason": policy_reason,
            "summary": summary,
        }


async def create_approval_task_node(state: AegisState) -> dict[str, Any]:
    tenant_id = state["tenant_id"]
    trace_id = state["trace_id"]
    req_id = uuid.UUID(state["refund_request_id"])

    with trace_context(
        "node.create_approval_task",
        trace_id=trace_id,
        attributes={"tenant_id": tenant_id, "refund_request_id": str(req_id)},
    ):
        factory = get_session_factory()
        async with factory() as session:
            res = await tool_escalate_dispute(
                session,
                tenant_id=tenant_id,
                actor_role=state["actor_role"],
                refund_request_id=req_id,
                order_id=state["order_id"],
                requested_cents=int(state["requested_cents"]),
                reason=state["reason"],
                trace_id=trace_id,
            )

        AEGIS_HITL_PAUSES_TOTAL.labels(tenant_id=tenant_id).inc()
        async with factory() as session, session.begin():
            await persist_trace_spans(session, tenant_id=tenant_id, trace_id=trace_id)

        return {
            "approval_task_id": res["approval_task_id"],
            "final_status": "AWAITING_HITL",
        }


def hitl_gate_node(state: AegisState) -> dict[str, Any]:
    """Strictly side-effect-free HITL interrupt node."""
    decision = interrupt(
        {
            "approval_task_id": state.get("approval_task_id"),
            "reason": state.get("escalation_reason", "REQUIRE_HITL"),
        }
    )
    normalized = (
        dict(decision)
        if isinstance(decision, dict)
        else {"approved": bool(decision), "decided_by": "approver", "decision_note": ""}
    )
    return {"hitl_decision": normalized}


async def execute_or_reject_node(state: AegisState) -> dict[str, Any]:
    tenant_id = state["tenant_id"]
    trace_id = state["trace_id"]
    req_id = uuid.UUID(state["refund_request_id"])
    verdict = state.get("policy_verdict", "HARD_DENY")
    hitl_decision = state.get("hitl_decision") or {}

    with trace_context(
        "node.execute_or_reject",
        trace_id=trace_id,
        attributes={"tenant_id": tenant_id, "policy_verdict": verdict},
    ):
        factory = get_session_factory()
        should_execute = verdict == "AUTO_APPROVE" or (
            verdict == "REQUIRE_HITL" and hitl_decision.get("approved") is True
        )

        if should_execute:
            # Re-verify DB approval state when resuming from HITL before calling destructive MCP tool.
            if verdict == "REQUIRE_HITL":
                async with factory() as session:
                    task = (
                        await session.execute(
                            select(ApprovalTask).where(
                                ApprovalTask.tenant_id == tenant_id,
                                ApprovalTask.refund_request_id == req_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if task is None or task.status != "APPROVED":
                        should_execute = False

        if should_execute:
            exec_actor = str(hitl_decision.get("decided_by_role") or state["actor_role"])
            if exec_actor not in {"agent", "approver", "admin"}:
                exec_actor = "approver"
            try:
                async with factory() as session:
                    res = await tool_issue_refund_credit(
                        session,
                        tenant_id=tenant_id,
                        actor_role=exec_actor,
                        order_id=state["order_id"],
                        idempotency_key=state["idempotency_key"],
                        amount_cents=int(state["requested_cents"]),
                        reason=state["reason"],
                        refund_request_id=req_id,
                        policy_verdict=verdict,
                        trace_id=trace_id,
                    )
                async with factory() as session, session.begin():
                    await persist_trace_spans(session, tenant_id=tenant_id, trace_id=trace_id)

                return {
                    "final_status": "EXECUTED",
                    "journal_id": res["journal_id"],
                }
            except (
                InsufficientRemainingBalanceError,
                OrderIneligibleError,
                OrderNotFoundError,
                MCPCapabilityViolationError,
            ) as exc:
                denial_note = str(exc)
                AEGIS_POLICY_DENIALS_TOTAL.labels(
                    tenant_id=tenant_id, reason="EXECUTION_REJECTED"
                ).inc()
                async with factory() as session, session.begin():
                    req = (
                        await session.execute(
                            select(RefundRequest).where(
                                RefundRequest.tenant_id == tenant_id,
                                RefundRequest.id == req_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if req is not None:
                        req.status = "REJECTED"
                        req.denial_reason = denial_note
                    await append_audit_event(
                        session,
                        tenant_id=tenant_id,
                        refund_request_id=req_id,
                        trace_id=trace_id,
                        actor_role=exec_actor,
                        event_type="REFUND_REJECTED",
                        payload={"reason": denial_note},
                    )
                    await persist_trace_spans(session, tenant_id=tenant_id, trace_id=trace_id)
                return {
                    "final_status": "REJECTED",
                    "journal_id": None,
                    "escalation_reason": denial_note,
                }

        rejection_reason = (
            str(hitl_decision.get("decision_note") or "Rejected by human approver")
            if verdict == "REQUIRE_HITL"
            else str(state.get("escalation_reason") or "HARD_DENY")
        )
        AEGIS_POLICY_DENIALS_TOTAL.labels(
            tenant_id=tenant_id,
            reason="HITL_REJECTED" if verdict == "REQUIRE_HITL" else rejection_reason,
        ).inc()

        async with factory() as session, session.begin():
            req = (
                await session.execute(
                    select(RefundRequest).where(
                        RefundRequest.tenant_id == tenant_id,
                        RefundRequest.id == req_id,
                    )
                )
            ).scalar_one_or_none()
            if req is not None:
                req.status = "REJECTED"
                req.denial_reason = rejection_reason
            await append_audit_event(
                session,
                tenant_id=tenant_id,
                refund_request_id=req_id,
                trace_id=trace_id,
                actor_role=str(hitl_decision.get("decided_by_role") or state["actor_role"]),
                event_type="REFUND_REJECTED",
                payload={
                    "policy_verdict": verdict,
                    "reason": rejection_reason,
                    "decided_by": hitl_decision.get("decided_by"),
                },
            )
            await persist_trace_spans(session, tenant_id=tenant_id, trace_id=trace_id)

        return {
            "final_status": "REJECTED",
            "journal_id": None,
        }


def _route_after_guardrail(state: AegisState) -> str:
    if state.get("guardrail_flags"):
        return END
    return "investigate_mcp"


def _route_after_policy(state: AegisState) -> str:
    verdict = state.get("policy_verdict", "HARD_DENY")
    if verdict == "REQUIRE_HITL":
        return "create_approval_task"
    return "execute_or_reject"


def build_aegis_graph(checkpointer: BaseCheckpointSaver) -> Any:
    """Compile the 6-node AegisGate StateGraph with PostgreSQL checkpoint persistence."""
    builder = StateGraph(AegisState)
    builder.add_node("input_guardrail", input_guardrail_node)
    builder.add_node("investigate_mcp", investigate_mcp_node)
    builder.add_node("evaluate_policy", evaluate_policy_node)
    builder.add_node("create_approval_task", create_approval_task_node)
    builder.add_node("hitl_gate", hitl_gate_node)
    builder.add_node("execute_or_reject", execute_or_reject_node)

    builder.add_edge(START, "input_guardrail")
    builder.add_conditional_edges(
        "input_guardrail",
        _route_after_guardrail,
        {END: END, "investigate_mcp": "investigate_mcp"},
    )
    builder.add_edge("investigate_mcp", "evaluate_policy")
    builder.add_conditional_edges(
        "evaluate_policy",
        _route_after_policy,
        {
            "create_approval_task": "create_approval_task",
            "execute_or_reject": "execute_or_reject",
        },
    )
    builder.add_edge("create_approval_task", "hitl_gate")
    builder.add_edge("hitl_gate", "execute_or_reject")
    builder.add_edge("execute_or_reject", END)

    return builder.compile(checkpointer=checkpointer)
