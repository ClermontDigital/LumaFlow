"""LumaFlow against fake lights: which lights it commands, overrides, groups, services and setup."""
from datetime import datetime, timedelta

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed, async_mock_service

from custom_components.lumaflow.const import DOMAIN
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Context, CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

CT = {"supported_color_modes": ["color_temp"], "color_mode": "color_temp", "min_color_temp_kelvin": 3000,
      "max_color_temp_kelvin": 6000, "brightness": 255, "color_temp_kelvin": 6000, "supported_features": 32}
RGB = {"supported_color_modes": ["hs"], "color_mode": "hs", "brightness": 255, "supported_features": 0}
ONOFF = {"supported_color_modes": ["onoff"], "color_mode": "onoff"}


@pytest.fixture
async def lights(hass: HomeAssistant, freezer: FrozenDateTimeFactory):
    # 21:00 in the test instance's time zone: a couple of hours into the evening wind-down.
    freezer.move_to(dt_util.as_utc(datetime(2026, 10, 10, 21, 0, tzinfo=dt_util.get_time_zone(hass.config.time_zone))))
    hass.states.async_set("light.ct", "on", CT)
    hass.states.async_set("light.rgb", "on", RGB)
    hass.states.async_set("light.off", "off", CT)
    hass.states.async_set("light.onoff", "on", ONOFF)
    hass.states.async_set("light.group", "on", {"entity_id": ["light.ct", "light.rgb"], **CT})
    return async_mock_service(hass, "light", "turn_on")


async def _setup(hass, lights_conf, **options) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="LumaFlow", data={"lights": lights_conf}, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _sent(calls) -> dict:
    out = {}
    for c in calls:
        ids = c.data["entity_id"]
        for entity_id in ids if isinstance(ids, list) else [ids]:
            out[entity_id] = c.data
    return out


async def test_entities_and_only_on_dimmable_lights(hass, lights):
    await _setup(hass, ["light.ct", "light.rgb", "light.off", "light.onoff"])
    assert hass.states.get("switch.lumaflow").state == "on"
    assert hass.states.get("sensor.lumaflow_current_phase").state == "evening"
    assert hass.states.get("sensor.lumaflow_next_transition").state not in ("unknown", "unavailable")
    sent = _sent(lights)
    assert set(sent) == {"light.ct", "light.rgb"}
    attrs = hass.states.get("sensor.lumaflow_current_phase").attributes
    assert sent["light.ct"]["brightness_pct"] == attrs["brightness_pct"]
    assert 3000 <= sent["light.ct"]["color_temp_kelvin"] <= 6000      # clamped to the bulb's range
    assert sent["light.ct"]["transition"] == 180
    assert "rgb_color" in sent["light.rgb"] and "transition" not in sent["light.rgb"]


async def test_groups_are_controlled_member_by_member(hass, lights):
    await _setup(hass, ["light.group"])
    assert set(_sent(lights)) == {"light.ct", "light.rgb"}


async def test_switched_on_light_adapts_at_once(hass, lights):
    await _setup(hass, ["light.off"])
    assert not lights
    hass.states.async_set("light.off", "on", CT)
    await hass.async_block_till_done()
    assert _sent(lights)["light.off"]["transition"] == 1


async def test_manual_change_is_respected_until_restored(hass, lights, freezer):
    await _setup(hass, ["light.ct"])
    lights.clear()
    # Someone dims the lamp by hand (a context that isn't LumaFlow's).
    hass.states.async_set("light.ct", "on", {**CT, "brightness": 10}, context=Context())
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == ["light.ct"]
    freezer.tick(3600)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert not lights   # left alone, even though the curve moved on
    await hass.services.async_call(DOMAIN, "restore_lights", {"lights": ["light.ct"]}, blocking=True)
    await hass.async_block_till_done()
    assert "light.ct" in _sent(lights)
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == []


async def test_own_updates_are_not_overrides(hass, lights):
    await _setup(hass, ["light.ct"])
    call = lights[-1]
    # The bulb reports back what LumaFlow asked for, under LumaFlow's own context.
    hass.states.async_set("light.ct", "on", {**CT, "brightness": 3}, context=call.context)
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == []


async def test_switch_off_stops_adjusting(hass, lights, freezer):
    await _setup(hass, ["light.ct"])
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.lumaflow"}, blocking=True)
    lights.clear()
    freezer.tick(3600)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert not lights
    await hass.services.async_call(DOMAIN, "enable", {}, blocking=True)
    await hass.async_block_till_done()
    assert "light.ct" in _sent(lights)


async def test_override_service_sets_and_holds(hass, lights):
    await _setup(hass, ["light.ct"])
    lights.clear()
    await hass.services.async_call(DOMAIN, "override_lights", {"lights": ["light.ct"], "brightness": 40, "color_temp": 3500},
                                   blocking=True)
    await hass.async_block_till_done()
    assert _sent(lights)["light.ct"]["brightness_pct"] == 40
    assert _sent(lights)["light.ct"]["color_temp_kelvin"] == 3500
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == ["light.ct"]


async def test_old_entities_are_removed(hass, lights):
    entry = MockConfigEntry(domain=DOMAIN, title="LumaFlow", data={"lights": ["light.ct"]})
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create("light", DOMAIN, f"{entry.entry_id}_circadian_lumaflow", config_entry=entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not [e for e in er.async_entries_for_config_entry(registry, entry.entry_id) if e.domain == "light"]


async def test_config_flow_three_steps(hass, lights):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"name": "Bedroom", "lights": ["light.ct"]})
    assert r["step_id"] == "timing"
    bad = await hass.config_entries.flow.async_configure(r["flow_id"], {
        "sunset_offset": 0, "transition_speed": "fast", "min_brightness": 80, "max_brightness": 20,
        "min_color_temp": 2700, "max_color_temp": 6500})
    assert bad["errors"] == {"min_brightness": "min_above_max"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {
        "sunset_offset": -30, "transition_speed": "fast", "min_brightness": 5, "max_brightness": 90,
        "min_color_temp": 2400, "max_color_temp": 5000})
    assert r["step_id"] == "advanced"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"enable_override_detection": True, "restore_on_startup": False})
    assert r["type"] == "create_entry" and r["title"] == "Bedroom"
    assert r["data"]["lights"] == ["light.ct"] and r["data"]["max_color_temp"] == 5000


def _sunset(hass) -> datetime:
    return dt_util.as_local(get_astral_event_date(hass, "sunset", datetime(2026, 10, 10).date()))


def _call_for(calls, entity_id):
    return next(c for c in reversed(calls) if entity_id in (c.data["entity_id"] if isinstance(c.data["entity_id"], list) else [c.data["entity_id"]]))


def _report_on(hass, calls, entity_id, attrs):
    """The bulb comes on with what LumaFlow last asked of it (under LumaFlow's context)."""
    call = _call_for(calls, entity_id)
    state = {**attrs, "brightness": round(call.data.get("brightness_pct", 100) / 100 * 255)}
    if "color_temp_kelvin" in call.data:
        state["color_temp_kelvin"] = call.data["color_temp_kelvin"]
    hass.states.async_set(entity_id, "on", state, context=call.context)


