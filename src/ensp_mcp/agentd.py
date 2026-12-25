"""Real VRP console access for eNSP guest devices.

Everything in this module was recovered by reverse engineering the guest
binary `agentd` (ELF i386, unstripped, inside the eNSP AR image) and by
observing a live eNSP installation.

WHY THIS EXISTS
---------------
The eNSP AR guest is a Tiny Core Linux appliance that runs `agentd static`
(from /opt/bootlocal.sh).  `agentd` is the piece that talks to the host:

  CHANNEL 1 - SERIAL  (guest /dev/ttyS1  <->  host COM2 pipe)
      agentd -> host : 4 bytes  htonl(rand())                  (challenge)
      host -> agentd : 28 bytes A, then 27 bytes B
          A[0:4]   challenge echoed verbatim   (else "Invalid key.")
          A[4:6]   media port, NETWORK byte order (agentd applies ntohs)
          A[8:12]  guest IP
          A[12:16] netmask       (0 => agentd skips SIOCSIFNETMASK)
          A[16:26] device id, first 10 bytes
          B[0:27]  device id, last 27 bytes   (37 bytes = the ssid key)
      agentd then configures eth0 with ioctl(SIOCSIFADDR/SIOCSIFNETMASK/
      SIOCSIFFLAGS) using the IP we supplied, and runs ip_test/ping_test.

  CHANNEL 2 - CONTROL (host -> guest TCP 56789; the GUEST listens)
      44-byte frames: [u32 big-endian code][37-byte ssid][3 pad]
      guest -> host : 0 boot | 2 prepare OK | 3 prepare failed
                     4 DEV0 ok | 5 DEV0 failed | 6 DEV1 ok | 7 DEV1 failed
                     8 DEV2 ok | 9 DEV2 failed
      host -> guest : 1 "go"
      The socket must stay open: agentd registers atexit(power_off) and joins
      its proc_msg thread, so closing it powers the whole guest off.

  CHANNEL 3 - MEDIA  (guest -> host TCP 192.168.56.1:<media port>)
      send_ssid() dials back to the host and forwards SysV message-queue
      items of type 7 as 244-byte frames:
          [240 bytes payload][37-byte ssid at offset 178]

  CHANNEL 4 - CONSOLE (host -> guest TCP 40000)
      The VRP process itself listens here and speaks plain-text VRP.  This is
      the channel the real eNSP client uses: on a live host, netstat shows
      `192.168.56.1:<ephemeral> -> 192.168.56.x:40000 ESTABLISHED` owned by
      eNSP_VBoxServer.  It gives exact text - no screenshots, no OCR.

The guest's own resource.cfg must point its interface sockets at an address
the guest actually owns, otherwise VRP exits with
"Start port 0 fail" / "VPORT_Hal_PortEnable failed".
"""
from __future__ import annotations

import ctypes
import errno
import re
import socket
import struct
import time
from pathlib import Path

from .console_state import (ConsoleMachine, ConsoleState, MORE_MARK,
                             PRESS_ANY_KEY, PRESS_ANY_KEY_LOGIN,
                             VrpConsoleError,
                             bare_prompt as _bare_prompt,  # noqa: F401
                             echo_seen as _echo_seen,  # noqa: F401
                             is_prompt as _is_prompt,  # noqa: F401
                             strip_ansi as _strip_ansi)  # noqa: F401
from .errors import ProtocolError, ProtocolErrorCode
from .transport import (ConsoleTransport, SocketConsoleTransport,
                       split_endpoint as _split_endpoint)

# ------------------------------------------------------------------ guest --

AGENTD_CONTROL_PORT = 56789
VRP_CONSOLE_PORT = 40000
DEFAULT_MEDIA_PORT = 20002
DEFAULT_DEVICE_ID = b"4CA76BCE-449E-4dc0-B3E3-E86C85B97001\x00"


def split_endpoint(text: str, default_port: int) -> tuple[str, int]:
    """Split ``"host"`` or ``"host:port"`` into ``(host, port)``.

    The host side of a guest service is not always the guest's own address:
    behind VirtualBox's NAT the host reaches the guest through a forwarded
    port on the loopback, so the endpoint is ``"127.0.0.1:40001"`` while the
    guest still listens on 40000.
    """
    try:
        return _split_endpoint(text, default_port)
    except ValueError as exc:
        raise AgentdError(str(exc)) from exc


