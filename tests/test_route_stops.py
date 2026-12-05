"""Route checkpoints become stops (destinations of a route map). In-memory SQLite, no rover."""
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.db.models as m
from app.db.session import Base
from app.robot import stops
from app.robot.routes import sync_routes_with_stops


@pytest_asyncio.fixture()
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture()
async def robot(db):
    r = m.Robot(name="rover", api_key_hash="x")
    db.add(r)
    await db.commit()
    return r


def cps(*rooms, start=3, gap=6):
    """Checkpoints at 100 cm intervals along x, one every `gap` steps."""
    return [{"x": 100.0 * (i + 1), "y": 0.0, "room": room, "step": start + gap * i} for i, room in enumerate(rooms)]


def route(slot, name, rooms, steps=20):
    status = {"dests": [{"i": slot, "n": name, "c": steps, "q": len(rooms), "r": rooms[-1] if rooms else -1}]}
    amap = {slot: {"ok": True, "steps": steps, "path": [[0, 0], [100 * max(len(rooms), 1), 0]], "cps": cps(*rooms)}}
    return status, amap


async def sync(db, robot, status, amap):
    return await sync_routes_with_stops(db, robot, None, status, maps=amap)


async def rows(db, robot):
    result = await db.execute(select(m.Destination).where(m.Destination.robot_id == str(robot.id)))
    return sorted(result.scalars().all(), key=lambda d: (d.route_slot if d.route_slot is not None else 99, d.stop_order if d.stop_order is not None else -1))


# ------------------------------------------------------------------------------------ parsing
def test_checkpoints_are_cleaned_and_ordered():
    raw = [
        {"x": 1, "y": 2, "room": 103, "step": 15},
        {"x": 0, "y": 0, "room": 0, "step": 1},                 # the dock is never a stop
        {"x": 1, "y": 1, "room": 101, "step": 3},
        {"x": 9, "y": 9, "room": 101, "step": 30},              # a repeat of 101 is ignored
        {"x": 1, "y": 1, "room": 1000, "step": 40},             # out of range
        {"room": "abc"},
        "junk",
        None,
    ]
    out = stops.normalize_checkpoints(raw)
    assert [c["room"] for c in out] == [101, 103]
    assert stops.normalize_checkpoints(None) == [] and stops.normalize_checkpoints({"a": 1}) == []


def test_path_is_cleaned():
    assert stops.normalize_path([[0, 0], [1.5, "2"], ["x", 1], [3], None]) == [[0.0, 0.0], [1.5, 2.0]]
    assert len(stops.normalize_path([[i, i] for i in range(2000)])) == 500


# ------------------------------------------------------------------------------------ sync
@pytest.mark.asyncio
async def test_one_recording_past_three_rooms_gives_three_stops(db, robot):
    status, amap = route(0, "Pharmacy", [101, 102, 103])
    destinations, result = await sync(db, robot, status, amap)
    await db.commit()
    all_rows = await rows(db, robot)
    assert len(all_rows) == 3 and len(destinations) == 1                    # one route, three stops
    assert [(d.stop_order, d.stop_room, d.marker_id) for d in all_rows] == [(0, 101, 101), (1, 102, 102), (2, 103, 103)]
    assert [d.name for d in all_rows] == ["Room 101", "Room 102", "Pharmacy"]  # the route name is the final stop
    assert {d.route_slot for d in all_rows} == {0} and len({d.route_map_id for d in all_rows}) == 1
    assert all_rows[0].x == pytest.approx(1.0) and all_rows[2].x == pytest.approx(3.0)   # cm -> m
    assert (result.route_maps, result.stops, result.created) == (1, 3, 2)

    route_map = (await db.execute(select(m.RouteMap))).scalar_one()
    assert route_map.name == "Pharmacy" and route_map.steps == 20 and route_map.route_slot == 0
    assert [c["room"] for c in route_map.checkpoints_json] == [101, 102, 103]
    assert route_map.path_json == [[0.0, 0.0], [300.0, 0.0]]


@pytest.mark.asyncio
async def test_a_route_without_markers_stays_a_single_destination(db, robot):
    status, amap = route(1, "Dock", [])
    await sync(db, robot, status, amap)
    await db.commit()
    (only,) = await rows(db, robot)
    assert only.route_slot == 1 and only.stop_room is None and only.stop_order is None
    assert only.route_map_id is not None                                    # still has a map to draw


