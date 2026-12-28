"""The reachability probe must never undo what somebody just asked for.

Drives the shipped driver and probe over a real socket against a scripted hub
(see fake_hub.py), with every production delay shortened in proportion. Home
Assistant is not needed: the probe and the driver do not import it.
"""
from __future__ import annotations

import asyncio
import importlib
import sys
import time
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fake_hub import FakeDevice, FakeHub

# Loaded under another name so that the integration's own __init__, which does
# import Home Assistant, is never run.
_PACKAGE = "deako_without_home_assistant"
if _PACKAGE not in sys.modules:
    package = types.ModuleType(_PACKAGE)
    package.__path__ = [
        str(Path(__file__).resolve().parents[1] / "custom_components" / "deako")
    ]
    sys.modules[_PACKAGE] = package
driver = importlib.import_module(f"{_PACKAGE}.pydeako.deako._deako")
manager = importlib.import_module(f"{_PACKAGE}.pydeako.deako._manager")
connection = importlib.import_module(f"{_PACKAGE}.pydeako.deako.utils._connection")
probe = importlib.import_module(f"{_PACKAGE}.probe")

A, B = "aaaa", "bbbb"
WINDOW = 0.4
RETRY = 0.3


class Settings:
    """Remembers in memory what the integration keeps in storage."""

    def __init__(self, last_attempt_at: datetime | None = None) -> None:
        self.enabled = True
        self.last_attempt_at = last_attempt_at

    async def async_set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled

    async def async_record_attempt(self, when: datetime) -> None:
        self.last_attempt_at = when


@pytest.fixture(autouse=True)
def short_delays(monkeypatch):
    for module, name, value in (
        (driver, "WITNESS_WINDOW_S", WINDOW),
        (driver, "ACK_WINDOW_S", 0.15),
        (driver, "RETRY_DELAY_S", RETRY),
        (driver, "RESYNC_REPLY_TIMEOUT_S", 0.1),
        (driver, "RESYNC_SLOW_INTERVAL_S", 0.2),
        (driver, "DEVICE_FOUND_WINDOW_S", 0.3),
        (driver, "DEVICE_LIST_POLLING_INTERVAL_S", 0.01),
        (driver, "DEVICE_FOUND_POLLING_INTERVAL_S", 0.01),
        (manager, "PING_WORKER_WAIT_S", 0.1),
        (probe, "PROBE_SPACING_S", 0.01),
        (probe, "PASS_SETTLE_S", WINDOW + 0.1),
        (probe, "FIRST_PASS_DELAY_S", 0),
        (probe, "DEFER_LIMIT_S", 2 * WINDOW + RETRY + 0.2),
        (probe, "DEFER_POLL_S", 0.02),
        (probe, "GOVERNOR_ERROR_DELAY_S", 0),
    ):
        monkeypatch.setattr(module, name, value)


class House:
    """A hub, a connected client and a prober that has not been started."""

    def __init__(self, hub, client, prober, settings) -> None:
        self.hub, self.client = hub, client
        self.prober, self.settings = prober, settings

    def probe(self, uuid: str):
        return self.client.probe_device(uuid, self.client.connection_generation)

    async def census(self) -> None:
        self.prober.request_census()
        await self.prober._census_task


@pytest.fixture
async def make_house():
    houses: list[House] = []

    async def build(*devices: FakeDevice, settings: Settings | None = None):
        hub = FakeHub(*devices)
        await hub.start()

        async def address() -> tuple[str, str]:
            return f"127.0.0.1:{hub.port}", "fake"

        client = driver.Deako(address)
        await client.connect()
        await client.find_devices()
        settings = settings or Settings()
        house = House(hub, client, probe.DeakoProber(client, settings), settings)
        houses.append(house)
        return house

    yield build
    for house in houses:
        await house.prober.stop()
        await house.client.disconnect()
        await house.hub.stop()


async def until(predicate, timeout: float = 3) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting"
        await asyncio.sleep(0.005)


