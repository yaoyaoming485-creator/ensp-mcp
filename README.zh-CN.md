# ensp-mcp

面向华为 **eNSP**（Enterprise Network Simulation Platform）的 MCP 服务器。
它给 Agent 提供 eNSP 本身没有暴露的三样东西：**把拓扑当文件写出来**、
**读取并驱动运行中设备的控制台**、以及**直接和路由器对话并拿到精确文本**。

全部内容均基于真实安装逆向得出 —— eNSP `V1.3.00.100` + Oracle VirtualBox `7.2.18`，
Windows 11。不用 eNSP SDK、不调未公开 DLL、不做 GUI 自动化：只用了 `.topo` 格式、
guest agent 的线路协议，以及 eNSP 本来就在驱动的 VirtualBox 控制接口。

> 英文版见 [README.md](README.md)。本文档对应同一份代码，命令与输出完全一致。

## 逆向出了什么

### 1. `.topo` 格式

拓扑就是 XML。它声明 `<?xml version="1.0" encoding="UNICODE" ?>` ——
**而这个声明是假的**。文件必须是 **UTF-8 无 BOM**。eNSP 1.3.00.100 自带的
40 个示例拓扑全是 UTF-8，eNSP 自己保存的文件也是，早期版本 V1.2.00.390 同样。

搞错的后果是 **eNSP 一点错误都不报**：它把拓扑加载成 0 台设备，状态栏显示
`总数：0`。UTF-16LE 文件（`encoding="UNICODE"` 属性暗示的、也是某些第三方生成器
会输出的那种）会被静默丢弃。本项目早期一直写的是 UTF-16，直到实测才发现；
现在 `ensp_read_topology` 会回报 `encoding`、`has_bom` 和 `loads_in_ensp`，
让这个错误变得可见。

`<topo>` 元素的 `version` 属性是**可选的** —— 自带的示例里就有光秃秃的
`<topo>`。写了的话会与已安装的 eNSP 版本对齐（`ensp_status` 会报出来），
默认回落到 `1.3.00.100`。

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

坐标是浮点数（`cx="150.000000"`），内联编辑器的偏移 `edit_left`/`edit_top` 是整数。

唯一容易踩的规则：**`srcIndex`/`tarIndex` 是设备模型展平后接口列表的下标**，
顺序就是 `<interface>` 元素出现的顺序 —— 不是槽位号，也不是丝印上的端口号。
`models.py` 为每个模型保存了这套下标空间。

### 2. 设备控制台是一个 TCP 服务，不是位图

这是最关键的一条发现，也**修正了本项目早先的结论**（以及其他关于 eNSP 的
分析文章）——它们都说控制台只能靠截 VirtualBox 屏幕来访问。

**VRP 进程跑在 guest 里面，并在 guest 的 TCP 40000 上提供纯文本控制台。**
在跑着的 eNSP 宿主上，`netstat` 里能直接看到这条连接：

```
TCP  192.168.56.1:51442  192.168.56.2:40000  ESTABLISHED  <eNSP_VBoxServer>
```

也就是说 **eNSP 客户端自己就是通过这条 socket 和路由器说话的**。直接连上去，
拿到的就是路由器的真实输出：

```
<Huawei>display interface brief
Interface                   PHY   Protocol InUti OutUti   inErrors  outErrors
Ethernet0/0/0               down  down        0%     0%          0          0
...
Ethernet0/0/8               down  down        0%     0%          0          0
NULL0                       up    up(s)       0%     0%          0          0
<Huawei>
```

这是**精确文本** —— 不用截图、不用 OCR、不用窗口自动化、也不需要提权。
顺带把「截屏读字」那套做法固有的两个问题一起消掉了：掉字符，以及
`---- More ----` 分页器把后续输入吞掉。

**读取策略：只走文本。** 设备状态只从这个 socket 读，屏幕一律不截、也绝不作为
兜底：连不上控制台、或命令没有真正执行，调用必须**显式失败**（非零退出码 /
`ok: false`），而不是返回一张图或一段开机 banner。设备刚启动时会回
`Press any key to get started`，只敲一次回车**不一定**能过去 —— 要是这一次按键
在设备还没进入该提示时就到了，它会被吞掉，紧接着的第一条命令就被当成
「按任意键」吃掉了。所以客户端会一直等到拿到真正的提示符，并逐条校验命令
**有回显**，确认执行了才报成功。

VirtualBox 虚拟屏是**另一回事**：对 AR 设备来说它显示的是 **Tiny Core Linux
guest**（`Core Linux`，内核 `3.0.21-tinycore`，主机名 `box`）停在登录提示符，
因为路由器是以另一个进程跑在同一台机器上的。所以 `ensp_console_screen`
返回的是 Linux 屏。屏幕类工具保留着，但只作**启动诊断**用
（「这台设备起来了吗？」），**不作为读取设备状态的手段**；
要跟路由器说话请用 `ensp_vrp_command`。

### 3. guest agent 与宿主怎么通信

