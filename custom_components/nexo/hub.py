"""One connection to the Nexo central unit, shared by every entity."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
import time
from typing import Any, TypeVar

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import KEEPALIVE_IDLE
from .nexo_client import ImportTypes, NexoClient, ThermostatInfo

_T = TypeVar("_T")


@dataclass
class ConnectionStats:
    """How the connection went since Home Assistant started, for the
    diagnostics. Kept per entry across its reloads: a reload after the central
    unit stopped answering is what they should show."""

    since: datetime = field(default_factory=dt_util.utcnow)
    # From the clients of the entry's earlier setups; the current one's are
    # added when it is read (NexoHub.connection_stats)
    connections: int = 0
    connection_failures: int = 0
    reply_mismatches: int = 0
    # Setups that could not connect, polling cycles with no answer, and the
    # reloads those cycles started
    setup_failures: int = 0
    failed_polling_cycles: int = 0
    reloads_after_no_answer: int = 0

    def add_client(self, client: NexoClient) -> None:
        self.connections += client.connections
        self.connection_failures += client.connection_failures
        self.reply_mismatches += client.reply_mismatches


class NexoHub:
    """Serialises every call to the blocking client and runs it off the loop.

    The client locks the socket per command, but some operations are more
    than one command - a listing is a query per resource - and must not have
    a poll interleaved between them. So every call goes through one asyncio
    lock here.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int,
        password: str,
        stats: ConnectionStats | None = None,
    ) -> None:
        self.hass = hass
        self.stats = ConnectionStats() if stats is None else stats
        self.host = host
        self.port = port
        self._password = password
        self._client: NexoClient | None = None
        self._lock = asyncio.Lock()
        self._resources: dict[ImportTypes, list[str]] = {}
        self._thermostats: list[ThermostatInfo] | None = None
        self._last_call = time.monotonic()

    @property
    def client(self) -> NexoClient:
        if self._client is None:
            raise RuntimeError("hub is not connected")
        return self._client

    async def async_connect(self) -> None:
        """Connect and log in. Raises NexoAuthError or NexoConnectionError."""
        async with self._lock:
            client = await self.hass.async_add_executor_job(
                partial(NexoClient, self.host, self._password, port=self.port)
            )
            if self._client is not None:
                self.stats.add_client(self._client)
            self._client = client

    async def async_disconnect(self) -> None:
        async with self._lock:
            if self._client is not None:
                await self.hass.async_add_executor_job(self._client.disconnect)
                self.stats.add_client(self._client)
                self._client = None

    @property
    def connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    @property
    def reply_terminator(self) -> bool | None:
        """Whether the card ends its replies with \\x00 (LAN+) or not (older LAN
        cards); None before the first reply of a connection."""
        return self._client.terminated if self._client is not None else None

    def connection_stats(self) -> ConnectionStats:
        """The entry's counts so far, the current client's included."""
        stats = ConnectionStats(**vars(self.stats))
        if self._client is not None:
            stats.add_client(self._client)
        return stats

    async def async_call(self, func: Callable[..., _T], *args: Any) -> _T:
        """Run a blocking function under the hub lock.

        func may be a client method or any function that takes the client as
        its first argument, for operations spanning several commands.
        """
        async with self._lock:
            try:
                return await self.hass.async_add_executor_job(func, *args)
            finally:
                self._last_call = time.monotonic()

    async def async_keepalive(self) -> None:
        """Ping the card if the connection has been quiet, so it stays open.

        Skipped while a call is running: that call is traffic already.
        """
        if self._client is None or self._lock.locked():
            return
        if time.monotonic() - self._last_call < KEEPALIVE_IDLE:
            return
        await self.async_call(self._client.ping)

    def cached_resources(self, resource_type: ImportTypes) -> list[str] | None:
        """The names of one type if already read, without asking the central
        unit; None if not read yet."""
        return self._resources.get(resource_type)

    async def async_resources(
        self, resource_type: ImportTypes, refresh: bool = False
    ) -> list[str]:
        """Return the resource names of one type, read once and cached; with
        refresh, read again - a resource added in the central unit since."""
        if refresh or resource_type not in self._resources:
            self._resources[resource_type] = await self.async_call(
                self.client.list_resources, resource_type
            )
        return self._resources[resource_type]

    async def async_thermostats(self, refresh: bool = False) -> list[ThermostatInfo]:
        """Return every thermostat with its thermometer and range, read once and
        cached; with refresh, read again."""
        if refresh or self._thermostats is None:
            self._thermostats = await self.async_call(self.client.list_thermostats)
        return self._thermostats
