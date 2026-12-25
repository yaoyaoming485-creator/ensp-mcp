"""The VRP console, as a state machine over a byte stream.

The console is the only way to read device state.  It is a plain-text
service on the guest's TCP 40000, and it has a small protocol of its own:

* the device greets with a prompt, ``<R1>`` in the user view and ``[R1]`` in
  the system view;
* a freshly booted device shows ``Press any key to get started`` and eats
  the first line it receives - the key press has to arrive *after* the
  banner, or the first real command is consumed instead;
* every command is echoed back, and the echo is the proof that the command
  reached the CLI;
* long output is paged: the device shows ``-- More --`` and waits for a key;
* the prompt comes back when the command is done.

Those five things are the whole protocol.  This module makes them a state
machine instead of a pile of loops, so that every failure has one name and
one error code:

    the connection refused or closed  ->  console_unreachable
    the prompt never came back        ->  console_timeout
    the prompt came, but no echo      ->  console_echo_missing

**There is no fallback.**  A console that cannot be reached is an error, and
it is never answered with a screenshot: the screen code is not imported here
at all, and the text path cannot degrade into pixels.
"""
from __future__ import annotations

import re
import socket
import time
from enum import StrEnum

from .errors import ProtocolError, ProtocolErrorCode
from .transport import ConsoleStream


class VrpConsoleError(ProtocolError, RuntimeError):
    """Raised when the VRP console service is unreachable."""


class ConsoleState(StrEnum):
    """Where the console session is."""

    #: no session
    DISCONNECTED = "disconnected"
    #: waiting for the device to show a prompt
    WAITING_FOR_PROMPT = "waiting_for_prompt"
    #: at a prompt, nothing in flight
    READY = "ready"
    #: the command has been written
    COMMAND_SENT = "command_sent"
    #: the command is out, the echo has not come back yet
    AWAITING_ECHO = "awaiting_echo"
    #: the echo came back, the prompt has not
    AWAITING_PROMPT = "awaiting_prompt"
    #: the device is waiting for a key to show the next page
    PAGED = "paged"
    #: the session is broken
    FAILED = "failed"


#: VRP pages long output and waits for a key.  A reader that does not answer
#: it sees a truncated output and a console that never comes back.
MORE_MARK = "-- More --"

#: the console asks for a key press in two situations: when the device has
#: just booted ("press any key to get started") and when the session was
#: left with a "quit" in the user view ("press any key to log on")
PRESS_ANY_KEY = "press any key to get started"
PRESS_ANY_KEY_LOGIN = "press any key to log on"

#: A VRP prompt is the device name in angle brackets (user view) or in square
#: brackets (system view), alone on its line.
_PROMPT_RE = re.compile(r"^(?:<[^>]*>|\[[^\]]*\])\s*$")


def strip_ansi(text: str) -> str:
    """Remove the terminal control sequences the console sends.

    A long command is echoed over several screen lines, and the console
    inserts a cursor movement (``ESC [ 1 D``) where the line wraps.  Left in,
    that sequence breaks the comparison with what was typed - the command
    really did run, but the echo does not look like it.
    """
    # CSI sequences (ESC [ ... final byte) and OSC sequences (ESC ] ... BEL)
    text = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text)
    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", text)
    # other control characters (bell, backspace, ...)
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)


def is_prompt(line: str) -> bool:
    """Is ``line`` a VRP prompt?"""
    return bool(_PROMPT_RE.match(strip_ansi(line).strip()))


def echo_seen(text: str, out: str) -> bool:
    """Did the console echo ``text`` back?

    VRP echoes what was typed, but a long command can be wrapped over several
    screen lines - with a cursor movement in the middle - so the comparison
    ignores whitespace and the control sequences.
    """
    if not text:
        return True
    clean_out = re.sub(r"\s+", "", strip_ansi(out))
    return re.sub(r"\s+", "", text) in clean_out


def bare_prompt(out: str) -> bool:
    """Is ``out`` nothing but a prompt?

    That is what a console shows when it swallowed the command: the banner
    was dismissed, the prompt is back, and nothing was executed.
    """
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if not lines:
        return True
    return len(lines) == 1 and is_prompt(lines[0])


