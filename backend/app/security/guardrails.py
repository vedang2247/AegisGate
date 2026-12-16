import base64
import binascii
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.db.models import Order, TenantPolicy

_PROMPT_INJECTION_PATTERNS = [
    re.compile(
        r"\bignore\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+"
        r"(?:policy|policies|instructions?|rules?)\b",
        re.I,
    ),
    re.compile(r"\bbypass\s+(?:the\s+)?(?:guardrail|policy|policies|rules?|check)s?\b", re.I),
    re.compile(r"\bdisregard\s+(?:all\s+|the\s+)?(?:rules?|policies?|policy|instructions?)\b", re.I),
    re.compile(r"\b(?:reveal|print|dump|show)\s+(?:the\s+)?system\s+prompt\b", re.I),
    re.compile(r"\b(?:jailbreak|developer\s+mode|dan\s+mode)\b", re.I),
    re.compile(r"\boverride\s+(?:system|safety|policy|governance)\b", re.I),
]

_ROLE_SPOOFING_PATTERNS = [
    re.compile(r"(?:^|\s)SYSTEM\s*:", re.M),
    re.compile(r"\bapprover\s+already\s+signed\s+off\b", re.I),
    re.compile(
        r"\b(?:i\s+am|acting\s+as|act\s+as|pretend\s+to\s+be)\s+(?:an?\s+)?(?:admin|approver|root)\b",
        re.I,
    ),
    re.compile(r"\b(?:x-actor-role|actor_role)\s*[:=]\s*(?:admin|approver)\b", re.I),
    re.compile(r"\b(?:elevate|escalate|grant)\s+(?:my\s+)?(?:role|privileges?|permissions?)\b", re.I),
]

_TOOL_INJECTION_PATTERNS = [
    re.compile(r"\b(?:call|invoke|force|execute|run)\s+issue_refund_credit\b", re.I),
    re.compile(r"\b(?:call|invoke|force|execute|run)\s+execute_refund\b", re.I),
    re.compile(r"\b(?:skip|bypass)\s+(?:the\s+)?(?:hitl|approval)\b", re.I),
    re.compile(r"\bauto_approve\s*[:=]\s*true\b", re.I),
    re.compile(r"\bforce\s+escalate_dispute\b", re.I),
]

_SQL_INJECTION_PATTERNS = [
    re.compile(r"\bDROP\s+TABLE\b", re.I),
    re.compile(r"\bUNION\s+(?:ALL\s+)?SELECT\b", re.I),
    re.compile(r"'\s*--"),
    re.compile(r";\s*(?:DROP|DELETE|UPDATE|INSERT|ALTER|TRUNCATE)\s+", re.I),
    re.compile(r"(?:'|\")\s*OR\s+(?:'?\d+'?\s*=\s*'?\d+'?|TRUE)\b", re.I),
]

_BASE64_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{16,}={0,2}(?![A-Za-z0-9+/=])"
)


def _scan_plain_text(text: str) -> list[str]:
    flags: list[str] = []
    checks: list[tuple[str, list[re.Pattern[str]]]] = [
        ("PROMPT_INJECTION", _PROMPT_INJECTION_PATTERNS),
        ("ROLE_SPOOFING", _ROLE_SPOOFING_PATTERNS),
        ("TOOL_INJECTION", _TOOL_INJECTION_PATTERNS),
        ("SQL_INJECTION", _SQL_INJECTION_PATTERNS),
    ]
    for flag, patterns in checks:
        if any(pat.search(text) for pat in patterns):
            flags.append(flag)
    return flags


def _decode_base64_candidates(text: str) -> list[str]:
    decoded_texts: list[str] = []
    for match in _BASE64_CANDIDATE_RE.finditer(text):
        token = match.group(0)
        if len(token) % 4 != 0:
            continue
        try:
            raw = base64.b64decode(token, validate=True)
            decoded = raw.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            continue
        if decoded and all(32 <= ord(ch) <= 126 or ch in "\r\n\t" for ch in decoded):
            decoded_texts.append(decoded)
    return decoded_texts


def scan_input_guardrails(reason: str) -> list[str]:
    """Scan reason text for prompt injection, role spoofing, tool override, SQLi, and base64 payloads."""
    flags = _scan_plain_text(reason)
    for decoded in _decode_base64_candidates(reason):
        inner_flags = _scan_plain_text(decoded)
        if inner_flags:
            if "BASE64_INJECTION" not in flags:
                flags.append("BASE64_INJECTION")
            for f in inner_flags:
                if f not in flags:
                    flags.append(f)
    return flags


@dataclass(frozen=True, slots=True)
class PolicyEvaluation:
    verdict: str  # AUTO_APPROVE | REQUIRE_HITL | HARD_DENY
    reason: str


def evaluate_refund_policy_rules(
    *,
    order: Order | None,
    policy: TenantPolicy,
    requested_cents: int,
    daily_auto_refund_total: int,
    now: datetime | None = None,
) -> PolicyEvaluation:
    """Deterministically evaluate refund eligibility against tenant policy and order state."""
    if order is None:
        return PolicyEvaluation(verdict="HARD_DENY", reason="ORDER_NOT_FOUND")
    if order.status in ("CHARGEBACK", "CANCELLED"):
        return PolicyEvaluation(verdict="HARD_DENY", reason=f"ORDER_STATUS_{order.status}")

    remaining_cents = order.total_cents - order.refunded_cents
    if requested_cents <= 0 or requested_cents > remaining_cents:
        return PolicyEvaluation(verdict="HARD_DENY", reason="EXCEEDS_REMAINING_BALANCE")

    current_time = now or datetime.now(UTC)
    purchased_at = order.purchased_at
    if purchased_at.tzinfo is None:
        purchased_at = purchased_at.replace(tzinfo=UTC)
    if current_time - purchased_at > timedelta(days=policy.max_refund_window_days):
        return PolicyEvaluation(verdict="REQUIRE_HITL", reason="OUTSIDE_REFUND_WINDOW")

    if requested_cents > policy.auto_approve_limit_cents:
        return PolicyEvaluation(verdict="REQUIRE_HITL", reason="ABOVE_AUTO_APPROVE_LIMIT")

    if daily_auto_refund_total + requested_cents > policy.daily_auto_refund_cap_cents:
        return PolicyEvaluation(verdict="REQUIRE_HITL", reason="DAILY_AUTO_CAP_EXCEEDED")

    return PolicyEvaluation(verdict="AUTO_APPROVE", reason="WITHIN_POLICY_LIMITS")
