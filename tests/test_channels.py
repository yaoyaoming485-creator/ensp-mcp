"""The guest's four channels: the order they come up in, the order they are
let go again, and the fact that one guest's channels are never another's.

The order is a contract with the guest, not a style:

* the **media server** has to be listening before the guest dials back, and
  the guest dials back as soon as it has the handshake;
* the **handshake** has to be done before the guest listens on its control
  port;
* the **console** only answers once VRP is up.

They are released in the reverse order.  The console goes first and the
control connection next - dropping that connection is what makes the guest
power itself off, so it belongs to an orderly shutdown - and only then do the
host-side handles of the serial pipe and of the media server go back.

The teardown never gives up halfway: a channel that refuses to be released
does not stop the others, and what went wrong is collected instead of raised,
because a teardown must not mask the failure that caused it.

A channel set belongs to exactly one guest, so a device that fails to come up
never takes the running devices with it.
"""
from __future__ import annotations

import pytest

from ensp_mcp.channels import (RELEASE_ORDER, START_ORDER, Channel, ChannelName,
                               ChannelSet)
from ensp_mcp.host import HostDevice, HostOptions

#: the four channels of a guest, in the order they come up
THE_FOUR = (ChannelName.MEDIA, ChannelName.SERIAL, ChannelName.CONTROL,
            ChannelName.CONSOLE)


# ------------------------------------------------------------------ helpers --

class FakeChannel(Channel):
    """A channel that only records what was done to it.

    ``events`` is what this channel itself saw; ``log`` is the list the whole
    set is watched through, so the order of two different channels can be
    told apart.
    """

    def __init__(self, name: ChannelName,
                 log: list[tuple[str, str]] | None = None):
        super().__init__(name)
        self.events: list[str] = []
        self.log: list[tuple[str, str]] = [] if log is None else log

    def open(self) -> None:
        self.events.append("open")
        self.log.append((self.name.value, "open"))

    def close(self) -> None:
        self.events.append("close")
        self.log.append((self.name.value, "close"))


class StubbornChannel(FakeChannel):
    """A channel that refuses to be released."""

    def close(self) -> None:
        self.events.append("close")
        self.log.append((self.name.value, "close"))
        raise RuntimeError(f"the {self.name.value} channel will not let go")


class StubbornOpen(FakeChannel):
    """A channel that refuses to come up."""

    def open(self) -> None:
        self.events.append("open")
        self.log.append((self.name.value, "open"))
        raise RuntimeError(f"the {self.name.value} channel will not come up")


class RecordingHandle:
    """Something that looks like a socket to a channel: it has a ``close()``."""

    def __init__(self, label: str):
        self.label = label
        self.closed = False

    def close(self) -> None:
        self.closed = True


def make_set(log: list[tuple[str, str]] | None = None) -> ChannelSet:
    """A channel set with all four channels registered."""
    channels = ChannelSet("test")
    for name in THE_FOUR:
        channels.add(FakeChannel(name, log))
    return channels


def closed_names(log: list[tuple[str, str]]) -> list[str]:
    """The channels that were released, in the order they were released."""
    return [name for name, kind in log if kind == "close"]


# --------------------------------------------------------------- the order --

def test_the_documented_order():
    assert START_ORDER == (ChannelName.MEDIA, ChannelName.SERIAL,
                            ChannelName.CONTROL, ChannelName.CONSOLE), (
        "the start order must be media, serial, control, console")
    assert RELEASE_ORDER == tuple(reversed(START_ORDER)), (
        "the release order must be the reverse of the start order")
    assert RELEASE_ORDER == (ChannelName.CONSOLE, ChannelName.CONTROL,
                             ChannelName.SERIAL, ChannelName.MEDIA), (
        "the release order must be console, control, serial, media")