guest 启动 Tiny Core Linux 后会跑 `agentd static`（见设备镜像里的
`/opt/bootlocal.sh`）。`agentd` 就是与宿主协商的那一环，一共四条通道：

| # | 通道 | 方向 | 用途 |
| --- | --- | --- | --- |
| 1 | 串口（`/dev/ttyS1` ↔ 宿主 COM2 管道） | 双向 | 配置握手 |
| 2 | 控制（`guest:56789`） | 宿主 → guest | 启动 VRP 进程 |
| 3 | media（`host:<port>`） | guest → 宿主 | **客机主动回连宿主** |
| 4 | console（`guest:40000`） | 宿主 → guest | 路由器自己的 VRP CLI |

**通道 1 —— 配置握手。** `agentd` 往串口写一个 4 字节挑战
`htonl(rand())`，然后阻塞等回复。回复是 28 字节 + 27 字节：

| 偏移 | 长度 | 含义 |
| --- | --- | --- |
| `A[0:4]` | 4 | 原样回显挑战（否则客机记 `Invalid key.`） |
| `A[4:6]` | 2 | media port，**网络字节序**（客机内部会 `ntohs`） |
| `A[8:12]` | 4 | 客机自己的 IP |
| `A[12:16]` | 4 | 掩码（填 0 则客机跳过 `SIOCSIFNETMASK`） |
| `A[16:26]` | 10 | 设备 id 前 10 字节 |
| `B[0:27]` | 27 | 设备 id 后 27 字节 —— 合计 37 字节，即 "ssid" 密钥 |

之后客机用 `ioctl(SIOCSIFADDR/SIOCSIFNETMASK/SIOCSIFFLAGS)` 自己配好
`eth0`，再跑 `ip_test`/`ping_test`。**唯一必须正确的值是那个挑战**，
其余都由我们决定。

**通道 2 —— 控制协议。** 客机**监听** TCP 56789，双方用固定 44 字节帧：
`[u32 大端 code][37 字节 ssid][3 字节填充]`。

| code | 方向 | 含义 |
| --- | --- | --- |
| 0 | guest → host | boot（带着 ssid） |
| 1 | host → guest | 「放行」——释放 start 状态 |
| 2 / 3 | guest → host | prepare 成功 / 失败 |
| 4 / 5 | guest → host | DEV0 启动 / 失败 |
| 6 / 7 | guest → host | DEV1 启动 / 失败 |
| 8 / 9 | guest → host | DEV2 启动 / 失败 |

**这个 socket 必须一直开着。** `agentd` 注册了 `atexit(power_off)` 并 join
了自己的收消息线程，所以控制连接一断，整个客机就自己关机了。

**通道 3 —— media server。** 这条最反直觉：**客机主动连回宿主**的
`192.168.56.1:<media port>`，端口号就是我们在 `A[4:6]` 里给它的那个。
`send_ssid()` 随后把 SysV 消息队列里 type 7 的每一项按 244 字节帧推过来
（`[240 字节载荷][偏移 178 处的 37 字节 ssid]`）。宿主不监听的话，客机会记
`Failed to connect to remote media server: Connection refused.`，ssid 永远送不到。

**设备镜像。** 路由器本体是每台设备三个 ELF：`dev0`、`dev1`、`dev2` ——
启动时由 `agentd` 的 `decompress()` 从 `dev_base_0/1/2` 解出来。它们是
**货真价实的华为 VRP**（镜像里有 `hi3ms.huawei.com` 端点和 GVRP 协议栈）。
它们的 `resource.cfg` 把接口 socket 钉死在固定地址上；如果那个地址和客机
实际持有的 IP 不一致，VRP 就 bind 不了、直接挂掉：

```
bind: Cannot assign requested address
ERROR :Start port 0 fail,return -1
VPORT_Hal_PortEnable failed! u32Ret = -1
```

`scripts/patch_resource.py` 负责把地址改成宿主实际下发的那个。

### 4. 四条通道的生命周期

四条通道按客机期望的顺序起来，再按相反的顺序收回去：

| | 通道 | 为什么是这个位置 |
| --- | --- | --- |
| 1 | **media** | 客机拿到握手就立刻回连它，所以它必须先在监听 |
| 2 | **serial** | 握手本身；客机握手做完才会监听 56789 |
| 3 | **control** | 由它来驱动客机的启动过程 |
| 4 | **console** | VRP CLI，按需打开 |

释放顺序正好是镜像：先放 console，再放 **control 连接** —— 而关闭控制连接
恰恰就是让客机自己掉电的那一下 —— 最后才收回串口管道和 media server 这两个
宿主侧的句柄。

