"""
nexo_client - a client for the NexoVision protocol (Nexwell Nexo).

Production rewrite based on pyNexo.py from https://github.com/Tymec/NexoAPI
(MIT, Copyright (c) Tymec). The wire protocol is unchanged; error handling,
message framing and the public API have been rewritten.

Verified against a Nexo 5.53 R1PLX1H2 central unit with TUKAN modules, port 1024.

The text command layer (trigger_logic, turn_on, resource_status and friends)
follows the manufacturer's NexoTalk specification:
https://github.com/nexwell-mk/nexo-api - see nexo-talk.md and karta-lan.md.
Note that the numeric layer this client also uses ('system C', behind
get_state/set_state) is left undocumented there and stays reverse-engineered.

Differences from the original, and why:
  1. The central terminates every response with a \\x00 byte. The original
     compared responses directly against plain strings ('LOGIN OK'), so every
     such comparison evaluated to False and failures passed silently.
  2. Framing: messages are read up to the \\x00 terminator instead of assuming
     that a single recv() returns exactly one complete response. Note that
     handshake messages ('Welcome to Nexo!', 'NO uSSL') are NOT terminated -
     only post-login responses are, so the handshake is read unframed.
  3. Consistent Cp1250 encoding both ways (the original sent Cp1250 but
     decoded UTF-8).
  4. Failures raise exceptions instead of being swallowed or returned as None.
  5. Every loop is bounded; no unbounded recursion.
  6. Context manager support with guaranteed disconnect.
  7. list_resources() accepts both ImportTypes.LIGHT and "LIGHT".

Example:
    with NexoClient("192.0.2.10", "1234") as nexo:
        print(nexo.get_state("KITCHEN LIGHT"))
        nexo.trigger_logic("OPEN")
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from hashlib import md5
import logging
import math
import select
import socket
from threading import RLock
import time

__all__ = [
    "DeviceState",
    "ImportTypes",
    "NexoAuthError",
    "NexoClient",
    "NexoCommandError",
    "NexoConnectionError",
    "NexoError",
    "NexoProtocolError",
    "NexoResourceError",
    "NexoTimeoutError",
    "ThermostatInfo",
    "ThermostatState",
    "connect",
]

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------
# Exceptions
# --------------------------------------------------------------------------


class NexoError(Exception):
    """Base exception - catch this to catch everything below."""


class NexoConnectionError(NexoError):
    """The TCP connection to the central unit could not be established or kept."""


class NexoAuthError(NexoError):
    """The central unit rejected the password or did not confirm the login."""


class NexoTimeoutError(NexoError):
    """The central unit did not respond within the configured timeout."""


class NexoProtocolError(NexoError):
    """The central unit replied with something unexpected - protocol mismatch."""


class _ReplyMismatch(NexoProtocolError):
    """A reply naming another resource than the one asked for."""


class NexoCommandError(NexoError):
    """The central unit rejected a command (e.g. CMD WRONG).

    reply holds the central unit's own words, when it gave any.
    """

    def __init__(self, message: str, reply: str = "") -> None:
        super().__init__(message)
        self.reply = reply


class NexoResourceError(NexoError):
    """The named resource does not exist or its state cannot be read."""


# --------------------------------------------------------------------------
# Resource types (as understood by the central unit)
# --------------------------------------------------------------------------


class ImportTypes(Enum):
    """Numeric resource type IDs used by the 'system T' command."""

    SENSOR = 1
    ANALOGSENSOR = 2
    PARTITION = 3
    PARTITION24H = 4
    OUTPUT = 5
    OUTPUT_GROUP = 6
    LIGHT = 7
    DIMMER = 8
    LIGHT_GROUP = 9
    ANALOG_OUTPUT = 10
    ANALOGOUTPUT_GROUP = 11
    RGBW = 12
    RGBW_GROUP = 13
    BLIND = 14
    BLIND_GROUP = 15
    THERMOMETER = 16
    THERMOSTAT = 17
    THERMOSTAT_GROUP = 18
    WEATHER_STATION = 21
    GATE = 257
    VENTILATOR = 258


class DeviceState(Enum):
    ON = 1
    OFF = 0


@dataclass(frozen=True)
class ThermostatInfo:
    """A thermostat's entry in the resource list: its thermometer and the
    range its threshold may be set within, in whole degrees."""

    name: str
    thermometer: str
    minimum: int
    maximum: int


@dataclass(frozen=True)
class ThermostatState:
    """A thermostat's numeric state, unpacked.

    Measured: the high 16 bits are the threshold in tenths of a degree, then
    a byte that is 01 while the thermostat is active and a byte that is 01
    while its output is on. The output goes on when the room is warmer than
    the threshold - the direction is fixed in the central unit.
    """

    threshold: float
    active: bool
    output_on: bool

    @classmethod
    def unpack(cls, state: int) -> ThermostatState:
        return cls(
            threshold=((state >> 16) & 0xFFFF) / 10,
            active=bool((state >> 8) & 0xFF),
            output_on=bool(state & 0xFF),
        )


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------


class NexoClient:
    """
    A client for the NexoVision protocol.

    Protocol: raw TCP carrying text messages. Commands are prefixed with
    '@00000000:', responses to 'get' and 'ping' with '~00000000:'. Two kinds of
    card: the LAN+ (firmware 5.53 here) ends every reply with a \\x00 byte;
    the LAN card (firmware 5.35 at a tester's) ends none - a reply ends when the card goes
    quiet (Nexwell's karta-lan.md: a 20 ms reply timeout, one reply in one
    packet). The first reply after the login tells which (see `terminated`).

    The class is thread-safe (a single lock guards the socket), but one
    connection handles one command at a time - concurrent calls are serialised.
    """

    DEFAULT_PORT = 1024
    COMMAND_PREFIX = b"@00000000:"
    RESPONSE_PREFIX = "~00000000:"
    TERMINATOR = b"\x00"
    # Without the terminator (the LAN card): a reply ends after this much quiet
    # following its last byte - Nexwell's karta-lan.md (reply timeout 20 ms) and
    # a measurement on both kinds of card, 2026-12-26: 600 of 600 replies in one
    # piece, no gap inside a reply. The first byte is waited for as with a
    # terminator (`timeout`): the LAN card took up to 113 ms to start.
    UNTERMINATED_QUIET = 0.02
    # Replies that are complete as they are - no quiet waited for them (the
    # login's reply is read in the handshake, as whatever arrives in one read)
    WHOLE_REPLIES = (b"CMD OK", b"~00000000:pong")
    # The greetings of the two kinds of card ('Nexo' also on some LAN cards)
    GREETINGS = ("Nexo", "AISIS")
    ENCODING = "Cp1250"
    BUFFER_SIZE = 16384

    # Hard limits - guard against spinning forever on a misbehaving central unit
    MAX_QUEUE_DRAIN = 200
    MAX_RESOURCES_PER_TYPE = 500
    MAX_FRAME_BYTES = 1_048_576

    # From the manufacturer's NexoTalk spec
    MAX_COMMAND_DATA = 240
    MAX_LOGIC_COMMAND = 7

    # A reply is fetched by polling 'get'. The waits below count polls, not
    # seconds: a slow round trip does not cut a wait short, so a busy central
    # unit makes a command take longer but never loses its answer.
    REPLY_POLL_INTERVAL = 0.05
    # Queries: the central unit can take long to answer while running a
    # sequence - about 2 s.
    QUERY_REPLY_POLLS = 40
    # Switching an output on or off, or setting a dimmer's level. Success is
    # silent; a refusal comes in the reply to a following poll. Measured in
    # 1404 refusals, also with the remote panel open, the phone app connected
    # and the gate sequence running: always by the 2nd poll. 4 leaves a margin
    # of 2 - do not go below 3, or refusals may be reported as success.
    CONTROL_REPLY_POLLS = 4
    # Logic commands return what the logic answers, never measured - kept at
    # the original 0.5 s.
    LOGIC_REPLY_POLLS = 10
    # Other text commands (blinds, door, thermostats, alarm), not used by the
    # integration and not measured - kept at the original 0.5 s.
    COMMAND_REPLY_POLLS = 10

    # How many times to re-ask for one list entry whose answer went astray
    LISTING_ATTEMPTS = 3

    def __init__(
        self,
        host: str,
        password: str,
        port: int = DEFAULT_PORT,
        timeout: float = 5.0,
        connect_timeout: float = 5.0,
        retries: int = 2,
        use_ssl: bool = False,
        auto_connect: bool = True,
        *,
        drop_terminator: bool = False,
    ) -> None:
        """
        :param host: IP address of the central unit
        :param password: central unit password/PIN (same as used by NexoVision)
        :param port: NexoVision service port (1024; port 1025 serves the remote
                     panel, a different binary protocol this client cannot speak)
        :param timeout: how long to wait for a response to a command [s]
        :param connect_timeout: how long to wait for the TCP connection [s]
        :param retries: how many times to retry a command after a connection error
        :param use_ssl: negotiate uSSL instead of a plaintext connection
        :param auto_connect: connect immediately in the constructor
        :param drop_terminator: measurement only, never set by the integration -
            removes every \\x00 as it arrives, so a card with the terminator
            runs the path of the cards without it
        """
        if not host:
            raise ValueError("host must not be empty")
        if retries < 0:
            raise ValueError("retries must not be negative")

        self.host = host
        self.port = port
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.retries = retries
        self.use_ssl = use_ssl

        self._password = password
        self._sock: socket.socket | None = None
        self._buffer = bytearray()
        self._lock = RLock()
        self._authenticated = False
        self._drop_terminator = drop_terminator
        # Whether the card ends its replies with \x00: None until the first
        # reply after the login tells (each connection asks again)
        self.terminated: bool | None = None
        # The verb of the last command sent ('get', 'system', ...), for the
        # warning about data that came after its reply - no resource names
        self._last_verb = ""
        # Replies that named another resource, asked again (get_state); a counter
        # for the debug log, to see how often it happens at home
        self.reply_mismatches = 0
        # For the diagnostics: logins (the first one included) and command
        # attempts that lost the connection - each retry counts
        self.connections = 0
        self.connection_failures = 0

        if auto_connect:
            self.connect()

    # ---------------------------------------------------------------- lifecycle

    def __enter__(self) -> NexoClient:
        if not self.is_connected:
            self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.disconnect()

    def __repr__(self) -> str:
        state = "connected" if self.is_connected else "disconnected"
        return f"<NexoClient {self.host}:{self.port} {state}>"

    @property
    def is_connected(self) -> bool:
        return self._sock is not None and self._authenticated

    def connect(self) -> None:
        """Open the connection, negotiate encryption and authenticate."""
        with self._lock:
            self._close_socket()
            self._buffer.clear()
            self._authenticated = False
            self.terminated = None

            try:
                self._sock = socket.create_connection(
                    (self.host, self.port), timeout=self.connect_timeout
                )
                self._sock.settimeout(self.timeout)
                self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError as exc:
                self._sock = None
                raise NexoConnectionError(
                    f"Cannot connect to {self.host}:{self.port} ({exc})"
                ) from exc

            greeting = self._read_frame(framed=False)
            log.debug("Greeting from central unit: %r", greeting)
            if not any(word in greeting for word in self.GREETINGS):
                self._close_socket()
                raise NexoProtocolError(
                    f"Unexpected greeting from {self.host}:{self.port}: {greeting!r}. "
                    f"Is this the NexoVision service port (usually 1024)?"
                )

            self._negotiate_encryption()
            self._authenticate()
            self._drain_queue()
            self.connections += 1
            log.info("Connected to Nexo central unit at %s:%s", self.host, self.port)

    def disconnect(self) -> None:
        """Close the connection. Safe to call repeatedly."""
        with self._lock:
            self._close_socket()
            self._authenticated = False
            self._buffer.clear()
            log.debug("Disconnected from %s:%s", self.host, self.port)

    def _close_socket(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            finally:
                self._sock = None

    # ---------------------------------------------------------------- handshake

    def _negotiate_encryption(self) -> None:
        self._send_raw(b"uSSL\n" if self.use_ssl else b"plain\n")
        response = self._read_frame(framed=False)
        if response.startswith("uSSL OK"):
            self.use_ssl = True
            log.debug("Negotiated: uSSL")
        elif response.startswith("NO uSSL"):
            self.use_ssl = False
            log.debug("Negotiated: plaintext connection")
        else:
            self._close_socket()
            raise NexoProtocolError(
                f"Unexpected response to encryption negotiation: {response!r}"
            )

    def _authenticate(self) -> None:
        try:
            password_bytes = self._password.encode("ISO-8859-1")
        except UnicodeEncodeError as exc:
            raise NexoAuthError(
                "Password contains characters not representable in ISO-8859-1"
            ) from exc

        payload = bytearray(md5(password_bytes).digest())
        payload.append(0)  # terminator
        payload.append(10)  # newline the central unit expects

        self._send_raw(bytes(payload))
        response = self._read_frame(framed=False)

        if response.startswith("LOGIN OK"):
            self._authenticated = True
            log.debug("Login accepted")
        elif response.startswith("LOGIN FAILED"):
            self._close_socket()
            raise NexoAuthError("Central unit rejected the password (LOGIN FAILED)")
        else:
            self._close_socket()
            raise NexoProtocolError(f"Unexpected response to login: {response!r}")

    def _drain_queue(self) -> None:
        """Flush the central unit's pending event queue (bounded attempts).

        Its first reply also tells whether the card ends replies with \\x00
        (`terminated`, read in `_read_frame`)."""
        # Bytes left after the handshake would be taken for the start of that
        # first reply - and could tell the kind of card wrong
        self._buffer.clear()
        for _ in range(self.MAX_QUEUE_DRAIN):
            if self._command("get") == self.RESPONSE_PREFIX:
                return
        raise NexoProtocolError(
            f"Event queue did not drain after {self.MAX_QUEUE_DRAIN} attempts"
        )

    # ---------------------------------------------------------------- transport

    def _send_raw(self, payload: bytes) -> None:
        if self._sock is None:
            raise NexoConnectionError("No active connection")
        try:
            self._sock.sendall(payload)
        except TimeoutError as exc:
            raise NexoTimeoutError(f"Timed out sending to {self.host}") from exc
        except OSError as exc:
            self._close_socket()
            raise NexoConnectionError(f"Send failed to {self.host}: {exc}") from exc

    def _read_frame(self, framed: bool = True) -> str:
        """
        Read one message from the central unit.

        :param framed: when True, read up to and including the \\x00 terminator.
            The buffer is shared between calls, so coalesced responses (two in
            one packet) and split responses (one across two packets) are both
            handled.

            When False, return whatever arrives in a single read. The central
            unit does NOT terminate its handshake messages ('Welcome to Nexo!',
            'NO uSSL') with \\x00 - only post-login responses are framed. Waiting
            for a terminator during the handshake would block until timeout.
        """
        if self._sock is None:
            raise NexoConnectionError("No active connection")
        if framed and self.terminated is not True:
            return self._read_unterminated()

        while self.TERMINATOR not in self._buffer:
            if not framed and self._buffer:
                break  # unframed handshake message - take what arrived
            if len(self._buffer) > self.MAX_FRAME_BYTES:
                self._close_socket()
                raise NexoProtocolError(
                    "Response exceeded the size limit without a terminator"
                )
            self._buffer.extend(self._recv())

        if self.TERMINATOR in self._buffer:
            raw, _, rest = bytes(self._buffer).partition(self.TERMINATOR)
            self._buffer = bytearray(rest)
        else:
            raw = bytes(self._buffer)
            self._buffer.clear()
        return raw.decode(self.ENCODING, errors="replace").strip()

    def _recv(self) -> bytes:
        """One read from the socket, waiting up to `timeout`; an empty read (the
        card closed the connection) and errors raise."""
        assert self._sock is not None
        try:
            chunk = self._sock.recv(self.BUFFER_SIZE)
        except TimeoutError as exc:
            raise NexoTimeoutError(
                f"Central unit {self.host} did not respond within {self.timeout}s"
            ) from exc
        except OSError as exc:
            self._close_socket()
            raise NexoConnectionError(f"Read failed from {self.host}: {exc}") from exc
        if not chunk:
            self._close_socket()
            raise NexoConnectionError(
                f"Central unit {self.host} closed the connection. "
                f"Is another application (e.g. NexoVision) holding the session?"
            )
        if self._drop_terminator:
            chunk = chunk.replace(self.TERMINATOR, b"")
        return chunk

    def _quiet(self, seconds: float) -> bool:
        """True when nothing arrives within `seconds`.

        poll, not select: select refuses a socket numbered 1024 or higher, and
        Home Assistant raises its open-file limit above that."""
        assert self._sock is not None
        try:
            poller = select.poll()
            poller.register(self._sock, select.POLLIN)
            ready = poller.poll(math.ceil(seconds * 1000))
        except (OSError, ValueError) as exc:
            self._close_socket()
            raise NexoConnectionError(f"Read failed from {self.host}: {exc}") from exc
        return not ready

    def _read_unterminated(self) -> str:
        """One reply from a card that may not end it with \\x00 - also the first
        reply of a connection, which tells which kind the card is.

        The first byte is waited for as with a terminator (`timeout`); then the
        reply ends at a \\x00 (the card has one - `terminated` becomes True), at a
        reply that is whole as it is (`WHOLE_REPLIES`), or after
        `UNTERMINATED_QUIET` with nothing more (`terminated` becomes False).
        """
        while not self._buffer:
            self._buffer.extend(self._recv())
        while True:
            if self.TERMINATOR in self._buffer:
                if self.terminated is None:
                    self.terminated = True
                    log.debug("The card ends its replies with \\x00")
                raw, _, rest = bytes(self._buffer).partition(self.TERMINATOR)
                self._buffer = bytearray(rest)
                break
            if self.terminated is False and bytes(self._buffer) in self.WHOLE_REPLIES:
                raw = bytes(self._buffer)
                self._buffer.clear()
                break
            if len(self._buffer) > self.MAX_FRAME_BYTES:
                self._close_socket()
                raise NexoProtocolError("Response exceeded the size limit")
            if self._quiet(self.UNTERMINATED_QUIET):
                if self.terminated is None:
                    self.terminated = False
                    log.debug(
                        "The card does not end its replies with \\x00 - a reply "
                        "ends after %d ms of quiet",
                        self.UNTERMINATED_QUIET * 1000,
                    )
                raw = bytes(self._buffer)
                self._buffer.clear()
                break
            self._buffer.extend(self._recv())
        return raw.decode(self.ENCODING, errors="replace").strip()

    def _discard_stray(self) -> None:
        """Without the terminator: anything that came after the last reply and
        before the next command would be taken for that command's reply - drop
        it, with a warning."""
        if self.terminated is not False or self._sock is None:
            return
        stray = bytearray(self._buffer)
        self._buffer.clear()
        while not self._quiet(0):
            stray.extend(self._recv())
            if len(stray) > self.MAX_FRAME_BYTES:
                self._close_socket()
                raise NexoProtocolError("The card keeps sending data nobody asked for")
        if stray:
            # Never measured (0 of 600): a reply cut by a gap longer than the
            # quiet. Its content is not logged - it can hold resource names
            log.warning(
                "The card sent %d more bytes after the reply to %r - that reply "
                "may have been incomplete; the extra bytes were dropped",
                len(stray),
                self._last_verb,
            )

    def _command(self, command: str) -> str:
        """Send a prefixed command and return the raw response (no retrying)."""
        payload = self.COMMAND_PREFIX + command.encode(self.ENCODING) + self.TERMINATOR
        self._discard_stray()
        self._send_raw(payload)
        self._last_verb = command.split(" ", 1)[0]
        return self._read_frame()

    def _command_retrying(self, command: str, log_as: str | None = None) -> str:
        """
        Like _command, but reconnects and retries on connection failures.

        log_as stands in for the command in log lines and error messages, so
        commands carrying a user password never reach either.
        """
        label = command if log_as is None else log_as
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                with self._lock:
                    if self._sock is None:
                        self.connect()
                    return self._command(command)
            except (NexoConnectionError, NexoTimeoutError) as exc:
                last = exc
                self.connection_failures += 1
                if attempt < self.retries:
                    log.warning(
                        "Command %r failed (%s) - retrying (%d/%d)",
                        label,
                        exc,
                        attempt + 1,
                        self.retries,
                    )
                    self._close_socket()
                    time.sleep(0.5 * (attempt + 1))
        raise NexoConnectionError(
            f"Command {label!r} failed after {self.retries + 1} attempts"
        ) from last

    def _command_once(self, command: str, log_as: str | None = None) -> str:
        """Like _command, but never sends twice: a lost connection before the
        command goes out is reconnected, anything after it is an error.

        For arming and disarming - a retry after a timeout could repeat a
        wrong password, and three wrong ones start the alarm scheme.
        """
        label = command if log_as is None else log_as
        with self._lock:
            if self._sock is None:
                self.connect()
            try:
                return self._command(command)
            except (NexoConnectionError, NexoTimeoutError) as exc:
                self.connection_failures += 1
                self._close_socket()
                raise NexoConnectionError(
                    f"Command {label!r} not confirmed; not sent again"
                ) from exc

    # ---------------------------------------------------------------- public API

    def ping(self) -> bool:
        """Check whether the central unit responds. Never raises - returns a bool."""
        try:
            return self._command_retrying("ping") == f"{self.RESPONSE_PREFIX}pong"
        except NexoError:
            return False

    def get_state(self, name: str) -> int:
        """
        Return the current state of the named resource.

        A reply naming another resource is asked again once: the card seems to
        answer every session from one queue, so another client's query (a
        script polling, an app on a phone) can take this one's place
        (2026-10-11, one Step press in about 25). A read changes nothing, so
        asking again is safe; commands are never sent twice.

        :raises NexoResourceError: if the resource is unknown or the state is unreadable
        :raises NexoProtocolError: if the reply belongs to another query twice in a row
        """
        if not name:
            raise ValueError("resource name must not be empty")
        try:
            return self._get_state_once(name)
        except _ReplyMismatch as exc:
            self.reply_mismatches += 1
            log.debug("%s - asking once more (%d so far)", exc, self.reply_mismatches)
        return self._get_state_once(name)

    def _get_state_once(self, name: str) -> int:
        response = self._system_c(name, "?", reply_polls=self.QUERY_REPLY_POLLS)
        body = self._strip_prefix(response)

        if not body:
            waited = self.QUERY_REPLY_POLLS * self.REPLY_POLL_INTERVAL
            raise NexoTimeoutError(
                f"Central unit did not answer the query for {name!r} within "
                f"{waited:g}s - it may be busy running a sequence"
            )

        # The central unit echoes the resource name back. A reply naming
        # something else is an earlier command's answer arriving late, which
        # means every later read would be off by one - resynchronise and say so
        # rather than hand back another resource's state.
        if not body.startswith(name):
            self._drain_queue()
            raise _ReplyMismatch(
                f"Asked for {name!r} but the card replied {body!r}. The reply "
                f"queue was out of step and has been resynchronised."
            )

        value = body.rsplit(" ", 1)[-1]
        try:
            return int(value)
        except ValueError as exc:
            raise NexoResourceError(
                f"Cannot read the state of {name!r} - central unit returned "
                f"{response!r}. Check that the resource name matches the system exactly."
            ) from exc

    def set_state(self, name: str, state: int | bool | DeviceState) -> int:
        """
        Set the state of a resource and return the state read back afterwards.

        :raises NexoResourceError: if the change could not be confirmed
        """
        if isinstance(state, DeviceState):
            value = state.value
        elif isinstance(state, bool) or state in (0, 1):
            value = int(state)
        else:
            raise ValueError(
                f"state must be 0, 1, a bool or DeviceState, got {state!r}"
            )

        self._system_c(name, str(value))
        return self.get_state(name)

    def pulse(self, name: str, seconds: float = 1.0) -> None:
        """
        Momentary pulse: switch the resource on, wait, switch it off.
        Mirrors the gate-control sequence defined inside the Nexo system.

        The resource is switched off even if an error occurs mid-pulse.
        """
        if seconds <= 0:
            raise ValueError("seconds must be positive")

        log.info("Pulsing %r for %.2fs", name, seconds)
        self.set_state(name, 1)
        try:
            time.sleep(seconds)
        finally:
            try:
                self.set_state(name, 0)
            except NexoError:
                log.error(
                    "CRITICAL: failed to switch %r back off after the pulse - "
                    "the output may still be energised!",
                    name,
                )
                raise

    def _system_c(self, name: str, argument: str, reply_polls: int = 1) -> str:
        """The 'system C' command - read or write a single resource's state."""
        if "'" in name:
            raise ValueError("resource name must not contain an apostrophe")

        ack = self._command_retrying(f"system C '{name}' {argument}")
        if ack != "CMD OK":
            raise NexoCommandError(
                f"Central unit rejected the command for {name!r}: {ack!r}"
            )
        return self._await_reply(reply_polls)

    def _strip_prefix(self, frame: str) -> str:
        if frame.startswith(self.RESPONSE_PREFIX):
            frame = frame[len(self.RESPONSE_PREFIX) :]
        return frame.strip()

    def _await_reply(self, polls: int) -> str:
        """
        Poll 'get' until the central unit has put its answer in the card's
        buffer, at most `polls` times.

        The card acknowledges a command straight away, but the central unit
        needs a few to a few dozen milliseconds to answer - much longer while
        it is busy, for instance running a gate sequence. Re-sending the
        command instead of polling would queue a second answer and leave every
        later read reading the previous one.

        One poll reads once, for commands whose answer is not needed.
        """
        for remaining in range(max(1, polls), 0, -1):
            reply = self._command_retrying("get")
            if reply != self.RESPONSE_PREFIX:
                return reply
            if remaining > 1:
                time.sleep(self.REPLY_POLL_INTERVAL)
        return reply

    # ------------------------------------------------------- text commands

    def trigger_logic(self, command: str) -> str:
        """
        Send an external text command that Nexo logic can match with an
        external command condition, running a sequence defined in the
        system itself instead of driving resources from here.

        Returns whatever the logic sends back to the card, empty if nothing.
        """
        if not command:
            raise ValueError("logic command must not be empty")
        if len(command) > self.MAX_LOGIC_COMMAND:
            raise ValueError(
                f"logic command must be at most {self.MAX_LOGIC_COMMAND} "
                f"characters, got {len(command)}"
            )
        self._reject_control_characters(command, "logic command")
        return self._system("logic", command, reply_polls=self.LOGIC_REPLY_POLLS)

    def turn_on(self, name: str) -> None:
        """Switch on a relay, OC or lighting output."""
        self._control(
            f"wlacz {self._quote(name)}", reply_polls=self.CONTROL_REPLY_POLLS
        )

    def turn_off(self, name: str) -> None:
        """Switch off a relay, OC or lighting output."""
        self._control(
            f"wylacz {self._quote(name)}", reply_polls=self.CONTROL_REPLY_POLLS
        )

    MAX_LEVEL = 255

    def set_level(self, name: str, level: int) -> None:
        """Switch a dimmer on at a level from 1 to 255 (full).

        Not in the manufacturer's documentation; measured: a dimmer's state
        has the level in its high byte and 01 (on) in its low byte, 50 %
        reading 0x8201, and the numeric command takes the same encoding.
        'wlacz' always switches a dimmer on at 255. Level 0 is not accepted
        here: high byte 0 with the on bit is a state never observed - switch
        off with turn_off instead.
        """
        if not 1 <= level <= self.MAX_LEVEL:
            raise ValueError(f"level must be 1-{self.MAX_LEVEL}, got {level!r}")
        reply = self._system_c(
            name, str(level << 8 | 1), reply_polls=self.CONTROL_REPLY_POLLS
        )
        failure = self._strip_prefix(reply)
        if failure:
            raise NexoCommandError(
                f"Central unit refused level {level} for {name!r}: {failure}"
            )

    def set_analog_level(self, name: str, level: int) -> None:
        """Set an analogue (0-10 V) output's level, 0-255; 0 is the bottom of
        its range.

        Measured: the state reads as a dimmer's (level in the high byte, 01 in
        the low byte, 0 at level 0) and the numeric command takes the same
        encoding, with a bare 0 for level 0. 'wlacz' and 'wylacz' are refused
        for these outputs ("Nieznane wyjscie lub grupa wyjsc"). The level
        alone switches nothing on - a device usually has its own power output.
        """
        if isinstance(level, bool) or not isinstance(level, int):
            raise TypeError(f"level must be an integer, got {level!r}")
        if not 0 <= level <= self.MAX_LEVEL:
            raise ValueError(f"level must be 0-{self.MAX_LEVEL}, got {level!r}")
        value = level << 8 | 1 if level else 0
        reply = self._system_c(name, str(value), reply_polls=self.CONTROL_REPLY_POLLS)
        failure = self._strip_prefix(reply)
        if failure:
            raise NexoCommandError(
                f"Central unit refused level {level} for {name!r}: {failure}"
            )

    # A blind output's state word, and the values that drive it (measured
    # 2026-10-06): the word shows the relay - lowering or raising while the
    # module holds it for the time configured in the output, then stopped.
    BLIND_STOPPED = 0
    BLIND_LOWERING = 1
    BLIND_RAISING = 2

    def move_blind(self, name: str, value: int) -> None:
        """Raise (2), lower (1) or stop (0) a blind output.

        Measured: the numeric command takes the state word's own values; 0
        releases the relay before its time, the only stop there is - the text
        commands 'podnies' and 'opusc' have no stop and no reply to check.
        """
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value
            not in (self.BLIND_STOPPED, self.BLIND_LOWERING, self.BLIND_RAISING)
        ):
            raise ValueError(f"blind value must be 0, 1 or 2, got {value!r}")
        reply = self._system_c(name, str(value), reply_polls=self.CONTROL_REPLY_POLLS)
        failure = self._strip_prefix(reply)
        if failure:
            raise NexoCommandError(
                f"Central unit refused {value} for blind {name!r}: {failure}"
            )

    def blind_up(self, name: str) -> None:
        self._control(f"podnies {self._quote(name)}")

    def blind_down(self, name: str) -> None:
        self._control(f"opusc {self._quote(name)}")

    def open_door(self) -> None:
        """Release the videodoorphone door strike."""
        self._control("otworz")

    def set_thermostat(self, temperature: int, name: str) -> None:
        """Set a thermostat's threshold, in whole degrees.

        The number goes without a sign: a bare '+' or '-' switches the
        thermostat on or off. Setting the threshold also switches it on
        (the manufacturer's GSM card manual).
        """
        if isinstance(temperature, bool) or not isinstance(temperature, int):
            raise TypeError(f"temperature must be an integer, got {temperature!r}")
        self._control(
            f"ustaw {temperature} {self._quote(name)}",
            reply_polls=self.CONTROL_REPLY_POLLS,
        )

    def write_thermostat(self, name: str, threshold: float, active: bool) -> None:
        """Set a thermostat's threshold, in tenths of a degree, and whether it
        is on - in one command, as NexoVision does.

        Captured from NexoVision and verified: 'system C' takes
        (threshold_in_tenths << 8) | active - not the packed word it reads
        back (writing that drops the threshold to its minimum). An active
        thermostat re-evaluates its output at once; one written with active
        off switches off, its output with it. The central unit keeps the
        threshold within the thermostat's range.
        """
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            raise TypeError(f"threshold must be a number, got {threshold!r}")
        tenths = round(threshold * 10)
        if not 0 <= tenths <= 0xFFFF:
            raise ValueError(f"threshold out of range: {threshold!r}")
        reply = self._system_c(
            name,
            str(tenths << 8 | int(bool(active))),
            reply_polls=self.CONTROL_REPLY_POLLS,
        )
        failure = self._strip_prefix(reply)
        if failure:
            raise NexoCommandError(
                f"Central unit refused threshold {threshold} for {name!r}: {failure}"
            )

    def thermostat_on(self, name: str) -> None:
        """Switch a thermostat on, keeping its threshold."""
        self._control(
            f"ustaw + {self._quote(name)}", reply_polls=self.CONTROL_REPLY_POLLS
        )

    def thermostat_off(self, name: str) -> None:
        """Switch a thermostat off, keeping its threshold; its output goes off."""
        self._control(
            f"ustaw - {self._quote(name)}", reply_polls=self.CONTROL_REPLY_POLLS
        )

    def list_thermostats(self) -> list[ThermostatInfo]:
        """Every thermostat with its thermometer and threshold range.

        A thermostat's list entry carries them on further lines:
        '~T 17 0 TRS HALL', 'TMP HALL', '15', '30'.
        """
        result: list[ThermostatInfo] = []
        for index in range(self.MAX_RESOURCES_PER_TYPE):
            lines = self._list_entry_lines(ImportTypes.THERMOSTAT, index)
            if lines is None:
                break
            try:
                name, thermometer, minimum, maximum = (
                    line.strip() for line in lines[:4]
                )
                result.append(
                    ThermostatInfo(name, thermometer, int(minimum), int(maximum))
                )
            except ValueError:
                log.warning("Unreadable thermostat entry %d: %r", index, lines)
        return result

    # The central unit's replies to arming and disarming (measured 2026-10-05):
    # it answers success too - "PARTYCJE; haslo poprawne (uzytkownik: Admin),
    # uzbrojono:" - and a wrong password with "... haslo niepoprawne"
    WRONG_PASSWORD = "haslo niepoprawne"
    RIGHT_PASSWORD = "haslo poprawne"

    def _partition_command(self, verb: str, password: str, partition: str) -> str:
        """Send 'uzbroj' or 'rozbroj' once and return the central unit's
        reply on success; a refusal - a wrong password included - raises."""
        shown = f"{verb} <password> {self._quote(partition)}"
        reply = self._system(
            "command",
            f"{verb} {self._credential(password)} {self._quote(partition)}",
            shown_as=shown,
            reply_polls=self.COMMAND_REPLY_POLLS,
            once=True,
        )
        if self.RIGHT_PASSWORD in reply and self.WRONG_PASSWORD not in reply:
            log.info("%s: %s", shown, reply)
            return reply
        if reply:
            raise NexoCommandError(
                f"Central unit refused {shown!r}: {reply}", reply=reply
            )
        return reply

    def arm(self, password: str, partition: str) -> str:
        """Arm a partition with a user password, which is kept out of logs.

        Sent once, never retried. A wrong password is refused with
        "PARTYCJE; proba modyfikacji stanu - haslo niepoprawne".
        """
        return self._partition_command("uzbroj", password, partition)

    def disarm(self, password: str, partition: str) -> str:
        """Disarm a partition with a user password, which is kept out of logs.
        Sent once, never retried."""
        return self._partition_command("rozbroj", password, partition)

    def resource_status(self, name: str) -> str:
        """Ask the system for a resource's state as free-form text."""
        return self._system(
            "command",
            f"stan {self._quote(name)}",
            reply_polls=self.QUERY_REPLY_POLLS,
        )

    def system_info(self) -> str:
        """Firmware version and uptime, as the central unit reports them."""
        return self._system("command", "system", reply_polls=self.QUERY_REPLY_POLLS)

    # ------------------------------------------------- text command plumbing

    @staticmethod
    def _reject_control_characters(value: str, label: str) -> None:
        if any(char in value for char in "\x00\r\n"):
            raise ValueError(f"{label} must not contain control characters")

    @classmethod
    def _quote(cls, name: str) -> str:
        """Names containing a space are passed in apostrophes."""
        if not name:
            raise ValueError("resource name must not be empty")
        if "'" in name:
            raise ValueError("resource name must not contain an apostrophe")
        cls._reject_control_characters(name, "resource name")
        return f"'{name}'" if " " in name else name

    @classmethod
    def _credential(cls, password: str) -> str:
        if not password:
            raise ValueError("password must not be empty")
        if " " in password:
            raise ValueError("password must not contain a space")
        cls._reject_control_characters(password, "password")
        return password

    def _control(
        self,
        payload: str,
        shown_as: str | None = None,
        reply_polls: int | None = None,
        once: bool = False,
    ) -> None:
        """
        Run a control command. The central unit stays silent when it works and
        describes the failure in the reply the following 'get' picks up.
        """
        failure = self._system(
            "command",
            payload,
            shown_as=shown_as,
            reply_polls=(
                self.COMMAND_REPLY_POLLS if reply_polls is None else reply_polls
            ),
            once=once,
        )
        if failure:
            raise NexoCommandError(
                f"Central unit refused {shown_as or payload!r}: {failure}"
            )

    def _system(
        self,
        subcommand: str,
        argument: str = "",
        shown_as: str | None = None,
        reply_polls: int = 1,
        once: bool = False,
    ) -> str:
        """Send 'system <subcommand> <argument>' and return the reply payload."""
        data = f"system {subcommand} {argument}".rstrip()
        if len(data) > self.MAX_COMMAND_DATA:
            raise ValueError(
                f"command data is {len(data)} characters, the card accepts at "
                f"most {self.MAX_COMMAND_DATA}"
            )

        safe = None if shown_as is None else f"system {subcommand} {shown_as}"
        send = self._command_once if once else self._command_retrying
        ack = send(data, log_as=safe)
        if ack != "CMD OK":
            raise NexoCommandError(f"Card rejected {safe or data!r}: {ack!r}")

        return self._strip_prefix(self._await_reply(reply_polls))

    # ---------------------------------------------------------------- resources

    def list_resources(self, resource_type: ImportTypes | str) -> list[str]:
        """
        Return the names of every resource of the given type.

        Accepts either ImportTypes.LIGHT or "LIGHT".
        """
        rtype = self._coerce_type(resource_type)
        names: list[str] = []

        for index in range(self.MAX_RESOURCES_PER_TYPE):
            name = self._list_entry(rtype, index)
            if name is None:
                break  # end of the list for this type
            names.append(name)
        else:
            log.warning(
                "Hit the %d-resource limit for type %s - the list may be truncated",
                self.MAX_RESOURCES_PER_TYPE,
                rtype.name,
            )

        log.debug("Type %s: %d resources", rtype.name, len(names))
        return names

    def _list_entry(self, rtype: ImportTypes, index: int) -> str | None:
        """Return the name at one index of a type's list, or None past its end."""
        lines = self._list_entry_lines(rtype, index)
        if lines is None:
            return None
        return lines[0].strip() if lines else ""

    def _list_entry_lines(self, rtype: ImportTypes, index: int) -> list[str] | None:
        """
        Return the lines of one entry of a type's list - the name first - or
        None past its end.

        The central unit echoes type and index back ('~T 1 0 PIR HALL', and a
        bare '~T 1 28' past the end), so an answer to another query can be
        told apart. Taking the first reply on trust used to truncate lists
        (an answer not there yet read as the end) or shift them by one (a late
        answer read as the next entry), without any error.
        """
        header = f"~T {rtype.value} {index}"
        for _ in range(self.LISTING_ATTEMPTS):
            ack = self._command_retrying(f"system T {rtype.value} {index} ?")
            if ack != "CMD OK":
                raise NexoCommandError(
                    f"Central unit rejected listing {rtype.name} at index {index}: {ack!r}"
                )

            reply = self._strip_prefix(self._await_reply(self.QUERY_REPLY_POLLS))
            if reply == header:
                return None
            if reply.startswith(header + " "):
                # THERMOSTAT entries carry the linked thermometer and the
                # allowed temperature range on further lines.
                return reply[len(header) + 1 :].splitlines()

            log.debug(
                "Listing %s at index %d got %r - resynchronising and asking again",
                rtype.name,
                index,
                reply,
            )
            self._drain_queue()

        raise NexoProtocolError(
            f"No answer for {rtype.name} entry {index} after "
            f"{self.LISTING_ATTEMPTS} attempts"
        )

    def list_all_resources(
        self, skip_errors: bool = True
    ) -> dict[ImportTypes, list[str]]:
        """
        Return every resource on the central unit, grouped by type.

        :param skip_errors: when True, a type that cannot be read is skipped
                            with a warning instead of aborting the whole scan
        """
        result: dict[ImportTypes, list[str]] = {}
        for rtype in ImportTypes:
            try:
                names = self.list_resources(rtype)
            except NexoError as exc:
                if not skip_errors:
                    raise
                log.warning("Skipped type %s: %s", rtype.name, exc)
                continue
            if names:
                result[rtype] = names
        return result

    def find_resource(self, fragment: str) -> dict[ImportTypes, list[str]]:
        """Find resources whose name contains the given fragment (case-insensitive)."""
        needle = fragment.casefold()
        matches: dict[ImportTypes, list[str]] = {}
        for rtype, names in self.list_all_resources().items():
            hits = [n for n in names if needle in n.casefold()]
            if hits:
                matches[rtype] = hits
        return matches

    @staticmethod
    def _coerce_type(resource_type: ImportTypes | str) -> ImportTypes:
        if isinstance(resource_type, ImportTypes):
            return resource_type
        try:
            return ImportTypes[str(resource_type).upper()]
        except KeyError as exc:
            valid = ", ".join(t.name for t in ImportTypes)
            raise NexoResourceError(
                f"Unknown resource type {resource_type!r}. Valid types: {valid}"
            ) from exc


@contextmanager
def connect(host: str, password: str, **kwargs) -> Iterator[NexoClient]:
    """Shorthand: with connect(ip, password) as nexo: ..."""
    client = NexoClient(host, password, **kwargs)
    try:
        yield client
    finally:
        client.disconnect()
