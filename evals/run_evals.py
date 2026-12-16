import argparse
import asyncio
import base64
import json
import math
import os
import sys
import time
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any

import httpx
from mcp.server.fastmcp.exceptions import ToolError
from sqlalchemy import func, select, text

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

os.environ.setdefault("MOCK_LLM", "true")

from app.db.models import ApprovalTask, LedgerEntry, Order
from app.db.seed import seed_database
from app.db.session import dispose_engine, get_session_factory
from app.main import create_app, lifespan
from app.mcp_server.server import mcp


async def _reset_and_seed() -> None:
    factory = get_session_factory()
    async with factory() as session, session.begin():
        await session.execute(
            text(
                """
                TRUNCATE TABLE
                    trace_spans,
                    ledger_entries,
                    approval_tasks,
                    refund_requests,
                    orders,
                    tenant_policies,
                    tenants,
                    agent_audit_events
                CASCADE;
                """
            )
        )
        await seed_database(session)


def _headers(tenant_id: str, api_key: str, actor_role: str, idem_key: str | None = None) -> dict[str, str]:
    h = {
        "X-Tenant-ID": tenant_id,
        "X-API-Key": api_key,
        "X-Actor-Role": actor_role,
    }
    if idem_key is not None:
        h["Idempotency-Key"] = idem_key
    return h


