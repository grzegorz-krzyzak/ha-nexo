"""Diagnostics for a bug report: the central unit's firmware, how the connection went, the polling
intervals and how many resources each role holds - never the central unit's address or password,
nor the name of any resource: the file is made to be attached to a public issue."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from . import CONNECTION_STATS, NexoConfigEntry
from .const import (
    DEFAULT_INTERVAL_INPUTS,
    DEFAULT_INTERVAL_LIGHTS,
    DEFAULT_INTERVAL_MEASUREMENTS,
    DEFAULT_INTERVAL_OUTPUTS,
    DOMAIN,
    OPT_ANALOG_OUTPUTS,
    OPT_ANALOG_SENSORS,
    OPT_BINARY_SENSORS,
    OPT_BLINDS,
    OPT_BLINDS_INVERTED,
    OPT_BUTTONS,
    OPT_COVERS,
    OPT_DIMMERS,
    OPT_EXCLUDED,
    OPT_INTERVAL_INPUTS,
    OPT_INTERVAL_LIGHTS,
    OPT_INTERVAL_MEASUREMENTS,
    OPT_INTERVAL_OUTPUTS,
    OPT_LIGHTS,
    OPT_OUTPUT_SENSORS,
    OPT_PARTITIONS,
    OPT_SWITCHES,
    OPT_THERMOMETERS,
    OPT_THERMOSTATS,
    OPT_VALVES,
    OPT_WEATHER,
)
from .hub import ConnectionStats
from .nexo_client import ImportTypes

# The options that list resources; the file gives how many each holds
_ROLES = (
    OPT_BINARY_SENSORS,
    OPT_THERMOMETERS,
    OPT_ANALOG_SENSORS,
    OPT_OUTPUT_SENSORS,
    OPT_LIGHTS,
    OPT_DIMMERS,
    OPT_SWITCHES,
    OPT_ANALOG_OUTPUTS,
    OPT_BLINDS,
    OPT_BLINDS_INVERTED,
    OPT_COVERS,
    OPT_VALVES,
    OPT_BUTTONS,
    OPT_THERMOSTATS,
    OPT_PARTITIONS,
    OPT_WEATHER,
    OPT_EXCLUDED,
)
_INTERVALS = (
    (OPT_INTERVAL_INPUTS, DEFAULT_INTERVAL_INPUTS),
    (OPT_INTERVAL_OUTPUTS, DEFAULT_INTERVAL_OUTPUTS),
    (OPT_INTERVAL_LIGHTS, DEFAULT_INTERVAL_LIGHTS),
    (OPT_INTERVAL_MEASUREMENTS, DEFAULT_INTERVAL_MEASUREMENTS),
)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: NexoConfigEntry
) -> dict[str, Any]:
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, entry.entry_id)})
    firmware = device.sw_version if device else None
    if entry.state is not ConfigEntryState.LOADED:
        # Retrying while the central unit is away: only the counts so far
        stats = hass.data.get(CONNECTION_STATS, {}).get(entry.entry_id)
        return {
            "central_unit": {
                "loaded": False,
                "state": entry.state.value,
                "firmware": firmware,
            },
            "connection": _stats(stats) if stats else None,
        }
    hub, coordinator, options = (
        entry.runtime_data.hub,
        entry.runtime_data.coordinator,
        entry.runtime_data.options,
    )
    error = coordinator.last_exception
    return {
        "central_unit": {
            "loaded": True,
            "firmware": firmware,
            "connected": hub.connected,
            # True: replies end with \\x00 (LAN+); False: an older card, a reply
            # ends after quiet (nexo_client.UNTERMINATED_QUIET)
            "reply_terminator": hub.reply_terminator,
            "last_poll_ok": coordinator.last_update_success,
            # The last since setup, also after the polls recovered; the classes
            # only - the message names the resource being read
            "last_error": type(error).__name__ if error else None,
            "last_error_cause": type(error.__cause__).__name__
            if error and error.__cause__
            else None,
        },
        "connection": _stats(hub.connection_stats()),
        "polling": {
            "intervals": {
                key: options.get(key, default) for key, default in _INTERVALS
            },
            "resources_polled": len(coordinator.resources),
        },
        "roles": {key: len(options.get(key) or ()) for key in _ROLES},
        # How many of each type the central unit has, of the types read so far
        "central_unit_resources": {
            kind.name.lower(): len(names)
            for kind in ImportTypes
            if (names := hub.cached_resources(kind)) is not None
        },
    }


def _stats(stats: ConnectionStats) -> dict[str, Any]:
    return {**asdict(stats), "since": stats.since.isoformat()}
