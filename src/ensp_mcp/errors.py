"""One vocabulary for the errors of the guest protocol.

The tools used to answer a failure with a free-text sentence and, in the
MCP tools, with a tool-level ``error_code`` that says *what the caller was
doing* (``topo_invalid``, ``console_no_echo``, ``device_unreachable``).  That
says nothing about *what went wrong between the host and the guest*, and the
same underlying fault reached the caller under different names depending on
which tool noticed it first.

This module is the second half of the answer.  A :class:`ProtocolErrorCode`
names the fault itself, so the same failure carries the same code whether it
was caught in the handshake, in the control channel or in the console.

The codes are a **closed set**: they name the failures of the four channels
the guest speaks (serial handshake, control, media, console) plus the two
topology faults that the file format itself can produce.  Everything else
stays what it was - a tool-level error code, or plain text.

Backward compatibility
----------------------
The exception classes that already existed are **not** removed and **not**
renamed.  They now inherit :class:`ProtocolError` *in addition to* the base
class they had, so ``except RuntimeError`` and ``except ValueError`` still
catch them, and ``str(exc)`` still says what it said before::

    >>> class AgentdError(ProtocolError, RuntimeError): ...
    >>> issubclass(AgentdError, RuntimeError)
    True

An exception carries a code only when the fault really is one of the eight.
Everything else keeps ``code = None``, and the tools report it exactly as
they did before.
"""
from __future__ import annotations

from enum import StrEnum


class ProtocolErrorCode(StrEnum):
    """The protocol error codes.

    The member name is the constant, the value is what travels in the JSON
    and on the command line.  The values are lower case with underscores, the
    same shape as the tool-level error codes the tools already return
    (``topo_invalid``, ``console_no_echo``), so the two read alike.
    """

    #: the serial handshake did not go through: the challenge was not echoed
    #: back verbatim - the guest answers "Invalid key." - or the challenge
    #: never arrived at all
    HANDSHAKE_CHALLENGE_MISMATCH = "handshake_challenge_mismatch"
    #: the control channel (guest TCP 56789) is gone: the guest closed it, or
    #: it never answered on it
    CONTROL_DISCONNECTED = "control_disconnected"
    #: the guest never called the media server back, or the call did not come
    #: in time
    MEDIA_CALLBACK_TIMEOUT = "media_callback_timeout"
    #: the VRP console (guest TCP 40000) could not be reached at all
    CONSOLE_UNREACHABLE = "console_unreachable"
    #: the console took the connection but never echoed the command back, so
    #: the command cannot be shown to have run
    CONSOLE_ECHO_MISSING = "console_echo_missing"
    #: the console was reached, but the answer did not arrive in time
    CONSOLE_TIMEOUT = "console_timeout"
    #: the topology file is not UTF-8 without a BOM, which eNSP reads as a
    #: file with zero devices and no error at all
    TOPO_INVALID_ENCODING = "topo_invalid_encoding"
    #: the topology asks for an interface the device model does not have
    TOPO_INDEX_OUT_OF_RANGE = "topo_index_out_of_range"

    def __str__(self) -> str:
        return self.value


class ProtocolError(Exception):
    """An error that can carry a :class:`ProtocolErrorCode`.

    The code is optional: an exception of this kind without one is an
    ordinary error that happens to be able to carry one.
    """

    #: the code this class raises by default.  ``None`` means "this class has
    #: no single code" - the raise sites pass one explicitly instead.
    code: ProtocolErrorCode | None = None

    def __init__(self, message: str = "",
                 code: ProtocolErrorCode | None = None, *, hint: str = ""):
        # only the message goes to Exception.args, so str(exc) stays the
        # sentence it was before the code was added
        super().__init__(message)
        if code is not None:
            self.code = code
        #: the readable reason, without the code
        self.reason = str(message)
        #: what the caller can do about it, when there is something to say
        self.hint = hint

    def __str__(self) -> str:
        return self.reason

    def as_dict(self) -> dict:
        """The error as the tools report it.

        ``error`` is the readable reason, ``protocol_code`` the code (only
        when there is one) and ``hint`` the advice (only when there is any).
        """
        out: dict = {"error": self.reason}
        if self.code is not None:
            out["protocol_code"] = self.code.value
        if self.hint:
            out["hint"] = self.hint
        return out


def describe(exc: BaseException) -> tuple[ProtocolErrorCode | None, str]:
    """The code and the readable reason of an exception.

    The code is ``None`` when the exception does not carry one, so the caller
    can leave the field out rather than invent a value.
    """
    code = getattr(exc, "code", None)
    if isinstance(code, ProtocolErrorCode):
        return code, str(exc)
    return None, str(exc)


def format_line(exc: BaseException) -> str:
    """One line for the command line: ``[code] reason``, or just the reason."""
    code, reason = describe(exc)
    if code is None:
        return reason
    return f"[{code.value}] {reason}"
