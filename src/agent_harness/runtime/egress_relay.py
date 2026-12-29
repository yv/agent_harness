"""Forward loopback connections over a confined container's exec stream.

The host end has exactly one destination, the session broker socket. Frames
carry connection IDs and data only. This file is also run directly in the
container, so it only uses the standard library.
"""

from __future__ import annotations

import socket
import struct
import sys
import threading
from collections.abc import Callable
from typing import BinaryIO

PORT = 61234
_OPEN, _DATA, _CLOSE = range(3)
_HEADER = struct.Struct("!IBI")
_MAX_DATA = 64 * 1024
_MAX_CONNECTIONS = 64


class Relay:
    def __init__(
        self, reader: BinaryIO, writer: BinaryIO, dial: Callable[[], socket.socket] | None = None
    ) -> None:
        self.reader = reader
        self.writer = writer
        self.dial = dial
        self.connections: dict[int, socket.socket] = {}
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.closed = False

    def _send(self, connection: int, kind: int, data: bytes = b"") -> None:
        with self.write_lock:
            self.writer.write(_HEADER.pack(connection, kind, len(data)) + data)
            self.writer.flush()

    def _drop(self, connection: int) -> bool:
        with self.lock:
            stream = self.connections.pop(connection, None)
        if stream is None:
            return False
        try:
            stream.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        stream.close()
        return True

    def _pump(self, connection: int, stream: socket.socket) -> None:
        try:
            while data := stream.recv(_MAX_DATA):
                self._send(connection, _DATA, data)
        except (OSError, ValueError):
            pass
        finally:
            if self._drop(connection):
                try:
                    self._send(connection, _CLOSE)
                except (OSError, ValueError):
                    pass

    def add(self, connection: int, stream: socket.socket, *, announce: bool = False) -> bool:
        with self.lock:
            if self.closed or connection in self.connections:
                stream.close()
                return False
            if len(self.connections) >= _MAX_CONNECTIONS:
                stream.close()
                return False
            self.connections[connection] = stream
        if announce:
            try:
                self._send(connection, _OPEN)
            except (OSError, ValueError):
                self._drop(connection)
                return False
        threading.Thread(target=self._pump, args=(connection, stream), daemon=True).start()
        return True

    def read(self) -> None:
        try:
            while header := self.reader.read(_HEADER.size):
                if len(header) != _HEADER.size:
                    break
                connection, kind, size = _HEADER.unpack(header)
                if (
                    kind not in (_OPEN, _DATA, _CLOSE)
                    or size > _MAX_DATA
                    or (kind != _DATA and size)
                ):
                    break
                if kind == _OPEN:
                    if self.dial is None:
                        break
                    try:
                        added = self.add(connection, self.dial())
                    except OSError:
                        added = False
                    if not added:
                        self._send(connection, _CLOSE)
                elif kind == _CLOSE:
                    self._drop(connection)
                else:
                    data = self.reader.read(size)
                    if len(data) != size:
                        break
                    with self.lock:
                        stream = self.connections.get(connection)
                    if stream is not None:
                        try:
                            stream.sendall(data)
                        except OSError:
                            if self._drop(connection):
                                self._send(connection, _CLOSE)
        except (OSError, ValueError):
            pass
        finally:
            self.close()

    def close(self) -> None:
        with self.lock:
            self.closed = True
            connections = tuple(self.connections)
        for connection in connections:
            self._drop(connection)


def main() -> None:
    relay = Relay(sys.stdin.buffer, sys.stdout.buffer)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", PORT))
        listener.listen(_MAX_CONNECTIONS)
        listener.settimeout(0.25)
        threading.Thread(target=relay.read, daemon=True).start()
        connection = 0
        while not relay.closed:
            try:
                stream, _ = listener.accept()
            except TimeoutError:
                continue
            connection = (connection + 1) % (1 << 32)
            relay.add(connection, stream, announce=True)


if __name__ == "__main__":
    main()
