# ensp-mcp

An MCP server for Huawei **eNSP** (Enterprise Network Simulation Platform).
It gives an agent three things eNSP does not expose on its own: the ability to
**author topologies as files**, the ability to **read and drive any running
device's console**, and the ability to **talk to the router itself** and get
its exact output as text.

Everything here was reverse-engineered against a real install — eNSP
`V1.3.00.100` with Oracle VirtualBox `7.2.18` on Windows 11. No eNSP SDK, no
undocumented DLL calls, no GUI automation: just the `.topo` format, the guest
agent's wire protocol, and the VirtualBox control interface eNSP already drives.

## What was reverse-engineered

### 1. The `.topo` format

A topology is XML. It declares `<?xml version="1.0" encoding="UNICODE" ?>` —
**and that declaration is a lie.** The file must be **UTF-8 without a BOM**.
All 40 example topologies shipped with eNSP 1.3.00.100 are UTF-8, as are the
files eNSP itself saves, and an older release (V1.2.00.390) is the same.

Get this wrong and eNSP shows **no error at all**: it loads the topology as
zero devices and the status bar reads `总数：0`. A UTF-16LE file — which is what
the `encoding="UNICODE"` attribute suggests, and what some third-party
generators emit — is silently discarded. This server wrote UTF-16 until that
was measured; `ensp_read_topology` now reports `encoding`, `has_bom` and
`loads_in_ensp` so the mistake is visible.

The `<topo>` element's `version` attribute is **optional** — plenty of shipped
examples have a bare `<topo>`. When present it is written to match the installed
eNSP (`ensp_status` reports it), falling back to `1.3.00.100`.

```xml
<?xml version="1.0" encoding="UNICODE" ?>
<topo version="1.3.00.100">
  <devices>
    <dev id="UUID" name="R1" poe="0" model="AR2220" settings="" system_mac=""
         com_port="2000" bootmode="0" cx="150.000000" cy="250.000000"
         edit_left="177" edit_top="304">
      <slot number="slot17" isMainBoard="1">
        <interface sztype="Ethernet" interfacename="GE" count="1" />
        <interface sztype="Ethernet" interfacename="GE" count="2" />
        <interface sztype="Serial" interfacename="Serial" count="2" />
      </slot>
      <slot isMainBoard="0" id="3" type="521" />
    </dev>
  </devices>
  <lines>
    <line srcDeviceID="UUID-A" destDeviceID="UUID-B">
      <interfacePair lineName="Copper" srcIndex="0" tarIndex="0" />
    </line>
  </lines>
  <shapes>…</shapes>
  <txttips>…</txttips>
</topo>
```

Coordinates are floats (`cx="150.000000"`); the inline-editor offsets
`edit_left`/`edit_top` are integers.

The one non-obvious rule: **`srcIndex`/`tarIndex` are indices into the device
model's flattened interface list**, in the order the `<interface>` elements
appear — not slot numbers, not port numbers on the silkscreen. `models.py`
carries that index space per model.

### 2. The device console is a TCP service, not a screen

This is the finding that matters, and it corrects an earlier conclusion in
this project (and in other write-ups of eNSP) that the console could only be
reached by screenshotting the VirtualBox screen.

**The VRP process runs inside the guest, and it serves a plain-text console on
guest TCP 40000.** On a live eNSP host the console connection shows up in
`netstat` as:

```
TCP  192.168.56.1:51442  192.168.56.2:40000  ESTABLISHED  <eNSP_VBoxServer>
```

so the eNSP client itself talks to the router over this socket. Connecting to
it directly returns the router's real output:

```
<Huawei>display interface brief
Interface                   PHY   Protocol InUti OutUti   inErrors  outErrors
Ethernet0/0/0               down  down        0%     0%          0          0
...
Ethernet0/0/8               down  down        0%     0%          0          0
NULL0                       up    up(s)       0%     0%          0          0
<Huawei>
```

That is exact text — no screenshots, no OCR, no window automation, and no
elevation. It also removes the character-drop and paging problems that make
screen-scraping unreliable.

**Reading policy: text only.** Device state is read over this socket and
nowhere else. The screen is never scraped, and the text console is never
allowed to fall back to it: if the console cannot be reached, or a command
does not come back, the call fails loudly (non-zero exit / `ok: false`)
instead of returning a picture or a boot banner. A freshly booted device
answers with `Press any key to get started`, and a single throw-away
newline is not enough to get past it — if that newline arrives before the
device reaches the banner it is lost, and the first command is then eaten as
the key press. The client therefore waits for a real prompt and verifies
that every command was echoed back before it reports success.