这个顺序写在 `src/ensp_mcp/channels.py` 里（`START_ORDER`、`RELEASE_ORDER`），
由 `ChannelSet` 负责落实：`add()` 注册通道，`open()` 按启动顺序把通道拉起来，
`close()` 按释放顺序收回去，`mark_open()` 记录由工作线程带起来的通道，
`errors` 说明这一轮里出了什么事。一个 `ChannelSet` **只属于一台设备**：
释放某一台客机的通道绝不会碰到另一台的，所以一台起不来的设备不会把已经在
跑的设备一起拖下水。supervisor 的重启路径会先把失败设备自己的句柄还回去，
再去断电重启那台机器；其余正在运行的设备句柄照旧不动。

### 5. 控制台是一台状态机

控制台是读设备状态的唯一途径，它自己有一套不大的协议：提示符、
「press any key」横幅、每条命令的回显、`-- More --` 分页、再回到提示符。
这就是一台状态机，`src/ensp_mcp/console_state.py` 把它做成状态机：

| 状态 | 含义 |
| --- | --- |
| `disconnected` | 没有会话 |
| `waiting_for_prompt` | 等客机给出提示符 |
| `ready` | 停在提示符上，没有在飞的东西 |
| `command_sent` | 命令已经写出去了 |
| `awaiting_echo` | 命令出去了，回显还没回来 |
| `awaiting_prompt` | 回显回来了，提示符还没回来 |
| `paged` | 客机在等一个键，好把下一页显示出来 |
| `failed` | 会话已经坏了 |

于是每一种失败都只有一个名字、一个错误码：

| 发生了什么 | 错误码 |
| --- | --- |
| 连接被拒绝或被关闭 | `console_unreachable` |
| 提示符始终没回来 | `console_timeout` |
| 提示符回来了，但没有回显 | `console_echo_missing` |

`ConsoleMachine(stream, *, label="", min_prompt_wait=6.0, wake_timeout=12.0,
attempts=3)` 就是全部：`wake()` 等完开机横幅，`execute()` 发一条命令并证明它
真的跑了，`run()` 发一串命令，`drain()` 读数据并应答分页器，`close()` 把流还回去。

状态机只跟一个**字节流**打交道 —— `sendall` / `recv` / `settimeout` /
`close`，正好是 socket 本来就有的那套表面 —— 而负责开这个流的 transport 是
可注入的：`src/ensp_mcp/transport.py` 放着这个接口和默认适配器（就是一条到
客机 40000 端口的普通 TCP 连接）。所以测试可以用一段内存里的流把整套协议跑
起来，完全不需要硬件。

**没有退路**：够不到的控制台就是错误，绝不会拿截屏来回答。状态机根本没有
import 截屏那段代码，文本这条路也退化不成像素。

## 操作手册

从零跑通一个 lab、下发配置、验收、故障排查，见 [`docs/operations.zh-CN.md`](docs/operations.zh-CN.md)。

## 安装

需要 Python 3.10+ 和 Oracle VirtualBox。只有运行时工具才需要 eNSP 本身。

```bash
uv sync
uv run ensp-mcp          # MCP 服务器
uv run enspctl --help    # 命令行
```

## `enspctl` —— 用命令行控制 eNSP

MCP 服务器是给 Agent 用的。`enspctl` 是同样东西的命令行版本：写拓扑、
把整个拓扑拉起成一个 **lab**（每台设备一台 VirtualBox 虚拟机，从 eNSP 自己的
设备镜像克隆），以及和路由器对话。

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

### 命令一览

| 命令 | 作用 |
| --- | --- |
| `enspctl topo create --spec s.json -o x.topo` | 从 JSON spec 生成拓扑 |
| `enspctl topo read x.topo` | 解析拓扑为 JSON |
| `enspctl topo validate --spec s.json` | 校验 spec |
| `enspctl lab create NAME --topo x.topo --root DIR` | 建 lab（加 `--with-vms` 克隆虚拟机） |
| `enspctl lab create NAME ... --nic nat` | 设备走 VirtualBox NAT 而不是 host-only 网卡 |
| `enspctl lab up --root DIR` | 改写配置、启动并驱动整个 lab |
| `enspctl lab up --root DIR --no-patch` | 启动时不再改写客机镜像 |
| `enspctl lab down --root DIR` | 关闭设备 |
| `enspctl lab status --root DIR` | 查看设备状态与是否应答 |
| `enspctl lab patch --root DIR` | 改写每台设备的 `resource.cfg` |
| `enspctl lab destroy --root DIR` | 关闭并删除虚拟机 |
| `enspctl dev list` | 列出 host-only 网段上所有 eNSP 客机 |
| `enspctl dev exec R1 "display version"` | 执行 VRP 命令，返回精确文本 |
| `enspctl dev shell R1` | 交互式 VRP 会话 |
| `enspctl run R1 "display version"` | `dev exec` 的简写 |
| `enspctl status` | eNSP / VirtualBox 环境状态 |
| `enspctl models [类别]` | 设备型号目录 |
| `enspctl open [lab.topo]` | 启动 eNSP 图形界面 |
| `enspctl handshake 192.168.56.2` | 手动跑一遍 agentd 控制握手 |

