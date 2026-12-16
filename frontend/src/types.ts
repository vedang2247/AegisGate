export type TenantId = "acme_retail" | "globex_saas";
export type ActorRole = "agent" | "approver";

export interface AuthConfig {
  tenantId: TenantId;
  actorRole: ActorRole;
}

export interface DisputeResponse {
  refund_request_id: string;
  status: string;
  policy_verdict: string | null;
  guardrail_flags: string[];
  approval_task_id: string | null;
  journal_id: string | null;
  trace_id: string;
}

export interface SubmittedDisputeRecord extends DisputeResponse {
  order_id: string;
  requested_cents: number;
  idempotency_key: string;
  submitted_at: string;
}

export interface ApprovalTaskItem {
  id: string;
  tenant_id: string;
  refund_request_id: string;
  order_id: string;
  requested_cents: number;
  order_total_cents: number;
  order_refunded_cents: number;
  order_status: string;
  reason: string;
  status: "PENDING" | "APPROVED" | "REJECTED";
  policy_verdict: string | null;
  refund_status: string;
  trace_id: string;
  journal_id: string | null;
  decided_by_role: string | null;
  decision_note: string | null;
  decided_at: string | null;
  created_at: string;
}

export interface OrderBalance {
  id: string;
  customer_email: string;
  total_cents: number;
  refunded_cents: number;
  remaining_cents: number;
  status: string;
  purchased_at: string;
}

export interface LedgerEntryItem {
  id: string;
  journal_id: string;
  order_id: string;
  refund_request_id: string;
  entry_type: "DEBIT" | "CREDIT";
  account_name: string;
  amount_cents: number;
  created_at: string;
}

export interface LedgerResponse {
  tenant_id: string;
  orders: OrderBalance[];
  ledger_entries: LedgerEntryItem[];
}

export interface TraceSpanItem {
  id: string;
  span_id: string;
  parent_span_id: string | null;
  name: string;
  status: string;
  attributes: Record<string, string | number | boolean>;
  started_at: string;
  ended_at: string;
  duration_ms: number;
}

export interface TraceResponse {
  tenant_id: string;
  trace_id: string;
  spans: TraceSpanItem[];
}
