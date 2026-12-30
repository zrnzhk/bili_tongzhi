import base64
import sys
import unittest
from dataclasses import dataclass
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from PIL import Image as PillowImage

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
    data: bytes | str

    @staticmethod
    def fromBytes(data):
        return Image(data)

    @staticmethod
    def fromURL(url):
        return Image(url)


def _mock_response(response):
    request = MagicMock()
    request.__aenter__ = AsyncMock(return_value=response)
    request.__aexit__ = AsyncMock(return_value=False)
    return request


async def _iter_bytes(data: bytes):
    yield data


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
        retry_patch = patch.object(delivery, "_RETRY_DELAY", 0)
        retry_patch.start()
        self.addCleanup(retry_patch.stop)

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
        self.assertEqual(self.session.get.call_count, 2)
        self.assertEqual(result, {"status": "sent", "images": 1})
        self.context.send_message.assert_awaited_once_with(
            self.target,
            MessageChain([Plain(rendered["text"]), Image("https://i0.hdslb.com/bfs/live/cover.jpg")]),
        )

    async def test_url_fallback_send_failure_resends_text_only(self):
        self.session.get.side_effect = aiohttp.ClientConnectionError()
        self.context.send_message.side_effect = [RuntimeError(), True]
        event = {"name": "示例主播", "images": ["https://i0.hdslb.com/bfs/live/cover.jpg"]}
        rendered = delivery.render("live", None, event)
        result = await delivery.send(self.context, self.session, self.target, rendered)
        self.assertEqual(result, {"status": "partial", "images": 0})
        self.assertEqual(self.context.send_message.await_count, 2)
        self.assertEqual(
            self.context.send_message.await_args_list[1].args,
            (self.target, MessageChain([Plain(rendered["text"])])),
        )

    async def test_live_cover_falls_back_to_second_candidate_with_limit_one(self):
        png_bytes = base64.b64decode(delivery._sample_image("#00a1d6").split(",", 1)[1])
        self.session.get.side_effect = [
            _mock_response(SimpleNamespace(status=404, content_type="text/html", content_length=0)),
            _mock_response(
                SimpleNamespace(
                    status=200,
                    content_type="image/png",
                    content_length=len(png_bytes),
                    content=SimpleNamespace(iter_chunked=lambda _size: _iter_bytes(png_bytes)),
                )
            ),
        ]
        event = {
            "name": "示例主播",
            "images": [
                "https://i0.hdslb.com/bfs/live/cover.jpg",
                "https://i0.hdslb.com/bfs/live/keyframe.jpg",
            ],
        }
        rendered = delivery.render("live", None, event)
        self.assertEqual(rendered["max_images"], 1)
        self.assertEqual(delivery.render("dynamic", None, {"images": []})["max_images"], 9)
        result = await delivery.send(self.context, self.session, self.target, rendered)
        self.assertEqual(self.session.get.call_count, 2)
        self.assertEqual(result, {"status": "sent", "images": 1})
        self.context.send_message.assert_awaited_once_with(
            self.target, MessageChain([Plain(rendered["text"]), Image(png_bytes)])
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

    async def test_12mp_smartphone_photo_downloads_and_sends(self):
        encoded = BytesIO()
        with PillowImage.new("RGB", (4032, 3024), "#00a1d6") as image:
            image.save(encoded, format="JPEG")
        jpeg_bytes = encoded.getvalue()
        self.session.get.return_value = _mock_response(
            SimpleNamespace(
                status=200,
                content_type="image/jpeg",
                content_length=len(jpeg_bytes),
                content=SimpleNamespace(iter_chunked=lambda _size: _iter_bytes(jpeg_bytes)),
            )
        )
        event = {
            "name": "示例 UP 主",
            "images": ["http://i0.hdslb.com/bfs/new_dyn/sample.jpg"],
        }
        rendered = delivery.render("dynamic", None, event)
        result = await delivery.send(self.context, self.session, self.target, rendered)
        self.assertEqual(result, {"status": "sent", "images": 1})
        self.assertEqual(self.session.get.call_count, 1)
        self.context.send_message.assert_awaited_once_with(
            self.target, MessageChain([Plain(rendered["text"]), Image(jpeg_bytes)])
        )

    async def test_oversized_pixel_and_byte_cdn_images_fallback_to_url_without_retry(self):
        png_bytes = base64.b64decode(delivery._sample_image("#00a1d6").split(",", 1)[1])

        with self.subTest(case="pixel_limit"), patch.object(delivery, "_MAX_IMAGE_PIXELS", 100):
            self.session.get.reset_mock()
            self.context.send_message.reset_mock()
            self.session.get.return_value = _mock_response(
                SimpleNamespace(
                    status=200,
                    content_type="image/png",
                    content_length=len(png_bytes),
                    content=SimpleNamespace(iter_chunked=lambda _size: _iter_bytes(png_bytes)),
                )
            )
            url = "https://i0.hdslb.com/bfs/new_dyn/big.png"
            rendered = delivery.render("dynamic", None, {"name": "示例 UP 主", "images": [url]})
            result = await delivery.send(self.context, self.session, self.target, rendered)
            self.assertEqual(self.session.get.call_count, 1)
            self.assertEqual(result, {"status": "sent", "images": 1})
            self.context.send_message.assert_awaited_once_with(
                self.target, MessageChain([Plain(rendered["text"]), Image(url)])
            )

        with self.subTest(case="byte_limit"), patch.object(delivery, "_MAX_IMAGE_BYTES", 10):
            self.session.get.reset_mock()
            self.context.send_message.reset_mock()
            self.session.get.return_value = _mock_response(
                SimpleNamespace(status=200, content_type="image/jpeg", content_length=100)
            )
            url = "https://i0.hdslb.com/bfs/new_dyn/large.jpg"
            rendered = delivery.render("dynamic", None, {"name": "示例 UP 主", "images": [url]})
            result = await delivery.send(self.context, self.session, self.target, rendered)
            self.assertEqual(self.session.get.call_count, 1)
            self.assertEqual(result, {"status": "sent", "images": 1})
            self.context.send_message.assert_awaited_once_with(
                self.target, MessageChain([Plain(rendered["text"]), Image(url)])
            )

        with self.subTest(case="inline_pixel_limit"), patch.object(delivery, "_MAX_IMAGE_PIXELS", 100):
            self.session.get.reset_mock()
            self.context.send_message.reset_mock()
            rendered = delivery.render("live", None, delivery.sample("live"))
            result = await delivery.send(self.context, self.session, self.target, rendered)
            self.assertEqual(result, {"status": "partial", "images": 0})
            self.session.get.assert_not_called()

    async def test_total_byte_budget_exhausted_falls_back_remaining_cdn_images_to_url(self):
        png_bytes = base64.b64decode(delivery._sample_image("#00a1d6").split(",", 1)[1])
        first_url = "https://i0.hdslb.com/bfs/new_dyn/first.png"
        second_url = "https://i0.hdslb.com/bfs/new_dyn/second.png"
        self.session.get.return_value = _mock_response(
            SimpleNamespace(
                status=200,
                content_type="image/png",
                content_length=len(png_bytes),
                content=SimpleNamespace(iter_chunked=lambda _size: _iter_bytes(png_bytes)),
            )
        )
        with patch.object(delivery, "_MAX_TOTAL_BYTES", len(png_bytes)):
            rendered = delivery.render(
                "dynamic", None, {"name": "示例 UP 主", "images": [first_url, second_url]}
            )
            result = await delivery.send(self.context, self.session, self.target, rendered)
        self.assertEqual(self.session.get.call_count, 1)
        self.assertEqual(result, {"status": "sent", "images": 2})
        self.context.send_message.assert_awaited_once_with(
            self.target,
            MessageChain([Plain(rendered["text"]), Image(png_bytes), Image(second_url)]),
        )

    def test_render_omits_blank_lines_from_empty_fields_but_keeps_intentional_breaks(self):
        empty_title = delivery.render("dynamic", None, {
            "published_at": 1798621106,
            "name": "炫神_",
            "action": "发布了动态",
            "title": "",
            "text": "[星星眼][星星眼]",
            "url": "https://t.bilibili.com/1287556918199451656",
        })
        self.assertEqual(
            empty_title["text"],
            "发布时间：2026-12-30 16:58:26\n炫神_ 发布了动态\n[星星眼][星星眼]\nhttps://t.bilibili.com/1287556918199451656",
        )

        empty_text = delivery.render("dynamic", None, {
            "published_at": 1798621501,
            "name": "yizhilugou",
            "action": "投稿了视频",
            "title": "轮子妈也成完美机制怪了？？海克斯大乱斗天胡集锦！",
            "text": "",
            "url": "https://www.bilibili.com/video/BV1NF2LzHEX7",
        })
        self.assertEqual(
            empty_text["text"],
            "发布时间：2026-12-30 17:05:01\nyizhilugou 投稿了视频\n轮子妈也成完美机制怪了？？海克斯大乱斗天胡集锦！\nhttps://www.bilibili.com/video/BV1NF2LzHEX7",
        )

        forwarded = delivery.render("dynamic", None, {
            "published_at": 1798621501,
            "name": "转发者",
            "action": "转发了动态",
            "title": "",
            "text": "转发理由\n\n原动态｜原作者：轮子妈也成完美机制怪了",
            "url": "https://t.bilibili.com/123",
        })
        self.assertIn("转发理由\n\n原动态｜原作者：轮子妈也成完美机制怪了", forwarded["text"])
        self.assertNotIn("转发了动态\n\n转发理由", forwarded["text"])

        custom = delivery.render("dynamic", {"text": "{name} {action}\n\n{url}"}, {
            "name": "示例 UP 主",
            "action": "发布了动态",
            "url": "https://t.bilibili.com/123",
        })
        self.assertEqual(custom["text"], "示例 UP 主 发布了动态\n\nhttps://t.bilibili.com/123")

    def test_template_accepts_literal_braces_and_rejects_format_expressions(self):
        rendered = delivery.render("live", {"text": "{{开播}} {name}"}, {"name": "示例{title}"})
        self.assertEqual(rendered["text"], "{开播} 示例{title}")
        for text in (" ", "{name.upper}", "{name[0]}", "{name!r}", "{name:>100}", "{text}", "{name"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                delivery.validate_template("live", {"text": text})

    def test_dynamic_publish_time_starts_default_text_in_china_time(self):
        sample = delivery.sample("dynamic")
        self.assertEqual(
            delivery.render("dynamic", None, sample)["text"].splitlines()[0],
            "发布时间：2026-01-01 12:30:00",
        )
        for timestamp in (None, 0, -1, True, "1767241800", 10**100):
            with self.subTest(timestamp=timestamp):
                notice = delivery.render("dynamic", None, {"published_at": timestamp})
                self.assertEqual(notice["text"].splitlines()[0], "发布时间：未知")

    def test_one_live_template_renders_both_actions_with_explicit_image_setting(self):
        self.assertEqual(set(delivery.DEFAULTS), {"live", "dynamic"})
        self.assertEqual(set(delivery.VARIABLES), {"live", "dynamic"})
        sample = delivery.sample("live")
        live_notice = delivery.render("live", None, sample)
        end_notice = delivery.render("end", None, sample)
        self.assertEqual(live_notice["text"].splitlines()[0], "示例主播 开播了")
        self.assertEqual(end_notice["text"].splitlines()[0], "示例主播 下播了")
        self.assertEqual(live_notice["images"], sample["images"])
        self.assertEqual(end_notice["images"], [])

        shared = {"text": "{name}刚刚{action}", "images": True}
        self.assertEqual(delivery.render("live", shared, sample)["text"], "示例主播刚刚开播了")
        self.assertEqual(delivery.render("end", shared, sample)["text"], "示例主播刚刚下播了")
        self.assertEqual(delivery.render("end", shared, sample)["images"], sample["images"])


if __name__ == "__main__":
    unittest.main()
