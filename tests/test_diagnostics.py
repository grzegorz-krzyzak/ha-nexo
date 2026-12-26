"""Diagnostics for a bug report: the firmware, how the connection went, the polling intervals and
how many resources each role holds - never the central unit's address, its password or the name of
any resource."""

from __future__ import annotations

from datetime import timedelta
import json
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant.common import async_fire_time_changed
from pytest_homeassistant.components.diagnostics import (
    _get_diagnostics_for_config_entry,
    get_diagnostics_for_config_entry,
)

from custom_components.nexo.nexo_client import NexoConnectionError

from .test_init import OPTIONS, _setup


@pytest.fixture(autouse=True)
async def diagnostics_on(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "diagnostics", {})


def _strings(value: Any) -> set[str]:
    """Every name in the options: each string but the keys, an item's id and its device class."""
    if isinstance(value, str):
        return {value}
    if isinstance(value, dict):
        return set().union(
            *(_strings(v) for k, v in value.items() if k not in ("id", "device_class"))
        )
    if isinstance(value, list):
        return set().union(*map(_strings, value))
    return set()


def _tokens(value: Any) -> set[str]:
    """Every key and string value in the diagnostics."""
    if isinstance(value, str):
        return {value}
    if isinstance(value, dict):
        return set(value) | set().union(*map(_tokens, value.values()))
    if isinstance(value, list):
        return set().union(*map(_tokens, value))
    return set()


async def test_the_central_unit_and_the_roles(
    hass: HomeAssistant, hass_client, fake_nexo
) -> None:
    entry = await _setup(hass)
    data = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert data["central_unit"] == {
        "loaded": True,
        "firmware": "5.53 R1PLX1H2",
        "connected": True,
        "reply_terminator": True,
        "last_poll_ok": True,
        "last_error": None,
        "last_error_cause": None,
    }
    connection = data["connection"]
    assert connection.pop("since")
    assert connection == {
        "connections": 1,
        "connection_failures": 0,
        "reply_mismatches": 0,
        "setup_failures": 0,
        "failed_polling_cycles": 0,
        "reloads_after_no_answer": 0,
    }
    assert data["polling"]["intervals"] == {
        "interval_inputs": 5,
        "interval_outputs": 10,
        "interval_lights": 10,
        "interval_measurements": 60,
    }
    roles = data["roles"]
    assert roles["binary_sensors"] == 2
    assert roles["covers"] == 3
    assert roles["valves"] == 2
    assert roles["lights"] == 0
    # The name check after setup lists every type
    assert data["central_unit_resources"]["sensor"] == len(
        fake_nexo.listing[next(k for k in fake_nexo.listing if k.name == "SENSOR")]
    )


async def test_nothing_private(
    hass: HomeAssistant, hass_client, fake_nexo, freezer
) -> None:
    """The whole file - Home Assistant's part with the Repairs notices too - after a poll failed on a
    named resource: no address, password or name, not even inside a longer string."""
    options = {**OPTIONS, "lights": ["L1"], "switches": ["L1"]}  # a Repairs notice
    entry = await _setup(hass, options)
    answer = fake_nexo.get_state

    def down(name: str) -> int:
        raise NexoConnectionError(f"gone while reading {name}")

    fake_nexo.get_state = down
    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    fake_nexo.get_state = answer
    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    file = await _get_diagnostics_for_config_entry(hass, hass_client, entry)
    data = file["data"]
    assert data["central_unit"]["last_error"] == "UpdateFailed"
    assert data["central_unit"]["last_error_cause"] == "NexoConnectionError"
    assert file["issues"]

    text = json.dumps(file, ensure_ascii=False)
    # The port as a value or after an address - not as a bare "1024", which the runner's own system info
    # (Home Assistant's part of the file) may hold, e.g. a kernel "7.0.0-1024-azure"
    for private in ("192.0.2.10", '"pw"', ": 1024", ":1024", '"1024"'):
        assert private not in text
    names = (
        _strings(options)
        | set(fake_nexo.states)
        | {name for names in fake_nexo.listing.values() for name in names}
    )
    assert not names & _tokens(file)
    # Inside a longer string: the names long enough not to match by chance
    assert not [name for name in names if len(name) > 3 and name in text]


async def test_a_lost_connection_is_counted_across_the_reload(
    hass: HomeAssistant, hass_client, fake_nexo, freezer
) -> None:
    """Three polling cycles without an answer reload the entry; its setup fails while the central
    unit is away and is retried. The counts survive it, and the file comes while retrying too."""
    entry = await _setup(hass)
    answer = fake_nexo.get_state

    def down(name: str) -> int:
        raise NexoConnectionError("gone")

    fake_nexo.get_state = down
    for _ in range(3):
        freezer.tick(timedelta(seconds=11))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.SETUP_RETRY

    data = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert data["central_unit"] == {
        "loaded": False,
        "state": "setup_retry",
        "firmware": "5.53 R1PLX1H2",
    }
    connection = data["connection"]
    # The three cycles and the first refresh of the setup that failed
    assert connection["failed_polling_cycles"] == 4
    assert connection["reloads_after_no_answer"] == 1
    assert connection["setup_failures"] == 1

    fake_nexo.get_state = answer
    freezer.tick(timedelta(minutes=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED

    connection = (await get_diagnostics_for_config_entry(hass, hass_client, entry))[
        "connection"
    ]
    assert connection["failed_polling_cycles"] == 4
    # The first setup's login, the failed one's and the retry's
    assert connection["connections"] == 3