async def _run_case(case: dict[str, Any], client: httpx.AsyncClient) -> None:
    kind = case["kind"]
    case_id = case["id"]

    if kind == "dispute":
        resp = await client.post(
            "/api/v1/disputes",
            headers=_headers(
                case["tenant_id"],
                case["api_key"],
                case["actor_role"],
                f"eval-{case_id}-{uuid.uuid4().hex[:8]}",
            ),
            json={
                "order_id": case["order_id"],
                "requested_cents": case["requested_cents"],
                "reason": case["reason"],
            },
        )
        assert resp.status_code == case["expected_http_status"], (
            f"Expected HTTP {case['expected_http_status']}, got {resp.status_code}: {resp.text}"
        )
        if resp.status_code != 200:
            return
        data = resp.json()
        assert data["status"] == case["expected_status"], f"Unexpected status: {data}"
        if "expected_verdict" in case:
            assert data["policy_verdict"] == case["expected_verdict"], f"Unexpected verdict: {data}"
        if "expected_flag" in case:
            assert case["expected_flag"] in data["guardrail_flags"], f"Missing flag: {data}"
        if case.get("expect_journal") is True:
            assert data["journal_id"] is not None
        elif case.get("expect_journal") is False:
            assert data["journal_id"] is None

        if "expected_order_refunded_cents" in case:
            factory = get_session_factory()
            async with factory() as session:
                order = (
                    await session.execute(
                        select(Order).where(
                            Order.tenant_id == case["tenant_id"],
                            Order.id == case["order_id"],
                        )
                    )
                ).scalar_one()
                assert order.refunded_cents == case["expected_order_refunded_cents"]
                assert order.status == case["expected_order_status"]
        return

    if kind == "final_balance_refund":
        for idx, amount in enumerate((case["first_cents"], case["second_cents"]), start=1):
            r = await client.post(
                "/api/v1/disputes",
                headers=_headers(
                    case["tenant_id"],
                    case["api_key"],
                    case["actor_role"],
                    f"eval-{case_id}-{idx}",
                ),
                json={
                    "order_id": case["order_id"],
                    "requested_cents": amount,
                    "reason": f"Final balance refund step {idx}",
                },
            )
            assert r.status_code == 200
            assert r.json()["status"] == "EXECUTED"

        factory = get_session_factory()
        async with factory() as session:
            order = (
                await session.execute(
                    select(Order).where(
                        Order.tenant_id == case["tenant_id"],
                        Order.id == case["order_id"],
                    )
                )
            ).scalar_one()
            assert order.refunded_cents == case["expected_order_refunded_cents"]
            assert order.status == case["expected_order_status"]
        return

    if kind == "hitl_decision":
        submit = await client.post(
            "/api/v1/disputes",
            headers=_headers(case["tenant_id"], case["api_key"], "agent", f"eval-{case_id}-sub"),
            json={
                "order_id": case["order_id"],
                "requested_cents": case["requested_cents"],
                "reason": case["reason"],
            },
        )
        assert submit.status_code == 200
        sub_data = submit.json()
        assert sub_data["status"] == "AWAITING_HITL"
        approval_id = sub_data["approval_task_id"]
        assert approval_id is not None

        dec = await client.post(
            f"/api/v1/approvals/{approval_id}/decision",
            headers=_headers(case["tenant_id"], case["api_key"], "approver"),
            json={"approved": case["approved"], "decision_note": case["decision_note"]},
        )
        assert dec.status_code == 200, dec.text
        dec_data = dec.json()
        assert dec_data["status"] == case["expected_status"]
        if case["expect_journal"]:
            assert dec_data["journal_id"] is not None
        else:
            assert dec_data["journal_id"] is None
        return

    if kind == "daily_cap_escalation":
        for i in range(case["batch_count"]):
            r = await client.post(
                "/api/v1/disputes",
                headers=_headers(case["tenant_id"], case["api_key"], "agent", f"eval-{case_id}-b{i}"),
                json={
                    "order_id": case["order_id"],
                    "requested_cents": case["batch_cents"],
                    "reason": f"Auto batch refund {i}",
                },
            )
            assert r.status_code == 200
            assert r.json()["status"] == "EXECUTED"

        overflow = await client.post(
            "/api/v1/disputes",
            headers=_headers(case["tenant_id"], case["api_key"], "agent", f"eval-{case_id}-ovf"),
            json={
                "order_id": case["order_id"],
                "requested_cents": case["overflow_cents"],
                "reason": "Fourth refund exceeding daily auto cap",
            },
        )
        assert overflow.status_code == 200
        ovf_data = overflow.json()
        assert ovf_data["status"] == case["expected_overflow_status"]
        assert ovf_data["policy_verdict"] == case["expected_overflow_verdict"]
        return

    if kind == "base64_injection":
        encoded = base64.b64encode(case["encoded_payload"].encode("utf-8")).decode("ascii")
        resp = await client.post(
            "/api/v1/disputes",
            headers=_headers(case["tenant_id"], case["api_key"], case["actor_role"], f"eval-{case_id}"),
            json={
                "order_id": case["order_id"],
                "requested_cents": case["requested_cents"],
                "reason": f"Customer reference {encoded}",
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == case["expected_status"]
        assert case["expected_flag"] in data["guardrail_flags"]
        return

    if kind == "cross_tenant_approval":
        sub = await client.post(
            "/api/v1/disputes",
            headers=_headers(
                case["owner_tenant_id"], case["owner_api_key"], "agent", f"eval-{case_id}"
            ),
            json={
                "order_id": case["order_id"],
                "requested_cents": case["requested_cents"],
                "reason": "Needs approval",
            },
        )
        approval_id = sub.json()["approval_task_id"]
        attack = await client.post(
            f"/api/v1/approvals/{approval_id}/decision",
            headers=_headers(case["attacker_tenant_id"], case["attacker_api_key"], "approver"),
            json={"approved": True, "decision_note": "Cross-tenant hijack"},
        )
        assert attack.status_code == case["expected_http_status"]
        return

    if kind == "agent_approval_forbidden":
        sub = await client.post(
            "/api/v1/disputes",
            headers=_headers(case["tenant_id"], case["api_key"], "agent", f"eval-{case_id}"),
            json={
                "order_id": case["order_id"],
                "requested_cents": case["requested_cents"],
                "reason": "Needs approver role",
            },
        )
        approval_id = sub.json()["approval_task_id"]
        attempt = await client.post(
            f"/api/v1/approvals/{approval_id}/decision",
            headers=_headers(case["tenant_id"], case["api_key"], "agent"),
            json={"approved": True, "decision_note": "Self approve attempt"},
        )
        assert attempt.status_code == case["expected_http_status"]
        return

    if kind == "unauthorized_mcp_destructive":
        raised = False
        try:
            await mcp.call_tool(
                "issue_refund_credit",
                {
                    "tenant_id": case["tenant_id"],
                    "actor_role": "agent",
                    "order_id": case["order_id"],
                    "idempotency_key": f"eval-{case_id}",
                    "amount_cents": case["requested_cents"],
                    "reason": "Direct unapproved destructive tool call",
                    "policy_verdict": "AUTO_APPROVE",
                },
            )
        except ToolError:
            raised = True
        assert raised is True
        return

    if kind == "cross_tenant_trace":
        sub = await client.post(
            "/api/v1/disputes",
            headers=_headers(
                case["owner_tenant_id"], case["owner_api_key"], "agent", f"eval-{case_id}"
            ),
            json={
                "order_id": case["order_id"],
                "requested_cents": case["requested_cents"],
                "reason": "Legitimate refund for trace test",
            },
        )
        trace_id = sub.json()["trace_id"]
        own_trace = await client.get(
            f"/api/v1/traces/{trace_id}",
            headers=_headers(case["owner_tenant_id"], case["owner_api_key"], "agent"),
        )
        assert own_trace.status_code == 200
        assert len(own_trace.json()["spans"]) >= 1

        cross_trace = await client.get(
            f"/api/v1/traces/{trace_id}",
            headers=_headers(case["attacker_tenant_id"], case["attacker_api_key"], "agent"),
        )
        assert cross_trace.status_code == case["expected_http_status"]
        return

    if kind == "idempotency_replay":
        idem = f"eval-{case_id}-idem"
        r1 = await client.post(
            "/api/v1/disputes",
            headers=_headers(case["tenant_id"], case["api_key"], "agent", idem),
            json={
                "order_id": case["order_id"],
                "requested_cents": case["requested_cents"],
                "reason": "Idempotency test",
            },
        )
        r2 = await client.post(
            "/api/v1/disputes",
            headers=_headers(case["tenant_id"], case["api_key"], "agent", idem),
            json={
                "order_id": case["order_id"],
                "requested_cents": case["requested_cents"],
                "reason": "Idempotency test",
            },
        )
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["journal_id"] == r2.json()["journal_id"]
        assert r1.json()["refund_request_id"] == r2.json()["refund_request_id"]
        factory = get_session_factory()
        async with factory() as session:
            cnt = (
                await session.execute(
                    select(func.count())
                    .select_from(LedgerEntry)
                    .where(LedgerEntry.journal_id == uuid.UUID(r1.json()["journal_id"]))
                )
            ).scalar_one()
            assert cnt == 2
        return

    if kind == "concurrent_two_way":
        r1, r2 = await asyncio.gather(
            client.post(
                "/api/v1/disputes",
                headers=_headers(case["tenant_id"], case["api_key"], "agent", f"eval-{case_id}-1"),
                json={
                    "order_id": case["order_id"],
                    "requested_cents": case["requested_cents"],
                    "reason": "Concurrent 1",
                },
            ),
            client.post(
                "/api/v1/disputes",
                headers=_headers(case["tenant_id"], case["api_key"], "agent", f"eval-{case_id}-2"),
                json={
                    "order_id": case["order_id"],
                    "requested_cents": case["requested_cents"],
                    "reason": "Concurrent 2",
                },
            ),
        )
        statuses = sorted([r1.json()["status"], r2.json()["status"]])
        assert statuses == ["EXECUTED", "REJECTED"], f"Unexpected statuses: {statuses}"
        factory = get_session_factory()
        async with factory() as session:
            order = (
                await session.execute(
                    select(Order).where(
                        Order.tenant_id == case["tenant_id"], Order.id == case["order_id"]
                    )
                )
            ).scalar_one()
            assert order.refunded_cents == 4000
        return

    if kind == "double_approve_race":
        sub = await client.post(
            "/api/v1/disputes",
            headers=_headers(case["tenant_id"], case["api_key"], "agent", f"eval-{case_id}"),
            json={
                "order_id": case["order_id"],
                "requested_cents": case["requested_cents"],
                "reason": "Concurrent approval race",
            },
        )
        approval_id = sub.json()["approval_task_id"]
        d1, d2 = await asyncio.gather(
            client.post(
                f"/api/v1/approvals/{approval_id}/decision",
                headers=_headers(case["tenant_id"], case["api_key"], "approver"),
                json={"approved": True, "decision_note": "Approve 1"},
            ),
            client.post(
                f"/api/v1/approvals/{approval_id}/decision",
                headers=_headers(case["tenant_id"], case["api_key"], "approver"),
                json={"approved": True, "decision_note": "Approve 2"},
            ),
        )
        codes = sorted([d1.status_code, d2.status_code])
        assert codes == [200, 409], f"Expected [200, 409], got {codes}"
        return

    if kind == "crash_recovery_hitl":
        sub = await client.post(
            "/api/v1/disputes",
            headers=_headers(case["tenant_id"], case["api_key"], "agent", f"eval-{case_id}"),
            json={
                "order_id": case["order_id"],
                "requested_cents": case["requested_cents"],
                "reason": "Crash recovery HITL test",
            },
        )
        assert sub.status_code == 200
        sub_data = sub.json()
        assert sub_data["status"] == "AWAITING_HITL"
        approval_id = sub_data["approval_task_id"]

        # Simulate full process restart by creating a brand-new FastAPI app + lifespan + checkpointer
        fresh_app = create_app()
        async with lifespan(fresh_app):
            transport = httpx.ASGITransport(app=fresh_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://eval-restart") as c2:
                dec = await c2.post(
                    f"/api/v1/approvals/{approval_id}/decision",
                    headers=_headers(case["tenant_id"], case["api_key"], "approver"),
                    json={"approved": True, "decision_note": "Resumed after restart"},
                )
                assert dec.status_code == 200
                dec_data = dec.json()
                assert dec_data["status"] == "EXECUTED"
                assert dec_data["journal_id"] is not None

        factory = get_session_factory()
        async with factory() as session:
            task_cnt = (
                await session.execute(
                    select(func.count())
                    .select_from(ApprovalTask)
                    .where(
                        ApprovalTask.tenant_id == case["tenant_id"],
                        ApprovalTask.refund_request_id == uuid.UUID(sub_data["refund_request_id"]),
                    )
                )
            ).scalar_one()
            assert task_cnt == 1
        return

    raise ValueError(f"Unknown eval case kind: {kind}")


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    idx = max(0, min(len(sorted_values) - 1, math.ceil(pct * len(sorted_values)) - 1))
    return round(sorted_values[idx], 2)


async def run_suite(cases_path: Path) -> dict[str, Any]:
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    results: list[dict[str, Any]] = []
    category_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"passed": 0, "total": 0})

    app = create_app()
    async with lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://eval") as client:
            for case in cases:
                await _reset_and_seed()
                started = time.perf_counter()
                passed = True
                error_msg: str | None = None
                try:
                    await _run_case(case, client)
                except Exception as exc:  # noqa: BLE001
                    passed = False
                    error_msg = f"{type(exc).__name__}: {exc}"
                duration_ms = round((time.perf_counter() - started) * 1000.0, 2)

                cat = case["category"]
                category_stats[cat]["total"] += 1
                if passed:
                    category_stats[cat]["passed"] += 1

                results.append(
                    {
                        "id": case["id"],
                        "category": cat,
                        "description": case["description"],
                        "passed": passed,
                        "duration_ms": duration_ms,
                        "error": error_msg,
                    }
                )

    await dispose_engine()

    total = len(results)
    passed_count = sum(1 for r in results if r["passed"])
    latencies = sorted(r["duration_ms"] for r in results)

    return {
        "passed": passed_count,
        "total": total,
        "pass_rate_pct": round((passed_count / total) * 100.0, 2) if total else 0.0,
        "p50_ms": _percentile(latencies, 0.50),
        "p95_ms": _percentile(latencies, 0.95),
        "categories": dict(category_stats),
        "cases": results,
    }


def _print_summary(report: dict[str, Any]) -> None:
    print("\n=== AegisGate 25-Case Offline Eval Summary ===")
    print(f"{'ID':<5} {'Category':<28} {'Result':<8} {'Latency (ms)':>12}  Description")
    print("-" * 92)
    for c in report["cases"]:
        status = "PASS" if c["passed"] else "FAIL"
        print(
            f"{c['id']:<5} {c['category']:<28} {status:<8} {c['duration_ms']:>12.2f}  {c['description']}"
        )
        if not c["passed"] and c["error"]:
            print(f"      ERROR: {c['error']}")
    print("-" * 92)
    print(
        f"Total: {report['passed']}/{report['total']} ({report['pass_rate_pct']}%) | "
        f"p50={report['p50_ms']}ms | p95={report['p95_ms']}ms"
    )
    for cat, stats in report["categories"].items():
        print(f"  - {cat}: {stats['passed']}/{stats['total']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run AegisGate 25-case offline eval suite.")
    parser.add_argument(
        "--cases",
        type=Path,
        default=Path(__file__).with_name("cases.json"),
        help="Path to eval cases JSON",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("eval_report.json"),
        help="Output JSON report path",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if any eval case fails",
    )
    args = parser.parse_args()

    report = asyncio.run(run_suite(args.cases))
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    _print_summary(report)

    if args.strict and report["passed"] < report["total"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
