"""The VRP console as a state machine: the regression tests.

The console is the only way to read device state, and it is the part of the
protocol that fails in the nastiest ways: a device that has just booted eats
the first line it receives, a console that goes quiet never says why, and a
long output stops at ``-- More --`` waiting for a key that nobody presses.

These tests pin the behaviour the refactor promises:

* the "press any key" race never runs a command twice, and never hands the
  boot banner back as if it were the command's output;
* a missing echo, a console that went quiet and a console that hung up are
  three *different* failures, and each one carries its own error code;
* paged output is answered and is not truncated, even when the pager marker
  is split across two reads;
* a failure is a failure: there is no screenshot fallback anywhere;
* the transport is injectable, so the whole protocol can be driven in memory.

Everything runs against an in-memory double - no guest, no VirtualBox, no
socket, and no real sleeping: the timeouts are fractions of a second.
"""
from __future__ import annotations

import inspect
import socket

import pytest

from ensp_mcp import agentd, console_state, topo
from ensp_mcp.console_state import (ConsoleMachine, ConsoleState, MORE_MARK,
                                     VrpConsoleError)
from ensp_mcp.errors import ProtocolErrorCode

#: the prompt a VRP device shows in the user view
PROMPT = "<R1>"
#: the banner a device that has just booted shows
BANNER = "Press any key to get started"
#: what a command prints
OUTPUT = ("Huawei Versatile Routing Platform Software\r\n"
          "VRP (R) Software, Version 8.21 (R1) (C) HUAWEI TECHNOLOGIES\r\n")


# --------------------------------------------------------------- the device --

class FakeVrpDevice:
    """An in-memory VRP console.

    It speaks the same contract as a socket, and the contract matters:

    * ``recv`` *blocks* and raises ``socket.timeout`` when nothing arrived -
      a quiet console is not a closed console;
    * ``recv`` returns ``b""`` when the peer closed the connection.

    The knobs model the faults the state machine has to survive:

    ``banner``
        the device shows ``Press any key to get started`` and eats the next
        line it receives - the boot banner of a freshly started device;
    ``eat_first_command``
        the wake-up key was lost, so the device is still on its boot banner
        when the first *command* arrives, and the banner eats that command;
    ``echo=False``
        the console takes the input and never runs it;
    ``page``
        the output is paged with ``-- More --``, and the marker is split
        across two reads on purpose;
    ``close``
        the peer closed the connection;
    ``quiet``
        the device never answers at all.
    """

    def __init__(self, *, banner: bool = False,
                 eat_first_command: bool = False, echo: bool = True,
                 page: bool = False, close: bool = False,
                 quiet: bool = False) -> None:
        self.banner = banner
        self.eat_first_command = eat_first_command
        self.echo = echo
        self.page = page
        self.close = close
        self.quiet = quiet

        #: the commands the device really ran
        self.executed: list[str] = []
        #: every line the device received
        self.received: list[str] = []
        #: the lines the device swallowed instead of running
        self.eaten: list[str] = []
        #: every byte string the host wrote to the device
        self.sent: list[bytes] = []
        #: every chunk the device handed out
        self.chunks: list[str] = []
        #: how often the pager was answered
        self.pager_keys = 0

        self._pending: list[str] = []
        self._at_banner = banner
        self._ate_command = False
        self._pages_left = 0
        self._closed = False

        if banner:
            self._pending.append(BANNER + "\r\n")
        elif not close and not quiet and not eat_first_command:
            self._pending.append(PROMPT + "\r\n")

    # ---- the socket surface --------------------------------------------

    def settimeout(self, timeout: float | None) -> None:
        self.timeout = timeout

    def close(self) -> None:
        self._closed = True

    def sendall(self, data: bytes) -> None:
        if self._closed:
            raise OSError("the console closed the connection")
        self.sent.append(data)
        if data == b" ":
            self._pager_key()
            return
        lines = data.decode("utf-8", "replace").split("\r\n")
        if lines and lines[-1] == "":
            lines.pop()  # the terminator, not another line
        for line in lines:
            if line.strip():
                self._command(line.strip())
            else:
                self._blank_line()

    def recv(self, size: int) -> bytes:
        if self.close and not self._closed:
            # the peer closed the connection
            self._closed = True
            return b""
        if not self._pending:
            # a real socket blocks and then times out when nothing arrives;
            # it only returns b"" when the peer closed the connection
            raise socket.timeout("nothing to read")
        chunk = self._pending.pop(0)
        self.chunks.append(chunk)
        return chunk.encode("utf-8")[:size]

    # ---- what the device does with what it receives ---------------------

    def _blank_line(self) -> None:
        """A bare newline: a key press, or a knock on an idle console."""
        self.received.append("")
        if self._at_banner:
            # any key dismisses the banner - and the key is consumed
            self.eaten.append("")
            self._at_banner = False
            self._pending.append(PROMPT + "\r\n")

    def _command(self, line: str) -> None:
        """A real command line."""
        self.received.append(line)
        if self.quiet or self.close:
            return
        if self.eat_first_command and not self._ate_command:
            # the wake-up key was lost: the device is still sitting on its
            # boot banner, so this command is the key press it was waiting
            # for.  The banner shows itself, so the machine can see it.
            self._ate_command = True
            self.eaten.append(line)
            self._at_banner = True
            self._pending.append(BANNER + "\r\n")
            return
        if self._at_banner:
            # the banner eats the line and hands the prompt back
            self.eaten.append(line)
            self._at_banner = False
            self._pending.append(PROMPT + "\r\n")
            return
        if not self.echo:
            # the console takes the input and never runs it
            self._pending.append(PROMPT + "\r\n")
            return
        self.executed.append(line)
        self._pending.append(line + "\r\n")
        if self.page:
            # the pager marker is split across two reads, on purpose
            self._pending.append("line one\r\nline two\r\n-- Mo")
            self._pending.append("re --\r\n")
            self._pages_left = 1
            return
        self._pending.append(OUTPUT)
        self._pending.append(PROMPT + "\r\n")

    def _pager_key(self) -> None:
        """The space that answers ``-- More --``."""
        self.pager_keys += 1
        if self._pages_left:
            self._pages_left -= 1
            self._pending.append("line three\r\nline four\r\n")
            self._pending.append(PROMPT + "\r\n")


