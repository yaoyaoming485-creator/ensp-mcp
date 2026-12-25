"""The protocol error codes: what they are, and where they come from.

The codes are a contract.  These tests pin the three things that contract
rests on:

* the eight codes exist, they are unique, and their values are the
  lower-case words that travel in the JSON and on the command line;
* the exception classes that already existed still exist, still catch the
  same way, and still say the same thing - the code is an addition, not a
  replacement;
* the places that can fail with a protocol fault really do raise it, so the
  code a caller is told is the code that happened.
"""
from __future__ import annotations

import io
import json
import re
from contextlib import redirect_stderr
from pathlib import Path

import pytest

from ensp_mcp import (agentd, capture, cli, console, errors, lab as labmod,
                      registry, rescfg, server, topo, vbox)
from ensp_mcp.errors import ProtocolError, ProtocolErrorCode

#: where each exception class lives, and what it used to inherit
EXCEPTION_CLASSES = (
    (agentd.AgentdError, RuntimeError),
    (agentd.VrpConsoleError, RuntimeError),
    (capture.CaptureError, RuntimeError),
    (console.ConsoleError, RuntimeError),
    (labmod.LabError, RuntimeError),
    (vbox.VBoxError, RuntimeError),
    (rescfg.ResourceCfgError, RuntimeError),
    (topo.TopoError, ValueError),
)

THE_EIGHT = (
    "HANDSHAKE_CHALLENGE_MISMATCH",
    "CONTROL_DISCONNECTED",
    "MEDIA_CALLBACK_TIMEOUT",
    "CONSOLE_UNREACHABLE",
    "CONSOLE_ECHO_MISSING",
    "CONSOLE_TIMEOUT",
    "TOPO_INVALID_ENCODING",
    "TOPO_INDEX_OUT_OF_RANGE",
)


# ---------------------------------------------------------------- the codes --

def test_the_eight_codes_exist():
    for name in THE_EIGHT:
        assert hasattr(ProtocolErrorCode, name), name


def test_the_values_are_unique_and_lower_case():
    values = [c.value for c in ProtocolErrorCode]
    assert len(values) == len(set(values))
    for value in values:
        assert re.fullmatch(r"[a-z][a-z0-9_]*", value), value


def test_a_code_is_a_string():
    # the tools put the code straight into the JSON, so it has to survive
    # json.dumps unchanged
    code = ProtocolErrorCode.CONSOLE_ECHO_MISSING
    assert isinstance(code, str)
    assert json.dumps({"protocol_code": code}) == '{"protocol_code": "console_echo_missing"}'


# ------------------------------------------------------- backward compatible --

@pytest.mark.parametrize("cls,base", EXCEPTION_CLASSES,
                         ids=[c.__name__ for c, _ in EXCEPTION_CLASSES])
def test_the_old_exception_classes_still_catch_the_same_way(cls, base):
    assert issubclass(cls, base), cls.__name__
    assert issubclass(cls, ProtocolError), cls.__name__


def test_an_exception_still_says_what_it_said():
    exc = agentd.VrpConsoleError("the console went quiet")
    assert str(exc) == "the console went quiet"
    assert exc.reason == "the console went quiet"


def test_an_exception_without_a_code_has_none():
    assert labmod.LabError("no lab.json here").code is None


# ------------------------------------------------------------ where they come --

def test_a_bad_challenge_is_a_handshake_mismatch():
    with pytest.raises(agentd.AgentdError) as caught:
        agentd.build_handshake_reply(b"123", "192.168.56.101")
    assert caught.value.code is ProtocolErrorCode.HANDSHAKE_CHALLENGE_MISMATCH


def test_an_unreachable_console_is_reported_as_such():
    # nothing listens on port 1
    with pytest.raises(agentd.VrpConsoleError) as caught:
        agentd.VrpConsole("127.0.0.1:1", connect_retries=1, retry_delay=0).connect()
    assert caught.value.code is ProtocolErrorCode.CONSOLE_UNREACHABLE


def test_a_dead_control_channel_is_reported_as_such():
    with pytest.raises(agentd.AgentdError) as caught:
        agentd.control_handshake("127.0.0.1:1", timeout=1.0)
    assert caught.value.code is ProtocolErrorCode.CONTROL_DISCONNECTED


def test_an_unsupported_encoding_is_reported_as_such():
    with pytest.raises(topo.TopoError) as caught:
        topo.write({"devices": [{"name": "R1"}]}, "x.topo", encoding="latin-1")
    assert caught.value.code is ProtocolErrorCode.TOPO_INVALID_ENCODING