def hold_writes(client, monkeypatch, *, before: bool = True):
    """Make the next command stall, before or after its bytes go out."""
    live = client.connection_manager.connection
    real, gate, entered = live.send_data, asyncio.Event(), asyncio.Event()

    async def stalled(data: str) -> bool:
        if '"CONTROL"' not in data:
            return await real(data)
        monkeypatch.setattr(live, "send_data", real)
        if before:
            entered.set()
            await gate.wait()
            return await real(data)
        sent = await real(data)
        entered.set()
        await gate.wait()
        return sent

    monkeypatch.setattr(live, "send_data", stalled)
    return gate, entered


# -- a command that is still in flight ---------------------------------------


async def test_a_pass_waits_for_a_command_that_has_not_been_confirmed(make_house):
    """The Dec 2 case: motion turns a light on, the pass turns it off again."""
    house = await make_house(FakeDevice(A, event_delay=0.2), FakeDevice(B))
    await house.client.control_device(A, True)

    await house.census()

    assert house.hub.sent_to(A) == [True, True]
    assert house.hub.sent_to(B) == [False]
    assert house.hub.devices[A].power is True
    assert (house.prober.witnessed, house.prober.skipped) == (2, 0)


async def test_a_pass_does_not_take_the_place_of_a_pending_retry(make_house):
    house = await make_house(FakeDevice(A, event_delay=None))
    await house.client.control_device(A, True)
    await until(lambda: A in house.client.pending_retry)
    house.hub.devices[A].event_delay = 0.02

    await house.census()

    assert house.hub.sent_to(A) == [True, True, True], (
        "the command, its retry, then the probe echoing what the retry achieved"
    )


async def test_a_switch_that_stays_busy_is_skipped_and_not_counted(
    make_house, monkeypatch,
):
    monkeypatch.setattr(probe, "DEFER_LIMIT_S", 0.05)
    house = await make_house(FakeDevice(A, event_delay=None), FakeDevice(B))
    await house.client.control_device(A, True)

    await house.census()

    assert False not in house.hub.sent_to(A)
    assert (house.prober.witnessed, house.prober.unwitnessed) == (1, 0)
    assert house.prober.skipped == 1
    assert house.prober.get_probe_outcome(A) is None
    assert house.prober.get_probed_at(A) is None


async def test_a_probe_stands_down_for_a_command_already_being_written(
    make_house, monkeypatch,
):
    house = await make_house(FakeDevice(A))
    gate, entered = hold_writes(house.client, monkeypatch)
    command = asyncio.create_task(house.client.control_device(A, True))
    await entered.wait()
    echo = asyncio.create_task(house.probe(A))
    await asyncio.sleep(0.02)
    gate.set()

    await command
    assert await echo is None
    await until(lambda: house.hub.commands)
    assert house.hub.sent_to(A) == [True]


async def test_a_command_given_during_a_probe_write_goes_last_and_keeps_its_retry(
    make_house, monkeypatch,
):
    """The probe was first by a hair. It must not cost the command anything."""
    # The probe is answered, the command is lost, and its retry is answered.
    house = await make_house(FakeDevice(A, event_delays=[0.1, None, 0.02]))
    gate, entered = hold_writes(house.client, monkeypatch)
    echo = asyncio.create_task(house.probe(A))
    await entered.wait()
    command = asyncio.create_task(house.client.control_device(A, True))
    await asyncio.sleep(0.02)
    gate.set()
    await asyncio.gather(echo, command)

    await until(lambda: house.client.get_last_witness(A))
    assert A in house.client.pending_witness, (
        "the EVENT for the probe is not an answer to the command after it"
    )
    await until(lambda: len(house.hub.commands) == 3)
    assert house.hub.sent_to(A) == [False, True, True]


