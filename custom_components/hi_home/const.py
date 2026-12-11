"""全局常量定义."""

# 集成域
DOMAIN = "hi_home"

# Config Flow 配置项
CONF_DEVICE_ID = "device_id"
CONF_HOST = "host"
CONF_PIN = "pin"
CONF_MQTT_USERNAME = "mqtt_username"
CONF_MQTT_PASSWORD = "mqtt_password"

# 应用相关服务参数
CONF_APP_ID = "app_id"
CONF_LAUNCH_TYPE = "launch_type"

# 仪表盘卡片配置项
CONF_ADD_TO_DASHBOARD = "add_to_dashboard"
CONF_DASHBOARD_ID = "dashboard_id"
CONF_VIEW_PATH = "view_path"
CONF_NEW_VIEW_TITLE = "new_view_title"
CONF_NEW_VIEW_PATH = "new_view_path"

# 内存态标记：刚由配置流创建的条目，其「首次加载」不代表用户删过卡片。
# 存的是 device_id 集合，remote 实体首次写卡时消费一次，HA 重启即失效。
PENDING_DASHBOARD_DEVICES = "_pending_dashboard_devices"

# 遥控器卡片样式（native=原生按钮卡片；universal-remote-card=社区卡片）
CONF_CARD_STYLE = "card_style"
CARD_STYLE_NATIVE = "native"
CARD_STYLE_URM = "universal-remote-card"

# 绑定流程是否自动进入仪表盘卡片添加步骤的代码级开关
# 改为 True 后，PIN 验证通过会弹出仪表盘选择页面；False 则直接完成绑定，UI 由用户自行搭建
DEFAULT_AUTO_ADD_DASHBOARD = True

# MQTT 端口（始终使用 TLS 加密连接）。
# 电视端支持动态端口并通过 mDNS TXT port 广播，37771 仅作保底值；
# 条目里记录的 CONF_PORT 才是实际连接端口。
MQTT_PORT = 37771
CONF_PORT = "port"

# PIN 码生成 MQTT 认证信息的盐值（与电视端 HomeLink 保持一致）
MQTT_CREDENTIAL_USER_SALT = "homelink_user_salt"
MQTT_CREDENTIAL_PWD_SALT = "homelink_pwd_salt"
MQTT_CREDENTIAL_USERNAME_PREFIX = "homelink_"

# MQTT 连接参数
MQTT_CONNECT_TIMEOUT = 30         # TLS 连接超时（秒）
MQTT_KEEPALIVE = 30              # 心跳间隔（秒）
MQTT_VERSION = 3                  # MQTT 协议版本
MQTT_RECONNECT_INTERVAL = 60     # 重连间隔（秒）
MQTT_PUBLISH_TIMEOUT = 5         # 发布消息的超时兜底（秒）
                                 # 注：全链路使用 QoS 0，publish 不等 PUBACK；
                                 # 外层超时仅防止底层 socket 写阻塞拖死调用方

# 遗嘱消息：只在 HA 异常断连（TCP 断开 / keepalive 超时）时由 Broker 代发；
# 正常断开走 DISCONNECT，按协议 Broker 不发遗嘱。
# 全链路统一 QoS 0：电视端内嵌 Broker 对 QoS 1/2 的确认握手不可靠，
# 曾因 QoS 2 等 PUBREC/PUBCOMP 阻塞 30 秒。
MQTT_LASTWILL_PAYLOAD = "CLOSE"
MQTT_LASTWILL_QOS = 0

# TLS 证书文件名（运行时由组件目录动态拼接绝对路径）
MQTT_TLS_CA_FILENAME = "certificate.pem"
MQTT_TLS_CERT_FILENAME = "client.pem"
MQTT_TLS_KEY_FILENAME = "client.pem"  # 证书和私钥合并存储