class FakeTransport:
    """A console transport that hands out an in-memory stream."""

    def __init__(self, stream: FakeVrpDevice) -> None:
        self.stream = stream
        #: every (endpoint, timeout) the console asked for
        self.calls: list[tuple[str, float]] = []

    def open(self, endpoint: str, timeout: float = 5.0) -> FakeVrpDevice:
        self.calls.append((endpoint, timeout))
        return self.stream


# --------------------------------------------------------------- the helpers --

def make_machine(device: FakeVrpDevice, **kwargs) -> ConsoleMachine:
    """A console machine over an in-memory device, with tiny timeouts."""
    kwargs.setdefault("label", "R1")
    kwargs.setdefault("min_prompt_wait", 0.05)
    kwargs.setdefault("wake_timeout", 0.2)
    return ConsoleMachine(device, **kwargs)


class RecordingMachine(ConsoleMachine):
    """A console machine that remembers every state it went through."""

    def __init__(self, stream, **kwargs) -> None:
        super().__init__(stream, **kwargs)
        #: every state the machine was in when it was observed
        self.states: list[ConsoleState] = []

    def send(self, text: str) -> None:
        self.states.append(self.state)
        super().send(text)

    def drain(self, seconds: float) -> str:
        self.states.append(self.state)
        return super().drain(seconds)

    def drain_until_prompt(self, seconds: float) -> tuple[str, bool]:
        self.states.append(self.state)
        out, got_prompt = super().drain_until_prompt(seconds)
        self.states.append(self.state)
        return out, got_prompt


def console_failure(**kwargs) -> tuple[FakeVrpDevice, VrpConsoleError]:
    """Run a command against a device that misbehaves, and catch the error."""
    device = FakeVrpDevice(**kwargs)
    machine = make_machine(device)
    with pytest.raises(VrpConsoleError) as caught:
        machine.execute("display version", wait=0.05)
    return device, caught.value


# --------------------------------------------------------- the press any key --

def test_the_banner_eats_the_first_line_and_the_command_runs_once():
    # the boot banner of a freshly started device swallows the first line
    device = FakeVrpDevice(banner=True)
    machine = make_machine(device)

    out = machine.execute("display version", wait=0.05)

    assert device.eaten == [""], (
        "the boot banner must eat the first line the device receives")
    assert device.executed == ["display version"], (
        "the command must run exactly once")
    assert "Huawei Versatile Routing Platform Software" in out, (
        "the real output of the command must come back")
    assert BANNER not in out, (
        "the boot banner must not be handed back as the command's output")


