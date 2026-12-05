"""FastAPI application wiring and process lifecycle."""

import asyncio
import logging
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, text

from app.admin.robots import router as admin_robots_router
from app.admin.router import router as admin_router
from app.auth.router import router as auth_router
from app.auth.service import hash_password
from app.core.config import (
    ProductionConfigurationError,
    settings,
    validate_production_settings,
)
from app.dashboard.router import router as dashboard_router
from app.delivery.router import router as delivery_router
from app.destinations.router import router as destinations_router
from app.db.models import Robot, RobotStatus, User, UserRole
from app.db.redis import close_redis, get_redis
from app.db.session import AsyncSessionLocal, close_database
from app.events.router import router as events_router
from app.mapping.router import router as mapping_router
from app.network import router as network_router
from app.robot.route_maps_router import router as route_maps_router
from app.robot.router import router as robot_console_router
from app.safety.router import router as safety_router

logger = logging.getLogger(__name__)

app = FastAPI(
    title="Indoor Delivery Robot Backend",
    version="0.1.0",
    debug=settings.DEBUG,
)

_cors_origins = [origin.strip() for origin in settings.CORS_ORIGINS.split(",") if origin.strip()]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )

# Routers
app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(admin_robots_router)
app.include_router(events_router)
app.include_router(mapping_router)
app.include_router(dashboard_router)
app.include_router(destinations_router)
app.include_router(safety_router)
app.include_router(delivery_router)
app.include_router(robot_console_router)
app.include_router(route_maps_router)
app.include_router(network_router)


def _mount_console() -> None:
    """Serve the optional browser console without making it a startup dependency."""
    candidates: list[Path] = []
    env_dir = os.environ.get("WEB_CONSOLE_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    repo_root = Path(__file__).resolve().parents[2]
    candidates.extend(
        (
            repo_root / "Autonomus_boty" / "Frontend" / "web",
            Path(__file__).resolve().parent / "web",
        )
    )

    for candidate in candidates:
        try:
            if candidate.is_dir() and (candidate / "console.html").is_file():
                app.mount(
                    "/console",
                    StaticFiles(directory=str(candidate), html=True),
                    name="console",
                )
                logger.info("3D console served from %s", candidate)
                return
        except Exception:
            logger.debug("Skipping unavailable console directory %s", candidate)
    logger.info("3D console not mounted; set WEB_CONSOLE_DIR to enable it")


_mount_console()


async def _send_rover_estop() -> None:
    """Send the firmware E-stop request to each configured ESP32 rover."""
    from app.robot.client import Esp32Client

    async with AsyncSessionLocal() as db:
        result = await db.execute(select(Robot))
        robots = result.scalars().all()

    for robot in robots:
        if (robot.platform or "ESP32").upper() != "ESP32":
            continue
        client = Esp32Client(
            base_url=robot.base_url or settings.ROBOT_BASE_URL,
            api_user=robot.api_user,
            api_password=robot.api_password,
        )
        try:
            await client.estop()
        except Exception:
            # Database safety state still records the request if the rover is unreachable.
            logger.warning("E-stop request could not reach rover %s", robot.id)


async def _send_rover_reset() -> None:
    """Ask each configured ESP32 rover to clear its latched E-stop."""
    from app.robot.client import Esp32Client

    async with AsyncSessionLocal() as db:
        result = await db.execute(select(Robot))
        robots = result.scalars().all()

    for robot in robots:
        if (robot.platform or "ESP32").upper() != "ESP32":
            continue
        client = Esp32Client(
            base_url=robot.base_url or settings.ROBOT_BASE_URL,
            api_user=robot.api_user,
            api_password=robot.api_password,
        )
        try:
            await client.reset_estop()
        except Exception:
            logger.warning("E-stop reset request could not reach rover %s", robot.id)


async def _ensure_robot() -> None:
    """Create or reuse the configured single-rover record when enabled."""
    if not getattr(settings, "AUTO_PROVISION_ROBOT", False):
        return
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Robot)
            .where(Robot.platform == settings.DEFAULT_ROBOT_PLATFORM)
            .order_by(Robot.created_at.asc())
        )
        robot = result.scalars().first()
        if robot is None:
            result = await db.execute(select(Robot).order_by(Robot.created_at.asc()))
            robot = result.scalars().first()
        if robot is None:
            robot = Robot(
                name=settings.AUTO_ROBOT_NAME,
                api_key_hash=hash_password(settings.ROBOT_API_KEY),
                platform=settings.DEFAULT_ROBOT_PLATFORM,
                base_url=settings.ROBOT_BASE_URL,
                status=RobotStatus.OFFLINE,
            )
            db.add(robot)
        else:
            robot.platform = settings.DEFAULT_ROBOT_PLATFORM
            robot.name = settings.AUTO_ROBOT_NAME
            if not robot.base_url:
                robot.base_url = settings.ROBOT_BASE_URL
        await db.commit()


async def _rosbridge_needed() -> bool:
    """Auto-select ROS only for a non-ESP32 robot in local development."""
    if settings.ROSBRIDGE_ENABLED is not None:
        return settings.ROSBRIDGE_ENABLED
    if settings.APP_ENV.strip().lower() == "production" or os.getenv("RENDER", "").lower() == "true":
        return False
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(Robot).order_by(Robot.created_at.asc()).limit(1))
        robot = result.scalars().first()
    return robot is not None and (robot.platform or "ESP32").upper() != "ESP32"


