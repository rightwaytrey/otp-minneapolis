# ride-watch

A daemon that watches the transit-navigation app's live telemetry while the
rider is actually on a trip, flags anomalies as they happen, pages the rider
about the ones they can act on, and — since 2026-07-31 — runs **one Claude
conversation per ride** that follows the trip, talks to the rider in their
phone app, and writes the post-mortem itself.

The problem it solves: the app streams a lot of telemetry, and the
interesting failures (the stop counter collapsing, the itinerary being
swapped out from under a rider who is already aboard) are buried in ~1 Hz
noise and only noticed hours later, if at all. ride-watch reads the stream
continuously so that a bad ride is understood the same evening.

## How it works

The app batches JSONL telemetry to the Flask sidecar
(`/api/debug-log` in `transitnav/preferences_api.py`), which appends it to
`~/otp-debug-logs/debug-<UTC-date>.jsonl`. ride-watch tails that file.

Each line is a redux action (`{type, payload, t, session, recv}`), a console
line (`{kind:"console", level, args}`), a session marker
(`{kind:"session", event}`), or — since otprr `26e0afec` — a **boot crash
beacon** (`{kind:"boot-error"|"boot-rejection", message, stack, bundle, …}`),
which is the only record here that arrives by `sendBeacon` and so survives the
force-quit that follows a white screen.

Note the shape trap: `_process` derives its `typ` from `type`, falling back to
`event` **only for non-session records**. A session marker and a crash beacon
therefore have no `typ` at all, and every rule keyed on one is blind to them.
That is exactly how the crash beacons, the `bundle_health` verdict and the
`bundle` event all reached the daemon and were dropped.

**State machine**, per session:

- `idle` → `active` on `START_GO_MODE` (the itinerary is captured then)
- `active` → `ended` on `STOP_GO_MODE`, after 15 minutes of silence, or five
  minutes after **arrival** (`SET_ARRIVED`, or `status: "completed"` on
  `UPDATE_PROGRESS`, whichever the daemon sees first). The arrival end is not
  a nicety: on 2026-08-31 the app went on emitting ~1 Hz telemetry for 1h44m
  after the rider got off, so every silence-based end was unreachable and the
  ride was still "active" — with no report request — two hours later. Arrival
  is un-latched again by boarding a vehicle, advancing to a later leg, or an
  itinerary swap, all things a finished trip does not do.
- A *second* `START_GO_MODE` during an active trip is an **itinerary swap**,
  not a new trip. This distinction is what makes the `aboard-swap` rule
  possible.
