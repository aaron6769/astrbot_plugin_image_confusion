"""QQ image selection and delivery. Keep OneBot payloads out of the pixel code."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import Forward, Image, Node, Nodes, Plain, Reply


# The QQ adapter encodes an entire forward as base64 before sending it.
MAX_MESSAGE_BYTES = 16 * 1024 * 1024


def _forward_image(data: dict) -> Image | None:
    # A raw forwarded "file" may name a local file. Never open it as a path.
    url = data.get("url") or data.get("file")
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if not url.startswith(("https://", "http://")) or not re.fullmatch(
        r"(?:[a-z0-9-]+\.)+qpic\.cn|multimedia\.nt\.qq\.com\.cn", parsed.netloc.lower()
    ):
        return None
    return Image.fromURL(url)


async def _read_forward(event: AstrMessageEvent, card: Forward, limit: int) -> list[Image | None]:
    """Read just one card, without following nested forwards or resolving arbitrary IDs."""
    try:
        # OneBot v11 and QQ implementations use different names for the same ID.
        payload = await asyncio.wait_for(
            event.bot.call_action(
                "get_forward_msg", id=card.id, message_id=card.id, self_id=event.get_self_id()
            ),
            timeout=10,
        )
    except Exception as exc:
        logger.warning("图片混淆：无法读取合并消息 (%s)", type(exc).__name__)
        return []
    if not isinstance(payload, dict):
        return []
    payload = payload.get("data", payload)
    if not isinstance(payload, dict):
        return []
    messages = payload.get("messages") or payload.get("message") or payload.get("nodes")
    if not isinstance(messages, list):
        return []
    images = []
    for message in messages:
        if isinstance(message, dict) and message.get("type") == "node":
            message = message.get("data")
        if not isinstance(message, dict):
            continue
        content = message.get("content") or message.get("message")
        if not isinstance(content, list):
            continue
        for segment in content:
            if isinstance(segment, dict) and segment.get("type") == "image":
                data = segment.get("data")
                images.append(_forward_image(data) if isinstance(data, dict) else None)
                if len(images) > limit:
                    return images
    return images


async def select_images(event: AstrMessageEvent, limit: int) -> list[Image | None]:
    """Direct attachments win over the quoted message. Do not deduplicate repeats."""
    parts = event.get_messages()
    direct = [part for part in parts if isinstance(part, Image)]
    if direct:
        return direct

    reply = next((part for part in parts if isinstance(part, Reply)), None)
    if not reply or not reply.chain:
        return []
    images = []
    for part in reply.chain:
        if isinstance(part, Image):
            images.append(part)
        elif isinstance(part, (Node, Nodes)):
            nodes = part.nodes if isinstance(part, Nodes) else [part]
            for node in nodes:
                images.extend(item for item in node.content if isinstance(item, Image))
    if images:
        return images

    card = next((part for part in reply.chain if isinstance(part, Forward)), None)
    if (
        card
        and card.id
        and event.get_platform_name() == "aiocqhttp"
        and event.get_self_id()
        and str(reply.sender_id) == str(event.get_self_id())
    ):
        return await _read_forward(event, card, limit)
    return []


@dataclass
class ImageResult:
    text: str
    path: Path | None = None

    def components(self) -> list:
        if self.path is None:
            return [Plain(self.text)]
        return [Plain(self.text + "\n"), Image.fromFileSystem(str(self.path))]


def _pages(results: list[ImageResult]) -> Iterator[list[ImageResult]]:
    page = []
    size = 0
    for result in results:
        try:
            length = result.path.stat().st_size if result.path else 0
        except OSError:
            result = ImageResult(f"{result.text}；结果图已不可用，请重试。")
            length = 0
        if size and length and size + length > MAX_MESSAGE_BYTES:
            yield page
            page, size = [], 0
        page.append(result)
        size += length
    if page:
        yield page


async def send_results(event: AstrMessageEvent, results: list[ImageResult], mode: str) -> None:
    if not any(item.path for item in results):
        await event.send(MessageChain().message("\n".join(item.text for item in results)))
        return

    merge = mode == "forward" or (mode == "auto" and len(results) > 1)
    merge = merge and event.get_platform_name() == "aiocqhttp"
    for page in _pages(results):
        if merge:
            try:
                nodes = [
                    Node(uin=str(event.get_self_id()), name="图片混淆助手", content=item.components())
                    for item in page
                ]
                await event.send(MessageChain(chain=[Nodes(nodes=nodes)]))
                continue
            except TimeoutError:
                # The gateway may have accepted the card. Avoid duplicate delivery.
                await event.send(MessageChain().message("合并消息发送超时，请先查看聊天记录再重试。"))
                continue
            except Exception as exc:
                logger.warning("图片混淆：合并转发失败，改发普通图文 (%s)", type(exc).__name__)
                merge = False

        # Keep the fallback to one ordinary message per page, not one per image.
        chain = []
        for item in page:
            if chain:
                chain.append(Plain("\n"))
            chain.extend(item.components())
        try:
            await event.send(MessageChain(chain=chain))
        except Exception as exc:
            logger.warning("图片混淆：发送结果图失败 (%s)", type(exc).__name__)
            await event.send(MessageChain().message("结果图发送失败，请减少图片数量或分批重试。"))
