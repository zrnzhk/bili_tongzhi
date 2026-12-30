from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from io import BytesIO
from string import Formatter
from typing import TYPE_CHECKING

import aiohttp
from PIL import Image as PillowImage
from yarl import URL

if TYPE_CHECKING:
    from astrbot.api.star import Context


VARIABLES = {
    "live": ("name", "action", "title", "url"),
    "dynamic": ("published_at", "name", "action", "title", "text", "url"),
}

DYNAMIC_TIME_LINE = "发布时间：{published_at}"
MAX_TEMPLATE_TEXT = 3000

DEFAULTS = {
    "live": {"text": "{name} {action}\n{title}\n{url}", "images": True, "position": "after"},
    "dynamic": {
        "text": DYNAMIC_TIME_LINE + "\n{name} {action}\n{title}\n{text}\n{url}",
        "images": True,
        "position": "after",
    },
}

_FIELD_DEFAULTS = {"name": "UP 主", "action": "发布了新动态"}
_LIVE_ACTIONS = {"live": "开播了", "end": "下播了"}
_CHINA_TIME = timezone(timedelta(hours=8))
_DATA_PNG = "data:image/png;base64,"
_CDN_HOSTS = {
    f"i{index}.{domain}" for index in range(3) for domain in ("hdslb.com", "biliimg.com")
}
_MAX_IMAGES = 9
_LIVE_IMAGE_LIMIT = 1
_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_MAX_TOTAL_BYTES = 20 * 1024 * 1024
_MAX_IMAGE_PIXELS = 64_000_000
_IMAGE_TIMEOUT = 8
_IMAGE_DEADLINE = 20
_IMAGE_ATTEMPTS = 2
_RETRY_DELAY = 0.5
_SEND_TIMEOUT = 30
_IMAGE_FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "AVIF")
_LOGGER = logging.getLogger(__name__)


def _logger():
    try:
        from astrbot.api import logger
        return logger
    except Exception:
        return _LOGGER


def validate_template(kind: str, template: Mapping) -> dict:
    template_kind = "live" if kind == "end" else kind
    if not isinstance(template_kind, str) or template_kind not in DEFAULTS:
        raise ValueError("未知的通知类型")
    default = DEFAULTS[template_kind]
    if not isinstance(template, Mapping) or template.keys() - default.keys():
        raise ValueError("模板只接受 text、images 和 position")

    validated = {**default, **template}
    if kind == "end" and "images" not in template:
        validated["images"] = False
    text = validated["text"]
    if not isinstance(text, str) or not text.strip():
        raise ValueError("模板正文不能为空")
    if len(text) > MAX_TEMPLATE_TEXT:
        raise ValueError(f"模板正文最多 {MAX_TEMPLATE_TEXT} 个字符")
    if not isinstance(validated["images"], bool):
        raise ValueError("图片开关必须为布尔值")
    if validated["position"] not in ("before", "after"):
        raise ValueError("图片位置必须为 before 或 after")

    try:
        fields = list(Formatter().parse(text))
    except ValueError as exc:
        raise ValueError("模板花括号格式错误，字面花括号请使用 {{ 或 }}") from exc
    variables = VARIABLES[template_kind]
    for _, name, spec, conversion in fields:
        if name is not None and (name not in variables or spec or conversion):
            raise ValueError(f"无效模板变量，可用变量：{', '.join(variables)}")
    return validated


def _published_at(value) -> str:
    if type(value) is int and value > 0:
        try:
            return datetime.fromtimestamp(value, _CHINA_TIME).strftime("%Y-%m-%d %H:%M:%S")
        except (OverflowError, OSError, ValueError):
            pass
    return "未知"


def _format_template(template_text: str, values: Mapping[str, str]) -> str:
    lines = []
    for raw_line in template_text.splitlines():
        rendered_line = raw_line.format_map(values)
        if raw_line.strip() and not rendered_line.strip():
            continue
        lines.append(rendered_line)
    return "\n".join(lines).strip()


