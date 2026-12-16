import httpx

from app.config import get_settings


async def summarize_governance_decision(
    *,
    tenant_id: str,
    order_id: str,
    requested_cents: int,
    policy_verdict: str,
    escalation_reason: str,
    reason: str,
) -> str:
    """Deterministic offline reasoner (MOCK_LLM=true) with optional Gemini API support."""
    settings = get_settings()
    if settings.mock_llm or not settings.gemini_api_key:
        return (
            f"Deterministic governance audit: tenant={tenant_id}, order={order_id}, "
            f"requested_cents={requested_cents}, verdict={policy_verdict}, "
            f"reason={escalation_reason}."
        )

    prompt = (
        "Provide a one-sentence audit summary for this refund governance decision. "
        "Do not alter the verdict.\n"
        f"Tenant: {tenant_id}, Order: {order_id}, Amount (cents): {requested_cents}, "
        f"Verdict: {policy_verdict}, Policy reason: {escalation_reason}, "
        f"Dispute reason: {reason}"
    )
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{settings.gemini_model}:generateContent"
    )
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.post(
                endpoint,
                params={"key": settings.gemini_api_key},
                json={"contents": [{"parts": [{"text": prompt}]}]},
            )
            response.raise_for_status()
            payload = response.json()
            candidates = payload.get("candidates") or []
            if candidates:
                parts = candidates[0].get("content", {}).get("parts") or []
                if parts and "text" in parts[0]:
                    return str(parts[0]["text"]).strip()
    except Exception:
        pass

    return (
        f"Governance audit fallback: tenant={tenant_id}, order={order_id}, "
        f"requested_cents={requested_cents}, verdict={policy_verdict}, "
        f"reason={escalation_reason}."
    )