@pytest.mark.asyncio
async def test_syncing_twice_changes_nothing(db, robot):
    status, amap = route(0, "Pharmacy", [101, 102, 103])
    await sync(db, robot, status, amap)
    await db.commit()
    first = [(d.id, d.name, d.stop_room, d.stop_order) for d in await rows(db, robot)]
    _, again = await sync(db, robot, status, amap)
    await db.commit()
    assert [(d.id, d.name, d.stop_room, d.stop_order) for d in await rows(db, robot)] == first
    assert again.created == 0 and again.retired == 0
    assert len((await db.execute(select(m.RouteMap))).scalars().all()) == 1


@pytest.mark.asyncio
async def test_a_renamed_stop_keeps_its_name_after_the_next_sync(db, robot):
    status, amap = route(0, "Pharmacy", [101, 102, 103])
    await sync(db, robot, status, amap)
    await db.commit()
    middle = next(d for d in await rows(db, robot) if d.stop_room == 102)
    middle.name = "Kitchen"
    await db.commit()
    await sync(db, robot, status, amap)
    await db.commit()
    assert next(d for d in await rows(db, robot) if d.stop_room == 102).name == "Kitchen"


@pytest.mark.asyncio
async def test_stops_defined_in_advance_are_adopted_by_room(db, robot):
    lab = await stops.create_stop(db, robot, "Lab", 102)
    pharmacy = await stops.create_stop(db, robot, "Pharmacy", 103)
    lonely = await stops.create_stop(db, robot, "Storage", 500)             # never recorded
    await db.commit()
    assert (lab.marker_id, lab.route_slot, lab.route_map_id) == (102, None, None)

    status, amap = route(0, "Route A", [101, 102, 103])
    await sync(db, robot, status, amap)
    await db.commit()
    by_room = {d.stop_room: d for d in await rows(db, robot)}
    assert by_room[102].id == lab.id and by_room[102].name == "Lab" and by_room[102].route_slot == 0
    assert by_room[103].name == "Pharmacy"                                  # the route end took the planned name
    assert by_room[101].name == "Room 101"
    assert await db.get(m.Destination, pharmacy.id) is None, "the duplicate planned row was merged away"
    assert by_room[500].id == lonely.id and by_room[500].route_slot is None  # still waiting for a recording
    assert len(by_room) == 4


@pytest.mark.asyncio
async def test_re_recording_with_other_rooms_retires_the_old_stops(db, robot):
    status, amap = route(0, "Pharmacy", [101, 102, 103])
    await sync(db, robot, status, amap)
    await db.commit()
    status2, amap2 = route(0, "Pharmacy", [101, 104])
    _, result = await sync(db, robot, status2, amap2)
    await db.commit()
    now = await rows(db, robot)
    assert [(d.stop_room, d.stop_order) for d in now] == [(101, 0), (104, 1)]
    assert now[1].name == "Pharmacy" and result.retired >= 1


@pytest.mark.asyncio
async def test_an_old_middle_stop_that_becomes_the_end_does_not_break_uniqueness(db, robot):
    status, amap = route(0, "Pharmacy", [101, 102, 103])
    await sync(db, robot, status, amap)
    await db.commit()
    status2, amap2 = route(0, "Pharmacy", [101, 102])                       # 102 is now the end
    await sync(db, robot, status2, amap2)
    await db.commit()
    now = await rows(db, robot)
    assert [(d.stop_room, d.stop_order) for d in now] == [(101, 0), (102, 1)]
    assert len({d.id for d in now}) == 2


@pytest.mark.asyncio
async def test_a_stop_with_deliveries_is_kept_when_it_leaves_the_route(db, robot):
    status, amap = route(0, "Pharmacy", [101, 102, 103])
    await sync(db, robot, status, amap)
    await db.commit()
    end, mid = [d for d in await rows(db, robot) if d.stop_room in (103, 102)][::-1]
    db.add(m.Delivery(robot_id=str(robot.id), destination_id=str(mid.id), requester_id=await _user(db), status=m.DeliveryStatus.IDLE))
    await db.commit()
    status2, amap2 = route(0, "Pharmacy", [101, 103])
    _, result = await sync(db, robot, status2, amap2)
    await db.commit()
    kept = await db.get(m.Destination, mid.id)
    assert kept is not None and kept.route_slot is None and kept.route_map_id is None
    assert any("deliveries" in n for n in result.notes)


