"""The server the machines stay connected to. No Home Assistant imports.

It speaks just enough MQTT 3.1 and 3.1.1 for them and is no broker: nothing is passed on from one client to another, and a
machine is heard only under its own id. They log in with that id and no password.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
from collections.abc import Callable

from .protocol import UUID, command_topic

_LOGGER = logging.getLogger(__name__)

HANDSHAKE = 30  # seconds for TLS, and again for the first message
SILENCE = 900  # seconds without a word, for a machine that doesn't say how often it reports
LARGEST = 64 * 1024
MOST = 16  # connections at a time

CONNECT, CONNACK, PUBLISH, PUBACK, PUBREC, PUBREL, PUBCOMP = 1, 2, 3, 4, 5, 6, 7
SUBSCRIBE, SUBACK, UNSUBSCRIBE, UNSUBACK, PINGREQ, PINGRESP, DISCONNECT = 8, 9, 10, 11, 12, 13, 14


class ProtocolError(Exception):
    """The other side doesn't speak MQTT as we know it."""


class MqttServer:
    """Listens for the machines."""

    def __init__(
        self,
        welcome: Callable[[str], bool],
        changed: Callable[[str, bool], None],
        message: Callable[[str, str, bytes], None],
    ) -> None:
        """`welcome` says whether an id may connect; `changed` hears of connections, `message` gets what they send,
        with the id and the topic."""
        self._welcome, self._changed, self._message = welcome, changed, message
        self._server: asyncio.Server | None = None
        self._machines: dict[str, asyncio.StreamWriter] = {}
        self._writers: set[asyncio.StreamWriter] = set()
        self.port = 0

    async def start(self, context: ssl.SSLContext, port: int) -> None:
        """Raises OSError if the port is taken."""
        self._server = await asyncio.start_server(self._serve, None, port, ssl=context, ssl_handshake_timeout=HANDSHAKE)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """Hang up on everybody."""
        if self._server is not None:
            self._server.close()
        for writer in list(self._writers):
            writer.close()
        self._server = None

    def send(self, did: str, payload: bytes) -> bool:
        """Send something to a machine; False if it isn't connected."""
        writer = self._machines.get(did)
        if writer is None or writer.is_closing():
            return False
        writer.write(_packet(PUBLISH, _string(command_topic(did)) + payload))
        return True

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        did = None
        if len(self._writers) >= MOST:
            writer.close()
            return
        self._writers.add(writer)
        try:
            async with asyncio.timeout(HANDSHAKE):
                _kind, _flags, data = await _read(reader, login=True)
            client, keepalive = _login(data)
            if not UUID.fullmatch(client) or not self._welcome(client):
                _LOGGER.info("Refused a client that isn't one of the machines")
                writer.write(_packet(CONNACK, b"\0\2"))
                await writer.drain()
                return
            if (before := self._machines.pop(client, None)) is not None:
                before.close()  # it lost that connection and is back before we noticed
            did = client
            self._machines[did] = writer
            writer.write(_packet(CONNACK, b"\0\0"))
            self._changed(did, True)
            await self._listen(did, reader, writer, keepalive * 1.5 if keepalive else SILENCE)
        except (TimeoutError, EOFError, OSError, ProtocolError) as err:
            _LOGGER.debug("A connection ended: %s", err or type(err).__name__)
        finally:
            self._writers.discard(writer)
            writer.close()
            if did is not None and self._machines.get(did) is writer:
                del self._machines[did]
                self._changed(did, False)

    async def _listen(
        self, did: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, silence: float
    ) -> None:
        while True:
            async with asyncio.timeout(silence):
                kind, flags, data = await _read(reader)
            if kind == PUBLISH:
                topic, rest = _take_string(data)
                if quality := flags >> 1 & 3:
                    number, rest = _take(rest, 2)
                    writer.write(_packet(PUBACK if quality == 1 else PUBREC, number))
                if did not in topic.lower():
                    _LOGGER.debug("Ignored a message under another id")
                    continue
                try:
                    self._message(did, topic, rest)
                except Exception:  # one odd message must not end the connection
                    _LOGGER.exception("Couldn't handle a message from a machine")
            elif kind == SUBSCRIBE:
                number, rest = _take(data, 2)
                granted = b""
                while rest:
                    _topic, rest = _take_string(rest)
                    _quality, rest = _take(rest, 1)
                    granted += b"\0"
                writer.write(_packet(SUBACK, number + granted))
            elif kind == PINGREQ:
                writer.write(_packet(PINGRESP))
            elif kind == PUBREL:
                writer.write(_packet(PUBCOMP, data[:2]))
            elif kind == UNSUBSCRIBE:
                writer.write(_packet(UNSUBACK, data[:2]))
            elif kind == DISCONNECT:
                return
            elif kind not in (PUBACK, PUBREC, PUBCOMP):
                raise ProtocolError(f"unexpected message {kind}")
            await writer.drain()


async def _read(reader: asyncio.StreamReader, login: bool = False) -> tuple[int, int, bytes]:
    first = (await reader.readexactly(1))[0]
    if login and first >> 4 != CONNECT:
        raise ProtocolError("it didn't log in")
    size = 0
    for shift in (0, 7, 14, 21):
        byte = (await reader.readexactly(1))[0]
        size |= (byte & 0x7F) << shift
        if byte < 0x80:
            break
    else:
        raise ProtocolError("a bad length")
    if size > LARGEST:
        raise ProtocolError("a message that is too long")
    return first >> 4, first & 15, await reader.readexactly(size)


def _login(data: bytes) -> tuple[str, int]:
    """The client id and the keepalive time. What may follow (last will, user name) isn't needed."""
    name, rest = _take_string(data)
    head, rest = _take(rest, 4)
    if (name, head[0]) not in (("MQIsdp", 3), ("MQTT", 4)):
        raise ProtocolError("another version of MQTT")
    return _take_string(rest)[0].rstrip("\0").lower(), int.from_bytes(head[2:])


def _packet(kind: int, data: bytes = b"") -> bytes:
    size, length = len(data), b""
    while True:
        size, low = divmod(size, 128)
        length += bytes([low | 0x80 if size else low])
        if not size:
            return bytes([kind << 4]) + length + data


def _string(text: str) -> bytes:
    return len(text.encode()).to_bytes(2) + text.encode()


def _take(data: bytes, size: int) -> tuple[bytes, bytes]:
    if len(data) < size:
        raise ProtocolError("a message that ends too early")
    return data[:size], data[size:]


def _take_string(data: bytes) -> tuple[str, bytes]:
    size, data = _take(data, 2)
    text, data = _take(data, int.from_bytes(size))
    return text.decode("utf-8", "replace"), data