- If the daemon starts mid-ride it scans the last 5 minutes of the file and
  **adopts** an in-progress trip rather than missing it — unless the app says
  the trip is already `completed` (a finished ride is not a ride to watch;
  8/31's two phantom rides were both adopted off post-arrival ticks), or the
  daemon closed that session at arrival already (only a fresh `START_GO_MODE`
  re-opens it).
- **Nothing opens a trip off a record already more than 15 minutes behind
  the stream** (75.23) — not an adoption, not a `START_GO_MODE` — because the
  silence timeout would close that trip on the same record. A backlog the
  phone delivers late opens its ride once its records come within the
  timeout, from the backlog's own `START_GO_MODE` when it has one; until
  then it opened one phantom ride, console and report request per minute of
  backlog. And a ride opened from its own start and closed by the timeout is
  not re-opened by its own late records: like an arrival, only a new
  `START_GO_MODE` re-opens the session.
- A new session id that is plainly the **same ride re-mounted** — same
  device, no `START_GO_MODE` of its own, within 2 minutes, same leg at the
  same point in it — is adopted as an alias of the running trip rather than
  as a second ride, and recorded as a `session-churn` finding so the split
  stays visible. `trip.session` never moves, so one ride keeps one findings
  ledger, one digest and one report.

**Rules.** Each produces a finding
`{tsMs, session, rule, severity, summary, context}` at `info`, `warn`, or
`page` severity:

| rule | fires when | severity |
| --- | --- | --- |
| `stop-count-collapse` | `stopsRemaining` drops to 1 below 60% of a transit leg **and more than 100 m from the stop the count says was just passed** (the percentage alone when the leg carries no stop coordinates). The first count after the rider's own onboard pick (`CLEAR_ONBOARD` → `START_GO_MODE`) of a one-stop leg they are on is a new baseline; the app's own re-plan never is (22.3) | page |
| `stop-count-increase` | `stopsRemaining` rises with no itinerary swap | warn |
| `aboard-swap` | itinerary replaced while `SET_RIDING` is held, no rider action nearby, and the new plan neither keeps the same routes arriving at the same time **nor lands the rider on the trip they are riding** | page |
| `riding-flip` | `SET_RIDING` tripId changes on the same transit leg | page |
| `missed-bus-while-riding` | `MISSED_BUS` notification while riding is held | page |
| `missed-bus-still-coming` | `MISSED_BUS` while the bus is still on its way: the trip's own vehicle record (fresh by the app's `VEHICLE_RECORD_STALE_SEC`, 120 s on the record's clock) still has the boarding stop as `nextStopId`, **or** the id's board epoch is a time the same ride showed with `boardSource 'trip'` | page on the vehicle arm, once a ride (warn otherwise) |
| `board-arrival-vehicle-far` | `BOARD_BUS_ARRIVING` ("Bus here") while that trip's vehicle is more than 400 m + 15 m/s × the record's age from the boarding stop | warn, once per trip and stop |
| `board-arrival-bus-not-here` | `BOARD_BUS_ARRIVING` ("Bus here") while the same leg's live board (`SET_LIVE_LEG_TIMES`, `boardRealtime`, not `boardIsFloor`, on this trip, ≤ 90 s old) is more than 2 min after the push — a bus laying over, not arriving (54.3) | warn, once per trip and stop |
| `replan-refused-with-live-slack` | `AUTO_REPLAN refusedBecause 'access-misses-board'` while the candidate's access end (its `ONBOARD_CANDIDATE_SNAPSHOT`, `request.reason quiet-replan-*`, ≤ 5 s before) is more than 15 s before the held **live** board time (`SET_LIVE_LEG_TIMES`, `boardRealtime` and not `boardIsFloor`, ≤ 90 s old) — the gate measured the plan's `startTime` instead (29.1) | warn, once per trip |
| `at-stop-when-bus-left` | the held plan's boarding trip's vehicle stops reading `STOPPED_AT` the boarding stop while the rider is not riding it and is within 30 m of the stop (fix ≤ 30 s old) or `waitingAtBoardingStop` (tick ≤ 30 s old), and no `SET_RIDING` follows within 60 s. Stamped at the poll that showed the departure; a ride that ends inside the 60 s drops it | warn, once per trip and stop |
| `notification-repeat` | the same alert (id stem + title) twice in 5 minutes — and the same message too, where the stem's titles differ only in their numbers | page |
| `deviated-streak` | `status='deviated'` continuously >90s | warn (page on a transit leg) |
| `gps-gap` | no `UPDATE_POSITION` for >60s mid-trip, measured from the newest fix TIMESTAMP the stream holds — never from when the daemon last looked (19.2) | warn |
| `position-teleport` | consecutive fixes >150m apart within 2s with **both** accuracies <30m, twice in a rolling minute. A replayed or simulated fix (`source: 'replay'` / `'sim'`) is timed by its own `timestamp`, the ride's clock, not the replay's wall time (75.26b) | warn (page at 5 in a minute) |
| `progress-without-motion` | leg progress gains >5 points in the time the rider covers 15m (the anchor's percentage is re-based on an itinerary swap, which changes the denominator and not the rider). Never on a tick the app labels `deviated` or on a leg shorter than 50 m — those are suppressed, not skipped: they still re-anchor and spend the cooldown (26.8) | warn |
| `reroute-storm` | more than 3 automatic re-plans in 5 minutes: **`autoApply: true`** `START_REROUTE`, plus every `AUTO_REPLAN` that has no `START_REROUTE` behind it (the quiet re-plan dispatches none) | warn |
| `replan-not-converging` | 4 re-plans with no 50m gain on `distanceToDestination`, and the app never said so | page |
| `destination-unreachable` | the app raised `DESTINATION_UNREACHABLE` itself | info |
| `unreachable-but-routable` | ...and a `REROUTE_SNAPSHOT` in the last 3 min ends within 100m of the destination it gave up on | page |
| `early-leg-transition` | `TRANSITION_LEG` onto a transit leg with no riding fact and the previous leg below 90% | warn |
| `console-error` | a `console.error` line (deduped by message, minus `CONSOLE_ERROR_IGNORE`) | info |
| `wake-lock-denied` | the screen wake lock was refused during a trip (one finding per launch/resume, with the count) | warn |
| `distance-spike` | `distanceFromRoute` >2000m one tick after <200m | warn |
| `session-churn` | the app re-mounted mid-ride and minted a new session id | warn |
| `arrived-never-ended` | `SET_ARRIVED` latched and no `STOP_GO_MODE` 4m30s later — the client's own 3-minute auto-end plus slack | warn, once an arrival |
| `arrived-far-from-destination` | arrival latched while the same tick's `distanceToDestination` is past the client's own 75 m `ARRIVAL_RADIUS_M` (not on a round trip's outbound pause) | warn, once an arrival |
| `riding-fact-dropped` | a bare `CLEAR_RIDING` after a `CONFIRM_VEHICLE`, with no `TRANSITION_LEG` or `STOP_GO_MODE` to explain it. Worded **"probable false boarding"** when the confirm was the app's own (no `GO_MODE_CONTROL_TAP` / `SET_ONBOARD_CONFIRMING` in the previous 60 s) and the fact rested on a one-frame match or the phone was off the leg (`deviated` / >150 m); otherwise says whose confirm it was (77.5) | warn, once a ride |
| `aboard-start-leg-complete` | the first `UPDATE_PROGRESS` after a `SET_RIDING` (or a trip opened aboard) reads the boarded leg >= 95 % (77.1/77.5b; 12-09 18:13:56Z) | warn, once a ride |
| `leg-skipped` | `TRANSITION_LEG` more than one leg past the riding fact's leg while a live match (<10 s old) still names the ridden vehicle (12-09 18:35:39Z) | warn, once per from/to |
| `boarded-on-one-frame` | `SET_RIDING` whose vehicle match has `consecutiveFrames` 1 and a frame >60 s old or a vehicle >200 m away, with no rider onboard tap in the previous 60 s (12-09 18:35:42Z) | warn, once per vehicle |
| `updater-checks-failed` | the self-updater's "Error getting latest version" / "getLatest failed with error: response_error" / "Error sending stats batch" console errors, **counted** (not `console-error`) and filed once at ride end with count + first/last time (79.2a) | info, once a ride |
| `resumed-trip` | a ride that began with no `START_GO_MODE` **anywhere in the stream**, so it has no replay fixture | warn (info when it is the daemon that restarted) |
| `missed-start` | the ride's `START_GO_MODE` was in the stream and the follower never delivered it — or delivered it more than 15 min late (75.23, "the phone delivered this ride … late") — so the trip is opened from it rather than adopted | warn |
| `vehicle-match-never` | a transit leg polled >=30 times and the live matcher never named a vehicle | warn |
| `bike-egress-missing` | a bike+transit search whose transit results all end on foot | warn |
| `panel-torn-down` | a settings/detail screen unmounted by the rider's own query change (one finding per episode, with the count) | warn |
| `access-leg-transit-speed` | `riderSpeedMps` >= 12 for >= 20 s on a WALK/BICYCLE leg with no riding fact | warn |
| `boarding-prompt-empty` | "I'm on the bus" with no vehicle search behind it while the route feed held a vehicle in range | info |
| `onboard-anchor-behind-rider` | the alight candidates are anchored >2 km from the rider's last fix **and a later candidate in the list is nearer** | warn |
| `same-route-transfer` | two consecutive transit legs, same `routeId`, different `tripId` | warn |
| `session-restart-while-aboard` | `resumed-session` / `RESUME_GO_MODE` inside a live trip while the riding fact is held | page (warn from the second in a ride) |
| `note-unverifiable` | a rider note **that claims a control did or did not respond** with no rider-gesture record in the previous minute, or one that arrived while a request was hanging on its way to a timeout | warn, once a ride |
| `boot-crash` | the app threw before it could run (`boot-error` / `boot-rejection`) | page |
| `bundle-health` | the 5s health gate withheld its verdict, so the bundle rolls back | page (info when confirmed) |

`boot-crash` and `bundle-health` are about the **phone**, not a ride — see
*Boot crashes* below. Those two and `panel-torn-down` are the findings that can
fire with **no trip open**; everything else in the table needs a live ride.

**`wake-lock-denied` is a warn on purpose, and it is a rule of its own on
purpose.** The client logs the refusal at `console.warn`
(otprr `use-active-trip-guards.ts`), and `_rule_console` reads
`level == "error"` only — which is why 2026-08-31 and 2026-09-04 both reached
their reports with the screen sleeping under the rider and nothing said. It is
not fixed by widening `console-error` to warns: the stream carries warns by the
hundred, and one finding per distinct warn string would drown a ride's budget
the way the map-sprite burst did (see `CONSOLE_ERROR_IGNORE`). It does not page
because it fires on **every** launch inside WKWebView, so it would spend both
of a ride's interrupts before the bus arrived, and because the rider cannot do
anything about it in the next minute. The requester retries on a bounded ladder
(4 tries, 5 s apart, re-armed per return to visibility), so the warns arrive in
bursts; a burst is collapsed into one finding once it has been quiet for
`WAKE_LOCK_BURST_QUIET_MS` (**30s**) or the ride ends, and the finding carries
the count. The real fix is native — a keep-awake plugin in the Capacitor shell
— and this rule is what tells a report whether it worked.

**`panel-torn-down` is the first rule here that reads the router.** On
2026-09-04 the settings tab shipped that morning could not be dragged: every
slider notch dispatched `setRoutingPreferences` with no options, the replan
pushed the router, and the `/settings` route unmounted under the rider's thumb
(otprr `settings-screen.tsx` -> `routing-profiles.ts:64` -> `form.js:81` ->
`api.js:106`). It happened three times in eight minutes and the ride's report
carried five records, **all five rider notes** — the rule engine had no way to
see a screen closing. The signal turns out to be entirely in the ordering: a
`SET_QUERY_PARAM` carrying a key the *rider* moves (`routingPreferences`,
`from`, `to`, `time`), then a `@@router/LOCATION_CHANGE` off a panel route
within `PANEL_TEARDOWN_WINDOW_MS` (**500 ms**; the real gaps were 8, 11 and
26 ms). The rider deliberately backing out of `/settings` produces an identical
record — same pathname, and the record's `action` field reads `"POP"` for every
navigation this app makes, so it carries no information — and is told apart
solely by there being no query change in the half-second before it. The panel
set is `webapp-routes.js`'s entries that name their own component, minus the
two `RedirectWithQuery` routes and the Auth0 callback, where leaving *is* the
function; the map screen's own routes (`/`, `/route`, `/schedule`, `/nearby`,
`/trip/:id`) are excluded, or every search run from the stop viewer would fire
it. It is a `warn` and never a page — the rider is looking straight at the
screen that vanished — and one episode is one finding, collapsed after
`PANEL_TEARDOWN_QUIET_MS` (**10 min**) of quiet or at the end of the ride, with
the count in the text. The state is keyed by **session, not trip**: two of the
three real teardowns happened before `START_GO_MODE`, so a trip-scoped rule
would have seen one of three.

Two of those were written on 2026-07-31, after a ride where **every single
finding was a rider note** — the engine had nothing to say while the app
buzzed a stationary rider 14 times with the same turn alert, and the rider
typed the complaint out by hand on a bike.

- **`notification-repeat`** keys on the notification id **minus its
  `Date.now()` suffix**, plus the title — `ROUTE_DEVIATION_deviation`,
  `UPCOMING_TURN_<legStart>_<cue>_<stage>`. It was keyed on `(title, message)`
  until 2026-08-31, which is byte-exact and so was beaten by the one thing
  every repeated alert does: drift. 8/28's five "Off Route" pushes said 121m,
  121m, 124m, 120m, 124m and were counted as four separate alerts, none of
  which ever reached the threshold — the rule written for exactly this class
  of bug saw neither of the two deviation storms it was next asked about.
  The threshold is **two** in the window for the same reason: on 8/28 the only
  pair inside any five-minute window was 17:12:57 / 17:14:45, so at three the
  rule would have fired at 17:39:28, five seconds before the rider gave up and
  stopped Go Mode. It fires **once per alert per ride**: the finding says
  "ignore the buzzing", and saying it twice would spend the rider's other
  interrupt on something they have already been told to ignore. On the 7/31
  log it fires at **11:53:07**, the 2nd of 14 buzzes.
  Since 2026-09-22 (backlog 24.5) there is one gate on top: **a title that
  counts down is a reading, not a name.** Four `DEPARTURE_CHANGED` pushes for
  the 465 on 2026-09-21 shared one id stem and carried the live wait *in the
  title* — "465 · 5 min", "465 · 6 min", "465 · 5 min", "465 · 5 min" — with
  four different messages ("3 min later · 4 min slack" … "10 min later"). The
  1st and 3rd collided on 5 by coincidence and the rule paged *"same
  notification 2x in 5 min: 465 · 5 min"*, spending that ride's one page. So
  when a stem has used two or more titles of the same **shape** this ride
  (identical once the digits are removed), the messages of the pushes actually
  counted must match too. Titles that differ in their *words* are the app
  saying a new thing, not re-displaying a counter — 8/27's
  `CONNECTION_WARNING_…` stem escalates "Tight connection" to "Connection at
  risk", and 8/31 17:19:17 / 17:21:17's two "Connection at risk" pushes are a
  real repeat that still fires. 24.5 as filed asked for the id stem **plus the
  message** instead of the title; measured over the 28 day files on disk that
  takes the rule from 16 firings to 8 and loses six real storms — it is the
  2026-08-31 regression above, re-entered from the other side. The gate as
  built costs one firing, 09-21's, and keeps the other fifteen including that
  evening's true positive (two identical "Missed bus" pushes 21 s apart,
  17:06:06).
- **`replan-not-converging`** is the half `reroute-storm` cannot do.
  `reroute-storm` counts reroute *events* and never looks at whether they are
  working, so it cannot tell "re-planning and converging" from "re-planning in
  circles". This one folds `UPDATE_PROGRESS.distanceToDestination` in and
  counts re-plans since that distance last improved by 50m. On 2026-08-28 the
  destination sat inside the State Fairgrounds, where the street graph stops at
  the fence: 32 minutes of re-planning into the venue interior, never inside
  427m, and the rider was told nothing.
  The thresholds **mirror the client's own guard**
  (`lib/util/go-mode/destination-progress.ts` in otprr — `DESTINATION_GAIN_MIN_M`
  50, `DESTINATION_STALL_REPLANS` 3) deliberately, plus one: the client retires
  the access mode on re-plan 3 and raises `DESTINATION_UNREACHABLE` on re-plan
  4, so firing at 3 would page about a defect the app was in the middle of
  reporting itself. And if that notification *does* reach the stream, the
  daemon records it as `destination-unreachable` (info) and stays quiet — the
  rider already has a high-priority push about it. **This rule is the second
  line: it exists for the ride where the app's own guard failed or never ran.**
  Caveat worth knowing, and now measured: the daemon can only see re-plans that
  were *applied* (an itinerary swap or a `START_REROUTE`), not the client's
  attempts, so **`replansSinceGain` is a lower bound**. On 2026-09-09 at
  09:41:35 the daemon recorded `replansSinceGain: 0` where the client had 3,
  while matching the client's threshold to the metre (`dest_best_m` =
  1670.2396900513465). Both of the signals proposed for closing that gap were
  measured against ride 2 (09:05:18–09:46:38) and **neither exists**:

  * **`ROUTING_REQUEST` carrying the Go Mode plan signature** — there are
    **zero** `ROUTING_REQUEST` records in the whole ride. The quiet access
    re-plan runs through `fetchOnboardCandidatePlan` (otprr
    `actions/apiV2.js:1525`), which is isolated *by design*: no shared
    `currentQuery`, no URL change, no `state.otp.searches`, and so no action
    at all. A re-plan that produces a swap dispatches `beginGoMode` and is
    already counted; one that is rejected (`autoReplanRejected`) or finds
    nothing returns silently.
  * **a `console.info` the daemon could read** — `debug-log.js:512` wraps
    `error` and `warn` only. `console.log` / `console.info` never leave the
    phone.

  So the quiet re-plans are genuinely unobservable in today's stream, and
  **the honest fix is client-side** (an action, or a `console.warn`, from the
  quiet path — otprr). What the daemon does instead is record the cheapest
  thing it *can* see beside the lower bound: **`snapshotsSinceGain`**, the
  number of ~90s `REROUTE_SNAPSHOT` captures since the destination distance
  last improved. It is evidence, not a trigger — it does not move the firing
  threshold and never will, because `REROUTE_SNAPSHOT` is **not** a re-plan:
  it is a periodic recording-only alternatives capture on a fixed cadence
  (`REROUTE_SNAPSHOT_INTERVAL_MS`, 90s; measured 80–101s across 53 captures on
  2026-09-09), and counting it as one would page every rider who ever waited
  fifteen minutes for a bus. What the captures *are* good for is
  `unreachable-but-routable`, below.
