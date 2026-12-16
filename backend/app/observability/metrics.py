from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

AEGIS_REQUESTS_TOTAL = Counter(
    "aegis_requests_total",
    "Total HTTP requests handled by AegisGate",
    labelnames=["tenant_id", "method", "endpoint", "status_code"],
)

AEGIS_MCP_TOOL_CALLS_TOTAL = Counter(
    "aegis_mcp_tool_calls_total",
    "Total FastMCP tool invocations",
    labelnames=["tenant_id", "tool_name", "status"],
)

AEGIS_POLICY_DENIALS_TOTAL = Counter(
    "aegis_policy_denials_total",
    "Total policy and guardrail denials",
    labelnames=["tenant_id", "reason"],
)

AEGIS_HITL_PAUSES_TOTAL = Counter(
    "aegis_hitl_pauses_total",
    "Total workflow executions paused at HITL gate",
    labelnames=["tenant_id"],
)

AEGIS_TOOL_DURATION_SECONDS = Histogram(
    "aegis_tool_duration_seconds",
    "Duration of FastMCP tool calls in seconds",
    labelnames=["tenant_id", "tool_name"],
)


def expose_metrics() -> tuple[bytes, str]:
    """Return Prometheus text exposition payload and media type."""
    return generate_latest(), CONTENT_TYPE_LATEST
