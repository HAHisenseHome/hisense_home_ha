"""应用宫格卡片的创建/更新/删除.

拆分自原 dashboard.py。这一层负责把 AppListManager 的应用列表渲染成
Lovelace 宫格 section（每行 4 个 picture-entity），并在应用变化时原地替换。

依赖方向是单向的：apps_card → remote_card / naming / images，反向不成立。
"""
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    DASHBOARD_THEME,
    DASHBOARD_VIEW_PATH,
    DASHBOARD_VIEW_TITLE,
    VIEW_PATH_AUTO,
)
from .images import async_ensure_remote_images
from .naming import (
    build_dashboard_title,
    build_dashboard_url_path,
    display_device_name,
)
from .remote_card import (
    _get_storage_dashboard_candidates,
    async_create_remote_dashboard_card,
)

_LOGGER = logging.getLogger(__name__)

async def async_create_apps_dashboard_card(
    hass: HomeAssistant,
    entry: ConfigEntry,
    media_entity_id: str,
    apps: list[dict],
    device_name: str,
    dashboard_id: str | None = None,
    view_path: str | None = None,
    new_view_title: str | None = None,
    new_view_path: str | None = None,
) -> bool:
    """为指定 media_player 实体在 storage 仪表盘中创建/追加应用宫格 section.

    行为与 async_create_remote_dashboard_card 保持一致：
      - 去重依据改为 media_player.play_media 动作
      - section 内使用 grid card + button 卡片展示应用
    """
    _LOGGER.info(
        "[Dashboard] 开始为 %s (%s) 创建应用卡片", device_name, media_entity_id
    )

    candidates = _get_storage_dashboard_candidates(hass)
    if candidates is None:
        return False

    if dashboard_id is not None:
        target = next(
            ((dash_id, dash) for dash_id, dash in candidates if dash_id == dashboard_id),
            None,
        )
        if target is None:
            _LOGGER.warning(
                "[Dashboard] 未找到指定的仪表盘 %s，跳过", dashboard_id
            )
            return False
        candidates = [target]

    updated_any = False
    for dash_id, dash in candidates:
        updated = await _async_update_apps_dashboard(
            dash_id,
            dash,
            media_entity_id,
            device_name,
            apps,
            view_path=view_path,
            new_view_title=new_view_title,
            new_view_path=new_view_path,
        )
        if updated:
            updated_any = True

    return updated_any


async def async_delete_apps_dashboard_card(
    hass: HomeAssistant,
    media_entity_id: str,
) -> bool:
    """删除指定 media_player 实体在 storage 仪表盘中对应的应用宫格 section.

    只会删除由本集成生成的 section（通过 entity_id + media_player.play_media 识别）。
    """
    _LOGGER.info("[Dashboard] 开始清理 %s 的应用卡片", media_entity_id)

    candidates = _get_storage_dashboard_candidates(hass)
    if candidates is None:
        return False

    deleted_any = False
    for dash_id, dash in candidates:
        deleted = await _async_delete_apps_from_dashboard(
            dash_id, dash, media_entity_id
        )
        if deleted:
            deleted_any = True

    return deleted_any