async def _tick(hass, freezer, minutes):
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_fade_on_to_a_set_level_before_sunset(hass, freezer):
    sunset = _sunset(hass)
    freezer.move_to(sunset - timedelta(minutes=30))
    hass.states.async_set("light.rgb_off", "off", RGB)
    hass.states.async_set("light.ct_off", "off", CT)
    hass.states.async_set("light.already_on", "on", RGB)
    calls = async_mock_service(hass, "light", "turn_on")
    await _setup(hass, ["light.rgb_off", "light.ct_off", "light.already_on"], mode="fade_in",
                 fade_in_minutes=60, fade_in_brightness=50, fade_in_color="white")
    sent = _sent(calls)
    assert set(sent) == {"light.rgb_off", "light.ct_off"}          # the one already on is left alone
    assert sent["light.rgb_off"]["brightness_pct"] == 25           # halfway through the hour
    assert tuple(sent["light.rgb_off"]["rgb_color"]) == (255, 255, 255)
    assert sent["light.ct_off"]["color_temp_kelvin"] == 4000 and "transition" not in sent["light.ct_off"]
    sw = hass.states.get("switch.lumaflow").attributes
    assert sw["mode"] == "fade_in" and sw["fading_lights"] == ["light.ct_off", "light.rgb_off"]

    # The bulbs come on with what LumaFlow asked for: that's not a manual change.
    for e, attrs in (("light.rgb_off", RGB), ("light.ct_off", CT)):
        hass.states.async_set(e, "on", {**attrs, "brightness": 64}, context=_call_for(calls, e).context)
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == []

    calls.clear()
    await _tick(hass, freezer, 15)
    assert 34 <= _sent(calls)["light.rgb_off"]["brightness_pct"] <= 39

    # Someone switches one off mid-fade: it stays off for the night.
    hass.states.async_set("light.rgb_off", "off", RGB, context=Context())
    await hass.async_block_till_done()
    calls.clear()
    await _tick(hass, freezer, 10)
    assert "light.rgb_off" not in _sent(calls)

    # At sunset the fade finishes on the set level, and then LumaFlow leaves the lights alone.
    calls.clear()
    await _tick(hass, freezer, 10)
    assert _sent(calls)["light.ct_off"]["brightness_pct"] == 50
    assert hass.states.get("switch.lumaflow").attributes["fading_lights"] == []
    calls.clear()
    await _tick(hass, freezer, 120)
    assert not calls


async def test_light_without_power_joins_the_fade_when_it_comes_back(hass, freezer):
    """A bulb fed from a wall switch has no power when the fade starts, and gets it later in the window."""
    freezer.move_to(_sunset(hass) - timedelta(minutes=45))
    hass.states.async_set("light.ct_off", "off", CT)
    hass.states.async_set("light.no_power", "unavailable")
    calls = async_mock_service(hass, "light", "turn_on")
    await _setup(hass, ["light.ct_off", "light.no_power", "light.not_loaded"], mode="fade_in",
                 fade_in_minutes=60, fade_in_brightness=100, fade_in_color="white")
    assert set(_sent(calls)) == {"light.ct_off"}

    # Still without power a quarter of an hour later: nothing to send it.
    calls.clear()
    await _tick(hass, freezer, 15)
    assert "light.no_power" not in _sent(calls)

    # The wall switch goes on and the bulb reports off: it joins at the level for that moment, not from 1%.
    hass.states.async_set("light.no_power", "off", CT)
    hass.states.async_set("light.not_loaded", "off", RGB)
    await _tick(hass, freezer, 15)
    sent = _sent(calls)
    assert sent["light.no_power"]["brightness_pct"] == 75 and sent["light.not_loaded"]["brightness_pct"] == 75
    assert hass.states.get("switch.lumaflow").attributes["fading_lights"] == [
        "light.ct_off", "light.no_power", "light.not_loaded"]

    # Switched off by hand after that, it stays off for the night like any other.
    _report_on(hass, calls, "light.no_power", CT)
    await hass.async_block_till_done()
    hass.states.async_set("light.no_power", "off", CT, context=Context())
    await hass.async_block_till_done()
    calls.clear()
    await _tick(hass, freezer, 5)
    assert "light.no_power" not in _sent(calls)


async def test_light_that_comes_back_already_on_is_left_alone(hass, freezer):
    freezer.move_to(_sunset(hass) - timedelta(minutes=45))
    hass.states.async_set("light.no_power", "unavailable")
    calls = async_mock_service(hass, "light", "turn_on")
    await _setup(hass, ["light.no_power"], mode="fade_in")
    hass.states.async_set("light.no_power", "on", CT)
    await _tick(hass, freezer, 15)
    assert not calls and hass.states.get("switch.lumaflow").attributes["fading_lights"] == []


BOTH = {"supported_color_modes": ["color_temp", "hs"], "color_mode": None, "min_color_temp_kelvin": 2703,
        "max_color_temp_kelvin": 6536, "supported_features": 4}