def render(kind: str, template: Mapping | None, event: Mapping) -> dict:
    settings = validate_template(kind, {} if template is None else template)
    template_kind = "live" if kind == "end" else kind
    values = {}
    for name in VARIABLES[template_kind]:
        value = event.get(name)
        cleaned = value.strip() if isinstance(value, str) else ""
        values[name] = cleaned or _FIELD_DEFAULTS.get(name, "")
    if kind == "dynamic":
        values["published_at"] = _published_at(event.get("published_at"))
    else:
        values["action"] = _LIVE_ACTIONS[kind]
    text = _format_template(settings["text"], values)
    if not text:
        text = _format_template(DEFAULTS[template_kind]["text"], values)

    images = event.get("images", []) if settings["images"] else []
    if not isinstance(images, (list, tuple)):
        images = []
    return {
        "text": text,
        "images": [item for item in images if isinstance(item, str) and item],
        "position": settings["position"],
        "max_images": _LIVE_IMAGE_LIMIT if kind in ("live", "end") else _MAX_IMAGES,
    }


def _sample_image(color: str) -> str:
    encoded = BytesIO()
    with PillowImage.new("RGB", (96, 54), color) as image:
        image.save(encoded, format="PNG")
    return _DATA_PNG + base64.b64encode(encoded.getvalue()).decode("ascii")


def sample(kind: str) -> dict:
    if not isinstance(kind, str) or (kind not in DEFAULTS and kind != "end"):
        raise ValueError("未知的通知类型")
    if kind == "dynamic":
        return {
            "name": "示例 UP 主",
            "action": "发布了新动态",
            "title": "动态示例",
            "text": "这是一条用于预览模板的图文动态。",
            "published_at": 1767241800,  # 2026-01-01 12:30:00 北京时间
            "url": "https://www.bilibili.com/",
            "images": [_sample_image("#00a1d6"), _sample_image("#fb7299")],
        }
    return {
        "name": "示例主播",
        "title": "今天的直播间",
        "url": "https://live.bilibili.com/",
        "images": [_sample_image("#00a1d6")],
    }


def _cdn_url(source: str) -> URL:
    url = URL(source)
    if (
        url.scheme not in ("", "http", "https")
        or url.raw_host not in _CDN_HOSTS
        or url.raw_user is not None
        or url.raw_password is not None
        or url.explicit_port not in (None, 443)
        or not url.path.startswith("/bfs/")
    ):
        raise ValueError("图片网址不受支持")
    return url.with_scheme("https").with_fragment(None)


class _ImageLimitError(ValueError):
    pass


