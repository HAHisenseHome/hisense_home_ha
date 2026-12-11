# HiHome (hi_home)

Home Assistant custom integration for TVs running the HomeLink service: automatic LAN discovery, PIN-based pairing, MQTT over TLS remote control, app launcher, and one-click remote card setup on your dashboard.

把运行 **HomeLink** 服务的电视接入 Home Assistant 的自定义集成：局域网自动发现、PIN 码安全配对、MQTT over TLS 加密遥控、真实应用列表与启动，并可一键把遥控器卡片写入你的仪表盘。

## 功能特性

- **自动发现**：自动扫描局域网内运行 HomeLink 的电视，无需手动填写 IP；未广播或扫描不到时可手动输入 IP 继续绑定
- **安全配对**：在电视端查看 PIN 码即可完成绑定，配对后通信自动加密
- **遥控实体（remote）**：提供遥控实体，显示连接状态，断线自动重连
- **遥控器卡片**：绑定时可一键生成遥控器页面（原生卡片，无需安装额外前端资源）
- **媒体播放器实体（media_player）**：展示电视真实应用列表，可直接选应用启动；电视离线时显示上次缓存的列表
- **三个服务**：`send_command`（发送按键）、`launch_app`（启动应用）、`refresh_apps`（刷新应用列表），详见下文「服务说明」

## 环境要求

- Home Assistant（Home Assistant OS / Supervised / Container 均可）
- 电视与 Home Assistant 在**同一局域网**（网络需允许 UDP 5353 多播；Docker 用户请使用 host 网络模式）
- 电视端已安装并运行 HomeLink 应用

## 安装

### 方式一：HACS（推荐）

1. 打开 HACS → 右上角菜单（⋮）→ **自定义仓库 / Custom repositories**
2. 仓库地址填入 `https://github.com/HAHiHome/hi_home_ha`，类别选择 **集成 / Integration**
3. 添加后在 HACS 中搜索 **HiHome** 安装
4. 重启 Home Assistant

### 方式二：手动安装

1. 在本仓库 Releases 页面下载最新版本
2. 将 `custom_components/hi_home` 整个文件夹放入你的 `config/custom_components/` 目录
3. 重启 Home Assistant

## 配置使用

1. 设置 → 设备与服务 → 添加集成 → 搜索 **HiHome**
2. 等待自动扫描（约 5 秒），在列表中选中要添加的电视
3. 在电视端打开「Hi投屏」应用，选择 **HomeAssistant** 卡片，查看 PIN 码并填入表单
4. 选择遥控器卡片的放置位置：**新建独立仪表盘**（默认，为这台电视创建专属盘）、**其他仪表盘**（写入其第一个标签页）、或**跳过**
5. 完成绑定后，仪表盘中即可看到遥控器；相关实体可在自动化中使用

绑定后大约 5~10 秒，电视会自动同步应用列表，媒体播放器实体与仪表盘中的应用宫格随之刷新。

## 常见问题


| 现象                         | 排查方向                                                                                                                                                         |
| ---------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 扫描不到电视（5 秒内无响应） | 电视端只在 HomeLink 服务运行后才对外广播；确认电视已开机、HomeLink 已打开，且 HA 与电视同网段、允许 UDP 5353 多播（Docker 需 host 网络；诊断时可核对 mDNS 服务） |
| 发现到设备但提示不可用       | 该设备广播的端口没有在监听，可用`nc -zv <电视IP> 37771` 验证；全部设备都不可达时会转入手动输入 IP                                                                |
| PIN 码验证失败               | 回到电视端「Hi投屏」应用，选择 HomeAssistant 卡片重新查看 PIN 码后再试                                                                                           |
| 该电视已绑定、无法再次添加   | 已绑定的电视不会出现在可选列表里（会转入手动输入 IP 表单并列出已绑定设备）；如需重新绑定，先在「设置 → 设备与服务」删除该条目                                   |
| 应用列表为空或应用宫格不刷新 | 确认 MQTT 已连接；在开发者工具中调用`hi_home.refresh_apps` 手动刷新。若电视离线，会展示上一次成功获取的缓存列表，电视恢复后自动切回实时数据                      |

## 服务说明

### `hi_home.send_command`


| 字段        | 必填 | 说明                                                           |
| ----------- | ---- | -------------------------------------------------------------- |
| `device_id` | 是   | 目标电视的 device_id 或 entity_id                              |
| `command`   | 是   | 按键名称，如`KEY_OK`、`KEY_POWER`、`KEY_UP`、`KEY_VOLUMEUP` 等 |

支持的按键：`KEY_POWER`、`KEY_HOME`、`KEY_MENU`、`KEY_BACK`（返回）、`KEY_RETURNS`、`KEY_JUBAO`、`KEY_VOLUMEDOWN`、`KEY_VOLUMEUP`、`KEY_MUTE`、`KEY_UP`、`KEY_DOWN`、`KEY_LEFT`、`KEY_RIGHT`、`KEY_OK`、`KEY_SOURCE`、`KEY_AV`

### `hi_home.launch_app`


| 字段        | 必填 | 说明                                         |
| ----------- | ---- | -------------------------------------------- |
| `device_id` | 是   | 目标电视的 device_id 或 entity_id            |
| `app_id`    | 是   | 应用名（如爱奇艺）或包名（`com.qiyi.video`） |

### `hi_home.refresh_apps`

仅需 `device_id`（目标电视的 device_id 或 entity_id），重新拉取应用列表并刷新仪表盘中的应用宫格。

## 反馈

使用中遇到问题，欢迎在本仓库 [Issues](https://github.com/HAHisenseHome/hisense_home_ha/issues) 中反馈。

## 维护者

发版流程（改 `manifest.json` 版本号 → 两个 CI 全绿 → 发布 GitHub Release）与 HACS 默认收录的 PR 提交流程、CI 失败对照表，见 [CONTRIBUTING.md](CONTRIBUTING.md)。
