"""Stops, floor plan, markers, capabilities, booking rules and the ArUco arrival check, end to end on SQLite
with a fake rover. No MySQL, Redis or hardware needed."""
from types import SimpleNamespace

import cv2
import httpx
import numpy as np
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.db.models as m
from app.admin import robots as admin_robots
from app.auth.dependencies import get_current_user
from app.db.session import Base, get_db
from app.robot import arrival_check, capabilities, telemetry
from app.robot import router as robot_router
from app.robot.aruco import detect_ids
from app.robot.client import Esp32Client
from app.robot.delivery_state_machine import InvalidTransitionError, _stop_room_to_visit
from tests.test_markers_aruco import phone_frame


# ------------------------------------------------------------------------------------ fake rover
class FakeRover:
    """Serves /api/info, /api/status, /api/map and the phone camera like the firmware does."""

    def __init__(self):
        self.caps: list[str] = []
        self.down = False
        self.frame: bytes | None = None
        self.info_calls = 0
        self.requests: list[httpx.Request] = []
        self.routes = [{"i": 0, "n": "Pharmacy", "c": 20, "q": 3, "r": 103}]
        self.maps = {0: {"ok": True, "steps": 20, "path": [[0, 0], [100, 0], [300, 0]], "end": [300, 0],
                         "cps": [{"x": 100, "y": 0, "room": 101, "step": 3},
                                 {"x": 200, "y": 0, "room": 102, "step": 9},
                                 {"x": 300, "y": 0, "room": 103, "step": 15}]}}

    def client(self, **_kw) -> Esp32Client:
        return Esp32Client(base_url="http://rover.test", transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("rover is off")
        self.requests.append(request)
        path, q = request.url.path, dict(request.url.params)
        if path == "/api/info":
            self.info_calls += 1
            body = {"hw": "ABC", "fw": "2.1", "managed": False, "routes": self.routes}
            if self.caps:
                body["caps"] = self.caps
            return httpx.Response(200, json=body)
        if path == "/api/status":
            return httpx.Response(200, json={"state": "IDLE", "dests": self.routes})
        if path == "/api/map":
            slot = int(q["i"])
            return httpx.Response(200, json=self.maps[slot]) if slot in self.maps else httpx.Response(404, json={"ok": False})
        if path == "/api/action":
            return httpx.Response(200, json={"ok": True, "msg": "done"})
        if path == "/phoneframe.jpg":
            return httpx.Response(404) if self.frame is None else httpx.Response(200, content=self.frame)
        return httpx.Response(404)


# ------------------------------------------------------------------------------------ world
@pytest_asyncio.fixture()
async def world(monkeypatch):
    from app.main import app

    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        admin = m.User(email="admin@example.com", password_hash="x", name="Admin", role=m.UserRole.ADMIN)
        user = m.User(email="user@example.com", password_hash="x", name="User", role=m.UserRole.USER)
        robot = m.Robot(name="rover", api_key_hash="x", base_url="http://rover.test")
        s.add_all([admin, user, robot])
        await s.commit()
    rover = FakeRover()
    state = {"user": SimpleNamespace(id=admin.id, role=m.UserRole.ADMIN, is_active=True)}

    async def override_db():
        async with Session() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: state["user"]
    monkeypatch.setattr(capabilities, "client_for", lambda robot: rover.client())
    monkeypatch.setattr(robot_router, "_client_for", lambda robot: rover.client())
    monkeypatch.setattr(admin_robots, "Esp32Client", lambda **kw: rover.client())
    capabilities.clear_cache()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield SimpleNamespace(
            http=http, Session=Session, rover=rover, state=state, robot=robot, admin=admin, user=user,
            as_admin=lambda: state.update(user=SimpleNamespace(id=admin.id, role=m.UserRole.ADMIN, is_active=True)),
            as_user=lambda: state.update(user=SimpleNamespace(id=user.id, role=m.UserRole.USER, is_active=True)),
        )
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)
    capabilities.clear_cache()
    await engine.dispose()