@pytest.mark.parametrize("probe_acknowledged", [True, False])
async def test_a_probes_late_event_cannot_settle_a_later_command(
    make_house, probe_acknowledged,
):
    """Even once the command between them has been confirmed, or none was open."""
    house = await make_house(
        FakeDevice(A, dim=30, event_delays=[0.25, 0.02, None],
                   ack_delay=0 if probe_acknowledged else None),
    )
    await house.probe(A)
    await until(lambda: len(house.hub.commands) == 1)
    house.hub.devices[A].ack_delay = 0
    if not probe_acknowledged:
        await until(lambda: A not in house.client.pending_witness)
    await house.client.control_device(A, True, 30)
    await until(lambda: house.client.get_state(A)["power"])
    await house.client.control_device(A, True, 80)

    await until(lambda: not house.client.get_state(A)["power"])
    assert A in house.client.pending_witness
    await until(lambda: len(house.hub.commands) == 4)
    assert house.hub.commands[-1] == (A, {"power": True, "dim": 80})


async def test_a_probe_kept_waiting_does_not_write_to_the_next_connection(
    make_house,
):
    house = await make_house(FakeDevice(A))
    async with house.client.command_lock:
        echo = asyncio.create_task(house.probe(A))
        await asyncio.sleep(0.02)
        house.hub.drop_connection()
        await until(lambda: not house.client.is_connected())
        await until(lambda: house.client.resynced)
    with pytest.raises(driver.DeviceCommandError):
        await echo
    assert house.hub.commands == []


async def test_a_retry_gives_way_to_a_newer_command_waiting_to_go_out(
    make_house, monkeypatch,
):
    house = await make_house(FakeDevice(A, event_delay=None), FakeDevice(B))
    await house.client.control_device(A, True)
    await until(lambda: A in house.client.pending_retry)
    gate, entered = hold_writes(house.client, monkeypatch)
    blocker = asyncio.create_task(house.client.control_device(B, True))
    await entered.wait()
    await asyncio.sleep(RETRY + 0.05)  # the retry is due, and queued first
    newer = asyncio.create_task(house.client.control_device(A, False))
    await asyncio.sleep(0.02)
    gate.set()
    await asyncio.gather(blocker, newer)

    await until(lambda: len(house.hub.sent_to(A)) == 2)
    assert house.hub.sent_to(A) == [True, False]


# -- command ordering in the driver ------------------------------------------


async def test_an_answer_that_beats_the_end_of_the_write_is_still_an_answer(
    make_house, monkeypatch,
):
    house = await make_house(FakeDevice(A, event_delay=0))
    gate, entered = hold_writes(house.client, monkeypatch, before=False)
    command = asyncio.create_task(house.client.control_device(A, True))
    await entered.wait()
    await until(lambda: house.client.get_last_witness(A))
    gate.set()
    await command

    assert A not in house.client.pending_witness
    await asyncio.sleep(WINDOW + 0.05)
    assert A not in house.client.consecutive_misses


async def test_a_late_acknowledgement_does_not_show_an_older_command(make_house):
    house = await make_house(FakeDevice(A, dim=50, ack_delay=0.1, event_delay=None))
    shown: list = []
    house.client.set_optimistic_callback(A, shown.append)
    await house.client.control_device(A, True, 20)
    await until(lambda: len(house.hub.commands) == 1)
    house.hub.devices[A].ack_delay = 0
    await house.client.control_device(A, True, 80)

    await until(lambda: not house.client.pending_acks)
    assert shown == [{"power": True, "dim": 80}]


async def test_an_older_commands_event_neither_settles_nor_displaces_a_newer_one(
    make_house,
):
    house = await make_house(FakeDevice(A, event_delay=0.1))
    updates: list = []
    house.client.set_state_callback(A, lambda: updates.append(1))
    house.client.set_optimistic_callback(A, lambda state: None)
    await house.client.control_device(A, True)
    await until(lambda: len(house.hub.commands) == 1)
    house.hub.devices[A].event_delay = None
    await house.client.control_device(A, False)

    await until(lambda: house.client.get_state(A)["power"])
    assert updates == [], "the display must not flick back on"
    assert house.client.has_pending_command(A)
    await until(lambda: len(house.hub.commands) == 3)
    assert house.hub.sent_to(A) == [True, False, False]


async def test_cancelling_a_command_mid_write_leaves_nothing_behind(
    make_house, monkeypatch,
):
    house = await make_house(FakeDevice(A))
    _gate, entered = hold_writes(house.client, monkeypatch)
    command = asyncio.create_task(house.client.control_device(A, True))
    await entered.wait()
    command.cancel()
    await asyncio.gather(command, return_exceptions=True)

    assert not house.client.pending_acks
    assert not house.client.pending_witness
    await house.client.control_device(A, True)  # the next one is not blocked


