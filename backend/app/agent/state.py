from typing import Any, TypedDict


class AegisState(TypedDict, total=False):
    tenant_id: str
    actor_role: str
    refund_request_id: str
    order_id: str
    idempotency_key: str
    trace_id: str
    requested_cents: int
    reason: str

    guardrail_flags: list[str]
    order_snapshot: dict[str, Any] | None
    daily_auto_total_cents: int
    policy_verdict: str
    escalation_reason: str
    approval_task_id: str | None
    hitl_decision: dict[str, Any] | None
    final_status: str
    journal_id: str | None
    summary: str
