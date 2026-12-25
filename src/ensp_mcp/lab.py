"""Turn a topology into a running lab.

A *lab* is a directory that owns everything needed to run a topology without
the eNSP client:

    <lab>/
      lab.json          the lab's manifest (devices, IPs, ports, VM names)
      lab.topo          the topology itself
      vms/<name>/       one VirtualBox machine per device

For each device the lab owns a VirtualBox VM that is:

* cloned from eNSP's own device image, so the guest really is an eNSP device;
* given a host-only NIC on the 192.168.56.0/24 segment, with the lab
  assigning each device a free address;
* given a COM2 host pipe in **client** mode, so VirtualBox dials the
  host-side pipe server we run (see ``agentd``: preferred, not required -- a
  VBox-created pipe opens ``O_RDWR`` while its instance is free, but with
  client mode the host owns the instance and its security descriptor, so a
  guest that connects first cannot lock it out);
* given a ``resource.cfg`` whose interface sockets point at the addresses the
  lab actually handed out -- otherwise VRP exits with
  ``VPORT_Hal_PortEnable failed!``.

The lab is deliberately independent of the eNSP application: it can be brought
up next to a running eNSP, or on its own.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import agentd, topo, vbox
from .errors import ProtocolError, ProtocolErrorCode

DEFAULT_SUBNET = "192.168.56"
DEFAULT_HOST_IP = "192.168.56.1"
DEFAULT_BASE_IP = 101

#: the address the eNSP client gives the first device of a topology; it
#: counts up from there for the rest of the devices
ENSP_FIRST_IP = 2
DEFAULT_MEDIA_PORT = 20002

#: NAT mode.  The guest sits behind VirtualBox's NAT engine, the host reaches
#: it through forwarded ports on the loopback, and the guest's view of the
#: host is the NAT gateway alias.
#:
#: NAT mode exists because the host-only adapter needs a working VirtualBox
#: NDIS filter: without it VirtualBox refuses to start a machine with
#: "Failed to open/create the internal network ... (VERR_INTNET_FLT_IF_NOT_FOUND)".
#: NAT needs no filter, so it works on a host where the filter is broken.
NAT_GATEWAY_IP = "10.0.2.2"
NAT_HOST_IP = "127.0.0.1"
NAT_SUBNET = "10.0.2"
NAT_BASE_IP = 101
DEFAULT_PIPE_PREFIX = "enspctl"
#: the guest's own ports: interface n sends its traffic from 10000 + n
LOCAL_PORT_BASE = 10000
#: the host port a device's interface n sends to: one port per
#: (device, interface), so the peer can tell the interfaces apart
INTERFACE_PORT_BASE = 30000
INTERFACES_PER_DEVICE = 16

# eNSP's own AR device image, used as the base disk for new device VMs.
# The install keeps a base disk plus a *difference* disk; the difference disk
# is the one that actually carries the guest's /dev/upload contents (agentd,
# resource.cfg, the VRP binaries).
#
# `clonevm` can only clone a registered *machine*, never a bare disk file, so
# the base is cloned as the machine "AR_Base" -- that keeps the whole disk
# chain (base + difference) intact.
AR_MACHINE_CANDIDATES = ["AR_Base"]
AR_IMAGE_CANDIDATES = [
    Path(r"C:\Program Files\Huawei\eNSP\VBoxServer\AR_Base\AR_Base.vdi"),
    Path(r"C:\Program Files\Huawei\eNSP\vboxserver\devices\AR\AR\AR_Base.vdi"),
]


def _board_state(board: "object | None") -> dict | None:
    """The board description as it is remembered in the patch marker."""
    if board is None:
        return None
    return {
        "device_type": getattr(board, "device_type", None),
        "groups": [[g.name, g.count, g.encap_flag, g.engine_type,
                    g.port_type, g.mod_id] for g in getattr(board, "groups", ())],
    }


def _difference_disk(base: Path) -> Path:
    """Find the difference disk that sits on top of the base image.

    Cloning the base image alone would give a guest with no /dev/upload
    contents at all - no agentd, no resource.cfg, no VRP binaries.
    """
    snap_dir = base.parent / "Snapshots"
    if snap_dir.is_dir():
        diffs = sorted(snap_dir.glob("*.vdi"), key=lambda p: p.stat().st_size)
        if diffs:
            return diffs[0]
    return base


class LabError(ProtocolError, RuntimeError):
    """Raised when a lab operation cannot be completed."""


@dataclass
class LabDevice:
    name: str
    model: str
    vm: str
    ip: str
    pipe: str
    media_port: int
    device_id: str
    com_port: int = 0
    #: host side port of the forwarded VRP console (NAT mode); 0 = the
    #: guest's own address and port are used
    console_port: int = 0
    #: host side port of the forwarded agentd control channel (NAT mode)
    agent_port: int = 0


@dataclass
class Lab:
    name: str
    root: Path
    topo_path: Path
    devices: list[LabDevice] = field(default_factory=list)
    subnet: str = DEFAULT_SUBNET
    host_ip: str = DEFAULT_HOST_IP
    #: how the guests are attached to the host: "hostonly" or "nat"
    nic_mode: str = "hostonly"
    #: the topology's links: {"a": name, "b": name, "a_port": int, "b_port": int}
    links: list[dict] = field(default_factory=list)

    @property
    def nat(self) -> bool:
        return self.nic_mode == "nat"

    @property
    def guest_host_ip(self) -> str:
        """The address the *guest* uses to reach the host.

        With a host-only NIC that is the host itself; behind NAT the guest
        only knows the NAT gateway alias.
        """
        return NAT_GATEWAY_IP if self.nat else self.host_ip

    @property
    def bind_host(self) -> str:
        """The address the host binds its sockets to."""
        return "0.0.0.0" if self.nat else self.host_ip

    def host_side_addr(self, guest_ip: str) -> str:
        """The address the host uses to reach a guest."""
        return NAT_HOST_IP if self.nat else guest_ip

    def console_endpoint(self, dev: LabDevice) -> str:
        """``host:port`` of the device's VRP console, as the host sees it."""
        if self.nat:
            port = dev.console_port or (40000 + self.device_index(dev))
            return f"{NAT_HOST_IP}:{port}"
        return f"{dev.ip}:40000"

    def agent_endpoint(self, dev: LabDevice) -> str:
        """``host:port`` of the device's agentd control channel."""
        if self.nat:
            port = dev.agent_port or (56789 + self.device_index(dev))
            return f"{NAT_HOST_IP}:{port}"
        return f"{dev.ip}:56789"

    def local_endpoint(self, dev: LabDevice, iface: int) -> tuple[str, int]:
        """Where the host delivers the traffic of ``dev``'s interface.

        The guest sends the traffic of interface *n* from its local port
        ``10000 + n``; the host has to hand it to the peer device on the
        matching local port.
        """
        if self.nat:
            block = self.device_index(dev) * INTERFACES_PER_DEVICE
            return NAT_HOST_IP, LOCAL_PORT_BASE + block + iface
        return dev.ip, LOCAL_PORT_BASE + iface

    # ------------------------------------------------------------------ io --
    @property
    def manifest(self) -> Path:
        return self.root / "lab.json"

    def save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        data = {
            "name": self.name,
            "subnet": self.subnet,
            "host_ip": self.host_ip,
            "nic_mode": self.nic_mode,
            "topo": self.topo_path.name,
            "devices": [asdict(d) for d in self.devices],
            "links": self.links,
        }
        self.manifest.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    @classmethod
    def load(cls, root: str | Path) -> "Lab":
        root = Path(root)
        mf = root / "lab.json"
        if not mf.is_file():
            raise LabError(f"no lab.json in {root} - not a lab directory")
        data = json.loads(mf.read_text(encoding="utf-8"))
        devs = [LabDevice(**d) for d in data.get("devices", [])]
        return cls(
            name=data.get("name", root.name),
            root=root,
            topo_path=root / data.get("topo", "lab.topo"),
            devices=devs,
            subnet=data.get("subnet", DEFAULT_SUBNET),
            host_ip=data.get("host_ip", DEFAULT_HOST_IP),
            nic_mode=data.get("nic_mode", "hostonly"),
            links=list(data.get("links", [])),
        )

    def device(self, name: str) -> LabDevice:
        for d in self.devices:
            if d.name == name or d.vm == name:
                return d
        raise LabError(f"no device named {name!r} in lab {self.name!r}")

    def peers(self, dev: LabDevice) -> dict[int, tuple[str, int]]:
        """Where the traffic of each of ``dev``'s interfaces has to go.

        The guest sends the traffic of interface *n* from its local port
        ``10000 + n`` to the host; the host has to forward it to the peer
        device's local port for the interface the link connects.
        """
        return {i: (ip, port) for i, (ip, port, _ssid) in self.peer_links(dev).items()}

    def peer_links(self, dev: LabDevice) -> dict[int, tuple[str, int, str]]:
        """Like :meth:`peers`, but with the peer's ssid.

        The guest addresses its peer by the peer's ssid: the agent puts the
        traffic into the message queue that is named after the receiver, and
        the host routes the frames by the ssid they carry.  A device that is
        never told the ssid of its peer cannot address it at all - the
        interface comes up but nothing is ever delivered.
        """
        out: dict[int, tuple[str, int, str]] = {}
        for link in self.links:
            a, b = link.get("a"), link.get("b")
            # The panel port (a_port/b_port) is the topology's numbering; the
            # guest port (a_guest_port/b_guest_port) is the VPORT index
            # inside the device image.  The eNSP client makes them the same
            # number, because it writes the guest's port list from the model
            # in panel order; a guest whose board does not match the model
            # needs the override, and without it the frames are delivered to
            # a port the address is not on.
            if a == dev.name:
                other = b
                mine = link.get("a_guest_port")
                theirs = link.get("b_guest_port")
                if mine is None:
                    mine = link.get("a_port")
                if theirs is None:
                    theirs = link.get("b_port")
            elif b == dev.name:
                other = a
                mine = link.get("b_guest_port")
                theirs = link.get("a_guest_port")
                if mine is None:
                    mine = link.get("b_port")
                if theirs is None:
                    theirs = link.get("a_port")
            else:
                continue
            if other is None or mine is None or theirs is None:
                continue
            try:
                peer = self.device(other)
            except LabError:
                continue
            addr, port = self.local_endpoint(peer, int(theirs))
            out[int(mine)] = (addr, port, peer.device_id)
        return out

    def device_index(self, dev: LabDevice) -> int:
        for i, d in enumerate(self.devices):
            if d.name == dev.name:
                return i
        return 0

    def interface_ports(self, dev: LabDevice) -> dict[int, int]:
        """The host port each of the device's interfaces sends to.

        One port per (device, interface): the peer's VRP has to be able to
        tell the interfaces of the sender apart, and the eNSP host gives
        every device its own block of ports ("sockoffset").
        """
        base = INTERFACE_PORT_BASE + self.device_index(dev) * INTERFACES_PER_DEVICE
        return {n: base + n for n in range(INTERFACES_PER_DEVICE)}

    def relay_links(self, dev: LabDevice) -> dict[int, tuple[int, str | None, int | None]]:
        """Every interface -> (host port, peer, peer port); peer may be None.

        All interfaces get a socket, not only the linked ones.  The guest's
        VPORT sends its handshake on *each* interface and only leaves control
        state once that interface is answered, and the real eNSP host binds one
        socket per interface too (`CInterface::CreateInterfaces`).  Binding just
        the linked interfaces leaves the others unable to come up, and a device
        whose interfaces disagree about being up is exactly what makes its VRP
        give up about ninety seconds in.
        """
        ports = self.interface_ports(dev)
        peers = self.peer_links(dev)
        out: dict[int, tuple[int, str | None, int | None]] = {}
        for iface, port in ports.items():
            peer = peers.get(iface)
            out[iface] = (port, peer[0], peer[1]) if peer else (port, None, None)
        return out

    # ------------------------------------------------------------- create --
    @classmethod
    def create(cls, name: str, root: str | Path, topo_file: str | Path,
               subnet: str = DEFAULT_SUBNET,
               host_ip: str = DEFAULT_HOST_IP,
               start_ip: int = DEFAULT_BASE_IP,
               media_port: int = DEFAULT_MEDIA_PORT,
               nic_mode: str = "hostonly",
               like_ensp: bool = False) -> "Lab":
        """Create a lab from an existing .topo file.

        With `like_ensp` the lab's devices are the devices the eNSP client
        would have made for that topology: the first address is .2 (the
        client hands the first device of a topology .2 and counts up), the
        machine is called `AR_Clone_<ssid>` and the serial pipe is the
        client's own `\\\\.\\pipe\\<ssid>`.  Only the host side differs -
        the supervisor instead of eNSP_VBoxServer - so the device answers on
        the address the rest of the lab already expects, and the console is
        free for this server to use.
        """
        root = Path(root)
        if (root / "lab.json").exists():
            raise LabError(f"{root} already contains a lab")
        root.mkdir(parents=True, exist_ok=True)

        topo_src = Path(topo_file)
        if not topo_src.is_file():
            raise LabError(f"topology not found: {topo_src}")
        topo_dst = root / "lab.topo"
        shutil.copyfile(topo_src, topo_dst)

        parsed = topo.read(topo_dst)
        if not parsed.get("loads_in_ensp", True):
            raise LabError(
                f"{topo_src} is not loadable by eNSP (encoding={parsed.get('encoding')}, "
                f"has_bom={parsed.get('has_bom')}) - rewrite it as UTF-8 without BOM",
                ProtocolErrorCode.TOPO_INVALID_ENCODING)

        lab = cls(name=name, root=root, topo_path=topo_dst,
                  subnet=subnet, host_ip=host_ip, nic_mode=nic_mode)
        for link in parsed.get("links", []):
            lab.links.append({
                "a": link.get("a"), "b": link.get("b"),
                "a_port": link.get("a_port"), "b_port": link.get("b_port"),
                "a_if": link.get("a_if"), "b_if": link.get("b_if"),
                "type": link.get("type"),
                "a_guest_port": link.get("a_guest_port"),
                "b_guest_port": link.get("b_guest_port"),
            })
        if like_ensp and start_ip == DEFAULT_BASE_IP:
            start_ip = ENSP_FIRST_IP
        for i, dev in enumerate(parsed.get("devices", [])):
            vm = f"{name}-{dev['name']}"
            # the ssid is 37 bytes: the 36-character UUID plus a NUL
            uuid = (dev.get("id") or "").strip().upper()
            if len(uuid) != 36:
                uuid = uuid.ljust(36, "0")[:36]
            if like_ensp:
                vm = f"AR_Clone_{uuid}"
            pipe = (f"\\\\.\\pipe\\{uuid}" if like_ensp
                    else f"\\\\.\\pipe\\{DEFAULT_PIPE_PREFIX}-{name}-{dev['name']}")
            lab.devices.append(LabDevice(
                name=dev["name"],
                model=dev.get("model", "AR2220"),
                vm=vm,
                ip=f"{subnet}.{start_ip + i}",
                pipe=pipe,
                media_port=media_port + i,
                device_id=uuid + "\x00",
                com_port=dev.get("com_port", 0),
                console_port=(40000 + i) if nic_mode == "nat" else 0,
                agent_port=(56789 + i) if nic_mode == "nat" else 0,
            ))
        lab.save()
        return lab

    # ------------------------------------------------------------- vms ----
    def _registered_vms(self) -> set[str]:
        """The names VirtualBox currently knows about."""
        out = self._run(["list", "vms"], timeout=120)
        return set(re.findall(r'^"(.+?)"', out, re.M))

    def base_machine(self) -> str:
        """The VirtualBox machine to clone device VMs from."""
        registered = self._registered_vms()
        for cand in AR_MACHINE_CANDIDATES:
            if cand in registered:
                return cand
        raise LabError(
            "eNSP's base machine was not found (looked for: "
            + ", ".join(AR_MACHINE_CANDIDATES)
            + "). Registered machines: " + ", ".join(sorted(registered)))

    def base_image(self) -> Path:
        for cand in AR_IMAGE_CANDIDATES:
            if cand.is_file():
                return _difference_disk(cand)
        raise LabError(
            "eNSP's AR device image was not found; looked at:\n  "
            + "\n  ".join(str(c) for c in AR_IMAGE_CANDIDATES))

    def vbox(self) -> str:
        return vbox.vboxmanage_path()

    def _run(self, args: list[str], timeout: float = 900.0) -> str:
        proc = subprocess.run([self.vbox()] + args, capture_output=True,
                              text=True, errors="replace", timeout=timeout)
        if proc.returncode != 0:
            raise LabError(f"vboxmanage {' '.join(args[:2])} failed:\n"
                           f"{proc.stdout}{proc.stderr}")
        return proc.stdout

    def vm_exists(self, dev: LabDevice) -> bool:
        out = self._run(["list", "vms"], timeout=120)
        return f'"{dev.vm}"' in out

    def create_vms(self) -> None:
        """Clone one VM per device out of eNSP's base machine."""
        # Only the *missing* VMs need the base machine. The base is eNSP's own
        # registration and eNSP's client re-registers its machines on start, so
        # it can be gone while every VM of this lab is already present - that
        # must not stop an existing lab from starting.
        registered = self._registered_vms()
        missing = [d for d in self.devices if d.vm not in registered]
        if not missing:
            print("  all device VMs already exist, skipped")
            return
        base = self.base_machine()
        for dev in missing:
            folder = self.root / "vms" / dev.name
            folder.mkdir(parents=True, exist_ok=True)
            self._clone(dev, base, folder)
            self._configure_vm(dev)

    def _clone(self, dev: LabDevice, base: str, folder) -> None:
        """Clone one device out of the base machine, disk and all.

        eNSP itself clones from a snapshot with ``--options link`` (see
        `evidence/host-cmd-channel.md` §10), which would be much faster.  It
        cannot be used here yet: `_patch_uart` has to unregister the machine,
        rewrite its XML and register it again, and unregistering a *linked*
        clone drops its differencing disk from the media registry - the
        re-register then fails with "Could not find an open hard disk with
        UUID ...".  A full clone keeps the disk registered and survives the
        cycle, so that is what this does.
        """
        print(f"  {dev.vm}: cloning from {base} ...")
        self._run(["clonevm", base, "--name", dev.vm, "--register",
                   "--basefolder", str(folder)])

    def _configure_vm(self, dev: LabDevice) -> None:
        """Give the VM a host-only NIC and a COM2 pipe in client mode."""
        self._run(["modifyvm", dev.vm, "--memory", "256", "--cpus", "1"])
        self._run(["modifyvm", dev.vm, "--vram", "8"])
        self._run(["modifyvm", dev.vm, "--uart2", "0x2f8", "3"])
        self._run(["modifyvm", dev.vm, "--uart1", "off"])
        if self.nat:
            self._configure_nat(dev)
        else:
            self._run(["modifyvm", dev.vm, "--nic1", "hostonly",
                       "--hostonlyadapter1", "VirtualBox Host-Only Ethernet Adapter"])
        # --uart-modeN cannot express hostMode="HostPipe", so patch the XML.
        self._patch_uart(dev)

    def nat_rules(self, dev: LabDevice) -> list[str]:
        """The port forwarding rules a NAT guest needs.

        Behind NAT the host cannot reach the guest directly, so every service
        the host uses is forwarded to a host side port: the VRP console, the
        agentd control channel, and the per interface traffic ports the
        relay hands over to the peer device.
        """
        idx = self.device_index(dev)
        rules = [
            f"console,tcp,{NAT_HOST_IP},{40000 + idx},{dev.ip},40000",
            f"agentd,tcp,{NAT_HOST_IP},{56789 + idx},{dev.ip},56789",
        ]
        block = idx * INTERFACES_PER_DEVICE
        for n in range(INTERFACES_PER_DEVICE):
            rules.append(
                f"local{n},udp,{NAT_HOST_IP},{LOCAL_PORT_BASE + block + n},"
                f"{dev.ip},{LOCAL_PORT_BASE + n}")
        return rules

    def _configure_nat(self, dev: LabDevice) -> None:
        """Attach the guest to NAT and forward the ports the host uses."""
        self._run(["modifyvm", dev.vm, "--nic1", "nat"])
        for rule in self.nat_rules(dev):
            name = rule.split(",", 1)[0]
            # a rule with that name may be left over from an earlier setup
            try:
                self._run(["modifyvm", dev.vm, "--natpf1", f"delete={name}"])
            except LabError:
                pass
        for rule in self.nat_rules(dev):
            self._run(["modifyvm", dev.vm, "--natpf1", rule])

    def _vbox_path(self, dev: LabDevice, timeout: float = 30.0) -> Path:
        """The machine's ``.vbox`` file, waiting for it to be in place.

        ``clonevm`` returns before VirtualBox's background service has moved
        the new machine's files to their folder, so the file can be missing
        for a moment right after a clone.  Asking again is cheaper than
        failing the whole lab over it.
        """
        end = time.time() + timeout
        last: Path | None = None
        while True:
            try:
                cfg = self._run(["showvminfo", dev.vm, "--machinereadable"])
                # VirtualBox's machinereadable output is not case-consistent:
                # it prints "name=" but "CfgFile=".
                m = re.search(r'^[Cc]fg[Ff]ile="(.+)"', cfg, re.M)
                if m:
                    last = Path(m.group(1))
                    if last.is_file():
                        return last
            except LabError:
                pass
            if time.time() >= end:
                break
            time.sleep(0.5)
        raise LabError(
            f"the .vbox of {dev.vm} is not in place"
            + (f" (looked for {last})" if last else ""))

    def _patch_uart(self, dev: LabDevice) -> None:
        path = self._vbox_path(dev)
        text = path.read_text(encoding="utf-8", errors="replace")
        pipe = dev.pipe.replace("\\", "\\\\")
        new_port = (f'<Port slot="1" enabled="true" IOBase="0x2f8" IRQ="3" '
                    f'server="false" path="{pipe}" hostMode="HostPipe"/>')
        text, n = re.subn(r'(?s)<Port slot="1"[^>]*/>', new_port, text)
        if n == 0:
            text = text.replace("</Hardware>", "  " + new_port + "\n  </Hardware>")
        path.write_text(text, encoding="utf-8", newline="\n")
        # make VirtualBox re-read the file
        self._run(["unregistervm", dev.vm])
        self._run(["registervm", str(path)])

    def device_disk(self, dev: LabDevice) -> Path | None:
        """Locate the device's disk image inside the lab directory.

        The disk that is actually attached to the machine wins: after a patch
        the lab directory can hold several images, and only one of them is the
        one the guest boots from.  A disk that does not live in this lab is
        ignored - a machine with the same name may still be registered from
        an earlier lab.
        """
        attached = self._attached_disk(dev)
        if attached is not None and attached.is_file():
            try:
                attached.relative_to(self.root)
            except ValueError:
                attached = None
            else:
                return attached
        folder = self.root / "vms" / dev.name
        if not folder.is_dir():
            return None
        vdis = sorted(folder.rglob("*.vdi"), key=lambda p: p.stat().st_size)
        return vdis[-1] if vdis else None

    def _attached_disk(self, dev: LabDevice) -> Path | None:
        """The disk image the VM has attached, as VirtualBox reports it."""
        try:
            info = vbox.machine_readable(dev.vm)
        except Exception:  # noqa: BLE001
            return None
        for key, value in info.items():
            if not key.startswith(("SATA-", "IDE-", "SCSI-")):
                continue
            if not value.lower().endswith(".vdi"):
                continue
            path = Path(value)
            if not path.is_absolute():
                path = self.root / path
            return path
        return None

    # ------------------------------------------------------------- patch --
    def wired_ports(self, dev: LabDevice) -> set[int]:
        """The port indices of `dev` that a link uses."""
        used: set[int] = set()
        for link in self.links:
            if link.get("a") == dev.name and link.get("a_port") is not None:
                used.add(int(link["a_port"]))
            if link.get("b") == dev.name and link.get("b_port") is not None:
                used.add(int(link["b_port"]))
        return used

    def unused_port_names(self, dev: LabDevice) -> list[str]:
        """The ports of `dev` that no link uses, by the name the VRP gives them.

        A port that has no peer keeps its link trying to come up, and the
        device says so on the console over and over.  That noise lands in the
        middle of a command that is being typed, and the router then reads
        half of it and rejects it - so the port has to be shut down.
        """
        from . import board as boardmod

        brd = boardmod.board_for(dev.model)
        if brd is None:
            return []
        used = self.wired_ports(dev)
        names: list[str] = []
        index = 0
        for group in brd.groups:
            for member in range(group.count):
                if index not in used:
                    names.append(boardmod.vrp_name(group, member))
                index += 1
        return names

    def busy_ports(self) -> list[int]:
        """The host ports this lab needs that **another** lab already holds.

        The interface sockets live on fixed host ports, so two labs that run
        at the same time fight over them: the second supervisor cannot bind
        them, the relay never comes up, and the devices look alive but
        nothing passes between them.  That failure is silent from the
        devices' side, so it is worth reporting.

        The owner of a port is looked up rather than guessed by binding it:
        a socket that is already bound to the lab's own address can still be
        bound to 0.0.0.0, so a bind test says nothing.
        """
        owners = self._port_owners()
        if not owners:
            return []
        mine = {str(pid) for pid in self.supervisor_state().get("pids", [])}
        busy: list[int] = []
        for dev in self.devices:
            for port in self.interface_ports(dev).values():
                pids = owners.get(port, set())
                if pids and not (pids & mine):
                    busy.append(port)
        return sorted(set(busy))

    @staticmethod
    def _port_owners() -> dict[int, set[str]]:
        """Which process holds each UDP port, as ``{port: {pid, ...}}``."""
        import subprocess

        try:
            res = subprocess.run(
                ["netstat", "-ano", "-p", "UDP"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30)
        except Exception:  # noqa: BLE001
            return {}
        owners: dict[int, set[str]] = {}
        for line in res.stdout.splitlines():
            parts = line.split()
            # "UDP <local> <foreign> <pid>" - the state column is only there
            # for some rows, so the pid is the last field
            if len(parts) < 4 or not parts[0].upper().startswith("UDP"):
                continue
            local = parts[1]
            if ":" not in local:
                continue
            try:
                port = int(local.rsplit(":", 1)[1])
            except ValueError:
                continue
            owners.setdefault(port, set()).add(parts[-1])
        return owners

    def patch_devices(self, with_board: bool = False) -> tuple[int, list[str]]:
        """Rewrite each device's ``resource.cfg`` so VRP can bind its sockets.

        The guest's file pins the interface sockets to a fixed address; when
        the address does not match the one the host hands over, VRP dies with
        ``VPORT_Hal_PortEnable failed!``.  Rewriting it fixes that.

        With ``with_board`` the file also gets the model's board, so the guest
        presents the model's ports (an AR2220's three GE ports) instead of the
        ones the image shipped with (the AR201's nine).

        Returns the number of socket lines written and the devices that
        failed - a device that could not be patched is an error, because its
        guest would not come up.
        """
        from . import board as boardmod
        from . import rescfg

        total = 0
        failed: list[str] = []
        for d in self.devices:
            vdi = self.device_disk(d)
            if vdi is None:
                failed.append(d.name)
                continue
            ports = self.interface_ports(d)
            brd = boardmod.board_for(d.model) if with_board else None
            if brd is None and not with_board:
                # A lab that was patched with a board keeps it.  "lab up" calls
                # this without a board to move the addresses, and that rewrites
                # the image from the pristine base - which would drop the board
                # again and put the guest back on the image's own ports.
                if self.marker_board_state(d) is not None:
                    brd = boardmod.board_for(d.model)
            if not self.needs_patch(d, vdi, dest_port=True, port_map=ports,
                                    board=brd):
                continue
            try:
                n, new_disk = rescfg.rewrite_vdi(
                    vdi, d.ip, self.guest_host_ip, vm_name=d.vm,
                    media_port=d.media_port, port_map=ports, board=brd)
            except rescfg.ResourceCfgError:
                failed.append(d.name)
                continue
            total += n
            self.mark_patched(d, new_disk, dest_port=True, port_map=ports,
                              board=brd)
        return total, failed

    def patch_marker(self, dev: LabDevice) -> Path:
        return self.root / "vms" / dev.name / ".enspctl-patched.json"

    def needs_patch(self, dev: LabDevice, disk: Path | None,
                    dest_port: bool = True,
                    port_map: dict[int, int] | None = None,
                    board: "object | None" = None,
                    device_type: int | None = None) -> bool:
        """Does this device's ``resource.cfg`` still point at the old addresses?

        Rewriting the image is expensive (a VDI -> raw -> VDI round trip), so
        the result is remembered next to the machine and the work is skipped
        when nothing changed.  The marker also records *how* the file was
        written: a change in the rewrite itself has to force a new one.
        """
        marker = self.patch_marker(dev)
        if disk is None or not marker.is_file():
            return True
        try:
            state = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        try:
            size = disk.stat().st_size
        except OSError:
            return True
        if bool(state.get("dest_port")) != bool(dest_port):
            return True
        if port_map is not None:
            if state.get("ports") != {str(k): v for k, v in port_map.items()}:
                return True
        if state.get("board") != _board_state(board):
            return True
        if device_type is not None and state.get("device_type") != int(device_type):
            return True
        return not (state.get("ip") == dev.ip
                    and state.get("host") == self.guest_host_ip
                    and state.get("disk") == disk.name
                    and state.get("size") == size)

    def marker_board_state(self, dev: LabDevice) -> dict | None:
        """The board an earlier patch wrote, if it wrote one.

        ``lab up`` re-patches the image from the pristine base whenever the
        addresses change, so a board written by ``lab patch --board`` would be
        silently dropped by simply starting the lab.  The marker is what makes
        it stick.
        """
        marker = self.patch_marker(dev)
        try:
            state = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        board = state.get("board")
        return board if isinstance(board, dict) else None

    def mark_patched(self, dev: LabDevice, disk: Path,                     dest_port: bool = True,
                     port_map: dict[int, int] | None = None,
                     board: "object | None" = None,
                     device_type: int | None = None) -> None:
        marker = self.patch_marker(dev)
        marker.parent.mkdir(parents=True, exist_ok=True)
        try:
            size = disk.stat().st_size
        except OSError:
            size = -1
        marker.write_text(json.dumps({
            "ip": dev.ip, "host": self.guest_host_ip,
            "disk": disk.name, "size": size,
            "dest_port": bool(dest_port),
            "ports": {str(k): v for k, v in (port_map or {}).items()},
            "board": _board_state(board),
            "device_type": device_type,
        }, indent=2), encoding="utf-8")

    def destroy_vms(self) -> None:
        for dev in self.devices:
            if not self.vm_exists(dev):
                continue
            print(f"  {dev.vm}: removing")
            self._run(["unregistervm", dev.vm, "--delete"], timeout=300)

    # ----------------------------------------------------------- runtime --
    def start_vms(self) -> None:
        for dev in self.devices:
            # do not ask showvminfo first: a machine started by another
            # process is locked to that process and the query is refused
            try:
                state = vbox.vm_state(dev.vm)
            except Exception:  # noqa: BLE001
                state = "unknown"
            if state == "running":
                print(f"  {dev.vm}: already running")
                continue
            print(f"  {dev.vm}: starting")
            try:
                self._run(["startvm", dev.vm, "--type", "headless"], timeout=300)
            except LabError as exc:
                # "already locked" means somebody else has it running
                if "lock" not in str(exc).lower():
                    raise
                print(f"  {dev.vm}: already locked by another process, skipped")

    def restart_vm(self, dev: LabDevice) -> bool:
        """Power-cycle one machine.

        A guest that loses the control handshake aborts its agent and powers
        itself off, so a restart is all it takes to give it another chance.
        """
        try:
            if vbox.vm_state(dev.vm) == "running":
                self._run(["controlvm", dev.vm, "poweroff"], timeout=120)
                time.sleep(2)
        except Exception:  # noqa: BLE001
            pass
        try:
            self._run(["startvm", dev.vm, "--type", "headless"], timeout=300)
        except LabError as exc:
            if "lock" not in str(exc).lower():
                raise
            return False
        return True

    def stop_vms(self) -> None:
        for dev in self.devices:
            try:
                state = vbox.vm_state(dev.vm)
            except Exception:  # noqa: BLE001
                state = "unknown"
            if state != "running":
                continue
            print(f"  {dev.vm}: stopping")
            try:
                self._run(["controlvm", dev.vm, "acpipowerbutton"], timeout=120)
            except LabError:
                pass
        time.sleep(3)
        for dev in self.devices:
            try:
                if vbox.vm_state(dev.vm) == "running":
                    self._run(["controlvm", dev.vm, "poweroff"], timeout=120)
            except Exception:  # noqa: BLE001
                pass

    # --------------------------------------------------------- diagnostics --
    def status(self) -> dict:
        """Report each device's state.

        The guest ports are the real liveness signal, and they can be probed
        from any process.  ``showvminfo`` cannot always be used here: a
        machine that another process started (the lab supervisor) is locked
        to that process, and a second query is refused with E_ACCESSDENIED.
        """
        rows = []
        for dev in self.devices:
            state = "unknown"
            try:
                state = vbox.vm_state(dev.vm)
            except Exception:  # noqa: BLE001
                pass
            agentd_up = agentd.probe_endpoint(self.agent_endpoint(dev), timeout=0.4)
            vrp_up = agentd.probe_endpoint(self.console_endpoint(dev), timeout=0.4)
            alive = agentd_up or vrp_up
            if alive and state == "unknown":
                state = "running"
            rows.append({
                "device": dev.name,
                "vm": dev.vm,
                "ip": dev.ip,
                "state": state,
                "agentd": agentd_up,
                "vrp": vrp_up,
            })
        return {
            "lab": self.name,
            "root": str(self.root),
            "subnet": self.subnet,
            "nic_mode": self.nic_mode,
            "supervisor": self.supervisor_state(),
            "devices": rows,
        }

    def supervisor_state(self) -> dict:
        """Is a supervisor driving this lab, and is it healthy?"""
        from . import supervise
        root = self.root
        pids = supervise.supervisor_pids(root)
        alive = [p for p in pids if supervise.process_alive(p)]
        return {
            "running": bool(alive),
            "pids": alive,
            "log": str(supervise.log_file(root)),
        }

    def print_status(self) -> None:
        st = self.status()
        print(f"lab {st['lab']}  ({st['root']})")
        sup = st.get("supervisor") or {}
        if sup.get("running"):
            print(f"supervisor: running (pid {', '.join(str(p) for p in sup['pids'])})")
        else:
            print("supervisor: not running")
        print(f"{'device':<10} {'vm':<22} {'ip':<16} {'state':<10} agentd  vrp")
        for r in st["devices"]:
            print(f"{r['device']:<10} {r['vm']:<22} {r['ip']:<16} {r['state']:<10} "
                  f"{'yes' if r['agentd'] else '-':<7} {'yes' if r['vrp'] else '-'}")