- **`progress-without-motion`** asks a physical question: did the progress bar
  gain more than 5 points in the time it took the rider to cover 15m? The
  anchor resets when they genuinely travel, so the window is *adaptive* — it is
  minutes wide for a standing rider (map-matching noise sold as travel) and a
  couple of seconds for a moving one. Both ends are real: on the 7/29 Orange
  Line ride it caught the bar jumping 35% → 71% **in one second** while the bus
  covered 6.7m, twice, which nothing else in the engine noticed.
  Since 2026-09-09 the finding reports the **frozen span**, not the release
  tick. "leg progress 0% → 8% while the fix moved 3m" was true of that one
  second and useless; the episode was **09:34:27 → 09:35:11, 45 ticks pinned
  at 0%, 74m of GPS travel**, and then one tick. `context.frozenSpan` carries
  `{fromMs, toMs, atPct, meters, seconds, ticks}` — the interval over which
  `currentLegProgress` did not change *at all* (exact equality: a frozen
  projection repeats the float bit for bit — 09-09 had `distanceFromRoute`
  pinned at `31.24200447554046` for fourteen ticks — while ordinary motion
  never does), and the GPS path length the rider covered inside it. A span of
  one tick is not a span and is not reported.
  Since 2026-09-22 (26.8) a percentage that does not measure travel is never
  the one that fires: a tick the app labels **`deviated`** (the projection of
  a rider who is not on the route onto whichever segment is nearest — 09-22
  08:16:52, 394 m off a parallel bike path, `nearestPoint` flipped ~300 m
  along it between two ticks) or a leg **shorter than 50 m** (08:39:26 and
  08:44:50, a 6.38 m bike leg). Such ticks are *suppressed*, not skipped:
  they still move the anchor and spend the cooldown, because a deviated
  stretch is exactly where 12.17's freeze lives (09-22 09:27:43, pinned at
  5.635 % through 19 deviated ticks and released on an on_track one), and
  because a replay of this change must only take findings away. Over the 29
  day files: 31 firings → 15, none added.

- **`missed-bus-still-coming`** and **`board-arrival-vehicle-far`** (26.7)
  read the one record the daemon used to throw away: each vehicle's
  `nextStopId` and its AVL clock (`seconds`), kept per trip across polls
  (`trip_vehicles`) because the poll just before a call often does not carry
  the trip at all (09-22 08:38:54). Every poll is also noted, empty ones
  included (`route_polls`), so 25.4's blackouts are visible now.
  `missed-bus-still-coming` fires when the trip's fresh record still has the
  boarding stop next, or when the id's board epoch is a time the same ride
  showed with `boardSource 'trip'` (`SET_LIVE_LEG_TIMES`, 26.1); it pages
  only on the vehicle arm, once a ride. Over the 29 day files it fires on
  exactly 09-21 17:05:45 / 17:06:06 (25.1) and 09-22 08:38:55 / 08:39:27, and
  stays quiet on 09-04 11:22:41, where the 537's record had moved on to the
  next stop — a real miss. `board-arrival-vehicle-far` separates cleanly:
  every honest "Bus here" on disk had the bus 12–290 m out, every one it
  fires on 2.5–6.0 km (ten, across seven days — 26.3's app defect).

- **`replan-refused-with-live-slack`** and **`at-stop-when-bus-left`** (29.2)
  are the two things 2026-09-23's ride 1 (`muek9u3n-n8e67r`) cost the rider
  and the daemon said nothing about. At **15:49:33** a quiet re-plan whose
  bike leg ended 15:54:00 was refused as missing a bus planned for 15:53:42
  while the card showed it live at 15:57:22 — 3m22s to spare; 15:50:08 did
  it again (3m49s) and is not filed a second time. The candidate is only
  in the stream as the `ONBOARD_CANDIDATE_SNAPSHOT` the same thunk records
  1 ms earlier, and only with trip recording on; a verdict without one is
  logged, not judged. It should go quiet once 29.1 moves the gate onto the
  live time. At **15:55:23** the poll showed vehicle 8223 on the rider's
  trip go from `STOPPED_AT` I-35W & 98th St to `IN_TRANSIT_TO` Knox (AVL
  15:54:34) with the rider 44 m out and `waitingAtBoardingStop`; no
  `SET_RIDING` followed. It needs the feed's `stopStatus`, which the
  `trip_vehicles` record now keeps beside 26.7's `nextStopId`. Over every
  day file 08-xx/09-xx (30) the two fire on exactly those two moments; on
  every other day, and on ride 2, nothing. Every other departure of a
  planned trip from its planned boarding stop that the feed showed between
  09-15 and 09-24 (16 of them) came with `SET_RIDING` already held, so the
  rule never armed on a real boarding and its 60 s grace is untested on one.

- **`early-leg-transition`** (2026-09-09, backlog 13.4) watches the one thing
  no rule here watched: the app advancing to the next leg. On 09-09 at
  **08:24:55** it stepped onto leg 1 — METRO Orange Line — with the bike leg
  it was leaving at **71.88%** and `riderSpeedMps` 5.9: the rider was still
  riding to the station, and `SET_RIDING` did not arrive for another **2m36s**.
  From that moment the trip sheet, the banner and the stop count all described
  a bus nobody was on, and the defect reached the backlog only because the
  rider typed it in 97 seconds later.
  The threshold is on the leg being **left**, not on `SET_RIDING` being
  absent, and ride 2 of the same morning is why: at 09:14:39 leg 0 read 100%,
  the transition was correct, and `SET_RIDING` landed 2s afterwards — a rule
  keyed on "riding is unset" alone fires on both. `_leg_is_transit()` reads
  the itinerary and admits when it cannot tell, deliberately *not* falling
  back on `stopsRemaining` or the riding fact the way `current_leg_transit()`
  does: those are the facts under suspicion.
  **warn, not page**, though it is page-worthy in principle. The rider is
  looking at the screen it is about — they are on a bike approaching a station
  — and a ride has two interrupts to spend on things they *cannot* already
  see. One finding per leg.

- **`unreachable-but-routable`** (2026-09-09, backlog 13.8) is the audit of
  the app's own give-up. At **09:41:35** the client raised
  `DESTINATION_UNREACHABLE` — *"Still 1670m from 2345 Old Shakopee Road West
  and re-planning isn't closing the gap"* — while **all 27** `REROUTE_SNAPSHOT`
  captures of that ride, the two inside the previous three minutes included,
  came back with itineraries ending at (44.81655, −93.30986): **0.5m** from
  the requested `toPlace`. The graph could reach it the whole time; what had
  stalled was the rider's approach, not the routing. This is the exact inverse
  of the 8/28 Fairgrounds ride the client's guard was built for, where the
  snapshots genuinely stopped at the fence — and the snapshots are the whole
  discriminator, which is why the daemon now reads them at all. A **page**:
  "ask for the route again" is an instruction the rider can act on in the next
  minute, and the notification in front of them says the opposite. Three
  minutes is "the last two captures" at the 90s cadence and never something
  from the other end of the ride.

- **The 2026-09-13 four** (backlog 15.7) come from one hour in which the rider
  was aboard a Green Line train the app never noticed. Go Mode started while
  they were already moving at 13.7 m/s on what the itinerary called leg 0, a
  bike leg to the station behind them; the trip sheet's "I'm on the bus" button
  rendered `vehicleMatch.nearbyVehicles`, which only the transit-leg matcher
  writes, so it said "No buses detected nearby" while the feed it was polling
  every 20 s held the train; and the three onboard flows that followed anchored
  the alight list at the far end of the line and installed **Green Line to
  Green Line** as a transfer. The daemon's entire machine record of that ride
  was one rider note. All four are **warn or info and none is in `PAGE_RANK`**:
  the rider is looking at the screen each of them is about, and a ride has two
  interrupts to spend on what they cannot see. What they are for is the ledger
  and the wrap-up.

  * **`access-leg-transit-speed`** — 12 m/s is 27 mph: above any bicycle, above
    the 5.9 m/s `early-leg-transition` measured on a rider sprinting for a
    station, below a freeway. 20 s because the daemon has seen a single fix at
    1414 m accuracy. On 09-13 the run is unbroken from **11:35:50.051**
    (13.69 m/s) and the finding lands at **11:36:11.049** — 21.0 s in, peak
    21.05 m/s, and a full minute before the rider typed the same thing by hand.
    The streak deliberately survives an itinerary swap: that ride re-planned
    the same bike leg three times (11:35:52, 11:36:18, 11:36:44) inside the run.
  * **`boarding-prompt-empty`** — the daemon cannot see the screen, so it reads
    the two halves it can: no `UPDATE_NEARBY_VEHICLES` in the 30 s before the
    prompt (the matcher never ran) while the last
    `REALTIME_VEHICLE_POSITIONS_RESPONSE` for a route in the itinerary held a
    vehicle inside **the radius the matcher itself would have used** — the
    client's `speedAdjustedRadius`, 200 m plus 45 s of travel at the rider's
    speed, capped at 2500 m (`vehicle-matching.ts:133-139`), rebuilt from the
    same `coords.speed` the client passes it (`actions/go-mode.ts:6102`,
    `:6158-6163`). At **11:36:24.799**: last poll 15.0 s old, rider at 15.22 m/s
    (radius 884.7 m), train 32141 at 634.8 m. Fires. The 11:36:37 prompt is the
    control the threshold is worth having for — the rider had slowed to 4.0 m/s
    (radius 378 m) and the train had pulled 748.5 m ahead, so a search that ran
    would have come back empty and the prompt was telling the truth. `info`,
    once per ride: the rider taps that button repeatedly when it does not work.
  * **`onboard-anchor-behind-rider`** — `STOP_GO_MODE` wipes the client's
    `tracking.lastPosition`, and an onboard flow begun before the next fix
    falls to `findAnchorIndex` index 0 and builds the list from the first stop
    of the line. 09-13: STOP 11:38:36.664, flow 11:38:38.013, optimize
    11:38:38.346 anchored at **Union Depot, 4760 m** east of a fix 3.3 s old,
    with the next fix landing 689 ms too late. The other three flows that hour
    anchored at 380 m, 97 m and 39 m, so 2 km is nowhere near either population.
    The awkward part is that `START_ONBOARD_OPTIMIZE` names its candidates and
    never places them — `stopId`, `stopName`, `busArrivalEpoch`, no coordinates
    — so the rule waits for the per-candidate `ONBOARD_CANDIDATE_SNAPSHOT`
    (`request.from`, joined back on `busArrivalEpoch`), 6.9 s later on the real
    ride. The finding is stamped at **the optimize it is about**, with
    `detectedMs` for the snapshot that resolved it. No snapshot, no finding: the
    stop's position exists nowhere else in the stream and the rule will not
    guess. Every one of those flows ran with no trip open, so it is filed
    through `pending_onboard` on the ride that follows.
  * **`same-route-transfer`** — two consecutive transit legs sharing `routeId`
    with different `tripId` is the rider being told to get off their own
    vehicle and wait for the next one of the same route. It is never a
    transfer. 09-13 installed two: **11:37:59** (Green `1:879781` then
    `1:905008`, 12 min on the platform) and **11:40:00** (`1:879781` then
    `1:902233`, 16 min). The same `tripId` across two legs is excluded — that
    is the app splitting one ride, a different animal — and so is a missing
    `tripId`. One finding per pair, so a quiet re-plan that reinstalls the same
    itinerary does not repeat it.

## The three surfaces

**1. The ride thread — the conversation.** One Claude session per ride, in the
rider's phone app, from trip start to well after trip end. It is the surface
the rider actually talks to; see *The ride thread* below.

**2. Pushover — the interrupt.** Only `page`-severity findings, at most
**2 per ride**, with a **120s minimum gap**. Everything beyond the cap is
logged, not sent. A ride is not one trip object (75.24): a trip that opens on
the same session id within 5 minutes of the previous one ending — a STOP →
START re-pick, 19 s apart on 2026-10-20 — shares that ride's two, unless the
previous one had arrived. A second phone on the same ride keeps its own
budget (an open product call). Message copy follows the rider's rule: only the numbers
they can act on, under 120 characters, no coaching phrases, no exclamation
marks. Credentials come from `~/.config/pushover/credentials`
(`USER_KEY=` / `API_TOKEN=`, one per line).

Pages are **coalesced and ranked** rather than sent first-come-first-served
— see below.

## Which page the rider actually gets

Failures arrive in cascades. On 2026-07-29 the riding tripId flipped at
17:28:45 and the stop counter collapsed to "1 left" at 17:28:53. Under
first-wins paging the rider was told about the trip id — a diagnostic detail
— and the 120s rate limit swallowed the stop count, which is the one that
would have put them off at the wrong stop.

So a page is not sent when it fires. It goes into a small per-trip buffer for
`PAGE_COALESCE_MS` (**15s**); when that window closes, the **highest-ranked**
page in it is sent and the rest are dropped and logged as
`superseded by <rule>`. Ties go to the earlier finding. The window is opened
by the first page and later pages do **not** extend it, so a continuing storm
cannot defer paging indefinitely; subsequent pages simply open the next
window. The 2-per-trip cap and the 120s global rate limit still apply on top.

The three **device** pushes (`boot-crash`, `bundle-health`, `boot-recovery`)
are **not** in this scheme: they usually fire outside a ride, so there is no
trip buffer to enter, nothing concurrent to be ranked against, and no trip
budget to charge. Do not add them to `PAGE_RANK` — see *Boot crashes*. But a
push that sends the instant it fires beats one the buffer is holding, and on
2026-09-15 that cost the rider the better of two lines about one relaunch
(backlog 17.21): the `session-restart-while-aboard` page buffered at 15:47:11
lost its slot to an "App came back" line at 15:47:16, which was itself the
29-minute-late follow-up to the 15:18:11 crash. So the order of a device push
against a held ride page is settled in code rather than in the table —
`boot-crash` and a withheld `bundle-health` keep the instant path (the app
being broken outranks any ride page), while `boot-recovery` ranks **below
every rule below** and gives way to a page mid-window.

`PAGE_RANK`, highest first — the question is "how much does this change what
the rider does in the next minute?", not "how broken is the app" (the
post-ride report covers that):