async def test_a_hub_that_stops_reading_does_not_block_every_light(
    make_house, monkeypatch,
):
    monkeypatch.setattr(connection, "SEND_TIMEOUT_S", 0.05)
    house = await make_house(FakeDevice(A), FakeDevice(B))

    async def never(_data: bytes) -> None:
        await asyncio.Event().wait()

    live = house.client.connection_manager.connection
    monkeypatch.setattr(live.socket, "send_bytes", never)
    results = await asyncio.gather(
        house.client.control_device(A, True),
        house.client.control_device(B, True),
        return_exceptions=True,
    )

    assert all(isinstance(r, driver.DeviceCommandError) for r in results)
    await until(house.client.is_connected)
    await house.client.control_device(B, True)


# -- after a reconnect -------------------------------------------------------


async def test_an_overdue_pass_waits_for_the_refresh_after_a_reconnect(make_house):
    """The November case: the probe re-lit lights ahead of the refresh."""
    house = await make_house(FakeDevice(A, power=True), FakeDevice(B, power=True))
    gate = asyncio.Event()
    house.hub.devices[B].list_gate = gate
    house.hub.drop_connection()
    await until(lambda: not house.client.is_connected())
    for uuid in (A, B):
        house.hub.press(uuid, False)
    house.prober.start()  # due at once, with only pre-outage state to send

    await until(lambda: house.hub.list_requests == 2 and house.client.is_connected())
    await asyncio.sleep(0.1)
    assert house.hub.commands == []

    gate.set()
    await until(lambda: len(house.hub.commands) == 2)
    assert house.hub.sent_to(A) == house.hub.sent_to(B) == [False]


async def test_a_partial_refresh_leaves_out_the_switch_that_did_not_report(
    make_house, monkeypatch,
):
    monkeypatch.setattr(probe, "DEFER_LIMIT_S", 0.05)
    house = await make_house(FakeDevice(A, power=True), FakeDevice(B, power=True))
    house.hub.devices[B].list_gate = asyncio.Event()
    house.hub.drop_connection()
    await until(lambda: not house.client.is_connected())
    house.prober.start()

    await until(lambda: house.prober.last_pass_at)
    assert house.hub.sent_to(A) == [True]
    assert house.hub.sent_to(B) == []
    assert house.prober.skipped == 1


async def test_lost_device_list_requests_do_not_stop_probing_for_good(make_house):
    house = await make_house(FakeDevice(A))
    house.hub.ignore_list_requests = 4  # more than are asked in quick succession
    house.hub.drop_connection()
    await until(lambda: not house.client.is_connected())
    house.prober.start()

    await until(lambda: house.hub.commands)
    assert house.hub.list_requests == 6


async def test_a_switch_the_refresh_missed_is_asked_about_again(make_house):
    house = await make_house(FakeDevice(A))
    house.hub.devices[A].list_gate = asyncio.Event()  # announced, never described
    house.hub.drop_connection()
    await until(lambda: not house.client.is_connected())
    await until(lambda: house.client.resynced)
    house.hub.devices[A].list_gate = None

    await house.census()
    assert house.hub.sent_to(A) == [False]


async def test_a_sweep_cut_off_by_a_disconnect_does_not_count_as_a_refresh(
    make_house, monkeypatch,
):
    house = await make_house(FakeDevice(A))
    house.hub.devices[A].list_gate = asyncio.Event()
    await house.client.resync_devices()  # opened on the connection about to die
    house.hub.ignore_list_requests = 99
    house.hub.drop_connection()
    await until(lambda: not house.client.is_connected())
    await until(house.client.is_connected)

    await asyncio.sleep(0.4)  # longer than the old sweep had left to run
    assert house.client.resynced is False


# -- verdicts ----------------------------------------------------------------


