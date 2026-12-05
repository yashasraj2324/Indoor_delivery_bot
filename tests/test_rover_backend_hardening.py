"""Rover client auth, route actions, camera frame, receiver-code redaction and the login rate limit.

No database, Redis or rover is needed: the rover is an httpx MockTransport and Redis is an in-memory fake.
"""
import base64
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from app.auth import router as auth_router
from app.auth import service as auth_service
from app.auth.dependencies import get_current_user
from app.db.models import EventSeverity, UserRole
from app.db.redis import get_redis
from app.db.session import get_db
from app.robot import router as robot_router
from app.robot.client import Esp32Client, RobotCommandError, RobotUnavailable
from app.robot.telemetry import redact_receiver_code

JPEG = b"\xff\xd8\xff\xe0FAKEJPEG"


# ------------------------------------------------------------------------------------ fake rover
class FakeRover:
    """Speaks the firmware's API. Set `login` to make it demand HTTP Basic, like REQUIRE_LOGIN does."""

    def __init__(self, login: tuple[str, str] | None = None):
        self.login = login
        self.requests: list[httpx.Request] = []
        self.down = False
        self.frame: bytes | None = JPEG

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def client(self, **kw) -> Esp32Client:
        return Esp32Client(base_url="http://rover.test", transport=self.transport(), **kw)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("rover is off")
        self.requests.append(request)
        if self.login:
            expected = "Basic " + base64.b64encode(f"{self.login[0]}:{self.login[1]}".encode()).decode()
            if request.headers.get("authorization") != expected:
                return httpx.Response(401, headers={"www-authenticate": 'Basic realm="SMART-MATE"'}, text="Authentication required")
        path, q = request.url.path, dict(request.url.params)
        if path == "/api/action":
            if q.get("name") == "record":
                return httpx.Response(409, json={"ok": False, "msg": "Stop current operation first"})
            return httpx.Response(200, json={"ok": True, "msg": f"{q.get('name')} done"})
        if path == "/api/status":
            return httpx.Response(200, json={"state": "IDLE", "d": {"otp": "483920", "token": "t", "verified": False}})
        if path == "/phoneframe.jpg":
            if self.frame is None:
                return httpx.Response(404, text="none")
            return httpx.Response(200, content=self.frame, headers={"content-type": "image/jpeg"})
        return httpx.Response(404, text="nope")


# ------------------------------------------------------------------------------------ client
@pytest.mark.asyncio
async def test_client_sends_http_basic_because_the_firmware_asks_for_it():
    rover = FakeRover(login=("admin", "mate@2026"))
    assert (await rover.client(api_user="admin", api_password="mate@2026").status())["state"] == "IDLE"
    assert rover.requests[0].headers["authorization"].startswith("Basic ")
    with pytest.raises(RobotUnavailable) as bad:
        await rover.client(api_user="admin", api_password="wrong").status()
    assert bad.value.status_code == 401 and not isinstance(bad.value, RobotCommandError)


@pytest.mark.asyncio
async def test_client_without_a_login_sends_none():
    rover = FakeRover()
    await rover.client().status()
    assert "authorization" not in rover.requests[0].headers


@pytest.mark.asyncio
async def test_a_refusal_keeps_the_rovers_own_message():
    with pytest.raises(RobotCommandError) as refused:
        await FakeRover().client().action("record")
    assert str(refused.value) == "Stop current operation first"
    assert refused.value.status_code == 409


@pytest.mark.asyncio
async def test_camera_frame_rules():
    rover = FakeRover()
    assert await rover.client().phone_frame() == JPEG
    rover.frame = None                                   # the phone never sent one
    assert await rover.client().phone_frame() is None
    rover.frame = b"<html>error</html>"
    with pytest.raises(RobotUnavailable):
        await rover.client().phone_frame()
    rover.frame = JPEG + b"x" * (65 * 1024)
    with pytest.raises(RobotUnavailable):
        await rover.client().phone_frame()
    rover.down = True
    with pytest.raises(RobotUnavailable):
        await rover.client().phone_frame()


# ------------------------------------------------------------------------------------ route actions
ADMIN = SimpleNamespace(id="u-admin", role=UserRole.ADMIN, is_active=True)
USER = SimpleNamespace(id="u-user", role=UserRole.USER, is_active=True)
ROBOT = SimpleNamespace(id="robot-1", name="rover", base_url="http://rover.test", api_user=None, api_password=None)