| rank | rule | why |
| --- | --- | --- |
| 50 | `stop-count-collapse` | the banner is lying about when to get off; acted on immediately |
| 45 | `itinerary-backwards` | every time on the trip sheet is suspect, and they are reading it now |
| 42 | `missed-bus-still-coming` | the app just dropped the bus they are waiting for and re-planned onto a later one; "keep waiting" expires when the bus arrives |
| 40 | `missed-bus-while-riding` | a wrong alert telling a seated rider to move |
| 38 | `replan-not-converging` | the app cannot get them there and has not said so; every minute spent waiting for the next plan is spent |
| 37 | `unreachable-but-routable` | the app just told them to give up and is wrong; "ask again" expires |
| 35 | `notification-repeat` | their phone is buzzing wrongly; "ignore it" is actionable this second |
| 30 | `aboard-swap` | the on-screen route no longer matches their bus |
| 28 | `session-restart-while-aboard` | the screen they were navigating by went away under them |
| 20 | `riding-flip` | board state suspect, but they are on the right vehicle |
| 12 | `position-teleport` | the phone's own position stream is unusable, so every distance and turn on screen is suspect |
| 10 | `deviated-streak` | tracking looks off; nothing to do about it |

Rules absent from `PAGE_RANK` get `PAGE_RANK_DEFAULT` (25, mid-pack) so a new
page rule is neither silently starved nor able to outrank the stop counter
before anyone has decided where it belongs — **add your rule to `PAGE_RANK`
when you add it** (unless it pages outside a ride, like the two below).
Non-page severities never push at all.

## Boot crashes, bundle verdicts, and which bundle a ride ran on

On 2026-09-02 the OTA bundle `2026.0902.3` white-screened the rider's phone
and the sink recorded **nothing at all** for the whole 45-minute incident. The
client fixed its half (otprr `26e0afec`): a beacon armed at `main.js`'s first
import reports the throw immediately, and a 5s health gate reports whether the
bundle was confirmed or is about to be rolled back. This daemon reads both.

- **`boot-crash`** fires on a `boot-error` (a window `error`) or
  `boot-rejection` (an unhandled promise). The page names the message, the
  bundle and the **hash** of the href — the origin is `capacitor://localhost`
  on every boot and carries nothing, while the hash is what `2026.0902.3` was
  actually diagnosed from. The finding keeps the whole record: stack, source,
  line, `sinceBootMs`, and the localStorage inventory (key **names and sizes**
  only — the client never sends values).
- **`bundle-health`** fires on the gate's verdict. Withheld
  (`boot-error` / `not-rendered`) pages; `confirmed` is an `info` line, except
  on a phone paged about within the last hour, which gets a one-line
  **"App came back on `<bundle>`"** to close the incident.
- **"App came back" never costs another push its slot** (17.21). It is the one
  push here designed to be losable — lose it and the next launch's verdict
  says it instead — so it is *collapsed* when a live ride on that phone has
  already paged that the app relaunched under the rider (the same news, said
  better: it names the bus), and *deferred* when any ride is holding a page
  inside its coalescing window. Collapsing marks the incident acknowledged;
  deferring leaves it unacknowledged on purpose, so the next verdict retries.
  Both leave a `push_log` row (`collapsed-into-session-restart` /
  `ride-page-waiting`) so the wrap-up can see the decision.

**Their own page budget.** These pay out of a per-phone budget
(`BOOT_PAGE_INTERVAL_MS`, **30 min**), never out of a ride's two interrupts,
and they share it with each other on purpose: a boot error and the withheld
verdict it produces five seconds later are one incident. The 120s global rate
limit still applies on top. The budget and the bundle map are persisted in
`state.json`, because a phone reports its bundle once per app start and this
daemon is restarted more often than that.

Findings with no trip behind them go to the ledger a ride under that session
id *would* have used (`<date>-<session>.findings.jsonl`), so a crash that
preceded a ride is already in the file that ride's report reads, and they are
listed under **`## App boot health`** at the top of `current-ride.md`.

**Which bundle a ride ran on.** The `bundle` session event
(`{kind:"session", event:"bundle", version, native}`) has been in the stream
since the OTA lane shipped and was ignored for the same `typ` reason. It is
now recorded per phone, stamped onto each ride as it opens, carried in
`_trip_state_lines` (so it appears on `current-ride.md` and in the thread
digest) and in the report request as `bundle` / `bundleNative` — the store
version no longer implies the build, so a report that omits it cannot say
which build a defect belongs to. It deliberately does **not** feed
`device_sessions`: that map is what tells `resumed-trip` an app re-mount from
a daemon restart, and a marker that lands on every app start would relabel
every first adopted ride.

A buffered page is flushed by the main loop's 5s tick, so it goes out even if
the log falls silent right after the finding, and immediately on trip end, so
a ride that stops three seconds into a window still pages. Findings are
persisted to the JSONL only once their paging verdict is known, so each
record carries a final `paged` (and `supersededBy` when it lost).

Tuning: raise `PAGE_COALESCE_MS` to catch slower cascades at the cost of
telling the rider later; lower it toward 0 to restore first-wins behaviour.
Reorder `PAGE_RANK` to change which finding wins a window. Replay a real ride
before and after — the 7/29 log is the reference case, and it must page
`stop-count-collapse`.

**3. The ride console — passive status.** `https://tre.hopto.org:9966/ride`,
where the rider sees what the daemon sees and can drop a note into the stream
with one thumb. It no longer answers; see *Rider notes* below.

Two files back all of this:

- `~/otp-debug-logs/ride-watch/current-ride.md` — the live view, rewritten on
  any state change (2s debounce) so *any* Claude session can read what is
  happening right now: trip summary, current leg, progress, status, whether the
  rider is aboard, how stale the last GPS fix is, the ride thread's health, and
  findings newest-first. When no trip is running it names the last one and
  whether it was a clean ride.
- `~/otp-debug-logs/ride-watch/<date>-<session>.findings.jsonl` — raw findings,
  append-only, each with its final paging verdict. One file per session per
  day, so a session that carried two rides has both rides' findings in it —
  split them on the ride's start time, not the session id.

## The ride thread

**One conversation per ride, in the rider's Claude app.**

Before this, a rider note spawned a headless `claude -p` that answered it and
exited. On the 7/31 ride replies 3 and 4 re-diagnosed the same bug back to back
and the rider asked *"Oh you're fresh context for **every** message???"*. They
were. A ride is one continuous thing and it needs one continuous reader.

### How it is spawned

On `START_GO_MODE` (or on adopting a trip mid-stream after a restart) the
daemon runs:

```
tmux new-session -d -s ride-<HHMM> -x 200 -y 50 -c <repo> \
  "ride-watch/ride-thread-run.sh 'ride <MM-DD HH:MM>'"
```

`ride-thread-run.sh` execs `claude --remote-control "<display name>"` with the
settings file and `ride-thread-sysprompt.md`. The thread appears in the rider's
app list under the display name; `cwd` is this repo, so it inherits `CLAUDE.md`
and the auto-memory index. The daemon polls `tmux capture-pane` for the `❯`
prompt (ready in ~10-12s, bounded at 30s) before typing anything.

**A new ride kills the previous ride's thread** — the rider's attention is on
the trip they are taking. Only sessions matching `^<prefix>-\d{4}$` are killed,
which is why a hand-spawned `ride-test-smoke` survives; the filter is
`ride_thread_sessions()` and it has its own tests.

The pane name is the clock minute, and two rides can land in the same one. On
2026-08-31 the app re-mounted 41 s after 18:52:14 and both trips resolved to
`ride-1852`; the second `tmux new-session` failed with *duplicate session* and
set `_thread_status["ride-1852"] = False` — an entry keyed by **pane**, so it
condemned the first ride's live, ready console too. Both trips then read as
having no thread, and both trip-ends sent the fallback page instead of asking
the console that was sitting right there. `_thread_name` now takes the next
free suffix (`ride-1852b`) when the minute is already spoken for.

### How data reaches it

The daemon **appends one line per milestone** to the thread's events file
(`~/otp-debug-logs/ride-watch/<name>.events.log`) and nothing else:

```
#N [ride-watch] <what changed> — digest: ~/otp-debug-logs/ride-watch/<session>.digest.md
```

**Nothing is typed into the pane** (since 2026-09-21). The thread is launched
with a kickoff prompt on its command line that makes it start its own
one-shot waiter on that file — `ride-wait.sh <file> 1` as a background Bash
(since 2026-10-10; a `Monitor` before, which expired every 30 min and cost a
wake-up and a re-arm each time). The waiter blocks until line M exists, prints
every line from M on and exits; the thread handles the batch and restarts it
from one past the highest `#N`, so a line is never replayed or skipped. `#N` restarts from the file, so a
daemon restarted mid-ride keeps counting.

