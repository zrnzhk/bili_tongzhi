import base64
import sys
import unittest
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

try:
    from astrbot_plugin_bili_tongzhi import delivery
except ModuleNotFoundError as exc:
    if exc.name != "astrbot_plugin_bili_tongzhi":
        raise
    import delivery


@dataclass
class MessageChain:
    chain: list


@dataclass
class Plain:
    text: str


@dataclass
class Image:
    data: bytes

    @staticmethod
    def fromBytes(data):
        return Image(data)


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.context = SimpleNamespace(send_message=AsyncMock(return_value=True))
        self.target = "onebot:GroupMessage:1234"
        self.session = MagicMock()
        self.sdk = patch.dict(
            sys.modules,
            {
                "astrbot.api.event": SimpleNamespace(MessageChain=MessageChain),
                "astrbot.api.message_components": SimpleNamespace(Image=Image, Plain=Plain),
            },
        )
        self.sdk.start()
        self.addCleanup(self.sdk.stop)

    async def test_sample_images_preserve_order_before_and_after_text(self):
        event = delivery.sample("dynamic")
        expected_images = [Image(base64.b64decode(url.split(",", 1)[1])) for url in event["images"]]
        self.assertNotEqual(expected_images[0], expected_images[1])
        for position in ("before", "after"):
            with self.subTest(position=position):
                rendered = delivery.render("dynamic", {"position": position}, event)
                result = await delivery.send(self.context, self.session, self.target, rendered)
                self.assertEqual(result, {"status": "sent", "images": 2})
                text = [Plain(rendered["text"])]
                expected = expected_images + text if position == "before" else text + expected_images
                self.context.send_message.assert_awaited_with(self.target, MessageChain(expected))
        self.session.get.assert_not_called()

    async def test_download_failure_does_not_drop_text(self):
        self.session.get.side_effect = aiohttp.ClientConnectionError()
        event = {"name": "示例主播", "images": ["https://i0.hdslb.com/bfs/live/cover.jpg"]}
        rendered = delivery.render("live", None, event)
        result = await delivery.send(self.context, self.session, self.target, rendered)
        self.assertEqual(result, {"status": "partial", "images": 0})
        self.context.send_message.assert_awaited_once_with(
            self.target, MessageChain([Plain(rendered["text"])])
        )

    async def test_bad_urls_and_invalid_image_data_do_not_make_requests(self):
        rendered = delivery.render(
            "dynamic",
            None,
            {"images": ["https://i1.hdslb.com.example/bfs/file.png", "data:image/png;base64,cG5n"]},
        )
        result = await delivery.send(self.context, self.session, self.target, rendered)
        self.assertEqual(result, {"status": "partial", "images": 0})
        self.session.get.assert_not_called()
        self.context.send_message.assert_awaited_once()

    async def test_redirect_is_rejected_without_reading_destination(self):
        request = self.session.get.return_value
        request.__aenter__.return_value = SimpleNamespace(status=302)
        event = {"images": ["//i2.hdslb.com/bfs/live/cover.jpg"]}
        rendered = delivery.render("live", None, event)
        result = await delivery.send(self.context, self.session, self.target, rendered)
        self.assertEqual(result, {"status": "partial", "images": 0})
        (url,) = self.session.get.call_args.args
        self.assertEqual(str(url), "https://i2.hdslb.com/bfs/live/cover.jpg")
        self.assertFalse(self.session.get.call_args.kwargs["allow_redirects"])
        self.assertNotIn("Cookie", self.session.get.call_args.kwargs["headers"])

    def test_template_accepts_literal_braces_and_rejects_format_expressions(self):
        rendered = delivery.render("live", {"text": "{{开播}} {name}"}, {"name": "示例{title}"})
        self.assertEqual(rendered["text"], "{开播} 示例{title}")
        for text in (" ", "{name.upper}", "{name[0]}", "{name!r}", "{name:>100}", "{text}", "{name"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                delivery.validate_template("live", {"text": text})


if __name__ == "__main__":
    unittest.main()