CONTROL_CODES = {
    0: "boot",
    2: "prepare OK",
    3: "prepare FAILED",
    4: "DEV0 started",
    5: "DEV0 FAILED",
    6: "DEV1 started",
    7: "DEV1 FAILED",
    8: "DEV2 started",
    9: "DEV2 FAILED",
}

PROMPT_MARK = "<Huawei>"

class AgentdError(ProtocolError, RuntimeError):
    """Raised when the guest agent refuses or misbehaves.

    ``RuntimeError`` is still in the MRO, so the ``except RuntimeError`` that
    the callers have always used still catches it.  The code says which of
    the guest's channels gave up: the handshake, the control channel or the
    media server.
    """


# ------------------------------------------------------------------ pipes --

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateNamedPipeW.restype = ctypes.c_void_p
k32.CreateNamedPipeW.argtypes = [
    ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
    ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
]
k32.ConnectNamedPipe.restype = ctypes.c_int
k32.ConnectNamedPipe.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
k32.ReadFile.restype = ctypes.c_int
k32.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                         ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
k32.WriteFile.restype = ctypes.c_int
k32.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                          ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
k32.DisconnectNamedPipe.argtypes = [ctypes.c_void_p]

_INVALID_HANDLE = ctypes.c_void_p(-1).value
_ERROR_PIPE_CONNECTED = 535
_PIPE_ACCESS_DUPLEX = 0x3


def _pipe_read(handle, want: int, timeout: float) -> bytes:
    buf = ctypes.create_string_buffer(4096)
    cnt = ctypes.c_uint32(0)
    out = b""
    deadline = time.time() + timeout
    while len(out) < want and time.time() < deadline:
        if not k32.ReadFile(handle, buf, want - len(out), ctypes.byref(cnt), None):
            time.sleep(0.05)
            continue
        if cnt.value:
            out += buf.raw[:cnt.value]
    return out


def _pipe_write(handle, data: bytes) -> int:
    buf = ctypes.create_string_buffer(data, len(data))
    cnt = ctypes.c_uint32(0)
    k32.WriteFile(handle, buf, len(data), ctypes.byref(cnt), None)
    return cnt.value


class SerialPipeServer:
    """Act as the named-pipe server so VirtualBox dials us.

    Opening a VBox-created host pipe read-write (O_RDWR) from the host does
    work while the pipe instance is free; an earlier note claiming it only
    granted GENERIC_READ was too absolute.  The exact trigger for
    ERROR_ACCESS_DENIED is not pinned down; the hypothesis is that the pipe
    is single-instance, so the denial appears once it is already connected or
    owned.  Configuring the UART with server="false" is still preferred for
    robustness: VirtualBox opens the pipe as a client and we own the instance
    and its security descriptor, so a guest that connects first cannot lock
    us out.
    """

    def __init__(self, pipe_path: str):
        self.pipe_path = pipe_path
        self.handle: int | None = None

    def open(self) -> int:
        handle = k32.CreateNamedPipeW(
            self.pipe_path, _PIPE_ACCESS_DUPLEX, 0, 255, 65536, 65536, 0, None)
        if not handle or handle == _INVALID_HANDLE:
            raise AgentdError(
                f"CreateNamedPipe({self.pipe_path}) failed: {ctypes.get_last_error()}")
        self.handle = handle
        return handle

    def wait_client(self, timeout: float = 120.0) -> int:
        handle = self.open()
        deadline = time.time() + timeout
        while time.time() < deadline:
            ok = k32.ConnectNamedPipe(handle, None)
            if ok or ctypes.get_last_error() == _ERROR_PIPE_CONNECTED:
                return handle
            time.sleep(0.2)
        raise AgentdError("timed out waiting for VirtualBox to connect the pipe")

    def close(self) -> None:
        if self.handle is not None:
            k32.DisconnectNamedPipe(self.handle)
            k32.CloseHandle(self.handle)
            self.handle = None


# ---------------------------------------------------------------- handshake --

