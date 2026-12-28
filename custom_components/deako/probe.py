"""The active reachability probe (wayfinder #25, built in #26).

#23 shipped a detector that can only confirm an unreachable switch the moment
somebody reaches for it. That leaves the per-node status sensor reading
`online` essentially always, because in a quiet house nothing reaches for
anything -- ten hardware runs with no manipulation produced zero `EVENT`s. The
diagnostic was therefore largely decorative, and #10's stated first job for
these diagnostics is measurement.

This is the missing half: something that reaches for every light on its own.

**It is not a new detection mechanism.** `control_device()` already opens a
witness window, so the probe is a caller loop -- an idempotent `CONTROL`
echoing each device's own cached state back at it, which asks the mesh the only
question this protocol can answer. A device that answers emits an `EVENT` and
is witnessed; one that has left the mesh is acknowledged `status: "ok"` in
about 110ms and says nothing, exactly as the switch pulled out of the wall did
in #13.

**The risk was accepted deliberately, not overlooked.** A device that drifted
out of sync while off the mesh and has since come back carries a hub cache that
is wrong, and this loop would drive it to that wrong value -- a light moving in
the night with nobody asking. #25 weighed it and shipped anyway: the flip has
never been observed, the map's own rule is that mechanisms are not kept against
faults nobody has seen, and the containment rules on offer aimed the write at
*more* dangerous populations rather than fewer.

What the ruling requires instead is that if it ever does fire, it is
attributable. It would otherwise be invisible: the probe drives the light *to*
the value Home Assistant already believes, so `light.X` reads the same before
and after and the recorder shows nothing at all. The per-switch
`last_probed` / `last_probe_value` pair is the only possible witness, which is
why they are written here at the moment the bytes leave, rather than
reconstructed afterwards from a pass summary.

**That accepted risk is about the hub being wrong, never about us being early.**
A cached state that is out of date only because a command is still on its way,
or because the hub has not finished refreshing us after a reconnect, is not
echoed at all (wayfinder #53). The driver makes that call at the moment of
writing; this module decides when a pass may start, comes back later for
switches that were busy, and never counts one it did not write to.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

from .pydeako.deako import Deako, DeviceCommandError, ProbeWrite
from .pydeako.deako._deako import (
    DEVICE_FOUND_WINDOW_S,
    PROBE_ANSWERED,
    PROBE_NO_ANSWER,
    PROBE_NOT_ACKNOWLEDGED,
    RETRY_DELAY_S,
    WITNESS_WINDOW_S,
)

_LOGGER: logging.Logger = logging.getLogger(__package__)

# Hourly, and the cadence is not a config option: #25 struck the dial, because
# every option is permanent surface and one nobody turns twice is not worth it.
PROBE_INTERVAL_S = 3600

# Above the hub's silent-drop threshold, which is the one number in the vendor
# documentation #13 found to be true: commands closer together than 800ms are
# dropped with no reply at all, so a client that trusts acknowledgements and
# does not pace itself loses them invisibly. #13's own whole-house scans ran at
# 900ms and 2500ms and flagged an identical six both times, so this sits above
# the proven-good spacing as well as the documented one.
#
# 37 devices at this spacing is a ~41s pass.
PROBE_SPACING_S = 1.1

# The pass concludes one witness window after the last command, so the device
# commanded last gets the same 5s to answer as the one commanded first.
PASS_SETTLE_S = WITNESS_WINDOW_S + 2

# Startup waits out the enumeration window before the first pass. A straggler
# that reports late still gets an entity (O10) and would otherwise miss the
# first census entirely -- and probing a device the hub has not finished
# announcing is asking a question about our own timing, not about the mesh.
FIRST_PASS_DELAY_S = DEVICE_FOUND_WINDOW_S

# How long a pass keeps coming back for switches that were busy when their turn
# came. The longest a single command can stay unsettled is its window, the
# retry delay, and the retry's own window.
DEFER_LIMIT_S = 2 * WITNESS_WINDOW_S + RETRY_DELAY_S + 5
DEFER_POLL_S = 1

# How long the governor waits after an unexpected error before trying again.
GOVERNOR_ERROR_DELAY_S = 60

TRIGGER_SCHEDULED = "scheduled"
TRIGGER_MANUAL = "manual"


class ProbeSettings(Protocol):
    """What the probe has to remember across a reload or a restart."""

    enabled: bool

    @property
    def last_attempt_at(self) -> datetime | None:
        """When the last automatic or manual pass began against this hub."""

    async def async_set_enabled(self, enabled: bool) -> None:
        """Remember whether automatic passes are allowed."""

    async def async_record_attempt(self, when: datetime) -> None:
        """Remember that a pass began."""


class DeakoProber:
    """Runs probe passes, and governs how often they are allowed to happen.

    **One governor, three triggers.** Hourly, on startup once enumeration has
    settled, and on reconnect -- and no *automatic* pass may run within an hour
    of the last attempt, whichever trigger asked. That single rule is what
    makes startup and reconnect bring the next pass forward rather than being
    separate cases with separate hazards.

    It is load-bearing rather than tidy. 0.6.0 has no reconnect backoff: #19
    measured a dead node being retried about six times a minute against real
    firmware, and this house has a node that flaps every 6-12 minutes. An
    ungoverned probe-on-reconnect would therefore be a 37-device write storm
    every few minutes, aimed by definition at a mesh that is already unwell.

    The manual census is exempt, because a human asking is the consent model
    this whole design rests on.
    """

    def __init__(self, client: Deako, settings: ProbeSettings) -> None:
        """Bind to the connection whose devices this probes."""
        self._client = client
        self._settings = settings
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._census_task: asyncio.Task | None = None
        self._stopped = False

        # Governor state, on the monotonic clock: it is only ever read as a
        # difference, and must not move when the wall clock is corrected.
        self._next_due = time.monotonic() + self._initial_delay()

        # What the entities read. `last_pass_at` deliberately advances only on
        # a pass that *completed*: its job is to show the probe stopping, so a
        # pass abandoned halfway must not leave it looking like a census
        # happened.
        self._last_pass_at: datetime | None = None
        self._witnessed: int | None = None
        self._unwitnessed: int | None = None
        self._probed_at: dict[str, datetime] = {}
        self._probe_value: dict[str, tuple[bool, int | None]] = {}
        self._not_acknowledged: int | None = None
        self._skipped: int | None = None
        # What came of the last write to each device (wayfinder #45), or None
        # where the pass that made it was abandoned and nobody will ever know.
        self._probe_outcome: dict[str, str | None] = {}

        self._pass_listeners: list[Callable[[], None]] = []
        self._device_listeners: dict[str, list[Callable[[], None]]] = {}

    def _initial_delay(self) -> float:
        """How long the first automatic pass has to wait.

        The rule is "no automatic pass inside an hour of the last attempt", and
        a restart or a reload is not a way round it: without the remembered
        attempt the probe would start with no memory and write to the whole
        house fifteen seconds later, every time.
        """
        last = self._settings.last_attempt_at
        if last is None:
            return FIRST_PASS_DELAY_S
        age = (datetime.now(UTC) - last).total_seconds()
        if age < 0:
            # A stamp in the future means the clock moved, not that a pass is
            # pending. Ignore it rather than defer for the difference.
            _LOGGER.debug("Ignoring a remembered probe pass dated in the future")
            return FIRST_PASS_DELAY_S
        remaining = PROBE_INTERVAL_S - age
        if remaining <= FIRST_PASS_DELAY_S:
            return FIRST_PASS_DELAY_S
        _LOGGER.info(
            "The last probe pass was %i s ago; the next one is held for "
            "another %i s",
            age,
            remaining,
        )
        return remaining

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Begin governing. Nothing is sent until the first pass falls due."""
        if self._task is not None:
            return
        self._stopped = False
        self._client.add_connection_listener(self._on_connection_change)
        self._client.add_sweep_listener(self._on_sweep)
        self._task = asyncio.create_task(self._governor())

    async def stop(self) -> None:
        """Stop governing and abandon any pass in flight.

        A pass abandoned here has already written its per-switch attribution
        records for the commands it sent, which is the point: those record what
        left the building, and unloading the entry does not un-send them.

        Returns only once the tasks have ended, so nothing here can write to a
        connection the caller is about to close. That includes a census asked
        for after this: its button outlives us by a moment while unloading.
        """
        self._stopped = True
        self._client.remove_connection_listener(self._on_connection_change)
        self._client.remove_sweep_listener(self._on_sweep)
        tasks = [
            task for task in (self._task, self._census_task)
            if task is not None
        ]
        self._task = None
        self._census_task = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # -- what the entities read -------------------------------------------

    @property
    def enabled(self) -> bool:
        """Whether automatic passes are allowed to run."""
        return self._settings.enabled

    async def async_set_enabled(self, enabled: bool) -> None:
        """Turn automatic passes on or off.

        Turning it back on wakes the governor, so a house that has been
        unprobed for longer than the interval gets its census immediately
        rather than at the top of some hour it cannot see.
        """
        if enabled == self.enabled:
            return
        await self._settings.async_set_enabled(enabled)
        _LOGGER.info(
            "The reachability probe is now %s",
            "enabled" if enabled else "disabled",
        )
        self._wake.set()

    @property
    def last_pass_at(self) -> datetime | None:
        """When the last *completed* pass finished, or None if none has."""
        return self._last_pass_at

    @property
    def witnessed(self) -> int | None:
        """How many of the devices we wrote to answered in the last pass."""
        return self._witnessed

    @property
    def unwitnessed(self) -> int | None:
        """How many devices the hub commanded for us and did not answer."""
        return self._unwitnessed

    @property
    def not_acknowledged(self) -> int | None:
        """How many of the last pass's commands the hub never took."""
        return self._not_acknowledged

    @property
    def skipped(self) -> int | None:
        """How many devices the last pass never wrote to, being busy."""
        return self._skipped

    def get_probed_at(self, uuid: str) -> datetime | None:
        """When this device was last written to by the probe."""
        return self._probed_at.get(uuid)

    def get_probe_value(self, uuid: str) -> tuple[bool, int | None] | None:
        """The (power, dim) the probe last sent to this device."""
        return self._probe_value.get(uuid)

    def get_probe_outcome(
        self, uuid: str, default: str | None = None,
    ) -> str | None:
        """Return what came of the last write to this device.

        `default` until something is known about a write made since startup,
        which is where a restored reading belongs. None once a pass that wrote
        to it was abandoned: an older verdict beside a newer `last_probed`
        would describe a write it does not belong to.
        """
        return self._probe_outcome.get(uuid, default)

    def add_pass_listener(self, listener: Callable[[], None]) -> None:
        """Register a listener for a pass concluding."""
        if listener not in self._pass_listeners:
            self._pass_listeners.append(listener)

    def remove_pass_listener(self, listener: Callable[[], None]) -> None:
        """Unregister a pass listener."""
        if listener in self._pass_listeners:
            self._pass_listeners.remove(listener)

    def add_device_listener(
        self, uuid: str, listener: Callable[[], None],
    ) -> None:
        """Register a listener for one device being probed."""
        listeners = self._device_listeners.setdefault(uuid, [])
        if listener not in listeners:
            listeners.append(listener)

    def remove_device_listener(
        self, uuid: str, listener: Callable[[], None],
    ) -> None:
        """Unregister a per-device listener."""
        listeners = self._device_listeners.get(uuid, [])
        if listener in listeners:
            listeners.remove(listener)

    # -- triggers ----------------------------------------------------------

    def request_census(self) -> None:
        """Run a pass now, governor and on/off switch both bypassed.

        Scheduled rather than awaited so the button press returns immediately:
        a pass takes the better part of a minute, and a service call that
        blocks for that long looks like a hang.
        """
        if self._stopped:
            _LOGGER.warning("The probe has been stopped; not running a census")
            return
        if self._census_task is not None and not self._census_task.done():
            _LOGGER.info("A census is already running; ignoring the request")
            return
        self._census_task = asyncio.create_task(self._run_census())

    async def _run_census(self) -> None:
        """Body of the manual census."""
        if self._lock.locked():
            _LOGGER.info(
                "A probe pass is already in flight; the census it would have "
                "run is that one"
            )
            return
        try:
            await self._attempt_pass(TRIGGER_MANUAL)
        except Exception:  # pylint: disable=broad-exception-caught
            _LOGGER.exception("The manual probe pass failed")

    def _on_connection_change(self, connected: bool) -> None:
        """Let the governor look again; it decides whether anything happens."""
        self._wake.set()

    def _on_sweep(self) -> None:
        """A refresh finished, which is what a due pass may be waiting for."""
        self._wake.set()

    # -- the governor ------------------------------------------------------

    async def _governor(self) -> None:
        """Keep governing, whatever goes wrong with any one pass."""
        while True:
            try:
                await self._govern()
            except Exception:  # pylint: disable=broad-exception-caught
                _LOGGER.exception(
                    "The reachability probe hit an unexpected error; it will "
                    "carry on",
                )
                self._next_due = max(
                    self._next_due, time.monotonic() + GOVERNOR_ERROR_DELAY_S,
                )

    async def _govern(self) -> None:
        """Wait for something to change, or run a pass if one is allowed.

        One step at a time, and every step decides from the current state
        rather than from what woke it.
        """
        self._wake.clear()
        remaining = self._next_due - time.monotonic()
        if remaining > 0:
            try:
                await asyncio.wait_for(self._wake.wait(), remaining)
            except TimeoutError:
                pass
            return

        # None of these is charged to the hourly budget, because nothing was
        # sent: the pass stays due, and whatever clears the obstacle wakes us.
        if not self.enabled:
            _LOGGER.debug("A pass is due but the probe is turned off")
        elif not self._client.is_connected():
            _LOGGER.info(
                "A probe pass is due but there is no connection to the "
                "hub; waiting for one"
            )
        elif not self._client.resynced:
            # What we hold is from before the outage. Echoing it would undo
            # anything switched at the wall while we were away.
            _LOGGER.info(
                "A probe pass is due but the hub has not finished reporting "
                "its devices; waiting for that"
            )
        else:
            await self._attempt_pass(TRIGGER_SCHEDULED)
            return
        await self._wake.wait()

    async def _attempt_pass(self, trigger: str) -> None:
        """Run one pass, and hold the hourly budget against it either way.

        The budget is spent on the *attempt*, not on the success, and is
        remembered before the first write. A pass that the hub abandoned
        halfway still wrote to the mesh, and the flapping node is the case that
        decides this: charging only successes would let a node that drops the
        connection mid-pass earn a fresh 37-device attempt every time it came
        back. A reload or a restart halfway is the same case.

        **Every device that can safely be written to is, every pass**
        (wayfinder #45). #26 skipped a device the passive detector had heard
        from since the previous pass ended, and counted it as answering. #43
        convicted that rule: a switch simultaneously marked `unreachable` was
        inside "35 answering". A switch left out here is one whose state was
        unsettled for the whole pass, and it is counted as skipped and nothing
        else (wayfinder #53).
        """
        async with self._lock:
            generation = self._client.connection_generation
            self._next_due = time.monotonic() + PROBE_INTERVAL_S
            await self._settings.async_record_attempt(datetime.now(UTC))

            writes: dict[str, ProbeWrite] = {}
            concluded = False
            try:
                skipped = await self._write_pass(generation, writes)
                if skipped is not None:
                    await asyncio.sleep(PASS_SETTLE_S)
                if skipped is None or self._connection_changed(generation):
                    _LOGGER.warning(
                        "The %s probe pass was abandoned after %i of %i "
                        "devices: the connection to the hub went away",
                        trigger,
                        len(writes),
                        len(self._client.get_devices()),
                    )
                elif not writes:
                    _LOGGER.warning(
                        "The %s probe pass wrote to nothing: no device had a "
                        "settled state to send",
                        trigger,
                    )
                else:
                    concluded = True
                    self._conclude_pass(trigger, writes, skipped)
            finally:
                if not concluded:
                    for uuid in writes:
                        self._probe_outcome[uuid] = None
                        self._notify_device(uuid)

    def _connection_changed(self, generation: int) -> bool:
        """Report whether this pass has outlived its connection."""
        return (
            not self._client.is_connected()
            or self._client.connection_generation != generation
        )

    async def _write_pass(
        self, generation: int, writes: dict[str, ProbeWrite],
    ) -> list[str] | None:
        """Write to every device, coming back for the ones that were busy.

        Returns the devices never written to, or None if the connection was
        lost. `writes` is filled in as it goes, so that an abandoned pass still
        knows what it sent.
        """
        # Anything the last refresh missed gets another chance to report, and
        # can still be written to when the pass comes back for it.
        await self._client.refresh_stale_devices()
        waiting = list(self._client.get_devices())
        give_up_at: float | None = None
        while True:
            busy: list[str] = []
            for uuid in waiting:
                if self._connection_changed(generation):
                    return None
                try:
                    write = await self._client.probe_device(uuid, generation)
                except DeviceCommandError as exc:
                    _LOGGER.warning("Could not probe %s: %s", uuid, exc.reason)
                    return None
                if write is None:
                    busy.append(uuid)
                    continue
                writes[uuid] = write
                self._record_write(write)
                await asyncio.sleep(PROBE_SPACING_S)

            waiting = busy
            if not waiting:
                return []
            now = time.monotonic()
            if give_up_at is None:
                give_up_at = now + DEFER_LIMIT_S
            if now >= give_up_at:
                _LOGGER.info(
                    "Not probing %s this time: no settled state to send",
                    ", ".join(waiting),
                )
                return waiting
            await asyncio.sleep(DEFER_POLL_S)

    def _record_write(self, write: ProbeWrite) -> None:
        """Record that the probe wrote to a device, and what it sent.

        An attribution record for a write: what matters is that the bytes left,
        and a pass that dies before it finishes must not take the evidence of
        its own writes with it.
        """
        self._probed_at[write.uuid] = datetime.now(UTC)
        self._probe_value[write.uuid] = (write.power, write.dim)
        _LOGGER.debug(
            "Probed %s by echoing power=%s dim=%s",
            write.uuid, write.power, write.dim,
        )
        self._notify_device(write.uuid)

    def _conclude_pass(
        self, trigger: str, writes: dict[str, ProbeWrite], skipped: list[str],
    ) -> None:
        """Publish what the pass found.

        **Of the devices we wrote to, how many answered.** A device counts as
        answering if the mesh spoke for it within one witness window of our
        write, whatever its place in the pass. A command the hub never
        acknowledged is counted on its own, because it is no evidence about the
        switch, and so is a device that was never written to.

        The per-device verdict is kept rather than discarded into the counts
        (#45, item 4). #44 spent a week attributing a light that moved partly
        because nothing recorded whether an individual switch had answered.
        """
        outcomes = {uuid: write.outcome() for uuid, write in writes.items()}
        self._probe_outcome.update(outcomes)
        counts = Counter(outcomes.values())

        self._last_pass_at = datetime.now(UTC)
        self._witnessed = counts[PROBE_ANSWERED]
        self._unwitnessed = counts[PROBE_NO_ANSWER]
        self._not_acknowledged = counts[PROBE_NOT_ACKNOWLEDGED]
        self._skipped = len(skipped)

        complete = self._witnessed == len(writes)
        log = _LOGGER.info if complete else _LOGGER.warning
        log(
            "The %s probe pass finished: %i of %i devices written to "
            "answered, %i did not, %i commands were not acknowledged by the "
            "hub, %i devices were skipped",
            trigger,
            self._witnessed,
            len(writes),
            self._unwitnessed,
            self._not_acknowledged,
            self._skipped,
        )
        for uuid in writes:
            self._notify_device(uuid)
        self._notify_pass()

    # -- listener plumbing -------------------------------------------------

    def _notify_pass(self) -> None:
        """Tell the hub-level entities a pass concluded."""
        for listener in list(self._pass_listeners):
            try:
                listener()
            except Exception as exc:  # pylint: disable=broad-exception-caught
                _LOGGER.error("Probe pass listener failed: %s", exc)

    def _notify_device(self, uuid: str) -> None:
        """Tell one device's entities it was just probed."""
        for listener in list(self._device_listeners.get(uuid, ())):
            try:
                listener()
            except Exception as exc:  # pylint: disable=broad-exception-caught
                _LOGGER.error("Probe device listener failed: %s", exc)
