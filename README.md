<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/olig89/away-assistant/main/custom_components/away_assistant/brand/dark_logo.png">
    <img alt="Away Assistant" src="https://raw.githubusercontent.com/olig89/away-assistant/main/custom_components/away_assistant/brand/logo.png" height="72">
  </picture>
</p>

<p align="center">
  <a href="https://my.home-assistant.io/redirect/marketplace_repository/?owner=olig89&repository=away-assistant&category=integration"><img alt="Home Assistant Marketplace, custom repository" src="https://img.shields.io/badge/HA%20Marketplace-custom-41BDF5"></a>
  <a href="https://github.com/olig89/away-assistant/releases"><img alt="Latest release" src="https://img.shields.io/github/v/release/olig89/away-assistant?color=D1495B"></a>
  <img alt="Home Assistant 2026.9 or later" src="https://img.shields.io/badge/Home%20Assistant-2026.9%2B-18BCF2">
  <a href="https://github.com/olig89/away-assistant/actions/workflows/tests.yml"><img alt="Tests" src="https://github.com/olig89/away-assistant/actions/workflows/tests.yml/badge.svg"></a>
</p>

One switch for "we're away" in Home Assistant. It turns the house down, watches it, makes it look lived-in,
warms it back up in time for your return, and tells you what it did.

## What it does

- **Mode:** `select.away_assistant_mode` is Home, Away or Coming home. Nothing else arms or disarms.
- **Away:** saves each thermostat's setpoint and sets the away temperature (never above a room's own
  setpoint); switches chosen climate devices to a preset (and a target temperature), sets chosen numbers to a
  value, turns chosen switches and automations off, sets chosen selects to an option (all of them, or only
  those on a given one); closes chosen covers; turns lights off. Everything but the lights and covers is
  saved first and put back later. You get a ✓/✗ report of each step, read back from the devices.
- **Warm-up:** fixed hours before the return, or **calculated** from a model of your house:
  `dT/dt = a − (T − T_out)/τ`. The time constant τ is measured from the cooling while you're away, the heating
  rate `a` from each warm-up, and the hourly forecast gives the outdoor temperature. The room with the largest
  shortfall decides the start. An on-track check before the return lists any room that's behind.
- **As warm as it usually is:** the goal is what each room usually reads, learned while you're home, not just its
  setpoint. You're told how warm to expect the house, whether a longer warm-up would help, and if no heat is
  arriving. If you move your return during the warm-up, the heating is turned down again when that is worth it.
- **Ventilation later than the heating:** presets, their target, the numbers and the switches chosen to go with
  them (a ventilation unit's own electric heater, for example) can go back a set number of hours before the
  return instead of with the warm-up, so that heater doesn't help warm an empty house. Coming home early puts
  them back at once. If a unit's holiday timer runs out while you're away, its preset is set again.
- **Clean before the return:** when the warm-up starts and nobody is home, press a button or run a script that
  starts the robot vacuum, with its do not disturb off for the duration. You're told when it starts, finishes
  or fails.
- **Alerts** (only while away): movement and doors (ignoring the robot vacuum, held after each alert), too
  cold, heat-source faults, an electric backup heater using energy, too hot, power cuts (UPS), connectivity,
  covers opening, sensors that stop reporting. Alerts that matter are repeated while they last. A daily "house is
  fine" report, which says so when it isn't, or can't tell.
- **Lived-in lights:** replays what chosen lights and switches did N days ago (default 7) from the recorder's
  history, or **a day you recorded**. Off, Preview (logs what it would do) or On. Rooms are switched out by
  labelling their area.
- **Record a lived-in day:** choose Record tomorrow, and the whole of the next day is kept in the integration's
  own store with each light's brightness and colour, which Home Assistant's recorder doesn't keep. It is
  replayed every day you're away, moved by a few minutes each day. `away_assistant.import_day` takes a day
  recorded elsewhere.
- **Arrivals:** during Coming home a phone at home for 10 min switches to Home; during Away it only asks, with
  a "We're home" button on the notification.
- **Pre-flight check:** open covers, appliances mid-cycle, the vacuum out, low batteries, sensors not reporting,
  no return time.

It is built to run unattended: the mode and everything to put back live in its own store, written before any
device is changed; a restart never re-runs a mode; everything is checked every minute, so a missed moment or a
restart just catches up; failed restores are retried every 15 minutes.

## Install

[Open Away Assistant in your Home Assistant Marketplace](https://my.home-assistant.io/redirect/marketplace_repository/?owner=olig89&repository=away-assistant&category=integration) → download → restart Home Assistant →
Settings → Devices & services → Add integration → Away Assistant. Before Home Assistant 2026.11, add
`https://github.com/olig89/away-assistant` in HACS → three dots → Custom repositories (Integration) instead.

Every setting is optional and can be changed later. Start with Lived-in lights on **Preview** and check the
logbook before switching it **On**.

## Good to know

- Don't delete and re-add the integration while Away: removing it deletes its store, including the home
  setpoints it would put back.

- A thermostat that is cooling, or can choose to, is left as it is while you're away: turning it down would run the
  air conditioning.

## Requirements

- A Home Assistant that uses °C. One that uses °F is refused, because the away temperature isn't converted yet.
- Home Assistant 2026.9 or later, with the recorder keeping more days than the replay window (default 10).
- Notifications use legacy notify services such as `notify.mobile_app_<phone>`.

## Design

See [docs/design.md](docs/design.md).

## Development

Decisions live in `custom_components/away_assistant/core/` with no Home Assistant imports and are unit-tested;
`manager.py` runs them inside Home Assistant. `pip install -r requirements_test.txt && pytest`.

## More integrations

Part of a small family of Home Assistant integrations, built the same way and made to work together: see them all at [olivergill.com/home-assistant](https://olivergill.com/home-assistant/).
