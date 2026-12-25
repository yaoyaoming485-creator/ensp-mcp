"""The host's side of the guest's channels, behind an interface.

Everything above this line - the console state machine, the channel
lifecycle - talks to these interfaces, so the whole protocol can be driven
by an in-memory stream in a test, with no hardware at all.

The default implementation is the one this project has always used: a TCP
socket to the guest's console port.  The Windows named pipe, the VirtualBox
machine and the guest agent itself stay where they were - this module is
the seam, not a replacement.

The stream surface is the one a socket already has, so a real socket
satisfies :class:`ConsoleStream` without a wrapper, and so does an
in-memory double.
"""
from __future__ import annotations

import socket
from typing import Protocol, runtime_checkable

#: the guest's plain-text VRP console
VRP_CONSOLE_PORT = 40000


def split_endpoint(text: str, default_port: int) -> tuple[str, int]:
    """Split ``"host"`` or ``"host:port"`` into ``(host, port)``.

    The host side of a guest service is not always the guest's own address:
    behind VirtualBox's NAT the host reaches the guest through a forwarded
    port on the loopback, so the endpoint is ``"127.0.0.1:40001"`` while the
    guest still listens on 40000.
    """
    text = text.strip()
    if ":" in text:
        host, _, port = text.rpartition(":")
        try:
            return host, int(port)
        except ValueError as exc:
            raise ValueError(f"bad endpoint {text!r}: {exc}") from exc
    return text, default_port


@runtime_checkable
class ConsoleStream(Protocol):
    """A byte stream to the guest's VRP console (channel 4).

    ``recv`` returns ``b""`` when the peer closed the connection and raises
    ``socket.timeout`` when nothing arrived in time - the same contract a
    socket has.
    """

    def sendall(self, data: bytes) -> None:
        ...

    def recv(self, size: int) -> bytes:
        ...

    def settimeout(self, timeout: float | None) -> None:
        ...

    def close(self) -> None:
        ...


@runtime_checkable
class ConsoleTransport(Protocol):
    """Opens a console session on a guest."""

    def open(self, endpoint: str, timeout: float = 5.0) -> ConsoleStream:
        """Open a session, or raise ``OSError``."""
        ...


class SocketConsoleTransport:
    """The default adapter: a TCP stream to the guest's console port.

    The connect is the one the VRP console has always used: a plain TCP
    connect to the guest's port 40000.  The service accepts one client at a
    time, so a session that is already taken shows up here as a connect
    that succeeds and then says nothing - the state machine is what turns
    that silence into a named failure.
    """

    def open(self, endpoint: str, timeout: float = 5.0) -> ConsoleStream:
        host, port = split_endpoint(endpoint, VRP_CONSOLE_PORT)
        sock = socket.socket()
        sock.settimeout(timeout)
        try:
            sock.connect((host, port))
        except OSError:
            sock.close()
            raise
        return sock