async def _image_bytes(
    session: aiohttp.ClientSession, source: str, size_limit: int
) -> bytes:
    is_inline = source.startswith(_DATA_PNG)
    if is_inline:
        payload = source.removeprefix(_DATA_PNG)
        if len(payload) > ((size_limit + 2) // 3) * 4:
            raise _ImageLimitError("图片过大")
        content = base64.b64decode(payload, validate=True)
    else:
        async with session.get(
            _cdn_url(source),
            allow_redirects=False,
            auto_decompress=False,
            headers={
                "Accept": "image/*",
                "Accept-Encoding": "identity",
                "Referer": "https://www.bilibili.com/",
            },
        ) as response:
            if response.status != 200 or not (
                response.content_type.startswith("image/")
                or response.content_type == "application/octet-stream"
            ):
                raise ValueError("图片下载失败")
            if response.content_length is not None and response.content_length > size_limit:
                raise _ImageLimitError("图片过大")
            data = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                data.extend(chunk)
                if len(data) > size_limit:
                    raise _ImageLimitError("图片过大")
            content = bytes(data)

    if len(content) > size_limit:
        raise _ImageLimitError("图片过大")
    await asyncio.to_thread(_validate_image, content, ("PNG",) if is_inline else _IMAGE_FORMATS)
    return content


def _validate_image(content: bytes, formats: tuple[str, ...]) -> None:
    with PillowImage.open(BytesIO(content), formats=formats) as image:
        if image.width * image.height > _MAX_IMAGE_PIXELS:
            raise _ImageLimitError(f"图片尺寸过大（{image.width}x{image.height}）")
        image.load()


def _fallback_cdn_url(source: str) -> str:
    if source.startswith(_DATA_PNG):
        return ""
    try:
        return str(_cdn_url(source))
    except ValueError:
        return ""


async def _prepare_images(
    session: aiohttp.ClientSession, sources: list[str], limit: int = _MAX_IMAGES
) -> tuple[list[bytes], list[str]]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _IMAGE_DEADLINE
    prepared: list[bytes] = []
    fallback_urls: list[str] = []
    remaining_bytes = _MAX_TOTAL_BYTES
    for source in sources:
        if len(prepared) >= limit:
            break
        source_for_log = "内嵌图片" if source.startswith(_DATA_PNG) else source
        if remaining_bytes <= 0:
            if len(prepared) + len(fallback_urls) >= limit:
                break
            _logger().warning("B 站通知图片下载跳过（总大小超过上限）：%s", source_for_log)
            if fallback_url := _fallback_cdn_url(source):
                fallback_urls.append(fallback_url)
            continue
        last_exc: Exception | None = None
        allow_url_fallback = False
        for attempt in range(_IMAGE_ATTEMPTS):
            time_left = deadline - loop.time()
            if time_left <= 0:
                if last_exc is None:
                    last_exc = asyncio.TimeoutError()
                    allow_url_fallback = True
                break
            try:
                image = await asyncio.wait_for(
                    _image_bytes(session, source, min(remaining_bytes, _MAX_IMAGE_BYTES)),
                    timeout=min(time_left, _IMAGE_TIMEOUT),
                )
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                last_exc = exc
                allow_url_fallback = True
                if attempt + 1 < _IMAGE_ATTEMPTS and deadline - loop.time() > _RETRY_DELAY:
                    await asyncio.sleep(_RETRY_DELAY)
                    continue
                break
            except _ImageLimitError as exc:
                last_exc = exc
                allow_url_fallback = True
                break
            except Exception as exc:
                last_exc = exc
                allow_url_fallback = False
                break
            else:
                prepared.append(image)
                remaining_bytes -= len(image)
                last_exc = None
                break

        if last_exc is not None:
            reason = (
                f"{type(last_exc).__name__}: {last_exc}"
                if isinstance(last_exc, ValueError) and str(last_exc)
                else type(last_exc).__name__
            )
            _logger().warning("B 站通知图片下载失败（%s）：%s", reason, source_for_log)
            if allow_url_fallback and (fallback_url := _fallback_cdn_url(source)):
                fallback_urls.append(fallback_url)
    return prepared, fallback_urls


async def send(
    context: Context, session: aiohttp.ClientSession | None, target: str, rendered: Mapping
) -> dict:
    """Send to a validated AstrBot group route using a cookieless download session."""
    from astrbot.api.event import MessageChain
    from astrbot.api.message_components import Image, Plain

    raw_limit = rendered.get("max_images", _MAX_IMAGES)
    limit = max(1, min(_MAX_IMAGES, raw_limit)) if type(raw_limit) is int else _MAX_IMAGES
    sources = rendered["images"]
    wanted = min(limit, len(sources))
    prepared: list[bytes] = []
    transient_failed: list[str] = []
    if sources:
        if session is None:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as image_session:
                prepared, transient_failed = await _prepare_images(image_session, sources, limit)
        else:
            prepared, transient_failed = await _prepare_images(session, sources, limit)

    byte_images = [Image.fromBytes(data) for data in prepared]
    images = list(byte_images)
    url_count = 0
    for url in transient_failed:
        if len(images) >= wanted:
            break
        images.append(Image.fromURL(str(_cdn_url(url))))
        url_count += 1

    text = [Plain(rendered["text"])] if rendered["text"].strip() else []
    chain = images + text if rendered["position"] == "before" else text + images
    if not chain:
        return {"status": "failed", "images": 0}

    log = _logger()
    sent = False
    delivered = len(images)
    try:
        sent = bool(await asyncio.wait_for(context.send_message(target, MessageChain(chain)), _SEND_TIMEOUT))
    except Exception as exc:
        log.warning("发送 B 站通知失败（%s）", type(exc).__name__)
    if not sent and url_count > 0:
        fallback_chain = byte_images + text if rendered["position"] == "before" else text + byte_images
        if fallback_chain:
            log.warning("携带图片 URL 发送 B 站通知失败，回退为仅发送已下载内容")
            try:
                sent = bool(
                    await asyncio.wait_for(
                        context.send_message(target, MessageChain(fallback_chain)), _SEND_TIMEOUT
                    )
                )
                if sent:
                    delivered = len(byte_images)
            except Exception as exc:
                log.warning("回退发送 B 站通知失败（%s）", type(exc).__name__)
    if not sent:
        return {"status": "failed", "images": 0}
    if delivered < wanted:
        log.warning("B 站通知图片未全部发送：%d/%d", delivered, wanted)
    return {"status": "sent" if delivered >= wanted else "partial", "images": delivered}
