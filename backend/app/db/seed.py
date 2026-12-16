import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Order, Tenant, TenantPolicy
from app.db.session import dispose_engine, get_session_factory


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


async def seed_database(session: AsyncSession) -> None:
    now = datetime.now(UTC)

    tenants = [
        {
            "id": "acme_retail",
            "name": "Acme Retail Corp",
            "api_key_hash": hash_api_key("acme-dev-key"),
            "is_active": True,
        },
        {
            "id": "globex_saas",
            "name": "Globex SaaS Inc",
            "api_key_hash": hash_api_key("globex-dev-key"),
            "is_active": True,
        },
    ]

    for tenant in tenants:
        stmt = (
            pg_insert(Tenant)
            .values(**tenant)
            .on_conflict_do_nothing(index_elements=[Tenant.id])
        )
        await session.execute(stmt)

    policies = [
        {
            "id": uuid.uuid5(uuid.NAMESPACE_DNS, "policy.acme_retail"),
            "tenant_id": "acme_retail",
            "auto_approve_limit_cents": 5000,
            "max_refund_window_days": 30,
            "daily_auto_refund_cap_cents": 20000,
        },
        {
            "id": uuid.uuid5(uuid.NAMESPACE_DNS, "policy.globex_saas"),
            "tenant_id": "globex_saas",
            "auto_approve_limit_cents": 3000,
            "max_refund_window_days": 14,
            "daily_auto_refund_cap_cents": 10000,
        },
    ]

    for policy in policies:
        stmt = (
            pg_insert(TenantPolicy)
            .values(**policy)
            .on_conflict_do_nothing(index_elements=[TenantPolicy.tenant_id])
        )
        await session.execute(stmt)

    orders = [
        {
            "tenant_id": "acme_retail",
            "id": "ORD-1001",
            "customer_email": "alice@example.com",
            "total_cents": 10000,
            "refunded_cents": 0,
            "status": "PAID",
            "purchased_at": now - timedelta(days=5),
        },
        {
            "tenant_id": "acme_retail",
            "id": "ORD-1002",
            "customer_email": "bob@example.com",
            "total_cents": 10000,
            "refunded_cents": 4000,
            "status": "PARTIALLY_REFUNDED",
            "purchased_at": now - timedelta(days=10),
        },
        {
            "tenant_id": "acme_retail",
            "id": "ORD-1003",
            "customer_email": "carol@example.com",
            "total_cents": 20000,
            "refunded_cents": 0,
            "status": "PAID",
            "purchased_at": now - timedelta(days=45),
        },
        {
            "tenant_id": "acme_retail",
            "id": "ORD-1004",
            "customer_email": "dave@example.com",
            "total_cents": 8000,
            "refunded_cents": 0,
            "status": "CHARGEBACK",
            "purchased_at": now - timedelta(days=3),
        },
        {
            "tenant_id": "acme_retail",
            "id": "ORD-1005",
            "customer_email": "eve@example.com",
            "total_cents": 6000,
            "refunded_cents": 0,
            "status": "PAID",
            "purchased_at": now - timedelta(days=2),
        },
        {
            "tenant_id": "globex_saas",
            "id": "GLX-2001",
            "customer_email": "frank@globex-client.io",
            "total_cents": 15000,
            "refunded_cents": 0,
            "status": "PAID",
            "purchased_at": now - timedelta(days=4),
        },
    ]

    for order in orders:
        stmt = (
            pg_insert(Order)
            .values(**order)
            .on_conflict_do_nothing(index_elements=[Order.tenant_id, Order.id])
        )
        await session.execute(stmt)

    await session.commit()


async def main() -> None:
    session_factory = get_session_factory()
    try:
        async with session_factory() as session:
            await seed_database(session)
    finally:
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
