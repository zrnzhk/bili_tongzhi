import unittest
from collections import deque

from collector import BiliClient, FeedError, _parse_dynamic, _sign_wbi, _wbi_key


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


def post(dynamic_id, kind, *, name="测试账号", face="", text="", major=None, orig=None, pub_ts=None, pub_action=None):
    author = {"name": name, "face": face}
    if pub_ts is not None:
        author["pub_ts"] = pub_ts
    if pub_action is not None:
        author["pub_action"] = pub_action
    return {
        "id_str": dynamic_id,
        "type": f"DYNAMIC_TYPE_{kind}",
        "modules": {
            "module_author": author,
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
                       "cover_from_user": "//i0.hdslb.com/cover.jpg",
                       "keyframe": "//i0.hdslb.com/live.jpg", "face": "//i2.hdslb.com/face.jpg"},
                "12": {"live_status": 2, "room_id": 55},
            }}),
            Response(200, {"code": 0, "data": []}),
        )
        client = BiliClient(session, "SESSDATA=test")
        states = await client.live_states(["11", "12", "13"])
        self.assertEqual(states["11"], {
            "active": True, "name": "UP 主", "title": "直播",
            "url": "https://live.bilibili.com/50",
            "images": ["https://i0.hdslb.com/cover.jpg", "https://i0.hdslb.com/live.jpg"],
            "avatar": "https://i2.hdslb.com/face.jpg",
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
        video = post("101", "AV", name="原作者", pub_ts=1700000001, major={
            "type": "MAJOR_TYPE_ARCHIVE",
            "archive": {"title": "视频标题", "desc": "视频说明", "bvid": "BV1xx411c7mD", "cover": cover},
        })
        items = [
            post("100", "WORD", face="http://i1.hdslb.com/bfs/face/sample.jpg", text="纯文字",
                 pub_ts=1700000000),
            video,
            post("102", "DRAW", major={
                "type": "MAJOR_TYPE_OPUS",
                "opus": {"summary": {"text": "图片说明"}, "pics": [{"url": photo}]},
            }),
            post("103", "FORWARD", text="转发理由", orig=video, pub_ts="1700000003"),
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
        self.assertEqual(text["avatar"], "https://i1.hdslb.com/bfs/face/sample.jpg")
        self.assertEqual(text["published_at"], 1700000000)
        self.assertIsNone(picture["published_at"])
        self.assertEqual(forward["avatar"], "")
        self.assertEqual(forward["published_at"], 1700000003)
        self.assertEqual((clip["title"], clip["images"]), ("视频标题", [cover]))
        self.assertEqual(clip["url"], "https://www.bilibili.com/video/BV1xx411c7mD")
        self.assertEqual((picture["text"], picture["images"]), ("图片说明", [photo]))
        self.assertEqual(forward["url"], "https://www.bilibili.com/video/BV1xx411c7mD")
        self.assertEqual(forward["images"], [cover])
        self.assertIn("转发理由", forward["text"])
        self.assertIn("原作者：视频标题", forward["text"])
        self.assertEqual(await client.dynamics("21"), [])
        self.assertEqual(len(session.calls), 4)
        request = session.calls[-1][2]
        self.assertEqual(request["headers"]["Cookie"], "buvid3=guest-identifier")
        self.assertEqual(request["params"]["host_mid"], "21")
        self.assertIn("w_rid", request["params"])

    async def test_dynamics_skips_live_broadcast_items_but_keeps_forwards(self):
        items = [
            post("201", "LIVE_RCMD", major={"type": "MAJOR_TYPE_LIVE_RCMD"}, pub_action="直播了"),
            post("202", "LIVE", major={"type": "MAJOR_TYPE_LIVE"}),
            post("203", "COMMON_SQUARE", major={"type": "MAJOR_TYPE_LIVE_RCMD"}),
            post("204", "WORD", pub_action="直播了"),
            post("205", "WORD", text="正常文字动态"),
            post("206", "FORWARD", text="来围观", orig=post("200", "LIVE_RCMD", name="好友", pub_action="直播了")),
        ]
        session = Session(
            Response(200, {"code": 0, "data": {"b_3": "guest-identifier"}}),
            Response(200, {"code": -101, "data": _KEY_RESPONSE}),
            Response(200, {"code": 0, "data": {"items": items}}),
        )
        posts = await BiliClient(session).dynamics("20")
        self.assertEqual([item["id"] for item in posts], ["205", "206"])

    async def test_dynamics_extracts_ugc_card_and_video_link_cover(self):
        ugc_cover = "https://i0.hdslb.com/bfs/archive/ugc.jpg"
        link_cover = "https://i0.hdslb.com/bfs/archive/link.jpg"
        ugc_item = post("301", "WORD", text="推荐这个视频")
        ugc_item["modules"]["module_dynamic"]["additional"] = {
            "type": "ADDITIONAL_TYPE_UGC",
            "ugc": {
                "title": "关联视频",
                "cover": ugc_cover,
                "jump_url": "//www.bilibili.com/video/BV1Ab411c7De/",
            },
        }
        link_item = post("302", "WORD", text="https://www.bilibili.com/video/BV1Xy411c7Fg")
        opus_link_item = post("303", "DRAW", major={
            "type": "MAJOR_TYPE_OPUS",
            "opus": {
                "summary": {
                    "text": "点这里看视频",
                    "rich_text_nodes": [
                        {
                            "type": "RICH_TEXT_NODE_TYPE_BV",
                            "rid": "BV1Mn411c7Hi",
                            "jump_url": "//www.bilibili.com/video/BV1Mn411c7Hi",
                        }
                    ],
                },
                "pics": [],
            },
        })
        plain_forward = post("304", "FORWARD", text="转发", orig=post("300", "WORD", text="原文字"))
        session = Session(
            Response(200, {"code": 0, "data": {"b_3": "guest-identifier"}}),
            Response(200, {"code": -101, "data": _KEY_RESPONSE}),
            Response(200, {"code": 0, "data": {"items": [ugc_item, link_item, opus_link_item, plain_forward]}}),
            Response(200, {"code": 0, "data": {"pic": link_cover}}),
            Response(429, None),
        )
        ugc, linked, opus_linked, forward = await BiliClient(session).dynamics("20")
        self.assertEqual(ugc["url"], "https://www.bilibili.com/video/BV1Ab411c7De")
        self.assertEqual(ugc["images"], [ugc_cover])
        self.assertEqual(linked["url"], "https://www.bilibili.com/video/BV1Xy411c7Fg")
        self.assertEqual(linked["images"], [link_cover])
        self.assertEqual(opus_linked["url"], "https://www.bilibili.com/video/BV1Mn411c7Hi")
        self.assertEqual(opus_linked["images"], [])
        self.assertEqual(forward["url"], "https://t.bilibili.com/304")
        self.assertEqual(session.calls[3][1], "https://api.bilibili.com/x/web-interface/view")
        self.assertEqual(session.calls[3][2]["params"], {"bvid": "BV1Xy411c7Fg"})
        self.assertNotIn("Cookie", session.calls[3][2]["headers"])

    def test_dynamic_deduplicates_title_and_ignores_dash_placeholder_desc(self):
        dup_video = post("401", "AV", name="原作者", major={
            "type": "MAJOR_TYPE_ARCHIVE",
            "archive": {
                "title": "轮子妈也成完美机制怪了",
                "desc": "轮子妈也成完美机制怪了",
                "bvid": "BV1NF2LzHEX7",
            },
        })
        dash_video = post("402", "AV", name="原作者", major={
            "type": "MAJOR_TYPE_ARCHIVE",
            "archive": {"title": "无简介视频", "desc": "-", "bvid": "BV1xx411c7mD"},
        })
        forwarded = post("403", "FORWARD", text="转发", orig=dup_video)
        word_dash = post("404", "WORD", text="-")

        parsed_dup = _parse_dynamic(dup_video, "401", "20")
        self.assertEqual((parsed_dup["title"], parsed_dup["text"]), ("轮子妈也成完美机制怪了", ""))

        parsed_dash = _parse_dynamic(dash_video, "402", "20")
        self.assertEqual((parsed_dash["title"], parsed_dash["text"]), ("无简介视频", ""))

        parsed_forward = _parse_dynamic(forwarded, "403", "20")
        self.assertEqual(parsed_forward["text"], "转发\n\n原动态｜原作者：轮子妈也成完美机制怪了")
        self.assertEqual(parsed_forward["text"].count("轮子妈也成完美机制怪了"), 1)

        parsed_word = _parse_dynamic(word_dash, "404", "20")
        self.assertEqual(parsed_word["text"], "-")

    def test_dynamic_ignores_invalid_publication_timestamps(self):
        for value in (True, 0, -1, "昨天", "0", "9" * 40, 1700000000.0):
            with self.subTest(value=value):
                item = post("101", "WORD", pub_ts=value)
                self.assertIsNone(_parse_dynamic(item, "101", "20")["published_at"])

    async def test_check_login_returns_public_fields_only(self):
        secret = "fixture-only"
        cookie = f"buvid3=guest; SESSDATA={secret}"
        session = Session(Response(200, {"code": 0, "data": {
            "isLogin": True, "mid": 9007199254740993123, "uname": "我的账号",
            "face": "//i2.hdslb.com/bfs/face/sample.jpg?tracking=fixture",
            "email": "fixture@example.com",
        }}))
        details = await BiliClient(session, cookie).check_login()
        self.assertEqual(details, {
            "uid": "9007199254740993123", "name": "我的账号",
            "avatar": "https://i2.hdslb.com/bfs/face/sample.jpg",
        })
        method, url, options = session.calls[0]
        self.assertEqual((method, url), ("GET", "https://api.bilibili.com/x/web-interface/nav"))
        self.assertEqual(options["headers"]["Cookie"], cookie)
        self.assertFalse(options["allow_redirects"])

    async def test_check_login_distinguishes_missing_and_expired_cookies(self):
        session = Session(
            Response(200, {"code": -101, "message": "reflected-test-value", "data": None}),
            Response(200, {"code": 0, "data": {"isLogin": False, "mid": 2}}),
        )
        with self.assertRaisesRegex(FeedError, "缺少 SESSDATA"):
            await BiliClient(session, "buvid3=anonymous").check_login()
        self.assertEqual(session.calls, [])
        for _ in range(2):
            with self.assertRaisesRegex(FeedError, "无效或已过期") as error:
                await BiliClient(session, "SESSDATA=reflected-test-value").check_login()
            self.assertNotIn("reflected-test-value", str(error.exception))

    async def test_card_preserves_long_uid_and_omits_login_cookie(self):
        uid = "9007199254740993123"
        session = Session(Response(200, {"code": 0, "data": {"card": {
            "mid": uid, "name": "长 UID", "face": "https://i2.hdslb.com.invalid/avatar.png",
        }}}))
        details = await BiliClient(session, "SESSDATA=fixture").profile(uid)
        self.assertEqual(details, {"uid": uid, "name": "长 UID", "avatar": ""})
        request = session.calls[0][2]
        self.assertEqual(request["params"], {"mid": uid})
        self.assertNotIn("Cookie", request["headers"])

    async def test_profile_fallback_and_explicit_rate_limit(self):
        session = Session(
            Response(404, None),
            Response(200, {"code": 0, "data": _KEY_RESPONSE}),
            Response(200, {"code": 0, "data": {"mid": 2, "name": "UP 主",
                                               "face": "https://i0.biliimg.com/avatar.jpg"}}),
            Response(429, None),
        )
        client = BiliClient(session, "SESSDATA=fixture")
        details = await client.profile("2")
        self.assertEqual(details, {"uid": "2", "name": "UP 主", "avatar": "https://i0.biliimg.com/avatar.jpg"})
        self.assertTrue(session.calls[2][1].endswith("/x/space/wbi/acc/info"))
        self.assertIn("w_rid", session.calls[2][2]["params"])
        with self.assertRaises(FeedError) as error:
            await client.profile("3")
        self.assertTrue(error.exception.rate_limited)
        self.assertEqual(len(session.calls), 4)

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