async def test_fade_in_cool_white_uses_the_white_leds(hass, freezer):
    """Cool white is a colour temperature: a colour + white bulb fades on in its white mode, not RGB white."""
    sunset = _sunset(hass)
    freezer.move_to(sunset - timedelta(minutes=30))
    for e, attrs in (("light.both_off", BOTH), ("light.ct_off", CT), ("light.rgb_off", RGB)):
        hass.states.async_set(e, "off", attrs)
    calls = async_mock_service(hass, "light", "turn_on")
    await _setup(hass, ["light.both_off", "light.ct_off", "light.rgb_off"], mode="fade_in",
                 fade_in_minutes=60, fade_in_brightness=100, fade_in_color="cool_white")
    sent = _sent(calls)
    assert sent["light.both_off"]["brightness_pct"] == 50
    assert sent["light.both_off"]["color_temp_kelvin"] == 6500 and "rgb_color" not in sent["light.both_off"]
    assert sent["light.ct_off"]["color_temp_kelvin"] == 6000                    # the bulb's coolest
    assert "color_temp_kelvin" not in sent["light.rgb_off"] and sent["light.rgb_off"]["rgb_color"] != (255, 255, 255)

    # The bulb reports the white it was given (6494 K after the round trip through mireds): no override.
    on = {**BOTH, "color_mode": "color_temp", "color_temp_kelvin": 6494, "brightness": 128}
    hass.states.async_set("light.both_off", "on", on, context=_call_for(calls, "light.both_off").context)
    await hass.async_block_till_done()
    calls.clear()
    await _tick(hass, freezer, 15)
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == []
    assert 74 <= _sent(calls)["light.both_off"]["brightness_pct"] <= 76

    # Picking a colour mid-fade is a change by hand: LumaFlow stops fading that light.
    hass.states.async_set("light.both_off", "on", {**on, "color_mode": "hs", "hs_color": [120, 100]}, context=Context())
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == ["light.both_off"]
    calls.clear()
    await _tick(hass, freezer, 15)
    assert "light.both_off" not in _sent(calls)


async def test_fade_in_warm_white(hass, freezer):
    sunset = _sunset(hass)
    freezer.move_to(sunset - timedelta(minutes=10))
    hass.states.async_set("light.both_off", "off", BOTH)
    hass.states.async_set("light.ct_off", "off", CT)
    calls = async_mock_service(hass, "light", "turn_on")
    await _setup(hass, ["light.both_off", "light.ct_off"], mode="fade_in", fade_in_color="warm_white")
    sent = _sent(calls)
    assert sent["light.both_off"]["color_temp_kelvin"] == 2703                 # 2700 K, kept inside the bulb's range
    assert sent["light.ct_off"]["color_temp_kelvin"] == 3000


async def test_set_level_mode_does_nothing_outside_the_fade(hass, lights):
    await _setup(hass, ["light.ct", "light.off"], mode="fade_in")
    assert not lights   # 21:00, after sunset: on lights aren't dimmed and off lights stay off


async def test_circadian_with_fade_in_comes_up_to_the_curve(hass, freezer):
    sunset = _sunset(hass)
    freezer.move_to(sunset - timedelta(minutes=30))
    hass.states.async_set("light.ct_off", "off", CT)
    calls = async_mock_service(hass, "light", "turn_on")
    await _setup(hass, ["light.ct_off"], fade_in=True, fade_in_minutes=60)
    sent = _sent(calls)["light.ct_off"]
    assert sent["brightness_pct"] == 50 and sent["color_temp_kelvin"] == 6000   # half of the day value, bulb's max K


async def test_options_flow_switches_mode(hass, lights):
    entry = await _setup(hass, ["light.ct"])
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"lights": ["light.ct"], "mode": "fade_in"})
    assert r["step_id"] == "settings" and "fade_in_brightness" in str(r["data_schema"].schema)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {
        "sunset_offset": 0, "fade_in_minutes": 60, "fade_in_brightness": 50, "fade_in_color": "white",
        "enable_override_detection": True, "restore_on_startup": True})
    assert r["type"] == "create_entry" and entry.options["mode"] == "fade_in" and entry.options["fade_in_brightness"] == 50