def build_handshake_reply(challenge: bytes,
                          guest_ip: str,
                          netmask: str = "255.255.255.0",
                          media_port: int = DEFAULT_MEDIA_PORT,
                          device_id: bytes = DEFAULT_DEVICE_ID) -> bytes:
    """Build the 28 + 27 byte reply that agentd expects.

    The media port is NETWORK byte order: agentd reads it as a host u16 and
    then applies ntohs(), so writing it little-endian makes the guest see a
    byte-swapped value (2000 -> 53255).
    """
    if len(challenge) != 4:
        # a challenge that cannot be echoed back verbatim is one the guest
        # will answer with "Invalid key."
        raise AgentdError(f"challenge must be 4 bytes, got {len(challenge)}",
                          ProtocolErrorCode.HANDSHAKE_CHALLENGE_MISMATCH)
    if len(device_id) != 37:
        raise AgentdError(f"device id must be 37 bytes, got {len(device_id)}")
    a = bytearray(28)
    a[0:4] = challenge
    a[4:6] = struct.pack(">H", media_port)
    a[8:12] = socket.inet_aton(guest_ip)
    a[12:16] = socket.inet_aton(netmask)
    a[16:26] = device_id[0:10]
    return bytes(a) + device_id[10:37]


class MediaServer:
    """The 'remote media server' the guest dials back to.

    agentd's send_ssid() connects to 192.168.56.1:<media port> and pushes
    every SysV message-queue item of type 7 as a 244-byte frame.  Without a
    listener the guest logs "Failed to connect to remote media server".
    """

    def __init__(self, host_ip: str = "192.168.56.1",
                 port: int = DEFAULT_MEDIA_PORT):
        self.host_ip = host_ip
        self.port = port
        self.sock: socket.socket | None = None
        self.frames: list[bytes] = []

    def start(self) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((self.host_ip, self.port))
        except OSError as exc:
            raise AgentdError(f"media server bind {self.host_ip}:{self.port}: {exc}") from exc
        s.listen(4)
        s.settimeout(120.0)
        self.sock = s

    def accept(self, timeout: float = 120.0) -> tuple[socket.socket, tuple[str, int]]:
        if self.sock is None:
            raise AgentdError("media server not started")
        self.sock.settimeout(timeout)
        try:
            conn, peer = self.sock.accept()
        except socket.timeout as exc:
            raise AgentdError("guest did not connect to the media server",
                              ProtocolErrorCode.MEDIA_CALLBACK_TIMEOUT) from exc
        conn.settimeout(2.0)
        return conn, peer

    def close(self) -> None:
        if self.sock is not None:
            self.sock.close()
            self.sock = None


def _frames(conn: socket.socket, count: int, timeout: float) -> list[bytes]:
    out: list[bytes] = []
    buf = b""
    end = time.time() + timeout
    conn.settimeout(1.0)
    while len(out) < count and time.time() < end:
        try:
            chunk = conn.recv(4096)
        except socket.timeout:
            continue
        except OSError:
            break
        if not chunk:
            break
        buf += chunk
        while len(buf) >= 244:
            out.append(buf[:244])
            buf = buf[244:]
    return out


# ------------------------------------------------------------------ console --

