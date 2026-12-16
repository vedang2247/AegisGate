# AegisGate

Multi-tenant Agentic Support & Refund Governance Engine built on FastAPI, LangGraph, FastMCP, OpenTelemetry, Prometheus, and PostgreSQL double-entry accounting.

![CI](https://github.com/<OWNER>/aegisgate/actions/workflows/ci.yml/badge.svg)

## Architecture

```mermaid
flowchart LR
    UI["React + TS Ops Console"] -->|X-Tenant-ID / X-API-Key / X-Actor-Role| API["FastAPI REST + RBAC"]
    API -->|thread_id = tenant:refund_id| LG["LangGraph 6-Node StateGraph"]
    LG <-->|AsyncConnectionPool| PG_CP["AsyncPostgresSaver Checkpoints"]
    LG -->|Capability Boundary Wrapper| MCP["FastMCP 5 Annotated Tools"]
    MCP -->|SELECT ... FOR UPDATE| PG_DB["PostgreSQL Double-Entry Ledger + Triggers"]
    LG --> OTEL["OpenTelemetry trace_spans + Prometheus /metrics"]
```

## Engineering Invariants

- **PostgreSQL Row-Level Serialization:** Competing refunds on the same `(tenant_id, order_id)` acquire `SELECT ... FOR UPDATE` inside a single DB transaction (`backend/app/db/ledger.py`), eliminating Python-level lock assumptions and double-spend races.
- **Balanced Double-Entry Accounting (`trg_balanced_journal`):** Every executed refund writes one `DEBIT` (`MERCHANT_REFUND_EXPENSE`) and one `CREDIT` (`CUSTOMER_REFUND_PAYABLE`) sharing a `journal_id`, enforced at commit by a `DEFERRABLE INITIALLY DEFERRED` PostgreSQL constraint trigger with all monetary amounts stored as `BIGINT` cents.
- **Append-Only Immutable Audit Log (`trg_audit_immutable`):** `BEFORE UPDATE OR DELETE` PostgreSQL trigger blocks mutations on `agent_audit_events`.
- **Side-Effect-Free HITL `interrupt()` + Crash Recovery:** `hitl_gate` is strictly isolated after idempotent `create_approval_task` (`ON CONFLICT DO NOTHING`) and persisted via `AsyncPostgresSaver` (`autocommit=True`, `row_factory=dict_row`), surviving full graph/pool restarts before `Command(resume=...)`.

## Measured Verification Results

| Gate | Scope | Measured Result |
| --- | --- | --- |
| Ruff Lint (`ruff check backend tests evals`) | Backend, tests, offline eval suite | Passed (`0` errors) |
| Pytest Integration Suite (`pytest tests/ -v`) | Concurrency, triggers, MCP boundaries, HITL durability | **12 / 12 passed** (`6.53s`) |
| 10-Way Concurrent Refund Race | 10 concurrent sessions x `$20` on `$60` `ORD-1005` | **3 succeeded, 7 failed**, `refunded_cents=6000`, 6 ledger rows |
| 25-Case Offline Eval (`--strict`) | E01–E25 across 5 governance & security categories | **25 / 25 (100.0%)**, `p50=131.09 ms`, `p95=442.9 ms` |
| Frontend Typecheck & Production Build | `npx tsc --noEmit && npm run build` | Passed (`28` modules, `0` TS errors) |

## Quickstart

Start PostgreSQL 16, the FastAPI backend (runs `alembic upgrade head` and `python -m app.db.seed`), and the Vite Ops Console:

```bash
docker compose up --build
```

- Ops Console: `http://localhost:5173`
- API & Health: `http://localhost:8000/health`
- Prometheus Metrics: `http://localhost:8000/metrics`

### Seeded Tenant Credentials

| `X-Tenant-ID` | `X-API-Key` | Auto-Approve Limit | Refund Window | Daily Auto Cap |
| --- | --- | --- | --- | --- |
| `acme_retail` | `acme-dev-key` | `$50.00` (`5000` cents) | `30` days | `$200.00` (`20000` cents) |
| `globex_saas` | `globex-dev-key` | `$30.00` (`3000` cents) | `14` days | `$100.00` (`10000` cents) |

## Offline Verification (`MOCK_LLM=true`)

```bash
pip install -e "./backend[dev]"
cd backend && alembic upgrade head && python -m app.db.seed && cd ..
ruff check backend tests evals
PYTHONPATH=backend MOCK_LLM=true pytest tests/ -v
PYTHONPATH=backend MOCK_LLM=true python -m evals.run_evals --strict --output eval_report.json
cd frontend && npm ci && npx tsc --noEmit && npm run build
```