async def test_loading_while_home_assistant_starts(hass, lights, caplog):
    """The usual case on a real install: LumaFlow loads before Home Assistant has finished starting."""
    hass.set_state(CoreState.starting)
    entry = await _setup(hass, ["light.ct"])
    assert not lights   # nothing until Home Assistant is up
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert "light.ct" in _sent(lights)
    # Reloading afterwards (as saving options does) must not trip over the spent startup listener.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert "Unable to remove" not in caplog.text and "never awaited" not in caplog.text


DIM = {"supported_color_modes": ["brightness"], "color_mode": "brightness", "brightness": 255, "supported_features": 0}


async def test_colour_temperature_only_leaves_brightness_alone(hass, lights, freezer):
    hass.states.async_set("light.dim", "on", DIM)
    await _setup(hass, ["light.ct", "light.rgb", "light.dim"], adjust="color_temp")
    sent = _sent(lights)
    assert set(sent) == {"light.ct", "light.rgb"}                      # a bulb that only dims has nothing to set
    assert "color_temp_kelvin" in sent["light.ct"] and "brightness_pct" not in sent["light.ct"]
    assert "rgb_color" in sent["light.rgb"] and "brightness_pct" not in sent["light.rgb"]
    assert hass.states.get("switch.lumaflow").attributes["adjusts"] == "color_temp"

    # Dimming by hand isn't an override: brightness is the user's.
    kelvin = sent["light.ct"]["color_temp_kelvin"]
    hass.states.async_set("light.ct", "on", {**CT, "brightness": 20, "color_temp_kelvin": kelvin}, context=Context())
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == []
    lights.clear()
    await _tick(hass, freezer, 60)
    later = _sent(lights)["light.ct"]                                   # still on the curve an hour later
    assert later["color_temp_kelvin"] < kelvin and "brightness_pct" not in later

    # Changing the colour by hand still is.
    hass.states.async_set("light.ct", "on", {**CT, "brightness": 20, "color_temp_kelvin": 5500}, context=Context())
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == ["light.ct"]


async def test_brightness_only_leaves_colour_alone(hass, lights):
    await _setup(hass, ["light.ct", "light.rgb"], adjust="brightness")
    sent = _sent(lights)
    for entity_id in ("light.ct", "light.rgb"):
        assert "brightness_pct" in sent[entity_id]
        assert "color_temp_kelvin" not in sent[entity_id] and "rgb_color" not in sent[entity_id]

    # Picking a colour by hand isn't an override; dimming by hand is.
    level = round(sent["light.ct"]["brightness_pct"] / 100 * 255)
    hass.states.async_set("light.ct", "on", {**CT, "brightness": level, "color_temp_kelvin": 3200}, context=Context())
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == []
    hass.states.async_set("light.ct", "on", {**CT, "brightness": 255, "color_temp_kelvin": 3200}, context=Context())
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == ["light.ct"]


async def _faded_on(hass, freezer, **options):
    """A colour-temperature lamp that LumaFlow fades on from 30 minutes before sunset. Returns the calls."""
    freezer.move_to(_sunset(hass) - timedelta(minutes=30))
    hass.states.async_set("light.ct_off", "off", CT)
    calls = async_mock_service(hass, "light", "turn_on")
    await _setup(hass, ["light.ct_off"], fade_in=True, fade_in_minutes=60, **options)
    return calls


def _report(hass, calls, **attrs):
    """The bulb reports the state LumaFlow last asked for (under LumaFlow's context), with any changes given."""
    call = _call_for(calls, "light.ct_off")
    state = {**CT, "brightness": round(call.data.get("brightness_pct", 100) / 100 * 255),
             "color_temp_kelvin": call.data.get("color_temp_kelvin", CT["color_temp_kelvin"]), **attrs}
    hass.states.async_set("light.ct_off", "on", state, context=call.context)


