# 维护者指南（Contributing）

本文档面向仓库维护者，说明本集成的**发版流程**、**HACS 收录 PR 流程**，以及 CI 校验的常见失败与修法。面向使用者的安装/配置说明见 [README](README.md)。

---

## 1. 仓库结构与硬性约定

```
custom_components/hi_home/
├── manifest.json          # 必须：domain/name 在最前，其余键按字母序
├── strings.json           # 英文基准（唯一文案源）
├── translations/
│   ├── en.json            # 与 strings.json 内容保持一致
│   └── zh-Hans.json       # 简体中文翻译
├── brand/                 # icon.png 必需（HACS 品牌检查）
├── services.yaml          # 服务 UI 元数据（非必需，缺失不影响 CI）
└── *.py
hacs.json                  # 至少含 name
LICENSE                    # 必须是 OSI 认可、GitHub 可识别的许可证
.github/workflows/         # hacs.yml + hassfest.yml
```

不可违反的几条：

- `manifest.json` 的键顺序必须是 `domain` → `name` → 其余**字母序**，否则 hassfest 报 `Manifest keys are not sorted correctly`
- 实现了 `async_setup` 就必须定义 `CONFIG_SCHEMA`（本集成用 `cv.config_entry_only_config_schema(DOMAIN)`）
- 代码里用到 `hass.data["lovelace"]`，`dependencies` 必须声明 `lovelace`
- 翻译文案**不能出现 `<` / `>`**（hassfest 的 HTML 检查会把 `<TV name>` 之类当成标签）
- 本集成只能有一个 `custom_components/<domain>/` 目录，全部文件必须在里面
- HACS Action **不要加 `ignore`**：默认收录要求零 error、零 ignore

---

## 2. 提发版前：本地自检

```bash
# 1) manifest 合法性 + 键顺序
python3 -c "
import json
m=json.load(open('custom_components/hi_home/manifest.json'))
k=list(m.keys())
print('JSON OK, domain/name first:', k[0]=='domain' and k[1]=='name')
print('rest alphabetical:', k[2:]==sorted(k[2:]))
print('version:', m['version'])
"

# 2) 语法
python3 -m py_compile custom_components/hi_home/__init__.py

# 3) 三份翻译文件 key 路径、占位符、HTML 三重一致
python3 -c "
import json,re
def paths(d,p=''):
    r=set()
    for k,v in d.items():
        q=p+'/'+k; r.add(q); r|=paths(v,q) if isinstance(v,dict) else set()
    return r
def leaves(d,p=''):
    o={}
    for k,v in d.items():
        o.update(leaves(v,p+'/'+k) if isinstance(v,dict) else {p+'/'+k:v})
    return o
fs=['custom_components/hi_home/strings.json',
    'custom_components/hi_home/translations/en.json',
    'custom_components/hi_home/translations/zh-Hans.json']
ds=[json.load(open(f,encoding='utf-8')) for f in fs]
base=paths(ds[0])
for f,d in zip(fs,ds):
    ph=sorted(set(re.findall(r'\{(\w+)\}',json.dumps(d,ensure_ascii=False))))
    html=[k for k,v in leaves(d).items() if isinstance(v,str) and ('<' in v or '>' in v)]
    print(f, '| symdiff:', sorted(paths(d)^base), '| placeholders:', ph, '| html-like:', html)
print('en == strings:', ds[0]==ds[1])
"
```

三项都干净（`symdiff` 为 `[]`、`html-like` 为 `[]`、`en == strings: True`）再提发版。

---

## 3. 发版流程

### 3.1 常规发版（每次更新都走一遍）

1. 修改 `custom_components/hi_home/manifest.json` 的 `version`（如 `1.0.0` → `1.0.1`）
2. 提交并推送 `main`
3. 等两个 workflow 变绿：
   - `HACS Action`（`.github/workflows/hacs.yml`）
   - `Hassfest`（`.github/workflows/hassfest.yml`）
4. **在同一提交上**发布 GitHub Release（见 3.2）
5. 发布后核对 tag 指向的提交里版本号正确

> 顺序不能颠倒：HACS 官方要求"先让 Action 跑绿，再创建完整 Release"。

### 3.2 创建 Release

Releases → **Draft a new release**：

| 字段 | 填法 |
|---|---|
| Choose a tag | 输入与 manifest 一致的版本（`1.0.0` 或 `v1.0.0`），选 **Create new tag ... on publish** |
| Target | `main` |
| Release title | `HiHome <version>` |
| Previous tag / Generate release notes | 保持 `Auto`，首次发版不用点生成 |
| Description | 见下方模板 |
| Attach binaries | 留空（HACS 直接从 tag 源码取 `custom_components/`） |
| Release label | 选 `None`，**不要勾 Pre-release** |
| Set as the latest release | 保持默认（首次发布自动成为 latest） |

Release notes 模板：