至此 MCP 的全部能力都有命令行对应，**只剩客机屏幕那 4 个工具留在 MCP 侧**
（`ensp_console_screen` / `_type` / `_key` / `_send_lines`）——屏幕是 guest 的 Linux
控制台位图，**不能用来读设备状态**，所以不放进命令行。

### 一个 lab 做了什么

lab 拥有一个目录：拓扑、每台设备一台 VirtualBox 虚拟机、以及一份清单。对每台设备它会：

* 克隆 eNSP 自己的 `AR_Base` 机器，所以客机是真的 eNSP 设备
  （差异盘里带着 `/dev/upload`：`agentd`、`resource.cfg`、VRP 二进制）；
* 把它挂到 host-only 网段，并分配一个空闲地址；
* 把它的 COM2 串口设成 **client 模式**，让 VirtualBox 来连 lab 自己起的管道服务
  —— VirtualBox 自建的管道只给宿主读权限；
* 改写 `resource.cfg`，让 VRP 的接口 socket 指向 lab 实际下发的地址 ——
  不改的话 VRP 会以 `VPORT_Hal_PortEnable failed!` 挂掉。
  改写结果会记在机器旁边，所以 `lab up` 不会每次都重做一遍（很慢的镜像往返），
  镜像文件名也保持稳定，不会每跑一次就多叠一层 `-patched`；
  改写失败时 `lab up` 直接中止，而不是拉起一台 socket 绑不上的 lab。

然后 `lab up` 就像 eNSP 客户端那样驱动每个客机：串口握手、控制帧、media server。

> lab 的虚拟机**不是** eNSP 应用管理的那批，也不会出现在 eNSP 画布上。
> `enspctl` 是通往同一批设备的另一条、可脚本化的路径。

### NAT 模式（host-only 网卡坏掉时的退路）

VirtualBox 的 host-only 网卡依赖一个 NDIS 过滤器。过滤器一旦失效，
**所有带 host-only 网卡的虚拟机都起不来**：

```
VBoxManage.exe: error: Failed to open/create the internal network
'HostInterfaceNetworking-VirtualBox Host-Only Ethernet Adapter'
(VERR_INTNET_FLT_IF_NOT_FOUND)
```

这时 `enspctl lab create ... --nic nat` 会把设备挂到 VirtualBox 的 NAT 上：
宿主的每个服务（VRP 控制台、agentd 控制通道、每个接口的流量端口）都用
`--natpf1` 转发到回环地址上的一个端口，客机侧看到的宿主是 NAT 网关别名
`10.0.2.2`，`resource.cfg` 里的 `dest:` 也会跟着改成它。

```console
$ enspctl lab create mux --topo lab.topo --root ./mux --nic nat \
      --subnet 10.0.2 --start-ip 101
$ enspctl lab up --root ./mux
  R1: 9 socket line(s) -> local 10.0.2.101, dest 10.0.2.2
  ...
  R1: started
  R2: started
$ enspctl run R1 "display version" --root ./mux
```

NAT 模式的代价：客机里**硬编码**了 `192.168.56.1`（media server 与接口流量的
宿主地址），所以媒体通道在 NAT 下不通 —— 设备能启动、能读文本，但设备之间的
二层流量仍然起不来。

### 下发整段配置

```console
$ enspctl run SW1 --file examples/mux-vlan/mux-vlan-sw1.cfg --root ./mux
```

`--file` 里每行一条命令，空行和 `#` 开头的行会被跳过。

### 用项目自己的 venv 启动，不要用 `uvx`

`uvx --from <dir> <entrypoint>` 看起来是最顺手的写法，而且在你不改源码之前
它确实能跑。但 `uv` 会构建 wheel 并缓存到
`%LOCALAPPDATA%\uv\cache\archive-v0\<hash>\Lib\site-packages\ensp_mcp\`，
**包版本号不变时它会一直跑旧代码**。改完源码后你看到的还是旧行为，很容易
误判成「改了没用」。

直接用项目 venv 里的解释器（editable 安装，改源码即时生效）：

```bash
.venv\Scripts\python.exe -m ensp_mcp
```

DSH 的 MCP 配置片段：

```yaml
- id: mcp-ensp
  name: '@deepseek-ai/dsh-mcp-client'
  config:
    serverName: ensp
    transport: stdio
    command: 'D:\work\ensp-mcp\.venv\Scripts\python.exe'
    args: ['-m', 'ensp_mcp']
    toolCallTimeoutMs: 120000