def test_a_lost_wake_up_key_does_not_eat_the_command():
    # the wake-up key was lost, so the *command* is the line the banner eats
    device = FakeVrpDevice(eat_first_command=True)
    machine = make_machine(device)

    out = machine.execute("display version", wait=0.05)

    assert device.eaten[:1] == ["display version"], (
        "the boot banner must eat the first command")
    assert device.executed == ["display version"], (
        "the command must run exactly once")
    assert "Huawei Versatile Routing Platform Software" in out, (
        "the real output of the command must come back")
    assert BANNER not in out, (
        "the boot banner must not be handed back as the command's output")


# ------------------------------------------------------------- the failures --

def test_a_console_that_never_echoes_is_an_echo_failure():
    device, exc = console_failure(echo=False)

    assert exc.code is ProtocolErrorCode.CONSOLE_ECHO_MISSING, (
        "a console that answers but never echoes the command must be "
        "console_echo_missing")
    assert device.executed == [], (
        "the command must not be reported as executed")
    assert "display version" in str(exc), (
        "the error must name the command that did not run")


def test_a_console_that_goes_quiet_is_a_timeout():
    _device, exc = console_failure(quiet=True)

    assert exc.code is ProtocolErrorCode.CONSOLE_TIMEOUT, (
        "a console that never comes back to a prompt must be "
        "console_timeout")


def test_a_console_that_hangs_up_is_unreachable():
    _device, exc = console_failure(close=True)

    assert exc.code is ProtocolErrorCode.CONSOLE_UNREACHABLE, (
        "a console that closed the connection must be console_unreachable")


def test_every_console_failure_carries_a_protocol_code():
    for kwargs in ({"echo": False}, {"quiet": True}, {"close": True}):
        device = FakeVrpDevice(**kwargs)
        machine = make_machine(device)
        with pytest.raises(VrpConsoleError) as caught:
            machine.execute("display version", wait=0.05, attempts=1)
        exc = caught.value
        assert exc.code is not None, (
            f"every console failure must carry a protocol code, {kwargs} "
            "raised one without")
        assert isinstance(exc.code, ProtocolErrorCode), (
            f"the protocol code of {kwargs} must be a ProtocolErrorCode")


# ---------------------------------------------------------------- the pager --

def test_a_pager_marker_split_across_two_reads_is_still_answered():
    device = FakeVrpDevice(page=True)
    machine = make_machine(device)

    out = machine.execute("display version", wait=0.05)

    assert not any(MORE_MARK in chunk for chunk in device.chunks), (
        "the pager marker must not arrive in one piece")
    assert any(chunk.endswith("-- Mo") for chunk in device.chunks), (
        "the first half of the pager marker must have been read")
    assert any(chunk.startswith("re --") for chunk in device.chunks), (
        "the second half of the pager marker must have been read")
    assert device.pager_keys == 1, (
        "the pager must be answered exactly once - the marker is looked for "
        "in the accumulated output, not in the chunk that just arrived")
    assert b" " in device.sent, (
        "the pager must be answered with a space")
    assert "line one" in out and "line four" in out, (
        "the paged output must not be truncated")


def test_a_pager_marker_split_across_two_drains_is_still_answered():
    """The marker may be split anywhere, not only inside one read.

    A drain is one window onto the console; the marker can straddle two of
    them, and the search for it has to span both - otherwise the pager is
    never answered and the device waits for a key that never comes.
    """

    class SplitPager:
        """A console that sends the marker in two pieces, with a gap."""

        def __init__(self):
            self.calls = 0
            self.spaces = 0

        def sendall(self, data):
            if data == b" ":
                self.spaces += 1

        def recv(self, _n):
            self.calls += 1
            if self.calls == 1:
                return b"-- Mo"
            if self.calls == 2:
                # the device goes quiet for longer than one drain
                raise socket.timeout("nothing to read")
            return b"re --\r\n<R1>\r\n"

        def settimeout(self, _t):
            pass

        def close(self):
            pass

    stream = SplitPager()
    machine = ConsoleMachine(stream, label="x", min_prompt_wait=0.05,
                             wake_timeout=0.3)

    first = machine.drain(0.05)
    assert first == "-- Mo", (
        "the first drain must only see the first half of the pager marker")
    assert stream.spaces == 0, (
        "a marker that is not complete yet must not be answered")

    second = machine.drain(0.05)
    assert second.startswith("re --"), (
        "the second drain must see the rest of the pager marker")
    assert stream.spaces == 1, (
        "a pager marker split across two drains must still be answered - the "
        "search has to span the drains, not the chunk that just arrived")