class VrpConsole:
    """Plain-text VRP console over the guest's TCP 40000.

    The service accepts a single client at a time, so keep one connection open
    and issue every command over it.

    This is the thin shell around :class:`~ensp_mcp.console_state.ConsoleMachine`:
    it owns the *connection* - opening it, retrying it, closing it - and hands
    the stream to the machine, which owns the *protocol*.  The two are apart on
    purpose: the protocol can be driven by an in-memory stream in a test, with
    no guest and no hardware at all.

    A device that has just booted answers with ``Press any key to get
    started``.  One throw-away newline is *not* enough to get past it: if that
    newline arrives before VRP reaches the banner, it is swallowed, and the
    next line - the first real command - is then consumed as the key press.
    The command never runs, and the console hands back the banner as if it
    were the result.  The machine therefore keeps watching the banner until
    the device really sits at a prompt, and verifies that every command was
    echoed back before it reports success.
    """

    def __init__(self, guest_ip: str, port: int = VRP_CONSOLE_PORT,
                 timeout: float = 5.0, connect_retries: int = 4,
                 retry_delay: float = 1.5, wake: bool = True,
                 wake_timeout: float = 12.0,
                 transport: ConsoleTransport | None = None):
        self.guest_ip, self.port = split_endpoint(guest_ip, port)
        self.timeout = timeout
        self.connect_retries = connect_retries
        self.retry_delay = retry_delay
        #: how long the boot banner gets before the session is given up on
        self.wake_timeout = wake_timeout
        #: how the session is opened; the default is a TCP socket
        self.transport = transport or SocketConsoleTransport()
        self._machine: ConsoleMachine | None = None
        self.banner = ""
        self._ready = False
        #: wait out the boot banner before the first command.  A console that
        #: is busy announcing a flapping port never shows a prompt, and the
        #: wait would run out its whole budget every time.
        self.wake_on_connect = wake
        self._default_prompt_wait = 6.0

    # ---- the stream ----------------------------------------------------
    @property
    def sock(self):
        """The stream the session runs on, or None when there is no session."""
        return self._machine.stream if self._machine is not None else None

    @sock.setter
    def sock(self, stream):
        """Run the session over an existing stream.

        This is how a test drives the console: it hands the machine a fake
        stream instead of letting the transport open a socket.
        """
        self._machine = (ConsoleMachine(stream,
                                        label=f"{self.guest_ip}:{self.port}",
                                        min_prompt_wait=self._default_prompt_wait,
                                        wake_timeout=self.wake_timeout)
                         if stream is not None else None)

    @property
    def min_prompt_wait(self) -> float:
        """Lower bound for the "wait until the prompt comes back" window."""
        if self._machine is not None:
            return self._machine.min_prompt_wait
        return self._default_prompt_wait

    @min_prompt_wait.setter
    def min_prompt_wait(self, value: float) -> None:
        self._default_prompt_wait = value
        if self._machine is not None:
            self._machine.min_prompt_wait = value

    @property
    def state(self) -> ConsoleState:
        """Where the session is."""
        if self._machine is None:
            return ConsoleState.DISCONNECTED
        return self._machine.state

    def _machine_or_fail(self) -> ConsoleMachine:
        if self._machine is None:
            raise VrpConsoleError("console not connected",
                                  ProtocolErrorCode.CONSOLE_UNREACHABLE)
        return self._machine

    # ---- the session ---------------------------------------------------
    def connect(self) -> "VrpConsole":
        """Open the console, retrying while the previous session is released.

        The VRP console service accepts one client at a time.  Right after a
        session ends the guest keeps the port in TIME_WAIT for a few seconds,
        so a single connect attempt is not enough.  The retry budget is kept
        small on purpose: a device that is genuinely down should fail fast.
        """
        last: OSError | None = None
        for attempt in range(1, self.connect_retries + 1):
            try:
                stream = self.transport.open(f"{self.guest_ip}:{self.port}",
                                             timeout=self.timeout)
            except OSError as exc:
                last = exc
                if attempt < self.connect_retries:
                    time.sleep(self.retry_delay)
                continue
            self.sock = stream
            self._ready = False
            time.sleep(0.3)
            # get past the "press any key" banner and wait for a real prompt
            self.banner = self.wake() if self.wake_on_connect else ""
            if not self.wake_on_connect:
                self._ready = True
                # the caller does not want to wait out the banner, so the
                # machine must not try to wake the console again
                self._machine.mark_ready()
            # no paging: a long output would stop at "-- More --" and wait
            # for a key that nobody presses
            try:
                self.sock.sendall(b"screen-length 0 temporary\r\n")
                self._drain(1.0)
            except OSError:
                pass
            return self
        raise VrpConsoleError(
            f"cannot reach VRP console at {self.guest_ip}:{self.port} "
            f"after {self.connect_retries} attempts: {last}",
            ProtocolErrorCode.CONSOLE_UNREACHABLE)

    def close(self) -> None:
        """Close the session and the stream behind it."""
        if self._machine is not None:
            self._machine.close()
            self._machine = None

    def __enter__(self) -> "VrpConsole":
        return self.connect()

    def __exit__(self, *_exc) -> None:
        self.close()

    # ---- the protocol, handed to the machine ----------------------------
    def send(self, text: str) -> None:
        """Write text to the console."""
        self._machine_or_fail().send(text)

    def command(self, cmd: str, wait: float = 1.5) -> str:
        """Write a command and read what comes back within ``wait``."""
        self.send(cmd.rstrip("\r\n") + "\r\n")
        return self._drain(wait)

    def wake(self, seconds: float | None = None) -> str:
        """Bring the session to a real VRP prompt and return what was read."""
        return self._machine_or_fail().wake(seconds)

    def ensure_ready(self) -> None:
        """Make sure the console is past the banner before sending anything."""
        self._machine_or_fail().ensure_ready()

    def _drain(self, seconds: float) -> str:
        return self._machine_or_fail().drain(seconds)

    def exec_one(self, cmd: str, wait: float = 1.5, until_prompt: bool = True,
                 verify: bool = True, attempts: int = 3) -> str:
        """Run one command, prove that it ran, and return its output."""
        return self._machine_or_fail().execute(
            cmd, wait=wait, until_prompt=until_prompt, verify=verify,
            attempts=attempts)

    def run(self, commands: list[str], wait: float = 1.5,
            until_prompt: bool = True, verify: bool = True) -> str:
        """Run several commands on one session and return everything."""
        return self._machine_or_fail().run(commands, wait=wait,
                                           until_prompt=until_prompt,
                                           verify=verify)


