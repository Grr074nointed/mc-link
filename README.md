# MC Link · 我的世界联机工具

[![Release](https://img.shields.io/github/v/release/Grr074nointed/mc-link?label=release)](https://github.com/Grr074nointed/mc-link/releases)
[![License](https://img.shields.io/github/license/Grr074nointed/mc-link)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)

纯 Python 标准库实现的《我的世界》开服 + 联机工具，零第三方依赖。带一个本地网页控制台，可以一键下载/启动服务端、看在线玩家、发控制台指令、改世界配置、备份存档，并自带**中继穿透**：把本机服务端映射到公网端口，朋友**不用装任何软件**，游戏里直接「添加服务器」就能进。**默认离线模式**，离线账号 / 第三方启动器（PCL2、HMCL、BakaXL 等）也能直接联机。

![MC Link 控制台](docs/preview.png)

> **第一次用？看 [图解上手教程](docs/图解上手.md)（7 张图，3 分钟看懂：先开服 → 选联机方式 → 发地址）。** 也可直接打开 [docs/图解上手.html](docs/图解上手.html) 阅读。

## 功能一览

| 模块 | 说明 |
| --- | --- |
| 服务端管理 | 从 Mojang 官方源下载指定版本服务端（自动 SHA1 校验）、选择版本/内存、一键启动/停止/重启、实时控制台（支持指令输入与快捷指令） |
| 离线账号联机 | 默认 `online-mode=false` + `enforce-secure-profile=false`，离线账号直接进服；控制台可一键切换「离线模式 / 正版验证」，启动时自动纠正不兼容的配置 |
| 在线玩家 | 内置 Minecraft Server List Ping 协议，实时显示在线人数、玩家列表、MOTD、版本与延迟 |
| 公网联机（中继） | 自带 `relay` 中继服务器 + 房主隧道客户端：自动分配公网端口、支持自定义房间码、多玩家并发转发；内置心跳与延迟显示、断线 0.6s 起快速重连、TCP_NODELAY 低延迟、开房前一键「测试延迟」、开房后一键「复制邀请文案」 |
| 局域网直连 | 自动列出本机局域网 IP，一键复制 `IP:端口` 给同 Wi-Fi 的朋友 |
| 世界配置 | 可视化编辑 `server.properties`（MOTD 颜色代码、人数、模式、难度、PVP、视距、白名单等），保留原文件注释与顺序 |
| 存档备份 | 一键打包 `world/` 为 zip、列表查看、一键恢复（运行中可热备份：先 `save-all flush`，自动跳过被占用文件；恢复先解压到临时目录再替换，失败自动回滚） |

## 离线账号怎么联机

工具默认就是**离线模式**（`server.properties` 里 `online-mode=false`、`enforce-secure-profile=false`），不需要额外设置：

1. 房主：正常启动服务器（控制台「账号模式」保持「离线模式」即可）。
2. 朋友：打开 PCL2 / HMCL / BakaXL 等启动器 → 选**离线登录** → 输入游戏名字（2-16 位字母、数字或下划线，不能重名）→ 启动和服务器**相同的版本**。
3. 游戏里进入「多人游戏 → 添加服务器」，填房主给的地址（中继地址或局域网 `IP:25565`）加入即可。

说明：

- 正版账号也能进离线模式的服务器；离线模式服务器不校验正版身份，**任何知道地址的人都能用任意名字进服**，建议只把地址发给熟人，或开启白名单。离线模式下给**没进过服**的玩家直接 `whitelist add 玩家名` 会写入随机 UUID（原版行为），他仍会被踢：请先 `whitelist off` 让他进一次，在他**在线时**执行 `whitelist add 玩家名`，再 `whitelist on`。
- 离线账号的 UUID 由名字计算，改名等于换人（背包、权限不继承）。
- 从正版验证切回离线模式、或使用原版服务端生成的旧配置时，工具会在启动前自动把 `enforce-secure-profile` 纠正为 `false`，避免离线客户端无法聊天或被踢。
- 如果服务器切到「正版验证」，离线账号会被拒绝登录（提示 Invalid session / 未认证），切回「离线模式」并重启服务器即可。

## 快速开始

环境要求：**Python 3.10+**。Java **不用手动装**——首次启动服务器时工具会读取该版本要求的 Java 大版本（如 26.4 需要 Java 25），自动下载对应的便携版 Adoptium Temurin JRE 到 `data/java/` 并解压使用；也可以自己装 [Adoptium Temurin](https://adoptium.net/)。更口语化的上手步骤见 **[使用说明.md](使用说明.md)**。

> 不想克隆仓库？直接到 **[Releases](https://github.com/Grr074nointed/mc-link/releases)** 下载 `mc-link-v*.zip`，解压后双击 `run.bat` 即可。

```bash
# Windows 直接双击 run.bat，或者：
python mc_link.py
```

浏览器会自动打开 `http://127.0.0.1:8765`（端口被占用时自动顺延）。

1. 在「服务端控制」里确认已勾选同意 Minecraft EULA，点 **▶ 启动服务器**。首次会下载服务端（约 60 MB）并生成世界，稍等片刻。
2. 启动后「在线玩家」会显示实时状态；在「服务端控制台」可以输入 `list`、`op 玩家名`、`say 内容` 等指令。
3. 朋友怎么进？两种方式：
   - **同一局域网 / 路由器已做 25565 端口转发**：把「联机大厅」下方显示的 `192.168.x.x:25565` 发给朋友。
   - **异地公网联机**：需要一个中继（见下一节）。

## 公网联机：部署中继

中继只是一条转发通道，放在任意一台有公网 IP 的机器上即可（云服务器 / 有公网 IP 的 NAS / 软路由都行）。

```bash
# 在中继机器上（把整个 mc-link 文件夹传上去）
python mc_link.py relay --port 7000 --range 30000-30010 --public-host 你的公网IP
```

- `--port 7000`：控制端口，房主客户端连这个。
- `--range 30000-30010`：房间端口池，每个房间占一个，范围多大就能同时开多少个房间。
- `--public-host`：会原样显示给房主/朋友的中继公网 IP 或域名。
- 防火墙 / 云安全组需要放行 **TCP 7000** 和 **TCP 30000-30010**。

然后在本机控制台的「联机大厅」里填中继地址和端口（房间码可选），可先点 **测试延迟** 确认中继可达（显示 TCP 延迟或具体失败原因），再点 **开启联机房间**。页面会给出一个类似 `你的公网IP:30001` 的地址，点 **复制地址** 或 **复制邀请文案**（带版本号和离线登录步骤）发给朋友，他们在游戏里「多人游戏 → 添加服务器」粘贴即可。房主关闭控制台或点「关闭房间」后端口自动释放。

> 房间开着时会实时显示到中继的心跳延迟；中继与房主双方都有心跳超时检测（房主 32s 无回包、中继 45s 无心跳即判定掉线），房主侧会自动快速重连、房间地址保持不变。如果朋友接入失败（比如本机服务端还没启动），大厅会直接提示原因。

> 长期运行中继可以用 `nohup python mc_link.py relay ... &`，或者写一个 systemd 服务；中继只做流量转发，不落盘任何数据。

## 常见问题

**朋友连不上？**
1. 确认房主的服务端处于「运行中」，且中继显示「已开启」。
2. 确认中继机器的安全组放行了控制端口和对应房间端口（`30000-30010`）。
3. 朋友要填的是**房间地址**（如 `1.2.3.4:30001`），不是中继控制端口 `7000`。
4. 如果朋友用第三方启动器 / 离线账号，确认「账号模式」是「离线模式」并重启过服务器（对应 `online-mode=false` + `enforce-secure-profile=false`，默认就是这样）。
5. 朋友客户端版本要和服务器版本一致（控制台「游戏版本」可切换，最新正式版或指定版本）。
6. 看联机大厅里的提示：服务器没启动时会有黄色提醒；朋友尝试连接但本机服务端不可达时，会显示具体原因（如端口不对、本机服务端没开）。
7. 不确定中继通不通？在空闲界面点「测试延迟」，会直接告诉你延迟或失败原因（域名解析失败 / 连接被拒绝 / 超时）。

**提示未检测到 Java？**
不用管，直接点「启动服务器」即可：工具会按服务端版本要求自动下载便携版 Java（如 26.4 需 Java 25）到 `data/java/`（约 45 MB，仅首次）。如果自动下载因网络失败，再手动装对应版本 Java 后点「重新检测」，或把 `java.exe` 的完整路径填进 `data/config.json` 的 `java_path` 字段。

**端口被占用 / 想换端口？**
在「服务端控制」里直接改端口即可（写入 `server.properties`，重启后生效）。如果联机房间开着，需要关掉重开。

**服务器运行中能备份吗？**
可以，直接点「备份存档」就是热备份：工具会先 `save-off` + `save-all flush` 让世界落盘，再打包；Java 独占的 `session.lock` 等被占用文件会自动跳过（服务端重启时会自动重建，不影响恢复）。要 100% 一致的存档，仍建议停服后备份。恢复备份必须先停止服务器；恢复会先解压到临时目录，失败自动回滚原存档。

**安全提示**
- 中继转发的是原始 TCP 流量，本身不做加密；正版验证开启时 MC 协议自身会加密，离线模式则是明文。请勿使用不可信的中继。
- 服务端由你本机运行，EULA 需要你自己确认同意；请勿把控制台暴露到公网（默认只监听 `127.0.0.1`）。

## 目录结构

```
mc-link/
├─ mc_link.py              # 入口：网页控制台（默认） / relay 子命令
├─ run.bat                 # Windows 双击启动
├─ CHANGELOG.md           # 更新日志
├─ 使用说明.md              # 上手步骤 / 常见问题（口语版）
├─ docs/                   # 界面截图、图解教程（图解上手.md/.html + tutorial/）、实测报告（测试报告.md）与原始数据（testing/）
├─ mclink/
│  ├─ server.py            # 服务端下载、启停、日志、properties、备份
│  ├─ ping.py              # Minecraft Server List Ping 协议
│  ├─ relay.py             # 中继服务器（asyncio）
│  ├─ tunnel_client.py     # 房主隧道客户端（独立线程事件循环）
│  ├─ tunnel_proto.py      # 控制行 JSON + 二进制帧协议
│  ├─ web.py               # HTTP API + 静态资源服务
│  └─ static/              # 控制台页面（index.html / style.css / app.js）
├─ tests/test_core.py      # 单元测试（24 项，含中继端到端、心跳延迟、中继探测）
├─ tools/build_release.py  # 构建发布包（不打进发布包）
└─ data/                   # 运行数据（自动生成，不随发布包分发）
   ├─ server/              # 服务端目录（server.jar、server.properties、world/ …）
   ├─ cache/               # 版本清单、服务端与 Java 运行时缓存
   ├─ java/                # 便携版 Java 运行时（首次启动按版本要求自动下载解压）
   ├─ backups/             # 存档备份 zip
   └─ config.json          # 工具配置
```

## 开发与测试

```bash
python -m unittest discover -s tests -v
```

测试覆盖：properties 转义与读写、MOTD 颜色代码、离线模式默认值与模式切换（`enforce-secure-profile` 自动纠正）、便携版 Java 发现与版本匹配（按 `javaVersion.majorVersion` 选择 Java 大版本）、Server List Ping（假服务端）、中继隧道（回显、400KB 大包、4 路并发、房间码冲突、停止后端口释放、心跳延迟测量、本机服务端未启动时的玩家失败提示）、中继可达性探测、备份与恢复（含运行中热备份跳过被占用文件）、配置持久化。

## 实测

实测报告见 [docs/测试报告.md](docs/测试报告.md)（真实 26.1 服务端 + 真实协议客户端，覆盖离线登录、5 人并发、中继联机、断线重连、热备份恢复等 9 个场景），原始数据在 `docs/testing/`。

## 打包发布

```bash
python tools/build_release.py
# → dist/mc-link-v<版本>.zip 与 dist/mc-link-v<版本>.zip.sha256
```

发布包只包含源码、文档与截图，**不含 `data/`**（服务端、便携版 Java、存档等会在首次运行时自动准备）。版本号取自 `mclink/__init__.py`。

## 命令行参数

```
python mc_link.py [--port 8765] [--host 127.0.0.1] [--data-dir ./data] [--no-browser]

python mc_link.py relay [--host 0.0.0.0] [--port 7000] [--range 30000-30010] [--public-host 1.2.3.4]
```