The VirtualBox virtual screen is a *different* thing: for an AR device it
shows the **Tiny Core Linux guest** (`Core Linux`, kernel `3.0.21-tinycore`,
hostname `box`) sitting at a login prompt, because the router runs in a
separate process on that same machine. The screen tools
(`ensp_console_screen` / `ensp_console_type` / ...) therefore drive the guest,
not the router — they are kept as **boot diagnostics** ("did the guest come
up?"), and they are not a way to read device state.

### 3. How the guest agent talks to the host

The guest boots Tiny Core Linux and runs `agentd static` (see
`/opt/bootlocal.sh` inside the device image). `agentd` is the piece that
negotiates with the host, and it uses four channels:

| # | Channel | Direction | Purpose |
| --- | --- | --- | --- |
| 1 | serial (`/dev/ttyS1` ↔ host COM2 pipe) | both | configuration handshake |
| 2 | control (`guest:56789`) | host → guest | start the VRP processes |
| 3 | media (`host:192.168.56.1:<port>`) | guest → host | the guest dials **back** to the host |
| 4 | console (`guest:40000`) | host → guest | the router's own VRP CLI |

**Channel 1 — the configuration handshake.** `agentd` writes a 4-byte
challenge `htonl(rand())` to the serial port and then blocks reading the
reply. The reply is 28 bytes followed by 27 bytes:

| Offset | Size | Meaning |
| --- | --- | --- |
| `A[0:4]` | 4 | the challenge, echoed verbatim (otherwise `Invalid key.`) |
| `A[4:6]` | 2 | media port, **network byte order** (the guest applies `ntohs`) |
| `A[8:12]` | 4 | the guest's own IP |
| `A[12:16]` | 4 | netmask (0 ⇒ the guest skips `SIOCSIFNETMASK`) |
| `A[16:26]` | 10 | device id, first 10 bytes |
| `B[0:27]` | 27 | device id, last 27 bytes — 37 bytes total, the "ssid" key |

The guest then configures `eth0` itself with
`ioctl(SIOCSIFADDR/SIOCSIFNETMASK/SIOCSIFFLAGS)` using the IP we supplied, and
runs `ip_test`/`ping_test`. **The only value that has to be correct is the
challenge**; everything else is ours to choose.

**Channel 2 — control.** The guest *listens* on TCP 56789 and speaks fixed
44-byte frames: `[u32 big-endian code][37-byte ssid][3 bytes padding]`.

| Code | Direction | Meaning |
| --- | --- | --- |
| 0 | guest → host | boot (carries the ssid) |
| 1 | host → guest | "go" — releases the start state |
| 2 / 3 | guest → host | prepare OK / failed |
| 4 / 5 | guest → host | DEV0 started / failed |
| 6 / 7 | guest → host | DEV1 started / failed |
| 8 / 9 | guest → host | DEV2 started / failed |

The socket must stay open for the life of the device: `agentd` registers
`atexit(power_off)` and joins its message thread, so closing the control
socket powers the whole guest off.

**Channel 3 — the media server.** This is the counter-intuitive one: the
guest **connects back to the host** on `192.168.56.1:<media port>`, where the
port is the one we handed over in `A[4:6]`. `send_ssid()` then pushes every
SysV message-queue item of type 7 as a 244-byte frame
(`[240 bytes payload][37-byte ssid at offset 178]`). With no listener the
guest logs *"Failed to connect to remote media server: Connection refused."*
and the SSID never reaches the host.

**Device images.** The router itself is three ELF binaries per device —
`dev0`, `dev1`, `dev2` — unpacked at boot from `dev_base_0/1/2` by `agentd`'s
`decompress()`. They are genuine Huawei VRP (the image contains
`hi3ms.huawei.com` endpoints and a GVRP stack). Their `resource.cfg` pins the
interface sockets to a fixed address; if that address is not the one the guest
actually owns, VRP exits with `Start port 0 fail` /
`VPORT_Hal_PortEnable failed!`. `scripts/patch_resource.py` rewrites it.

### 4. The channels' lifecycle

The four channels come up in the order the guest expects, and they are let go
again in the reverse:

| | Channel | Why it is there |
| --- | --- | --- |
| 1 | **media** | the guest dials back to it as soon as it has the handshake, so it has to be listening by then |
| 2 | **serial** | the handshake; the guest only listens on 56789 once it is done |
| 3 | **control** | it drives the guest's start-up |
| 4 | **console** | the VRP CLI, opened on demand |

The release order is the mirror image: the console goes first, then the
**control connection** — and closing the control connection is exactly what
makes the guest power itself off — and the host-side handles of the serial
pipe and the media server go last.

`src/ensp_mcp/channels.py` holds that order (`START_ORDER`, `RELEASE_ORDER`)
and the `ChannelSet` that enforces it: `add()` registers a channel, `open()`
takes them up in the start order, `close()` releases them in the release
order, `mark_open()` records a channel that a worker thread brought up, and
`errors` says what went wrong in the round. A `ChannelSet` belongs to **one
device**: releasing one guest's channels never touches another's, so a device
that fails to come up does not take the running devices with it. The
supervisor's restart path gives a failed device's handles back before it
power-cycles the machine, and the devices that are running keep theirs.

### 5. The console is a state machine

The console is the only way to read device state, and it has a small
protocol of its own: a prompt, the "press any key" banner, the echo of
every command, the `-- More --` pager, and the prompt again. That is a state
machine, and `src/ensp_mcp/console_state.py` makes it one:

| State | What it means |
| --- | --- |
| `disconnected` | no session |
| `waiting_for_prompt` | waiting for the device to show a prompt |
| `ready` | at a prompt, nothing in flight |
| `command_sent` | the command has been written |
| `awaiting_echo` | the command is out, the echo has not come back yet |
| `awaiting_prompt` | the echo came back, the prompt has not |
| `paged` | the device is waiting for a key to show the next page |
| `failed` | the session is broken |

So that every failure has one name and one error code:

| What happened | Code |
| --- | --- |
| the connection was refused or closed | `console_unreachable` |
| the prompt never came back | `console_timeout` |
| the prompt came, but the echo did not | `console_echo_missing` |

`ConsoleMachine(stream, *, label="", min_prompt_wait=6.0, wake_timeout=12.0,
attempts=3)` is the whole of it: `wake()` waits out the boot banner,
`execute()` runs one command and proves it ran, `run()` runs a list of them,
`drain()` reads and answers the pager, and `close()` gives the stream back.

The machine talks to a **stream** — `sendall` / `recv` / `settimeout` /
`close`, the surface a socket already has — and the transport that opens
that stream is injectable: `src/ensp_mcp/transport.py` holds the interface
and the default adapter, which is a plain TCP socket to the guest's port
40000. A test can therefore drive the whole protocol with an in-memory
stream and no hardware at all.

There is **no fallback**: a console that cannot be reached is an error, and
it is never answered with a screenshot. The screen code is not imported by
the state machine, and the text path cannot degrade into pixels.

## Operations

The runbook — prerequisites, a lab in five minutes, verifying with ping, and a
troubleshooting table — is [`docs/operations.md`](docs/operations.md).

## Install

Requires Python 3.10+ and Oracle VirtualBox. eNSP itself is only needed for the
runtime tools.

```bash
uv sync
uv run ensp-mcp          # the MCP server
uv run enspctl --help    # the command line
```

## `enspctl` — drive eNSP from the command line

The MCP server is for agents. `enspctl` is the same thing for your shell: it
authors topologies, brings a whole topology up as a **lab** (one VirtualBox
machine per device, cloned from eNSP's own device image), and talks to the
routers.

```console
$ enspctl topo create --spec spec.json -o lab.topo
wrote lab.topo (1767 bytes, utf-8)
  2 devices, 1 links, loads_in_ensp=True

$ enspctl lab create demo --topo lab.topo --root ./demo --with-vms
lab 'demo' created in ./demo
  R1         model=AR2220     vm=demo-R1   ip=192.168.56.101   pipe=\\.\pipe\enspctl-demo-R1
  R2         model=AR2220     vm=demo-R2   ip=192.168.56.102   pipe=\\.\pipe\enspctl-demo-R2
  demo-R1: linked clone from AR_Base/AR_Base_Link ...
  demo-R2: linked clone from AR_Base/AR_Base_Link ...

$ enspctl lab up --root ./demo
patching resource.cfg ...
  R1: 9 socket line(s) -> local 192.168.56.101, dest 192.168.56.1
  R2: 9 socket line(s) -> local 192.168.56.102, dest 192.168.56.1
preparing the guest agent drivers ...
starting machines ...
  demo-R1: starting
  demo-R2: starting
R1: control: <- boot
R1: control: -> 1 (go)
R1: control: <- prepare OK
R1: control: <- DEV0 started
...
  R1  started
  R2  started
lab is up; press Ctrl-C to stop the drivers

$ enspctl run R1 "display version" --root ./demo
=== display version
Huawei Versatile Routing Platform Software
VRP (R) software, Version 5.130 (AR200 V200R003C00)
...

$ enspctl lab status --root ./demo
lab demo  (./demo)
device     vm                    ip               state      agentd vrp
R1         demo-R1               192.168.56.101   running    yes    yes
R2         demo-R2               192.168.56.102   running    yes    yes

$ enspctl lab down --root ./demo
```

### Commands

| Command | Purpose |
| --- | --- |
| `enspctl topo create --spec s.json -o x.topo` | build a topology from a JSON spec |
| `enspctl topo read x.topo` | parse a topology into JSON |
| `enspctl topo validate --spec s.json` | check a spec |
| `enspctl lab create NAME --topo x.topo --root DIR` | create a lab (add `--with-vms` to clone the machines) |
| `enspctl lab up --root DIR` | patch, start and drive the whole lab |
| `enspctl lab up --root DIR --no-patch` | start without rewriting the guest images |
| `enspctl lab down --root DIR` | stop the machines |
| `enspctl lab status --root DIR` | show the devices and whether they answer |
| `enspctl lab patch --root DIR` | rewrite each device's `resource.cfg` |
| `enspctl lab destroy --root DIR` | stop and remove the machines |
| `enspctl dev list` | every eNSP guest on the host-only subnet |
| `enspctl dev exec R1 "display version"` | run VRP commands, get the exact text |
| `enspctl dev shell R1` | interactive VRP session |
| `enspctl run R1 "display version"` | shorthand for `dev exec` |
| `enspctl status` | the eNSP / VirtualBox environment |
| `enspctl models [category]` | the device model catalogue |
| `enspctl open [lab.topo]` | launch the eNSP application |
| `enspctl handshake 192.168.56.2` | run the agentd control handshake by hand |

That is the whole MCP surface except the guest-screen tools: `ensp_console_screen`,
`ensp_console_type`, `ensp_console_key` and `ensp_console_send_lines` stay on the MCP
server, because the screen is a bitmap of the guest's Linux console and must never be
used to read device state.

### What a lab does

A lab owns a directory with the topology, one VirtualBox machine per device
and a manifest. For every device it:

* clones eNSP's own `AR_Base` machine, so the guest really is an eNSP device
  (the difference disk carries `/dev/upload`: `agentd`, `resource.cfg`, the VRP
  binaries);
* puts it on the host-only segment and assigns it a free address;
* puts its COM2 UART in **client** mode, so VirtualBox dials a pipe server the
  lab runs — preferred over letting VirtualBox create the pipe, since the
  host then owns the instance and a guest that connects first cannot lock it
  out;
* rewrites `resource.cfg` so VRP's interface sockets point at the addresses
  the lab handed out — otherwise VRP exits with
  `VPORT_Hal_PortEnable failed!`. The rewrite is remembered next to the
  machine, so `lab up` does not pay for the (slow) image round trip twice, and
  the image keeps a stable name instead of growing a `-patched` suffix on
  every run. If a rewrite fails, `lab up` aborts instead of starting a lab
  whose guests cannot bind their sockets.

`lab up` then drives every guest the way the eNSP client would: the serial
handshake, the control frames, and the media server.

> The lab's machines are **not** the ones the eNSP application manages, and
> they do not appear in the eNSP canvas. `enspctl` is a parallel, scriptable
> path to the same devices.

### NAT mode, for when the host-only adapter is broken

A host-only NIC in VirtualBox needs an NDIS filter. Once that filter stops
working, **every machine with a host-only NIC refuses to start**:

```
VBoxManage.exe: error: Failed to open/create the internal network
'HostInterfaceNetworking-VirtualBox Host-Only Ethernet Adapter'
(VERR_INTNET_FLT_IF_NOT_FOUND)
```

`enspctl lab create ... --nic nat` puts the devices on VirtualBox's NAT
instead. Every service the host needs — the VRP console, the agentd control
channel and the per-interface traffic ports — is forwarded with `--natpf1` to a
port on the loopback, the guest's view of the host becomes the NAT gateway
alias `10.0.2.2`, and `resource.cfg`'s `dest:` is rewritten to match.

```console
$ enspctl lab create mux --topo lab.topo --root ./mux --nic nat \
      --subnet 10.0.2 --start-ip 101
$ enspctl lab up --root ./mux
  R1: 9 socket line(s) -> local 10.0.2.101, dest 10.0.2.2
  ...
  R1: started
$ enspctl run R1 "display version" --root ./mux
```

The price: the guest **hard-codes** `192.168.56.1` (the host address of the
media server and of the interface traffic), so the media channel does not work
behind NAT. The devices boot, stay up and answer on the text console, but the
layer-2 traffic between two devices still does not come up.

### Pushing a whole configuration

```console
$ enspctl run SW1 --file examples/mux-vlan/mux-vlan-sw1.cfg --root ./mux
```

`--file` takes one command per line; blank lines and lines starting with `#`
are skipped.

### Launch it from the project's own venv, not from `uvx`

`uvx --from <dir> <entrypoint>` looks like the obvious way to run this, and it
works — until you edit the source. `uv` builds a wheel, caches it under
`%LOCALAPPDATA%\uv\cache\archive-v0\<hash>\Lib\site-packages\ensp_mcp\`, and
**reuses that cached build as long as the version number is unchanged**. Editing
a module has no effect on a `uvx`-launched server, which is a genuinely
confusing failure: the process restarts, yet keeps running the old code.

The venv is an editable install, so pointing the client straight at it picks up
source changes immediately:

```yaml
- insert:
    - id: mcp-ensp
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: ensp
        transport: stdio
        command: '<clone>\.venv\Scripts\python.exe'
        args: ['-m', 'ensp_mcp']
        toolCallTimeoutMs: 120000
        failOnStartupError: false
        reconnect:
          enabled: true
          maxAttempts: 10
```

Replace `<clone>` with the checkout path. Any console script that runs the same
interpreter works too — for example `uv pip install -e .` plus
`<clone>\.venv\Scripts\ensp-mcp.exe`.

If you do prefer `uvx`, add `--refresh` so each launch rebuilds.

DSH applies `cordis.patch.yml` with `patchReload: live`, so this block takes
effect without restarting the web server.

## Tools

Every tool is described **once**, in `src/ensp_mcp/registry.py`. The registry
is copied into each tool's MCP metadata (`meta.requires`, `meta.error_codes`)
and handed out whole by `ensp_tool_registry`, so the documentation, the
metadata and the code cannot drift apart.

Every failing call answers with the same shape:

```jsonc
{
  "ok": false,
  "error_code": "console_held_by_ensp_client",
  "error": "the eNSP client holds this device's console session (...)",
  "hint": "Quit the eNSP client (closing the console tab is not enough ...)",
  "action": { "kind": "stop_process", "processes": ["ensp_vboxserver.exe"] }
}
```

`error_code` is the stable part; `hint` says what to do about it and `action`
is the structured thing to do, when there is one.

**Topology (offline, no eNSP required)**

| Tool | Purpose |
| --- | --- |
| `ensp_list_models` | device catalogue with interface index order |
| `ensp_create_topology` | spec → `.topo` file |
| `ensp_read_topology` | `.topo` → structured JSON |
| `ensp_validate_topology` | check a spec, warn about missing device images |
| `ensp_open_topology` | launch the eNSP GUI on a file |

**Runtime**

| Tool | Purpose |
| --- | --- |
| `ensp_status` | is eNSP/VirtualBox present, what is running, who holds which console |
| `ensp_list_devices` | device VMs and their console channels |

**Lifecycle**

| Tool | Purpose |
| --- | --- |
| `ensp_start_devices` | start device machines, or a lab's supervisor |
| `ensp_stop_devices` | stop device machines, or a lab's supervisor |

**Capture**

| Tool | Purpose |
| --- | --- |
| `ensp_capture` | capture packets and read the IP headers back out (DSCP, protocol, flows) |

**Console — the real VRP CLI**

| Tool | Purpose |
| --- | --- |
| `ensp_vrp_list_devices` | find the devices on the host-only subnet, their ports and who holds their console |
| `ensp_vrp_command` | run VRP commands, get the router's **exact text** back |
| `ensp_vrp_agent_handshake` | run the guest agentd control handshake and report what the device says |

**Console — the VirtualBox screen (diagnostic only)**

| Tool | Purpose |
| --- | --- |
| `ensp_console_screen` | capture the guest's screen; returns the PNG |
| `ensp_console_type` | type text (+ optional Enter) |
| `ensp_console_key` | send a named key (`ctrl-z`, arrows, `F1`…) |
| `ensp_console_send_lines` | send a configuration block, one line at a time |

**Meta**

| Tool | Purpose |
| --- | --- |
| `ensp_tool_registry` | every tool, its preconditions and the errors it can raise |

These drive the *guest's* Linux console, not the router. They are here to
answer "did the device boot?", and they are **not** a way to read device
state: the screen is a bitmap, and this project does not OCR it. Use
`ensp_vrp_command` for anything that talks to the router — it returns exact
text, it does not drop characters, and it is not affected by the paging
prompt.

```jsonc
// ensp_vrp_command(guest_ip="192.168.56.101", commands=["display version"])
{
  "ok": true,
  "output": "=== display version\nHuawei Versatile Routing Platform Software\n\
             VRP (R) software, Version 5.130 (AR200 V200R003C00)\n..."
}
```

### The console is one client at a time

The VRP console serves **one** client. The eNSP client opens a session for
every device whose CLI tab is open and keeps it for as long as eNSP runs —
closing the console tab does not release it, only quitting eNSP does.

Measured on a four-device lab: the sessions are there from the moment the
devices start, not only when a tab is opened — `4x 192.168.56.1:<eph> ->
192.168.56.x:40000` and `4x :56789`, all owned by `eNSP_VBoxServer.exe`.

`ensp_vrp_command` therefore looks at the host's TCP table *before* it
connects. If the eNSP client holds the console, the call does not wait out a
timeout it cannot win; it says so, and names the process:

```jsonc
{
  "ok": false,
  "error_code": "console_held_by_ensp_client",
  "error": "the eNSP client holds this device's console session (ensp_vboxserver.exe)",
  "hint": "Quit the eNSP client (closing the console tab is not enough - the socket stays open until eNSP exits), or run the command through the eNSP console tab instead.",
  "action": { "kind": "stop_process", "processes": ["ensp_vboxserver.exe"] }
}
```

`ensp_vrp_list_devices` reports the same thing per device, and `ensp_status`
reports it for every device at once.

### Two ways to run a device

This is the one thing to understand before driving a lab from here.

| | a device of the eNSP GUI | a device of a lab of this project |
| --- | --- | --- |
| started by | the eNSP client | `ensp_start_devices(lab_root=…)` |
| gets its address from | the eNSP client, over a serial handshake | the supervisor, over the same handshake |
| machine name | `AR_Clone_<ssid>` — **not** the device's name | the device's own name |
| console held by | the eNSP client, from the moment it starts | nobody |
| this server can drive it | **no** | **yes** |

So a device of the eNSP GUI is out of reach for this server: the client owns
the machine, names it after the device's ssid, hands the guest its address,
and keeps the console session. `ensp_start_devices` says exactly that rather
than "no such machine":

```jsonc
{
  "ok": false,
  "devices": [
    { "device": "AR1", "ok": false,
      "error_code": "device_needs_ensp_client",
      "error": "'AR1' is a device of the eNSP GUI, and the eNSP client owns its machine",
      "action": { "kind": "use_lab_mode", "detail": "ensp_start_devices(lab_root=...)" } }
  ]
}
```

Pass `topo_path` and the call can tell that case from a typo: a name that is
a device of the given topology is an eNSP device, and any other unknown name
is simply unknown.

A lab of this project is the other way round. `enspctl lab create` writes the
lab, `ensp_start_devices(lab_root=…)` brings it up, and the eNSP client is
not involved at all — so the console is free and `ensp_vrp_command` works:

```jsonc
// ensp_start_devices(lab_root="D:\\work\\ensp-guest\\demo\\lab9")
{ "ok": true, "mode": "lab", "ready": true,
  "devices": [ { "device": "R1", "vm": "link-R1", "ip": "192.168.56.101",
                 "state": "running", "agentd": true, "vrp": true } ] }
```

### Starting a whole topology with one command

An eNSP topology file is enough to start it. The topology carries the
device names, their **ssids** (the `id` attribute of each `<dev>`) and the
links between them, so a lab can be made from the file and brought up
without the eNSP client ever seeing it:

```sh
enspctl lab up --root D:\work\lab13 --topo D:\work\lab13.topo
```

```jsonc
// ensp_start_devices(topo_path="D:\\work\\lab13.topo", lab_root="D:\\work\\lab13")
{ "ok": true, "mode": "lab", "ready": true,
  "created_from_topology": "D:\\work\\lab13\\lab.topo",
  "devices": [ { "device": "AR1", "vm": "lab13-AR1", "ip": "192.168.56.101",
                 "state": "running", "agentd": true, "vrp": true } ] }
```

### The devices the eNSP client would have made

`--like-ensp` gives the lab's devices the identity the eNSP client gives
them: the first address is `.2` and counts up, the machine is called
`AR_Clone_<ssid>` and the serial pipe is the client's own
`\\.\pipe\<ssid>`. Only the host side differs — this project's supervisor
instead of `eNSP_VBoxServer` — so the devices answer on the addresses the
rest of the lab already expects, and their consoles are free.

```sh
enspctl lab up --root D:\work\lab13 --topo D:\work\lab13.topo --like-ensp
```

```
device  vm                                     ip              state    agentd  vrp
AR1     AR_Clone_55F15F0C-1E04-41C3-85E6-…    192.168.56.2   running  yes     yes
AR2     AR_Clone_1C27E9CD-091D-40EC-9E23-…    192.168.56.3   running  yes     yes
AR3     AR_Clone_07DC455E-1E3D-46BB-88B4-…    192.168.56.4   running  yes     yes
AR4     AR_Clone_323243D0-E2F2-4FDE-A6F7-…    192.168.56.5   running  yes     yes
```

The eNSP client's own devices cannot be started this way, and that is not a
shortcoming of this project: the client is the only thing that can put a
device into `eNSP_VBoxServer`'s device table, and the command channel
answers `device id not in the table` (status 45) for anything else. What
this lab does is make the *same* device without the client — same name,
same ssid, same address, same board, same links — and then leave its
console free.

The devices keep the names the topology gives them, so `AR1` is `AR1` here
too — and because the eNSP client is not involved, their consoles are free
and this server can drive them.

### The ports that carry no link have to be shut down

A port with no peer keeps its link trying to come up, and the device
announces it on the console:

```
Nov  7 2026 17:30:09 Huawei %%01IFPDT/4/IF_STATE(l)[44]:Interface GigabitEthernet0/0/2 has turned into UP state.
Nov  7 2026 17:30:09 Huawei %%01IFPDT/4/IF_STATE(l)[45]:Interface GigabitEthernet0/0/2 has turned into DOWN state.
```

That noise lands in the middle of the command that is being typed, and the
router then reads half of it and answers *"Unrecognized command found at '^'
position"* — which looks like the caller mistyped the command. `shutdown` on
the unused ports ends it; `ensp_prepare_lab` does it for every device of a
lab and reports which ports it shut.

```jsonc
// ensp_prepare_lab(lab_root="D:\\work\\lab13-cmd")
{ "ok": true,
  "devices": [ { "device": "AR1", "ip": "192.168.56.101",
                 "shut": ["GigabitEthernet0/0/1", "GigabitEthernet0/0/2"] } ] }
```

The board is written as well: the guest's `resource.cfg` gets the model's
ports and its `device_type`, so an AR2220 presents its three GE ports
(`GigabitEthernet0/0/0`…) instead of the AR201's nine that the image
happens to ship with. The numbers come from eNSP's own template, which it
writes per device to
`%LOCALAPPDATA%\eNSP\ConsoleServer\resource\<ssid>\resource.cfg`:

```
device_type = 3
interface[0..2]  port_name:GigabitEthernet  encap_flag:5 engine_type:1 port_type:1 mod_id:1
interface[3..4]  port_name:Serial           encap_flag:0 engine_type:0 port_type:9 mod_id:3
```

`ensp_list_devices` marks every machine with `managed_by` (`ensp` or
`local`), so the two kinds can be told apart at a glance.

### Capture, and what it needs

`ensp_capture` takes a capture and reads the **IP header** back out of it:
source, destination, protocol and the DSCP. That is the evidence a QoS
report needs — the DSCP on the wire, not the router's own opinion of it.

The Windows backend is `pktmon`, which talks to the PktMon kernel driver
and therefore needs an **elevated process**. Unelevated it answers
*"cannot communicate with the PktMon driver. Access is denied."* The tool
reports that as `error_code: capture_requires_elevation` rather than
capturing nothing; `elevate=true` retries the capture in a helper started
through the shell's `runas` verb.

```jsonc
// ensp_capture(duration=10)
{
  "ok": true,
  "backend": "pktmon",
  "file": "D:\\work\\ensp-capture.pcapng",
  "summary": {
    "ipv4_packets": 412,
    "dscp_distribution": [
      { "dscp": 46, "name": "EF", "count": 208, "share": "50.5%" },
      { "dscp": 0,  "name": "BE", "count": 204, "share": "49.5%" }
    ]
  }
}
```

### Driving a device without the eNSP client

`scripts/host_side.py` replaces the eNSP client for one device: it is the
pipe server, the media server and the control client in one process.

```bash
# the device's UART must point at a pipe we create (see evidence/agentd-protocol.md)
VBoxManage startvm MYR2 --type headless
python scripts/host_side.py --pipe '\\.\pipe\MYR2-COM2' --guest-ip 192.168.56.101
python scripts/vrp_cli.py --guest 192.168.56.101 display version
```

`scripts/patch_resource.py` rewrites a guest's `resource.cfg` so VRP's
interface sockets point at an address the guest actually owns — without it
VRP exits with `VPORT_Hal_PortEnable failed!`.

### The guest's payload format

The device software in `/dev/upload/dev_base_0|1|2` is **not** compressed:
the guest's `agentd` decrypts it with a plain XOR against a 4096-byte key
that lives in agentd's `.data` section (the key restarts at the beginning of
every 4096-byte block). `scripts/pack_payload.py` takes the key straight out
of an `agentd` binary and encrypts or decrypts a payload file with it — a
round trip is byte-identical, which is how the format was confirmed.

```bash
python scripts/pack_payload.py key path/to/agentd
python scripts/pack_payload.py decrypt dev_base_2 dev2 --agentd path/to/agentd
file dev2      # ELF 32-bit LSB executable, Intel i386
```

### A worked example

```console
$ python scripts/vrp_cli.py --list
192.168.56.2
192.168.56.3
192.168.56.4
192.168.56.5
192.168.56.101

$ python scripts/vrp_cli.py --guest 192.168.56.101 'display version' 'display clock'
=== display version
display version

Huawei Versatile Routing Platform Software

VRP (R) software, Version 5.130 (AR200 V200R003C00)

Copyright (C) 2011-2012 HUAWEI TECH CO., LTD

Huawei AR201 Router uptime is 0 week, 0 day, 0 hour, 1 minute
...
<Huawei>
=== display clock
display clock

2026-10-20 20:51:22

Tuesday

Time Zone(China-Standard-Time) : UTC-08:00

<Huawei>
```

## Error codes

`src/ensp_mcp/errors.py` holds one vocabulary for the faults of the guest
protocol.  The tools used to answer a failure with a free-text sentence and,
in the MCP tools, with an `error_code` that says *what the caller was doing*
(`topo_invalid`, `console_no_echo`, `device_unreachable`).  That says nothing
about *what went wrong between the host and the guest*, and the same fault
reached the caller under different names depending on which tool noticed it
first.

A protocol code names the fault itself, so the same failure carries the same
code wherever it is caught:

| Code | What happened |
| --- | --- |
| `handshake_challenge_mismatch` | the serial handshake did not go through: the challenge was not echoed back verbatim (the guest answers "Invalid key.") or never arrived |
| `control_disconnected` | the control channel (guest TCP 56789) is gone - the guest closed it, or it never answered on it |
| `media_callback_timeout` | the guest never called the media server back, or the call did not come in time |
| `console_unreachable` | the VRP console (guest TCP 40000) could not be reached at all |
| `console_echo_missing` | the console took the connection but never echoed the command, so the command cannot be shown to have run |
| `console_timeout` | the console was reached, but the answer did not arrive in time |
| `topo_invalid_encoding` | the topology file is not UTF-8 without a BOM - eNSP reads such a file as zero devices, with no error at all |
| `topo_index_out_of_range` | the topology asks for an interface the device model does not have |

### How they reach the caller

The code is a **second** field, next to the one that was already there.  The
tool-level `error_code` does not change, so a caller that switches on it keeps
working:

```json
{
  "ok": false,
  "error_code": "device_unreachable",
  "protocol_code": "console_unreachable",
  "error": "cannot reach VRP console at 192.168.56.2:40000 after 4 attempts: ...",
  "hint": "The device did not answer on its console port. ..."
}
```

On the command line the code comes first:

```console
$ enspctl run R1 "display version"
error: [console_echo_missing] command 'display version' was not executed by 192.168.56.2 ...
```

`ensp_tool_registry` lists the protocol codes each tool can report, so an
agent can check them before it calls.

### Backward compatibility

The exception classes that already existed are **not** removed and **not**
renamed.  They now inherit `ProtocolError` *in addition to* the base class
they had, so `except RuntimeError` and `except ValueError` still catch them
and `str(exc)` still says what it said before:

```python
class AgentdError(ProtocolError, RuntimeError): ...
class TopoError(ProtocolError, ValueError): ...
```

An exception carries a code only when the fault really is one of the eight.
Everything else keeps `code = None` and is reported exactly as before.

## Verification

Three suites, all green:

| Suite | What it covers |
| --- | --- |
| `tests/smoke.py` | module level: catalogue, `.topo` build/write/read round-trip, validation failures, parsing a real eNSP-authored topology, VirtualBox inventory, screenshot, keyboard injection |
| `tests/test_console_text.py` | the text console: the boot banner must not swallow a command, a command that did not run must fail loudly, and the text path must never touch the screen code |
| `tests/mcp_client.py` | drives the server over JSON-RPC stdio like an agent does: `initialize`, `tools/list`, then calls **every** tool and checks the results |

The rest of `tests/` is pytest-native and is collected by `pytest` itself:
`test_console_state.py` drives the console state machine with an in-memory
stream, `test_channels.py` pins the channels' start and release order,
`test_error_codes.py` pins the error codes, and `test_repo_encoding.py` pins
the encoding check. `tests/test_suites.py` runs the three script-style
suites above as subprocesses and turns their output into pytest results.

`mcp_client.py` is the real acceptance test — it asserts the server advertises all
18 tools, that the registry and `tools/list` agree, that every tool carries
the registry's own metadata, and that `ensp_console_screen` comes back as
`content types=['text', 'image']` with `mimeType: image/png`.

The tools were then exercised through the DSH harness itself, where they register
as `mcp__ensp__*`:

* `ensp_status` → reports `VBoxManage`, the eNSP client path, running device VMs;
* `ensp_list_devices` → `R1`, with `vrdp_port: 3389` and
  `serial_pipe_is_console: false`;
* `ensp_list_models` → 41 models with per-index interface lists;
* `ensp_create_topology` → wrote a 6,274-byte UTF-16LE topology;
* `ensp_read_topology` → read it back, resolving `"GE0/0/1"` to index 1;
* `ensp_validate_topology` → warned that `CE6800` needs an external image;
* `ensp_open_topology` → rejected a missing path before spawning anything;
* `ensp_console_screen` → returned the live 720x400 screen of a running AR clone;
* `ensp_console_type` / `ensp_console_key` / `ensp_console_send_lines` → the
  typed text appeared on the guest's screen (`box login: mcp`).

Three bugs were found and fixed, and the third is the instructive one:

1. **Port numbering.** eNSP numbers ports continuously across the `<interface>`
   elements that declare them, so AR2220's "GE x1" followed by "GE x2" is
   GE0/0/0, GE0/0/1, GE0/0/2. Numbering each group from zero produced a duplicate
   GE0/0/0 and shifted every link index after it.
2. **`ensp_processes` matched itself.** The server runs as `ensp-mcp.exe`, so a
   *prefix* match on `"ensp"` made `ensp_status` report `ensp_running: true` with
   eNSP closed. It now matches exact process names.
3. **Wrong file encoding.** The writer emitted UTF-16LE, copying a third-party
   generator instead of reading what eNSP produces. eNSP accepted the file
   silently and showed zero devices. Caught by opening a generated topology in
   eNSP on a second machine — the one thing the automated suites could not do,
   because eNSP requires elevation and refuses injected input from an
   unelevated process. The suites now assert the absence of a BOM, and
   `ensp_read_topology` reports `loads_in_ensp`.

The lesson worth keeping: the test suites verified structure, round-tripping and
the MCP protocol, but never that eNSP *accepted* a generated file. Format
conformance is not the same as the consumer accepting the output.

## Continuous integration

`.github/workflows/ci.yml` runs on every push to `main` and on every pull
request. It needs nothing but the repository itself: no eNSP installation, no
VirtualBox, no running device, no network access beyond the Python packages.
The package imports `kernel32` at module level (`agentd.py`), so the workflow
runs on `windows-latest`.

```console
$ uv sync --frozen          # the dev group brings pytest
$ uv run pytest             # every suite
$ uv run python scripts/check_encoding.py
```

The suites in `tests/` are standalone programs, not pytest modules: they print
`[PASS]` / `[FAIL]` / `[SKIP]` lines and exit non-zero when something failed.
`tests/test_suites.py` runs them as subprocesses and translates their output
into pytest results - a suite whose environment is missing is **skipped**, a
check that is **known to fail** is an xfail (strict: the day the defect is
gone, the suite goes red until the marker is taken out of the table), and
anything else is a **failure**.

### The encoding check

`scripts/check_encoding.py` checks that every `.py`, `.md`, `.toml`, `.yml`,
`.yaml`, `.json`, `.topo` and `.lock` file in the repository is valid UTF-8 and
carries no BOM. It looks at the bytes and parses nothing.

A BOM is worth catching: eNSP reads a `.topo` that carries one as a file with
**zero devices** and no error at all - the same silent failure as the UTF-16
writer described above. `src/ensp_mcp/supervise.py` did have one.

The check also reports **U+FFFD**, the replacement character. It is valid
UTF-8, so it slips through a decoder that guessed the wrong codec - and the
file still reads fine, so nobody notices that a character was lost. Where a
person wrote the text it is nearly always damage; a `.topo` or a file under
`evidence/` may carry one on purpose, so those are exempt
(`REPLACEMENT_CHAR_EXEMPT_EXTENSIONS` and `REPLACEMENT_CHAR_EXEMPT_DIRS` in the
script).

## Known limitations

* **The screen tools are diagnostic only.** `ensp_console_screen` is a bitmap
  of the guest's Linux console and `ensp_console_type` types into that
  console, so they drop characters and give no text back. They are never used
  to read device state and never act as a fallback for the text console —
  use `ensp_vrp_command` instead, it returns exact text.
* **The VRP console serves one client at a time.** When the eNSP client is
  driving a device it holds that device's console session, and a second
  client connects but receives nothing. The tools report that rather than
  hanging.
* **Devices whose images are absent.** `NE40E`, `NE5000E`, `NE9000`, `CE6800`,
  `CE12800`, `CX` and `USG6000V` need an external image that the eNSP installer
  does not ship (`CE.img`, `NE40E.img`, `vfw_usg.vdi`…). Topologies using them
  are valid but those devices cannot start until the image is imported.
* **Windows-oriented.** Discovery uses the Windows registry and `tasklist`; the
  topology tools are portable.

## Provenance

All measurements were taken on a real installation.

* [`evidence/agentd-protocol.md`](evidence/agentd-protocol.md) — the guest
  agent's four channels, recovered by disassembling the guest's `agentd`
  binary and confirmed against a live guest. (The binary itself is a vendor
  file from the eNSP image and is not redistributed; the notes give its
  SHA-256 and where to extract it.)
* [`evidence/boot_capture.log`](evidence/boot_capture.log), produced by
  [`evidence/capture_boot.py`](evidence/capture_boot.py) — the serial pipe
  captured from the moment the VM is powered on.
* [`evidence/console-*.png`](evidence/) — the guest's virtual screen.
* [`evidence/host-cmd-channel.md`](evidence/host-cmd-channel.md) — the host
  component the eNSP client drives (`eNSP_VBoxServer.exe`): where it reads its
  configuration, the events it waits for, and the fixed-size UDP datagrams it
  exchanges. Not used by `ensp-mcp`; it documents what a GUI-free replacement
  would have to reproduce.

MIT.