def test_the_channels_are_opened_in_the_start_order():
    log: list[tuple[str, str]] = []
    channels = make_set(log)

    channels.open()

    assert [name for name, kind in log if kind == "open"] == \
        [name.value for name in START_ORDER], (
        "the channels must be taken up in the start order: the media server "
        "first, because the guest dials back to it as soon as it has the "
        "handshake")
    assert channels.opened() == START_ORDER, (
        "the channels that are up must be reported in the start order")


def test_the_channels_are_released_in_the_reverse_order():
    log: list[tuple[str, str]] = []
    channels = make_set(log)
    channels.open()
    log.clear()

    channels.close()

    assert closed_names(log) == [name.value for name in RELEASE_ORDER], (
        "the release order must be the reverse of the start order")
    assert channels.opened() == (), (
        "no channel may be reported as up after the set was released")


# ------------------------------------------------------------- per device --

def test_one_device_does_not_touch_another_one():
    first_log: list[tuple[str, str]] = []
    second_log: list[tuple[str, str]] = []
    first = make_set(first_log)
    second = make_set(second_log)
    first.open()
    second.open()

    first.close()

    assert closed_names(first_log) == [name.value for name in RELEASE_ORDER], (
        "the released device's channels must be released in the release order")
    assert closed_names(second_log) == [], (
        "closing one device's channels must not close another device's")
    for name in THE_FOUR:
        channel = second.handle(name)
        assert channel is not None, (
            f"the second device must still have its {name.value} channel")
        assert "close" not in channel.events, (
            f"the second device's {name.value} channel must not be touched")
    assert second.opened() == THE_FOUR, (
        "the second device's channels must still be up")


def test_a_channel_that_refuses_to_close_does_not_stop_the_teardown():
    log: list[tuple[str, str]] = []
    channels = ChannelSet("test")
    channels.add(StubbornChannel(ChannelName.CONTROL, log))
    for name in (ChannelName.MEDIA, ChannelName.SERIAL, ChannelName.CONSOLE):
        channels.add(FakeChannel(name, log))

    try:
        channels.close()
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"the teardown must not raise, but it raised {exc!r}")

    assert closed_names(log) == [name.value for name in RELEASE_ORDER], (
        "every channel must be released even when one of them refuses to be")
    assert len(channels.errors) == 1, (
        "the channel that refused to be released must be reported in .errors")
    assert isinstance(channels.errors[0], RuntimeError), (
        "the error that was collected must be the one that happened")
    assert str(channels.errors[0]) == "the control channel will not let go", (
        "the collected error must say what went wrong")


def test_a_released_channel_stays_registered():
    log: list[tuple[str, str]] = []
    channels = make_set(log)
    channels.open()

    channels.close_channel(ChannelName.SERIAL)

    serial = channels.handle(ChannelName.SERIAL)
    assert serial is not None, (
        "a released channel must stay registered - the next attempt takes it "
        "up again")
    assert serial.events == ["open", "close"], (
        "releasing one channel must release that channel and nothing else")
    assert ChannelName.SERIAL not in channels.opened(), (
        "a released channel must be marked down")
    assert closed_names(log) == [ChannelName.SERIAL.value], (
        "releasing one channel must release that channel and nothing else")

    channels.open()
    assert serial.events == ["open", "close", "open"], (
        "the next attempt must take the released channel up again")


def test_the_errors_belong_to_the_round_that_produced_them():
    """A new round starts clean, and the teardown keeps the round's failures.

    The errors are the answer to "did this start go cleanly?".  If the
    teardown wiped the list, a channel that failed to come up would look
    like it had never been tried - and if a new round inherited the old
    list, a failure of the attempt before would be reported against this
    one.
    """
    channels = ChannelSet("test")
    channels.add(StubbornOpen(ChannelName.MEDIA))
    channels.add(StubbornChannel(ChannelName.CONTROL))

    channels.open()
    assert len(channels.errors) == 1, (
        "a channel that refused to come up must be reported")
    assert "will not come up" in str(channels.errors[0]), (
        "the collected error must say what went wrong")

    channels.close()
    assert len(channels.errors) == 2, (
        "the teardown must not forget why a channel failed to come up - it "
        "adds its own failure to it")

    channels.open()
    assert len(channels.errors) == 1, (
        "a new round must start clean - only the failures of this round may "
        "be reported, not the ones of the round before it")
    assert "will not come up" in str(channels.errors[0]), (
        "the error of the new round must be the one that happened now")
    assert "will not let go" not in str(channels.errors[0]), (
        "the failure of the previous round must not be reported against this "
        "one")