async def sync(world):
    r = await world.http.post(f"/admin/robots/{world.robot.id}/sync-routes")
    assert r.status_code == 200, r.text
    return r.json()


async def destinations(world):
    r = await world.http.get("/destinations", params={"robot_id": str(world.robot.id)})
    assert r.status_code == 200, r.text
    return sorted(r.json(), key=lambda d: (d["stop_order"] is None, d["stop_order"]))


# ------------------------------------------------------------------------------------ sync + floor plan
@pytest.mark.asyncio
async def test_sync_builds_stops_and_the_floor_plan(world):
    out = await sync(world)
    assert (out["route_maps"], out["stops"], out["created_stops"]) == (1, 3, 2)
    dests = await destinations(world)
    assert [(d["stop_room"], d["stop_state"], d["marker_id"]) for d in dests] == [
        (101, "intermediate", 101), (102, "intermediate", 102), (103, "route_end", 103)]
    assert [d["name"] for d in dests] == ["Room 101", "Room 102", "Pharmacy"]
    assert all(d["route_slot"] == 0 and d["route_map_id"] for d in dests)

    plan = (await world.http.get("/route-maps")).json()
    assert len(plan) == 1 and plan[0]["name"] == "Pharmacy" and plan[0]["path"] == [[0, 0], [100, 0], [300, 0]]
    assert [(s["room"], s["is_route_end"]) for s in plan[0]["stops"]] == [(101, False), (102, False), (103, True)]
    assert plan[0]["stops"][0]["x"] == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_users_only_see_route_maps_of_robots_they_may_use(world):
    await sync(world)
    world.as_user()
    assert (await world.http.get("/route-maps")).json() == []
    async with world.Session() as s:
        s.add(m.UserRobotAccess(user_id=str(world.user.id), robot_id=str(world.robot.id), granted_by=str(world.admin.id)))
        await s.commit()
    assert len((await world.http.get("/route-maps")).json()) == 1


# ------------------------------------------------------------------------------------ stops created in advance
@pytest.mark.asyncio
async def test_a_stop_can_be_defined_before_recording(world):
    rid = str(world.robot.id)
    a = await world.http.post("/destinations/stops", json={"robot_id": rid, "name": "Lab"})
    assert a.status_code == 201
    assert (a.json()["stop_room"], a.json()["marker_id"], a.json()["stop_state"]) == (1, 1, "unrecorded")
    b = await world.http.post("/destinations/stops", json={"robot_id": rid, "name": "Office", "room": 7})
    assert b.json()["stop_room"] == 7
    dup = await world.http.post("/destinations/stops", json={"robot_id": rid, "name": "Again", "room": 7})
    assert dup.status_code == 409 and dup.json()["detail"]["error"] == "ROOM_IN_USE"
    assert (await world.http.post("/destinations/stops", json={"robot_id": rid, "name": "X", "room": 0})).status_code == 422
    assert (await world.http.post("/destinations/stops", json={"robot_id": rid, "name": ""})).status_code == 422
    assert (await world.http.post("/destinations/stops", json={"robot_id": "nope", "name": "X"})).status_code == 404
    world.as_user()
    assert (await world.http.post("/destinations/stops", json={"robot_id": rid, "name": "X"})).status_code == 403


@pytest.mark.asyncio
async def test_a_planned_stop_is_adopted_when_the_route_is_recorded(world):
    rid = str(world.robot.id)
    lab = (await world.http.post("/destinations/stops", json={"robot_id": rid, "name": "Lab", "room": 102})).json()
    await sync(world)
    dests = await destinations(world)
    assert len(dests) == 3
    adopted = next(d for d in dests if d["stop_room"] == 102)
    assert adopted["id"] == lab["id"] and adopted["name"] == "Lab" and adopted["stop_state"] == "intermediate"


