import type {
  ApprovalTaskItem,
  AuthConfig,
  DisputeResponse,
  LedgerResponse,
  TenantId,
  TraceResponse,
} from "./types";

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || "http://localhost:8000";

const TENANT_API_KEYS: Record<TenantId, string> = {
  acme_retail: "acme-dev-key",
  globex_saas: "globex-dev-key",
};

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

function buildHeaders(auth: AuthConfig, extra?: Record<string, string>): HeadersInit {
  return {
    "Content-Type": "application/json",
    "X-Tenant-ID": auth.tenantId,
    "X-API-Key": TENANT_API_KEYS[auth.tenantId],
    "X-Actor-Role": auth.actorRole,
    ...extra,
  };
}

async function requestJson<T>(path: string, init: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, init);
  if (!response.ok) {
    let detail = response.statusText;
    try {
      const errBody = (await response.json()) as { detail?: string };
      if (errBody.detail) {
        detail = errBody.detail;
      }
    } catch {
      // Fallback to statusText when body is not JSON
    }
    throw new ApiError(response.status, `${response.status} ${detail}`);
  }
  return (await response.json()) as T;
}

export async function fetchLedger(auth: AuthConfig): Promise<LedgerResponse> {
  return requestJson<LedgerResponse>("/api/v1/ledger", {
    method: "GET",
    headers: buildHeaders(auth),
  });
}

export async function fetchApprovals(auth: AuthConfig): Promise<{ approvals: ApprovalTaskItem[] }> {
  return requestJson<{ approvals: ApprovalTaskItem[] }>("/api/v1/approvals", {
    method: "GET",
    headers: buildHeaders(auth),
  });
}

export async function submitDispute(
  auth: AuthConfig,
  payload: {
    order_id: string;
    requested_cents: number;
    reason: string;
    idempotency_key: string;
  },
): Promise<DisputeResponse> {
  return requestJson<DisputeResponse>("/api/v1/disputes", {
    method: "POST",
    headers: buildHeaders(auth, { "Idempotency-Key": payload.idempotency_key }),
    body: JSON.stringify({
      order_id: payload.order_id,
      requested_cents: payload.requested_cents,
      reason: payload.reason,
    }),
  });
}

export async function decideApproval(
  auth: AuthConfig,
  approvalId: string,
  approved: boolean,
  decisionNote: string,
): Promise<{ status: string; journal_id: string | null; trace_id: string }> {
  return requestJson<{ status: string; journal_id: string | null; trace_id: string }>(
    `/api/v1/approvals/${approvalId}/decision`,
    {
      method: "POST",
      headers: buildHeaders(auth),
      body: JSON.stringify({ approved, decision_note: decisionNote }),
    },
  );
}

export async function fetchTrace(auth: AuthConfig, traceId: string): Promise<TraceResponse> {
  return requestJson<TraceResponse>(`/api/v1/traces/${traceId}`, {
    method: "GET",
    headers: buildHeaders(auth),
  });
}
