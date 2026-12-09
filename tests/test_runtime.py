import importlib
import logging
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_tongzhi.store import Store


TARGET = "first:GroupMessage:123"
OTHER = "second:GroupMessage:123"


class StoreTests(unittest.TestCase):
    def test_live_state_and_delivery_progress_survive_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "notice.sqlite3"
            store = Store(path)
            store.set_subscription("42", TARGET, (True, True, True))
            store.set_subscription("42", OTHER, (True, False, True))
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

    def test_dynamic_numeric_cursors_and_resubscribe(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        settings = (False, False, True)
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
            "astrbot.api.message_components",
        )}
        modules["astrbot.api"].AstrBotConfig = dict
        modules["astrbot.api"].logger = logging.getLogger(__name__)
        modules["astrbot.api.star"].Star = Star
        modules["astrbot.api.star"].Context = object
        modules["astrbot.api.star"].StarTools = SimpleNamespace(get_data_dir=lambda _: directory.name)
        modules["astrbot.api.web"].request = self.request
        modules["astrbot.api.web"].json_response = lambda value, status_code=200: (value, status_code)
        modules["astrbot.api.event"].MessageChain = object
        modules["astrbot.api.message_components"].Image = object
        modules["astrbot.api.message_components"].Plain = object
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

    async def test_routes_save_preview_and_trial_use_selected_group(self):
        groups, code = await self.call("groups/refresh", {})
        self.assertEqual((code, groups["data"]["groups"][0]["target"]), (200, TARGET))
        row = {"action": "save", "uid": "42", "target": TARGET, "live": True, "end": False, "dynamic": True}
        reply, code = await self.call("subscriptions", row)
        self.assertEqual((code, reply["data"]["subscriptions"][0]["uid"]), (200, "42"))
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

    async def test_plugin_background_state_can_start_and_stop(self):
        await self.plugin.initialize()
        self.assertEqual(len(self.plugin.tasks), 3)
        self.assertTrue(all(not task.done() for task in self.plugin.tasks))


if __name__ == "__main__":
    unittest.main()
