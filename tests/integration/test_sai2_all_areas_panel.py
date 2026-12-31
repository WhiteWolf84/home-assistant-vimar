"""The panel of all the SAI2 areas: one PIN check, one command, one confirmation.

Uses the fake control unit of test_sai2_multi_area_call, with a command that
takes several areas as the real one does. On hardware (2026-12-25) one command
with groups=00000111 armed and disarmed three areas, all confirmed after 3.2 s.
"""

import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.components.alarm_control_panel import AlarmControlPanelState as State
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from custom_components.vimar import alarm_control_panel as acp  # noqa: E402
from custom_components.vimar.sai2_ids import is_sai2_unique_id  # noqa: E402
from tests.integration.test_sai2_multi_area_call import (  # noqa: E402
    AREAS,
    AWAY,
    DISARMED,
    GARAGE,
    GIORNO,
    INDEX,
    LAG,
    NIGHT,
    NOTTE,
    PIN,
    PIN_CHECK,
    SOAP,
    USER,
    WRONG_PIN,
    _setup,
)

pytestmark = pytest.mark.integration  # Home Assistant required

TRIGGERED = "00100011"


def _all(monkeypatch, live, ignored=()):
    """The panel of all the areas; `ignored` areas never carry out a command."""
    clock, unit, connection, areas = _setup(monkeypatch, live)
    sent: list[tuple[int, list[int]]] = []

    def _set_areas(command, indexes, pin):
        sent.append((command, list(indexes)))
        clock.now += SOAP
        for gid, index in INDEX.items():
            if index in indexes and gid not in ignored:
                unit.history[gid].append((clock.now + LAG, acp_bitmask(command)))
        return acp._SAI2_OK

    connection.set_sai2_areas_status.side_effect = _set_areas

    panel = acp.VimarAllAreasAlarmControlPanel(
        areas[GIORNO].coordinator,
        list(areas.values()),
        {USER: PIN},
        "",
        areas[GIORNO]._pin_cache,
        "vimar_casa_sai2_all_areas",
    )
    panel.hass = areas[GIORNO].hass
    panel._attr_name = "All areas"
    panel._context = Context(user_id=USER)
    panel._localized_exception = areas[GIORNO]._localized_exception
    written: list[State | None] = []
    panel.async_write_ha_state = MagicMock(side_effect=lambda: written.append(panel.alarm_state))
    return SimpleNamespace(
        clock=clock,
        unit=unit,
        connection=connection,
        areas=areas,
        panel=panel,
        sent=sent,
        written=written,
        project=areas[GIORNO].coordinator.vimarproject,
    )


def acp_bitmask(command):
    return {0: DISARMED, 1: AWAY, 2: "00000101", 3: NIGHT}[command]


def _states(env):
    return {gid: area.alarm_state for gid, area in env.areas.items()}


async def test_disarm_with_a_siren_is_one_check_and_one_command(monkeypatch):
    env = _all(monkeypatch, {GIORNO: AWAY, NOTTE: AWAY, GARAGE: TRIGGERED})
    assert env.panel.alarm_state is State.TRIGGERED

    await env.panel.async_alarm_disarm()

    assert env.sent == [(0, [1, 2, 3])]
    assert env.connection.authenticate_sai2_pin.call_count == 1
    assert set(_states(env).values()) == {State.DISARMED}
    assert env.written[0] is State.TRIGGERED or env.written[0] is State.DISARMING
    assert env.written[-1] is State.DISARMED
    # The time of ONE area, not of three.
    assert env.clock.now < PIN_CHECK + SOAP + LAG + 2.5
    assert env.project.sai2_optimistic_until == {}


async def test_disarm_is_sent_to_every_area_even_if_already_disarmed(monkeypatch):
    env = _all(monkeypatch, {g: DISARMED for g in AREAS})
    await env.panel.async_alarm_disarm()
    assert env.sent == [(0, [1, 2, 3])]


async def test_arm_leaves_alone_the_areas_already_in_that_mode(monkeypatch):
    env = _all(monkeypatch, {GIORNO: AWAY, NOTTE: DISARMED, GARAGE: DISARMED})
    await env.panel.async_alarm_arm_away()
    assert env.sent == [(1, [2, 3])]
    assert env.panel.alarm_state is State.ARMED_AWAY


async def test_arm_with_nothing_to_do_sends_nothing(monkeypatch):
    env = _all(monkeypatch, {g: AWAY for g in AREAS})
    await env.panel.async_alarm_arm_away()
    assert env.sent == []
    assert env.panel.alarm_state is State.ARMED_AWAY
    assert env.project.sai2_optimistic_until == {}


async def test_switching_mode_disarms_only_the_areas_that_need_it(monkeypatch):
    env = _all(monkeypatch, {GIORNO: NIGHT, NOTTE: NIGHT, GARAGE: DISARMED})
    await env.panel.async_alarm_arm_away()
    assert env.sent == [(0, [1, 2]), (1, [1, 2, 3])]
    assert env.connection.authenticate_sai2_pin.call_count == 2  # one per command
    assert set(_states(env).values()) == {State.ARMED_AWAY}
    assert State.DISARMED not in env.written  # the intermediate step stays hidden


async def test_an_area_that_does_not_obey_is_named_and_shown_armed(monkeypatch):
    env = _all(monkeypatch, {g: AWAY for g in AREAS}, ignored=(NOTTE,))
    with pytest.raises(HomeAssistantError) as err:
        await env.panel.async_alarm_disarm()
    assert err.value.translation_key == "sai2_disarm_not_confirmed"
    assert err.value.translation_placeholders["area"] == "Reparto Notte"
    assert _states(env) == {
        GIORNO: State.DISARMED,
        NOTTE: State.ARMED_AWAY,
        GARAGE: State.DISARMED,
    }
    assert env.panel.alarm_state is State.ARMED_CUSTOM_BYPASS  # never "disarmed"
    assert env.sent == [(0, [1, 2, 3])]  # not sent again
    assert env.project.sai2_optimistic_until == {}