async def test_each_kind_of_silence_is_reported_as_what_it_is(
    make_house, monkeypatch,
):
    # The first answers before its write returns, which must still count.
    house = await make_house(
        FakeDevice(A, event_delay=0),
        FakeDevice(B, event_delay=None),
        FakeDevice("cccc", ack_delay=None, event_delay=None),
        # Answers while the pass is still running, but outside its own window.
        FakeDevice("dddd", event_delay=WINDOW + 0.05),
    )
    gate, entered = hold_writes(house.client, monkeypatch, before=False)
    house.prober.request_census()
    await entered.wait()
    await until(lambda: house.client.get_last_witness(A))
    gate.set()
    # Something else reaching a switch says nothing about our own command.
    await until(lambda: house.hub.sent_to("cccc"))
    house.hub.press("cccc", True)
    await house.prober._census_task

    outcome = house.prober.get_probe_outcome
    assert outcome(A) == "answered"
    assert outcome(B) == "no_answer"
    assert outcome("cccc") == "not_acknowledged"
    assert outcome("dddd") == "no_answer"
    assert house.prober.witnessed == 1
    assert house.prober.unwitnessed == 2
    assert house.prober.not_acknowledged == 1


async def test_a_reconnect_while_settling_abandons_the_pass(make_house, monkeypatch):
    monkeypatch.setattr(probe, "PASS_SETTLE_S", 1)
    house = await make_house(FakeDevice(A))
    await house.census()
    first_pass = house.prober.last_pass_at
    assert house.prober.get_probe_outcome(A) == "answered"

    house.prober.request_census()
    await until(lambda: len(house.hub.commands) == 2)
    house.hub.drop_connection()
    await until(lambda: not house.client.is_connected())
    await until(house.client.is_connected)
    await house.prober._census_task

    assert house.prober.last_pass_at == first_pass
    assert house.prober.get_probe_outcome(A, "answered") is None, (
        "last_probed has moved on, so the earlier verdict no longer fits it"
    )


# -- the governor ------------------------------------------------------------


async def test_an_unexpected_error_does_not_end_probing(make_house, monkeypatch):
    house = await make_house(FakeDevice(A))
    real, calls = house.client.probe_device, []

    async def fails_once(*args):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("unexpected")
        return await real(*args)

    monkeypatch.setattr(house.client, "probe_device", fails_once)
    monkeypatch.setattr(probe, "PROBE_INTERVAL_S", 0.05)
    house.prober.start()
    await until(lambda: house.hub.commands)


async def test_the_attempt_is_remembered_before_the_first_write(
    make_house, monkeypatch,
):
    house = await make_house(FakeDevice(A))
    _gate, entered = hold_writes(house.client, monkeypatch)
    house.prober.start()
    await entered.wait()
    assert house.settings.last_attempt_at is not None
    await house.prober.stop()

    # What a reload does: a new prober, given what was remembered.
    again = probe.DeakoProber(house.client, house.settings)
    again.start()
    await asyncio.sleep(0.1)
    await again.stop()
    assert house.hub.commands == []


@pytest.mark.parametrize(
    ("age", "runs"),
    [(timedelta(minutes=10), False), (timedelta(hours=2), True),
     (timedelta(hours=-2), True)],
)
async def test_the_hourly_budget_counts_from_the_remembered_attempt(
    make_house, age, runs,
):
    settings = Settings(datetime.now(UTC) - age)
    house = await make_house(FakeDevice(A), settings=settings)
    house.prober.start()
    if runs:
        await until(lambda: house.hub.commands)
    else:
        await asyncio.sleep(0.15)
        assert house.hub.commands == []


async def test_stopping_waits_until_nothing_more_can_be_written(
    make_house, monkeypatch,
):
    monkeypatch.setattr(probe, "PROBE_SPACING_S", 0.05)
    house = await make_house(FakeDevice(A), FakeDevice(B))
    house.prober.start()
    await until(lambda: house.hub.commands)
    task = house.prober._task
    await house.prober.stop()
    assert task.done()
    house.prober.request_census()  # its button can outlive the prober briefly
    await asyncio.sleep(0.1)
    assert len(house.hub.commands) == 1
