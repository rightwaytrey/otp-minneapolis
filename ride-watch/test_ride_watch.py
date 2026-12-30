#!/usr/bin/env python3
"""Tests for ride-watch. Stdlib only:  python3 ride-watch/test_ride_watch.py

Three layers:
  * synthetic streams that exercise each rule and the state machine in
    isolation,
  * a replay of the real 2026-07-29 telemetry, which asserts that the
    afternoon's incident is actually caught and that the rider would not
    have been paged more than twice, and
  * the ride thread: lifecycle and push cadence, replayed against both real
    logs, with tmux and `claude` behind stubs.

Nothing here spawns a process, touches tmux, or reaches the network.
"""

import atexit
import datetime
import glob
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ride_watch  # noqa: E402
from ride_watch import (  # noqa: E402
    Log, RideWatch, Trip, read_pushover_creds, ride_thread_sessions,
    run_replay)


def quiet_watch(watch_dir, replay=True, spawn_thread=None, push_line=None,
                thread_enabled=None, kill_thread=None):
    """A watcher whose daemon log does not spam the test runner.

    report_dir is pinned under the temp dir: _report_path stats the vault to
    pick a non-colliding name, and a test must neither read the rider's real
    notes nor hand back a path pointing into them.

    stream_path is pinned for the same reason. The adoption path reads the
    stream back (_recover_go_mode_starts), and its default is
    current_log_path() — today's real telemetry, tens of megabytes of the
    rider's actual rides. A test that adopts must not go anywhere near it:
    it is slow, it is not reproducible, and a test asserting on what is or
    is not in the stream would be asserting on what the rider did this
    morning. Tests that want records there write them to this path.

    plan_paths is pinned for the third time over the same reason, and since
    24.2 it matters more than it did: arming a report deadline now READS both
    plan files (to count how often they already name the ride) rather than
    only hashing them, so leaving the default would have every ride-ending
    test read a megabyte of the rider's real backlog. Tests about the
    promotion gate write to these two.

    thread_enabled is pinned for the fourth (75.27): left as None, RideWatch
    falls back to the module constant THREAD_ENABLED, which is read from
    RIDE_THREAD_ENABLED at import — and the documented way to run anything
    near this daemon safely sets it to 0. That turned 88 tests red (every one
    that hands in a stub thread and expects it spawned). True is what a
    plain `python3 ride-watch/test_ride_watch.py` has always run with: a test
    that wants a thread hands in its stub, a replay with no stub never spawns
    (_begin_ride_thread), and the two live (replay=False) watchers here open
    no trip. With tmux, claude and curl stubbed on PATH the suite calls none
    of them, with the switch at 0 or unset. A test about the kill switch
    passes False.
    """
    if thread_enabled is None:
        thread_enabled = True
    log = Log(os.path.join(watch_dir, "daemon.log"), echo=False)
    reports = os.path.join(watch_dir, "reports")
    os.makedirs(reports, exist_ok=True)
    watch = RideWatch(dry_run=True, replay=replay, watch_dir=watch_dir, log=log,
                      spawn_thread=spawn_thread, push_line=push_line,
                      thread_enabled=thread_enabled, report_dir=reports,
                      kill_thread=kill_thread)
    watch.stream_path = os.path.join(watch_dir, "stream.jsonl")
    watch.board_fetch = lambda: None      # never touch the live board (47.3)
    watch.plan_paths = [os.path.join(watch_dir, "backlog.md"),
                        os.path.join(watch_dir, "record.md")]
    return watch


def read_text(path):
    with open(path) as f:
        return f.read()


def report_requests(watch_dir):
    """Every request file in the dir. The name carries the ride's start time
    (one file per ride, not per session), so tests match on the session stem."""
    return sorted(glob.glob(os.path.join(
        watch_dir, "report-request-%s-*.json" % SESSION)))

# Where the real day files are looked for: the sink's mirror first, then any
# directories in RIDE_WATCH_REAL_LOGS (os.pathsep-separated) — a place to keep
# a day the prune has already deleted.
REAL_LOG_DIRS = [os.path.join(os.path.expanduser("~"), "otp-debug-logs")] + [
    d for d in os.environ.get("RIDE_WATCH_REAL_LOGS", "").split(os.pathsep)
    if d]
REAL_LOGS_MISSING = []
_REAL_LOG_INFLATED = []


def real_log(name):
    """The real day file `name` as a plain path a test can open, or a path
    that does not exist (so the test's own skip names it).

    75.27: scripts/prune-debug-logs.sh gzips a closed day after 3 days and
    deletes the .gz after 90. The 07-29 / 07-31 / 08-10 incident days existed
    only as .jsonl.gz from the prune's first run (cae049c, 2026-08-17), so
    every test that looked for the plain file skipped — 14 of them, the
    founding incident's among them — and the suite still said OK; the 07-29
    .gz itself went on 2026-10-29. That is how eecfbcb removed the 07-29 page
    (22.3) without one red test. So: the plain file if there is one (09-03..
    09-06 and 10-03 have both, and the plain one is what these tests were
    written against), else the .gz inflated once per run into a temp dir that
    is removed at exit. A file that is in neither form is listed on stderr
    when the suite loads: a skip is not a pass.
    """
    for d in REAL_LOG_DIRS:
        plain = os.path.join(d, name)
        if os.path.exists(plain):
            return plain
    for d in REAL_LOG_DIRS:
        packed = os.path.join(d, name + ".gz")
        if os.path.exists(packed):
            if not _REAL_LOG_INFLATED:
                tmp = tempfile.mkdtemp(prefix="ride-watch-real-logs-")
                atexit.register(shutil.rmtree, tmp, ignore_errors=True)
                _REAL_LOG_INFLATED.append(tmp)
            out = os.path.join(_REAL_LOG_INFLATED[0], name)
            if not os.path.exists(out):
                with gzip.open(packed, "rb") as src, open(out, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            return out
    REAL_LOGS_MISSING.append(name)
    return os.path.join(REAL_LOG_DIRS[0], name)


REAL_LOG = real_log("debug-2026-07-29.jsonl")

# The 2026-07-29 incident: the app swapped the itinerary out from under the
# rider while they were aboard the Orange Line, flipped the trip id, and then
# claimed one stop remaining at the very start of the leg.
INCIDENT_START_MS = 1785364020000
INCIDENT_END_MS = 1785364400000

T0 = 1785360000000  # arbitrary base for synthetic streams
SESSION = "test-session"
# The rider's phone, as the sink writes it (envelope `deviceId` -> `device`).
DEVICE = "dev-mt7rztrf-z96e5zno"

# The 2026-09-02 white screen, in the shape the client would now report it.
# Taken from otprr lib/util/debug-log-boot.js: a window `error` becomes
# `{kind: "boot-error", message, stack, source, line, col, bundle,
# sinceBootMs, storage}` and rides the ordinary beacon envelope, so the sink
# writes it alongside `session` / `device` / `href` / `ua` and an entry `id`.
BOOT_MESSAGE = "undefined is not an object (evaluating 'e.routes.map')"
BOOT_HREF = ("capacitor://localhost#/?ui_activeItinerary=0&routeLock=%7B%22"
             "routes%22%3Anull%7D")
BOOT_SOURCE = "capacitor://localhost/js/main.f3a9c1.js"
BOOT_STACK = ("@capacitor://localhost/js/main.f3a9c1.js:2:117439\n"
              "Ha@capacitor://localhost/js/main.f3a9c1.js:2:284012")
BOOT_STORAGE = [{"k": "otpDeviceId", "n": 22},
                {"k": "otpGoModeSession", "n": 48213},
                {"k": "otpDebugLog", "n": 1}]
BUNDLE = "2026.0902.3"
NATIVE = "1.0.54"


def transit_itinerary():
    """A walk -> bus -> walk itinerary, shaped like a real START_GO_MODE."""
    return {
        "itinerary": {
            "startTime": T0,
            "endTime": T0 + 1800000,
            "duration": 1800,
            "legs": [
                {"mode": "WALK", "transitLeg": False,
                 "from": {"name": "Home"}, "to": {"name": "Stop A"}},
                # routeId/tripId as the real payload carries them: since
                # same-route-transfer (15.4) the summary keeps both, and the
                # builder's riding()/vehicle_match() already speak these ids.
                {"mode": "BUS", "transitLeg": True,
                 "route": {"shortName": "5", "longName": "Route 5",
                           "gtfsId": "1:5"},
                 "routeId": "1:5", "tripId": "1:100",
                 "headsign": "Downtown",
                 "from": {"name": "Stop A"}, "to": {"name": "Stop B"}},
                {"mode": "WALK", "transitLeg": False,
                 "from": {"name": "Stop B"}, "to": {"name": "Work"}},
            ],
        }
    }


def replacement_itinerary(route_id="1:21", trip_id="1:400", short="21",
                          end_offset=2400000, drop_first_walk=False):
    """A plan that is genuinely a DIFFERENT journey from transit_itinerary().

    aboard-swap is now exempt from a swap that keeps every route id and the
    arrival time (17.9a), so a test that swaps `transit_itinerary()` for itself
    is a test of the exemption, not of the rule. Everything here that tests the
    rule swaps this in instead: a different route, and an arrival 10 minutes
    later.

    `drop_first_walk` reproduces the shape the exemption is FOR — the
    boarded-earlier splice of 2026-09-15 15:36:33 dropped the spent walk leg
    and changed nothing else — so a test can hold the routes and the arrival
    fixed while the leg list changes.
    """
    itin = transit_itinerary()["itinerary"]
    if drop_first_walk:
        # Arrival deliberately untouched: the 15:36:33 splice kept 16:32:43.
        itin["legs"] = itin["legs"][1:]
        return {"itinerary": itin}
    itin["endTime"] = T0 + end_offset
    bus = itin["legs"][1]
    bus["route"] = {"shortName": short, "longName": "Route %s" % short,
                    "gtfsId": route_id}
    bus["routeId"] = route_id
    bus["tripId"] = trip_id
    return {"itinerary": itin}


class StreamBuilder:
    """Builds a synthetic JSONL-shaped event stream with a moving clock."""

    def __init__(self, session=SESSION, t=T0, device=None):
        self.session = session
        # The real records carry the phone's id. It is what tells a remount
        # (new session id, same device) from a second phone.
        self.device = device
        self.t = t
        self.events = []
        # Entry ids are minted densely per session by the client
        # (debug-log-entry.js) and are what intake's dedup ring keys on when
        # they are present. Two records that are genuinely distinct — the
        # buffered bundle_health and the beacon carrying the same verdict —
        # carry different ids on purpose, so the builder mints them too.
        self._entry_seq = 0

    def _entry_id(self):
        self._entry_seq += 1
        return "%s-%d" % (self.session, self._entry_seq)

    def _envelope(self, **fields):
        """The keys the sink writes onto every record from a beacon batch."""
        ev = {"t": self.t, "recv": self.t / 1000.0, "session": self.session,
              "id": self._entry_id(), "href": BOOT_HREF,
              "ua": ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X)"
                     " AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148")}
        if self.device:
            ev["device"] = self.device
        ev.update(fields)
        self.events.append(ev)
        return self

    def boot_error(self, message=BOOT_MESSAGE, bundle=BUNDLE,
                   kind="boot-error", since_ms=412, **kw):
        """A crash beacon, exactly as debug-log-boot.js captureBootError sends
        it: no `type` and no `event`, which is why _process could not see it.
        """
        rec = {"kind": kind, "message": message, "stack": BOOT_STACK,
               "source": BOOT_SOURCE, "line": 2, "col": 117439,
               "sinceBootMs": since_ms, "storage": BOOT_STORAGE}
        if bundle is not None:
            rec["bundle"] = bundle
        rec.update(kw)
        return self._envelope(**rec)

    def boot_rejection(self, message="Load failed", **kw):
        """An unhandledrejection: message and stack only, no source/line."""
        rec = {"kind": "boot-rejection", "message": message,
               "stack": BOOT_STACK, "sinceBootMs": 900, "storage": None,
               "source": None, "line": None, "col": None}
        rec.update(kw)
        return self._envelope(**rec)

    def bundle(self, version=BUNDLE, native=NATIVE):
        """`recordSessionEvent('bundle', bundle)` — otprr lib/main.js."""
        return self._envelope(kind="session", event="bundle",
                              version=version, native=native)

    def bundle_health(self, confirmed=True, reason=None):
        """The 5s health gate's verdict (native-updates.ts)."""
        return self._envelope(
            kind="session", event="bundle_health", confirmed=confirmed,
            reason=reason or ("confirmed" if confirmed else "not-rendered"))

    def at(self, offset_ms):
        self.t = T0 + offset_ms
        return self

    def advance(self, ms):
        self.t += ms
        return self

    def action(self, typ, payload=None, **kw):
        ev = {"type": typ, "payload": payload or {}, "t": self.t,
              "session": self.session, "recv": self.t / 1000.0, "kind": "action"}
        if self.device:
            ev["device"] = self.device
        ev.update(kw)
        self.events.append(ev)
        return self

    def console(self, level, args):
        self.events.append({"kind": "console", "level": level, "args": args,
                            "t": self.t, "session": self.session,
                            "recv": self.t / 1000.0})
        return self

    def start(self, payload=None):
        return self.action("START_GO_MODE", payload or transit_itinerary())

    def swap(self, **kw):
        """An itinerary replacement that really replaces the itinerary.

        A bare `.start()` mid-trip now reads as a route-preserving swap and is
        exempt (17.9a), which is correct and is not what most of these tests
        are about.
        """
        return self.action("START_GO_MODE", replacement_itinerary(**kw))

    def onboard_commit(self, **kw):
        """The onboard picker's commit: CLEAR_ONBOARD then START_GO_MODE.

        3 ms apart on the real stream (2026-09-15 15:43:28.647 / .650) and the
        only trace a rider's alight pick leaves — the commit carries no reroute
        marker at all, which is why it read as automatic (17.9b).
        """
        self.action("CLEAR_ONBOARD")
        return self.advance(3).swap(**kw)

    def stop(self):
        return self.action("STOP_GO_MODE")

    def progress(self, leg=1, prog=10.0, status="on_track", stops=None,
                 next_stop="Stop B", dest=None, speed=None):
        p = {"currentLegIndex": leg, "currentLegProgress": prog,
             "status": status, "nextStopName": next_stop}
        if speed is not None:
            # The client's smoothed ground speed, in the stream since long
            # before the daemon read it. access-leg-transit-speed is entirely
            # about this number on a leg that cannot produce it.
            p["riderSpeedMps"] = speed
        if stops is not None:
            p["stopsRemaining"] = stops
        if dest is not None:
            # Straight-line metres to the destination. In the real stream
            # since 2026-08-28; it is what tells a re-plan that converges from
            # one that does not.
            p["distanceToDestination"] = dest
        return self.action("UPDATE_PROGRESS", p)

    # Downtown Minneapolis, and a metre is ~9e-6 degrees of latitude — enough
    # to express "jittered in place" and "actually went somewhere" without a
    # geo library. The shape matches the real payload (coords at the top of
    # the payload, not nested under `position`).
    LAT, LON = 44.97780, -93.26500

    def position(self, lat=None, lon=None, accuracy=5.0):
        return self.action("UPDATE_POSITION", {
            "coords": {"latitude": self.LAT if lat is None else lat,
                       "longitude": self.LON if lon is None else lon,
                       "accuracy": accuracy},
            "timestamp": self.t})

    def position_metres_north(self, metres, **kw):
        return self.position(lat=self.LAT + metres * 9.0e-6, **kw)

    def notification(self, title="Turn right on Village Lane",
                     message="In 173 ft, then bear right on Village Terrace",
                     ntype="TURN_ALERT", nid=None):
        """An ADD_NOTIFICATION shaped like the real ones, id and all.

        The id carries a fresh Date.now() on every fire — that is the app bug
        that produced the 7/31 storm, so the fixture reproduces it.
        """
        return self.action("ADD_NOTIFICATION", {
            "id": nid or "UPCOMING_TURN_1785518021000_0_prepare_%d" % self.t,
            "title": title, "message": message, "type": ntype,
            "priority": "medium"})

    def riding(self, trip_id="1:100", vehicle="1:900", leg=1):
        return self.action("SET_RIDING", {
            "tripId": trip_id, "vehicleId": vehicle, "legIndex": leg,
            "routeId": "1:5", "headsign": "Downtown", "boardedAt": self.t})

    def vehicle_match(self, vehicle="1:900", trip_id="1:100",
                      confidence="confirmed", distance=40.0, consecutive=1):
        """A live-vehicle match, as UPDATE_VEHICLE_MATCH carries it.

        A rider who is genuinely aboard produces these continuously — which is
        why aboard-swap now asks for a recent one before believing the sticky
        riding fact.
        """
        return self.action("UPDATE_VEHICLE_MATCH", {
            "consecutiveMatches": consecutive, "emptyPolls": 0,
            "match": {"confidence": confidence, "vehicleId": vehicle,
                      "tripId": trip_id, "label": "8140",
                      "distanceMeters": distance}})

    def confirm_vehicle(self, vehicle="1:900", trip_id="1:100",
                        label="8228", distance=215.7):
        """CONFIRM_VEHICLE — the matcher (or the rider's own "I'm on the bus"
        flow) naming the vehicle the riding fact is about. It lands 2 ms
        before SET_RIDING on the real stream (2026-09-21 09:22:10.536/.538).
        """
        return self.action("CONFIRM_VEHICLE", {
            "confidence": "confirmed", "vehicleId": vehicle,
            "tripId": trip_id, "label": label, "distanceMeters": distance,
            "lastSeen": self.t})

    def clear_riding(self):
        """A bare CLEAR_RIDING. The app does not dispatch this on alighting
        (TRANSITION_LEG's reducer does that) or on STOP_GO_MODE."""
        return self.action("CLEAR_RIDING")

    def transition_leg(self, leg):
        """The app advancing to a new leg. Its reducer — not any action —
        is what clears the riding fact on alighting."""
        return self.action("TRANSITION_LEG", {"legIndex": leg})

    # The destination of the synthetic trips below, and a point a comfortable
    # 2 km away for a plan that stops short of it.
    DEST = (44.81655, -93.30986)

    def reroute_snapshot(self, ends=None, to=None, itineraries=1):
        """The periodic alternatives capture, in the shape the real one has.

        `request.to` is what was asked for; each itinerary's last leg's `to`
        is where that plan actually ends. Those two points are the whole
        content of the record as far as this daemon is concerned.
        """
        to = to or self.DEST
        ends = ends or [to]
        legs_for = lambda end: [{"mode": "BICYCLE",
                                 "to": {"lat": end[0], "lon": end[1],
                                        "name": "Destination"}}]
        return self.action("REROUTE_SNAPSHOT", {
            "tMs": self.t,
            "request": {"departArrive": "NOW",
                        "from": {"lat": self.LAT, "lon": self.LON,
                                 "name": "Current location"},
                        "modes": [{"mode": "TRANSIT"}, {"mode": "BICYCLE"}],
                        "to": {"lat": to[0], "lon": to[1],
                               "name": "2345 Old Shakopee Road West"}},
            "response": {"data": {"plan": {"itineraries": [
                {"legs": legs_for(end)}
                for end in (ends * itineraries)[:max(1, itineraries)]]}}}})

    def destination_unreachable(self, message="Still 1670m from 2345 Old "
                                              "Shakopee Road West and re-"
                                              "planning isn't closing the gap."):
        """The client's own give-up notification (DESTINATION_UNREACHABLE)."""
        return self.notification(
            title="This is as close as routing gets", message=message,
            ntype="DESTINATION_UNREACHABLE",
            nid="DESTINATION_UNREACHABLE_destination_%d" % self.t)

    def route_match(self, dist, leg=1, on_route=True, stamp=None):
        """`stamp` = matchedAtMs (the client sends it since otprr 033f0be52);
        omitted = an older client, which the rejoin rule treats as unknown."""
        p = {"legIndex": leg, "distanceFromRoute": dist,
             "progressAlongLeg": 0.1, "isOnRoute": on_route}
        if stamp is not None:
            p["matchedAtMs"] = stamp
        return self.action("UPDATE_ROUTE_MATCH", p)

    def location(self, pathname, first=False):
        """A `@@router/LOCATION_CHANGE`, in the shape the real records carry.

        `action` is "POP" because that is what every one of the thirteen
        LOCATION_CHANGE records in the 09-04 session says — including the
        three teardowns and the rider's own navigations — which is precisely
        why the rule does not read it.
        """
        return self.action("@@router/LOCATION_CHANGE", {
            "action": "POP", "isFirstRendering": first,
            "location": {"hash": "", "pathname": pathname,
                         "search": "?ui_activeSearch=5pbakifcz"}})

    def query_param(self, payload):
        return self.action("SET_QUERY_PARAM", payload)

    def boarding_prompt(self):
        """The rider tapping "I'm on the bus" (TripSheet.tsx:397). The real
        record carries no payload at all — only the action and its state."""
        return self.action("SHOW_BOARDING_PROMPT")

    def nearby_vehicles(self, vehicles=None):
        """The matcher's only output. Its ABSENCE is the signal."""
        return self.action("UPDATE_NEARBY_VEHICLES", vehicles or [])

    def vehicle_feed(self, route="1:5", metres=600.0, vehicle="1:900",
                     label="32141", trip_id="1:879781"):
        """A REALTIME_VEHICLE_POSITIONS_RESPONSE: the feed the trip sheet
        polls every ~20 s while the boarding prompt says it found nothing."""
        return self.action("REALTIME_VEHICLE_POSITIONS_RESPONSE", {
            "routeId": route,
            "vehicles": [{"vehicleId": vehicle, "tripId": trip_id,
                          "label": label, "routeId": route,
                          "lat": self.LAT + metres * 9.0e-6, "lon": self.LON,
                          "seconds": int(self.t / 1000)}]})

    def onboard_optimize(self, stops):
        """START_ONBOARD_OPTIMIZE. `stops` is [(stopId, name, epoch)] — no
        coordinates, exactly like the real payload."""
        return self.action("START_ONBOARD_OPTIMIZE", {"candidates": [
            {"stopId": sid, "stopName": name, "busArrivalEpoch": epoch,
             "realtime": False} for (sid, name, epoch) in stops]})

    def candidate_snapshot(self, name, epoch, metres=0.0):
        """The per-candidate plan request, which is the only record that
        says where a candidate stop actually is (`request.from`)."""
        return self.action("ONBOARD_CANDIDATE_SNAPSHOT", {
            "request": {"busArrivalEpoch": epoch,
                        "from": {"lat": self.LAT + metres * 9.0e-6,
                                 "lon": self.LON, "name": name},
                        "query": "query Plan(...)"},
            "response": {"data": {"plan": {"itineraries": []}}}})

    def note(self, text, session=None, source=None, image=None, **extra):
        """A rider note exactly as the Flask sidecar writes it to the JSONL."""
        rec = {
            "kind": "rider-note", "event": "RIDER_NOTE", "text": text,
            "t": self.t, "recv": self.t / 1000.0,
            "session": self.session if session is None else session,
            "ip": "10.0.0.5"}
        if source is not None:
            rec["source"] = source
        # The "Share feedback" screen's attachment: the sidecar stores the bytes
        # and writes only the path (preferences_api.py _store_feedback_image).
        if image is not None:
            rec["image"] = image
        rec.update(extra)
        self.events.append(rec)
        return self


# --- the ride thread stub ----------------------------------------------------
# The suite must never start a tmux session or a real `claude`: it costs money,
# it takes ten seconds per spawn, and the rider's own threads live in the same
# namespace. RideWatch takes `spawn_thread`/`push_line` for exactly this, so the
# tests exercise the real lifecycle, cadence and digest code against a thread
# that is only pretending.

PUSH_KINDS = (
    ("trip started", "start"),
    ("leg ", "leg"),
    ("finding [", "finding"),
    ("rider note:", "note"),
    ("trip ended", "end"),
    ("still riding", "heartbeat"),
)


class StubThread:
    """Records what would have been pushed, and the digest as it was then.

    Reading the digest at push time is the point: asserting on the file after
    the ride would only prove the last write, and the promise is that the
    thread is never handed a stale picture.
    """

    def __init__(self, ok=True):
        self.ok = ok
        self.spawns = []               # [(tmux_name, display_name)]
        self.pushes = []               # [{name, line, digest}]
        self.kills = []                # panes the daemon retired, in order

    def spawn(self, name, display):
        self.spawns.append((name, display))
        return self.ok

    def push(self, name, line):
        path = line.rsplit(" — digest: ", 1)[-1]
        with open(path) as f:
            digest = f.read()
        self.pushes.append({"name": name, "line": line, "digest": digest})
        return True

    def kill(self, name):
        self.kills.append(name)
        return True

    def lines(self):
        return [p["line"] for p in self.pushes]

    def kinds(self):
        """Each push classified by its milestone, or 'other' if it is not one."""
        out = []
        for line in self.lines():
            body = line.split("[ride-watch] ", 1)[-1]
            out.append(next((kind for prefix, kind in PUSH_KINDS
                             if body.startswith(prefix)), "other"))
        return out

    def of_kind(self, kind):
        return [p for p, k in zip(self.pushes, self.kinds()) if k == kind]


class TmuxLikeStubThread(StubThread):
    """A stub that refuses a duplicate session name, the way tmux does.

    The 8/31 fault needs both halves of the real spawner's failure path:
    `tmux new-session` returns non-zero with "duplicate session: ride-1852",
    and `_tmux_spawn_blocking` then writes `_thread_status[name] = False` —
    keyed by PANE, so the entry it poisons is shared with whichever trip
    already owns that name. A stub that only returns False reproduces the
    failed spawn but not the collateral damage, which is the whole bug.
    """

    watch = None

    def spawn(self, name, display):
        if any(name == prior for prior, _ in self.spawns):
            self.spawns.append((name, display))
            if self.watch is not None:
                self.watch._thread_status[name] = False
            return False
        return StubThread.spawn(self, name, display)


class NoProcesses:
    """Fails the test if anything tries to start a process.

    The retired reply path spawned `claude -p` from the note handler; this is
    how the suite proves a note is now just a digest push.
    """

    def __enter__(self):
        self._popen = ride_watch.subprocess.Popen
        self._run = ride_watch.subprocess.run

        def forbidden(*a, **kw):
            raise AssertionError("a process was spawned: %r" % (a,))

        ride_watch.subprocess.Popen = forbidden
        ride_watch.subprocess.run = forbidden
        return self

    def __exit__(self, *exc):
        ride_watch.subprocess.Popen = self._popen
        ride_watch.subprocess.run = self._run
        return False


class RuleTestCase(unittest.TestCase):
    """Base: runs a synthetic stream through the real RideWatch code path."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ride-watch-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def run_stream(self, builder, finalize=True, thread=None):
        watch = quiet_watch(
            self.tmp,
            spawn_thread=thread.spawn if thread else None,
            push_line=thread.push if thread else None,
            kill_thread=thread.kill if thread else None)
        for ev in builder.events:
            watch.process(ev)
        if finalize:
            watch.finalize_replay()
        return watch

    def rules(self, watch):
        return [f["rule"] for f in watch.all_findings]

    def find(self, watch, rule):
        return [f for f in watch.all_findings if f["rule"] == rule]


class TestStateMachine(RuleTestCase):
    def test_start_go_mode_opens_a_trip_with_itinerary(self):
        b = StreamBuilder().start().advance(1000).progress()
        watch = self.run_stream(b, finalize=False)
        self.assertIn(SESSION, watch.trips)
        trip = watch.trips[SESSION]
        self.assertEqual(len(trip.itinerary["legs"]), 3)
        self.assertTrue(trip.itinerary["legs"][1]["transit"])
        self.assertEqual(trip.itinerary["legs"][1]["route"], "5")

    def test_stop_go_mode_ends_the_trip(self):
        b = StreamBuilder().start().advance(1000).progress().advance(1000).stop()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.trips, {})
        self.assertEqual(len(watch.ended_trips), 1)
        self.assertEqual(watch.ended_trips[0].end_reason, "stop")

    def test_silence_ends_the_trip(self):
        b = StreamBuilder().start().advance(1000).progress()
        # A later event from another session advances the clock past the
        # 15-minute silence window.
        b.advance(ride_watch.SESSION_TIMEOUT_MS + 60000)
        b.session = "other-session"
        b.action("UPDATE_POSITION", {})
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(watch.ended_trips), 1)
        self.assertEqual(watch.ended_trips[0].end_reason, "timeout")

    def test_second_start_go_mode_is_a_swap_not_a_new_trip(self):
        b = StreamBuilder().start().advance(1000).progress()
        b.advance(1000).start()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(watch.trips), 1)
        self.assertEqual(watch.trips[SESSION].swap_seq, 1)

    def test_trip_adopted_when_daemon_starts_mid_ride(self):
        b = StreamBuilder().advance(1000).progress(stops=5)
        watch = self.run_stream(b, finalize=False)
        self.assertIn(SESSION, watch.trips)
        self.assertTrue(watch.trips[SESSION].adopted)

    def test_malformed_lines_never_crash(self):
        watch = quiet_watch(self.tmp)
        for bad in ['{"not json', '', 'null', '[]', '{"t": "nope"}',
                    '{"type": "UPDATE_PROGRESS"}',
                    '{"type":"SET_RIDING","t":%d,"session":"s","payload":null}' % T0]:
            watch.process_line(bad)
        self.assertEqual(watch.all_findings, [])


class TestRules(RuleTestCase):
    def test_a_stop_count_collapse_pages(self):
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        watch = self.run_stream(b)
        hits = self.find(watch, "stop-count-collapse")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "page")
        self.assertEqual(hits[0]["context"]["prevStops"], 6)

    def test_a_no_collapse_late_in_the_leg(self):
        """One stop left at 80% of the leg is just arrival."""
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=79.0)
        b.advance(1000).progress(stops=1, prog=80.0)
        watch = self.run_stream(b)
        self.assertNotIn("stop-count-collapse", self.rules(watch))

    def test_a_collapse_survives_an_itinerary_swap(self):
        """The real 7/29 shape: the swap is what collapses the count."""
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=4, prog=5.0)
        b.advance(1000).start()                       # itinerary replaced
        b.advance(1000).progress(leg=1, stops=1, prog=0.0)
        watch = self.run_stream(b)
        self.assertIn("stop-count-collapse", self.rules(watch))

    def test_b_stop_count_increase_warns(self):
        b = StreamBuilder().start().advance(1000).progress(stops=3, prog=30.0)
        b.advance(1000).progress(stops=7, prog=31.0)
        watch = self.run_stream(b)
        hits = self.find(watch, "stop-count-increase")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "warn")

    def test_b_increase_excused_by_an_itinerary_swap(self):
        b = StreamBuilder().start().advance(1000).progress(stops=3, prog=30.0)
        b.advance(1000).start()
        b.advance(1000).progress(stops=7, prog=5.0)
        watch = self.run_stream(b)
        self.assertNotIn("stop-count-increase", self.rules(watch))

    def test_c_aboard_swap_pages(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding()
        b.advance(59000).vehicle_match()
        b.advance(1000).swap()
        watch = self.run_stream(b)
        hits = self.find(watch, "aboard-swap")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "page")

    def test_c_no_aboard_swap_without_a_recent_sighting(self):
        """The riding fact alone is not evidence the rider is aboard NOW.

        A confirmed match keeps its confidence long after its vehicle leaves
        the feed, so "aboard" has to be backed by the app actually having seen
        the bus recently.
        """
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding().vehicle_match()
        b.advance(5 * 60000).start()   # last sighting is now 5 min stale
        watch = self.run_stream(b)
        self.assertNotIn("aboard-swap", self.rules(watch))

    def test_c_aboard_swap_still_fires_when_the_swap_lands_on_a_walk_leg(self):
        """The starkest form of the defect must not be the quiet one.

        A swap that puts the rider on a non-transit leg while they are
        physically on a bus is exactly what this rule is for. Requiring a
        transit current leg would have silenced it — measured against the 7/29
        and 8/2 recordings it suppressed two genuine detections and prevented
        no false positive, so it is deliberately not required.
        """
        b = StreamBuilder().start().advance(1000).progress(leg=0, stops=5)
        b.advance(1000).riding(leg=0).vehicle_match()
        # Progress now says leg 1, which the itinerary summary calls a walk.
        b.advance(1000).progress(leg=1, stops=None)
        b.advance(30000).swap()
        watch = self.run_stream(b)
        self.assertIn("aboard-swap", self.rules(watch))

    def test_transition_leg_clears_the_riding_fact_on_alight(self):
        """The app never dispatches CLEAR_RIDING — its TRANSITION_LEG reducer
        does the clearing. Mirroring only action types left the daemon holding
        the fact for the whole 8/2 ride, 53 minutes after the rider got off."""
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        b.advance(1000).riding(leg=1).vehicle_match()
        b.advance(1000).transition_leg(2)          # advanced past the bus leg
        b.advance(30000).start()                   # a bike-leg replan
        watch = self.run_stream(b)
        # No longer aboard, so an ordinary replan is not an aboard-swap.
        self.assertNotIn("aboard-swap", self.rules(watch))

    def test_transition_leg_keeps_the_fact_when_not_past_the_bus_leg(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        b.advance(1000).riding(leg=2).vehicle_match()
        b.advance(1000).transition_leg(2)   # onto the bus leg, not past it
        b.advance(30000).swap()
        watch = self.run_stream(b)
        self.assertIn("aboard-swap", self.rules(watch))

    def test_transition_leg_never_clears_an_unanchored_fact(self):
        """legIndex -1 means aboard but not yet tied to a leg. The app
        deliberately keeps it (asserted in its own riding.ts) — so do we."""
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        b.advance(1000).riding(leg=-1).vehicle_match()
        b.advance(1000).transition_leg(3)
        b.advance(30000).swap()
        watch = self.run_stream(b)
        self.assertIn("aboard-swap", self.rules(watch))

    def test_c_no_aboard_swap_after_explicit_rider_action(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding()
        b.advance(60000).action("SET_ACTIVE_ITINERARY", {"index": 2})
        b.advance(2000).start()
        watch = self.run_stream(b)
        self.assertNotIn("aboard-swap", self.rules(watch))

    def test_c_no_aboard_swap_when_not_riding(self):
        b = StreamBuilder().start().advance(1000).progress()
        b.advance(60000).start()
        watch = self.run_stream(b)
        self.assertNotIn("aboard-swap", self.rules(watch))

    def test_d_riding_flip_pages(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:100", vehicle="1:900")
        b.advance(30000).riding(trip_id="1:222", vehicle="1:901")
        watch = self.run_stream(b)
        hits = self.find(watch, "riding-flip")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "page")
        self.assertEqual(hits[0]["context"]["newTripId"], "1:222")

    def test_d_the_flip_page_names_the_route_not_the_trip_ids(self):
        """75.27: "Trip id flipped 1:1273254 to 1:1273216 on the same leg.
        Board state suspect." reached the lock screen (09-28 twice in replay,
        the live 10-19 ride 17:19:23). A feed trip id is nothing a rider can
        act on; the route is. The ids stay in the summary for triage."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:100", vehicle="1:900")
        b.advance(30000).riding(trip_id="1:222", vehicle="1:901")
        watch = self.run_stream(b)
        sent = [p["body"] for p in watch.push_log if p.get("sent")]
        self.assertEqual(sent, ["App moved you onto a different Downtown trip."
                                " Check the trip sheet still shows your bus."])
        self.assertIn("1:100 -> 1:222",
                      self.find(watch, "riding-flip")[0]["summary"])

    def test_d_no_flip_when_the_trip_id_is_unchanged(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:100")
        b.advance(30000).riding(trip_id="1:100")
        watch = self.run_stream(b)
        self.assertNotIn("riding-flip", self.rules(watch))

    def test_d_no_flip_across_different_legs(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:100", leg=1)
        b.advance(30000).riding(trip_id="1:222", leg=3)
        watch = self.run_stream(b)
        self.assertNotIn("riding-flip", self.rules(watch))

    def test_e_missed_bus_while_riding_pages(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding()
        b.advance(30000).action("ADD_NOTIFICATION", {
            "id": "MISSED_BUS_Route5_StopA_123", "message": "Missed the bus"})
        watch = self.run_stream(b)
        hits = self.find(watch, "missed-bus-while-riding")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "page")

    def test_e_missed_bus_before_boarding_is_normal(self):
        b = StreamBuilder().start().advance(1000).progress()
        b.advance(30000).action("ADD_NOTIFICATION", {
            "id": "MISSED_BUS_Route5_StopA_123", "message": "Missed the bus"})
        watch = self.run_stream(b)
        self.assertNotIn("missed-bus-while-riding", self.rules(watch))

    def test_f_deviated_streak_pages_on_a_transit_leg(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for i in range(12):
            b.advance(10000).progress(stops=5, status="deviated")
        watch = self.run_stream(b)
        hits = self.find(watch, "deviated-streak")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "page")

    def test_f_short_deviation_is_ignored(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for i in range(3):
            b.advance(10000).progress(stops=5, status="deviated")
        b.advance(10000).progress(stops=5, status="on_track")
        watch = self.run_stream(b)
        self.assertNotIn("deviated-streak", self.rules(watch))

    def test_f_deviated_streak_only_warns_off_transit(self):
        walk_only = {"itinerary": {"legs": [
            {"mode": "WALK", "transitLeg": False,
             "from": {"name": "A"}, "to": {"name": "B"}}]}}
        b = StreamBuilder().start(walk_only).advance(1000).progress(leg=0)
        for i in range(12):
            b.advance(10000).progress(leg=0, status="deviated")
        watch = self.run_stream(b)
        hits = self.find(watch, "deviated-streak")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "warn")

    def test_g_gps_gap_warns(self):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress()
        b.advance(ride_watch.GPS_GAP_MS + 15000).progress()
        watch = self.run_stream(b)
        hits = self.find(watch, "gps-gap")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "warn")

    def test_g_gps_gap_is_one_finding_per_gap_not_per_replayed_fix(self):
        # 2026-08-27: the phone came back onto the network and replayed its
        # buffered fixes. Each was NEWER than the last one the daemon had seen
        # (so last_pos_ms advanced) but still far behind the clock, and each
        # used to clear gps_gap_open — so check_timers re-opened the gap on the
        # very next event. Sixteen findings inside one second, the reported gap
        # shrinking 108s -> 60s as the backlog drained.
        b = StreamBuilder().start().advance(1000).position()
        first_fix_t = b.t
        # The clock runs on while no fix arrives.
        b.advance(ride_watch.GPS_GAP_MS + 60000).progress()
        # Now the backlog lands: fixes stamped between the last one and now,
        # each newer than the last but all still stale against the clock.
        for i in range(6):
            b.action("UPDATE_POSITION", {
                "coords": {"latitude": b.LAT, "longitude": b.LON,
                           "accuracy": 5.0},
                "timestamp": first_fix_t + (i + 1) * 5000},
                t=first_fix_t + (i + 1) * 5000)
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "gps-gap")), 1)

    def test_g_gps_gap_reopens_for_a_genuinely_new_gap(self):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(ride_watch.GPS_GAP_MS + 15000).progress()
        b.advance(1000).position()           # fresh fix: gap closes
        b.advance(ride_watch.GPS_GAP_MS + 15000).progress()   # and a new one
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "gps-gap")), 2)

    def test_g_no_gps_gap_after_arrival(self):
        # A phone idle in the rider's pocket at the destination is not a
        # diagnostic event. On 2026-08-27 the first of these fired two minutes
        # after the rider reached 4Front, and the wording said "mid-trip".
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).action("SET_ARRIVED", 1)
        b.advance(ride_watch.GPS_GAP_MS + 15000).progress()
        watch = self.run_stream(b)
        self.assertNotIn("gps-gap", self.rules(watch))

    def test_g_no_deviated_streak_or_stall_after_arrival(self):
        # ~25 of that ride's 42 findings were these two rules judging a trip
        # that had ended: nine deviated-streaks 15:11-17:11 and stalled-progress
        # counting up to 75 minutes, all after arrival at 15:10.
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).action("SET_ARRIVED", 1)
        b.advance(1000).progress(status="deviated")
        b.advance(ride_watch.DEVIATED_STREAK_MS + 5000).progress(
            status="deviated")
        b.advance(ride_watch.STALL_MS + 5000).progress(status="deviated")
        watch = self.run_stream(b)
        rules = self.rules(watch)
        self.assertNotIn("deviated-streak", rules)
        self.assertNotIn("stalled-progress", rules)

    def test_g_deviated_streak_still_fires_before_arrival(self):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(status="deviated")
        b.advance(ride_watch.DEVIATED_STREAK_MS + 5000).progress(
            status="deviated")
        watch = self.run_stream(b)
        self.assertIn("deviated-streak", self.rules(watch))

    def test_g_no_gap_while_fixes_keep_arriving(self):
        b = StreamBuilder().start()
        for i in range(20):
            b.advance(5000).position().progress()
        watch = self.run_stream(b)
        self.assertNotIn("gps-gap", self.rules(watch))

    def test_h_reroute_storm_warns(self):
        b = StreamBuilder().start().advance(1000).progress()
        for i in range(4):
            b.advance(20000).action("START_REROUTE",
                                    {"autoApply": True, "reason": "missed-bus"})
        watch = self.run_stream(b)
        hits = self.find(watch, "reroute-storm")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "warn")

    def test_h_paced_reroutes_are_not_a_storm(self):
        b = StreamBuilder().start().advance(1000).progress()
        for i in range(4):
            b.advance(4 * 60 * 1000).action("START_REROUTE", {"autoApply": True})
        watch = self.run_stream(b)
        self.assertNotIn("reroute-storm", self.rules(watch))

    def test_i_console_errors_are_info_and_deduped(self):
        b = StreamBuilder().start().advance(1000).progress()
        for i in range(3):
            b.advance(1000).console("error", ["boom happened"])
        b.advance(1000).console("warn", ["just a warning"])
        b.advance(1000).console("error", ["a different boom"])
        watch = self.run_stream(b)
        hits = self.find(watch, "console-error")
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["severity"], "info")

    def test_k_notification_repeat_pages(self):
        """The 7/31 storm, in miniature: identical buzzes inside five minutes."""
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        for _ in range(3):
            b.advance(30 * 1000).notification()
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "notification-repeat")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "page")
        # Two, not three, since 2026-08-31: the rule reported storms only
        # after they were over. It fires on the second and latches.
        self.assertEqual(hits[0]["context"]["count"], 2)
        self.assertIn("Turn right on Village Lane", hits[0]["summary"])

    def test_k_two_of_the_same_alert_in_the_window_is_a_storm(self):
        """8/28 evening is why. Five "Off Route" pushes, and the only pair
        inside any five-minute window was 17:12:57 / 17:14:45 — at a threshold
        of three the rule watched the whole storm and said nothing."""
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        b.advance(30 * 1000).notification()
        b.advance(30 * 1000).notification()
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "notification-repeat")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["context"]["count"], 2)

    def test_k_two_of_the_same_alert_far_apart_is_not_a_storm(self):
        """Lowering the count did not widen the window. The same alert twice
        in an hour is an app telling a rider two true things."""
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        b.advance(30 * 1000).notification()
        b.advance(30 * 60 * 1000).notification()
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("notification-repeat", self.rules(watch))

    def test_k_a_drifting_distance_is_still_the_same_alert(self):
        """The 8/28 defeat, exactly: "You are 121m…" and "You are 124m…" are
        one alert about one fault, and the byte key made them two."""
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        for metres in (121, 124):
            b.advance(60 * 1000).notification(
                title="Off Route", ntype="ROUTE_DEVIATION",
                message="You are %dm from the planned route" % metres,
                nid="ROUTE_DEVIATION_deviation_%d" % b.t)
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "notification-repeat")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["context"]["count"], 2)
        self.assertEqual(hits[0]["context"]["key"], "ROUTE_DEVIATION_deviation")

    def test_k_the_turn_stage_is_part_of_the_alert_identity(self):
        """`_prepare` and `_act` are two different things said about one turn
        ("in 300 ft" then "now"), so stripping the timestamp must not collapse
        them — the id stem keeps the cue index and the stage."""
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        for stage in ("prepare", "act"):
            b.advance(30 * 1000).notification(
                nid="UPCOMING_TURN_1785518021000_0_%s_%d" % (stage, b.t))
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("notification-repeat", self.rules(watch))

    def test_k_a_re_posted_notification_is_not_a_second_buzz(self):
        """8/27 13:10:42: the debug-log client re-POSTed a batch, so one
        ROUTE_DEVIATION arrived twice — same `t`, same id, `recv` 208 ms
        apart. It went into the ride notes as an app defect. At a threshold of
        two, counting it would page the rider about a telemetry retry."""
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        b.advance(30 * 1000).notification(
            nid="ROUTE_DEVIATION_deviation_%d" % b.t)
        dup = dict(b.events[-1])
        dup["recv"] = dup["recv"] + 0.208      # the only field that differed
        b.events.append(dup)
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("notification-repeat", self.rules(watch))
        self.assertEqual(watch.duplicate_records, 1)

    def test_k_three_different_alerts_are_not_a_storm(self):
        # Three turns in a row on a fast route is the app working.
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        for turn in ("Turn right on Village Lane", "Turn left on 5th",
                     "Bear right on Hiawatha"):
            b.advance(30 * 1000).notification(title=turn, message=turn)
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("notification-repeat", self.rules(watch))

    def test_k_the_same_alert_spread_over_an_hour_is_not_a_storm(self):
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        for _ in range(3):
            b.advance(20 * 60 * 1000).notification()
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("notification-repeat", self.rules(watch))

    def test_k_a_continuing_storm_is_one_finding_not_fourteen(self):
        # The real ride buzzed 14 times; the rider gets told once.
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        for _ in range(14):
            b.advance(30 * 1000).notification()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "notification-repeat")), 1)

    # -- 24.5: a title that counts down is not a name ------------------------

    def departure_changed(self, b, title, message):
        """One of the 09-21 16:1x DEPARTURE_CHANGED pushes, verbatim.

        All four share the id stem `DEPARTURE_CHANGED_1:2:t64A-b156-sl1C-v64
        :plan`; only the trailing Date.now() differs.
        """
        return b.notification(
            title=title, message=message, ntype="DEPARTURE_CHANGED",
            nid="DEPARTURE_CHANGED_1:2:t64A-b156-sl1C-v64:plan_%d" % b.t)

    def test_k_a_countdown_in_the_title_colliding_is_not_a_repeat(self):
        """2026-09-21 16:19:18, and it cost that ride its one page (24.5).

        Three `DEPARTURE_CHANGED` pushes for the 465 whose titles read
        "465 · 5 min", "465 · 6 min", "465 · 5 min" — the first and third
        collided on 5 by coincidence, with a push of the same alert sitting
        between them in another bucket and all three messages different. The
        daemon paged "same notification 2x in 5 min: 465 · 5 min".
        """
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        self.departure_changed(b.advance(1000), "465 · 5 min",
                               "3 min later · 4 min slack")
        self.departure_changed(b.advance(103 * 1000), "465 · 6 min",
                               "5 min later · 5 min slack")
        self.departure_changed(b.advance(184 * 1000), "465 · 5 min",
                               "7 min later · 5 min slack")
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("notification-repeat", self.rules(watch))

    def test_k_the_fourth_departure_push_does_not_fire_it_either(self):
        """The 16:21:20 push made the two "465 · 5 min" titles adjacent, which
        is what a window-scoped memory of the titles would have missed: by
        then the "6 min" push that proves the title moves has aged out."""
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        self.departure_changed(b.advance(1000), "465 · 5 min",
                               "3 min later · 4 min slack")
        self.departure_changed(b.advance(103 * 1000), "465 · 6 min",
                               "5 min later · 5 min slack")
        self.departure_changed(b.advance(184 * 1000), "465 · 5 min",
                               "7 min later · 5 min slack")
        self.departure_changed(b.advance(122 * 1000), "465 · 5 min",
                               "10 min later · 5 min slack")
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("notification-repeat", self.rules(watch))

    def test_k_the_same_countdown_saying_the_same_thing_is_a_repeat(self):
        """The gate is about a coincidence, not about the alert. Two pushes
        at one reading that also say the same thing are a repeat and page."""
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        self.departure_changed(b.advance(1000), "465 · 5 min",
                               "3 min later · 4 min slack")
        self.departure_changed(b.advance(60 * 1000), "465 · 6 min",
                               "5 min later · 5 min slack")
        self.departure_changed(b.advance(60 * 1000), "465 · 5 min",
                               "3 min later · 4 min slack")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "notification-repeat")), 1)

    def test_k_two_identical_missed_bus_pushes_still_page(self):
        """2026-09-21 17:06:06, the TRUE positive of the same evening: two
        `MISSED_BUS` pushes 21 s apart, byte-identical but for the Date.now()
        the app appends. Whatever 24.5 changes, this must survive."""
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        stem = ("MISSED_BUS_METRO Orange Line_I-35W & Lake St Station"
                "_1790028180000")
        for _ in range(2):
            b.advance(21 * 1000).notification(
                title="Missed bus", ntype="MISSED_BUS",
                message="METRO Orange Line missed · next departure",
                nid="%s_%d" % (stem, b.t))
        hits = self.find(self.run_stream(b, finalize=False),
                         "notification-repeat")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["context"]["key"], stem)

    def test_k_a_title_that_changes_its_words_is_still_an_identity(self):
        """8/27's `CONNECTION_WARNING_…` stem escalates "Tight connection" to
        "Connection at risk", and 8/31 17:19:17 / 17:21:17's two "Connection
        at risk" pushes — 4 min late, then 6 — are a real repeat.

        Two titles of the same SHAPE is what says the title is a reading; two
        titles that differ in their words is the app saying a new thing.
        """
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        stem = "CONNECTION_WARNING_539_I-35W & 98th Street Station Gate C"
        b.advance(60 * 1000).notification(
            title="Tight connection", ntype="CONNECTION_WARNING",
            message="Tight connection — about 118s to catch 539.",
            nid="%s_%d" % (stem, b.t))
        for late in (4, 6):
            b.advance(120 * 1000).notification(
                title="Connection at risk", ntype="CONNECTION_WARNING",
                message="Running %d min late — you may miss 539." % late,
                nid="%s_%d" % (stem, b.t))
        hits = self.find(self.run_stream(b, finalize=False),
                         "notification-repeat")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["summary"],
                         "same notification 2x in 2 min: Connection at risk")

    def test_k_title_shape_takes_the_numbers_out_and_nothing_else(self):
        self.assertEqual(ride_watch.title_shape("465 · 5 min"), "# · # min")
        self.assertEqual(ride_watch.title_shape("465 · 6 min"), "# · # min")
        self.assertNotEqual(ride_watch.title_shape("Tight connection"),
                            ride_watch.title_shape("Connection at risk"))
        self.assertEqual(ride_watch.title_shape(None), "")

    def test_l_progress_without_motion_warns(self):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(leg=1, prog=10.0, stops=5)
        for _ in range(6):                       # jitter inside a few metres
            b.advance(10 * 1000).position_metres_north(1.0)
        b.advance(1000).progress(leg=1, prog=25.0, stops=5)
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "progress-without-motion")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "warn")
        self.assertEqual(hits[0]["context"]["fromPct"], 10.0)
        self.assertEqual(hits[0]["context"]["toPct"], 25.0)
        self.assertLess(hits[0]["context"]["movedMeters"], 15.0)

    def test_l_the_finding_reports_the_frozen_span_not_the_release_tick(self):
        """13.8. "moved 3.4 m" was true of the release second and useless.

        2026-09-09 09:34:27-09:35:11: 45 ticks pinned at 0 %, 74 m of GPS
        travel, then one tick of +8.36 points. The span is the defect; the
        release is where it happens to become visible.
        """
        b = StreamBuilder().start().advance(1000)
        # Thirteen ticks frozen at 10 %, the fix walking 6 m at a time. The
        # motion anchor re-arms every third tick (18 m > 15 m), which is why
        # the release tick below sees almost no movement.
        for i in range(13):
            b.advance(1000).position_metres_north(6.0 * i)
            b.progress(leg=1, prog=10.0, stops=5)
        b.advance(1000).position_metres_north(73.0)
        b.progress(leg=1, prog=25.0, stops=5)
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "progress-without-motion")
        self.assertEqual(len(hits), 1, self.rules(watch))
        span = hits[0]["context"]["frozenSpan"]
        self.assertEqual(span["atPct"], 10.0)
        self.assertEqual(span["ticks"], 13)
        self.assertAlmostEqual(span["meters"], 72.0, delta=1.0)
        self.assertEqual(span["seconds"], 13)
        # The release tick is still reported — it is just no longer the whole
        # story.
        self.assertLess(hits[0]["context"]["movedMeters"], 2.0)
        self.assertIn("frozen at 10%", hits[0]["summary"])

    def test_l_a_single_tick_of_stale_progress_is_not_a_span(self):
        """Two consecutive ticks with different values have no span between
        them, and a finding that invented one would be reporting noise."""
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(leg=1, prog=10.0, stops=5)
        for _ in range(6):
            b.advance(10 * 1000).position_metres_north(1.0)
        b.advance(1000).progress(leg=1, prog=25.0, stops=5)
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "progress-without-motion")
        self.assertEqual(len(hits), 1)
        self.assertNotIn("frozenSpan", hits[0]["context"])

    def test_l_a_leg_change_starts_a_new_span(self):
        """A span is a fact about one leg. 09-09's freeze began at the swap
        that installed the new leg, not before it."""
        b = StreamBuilder().start().advance(1000).position()
        for _ in range(4):
            b.advance(1000).progress(leg=0, prog=10.0)
        b.advance(1000).progress(leg=1, prog=10.0, stops=5)
        watch = self.run_stream(b, finalize=False)
        freeze = watch.trips[SESSION].progress_freeze
        self.assertEqual(freeze["leg"], 1)
        self.assertEqual(freeze["ticks"], 1)

    def test_l_progress_with_real_motion_is_just_travel(self):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(leg=1, prog=10.0, stops=5)
        for i in range(6):                       # 60m per tick: a moving bus
            b.advance(10 * 1000).position_metres_north(60.0 * (i + 1))
        b.advance(1000).progress(leg=1, prog=25.0, stops=5)
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("progress-without-motion", self.rules(watch))

    def test_l_standing_still_with_steady_progress_is_quiet(self):
        b = StreamBuilder().start().advance(1000).position()
        for _ in range(8):
            b.advance(10 * 1000).position_metres_north(1.0)
            b.progress(leg=1, prog=10.0, stops=5)
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("progress-without-motion", self.rules(watch))

    def test_l_a_progress_teleport_on_a_moving_bus_still_warns(self):
        """The 7/29 shape: 35% -> 71% in one second, 6.7m of actual travel.

        A moving rider re-anchors every couple of seconds, so this can only
        fire when the bar outruns the bus inside that window — which is
        exactly what a map-matching relocation looks like.
        """
        b = StreamBuilder().start()
        # 6.5m per second — an Orange Line bus. The anchor resets every third
        # tick (past 15m), so the teleport has to land inside one of those
        # windows to be caught, which is precisely what happened at 17:20:11.
        b.advance(1000).position_metres_north(0.0).progress(
            leg=0, prog=35.0, stops=None)
        b.advance(1000).position_metres_north(6.5).progress(
            leg=0, prog=35.1, stops=None)
        b.advance(1000).position_metres_north(13.0).progress(
            leg=0, prog=70.6, stops=None)
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "progress-without-motion")
        self.assertEqual(len(hits), 1)
        self.assertIn("71%", hits[0]["summary"])
        self.assertLess(hits[0]["context"]["movedMeters"], 15.0)

    def test_l_a_tenth_of_a_point_of_jitter_is_not_a_finding(self):
        """The actual 7/31 numbers: 0.31 -> 0.21 -> 0.31 inside a 7m circle."""
        b = StreamBuilder().start().advance(1000).position()
        for prog in (0.3077, 0.2100, 0.3077):
            b.advance(60 * 1000).position_metres_north(3.0)
            b.progress(leg=0, prog=prog, stops=None)
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("progress-without-motion", self.rules(watch))

    def test_j_distance_spike_warns(self):
        b = StreamBuilder().start().advance(1000).progress()
        b.advance(1000).route_match(50.0)
        b.advance(1000).route_match(3400.0, on_route=False)
        watch = self.run_stream(b)
        hits = self.find(watch, "distance-spike")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "warn")

    def test_j_gradual_drift_is_not_a_spike(self):
        b = StreamBuilder().start().advance(1000).progress()
        for d in (50.0, 400.0, 900.0, 1600.0, 2400.0):
            b.advance(1000).route_match(d)
        watch = self.run_stream(b)
        self.assertNotIn("distance-spike", self.rules(watch))

    def test_k_absurd_match_distance_warns(self):
        """8/2: ~10,268 km to the bus the rider was sitting on — a real
        haversine against a null-island coordinate the feed published."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding()
        b.advance(1000).vehicle_match(distance=10267729.06)
        watch = self.run_stream(b)
        hits = self.find(watch, "match-distance-absurd")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "warn")
        self.assertGreater(hits[0]["context"]["distanceMeters"], 1e6)

    def test_k_absurd_distance_is_reported_once_per_episode(self):
        """It held for the whole 8/2 ride: 582 identical findings, unlatched."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding()
        for _ in range(50):
            b.advance(15000).vehicle_match(distance=10267729.06)
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "match-distance-absurd")), 1)

    def test_k_a_second_episode_is_reported_again(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding()
        b.advance(1000).vehicle_match(distance=10267729.06)
        b.advance(15000).vehicle_match(distance=40.0)      # recovers
        b.advance(15000).vehicle_match(distance=9900000.0)  # and breaks again
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "match-distance-absurd")), 2)

    def test_k_ordinary_feed_lag_is_not_absurd(self):
        """A bus outrunning its own feed position is normal, not a fault."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding()
        b.advance(1000).vehicle_match(distance=1200.0)
        watch = self.run_stream(b)
        self.assertNotIn("match-distance-absurd", self.rules(watch))

    def test_k_sustained_trip_disagreement_warns(self):
        """8/2: the match sat on the ghost trip 1:1191630 while the rider was
        confirmed on 1:1201789 — the disagreement that armed the replan loop."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:1201789")
        b.advance(1000).vehicle_match(trip_id="1:1191630")
        b.advance(ride_watch.MATCH_TRIP_DISAGREE_MS + 5000)
        b.vehicle_match(trip_id="1:1191630")
        watch = self.run_stream(b)
        hits = self.find(watch, "match-trip-disagrees")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "warn")
        self.assertEqual(hits[0]["context"]["matchTripId"], "1:1191630")
        self.assertEqual(hits[0]["context"]["ridingTripId"], "1:1201789")

    def test_k_one_tick_of_disagreement_is_a_rebind_not_a_fault(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:1201789")
        b.advance(1000).vehicle_match(trip_id="1:1191630")
        b.advance(2000).vehicle_match(trip_id="1:1201789")
        b.advance(ride_watch.MATCH_TRIP_DISAGREE_MS + 5000)
        b.vehicle_match(trip_id="1:1201789")
        watch = self.run_stream(b)
        self.assertNotIn("match-trip-disagrees", self.rules(watch))

    def test_k_disagreement_fires_once_not_per_tick(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:1201789")
        for _ in range(12):
            b.advance(ride_watch.MATCH_TRIP_DISAGREE_MS // 2)
            b.vehicle_match(trip_id="1:1191630")
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "match-trip-disagrees")), 1)

    def test_l_stalled_progress_warns(self):
        """8/2 §12: 34 minutes stationary inside a bike leg, 640 m short of the
        destination, every number internally consistent."""
        b = StreamBuilder().start().advance(1000).progress(leg=2, prog=0.0)
        b.advance(1000).position()
        # Sit still, still sending fixes, well past the stall threshold.
        for _ in range(20):
            b.advance(60 * 1000).position_metres_north(1)
        watch = self.run_stream(b)
        hits = self.find(watch, "stalled-progress")
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "warn")
        self.assertGreaterEqual(hits[0]["context"]["heldMs"],
                                ride_watch.STALL_MS)

    def test_l_a_rider_who_is_moving_never_stalls(self):
        b = StreamBuilder().start().advance(1000).progress(leg=2, prog=0.0)
        for i in range(30):
            b.advance(60 * 1000).position_metres_north(200 * (i + 1))
        watch = self.run_stream(b)
        self.assertNotIn("stalled-progress", self.rules(watch))

    def test_l_a_gps_gap_is_not_reported_as_a_stall(self):
        """Two different faults. A rider who stopped sending fixes has not
        been shown to have stopped moving — gps-gap already covers that."""
        b = StreamBuilder().start().advance(1000).progress(leg=2, prog=0.0)
        b.advance(1000).position()
        b.advance(40 * 60 * 1000).progress(leg=2, prog=0.0)
        watch = self.run_stream(b)
        self.assertNotIn("stalled-progress", self.rules(watch))
        self.assertIn("gps-gap", self.rules(watch))


class TestPaging(RuleTestCase):
    def test_at_most_two_pages_per_trip(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:100")
        # Six page-worthy riding flips, spaced past the 120s rate limit.
        for i in range(6):
            b.advance(ride_watch.PUSH_MIN_INTERVAL_MS + 10000)
            b.riding(trip_id="1:%d" % (200 + i))
        watch = self.run_stream(b)
        self.assertGreater(len(self.find(watch, "riding-flip")), 2)
        sent = [p for p in watch.push_log if p.get("sent")]
        self.assertEqual(len(sent), ride_watch.MAX_PAGES_PER_TRIP)

    def test_rate_limit_suppresses_a_close_second_page(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:100")
        b.advance(5000).riding(trip_id="1:200")   # page
        # Past the coalescing window (so this is a second page, not a rival
        # candidate for the first one) but still inside the 120s rate limit.
        b.advance(ride_watch.PAGE_COALESCE_MS + 20000).riding(trip_id="1:300")
        watch = self.run_stream(b)
        sent = [p for p in watch.push_log if p.get("sent")]
        self.assertEqual(len(sent), 1)
        suppressed = [p for p in watch.push_log
                      if p.get("suppressed") == "rate-limit"]
        self.assertTrue(suppressed)

    def test_warnings_never_page(self):
        b = StreamBuilder().start().advance(1000).progress()
        b.advance(1000).route_match(50.0)
        b.advance(1000).route_match(3400.0)
        watch = self.run_stream(b)
        self.assertIn("distance-spike", self.rules(watch))
        self.assertEqual(watch.push_log, [])

    def test_dry_run_never_touches_the_network(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:100")
        b.advance(5000).riding(trip_id="1:200")
        watch = self.run_stream(b)
        sent = [p for p in watch.push_log if p.get("sent")]
        self.assertEqual([p["sent"] for p in sent], ["dry-run"])

    def test_push_bodies_follow_the_rider_copy_rules(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:100")
        b.advance(5000).riding(trip_id="1:200")
        b.advance(ride_watch.PUSH_MIN_INTERVAL_MS + 5000).progress(
            stops=6, prog=10.0)
        b.advance(1000).progress(stops=1, prog=11.0)
        watch = self.run_stream(b)
        self.assertTrue(watch.push_log)
        for p in watch.push_log:
            self.assertLess(len(p["body"]), 120, p["body"])
            self.assertNotIn("!", p["body"])


class TestPageRanking(RuleTestCase):
    """The rider gets the most actionable page in the window, not the first.

    Shaped after the real 17:28 cascade: riding-flip fires first, the stop
    counter collapses eight seconds later, and only one of them can be sent.
    """

    def sent_bodies(self, watch):
        return [p["body"] for p in watch.push_log if p.get("sent")]

    def _flip_then_collapse(self, gap_ms):
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=6, prog=20.0)
        b.advance(1000).riding(trip_id="1:100")
        b.advance(1000).riding(trip_id="1:222")            # riding-flip (rank 20)
        b.advance(gap_ms).progress(leg=1, stops=1, prog=21.0)  # collapse (rank 50)
        return b

    def test_a_later_higher_ranked_page_supersedes_the_first(self):
        watch = self.run_stream(self._flip_then_collapse(8000))
        self.assertEqual(
            {"riding-flip", "stop-count-collapse"},
            set(self.rules(watch)) & {"riding-flip", "stop-count-collapse"})
        sent = self.sent_bodies(watch)
        self.assertEqual(len(sent), 1)
        self.assertIn("Stop count wrong", sent[0])

    def test_the_superseded_page_is_recorded_not_silently_dropped(self):
        watch = self.run_stream(self._flip_then_collapse(8000))
        dropped = [p for p in watch.push_log
                   if p.get("suppressed", "").startswith("superseded-by")]
        self.assertEqual(len(dropped), 1)
        self.assertEqual(dropped[0]["suppressed"],
                         "superseded-by-stop-count-collapse")
        self.assertIn("App moved you onto a different", dropped[0]["body"])
        flip = self.find(watch, "riding-flip")[0]
        self.assertEqual(flip["paged"], False)
        self.assertEqual(flip["supersededBy"], "stop-count-collapse")

    def test_a_page_outside_the_window_is_not_superseded(self):
        """Same cascade, but slow enough that both are separate decisions."""
        watch = self.run_stream(
            self._flip_then_collapse(ride_watch.PAGE_COALESCE_MS + 20000))
        sent = self.sent_bodies(watch)
        self.assertEqual(len(sent), 1)
        # the flip won its own window
        self.assertIn("App moved you onto a different", sent[0])
        rate_limited = [p for p in watch.push_log
                        if p.get("suppressed") == "rate-limit"]
        self.assertEqual(len(rate_limited), 1)

    def test_a_lower_ranked_page_arriving_later_does_not_win(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=6, prog=20.0)
        b.advance(1000).riding(trip_id="1:100")
        b.advance(1000).progress(leg=1, stops=1, prog=21.0)   # collapse (50)
        b.advance(5000).riding(trip_id="1:222")               # flip (20)
        watch = self.run_stream(b)
        sent = self.sent_bodies(watch)
        self.assertEqual(len(sent), 1)
        self.assertIn("Stop count wrong", sent[0])

    def test_ties_go_to_the_earlier_page(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:100")
        b.advance(1000).riding(trip_id="1:222")   # riding-flip
        b.advance(3000).riding(trip_id="1:333")   # riding-flip, same rank
        watch = self.run_stream(b)
        sent = self.sent_bodies(watch)
        self.assertEqual(len(sent), 1)
        # The page names the route, not the trip (75.27), so ask the findings
        # which flip it was.
        self.assertEqual([f["context"]["newTripId"]
                          for f in self.find(watch, "riding-flip")
                          if f["paged"] is True], ["1:222"])

    def test_the_ranking_covers_every_page_rule(self):
        """A page rule with no rank would silently fall back to mid-pack."""
        page_rules = {"stop-count-collapse", "itinerary-backwards",
                      "missed-bus-still-coming",
                      "missed-bus-while-riding", "replan-not-converging",
                      "unreachable-but-routable", "render-error-burst",
                      "notification-repeat", "aboard-swap", "session-restart-while-aboard",
                      "riding-flip", "position-teleport", "deviated-streak"}
        self.assertEqual(page_rules, set(ride_watch.PAGE_RANK))
        self.assertEqual(
            ["stop-count-collapse", "itinerary-backwards",
             "missed-bus-still-coming",
             "missed-bus-while-riding", "replan-not-converging",
             "unreachable-but-routable", "render-error-burst",
             "notification-repeat", "aboard-swap",
             "session-restart-while-aboard", "riding-flip",
             "position-teleport", "deviated-streak"],
            sorted(ride_watch.PAGE_RANK, key=ride_watch.PAGE_RANK.get,
                   reverse=True))

    def test_a_buffered_page_is_held_until_the_window_closes(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:100")
        b.advance(1000).riding(trip_id="1:222")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.sent_bodies(watch), [])
        trip = watch.trips[SESSION]
        self.assertEqual(len(trip.pending_pages), 1)

    def test_a_buffered_page_flushes_when_the_log_goes_quiet(self):
        """No further telemetry — the idle tick must still send it."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:100")
        b.advance(1000).riding(trip_id="1:222")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.sent_bodies(watch), [])
        # The live loop's 5s tick, with the clock past the window.
        watch.clock_ms += ride_watch.PAGE_COALESCE_MS + 1000
        watch.check_timers()
        self.assertEqual(len(self.sent_bodies(watch)), 1)
        self.assertEqual(watch.trips[SESSION].pending_pages, [])

    def test_a_buffered_page_flushes_when_the_trip_ends(self):
        """Trip ends 3s into the window: the page must not be lost."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:100")
        b.advance(1000).riding(trip_id="1:222")
        b.advance(3000).stop()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.sent_bodies(watch)), 1)
        self.assertEqual(len(watch.ended_trips), 1)
        self.assertEqual(watch.ended_trips[0].pages_sent, 1)

    def test_a_buffered_page_flushes_on_clean_shutdown(self):
        """A restart mid-window must not eat the page."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:100")
        b.advance(1000).riding(trip_id="1:222")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.sent_bodies(watch), [])
        watch.flush_pending_pages()
        self.assertEqual(len(self.sent_bodies(watch)), 1)
        # ...and the trip is still active, so a restart re-adopts it.
        self.assertIn(SESSION, watch.trips)

    def test_a_page_is_persisted_with_its_final_paging_verdict(self):
        watch = self.run_stream(self._flip_then_collapse(8000))
        path = [f for f in os.listdir(self.tmp) if f.endswith(".findings.jsonl")]
        rows = [json.loads(l) for l in
                read_text(os.path.join(self.tmp, path[0])).splitlines()
                if l.strip()]
        by_rule = {r["rule"]: r for r in rows}
        self.assertEqual(by_rule["stop-count-collapse"]["paged"], True)
        self.assertEqual(by_rule["riding-flip"]["paged"], False)
        for row in rows:
            self.assertNotEqual(row.get("paged"), "pending")


class TestRestartInterlock(RuleTestCase):
    """24.1. The restart path unit fires on any change to ride_watch.py and
    its only question was "is there an active trip?". On 2026-09-21 16:43:53
    that was true — the 16:05 ride had ended sixty seconds earlier — and the
    restart took the console away one minute into the wrap-up.

    The daemon now says in current-ride.md when a wrap-up is outstanding, and
    restart-ok.sh is the condition that reads it.
    """

    SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "restart-ok.sh")

    def status(self, watch):
        watch.write_status(force=True)
        return read_text(os.path.join(self.tmp, "current-ride.md"))

    def restart_ok(self, text, now_ms=None):
        path = os.path.join(self.tmp, "status-under-test.md")
        with open(path, "w") as f:
            f.write(text)
        env = dict(os.environ, RIDE_WATCH_STATUS=path)
        if now_ms is not None:
            # The fixtures run on 2026-07-29; without this the script would
            # compare their deadlines against today and call every one stale.
            env["RIDE_WATCH_NOW"] = str(int(now_ms // 1000))
        return subprocess.call([self.SCRIPT], env=env) == 0

    def ended_ride(self):
        thread = StubThread()
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        b.advance(1000).stop()
        return self.run_stream(b, finalize=False, thread=thread)

    def test_an_outstanding_wrap_up_is_named_in_the_status_file(self):
        watch = self.ended_ride()
        text = self.status(watch)
        self.assertIn("No active trip", text)          # ...and yet
        self.assertIn("Wrap-up pending until", text)
        self.assertIn("(epoch", text)
        self.assertFalse(self.restart_ok(text, now_ms=watch.clock_ms))

    def test_the_marker_clears_when_the_wrap_up_settles(self):
        watch = self.ended_ride()
        watch.report_deadlines = []
        text = self.status(watch)
        self.assertNotIn("Wrap-up pending", text)
        self.assertTrue(self.restart_ok(text, now_ms=watch.clock_ms))

    def test_the_marker_moves_to_the_promotion_window(self):
        """The wrap-up is not over when the report appears — it is over when
        the backlog has moved (15.8) — so the interlock has to cover the
        second window too."""
        watch = self.ended_ride()
        entry = watch.report_deadlines[0]
        entry["reportLandedMs"] = watch.clock_ms
        text = self.status(watch)
        self.assertIn("promotion for session", text)
        self.assertIn("(epoch %d)"
                      % ((watch.clock_ms + ride_watch.PROMOTION_DEADLINE_MS)
                         // 1000), text)
        self.assertFalse(self.restart_ok(text, now_ms=watch.clock_ms))

    def test_an_idle_daemon_may_restart(self):
        watch = quiet_watch(self.tmp, replay=False)
        self.assertTrue(self.restart_ok(self.status(watch),
                                        now_ms=watch.now_ms()))

    def test_a_live_ride_may_not_restart(self):
        b = StreamBuilder().start().advance(1000).progress(stops=4)
        watch = self.run_stream(b, finalize=False)
        self.assertFalse(self.restart_ok(self.status(watch),
                                         now_ms=watch.clock_ms))

    def test_a_marker_whose_deadline_has_passed_does_not_block_for_ever(self):
        """A daemon that dies inside its own window must not leave a file
        that refuses every future restart."""
        past = int(time.time()) - 600
        self.assertTrue(self.restart_ok(
            "No active trip. Last: x\n"
            "Wrap-up pending until 00:00:00 (epoch %d) — report for s, r.md\n"
            % past))

    def test_an_unreadable_status_file_means_no_restart(self):
        env = dict(os.environ,
                   RIDE_WATCH_STATUS=os.path.join(self.tmp, "nope.md"))
        self.assertNotEqual(subprocess.call([self.SCRIPT], env=env), 0)

    def test_the_service_unit_uses_the_script(self):
        """The unit in the repo is what gets installed by hand; a condition
        written inline cannot use shell variables (systemd eats $NAME)."""
        unit = read_text(os.path.join(os.path.dirname(self.SCRIPT),
                                      "ride-watch-restart.service"))
        self.assertIn("ExecCondition=", unit)
        self.assertIn("restart-ok.sh", unit)


class TestSurfaces(RuleTestCase):
    def test_status_file_shows_idle_text_with_no_trip(self):
        watch = quiet_watch(self.tmp, replay=False)
        watch.write_status(force=True)
        text = read_text(os.path.join(self.tmp, "current-ride.md"))
        self.assertIn("No active trip", text)

    def test_status_file_describes_the_active_trip(self):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).riding(trip_id="1:100")
        b.advance(1000).progress(stops=4, prog=42.0)
        watch = self.run_stream(b, finalize=False)
        watch.write_status(force=True)
        text = read_text(os.path.join(self.tmp, "current-ride.md"))
        self.assertIn("Active trip", text)
        self.assertIn("42%", text)
        self.assertIn("1:100", text)
        self.assertIn("4 stops left", text)

    def test_each_trip_also_gets_a_status_file_of_its_own(self):
        """The combined file is the operator's view; a rider must not read it.

        current-ride.md describes every trip on the server at once, so handing
        it to a rider's /ride console would show them somebody else's live
        position. The per-session file is what the console reads once it can
        say whose it is.
        """
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(stops=4, prog=42.0)
        watch = self.run_stream(b, finalize=False)
        watch.write_status(force=True)

        sessions = list(watch.trips.keys())
        self.assertEqual(len(sessions), 1)
        own = read_text(os.path.join(self.tmp, "%s.current-ride.md" % sessions[0]))
        self.assertIn("Active trip", own)
        self.assertIn("42%", own)
        # It opens like a document, not like a fragment.
        self.assertTrue(own.startswith("# Ride watch"), own[:40])

    def test_one_riders_status_file_never_mentions_another_trip(self):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(stops=4, prog=42.0)
        watch = self.run_stream(b, finalize=False)
        # A second rider appears on the same server.
        other = ride_watch.Trip("sess-someone-else", watch.now_ms(), None)
        watch.trips["sess-someone-else"] = other
        watch.write_status(force=True)

        mine = [s for s in watch.trips if s != "sess-someone-else"][0]
        own = read_text(os.path.join(self.tmp, "%s.current-ride.md" % mine))
        self.assertNotIn("sess-someone-else", own)
        # The combined file still carries both, for the operator.
        combined = read_text(os.path.join(self.tmp, "current-ride.md"))
        self.assertIn("sess-someone-else", combined)
        self.assertIn(mine, combined)

    def test_findings_are_appended_as_jsonl(self):
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        watch = self.run_stream(b)
        path = [f for f in os.listdir(self.tmp) if f.endswith(".findings.jsonl")]
        self.assertEqual(len(path), 1)
        rows = [json.loads(l) for l in
                read_text(os.path.join(self.tmp, path[0])).splitlines()
                if l.strip()]
        self.assertEqual(rows[0]["rule"], "stop-count-collapse")
        for key in ("tsMs", "session", "rule", "severity", "summary", "context"):
            self.assertIn(key, rows[0])

    def test_report_request_written_when_a_ride_has_findings(self):
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        b.advance(1000).stop()
        watch = self.run_stream(b, finalize=False)
        paths = report_requests(self.tmp)
        self.assertEqual(len(paths), 1)
        req = json.loads(read_text(paths[0]))
        for key in ("session", "date", "startMs", "endMs", "findingsPath",
                    "reportPath", "findingsFrom", "itinerarySummary"):
            self.assertIn(key, req)
        self.assertEqual(req["session"], SESSION)
        self.assertEqual(req["findingsFrom"], req["startMs"])

    def test_two_rides_on_one_session_do_not_share_a_report_path(self):
        """The phone keeps one session id for as long as the app stays loaded.

        Both 2026-08-27 and 2026-08-28 ran two trips under one id; the wrap-up
        path was derived from that id alone, so ride 2 resolved to the file
        ride 1's report was already in. The daemon now hands the thread a
        non-colliding name instead of hoping it notices.
        """
        watch = quiet_watch(self.tmp)
        session = "mtdh67f3-0z5p24"
        first = Trip(session, 1787953260021, None)     # 16:41
        second = Trip(session, 1787968604000, None)    # 20:56, same session

        p1 = watch._report_path(first)
        self.assertTrue(p1.endswith("-0z5p24.md"), p1)
        # Nothing on disk yet, so both rides want the same name.
        self.assertEqual(watch._report_path(second), p1)

        # Once ride 1's report exists, ride 2 is handed the next free name.
        with open(p1, "w") as f:
            f.write("# ride 1\n")
        p2 = watch._report_path(second)
        self.assertTrue(p2.endswith("-0z5p24-ride2.md"), p2)
        self.assertNotEqual(p1, p2)

        with open(p2, "w") as f:
            f.write("# ride 2\n")
        self.assertTrue(watch._report_path(second).endswith("-ride3.md"))
        # ride 1's report is untouched.
        self.assertEqual(read_text(p1), "# ride 1\n")

        # The request files are per-ride too, so ride 2 cannot destroy ride 1's
        # inputs before anyone has read them.
        self.assertNotEqual(watch._report_request_path(first),
                            watch._report_request_path(second))

    def test_a_missed_wrap_up_does_not_hand_ride_2_ride_1s_name(self):
        """12.6. The suffix used to be keyed on ride 1's REPORT existing, and
        2026-09-08 walked straight through the hole: ride 1's thread stalled
        on a permission prompt (12.4) so no report was ever written, and forty
        minutes later ride 2 was handed
        `report-request-mtssjvee-mtc2dx-1040.json` carrying ride 1's
        `2026-09-08-mtc2dx.md`. Had both threads worked, the second would have
        overwritten the first. The suffix is keyed on the RIDE now — the
        per-ride request file — so a missing report changes nothing.
        """
        watch = quiet_watch(self.tmp)
        session = "mtssjvee-mtc2dx"
        first = Trip(session, 1788000000000, None)
        second = Trip(session, first.start_ms + 40 * 60 * 1000, None)

        p1 = watch._report_path(first)
        self.assertTrue(p1.endswith("-mtc2dx.md"), p1)
        # Ride 1 ends: the request file lands, the report never does.
        first.end_ms = first.start_ms + 1000
        watch._write_report_request(first)
        self.assertFalse(os.path.exists(p1))

        p2 = watch._report_path(second)
        self.assertTrue(p2.endswith("-mtc2dx-ride2.md"), p2)
        self.assertEqual(watch._ride_ordinal(second), 2)

    def test_a_clean_first_ride_does_not_spend_an_ordinal(self):
        """A ride with nothing to report writes no request file — and no
        report either, so there is nothing for the next ride to collide with
        and no reason to push it to `-ride2`."""
        watch = quiet_watch(self.tmp)
        session = "mtu45mqw-co4i61"
        first = Trip(session, 1788000000000, None)
        second = Trip(session, first.start_ms + 40 * 60 * 1000, None)
        self.assertEqual(watch._ride_ordinal(second), 1)
        self.assertTrue(watch._report_path(second).endswith("-co4i61.md"))

    def test_yesterdays_ride_on_the_same_session_is_not_this_evenings_ride_1(self):
        """The phone keeps one session id overnight and the request file's
        name carries only HHMM. The ride slug is dated, so only the same
        date's rides can collide."""
        watch = quiet_watch(self.tmp)
        session = "mtu45mqw-co4i61"
        yesterday = Trip(session, 1788000000000, None)
        yesterday.end_ms = yesterday.start_ms + 1000
        watch._write_report_request(yesterday)
        today = Trip(session, yesterday.start_ms + 24 * 3600 * 1000, None)
        self.assertEqual(watch._ride_ordinal(today), 1)

    def test_a_report_written_by_hand_is_never_overwritten(self):
        """The backstop below the ordinal: 2026-09-09's ride 2 report was
        written by hand and has no request file behind it. Nothing here may
        hand back a name that is already somebody's report."""
        watch = quiet_watch(self.tmp)
        trip = Trip("mtu45mqw-co4i61", 1788000000000, None)
        taken = watch._report_path(trip)
        with open(taken, "w") as f:
            f.write("# written by hand\n")
        self.assertTrue(watch._report_path(trip).endswith("-ride2.md"))
        self.assertEqual(read_text(taken), "# written by hand\n")

    def test_clean_ride_requests_no_report(self):
        b = StreamBuilder().start()
        for i in range(10):
            b.advance(5000).position().progress(stops=5)
        b.advance(1000).stop()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.all_findings, [])
        self.assertEqual(report_requests(self.tmp), [])
        watch.write_status(force=True)
        self.assertIn("clean ride",
                      read_text(os.path.join(self.tmp, "current-ride.md")))


class TestRiderNotes(RuleTestCase):
    """Notes typed on the /ride console land in the stream like any event.

    They are the rider's own account of the ride — first-class input to the
    post-ride report — but an observation, never an alarm.
    """

    def test_a_note_attaches_to_the_active_trip(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5, prog=30.0)
        b.advance(1000).note("driver blew past my stop")
        watch = self.run_stream(b, finalize=False)
        trip = watch.trips[SESSION]
        self.assertEqual(len(trip.notes), 1)
        self.assertEqual(trip.notes[0]["text"], "driver blew past my stop")
        self.assertIn("rider-note", self.rules(watch))
        fnd = self.find(watch, "rider-note")[0]
        self.assertEqual(fnd["severity"], "info")
        self.assertIn("driver blew past my stop", fnd["summary"])

    def test_a_note_captures_the_trip_state_at_that_moment(self):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).riding(trip_id="1:100")
        b.advance(1000).progress(stops=3, prog=45.0, status="on_track")
        b.advance(1000).note("bus is crawling")
        watch = self.run_stream(b, finalize=False)
        ctx = watch.trips[SESSION].notes[0]["context"]
        self.assertEqual(ctx["legIndex"], 1)
        self.assertEqual(ctx["legProgressPct"], 45.0)
        self.assertEqual(ctx["stopsRemaining"], 3)
        self.assertEqual(ctx["status"], "on_track")
        self.assertTrue(ctx["onTransitLeg"])
        self.assertEqual(ctx["riding"]["tripId"], "1:100")
        self.assertEqual(ctx["text"], "bus is crawling")

    def test_a_note_never_pages(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for text in ("this is broken", "PAGE ME", "stop count collapsed"):
            b.advance(1000).note(text)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(watch.trips[SESSION].notes), 3)
        self.assertEqual(watch.push_log, [])
        self.assertEqual(watch.trips[SESSION].pages_sent, 0)
        for fnd in self.find(watch, "rider-note"):
            self.assertEqual(fnd["severity"], "info")
            self.assertNotIn("paged", fnd)

    def test_notes_render_in_the_status_file(self):
        b = StreamBuilder().start().advance(1000).progress(stops=3, prog=45.0)
        b.advance(1000).note("wrong stop announced")
        b.advance(1000).note("still wrong")
        watch = self.run_stream(b, finalize=False)
        watch.write_status(force=True)
        text = read_text(os.path.join(self.tmp, "current-ride.md"))
        self.assertIn("Rider notes (2, newest first)", text)
        self.assertIn("wrong stop announced", text)
        # Newest first, and each note says where in the trip it was written.
        self.assertLess(text.index("still wrong"), text.index("wrong stop"))
        self.assertIn("leg 1 at 45%, 3 stops left", text)

    def test_notes_are_persisted_as_findings(self):
        b = StreamBuilder().start().advance(1000).progress(stops=3)
        b.advance(1000).note("late again")
        watch = self.run_stream(b, finalize=False)
        path = [f for f in os.listdir(self.tmp) if f.endswith(".findings.jsonl")]
        rows = [json.loads(l) for l in
                read_text(os.path.join(self.tmp, path[0])).splitlines()
                if l.strip()]
        self.assertEqual(rows[0]["rule"], "rider-note")
        self.assertEqual(rows[0]["severity"], "info")
        self.assertEqual(rows[0]["context"]["text"], "late again")

    def test_a_note_with_a_stale_session_id_still_finds_the_trip(self):
        # The sidecar guesses the session from the log tail; when it guesses
        # wrong there is still only one ride happening.
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).note("guessed wrong", session="some-other-session")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(watch.trips[SESSION].notes), 1)

    def test_a_note_outside_any_trip_is_dropped(self):
        b = StreamBuilder().at(0).note("thinking out loud")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.trips, {})
        self.assertEqual(watch.all_findings, [])

    def test_an_empty_note_is_ignored(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).note("   ")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.trips[SESSION].notes, [])

    def test_a_feedback_screenshot_reaches_the_note_the_report_reads(self):
        """9.3: the sidecar stores the image and puts a path on the record; if
        the daemon does not copy it onto the note, no report can ever cite it."""
        b = StreamBuilder().start().advance(1000).progress(stops=3, prog=45.0)
        b.advance(1000).note("white line along the top", source="feedback",
                             image="/home/rwt/otp-debug-logs/feedback/s1-17885.jpg")
        watch = self.run_stream(b, finalize=False)
        note = watch.trips[SESSION].notes[0]
        self.assertEqual(note["source"], "feedback")
        self.assertEqual(note["image"],
                         "/home/rwt/otp-debug-logs/feedback/s1-17885.jpg")
        self.assertEqual(note["context"]["image"], note["image"])

    def test_a_screenshot_path_is_written_into_the_status_file(self):
        b = StreamBuilder().start().advance(1000).progress(stops=3, prog=45.0)
        b.advance(1000).note("see the picture", source="feedback",
                             image="/home/rwt/otp-debug-logs/feedback/s1-1.jpg")
        watch = self.run_stream(b, finalize=False)
        watch.write_status(force=True)
        text = read_text(os.path.join(self.tmp, "current-ride.md"))
        self.assertIn("screenshot: `/home/rwt/otp-debug-logs/feedback/s1-1.jpg`",
                      text)

    def test_the_report_request_carries_the_screenshot_path(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).note("use this menu is too tall", source="feedback",
                             image="/home/rwt/otp-debug-logs/feedback/s1-2.png")
        b.advance(1000).stop()
        watch = self.run_stream(b, finalize=False)
        req = json.loads(read_text(report_requests(self.tmp)[0]))
        self.assertEqual(req["riderNotes"][0]["image"],
                         "/home/rwt/otp-debug-logs/feedback/s1-2.png")

    def test_extra_fields_on_a_note_record_do_not_choke_the_daemon(self):
        """The sidecar also writes imageBytes / tripId. The daemon reads named
        keys only, so a record it does not fully understand must still land."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).note("note with sidecar extras", source="feedback",
                             image="/tmp/x.jpg", imageBytes=204800,
                             tripId="trip:MT:12345")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(watch.trips[SESSION].notes), 1)
        self.assertEqual(watch.trips[SESSION].notes[0]["text"],
                         "note with sidecar extras")

    def test_a_note_without_an_image_carries_no_image_key(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).note("plain console note")
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("image", watch.trips[SESSION].notes[0])

    def test_the_report_request_carries_the_riders_notes(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).note("app said 1 stop left, it was 6")
        b.advance(1000).stop()
        watch = self.run_stream(b, finalize=False)
        req = json.loads(read_text(report_requests(self.tmp)[0]))
        self.assertEqual(req["notesCount"], 1)
        self.assertEqual(req["riderNotes"][0]["text"],
                         "app said 1 stop left, it was 6")



class TestRideThread(RuleTestCase):
    """One conversation per ride, pinged only at milestones.

    What has to hold: the thread exists from the first second of the ride, it
    hears about everything that matters and nothing that does not, the digest
    it is pointed at is current at the moment of every ping, and none of it can
    take the daemon down or interfere with paging.
    """

    def ride(self, builder, ok=True, finalize=False):
        thread = StubThread(ok=ok)
        watch = self.run_stream(builder, finalize=finalize, thread=thread)
        return watch, thread

    # -- lifecycle ---------------------------------------------------------

    def test_a_trip_start_spawns_exactly_one_thread(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        watch, thread = self.ride(b)
        self.assertEqual(len(thread.spawns), 1)
        name, display = thread.spawns[0]
        # tmux name is machine-facing; the display name is what the rider
        # picks out of a list of conversations on their phone.
        self.assertRegex(name, r"^ride-\d{4}$")
        self.assertRegex(display, r"^ride \d\d-\d\d \d\d:\d\d$")
        self.assertEqual(watch.trips[SESSION].thread["tmux"], name)

    def test_an_itinerary_swap_is_not_a_second_thread(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).start()          # auto-reroute swap, same ride
        watch, thread = self.ride(b)
        self.assertEqual(len(thread.spawns), 1)

    def test_a_trip_adopted_mid_stream_still_gets_a_thread(self):
        # Daemon restarted under a rider who is already on the bus.
        b = StreamBuilder().advance(1000).progress(stops=5)
        watch, thread = self.ride(b)
        self.assertEqual(len(thread.spawns), 1)
        self.assertIn("adopted", thread.lines()[0])

    def test_the_kill_switch_leaves_the_ride_untouched(self):
        thread = StubThread()
        watch = quiet_watch(self.tmp, spawn_thread=thread.spawn,
                            push_line=thread.push, thread_enabled=False)
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        for ev in b.events:
            watch.process(ev)
        self.assertEqual(thread.spawns, [])
        self.assertEqual(thread.pushes, [])
        # The rule engine and the page are exactly as they were.
        self.assertIn("stop-count-collapse", self.rules(watch))

    def test_a_failed_spawn_never_stops_the_ride(self):
        def explode(name, display):
            raise OSError("tmux: command not found")

        watch = quiet_watch(self.tmp, spawn_thread=explode,
                            push_line=lambda n, l: True)
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0).advance(1000).stop()
        for ev in b.events:
            watch.process(ev)
        self.assertEqual(len(watch.ended_trips), 1)
        self.assertIn("stop-count-collapse", self.rules(watch))

    def test_a_push_failure_never_stops_the_ride(self):
        def explode(name, line):
            raise OSError("no such pane")

        watch = quiet_watch(self.tmp, spawn_thread=lambda n, d: True,
                            push_line=explode)
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0).advance(1000).stop()
        for ev in b.events:
            watch.process(ev)
        self.assertEqual(len(watch.ended_trips), 1)
        self.assertEqual(len(watch.ended_trips[0].findings), 1)

    # -- which tmux sessions are ours to kill -------------------------------

    def test_only_our_own_ride_sessions_are_cleaned_up(self):
        names = ["0", "rc-1785516790", "ride-1432", "ride-0907",
                 "ride-test-smoke", "ride-impl-test-1432", "rider-1432",
                 "ride-143", "ride-14322"]
        self.assertEqual(ride_thread_sessions(names), ["ride-1432", "ride-0907"])

    def test_the_riders_own_test_thread_is_never_killed(self):
        # `ride-test-smoke` was live in the rider's app while this was written.
        self.assertEqual(ride_thread_sessions(["ride-test-smoke"]), [])

    def test_a_test_run_under_its_own_prefix_ignores_real_rides(self):
        names = ["ride-1432", "ride-impl-test-1432", "ride-test-smoke"]
        self.assertEqual(
            ride_thread_sessions(names, prefix="ride-impl-test"),
            ["ride-impl-test-1432"])

    # -- cadence -------------------------------------------------------------

    def test_the_kickoff_names_the_itinerary(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        watch, thread = self.ride(b)
        first = thread.lines()[0]
        self.assertIn("[ride-watch] trip started", first)
        self.assertIn("BUS 5", first)
        self.assertIn(".digest.md", first)

    def test_every_push_is_one_line(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5, prog=10.0)
        b.advance(1000).note("driver\nblew\npast my stop")
        b.advance(1000).progress(leg=2, stops=None, prog=5.0)
        b.advance(1000).stop()
        watch, thread = self.ride(b)
        for line in thread.lines():
            self.assertNotIn("\n", line)
            self.assertLessEqual(len(line), ride_watch.THREAD_LINE_MAX)

    def test_routine_telemetry_never_reaches_the_thread(self):
        b = StreamBuilder().start()
        for _ in range(60):                 # a minute of ~1 Hz noise
            b.advance(1000).position().progress(stops=5, prog=30.0)
        watch, thread = self.ride(b)
        self.assertEqual(thread.kinds(), ["start"])

    def test_a_leg_transition_is_a_milestone(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        b.advance(1000).progress(leg=2, prog=5.0)
        watch, thread = self.ride(b)
        self.assertEqual(thread.kinds(), ["start", "leg"])
        self.assertIn("leg 1 -> 2", thread.of_kind("leg")[0]["line"])

    def test_a_finding_is_a_milestone(self):
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        watch, thread = self.ride(b)
        self.assertEqual(thread.kinds(), ["start", "finding"])
        self.assertIn("stop-count-collapse", thread.of_kind("finding")[0]["line"])

    def test_a_rider_note_is_a_milestone_and_costs_one_push(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5, prog=30.0)
        b.advance(1000).note("driver blew past my stop")
        watch, thread = self.ride(b)
        self.assertEqual(thread.kinds(), ["start", "note"])
        self.assertIn("driver blew past my stop", thread.of_kind("note")[0]["line"])

    def test_a_thread_recorded_note_is_kept_but_not_echoed_back(self):
        """The 8/2 gap: notes typed straight into the thread reached nothing.

        The thread can now put them in the stream itself, which is what gets
        them into the ledger, the digest and the wrap-up request. What it must
        NOT do is bounce the rider's own words back at the conversation they
        just typed them into.
        """
        b = StreamBuilder().start().advance(1000).progress(stops=5, prog=30.0)
        b.advance(1000).note("2 bus legs, I'm only on one bus",
                             source="ride-thread")
        watch, thread = self.ride(b)
        trip = watch.trips[SESSION]
        # Recorded everywhere the report will look...
        self.assertEqual(len(trip.notes), 1)
        self.assertEqual(trip.notes[0]["source"], "ride-thread")
        self.assertIn("rider-note", [f["rule"] for f in watch.all_findings])
        # ...but never pushed back at the thread.
        self.assertEqual(thread.kinds(), ["start"])

    def test_a_console_note_is_still_pushed_to_the_thread(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5, prog=30.0)
        b.advance(1000).note("driver blew past my stop", source="console")
        watch, thread = self.ride(b)
        self.assertIn("note", thread.kinds())

    def test_a_note_with_no_source_is_treated_as_a_console_note(self):
        """Older sidecars send no `source` — the console is the default."""
        b = StreamBuilder().start().advance(1000).progress(stops=5, prog=30.0)
        b.advance(1000).note("still wrong")
        watch, thread = self.ride(b)
        self.assertIn("note", thread.kinds())
        self.assertEqual(watch.trips[SESSION].notes[0]["source"], "console")

    def test_a_note_no_longer_spawns_a_process(self):
        """The whole reason this feature exists — no more `claude -p` per note."""
        thread = StubThread()
        watch = quiet_watch(self.tmp, spawn_thread=thread.spawn,
                            push_line=thread.push)
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for text in ("how many stops", "is it following me", "still wrong"):
            b.advance(1000).note(text)
        with NoProcesses():
            for ev in b.events:
                watch.process(ev)
        self.assertEqual(len(watch.trips[SESSION].notes), 3)
        self.assertEqual(thread.kinds(), ["start", "note", "note", "note"])
        self.assertFalse(hasattr(watch, "replies"))
        self.assertFalse(hasattr(watch, "reply_queue"))

    def test_trip_end_hands_over_the_wrap_up(self):
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        b.advance(1000).stop()
        watch, thread = self.ride(b)
        end = thread.of_kind("end")
        self.assertEqual(len(end), 1)
        self.assertIn("1 finding(s)", end[0]["line"])
        self.assertIn("report-request-%s-" % SESSION, end[0]["line"])

    def test_a_clean_ride_ends_without_a_request_file(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).stop()
        watch, thread = self.ride(b)
        end = thread.of_kind("end")
        self.assertEqual(len(end), 1)
        self.assertNotIn("report-request", end[0]["line"])

    def test_a_heartbeat_only_fires_while_still_moving(self):
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        # 11 minutes of position fixes with nothing else happening.
        for _ in range(11):
            b.advance(60 * 1000).position().progress(stops=5, prog=30.0)
        watch, thread = self.ride(b)
        self.assertEqual(len(thread.of_kind("heartbeat")), 1)
        self.assertIn("leg 1 at 30%", thread.of_kind("heartbeat")[0]["line"])

    def test_no_heartbeat_when_the_fixes_stopped(self):
        # gps-gap still fires (that is a finding); the heartbeat does not,
        # because "still riding" would be a lie.
        b = StreamBuilder().start().advance(1000).position().progress(stops=5)
        b.advance(20 * 60 * 1000).progress(stops=5, prog=30.0)
        watch, thread = self.ride(b)
        self.assertEqual(thread.of_kind("heartbeat"), [])

    # -- the digest ----------------------------------------------------------

    def test_the_digest_is_current_at_every_push(self):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).riding(trip_id="1:100")
        b.advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)     # collapse
        b.advance(1000).note("it says one stop and we just left")
        b.advance(1000).stop()
        watch, thread = self.ride(b)
        seen = 0
        for push in thread.pushes:
            digest = push["digest"]
            # Trip state, every time.
            self.assertIn("- Started:", digest)
            self.assertIn("- Itinerary: WALK > BUS 5", digest)
            self.assertIn("- Last fix:", digest)
            # The findings section never goes backwards.
            count = int(re.search(r"## Findings \((\d+)\)", digest).group(1))
            self.assertGreaterEqual(count, seen)
            seen = count
        self.assertEqual(seen, len(watch.ended_trips[0].findings))

    def test_a_finding_push_carries_that_finding_in_the_digest(self):
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        watch, thread = self.ride(b)
        push = thread.of_kind("finding")[0]
        summary = push["line"].split(": ", 1)[1].rsplit(" — digest: ", 1)[0]
        self.assertIn(summary, push["digest"])
        self.assertIn("## New since the last push (1)", push["digest"])

    def test_the_digest_carries_the_riders_own_words(self):
        b = StreamBuilder().start().advance(1000).progress(stops=3, prog=45.0)
        b.advance(1000).note("wrong stop announced")
        watch, thread = self.ride(b)
        digest = thread.pushes[-1]["digest"]
        self.assertIn("## Rider notes (1)", digest)
        self.assertIn("wrong stop announced", digest)
        self.assertIn("leg 1", digest)

    def test_a_fraction_of_a_percent_is_never_shown_as_a_third_of_the_leg(self):
        """The 7/31 bug, in one test.

        currentLegProgress 0.3077 means 0.31% of the leg — a rider 4m into a
        1326m bike leg. A reply agent read the unitless number as a fraction
        and told them "31% along"; rounding it to "0%" would be the opposite
        lie. It must render 0.3%, and the digest must say what the unit is.
        """
        b = StreamBuilder().start().advance(1000).progress(leg=0, prog=0.3077,
                                                           stops=None)
        b.advance(1000).note("am I moving")
        watch, thread = self.ride(b)
        digest = thread.pushes[-1]["digest"]
        self.assertIn("0.3%", digest)
        self.assertNotIn("31%", digest)
        self.assertNotIn("at 0% of leg", digest)
        self.assertIn("currentLegProgress is a percentage on 0-100", digest)
        self.assertIn("progressAlongLeg", digest)
        ctx = watch.trips[SESSION].notes[0]["context"]
        self.assertEqual(ctx["legProgressPct"], 0.3077)
        self.assertNotIn("legProgress", ctx)

    def test_a_whole_percentage_still_reads_as_a_whole_number(self):
        self.assertEqual(ride_watch.fmt_pct(42.0), "42%")
        self.assertEqual(ride_watch.fmt_pct(0.3077), "0.3%")
        self.assertEqual(ride_watch.fmt_pct(9.94), "9.9%")
        self.assertEqual(ride_watch.fmt_pct(None), "?")

    def test_the_digest_points_at_the_evidence(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        watch, thread = self.ride(b)
        digest = thread.pushes[0]["digest"]
        self.assertIn("debug-", digest)               # raw telemetry
        self.assertIn(".findings.jsonl", digest)
        self.assertIn("current-ride.md", digest)

    # -- the fallback page ---------------------------------------------------

    def test_a_ride_with_no_thread_and_findings_does_not_page_at_trip_end(self):
        """25.2: it used to, in the same second as deciding it owed nothing.

        The findings are not lost — the request file is written and the
        deadline is armed unasked, so a live console can still be handed it —
        but the rider is not interrupted about a report nobody was asked for.
        """
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        b.advance(1000).stop()
        watch, thread = self.ride(b, ok=False)
        self.assertEqual([p for p in watch.push_log
                          if p["kind"] == "fallback"], [])
        self.assertEqual(len(watch.report_deadlines), 1)
        self.assertIs(watch.report_deadlines[0]["asked"], False)
        self.assertTrue(os.path.exists(
            watch.report_deadlines[0]["requestPath"]))

    def test_a_working_thread_means_no_fallback_page(self):
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        b.advance(1000).stop()
        watch, thread = self.ride(b, ok=True)
        self.assertEqual([p for p in watch.push_log if p["kind"] == "fallback"], [])

    def test_a_clean_ride_never_falls_back(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).stop()
        watch, thread = self.ride(b, ok=False)
        self.assertEqual(watch.push_log, [])


class TestThreadCadenceOnRealRides(unittest.TestCase):
    """Replay both real logs and count what the rider's thread would have heard.

    The 7/29 file is the incident ride; the 7/31 file is the one whose reply
    agents re-diagnosed the same bug twice and prompted this whole design. If
    milestone-only pushing is right, these two rides are the proof: a full
    ride of ~1 Hz telemetry must come out as a handful of lines.
    """

    LOGS = [real_log(name)
            for name in ("debug-2026-07-29.jsonl", "debug-2026-07-31.jsonl")]

    def replay(self, path):
        tmp = tempfile.mkdtemp(prefix="ride-watch-thread-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        thread = StubThread()
        watch = quiet_watch(tmp, spawn_thread=thread.spawn,
                            push_line=thread.push)
        run_replay(path, watch=watch)
        return watch, thread

    def test_every_push_is_a_milestone(self):
        for path in self.LOGS:
            if not os.path.exists(path):
                continue
            watch, thread = self.replay(path)
            self.assertNotIn("other", thread.kinds(),
                             "%s pushed a non-milestone: %s"
                             % (path, thread.lines()))

    def test_one_thread_and_one_kickoff_per_ride(self):
        for path in self.LOGS:
            if not os.path.exists(path):
                continue
            watch, thread = self.replay(path)
            rides = len(watch.ended_trips)
            self.assertEqual(len(thread.spawns), rides, path)
            self.assertEqual(len(thread.of_kind("start")), rides, path)
            self.assertEqual(len(thread.of_kind("end")), rides, path)

    def test_a_push_per_finding_and_nothing_extra(self):
        for path in self.LOGS:
            if not os.path.exists(path):
                continue
            watch, thread = self.replay(path)
            findings = [f for f in watch.all_findings
                        if f["rule"] != "rider-note"]
            notes = sum(len(t.notes) for t in watch.ended_trips)
            self.assertEqual(len(thread.of_kind("finding")), len(findings), path)
            self.assertEqual(len(thread.of_kind("note")), notes, path)

    def test_heartbeats_are_bounded_by_the_length_of_the_ride(self):
        for path in self.LOGS:
            if not os.path.exists(path):
                continue
            watch, thread = self.replay(path)
            minutes = sum((t.end_ms - t.start_ms) / 60000.0
                          for t in watch.ended_trips)
            self.assertLessEqual(
                len(thread.of_kind("heartbeat")),
                int(minutes / 10) + len(watch.ended_trips), path)

    def test_the_whole_ride_fits_in_a_conversation(self):
        """A ride is a handful of lines, not a feed."""
        for path in self.LOGS:
            if not os.path.exists(path):
                continue
            watch, thread = self.replay(path)
            with open(path) as f:
                events = sum(1 for _ in f)
            self.assertLess(len(thread.pushes), max(40, events // 100), path)

    def test_the_incident_ride_tells_the_thread_about_the_stop_count(self):
        path = self.LOGS[0]
        if not os.path.exists(path):
            self.skipTest("%s not present" % path)
        watch, thread = self.replay(path)
        self.assertTrue(
            any("stop-count-collapse" in p["line"]
                for p in thread.of_kind("finding")),
            "the thread must hear about the 17:28 collapse: %s" % thread.lines())


class TestPushoverCreds(unittest.TestCase):
    """The send path is verified by parsing only — never by sending."""

    def _write(self, text):
        fd, path = tempfile.mkstemp()
        with os.fdopen(fd, "w") as f:
            f.write(text)
        self.addCleanup(os.unlink, path)
        return path

    def test_parses_the_riders_key_value_format(self):
        path = self._write("USER_KEY=uuuu1111\nAPI_TOKEN=aaaa2222\n")
        self.assertEqual(read_pushover_creds(path), ("uuuu1111", "aaaa2222"))

    def test_parses_a_bare_two_line_file(self):
        path = self._write("uuuu1111\naaaa2222\n")
        self.assertEqual(read_pushover_creds(path), ("uuuu1111", "aaaa2222"))

    def test_rejects_an_unparseable_file(self):
        path = self._write("nothing useful here\n")
        with self.assertRaises(ValueError):
            read_pushover_creds(path)

    def test_the_real_credentials_file_parses(self):
        real = os.path.join(os.path.expanduser("~"),
                            ".config", "pushover", "credentials")
        if not os.path.exists(real):
            self.skipTest("no credentials installed")
        user, token = read_pushover_creds(real)
        self.assertTrue(user and "=" not in user)
        self.assertTrue(token and "=" not in token)


@unittest.skipUnless(os.path.exists(REAL_LOG),
                     "real telemetry %s not present" % REAL_LOG)
class TestRealIncidentReplay(unittest.TestCase):
    """Replay the real 2026-07-29 ride and assert the incident is caught."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="ride-watch-replay-")
        cls.watch = run_replay(REAL_LOG, watch=quiet_watch(cls.tmp))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def incident_rules(self):
        return {f["rule"] for f in self.watch.all_findings
                if INCIDENT_START_MS <= f["tsMs"] <= INCIDENT_END_MS}

    def test_the_ride_is_recognised_as_one_trip(self):
        self.assertEqual(len(self.watch.ended_trips), 1)
        self.assertEqual(self.watch.ended_trips[0].session, "ms6m3bgy-0j7v94")

    def test_board_state_anomaly_is_flagged(self):
        hit = self.incident_rules()
        self.assertTrue(
            {"aboard-swap", "riding-flip"} & hit,
            "expected aboard-swap and/or riding-flip in the incident window, "
            "got %s" % sorted(hit))

    def test_stop_count_collapse_is_flagged(self):
        self.assertIn("stop-count-collapse", self.incident_rules())

    def test_rider_would_not_be_paged_more_than_twice(self):
        sent = [p for p in self.watch.push_log if p.get("sent")]
        self.assertLessEqual(len(sent), 2,
                             "sent %d pages: %s" % (len(sent), sent))

    def test_the_stop_count_collapse_is_the_page_the_rider_gets(self):
        """The whole point of the ranking.

        Before coalescing, riding-flip (17:28:45) won the window and the stop
        count collapse (17:28:53) died to the 120s rate limit — so the rider
        was told about a trip id and not about the counter that would have put
        them off at the wrong stop.
        """
        sent = [p for p in self.watch.push_log if p.get("sent")]
        self.assertTrue(
            any("Stop count wrong" in p["body"] for p in sent),
            "stop-count-collapse must be one of the <=2 pages; got %s"
            % [p["body"] for p in sent])
        collapse = [f for f in self.watch.all_findings
                    if f["rule"] == "stop-count-collapse"]
        self.assertEqual(collapse[0]["paged"], True)

    def test_the_17_28_cascade_costs_the_rider_one_interrupt(self):
        """Three page-worthy findings in eight seconds, one page.

        Four until 2026-08-31, when notification-repeat gained a stable key
        and started seeing the two "Off Route" pushes at 17:28:49 / 17:28:53
        that its byte key had counted as separate alerts: five. Three since
        754ed18 (17.9a, 2026-09-17), whose route-preserving exemption covers
        both of this window's aboard-swaps — swaps #5 and #6 (17:28:48,
        17:28:52) kept routes 1:904 > 1:546 and the 17:58:49 arrival. That
        change was replayed "against ~/otp-debug-logs", where 07-29 was
        already only a .gz, so it landed with this test skipped (75.27). What
        is left is riding-flip and notification-repeat, both superseded by
        the stop-count page — still one interrupt, which is what the ranking
        is for.
        """
        cascade = [p for p in self.watch.push_log
                   if INCIDENT_START_MS <= p["tsMs"] <= INCIDENT_END_MS]
        sent = [p for p in cascade if p.get("sent")]
        superseded = [p for p in cascade
                      if p.get("suppressed", "").startswith("superseded-by")]
        self.assertEqual(len(sent), 1)
        self.assertIn("Stop count wrong", sent[0]["body"])
        self.assertEqual(len(superseded), 2)
        for p in superseded:
            self.assertEqual(p["suppressed"], "superseded-by-stop-count-collapse")
        rules = {f["rule"] for f in self.watch.all_findings
                 if INCIDENT_START_MS <= f["tsMs"] <= INCIDENT_END_MS
                 and f.get("supersededBy") == "stop-count-collapse"}
        self.assertEqual(rules, {"riding-flip", "notification-repeat"})

    def test_replay_never_sends_a_real_push(self):
        for p in self.watch.push_log:
            self.assertIn(p["sent"], ("dry-run", False))

    def test_page_worthy_findings_carry_rider_ready_copy(self):
        for p in self.watch.push_log:
            self.assertLess(len(p["body"]), 120, p["body"])
            self.assertNotIn("!", p["body"])

    def test_the_progress_jumps_on_deviated_ticks_are_left_alone(self):
        """Twice on this ride the bar outran the bus — 17:05:12 (0% -> 13%)
        and 17:20:11 (35% -> 71%), each in one second while the Orange Line
        covered about 6.5 m — and until 26.8 progress-without-motion flagged
        both. Both ticks are `deviated`, and since 3112826 (26.8, 2026-09-22)
        a deviated tick's progress is a projection onto a route the rider is
        not on, so the rule leaves it alone. This test said "2" and was
        skipped from mid-August (75.27) until it was un-skipped red; it
        now pins what 26.8 decided, and that the two ticks really were
        deviated, so the zero is about the rule and not an empty replay.
        """
        hits = [f for f in self.watch.all_findings
                if f["rule"] == "progress-without-motion"]
        self.assertEqual(hits, [], [f["summary"] for f in hits])
        jumps = {r["t"]: r["payload"] for r in log_records(
            REAL_LOG, 1785362712000, 1785363612000,
            types={"UPDATE_PROGRESS"})
            if r["t"] in (1785362712054, 1785363611056)}
        self.assertEqual(sorted(jumps), [1785362712054, 1785363611056])
        self.assertEqual(
            [round(jumps[t]["currentLegProgress"], 2) for t in sorted(jumps)],
            [13.34, 70.57])
        for p in jumps.values():
            self.assertEqual(p["status"], "deviated")
            self.assertEqual(p["currentLegIndex"], 0)


class TestNotificationStormReplay(unittest.TestCase):
    """Replay the 7/31 ride whose 14-buzz storm nothing caught at the time.

    Every finding that ride produced was a rider note: the rider typed the
    complaint out by hand on a bike because the engine had no rule for a phone
    misbehaving at them. This is that rule, against that ride.
    """

    LOG = real_log("debug-2026-07-31.jsonl")

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(cls.LOG):
            raise unittest.SkipTest("%s not present" % cls.LOG)
        cls.tmp = tempfile.mkdtemp(prefix="ride-watch-storm-")
        cls.watch = run_replay(cls.LOG, watch=quiet_watch(cls.tmp))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def hits(self):
        return [f for f in self.watch.all_findings
                if f["rule"] == "notification-repeat"]

    def test_the_turn_alert_storm_is_caught_at_the_second_buzz(self):
        # Was 11:53:38, the 3rd buzz, until 2026-08-31. Thirty-one seconds
        # earlier is not the point — the point is that the same change is what
        # lets the rule see the 8/28 storms at all, and this ride proves it
        # costs nothing on the storm it was originally written for.
        first = self.hits()[0]
        self.assertEqual(first["time"], "11:53:07")
        self.assertEqual(first["severity"], "page")
        self.assertEqual(first["context"]["count"], 2)
        self.assertEqual(first["context"]["title"],
                         "Turn right on Village Lane")
        self.assertEqual(first["context"]["key"],
                         "UPCOMING_TURN_1785518021000_0_prepare")

    def test_it_fires_six_minutes_before_the_rider_had_to_type_it(self):
        note = next(f for f in self.watch.all_findings
                    if f["rule"] == "rider-note"
                    and "notifications" in f["summary"])
        self.assertLess(self.hits()[0]["tsMs"], note["tsMs"])
        gap = (note["tsMs"] - self.hits()[0]["tsMs"]) / 60000.0
        self.assertGreater(gap, 1.0)

    def test_fourteen_buzzes_cost_the_rider_one_finding(self):
        storm = [f for f in self.hits()
                 if f["context"]["title"] == "Turn right on Village Lane"
                 and f["time"].startswith("11:")]
        self.assertEqual(len(storm), 1)

    def test_the_page_copy_follows_the_rider_rules(self):
        for p in self.watch.push_log:
            self.assertLess(len(p["body"]), 120, p["body"])
            self.assertNotIn("!", p["body"])
        sent = [p for p in self.watch.push_log if p.get("sent")]
        self.assertTrue(any("Ignore the buzzing" in p["body"] for p in sent))


# The 2026-08-09 backwards itinerary: the rider photographed a trip sheet
# reading 7:29 PM above 7:18 PM. The onboard optimizer anchored an onward plan
# to stop 1:53313's realtime arrival, which the feed published as UPDATED with
# delay 0 while its neighbours ran ~11 min late — 9m13.9s behind the clock.
# The daemon watched the whole ride and raised nothing.
LOG_0809 = real_log("debug-2026-08-10.jsonl")
SESSION_0809 = "msmhi3j5-lnt6uw"


def backwards_itinerary(inversion_ms):
    """A walk -> bus -> walk trip whose bus leg starts before the walk ends."""
    payload = transit_itinerary()
    legs = payload["itinerary"]["legs"]
    legs[0]["startTime"] = T0
    legs[0]["endTime"] = T0 + 600000
    legs[1]["startTime"] = T0 + 600000 - inversion_ms
    legs[1]["endTime"] = T0 + 1200000
    legs[2]["startTime"] = T0 + 1200000
    legs[2]["endTime"] = T0 + 1500000
    return payload


class TestBackwardsItineraryRules(RuleTestCase):
    """The two 8/9 rules, on synthetic streams."""

    def test_a_backwards_itinerary_pages(self):
        b = StreamBuilder().start(backwards_itinerary(680170))
        hits = self.find(self.run_stream(b), "itinerary-backwards")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "page")
        self.assertEqual(hits[0]["context"]["leg"], 1)
        self.assertEqual(hits[0]["context"]["byMs"], 680170)

    # 34.1, 2026-09-28 16:04:37: the plan said the bus left 2m13s before the
    # bike leg ended, the live board (and the sheet) said the bike leg's end
    # to the second. The reading arrives before the swap and names no trip.
    def _live_then_swap(self, swapped_trip="1:100", realtime=True, age=1000):
        b = StreamBuilder().start().advance(1000)
        b.action("SET_LIVE_LEG_TIMES", {"1": {
            "boardEpoch": T0 + 600000, "boardSource": "stop",
            "boardRealtime": realtime, "boardIsFloor": False}})
        b.advance(age)
        payload = backwards_itinerary(133000)
        payload["itinerary"]["legs"][1]["tripId"] = swapped_trip
        b.start(payload)
        return self.find(self.run_stream(b), "itinerary-backwards")

    def test_a_live_board_on_the_same_trip_does_not_page(self):
        hits = self._live_then_swap()
        self.assertEqual([h["severity"] for h in hits], ["warn"])
        self.assertTrue(hits[0]["context"]["planTimeOnly"])
        self.assertEqual(hits[0]["context"]["byMs"], 133000)
        self.assertEqual(hits[0]["context"]["liveBoard"], {"1": T0 + 600000})

    def test_a_live_board_from_a_different_trip_still_pages(self):
        """A swap onto a different run keeps the leg index, not the bus."""
        hits = self._live_then_swap(swapped_trip="1:200")
        self.assertEqual([h["severity"] for h in hits], ["page"])
        self.assertEqual(hits[0]["context"]["byMs"], 133000)

    def test_a_scheduled_or_stale_live_board_still_pages(self):
        self.assertEqual(
            [h["severity"] for h in self._live_then_swap(realtime=False)],
            ["page"])
        self.assertEqual(
            [h["severity"] for h in self._live_then_swap(
                age=ride_watch.REPLAN_LIVE_BOARD_MAX_AGE_MS + 1000)],
            ["page"])

    def test_a_live_board_alone_raises_no_inversion(self):
        """2026-09-17 17:53:34: board 17:57:00, plan 18:02:32, bike leg ends
        17:58:15. The plan reads in order; the live board only excuses."""
        b = StreamBuilder().start().advance(1000)
        b.action("SET_LIVE_LEG_TIMES", {"1": {
            "boardEpoch": T0 + 300000, "boardSource": "stop",
            "boardRealtime": True, "boardIsFloor": False}})
        b.advance(1000).start(backwards_itinerary(0))
        self.assertEqual(self.find(self.run_stream(b), "itinerary-backwards"), [])

    def test_a_forward_itinerary_is_silent(self):
        b = StreamBuilder().start()
        self.assertEqual(self.find(self.run_stream(b), "itinerary-backwards"), [])

    def test_a_sub_threshold_overlap_is_not_an_inversion(self):
        """Clocks and rounding differ across the wire; a rider sees neither."""
        b = StreamBuilder().start(backwards_itinerary(1500))
        self.assertEqual(self.find(self.run_stream(b), "itinerary-backwards"), [])

    def test_a_a_mid_trip_swap_is_checked_too(self):
        b = StreamBuilder().start().advance(60000)
        b.start(backwards_itinerary(680170))
        self.assertEqual(
            len(self.find(self.run_stream(b), "itinerary-backwards")), 1)

    def test_b_a_stale_alight_candidate_pages(self):
        # The onboard flow runs BEFORE the trip exists, so this finding is held
        # and flushed when START_GO_MODE opens the trip.
        b = StreamBuilder()
        b.action("START_ONBOARD_OPTIMIZE", {"candidates": [
            {"busArrivalEpoch": T0 - 553857, "realtime": True,
             "stopId": "1:53313", "stopName": "2nd Ave S & 7th St"}]})
        b.advance(20000).start()
        hits = self.find(self.run_stream(b), "stale-alight-candidate")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["context"]["stopId"], "1:53313")
        self.assertEqual(hits[0]["context"]["behindMs"], 553857)
        # WARN, not page: as a page it spent the 2/trip budget on the precursor
        # and suppressed itinerary-backwards, the actionable one.
        self.assertEqual(hits[0]["severity"], "warn")

    def test_b_a_candidate_in_the_future_is_silent(self):
        b = StreamBuilder()
        b.action("START_ONBOARD_OPTIMIZE", {"candidates": [
            {"busArrivalEpoch": T0 + 600000, "stopId": "1:53314"}]})
        b.advance(20000).start()
        self.assertEqual(
            self.find(self.run_stream(b), "stale-alight-candidate"), [])

    def test_b_the_offered_results_are_checked_as_well(self):
        b = StreamBuilder()
        b.action("SET_ONBOARD_RESULT", [
            {"busArrivalEpoch": T0 - 553857, "stopId": "1:53313",
             "stopName": "2nd Ave S & 7th St"}])
        b.advance(20000).start()
        self.assertEqual(
            len(self.find(self.run_stream(b), "stale-alight-candidate")), 1)

    def test_b_a_repeat_optimize_does_not_say_it_twice(self):
        """One bad feed reading, one line — 8/9 produced four optimizes."""
        b = StreamBuilder()
        for _ in range(3):
            b.action("START_ONBOARD_OPTIMIZE", {"candidates": [
                {"busArrivalEpoch": T0 - 553857, "stopId": "1:53313"}]})
            b.advance(5000)
        b.start().advance(5000)
        b.action("START_ONBOARD_OPTIMIZE", {"candidates": [
            {"busArrivalEpoch": T0 - 553857, "stopId": "1:53313"}]})
        self.assertEqual(
            len(self.find(self.run_stream(b), "stale-alight-candidate")), 1)

    def test_b_only_the_worst_candidate_of_a_batch_is_reported(self):
        """One optimize is one anomaly, not five."""
        b = StreamBuilder()
        b.action("START_ONBOARD_OPTIMIZE", {"candidates": [
            {"busArrivalEpoch": T0 - 100000, "stopId": "1:a"},
            {"busArrivalEpoch": T0 - 553857, "stopId": "1:b"},
            {"busArrivalEpoch": T0 - 200000, "stopId": "1:c"}]})
        b.advance(20000).start()
        hits = self.find(self.run_stream(b), "stale-alight-candidate")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["context"]["stopId"], "1:b")


@unittest.skipUnless(os.path.exists(LOG_0809), "%s not present" % LOG_0809)
class TestBackwardsItineraryReplay(unittest.TestCase):
    """Replay the real 8/9 ride: would these rules have caught it?"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="ride-watch-0809-")
        cls.watch = run_replay(LOG_0809, watch=quiet_watch(cls.tmp))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def hits(self, rule):
        return [f for f in self.watch.all_findings
                if f["rule"] == rule and f["session"] == SESSION_0809]

    def test_the_backwards_itinerary_is_caught(self):
        hits = self.hits("itinerary-backwards")
        self.assertTrue(hits, "the 8/9 START_GO_MODE ran backwards and was "
                              "not flagged")
        # Leg 1 started 692,303 ms before leg 0 ended.
        self.assertEqual(hits[0]["context"]["leg"], 1)
        self.assertGreater(hits[0]["context"]["byMs"], 600000)

    def test_the_stale_candidate_is_caught_before_the_rider_is_shown_it(self):
        hits = self.hits("stale-alight-candidate")
        self.assertTrue(hits, "every onboard optimize fell through the "
                              "dispatch before this rule existed")
        # The first one fires at 19:24:38, five minutes before the rider was
        # sent to a route 22 that had already gone.
        self.assertLess(hits[0]["tsMs"], 1786321773307)

    def test_the_backwards_trip_sheet_is_what_reaches_the_rider(self):
        # Pages are capped at 2/trip, first come. The precursor rule fires
        # four times and would have spent the whole budget before the trip
        # sheet ever ran backwards, which is why it warns instead.
        paged = [p for p in self.watch.push_log if p.get("sent")]
        self.assertTrue(paged, "the whole incident raised nothing to the rider")
        self.assertTrue(
            any("backwards" in p["body"] for p in paged),
            "the rider was paged, but not about the thing they photographed: "
            "%s" % [p["body"] for p in paged])


class TestDuplicateRecords(RuleTestCase):
    """The debug-log client re-POSTs a batch it is not sure landed.

    ~1,000-1,700 records a day arrive twice across 8/27-8/29 — 3.7% of the
    8/27 stream — carrying the app's original `t` and payload id, differing
    only in the sidecar's `recv`. Every counting rule in the daemon read that
    stream as truth.
    """

    def test_a_re_posted_record_is_processed_once(self):
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        dup = dict(b.events[-1])
        dup["recv"] = dup["recv"] + 0.208
        b.events.append(dup)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "stop-count-collapse")), 1)
        self.assertEqual(watch.duplicate_records, 1)

    def test_a_genuine_second_event_is_not_a_duplicate(self):
        """Identity is (session, kind, type, t, payload id) — the app's own
        clock, not arrival. Two real events have two timestamps."""
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).position()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.duplicate_records, 0)

    def test_a_burst_inside_one_delivery_is_not_a_duplicate(self):
        """The correction of 2026-08-31. Identity alone dropped genuine records.

        8/27 13:35:02 carries 197 POSITION_RESPONSE actions inside 584 ms, one
        per in-flight request settling, and many share a millisecond. Keyed on
        identity alone the daemon discarded 492 real records that day, 461 of
        them POSITION_RESPONSE, to catch 1,207 true re-POSTs. Records written
        by one POST share a `recv`, so a repeat inside one delivery cannot be
        a re-send.
        """
        b = StreamBuilder().start().advance(1000).position()
        twin = dict(b.events[-1])          # same t, same payload, same delivery
        b.events.append(twin)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.duplicate_records, 0)

    def test_the_same_record_in_a_later_delivery_still_is(self):
        """The other half: differing `recv` is what makes it a re-POST."""
        b = StreamBuilder().start().advance(1000).position()
        again = dict(b.events[-1])
        again["recv"] = again["recv"] + 2.096   # the real 8/27 gap
        b.events.append(again)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.duplicate_records, 1)

    def test_a_client_minted_entry_id_is_preferred_over_the_heuristic(self):
        """Once entries carry ids the inference is unnecessary: a re-send
        carries the original's id, a burst member carries its own."""
        b = StreamBuilder().start().advance(1000).position()
        b.events[-1]["id"] = "sess-1a"
        again = dict(b.events[-1])
        again["recv"] = again["recv"] + 1.0
        again["t"] = again["t"] + 5          # heuristic would MISS this
        b.events.append(again)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.duplicate_records, 1)

    def test_the_dedup_ring_is_bounded(self):
        b = StreamBuilder().start()
        for _ in range(ride_watch.RECORD_DEDUP_RING + 500):
            b.advance(1000).position()
        watch = self.run_stream(b, finalize=False)
        self.assertLessEqual(len(watch._seen_records),
                             ride_watch.RECORD_DEDUP_RING)
        self.assertEqual(len(watch._seen_record_keys),
                         len(watch._seen_records))


class TestStalledProgressContext(RuleTestCase):
    """8/28: five stalled-progress findings read as a dead GPS receiver.

    The finding reported `anchor[0]` — where the rider FIRST stopped, up to 15
    minutes and 60 m ago — as `lat`/`lon`, and carried no fix time and no fix
    count at all. The receiver was healthy throughout: 2,168 distinct fixes,
    ~4.1 m apart.
    """

    def stall(self):
        b = StreamBuilder().start().advance(1000).progress(leg=2, prog=0.0)
        b.advance(1000).position()
        for i in range(20):
            # Drifting slowly, well inside STALL_RADIUS_M: stationary, but
            # emphatically still receiving.
            b.advance(60 * 1000).position_metres_north(1 + i % 3)
        watch = self.run_stream(b)
        hits = self.find(watch, "stalled-progress")
        self.assertTrue(hits)
        return hits[0]

    def test_the_finding_reports_where_the_rider_is_now(self):
        ctx = self.stall()["context"]
        self.assertEqual(ctx["lat"], StreamBuilder.LAT + 3 * 9.0e-6)
        self.assertNotEqual(ctx["lat"], ctx["anchorLat"])

    def test_the_anchor_is_still_reported_under_its_own_name(self):
        ctx = self.stall()["context"]
        self.assertEqual(ctx["anchorLat"], StreamBuilder.LAT)
        self.assertIsNotNone(ctx["anchorSetMs"])
        self.assertLess(ctx["movedFromAnchorM"], ride_watch.STALL_RADIUS_M)

    def test_the_finding_says_the_gps_is_alive(self):
        """The one fact that would have stopped the 8/28 misreading."""
        hit = self.stall()
        ctx = hit["context"]
        self.assertGreater(ctx["fixesSinceAnchor"], 10)
        self.assertLess(ctx["sinceLastFixMs"], ride_watch.GPS_GAP_MS)
        self.assertIsNotNone(ctx["lastFixMs"])
        self.assertIn("GPS live", hit["summary"])


class TestReplanNotConverging(RuleTestCase):
    """8/28 afternoon: 32 minutes re-planning into the State Fairgrounds.

    The destination was inside the fence, where the street graph stops. The
    distance never dropped below 427 m. reroute-storm counts reroute events
    and never looks at whether they work, so it had nothing to say.
    """

    def circling(self, replans=4, dest=430.0, unreachable_at=None):
        """A rider who keeps being re-planned at without getting closer."""
        b = StreamBuilder().start().advance(1000).progress(leg=2, dest=1200.0)
        b.advance(60 * 1000).progress(leg=2, dest=dest)
        for i in range(replans):
            b.advance(3 * 60 * 1000)
            if unreachable_at is not None and i == unreachable_at:
                b.notification(
                    title="This is as close as routing gets",
                    ntype="DESTINATION_UNREACHABLE",
                    message="Still 430m away and re-planning isn't closing "
                            "the gap.",
                    nid="DESTINATION_UNREACHABLE_destination_%d" % b.t)
                b.advance(1000)
            b.start()                     # the applied re-plan
            b.advance(30 * 1000).progress(leg=2, dest=dest + i)
        return self.run_stream(b, finalize=False)

    def test_re_planning_in_circles_pages(self):
        watch = self.circling()
        hits = self.find(watch, "replan-not-converging")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "page")
        self.assertEqual(hits[0]["context"]["appSaidUnreachable"], False)
        self.assertEqual(hits[0]["context"]["bestDistanceM"], 430.0)

    def test_it_waits_for_the_client_to_speak_first(self):
        """The client retires the mode on re-plan 3 and tells the rider on
        re-plan 4. Firing at 3 would page about a defect the app was in the
        middle of reporting itself."""
        self.assertNotIn("replan-not-converging",
                         self.rules(self.circling(replans=3)))

    def test_the_app_saying_it_first_means_the_daemon_stays_quiet(self):
        """DESTINATION_UNREACHABLE is the cheaper signal and the rider already
        has it on their phone at high priority. Repeating it would spend one
        of two interrupts saying nothing new."""
        watch = self.circling(unreachable_at=1)
        self.assertNotIn("replan-not-converging", self.rules(watch))
        hits = self.find(watch, "destination-unreachable")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "info")

    def test_re_planning_that_is_working_is_not_a_finding(self):
        """A rider on a changing bus network gets re-planned at constantly.
        Closing the distance is the whole difference."""
        b = StreamBuilder().start().advance(1000).progress(leg=2, dest=4000.0)
        for i in range(6):
            b.advance(3 * 60 * 1000).start()
            b.advance(30 * 1000).progress(leg=2, dest=4000.0 - 400 * (i + 1))
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("replan-not-converging", self.rules(watch))

    def test_gps_scatter_is_not_a_gain(self):
        """DEST_GAIN_MIN_M mirrors the client's 50 m for a reason: 8/28's
        427 m floor wandered by tens of metres for half an hour."""
        b = StreamBuilder().start().advance(1000).progress(leg=2, dest=430.0)
        for i in range(5):
            b.advance(3 * 60 * 1000).start()
            b.advance(30 * 1000).progress(leg=2, dest=430.0 - 20 * (i % 2))
        watch = self.run_stream(b, finalize=False)
        self.assertIn("replan-not-converging", self.rules(watch))

    def test_a_real_gain_clears_the_count(self):
        """Whatever changed, the rider is moving again and gets the machinery
        back — same as the client resetting stalledModes."""
        b = StreamBuilder().start().advance(1000).progress(leg=2, dest=900.0)
        for _ in range(3):
            b.advance(3 * 60 * 1000).start()
            b.advance(30 * 1000).progress(leg=2, dest=900.0)
        b.advance(30 * 1000).progress(leg=2, dest=700.0)     # 200 m of real gain
        b.advance(3 * 60 * 1000).start()
        b.advance(30 * 1000).progress(leg=2, dest=700.0)
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("replan-not-converging", self.rules(watch))

    def test_one_replan_logged_twice_counts_once(self):
        """8/28 16:44:06: a START_REROUTE and the START_GO_MODE that applied
        its result, in the same second. Counting both retires a converging
        trip on half the evidence the client used."""
        b = StreamBuilder().start().advance(1000).progress(leg=2, dest=430.0)
        for _ in range(3):
            b.advance(3 * 60 * 1000)
            b.action("START_REROUTE", {"autoApply": True,
                                       "reason": "boarded-earlier"})
            b.start()                     # same second, one re-plan
            b.advance(30 * 1000).progress(leg=2, dest=430.0)
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("replan-not-converging", self.rules(watch))

    def test_a_trip_with_no_measured_distance_never_fires(self):
        """"No net reduction" is not a fact you can hold about a distance
        nobody has measured — the client's own null-state guard."""
        b = StreamBuilder().start().advance(1000).progress(leg=2)
        for _ in range(8):
            b.advance(3 * 60 * 1000).start()
            b.advance(30 * 1000).progress(leg=2)
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("replan-not-converging", self.rules(watch))

    def test_the_page_copy_follows_the_rider_rules(self):
        watch = self.circling()
        body = [p for p in watch.push_log
                if "Re-planning" in p["body"]][0]["body"]
        self.assertLess(len(body), 120, body)
        self.assertNotIn("!", body)
        self.assertIn("Finish from here", body)


class TestEarlyLegTransition(RuleTestCase):
    """13.4. Nothing in this engine watched leg transitions, so 13.1 — the app
    stepping onto the bus leg while the rider was still biking to the stop —
    reached the backlog only because the rider typed it in, 97 s later.
    """

    def approaching(self, prior_pct=71.88, riding=False, leg=1):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(leg=0, prog=prior_pct)
        if riding:
            b.advance(1000).riding(leg=leg)
        b.advance(1000).transition_leg(leg)
        return self.run_stream(b, finalize=False)

    def test_advancing_onto_the_bus_leg_too_early_warns(self):
        watch = self.approaching()
        hits = self.find(watch, "early-leg-transition")
        self.assertEqual(len(hits), 1, self.rules(watch))
        self.assertEqual(hits[0]["severity"], "warn")
        ctx = hits[0]["context"]
        self.assertEqual(ctx["legIndex"], 1)
        self.assertEqual(ctx["priorLegIndex"], 0)
        self.assertAlmostEqual(ctx["priorLegProgressPct"], 71.88)

    def test_a_finished_access_leg_is_an_ordinary_transition(self):
        """Ride 2 of 2026-09-09: leg 0 read 100 % at 09:14:39 and SET_RIDING
        landed 2 s later. A rule keyed on "riding is unset" alone fires on
        this one too, which is why the threshold is on the leg being left."""
        self.assertNotIn("early-leg-transition",
                         self.rules(self.approaching(prior_pct=100.0)))

    def test_a_rider_already_aboard_is_never_reported(self):
        self.assertNotIn("early-leg-transition",
                         self.rules(self.approaching(riding=True)))

    def test_a_street_leg_is_none_of_this_rules_business(self):
        """Leg 2 of the fixture is a walk. Advancing onto it early is what
        arriving somewhere looks like."""
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(leg=1, prog=40.0, stops=3)
        b.advance(1000).transition_leg(2)
        self.assertNotIn("early-leg-transition",
                         self.rules(self.run_stream(b, finalize=False)))

    def test_a_leg_we_never_saw_progress_on_says_nothing(self):
        """No measurement, no finding — the same guard replan-not-converging
        uses for a distance nobody measured."""
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).transition_leg(1)
        self.assertNotIn("early-leg-transition",
                         self.rules(self.run_stream(b, finalize=False)))

    def test_it_is_reported_once_per_leg(self):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(leg=0, prog=60.0)
        b.advance(1000).transition_leg(1)
        b.advance(1000).transition_leg(1)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "early-leg-transition")), 1)

    def test_it_never_costs_the_rider_a_page(self):
        watch = self.approaching()
        self.assertEqual([p for p in watch.push_log if p["sent"]], [])

    def test_the_transition_still_clears_the_riding_fact_on_alight(self):
        """The rule runs first in _on_transition_leg; the alight-clear below
        it must be untouched."""
        b = StreamBuilder().start().advance(1000).riding(leg=1)
        b.advance(1000).transition_leg(2)
        watch = self.run_stream(b, finalize=False)
        self.assertIsNone(watch.trips[SESSION].riding)


class TestUnreachableButRoutable(RuleTestCase):
    """13.8. 2026-09-09 09:41:35: the app raised DESTINATION_UNREACHABLE while
    every REROUTE_SNAPSHOT it had taken came back with plans ending 0.5 m from
    the address. The 8/28 Fairgrounds ride — the case the client's guard was
    built for — is the control: there the snapshots genuinely stopped short.
    """

    def gave_up(self, ends=None, snapshot_age_ms=60 * 1000):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(leg=2, dest=1670.0)
        b.advance(1000).reroute_snapshot(ends=ends)
        b.advance(snapshot_age_ms).destination_unreachable()
        return self.run_stream(b, finalize=False)

    # ~2 km north-west of DEST: a plan that stops well short of the address.
    SHORT = (44.83455, -93.30986)

    def test_a_give_up_contradicted_by_its_own_plan_pages(self):
        watch = self.gave_up()
        hits = self.find(watch, "unreachable-but-routable")
        self.assertEqual(len(hits), 1, self.rules(watch))
        self.assertEqual(hits[0]["severity"], "page")
        self.assertLess(hits[0]["context"]["bestGapM"], 1.0)
        self.assertEqual(hits[0]["context"]["snapshotsArriving"], 1)

    def test_plans_that_really_do_stop_short_are_the_app_behaving(self):
        """8/28's destination was inside the State Fairgrounds fence."""
        watch = self.gave_up(ends=[self.SHORT])
        self.assertNotIn("unreachable-but-routable", self.rules(watch))
        self.assertIn("destination-unreachable", self.rules(watch))

    def test_a_stale_snapshot_does_not_count(self):
        """Three minutes is two captures at the 90 s cadence. A plan from the
        other end of the ride says nothing about now."""
        watch = self.gave_up(
            snapshot_age_ms=ride_watch.UNREACHABLE_SNAPSHOT_WINDOW_MS + 60000)
        self.assertNotIn("unreachable-but-routable", self.rules(watch))

    def test_the_app_still_gets_its_own_info_finding(self):
        watch = self.gave_up()
        info = self.find(watch, "destination-unreachable")
        self.assertEqual(len(info), 1)
        self.assertEqual(info[0]["severity"], "info")

    def test_it_is_reported_once(self):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(leg=2, dest=1670.0)
        b.advance(1000).reroute_snapshot()
        b.advance(30000).destination_unreachable()
        b.advance(30000).destination_unreachable()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "unreachable-but-routable")), 1)

    def test_the_page_copy_follows_the_rider_rules(self):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(leg=2, dest=1670.0)
        b.advance(1000).reroute_snapshot()
        b.advance(60000).destination_unreachable()
        # Past the coalescing window, so the page has actually gone out.
        b.advance(ride_watch.PAGE_COALESCE_MS + 1000).progress(leg=2)
        watch = self.run_stream(b, finalize=False)
        body = [p for p in watch.push_log
                if "cannot reach" in p["body"]][0]["body"]
        self.assertLess(len(body), 120, body)
        self.assertNotIn("!", body)

    def test_a_summarised_snapshot_is_not_evidence_either_way(self):
        """The recorder stubs big payloads. "Could not look" is not "the plans
        stopped short"."""
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(leg=2, dest=1670.0)
        b.advance(1000).action("REROUTE_SNAPSHOT",
                               {"__summary": True, "chars": 461450})
        b.advance(30000).destination_unreachable()
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("unreachable-but-routable", self.rules(watch))

    def test_the_snapshot_cadence_is_never_counted_as_a_replan(self):
        """The README's standing warning, now enforced: REROUTE_SNAPSHOT is a
        90 s recording. Ten of them are a rider waiting for a bus, not ten
        re-plans, and replan-not-converging must stay silent through them."""
        b = StreamBuilder().start().advance(1000).progress(leg=2, dest=430.0)
        for _ in range(10):
            b.advance(90 * 1000).reroute_snapshot()
            b.advance(1000).progress(leg=2, dest=430.0)
        watch = self.run_stream(b, finalize=False)
        self.assertNotIn("replan-not-converging", self.rules(watch))
        trip = watch.trips[SESSION]
        self.assertEqual(trip.dest_replans_since_gain, 0)
        self.assertEqual(trip.snapshots_since_gain, 10)

    def test_the_replan_count_carries_the_observable_beside_it(self):
        """The re-plan count is a lower bound — the client's quiet access
        re-plans dispatch nothing — so the finding says how many snapshot
        cycles have gone by without a gain as well."""
        b = StreamBuilder().start().advance(1000).progress(leg=2, dest=430.0)
        for _ in range(4):
            b.advance(90 * 1000).reroute_snapshot()
            b.advance(60 * 1000).start()
            b.advance(30 * 1000).progress(leg=2, dest=430.0)
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "replan-not-converging")
        self.assertEqual(len(hits), 1, self.rules(watch))
        self.assertEqual(hits[0]["context"]["snapshotsSinceGain"], 4)


class TestReportDeadline(RuleTestCase):
    """8/28: a wrap-up that never appeared paged nobody, ever.

    _report_fallback_push had one call site, guarded by _thread_missing, which
    is true only when the tmux spawn failed or the pane is dead. That evening's
    thread spawned fine, took the wrap-up line, and sat at a permission prompt
    for about three hours.
    """

    def ended_ride(self, thread_ok=True):
        thread = StubThread(ok=thread_ok)
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        b.advance(1000).stop()
        watch = self.run_stream(b, finalize=False, thread=thread)
        return watch

    def fallbacks(self, watch):
        return [p for p in watch.push_log if p["kind"] == "fallback"]

    def test_a_deadline_is_armed_when_a_wrap_up_is_asked_for(self):
        watch = self.ended_ride()
        self.assertEqual(len(watch.report_deadlines), 1)
        # The exact path the thread was handed, not a second guess at it.
        req = json.loads(read_text(report_requests(self.tmp)[0]))
        self.assertEqual(watch.report_deadlines[0]["reportPath"],
                         req["reportPath"])

    def test_a_healthy_thread_that_never_writes_still_pages(self):
        """The 8/28 hole. Nothing is wrong with the pane; the report simply
        does not exist."""
        watch = self.ended_ride()
        self.assertEqual(self.fallbacks(watch), [])
        watch.clock_ms += ride_watch.REPORT_DEADLINE_MS + 1000
        watch.check_timers()
        self.assertEqual(len(self.fallbacks(watch)), 1)
        self.assertIn("Report pending", self.fallbacks(watch)[0]["body"])

    def test_the_deadline_survives_the_trip_being_deleted(self):
        """_end_trip does `del self.trips[session]`, so check_timers' own loop
        can never see an ended ride. The deadline is not on the trip."""
        watch = self.ended_ride()
        self.assertEqual(watch.trips, {})
        watch.clock_ms += ride_watch.REPORT_DEADLINE_MS + 1000
        watch.check_timers()
        self.assertEqual(len(self.fallbacks(watch)), 1)

    def test_a_wrap_up_that_lands_in_time_pages_nobody(self):
        watch = self.ended_ride()
        path = watch.report_deadlines[0]["reportPath"]
        with open(path, "w") as f:
            f.write("# ride report\n")
        watch.check_timers()
        watch.clock_ms += ride_watch.REPORT_QUIET_MS + 1000   # 64.4
        watch.check_timers()
        self.assertEqual(self.fallbacks(watch), [])
        self.assertEqual(watch.report_deadlines, [])

    def test_the_rider_is_paged_once_not_every_tick(self):
        watch = self.ended_ride()
        watch.clock_ms += ride_watch.REPORT_DEADLINE_MS + 1000
        for _ in range(5):
            watch.clock_ms += 60 * 1000
            watch.check_timers()
        self.assertEqual(len(self.fallbacks(watch)), 1)

    def test_a_clean_ride_arms_nothing(self):
        """No findings, no request file, nothing to wait for."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).stop()
        watch = self.run_stream(b, finalize=False, thread=StubThread())
        self.assertEqual(watch.report_deadlines, [])

    def test_a_failed_spawn_pages_nothing_and_arms_an_unasked_deadline(self):
        """25.2. Until 2026-09-22 a failed spawn paged in the same tick as the
        trip ended — "Ride ended — N findings. Report pending; open Claude and
        say 'ride report'" — while the next log line retired the pane with "no
        wrap-up owed". 2026-09-21 17:54:19, and again at 16:43:54.

        Nobody was asked, so nothing can be late and nothing is paged. The
        deadline is armed anyway so a live console can still be handed the
        request, and marked unasked so it lapses in silence if none is."""
        watch = self.ended_ride(thread_ok=False)
        self.assertEqual(self.fallbacks(watch), [])
        self.assertEqual(len(watch.report_deadlines), 1)
        self.assertIs(watch.report_deadlines[0]["asked"], False)

    def test_an_unasked_deadline_lapses_without_paging(self):
        """The rest of 25.2: ten minutes later, still nothing, still no page.

        And the pane is not spared for it — an unasked entry is a hope of
        reassignment, not a console that is writing."""
        watch = self.ended_ride(thread_ok=False)
        self.assertEqual([r["why"] for r in watch.thread_reaps],
                         ["trip ended (stop), no thread to write it up"])
        watch.clock_ms += ride_watch.REPORT_DEADLINE_MS + 1000
        watch.check_timers()
        self.assertEqual(self.fallbacks(watch), [])
        self.assertEqual(watch.report_deadlines, [])

    def test_an_unasked_wrap_up_handed_to_a_live_console_can_be_paged(self):
        """Reassignment is what the unasked entry is armed for. Once a thread
        that is actually alive has been asked, missing it is a broken promise
        like any other and pages at its new deadline."""
        watch = self.ended_ride(thread_ok=False)
        entry = watch.report_deadlines[0]
        entry["asked"] = True                 # as _maybe_reassign_wrap_up does
        watch.clock_ms += ride_watch.REPORT_DEADLINE_MS + 1000
        watch.check_timers()
        self.assertEqual(len(self.fallbacks(watch)), 1)
        self.assertIn("Report pending", self.fallbacks(watch)[0]["body"])

    def test_the_deadline_survives_a_daemon_restart(self):
        """Restart-on-commit is now a thing that happens to this process
        mid-evening, and the promise must outlive it."""
        watch = self.ended_ride()
        restarted = quiet_watch(self.tmp)
        self.assertEqual(len(restarted.report_deadlines), 1)
        restarted.clock_ms = watch.clock_ms + ride_watch.REPORT_DEADLINE_MS + 1
        restarted.check_timers()
        self.assertEqual(len(self.fallbacks(restarted)), 1)


class TestArrivalEndsTheRide(RuleTestCase):
    """8/31: the rider arrived at 18:52 and the app talked until 20:36.

    Every trip-end this daemon had was a silence — STOP_GO_MODE, the
    15-minute timeout, replay EOF — and that evening the stream never fell
    silent: 18,105 records of `status: "completed"` at 42 m from the door,
    across a UTC day rollover, still arriving two hours later. So the ride was
    never closed, no report request was ever written, and nobody was asked to
    write it up.
    """

    def arrived_ride(self, thread=None, minutes=6, arrive=True,
                     findings=True, note_after_ms=None):
        b = StreamBuilder().start().advance(1000).position()
        if findings:
            b.advance(1000).progress(leg=1, stops=6, prog=20.0)
            b.advance(1000).progress(leg=1, stops=1, prog=21.0)
        else:
            b.advance(1000).progress(leg=1, stops=6, prog=20.0)
        if arrive:
            b.advance(1000).action("SET_ARRIVED", 1)
        if note_after_ms is not None:
            b.advance(note_after_ms).note("thanks, made it")
        # ...and then the app goes on ticking, exactly as it did that evening.
        for _ in range(minutes * 2):
            b.advance(30000).position().progress(
                leg=2, prog=76.4, status="completed", next_stop=None)
        return self.run_stream(b, finalize=False, thread=thread)

    def test_a_ride_that_keeps_ticking_after_arrival_still_ends(self):
        watch = self.arrived_ride()
        self.assertEqual([t.end_reason for t in watch.ended_trips], ["arrived"])
        self.assertEqual(watch.trips, {})

    def test_the_closed_ride_asks_for_its_report(self):
        watch = self.arrived_ride()
        paths = report_requests(self.tmp)
        self.assertEqual(len(paths), 1)
        req = json.loads(read_text(paths[0]))
        self.assertEqual(req["endReason"], "arrived")
        self.assertGreaterEqual(req["findingsCount"], 1)

    def test_the_ride_is_not_closed_inside_the_grace_window(self):
        """A rider who is still typing at the destination is still on the
        ride; five minutes is the window their note has to arrive in."""
        watch = self.arrived_ride(minutes=2)
        self.assertEqual(watch.ended_trips, [])
        self.assertEqual(len(watch._active_trips()), 1)

    def test_a_note_typed_at_the_destination_is_inside_the_ride(self):
        watch = self.arrived_ride(note_after_ms=60 * 1000)
        req = json.loads(read_text(report_requests(self.tmp)[0]))
        self.assertEqual([n["text"] for n in req["riderNotes"]],
                         ["thanks, made it"])

    def test_completed_status_closes_a_ride_that_never_said_set_arrived(self):
        """SET_ARRIVED fires once per mount, so a trip adopted afterwards can
        never see it. `status: "completed"` is the same fact, every tick."""
        watch = self.arrived_ride(arrive=False)
        self.assertEqual([t.end_reason for t in watch.ended_trips], ["arrived"])

    def test_boarding_after_an_arrival_puts_the_ride_back_in_progress(self):
        """Arrival is an inference and this one acts on it, so the ride has to
        be able to say it is not over."""
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(leg=1, stops=6, prog=20.0)
        b.advance(1000).action("SET_ARRIVED", 1)
        b.advance(1000).riding(leg=1)
        for _ in range(20):
            b.advance(30000).position().progress(leg=1, stops=5, prog=30.0)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.ended_trips, [])
        trip = watch._active_trips()[0]
        self.assertIsNone(trip.arrived_ms)

    def test_a_later_leg_after_an_arrival_puts_the_ride_back_in_progress(self):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(leg=1, stops=6, prog=20.0)
        b.advance(1000).action("SET_ARRIVED", 1)
        for _ in range(20):
            b.advance(30000).position().progress(leg=2, stops=None, prog=30.0)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.ended_trips, [])
        self.assertIsNone(watch._active_trips()[0].arrived_ms)

    def test_a_trip_the_app_calls_completed_is_never_adopted(self):
        """Both of 8/31's phantom rides were adopted off post-arrival ticks of
        a trip that was already finished: 37 findings about a rider standing
        still, two threads, two reports."""
        thread = StubThread()
        b = StreamBuilder()
        for _ in range(12):
            b.advance(1000).position().progress(
                leg=3, prog=76.4, status="completed", next_stop=None)
        watch = self.run_stream(b, finalize=False, thread=thread)
        self.assertEqual(watch.trips, {})
        self.assertEqual(watch.ended_trips, [])
        self.assertEqual(thread.spawns, [])
        self.assertEqual(watch.all_findings, [])

    def test_a_closed_ride_is_not_re_adopted_off_the_next_tick(self):
        """8/27 replayed with the arrival rule and without this guard turned
        one 4.5-hour ride into nine: close at arrival, re-adopt sixty seconds
        later, arrive again five minutes on. Post-arrival ticks do not all say
        `completed` — that afternoon the app went on map-matching a stationary
        rider and calling it `deviated`."""
        b = StreamBuilder().start().advance(1000).position()
        b.advance(1000).progress(leg=1, stops=6, prog=20.0)
        b.advance(1000).action("SET_ARRIVED", 1)
        for _ in range(60):        # half an hour of post-arrival noise
            b.advance(30000).position().progress(leg=1, prog=76.4,
                                                 status="deviated")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual([t.end_reason for t in watch.ended_trips], ["arrived"])
        self.assertEqual(watch.trips, {})

    def test_a_restart_does_not_re_adopt_a_ride_closed_at_arrival(self):
        """The app is still streaming; restart-on-commit happens mid-evening."""
        watch = self.arrived_ride()
        restarted = quiet_watch(self.tmp)
        self.assertEqual(restarted.ended_arrived, watch.ended_arrived)
        b = StreamBuilder()
        b.advance(1000).progress(leg=2, prog=76.4, status="deviated")
        for ev in b.events:
            restarted.process(ev)
        self.assertEqual(restarted.ended_trips, [])
        self.assertEqual(restarted.trips, {})

    def test_a_new_start_go_mode_reopens_a_session_closed_at_arrival(self):
        """The rider asking for another ride under the same app load."""
        watch = self.arrived_ride()
        b = StreamBuilder(t=watch.clock_ms + 60000).start()
        b.advance(1000).progress(leg=0, stops=5, prog=1.0)
        for ev in b.events:
            watch.process(ev)
        self.assertEqual(len(watch._active_trips()), 1)

    def test_a_live_trip_is_still_adopted(self):
        """The guard is about `completed`, not about adoption."""
        b = StreamBuilder().advance(1000).progress(leg=1, stops=5, prog=20.0)
        watch = self.run_stream(b, finalize=False)
        self.assertTrue(watch.trips[SESSION].adopted)


class TestSessionChurn(RuleTestCase):
    """8/31 18:52:14 and 18:52:55: one situation, two session ids.

    Same phone, same frozen itinerary, 41 s apart, because the app re-mounted
    and the debug-log client minted a new id. The daemon read two rides.
    """

    def remounted_ride(self, thread=None, gap_ms=41000, device2="dev-1",
                       leg2=1, prog2=40.0, tail=None):
        b = StreamBuilder(device="dev-1")
        b.advance(1000).progress(leg=1, prog=40.0, stops=5)      # adopted
        b.advance(1000).position()
        b.session = "session-b"
        b.device = device2
        b.advance(gap_ms).progress(leg=leg2, prog=prog2, stops=5)
        b.advance(1000).position()
        if tail is not None:
            tail(b)
        return self.run_stream(b, finalize=False, thread=thread)

    def test_a_remount_mid_ride_is_one_ride_not_two(self):
        watch = self.remounted_ride()
        self.assertEqual(len(watch._active_trips()), 1)
        trip = watch.trips[SESSION]
        self.assertIs(watch.trips["session-b"], trip)
        self.assertEqual(trip.sessions, [SESSION, "session-b"])

    def test_the_split_is_recorded_rather_than_papered_over(self):
        """The app half of this is someone else's fix; the evidence for it has
        to be somewhere."""
        watch = self.remounted_ride()
        hits = self.find(watch, "session-churn")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "warn")
        self.assertEqual(hits[0]["context"]["newSession"], "session-b")
        self.assertEqual(hits[0]["context"]["priorSession"], SESSION)
        self.assertEqual(watch.push_log, [])          # not worth a buzz

    def test_the_continuation_gets_no_second_ride_thread(self):
        thread = StubThread()
        self.remounted_ride(thread=thread)
        self.assertEqual(len(thread.spawns), 1)
        self.assertEqual(thread.kinds().count("start"), 1)

    def test_one_ride_writes_one_report_request(self):
        def tail(b):
            b.advance(1000).progress(leg=1, prog=41.0, stops=1)   # collapse
            b.advance(1000).stop()

        watch = self.remounted_ride(tail=tail)
        self.assertEqual(len(watch.ended_trips), 1)
        paths = report_requests(self.tmp)
        self.assertEqual(len(paths), 1)
        req = json.loads(read_text(paths[0]))
        self.assertEqual(req["session"], SESSION)
        self.assertEqual(req["sessions"], [SESSION, "session-b"])
        self.assertEqual(watch.trips, {})

    def test_a_stop_under_the_new_id_ends_the_one_ride(self):
        watch = self.remounted_ride(tail=lambda b: b.advance(1000).stop())
        self.assertEqual(len(watch.ended_trips), 1)
        self.assertEqual(watch.ended_trips[0].session, SESSION)
        self.assertEqual(watch.trips, {})

    def test_the_timers_see_a_continued_ride_once(self):
        """Both ids are keys in self.trips; iterating .values() would tick the
        same ride twice and end it twice."""
        def tail(b):
            b.advance(ride_watch.SESSION_TIMEOUT_MS + 60000)
            b.session = "someone-else"
            b.device = None
            b.action("UPDATE_POSITION", {})

        watch = self.remounted_ride(tail=tail)
        self.assertEqual([t.end_reason for t in watch.ended_trips], ["timeout"])
        self.assertEqual(watch.trips, {})

    def test_a_second_phone_is_never_merged(self):
        watch = self.remounted_ride(device2="dev-2")
        self.assertEqual(len(watch._active_trips()), 2)
        self.assertEqual(self.find(watch, "session-churn"), [])

    def test_a_remount_the_daemon_cannot_vouch_for_is_never_merged(self):
        """No device id on the records: nothing anchors the two ids together."""
        b = StreamBuilder()
        b.advance(1000).progress(leg=1, prog=40.0, stops=5)
        b.session = "session-b"
        b.advance(41000).progress(leg=1, prog=40.0, stops=5)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(watch._active_trips()), 2)

    def test_a_late_new_session_is_its_own_ride(self):
        watch = self.remounted_ride(
            gap_ms=ride_watch.CONTINUATION_GAP_MS + 5000)
        self.assertEqual(len(watch._active_trips()), 2)

    def test_a_ride_that_starts_over_at_leg_zero_is_its_own_ride(self):
        """The gate that carries the weight: a genuinely new ride begins at
        the top of its first leg, not where the last one left off."""
        watch = self.remounted_ride(leg2=0, prog2=0.0)
        self.assertEqual(len(watch._active_trips()), 2)

    def test_a_different_place_in_the_same_leg_is_its_own_ride(self):
        watch = self.remounted_ride(prog2=70.0)
        self.assertEqual(len(watch._active_trips()), 2)

    def test_a_note_whose_session_was_guessed_still_finds_the_ride(self):
        """The sidecar guesses a note's session from the log tail and can
        miss; the daemon falls back to "the one ride that is running". A
        re-mount holds two session keys, and counting those as two rides
        would drop the note the rider just typed."""
        def tail(b):
            b.advance(1000).note("driver blew past my stop",
                                 session="who-knows")

        watch = self.remounted_ride(tail=tail)
        trip = watch.trips[SESSION]
        self.assertEqual([n["text"] for n in trip.notes],
                         ["driver blew past my stop"])

    def test_a_new_session_that_starts_go_mode_is_taken_at_its_word(self):
        """An explicit START_GO_MODE is the rider asking for a ride. Only the
        adoption path — a resume, which emits none — can be a continuation."""
        b = StreamBuilder(device="dev-1")
        b.advance(1000).progress(leg=1, prog=40.0, stops=5)
        b.session = "session-b"
        b.advance(20000).start()
        b.advance(1000).progress(leg=1, prog=40.0, stops=5)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(watch._active_trips()), 2)


class TmuxResult:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


class FakeTmux:
    """Answers `list-sessions` from a fixed list and records every argv."""

    def __init__(self, names):
        self.names = names
        self.calls = []

    def __call__(self, args, timeout=20):
        self.calls.append(args)
        if args[0] == "list-sessions":
            return TmuxResult(0, "\n".join(self.names))
        return TmuxResult(0, "")

    def killed(self):
        return [a[2] for a in self.calls if a[0] == "kill-session"]


class TestWrapUpPaneOutlivesTheNextRide(RuleTestCase):
    """Backlog 2.6, and the log says the mechanism plainly.

    15:52:31 "wrap-up now" to ride-1535; 15:52:48 the next ride starts and
    "previous ride thread(s) killed: ride-1535" — seventeen seconds. Again at
    17:07:50 -> 17:08:43 with ride-1700, and that report never existed; the
    deadline paged about it at 17:17:50. Not a daemon restart, which is what
    the backlog line says: it is _begin_ride_thread on the NEXT ride.
    """

    def ended_ride(self):
        thread = StubThread()
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        b.advance(1000).stop()
        watch = self.run_stream(b, finalize=False, thread=thread)
        return watch, thread

    def fallbacks(self, watch):
        return [p for p in watch.push_log if p["kind"] == "fallback"]

    def test_the_deadline_remembers_which_pane_was_asked(self):
        watch, thread = self.ended_ride()
        self.assertEqual(watch.report_deadlines[0].get("tmux"),
                         thread.spawns[0][0])

    def test_the_pane_still_writing_a_wrap_up_is_not_killed(self):
        watch, thread = self.ended_ride()
        pane = thread.spawns[0][0]
        fake = FakeTmux([pane, "ride-0101", "0", "ride-test-smoke"])
        watch._tmux = fake
        watch._kill_previous_threads(keep="ride-9999")
        self.assertEqual(fake.killed(), ["ride-0101"])

    def test_a_pane_whose_wrap_up_landed_is_killable_again(self):
        watch, thread = self.ended_ride()
        pane = thread.spawns[0][0]
        with open(watch.report_deadlines[0]["reportPath"], "w") as f:
            f.write("# ride report\n")
        watch.check_timers()
        watch.clock_ms += ride_watch.REPORT_QUIET_MS + 1000
        watch.check_timers()
        fake = FakeTmux([pane])
        watch._tmux = fake
        watch._kill_previous_threads(keep="ride-9999")
        self.assertEqual(fake.killed(), [pane])

    def test_a_pane_whose_deadline_expired_is_killable_again(self):
        """Protection lasts REPORT_DEADLINE_MS, not forever: a pane that never
        writes must not pin the namespace for the rest of the evening."""
        watch, thread = self.ended_ride()
        pane = thread.spawns[0][0]
        watch.clock_ms += ride_watch.REPORT_DEADLINE_MS + 1000
        watch.check_timers()
        self.assertEqual(len(self.fallbacks(watch)), 1)
        fake = FakeTmux([pane])
        watch._tmux = fake
        watch._kill_previous_threads(keep="ride-9999")
        self.assertEqual(fake.killed(), [pane])

    def test_a_timeout_end_gives_the_thread_the_whole_window(self):
        """A timeout end is stamped with the ride's last event, fifteen
        minutes in the past. 8/31 18:00:34: "wrap-up expected ... by 17:55:33",
        and the missing-report page went out in the same second."""
        thread = StubThread()
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        b.advance(ride_watch.SESSION_TIMEOUT_MS + 60000)
        b.session = "other-session"
        b.action("UPDATE_POSITION", {})
        watch = self.run_stream(b, finalize=False, thread=thread)
        self.assertEqual([t.end_reason for t in watch.ended_trips], ["timeout"])
        self.assertEqual(self.fallbacks(watch), [])
        self.assertGreaterEqual(watch.report_deadlines[0]["dueMs"],
                                watch.clock_ms + ride_watch.REPORT_DEADLINE_MS)


class ScriptedTmux:
    """A tmux whose `capture-pane` answers from a script, in order.

    The last screen repeats once the script runs out, so a test can say "busy
    for two polls, then ready" without counting polls.
    """

    def __init__(self, screens):
        self.screens = list(screens)
        self.calls = []

    def __call__(self, args, timeout=20):
        self.calls.append(args)
        if args[0] == "capture-pane":
            screen = (self.screens.pop(0) if len(self.screens) > 1
                      else self.screens[0])
            return TmuxResult(0, screen)
        return TmuxResult(0, "")

    def typed(self):
        return [a[4] for a in self.calls
                if a[0] == "send-keys" and "-l" in a]

    def submits(self):
        return [a for a in self.calls
                if a[0] == "send-keys" and a[-1] == "Enter"]


READY_PANE = "  some output\n\n ❯ \n  ? for shortcuts"
BUSY_PANE = "  Herding… (14s · esc to interrupt)\n\n ❯ \n"
# The screen `tmux capture-pane -t ride-1122` showed at 2026-09-08 12:09.
BLOCKED_PANE = (
    "  Bash(cd ~/.claude/plans && grep -n foo bar.md)\n"
    "  Compound command contains `cd` with a relative file read while a\n"
    "  Read() deny rule exists\n\n"
    "  Do you want to proceed?\n  ❯ 1. Yes\n    2. No\n")


class TestThreadEventsFile(RuleTestCase):
    """2026-09-21: nothing is typed into the pane. A milestone is one numbered
    line appended to `<name>.events.log`; the thread waits on the file with
    ride-wait.sh (a Monitor until 2026-10-10), started by its kickoff prompt. 12.4's
    whole family (a wrap-up typed into a permission dialog) and the window
    mix-up of the same evening cannot happen to a file append.
    """

    def ended_ride_watch(self):
        thread = StubThread()
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        b.advance(1000).stop()
        watch = self.run_stream(b, finalize=False, thread=thread)
        trip = watch.ended_trips[0]
        watch.push_line = None          # the real path, not the stub
        watch.replay = False
        watch._tmux = FakeTmux([])
        return watch, trip

    def events(self, watch, trip):
        with open(watch._events_path(trip.thread["tmux"])) as f:
            return f.read().splitlines()

    def test_a_push_is_one_numbered_line_in_the_events_file(self):
        watch, trip = self.ended_ride_watch()
        watch._thread_push(trip, "leg 0 -> 1")
        watch._thread_push(trip, "trip ended — wrap-up now")
        lines = self.events(watch, trip)
        self.assertEqual(len(lines), 2, lines)
        self.assertTrue(lines[0].startswith(
            "#1 [ride-watch] leg 0 -> 1 — digest: "), lines[0])
        self.assertTrue(lines[1].startswith(
            "#2 [ride-watch] trip ended — wrap-up now — digest: "), lines[1])
        self.assertEqual(trip.thread["events"],
                         watch._events_path(trip.thread["tmux"]))

    def test_numbering_continues_after_a_restart(self):
        """The re-arm is `tail -n +M`: a restarted daemon that started again
        at #1 would replay three lines into the thread."""
        watch, trip = self.ended_ride_watch()
        with open(watch._events_path(trip.thread["tmux"]), "w") as f:
            f.write("#1 a\n#2 b\n#3 c\n")
        watch._thread_push(trip, "leg 1 -> 2")
        self.assertTrue(self.events(watch, trip)[-1].startswith("#4 "))

    def test_nothing_is_ever_typed(self):
        watch, trip = self.ended_ride_watch()
        watch._thread_push(trip, "leg 0 -> 1")
        self.assertEqual([a for a in watch._tmux.calls
                          if a[0] == "send-keys"], [])
        self.assertEqual(watch._thread_pushes_undelivered, 0)

    def test_a_blocked_pane_pages_the_rider_once(self):
        """The dialog is sitting in their Claude app waiting for a tap, and
        only they can clear it. A second buzz about the same pane says
        nothing new."""
        watch, trip = self.ended_ride_watch()
        watch._tmux = ScriptedTmux([BLOCKED_PANE])
        watch._tmux_check_blocking("ride-1040")
        watch._tmux_check_blocking("ride-1040")
        pages = [p for p in watch.push_log if p["kind"] == "thread-blocked"]
        self.assertEqual(len(pages), 1, watch.push_log)
        self.assertIn("permission prompt", pages[0]["body"])

    def test_a_ready_or_busy_pane_pages_nobody(self):
        watch, trip = self.ended_ride_watch()
        for screen in (READY_PANE, BUSY_PANE, ""):
            watch._tmux = ScriptedTmux([screen])
            watch._tmux_check_blocking("ride-1040")
        self.assertEqual([p for p in watch.push_log
                          if p["kind"] == "thread-blocked"], [])

    def test_the_pane_state_reader_names_the_three_cases(self):
        watch = quiet_watch(self.tmp)
        for screen, expected in ((READY_PANE, "ready"), (BUSY_PANE, "busy"),
                                 (BLOCKED_PANE, "blocked"),
                                 ("", "unknown")):
            watch._tmux = ScriptedTmux([screen])
            self.assertEqual(watch._pane_state("ride-1040"), expected)

    def test_the_kickoff_prompt_starts_and_restarts_the_waiter(self):
        """2026-10-10: a one-shot background waiter, not a Monitor (which
        expired every 30 min and cost a wake-up and a re-arm each time)."""
        p = ride_watch.thread_kickoff_prompt(
            "ride-1646", "ride 09-21 16:46", "/x/ride-1646.events.log",
            "/x/sess.digest.md", "sess")
        w = ride_watch.RIDE_WAIT
        self.assertTrue(w.endswith("ride-watch/ride-wait.sh"))
        self.assertIn("%s /x/ride-1646.events.log 1" % w, p)
        self.assertIn("%s /x/ride-1646.events.log M" % w, p)
        self.assertIn("run_in_background", p)
        self.assertIn("Never use the Monitor tool", p)
        self.assertIn("/x/sess.digest.md", p)

    def test_the_waiter_is_allowed_and_monitor_is_not(self):
        with open(os.path.join(os.path.dirname(ride_watch.RIDE_WAIT),
                               "ride-thread-settings.json")) as f:
            allow = json.load(f)["permissions"]["allow"]
        self.assertIn("Bash(%s:*)" % ride_watch.RIDE_WAIT, allow)
        self.assertNotIn("Monitor", allow)


class TestDaemonProvenance(RuleTestCase):
    """8/28: a five-day-stale daemon, and nothing it wrote said so.

    It produced five false stalled-progress findings, missed the arrival event
    (SET_ARRIVED handling did not exist in the loaded code), and nearly
    overwrote a report. The ride thread was reading source on disk that the
    process in memory had never loaded.
    """

    def moved_head(self, head="deadbee", behind="7"):
        """Pretend the tree moved on after this process started."""
        calls = []
        original = ride_watch._git_out

        def spy(args, **kw):
            calls.append(args)
            return behind if args[0] == "rev-list" else head

        ride_watch._git_out = spy
        self.addCleanup(setattr, ride_watch, "_git_out", original)
        return calls

    def test_a_head_that_moves_does_not_change_the_reported_running_sha(self):
        """The correctness pin, and the regression a naive implementation
        passes by accident.

        `git rev-parse HEAD` read at digest-write time reports the tree as it
        is NOW, so a five-day-stale daemon would stamp today's SHA and
        confidently claim to be current — the mismatch this exists to expose
        becomes invisible, and the header positively asserts something false.
        """
        stamped = ride_watch.DAEMON_GIT_SHA
        self.moved_head()
        lines = quiet_watch(self.tmp)._daemon_lines()
        self.assertEqual(ride_watch.DAEMON_GIT_SHA, stamped)
        self.assertIn(stamped, lines[0])
        self.assertNotIn("deadbee", lines[0])

    def drifted_source(self, *names):
        """Pretend the daemon's own files changed under the running process."""
        original = ride_watch.DAEMON_SOURCE_DIGESTS
        changed = dict(original)
        for rel in (names or ride_watch.DAEMON_SOURCE_FILES):
            changed[rel] = "0" * 40
        ride_watch.DAEMON_SOURCE_DIGESTS = changed
        self.addCleanup(setattr, ride_watch, "DAEMON_SOURCE_DIGESTS", original)

    def test_a_head_that_moves_without_touching_ride_watch_is_not_stale(self):
        """12.5. The banner used to key on HEAD, so every commit anywhere in
        this repo cried wolf: on 2026-09-08 the daemon was 12 commits "behind"
        with an empty diff over ride-watch/, and two rides opened by telling
        the rider their watcher might be reporting code that no longer exists.
        """
        calls = self.moved_head()
        lines = quiet_watch(self.tmp)._daemon_lines()
        self.assertFalse([ln for ln in lines if "STALE" in ln], lines)
        moved = [ln for ln in lines[1:] if "Tree now" in ln]
        self.assertEqual(len(moved), 1, lines)
        self.assertIn("deadbee", moved[0])
        self.assertIn("7 commit(s) back", moved[0])
        # The fact, without the claim about the findings.
        self.assertIn("the tree moved, this daemon did not", moved[0])
        self.assertNotIn("no longer exists", moved[0])
        # Read-only git only: no `status`, which can take the index lock other
        # agents in this shared worktree are using.
        self.assertTrue(all(a[0] in ("rev-parse", "rev-list") for a in calls),
                        calls)

    def test_the_daemons_own_source_moving_is_what_raises_stale(self):
        """The 8/28 case, which must keep firing: that daemon's own source HAD
        changed — five days of it — which is exactly what this now asks."""
        self.moved_head()
        self.drifted_source("ride-watch/ride_watch.py")
        lines = quiet_watch(self.tmp)._daemon_lines()
        stale = [ln for ln in lines[1:] if "STALE" in ln]
        self.assertEqual(len(stale), 1, lines)
        self.assertIn("ride_watch.py", stale[0])
        self.assertIn("no longer exists", stale[0])
        self.assertIn("systemctl --user restart ride-watch", stale[0])

    def test_a_sysprompt_edit_is_a_drift_too(self):
        """The pane's behaviour comes from files this process read at start,
        not from ride_watch.py alone: an edited sysprompt or settings file is
        running-code drift by exactly the same argument."""
        self.drifted_source("ride-watch/ride-thread-sysprompt.md")
        lines = quiet_watch(self.tmp)._daemon_lines()
        stale = [ln for ln in lines[1:] if "STALE" in ln]
        self.assertEqual(len(stale), 1, lines)
        self.assertIn("ride-thread-sysprompt.md", stale[0])

    def test_the_drift_check_shells_out_to_nothing(self):
        """Deliberately not `git rev-parse HEAD:<path>`: the process loaded the
        working tree, and this has to answer while another agent holds the
        index lock."""
        watch = quiet_watch(self.tmp)
        with NoProcesses():
            self.assertEqual(watch._daemon_source_drift(), [])

    def test_an_uncommitted_edit_is_a_drift_even_with_a_still_head(self):
        """A commit is not the event. The 8/28 daemon's source changed on
        disk; whether anyone had committed it is beside the point."""
        original = ride_watch._git_out
        ride_watch._git_out = lambda args, **kw: (
            ride_watch.DAEMON_GIT_SHA.split("-", 1)[0])
        self.addCleanup(setattr, ride_watch, "_git_out", original)
        self.drifted_source("ride-watch/ride_watch.py")
        lines = quiet_watch(self.tmp)._daemon_lines()
        self.assertTrue([ln for ln in lines if "STALE" in ln], lines)

    def test_a_head_that_has_not_moved_raises_nothing(self):
        original = ride_watch._git_out
        ride_watch._git_out = lambda args, **kw: (
            ride_watch.DAEMON_GIT_SHA.split("-", 1)[0])
        self.addCleanup(setattr, ride_watch, "_git_out", original)
        watch = quiet_watch(self.tmp)
        self.assertFalse([ln for ln in watch._daemon_lines() if "STALE" in ln])

    def test_a_missing_head_never_claims_staleness(self):
        """git unavailable at write time is not evidence of anything."""
        original = ride_watch._git_out
        ride_watch._git_out = lambda args, **kw: None
        self.addCleanup(setattr, ride_watch, "_git_out", original)
        lines = quiet_watch(self.tmp)._daemon_lines()
        self.assertFalse([ln for ln in lines if "STALE" in ln], lines)
        self.assertIn(ride_watch.DAEMON_GIT_SHA, lines[0])

    def test_the_head_check_is_not_run_per_write(self):
        """Shelling out to git on every status write is both needless work on
        a hot path and the bug above waiting to happen."""
        calls = self.moved_head()
        watch = quiet_watch(self.tmp)
        for _ in range(50):
            watch._daemon_lines()
        self.assertEqual(len(calls), 2)   # one rev-parse, one rev-list

    def test_git_being_unavailable_stamps_unknown_and_never_raises(self):
        """The daemon must not die, or go quiet, because it could not
        introspect itself."""
        original = ride_watch.subprocess.run

        def boom(*a, **kw):
            raise OSError("no git here")

        ride_watch.subprocess.run = boom
        try:
            self.assertEqual(ride_watch._resolve_daemon_sha(), "unknown")
            self.assertIsNone(ride_watch._git_out(["rev-parse", "HEAD"]))
        finally:
            ride_watch.subprocess.run = original

    def test_the_status_file_names_the_running_daemon(self):
        watch = quiet_watch(self.tmp)
        watch.write_status(force=True)
        status = read_text(os.path.join(self.tmp, "current-ride.md"))
        self.assertIn("Daemon: ride_watch.py @ %s"
                      % ride_watch.DAEMON_GIT_SHA, status)
        self.assertIn("started", status)

    def test_the_digest_names_the_running_daemon(self):
        """The ride thread reads the digest before every reply; this is where
        it can see that the source it is about to read is not what is running."""
        thread = StubThread()
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        self.run_stream(b, finalize=False, thread=thread)
        self.assertIn("Daemon: ride_watch.py @ %s" % ride_watch.DAEMON_GIT_SHA,
                      thread.pushes[-1]["digest"])

    def test_a_riders_own_status_file_carries_the_header_too(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        watch = self.run_stream(b, finalize=False)
        watch.write_status(force=True)
        own = read_text(os.path.join(self.tmp, "%s.current-ride.md" % SESSION))
        self.assertIn("Daemon: ride_watch.py @", own)
        self.assertIn("## Active trip", own)


# --- the ride console lifecycle ---------------------------------------------
# 6.13 and 2.6 are one state machine, and before this the daemon only had half
# of it: _kill_previous_threads ran from the SPAWN path and nowhere else, so a
# finished ride's pane waited for the NEXT ride to be killed, and a pane spared
# there because its wrap-up was outstanding was never revisited at all.

class TestRideConsoleWrapsUpOnComplete(RuleTestCase):
    """2026-09-01, rider in-ride at 11:00:15: "Ok makes sure all ride consoles
    wrap up upon complete." At 11:15 `tmux ls` still showed ride-1029, whose
    trip ended 10:48:47 and whose wrap-up landed 10:51:22 — 26 minutes.
    """

    def ended_ride(self, findings=True):
        thread = StubThread()
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        if findings:
            # stop-count-collapse: gives the ride something to write up, so a
            # report request is written and a deadline armed.
            b.advance(1000).progress(stops=1, prog=21.0)
        b.advance(1000).stop()
        watch = self.run_stream(b, finalize=False, thread=thread)
        return watch, thread

    def land_report(self, watch):
        with open(watch.report_deadlines[0]["reportPath"], "w") as f:
            f.write("# ride report\n")

    def test_a_pane_is_retired_once_its_wrap_up_lands(self):
        """The 6.13 case exactly: report in, console still running."""
        watch, thread = self.ended_ride()
        pane = thread.spawns[0][0]
        self.land_report(watch)
        watch.check_timers()
        watch.clock_ms += ride_watch.REPORT_QUIET_MS + 1000
        watch.check_timers()
        self.assertEqual(thread.kills, [], "reaped before the grace period")
        watch.clock_ms += ride_watch.THREAD_REAP_GRACE_MS + 1000
        watch.check_timers()
        self.assertEqual(thread.kills, [pane])

    def test_a_pane_whose_deadline_expired_is_retired_too(self):
        watch, thread = self.ended_ride()
        pane = thread.spawns[0][0]
        watch.clock_ms += ride_watch.REPORT_DEADLINE_MS + 1000
        watch.check_timers()
        watch.clock_ms += ride_watch.THREAD_REAP_GRACE_MS + 1000
        watch.check_timers()
        self.assertEqual(thread.kills, [pane])

    def test_a_ride_with_nothing_to_write_up_retires_its_pane(self):
        """No findings means no request and no deadline, so nothing was ever
        holding this pane open. It used to live until the next ride anyway."""
        watch, thread = self.ended_ride(findings=False)
        pane = thread.spawns[0][0]
        self.assertEqual(watch.report_deadlines, [])
        watch.clock_ms += ride_watch.THREAD_REAP_GRACE_MS + 1000
        watch.check_timers()
        self.assertEqual(thread.kills, [pane])

    def test_a_live_ride_keeps_its_console(self):
        """The reap must never take the console of a ride still in progress."""
        thread = StubThread()
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        watch = self.run_stream(b, finalize=False, thread=thread)
        watch.clock_ms += ride_watch.THREAD_REAP_GRACE_MS + 1000
        watch.check_timers()
        self.assertEqual(thread.kills, [])

    def test_a_spared_pane_is_swept_a_second_time(self):
        """The hole 6.13 names. ride-1029 was spared at ride-1048's spawn
        because its wrap-up was outstanding, and nothing ever looked at it
        again — `spared` had no follow-up of any kind."""
        watch, thread = self.ended_ride()
        pane = thread.spawns[0][0]
        fake = FakeTmux([pane, "ride-9999"])
        watch._tmux = fake
        # The next ride starts and spares it, as it should.
        watch._kill_previous_threads(keep="ride-9999")
        self.assertEqual(fake.killed(), [])
        # ...and then the wrap-up lands, and the second sweep closes it.
        self.land_report(watch)
        watch.check_timers()
        watch.clock_ms += ride_watch.REPORT_QUIET_MS + 1000
        watch.check_timers()
        watch.clock_ms += ride_watch.THREAD_REAP_GRACE_MS + 1000
        watch.check_timers()
        self.assertEqual(thread.kills, [pane])

    def test_the_daemon_never_pages_about_a_report_it_prevented(self):
        """2.6. On 8/31 15:52 the daemon asked ride-1535 for the wrap-up and
        killed it 17 s later; _check_report_deadlines then paged the rider
        about the missing report — one of two ride interrupts, spent on the
        daemon's own bug, while he was on the next bus."""
        watch, thread = self.ended_ride()
        pane = thread.spawns[0][0]
        watch._retire_thread(pane, "simulating the 8/31 15:52 kill")
        watch.clock_ms += ride_watch.REPORT_DEADLINE_MS + 1000
        watch.check_timers()
        self.assertEqual([p for p in watch.push_log if p["kind"] == "fallback"],
                         [])
        self.assertEqual(watch.report_deadlines, [])

    def test_a_thread_that_simply_never_writes_is_still_paged_about(self):
        """The suppression above must not swallow the 8/28 case it was built
        for: a healthy pane that sat at a permission prompt for three hours."""
        watch, thread = self.ended_ride()
        watch.clock_ms += ride_watch.REPORT_DEADLINE_MS + 1000
        watch.check_timers()
        self.assertEqual(
            len([p for p in watch.push_log if p["kind"] == "fallback"]), 1)

    def test_an_orphaned_wrap_up_is_handed_to_the_thread_that_is_alive(self):
        """2.6's preferred fix (a): same session, same rider, and the new
        thread is running anyway."""
        watch, thread = self.ended_ride()
        pane = thread.spawns[0][0]
        watch._retire_thread(pane, "pane gone")
        # The next ride starts, on the same session id, as on 8/31.
        b2 = StreamBuilder(t=watch.clock_ms + 120000)
        b2.t = watch.clock_ms + 120000
        b2.start().advance(1000).progress(stops=6, prog=5.0)
        for ev in b2.events:
            watch.process(ev)
        watch.check_timers()
        entry = watch.report_deadlines[0]
        self.assertTrue(entry.get("reassigned"))
        self.assertEqual(entry["tmux"], thread.spawns[1][0])
        self.assertTrue(any("you also owe the previous ride's wrap-up"
                            in line for line in thread.lines()),
                        thread.lines())

    def test_a_pending_reap_survives_a_restart(self):
        """"Restart the daemon on commit" happens mid-evening; a console two
        minutes from closing must not be left for the next ride to kill."""
        watch, thread = self.ended_ride(findings=False)
        pane = thread.spawns[0][0]
        self.assertEqual([r["tmux"] for r in watch.thread_reaps], [pane])
        with open(os.path.join(self.tmp, "state.json")) as f:
            self.assertIn(pane, json.dumps(json.load(f)["threadReaps"]))
        after = quiet_watch(self.tmp)
        self.assertEqual([r["tmux"] for r in after.thread_reaps], [pane])


class TestTwoRidesInOneMinute(RuleTestCase):
    """4.17, and the row had the mechanism wrong.

    The claim was that the 18:52 session never got a report-request written.
    It did — `daemon.log` 19:07:48, "report request written:
    report-request-mthw7svy-s4msqc-1852.json", by the ordinary timeout path,
    and again at 20:51:56 for the second id. What went missing was the
    *wrap-up*, and the reason is the pane name.

    The name is the clock minute. Two adoptions 41 s apart both resolved to
    `ride-1852`; the second `tmux new-session` failed ("duplicate session:
    ride-1852", 18:53:01) and set `_thread_status["ride-1852"] = False`, which
    is keyed by pane and therefore condemned the FIRST ride's live, ready pane
    too. `_thread_missing` was then true for both trips, so each trip end sent
    the "report pending" fallback page instead of asking the console — sitting
    there, ready since 18:52:21 — to write anything.
    """

    def two_rides_one_minute(self):
        thread = TmuxLikeStubThread()
        watch = quiet_watch(self.tmp, spawn_thread=thread.spawn,
                            push_line=thread.push, kill_thread=thread.kill)
        thread.watch = watch
        a = StreamBuilder(session="sess-a", device="phone-1")
        a.start().advance(1000).progress(stops=6, prog=20.0)
        # Something for each ride to write up, so a report request is written
        # and the wrap-up is asked for rather than skipped.
        a.advance(1000).progress(stops=1, prog=21.0)
        for ev in a.events:
            watch.process(ev)
        b = StreamBuilder(session="sess-b", device="phone-1")
        b.t = a.t + 41000            # the 8/31 gap, to the second
        b.start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        for ev in b.events:
            watch.process(ev)
        return watch, thread

    def test_the_second_ride_gets_a_pane_of_its_own(self):
        watch, thread = self.two_rides_one_minute()
        names = [name for name, _ in thread.spawns]
        self.assertEqual(len(names), 2)
        self.assertEqual(len(set(names)), 2, names)
        self.assertTrue(names[1].startswith(names[0]), names)

    def test_the_second_spawn_does_not_condemn_the_first_rides_console(self):
        watch, thread = self.two_rides_one_minute()
        first = watch.trips["sess-a"]
        self.assertFalse(watch._thread_missing(first))

    def test_a_silent_stream_asks_the_console_for_a_wrap_up(self):
        """Both 8/31 rides ended by timeout and both fell back to a page. With
        one pane per ride the timeout end reaches the console instead."""
        watch, thread = self.two_rides_one_minute()
        watch.clock_ms += ride_watch.SESSION_TIMEOUT_MS + 60000
        watch.check_timers()
        self.assertEqual(sorted(t.end_reason for t in watch.ended_trips),
                         ["timeout", "timeout"])
        self.assertEqual([p for p in watch.push_log if p["kind"] == "fallback"],
                         [])
        asked = [p["name"] for p in thread.pushes if "wrap-up now" in p["line"]]
        self.assertEqual(sorted(asked),
                         sorted(name for name, _ in thread.spawns))


class TestVehicleMatchNever(RuleTestCase):
    """4.8. The app behaved correctly and that is precisely why nothing said
    anything: it never claimed a match it did not have."""

    def ride(self, polls, confidence="none", vehicle=None):
        b = StreamBuilder().start().advance(1000)
        b.progress(leg=1, prog=10.0, stops=6)
        for _ in range(polls):
            b.advance(1000).vehicle_match(
                vehicle=vehicle, confidence=confidence, distance=None,
                consecutive=0)
        b.advance(1000).stop()
        return self.run_stream(b, finalize=False)

    def test_an_empty_transit_leg_is_reported(self):
        watch = self.ride(ride_watch.VEHICLE_MATCH_NEVER_MIN_POLLS + 5)
        found = self.find(watch, "vehicle-match-never")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")
        self.assertEqual(found[0]["context"]["legIndex"], 1)

    def test_a_leg_that_matched_is_not_reported(self):
        watch = self.ride(ride_watch.VEHICLE_MATCH_NEVER_MIN_POLLS + 5,
                          confidence="confirmed", vehicle="1:900")
        self.assertEqual(self.find(watch, "vehicle-match-never"), [])

    def test_a_handful_of_polls_is_not_a_verdict(self):
        watch = self.ride(ride_watch.VEHICLE_MATCH_NEVER_MIN_POLLS - 1)
        self.assertEqual(self.find(watch, "vehicle-match-never"), [])

    def test_it_never_pages(self):
        watch = self.ride(ride_watch.VEHICLE_MATCH_NEVER_MIN_POLLS + 5)
        self.assertEqual([p for p in watch.push_log if p["kind"] == "page"], [])


# --- recorded slices ---------------------------------------------------------
# The rides these rules were written from, replayed out of the raw telemetry
# rather than restated as a fixture. Skipped when the log is not on the box.

REAL_LOG_0901 = real_log("debug-2026-09-01.jsonl")
REAL_LOG_0831 = real_log("debug-2026-08-31.jsonl")


def log_slice(path, start_ms, end_ms, types):
    """Records of the given types inside a window, in file order."""
    out = []
    for line in open(path):
        if '"type":' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if obj.get("type") not in types:
            continue
        t = obj.get("t") or 0
        if start_ms <= t <= end_ms:
            out.append(obj)
    return out


class TestVehicleMatchNeverOnTheRecordedRide(unittest.TestCase):
    """2026-09-01 ride 2, 10:29:35-10:48:47, session mtin0l9c-yieexg.

    699 UPDATE_VEHICLE_MATCH records across the Orange Line leg, every one of
    them `confidence: "none"`, `vehicleId: null`, `distanceMeters: null`. Ride
    3 on the same session an hour later is the control: it matched, and must
    stay quiet.
    """

    RIDE2 = (1788276570000, 1788277740000)
    RIDE3 = (1788277730000, 1788279320000)
    TYPES = {"START_GO_MODE", "STOP_GO_MODE", "UPDATE_PROGRESS",
             "UPDATE_VEHICLE_MATCH", "TRANSITION_LEG", "SET_RIDING",
             "SET_ARRIVED"}

    def replay_window(self, window):
        tmp = tempfile.mkdtemp(prefix="ride-watch-slice-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch = quiet_watch(tmp)
        for obj in log_slice(REAL_LOG_0901, window[0], window[1], self.TYPES):
            watch.process(obj)
        watch.finalize_replay()
        return watch

    @unittest.skipUnless(os.path.exists(REAL_LOG_0901),
                         "%s not present" % REAL_LOG_0901)
    def test_ride_2_reports_the_empty_orange_line_leg(self):
        watch = self.replay_window(self.RIDE2)
        found = [f for f in watch.all_findings
                 if f["rule"] == "vehicle-match-never"]
        self.assertEqual(len(found), 1, [f["rule"] for f in watch.all_findings])
        ctx = found[0]["context"]
        self.assertEqual(ctx["legIndex"], 1)
        self.assertGreater(ctx["polls"], 600)
        self.assertIn("Orange Line", found[0]["summary"])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0901),
                         "%s not present" % REAL_LOG_0901)
    def test_ride_3_matched_a_bus_and_says_nothing(self):
        watch = self.replay_window(self.RIDE3)
        self.assertEqual([f for f in watch.all_findings
                          if f["rule"] == "vehicle-match-never"], [])


REAL_LOG_0909 = real_log("debug-2026-09-09.jsonl")


class TestRide0909(unittest.TestCase):
    """The 2026-09-09 rides, replayed: 13.4 and 13.8 against real telemetry.

    Session `mtu45mqw-co4i61`, two Orange Line trips. Ride 1 advanced onto the
    bus leg at 08:24:55 with the bike leg at 71.88 % and SET_RIDING 2m36s
    away; ride 2 is the control, 100 % and 2 s. At 09:41:35 the app gave up on
    a destination its own snapshots were reaching, and at 09:35:12 a 45-tick
    frozen projection released in one tick.
    """

    SESSION = "mtu45mqw-co4i61"
    RIDE1_BOARDING = (1788959854000, 1788960600000)   # 08:17:34-08:30:00
    RIDE2_BOARDING = (1788962718000, 1788963360000)   # 09:05:18-09:16:00
    GAVE_UP = (1788964440000, 1788964920000)          # 09:34:00-09:42:00
    FROZEN = (1788964440000, 1788964560000)           # 09:34:00-09:36:00

    BOARDING_TYPES = {"START_GO_MODE", "STOP_GO_MODE", "UPDATE_PROGRESS",
                      "TRANSITION_LEG", "SET_RIDING", "SET_ARRIVED"}
    GAVE_UP_TYPES = {"START_GO_MODE", "STOP_GO_MODE", "REROUTE_SNAPSHOT",
                     "ADD_NOTIFICATION", "UPDATE_PROGRESS"}
    FROZEN_TYPES = {"START_GO_MODE", "STOP_GO_MODE", "UPDATE_POSITION",
                    "UPDATE_PROGRESS"}

    def replay_window(self, window, types):
        tmp = tempfile.mkdtemp(prefix="ride-watch-0909-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch = quiet_watch(tmp)
        for obj in log_slice(REAL_LOG_0909, window[0], window[1], types):
            watch.process(obj)
        watch.finalize_replay()
        return watch

    def hits(self, watch, rule):
        return [f for f in watch.all_findings if f["rule"] == rule]

    @unittest.skipUnless(os.path.exists(REAL_LOG_0909),
                         "%s not present" % REAL_LOG_0909)
    def test_ride_1_reports_the_early_transition(self):
        watch = self.replay_window(self.RIDE1_BOARDING, self.BOARDING_TYPES)
        found = self.hits(watch, "early-leg-transition")
        self.assertEqual(len(found), 1,
                         [f["rule"] for f in watch.all_findings])
        self.assertEqual(found[0]["time"], "08:24:55")
        ctx = found[0]["context"]
        self.assertEqual(ctx["legIndex"], 1)
        self.assertAlmostEqual(ctx["priorLegProgressPct"], 71.88, places=2)

    @unittest.skipUnless(os.path.exists(REAL_LOG_0909),
                         "%s not present" % REAL_LOG_0909)
    def test_ride_2_boards_cleanly_and_says_nothing(self):
        """09:14:39, leg 0 at 100 %, SET_RIDING at 09:14:41."""
        watch = self.replay_window(self.RIDE2_BOARDING, self.BOARDING_TYPES)
        self.assertEqual(self.hits(watch, "early-leg-transition"), [])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0909),
                         "%s not present" % REAL_LOG_0909)
    def test_the_give_up_at_09_41_35_is_contradicted_by_the_snapshots(self):
        watch = self.replay_window(self.GAVE_UP, self.GAVE_UP_TYPES)
        found = self.hits(watch, "unreachable-but-routable")
        self.assertEqual(len(found), 1,
                         [f["rule"] for f in watch.all_findings])
        self.assertEqual(found[0]["time"], "09:41:35")
        self.assertEqual(found[0]["severity"], "page")
        ctx = found[0]["context"]
        # 09:38:43 and 09:40:13, both ending 0.5 m from the address.
        self.assertEqual(ctx["snapshotsInWindow"], 2)
        self.assertEqual(ctx["snapshotsArriving"], 2)
        self.assertLess(ctx["bestGapM"], 1.0)

    @unittest.skipUnless(os.path.exists(REAL_LOG_0909),
                         "%s not present" % REAL_LOG_0909)
    def test_the_snapshots_are_not_counted_as_replans(self):
        """Eleven captures in this window on a 90 s cadence, and the app's own
        give-up notification. The daemon's convergence rule must stay out of
        it — it is the second line, and the app spoke first."""
        watch = self.replay_window(self.GAVE_UP, self.GAVE_UP_TYPES)
        self.assertEqual(self.hits(watch, "replan-not-converging"), [])
        self.assertEqual(len(self.hits(watch, "destination-unreachable")), 1)

    @unittest.skipUnless(os.path.exists(REAL_LOG_0909),
                         "%s not present" % REAL_LOG_0909)
    def test_the_09_35_12_release_reports_the_span_it_released(self):
        """45 ticks pinned at 0 % from the 09:34:27 swap, then one tick of
        +8.36 points on a 3 m step. The release is what used to be reported."""
        watch = self.replay_window(self.FROZEN, self.FROZEN_TYPES)
        found = self.hits(watch, "progress-without-motion")
        self.assertEqual(len(found), 1,
                         [f["rule"] for f in watch.all_findings])
        self.assertEqual(found[0]["time"], "09:35:12")
        self.assertLess(found[0]["context"]["movedMeters"], 5.0)
        span = found[0]["context"]["frozenSpan"]
        self.assertEqual(span["atPct"], 0)
        self.assertEqual(span["ticks"], 45)
        self.assertEqual(span["seconds"], 44)   # 09:34:27.x -> 09:35:12.y
        # 74 m of GPS travel while the bar said the rider had not started.
        self.assertAlmostEqual(span["meters"], 74.2, delta=2.0)


class TestResumedTrip(RuleTestCase):
    """4.18. A ride that begins without a START_GO_MODE has no fixture, and
    build-fixture.js rejects the session outright."""

    def test_an_app_remount_after_the_last_ride_is_a_warning(self):
        thread = StubThread()
        watch = quiet_watch(self.tmp, spawn_thread=thread.spawn,
                            push_line=thread.push, kill_thread=thread.kill)
        first = StreamBuilder(session="sess-1", device="phone-1")
        first.start().advance(1000).progress(stops=6, prog=20.0)
        first.advance(1000).stop()
        for ev in first.events:
            watch.process(ev)
        # A new id on the same phone, far enough out that it is not a
        # continuation of anything still running.
        again = StreamBuilder(session="sess-2", device="phone-1")
        again.t = first.t + ride_watch.CONTINUATION_GAP_MS + 60000
        again.progress(leg=1, prog=42.0, stops=3)
        for ev in again.events:
            watch.process(ev)
        found = [f for f in watch.all_findings if f["rule"] == "resumed-trip"]
        self.assertEqual(len(found), 1, [f["rule"] for f in watch.all_findings])
        self.assertEqual(found[0]["severity"], "warn")
        self.assertEqual(found[0]["context"]["cause"], "app-remount")
        self.assertEqual(found[0]["context"]["priorSessions"], ["sess-1"])
        self.assertFalse(found[0]["context"]["replayable"])

    def test_a_daemon_that_started_mid_ride_is_only_a_note(self):
        b = StreamBuilder(device="phone-1").progress(leg=1, prog=42.0, stops=3)
        watch = self.run_stream(b, finalize=False)
        found = self.find(watch, "resumed-trip")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["severity"], "info")
        self.assertEqual(found[0]["context"]["cause"],
                         "daemon-started-mid-ride")

    def test_a_remount_onto_a_live_ride_is_still_one_ride(self):
        """Not this rule's job: _continuation_of already merges those, which
        is what keeps the page budget and the findings ledger single."""
        b = StreamBuilder(device="phone-1").start().advance(1000)
        b.progress(leg=1, prog=20.0, stops=6)
        b.advance(41000)
        b.session = "sess-remount"
        b.progress(leg=1, prog=20.5, stops=6)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "resumed-trip"), [])
        self.assertEqual(len(self.find(watch, "session-churn")), 1)
        self.assertIs(watch.trips["sess-remount"], watch.trips[SESSION])


class TestStartRecoveredFromTheStream(RuleTestCase):
    """16.7. 2026-09-15 ride 1: the start was on disk and the daemon said no.

    The live daemon acted on none of records 69-329 of
    debug-2026-09-15.jsonl — four START_GO_MODE and two STOP_GO_MODE between
    09:24:31 and 09:26:31 — then adopted off the UPDATE_PROGRESS at record 330
    (09:26:31.238) and filed `resumed-trip` "no START_GO_MODE ... cannot be
    replayed" 18 ms after a START_GO_MODE that was three lines above it in the
    same POST batch (records 324-331 all carry recv 09:26:33.285). Replaying
    the same file opens and closes all four trips.

    Whatever the follower did with those lines, the bytes were on disk the
    whole time. These pin the daemon reading them back rather than asserting
    from what it happened to be handed.
    """

    def stream(self, watch, builder):
        """Write the builder's events to the file the daemon reads back."""
        with open(watch.stream_path, "w") as f:
            for ev in builder.events:
                f.write(json.dumps(ev) + "\n")

    def missed_ride(self, drop_before=None, thread=None):
        """The 09-15 shape: every record is in the file, the daemon saw the
        tail only. `drop_before` is the index the follower "woke up" at."""
        watch = quiet_watch(
            self.tmp,
            spawn_thread=thread.spawn if thread else None,
            push_line=thread.push if thread else None,
            kill_thread=thread.kill if thread else None)
        b = StreamBuilder(device="phone-1")
        b.start()                                   # 09:24:31
        b.advance(13000).stop()                     # 09:24:44
        b.advance(8000).start()                     # 09:24:52
        b.advance(21000).stop()                     # 09:25:13
        b.advance(76000).start()                    # 09:26:29
        b.advance(1640).start()                     # 09:26:31.220
        b.advance(18).progress(leg=0, prog=0.0, stops=6)   # 09:26:31.238
        self.stream(watch, b)
        for ev in b.events[drop_before if drop_before is not None else 0:]:
            watch.process(ev)
        return watch, b

    def test_the_start_is_recovered_instead_of_adopting(self):
        watch, _ = self.missed_ride(drop_before=-1)
        trip = watch.trips[SESSION]
        self.assertFalse(trip.adopted)
        self.assertEqual(self.find(watch, "resumed-trip"), [])
        self.assertEqual(len(self.find(watch, "missed-start")), 1)

    def test_the_window_begins_at_the_start_the_rider_pressed(self):
        """Not at the first tick the daemon happened to see."""
        watch, b = self.missed_ride(drop_before=-1)
        starts = [ev["t"] for ev in b.events
                  if ev.get("type") == "START_GO_MODE"]
        # The run that was live at the adopt is the last two starts; the two
        # before them were closed by their own STOP_GO_MODE.
        self.assertEqual(watch.trips[SESSION].start_ms, starts[2])
        self.assertNotEqual(watch.trips[SESSION].start_ms, starts[0])

    def test_the_later_start_lands_as_the_itinerary_swap_it_was(self):
        watch, _ = self.missed_ride(drop_before=-1)
        self.assertEqual(watch.trips[SESSION].swap_seq, 1)

    def test_the_recovered_ride_has_an_itinerary_and_is_replayable(self):
        """The two things 09-15 lost: the thread's kickoff line read
        "itinerary unavailable (summarized payload)" and the finding said the
        ride could not be replayed. Both were wrong."""
        watch, _ = self.missed_ride(drop_before=-1)
        self.assertIsNotNone(watch.trips[SESSION].itinerary)
        found = self.find(watch, "missed-start")[0]
        self.assertTrue(found["context"]["replayable"])
        self.assertEqual(found["severity"], "warn")
        self.assertEqual(len(found["context"]["startsRecovered"]), 2)

    def test_the_finding_names_how_late_the_daemon_was(self):
        watch, b = self.missed_ride(drop_before=-1)
        found = self.find(watch, "missed-start")[0]
        starts = [ev["t"] for ev in b.events
                  if ev.get("type") == "START_GO_MODE"]
        self.assertEqual(found["context"]["startMs"], starts[2])
        self.assertEqual(found["context"]["noticedMs"], b.events[-1]["t"])

    def test_a_stream_with_no_start_still_files_resumed_trip(self):
        """The case the rule was built for — a daemon restarted mid-ride —
        is unchanged, and must stay that way."""
        watch = quiet_watch(self.tmp)
        b = StreamBuilder(device="phone-1").progress(leg=1, prog=42.0, stops=3)
        self.stream(watch, b)
        for ev in b.events:
            watch.process(ev)
        self.assertEqual(self.find(watch, "missed-start"), [])
        found = self.find(watch, "resumed-trip")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["context"]["cause"],
                         "daemon-started-mid-ride")
        self.assertTrue(watch.trips[SESSION].adopted)

    def test_an_unreadable_stream_falls_back_to_adopting(self):
        """No file at all — a replay, a fresh day, a permissions accident.
        The look-back is an improvement on the old answer, never a
        prerequisite for having one."""
        watch = quiet_watch(self.tmp)
        watch.stream_path = os.path.join(self.tmp, "no-such-file.jsonl")
        b = StreamBuilder(device="phone-1").progress(leg=1, prog=42.0, stops=3)
        for ev in b.events:
            watch.process(ev)
        self.assertEqual(len(self.find(watch, "resumed-trip")), 1)

    def test_a_start_outside_the_window_is_not_used(self):
        watch = quiet_watch(self.tmp)
        b = StreamBuilder(device="phone-1").start()
        b.advance(ride_watch.ADOPT_START_LOOKBACK_MS + 60000)
        b.progress(leg=1, prog=42.0, stops=3)
        self.stream(watch, b)
        watch.process(b.events[-1])
        self.assertEqual(len(self.find(watch, "resumed-trip")), 1)
        self.assertEqual(self.find(watch, "missed-start"), [])

    def test_another_sessions_start_is_not_borrowed(self):
        """The phone keeps one session id per app load, so the day's file is
        full of other rides' starts. Only this session's count."""
        watch = quiet_watch(self.tmp)
        other = StreamBuilder(session="someone-else", device="phone-2").start()
        mine = StreamBuilder(device="phone-1")
        mine.t = other.t + 1000
        mine.progress(leg=1, prog=42.0, stops=3)
        with open(watch.stream_path, "w") as f:
            for ev in other.events + mine.events:
                f.write(json.dumps(ev) + "\n")
        watch.process(mine.events[-1])
        self.assertEqual(len(self.find(watch, "resumed-trip")), 1)

    def test_a_completed_ride_is_still_declined(self):
        """The 8/31 decline runs before the look-back and must keep running:
        a finished ride with a start in the file is still a finished ride."""
        watch = quiet_watch(self.tmp)
        b = StreamBuilder(device="phone-1").start().advance(1000)
        b.progress(leg=2, prog=76.4, status="completed")
        self.stream(watch, b)
        watch.process(b.events[-1])
        self.assertEqual(watch.trips, {})

    def test_the_ride_thread_is_told_the_route_not_an_apology(self):
        thread = StubThread()
        watch, _ = self.missed_ride(drop_before=-1, thread=thread)
        kickoff = thread.lines()[0]
        self.assertIn("trip started", kickoff)
        self.assertNotIn("itinerary unavailable", kickoff)
        self.assertNotIn("(adopted)", kickoff)

    def test_the_recovery_is_logged_with_the_stream_it_read(self):
        watch, _ = self.missed_ride(drop_before=-1)
        text = read_text(os.path.join(self.tmp, "daemon.log"))
        self.assertIn("never processed", text)
        self.assertIn(watch.stream_path,
                      self.find(watch, "missed-start")[0]["context"]
                      ["recoveredFrom"])

    # -- 24.1: a ride that is over and written up is not recovered ----------

    def request_for(self, watch, start_ms, end_ms, session=SESSION):
        """The per-ride artifact a finished ride leaves behind. It is the one
        thing that survives a daemon restart, which is why the guard reads
        it — the daemon that has to know is a fresh one."""
        path = os.path.join(
            watch.watch_dir, "report-request-%s-%s.json"
            % (session, time.strftime("%H%M", time.localtime(start_ms / 1000))))
        with open(path, "w") as f:
            json.dump({"session": session, "startMs": start_ms,
                       "endMs": end_ms, "findingsCount": 8,
                       "reportPath": "/vault/2026-09-21-8dz3ar.md"}, f)
        return path

    def test_a_finished_written_up_ride_is_not_reopened(self):
        """2026-09-21 16:43:53 (24.1). The path unit restarted the daemon one
        minute into the 16:05 ride's wrap-up; the fresh process found the
        16:31 START_GO_MODE records still in the stream and opened the
        finished sub-ride off them — "7m36s late", "no GPS fix for 756s",
        two deviated-streaks, a second console, and a "Ride ended — 5
        findings. Report pending" page 25 s before the real report landed.

        The 16:31 start lies inside the window of the request file the
        previous daemon had already written."""
        watch, b = self.missed_ride(drop_before=-1)
        starts = [ev["t"] for ev in b.events
                  if ev.get("type") == "START_GO_MODE"]
        restarted = quiet_watch(self.tmp)
        restarted.stream_path = watch.stream_path
        self.request_for(restarted, starts[0] - 60000, b.events[-1]["t"] + 1000)
        restarted.process(b.events[-1])
        self.assertEqual(restarted.trips, {})
        self.assertEqual(restarted.all_findings, [])
        self.assertIn("already ended and written up",
                      read_text(os.path.join(self.tmp, "daemon.log")))

    def test_the_decline_is_logged_once_not_per_event(self):
        watch, b = self.missed_ride(drop_before=-1)
        starts = [ev["t"] for ev in b.events
                  if ev.get("type") == "START_GO_MODE"]
        restarted = quiet_watch(self.tmp)
        restarted.stream_path = watch.stream_path
        self.request_for(restarted, starts[0] - 60000, b.events[-1]["t"] + 1000)
        for _ in range(5):
            restarted.process(b.events[-1])
        text = read_text(os.path.join(self.tmp, "daemon.log"))
        self.assertEqual(text.count("already ended and written up"), 1)

    def test_the_next_ride_on_the_same_session_is_still_recovered(self):
        """The guard must not cost the case it exists beside: on 2026-09-21
        ride 2 began 3m47s after ride 1 ended, on the same session id, and a
        daemon restarted during ride 2 has to recover its start. No grace
        either side of the window is what keeps that working."""
        watch, b = self.missed_ride(drop_before=-1)
        starts = [ev["t"] for ev in b.events
                  if ev.get("type") == "START_GO_MODE"]
        restarted = quiet_watch(self.tmp)
        restarted.stream_path = watch.stream_path
        # An EARLIER ride of the same session, over before this one began.
        self.request_for(restarted, starts[0] - 3600 * 1000, starts[0] - 1000)
        restarted.process(b.events[-1])
        self.assertIn(SESSION, restarted.trips)
        self.assertEqual(len(self.find(restarted, "missed-start")), 1)

    def test_a_clean_ride_is_covered_by_state_json(self):
        """A clean ride writes no request file, so the window comes out of
        `lastTrip` in state.json — which is also what a fresh daemon reads."""
        watch, b = self.missed_ride(drop_before=-1)
        starts = [ev["t"] for ev in b.events
                  if ev.get("type") == "START_GO_MODE"]
        restarted = quiet_watch(self.tmp)
        restarted.stream_path = watch.stream_path
        restarted.last_trip_summary = {
            "session": SESSION, "startMs": starts[0] - 60000,
            "endMs": b.events[-1]["t"] + 1000, "findings": 0}
        restarted.process(b.events[-1])
        self.assertEqual(restarted.trips, {})


class TestGapIsMeasuredFromTheNewestFix(RuleTestCase):
    """19.2. The daemon reported its own blindness as the rider's GPS.

    2026-09-19 14:38:35, session mu8sfyq8-smhisx: `gps-gap` "no GPS fix for
    99s mid-trip". 99 s is exactly 14:38:35 - 14:36:56, the trip START — the
    daemon had skipped 92 s of backlog (16.7's second sighting), so
    `last_pos_ms` still held its seed. The phone was fine: 120
    UPDATE_POSITION records 14:36:56 -> 14:38:54, no inter-fix gap over 30 s,
    accuracy 2.2-2.7 m.

    2026-09-21 16:07:29, session mubq7tfx-8dz3ar: "no GPS fix for 136 s",
    which is 16:07:29 - 16:05:13, the trip start again. The real gap was 80 s
    (16:06:05 -> 16:07:25), and the fixes that prove it were still on the
    Linode: the phone had been offline 15:58:32-16:07:22 and its 175-line
    batch had not reached this host's rsync mirror when the rule ran.

    Two mechanisms, one basis: measure from the newest FIX timestamp the
    stream holds, never from when the daemon happened to look.
    """

    def stream(self, watch, builder):
        with open(watch.stream_path, "w") as f:
            for ev in builder.events:
                f.write(json.dumps(ev) + "\n")

    def late_open(self, fixes=True, silence_ms=0):
        """The 09-19 shape: everything is on disk, the daemon reads the tail.

        `fixes` writes the ride's 1 Hz position stream into the file the
        daemon can read back; `silence_ms` is how long after the last of them
        the daemon finally notices the ride.
        """
        watch = quiet_watch(self.tmp)
        b = StreamBuilder(device="phone-1")
        b.start()
        if fixes:
            for _ in range(118):
                b.advance(1000).position()
        b.advance(silence_ms or 1000).progress(leg=0, prog=1.0, stops=6)
        self.stream(watch, b)
        watch.process(b.events[-1])          # the tail, and nothing else
        return watch, b

    def test_the_trip_opens_from_the_recovered_start(self):
        """The precondition: this is 16.7's path, not an adopt."""
        watch, _ = self.late_open()
        self.assertEqual(len(self.find(watch, "missed-start")), 1)

    def test_the_fix_clock_is_seeded_from_the_stream(self):
        watch, b = self.late_open()
        fixes = [ev["t"] for ev in b.events
                 if ev.get("type") == "UPDATE_POSITION"]
        trip = watch.trips[SESSION]
        self.assertEqual(trip.last_pos_ms, fixes[-1])
        self.assertTrue(trip.last_pos_is_fix)
        self.assertNotEqual(trip.last_pos_ms, trip.start_ms)

    def test_the_99_second_ghost_gap_is_gone(self):
        """The 09-19 finding itself. 118 s of unbroken 1 Hz fixes on disk,
        the daemon 99 s late to the ride, and nothing to report."""
        watch, b = self.late_open(silence_ms=1000)
        watch.clock_ms = b.events[-1]["t"] + 5000
        watch.check_timers()
        self.assertEqual(self.find(watch, "gps-gap"), [], self.rules(watch))

    def test_the_seed_does_not_hide_a_gap_that_is_really_there(self):
        """Seeded, then 90 s of silence: the gap fires, and it is measured
        from the newest fix on disk rather than from the trip start."""
        watch, b = self.late_open(silence_ms=1000)
        fixes = [ev["t"] for ev in b.events
                 if ev.get("type") == "UPDATE_POSITION"]
        # Past the missed-start grace, then past GPS_GAP_MS beyond it.
        now = b.events[-1]["t"] + 2 * ride_watch.GPS_GAP_MS + 30000
        watch.clock_ms = now
        watch.check_timers()
        found = self.find(watch, "gps-gap")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["context"]["lastFixMs"], fixes[-1])
        self.assertIn("no GPS fix for %ds" % ((now - fixes[-1]) // 1000),
                      found[0]["summary"])

    def test_a_late_open_with_no_fixes_on_disk_gets_a_grace_window(self):
        """The 09-21 136 s: the fixes existed and were not on this host yet.
        A daemon that has just filed "I was reading the stream late" does not
        then call the next minute of it a GPS outage."""
        watch, b = self.late_open(fixes=False, silence_ms=136000)
        trip = watch.trips[SESSION]
        self.assertFalse(trip.last_pos_is_fix)
        watch.clock_ms = b.events[-1]["t"] + 1000
        watch.check_timers()
        self.assertEqual(self.find(watch, "gps-gap"), [], self.rules(watch))

    def test_the_grace_is_exactly_one_gps_gap_ms(self):
        """It is a grace, not an amnesty: a phone that is still silent a
        minute after the daemon caught up is a phone with no fix."""
        watch, b = self.late_open(fixes=False, silence_ms=136000)
        noticed = b.events[-1]["t"]
        watch.process({"session": SESSION, "type": "UPDATE_POSITION",
                       "t": noticed + 1000, "device": "phone-1",
                       "payload": {"coords": {"latitude": StreamBuilder.LAT,
                                              "longitude": StreamBuilder.LON,
                                              "accuracy": 5.0},
                                   "timestamp": noticed + 1000}})
        watch.clock_ms = noticed + ride_watch.GPS_GAP_MS + 30000
        watch.check_timers()
        found = self.find(watch, "gps-gap")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["context"]["lastFixMs"], noticed + 1000)

    def test_a_trip_that_has_never_had_a_fix_reports_no_gap(self):
        """`now - the trip start` is not a gap, whatever it measures. This is
        the 99 s and the 136 s reduced to their common shape."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(ride_watch.GPS_GAP_MS + 60000).progress(stops=5)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "gps-gap"), [], self.rules(watch))

    def test_the_digest_does_not_invent_a_last_fix(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        watch = self.run_stream(b, finalize=False)
        trip = watch.trips[SESSION]
        lines = watch._trip_state_lines(trip, watch.clock_ms)
        self.assertIn("- Last fix: none yet (trip opened",
                      "\n".join(lines))

    def test_the_digest_counts_from_the_fix_once_there_is_one(self):
        b = StreamBuilder().start().advance(1000).position()
        b.advance(30000).progress(stops=5)
        watch = self.run_stream(b, finalize=False)
        trip = watch.trips[SESSION]
        lines = watch._trip_state_lines(trip, watch.clock_ms)
        self.assertIn("- Last fix: 30s ago", "\n".join(lines))


class TestTheFixClockIsTheReceivers(RuleTestCase):
    """19.2, the other half of "newest fix TIMESTAMP".

    An UPDATE_POSITION carries two clocks: `t`, when the action was
    dispatched, and `payload.timestamp`, when the receiver produced the fix.
    2026-09-21 08:13:21 they are 32 ms apart (timestamp ...401803, t
    ...401835), so this changes no number the rider sees — it changes what
    the number is ABOUT, which is the whole of the row.
    """

    def test_the_receivers_clock_wins(self):
        t = 1789996401835
        self.assertEqual(
            ride_watch.fix_time_ms({"t": t, "payload": {"timestamp": t - 4000}}),
            t - 4000)

    def test_a_fix_stamped_in_the_future_is_not_believed(self):
        """A clock running fast would close gaps that are real."""
        t = 1789996401835
        self.assertEqual(
            ride_watch.fix_time_ms({"t": t, "payload": {"timestamp": t + 5000}}),
            t)

    def test_a_fix_stamped_absurdly_early_is_not_believed(self):
        t = 1789996401835
        stale = t - ride_watch.FIX_TIMESTAMP_MAX_LAG_MS - 1
        self.assertEqual(
            ride_watch.fix_time_ms({"t": t, "payload": {"timestamp": stale}}),
            t)

    def test_a_record_with_no_timestamp_falls_back_to_t(self):
        t = 1789996401835
        self.assertEqual(ride_watch.fix_time_ms({"t": t, "payload": {}}), t)
        self.assertEqual(ride_watch.fix_time_ms({"t": t}), t)

    def test_a_record_with_no_clock_at_all_yields_none(self):
        self.assertIsNone(ride_watch.fix_time_ms({"payload": {}}))
        self.assertIsNone(ride_watch.fix_time_ms({"t": True}))

    def test_the_gap_is_reported_against_the_receivers_clock(self):
        """A fix taken 20 s before it was dispatched is 20 s of the gap."""
        b = StreamBuilder().start().advance(1000)
        b.action("UPDATE_POSITION", {
            "coords": {"latitude": b.LAT, "longitude": b.LON, "accuracy": 5.0},
            "timestamp": b.t - 20000})
        taken = b.t - 20000
        b.advance(ride_watch.GPS_GAP_MS).progress(stops=5)
        watch = self.run_stream(b, finalize=False)
        found = self.find(watch, "gps-gap")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["context"]["lastFixMs"], taken)


class TestFollowerDiagnostics(unittest.TestCase):
    """16.7(b). Nothing in daemon.log or the journal said what the follower
    had done with records 69-329 on 09-15 — not a byte count, not an offset.
    The miss is still unexplained; the next one will not be undiagnosable."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ride-watch-tailer-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = os.path.join(self.tmp, "stream.jsonl")
        self.log = Log(os.path.join(self.tmp, "daemon.log"), echo=False)
        self._real_path = ride_watch.current_log_path
        ride_watch.current_log_path = lambda: self.path
        self.addCleanup(setattr, ride_watch, "current_log_path",
                        self._real_path)

    def append(self, records):
        with open(self.path, "a") as f:
            for rec in records:
                f.write(json.dumps(rec) + "\n")

    def rec(self, t, typ="UPDATE_PROGRESS"):
        return {"t": t, "recv": t / 1000.0, "session": SESSION, "type": typ,
                "payload": {"currentLegIndex": 1}}

    def test_a_drain_records_what_it_handed_over(self):
        self.append([self.rec(T0), self.rec(T0 + 1000)])
        tailer = ride_watch.Tailer(self.log)
        self.addCleanup(tailer._close)
        seen = []
        tailer.poll(seen.append)
        self.assertEqual(len(seen), 2)
        self.assertEqual(len(tailer.drains), 1)
        d = tailer.drains[-1]
        self.assertEqual(d["lines"], 2)
        self.assertEqual(d["from"], 0)
        self.assertEqual(d["to"], os.path.getsize(self.path))
        self.assertEqual(d["bytes"], d["to"] - d["from"])
        self.assertEqual(d["firstT"], T0)
        self.assertEqual(d["lastT"], T0 + 1000)

    # -- 16.7: the mirror rewrites the day file in place under our offset ----

    def rrec(self, i):
        """Envelope shaped like the sink's: recv first, then an id."""
        return {"recv": 1000.0 + i, "id": "r%d" % i, "t": T0 + i * 1000,
                "session": SESSION, "type": "UPDATE_PROGRESS",
                "payload": {"i": i}}

    def ids(self, seen):
        return [json.loads(l)["id"] for l in seen]

    def test_in_place_rewrite_with_a_big_extra_line_loses_nothing(self):
        self.append([self.rrec(i) for i in range(5)])
        rewrites = []
        tailer = ride_watch.Tailer(
            self.log, on_rewrite=lambda why, d: rewrites.append(why))
        self.addCleanup(tailer._close)
        seen = []
        tailer.poll(seen.append)
        self.assertEqual(self.ids(seen), ["r0", "r1", "r2", "r3", "r4"])
        old_offset = tailer.offset
        # The house probe: a 900 KB line lands in the middle with an OLD recv
        # (not newer than what was delivered), then the server's records catch
        # up in place, growing the file well past the old offset.
        probe = {"recv": 1002.5, "id": "probe", "payload": "x" * 900000}
        recs = [self.rrec(i) for i in range(5)]
        with open(self.path, "w") as f:
            for r in recs[:3] + [probe] + recs[3:] + \
                    [self.rrec(i) for i in range(5, 9)]:
                f.write(json.dumps(r) + "\n")
        self.assertGreater(os.path.getsize(self.path), old_offset + 900000)
        tailer.poll(seen.append)
        ids = self.ids(seen)
        # r5..r8 each exactly once; nothing delivered twice.
        self.assertEqual(ids[5:], ["r5", "r6", "r7", "r8"])
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(rewrites), 1)
        self.assertIn("rewritten in place", rewrites[0])
        # and the follower keeps following afterwards
        self.append([self.rrec(9)])
        tailer.poll(seen.append)
        self.assertEqual(self.ids(seen)[-1], "r9")
        self.assertEqual(len(rewrites), 1)

    def test_a_shrunk_file_resyncs_instead_of_seeking_to_the_end(self):
        self.append([self.rrec(i) for i in range(6)])
        rewrites = []
        tailer = ride_watch.Tailer(
            self.log, on_rewrite=lambda why, d: rewrites.append(why))
        self.addCleanup(tailer._close)
        seen = []
        tailer.poll(seen.append)
        # Rewritten shorter (a dropped record), then newer records arrive.
        with open(self.path, "w") as f:
            for i in (0, 1, 2, 6, 7):
                f.write(json.dumps(self.rrec(i)) + "\n")
        self.assertLess(os.path.getsize(self.path), tailer.offset)
        tailer.poll(seen.append)
        self.assertEqual(self.ids(seen)[6:], ["r6", "r7"])
        self.assertEqual(len(rewrites), 1)
        self.assertIn("shrank", rewrites[0])

    def test_normal_appends_and_partial_lines_are_not_a_rewrite(self):
        rewrites = []
        tailer = ride_watch.Tailer(
            self.log, on_rewrite=lambda why, d: rewrites.append(why))
        self.addCleanup(tailer._close)
        seen = []
        self.append([self.rrec(0), self.rrec(1)])
        tailer.poll(seen.append)
        half = json.dumps(self.rrec(2)) + "\n"
        with open(self.path, "a") as f:
            f.write(half[:20])
        tailer.poll(seen.append)
        with open(self.path, "a") as f:
            f.write(half[20:])
            f.write(json.dumps(self.rrec(3)) + "\n")
        tailer.poll(seen.append)
        self.append([self.rrec(4)])
        tailer.poll(seen.append)
        self.assertEqual(self.ids(seen), ["r0", "r1", "r2", "r3", "r4"])
        self.assertEqual(rewrites, [])

    def test_a_poll_that_delivers_nothing_leaves_no_trace(self):
        """Otherwise the ring is 12 empty polls deep by the time it matters:
        the loop polls twice a second and a ride is mostly silence."""
        self.append([self.rec(T0)])
        tailer = ride_watch.Tailer(self.log)
        self.addCleanup(tailer._close)
        tailer.poll(lambda line: None)
        tailer.poll(lambda line: None)
        tailer.poll(lambda line: None)
        self.assertEqual(len(tailer.drains), 1)

    def test_the_ring_keeps_only_the_recent_past(self):
        tailer = ride_watch.Tailer(self.log)
        self.addCleanup(tailer._close)
        for i in range(ride_watch.TAILER_DRAIN_RING + 5):
            self.append([self.rec(T0 + i * 1000)])
            tailer.poll(lambda line: None)
        self.assertEqual(len(tailer.drains), ride_watch.TAILER_DRAIN_RING)
        self.assertEqual(tailer.drains[-1]["firstT"],
                         T0 + (ride_watch.TAILER_DRAIN_RING + 4) * 1000)

    def notes(self):
        return [l for l in read_text(os.path.join(self.tmp, "daemon.log"))
                .splitlines() if "line(s) this poll" in l]

    def test_the_log_line_is_rate_limited(self):
        """A 1 Hz stream must not write a second copy of itself to
        daemon.log. The ring is the complete record; the log is a heartbeat."""
        tailer = ride_watch.Tailer(self.log)
        self.addCleanup(tailer._close)
        for i in range(30):
            self.append([self.rec(T0 + i * 1000)])
            tailer.poll(lambda line: None)
        # The first delivering poll notes itself — the useful moment is the
        # start of activity — and the next 29 inside the interval do not.
        self.assertEqual(len(self.notes()), 1)
        self.assertIn("1 line(s) over 1 poll(s)", self.notes()[0])
        self.assertEqual(tailer.lines_out, 30)

    def test_the_next_note_carries_the_polls_that_were_quiet(self):
        """Suppressed is not lost: the counters keep running, so the note a
        minute later says how much stream went by in between."""
        tailer = ride_watch.Tailer(self.log)
        self.addCleanup(tailer._close)
        for i in range(30):
            self.append([self.rec(T0 + i * 1000)])
            tailer.poll(lambda line: None)
        tailer._last_drain_log -= ride_watch.TAILER_DRAIN_LOG_INTERVAL_S + 1
        self.append([self.rec(T0 + 30000)])
        tailer.poll(lambda line: None)
        self.assertEqual(len(self.notes()), 2)
        self.assertIn("30 line(s) over 30 poll(s)", self.notes()[1])
        self.assertEqual(tailer.lines_out, 31)

    def test_a_partial_trailing_line_is_not_counted_until_it_is_whole(self):
        """The writer is mid-write of a 110 KB START_GO_MODE as often as not;
        a drain must not claim a line it only has half of."""
        tailer = ride_watch.Tailer(self.log)
        self.addCleanup(tailer._close)
        with open(self.path, "a") as f:
            f.write('{"t": %d, "session": "%s"' % (T0, SESSION))
        seen = []
        tailer.poll(seen.append)
        self.assertEqual(seen, [])
        self.assertEqual(list(tailer.drains), [])
        with open(self.path, "a") as f:
            f.write('}\n')
        tailer.poll(seen.append)
        self.assertEqual(len(seen), 1)
        self.assertEqual(tailer.drains[-1]["lines"], 1)

    def test_peek_reads_t_without_parsing_the_record(self):
        self.assertEqual(
            ride_watch.peek_record_ms(b'{"recv": 1.5, "t": 1789482271369}'),
            1789482271369)
        self.assertEqual(
            ride_watch.peek_record_ms(b'{"t" : 1789482271369, "x": 1}'),
            1789482271369)
        self.assertIsNone(ride_watch.peek_record_ms(b'{"kind": "session"}'))
        self.assertIsNone(ride_watch.peek_record_ms(b'not json at all'))

    def test_a_trip_opening_dumps_the_window(self):
        """The one moment the drains are worth the lines."""
        tmp = tempfile.mkdtemp(prefix="ride-watch-window-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch = quiet_watch(tmp)
        watch.stream_drains.append({"lines": 260, "from": 946947,
                                    "to": 1845512, "firstT": T0,
                                    "lastT": T0 + 120000})
        b = StreamBuilder().start()
        for ev in b.events:
            watch.process(ev)
        text = read_text(os.path.join(tmp, "daemon.log"))
        self.assertIn("stream window at trip start", text)
        self.assertIn("260 line(s) 946947->1845512", text)


class TestReportPendingPageBudget(RuleTestCase):
    """12.4(b). 2026-09-15 09:40:42: "no wrap-up for mu2rh9og-fw6prf 10 min
    after the ride ended ... paging" and then "push suppressed (rate limit)",
    because a deviated-streak page had gone out at 09:39:22. Nobody was told
    ride 1's report was missing, and it still is."""

    def test_a_recent_page_no_longer_eats_the_report_page(self):
        watch = quiet_watch(self.tmp)
        watch.clock_ms = T0
        watch.last_push_ms = T0 - 80000        # the 09:39:22 deviated-streak
        self.assertTrue(watch._report_fallback_push(3))
        sent = [p for p in watch.push_log if p["kind"] == "fallback"]
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0]["sent"])
        self.assertIn("Report pending", sent[0]["body"])

    def test_an_ordinary_page_is_still_rate_limited(self):
        """The bypass is for this one page, not a hole in the limiter."""
        watch = quiet_watch(self.tmp)
        watch.clock_ms = T0
        watch.last_push_ms = T0 - 80000
        self.assertFalse(watch._send_push("Ride watch", "an ordinary page"))
        self.assertEqual(watch.push_log[-1]["suppressed"], "rate-limit")

    def test_the_report_page_still_stamps_the_global_limiter(self):
        """So it cannot become a way to send two pushes in a second."""
        watch = quiet_watch(self.tmp)
        watch.clock_ms = T0
        watch._report_fallback_push(3)
        self.assertEqual(watch.last_push_ms, T0)
        self.assertFalse(watch._send_push("Ride watch", "right behind it"))

    def test_the_report_page_spends_its_own_budget(self):
        """Two rides' deadlines expiring a minute apart must not become two
        identical pages."""
        watch = quiet_watch(self.tmp)
        watch.clock_ms = T0
        self.assertTrue(watch._report_fallback_push(3))
        watch.clock_ms = T0 + 60000
        self.assertFalse(watch._report_fallback_push(5))
        self.assertEqual(watch.push_log[-1]["suppressed"],
                         "report-page-budget")
        watch.clock_ms = T0 + ride_watch.REPORT_PAGE_MIN_INTERVAL_MS + 1000
        self.assertTrue(watch._report_fallback_push(5))

    def test_the_deadline_path_sends_it_through_the_bypass(self):
        """End to end: a ride ends, the thread never writes, a page lands
        even though the ride paged a minute earlier."""
        thread = StubThread()
        b = StreamBuilder().start().advance(1000)
        b.progress(leg=1, prog=10.0, stops=6)
        b.advance(1000).console("error", ["wake lock denied"])
        b.advance(1000).stop()
        watch = self.run_stream(b, finalize=False, thread=thread)
        watch.last_push_ms = watch.now_ms()      # a page, seconds ago
        watch.clock_ms += ride_watch.REPORT_DEADLINE_MS + 60000
        watch.check_timers()
        sent = [p for p in watch.push_log
                if p["kind"] == "fallback" and p["sent"]]
        self.assertEqual(len(sent), 1)


class TestWrapUpAsksForTheReportFirst(RuleTestCase):
    """12.4(a). 2026-09-15 ride 1: thread `ride-0926` took the wrap-up push at
    09:30:41 and spent it auditing the daemon's (wrong) `resumed-trip`
    finding; its last tool call at 09:31:21 has no result, the deadline
    expired at 09:40:42 and no report was ever written."""

    def ended_ride(self):
        thread = StubThread()
        b = StreamBuilder().start().advance(1000)
        b.progress(leg=1, prog=10.0, stops=6)
        b.advance(1000).console("error", ["wake lock denied"])
        b.advance(1000).stop()
        return self.run_stream(b, finalize=False, thread=thread), thread

    def test_the_typed_line_puts_the_report_before_the_investigation(self):
        _, thread = self.ended_ride()
        wrap = [l for l in thread.lines() if "wrap-up now" in l]
        self.assertEqual(len(wrap), 1)
        self.assertIn("WRITE THE REPORT FIRST", wrap[0])
        self.assertIn("investigate anything else after", wrap[0])
        self.assertIn("request: ", wrap[0])

    def test_the_typed_line_also_asks_for_the_promotion(self):
        """15.8's second mechanism, from the thread's side: the report is not
        the end of the wrap-up, and the console is held for what follows."""
        _, thread = self.ended_ride()
        wrap = [l for l in thread.lines() if "wrap-up now" in l][0]
        self.assertIn("PROMOTE its real bugs to the backlog", wrap)
        self.assertIn("console held %d min"
                      % (ride_watch.PROMOTION_DEADLINE_MS // 60000), wrap)

    def test_the_wrap_up_line_is_not_truncated(self):
        """one_line() cuts at THREAD_LINE_MAX from the RIGHT, and the request
        path is the rightmost thing on this line — so a line that grows by a
        clause silently takes the path with it, and the thread is handed a
        wrap-up it cannot find. (That is exactly what adding the promotion
        clause did on the first attempt: StubThread could not open the
        truncated digest path and the push was dropped.)"""
        _, thread = self.ended_ride()
        wrap = [l for l in thread.lines() if "wrap-up now" in l][0]
        self.assertLessEqual(len(wrap), ride_watch.THREAD_LINE_MAX)
        self.assertNotIn("\u2026", wrap)
        self.assertTrue(wrap.endswith(".digest.md"), wrap)
        self.assertIn("request: ", wrap)
        self.assertIn(".json", wrap)

    def test_a_long_message_is_cut_before_the_digest_path_is(self):
        """Why the wrap-up line above is safe to grow.

        `one_line()` cuts at THREAD_LINE_MAX from the RIGHT and the digest path
        is the rightmost thing on every pushed line, so a long message used to
        take the path with it: the thread got a line ending in "…" and, in the
        harness that actually opens the path it is handed, the push was dropped
        with nothing but a log line. In production the wrap-up line reached 379
        of 400 characters — 21 to spare, less than one session id — which is
        how close this came. `_thread_push` now bounds the message and appends
        the suffix whole."""
        thread = StubThread()
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        watch = self.run_stream(b, finalize=False, thread=thread)
        trip = watch.trips[SESSION]
        self.assertTrue(watch._thread_push(trip, "y" * 600))
        line = thread.lines()[-1]
        self.assertEqual(len(line), ride_watch.THREAD_LINE_MAX)
        self.assertTrue(line.endswith(".digest.md"), line)
        self.assertIn("\u2026 — digest: ", line)   # the message took the cut

    def test_the_sysprompt_says_it_too(self):
        """The typed line lands on a thread mid-task an hour after the
        sysprompt was read; both have to carry it."""
        text = read_text(os.path.join(
            os.path.dirname(os.path.abspath(ride_watch.__file__)),
            "ride-thread-sysprompt.md"))
        self.assertIn("Write the report before you investigate anything else",
                      text)
        self.assertIn("2026-09-15", text)
        # ...and the promotion half, which the 09-13 prompt fix asked for and
        # the daemon then gave 120 seconds (15.8).
        self.assertIn("This console is kept open", text)


class TestResumedTripOnTheRecordedSession(unittest.TestCase):
    """2026-08-31 18:52, and the recorded answer is "there was no ride".

    The daemon had restarted at 18:50:07 and adopted `mthw7svy-s4msqc` off a
    post-arrival tick at 18:52:20; the app re-mounted 41 s later and minted
    `mthw8o2w-i8z1i6`. Two threads, 37 findings and two reports came out of a
    rider standing still.

    Replaying the window against current source: all 356 UPDATE_PROGRESS
    records in it carry `status: "completed"`, so `_maybe_adopt` declines both
    ids and opens nothing. That is the shipped fix (9a26a10) and this pins it
    — a resumed-trip finding here would mean the decline had regressed.
    """

    WINDOW = (1788220300000, 1788220800000)   # 18:51:40 - 19:00:00 local
    TYPES = {"START_GO_MODE", "STOP_GO_MODE", "UPDATE_PROGRESS",
             "TRANSITION_LEG", "SET_ARRIVED"}

    @unittest.skipUnless(os.path.exists(REAL_LOG_0831),
                         "%s not present" % REAL_LOG_0831)
    def test_the_completed_trip_is_declined_rather_than_resumed(self):
        tmp = tempfile.mkdtemp(prefix="ride-watch-slice-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch = quiet_watch(tmp)
        records = log_slice(REAL_LOG_0831, self.WINDOW[0], self.WINDOW[1],
                            self.TYPES)
        self.assertGreater(len(records), 300, "the 8/31 18:52 window is empty")
        self.assertEqual(
            len(set(r.get("session") for r in records)), 2,
            "the window should hold both ids of the re-mount")
        for obj in records:
            watch.process(obj)
        self.assertEqual(watch._active_trips(), [])
        self.assertEqual(watch.all_findings, [])


# --- 75.23: a late backlog opens one ride, not one per minute ---------------

class TestLateBacklogOpensOneRide(RuleTestCase):
    """75.23. A Go Mode backlog that reaches the daemon more than
    SESSION_TIMEOUT_MS late was opened as one ride PER MINUTE: adopt at the
    record's `t`, check_timers on the same call sees now - t > 15 min and
    ends it `timeout`, and the tick 60 s of record time later (the only guard,
    `recently_ended`, is in record time) adopts again. The 09-05 .gz replay:
    37 rides for `mtn4ui3s-xfjx8m`, 35 of them adopted, each `start == end`.
    Live (wall clock, stub spawner): 300 ticks stamped 20 min in the past
    gave 5 rides, 5 console spawns and 5 report requests.

    The live tests run with replay=False — the clock is the wall clock, which
    is the one the phantom loop runs on — and stamp records relative to it.
    """

    def live_watch(self, thread):
        return quiet_watch(self.tmp, replay=False, spawn_thread=thread.spawn,
                           push_line=thread.push, kill_thread=thread.kill,
                           thread_enabled=True)

    def feed(self, watch, events):
        """Write each record to the stream before handing it over, as the
        follower would find it."""
        with open(watch.stream_path, "a") as f:
            for ev in events:
                f.write(json.dumps(ev) + "\n")
        for ev in events:
            watch.process(ev)

    def backlog(self, minutes, start=False):
        now = int(time.time() * 1000)
        b = StreamBuilder(device="phone-1", t=now - minutes * 60 * 1000)
        if start:
            b.start().advance(1000)
        while b.t < now - 1000:
            b.progress(leg=1, prog=20.0, stops=5).advance(1000)
        return b, now

    def test_a_twenty_minute_backlog_is_one_adoption(self):
        thread = StubThread()
        watch = self.live_watch(thread)
        b, now = self.backlog(20)
        self.feed(watch, b.events)
        watch.check_timers()
        self.assertEqual([(t.end_reason, t.adopted) for t in watch.ended_trips],
                         [])
        self.assertEqual(len(watch._active_trips()), 1)
        self.assertEqual(len(thread.spawns), 1, thread.spawns)
        self.assertEqual(report_requests(self.tmp), [])
        self.assertEqual(len(self.find(watch, "resumed-trip")), 1)
        # Opened off the first record the timeout would not close at once.
        trip = watch.trips[SESSION]
        self.assertGreaterEqual(trip.start_ms,
                                now - ride_watch.SESSION_TIMEOUT_MS)
        self.assertLess(trip.start_ms,
                        now - ride_watch.SESSION_TIMEOUT_MS + 10000)
        text = read_text(os.path.join(self.tmp, "daemon.log"))
        self.assertEqual(text.count("past the 15 min timeout"), 1)

    def test_a_backlog_headed_by_its_start_opens_the_ride_from_it(self):
        """The START is the oldest record of the backlog, so it is the first
        one too old to open anything. It is read back (16.7) once the
        backlog is within the timeout, and the ride opens from it: one ride,
        its real start, its itinerary — and a finding that says the phone
        was late, not that the follower missed a record."""
        thread = StubThread()
        watch = self.live_watch(thread)
        b, now = self.backlog(20, start=True)
        self.feed(watch, b.events)
        watch.check_timers()
        self.assertEqual(watch.ended_trips, [])
        self.assertEqual(len(thread.spawns), 1, thread.spawns)
        trip = watch.trips[SESSION]
        self.assertFalse(trip.adopted)
        self.assertEqual(trip.start_ms, b.events[0]["t"])
        self.assertIsNotNone(trip.itinerary)
        self.assertEqual(self.find(watch, "resumed-trip"), [])
        found = self.find(watch, "missed-start")
        self.assertEqual(len(found), 1)
        self.assertIn("the phone delivered this ride", found[0]["summary"])
        self.assertGreater(found[0]["context"]["deliveredLateMs"],
                           ride_watch.SESSION_TIMEOUT_MS)

    def test_a_late_backlog_in_replay_opens_no_ride(self):
        """The 09-05 .gz shape: the clock is already 30 min on (another
        phone's records) when a session's five minutes of old ticks land.
        Every one of them is past the timeout; none opens anything."""
        watch = quiet_watch(self.tmp)
        other = StreamBuilder(session="other-phone", device="phone-2")
        other.at(30 * 60 * 1000).progress(leg=0, prog=1.0)
        late = StreamBuilder(device="phone-1")
        for _ in range(300):
            late.progress(leg=1, prog=20.0, stops=5).advance(1000)
        for ev in other.events + late.events:
            watch.process(ev)
        watch.finalize_replay()
        mine = [t for t in watch.ended_trips if t.session == SESSION]
        self.assertEqual(mine, [])
        self.assertEqual([f for f in watch.all_findings
                          if f.get("session") == SESSION], [])

    def test_a_ride_closed_by_silence_is_not_reopened_by_its_own_records(self):
        """The same loop through the `timeout` door, keyed on the ride: a
        ride opened from its own START and closed by 15 min of silence is
        not re-adopted off its own later records — only a new START opens
        the session again, exactly as after an arrival."""
        watch = quiet_watch(self.tmp)
        b = StreamBuilder(device="phone-1").start().advance(1000)
        b.progress(leg=1, prog=20.0, stops=5)
        other = StreamBuilder(session="other-phone", device="phone-2")
        other.t = b.t + ride_watch.SESSION_TIMEOUT_MS + 60000
        other.progress(leg=0, prog=1.0)
        for ev in b.events + other.events:
            watch.process(ev)
        self.assertEqual([t.end_reason for t in watch.ended_trips],
                         ["timeout"])
        b.t = other.t + 1000
        mark = len(b.events)
        for _ in range(120):
            b.progress(leg=1, prog=40.0, stops=3).advance(1000)
        for ev in b.events[mark:]:
            watch.process(ev)
        self.assertNotIn(SESSION, watch.trips)
        self.assertEqual(len(watch.ended_trips), 1)
        b.start()                             # the rider asks again
        watch.process(b.events[-1])
        self.assertIn(SESSION, watch.trips)
        self.assertFalse(watch.trips[SESSION].adopted)

    def test_a_late_start_still_reopens_a_session_closed_at_arrival(self):
        """A late START is still the rider asking for a ride under this id.
        Refusing to open on it must not leave `ended_arrived` standing, or
        the ride it heads would never be opened by its own records."""
        thread = StubThread()
        watch = self.live_watch(thread)
        watch.ended_arrived.add(SESSION)
        watch.recently_ended[SESSION] = int(time.time() * 1000) - 3600 * 1000
        b, _ = self.backlog(20, start=True)
        self.feed(watch, b.events)
        self.assertIn(SESSION, watch.trips)
        self.assertEqual(watch.trips[SESSION].start_ms, b.events[0]["t"])


# --- 75.24: two pages per RIDE, across the ride's Trip objects --------------

class TestTwoPagesPerRide(RuleTestCase):
    """75.24. The cap was charged on `trip.pages_sent`, and a ride can be
    several Trips. 2026-10-20 `mvh6ypt8-rtb6ih`: STOP 16:42:22, START
    16:42:41, and the second Trip's 16:48:06 page went out after the first
    Trip's 16:29:59 and 16:35:39 — three pages in 18 min from one ride."""

    @staticmethod
    def flip(b, trip_id):
        """A page-worthy riding flip, clear of the last page's rate limit,
        and a tick after its coalescing window so the page goes out then."""
        b.advance(ride_watch.PUSH_MIN_INTERVAL_MS + 10000)
        b.riding(trip_id=trip_id)
        b.advance(ride_watch.PAGE_COALESCE_MS + 5000).progress(stops=5)

    def two_trips(self, gap_ms, arrived=False, second_session=SESSION):
        b = StreamBuilder(device="phone-1").start().advance(1000)
        b.progress(stops=5).advance(1000).riding(trip_id="1:100")
        for i in range(2):                      # two page-worthy flips
            self.flip(b, "1:%d" % (200 + i))
        if arrived:
            b.advance(1000).action("SET_ARRIVED")
        b.advance(1000).stop()
        if second_session == SESSION:
            second = b.advance(gap_ms)
        else:
            second = StreamBuilder(session=second_session, device="phone-2",
                                   t=b.t + gap_ms)
        second.start().advance(1000).progress(stops=5)
        second.advance(1000).riding(trip_id="1:300")
        self.flip(second, "1:301")              # a third page-worthy flip
        watch = quiet_watch(self.tmp)
        events = b.events + ([] if second is b else second.events)
        for ev in events:
            watch.process(ev)
        watch.finalize_replay()
        return watch

    def sent(self, watch):
        return [p for p in watch.push_log
                if p.get("sent") and p.get("kind") == "page"]

    def test_a_stop_start_repick_shares_the_rides_two_pages(self):
        watch = self.two_trips(19000)           # 16:42:22 -> 16:42:41
        self.assertEqual(len(watch.ended_trips), 2)
        self.assertEqual(len(self.find(watch, "riding-flip")), 3)
        self.assertEqual(len(self.sent(watch)),
                         ride_watch.MAX_PAGES_PER_TRIP)
        first, second = watch.ended_trips
        self.assertIs(first.page_budget, second.page_budget)
        self.assertEqual(second.pages_sent, 0)
        self.assertIn("cap 2/ride, 2 spent by the ride's earlier trip(s)",
                      read_text(os.path.join(self.tmp, "daemon.log")))

    def test_the_chain_reaches_across_a_three_minute_restart(self):
        """08-27 13:16:29 -> 13:19:43 was one ride."""
        watch = self.two_trips(194000)
        self.assertEqual(len(self.sent(watch)), 2)

    def test_a_ride_after_a_real_gap_gets_its_own_two(self):
        watch = self.two_trips(6 * 60 * 1000)   # past RIDE_PAGE_CHAIN_MS
        self.assertEqual(len(self.sent(watch)), 3)
        first, second = watch.ended_trips
        self.assertIsNot(first.page_budget, second.page_budget)

    def test_an_arrival_ends_the_ride(self):
        """09-09: arrived, then a new trip 147 s later. A ride the app had
        arrived on is over; the next START is a new ride."""
        watch = self.two_trips(30000, arrived=True)
        self.assertEqual(len(self.sent(watch)), 3)

    def test_another_phone_keeps_its_own_budget(self):
        """Two apps on one ride (10-20, prod and dev) are two sessions and
        two devices; sharing their budget is 75.24's open product call."""
        watch = self.two_trips(19000, second_session="other-app")
        self.assertEqual(len(self.sent(watch)), 3)

    def test_the_status_counts_the_rides_pages(self):
        b = StreamBuilder(device="phone-1").start().advance(1000)
        b.progress(stops=5).advance(1000).riding(trip_id="1:100")
        for i in range(2):
            self.flip(b, "1:%d" % (200 + i))
        b.advance(1000).stop().advance(19000).start().advance(1000)
        b.progress(stops=5)
        watch = quiet_watch(self.tmp)
        for ev in b.events:
            watch.process(ev)
        watch.write_status(force=True)
        status = read_text(os.path.join(self.tmp, "current-ride.md"))
        self.assertIn("- Pages sent: 2/2", status)


# --- 75.25: a declined session is read back once ----------------------------

class TestDeclinedSessionReadBack(RuleTestCase):
    """75.25. A session the adopt path declines (24.1: its ride is over and
    written up) is asked about again on EVERY UPDATE_PROGRESS, and every ask
    re-read and json-parsed the last 8 MB of the day file: `mtnf29ie-jlv2sk`
    225 times in the 09-05 .gz, 715,941 parses for 13,373 lines, 0.13-0.34 s
    a tick on the daemon's only event thread."""

    def setUp(self):
        super().setUp()
        self.reads = []                 # bytes handed back per stream read
        real_open = open
        tracker = self

        class Counting:
            def __init__(self, f):
                self._f = f

            def read(self, *a):
                data = self._f.read(*a)
                tracker.reads.append(len(data))
                return data

            def __getattr__(self, name):
                return getattr(self._f, name)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._f.__exit__(*exc)

        def counting_open(path, *a, **kw):
            f = real_open(path, *a, **kw)
            if path == getattr(tracker, "stream_path", None):
                return Counting(f)
            return f

        ride_watch.open = counting_open
        self.addCleanup(delattr, ride_watch, "open")

    def declined_ride(self):
        """A finished, written-up ride whose session goes on ticking."""
        watch = quiet_watch(self.tmp)
        self.stream_path = watch.stream_path
        b = StreamBuilder(device="phone-1").start().advance(1000)
        filler = StreamBuilder(session="someone-else", device="phone-2")
        with open(watch.stream_path, "w") as f:
            f.write(json.dumps(b.events[0]) + "\n")
            for _ in range(2000):               # ~0.5 MB of other traffic
                filler.progress(leg=0, prog=1.0).advance(100)
            for ev in filler.events:
                f.write(json.dumps(ev) + "\n")
        # The request file the earlier daemon wrote at its end (24.1).
        start = b.events[0]["t"]
        with open(os.path.join(watch.watch_dir, "report-request-%s-%s.json"
                               % (SESSION, time.strftime(
                                   "%H%M", time.localtime(start / 1000)))),
                  "w") as f:
            json.dump({"session": SESSION, "startMs": start - 60000,
                       "endMs": b.t + 3600 * 1000, "findingsCount": 8}, f)
        return watch, b

    def tick(self, watch, b, n):
        for _ in range(n):
            b.advance(1000).progress(leg=1, prog=20.0, stops=5)
            with open(watch.stream_path, "a") as f:
                f.write(json.dumps(b.events[-1]) + "\n")
            watch.process(b.events[-1])

    def test_a_declined_session_is_read_once_not_per_tick(self):
        watch, b = self.declined_ride()
        size0 = os.path.getsize(watch.stream_path)
        self.tick(watch, b, 100)
        self.assertEqual(watch.trips, {})
        self.assertEqual(watch.all_findings, [])
        # One read of the window, then only what was appended since.
        self.assertLess(sum(self.reads),
                        size0 + 2 * (os.path.getsize(watch.stream_path)
                                     - size0))
        self.assertEqual(
            read_text(os.path.join(self.tmp, "daemon.log"))
            .count("already ended and written up"), 1)

    def test_a_start_appended_after_the_decline_is_still_found(self):
        """The cache must not go stale: a NEW ride on the same session id,
        whose START the follower never handed over (09-15), is recovered
        from the bytes appended since the last read."""
        watch, b = self.declined_ride()
        self.tick(watch, b, 20)
        b.t += 3 * 3600 * 1000                  # well after the written-up ride
        b.stop().advance(1000).start().advance(500)
        with open(watch.stream_path, "a") as f:
            for ev in b.events[-2:]:
                f.write(json.dumps(ev) + "\n")
        self.tick(watch, b, 1)
        self.assertIn(SESSION, watch.trips)
        self.assertEqual(len(self.find(watch, "missed-start")), 1)
        self.assertEqual(watch.trips[SESSION].start_ms, b.events[-2]["t"])

    def test_a_rewritten_stream_is_read_again(self):
        """A file shorter than the last read is not the file that was read
        (16.7's rewrite): the cached offset means nothing in it."""
        watch, b = self.declined_ride()
        self.tick(watch, b, 5)
        b.t += 3 * 3600 * 1000
        b.stop().advance(1000).start().advance(500)
        with open(watch.stream_path, "w") as f:   # rewritten, and shorter
            for ev in b.events[-2:]:
                f.write(json.dumps(ev) + "\n")
        self.tick(watch, b, 1)
        self.assertIn(SESSION, watch.trips)
        self.assertEqual(watch.trips[SESSION].start_ms, b.events[-2]["t"])


# --- 75.26a: the replay clock moves through silence -------------------------

class TestReplayClockTicksThroughSilence(RuleTestCase):
    """75.26a. `--replay` advanced its clock only on records, so every rule
    that matures in silence fired late, with the silence's numbers, or not at
    all. 10-20 `mvgr2jqp-b81j4g`: live `arrived-never-ended` 10:14:51 "4m31s
    open", replay 10:58:18 "47m58s open" — the phone slept 48 min and no
    record moved the clock. run_replay now runs the live loop's 5 s
    check_timers ticks in record time between records."""

    # run_live's tick (ride_watch.LIVE_TICK_MS), written out so this class
    # fails on its assertions, not on a missing name, against older source.
    TICK_MS = 5000

    def replay(self, builder):
        path = os.path.join(self.tmp, "day.jsonl")
        with open(path, "w") as f:
            for ev in builder.events:
                f.write(json.dumps(ev) + "\n")
        return run_replay(path, watch=quiet_watch(self.tmp))

    def stationary_then_silent(self):
        """Standing still on leg 2 for 14m50s at 1 Hz, then ten minutes of
        nothing at all, then one more fix."""
        b = StreamBuilder().start().advance(1000).progress(leg=2, prog=30.0)
        self.anchor = b.t + 1000
        for _ in range(890):
            b.advance(1000).position()
        self.last_fix = b.t
        b.advance(10 * 60 * 1000).position()
        return b

    def test_a_ten_minute_gap_fires_the_stall_rule_on_time(self):
        watch = self.replay(self.stationary_then_silent())
        hits = self.find(watch, "stalled-progress")
        self.assertEqual(len(hits), 1, self.rules(watch))
        due = self.anchor + ride_watch.STALL_MS
        self.assertGreaterEqual(hits[0]["tsMs"], due)
        self.assertLessEqual(hits[0]["tsMs"], due + self.TICK_MS)
        self.assertIn("stationary 15m", hits[0]["summary"])

    def test_the_gap_is_reported_with_its_own_length(self):
        watch = self.replay(self.stationary_then_silent())
        hits = self.find(watch, "gps-gap")
        self.assertEqual(len(hits), 1, self.rules(watch))
        due = self.last_fix + ride_watch.GPS_GAP_MS
        self.assertGreater(hits[0]["tsMs"], due)
        self.assertLessEqual(hits[0]["tsMs"], due + self.TICK_MS)
        secs = int(re.search(r"no GPS fix for (\d+)s",
                             hits[0]["summary"]).group(1))
        self.assertTrue(60 <= secs <= 65, hits[0]["summary"])

    def test_an_arrival_closes_on_time_while_the_phone_sleeps(self):
        b = StreamBuilder().start().advance(1000).progress(leg=2, prog=99.0)
        b.advance(1000).position().action("SET_ARRIVED")
        arrived = b.t
        b.advance(48 * 60 * 1000).position()    # the phone slept 48 min
        watch = self.replay(b)
        trip = watch.ended_trips[0]
        self.assertEqual(trip.end_reason, "arrived")
        self.assertLessEqual(trip.end_ms - arrived,
                             ride_watch.ARRIVED_END_MS + self.TICK_MS)
        late = self.find(watch, "arrived-never-ended")
        self.assertEqual(len(late), 1)
        self.assertLessEqual(late[0]["tsMs"] - arrived,
                             ride_watch.ARRIVED_NEVER_ENDED_MS + self.TICK_MS)

    def test_a_long_gap_is_walked_only_so_far(self):
        b = StreamBuilder().progress(leg=0, prog=1.0)
        b.advance(3 * 24 * 3600 * 1000).progress(leg=0, prog=1.0)
        watch = quiet_watch(self.tmp)
        calls = []
        real = watch.check_timers
        watch.check_timers = lambda: calls.append(1) or real()
        path = os.path.join(self.tmp, "day.jsonl")
        with open(path, "w") as f:
            for ev in b.events:
                f.write(json.dumps(ev) + "\n")
        run_replay(path, watch=watch)
        self.assertLessEqual(
            len(calls), ride_watch.REPLAY_TICK_SPAN_MAX_MS
            // ride_watch.LIVE_TICK_MS + 10)

    def test_a_late_record_never_moves_the_clock_back(self):
        b = StreamBuilder().progress(leg=0, prog=1.0)
        b.advance(600000).progress(leg=0, prog=1.0)
        b.advance(-300000).progress(leg=0, prog=1.0)
        watch = self.replay(b)
        self.assertEqual(watch.clock_ms, T0 + 600000)


# --- 75.26b: a replayed day file is judged on the ride's clock --------------

class TestReplaySourcedPositions(RuleTestCase):
    """75.26b. A browser replay writes the ride again at 6-12x: entry `t`
    is wall time, and each fix carries `source: 'replay'` and the simulated
    clock in `timestamp` (otprr createMockPosition). The daemon read neither,
    so the 10-28 sweep file filed 14 `position-teleport` ("263 m in 1.1 s"
    was 8 sim-seconds) and 162 `action-storm` findings, all compression."""

    def replay_fix(self, b, metres, sim_ms, source="replay"):
        return b.action("UPDATE_POSITION", {
            "coords": {"latitude": b.LAT + metres * 9.0e-6,
                       "longitude": b.LON, "accuracy": 10.0},
            "source": source, "timestamp": sim_ms})

    def test_a_compressed_replay_is_not_a_teleport(self):
        """263 m per fix, 1.1 s of wall time apart, 8 s of the ride's."""
        b = StreamBuilder().start().advance(1000).progress()
        sim = T0 - 15 * 24 * 3600 * 1000        # the ride was two weeks ago
        for i in range(8):
            b.advance(1100)
            self.replay_fix(b, 263 * i, sim + 8000 * i)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "position-teleport"), [])

    def test_a_two_track_stream_in_a_replay_is_still_caught(self):
        """Judged on the fix's own clock, a recorded two-stream defect
        (09-17 `mu63yfrb-ekv1fl`: two tracks 200-310 m apart, 1 Hz) is
        still a teleport when it is replayed at 8x."""
        b = StreamBuilder().start().advance(1000).progress()
        sim = T0 - 15 * 24 * 3600 * 1000
        for i in range(4):                      # three jumps: one warn
            b.advance(125)
            self.replay_fix(b, 250 * (i % 2), sim + 1000 * i)
        watch = self.run_stream(b)
        hits = self.find(watch, "position-teleport")
        self.assertEqual(len(hits), 1)
        self.assertIn("fix timestamp", hits[0]["context"]["clock"])

    def test_a_replayed_session_files_no_action_storm(self):
        b = StreamBuilder().start().advance(1000).progress()
        self.replay_fix(b, 0, T0 - 3600 * 1000)
        for _ in range(60):
            b.advance(100).action("UPDATE_SIMULATION_PROGRESS")
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "action-storm"), [])

    def test_a_real_phone_still_storms(self):
        b = StreamBuilder().start().advance(1000).progress()
        b.position()
        for _ in range(60):
            b.advance(100).action("UPDATE_SIMULATION_PROGRESS")
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "action-storm")), 1)

    def test_a_real_phones_teleport_is_still_judged_on_t(self):
        """Only a simulated source changes the clock: a native fix whose
        `timestamp` is far behind its `t` is still judged on `t`."""
        b = StreamBuilder().start().advance(1000).progress()
        for i in range(4):
            b.advance(1000)
            self.replay_fix(b, 250 * (i % 2), T0 - 3600 * 1000 + 8000 * i,
                            source="native")
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "position-teleport")), 1)


class TestBikeEgressMissing(RuleTestCase):
    """4.1, rider-caught on the bus: "search from here never shows bike egress
    and ride to destination".

    Every ROUTING_RESPONSE payload recorded between 2026-08-27 and 2026-09-01
    is stubbed by the recorder's size cap (`{"__summary": true, "chars":
    461450}`), so there is no recorded slice this rule can run against and it
    stays inert until the payload-ladder deploy (backlog 2.1). The request
    half IS recorded, and the fixtures below use its real shape: a
    REMEMBER_SEARCH carrying `{"id", "query": {"mode": ...}}`.
    """

    SEARCH_ID = "tzk0ngv1z"

    def search(self, b, mode):
        return b.action("REMEMBER_SEARCH", {
            "id": self.SEARCH_ID,
            "query": {"mode": mode, "numItineraries": 40,
                      "routingType": "ITINERARY"}})

    def response(self, b, itineraries):
        return b.action("ROUTING_RESPONSE", {
            "index": 0, "searchId": self.SEARCH_ID,
            "response": {"plan": {"itineraries": itineraries}}})

    @staticmethod
    def itinerary(*modes):
        return {"legs": [{"mode": m, "transitLeg": m in ("BUS", "RAIL")}
                         for m in modes]}

    def ride(self, mode, itineraries):
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        self.search(b.advance(1000), mode)
        self.response(b.advance(1000), itineraries)
        b.advance(1000).stop()
        return self.run_stream(b, finalize=False)

    def test_a_bike_search_with_no_bike_egress_is_reported(self):
        watch = self.ride("BICYCLE,TRANSIT", [
            self.itinerary("WALK", "BUS", "WALK"),
            self.itinerary("BICYCLE", "BUS", "WALK"),
        ])
        found = self.find(watch, "bike-egress-missing")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")
        self.assertEqual(found[0]["context"]["transitItineraries"], 2)
        self.assertEqual(found[0]["context"]["lastLegModes"], ["WALK"])

    def test_one_bike_egress_is_enough(self):
        watch = self.ride("BICYCLE,TRANSIT", [
            self.itinerary("WALK", "BUS", "WALK"),
            self.itinerary("BICYCLE", "BUS", "BICYCLE"),
        ])
        self.assertEqual(self.find(watch, "bike-egress-missing"), [])

    def test_a_walk_search_is_none_of_this_rules_business(self):
        watch = self.ride("WALK,TRANSIT", [
            self.itinerary("WALK", "BUS", "WALK")])
        self.assertEqual(self.find(watch, "bike-egress-missing"), [])

    def test_an_all_walking_result_list_is_not_a_bike_defect(self):
        """No transit came back at all: a different, honest answer."""
        watch = self.ride("BICYCLE,TRANSIT", [self.itinerary("WALK")])
        self.assertEqual(self.find(watch, "bike-egress-missing"), [])

    def test_a_stubbed_response_says_nothing_either_way(self):
        """The state of every recorded response today. Silence, not a guess."""
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        self.search(b.advance(1000), "BICYCLE,TRANSIT")
        b.advance(1000).action("ROUTING_RESPONSE", {
            "__summary": True, "chars": 461450,
            "keys": ["index", "response", "searchId"]})
        b.advance(1000).stop()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "bike-egress-missing"), [])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0901),
                         "%s not present" % REAL_LOG_0901)
    def test_the_recorded_responses_are_all_stubbed(self):
        """Pins the reason this rule cannot fire on any ride recorded so far,
        so a later session does not mistake silence for a passing rule."""
        records = log_slice(REAL_LOG_0901, 0, 2 ** 62, {"ROUTING_RESPONSE"})
        self.assertTrue(records)
        self.assertTrue(all((r.get("payload") or {}).get("__summary")
                            for r in records))


class TestKnownInertConsoleErrors(RuleTestCase):
    """6.9 and 4.20. Confirmed inert, and between them they can consume a whole
    ride's findings budget before the wrap-up has looked at anything real."""

    CAPGO = "\U0001f534 \u2728  CapgoUpdater : Error no url or wrong format"
    # As recorded: args[0] is an Error object, so _rule_console reads its
    # `message`. 17 numbered route-marker images plus "rect" = 18 per mount.
    SPRITE_NAMES = [str(n) for n in range(1, 18)] + ["rect"]

    @staticmethod
    def sprite_arg(name):
        return {"message": 'An image named "%s" already exists.' % name,
                "name": "Error",
                "stack": "addImage@capacitor://localhost/index-h_pVk0A_.js:1233:88484"}

    def test_the_capgo_error_is_not_a_finding(self):
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).console("error", [self.CAPGO])
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "console-error"), [])

    def test_every_other_console_error_still_lands(self):
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).console("error", ["Attempt to route from null to null"])
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "console-error")), 1)

    @unittest.skipUnless(os.path.exists(REAL_LOG_0901),
                         "%s not present" % REAL_LOG_0901)
    def test_the_recorded_line_is_the_one_being_suppressed(self):
        """Matched against the record as it actually appears in the stream —
        2026-09-01 10:30:25 and 10:54:17 — not against a retyped string."""
        lines = []
        for line in open(REAL_LOG_0901):
            if "CapgoUpdater" not in line:
                continue
            obj = json.loads(line)
            args = obj.get("args") or []
            if obj.get("kind") == "console" and args:
                lines.append(str(args[0]))
        self.assertTrue(lines, "no CapgoUpdater console record on 9/1")
        for msg in lines:
            self.assertTrue(
                any(ig in msg for ig in ride_watch.CONSOLE_ERROR_IGNORE), msg)

    def test_the_sprite_burst_costs_no_findings(self):
        """4.20. One map mount, 18 DISTINCT messages — console_seen cannot
        collapse them, so before the ignore entry this was 18 findings."""
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        for name in self.SPRITE_NAMES:
            b.advance(1).console("error", [self.sprite_arg(name)])
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "console-error"), [])

    def test_the_sprite_entry_did_not_widen_to_other_already_exists_errors(self):
        """The varying image name sits mid-message, so the entry matches on the
        prefix. Prove that did not turn into "anything that already exists"."""
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).console(
            "error", [{"message": 'A source named "otp2-tiles" already exists.',
                       "name": "Error"}])
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "console-error")), 1)

    @unittest.skipUnless(os.path.exists(REAL_LOG_0831),
                         "%s not present" % REAL_LOG_0831)
    def test_the_recorded_sprite_lines_are_the_ones_being_suppressed(self):
        """Matched against the burst as it actually appears in the stream —
        2026-08-31, sessions mthw7svy-s4msqc and mthw8o2w-i8z1i6 — not against
        a retyped string."""
        msgs = set()
        for line in open(REAL_LOG_0831):
            if "already exists" not in line:
                continue
            obj = json.loads(line)
            args = obj.get("args") or []
            if obj.get("kind") != "console" or obj.get("level") != "error":
                continue
            if not args:
                continue
            arg = args[0]
            msgs.add(arg.get("message") if isinstance(arg, dict) else str(arg))
        self.assertTrue(msgs, "no sprite console record on 8/31")
        # Distinct strings are the whole problem: console_seen dedups by
        # message, so N distinct messages is N findings.
        self.assertEqual(len(msgs), 18, sorted(msgs))
        for msg in msgs:
            self.assertTrue(
                any(ig in msg for ig in ride_watch.CONSOLE_ERROR_IGNORE), msg)


class BootTestCase(RuleTestCase):
    """Boot crashes and bundle verdicts: the events that have no ride."""

    def sent(self, watch):
        return [p for p in watch.push_log if p.get("sent")]

    def suppressed(self, watch, why):
        return [p for p in watch.push_log if p.get("suppressed") == why]


class TestBootCrash(BootTestCase):
    """The 2026-09-02 white screen, as the daemon would now see it.

    Before this rule the record fell through _process untouched: `typ` is
    derived from `event` only for non-session records, and a crash beacon
    carries neither `type` nor `event`, so the whole dispatch chain missed it.
    """

    def test_a_boot_error_is_a_finding_and_a_page(self):
        b = StreamBuilder(device=DEVICE).advance(1000).boot_error()
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "boot-crash")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "page")
        self.assertEqual(hits[0]["device"], DEVICE)
        self.assertTrue(hits[0]["paged"])
        self.assertEqual(len(self.sent(watch)), 1)

    def test_the_page_names_the_message_the_bundle_and_the_href(self):
        b = StreamBuilder(device=DEVICE).advance(1000).boot_error()
        watch = self.run_stream(b, finalize=False)
        body = self.sent(watch)[0]["body"]
        self.assertIn(BUNDLE, body)
        self.assertIn("undefined is not an object", body)
        # The hash, not the origin: capacitor://localhost is the same on
        # every boot and routeLock is what killed 2026.0902.3.
        self.assertIn("#/?ui_active", body)
        self.assertNotIn("capacitor://", body)
        # Same rider-copy rules as every other push here.
        self.assertLess(len(body), 120, body)
        self.assertNotIn("!", body)

    def test_the_finding_keeps_the_whole_record_for_the_report(self):
        b = StreamBuilder(device=DEVICE).advance(1000).boot_error()
        watch = self.run_stream(b, finalize=False)
        ctx = self.find(watch, "boot-crash")[0]["context"]
        self.assertEqual(ctx["message"], BOOT_MESSAGE)
        self.assertEqual(ctx["stack"], BOOT_STACK)
        self.assertEqual(ctx["bundle"], BUNDLE)
        self.assertEqual(ctx["bundleKnownFrom"], "event")
        self.assertEqual(ctx["sinceBootMs"], 412)
        self.assertEqual(ctx["href"], BOOT_HREF)
        # Key names and sizes, which is all the client ever sends.
        self.assertEqual(ctx["storage"], BOOT_STORAGE)
        # The finding is read by the wrap-up agent, not off a lock screen, so
        # it carries the whole message and the source line — only the page
        # body is clipped to 44 characters.
        summary = self.find(watch, "boot-crash")[0]["summary"]
        self.assertIn(BOOT_MESSAGE, summary)
        self.assertIn("main.f3a9c1.js:2", summary)
        # Sub-second, in milliseconds: fmt_ms_span would round 412 to "0s".
        self.assertIn("412ms into the boot", summary)

    def test_an_unhandled_rejection_reports_the_same_way(self):
        b = StreamBuilder(device=DEVICE).advance(1000).boot_rejection()
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "boot-crash")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["context"]["kind"], "boot-rejection")
        self.assertEqual(len(self.sent(watch)), 1)

    def test_one_page_per_phone_per_thirty_minutes(self):
        """A phone that cannot start gets relaunched, and each relaunch is a
        fresh boot with a fresh three beacons. One interrupt covers them."""
        b = StreamBuilder(device=DEVICE)
        for _ in range(4):
            b.advance(5 * 60 * 1000).boot_error()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "boot-crash")), 4)
        self.assertEqual(len(self.sent(watch)), 1)
        self.assertEqual(len(self.suppressed(watch, "device-budget")), 3)

    def test_a_crash_past_the_budget_pages_again(self):
        b = StreamBuilder(device=DEVICE).advance(1000).boot_error()
        b.advance(ride_watch.BOOT_PAGE_INTERVAL_MS + 60000).boot_error()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.sent(watch)), 2)

    def test_a_second_phone_has_its_own_budget(self):
        b = StreamBuilder(device=DEVICE).advance(1000).boot_error()
        b.device = "dev-other-phone"
        b.advance(ride_watch.PUSH_MIN_INTERVAL_MS + 5000).boot_error()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.sent(watch)), 2)

    def test_a_boot_page_never_spends_the_rides_budget(self):
        """The point of the separate budget: a crash on a re-mount mid-ride
        must not cost the rider one of the two interrupts the ride has."""
        b = StreamBuilder(device=DEVICE).start().advance(1000).progress(stops=5)
        b.advance(1000).riding(trip_id="1:100")
        b.advance(ride_watch.PUSH_MIN_INTERVAL_MS + 5000).boot_error()
        b.advance(ride_watch.PUSH_MIN_INTERVAL_MS + 5000).riding(
            trip_id="1:200")                                   # riding-flip
        b.advance(ride_watch.PUSH_MIN_INTERVAL_MS + 5000).riding(
            trip_id="1:300")                                   # riding-flip
        # A page is held for the coalescing window and sent by the next
        # event's check_timers, so the last one needs a tick after it.
        b.advance(ride_watch.PUSH_MIN_INTERVAL_MS + 5000).progress(stops=5)
        watch = self.run_stream(b, finalize=False)
        trip = watch.trips[SESSION]
        # Two ride pages, exactly the ride's cap, plus the boot page on top.
        self.assertEqual(trip.pages_sent, ride_watch.MAX_PAGES_PER_TRIP)
        self.assertEqual(len(self.sent(watch)), 3)
        kinds = sorted(p["kind"] for p in self.sent(watch))
        self.assertEqual(kinds, ["boot-crash", "page", "page"])

    def test_a_crash_during_a_ride_reaches_that_rides_ledger(self):
        thread = StubThread()
        b = StreamBuilder(device=DEVICE).start().advance(1000).progress(stops=5)
        b.advance(1000).boot_error()
        watch = self.run_stream(b, finalize=False, thread=thread)
        trip = watch.trips[SESSION]
        self.assertEqual([f["rule"] for f in trip.findings], ["boot-crash"])
        ledger = read_text(watch._findings_path(trip))
        self.assertIn("boot-crash", ledger)
        # ...and the console hears about it like any other finding.
        self.assertTrue(any("boot-crash" in line for line in thread.lines()))

    def test_a_crash_with_no_ride_still_lands_in_a_ledger(self):
        """There is no trip, so the record goes to the file a ride under this
        session id WOULD have used — where the report will find it."""
        b = StreamBuilder(device=DEVICE).advance(1000).boot_error()
        watch = self.run_stream(b, finalize=False)
        path = watch._findings_path_for(ride_watch.fmt_date(T0 + 1000), SESSION)
        rows = [json.loads(x) for x in read_text(path).splitlines() if x]
        self.assertEqual([r["rule"] for r in rows], ["boot-crash"])
        # Persisted only once the paging verdict was known, like every other
        # page finding in this file — never left as "pending".
        self.assertIs(rows[0]["paged"], True)

    def test_a_crash_in_the_first_tick_falls_back_to_the_known_bundle(self):
        """noteBundleVersion resolves from a promise, so a throw in the first
        tick genuinely carries no bundle. The phone told us one at start."""
        b = StreamBuilder(device=DEVICE).bundle().advance(200)
        b.boot_error(bundle=None, since_ms=180)
        watch = self.run_stream(b, finalize=False)
        ctx = self.find(watch, "boot-crash")[0]["context"]
        self.assertEqual(ctx["bundle"], BUNDLE)
        self.assertEqual(ctx["bundleKnownFrom"], "device")
        self.assertIn(BUNDLE, self.sent(watch)[0]["body"])

    def test_a_crash_on_a_phone_we_know_nothing_about_still_pages(self):
        b = StreamBuilder(device=DEVICE).advance(1000).boot_error(bundle=None)
        watch = self.run_stream(b, finalize=False)
        ctx = self.find(watch, "boot-crash")[0]["context"]
        self.assertIsNone(ctx["bundle"])
        self.assertIsNone(ctx["bundleKnownFrom"])
        self.assertEqual(len(self.sent(watch)), 1)
        self.assertIn("App crashed on boot", self.sent(watch)[0]["body"])

    def test_the_crash_shows_up_on_current_ride_md(self):
        b = StreamBuilder(device=DEVICE).advance(1000).boot_error()
        watch = self.run_stream(b, finalize=False)
        watch.write_status(force=True)
        status = read_text(os.path.join(self.tmp, "current-ride.md"))
        self.assertIn("## App boot health", status)
        self.assertIn("boot-crash", status)
        self.assertIn(BUNDLE, status)
        self.assertIn("[paged]", status)

    def test_a_crash_never_opens_or_ends_a_trip(self):
        b = StreamBuilder(device=DEVICE).advance(1000).boot_error()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.trips, {})
        self.assertEqual(watch.ended_trips, [])


class TestBundleHealth(BootTestCase):
    """confirmBundleHealthyWhenStable's verdict (otprr native-updates.ts)."""

    def test_a_withheld_verdict_pages_and_names_the_bundle(self):
        b = StreamBuilder(device=DEVICE).bundle().advance(5000)
        b.bundle_health(confirmed=False, reason="not-rendered")
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "bundle-health")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "page")
        self.assertEqual(hits[0]["context"]["reason"], "not-rendered")
        body = self.sent(watch)[0]["body"]
        self.assertIn(BUNDLE, body)
        self.assertIn("not-rendered", body)
        self.assertLess(len(body), 120, body)

    def test_a_confirmed_verdict_is_info_and_never_pages(self):
        b = StreamBuilder(device=DEVICE).bundle().advance(5000).bundle_health()
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "bundle-health")
        self.assertEqual([h["severity"] for h in hits], ["info"])
        self.assertEqual(watch.push_log, [])

    def test_the_withheld_verdict_shares_the_crashs_budget(self):
        """A boot error and the verdict it produces five seconds later are one
        incident. The rider is told once."""
        b = StreamBuilder(device=DEVICE).bundle().advance(400).boot_error()
        b.advance(5000).bundle_health(confirmed=False, reason="boot-error")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "boot-crash")), 1)
        self.assertEqual(len(self.find(watch, "bundle-health")), 1)
        self.assertEqual(len(self.sent(watch)), 1)
        self.assertEqual(self.sent(watch)[0]["kind"], "boot-crash")
        self.assertEqual(len(self.suppressed(watch, "device-budget")), 1)

    def test_a_confirmed_verdict_after_a_crash_page_says_it_came_back(self):
        b = StreamBuilder(device=DEVICE).bundle().advance(400).boot_error()
        # The rider relaunches; the shell has rolled back, and this time the
        # gate confirms.
        b.advance(10 * 60 * 1000).bundle(version="2026.0902.4")
        b.advance(5000).bundle_health()
        watch = self.run_stream(b, finalize=False)
        bodies = [p["body"] for p in self.sent(watch)]
        self.assertEqual(len(bodies), 2)
        self.assertIn("App came back on 2026.0902.4", bodies[1])

    def test_the_app_came_back_is_said_once(self):
        b = StreamBuilder(device=DEVICE).bundle().advance(400).boot_error()
        for _ in range(3):
            b.advance(10 * 60 * 1000).bundle_health()
        watch = self.run_stream(b, finalize=False)
        recovery = [p for p in self.sent(watch) if p["kind"] == "boot-recovery"]
        self.assertEqual(len(recovery), 1)

    def test_a_healthy_boot_an_hour_later_says_nothing(self):
        b = StreamBuilder(device=DEVICE).bundle().advance(400).boot_error()
        b.advance(ride_watch.BOOT_RECOVERY_WINDOW_MS + 60000).bundle_health()
        watch = self.run_stream(b, finalize=False)
        recovery = [p for p in self.sent(watch) if p["kind"] == "boot-recovery"]
        self.assertEqual(recovery, [])

    def test_a_confirmed_verdict_with_no_prior_crash_says_nothing(self):
        b = StreamBuilder(device=DEVICE).bundle().advance(5000).bundle_health()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.push_log, [])

    def test_a_fresh_crash_re_arms_the_came_back_page(self):
        b = StreamBuilder(device=DEVICE).bundle().advance(400).boot_error()
        b.advance(10 * 60 * 1000).bundle_health()               # came back
        b.advance(ride_watch.BOOT_PAGE_INTERVAL_MS + 60000).boot_error()
        b.advance(10 * 60 * 1000).bundle_health()               # came back again
        watch = self.run_stream(b, finalize=False)
        recovery = [p for p in self.sent(watch) if p["kind"] == "boot-recovery"]
        self.assertEqual(len(recovery), 2)


class TestRecoveryVersusRidePage(BootTestCase):
    """17.21: the "App came back" line must not outrun a ride's own page.

    2026-09-15 ride A. The crash page went out 15:18:11; its follow-up was
    rate-limited 14 s later, so the ack stayed unset and re-armed on every
    `confirmed` verdict for the hour. It finally sent on the 15:47:16 verdict
    — 29 minutes on, mid-ride — and took the global slot from a
    `session-restart-while-aboard` page buffered at 15:47:11 and still 10 s
    inside its coalescing window. Two pushes about one relaunch, and the
    rider was to get the one that says less, out of a budget of two.

    Measured, not inferred: the day file's `recv` puts the relaunch batch
    3.22 s and the verdict batch 1.05 s behind their own clocks, so on the
    wire the page is buffered at 15:47:15.0, flushes at 15:47:30.0, and this
    line sends at 15:47:17.9 — 12.1 s ahead of the flush, against a 120 s
    rate limit. No spacing saves it; the ordering is what is wrong.
    """

    def aboard(self, b, session=SESSION):
        """A rider on the bus, as the rule requires."""
        b.start().advance(1000).progress(leg=1, stops=5)
        b.advance(1000).riding().vehicle_match()
        return b

    def ride_a(self):
        """The 09-15 sequence: crash, ride, relaunch aboard, healthy verdict."""
        b = StreamBuilder(device=DEVICE).bundle().advance(400).boot_error()
        b.advance(29 * 60 * 1000)
        self.aboard(b)
        b.advance(60000)._envelope(kind="session", event="resumed-session")
        b.advance(5000).bundle_health()             # 15:47:16, the boot verdict
        # The coalescing window closes and the tick flushes the page.
        b.advance(20000).progress(leg=1, stops=5)
        return b

    def test_the_relaunch_page_gets_the_slot_not_the_recovery_line(self):
        """Fails on 754ed18: sent is [boot-crash, boot-recovery] there and the
        page is dropped with suppressed == "rate-limit"."""
        watch = self.run_stream(self.ride_a(), finalize=False)
        self.assertEqual([p["kind"] for p in self.sent(watch)],
                         ["boot-crash", "page"])
        self.assertIn("The app restarted while you were on",
                      self.sent(watch)[1]["body"])
        self.assertEqual(self.suppressed(watch, "rate-limit"), [])

    def test_the_dropped_recovery_line_leaves_a_row_saying_why(self):
        """A decision with no push_log row is one the wrap-up cannot read."""
        watch = self.run_stream(self.ride_a(), finalize=False)
        rows = self.suppressed(watch, "collapsed-into-session-restart")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "boot-recovery")
        self.assertIn("App came back", rows[0]["body"])

    def test_the_collapsed_line_is_not_retried_after_the_ride(self):
        """Collapsed means spent: the ride page said the app is back, so a
        later verdict must not say it again half an hour on."""
        b = self.ride_a()
        b.advance(2 * 60 * 1000).stop()
        b.advance(60000).bundle_health()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(
            [p for p in self.sent(watch) if p["kind"] == "boot-recovery"], [])

    def test_an_unrelated_page_mid_window_only_defers_the_line(self):
        """A page about something else is not the same news, so the recovery
        waits for its next verdict rather than being collapsed into it."""
        b = StreamBuilder(device=DEVICE).bundle().advance(400).boot_error()
        b.advance(29 * 60 * 1000).start().advance(1000).progress(leg=1, stops=6)
        b.advance(1000).riding(trip_id="1:100")
        b.advance(1000).riding(trip_id="1:222")    # riding-flip, buffered
        b.advance(5000).bundle_health()            # lands mid-window
        b.advance(20000).progress(leg=1, stops=6)  # window closes, page sends
        watch = self.run_stream(b, finalize=False)
        self.assertEqual([p["kind"] for p in self.sent(watch)],
                         ["boot-crash", "page"])
        self.assertEqual(len(self.suppressed(watch, "ride-page-waiting")), 1)
        self.assertEqual(self.suppressed(watch, "collapsed-into-session-restart"),
                         [])

    def test_a_deferred_line_still_gets_its_next_verdict(self):
        """The ack is left unset on purpose: deferring must not silence it."""
        b = StreamBuilder(device=DEVICE).bundle().advance(400).boot_error()
        b.advance(29 * 60 * 1000).start().advance(1000).progress(leg=1, stops=6)
        b.advance(1000).riding(trip_id="1:100")
        b.advance(1000).riding(trip_id="1:222")
        b.advance(5000).bundle_health()            # deferred
        b.advance(20000).progress(leg=1, stops=6)  # the page goes out
        b.advance(4 * 60 * 1000).bundle_health()   # past the rate limit
        watch = self.run_stream(b, finalize=False)
        self.assertEqual([p["kind"] for p in self.sent(watch)],
                         ["boot-crash", "page", "boot-recovery"])

    def test_a_relaunch_before_the_crash_does_not_collapse_it(self):
        """A relaunch page that predates the crash says nothing about whether
        the app came back from it."""
        b = StreamBuilder(device=DEVICE).bundle()
        self.aboard(b)
        b.advance(60000)._envelope(kind="session", event="resumed-session")
        b.advance(20000).progress(leg=1, stops=5)  # the relaunch page goes out
        b.advance(4 * 60 * 1000).boot_error()      # the crash comes after it
        b.advance(4 * 60 * 1000).bundle_health()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual([p["kind"] for p in self.sent(watch)],
                         ["page", "boot-crash", "boot-recovery"])

    def test_another_phones_relaunch_does_not_collapse_this_ones(self):
        """Two phones, and only one of them crashed."""
        other = "dev-other-phone"
        b = StreamBuilder(device=DEVICE).bundle().advance(400).boot_error()
        # Five minutes on, so the other phone's page is not merely losing to
        # the crash push's own 120 s rate limit.
        b2 = StreamBuilder(session="other-session", t=b.t + 5 * 60 * 1000,
                           device=other).bundle()
        self.aboard(b2)
        b2.advance(60000)._envelope(kind="session", event="resumed-session")
        b2.advance(20000).progress(leg=1, stops=5)   # its page goes out
        b2.advance(4 * 60 * 1000).bundle_health(reason="confirmed")
        watch = quiet_watch(self.tmp)
        for ev in sorted(b.events + b2.events, key=lambda e: e["t"]):
            watch.process(ev)
        # The other phone's ride paged, and DEVICE's crash is still unclosed.
        kinds = [p["kind"] for p in self.sent(watch)]
        self.assertEqual(kinds, ["boot-crash", "page"])
        b.t = b2.t + 60000
        b.bundle_health()
        watch.process(b.events[-1])
        self.assertEqual([p["kind"] for p in self.sent(watch)],
                         ["boot-crash", "page", "boot-recovery"])


class TestBundleBookkeeping(BootTestCase):
    """Which bundle a ride ran on. The `bundle` session event has been in the
    stream since the OTA lane shipped and was ignored for the same reason the
    crash beacons were."""

    def test_the_bundle_event_is_recorded_against_the_phone(self):
        b = StreamBuilder(device=DEVICE).bundle()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.device_bundles[DEVICE]["version"], BUNDLE)
        self.assertEqual(watch.device_bundles[DEVICE]["native"], NATIVE)

    def test_a_ride_names_the_bundle_it_ran_on(self):
        b = StreamBuilder(device=DEVICE).bundle().advance(1000)
        b.start().advance(1000).progress(stops=6, prog=20.0)
        # One finding, so the ride gets a report request to name it in.
        b.advance(1000).progress(stops=1, prog=21.0)
        b.advance(1000).stop()
        watch = self.run_stream(b, finalize=False)
        trip = watch.ended_trips[0]
        self.assertEqual(trip.bundle, BUNDLE)
        self.assertEqual(trip.bundle_native, NATIVE)
        req = json.loads(read_text(report_requests(self.tmp)[0]))
        self.assertEqual(req["bundle"], BUNDLE)
        self.assertEqual(req["bundleNative"], NATIVE)

    def test_a_ride_with_no_bundle_event_says_unknown(self):
        b = StreamBuilder(device=DEVICE).start().advance(1000).progress(stops=5)
        watch = self.run_stream(b, finalize=False)
        trip = watch.trips[SESSION]
        self.assertIsNone(trip.bundle)
        lines = watch._trip_state_lines(trip, watch.now_ms())
        self.assertIn("- Bundle: unknown", lines)

    def test_the_bundle_line_reaches_the_status_file(self):
        b = StreamBuilder(device=DEVICE).bundle().advance(1000)
        b.start().advance(1000).progress(stops=5)
        watch = self.run_stream(b, finalize=False)
        watch.write_status(force=True)
        status = read_text(os.path.join(self.tmp, "current-ride.md"))
        self.assertIn("- Bundle: %s (native %s)" % (BUNDLE, NATIVE), status)

    def test_a_bundle_swapped_under_a_live_ride_updates_the_trip(self):
        b = StreamBuilder(device=DEVICE).bundle().advance(1000)
        b.start().advance(1000).progress(stops=5)
        b.advance(1000).bundle(version="2026.0902.6")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.trips[SESSION].bundle, "2026.0902.6")

    def test_a_crash_teaches_the_daemon_the_bundle(self):
        b = StreamBuilder(device=DEVICE).advance(1000).boot_error()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.device_bundles[DEVICE]["version"], BUNDLE)

    def test_the_bundle_event_does_not_make_the_next_ride_a_remount(self):
        """device_sessions is what tells `resumed-trip` an app re-mount from a
        daemon restart. A bundle event lands on EVERY app start, so recording
        a session id from one would relabel every first adopted ride."""
        b = StreamBuilder(device=DEVICE).bundle().advance(1000)
        b.progress(stops=5)                     # adopted, no START_GO_MODE
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "resumed-trip")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "info")
        self.assertEqual(hits[0]["context"]["cause"], "daemon-started-mid-ride")

    def test_the_bundle_survives_a_daemon_restart(self):
        b = StreamBuilder(device=DEVICE).bundle()
        self.run_stream(b, finalize=False)
        restarted = quiet_watch(self.tmp)
        self.assertEqual(restarted.device_bundles[DEVICE]["version"], BUNDLE)

    def test_the_boot_page_budget_survives_a_daemon_restart(self):
        b = StreamBuilder(device=DEVICE).advance(1000).boot_error()
        self.run_stream(b, finalize=False)
        restarted = quiet_watch(self.tmp)
        b2 = StreamBuilder(device=DEVICE).advance(5 * 60 * 1000).boot_error()
        for ev in b2.events:
            restarted.process(ev)
        self.assertEqual([p for p in restarted.push_log if p.get("sent")], [])
        self.assertEqual(len(self.suppressed(restarted, "device-budget")), 1)


# --- wake-lock-denied -------------------------------------------------------

REAL_LOG_0904 = real_log("debug-2026-09-04.jsonl")
# The 2026-09-04 ride, session mtn4ui3s-xfjx8m: START_GO_MODE at 10:52:51 and
# the last of the four refusals at 11:05:16.
RIDE_0904_SESSION = "mtn4ui3s-xfjx8m"
RIDE_0904_START_MS = 1788537171672
RIDE_0904_LAST_WAKE_MS = 1788537916290

# Verbatim from ~/otp-debug-logs/debug-2026-09-04.jsonl (entry
# mtn4ui3s-xfjx8m.mtn53eer-6ssi0g-h). The DOMException is its own array
# element, already serialised by the client's console shim, which is why the
# rule matches a prefix on args[0] and reads name/message off args[1].
WAKE_LOCK_ARGS = ["Wake lock request failed:",
                  {"message": "Permission was denied",
                   "name": "NotAllowedError", "stack": ""}]


class TestWakeLockDenied(RuleTestCase):
    """8.8: the screen wake lock is refused on every launch inside WKWebView.

    Three rides carry it (2026-08-31, and 2026-09-04 four times) and not one
    of them reached its report with a finding, because `_rule_console` reads
    `level == "error"` and the client logs this at `warn`. A rider whose
    screen sleeps mid-navigation loses the map and the turn cards.
    """

    def test_one_launch_of_refusals_is_one_warn_finding(self):
        """The real spacing: two denials 5 s apart, then 5 m 35 s, then two more.

        1788537576819 / 1788537581821 (the 10:59:36 relaunch) and
        1788537911288 / 1788537916290 (the 11:05:11 one). Two launches, two
        findings, two denials each — not four findings, and not one.
        """
        b = StreamBuilder().start().advance(1000).progress()
        b.advance(60 * 1000).console("warn", WAKE_LOCK_ARGS)
        b.advance(5 * 1000).console("warn", WAKE_LOCK_ARGS)
        b.advance(5 * 60 * 1000 + 35 * 1000).console("warn", WAKE_LOCK_ARGS)
        b.advance(5 * 1000).console("warn", WAKE_LOCK_ARGS)
        b.advance(60 * 1000).progress()
        watch = self.run_stream(b)
        hits = self.find(watch, "wake-lock-denied")
        self.assertEqual(len(hits), 2, [h["summary"] for h in hits])
        for hit in hits:
            self.assertEqual(hit["severity"], "warn")
            self.assertEqual(hit["context"]["count"], 2)
            self.assertEqual(hit["context"]["errorName"], "NotAllowedError")
            self.assertEqual(hit["context"]["errorMessage"],
                             "Permission was denied")
            self.assertIn("2x", hit["summary"])
            self.assertIn("NotAllowedError", hit["summary"])
        self.assertEqual([h["context"]["launchesDeniedThisRide"] for h in hits],
                         [1, 2])

    def test_the_whole_retry_ladder_is_still_one_finding(self):
        """otprr retries 4 times, 5 s apart, per return to visibility.

        Five warns out of one launch must not be five findings; the count is
        what says how hard the shell refused.
        """
        b = StreamBuilder().start().advance(1000).progress()
        b.advance(60 * 1000).console("warn", WAKE_LOCK_ARGS)
        for _ in range(4):
            b.advance(5 * 1000).console("warn", WAKE_LOCK_ARGS)
        b.advance(60 * 1000).progress()
        watch = self.run_stream(b)
        hits = self.find(watch, "wake-lock-denied")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["context"]["count"], 5)

    def test_a_refusal_at_the_very_end_of_a_ride_still_lands(self):
        """The burst is emitted when it goes quiet — and a ride ending is
        quiet. Without the force-flush in _end_trip the last launch's
        refusals would die with the trip."""
        b = StreamBuilder().start().advance(1000).progress()
        b.advance(60 * 1000).console("warn", WAKE_LOCK_ARGS)
        b.advance(2 * 1000).stop()
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "wake-lock-denied")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["context"]["count"], 1)

    def test_a_ride_without_the_warn_is_silent(self):
        """The control. Ordinary console traffic — a warn that is not this
        one, and an error that is — must not produce a wake-lock finding."""
        b = StreamBuilder().start().advance(1000).progress()
        b.advance(1000).console("warn", ["Deprecation: something upstream"])
        b.advance(1000).console("error", ["boom happened"])
        b.advance(60 * 1000).progress()
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "wake-lock-denied"), [])

    def test_the_refusal_never_costs_the_rider_a_page(self):
        """warn, not page: it fires on every iOS launch, and a ride has two
        interrupts to spend on things the rider can act on this minute."""
        b = StreamBuilder().start().advance(1000).progress()
        for _ in range(3):
            b.advance(60 * 1000).console("warn", WAKE_LOCK_ARGS)
        b.advance(60 * 1000).progress()
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "wake-lock-denied")), 3)
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0904),
                         "%s not present" % REAL_LOG_0904)
    def test_the_real_0904_ride_fires_once_per_relaunch(self):
        """Replay the ride's own records: one finding per relaunch, two each."""
        tmp = tempfile.mkdtemp(prefix="ride-watch-wakelock-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch = quiet_watch(tmp)
        records = []
        with open(REAL_LOG_0904) as fh:
            for line in fh:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get("session") != RIDE_0904_SESSION:
                    continue
                t = obj.get("t") or 0
                if not (RIDE_0904_START_MS <= t <= RIDE_0904_LAST_WAKE_MS):
                    continue
                if (obj.get("type") == "START_GO_MODE"
                        or obj.get("kind") == "console"):
                    records.append(obj)
        warns = [r for r in records
                 if r.get("level") == "warn"
                 and (r.get("args") or [""])[0] == "Wake lock request failed:"]
        self.assertEqual(len(warns), 4, "the 09-04 log should carry four")
        for obj in records:
            watch.process(obj)
        watch.finalize_replay()
        hits = self.find(watch, "wake-lock-denied")
        self.assertEqual(len(hits), 2, [h["summary"] for h in hits])
        self.assertEqual([h["context"]["count"] for h in hits], [2, 2])
        self.assertEqual([h["tsMs"] for h in hits],
                         [1788537576819, 1788537911288])
        self.assertEqual({h["context"]["errorName"] for h in hits},
                         {"NotAllowedError"})



# --- panel-torn-down --------------------------------------------------------

# The 15:04 ride of 2026-09-04, in the same day's log as the wake-lock one.
# The rider opened the new settings tab three times and was thrown off it
# three times; the ride's report carried five records and all five were rider
# notes, because no rule in ride_watch.py read the router at all (Tier 9.5).
RIDE_M2VPEY_SESSION = "mtndpstb-m2vpey"
RIDE_M2VPEY_FIRST_MS = 1788552058720   # the mount's own LOCATION_CHANGE
RIDE_M2VPEY_LAST_MS = 1788552371595    # the last record of the 15:06 teardown
# LOCATION_CHANGE off /settings at 15:01:34.972, 15:01:41.002 and 15:06:11.587.
RIDE_M2VPEY_TEARDOWNS = (1788552094972, 1788552101002, 1788552371587)


class TestPanelTornDown(RuleTestCase):
    """9.5: a settings/detail screen torn down by the rider's own edit.

    The mechanism is 9.1 (otprr): the settings screen calls
    setRoutingPreferences with no options, the replan pushes the router, and
    the /settings route unmounts mid-drag. This rule does not fix it — it is
    the watcher finally being able to SEE it, which on 09-04 it could not.
    """

    def test_a_teardown_inside_a_trip_is_one_warn(self):
        b = StreamBuilder(device=DEVICE).start().advance(1000).progress()
        b.advance(30 * 1000).location("/settings")
        b.advance(6 * 1000).query_param(
            {"routingPreferences": {"bikeSpeed": 5.5}})
        b.advance(20).location("/")
        b.advance(2 * 1000).stop()
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "panel-torn-down")
        self.assertEqual(len(hits), 1, [h["summary"] for h in hits])
        hit = hits[0]
        self.assertEqual(hit["severity"], "warn")
        self.assertEqual(hit["context"]["count"], 1)
        self.assertEqual(hit["context"]["panelPaths"], ["/settings"])
        self.assertEqual(hit["context"]["toPaths"], ["/"])
        self.assertEqual(hit["context"]["queryKeys"], ["routingPreferences"])
        self.assertEqual(hit["context"]["gapsMs"], [20])
        self.assertTrue(hit["context"]["duringTrip"])
        self.assertFalse(hit["context"]["outsideTrip"])
        self.assertIn("/settings", hit["summary"])
        self.assertIn("1x", hit["summary"])

    def test_a_teardown_outside_any_trip_still_lands(self):
        """Two of the three real ones happened before START_GO_MODE. A rule
        hung off the Trip would have seen one of three."""
        b = StreamBuilder(device=DEVICE)
        b.location("/", first=True)
        b.advance(20 * 1000).location("/settings")
        b.advance(5 * 1000).query_param(
            {"routingPreferences": {"bikeSpeed": 5.5}})
        b.advance(8).location("/")
        watch = self.run_stream(b)
        hits = self.find(watch, "panel-torn-down")
        self.assertEqual(len(hits), 1, [h["summary"] for h in hits])
        self.assertEqual(watch.trips, {})
        self.assertTrue(hits[0]["context"]["outsideTrip"])
        self.assertFalse(hits[0]["context"]["duringTrip"])
        # ...and it reaches the same per-day ledger the ride under that
        # session id would have used, so a report can still find it.
        ledger = os.path.join(self.tmp, "%s-%s.findings.jsonl"
                              % (ride_watch.fmt_date(hits[0]["tsMs"]), SESSION))
        self.assertIn("panel-torn-down", read_text(ledger))
        # Not the "App boot health" section of current-ride.md: a settings
        # screen closing is not the app failing to start.
        self.assertEqual(watch.boot_events, [])

    def test_a_burst_across_the_start_of_the_ride_is_one_finding(self):
        """The 09-04 shape, synthesised: two teardowns on the search form,
        START_GO_MODE, then a third. One episode, count 3."""
        b = StreamBuilder(device=DEVICE)
        b.location("/", first=True)
        for _ in range(2):
            b.advance(10 * 1000).location("/settings")
            b.advance(6 * 1000).query_param(
                {"routingPreferences": {"bikeSpeed": 5.5}})
            b.advance(10).location("/")
        b.advance(3 * 60 * 1000).start()
        b.advance(1000).progress()
        b.advance(2 * 60 * 1000).location("/settings")
        b.advance(7 * 1000).query_param(
            {"routingPreferences": {"bikeSpeed": 6}})
        b.advance(26).location("/")
        b.advance(3 * 1000).stop()
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "panel-torn-down")
        self.assertEqual(len(hits), 1, [h["summary"] for h in hits])
        self.assertEqual(hits[0]["context"]["count"], 3)
        self.assertEqual(hits[0]["context"]["gapsMs"], [10, 10, 26])
        self.assertTrue(hits[0]["context"]["outsideTrip"])
        self.assertTrue(hits[0]["context"]["duringTrip"])
        self.assertIn("3x", hits[0]["summary"])
        # Filed on the ride it ended inside, so the report request counts it.
        self.assertEqual(len(watch.ended_trips), 1)
        self.assertIn("panel-torn-down",
                      [f["rule"] for f in watch.ended_trips[0].findings])

    def test_a_second_sitting_is_its_own_finding(self):
        """Beyond PANEL_TEARDOWN_QUIET_MS the rider came back to the screen
        later; that is a second episode, not a longer one."""
        b = StreamBuilder(device=DEVICE).start().advance(1000).progress()
        for _ in range(2):
            b.advance(11 * 60 * 1000).location("/settings")
            b.advance(4 * 1000).query_param(
                {"routingPreferences": {"bikeSpeed": 5.5}})
            b.advance(12).location("/")
        b.advance(2 * 1000).stop()
        watch = self.run_stream(b, finalize=False)
        hits = self.find(watch, "panel-torn-down")
        self.assertEqual(len(hits), 2, [h["summary"] for h in hits])
        self.assertEqual([h["context"]["count"] for h in hits], [1, 1])

    def test_an_ordinary_search_from_the_form_is_silent(self):
        """The control that matters most: `/` -> SET_QUERY_PARAM -> `/` is
        every search the app has ever run, and it must never fire."""
        b = StreamBuilder(device=DEVICE)
        b.location("/", first=True)
        b.advance(6 * 1000).query_param({"time": "15:01"})
        b.advance(900).query_param({"from": {"lat": 44.8, "lon": -93.3},
                                    "to": {"lat": 44.9, "lon": -93.2},
                                    "time": "15:01"})
        b.advance(60).location("/")
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "panel-torn-down"), [])

    def test_the_checkbox_path_is_silent(self):
        """8.9's checkboxes go through setTurnCueDefault, not the routing
        path: on 09-04 SET_TURN_CUE_DEFAULT fired twice on /settings at
        15:06:07 and :08 and the screen stayed put. No query change, no
        navigation, nothing to report."""
        b = StreamBuilder(device=DEVICE).start().advance(1000).progress()
        b.advance(30 * 1000).location("/settings")
        b.advance(3 * 1000).action("SET_TURN_CUE_DEFAULT", True)
        b.advance(1700).action("SET_TURN_CUE_DEFAULT", False)
        b.advance(60 * 1000).progress()
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "panel-torn-down"), [])

    def test_the_rider_leaving_the_screen_themselves_is_silent(self):
        """A back-tap off /settings looks identical in the record — same
        pathname, same "POP" — and is told apart only by there being no query
        change in the half second before it."""
        b = StreamBuilder(device=DEVICE).start().advance(1000).progress()
        b.advance(10 * 1000).query_param({"time": "15:01"})
        b.advance(20 * 1000).location("/settings")
        b.advance(30 * 1000).location("/")
        b.advance(60 * 1000).progress()
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "panel-torn-down"), [])

    def test_a_query_key_the_app_owns_is_silent(self):
        """`wheelchair` is applied from the saved accessibility default
        (user.js:302), not moved by the rider."""
        b = StreamBuilder(device=DEVICE).start().advance(1000).progress()
        b.advance(30 * 1000).location("/settings")
        b.advance(4 * 1000).query_param({"wheelchair": True})
        b.advance(15).location("/")
        b.advance(60 * 1000).progress()
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "panel-torn-down"), [])

    def test_going_deeper_into_a_panel_is_not_a_teardown(self):
        b = StreamBuilder(device=DEVICE)
        b.location("/places", first=False)
        b.advance(4 * 1000).query_param({"to": {"lat": 44.9, "lon": -93.2}})
        b.advance(15).location("/places/new")
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "panel-torn-down"), [])

    def test_the_stop_viewer_is_not_a_panel(self):
        """`/schedule/:id` renders inside the map screen
        (webapp-routes.js `shouldRenderWebApp: true`), and searching from a
        stop lands the rider back on `/` by design."""
        b = StreamBuilder(device=DEVICE)
        b.location("/schedule/1:56")
        b.advance(4 * 1000).query_param({"to": {"lat": 44.9, "lon": -93.2}})
        b.advance(15).location("/")
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "panel-torn-down"), [])

    def test_a_slow_navigation_is_not_attributed_to_the_edit(self):
        """Past PANEL_TEARDOWN_WINDOW_MS the two are unrelated events."""
        b = StreamBuilder(device=DEVICE)
        b.location("/settings")
        b.advance(4 * 1000).query_param(
            {"routingPreferences": {"bikeSpeed": 6}})
        b.advance(ride_watch.PANEL_TEARDOWN_WINDOW_MS + 1).location("/")
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "panel-torn-down"), [])

    def test_a_summarised_query_payload_still_counts(self):
        """An oversized SET_QUERY_PARAM reaches the sink as
        `{"__summary": true, "chars": N, "keys": [...]}` — the key names
        survive, and the key names are all this rule needs."""
        b = StreamBuilder(device=DEVICE)
        b.location("/settings")
        b.advance(4 * 1000).query_param(
            {"__summary": True, "chars": 11640,
             "keys": ["from", "to", "date", "time", "routingPreferences"]})
        b.advance(12).location("/")
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "panel-torn-down")), 1)

    def test_it_never_costs_the_rider_a_page(self):
        """The rider is looking straight at the screen that vanished."""
        b = StreamBuilder(device=DEVICE).start().advance(1000).progress()
        for _ in range(3):
            b.advance(30 * 1000).location("/settings")
            b.advance(4 * 1000).query_param(
                {"routingPreferences": {"bikeSpeed": 5.5}})
            b.advance(9).location("/")
        b.advance(2 * 1000).stop()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "panel-torn-down")), 1)
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0904),
                         "%s not present" % REAL_LOG_0904)
    def test_the_real_1504_ride_reports_all_three(self):
        """Replay the ride's own records. Three teardowns, one finding.

        Against the unfixed daemon this class is the whole of 9.5: every
        assertion below was zero.
        """
        tmp = tempfile.mkdtemp(prefix="ride-watch-panel-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch = quiet_watch(tmp)
        keep = ("START_GO_MODE", "STOP_GO_MODE", "SET_QUERY_PARAM",
                "@@router/LOCATION_CHANGE", "SET_TURN_CUE_DEFAULT",
                "UPDATE_PROGRESS")
        records = []
        with open(REAL_LOG_0904) as fh:
            for line in fh:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get("session") != RIDE_M2VPEY_SESSION:
                    continue
                t = obj.get("t") or 0
                if not (RIDE_M2VPEY_FIRST_MS <= t <= RIDE_M2VPEY_LAST_MS):
                    continue
                if obj.get("type") in keep:
                    records.append(obj)
        changes = [r for r in records
                   if r.get("type") == "@@router/LOCATION_CHANGE"]
        self.assertEqual(len(changes), 13, "the 09-04 session carries 13")
        for obj in records:
            watch.process(obj)
        watch.finalize_replay()
        hits = self.find(watch, "panel-torn-down")
        self.assertEqual(len(hits), 1, [h["summary"] for h in hits])
        hit = hits[0]
        self.assertEqual(hit["severity"], "warn")
        self.assertEqual(hit["context"]["count"], 3)
        self.assertEqual(hit["tsMs"], RIDE_M2VPEY_TEARDOWNS[0])
        self.assertEqual(hit["context"]["lastMs"], RIDE_M2VPEY_TEARDOWNS[-1])
        self.assertEqual(hit["context"]["panelPaths"], ["/settings"])
        self.assertEqual(hit["context"]["toPaths"], ["/"])
        self.assertEqual(hit["context"]["queryKeys"], ["routingPreferences"])
        # The synchronous push: 8 ms, 11 ms and 26 ms after the last slider
        # notch registered — two orders of magnitude inside the 500 ms window.
        self.assertEqual(hit["context"]["gapsMs"], [8, 11, 26])
        # Both sides of START_GO_MODE (15:04:04) — which is what says the
        # defect belongs to the settings screen and not to Go Mode.
        self.assertTrue(hit["context"]["outsideTrip"])
        self.assertTrue(hit["context"]["duringTrip"])
        # ...and it cost the rider none of their two interrupts.
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])



# --- the 2026-09-13 Green Line ride (15.7) -----------------------------------
# Four rules and a ride window, all from one hour in which the rider was on a
# train the app never noticed. The synthetic cases below fix the thresholds;
# TestRide0913 replays the hour itself.


class TestAccessLegTransitSpeed(RuleTestCase):
    """A bike leg doing 15 m/s means the rider is on something.

    2026-09-13 11:35:50-11:36:11: leg 0 of a BICYCLE > Green Line > BICYCLE
    itinerary, riderSpeedMps 13.69 rising to 21.05, riding null the whole
    time. The app went on re-planning the bike leg back east to the station
    the rider's train had already left.
    """

    def ride(self, speeds, leg=0, riding=False, swap_at=None):
        b = StreamBuilder().start()
        if riding:
            b.advance(500).riding(leg=leg)
        for i, mps in enumerate(speeds):
            b.advance(1000).progress(leg=leg, prog=1.0 + i, speed=mps)
            if swap_at is not None and i == swap_at:
                b.advance(1).start()
        return self.run_stream(b, finalize=False)

    def test_twenty_seconds_of_transit_speed_on_a_walk_leg_is_a_finding(self):
        watch = self.ride([15.5] * 25)
        found = self.find(watch, "access-leg-transit-speed")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")
        ctx = found[0]["context"]
        self.assertEqual(ctx["legIndex"], 0)
        self.assertEqual(ctx["legMode"], "WALK")
        self.assertGreaterEqual(ctx["heldMs"], ride_watch.ACCESS_TRANSIT_SPEED_MS)
        self.assertEqual(ctx["maxMps"], 15.5)

    def test_it_fires_on_the_first_tick_twenty_seconds_in(self):
        """The span is milliseconds from the first fast tick, not a count of
        ticks: on the real ride the ticks are ~1 s but not exactly, so the
        11:36:10.039 tick held only 19.988 s and the rule waited for
        11:36:11.049."""
        watch = self.ride([15.5] * 25)
        found = self.find(watch, "access-leg-transit-speed")[0]
        first = T0 + 1000  # the first progress tick
        self.assertEqual(found["tsMs"] - first,
                         ride_watch.ACCESS_TRANSIT_SPEED_MS)

    def test_a_short_burst_says_nothing(self):
        """One absurd fix is not a ride. The daemon has seen 1414 m accuracy."""
        watch = self.ride([15.5] * 8)
        self.assertEqual(self.find(watch, "access-leg-transit-speed"), [])

    def test_a_bike_doing_bike_speed_says_nothing(self):
        """5.9 m/s is the 09-09 rider sprinting for the Orange Line stop —
        the control early-leg-transition was written against."""
        watch = self.ride([5.9] * 30)
        self.assertEqual(self.find(watch, "access-leg-transit-speed"), [])

    def test_a_held_riding_fact_says_nothing(self):
        """The rider is aboard and the app knows: nothing to report."""
        watch = self.ride([15.5] * 30, leg=1, riding=True)
        self.assertEqual(self.find(watch, "access-leg-transit-speed"), [])

    def test_a_transit_leg_at_transit_speed_says_nothing(self):
        watch = self.ride([15.5] * 30, leg=1)
        self.assertEqual(self.find(watch, "access-leg-transit-speed"), [])

    def test_one_slow_tick_restarts_the_clock(self):
        watch = self.ride([15.5] * 10 + [3.0] + [15.5] * 10)
        self.assertEqual(self.find(watch, "access-leg-transit-speed"), [])

    def test_an_itinerary_swap_mid_streak_does_not_reset_it(self):
        """The 09-13 ride swapped three times inside the run of speed
        (11:35:52, 11:36:18, 11:36:44), each time re-planning the same bike
        leg. A streak reset on swap would have watched 21 m/s and said
        nothing."""
        watch = self.ride([15.5] * 25, swap_at=12)
        self.assertEqual(len(self.find(watch, "access-leg-transit-speed")), 1)

    def test_one_finding_per_leg(self):
        watch = self.ride([15.5] * 60)
        self.assertEqual(len(self.find(watch, "access-leg-transit-speed")), 1)

    def test_it_never_costs_the_rider_a_page(self):
        watch = self.ride([15.5] * 25)
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])


class TestBoardingPromptEmpty(RuleTestCase):
    """"I'm on the bus" searched nothing while the feed held the bus.

    2026-09-13 11:36:24.799: no UPDATE_NEARBY_VEHICLES had ever been emitted
    on that ride, the last route poll was 15 s old, the rider was doing
    15.2 m/s (radius 885 m) and train 32141 was 634.8 m away.
    """

    def ride(self, metres=600.0, speed=15.0, nearby_before=False,
             feed_age_s=5, prompts=1, route="1:5"):
        b = StreamBuilder().start().advance(1000).progress(leg=0, prog=1.0,
                                                           speed=speed)
        b.advance(1000).position()
        b.advance(1000).vehicle_feed(route=route, metres=metres)
        if nearby_before:
            b.advance(1000).nearby_vehicles([{"vehicleId": "1:900"}])
        b.advance(feed_age_s * 1000)
        for _ in range(prompts):
            b.boarding_prompt().advance(2000)
        return self.run_stream(b, finalize=False)

    def test_a_prompt_with_no_search_and_a_bus_in_range_is_reported(self):
        watch = self.ride()
        found = self.find(watch, "boarding-prompt-empty")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "info")
        ctx = found[0]["context"]
        self.assertEqual(ctx["routeId"], "1:5")
        self.assertEqual(ctx["vehicleId"], "1:900")
        self.assertAlmostEqual(ctx["distanceM"], 600.0, delta=2.0)
        self.assertAlmostEqual(ctx["radiusM"], 875.0, delta=1.0)
        self.assertIsNone(ctx["lastNearbyMs"])

    def test_a_search_that_did_run_is_none_of_this_rules_business(self):
        """UPDATE_NEARBY_VEHICLES inside the window means the prompt showed
        the result of a search, whatever that result was. On 09-13 the
        11:37:38 and 11:39:44 prompts are both this case — the onboard flow
        runs its own search."""
        watch = self.ride(nearby_before=True)
        self.assertEqual(self.find(watch, "boarding-prompt-empty"), [])

    def test_an_empty_road_is_an_honest_empty_prompt(self):
        """The 11:36:37 control: the rider had slowed to 4.0 m/s (radius
        378 m) and the train had pulled 748.5 m ahead."""
        watch = self.ride(metres=1200.0)
        self.assertEqual(self.find(watch, "boarding-prompt-empty"), [])

    def test_the_radius_follows_the_rider_speed(self):
        """speedAdjustedRadius: 200 m + 45 s of travel. A standing rider gets
        200 m, so the same bus 600 m away is out of range."""
        self.assertEqual(self.find(self.ride(speed=0.0),
                                   "boarding-prompt-empty"), [])
        self.assertEqual(len(self.find(self.ride(speed=15.0),
                                       "boarding-prompt-empty")), 1)

    def test_the_radius_is_built_from_the_fix_the_app_itself_read(self):
        """The client passes `userPos.coords.speed` (go-mode.ts:6102), so the
        fix's own speed outranks the progress tick's republished copy."""
        b = StreamBuilder().start().advance(1000).progress(leg=0, prog=1.0,
                                                           speed=0.0)
        b.advance(1000).action("UPDATE_POSITION", {
            "coords": {"latitude": StreamBuilder.LAT,
                       "longitude": StreamBuilder.LON,
                       "accuracy": 5.0, "speed": 15.0},
            "timestamp": b.t})
        b.advance(1000).vehicle_feed(metres=600.0)
        b.advance(5000).boarding_prompt()
        watch = self.run_stream(b, finalize=False)
        found = self.find(watch, "boarding-prompt-empty")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertAlmostEqual(found[0]["context"]["radiusM"], 875.0, delta=1.0)

    def test_a_stale_feed_accuses_nobody(self):
        watch = self.ride(feed_age_s=200)
        self.assertEqual(self.find(watch, "boarding-prompt-empty"), [])

    def test_a_feed_for_another_route_is_not_evidence(self):
        """The itinerary's route is the only one the prompt is about."""
        watch = self.ride(route="1:902")
        self.assertEqual(self.find(watch, "boarding-prompt-empty"), [])

    def test_one_finding_per_ride(self):
        """The rider taps the button repeatedly when it does not work — 09-13
        had four prompts in four minutes."""
        watch = self.ride(prompts=4)
        self.assertEqual(len(self.find(watch, "boarding-prompt-empty")), 1)

    def test_it_never_costs_the_rider_a_page(self):
        watch = self.ride()
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])


class TestOnboardAnchorBehindRider(RuleTestCase):
    """The alight list built from the wrong end of the line (15.5).

    2026-09-13: STOP_GO_MODE 11:38:36.664 wiped the client's last position,
    BEGIN_ONBOARD_FLOW 11:38:38.013 ran before the next fix (11:38:39.035),
    and the candidates came back anchored at Union Depot — 4760 m east of the
    rider at Lexington.
    """

    FAR = ("1:56026", "Union Depot Station", T0 + 60000)
    NEAR = ("1:56034", "Lexington Pkwy Station", T0 + 60000)
    # The stop after the anchor on the real 09-13 list: Capitol / Rice St, 3230
    # m from the rider against Union Depot's 4760 m. That NEARER later stop is
    # what makes "behind" a measurement — the list walks back toward the rider
    # instead of away from them (17.9c). Without it the rule fires on distance
    # alone, which is exactly the 09-15 15:46:02 false positive.
    BEHIND_TAIL = [(("1:56027", "Capitol / Rice St Station", T0 + 120000),
                    3230.0)]
    # ...and the 09-15 shape: the next stop up the line, 9500 m out against the
    # anchor's 2044 m. The list recedes, so the anchor is ahead.
    AHEAD_TAIL = [(("1:17780", "I-35W & Lake St Station", T0 + 120000),
                   9500.0)]

    def flow(self, stop, metres, in_trip=True, snapshot=True, fix_age_s=3,
             rest=None):
        b = StreamBuilder()
        if in_trip:
            b.start().advance(1000).progress(leg=1, prog=10.0)
        b.advance(1000).position()
        rest = self.BEHIND_TAIL if rest is None else rest
        b.advance(fix_age_s * 1000).onboard_optimize(
            [stop] + [s for (s, _m) in rest])
        if snapshot:
            b.advance(7000).candidate_snapshot(stop[1], stop[2], metres=metres)
            for (s, m) in rest:
                b.candidate_snapshot(s[1], s[2], metres=m)
        if not in_trip:
            # The flow runs between rides; the trip that follows is what the
            # held finding is filed on.
            b.advance(2000).start()
        return self.run_stream(b, finalize=False)

    def test_an_anchor_kilometres_behind_the_rider_is_reported(self):
        watch = self.flow(self.FAR, 4760.0)
        found = self.find(watch, "onboard-anchor-behind-rider")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")
        ctx = found[0]["context"]
        self.assertEqual(ctx["stopName"], "Union Depot Station")
        self.assertAlmostEqual(ctx["distanceM"], 4760.0, delta=5.0)
        self.assertEqual(ctx["fixAgeMs"], 3000)

    def test_the_finding_is_stamped_at_the_optimize_not_the_snapshot(self):
        """The defect is the list the rider was shown. The snapshot only
        happens to be the record that carries the coordinates — 6.9 s later on
        the real ride — so it goes in the context, not on the clock."""
        watch = self.flow(self.FAR, 4760.0)
        found = self.find(watch, "onboard-anchor-behind-rider")[0]
        self.assertEqual(found["context"]["optimizeMs"], found["tsMs"])
        self.assertEqual(found["context"]["detectedMs"], found["tsMs"] + 7000)

    def test_an_anchor_at_the_rider_says_nothing(self):
        """The three correct flows that hour anchored 380 m, 97 m and 39 m
        from the last fix."""
        watch = self.flow(self.NEAR, 380.0)
        self.assertEqual(self.find(watch, "onboard-anchor-behind-rider"), [])

    def test_a_candidate_nobody_placed_accuses_nobody(self):
        """No snapshot came back for the anchor: the stop has no coordinates
        anywhere in the stream and the rule stays quiet rather than guessing."""
        watch = self.flow(self.FAR, 4760.0, snapshot=False)
        self.assertEqual(self.find(watch, "onboard-anchor-behind-rider"), [])

    def test_a_fix_too_old_to_convict_is_not_used(self):
        """If the rider has not been seen for minutes, an anchor far from the
        last fix says the daemon is behind, not the app."""
        watch = self.flow(self.FAR, 4760.0, fix_age_s=400)
        self.assertEqual(self.find(watch, "onboard-anchor-behind-rider"), [])

    def test_a_flow_between_rides_is_held_for_the_trip_that_follows(self):
        """Every onboard flow on 09-13 ran with no trip open."""
        watch = self.flow(self.FAR, 4760.0, in_trip=False)
        found = self.find(watch, "onboard-anchor-behind-rider")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")

    def test_a_held_anchor_does_not_crowd_out_a_held_stale_candidate(self):
        """pending_onboard used to keep exactly one finding per session, so a
        second trip-less onboard rule would have been silently dropped."""
        b = StreamBuilder()
        b.advance(1000).position()
        # A candidate dated ten minutes in the past AND anchored 4.8 km away.
        stop = ("1:56026", "Union Depot Station", T0 - 600000)
        tail = ("1:56027", "Capitol / Rice St Station", T0 - 540000)
        b.advance(3000).onboard_optimize([stop, tail])
        b.advance(7000).candidate_snapshot(stop[1], stop[2], metres=4760.0)
        b.candidate_snapshot(tail[1], tail[2], metres=3230.0)
        b.advance(2000).start()
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(
            sorted(set(self.rules(watch)) & {"onboard-anchor-behind-rider",
                                             "stale-alight-candidate"}),
            ["onboard-anchor-behind-rider", "stale-alight-candidate"])


class TestSameRouteTransfer(RuleTestCase):
    """Green to Green (15.4): get off your own train, wait for the next one.

    2026-09-13 11:40:00 installed METRO Green Line trip 1:879781
    Lexington->Snelling, then METRO Green Line trip 1:902233 Snelling
    11:59->Raymond: sixteen minutes on a platform for the train behind the one
    the rider was already sitting on.
    """

    @staticmethod
    def itinerary(pairs, modes=None):
        """`pairs` is [(routeId, tripId)] for the transit legs, in order."""
        legs = []
        for i, (route, trip_id) in enumerate(pairs):
            legs.append({
                "mode": (modes or ["TRAM"] * len(pairs))[i],
                "transitLeg": True, "routeId": route, "tripId": trip_id,
                "route": {"gtfsId": route, "shortName": None,
                          "longName": "METRO Green Line"},
                "from": {"name": "Stop %d" % i},
                "to": {"name": "Stop %d" % (i + 1)},
                "startTime": T0 + i * 1200000,
                "endTime": T0 + i * 1200000 + 180000})
        legs.append({"mode": "BICYCLE", "transitLeg": False,
                     "from": {"name": "Stop %d" % len(pairs)},
                     "to": {"name": "Home"}})
        return {"itinerary": {"startTime": T0, "endTime": T0 + 3600000,
                              "duration": 3600, "legs": legs}}

    def ride(self, pairs, **kw):
        b = StreamBuilder().start(self.itinerary(pairs, **kw))
        b.advance(1000).progress(leg=0, prog=5.0)
        return self.run_stream(b, finalize=False)

    def test_one_route_two_trips_is_reported(self):
        watch = self.ride([("1:902", "1:879781"), ("1:902", "1:902233")])
        found = self.find(watch, "same-route-transfer")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")
        ctx = found[0]["context"]
        self.assertEqual(ctx["routeId"], "1:902")
        self.assertEqual(ctx["fromTripId"], "1:879781")
        self.assertEqual(ctx["toTripId"], "1:902233")
        self.assertEqual(ctx["legIndex"], 0)
        # 20 min between leg starts, 3 min of riding: 17 min on the platform.
        self.assertEqual(ctx["waitMs"], 1020000)

    def test_a_real_transfer_says_nothing(self):
        watch = self.ride([("1:902", "1:879781"), ("1:921", "1:400001")])
        self.assertEqual(self.find(watch, "same-route-transfer"), [])

    def test_one_trip_split_across_two_legs_is_not_a_transfer(self):
        """The app splitting one ride is a different animal entirely."""
        watch = self.ride([("1:902", "1:879781"), ("1:902", "1:879781")])
        self.assertEqual(self.find(watch, "same-route-transfer"), [])

    def test_a_missing_trip_id_is_not_evidence(self):
        watch = self.ride([("1:902", None), ("1:902", "1:902233")])
        self.assertEqual(self.find(watch, "same-route-transfer"), [])

    def test_the_same_pair_reinstalled_is_still_one_finding(self):
        """Three of the 09-13 installs were quiet re-plans of the same
        itinerary seconds apart."""
        b = StreamBuilder().start(self.itinerary(
            [("1:902", "1:879781"), ("1:902", "1:902233")]))
        b.advance(1000).progress(leg=0, prog=5.0)
        b.advance(1000).start(self.itinerary(
            [("1:902", "1:879781"), ("1:902", "1:902233")]))
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "same-route-transfer")), 1)

    def test_a_swap_that_installs_a_new_same_route_pair_is_reported(self):
        """The rider re-ran the onboard flow and got a different bad pair."""
        b = StreamBuilder().start(self.itinerary(
            [("1:902", "1:879781"), ("1:902", "1:905008")]))
        b.advance(1000).progress(leg=0, prog=5.0)
        b.advance(1000).start(self.itinerary(
            [("1:902", "1:879781"), ("1:902", "1:902233")]))
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "same-route-transfer")), 2)

    def test_it_never_costs_the_rider_a_page(self):
        watch = self.ride([("1:902", "1:879781"), ("1:902", "1:902233")])
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])


class TestNoteAfterTheRide(RuleTestCase):
    """A note typed in the minutes after a ride is about that ride.

    2026-09-09 09:03:42: "We should finish a trip on auto if within x distance
    for x time" — a sentence about the trip that had closed 53 s earlier at
    09:02:49 — reached the daemon log as "rider note outside any trip" and
    nothing else: no ledger, no digest, no report request, so the wrap-up that
    was written six minutes later never saw it.
    """

    def ride_then_note(self, gap_ms, session=None, text="the bus never came"):
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        # One finding during the ride, so the ride ends with a report request
        # to refresh (a ride with nothing to report does not grow a wrap-up
        # because a note arrived after it).
        b.advance(1000).note("during the ride")
        b.advance(1000).stop()
        b.advance(gap_ms).note(text, session=session)
        return self.run_stream(b, finalize=False)

    def notes(self, watch):
        return [n["text"] for n in watch.ended_trips[0].notes]

    def test_a_note_a_minute_after_the_ride_lands_on_that_ride(self):
        watch = self.ride_then_note(60000)
        self.assertEqual(self.notes(watch),
                         ["during the ride", "the bus never came"])
        late = [f for f in self.find(watch, "rider-note")
                if f["context"]["text"] == "the bus never came"]
        self.assertEqual(len(late), 1, self.rules(watch))
        self.assertEqual(late[0]["severity"], "info")
        self.assertEqual(late[0]["session"], SESSION)

    def test_the_wrap_up_request_is_rewritten_so_the_note_reaches_it(self):
        """The whole point: the report request is the wrap-up's input, and it
        was written when the ride closed."""
        watch = self.ride_then_note(60000)
        paths = report_requests(self.tmp)
        self.assertEqual(len(paths), 1)
        with open(paths[0]) as f:
            req = json.load(f)
        self.assertEqual(req["notesCount"], 2)
        self.assertEqual([n["text"] for n in req["riderNotes"]],
                         ["during the ride", "the bus never came"])

    def test_a_note_long_after_the_ride_is_still_only_logged(self):
        """Five minutes, not "some time later": a note an hour on is about the
        rider's evening, not about the trip."""
        watch = self.ride_then_note(ride_watch.NOTE_ATTACH_GRACE_MS + 60000)
        self.assertEqual(self.notes(watch), ["during the ride"])
        self.assertEqual(len(self.find(watch, "rider-note")), 1)

    def test_a_note_from_another_session_does_not_reach_this_ride(self):
        """The session id is the evidence that it was this rider's ride. A
        note from some other app mount is not."""
        watch = self.ride_then_note(60000, session="someone-else")
        self.assertEqual(self.notes(watch), ["during the ride"])

    def test_a_note_during_a_live_ride_still_goes_to_the_live_ride(self):
        """The window must not outrank an open trip: the 12.x path is the one
        that matters on a normal ride."""
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).stop()
        b.advance(30000).start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).note("about the ride I am on")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.ended_trips[0].notes, [])
        self.assertEqual([n["text"] for n in watch.trips[SESSION].notes],
                         ["about the ride I am on"])


class TestSessionCachesAreBounded(RuleTestCase):
    """The 09-13 rules keep per-session state, and the app mints a session id
    on every mount while this daemon runs for days."""

    def test_a_hundred_mounts_do_not_grow_the_caches_without_limit(self):
        watch = quiet_watch(self.tmp)
        for i in range(100):
            b = StreamBuilder(session="mount-%03d" % i, t=T0 + i * 1000)
            b.position().vehicle_feed().nearby_vehicles()
            for ev in b.events:
                watch.process(ev)
        self.assertLessEqual(len(watch.session_fix),
                             ride_watch.SESSION_CACHE_MAX + 1)
        # The newest mount is always one of the survivors: the pruning keeps
        # the most recent fixes, and a rule only ever asks about those.
        self.assertIn("mount-099", watch.session_fix)
        self.assertIn("mount-099", watch.route_vehicles)
        self.assertLessEqual(len(watch.route_vehicles),
                             ride_watch.SESSION_CACHE_MAX + 1)
        self.assertLessEqual(len(watch.nearby_vehicles_ms),
                             ride_watch.SESSION_CACHE_MAX + 1)



# --- recorded slices: the 2026-09-13 ride ------------------------------------

REAL_LOG_0913 = real_log("debug-2026-09-13.jsonl")


def log_records(path, start_ms, end_ms, types=(), kinds=()):
    """log_slice, plus the records that carry no `type` at all.

    A rider note is `{"kind": "rider-note", "event": "RIDER_NOTE", ...}`, and
    log_slice filters on `"type":` being in the line — which is exactly the
    shape trap the daemon's own _process has (see the README).
    """
    out = []
    with open(path) as f:
        for line in f:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("type") not in types and obj.get("kind") not in kinds:
                continue
            t = obj.get("t") or 0
            if start_ms <= t <= end_ms:
                out.append(obj)
    return out


class TestRide0913(unittest.TestCase):
    """The four rules of 15.7, replayed against the hour they were written from.

    Session `mu01c0py-nrwza6`, 11:35:20-11:40:47. The rider boarded westbound
    Green Line train 32141 at Dale St before Go Mode started; the app spent
    the next five minutes re-planning a bike leg back to the station behind
    them, told them "No buses detected nearby" while its own feed held the
    train, and then — across three onboard flows — anchored the alight list at
    the far end of the line and installed Green Line to Green Line as a
    transfer.
    """

    SESSION = "mu01c0py-nrwza6"
    BOARDING = (1789317340000, 1789317460000)      # 11:35:40-11:37:40
    ONBOARD = (1789317450000, 1789317610000)       # 11:37:30-11:40:10
    TYPES = {"START_GO_MODE", "STOP_GO_MODE", "UPDATE_PROGRESS",
             "UPDATE_POSITION", "SET_RIDING", "CLEAR_RIDING",
             "SHOW_BOARDING_PROMPT", "UPDATE_NEARBY_VEHICLES",
             "REALTIME_VEHICLE_POSITIONS_RESPONSE", "START_ONBOARD_OPTIMIZE",
             "ONBOARD_CANDIDATE_SNAPSHOT", "SET_ONBOARD_RESULT",
             "TRANSITION_LEG", "SET_ARRIVED"}

    def replay_window(self, window):
        tmp = tempfile.mkdtemp(prefix="ride-watch-0913-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch = quiet_watch(tmp)
        for obj in log_records(REAL_LOG_0913, window[0], window[1],
                               types=self.TYPES):
            watch.process(obj)
        watch.finalize_replay()
        return watch

    def hits(self, watch, rule):
        return [f for f in watch.all_findings if f["rule"] == rule]

    @unittest.skipUnless(os.path.exists(REAL_LOG_0913),
                         "%s not present" % REAL_LOG_0913)
    def test_the_bike_leg_at_train_speed_is_caught_before_the_rider_types(self):
        """11:36:11.049, 21.0 s of >= 12 m/s on leg 0 — 60 s before the
        rider's own note at 11:37:11."""
        watch = self.replay_window(self.BOARDING)
        found = self.hits(watch, "access-leg-transit-speed")
        self.assertEqual(len(found), 1,
                         [f["rule"] for f in watch.all_findings])
        self.assertEqual(found[0]["tsMs"], 1789317371049)
        ctx = found[0]["context"]
        self.assertEqual(ctx["legIndex"], 0)
        self.assertEqual(ctx["legMode"], "BICYCLE")
        self.assertEqual(ctx["sinceMs"], 1789317350051)   # 11:35:50.051
        self.assertEqual(ctx["minMps"], 13.69)
        self.assertEqual(ctx["maxMps"], 21.05)

    @unittest.skipUnless(os.path.exists(REAL_LOG_0913),
                         "%s not present" % REAL_LOG_0913)
    def test_the_boarding_prompt_that_searched_nothing_is_caught(self):
        """11:36:24.799. Two prompts fired in this window; the second
        (11:36:37) is the honest one — the rider had slowed to 4.0 m/s and the
        train was 748.5 m ahead, outside the 378 m the matcher would have
        used — and the rule files one finding per ride regardless."""
        watch = self.replay_window(self.BOARDING)
        found = self.hits(watch, "boarding-prompt-empty")
        self.assertEqual(len(found), 1,
                         [f["rule"] for f in watch.all_findings])
        self.assertEqual(found[0]["tsMs"], 1789317384799)
        ctx = found[0]["context"]
        self.assertEqual(ctx["routeId"], "1:902")
        self.assertEqual(ctx["vehicleId"], "1:32141")
        self.assertEqual(ctx["vehicleTripId"], "1:879781")
        self.assertEqual(ctx["distanceM"], 634.8)
        self.assertEqual(ctx["radiusM"], 884.7)
        self.assertEqual(ctx["riderSpeedMps"], 15.22)
        self.assertEqual(ctx["feedAgeMs"], 15024)         # last poll 11:36:09
        self.assertIsNone(ctx["lastNearbyMs"])            # the matcher never ran

    @unittest.skipUnless(os.path.exists(REAL_LOG_0913),
                         "%s not present" % REAL_LOG_0913)
    def test_the_boarding_window_says_nothing_else(self):
        """The whole ledger for those two minutes, before and after: one note
        the rider typed by hand. These two findings are the entire machine
        record the 09-13 report had to work with."""
        watch = self.replay_window(self.BOARDING)
        self.assertEqual(sorted(f["rule"] for f in watch.all_findings),
                         ["access-leg-transit-speed", "boarding-prompt-empty"])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0913),
                         "%s not present" % REAL_LOG_0913)
    def test_the_union_depot_anchor_is_caught(self):
        """11:38:38.346, first candidate Union Depot, 4760 m east of a fix
        3.3 s old. The other three flows that hour anchored at 380 m, 97 m and
        39 m and say nothing."""
        watch = self.replay_window(self.ONBOARD)
        found = self.hits(watch, "onboard-anchor-behind-rider")
        self.assertEqual(len(found), 1,
                         [f["rule"] for f in watch.all_findings])
        self.assertEqual(found[0]["tsMs"], 1789317518346)
        ctx = found[0]["context"]
        self.assertEqual(ctx["stopName"], "Union Depot Station")
        self.assertEqual(ctx["stopId"], "1:56026")
        self.assertEqual(ctx["distanceM"], 4760.4)
        self.assertEqual(ctx["fixAgeMs"], 3313)
        self.assertFalse(ctx["realtime"])
        # Resolved by the candidate snapshot 6.9 s after the optimize it is
        # stamped at, and filed on the trip that opened at 11:40:00 — every
        # onboard flow on this ride ran with no trip open.
        self.assertEqual(ctx["detectedMs"], 1789317525234)
        self.assertEqual(found[0]["session"], self.SESSION)

    @unittest.skipUnless(os.path.exists(REAL_LOG_0913),
                         "%s not present" % REAL_LOG_0913)
    def test_both_green_to_green_installs_are_caught(self):
        """11:37:59.227 (1:879781 then 1:905008, 12 min) and 11:40:00.336
        (1:879781 then 1:902233, 16 min): two rides, two findings."""
        watch = self.replay_window(self.ONBOARD)
        found = self.hits(watch, "same-route-transfer")
        self.assertEqual([f["tsMs"] for f in found],
                         [1789317479227, 1789317600336],
                         [f["rule"] for f in watch.all_findings])
        self.assertEqual([f["context"]["toTripId"] for f in found],
                         ["1:905008", "1:902233"])
        self.assertEqual([f["context"]["routeId"] for f in found],
                         ["1:902", "1:902"])
        self.assertEqual([f["context"]["waitMs"] for f in found],
                         [720000, 960000])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0913),
                         "%s not present" % REAL_LOG_0913)
    def test_the_onboard_window_pages_nobody(self):
        """All four rules are warn or info by design: the rider is looking at
        the screen each of them is about, and a ride has two interrupts."""
        watch = self.replay_window(self.ONBOARD)
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])
        self.assertEqual(sorted(set(f["severity"]
                                    for f in watch.all_findings)), ["warn"])


class TestRide0909LateNote(unittest.TestCase):
    """The 2026-09-09 note that fell between the rides, replayed.

    Ride 1 (08:17:34-09:02:49, ended `arrived` five minutes after the app
    said `completed`), then at 09:03:42 the rider typed "We should finish a
    trip on auto if within x distance for x time" and the daemon logged it as
    outside any trip. The `SET_GO_MODE_BACKGROUNDED` at 09:03:19 is what
    advances the replay clock past the arrival close, exactly as the live
    daemon's own timer tick did at 09:02:49.
    """

    SESSION = "mtu45mqw-co4i61"
    WINDOW = (1788962100000, 1788962700000)        # 08:55:00-09:05:00
    NOTE_MS = 1788962622253                        # 09:03:42.253
    TYPES = {"START_GO_MODE", "STOP_GO_MODE", "UPDATE_PROGRESS",
             "SET_ARRIVED", "TRANSITION_LEG", "SET_GO_MODE_BACKGROUNDED"}

    def replay(self):
        tmp = tempfile.mkdtemp(prefix="ride-watch-0909-note-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch = quiet_watch(tmp)
        for obj in log_records(REAL_LOG_0909, self.WINDOW[0], self.WINDOW[1],
                               types=self.TYPES, kinds=("rider-note",)):
            watch.process(obj)
        watch.finalize_replay()
        return tmp, watch

    @unittest.skipUnless(os.path.exists(REAL_LOG_0909),
                         "%s not present" % REAL_LOG_0909)
    def test_the_note_lands_on_the_ride_that_had_just_ended(self):
        tmp, watch = self.replay()
        self.assertEqual(len(watch.ended_trips), 1)
        trip = watch.ended_trips[0]
        self.assertEqual(trip.end_reason, "arrived")
        # Closed at 09:03:19 in the replay (the last record before the note);
        # the live daemon closed it at 09:02:49 on its own tick. Either way
        # the note arrives after the ride is over and inside the window.
        self.assertLess(trip.end_ms, self.NOTE_MS)
        self.assertLessEqual(self.NOTE_MS - trip.end_ms,
                             ride_watch.NOTE_ATTACH_GRACE_MS)
        self.assertEqual([n["tsMs"] for n in trip.notes], [self.NOTE_MS])
        self.assertIn("finish a trip on auto", trip.notes[0]["text"])
        notes = [f for f in watch.all_findings if f["rule"] == "rider-note"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["session"], self.SESSION)

    @unittest.skipUnless(os.path.exists(REAL_LOG_0909),
                         "%s not present" % REAL_LOG_0909)
    def test_the_wrap_up_request_carries_it(self):
        tmp, watch = self.replay()
        paths = sorted(glob.glob(os.path.join(
            tmp, "report-request-%s-*.json" % self.SESSION)))
        self.assertEqual(len(paths), 1, paths)
        with open(paths[0]) as f:
            req = json.load(f)
        self.assertEqual(req["notesCount"], 1)
        self.assertIn("finish a trip on auto", req["riderNotes"][0]["text"])


REAL_LOG_0915 = real_log("debug-2026-09-15.jsonl")


class TestRoutePreservingSwap(RuleTestCase):
    """17.9a: the boarded-earlier splice is not the route walking away.

    2026-09-15 15:36:33, six seconds after SET_RIDING: START_REROUTE
    {autoApply: true, reason: "boarded-earlier", keepRouteId: "1:902"} and a
    replacement itinerary with the same two route ids in the same order
    (1:904 then 1:902) and the same 16:32:43 arrival. It dropped the spent
    walk leg and re-anchored leg 0 onto the bus actually boarded. The rule
    paged the rider about it.
    """

    def aboard(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        b.advance(1000).riding()
        b.advance(59000).vehicle_match()
        return b

    def test_a_swap_that_keeps_the_routes_and_the_arrival_is_not_a_swap(self):
        """Fails on the old rule: it had no idea what the old plan was."""
        b = self.aboard()
        b.advance(1000).start()          # the same plan, re-installed
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "aboard-swap"), [],
                         self.rules(watch))

    def test_dropping_the_spent_walk_leg_is_not_a_swap(self):
        """The exact shape of 15:36:33: same routes, same arrival, one fewer
        leg because the walk to the stop is behind the rider."""
        b = self.aboard()
        b.advance(1000).swap(drop_first_walk=True)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "aboard-swap"), [],
                         self.rules(watch))

    def test_a_different_route_still_pages(self):
        b = self.aboard()
        b.advance(1000).swap(route_id="1:21", short="21")
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "aboard-swap")), 1)

    def test_the_same_routes_arriving_later_still_pages(self):
        """Routes held, arrival moved: the rider's journey did change."""
        b = self.aboard()
        b.advance(1000).swap(route_id="1:5", short="5", end_offset=2400000)
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "aboard-swap")), 1)

    def test_a_summarized_payload_is_judged_not_excused(self):
        """Over the debug-log size cap the itinerary arrives as
        `{__summary: true}` and summarize_itinerary returns None. Nothing can
        be compared, so the swap is judged as it was before — the exemption
        fails closed."""
        b = self.aboard()
        b.advance(1000).action("START_GO_MODE",
                               {"__summary": True, "chars": 157697})
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "aboard-swap")), 1)

    def test_a_walk_only_replacement_is_not_exempt(self):
        """Two plans with no transit leg compare equal on an empty route
        signature; that must not read as 'the plan was preserved'."""
        walk_only = {"itinerary": {"startTime": T0, "endTime": T0 + 1800000,
                                   "duration": 1800,
                                   "legs": [{"mode": "WALK",
                                             "transitLeg": False,
                                             "from": {"name": "A"},
                                             "to": {"name": "B"}}]}}
        b = self.aboard()
        b.advance(1000).action("START_GO_MODE", walk_only)
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "aboard-swap")), 1)


class TestOnboardPickIsARiderAction(RuleTestCase):
    """17.9b: CLEAR_ONBOARD then START_GO_MODE is a finger, not the app.

    2026-09-15 15:43:28.647 CLEAR_ONBOARD, 15:43:28.650 START_GO_MODE — 3 ms
    — 22 s after SET_ONBOARD_RESULT rendered five options. The pair runs only
    from confirmOnboardAlightStop, whose sole caller is
    AlightRecommendation.tsx's onSelect. The previous rider action was the
    reroute button at 15:42:54.408, 34.2 s earlier and so just outside
    RIDER_ACTION_WINDOW_MS, which is why the rule fired.
    """

    def aboard(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        b.advance(1000).riding()
        b.advance(59000).vehicle_match()
        return b

    def test_an_onboard_commit_is_not_an_aboard_swap(self):
        """Fails on the old rule: the commit carries no reroute marker, so a
        rider tap read as automatic."""
        b = self.aboard()
        b.advance(1000).onboard_commit(route_id="1:21", short="21")
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "aboard-swap"), [],
                         self.rules(watch))

    def test_the_window_is_the_commit_not_the_whole_flow(self):
        """A CLEAR_ONBOARD the rider abandoned minutes ago shields nothing —
        otherwise one visit to the picker would excuse every later swap."""
        b = self.aboard()
        b.advance(1000).action("CLEAR_ONBOARD")
        b.advance(ride_watch.ONBOARD_COMMIT_WINDOW_MS + 60000)
        b.swap(route_id="1:21", short="21")
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "aboard-swap")), 1)

    def test_the_commit_also_counts_as_a_gesture_for_a_later_note(self):
        """The same record answers note-unverifiable's gesture half: it is in
        RIDER_GESTURE_TYPES, which is what keeps 15:57:02's note quiet."""
        b = self.aboard()
        b.advance(1000).onboard_commit(route_id="1:21", short="21")
        watch = self.run_stream(b, finalize=False)
        last = watch.session_last_gesture[SESSION]
        self.assertEqual(last[1], "START_GO_MODE")


class TestRerouteStormCountsOnlyAutoReroutes(RuleTestCase):
    """17.9d: a rider pressing the button four times is not a storm.

    2026-09-15 15:47:30 fired "4 reroutes within 5 min" on START_REROUTE
    records at 15:42:54.408, 15:43:49.052, 15:46:02.060 and 15:47:30.719 —
    every one `autoApply: false`, `reason: "rider-reroute"`. The ride's one
    automatic reroute (15:36:33 `boarded-earlier`) had already left the
    five-minute window. (The ride report blamed the onboard commits at
    15:43:28 and 15:47:53; those are START_GO_MODE and never reached this
    counter at all.)
    """

    def reroutes(self, auto, n=4):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for _ in range(n):
            b.advance(45000).action("START_REROUTE",
                                    {"autoApply": auto,
                                     "reason": ("boarded-earlier" if auto
                                                else "rider-reroute")})
        return self.run_stream(b)

    def test_four_rider_reroutes_are_not_a_storm(self):
        """Fails on the old rule, which counted every START_REROUTE."""
        watch = self.reroutes(False)
        self.assertEqual(self.find(watch, "reroute-storm"), [],
                         self.rules(watch))

    def test_four_automatic_reroutes_still_are(self):
        watch = self.reroutes(True)
        found = self.find(watch, "reroute-storm")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["context"]["count"], 4)

    def test_rider_reroutes_do_not_pad_an_automatic_storm(self):
        """Three automatic re-plans plus five rider taps is not four."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for i in range(8):
            auto = i % 3 == 0          # 3 of the 8
            b.advance(30000).action("START_REROUTE",
                                    {"autoApply": auto, "reason": "x"})
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "reroute-storm"), [])

    def test_a_rider_reroute_still_feeds_the_convergence_rules(self):
        """Only the storm counter is narrowed. _note_replan still sees every
        reroute, which is what replan-not-converging is built on."""
        b = StreamBuilder().start().advance(1000).progress(stops=5, dest=1700.0)
        b.advance(1000).action("START_REROUTE",
                               {"autoApply": False, "reason": "rider-reroute"})
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.trips[SESSION].dest_replans_since_gain, 1)


class TestStormCountsTheQuietReplans(RuleTestCase):
    """17.9d, second half. The busiest automatic re-plan was invisible.

    The storm counter reads `START_REROUTE {autoApply: true}`. The quiet
    access-leg re-plan dispatches none — it fetches in an isolated thunk and
    goes straight to `beginGoMode` — so on 2026-09-21 the 16:36-16:40 window
    held THREE automatic re-plans in 61 s and not one `START_REROUTE` of any
    reason. otprr `3b25f511a` added `AUTO_REPLAN`, a recording-only scalar
    record, one per automatic re-plan verdict (`actions/go-mode.ts:565`).

    Two traps in reading it, both of which put 17.9d's original false
    positive back if missed:

    * the paths that DO dispatch a START_REROUTE also emit an AUTO_REPLAN
      (`applyAutoReroute` at go-mode.ts:2643, `replanFromAboard` at :5133),
      so one re-plan writes two records; and
    * the record's `autoApply` is a hard-coded `true` (go-mode.ts:1254) even
      when the re-plan was the rider's — `replanFromAboard({autoApply: false,
      reason: 'rider-reroute'})` (:2196) and `{reason: 'rider-picked-bus'}`
      (:8402) both funnel through it.
    """

    def auto_replan(self, b, reason="quiet-replan-full", accepted=True,
                    refused=None):
        return b.action("AUTO_REPLAN",
                        {"accepted": accepted, "autoApply": True,
                         "originGapM": 12.0, "projectedAtMs": None,
                         "projectedM": 0, "reason": reason,
                         "refusedBecause": refused, "tMs": b.t})

    def test_four_quiet_replans_are_a_storm(self):
        """Fails on master: nothing in the stream reached the counter."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for _ in range(4):
            b.advance(45000)
            self.auto_replan(b)
        watch = self.run_stream(b, finalize=False)
        found = self.find(watch, "reroute-storm")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["context"]["count"], 4)
        self.assertEqual(found[0]["context"]["quietReplans"], 4)

    def test_the_0921_window_of_three_in_61s_is_counted_but_is_no_storm(self):
        """The real window. Three is not four; what matters is that the
        daemon can now see them at all."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for gap in (0, 30000, 31000):
            b.advance(gap or 1000)
            self.auto_replan(b, reason="quiet-replan-scoped")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "reroute-storm"), [])
        self.assertEqual(len(watch.trips[SESSION].reroute_times), 3)

    def test_one_replan_that_writes_two_records_is_counted_once(self):
        """START_REROUTE then its own AUTO_REPLAN verdict, four times over:
        four re-plans, not eight, and no storm from the doubling alone."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for _ in range(4):
            b.advance(45000).action("START_REROUTE",
                                    {"autoApply": True,
                                     "reason": "boarded-earlier"})
            b.advance(2400)          # the measured median settle
            self.auto_replan(b, reason="boarded-earlier")
        watch = self.run_stream(b, finalize=False)
        found = self.find(watch, "reroute-storm")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["context"]["count"], 4)
        self.assertEqual(found[0]["context"]["quietReplans"], 0)

    def test_the_riders_own_reroute_button_is_still_not_a_storm(self):
        """17.9d's original finding, through the new record. The rider's
        reroute dispatches START_REROUTE {autoApply: false} and then an
        AUTO_REPLAN that claims autoApply: true. Counting the second would
        re-file 2026-09-15 15:47:30 exactly as it was."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for _ in range(4):
            b.advance(45000).action("START_REROUTE",
                                    {"autoApply": False,
                                     "reason": "rider-reroute"})
            b.advance(2400)
            self.auto_replan(b, reason="rider-reroute")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "reroute-storm"), [],
                         self.rules(watch))

    def test_the_onboard_picker_is_not_a_storm_either(self):
        """`replanFromAboard({reason: 'rider-picked-bus'})` — autoApply
        undefined, so false — reaches the same AUTO_REPLAN."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for _ in range(4):
            b.advance(45000).action("START_REROUTE",
                                    {"reason": "rider-picked-bus"})
            b.advance(1200)
            self.auto_replan(b, reason="rider-picked-bus")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "reroute-storm"), [],
                         self.rules(watch))

    def test_a_verdict_long_after_its_reroute_is_its_own_replan(self):
        """The pairing is bounded. A record REPLAN_PAIR_WINDOW_MS after the
        last START_REROUTE is not that reroute's verdict."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).action("START_REROUTE",
                               {"autoApply": True, "reason": "x"})
        b.advance(ride_watch.REPLAN_PAIR_WINDOW_MS + 1000)
        self.auto_replan(b, reason="x")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(watch.trips[SESSION].reroute_times), 2)

    def test_a_verdict_on_a_different_reason_is_a_different_replan(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).action("START_REROUTE",
                               {"autoApply": True, "reason": "boarded-earlier"})
        b.advance(2000)
        self.auto_replan(b, reason="quiet-replan-full")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(watch.trips[SESSION].reroute_times), 2)

    def test_a_refused_quiet_replan_counts_too(self):
        """Asking the graph four times in five minutes and throwing every
        answer away IS re-planning in circles — it is the form the rider
        cannot see."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for _ in range(4):
            b.advance(45000)
            self.auto_replan(b, accepted=False, refused="origin-behind-rider")
        watch = self.run_stream(b, finalize=False)
        found = self.find(watch, "reroute-storm")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["context"]["refusedBecause"],
                         "origin-behind-rider")
        self.assertIs(found[0]["context"]["accepted"], False)

    def test_periodic_snapshots_are_never_a_replan(self):
        """A rider waiting fifteen minutes for a bus produces ten of these
        and has re-planned nothing. Ten captures, no count, no storm."""
        b = StreamBuilder().start().advance(1000).progress(stops=5, dest=1700.0)
        for _ in range(10):
            b.advance(90000).action("REROUTE_SNAPSHOT", {"reason": "periodic"})
        watch = self.run_stream(b, finalize=False)
        trip = watch.trips[SESSION]
        self.assertEqual(list(trip.reroute_times), [])
        self.assertEqual(trip.dest_replans_since_gain, 0)
        self.assertEqual(self.find(watch, "reroute-storm"), [])

    def test_a_snapshot_with_an_unexpected_reason_is_logged_not_counted(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5, dest=1700.0)
        for _ in range(4):
            b.advance(90000).action("REROUTE_SNAPSHOT", {"reason": "swap"})
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(list(watch.trips[SESSION].reroute_times), [])
        self.assertTrue(watch.trips[SESSION].snapshot_reason_logged)

    def test_a_quiet_replan_does_not_touch_replan_not_converging(self):
        """Scope. 17.9d is the storm counter; replan-not-converging is a
        PAGE built on START_REROUTE and is left exactly as it was until
        there is ride evidence to change it on."""
        b = StreamBuilder().start().advance(1000).progress(stops=5, dest=1700.0)
        for _ in range(4):
            b.advance(45000)
            self.auto_replan(b)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(watch.trips[SESSION].dest_replans_since_gain, 0)
        self.assertEqual(self.find(watch, "replan-not-converging"), [])


class TestOnboardAnchorNeedsADirection(RuleTestCase):
    """17.9c: distance alone cannot establish "behind".

    2026-09-15 15:46:02 the rider was at 44.86543, -93.30193 — 103 m past
    Knox Ave & 76th St — and the anchor was I-35W & 66th St Station, 2044 m
    NORTH, with the Orange Line running northbound. The anchor was 2 km
    AHEAD. The tell is the rest of the list: the next candidate (I-35W & Lake
    St) was 9.5 km out, so the list recedes. On 09-13's true positive the
    next candidate (Capitol / Rice St, 3230 m) was NEARER than the anchor
    (Union Depot, 4760 m): the list walked back toward the rider.
    """

    ANCHOR = ("1:48084", "I-35W & 66th St Station", T0 + 60000)
    TAIL_AHEAD = ("1:17780", "I-35W & Lake St Station", T0 + 120000)
    TAIL_BEHIND = ("1:56027", "Capitol / Rice St Station", T0 + 120000)

    def flow(self, anchor_m, tail, tail_m, place_tail=True):
        b = StreamBuilder()
        b.start().advance(1000).progress(leg=1, prog=10.0)
        b.advance(1000).position()
        b.advance(3000).onboard_optimize([self.ANCHOR, tail])
        b.advance(7000).candidate_snapshot(self.ANCHOR[1], self.ANCHOR[2],
                                           metres=anchor_m)
        if place_tail:
            b.candidate_snapshot(tail[1], tail[2], metres=tail_m)
        return self.run_stream(b, finalize=False)

    def test_an_anchor_ahead_of_the_rider_says_nothing(self):
        """Fails on the old rule, which fired on 2044 m alone."""
        watch = self.flow(2044.0, self.TAIL_AHEAD, 9500.0)
        self.assertEqual(self.find(watch, "onboard-anchor-behind-rider"), [],
                         self.rules(watch))

    def test_an_anchor_behind_the_rider_still_fires(self):
        watch = self.flow(4760.0, self.TAIL_BEHIND, 3230.0)
        found = self.find(watch, "onboard-anchor-behind-rider")
        self.assertEqual(len(found), 1, self.rules(watch))
        ctx = found[0]["context"]
        self.assertEqual(ctx["nearestLaterStop"], "Capitol / Rice St Station")
        self.assertAlmostEqual(ctx["nearestLaterDistanceM"], 3230.0, delta=5.0)

    def test_an_unplaced_tail_convicts_nobody(self):
        """No snapshot came back for any later candidate, so there is no
        direction test to run. Fails closed rather than guessing."""
        watch = self.flow(4760.0, self.TAIL_BEHIND, 3230.0, place_tail=False)
        self.assertEqual(self.find(watch, "onboard-anchor-behind-rider"), [])

    def test_a_later_snapshot_can_still_convict_the_anchor(self):
        """Snapshots come back in plan-completion order, not list order — on
        09-13 Capitol / Rice St landed 349 ms BEFORE Union Depot and Prospect
        Park five seconds after. A first tail that looks 'ahead' must not
        latch the verdict shut."""
        b = StreamBuilder()
        b.start().advance(1000).progress(leg=1, prog=10.0)
        b.advance(1000).position()
        far = ("1:56040", "Prospect Park Station", T0 + 180000)
        b.advance(3000).onboard_optimize(
            [self.ANCHOR, self.TAIL_BEHIND, far])
        b.advance(7000).candidate_snapshot(self.ANCHOR[1], self.ANCHOR[2],
                                           metres=4760.0)
        b.advance(100).candidate_snapshot(far[1], far[2], metres=9000.0)
        b.advance(100).candidate_snapshot(self.TAIL_BEHIND[1],
                                          self.TAIL_BEHIND[2], metres=3230.0)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "onboard-anchor-behind-rider")),
                         1, self.rules(watch))

    def test_the_margin_keeps_a_near_tie_quiet(self):
        """A later stop a hundred metres nearer is stop spacing and GPS, not
        a list built from the wrong end."""
        watch = self.flow(4760.0, self.TAIL_BEHIND, 4700.0)
        self.assertEqual(self.find(watch, "onboard-anchor-behind-rider"), [])


class TestSessionRestartWhileAboard(RuleTestCase):
    """17.7: the app relaunched under a rider who was on the bus.

    2026-09-15 15:49:45 (and 15:47:11 before it): `record-mode` / `start` /
    `resumed-session`, RESUME_GO_MODE, `bundle_hold`, then `bundle_health` /
    `bundle_apply` five seconds later — the crash-recovery path.
    STOP_GO_MODE came 24 s after the second one.
    """

    def resumed_session(self):
        return {"kind": "session", "event": "resumed-session"}

    def ride(self, riding=True, marker="resumed-session", both=False):
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        if riding:
            b.advance(1000).riding().vehicle_match()
        b.advance(60000)
        if marker == "resumed-session" or both:
            b._envelope(kind="session", event="resumed-session")
        if marker == "RESUME_GO_MODE" or both:
            b.advance(3).action("RESUME_GO_MODE", transit_itinerary())
        return self.run_stream(b, finalize=False)

    def test_a_relaunch_while_aboard_pages(self):
        """Fails on the old rules: nothing watched for this at all."""
        watch = self.ride()
        found = self.find(watch, "session-restart-while-aboard")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "page")
        self.assertEqual(found[0]["context"]["marker"], "resumed-session")
        self.assertEqual(found[0]["context"]["restartCount"], 1)

    def test_resume_go_mode_alone_is_enough(self):
        """The app keeps its session id across the relaunch, so the action is
        sometimes the only marker that reaches a rule."""
        watch = self.ride(marker="RESUME_GO_MODE")
        found = self.find(watch, "session-restart-while-aboard")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["context"]["marker"], "RESUME_GO_MODE")

    def test_one_relaunch_reported_twice_is_one_finding(self):
        """`resumed-session` and RESUME_GO_MODE land 3 ms apart."""
        watch = self.ride(both=True)
        self.assertEqual(len(self.find(watch, "session-restart-while-aboard")),
                         1)

    def test_a_relaunch_with_no_riding_fact_does_not_page(self):
        """The rider is on a bike or standing at a stop: no aboard page. Since
        37.2 it is a `session-restart-in-trip` warn instead (see
        TestSessionRestartInTrip)."""
        watch = self.ride(riding=False)
        self.assertEqual(self.find(watch, "session-restart-while-aboard"), [])
        found = self.find(watch, "session-restart-in-trip")
        self.assertEqual([f["severity"] for f in found], ["warn"])

    def test_the_second_relaunch_is_filed_but_does_not_page(self):
        """09-15 ride A relaunched at 15:47:11 and again at 15:49:45. The
        second is news for the report; it is not worth the ride's other
        interrupt."""
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        b.advance(1000).riding().vehicle_match()
        b.advance(60000)._envelope(kind="session", event="resumed-session")
        b.advance(150000)._envelope(kind="session", event="resumed-session")
        watch = self.run_stream(b, finalize=False)
        found = self.find(watch, "session-restart-while-aboard")
        self.assertEqual([f["severity"] for f in found], ["page", "warn"])
        self.assertEqual(found[1]["context"]["restartCount"], 2)
        self.assertIn("2 in this ride", found[1]["summary"])

    def test_resumed_trip_does_not_also_fire(self):
        """`resumed-trip` is about a ride that arrives with no START_GO_MODE
        anywhere and is reached only from _maybe_adopt. This one arrives
        inside a trip the daemon opened itself, so the two cannot collide."""
        watch = self.ride()
        self.assertEqual(self.find(watch, "resumed-trip"), [])

    def test_it_says_nothing_after_arrival(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        b.advance(1000).riding().vehicle_match()
        b.advance(1000).action("SET_ARRIVED", {})
        b.advance(60000)._envelope(kind="session", event="resumed-session")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "session-restart-while-aboard"), [])


class TestNoteUnverifiable(RuleTestCase):
    """17.11: "Clicking does nothing", and nothing records a click.

    2026-09-15 15:53:50.965, six seconds after a cold start and twenty before
    BEGIN_ONBOARD_FLOW, with a screenshot. Everything around it is machinery:
    LOCATION_CHANGE 15:53:41 (to /feedback, which is the note being written),
    `bundle_apply` 15:53:44. And FIND_FEEDS_ERROR at 15:53:59.330 says
    "Request timed out after 20000 ms", so a request issued 15:53:39.330 was
    still hanging when the rider tapped.
    """

    def timeout_error(self, b, ms=20000, typ="FIND_FEEDS_ERROR"):
        return b.action(typ, {"__error": True,
                              "message": "Request timed out after %d ms" % ms,
                              "name": "Error"})

    def tick(self, watch, ms=None):
        watch.clock_ms += (ride_watch.NOTE_EVIDENCE_GRACE_MS + 1000
                           if ms is None else ms)
        watch.check_timers()
        return watch

    def test_a_note_with_no_gesture_behind_it_is_a_finding(self):
        """Fails on the old rules: nothing correlated a note with what the
        rider had been touching."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(120000).note("Clicking does nothing")
        watch = self.run_stream(b, finalize=False)
        self.tick(watch)
        found = self.find(watch, "note-unverifiable")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")
        ctx = found[0]["context"]
        self.assertTrue(ctx["noGestureRecord"])
        self.assertIsNone(ctx["inFlightTimeout"])
        self.assertEqual(ctx["tapInstrumentation"], "absent")

    def test_a_note_inside_a_timeout_window_is_a_finding_even_with_a_gesture(self):
        """The other half: the rider had touched something, and the app was
        stalled on a 20 s request while they did."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).action("SET_MAP_FOLLOW", False)
        b.advance(5000).note("Clicking does nothing")
        b.advance(5000)
        self.timeout_error(b)
        watch = self.run_stream(b, finalize=False)
        self.tick(watch)
        found = self.find(watch, "note-unverifiable")
        self.assertEqual(len(found), 1, self.rules(watch))
        ctx = found[0]["context"]
        self.assertFalse(ctx["noGestureRecord"])
        self.assertEqual(ctx["inFlightTimeout"]["type"], "FIND_FEEDS_ERROR")
        self.assertEqual(ctx["inFlightTimeout"]["timeoutMs"], 20000)

    def test_a_note_with_a_recent_gesture_and_no_timeout_says_nothing(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).action("SET_GO_MODE_ACTIVE_LEG", {"index": 1})
        b.advance(22000).note("Why a 30 minute wait for the green line???")
        watch = self.run_stream(b, finalize=False)
        self.tick(watch)
        self.assertEqual(self.find(watch, "note-unverifiable"), [])

    def test_a_tap_record_the_client_does_not_send_yet_would_silence_it(self):
        """The rule retires itself. A parallel change is adding tap records to
        the client; any of them counts as a gesture, so once they land this
        stops firing without another daemon change."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).action("GO_MODE_UI_TAP", {"control": "alight-row"})
        b.advance(5000).note("Clicking does nothing")
        watch = self.run_stream(b, finalize=False)
        self.tick(watch)
        self.assertEqual(self.find(watch, "note-unverifiable"), [])

    def test_the_feedback_navigation_is_not_a_gesture(self):
        """SET_GO_MODE_BACKGROUNDED + SET_MOBILE_SCREEN + a LOCATION_CHANGE to
        /feedback precede every note in both 09-15 rides. Counting them would
        make this rule dead on arrival."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(120000).action("SET_GO_MODE_BACKGROUNDED", True)
        b.action("SET_MOBILE_SCREEN", 8).location("/feedback")
        b.advance(5000).note("Clicking does nothing")
        watch = self.run_stream(b, finalize=False)
        self.tick(watch)
        self.assertEqual(len(self.find(watch, "note-unverifiable")), 1)

    def test_it_fires_once_a_ride(self):
        """A ride's notes come in fours and the statement is the same one
        every time."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(120000).note("Clicking does nothing")
        b.advance(30000).note("Still nothing")
        b.advance(30000).note("Nothing again")
        watch = self.run_stream(b, finalize=False)
        for _ in range(4):
            self.tick(watch, ms=20000)
        self.assertEqual(len(self.find(watch, "note-unverifiable")), 1)

    def test_a_note_before_the_ride_is_held_for_the_trip_that_follows(self):
        """The 15:53:50 note landed 2m23s before its ride's START_GO_MODE, so
        every trip guess in _on_rider_note came back empty and until now the
        note was only logged."""
        b = StreamBuilder()
        b.advance(1000).note("Clicking does nothing",
                             image="/home/rwt/otp-debug-logs/feedback/x.jpg")
        b.advance(5000)
        self.timeout_error(b)
        b.advance(ride_watch.NOTE_EVIDENCE_GRACE_MS + 1000)
        b.position()                      # a tick, to resolve the note
        b.advance(120000).start()
        watch = self.run_stream(b, finalize=False)
        found = self.find(watch, "note-unverifiable")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["session"], SESSION)
        self.assertEqual(found[0]["context"]["image"],
                         "/home/rwt/otp-debug-logs/feedback/x.jpg")

    def test_a_held_note_does_not_fire_again_on_its_new_trip(self):
        b = StreamBuilder()
        b.advance(1000).note("Clicking does nothing")
        b.advance(5000)
        self.timeout_error(b)
        b.advance(ride_watch.NOTE_EVIDENCE_GRACE_MS + 1000).position()
        b.advance(120000).start().advance(1000).progress(stops=5)
        b.advance(120000).note("And again")
        watch = self.run_stream(b, finalize=False)
        self.tick(watch)
        self.assertEqual(len(self.find(watch, "note-unverifiable")), 1)

    def test_replay_eof_resolves_a_note_still_inside_its_window(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(120000).note("Clicking does nothing")
        watch = self.run_stream(b)            # finalize_replay
        self.assertEqual(len(self.find(watch, "note-unverifiable")), 1)

    def test_a_timeout_that_ended_before_the_note_is_not_in_flight(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).action("SET_MAP_FOLLOW", False)
        self.timeout_error(b)                 # window ends here
        b.advance(5000).note("Clicking does nothing")
        watch = self.run_stream(b, finalize=False)
        self.tick(watch)
        self.assertEqual(self.find(watch, "note-unverifiable"), [])

    def test_an_error_that_did_not_time_out_is_not_a_window(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).action("SET_MAP_FOLLOW", False)
        b.advance(5000).note("Clicking does nothing")
        b.advance(5000).action("FIND_TRIP_ERROR",
                               {"__error": True, "message": "Load failed",
                                "name": "TypeError"})
        watch = self.run_stream(b, finalize=False)
        self.tick(watch)
        self.assertEqual(self.find(watch, "note-unverifiable"), [])

    def test_the_structured_timeout_shape_is_read_too(self):
        """ROUTING_ERROR carries {timedOut, timeoutMs, url} rather than a
        message; both shapes are in the 09-15 stream."""
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(1000).action("SET_MAP_FOLLOW", False)
        b.advance(5000).note("Clicking does nothing")
        b.advance(5000).action("ROUTING_ERROR", {
            "error": {"timedOut": True, "timeoutMs": 20000,
                      "url": "https://api.transit-nav.com:9966/otp/gtfs/v1"},
            "searchId": "e1c8rn6xf"})
        watch = self.run_stream(b, finalize=False)
        self.tick(watch)
        found = self.find(watch, "note-unverifiable")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["context"]["inFlightTimeout"]["type"],
                         "ROUTING_ERROR")

    def test_the_note_itself_is_still_an_ordinary_finding(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(120000).note("Clicking does nothing")
        watch = self.run_stream(b, finalize=False)
        self.tick(watch)
        self.assertEqual(len(self.find(watch, "rider-note")), 1)

    def test_it_never_costs_the_rider_a_page(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        b.advance(120000).note("Clicking does nothing")
        watch = self.run_stream(b, finalize=False)
        self.tick(watch)
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])


class TestAppendDaemonSections(RuleTestCase):
    """72.2: the daemon appends its own Faster-route offers / Auto blocks.

    The 10-26 12:14 wrap-up wrote its own layout and dropped both blocks that
    the request carried; 28 of 29 October reports lacked the offers heading.
    """

    FASTER = ["## Faster-route offers (0)", "", "- (none)", "",
              "## Aboard recorder cadence", "",
              "- median spacing of REROUTE_SNAPSHOTs while aboard: 364 s over"
              " 3 gaps (min 363 s, max 364 s; 18 snapshots in all)", ""]
    AUTO = ["## Auto", "", "- Presets: leastBike, simplest, fastest",
            "- 12:14:09 Auto on (leastBike)", "- Switches: 0, undos: 0",
            "- Held: 0", ""]

    def setUp(self):
        super().setUp()
        self.plan = os.path.join(self.tmp, "backlog.md")
        self.record = os.path.join(self.tmp, "record.md")
        for p in (self.plan, self.record):
            with open(p, "w") as f:
                f.write("# open rows\n")

    def ended_ride(self, faster=True, auto=True, request=True):
        thread = StubThread()
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        b.advance(1000).stop()
        watch = self.run_stream(b, finalize=False, thread=thread)
        entry = watch.report_deadlines[0]
        self.report = entry["reportPath"]
        self.req = entry["requestPath"]
        if request:
            with open(self.req) as f:
                req = json.load(f)
            req.pop("fasterRouteSection", None)
            req.pop("autoSection", None)
            if faster:
                req["fasterRouteSection"] = self.FASTER
            if auto:
                req["autoSection"] = self.AUTO
            with open(self.req, "w") as f:
                json.dump(req, f)
        else:
            os.remove(self.req)
        return watch

    def write_report(self, body, bugs=0):
        with open(self.report, "w") as f:
            f.write("# Ride report\n\n" + body)
            if bugs:
                f.write("## 1. Broken - REAL BUG\n\nevidence\n")
            else:
                f.write("## 1. Fine - app-behaved-correctly\n")

    def text(self):
        with open(self.report) as f:
            return f.read()

    def settle_zero(self, watch):
        watch.clock_ms += 1000
        watch.check_timers()
        watch.clock_ms += ride_watch.REPORT_QUIET_MS
        watch.check_timers()

    def test_a_zero_report_gets_both_blocks_verbatim_after_the_quiet_period(self):
        watch = self.ended_ride()
        self.write_report("Triage.\n\n")
        watch.clock_ms += 1000
        watch.check_timers()
        watch.clock_ms += 120 * 1000
        watch.check_timers()
        self.assertNotIn("## Faster-route offers", self.text())   # not before
        watch.clock_ms += ride_watch.REPORT_QUIET_MS
        watch.check_timers()
        t = self.text()
        self.assertEqual(watch.report_deadlines, [])
        self.assertTrue(t.endswith("\n".join(self.FASTER).strip("\n") + "\n\n"
                                   + "\n".join(self.AUTO).strip("\n") + "\n"), t)
        self.assertEqual(t.count("## Faster-route offers"), 1)
        self.assertEqual(t.count("\n## Auto\n"), 1)

    def test_a_second_call_changes_nothing(self):
        watch = self.ended_ride()
        self.write_report("Triage.\n\n")
        self.settle_zero(watch)
        once = self.text()
        watch._append_daemon_sections({"reportPath": self.report,
                                       "requestPath": self.req})
        self.assertEqual(self.text(), once)

    def test_an_existing_offers_heading_is_not_duplicated_but_auto_is_added(self):
        watch = self.ended_ride()
        self.write_report("## Faster-route offers\n\nwritten by hand\n\n")
        self.settle_zero(watch)
        t = self.text()
        self.assertEqual(t.count("## Faster-route offers"), 1)
        self.assertIn("written by hand", t)
        self.assertTrue(t.endswith("\n".join(self.AUTO).strip("\n") + "\n"), t)

    def test_no_auto_section_means_no_auto_heading(self):
        watch = self.ended_ride(auto=False)
        self.write_report("Triage.\n\n")
        self.settle_zero(watch)
        t = self.text()
        self.assertIn("## Faster-route offers (0)", t)
        self.assertNotIn("\n## Auto", t)

    def test_a_real_bug_report_waits_for_promotion(self):
        watch = self.ended_ride()
        self.write_report("Triage.\n\n", bugs=1)
        watch.clock_ms += 1000
        watch.check_timers()
        watch.clock_ms += ride_watch.REPORT_QUIET_MS + 1000
        watch.check_timers()
        self.assertEqual(len(watch.report_deadlines), 1)       # held
        self.assertNotIn("## Faster-route offers", self.text())
        with open(self.plan, "a") as f:
            f.write("\n| 18.1 | **a new row** | ride `%s` |\n" % SESSION)
        watch.clock_ms += 1000
        watch.check_timers()
        self.assertEqual(watch.report_deadlines, [])
        self.assertIn("## Faster-route offers (0)", self.text())
        self.assertIn("\n## Auto\n", self.text())

    def test_a_real_bug_report_gets_the_blocks_when_the_window_expires(self):
        watch = self.ended_ride()
        self.write_report("Triage.\n\n", bugs=1)
        watch.clock_ms += 1000
        watch.check_timers()
        watch.clock_ms += ride_watch.PROMOTION_DEADLINE_MS + 1000
        watch.check_timers()
        self.assertEqual(watch.report_deadlines, [])
        self.assertIn("## Faster-route offers (0)", self.text())

    def test_a_missing_request_leaves_the_report_alone_and_raises_nothing(self):
        watch = self.ended_ride(request=False)
        self.write_report("Triage.\n\n")
        before = self.text()
        self.settle_zero(watch)
        self.assertEqual(self.text(), before)
        self.assertEqual(watch.report_deadlines, [])

    def test_an_unreadable_request_or_missing_report_is_skipped(self):
        watch = self.ended_ride()
        with open(self.req, "w") as f:
            f.write("{not json")
        self.write_report("Triage.\n\n")
        before = self.text()
        watch._append_daemon_sections({"reportPath": self.report,
                                       "requestPath": self.req})
        self.assertEqual(self.text(), before)
        watch._append_daemon_sections({"reportPath": self.report + ".none",
                                       "requestPath": self.req})
        watch._append_daemon_sections({})

    def test_the_10_26_request_regression(self):
        """Request report-request-mvpik996-01erej-1214.json, the sections
        inlined: the wrap-up wrote Triage / Rows this ride tested / Replay
        only and neither block."""
        faster = ["## Faster-route offers (0)", "", "- (none)", "",
                  "## Aboard recorder cadence", "",
                  "- median spacing of REROUTE_SNAPSHOTs while aboard: 364 s"
                  " over 3 gaps (min 363 s, max 364 s; 18 snapshots in all)",
                  ""]
        auto = ["## Auto", "", "- Presets: leastBike, simplest, fastest",
                "- 12:14:09 Auto on (leastBike)",
                "- 12:17:21 Auto on (leastBike)",
                "- 12:17:26 Auto on (simplest)",
                "- 12:17:30 Auto on (fastest)",
                "- Switches: 0, undos: 0", "- Held: 0", ""]
        watch = self.ended_ride()
        with open(self.req) as f:
            req = json.load(f)
        req["fasterRouteSection"], req["autoSection"] = faster, auto
        with open(self.req, "w") as f:
            json.dump(req, f)
        self.write_report("## Triage\n\nx\n\n## Rows this ride tested\n\n"
                          "y\n\n## Replay only\n\nz\n\n")
        self.settle_zero(watch)
        t = self.text()
        self.assertTrue(t.endswith("\n".join(faster).strip("\n") + "\n\n"
                                   + "\n".join(auto).strip("\n") + "\n"), t)


class TestPromotionGate(RuleTestCase):
    """15.8's second mechanism: a wrap-up is not done when the file appears.

    Until 2026-09-17 _check_report_deadlines took os.path.exists(reportPath)
    as the wrap-up being over and scheduled the reap in the same tick, so the
    promotion step — which both prompts put after the report — had
    THREAD_REAP_GRACE_MS, 120 s. On 09-15 ng2uqc's report landed 15:53:04 and
    the pane went at 15:55:05; 8lyyq1's went the same way; neither plan file
    was touched after 13:42.
    """

    def ended_ride(self, real_bugs=1, fresh_plans=True):
        # A backlog and a record file of our own, written BEFORE the ride
        # ends: a test must never read or write the rider's real plan, and
        # since 24.2 the arm reads both files rather than only hashing them.
        # quiet_watch points plan_paths at these two names.
        self.plan = os.path.join(self.tmp, "backlog.md")
        self.record = os.path.join(self.tmp, "record.md")
        for p in (self.plan, self.record):
            if fresh_plans or not os.path.exists(p):
                with open(p, "w") as f:
                    f.write("# open rows\n")
        thread = StubThread()
        b = StreamBuilder().start().advance(1000).progress(stops=6, prog=20.0)
        b.advance(1000).progress(stops=1, prog=21.0)
        b.advance(1000).stop()
        watch = self.run_stream(b, finalize=False, thread=thread)
        self.assertEqual(watch.plan_paths, [self.plan, self.record])
        self.report = watch.report_deadlines[0]["reportPath"]
        self.thread = thread
        self.real_bugs = real_bugs
        return watch

    def write_report(self, n=1):
        with open(self.report, "w") as f:
            f.write("# Ride report\n\n")
            for i in range(n):
                f.write("## %d. Something went wrong — REAL BUG\n\n"
                        "evidence\n\n" % (i + 1))
            if not n:
                f.write("## 1. Surprising but fine"
                        " — app-behaved-correctly\n")

    def promote(self, path=None):
        """A row that names the ride, which is what a promotion looks like.

        The session id is there because the backlog's own convention puts it
        there — a tier header names the ride it was opened from — and because
        since 24.2 that is what the daemon reads. See
        test_a_plan_change_that_does_not_name_the_ride_is_not_a_promotion.
        """
        with open(path or self.plan, "a") as f:
            f.write("\n| 18.1 | **a new row** | ride `%s`, evidence |\n"
                    % SESSION)

    def churn(self, path=None):
        """Somebody else writing to the same file. 24.2, exactly: on
        2026-09-21 16:44:30 the pipeline session put "ON DEV as 2026.0921.1"
        onto eight rows of a ride it had nothing to do with."""
        with open(path or self.plan, "a") as f:
            f.write("\n| 3.7 | **an unrelated row** | ON DEV as"
                    " 2026.0921.1 |\n")

    def fallbacks(self, watch):
        return [p for p in watch.push_log
                if p["kind"] in ("fallback", "promotion")]

    def test_the_report_landing_no_longer_ends_the_wrap_up(self):
        """Fails on the old code, which cleared the deadline and scheduled the
        reap on the same tick the file appeared."""
        watch = self.ended_ride()
        self.write_report()
        watch.clock_ms += 1000
        watch.check_timers()
        self.assertEqual(len(watch.report_deadlines), 1)
        self.assertEqual(watch.thread_reaps, [])
        self.assertEqual(watch.report_deadlines[0]["realBugs"], 1)

    def test_the_console_survives_the_old_two_minute_grace(self):
        """The whole of the failure: 120 s was the promotion window."""
        watch = self.ended_ride()
        self.write_report()
        watch.clock_ms += 1000
        watch.check_timers()
        watch.clock_ms += ride_watch.THREAD_REAP_GRACE_MS + 60000
        watch.check_timers()
        self.assertEqual(self.thread.kills, [])
        self.assertEqual(len(watch.report_deadlines), 1)

    def test_a_backlog_that_moves_settles_the_wrap_up(self):
        watch = self.ended_ride()
        self.write_report()
        watch.clock_ms += 1000
        watch.check_timers()
        self.promote()
        watch.clock_ms += 1000
        watch.check_timers()
        self.assertEqual(watch.report_deadlines, [])
        self.assertEqual([r["why"] for r in watch.thread_reaps],
                         ["wrap-up landed and promoted"])
        self.assertEqual(self.fallbacks(watch), [])

    def test_the_record_file_counts_as_promotion_too(self):
        """A wrap-up whose findings all dedupe onto existing rows edits the
        backlog; one that closes a row moves it into the record. Both are the
        step doing its job."""
        watch = self.ended_ride()
        self.write_report()
        watch.clock_ms += 1000
        watch.check_timers()
        self.promote(self.record)
        watch.clock_ms += 1000
        watch.check_timers()
        self.assertEqual(watch.report_deadlines, [])
        self.assertEqual(self.fallbacks(watch), [])

    def test_a_zero_report_settles_only_after_it_stops_changing(self):
        """64.4: a clean ride must not hold a console open for eight minutes,
        but a 0 is only final once the report has been quiet for
        REPORT_QUIET_MS."""
        watch = self.ended_ride()
        self.write_report(n=0)
        watch.clock_ms += 1000
        watch.check_timers()
        watch.clock_ms += 120 * 1000
        watch.check_timers()
        self.assertEqual(len(watch.report_deadlines), 1)   # old code reaped here
        self.assertEqual(watch.thread_reaps, [])
        watch.clock_ms += ride_watch.REPORT_QUIET_MS
        watch.check_timers()
        self.assertEqual(watch.report_deadlines, [])
        self.assertEqual([r["why"] for r in watch.thread_reaps],
                         ["wrap-up landed, nothing to promote"])
        self.assertEqual(self.fallbacks(watch), [])

    def test_a_zero_report_rewritten_with_bugs_opens_the_hold(self):
        watch = self.ended_ride()
        self.write_report(n=0)
        watch.clock_ms += 1000
        watch.check_timers()
        watch.clock_ms += 110 * 1000
        watch.check_timers()
        self.write_report(n=3)
        watch.clock_ms += 1000
        watch.check_timers()
        self.assertEqual(watch.report_deadlines[0]["realBugs"], 3)
        watch.clock_ms += ride_watch.REPORT_QUIET_MS + 1000
        watch.check_timers()
        self.assertEqual(len(watch.report_deadlines), 1)   # held, not reaped
        self.assertEqual(watch.thread_reaps, [])
        self.promote(self.plan)
        watch.clock_ms += 1000
        watch.check_timers()
        self.assertEqual(watch.report_deadlines, [])
        self.assertEqual([r["why"] for r in watch.thread_reaps],
                         ["wrap-up landed and promoted"])

    def test_the_window_expires_and_pages_once(self):
        watch = self.ended_ride()
        self.write_report(n=3)
        watch.clock_ms += 1000
        watch.check_timers()
        watch.clock_ms += ride_watch.PROMOTION_DEADLINE_MS + 1000
        watch.check_timers()
        pages = self.fallbacks(watch)
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0]["kind"], "promotion")
        self.assertIn("3 real bug(s)", pages[0]["body"])
        self.assertEqual(watch.report_deadlines, [])
        self.assertEqual([r["why"] for r in watch.thread_reaps],
                         ["promotion deadline expired"])

    def test_it_pages_once_not_every_tick(self):
        watch = self.ended_ride()
        self.write_report()
        watch.clock_ms += 1000
        watch.check_timers()               # the report lands; window opens
        watch.clock_ms += ride_watch.PROMOTION_DEADLINE_MS + 1000
        watch.check_timers()
        for _ in range(5):
            watch.clock_ms += 60000
            watch.check_timers()
        self.assertEqual(len(self.fallbacks(watch)), 1)

    def test_it_never_pages_about_a_pane_this_daemon_killed(self):
        """The same protection the missing-report page already carries: the
        thread never had the window the deadline claims to have given it."""
        watch = self.ended_ride()
        self.write_report()
        watch.clock_ms += 1000
        watch.check_timers()
        pane = watch.report_deadlines[0]["tmux"]
        watch._panes_killed[pane] = watch.clock_ms
        watch.clock_ms += ride_watch.PROMOTION_DEADLINE_MS + 1000
        watch.check_timers()
        self.assertEqual(self.fallbacks(watch), [])
        self.assertEqual(watch.report_deadlines, [])

    def test_a_missing_report_still_pages_on_its_own_deadline(self):
        """The first gate is unchanged: no report at all is still the
        8/28 page, and the promotion window never opens."""
        watch = self.ended_ride()
        watch.clock_ms += ride_watch.REPORT_DEADLINE_MS + 1000
        watch.check_timers()
        pages = self.fallbacks(watch)
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0]["kind"], "fallback")
        self.assertIn("Report pending", pages[0]["body"])

    def test_an_entry_from_an_older_daemon_settles_on_the_report_alone(self):
        """state.json survives a restart, so an entry armed before this code
        existed has no baseline. It must not be held open forever."""
        watch = self.ended_ride()
        del watch.report_deadlines[0]["planDigests"]
        self.write_report()
        watch.clock_ms += 1000
        watch.check_timers()
        self.assertEqual(watch.report_deadlines, [])
        self.assertEqual([r["why"] for r in watch.thread_reaps],
                         ["wrap-up landed"])

    def test_the_gate_survives_a_daemon_restart(self):
        """Restart-on-commit happens to this process mid-evening, and the
        baseline has to outlive it — which is why it is a digest in
        state.json rather than an in-memory mtime."""
        watch = self.ended_ride()
        self.write_report()
        watch.clock_ms += 1000
        watch.check_timers()
        restarted = quiet_watch(self.tmp)
        restarted.plan_paths = [self.plan, self.record]
        self.assertEqual(len(restarted.report_deadlines), 1)
        self.assertEqual(restarted.report_deadlines[0]["planDigests"],
                         restarted._plan_digests())
        self.promote()
        restarted.clock_ms = watch.clock_ms + 1000
        restarted.check_timers()
        self.assertEqual(restarted.report_deadlines, [])

    def test_the_real_bug_count_reads_both_report_dialects(self):
        watch = self.ended_ride()
        for text, want in (
                ("# r\n\n## 1. x — REAL BUG\n## 2. y — REAL BUG\n", 2),
                ("# r\n\n## 1. x — **real-bug**\n", 1),
                ("# r\n\n### 15:46 — aboard-swap (page) -> **real-bug**\n", 1),
                ("# r\n\n## 1. x — app-behaved-correctly\n", 0),
                ("# r\n\nno verdict anywhere\n", 0)):
            with open(self.report, "w") as f:
                f.write(text.replace("\n", "\n"))
            self.assertEqual(watch._report_real_bugs(self.report), want, text)

    # -- 24.2: "promoted" means the backlog names THIS ride -----------------

    def test_a_plan_change_that_does_not_name_the_ride_is_not_a_promotion(self):
        """24.2, verbatim. 2026-09-21 16:44:19 the wrap-up wrote its report
        naming two real bugs and promoted nothing; at 16:44:30 the pipeline
        session wrote "ON DEV as 2026.0921.1" onto eight unrelated rows, and
        at 16:44:34 the daemon logged the ride as promoted — "changed since
        16:42:53" — and retired its console. `grep -c 8dz3ar` on the backlog
        was 0 at 17:15, and both bugs were promoted by hand hours later."""
        watch = self.ended_ride()
        self.write_report(n=2)
        watch.clock_ms += 1000
        watch.check_timers()
        self.churn()
        watch.clock_ms += 1000
        watch.check_timers()
        self.assertEqual(len(watch.report_deadlines), 1)
        self.assertEqual(watch.thread_reaps, [])
        self.assertEqual(self.fallbacks(watch), [])

    def test_the_churn_then_the_real_promotion_still_settles(self):
        """And the console is not lost by the churn: the row that does name
        the ride, written afterwards, still ends the wrap-up."""
        watch = self.ended_ride()
        self.write_report(n=2)
        watch.clock_ms += 1000
        watch.check_timers()
        self.churn()
        watch.clock_ms += 1000
        watch.check_timers()
        self.promote()
        watch.clock_ms += 1000
        watch.check_timers()
        self.assertEqual(watch.report_deadlines, [])
        self.assertEqual([r["why"] for r in watch.thread_reaps],
                         ["wrap-up landed and promoted"])

    def test_churn_alone_reaches_the_promotion_deadline_and_pages(self):
        """The failure the gate exists for: unrelated edits must not buy the
        wrap-up its way out, so the window runs out and the rider is told."""
        watch = self.ended_ride()
        self.write_report(n=2)
        watch.clock_ms += 1000
        watch.check_timers()
        for _ in range(4):
            self.churn()
            watch.clock_ms += 60000
            watch.check_timers()
        watch.clock_ms += ride_watch.PROMOTION_DEADLINE_MS + 1000
        watch.check_timers()
        pages = self.fallbacks(watch)
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0]["kind"], "promotion")
        self.assertIn("2 real bug(s)", pages[0]["body"])

    def test_the_report_filename_names_the_ride_too(self):
        """A row that cites the report rather than the session id — the
        backlog's other convention ("report `2026-09-21-8dz3ar.md` §3") —
        counts just the same."""
        watch = self.ended_ride()
        self.write_report()
        watch.clock_ms += 1000
        watch.check_timers()
        with open(self.plan, "a") as f:
            f.write("\n| 18.2 | **a row** | report `%s` §3 |\n"
                    % os.path.basename(self.report))
        watch.clock_ms += 1000
        watch.check_timers()
        self.assertEqual(watch.report_deadlines, [])

    def test_a_ride_the_backlog_already_names_can_still_be_promoted(self):
        """The baseline is the COUNT, not the presence. A tier opened earlier
        in the evening already names the session, and the wrap-up's own row
        has to be able to register against that."""
        with open(os.path.join(self.tmp, "backlog.md"), "w") as f:
            f.write("# open rows\n\n## Tier 24 — from ride `%s`\n" % SESSION)
        watch = self.ended_ride(fresh_plans=False)
        self.write_report()
        watch.clock_ms += 1000
        watch.check_timers()
        self.assertEqual(len(watch.report_deadlines), 1)
        self.promote()
        watch.clock_ms += 1000
        watch.check_timers()
        self.assertEqual(watch.report_deadlines, [])

    def test_the_token_baseline_survives_a_daemon_restart(self):
        """Same reason the digest does: restart-on-commit happens mid-evening
        and the entry is restored out of state.json."""
        watch = self.ended_ride()
        self.write_report()
        watch.clock_ms += 1000
        watch.check_timers()
        restarted = quiet_watch(self.tmp)
        entry = restarted.report_deadlines[0]
        self.assertIn(SESSION, entry["rideTokens"])
        self.assertEqual(set(entry["planMentions"]),
                         {self.plan, self.record})
        self.churn()
        restarted.clock_ms = watch.clock_ms + 1000
        restarted.check_timers()
        self.assertEqual(len(restarted.report_deadlines), 1)
        self.promote()
        restarted.clock_ms += 1000
        restarted.check_timers()
        self.assertEqual(restarted.report_deadlines, [])

    def test_an_entry_from_a_daemon_before_242_still_settles_on_a_change(self):
        """No token baseline means the old test is the only one available;
        applying the new one would hold such a wrap-up open for ever."""
        watch = self.ended_ride()
        self.write_report()
        watch.clock_ms += 1000
        watch.check_timers()
        del watch.report_deadlines[0]["rideTokens"]
        del watch.report_deadlines[0]["planMentions"]
        self.churn()
        watch.clock_ms += 1000
        watch.check_timers()
        self.assertEqual(watch.report_deadlines, [])

    def test_the_mention_count_is_read_once_per_file_version(self):
        """_settle_promotion runs on every tick of an open window and the
        plan files are half a megabyte each."""
        watch = self.ended_ride()
        self.write_report()
        watch.clock_ms += 1000
        watch.check_timers()
        self.churn()
        reads = []
        real = watch._plan_mentions

        def counted(tokens, only=None, digests=None):
            reads.append(sorted(only or watch.plan_paths))
            return real(tokens, only=only, digests=digests)

        watch._plan_mentions = counted
        watch.clock_ms += 1000
        watch.check_timers()
        cached = len(watch._plan_mention_cache)
        for _ in range(5):
            watch.clock_ms += 1000
            watch.check_timers()
        self.assertEqual(len(reads), 6)          # asked six times...
        # ...and read once: the five further ticks hit the cache, which is
        # keyed on the file's digest and so only grows when a file changes.
        self.assertEqual(len(watch._plan_mention_cache), cached)


class TestRide0915(unittest.TestCase):
    """Tier 17's daemon rows, replayed against the two afternoon rides.

    Ride A `mu346i5y-ng2uqc` 15:34:52-15:50:09, ride B `mu35fwv5-8lyyq1`
    15:53:39-16:03:33, both on dev bundle 2026.0915.1. Four rules mis-fired
    (17.9) and two events nothing watched for (17.7, 17.11).
    """

    RIDE_A = (1789504400000, 1789505420000)        # 15:33:20-15:50:20
    RIDE_B = (1789505600000, 1789505900000)        # 15:53:20-15:58:20

    def replay_window(self, window):
        tmp = tempfile.mkdtemp(prefix="ride-watch-0915-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch = quiet_watch(tmp)
        with open(REAL_LOG_0915) as f:
            for line in f:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                t = obj.get("t") or 0
                if window[0] <= t <= window[1]:
                    watch.process(obj)
        watch.finalize_replay()
        return watch

    def hits(self, watch, rule):
        return [f for f in watch.all_findings if f["rule"] == rule]

    @unittest.skipUnless(os.path.exists(REAL_LOG_0915),
                         "%s not present" % REAL_LOG_0915)
    def test_neither_aboard_swap_fires_any_more(self):
        """15:36:33 was the route-preserving boarded-earlier splice (17.9a);
        15:43:28 was the rider's own onboard pick (17.9b). Both paged."""
        watch = self.replay_window(self.RIDE_A)
        self.assertEqual(self.hits(watch, "aboard-swap"), [],
                         [f["time"] for f in watch.all_findings])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0915),
                         "%s not present" % REAL_LOG_0915)
    def test_the_anchor_two_kilometres_ahead_is_not_called_behind(self):
        """15:46:02: I-35W & 66th St Station, 2044 m north of a rider on a
        northbound Orange Line bus, with the next candidate 9.5 km further
        on. The list runs away from the rider (17.9c)."""
        watch = self.replay_window(self.RIDE_A)
        self.assertEqual(self.hits(watch, "onboard-anchor-behind-rider"), [])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0915),
                         "%s not present" % REAL_LOG_0915)
    def test_the_rider_s_four_reroutes_are_not_a_storm(self):
        """15:47:30 counted 15:42:54, 15:43:49, 15:46:02 and 15:47:30, all
        `autoApply: false` / `rider-reroute` (17.9d)."""
        watch = self.replay_window(self.RIDE_A)
        self.assertEqual(self.hits(watch, "reroute-storm"), [])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0915),
                         "%s not present" % REAL_LOG_0915)
    def test_both_mid_ride_relaunches_are_caught(self):
        """15:47:11.805 and 15:49:45.066, `riding` set across both (17.7).
        One page, one warn."""
        watch = self.replay_window(self.RIDE_A)
        found = self.hits(watch, "session-restart-while-aboard")
        self.assertEqual([f["tsMs"] for f in found],
                         [1789505231805, 1789505385066])
        self.assertEqual([f["severity"] for f in found], ["page", "warn"])
        self.assertEqual(found[0]["context"]["riding"]["tripId"], "1:1346665")

    @unittest.skipUnless(os.path.exists(REAL_LOG_0915),
                         "%s not present" % REAL_LOG_0915)
    def test_why_d_you_lose_my_bus_is_answered_not_filed_as_unanswerable(self):
        """15:46:42.801 "Why'd you lose my bus??" used to be the whole of
        note-unverifiable's case on this ride: a REALTIME_VEHICLE_POSITIONS_
        ERROR gave up at 15:46:42.988 after 20 000 ms, so a request was in
        flight across the note and the rule filed it as uncheckable (17.11,
        17.8).

        It is not uncheckable, and it never was. The note claims nothing about
        a control; it asks why the app lost the bus, and the stream says: the
        riding fact confirmed at 15:44:06.795 (ORANGE Downtown Minneapolis)
        was dropped by a bare CLEAR_RIDING at 15:46:22.706, twenty seconds
        before the rider typed. The scoped rule stands aside and
        riding-fact-dropped answers the question instead.
        """
        watch = self.replay_window(self.RIDE_A)
        self.assertEqual(self.hits(watch, "note-unverifiable"), [],
                         [f["rule"] for f in watch.all_findings])
        dropped = self.hits(watch, "riding-fact-dropped")
        self.assertEqual([f["tsMs"] for f in dropped], [1789505182706])
        self.assertEqual(dropped[0]["severity"], "warn")
        self.assertEqual(dropped[0]["context"]["label"],
                         "ORANGE Downtown Minneapolis")
        # ...and it lands before the note, which is the point: the report has
        # the answer in hand by the time it reads the question.
        self.assertLess(dropped[0]["tsMs"], 1789505202801)

    @unittest.skipUnless(os.path.exists(REAL_LOG_0915),
                         "%s not present" % REAL_LOG_0915)
    def test_clicking_does_nothing_reaches_a_report_at_all(self):
        """15:53:50.965, 2m23s before its ride's START_GO_MODE. Before this
        the daemon logged "rider note outside any trip" and that was the end
        of it; now it is held for the trip that follows, with both halves of
        the evidence (17.11)."""
        watch = self.replay_window(self.RIDE_B)
        found = self.hits(watch, "note-unverifiable")
        self.assertEqual(len(found), 1,
                         [f["rule"] for f in watch.all_findings])
        self.assertEqual(found[0]["tsMs"], 1789505630965)
        self.assertEqual(found[0]["session"], "mu35fwv5-8lyyq1")
        ctx = found[0]["context"]
        self.assertTrue(ctx["noGestureRecord"])
        self.assertEqual(ctx["inFlightTimeout"]["type"], "FIND_FEEDS_ERROR")
        self.assertEqual(
            ctx["image"],
            "/home/rwt/otp-debug-logs/feedback/mu35fwv5-8lyyq1-1789505630965.jpg")

    @unittest.skipUnless(os.path.exists(REAL_LOG_0915),
                         "%s not present" % REAL_LOG_0915)
    def test_ride_a_costs_the_rider_one_page_not_two(self):
        """Two aboard-swap pages before; one relaunch page now."""
        watch = self.replay_window(self.RIDE_A)
        pages = [f for f in watch.all_findings if f["severity"] == "page"]
        self.assertEqual([f["rule"] for f in pages],
                         ["session-restart-while-aboard"])


REAL_LOG_0917 = real_log("debug-2026-09-17.jsonl")
REAL_LOG_0918 = real_log("debug-2026-09-18.jsonl")


class TestSwapOntoTheRiddenTrip(RuleTestCase):
    """17.9a2: a replan onto the bus the rider is sitting in is not a swap.

    2026-09-17 17:59:24, six seconds after SET_RIDING trip 1:1346874:
    START_REROUTE {reason: "boarded-earlier", autoApply: true} and a plan whose
    BUS leg IS trip 1:1346874 — same route 1:904, same alight stop — arriving
    18:33:30 instead of 18:35:19. The arrival IMPROVED, so 17.9a's "routes and
    arrival unchanged" test failed open and the rule paged; that page was the
    ride's only one (`pagesSent: 1`).
    """

    def aboard(self, trip_id="1:100"):
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        b.advance(1000).riding(trip_id=trip_id)
        b.advance(59000).vehicle_match(trip_id=trip_id)
        return b

    def test_a_replan_onto_the_ridden_trip_with_a_better_arrival_is_quiet(self):
        """The 17:59:24 shape, and it fails on 17.9a alone: routes held, the
        ridden trip held, and the arrival two minutes EARLIER."""
        b = self.aboard()
        b.advance(1000).swap(route_id="1:5", short="5", trip_id="1:100",
                             end_offset=1690000)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "aboard-swap"), [],
                         self.rules(watch))

    def test_it_also_covers_the_first_sighting(self):
        """2026-09-15 15:36:33 measured in the day file: SET_RIDING carried
        trip 1:1346665 and the incoming plan's bus leg was trip 1:1346665. One
        test, both sightings — here with the arrival moved as well, so only the
        ridden-trip half can be what excuses it."""
        b = self.aboard(trip_id="1:1346665")
        b.advance(1000).swap(route_id="1:5", short="5", trip_id="1:1346665",
                             end_offset=2400000)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "aboard-swap"), [],
                         self.rules(watch))

    def test_a_replan_onto_a_different_trip_still_pages(self):
        """The thing the rule is FOR: same route, but the plan now names a bus
        the rider is not on."""
        b = self.aboard()
        b.advance(1000).swap(route_id="1:5", short="5", trip_id="1:400",
                             end_offset=2400000)
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "aboard-swap")), 1)

    def test_a_plan_with_no_trip_ids_is_judged_not_excused(self):
        """An itinerary whose transit leg carries no tripId cannot be matched
        against the rider's vehicle, so the exemption fails closed."""
        b = self.aboard()
        itin = replacement_itinerary(route_id="1:5", short="5",
                                     end_offset=2400000)
        itin["itinerary"]["legs"][1]["tripId"] = None
        b.advance(1000).action("START_GO_MODE", itin)
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "aboard-swap")), 1)

    def test_the_ridden_trip_on_a_non_transit_leg_does_not_excuse(self):
        """Only a transit leg can carry the rider's vehicle. A walk leg that
        happens to have the id stamped on it is not the rider's bus."""
        b = self.aboard()
        itin = replacement_itinerary(route_id="1:21", short="21",
                                     trip_id="1:400", end_offset=2400000)
        itin["itinerary"]["legs"][2]["tripId"] = "1:100"
        b.advance(1000).action("START_GO_MODE", itin)
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "aboard-swap")), 1)

    def test_any_transit_leg_counts_not_only_the_first(self):
        """The splice does not always make the ridden trip leg 0 — on
        2026-08-31 17:15:01 it did, on 09-15 15:36:33 it did, but the daemon
        should care that the plan still contains the rider's vehicle, not
        where."""
        b = self.aboard()
        itin = replacement_itinerary(route_id="1:21", short="21",
                                     trip_id="1:400", end_offset=2400000)
        itin["itinerary"]["legs"].append(
            {"mode": "BUS", "transitLeg": True, "routeId": "1:5",
             "tripId": "1:100", "headsign": "Downtown",
             "from": {"name": "Stop B"}, "to": {"name": "Work"}})
        b.advance(1000).action("START_GO_MODE", itin)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "aboard-swap"), [],
                         self.rules(watch))

    @unittest.skipUnless(os.path.exists(REAL_LOG_0917),
                         "%s not present" % REAL_LOG_0917)
    def test_the_real_1759_swap_costs_the_ride_no_page(self):
        """The whole of ride 1 through the real code path: the only page it
        ever sent is gone and the ride ends with its budget intact."""
        tmp = tempfile.mkdtemp(prefix="ride-watch-0917-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch = quiet_watch(tmp)
        with open(REAL_LOG_0917) as f:
            for line in f:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("session") == "mu63yfrb-ekv1fl":
                    watch.process(obj)
        watch.finalize_replay()
        self.assertEqual(self.find(watch, "aboard-swap"), [],
                         self.rules(watch))
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])


class TestPositionTeleport(RuleTestCase):
    """18.3a: nothing watched the position stream itself.

    2026-09-17 ride `mu63yfrb-ekv1fl`: ten consecutive-fix jumps over 100 m,
    seven of them over 150 m, the fixes alternating between two tracks 200-310
    m apart that each advanced at bike speed and each stopped at the same red
    light. Everything downstream was computed off whichever one arrived, and
    the only rule that ever noticed was progress-without-motion at 18:28:04 —
    2m24s after the first jump.
    """

    def moving(self):
        """A trip with one honest fix behind it, so the first jump has a
        previous fix to be judged against."""
        b = StreamBuilder().start().advance(1000).progress(leg=1)
        self._offset = 0.0
        return b.advance(1000).position()

    def jump(self, b, metres=200.0, gap_ms=1000, accuracy=12.0):
        """One fix `metres` from the LAST one, `gap_ms` later.

        The two-track shape: the stream flips back and forth between a line
        and a parallel one, so each hop is the same distance in the opposite
        direction.
        """
        b.advance(gap_ms)
        self._offset = 0.0 if self._offset else metres
        return b.position_metres_north(self._offset, accuracy=accuracy)

    def test_two_jumps_in_a_minute_warn(self):
        b = self.moving()
        self.jump(b, 200.0)
        self.jump(b, 200.0)
        watch = self.run_stream(b)
        hits = self.find(watch, "position-teleport")
        self.assertEqual(len(hits), 1, self.rules(watch))
        self.assertEqual(hits[0]["severity"], "warn")
        self.assertEqual(hits[0]["context"]["countInWindow"], 2)
        self.assertEqual(len(hits[0]["context"]["jumps"]), 2)

    def test_one_jump_is_not_a_finding(self):
        """08-28 17:20:35 (184 m), 09-01 10:39:52 (320 m) and 09-04 15:44:56
        (179 m) are each a lone pair in a whole ride: a GPS artefact the
        matcher is built to absorb, not a stream that is not one stream."""
        b = self.moving()
        self.jump(b, 320.0)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "position-teleport"), [],
                         self.rules(watch))

    def test_a_jump_under_the_threshold_does_not_count(self):
        """126 m at 17:50:22 and 133 m at 18:23:04 are in the ride report's
        table and are not separable from a fast bus."""
        b = self.moving()
        self.jump(b, 130.0)
        self.jump(b, 130.0)
        self.jump(b, 130.0)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "position-teleport"), [],
                         self.rules(watch))

    def test_an_untrusted_fix_does_not_count(self):
        """The case rests on neither fix admitting to being uncertain. One end
        over TELEPORT_MAX_ACCURACY_M and there is nothing to say."""
        b = self.moving()
        self.jump(b, 200.0, accuracy=45.0)
        self.jump(b, 200.0, accuracy=45.0)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "position-teleport"), [],
                         self.rules(watch))

    def test_a_fix_with_no_accuracy_does_not_count(self):
        """A missing accuracy is not a claim of accuracy: fail closed."""
        b = self.moving()
        b.advance(1000).action("UPDATE_POSITION", {
            "coords": {"latitude": b.LAT + 200 * 9.0e-6, "longitude": b.LON},
            "timestamp": b.t})
        b.advance(1000).action("UPDATE_POSITION", {
            "coords": {"latitude": b.LAT, "longitude": b.LON},
            "timestamp": b.t})
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "position-teleport"), [],
                         self.rules(watch))

    def test_a_gap_longer_than_two_seconds_is_a_gps_gap_not_a_teleport(self):
        b = self.moving()
        self.jump(b, 200.0, gap_ms=5000)
        self.jump(b, 200.0, gap_ms=5000)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "position-teleport"), [],
                         self.rules(watch))

    def test_jumps_more_than_a_minute_apart_do_not_accumulate(self):
        """09-15's fourth jump is at 09:42:09, five minutes after the cluster;
        the window is what keeps a ride-long tally from maturing."""
        b = self.moving()
        self.jump(b, 200.0)
        self.jump(b, 200.0, gap_ms=ride_watch.TELEPORT_WINDOW_MS + 5000)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "position-teleport"), [],
                         self.rules(watch))

    def test_five_in_a_minute_pages(self):
        """Above anything on record — the worst recorded minute is 4, on
        2026-09-17 at 18:26:17 — so the page is deliberately reserved."""
        b = self.moving()
        for _ in range(ride_watch.TELEPORT_PAGE_COUNT):
            self.jump(b, 200.0)
        watch = self.run_stream(b)
        hits = self.find(watch, "position-teleport")
        self.assertEqual([h["severity"] for h in hits], ["warn", "page"])
        self.assertTrue(any("Position tracking is jumping" in p["body"]
                            for p in watch.push_log))

    def test_one_finding_per_episode(self):
        """The 09-17 cluster is ten jumps in 2m06s and is one defect."""
        b = self.moving()
        for _ in range(4):
            self.jump(b, 200.0)
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "position-teleport")), 1)

    def test_the_rank_is_below_riding_flip_and_above_deviated_streak(self):
        self.assertLess(ride_watch.PAGE_RANK["position-teleport"],
                        ride_watch.PAGE_RANK["riding-flip"])
        self.assertGreater(ride_watch.PAGE_RANK["position-teleport"],
                           ride_watch.PAGE_RANK["deviated-streak"])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0917),
                         "%s not present" % REAL_LOG_0917)
    def test_the_real_1825_cluster_is_named_before_the_symptom(self):
        """Fires at 18:25:48, 2m16s before progress-without-motion at 18:28:04
        and 67 s before the deviation replan the first flip drove."""
        tmp = tempfile.mkdtemp(prefix="ride-watch-teleport-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch = quiet_watch(tmp)
        with open(REAL_LOG_0917) as f:
            for line in f:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("session") == "mu63yfrb-ekv1fl":
                    watch.process(obj)
        watch.finalize_replay()
        hits = self.find(watch, "position-teleport")
        self.assertEqual([h["time"] for h in hits], ["18:25:48"])
        self.assertEqual(hits[0]["severity"], "warn")
        self.assertEqual(hits[0]["context"]["countInWindow"], 2)
        motion = self.find(watch, "progress-without-motion")
        self.assertTrue(motion and motion[0]["tsMs"] - hits[0]["tsMs"] > 120000,
                        "the symptom should still be minutes downstream")


class TestArrivedNeverEnded(RuleTestCase):
    """18.3b: the rider arrived and the app never closed the trip.

    2026-09-17 ride 2 `mu69yw00-bo98a0`: SET_ARRIVED 21:41:31, STOP_GO_MODE
    21:56:03 — 14m32s — and the ride's own report says `endReason: arrived`,
    because this daemon closed the trip itself at 21:46:31. Our close is what
    hid the client's failure to close.
    """

    def arrived(self, session=SESSION):
        b = StreamBuilder(session=session).start().advance(1000).progress(leg=1)
        b.advance(1000).position()
        b.advance(1000).action("SET_ARRIVED", {})
        return b

    def idle(self, b, ms, step=30000):
        """Time passing with the app talking but not producing fixes — the
        21:42:43-21:55:07 shape, thirteen POSITION_FETCHING and no response."""
        done = 0
        while done < ms:
            b.advance(step)
            b.action("POSITION_FETCHING", {})
            done += step
        return b

    def test_it_fires_when_the_app_never_closes(self):
        b = self.arrived()
        self.idle(b, ride_watch.ARRIVED_NEVER_ENDED_MS + 30000)
        watch = self.run_stream(b)
        hits = self.find(watch, "arrived-never-ended")
        self.assertEqual(len(hits), 1, self.rules(watch))
        self.assertEqual(hits[0]["severity"], "warn")

    def test_it_says_when_the_fixes_have_stopped(self):
        """No fixes, but the app is still talking (POSITION_FETCHING every
        30 s, 09-17 ride 2's shape). Since otprr 3fc70a557 the dwell is a
        wall-clock timer, so an app that is alive should have ended the trip:
        still a warn, and no longer blamed on a "tick-driven" timer (13.5)."""
        b = self.arrived()
        self.idle(b, ride_watch.ARRIVED_NEVER_ENDED_MS + 30000)
        watch = self.run_stream(b)
        hit = self.find(watch, "arrived-never-ended")[0]
        self.assertEqual(hit["severity"], "warn")
        self.assertFalse(hit["context"]["positionFixesStillArriving"])
        self.assertFalse(hit["context"]["appSilent"])
        self.assertNotIn("tick-driven", hit["summary"])
        self.assertIn("still talking", hit["summary"])

    def test_a_suspended_phone_that_ends_on_wake_is_a_note(self):
        """10-08 ride 1 (13.5): SET_ARRIVED 08:55:01.105, the last record
        before the silence 08:55:15, the first after it 09:03:53.057 and
        STOP_GO_MODE 115 ms later. The webview was asleep; the wall-clock
        auto-end fired on wake. info, and the summary says so."""
        b = self.arrived()
        b.advance(14000).action("UPDATE_TRACKING_INTERVAL", {"interval": 30000})
        b.advance(518000).action("POSITION_FETCHING", {})
        b.advance(115).stop()
        watch = self.run_stream(b)
        hits = self.find(watch, "arrived-never-ended")
        self.assertEqual(len(hits), 1, self.rules(watch))
        hit = hits[0]
        self.assertEqual(hit["severity"], "info")
        self.assertTrue(hit["context"]["appSilent"])
        self.assertEqual(hit["context"]["silentUntilMs"] -
                         hit["context"]["silentFromMs"], 518000)
        self.assertIn("suspended", hit["summary"])
        self.assertIn("fires on wake", hit["summary"])

    def test_a_silence_still_open_when_the_rule_fires_is_a_note(self):
        """The live path: the rule fires at 270 s, long before the phone
        wakes. The daemon's clock moves on another session's records."""
        b = self.arrived()
        other = StreamBuilder(session="other-session", t=b.t)
        for _ in range((ride_watch.ARRIVED_NEVER_ENDED_MS + 30000) // 10000):
            other.advance(10000).action("POSITION_FETCHING", {})
        events = sorted(b.events + other.events, key=lambda e: e["t"])
        watch = quiet_watch(self.tmp)
        for ev in events:
            watch.process(ev)
        hits = self.find(watch, "arrived-never-ended")
        self.assertEqual(len(hits), 1, self.rules(watch))
        self.assertEqual(hits[0]["severity"], "info")
        self.assertIsNone(hits[0]["context"]["silentUntilMs"])
        self.assertIsNone(hits[0]["context"]["endedBy"])

    def test_an_app_alive_when_the_dwell_fell_due_is_still_a_warn(self):
        """Silence that starts AFTER 180 s does not excuse the app: it was
        running when its timer fell due."""
        b = self.arrived()
        self.idle(b, ride_watch.CLIENT_AUTO_END_MS + 30000)
        b.advance(ride_watch.ARRIVED_APP_SILENT_MS + 60000)
        b.action("POSITION_FETCHING", {})
        watch = self.run_stream(b)
        hit = self.find(watch, "arrived-never-ended")[0]
        self.assertEqual(hit["severity"], "warn")
        self.assertFalse(hit["context"]["appSilent"])

    def test_a_short_flush_gap_is_not_a_suspension(self):
        """A 60 s hole (two missed polls) spanning the due moment is a slow
        network, not a sleeping phone."""
        b = self.arrived()
        self.idle(b, ride_watch.CLIENT_AUTO_END_MS - 30000)
        b.advance(60000).action("POSITION_FETCHING", {})
        self.idle(b, 120000)
        watch = self.run_stream(b)
        hit = self.find(watch, "arrived-never-ended")[0]
        self.assertEqual(hit["severity"], "warn")

    def test_it_says_when_the_fixes_are_still_arriving(self):
        """The other case, and it has a different fix: the timer is running
        and failing. 08-27 15:00:53 and 08-29 22:08:37 are this shape."""
        b = self.arrived()
        for _ in range((ride_watch.ARRIVED_NEVER_ENDED_MS + 30000) // 5000):
            b.advance(5000).position()
        watch = self.run_stream(b)
        hit = self.find(watch, "arrived-never-ended")[0]
        self.assertTrue(hit["context"]["positionFixesStillArriving"])
        self.assertIn("still arriving", hit["summary"])

    def test_a_client_that_closes_in_time_is_quiet(self):
        """2026-09-15 10:28:06 closed at 243 s — a timer a tick or two late,
        which is what the slack is for."""
        b = self.arrived()
        self.idle(b, ride_watch.ARRIVED_NEVER_ENDED_MS - 60000)
        b.advance(1000).stop()
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "arrived-never-ended"), [],
                         self.rules(watch))

    def test_a_stop_after_the_threshold_does_not_unsay_it(self):
        """21:56:03 arrived eventually. The finding is about the window the
        rider spent looking at a finished trip, not about the app never
        closing at all."""
        b = self.arrived()
        self.idle(b, ride_watch.ARRIVED_NEVER_ENDED_MS + 30000)
        b.advance(1000).stop()
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "arrived-never-ended")), 1)

    def test_it_fires_once(self):
        b = self.arrived()
        self.idle(b, ride_watch.ARRIVED_NEVER_ENDED_MS * 3)
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "arrived-never-ended")), 1)

    def test_a_ride_that_resumed_after_arrival_says_nothing(self):
        """Arrival is an inference; _clear_arrival unwinds it, and a rule
        hanging off a retracted arrival would be a finding about nothing."""
        b = self.arrived()
        b.advance(5000).progress(leg=2)
        self.idle(b, ride_watch.ARRIVED_NEVER_ENDED_MS + 30000)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "arrived-never-ended"), [],
                         self.rules(watch))

    def test_our_own_close_cannot_suppress_it(self):
        """The ordering that makes the rule possible, asserted rather than
        trusted: ARRIVED_END_MS deletes the trip, so a threshold at or above it
        would mean the rule never ran on a live ride. The margin is six live
        ticks."""
        self.assertLess(ride_watch.ARRIVED_NEVER_ENDED_MS,
                        ride_watch.ARRIVED_END_MS)
        self.assertGreaterEqual(
            ride_watch.ARRIVED_END_MS - ride_watch.ARRIVED_NEVER_ENDED_MS,
            5 * 5000)

    def test_the_finding_names_our_close_so_a_report_cannot_confuse_them(self):
        """The whole reason this went unseen: `endReason: arrived` reads like
        the app ended the trip. 2026-09-17 ride 1's own report even dates the
        arrival to 18:34:53, which is SET_ARRIVED 18:29:53 plus our five
        minutes."""
        b = self.arrived()
        self.idle(b, ride_watch.ARRIVED_NEVER_ENDED_MS + 30000)
        watch = self.run_stream(b)
        ctx = self.find(watch, "arrived-never-ended")[0]["context"]
        self.assertEqual(ctx["watcherClosedAtMs"],
                         ctx["arrivedMs"] + ride_watch.ARRIVED_END_MS)
        self.assertEqual(ctx["clientAutoEndMs"], 3 * 60 * 1000)

    @unittest.skipUnless(os.path.exists(REAL_LOG_0918),
                         "%s not present" % REAL_LOG_0918)
    def test_the_real_ride_2_gap(self):
        """The ride the row is about, through the real code path."""
        tmp = tempfile.mkdtemp(prefix="ride-watch-arrived-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch = quiet_watch(tmp)
        with open(REAL_LOG_0918) as f:
            for line in f:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("session") == "mu69yw00-bo98a0":
                    watch.process(obj)
        watch.finalize_replay()
        hits = self.find(watch, "arrived-never-ended")
        self.assertEqual([h["time"] for h in hits], ["21:46:20"])
        self.assertFalse(hits[0]["context"]["positionFixesStillArriving"])


REAL_LOG_1008 = real_log("debug-2026-10-08.jsonl")


def replay_session(path, session, until_ms=None):
    """A quiet watcher fed one session of a real day file, in file order."""
    tmp = tempfile.mkdtemp(prefix="ride-watch-real-")
    watch = quiet_watch(tmp)
    with open(path) as f:
        for line in f:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get("session") != session:
                continue
            if until_ms is not None and (obj.get("t") or 0) > until_ms:
                continue
            watch.process(obj)
    return watch, tmp


class TestRidingSetBeforeStart(RuleTestCase):
    """40.1: the onboard flow sets the riding fact BEFORE START_GO_MODE.

    2026-10-08 `muzhvcww-h8y7qw`: CONFIRM_VEHICLE + SET_RIDING {tripId
    1:1268952, vehicleId 1:8147, legIndex -1} at 09:15:44.713, START_GO_MODE
    at 09:16:07.290. The no-trip branch kept only fixes, so the trip read
    "Riding: not aboard" for its whole bus leg. The app's START_GO_MODE reducer
    keeps an evidenced fact and re-anchors it (reanchorRiding); so must we.
    """

    def onboard(self, payload=None, session=SESSION):
        b = StreamBuilder(session=session)
        b.action("BEGIN_ONBOARD_FLOW", {})
        b.advance(3000).action("SET_RIDING", payload or {
            "tripId": "1:100", "vehicleId": "1:900", "legIndex": -1,
            "routeId": "1:5", "headsign": "Downtown", "boardedAt": b.t})
        return b

    def riding_at_start(self, b):
        watch = self.run_stream(b, finalize=False)
        trip = watch.trips.get(SESSION)
        self.assertIsNotNone(trip, "no trip opened")
        return trip.riding

    def test_a_fact_set_before_the_trip_is_adopted_and_anchored(self):
        b = self.onboard()
        b.advance(21000).start()
        riding = self.riding_at_start(b)
        self.assertIsNotNone(riding)
        self.assertEqual(riding["vehicleId"], "1:900")
        self.assertEqual(riding["tripId"], "1:100")
        self.assertEqual(riding["legIndex"], 1)   # the bus leg, by tripId
        self.assertEqual(riding["adoptedAtStartMs"] - riding["setAtMs"], 21000)

    def test_it_anchors_by_route_when_the_trip_id_is_not_planned(self):
        b = self.onboard({"tripId": "1:999", "vehicleId": "1:900",
                          "legIndex": -1, "routeId": "1:5"})
        b.advance(5000).start()
        self.assertEqual(self.riding_at_start(b)["legIndex"], 1)

    def test_an_unplanned_bus_stays_aboard_with_no_leg(self):
        """reanchorRiding keeps the fact at -1: aboard, leg unknown."""
        b = self.onboard({"tripId": "1:999", "vehicleId": "1:900",
                          "legIndex": -1, "routeId": "1:77"})
        b.advance(5000).start()
        riding = self.riding_at_start(b)
        self.assertIsNotNone(riding)
        self.assertEqual(riding["legIndex"], -1)

    def test_a_synthetic_route_vehicle_is_not_carried_in(self):
        """ridingFactIsEvidenced: a `route:` id is a GPS-only guess, and the
        app drops it on a fresh start (the 09-01 board that began the next
        trip already aboard)."""
        b = self.onboard({"tripId": "1:100", "vehicleId": "route:1:5",
                          "legIndex": -1, "routeId": "1:5"})
        b.advance(5000).start()
        self.assertIsNone(self.riding_at_start(b))

    def test_clear_riding_before_the_start_drops_it(self):
        b = self.onboard()
        b.advance(2000).action("CLEAR_RIDING", {})
        b.advance(5000).start()
        self.assertIsNone(self.riding_at_start(b))

    def test_an_early_alight_before_the_start_drops_it(self):
        b = self.onboard()
        b.advance(2000).action("SET_EARLY_ALIGHT", {"tripId": "1:100"})
        b.advance(5000).start()
        self.assertIsNone(self.riding_at_start(b))

    def test_a_null_set_riding_drops_it(self):
        b = self.onboard()
        b.advance(2000).events.append({
            "type": "SET_RIDING", "payload": None, "t": b.t,
            "session": SESSION, "recv": b.t / 1000.0, "kind": "action"})
        b.advance(5000).start()
        self.assertIsNone(self.riding_at_start(b))

    def test_another_sessions_fact_is_not_adopted(self):
        b = self.onboard(session="some-other-session")
        b.session = SESSION
        b.advance(5000).start()
        self.assertIsNone(self.riding_at_start(b))

    def test_it_is_adopted_once(self):
        """A second trip on the same session starts clean unless the app sets
        the fact again."""
        b = self.onboard()
        b.advance(5000).start()
        b.advance(5000).stop()
        b.advance(5000).start()
        self.assertIsNone(self.riding_at_start(b))

    def test_a_ride_already_open_still_takes_set_riding_directly(self):
        b = StreamBuilder().start().advance(1000).riding(leg=1)
        riding = self.riding_at_start(b)
        self.assertEqual(riding["legIndex"], 1)
        self.assertNotIn("adoptedAtStartMs", riding)

    @unittest.skipUnless(os.path.exists(REAL_LOG_1008),
                         "%s not present" % REAL_LOG_1008)
    def test_the_real_1008_onboard_ride_opens_aboard_8147(self):
        watch, tmp = replay_session(REAL_LOG_1008, "muzhvcww-h8y7qw",
                                    until_ms=1791468968000)   # 09:16:08
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        trip = watch.trips.get("muzhvcww-h8y7qw")
        self.assertIsNotNone(trip)
        self.assertIsNotNone(trip.riding)
        self.assertEqual(trip.riding["vehicleId"], "1:8147")
        self.assertEqual(trip.riding["tripId"], "1:1268952")
        self.assertEqual(trip.riding["legIndex"], 0)


class TestArrivedNeverEndedReal1008(RuleTestCase):
    """13.5 on the day it was re-measured: 10-08 ride 1 slept through its own
    auto-end and fired it on wake. A note, not a warn."""

    @unittest.skipUnless(os.path.exists(REAL_LOG_1008),
                         "%s not present" % REAL_LOG_1008)
    def test_the_real_0855_arrival_files_info(self):
        watch, tmp = replay_session(REAL_LOG_1008, "muzhvcww-h8y7qw")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch.finalize_replay()
        hits = self.find(watch, "arrived-never-ended")
        self.assertEqual(len(hits), 1, [(h["time"], h["severity"])
                                         for h in hits])
        self.assertEqual(hits[0]["time"], "09:03:53")
        self.assertEqual(hits[0]["severity"], "info")
        self.assertTrue(hits[0]["context"]["appSilent"])


class TestRealBugCountReadsTheTriageTable(RuleTestCase):
    """18.5: the verdicts were in a table and the gate counted one.

    2026-09-17 ride 1's report carries three `| n | time | source |
    **real-bug** (...) | ... |` rows and no verdict in any heading, so the
    heading scan found 0, the arrow scan found 0, and the fallback returned 1 —
    which is the number the 18:44:09 page gave the rider.
    """

    TABLE = (
        "# Ride report\n\n"
        "## Triage\n\n"
        "| # | When | Source | Verdict | What decided it |\n"
        "|---|---|---|---|---|\n"
        "| 1 | 17:57:39 | rider note | **real-bug** (UX) | See §1. |\n"
        "| 2 | 17:59:24 | daemon aboard-swap | **watcher-false-positive** |"
        " See §2. |\n"
        "| 3 | 18:28:04 | daemon | **real-bug** (rule correct) | See §3. |\n"
        "| 4 | 18:26:55 | thread observation | **real-bug** (same cause) |"
        " See §4. |\n")

    def setUp(self):
        super(TestRealBugCountReadsTheTriageTable, self).setUp()
        self.watch = quiet_watch(self.tmp)
        self.report = os.path.join(self.tmp, "report.md")

    def count(self, text):
        with open(self.report, "w") as f:
            f.write(text)
        return self.watch._report_real_bugs(self.report)

    def test_a_triage_table_is_counted(self):
        """Fails on master: the answer there is 1."""
        self.assertEqual(self.count(self.TABLE), 3)

    def test_a_prose_cell_does_not_vote(self):
        """The "what decided it" column mentions the verdict of a row already
        open elsewhere; only a cell the verdict STARTS is a verdict.

        Asserted on the scan and on the count together, because the count has
        a floor: three rows that merely MENTION the phrase must come back as
        the fallback's 1, never as 3.
        """
        row = ("| 1 | **app-behaved-correctly** | already a real-bug on 17.9,"
               " so not counted again |")
        self.assertFalse(self.watch._is_real_bug_table_row(row))
        text = ("# r\n\n| # | Verdict | What decided it |\n|---|---|---|\n"
                + "\n".join([row] * 3) + "\n")
        self.assertEqual(self.count(text), 1)

    def test_a_row_is_counted_once_however_many_cells_match(self):
        text = ("# r\n\n| # | Verdict | Class |\n|---|---|---|\n"
                "| 1 | **real-bug** | real-bug (UX) |\n")
        self.assertEqual(self.count(text), 1)

    def test_the_separator_row_is_not_a_verdict(self):
        self.assertEqual(self.count("# r\n\n|---|---|---|\n"), 0)

    def test_headings_still_win_when_they_carry_the_verdicts(self):
        """The 09-15 dialect is untouched, and a report carrying its verdicts
        in BOTH places is not counted twice."""
        text = ("# r\n\n## 1. x — **real-bug**\n## 2. y — **real-bug**\n\n"
                "| # | Verdict |\n|---|---|\n| 1 | **real-bug** |\n")
        self.assertEqual(self.count(text), 2)

    def test_the_whole_file_fallback_is_untouched(self):
        """The failure this gate must never have is judging an odd layout as
        'nothing to promote'."""
        self.assertEqual(self.count("# r\n\nthis was a real bug\n"), 1)
        self.assertEqual(self.count("# r\n\nnothing to see\n"), 0)

    @unittest.skipUnless(
        os.path.exists(os.path.join(
            os.path.expanduser("~"), "obsidian-vault", "Claude", "ride-watch",
            "2026-09-17-ekv1fl.md")),
        "the 2026-09-17 ride 1 report is not present")
    def test_the_real_report_counts_three(self):
        path = os.path.join(os.path.expanduser("~"), "obsidian-vault",
                            "Claude", "ride-watch", "2026-09-17-ekv1fl.md")
        self.assertEqual(self.watch._report_real_bugs(path), 3)


REAL_LOG_0920 = real_log("debug-2026-09-20.jsonl")
REAL_LOG_0921 = real_log("debug-2026-09-21.jsonl")
# Everything the four 09-20/09-21 rules read, plus the records that open and
# close a trip. Narrow on purpose: these two files are 8 MB and 39 MB.
REAL_LOG_1020 = real_log("debug-2026-10-20.jsonl")
RIDE_TYPES_0921 = {"START_GO_MODE", "STOP_GO_MODE", "UPDATE_PROGRESS",
                   "UPDATE_POSITION", "UPDATE_ROUTE_MATCH", "SET_RIDING",
                   "CLEAR_RIDING", "CONFIRM_VEHICLE", "TRANSITION_LEG",
                   "SET_ARRIVED", "CLEAR_ONBOARD", "GO_MODE_CONTROL_TAP"}


def replay_real_window(case, path, window, types=RIDE_TYPES_0921, kinds=()):
    tmp = tempfile.mkdtemp(prefix="ride-watch-real-")
    case.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
    watch = quiet_watch(tmp)
    for obj in log_records(path, window[0], window[1], types=types,
                           kinds=kinds):
        watch.process(obj)
    watch.finalize_replay()
    return watch


def hits_of(watch, rule):
    return [f for f in watch.all_findings if f["rule"] == rule]


class TestProgressWithoutMotionAcrossASwap(RuleTestCase):
    """21.6: an itinerary swap changes the denominator, not the rider.

    2026-09-20 12:55:24 `mua45zwn-ik29ib`: GO_MODE_CONTROL_TAP
    `onboard-preview-confirm` 12:55:24.827 -> CLEAR_ONBOARD + START_GO_MODE
    12:55:24.829/.830 -> UPDATE_PROGRESS 12:55:24.838 reading 66.40 % where
    the tick 790 ms earlier read 10.995 %, at the IDENTICAL fix (44.860326,
    -93.301339) with distanceToDestination unchanged at 4914.27 m. The rule
    called the rider's own pick a teleport.
    """

    def moving_ticks(self, b, start_pct, step_pct, metres, n):
        """n ticks a second apart, the fix creeping `metres` each time."""
        for i in range(n):
            b.advance(1000)
            b.position_metres_north(metres * (i + 1))
            b.progress(leg=1, prog=start_pct + step_pct * (i + 1))
        return b

    def test_the_rider_s_own_onboard_pick_is_not_a_teleport(self):
        """Fails before this change: 11 % -> 66 % at one fix, one finding."""
        b = StreamBuilder().start().advance(1000).position()
        b.progress(leg=1, prog=10.4)
        self.moving_ticks(b, 10.4, 0.16, 0.4, 3)
        # The commit: CLEAR_ONBOARD + START_GO_MODE 3 ms apart, then the first
        # tick of the new plan at the same place, re-based onto its leg 0.
        b.advance(800).onboard_commit()
        b.advance(8).position_metres_north(1.2).progress(leg=1, prog=66.4)
        self.moving_ticks(b, 66.4, 0.6, 0.4, 4)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "progress-without-motion"), [],
                         self.rules(watch))

    def test_a_real_jump_after_a_swap_still_fires_and_says_so(self):
        """The exemption is a re-basing, not an amnesty: once the anchor
        carries the new plan's percentage, the next impossible gain is a
        finding again — and it names the swap its window began at."""
        b = StreamBuilder().start().advance(1000).position()
        b.progress(leg=1, prog=10.4)
        b.advance(800).onboard_commit()
        b.advance(8).position_metres_north(1.0).progress(leg=1, prog=66.4)
        # Same fix, 30 points later. Nothing moved and no plan changed.
        b.advance(1000).position_metres_north(1.4).progress(leg=1, prog=96.4)
        watch = self.run_stream(b)
        found = self.find(watch, "progress-without-motion")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertIn("itinerary swap #1", found[0]["summary"])
        self.assertEqual(found[0]["context"]["anchorAfterSwap"], 1)

    def test_a_swapless_jump_is_untouched(self):
        """The control: the rule's own shape, with no swap anywhere."""
        b = StreamBuilder().start().advance(1000).position()
        b.progress(leg=1, prog=10.4)
        b.advance(1000).position_metres_north(1.0).progress(leg=1, prog=50.0)
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "progress-without-motion")), 1,
                         self.rules(watch))

    @unittest.skipUnless(os.path.exists(REAL_LOG_0920),
                         "%s not present" % REAL_LOG_0920)
    def test_the_real_0920_ride_loses_the_pick_and_keeps_the_defect(self):
        """Both firings of that ride, replayed. 12:55:24.838 was the rider's
        pick; 13:11:41.046 (92.6 % -> 99.2 % while the fix moved 14 m, rider
        at ~7 m/s) is 21.3(b) and the rule doing its job."""
        watch = replay_real_window(self, REAL_LOG_0920,
                                   (1789926700000, 1789927910000))
        found = hits_of(watch, "progress-without-motion")
        self.assertEqual([f["tsMs"] for f in found], [1789927901046],
                         [(f["time"], f["summary"]) for f in found])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0921),
                         "%s not present" % REAL_LOG_0921)
    def test_the_real_0921_frozen_span_still_fires(self):
        """08:49:07.074, 5.4 % -> 12 % while the fix moved 8 m after nine
        ticks pinned at 5.4 %. No swap near it; nothing about it changes."""
        watch = replay_real_window(self, REAL_LOG_0921,
                                   (1789998400000, 1789998600000))
        found = hits_of(watch, "progress-without-motion")
        self.assertEqual([f["tsMs"] for f in found], [1789998547074],
                         [(f["time"], f["summary"]) for f in found])


class TestStopCollapseReadsTheLeg(RuleTestCase):
    """22.3: page only when the count is wrong, not when the hops are uneven.

    2026-09-21 09:32:47 `mubbbiy9-6zjoq9`: stopsRemaining 2 -> 1 at 41.18 % of
    a 7885 m Orange Line leg, with the rider 31 m from Knox Ave & American
    Blvd Station (44.857921, -93.301933) at 8.4 m/s. The leg's longest hop is
    its last — 3775 m from American Blvd to I-35W & 98th St — so the
    penultimate stop sits at 41 % by construction.
    """

    # Two stops north of the builder's origin, and the alight stop well past
    # them, so "at the stop" and "nowhere near it" are both expressible.
    NEAR_M = 40.0
    STOP_A = 300.0
    STOP_B = 900.0
    ALIGHT = 4000.0

    def itinerary_with_stops(self, with_coords=True):
        """A walk -> bus -> walk plan whose bus leg carries its stop calls.

        `intermediatePlaces` is the field OTP actually fills: measured in the
        2026-09-21 09:24:21 START_GO_MODE, `intermediateStops`, `stopCalls`
        and `steps` are all null on that leg and `intermediatePlaces` carries
        both stops with lat/lon/name.
        """
        payload = transit_itinerary()
        bus = payload["itinerary"]["legs"][1]
        bus["distance"] = 7884.96
        if with_coords:
            bus["intermediatePlaces"] = [
                {"name": "Knox Ave & 76th St Station",
                 "lat": StreamBuilder.LAT + self.STOP_A * 9.0e-6,
                 "lon": StreamBuilder.LON,
                 "stop": {"gtfsId": "1:56832"}},
                {"name": "Knox Ave & American Blvd Station",
                 "lat": StreamBuilder.LAT + self.STOP_B * 9.0e-6,
                 "lon": StreamBuilder.LON,
                 "stop": {"gtfsId": "1:56884"}},
            ]
            bus["to"] = {"name": "I-35W & 98th St Station",
                         "lat": StreamBuilder.LAT + self.ALIGHT * 9.0e-6,
                         "lon": StreamBuilder.LON}
        return payload

    def drop_to_one(self, metres_north, with_coords=True, prog=41.18):
        b = StreamBuilder().start(self.itinerary_with_stops(with_coords))
        b.advance(1000).position_metres_north(metres_north - 20)
        b.progress(leg=1, prog=prog - 1, stops=2,
                   next_stop="Knox Ave & American Blvd Station")
        b.advance(1000).position_metres_north(metres_north)
        b.progress(leg=1, prog=prog, stops=1,
                   next_stop="I-35W & 98th St Station")
        return self.run_stream(b)

    def test_a_drop_at_the_stop_the_count_names_is_not_a_page(self):
        """The rider is 40 m from Knox Ave & American Blvd, pulling in. The
        banner ("1 stop left") is right and a page would be noise."""
        watch = self.drop_to_one(self.STOP_B - self.NEAR_M)
        self.assertEqual(self.find(watch, "stop-count-collapse"), [],
                         self.rules(watch))

    def test_a_drop_nowhere_near_that_stop_still_pages(self):
        """600 m short of the stop the count says was just passed: the count
        is wrong and this is what the rule is for."""
        watch = self.drop_to_one(self.STOP_B - 600.0)
        found = self.find(watch, "stop-count-collapse")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "page")
        ctx = found[0]["context"]
        self.assertEqual(ctx["stopGeometry"], "leg")
        self.assertEqual(ctx["impliedStop"], "Knox Ave & American Blvd Station")
        self.assertGreater(ctx["impliedStopMeters"],
                           ride_watch.STOP_COLLAPSE_NEAR_STOP_M)
        self.assertIn("Knox Ave & American Blvd Station", found[0]["summary"])

    def test_a_leg_with_no_stop_coordinates_falls_back_to_the_percentage(self):
        """2026-07-29 17:28:53 is this case: the leg carries no stop
        geometry, and the count collapsed to 1 at 0 % of it."""
        watch = self.drop_to_one(10.0, with_coords=False, prog=0.4)
        found = self.find(watch, "stop-count-collapse")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["context"]["stopGeometry"], "unavailable")

    def test_the_geometry_only_narrows_the_rule(self):
        """Late in the leg the percentage still governs: 2026-08-27 13:36:17
        and 2026-08-28 17:07:38 both drop to 1 at 97-98 % of the leg, 177 m
        and 102 m PAST the stop the count named. That is a stale count, not
        the "one stop left" lie this rule pages about, and neither paged
        before this change."""
        watch = self.drop_to_one(self.STOP_B + 177.0, prog=97.0)
        self.assertEqual(self.find(watch, "stop-count-collapse"), [],
                         self.rules(watch))

    def swapped_itinerary(self, n_stops):
        """A different plan whose bus leg carries `n_stops` stop calls (the
        last is the alight stop), all well north of the builder's origin."""
        payload = replacement_itinerary()
        bus = payload["itinerary"]["legs"][1]
        bus["intermediatePlaces"] = [
            {"name": "Mid %d" % i,
             "lat": StreamBuilder.LAT + (300.0 * (i + 1)) * 9.0e-6,
             "lon": StreamBuilder.LON} for i in range(n_stops - 1)]
        bus["to"] = {"name": "Washington",
                     "lat": StreamBuilder.LAT + 4000.0 * 9.0e-6,
                     "lon": StreamBuilder.LON}
        return payload

    def swap_to_count(self, n_stops, pick=False):
        b = StreamBuilder().start(self.itinerary_with_stops())
        b.advance(1000).position()
        b.progress(leg=1, prog=20.0, stops=3, next_stop="Stop B")
        b.advance(1000)
        if pick:
            b.action("CLEAR_ONBOARD").advance(6)   # the picker's commit
        b.start(self.swapped_itinerary(n_stops))
        b.advance(1000).position()
        b.progress(leg=1, prog=5.0, stops=1, next_stop="Washington")
        return self.run_stream(b)

    def test_a_swap_onto_a_one_stop_leg_is_a_new_baseline_not_a_page(self):
        """22.3, 2026-10-20 16:29:34: 3 -> swap -> 1 on a leg whose only stop
        is the one the rider just picked. The count of 3 was the old plan's.
        The pick is CLEAR_ONBOARD then START_GO_MODE (6 ms apart that day),
        and it is the pick that makes the count a baseline — this leg carries
        no start coordinates, so the pick decides alone."""
        watch = self.swap_to_count(1, pick=True)
        self.assertEqual(self.find(watch, "stop-count-collapse"), [],
                         self.rules(watch))

    # The 22.3 regression (2026-10-29). eecfbcb made ANY swap onto a one-stop
    # leg a new baseline, and the 2026-07-29 17:28:53 page — the incident this
    # rule exists for — went with it: the app's own auto re-plan
    # (START_REROUTE `boarded-earlier` 17:28:49.073, START_GO_MODE 17:28:52.140,
    # no CLEAR_ONBOARD) installed Knox Ave & 76th St -> Knox Ave & American
    # Blvd (683 m, no intermediate stop) while the rider was 5,547 m short of
    # 76th St, and the count fell 2 -> 1 at 0 % of the leg. Three stops were
    # left. Distances below are metres north of the rider's fix.

    def one_stop_leg(self, start_m, stop_m,
                     start="Knox Ave & 76th St Station",
                     stop="Knox Ave & American Blvd Station"):
        payload = replacement_itinerary(route_id="1:904", trip_id="1:1082792",
                                        short="Orange")
        bus = payload["itinerary"]["legs"][1]
        bus["from"] = {"name": start,
                       "lat": StreamBuilder.LAT + start_m * 9.0e-6,
                       "lon": StreamBuilder.LON}
        bus["to"] = {"name": stop,
                     "lat": StreamBuilder.LAT + stop_m * 9.0e-6,
                     "lon": StreamBuilder.LON}
        bus["intermediatePlaces"] = []
        return payload

    def collapse_after_swap(self, payload, pick, prev=2, prog=0.0, fix=True):
        b = StreamBuilder().start(self.itinerary_with_stops())
        b.advance(1000)
        if fix:
            b.position()
        b.progress(leg=1, prog=7.2, stops=prev,
                   next_stop="Knox Ave & 76th St Station")
        b.advance(1000)
        if pick:
            b.action("CLEAR_ONBOARD").advance(6)
        else:
            b.action("START_REROUTE", {"autoApply": True,
                                       "reason": "boarded-earlier",
                                       "keepRouteId": "1:904"})
            b.advance(3000)
        b.start(payload)
        b.advance(900)
        if fix:
            b.position()
        b.progress(leg=1, prog=prog, stops=1,
                   next_stop="Knox Ave & American Blvd Station")
        return self.run_stream(b)

    def test_the_apps_own_replan_onto_a_leg_ahead_of_the_rider_pages(self):
        """2026-07-29 17:28:53, the founding incident."""
        watch = self.collapse_after_swap(self.one_stop_leg(5547.0, 6230.0),
                                         pick=False)
        found = self.find(watch, "stop-count-collapse")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "page")
        ctx = found[0]["context"]
        self.assertFalse(ctx["newBaseline"])
        self.assertFalse(ctx["riderPick"])
        self.assertAlmostEqual(ctx["riderToLegStartM"], 5547.0, delta=10.0)
        self.assertIn("the app's own re-plan", found[0]["summary"])
        self.assertRegex(found[0]["summary"],
                         r"its leg starts 55\d\d m from the rider")
        sent = [p["body"] for p in watch.push_log if p.get("sent")]
        self.assertIn("Stop count wrong — app says 1 left at 0% of the leg."
                      " Ignore the banner.", sent)

    def test_a_pick_onto_the_leg_the_rider_is_on_is_a_new_baseline(self):
        """2026-10-20 16:29:34, the page eecfbcb was for: the picked leg
        6th St & Minnesota -> 6th St & Washington, 356 m, the rider 165 m
        past its start and 197 m short of its stop, 3 -> 1 at 44 %."""
        leg = self.one_stop_leg(-165.0, 197.0,
                                start="6th St & Minnesota Station",
                                stop="6th St & Washington Station")
        watch = self.collapse_after_swap(leg, pick=True, prev=3, prog=43.6)
        self.assertEqual(self.find(watch, "stop-count-collapse"), [],
                         self.rules(watch))

    def test_a_pick_onto_a_leg_that_starts_kilometres_ahead_still_pages(self):
        """A finger on it does not make the count right: the leg's one stop
        equals 1 by construction, wherever the leg starts."""
        watch = self.collapse_after_swap(self.one_stop_leg(5547.0, 6230.0),
                                         pick=True)
        found = self.find(watch, "stop-count-collapse")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertTrue(found[0]["context"]["riderPick"])
        self.assertRegex(found[0]["summary"],
                         r"its leg starts 55\d\d m from the rider")

    def test_the_apps_own_replan_onto_the_riders_leg_is_judged_as_before(self):
        """Not widened past the rider's pick on purpose: a one-stop leg is
        also what a leg whose `intermediatePlaces` went missing looks like,
        and on an app re-plan nothing else says the count is right. This
        is the pre-eecfbcb verdict — the percentage — which pages at 0 %."""
        watch = self.collapse_after_swap(self.one_stop_leg(-100.0, 583.0),
                                         pick=False)
        found = self.find(watch, "stop-count-collapse")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["context"]["stopGeometry"], "unavailable")

    def test_with_no_fix_only_the_pick_makes_a_baseline(self):
        ahead = self.one_stop_leg(5547.0, 6230.0)
        watch = self.collapse_after_swap(ahead, pick=False, fix=False)
        self.assertEqual(len(self.find(watch, "stop-count-collapse")), 1,
                         self.rules(watch))
        watch = self.collapse_after_swap(ahead, pick=True, fix=False)
        self.assertEqual(self.find(watch, "stop-count-collapse"), [],
                         self.rules(watch))

    def test_a_swap_onto_a_four_stop_leg_that_reads_one_still_pages(self):
        watch = self.swap_to_count(4)
        found = self.find(watch, "stop-count-collapse")
        self.assertEqual(len(found), 1, self.rules(watch))

    def test_the_summary_says_when_the_count_was_the_old_plans(self):
        b = StreamBuilder().start(self.itinerary_with_stops())
        b.advance(1000).position()
        b.progress(leg=1, prog=20.0, stops=5, next_stop="Stop B")
        b.advance(1000).start(self.swapped_itinerary(2))
        b.advance(1000).position()
        b.progress(leg=1, prog=5.0, stops=1, next_stop="Washington")
        found = self.find(self.run_stream(b), "stop-count-collapse")
        self.assertEqual(len(found), 1)
        self.assertIn("previous plan", found[0]["summary"])
        self.assertNotIn("no stop coordinates", found[0]["summary"])

    @unittest.skipUnless(os.path.exists(REAL_LOG_1020),
                         "%s not present" % REAL_LOG_1020)
    def test_the_real_1020_1629_page_is_gone(self):
        """The 16:29:34 page: the rider changed their get-off stop aboard and
        the daemon called the correct "one stop left" wrong."""
        watch = replay_real_window(self, REAL_LOG_1020,
                                   (1792530000000, 1792531860000))
        self.assertEqual(hits_of(watch, "stop-count-collapse"), [],
                         [(f["time"], f["summary"])
                          for f in watch.all_findings])
        # the window really holds the swap and the count of 1 after it
        recs = log_records(REAL_LOG_1020, 1792531774000, 1792531776000,
                           types={"START_GO_MODE", "UPDATE_PROGRESS"})
        self.assertIn("START_GO_MODE", [r["type"] for r in recs])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0921),
                         "%s not present" % REAL_LOG_0921)
    def test_the_real_0932_page_is_gone(self):
        """The ride's ONE page, spent on a correct banner."""
        watch = replay_real_window(self, REAL_LOG_0921,
                                   (1790000640000, 1790001300000))
        self.assertEqual(hits_of(watch, "stop-count-collapse"), [],
                         [(f["time"], f["summary"])
                          for f in watch.all_findings])
        # ...and the window really did contain the 2 -> 1 drop, so the
        # assertion above is about the rule and not about an empty replay.
        counts = [r["payload"].get("stopsRemaining")
                  for r in log_records(REAL_LOG_0921, 1790000640000,
                                       1790001300000,
                                       types={"UPDATE_PROGRESS"})]
        self.assertIn(3, counts)
        self.assertIn(2, counts)
        self.assertEqual(counts[counts.index(1) - 1], 2)


class TestNoteUnverifiableIsScopedToControlClaims(RuleTestCase):
    """17.11: the premise only holds for a note about a control.

    "nothing records that a tap happened" says nothing about a layout
    complaint, a question, or a feature ask — and the rule fired on one of
    each: 2026-09-20 12:54:48, 2026-09-21 08:26:05 and 09:12:04.
    """

    def tick(self, watch):
        watch.clock_ms += ride_watch.NOTE_EVIDENCE_GRACE_MS + 1000
        watch.check_timers()
        return watch

    def note_stream(self, text, href=None):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        if href is not None:
            b.advance(1000).action("UPDATE_POSITION", {
                "coords": {"latitude": StreamBuilder.LAT,
                           "longitude": StreamBuilder.LON, "accuracy": 5.0}},
                href=href)
        b.advance(120000).note(text)
        return self.tick(self.run_stream(b, finalize=False))

    def test_clicking_does_nothing_still_fires(self):
        watch = self.note_stream("Clicking does nothing")
        self.assertEqual(len(self.find(watch, "note-unverifiable")), 1,
                         self.rules(watch))

    def test_a_claim_with_no_control_named_still_fires(self):
        """2026-09-17 17:57:39, "Reset to planned? ... And it did nothing."
        The claim is the signal; naming the control is not required."""
        watch = self.note_stream("Reset to planned?  What's the point? "
                                 "And it did nothing.")
        self.assertEqual(len(self.find(watch, "note-unverifiable")), 1,
                         self.rules(watch))

    def test_the_three_notes_it_should_never_have_fired_on(self):
        for text in (
                # 2026-09-20 12:54:48 — a layout complaint that happens to
                # name a control. The noun alone must not be enough.
                "The “tap to return” is still overlapping on pages."
                " This feedback page for example",
                # 2026-09-21 08:26:05 — answerable from the realtime stream.
                "This is clearly a delayed bus!  Always prio the real times!",
                # 2026-09-21 09:12:04 — a feature ask.
                "When I search from my location to a destination, it shows me"
                " different times as a dropdown menu.",
                # 2026-09-20 12:58:28 — a question about two buttons.
                "What is the intended purpose of the 2 gps buttons on the top"
                " left. I don't understand how they are separate."):
            watch = self.note_stream(text)
            self.assertEqual(self.find(watch, "note-unverifiable"), [],
                             text[:40])

    def test_the_finding_carries_the_page_the_note_was_typed_on(self):
        """The note record itself has no href — it comes in through the /ride
        console sidecar — so the page comes from the nearest record that had
        one. Every record around the 12:54:48 note read
        `capacitor://localhost#/feedback`."""
        watch = self.note_stream("Clicking does nothing",
                                 href="capacitor://localhost#/feedback")
        found = self.find(watch, "note-unverifiable")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["context"]["page"], "/feedback")
        self.assertTrue(found[0]["context"]["controlNamed"])
        self.assertIn("(on /feedback)", found[0]["summary"])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0920),
                         "%s not present" % REAL_LOG_0920)
    def test_the_real_1254_note_is_not_a_finding_any_more(self):
        watch = replay_real_window(
            self, REAL_LOG_0920, (1789926700000, 1789927000000),
            types=RIDE_TYPES_0921, kinds=("rider-note",))
        watch.clock_ms += ride_watch.NOTE_EVIDENCE_GRACE_MS + 1000
        watch.check_timers()
        # The note reached the engine — otherwise the assertion below is
        # about nothing.
        self.assertEqual([f["tsMs"] for f in hits_of(watch, "rider-note")],
                         [1789926855574, 1789926888076])
        self.assertEqual(hits_of(watch, "note-unverifiable"), [],
                         [(f["time"], f["summary"])
                          for f in watch.all_findings])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0921),
                         "%s not present" % REAL_LOG_0921)
    def test_the_two_real_0921_notes_are_not_findings_any_more(self):
        for window in ((1789997100000, 1789997300000),      # 08:25-08:28
                       (1789999890000, 1790000040000)):     # 09:11:30-09:14
            watch = replay_real_window(
                self, REAL_LOG_0921, window,
                types=RIDE_TYPES_0921, kinds=("rider-note",))
            watch.clock_ms += ride_watch.NOTE_EVIDENCE_GRACE_MS + 1000
            watch.check_timers()
            self.assertTrue(hits_of(watch, "rider-note"), str(window))
            self.assertEqual(hits_of(watch, "note-unverifiable"), [],
                             str(window))


class TestArrivedFarFromDestination(RuleTestCase):
    """21.2's daemon half: "You have arrived" while the app says 83 m.

    2026-09-21 08:54:10.060 UPDATE_PROGRESS overallProgress 99.52647,
    currentLegProgress 94.207, distanceToDestination 83.26, status completed
    -> SET_ARRIVED 08:54:10.075. The client grants arrival on overall
    progress >= 99.5 with only a 120 m veto, and 0.5 % of a 14 km trip is the
    last 80 m of the final leg.
    """

    def arrival(self, dest, overall=99.53, leg=94.2, round_trip=False,
                by_set_arrived=True):
        payload = transit_itinerary()
        if round_trip:
            payload["roundTrip"] = {
                "destination": {"lat": 44.856337, "lon": -93.237094,
                                "name": "8150 26th Avenue South"},
                "returnItinerary": {"legs": []}}
        b = StreamBuilder().start(payload).advance(1000).position()
        b.advance(1000).action("UPDATE_PROGRESS", {
            "currentLegIndex": 2, "currentLegProgress": leg,
            "overallProgress": overall, "distanceToDestination": dest,
            "status": "completed" if not by_set_arrived else "on_track"})
        if by_set_arrived:
            b.advance(15).action("SET_ARRIVED", b.t)
        return self.run_stream(b)

    def test_an_arrival_outside_the_app_s_own_radius_is_a_warn(self):
        watch = self.arrival(83.26)
        found = self.find(watch, "arrived-far-from-destination")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")
        ctx = found[0]["context"]
        self.assertEqual(ctx["distanceToDestinationM"], 83.3)
        self.assertEqual(ctx["arrivalRadiusM"], ride_watch.ARRIVAL_RADIUS_M)
        self.assertEqual(ctx["overallProgressPct"], 99.53)
        self.assertEqual(ctx["legProgressPct"], 94.2)
        self.assertIn("99.53%", found[0]["summary"])

    def test_it_never_pages(self):
        """The rider is standing there looking at the screen that just told
        them they had arrived."""
        watch = self.arrival(159.0)
        found = self.find(watch, "arrived-far-from-destination")
        self.assertEqual([f["severity"] for f in found], ["warn"])
        trips = watch.ended_trips or list(watch.trips.values())
        self.assertEqual(sum(t.pages_sent for t in trips), 0)

    def test_an_arrival_inside_the_radius_says_nothing(self):
        """The two other arrivals on 09-20 and 09-21 latched at 74.2 m and
        73.7 m — the 75 m branch working — and neither is a finding."""
        for dest in (74.17, 73.72, 27.8):
            watch = self.arrival(dest, overall=99.19, leg=99.19)
            self.assertEqual(self.find(watch, "arrived-far-from-destination"),
                             [], str(dest))

    def test_the_status_completed_tick_latches_it_too(self):
        """SET_ARRIVED is unreachable for an adopted trip, so the belt to
        that brace is `status: completed` — and it carries the same numbers."""
        watch = self.arrival(83.26, by_set_arrived=False)
        found = self.find(watch, "arrived-far-from-destination")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["context"]["arrivedSource"],
                         "status=completed")

    def test_a_round_trip_pause_is_not_an_early_arrival(self):
        """The outbound arrival of a round trip is a pause at the stay. The
        stream marks it: START_GO_MODE carries `roundTrip` with the return
        itinerary."""
        watch = self.arrival(83.26, round_trip=True)
        self.assertEqual(self.find(watch, "arrived-far-from-destination"), [],
                         self.rules(watch))

    def test_it_fires_once_an_arrival(self):
        payload = transit_itinerary()
        b = StreamBuilder().start(payload).advance(1000).position()
        for _ in range(4):
            b.advance(1000).action("UPDATE_PROGRESS", {
                "currentLegIndex": 2, "currentLegProgress": 94.2,
                "overallProgress": 99.53, "distanceToDestination": 83.26,
                "status": "completed"})
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "arrived-far-from-destination")),
                         1, self.rules(watch))

    @unittest.skipUnless(os.path.exists(REAL_LOG_0921),
                         "%s not present" % REAL_LOG_0921)
    def test_the_real_0854_arrival(self):
        watch = replay_real_window(self, REAL_LOG_0921,
                                   (1789998400000, 1789998900000))
        found = hits_of(watch, "arrived-far-from-destination")
        self.assertEqual(len(found), 1,
                         [(f["time"], f["rule"]) for f in watch.all_findings])
        self.assertEqual(found[0]["tsMs"], 1789998850060)
        ctx = found[0]["context"]
        self.assertEqual(ctx["distanceToDestinationM"], 83.3)
        self.assertAlmostEqual(ctx["overallProgressPct"], 99.52647667, 5)
        self.assertAlmostEqual(ctx["legProgressPct"], 94.20738317, 5)


class TestRidingFactDropped(RuleTestCase):
    """A confirmed boarding thrown away with nothing to explain it.

    2026-09-21 09:23:42.054 `mubbbiy9-6zjoq9`: CONFIRM_VEHICLE 09:22:10.536
    (vehicle 8228, trip 1:1268952) -> SET_RIDING 09:22:10.538 -> CLEAR_RIDING
    91 s later, with no TRANSITION_LEG and no STOP_GO_MODE between (the ride's
    STOP_GO_MODE is 09:23:45.789, three seconds after). It went unremarked,
    and the rider typed "I used already on the bus flow but it's showing like
    I'm not!" 74 s later.
    """

    def test_a_bare_clear_after_a_confirm_is_a_finding(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, prog=5)
        b.advance(1000).confirm_vehicle().riding()
        b.advance(91000).clear_riding()
        watch = self.run_stream(b)
        found = self.find(watch, "riding-fact-dropped")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")
        self.assertEqual(found[0]["context"]["label"], "8228")
        self.assertEqual(found[0]["context"]["heldMs"], 91000)

    def test_an_alight_is_not_a_dropped_fact(self):
        """TRANSITION_LEG's own reducer clears the riding fact on alighting,
        which is the designed path and must stay quiet."""
        b = StreamBuilder().start().advance(1000).progress(leg=1, prog=5)
        b.advance(1000).confirm_vehicle().riding()
        b.advance(91000).transition_leg(2)
        b.advance(100).clear_riding()
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "riding-fact-dropped"), [],
                         self.rules(watch))

    def test_a_clear_with_no_confirm_behind_it_says_nothing(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, prog=5)
        b.advance(1000).riding()
        b.advance(91000).clear_riding()
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "riding-fact-dropped"), [],
                         self.rules(watch))

    def test_it_fires_once_a_ride(self):
        """The same defect twice in four minutes is one thing to read (it
        happened twice on 09-21: 09:23:42 and 09:25:52)."""
        b = StreamBuilder().start().advance(1000).progress(leg=1, prog=5)
        b.advance(1000).confirm_vehicle().riding()
        b.advance(91000).clear_riding()
        b.advance(1000).confirm_vehicle().riding()
        b.advance(90000).clear_riding()
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "riding-fact-dropped")), 1,
                         self.rules(watch))

    @unittest.skipUnless(os.path.exists(REAL_LOG_0921),
                         "%s not present" % REAL_LOG_0921)
    def test_the_real_0923_drop(self):
        watch = replay_real_window(self, REAL_LOG_0921,
                                   (1790000400000, 1790000630000))
        found = hits_of(watch, "riding-fact-dropped")
        self.assertEqual(len(found), 1,
                         [(f["time"], f["rule"]) for f in watch.all_findings])
        self.assertEqual(found[0]["tsMs"], 1790000622054)
        self.assertEqual(found[0]["context"]["label"], "8228")
        self.assertEqual(found[0]["context"]["tripId"], "1:1268952")


class PaneTmux(ScriptedTmux):
    """A ScriptedTmux whose `new-session -P` answers with a pane id."""

    def __init__(self, screens, pane_id):
        ScriptedTmux.__init__(self, screens)
        self.pane_id = pane_id

    def __call__(self, args, timeout=20):
        if args[0] == "new-session":
            self.calls.append(args)
            return TmuxResult(0, self.pane_id)
        return ScriptedTmux.__call__(self, args, timeout)

    def targets(self, verb):
        return [a[a.index("-t") + 1] for a in self.calls if a[0] == verb]


class TestThreadPaneIsolation(RuleTestCase):
    """2026-09-21 16:46 ride: `-t ride-1646` is "that session's ACTIVE
    window", and the rider had opened a second window in it for an unrelated
    Claude session — four milestones and a rider note were typed into a
    session that was rebuilding the pipeline board. Typing is gone; what
    tmux still does (spawn, readiness poll, blocked check, kill) is pinned to
    the pane it spawned, on the daemon's own server."""

    def setUp(self):
        RuleTestCase.setUp(self)
        self.watch = quiet_watch(self.tmp)
        original = ride_watch.THREAD_READY_POLL_S
        ride_watch.THREAD_READY_POLL_S = 0
        self.addCleanup(setattr, ride_watch, "THREAD_READY_POLL_S", original)
        self.watch._thread_kickoff["ride-1646"] = "start the waiter on X"

    def spawn(self, pane_id):
        fake = PaneTmux([READY_PANE], pane_id)
        self.watch._tmux = fake
        self.watch._tmux_spawn_blocking("ride-1646", "ride 09-21 16:46")
        return fake

    def test_the_spawn_asks_tmux_for_the_pane_id(self):
        fake = self.spawn("%120\n")
        new = [a for a in fake.calls if a[0] == "new-session"][0]
        self.assertIn("-P", new)
        self.assertEqual(new[new.index("-F") + 1], "#{pane_id}")
        self.assertEqual(self.watch._thread_pane, {"ride-1646": "%120"})

    def test_the_spawn_hands_the_kickoff_prompt_to_the_runner(self):
        fake = self.spawn("%120\n")
        cmd = [a for a in fake.calls if a[0] == "new-session"][0][-1]
        self.assertIn("ride-thread-run.sh", cmd)
        self.assertIn("start the waiter on X", cmd)

    def test_the_spawn_starts_an_empty_events_file(self):
        path = self.watch._events_path("ride-1646")
        with open(path, "w") as f:
            f.write("#1 stale line from an earlier life\n")
        self.spawn("%120\n")
        self.assertEqual(open(path).read(), "")

    def test_reads_go_to_that_pane_never_the_session(self):
        fake = self.spawn("%120\n")
        self.watch._tmux_check_blocking("ride-1646")
        self.assertEqual(set(fake.targets("capture-pane")), {"%120"})
        self.assertNotIn("ride-1646", fake.targets("capture-pane"))

    def test_without_a_pane_id_the_first_window_is_the_target(self):
        """An older tmux, or a stub, answers nothing: the session's
        lowest-numbered window is the one new-session made, so `:^` still
        cannot be a window the rider opened later."""
        fake = self.spawn("")
        self.assertEqual(self.watch._thread_pane, {})
        self.watch._tmux_check_blocking("ride-1646")
        self.assertEqual(set(fake.targets("capture-pane")), {"ride-1646:^"})

    def test_nothing_is_typed_by_spawn_or_check(self):
        fake = self.spawn("%120\n")
        self.watch._tmux_check_blocking("ride-1646")
        self.assertEqual(fake.typed(), [])
        self.assertEqual(fake.submits(), [])

    def test_the_session_itself_is_still_killed_by_name(self):
        fake = self.spawn("%120\n")
        self.watch._tmux_kill_blocking("ride-1646")
        self.assertEqual(fake.targets("kill-session"), ["ride-1646"])
        self.assertEqual(self.watch._thread_pane, {})

    def test_every_tmux_call_goes_to_the_ride_watch_server(self):
        """Own socket: the rider's `tmux ls` never lists a ride session and a
        window they open can never be inside one."""
        seen = []

        def fake_run(argv, **kw):
            seen.append(argv)
            return TmuxResult(0, "")

        original = ride_watch.subprocess.run
        ride_watch.subprocess.run = fake_run
        self.addCleanup(setattr, ride_watch.subprocess, "run", original)
        self.watch._tmux(["has-session", "-t", "ride-1646"])
        self.assertEqual(seen[0][:3],
                         ["tmux", "-L", ride_watch.THREAD_TMUX_SOCKET])
        self.assertEqual(ride_watch.THREAD_TMUX_SOCKET, "ride-watch")



# ---------------------------------------------------------------------------
# 26.7 / 26.8 — the missed-bus watch, and progress that is not travel
# ---------------------------------------------------------------------------

REAL_LOG_0922 = real_log("debug-2026-09-22.jsonl")
# What the two 26.7 rules read, on top of what opens and moves a trip.
RIDE_TYPES_0922 = RIDE_TYPES_0921 | {
    "ADD_NOTIFICATION", "SET_LIVE_LEG_TIMES",
    "REALTIME_VEHICLE_POSITIONS_RESPONSE", "START_REROUTE"}

# 2026-09-22's geometry: I-35W & 98th St Station, stop 1:56831, and the stop
# after it. The bus is 6 km south, at the Burnsville end, where it really was.
STOP_98TH = ("1:56831", 44.825493, -93.290872)
STOP_NEXT = "1:56832"
BUS_FAR = (44.7719612, -93.2789764)          # vehicle 8228 at 08:38:38, 6.0 km


def missed_bus_itinerary(trip_id="1:1346857", board_ms=None,
                         access_m=2157.18):
    """bike -> Orange Line -> bike, with the fields the 26.7 plumbing keeps."""
    board_ms = board_ms if board_ms is not None else T0 + 600000
    stop_id, lat, lon = STOP_98TH
    return {"itinerary": {
        "startTime": T0, "endTime": T0 + 3600000, "duration": 3600,
        "legs": [
            {"mode": "BICYCLE", "transitLeg": False, "distance": access_m,
             "from": {"name": "(Current Location)", "lat": 44.8167536,
                      "lon": -93.3104098, "stop": None},
             "to": {"name": "I-35W & 98th St Station", "lat": lat,
                    "lon": lon}},
            {"mode": "BUS", "transitLeg": True, "distance": 16279.2,
             "route": {"shortName": None, "longName": "METRO Orange Line",
                       "gtfsId": "1:904"},
             "routeId": "1:904", "tripId": trip_id,
             "headsign": "ORANGE Downtown Minneapolis",
             "startTime": board_ms, "endTime": board_ms + 1100000,
             "from": {"name": "I-35W & 98th St Station", "lat": lat,
                      "lon": lon, "stopId": stop_id,
                      "stop": {"gtfsId": stop_id, "lat": lat, "lon": lon}},
             "to": {"name": "I-35W & Lake St Station", "lat": 44.948626,
                    "lon": -93.274662}},
        ]}}


def vehicle_poll(b, vehicles, route="1:904"):
    """A REALTIME_VEHICLE_POSITIONS_RESPONSE as the trip sheet logs it."""
    return b.action("REALTIME_VEHICLE_POSITIONS_RESPONSE",
                    {"routeId": route, "vehicles": vehicles})


def orange_vehicle(b, trip_id="1:1346857", next_stop=STOP_98TH[0],
                   where=BUS_FAR, age_s=30, label="8148"):
    """One feed entry whose AVL clock (`seconds`) is `age_s` behind now."""
    return {"vehicleId": "1:" + label, "label": label, "tripId": trip_id,
            "lat": where[0], "lon": where[1], "nextStopId": next_stop,
            "nextStopName": "I-35W & 98th St Station",
            "routeId": "1:904", "stopStatus": "IN_TRANSIT_TO",
            "seconds": (b.t // 1000) - age_s}


def missed_bus(b, board_ms, stop="I-35W & 98th St Station"):
    return b.notification(
        title="Missed bus", message="METRO Orange Line missed · next departure",
        ntype="MISSED_BUS",
        nid="MISSED_BUS_METRO Orange Line_%s_%d_%d" % (stop, board_ms, b.t))


def bus_here(b, trip_id="1:1346857", stop_id=STOP_98TH[0]):
    return b.notification(
        title="Bus here", message="METRO Orange Line · I-35W & 98th St Station",
        ntype="BOARD_BUS_ARRIVING",
        nid="BOARD_BUS_ARRIVING_%s_%s_arriving_%d" % (stop_id, trip_id, b.t))


def live_times(b, leg, board_ms, source):
    return b.action("SET_LIVE_LEG_TIMES", {str(leg): {
        "boardEpoch": board_ms, "boardSource": source, "boardRealtime": True,
        "alightEpoch": board_ms + 1100000, "realtime": True}})


class TestMissedBusPlumbing(RuleTestCase):
    """The three things 26.7 needed the daemon to keep and it did not."""

    def test_the_summary_keeps_the_boarding_stop_and_the_leg_length(self):
        summary = ride_watch.summarize_itinerary(missed_bus_itinerary())
        bike, bus = summary["legs"]
        self.assertEqual(bike["distance"], 2157.18)
        self.assertIsNone(bike["fromStopId"])     # a street leg has no stop
        self.assertEqual(bus["fromStopId"], "1:56831")
        self.assertEqual((bus["fromLat"], bus["fromLon"]),
                         (44.825493, -93.290872))
        self.assertEqual(bus["distance"], 16279.2)

    def test_the_stop_id_is_read_from_either_field(self):
        leg = {"from": {"name": "X", "stop": {"gtfsId": "1:7"}}}
        self.assertEqual(ride_watch.leg_from_stop_id(leg), "1:7")
        leg = {"from": {"name": "X", "stopId": "1:8", "stop": None}}
        self.assertEqual(ride_watch.leg_from_stop_id(leg), "1:8")
        self.assertIsNone(ride_watch.leg_from_stop_id({"from": {"stop": None}}))

    def test_a_missing_distance_is_none_not_a_crash(self):
        summary = ride_watch.summarize_itinerary(transit_itinerary())
        self.assertIsNone(summary["legs"][0]["distance"])
        self.assertIsNone(summary["legs"][1]["fromStopId"])

    def test_the_vehicle_record_keeps_next_stop_and_its_own_clock(self):
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000)
        vehicle_poll(b, [orange_vehicle(b, age_s=36)])
        watch = self.run_stream(b, finalize=False)
        rec, age = watch._trip_vehicle(SESSION, "1:1346857", b.t)
        self.assertEqual(rec["nextStopId"], "1:56831")
        self.assertAlmostEqual(age, 36, delta=1)

    def test_an_empty_poll_is_noted_and_does_not_erase_the_last_record(self):
        """25.4: 7 of 236 polls on 09-22 came back empty. The early return
        made those invisible; the record from the poll before still stands,
        because it is still what the app had."""
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000)
        vehicle_poll(b, [orange_vehicle(b)])
        b.advance(16000)
        vehicle_poll(b, [])
        watch = self.run_stream(b, finalize=False)
        polls = list(watch.route_polls[SESSION])
        self.assertEqual([q["count"] for q in polls], [1, 0])
        self.assertIsNotNone(watch._trip_vehicle(SESSION, "1:1346857", b.t))
        self.assertEqual(
            len(watch.route_vehicles[SESSION]["1:904"]["vehicles"]), 1)

    def test_a_poll_the_trip_is_missing_from_keeps_the_trip_s_record(self):
        """08:38:54 on 09-22 carried ten vehicles and not trip 1:1346857;
        the 08:38:38 record was still the freshest the app had."""
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000)
        vehicle_poll(b, [orange_vehicle(b)])
        b.advance(16000)
        vehicle_poll(b, [orange_vehicle(b, trip_id="1:999", label="8228")])
        watch = self.run_stream(b, finalize=False)
        self.assertIsNotNone(watch._trip_vehicle(SESSION, "1:1346857", b.t))

    def test_an_older_avl_fix_does_not_replace_a_newer_one(self):
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000)
        vehicle_poll(b, [orange_vehicle(b, age_s=10, next_stop=STOP_NEXT)])
        b.advance(5000)
        vehicle_poll(b, [orange_vehicle(b, age_s=60)])   # older fix
        watch = self.run_stream(b, finalize=False)
        rec, _ = watch._trip_vehicle(SESSION, "1:1346857", b.t)
        self.assertEqual(rec["nextStopId"], STOP_NEXT)

    def test_a_record_past_the_app_s_stale_limit_is_not_believed(self):
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000)
        vehicle_poll(b, [orange_vehicle(b, age_s=100)])
        b.advance(21000)                         # 121 s on the record's clock
        watch = self.run_stream(b, finalize=False)
        self.assertIsNone(watch._trip_vehicle(SESSION, "1:1346857", b.t))

    def test_live_leg_times_are_kept_by_epoch_with_their_source(self):
        board = T0 + 600000
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000)
        live_times(b, 1, board, "stop")
        b.advance(20000)
        live_times(b, 1, board - 60000, "trip")
        watch = self.run_stream(b, finalize=False)
        times = watch.trips[SESSION].live_board_times
        self.assertEqual(times[board]["source"], "stop")
        self.assertEqual(times[board - 60000]["source"], "trip")


class TestMissedBusStillComing(RuleTestCase):
    """26.7: the call that cost the rider a bus, and nothing said so.

    2026-09-22 08:38:55.108 MISSED_BUS for the 08:15 Orange Line at I-35W &
    98th St, with START_REROUTE {reason: missed-bus, autoApply: true} 8 ms
    later. At 08:38:38.236 vehicle 8148 on that trip was IN_TRANSIT_TO the
    stop, 5.2 km south, its record 36 s old; and 08:15:00 was the
    trip-sourced time the app had shown since 08:22:09 (26.1).
    """

    def waiting(self, trip_id="1:1346857"):
        b = StreamBuilder().start(missed_bus_itinerary(trip_id=trip_id))
        b.advance(1000).action("TRANSITION_LEG", {"legIndex": 1})
        b.advance(1000).position().progress(leg=1, prog=0.0, stops=12)
        return b

    def test_the_bus_still_heading_for_the_stop_pages(self):
        board = T0 + 600000
        b = self.waiting()
        b.advance(10000)
        vehicle_poll(b, [orange_vehicle(b, age_s=36)])
        b.advance(17000)
        missed_bus(b, board)
        watch = self.run_stream(b)
        found = self.find(watch, "missed-bus-still-coming")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "page")
        self.assertTrue(found[0]["context"]["vehicleArm"])
        self.assertFalse(found[0]["context"]["epochArm"])
        self.assertAlmostEqual(found[0]["context"]["recordAgeSec"], 53,
                               delta=1)
        sent = [p["body"] for p in watch.push_log if p.get("sent")]
        self.assertEqual(sent, ["Missed-bus alert is wrong: METRO Orange Line"
                                " still headed to I-35W & 98th St Station."])

    def test_a_trip_sourced_board_time_alone_is_a_finding_not_a_page(self):
        """The epoch arm says the arithmetic stood on a schedule; it does not
        say where the bus is. No vehicle record at all here."""
        board = T0 + 600000
        b = self.waiting()
        b.advance(5000)
        live_times(b, 1, board, "trip")
        b.advance(60000)
        missed_bus(b, board)
        watch = self.run_stream(b)
        found = self.find(watch, "missed-bus-still-coming")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")
        self.assertTrue(found[0]["context"]["epochArm"])
        self.assertIn("trip-sourced", found[0]["summary"])
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])

    def test_a_stop_sourced_board_time_is_not_evidence(self):
        board = T0 + 600000
        b = self.waiting()
        b.advance(5000)
        live_times(b, 1, board, "stop")
        b.advance(60000)
        missed_bus(b, board)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "missed-bus-still-coming"), [])

    def test_a_bus_that_has_moved_on_is_a_real_miss(self):
        """2026-09-04 11:22:41: the 537's record named the NEXT stop
        (1:44393, not 1:57525) — it had gone by. Quiet."""
        board = T0 + 600000
        b = self.waiting()
        b.advance(10000)
        vehicle_poll(b, [orange_vehicle(b, next_stop=STOP_NEXT, age_s=20)])
        b.advance(10000)
        missed_bus(b, board)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "missed-bus-still-coming"), [])

    def test_a_stale_record_is_not_evidence(self):
        board = T0 + 600000
        b = self.waiting()
        b.advance(10000)
        vehicle_poll(b, [orange_vehicle(b, age_s=100)])
        b.advance(25000)                          # 125 s on its own clock
        missed_bus(b, board)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "missed-bus-still-coming"), [])

    def test_another_trip_s_bus_is_not_this_one(self):
        board = T0 + 600000
        b = self.waiting()
        b.advance(10000)
        vehicle_poll(b, [orange_vehicle(b, trip_id="1:1346052")])
        b.advance(10000)
        missed_bus(b, board)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "missed-bus-still-coming"), [])

    def test_the_second_call_is_filed_and_does_not_page_again(self):
        """08:39:27, 32 s after the first: both are findings, one page."""
        board = T0 + 600000
        b = self.waiting()
        b.advance(10000)
        vehicle_poll(b, [orange_vehicle(b)])
        b.advance(5000)
        missed_bus(b, board)
        b.advance(32000)
        vehicle_poll(b, [orange_vehicle(b)])
        missed_bus(b, board + 660000)
        watch = self.run_stream(b)
        found = self.find(watch, "missed-bus-still-coming")
        self.assertEqual([f["severity"] for f in found], ["page", "warn"])
        self.assertEqual(len([p for p in watch.push_log
                              if p.get("sent")]), 1)

    def test_the_epoch_is_read_from_the_right_of_the_id(self):
        nid = ("MISSED_BUS_METRO Orange Line_I-35W & 98th St Station_"
               "1790082900000_1790084335102")
        self.assertEqual(ride_watch.RideWatch._notification_epoch(nid),
                         1790082900000)
        self.assertIsNone(ride_watch.RideWatch._notification_epoch(
            "MISSED_BUS_x"))

    @unittest.skipUnless(os.path.exists(REAL_LOG_0922),
                         "%s not present" % REAL_LOG_0922)
    def test_the_real_0922_calls_are_both_flagged(self):
        watch = replay_real_window(self, REAL_LOG_0922,
                                   (1790082240000, 1790086800000),
                                   types=RIDE_TYPES_0922)
        found = hits_of(watch, "missed-bus-still-coming")
        self.assertEqual([(f["tsMs"], f["severity"]) for f in found],
                         [(1790084335108, "page"), (1790084367067, "warn")],
                         [(f["time"], f["summary"]) for f in found])
        for f in found:
            self.assertTrue(f["context"]["epochArm"])
            self.assertTrue(f["context"]["vehicleArm"])
        self.assertEqual(found[0]["context"]["tripId"], "1:1346857")
        self.assertEqual(found[1]["context"]["tripId"], "1:1346052")

    @unittest.skipUnless(os.path.exists(REAL_LOG_0921),
                         "%s not present" % REAL_LOG_0921)
    def test_the_real_0921_lake_st_double_is_flagged(self):
        """25.1: 17:05:45 / 17:06:06, vehicle 8142 still bound for Lake St
        with a 62 s record — the guard 25.1 said should have fired."""
        watch = replay_real_window(self, REAL_LOG_0921,
                                   (1790027160000, 1790028480000),
                                   types=RIDE_TYPES_0922)
        found = hits_of(watch, "missed-bus-still-coming")
        self.assertEqual([f["tsMs"] for f in found],
                         [1790028345077, 1790028366038],
                         [(f["time"], f["summary"]) for f in found])
        self.assertEqual(found[0]["severity"], "page")

    @unittest.skipUnless(os.path.exists(REAL_LOG_0904),
                         "%s not present" % REAL_LOG_0904)
    def test_the_real_0904_miss_stays_quiet(self):
        watch = replay_real_window(self, REAL_LOG_0904,
                                   (1788537120000, 1788538980000),
                                   types=RIDE_TYPES_0922)
        self.assertEqual(hits_of(watch, "missed-bus-still-coming"), [])


class TestBoardArrivalVehicleFar(RuleTestCase):
    """26.7: "Bus here" with the bus 6 km away (08:16:52, 08:38:56)."""

    def run_bus_here(self, where, age_s, twice=False):
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000).position().progress(leg=0, prog=40.0)
        b.advance(1000)
        vehicle_poll(b, [orange_vehicle(b, where=where, age_s=age_s)])
        bus_here(b)
        if twice:
            b.advance(30000)
            vehicle_poll(b, [orange_vehicle(b, where=where, age_s=age_s)])
            bus_here(b)
        return self.run_stream(b)

    def test_six_km_away_is_a_warning(self):
        watch = self.run_bus_here(BUS_FAR, 13)
        found = self.find(watch, "board-arrival-vehicle-far")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")
        self.assertAlmostEqual(found[0]["context"]["vehicleToStopM"], 6026,
                               delta=10)
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])

    def test_a_bus_at_the_stop_is_quiet(self):
        # ~200 m north of the stop: every honest "Bus here" on disk was
        # 12-290 m out.
        watch = self.run_bus_here((44.827293, -93.290872), 30)
        self.assertEqual(self.find(watch, "board-arrival-vehicle-far"), [])

    def test_the_record_s_age_widens_the_limit(self):
        # ~900 m out. A 60 s-old record could be a bus that has since covered
        # it (limit 400 + 15*60 = 1300 m); a 10 s-old one could not (550 m).
        where = (44.817393, -93.290872)
        self.assertEqual(self.find(self.run_bus_here(where, 60),
                                   "board-arrival-vehicle-far"), [])
        self.assertEqual(len(self.find(self.run_bus_here(where, 10),
                                       "board-arrival-vehicle-far")), 1)

    def test_once_per_trip_and_stop(self):
        watch = self.run_bus_here(BUS_FAR, 13, twice=True)
        self.assertEqual(len(self.find(watch, "board-arrival-vehicle-far")), 1)

    def test_no_record_no_verdict(self):
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000).position().progress(leg=0, prog=40.0)
        bus_here(b)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "board-arrival-vehicle-far"), [])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0922),
                         "%s not present" % REAL_LOG_0922)
    def test_the_real_0922_pair_is_flagged(self):
        watch = replay_real_window(self, REAL_LOG_0922,
                                   (1790082240000, 1790086800000),
                                   types=RIDE_TYPES_0922)
        found = hits_of(watch, "board-arrival-vehicle-far")
        self.assertEqual([f["tsMs"] for f in found],
                         [1790083012086, 1790084336608],
                         [(f["time"], f["summary"]) for f in found])
        for f in found:
            self.assertGreater(f["context"]["vehicleToStopM"], 6000)


class TestProgressWithoutMotionNeedsTravel(RuleTestCase):
    """26.8: a percentage that does not measure travel is not evidence.

    2026-09-22 08:16:52 — `deviated`, 394 m off a parallel bike path, the
    projection flipped ~300 m along it between two ticks. 08:39:26 and
    08:44:50 — a 6.38 m BICYCLE leg, where a 1 m wobble is 15 points.
    """

    def ride(self, access_m=2157.18):
        b = StreamBuilder().start(missed_bus_itinerary(access_m=access_m))
        b.advance(1000).position().progress(leg=0, prog=60.0)
        return b

    def test_a_deviated_jump_files_nothing(self):
        b = self.ride()
        b.advance(1000).position_metres_north(3).progress(
            leg=0, prog=62.0, status="deviated")
        b.advance(1000).position_metres_north(6).progress(
            leg=0, prog=74.0, status="deviated")
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "progress-without-motion"), [])

    def test_the_same_jump_on_track_still_fires(self):
        b = self.ride()
        b.advance(1000).position_metres_north(3).progress(leg=0, prog=62.0)
        b.advance(1000).position_metres_north(6).progress(leg=0, prog=74.0)
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "progress-without-motion")), 1)

    def test_a_six_metre_leg_has_no_percentage_to_trust(self):
        b = self.ride(access_m=6.38)
        b.advance(1000).position_metres_north(1).progress(leg=0, prog=72.0)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "progress-without-motion"), [])

    def test_a_sixty_metre_leg_does(self):
        b = self.ride(access_m=60.0)
        b.advance(1000).position_metres_north(1).progress(leg=0, prog=72.0)
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "progress-without-motion")), 1)

    def test_a_freeze_released_on_an_on_track_tick_still_fires(self):
        """09-22 09:27:43, 12.17's freeze: pinned at 5.635 % through 19
        deviated ticks while the rider moved, released on an on_track tick
        to 23.15 %. The release is the defect and must survive."""
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000).position().progress(leg=0, prog=5.6)
        for i in range(19):
            b.advance(1000).position_metres_north(6 * (i + 1)).progress(
                leg=0, prog=5.635, status="deviated")
        b.advance(1000).position_metres_north(6 * 19 + 5).progress(
            leg=0, prog=23.15)
        watch = self.run_stream(b)
        found = self.find(watch, "progress-without-motion")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertIn("5.6", found[0]["summary"])

    def test_c_a_platform_wait_files_nothing_and_says_so(self):
        """2026-09-28 17:03:20: "92% -> 99% while the fix moved 3m" on a
        rider standing at the I-35W & Lake St platform, on_track, a 446 m
        leg, UPDATE_PROGRESS.waitingAtBoardingStop true."""
        b = StreamBuilder().start(missed_bus_itinerary(access_m=446.0))
        b.advance(1000).position().action("UPDATE_PROGRESS", {
            "currentLegIndex": 0, "currentLegProgress": 92.0,
            "status": "on_track", "waitingAtBoardingStop": True})
        b.advance(1000).position_metres_north(3).action("UPDATE_PROGRESS", {
            "currentLegIndex": 0, "currentLegProgress": 99.0,
            "status": "on_track", "waitingAtBoardingStop": True})
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "progress-without-motion"), [])
        with open(watch.log.path) as f:
            self.assertIn("suppressed at", f.read().split(
                "waiting at boarding stop")[0][-200:])

    def test_c_the_same_jump_not_waiting_still_fires(self):
        b = StreamBuilder().start(missed_bus_itinerary(access_m=446.0))
        b.advance(1000).position().action("UPDATE_PROGRESS", {
            "currentLegIndex": 0, "currentLegProgress": 92.0,
            "status": "on_track", "waitingAtBoardingStop": False})
        b.advance(1000).position_metres_north(3).action("UPDATE_PROGRESS", {
            "currentLegIndex": 0, "currentLegProgress": 99.0,
            "status": "on_track", "waitingAtBoardingStop": False})
        watch = self.run_stream(b)
        self.assertEqual(len(self.find(watch, "progress-without-motion")), 1)

    def test_a_suppressed_tick_spends_the_cooldown(self):
        """Suppressed, not skipped: a replay of 26.8 must only take findings
        away, so the would-be firing still holds the window it always held.
        (Letting it lapse un-masked seven firings across the 29 day files.)"""
        b = self.ride()
        b.advance(1000).position_metres_north(2).progress(
            leg=0, prog=74.0, status="deviated")
        b.advance(60000).position_metres_north(4).progress(leg=0, prog=90.0)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "progress-without-motion"), [])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0922),
                         "%s not present" % REAL_LOG_0922)
    def test_the_real_0922_rides(self):
        """Five firings -> two. Gone: 08:16:52 (deviated), 08:39:26 and
        08:44:50 (6.38 m leg). Kept: 09:27:43 (the freeze above) and
        09:10:38 — status `behind`, isOnRoute true at 29.6 m, a 1449.77 m leg:
        neither of 26.8's tests describes it, see the row."""
        watch = replay_real_window(self, REAL_LOG_0922,
                                   (1790082240000, 1790088300000))
        found = hits_of(watch, "progress-without-motion")
        self.assertEqual([f["time"] for f in found],
                         [ride_watch.fmt_hms(1790086238057),
                          ride_watch.fmt_hms(1790087263061)],
                         [(f["time"], f["summary"]) for f in found])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0909),
                         "%s not present" % REAL_LOG_0909)
    def test_the_real_0909_freeze_is_kept(self):
        watch = replay_real_window(self, REAL_LOG_0909,
                                   (1788963300000, 1788964620000))
        times = [f["time"] for f in hits_of(watch, "progress-without-motion")]
        self.assertIn("09:35:12", times)

    @unittest.skipUnless(os.path.exists(REAL_LOG_0901),
                         "%s not present" % REAL_LOG_0901)
    def test_the_real_0901_one_tick_snap_is_kept(self):
        """11:10:06, 0 % -> 100 % in one tick, status `completed` and
        isOnRoute false at 132 m: the early "You have arrived". This is why
        the isOnRoute arm the row proposed is not built."""
        watch = replay_real_window(self, REAL_LOG_0901,
                                   (1788277800000, 1788279120000))
        times = [f["time"] for f in hits_of(watch, "progress-without-motion")]
        self.assertIn("11:10:06", times)



# ---------------------------------------------------------------------------
# 29.2 — live slack the re-plan gate did not see; a bus the rider watched go
# ---------------------------------------------------------------------------

REAL_LOG_0923 = real_log("debug-2026-09-23.jsonl")
# What the two 29.2 rules read, on top of 26.7's.
RIDE_TYPES_0923 = RIDE_TYPES_0922 | {
    "AUTO_REPLAN", "ONBOARD_CANDIDATE_SNAPSHOT", "SET_DEPARTURE_OVERRIDE"}
# Ride 1 of muek9u3n-n8e67r (15:42:03-15:57:12) and ride 2 (15:57:47-16:07:58).
RIDE1_0923 = (1790196120000, 1790197035000)
RIDE2_0923 = (1790197060000, 1790197700000)


def quiet_replan_snapshot(b, access_end_ms, reason="quiet-replan-scoped",
                          board=None):
    """ONBOARD_CANDIDATE_SNAPSHOT as recordQuietReplanPlan dispatches it.

    A scoped re-plan's response is the access chain alone; a full one carries
    its own board leg (`board` = (tripId, startMs)).
    """
    legs = [{"mode": "BICYCLE", "transitLeg": False, "startTime": b.t,
             "endTime": access_end_ms}]
    if board is not None:
        legs.append({"mode": "BUS", "transitLeg": True, "tripId": board[0],
                     "startTime": board[1], "endTime": board[1] + 600000})
    return b.action("ONBOARD_CANDIDATE_SNAPSHOT", {
        "request": {"reason": reason, "arriveBy": False,
                    "from": {"lat": 44.8226665, "lon": -93.2984158,
                             "name": "Current location"}},
        "response": {"data": {"plan": {"itineraries": [{"legs": legs}]}}},
        "tMs": b.t})


def auto_replan(b, refused="access-misses-board",
                reason="quiet-replan-scoped"):
    return b.action("AUTO_REPLAN", {
        "accepted": refused is None, "autoApply": True, "originGapM": 0.86,
        "projectedM": 0.86, "reason": reason, "refusedBecause": refused,
        "tMs": b.t})


def board_live(b, board_ms, realtime=True, floor=False, leg=1):
    return b.action("SET_LIVE_LEG_TIMES", {str(leg): {
        "boardEpoch": board_ms, "boardSource": "stop",
        "boardRealtime": realtime, "boardIsFloor": floor,
        "alightEpoch": board_ms + 600000, "realtime": True}})


class TestProgressWithoutMotionRejoin(RuleTestCase):
    """67.5: a genuine route rejoin is not progress without motion.

    2026-10-20 09:16:58 — a deviated run whose matches carried fresh
    `matchedAtMs` stamps (an honest projection, 588 m off at the farthest),
    then a first on-route tick that read 91 %. 2026-09-22 09:27:43 is the
    opposite shape: one stamp and a bit-identical 101.52 m for 18 of 19 ticks,
    a frozen projection released on an on_track tick — 12.17's freeze, a
    defect. The discriminator is the hold class of the last deviated match.
    """

    LIVE = [127.1, 160.0, 207.6, 177.3, 140.0, 108.7]

    def ride(self):
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000).position().progress(leg=0, prog=1.0)
        return b

    def run_off(self, b, dists, prog=1.0, stamps="fresh", status="deviated"):
        """stamps: "fresh" (new stamp every tick), "held" (one stamp, live
        distances), "verbatim" (one stamp), "none" (no matchedAtMs)."""
        base = 1000000
        for i, d in enumerate(dists):
            b.advance(1000).position_metres_north(5 * (i + 1))
            self.last_m = 5 * (i + 1)
            stamp = {"fresh": base + 1000 * i, "held": base,
                     "verbatim": base, "none": None}[stamps]
            b.route_match(d, leg=0, on_route=False, stamp=stamp)
            b.progress(leg=0, prog=prog, status=status)
        return b

    def release(self, b, prog=91.3, dist=90.2, on_route=True, stamp=2000000,
                status="behind", wait=1000):
        b.advance(wait).position_metres_north(self.last_m + 2).route_match(
            dist, leg=0, on_route=on_route, stamp=stamp)
        b.progress(leg=0, prog=prog, status=status)
        return b

    def suppressed_logged(self, watch):
        with open(watch.log.path) as f:
            return "rejoin after an off-route run" in f.read()

    def fired(self, watch):
        return len(self.find(watch, "progress-without-motion"))

    def test_fresh_stamp_run_then_release_is_suppressed_with_a_log_line(self):
        b = self.ride()
        self.run_off(b, self.LIVE)
        self.release(b)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "progress-without-motion"), [],
                         self.rules(watch))
        self.assertTrue(self.suppressed_logged(watch))

    def test_held_stamp_live_distance_tail_is_suppressed(self):
        b = self.ride()
        self.run_off(b, self.LIVE[:3])
        self.run_off(b, self.LIVE[3:], stamps="held")
        self.release(b)
        watch = self.run_stream(b)
        self.assertEqual(self.fired(watch), 0, self.rules(watch))
        self.assertTrue(self.suppressed_logged(watch))

    def test_probe_a_catch_up_over_two_ticks_is_suppressed(self):
        """The excuse survives a first release tick that is not itself
        firing-eligible (4.0 % is under MOTION_PROGRESS_PCT of 1.0 %)."""
        b = self.ride()
        self.run_off(b, self.LIVE)
        self.release(b, prog=4.0)
        self.release(b, prog=91.3, wait=1000, stamp=2001000)
        watch = self.run_stream(b)
        self.assertEqual(self.fired(watch), 0, self.rules(watch))

    def test_suppression_spends_the_cooldown(self):
        b = self.ride()
        self.run_off(b, [127.1, 207.6, 108.7])
        self.release(b)
        b.advance(60000).position_metres_north(self.last_m + 4).progress(
            leg=0, prog=99.0, status="behind")
        watch = self.run_stream(b)
        self.assertEqual(self.fired(watch), 0)

    def test_pinned_distance_run_still_fires(self):
        """09-22 09:27:43: one stamp, 101.5 m bit for bit, then 5.635 ->
        23.15 % on an on-route tick."""
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000).position().progress(leg=0, prog=5.6)
        self.run_off(b, [101.52468578276265] * 19, 5.635, stamps="verbatim")
        self.release(b, prog=23.15, dist=99.0, status="on_track")
        watch = self.run_stream(b)
        self.assertEqual(self.fired(watch), 1, self.rules(watch))

    def test_honest_run_with_a_frozen_outright_tail_fires(self):
        b = self.ride()
        self.run_off(b, self.LIVE)
        self.run_off(b, [177.3] * 4, stamps="verbatim")
        self.release(b)
        watch = self.run_stream(b)
        self.assertEqual(self.fired(watch), 1, self.rules(watch))

    def test_jump_tick_off_route_fires(self):
        """09-01 11:10:06: the jump tick is isOnRoute false at 132 m."""
        b = self.ride()
        self.run_off(b, self.LIVE)
        self.release(b, prog=100.0, dist=132.0, on_route=False,
                     status="completed")
        watch = self.run_stream(b)
        self.assertEqual(self.fired(watch), 1, self.rules(watch))

    def test_no_stamp_run_fires(self):
        """Older clients send no matchedAtMs: unknown, not excused."""
        b = self.ride()
        self.run_off(b, self.LIVE, stamps="none")
        self.release(b, stamp=None)
        watch = self.run_stream(b)
        self.assertEqual(self.fired(watch), 1, self.rules(watch))

    def test_probe_b_nearly_pinned_distance_run_fires(self):
        """[250.0] x 10 + [250.1], one stamp: not a distinct-value count."""
        b = self.ride()
        self.run_off(b, [250.0] * 10, stamps="none")
        self.run_off(b, [250.1], stamps="none")
        self.release(b, prog=40.0, stamp=None)
        watch = self.run_stream(b)
        self.assertEqual(self.fired(watch), 1, self.rules(watch))

    def test_pinned_distance_run_fires_even_when_far(self):
        b = self.ride()
        self.run_off(b, [250.0] * 10, stamps="verbatim")
        self.release(b, prog=40.0)
        watch = self.run_stream(b)
        self.assertEqual(self.fired(watch), 1, self.rules(watch))

    def test_probe_c_stale_far_excursion_does_not_excuse_a_later_run(self):
        """dists [600, 590, 300] then 40 ticks at ~120 m: only the LAST
        match's class counts, and here it is frozen."""
        b = self.ride()
        self.run_off(b, [600.0, 590.0, 300.0])
        self.run_off(b, [120.0] * 40, stamps="verbatim")
        self.release(b, prog=60.0)
        watch = self.run_stream(b)
        self.assertEqual(self.fired(watch), 1, self.rules(watch))

    def test_jump_more_than_the_grace_after_the_release_fires(self):
        b = self.ride()
        self.run_off(b, self.LIVE)
        self.release(b, prog=1.2)          # release tick, not eligible
        self.release(b, prog=91.3, wait=12000, stamp=2012000)
        watch = self.run_stream(b)
        self.assertEqual(self.fired(watch), 1, self.rules(watch))

    def test_a_swap_inside_the_run_forgets_it(self):
        """Distances measured against the OLD route must not excuse a release
        on the NEW one: the rejoin marker is never made after a swap."""
        b = self.ride()
        self.run_off(b, self.LIVE)
        b.advance(500).swap()
        self.release(b, prog=1.2)
        watch = self.run_stream(b, finalize=False)
        trip = watch.trips.get(SESSION)
        self.assertIsNotNone(trip, "trip finalised; cannot inspect")
        self.assertIsNone(trip.rejoin)

    def test_last_deviated_match_older_than_two_seconds_fires(self):
        b = self.ride()
        self.run_off(b, self.LIVE)
        b.advance(3000).position_metres_north(self.last_m + 1)
        b.progress(leg=0, prog=1.0, status="deviated")   # no fresh match
        self.release(b)
        watch = self.run_stream(b)
        self.assertEqual(self.fired(watch), 1, self.rules(watch))

    def test_live_run_under_the_old_threshold_is_also_excused_now(self):
        """A shallow honest rejoin (< 170 m) is a rejoin too."""
        b = self.ride()
        self.run_off(b, [60.0, 90.0, 133.8, 110.0, 80.0])
        self.release(b, prog=60.0)
        watch = self.run_stream(b)
        self.assertEqual(self.fired(watch), 0, self.rules(watch))

    REAL_LOG_1020 = real_log("debug-2026-10-20.jsonl")

    @unittest.skipUnless(os.path.exists(REAL_LOG_1020),
                         "debug-2026-10-20.jsonl not present")
    def test_the_real_1020_rejoin_is_suppressed(self):
        """09:16:58 on `mvgr2jqp-b81j4g`: window 09:07-09:17."""
        watch = replay_real_window(self, self.REAL_LOG_1020,
                                   (1792505220000, 1792505830000),
                                   types=RIDE_TYPES_0921)
        self.assertEqual(hits_of(watch, "progress-without-motion"), [])
        with open(watch.log.path) as f:
            self.assertIn("rejoin after an off-route run", f.read())


class TestBoardArrivalBusNotHere(RuleTestCase):
    """54.3: "Bus here - 539" at 21:39:31 with the live board at 21:53:00."""

    def run_bus_here(self, ahead_ms, realtime=True, floor=False,
                     stale_ms=0):
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000).position().progress(leg=0, prog=40.0)
        b.advance(1000)
        board_live(b, b.t + ahead_ms, realtime=realtime, floor=floor)
        b.advance(stale_ms or 1000)
        bus_here(b)
        return self.run_stream(b)

    def test_thirteen_minutes_ahead_is_a_warning(self):
        watch = self.run_bus_here(13 * 60000 + 30000)
        found = self.find(watch, "board-arrival-bus-not-here")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")
        self.assertAlmostEqual(found[0]["context"]["aheadSec"], 808, delta=3)
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])

    def test_a_reading_with_no_source_does_not_print_none(self):
        """75.27: builds up to at least 09-21 sent no boardSource (336 of 336
        SET_LIVE_LEG_TIMES that day), and seven summaries across 08-28..09-21
        read "... is 4.0 min away (source None)"."""
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000).position().progress(leg=0, prog=40.0)
        b.advance(1000)
        board_live(b, b.t + 13 * 60000)
        del b.events[-1]["payload"]["1"]["boardSource"]
        b.advance(1000)
        bus_here(b)
        found = self.find(self.run_stream(b), "board-arrival-bus-not-here")
        self.assertEqual(len(found), 1)
        self.assertNotIn("None", found[0]["summary"])
        self.assertTrue(found[0]["summary"].endswith("min away"),
                        found[0]["summary"])
        named = self.find(self.run_bus_here(13 * 60000),
                          "board-arrival-bus-not-here")
        self.assertTrue(named[0]["summary"].endswith("(source stop)"),
                        named[0]["summary"])

    def test_sixty_seconds_ahead_is_quiet(self):
        watch = self.run_bus_here(61000)
        self.assertEqual(self.find(watch, "board-arrival-bus-not-here"), [])

    def test_a_scheduled_or_floor_or_stale_board_is_not_trusted(self):
        for kw in ({"realtime": False}, {"floor": True},
                   {"stale_ms": 120000}):
            watch = self.run_bus_here(13 * 60000, **kw)
            self.assertEqual(
                self.find(watch, "board-arrival-bus-not-here"), [], kw)

    def test_once_per_trip_and_stop(self):
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000).position().progress(leg=0, prog=40.0)
        b.advance(1000)
        board_live(b, b.t + 13 * 60000)
        b.advance(1000)
        bus_here(b)
        b.advance(30000)
        board_live(b, b.t + 12 * 60000)
        bus_here(b)
        watch = self.run_stream(b)
        self.assertEqual(
            len(self.find(watch, "board-arrival-bus-not-here")), 1)

    REAL_LOG_1016 = real_log("debug-2026-10-16.jsonl")

    @unittest.skipUnless(os.path.exists(REAL_LOG_1016),
                         "debug-2026-10-16.jsonl not present")
    def test_the_real_1015_layover_is_flagged(self):
        # 2026-10-16T02:39:31Z (21:39:31 local), board 21:53:00.
        watch = replay_real_window(self, self.REAL_LOG_1016,
                                   (1792118000000, 1792118600000),
                                   types=RIDE_TYPES_0922)
        found = hits_of(watch, "board-arrival-bus-not-here")
        self.assertEqual([f["tsMs"] for f in found], [1792118371084],
                         [(f["time"], f["summary"]) for f in found])
        self.assertAlmostEqual(found[0]["context"]["aheadSec"], 808.9,
                               delta=2)


class TestReplanRefusedWithLiveSlack(RuleTestCase):
    """29.2: 2026-09-23 15:49:33 refused a bike leg ending 15:54:00 as
    missing a bus the card showed at 15:57:22 (planned 15:53:42)."""

    PLANNED = T0 + 600000

    def refused(self, live_ms, access_end_ms, snapshot_lead_ms=1,
                twice=False, **live_kw):
        b = StreamBuilder().start(missed_bus_itinerary(board_ms=self.PLANNED))
        b.advance(1000).position().progress(leg=0, prog=10.0)
        b.advance(1000)
        board_live(b, live_ms, **live_kw)
        quiet_replan_snapshot(b, access_end_ms)
        b.advance(snapshot_lead_ms)
        auto_replan(b)
        if twice:
            b.advance(35000)
            board_live(b, live_ms + 40000, **live_kw)
            quiet_replan_snapshot(b, access_end_ms + 14000)
            b.advance(1)
            auto_replan(b)
        return self.run_stream(b)

    def test_live_slack_beyond_the_gate_s_is_a_warning(self):
        watch = self.refused(self.PLANNED + 220000, self.PLANNED + 18000)
        found = self.find(watch, "replan-refused-with-live-slack")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")
        ctx = found[0]["context"]
        self.assertEqual(ctx["slackMs"], 202000)
        self.assertEqual(ctx["plannedBoardMs"], self.PLANNED)
        self.assertEqual(ctx["liveBoardEpochMs"], self.PLANNED + 220000)
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])

    def test_once_per_trip(self):
        """15:50:08 refused again with 3m49s; the second is not filed."""
        watch = self.refused(self.PLANNED + 220000, self.PLANNED + 18000,
                             twice=True)
        self.assertEqual(
            len(self.find(watch, "replan-refused-with-live-slack")), 1)

    def test_slack_inside_the_gate_s_own_is_quiet(self):
        watch = self.refused(self.PLANNED + 28000, self.PLANNED + 18000)
        self.assertEqual(
            self.find(watch, "replan-refused-with-live-slack"), [])

    def test_a_floored_or_scheduled_board_time_is_not_live(self):
        for kw in ({"floor": True}, {"realtime": False}):
            watch = self.refused(self.PLANNED + 220000, self.PLANNED + 18000,
                                 **kw)
            self.assertEqual(
                self.find(watch, "replan-refused-with-live-slack"), [], kw)

    def test_no_candidate_snapshot_no_verdict(self):
        """Trip recording off: the verdict arrives with nothing to judge."""
        b = StreamBuilder().start(missed_bus_itinerary(board_ms=self.PLANNED))
        b.advance(1000).position().progress(leg=0, prog=10.0)
        board_live(b, self.PLANNED + 220000)
        auto_replan(b)
        watch = self.run_stream(b)
        self.assertEqual(
            self.find(watch, "replan-refused-with-live-slack"), [])

    def test_a_snapshot_from_another_re_plan_is_not_this_one(self):
        watch = self.refused(self.PLANNED + 220000, self.PLANNED + 18000,
                             snapshot_lead_ms=20000)
        self.assertEqual(
            self.find(watch, "replan-refused-with-live-slack"), [])

    def test_other_refusals_are_not_this_rule(self):
        b = StreamBuilder().start(missed_bus_itinerary(board_ms=self.PLANNED))
        b.advance(1000).position().progress(leg=0, prog=10.0)
        board_live(b, self.PLANNED + 220000)
        quiet_replan_snapshot(b, self.PLANNED + 18000)
        auto_replan(b, refused="arrives-later")
        watch = self.run_stream(b)
        self.assertEqual(
            self.find(watch, "replan-refused-with-live-slack"), [])

    def test_a_full_re_plan_onto_another_run_is_not_measured_here(self):
        b = StreamBuilder().start(missed_bus_itinerary(board_ms=self.PLANNED))
        b.advance(1000).position().progress(leg=0, prog=10.0)
        board_live(b, self.PLANNED + 220000)
        quiet_replan_snapshot(b, self.PLANNED + 18000,
                              reason="quiet-replan-full",
                              board=("1:999", self.PLANNED))
        auto_replan(b, reason="quiet-replan-full")
        watch = self.run_stream(b)
        self.assertEqual(
            self.find(watch, "replan-refused-with-live-slack"), [])

    @unittest.skipUnless(os.path.exists(REAL_LOG_0923),
                         "%s not present" % REAL_LOG_0923)
    def test_the_real_0923_refusal_fires_once(self):
        watch = replay_real_window(self, REAL_LOG_0923, RIDE1_0923,
                                   types=RIDE_TYPES_0923)
        found = hits_of(watch, "replan-refused-with-live-slack")
        self.assertEqual([f["tsMs"] for f in found], [1790196573260],
                         [(f["time"], f["summary"]) for f in found])
        ctx = found[0]["context"]
        self.assertEqual(ctx["candidateAccessEndMs"], 1790196840000)  # 15:54:00
        self.assertEqual(ctx["liveBoardEpochMs"], 1790197042000)      # 15:57:22
        self.assertEqual(ctx["plannedBoardMs"], 1790196822000)        # 15:53:42


def at_stop_progress(b, waiting=True, leg=0):
    return b.action("UPDATE_PROGRESS", {
        "currentLegIndex": leg, "currentLegProgress": 99.0,
        "status": "on_track", "waitingAtBoardingStop": waiting})


class TestAtStopWhenBusLeft(RuleTestCase):
    """29.2: 2026-09-23 vehicle 8223 left I-35W & 98th St (poll 15:55:23)
    with the rider at the stop and waitingAtBoardingStop, and no boarding."""

    AT_STOP = (STOP_98TH[1] + 0.0001, STOP_98TH[2])      # ~11 m north
    FAR = (STOP_98TH[1] + 0.0018, STOP_98TH[2])          # ~200 m north

    def stream(self, where=AT_STOP, waiting=True, after_status="IN_TRANSIT_TO",
               after_stop=STOP_NEXT, trip_id="1:1346857", ride=None,
               riding_first=False, tail_ms=65000, stop_early=False):
        b = StreamBuilder().start(missed_bus_itinerary())
        if riding_first:
            b.advance(500).action("SET_RIDING", {"tripId": "1:1346857",
                                                 "legIndex": 1})
        b.advance(1000).position(lat=where[0], lon=where[1])
        at_stop_progress(b, waiting=waiting)
        stopped = orange_vehicle(b, trip_id=trip_id, where=STOP_98TH[1:],
                                 age_s=20)
        stopped["stopStatus"] = "STOPPED_AT"
        vehicle_poll(b, [stopped])
        b.advance(20000).position(lat=where[0], lon=where[1])
        at_stop_progress(b, waiting=waiting)
        moved = orange_vehicle(b, trip_id=trip_id, next_stop=after_stop,
                               where=STOP_98TH[1:], age_s=20)
        moved["stopStatus"] = after_status
        vehicle_poll(b, [moved])
        self.left_ms = b.t
        if ride is not None:
            b.advance(ride).action("SET_RIDING", {"tripId": trip_id,
                                                  "legIndex": 1})
        if stop_early:
            b.advance(10000).action("STOP_GO_MODE")
            return b
        for _ in range(tail_ms // 5000):
            b.advance(5000).position(lat=where[0], lon=where[1])
        return b

    def test_the_bus_leaving_without_the_rider_is_a_warning(self):
        watch = self.run_stream(self.stream())
        found = self.find(watch, "at-stop-when-bus-left")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")
        self.assertEqual(found[0]["tsMs"], self.left_ms)
        ctx = found[0]["context"]
        self.assertLess(ctx["riderToStopM"], 30)
        self.assertGreaterEqual(ctx["detectedMs"] - self.left_ms, 60000)
        self.assertEqual(ctx["before"]["stopStatus"], "STOPPED_AT")
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])

    def test_a_boarding_inside_the_grace_is_quiet(self):
        watch = self.run_stream(self.stream(ride=40000))
        self.assertEqual(self.find(watch, "at-stop-when-bus-left"), [])

    def test_already_riding_it_is_quiet(self):
        watch = self.run_stream(self.stream(riding_first=True))
        self.assertEqual(self.find(watch, "at-stop-when-bus-left"), [])

    def test_waiting_at_the_stop_alone_is_enough(self):
        """The app's own verdict, with the fix 200 m out."""
        watch = self.run_stream(self.stream(where=self.FAR))
        self.assertEqual(len(self.find(watch, "at-stop-when-bus-left")), 1)

    def test_a_rider_neither_near_nor_waiting_is_quiet(self):
        watch = self.run_stream(self.stream(where=self.FAR, waiting=False))
        self.assertEqual(self.find(watch, "at-stop-when-bus-left"), [])

    def test_near_without_the_waiting_flag_is_enough(self):
        watch = self.run_stream(self.stream(waiting=False))
        self.assertEqual(len(self.find(watch, "at-stop-when-bus-left")), 1)

    def test_still_stopped_at_the_stop_is_not_leaving(self):
        watch = self.run_stream(self.stream(after_status="STOPPED_AT",
                                            after_stop=STOP_98TH[0]))
        self.assertEqual(self.find(watch, "at-stop-when-bus-left"), [])

    def test_another_trip_s_bus_is_not_this_one(self):
        watch = self.run_stream(self.stream(trip_id="1:1346052"))
        self.assertEqual(self.find(watch, "at-stop-when-bus-left"), [])

    def test_a_ride_ended_inside_the_grace_is_dropped(self):
        watch = self.run_stream(self.stream(stop_early=True))
        self.assertEqual(self.find(watch, "at-stop-when-bus-left"), [])

    def test_the_status_is_kept_on_the_trip_s_record(self):
        b = self.stream(tail_ms=0)
        watch = self.run_stream(b, finalize=False)
        rec, _ = watch._trip_vehicle(SESSION, "1:1346857", b.t)
        self.assertEqual(rec["stopStatus"], "IN_TRANSIT_TO")

    @unittest.skipUnless(os.path.exists(REAL_LOG_0923),
                         "%s not present" % REAL_LOG_0923)
    def test_the_real_0923_departure_fires(self):
        watch = replay_real_window(self, REAL_LOG_0923, RIDE1_0923,
                                   types=RIDE_TYPES_0923)
        found = hits_of(watch, "at-stop-when-bus-left")
        self.assertEqual([f["tsMs"] for f in found], [1790196923244],
                         [(f["time"], f["summary"]) for f in found])
        ctx = found[0]["context"]
        self.assertEqual(ctx["tripId"], "1:1346795")
        self.assertEqual(ctx["after"]["nextStopId"], "1:51110")
        self.assertTrue(ctx["waitingAtBoardingStop"])


class TestLiveSlackRulesStayQuiet(unittest.TestCase):
    """29.2's negatives: ride 2 of 09-23 (bike only) and all of 09-22."""

    @unittest.skipUnless(os.path.exists(REAL_LOG_0923),
                         "%s not present" % REAL_LOG_0923)
    def test_ride_2_of_0923_is_quiet(self):
        watch = replay_real_window(self, REAL_LOG_0923, RIDE2_0923,
                                   types=RIDE_TYPES_0923)
        for rule in ("replan-refused-with-live-slack",
                     "at-stop-when-bus-left"):
            self.assertEqual(hits_of(watch, rule), [], rule)

    @unittest.skipUnless(os.path.exists(REAL_LOG_0922),
                         "%s not present" % REAL_LOG_0922)
    def test_the_whole_0922_file_is_quiet(self):
        tmp = tempfile.mkdtemp(prefix="ride-watch-real-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch = ride_watch.run_replay(REAL_LOG_0922, watch=quiet_watch(tmp))
        for rule in ("replan-refused-with-live-slack",
                     "at-stop-when-bus-left"):
            self.assertEqual(hits_of(watch, rule), [], rule)


class TestActionStorm(RuleTestCase):
    """37.2 (i): one action type dispatched in a loop.

    2026-09-30 17:09-17:11, session muomy26h-g1zujp: 90 SET_ACTIVE_ITINERARY /
    45 SET_VISIBLE_ITINERARY in 130 s (46 / 23 in the worst 60 s), then
    "RangeError: Maximum call stack size exceeded" at 17:11:39 and an 83 s
    silent relaunch. Nothing filed. The exclusion set is the measured one in
    ACTION_STORM_EXCLUDED.
    """

    def burst(self, typ, n, gap_ms, trip=True, payload=None):
        b = StreamBuilder()
        if trip:
            b.start().advance(1000).progress(leg=1, stops=5)
        for i in range(n):
            b.advance(gap_ms).action(typ, payload or {"index": i % 2})
        return self.run_stream(b, finalize=False)

    def test_the_0930_storm_is_one_warn(self):
        """46 SET_ACTIVE_ITINERARY in 60 s: fails on master (no such rule)."""
        watch = self.burst("SET_ACTIVE_ITINERARY", 46, 1300)
        found = self.find(watch, "action-storm")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["severity"], "warn")
        self.assertEqual(found[0]["context"]["type"], "SET_ACTIVE_ITINERARY")
        self.assertEqual(found[0]["context"]["count"], 30)
        self.assertIn("SET_ACTIVE_ITINERARY", found[0]["summary"])
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])

    def test_position_responses_are_not_a_storm(self):
        """373 in 60 s on 08-27: one per in-flight request settling."""
        watch = self.burst("POSITION_RESPONSE", 373, 150)
        self.assertEqual(self.find(watch, "action-storm"), [])

    def test_live_leg_times_and_map_follow_are_not_a_storm(self):
        for typ, n in (("SET_LIVE_LEG_TIMES", 129), ("SET_MAP_FOLLOW", 45)):
            watch = self.burst(typ, n, 400, payload={"x": 1})
            self.assertEqual(self.find(watch, "action-storm"), [], typ)

    def test_ticks_are_not_a_storm(self):
        watch = self.burst("UPDATE_VEHICLE_MATCH", 80, 500)
        self.assertEqual(self.find(watch, "action-storm"), [])

    def test_below_the_threshold_says_nothing(self):
        """The next-highest type in 43 day files is ROUTING_RESPONSE at 21."""
        self.assertEqual(self.find(
            self.burst("SET_ACTIVE_ITINERARY", 29, 1000), "action-storm"), [])
        # 30 of them, but spread over more than 60 s
        self.assertEqual(self.find(
            self.burst("SET_ACTIVE_ITINERARY", 30, 2100), "action-storm"), [])

    def test_no_trip_no_finding(self):
        watch = self.burst("SET_ACTIVE_ITINERARY", 46, 1000, trip=False)
        self.assertEqual(self.find(watch, "action-storm"), [])

    def test_one_warn_per_type_per_five_minutes(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        for _ in range(90):                      # 117 s of storm
            b.advance(1300).action("SET_ACTIVE_ITINERARY", {"index": 1})
        for _ in range(40):                      # a second type: its own warn
            b.advance(1000).action("SET_VISIBLE_ITINERARY", {"index": 1})
        b.advance(6 * 60 * 1000)
        for _ in range(35):                      # a second storm, 6 min on
            b.advance(1000).action("SET_ACTIVE_ITINERARY", {"index": 1})
        watch = self.run_stream(b, finalize=False)
        found = self.find(watch, "action-storm")
        self.assertEqual([f["context"]["type"] for f in found],
                         ["SET_ACTIVE_ITINERARY", "SET_VISIBLE_ITINERARY",
                          "SET_ACTIVE_ITINERARY"])


class PlanSwapCase(RuleTestCase):
    """37.2 (82.1's storm): shared builder and no-push assertion."""

    def swaps(self, picks, undo_ms=17, gap_ms=900, trip=True,
              source="rider", second="anchor", second_trip="1:920520",
              verdict="applied", simulated=False):
        """`picks` taps, each as the 12-22 records run: PLAN_RETARGET then
        START_GO_MODE, and (second) the re-target that follows undo_ms later."""
        b = StreamBuilder()
        if trip:
            b.start().advance(70 * 1000).progress(leg=1, stops=5)
        if simulated:
            b.action("UPDATE_POSITION", {"source": "replay"})
        for _ in range(picks):
            b.advance(gap_ms)
            b.action("PLAN_RETARGET", {"source": source, "tripId": "1:920059",
                                       "verdict": "applied"}).start()
            if second:
                b.advance(undo_ms)
                b.action("PLAN_RETARGET", {"source": second,
                                           "tripId": second_trip,
                                           "verdict": verdict}).start()
        return self.run_stream(b, finalize=False)

    def both(self, watch):
        return (self.find(watch, "plan-swap-storm"),
                self.find(watch, "rider-pick-undone"))

    def assert_never_pushed(self, watch, found):
        for f in found:
            self.assertEqual(f["severity"], "warn")
            self.assertNotIn("paged", f)
        self.assertEqual(watch.push_log, [])
        self.assertEqual([t.pending_pages for t in watch.trips.values()
                          if t.pending_pages], [])


class TestPlanSwapStorm(PlanSwapCase):
    def installs(self, n, gap_ms):
        b = StreamBuilder().start().advance(70 * 1000).progress(leg=1, stops=5)
        for _ in range(n):
            b.advance(gap_ms).start()
        return self.run_stream(b, finalize=False)

    def test_six_installs_in_a_minute_is_one_warn(self):
        watch = self.installs(24, 400)
        found = self.find(watch, "plan-swap-storm")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["context"]["count"], 6)
        self.assertEqual(found[0]["context"]["riderPicks"], 0)
        self.assert_never_pushed(watch, found)

    def test_five_installs_in_a_minute_say_nothing(self):
        self.assertEqual(self.find(self.installs(5, 11000),
                                   "plan-swap-storm"), [])

    def test_six_spread_past_a_minute_say_nothing(self):
        self.assertEqual(self.find(self.installs(6, 12100),
                                   "plan-swap-storm"), [])

    def test_no_trip_no_finding(self):
        b = StreamBuilder()
        for i in range(8):
            b.advance(100).action("PLAN_RETARGET", {
                "source": "rider" if i % 2 == 0 else "anchor",
                "tripId": "1:%d" % i, "verdict": "applied"})
        self.assertEqual(self.both(self.run_stream(b, finalize=False)),
                         ([], []))

    def test_one_warn_per_five_minutes(self):
        b = StreamBuilder().start().advance(70 * 1000).progress(leg=1, stops=5)
        for quiet_min in (2, 6, 0):     # the middle storm is suppressed
            for _ in range(10):
                b.advance(500).start()
            b.advance(quiet_min * 60 * 1000)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "plan-swap-storm")), 2)

    def test_a_simulated_session_is_not_judged(self):
        self.assertEqual(self.both(self.swaps(12, simulated=True)), ([], []))


class TestRiderPickUndone(PlanSwapCase):
    def test_the_ping_pong_is_one_finding_of_each(self):
        watch = self.swaps(12)
        storm, undone = self.both(watch)
        self.assertEqual((len(storm), len(undone)), (1, 1), self.rules(watch))
        self.assertGreater(storm[0]["context"]["riderPicks"], 0)
        self.assertEqual(undone[0]["context"]["pickedTripId"], "1:920059")
        self.assertEqual(undone[0]["context"]["tripId"], "1:920520")
        self.assertEqual(undone[0]["context"]["gapMs"], 17)
        self.assert_never_pushed(watch, storm + undone)

    def test_one_undone_pick_is_enough(self):
        self.assertEqual(len(self.find(self.swaps(1), "rider-pick-undone")), 1)

    def test_anchor_only_retargets_say_nothing(self):
        watch = self.swaps(3, gap_ms=20000, source="anchor")
        self.assertEqual(self.find(watch, "rider-pick-undone"), [])

    def test_later_same_bus_refused_or_rider_is_not_undone(self):
        for kw in ({"undo_ms": 1001}, {"second_trip": "1:920059"},
                   {"verdict": "refused-overrun"}, {"second": "rider"}):
            self.assertEqual(
                self.find(self.swaps(1, **kw), "rider-pick-undone"), [], kw)


REAL_LOG_1222 = os.path.expanduser("~/otp-debug-logs/debug-2026-12-22.jsonl")


class TestPlanSwapsOnTheRealRides(RuleTestCase):
    """2026-12-22 `mxzc5fgg-vgf0z2`: twelve "Use this" taps in ten seconds,
    24 plan installs, and nothing filed. 09-13 and 09-21 hold the highest
    normal peaks (4 installs in 60 s). Times are UTC."""

    def slice(self, date, session, t0="00:00:00", t1="23:59:59"):
        path = os.path.expanduser("~/otp-debug-logs/debug-%s.jsonl" % date)
        if not os.path.exists(path):
            self.skipTest("%s not present" % path)
        return replay_session_slice(self, path, session,
                                    utc_ms(date, t0), utc_ms(date, t1))

    def test_the_1222_taps_are_one_finding_each_and_no_push(self):
        watch = self.slice("2026-12-22", "mxzc5fgg-vgf0z2",
                           "23:49:30", "23:49:41")
        for rule in ("plan-swap-storm", "rider-pick-undone"):
            found = self.find(watch, rule)
            self.assertEqual(len(found), 1, (rule, self.rules(watch)))
            self.assertEqual(found[0]["severity"], "warn")
            self.assertNotIn("paged", found[0])
        self.assertEqual([p for p in watch.push_log
                          if p.get("kind") == "page"], [])

    def test_the_normal_peaks_say_nothing(self):
        for date, session in (("2026-09-13", "mu01c0py-nrwza6"),
                              ("2026-09-21", "mubbbiy9-6zjoq9")):
            watch = self.slice(date, session)
            self.assertEqual(
                [f for f in watch.all_findings if f["rule"] in
                 ("plan-swap-storm", "rider-pick-undone")], [], date)


class TestSessionRestartInTrip(RuleTestCase):
    """37.2 (ii): the app relaunched in a live trip before boarding.

    2026-09-30: last record 17:11:39 (the RangeError), then `record-mode` /
    `start` / `resumed-session` / RESUME_GO_MODE all at 17:13:02, SET_RIDING
    17:13:06. The aboard rule returned on `riding is None`.
    """

    def relaunch(self, b):
        b._envelope(kind="session", event="record-mode")
        b._envelope(kind="session", event="start")
        b._envelope(kind="session", event="resumed-session")
        b.advance(1).action("RESUME_GO_MODE", transit_itinerary())
        return b

    def test_the_0930_relaunch_warns_with_the_gap(self):
        """Fails on master: the rule returned before looking."""
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        b.advance(2000)
        b._envelope(kind="error", message="RangeError: Maximum call stack")
        silent_from = b.t
        b.advance(83000)
        self.relaunch(b)
        b.advance(4000).riding()
        watch = self.run_stream(b, finalize=False)
        found = self.find(watch, "session-restart-in-trip")
        self.assertEqual(len(found), 1, self.rules(watch))
        f = found[0]
        self.assertEqual(f["severity"], "warn")
        self.assertEqual(f["context"]["marker"], "resumed-session")
        self.assertEqual(f["context"]["lastRecordMs"], silent_from)
        self.assertEqual(f["context"]["lastRecord"], "error")
        self.assertEqual(f["context"]["gapMs"], 83000)
        self.assertEqual(f["context"]["legIndex"], 1)
        self.assertIn("silent 83s", f["summary"])
        self.assertEqual(self.find(watch, "session-restart-while-aboard"), [])
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])

    def test_aboard_still_pages_unchanged(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        b.advance(1000).riding().vehicle_match().advance(60000)
        watch = self.run_stream(self.relaunch(b), finalize=False)
        found = self.find(watch, "session-restart-while-aboard")
        self.assertEqual([f["severity"] for f in found], ["page"])
        self.assertEqual(self.find(watch, "session-restart-in-trip"), [])

    def test_a_pre_boarding_warn_does_not_spend_the_aboard_page(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        b.advance(30000)
        self.relaunch(b)
        b.advance(5000).riding().vehicle_match().advance(120000)
        self.relaunch(b)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "session-restart-in-trip")), 1)
        self.assertEqual(
            [f["severity"] for f in
             self.find(watch, "session-restart-while-aboard")], ["page"])

    def test_nothing_after_arrival(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, stops=5)
        b.advance(1000).action("SET_ARRIVED", {}).advance(60000)
        watch = self.run_stream(self.relaunch(b), finalize=False)
        self.assertEqual(self.find(watch, "session-restart-in-trip"), [])


class TestRelaunchOtherInstall(RuleTestCase):
    """44.1: the app came back as a fresh install mid-ride, with no trip.

    2026-10-08, ride mv03zgn5-s6x6bb on dev-mucordp1-bm86i7ym: last record
    UPDATE_PROGRESS 17:48:14 at the platform, then at 18:01:39 a `bundle`
    boot record from never-seen device dev-mv04qybg-08n856s6 (native 0.0.36,
    version `builtin`), no RESUME and no START after it. Nothing was filed and
    the trip timed out at 18:03:17.
    """

    RIDE_DEVICE = "dev-mucordp1-bm86i7ym"

    def ride(self, native="0.0.36", silent_ms=805000):
        b = StreamBuilder(device=self.RIDE_DEVICE)
        b.bundle(version="2026.1008.1", native=native)
        b.advance(3000).start().advance(1000).progress(leg=1, stops=5)
        b.advance(60000).progress(leg=1, stops=5, prog=100.0)
        b.advance(silent_ms)
        return b

    def boot(self, b, device, native="0.0.36", version="builtin",
             session="fresh-install"):
        b.session, b.device = session, device
        b._envelope(kind="session", event="record-mode")
        b._envelope(kind="session", event="start")
        b.bundle(version=version, native=native)
        b.advance(2000)._envelope(kind="session", event="bundle_apply",
                                  bundle=version, outcome="none-pending")
        return b

    def test_the_1008_fresh_install_warns(self):
        """Fails on master: a boot on another device belonged to no ride."""
        b = self.boot(self.ride(), "dev-mv04qybg-08n856s6")
        # ...and a second fresh id 3 s later, as on 10-08 (mv0555x2-51mog9)
        b.advance(3000)
        self.boot(b, "dev-mv0555x2-19rku05o", version="2026.1008.1",
                  session="second-boot")
        watch = self.run_stream(b, finalize=False)
        found = self.find(watch, "relaunch-other-install")
        self.assertEqual(len(found), 1, self.rules(watch))
        f = found[0]
        self.assertEqual(f["severity"], "warn")
        self.assertEqual(f["context"]["device"], "dev-mv04qybg-08n856s6")
        self.assertEqual(f["context"]["app"], "dev app")
        self.assertTrue(f["context"]["neverSeen"])
        self.assertFalse(f["context"]["otherApp"])
        self.assertEqual(f["context"]["silentMs"], 805000)
        self.assertEqual(f["context"]["lastRecord"], "UPDATE_PROGRESS")
        self.assertIn("dev app came back as a new install", f["summary"])
        self.assertIn("805s", f["summary"])
        trip = watch.trips[SESSION]
        self.assertEqual(trip.relaunch_other_count, 2)
        self.assertEqual([p for p in watch.push_log if p.get("sent")], [])

    def test_the_store_app_opening_names_it(self):
        """The rider opens the App Store app (1.x) while the dev ride is quiet.
        The store app's device id is known (it booted earlier), so only the
        app switch can make this a finding."""
        b = StreamBuilder(device="store-phone", session="earlier")
        b.bundle(version="2026.0924.1", native="1.0.56")
        b.advance(60000)
        b.session, b.device = SESSION, self.RIDE_DEVICE
        b.bundle(version="2026.1008.1", native="0.0.36")
        b.advance(3000).start().advance(1000).progress(leg=1, stops=5)
        b.advance(300000)
        self.boot(b, "store-phone", native="1.0.56", version="2026.0924.1",
                  session="store-boot")
        watch = self.run_stream(b, finalize=False)
        found = self.find(watch, "relaunch-other-install")
        self.assertEqual(len(found), 1, self.rules(watch))
        f = found[0]
        self.assertEqual(f["context"]["app"], "store app")
        self.assertEqual(f["context"]["tripApp"], "dev app")
        self.assertFalse(f["context"]["neverSeen"])
        self.assertTrue(f["context"]["otherApp"])
        self.assertIn("store app (native 1.0.56) opened instead of the dev"
                      " app", f["summary"])

    def test_same_install_relaunch_is_not_this_rule(self):
        """Same device id: the session-restart rules own it."""
        b = self.boot(self.ride(), self.RIDE_DEVICE, version="2026.1008.1")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "relaunch-other-install"), [])

    def test_trip_still_talking_is_not_silent(self):
        b = self.boot(self.ride(silent_ms=20000), "dev-brand-new")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "relaunch-other-install"), [])

    def test_known_device_same_app_says_nothing(self):
        """A second phone the daemon already knows, on the same app."""
        b = StreamBuilder(device="other-dev-phone", session="earlier")
        b.bundle(version="2026.1008.1", native="0.0.36")
        b.advance(60000)
        b.session, b.device = SESSION, self.RIDE_DEVICE
        b.bundle(version="2026.1008.1", native="0.0.36")
        b.advance(3000).start().advance(1000).progress(leg=1, stops=5)
        b.advance(300000)
        self.boot(b, "other-dev-phone", version="2026.1008.1",
                  session="other-boot")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "relaunch-other-install"), [])

    def test_nothing_after_arrival(self):
        b = StreamBuilder(device=self.RIDE_DEVICE)
        b.bundle(version="2026.1008.1", native="0.0.36")
        b.advance(3000).start().advance(1000).progress(leg=1, stops=5)
        b.advance(1000).action("SET_ARRIVED", {}).advance(120000)
        self.boot(b, "dev-brand-new")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "relaunch-other-install"), [])

    def test_no_trip_no_finding(self):
        b = StreamBuilder(device=self.RIDE_DEVICE)
        b.bundle(version="2026.1008.1", native="0.0.36").advance(300000)
        self.boot(b, "dev-brand-new")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "relaunch-other-install"), [])

    def test_app_of_native(self):
        self.assertEqual(ride_watch.app_of_native("0.0.36"), "dev app")
        self.assertEqual(ride_watch.app_of_native("1.0.56"), "store app")
        self.assertIsNone(ride_watch.app_of_native("999.0.0"))
        self.assertIsNone(ride_watch.app_of_native(None))


class TestRerouteStormSaysWhatWasRefused(RuleTestCase):
    """37.2 (iii): 2026-09-30 17:35:46 read "4 reroutes within 5 min" when
    three re-plans had been refused (`arrives-later`) and one applied."""

    def verdict(self, b, accepted, refused=None, reason="quiet-replan-full"):
        return b.action("AUTO_REPLAN",
                        {"accepted": accepted, "autoApply": True,
                         "reason": reason, "refusedBecause": refused,
                         "tMs": b.t})

    def test_the_0930_window(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for gap, ok in ((1000, False), (61000, False), (54000, False),
                        (179000, True)):
            b.advance(gap)
            self.verdict(b, ok, None if ok else "arrives-later")
        watch = self.run_stream(b, finalize=False)
        found = self.find(watch, "reroute-storm")
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["summary"],
                         "4 re-plans in 5 min: 3 refused (arrives-later x3),"
                         " 1 applied")
        self.assertEqual(found[0]["context"]["refused"], 3)
        self.assertEqual(found[0]["context"]["applied"], 1)

    def test_a_start_reroute_takes_its_paired_verdict(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for i in range(4):
            b.advance(45000).action("START_REROUTE",
                                    {"autoApply": True,
                                     "reason": "boarded-earlier"})
            b.advance(2400)
            self.verdict(b, i == 0, None if i == 0 else "arrives-later",
                         reason="boarded-earlier")
        watch = self.run_stream(b, finalize=False)
        found = self.find(watch, "reroute-storm")
        self.assertEqual(len(found), 1)
        # The storm fires on the 4th START_REROUTE, before its verdict lands.
        self.assertIn("2 refused (arrives-later x2), 2 applied",
                      found[0]["summary"])
        entries = list(watch.trips[SESSION].reroute_times)
        self.assertEqual([e[2] for e in entries], [True, False, False, False])

    def test_all_applied(self):
        b = StreamBuilder().start().advance(1000).progress(stops=5)
        for _ in range(4):
            b.advance(45000)
            self.verdict(b, True)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "reroute-storm")[0]["summary"],
                         "4 re-plans in 5 min: 4 applied")



# --- multiple stops (43.1) ---------------------------------------------------
# The app's real shape, otprr gomode/multi-stop 17c751208: START_GO_MODE's
# payload is {itinerary, multiStop, originalFrom, roundTrip} (beginGoMode,
# lib/actions/go-mode.ts:1709) with multiStop = {index, roundTrip, segments,
# stopNames} (lib/util/multi-stop.ts MultiStopPlan); arriving at a stop logs
# the warn below right after SET_ARRIVED (go-mode.ts:7630); "Continue" is
# endGoMode() -> STOP_GO_MODE then beginGoMode() -> START_GO_MODE, and the
# segment warn after it (continueMultiStop, go-mode.ts:6339). One boot session
# id throughout.

MS_STOP = "Perennial Cycle"
MS_DEST = "Micro Center"


def multi_stop_payload(index, segments=2, stub=False, round_trip=None):
    """A START_GO_MODE payload for segment `index` of a multi-stop trip."""
    if stub:
        # debug-log.js summarisePayload: an oversized full-capture payload
        # (every segment's whole itinerary rides in multiStop.segments) is
        # swapped for a shape hint with the keys and nothing else.
        return {"__summary": True, "chars": 1180000,
                "keys": ["itinerary", "multiStop", "originalFrom",
                         "roundTrip"]}
    seg0 = transit_itinerary()["itinerary"]
    seg0["legs"][-1]["to"] = {"name": MS_STOP}
    seg1 = replacement_itinerary()["itinerary"]
    seg1["legs"][0]["from"] = {"name": MS_STOP}
    seg1["legs"][-1]["to"] = {"name": MS_DEST}
    segs = [seg0, seg1] + [replacement_itinerary(route_id="1:6",
                                                 trip_id="1:60%d" % i,
                                                 short="6")["itinerary"]
                           for i in range(segments - 2)]
    names = [MS_STOP] + ["Stop %d" % (i + 2) for i in range(segments - 2)] \
        + [MS_DEST]
    return {"itinerary": segs[index],
            "multiStop": {"index": index, "roundTrip": None,
                          "segments": segs, "stopNames": names},
            "originalFrom": {"lat": 44.8168, "lon": -93.3101, "name": "Home"},
            "roundTrip": round_trip}


def ms_arrived_warn(b, stop=1, of=1, name=MS_STOP):
    return b.console("warn", [
        "[go-mode] multi-stop: arrived at stop %d of %d (%s); no auto-end,"
        " waiting for the rider to continue" % (stop, of, name)])


def ms_segment_warn(b, k=2, n=2, route="21"):
    return b.console("warn", [
        "[go-mode] multi-stop: segment %d of %d started fresh=true route=%s"
        % (k, n, route)])


class TestMultiStopPause(RuleTestCase):
    """43.1's daemon half: a pause at a stop is not a trip that never ended.

    Start segment 1 -> arrive at the stop -> pause -> Continue -> segment 2
    -> arrive at the destination -> the app's 3-minute auto-end.
    """

    def segment_one(self, b=None, stub=False, segments=2):
        b = b or StreamBuilder(device="dev-ms")
        b.start(multi_stop_payload(0, segments=segments, stub=stub))
        b.advance(1000).position().advance(500).progress(leg=0, prog=5.0)
        b.advance(600000).position().advance(500).progress(
            leg=2, prog=99.0, dest=12.0)
        b.advance(15).action("SET_ARRIVED", b.t)
        ms_arrived_warn(b.advance(2), of=segments - 1)
        return b

    def pause(self, b, ms, alive=True, step=30000):
        """The errand. An app left open polls every 30 s (the arrived
        tracking interval); a pocketed phone says nothing at all."""
        if not alive:
            return b.advance(ms)
        done = 0
        while done < ms:
            b.advance(step).action("POSITION_FETCHING", {})
            done += step
        return b

    def continue_(self, b, index=1, segments=2, stub=False, gap=420):
        b.advance(900).stop()
        b.advance(gap).start(multi_stop_payload(index, segments=segments,
                                                stub=stub))
        ms_segment_warn(b.advance(3), k=index + 1, n=segments)
        return b

    def final_leg(self, b, auto_end=True):
        b.advance(1000).position().advance(500).progress(leg=0, prog=4.0)
        b.advance(900000).position().advance(500).progress(
            leg=2, prog=99.2, dest=20.0)
        b.advance(15).action("SET_ARRIVED", b.t)
        if auto_end:
            b.advance(180000).console("warn", [
                "[go-mode] auto-end: arrived 180s ago, ending the trip"])
            b.advance(1).stop()
        return b

    def whole_ride(self, pause_ms=20 * 60000, alive=True, stub=False):
        b = self.segment_one(stub=stub)
        self.pause(b, pause_ms, alive=alive)
        self.continue_(b, stub=stub)
        return self.final_leg(b)

    def test_read_multi_stop_reads_the_app_s_shape(self):
        kind, plan = ride_watch.read_multi_stop(multi_stop_payload(1))
        self.assertEqual(kind, "plan")
        self.assertEqual(plan, {"index": 1, "segments": 2,
                                "stopNames": [MS_STOP, MS_DEST]})
        self.assertEqual(ride_watch.read_multi_stop(transit_itinerary()),
                         ("none", None))
        p = transit_itinerary()
        p.update(multiStop=None, roundTrip=None, originalFrom=None)
        self.assertEqual(ride_watch.read_multi_stop(p), ("none", None))
        self.assertEqual(ride_watch.read_multi_stop(
            multi_stop_payload(0, stub=True)), ("unknown", None))

    def test_a_pause_at_a_stop_is_not_arrived_never_ended(self):
        """Twenty minutes in the shop with the app open, polling every 30 s:
        before 43.1 this filed arrived-never-ended at 270 s and the daemon
        closed the ride at 5 min."""
        watch = self.run_stream(self.whole_ride())
        self.assertEqual(self.find(watch, "arrived-never-ended"), [],
                         self.rules(watch))

    def test_the_next_segment_continues_the_same_ride(self):
        thread = StubThread()
        watch = self.run_stream(self.whole_ride(), thread=thread)
        self.assertEqual(len(watch.ended_trips), 1,
                         [t.end_reason for t in watch.ended_trips])
        trip = watch.ended_trips[0]
        self.assertEqual(trip.end_reason, "stop")
        self.assertEqual([i for _, i in trip.segments_started], [1])
        self.assertEqual(trip.multi_stop["index"], 1)
        self.assertEqual(len(thread.spawns), 1, thread.spawns)
        self.assertEqual(len(thread.of_kind("end")), 1, thread.lines())
        ledger = " | ".join(e.get("text", str(e)) if isinstance(e, dict)
                            else str(e) for e in trip.thread_events)
        self.assertIn("arrived at stop 1 of 1 (Perennial Cycle)", ledger)
        self.assertIn("segment 2 of 2", ledger)
        self.assertIn("arrived at destination", ledger)

    def test_a_segment_start_is_not_a_swap_or_a_relaunch(self):
        """No aboard-swap, no re-plan count, no relaunch warn — and the rider
        rode a bus on segment 1, so the riding fact was set going in."""
        b = StreamBuilder(device="dev-ms").start(multi_stop_payload(0))
        b.advance(1000).position().advance(500).progress(leg=1, prog=20.0)
        b.advance(500).vehicle_match().advance(10).riding()
        b.advance(600000).progress(leg=2, prog=99.0, dest=10.0)
        b.advance(15).action("SET_ARRIVED", b.t)
        ms_arrived_warn(b.advance(2))
        self.pause(b, 6 * 60000)
        # The phone relaunched in the shop: the session is resumed under the
        # same id (debug-log adoptSessionId), arrival and all.
        b.advance(1000)._envelope(kind="session", event="resumed-session")
        b.advance(3).action("RESUME_GO_MODE", {})
        self.continue_(b)
        self.final_leg(b)
        watch = self.run_stream(b)
        rules = self.rules(watch)
        for rule in ("aboard-swap", "reroute-storm", "session-restart-in-trip",
                     "session-restart-while-aboard", "itinerary-backwards",
                     "resumed-trip", "session-churn", "action-storm",
                     "arrived-never-ended"):
            self.assertNotIn(rule, rules, rules)
        trip = watch.ended_trips[0]
        self.assertEqual(len(watch.ended_trips), 1)
        self.assertIsNone(trip.riding)

    def test_a_pocketed_phone_holds_the_ride_past_the_silence_timeout(self):
        """An hour's errand with the webview asleep: SESSION_TIMEOUT_MS (15
        min of silence) used to end the ride, and the next segment opened a
        second one."""
        watch = self.run_stream(self.whole_ride(pause_ms=60 * 60000,
                                                alive=False))
        self.assertEqual([t.end_reason for t in watch.ended_trips], ["stop"])
        self.assertEqual(self.find(watch, "arrived-never-ended"), [])
        self.assertEqual(self.find(watch, "gps-gap"), [])

    def test_a_stubbed_payload_is_read_from_the_app_s_warns(self):
        """Three stops' worth of segments can overflow the 1 MB full-capture
        cap; the console warns carry the same facts."""
        watch = self.run_stream(self.whole_ride(stub=True))
        self.assertEqual(self.find(watch, "arrived-never-ended"), [],
                         self.rules(watch))
        self.assertEqual([t.end_reason for t in watch.ended_trips], ["stop"])
        self.assertEqual(
            [i for _, i in watch.ended_trips[0].segments_started], [1])

    def test_three_segments_pause_twice(self):
        b = self.segment_one(segments=3)
        self.pause(b, 10 * 60000)
        self.continue_(b, index=1, segments=3)
        b.advance(1000).position().advance(500).progress(leg=0, prog=4.0)
        b.advance(300000).progress(leg=2, prog=99.0, dest=8.0)
        b.advance(15).action("SET_ARRIVED", b.t)
        ms_arrived_warn(b.advance(2), stop=2, of=2, name="Stop 2")
        self.pause(b, 10 * 60000)
        self.continue_(b, index=2, segments=3)
        self.final_leg(b)
        watch = self.run_stream(b)
        self.assertEqual(self.find(watch, "arrived-never-ended"), [])
        self.assertEqual(len(watch.ended_trips), 1)
        self.assertEqual(
            [i for _, i in watch.ended_trips[0].segments_started], [1, 2])

    def test_the_destination_arrival_is_unchanged(self):
        """The LAST segment's arrival is an arrival: an app that never closes
        it is still reported, and the watcher still closes it at 5 min."""
        b = self.segment_one()
        self.pause(b, 5 * 60000)
        self.continue_(b)
        self.final_leg(b, auto_end=False)
        self.pause(b, ride_watch.ARRIVED_NEVER_ENDED_MS + 60000)
        watch = self.run_stream(b)
        hits = self.find(watch, "arrived-never-ended")
        self.assertEqual(len(hits), 1, self.rules(watch))
        self.assertEqual(hits[0]["severity"], "warn")
        self.assertEqual([t.end_reason for t in watch.ended_trips],
                         ["arrived"])

    def test_stop_at_a_stop_ends_the_ride_at_the_stop(self):
        """The rider tapped Stop on the arrival card and went home: no next
        START comes. The ride ends at the STOP, as any stopped trip does."""
        b = self.segment_one()
        self.pause(b, 3 * 60000)
        b.advance(1000).stop()
        stop_ms = b.t
        b.advance(5 * 60000).action("POSITION_FETCHING", {})
        watch = self.run_stream(b, finalize=False)
        self.assertEqual([(t.end_reason, t.end_ms) for t in watch.ended_trips],
                         [("stop", stop_ms)])
        self.assertEqual(self.find(watch, "arrived-never-ended"), [])
        # ...and at replay EOF the same, with nothing after the STOP.
        b2 = self.segment_one(StreamBuilder(session="ms-eof"))
        b2.advance(1000).stop()
        watch2 = self.run_stream(b2)
        self.assertEqual([t.end_reason for t in watch2.ended_trips], ["stop"])

    def test_an_unrelated_trip_after_a_stop_is_a_new_ride(self):
        b = self.segment_one()
        self.pause(b, 2 * 60000)
        b.advance(1000).stop()
        stop_ms = b.t
        b.advance(20000).start(transit_itinerary())   # multiStop absent
        b.advance(1000).position()
        watch = self.run_stream(b)
        self.assertEqual([(t.end_reason, t.end_ms) for t in
                          watch.ended_trips][:1], [("stop", stop_ms)])
        self.assertEqual(len(watch.ended_trips), 2)
        self.assertIsNone(watch.ended_trips[1].multi_stop)

    def test_a_pause_past_the_app_s_resume_window_closes_the_ride(self):
        b = self.segment_one()
        b.advance(ride_watch.MULTI_STOP_PAUSE_MAX_MS + 60000)
        b.action("POSITION_FETCHING", {})
        watch = self.run_stream(b, finalize=False)
        self.assertEqual([t.end_reason for t in watch.ended_trips],
                         ["timeout"])
        self.assertEqual(self.find(watch, "arrived-never-ended"), [])

    def test_a_round_trip_on_the_last_segment_is_carried(self):
        b = self.segment_one()
        self.pause(b, 60000)
        b.advance(900).stop()
        b.advance(400).start(multi_stop_payload(1, round_trip={
            "destination": {"name": "Home"}, "returnItinerary": {"legs": []}}))
        watch = self.run_stream(b, finalize=False)
        trip = watch.trips[SESSION]
        self.assertTrue(trip.round_trip)
        self.assertIsNone(trip.stop_pause)


def _board_cycles():
    def row(num, status, title="t"):
        return {"num": num, "status": status, "title": title}
    return [
        {"id": "c1", "data": {"number": 1, "bundle": {"dev": "2026.0921.1"},
                              "rows": [row("1.1", "in-prod"),
                                       row("1.2", "closed"),
                                       row("1.3", "measured"),
                                       row("1.4", "fail")]}},
        {"id": "c19", "data": {"number": 19, "bundle": {"dev": "2026.1012.2"},
                               "rows": [row("19.1", "on-dev"),
                                        row("19.2", "in-prod")]}},
        {"id": "c20", "data": {"number": 20,
                               "rows": [row("20.1", "on-dev"),
                                        row("20.2", "in-prod")]}},
    ]


class TestRowsThisRideCanTest(RuleTestCase):
    """47.3: the digest lists the board rows a ride can exercise."""

    def nums(self, bundle, docs=None):
        return [r["num"] for r in ride_watch.testable_rows(
            docs or _board_cycles(), bundle)]

    def test_listed_when_phone_bundle_is_at_or_above_the_cycles(self):
        self.assertEqual(self.nums("2026.1012.2"),
                         ["20.2", "19.1", "19.2", "1.1"])
        self.assertIn("19.1", self.nums("2026.1013.1"))

    def test_dropped_when_phone_bundle_is_older(self):
        self.assertEqual(self.nums("2026.1012.1"), ["20.2", "19.2", "1.1"])
        self.assertEqual(self.nums(None), ["20.2", "19.2", "1.1"])

    def test_closed_measured_fail_are_excluded(self):
        for n in ("1.2", "1.3", "1.4"):
            self.assertNotIn(n, self.nums("2026.1012.2"))

    def test_cap_of_twelve_holds_newest_cycle_first(self):
        rows = [{"num": "5.%d" % i, "status": "in-prod", "title": "x"}
                for i in range(30)]
        docs = _board_cycles() + [{"id": "c5", "data": {"number": 5,
                                                         "rows": rows}}]
        got = ride_watch.testable_rows(docs, "2026.1012.2")
        self.assertEqual(len(got), 12)
        self.assertEqual(got[0]["cycle"], "c20")

    def test_board_unreachable_is_one_line_and_never_raises(self):
        self.assertIsNone(ride_watch.fetch_board_cycles(
            url="http://127.0.0.1:1/api/list?path=cycles", timeout=0.5))
        lines = ride_watch.testable_rows_lines(None, "2026.1012.2", ["WALK"])
        self.assertEqual([l for l in lines if "unreachable" in l],
                         ["- (board unreachable)"])

    def test_digest_has_the_block_and_fetches_once_per_trip(self):
        watch = quiet_watch(self.tmp)
        calls = []
        watch.board_fetch = lambda: calls.append(1) or _board_cycles()
        trip = ride_watch.Trip("s1", T0, {"legs": [
            {"mode": "BICYCLE"}, {"mode": "BUS", "route": "5"}]})
        trip.bundle = "2026.1012.2"
        text = read_text(watch._write_digest(trip))
        watch._write_digest(trip)
        self.assertEqual(len(calls), 1)
        self.assertIn("## Rows this ride can test", text)
        self.assertIn("BICYCLE, BUS 5", text)
        self.assertIn("- 19.1 [on-dev, c19]", text)
        self.assertIn("please-make-a-centralized-sharded-petal.md", text)

    def test_digest_survives_a_dead_board(self):
        watch = quiet_watch(self.tmp)
        trip = ride_watch.Trip("s2", T0, None)
        self.assertIn("(board unreachable)",
                      read_text(watch._write_digest(trip)))

    def test_kickoff_prompt_names_the_block(self):
        p = ride_watch.thread_kickoff_prompt("r", "d", "/x/e", "/x/d.md", "s")
        self.assertIn("## Rows this ride can test", p)


class TestAutoMode(RuleTestCase):
    """65.2 B5: the Auto report section, auto-switch-flap, storm exemption."""

    def base(self):
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000).position().progress(leg=0, prog=40.0)
        return b

    def mode(self, b, on=True, preset="fastest"):
        return b.action("SET_AUTO_MODE", {"on": on, "preset": preset,
                                          "source": "chip"})

    def sw(self, b, outcome="switched", frm="14", to="18", why=None,
           preset="fastest", aboard=False, sid="s1", saving=4.2):
        return b.action("AUTO_SWITCH", {
            "aboard": aboard, "bikeSavedKm": None, "changesSaved": None,
            "fromRouteSet": frm, "outcome": outcome, "preset": preset,
            "push": "sent" if outcome == "switched" else None,
            "route": to, "savingMin": saving, "stop": None, "switches": 1,
            "switchId": sid, "tMs": b.t, "toRouteSet": to,
            "undoUntilMs": None, "why": why})

    def replan(self, b, reason):
        return b.action("AUTO_REPLAN", {
            "accepted": True, "autoApply": True, "heldBoardMissed": False,
            "originGapM": None, "planLeftByRider": False,
            "projectedAtMs": None, "projectedM": 0, "reason": reason,
            "refusedBecause": None, "tMs": b.t})

    def flaps(self, watch):
        return self.find(watch, "auto-switch-flap")

    def test_section_lists_preset_switch_undo_and_counts_holds(self):
        b = self.base()
        self.mode(b, preset="leastBike")
        b.advance(60000)
        self.sw(b, preset="leastBike", frm="14", to="18")
        b.advance(120000)
        self.sw(b, "undone", why="rider", preset="leastBike")
        for _ in range(3):
            b.advance(30000)
            self.sw(b, "held", why="confirming", preset="leastBike")
        b.advance(30000)
        self.sw(b, "held", why="cap", preset="leastBike")
        watch = self.run_stream(b, finalize=False)
        text = "\n".join(watch.auto_lines(watch.trips[SESSION]))
        self.assertIn("## Auto", text)
        self.assertIn("Preset: leastBike", text)
        self.assertIn("switch 14 -> 18 (saves 4.2 min)", text)
        self.assertIn("undone by rider", text)
        self.assertIn("Switches: 1, undos: 1", text)
        self.assertIn("Held: 4 (confirming x3, cap x1)", text)

    def test_section_is_in_the_status_doc_and_request(self):
        b = self.base()
        self.mode(b)
        watch = self.run_stream(b, finalize=False)
        trip = watch.trips[SESSION]
        self.assertIn("## Auto", "\n".join(watch.auto_lines(trip)))

    def test_four_switches_flap(self):
        b = self.base()
        self.mode(b)
        routes = ["14", "18", "21", "5", "9"]
        for i in range(4):
            b.advance(15 * 60000)
            self.sw(b, frm=routes[i], to=routes[i + 1], sid="s%d" % i)
        watch = self.run_stream(b, finalize=False)
        f = self.flaps(watch)
        self.assertEqual(len(f), 1, self.rules(watch))
        self.assertEqual(f[0]["context"]["cause"], "count")
        self.assertEqual(f[0]["context"]["preset"], "fastest")

    def test_three_switches_do_not_flap(self):
        b = self.base()
        self.mode(b)
        routes = ["14", "18", "21", "5"]
        for i in range(3):
            b.advance(15 * 60000)
            self.sw(b, frm=routes[i], to=routes[i + 1], sid="s%d" % i)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.flaps(watch), [])

    def test_undone_within_ten_minutes_flaps(self):
        b = self.base()
        self.mode(b, preset="simplest")
        b.advance(60000)
        self.sw(b, preset="simplest")
        b.advance(4 * 60000)
        self.sw(b, "undone", why="rider", preset="simplest")
        watch = self.run_stream(b, finalize=False)
        f = self.flaps(watch)
        self.assertEqual(len(f), 1, self.rules(watch))
        self.assertEqual(f[0]["context"]["cause"], "undone")
        self.assertEqual(f[0]["context"]["preset"], "simplest")

    def test_undone_after_ten_minutes_does_not(self):
        b = self.base()
        self.mode(b)
        self.sw(b)
        b.advance(11 * 60000)
        self.sw(b, "undone", why="rider")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.flaps(watch), [])

    def test_reversal_within_ten_minutes_flaps(self):
        b = self.base()
        self.mode(b)
        b.advance(60000)
        self.sw(b, frm="14", to="18", sid="a")
        b.advance(5 * 60000)
        self.sw(b, frm="18", to="14", sid="b")
        watch = self.run_stream(b, finalize=False)
        f = self.flaps(watch)
        self.assertEqual(len(f), 1, self.rules(watch))
        self.assertEqual(f[0]["context"]["cause"], "reversed")

    def test_reversal_after_ten_minutes_does_not(self):
        b = self.base()
        self.mode(b)
        self.sw(b, frm="14", to="18", sid="a")
        b.advance(12 * 60000)
        self.sw(b, frm="18", to="14", sid="b")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.flaps(watch), [])

    def test_auto_replans_are_exempt_from_the_storm(self):
        b = self.base()
        self.mode(b)
        for reason in ("auto-switch", "auto-switch-aboard", "auto-switch-undo",
                       "auto-board-stop", "auto-switch", "auto-board-stop"):
            b.advance(20000)
            self.replan(b, reason)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.find(watch, "reroute-storm"), [])
        self.assertEqual(len(watch.trips[SESSION].reroute_times), 0)

    def test_other_replans_still_storm(self):
        b = self.base()
        for _ in range(6):
            b.advance(20000)
            self.replan(b, "quiet-replan-scoped")
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.find(watch, "reroute-storm")), 1,
                         self.rules(watch))

    def test_no_auto_records_means_no_section_and_no_finding(self):
        watch = self.run_stream(self.base(), finalize=False)
        trip = watch.trips[SESSION]
        self.assertEqual(watch.auto_lines(trip), [])
        self.assertEqual(self.flaps(watch), [])
        self.assertFalse(trip.auto_modes or trip.auto_entries)

    def test_auto_off_only_still_reports_the_mode(self):
        b = self.base()
        self.mode(b, on=False)
        watch = self.run_stream(b, finalize=False)
        text = "\n".join(watch.auto_lines(watch.trips[SESSION]))
        self.assertIn("Auto off", text)


class TestFasterRouteOffers(RuleTestCase):
    """56.1: the offer section, faster-route-storm, and the 56.2 cadence."""

    def offer(self, b, outcome="offered", kind="faster", saving=6.0,
              push="none", why=None, route="14"):
        return b.action("FASTER_ROUTE_OFFER", {
            "addedBikeKm": 0.0, "bikeSavedKm": 1.2, "kind": kind,
            "laterMin": 0.0, "offerId": "o1", "offers": 1,
            "outcome": outcome, "push": push if outcome == "offered" else None,
            "pushes": 0, "route": route, "routeSet": "14",
            "savingMin": saving, "source": "ordinary", "tMs": b.t,
            "why": why})

    def base(self):
        b = StreamBuilder().start(missed_bus_itinerary())
        b.advance(1000).position().progress(leg=0, prog=40.0)
        return b

    def storm(self, watch):
        return self.find(watch, "faster-route-storm")

    def test_section_lists_each_offer_with_outcome_and_push(self):
        b = self.base()
        b.advance(60000)
        self.offer(b, push="sent", kind="lessBike", saving=0.0)
        b.advance(30000)
        self.offer(b, "kept")
        b.advance(300000)
        self.offer(b, "offered", kind="aboard", push="replaced")
        b.advance(60000)
        self.offer(b, "expired", why="board-time")
        watch = self.run_stream(b, finalize=False)
        text = "\n".join(watch.faster_route_lines(watch.trips[SESSION]))
        self.assertIn("## Faster-route offers (2)", text)
        self.assertIn("lessBike 1.2 km less biking, offered, push sent", text)
        self.assertIn("Keep mine", text)
        self.assertIn("aboard 6.0 min, offered, push replaced", text)
        self.assertIn("expired (board-time)", text)

    def test_no_offers_says_none(self):
        watch = self.run_stream(self.base(), finalize=False)
        text = "\n".join(watch.faster_route_lines(watch.trips[SESSION]))
        self.assertIn("- (none)", text)
        self.assertEqual(self.storm(watch), [])

    def test_three_offers_in_ten_minutes_is_a_storm(self):
        b = self.base()
        for _ in range(3):
            b.advance(120000)
            self.offer(b)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(len(self.storm(watch)), 1, self.rules(watch))
        self.assertEqual(self.storm(watch)[0]["severity"], "warn")

    def test_two_offers_or_spread_out_offers_are_not(self):
        b = self.base()
        for _ in range(3):
            b.advance(400000)
            self.offer(b)
        watch = self.run_stream(b, finalize=False)
        self.assertEqual(self.storm(watch), [])

    def test_three_pushes_in_a_ride_is_a_storm(self):
        b = self.base()
        for push in ("sent", "replaced", "replaced"):
            b.advance(900000)
            self.offer(b, push=push)
        watch = self.run_stream(b, finalize=False)
        found = self.storm(watch)
        self.assertEqual(len(found), 1, self.rules(watch))
        self.assertEqual(found[0]["context"]["pushes"], 3)

    def switched_ride(self, arrive_after_ms):
        b = self.base()
        b.advance(60000)
        self.offer(b, "switched", saving=5.0)
        b.advance(arrive_after_ms)
        b.action("SET_ARRIVED", 1)
        return self.run_stream(b)

    def test_switch_that_arrives_later_than_offered_is_a_storm(self):
        # plan ended T0+3600000; 5 min saving promises T0+3300000
        watch = self.switched_ride(3600000 - 61000 - 1000 + 60000)
        found = self.storm(watch)
        self.assertEqual(len(found), 1, self.rules(watch))
        c = found[0]["context"]
        self.assertEqual(c["offeredArrivalMs"], T0 + 3600000 - 300000)
        self.assertEqual(c["lateMin"], round(
            (c["arrivedMs"] - c["offeredArrivalMs"]) / 60000.0, 1))
        self.assertGreater(c["lateMin"], 2.0)

    def test_switch_that_arrives_on_time_is_quiet(self):
        watch = self.switched_ride(3300000 - 62000)
        self.assertEqual(self.storm(watch), [])

    def test_cadence_is_the_median_aboard_spacing(self):
        b = self.base()
        snap = {"reason": "periodic", "request": {}, "response": {}}
        b.advance(1000)
        b.action("REROUTE_SNAPSHOT", snap)          # before boarding
        b.advance(1000).riding()
        for gap in (360000, 360000, 120000, 360000):
            b.advance(gap)
            b.action("REROUTE_SNAPSHOT", snap)
        watch = self.run_stream(b, finalize=False)
        text = ride_watch.RideWatch.snapshot_cadence_text(watch.trips[SESSION])
        self.assertIn("median spacing of REROUTE_SNAPSHOTs while aboard: 360 s"
                      " over 3 gaps", text)

    def test_cadence_with_no_aboard_snapshots(self):
        watch = self.run_stream(self.base(), finalize=False)
        text = ride_watch.RideWatch.snapshot_cadence_text(watch.trips[SESSION])
        self.assertIn("no two REROUTE_SNAPSHOTs while aboard", text)


class TestRenderErrorBurst(RuleTestCase):
    """59.1: a dead MapLibre render loop repeats one error until force-quit."""

    MSG = "Error: Attempting to run(), but is already running."

    def burst(self, n, gap=1000, msg=None, stack="run@x.js:1 <- _render@x.js:2",
              b=None):
        b = b or StreamBuilder().start().advance(1000).progress()
        for _ in range(n):
            b.advance(gap)
            b._envelope(kind="error", message=msg or self.MSG, stack=stack,
                        source="capacitor://localhost/index.js", line=1, col=1)
        return b

    def hits(self, b):
        watch = self.run_stream(b, finalize=False)
        return watch, self.find(watch, "render-error-burst")

    def test_five_in_a_minute_fires_once_and_pages(self):
        watch, hits = self.hits(self.burst(30))
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "page")
        self.assertEqual(hits[0]["context"]["count"], 5)
        sent = [p for p in watch.push_log if p.get("sent")]
        self.assertEqual(len(sent), 1)
        self.assertIn("Force-quit", sent[0]["body"])

    def test_four_does_not_fire(self):
        _, hits = self.hits(self.burst(4))
        self.assertEqual(hits, [])

    def test_five_spread_over_more_than_a_minute_does_not_fire(self):
        _, hits = self.hits(self.burst(5, gap=20000))
        self.assertEqual(hits, [])

    def test_unrelated_identical_errors_do_not_fire(self):
        _, hits = self.hits(self.burst(10, msg="TypeError: boom",
                                       stack="foo@x.js:1 <- bar@x.js:2"))
        self.assertEqual(hits, [])

    def test_render_in_stack_alone_counts(self):
        _, hits = self.hits(self.burst(5, msg="TypeError: x is not a function"))
        self.assertEqual(len(hits), 1)

    def test_different_messages_do_not_pool(self):
        b = StreamBuilder().start().advance(1000).progress()
        for i in range(8):
            self.burst(1, msg="Error: already running %d" % i, b=b)
        _, hits = self.hits(b)
        self.assertEqual(hits, [])


REAL_LOG_1209 = real_log("debug-2026-12-09.jsonl")
REAL_LOG_1215 = real_log("debug-2026-12-15.jsonl")


def utc_ms(day, hms):
    h, m, sec = [int(x) for x in hms.split(":")]
    y, mo, d = [int(x) for x in day.split("-")]
    return int(datetime.datetime(
        y, mo, d, h, m, sec, tzinfo=datetime.timezone.utc).timestamp() * 1000)


def replay_session_slice(case, path, session, t0, t1):
    """Every record of one session with t0 <= t < t1 (ms), unfiltered by type
    — the boarding-evidence rules read matches, progress, taps and console."""
    tmp = tempfile.mkdtemp(prefix="ride-watch-real-")
    case.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
    watch = quiet_watch(tmp)
    with open(path, "rb") as f:
        for raw in f:
            if session.encode() not in raw:
                continue
            obj = json.loads(raw)
            if t0 <= obj.get("t", 0) < t1:
                watch.process(obj)
    watch.finalize_replay()
    return watch


@unittest.skipUnless(os.path.exists(REAL_LOG_1209), "%s not present" % REAL_LOG_1209)
class TestFalseBoardRulesOnTheRealRide1209(RuleTestCase):
    """77.5: 2026-12-09 `mxgfreod-33mc2s`, the ride that boarded a Blue Line
    train on one 94-s-old frame. Every timestamp below is UTC, from the day
    file; the daemon had no rule for any of them (it filed only the dropped
    fact, as "a boarding it had confirmed")."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="ride-watch-1209-")
        cls.watch = quiet_watch(cls.tmp)
        t0, t1 = utc_ms("2026-12-09", "18:13:00"), utc_ms("2026-12-09", "18:41:50")
        with open(REAL_LOG_1209, "rb") as f:
            for raw in f:
                if b"mxgfreod-33mc2s" not in raw:
                    continue
                obj = json.loads(raw)
                if t0 <= obj.get("t", 0) < t1:
                    cls.watch.process(obj)
        cls.watch.finalize_replay()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def one(self, rule):
        hits = self.find(self.watch, rule)
        self.assertEqual(len(hits), 1, [(f["rule"], f["tsMs"])
                                        for f in self.watch.all_findings])
        return hits[0]

    def at(self, hms):
        return utc_ms("2026-12-09", hms) // 1000

    def test_b_first_progress_aboard_reads_the_leg_complete(self):
        f = self.one("aboard-start-leg-complete")
        self.assertEqual(f["tsMs"] // 1000, self.at("18:13:56"))
        self.assertEqual(f["context"]["currentLegProgress"], 100)
        self.assertEqual(f["severity"], "warn")

    def test_c_the_alight_leg_was_skipped(self):
        f = self.one("leg-skipped")
        self.assertEqual(f["tsMs"] // 1000, self.at("18:35:39"))
        self.assertEqual((f["context"]["fromLeg"], f["context"]["toLeg"]),
                         (2, 4))
        self.assertEqual(f["severity"], "warn")

    def test_d_the_blue_line_boarding_rests_on_one_stale_frame(self):
        f = self.one("boarded-on-one-frame")
        self.assertEqual(f["tsMs"] // 1000, self.at("18:35:42"))
        self.assertEqual(f["context"]["consecutiveFrames"], 1)
        self.assertGreater(f["context"]["frameAgeS"], 60)
        self.assertGreater(f["context"]["distanceMeters"], 200)

    def test_a_the_drop_is_a_probable_false_boarding(self):
        f = self.one("riding-fact-dropped")
        self.assertEqual(f["tsMs"] // 1000, self.at("18:37:22"))
        self.assertTrue(f["context"]["probableFalseBoarding"])
        self.assertTrue(f["context"]["automaticConfirm"])
        self.assertIn("a one-frame match", f["context"]["reasons"])
        self.assertTrue(f["summary"].startswith("probable false boarding"))
        self.assertNotIn("it had confirmed", f["summary"])
        self.assertEqual(f["severity"], "warn")

    def test_the_new_rules_never_page(self):
        for rule in ("aboard-start-leg-complete", "leg-skipped",
                     "boarded-on-one-frame", "riding-fact-dropped"):
            for f in self.find(self.watch, rule):
                self.assertNotEqual(f["severity"], "page", rule)
                self.assertNotIn("paged", f)

    def test_the_neighbouring_rules_are_unchanged(self):
        rep = self.one("notification-repeat")
        self.assertEqual(rep["tsMs"] // 1000, self.at("18:14:24"))
        self.assertEqual(rep["severity"], "page")
        dev = self.one("deviated-streak")
        self.assertEqual(dev["tsMs"] // 1000, self.at("18:38:53"))
        self.assertEqual(dev["severity"], "page")


@unittest.skipUnless(os.path.exists(REAL_LOG_1215), "%s not present" % REAL_LOG_1215)
class TestUpdaterLinesOnTheRealRide1215(RuleTestCase):
    """79.2a: 2026-12-15 `mxozhzjr-er438v` — eight failed version checks and a
    stats-batch failure were four of the ride's six findings."""

    def test_the_updater_lines_are_one_info_line_not_console_errors(self):
        watch = replay_session_slice(
            self, REAL_LOG_1215, "mxozhzjr-er438v",
            utc_ms("2026-12-15", "00:00:00"), utc_ms("2026-12-16", "00:00:00"))
        for f in self.find(watch, "console-error"):
            self.assertNotIn("CapgoUpdater", f["summary"])
            self.assertNotIn("stats batch", f["summary"])
        upd = self.find(watch, "updater-checks-failed")
        self.assertEqual(len(upd), 1, self.rules(watch))
        self.assertEqual(upd[0]["severity"], "info")
        self.assertGreaterEqual(upd[0]["context"]["count"], 9)
        self.assertLess(upd[0]["context"]["firstMs"],
                        upd[0]["context"]["lastMs"])


class TestBoardingEvidenceRulesSynthetic(RuleTestCase):
    def match(self, b, frames, frame_age_s, dist, vehicle="1:900"):
        return b.action("UPDATE_VEHICLE_MATCH", {
            "consecutiveFrames": frames, "consecutiveMatches": frames,
            "emptyPolls": 0,
            "match": {"confidence": "high", "vehicleId": vehicle,
                      "tripId": "1:100", "label": "9",
                      "distanceMeters": dist,
                      "frameSeconds": b.t / 1000.0 - frame_age_s}})

    def test_one_fresh_near_frame_is_not_flagged(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, prog=5)
        self.match(b, 1, 10, 50)
        b.advance(100).riding()
        self.assertEqual(self.find(self.run_stream(b), "boarded-on-one-frame"), [])

    def test_many_frames_are_not_flagged_however_old(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, prog=5)
        self.match(b, 5, 120, 400)
        b.advance(100).riding()
        self.assertEqual(self.find(self.run_stream(b), "boarded-on-one-frame"), [])

    def test_the_riders_own_onboard_pick_is_not_flagged(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, prog=5)
        b.action("GO_MODE_CONTROL_TAP", {"control": "onboard-preview-confirm"})
        self.match(b, 1, 120, 400)
        b.advance(100).riding()
        self.assertEqual(self.find(self.run_stream(b), "boarded-on-one-frame"), [])

    def test_a_stale_one_frame_boarding_is_flagged_once(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, prog=5)
        self.match(b, 1, 94, 320)
        b.advance(100).riding()
        b.advance(1000).riding()
        hits = self.find(self.run_stream(b), "boarded-on-one-frame")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "warn")

    def test_leg_skipped_needs_two_legs_and_the_same_bus(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, prog=5)
        b.riding(leg=1)
        self.match(b, 40, 2, 20)
        b.advance(500).transition_leg(2)
        self.assertEqual(self.find(self.run_stream(b, finalize=False), "leg-skipped"), [])
        b2 = StreamBuilder().start().advance(1000).progress(leg=1, prog=5)
        b2.riding(leg=1)
        self.match(b2, 40, 2, 20)
        b2.advance(500).transition_leg(3)
        hits = self.find(self.run_stream(b2, finalize=False), "leg-skipped")
        self.assertEqual(len(hits), 1)
        self.assertEqual((hits[0]["context"]["fromLeg"], hits[0]["context"]["toLeg"]), (1, 3))

    def test_leg_skipped_is_quiet_when_the_bus_is_not_matched(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, prog=5)
        b.riding(leg=1)
        b.advance(500).transition_leg(3)
        self.assertEqual(self.find(self.run_stream(b, finalize=False), "leg-skipped"), [])

    def test_aboard_start_needs_the_first_tick_to_be_complete(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, prog=5)
        b.advance(1000).riding(leg=1)
        b.advance(1000).progress(leg=1, prog=6)
        b.advance(1000).progress(leg=1, prog=100)      # not the first tick
        self.assertEqual(self.find(self.run_stream(b), "aboard-start-leg-complete"), [])
        b2 = StreamBuilder().start().advance(1000).progress(leg=1, prog=5)
        b2.advance(1000).riding(leg=1)
        b2.advance(1000).progress(leg=1, prog=100)
        hits = self.find(self.run_stream(b2), "aboard-start-leg-complete")
        self.assertEqual(len(hits), 1)

    def test_a_rider_confirmed_drop_keeps_the_rider_wording(self):
        b = StreamBuilder().start().advance(1000).progress(leg=1, prog=5)
        b.action("GO_MODE_CONTROL_TAP", {"control": "onboard-preview-confirm"})
        b.advance(100).confirm_vehicle().riding()
        b.advance(91000).clear_riding()
        f = self.find(self.run_stream(b), "riding-fact-dropped")[0]
        self.assertFalse(f["context"]["automaticConfirm"])
        self.assertFalse(f["context"]["probableFalseBoarding"])
        self.assertIn("rider confirmed", f["summary"])

    def test_updater_lines_collapse_to_one_info_finding(self):
        b = StreamBuilder().start().advance(1000).progress()
        for i, m in enumerate(("CapgoUpdater : Error getting latest version",
                               "CapgoUpdater : getLatest failed with error: response_error",
                               "CapgoUpdater : Error sending stats batch",
                               "CapgoUpdater : Error getting latest version")):
            b.advance(1000).console("error", [m])
        b.advance(1000).console("error", ["something else broke"])
        watch = self.run_stream(b)
        upd = self.find(watch, "updater-checks-failed")
        self.assertEqual(len(upd), 1)
        self.assertEqual(upd[0]["context"]["count"], 4)
        self.assertEqual(upd[0]["severity"], "info")
        errs = [f["summary"] for f in self.find(watch, "console-error")]
        self.assertEqual(len(errs), 1, errs)
        self.assertIn("something else", errs[0])


REAL_LOG_1222 = real_log("debug-2026-12-22.jsonl")


class TestCoarseFixActedOn(RuleTestCase):
    """80.1b: a leg change or a `deviated` flip made on a fix over 300 m."""

    def coarse(self, b, accuracy):
        return b.position(accuracy=accuracy)

    def test_deviated_on_a_coarse_fix_warns(self):
        b = StreamBuilder().start().advance(1000).progress(status="on_track")
        b.advance(1000)
        self.coarse(b, 1129.0)
        b.advance(10).progress(status="deviated")
        f = self.find(self.run_stream(b), "coarse-fix-acted-on")
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0]["severity"], "warn")
        self.assertEqual(f[0]["context"]["accuracyM"], 1129.0)
        self.assertIn("deviated", f[0]["summary"])

    def test_transition_leg_on_a_coarse_fix_warns(self):
        b = StreamBuilder().start().advance(1000).progress()
        b.advance(1000)
        self.coarse(b, 1414)
        b.advance(7).transition_leg(2)
        f = self.find(self.run_stream(b), "coarse-fix-acted-on")
        self.assertEqual(len(f), 1)
        self.assertIn("TRANSITION_LEG -> leg 2", f[0]["summary"])
        self.assertEqual(f[0]["context"]["legIndex"], 2)

    def test_a_good_fix_does_not_warn(self):
        b = StreamBuilder().start().advance(1000).progress()
        b.advance(1000)
        self.coarse(b, 300)           # at the threshold is not over it
        b.advance(10).progress(status="deviated")
        b.advance(1000).position(accuracy=12.0)
        b.advance(10).transition_leg(2)
        self.assertEqual(self.find(self.run_stream(b), "coarse-fix-acted-on"), [])

    def test_a_stale_coarse_fix_is_not_the_trigger(self):
        b = StreamBuilder().start().advance(1000).progress()
        b.advance(1000)
        self.coarse(b, 900)
        b.advance(20000).transition_leg(2)
        self.assertEqual(self.find(self.run_stream(b), "coarse-fix-acted-on"), [])

    def test_staying_deviated_does_not_refire(self):
        b = StreamBuilder().start().advance(1000).progress(status="deviated")
        b.advance(1000)
        self.coarse(b, 900)
        b.advance(10).progress(status="deviated")
        self.assertEqual(self.find(self.run_stream(b), "coarse-fix-acted-on"), [])

    def test_held_coarse_events_become_one_info_line(self):
        b = StreamBuilder().start().advance(1000).progress()
        for acc, n in ((1129, 1), (1414, 2), (800, 3)):
            b.advance(5000)._envelope(kind="session", event="position-held-coarse",
                                      accuracy=acc, source="native#3", count=n)
        f = self.find(self.run_stream(b), "position-held-coarse")
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0]["severity"], "info")
        self.assertEqual(f[0]["context"]["events"], 3)
        self.assertEqual(f[0]["context"]["worstM"], 1414.0)
        self.assertEqual(f[0]["context"]["heldTotal"], 3)

    @unittest.skipUnless(os.path.exists(REAL_LOG_1222),
                         "%s not present" % REAL_LOG_1222)
    def test_the_1222_ride_fires_at_1212_41_and_1215_15(self):
        """2026-12-22 `mxyzc53q-w0czax`: deviated on a 1129 m fix, then
        TRANSITION_LEG on a 1414 m fix, both on the old (unheld) telemetry."""
        watch, tmp = replay_session(REAL_LOG_1222, "mxyzc53q-w0czax")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        watch.finalize_replay()
        fires = [(f["time"], f["context"]["accuracyM"], f["context"]["action"])
                 for f in watch.all_findings
                 if f["rule"] == "coarse-fix-acted-on"]
        self.assertEqual(
            fires,
            [("12:12:41", 1128.8, "status -> deviated"),
             ("12:15:15", 1414.0, "TRANSITION_LEG -> leg 1")])


if REAL_LOGS_MISSING:
    # 75.27: a skip is not a pass. Fourteen real-incident tests read "OK
    # (skipped=14)" for weeks while the 07-29 page they guard was removed.
    sys.stderr.write(
        "test_ride_watch: %d real day file(s) found neither as .jsonl nor as"
        " .jsonl.gz in %s; their tests SKIP, they do not pass: %s\n"
        % (len(set(REAL_LOGS_MISSING)), os.pathsep.join(REAL_LOG_DIRS),
           ", ".join(sorted(set(REAL_LOGS_MISSING)))))


if __name__ == "__main__":
    unittest.main(verbosity=2)
