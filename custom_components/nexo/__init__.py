"""The Nexwell Nexo integration."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util.hass_dict import HassKey

from . import weather
from .const import (
    DEFAULT_PORT,
    DOMAIN,
    ITEM_ID,
    KEEPALIVE_CHECK,
    MANUFACTURER,
    OPT_ANALOG_OUTPUTS,
    OPT_ANALOG_SENSORS,
    OPT_BINARY_SENSORS,
    OPT_BLINDS,
    OPT_BLINDS_INVERTED,
    OPT_BUTTONS,
    OPT_COVERS,
    OPT_DIMMERS,
    OPT_LIGHTS,
    OPT_OUTPUT_SENSORS,
    OPT_PARTITIONS,
    OPT_SWITCHES,
    OPT_THERMOMETERS,
    OPT_THERMOSTATS,
    OPT_VALVES,
    OPT_WEATHER,
    PARTITION_NAME,
    THERMOSTAT_NAME,
    entry_title,
    is_default_title,
)
from .coordinator import NexoCoordinator
from .hub import ConnectionStats, NexoHub
from .names import shared_names, used_names
from .nexo_client import ImportTypes, NexoAuthError, NexoError
from .roles import resolve_roles

PLATFORMS = [
    Platform.ALARM_CONTROL_PANEL,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.VALVE,
]


@dataclass
class NexoData:
    hub: NexoHub
    coordinator: NexoCoordinator
    # The options with every resource in one role (roles.py) - what the
    # platforms build their entities from
    options: dict[str, Any]


NexoConfigEntry = ConfigEntry[NexoData]

# Each entry's connection counts, kept across its reloads (diagnostics.py)
CONNECTION_STATS: HassKey[dict[str, ConnectionStats]] = HassKey(DOMAIN)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: NexoConfigEntry) -> bool:
    host = entry.data[CONF_HOST]
    port = entry.data.get(CONF_PORT, DEFAULT_PORT)
    if is_default_title(entry.title, host, port) and entry.title != entry_title(
        host, port
    ):
        hass.config_entries.async_update_entry(entry, title=entry_title(host, port))

    stats = hass.data.setdefault(CONNECTION_STATS, {}).setdefault(
        entry.entry_id, ConnectionStats()
    )
    hub = NexoHub(hass, host, port, entry.data[CONF_PASSWORD], stats)
    try:
        await hub.async_connect()
    except NexoAuthError as err:
        stats.setup_failures += 1
        raise ConfigEntryAuthFailed(str(err)) from err
    except NexoError as err:
        stats.setup_failures += 1
        raise ConfigEntryNotReady(str(err)) from err

    options, conflicts = resolve_roles(entry.options)
    _report_role_conflicts(hass, entry, conflicts)
    coordinator = NexoCoordinator(hass, entry, hub, options)
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        stats.setup_failures += 1
        await hub.async_disconnect()
        raise

    entry.runtime_data = NexoData(hub, coordinator, options)
    await _async_register_device(hass, entry, hub)
    _remove_deselected_entities(hass, entry, options)

    async def _async_keepalive(now: datetime) -> None:
        await hub.async_keepalive()

    entry.async_on_unload(
        async_track_time_interval(
            hass,
            _async_keepalive,
            timedelta(seconds=KEEPALIVE_CHECK),
            cancel_on_shutdown=True,
        )
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_create_background_task(
        hass, _async_check_names(hass, entry, hub, options), "nexo shared names"
    )
    return True


# Options of 0.15 and earlier that 0.16 dropped: decisions the integration
# made itself - refusing to open a gate not read closed, the remote-style Step
# with its travel time, closing a valve after a timer. Conditions belong in
# the central unit's rules, anything more in Home Assistant automations.
_DROPPED_COVER_KEYS = ("open_only_when_closed", "travel_time")
_DROPPED_VALVE_KEYS = ("auto_close",)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if entry.version > 1:
        return False  # from a newer version: nothing to do it with
    if entry.minor_version < 2:
        options = dict(entry.options)
        for key, dropped in (
            (OPT_COVERS, _DROPPED_COVER_KEYS),
            (OPT_VALVES, _DROPPED_VALVE_KEYS),
        ):
            if key in options:
                options[key] = [
                    {k: v for k, v in item.items() if k not in dropped}
                    for item in options[key]
                ]
        hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: NexoConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.hub.async_disconnect()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    hass.data.get(CONNECTION_STATS, {}).pop(entry.entry_id, None)


async def _async_register_device(
    hass: HomeAssistant, entry: NexoConfigEntry, hub: NexoHub
) -> None:
    """Create the central unit's device with its firmware version.

    The version comes from the 'system' command, e.g. 'Nexo 5.53 R1PLX1H2.
    Czas dzialania: ...'. Failing to read it only leaves the field empty.
    """
    try:
        info = await hub.async_call(hub.client.system_info)
    except NexoError:
        info = ""
    sw_version = _firmware_version(info)

    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        manufacturer=MANUFACTURER,
        model="Nexo",
        translation_key="central_unit",
        sw_version=sw_version,
    )


def _firmware_version(info: str) -> str | None:
    """'Nexo 5.53 R1PLX1H2. Czas dzialania: ...' -> '5.53 R1PLX1H2'."""
    first = info.split(". ", 1)[0].rstrip(".")
    if not first.startswith("Nexo "):
        return None
    return first.removeprefix("Nexo ").strip() or None


def _remove_deselected_entities(
    hass: HomeAssistant, entry: NexoConfigEntry, options: Mapping[str, Any]
) -> None:
    """Drop registry entries for resources no longer imported.

    Without this, deselecting a resource in the options would leave its entity
    behind as permanently unavailable.
    """
    keys = {
        "connection",
        *(f"binary_sensor_{name}" for name in options.get(OPT_BINARY_SENSORS, [])),
        *(f"thermometer_{name}" for name in options.get(OPT_THERMOMETERS, [])),
        *(f"analog_{name}" for name in options.get(OPT_ANALOG_SENSORS, [])),
        *(f"output_{name}" for name in options.get(OPT_OUTPUT_SENSORS, [])),
        *(f"light_{name}" for name in options.get(OPT_LIGHTS, [])),
        *(f"dimmer_{name}" for name in options.get(OPT_DIMMERS, [])),
        *(f"switch_{name}" for name in options.get(OPT_SWITCHES, [])),
        *(
            f"thermostat_{item[THERMOSTAT_NAME]}"
            for item in options.get(OPT_THERMOSTATS, [])
        ),
        *(f"cover_{item[ITEM_ID]}" for item in options.get(OPT_COVERS, [])),
        *(f"button_{item[ITEM_ID]}" for item in options.get(OPT_BUTTONS, [])),
        *(f"valve_{item[ITEM_ID]}" for item in options.get(OPT_VALVES, [])),
        *(f"analog_output_{name}" for name in options.get(OPT_ANALOG_OUTPUTS, [])),
        *(f"blind_{name}" for name in options.get(OPT_BLINDS, [])),
        *(f"blind_{name}" for name in options.get(OPT_BLINDS_INVERTED, [])),
        *(f"partition_{p[PARTITION_NAME]}" for p in options.get(OPT_PARTITIONS, [])),
        # The weather station: its readings and conditions, by role
        *(
            f"weather_{key}"
            for key in (*weather.SENSOR_KEYS, *weather.AURA_BITS)
            if options.get(OPT_WEATHER)
        ),
    }
    expected = {f"{entry.entry_id}_{key}" for key in keys}

    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.unique_id not in expected:
            registry.async_remove(entity.entity_id)


def _report_role_conflicts(
    hass: HomeAssistant,
    entry: NexoConfigEntry,
    conflicts: dict[str, tuple[str, list[str]]],
) -> None:
    """A warning and a repair issue while the stored options give a resource
    two roles; the issue goes once they are fixed."""
    issue_id = f"role_conflict_{entry.entry_id}"
    if not conflicts:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    for name, (kept, dropped) in conflicts.items():
        _LOGGER.warning(
            "%s is set as %s and as %s in the options; using %s only",
            name,
            kept,
            ", ".join(dropped),
            kept,
        )
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="role_conflict",
        translation_placeholders={
            "resources": ", ".join(
                f"{name} ({kept})" for name, (kept, _) in sorted(conflicts.items())
            )
        },
    )


async def _async_check_names(
    hass: HomeAssistant,
    entry: NexoConfigEntry,
    hub: NexoHub,
    options: Mapping[str, Any],
) -> None:
    """Every type listed one at a time, so polling and commands go in between;
    a repair issue for used names another type shares (names.py)."""
    issue_id = f"name_shared_{entry.entry_id}"
    by_type: dict[str, list[str]] = {}
    for resource_type in ImportTypes:
        try:
            by_type[resource_type.name] = await hub.async_resources(resource_type)
        except NexoError as err:
            _LOGGER.debug("Name check skipped type %s: %s", resource_type.name, err)
    shared = shared_names(by_type, used_names(options))
    if not shared:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    for name, types in shared.items():
        _LOGGER.warning(
            "%s is the name of resources of types %s; reads by name may get the wrong one",
            name,
            ", ".join(types),
        )
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="name_shared",
        translation_placeholders={
            "resources": ", ".join(
                f"{n} ({', '.join(t)})" for n, t in sorted(shared.items())
            )
        },
    )