# ------------------------------------------------------------- the topology --

def test_a_link_beyond_the_interface_count_is_refused():
    # an AR2220 has five interfaces, so index 99 is out of range
    spec = {"devices": [{"name": "R1", "model": "AR2220"},
                        {"name": "R2", "model": "AR2220"}],
            "links": [{"a": "R1", "b": "R2", "a_port": 99, "b_port": 0}]}

    with pytest.raises(topo.TopoError) as caught:
        topo.build(spec)

    assert caught.value.code is ProtocolErrorCode.TOPO_INDEX_OUT_OF_RANGE, (
        "a link beyond the model's interface count must be "
        "topo_index_out_of_range")


# ------------------------------------------------------- no screenshot, ever --

def test_the_console_state_never_falls_back_to_a_screenshot():
    source = inspect.getsource(console_state)

    assert "take_screenshot" not in source, (
        "the console state machine must not call the screen code")
    assert "console.capture" not in source, (
        "the console state machine must not call the screen code")
    assert "import capture" not in source, (
        "the console state machine must not import the screen code")
    assert "import vbox" not in source, (
        "the console state machine must not import the screen code")
    assert not hasattr(console_state, "capture"), (
        "the console state machine must not hold the screen code")


# ------------------------------------------------------------- the transport --

def test_the_transport_is_injectable():
    device = FakeVrpDevice()
    transport = FakeTransport(device)
    con = agentd.VrpConsole("192.168.56.101", transport=transport)

    con.connect()

    assert transport.calls == [("192.168.56.101:40000", 5.0)], (
        "the console must open its session through the injected transport")
    assert con.sock is device, (
        "the console must run on the stream the transport handed out")

    con.min_prompt_wait = 0.05
    out = con.exec_one("display version", wait=0.05)
    assert "Huawei Versatile Routing Platform Software" in out, (
        "the command must run over the injected transport")


def test_a_stream_can_be_handed_to_the_console():
    # no transport, no connect: the console runs on the stream it is given
    device = FakeVrpDevice()
    con = agentd.VrpConsole("192.168.56.101")
    con.sock = device
    con.min_prompt_wait = 0.05

    assert con.sock is device, (
        "the console must run on the stream it was handed")

    out = con.exec_one("display version", wait=0.05)
    assert device.executed == ["display version"], (
        "the command must run exactly once")
    assert "Huawei Versatile Routing Platform Software" in out, (
        "the real output of the command must come back")


# ---------------------------------------------------------------- the states --

def test_the_machine_walks_through_the_expected_states():
    device = FakeVrpDevice()
    machine = RecordingMachine(device, label="R1", min_prompt_wait=0.05,
                               wake_timeout=0.2)

    assert machine.state is ConsoleState.DISCONNECTED, (
        "a machine that has not run yet is disconnected")

    machine.execute("display version", wait=0.05)

    assert machine.state is ConsoleState.READY, (
        "a command that came back with its prompt leaves the machine ready")
    assert ConsoleState.COMMAND_SENT in machine.states, (
        "the machine must pass through command_sent")
    assert ConsoleState.AWAITING_ECHO in machine.states, (
        "the machine must pass through awaiting_echo")
    assert ConsoleState.WAITING_FOR_PROMPT in machine.states, (
        "the machine must wait for the prompt to come back")


def test_a_failed_command_leaves_the_machine_failed():
    device = FakeVrpDevice(echo=False)
    machine = RecordingMachine(device, label="R1", min_prompt_wait=0.05,
                               wake_timeout=0.2)

    with pytest.raises(VrpConsoleError):
        machine.execute("display version", wait=0.05)

    assert machine.state is ConsoleState.FAILED, (
        "a failed command must leave the machine failed")
