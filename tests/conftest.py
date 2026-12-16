import asyncio
import os
import sys
from collections.abc import AsyncGenerator

import pytest_asyncio
from sqlalchemy import text

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

os.environ.setdefault("MOCK_LLM", "true")

from app.db.seed import seed_database
from app.db.session import dispose_engine, get_session_factory


@pytest_asyncio.fixture(autouse=True)
async def _reset_db_engine() -> AsyncGenerator[None, None]:
    await dispose_engine()
    yield
    await dispose_engine()


@pytest_asyncio.fixture
async def seeded_db() -> AsyncGenerator[None, None]:
    """Reset mutable tables and re-seed deterministic fixtures before each test."""
    factory = get_session_factory()
    async with factory() as session:
        async with session.begin():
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
    yield
