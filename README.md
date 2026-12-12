# 校园内网直播系统 · Campus LAN Live Streaming

一套面向**校园内网**的多楼层直播分发系统。一台主机负责收流，若干台"从机"（边缘节点）把画面送到不同楼宇，观众用浏览器打开页面即可观看，无需安装任何软件。

> 本项目是基于开源流媒体服务器 [SRS (Simple Realtime Server)](https://github.com/ossrs/srs) 的二次开发与工程封装，与 OSSRS 官方无隶属关系。
> 面向内网自用场景，**不是通用流媒体产品，主要使用环境在内网**，请按自己的环境调整。
> 对于观众来说设计的界面非常简单，不会对用户造成很大的学习成本，面向用户的界面非常的言简意赅
> 本项目含有AI设计的元素，作为一个**可参考的思路供大家参考**在真正生产环境使用中**一定注意安全审查**
> **不！推！荐！直接暴露在公网使用，设计的意图就是在安全可控的内网，大局域网内使用，当然了如果想在公网使用肯定难不倒各路大佬，但是**
> **如果真的要在公网环境下，使用请各位大佬仔细进行安全审查**
> 这是我作为小白“伪开发者”利用其他的开源项目二创做的第一个项目，AI化稍微比较严重，代码可能写的一塌糊涂，界面可能并不是那么的精美，即使是这样
> 它是用心（和AI）做的，对于我来说意义非凡
> 还是希望可能有某一部分的设计或者是解决办法可以帮到其他人
> 在这里给大家鞠躬了！轻点喷，谢谢！

## 叨叨几句
创作的初衷是为了解决关于视频画面传输的问题，其实就是为了看直播，局域网内通过网络传输画面，就像闭路电视一样，当然我知道肯定会有很多方案
是比我目前这个方案更好更完善的，我这个作品有什么优点？不花钱，这貌似是最大的优点了，随便找几台有千兆网卡的破电脑装上Ubuntu就能用，本质上就是一
个网络转发，只不过转发的是实时的画面，你想直播什么貌似都可以，机器只负责转发，不负责解码，所以机器看不懂你直播的是什么，可能这个作品针对性很强，
因为和我的工况完美契合，总之，很多思路如果能帮到大家就好，就这样，所有的东西都在这里了。

---

## 功能特性

- **一台主机 + 多台从机**：从机按需回源，只有真正有人看时才向主机拉流，节省带宽；
- **浏览器直接观看**：HTTP-FLV 低延迟播放，播放页无需登录；
- **多频道**：控制台可建多个频道，每个频道独立推流密钥；
- **推流鉴权**：通过 SRS 的 `on_publish` / `on_unpublish` 回调校验密钥，未授权推不上来；
- **统一入口**：所有对外访问都经过 nginx（默认 8888），SRS 与鉴权服务只监听本机；
- **控制台**：实时监控、服务器状态、从机管理、日志、观看统计、告警、录制；
- **观看统计**：按场次记录峰值/设备数与各线路人数，可导出 CSV；推流端断线重连的碎片场次自动合并；
- **告警通知**：邮件 / 企业微信 / 飞书，支持多个收件人与多个机器人，带冷却与每日上限；
- **完整的中文部署与排障手册**。

![控制台实时监控](docs/images/console-monitor.png)

## 架构

```
                      观众（浏览器）
                            │  http://主机:8888/live/ 或 从机:8888/live/
                            ▼
              ┌──────────────────────────┐
              │  nginx（唯一对外入口 8888）│
              └───────┬──────────┬───────┘
                      │          │
             ┌────────▼───┐  ┌───▼─────────────┐
             │ Flask 鉴权  │  │  SRS 6（RTMP 收流 │
             │ /control   │  │  HTTP-FLV 分发）  │
             │ 控制台 API  │  └───┬─────────────┘
             └────────────┘      │ 边缘回源（有人看才拉）
                                 ▼
              ┌──────────────────────────────────────┐
              │ 从机 × N：nginx + SRS edge + agent    │
              │ 负责把流分发给各楼宇的观众             │
              └──────────────────────────────────────┘
```

更细的组件、端口与数据流见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 目录结构

```
.
├── src/
│   ├── host/                 # 主机发布包：install.sh + deploy/(19 个模板) + filemap
│   │   └── vars.conf.example # 参数示例（复制为 vars.conf 后修改）
│   └── edge/                 # 从机发布包：install.sh + 程序 + deploy/ + web/
├── docs/
│   ├── ARCHITECTURE.md       # 架构与数据流
│   ├── 主机部署手册.md        # 主机安装、配置、日常运维
│   └── 从机部署手册.md        # 从机安装、网络排障
├── tools/                    # 简易并发观看压测脚本（Windows）
├── THIRD-PARTY-LICENSES/     # 第三方许可证（SRS 的 MIT 原文）
├── CHANGELOG.md
├── NOTICE
└── LICENSE
```

## 快速开始

前提：Ubuntu 22.04 / 24.04（或相近版本）、已安装 Docker、内网有一台可做服务端的机器。

**主机**

```bash
# 1. 把 src/host 整个目录拷到服务器上（例如 ~/live-host）
cd ~/live-host
# 2. 生成参数文件，按自己的环境修改（IP、用户、各种 change-me 的凭据）
cp vars.conf.example vars.conf
nano vars.conf
# 3. 安装（脚本会提示确认；--dry-run 可先只看不改）
sudo bash install.sh
# 4. 打开控制台
#    http://<服务器IP>:8888/console.html
```

装完后在「推流设置」里创建频道，用 OBS 推流：

```
rtmp://<服务器IP>/live/<频道名>?secret=<推流密钥>
```

**从机**（多楼层分发时）——务必**先装好主机、再装从机**：

```bash
cd ~/live-edge
sudo bash install.sh
```

详细步骤、参数含义、常见故障见 `docs/主机部署手册.md`、`docs/从机部署手册.md`。

> 离线安装：`install.sh --image-tar=/path/image.tar.gz` 可导入离线镜像；`--offline` 表示完全离线。

## 安全说明

- 控制台需要登录（Flask 会话 + PBKDF2 加盐哈希）；观众观看页面无需登录；
- SRS 的 RTMP（1935）、HTTP API（1985）、Web（8080）与鉴权服务（5000）默认只监听本机，对外只开 nginx 的 8888；
- **从机的 SRS 原生控制台与 `/api/` 只允许从机本机访问**，避免内网任意人踢人/停流；远程排障用 SSH 隧道；
- 示例密码（如 `admin123`）仅用于首次登录，**装完必须修改**；
- 本系统设计为**内网使用**，不建议直接暴露公网；若需公网访问，请自行加 TLS、访问控制与审计。

## 已知限制

- 面向校园多楼宇场景定制，频道/从机流程偏"单一单位自用"；
- 单主机收流，主机故障期间直播会中断（从机已有画面不受影响）；
- 统计中的"最高在线 = 主机峰值 + 各线路峰值之和"，是上限口径，不等于同一秒的并发数；
- 录制功能默认关闭，开启后请自行注意磁盘容量与合规要求。

## 界面截图

### 观众端

| 主页（选频道） | 观看页 |
|---|---|
| ![主页](docs/images/index-home.png) | ![观看页](docs/images/viewer-index.png) |

### 控制台

| 登录 | 实时监控 |
|---|---|
| ![登录](docs/images/console-login.png) | ![实时监控](docs/images/console-monitor.png) |

| 推流设置 | 服务器状态 |
|---|---|
| ![推流设置](docs/images/console-stream.png) | ![服务器状态](docs/images/console-server.png) |

| 从机列表 | 录制 |
|---|---|
| ![从机列表](docs/images/console-server-2.png) | ![录制](docs/images/console-record.png) |

### 告警

![告警](docs/images/console-alert.png)

## 致谢

本项目的流媒体能力来自 **SRS（Simple Realtime Server）**，由 **杨成立先生（Winlin）** 发起并主持开发，以 MIT 许可证发布。
谨向杨成立先生及 SRS 社区全体贡献者致以最诚挚的敬意与感谢。

同时感谢 flv.js、nginx、Flask、Docker、Python、Ubuntu 等开源项目。详见 [NOTICE](NOTICE)。

## 许可证

本项目以 [MIT](LICENSE) 许可证发布。第三方组件的许可证见 [NOTICE](NOTICE) 与 `THIRD-PARTY-LICENSES/`。

---

## English summary

A self-hosted live streaming system for **campus LANs**: one origin server ingests RTMP from OBS, several edge nodes distribute the stream to different buildings, and viewers watch in a browser (HTTP-FLV) with no client software. Built on top of [SRS](https://github.com/ossrs/srs) (MIT). Includes a web console (monitoring, edge management, viewer statistics, alerting, recording) and beginner-oriented Chinese deployment manuals.

It is a derivative engineering work tailored to one campus scenario, **not a general-purpose streaming product**. See `docs/ARCHITECTURE.md` for design details. Licensed under MIT; third-party notices in `NOTICE`.