async def test_fade_in_still_brightens_when_only_colour_is_adjusted(hass, freezer):
    calls = await _faded_on(hass, freezer, adjust="color_temp")
    sent = _sent(calls)["light.ct_off"]
    assert sent["brightness_pct"] == 50 and sent["color_temp_kelvin"] == 6000   # switching on gradually needs a brightness
    _report(hass, calls)
    await hass.async_block_till_done()
    await _tick(hass, freezer, 31)       # the fade ends at sunset, on full brightness
    assert _call_for(calls, "light.ct_off").data["brightness_pct"] == 100
    _report(hass, calls)
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["fading_lights"] == []

    # Nothing new to say about the colour yet (the bulb tops out at 6000 K), so nothing is sent.
    calls.clear()
    await _tick(hass, freezer, 5)
    assert not calls

    # Dimming by hand after the fade isn't an override: the brightness is the user's again.
    hass.states.async_set("light.ct_off", "on", {**CT, "brightness": 51}, context=Context())
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == []
    await _tick(hass, freezer, 120)      # two hours into the wind-down the colour is still following
    after = _call_for(calls, "light.ct_off").data
    assert after["color_temp_kelvin"] < 6000 and "brightness_pct" not in after


async def test_dimming_during_the_fade_is_an_override_in_every_mode(hass, freezer):
    calls = await _faded_on(hass, freezer, adjust="color_temp")
    _report(hass, calls)
    await hass.async_block_till_done()
    hass.states.async_set("light.ct_off", "on", {**CT, "brightness": 10}, context=Context())
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == ["light.ct_off"]


async def test_fade_in_sets_no_colour_when_only_brightness_is_adjusted(hass, freezer):
    calls = await _faded_on(hass, freezer, adjust="brightness")
    sent = _sent(calls)["light.ct_off"]
    assert sent["brightness_pct"] == 50 and "color_temp_kelvin" not in sent and "rgb_color" not in sent


async def test_switching_off_mid_fade_ends_the_fade(hass, freezer):
    calls = await _faded_on(hass, freezer, adjust="color_temp")
    _report(hass, calls)
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["fading_lights"] == ["light.ct_off"]
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.lumaflow"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["fading_lights"] == []

    # Someone sets the lamp while LumaFlow is off; switching it back on hours later must not touch the brightness.
    hass.states.async_set("light.ct_off", "on", {**CT, "brightness": 51}, context=Context())
    await _tick(hass, freezer, 180)
    calls.clear()
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.lumaflow"}, blocking=True)
    await hass.async_block_till_done()
    back = _sent(calls)["light.ct_off"]
    assert "color_temp_kelvin" in back and "brightness_pct" not in back


RGB_REPORTING = {**RGB, "color_mode": "rgb", "supported_color_modes": ["rgb"]}


async def test_colour_bulb_in_colour_temperature_only_mode(hass, lights):
    await _setup(hass, ["light.rgb"], adjust="color_temp")
    call = lights[-1]
    r, g, b = call.data["rgb_color"]
    assert "brightness_pct" not in call.data
    hass.states.async_set("light.rgb", "on", {**RGB_REPORTING, "rgb_color": (r, g, b)}, context=call.context)
    await hass.async_block_till_done()

    # Dimmed by hand, by a bulb that reports its colour dimmed too: the same colour, so not an override.
    hass.states.async_set("light.rgb", "on", {**RGB_REPORTING, "brightness": 64, "rgb_color": (r // 4, g // 4, b // 4)}, context=Context())
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == []
    # A different colour is.
    hass.states.async_set("light.rgb", "on", {**RGB_REPORTING, "brightness": 64, "rgb_color": (0, 80, 255)}, context=Context())
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == ["light.rgb"]


async def test_restoring_a_light_that_is_not_ours_sends_nothing(hass, lights):
    await _setup(hass, ["light.ct"])
    lights.clear()
    await hass.services.async_call(DOMAIN, "restore_lights", {"lights": ["light.rgb"]}, blocking=True)
    await hass.async_block_till_done()
    assert not lights


async def test_what_to_adjust_is_offered_in_setup_and_options(hass, lights):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"name": "Hall", "lights": ["light.ct"]})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {
        "sunset_offset": 0, "transition_speed": "fast", "min_brightness": 5, "max_brightness": 90,
        "min_color_temp": 2400, "max_color_temp": 5000, "adjust": "color_temp"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"enable_override_detection": True, "restore_on_startup": True})
    assert r["type"] == "create_entry" and r["data"]["adjust"] == "color_temp"
    await hass.async_block_till_done()
    entry = r["result"]

    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"lights": ["light.ct"], "mode": "circadian"})
    assert "adjust" in str(r["data_schema"].schema)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {
        "sunset_offset": 0, "transition_speed": "fast", "min_brightness": 5, "max_brightness": 90, "min_color_temp": 2400,
        "max_color_temp": 5000, "adjust": "brightness", "fade_in": False, "fade_in_minutes": 60,
        "enable_override_detection": True, "restore_on_startup": True})
    assert r["type"] == "create_entry" and entry.options["adjust"] == "brightness"
    # The set-level mode has no curve, so it doesn't offer the choice.
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"lights": ["light.ct"], "mode": "fade_in"})
    assert "adjust" not in str(r["data_schema"].schema)


