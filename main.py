from __future__ import annotations

import asyncio
import re
import time
import uuid
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image as CompImage
from astrbot.api.star import Context, Star, register
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .image_confusion_core import transform_image_file
from .image_messages import ImageResult, select_images, send_results


def _parse_image_command(text: str) -> tuple[str, int] | None:
    compact = re.sub(r"\s+", "", text or "").removeprefix("/")
    match = re.fullmatch(r"(解混淆|混淆)(\d*)", compact)
    if not match:
        return None

    action, raw_count = match.groups()
    count = int(raw_count) if raw_count else 1
    mode = "descramble" if action == "解混淆" else "scramble"
    return mode, max(1, min(count, 50))


class ImageCommandFilter(filter.CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg) -> bool:
        if not getattr(event, "is_at_or_wake_command", False):
            return False
        return _parse_image_command(event.get_message_str() or "") is not None


@register(
    "astrbot_plugin_image_confusion",
    "luo",
    "图片混淆/解混淆插件：基于 Gilbert Curve 的图片混淆与还原",
    "0.2.0",
)
class ImageConfusionPlugin(Star):
    def __init__(self, context: Context, config: dict[str, Any] | None = None):
        super().__init__(context)
        self.config = config or {}
        self._transform_lock = asyncio.Lock()
        self._active_outputs: set[Path] = set()
        self.output_dir = Path(get_astrbot_data_path()) / "plugin_data" / "astrbot_plugin_image_confusion" / "outputs"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._cleanup_old_outputs()

    @filter.custom_filter(ImageCommandFilter, False)
    async def image_command(self, event: AstrMessageEvent):
        """用法：/混淆2 或 /解混淆2，附图或回复图片。多图按顺序处理，每张执行相同次数。"""
        parsed = _parse_image_command(event.get_message_str() or "")
        if not parsed:
            return
        mode, count = parsed
        await self._handle(event, mode=mode, count=count)

    async def _handle(self, event: AstrMessageEvent, mode: str, count: int) -> None:
        event.should_call_llm(False)
        event.stop_event()
        self._cleanup_old_outputs()

        batch = self.config.get("batch", {})
        if not isinstance(batch, dict):
            batch = {}
        try:
            limit = max(1, min(20, int(batch.get("max_images", 9))))
        except (TypeError, ValueError, OverflowError):
            limit = 9
        send_mode = batch.get("send_mode", "auto")
        if send_mode not in ("auto", "forward", "normal"):
            send_mode = "auto"

        images = await select_images(event, limit)
        if not images:
            await event.send(MessageChain().message(
                "请直接带图或回复图片发送 /混淆 或 /解混淆。"
                "若无法读取合并消息，请展开后重新附上原图。"
            ))
            return
        if len(images) > limit:
            await event.send(MessageChain().message(
                f"每批最多处理 {limit} 张图片。本次超过上限，未处理，请分批发送。"
            ))
            return

        results: list[ImageResult] = []
        try:
            for index, image in enumerate(images, 1):
                item = await self._process_one(image, mode, count)
                if len(images) > 1:
                    item.text = f"[{index}/{len(images)}] {item.text}"
                if item.path:
                    self._active_outputs.add(item.path)
                results.append(item)
            await send_results(event, results, send_mode)
        finally:
            for item in results:
                if item.path:
                    self._active_outputs.discard(item.path)

    async def _process_one(self, image: CompImage | None, mode: str, count: int) -> ImageResult:
        action = "混淆" if mode == "scramble" else "解混淆"
        if image is None:
            return ImageResult(f"{action}失败：无法读取转发图片，请重新附上原图。")
        try:
            source = await asyncio.wait_for(image.convert_to_file_path(), timeout=30)
        except Exception as exc:
            logger.warning("图片混淆：取图失败 (%s)", type(exc).__name__)
            return ImageResult(f"{action}失败：取图失败或超时，请重新发送原图。")

        output = self.output_dir / f"confusion_{mode}_{uuid.uuid4().hex}.png"
        try:
            # A single large image already needs several full-size buffers.
            # Yield between images so other conversations can make progress.
            async with self._transform_lock:
                width, height, _, _ = await asyncio.to_thread(
                    transform_image_file, source, str(output), mode=mode, count=count
                )
        except Exception as exc:
            logger.warning("图片混淆：处理失败 (%s)", type(exc).__name__)
            reason = "图片损坏或格式不支持，请更换原图。"
            if isinstance(exc, ValueError) and str(exc).startswith(("图片文件过大", "图片像素")):
                reason = str(exc)
            return ImageResult(f"{action}失败：{reason}")
        return ImageResult(f"{action}完成，次数={count}，尺寸={width}x{height}", output)

    def _retention_hours(self) -> float:
        cleanup_config = self.config.get("cleanup", {}) if isinstance(self.config, dict) else {}
        if not isinstance(cleanup_config, dict):
            return 24.0
        raw_value = cleanup_config.get("retention_hours", 24)
        try:
            return max(0.0, float(raw_value))
        except (TypeError, ValueError):
            return 24.0

    def _cleanup_old_outputs(self) -> None:
        retention_hours = self._retention_hours()
        if retention_hours <= 0:
            return

        cutoff = time.time() - retention_hours * 3600
        removed = 0
        try:
            for path in self.output_dir.glob("*.png"):
                try:
                    if path not in self._active_outputs and path.is_file() and path.stat().st_mtime < cutoff:
                        path.unlink()
                        removed += 1
                except FileNotFoundError:
                    continue
                except Exception:
                    logger.warning("[图片混淆/解混淆插件] 清理过期输出失败: %s", path, exc_info=True)
        except Exception:
            logger.warning("[图片混淆/解混淆插件] 扫描输出目录失败: %s", self.output_dir, exc_info=True)
            return

        if removed:
            logger.info(
                "[图片混淆/解混淆插件] 已清理 %s 个过期输出文件 retention_hours=%s",
                removed,
                retention_hours,
            )
