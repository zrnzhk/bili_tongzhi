import asyncio
import inspect
import json
import time
from collections.abc import Mapping
from pathlib import Path

import aiohttp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.star.filter.command import GreedyStr

from .collector import BiliClient, FeedError
from .delivery import render, send
from .identity import normalize_group_target, normalize_uid
from .panel import Panel
from .store import Store, matches_blocked_keyword

PLUGIN_ID = "astrbot_plugin_bili_tongzhi"
COOKIE_KEY = "bilibili_cookie"
_SUBSCRIBE_USAGE = "/哔哩通知 订阅 <UID 或空间链接> [直播|动态|全部]"
_UNSUBSCRIBE_USAGE = "/哔哩通知 取消订阅 <UID 或空间链接>"
_COMMAND_HELP = "\n".join((
    "哔哩通知台",
    _SUBSCRIBE_USAGE,
    "/哔哩通知 列表",
    _UNSUBSCRIBE_USAGE,
    "默认订阅直播和动态。群主、群管理员或 AstrBot 管理员可添加和取消。",
    "WebUI 管理入口　扩展功能 → 哔哩控制台",
))
_SUBSCRIPTION_MODES = {
    "直播": (True, False),
    "动态": (False, True),
    "全部": (True, True),
}


def _cookie_header(value) -> str:
    if not isinstance(value, str) or len(value) > 8192:
        raise ValueError("请粘贴有效的 B 站 Cookie。")
    header = value.strip()
    if header[:7].lower() == "cookie:":
        header = header[7:].strip()
    if any(not 32 <= ord(character) <= 126 for character in header):
        raise ValueError("Cookie 应是一行请求头，请重新复制。")
    fields = [part.strip() for part in header.split(";") if part.strip()]
    session_values = []
    for field in fields:
        name, separator, content = field.partition("=")
        if not separator or not name.strip():
            raise ValueError("Cookie 格式无效，请复制浏览器里的 Cookie 请求头。")
        if name.strip() == "SESSDATA":
            session_values.append(content.strip().strip('"'))
    if len(session_values) != 1 or not session_values[0]:
        raise ValueError("Cookie 需要包含一个有效的 SESSDATA 字段。")
    return "; ".join(fields)