def close_without_trace(sock: socket.socket) -> None:
    """Close a probe socket with a RST, so the guest reaps it at once.

    The guest's agentd calls ``accept()`` exactly once in its whole life -
    ``0x0804b309`` in ``startup`` is the only accept call site in the binary.
    Every other connection to the control port therefore stays in the
    kernel's accept queue, and the queue is only 128 deep
    (``listen(fd, 128)`` at ``0x0804b157``).

    A socket that is closed *gracefully* is not removed from that queue: the
    peer sent a FIN, so the kernel parks the connection in CLOSE_WAIT and
    waits for an application that will never accept it.  One probe per
    second therefore fills the queue after a bit more than two minutes, the
    guest stops completing handshakes, and the probes start failing - the
    probe would kill the very device it is checking.

    Closing with a RST instead makes the guest's kernel destroy the socket
    immediately, so a probe leaves no trace at all.
    """
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                        struct.pack("ii", 1, 0))
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def probe_guest_ports(guest_ip: str, ports: tuple[int, ...] = (AGENTD_CONTROL_PORT,
                                                               VRP_CONSOLE_PORT),
                      timeout: float = 0.4) -> dict[int, bool]:
    """Report which guest services answer."""
    out: dict[int, bool] = {}
    for port in ports:
        s = socket.socket()
        s.settimeout(timeout)
        try:
            out[port] = s.connect_ex((guest_ip, port)) == 0
        except OSError:
            out[port] = False
        finally:
            close_without_trace(s)
    return out


def probe_endpoint(endpoint: str, timeout: float = 0.4) -> bool:
    """Does the service behind ``endpoint`` (``"host"`` or ``"host:port"``) answer?

    This opens a *second* connection to a port that the guest accepts only
    once, so the socket is closed with a RST (see :func:`close_without_trace`)
    and the guest's accept queue does not fill up with probes.
    """
    host, port = split_endpoint(endpoint, VRP_CONSOLE_PORT)
    s = socket.socket()
    s.settimeout(timeout)
    try:
        return s.connect_ex((host, port)) == 0
    except OSError:
        return False
    finally:
        close_without_trace(s)


def guest_ip_from_host_only(prefix: str = "192.168.56.",
                            ports: tuple[int, ...] = (AGENTD_CONTROL_PORT,
                                                      VRP_CONSOLE_PORT),
                            timeout: float = 0.12) -> list[str]:
    """List guests on the host-only subnet that answer on any of ``ports``.

    A guest exposes the agentd control port (56789) and the VRP console port
    (40000); either one identifies a device.
    """
    found = []
    for i in range(2, 255):
        ip = f"{prefix}{i}"
        for port in ports:
            s = socket.socket()
            s.settimeout(timeout)
            try:
                if s.connect_ex((ip, port)) == 0:
                    found.append(ip)
                    break
            except OSError:
                pass
            finally:
                close_without_trace(s)
    return found


#: how many devices a NAT lab may have: the console of device *n* is
#: forwarded to 40000 + n on the loopback
NAT_DEVICE_COUNT = 16


