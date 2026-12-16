import hashlib
import hmac
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Tenant
from app.db.session import get_db_session

ALLOWED_ROLES = frozenset({"agent", "approver", "admin"})
APPROVER_ROLES = frozenset({"approver", "admin"})


@dataclass(frozen=True, slots=True)
class AuthContext:
    tenant_id: str
    actor_role: str


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


async def authenticate_tenant_request(
    session: AsyncSession,
    *,
    tenant_id: str | None,
    api_key: str | None,
    actor_role: str | None,
) -> AuthContext:
    if not tenant_id or not api_key or not actor_role:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing required X-Tenant-ID, X-API-Key, or X-Actor-Role header",
        )

    tenant = (
        await session.execute(
            select(Tenant).where(Tenant.id == tenant_id, Tenant.is_active.is_(True))
        )
    ).scalar_one_or_none()
    if tenant is None or not hmac.compare_digest(hash_api_key(api_key), tenant.api_key_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid X-Tenant-ID or X-API-Key",
        )

    normalized_role = actor_role.strip().lower()
    if normalized_role not in ALLOWED_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Actor role '{actor_role}' is not authorized",
        )

    return AuthContext(tenant_id=tenant.id, actor_role=normalized_role)


async def get_auth_context(
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-ID"),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    x_actor_role: str | None = Header(default=None, alias="X-Actor-Role"),
    session: AsyncSession = Depends(get_db_session),
) -> AuthContext:
    return await authenticate_tenant_request(
        session,
        tenant_id=x_tenant_id,
        api_key=x_api_key,
        actor_role=x_actor_role,
    )


def require_approver_role(auth: AuthContext) -> None:
    if auth.actor_role not in APPROVER_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Role '{auth.actor_role}' cannot perform approval decisions",
        )