```

## 工具

每个工具**只描述一次**，位置是 `src/ensp_mcp/registry.py`。注册表会复制进每个
工具的 MCP 元数据（`meta.requires`、`meta.error_codes`），同时由
`ensp_tool_registry` 整体输出——所以文档、元数据和代码不会各说各话。

所有失败的调用都返回同一个形状：

```jsonc
{
  "ok": false,
  "error_code": "console_held_by_ensp_client",
  "error": "the eNSP client holds this device's console session (...)",
  "hint": "Quit the eNSP client (closing the console tab is not enough ...)",
  "action": { "kind": "stop_process", "processes": ["ensp_vboxserver.exe"] }
}
```

`error_code` 是稳定可机读的部分；`hint` 说该怎么办；`action` 是能自动化的
结构化动作（如果有的话）。

**拓扑**

| 工具 | 作用 |
| --- | --- |
| `ensp_list_models` | 设备型号目录，带接口下标顺序 |
| `ensp_create_topology` | spec → `.topo` 文件 |
| `ensp_read_topology` | `.topo` → 结构化 JSON |
| `ensp_validate_topology` | 校验 spec，警告缺失的设备镜像 |
| `ensp_open_topology` | 用指定文件启动 eNSP GUI |

**运行时**

| 工具 | 作用 |
| --- | --- |
| `ensp_status` | eNSP / VirtualBox 是否在、什么在跑、谁占着哪个控制台 |
| `ensp_list_devices` | 设备 VM 及其控制通道 |

**设备生命周期**

| 工具 | 作用 |
| --- | --- |
| `ensp_start_devices` | 启动设备虚拟机，或拉起一个 lab 的 supervisor |
| `ensp_stop_devices` | 停止设备虚拟机，或停掉一个 lab 的 supervisor |

**抓包**

| 工具 | 作用 |
| --- | --- |
| `ensp_capture` | 抓包，并把 IP 首部读回来（DSCP、协议、流表） |

**真实 VRP CLI**

| 工具 | 作用 |
| --- | --- |
| `ensp_vrp_list_devices` | 找出 host-only 网段上的设备、开放的端口，以及谁占着它的控制台 |
| `ensp_vrp_command` | 执行 VRP 命令，返回路由器的**精确文本** |
| `ensp_vrp_agent_handshake` | 跑一遍 agentd 控制握手，回报设备说了什么 |

**控制台（VirtualBox 虚拟屏 —— 仅诊断用）**

| 工具 | 作用 |
| --- | --- |
| `ensp_console_screen` | 截屏，返回 PNG |
| `ensp_console_type` | 输入文本（可选回车） |
| `ensp_console_key` | 发具名按键（`ctrl-z`、方向键、`F1`…） |
| `ensp_console_send_lines` | 逐行发送一段配置 |

**元信息**

| 工具 | 作用 |
| --- | --- |
| `ensp_tool_registry` | 全部工具、前置条件与可能出现的错误码 |

这几个工具驱动的是 **guest 的 Linux 控制台**，不是路由器本身；它们只用来回答
「设备起来了吗？」，**不作为读取设备状态的手段**：屏幕是位图，本项目不对它做
OCR。凡是要跟路由器说话，都用 `ensp_vrp_command`：它给文本、不掉字符、
也不受分页器影响。

```jsonc
// ensp_vrp_command(guest_ip="192.168.56.101", commands=["display version"])
{
  "ok": true,
  "output": "=== display version\nHuawei Versatile Routing Platform Software\n\
             VRP (R) software, Version 5.130 (AR200 V200R003C00)\n..."
}
```

### 控制台同一时刻只服务一个客户端

VRP 控制台**只接受一个客户端**。eNSP 客户端会为每个打开过 CLI 标签页的设备
建立会话，并且**一直保持到 eNSP 退出为止**——关掉标签页并不释放它，只有退出
eNSP 才会。

四设备实验台上实测：这些会话**从设备启动那一刻就存在**，不是开了标签页才有
——`4× 192.168.56.1:<eph> → 192.168.56.x:40000` 与 `4× :56789`，全部 owned by
`eNSP_VBoxServer.exe`。

所以 `ensp_vrp_command` 在连接之前先读宿主的 TCP 表。如果控制台被 eNSP 客户端
占着，这次调用不会去熬一个注定超时的等待，而是直接说清楚是谁占的：

```jsonc
{
  "ok": false,
  "error_code": "console_held_by_ensp_client",
  "error": "the eNSP client holds this device's console session (ensp_vboxserver.exe)",
  "hint": "Quit the eNSP client (closing the console tab is not enough - the socket stays open until eNSP exits), or run the command through the eNSP console tab instead.",
  "action": { "kind": "stop_process", "processes": ["ensp_vboxserver.exe"] }
}
```

### 设备有两种跑法

想用本服务端驱动实验台之前，先搞清楚这一件事。

| | eNSP GUI 里的设备 | 本项目的 lab 里的设备 |
| --- | --- | --- |
| 谁启动 | eNSP 客户端 | `ensp_start_devices(lab_root=…)` |
| 地址从哪来 | eNSP 客户端，串口握手给的 | supervisor，同样握手给的 |
| 机器名 | `AR_Clone_<ssid>`，**不含**拓扑里的设备名 | 就是设备名 |
| 控制台被谁占 | eNSP 客户端，从启动那一刻起 | 没人占 |
| 本服务端能驱动吗 | **不能** | **能** |

所以 eNSP GUI 的设备对本服务端来说是够不着的：机器归客户端管、名字用的是设备
的 ssid、地址由客户端给、控制台会话也由客户端占着。`ensp_start_devices` 不再说
「没有这台机器」，而是把这件事讲明白：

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

带上 `topo_path` 参数，调用方就能把这种情况和「名字打错了」区分开：名字是给定拓扑
里的设备 → 是 eNSP 设备；其它不认识的名字 → 就是不认识。

本项目的 lab 正好反过来。`enspctl lab create` 建好 lab，`ensp_start_devices
(lab_root=…)` 把它拉起来，**eNSP 客户端全程不参与**——控制台是自由的，
`ensp_vrp_command` 就能真的跑：

```jsonc
// ensp_start_devices(lab_root="D:\\work\\ensp-guest\\demo\\lab9")
{ "ok": true, "mode": "lab", "ready": true,
  "devices": [ { "device": "R1", "vm": "link-R1", "ip": "192.168.56.101",
                 "state": "running", "agentd": true, "vrp": true } ] }
