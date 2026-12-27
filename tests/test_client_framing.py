"""Where a reply ends: with the \\x00 terminator (LAN+) or after quiet (the LAN card, issue #1).

A socket pair stands in for the card (the tests may open no network socket); a thread answers each command with
pieces at set delays.
"""

from __future__ import annotations

from collections.abc import Callable
import contextlib
import logging
import os
import resource
import socket
import threading
import time
from unittest.mock import patch

import pytest

from custom_components.nexo.nexo_client import NexoClient, NexoProtocolError

EMPTY = b"~00000000:"
Piece = tuple[float, bytes]  # (delay before it [s], bytes)


class _Pair(socket.socket):
    """The client's end of a socket pair: TCP options (TCP_NODELAY) do not apply to it."""

    def setsockopt(self, *args, **kwargs) -> None:  # type: ignore[override]
        return None


class Card:
    """Answers each command it reads with the pieces `answer(command)` gives."""

    def __init__(
        self,
        answer: Callable[[bytes], list[Piece]],
        greeting: bytes = b"Welcome to Nexo!",
    ) -> None:
        self.answer = answer
        self.greeting = greeting
        client_end, self.card_end = socket.socketpair()
        self.client_end = _Pair(
            client_end.family, client_end.type, fileno=client_end.detach()
        )
        self.commands: list[bytes] = []
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _send(self, pieces: list[Piece]) -> None:
        for delay, data in pieces:
            time.sleep(delay)
            self.card_end.sendall(data)

    def _run(self) -> None:
        self.card_end.sendall(self.greeting)
        buf = b""
        stage = 0  # 0: mode, 1: password, 2: commands
        while True:
            try:
                chunk = self.card_end.recv(4096)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            if stage == 0 and b"\n" in buf:
                _, _, buf = buf.partition(b"\n")
                self.card_end.sendall(b"NO uSSL")
                stage = 1
            elif stage == 1 and len(buf) >= 18:
                buf = buf[18:]
                self.card_end.sendall(b"LOGIN OK")
                stage = 2
            while stage == 2 and b"\x00" in buf:
                frame, _, buf = buf.partition(b"\x00")
                command = frame.removeprefix(b"@00000000:")
                self.commands.append(command)
                self._send(self.answer(command))

    def start(self) -> Card:
        self.thread.start()
        return self

    def stop(self) -> None:
        for sock in (self.card_end, self.client_end):
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()
        self.thread.join(timeout=2)


_cards: list[Card] = []
_clients: list[NexoClient] = []


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    for client in _clients:
        client.disconnect()
    for card in _cards:
        card.stop()
    _clients.clear()
    _cards.clear()


def to_card(card: Card):
    """socket.create_connection, handing out the card's other end."""
    return lambda address, timeout=None: card.client_end


def connect(card: Card, **kwargs) -> NexoClient:
    _cards.append(card.start())
    with patch("socket.create_connection", to_card(card)):
        client = NexoClient("192.0.2.1", "pw", timeout=2, **kwargs)
    _clients.append(client)
    return client


def lan_plus(command: bytes) -> list[Piece]:
    if command == b"get":
        return [(0, EMPTY + b"\x00")]
    if command == b"ping":
        return [(0, EMPTY + b"pong\x00")]
    return [(0, b"CMD OK\x00")]


def old_card(command: bytes) -> list[Piece]:
    if command == b"get":
        return [(0.03, EMPTY)]  # the LAN card starts after 28 ms as a rule
    if command == b"ping":
        return [(0.03, EMPTY + b"pong")]
    return [(0.03, b"CMD OK")]


# Where a test checks that no quiet is waited for, the quiet is made long (1 s): a timing margin of milliseconds
# would fail on a slow CI runner
LONG_QUIET = 1.0


def test_lan_plus_is_terminated_at_once():
    with patch.object(NexoClient, "UNTERMINATED_QUIET", LONG_QUIET):
        client = connect(Card(lan_plus))
        assert client.terminated is True
        started = time.monotonic()
        assert client._command("ping") == "~00000000:pong"
        assert time.monotonic() - started < LONG_QUIET / 2


def test_older_card_is_unterminated():
    client = connect(Card(old_card, greeting=b"Welcome to AISIS server."))
    assert client.terminated is False
    assert client._command("get") == "~00000000:"


def test_whole_replies_need_no_quiet():
    client = connect(Card(old_card))
    with patch.object(NexoClient, "UNTERMINATED_QUIET", LONG_QUIET):
        for command, reply in (("ping", "~00000000:pong"), ("system", "CMD OK")):
            started = time.monotonic()
            assert client._command(command) == reply
            assert time.monotonic() - started < LONG_QUIET / 2


def after_drain(pieces: list[Piece]) -> Callable[[bytes], list[Piece]]:
    """The LAN card: the connection's first `get` empty (the queue drained), the next one `pieces`."""
    gets = {"n": 0}

    def answer(command: bytes) -> list[Piece]:
        if command != b"get":
            return old_card(command)
        gets["n"] += 1
        return pieces if gets["n"] == 2 else old_card(command)

    return answer


