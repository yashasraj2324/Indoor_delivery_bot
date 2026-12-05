"""
Auth API endpoints.

POST /auth/login    — Requirement 1.3
POST /auth/refresh  — Requirement 1.4
POST /auth/logout   — Requirement 1.5
GET  /auth/me       — current user profile

Refresh token is delivered as an httpOnly, Secure, SameSite=Strict cookie.
Auth events are written to the events audit table (Requirement 1.10).
"""

from datetime import timezone
import logging
from typing import Annotated
from uuid import uuid4

import jwt
from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, EmailStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import AuthenticatedSession, get_current_session, get_current_user
from app.auth.jwt import create_access_token, create_refresh_token, decode_token
from app.auth.service import (
    authenticate_user,
    blacklist_token,
    check_rate_limit,
    clear_login_failures,
    get_rate_limit_ttl,
    record_failed_login,
    is_blacklisted,
    is_session_revoked,
    revoke_session,
    register_user,
)
from app.core.config import settings
from app.db.models import (
    Event,
    EventSeverity,
    Robot,
    User,
    UserRole,
    UserRobotAccess,
)
from app.db.redis import get_redis
from app.db.session import get_db
from sqlalchemy import select

router = APIRouter(prefix="/auth", tags=["auth"])

logger = logging.getLogger(__name__)

_REFRESH_COOKIE = "refresh_token"
_REFRESH_TTL_S = settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str
    name: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserResponse(BaseModel):
    id: str
    email: str
    name: str
    role: UserRole
    is_active: bool

    model_config = {"from_attributes": True}


class RegisterResponse(BaseModel):
    user: UserResponse
    access_token: str
    token_type: str = "bearer"


class MyRobotResponse(BaseModel):
    """Matches the Android client's RobotStatus DTO."""

    id: str
    name: str
    status: str
    control_mode: str
    safety_state: str | None = None
    slam_state: str = "IDLE"
    battery_level: float | None = None
    last_seen: str | None = None
    firmware_version: str | None = None
    platform: str = "ESP32"
    granted_at: str | None = None
    pose_x: float | None = None
    pose_y: float | None = None
    pose_theta: float | None = None
    connection_state: str = "UNKNOWN"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _log_event(
    db: AsyncSession,
    event_type: str,
    severity: EventSeverity,
    user_id: str | None = None,
    payload: dict | None = None,
) -> None:
    """Write a single row to the events audit table."""
    event = Event(
        type=event_type,
        severity=severity,
        user_id=user_id,
        payload_json=payload or {},
    )
    db.add(event)
    # Flush without committing — the session commit happens in get_db dependency.
    await db.flush()


def _set_refresh_cookie(response: Response, token: str) -> None:
    """Set the refresh token as httpOnly, Secure, SameSite=Strict cookie (Req 1.15)."""
    response.set_cookie(
        key=_REFRESH_COOKIE,
        value=token,
        max_age=_REFRESH_TTL_S,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="strict",
        path="/auth",
    )


def _clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(key=_REFRESH_COOKIE, path="/auth")


def _client_ip(request: Request) -> str:
    """Use the ASGI peer address after trusted-proxy middleware processing.

    Reading X-Forwarded-For directly lets callers spoof the rate-limit key.
    Configure Uvicorn's trusted proxy list to match the deployment ingress.
    """
    return request.client.host if request.client else "unknown"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


async def _note_login_failure(redis, ip: str) -> None:
    """Count a failed login for the rate limiter; a Redis hiccup must not turn into a 500."""
    try:
        await record_failed_login(redis, ip)
    except Exception:
        logger.warning("Could not record the failed login for the rate limiter")


