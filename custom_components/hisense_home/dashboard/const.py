"""仪表盘卡片与视图的常量定义.

拆分自原 dashboard.py，只放跨模块共用的常量；
仅单个模块使用的常量（如 APPS_SECTION_MARKER）留在各自模块内。
"""

DASHBOARD_VIEW_TITLE = "电视遥控"
DASHBOARD_VIEW_PATH = "tv_remote"

# 遥控器视图套用的主题名（定义在 <config>/themes/hisense_home.yaml）。
DASHBOARD_THEME = "hisense_home"

# 应用宫格视图套用的主题名：仅去掉圆角、边框和阴影，保留默认背景，
# 避免图片本身有圆角时与卡片圆角形成「两个圆角」。
DASHBOARD_APPS_THEME = "hisense_home-apps"

# 应用宫格默认视图（与遥控器视图分开，避免主题冲突）
DASHBOARD_APPS_VIEW_TITLE = "电视应用"
DASHBOARD_APPS_VIEW_PATH = "tv_apps"

# 标识「在此仪表盘下新建视图」的特殊值
VIEW_PATH_AUTO = "__auto__"

# 绑定流程里「新建一个独立仪表盘」的选项值。
# 选中后先建一个 storage 仪表盘（标题按「<DLNA 名称>遥控器 (<MAC 后四位>)」生成，
# url_path 为 /tv-remote-<MAC 后四位>），再把遥控器卡片写进去，避免写进用户已有
# 仪表盘导致侧边栏出现同名重复入口。
# 注：HA 的仪表盘更新接口不允许改 url_path，所以这里在建盘时一次性定好。
DASHBOARD_NEW_ID = "__new__"
# 兜底路径：取不到 MAC 时退回 /tv-remote（旧版本建盘也是这个路径，
# 存量条目会被 _async_create_own_dashboard_card 识别后继续复用）。
DASHBOARD_NEW_URL_PATH = "tv-remote"
DASHBOARD_NEW_VIEW_TITLE = "电视遥控"
DASHBOARD_NEW_VIEW_PATH = "remote"

# 新建仪表盘的命名口径：<DLNA 电视名称> (<MAC 后四位>)
# 后缀取有线网卡 MAC 后四位，没有有线时取无线，都没有则省略括号。
FALLBACK_DEVICE_NAME = "电视"

# 落地记录的状态：
#   created   —— 本集成写入过遥控器卡片，重启后不再重写；
#   dismissed —— 判定用户已主动删除卡片/仪表盘，永远不再写回。
# 两种状态的重启行为一致（都跳过），保留状态只是为了日志可读、
# 以及将来若要提供「恢复卡片」入口时能区分原因。
RECORD_STATE_CREATED = "created"
RECORD_STATE_DISMISSED = "dismissed"

# async_inspect_dashboard_card() 返回字典的键
DASHBOARD_EXISTS = "dashboard_exists"
VIEW_EXISTS = "view_exists"
CARD_EXISTS = "card_exists"
