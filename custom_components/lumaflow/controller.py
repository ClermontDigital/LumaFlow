"""Drives the configured lights along the circadian curve.

Rules, from the README:
- Only lights that are already on are touched, and LumaFlow never turns a light off. The one exception
  is the optional fade-in: before sunset it switches lights that are off on at 1% and brightens them,
  once per evening per light.
- A light that's switched on adapts straight away.
- A manual change (brightness or colour that LumaFlow didn't make) marks that light overridden,
  and LumaFlow leaves it alone until it's switched off and on again, it's restored with
  `lumaflow.restore_lights`, or midnight passes.
- Light groups are expanded and their members are controlled one by one.
- Which lights are overridden and how far tonight's fade-in has got are saved, so a restart or
  saving the options carries on where it left off.
"""
from __future__ import annotations

from collections import deque
from datetime import date, datetime, timedelta
import logging
from typing import Any

from homeassistant.components.light import (
    ColorMode,
    LightEntityCapabilityAttribute,
    LightEntityFeature,
    LightEntityStateAttribute,
    LightServiceArgument,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, ATTR_SUPPORTED_FEATURES, STATE_OFF, STATE_ON
from homeassistant.core import Context, CoreState, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.helpers.sun import get_astral_event_date, get_astral_location
from homeassistant.util import color as color_util
from homeassistant.util import dt as dt_util

from . import circadian
from .const import (
    ADJUST_BOTH,
    ADJUST_BRIGHTNESS,
    ADJUST_COLOR_TEMP,
    CONF_ADJUST,
    CONF_ENABLE_OVERRIDE_DETECTION,
    CONF_FADE_IN,
    CONF_FADE_IN_BRIGHTNESS,
    CONF_FADE_IN_COLOR,
    CONF_FADE_IN_MINUTES,
    CONF_LIGHTS,
    CONF_MODE,
    CONF_MAX_BRIGHTNESS,
    CONF_MAX_COLOR_TEMP,
    CONF_MIN_BRIGHTNESS,
    CONF_MIN_COLOR_TEMP,
    CONF_RESTORE_ON_STARTUP,
    CONF_SUNSET_OFFSET,
    CONF_TRANSITION_SPEED,
    DEFAULTS,
    FADE_KELVINS,
    FADE_WHITE_KELVIN,
    MIN_STEP_BRIGHTNESS_PCT,
    MODE_CIRCADIAN,
    MODE_FADE_IN,
    MIN_STEP_KELVIN,
    OVERRIDE_BRIGHTNESS_PCT,
    OVERRIDE_KELVIN,
    SIGNAL_UPDATE,
    STORAGE_KEY,
    STORAGE_SAVE_DELAY,
    STORAGE_VERSION,
    TRANSITION_SPEEDS,
    TURN_ON_TRANSITION,
    UPDATE_INTERVAL_SECONDS,
)

_LOGGER = logging.getLogger(__name__)

COLOR_MODES_RGB = {ColorMode.HS, ColorMode.XY, ColorMode.RGB, ColorMode.RGBW, ColorMode.RGBWW}
COLOR_MODES_DIMMABLE = COLOR_MODES_RGB | {ColorMode.COLOR_TEMP, ColorMode.BRIGHTNESS, ColorMode.WHITE}


def _full_scale(rgb: Any) -> tuple[float, ...]:
    """An RGB colour with its brightest channel at 255, so the same colour dimmed compares as equal."""
    top = max(rgb) or 1
    return tuple(c * 255 / top for c in rgb)


def entry_config(entry: ConfigEntry) -> dict[str, Any]:
    """Settings for an entry: options win over the original setup data."""
    return {**DEFAULTS, **entry.data, **entry.options}


class LumaFlowController:
    """One per config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.enabled = True
        self.target: circadian.Target | None = None
        self.sun: circadian.SunDay | None = None
        self.overridden: set[str] = set()
        self._applied: dict[str, dict[str, Any]] = {}   # what LumaFlow last asked each light for
        self._contexts: deque[str] = deque(maxlen=200)  # ids of our own service calls
        self._unsubs: list = []
        self._unsub_lights = None
        # Fade-in: lights LumaFlow switched on this evening and is still bringing up, and every
        # light already considered today (so one turned off by hand stays off).
        self.fading: set[str] = set()
        self._fade_day: date | None = None
        self._fade_handled: set[str] = set()
        # The overrides and the fade-in are saved, so a reload or restart carries on from here.
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY.format(entry.entry_id))
        self._saved: dict[str, Any] | None = None
        self._after_restart = False

    # Settings ---------------------------------------------------------------------------------

    @property
    def config(self) -> dict[str, Any]:
        return entry_config(self.entry)

    @property
    def settings(self) -> circadian.Settings:
        c = self.config
        low_k, high_k = sorted((int(c[CONF_MIN_COLOR_TEMP]), int(c[CONF_MAX_COLOR_TEMP])))
        low_b, high_b = sorted((int(c[CONF_MIN_BRIGHTNESS]), int(c[CONF_MAX_BRIGHTNESS])))
        return circadian.Settings(int(c[CONF_SUNSET_OFFSET]), low_b, high_b, low_k, high_k)

    @property
    def mode(self) -> str:
        return self.config.get(CONF_MODE) or MODE_CIRCADIAN

    @property
    def follows_curve(self) -> bool:
        return self.mode == MODE_CIRCADIAN

    @property
    def adjust(self) -> str:
        """What the curve sets on each light: both, only colour temperature, or only brightness."""
        return self.config.get(CONF_ADJUST) or ADJUST_BOTH

    @property
    def fade_enabled(self) -> bool:
        return self.mode == MODE_FADE_IN or bool(self.config.get(CONF_FADE_IN))

    def fade_window(self) -> tuple[datetime, datetime] | None:
        """Today's fade-in: from sunset (plus offset) minus the lead time, until sunset (plus offset)."""
        if not self.fade_enabled or not self.sun or not self.sun.sunset:
            return None
        end = self.sun.sunset + timedelta(minutes=int(self.config[CONF_SUNSET_OFFSET]))
        return end - timedelta(minutes=int(self.config[CONF_FADE_IN_MINUTES])), end

    @property
    def configured(self) -> list[str]:
        return list(self.config.get(CONF_LIGHTS) or [])

    def lights(self) -> list[str]:
        """Configured lights with light groups expanded to their members."""
        out: list[str] = []
        seen: set[str] = set()

        def add(entity_id: str, depth: int = 0) -> None:
            if entity_id in seen or depth > 5:
                return
            seen.add(entity_id)
            state = self.hass.states.get(entity_id)
            members = state.attributes.get(ATTR_ENTITY_ID) if state else None
            if isinstance(members, (list, tuple)) and members:
                for member in members:
                    if member.startswith("light."):
                        add(member, depth + 1)
                return
            out.append(entity_id)

        for entity_id in self.configured:
            add(entity_id)
        return out

    # Lifecycle --------------------------------------------------------------------------------

    async def async_load(self) -> None:
        """Pick up the overrides and tonight's fade-in from before the reload or restart."""
        try:
            data = await self._store.async_load()
        except Exception:  # noqa: BLE001 - a bad file mustn't stop LumaFlow loading
            _LOGGER.warning("LumaFlow couldn't read its saved state, starting afresh", exc_info=True)
            return
        if not isinstance(data, dict):
            return
        try:
            fade_day = date.fromisoformat(data["fade_day"]) if data.get("fade_day") else None
            fade_handled, fading = set(data.get("fade_handled") or []), set(data.get("fading") or [])
            overridden = set(data.get("overridden") or [])
        except (TypeError, ValueError):
            return
        # Overrides last until midnight, so ones saved on an earlier day are over.
        if data.get("day") == dt_util.now().date().isoformat():
            self.overridden = overridden
        # A fade from an earlier day is dropped by the next fade step, which starts the new day's.
        self._fade_day, self._fade_handled, self.fading = fade_day, fade_handled, fading
        self._saved = self._to_save()

    def _to_save(self) -> dict[str, Any]:
        return {
            "day": dt_util.now().date().isoformat() if self.overridden else None,
            "overridden": sorted(self.overridden),
            "fade_day": self._fade_day.isoformat() if self._fade_day else None,
            "fade_handled": sorted(self._fade_handled),
            "fading": sorted(self.fading),
        }

    @callback
    def _persist(self) -> None:
        """Save the overrides and the fade-in if they've changed."""
        data = self._to_save()
        if data != self._saved:
            self._saved = data
            self._store.async_delay_save(lambda: data, STORAGE_SAVE_DELAY)

    async def async_save(self) -> None:
        """Write the state now: the entry is unloading, and the next load reads it straight back."""
        self._saved = self._to_save()
        await self._store.async_save(self._saved)

    async def async_start(self) -> None:
        self._after_restart = self.hass.state is not CoreState.running
        self.refresh_target()
        self._unsubs.append(async_track_time_interval(
            self.hass, self._tick, timedelta(seconds=UPDATE_INTERVAL_SECONDS)))
        self._unsubs.append(async_track_time_change(self.hass, self._midnight, hour=0, minute=0, second=1))
        self._watch_lights()
        # Runs now if Home Assistant is already up, otherwise once it has started. The returned
        # unsubscribe is safe to call either way (a bare listen_once isn't once it has fired).
        self._unsubs.append(async_at_started(self.hass, self._started))

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._unsub_lights:
            self._unsub_lights()
            self._unsub_lights = None

    @callback
    def _watch_lights(self) -> None:
        if self._unsub_lights:
            self._unsub_lights()
        watch = sorted(set(self.lights()) | set(self.configured))
        self._unsub_lights = async_track_state_change_event(self.hass, watch, self._light_changed) if watch else None

    @callback
    def _started(self, _hass: HomeAssistant) -> None:
        self._startup()

    @callback
    def _startup(self) -> None:
        # Groups only list their members once everything has loaded, so re-read them now.
        self._watch_lights()
        if self._after_restart and self.fading:
            # A light that was fading on before the restart and is off now was switched off while
            # Home Assistant was down: it stays off tonight.
            self.fading -= {e for e in self.fading if (s := self.hass.states.get(e)) and s.state == STATE_OFF}
        if self.config[CONF_RESTORE_ON_STARTUP]:
            self.hass.async_create_task(self.async_apply(force=True))
        else:
            # Leave lights as they are until they're switched off and on, or midnight. The ones
            # LumaFlow was fading on before the reload or restart are its own, and carry on.
            self.overridden |= {e for e in self.lights() if self._is_on(e) and e not in self.fading}
            self._notify()

    # The curve --------------------------------------------------------------------------------

    def _sun_day(self, day: date) -> circadian.SunDay:
        sunrise = get_astral_event_date(self.hass, "sunrise", day)
        sunset = get_astral_event_date(self.hass, "sunset", day)
        up = True
        if sunrise is None or sunset is None:
            location, elevation = get_astral_location(self.hass)
            noon = dt_util.start_of_local_day(day) + timedelta(hours=12)
            up = location.solar_elevation(noon, elevation) > 0
        local = lambda d: dt_util.as_local(d) if d else None  # noqa: E731
        return circadian.SunDay(local(sunrise), local(sunset), up)

    def refresh_target(self, now: datetime | None = None) -> circadian.Target:
        now = dt_util.as_local(now or dt_util.now())
        today = now.date()
        days = [self._sun_day(today + timedelta(days=i)) for i in (-1, 0, 1)]
        self.sun = days[1]
        self.target = circadian.target(now, days[0], days[1], days[2], self.settings)
        return self.target

    # Applying ----------------------------------------------------------------------------------

    def _is_on(self, entity_id: str) -> bool:
        state = self.hass.states.get(entity_id)
        return bool(state and state.state == STATE_ON)

    def _dimmable(self, entity_id: str) -> bool:
        state = self.hass.states.get(entity_id)
        return bool(state and set(state.attributes.get(LightEntityCapabilityAttribute.SUPPORTED_COLOR_MODES) or []) & COLOR_MODES_DIMMABLE)

    def _command(self, entity_id: str, brightness: int | None, kelvin: int | None, white: bool = False) -> dict[str, Any] | None:
        """light.turn_on data for one light, or None if there's nothing LumaFlow can set on it.

        `brightness` None leaves the light's brightness alone. `kelvin` sets a colour temperature
        (mixed from RGB on colour-only bulbs); `white` sets plain white instead; with neither, the
        light keeps its own colour.
        """
        state = self.hass.states.get(entity_id)
        if not state:
            return None
        modes = set(state.attributes.get(LightEntityCapabilityAttribute.SUPPORTED_COLOR_MODES) or [])
        if not modes & COLOR_MODES_DIMMABLE:
            return None   # on/off only
        data: dict[str, Any] = {}
        if brightness is not None:
            data[LightServiceArgument.BRIGHTNESS_PCT] = max(1, min(100, int(brightness)))
        if white and kelvin is None:
            if modes & COLOR_MODES_RGB:
                data[LightServiceArgument.RGB_COLOR] = (255, 255, 255)
                return data
            kelvin = FADE_WHITE_KELVIN
        if kelvin is not None and ColorMode.COLOR_TEMP in modes:
            low = state.attributes.get(LightEntityCapabilityAttribute.MIN_COLOR_TEMP_KELVIN) or 2000
            high = state.attributes.get(LightEntityCapabilityAttribute.MAX_COLOR_TEMP_KELVIN) or 6500
            data[LightServiceArgument.COLOR_TEMP_KELVIN] = int(min(high, max(low, kelvin)))
        elif kelvin is not None and modes & COLOR_MODES_RGB:
            r, g, b = color_util.color_temperature_to_rgb(kelvin)
            data[LightServiceArgument.RGB_COLOR] = (round(r), round(g), round(b))
        return data or None   # e.g. colour temperature only, on a bulb that only dims

    def _curve_command(self, entity_id: str, target: circadian.Target) -> dict[str, Any] | None:
        """The curve's values for one light, leaving out whichever half the user keeps for themselves."""
        adjust = self.adjust
        return self._command(
            entity_id,
            None if adjust == ADJUST_COLOR_TEMP else target.brightness,
            None if adjust == ADJUST_BRIGHTNESS else target.kelvin,
        )

    def _fade_command(self, entity_id: str, target: circadian.Target, fraction: float) -> dict[str, Any] | None:
        fraction = min(1.0, max(0.0, fraction))
        if self.follows_curve:
            # A fade-in always ramps the brightness: that is what switching a light on gradually means.
            kelvin = None if self.adjust == ADJUST_BRIGHTNESS else target.kelvin
            return self._command(entity_id, max(1, round(target.brightness * fraction)), kelvin)
        level = int(self.config[CONF_FADE_IN_BRIGHTNESS])
        colour = self.config[CONF_FADE_IN_COLOR]
        return self._command(entity_id, max(1, round(level * fraction)), FADE_KELVINS.get(colour),
                             white=colour == "white")

    def _needs_update(self, entity_id: str, data: dict[str, Any]) -> bool:
        last = self._applied.get(entity_id)
        if not last:
            return True
        if LightServiceArgument.BRIGHTNESS_PCT in data and (
                abs(last.get(LightServiceArgument.BRIGHTNESS_PCT, 0) - data[LightServiceArgument.BRIGHTNESS_PCT]) >= MIN_STEP_BRIGHTNESS_PCT):
            return True
        if LightServiceArgument.COLOR_TEMP_KELVIN in data:
            return abs(last.get(LightServiceArgument.COLOR_TEMP_KELVIN, 0) - data[LightServiceArgument.COLOR_TEMP_KELVIN]) >= MIN_STEP_KELVIN
        if LightServiceArgument.RGB_COLOR in data:
            return last.get(LightServiceArgument.RGB_COLOR) != data[LightServiceArgument.RGB_COLOR]
        return False

    async def _send(self, entity_id: str, data: dict[str, Any], transition: float) -> None:
        """One light.turn_on, under a context of LumaFlow's own so its result isn't taken for a manual change."""
        state = self.hass.states.get(entity_id)
        features = int(state.attributes.get(ATTR_SUPPORTED_FEATURES) or 0) if state else 0
        call = {ATTR_ENTITY_ID: entity_id, **data}
        if transition and features & LightEntityFeature.TRANSITION:
            call[LightServiceArgument.TRANSITION] = transition
        context = Context()
        self._contexts.append(context.id)
        self._applied[entity_id] = dict(data)
        try:
            await self.hass.services.async_call("light", "turn_on", call, blocking=False, context=context)
        except Exception:  # noqa: BLE001 - one bad light shouldn't stop the rest
            _LOGGER.warning("LumaFlow couldn't adjust %s", entity_id, exc_info=True)

    async def async_apply(self, force: bool = False, only: list[str] | None = None, transition: float | None = None) -> int:
        """Run the fade-in and put every on, non-overridden light on the curve. Returns commands sent."""
        if not self.enabled:
            return 0
        target = self.refresh_target()
        speed = TRANSITION_SPEEDS.get(self.config[CONF_TRANSITION_SPEED], 180)
        sent = await self._fade_step(target, force)
        if self.follows_curve:
            for entity_id in self.lights() if only is None else only:
                if entity_id in self.fading or entity_id in self.overridden or not self._is_on(entity_id):
                    continue
                data = self._curve_command(entity_id, target)
                if data and (force or self._needs_update(entity_id, data)):
                    await self._send(entity_id, data, speed if transition is None else transition)
                    sent += 1
        self._notify()
        return sent

    async def _fade_step(self, target: circadian.Target, force: bool = False) -> int:
        """Before sunset: switch lights that are off on at 1% and bring them up to their level."""
        window = self.fade_window()
        if window is None:
            if self.fading:
                self.fading.clear()
            return 0
        start, end = window
        now = dt_util.now()
        if self._fade_day != start.date():
            self._fade_day, self._fade_handled, self.fading = start.date(), set(), set()
        if now < start:
            return 0
        sent = 0
        if now < end:
            fraction = (now - start) / (end - start)
            for entity_id in self.lights():
                if entity_id in self._fade_handled:
                    continue
                state = self.hass.states.get(entity_id)
                if state is None or state.state not in (STATE_ON, STATE_OFF):
                    continue   # no power or not loaded yet: look again next time, it may still join the fade
                self._fade_handled.add(entity_id)
                if state.state == STATE_ON or not self._dimmable(entity_id) or entity_id in self.overridden:
                    continue   # already on (or can't dim): not ours to fade
                data = self._fade_command(entity_id, target, fraction)
                if data:
                    # Publish it first, so an automation that resets bulbs on power-on can skip it.
                    self.fading.add(entity_id)
                    self._notify()
                    await self._send(entity_id, data, 0)
                    sent += 1
        else:
            fraction = 1.0
        for entity_id in sorted(self.fading & set(self.lights())):   # not one since taken out of the options
            if entity_id in self.overridden or not self._is_on(entity_id):
                continue
            data = self._fade_command(entity_id, target, fraction)
            if data and (force or self._needs_update(entity_id, data)):
                await self._send(entity_id, data, 0)
                sent += 1
        if now >= end and self.fading:
            self.fading.clear()   # done: from here they follow the curve, or are left alone
        return sent

    # Events -------------------------------------------------------------------------------------

    async def _tick(self, _now: datetime) -> None:
        await self.async_apply()

    async def _midnight(self, _now: datetime) -> None:
        # Overrides last for the day, then everything goes back on the curve.
        if self.overridden:
            _LOGGER.debug("LumaFlow: clearing overrides at midnight: %s", sorted(self.overridden))
        self.overridden.clear()
        await self.async_apply(force=True)

    def _ours(self, event: Event) -> bool:
        ctx = event.context
        return ctx.id in self._contexts or (ctx.parent_id is not None and ctx.parent_id in self._contexts)

    def _owns(self, entity_id: str) -> tuple[bool, bool]:
        """Which halves LumaFlow is setting on this light right now: (brightness, colour).

        The other half is the user's, so changing it by hand is not an override. A fade-in sets
        whatever it was asked to, whichever half the curve adjusts afterwards.
        """
        if entity_id in self.fading or not self.follows_curve:
            return True, True
        adjust = self.adjust
        return adjust != ADJUST_COLOR_TEMP, adjust != ADJUST_BRIGHTNESS

    def _drifted(self, entity_id: str, new_attrs: dict[str, Any]) -> bool:
        """Has the light moved away from what LumaFlow last set, by more than rounding and lag?"""
        last = self._applied.get(entity_id)
        if not last:
            return False
        owns_brightness, owns_colour = self._owns(entity_id)
        bri = new_attrs.get(LightEntityStateAttribute.BRIGHTNESS)
        if owns_brightness and bri is not None and LightServiceArgument.BRIGHTNESS_PCT in last:
            if abs(bri / 255 * 100 - last[LightServiceArgument.BRIGHTNESS_PCT]) > OVERRIDE_BRIGHTNESS_PCT:
                return True
        if not owns_colour:
            return False
        if LightServiceArgument.COLOR_TEMP_KELVIN in last:
            mode = new_attrs.get(LightEntityStateAttribute.COLOR_MODE)
            if mode and mode != ColorMode.COLOR_TEMP:
                return True   # switched to a colour
            kelvin = new_attrs.get(LightEntityStateAttribute.COLOR_TEMP_KELVIN)
            if kelvin is not None and abs(kelvin - last[LightServiceArgument.COLOR_TEMP_KELVIN]) > OVERRIDE_KELVIN:
                return True
        elif LightServiceArgument.RGB_COLOR in last:
            rgb = new_attrs.get(LightEntityStateAttribute.RGB_COLOR)
            if rgb is not None and max(abs(a - b) for a, b in zip(_full_scale(rgb), _full_scale(last[LightServiceArgument.RGB_COLOR]))) > 25:
                return True
        return False

    @callback
    def _light_changed(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if entity_id in self.configured and entity_id not in self.lights():
            # A group changed membership or came online: watch the members instead.
            self._watch_lights()
            return
        if new is None:
            return
        was_on = old is not None and old.state == STATE_ON
        if new.state != STATE_ON:
            self._applied.pop(entity_id, None)
            # Turned off mid-fade: it stays off tonight. A light that merely hasn't come back yet
            # after a restart (it was never seen on, and isn't off) is still fading.
            if entity_id in self.fading and (was_on or new.state == STATE_OFF):
                self.fading.discard(entity_id)
                self._notify()
            return
        if not was_on:
            # Just switched on: a fresh start, so any override from before is forgotten.
            self.overridden.discard(entity_id)
            self._persist()
            if entity_id in self.fading:
                return   # LumaFlow's own fade-in switched it on, already at the right level
            self._applied.pop(entity_id, None)
            if self.enabled and self.follows_curve:
                self.hass.async_create_task(self.async_apply(force=True, only=[entity_id], transition=TURN_ON_TRANSITION))
            return
        if (self.enabled and self.config[CONF_ENABLE_OVERRIDE_DETECTION] and entity_id not in self.overridden
                and (self.follows_curve or entity_id in self.fading)
                and not self._ours(event) and self._drifted(entity_id, dict(new.attributes))):
            _LOGGER.debug("LumaFlow: %s was changed by hand, leaving it alone", entity_id)
            self.overridden.add(entity_id)
            self._notify()

    # Services -------------------------------------------------------------------------------------

    async def async_set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        if enabled:
            await self.async_apply(force=True)
        else:
            self.fading.clear()   # switched off mid-fade: the fade is over, it doesn't resume later
        self._notify()

    async def async_restore(self, lights: list[str] | None = None) -> None:
        mine = set(self.lights())
        chosen = mine if not lights else mine & set(lights)
        self.overridden -= chosen
        await self.async_apply(force=True, only=sorted(chosen), transition=TURN_ON_TRANSITION)

    def mark_overridden(self, lights: list[str]) -> None:
        self.overridden |= set(lights) & set(self.lights())
        self._notify()

    @callback
    def _notify(self) -> None:
        self._persist()
        async_dispatcher_send(self.hass, SIGNAL_UPDATE.format(self.entry.entry_id))