@pytest.fixture()
def env(monkeypatch):
    rover = FakeRover()
    events: list[dict] = []
    state = {"user": ADMIN}

    async def first_robot(_db):
        return ROBOT

    async def fake_log(_db, **kw):
        events.append(kw)

    monkeypatch.setattr(robot_router, "_first_robot", first_robot)
    monkeypatch.setattr(robot_router, "_client_for", lambda robot: rover.client())
    monkeypatch.setattr(robot_router, "log_event", fake_log)

    app = FastAPI()
    app.include_router(robot_router.router)

    class Session:
        commits = 0

        async def commit(self):
            Session.commits += 1

    async def db():
        yield Session()

    app.dependency_overrides[get_db] = db
    app.dependency_overrides[get_current_user] = lambda: state["user"]
    return SimpleNamespace(c=TestClient(app), rover=rover, events=events, state=state, session=Session)


def _action_calls(env):
    return [r for r in env.rover.requests if r.url.path == "/api/action"]


def test_route_actions_reach_the_rover_and_are_audited(env):
    for name in ("pause", "resume", "cancel", "return", "replay"):
        r = env.c.post(f"/robot/actions/{name}", json={})
        assert r.status_code == 200 and r.json()["result"]["msg"] == f"{name} done", name
    assert [e["type"] for e in env.events] == ["robot.pause", "robot.resume", "robot.cancel", "robot.return", "robot.replay"]
    assert all(e["user_id"] == "u-admin" and e["robot_id"] == "robot-1" and e["payload"]["ok"] for e in env.events)


def test_select_delete_and_save_carry_their_parameters(env):
    assert env.c.post("/robot/actions/select", json={"i": 2}).status_code == 200
    assert env.c.post("/robot/actions/delete", json={"i": 4}).status_code == 200
    assert env.c.post("/robot/actions/save", json={"dest": "Room 101"}).status_code == 200
    q = [dict(r.url.params) for r in _action_calls(env)]
    assert q == [{"name": "select", "i": "2"}, {"name": "delete", "i": "4"}, {"name": "save", "dest": "Room 101"}]


def test_only_the_route_commands_exist(env):
    for name in ("estop", "reset", "confirm", "delivery", "newcode", "auto", "zero", "format_flash"):
        assert env.c.post(f"/robot/actions/{name}", json={}).status_code == 404, name
    assert _action_calls(env) == [], "nothing may reach the rover"


def test_input_is_validated_before_anything_is_sent(env):
    assert env.c.post("/robot/actions/select", json={}).status_code == 422          # slot required
    assert env.c.post("/robot/actions/delete", json={}).status_code == 422
    assert env.c.post("/robot/actions/select", json={"i": 5}).status_code == 422    # slots are 0-4
    assert env.c.post("/robot/actions/select", json={"i": -1}).status_code == 422
    assert env.c.post("/robot/actions/save", json={"dest": 'bad"name'}).status_code == 422
    assert env.c.post("/robot/actions/save", json={"dest": "x" * 15}).status_code == 422
    assert _action_calls(env) == []


def test_a_refusal_is_a_409_with_the_rovers_message_and_a_warning_audit(env):
    r = env.c.post("/robot/actions/record", json={})
    assert r.status_code == 409
    assert r.json()["detail"] == {"error": "ROVER_REFUSED", "message": "Stop current operation first"}
    assert env.events[-1]["severity"] == EventSeverity.WARN and env.events[-1]["payload"]["ok"] is False
    assert env.session.commits >= 1, "the audit row must be committed before the error is raised"


def test_an_unreachable_rover_is_a_503(env):
    env.rover.down = True
    r = env.c.post("/robot/actions/pause", json={})
    assert r.status_code == 503 and r.json()["detail"]["error"] == "ROBOT_UNREACHABLE"


def test_only_admins_may_use_the_actions_and_the_camera(env):
    env.state["user"] = USER
    assert env.c.post("/robot/actions/pause", json={}).status_code == 403
    assert env.c.get("/robot/camera/frame.jpg").status_code == 403
    assert env.rover.requests == []


def test_camera_frame_endpoint(env):
    r = env.c.get("/robot/camera/frame.jpg")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content == JPEG
    assert r.headers["cache-control"] == "no-store"
    env.rover.frame = None
    assert env.c.get("/robot/camera/frame.jpg").json()["detail"]["error"] == "NO_CAMERA_FRAME"
    env.rover.down = True
    assert env.c.get("/robot/camera/frame.jpg").status_code == 503


# ------------------------------------------------------------------------------------ receiver code
def test_receiver_code_is_removed_from_what_is_stored_and_broadcast():
    report = {"state": "WAITING", "d": {"active": True, "verified": False, "otp": "483920", "token": "tok", "id": 7}}
    safe = redact_receiver_code(report)
    assert safe["d"] == {"active": True, "verified": False, "id": 7}
    assert report["d"]["otp"] == "483920", "the input must stay untouched: the delivery sync still reads it"


