from __future__ import annotations

try:
    from astrbot.api.web import json_response, request
except ImportError:
    from quart import jsonify, request

    def json_response(data, *, status_code=200):
        return jsonify(data), status_code

from .delivery import DEFAULTS, VARIABLES, render, sample, send, validate_template
from .identity import normalize_uid


def _numeric_id(value, maximum: int) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= maximum
            and value.isascii() and value.isdecimal() and value[0] != "0")


def _group_key(value) -> str:
    if not isinstance(value, str):
        raise ValueError("请选择一个 QQ 群。")
    parts = value.strip().split(":")
    if (len(parts) != 3 or not parts[0] or len(parts[0]) > 128 or parts[0] != parts[0].strip()
            or parts[1] != "GroupMessage" or not _numeric_id(parts[2], 20)):
        raise ValueError("群地址格式应为 实例ID:GroupMessage:群号。")
    return ":".join(parts)


class Panel:
    def __init__(self, plugin):
        self.plugin = plugin
        self.store = plugin.store

    def register(self, name: str):
        routes = [
            ("dashboard", "GET", self.dashboard, "通知面板数据"),
            ("subscriptions", "POST", self.subscriptions, "保存或移除订阅"),
            ("account", "POST", self.account, "管理 B 站登录凭据"),
            ("blocked-keywords", "POST", self.save_blocked_keywords, "保存动态屏蔽词"),
            ("groups/refresh", "POST", self.refresh_groups, "刷新 QQ 群列表"),
            ("templates", "POST", self.save_template, "保存通知模板"),
            ("preview", "POST", self.preview, "预览图文通知"),
            ("test", "POST", self.test, "向选定群试发公告"),
        ]
        for path, method, handler, description in routes:
            self.plugin.context.register_web_api(
                f"/{name}/{path}", self._endpoint(handler, method == "POST"), [method], description,
            )

    @staticmethod
    def _endpoint(handler, has_body: bool):
        async def invoke():
            try:
                if has_body:
                    reader = getattr(request, "get_json", None) or request.json
                    try:
                        payload = await reader()
                    except (TypeError, ValueError):
                        payload = None
                    if not isinstance(payload, dict):
                        raise ValueError("请求内容须为 JSON 对象。")
                    result = await handler(payload)
                else:
                    result = await handler()
            except ValueError as exc:
                return json_response({"status": "error", "message": str(exc)}, status_code=400)
            return json_response({"status": "ok", "data": result})

        return invoke

    async def dashboard(self):
        subscriptions = self.store.subscriptions()
        return {
            "subscriptions": subscriptions,
            "groups": self.plugin.groups(subscriptions),
            "account": self.plugin.account_status(),
            "templates": self.store.templates(DEFAULTS),
            "legacy_live_templates": self.store.legacy_live_templates(),
            "defaults": DEFAULTS,
            "variables": VARIABLES,
            "blocked_keywords": self.store.blocked_keywords(),
            "status": {**self.plugin.status, "pending": self.store.pending()},
            "recent": self.store.recent(),
        }

    async def subscriptions(self, payload: dict):
        uid = normalize_uid(payload.get("uid"))
        target = _group_key(payload.get("target"))
        action = payload.get("action")
        if action == "remove":
            self.store.set_subscription(uid, target, None)
        elif action == "save":
            if (target.split(":", 1)[0] not in self.plugin.onebot_instances()
                    and not any(row["target"] == target for row in self.store.subscriptions())):
                raise ValueError("未找到该 aiocqhttp 实例。")
            live, end, dynamic = payload.get("live"), payload.get("end", False), payload.get("dynamic")
            if any(type(value) is not bool for value in (live, end, dynamic)):
                raise ValueError("请选择直播和动态开关。")
            if payload.get("new") is True and self.store.has_subscription(uid, target):
                raise ValueError("这个 UP 主已订阅到该群，请在原订阅中编辑。")
            self.store.set_subscription(uid, target, (live or end, dynamic))
        else:
            raise ValueError("未知的订阅操作。")
        self.plugin.wake["live"].set()
        self.plugin.wake["dynamic"].set()
        if action == "save":
            await self.plugin.ensure_profile(uid)
        return {"subscriptions": self.store.subscriptions()}

    async def account(self, payload: dict):
        action = payload.get("action")
        if action not in ("save", "verify", "clear"):
            raise ValueError("未知的 B 站账号操作。")
        return {"account": await self.plugin.update_account(action, payload.get("cookie"))}

    async def refresh_groups(self, payload: dict):
        return {"groups": await self.plugin.refresh_groups()}

    async def save_blocked_keywords(self, payload: dict):
        raw = payload.get("keywords")
        if not isinstance(raw, list) or len(raw) > 100:
            raise ValueError("最多保存 100 个动态屏蔽词。")
        keywords = {}
        for item in raw:
            if not isinstance(item, str) or len(item) > 80 or "\n" in item or "\r" in item:
                raise ValueError("每行请输入一个不超过 80 个字符的屏蔽词。")
            if term := item.strip():
                keywords.setdefault(term.casefold(), term)
        saved = list(keywords.values())
        self.store.set_blocked_keywords(saved)
        return {"blocked_keywords": saved}

    @staticmethod
    def _template_kind(payload: dict) -> str:
        kind = payload.get("kind")
        if kind not in ("live", "dynamic"):
            raise ValueError("请选择直播或动态模板。")
        return kind

    async def save_template(self, payload: dict):
        kind = self._template_kind(payload)
        template = validate_template(kind, payload.get("template"))
        self.store.set_template(kind, template)
        return {"templates": self.store.templates(DEFAULTS),
                "legacy_live_templates": self.store.legacy_live_templates()}

    async def preview(self, payload: dict):
        kind = self._template_kind(payload)
        template = validate_template(kind, payload.get("template"))
        return render(kind, template, sample(kind))

    async def test(self, payload: dict):
        target = _group_key(payload.get("target"))
        if target not in {row["target"] for row in self.plugin.groups()}:
            raise ValueError("请选择面板里已识别的 aiocqhttp 群。")
        rendered = await self.preview(payload)
        rendered["text"] = "【测试公告】\n" + rendered["text"]
        result = await send(self.plugin.context, self.plugin.session, target, rendered)
        self.store.record_trial(payload["kind"], target, result)
        if result["status"] == "failed":
            raise ValueError("试发未提交，请检查机器人连接和群消息权限。")
        return result