def test_get_reply_ends_after_quiet_from_its_last_byte():
    long_reply = EMPTY + b"Nexo 5.35 R2 X2. Czas dzialania: 228 dn."
    client = connect(Card(after_drain([(0.03, long_reply)])))
    assert client._command("get") == long_reply.decode()


def test_first_byte_after_100_ms_is_waited_for():
    slow = EMPTY + b"slow"
    answers = {"first": True}

    def answer(command: bytes) -> list[Piece]:
        if command == b"get" and answers["first"]:
            answers["first"] = False
            return [(0, EMPTY)]
        return [(0.15, slow)] if command == b"get" else old_card(command)

    client = connect(Card(answer))
    assert client.terminated is False
    assert client._command("get") == slow.decode()
    assert client.terminated is False


def test_pieces_closer_than_the_quiet_make_one_reply():
    pieces = [(0.03, EMPTY + b"Nexo 5.35 "), (0.005, b"R2 X2.")]
    client = connect(Card(after_drain(pieces)))
    assert client._command("get") == "~00000000:Nexo 5.35 R2 X2."


def test_a_later_piece_is_dropped_not_taken_for_the_next_reply(caplog):
    """A gap longer than the quiet (never measured: 0 of 600) cuts the reply; its rest is dropped with a warning
    before the next command instead of answering it."""
    state = {"split": False}

    def answer(command: bytes) -> list[Piece]:
        if command == b"get" and state["split"]:
            state["split"] = False
            return [(0.03, EMPTY + b"part one "), (0.08, b"part two")]
        return old_card(command)

    card = Card(answer)
    client = connect(card)
    state["split"] = True
    assert client._command("get") == "~00000000:part one"
    time.sleep(0.15)
    with caplog.at_level(logging.WARNING):
        assert client._command("ping") == "~00000000:pong"
    assert "the reply to 'get' - that reply may have been incomplete" in caplog.text
    # the dropped bytes are counted, not logged: they can hold resource names
    assert "part two" not in caplog.text


def test_terminator_ends_a_reply_on_an_unterminated_connection():
    client = connect(Card(old_card))
    client._buffer.clear()
    with patch.object(NexoClient, "UNTERMINATED_QUIET", LONG_QUIET):
        started = time.monotonic()
        # a \x00 after all: the reply ends there, no quiet
        client._buffer.extend(EMPTY + b"x\x00")
        assert client._read_frame() == "~00000000:x"
        assert time.monotonic() - started < LONG_QUIET / 2


def test_drop_terminator_runs_the_older_path_on_lan_plus():
    client = connect(Card(lan_plus), drop_terminator=True)
    assert client.terminated is False
    assert client._command("ping") == "~00000000:pong"
    assert client._command("get") == "~00000000:"


def test_unknown_greeting_is_refused():
    card = Card(lan_plus, greeting=b"Hello").start()
    _cards.append(card)
    with (
        patch("socket.create_connection", to_card(card)),
        pytest.raises(NexoProtocolError, match="Unexpected greeting"),
    ):
        NexoClient("192.0.2.1", "pw", timeout=2)


def test_each_connection_asks_again():
    client = connect(Card(old_card))
    assert client.terminated is False
    client.disconnect()
    card = Card(lan_plus).start()
    _cards.append(card)
    with patch("socket.create_connection", to_card(card)):
        client.connect()
    assert client.terminated is True


def test_a_socket_numbered_above_1023_is_read():
    """select refuses such a socket; Home Assistant raises its open-file limit to 2048."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    high = 1500
    if hard != resource.RLIM_INFINITY and hard <= high:
        pytest.skip("the open-file limit is too low")
    if soft != resource.RLIM_INFINITY and soft <= high:
        resource.setrlimit(resource.RLIMIT_NOFILE, (high + 1, hard))
    try:
        card = Card(old_card)
        low = card.client_end
        os.dup2(low.fileno(), high)
        card.client_end = _Pair(low.family, low.type, fileno=high)
        low.close()
        client = connect(card)
        assert client.terminated is False
        assert client._command("ping") == "~00000000:pong"
    finally:
        for c in _clients:
            c.disconnect()
        _clients.clear()
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_bytes_after_the_login_do_not_decide_the_kind_of_card():
    """Anything left after LOGIN OK and its \\x00 is not the start of the first reply: a LAN+
    card whose first `get` comes later than the quiet is still told by its \\x00."""

    class Chatty(Card):
        def _run(self) -> None:
            original = self.card_end.sendall

            def sendall(data: bytes) -> None:
                original(b"LOGIN OK\x00\n" if data == b"LOGIN OK" else data)

            self.card_end.sendall = sendall  # type: ignore[method-assign]
            super()._run()

    def slow_lan_plus(command: bytes) -> list[Piece]:
        return [(0.1, piece) for _, piece in lan_plus(command)]

    client = connect(Chatty(slow_lan_plus))
    assert client.terminated is True


def test_endless_stray_data_is_cut_off():
    client = connect(Card(old_card))
    card = _cards[-1]
    with patch.object(NexoClient, "MAX_FRAME_BYTES", 1000):
        card.card_end.sendall(b"x" * 2000)
        time.sleep(0.05)
        with pytest.raises(NexoProtocolError, match="keeps sending"):
            client._command("ping")