FADE_TO_FULL = {"mode": "fade_in", "fade_in_minutes": 60, "fade_in_brightness": 100, "fade_in_color": "white"}


async def test_saving_the_options_mid_fade_carries_on(hass, freezer):
    """Saving options reloads the entry: the fade resumes, and a light switched off by hand stays off."""
    freezer.move_to(_sunset(hass) - timedelta(minutes=45))
    hass.states.async_set("light.a", "off", CT)
    hass.states.async_set("light.b", "off", CT)
    calls = async_mock_service(hass, "light", "turn_on")
    entry = await _setup(hass, ["light.a", "light.b"], **FADE_TO_FULL)
    assert _sent(calls)["light.a"]["brightness_pct"] == 25
    _report_on(hass, calls, "light.a", CT)
    _report_on(hass, calls, "light.b", CT)
    await hass.async_block_till_done()
    hass.states.async_set("light.b", "off", CT, context=Context())   # switched off by hand
    await _tick(hass, freezer, 15)
    assert _sent(calls)["light.a"]["brightness_pct"] == 50
    _report_on(hass, calls, "light.a", CT)
    await hass.async_block_till_done()

    calls.clear()
    hass.config_entries.async_update_entry(entry, options={**entry.options, "fade_in_brightness": 80})
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["fading_lights"] == ["light.a"]
    sent = _sent(calls)
    assert sent["light.a"]["brightness_pct"] == 40    # halfway to the new level, not left where it was
    assert "light.b" not in sent                      # not switched back on

    _report_on(hass, calls, "light.a", CT)
    calls.clear()
    await _tick(hass, freezer, 30)                    # sunset: the fade finishes on the set level
    sent = _sent(calls)
    assert sent["light.a"]["brightness_pct"] == 80 and "light.b" not in sent
    assert hass.states.get("switch.lumaflow").attributes["fading_lights"] == []


def _stored(entry_id, **data):
    key = f"lumaflow.{entry_id}"
    return key, {"version": 1, "minor_version": 1, "key": key, "data": {
        "day": None, "overridden": [], "fade_day": None, "fade_handled": [], "fading": [], **data}}