# ------------------------------------------------------------------------------------ markers
@pytest.mark.asyncio
async def test_marker_images(world):
    stop = (await world.http.post("/destinations/stops", json={"robot_id": str(world.robot.id), "name": "Lab", "room": 42})).json()
    base = f"/destinations/{stop['id']}/marker.png"

    aruco = await world.http.get(base, params={"kind": "aruco", "px": 400})
    assert aruco.status_code == 200 and aruco.headers["content-type"] == "image/png"
    assert detect_ids(aruco.content) == [42]

    qr = await world.http.get(base, params={"kind": "qr", "px": 500})
    text, _p, _ = cv2.QRCodeDetector().detectAndDecode(cv2.imdecode(np.frombuffer(qr.content, np.uint8), cv2.IMREAD_GRAYSCALE))
    assert text == "SMATE:ROOM:42"

    sheet = await world.http.get(base)                                   # default = the printable sheet
    assert detect_ids(sheet.content) == [42]

    assert (await world.http.get(base, params={"px": 10})).status_code == 422
    assert (await world.http.get(base, params={"kind": "pdf"})).status_code == 422
    assert (await world.http.get("/destinations/missing/marker.png")).status_code == 404
    async with world.Session() as s:                                      # a plain route destination has no marker room
        plain = m.Destination(name="Plain", robot_id=str(world.robot.id), route_slot=4)
        s.add(plain)
        await s.commit()
    nope = await world.http.get(f"/destinations/{plain.id}/marker.png")
    assert nope.status_code == 409 and nope.json()["detail"]["error"] == "NOT_A_STOP"
    world.as_user()
    assert (await world.http.get(base)).status_code == 403


# ------------------------------------------------------------------------------------ capabilities
@pytest.mark.asyncio
async def test_capabilities_are_read_from_the_rover_and_cached(world):
    caps = (await world.http.get("/robot/capabilities")).json()
    assert caps["multi_stop"] is False and caps["reachable"] is True and caps["firmware"] == "2.1"
    assert (caps["max_routes"], caps["max_steps"], caps["aruco"], caps["qr"]) == (5, 80, "DICT_5X5_1000", "SMATE:ROOM:{n}")
    await world.http.get("/robot/capabilities")
    assert world.rover.info_calls == 1, "the second answer comes from the cache"

    world.rover.caps = ["multi_stop"]
    capabilities.clear_cache()
    assert (await world.http.get("/robot/capabilities")).json()["multi_stop"] is True

    world.rover.down = True
    capabilities.clear_cache()
    off = (await world.http.get("/robot/capabilities")).json()
    assert off["reachable"] is False and off["multi_stop"] is False        # unknown counts as unsupported
    world.as_user()                                                        # any signed-in user may read it
    assert (await world.http.get("/robot/capabilities")).status_code == 200


# ------------------------------------------------------------------------------------ booking rules
async def book(world, destination_id):
    return await world.http.post("/deliveries", json={"robot_id": str(world.robot.id), "destination_id": destination_id})


@pytest.mark.asyncio
async def test_only_the_route_end_can_be_booked_until_the_firmware_supports_stops(world):
    await sync(world)
    dests = {d["stop_room"]: d for d in await destinations(world)}
    mid = await book(world, dests[101]["id"])
    assert mid.status_code == 409 and mid.json()["detail"]["error"] == "STOP_NEEDS_FIRMWARE"
    assert (await book(world, dests[103]["id"])).status_code == 201          # the route end works today

    world.rover.caps = ["multi_stop"]                                        # a firmware that can stop mid-route
    capabilities.clear_cache()
    assert (await book(world, dests[101]["id"])).status_code == 201


@pytest.mark.asyncio
async def test_a_stop_that_was_never_recorded_cannot_be_booked(world):
    stop = (await world.http.post("/destinations/stops", json={"robot_id": str(world.robot.id), "name": "Lab"})).json()
    r = await book(world, stop["id"])
    assert r.status_code == 409 and r.json()["detail"]["error"] == "STOP_NOT_RECORDED"