class BiliTongzhi(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        directory = Path(StarTools.get_data_dir(PLUGIN_ID))
        directory.mkdir(parents=True, exist_ok=True)
        self.store = Store(directory / "notifications.sqlite3")
        self.status = {kind: {"checked_at": 0, "error": ""} for kind in ("live", "dynamic")}
        self.wake = {kind: asyncio.Event() for kind in ("live", "dynamic", "delivery", "profiles")}
        self.group_names: dict[str, str] = {}
        self._group_lock = asyncio.Lock()
        self._account_lock = asyncio.Lock()
        self._account: dict = {}
        self._account_error = ""
        self._profile_checks: set[str] = set()
        self._profile_retry_at = 0.0
        self.session = None
        self.tasks: list[asyncio.Task] = []
        self.panel = Panel(self)
        self.panel.register(PLUGIN_ID)

    async def initialize(self):
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=12), cookie_jar=aiohttp.DummyCookieJar(),
        )
        self.collector = BiliClient(self.session, str(self.config.get(COOKIE_KEY) or ""))
        self.tasks = [
            asyncio.create_task(self._poll("live"), name=f"{PLUGIN_ID}:live"),
            asyncio.create_task(self._poll("dynamic"), name=f"{PLUGIN_ID}:dynamic"),
            asyncio.create_task(self._drain(), name=f"{PLUGIN_ID}:delivery"),
            asyncio.create_task(self._backfill_profiles(), name=f"{PLUGIN_ID}:profiles"),
        ]

    async def terminate(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.session is not None:
            await self.session.close()
        self.store.close()

    @filter.command("哔哩通知", alias={"bili"})
    async def bili_command(self, event: AstrMessageEvent, arguments: GreedyStr):
        """添加、查看或取消当前 QQ 群的 B 站订阅。"""
        try:
            reply = await self._chat_subscription(event, arguments)
        except ValueError as exc:
            reply = str(exc)
        yield event.plain_result(reply)

    async def _chat_subscription(self, event: AstrMessageEvent, arguments: str) -> str:
        parts = arguments.split(maxsplit=1)
        action = parts[0] if parts else "帮助"
        value = parts[1] if len(parts) == 2 else ""
        if action in ("帮助", "help"):
            return _COMMAND_HELP
        if action not in ("订阅", "添加", "列表", "订阅列表", "取消订阅", "取消", "退订"):
            return f"未知的哔哩通知指令。\n{_COMMAND_HELP}"

        group = event.get_group_id()
        if event.get_platform_name() != "aiocqhttp" or not group:
            raise ValueError("请在接入 aiocqhttp 的 QQ 群中使用订阅指令。")
        target = normalize_group_target(f"{event.get_platform_id()}:GroupMessage:{group}")
        if action in ("列表", "订阅列表"):
            if value:
                return "查看本群订阅请发送 /哔哩通知 列表。"
            return self._chat_subscription_list(target)

        if not self._can_manage_group_subscriptions(event):
            raise ValueError("仅本群群主、群管理员或 AstrBot 管理员可以添加和取消订阅。")
        adding = action in ("订阅", "添加")
        usage = _SUBSCRIBE_USAGE if adding else _UNSUBSCRIBE_USAGE
        mode = "全部"
        if adding:
            candidate, separator, suffix = value.rpartition(" ")
            if separator and suffix in _SUBSCRIPTION_MODES:
                value, mode = candidate, suffix
        try:
            uid = normalize_uid(value)
        except ValueError as exc:
            raise ValueError(f"{exc}\n用法　{usage}") from None

        if not adding:
            if not self.store.has_subscription(uid, target):
                return f"本群还未订阅 UID {uid}。"
            await self.update_subscription(uid, target, None)
            return f"已取消本群订阅 UID {uid}。"

        await self.update_subscription(uid, target, _SUBSCRIPTION_MODES[mode], new=True)
        row = next((row for row in self.store.subscriptions(target) if row["uid"] == uid), None)
        if row is None:
            return f"UID {uid} 的本群订阅已被移除。"
        name = f'{row["name"]}（UID {uid}）' if row["name"] else f"UID {uid}"
        scope = "直播和动态" if mode == "全部" else mode
        return f"已在本群订阅 {name}，接收{scope}通知。"

    @staticmethod
    def _can_manage_group_subscriptions(event: AstrMessageEvent) -> bool:
        if event.is_admin():
            return True
        raw = event.message_obj.raw_message
        sender = raw.get("sender") if isinstance(raw, Mapping) else None
        return isinstance(sender, Mapping) and sender.get("role") in ("owner", "admin")

    def _chat_subscription_list(self, target: str) -> str:
        rows = self.store.subscriptions(target)
        if not rows:
            return f"本群暂无订阅。\n添加方法　{_SUBSCRIBE_USAGE}"
        lines = [f"本群订阅（{len(rows)} 条）"]
        for row in rows[:20]:
            name = f'{row["name"]}（UID {row["uid"]}）' if row["name"] else f'UID {row["uid"]}'
            scope = "、".join(kind for kind, key in (("直播", "live"), ("动态", "dynamic")) if row[key])
            lines.append(f'{name} · {scope or "通知已关闭"}')
        if len(rows) > 20:
            lines.append("显示前 20 条，完整列表请在哔哩控制台查看。")
        return "\n".join(lines)

    async def update_subscription(self, uid: str, target: str, settings: tuple[bool, bool] | None,
                                  *, new: bool = False):
        if new and self.store.has_subscription(uid, target):
            raise ValueError("这个 UP 主已订阅到该群，请在原订阅中编辑。")
        self.store.set_subscription(uid, target, settings)
        self.wake["live"].set()
        self.wake["dynamic"].set()
        if settings is not None:
            await self.ensure_profile(uid)

    def account_status(self) -> dict:
        configured = bool(self.config.get(COOKIE_KEY))
        current = self._account if configured else {}
        return {
            "configured": configured,
            "verified": bool(current.get("uid")),
            "uid": current.get("uid", ""),
            "name": current.get("name", ""),
            "avatar": current.get("avatar", ""),
            "error": self._account_error if configured else "",
        }

    async def _save_cookie(self, cookie: str):
        save = getattr(self.config, "save_config_async", None) or getattr(self.config, "save_config", None)
        if not callable(save):
            raise ValueError("AstrBot 配置还不能保存，请重载插件后重试。")
        previous = self.config.get(COOKIE_KEY)
        try:
            self.config[COOKIE_KEY] = cookie
            pending = save()
            if inspect.isawaitable(pending):
                await pending
        except Exception:
            if previous is None:
                self.config.pop(COOKIE_KEY, None)
            else:
                self.config[COOKIE_KEY] = previous
            raise ValueError("Cookie 保存失败，请检查 AstrBot 配置目录是否可写。") from None

    async def update_account(self, action: str, value=None) -> dict:
        async with self._account_lock:
            if action == "clear":
                if self.config.get(COOKIE_KEY):
                    await self._save_cookie("")
                if self.session is not None:
                    self.collector = BiliClient(self.session)
                self._account, self._account_error = {}, ""
            else:
                cookie = _cookie_header(value if action == "save" else self.config.get(COOKIE_KEY))
                if self.session is None or self.session.closed:
                    raise ValueError("插件网络尚未就绪，请稍后重试。")
                candidate = BiliClient(self.session, cookie)
                try:
                    profile = await asyncio.wait_for(candidate.check_login(), timeout=9)
                except FeedError as exc:
                    error = str(exc)
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    error = "暂时无法连接 B 站验证 Cookie。"
                else:
                    if action == "save":
                        await self._save_cookie(cookie)
                    self.collector = candidate
                    self._account, self._account_error = profile, ""
                    self.wake["dynamic"].set()
                    self.wake["profiles"].set()
                    return self.account_status()
                if action == "save":
                    raise ValueError(error)
                self._account, self._account_error = {}, error
            return self.account_status()

    async def ensure_profile(self, uid: str) -> bool:
        """Look up uncached identity without making subscriptions depend on the profile API."""
        if self.session is None or uid in self._profile_checks or self.store.profile_complete(uid):
            return True
        if time.monotonic() < self._profile_retry_at:
            return False
        self._profile_checks.add(uid)
        try:
            profile = await asyncio.wait_for(self.collector.profile(uid), timeout=5)
            self.store.remember_profile(uid, profile)
        except FeedError as exc:
            if exc.rate_limited:
                self._profile_retry_at = time.monotonic() + 120
                return False
        except asyncio.TimeoutError:
            pass
        except Exception as exc:
            logger.warning(f"UP 主资料暂无法保存（{type(exc).__name__}）")
        finally:
            self._profile_checks.discard(uid)
        return True

    async def _backfill_profiles(self):
        if self.config.get(COOKIE_KEY):
            try:
                await self.update_account("verify")
            except ValueError as exc:
                self._account_error = str(exc)
        while True:
            self.wake["profiles"].clear()
            for uid in self.store.incomplete_profiles():
                if not await self.ensure_profile(uid):
                    break
                await asyncio.sleep(1)
            await self._wait("profiles", 600)

    def _platforms(self) -> list:
        manager = getattr(self.context, "platform_manager", None)
        instances = getattr(manager, "platform_insts", None)
        if instances is None:
            return list(self.context.get_platform_insts()) if hasattr(self.context, "get_platform_insts") else []
        return list(instances)

    def onebot_instances(self) -> dict:
        result = {}
        for instance in self._platforms():
            metadata = instance.meta()
            if metadata.name == "aiocqhttp" and metadata.id:
                result[str(metadata.id)] = instance
        return result

    def groups(self, subscriptions: list[dict] | None = None) -> list[dict]:
        known = dict(self.group_names)
        instances = self.onebot_instances()
        if subscriptions is None:
            subscriptions = self.store.subscriptions()
        for sub in subscriptions:
            target = sub["target"]
            known.setdefault(target, f"QQ群 {target.rsplit(':', 1)[-1]}")
        return [
            {"target": target, "label": f"{label} · {target.split(':', 1)[0]}"}
            for target, label in sorted(known.items(), key=lambda item: (item[1], item[0]))
            if target.split(":", 1)[0] in instances
        ]

    async def _load_groups(self, platform_id: str, instance) -> dict:
        getter = getattr(instance, "get_client", None)
        client = getter() if callable(getter) else getattr(instance, "bot", None)
        if not client:
            raise RuntimeError("OneBot 实例尚未连接")
        rows = await asyncio.wait_for(client.call_action("get_group_list"), timeout=8)
        if not isinstance(rows, list):
            raise RuntimeError("OneBot 返回的群列表格式异常")
        result = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            group_id = str(row.get("group_id", ""))
            if group_id.isascii() and group_id.isdecimal() and len(group_id) <= 20 and int(group_id) > 0:
                result[f"{platform_id}:GroupMessage:{group_id}"] = str(row.get("group_name") or f"QQ群 {group_id}")[:128]
        return result

    async def refresh_groups(self) -> list[dict]:
        async with self._group_lock:
            instances = self.onebot_instances()
            if not instances:
                raise ValueError("请先在 AstrBot 中连接 aiocqhttp 机器人。")
            results = await asyncio.gather(
                *(self._load_groups(platform_id, instance) for platform_id, instance in instances.items()),
                return_exceptions=True,
            )
            if not any(isinstance(result, dict) for result in results):
                raise ValueError("无法取得 QQ 群列表，请检查 OneBot 连接。")
            for platform_id, result in zip(instances, results):
                if not isinstance(result, dict):
                    logger.warning(f"获取 {platform_id} 群列表失败：{type(result).__name__}")
                    continue
                self.group_names = {
                    target: label for target, label in self.group_names.items()
                    if not target.startswith(f"{platform_id}:")
                }
                self.group_names.update(result)
        return self.groups()

    async def _wait(self, kind: str, seconds: float):
        try:
            await asyncio.wait_for(self.wake[kind].wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def _observe(self, kind: str, uids: list[str]) -> str:
        if kind == "live":
            result = await self.collector.live_states(uids)
            for uid, event in result.items():
                self.store.remember_profile(uid, event)
            if self.store.observe_live(result):
                self.wake["delivery"].set()
            missing = len(set(uids) - result.keys())
            return f"{missing} 个 UID 未返回直播状态" if missing else ""

        issues = []
        for index, uid in enumerate(uids):
            if index:
                await asyncio.sleep(1)
            try:
                items = await self.collector.dynamics(uid)
            except FeedError as exc:
                issues.append(f"UID {uid}：{exc}")
                if getattr(exc, "rate_limited", False):
                    raise
                continue
            if items:
                self.store.remember_profile(uid, items[0])
            if self.store.observe_dynamics(uid, items):
                self.wake["delivery"].set()
        return issues[0] if issues else ""

    async def _poll(self, kind: str):
        default = 60 if kind == "live" else 120
        setting = self.config.get(f"{kind}_interval", default)
        interval = max(30, min(900, setting)) if type(setting) is int else default
        delay = interval
        while True:
            self.wake[kind].clear()
            uids = self.store.watched_uids(kind)
            if uids:
                try:
                    error = await self._observe(kind, uids)
                    delay = interval if not error else min(900, delay * 2)
                except FeedError as exc:
                    error, delay = str(exc), min(900, delay * 2)
                except Exception as exc:
                    error, delay = f"检查失败：{type(exc).__name__}", min(900, delay * 2)
                    logger.exception(f"B站 {kind} 检查失败")
                self.status[kind] = {"checked_at": time.time(), "error": error}
            await self._wait(kind, delay)

    async def _deliver(self, notice: dict):
        if not self.store.is_pending(notice["id"]):
            return
        kind, target = notice["kind"], notice["target"]
        result = {"status": "failed", "images": 0}
        try:
            event = json.loads(notice["payload"])
            if kind == "dynamic" and matches_blocked_keyword(event, self.store.blocked_keywords()):
                result = {"status": "blocked", "images": 0}
            elif target.split(":", 1)[0] in self.onebot_instances():
                template = self.store.delivery_template(kind)
                result = await send(self.context, self.session, target, render(kind, template, event))
        except Exception:
            logger.exception(f"发送 {kind} 公告失败")
        self.store.finish(notice, result, time.time())

    async def _drain(self):
        while True:
            self.wake["delivery"].clear()
            try:
                waiting = self.store.ready(time.time())
                if waiting:
                    results = await asyncio.gather(
                        *(self._deliver(notice) for notice in waiting), return_exceptions=True,
                    )
                    for result in results:
                        if isinstance(result, Exception):
                            raise result
                    continue
            except Exception:
                logger.exception("无法处理通知投递队列")
                await asyncio.sleep(5)
                continue
            await self._wait("delivery", 5)