# ── MQTT Topic 契约（2026-12 新指令集，前缀统一为 /hisense_home_ha）──
# 所有 topic 都不含 device_id：MQTT Broker 内嵌在每台电视内部，一条 TCP 连接
# 天然只对应一台电视，多台电视靠各自的 config entry / 连接隔离，不存在歧义。
#
# HA → 电视（发布，QoS 0）
#   下发按键（payload 为按键名，如 KEY_OK）
MQTT_TOPIC_COMMAND = "/hisense_home_ha/tv/homelink_cmd/actions/sendkey"
#   遗嘱（仅 HA 异常断连时由电视端 Broker 代发 CLOSE）
MQTT_TOPIC_LASTWILL = "/hisense_home_ha/tv/homelink_cmd/actions/lastwill"
#   请求应用列表
MQTT_TOPIC_GETAPPS = "/hisense_home_ha/tv/homelink_cmd/actions/getapps"
#   启动应用（{"type": "package", "id": "<包名>"}）
MQTT_TOPIC_LAUNCHAPP = "/hisense_home_ha/tv/homelink_cmd/actions/launchapp"
#   请求电视端 deviceId（仅记录与排障，不参与 topic 路由）
#   2026-12-10 收成单条：电视端已切到 getdeviceinfo，不再补发老 getdeviceId；
#   回包侧仍同时认 data/deviceinfo 与 data/deviceId，见 mqtt.is_device_id_topic
MQTT_TOPIC_GET_DEVICE_ID = "/hisense_home_ha/tv/homelink_cmd/actions/getdeviceinfo"
#
# 电视 → HA（订阅，QoS 0）
#   电视端 deviceId（非 JSON：2 字节不固定前缀 + 16 位十六进制标识）
MQTT_TOPIC_DEVICE_ID = "/hisense_home_ha/smart_box/homelink/data/deviceinfo"
#   应用列表（{"type": "0"|"1", "apps": [{"name", "package", "icon"}]}）
MQTT_TOPIC_APPS = "/hisense_home_ha/smart_box/homelink/data/apps"
# 实际订阅用一层通配：既命中上面两条契约 topic，也兼容电视端带 device_id 的变体
# （device_id 段位置未定，订阅整棵 smart_box 子树最稳），且不会收到本端自己的下发 topic
MQTT_TOPIC_UPLINK_WILDCARD = "/hisense_home_ha/smart_box/#"

# deviceId 请求 payload（空对象）与等待回包的时长 / 次数
MQTT_GET_DEVICE_ID_PAYLOAD = "{}"
MQTT_DEVICE_ID_TIMEOUT = 5
MQTT_DEVICE_ID_ATTEMPTS = 3

# apps 回推的 type 语义：
#   0 = 应用无更新（不携带 apps 字段，HA 保留现有列表）
#   1 = 应用有更新（携带全量 apps）
APP_PUSH_TYPE_UNCHANGED = "0"
APP_PUSH_TYPE_FULL = "1"

# getapps 请求 payload（空对象，电视端不解析内容）
MQTT_GETAPPS_PAYLOAD = "{}"
# 等待电视回推应用列表：单次超时（秒）与重试次数
# 10 秒是电视端给的契约口径：回推带全量应用的 base64 图标，冷启动（HomeLink
# 刚被唤醒、应用列表要现查）时单条报文可达数百 KB，5 秒容易在慢电视上误判超时。
APP_LIST_TIMEOUT = 10
APP_LIST_ATTEMPTS = 3

# 应用列表轮询间隔（秒）
# 电视端新增/卸载应用时不会主动推送 apps，HA 侧只能定时补拉一条 getapps；
# 轮询只在 MQTT 已连接时执行，单次只发 1 条请求（不做重试）。
# 列表内容未变化时不会写实体状态、也不会重写仪表盘，因此开销仅是一次往返。
APP_LIST_POLL_INTERVAL = 60

# 应用图标落盘位置：<config>/www/hi_home/apps，前端经 /local/ 引用
APP_ICON_DIR = "hi_home/apps"
APP_ICON_URL_PREFIX = "/local/hi_home/apps"

# 遥控器圆盘图片资源落盘位置：<config>/www/hi_home/remote
REMOTE_IMAGE_DIR = "hi_home/remote"
REMOTE_IMAGE_URL_PREFIX = "/local/hi_home/remote"
REMOTE_IMAGE_NORMAL = "control_normal.png"
REMOTE_IMAGE_UP = "control_up.png"
REMOTE_IMAGE_DOWN = "control_down.png"
REMOTE_IMAGE_LEFT = "control_left.png"
REMOTE_IMAGE_RIGHT = "control_right.png"
REMOTE_IMAGE_CENTER = "control_center.png"
REMOTE_IMAGE_PAGE = "control_page.png"

# 功能键圆形图标（normal / pressed）
REMOTE_IMAGE_BACK_NORMAL = "back_normal.png"
REMOTE_IMAGE_BACK_PRESSED = "back_pressed.png"
REMOTE_IMAGE_HOME_NORMAL = "home_normal.png"
REMOTE_IMAGE_HOME_PRESSED = "home_pressed.png"
REMOTE_IMAGE_SIGNAL_NORMAL = "signal_normal.png"
REMOTE_IMAGE_SIGNAL_PRESSED = "signal_pressed.png"
REMOTE_IMAGE_SHUT_DOWN_NORMAL = "shut_down_normal.png"
REMOTE_IMAGE_SHUT_DOWN_PRESSED = "shut_down_pressed.png"
REMOTE_IMAGE_SETTINGS_NORMAL = "settings_normal.png"
REMOTE_IMAGE_SETTINGS_PRESSED = "settings_pressed.png"
REMOTE_IMAGE_MENU_NORMAL = "menu_normal.png"
REMOTE_IMAGE_MENU_PRESSED = "menu_pressed.png"

# 音量 pill 状态图
REMOTE_IMAGE_VOLUME_NORMAL = "volume_normal.png"
REMOTE_IMAGE_VOLUME_MUTE = "volume_mute.png"
REMOTE_IMAGE_VOLUME_MINUS = "volume_m.png"
REMOTE_IMAGE_VOLUME_PLUS = "volume_p.png"