@pytest.mark.asyncio
async def test_the_state_machine_refuses_a_mid_route_stop_without_the_capability(world):
    await sync(world)
    async with world.Session() as s:
        rows = {d.stop_room: d for d in (await s.execute(select(m.Destination))).scalars()}
        assert await _stop_room_to_visit(s, world.robot.id, rows[103]) is None      # the end: whole route
        assert await _stop_room_to_visit(s, world.robot.id, None) is None
        with pytest.raises(InvalidTransitionError):
            await _stop_room_to_visit(s, world.robot.id, rows[102])
        world.rover.caps = ["multi_stop"]
        capabilities.clear_cache()
        assert await _stop_room_to_visit(s, world.robot.id, rows[102]) == 102


@pytest.mark.asyncio
async def test_dispatch_names_the_stop_only_when_asked(world):
    client = world.rover.client()
    await client.dispatch_route(0, "REF-1")
    await client.dispatch_route(0, "REF-2", stop_room=102)
    actions = [dict(r.url.params) for r in world.rover.requests if r.url.path == "/api/action"]
    assert actions == [
        {"name": "select", "i": "0"}, {"name": "delivery", "ref": "REF-1"},
        {"name": "select", "i": "0"}, {"name": "delivery", "ref": "REF-2", "to": "102"},
    ]


# ------------------------------------------------------------------------------------ arrival check
async def delivery_for(world, destination_room: int | None):
    async with world.Session() as s:
        dest = m.Destination(name="D", robot_id=str(world.robot.id), route_slot=0,
                             stop_room=destination_room, marker_id=destination_room)
        s.add(dest)
        await s.flush()
        d = m.Delivery(robot_id=str(world.robot.id), destination_id=str(dest.id), requester_id=str(world.admin.id),
                       status=m.DeliveryStatus.ARRIVED)
        s.add(d)
        await s.commit()
        return str(d.id)


async def result_of(world, delivery_id):
    async with world.Session() as s:
        d = await s.get(m.Delivery, delivery_id)
        events = [e.type for e in (await s.execute(select(m.Event).where(m.Event.type.like("delivery.marker_%")))).scalars()]
        return d.marker_check, d.marker_checked_at, events


@pytest.mark.asyncio
async def test_arrival_check_verifies_the_marker(world):
    did = await delivery_for(world, 77)

    async def frame():
        return phone_frame(120, ident=77)

    out = await arrival_check.check_arrival_marker(did, session_factory=world.Session, fetch_frame=frame, timeout_s=1)
    check, at, events = await result_of(world, did)
    assert out == "VERIFIED" and check == "VERIFIED" and at is not None
    assert events == ["delivery.marker_verified"]


@pytest.mark.asyncio
async def test_the_delivery_api_returns_the_marker_check(world):
    did = await delivery_for(world, 77)
    before = (await world.http.get(f"/deliveries/{did}")).json()
    assert before["marker_check"] is None and before["marker_checked_at"] is None

    async def frame():
        return phone_frame(120, ident=77)

    await arrival_check.check_arrival_marker(did, session_factory=world.Session, fetch_frame=frame, timeout_s=1)
    after = (await world.http.get(f"/deliveries/{did}")).json()
    assert after["marker_check"] == "VERIFIED" and after["marker_checked_at"]


@pytest.mark.asyncio
async def test_arrival_check_flags_a_missing_marker_but_does_not_touch_the_delivery_state(world):
    did = await delivery_for(world, 77)

    async def wrong():
        return phone_frame(120, ident=9)

    out = await arrival_check.check_arrival_marker(did, session_factory=world.Session, fetch_frame=wrong, timeout_s=0.3)
    assert out == "NOT_SEEN"
    async with world.Session() as s:
        d = await s.get(m.Delivery, did)
        assert d.status == m.DeliveryStatus.ARRIVED                         # advisory: nothing else changes
        warn = (await s.execute(select(m.Event).where(m.Event.type == "delivery.marker_not_seen"))).scalar_one()
        assert warn.severity == m.EventSeverity.WARN


