"""What the reachability probe remembers between runs (wayfinder #53).

Kept in the integration's own storage rather than read back from its entities.
An entity somebody disables is never restored, and Home Assistant drops any
restored state after seven days, so a probe that had been turned off could turn
itself back on. A pass that was cut short left no trace at all, so reloading
halfway through one earned a second.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.const import STATE_OFF, STATE_ON, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import restore_state
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .config_flow import normalize_host
from .const import DOMAIN

STORAGE_VERSION = 1


def _parse(value: Any) -> datetime | None:
    """Read a stored timestamp as UTC, or None if it is not one."""
    parsed = dt_util.parse_datetime(value) if isinstance(value, str) else None
    return None if parsed is None else dt_util.as_utc(parsed)


class DeakoProbeStore:
    """The probe's on/off answer, and when it last began a pass.

    The on/off answer belongs to the config entry: somebody who turned the
    probe off did not mean "until I change the address". The attempt belongs to
    the hub it was made against, so pointing the entry at another hub does not
    hold back that hub's first pass.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str, address: str) -> None:
        """Bind to one config entry, talking to one hub."""
        self._hass = hass
        self._entry_id = entry_id
        host, _, port = address.rpartition(":")
        self._address = f"{normalize_host(host)}:{port}"
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.probe.{entry_id}",
        )
        self.enabled = True
        self._attempts: dict[str, str] = {}

    async def async_load(self) -> None:
        """Read what was remembered, or take it over from the entities."""
        data = await self._store.async_load()
        if data is None:
            self._take_over_from_entities()
            await self._async_save()
            return
        self.enabled = data.get("enabled") is not False
        self._attempts = dict(data.get("last_attempt_at") or {})

    @property
    def last_attempt_at(self) -> datetime | None:
        """When a pass last began against this hub."""
        return _parse(self._attempts.get(self._address))

    async def async_set_enabled(self, enabled: bool) -> None:
        """Remember whether automatic passes are allowed."""
        self.enabled = enabled
        await self._async_save()

    async def async_record_attempt(self, when: datetime) -> None:
        """Remember that a pass began against this hub."""
        self._attempts[self._address] = when.isoformat()
        await self._async_save()

    async def async_remove(self) -> None:
        """Forget everything, when the config entry itself is removed."""
        await self._store.async_remove()

    async def _async_save(self) -> None:
        """Write it out now: this has to survive whatever happens next."""
        await self._store.async_save(
            {"enabled": self.enabled, "last_attempt_at": self._attempts}
        )

    @callback
    def _take_over_from_entities(self) -> None:
        """Carry over what earlier releases kept in restored entity states."""
        switch = self._restored(Platform.SWITCH, "probe_enabled")
        if switch in (STATE_ON, STATE_OFF):
            self.enabled = switch == STATE_ON
        last_pass = _parse(self._restored(Platform.SENSOR, "last_probe_pass"))
        if last_pass is not None:
            self._attempts[self._address] = last_pass.isoformat()

    @callback
    def _restored(self, platform: Platform, key: str) -> str | None:
        """Return the state Home Assistant last saved for one of our entities."""
        entity_id = er.async_get(self._hass).async_get_entity_id(
            platform, DOMAIN, f"{self._entry_id}_{key}",
        )
        if entity_id is None:
            return None
        stored = restore_state.async_get(self._hass).last_states.get(entity_id)
        return None if stored is None else stored.state.state