```

### 一条命令启动整份拓扑

一份 eNSP 拓扑文件就够了。拓扑里带着设备名、设备的 **ssid**（每个 `<dev>`
的 `id` 属性）和连线，所以可以直接把文件变成 lab 拉起来，全程不用 eNSP 客户端
参与：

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

### 造出 eNSP 客户端会造的那台设备

`--like-ensp` 让 lab 的设备拿到 eNSP 客户端给它们的身份：第一台设备是 `.2` 往后
顺延，机器名是 `AR_Clone_<ssid>`，串口管道是客户端自己的 `\\.\pipe\<ssid>`。
**只有 host 侧不同**——用本项目的 supervisor 代替 `eNSP_VBoxServer`——于是设备会在
lab 其余部分本来就预期的地址上应答，而它们的控制台是自由的。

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

**eNSP 客户端自己的设备没法这样启动，这不是本项目的短板**：只有客户端能把设备放进
`eNSP_VBoxServer` 的设备表，命令通道对其余一律回 `device id not in the table`
（status 45）。本项目做的是**不用客户端造出同一台设备**——同名、同 ssid、同地址、
同板型、同连线——然后把它的控制台留给自己用。

设备名保持拓扑里的名字（这里也是 `AR1`）；而且因为 eNSP 客户端不参与，控制台
是自由的，本服务端能真的驱动它们。

### 没连线的口必须关掉

没有对端的口会一直尝试把链路拉起来，设备就在控制台上反复播报：

```
Nov  7 2026 17:30:09 Huawei %%01IFPDT/4/IF_STATE(l)[44]:Interface GigabitEthernet0/0/2 has turned into UP state.
Nov  7 2026 17:30:09 Huawei %%01IFPDT/4/IF_STATE(l)[45]:Interface GigabitEthernet0/0/2 has turned into DOWN state.
```

这些噪声会插进正在敲的命令中间，路由器只读到半句，就回
「Unrecognized command found at '^' position」——看起来像是调用方把命令敲错了。
把没用的口 `shutdown` 掉就干净了；`ensp_prepare_lab` 会给 lab 里的每台设备都做
一遍，并回报关掉了哪些口。

```jsonc
// ensp_prepare_lab(lab_root="D:\\work\\lab13-cmd")
{ "ok": true,
  "devices": [ { "device": "AR1", "ip": "192.168.56.101",
                 "shut": ["GigabitEthernet0/0/1", "GigabitEthernet0/0/2"] } ] }