def test_clear_errors_forgets_the_round_that_is_over():
    channels = ChannelSet("test")
    channels.add(StubbornChannel(ChannelName.CONTROL))
    channels.close()
    assert len(channels.errors) == 1, (
        "a channel that refused to be released must be reported")

    channels.clear_errors()
    assert channels.errors == [], (
        "clearing the errors must forget the round that is over")


def test_mark_open_records_the_order_the_channels_came_up():
    channels = ChannelSet("test")
    for name in THE_FOUR:
        channels.add(FakeChannel(name))

    channels.mark_open(ChannelName.CONTROL)
    channels.mark_open(ChannelName.MEDIA)
    channels.mark_open(ChannelName.SERIAL)

    assert channels.opened() == (ChannelName.CONTROL, ChannelName.MEDIA,
                                 ChannelName.SERIAL), (
        "opened() must report the channels in the order they came up, not in "
        "the start order")

    channels.mark_open(ChannelName.CONTROL)
    assert channels.opened() == (ChannelName.CONTROL, ChannelName.MEDIA,
                                 ChannelName.SERIAL), (
        "a channel that is already up must not be listed twice")


# --------------------------------------------------------- the control one --

def test_the_control_connection_goes_before_the_host_side_handles():
    assert RELEASE_ORDER[0] == ChannelName.CONSOLE, (
        "the console goes first")
    assert RELEASE_ORDER.index(ChannelName.CONTROL) < \
        RELEASE_ORDER.index(ChannelName.SERIAL), (
        "the control connection must be released before the serial pipe")
    assert RELEASE_ORDER.index(ChannelName.CONTROL) < \
        RELEASE_ORDER.index(ChannelName.MEDIA), (
        "the control connection must be released before the media server")

    log: list[tuple[str, str]] = []
    channels = make_set(log)

    channels.close()

    assert closed_names(log) == [ChannelName.CONSOLE.value,
                                  ChannelName.CONTROL.value,
                                  ChannelName.SERIAL.value,
                                  ChannelName.MEDIA.value], (
        "the console goes first, then the control connection - dropping it "
        "is what makes the guest power itself off, so it belongs to an "
        "orderly shutdown - and the host-side handles of the pipe and of the "
        "media server go last")


# ------------------------------------------------------------- the driver --

def test_every_device_has_its_own_channels():
    first = HostDevice(
        opts=HostOptions(guest_ip="192.168.56.101",
                         pipe_path=r"\\.\pipe\x", media_port=20002),
        log_prefix="R1: ")
    second = HostDevice(
        opts=HostOptions(guest_ip="192.168.56.102",
                         pipe_path=r"\\.\pipe\y", media_port=20003),
        log_prefix="R2: ")

    assert first.channels is not second.channels, (
        "every device must have its own channel set")

    first_control = first.channels.handle(ChannelName.CONTROL)
    second_control = second.channels.handle(ChannelName.CONTROL)
    assert first_control is not None and second_control is not None, (
        "every device must have a control channel")
    assert first_control is not second_control, (
        "every device must have its own channels")

    first_handle = RecordingHandle("R1")
    second_handle = RecordingHandle("R2")
    first_control.handle = first_handle
    second_control.handle = second_handle

    first.reset()

    assert first_handle.closed, (
        "reset() must give back the handles this device took")
    assert not second_handle.closed, (
        "reset() must not touch another device's handles")
    assert second_control.handle is second_handle, (
        "the other device keeps the handle it took")
    assert first.channels.errors == [], (
        "the teardown of one device must not have failed")