async def test_lost_intermediate_disarm_sends_no_arm(monkeypatch):
    env = _all(monkeypatch, {GIORNO: NIGHT, NOTTE: DISARMED, GARAGE: DISARMED}, ignored=(GIORNO,))
    with pytest.raises(HomeAssistantError) as err:
        await env.panel.async_alarm_arm_away()
    assert err.value.translation_key == "sai2_arm_not_confirmed"
    assert env.sent == [(0, [1])]
    # Nothing was sent to the other two: they keep their value, not unknown.
    assert _states(env) == {
        GIORNO: State.ARMED_NIGHT,
        NOTTE: State.DISARMED,
        GARAGE: State.DISARMED,
    }


async def test_wrong_pin_sends_nothing(monkeypatch):
    env = _all(monkeypatch, {g: AWAY for g in AREAS})
    with pytest.raises(ServiceValidationError) as err:
        await env.panel.async_alarm_disarm(WRONG_PIN)
    assert err.value.translation_key == "sai2_wrong_pin"
    assert env.sent == []
    assert env.panel.alarm_state is State.ARMED_AWAY
    assert env.project.sai2_optimistic_until == {}


async def test_rejected_command_shows_the_real_state(monkeypatch):
    env = _all(monkeypatch, {g: AWAY for g in AREAS})
    env.connection.set_sai2_areas_status.side_effect = None
    env.connection.set_sai2_areas_status.return_value = "FSMC-007"
    with pytest.raises(HomeAssistantError) as err:
        await env.panel.async_alarm_disarm()
    assert err.value.translation_key == "sai2_command_rejected"
    assert set(_states(env).values()) == {State.ARMED_AWAY}


async def test_cancelled_command_leaves_unknown_and_releases_everything(monkeypatch):
    env = _all(monkeypatch, {g: AWAY for g in AREAS})
    task = asyncio.create_task(env.panel.async_alarm_disarm())
    while not env.sent:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert env.panel.alarm_state is None  # never the pre-command value
    assert env.project.sai2_optimistic_until == {}
    assert not any(area._command_lock.locked() for area in env.areas.values())


async def test_waits_for_a_command_in_progress_on_one_area(monkeypatch):
    env = _all(monkeypatch, {g: DISARMED for g in AREAS})
    env.areas[GIORNO]._context = Context(user_id=USER)
    arm = asyncio.create_task(env.areas[GIORNO].async_alarm_arm_away())
    while not env.unit.commands:
        await asyncio.sleep(0)
    await asyncio.gather(arm, env.panel.async_alarm_disarm())
    assert env.unit.sent() == [(1, 1)]
    assert env.sent == [(0, [1, 2, 3])]
    assert set(_states(env).values()) == {State.DISARMED}
    assert env.unit.value(GIORNO) == DISARMED


async def test_areas_disabled_in_the_registry_are_still_commanded(monkeypatch):
    env = _all(monkeypatch, {g: AWAY for g in AREAS})
    for area in env.areas.values():
        area.hass = None  # what Home Assistant leaves on a disabled entity
        area.async_write_ha_state.side_effect = RuntimeError("hass is None")
    await env.panel.async_alarm_disarm()
    assert env.panel.alarm_state is State.DISARMED
    assert env.written[-1] is State.DISARMED


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ((DISARMED, DISARMED, DISARMED), State.DISARMED),
        (("00010000", DISARMED, DISARMED), State.DISARMED),  # alarm memory only
        ((AWAY, AWAY, AWAY), State.ARMED_AWAY),
        ((AWAY, DISARMED, DISARMED), State.ARMED_CUSTOM_BYPASS),
        ((AWAY, NIGHT, AWAY), State.ARMED_CUSTOM_BYPASS),
        ((None, DISARMED, DISARMED), None),
        ((None, DISARMED, TRIGGERED), State.TRIGGERED),
    ],
)
def test_combined_state(monkeypatch, values, expected):
    env = _all(monkeypatch, dict(zip(AREAS, values, strict=True)))
    assert env.panel.alarm_state is expected


@pytest.mark.parametrize("prefix", ["", "casa_"])
def test_unique_id_is_protected_when_the_sai2_load_fails(prefix):
    assert is_sai2_unique_id(f"vimar_{prefix}sai2_all_areas")


@pytest.mark.parametrize(("areas", "expected"), [(1, 1), (2, 3), (4, 5)])
async def test_panel_exists_only_with_more_than_one_area(monkeypatch, areas, expected):
    coordinator = MagicMock(entity_unique_id_prefix="casa", devices_for_platform={})
    coordinator.vimarproject.sai2_groups = {
        str(1000 + n): {"name": f"Area {n}", "index": n, "children": {}}
        for n in range(1, areas + 1)
    }
    entry = MagicMock(entry_id="e", data={}, options={})
    monkeypatch.setattr(acp.dr, "async_get", MagicMock())
    added: list = []
    await acp.async_setup_entry(
        MagicMock(data={acp.DOMAIN: {"e": coordinator}}), entry, added.extend
    )
    assert len(added) == expected
    assert coordinator.devices_for_platform[acp.CURR_PLATFORM] == added
    if areas > 1:
        assert added[-1].unique_id == "vimar_casa_sai2_all_areas"
        assert added[-1].translation_key == "all_areas"
