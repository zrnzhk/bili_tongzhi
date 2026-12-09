from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import aiohttp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.star import Context, Star, StarTools

from .collector import BiliClient, FeedError
from .delivery import DEFAULTS, render, send
from .panel import Panel
from .store import Store

PLUGIN_ID = "astrbot_plugin_bili_tongzhi"


class BiliTongzhi(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        directory = Path(StarTools.get_data_dir(PLUGIN_ID))
        directory.mkdir(parents=True, exist_ok=True)
        self.store = Store(directory / "notifications.sqlite3")
        self.status = {kind: {"checked_at": 0, "error": ""} for kind in ("live", "dynamic")}
        self.wake = {kind: asyncio.Event() for kind in ("live", "dynamic", "delivery")}
        self.group_names: dict[str, str] = {}
        self._group_lock = asyncio.Lock()
        self.session = None
        self.tasks: list[asyncio.Task] = []
        self.panel = Panel(self)
        self.panel.register(PLUGIN_ID)

    async def initialize(self):
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=12), cookie_jar=aiohttp.DummyCookieJar(),
        )
        self.collector = BiliClient(self.session, str(self.config.get("bilibili_cookie") or ""))
        self.tasks = [
            asyncio.create_task(self._poll("live"), name=f"{PLUGIN_ID}:live"),
            asyncio.create_task(self._poll("dynamic"), name=f"{PLUGIN_ID}:dynamic"),
            asyncio.create_task(self._drain(), name=f"{PLUGIN_ID}:delivery"),
        ]

    async def terminate(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.session is not None:
            await self.session.close()
        self.store.close()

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
        if target.split(":", 1)[0] in self.onebot_instances():
            try:
                template = self.store.templates(DEFAULTS)[kind]
                rendered = render(kind, template, json.loads(notice["payload"]))
                result = await send(self.context, self.session, target, rendered)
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