```

板型也会写进去：guest 的 `resource.cfg` 会被改成该型号的端口与 `device_type`，
所以 AR2220 起出来是它的三个 GE 口（`GigabitEthernet0/0/0`…），而不是镜像自带的
AR201 那九个口。这些数字是**实测**来的，不是猜的——eNSP 会给每台设备写一份模板到
`%LOCALAPPDATA%\eNSP\ConsoleServer\resource\<ssid>\resource.cfg`：

```
device_type = 3
interface[0..2]  port_name:GigabitEthernet  encap_flag:5 engine_type:1 port_type:1 mod_id:1
interface[3..4]  port_name:Serial           encap_flag:0 engine_type:0 port_type:9 mod_id:3
```

`ensp_list_devices` 给每台机器标了 `managed_by`（`ensp` 或 `local`），两类一眼
就能分开。

`ensp_vrp_list_devices` 逐台报告同样的信息，`ensp_status` 一次性报告所有设备。

### 抓包，以及它需要什么

`ensp_capture` 抓包，然后把 **IP 首部**读回来：源、目的、协议和 DSCP。这正是
QoS 报告需要的证据——链路上的 DSCP，而不是路由器自己以为的 DSCP。

Windows 后端是 `pktmon`，它要跟 PktMon 内核驱动说话，所以**必须提权**。不
提权时它只会回一句「无法与 PktMon 驱动程序通信。拒绝访问。」工具会把这个报成
`error_code: capture_requires_elevation`，而不是给你一个空包；`elevate=true`
会让一个通过 shell `runas` 拉起的辅助进程去抓。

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

### 不依赖 eNSP 客户端拉起设备

`scripts/host_side.py` 可以替掉 eNSP 客户端管理一台设备：管道服务、media server、
控制客户端，全在一个进程里。

```bash
# 设备的 UART 必须指向我们自建的管道（见 evidence/agentd-protocol.md）
VBoxManage startvm MYR2 --type headless
python scripts/host_side.py --pipe '\\.\pipe\MYR2-COM2' --guest-ip 192.168.56.101
python scripts/vrp_cli.py --guest 192.168.56.101 display version
```

`scripts/patch_resource.py` 改写客机的 `resource.cfg`，让 VRP 的接口 socket
指向客机真正持有的地址 —— 不改的话 VRP 会以 `VPORT_Hal_PortEnable failed!` 挂掉。

### 客机载荷的格式

`/dev/upload/dev_base_0|1|2` 里的设备软件**没有**被压缩：客机的 `agentd` 只是拿
一把 4096 字节的密钥做异或（每个 4096 字节块从密钥开头重新开始）。
`scripts/pack_payload.py` 能直接从 `agentd` 二进制里取出这把钥匙并加/解密载荷文件
——**往返逐字节一致**，格式就是这样确认的。

```bash
python scripts/pack_payload.py key path/to/agentd
python scripts/pack_payload.py decrypt dev_base_2 dev2 --agentd path/to/agentd
file dev2      # ELF 32-bit LSB executable, Intel i386
```

解密后可知三段载荷分别是：抓包助手、`AR200` 转发面（就是崩溃日志里那个 `dev1`）、
VRP 主控面（99.5 MB）。

### 实际效果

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

## 验证

两套测试，都是绿的：

| 套件 | 覆盖内容 |
| --- | --- |
| `tests/smoke.py` | 模块级：型号目录、`.topo` 构建/写/读往返、校验失败路径、解析真实 eNSP 拓扑、VirtualBox 盘点、截屏、键盘注入、**真实 VRP 控制台、agentd 控制握手** |
| `tests/test_console_text.py` | 文本控制台：开机 banner 不能把命令吞掉、没执行的命令必须显式失败、文本通道绝不能碰屏幕代码 |
| `tests/mcp_client.py` | 按 JSON-RPC stdio 驱动服务器：像 Agent 一样 `initialize`、`tools/list`，然后**逐个调用全部 18 个工具**并检查结果 |

`tests/` 下其余的是 pytest 原生用例，由 `pytest` 自己收集：
`test_console_state.py` 用内存流驱动控制台状态机，`test_channels.py` 钉住
通道的启动与释放顺序，`test_error_codes.py` 钉住错误码，
`test_repo_encoding.py` 钉住编码检查；而 `tests/test_suites.py` 把上面三套
脚本式套件当子进程跑，把它们的输出翻译成 pytest 结果。

`mcp_client.py` 是真正的验收测试 —— 它断言服务器公布了全部 18 个工具，
注册表与 `tools/list` 一致、每个工具都带着注册表里的元数据，
且 `ensp_console_screen` 返回的 `content types=['text', 'image']`、
`mimeType: image/png`。

设备独占时（eNSP 客户端正连着那台设备）相关检查会标 **SKIP** 而不是 FAIL ——
工具会明确报告「被占用」，而不是假装成功。

## 错误码

`src/ensp_mcp/errors.py` 给 guest 协议的故障定了一套统一的词汇表。工具以前是用
一句大白话回答失败的，在 MCP 工具里还会带一个 `error_code`，说的是**调用方当时在
做什么**（`topo_invalid`、`console_no_echo`、`device_unreachable`）。但它完全没说
**宿主和客机之间到底出了什么事**，而且同一个故障，会因为哪个工具先发现而被叫成
不同的名字。

协议码说的是故障本身，所以同一个失败，无论在哪里被抓住，码都是同一个：

| 错误码 | 发生了什么 |
| --- | --- |
| `handshake_challenge_mismatch` | 串口握手没过：挑战没有原样回显（客机会答 `Invalid key.`），或者挑战压根没来 |
| `control_disconnected` | 控制通道（客机 TCP 56789）没了 —— 客机关了，或者它压根没在上面应答 |
| `media_callback_timeout` | 客机没有回连 media server，或者回连没赶上 |
| `console_unreachable` | VRP 控制台（客机 TCP 40000）根本够不着 |
| `console_echo_missing` | 控制台接了连接却从不回显命令，所以没法证明命令真的跑了 |
| `console_timeout` | 控制台连上了，但答复没及时到 |
| `topo_invalid_encoding` | 拓扑文件不是「无 BOM 的 UTF-8」—— eNSP 会把它读成 0 台设备，而且一声不吭 |
| `topo_index_out_of_range` | 拓扑要的接口，这个设备型号没有 |

### 码是怎么到调用方手里的

码是**第二个**字段，跟原来那个并排放。工具级的 `error_code` 一个字没改，所以按它
分支的调用方照常工作：

```json
{
  "ok": false,
  "error_code": "device_unreachable",
  "protocol_code": "console_unreachable",
  "error": "cannot reach VRP console at 192.168.56.2:40000 after 4 attempts: ...",
  "hint": "The device did not answer on its console port. ..."
}
```

命令行上码在最前面：

```console
$ enspctl run R1 "display version"
error: [console_echo_missing] command 'display version' was not executed by 192.168.56.2 ...
```

`ensp_tool_registry` 会列出每个工具可能报出的协议码，agent 可以在调用前先查。

### 向后兼容

原来就有的异常类**一个没删、一个没改名**。它们现在是在原有基类**之外**再继承一个
`ProtocolError`，所以 `except RuntimeError` 和 `except ValueError` 照常捕获，
`str(exc)` 也还是原来那句话：

```python
class AgentdError(ProtocolError, RuntimeError): ...
class TopoError(ProtocolError, ValueError): ...
```

只有当故障真的是那八个之一时，异常才带码；其余一律 `code = None`，报出来的形状
和以前一模一样。

## 持续集成

`.github/workflows/ci.yml` 在每次推 main 和每个 pull request 上跑。它只要仓库
本身：不用装 eNSP、不用 VirtualBox、没有设备在跑、除 Python 包之外不联网。包在
模块级 import 了 `kernel32`（`agentd.py`），所以 workflow 跑在 `windows-latest` 上。

```console
$ uv sync --frozen          # dev 组会带上 pytest
$ uv run pytest             # 跑所有套件
$ uv run python scripts/check_encoding.py
```

`tests/` 下的套件是独立程序，不是 pytest 模块：它们打印 `[PASS]` / `[FAIL]` /
`[SKIP]`，有东西失败就以非零码退出。`tests/test_suites.py` 把它们当子进程跑，
把输出翻译成 pytest 结果 —— 环境不满足的套件算 **skip**，已知会失败的检查算
xfail（严格的：缺陷修好的那天套件会变红，直到把标记从表里拿掉），其余算
**failure**。

### 编码检查

`scripts/check_encoding.py` 检查仓库里每个 `.py`、`.md`、`.toml`、`.yml`、
`.yaml`、`.json`、`.topo`、`.lock` 文件都是合法 UTF-8 且不带 BOM。它只看字节，
不解析任何东西。

BOM 值得抓：eNSP 会把带 BOM 的 `.topo` 读成**零台设备**，而且一声不吭 —— 和上面
那个 UTF-16 写入器一样的静默失败。`src/ensp_mcp/supervise.py` 就带过一个。

检查还会报 **U+FFFD**（替换字符）。它是合法 UTF-8，所以解码器猜错编码时它就
溜过去了 —— 而文件照样读得通，于是没人发现有个字符丢了。凡是人写的文本，它几
乎都是损坏；但 `.topo` 或 `evidence/` 下的文件可能故意带一个，所以这些是豁免的
（脚本里的 `REPLACEMENT_CHAR_EXEMPT_EXTENSIONS` 和
`REPLACEMENT_CHAR_EXEMPT_DIRS`）。

## 已知限制

* **屏幕类工具仅供诊断。** `ensp_console_screen` 是 guest 的 Linux 屏位图，
  `ensp_console_type` 是往 guest 的 Linux 控制台里打字，所以照样掉字符、
  照样拿不到文本；它们**不会**被用来读取设备状态，也**不会**在文本通道失败时
  兜底。请改用 `ensp_vrp_command`。
* **VRP 控制台同一时刻只服务一个客户端。** eNSP 客户端在驱动某台设备时
  会占着它的控制台会话，第二个客户端能连上但收不到东西。工具会如实报告，
  不会干等。
* **缺镜像的设备。** `NE40E`、`NE5000E`、`NE9000`、`CE6800`、`CE12800`、
  `CX`、`USG6000V` 需要 eNSP 安装包不带的外部镜像（`CE.img`、`NE40E.img`、
  `vfw_usg.vdi`…）。用到它们的拓扑本身是合法的，但设备要等镜像导入后才能启动。
* **偏 Windows。** 设备发现依赖 Windows 注册表和 `tasklist`；拓扑工具是通用的。

## 出处

所有测量都来自真实安装。

* [`evidence/agentd-protocol.md`](evidence/agentd-protocol.md) —— guest agent 的
  四条通道，通过反汇编客机的 `agentd` 二进制得出，并在活的客机上验证。
  （该二进制是 eNSP 镜像里的厂商文件，不随本仓库分发；文档给出了它的
  SHA-256 和提取方法。）
* [`evidence/boot_capture.log`](evidence/boot_capture.log) —— 从 VM 上电那一刻起
  抓取串口管道，由 [`evidence/capture_boot.py`](evidence/capture_boot.py) 生成。
* [`evidence/console-*.png`](evidence/) —— guest 的虚拟屏截图。

MIT 许可。
