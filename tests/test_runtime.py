import importlib
import json
import logging
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_tongzhi.delivery import DEFAULTS, DYNAMIC_TIME_LINE
from astrbot_plugin_bili_tongzhi.store import Store


TARGET = "first:GroupMessage:123"
OTHER = "second:GroupMessage:123"


class StoreTests(unittest.TestCase):
    def test_creator_table_is_added_to_existing_subscriptions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "notice.sqlite3"
            legacy = sqlite3.connect(path)
            try:
                legacy.executescript("""
                    CREATE TABLE subscription (
                        uid TEXT NOT NULL, target TEXT NOT NULL,
                        live INTEGER NOT NULL, end INTEGER NOT NULL, dynamic INTEGER NOT NULL,
                        PRIMARY KEY (uid, target)
                    );
                    INSERT INTO subscription VALUES ('42', 'first:GroupMessage:123', 1, 0, 1);
                """)
            finally:
                legacy.close()
            updated = Store(path)
            try:
                self.assertEqual(updated.incomplete_profiles(), ["42"])
                updated.remember_profile("42", {"name": "新昵称", "avatar": "https://i0.hdslb.com/bfs/face/demo.jpg"})
                updated.remember_profile("42", {"name": "42", "avatar": ""})
                result = updated.subscriptions()[0]
                self.assertEqual((result["name"], result["target"], result["dynamic"]), ("新昵称", TARGET, True))
                self.assertEqual(updated.incomplete_profiles(), [])
            finally:
                updated.close()

    def test_live_state_and_delivery_progress_survive_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "notice.sqlite3"
            store = Store(path)
            store.set_subscription("42", TARGET, (True, True))
            store.set_subscription("42", OTHER, (True, True))
            self.assertFalse(store.observe_live({"42": {"active": False}}))
            self.assertFalse(store.observe_live({}))
            self.assertTrue(store.observe_live({"42": {"active": True}}))
            one, two = store.ready(10)
            store.finish(one, {"status": "sent", "images": 1}, 10)
            store.finish(two, {"status": "failed", "images": 0}, 10)
            store.close()

            restored = Store(path)
            try:
                self.assertFalse(restored.observe_live({"42": {"active": True}}))
                self.assertEqual(restored.pending(), 1)
                self.assertEqual(restored.ready(11), [])
                self.assertEqual([row["target"] for row in restored.ready(26)], [OTHER])
                self.assertTrue(restored.observe_live({"42": {"active": False}}))
                self.assertEqual([(row["kind"], row["target"]) for row in restored.ready(27)],
                                 [("live", OTHER), ("end", TARGET)])
            finally:
                restored.close()

    def test_v11_subscription_and_templates_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "notice.sqlite3"
            legacy = sqlite3.connect(path)
            with legacy:
                legacy.executescript("""
                    CREATE TABLE subscription (
                        uid TEXT NOT NULL, target TEXT NOT NULL,
                        live INTEGER NOT NULL, end INTEGER NOT NULL, dynamic INTEGER NOT NULL,
                        PRIMARY KEY (uid, target)
                    );
                    INSERT INTO subscription VALUES ('42', 'first:GroupMessage:123', 0, 1, 0);
                    CREATE TABLE template (kind TEXT PRIMARY KEY, settings TEXT NOT NULL);
                """)
                original = {
                    "live": {"text": "开播定制 {name}", "images": True, "position": "before"},
                    "end": {"text": "下播定制 {name}", "images": False, "position": "after"},
                    "dynamic": {"text": "动态定制 {text}", "images": False, "position": "after"},
                }
                legacy.executemany("INSERT INTO template VALUES (?, ?)",
                                   ((kind, json.dumps(settings)) for kind, settings in original.items()))
            legacy.close()

            store = Store(path)
            try:
                self.assertTrue(store.subscriptions()[0]["live"])
                self.assertFalse(store.observe_live({"42": {"active": False}}))
                self.assertTrue(store.observe_live({"42": {"active": True}}))
                first = store.ready(0)[0]
                self.assertEqual(first["kind"], "live")
                store.finish(first, {"status": "sent", "images": 0}, 0)
                self.assertTrue(store.observe_live({"42": {"active": False}}))
                self.assertEqual(store.ready(0)[0]["kind"], "end")
                self.assertTrue(store.legacy_live_templates())
                self.assertEqual(store.delivery_template("live"), original["live"])
                self.assertEqual(store.delivery_template("end"), original["end"])
                migrated = f"{DYNAMIC_TIME_LINE}\n{original['dynamic']['text']}"
                self.assertEqual(store.templates(DEFAULTS)["dynamic"]["text"], migrated)
                store.set_subscription("42", TARGET, (False, False))
                self.assertEqual(store.pending(), 0)
                store.set_template("live", DEFAULTS["live"])
                self.assertFalse(store.legacy_live_templates())
                self.assertEqual(store.delivery_template("live"), store.delivery_template("end"))
            finally:
                store.close()

            reopened = Store(path)
            try:
                self.assertEqual(reopened.delivery_template("dynamic")["text"], migrated)
            finally:
                reopened.close()

    def test_dynamic_numeric_cursors_and_resubscribe(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        settings = (False, True)
        store.set_subscription("42", TARGET, settings)
        self.assertFalse(store.observe_dynamics("42", [{"id": "99"}]))
        self.assertTrue(store.observe_dynamics("42", [{"id": "100"}, {"id": "100"}, {"id": "98"}]))
        self.assertFalse(store.observe_dynamics("42", [{"id": "100"}]))
        self.assertEqual(store.pending(), 1)
        store.set_subscription("42", TARGET, None)
        self.assertEqual(store.pending(), 0)
        store.set_subscription("42", TARGET, settings)
        self.assertFalse(store.observe_dynamics("42", [{"id": "105"}]))
        self.assertTrue(store.observe_dynamics("42", [{"id": "106"}]))


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        class Star:
            def __init__(self, context):
                self.context = context

        self.request = SimpleNamespace(json=AsyncMock())
        modules = {name: ModuleType(name) for name in (
            "astrbot", "astrbot.api", "astrbot.api.star", "astrbot.api.web", "astrbot.api.event",
            "astrbot.api.message_components", "astrbot.core.star.filter.command",
        )}
        modules["astrbot.api"].AstrBotConfig = dict
        modules["astrbot.api"].logger = logging.getLogger(__name__)
        modules["astrbot.api.star"].Star = Star
        modules["astrbot.api.star"].Context = object
        modules["astrbot.api.star"].StarTools = SimpleNamespace(get_data_dir=lambda _: directory.name)
        modules["astrbot.api.web"].request = self.request
        modules["astrbot.api.web"].json_response = lambda value, status_code=200: (value, status_code)
        modules["astrbot.api.event"].MessageChain = object
        self.commands = {}

        def command(name, alias=None):
            def register(handler):
                self.commands[name] = handler
                self.commands.update(dict.fromkeys(alias or (), handler))
                return handler
            return register

        class GreedyStr(str):
            pass

        modules["astrbot.api.event"].AstrMessageEvent = object
        modules["astrbot.api.event"].filter = SimpleNamespace(command=command)
        modules["astrbot.api.message_components"].Image = object
        modules["astrbot.api.message_components"].Plain = object
        modules["astrbot.core.star.filter.command"].GreedyStr = GreedyStr
        patches = patch.dict(sys.modules, modules)
        patches.start()
        self.addCleanup(patches.stop)
        self.main = importlib.import_module("astrbot_plugin_bili_tongzhi.main")
        self.panel = importlib.import_module("astrbot_plugin_bili_tongzhi.panel")

        first = SimpleNamespace(meta=lambda: SimpleNamespace(name="aiocqhttp", id="first"),
                                bot=SimpleNamespace(call_action=AsyncMock(return_value=[
                                    {"group_id": 123, "group_name": "测试群"},
                                ])))
        outsider = SimpleNamespace(meta=lambda: SimpleNamespace(name="qq_official", id="other"))
        self.routes = {}
        context = SimpleNamespace(
            register_web_api=lambda path, handler, methods, _: self.routes.update({path: handler}),
            platform_manager=SimpleNamespace(platform_insts=[first, outsider]),
        )
        self.plugin = self.main.BiliTongzhi(context, {})

    async def asyncTearDown(self):
        await self.plugin.terminate()

    async def call(self, name, payload=None):
        self.request.json.return_value = payload
        return await self.routes[f"/{self.main.PLUGIN_ID}/{name}"]()

    async def chat(self, arguments, *, command="哔哩通知", role="owner", admin=False,
                   group_id="123", platform_id="first", platform="aiocqhttp"):
        event = SimpleNamespace(
            get_platform_name=lambda: platform,
            get_platform_id=lambda: platform_id,
            get_group_id=lambda: group_id,
            is_admin=lambda: admin,
            plain_result=lambda text: text,
            message_obj=SimpleNamespace(raw_message={"sender": {"role": role}}),
        )
        replies = [value async for value in self.commands[command](self.plugin, event, arguments)]
        self.assertEqual(len(replies), 1)
        return replies[0]

    async def test_routes_save_preview_and_trial_use_selected_group(self):
        groups, code = await self.call("groups/refresh", {})
        self.assertEqual((code, groups["data"]["groups"][0]["target"]), (200, TARGET))
        row = {"action": "save", "uid": "42", "target": TARGET, "live": False, "end": True, "dynamic": True}
        reply, code = await self.call("subscriptions", row)
        self.assertEqual((code, reply["data"]["subscriptions"][0]["uid"]), (200, "42"))
        self.assertTrue(reply["data"]["subscriptions"][0]["live"])
        _, rejected = await self.call("subscriptions", {**row, "target": "other:GroupMessage:123"})
        self.assertEqual(rejected, 400)
        draft = {"text": "{name} {url}", "images": True, "position": "before"}
        values = {"kind": "dynamic", "template": draft, "target": TARGET}
        _, code = await self.call("templates", values)
        self.assertEqual(code, 200)
        preview, _ = await self.call("preview", values)
        transport = AsyncMock(return_value={"status": "sent", "images": 2})
        with patch.object(self.panel, "send", transport):
            _, code = await self.call("test", {**values, "target": "first:GroupMessage:999"})
            self.assertEqual(code, 400)
            transport.assert_not_awaited()
            _, code = await self.call("test", values)
            self.assertEqual(code, 200)
        self.assertEqual(transport.await_args.args[2], TARGET)
        self.assertEqual(transport.await_args.args[3]["text"], "【测试公告】\n" + preview["data"]["text"])
        state, _ = await self.call("dashboard")
        self.assertEqual(state["data"]["recent"][0]["status"], "test_sent")
        self.assertEqual(state["data"]["templates"]["dynamic"], draft)

    async def test_default_bili_command_points_to_console(self):
        self.assertIs(self.commands["哔哩通知"], self.commands["bili"])
        help_text = await self.chat("", command="bili", role="member")
        self.assertEqual(help_text, await self.chat("帮助", role="member"))
        self.assertIn("扩展功能 → 哔哩控制台", help_text)
        for action in ("订阅", "列表", "取消订阅"):
            self.assertIn(f"/哔哩通知 {action}", help_text)

    async def test_chat_adds_long_uid_with_both_modes_and_updates_dashboard(self):
        uid = "9007199254740993123"
        self.plugin.session = SimpleNamespace(closed=False, close=AsyncMock())
        profile = AsyncMock(return_value={"uid": uid, "name": "群订阅测试 UP 主", "avatar": ""})
        self.plugin.collector = SimpleNamespace(profile=profile)

        reply = await self.chat(f"订阅 UID： {uid}", command="bili")
        self.assertIn("已在本群订阅", reply)
        self.assertIn(uid, reply)
        self.assertIn("群订阅测试 UP 主", reply)
        profile.assert_awaited_once_with(uid)
        self.assertTrue(self.plugin.wake["live"].is_set())
        self.assertTrue(self.plugin.wake["dynamic"].is_set())

        reply = await self.chat(f"添加 https://space.bilibili.com/{uid} 动态")
        self.assertIn("这个 UP 主已订阅到该群", reply)
        dashboard, code = await self.call("dashboard")
        self.assertEqual(code, 200)
        self.assertEqual(dashboard["data"]["subscriptions"], [{
            "uid": uid, "target": TARGET, "live": True, "dynamic": True,
            "name": "群订阅测试 UP 主", "avatar": "",
        }])

    async def test_chat_lists_and_removes_only_subscriptions_for_current_group_and_adapter(self):
        self.plugin.store.set_subscription("42", OTHER, (True, True))
        self.plugin.store.set_subscription("424242", OTHER, (True, False))
        self.plugin.store.set_subscription("434343", "first:GroupMessage:888", (True, False))
        reply = await self.chat("添加 https://space.bilibili.com/42/dynamic 动态", role="admin")
        self.assertIn("已在本群订阅", reply)
        row = next(row for row in self.plugin.store.subscriptions() if row["target"] == TARGET)
        self.assertEqual((row["live"], row["dynamic"]), (False, True))

        listing = await self.chat("订阅列表", role="member")
        self.assertIn("42", listing)
        self.assertNotIn("424242", listing)
        self.assertNotIn("434343", listing)

        for stream in ("live", "dynamic"):
            self.plugin.wake[stream].clear()
        self.assertIn("已取消本群订阅", await self.chat("取消订阅 42", role="admin"))
        self.assertFalse(self.plugin.store.has_subscription("42", TARGET))
        self.assertTrue(self.plugin.store.has_subscription("42", OTHER))
        self.assertTrue(self.plugin.wake["live"].is_set())
        self.assertTrue(self.plugin.wake["dynamic"].is_set())

    async def test_chat_mutations_require_group_or_astrbot_admin(self):
        self.plugin.store.set_subscription("42", TARGET, (True, True))
        self.assertIn("管理员", await self.chat("订阅 43", role="member"))
        self.assertIn("管理员", await self.chat("取消订阅 42", role="member"))
        self.assertIn("群", await self.chat("订阅 43", admin=True, group_id=""))
        self.assertIn("群", await self.chat("订阅 43", platform="qq_official", platform_id="other"))
        self.assertFalse(self.plugin.store.has_subscription("43", TARGET))
        self.assertTrue(self.plugin.store.has_subscription("42", TARGET))
        self.assertIn("已取消本群订阅", await self.chat("取消 42", role="member", admin=True))
        self.assertFalse(self.plugin.store.has_subscription("42", TARGET))

    async def test_chat_replies_with_usage_for_missing_or_invalid_uid(self):
        for arguments in ("订阅", "订阅 0", "订阅 https://example.com/42", "取消订阅"):
            with self.subTest(arguments=arguments):
                self.assertIn("UID", await self.chat(arguments))
        self.assertEqual(self.plugin.store.subscriptions(), [])
        self.assertFalse(self.plugin.wake["live"].is_set())
        self.assertFalse(self.plugin.wake["dynamic"].is_set())

    async def test_dynamic_keyword_rules_skip_new_and_previously_queued_posts(self):
        self.plugin.store.set_subscription("42", TARGET, (False, True))
        self.assertFalse(self.plugin.store.observe_dynamics("42", [{"id": "100"}]))
        self.assertTrue(self.plugin.store.observe_dynamics("42", [{"id": "101", "title": "SPONSOR 赞助"}]))
        reply, code = await self.call("blocked-keywords", {"keywords": ["  Sponsor  ", "sponsor", "", "优惠券"]})
        self.assertEqual((code, reply["data"]["blocked_keywords"]), (200, ["Sponsor", "优惠券"]))
        _, code = await self.call("blocked-keywords", {"keywords": ["a\nb"]})
        self.assertEqual(code, 400)

        items = [
            {"id": "102", "text": "原动态｜UP 主：领取优惠券"},
            {"id": "103", "text": "普通更新", "published_at": 1700000000},
            {"id": "104", "title": "SponSor"},
        ]
        self.plugin.collector = SimpleNamespace(dynamics=AsyncMock(return_value=items))
        self.assertEqual(await self.plugin._observe("dynamic", ["42"]), "")
        send_notice = AsyncMock(return_value={"status": "sent", "images": 0})
        with patch.object(self.main, "send", send_notice):
            await self.plugin._deliver(self.plugin.store.ready(10)[0])
            send_notice.assert_not_awaited()
            self.assertEqual(self.plugin.store.recent()[0]["status"], "blocked")
            await self.plugin._deliver(self.plugin.store.ready(10)[0])
            send_notice.assert_awaited_once()
            text = send_notice.await_args.args[3]["text"]
            self.assertTrue(text.startswith("发布时间：2023-11-15 06:13:20\n"))
            self.assertIn("普通更新", text)

        path = self.plugin.store.db.execute("PRAGMA database_list").fetchone()[2]
        restored = Store(path)
        try:
            self.assertEqual(restored.blocked_keywords(), ["Sponsor", "优惠券"])
        finally:
            restored.close()
        reply, code = await self.call("blocked-keywords", {"keywords": []})
        self.assertEqual((code, reply["data"]["blocked_keywords"]), (200, []))
        self.assertFalse(self.plugin.store.observe_dynamics("42", items))
        self.assertEqual(self.plugin.store.pending(), 0)

    async def test_plugin_background_state_can_start_and_stop(self):
        await self.plugin.initialize()
        self.assertEqual(len(self.plugin.tasks), 4)
        self.assertTrue(all(not task.done() for task in self.plugin.tasks))

    async def test_long_uid_and_profile_roundtrip_on_existing_database(self):
        uid = "922345692411223344556677"
        self.plugin.session = SimpleNamespace(closed=False, close=AsyncMock())
        self.plugin.collector = SimpleNamespace(profile=AsyncMock(return_value={
            "uid": uid, "name": "测试 UP 主", "avatar": "https://i0.hdslb.com/bfs/face/example.jpg",
        }))
        row = {"action": "save", "new": True, "uid": f"https://space.bilibili.com/{uid}/dynamic?from=web",
               "target": TARGET, "live": True, "dynamic": True}
        reply, code = await self.call("subscriptions", row)
        self.assertEqual(code, 200)
        subscription = reply["data"]["subscriptions"][0]
        self.assertEqual(subscription["uid"], uid)
        self.assertEqual(subscription["name"], "测试 UP 主")
        self.assertTrue(subscription["avatar"].endswith("example.jpg"))
        self.plugin.collector.profile.assert_awaited_once_with(uid)
        _, duplicate = await self.call("subscriptions", {**row, "uid": f"UID：{uid}"})
        self.assertEqual(duplicate, 400)

        path = self.plugin.store.db.execute("PRAGMA database_list").fetchone()[2]
        reopened = Store(path)
        try:
            self.assertEqual(reopened.subscriptions(), [subscription])
        finally:
            reopened.close()

    async def test_subscription_is_saved_when_profile_lookup_fails(self):
        self.plugin.session = SimpleNamespace(closed=False, close=AsyncMock())
        profile = AsyncMock(side_effect=self.main.FeedError("暂不可用"))
        self.plugin.collector = SimpleNamespace(profile=profile)
        row = {"action": "save", "uid": "42", "target": TARGET, "live": True, "dynamic": False}
        reply, code = await self.call("subscriptions", row)
        self.assertEqual(code, 200)
        self.assertEqual(reply["data"]["subscriptions"][0]["uid"], "42")
        self.assertEqual(reply["data"]["subscriptions"][0]["avatar"], "")

    async def test_account_save_verify_failure_and_clear_never_echo_credential(self):
        class Config(dict):
            save_config_async = AsyncMock()

        self.plugin.config = Config()
        self.plugin.session = SimpleNamespace(closed=False, close=AsyncMock())
        authenticated = SimpleNamespace(check_login=AsyncMock(return_value={
            "uid": "42", "name": "测试账号", "avatar": "https://i0.hdslb.com/bfs/face/demo.jpg",
        }))
        rejected = SimpleNamespace(check_login=AsyncMock(side_effect=self.main.FeedError("登录凭据已失效")))
        blank = SimpleNamespace()
        cookie = "SESSDATA=test_fixture; bili_jct=also_fixture"
        with patch.object(self.main, "BiliClient", side_effect=[authenticated, rejected, rejected, blank]) as factory:
            result, code = await self.call("account", {"action": "save", "cookie": " Cookie: " + cookie})
            self.assertEqual(code, 200)
            self.assertEqual(self.plugin.config["bilibili_cookie"], cookie)
            self.assertIs(self.plugin.collector, authenticated)
            self.assertEqual(result["data"]["account"]["uid"], "42")
            dashboard, _ = await self.call("dashboard")
            self.assertNotIn("test_fixture", json.dumps((result, dashboard)))
            self.plugin.config.save_config_async.assert_awaited_once()
            self.assertEqual(factory.call_args.args[1], cookie)

            result, code = await self.call("account", {"action": "save", "cookie": "SESSDATA=wrong"})
            self.assertEqual(code, 400)
            self.assertNotIn("wrong", json.dumps(result))
            self.assertIs(self.plugin.collector, authenticated)
            self.assertEqual(self.plugin.config["bilibili_cookie"], cookie)

            result, code = await self.call("account", {"action": "verify"})
            self.assertEqual(code, 200)
            self.assertFalse(result["data"]["account"]["verified"])
            self.assertTrue(result["data"]["account"]["configured"])

            result, code = await self.call("account", {"action": "clear"})
            self.assertEqual(code, 200)
            self.assertFalse(result["data"]["account"]["configured"])
            self.assertIs(self.plugin.collector, blank)
            self.assertEqual(self.plugin.config["bilibili_cookie"], "")
            self.assertEqual(self.plugin.config.save_config_async.await_count, 2)

    async def test_failed_cookie_persistence_keeps_running_collector(self):
        class Config(dict):
            def save_config(self):
                raise OSError("fixture write failure")

        self.plugin.session = SimpleNamespace(closed=False, close=AsyncMock())
        old = SimpleNamespace()
        self.plugin.collector = old
        self.plugin.config = Config(bilibili_cookie="SESSDATA=previous_fixture")
        candidate = SimpleNamespace(check_login=AsyncMock(return_value={"uid": "42", "name": "示例"}))
        with patch.object(self.main, "BiliClient", return_value=candidate):
            result, code = await self.call("account", {"action": "save", "cookie": "SESSDATA=next_fixture"})
        self.assertEqual(code, 400)
        self.assertNotIn("next_fixture", json.dumps(result))
        self.assertEqual(self.plugin.config["bilibili_cookie"], "SESSDATA=previous_fixture")
        self.assertIs(self.plugin.collector, old)


if __name__ == "__main__":
    unittest.main()
