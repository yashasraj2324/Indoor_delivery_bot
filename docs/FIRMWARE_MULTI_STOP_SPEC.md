# Firmware change specification: deliver to any stop of a recorded route

**Status: specification only. No firmware file has been changed.**
Target file: `firmware/smartmate_main/smartmate_main.ino` of the SMART-MATE 2.1 firmware (line numbers below refer to
that file as shipped in `SMART-MATE_2.1_gptBROWSER_PHONE_CAMERA.zip`). The ESP32-CAM sketch does not change.

## 1. Why this is needed

A recording can already pass several marker rooms: every marker the ESP32-CAM reads while recording is stored as a
checkpoint step (`recAddCheckpoint`, line 687; `onQrSeen`, line 695), and `GET /api/map?i=<slot>` lists them all as
`cps: [{x, y, room, step}]`. The backend and the app turn each checkpoint room into a **stop**, a destination of that
route (see `MULTI_STOP_INTERFACES.md`).

What the firmware cannot do is *serve* a stop that is not the end of the route:

| Limit in the firmware today | Where | Effect |
|---|---|---|
| A run always queues every recorded step | `startRun`, lines 704-717 (`for i = 0..nSteps-1`) | The rover cannot stop at an earlier room; it drives to the route end. |
| The API cannot name a stop | `hAction`, `delivery` line 1099 and `replay` line 1098 read only `ref` | There is no way to ask for "room 102". |
| Return-home retraces the whole route from the end | `startRun(.., ret=true)`, line 709 (`for i = nSteps-1..0`); `return` action line 1110 | From a mid-route stop the rover would drive the *whole* route backwards, i.e. away from home and past the wall it just passed. **This is the reason that stopping early alone (F1) is unsafe.** |
| Arrival, receiver code and the wait state are tied to the end of the queue | `finishRun`, lines 722-729 (`ST_DELIV -> ST_WAIT`) | A shortened queue would reuse this correctly, so no change is needed here. |

Until these changes exist the backend refuses a booking for a mid-route stop (`409 STOP_NEEDS_FIRMWARE`) and
only the route's last stop can be delivered to. A route that ends at the destination works exactly as before.

Hard limits that remain even after this change: 5 saved routes (`MAXDEST`, line 89) and a fixed step budget per route
(`MAXSTEPS`, line 88). One recording can now hold several destinations, which is what lifts the practical limit.

## 2. Required changes

Each change is backward compatible: **without the new `to` parameter the firmware behaves exactly as it does today.**

### F1. A run can end at a chosen stop

