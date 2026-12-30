from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image as PILImage

from image_confusion_core import transform_rgba_bytes


@dataclass
class Plain:
    text: str


@dataclass
class Image:
    path: str | None
    downloads: int = 0
    url: str | None = None

    @classmethod
    def fromFileSystem(cls, path):
        return cls(str(path))

    @classmethod
    def fromURL(cls, url):
        return cls(None, url=url)

    async def convert_to_file_path(self):
        self.downloads += 1
        if self.path is None:
            raise OSError("cannot download /private/bot/secret.png")
        return self.path


@dataclass
class Reply:
    chain: list
    sender_id: str = "0"


@dataclass
class Forward:
    id: str


@dataclass
class Node:
    content: list
    uin: str = "0"
    name: str = ""


@dataclass
class Nodes:
    nodes: list[Node]


@dataclass
class MessageChain:
    chain: list = field(default_factory=list)

    def message(self, text):
        self.chain.append(Plain(text))
        return self


class Event:
    def __init__(self, command, components, *, fail_forward=False):
        self.command = command
        self.components = components
        self.fail_forward = fail_forward
        self.sent = []
        self.attempts = []
        self.stopped = False
        self.call_llm = True

    def get_messages(self):
        return self.components

    def get_message_str(self):
        return self.command

    def get_self_id(self):
        return "123456"

    def get_platform_name(self):
        return "aiocqhttp"

    def should_call_llm(self, value):
        self.call_llm = value

    def stop_event(self):
        self.stopped = True

    async def send(self, message):
        self.attempts.append(message)
        if self.fail_forward and any(isinstance(c, Nodes) for c in message.chain):
            raise RuntimeError("forward not supported")
        self.sent.append(message)


class MockStar:
    def __init__(self, context):
        self.context = context


def _load_plugin():
    """Import the real entry point without requiring a running AstrBot instance."""
    def decorator(*args, **kwargs):
        return lambda target: target

    components = SimpleNamespace(
        Image=Image, Plain=Plain, Reply=Reply, Node=Node, Nodes=Nodes, Forward=Forward
    )
    filters = SimpleNamespace(CustomFilter=object, custom_filter=decorator)
    spec = importlib.util.spec_from_file_location(
        "_image_command_plugin", Path(__file__).resolve().parents[1] / "__init__.py"
    )
    package = importlib.util.module_from_spec(spec)
    stubs = {
        spec.name: package,
        "astrbot.api": SimpleNamespace(logger=Mock(), message_components=components),
        "astrbot.api.message_components": components,
        "astrbot.api.event": SimpleNamespace(
            AstrMessageEvent=Event, MessageChain=MessageChain, filter=filters
        ),
        "astrbot.api.star": SimpleNamespace(Context=object, Star=MockStar, register=decorator),
        "astrbot.core.utils.astrbot_path": SimpleNamespace(get_astrbot_data_path=None),
    }
    with patch.dict(sys.modules, stubs):
        spec.loader.exec_module(package)
        return package.main, package.image_messages


plugin_module, image_messages = _load_plugin()


def images(chain):
    return [item for item in chain if isinstance(item, Image)]


def pixels(image):
    with PILImage.open(image.path) as opened:
        return opened.size, opened.convert("RGBA").tobytes()


class ImageCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.object(plugin_module, "get_astrbot_data_path", return_value=self.root)
        )
        self.plugin = plugin_module.ImageConfusionPlugin(None)

    def image(self, name, size=(7, 5)):
        path = self.root / f"{name}.png"
        data = bytes(i % 256 for i in range(size[0] * size[1] * 4))
        with PILImage.frombytes("RGBA", size, data) as source:
            source.save(path)
        return Image.fromFileSystem(path)

    def forward_nodes(self, event):
        self.assertEqual(len(event.sent), 1)
        self.assertEqual(len(event.sent[0].chain), 1)
        forward = event.sent[0].chain[0]
        self.assertIsInstance(forward, Nodes)
        self.assertTrue(all(isinstance(node, Node) for node in forward.nodes))
        return forward.nodes

    def text_only(self, event):
        self.assertEqual(len(event.sent), 1)
        chain = event.sent[0].chain
        self.assertTrue(all(isinstance(c, Plain) for c in chain))
        text = "".join(c.text for c in chain)
        self.assertTrue(text.strip())
        return text

    async def test_single_image_stays_inline(self):
        event = Event("/混淆", [self.image("single")])
        await self.plugin.image_command(event)
        self.assertTrue(event.stopped)
        self.assertFalse(event.call_llm)
        self.assertEqual(len(event.sent), 1)
        self.assertEqual([type(c) for c in event.sent[0].chain], [Plain, Image])

    async def test_direct_batch_takes_priority_and_forward_reply_round_trips(self):
        quoted = self.image("quoted")
        first, second = self.image("a"), self.image("b", (8, 3))
        inputs = [first, second, first]
        event = Event("/混淆3", [Reply([quoted]), *inputs])
        await self.plugin.image_command(event)
        self.assertEqual(quoted.downloads, 0)
        nodes = self.forward_nodes(event)
        self.assertEqual(len(nodes), len(inputs))
        for source, node in zip(inputs, nodes):
            (result,) = images(node.content)
            size, data = pixels(source)
            expected, _, _ = transform_rgba_bytes(data, *size, "scramble", count=3)
            self.assertEqual(pixels(result), (size, expected))

        reply = Event("/解混淆3", [Reply(event.sent[0].chain)])
        await self.plugin.image_command(reply)
        restored = [
            pixels(img) for node in self.forward_nodes(reply) for img in images(node.content)
        ]
        self.assertEqual(restored, list(map(pixels, inputs)))

    async def test_quoted_images_and_explicit_send_modes(self):
        pair = [self.image("a"), self.image("b", (9, 4))]
        for mode, sources in (("auto", pair), ("forward", pair[:1]), ("normal", pair)):
            with self.subTest(mode=mode):
                self.plugin.config = {"batch": {"send_mode": mode}}
                event = Event("/解混淆2", [Reply([Plain("caption"), *sources])])
                await self.plugin.image_command(event)
                if mode == "normal":
                    outputs = [img for msg in event.sent for img in images(msg.chain)]
                else:
                    outputs = [
                        img for node in self.forward_nodes(event) for img in images(node.content)
                    ]
                self.assertEqual(
                    [pixels(img)[0] for img in outputs], [pixels(img)[0] for img in sources]
                )

    async def test_download_error_keeps_its_position_and_hides_paths(self):
        event = Event("/混淆", [self.image("a"), Image(None), self.image("b")])
        await self.plugin.image_command(event)
        nodes = self.forward_nodes(event)
        self.assertEqual([len(images(node.content)) for node in nodes], [1, 0, 1])
        self.assertTrue(any(isinstance(c, Plain) and c.text for c in nodes[1].content))
        self.assertNotIn("/private/bot", str(nodes))

    async def test_bad_png_does_not_interrupt_batch_or_cleanup(self):
        bad = self.root / "bad.png"
        bad.touch()
        event = Event("/混淆", [Image.fromFileSystem(bad), self.image("good")])
        await self.plugin.image_command(event)
        bad_node, good_node = self.forward_nodes(event)
        self.assertFalse(images(bad_node.content))
        self.assertIn("[1/2]", bad_node.content[0].text)
        self.assertEqual(len(images(good_node.content)), 1)
        self.assertFalse(self.plugin._active_outputs)

    async def test_unsupported_adapter_uses_one_inline_message(self):
        event = Event("/混淆", [self.image("one"), self.image("two")])
        event.get_platform_name = lambda: "other"
        await self.plugin.image_command(event)
        self.assertEqual(len(event.attempts), 1)
        self.assertEqual(len(images(event.sent[0].chain)), 2)

    async def test_all_downloads_fail_in_one_safe_text_message(self):
        event = Event("/解混淆", [Image(None), Image(None)])
        await self.plugin.image_command(event)
        self.assertNotIn("/private/bot", self.text_only(event))

    async def test_rejects_whole_oversized_batch_before_download(self):
        for config, count in (({}, 10), ({"max_images": 2}, 3), ({"max_images": 99}, 21)):
            with self.subTest(config=config):
                self.plugin.config = {"batch": config}
                sources = [Image(None) for _ in range(count)]
                event = Event("/混淆", sources)
                await self.plugin.image_command(event)
                self.text_only(event)
                self.assertFalse(any(source.downloads for source in sources))

    async def test_forward_failure_sends_existing_results_inline(self):
        sources = [self.image("a"), self.image("b", (9, 4))]
        event = Event("/混淆", sources, fail_forward=True)
        with patch.object(
            plugin_module, "transform_image_file", wraps=plugin_module.transform_image_file
        ) as transform:
            await self.plugin.image_command(event)
        self.assertEqual(transform.call_count, 2)
        self.assertEqual([source.downloads for source in sources], [1, 1])
        self.assertIsInstance(event.attempts[0].chain[0], Nodes)
        outputs = [img for msg in event.sent for img in images(msg.chain)]
        self.assertEqual([pixels(img)[0] for img in outputs], [(7, 5), (9, 4)])

    async def test_missing_images_returns_usage_hint(self):
        event = Event("/混淆", [Plain("/混淆")])
        await self.plugin.image_command(event)
        self.assertIn("图", self.text_only(event))

    async def test_qq_card_reply_fetches_only_own_card_and_preserves_order(self):
        pair = [self.image("first"), self.image("second", (8, 4))]
        urls = ["https://gchat.qpic.cn/a", "https://multimedia.nt.qq.com.cn/download?x=1"]
        payload = {"messages": [
            {key: [{"type": "image", "data": {"url": url}}]}
            for key, url in zip(("content", "message"), urls)
        ]}
        bot = SimpleNamespace(call_action=AsyncMock(return_value=payload))
        event = Event("/解混淆2", [Reply([Forward("card")], sender_id="123456")])
        event.bot = bot
        with patch.object(Image, "fromURL", side_effect=dict(zip(urls, pair)).__getitem__):
            await self.plugin.image_command(event)
        bot.call_action.assert_awaited_once()
        self.assertEqual(bot.call_action.await_args.args, ("get_forward_msg",))
        self.assertEqual(bot.call_action.await_args.kwargs["id"], "card")
        for node, source in zip(self.forward_nodes(event), pair, strict=True):
            self.assertEqual(node.uin, "123456")
            size, data = pixels(source)
            expected, _, _ = transform_rgba_bytes(data, *size, "descramble", count=2)
            self.assertEqual(pixels(images(node.content)[0]), (size, expected))

        other = Event("/解混淆", [Reply([Forward("other")], sender_id="987")])
        other.bot = bot
        await self.plugin.image_command(other)
        self.assertIn("原图", self.text_only(other))
        bot.call_action.assert_awaited_once()

    async def test_untrusted_forward_references_are_not_opened(self):
        refs = ["file:///private/a", "https://gchat.qpic.cn.invalid/a", "http://localhost/a"]
        event = Event("/混淆", [Reply([Forward("card")], sender_id="123456")])
        event.bot = SimpleNamespace(call_action=AsyncMock(return_value={"data": {"messages": [
            {"content": [{"type": "image", "data": {"file": ref}}]} for ref in refs
        ]}}))
        with patch.object(Image, "convert_to_file_path") as download:
            await self.plugin.image_command(event)
            download.assert_not_called()
        self.assertNotIn("private", self.text_only(event))

    async def test_large_pages_keep_original_numbering_without_duplicate_sends(self):
        event = Event("/混淆", [self.image("a"), self.image("b"), self.image("c")])
        with patch.object(image_messages, "MAX_MESSAGE_BYTES", 1):
            await self.plugin.image_command(event)
        self.assertEqual(len(event.sent), 3)
        for index, message in enumerate(event.sent, 1):
            (node,) = message.chain[0].nodes
            self.assertIn(f"[{index}/3]", node.content[0].text)
            self.assertEqual(len(images(node.content)), 1)

    async def test_forward_timeout_does_not_resend_pictures(self):
        event = Event("/混淆", [self.image("a"), self.image("b")])
        event.send = AsyncMock(side_effect=[TimeoutError, None])
        await self.plugin.image_command(event)
        self.assertEqual(event.send.await_count, 2)
        self.assertIsInstance(event.send.await_args_list[0].args[0].chain[0], Nodes)
        self.assertEqual([type(c) for c in event.send.await_args.args[0].chain], [Plain])
