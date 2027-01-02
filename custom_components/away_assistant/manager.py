"""The Away Assistant at runtime: modes, what to save and put back, alerts, reports, warm-up and replay.

Decisions come from ``core/``; this module reads states, calls services and keeps the store.

Rules that keep it safe unattended:

- The store is the only source of truth for the mode and for everything that must be put back. It is written
  (not delayed) before any device is changed.
- Starting up never runs a mode's actions; it only resumes watching.
- Everything is level-based and checked every minute (warm-up due, setpoints right, report sent, arrivals,
  alert durations), so a restart or a missed moment just catches up.
- Putting things back is retried until it works, from what is in the store, not from the current settings.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
import logging
import secrets
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.components.logbook import async_log_entry
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfTemperature
from homeassistant.core import CALLBACK_TYPE, Context, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    ARMED,
    ARRIVED_FOR_MIN,
    BACKUP_ALERT_EVERY_MIN,
    BOTH_OUT_HOURS,
    COLD_FOR_MIN,
    CONF_APPLIANCES,
    CONF_BACKUP_ENERGY,
    CONF_BATTERY_IGNORE,
    CONF_CLEAN_SENSOR,
    CONF_CLEAN_START,
    CONF_CLEAN_SWITCHES,
    CONF_COLD,
    CONF_CONNECTIVITY,
    CONF_COVERS,
    CONF_DOORS,
    CONF_FAULTS,
    CONF_HEATING_KIND,
    CONF_HIGH_PRIORITY,
    CONF_HOLD,
    CONF_HOT,
    CONF_HOT_SENSORS,
    CONF_LIGHTS_OFF,
    CONF_MARGIN_HOURS,
    CONF_MIN_HOURS,
    CONF_MOTION,
    CONF_NOTIFY,
    CONF_NUMBERS,
    CONF_NUMBER_VALUE,
    CONF_ON_TRACK_HOURS,
    CONF_ON_TRACK_TOLERANCE,
    CONF_OUTDOOR,
    CONF_PERSONS,
    CONF_POWER,
    CONF_PRESET,
    CONF_PRESET_CLIMATES,
    CONF_PRESET_SWITCHES,
    CONF_PRESET_TEMPERATURE,
    CONF_RATE_GUESS,
    CONF_REPLAY,
    CONF_REPLAY_DAYS,
    CONF_REPLAY_SHIFT,
    CONF_REPORT_EXTRAS,
    CONF_REPORT_TIME,
    CONF_SELECTS,
    CONF_SELECT_FROM,
    CONF_SELECT_OPTION,
    CONF_SKIP_LABEL,
    CONF_SWITCHES_OFF,
    CONF_TAU_GUESS,
    CONF_TEMP_SENSORS,
    CONF_THERMOSTATS,
    CONF_VACUUM,
    CONF_VACUUM_QUIET,
    CONF_WEATHER,
    CONNECTIVITY_FOR_MIN,
    DEFAULT_AWAY_TEMP,
    DEFAULT_PRESET_HOURS,
    DEFAULT_WARMUP_HOURS,
    DOMAIN,
    FAULT_FOR_MIN,
    HOT_FOR_MIN,
    LIVED_IN_OFF,
    LIVED_IN_ON,
    LIVED_IN_PREVIEW,
    MODE_AWAY,
    MODE_COMING_HOME,
    MODE_HOME,
    NAME,
    PLAN_EVERY_MIN,
    RECORD_OFF,
    RECORD_TODAY,
    RECORD_TOMORROW,
    SIGNAL_UPDATE,
    SOURCE_DAYS_AGO,
    SOURCE_RECORDED,
    STORAGE_VERSION,
    S_ALERTS,
    S_AWAY,
    S_BASICS,
    S_HEATING,
    S_LIVED_IN,
    S_RETURN,
    WARMUP_FIXED,
    setting,
)
from .core import checks, clean, comfort, day as day_core, messages, warmup
from .core.messages import Step
from .core.replay import Action, Actual, Change, day_shift, plan_actions, replay_moment, shift_day_key, state_at
from .history import async_load_timelines, light_level, recorder_keep_days

_LOGGER = logging.getLogger(__name__)

CELSIUS_ONLY = "Away Assistant works in °C only for now, so it can't turn down a house that uses °F"

UNAVAILABLE = (STATE_UNAVAILABLE, STATE_UNKNOWN)
MAX_SAMPLES = 24 * 21
STARTUP_GRACE = timedelta(minutes=5)
SEEN_AWAY_FOR = timedelta(minutes=30)
VERIFY_FOR_S = 45
VERIFY_EVERY_S = 5
VACUUM_MAX_QUIET = timedelta(minutes=90)
UNAVAILABLE_ALERT_MIN = 60
REMIND_EVERY = timedelta(hours=3)  # an urgent alert whose cause lasts; phones don't report a failed delivery
# No notify service accepted the alert: try again. The phone app's service accepts a message it then can't deliver,
# so for phones it is REMIND_EVERY that repeats it.
RESEND_AFTER = timedelta(minutes=5)
LATE_AFTER = timedelta(hours=1)
CLEAN_ALL_OUT = timedelta(minutes=10)
CLEAN_RESTORE_FOR = timedelta(days=1)
COLD_CLEAR_K = 0.5
OWN_SETPOINT = ("none", "manual")  # on these the setpoint is the user's; any other preset brings its own
BACKUP_MIN_KWH = 0.3
COVER_RETRIES_PER_DAY = 3
COVER_CLOSES_IN = timedelta(minutes=5)  # some say "open" until they are shut
PLACEHOLDER_FOR = timedelta(hours=1)  # shown for longer, a setpoint of 0 is the device's own
SETTLED = timedelta(minutes=2)  # after a restart a number or switch can show a placeholder for a moment
REPLAY_PAUSE = timedelta(minutes=60)
REPLAY_GIVE_UP = 3
ACTION_HOME = "AWAY_ASSISTANT_HOME"
CALL_TIMEOUT_S = 30
DEFAULT_TOLERANCE = 0.25
# After a trip the house is still catching up: what it reads then isn't its usual temperature.
USUAL_AFTER = timedelta(hours=48)
RETURN_SETTLED = timedelta(minutes=2)  # a date and a time are often set one after the other
TURN_DOWN_AGAIN = timedelta(hours=72)  # less time than this at the away temperature saves next to nothing
PROGRESS_EVERY_H = 12
NO_HEAT_AFTER_H = 6
NO_HEAT_RISE_K = 0.2
TELL_AGAIN_K = 0.5
RECORD_LATEST_START = timedelta(minutes=5)
RECORD_MAX_GAP = timedelta(minutes=20)  # a longer gap leaves too much of the day unknown
PRESS = {"button": "press", "input_button": "press", "script": "turn_on", "scene": "turn_on"}
SAVED_KINDS = ("setpoints", "presets", "preset_temperatures", "numbers", "preset_switches", "switches", "selects")


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _seconds(at: datetime) -> float:
    """Wall-clock seconds since midnight."""
    return at.hour * 3600 + at.minute * 60 + at.second + at.microsecond / 1e6


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _parse(value: str | None) -> datetime | None:
    return dt_util.parse_datetime(value) if value else None


@dataclass(frozen=True)
class Arrival:
    """How warm the house will be at the return, on average and per room (by name)."""

    expected: float
    below: float  # under the usual temperature (the setpoint for a room whose usual one isn't known)
    short: float  # under what an empty house can reach
    usual: bool  # most rooms' usual temperatures are known
    rooms: dict[str, float]
    hours_needed: int | None  # a warm-up this long would do; only while Away


class AwayAssistant:
    """One per config entry (there is only ever one)."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.data: dict[str, Any] = {}
        # The recorded day lives in its own file: it is big, and the main store is written often.
        self.day_store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.day")
        self.days: dict[str, Any] = {}
        self._days_changed = False
        self._day_timelines: dict[str, list[Change]] | None = None
        self._recording_resumed = False
        self._unsubs: list[CALLBACK_TYPE] = []
        self._busy = asyncio.Lock()
        self._stopped = False
        self._started = dt_util.utcnow()
        self._timelines: dict[str, list[Change]] = {}
        self._timeline_window: tuple[datetime, datetime] | None = None
        self._loading_history = False
        self._our_contexts: list[str] = []
        self._paused_until: dict[str, datetime] = {}
        self._told_to_close: dict[str, datetime] = {}
        self._zero_since: dict[str, datetime] = {}
        self._attempts: dict[str, tuple[Action, int]] = {}
        self._last_preview: list[str] = []
        self.plan: warmup.Plan | None = None
        self.plan_outdoor: float | None = None
        self.last_replay: list[str] = []
        self.preflight: list[str] = []

    # ----------------------------------------------------------------- settings

    def opt(self, section: str, key: str) -> Any:
        return setting(self.entry.options, section, key)

    def entities(self, section: str, key: str) -> list[str]:
        value = self.opt(section, key)
        if not value:
            return []
        return [value] if isinstance(value, str) else list(value)

    # ----------------------------------------------------------------- stored state

    @property
    def mode(self) -> str:
        return self.data.get("mode", MODE_HOME)

    @property
    def armed(self) -> bool:
        return self.mode in ARMED

    @property
    def return_at(self) -> datetime | None:
        return _parse(self.data.get("return_at"))

    @property
    def away_since(self) -> datetime | None:
        return _parse(self.data.get("away_since"))

    @property
    def away_temperature(self) -> float:
        return float(self.data.get("away_temperature", DEFAULT_AWAY_TEMP))

    @property
    def warmup_hours(self) -> float:
        return float(self.data.get("warmup_hours", DEFAULT_WARMUP_HOURS))

    @property
    def warmup_mode(self) -> str:
        return self.data.get("warmup_mode", WARMUP_FIXED)

    @property
    def lived_in(self) -> str:
        return self.data.get("lived_in", LIVED_IN_OFF)

    @property
    def preset_hours(self) -> float:
        """Hours before the return when the presets go back; 0 means together with the warm-up."""
        return float(self.data.get("preset_hours", DEFAULT_PRESET_HOURS))

    @property
    def clean_before_return(self) -> bool:
        return bool(self.data.get("clean_before_return", True))

    @property
    def recording(self) -> str:
        return self.data.get("recording", RECORD_OFF)

    @property
    def recorded_day(self) -> str | None:
        return (self.days.get("replay") or {}).get("day")

    @property
    def replay_source(self) -> str:
        return self.data.get("replay_source", SOURCE_DAYS_AGO)

    @property
    def tau(self) -> float | None:
        return self.data.get("tau")

    @property
    def rate(self) -> float | None:
        return self.data.get("rate")

    @property
    def motion_alerts(self) -> int:
        return int(self.data.get("motion_alerts", 0))

    @property
    def on_track(self) -> bool | None:
        return self.data.get("on_track")

    @property
    def saved(self) -> dict[str, dict[str, Any]]:
        saved = self.data.setdefault("saved", {})
        for kind in SAVED_KINDS:
            saved.setdefault(kind, {})
        return saved

    def _stamps(self, key: str) -> dict[str, str]:
        return self.data.setdefault(key, {})

    async def async_save(self) -> None:
        if self._stopped:
            return
        await self.store.async_save(self.data)
        async_dispatcher_send(self.hass, f"{SIGNAL_UPDATE}_{self.entry.entry_id}")

    @callback
    def changed(self) -> None:
        if self._stopped:
            return  # a reload has handed over to a new manager: never write over its store
        self.store.async_delay_save(lambda: self.data, 1)
        async_dispatcher_send(self.hass, f"{SIGNAL_UPDATE}_{self.entry.entry_id}")

    # ----------------------------------------------------------------- lifecycle

    async def async_start(self) -> None:
        """Load the store and resume watching. Never runs a mode's actions."""
        self.data = await self.store.async_load() or {}
        self.data.setdefault("seed", secrets.token_hex(4))
        self.days = await self.day_store.async_load() or {}
        hass = self.hass
        self._unsubs.append(async_track_time_interval(hass, self._async_tick, timedelta(minutes=1)))
        trigger = self.entities(S_ALERTS, CONF_MOTION) + self.entities(S_ALERTS, CONF_DOORS)
        if trigger:
            self._unsubs.append(async_track_state_change_event(hass, trigger, self._on_intrusion))
        if energy := self.opt(S_ALERTS, CONF_BACKUP_ENERGY):
            self._unsubs.append(async_track_state_change_event(hass, [energy], self._on_backup_energy))
        if vacuum := self.opt(S_ALERTS, CONF_VACUUM):
            self._follow_vacuum(self._state(vacuum))
            self._unsubs.append(async_track_state_change_event(hass, [vacuum], self._on_vacuum))
        if power := self.opt(S_ALERTS, CONF_POWER):
            self._unsubs.append(async_track_state_change_event(hass, [power], self._on_power))
        if covers := self.entities(S_AWAY, CONF_COVERS):
            self._unsubs.append(async_track_state_change_event(hass, covers, self._on_cover))
        if replay := self.entities(S_LIVED_IN, CONF_REPLAY):
            self._unsubs.append(async_track_state_change_event(hass, replay, self._on_replay_entity))
            self._unsubs.append(async_track_state_change_event(hass, replay, self._on_record))
        self._unsubs.append(hass.bus.async_listen("mobile_app_notification_action", self._on_phone_action))
        self._unsubs.append(hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._on_renamed))
        if self.armed and not hass.is_running:  # a real restart, not a settings reload

            async def _restarted(_hass: HomeAssistant) -> None:
                await self.async_notify(
                    f"{NAME}: Home Assistant restarted",
                    f"Still on {self.mode.replace('_', ' ')}. Back {messages.when(self._local(self.return_at))}.",
                    tag="away-restart",
                )

            self._unsubs.append(async_at_started(hass, _restarted))
        if self.armed and not self.celsius and self.data.get("fahrenheit_told") != self.data.get("away_since"):
            self._unsubs.append(async_at_started(hass, self._tell_fahrenheit))
        self.changed()

    async def _tell_fahrenheit(self, _hass: HomeAssistant) -> None:
        """Went away on a version that didn't refuse °F yet."""
        self.data["fahrenheit_told"] = self.data.get("away_since")
        await self.async_notify(
            f"{NAME}: check your heating",
            "This house uses °F, and Away Assistant works in °C only. The away temperature was sent as if it were °F, so "
            "the rooms may be turned down as far as they go. Switch it to Home to put your own settings back.",
            urgent=True,
            tag="away-fahrenheit",
        )
        await self.async_save()

    @callback
    def _on_renamed(self, event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        """An entity got another id during the trip: what is kept to put back goes with it. If another device then
        takes the old id, which is still the one in the settings, it gets it back."""
        new = event.data["entity_id"]
        learned = self.data.get("usual_days", {})
        if (was := event.data.get("old_entity_id")) in learned:
            learned[new] = learned.pop(was)
        renamed = self.data.get("renamed", {})
        if old := event.data.get("old_entity_id"):
            if self._moved(old, new):
                renamed = {k: new if v == old else v for k, v in renamed.items()} | {old: new}
                self.data["renamed"] = {k: v for k, v in renamed.items() if k != v}
        elif event.data["action"] != "create":
            return
        was = self.data.get("renamed", {}).get(new)
        if was and {new, was} & self._chosen() == {new} and not any(new in kind for kind in self._kept()):
            self._moved(was, new)
            self.data["renamed"].pop(new)

    def _kept(self) -> list[dict[str, Any]]:
        job = self.data.get("clean") or {}
        return [*self.saved.values(), self.data.get("home_setpoints", {}), job.get("switches", {})]

    def _moved(self, old: str, new: str) -> bool:
        kinds = [kind for kind in self._kept() if old in kind]
        for kind in kinds:
            value = kind.pop(old)
            kind.setdefault(new, value)  # what is already kept under that id was saved first
        if kinds:
            self.data.get("home_unknown", {}).pop(new, None)
            self.log(f"What to put back for {old} is now kept for {new}. Check that the settings name the right one")
            self.changed()
        return bool(kinds)

    def _chosen(self) -> set[str]:
        """Everything in the settings that is put back after a trip."""
        return {
            *self.entities(S_HEATING, CONF_THERMOSTATS),
            *self.entities(S_AWAY, CONF_PRESET_CLIMATES),
            *self.entities(S_AWAY, CONF_NUMBERS),
            *self.entities(S_AWAY, CONF_PRESET_SWITCHES),
            *self.entities(S_AWAY, CONF_SWITCHES_OFF),
            *self.entities(S_AWAY, CONF_SELECTS),
        }

    async def async_stop(self) -> None:
        """Stop watching, let a running mode change finish (briefly), and write the store one last time."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        try:
            async with asyncio.timeout(60):
                await self._busy.acquire()
                self._busy.release()
        except TimeoutError:
            _LOGGER.warning("A mode change was still running when the Away Assistant stopped")
        await self.store.async_save(self.data)  # also cancels any pending delayed write
        if self.days or self._days_changed:  # an emptied one too: it cancels the pending delayed write
            await self.day_store.async_save(self.days)
        self._stopped = True

    @callback
    def _task(self, coro: Any) -> None:
        """Run in the background, tied to the config entry (cancelled on unload)."""
        if self._stopped:
            coro.close()
            return
        self.entry.async_create_background_task(self.hass, coro, f"{DOMAIN}_task")

    def _local(self, dt: datetime | None) -> datetime | None:
        return dt_util.as_local(dt) if dt else None

    # ----------------------------------------------------------------- notify

    async def async_notify(
        self,
        title: str,
        message: str,
        *,
        urgent: bool = False,
        tag: str = "away-assistant",
        actions: list[dict[str, str]] | None = None,
    ) -> bool:
        """Every message: all configured notify services, the logbook, and (urgent) a persistent notification.
        False if there are notify services and every one of them failed."""
        high = urgent or bool(self.opt(S_BASICS, CONF_HIGH_PRIORITY))
        data: dict[str, Any] = {
            "channel": NAME,
            "notification_icon": "mdi:bag-suitcase",
            "tag": tag,
            "ttl": 86400,  # wait a day for a phone that is off or in flight (0 would drop the message)
            "priority": "high" if high else "normal",
            "importance": "high" if high else "default",
        }
        if actions:
            data["actions"] = actions
        services = self.entities(S_BASICS, CONF_NOTIFY)
        failed = 0
        for service in services:
            name = service.removeprefix("notify.")
            try:
                async with asyncio.timeout(CALL_TIMEOUT_S):
                    await self.hass.services.async_call(
                        "notify", name, {"title": title, "message": message, "data": data}, blocking=True
                    )
            except Exception:  # noqa: BLE001 - one phone failing must not stop the rest
                failed += 1
                _LOGGER.warning("Could not send to notify.%s", name, exc_info=True)
        self.log(f"{title}: {message.replace(chr(10), ' · ')}")
        if urgent:
            persistent_notification.async_create(self.hass, message, title, f"{DOMAIN}_{tag}")
        return not services or failed < len(services)

    @callback
    def log(self, message: str) -> None:
        async_log_entry(self.hass, NAME, message, DOMAIN, self.mode_entity_id)

    @property
    def mode_entity_id(self) -> str | None:
        return er.async_get(self.hass).async_get_entity_id("select", DOMAIN, f"{self.entry.entry_id}_mode")

    @callback
    def _on_phone_action(self, event: Event) -> None:
        if event.data.get("action") == ACTION_HOME and self.armed:
            self.log("'We're home' tapped on a phone")
            self._task(self.async_set_mode(MODE_HOME))

    # ----------------------------------------------------------------- reading the house

    def _state(self, entity_id: str) -> State | None:
        return self.hass.states.get(entity_id)

    def _area(self, entity_id: str) -> ar.AreaEntry | None:
        """The entity's own area, else its device's."""
        entry = er.async_get(self.hass).async_get(entity_id)
        area_id = entry.area_id if entry else None
        if area_id is None and entry and entry.device_id:
            device = dr.async_get(self.hass).async_get(entry.device_id)
            area_id = device.area_id if device else None
        return ar.async_get(self.hass).async_get_area(area_id) if area_id else None

    def _name(self, entity_id: str) -> str:
        """The name to show a person, with the area in front unless the name already says it: many devices call
        their entities just "Temperature" or "Motion". For showing only, never a key: names aren't unique."""
        state = self._state(entity_id)
        if state is None:
            return entity_id
        area = self._area(entity_id)
        if area and area.name.casefold() not in state.name.casefold():
            return f"{area.name} {state.name}"
        return state.name

    def room_temperatures(self) -> dict[str, float]:
        """Indoor temperatures by entity id: the configured sensors, else the thermostats' own readings."""
        out: dict[str, float] = {}
        sensors = self.entities(S_HEATING, CONF_TEMP_SENSORS)
        if sensors:
            for entity_id in sensors:
                state = self._state(entity_id)
                if state and (value := _float(state.state)) is not None:
                    out[entity_id] = value
            return out
        for entity_id in self.entities(S_HEATING, CONF_THERMOSTATS):
            state = self._state(entity_id)
            if state and (value := _float(state.attributes.get("current_temperature"))) is not None:
                out[entity_id] = value
        return out

    def coldest(self) -> float | None:
        temps = self.room_temperatures()
        return min(temps.values()) if temps else None

    def coldest_text(self) -> str:
        temps = self.room_temperatures()
        if not temps:
            return "?"
        entity_id = min(temps, key=temps.__getitem__)
        return f"{temps[entity_id]:.1f} °C ({self._name(entity_id)})"

    def warmest(self) -> float | None:
        temps = self.room_temperatures()
        return max(temps.values()) if temps else None

    def indoor_mean(self) -> float | None:
        temps = list(self.room_temperatures().values())
        return sum(temps) / len(temps) if temps else None

    def outdoor_now(self) -> float | None:
        if sensor := self.opt(S_HEATING, CONF_OUTDOOR):
            state = self._state(sensor)
            if state and (value := _float(state.state)) is not None:
                return value
        if weather := self.opt(S_HEATING, CONF_WEATHER):
            state = self._state(weather)
            if state:
                return _float(state.attributes.get("temperature"))
        return None

    def anyone_home(self) -> bool:
        """Someone has come back: a configured person at home who was seen away during this trip."""
        seen_away = self.data.get("seen_away", {})
        return any(
            (s := self._state(p)) and s.state == "home" and p in seen_away for p in self.entities(S_BASICS, CONF_PERSONS)
        )

    def _extras_lines(self) -> list[str]:
        """The configured extra readings, and what each preset device is on."""
        lines = []
        for entity_id in self.entities(S_ALERTS, CONF_REPORT_EXTRAS):
            if state := self._state(entity_id):
                unit = state.attributes.get("unit_of_measurement") or ""
                lines.append(f"{self._name(state.entity_id)}: {state.state}{(' ' + unit) if unit else ''}")
        for entity_id in self.entities(S_AWAY, CONF_PRESET_CLIMATES):
            if state := self._state(entity_id):
                lines.append(f"{self._name(state.entity_id)}: {state.attributes.get('preset_mode') or state.state}")
        return lines

    def _with_extras(self, message: str) -> str:
        return "\n".join([message, *self._extras_lines()])

    # ----------------------------------------------------------------- runtime settings (entities)

    async def async_set_value(self, key: str, value: Any) -> None:
        if key == "away_temperature" and self.armed:
            self.data.setdefault("away_temperatures", []).append(self.away_temperature)
        was = self.data.get(key)
        self.data[key] = value
        if key == "lived_in" and value != LIVED_IN_ON:
            self._task(self._replay_lights_off())
        if key == "away_temperature":
            self.data["samples"] = []  # they were measured against the old one
        if key in ("return_at", "warmup_mode", "warmup_hours"):
            self.data.pop("warmed_up_for", None)
        if key == "lived_in":
            self._attempts.clear()
        if key == "return_at":
            if self.mode == MODE_COMING_HOME:
                before = self.data.get("return_moved", {}).get("from", was)
                self.data["return_moved"] = {"from": before, "at": _iso(dt_util.now())}
            self.data.pop("on_track_for", None)
            self.data.pop("return_passed_for", None)
        await self.async_save()
        if key in ("return_at", "warmup_mode", "warmup_hours") and self.mode == MODE_AWAY:
            await self.async_plan()
        if key == "away_temperature":
            async with self._busy:
                if self.mode == MODE_AWAY:
                    await self._reconcile_away_setpoints()

    # ----------------------------------------------------------------- modes

    async def async_set_mode(self, mode: str, *, still: Callable[[], bool] | None = None) -> None:
        """Change the mode. The mode only ever changes while ``_busy`` is held, and so does everything that
        turns the house down or puts it back. ``still`` is asked once it is held: an automatic change may have
        been overtaken by a person."""
        if mode == MODE_AWAY and not self.celsius:
            raise ServiceValidationError(CELSIUS_ONLY)
        async with self._busy:
            old = self.mode
            if mode == old or (still is not None and not still()):
                return
            self.data["mode"] = mode
            await self.async_save()
            self.log(f"Mode {old} → {mode}")
            if mode == MODE_AWAY:
                await self._async_go_away(old)
            elif mode == MODE_COMING_HOME:
                await self._async_warm_up(report=True)
                await self._start_clean()
            else:
                await self._async_welcome_home()
            await self.async_save()

    async def _call(self, domain: str, service: str, data: dict[str, Any]) -> bool:
        context = Context()
        self._our_contexts = [*self._our_contexts[-200:], context.id]
        try:
            async with asyncio.timeout(CALL_TIMEOUT_S):
                await self.hass.services.async_call(domain, service, data, blocking=True, context=context)
        except Exception:  # noqa: BLE001 - keep going; the report shows what didn't take
            _LOGGER.warning("%s.%s failed for %s", domain, service, data.get(ATTR_ENTITY_ID), exc_info=True)
            return False
        return True

    async def _set_number(self, entity_id: str, value: float) -> bool:
        """``number`` and ``input_number`` each have their own set_value service."""
        return await self._call(entity_id.split(".", 1)[0], "set_value", {ATTR_ENTITY_ID: entity_id, "value": value})

    def _number_at(self, entity_id: str, value: float | None) -> bool:
        now = _float(s.state) if (s := self._state(entity_id)) else None
        return now is not None and value is not None and abs(now - value) < 1e-6

    async def _select(self, entity_id: str, option: str) -> bool:
        """``select`` and ``input_select`` each have their own select_option service."""
        domain = entity_id.split(".", 1)[0]
        return await self._call(domain, "select_option", {ATTR_ENTITY_ID: entity_id, "option": option})

    @property
    def celsius(self) -> bool:
        return self.hass.config.units.temperature_unit == UnitOfTemperature.CELSIUS

    @staticmethod
    def _cools(state: State) -> bool:
        """Cooling, or free to: turning its setpoint down would run the air conditioning for the whole trip."""
        if state.state == "cool":
            return True
        return state.state in ("auto", "heat_cool") and "cool" in (state.attributes.get("hvac_modes") or [])

    def _usable(self, entity_id: str) -> State | None:
        state = self._state(entity_id)
        return state if state and state.state not in UNAVAILABLE else None

    def _climate(self, entity_id: str, *, saving: bool = False) -> State | None:
        """The state of a climate that really reports. Some show a placeholder for a while after a restart, a
        setpoint of 0: not to be taken as put back, and a command sent now would be lost. Any other setpoint below
        the device's minimum, and a 0 that stays, is a preset's own. For ``saving`` that one is no use either: it
        couldn't be set again."""
        state = self._usable(entity_id)
        if state is None:
            return None
        target = _float(state.attributes.get("temperature"))
        low = _float(state.attributes.get("min_temp"))
        if target is None or target > 0:
            self._zero_since.pop(entity_id, None)
        if target is None or low is None or target >= low:
            return state
        real = target > 0 or dt_util.utcnow() - self._zero_since.setdefault(entity_id, dt_util.utcnow()) >= PLACEHOLDER_FOR
        return state if real and not saving else None

    def _left_alone(self, entity_id: str, state: State | None) -> bool:
        """A thermostat that wasn't turned down because it can cool: it has nothing to warm up from."""
        kept = (self.saved["setpoints"], self.saved["preset_temperatures"], self.data.get("home_setpoints", {}))
        return state is not None and self._cools(state) and not any(entity_id in k for k in kept)

    def _tolerance(self, entity_id: str) -> float:
        state = self._state(entity_id)
        step = _float(state.attributes.get("target_temp_step")) if state else None
        return max(step / 2, DEFAULT_TOLERANCE) if step else DEFAULT_TOLERANCE

    def _at(self, entity_id: str, target: float | None) -> bool:
        """Is the thermostat's setpoint ``target`` (within half its step)?"""
        state = self._state(entity_id)
        now = _float(state.attributes.get("temperature")) if state else None
        return now is not None and target is not None and abs(now - target) <= self._tolerance(entity_id) + 1e-9

    def _away_target(self, entity_id: str, away: float | None = None) -> float | None:
        """The away setpoint for one thermostat: the away temperature, never above its home setpoint, within
        what the thermostat accepts."""
        state = self._state(entity_id)
        home = self.saved["setpoints"].get(entity_id)
        away = self.away_temperature if away is None else away
        target = away if home is None else min(away, home)
        if state:
            low = _float(state.attributes.get("min_temp"))
            high = _float(state.attributes.get("max_temp"))
            if low is not None:
                target = max(target, low)
            if high is not None:
                target = min(target, high)
        return target

    def _already_down(self, entity_id: str, value: Any, *, at_away: bool) -> bool:
        """Found during the trip with nothing saved, and turned down already: perhaps by us, under another id. What it
        was at home can't be told from that, so an away value is never saved as the home one. It stays unknown until
        someone sets it to something else."""
        unknown = self.data.setdefault("home_unknown", {})
        if at_away or unknown.get(entity_id) == value:
            unknown[entity_id] = value
            return True
        unknown.pop(entity_id, None)
        return False

    def _home_setpoint(self, entity_id: str, now: float) -> float | None:
        """What to save for a thermostat found during the trip with nothing saved, if that can be told."""
        used = (self.away_temperature, *self.data.get("away_temperatures", []))
        at_away = any(self._at(entity_id, self._away_target(entity_id, away)) for away in used)
        known = self.data.get("home_setpoints", {}).get(entity_id)
        if at_away and known is not None:
            return known
        return None if self._already_down(entity_id, now, at_away=at_away) else now

    def _home_unknown(self) -> list[str]:
        """The chosen devices that still stand as they were found, already turned down."""
        chosen, out = self._chosen(), []
        for entity_id, value in self.data.get("home_unknown", {}).items():
            state = self._usable(entity_id)
            attrs = state.attributes if state else {}
            now = [attrs.get("temperature"), attrs.get("preset_mode"), _float(state.state) if state else None]
            if state and entity_id in self.entities(S_AWAY, CONF_PRESET_SWITCHES):
                now = [state.state]
            if entity_id in chosen and (state is None or value in now):
                out.append(entity_id)
        return out

    async def _tell_unknown(self) -> None:
        unknown = self._home_unknown()
        told = self.data.get("home_unknown_told", [])
        if not set(unknown) - set(told):
            return
        message = (
            f"Already turned down when first seen on this trip: {', '.join(self._name(e) for e in unknown)}. {NAME} "
            "can't tell what to put back. Set what you want at home: it is saved, and turned down again until you return."
        )
        if gone := [f"{e} ({v})" for kind in ("setpoints", "presets") for e, v in self.saved[kind].items() if e not in self._chosen()]:
            message += f"\nStill saved, but not in the settings any more: {', '.join(gone)}."
        if await self.async_notify(f"{NAME}: home setting not known", message, tag="away-unknown"):
            self.data["home_unknown_told"] = unknown
        await self.async_save()

    async def _set_away_setpoint(self, entity_id: str) -> None:
        target = self._away_target(entity_id)
        if target is not None:
            await self._call("climate", "set_temperature", {ATTR_ENTITY_ID: entity_id, "temperature": target})

    async def _async_go_away(self, old: str) -> None:
        found = await self.async_preflight(send=False)
        saved = self.saved
        thermostats = self.entities(S_HEATING, CONF_THERMOSTATS)
        unsaved: list[str] = []
        cooling = [t for t in thermostats if t not in saved["setpoints"] and (s := self._state(t)) and self._cools(s)]
        # One chosen in both lists goes by its preset: two away temperatures would fight over it.
        by_preset = self.entities(S_AWAY, CONF_PRESET_CLIMATES)
        thermostats = [t for t in thermostats if t not in cooling and t not in by_preset]

        # Save only what isn't saved yet: going Away again from Coming home must never store away values as
        # the home ones. Unavailable entities aren't saved (and are named in the report).
        for entity_id in thermostats:
            state = self._climate(entity_id, saving=True)
            target = _float(state.attributes.get("temperature")) if state else None
            if entity_id in saved["setpoints"]:
                continue
            if target is None:
                unsaved.append(self._name(entity_id))
            elif old == MODE_HOME or (target := self._home_setpoint(entity_id, target)) is not None:
                saved["setpoints"][entity_id] = target
        unsaved += self._save_presets(leaving=True)[0]
        for entity_id in self.entities(S_AWAY, CONF_SWITCHES_OFF):
            state = self._state(entity_id)
            if entity_id in saved["preset_switches"]:  # moved to this list during the trip
                saved["switches"].setdefault(entity_id, saved["preset_switches"].pop(entity_id))
            if entity_id in saved["switches"]:
                continue
            if state is None or state.state in UNAVAILABLE:
                unsaved.append(self._name(entity_id))
            else:
                saved["switches"][entity_id] = state.state
        option = self.opt(S_AWAY, CONF_SELECT_OPTION)
        only_from = self.opt(S_AWAY, CONF_SELECT_FROM)
        for entity_id in self.entities(S_AWAY, CONF_SELECTS) if option else ():
            state = self._state(entity_id)
            if entity_id in saved["selects"]:
                continue
            if state is None or state.state in UNAVAILABLE:
                unsaved.append(self._name(entity_id))
            elif not only_from or state.state == only_from:
                saved["selects"][entity_id] = state.state
        now = dt_util.now()
        # A copy of the home setpoints kept for the whole trip: the on-track check compares against it even
        # after the restore has emptied ``saved``.
        if old == MODE_HOME:
            self.data["home_setpoints"] = dict(saved["setpoints"])
        else:
            home = self.data.setdefault("home_setpoints", {})
            for entity_id, target in saved["setpoints"].items():
                home.setdefault(entity_id, target)
        if old == MODE_HOME:
            self.data["away_since"] = _iso(now)
            self.data["motion_alerts"] = 0
            self.data["tau_before_trip"] = self.tau
            for key in (
                "on_track", "on_track_for", "return_passed_for", "since", "alerted", "power_out",
                "backup_base", "backup_alerted", "seen_away", "not_home_since", "home_since", "prompted", "last_plan",
                "cold_rooms", "late_for", "renamed", "away_temperatures", "return_moved",
            ):
                self.data.pop(key, None)
            if self.recording != RECORD_OFF:
                self._stop_recording("you're away, so today isn't a lived-in day")
        for key in ("presets_back", "clean_pending", "replay_on"):
            self.data.pop(key, None)
        # Cooling samples only make sense from this departure on (not across a warm-up in between).
        self.data["samples"] = []
        self.data["warmup_samples"] = []
        self.data.pop("warmup_started", None)
        await self.async_save()  # what to put back is on disk before anything changes

        for entity_id in thermostats:
            if entity_id in saved["setpoints"]:
                await self._set_away_setpoint(entity_id)
        # Only what is saved is changed: anything else couldn't be put back.
        preset = self.opt(S_AWAY, CONF_PRESET)
        for entity_id in list(saved["presets"]):
            await self._call("climate", "set_preset_mode", {ATTR_ENTITY_ID: entity_id, "preset_mode": preset})
        await self._hold_presets(presets=False)
        for entity_id in list(saved["switches"]):
            await self._call("homeassistant", "turn_off", {ATTR_ENTITY_ID: entity_id})
        if option:
            for entity_id in list(saved["selects"]):
                await self._select(entity_id, option)
        covers = [c for c in self.entities(S_AWAY, CONF_COVERS) if (s := self._state(c)) and s.state != "closed"]
        if covers:
            self._told_to_close.update(dict.fromkeys(covers, dt_util.utcnow()))
            await self._call("cover", "close_cover", {ATTR_ENTITY_ID: covers})
        if self.opt(S_BASICS, CONF_LIGHTS_OFF):
            # Every light that is on, except light groups (their members are turned off themselves).
            lights = [
                s.entity_id
                for s in self.hass.states.async_all("light")
                if s.state == STATE_ON and "entity_id" not in s.attributes
            ]
            if lights:
                await self._call("light", "turn_off", {ATTR_ENTITY_ID: lights})
        await self.async_plan()
        # Away again after the warm-up began (a delayed journey): it must not start again by itself for the same
        # return time a minute later.
        repeat = old == MODE_COMING_HOME and self._warm_up_due()
        if repeat:
            self.data["warmed_up_for"] = _iso(self.return_at)
        else:
            self.data.pop("warmed_up_for", None)

        steps = await self._async_verify_away(thermostats, preset, option)
        if unsaved:
            steps.insert(0, Step(False, f"Not saved (unavailable): {', '.join(unsaved)}; left as they are"))
        if cooling:
            names = ", ".join(self._name(t) for t in cooling)
            steps.append(Step(True, f"Left as they are, because they can cool: {names}"))
        back = f"Back {messages.when(self._local(self.return_at))}"
        if repeat:
            steps.append(Step(False, f"{back}: the warm-up for it has already run, so set a new return time"))
        else:
            steps.append(Step(self.plan is not None, f"{back}; warm-up {self._plan_text()}"))
        tail = [line] if (line := self._arrival_line()) else []
        tail += [f"Lived-in lights: {self._lived_in_text()}.", f"Pre-flight: {checks.summary(found)}"]
        ok = messages.all_ok(steps)
        await self.async_notify(
            f"{NAME}: you're away" if ok else f"{NAME}: away, with problems",
            messages.report(steps, tail),
            urgent=not ok,
            tag="away-mode",
        )

    async def _async_verify_away(self, thermostats: list[str], preset: str, option: str) -> list[Step]:
        """Read the result back, giving slow devices (KNX, Zigbee) time to echo."""
        steps: list[Step] = []
        for _ in range(VERIFY_FOR_S // VERIFY_EVERY_S):
            await asyncio.sleep(VERIFY_EVERY_S)
            steps = self._away_steps(thermostats, preset, option)
            if messages.all_ok(steps):
                break
        return steps

    def _away_steps(self, thermostats: list[str], preset: str, option: str) -> list[Step]:
        steps: list[Step] = []
        saved = self.saved["setpoints"]
        if any(t in saved for t in thermostats):
            missed = [
                self._name(t)
                for t in thermostats
                if t in saved and not self._at(t, self._away_target(t))
            ]
            steps.append(
                Step(
                    not missed,
                    f"Rooms set to {self.away_temperature:g} °C" + (f" (not taken yet: {', '.join(missed)})" if missed else ""),
                )
            )
        for entity_id in self.saved["presets"]:
            now = (s.attributes.get("preset_mode") if (s := self._state(entity_id)) else None) or "?"
            steps.append(Step(now == preset, f"{self._name(entity_id)} on {now}"))
            target = self._preset_temperature()
            if target is not None and entity_id in self.saved["preset_temperatures"]:
                shown = _float(s.attributes.get("temperature")) if s else None
                steps.append(Step(self._at(entity_id, target), f"{self._name(entity_id)} target {messages.temp(shown)} °C"))
        for entity_id in self.saved["numbers"]:
            shown_state = s.state if (s := self._state(entity_id)) else "?"
            steps.append(Step(self._number_at(entity_id, self._number_value()), f"{self._name(entity_id)} {shown_state}"))
        for entity_id in [*self.saved["preset_switches"], *self.saved["switches"]]:
            now = s.state if (s := self._state(entity_id)) else "?"
            steps.append(Step(now == "off", f"{self._name(entity_id)} {now}"))
        selects = list(self.saved["selects"])
        if option and selects:
            wrong = [self._name(e) for e in selects if (s := self._state(e)) is None or s.state != option]
            text = f"{len(selects)} select{'s' if len(selects) != 1 else ''} on {option}"
            steps.append(Step(not wrong, text + (f" (not: {', '.join(wrong)})" if wrong else "")))
        for entity_id in self.entities(S_AWAY, CONF_COVERS):
            now = s.state if (s := self._state(entity_id)) else "?"
            steps.append(Step(now in ("closed", "closing"), f"{self._name(entity_id)} {now}"))
        return steps

    async def _async_warm_up(self, *, report: bool) -> None:
        """Put the thermostats and presets back. Alerts and replay keep running until Home."""
        self.data["warmup_started"] = _iso(dt_util.now())
        self.data["warmup_samples"] = []
        for key in ("progress_mark", "no_heat_told", "arrival_told", "return_moved"):
            self.data.pop(key, None)
        self.data["warmup_from"] = {e: room.now for e, room in self._rooms().items()}
        await self.async_save()
        due = self._presets_due(dt_util.now())
        restored = await self._restore_heating()
        rooms = self._rooms_by_preset()
        if due:
            self.data["presets_back"] = True
            await self._restore_presets()
        elif rooms:
            await self._restore_presets(only=rooms)
        if not report:
            return
        saved = self.saved
        left = list(saved["setpoints"]) + [e for e in self._presets_left() if due or e in rooms]
        waiting = [] if due else [e for e in saved["presets"] if e not in rooms]
        switches = [] if due else [e for e, state in saved["preset_switches"].items() if state == STATE_ON]
        lines = []
        if self.entities(S_HEATING, CONF_THERMOSTATS):
            lines.append("Setpoints put back: " + (", ".join(restored) or "none") + ".")
        until = messages.when(self._local(self.presets_back_at))
        if waiting:
            names = ", ".join(self._name(e) for e in waiting)
            lines.append(f"{names} on {self.opt(S_AWAY, CONF_PRESET)} until {until}.")
        if switches:
            lines.append(f"{', '.join(self._name(e) for e in switches)} off until {until}.")
        if left:
            lines.append(f"Not put back yet: {', '.join(self._name(e) for e in left)} (retried every 15 min).")
        if unknown := self._home_unknown():
            lines.append(f"Set these yourself, their home setting isn't known: {', '.join(self._name(e) for e in unknown)}.")
        if (coldest := self.coldest()) is not None:
            lines.append(f"Coldest room now {messages.temp(coldest)} °C.")
        if line := self._arrival_line():
            lines.append(line)
            self.data["arrival_told"] = self.arrival.below
        lines.append("Alerts stay on until you're home.")
        await self.async_notify(f"{NAME}: warming up", "\n".join(lines), urgent=bool(left or unknown), tag="away-mode")

    async def _restore_heating(self, *, wait: bool = True) -> list[str]:
        """Put the saved room setpoints back. One only counts as restored (and leaves the store) once the
        device reads it back; until then it is retried every 15 minutes."""
        saved = self.saved
        # Every setpoint at once, so one slow device doesn't hold up the rest.
        setpoints = [
            self._call("climate", "set_temperature", {ATTR_ENTITY_ID: entity_id, "temperature": target})
            for entity_id, target in list(saved["setpoints"].items())
            if self._climate(entity_id) and not self._at(entity_id, target)
        ]
        if setpoints:
            await asyncio.gather(*setpoints)
        restored: list[str] = []
        for attempt in range(VERIFY_FOR_S // VERIFY_EVERY_S if wait else 1):
            if wait and attempt:
                await asyncio.sleep(VERIFY_EVERY_S)
            for entity_id, target in list(saved["setpoints"].items()):
                if self._at(entity_id, target) and saved["setpoints"].pop(entity_id, None) is not None:
                    restored.append(f"{self._name(entity_id)} {target:g}")
            if not saved["setpoints"]:
                break
        await self.async_save()
        return restored

    # ----------------------------------------------------------------- presets (e.g. ventilation)

    def _preset_temperature(self) -> float | None:
        return _float(self.opt(S_AWAY, CONF_PRESET_TEMPERATURE))

    def _number_value(self) -> float | None:
        return _float(self.opt(S_AWAY, CONF_NUMBER_VALUE))

    def _rooms_by_preset(self) -> set[str]:
        """Thermostats that were turned down by their preset, because they are (or were when we left) chosen as a
        preset device too, as settings from before 0.2.1 allow: rooms, so they go back with the heating and not later
        with the ventilation."""
        by_preset = {*self.entities(S_AWAY, CONF_PRESET_CLIMATES), *self.saved["presets"], *self.saved["preset_temperatures"]}
        return {*self.entities(S_HEATING, CONF_THERMOSTATS)} & by_preset

    def _settled(self, entity_id: str) -> bool:
        state = self._usable(entity_id)
        return state is not None and dt_util.utcnow() - state.last_changed >= SETTLED

    def _save_presets(self, *, leaving: bool = False) -> tuple[list[str], bool]:
        """Save each preset, its temperature, the numbers and the switches that go with them, unless saved
        already. Also runs while Away, for a device that was unavailable when we left or was only chosen since; a
        number or switch that only just came back waits for the next look.
        Returns the names that couldn't be saved, and whether anything new was."""
        saved = self.saved
        missing: list[str] = []
        before = len(self._presets_left())
        for entity_id in self.entities(S_AWAY, CONF_PRESET_CLIMATES):
            if entity_id in saved["presets"]:
                continue
            state = self._climate(entity_id)
            current = state.attributes.get("preset_mode") if state else None
            can_set = self._climate(entity_id, saving=True) is not None
            if not current or (current.casefold() in OWN_SETPOINT and not can_set):
                missing.append(self._name(entity_id))
                continue
            was_room = entity_id in saved["setpoints"]  # it was a thermostat in the settings when we left
            at_away = not leaving and current == self.opt(S_AWAY, CONF_PRESET)
            if not was_room and self._already_down(entity_id, current, at_away=at_away):
                continue
            saved["presets"][entity_id] = current
            home = _float(state.attributes.get("temperature")) if can_set else None
            home = saved["setpoints"].pop(entity_id, home)
            keep = (
                was_room
                or self._preset_temperature() is not None
                or current.casefold() in OWN_SETPOINT
                or entity_id in self.entities(S_HEATING, CONF_THERMOSTATS)
            )
            if keep and home is not None:
                saved["preset_temperatures"].setdefault(entity_id, home)
        for entity_id in self.entities(S_AWAY, CONF_NUMBERS) if self._number_value() is not None else ():
            if entity_id in saved["numbers"]:
                continue
            value = _float(s.state) if (s := self._state(entity_id)) else None
            if value is None or not (leaving or self._settled(entity_id)):
                missing.append(self._name(entity_id))
            elif not self._already_down(entity_id, value, at_away=not leaving and self._number_at(entity_id, self._number_value())):
                saved["numbers"][entity_id] = value
        for entity_id in self.entities(S_AWAY, CONF_PRESET_SWITCHES):
            if entity_id in saved["preset_switches"]:
                continue
            if entity_id in saved["switches"]:  # moved to this list during the trip
                saved["preset_switches"][entity_id] = saved["switches"].pop(entity_id)
                continue
            state = self._usable(entity_id)
            if state is None or not (leaving or self._settled(entity_id)):
                missing.append(self._name(entity_id))
            elif not self._already_down(entity_id, state.state, at_away=not leaving and state.state == STATE_OFF):
                saved["preset_switches"][entity_id] = state.state
        return missing, len(self._presets_left()) != before

    @property
    def presets_back_at(self) -> datetime | None:
        """When the presets go back: with the warm-up, or a set number of hours before the return if that is
        later."""
        start = _parse(self.data.get("warmup_started")) if self.mode == MODE_COMING_HOME else None
        if start is None and self.plan is not None:
            start = self.plan.start
        if not self.preset_hours or self.return_at is None:
            return start
        at = self.return_at - timedelta(hours=self.preset_hours)
        return max(at, start) if start else at

    def _presets_due(self, now: datetime) -> bool:
        if self.mode == MODE_HOME:
            return True
        if self.mode != MODE_COMING_HOME:
            return False
        if not self.preset_hours or self.return_at is None:
            return True
        return now >= self.return_at - timedelta(hours=self.preset_hours)

    def _presets_left(self) -> list[str]:
        saved = self.saved
        return list(dict.fromkeys([*saved["presets"], *saved["preset_temperatures"], *saved["numbers"], *saved["preset_switches"]]))

    async def _hold_presets(self, *, presets: bool = True) -> None:
        """Set the away preset, its temperature, the numbers and the switches wherever they aren't (a ventilation
        unit's holiday timer can run out during a long trip)."""
        saved = self.saved
        preset = self.opt(S_AWAY, CONF_PRESET)
        # One removed from the settings is only put back, and so is a room once the heating is.
        rooms = self._rooms_by_preset() if self.mode == MODE_COMING_HOME else set()
        chosen = [e for e in self.entities(S_AWAY, CONF_PRESET_CLIMATES) if e not in rooms]
        for entity_id in [e for e in saved["presets"] if e in chosen] if presets else ():
            state = self._climate(entity_id)
            if state and state.attributes.get("preset_mode") != preset:
                self.log(f"{self._name(state.entity_id)} was on {state.attributes.get('preset_mode')}: set to {preset} again")
                await self._call("climate", "set_preset_mode", {ATTR_ENTITY_ID: entity_id, "preset_mode": preset})
        temperature = self._preset_temperature()
        for entity_id in [e for e in saved["preset_temperatures"] if e in chosen] if temperature is not None else ():
            if self._climate(entity_id) and not self._at(entity_id, temperature):
                await self._call("climate", "set_temperature", {ATTR_ENTITY_ID: entity_id, "temperature": temperature})
        value = self._number_value()
        for entity_id in list(saved["numbers"]) if value is not None else ():
            state = self._state(entity_id)
            if state and state.state not in UNAVAILABLE and not self._number_at(entity_id, value):
                await self._set_number(entity_id, value)
        for entity_id in [e for e in saved["preset_switches"] if e in self.entities(S_AWAY, CONF_PRESET_SWITCHES)]:
            if (state := self._usable(entity_id)) and state.state != STATE_OFF:
                await self._call("homeassistant", "turn_off", {ATTR_ENTITY_ID: entity_id})

    async def _restore_presets(self, *, wait: bool = True, only: set[str] | None = None) -> None:
        """Presets first (some devices apply a preset's own setpoint), then temperatures, numbers and switches.
        ``only``: just these devices."""
        saved = self.saved

        def left(kind: str) -> list[tuple[str, Any]]:
            return [(e, value) for e, value in saved[kind].items() if only is None or e in only]

        for entity_id, preset in left("presets"):
            if (state := self._climate(entity_id)) and state.attributes.get("preset_mode") != preset:
                await self._call("climate", "set_preset_mode", {ATTR_ENTITY_ID: entity_id, "preset_mode": preset})
        sent: set[str] = set()

        async def temperatures(*, now: bool) -> None:
            for entity_id, target in left("preset_temperatures"):
                # If only the preset was changed, it may bring the setpoint back by itself, so wait for it.
                if entity_id in sent or (not now and entity_id in saved["presets"]):
                    continue
                if self._climate(entity_id) and not self._at(entity_id, target):
                    sent.add(entity_id)
                    await self._call("climate", "set_temperature", {ATTR_ENTITY_ID: entity_id, "temperature": target})

        await temperatures(now=self._preset_temperature() is not None)
        for entity_id, value in left("numbers"):
            # Neither the away value nor there for a while: perhaps a placeholder, and the command would be lost.
            ready = self._number_at(entity_id, self._number_value()) or self._settled(entity_id)
            if ready and not self._number_at(entity_id, value):
                sent.add(entity_id)
                await self._set_number(entity_id, value)
        for entity_id, was in left("preset_switches"):
            if (state := self._usable(entity_id)) and state.state != was:
                sent.add(entity_id)
                service = "turn_on" if was == STATE_ON else "turn_off"
                await self._call("homeassistant", service, {ATTR_ENTITY_ID: entity_id})
        for attempt in range(VERIFY_FOR_S // VERIFY_EVERY_S if wait else 1):
            if wait and attempt:
                await asyncio.sleep(VERIFY_EVERY_S)
            for entity_id, preset in left("presets"):
                if (s := self._climate(entity_id)) and s.attributes.get("preset_mode") == preset:
                    saved["presets"].pop(entity_id, None)
            await temperatures(now=False)
            for entity_id, target in left("preset_temperatures"):
                # Only once its preset is back: a preset can bring its own setpoint.
                if entity_id not in saved["presets"] and self._at(entity_id, target):
                    saved["preset_temperatures"].pop(entity_id, None)
            for entity_id, value in left("numbers"):
                # Set by us just now, or there for a while: a placeholder can look like the home value.
                if self._number_at(entity_id, value) and (entity_id in sent or self._settled(entity_id)):
                    saved["numbers"].pop(entity_id, None)
            for entity_id, was in left("preset_switches"):
                if (s := self._usable(entity_id)) and s.state == was and (entity_id in sent or self._settled(entity_id)):
                    saved["preset_switches"].pop(entity_id, None)
                    if (job := self.data.get("clean")) and entity_id in job["switches"]:
                        job["switches"][entity_id] = was  # the clean's end mustn't turn it off again
            if not any(left(kind) for kind in ("presets", "preset_temperatures", "numbers", "preset_switches")):
                break
        await self.async_save()

    async def _check_presets(self, now: datetime) -> None:
        """Coming home: keep the presets until they are due, then put them back (retried every 15 min)."""
        if not self._presets_left():
            return
        every_15 = now.minute % PLAN_EVERY_MIN == 0
        if not self._presets_due(now):
            if every_15:
                if (rooms := self._rooms_by_preset()) & set(self._presets_left()):
                    await self._restore_presets(wait=False, only=rooms)
                await self._hold_presets()
            return
        if every_15 or not self.data.get("presets_back"):
            if not self.data.get("presets_back"):
                self.data["presets_back"] = True
                self.log("Putting back: " + ", ".join(self._name(e) for e in self._presets_left()))
            await self._restore_presets(wait=False)

    # ----------------------------------------------------------------- the clean before the return

    def _is_cleaning(self) -> bool | None:
        """``None`` while it isn't reporting (a restart): that says nothing about the clean."""
        sensor = self.opt(S_RETURN, CONF_CLEAN_SENSOR)
        entity_id = sensor or self.opt(S_ALERTS, CONF_VACUUM)
        state = self._state(entity_id) if entity_id else None
        if state is None or state.state in UNAVAILABLE:
            return None
        if sensor:
            return state.state == STATE_ON
        return state.state not in (*checks.DOCKED_STATES, "error")

    async def _start_clean(self) -> None:
        """At the start of Coming home, with nobody home: have the robot clean the house."""
        start = self.opt(S_RETURN, CONF_CLEAN_START)
        if not start or not self.clean_before_return or self.data.get("clean"):
            return
        # Anyone at all, not only someone who was seen away: a robot shouldn't start round a person who stayed.
        if any((s := self._state(p)) and s.state == "home" for p in self.entities(S_BASICS, CONF_PERSONS)):
            self.data["clean_pending"] = True
            self.log("The clean before the return waits: someone is home")
            return
        self.data.pop("clean_pending", None)
        vacuum = self.opt(S_ALERTS, CONF_VACUUM)
        if vacuum and ((state := self._state(vacuum)) is None or state.state not in checks.DOCKED_STATES):
            await self.async_notify(
                "The clean didn't start",
                f"{self._name(vacuum)} is {state.state if state else 'missing'}, not docked.",
                urgent=True,
                tag="away-clean",
            )
            return
        switches = {
            e: s.state
            for e in self.entities(S_RETURN, CONF_CLEAN_SWITCHES)
            if (s := self._state(e)) and s.state not in UNAVAILABLE
        }
        self.data["clean"] = {"phase": clean.STARTING, "at": _iso(dt_util.now()), "switches": switches}
        await self.async_save()
        for entity_id in switches:
            await self._call("homeassistant", "turn_off", {ATTR_ENTITY_ID: entity_id})
        domain = start.split(".", 1)[0]
        await self._call(domain, PRESS[domain], {ATTR_ENTITY_ID: start})

    async def _check_clean(self, now: datetime) -> None:
        """Follows a clean to its end, in any mode, and puts its switches back whatever happens."""
        job = self.data.get("clean")
        if not job:
            if self.data.get("clean_pending"):
                await self._check_clean_pending(now)
            return
        if job["phase"] == "restore":
            await self._finish_clean(job)
            return
        cleaning = self._is_cleaning()
        if cleaning is not False:
            job.pop("stopped", None)
        elif job["phase"] == clean.CLEANING:
            job.setdefault("stopped", _iso(now))
        stopped = _parse(job.get("stopped"))
        vacuum = self.opt(S_ALERTS, CONF_VACUUM)
        state = self._state(vacuum) if vacuum else None
        began = _parse(job["at"]) or now
        minutes = (now - began).total_seconds() / 60
        if cleaning is None and minutes < clean.GIVE_UP_MIN:
            return
        result = clean.outcome(
            job["phase"],
            minutes,
            bool(cleaning),
            bool(state and state.state == "error"),
            (now - stopped).total_seconds() / 60 if stopped else None,
        )
        if result is None:
            return
        if result == clean.STARTED:
            job.update(phase=clean.CLEANING, at=_iso(now))
            await self.async_save()
        else:
            job["phase"] = "restore"
            await self._finish_clean(job)
        title, message, urgent = clean.message(result, state.state if state else None)
        await self.async_notify(title, message, urgent=urgent, tag="away-clean")

    async def _check_clean_pending(self, now: datetime) -> None:
        """Coming home began while someone was still in (a short trip): start once everyone has been out a while."""
        if self.mode != MODE_COMING_HOME or (self.return_at and now >= self.return_at):
            self.data.pop("clean_pending", None)
            return
        people = [self._state(p) for p in self.entities(S_BASICS, CONF_PERSONS)]
        out = [s for s in people if s and s.state not in (*UNAVAILABLE, "home") and now - s.last_changed >= CLEAN_ALL_OUT]
        known = [s for s in people if s and s.state not in UNAVAILABLE]
        if known and len(out) == len(known):
            await self._start_clean()

    async def _finish_clean(self, job: dict[str, Any]) -> None:
        """Retried every minute until each switch reads back, for a day at most: one that is gone for good
        mustn't stop every later clean."""
        since = _parse(job.setdefault("restore_since", _iso(dt_util.now())))
        if since and dt_util.now() - since > CLEAN_RESTORE_FOR:
            names = ", ".join(self._name(e) for e in job["switches"])
            self.data.pop("clean", None)
            await self.async_save()
            await self.async_notify(
                "Not switched back after the clean", f"{names}: not reporting for a day. Check it yourself.",
                urgent=True, tag="away-clean",
            )
            return
        for entity_id, was in list(job["switches"].items()):
            state = self._state(entity_id)
            if state is None or state.state in UNAVAILABLE:
                continue
            if state.state != was:
                service = "turn_on" if was == STATE_ON else "turn_off"
                await self._call("homeassistant", service, {ATTR_ENTITY_ID: entity_id})
            if (s := self._state(entity_id)) and s.state == was:
                job["switches"].pop(entity_id, None)
        if not job["switches"]:
            self.data.pop("clean", None)
        await self.async_save()

    # ----------------------------------------------------------------- recording a lived-in day

    async def async_set_recording(self, option: str) -> None:
        """Arm for tomorrow, or stop. A day is only worth replaying whole, so it can't start now."""
        if option == RECORD_TODAY:
            if self.recording != RECORD_TODAY:
                raise ServiceValidationError("A recording starts at midnight: choose Record tomorrow")
            return
        if option == RECORD_TOMORROW:
            if self.armed:
                raise ServiceValidationError("Switch to Home first: a day away isn't a lived-in day")
            if not self.entities(S_LIVED_IN, CONF_REPLAY):
                raise ServiceValidationError("Choose the lights to replay in the settings first")
        if self.recording == RECORD_TODAY:
            self._stop_recording("stopped by hand")
        self.data["recording"] = option
        self.data["recording_armed"] = dt_util.now().date().isoformat()
        await self.async_save()

    @callback
    def _stop_recording(self, why: str) -> None:
        self.data["recording"] = RECORD_OFF
        self.days.pop("recording", None)
        self._save_days()
        self.log(f"Recording a lived-in day: {why}")
        self.changed()

    @callback
    def _save_days(self) -> None:
        if not self._stopped:
            self._days_changed = True
            self.day_store.async_delay_save(lambda: self.days, 30)

    @callback
    def _record_row(self, state: State, seconds: float) -> None:
        day = self.days.get("recording")
        if day is None:
            return
        brightness, kelvin, hs = light_level(state.attributes)
        rows = day["lights"].setdefault(state.entity_id, [])
        new = day_core.row(seconds, state.state, brightness, kelvin or (list(hs) if hs else None))
        if not rows or rows[-1][1:] != new[1:]:
            rows.append(new)

    @callback
    def _on_record(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        if new is None or self.recording != RECORD_TODAY or not self.days.get("recording"):
            return
        at = dt_util.as_local(new.last_updated)
        if at.date().isoformat() != self.days["recording"]["day"]:
            return
        self._record_row(new, _seconds(at))
        self._save_days()

    async def _check_recording(self, now: datetime) -> None:
        today = now.date().isoformat()
        if self.recording == RECORD_TODAY:
            day = self.days.get("recording")
            if not day:
                self._stop_recording("nothing was kept, so it was dropped")
                return
            seen = _parse(self.data.get("recording_seen"))
            if seen and now - seen > RECORD_MAX_GAP:
                self._stop_recording("Home Assistant was down for part of it, so it was dropped")
                await self.async_notify(
                    f"{NAME}: the lived-in day wasn't recorded",
                    f"Home Assistant was down from about {self._local(seen).strftime('%H:%M')}, so part of the day is "
                    "missing. The day recorded before is kept. Choose Record tomorrow to try again.",
                    tag="away-recording",
                )
                return
            if now.minute % 5 == 0 or not seen:
                self.data["recording_seen"] = _iso(now)
                self.changed()
            if day["day"] == today:
                if not self._recording_resumed:
                    # After a restart: whatever changed while Home Assistant was down.
                    self._recording_resumed = True
                    for entity_id in self.entities(S_LIVED_IN, CONF_REPLAY):
                        if state := self._state(entity_id):
                            self._record_row(state, _seconds(now))
                    self._save_days()
                return
            self.data["recording"] = RECORD_OFF
            await self.async_use_day(self.days.pop("recording"))
            count = len(self.days["replay"]["lights"])
            await self.async_notify(
                f"{NAME}: lived-in day recorded",
                f"{self.recorded_day}, {count} light{'s' if count != 1 else ''}. It is what the lights replay next "
                "time you're away.",
                tag="away-recording",
            )
            return
        if self.recording != RECORD_TOMORROW or self.data.get("recording_armed") == today:
            return
        if _seconds(now) > RECORD_LATEST_START.total_seconds():
            self.data["recording_armed"] = today
            self.log("Recording a lived-in day: missed midnight, so it starts tomorrow instead")
            await self.async_save()
            return
        self.data["recording"] = RECORD_TODAY
        self.data["recording_seen"] = _iso(now)
        self.days["recording"] = {"day": today, "lights": {}}
        self._recording_resumed = True
        for entity_id in self.entities(S_LIVED_IN, CONF_REPLAY):
            if state := self._state(entity_id):
                self._record_row(state, 0)
        self.log("Recording a lived-in day: started")
        self._save_days()
        await self.async_save()

    async def async_set_replay_source(self, source: str) -> None:
        if source == SOURCE_RECORDED and not self.recorded_day:
            raise ServiceValidationError("No day has been recorded yet")
        await self.async_set_value("replay_source", source)

    async def async_import_day(self, day: str, lights: dict[str, Any]) -> dict[str, Any]:
        """A day recorded elsewhere becomes the day to replay."""
        try:
            parsed = day_core.parse_import(day, lights, dt_util.as_local)
            day_core.timelines(parsed)
        except (TypeError, ValueError, AttributeError) as err:
            raise ServiceValidationError(f"Not a usable day: {err}") from err
        await self.async_use_day(parsed)
        chosen = set(self.entities(S_LIVED_IN, CONF_REPLAY))
        return {
            "day": parsed["day"],
            "lights": len(parsed["lights"]),
            "not_chosen_in_settings": sorted(set(parsed["lights"]) - chosen),
            "chosen_but_not_in_day": sorted(chosen - set(parsed["lights"])),
        }

    async def async_use_day(self, day: dict[str, Any]) -> None:
        """Make this the day to replay. The previous one is replaced."""
        self._day_timelines = day_core.timelines(day)
        self.days["replay"] = day
        await self.day_store.async_save(self.days)
        self.data["replay_source"] = SOURCE_RECORDED
        await self.async_save()

    def _lived_in_text(self) -> str:
        if self.lived_in == LIVED_IN_OFF:
            return self.lived_in
        if self.replay_source == SOURCE_RECORDED and self.recorded_day:
            return f"{self.lived_in}, replaying {self.recorded_day}"
        return f"{self.lived_in}, replaying {int(self.opt(S_LIVED_IN, CONF_REPLAY_DAYS))} days ago"

    async def _restore_rest(self) -> None:
        """Put switches and selects back; each leaves the store only once it reads back."""
        saved = self.saved
        for entity_id, state in list(saved["switches"].items()):
            current = self._state(entity_id)
            if current is None or current.state in UNAVAILABLE:
                continue
            if current.state != state:
                service = "turn_on" if state == STATE_ON else "turn_off"
                await self._call("homeassistant", service, {ATTR_ENTITY_ID: entity_id})
            if (s := self._state(entity_id)) and s.state == state:
                saved["switches"].pop(entity_id, None)
                if (job := self.data.get("clean")) and entity_id in job["switches"]:
                    job["switches"][entity_id] = state  # Home during the clean: it ends on the home value
        for entity_id, option in list(saved["selects"].items()):
            current = self._state(entity_id)
            if current is None or current.state in UNAVAILABLE:
                continue
            if current.state != option:
                await self._select(entity_id, option)
            if (s := self._state(entity_id)) and s.state == option:
                saved["selects"].pop(entity_id, None)
        await self.async_save()

    async def _async_welcome_home(self) -> None:
        await self._restore_heating()
        await self._restore_presets()
        await self._restore_rest()
        self._learn_rate()
        self.plan = None
        if not self.saved["setpoints"]:
            self.data.pop("home_setpoints", None)
        await self.async_save()
        gone = self._drop_deleted()
        self.data["home_from"] = _iso(dt_util.now())
        await self.async_save()
        left = [self._name(e) for kind in self.saved.values() for e in kind]
        message = f"Away mode is off. Away since {messages.when(self._local(self.away_since))}."
        if self.coldest() is not None:
            message += f"\nRooms now {messages.temp(self.coldest())}–{messages.temp(self.warmest())} °C."
        if left:
            message += f"\nNot put back yet: {', '.join(left)} (retried every 15 min)."
        if gone:
            message += f"\nNo longer in Home Assistant, so not put back: {', '.join(gone)}."
        if unknown := self._home_unknown():
            message += f"\nSet these yourself, their home setting isn't known: {', '.join(self._name(e) for e in unknown)}."
        self.data.pop("home_unknown", None)
        self.data.pop("home_unknown_told", None)
        await self.async_notify(f"{NAME}: welcome home", message, urgent=bool(left or gone or unknown), tag="away-mode")

    def _drop_deleted(self) -> list[str]:
        """Forget what was deleted during the trip: it can never be put back."""
        return [f"{e} (was {kind.pop(e)})" for kind in self.saved.values() for e in self._deleted(kind)]

    def _deleted(self, kept: dict[str, Any]) -> list[str]:
        """What was deleted both from Home Assistant and from the settings. Anything still chosen may only have
        failed to load."""
        chosen = self._chosen()
        registry = er.async_get(self.hass)
        return [
            e for e in kept if e not in chosen and self._state(e) is None and registry.async_get(e) is None
        ]

    async def _reconcile_away_setpoints(self) -> None:
        """While Away: any thermostat not at its away setpoint is set again (also picks up a changed away
        temperature)."""
        saved = self.saved["setpoints"]
        for entity_id in self.entities(S_HEATING, CONF_THERMOSTATS):
            state = self._climate(entity_id, saving=True)
            if entity_id in saved or state is None or self._cools(state):
                continue
            if entity_id in self._rooms_by_preset():
                continue  # goes by its preset
            target = _float(state.attributes.get("temperature"))
            if target is not None and (target := self._home_setpoint(entity_id, target)) is not None:
                # unavailable when we left, back now
                saved[entity_id] = target
                self.data.setdefault("home_setpoints", {}).setdefault(entity_id, target)
                await self.async_save()
                self.log(f"{self._name(state.entity_id)} is back: saved {target:g} and turned down")
        for entity_id in list(saved):
            state = self._state(entity_id)
            if state is None or state.state in UNAVAILABLE:
                continue
            at_away = self._at(entity_id, self._away_target(entity_id))
            if self._cools(state):
                if at_away and not self._at(entity_id, saved[entity_id]):  # it would cool down to the away temperature
                    await self._call("climate", "set_temperature", {ATTR_ENTITY_ID: entity_id, "temperature": saved[entity_id]})
            elif not at_away:
                await self._set_away_setpoint(entity_id)

    # ----------------------------------------------------------------- pre-flight

    async def async_preflight(self, *, send: bool) -> list[str]:
        def pairs(ids: list[str]) -> dict[str, tuple[str, str]]:
            return {e: (self._name(e), s.state) for e in ids if (s := self._state(e))}

        ignore = set(self.entities(S_ALERTS, CONF_BATTERY_IGNORE))
        phones = self._phone_device_ids()
        reg = er.async_get(self.hass)
        batteries = {}
        for s in self.hass.states.async_all("sensor"):
            if s.attributes.get("device_class") != "battery" or s.attributes.get("unit_of_measurement") != "%":
                continue
            if s.entity_id in ignore:
                continue
            entry = reg.async_get(s.entity_id)
            if entry and entry.device_id in phones:
                continue  # phones charge and drain; they aren't the house's batteries
            batteries[s.entity_id] = (self._name(s.entity_id), s.state)
        vacuum = self.opt(S_ALERTS, CONF_VACUUM)
        watched = (
            self.entities(S_ALERTS, CONF_MOTION)
            + self.entities(S_ALERTS, CONF_DOORS)
            + self.entities(S_ALERTS, CONF_FAULTS)
            + self.entities(S_ALERTS, CONF_HOT_SENSORS)
            + self.entities(S_ALERTS, CONF_CONNECTIVITY)
            + self.entities(S_HEATING, CONF_THERMOSTATS)
            + self.entities(S_HEATING, CONF_TEMP_SENSORS)
            + self.entities(S_AWAY, CONF_PRESET_CLIMATES)
            + self.entities(S_AWAY, CONF_NUMBERS)
            + self.entities(S_AWAY, CONF_PRESET_SWITCHES)
            + [x for x in (self.opt(S_ALERTS, CONF_POWER), self.opt(S_HEATING, CONF_OUTDOOR)) if x]
        )
        snapshot = checks.Snapshot(
            covers=pairs(self.entities(S_AWAY, CONF_COVERS)),
            appliances=pairs(self.entities(S_ALERTS, CONF_APPLIANCES)),
            vacuum=(self._name(vacuum), s.state) if vacuum and (s := self._state(vacuum)) else None,
            batteries=batteries,
            watched=pairs(watched),
        )
        found = checks.issues(snapshot)
        if self.return_at is None or self.return_at <= dt_util.now():
            found.insert(0, "Return time isn't set (or is in the past): no warm-up will be planned")
        self.preflight = found
        self.changed()
        if send:
            await self.async_notify(f"{NAME} pre-flight", checks.summary(found), tag="away-preflight")
        return found

    def _phone_device_ids(self) -> set[str]:
        reg = er.async_get(self.hass)
        return {e.device_id for e in reg.entities.values() if e.platform == "mobile_app" and e.device_id}

    # ----------------------------------------------------------------- the minute tick

    async def _async_tick(self, now: datetime) -> None:
        if self._stopped:
            return
        now = dt_util.as_local(now)
        try:
            await self._tick(now)
        except Exception:  # noqa: BLE001 - one bad minute must not stop the next
            _LOGGER.exception("Away Assistant tick failed")
        # Refresh the entities (temperatures move) without writing the store.
        async_dispatcher_send(self.hass, f"{SIGNAL_UPDATE}_{self.entry.entry_id}")

    async def _tick(self, now: datetime) -> None:
        await self._check_recording(now)
        every_15 = now.minute % PLAN_EVERY_MIN == 0
        if self.mode == MODE_AWAY and (every_15 or self.plan is None):
            await self.async_plan()
        if not self._busy.locked():  # a mode change under way does all this itself; next minute is soon enough
            async with self._busy:
                await self._tick_devices(now, every_15)
        if not self.armed:
            self._check_both_out(now)
            return
        if self.mode == MODE_AWAY:
            await self._check_warm_up_due(now)
        if now.minute == 0:
            self._sample(now)
        await self._check_arrivals(now)
        if self.mode == MODE_HOME and now.minute == 0:
            self._learn_usual(now)
        if not self.armed:
            return  # someone arrived and it's Home now: no replay over them, no alerts
        if now - dt_util.as_local(self._started) >= STARTUP_GRACE:  # everything has had time to load
            self._check_durations(now)
            if every_15 and not self._busy.locked():  # leaving closes them itself
                self._check_covers()
            await self._check_return_moved(now)
            await self._check_progress(now)
            await self._check_on_track(now)
            await self._check_daily_report(now)
        await self._check_late(now)
        if self.lived_in != LIVED_IN_ON:
            await self._replay_lights_off()  # any that didn't answer when it was switched off
        if self.lived_in != LIVED_IN_OFF:
            await self.async_replay(now)

    async def _tick_devices(self, now: datetime, every_15: bool) -> None:
        """Holding what is turned down and putting back what is due. Runs with ``_busy`` held, so the mode
        can't change half-way."""
        await self._check_clean(now)
        if self.mode == MODE_AWAY:
            if every_15:
                await self._reconcile_away_setpoints()
                if self._save_presets()[1]:
                    await self.async_save()
                await self._hold_presets()
                await self._tell_unknown()
        elif self.mode == MODE_COMING_HOME:
            if every_15 or (self.saved["setpoints"] and now - dt_util.as_local(self._started) < STARTUP_GRACE):
                await self._restore_heating(wait=False)
            await self._check_presets(now)
        elif every_15 and any(self.saved.values()):  # anything that didn't go back on Home
            await self._restore_heating(wait=False)
            await self._restore_presets(wait=False)
            await self._restore_rest()

    async def _check_warm_up_due(self, now: datetime) -> None:
        return_at = self.return_at
        if self.plan is None or return_at is None:
            if return_at is not None and now >= return_at and self.data.get("return_passed_for") != _iso(return_at):
                self.data["return_passed_for"] = _iso(return_at)
                await self.async_notify(
                    f"{NAME}: return time passed",
                    "The return time has passed but no warm-up was planned. Still on Away, heating still turned "
                    "down. Set a new return time, or switch to Coming home.",
                    urgent=True,
                    tag="away-return",
                )
            return
        if now >= self.plan.start and self.data.get("warmed_up_for") != _iso(return_at):
            starting_up = now - dt_util.as_local(self._started) < STARTUP_GRACE
            if starting_up and self.warmup_mode != WARMUP_FIXED and self.plan.needed_hours is None:
                return  # sensors may still be loading after a restart: don't start early from a fallback
            self.log(f"Warm-up starts ({self.plan.reason})")
            self._task(self.async_set_mode(MODE_COMING_HOME, still=self._warm_up_due))

    async def _check_late(self, now: datetime) -> None:
        """Coming home, well past the return time, and no phone seen arriving: ask, once."""
        return_at = self.return_at
        if self.mode != MODE_COMING_HOME or return_at is None or now < return_at + LATE_AFTER:
            return
        if self.data.get("late_for") == _iso(return_at) or self.anyone_home():
            return
        self.data["late_for"] = _iso(return_at)
        await self.async_notify(
            f"{NAME}: are you home?",
            f"You were due back {messages.when(self._local(return_at))}, but no phone has been seen arriving, so alerts "
            "stay on. If you're home, tap below or switch it to Home. If not, set a new return time.",
            urgent=True,
            tag="away-return",
            actions=[{"action": ACTION_HOME, "title": "We're home"}],
        )
        await self.async_save()

    def _warm_up_due(self) -> bool:
        return self.mode == MODE_AWAY and self.plan is not None and dt_util.utcnow() >= self.plan.start

    # ----------------------------------------------------------------- warm-up planning

    def _plan_text(self) -> str:
        if self.plan is None:
            return "NOT planned: set a return time"
        return f"from {messages.when(self._local(self.plan.start))} ({self.plan.hours:g} h; {self.plan.reason})"

    async def async_plan(self) -> None:
        """Work out (or re-work) the warm-up start. No plan without a return time after leaving."""
        return_at = self.return_at
        now = dt_util.now()
        leaving = self.away_since or now
        if return_at is None or return_at <= leaving:
            self.plan = None
            self.changed()
            return
        fixed = self.warmup_hours
        if self.warmup_mode == WARMUP_FIXED:
            start = return_at - timedelta(hours=fixed)
            self.plan = warmup.Plan(fixed, start, self.indoor_mean() or 0.0, None, f"fixed {fixed:g} h")
            self.changed()
            return
        asked = (self.mode, self.return_at, self.warmup_mode, fixed)
        outdoor = await self._forecast_mean(now, return_at)
        if asked != (self.mode, self.return_at, self.warmup_mode, self.warmup_hours):
            return  # changed while the forecast loaded: the change made its own plan
        shortfall = self._largest_shortfall()
        self.plan_outdoor = outdoor
        if shortfall is None or outdoor is None:
            why = "no temperatures" if shortfall is None else "no outdoor temperature"
            last = self.data.get("last_plan")
            if last and last.get("return_at") == _iso(return_at) and (start := _parse(last.get("start"))):
                self.plan = warmup.Plan(last["hours"], start, last["start_temp"], None, f"{why}: keeping the last plan")
            else:
                start = return_at - timedelta(hours=fixed)
                self.plan = warmup.Plan(fixed, start, self.indoor_mean() or 0.0, None, f"{why}: using {fixed:g} h")
            self.changed()
            return
        current, target = shortfall
        self.plan = warmup.plan_warm_up(
            now=now,
            return_at=return_at,
            current_temp=current,
            shortfall_target=target,
            away_temp=self.away_temperature,
            outdoor=outdoor,
            tau=self.tau or float(self.opt(S_HEATING, CONF_TAU_GUESS)),
            rate=self.rate or float(self.opt(S_HEATING, CONF_RATE_GUESS)),
            margin_hours=float(self.opt(S_HEATING, CONF_MARGIN_HOURS)),
            min_hours=float(self.opt(S_HEATING, CONF_MIN_HOURS)),
            max_hours=fixed,
        )
        self.data["last_plan"] = {
            "return_at": _iso(return_at),
            "start": _iso(self.plan.start),
            "hours": self.plan.hours,
            "start_temp": self.plan.start_temp,
        }
        self.changed()

    def _largest_shortfall(self) -> tuple[float, float] | None:
        """``(temperature now, target)`` of the room furthest below its goal (see ``comfort``). The target allows the
        on-track tolerance, so one warm room doesn't make every trip look unreachable."""
        tolerance = float(self.opt(S_HEATING, CONF_ON_TRACK_TOLERANCE))
        best: tuple[float, float] | None = None
        for entity_id in self.entities(S_HEATING, CONF_THERMOSTATS):
            state = self._state(entity_id)
            if self._left_alone(entity_id, state):
                continue
            now = _float(state.attributes.get("current_temperature")) if state else None
            target = self.saved["setpoints"].get(entity_id, self.saved["preset_temperatures"].get(entity_id))
            if target is None and state:
                target = _float(state.attributes.get("temperature"))
            if now is None or target is None:
                continue
            target = self._goal(entity_id, target) - tolerance
            if best is None or target - now > best[1] - best[0]:
                best = (now, target)
        return best

    async def _forecast_mean(self, now: datetime, until: datetime) -> float | None:
        """Mean forecast outdoor temperature up to the return; the current reading if there's no forecast."""
        weather = self.opt(S_HEATING, CONF_WEATHER)
        if weather and self._state(weather):
            try:
                async with asyncio.timeout(CALL_TIMEOUT_S):
                    response = await self.hass.services.async_call(
                        "weather",
                        "get_forecasts",
                        {ATTR_ENTITY_ID: weather, "type": "hourly"},
                        blocking=True,
                        return_response=True,
                    )
                forecast = (response or {}).get(weather, {}).get("forecast", [])
                temps = [
                    t
                    for f in forecast
                    if (t := _float(f.get("temperature"))) is not None
                    and (at := _parse(f.get("datetime"))) is not None
                    and now <= at <= until
                ]
                if temps:
                    return sum(temps) / len(temps)
            except Exception:  # noqa: BLE001 - fall back to the current reading
                _LOGGER.debug("Hourly forecast unavailable", exc_info=True)
        return self.outdoor_now()

    # ----------------------------------------------------------------- learning

    def _sample(self, now: datetime) -> None:
        """Hourly: each thermostat's temperature and the outdoor temperature, for the house model."""
        outdoor = self.outdoor_now()
        rooms = {}
        for entity_id in self.entities(S_HEATING, CONF_THERMOSTATS):
            state = self._state(entity_id)
            if self.mode == MODE_AWAY and state and state.attributes.get("hvac_action") == "heating":
                continue  # being held, not cooling
            if self._left_alone(entity_id, state):
                continue  # its own cooling says nothing about the house
            if state and (value := _float(state.attributes.get("current_temperature"))) is not None:
                rooms[entity_id] = round(value, 2)
        if outdoor is None or not rooms:
            return
        key = "samples" if self.mode == MODE_AWAY else "warmup_samples"
        samples = self.data.setdefault(key, [])
        samples.append([_iso(now), round(outdoor, 2), rooms])
        del samples[:-MAX_SAMPLES]
        if key == "samples":
            per_room = {
                e: (self._room_samples("samples", e), self._away_target(e) or self.away_temperature) for e in rooms
            }
            tau = warmup.fit_rooms(per_room)
            if tau is not None:
                before = self.data.get("tau_before_trip")
                tau = min(tau, (before or float(self.opt(S_HEATING, CONF_TAU_GUESS))) * warmup.MAX_RISE)
                self.data["tau"] = round(warmup.blend(before, tau), 1)
        self.changed()

    def _room_samples(self, key: str, entity_id: str) -> list[warmup.Sample]:
        raw = self.data.get(key, [])
        t0 = _parse(raw[0][0]) if raw else None
        out = []
        for row in raw:
            if len(row) != 3 or not isinstance(row[2], dict):
                continue  # an old-format row
            at, outdoor, rooms = row
            when = _parse(at)
            if when is not None and t0 is not None and entity_id in rooms:
                out.append(warmup.Sample((when - t0).total_seconds() / 3600, rooms[entity_id], outdoor))
        return out

    def _learn_rate(self) -> None:
        tau = self.tau or float(self.opt(S_HEATING, CONF_TAU_GUESS))
        rooms = {
            e for row in self.data.get("warmup_samples", []) if len(row) == 3 and isinstance(row[2], dict) for e in row[2]
        }
        rate = warmup.rate_rooms({e: self._room_samples("warmup_samples", e) for e in rooms}, tau)
        if rate is not None:
            self.data["rate"] = round(warmup.blend(self.rate, rate), 3)
            self.log(f"Measured heating rate {rate:.2f} K/h; using {self.data['rate']:.2f} K/h")
        self.data["warmup_samples"] = []

    def _learn_usual(self, now: datetime) -> None:
        """Hourly at home, once the house has caught up after a trip: what each room usually reads."""
        home_from = _parse(self.data.get("home_from"))
        if home_from is not None and now - home_from < USUAL_AFTER:
            return
        rooms = self.entities(S_HEATING, CONF_THERMOSTATS)
        learned = self.data.setdefault("usual_days", {})
        for entity_id in [e for e in learned if e not in rooms]:
            del learned[entity_id]
        for entity_id in rooms:
            state = self._climate(entity_id)
            value = _float(state.attributes.get("current_temperature")) if state else None
            if value is not None and not self._cools(state):
                comfort.add_reading(learned.setdefault(entity_id, {}), now.date().isoformat(), value)
        self.changed()

    # ----------------------------------------------------------------- how warm on arrival

    def usual(self, entity_id: str) -> float | None:
        return comfort.usual(self.data.get("usual_days", {}).get(entity_id, {}))

    def _goal(self, entity_id: str, setpoint: float) -> float:
        return comfort.goal(setpoint, self.usual(entity_id))

    def _home_target(self, entity_id: str) -> float | None:
        """A room's setpoint at home, whether or not it is turned down now."""
        for kept in (self.data.get("home_setpoints", {}), self.saved["setpoints"], self.saved["preset_temperatures"]):
            if entity_id in kept:
                return kept[entity_id]
        if self.mode == MODE_AWAY:
            return None  # not known: what it stands on now is the away temperature
        state = self._climate(entity_id)
        return _float(state.attributes.get("temperature")) if state else None

    def _rooms(self) -> dict[str, comfort.Room]:
        """Every room that reads, with its goal."""
        out: dict[str, comfort.Room] = {}
        for entity_id in self.entities(S_HEATING, CONF_THERMOSTATS):
            state = self._climate(entity_id)
            now = _float(state.attributes.get("current_temperature")) if state else None
            target = self._home_target(entity_id)
            if now is not None and target is not None and not self._left_alone(entity_id, state):
                out[entity_id] = comfort.Room(now, self._goal(entity_id, target))
        return out

    def _when_warming_starts(self, entity_id: str, now: float, hours_left: float) -> float:
        """A room's temperature ``hours_left`` from now, still turned down."""
        floor = self._away_target(entity_id) or self.away_temperature
        recent = self._room_samples("samples", entity_id)
        recent = [s for s in recent if recent[-1].hours - s.hours <= 24]
        hours = recent[-1].hours - recent[0].hours if recent else 0
        if hours >= 6:
            return comfort.at_start(now, (recent[-1].indoor - recent[0].indoor) / hours, hours_left, floor)
        # Only just left: cooling hasn't been measured yet.
        tau = self.tau or float(self.opt(S_HEATING, CONF_TAU_GUESS))
        return warmup.cool(now, outdoor, tau, hours_left, floor) if (outdoor := self.outdoor_now()) is not None else min(now, floor)

    def _stretch(self, rooms: dict[str, comfort.Room], days_away: float) -> float:
        """How slowly this warm-up goes, from its hourly readings."""
        started = _parse(self.data.get("warmup_started"))
        readings = []
        for row in self.data.get("warmup_samples", []):
            at, temps = _parse(row[0]), row[2]
            if started is None or at is None or not set(rooms) <= set(temps):
                continue
            gap = sum(room.goal - temps[e] for e, room in rooms.items()) / len(rooms)
            readings.append(((at - started).total_seconds() / 3600, gap))
        return comfort.fit_stretch(readings, self._heating_kind, days_away)

    @property
    def _heating_kind(self) -> str:
        return self.opt(S_HEATING, CONF_HEATING_KIND)

    @property
    def arrival(self) -> Arrival | None:
        """How warm the house will be at the return time, if the plan is kept."""
        now, return_at = dt_util.now(), self.return_at
        if not self.armed or return_at is None or return_at <= now or not (rooms := self._rooms()):
            return None
        kind, left_at = self._heating_kind, self.away_since or now
        gap_then = None
        if self.mode == MODE_AWAY:
            if self.plan is None:
                return None
            start = max(self.plan.start, now)
            wait = (start - now).total_seconds() / 3600
            rooms = {e: comfort.Room(self._when_warming_starts(e, r.now, wait), r.goal) for e, r in rooms.items()}
            since, stretch = 0.0, 1.0
            gap_then = sum(max(0.0, r.goal - r.now) for r in rooms.values()) / len(rooms)
        else:
            start = _parse(self.data.get("warmup_started")) or now
            since = (now - start).total_seconds() / 3600
            stretch = self._stretch(rooms, max(0.0, (start - left_at).total_seconds() / 86400))
        days_away = max(0.0, (start - left_at).total_seconds() / 86400)
        until = (return_at - start).total_seconds() / 3600
        expected = {e: comfort.arrival(r, kind, days_away, since=since, until=until, stretch=stretch) for e, r in rooms.items()}
        usually = {e: self.usual(e) for e in rooms}
        full = {e: u if (u := usually[e]) is not None else self._home_target(e) or rooms[e].goal for e in rooms}
        mean = sum(expected.values()) / len(rooms)
        short = sum(max(0.0, rooms[e].goal - expected[e]) for e in rooms) / len(rooms)
        needed = None
        if gap_then is not None and short > comfort.GOOD_ENOUGH_K:
            needed = comfort.hours_for(gap_then, kind, days_away)
            if needed is not None and needed <= until:
                needed = None
        return Arrival(
            expected=mean,
            below=sum(full.values()) / len(rooms) - mean,
            short=short,
            usual=2 * sum(u is not None for u in usually.values()) > len(rooms),
            rooms={self._name(e): value for e, value in expected.items()},
            hours_needed=needed,
        )

    def _arrival_line(self) -> str | None:
        f = self.arrival
        return messages.arrival(f.expected, f.below, usual=f.usual, hours=f.hours_needed) if f else None

    async def _check_progress(self, now: datetime) -> None:
        """During the warm-up: is any heat arriving, and will it be as warm as was last said?"""
        started = _parse(self.data.get("warmup_started"))
        return_at = self.return_at
        if self.mode != MODE_COMING_HOME or started is None or return_at is None or return_at <= now:
            return
        since = (now - started).total_seconds() / 3600
        rooms = self._rooms()
        if since >= NO_HEAT_AFTER_H and not self.data.get("no_heat_told"):
            cold = {e: t for e, t in self.data.get("warmup_from", {}).items() if e in rooms and rooms[e].goal - t > 1}
            rise = sum(rooms[e].now - t for e, t in cold.items()) / len(cold) if cold else None
            self.data["no_heat_told"] = True  # judged once
            if rise is not None and rise < NO_HEAT_RISE_K:
                await self.async_notify(
                    "The house isn't warming up",
                    f"{since:.0f} h into the warm-up, the rooms have risen {max(0.0, rise):.1f} °C. Check that the heating "
                    f"is running. You're due back {messages.when(self._local(return_at))}.",
                    urgent=True,
                    tag="away-no-heat",
                )
            await self.async_save()
        mark = int(since // PROGRESS_EVERY_H)
        if mark <= self.data.get("progress_mark", 0):
            return
        self.data["progress_mark"] = mark
        f, told = self.arrival, self.data.get("arrival_told")
        if f is not None and f.short > comfort.GOOD_ENOUGH_K and (told is None or f.below > told + TELL_AGAIN_K):
            self.data["arrival_told"] = f.below
            await self.async_notify("The warm-up is slower than expected", self._arrival_line() or "", tag="away-arrival")
        await self.async_save()

    async def _check_return_moved(self, now: datetime) -> None:
        """The return time was changed after the warm-up began: turn the heating down again if that is worth it."""
        moved = self.data.get("return_moved")
        if moved is None or self.mode != MODE_COMING_HOME or self._busy.locked():
            return
        if (at := _parse(moved["at"])) is not None and now - at < RETURN_SETTLED:
            return
        self.data.pop("return_moved")
        await self.async_save()
        return_at, was = self.return_at, _parse(moved["from"])
        if return_at is None or return_at <= now or return_at == was:
            return
        back = messages.when(self._local(return_at))
        await self.async_plan()
        if self.plan is not None and self.plan.start - now >= TURN_DOWN_AGAIN and not self.anyone_home():
            await self.async_notify(
                f"{NAME}: you're back later",
                f"Back {back}. The heating is turned down again until the warm-up starts "
                f"{messages.when(self._local(self.plan.start))}.",
                tag="away-return",
            )
            self._task(
                self.async_set_mode(MODE_AWAY, still=lambda: self.mode == MODE_COMING_HOME and self.return_at == return_at)
            )
            return
        stays = "" if was is not None and return_at < was else " The heating stays on: turning it down for so short a time saves next to nothing."
        line = self._arrival_line()
        await self.async_notify(
            f"{NAME}: return time changed", f"Back {back}.{stays}" + (f"\n{line}" if line else ""), tag="away-return"
        )

    # ----------------------------------------------------------------- on-track check

    async def _check_on_track(self, now: datetime) -> None:
        """Once per return time, part-way into the warm-up: are the rooms where they should be?"""
        return_at = self.return_at
        started = _parse(self.data.get("warmup_started"))
        if self.mode != MODE_COMING_HOME or return_at is None or started is None or return_at <= started:
            return
        if self.data.get("on_track_for") == _iso(return_at):
            return
        hours = float(self.opt(S_HEATING, CONF_ON_TRACK_HOURS))
        # Never earlier than halfway through the warm-up, so a short warm-up isn't judged before it has had
        # a chance.
        lead = min(timedelta(hours=hours), (return_at - started) / 2)
        if now < return_at - lead:
            return
        thermostats = [e for e in self.entities(S_HEATING, CONF_THERMOSTATS) if not self._left_alone(e, self._state(e))]
        if not thermostats:
            return
        not_back = {**self.saved["preset_temperatures"], **self.saved["setpoints"]}
        tolerance = float(self.opt(S_HEATING, CONF_ON_TRACK_TOLERANCE))
        behind: list[tuple[str, float, float]] = []
        unknown: list[str] = []
        not_known = self._home_unknown()
        for entity_id in thermostats:
            state = self._climate(entity_id)
            current = _float(state.attributes.get("current_temperature")) if state else None
            # The saved home value, so a restore that never took still shows as behind.
            target = self.data.get("home_setpoints", {}).get(entity_id, not_back.get(entity_id))
            if target is None and state:
                target = _float(state.attributes.get("temperature"))
            if target is not None:
                target = self._goal(entity_id, target)
            if entity_id in not_known:
                unknown.append(f"{self._name(entity_id)} (home setting not known)")
            elif current is None or target is None:
                unknown.append(self._name(entity_id))
            elif current < target - tolerance or entity_id in not_back:
                behind.append((self._name(entity_id), current, target))
        self.data["on_track_for"] = _iso(return_at)
        self.data["on_track"] = not behind and not unknown
        title, message, urgent = messages.on_track(behind, unknown, self.coldest(), self.warmest())
        await self.async_notify(title, message, urgent=urgent, tag="away-on-track")
        await self.async_save()

    # ----------------------------------------------------------------- daily report

    async def _check_daily_report(self, now: datetime) -> None:
        """Sent once a day at the set time; a report missed while Home Assistant was down goes out on start."""
        at = time.fromisoformat(str(self.opt(S_BASICS, CONF_REPORT_TIME)))
        today = now.date().isoformat()
        if now.time() < at or self.data.get("last_report") == today:
            return
        away_since = self._local(self.away_since)
        if away_since and away_since.date() == now.date() and away_since.time() > at:
            return  # left after today's report time: the first report is tomorrow
        self.data["last_report"] = today
        faults = self._current_faults()
        daily = messages.Daily(
            coldest=self.coldest(),
            warmest=self.warmest(),
            outdoor=self.outdoor_now(),
            faults=faults,
            extras=self._extras_lines(),
            motion_alerts=self.motion_alerts,
            mode=self.mode,
            warm_up_start=self._local(self.plan.start) if self.plan else None,
            return_at=self._local(self.return_at),
            arrival=self._arrival_line(),
        )
        await self.async_notify(messages.daily_title(daily), messages.daily_message(daily), tag="away-daily")
        self.data["motion_alerts"] = 0
        await self.async_save()

    def _current_faults(self) -> list[str]:
        faults = []
        cold = float(self.opt(S_ALERTS, CONF_COLD))
        if (coldest := self.coldest()) is not None and coldest < cold:
            faults.append(f"a room below {cold:g} °C")
        for entity_id in self.entities(S_ALERTS, CONF_FAULTS):
            if (s := self._state(entity_id)) and s.state == STATE_ON:
                faults.append(f"{self._name(entity_id)} fault")
        hot = float(self.opt(S_ALERTS, CONF_HOT))
        for entity_id in self.entities(S_ALERTS, CONF_HOT_SENSORS):
            if (s := self._state(entity_id)) and (v := _float(s.state)) is not None and v > hot:
                faults.append(f"{self._name(entity_id)} hot")
        if self._power_out():
            faults.append("power cut")
        for entity_id in self.entities(S_ALERTS, CONF_CONNECTIVITY):
            if (s := self._state(entity_id)) and s.state == "off":
                faults.append(f"{self._name(entity_id)} offline")
        for entity_id in self.entities(S_AWAY, CONF_COVERS):
            if (s := self._state(entity_id)) and s.state in ("open", "opening"):
                faults.append(f"{self._name(entity_id)} open")
        gone = self._not_reporting()
        if gone:
            faults.append(f"{self._name(gone[0])} not reporting" if len(gone) == 1 else f"{len(gone)} devices not reporting")
        return faults

    def _watched(self) -> list[str]:
        """Everything an alert depends on. While one of these is unavailable, its alert can't be raised."""
        return list(
            dict.fromkeys(
                self.entities(S_HEATING, CONF_TEMP_SENSORS)
                + self.entities(S_HEATING, CONF_THERMOSTATS)
                + self.entities(S_ALERTS, CONF_FAULTS)
                + self.entities(S_ALERTS, CONF_HOT_SENSORS)
                + self.entities(S_ALERTS, CONF_CONNECTIVITY)
                + self.entities(S_ALERTS, CONF_BACKUP_ENERGY)
                + self.entities(S_ALERTS, CONF_POWER)
                + self.entities(S_ALERTS, CONF_MOTION)
                + self.entities(S_ALERTS, CONF_DOORS)
            )
        )

    def _not_reporting(self) -> list[str]:
        return [e for e in self._watched() if (s := self._state(e)) is None or s.state in UNAVAILABLE]

    # ----------------------------------------------------------------- alerts

    @callback
    def _on_vacuum(self, event: Event[EventStateChangedData]) -> None:
        self._follow_vacuum(event.data["new_state"], event.data["old_state"])

    @callback
    def _follow_vacuum(self, state: State | None, old: State | None = None) -> None:
        """Remember when the robot went out and when it came back. Kept in the store: its state's own age starts
        again at every restart, and going unavailable isn't going out. One that was stuck for so long that
        movement counts again, and then drives on, is out anew."""
        if state is None or state.state in UNAVAILABLE:
            return
        now = _iso(dt_util.utcnow())
        if state.state not in checks.DOCKED_STATES:
            out = _parse(self.data.get("vacuum_out"))
            resumed = old is not None and old.state in ("error", "paused") and state.state in ("cleaning", "returning")
            if out and not (resumed and dt_util.utcnow() - out >= VACUUM_MAX_QUIET):
                return
            self.data["vacuum_out"] = now
        elif self.data.pop("vacuum_out", None):
            self.data["vacuum_back"] = now
        else:
            return
        self.changed()

    def _vacuum_quiet(self, now: datetime) -> bool:
        """True while the robot vacuum is out (at most 90 min, so a stuck robot can't blind the house), and
        for a while after it docks."""
        if (job := self.data.get("clean")) and job["phase"] == clean.CLEANING:
            return True  # our own clean, which ends by itself after 6 h at most
        if not self.opt(S_ALERTS, CONF_VACUUM):
            return False
        if out := _parse(self.data.get("vacuum_out")):
            return now - out < VACUUM_MAX_QUIET
        back = _parse(self.data.get("vacuum_back"))
        return back is not None and now - back < timedelta(minutes=int(self.opt(S_ALERTS, CONF_VACUUM_QUIET)))

    @callback
    def _on_intrusion(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        old = event.data["old_state"]
        if not self.armed or new is None or new.state != STATE_ON:
            return
        if old is None or old.state != "off":
            return  # unavailable -> on after a restart or a reconnect isn't movement
        now = dt_util.now()
        is_door = new.entity_id in self.entities(S_ALERTS, CONF_DOORS)
        if not is_door and self._vacuum_quiet(now):
            return  # the robot sets motion sensors off; doors are never ignored
        if self.mode == MODE_COMING_HOME and self.anyone_home():
            self.log(f"{self._name(new.entity_id)}: movement while someone is home (not alerted)")
            return
        self.data["motion_alerts"] = self.motion_alerts + 1
        hold_until = _parse(self.data.get("hold_until"))
        if hold_until and now < hold_until:
            self.changed()
            return
        hold = int(self.opt(S_ALERTS, CONF_HOLD))
        self.data["hold_until"] = _iso(now + timedelta(minutes=hold))
        self.changed()
        self._task(
            self.async_notify(
                "A door opened" if is_door else "Movement in the house",
                f"{self._name(new.entity_id)} at {now.strftime('%H:%M')} while you're away."
                + (f" Further alerts are held for {hold} min." if hold else ""),
                urgent=True,
                tag="away-intrusion",
                actions=[{"action": ACTION_HOME, "title": "It's us: we're home"}],
            )
        )

    @callback
    def _on_backup_energy(self, event: Event[EventStateChangedData]) -> None:
        new, old = event.data["new_state"], event.data["old_state"]
        if not self.armed or new is None:
            return
        after = _float(new.state)
        if after is None:
            return
        base = self.data.get("backup_base")
        if base is None or old is None or old.state in UNAVAILABLE or after < base:
            self.data["backup_base"] = after  # first reading, after a gap, or a counter reset: rebase
            self.changed()
            return
        if after - base < BACKUP_MIN_KWH:
            return
        now = dt_util.now()
        last = _parse(self.data.get("backup_alerted"))
        if last and now - last < timedelta(minutes=BACKUP_ALERT_EVERY_MIN):
            return
        self.data["backup_alerted"] = _iso(now)
        self.data["backup_base"] = after
        self.changed()
        unit = new.attributes.get("unit_of_measurement", "")
        self._task(
            self.async_notify(
                "Backup heater is running",
                f"{self._name(new.entity_id)} used {after - base:.1f} {unit} (now {new.state} {unit}). "
                + self._with_extras(f"Coldest room {self.coldest_text()}, outside {messages.temp(self.outdoor_now())} °C."),
                urgent=True,
                tag="away-backup-heater",
            )
        )

    def _power_out(self) -> bool:
        power = self.opt(S_ALERTS, CONF_POWER)
        if not power or not (state := self._state(power)) or state.state in UNAVAILABLE:
            return False
        if power.startswith("binary_sensor."):
            return state.state == "off"
        # Codes ("OB DISCHRG", "OL CHRG LB") or words ("On Battery", "Online, Battery Charging").
        text = state.state.upper()
        tokens = text.replace(",", " ").split()
        if "OL" in tokens or "ONLINE" in tokens:
            return False  # on mains, whatever it says about its battery
        if any(code in tokens for code in ("OB", "LB", "ONBATT")) or "ON BATTERY" in text or "LOW BATTERY" in text:
            return True
        return any(part.strip() in ("BATTERY", "BATTERY MODE") for part in text.split(","))

    @callback
    def _on_power(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        if not self.armed or new is None or new.state in UNAVAILABLE:
            return
        out = self._power_out()
        if out == bool(self.data.get("power_out", False)):
            return
        self.data["power_out"] = out
        self.changed()
        now = dt_util.now().strftime("%H:%M")
        self._task(
            self.async_notify(
                "Power cut" if out else "Power back",
                f"{self._name(new.entity_id)} reports {'battery' if out else 'mains'} at {now}.",
                urgent=out,
                tag="away-power",
            )
        )

    @callback
    def _on_cover(self, event: Event[EventStateChangedData]) -> None:
        new, old = event.data["new_state"], event.data["old_state"]
        if not self.armed or new is None or new.state not in ("open", "opening"):
            return
        if old is None or old.state in ("open", "opening", "closing") or old.state in UNAVAILABLE:
            return  # position updates while moving, or a reconnect, aren't a new opening
        if self.mode == MODE_COMING_HOME and self.anyone_home():
            return
        self._task(self._async_close_cover(new))

    def _check_covers(self) -> None:
        """An opening that was missed: during a restart, or while the cover was unavailable."""
        if self.mode == MODE_COMING_HOME and self.anyone_home():
            return
        today = dt_util.now().date().isoformat()
        for entity_id in self.entities(S_AWAY, CONF_COVERS):
            tries = int(self._stamps("cover_tries").get(f"{today}:{entity_id}", 0))
            s = self._state(entity_id)
            told = self._told_to_close.get(entity_id)
            if s and told and s.last_changed <= told and dt_util.utcnow() - told < COVER_CLOSES_IN:
                continue  # still on its way down
            if s and s.state == "open" and tries < COVER_RETRIES_PER_DAY:
                self._task(self._async_close_cover(s))

    async def _async_close_cover(self, state: State) -> None:
        today = dt_util.now().date().isoformat()
        tries = self._stamps("cover_tries")
        key = f"{today}:{state.entity_id}"
        count = int(tries.get(key, 0))
        if count >= COVER_RETRIES_PER_DAY:
            self.log(f"{self._name(state.entity_id)} opened again; not closing it any more today")
            return
        tries[key] = str(count + 1)
        self._told_to_close[state.entity_id] = dt_util.utcnow()
        await self._call("cover", "close_cover", {ATTR_ENTITY_ID: state.entity_id})
        await self.async_notify(
            f"{self._name(state.entity_id)} opened",
            "It was open while you're away, so it was told to close.",
            urgent=True,
            tag="away-cover",
        )

    def _check_durations(self, now: datetime) -> None:
        """Alerts that need a condition to hold for a while. First-seen times are kept in the store, so a
        restart doesn't start the clock again."""
        cold = float(self.opt(S_ALERTS, CONF_COLD))
        alerted = self._stamps("alerted")
        since = self._stamps("since")
        coldest = self.coldest()
        # Hysteresis: once alerted, cold clears only half a degree above the threshold.
        cold_limit = cold + COLD_CLEAR_K if "cold" in alerted else cold
        temps = self.room_temperatures()
        cold_rooms = [e for e, value in temps.items() if value < cold_limit]
        configured = self.entities(S_HEATING, CONF_TEMP_SENSORS) or self.entities(S_HEATING, CONF_THERMOSTATS)
        silent = [e for e in self.data.get("cold_rooms", []) if e in configured and e not in temps]
        if (now_cold := sorted({*cold_rooms, *silent})) != self.data.get("cold_rooms", []):
            self.data["cold_rooms"] = now_cold
            self.changed()
        # True, False, or None: the sensor behind it stopped reporting, which is no reason for an all clear.
        conditions: dict[str, tuple[bool | None, int, str, str]] = {
            "cold": (
                True if cold_rooms else (None if silent else False),
                COLD_FOR_MIN,
                f"House getting cold: {messages.temp(coldest)} °C",
                self._with_extras(
                    f"Below {cold:g} °C for {COLD_FOR_MIN} min; coldest {self.coldest_text()}. "
                    f"Outside {messages.temp(self.outdoor_now())} °C."
                ),
            )
        }
        for entity_id in self.entities(S_ALERTS, CONF_FAULTS):
            s = self._state(entity_id)
            conditions[f"fault:{entity_id}"] = (
                None if s is None or s.state in UNAVAILABLE else s.state == STATE_ON,
                FAULT_FOR_MIN,
                f"{self._name(entity_id)}: fault",
                self._with_extras(f"It has reported a fault for {FAULT_FOR_MIN} min. Coldest room {self.coldest_text()}."),
            )
        hot = float(self.opt(S_ALERTS, CONF_HOT))
        for entity_id in self.entities(S_ALERTS, CONF_HOT_SENSORS):
            s = self._state(entity_id)
            value = _float(s.state) if s else None
            limit = hot - COLD_CLEAR_K if f"hot:{entity_id}" in alerted else hot
            conditions[f"hot:{entity_id}"] = (
                None if value is None else value > limit,
                HOT_FOR_MIN,
                f"{self._name(entity_id)} hot: {messages.temp(value)} °C",
                f"Above {hot:g} °C for {HOT_FOR_MIN} min.",
            )
        for entity_id in self.entities(S_ALERTS, CONF_CONNECTIVITY):
            s = self._state(entity_id)
            conditions[f"conn:{entity_id}"] = (
                None if s is None or s.state in UNAVAILABLE else s.state == "off",
                CONNECTIVITY_FOR_MIN,
                f"{self._name(entity_id)} offline",
                f"Offline for {CONNECTIVITY_FOR_MIN} min, so the devices behind it aren't reporting.",
            )
        dirty = False
        for key, (active, minutes, title, message) in conditions.items():
            tag = f"away-{key.split(':')[0]}"
            if active is None:
                continue
            if not active:
                if since.pop(key, None):
                    dirty = True
                if alerted.pop(key, None):
                    dirty = True
                    if key == "cold" or key.startswith("hot:"):
                        self._task(self.async_notify(*self._all_clear(key), tag=tag))
                continue
            first = _parse(since.get(key))
            if first is None:
                since[key] = _iso(now)
                dirty = True
                continue
            if now - first < timedelta(minutes=minutes):
                continue
            last = _parse(alerted.get(key))
            if last is None or now - last >= REMIND_EVERY:
                alerted[key] = _iso(now)
                dirty = True
                self._task(self._async_alert(key, now, title, message, tag))
        if self._check_not_reporting(now, since, alerted) or dirty:
            self.changed()

    def _all_clear(self, key: str) -> tuple[str, str]:
        if key == "cold":
            return "All clear: the house is warm enough again", f"Coldest room now {self.coldest_text()}."
        entity_id = key.split(":", 1)[1]
        value = _float(s.state) if (s := self._state(entity_id)) else None
        return f"All clear: {self._name(entity_id)}", f"No longer hot: {messages.temp(value)} °C."

    async def _async_alert(self, key: str, now: datetime, title: str, message: str, tag: str) -> None:
        if await self.async_notify(title, message, urgent=True, tag=tag):
            return
        alerted = self._stamps("alerted")
        if key in alerted:  # nobody got it: again in a few minutes, not in three hours
            alerted[key] = _iso(now - REMIND_EVERY + RESEND_AFTER)
            self.changed()

    def _check_not_reporting(self, now: datetime, since: dict[str, str], alerted: dict[str, str]) -> bool:
        """One message for everything that stopped reporting together (a whole bus or bridge can drop out)."""
        dirty = False
        gone = self._not_reporting()
        for key in [k for k in (*since, *alerted) if k.startswith("gone:") and k.removeprefix("gone:") not in gone]:
            since.pop(key, None)
            alerted.pop(key, None)
            dirty = True
        new = []
        for entity_id in gone:
            key = f"gone:{entity_id}"
            first = _parse(since.get(key))
            if first is None:
                since[key] = _iso(now)
                dirty = True
            elif key not in alerted and now - first >= timedelta(minutes=UNAVAILABLE_ALERT_MIN):
                alerted[key] = _iso(now)
                new.append(entity_id)
                dirty = True
        if new:
            title, message = messages.not_reporting([self._name(e) for e in new], UNAVAILABLE_ALERT_MIN)
            intrusion = self.entities(S_ALERTS, CONF_MOTION) + self.entities(S_ALERTS, CONF_DOORS)
            self._task(self._async_tell_gone(new, now, title, message, urgent=any(e not in intrusion for e in new)))
        return dirty

    async def _async_tell_gone(self, new: list[str], now: datetime, title: str, message: str, *, urgent: bool) -> None:
        if await self.async_notify(title, message, urgent=urgent, tag="away-gone"):
            return
        for key in (f"gone:{e}" for e in new):
            if self._stamps("alerted").pop(key, None):  # nobody got it, and it is still gone: again in a few minutes
                self._stamps("since")[key] = _iso(now - timedelta(minutes=UNAVAILABLE_ALERT_MIN) + RESEND_AFTER)
        self.changed()

    # ----------------------------------------------------------------- people



    async def _check_arrivals(self, now: datetime) -> None:
        """Level-based, so a restart or an arrival while Home Assistant was down still counts.

        A person counts as arrived once they have been seen away during this trip and then home for 10 min.
        A phone left at home is never "seen away", so it can't end the trip.
        """
        seen_away = self._stamps("seen_away")
        home_since = self._stamps("home_since")
        prompted = self._stamps("prompted")
        dirty = False
        for entity_id in self.entities(S_BASICS, CONF_PERSONS):
            state = self._state(entity_id)
            if state is None or state.state in UNAVAILABLE:
                continue
            away_since = self._stamps("not_home_since")
            if state.state != "home":
                first = _parse(away_since.get(entity_id))
                if first is None:
                    away_since[entity_id] = _iso(now)
                    dirty = True
                elif entity_id not in seen_away and now - first >= SEEN_AWAY_FOR:
                    seen_away[entity_id] = _iso(now)  # really gone, not a GPS blip
                    dirty = True
                if home_since.pop(entity_id, None) or prompted.pop(entity_id, None):
                    dirty = True
                continue
            if away_since.pop(entity_id, None):
                dirty = True
            if entity_id not in seen_away:
                continue
            if entity_id not in home_since:
                home_since[entity_id] = _iso(now)
                dirty = True
                continue
            since = _parse(home_since[entity_id])
            if since is None or now - since < timedelta(minutes=ARRIVED_FOR_MIN):
                continue
            if self.mode == MODE_COMING_HOME:
                self.log(f"{state.name} is home")
                self.changed()
                await self.async_set_mode(MODE_HOME, still=lambda: self.mode == MODE_COMING_HOME)
                return
            if self.mode == MODE_AWAY and entity_id not in prompted:
                prompted[entity_id] = _iso(now)
                dirty = True
                await self.async_notify(
                    f"{NAME}: {state.name}'s phone is home",
                    "It has been home for 10 min but the Away Assistant is still on Away, with the heating turned "
                    "down. If you're back, tap below or switch it to Home.",
                    urgent=True,
                    tag="away-arrived",
                    actions=[{"action": ACTION_HOME, "title": "We're home"}],
                )
        if dirty:
            self.changed()

    def _check_both_out(self, now: datetime) -> None:
        persons = self.entities(S_BASICS, CONF_PERSONS)
        if self.mode != MODE_HOME or not persons:
            return
        states = [self._state(p) for p in persons]
        if any(s is None or s.state == "home" or s.state in UNAVAILABLE for s in states):
            if self.data.pop("nudged", None):
                self.changed()
            return
        if self.data.get("nudged"):
            return
        if all(now - s.last_changed >= timedelta(hours=BOTH_OUT_HOURS) for s in states if s):
            self.data["nudged"] = True
            self.changed()
            self._task(
                self.async_notify(
                    f"{NAME}: are you away?",
                    f"Nobody has been home for {BOTH_OUT_HOURS} h. If you're away, switch the Away Assistant to Away.",
                    tag="away-nudge",
                )
            )

    # ----------------------------------------------------------------- lived-in lights (replay)

    def replay_entities(self) -> list[str]:
        """Configured replay entities, minus areas carrying the skip label and anything turned off while away."""
        label = self.opt(S_LIVED_IN, CONF_SKIP_LABEL)
        off_while_away = {*self.entities(S_AWAY, CONF_SWITCHES_OFF), *self.entities(S_AWAY, CONF_PRESET_SWITCHES)}
        ids = [e for e in self.entities(S_LIVED_IN, CONF_REPLAY) if e not in off_while_away]
        if not label:
            return ids
        out = []
        for entity_id in ids:
            area = self._area(entity_id)
            if area and label in area.labels:
                continue
            out.append(entity_id)
        return out

    @callback
    def _on_replay_entity(self, event: Event[EventStateChangedData]) -> None:
        """Someone (or another automation) changed a replayed entity: leave it alone for an hour."""
        new = event.data["new_state"]
        if not self.armed or new is None:
            return
        if new.state == "off" and new.entity_id in (on := self.data.get("replay_on", [])):
            on.remove(new.entity_id)  # whoever did it: on again, it is theirs
        if self.lived_in != LIVED_IN_ON:
            return
        context = new.context
        if context.id in self._our_contexts or (context.parent_id and context.parent_id in self._our_contexts):
            return
        if context.user_id is None and context.parent_id is None:
            return  # the device reporting by itself (echo, reconnect), not a person or an automation
        self._paused_until[new.entity_id] = dt_util.utcnow() + REPLAY_PAUSE
        if new.entity_id in (on := self.data.get("replay_on", [])):
            on.remove(new.entity_id)  # theirs now
        self.log(f"{self._name(new.entity_id)} changed by someone else: replay leaves it alone for an hour")

    def _days_ago_moment(self, now: datetime, shift: int) -> datetime:
        """N days ago, or 2N, 3N, ... so that a long trip doesn't replay a day spent away, as far back as the
        recorder keeps."""
        days = int(self.opt(S_LIVED_IN, CONF_REPLAY_DAYS))
        moment = replay_moment(now, days, shift)
        left = self._local(self.away_since)
        keep = recorder_keep_days(self.hass) or 0
        back = days
        while left and moment >= left and back + days < keep:
            back += days
            moment = replay_moment(now, back, shift)
        return moment

    async def _load_history(self, entities: list[str], moment: datetime) -> bool:
        """The recorder's history around ``moment``, one hour at a time. False: try again next minute."""
        window = self._timeline_window
        if window is None or not window[0] <= moment < window[1] or set(entities) - set(self._timelines):
            if self._loading_history:
                return False
            self._loading_history = True
            try:
                start = moment.replace(minute=0, second=0, microsecond=0)
                self._timelines = await async_load_timelines(self.hass, entities, start, start + timedelta(hours=1, minutes=1))
                for entity_id in entities:
                    self._timelines.setdefault(entity_id, [])
                self._timeline_window = (start, start + timedelta(hours=1))
            except Exception:  # noqa: BLE001 - recorder busy or not ready: try next minute
                _LOGGER.warning("Could not load replay history", exc_info=True)
                return False
            finally:
                self._loading_history = False
        return True

    async def async_replay(self, now: datetime) -> None:
        """Bring the replayed entities to what they were doing on the recorded day, or N days ago."""
        if self.mode == MODE_COMING_HOME and (self.anyone_home() or (self.return_at and now >= self.return_at)):
            # From the return time on, someone may be in even if no phone says so. An hour later, when it asks
            # whether you're home, it turns off what it left on: nobody else would if you're late.
            if self.return_at and now >= self.return_at + LATE_AFTER and self.lived_in == LIVED_IN_ON:
                await self._replay_lights_off()
            return
        entities = self.replay_entities()
        if not entities:
            return
        shift = day_shift(shift_day_key(now), int(self.opt(S_LIVED_IN, CONF_REPLAY_SHIFT)), self.data["seed"])
        if self.replay_source == SOURCE_RECORDED and (recorded := self.recorded_day):
            if self._day_timelines is None:
                self._day_timelines = day_core.timelines(self.days["replay"])
            source = self._day_timelines
            moment = day_core.moment(recorded, now, shift)
        else:
            moment = self._days_ago_moment(now, shift)
            if not await self._load_history(entities, moment):
                return
            source = self._timelines
        utcnow = dt_util.utcnow()
        wanted: dict[str, Change | None] = {}
        actual: dict[str, Actual] = {}
        for entity_id in entities:
            if (paused := self._paused_until.get(entity_id)) and utcnow < paused:
                continue
            wanted[entity_id] = state_at(source.get(entity_id, []), moment)
            if state := self._state(entity_id):
                modes = state.attributes.get("supported_color_modes")
                hs = state.attributes.get("hs_color")
                actual[entity_id] = Actual(
                    state.state,
                    state.attributes.get("brightness"),
                    state.attributes.get("color_temp_kelvin"),
                    (float(hs[0]), float(hs[1])) if hs else None,
                    modes is None or "color_temp" in modes,
                )
        actions = plan_actions(wanted, actual)
        # After three tries at the same change, only every 15 minutes: a bulb that can't do that brightness or
        # colour isn't nagged, and one that was out of reach still gets there.
        every_15 = now.minute % PLAN_EVERY_MIN == 0
        todo = []
        for action in actions:
            if self.lived_in != LIVED_IN_ON:
                todo.append(action)  # a preview doesn't try anything
                continue
            last = self._attempts.get(action.entity_id)
            count = last[1] + 1 if last and last[0] == action else 1
            self._attempts[action.entity_id] = (action, count)
            if count <= REPLAY_GIVE_UP or every_15:
                todo.append(action)
        for entity_id in [e for e in self._attempts if e not in {a.entity_id for a in actions}]:
            self._attempts.pop(entity_id)
        if not todo:
            return
        described = [a.describe() for a in todo]
        self.last_replay = described
        if self.lived_in == LIVED_IN_PREVIEW:
            if described != self._last_preview:
                self._last_preview = described
                self.log("Lived-in preview would: " + "; ".join(described))
            self.changed()
            return
        if self.lived_in == LIVED_IN_ON:
            for action in todo:
                if not self.armed or self.lived_in != LIVED_IN_ON:
                    return  # Home while the lights were changing one by one
                if await self._apply(action):
                    on = self.data.setdefault("replay_on", [])
                    if action.turn_on and action.entity_id not in on:
                        on.append(action.entity_id)  # off again: _on_replay_entity takes it off the list
            self.changed()

    async def _replay_lights_off(self) -> None:
        """The replay ended while away: nobody is there to turn off what it left on. A light stays on the list until it
        reads off, so one that didn't answer is tried again the next minute."""
        on = self.data.get("replay_on", [])
        if not on:
            return
        if not self.armed or self.anyone_home():
            self.data.pop("replay_on")
            self.changed()
            return
        for entity_id in list(on):
            if (s := self._usable(entity_id)) and s.state == STATE_ON:
                await self._apply(Action(entity_id, turn_on=False))
            if (s := self._usable(entity_id)) and s.state != STATE_ON and entity_id in on:
                on.remove(entity_id)
        self.changed()

    async def _apply(self, action: Action) -> bool:
        domain = action.entity_id.split(".", 1)[0]
        if not action.turn_on:
            return await self._call(
                "light" if domain == "light" else "homeassistant", "turn_off", {ATTR_ENTITY_ID: action.entity_id}
            )
        if domain == "light":
            data: dict[str, Any] = {ATTR_ENTITY_ID: action.entity_id}
            if action.brightness is not None:
                data["brightness"] = action.brightness
            if action.color_temp_kelvin is not None:
                data["color_temp_kelvin"] = action.color_temp_kelvin
            if action.hs is not None:
                data["hs_color"] = list(action.hs)
            return await self._call("light", "turn_on", data)
        return await self._call("homeassistant", "turn_on", {ATTR_ENTITY_ID: action.entity_id})
