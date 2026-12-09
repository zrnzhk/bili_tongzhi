import unittest
from collections import deque

from collector import BiliClient, FeedError, _sign_wbi, _wbi_key


_KEY_RESPONSE = {
    "wbi_img": {
        "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
        "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
    },
}


class Response:
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_details):
        return None

    async def json(self, **kwargs):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class Session:
    def __init__(self, *responses):
        self.responses = deque(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.popleft()


def post(dynamic_id, kind, *, name="测试账号", text="", major=None, orig=None):
    return {
        "id_str": dynamic_id,
        "type": f"DYNAMIC_TYPE_{kind}",
        "modules": {
            "module_author": {"name": name},
            "module_dynamic": {"desc": {"text": text} if text else None, "major": major},
        },
        "orig": orig,
    }


class CollectorTests(unittest.IsolatedAsyncioTestCase):
    def test_wbi_matches_reference_vector(self):
        signed = _sign_wbi(
            {"foo": "114!", "bar": "514", "zab": "1919810"},
            _wbi_key(_KEY_RESPONSE), 1702204169,
        )
        self.assertEqual(signed["w_rid"], "8f6f2b5b3d485fe1886cec6a0be8c5d4")
        self.assertEqual(signed["foo"], "114")

    async def test_live_distinguishes_broadcast_carousel_and_missing(self):
        session = Session(
            Response(200, {"code": 0, "data": {
                "11": {"live_status": 1, "room_id": 50, "uname": "UP 主", "title": "直播",
                       "keyframe": "//i0.hdslb.com/live.jpg"},
                "12": {"live_status": 2, "room_id": 55},
            }}),
            Response(200, {"code": 0, "data": []}),
        )
        client = BiliClient(session, "SESSDATA=test")
        states = await client.live_states(["11", "12", "13"])
        self.assertEqual(states["11"], {
            "active": True, "name": "UP 主", "title": "直播",
            "url": "https://live.bilibili.com/50", "images": ["https://i0.hdslb.com/live.jpg"],
        })
        self.assertFalse(states["12"]["active"])
        self.assertNotIn("13", states)
        method, _, options = session.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(options["json"], {"uids": [11, 12, 13]})
        self.assertNotIn("Cookie", options["headers"])
        self.assertEqual(await client.live_states(["13"]), {})

    async def test_guest_dynamics_parse_text_images_video_and_forward(self):
        photo = "https://i0.hdslb.com/photo.png"
        cover = "https://i0.hdslb.com/cover.jpg"
        video = post("101", "AV", name="原作者", major={
            "type": "MAJOR_TYPE_ARCHIVE",
            "archive": {"title": "视频标题", "desc": "视频说明", "cover": cover},
        })
        items = [
            post("100", "WORD", text="纯文字"),
            video,
            post("102", "DRAW", major={
                "type": "MAJOR_TYPE_OPUS",
                "opus": {"summary": {"text": "图片说明"}, "pics": [{"url": photo}]},
            }),
            post("103", "FORWARD", text="转发理由", orig=video),
        ]
        session = Session(
            Response(200, {"code": 0, "data": {"b_3": "guest-identifier"}}),
            Response(200, {"code": -101, "data": _KEY_RESPONSE}),
            Response(200, {"code": 0, "data": {"items": items}}),
            Response(200, {"code": 0, "data": {"items": []}}),
        )
        client = BiliClient(session)
        text, clip, picture, forward = await client.dynamics("20")
        self.assertEqual(text["text"], "纯文字")
        self.assertEqual((clip["title"], clip["images"]), ("视频标题", [cover]))
        self.assertEqual((picture["text"], picture["images"]), ("图片说明", [photo]))
        self.assertEqual(forward["url"], "https://t.bilibili.com/103")
        self.assertEqual(forward["images"], [cover])
        self.assertIn("转发理由", forward["text"])
        self.assertIn("原作者：视频标题", forward["text"])
        self.assertEqual(await client.dynamics("21"), [])
        self.assertEqual(len(session.calls), 4)
        request = session.calls[-1][2]
        self.assertEqual(request["headers"]["Cookie"], "buvid3=guest-identifier")
        self.assertEqual(request["params"]["host_mid"], "21")
        self.assertIn("w_rid", request["params"])

    async def test_ambiguity_and_rate_limits_raise(self):
        session = Session(
            Response(200, {"code": 0, "data": _KEY_RESPONSE}),
            Response(200, {"code": -352, "data": None}),
            Response(200, {"code": 0, "data": {"items": None}}),
            Response(200, {"code": 0, "data": {"items": [{"id_str": "broken"}]}}),
            Response(429, None),
            Response(200, ValueError("malformed JSON")),
        )
        client = BiliClient(session, "SESSDATA=test")
        with self.assertRaises(FeedError) as captured:
            await client.dynamics("20")
        self.assertTrue(captured.exception.rate_limited)
        self.assertEqual(captured.exception.code, -352)
        self.assertEqual(session.calls[1][2]["headers"]["Cookie"], "SESSDATA=test")
        with self.assertRaises(FeedError):
            await client.dynamics("20")
        with self.assertRaises(FeedError):
            await client.dynamics("20")
        with self.assertRaises(FeedError) as captured:
            await client.live_states(["20"])
        self.assertTrue(captured.exception.rate_limited)
        self.assertEqual(captured.exception.status, 429)
        with self.assertRaises(FeedError):
            await client.live_states(["20"])