Milestones are exactly: **trip start · leg transition · any rule finding ·
rider note · trip end · a heartbeat only if 10 minutes pass silently while the
rider is still moving.** A whole ride of ~1 Hz telemetry comes out as a handful
of lines. Detail lives in the digest, which is rewritten *before* every push and
carries the trip summary, current state, everything new since the last push, all
findings and all rider notes — so a thread that reads it is never behind, even
if a push was lost.

Why a file and not keystrokes: the keystroke era needed `send-keys` + a beat +
`Enter`, a screen-scrape to guess whether the pane was at its prompt, mid-turn
or on a permission dialog, holds of a minute to nine minutes, and it still
answered a 418-second-old dialog with a wrap-up once (12.4) and typed a whole
ride into the wrong window once (2026-09-21). A file append is instant, cannot
answer a dialog, and cannot land anywhere else.

What is left of tmux, all learned the hard way and all still load-bearing:

* **Own tmux server.** Every tmux call runs as `tmux -L ride-watch …`
  (`RIDE_THREAD_TMUX_SOCKET`), so the rider's `tmux ls` never lists a ride
  session and nothing they open in their own tmux can be inside one. To look
  at a thread from a terminal: `tmux -L ride-watch attach -t ride-HHMM` (the
  status file prints the exact command).
* **Pane id, not session name.** The readiness poll at spawn and the
  blocked-pane check read the pane id `new-session -P` handed back (`%120`),
  falling back to the session's first window (`ride-1646:^`). `-t ride-1646`
  means "that session's *active* window", which is whatever the rider is
  looking at.
* **The blocked-pane check.** After every event the worker reads the pane
  once (`_pane_state`); a permission dialog means the thread cannot act on
  its events until the rider taps, so they are paged once per pane.

None of it runs on the tailer: spawning and the check happen on a worker thread, so
a 12-second TUI startup never stalls telemetry reading, and a dead pane, a
missing tmux or a rider who typed `/exit` are logged and survived.

### What it does

`ride-thread-sysprompt.md` is the brief: one short line for a routine milestone,
investigate the raw JSONL when a finding fires, terse numbers-only prose, never
ask what the digest already says. Hard prohibitions while the trip is live —
**never edit code, restart a service or deploy** (the frontend hot-reloads onto
the phone the rider is navigating by) and **never send a notification** (paging
is the daemon's job).

**Rows this ride can test (47.3).** The first digest of a trip carries a
`## Rows this ride can test` block: the daemon asks the pipeline board
(`http://127.0.0.1:8098/api/list?path=cycles`, 2 s timeout, once per trip) for
rows with status `on-dev` or `in-prod`, keeps those whose cycle's `bundle.dev`
is at or below the phone's bundle (a cycle with no dev bundle, or an unknown
phone bundle, keeps `in-prod` only), newest cycle first, capped at 12, and
lists them with the ride's leg modes. A dead board yields `(board unreachable)`
and nothing else changes. On the trip-start milestone the thread adds one line
naming the rows this itinerary can exercise and at which leg; there are no
per-leg prompts and never a page.

On the trip-end ping it writes the report to the `reportPath` the daemon put in
the request file — `~/obsidian-vault/Claude/ride-watch/<date>-<session-short>.md`
for the session's first ride, `…-ride2.md`, `…-ride3.md` for the ones after it.
**The path is keyed on the ride, not the session.** The phone keeps one session
id for as long as the app stays loaded, so every trip taken in an evening
shares it; deriving the name from the id alone meant an evening's second
wrap-up silently overwrote the first ride's report. That happened on 08-27 and
again on 08-28 — twice under `mtdh67f3-0z5p24`, an hour apart — and only
survived because the thread improvised a `-ride2` suffix by hand. The daemon
picks the name now (`_report_path`): it is the only party that can see the
earlier ride's file. The request file is per-ride for the same reason
(`report-request-<session>-<HHMM>.json`), so ride 2 cannot destroy ride 1's
inputs before anyone has read them.

**The suffix is keyed on the ride ordinal, not on the earlier report
existing** (backlog 12.6). It was the other way round until 2026-09-09, and
12.4 walked straight through the hole: ride 1 of `mtssjvee-mtc2dx` never got
its report written — the thread stalled on a permission prompt — so forty
minutes later ride 2 found no file on disk, was handed ride 1's name, and
`report-request-mtssjvee-mtc2dx-0957.json` and
`report-request-mtssjvee-mtc2dx-1040.json` **both carried
`2026-09-08-mtc2dx.md`**. Had both threads worked, the second would have
overwritten the first: the exact failure `_report_path` was built to end,
re-entered through the back door. `_ride_ordinal()` now counts the per-ride
request files of the same session and date whose `startMs` precedes this
ride's — the only per-ride artifact that survives a daemon restart — and a
clean ride, which writes no request file and no report, does not spend an
ordinal. The "does this file already exist" walk stays underneath as a
backstop: 2026-09-09's ride 2 report was written by hand and has no request
file behind it, and nothing here may ever hand back a name that is already
somebody's report.

