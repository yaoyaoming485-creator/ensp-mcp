"""The guest's four channels: what they are, in what order they come up, and
in what order they are let go again.

The guest speaks four channels to the host:

    1  serial   the COM2 named pipe: a 4-byte challenge and the 28+27 byte
                reply.  The guest only starts listening on its control port
                after this handshake.
    2  control  the guest's TCP 56789.  The guest accepts exactly one
                connection and then blocks on it for the rest of its life;
                **the guest powers itself off when that connection drops**.
    3  media    the media server the guest dials back on.
    4  console  the guest's TCP 40000: the plain-text VRP CLI.

The order they are opened in is not a preference, it is what the guest
expects:

* the **media server** has to be listening before the guest dials back,
  and the guest dials back as soon as it has the handshake;
* the **handshake** has to be done before the guest listens on 56789 - the
  control connect that follows would otherwise find nothing there;
* the **console** only answers once VRP is up, which is the last thing the
  control channel arranges.

They are released in the reverse order.  The console goes first, then the
control connection - and closing the control connection is exactly what makes
the guest power itself off, which is the point of an orderly shutdown - and
the host-side handles of the serial pipe and the media server go last.

A :class:`ChannelSet` belongs to exactly one guest.  Releasing one guest's
channels never touches another's, so a device that fails to come up does not
take the running devices with it.
"""
from __future__ import annotations

from enum import StrEnum


class ChannelName(StrEnum):
    """The four channels the guest speaks."""

    #: channel 1: the COM2 named pipe and the handshake on it
    SERIAL = "serial"
    #: channel 2: the guest's TCP 56789
    CONTROL = "control"
    #: channel 3: the media server the guest dials back on
    MEDIA = "media"
    #: channel 4: the guest's TCP 40000, the plain-text VRP console
    CONSOLE = "console"


#: The order the channels come up in.  See the module docstring for why.
START_ORDER: tuple[ChannelName, ...] = (
    ChannelName.MEDIA,
    ChannelName.SERIAL,
    ChannelName.CONTROL,
    ChannelName.CONSOLE,
)

#: The order they are let go again: the reverse of the one they came up in.
RELEASE_ORDER: tuple[ChannelName, ...] = tuple(reversed(START_ORDER))


class Channel:
    """One of the guest's four channels.

    This is the injectable protocol interface of the transport layer: a
    channel owns whatever it holds - a socket, a named pipe handle, a
    listening port - and knows how to give it back.  The Windows and
    VirtualBox implementations that this project has always used are the
    default adapters; a test registers its own instead.

    ``close`` has to be safe to call twice: a channel that is already gone
    is not an error.
    """

    def __init__(self, name: ChannelName):
        self.name = name

    def open(self) -> None:
        """Take the channel up.  Nothing to do by default."""

    def close(self) -> None:
        """Release whatever the channel holds.  Nothing to do by default."""

    def __repr__(self) -> str:  # pragma: no cover - only for the logs
        return f"<{type(self).__name__} {self.name}>"


class ChannelSet:
    """The channels of one guest, opened in order and released in reverse.

    The set is per device: a failure while one guest is coming up releases
    that guest's channels and nobody else's, so the devices that are already
    running keep running.
    """

    def __init__(self, label: str = ""):
        #: how the guest is named in the logs
        self.label = label
        self._channels: dict[ChannelName, Channel] = {}
        self._open: list[ChannelName] = []
        self._errors: list[Exception] = []

    # ------------------------------------------------------------------ --
    def add(self, channel: Channel) -> Channel:
        """Register a channel.  The order it is added in does not matter."""
        self._channels[channel.name] = channel
        return channel

    def handle(self, name: ChannelName) -> Channel | None:
        """The channel registered under ``name``, if there is one."""
        return self._channels.get(name)

    def mark_open(self, name: ChannelName) -> None:
        """Record that a channel is up.

        The channels that are taken up by a worker thread - the serial pipe
        when VirtualBox connects, the control socket when the guest starts
        listening - are opened by that thread, not by :meth:`open`.  They
        say so here, so the release order still applies to them.
        """
        if name not in self._open:
            self._open.append(name)

    def opened(self) -> tuple[ChannelName, ...]:
        """The channels that are up, in the order they came up."""
        return tuple(self._open)

    @property
    def errors(self) -> list[Exception]:
        """What went wrong in this round, if anything did.

        The errors belong to a *round*: the one that starts with
        :meth:`open` and ends with :meth:`close`.  A caller that asks "did
        this start go cleanly?" is answered by the round it is in, not by
        the failures of the attempt before it - that is what
        :meth:`clear_errors` is for.
        """
        return list(self._errors)

    def clear_errors(self) -> None:
        """Forget what went wrong before.

        A new round starts with a clean list.  The release path does *not*
        clear it: the reason a channel failed to come up is still the
        reason the teardown is reporting on.
        """
        self._errors = []

    # ------------------------------------------------------------------ --
    def open(self) -> None:
        """Take the channels up, in :data:`START_ORDER`.

        A channel that fails does not stop the others: the ones that are up
        stay up, and the caller decides what to do about the one that is
        not.  What went wrong is collected in :attr:`errors`, the same way
        the release path does it.

        This starts a new round, so the errors of the previous one are
        forgotten.
        """
        self.clear_errors()
        for name in START_ORDER:
            channel = self._channels.get(name)
            if channel is None:
                continue
            try:
                channel.open()
            except Exception as exc:  # noqa: BLE001
                self._errors.append(exc)
                continue
            self.mark_open(name)

    def close_channel(self, name: ChannelName) -> None:
        """Release the handle of one channel and mark it as down.

        The channel stays registered: the next attempt takes it up again.
        A channel that holds nothing is not an error.
        """
        channel = self._channels.get(name)
        if name in self._open:
            self._open.remove(name)
        if channel is not None:
            channel.close()

    def close(self) -> None:
        """Release the channels in :data:`RELEASE_ORDER`, each one on its own.

        One channel that refuses to be released does not stop the others: a
        teardown that gives up halfway leaves the guest holding a handle it
        will never get back.  What went wrong is collected in
        :attr:`errors` instead of raised - a teardown must not mask the
        failure that caused it.

        The errors of the round are **kept**, not cleared: the reason a
        channel failed to come up is still the reason this teardown is
        reporting on.  A new round clears them.
        """
        for name in RELEASE_ORDER:
            try:
                self.close_channel(name)
            except Exception as exc:  # noqa: BLE001
                self._errors.append(exc)

    def __repr__(self) -> str:  # pragma: no cover - only for the logs
        return f"<ChannelSet {self.label or '-'} open={list(self.opened())}>"