async def _async_update_apps_dashboard(
    dash_id: str,
    dash: object,
    media_entity_id: str,
    device_name: str,
    apps: list[dict],
    view_path: str | None = None,
    new_view_title: str | None = None,
    new_view_path: str | None = None,
) -> bool:
    """尝试更新单个仪表盘的应用 section，返回是否成功."""
    _LOGGER.info("[Dashboard] 处理仪表盘 %s 的应用卡片", dash_id)

    try:
        config = await dash.async_load(False)
        if config is None:
            config = {}
    except Exception as exc:  # noqa: BLE001
        exc_name = type(exc).__name__
        if exc_name == "ConfigNotFound":
            config = {"views": []}
            _LOGGER.info("[Dashboard] 仪表盘 %s 尚无配置，将新建", dash_id)
        else:
            _LOGGER.warning(
                "[Dashboard] 仪表盘 %s 加载失败: %s (%s)",
                dash_id,
                exc_name,
                exc,
            )
            return False

    # strategy 仪表盘处理：与遥控器卡片逻辑保持一致，一律跳过
    if isinstance(config, dict) and config.get("strategy"):
        _LOGGER.warning(
            "[Dashboard] 仪表盘 %s 为 strategy 类型 (%s)，无法添加应用卡片",
            dash_id, config["strategy"],
        )
        return False

    if not isinstance(config, dict):
        config = {}
    views = list(config.get("views", []))

    # 应用宫格默认和遥控器放在同一个视图，主题冲突通过卡片级 theme 解决。
    # 1. 先确定目标视图：自动模式用 tv_remote；指定模式按 view_path。
    created_view = False
    view_index = None
    target_path = view_path if view_path and view_path != VIEW_PATH_AUTO else DASHBOARD_VIEW_PATH
    for idx, view in enumerate(views):
        if isinstance(view, dict) and view.get("path") == target_path:
            view_index = idx
            _LOGGER.info(
                "[Dashboard] 使用仪表盘 %s 的视图 path=%s", dash_id, target_path
            )
            break

    if view_index is None:
        view_title = new_view_title or DASHBOARD_VIEW_TITLE
        view_path_value = new_view_path or DASHBOARD_VIEW_PATH
        views.append({
            "title": view_title,
            "path": view_path_value,
            "type": "sections",
            "sections": [],
        })
        view_index = len(views) - 1
        created_view = True
        _LOGGER.info(
            "[Dashboard] 在仪表盘 %s 新建视图 %s (%s)",
            dash_id, view_path_value, view_title,
        )

    # 2. 清理非目标视图中包含该 media_entity_id 的旧应用 section。
    for idx, v in enumerate(views):
        if idx == view_index:
            continue
        if not isinstance(v, dict):
            continue
        sections = list(v.get("sections", []))
        original_len = len(sections)
        cleaned_sections = [
            s
            for s in sections
            if not (
                isinstance(s, dict)
                and (
                    _is_apps_section(s, media_entity_id)
                    or _is_legacy_apps_placeholder(s)
                )
            )
        ]
        if len(cleaned_sections) < original_len:
            v["sections"] = cleaned_sections
            _LOGGER.info(
                "[Dashboard] 已从仪表盘 %s 的视图 %s 清理旧应用 section",
                dash_id, v.get("path"),
            )

    view = views[view_index]
    if not isinstance(view, dict):
        _LOGGER.warning("[Dashboard] 仪表盘 %s 视图格式异常，跳过", dash_id)
        return False

    if view.get("type") != "sections":
        view.pop("cards", None)
        view["type"] = "sections"
        view["sections"] = []
        created_view = True

    sections = list(view.get("sections", []))

    existing_index = None
    for idx, section in enumerate(sections):
        if isinstance(section, dict) and _is_apps_section(section, media_entity_id):
            existing_index = idx
            break

    if existing_index is None:
        # 旧版本写下的占位 section 不带实体标记，无法按 entity 归属，
        # 只能按文案识别；这里就地复用它的位置，避免占位与应用宫格并存
        existing_index = next(
            (
                idx
                for idx, section in enumerate(sections)
                if isinstance(section, dict)
                and _is_legacy_apps_placeholder(section)
            ),
            None,
        )
        if existing_index is not None:
            _LOGGER.info(
                "[Dashboard] 仪表盘 %s 中命中旧版应用占位 section，就地替换",
                dash_id,
            )

    apps_section = _build_apps_section(media_entity_id, apps)

    if existing_index is not None:
        _LOGGER.info(
            "[Dashboard] 仪表盘 %s 中实体 %s 已存在应用卡片，替换",
            dash_id,
            media_entity_id,
        )
        sections[existing_index] = apps_section
    else:
        _LOGGER.info(
            "[Dashboard] 仪表盘 %s 中为实体 %s 追加应用卡片",
            dash_id,
            media_entity_id,
        )
        sections.append(apps_section)

    view["theme"] = DASHBOARD_THEME
    view["sections"] = sections
    views[view_index] = view
    config["views"] = views

    try:
        await dash.async_save(config)
        if created_view:
            _LOGGER.info("[Dashboard] 已在仪表盘 %s 创建新视图", dash_id)
        else:
            _LOGGER.info("[Dashboard] 已更新仪表盘 %s 的目标视图", dash_id)
        return True
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning(
            "[Dashboard] 保存仪表盘 %s 失败: %s (%s)",
            dash_id,
            type(exc).__name__,
            exc,
        )
        return False