async def _clear_login_failures(redis, ip: str) -> None:
    """A correct login clears the failures; if Redis is unavailable the login still succeeds."""
    try:
        await clear_login_failures(redis, ip)
    except Exception:
        logger.warning("Could not clear the login failures for the rate limiter")


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis=Depends(get_redis),
) -> TokenResponse:
    """
    Authenticate with email + password.
    Returns an access token and sets a refresh token cookie.
    Rate-limited to 5 attempts per 15 min per IP (Requirement 1.8).
    Fails closed (503) if the rate-limiter (Redis) is unreachable.
    """
    ip = _client_ip(request)

    try:
        # read-only here: only FAILED logins are counted (below), so correct logins never lock you out
        allowed = await check_rate_limit(redis, ip, consume=False)
    except Exception:
        if settings.RATE_LIMIT_FAIL_OPEN:
            logger.warning("Rate limiter unavailable; allowing login (fail-open demo mode)")
            allowed = True
        else:
            # Fail closed in production: don't allow login when the
            # rate-limiter (Redis) is offline.
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error": "RATE_LIMITER_UNAVAILABLE",
                    "message": "Authentication temporarily unavailable. Please retry shortly.",
                },
            )
    if not allowed:
        try:
            ttl = await get_rate_limit_ttl(redis, ip)
        except Exception:
            ttl = 0
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"error": "RATE_LIMITED", "retry_after": ttl},
        )

    user = await authenticate_user(db, body.email, body.password)

    if user is None:
        await _note_login_failure(redis, ip)
        await _log_event(
            db,
            "auth.login_failed",
            EventSeverity.WARN,
            payload={"email": body.email, "ip": ip},
        )
        # Check if the account exists but is inactive (return 403 not 401)
        from sqlalchemy import select as _select

        result = await db.execute(
            _select(User).where(User.email == body.email)
        )
        existing = result.scalar_one_or_none()
        if existing and not existing.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"error": "ACCOUNT_DISABLED"},
            )

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error": "INVALID_CREDENTIALS"},
        )

    await _clear_login_failures(redis, ip)
    session_id = str(uuid4())
    access_token = create_access_token(str(user.id), user.email, user.role.value, session_id)
    refresh_token, _jti = create_refresh_token(str(user.id), session_id)

    _set_refresh_cookie(response, refresh_token)

    await _log_event(
        db,
        "auth.login",
        EventSeverity.INFO,
        user_id=str(user.id),
        payload={"ip": ip},
    )

    return TokenResponse(access_token=access_token)


@router.post(
    "/register",
    response_model=RegisterResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        409: {"description": "Email already registered"},
        429: {"description": "Too many registration attempts"},
    },
)
async def register(
    body: RegisterRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis=Depends(get_redis),
) -> RegisterResponse:
    """
    Public self-registration always creates a USER. The first administrator
    must be provisioned through startup environment credentials.

    Rate-limited to 5 attempts per 15 min per IP (same as login).
    Fails closed (503) if the rate-limiter (Redis) is unreachable.
    On success the response includes an access_token and the refresh_token
    cookie is set so the caller is auto-logged-in.
    """
    ip = _client_ip(request)

    try:
        allowed = await check_rate_limit(redis, ip)
    except Exception:
        if settings.RATE_LIMIT_FAIL_OPEN:
            logger.warning("Rate limiter unavailable; allowing registration (fail-open demo mode)")
            allowed = True
        else:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error": "RATE_LIMITER_UNAVAILABLE",
                    "message": "Authentication temporarily unavailable. Please retry shortly.",
                },
            )
    if not allowed:
        try:
            ttl = await get_rate_limit_ttl(redis, ip)
        except Exception:
            ttl = 0
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"error": "RATE_LIMITED", "retry_after": ttl},
        )

    try:
        user, _became_admin = await register_user(db, body.email, body.password, body.name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": "EMAIL_ALREADY_EXISTS", "message": str(exc)},
        )

    session_id = str(uuid4())
    access_token = create_access_token(str(user.id), user.email, user.role.value, session_id)
    refresh_token, _jti = create_refresh_token(str(user.id), session_id)
    _set_refresh_cookie(response, refresh_token)

    await _log_event(
        db,
        "auth.register",
        EventSeverity.INFO,
        user_id=str(user.id),
        payload={"ip": ip, "role": user.role.value},
    )

    return RegisterResponse(
        user=UserResponse.model_validate(user),
        access_token=access_token,
    )


def _robot_response(robot: Robot, granted_at: str | None = None) -> MyRobotResponse:
    from app.robot.mapping import connection_state

    return MyRobotResponse(
        id=str(robot.id),
        name=robot.name,
        status=robot.status.value,
        control_mode=robot.control_mode.value,
        safety_state=robot.safety_state.value if robot.safety_state else None,
        slam_state=robot.slam_state.value if robot.slam_state else "IDLE",
        battery_level=robot.battery_level,
        last_seen=robot.last_seen.isoformat() if robot.last_seen else None,
        firmware_version=robot.firmware_version,
        platform=robot.platform or "ESP32",
        granted_at=granted_at,
        pose_x=robot.pose_x,
        pose_y=robot.pose_y,
        pose_theta=robot.pose_theta,
        # Same rule as GET /robot/status, so the app never shows two
        # different connection states for the same rover.
        connection_state=connection_state(robot.last_seen, settings.HEARTBEAT_TIMEOUT_S),
    )