async def _user(db):
    u = m.User(email="u@example.com", password_hash="x", name="U", role=m.UserRole.USER)
    db.add(u)
    await db.flush()
    return u.id


@pytest.mark.asyncio
async def test_two_routes_are_independent(db, robot):
    status = {"dests": [
        {"i": 0, "n": "East", "c": 12, "q": 2, "r": 102},
        {"i": 1, "n": "West", "c": 14, "q": 2, "r": 202},
    ]}
    amap = {0: {"steps": 12, "path": [[0, 0], [200, 0]], "cps": cps(101, 102)},
            1: {"steps": 14, "path": [[0, 0], [0, 200]], "cps": cps(201, 202)}}
    await sync(db, robot, status, amap)
    await db.commit()
    now = await rows(db, robot)
    assert [(d.route_slot, d.stop_room) for d in now] == [(0, 101), (0, 102), (1, 201), (1, 202)]
    assert len((await db.execute(select(m.RouteMap))).scalars().all()) == 2


@pytest.mark.asyncio
async def test_without_maps_the_old_behaviour_is_unchanged(db, robot):
    status = {"dests": [{"i": 0, "n": "Home", "c": 10, "q": 0, "r": -1}]}
    await sync_routes_with_stops(db, robot, None, status)                    # no maps: nothing about stops
    await db.commit()
    (only,) = await rows(db, robot)
    assert only.name == "Home" and only.is_home and only.stop_room is None
    assert (await db.execute(select(m.RouteMap))).first() is None


# ------------------------------------------------------------------------------------ create_stop
@pytest.mark.asyncio
async def test_rooms_are_handed_out_lowest_free_first(db, robot):
    a = await stops.create_stop(db, robot, "A")
    b = await stops.create_stop(db, robot, "B")
    c = await stops.create_stop(db, robot, "C", 3)
    d = await stops.create_stop(db, robot, "D")
    assert [x.stop_room for x in (a, b, c, d)] == [1, 2, 3, 4]
    assert all(x.marker_id == x.stop_room for x in (a, b, c, d))


@pytest.mark.asyncio
async def test_a_room_used_by_a_recorded_route_is_not_handed_out_again(db, robot):
    status, amap = route(0, "Pharmacy", [1, 2, 3])
    await sync(db, robot, status, amap)
    await db.commit()
    assert (await stops.create_stop(db, robot, "New")).stop_room == 4


@pytest.mark.asyncio
async def test_room_rules(db, robot):
    await stops.create_stop(db, robot, "A", 7)
    with pytest.raises(stops.RoomInUseError):
        await stops.create_stop(db, robot, "B", 7)
    for bad in (0, 1000, -5):
        with pytest.raises(ValueError):
            await stops.create_stop(db, robot, "X", bad)
    for bad_name in ("", "   ", "x" * 101):
        with pytest.raises(ValueError):
            await stops.create_stop(db, robot, bad_name)


@pytest.mark.asyncio
async def test_no_free_room_left(db, robot, monkeypatch):
    async def everything(_db, _robot_id):
        return set(range(1, 1000))
    monkeypatch.setattr(stops, "used_rooms", everything)
    with pytest.raises(stops.NoFreeRoomError):
        await stops.create_stop(db, robot, "X")


@pytest.mark.asyncio
async def test_rooms_are_per_robot(db, robot):
    other = m.Robot(name="other", api_key_hash="x")
    db.add(other)
    await db.commit()
    assert (await stops.create_stop(db, robot, "A")).stop_room == 1
    assert (await stops.create_stop(db, other, "A")).stop_room == 1


# ------------------------------------------------------------------------------------ derived state
@pytest.mark.asyncio
async def test_stop_state_tells_end_intermediate_and_unrecorded_apart(db, robot):
    await stops.create_stop(db, robot, "Waiting", 500)
    status, amap = route(0, "Pharmacy", [101, 102, 103])
    await sync(db, robot, status, amap)
    await db.commit()
    ends = await stops.route_end_orders(db, str(robot.id))
    states = {d.stop_room: stops.stop_state(d, ends.get(str(d.route_map_id))) for d in await rows(db, robot)}
    assert states == {101: "intermediate", 102: "intermediate", 103: "route_end", 500: "unrecorded"}
    legacy = m.Destination(name="Plain", robot_id=str(robot.id), route_slot=4)
    assert stops.stop_state(legacy, None) is None