@app.on_event("startup")
async def on_startup() -> None:
    """Validate required services, then start optional hardware integrations."""
    stage = "configuration validation"
    try:
        validate_production_settings()

        stage = "database connectivity check"
        async with AsyncSessionLocal() as db:
            await db.execute(text("SELECT 1"))

        stage = "Redis connectivity check"
        if not await (await get_redis()).ping():
            raise ConnectionError("Redis ping did not succeed")

        if settings.RUN_MIGRATIONS_ON_STARTUP:
            stage = "startup migration"
            from app.core.startup import run_in_thread

            await asyncio.get_running_loop().run_in_executor(None, run_in_thread)

        stage = "admin bootstrap"
        await _seed_first_admin()
        await _ensure_robot()

        stage = "safety state synchronization"
        from app.dashboard.ws_hub import hub
        from app.safety.manager import safety_manager

        await safety_manager.sync_from_db()
        safety_manager.set_hub(hub)
        safety_manager.set_stop_command_sender(_send_rover_estop)
        safety_manager.set_reset_command_sender(_send_rover_reset)

        from app.dashboard.service import status_service

        status_service.start_monitor()

        if settings.ROBOT_COMMAND_CHANNEL_ENABLED:
            from app.delivery import router as delivery_module
            from app.delivery.state_machine import DeliveryStateMachine
            from app.gateway.navigation import gateway_navigation

            delivery_module.delivery_state_machine = DeliveryStateMachine(
                gateway_navigation,
                freshness_check=status_service.connection_freshness,
            )

        if getattr(settings, "TELEMETRY_ENABLED", False):
            from app.robot.telemetry import telemetry_poller

            telemetry_poller.start()
            app.state.telemetry_poller = telemetry_poller

        if await _rosbridge_needed():
            from app.nav2.bridge import RosbridgeNav2Bridge
            from app.nav2.runtime import set_nav2_bridge
            from app.rosbridge.client import RosbridgeClient

            client = RosbridgeClient()
            bridge = RosbridgeNav2Bridge(client.send)
            client.register_handler(bridge.handle_message)
            set_nav2_bridge(bridge)
            client.start()
            app.state.rosbridge_client = client
        else:
            logger.info("ROS bridge disabled; ESP32 telemetry and local route control remain available")

        logger.info("Application startup completed")
    except Exception as exc:
        if stage == "configuration validation" and isinstance(exc, ProductionConfigurationError):
            logger.error("%s", exc)
        logger.error(
            "Application startup failed during %s (%s); service is not ready",
            stage,
            type(exc).__name__,
        )
        raise RuntimeError(f"Application startup failed during {stage}") from None


async def _seed_first_admin() -> None:
    """Create the initial SUPER_ADMIN only from trusted startup credentials."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(User)
            .where(
                User.role.in_([UserRole.ADMIN, UserRole.SUPER_ADMIN]),
                User.is_active.is_(True),
            )
            .limit(1)
        )
        if result.scalar_one_or_none() is not None:
            return

        configured = set(settings.model_fields_set) | set(os.environ)
        if not {"ADMIN_EMAIL", "ADMIN_PASSWORD"}.issubset(configured):
            raise RuntimeError(
                "No active ADMIN exists; set ADMIN_EMAIL and ADMIN_PASSWORD for initial provisioning"
            )

        db.add(
            User(
                email=settings.ADMIN_EMAIL,
                password_hash=hash_password(settings.ADMIN_PASSWORD),
                name="Admin",
                role=UserRole.SUPER_ADMIN,
                is_active=True,
            )
        )
        await db.commit()


@app.on_event("shutdown")
async def on_shutdown() -> None:
    from app.dashboard.service import status_service

    status_service.stop_monitor()
    poller = getattr(app.state, "telemetry_poller", None)
    if poller is not None:
        await poller.stop()
    client = getattr(app.state, "rosbridge_client", None)
    if client is not None:
        client.stop()

    try:
        await close_redis()
    except Exception as exc:
        logger.warning("Redis shutdown cleanup failed (%s)", type(exc).__name__)
    await close_database()


from app.delivery.state_machine import InvalidTransitionError
from app.robot.client import RobotUnavailable


@app.exception_handler(InvalidTransitionError)
async def invalid_transition_exception_handler(
    request: Request, exc: InvalidTransitionError
) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"error": "INVALID_TRANSITION", "message": str(exc)},
    )


@app.exception_handler(RobotUnavailable)
async def robot_unavailable_exception_handler(
    request: Request, exc: RobotUnavailable
) -> JSONResponse:
    """A powered-off rover is a 503, never a 500 or a crashed server."""
    return JSONResponse(
        status_code=503,
        content={"error": "ROBOT_UNREACHABLE", "message": str(exc)},
    )


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/ready")
async def readiness() -> dict[str, object]:
    """Dependency readiness; unlike /health this checks MySQL and Redis."""
    checks = {"database": False, "redis": False}
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(text("SELECT 1"))
        checks["database"] = True
    except Exception:
        pass
    try:
        checks["redis"] = bool(await (await get_redis()).ping())
    except Exception:
        pass
    if not all(checks.values()):
        raise HTTPException(status_code=503, detail={"status": "not_ready", "checks": checks})
    return {"status": "ready", "checks": checks}
