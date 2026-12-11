"""自动为 Hisense Home 设备创建默认 Lovelace 遥控器视图.

绑定成功后，可在用户选择的 storage 仪表盘视图中添加一个遥控器 section，
避免用户手动复制 YAML。是否添加、添加到哪个仪表盘/视图由 config_flow 中的
用户选择决定。

模块划分（对外仍然保持 `from .dashboard import xxx` 的用法）：
  const.py        —— 跨模块共用常量
  naming.py       —— 仪表盘/视图命名与 url_path
  images.py       —— 遥控器圆盘图片部署到 <config>/www
  remote_card.py  —— 遥控器卡片 + 遥控器侧仪表盘写入
  apps_card.py    —— 应用宫格卡片（单向依赖 remote_card）
  state.py        —— 仪表盘落地结果的持久化（重启后不重建已存在的盘）
"""
from .apps_card import (
    async_create_apps_dashboard_card,
    async_delete_apps_dashboard_card,
)
from .const import (
    CARD_EXISTS,
    DASHBOARD_APPS_THEME,
    DASHBOARD_APPS_VIEW_PATH,
    DASHBOARD_APPS_VIEW_TITLE,
    DASHBOARD_EXISTS,
    DASHBOARD_NEW_ID,
    DASHBOARD_NEW_URL_PATH,
    DASHBOARD_NEW_VIEW_PATH,
    DASHBOARD_NEW_VIEW_TITLE,
    DASHBOARD_THEME,
    DASHBOARD_VIEW_PATH,
    DASHBOARD_VIEW_TITLE,
    FALLBACK_DEVICE_NAME,
    RECORD_STATE_CREATED,
    RECORD_STATE_DISMISSED,
    VIEW_EXISTS,
    VIEW_PATH_AUTO,
)
from .images import async_ensure_remote_images
from .naming import (
    build_dashboard_title,
    build_dashboard_url_path,
    display_device_name,
    mac_suffix,
)
from .remote_card import (
    async_create_new_dashboard,
    async_create_remote_dashboard_card,
    async_delete_remote_dashboard_card,
    async_get_dashboard_choices,
    async_get_view_choices,
    async_inspect_dashboard_card,
    async_migrate_orphan_lovelace_storage,
    async_patch_remote_card_media_player,
)
from .state import DashboardStateStore, async_get_state_store

__all__ = [
    # 常量
    "CARD_EXISTS",
    "DASHBOARD_APPS_THEME",
    "DASHBOARD_APPS_VIEW_PATH",
    "DASHBOARD_APPS_VIEW_TITLE",
    "DASHBOARD_EXISTS",
    "DASHBOARD_NEW_ID",
    "DASHBOARD_NEW_URL_PATH",
    "DASHBOARD_NEW_VIEW_PATH",
    "DASHBOARD_NEW_VIEW_TITLE",
    "DASHBOARD_THEME",
    "DASHBOARD_VIEW_PATH",
    "DASHBOARD_VIEW_TITLE",
    "FALLBACK_DEVICE_NAME",
    "RECORD_STATE_CREATED",
    "RECORD_STATE_DISMISSED",
    "VIEW_EXISTS",
    "VIEW_PATH_AUTO",
    # 命名
    "build_dashboard_title",
    "build_dashboard_url_path",
    "display_device_name",
    "mac_suffix",
    # 图片
    "async_ensure_remote_images",
    # 遥控器卡片
    "async_create_new_dashboard",
    "async_create_remote_dashboard_card",
    "async_delete_remote_dashboard_card",
    "async_get_dashboard_choices",
    "async_get_view_choices",
    "async_inspect_dashboard_card",
    "async_migrate_orphan_lovelace_storage",
    "async_patch_remote_card_media_player",
    # 持久化
    "DashboardStateStore",
    "async_get_state_store",
    # 应用宫格
    "async_create_apps_dashboard_card",
    "async_delete_apps_dashboard_card",
]
