"""
Auth service: password hashing, user authentication, token blacklist, rate limiting.

Requirements: 1.3, 1.4, 1.5, 1.8, 1.14
"""

import bcrypt
import redis.asyncio as redis_async
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Event, EventSeverity, User, UserRole
from app.core.config import settings

# Redis key prefixes
_BLACKLIST_PREFIX = "auth:blacklist:"
_SESSION_REVOKED_PREFIX = "auth:session-revoked:"
_RATE_LIMIT_PREFIX = "auth:rate:"



# ---------------------------------------------------------------------------
# Password utilities  (Requirement 1.14 — bcrypt cost >= 12)
# ---------------------------------------------------------------------------


def hash_password(plain: str) -> str:
    """Hash a plaintext password with bcrypt at cost factor 12."""
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt(rounds=12)).decode()


def verify_password(plain: str, hashed: str) -> bool:
    """Return True if plain matches the stored bcrypt hash."""
    return bcrypt.checkpw(plain.encode(), hashed.encode())


# ---------------------------------------------------------------------------
# User lookup
# ---------------------------------------------------------------------------


async def authenticate_user(
    db: AsyncSession, email: str, password: str
) -> User | None:
    """
    Return the User if credentials are valid and account is active, else None.

    Does NOT handle rate limiting — the caller (router) must do that.
    """
    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if user is None:
        return None
    if not user.is_active:
        return None
    if not verify_password(password, user.password_hash):
        return None
    return user


# ---------------------------------------------------------------------------
# Refresh token blacklist  (Requirement 1.5)
# ---------------------------------------------------------------------------


async def blacklist_token(redis: Redis, jti: str, ttl_seconds: int) -> None:
    """Add a refresh token JTI to the Redis blacklist with expiry."""
    key = f"{_BLACKLIST_PREFIX}{jti}"
    await redis.setex(key, ttl_seconds, "1")


async def is_blacklisted(redis: Redis, jti: str) -> bool:
    """Return True if the given JTI has been blacklisted."""
    key = f"{_BLACKLIST_PREFIX}{jti}"
    return await redis.exists(key) == 1


async def is_session_revoked(redis: Redis, session_id: str) -> bool:
    """Check a login-session revocation marker; fail closed if Redis is unavailable."""
    return await redis.exists(f"{_SESSION_REVOKED_PREFIX}{session_id}") == 1


async def revoke_session(redis: Redis, session_id: str, ttl_seconds: int) -> None:
    """Revoke all access/refresh credentials carrying this session ID."""
    await redis.setex(f"{_SESSION_REVOKED_PREFIX}{session_id}", max(ttl_seconds, 1), "1")


# ---------------------------------------------------------------------------
# Login rate limiter  (Requirement 1.8 — 5 attempts per 15 min per IP)
# ---------------------------------------------------------------------------


async def check_rate_limit(redis: Redis, ip: str, *, consume: bool = True) -> bool:
    """
    Return True if the IP is allowed to attempt login (under the limit).
    With consume=True (the default) the attempt is counted and the expiry is set on the first one.
    With consume=False the counter is only read, so a login can count FAILED attempts only
    (see record_failed_login / clear_login_failures).

    Raises categorized errors so the caller can distinguish:
      - AuthenticationError: bad password in env (REDIS_URL credentials)
      - ConnectionError / TimeoutError: network/TLS/protocol issue
        (e.g. `redis://` URL where provider requires `rediss://`)
    """
    key = f"{_RATE_LIMIT_PREFIX}{ip}"
    if not consume:
        raw = await redis.get(key)
        return int(raw or 0) < settings.AUTH_RATE_LIMIT_MAX_ATTEMPTS
    try:
        count = await redis.incr(key)
    except redis_async.exceptions.AuthenticationError:
        logger.error(
            "Redis AUTH failed. Verify REDIS_URL credentials "
            "(user:password@host:port). For cloud providers like Upstash, "
            "the URL must start with rediss:// (TLS), not redis://."
        )
        raise
    except (redis_async.exceptions.ConnectionError, redis_async.exceptions.TimeoutError) as e:
        logger.error("Redis unreachable (%s); verify TLS scheme, host, firewall, and provider availability",
                     type(e).__name__)
        raise
    if count == 1:
        await redis.expire(key, settings.AUTH_RATE_LIMIT_WINDOW_S)
    return count <= settings.AUTH_RATE_LIMIT_MAX_ATTEMPTS


async def record_failed_login(redis: Redis, ip: str) -> None:
    """Count one failed login for this IP (the window starts at the first failure)."""
    key = f"{_RATE_LIMIT_PREFIX}{ip}"
    count = await redis.incr(key)
    if count == 1:
        await redis.expire(key, settings.AUTH_RATE_LIMIT_WINDOW_S)


async def clear_login_failures(redis: Redis, ip: str) -> None:
    """A successful login clears the failures, so correct logins never lock the user out."""
    await redis.delete(f"{_RATE_LIMIT_PREFIX}{ip}")


async def get_rate_limit_ttl(redis: Redis, ip: str) -> int:
    """Return seconds until the rate limit window resets (for 429 response)."""
    key = f"{_RATE_LIMIT_PREFIX}{ip}"
    ttl = await redis.ttl(key)
    return max(ttl, 0)


# ---------------------------------------------------------------------------
# Self-registration  (ERP-style first-admin bootstrap)
# ---------------------------------------------------------------------------


async def count_active_admins(db: AsyncSession) -> int:
    """Return the count of active administrative (ADMIN/SUPER_ADMIN) users."""
    result = await db.execute(
        select(func.count()).select_from(User).where(
            User.role.in_([UserRole.ADMIN, UserRole.SUPER_ADMIN]),
            User.is_active.is_(True),
        )
    )
    return int(result.scalar_one())


async def count_users(db: AsyncSession) -> int:
    result = await db.execute(select(func.count()).select_from(User))
    return int(result.scalar_one())


async def register_user(
    db: AsyncSession,
    email: str,
    password: str,
    name: str,
) -> tuple[User, bool]:
    """
    Create a new user account via self-registration.

    Public registration always creates a USER. The first administrator is
    provisioned from trusted startup environment settings, never by a public request.

    Returns (user, False) to retain the legacy return shape for callers.

    Raises ValueError if the email is already registered.
    """
    existing = await db.execute(select(User).where(User.email == email))
    if existing.scalar_one_or_none() is not None:
        raise ValueError("email already registered")

    role = UserRole.USER

    user = User(
        email=email,
        password_hash=hash_password(password),
        name=name,
        role=role,
        is_active=True,
    )
    db.add(user)
    await db.flush()

    event = Event(
        type="auth.register",
        severity=EventSeverity.INFO,
        user_id=str(user.id),
        payload_json={"email": email, "role": role.value},
    )
    db.add(event)
    await db.flush()

    return user, False
