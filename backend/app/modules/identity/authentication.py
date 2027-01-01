from datetime import datetime, timedelta, timezone

import jwt
from app.core.security import decode_access_token, hash_api_key
from app.core.settings import get_settings
from app.db.session import get_db
from app.modules.identity.models import User
from fastapi import Depends, Header, HTTPException
from sqlalchemy.orm import Session


def create_access_token(*, user: User) -> tuple[str, int]:
    settings = get_settings()
    expires_at = datetime.now(timezone.utc) + timedelta(
        minutes=settings.jwt_access_token_minutes
    )
    token = jwt.encode(
        {
            "sub": str(user.id),
            "ver": user.auth_version,
            "exp": expires_at,
            "type": "access",
        },
        settings.jwt_secret.get_secret_value(),
        algorithm=settings.jwt_algorithm,
    )
    return token, settings.jwt_access_token_minutes * 60


def _get_bearer_user(authorization: str | None, db: Session) -> User | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="登录令牌格式无效")
    claims = decode_access_token(token)
    if claims is None:
        raise HTTPException(status_code=401, detail="登录令牌无效或已过期")
    user_id, auth_version = claims
    user = db.get(User, user_id)
    if user is None or user.auth_version != auth_version:
        raise HTTPException(status_code=401, detail="登录令牌无效或已过期")
    return user


# A plain def: FastAPI runs it in its thread pool. The query below is synchronous,
# so an async def would hold the event loop, and every request, while it waits.
def get_authenticated_account(
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    db: Session = Depends(get_db),
) -> User:
    """Authenticate a browser JWT, with temporary API-key compatibility."""
    jwt_user = _get_bearer_user(authorization, db)
    if jwt_user is not None:
        return jwt_user

    if x_api_key is None:
        raise HTTPException(status_code=401, detail="请先登录或提供有效的访问凭证")

    user = db.query(User).filter(User.api_key_hash == hash_api_key(x_api_key)).first()
    if user is None:
        raise HTTPException(status_code=401, detail="访问凭证无效")
    return user


async def get_current_user(
    user: User = Depends(get_authenticated_account),
) -> User:
    if not user.is_active:
        raise HTTPException(status_code=401, detail="account is inactive")
    return user


def require_platform_admin(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> User:
    """Re-read is_active and is_platform_admin from the database on every request."""
    row = (
        db.query(User.is_active, User.is_platform_admin)
        .filter(User.id == current_user.id)
        .one_or_none()
    )
    if row is None or not row.is_active or not row.is_platform_admin:
        raise HTTPException(
            status_code=403, detail="platform administrator permission required"
        )
    return current_user
