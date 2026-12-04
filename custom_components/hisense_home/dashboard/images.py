"""遥控器圆盘图片的部署.

拆分自原 dashboard.py：把集成自带的 images/remote 素材同步到
<config>/www/hisense_home/remote/，供前端用 /local/ URL 引用。
"""
import logging
import shutil
from pathlib import Path

from homeassistant.core import HomeAssistant

from ..const import REMOTE_IMAGE_DIR, REMOTE_IMAGES

_LOGGER = logging.getLogger(__name__)

# 集成目录绝对路径（本文件位于 <component>/dashboard/ 下，需回退两级）
_COMPONENT_DIR = Path(__file__).resolve().parent.parent

def _sync_ensure_remote_images(src_dir: Path, dst_dir: Path) -> tuple[bool, list[str]]:
    """同步执行图片部署，返回 (是否至少更新一张, 缺失文件列表).

    所有文件 I/O 放在本同步函数内，由 async_ensure_remote_images 通过
    async_add_executor_job 调用，避免在 HA 事件循环中直接做同步读文件。
    """
    if not src_dir.exists():
        return False, ["源目录不存在"]

    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        return False, [f"创建目标目录失败: {err}"]

    updated = False
    missing: list[str] = []
    for filename in REMOTE_IMAGES:
        src = src_dir / filename
        dst = dst_dir / filename
        if not src.exists():
            missing.append(str(src))
            continue
        try:
            if not dst.exists() or dst.read_bytes() != src.read_bytes():
                shutil.copy2(src, dst)
                updated = True
        except OSError:
            missing.append(str(src))

    return updated, missing


async def async_ensure_remote_images(hass: HomeAssistant) -> bool:
    """把集成自带的遥控器圆盘图片复制到 <config>/www/hisense_home/remote/.

    复制前比较文件内容，避免无变化时重复写入。失败只记日志，不影响后续
    卡片创建（可能前端显示图片 404）。

    Returns:
        True 表示至少成功部署了一张图片。
    """
    src_dir = _COMPONENT_DIR / "images" / "remote"
    dst_dir = Path(hass.config.path("www")) / REMOTE_IMAGE_DIR

    updated, missing = await hass.async_add_executor_job(
        _sync_ensure_remote_images, src_dir, dst_dir
    )

    if missing:
        for item in missing:
            _LOGGER.warning("[Dashboard] 遥控器图片缺失/复制失败: %s", item)
    if updated:
        _LOGGER.debug("[Dashboard] 已部署/更新遥控器图片到 %s", dst_dir)

    return updated

