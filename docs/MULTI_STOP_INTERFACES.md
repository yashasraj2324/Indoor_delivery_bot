# Multi-stop routes and markers: backend and app interface

One recording can pass several marker rooms. Each room is a **stop**, a destination of that route. This page is the
contract between the backend and the Android app. Firmware changes that would let the rover stop at an earlier room
are specified separately in `FIRMWARE_MULTI_STOP_SPEC.md`.

## Concepts

| Term | Meaning |
|---|---|
| Route (slot) | One recording saved on the rover, 0-4. The firmware keeps at most 5. |
| Route map | The backend's copy of a route: polyline (cm from the start) and its checkpoints. Table `route_maps`. |
| Stop | A marker room on a route = one `destinations` row with `stop_room`, `stop_order`, `marker_id`, `route_map_id`. |
| Route end | The stop with the highest `stop_order`. The rover can always be sent there (today's behaviour). |
| Intermediate stop | Any earlier stop. Deliverable only when the rover reports `multi_stop`. |
| Unrecorded stop | A stop defined in advance (name + room) that no recorded route passes yet. |
| Room / marker id | One number per stop (1-999; 0 is the dock). QR `SMATE:ROOM:<n>` (read by the rover) and ArUco `DICT_5X5_1000` id `<n>` (read by the backend) carry the same number. |

## Flow

1. **Plan (optional):** `POST /destinations/stops` gives a stop a name and a room. Print its marker sheet and place it.
2. **Record:** drive the rover past the placed markers. The firmware stores each marker it reads as a checkpoint.
3. **Save and sync:** the app saves the route, then `POST /admin/robots/{id}/sync-routes`. Checkpoint rooms become stops; a stop created
   in step 1 is adopted by its room number; the route name becomes the name of the last stop.
4. **Book:** `POST /deliveries` with the stop as `destination_id`.
5. **Arrive:** when the rover waits for the recipient the backend looks for the destination's ArUco marker in the mounted phone's camera
   frames for up to `ARUCO_VERIFY_TIMEOUT_S` (15 s) and stores `marker_check`. It is advisory and never blocks a delivery.

## Endpoints

| Method and path | Who | Purpose |
|---|---|---|
| `POST /admin/robots/{id}/sync-routes` | admin | Read routes, polylines and checkpoints from the rover; build route maps and stops. Returns `route_maps`, `stops`, `created_stops`, `retired_stops`, `notes`. |
| `GET /destinations?robot_id=` | signed in | Destinations incl. the new fields below. |
| `POST /destinations/stops` `{robot_id, name, room?}` | admin | Define a stop before recording. Room auto-assigned (lowest free 1-999) when omitted. `409 ROOM_IN_USE`, `409 NO_FREE_ROOM`, `422 INVALID_STOP`. |
| `GET /destinations/{id}/marker.png?kind=aruco\|qr\|sheet&px=60-2000` | admin | Printable marker. `sheet` = A4 at 150 dpi with both markers, the name and the print size (>= 12 cm). `409 NOT_A_STOP` for a destination without a room. |
| `GET /route-maps?robot_id=` | signed in, robots the user may use | Floor plan data: per route `path` (cm) and `stops[]`. |
| `GET /robot/capabilities` | signed in | `{reachable, firmware, multi_stop, caps, max_routes, max_steps, qr, aruco}` read from the rover's `/api/info`; cached 30 s. Unreachable counts as `multi_stop: false`. |
| `GET /robot/camera/markers` | admin | ArUco ids in the newest camera frame, to check a marker is where the camera sees it. |

### Destination (new fields)

`route_map_id`, `stop_room`, `stop_order`, `marker_id`, `stop_state` = `route_end` \| `intermediate` \| `unrecorded` \| null (not a stop).
Existing fields are unchanged; `x`/`y` of a stop are metres from the route's start (dead reckoning, **not** a map-frame position).

### Delivery (new fields)

`marker_check` = `VERIFIED` \| `NOT_SEEN` \| `SKIPPED` \| null, `marker_checked_at`. `SKIPPED` means no camera frame arrived or the
destination has no marker; it says nothing either way.

### Booking errors added to `POST /deliveries`

| HTTP | `error` | When |
|---|---|---|
| 409 | `STOP_NOT_RECORDED` | The stop has no recorded route yet. |
| 409 | `STOP_NEEDS_FIRMWARE` | An intermediate stop while the rover does not report `multi_stop`. |

The same rule is enforced again when the route is started, so a stop cannot slip through a queued booking.

## Events log

`destination.stop_created`, `delivery.marker_verified` (INFO), `delivery.marker_not_seen` (WARN), `delivery.marker_skipped` (INFO).

## Data model

* `route_maps(id, robot_id, route_slot, name, steps, path_json, checkpoints_json, synced_at)`, unique `(robot_id, route_slot)`.
* `destinations` + `route_map_id`, `stop_room`, `stop_order`, `marker_id`; unique `(route_map_id, stop_room)`.
* `deliveries` + `marker_check`, `marker_checked_at`.
* Migration `d4a7c2f19b63` (follows `b7f1c2d3e4a5`), tested up, down and up again on MySQL 8.

## Configuration

`ARUCO_ENABLED` (default true), `ARUCO_VERIFY_TIMEOUT_S` (default 15). OpenCV (`opencv-python-headless`), `numpy` and `qrcode[pil]` are now
backend dependencies. If OpenCV cannot be loaded the arrival check records `SKIPPED` and nothing else changes.

## Known limits

* Intermediate stops cannot be delivered to until the firmware change in `FIRMWARE_MULTI_STOP_SPEC.md`.
* At most 5 routes; a recording holds at most the firmware's step budget (80 today, each stop costs one step).
* ArUco is read by the backend from the mounted phone (about 320x240, a few frames per second). Detection was verified on synthetic frames
  (a 30 px marker is found even with rotation, blur and noise); real printed markers, lighting and motion blur still have to be tried on the rover.
* The rover itself reads QR only; ArUco does not guide the rover.