def test_an_interface_index_out_of_range_is_reported_as_such():
    spec = {"devices": [{"name": "R1", "model": "AR2220"},
                        {"name": "R2", "model": "AR2220"}],
            "links": [{"a": "R1", "b": "R2", "a_port": 99, "b_port": 0}]}
    with pytest.raises(topo.TopoError) as caught:
        topo.build(spec)
    assert caught.value.code is ProtocolErrorCode.TOPO_INDEX_OUT_OF_RANGE


def test_a_topology_that_eNsp_cannot_read_names_the_code(tmp_path):
    path = tmp_path / "utf16.topo"
    path.write_bytes('<?xml version="1.0" encoding="UNICODE" ?><topo/>'.encode("utf-16"))
    parsed = topo.read(path)
    assert parsed["loads_in_ensp"] is False
    assert parsed["protocol_code"] == ProtocolErrorCode.TOPO_INVALID_ENCODING.value


def test_the_validation_report_names_the_code():
    spec = {"devices": [{"name": "R1", "model": "AR2220"},
                        {"name": "R2", "model": "AR2220"}],
            "links": [{"a": "R1", "b": "R2", "a_port": 99, "b_port": 0}]}
    report = topo.validate(spec)
    assert report["ok"] is False
    assert report["protocol_code"] == ProtocolErrorCode.TOPO_INDEX_OUT_OF_RANGE.value
    assert report["problems"]


# ------------------------------------------------------------- the reporting --

def test_the_mcp_failure_keeps_its_error_code_and_gains_the_protocol_one():
    payload = json.loads(server._fail("console_no_echo", "the reason",
                                       protocol_code=ProtocolErrorCode.CONSOLE_ECHO_MISSING))
    assert payload["ok"] is False
    assert payload["error_code"] == "console_no_echo"
    assert payload["protocol_code"] == "console_echo_missing"
    assert payload["error"] == "the reason"


def test_the_mcp_failure_without_a_protocol_code_has_none():
    payload = json.loads(server._fail("vbox_not_found", "the reason"))
    assert "protocol_code" not in payload


def test_the_registry_advertises_the_protocol_codes():
    payload = json.loads(server.ensp_tool_registry())
    by_name = {t["name"]: t for t in payload["tools"]}
    assert by_name["ensp_vrp_command"]["protocol_codes"] == [
        "console_unreachable", "console_echo_missing", "console_timeout"]
    assert by_name["ensp_vrp_agent_handshake"]["protocol_codes"] == [
        "control_disconnected"]


def test_every_declared_protocol_code_is_a_real_code():
    for spec in registry.TOOLS:
        for code in spec.protocol_codes:
            assert isinstance(code, ProtocolErrorCode), (spec.name, code)


def test_the_command_line_error_line_carries_the_code():
    buf = io.StringIO()
    with redirect_stderr(buf):
        rc = cli._die("the reason", agentd.VrpConsoleError(
            "the console went quiet", ProtocolErrorCode.CONSOLE_TIMEOUT))
    assert rc == 1
    assert buf.getvalue() == "error: [console_timeout] the console went quiet\n"


def test_the_command_line_error_line_without_a_code_is_unchanged():
    buf = io.StringIO()
    with redirect_stderr(buf):
        cli._die("the reason", labmod.LabError("the reason"))
    assert buf.getvalue() == "error: the reason\n"


def test_the_command_line_error_line_without_an_exception_is_unchanged():
    buf = io.StringIO()
    with redirect_stderr(buf):
        cli._die("the reason")
    assert buf.getvalue() == "error: the reason\n"


# ------------------------------------------------------------------ helpers --

def test_describe_reads_the_code_of_an_exception():
    exc = agentd.VrpConsoleError("quiet", ProtocolErrorCode.CONSOLE_TIMEOUT)
    assert errors.describe(exc) == (ProtocolErrorCode.CONSOLE_TIMEOUT, "quiet")
    assert errors.describe(ValueError("plain")) == (None, "plain")


def test_format_line_puts_the_code_first():
    exc = agentd.AgentdError("gone", ProtocolErrorCode.CONTROL_DISCONNECTED)
    assert errors.format_line(exc) == "[control_disconnected] gone"
    assert errors.format_line(ValueError("plain")) == "plain"


def test_as_dict_is_the_shape_the_tools_report():
    exc = agentd.VrpConsoleError("quiet", ProtocolErrorCode.CONSOLE_TIMEOUT,
                                  hint="give it a minute")
    assert exc.as_dict() == {"error": "quiet",
                             "protocol_code": "console_timeout",
                             "hint": "give it a minute"}