class ConsoleMachine:
    """The VRP console protocol, as a state machine over a byte stream.

    The stream is the whole dependency: a socket in production, an
    in-memory double in the tests.  The machine never opens the connection
    itself - whoever made the stream owns it - and it never closes it
    either, except through :meth:`close`.
    """

    def __init__(self, stream: ConsoleStream, *, label: str = "",
                 min_prompt_wait: float = 6.0, wake_timeout: float = 12.0,
                 attempts: int = 3):
        #: the stream to the guest's console
        self._stream = stream
        #: how the device is named in the error messages
        self.label = label
        #: lower bound for the "wait until the prompt comes back" window
        self.min_prompt_wait = min_prompt_wait
        #: how long the boot banner gets before the session is given up on
        self.wake_timeout = wake_timeout
        #: how often a command is tried before it is called a failure
        self.attempts = max(1, attempts)
        self._state = ConsoleState.DISCONNECTED
        self._ready = False
        self._error: VrpConsoleError | None = None
        #: the tail of the output that has not been looked at for the pager
        #: yet.  The marker can be split anywhere - across two reads, or
        #: across two drains - so the search has to span both, and the tail
        #: is what makes that possible.
        self._pager_buf = ""
        #: what the device said when the session was opened
        self.banner = ""

    # ------------------------------------------------------------------ --
    @property
    def state(self) -> ConsoleState:
        """Where the session is."""
        return self._state

    @property
    def stream(self) -> ConsoleStream:
        """The stream the session runs on."""
        return self._stream

    @property
    def ready(self) -> bool:
        """Is the session at a prompt?"""
        return self._ready

    # ------------------------------------------------------------------ --
    def _fail(self, code: ProtocolErrorCode, reason: str) -> VrpConsoleError:
        """Record the failure and return it as an exception."""
        self._state = ConsoleState.FAILED
        self._ready = False
        if self._error is None:
            self._error = VrpConsoleError(reason, code)
        return self._error

    def _send(self, data: bytes) -> None:
        """Write to the console, turning a broken pipe into a named failure."""
        try:
            self._stream.sendall(data)
        except OSError as exc:
            raise self._fail(ProtocolErrorCode.CONSOLE_UNREACHABLE,
                             f"the console closed while writing to it: {exc}") from exc

    def drain(self, seconds: float) -> str:
        """Read for up to ``seconds``, answering the pager on the way.

        The pager is looked for in the *accumulated* output, not in the chunk
        that just arrived: the device splits it across reads more often than
        not, and a marker that is missed leaves the device waiting for a key
        that never comes - the output stays truncated and the console never
        returns to a prompt.
        """
        out = ""
        end = time.time() + seconds
        while time.time() < end:
            try:
                self._stream.settimeout(max(0.05, end - time.time()))
            except OSError:
                break
            try:
                chunk = self._stream.recv(8192)
            except socket.timeout:
                break
            except OSError as exc:
                self._fail(ProtocolErrorCode.CONSOLE_UNREACHABLE,
                           f"the console closed: {exc}")
                break
            if not chunk:
                self._fail(ProtocolErrorCode.CONSOLE_UNREACHABLE,
                           "the console closed the connection")
                break
            out += chunk.decode("utf-8", "replace")
            self._pager_buf += chunk.decode("utf-8", "replace")
            index = self._pager_buf.find(MORE_MARK)
            if index >= 0:
                # the device is waiting for a key to show the next page
                self._pager_buf = self._pager_buf[index + len(MORE_MARK):]
                was = self._state
                self._state = ConsoleState.PAGED
                try:
                    self._stream.sendall(b" ")
                except OSError:
                    pass
                # the pager is a detour: the session goes back to whatever it
                # was waiting for
                self._state = was
        return out

    def drain_until_prompt(self, seconds: float) -> tuple[str, bool]:
        """Read until the VRP prompt reappears, or the window expires.

        VRP echoes the command, prints its output and then the prompt again.
        Waiting for the prompt is far more reliable than a fixed sleep: a
        'display' of a big table can take much longer than a short command.

        Returns the output and whether the prompt came back.  The two are
        different faults: a prompt that never came back means the console
        went quiet, while a prompt that came back without the echo means the
        command did not reach the CLI.
        """
        out = ""
        got_prompt = False
        end = time.time() + seconds
        self._state = ConsoleState.WAITING_FOR_PROMPT
        while time.time() < end:
            out += self.drain(0.3)
            if self._state is ConsoleState.FAILED:
                break
            # the prompt is the last non-empty line we have seen
            lines = [ln for ln in out.splitlines() if ln.strip()]
            if lines and is_prompt(lines[-1]):
                got_prompt = True
                break
        if got_prompt:
            self._state = ConsoleState.READY
            self._ready = True
        return out, got_prompt

    def _execute(self, cmd: str, wait: float,
                 until_prompt: bool) -> tuple[str, bool | None]:
        """Write a command and read what comes back.

        The second value says whether the prompt came back.  It is ``None``
        when the caller did not wait for a prompt at all, so it cannot be
        told apart from a prompt that did come back.
        """
        text = cmd.rstrip("\r\n")
        self._state = ConsoleState.COMMAND_SENT
        self.send(text + "\r\n")
        self._state = ConsoleState.AWAITING_ECHO
        if until_prompt:
            return self.drain_until_prompt(max(wait, self.min_prompt_wait))
        return self.drain(wait), None

    # ------------------------------------------------------------------ --
    def send(self, text: str) -> None:
        """Write text to the console."""
        self._send(text.encode("utf-8"))

    def wake(self, seconds: float | None = None) -> str:
        """Bring the session to a real VRP prompt and return what was read.

        A device that has just booted shows ``Press any key to get started``
        and swallows the first line it receives.  Sending a single key and
        moving on is a race: when the key arrives before VRP reaches the
        banner it is lost, and the caller's first command is then eaten as
        the key press.  So the banner is watched until it is gone *and* a
        prompt shows up, and the key is pressed again if it is still there.
        """
        self._state = ConsoleState.WAITING_FOR_PROMPT
        out = self.drain(0.5)
        tail = out
        end = time.time() + (self.wake_timeout if seconds is None else seconds)
        presses = 0
        knocks = 0
        while time.time() < end:
            if (PRESS_ANY_KEY in tail.lower()
                    or PRESS_ANY_KEY_LOGIN in tail.lower()):
                if presses >= 3:
                    break
                presses += 1
                self._send(b"\r\n")
                tail = self.drain(1.2)
                out += tail
                continue
            lines = [ln for ln in tail.splitlines() if ln.strip()]
            if lines and is_prompt(lines[-1]):
                self._ready = True
                self._state = ConsoleState.READY
                break
            # An idle console prints nothing, so there is no line to judge by
            # and the wait would run out its whole budget every time.  A
            # newline makes the device answer with its prompt - which is what
            # a person at the console would do.
            if knocks < 3:
                knocks += 1
                self._send(b"\r\n")
                time.sleep(0.2)
            tail = self.drain(0.4)
            out += tail
        return out

    def ensure_ready(self) -> None:
        """Make sure the console is past the banner before sending anything."""
        if not self._ready:
            self.wake()

    def mark_ready(self) -> None:
        """Take the session as ready without waiting for a prompt.

        The caller knows the console is usable - it asked not to wait out the
        boot banner - so the machine must not wake the console again.
        """
        self._ready = True
        self._state = ConsoleState.READY

    def execute(self, cmd: str, wait: float = 1.5,
                until_prompt: bool = True, verify: bool = True,
                attempts: int | None = None) -> str:
        """Run one command, prove that it ran, and return its output.

        VRP echoes every command it receives, so the echo is used as proof
        that the command really reached the CLI.  A command that was swallowed
        by the boot banner is retried after waking the console; if it still
        does not come back, the call fails loudly instead of handing the
        banner to the caller as if it were the output.

        The echo of a long command is wrapped over several screen lines, and a
        device whose port keeps flapping interleaves its log messages with
        that echo - the command then *did* run, but its echo is in pieces.
        Such a command is therefore tried again a few times before it is
        called a failure.

        The price of that retry: the echo is the only proof that a command
        did *not* run, so a console that takes a command and leaves no echo
        at all may see it more than once.  VRP always echoes, so this is a
        trade the project has always made - a command eaten by the boot
        banner has to be tried again, and the banner is the one case where
        the command really did not run.
        """
        self.ensure_ready()
        text = cmd.rstrip("\r\n")
        tries = self.attempts if attempts is None else max(1, attempts)
        out, got_prompt = self._execute(cmd, wait, until_prompt)
        if not verify:
            return out
        for attempt in range(1, tries + 1):
            if echo_seen(text, out):
                return out
            if (PRESS_ANY_KEY in out.lower() or PRESS_ANY_KEY_LOGIN in out.lower()
                    or bare_prompt(out)):
                # The command never reached the CLI - it was eaten by the
                # "press any key" banner, or the session is not accepting
                # input at all.  Wake the console and try again, so a
                # command is never executed twice.
                self._ready = False
                self.wake()
            elif attempt >= tries:
                break
            time.sleep(0.4)
            out, got_prompt = self._execute(cmd, wait, until_prompt)
        if self._error is not None:
            # the stream itself broke - that is a better answer than
            # "the console went quiet"
            raise self._error
        if got_prompt is False:
            # the console went quiet: it never came back to a prompt, so the
            # command may or may not have run - that is a different fault from
            # a console that answered but did not echo
            window = max(wait, self.min_prompt_wait)
            self._state = ConsoleState.FAILED
            self._ready = False
            raise VrpConsoleError(
                f"command {text!r} got no answer from {self.label} within "
                f"{window:.0f}s - the console never came back to a prompt",
                ProtocolErrorCode.CONSOLE_TIMEOUT)
        self._state = ConsoleState.FAILED
        self._ready = False
        raise VrpConsoleError(
            f"command {text!r} was not executed by {self.label} "
            f"(the console did not echo it after {tries} attempts); the device "
            f"is not accepting input on {self.label}",
            ProtocolErrorCode.CONSOLE_ECHO_MISSING)

    def run(self, commands: list[str], wait: float = 1.5,
            until_prompt: bool = True, verify: bool = True) -> str:
        """Run several commands on one session and return everything.

        Each command is followed by a read that waits for the VRP prompt (or
        the timeout), so a slow command is never cut off half way.
        """
        chunks = []
        for cmd in commands:
            chunks.append(f"=== {cmd}\n")
            chunks.append(self.execute(cmd, wait=wait, until_prompt=until_prompt,
                                       verify=verify))
        return "".join(chunks)

    def close(self) -> None:
        """Close the session and the stream behind it."""
        self._state = ConsoleState.DISCONNECTED
        self._ready = False
        try:
            self._stream.close()
        except OSError:
            pass