REMOTE_IMAGES = (
    REMOTE_IMAGE_NORMAL,
    REMOTE_IMAGE_UP,
    REMOTE_IMAGE_DOWN,
    REMOTE_IMAGE_LEFT,
    REMOTE_IMAGE_RIGHT,
    REMOTE_IMAGE_CENTER,
    # REMOTE_IMAGE_PAGE 已弃用：新版遥控器去掉 control_page.png 背景图，
    # 按钮直接浮在视图背景上，避免自带阴影/圆角与主题冲突。
    REMOTE_IMAGE_BACK_NORMAL,
    REMOTE_IMAGE_BACK_PRESSED,
    REMOTE_IMAGE_HOME_NORMAL,
    REMOTE_IMAGE_HOME_PRESSED,
    REMOTE_IMAGE_SIGNAL_NORMAL,
    REMOTE_IMAGE_SIGNAL_PRESSED,
    REMOTE_IMAGE_SHUT_DOWN_NORMAL,
    REMOTE_IMAGE_SHUT_DOWN_PRESSED,
    REMOTE_IMAGE_SETTINGS_NORMAL,
    REMOTE_IMAGE_SETTINGS_PRESSED,
    REMOTE_IMAGE_MENU_NORMAL,
    REMOTE_IMAGE_MENU_PRESSED,
    REMOTE_IMAGE_VOLUME_NORMAL,
    REMOTE_IMAGE_VOLUME_MUTE,
    REMOTE_IMAGE_VOLUME_MINUS,
    REMOTE_IMAGE_VOLUME_PLUS,
)

# 应用列表本地缓存：<config>/.storage/hi_home.apps.<device_id>
# 电视关机 / MQTT 未连通 / 回推空列表时，用这份"最后一次成功数据"渲染实体与
# 仪表盘应用宫格，避免重启 HA 后宫格退回"电视尚未上报应用列表"占位。
APP_CACHE_STORAGE_VERSION = 1
APP_CACHE_STORAGE_KEY = "hi_home.apps"

# 启动应用类型（本期不支持深链，只下发包名）
APP_LAUNCH_TYPE_AUTO = "auto"
APP_LAUNCH_TYPE_PACKAGE = "package"

# 服务名称
SERVICE_SEND_COMMAND = "send_command"
SERVICE_LAUNCH_APP = "launch_app"
SERVICE_REFRESH_APPS = "refresh_apps"

# 按键常量
KEY_POWER = "KEY_POWER"
KEY_HOME = "KEY_HOME"
KEY_MENU = "KEY_MENU"
KEY_BACK = "KEY_BACK"
KEY_JUBAO = "KEY_JUBAO"
KEY_VOLUMEDOWN = "KEY_VOLUMEDOWN"
KEY_VOLUMEUP = "KEY_VOLUMEUP"
KEY_MUTE = "KEY_MUTE"
KEY_DOWN = "KEY_DOWN"
KEY_UP = "KEY_UP"
KEY_LEFT = "KEY_LEFT"
KEY_RIGHT = "KEY_RIGHT"
KEY_OK = "KEY_OK"

# 信号源按键
KEY_SOURCE = "KEY_SOURCE"       # 循环切换信号源
KEY_SETTINGS = "KEY_SETTINGS"   # 设置菜单
KEY_AV = "KEY_AV"               # AV 输入（新指令集未列出，保留供历史 YAML 使用）

# 按键名 → 实际发送 payload 的映射表
# 表中键与值目前一一对应，映射表只承担两件事：归一历史别名、给未知键留兜底分支。
# 返回键曾用 KEY_RETURNS 作常量名，现已统一为 KEY_BACK。
KEY_MAP = {
    "KEY_POWER": KEY_POWER,
    "KEY_HOME": KEY_HOME,
    "KEY_MENU": KEY_MENU,
    "KEY_BACK": KEY_BACK,
    "KEY_JUBAO": KEY_JUBAO,
    "KEY_VOLUMEDOWN": KEY_VOLUMEDOWN,
    "KEY_VOLUMEUP": KEY_VOLUMEUP,
    "KEY_MUTE": KEY_MUTE,
    "KEY_DOWN": KEY_DOWN,
    "KEY_UP": KEY_UP,
    "KEY_LEFT": KEY_LEFT,
    "KEY_RIGHT": KEY_RIGHT,
    "KEY_OK": KEY_OK,
    "KEY_SOURCE": KEY_SOURCE,
    "KEY_SETTINGS": KEY_SETTINGS,
    "KEY_AV": KEY_AV,
    # 历史别名：旧 YAML 里可能仍写 KEY_RETURNS，归一为 KEY_BACK，
    # 否则会原样透传到电视端导致返回键失效。新配置请直接写 KEY_BACK。
    "KEY_RETURNS": KEY_BACK,
}
