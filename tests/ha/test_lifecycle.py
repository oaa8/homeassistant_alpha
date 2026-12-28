"""Setup, reload, options and storage, inside a real Home Assistant.

The hub is the scripted one from tests/fake_hub.py, on loopback.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest

pytest.importorskip(
    "pytest_homeassistant_custom_component",
    reason="needs a real Home Assistant; see CONTRIBUTING.md",
)

from fake_hub import FakeDevice, FakeHub
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import CoreState, State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache,
)

from custom_components.deako import probe
from custom_components.deako.const import DOMAIN, PROBE_DATA
from custom_components.deako.probe_store import DeakoProbeStore
from custom_components.deako.pydeako.deako import _deako as driver

DIMMER, SWITCH = "dimmer", "switch"
PROBE_SWITCH = "switch.deako_hub_reachability_probe"


@pytest.fixture(autouse=True)
def environment(
    enable_custom_integrations, socket_enabled, mock_async_zeroconf, monkeypatch,
):
    """Loopback only.

    The manifest depends on zeroconf, and Home Assistant would otherwise start
    the real one and browse whatever network the tests are run on.
    """
    monkeypatch.setattr(driver, "DEVICE_LIST_POLLING_INTERVAL_S", 0.01)
    monkeypatch.setattr(driver, "DEVICE_FOUND_POLLING_INTERVAL_S", 0.01)
    monkeypatch.setattr(probe, "PROBE_SPACING_S", 0.05)


@pytest.fixture
async def hub():
    fake = FakeHub(FakeDevice(DIMMER, dim=50), FakeDevice(SWITCH))
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
async def entry(hass, hub):
    mock = MockConfigEntry(
        domain=DOMAIN, version=2, entry_id="entry",
        data={"ip_address": "127.0.0.1", "port": hub.port},
    )
    mock.add_to_hass(hass)
    yield mock
    if mock.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(mock.entry_id)


async def set_up(hass, entry) -> bool:
    loaded = await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return loaded


async def until(predicate, timeout: float = 5) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def prober(hass) -> probe.DeakoProber:
    return hass.data[PROBE_DATA]["entry"]


async def call(hass, domain, service, entity_id, **data) -> None:
    await hass.services.async_call(
        domain, service, {"entity_id": entity_id, **data}, blocking=True,
    )


# -- what the probe remembers ------------------------------------------------


async def test_a_probe_turned_off_stays_off_when_its_switch_is_disabled(hass, entry):
    await set_up(hass, entry)
    await call(hass, "switch", "turn_off", PROBE_SWITCH)
    er.async_get(hass).async_update_entity(
        PROBE_SWITCH, disabled_by=er.RegistryEntryDisabler.USER,
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(PROBE_SWITCH) is None
    assert prober(hass).enabled is False


async def test_reloading_during_a_pass_does_not_earn_another(
    hass, entry, hub, monkeypatch,
):
    monkeypatch.setattr(probe, "PASS_SETTLE_S", 0.2)
    await set_up(hass, entry)
    prober(hass).request_census()
    await until(lambda: prober(hass).last_pass_at)
    outcome = f"sensor.light_{hub.commands[0][0]}_last_probe_outcome"
    await until(lambda: hass.states.get(outcome).state == "answered")

    monkeypatch.setattr(probe, "FIRST_PASS_DELAY_S", 0)
    monkeypatch.setattr(probe, "PROBE_SPACING_S", 0.5)
    await until(lambda: not prober(hass)._client.pending_witness)
    prober(hass)._client.last_command.clear()
    prober(hass)._next_due = 0
    prober(hass)._wake.set()
    await until(lambda: len(hub.commands) == 3)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await asyncio.sleep(0.7)

    assert len(hub.commands) == 3
    assert hass.states.get(outcome).state == "unknown", (
        "the earlier verdict does not belong to the write that was cut short"
    )


async def test_the_budget_belongs_to_the_hub_it_was_spent_on(hass, entry, hub):
    await set_up(hass, entry)
    await prober(hass)._settings.async_record_attempt(dt_util.utcnow())
    other = FakeHub(FakeDevice(SWITCH))
    await other.start()
    try:
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        await hass.config_entries.options.async_configure(
            flow["flow_id"], {"ip_address": "127.0.0.1", "port": other.port},
        )
        await hass.async_block_till_done()
        assert prober(hass)._settings.last_attempt_at is None
        await hass.config_entries.async_unload(entry.entry_id)
        hass.config_entries.async_update_entry(
            entry, data={"ip_address": "127.0.0.1", "port": hub.port},
        )
        await set_up(hass, entry)
        assert prober(hass)._settings.last_attempt_at is not None
    finally:
        await other.stop()


async def test_the_budget_survives_respelling_the_host_name(hass):
    before = DeakoProbeStore(hass, "entry", "DEAKO.local.:23")
    await before.async_record_attempt(dt_util.utcnow())
    after = DeakoProbeStore(hass, "entry", "deako.local:23")
    await after.async_load()
    assert after.last_attempt_at is not None


async def test_the_counts_beside_the_result_survive_a_reload(
    hass, entry, hub, monkeypatch,
):
    monkeypatch.setattr(probe, "PASS_SETTLE_S", 2.2)
    hub.devices[SWITCH].ack_delay = None
    await set_up(hass, entry)
    prober(hass).request_census()
    await until(lambda: prober(hass).last_pass_at)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    result = hass.states.get("sensor.deako_hub_devices_not_answering_last_probe")
    assert result.state == "0"
    assert result.attributes["not_acknowledged"] == 1


@pytest.mark.parametrize("suffix", ["+00:00", ""])
async def test_the_first_run_takes_over_what_the_entities_remembered(
    hass, entry, suffix,
):
    registry = er.async_get(hass)
    switch = registry.async_get_or_create(
        "switch", DOMAIN, "entry_probe_enabled", config_entry=entry,
    ).entity_id
    last_pass = registry.async_get_or_create(
        "sensor", DOMAIN, "entry_last_probe_pass", config_entry=entry,
    ).entity_id
    await hass.config.async_set_time_zone("UTC")
    when = (dt_util.utcnow() - timedelta(minutes=20)).replace(microsecond=0)
    hass.set_state(CoreState.starting)
    mock_restore_cache(hass, [
        State(switch, "off"),
        State(last_pass, when.replace(tzinfo=None).isoformat() + suffix),
    ])
    await set_up(hass, entry)

    assert prober(hass).enabled is False
    assert prober(hass)._settings.last_attempt_at == when


async def test_removing_the_entry_removes_what_was_remembered(
    hass, entry, hass_storage,
):
    await set_up(hass, entry)
    assert "deako.probe.entry" in hass_storage
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert "deako.probe.entry" not in hass_storage


# -- setup, options and unload -----------------------------------------------


async def test_a_corrected_address_takes_effect_after_a_failed_setup(hass, hub):
    entry = MockConfigEntry(domain=DOMAIN, version=2, entry_id="entry", data={})
    entry.add_to_hass(hass)
    assert not await set_up(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR

    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {"ip_address": "127.0.0.1", "port": hub.port},
    )
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_failed_setup_gives_the_hub_its_slot_back(hass, entry, hub):
    with patch.object(
        hass.config_entries, "async_forward_entry_setups",
        side_effect=_forward_then_fail(hass),
    ):
        assert not await set_up(hass, entry)
    await until(lambda: hub.open_connections == 0)
    assert hass.data[DOMAIN] == hass.data[PROBE_DATA] == {}

    assert await hass.config_entries.async_reload(entry.entry_id), (
        "nothing is left in the way of a retry"
    )


def _forward_then_fail(hass):
    forward = hass.config_entries.async_forward_entry_setups

    async def fail(entry, platforms):
        await forward(entry, platforms[:2])
        raise RuntimeError("a platform could not be imported")

    return fail


async def test_cancelling_setup_gives_the_hub_its_slot_back(hass, entry, hub):
    hub.ignore_list_requests = 1
    setup = hass.async_create_task(
        hass.config_entries.async_setup(entry.entry_id)
    )
    await until(lambda: hub.list_requests)
    setup.cancel()
    await asyncio.gather(setup, return_exceptions=True)
    await until(lambda: hub.open_connections == 0)


async def test_a_failed_unload_keeps_what_is_left_working(hass, entry, hub):
    """Platforms unload separately, so one failing leaves the others gone."""
    await set_up(hass, entry)
    unload = hass.config_entries.async_unload_platforms

    async def all_but_lights(entry, platforms):
        await unload(entry, [p for p in platforms if p != "light"])
        return False

    with patch.object(
        hass.config_entries, "async_unload_platforms", side_effect=all_but_lights,
    ):
        assert not await hass.config_entries.async_unload(entry.entry_id)

    await call(hass, "light", "turn_on", "light.light_switch")
    await until(lambda: hub.sent_to(SWITCH) == [True])
    assert prober(hass)._task is None, "its off switch is no longer there"
    await hass.data[DOMAIN]["entry"].disconnect()


async def test_shutting_down_stops_a_pass_in_flight(hass, entry, hub, monkeypatch):
    monkeypatch.setattr(probe, "FIRST_PASS_DELAY_S", 0)
    monkeypatch.setattr(probe, "PROBE_SPACING_S", 0.3)
    await set_up(hass, entry)
    await until(lambda: hub.commands)
    task = prober(hass)._task
    await hass.async_stop(force=True)
    assert task.done()
    assert len(hub.commands) == 1


async def test_shutting_down_leaves_no_retry_behind(hass, entry, hub, monkeypatch):
    monkeypatch.setattr(driver, "WITNESS_WINDOW_S", 0.1)
    monkeypatch.setattr(driver, "RETRY_DELAY_S", 0.2)
    hub.devices[DIMMER].event_delay = hub.devices[SWITCH].event_delay = None
    await set_up(hass, entry)
    client = hass.data[DOMAIN]["entry"]
    await call(hass, "light", "turn_on", "light.light_switch")
    await until(lambda: client.pending_retry)
    await call(hass, "light", "turn_on", "light.light_dimmer")
    await hass.async_stop(force=True)
    await asyncio.sleep(0.5)  # past one pending retry, and one not yet due
    assert len(hub.commands) == 2


# -- lights ------------------------------------------------------------------


@pytest.mark.parametrize(("brightness", "dim"), [(1, 1), (128, 50), (255, 100)])
async def test_brightness_is_sent_as_a_whole_percentage_above_zero(
    hass, entry, hub, brightness, dim,
):
    await set_up(hass, entry)
    await call(hass, "light", "turn_on", "light.light_dimmer", brightness=brightness)
    await until(lambda: hub.commands)
    sent = hub.commands[0][1]["dim"]
    assert sent == dim
    assert isinstance(sent, int)


async def test_a_light_is_called_only_while_home_assistant_has_it(hass, entry, hub):
    await set_up(hass, entry)
    client = hass.data[DOMAIN]["entry"]
    assert "callback" in client.get_devices()[SWITCH]
    hub.press(SWITCH, True)
    await until(lambda: hass.states.get("light.light_switch").state == "on")

    er.async_get(hass).async_remove("light.light_switch")
    await hass.async_block_till_done()
    assert "callback" not in client.get_devices()[SWITCH]
    assert SWITCH not in client.optimistic_callbacks
    assert "callback" in client.get_devices()[DIMMER]
