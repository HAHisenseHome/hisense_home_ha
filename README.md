# Hisense Home (hisense_home)

Home Assistant custom integration for TVs running the HomeLink service: automatic LAN discovery, PIN-based pairing, MQTT over TLS remote control, app launcher, and one-click remote card setup on your dashboard.

把运行 **HomeLink** 服务的电视接入 Home Assistant 的自定义集成：局域网自动发现、PIN 码安全配对、MQTT over TLS 加密遥控、真实应用列表与启动，并可一键把遥控器卡片写入你的仪表盘。

## 功能特性

- **自动发现**：通过 mDNS（DNS-SD，服务类型 `_hitv-homelink-mqtt._tcp`）浏览电视端广播的记录，读取 TXT 的 `id`（deviceId，作唯一标识）、`tv_name`（电视名称）与 `port`（MQTT 实际端口，37771 为保底值）；缺少 `id` 的记录会被过滤
- **安全配对**：在电视端查看 PIN 码完成绑定；MQTT 账号密码由 PIN 码派生，通信全程 TLS 加密；PIN 通过后再用 `getdeviceinfo` 握手取回电视端持久 deviceId，既是设备唯一标识，也用于识别「这台电视是否已绑定」——已绑定就直接把新 IP 写回旧条目并提示绑定成功，不会产生重复条目
- **遥控实体（remote）**：连接状态实时映射为实体可用性，断线自动重连
- **遥控器卡片**：绑定过程中可选择目标仪表盘，自动写入由原生 grid + button 组成的遥控器视图
- **媒体播放器实体（media_player）**：展示电视真实应用列表，支持 `select_source` / `play_media` 启动应用；应用列表变化后自动刷新仪表盘中的应用宫格；获取失败（电视离线、MQTT 未连通或回推空列表）时自动回退到本地缓存的最后一次数据
- **MQTT 契约（2026-12 指令集）**：topic 前缀统一为 `/hisense_home_ha`，所有 topic 均不含设备标识；应用列表按 `{"type":"0"|"1","apps":[...]}` 回推（`0`=无更新，`1`=全量），`type=0` 时保留现有列表不重复写卡
- **send_command 服务**：向指定电视发送按键指令，可在自动化中调用
- **launch_app 服务**：按应用名或包名启动电视上的指定应用（不支持深链）
- **refresh_apps 服务**：重新拉取电视应用列表并刷新仪表盘应用宫格

## 环境要求

- Home Assistant（Home Assistant OS / Supervised / Container 均可）
- 电视与 Home Assistant 在**同一局域网**（网络需允许 UDP 5353 多播；Docker 用户请使用 host 网络模式）
- 电视端已安装并运行 HomeLink 应用

## 安装

### 方式一：HACS（推荐）

1. 打开 HACS → 右上角菜单（⋮）→ **自定义仓库 / Custom repositories**
2. 仓库地址填入 `https://github.com/HAHisenseHome/hisense_home_ha`，类别选择 **集成 / Integration**
3. 添加后在 HACS 中搜索 **Hisense** 安装
4. 重启 Home Assistant

### 方式二：手动安装

1. 在本仓库 Releases 页面下载最新版本
2. 将 `custom_components/hisense_home` 整个文件夹放入你的 `config/custom_components/` 目录
3. 重启 Home Assistant

## 配置使用

1. 设置 → 设备与服务 → 添加集成 → 搜索 **Hisense Home**
2. 等待自动扫描（约 5 秒），在列表中选中要添加的电视
3. 在电视端打开 HomeLink 应用，查看 PIN 码并填入表单
4. 选择要把遥控器卡片写入的仪表盘（也可以跳过）
5. 完成绑定后，仪表盘中即可看到遥控器；相关实体可在自动化中使用

绑定后大约 5~10 秒，电视会回推应用列表，媒体播放器实体与仪表盘中的应用宫格会自动刷新。

## 常见问题

| 现象 | 排查方向 |
|---|---|
| 扫描不到电视（5 秒内无响应） | 电视端只在 HomeLink 服务运行后才广播 `_hitv-homelink-mqtt._tcp`；确认电视已开机、HomeLink 已打开，且 HA 与电视同网段、允许 UDP 5353 多播（Docker 需 host 网络） |
| 发现到设备但提示不可用 | 该设备广播的端口没有在监听，可用 `nc -zv <电视IP> 37771` 验证；全部设备都不可达时会转入手动输入 IP |
| PIN 码验证失败 | 回到电视端 HomeLink 应用重新查看 PIN 码后再试 |
| 手动输入 IP 后提示「电视未返回设备标识」 | 说明能连上该 IP 但对方没应答设备标识请求，通常是不在同一局域网或 IP 填成了别的主机（如路由器、NAS）。确认 HA 与电视同网段、IP 是电视本机地址后重新提交；此路径不会用 IP 顶替设备标识建条目 |
| 提示“该电视已绑定” | 删除已有集成条目后重新添加 |
| 点遥控器按键弹「设备已离线，请确保 Home Assistant 与电视处于同一局域网，打开电视后再试」 | 卡片主实体 `remote.*` 处于 `unavailable`，说明电视端 HomeLink 的 MQTT 服务不可达：电视关机、HomeLink 被切到后台/被系统杀掉、电视与 HA 不在同一局域网，或电视 IP 变了。依次确认电视开机、HomeLink 在运行、`nc -zv <电视IP> 37771` 可通；电视换 IP 后重新走一次绑定即可把新地址写回旧条目 |
| 应用列表为空或应用宫格不刷新 | 确认 MQTT 已连接；在开发者工具中调用 `hisense_home.refresh_apps` 手动刷新。若电视离线，宫格会展示上一次成功获取的缓存列表（实体属性 `apps_source` 为 `cache`），电视重新连接并回推后自动切回实时数据 |

## 服务说明

### `hisense_home.send_command`

| 字段 | 必填 | 说明 |
|---|---|---|
| `device_id` | 是 | 目标电视的 device_id 或 entity_id |
| `command` | 是 | 按键名称，如 `KEY_OK`、`KEY_POWER`、`KEY_UP`、`KEY_VOLUMEUP` 等 |

支持的按键：`KEY_POWER`、`KEY_HOME`、`KEY_MENU`、`KEY_BACK`（返回）、`KEY_JUBAO`、`KEY_VOLUMEDOWN`、`KEY_VOLUMEUP`、`KEY_MUTE`、`KEY_UP`、`KEY_DOWN`、`KEY_LEFT`、`KEY_RIGHT`、`KEY_OK`、`KEY_SOURCE`、`KEY_AV`

### `hisense_home.launch_app`

| 字段 | 必填 | 说明 |
|---|---|---|
| `device_id` | 是 | 目标电视的 device_id 或 entity_id |
| `app_id` | 是 | 应用名（如爱奇艺）或包名（`com.qiyi.video`） |

### `hisense_home.refresh_apps`

| 字段 | 必填 | 说明 |
|---|---|---|
| `device_id` | 是 | 目标电视的 device_id 或 entity_id |

## 反馈

使用中遇到问题，欢迎在本仓库 [Issues](https://github.com/HAHisenseHome/hisense_home_ha/issues) 中反馈。