* **What:** `startRun(St kind, bool ret, int stopRoom = -1)`. For a forward run with `stopRoom >= 0`, queue only the steps
  `steps[0] .. steps[qi]` where `qi` is the index of the checkpoint step (`dir == 'Q'`) whose `ms` equals `stopRoom`
  (the stop's own checkpoint verification stays in the queue). Remember it in two new globals
  `int16_t runStopRoom` and `int16_t runStopIdx` (`-1` when the run is the whole route).
* **Where:** `startRun`, lines 704-721; new globals next to `exN/exIdx`, line 110.
* **Why:** the executor, the checkpoint verification, obstacle detours and `finishRun` (-> `ST_WAIT`, receiver code) already work on
  whatever is in `ex[]`, so truncating the queue is the smallest change that makes the rover stop and wait at that room.
* **Returns:** `false` when the room is not on the route, so callers can refuse.

### F2. `delivery` and `replay` accept `to=<room>`

* **What:** read an optional `to` (1-999). If present and not found on the selected route, answer
  `jr(false, "Stop ROOM <n> is not on this route")` (HTTP 409 like the other refusals) and do not start. Otherwise call
  `startRun(ST_DELIV / ST_PLAY, false, to)` and log `"Delivery #<id> to stop ROOM <n>"`.
* **Where:** `hAction`, lines 1098-1099 (`replay`, `delivery`).
* **Why:** it is the only place the backend can say which stop it wants. The backend sends `to` only for a stop that is not the
  route end, so the unchanged call path stays identical for existing deliveries.

### F3. `return` retraces only the part that was driven

* **What:** `startRun(ST_RET, true)` reverses `steps[(runStopIdx >= 0 ? runStopIdx : nSteps) - 1] .. steps[0]` (skipping `'Q'`
  as today) instead of always starting at `nSteps - 1`. Persist `runStopIdx` to NVS (key `rs`) when the rover starts waiting at
  a stop, and clear it when the rover reaches `ST_HOME`, on `zero`, on `record` and on `cancel`.
* **Where:** `startRun` return branch, lines 707-717; `finishRun`, lines 722-734 (save/clear); `hAction` `return` line 1110.
* **Why:** this is what makes a mid-route stop safe. Persisting it means a power cycle while waiting at a stop does not make the
  next `return` drive the wrong way. With no stored value the behaviour is the current one (whole route).

### F4. Advertise the capability and the rooms

* **What:** in `/api/info` and `/api/status` add `"caps":["multi_stop"]`, set `"fw":"2.2"`, and give every route its ordered
  checkpoint rooms: `"rooms":[101,102,103]`. In `/api/status` also report `"stop": <room or -1>` while a stop-limited run is active.
* **Where:** `hInfo`, line 1013; `hStatus`, line 971 (the `dests` array it already builds).
* **Why:** the backend enables stop deliveries **only** when the rover says it can (`app/robot/capabilities.py`), so an old
  rover is never sent a command it would misinterpret, and an unreachable rover counts as "not supported".

### F5. More steps per route

* **What:** `MAXSTEPS` 80 -> 120. Each stop costs one step (its `'Q'` entry).
* **Where:** line 88. `ex[MAXSTEPS + 3]` (line 110) grows with it; `Step` is 4 bytes with padding, so a route blob is at most
  480 bytes in NVS and `ex[]` about 490 bytes of RAM. `dc` (step count) is stored as a `uchar`, so 120 still fits. The JSON strings in
  `hStatus`/`hMap` are built with `reserve(3200)`; raise it if `/api/map` for a full route exceeds it.
* **Why:** a route that passes three rooms spends steps on markers as well as on driving.

### F6. Host-simulation tests

* **What:** extend `tests/sim.cpp` (the harness that compiles the sketch against `tests/mock/Arduino.h`) with: record a route past
  rooms 101, 102, 103; `delivery&to=102` queues exactly the steps up to the 2nd checkpoint; the rover waits (`ST_WAIT`) with a receiver
  code; `return` retraces only the steps before that checkpoint; `to=999` is refused; a simulated reboot while waiting keeps `rs`;
  no `to` behaves as before. Keep the existing 63 + 20 checks green on both ESP32 core 2.x and 3.x.
* **Where:** `tests/sim.cpp`, `tests/run_tests.sh`.

## 3. Risks and how they are handled

| Risk | Mitigation |
|---|---|
| Wrong return path from a stop | F3: bounded retrace, persisted index, cleared on zero/record/cancel/home; bench test first (below). |
| Open-loop drift grows with a longer route | Unchanged problem. Each stop is verified by its QR marker (existing), and the dock marker verifies the return. |
| The return trip skips checkpoints | Existing behaviour (camera faces away on the way back); only the dock marker is checked. |
| Old backend with new firmware, or new backend with old firmware | New firmware ignores nothing: without `to` it is today's firmware. New backend checks `caps` first and refuses stop deliveries on old firmware. |
| A delivery to a stop uses a stale route | The backend re-reads `/api/map` and re-syncs stops after every recording (`POST /admin/robots/{id}/sync-routes`). |

## 4. Rollout and test plan

1. Implement F1-F5, run `tests/run_tests.sh` (F6) on a host with ESP32 core 2.x and 3.x.
2. Flash to a bench unit with the **wheels off the floor**. Record a route past three markers; deliver to the middle stop and check
   the log shows the stop-limited run and the wait; press `return` and confirm only the first part is retraced.
3. Floor test at low speed with a spotter and the physical power switch within reach.
4. Update the README / `QR_NAVIGATION.md` tables to say a route may pass several rooms and any of them can be a delivery target.
5. Backend: nothing to deploy. With `"caps":["multi_stop"]` in `/api/info` the capability endpoint reports `multi_stop: true`, bookings
   for mid-route stops are accepted and the dispatch sends `to=<room>`. To rehearse without hardware, give `scripts/fake_rover.py`
   the same `caps`/`to` behaviour first.

## 5. What works without any firmware change

* Several stops on one recording are detected, shown on the floor plan, named and given printable markers.
* The route's last stop can be booked and delivered to (the normal flow).
* Arrival is checked against the destination's ArUco marker with the mounted phone's camera (advisory).
* Separate recordings for separate destinations, up to the 5 route slots.