@router.get("/me/robots", response_model=list[MyRobotResponse])
async def my_robots(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: User = Depends(get_current_user),
) -> list[MyRobotResponse]:
    """
    Return the robots the current user may use.

    ADMIN / SUPER_ADMIN receive every robot. USER receives robots granted
    directly or through any group they belong to.
    """
    from app.auth.dependencies import is_admin_role
    from app.db.models import GroupMembership, GroupRobotAccess

    if is_admin_role(current_user.role):
        result = await db.execute(select(Robot).order_by(Robot.created_at))
        robots = result.scalars().all()
        return [
            _robot_response(r, r.created_at.isoformat() if r.created_at else None)
            for r in robots
        ]

    granted: dict[str, str] = {}
    direct = await db.execute(
        select(Robot, UserRobotAccess.granted_at)
        .join(UserRobotAccess, UserRobotAccess.robot_id == Robot.id)
        .where(UserRobotAccess.user_id == str(current_user.id))
    )
    for robot, granted_at in direct.all():
        granted[str(robot.id)] = granted_at.isoformat() if granted_at else ""

    via_groups = await db.execute(
        select(Robot, GroupRobotAccess.granted_at)
        .join(GroupRobotAccess, GroupRobotAccess.robot_id == Robot.id)
        .join(GroupMembership, GroupMembership.group_id == GroupRobotAccess.group_id)
        .where(GroupMembership.user_id == str(current_user.id))
    )
    for robot, granted_at in via_groups.all():
        granted.setdefault(
            str(robot.id), granted_at.isoformat() if granted_at else ""
        )

    if not granted:
        return []

    result = await db.execute(
        select(Robot).where(Robot.id.in_(list(granted))).order_by(Robot.created_at)
    )
    return [_robot_response(r, granted.get(str(r.id))) for r in result.scalars().all()]


@router.post("/refresh", response_model=TokenResponse)
async def refresh_token(
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis=Depends(get_redis),
    refresh_token: str | None = Cookie(default=None, alias=_REFRESH_COOKIE),
) -> TokenResponse:
    """
    Issue a new access token using the refresh token cookie (Requirement 1.4).
    """
    _401 = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"error": "INVALID_REFRESH_TOKEN"},
    )

    if not refresh_token:
        raise _401

    try:
        payload = decode_token(refresh_token)
    except jwt.InvalidTokenError:
        raise _401

    if payload.get("type") != "refresh":
        raise _401

    jti = payload.get("jti")
    session_id = payload.get("sid")
    if not jti or not session_id:
        raise _401

    try:
        if await is_blacklisted(redis, jti):
            raise _401
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail={"error": "AUTH_UNAVAILABLE"}) from None

    user_id: str = payload["sub"]

    from sqlalchemy import select as _select

    result = await db.execute(_select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        raise _401

    # Rotate: blacklist the old token, issue a fresh pair
    exp = payload.get("exp", 0)
    import time

    remaining_ttl = max(int(exp - time.time()), 1)
    try:
        await blacklist_token(redis, jti, remaining_ttl)
    except Exception:
        raise HTTPException(status_code=503, detail={"error": "AUTH_UNAVAILABLE"}) from None

    new_access = create_access_token(str(user.id), user.email, user.role.value, session_id)
    new_refresh, _new_jti = create_refresh_token(str(user.id), session_id)
    _set_refresh_cookie(response, new_refresh)

    return TokenResponse(access_token=new_access)


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def logout(
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis=Depends(get_redis),
    session: AuthenticatedSession = Depends(get_current_session),
    refresh_token: str | None = Cookie(default=None, alias=_REFRESH_COOKIE),
) -> None:
    """
    Revoke this login session and its refresh token before clearing the cookie.
    """
    import time

    refresh_jti: str | None = None
    refresh_ttl: int | None = None
    if refresh_token:
        try:
            payload = decode_token(refresh_token)
            if payload.get("type") == "refresh" and payload.get("sid") == session.session_id:
                refresh_jti = payload.get("jti")
                refresh_ttl = max(int(payload.get("exp", 0) - time.time()), 1)
        except jwt.InvalidTokenError:
            pass  # Invalid refresh cookie does not prevent access-session revocation

    # Keep the session revocation marker for at least the configured refresh
    # lifetime so every token created by this session remains unusable.
    revoke_ttl = max(
        session.expires_at - int(time.time()),
        refresh_ttl or 0,
        settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60,
    )
    try:
        await revoke_session(redis, session.session_id, revoke_ttl)
        if refresh_jti:
            await blacklist_token(redis, refresh_jti, refresh_ttl or 1)
    except Exception:
        raise HTTPException(status_code=503, detail={"error": "AUTH_UNAVAILABLE"}) from None

    _clear_refresh_cookie(response)

    await _log_event(
        db,
        "auth.logout",
        EventSeverity.INFO,
        user_id=str(session.user.id),
        payload={},
    )


@router.get("/me", response_model=UserResponse)
async def me(current_user: User = Depends(get_current_user)) -> UserResponse:
    """Return the authenticated user's profile."""
    return UserResponse.model_validate(current_user)