def nat_endpoints(count: int = NAT_DEVICE_COUNT,
                  timeout: float = 0.12) -> list[str]:
    """The loopback endpoints of the guests that are behind NAT.

    A NAT lab forwards the console of device *n* to ``127.0.0.1:40000 + n``;
    the endpoints are returned as ``"host:port"`` because that is what the
    console and the control channel need.
    """
    out: list[str] = []
    for i in range(count):
        host, port = "127.0.0.1", VRP_CONSOLE_PORT + i
        s = socket.socket()
        s.settimeout(timeout)
        try:
            if s.connect_ex((host, port)) == 0:
                out.append(f"{host}:{port}")
        except OSError:
            pass
        finally:
            close_without_trace(s)
    return out


def guest_endpoints(prefix: str = "192.168.56.",
                    timeout: float = 0.12) -> list[str]:
    """Every guest that can be reached, as ``"host"`` or ``"host:port"``.

    Host-only guests are addressed by their own address; guests behind NAT
    are addressed through a forwarded port on the loopback.
    """
    out = list(guest_ip_from_host_only(prefix, timeout=timeout))
    out.extend(nat_endpoints(timeout=timeout))
    return out


def control_handshake(guest_ip: str, device_id: bytes = DEFAULT_DEVICE_ID,
                      timeout: float = 30.0) -> dict:
    """Perform the 44-byte control exchange and report what the guest said.

    The guest listens on 56789 and sends code 0 (boot) as soon as we connect.
    Answering with code 1 releases the start state; the guest then reports
    prepare / DEV0 / DEV1 / DEV2.

    ``guest_ip`` may carry a port ("host:port"): behind NAT the control
    channel is a forwarded port on the loopback.
    """
    host, port = split_endpoint(guest_ip, AGENTD_CONTROL_PORT)
    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
    except socket.timeout as exc:
        raise AgentdError(
            f"control connect to {guest_ip} timed out - another client (the "
            "eNSP client, or this project's own lab supervisor) may already "
            "hold the agentd control session",
            ProtocolErrorCode.CONTROL_DISCONNECTED) from exc
    except OSError as exc:
        raise AgentdError(f"control connect to {guest_ip}: {exc}",
                          ProtocolErrorCode.CONTROL_DISCONNECTED) from exc
    events: list[str] = []
    buf = b""
    try:
        deadline = time.time() + timeout
        while time.time() < deadline:
            while len(buf) < 44:
                try:
                    chunk = sock.recv(44 - len(buf))
                except socket.timeout as exc:
                    raise AgentdError(
                        f"no control frame from {guest_ip} within {timeout}s - "
                        "another client (the eNSP client) may already hold the "
                        "agentd control session",
                        ProtocolErrorCode.CONTROL_DISCONNECTED) from exc
                if not chunk:
                    raise AgentdError("control socket closed by the guest",
                                      ProtocolErrorCode.CONTROL_DISCONNECTED)
                buf += chunk
            frame, buf = buf[:44], buf[44:]
            code = struct.unpack(">I", frame[0:4])[0]
            events.append(CONTROL_CODES.get(code, f"code {code}"))
            if code == 0:
                sock.sendall(struct.pack(">I", 1) + frame[4:41] + b"\x00" * 3)
                events.append("host sent 1 (go)")
            if code in (8, 9):
                break
    finally:
        sock.close()
    return {"guest": guest_ip, "events": events}


# ------------------------------------------------------------- VM plumbing --

def pipe_path_for(vm_name: str) -> str:
    """The named pipe VirtualBox exposes for a device's COM2."""
    return f"\\\\.\\pipe\\{vm_name}-COM2"


def vbox_uart_mode(vm_name: str) -> str:
    """Read uartmode2 out of VBoxManage's machine-readable output."""
    import subprocess
    from . import vbox

    try:
        exe = vbox.vboxmanage_path()
    except Exception:  # noqa: BLE001
        return ""
    out = subprocess.run(
        [exe, "showvminfo", vm_name, "--machinereadable"],
        capture_output=True, text=True, timeout=60,
    ).stdout
    for line in out.splitlines():
        if line.startswith("uartmode2="):
            return line.split("=", 1)[1].strip('"')
    return ""
