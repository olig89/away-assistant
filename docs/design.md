# Away Assistant: design (v0.2)

One switch for "we're away": it turns the house down, watches it, makes it look lived-in, warms it back up in
time for your return, and tells you what it did. It grew out of a trial run built from plain Home Assistant
helpers, scripts and automations; this integration replaces that with one installable, tested package.

## Principles

- **One mode, one place.** `select.away_assistant_mode` (Home / Away / Coming home) is the only thing that arms
  or disarms. Everything else follows from it. Every action and alert is written to the logbook under the
  Away Assistant device, so there is one history to read.
- **Say what was done.** Every mode change sends a ✓/✗ report of each step, read back from the entities
  afterwards, not assumed.
- **Never disarm silently.** A phone arriving home during Away only asks. Only Coming home → Home is automatic.
- **Survive restarts.** Everything that must be put back (setpoints, presets, switch and select states) lives in
  the integration's own store, not in entity attributes or scene snapshots.
- **Pure core.** Decisions (warm-up maths, replay, pre-flight, message text) live in `core/` with no Home
  Assistant imports and are unit-tested. The HA layer only reads states, calls services and schedules.
- **Generic.** No house-specific names, entity IDs or schedules in the code. Everything house-specific is
  chosen in the settings screen.

## Modes

| Mode | Entered | Does |
| --- | --- | --- |
| Home | Default; by hand; automatically from Coming home when a configured person has been home 10 min | Puts back everything saved on Away (thermostats if warm-up hasn't run, presets, switches, selects), stops replay, sends a welcome summary. |
| Away | By hand | Runs the pre-flight check; saves each thermostat's target and sets it to the away temperature; sets "while away" presets, switches and selects (saving their previous values); closes configured covers; turns off lights that are on; starts alerts, replay and the daily report; sends the report. |
| Coming home | Automatically at the planned warm-up start; by hand | Puts the thermostats back (warm-up), and the presets with them or later (below). Starts the clean. Alerts and replay keep running. |

Going Away again from Coming home re-saves nothing that is already saved, so the home values can never be
overwritten by away values.

## Warm-up

Two modes, chosen in settings:

- **Fixed:** start N hours before the return time.
- **Calculated:** a first-order model of the house,

  `dT/dt = a − (T − T_out) / τ`

  where `T` is the indoor temperature, `T_out` the outdoor temperature, `τ` (hours) how fast the house cools
  (its time constant) and `a` (K/h) how fast the heating can warm it with everything calling.

  - `τ` is **measured while away**: the house cools towards the outdoor temperature with the thermostats
    turned down, so hourly samples of each room's and the outdoor temperature give `dT/dt = −(T − T_out)/τ`
    (least squares through the origin, only samples where the indoor mean is above the away temperature + 0.5 K
    so the heating isn't holding it). A room whose thermostat says it is heating isn't sampled, a room that stops
    falling well above the away temperature is only used up to there, changing the away temperature starts the
    samples again, and one trip raises the stored `τ` by at most half: too long a `τ` starts the warm-up too late.
  - `a` is **measured during each warm-up** (`a = mean(dT/dt + (T − T_out)/τ)`) and stored for the next trip.
  - Until measured, both come from settings (sensible floor-heating guesses).
  - Planning: find the smallest `h` such that the time to warm from the temperature the house will have
    cooled to at `return − h` (never below the away temperature) up to the target, at the forecast mean
    outdoor temperature, plus a margin, fits in `h`. Then clamp to `[min hours, max hours]` (the maximum wins).
    Closed form for warming: `t = −τ · ln((T* − T_eq) / (T_0 − T_eq))`, `T_eq = T_out + a·τ`; unreachable when
    `T_eq ≤ T*` (then use max hours and say so).
  - The target is each room's goal (below); the plan works on the **largest shortfall** across rooms, not the mean,
    so the coldest room drives the start.
  - Re-planned every 15 minutes while Away; `sensor.away_assistant_warm_up_start` shows the current plan and why.

### The goal is the usual temperature

Rooms often sit well above their setpoint in normal life, and some never quite reach it. So the goal of a warm-up is
what a room **usually** reads, not its setpoint:

- **Learned at home**, hourly, from each thermostat's own reading: the median of the daily means of the last 14 days,
  from 3 days on. Not in the first 48 hours after a trip, while the house is still catching up. Until it is known, the
  setpoint is the goal.
- **Less 0.5 K**, because an empty house settles below a lived-in one and no earlier start changes that. Never more
  than 4 K above the setpoint (a heatwave, a stove) or 2 K below it.

### How warm on arrival

`sensor.away_assistant_expected_on_arrival` is the mean of the rooms at the return time, if the plan is kept. The part
of a room's gap to its goal that is left after `h` hours is `(1 − w)·exp(−h/fast) + w·exp(−h/slow)`: the air soon, the
floors and walls slowly. The shapes come from the kind of heating in the settings; `w` is smaller after a short trip.

- While Away it starts from the temperature the house will have cooled to, and says how long a warm-up would bring it
  close when the planned one won't.
- While warming it starts from the rooms as they are, and one number (how slow this house is against the shape) is
  fitted to the hourly readings. Nothing is kept from one trip to the next yet.
- It is in the going-away, warming-up and daily messages. **It never changes when the warm-up starts.**
- Every 12 hours into the warm-up it is worked out again; 0.5 K worse than last said is told. If the cold rooms have
  risen less than 0.2 K after 6 hours, that is an urgent message: no heat is arriving.

### A return that moves after the warm-up began

Two minutes after the last change: if the new warm-up would start 72 hours or more from now and nobody has come back,
the house goes Away again. For less time than that, turning down saves next to nothing, so the heating stays on. A
message says which, and what to expect.

An **on-track check** N hours before return (default 12) compares every room with its goal (tolerance
default 1 K) and sends "on track" or an urgent list of the rooms behind. Rooms that can't be read, or whose setpoint
isn't back yet, are never counted as on track. An hour after the return time, if the mode is still Coming home, it
asks once whether you're home.

## While away

Configured in settings, all optional:

- Thermostats (climate) → away temperature; saved targets put back at warm-up. A thermostat that is cooling, or is
  free to, is left alone and named: turning it down would run the air conditioning. °C only: a system in °F can't
  be set up or switched to Away.
- Climate presets (e.g. ventilation) → a preset name and optionally a target temperature while away; numbers
  (e.g. how far the air may drop before the unit's heater starts) → a value. Put back at warm-up, or
  `number.away_assistant_presets_back_before_return` hours before the return (0 = at warm-up), and always on Home.
  Held every 15 minutes until then, because a unit's own holiday timer can run out mid-trip. Put back in the
  order preset, temperature, number, switch: a preset can bring its own setpoint.
  A device that couldn't be saved (not reporting when you left) is left alone and named in the message; a
  ventilation unit is saved and set when it comes back. A target of 0 below the device's own minimum is a placeholder
  shown before its first reading, so it counts as not reporting until it has shown it for an hour. Any other target
  below the minimum can be a preset's own: it is changed as usual, but never saved as a home value, since it couldn't
  be set again (a home preset that brings such a target is saved without it). A number that changed
  in the last 2 minutes can be a placeholder too, except at the moment of leaving.
  Without an away target, the home setpoint is still saved if the home preset is `none` or `manual` (others bring
  their own), and set again once the preset is back. A device can be a thermostat or a preset device, not both; in
  older settings where it is both, it goes by its preset and is put back with the thermostats. One moved from one
  list to the other during the trip keeps what was saved for it.
- An entity renamed during the trip keeps what was saved for it. If another device then takes the old id, and that id
  is the one in the settings, it gets the saved values.
- An away value is never saved as a home one. A climate device or number found during the trip with nothing saved, and
  already at its away value (say a thermostat paired again under another id), is left alone and named in a message, in
  the on-track check and on Home. Set to something else, that is saved and it is turned down again.
- A thermostat switched to cooling during the trip gets its home setpoint back, so it doesn't cool to the away one.
- Switches / automations / input booleans / fans to turn **off** while away; put back on Home.
- The same, **back with the presets** (e.g. a ventilation unit's own heater): saved and held off like the presets and
  put back at the same moment, so the unit doesn't blow cold air between that moment and your arrival. One chosen
  during the trip is saved and turned off at the next look if it is on; one already off is named in a message instead,
  because what it was at home can't be told. A switch can be in one of the two lists, not both; one moved between
  them during the trip keeps what was saved for it.
- Selects to set to an option while away (e.g. a motion-lighting integration's per-room mode), all of them or
  only those on a given option when you leave; put back on Home.
- Covers to close and keep closed (reopened → closed again + alert; checked every 15 minutes too, so one opened
  during a restart isn't missed).

## Clean before the return

On Away → Coming home, if a start (button, script or scene) is chosen, the switch is on, nobody is home and the
robot vacuum is docked: the chosen switches (its do not disturb) go off and the start is pressed. The job is kept
in the store and followed every minute, in any mode: not cleaning within 10 minutes, an error, or still cleaning
after 6 hours is an urgent message; 5 minutes without cleaning is finished. The switches go back however it ends.
A sensor that isn't reporting (a restart) says nothing about the clean. Motion alerts are ignored meanwhile. If
someone is still home when Coming home starts, the clean waits until everyone has been out for 10 minutes. A switch
that doesn't report for a day is given up on, with an urgent message.

## Alerts (Away and Coming home only)

| Alert | Trigger |
| --- | --- |
| Movement / door | Any configured motion or door sensor turns on. Ignored while the robot vacuum is away from its dock and for N min after it docks. After an alert, others are held for N min. Counted for the daily report. |
| Cold | Coldest configured temperature below threshold for 30 min. |
| Heat source fault | Any configured problem binary sensor on for 5 min. |
| Backup heater | A configured energy sensor increases (e.g. an electric backup heater). At most hourly. |
| Too hot | Any configured "too hot" temperature sensor above threshold for 15 min. |
| Power | Configured UPS status sensor reports on battery (`OB`, `LB` or "On Battery"; anything with `OL` or "Online" is on mains), or a power binary sensor turns off; and back. |
| Connectivity | Any configured connectivity binary sensor off for 15 min. |
| Cover | A configured cover opens; it is closed again. |
| Not reporting | Anything the alerts depend on is unavailable for 60 min. One message for all of them. |

The alerts for cold, too hot, faults and connectivity repeat every 3 hours while they last, and are tried again after
5 minutes if every notify service refused them, as is the message about devices that stopped reporting. The phone
app's notify service doesn't say so when it can't deliver (no internet, for example); there it is the repeat every
3 hours that gets through. A sensor that disappears is never an all clear.

Plus a **daily report** at a set time: temperature range, outdoor, heat source health, configured extras,
motion alerts since the last report, warm-up plan, open covers and devices not reporting.

## Lived-in lights (replay)

Lights and switches chosen in settings replay what they did **N days ago** (default 7), read from the
recorder's history through Home Assistant's history API (the recorder must keep more than N days; default 10).

- Every minute the integration works out each entity's state at `now − N days + shift` and changes only what
  differs (on/off; brightness differing by more than ~10 %; colour temperature differing by more than 200 K).
  A missed minute or a restart just catches up. A light that doesn't answer three times is tried every 15 minutes.
- It stops at the return time, or as soon as someone is home. Switched to Off or Preview while away, it turns off the
  lights it had turned on; so it does an hour after the return time if nobody has been seen arriving. One that doesn't
  answer is tried again every minute. One that has been off since, whoever did it, is no longer the replay's.
- A light unavailable for more than 5 minutes that day counts as switched off at the wall.
- `shift` is a random offset in ±M minutes, picked once per day, so the week doesn't repeat to the minute.
- Entities in an area carrying the configured label are skipped (switch a room out by labelling its area).
- A day spent away on this trip is skipped for one N days earlier, as far back as the recorder keeps; past
  that it replays the replay, which still looks like you.
- **A recorded day** replaces "N days ago" when `select.away_assistant_lived_in_lights_replay` says so.
  `select.away_assistant_record_a_lived_in_day` → Record tomorrow records the next day from midnight to midnight into its own
  store file, with brightness and colour (Home Assistant's recorder never keeps light attributes). A day is
  only used whole: leaving stops it, and a gap of more than 20 minutes (Home Assistant not running) drops it and
  keeps the previous one. Times are wall-clock times, so a clock change doesn't move the evening. Radio
  blips, motion lights flicking and lights tapped on and off are left out of the replay.
- `select.away_assistant_lived_in_lights` is **Off / Preview / On**. Preview logs what it would change without
  touching anything, for checking against reality.
- History is loaded per hour of replay (one recorder query per hour), not per minute.

## Pre-flight check

Button + sensor: configured covers open, configured appliance sensors mid-cycle, robot vacuum not docked,
batteries below 20 % (with an ignore list), and any configured sensor the alerts depend on being unavailable.

## Entities (one device, "Away Assistant")

select mode · datetime return · number away temperature · select warm-up mode · number warm-up hours ·
number presets back before return · select lived-in · select replay source · select recording · switch clean before
return · button pre-flight check · sensors: status, away since, warm-up start, presets back, recorded day, coldest,
warmest, pre-flight issues, motion alerts since report, time constant τ, heating rate `a` · binary sensor on track.

## Notifications

Configured legacy notify services (e.g. `notify.mobile_app_*`), all get every message; urgent ones are
high priority on Android (all of them, if chosen in the settings) and are also kept as a persistent notification. Every message is also written to
the logbook.

## Not in v0.1

Price-aware warm-up, its own sidebar panel, cameras, visitor schedules, per-room warm-up.