@pytest.mark.asyncio
async def test_arrival_check_is_skipped_without_a_camera_or_without_a_marker(world):
    async def nothing():
        return None

    with_marker = await delivery_for(world, 77)
    assert await arrival_check.check_arrival_marker(with_marker, session_factory=world.Session, fetch_frame=nothing, timeout_s=0.3) == "SKIPPED"
    no_marker = await delivery_for(world, None)
    assert await arrival_check.check_arrival_marker(no_marker, session_factory=world.Session, fetch_frame=nothing, timeout_s=0.3) == "SKIPPED"
    assert (await result_of(world, no_marker))[0] == "SKIPPED"


@pytest.mark.asyncio
async def test_a_broken_camera_never_raises_into_the_delivery(world):
    did = await delivery_for(world, 77)

    async def boom():
        raise RuntimeError("camera exploded")

    assert await arrival_check.check_arrival_marker(did, session_factory=world.Session, fetch_frame=boom, timeout_s=0.3) is None
    assert (await result_of(world, did))[0] is None
    assert await arrival_check.check_arrival_marker("missing", session_factory=world.Session) is None
    assert arrival_check._running == set()


@pytest.mark.asyncio
async def test_arrival_triggers_the_check_exactly_once(world, monkeypatch):
    scheduled: list[str] = []

    async def no_broadcast(_d):
        return None

    monkeypatch.setattr(telemetry, "schedule_marker_check", scheduled.append)
    monkeypatch.setattr(telemetry, "_broadcast_delivery", no_broadcast)
    async with world.Session() as s:
        dest = m.Destination(name="D", robot_id=str(world.robot.id), route_slot=0, stop_room=5, marker_id=5)
        s.add(dest)
        await s.flush()
        delivery = m.Delivery(robot_id=str(world.robot.id), destination_id=str(dest.id), requester_id=str(world.admin.id),
                              status=m.DeliveryStatus.GO_TO_DESTINATION, state_history_json=[])
        s.add(delivery)
        await s.commit()

        waiting = {"state": "WAITING", "d": {"active": True, "verified": False}}
        await telemetry._sync_delivery(s, world.robot, waiting)
        await telemetry._sync_delivery(s, world.robot, waiting)             # the next poll: already ARRIVED
        assert (await s.get(m.Delivery, delivery.id)).status == m.DeliveryStatus.ARRIVED
    assert scheduled == [str(delivery.id)]


@pytest.mark.asyncio
async def test_the_check_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(arrival_check.settings, "ARUCO_ENABLED", False)
    arrival_check.schedule_marker_check("anything")          # must not create a task or raise
    assert arrival_check._tasks == set()


# ------------------------------------------------------------------------------------ auth
@pytest.mark.asyncio
async def test_every_new_route_requires_a_login(world):
    from app.main import app

    spec = app.openapi()["paths"]
    for path, method in [("/route-maps", "get"), ("/destinations/stops", "post"), ("/destinations/{destination_id}/marker.png", "get"),
                         ("/robot/capabilities", "get"), ("/robot/camera/markers", "get")]:
        assert spec[path][method].get("security"), f"{method.upper()} {path} is open"
    world.as_user()
    assert (await world.http.get("/robot/camera/markers")).status_code == 403


@pytest.mark.asyncio
async def test_camera_markers_endpoint(world):
    assert (await world.http.get("/robot/camera/markers")).json() == {"frame": False, "ids": []}
    world.rover.frame = phone_frame(120, ident=12)
    assert (await world.http.get("/robot/camera/markers")).json() == {"frame": True, "ids": [12]}
    world.rover.down = True
    assert (await world.http.get("/robot/camera/markers")).status_code == 503