async def _async_delete_apps_from_dashboard(
    dash_id: str,
    dash: object,
    media_entity_id: str,
) -> bool:
    """尝试从单个仪表盘中清理指定 media_player 实体的应用 section."""
    _LOGGER.info("[Dashboard] 清理仪表盘 %s 的应用卡片", dash_id)

    try:
        config = await dash.async_load(False)
        if config is None:
            config = {}
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning(
            "[Dashboard] 仪表盘 %s 加载失败: %s (%s)",
            dash_id,
            type(exc).__name__,
            exc,
        )
        return False

    views = list(config.get("views", []))
    changed = False

    for view in views:
        if not isinstance(view, dict):
            continue
        sections = list(view.get("sections", []))
        original_len = len(sections)
        sections = [
            section for section in sections
            if not (
                isinstance(section, dict)
                and _is_apps_section(section, media_entity_id)
            )
        ]
        if len(sections) < original_len:
            view["sections"] = sections
            changed = True
            _LOGGER.info(
                "[Dashboard] 已从仪表盘 %s 的视图中移除 %s 的应用 section",
                dash_id,
                media_entity_id,
            )

    if not changed:
        _LOGGER.info(
            "[Dashboard] 仪表盘 %s 中未找到 %s 的应用 section", dash_id, media_entity_id
        )
        return True

    config["views"] = views
    try:
        await dash.async_save(config)
        _LOGGER.info("[Dashboard] 已保存清理后的仪表盘 %s", dash_id)
        return True
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning(
            "[Dashboard] 保存清理后的仪表盘 %s 失败: %s (%s)",
            dash_id,
            type(exc).__name__,
            exc,
        )
        return False


# 应用宫格 section 的实体归属标记：写在 markdown 注释里（前端不渲染）。
# 占位 section 没有任何卡片动作，只能靠这个标记被 _is_apps_section 认出来，
# 否则应用列表到手后会被当成新 section 追加，占位提示永远留在页面上。
APPS_SECTION_MARKER = "hisense_home:apps:"

# 旧版本占位 section 的识别文案（早期写占位时没带实体标记）
_LEGACY_PLACEHOLDER_TEXT = "电视尚未上报应用列表"


def _is_apps_section(section: dict, entity_id: str) -> bool:
    """判断 section 是否是由本集成为指定 media_player 实体生成的应用宫格."""
    section_str = str(section)
    if entity_id not in section_str:
        return False
    # 有卡片时靠动作识别；空列表占位没有动作，靠注释标记识别
    if f"{APPS_SECTION_MARKER}{entity_id}" in section_str:
        return True
    return "media_player.play_media" in section_str


def _is_legacy_apps_placeholder(section: dict) -> bool:
    """判断 section 是否为旧版本写入、未带实体标记的应用占位."""
    section_str = str(section)
    if _LEGACY_PLACEHOLDER_TEXT not in section_str:
        return False
    # 新版占位带标记，走 _is_apps_section 的实体匹配，不在这里处理
    return APPS_SECTION_MARKER not in section_str


