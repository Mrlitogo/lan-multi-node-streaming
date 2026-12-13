# 局域网多节点流媒体分发系统 · LAN Multi-Node Streaming Distribution

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/Mrlitogo/lan-multi-node-streaming)](https://github.com/Mrlitogo/lan-multi-node-streaming/releases)

一套面向**局域网**的多区域直播分发系统。一台主机负责收流，若干台"从机"（边缘节点）把画面送到不同区域，观众用浏览器打开页面即可观看，无需安装任何软件。

> 本项目是基于开源流媒体服务器 [SRS (Simple Realtime Server)](https://github.com/ossrs/srs) 的二次开发与工程封装，与 OSSRS 官方无隶属关系。
> 面向局域网自用场景，**不是通用流媒体产品**，请按自己的环境调整。

# 唠几句

创作的初衷是为了解决局域网内通过网络传输画面，就是内网直播，学校下使用的场景可能较多，就像闭路电视一样，当然肯定会有很多解决方案和商业化产品是比我目前这个方案更好更完善的，你问我这个作品有什么优点？不花钱，这~~貌似~~是最大的优点，随便找几台有千兆网卡的破电脑装上Ubuntu就能用，配置不用太高，有主机和从机这个设计，可以用来分担流量，而且不需要复杂的部署流程，我做了部署脚本，能实现超简易部署，作品针对性很强，和我的工况完美契合，总之，很多思路如果能帮到大家就好，就这样，所有的东西都在这里了。

本项目含有部分AI设计的元素，作为一个可参考的思路供大家参考。 不！推！荐！直接暴露在公网使用，设计的意图就是在安全可控的内网，大局域网内使用，如果和你的工况符合，那我觉得这套系统非常适合你，目前这套服务已经实装在了真正的不公开的内网生产环境中使用，目前的运行稳定，内网用用还是非常好用的，当然了如果想在公网使用肯定难不倒各路大佬，但是

**再次提醒：真的要在公网环境下使用的话，请各位大佬仔细进行安全审查；**

这是我作为小白“伪开发者”利用其他的开源项目二创做的第一个项目，界面可能并不是那么的精美，但够用！好用！即使是这样，它是用心（和AI）做的，对于我来说意义非凡，还是希望可能有某一部分的设计或者是解决办法可以帮到其他人。

在这里给大家鞠躬了！轻点喷，谢谢！

My Email： mrlitogogithub（at）163.com

---

## 功能特性

- **主机从机简易化部署**：无论部署的是主机还是从机，均有对应的超简易版部署脚本，小白稍微研究一下没什么问题；
- **一台主机 + 多台从机**：从机按需回源，只有真正有人看时才向主机拉流，节省带宽；
- **浏览器直接观看**：HTTP-FLV 低延迟播放，播放页无需登录；
- **多频道**：控制台可建多个频道，每个频道独立推流密钥；
- **推流鉴权**：通过 SRS 的 `on_publish` / `on_unpublish` 回调校验密钥，未授权推不上来；
- **统一入口**：所有对外访问都经过 nginx（默认 8888），SRS 与鉴权服务只监听本机；
- **控制台**：实时监控、服务器状态、从机管理、日志、观看统计、告警、录制；
- **观看统计**：按场次记录峰值/设备数与各线路人数，可导出 CSV；推流端断线重连的碎片场次自动合并；
- **告警通知**：邮件 / 企业微信 / 飞书，支持多个收件人与多个机器人，带冷却与每日上限；
- **完整的中文部署与排障手册**。

## 实际生产项目中的压力测试数据，供大家参考
**主机，从机的配置：**
以最低配置为例，CPU为赛扬的G1620，2.7GHz，双核处理器；内存DDR3 4GB；硬盘随便找个128G以上的就行，目前主机用的是两块1TB西数的机械蓝盘（如果你想要录制功能多堆几块机械够用），从机用的都是单块500G的西数蓝盘，录制这个功能只在主机上产生数据，所以堆料堆在主机就行，从机只负责分发网络数据，不产生数据，所以主从机用Ubuntu的22.04、24.04LTS、26.04LTS这些稳如老狗的版本基本上能做到免维护（目前环境用的是26.04LTS）Docker用的是29.9.2/V5.6.1，网卡均为千兆，~~机箱你要是不嫌弃找个鞋盒子多放几个风扇就行~~。

**目前用的最高配置：**
CPU为i3-4150 4核心，内存DDR3 4G+4G 硬盘为西数1T蓝盘*2，Ubuntu版本与Docker版本同上

其实配置都没有好在哪里去，这套软件占用资源非常少，使用Ubuntu这种稳如老狗的系统非常合适，找几台破电脑就能花小钱办大事。

**直播视频流规格**
以单个节点为例，视频流规格为1080P 29.97fps 码率8000-10000mbps可变码率（VBR），实际测试最大可以承载约70-75个终端观看，如果降低码率还能承载更多的终端，测试的视频是循环播放一部武打片，以用来测试变码流下的稳定性，测试约105小时未断流（~~测到106小时不想测了，太熬人了，但应该没有什么直播能直播到105小时吧~~）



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
              │ 负责把流分发给各区域的观众             │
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

**从机**（多区域分发时）——务必**先装好主机、再装从机**：

```bash
cd ~/live-edge
sudo bash install.sh
```

详细步骤、参数含义、常见故障见 `docs/主机部署手册.md`、`docs/从机部署手册.md`。

主要的工作流就是将视频流推送到主机，由主机把视频流分发到从机，观众在从机拉流观看，主机主要承担一个工作台和录制、分发流的工作，当然主机本身也可以作为一个观看节点来播放，按照实际情况调整就可以**从机的部署位置建议分散布置，在物理距离上的近一点能减少一点因为网络物理距离带来的延迟**

技术细节见 [架构说明](docs/ARCHITECTURE.md)。

## 文档导航

| 文档 | 说明 |
| --- | --- |
| [使用手册](docs/使用手册.md) | 面向新手：怎么用（不含安装） |
| [架构说明](docs/ARCHITECTURE.md) | 组件、端口、数据流与工作原理 |
| [主机部署手册](docs/主机部署手册.md) | 主机安装、配置、排障 |
| [从机部署手册](docs/从机部署手册.md) | 从机安装、网络排障 |

> 离线安装：`install.sh --image-tar=/path/image.tar.gz` 可导入离线镜像；`--offline` 表示完全离线。

## 安全说明

- 控制台需要登录（Flask 会话 + PBKDF2 加盐哈希）；观众观看页面无需登录；
- SRS 的 RTMP（1935）、HTTP API（1985）、Web（8080）与鉴权服务（5000）默认只监听本机，对外只开 nginx 的 8888；
- **从机的 SRS 原生控制台与 `/api/` 只允许从机本机访问**，避免内网任意人踢人/停流；远程排障用 SSH 隧道；
- 示例密码（如 `admin123`）仅用于首次登录，**装完必须修改**；
- 本系统设计为**内网使用**，不建议直接暴露公网；若需公网访问，请自行加 TLS、访问控制与审计。

## 已知限制

- 面向局域网多区域场景定制，频道/从机流程偏"单一单位自用"；
- 单主机收流，主机故障期间直播会中断（从机已有画面不受影响）；
- 统计中的"最高在线 = 主机峰值 + 各线路峰值之和"，是上限口径，不等于同一秒的并发数；
- 录制功能默认关闭，开启后请自行注意磁盘容量与合规要求。

## 界面截图

| 观众主页 | 观看页 |
|---|---|
| ![观众主页](docs/images/index-home.png) | ![观看页](docs/images/viewer-index.png) |

| 登录 | 实时监控 |
|---|---|
| ![登录](docs/images/console-login.png) | ![实时监控](docs/images/console-monitor.png) |

| 推流设置 | 服务器状态 |
|---|---|
| ![推流设置](docs/images/console-stream.png) | ![服务器状态](docs/images/console-server.png) |

| 从机/资源 | 录制 |
|---|---|
| ![从机](docs/images/console-server-2.png) | ![录制](docs/images/console-record.png) |

![告警](docs/images/console-alert.png)

## 致谢

本项目的流媒体能力来自 **SRS（Simple Realtime Server）**，由 **杨成立先生（Winlin）** 发起并主持开发，以 MIT 许可证发布。
谨向杨成立先生及 SRS 社区全体贡献者致以最诚挚的敬意与感谢。

同时感谢 flv.js、nginx、Flask、Docker、Python、Ubuntu 等开源项目。详见 [NOTICE](NOTICE)。

## 许可证

本项目以 [MIT](LICENSE) 许可证发布。第三方组件的许可证见 [NOTICE](NOTICE) 与 `THIRD-PARTY-LICENSES/`。

---

## English summary

A self-hosted live streaming system for **LANs**: one origin server ingests RTMP from OBS, several edge nodes distribute the stream to different zones, and viewers watch in a browser (HTTP-FLV) with no client software. Built on top of [SRS](https://github.com/ossrs/srs) (MIT). Includes a web console (monitoring, edge management, viewer statistics, alerting, recording) and beginner-oriented Chinese deployment manuals.

It is a derivative engineering work tailored to a single-site LAN scenario, **not a general-purpose streaming product**. See `docs/ARCHITECTURE.md` for design details. Licensed under MIT; third-party notices in `NOTICE`.