async def test_restart_mid_fade_carries_on(hass, freezer, hass_storage):
    """Home Assistant restarts halfway through the fade, with what LumaFlow saved before it stopped."""
    sunset = _sunset(hass)
    freezer.move_to(sunset - timedelta(minutes=30))
    everything = ["light.a", "light.b", "light.c", "light.d"]
    key, saved = _stored("evening", fade_day=(sunset - timedelta(minutes=60)).date().isoformat(),
                         fade_handled=everything, fading=["light.a", "light.c", "light.d"])
    hass_storage[key] = saved
    hass.states.async_set("light.a", "on", {**CT, "brightness": 64})   # was fading on, a quarter of the way up
    hass.states.async_set("light.b", "off", CT)                        # switched off by hand before the restart
    hass.states.async_set("light.c", "off", CT)                        # was fading on, switched off during it
    hass.states.async_set("light.d", "unavailable")                    # was fading on, not back yet
    calls = async_mock_service(hass, "light", "turn_on")

    hass.set_state(CoreState.starting)
    entry = MockConfigEntry(domain=DOMAIN, title="LumaFlow", entry_id="evening", data={"lights": everything},
                            options=FADE_TO_FULL)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()

    sent = _sent(calls)
    assert set(sent) == {"light.a"} and sent["light.a"]["brightness_pct"] == 50   # on with the fade, not stuck at 25%
    assert hass.states.get("switch.lumaflow").attributes["fading_lights"] == ["light.a", "light.d"]

    # The slow one comes back on, where it was left: it carries on too.
    _report_on(hass, calls, "light.a", CT)
    hass.states.async_set("light.d", "on", {**CT, "brightness": 64})
    # One switched on by hand after it was switched off is no longer LumaFlow's.
    hass.states.async_set("light.c", "on", CT, context=Context())
    calls.clear()
    await _tick(hass, freezer, 15)
    sent = _sent(calls)
    assert set(sent) == {"light.a", "light.d"} and sent["light.d"]["brightness_pct"] == 75
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == []


async def test_restart_the_next_day_starts_afresh(hass, freezer, hass_storage):
    sunset = _sunset(hass)
    freezer.move_to(sunset - timedelta(minutes=30))
    yesterday = (sunset - timedelta(days=1)).date().isoformat()
    key, saved = _stored("evening", day=yesterday, overridden=["light.a"], fade_day=yesterday,
                         fade_handled=["light.a", "light.b"], fading=["light.b"])
    hass_storage[key] = saved
    hass.states.async_set("light.a", "off", CT)
    hass.states.async_set("light.b", "off", CT)
    calls = async_mock_service(hass, "light", "turn_on")
    entry = MockConfigEntry(domain=DOMAIN, title="LumaFlow", entry_id="evening",
                            data={"lights": ["light.a", "light.b"]}, options=FADE_TO_FULL)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert set(_sent(calls)) == {"light.a", "light.b"}               # today's fade, for both
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == []


async def test_overrides_are_saved_and_removed_with_the_entry(hass, lights, hass_storage):
    entry = await _setup(hass, ["light.ct", "light.rgb"])
    hass.states.async_set("light.ct", "on", {**CT, "brightness": 10}, context=Context())   # dimmed by hand
    await hass.async_block_till_done()
    lights.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("switch.lumaflow").attributes["overridden_lights"] == ["light.ct"]
    assert set(_sent(lights)) == {"light.rgb"}                       # the one changed by hand is still left alone
    assert hass_storage[f"lumaflow.{entry.entry_id}"]["data"]["overridden"] == ["light.ct"]

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert f"lumaflow.{entry.entry_id}" not in hass_storage


async def test_reload_mid_fade_without_restore_on_startup(hass, freezer):
    """With "back on the curve at startup" off, lights that are on are left alone, but not the ones fading on."""
    freezer.move_to(_sunset(hass) - timedelta(minutes=45))
    hass.states.async_set("light.a", "off", CT)
    hass.states.async_set("light.on", "on", CT)
    calls = async_mock_service(hass, "light", "turn_on")
    entry = await _setup(hass, ["light.a", "light.on"], fade_in=True, fade_in_minutes=60, restore_on_startup=False)
    await _tick(hass, freezer, 1)                     # nothing is sent at startup with this off: the next minute
    before = _sent(calls)["light.a"]["brightness_pct"]
    _report_on(hass, calls, "light.a", CT)
    await hass.async_block_till_done()
    calls.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    sw = hass.states.get("switch.lumaflow").attributes
    assert sw["overridden_lights"] == ["light.on"] and sw["fading_lights"] == ["light.a"]
    await _tick(hass, freezer, 15)
    assert set(_sent(calls)) == {"light.a"} and _sent(calls)["light.a"]["brightness_pct"] > before