```markdown
## HiHome <version>

### Highlights
- ...

### Installation
HACS -> Custom repositories -> `https://github.com/HAHiHome/hi_home_ha` -> category **Integration**

### Requirements
- The TV runs the HomeLink service and is on the same LAN as Home Assistant
- UDP 5353 multicast allowed (Docker users need host networking)
```

### 3.3 发版后核对

```bash
git fetch origin --tags --quiet
git ls-remote --tags origin                      # 应出现 refs/tags/<version>
git show <version>:custom_components/hi_home/manifest.json | grep version
```

三条必须一致：远端 tag 存在、tag 指向最新提交、tag 内 `version` 与 tag 名对应。

### 3.4 版本号与 tag 约定

- `manifest.json` 的 `version` 是 HACS 判断"是否有更新"的依据，Release tag 必须与之一致
- tag 风格（`1.0.0` 或 `v1.0.0`）任选，但**必须长期统一**，HACS 两种都能解析
- 只有 tag、没有 Release：HACS 会退化为用默认分支 commit 短哈希当版本，收录检查的 `Check releases` 也会失败

---

## 4. 提 PR 到 hacs/default（首次收录）

前置：仓库 public、未 archived、Issues 开启、Description 已填、Topics 非空、两个 Action 绿、已发 Release。

> 仓库**可以**继续放在组织 `HAHiHome` 下，HACS 对仓库归属没有限制。
> 限制只发生在 fork 这一步：必须用**个人账号**（`HiHomeHA`）fork `hacs/default` 并提 PR。
> 原因是组织账号 fork 出来的 PR 无法勾选「Allow edits by maintainers」，维护者改不动你的 PR，会被直接关闭。

1. 用**个人 GitHub 账号**（`HiHomeHA`）fork `hacs/default`
2. 从 `master` 新建分支，例如 `add-hi-home`
3. 编辑根目录 `integration` 文件——它是 **JSON 数组**（每行一个带引号的 `"owner/repo"`），不是纯文本列表；按 **case-insensitive 字母序**插入：
   ```json
   "HAHiHome/hi_home_ha",
   ```
   应插在 `"HAEdwin/homeassistant-apsystems_ecu_reader"` 之后、`"halilyildiz/vestel-smart-life-home-assistant"` 之前（约第 2367 行）。不要加在文件末尾；改完确保仍是合法 JSON 数组
4. 按 PR 模板填写，正文参考：

```markdown
## Adding a new default integration

- Repository: https://github.com/HAHiHome/hi_home_ha
- Integration: HiHome (`hi_home`)
- Category: Integration
- Latest release: https://github.com/HAHiHome/hi_home_ha/releases/tag/1.0.0
- HACS Action: https://github.com/HAHiHome/hi_home_ha/actions/workflows/hacs.yml
- Hassfest: https://github.com/HAHiHome/hi_home_ha/actions/workflows/hassfest.yml

Custom integration for Hisense TVs running the HomeLink service: mDNS discovery,
PIN pairing, MQTT over TLS remote control, app launcher, and dashboard remote card.
It does not override any core integration.

I am the owner/maintainer of this repository.
```

5. PR 排队可能数月；若被标记为 draft，按要求修完再点 ready for review

审核会重跑的检查：brands、core domain conflict、manifest、hacs-validation、HACS manifest、archived、releases、owner、**license**、repository（description / issues / topics）。

---

## 5. CI 失败对照表

| 报错 | 根因 | 修法 |
|---|---|---|
| `Manifest keys are not sorted correctly` | manifest 键顺序错 | `domain`、`name` 之后全部字母序 |
| `the string should not contain HTML at ...` | 翻译文案含 `<` `>` | 改成文字描述，别用尖括号占位 |
| `Using component lovelace but it's not in 'dependencies'` | 代码用到但未声明 | manifest `dependencies` 加 `lovelace` |
| `Integrations which implement 'async_setup' must define CONFIG_SCHEMA` | 缺 CONFIG_SCHEMA | 加 `cv.config_entry_only_config_schema(DOMAIN)` |
| `The repository has no description` | 仓库 Description 空 | 仓库首页 About → 齿轮 → Description |
| `The repository has no valid topics` | Topics 为空 | 逐个输入 topic **按回车**变成标签，再点 Save changes（整串粘贴会被当成一个 topic 而报 50 字符限制） |
| `integration manifest has no categories`（warning） | 未声明分类 | `"categories": ["media_entertainment.tv_streaming", "buttons_remotes"]`，放 `codeowners` 之前 |
| `Check releases` 失败 | 只有 tag 没有 Release | 发正式 Release |

---

## 6. 翻译维护规范