def _build_apps_section(media_entity_id: str, apps: list[dict]) -> dict:
    """构建应用宫格 section.

    布局：sections 视图下的普通 section，内部放一张 grid card（columns=4）。
      - 电视回推了图标（已落盘到 <config>/www/hisense_home/apps）→
        用 picture-entity 卡片展示图标 + 应用名；
      - 没有图标 → 退回 button 卡片（mdi:application + 应用名）。
    两种卡片的 tap_action 都调 media_player.play_media 启动对应应用。

    卡片类型选择说明：
      旧版 HA 的 type: image 卡片已被新版前端移除（会渲染成「配置错误」），
      type: picture 则只显示图片、不带文字。
      这里用 picture-entity：它支持 image 指定图片、name 覆盖标题、
      show_name 在底部显示应用名，同时支持 tap_action，是同时满足
      「真实图标 + 应用名 + 可点击」的标准卡片。
      entity 填本设备的 media_player 仅用于撑起卡片与状态判断，
      show_state: false 避免把播放状态显示出来。
    """
    if not apps:
        return {
            "title": "应用",
            "cards": [
                {
                    "type": "markdown",
                    # 开头是不可见的注释标记（markdown 不渲染 HTML 注释）：
                    # 让占位 section 也能被 _is_apps_section 按实体识别，
                    # 应用列表到手后直接被替换，而不是再追加一个新 section
                    "content": (
                        f"<!-- {APPS_SECTION_MARKER}{media_entity_id} "
                        "media_player.play_media -->\n"
                        "电视尚未上报应用列表。请确认 HomeLink 已运行，"
                        "或调用 `hisense_home.refresh_apps` 重新获取。"
                    ),
                }
            ],
        }

    app_cards = []
    for app in apps:
        tap_action = {
            "action": "perform-action",
            "perform_action": "media_player.play_media",
            "target": {"entity_id": media_entity_id},
            # 字段名必须用 media_content_type / media_content_id：
            # 这是 media_player.play_media 服务 schema 实际接受的字段。
            # media_type / media_id 只是核心转发给实体方法时的形参名，
            # 写进卡片 data 会被服务校验拒绝（not a valid option）。
            # 两者分工：卡片 = 旧名（对外契约），实体 = 新名（内部签名）。
            "data": {
                "media_content_type": "app",
                "media_content_id": app["package"],
            },
        }
        icon_url = app.get("icon_url")
        if icon_url:
            app_cards.append({
                "type": "picture-entity",
                "entity": media_entity_id,
                "image": icon_url,
                "name": app["name"],
                "show_name": True,
                "show_state": False,
                "fit_mode": "contain",
                "tap_action": tap_action,
                # 卡片级主题：去掉 picture-entity 的边框、圆角和阴影，
                # 避免图标自带圆角与卡片圆角重叠成「两个圆角」。
                "theme": "hisense_home-apps",
            })
        else:
            app_cards.append({
                "type": "button",
                "icon": "mdi:application",
                "name": app["name"],
                "tap_action": tap_action,
            })

    # 原生 grid 卡片内部间距无法通过主题调整；改用 horizontal-stack 组合，
    # 配合 horizontal-stack-card-gap 主题变量实现图标间距。
    # 每行固定 4 个，不足时用透明空白占位补齐，避免最后一行图标变宽。
    columns = 4
    blank_card = {
        "type": "button",
        "icon": "mdi:blank",
        "name": "",
        "show_name": False,
        "theme": "hisense_home-blank",
        "tap_action": {"action": "none"},
    }
    rows = []
    for i in range(0, len(app_cards), columns):
        row = app_cards[i:i + columns]
        while len(row) < columns:
            row.append(blank_card)
        rows.append({
            "type": "horizontal-stack",
            "cards": row,
        })

    return {
        "title": "应用",
        # section 级主题：让应用宫格内的 horizontal-stack/vertical-stack
        # 继承 hisense_home-apps 的间距变量（stack 卡片自身不处理卡片级 theme）。
        "theme": "hisense_home-apps",
        "cards": [
            {
                "type": "vertical-stack",
                "cards": rows,
            }
        ],
    }
