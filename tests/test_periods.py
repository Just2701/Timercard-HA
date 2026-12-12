"""Tests for several time slots ("periods") per day."""

from datetime import datetime

from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.timercard.const import DOMAIN
from custom_components.timercard.schedule import is_active, next_moment, slots_overlap


def _local(*args: int) -> datetime:
    return dt_util.as_utc(datetime(*args, tzinfo=dt_util.get_default_time_zone()))


def _slot(on: str, off: str | None = None, **off_extra) -> dict:
    slot = {"on": {"type": "time", "time": on}}
    if off is not None:
        slot["off"] = {"mode": "time", "type": "time", "time": off}
    if off_extra:
        slot["off"] = {"mode": "duration", **off_extra}
    return slot


MORNING_EVENING = [_slot("07:30", "09:00"), _slot("15:34", "23:30")]

# 2026-11-23 is a Monday, 2026-11-29 a Sunday.


async def test_two_slots_every_day(hass: HomeAssistant) -> None:
    """07:30–09:00 and 15:34–23:30: on, off, on, off."""
    timer = {"days": [0, 1, 2, 3, 4, 5, 6], "periods": MORNING_EVENING}
    now = _local(2026, 11, 23, 7, 0)
    moments = []
    for _ in range(4):
        on = next_moment(hass, timer, "on", now)
        off = next_moment(hass, timer, "off", now)
        event, now = ("on", on) if on < off else ("off", off)
        moments.append((event, dt_util.as_local(now).strftime("%H:%M")))
    assert moments == [("on", "07:30"), ("off", "09:00"), ("on", "15:34"), ("off", "23:30")]
    assert is_active(hass, timer, _local(2026, 11, 23, 8, 0))
    assert not is_active(hass, timer, _local(2026, 11, 23, 12, 0))
    assert is_active(hass, timer, _local(2026, 11, 23, 16, 0))


async def test_sunday_override_with_one_slot(hass: HomeAssistant) -> None:
    """Mon–Sat two slots, Sunday only the evening slot."""
    timer = {
        "days": [0, 1, 2, 3, 4, 5],
        "periods": MORNING_EVENING,
        "overrides": [{"days": [6], "periods": [_slot("15:34", "23:30")]}],
    }
    sunday_morning = _local(2026, 11, 29, 6, 0)
    assert next_moment(hass, timer, "on", sunday_morning) == _local(2026, 11, 29, 15, 34)
    assert not is_active(hass, timer, _local(2026, 11, 29, 8, 0))
    monday_morning = _local(2026, 11, 30, 6, 0)
    assert next_moment(hass, timer, "on", monday_morning) == _local(2026, 11, 30, 7, 30)


async def test_last_slot_over_midnight(hass: HomeAssistant) -> None:
    """12:00–14:00 plus a night slot 22:00–06:00 that ends the next morning."""
    timer = {"days": [0, 1, 2, 3, 4, 5, 6], "periods": [_slot("12:00", "14:00"), _slot("22:00", "06:00")]}
    assert next_moment(hass, timer, "off", _local(2026, 11, 23, 22, 30)) == _local(2026, 11, 24, 6, 0)
    assert is_active(hass, timer, _local(2026, 11, 24, 3, 0))
    assert is_active(hass, timer, _local(2026, 11, 24, 13, 0))
    assert not is_active(hass, timer, _local(2026, 11, 24, 7, 0))
    assert slots_overlap("on_off", [(p["on"], p["off"]) for p in timer["periods"]]) is None


async def test_only_on_with_two_slots(hass: HomeAssistant) -> None:
    """Action "on": two on moments a day, never an off."""
    timer = {"action": "on", "days": [0, 1, 2, 3, 4, 5, 6], "periods": [_slot("07:00"), _slot("18:00")]}
    assert next_moment(hass, timer, "on", _local(2026, 11, 23, 8, 0)) == _local(2026, 11, 23, 18, 0)
    assert next_moment(hass, timer, "off", _local(2026, 11, 23, 8, 0)) is None


async def test_duration_after_sunset_in_second_slot(hass: HomeAssistant) -> None:
    """Second slot: on at sunset, off 90 minutes later."""
    hass.config.latitude = 52.37
    hass.config.longitude = 4.89
    timer = {
        "days": [0, 1, 2, 3, 4, 5, 6],
        "periods": [
            _slot("07:30", "09:00"),
            {"on": {"type": "sunset", "offset": 0}, "off": {"mode": "duration", "duration": 90}},
        ],
    }
    noon = _local(2026, 11, 23, 12, 0)
    on = next_moment(hass, timer, "on", noon)
    assert 15 <= dt_util.as_local(on).hour <= 17
    assert (next_moment(hass, timer, "off", noon) - on).total_seconds() == 90 * 60