The findings ledger stays per-day-per-session and therefore holds both rides;
the request carries `findingsFrom` (the ride's start) and the thread triages
only records at or after it. The report triages every
finding and note as **real-bug**, **app-behaved-correctly**,
**watcher-false-positive** or **no-rule-covers-this** with telemetry evidence;
builds the replay fixture; **promotes every real bug into the one backlog**
(`~/.claude/plans/please-make-a-centralized-sharded-petal.md`); gives the rider
three lines in the thread; and stays available for follow-ups.

The report's `## Faster-route offers` and `## Auto` blocks are the daemon's, not
the writer's (72.2). The request carries them as `fasterRouteSection` and
`autoSection` (Auto only when the ride had it); once the wrap-up settles,
`_append_daemon_sections` appends each verbatim at the end of the report unless a
line already starts with that heading. It only logs, never pages, and a second
call changes nothing.

That promotion step is newer than it looks (backlog 15.8). Until 2026-09-13 the
sysprompt's step 3 read "list the fix backlog **at the end of the report**",
which `report-prompt.md` forbids in as many words ("Do not add a `## Fix
backlog` … the ordered list of what to do next belongs in the backlog"), and
the backlog itself was named nowhere in the prompt the wrap-up actually runs
under — the *Promote the findings to the backlog* section lives in
`report-prompt.md`, which is retired as an agent invocation and offered only as
optional reading "if the ride was complicated". The 09-13 wrap-up resolved the
contradiction by doing neither: five findings triaged `real-bug`, a `**Fix:**`
line on each, and nothing queued anywhere. Two more things had to move with the
wording, or the new step would have died where it stood: writes were allowed in
exactly two directories, neither of them `~/.claude/plans/`, and the permission
allowlist had no `Edit()` rule for it — so the promotion would have raised the
prompt that ends a ride thread (12.4) rather than the edit it asked for.

### Permissions

`ride-thread-settings.json`, passed with `--settings`. A permission prompt lands
on the phone of someone on a bicycle, so the routine job is allowed up front:
read anywhere under `~`, a read-only Bash set (`python3`, `tail`, `grep`, `ls`,
`git log`/`show`/`diff`, `node …/build-fixture.js`), and writes **only** under
`~/obsidian-vault/Claude/`, `~/otp-debug-logs/ride-watch/` and — since
2026-09-13, for the wrap-up's promotion step — `~/.claude/plans/` (that last
grant is inert: see the fourth gotcha; the backlog is written by `promote.py`).
Anything else
is refused and the turn goes on (`dontAsk`, below) — an ask mid-ride is a hang,
which is how three wrap-ups were lost (backlog 12.4). The deny list encodes the mid-ride
prohibitions (`systemctl`, `docker`, `git commit/push`, `*deploy*`, edits under
`~/projects`) and beats the broad project `.claude/settings.json` this session
also loads.

Four gotchas worth keeping, all found empirically:

- **`Edit(//home/rwt/.claude/plans/**)` is refused anyway** (backlog 34.2).
  Measured 2026-09-30 on CLI 2.1.285: a headless `claude -p --permission-mode
  dontAsk --settings ride-watch/ride-thread-settings.json` asked to Edit a
  scratch file under `~/.claude/plans/` got *"Permission to use Edit has been
  denied because Claude Code is running in don't ask mode"*, while the same
  Edit under `~/obsidian-vault/Claude/` landed — the CLI protects `~/.claude/`
  and an allow rule does not lift it. Both 09-28 wrap-ups hit this and got
  through only on hand-written python. So the wrap-up writes its edits as JSON
  under `~/otp-debug-logs/ride-watch/scratch/` and runs
  `python3 …/ride-watch/promote.py <edits.json>` (allowlisted as `python3`):
  anchored `insert_after` / `replace` / row `append` edits, only on the backlog
  and the record, re-read right before the write, abort-with-no-write on a
  missing or ambiguous anchor, idempotent on re-run, diff printed,
  `--dry-run`. Tests: `python3 ride-watch/test_promote.py`.

- **`Write(path)` rules match nothing.** The CLI warns about it. Only
  `Edit(path)` rules govern file writes, and they cover every file-editing tool.
- **`permissions.defaultMode` loses** to whatever mode the project was last left
  in — the first test thread came up in *auto* mode despite the file saying
  `manual`. The mode is therefore pinned on the command line in the runner
  (`--permission-mode dontAsk` since 2026-09-24; it was `manual`, where anything
  unlisted asked the rider).
- **One unlisted command stops the thread dead**, and it took five consecutive
  wrap-ups to notice. `ride-0957` issued `… | awk 'NR<4 || NR%12==0'` at
  10:10:16 and emitted nothing at all for the eleven minutes until its pane was
  retired; `awk` was not on the list. `awk`, `sed -n`, `echo` and `tr` are now
  listed — they are the shapes a telemetry slice actually takes — and `sed -i`
  is denied, because this thread never edits.

**The half that is not expressible as an allow-list entry.** The deny rules
`Read(**/secrets/**)` and `Read(//home/rwt/.config/pushover/**)` make any
*relative* file read unresolvable, so a compound `cd X && grep -n foo bar.md`
raises *"Compound command contains `cd` with a relative file read while a
`Read()` deny rule exists — Do you want to proceed?"* **however many commands
are allowed**. That prompt was caught live at 2026-09-08 12:09 (`tmux
capture-pane -t ride-1122`, frozen mid-wrap-up; the deadline expired at
12:13:10) and again on 09-09 at 09:46:48, where the thread's first and only
command was `cd /home/rwt/otp-debug-logs/ride-watch && wc -l … && python3 -c
"…"` and nothing followed it for twelve minutes. The fix is in
`ride-thread-sysprompt.md`: **absolute paths, never `cd`, one command per
call** — including the fixture build, which is now given in its absolute form
(`build-fixture.js` resolves its own paths off `__dirname` and needs no working
directory).

Verified end to end: Read, Grep, `python3`, `git log`, `node
/home/rwt/…/build-fixture.js` and a vault write all ran with **zero prompts**.

### Failure and the fallback page

If a ride produces findings and has **no working thread** to hold them, the
daemon sends the single fallback push it always had — *"Ride ended — N findings.
Report pending; open Claude and say 'ride report'."* — exempt from the 2-page cap
but still inside the rate limit. A replay never promises a thread, so it never
falls back. A ride with zero findings writes no request file and pings the
thread to say the ride was clean.

That guard only ever asked *"is the pane alive?"*, which on 2026-08-28 was the
wrong question: the thread spawned fine, took the wrap-up line, and then sat at
a permission prompt for about three hours. Everything looked right from the
daemon's side and **nothing paged, ever**. So a ride whose wrap-up was actually
requested now also arms a **report deadline** (`REPORT_DEADLINE_MS`, 10 min):
when it expires, the daemon checks whether the exact `reportPath` it handed the
thread exists, and sends the same fallback push if it does not.

Two details make it work. The deadline lives on `self.report_deadlines` as a
plain dict, not on the `Trip` — `_end_trip` does `del self.trips[session]`, so
`check_timers`' own loop can never see an ended ride, which is precisely how
this case escaped every timer in the file. And it is written into `state.json`,
so a daemon restarted inside the window re-adopts the promise instead of
dropping it — which matters now that restarting on a commit is a thing that
happens to this process mid-evening. A trip with no thread object at all (a
replay, or `RIDE_THREAD_ENABLED=0`) arms nothing: nobody was asked.

The deadline is measured **from when it is armed**, not from the trip's end
timestamp: a timeout end is stamped with the ride's last event, fifteen
minutes in the past, so a deadline armed from it was already expired. On
2026-08-31 at 18:00:34 the daemon logged "wrap-up expected … by 17:55:33" and
paged about the missing report in the same second, before the thread had even
been handed the request.

**The pane is read, never typed into** (backlog 12.4, and the 2026-09-21
rewrite). The keystroke pusher used to `send-keys -l <text>`, sleep,
`send-keys Enter`; on `ride-1040` its `last-prompt` was the **10:42:42 finding
push**, not the 10:49:44 wrap-up, and the `tool_use` of 10:42:48 got its
`tool_result` at **10:49:46** — two seconds after the daemon typed. The
keystrokes answered a 418-second-old permission dialog and the wrap-up went
with them. Holds and screen-scraping made that rarer; moving delivery to the
events file made it impossible. What `_pane_state()` still answers, after each
event, on the worker thread:

| state | screen says | what happens |
| --- | --- | --- |
| `blocked` | `Do you want to proceed?` | the rider is paged once per pane: *"Ride thread is waiting on a permission prompt — open Claude and answer it"* — the dialog is in their app and nobody else can clear it; the events keep queueing behind it |
| anything else | the `❯` prompt, `esc to interrupt`, or nothing recognisable | nothing — the waiter's exit is delivered whenever the thread is next free |

The deadline also records **which tmux pane** was asked, and
`_kill_previous_threads` spares that pane. The next ride's thread used to kill
it outright: 15:52:31 "wrap-up now" to `ride-1535`, 15:52:48 the next ride
starts and kills it — seventeen seconds. The same pattern at 17:07:50 →
17:08:43 destroyed `ride-1700` mid-write and that report was never written;
the deadline duly paged about it ten minutes later, which is the safety net
working and the report still gone. Protection lasts only as long as the
deadline, so a pane that never writes cannot pin the namespace.

### When the console closes

Sparing a pane was only half a lifecycle. `_kill_previous_threads` ran from the
**spawn** path and nowhere else, so a finished ride's console lived until the
next ride started — and a pane spared there was never revisited at all. On
2026-09-01 `ride-1029`'s trip ended at 10:48:47 and its wrap-up landed at
10:51:22; `tmux ls` still showed it at 11:15, next to `ride-1048`. The rider
caught it mid-ride: *"Ok makes sure all ride consoles wrap up upon complete."*

The two halves are now one state machine:

* at trip end, a pane that owes a wrap-up is held by its deadline; a pane that
  owes nothing — no findings, so no request — is scheduled for retirement
  straight away;
* when the deadline settles, either way (the wrap-up is done, or the window
  expired), the pane is scheduled for retirement too. That is the second sweep
  a spared pane never had;
* `_reap_due_threads` runs on the same 5 s tick as the deadlines and closes
  each pane `THREAD_REAP_GRACE_MS` (2 min) later — long enough for the thread
  to finish printing and for the rider to read it — unless a live ride has
  taken that name back, or a wrap-up is outstanding on it again;
* pending retirements go into `state.json`, so a restart-on-commit inside the
  grace window still closes the console.

And the daemon **never pages about a wrap-up it prevented itself**. Every pane
it kills goes into `_panes_killed` with a timestamp; if a deadline expires on a
pane killed after that deadline was armed, the fallback push is suppressed and
the daemon logs an error against itself instead. That page costs one of two
ride interrupts and used to arrive while the rider was on the next bus. Before
it comes to that, an orphaned wrap-up — one whose pane is known to be gone — is
handed **once** to whichever ride thread is alive, with its deadline restarted:
same session, same rider, and that thread is running anyway.

**Nor about one nobody was ever asked for (backlog 25.2).** A ride whose
console was already gone at trip end used to page in that same tick — *"Ride
ended — N findings. Report pending; open Claude and say 'ride report'"* — while
the next line of the log retired the pane with *"no wrap-up owed"*. Both on
2026-09-21: at 17:54:19 for `mubtf1hr-m1boyv`, whose thread had died at
17:29:23, and at 16:43:54 for the re-adopted sub-ride above. The page went out
ten minutes before any deadline it could have been about, contradicted the
verdict printed one line later, and asked the rider to fetch a report nobody
had been asked to write.

So the decision comes first and only one kind of promise can be broken. A
wrap-up is **owed** when a report was requested (the ride had findings) and
**asked** when somebody was actually given it. An owed-but-unasked wrap-up
still arms its deadline — so `_maybe_reassign_wrap_up` can hand it to a console
that is alive — but the entry carries `asked: False`, which means it never
pages and never spares a pane. If a reassignment lands it becomes asked, and
from then on missing it pages like any other. The request file stays on disk
and `current-ride.md` names it, which is where a session writing the report by
hand will find it. The page that survives is the one the 17:37:03 page already
was: a promise, made to a live console, missed at its deadline.

### A wrap-up is not done when the report file appears

That state machine had one word wrong in it, and the word cost two rides
(backlog 15.8, second mechanism). "The deadline settles" used to mean
`os.path.exists(reportPath)` — and the reap was scheduled in the same tick. But
the wrap-up's **last** step is promoting the ride's real bugs into the one
backlog: both prompts put it after the report (`ride-thread-sysprompt.md` step
3, `report-prompt.md`'s *Promote the findings to the backlog*), and the daemon's
own trip-end line says *"WRITE THE REPORT FIRST"*. So the promotion step ran
inside `THREAD_REAP_GRACE_MS`: **120 seconds**, for a report with eight
findings.

The 2026-09-13 prompt fix — which named the backlog path, allowed writes under
`~/.claude/plans/` and granted the `Edit()` permission — therefore did not take.
On 09-15 `mu346i5y-ng2uqc`'s report landed **15:53:04** and its pane wrapped up
**15:55:05**; `mu35fwv5-8lyyq1`'s landed ~16:00 and went the same way. Neither
plan file was touched after 13:42 that day. Eleven rows' worth of evidence sat
unpromoted for two days — the eighth miss in this family (12.4).

So the gate is now in two stages. `_arm_report_deadline` records a **sha256 of
each plan file** (`PLAN_PATHS`: the backlog and the record file beside it) in the
deadline entry, and a report that lands opens a promotion window rather than
closing the wrap-up:

* **a plan file gained a mention of this ride** — that is the promotion. Reap,
  no page. Either file counts: a wrap-up whose findings all dedupe onto
  existing rows edits the backlog, and one that also closes a row moves it
  into the record. *A mention of this ride*, not merely a change, since
  2026-09-22 (backlog 24.2): on 2026-09-21 the 16:05 ride's report landed at
  16:44:19 naming two real bugs and promoted nothing, the pipeline session
  wrote "ON DEV as 2026.0921.1" onto eight unrelated rows at 16:44:30, and at
  16:44:34 the daemon logged the wrap-up as *promoted — "changed since
  16:42:53"* and retired its console. `grep -c 8dz3ar` on the backlog was **0**
  at 17:15; both bugs were promoted by hand hours later. So the entry now also
  records how often each plan file already **named** the ride — its session
  ids, the short form the reports use, and the report's own filename — and a
  promotion is one of those counts going up. The baseline is the count, not
  the presence, because a tier opened earlier in the evening already names the
  session. A change that names nothing is logged and ignored, and the window
  runs on;
* **the report named no real bugs** — nothing to promote, so the wrap-up is
  complete the moment the file exists, exactly as before. This is the
  terminating condition that matters most: a clean ride must never hold a
  console open. "Real bug" is counted off the verdict the report prompt makes
  mandatory (`REAL_BUG_RE` over the section headings **and over the triage
  table's verdict column**, falling back to the whole file), so a report
  triaged down to *app-behaved-correctly* settles at once. The table half is
  backlog 18.5: on 2026-09-17 ride 1 put all three of its verdicts in the
  triage table and none in a heading, so the scan found 0 and the whole-file
  fallback returned 1 — the gate held the console correctly, but the page told
  the rider "1 real bug(s)" about a report naming three. A cell counts only
  when the verdict *starts* it (`**real-bug** (UX)` yes, a "what decided it"
  cell that merely mentions the phrase no), the larger of the two scans wins
  so a report carrying its verdicts in both places is not counted twice, and
  the whole-file fallback is untouched — an odd layout must never be judged as
  "nothing to promote";
* **`PROMOTION_DEADLINE_MS` (8 min) after the report landed** and still nothing
  — reap anyway, and page **once**: *"Report written, backlog not updated — N
  real bug(s)."* Eight minutes rather than two is long enough to read both plan
  files, dedupe a ride's findings against sixteen tiers and write them, and
  short enough that the console still closes inside twenty minutes of the ride.

While the window is open the deadline entry stays on `self.report_deadlines`,
which is what already spares the pane in both `_kill_previous_threads` and
`_reap_due_threads` — the promotion gets a live console, not a dead one. The
digest lives in `state.json` with the rest of the entry, so a restart-on-commit
inside the window still knows what the backlog looked like when the ride ended.
And the promotion page carries the same protection as the missing-report page:
never about a pane this daemon killed itself.

`RIDE_THREAD_ENABLED=0` (set in the systemd unit) disables the whole thing: the
daemon then behaves exactly as it did before threads existed.
`RIDE_THREAD_NAME_PREFIX` renames both the tmux session and the display name,
which is how the end-to-end test spawns a real thread that can never collide
with — or clean up — the rider's own.

## Rider notes — the ride console

The rule engine only notices what the telemetry admits. The rider can see out
of the window. So there is one more input: a page at
**https://tre.hopto.org:9966/ride** (add it to the phone's home screen) with a
text box at the bottom and ride-watch's live view at the top.

A note POSTs to `/api/ride-note` in the Flask sidecar, which appends it to the
*same* daily JSONL as the telemetry:

```json
{"kind":"rider-note","event":"RIDER_NOTE","text":"...","t":1785...,"recv":1785...,"session":"...","ip":"..."}
```

The daemon picks it up in stream order and attaches it to the active trip —
by session id, or by "there is only one ride happening" when the sidecar's
session guess misses. Each note is stored with the trip state at that instant
(leg, progress, status, stops remaining, whether the rider is aboard, GPS
staleness), rendered in `current-ride.md` under **Rider notes**, and persisted
as a finding with rule `rider-note` at severity `info`.

Notes carry no push body, so they can **never page** the rider — buzzing
someone about the note they just typed would be absurd. What they do now is
**ping the ride thread**, which answers in the Claude app from the context of
the whole ride, and they remain the highest-value input to the wrap-up report:
the rule engine only notices what the telemetry admits, and the rider can see
out of the window.

A note typed **within five minutes of a ride ending, under that ride's own
session id**, attaches to that ride (`NOTE_ATTACH_GRACE_MS`) — and if the
wrap-up request had already been written, it is rewritten so the report the
thread is about to write actually contains the note. On 2026-09-09 the
09:03:42 note *"We should finish a trip on auto if within x distance for x
time"* — a sentence about the trip that had closed 53 s earlier at 09:02:49 —
was logged as "outside any trip" and reached no ledger, no digest and no
report. The session id is the evidence, which is why this is tried **before**
the "only one ride is happening" guess and never matches another mount's note.

Beyond that window, a note typed when no trip is running is logged and nothing
more — there is no thread to hand it to.

The page also polls `/api/ride-status` (5s, paused when hidden) for the current
`current-ride.md`, the newest findings, today's notes, and any replies still on
disk. It is a single self-contained file, deployed by
`ride-watch/deploy-ride-console.sh`; the frontend's `deploy-prod.sh` re-runs it,
because that script's `rsync --delete` would otherwise sweep the page out of the
web root.

### The console is passive now

It used to be the conversation: a note spawned a headless `claude -p` and the
answer appeared underneath it. That is retired (2026-07-31) along with the reply
budget, the watchdog and the per-note agent. The page still shows replies that
are already on disk — the list simply stops growing — and it no longer renders a
"thinking…" placeholder, because nothing is thinking. `/api/ride-status` and
`/api/ride-note` are unchanged, so the Flask side needed no edit.

Two smaller things went with it, both from the 7/31 report: the toast strip is
collapsed when empty (it used to hold 30px open under the composer for a message
that is usually not there) and the success toasts are gone. "Saved" then "Sent"
was two announcements of a thing the rider could already see — the note
appearing in the list is the confirmation. Toasts now fire only for the offline
queue and for errors.

`reply-prompt.md` and `report-prompt.md` stay on disk as reference, each with a
deprecation header. `report-prompt.md` is still useful: the ride thread is
pointed at it for the long-form triage brief when a ride was complicated.


## Running it

Installed as a **user** service:

```
systemctl --user status ride-watch
systemctl --user restart ride-watch
systemctl --user stop ride-watch          # stop watching
systemctl --user disable --now ride-watch # stop and don't come back
journalctl --user -u ride-watch -f        # live logs
```

The daemon's own log is `~/otp-debug-logs/ride-watch/daemon.log`
(size-rotated at 5 MB to `.1`). `SIGTERM` shuts down cleanly and leaves any
active trip un-ended, so a restart re-adopts it instead of firing a spurious
"ride ended".

The unit needs **linger** enabled so it runs when nobody is logged in. Check
with `loginctl show-user rwt | grep Linger`. If it says `Linger=no`, run:

```
sudo loginctl enable-linger rwt
```

### Knowing which daemon is running

On 2026-08-28 the process watching the ride had been up for five days, running
a five-day-old copy of `ride_watch.py`. It produced five false
`stalled-progress` findings, missed the arrival event entirely (`SET_ARRIVED`
handling did not exist in the code that was loaded), and nearly overwrote an
earlier ride's report. Nothing it wrote said which version it was — the digest
header carried session / written-at / push count, the status file carried
"Updated:", and the ride thread spent the evening reading source on disk that
the process in memory had never loaded.

So the digest and every status file now open with:

```
Daemon: ride_watch.py @ a1b2c3d-dirty (started 2026-08-31 09:12:03, source mtime 2026-08-28 21:54:11)
```

and, when the **daemon's own source** has moved on:

```
Tree now: e4f5g6h  ** STALE — this daemon's own source has changed since it started
(ride_watch.py). Findings may come from code that no longer exists.
Restart: `systemctl --user restart ride-watch` **
```

**STALE is keyed on `DAEMON_SOURCE_FILES`, not on HEAD.** It was keyed on HEAD
until 2026-09-09, which meant every commit anywhere in this repo cried wolf:
on 2026-09-08 the running daemon was *twelve commits behind* with an
**empty** `git diff` over `ride-watch/` — the six changed files were
`CLAUDE.md`, two deployment env files, an nginx template, `report-prompt.md`
and `scripts/pull-debug-logs.sh` — and the process was running exactly current
code. The cost was measurable: `ride-1040` opened its first reply to the rider
with *"Daemon is 12 commits stale — findings from it need checking against
current source"*, and `ride-1959` with *"Note: daemon is 6 commits stale."*
Two rides spent their opening line on a false alarm.

What is compared now is a **content digest of the four files that decide how
this daemon behaves** — `ride_watch.py`, `ride-thread-run.sh`,
`ride-thread-sysprompt.md`, `ride-thread-settings.json` — taken at import and
again on the same 5-minute TTL. Content, not `git rev-parse HEAD:<path>`,
because the process loaded the *working tree*: an uncommitted edit is every
bit as much a drift as a commit, and comparing bytes needs no git at all, so
the answer still comes while another agent holds the index lock. The 8/28
five-day-stale daemon still trips it — that one's own source *had* changed,
which is the whole point.

A tree that moved without touching `ride-watch/` now gets a statement of fact
and no claim about the findings:

```
Tree now: e4f5g6h (12 commit(s) back, this daemon is a1b2c3d) — the tree moved,
this daemon did not: none of ride-watch/ changed.
```

Note this is the *opposite* of what a build script wants. A build proves the
tree did not move under it and fails if it did; this daemon fully expects the
tree to move underneath it, and the drift is the signal rather than an error.
So it never aborts, never re-execs and never restarts itself — it reports,
loudly, in the header the ride thread already reads before every reply.

**The SHA is resolved once, at import, into `DAEMON_GIT_SHA`.** This is the
whole point and it is easy to get backwards: `git rev-parse HEAD` evaluated at
write time reports what the working tree is *now*, so a five-day-stale daemon
would stamp today's SHA and confidently claim to be current — the mismatch the
stamp exists to expose becomes invisible, and the header positively asserts
something false. A header that lies about provenance is worse than one that
omits it, because nothing contradicts it. `-dirty` comes from
`git status --porcelain --untracked-files=no`, also once: other agents work in
this same checkout and leave scratch files behind constantly, so a stamp that
reads dirty every time would say nothing. If git is unavailable the stamp is
`unknown` — the daemon must not die, or go quiet, because it could not
introspect itself.

The *comparison* against the repo's current HEAD is a separate, TTL-cached read
(`HEAD_RECHECK_MS`, 5 min) of `rev-parse` only — read-only, takes no index
lock, and so cannot collide with another agent's git in this shared worktree.
It never touches the stamp, and since 2026-09-09 it no longer decides anything
either: it supplies the "Tree now" number, and `_daemon_source_drift()` decides
whether that is a warning.

**Restart on change.** `ride-watch-restart.path` and
`ride-watch-restart.service` sit next to `ride-watch.service` in this
directory. (The path unit's own "NOT INSTALLED BY DEFAULT" comment is
history — it has been enabled since 2026-08-31, and on 2026-09-21 it fired.)
The service's condition now lives in `restart-ok.sh` beside them:

```
cp ride-watch/ride-watch-restart.{path,service} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ride-watch-restart.path
```

`restart-ok.sh` is read from the repo rather than copied, so editing it takes
effect at once; editing the `.service` file needs the `cp` and the
`daemon-reload` above, and until both have run the OLD inline condition is
still what systemd evaluates.

Why a **path unit** and not a git hook: the daemon went stale because the file
moved under a running process, which a `post-commit` hook only sometimes
notices. A hook does not fire on `git pull`, `git checkout`, `git rebase`, or
another agent's commit in this shared worktree; it lives in `.git/hooks`, which
is not versioned and is silently absent after a fresh clone; and it fires on
every commit whether or not it touched this directory. `PathChanged=` catches
all of them and nothing else. A Makefile target has the opposite problem — it
is honest and discoverable, and it only helps someone who remembers to run it,
which is exactly the step that was missed.

The restart is gated on the daemon being idle **and owing no wrap-up**
(`ExecCondition=.../restart-ok.sh`, which reads `current-ride.md` for both
answers). A restart mid-ride is *safe* — `KillMode=process` leaves the rider's
live tmux thread alone, the trip is re-adopted on the next `UPDATE_PROGRESS`,
and the report deadline survives in `state.json` — but it is not free: per-trip
rule state resets and the adopted trip spawns a **second** ride thread the
rider then sees in their app. A file changing mid-ride is not a reason to
interrupt one. The STALE line covers that case by telling the ride thread,
live, what it is actually running.

**Why the second question (24.1).** Until 2026-09-22 the condition asked only
about an active trip, and on 2026-09-21 16:43:53 the honest answer was "none":
the 16:05 ride had ended at 16:42:53 and its console was one minute into the
wrap-up. The restart went ahead. The fresh process found the 16:31
`START_GO_MODE` records still in the stream, opened the **finished** sub-ride
off them, filed `missed-start` "7m36s late", `gps-gap` "756 s" and two
`deviated-streak`s about a rider who was already home, spawned a second
console, and paged *"Ride ended — 5 findings. Report pending"* twenty-five
seconds before the real report landed. Three things changed:

* the daemon writes `Wrap-up pending until HH:MM:SS (epoch N) — …` into
  `current-ride.md` for as long as a report or promotion window is open, and
  `restart-ok.sh` refuses while any such line is in the future. The epoch is
  there so a daemon that dies inside its own window cannot block every future
  restart — a stale marker ages out by itself;
* the adopt path declines to open a ride whose start falls inside a window
  already ended and written up. The evidence is the per-ride
  `report-request-<session>-<HHMM>.json` file (and `lastTrip` in `state.json`
  for a clean ride, which writes no request) — the artifacts that survive a
  restart, which is the whole point, since the daemon that has to know is a
  fresh one. There is **no grace either side of the window**, deliberately:
  on that same evening ride 2 began 3m47s after ride 1 ended on the same
  session id, and a daemon restarted during ride 2 must still recover its
  start;
* the "Report pending" page is no longer sent at trip end at all. See
  *The wrap-up* below.

Check the condition by hand at any time:

```
ride-watch/restart-ok.sh; echo $?          # 0 = a restart is allowed now
```

**Drift hazard:** `~/.config/systemd/user/ride-watch.service` is a real file,
not a symlink to the copy in this directory, so the two can diverge silently.
They are identical as of 2026-08-31. Check with:

```
diff -u ride-watch/ride-watch.service ~/.config/systemd/user/ride-watch.service
```

## Replaying a past ride

Run any historical file through the exact same code path at full speed:

```
python3 ride-watch/ride_watch.py --replay ~/otp-debug-logs/debug-2026-07-29.jsonl
```

Replay is **always dry-run**: it never sends a Pushover and never spawns a ride
thread. It also writes to `~/otp-debug-logs/ride-watch/replay/` by default so it
cannot clobber the live status file. Use `--watch-dir DIR` to send output
somewhere else. It prints every finding with its local time and the pushes that
*would* have gone out.

**The replay clock.** Replay drives its clock off the records
(`clock_ms = max(event t)`) and, between them, runs the live loop's 5 s
`check_timers` tick in record time (75.26a), so a rule that matures in
silence — `gps-gap`, `stalled-progress`, the arrival close and
`arrived-never-ended`, a page's coalescing window — fires when it would have
live, with the live numbers. Before that, 10-20's `arrived-never-ended` came
out at 10:58:18 "47m58s open" against the live 10:14:51 "4m31s open" (now
10:14:52 "4m32s"), and 2026-09-21's real 80 s hole at 16:06:05 — every
record stopped — was in the file and no replay reported it (now `gps-gap`
16:07:07 "62s"). A quiet stretch is walked for at most 6 hours, then the
clock jumps.

A day file written by a **browser replay** (positions tagged `source:
'replay'`, the simulated clock in `timestamp`) runs at 6-12x: the daemon
times its fixes by that `timestamp` and does not judge `action-storm` on it at
all (75.26b) — on the 10-28 sweep both were pure compression.

**What a replay cannot show, and it is not a small thing.** Replay reads
*every* line in file order on record time, so whole classes of live failure
do not exist in it:

- **the daemon's own blindness.** A backlog the follower skipped, or a batch
  that had not reached this host's rsync mirror yet, is simply read here. The
  2026-09-19 `gps-gap "no GPS fix for 99s"` and the 2026-09-21 `"136 s"` (19.2)
  are both invisible to `--replay` on the code that produced them — replaying
  those two day files on 888fc96 files neither.
- **late delivery.** The clock is the records' `t`, not when they arrived. A
  phone that slept through its arrival and uploaded it 30 min later (10-20
  `mvh6ypt8-rtb6ih`: `SET_ARRIVED` t 17:51:51, recv 18:22:21) is closed
  `arrived` at 17:56 by a replay and `timeout` by the live daemon, which
  never saw the arrival in time.

So a rule about *staleness* is verified against the live shape, not a replay:
hand the daemon the tail of a real day file with `watch.stream_path` pointing
at the whole of it, set `watch.clock_ms`, and call `check_timers()`. That is
what `TestGapIsMeasuredFromTheNewestFix` does, and what the two harnesses in
19.2's build did on the real 09-19 and 09-21 records. A replay over every day
file is still the right *regression* check — it proves nothing else moved.

## Tuning the rules

Thresholds are module constants at the top of `ride_watch.py` —
`STOP_COLLAPSE_MAX_PROGRESS`, `DEVIATED_STREAK_MS`, `GPS_GAP_MS`,
`REROUTE_STORM_COUNT`, `DISTANCE_SPIKE_FAR_M`, `NOTIFICATION_REPEAT_COUNT`,
`MOTION_PROGRESS_PCT`, `MOTION_DISPLACEMENT_M`, `STOP_COLLAPSE_NEAR_STOP_M`,
`ARRIVAL_RADIUS_M`, `TELEPORT_MIN_M`, `FIX_TIMESTAMP_MAX_LAG_MS`,
`REPLAN_PAIR_WINDOW_MS`,
`TELEPORT_WARN_COUNT`, `ARRIVED_NEVER_ENDED_MS`, `MAX_PAGES_PER_TRIP`,
`PUSH_MIN_INTERVAL_MS`, `PAGE_COALESCE_MS`, `PAGE_RANK`, and so on.

The honest workflow for changing one: replay a real ride before and after,
compare which findings appear, and add a test. A rule that pages on a
correct app behaviour is worse than a rule that stays quiet — the rider gets
two interrupts per ride and they should both be worth reading.

Ride-thread knobs live next to them: `THREAD_HEARTBEAT_MS`, `THREAD_MOVING_MS`,
`THREAD_READY_TIMEOUT_S`, `THREAD_SUBMIT_DELAY_S`, `THREAD_LINE_MAX`.

Environment overrides: `RIDE_WATCH_DRY_RUN=1` (log pushes instead of sending
them), `RIDE_WATCH_LOG_DIR`, `RIDE_WATCH_DIR`, `RIDE_WATCH_PUSHOVER_CREDS`,
`RIDE_WATCH_REPO`, `RIDE_THREAD_ENABLED`, `RIDE_THREAD_NAME_PREFIX`.

**Units, once, so nothing has to guess again:**
`UPDATE_PROGRESS.currentLegProgress` is a **percentage on 0-100**;
`UPDATE_ROUTE_MATCH.progressAlongLeg` is the same quantity as a **0-1
fraction**. Everything the daemon renders goes through `fmt_pct()`, which keeps
a decimal below 10 — `0.3077` is `0.3%`, not `0%` and emphatically not `31%`,
which is what a reply agent told the rider on 7/31 after reading a unitless
key. Context keys carry the unit in the name (`legProgressPct`), and the digest
states the convention outright.

## Tests

```
python3 ride-watch/test_ride_watch.py
```

743 tests, stdlib `unittest`, no installs. Synthetic streams cover every rule
(both the firing case and the case that must stay quiet), the state machine, and
page ranking (supersession inside the window, tie-breaking, flush on a quiet log,
flush on trip end).

Three suites replay real telemetry, because a rule that only works on synthetic
data does not work. They read `~/otp-debug-logs/debug-<date>.jsonl`, or the
`.jsonl.gz` that `scripts/prune-debug-logs.sh` leaves after 3 days (inflated
once per run into a temp dir), then the same names in any directory listed in
`RIDE_WATCH_REAL_LOGS` — the prune deletes a `.gz` after 90 days, and 7/29 went
on 2026-10-29. A day found in neither form is named on stderr when the suite
loads: its tests skip, and a skip is not a pass (75.27).

- `TestRealIncidentReplay` (7/29) — the 17:28 incident is caught, the three
  page-worthy findings in those eight seconds cost the rider exactly one
  interrupt, the one they get is `stop-count-collapse`, and the two progress
  jumps (17:05, 17:20) are left alone: both ticks are `deviated` (26.8).
- `TestPanelTornDown.test_the_real_1504_ride_reports_all_three` (9/4) — the
  three settings teardowns of session `mtndpstb-m2vpey` collapse to one `warn`
  with `count: 3`, spanning both sides of `START_GO_MODE`, costing no page.
- `TestNotificationStormReplay` (7/31) — `notification-repeat` fires at
  **11:53:07**, before the rider had to type the complaint by hand, and the 14
  buzzes cost them one finding.
- `TestThreadCadenceOnRealRides` (both) — every push is a milestone, one thread
  and one kickoff per ride, a push per finding and nothing extra, heartbeats
  bounded by the length of the ride, and a whole ride fits in a handful of lines.
- `TestRide0909` (9/9, session `mtu45mqw-co4i61`) — `early-leg-transition`
  fires at **08:24:55** with `priorLegProgressPct` 71.88 and stays silent on
  ride 2's clean 09:14:39 boarding; `unreachable-but-routable` fires at
  **09:41:35** with both in-window snapshots ending 0.5 m from the address,
  while `replan-not-converging` correctly stays out of it; and the
  `progress-without-motion` at **09:35:12** carries the span it released —
  45 ticks, 44 s, 74 m.
- `TestProgressWithoutMotionAcrossASwap`, `TestStopCollapseReadsTheLeg`,
  `TestNoteUnverifiableIsScopedToControlClaims`,
  `TestArrivedFarFromDestination` and `TestRidingFactDropped` (9/20, 9/21) —
  the four false positives of those two days are gone and the catches around
  them are not: the rider's own onboard pick at **12:55:24** is silent while
  **13:11:41** and **08:49:07** still fire; the 2 -> 1 count at **09:32:47**
  (31 m from the stop it named) no longer pages while 7/29's 17:28:53 still
  does; three notes that claimed nothing about a control are silent while
  9/15's "Clicking does nothing" fires, now carrying `/feedback`; the
  arrival at **08:54:10** is a warn at 83 m while the 74.2 m and 73.7 m
  arrivals either side of it are not; and the dropped riding fact at
  **09:23:42** — and at 9/15 **15:46:22**, twenty seconds before "Why'd you
  lose my bus??" — is a finding at last.

`TestThreadPushWaitsForThePane` covers 12.4's pusher against a scripted
`capture-pane`: a ready pane is typed into at once, a **blocked** one never is
(and costs one page per pane), a busy one is waited for and then typed into
anyway, and an unreadable one behaves exactly as it did before the check
existed.

`TestRideThread` covers the conversation itself against stubs: spawn on trip
start (and on mid-stream adoption), the kill switch, spawn and push failures
that must not stop the ride, the tmux-session filter that protects a
hand-spawned thread, milestone cadence, the digest being current at every push,
and the fallback page. `NoProcesses` asserts the thing this design exists for —
**a rider note spawns no process at all.**

`TestDuplicateRecords`, `TestStalledProgressContext`,
`TestReplanNotConverging`, `TestReportDeadline` and `TestDaemonProvenance` cover
the 2026-08-31 work. `TestDaemonProvenance` also pins 12.5 from both sides: a
HEAD that moved without touching `ride-watch/` raises **no** STALE (it says
"the tree moved, this daemon did not"), while a digest change to any of
`DAEMON_SOURCE_FILES` — committed or not — does. Two of those are worth calling out because the naive
implementation passes them by accident:
`test_a_head_that_moves_does_not_change_the_reported_running_sha` pins that the
stamp is a startup constant and not a write-time `rev-parse` (which would make
a stale daemon claim to be current), and
`test_the_deadline_survives_the_trip_being_deleted` pins that the report
deadline does not live on the `Trip` that `_end_trip` deletes.

Fourteen tests skip when the real logs are only present gzipped; `gunzip -k`
the day you need (`debug-2026-07-29`, `-07-31`, `-08-10`) to run them.

Tests never touch the network, never start tmux, and never invoke the real
`claude`; the Pushover path is verified by credential parsing only.

The Flask side of the contract is `transitnav/test_ride_api.py`
(`venv-prefs/bin/python test_ride_api.py`), which asserts the `/api/ride-status`
payload shape the console reads — including that append-only reply rows collapse
by `id`.