- `strings.json` 是**英文基准**，所有 key 以它为准
- `translations/en.json` 必须与 `strings.json` 内容完全一致
- `translations/zh-Hans.json` 覆盖同样 key 集合，**占位符（如 `{bound_section}`、`{own_action}`）必须逐字一致**
- 占位符由 Python 侧 `description_placeholders` 传入，改动前先读 `config_flow.py` 确认实际传参名，避免"文案里有、代码里没有"
- 修改任何一份翻译文件前**先重读三份文件的当前内容**，不要基于上一轮的记忆改（跨轮改文案最容易出现 key/占位符漂移）

---

## 附录：发现与连接实现

本节记录 README 中刻意省略的实现细节，供维护者改代码时对照。**所有常量以 `discovery.py` / `const.py` 为准**，此处若与代码不一致，以代码为准并回来更新本文档。

### 1. mDNS 发现

- 服务类型：`_hitv-homelink-mqtt._tcp.local.`（`discovery.py` 的 `MDNS_SERVICE_TYPE`）
  - **大小写敏感**：python-zeroconf 对服务类型大小写敏感，电视端实际广播为全小写；改动此处必须同步 `manifest.json` 的 `zeroconf` 声明，否则发现直接失效
- 收包窗口：绑定阶段 `MDNS_TIMEOUT = 5.0s`，重连阶段 `MDNS_TIMEOUT_RECONNECT = 3.0s`（重连要快，避免拖慢恢复）
- 单条记录补全 SRV/TXT/A 的超时：`MDNS_INFO_TIMEOUT = 3000ms`
- 去重：同一台电视可能以多个实例名广播，最终按 `host` 去重
- 配置流程侧：`manifest.json` 的 `zeroconf` 触发被动发现，`config_flow.py` 的 `async_step_zeroconf` 处理广播

### 2. TXT 字段

| TXT key | 常量 | 含义 | 缺失时的行为 |
|---|---|---|---|
| `id` | `TXT_DEVICE_ID` | deviceId，作为 config entry 的 `unique_id` | **整条记录被丢弃**，不进入候选列表 |
| `tv_name` | `TXT_TV_NAME` | 电视名称（用户自设），用于展示 | 回退到 mDNS 实例名 |
| `port` | `TXT_PORT` | MQTT Broker 实际监听端口 | 回退 SRV 端口，再回退 `MQTT_PORT = 37771` |
| `md` | `TXT_MODEL` | `Build.MODEL` | 存为候选设备的 `model` 字段，缺失为空串 |
| `ver` | `TXT_VERSION` | payload 版本 | 未使用 |

`sh` / `pver` / `txts` 由电视端维护，HA 侧不读取。

### 3. 端口优先级与探活

- 端口优先级：**TXT `port` > SRV 端口 > `MQTT_PORT`（37771）**；非法值（非 0–65535 的整数）一律回退 37771
- `async_filter_homelink()` 对每台候选按各自端口做一次 TCP 连接探测，超时 `PORT_PROBE_TIMEOUT = 5.0s`，不可达的设备被剔除
- 全部候选都不可达时，配置流程转入手动输入 IP 表单（保留继续绑定的入口）

### 4. MQTT 连接与 topic

- 传输：MQTT over TLS，`client.pem` / `certificate.pem` 打包在集成目录内；账号密码由 PIN 码派生
- 主要 topic（`const.py`）：

| 方向 | topic 常量 | 实际 topic |
|---|---|---|
| HA→TV 按键 | `MQTT_TOPIC_COMMAND` | `/hisense_home_ha/tv/homelink_cmd/actions/sendkey` |
| HA→TV 遗嘱 | `MQTT_TOPIC_LASTWILL` | `/hisense_home_ha/tv/homelink_cmd/actions/lastwill` |
| HA→TV 请求应用列表 | `MQTT_TOPIC_GETAPPS` | `/hisense_home_ha/tv/homelink_cmd/actions/getapps` |
| HA→TV 启动应用 | `MQTT_TOPIC_LAUNCHAPP` | `/hisense_home_ha/tv/homelink_cmd/actions/launchapp` |
| HA→TV 请求 deviceId | `MQTT_TOPIC_GET_DEVICE_ID` | `/hisense_home_ha/tv/homelink_cmd/actions/getdeviceinfo` |
| TV→HA deviceId | `MQTT_TOPIC_DEVICE_ID` | `/hisense_home_ha/smart_box/homelink/data/deviceinfo` |
| TV→HA 应用列表 | `MQTT_TOPIC_APPS` | `/hisense_home_ha/smart_box/homelink/data/apps` |

> 订阅侧实际只用一条通配 `MQTT_TOPIC_UPLINK_WILDCARD = "/hisense_home_ha/smart_box/#"`：既命中上面两条下行 topic，也兼容电视端带 device_id 的分段变体，同时不会收到本端自己发布的 `tv/` 子树下行 topic。
> 所有 topic 都**不含 device_id**：Broker 内嵌在每台电视里，一条 TCP 连接天然只对应一台电视。
> 前缀 `/hisense_home_ha` 属电视端 wire contract，**不要跟随 HA 侧改名一起改**。