def test_overlap_check() -> None:
    """Overlapping slots are found, touching ones are fine."""
    def slots(*pairs):
        return [({"type": "time", "time": a}, {"mode": "time", "type": "time", "time": b}) for a, b in pairs]

    assert slots_overlap("on_off", slots(("08:00", "10:00"), ("09:00", "11:00"))) == ("08:00–10:00", "09:00–11:00")
    assert slots_overlap("on_off", slots(("08:00", "10:00"), ("10:00", "11:00"))) is None
    # A night slot may not run into the first slot of the (next) day
    assert slots_overlap("on_off", slots(("05:00", "07:00"), ("22:00", "06:00"))) == ("22:00–06:00", "05:00–07:00")
    # Sunrise/sunset slots are not checked (they move through the year)
    sun = [({"type": "sunset"}, {"mode": "time", "type": "time", "time": "23:00"})]
    assert slots_overlap("on_off", slots(("20:00", "22:00")) + sun) is None


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_websocket_two_slots_fire(
    hass: HomeAssistant, hass_ws_client, freezer: FrozenDateTimeFactory
) -> None:
    """Created over websocket, the four moments really switch the device."""
    client = await hass_ws_client(hass)
    freezer.move_to(_local(2026, 11, 23, 7, 0))
    await _setup(hass)
    on_calls = async_mock_service(hass, "switch", "turn_on")
    off_calls = async_mock_service(hass, "switch", "turn_off")

    await client.send_json_auto_id(
        {
            "type": "timercard/create",
            "name": "Voordeur stopcontact",
            "entities": ["switch.voordeur"],
            "periods": MORNING_EVENING,
        }
    )
    msg = await client.receive_json()
    assert msg["success"], msg
    timer = msg["result"]
    # on/off mirror the first slot for older readers
    assert timer["on"]["time"] == "07:30" and timer["off"]["time"] == "09:00"
    assert [p["next_on"] for p in timer["groups"][0]["periods"]] == [
        _local(2026, 11, 23, 7, 30).isoformat(),
        _local(2026, 11, 23, 15, 34).isoformat(),
    ]
    attrs = hass.states.get("switch.timercard_voordeur_stopcontact").attributes
    assert len(attrs["periods"]) == 2

    for hhmm in ((7, 30), (9, 0), (15, 34), (23, 30)):
        freezer.move_to(_local(2026, 11, 23, *hhmm, 1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert len(on_calls) == 2
    assert len(off_calls) == 2


async def test_websocket_rejects_overlap(hass: HomeAssistant, hass_ws_client) -> None:
    """Overlapping slots are refused with a clear message."""
    await _setup(hass)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {
            "type": "timercard/create",
            "entities": ["switch.a"],
            "periods": [_slot("08:00", "10:00"), _slot("09:00", "11:00")],
        }
    )
    msg = await client.receive_json()
    assert not msg["success"]
    assert msg["error"]["message"] == "Time slots overlap: 08:00–10:00 and 09:00–11:00"

    # More than 4 slots is refused too
    await client.send_json_auto_id(
        {
            "type": "timercard/create",
            "entities": ["switch.a"],
            "periods": [_slot(f"0{h}:00", f"0{h}:30") for h in range(5)],
        }
    )
    assert not (await client.receive_json())["success"]


async def test_restart_inside_second_slot(
    hass: HomeAssistant, hass_storage, freezer: FrozenDateTimeFactory
) -> None:
    """Home Assistant starts at 16:00, inside 15:34–23:30: the device goes on."""
    freezer.move_to(_local(2026, 11, 23, 16, 0))
    hass_storage[DOMAIN] = {
        "version": 1,
        "key": DOMAIN,
        "data": {
            "timers": [
                {
                    "id": "voordeur",
                    "name": "Voordeur",
                    "enabled": True,
                    "action": "on_off",
                    "entities": ["switch.voordeur"],
                    "days": [0, 1, 2, 3, 4, 5, 6],
                    "on": MORNING_EVENING[0]["on"],
                    "off": MORNING_EVENING[0]["off"],
                    "periods": MORNING_EVENING,
                    "options": {},
                }
            ]
        },
    }
    hass.set_state(CoreState.starting)
    await _setup(hass)
    on_calls = async_mock_service(hass, "switch", "turn_on")
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert len(on_calls) == 1
    assert on_calls[0].data == {"entity_id": ["switch.voordeur"]}


async def test_no_restore_when_added_while_running(
    hass: HomeAssistant, hass_storage, freezer: FrozenDateTimeFactory
) -> None:
    """Adding/reloading Timercard while HA runs does not switch anything."""
    freezer.move_to(_local(2026, 11, 23, 16, 0))
    hass_storage[DOMAIN] = {
        "version": 1, "key": DOMAIN,
        "data": {"timers": [{
            "id": "x", "name": "X", "enabled": True, "entities": ["switch.x"],
            "days": [0, 1, 2, 3, 4, 5, 6], "on": MORNING_EVENING[1]["on"],
            "off": MORNING_EVENING[1]["off"], "options": {},
        }]},
    }
    on_calls = async_mock_service(hass, "switch", "turn_on")
    await _setup(hass)
    await hass.async_block_till_done()
    assert len(on_calls) == 0