def test_redaction_survives_odd_reports():
    assert redact_receiver_code({"state": "IDLE"}) == {"state": "IDLE"}
    assert redact_receiver_code({"d": None}) == {"d": None}
    assert redact_receiver_code({"d": {"verified": True}}) == {"d": {"verified": True}}


# ------------------------------------------------------------------------------------ rate limit
class FakeRedis:
    def __init__(self):
        self.values: dict[str, int] = {}
        self.ttls: dict[str, int] = {}
        self.fail_delete = False

    async def get(self, key):
        return str(self.values[key]) if key in self.values else None

    async def incr(self, key):
        self.values[key] = self.values.get(key, 0) + 1
        return self.values[key]

    async def expire(self, key, seconds):
        self.ttls[key] = seconds

    async def ttl(self, key):
        return self.ttls.get(key, -2)

    async def delete(self, key):
        if self.fail_delete:
            raise ConnectionError("redis hiccup")
        self.values.pop(key, None)


@pytest.mark.asyncio
async def test_reading_the_limit_does_not_count_an_attempt(monkeypatch):
    monkeypatch.setattr(auth_service.settings, "AUTH_RATE_LIMIT_MAX_ATTEMPTS", 3)
    redis = FakeRedis()
    for _ in range(10):
        assert await auth_service.check_rate_limit(redis, "1.2.3.4", consume=False)
    assert redis.values == {}
    for _ in range(3):
        await auth_service.record_failed_login(redis, "1.2.3.4")
    assert not await auth_service.check_rate_limit(redis, "1.2.3.4", consume=False)
    assert redis.ttls["auth:rate:1.2.3.4"] == auth_service.settings.AUTH_RATE_LIMIT_WINDOW_S
    await auth_service.clear_login_failures(redis, "1.2.3.4")
    assert await auth_service.check_rate_limit(redis, "1.2.3.4", consume=False)


@pytest.mark.asyncio
async def test_counting_mode_is_unchanged_for_registration(monkeypatch):
    monkeypatch.setattr(auth_service.settings, "AUTH_RATE_LIMIT_MAX_ATTEMPTS", 2)
    redis = FakeRedis()
    results = [await auth_service.check_rate_limit(redis, "9.9.9.9") for _ in range(4)]
    assert results == [True, True, False, False]


@pytest_asyncio.fixture
async def login_env(monkeypatch):
    """The real /auth/login with a fake Redis and a scripted password check."""
    from app.main import app

    redis = FakeRedis()
    password = {"ok": "right-password"}

    class Result:
        def scalar_one_or_none(self):
            return None

    class Db:
        async def execute(self, _statement):
            return Result()

    async def fake_authenticate(_db, email, pw):
        if pw == password["ok"]:
            return SimpleNamespace(id="u1", email=email, role=UserRole.ADMIN, is_active=True)
        return None

    async def noop(*_a, **_k):
        return None

    async def get_db_override():
        yield Db()

    monkeypatch.setattr(auth_router, "authenticate_user", fake_authenticate)
    monkeypatch.setattr(auth_router, "_log_event", noop)
    monkeypatch.setattr(auth_service.settings, "AUTH_RATE_LIMIT_MAX_ATTEMPTS", 3)
    app.dependency_overrides[get_db] = get_db_override
    app.dependency_overrides[get_redis] = lambda: redis
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield SimpleNamespace(http=http, redis=redis)
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_redis, None)


async def _login(env, pw):
    return await env.http.post("/auth/login", json={"email": "a@example.com", "password": pw})


@pytest.mark.asyncio
async def test_correct_logins_never_lock_anyone_out(login_env):
    for _ in range(10):
        assert (await _login(login_env, "right-password")).status_code == 200
    assert login_env.redis.values == {}


@pytest.mark.asyncio
async def test_only_failed_logins_count_and_the_limit_then_blocks(login_env):
    for _ in range(3):
        assert (await _login(login_env, "wrong")).status_code == 401
    blocked = await _login(login_env, "right-password")          # even the right password waits it out
    assert blocked.status_code == 429
    assert blocked.json()["detail"]["error"] == "RATE_LIMITED"


@pytest.mark.asyncio
async def test_a_correct_login_resets_the_failures(login_env):
    for _ in range(2):
        assert (await _login(login_env, "wrong")).status_code == 401
    assert (await _login(login_env, "right-password")).status_code == 200
    assert login_env.redis.values == {}
    for _ in range(2):                                            # the budget is full again
        assert (await _login(login_env, "wrong")).status_code == 401


@pytest.mark.asyncio
async def test_a_redis_hiccup_after_the_password_check_does_not_break_login(login_env):
    login_env.redis.fail_delete = True
    assert (await _login(login_env, "right-password")).status_code == 200
