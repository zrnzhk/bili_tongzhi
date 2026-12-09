from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import Mapping
from io import BytesIO
from string import Formatter
from typing import TYPE_CHECKING

import aiohttp
from PIL import Image as PillowImage
from yarl import URL

if TYPE_CHECKING:
    from astrbot.api.star import Context


VARIABLES = {
    "live": ("name", "title", "url"),
    "end": ("name", "title", "url"),
    "dynamic": ("name", "action", "title", "text", "url"),
}

DEFAULTS = {
    "live": {"text": "🔴 {name} 开播了\n{title}\n{url}", "images": True, "position": "after"},
    "end": {"text": "⚫ {name} 下播了\n{url}", "images": False, "position": "after"},
    "dynamic": {
        "text": "{name} {action}\n{title}\n{text}\n{url}",
        "images": True,
        "position": "after",
    },
}

_FIELD_DEFAULTS = {"name": "UP 主", "action": "发布了新动态"}
_DATA_PNG = "data:image/png;base64,"
_CDN_HOSTS = {
    f"i{index}.{domain}" for index in range(3) for domain in ("hdslb.com", "biliimg.com")
}
_MAX_IMAGES = 9
_MAX_IMAGE_BYTES = 3 * 1024 * 1024
_MAX_TOTAL_BYTES = 8 * 1024 * 1024
_MAX_IMAGE_PIXELS = 12_000_000
_IMAGE_TIMEOUT = 3
_IMAGE_DEADLINE = 8
_SEND_TIMEOUT = 10
_IMAGE_FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "AVIF")
_LOGGER = logging.getLogger(__name__)


def validate_template(kind: str, template: Mapping) -> dict:
    if not isinstance(kind, str) or kind not in DEFAULTS:
        raise ValueError("未知的通知类型")
    if not isinstance(template, Mapping) or template.keys() - DEFAULTS[kind].keys():
        raise ValueError("模板只接受 text、images 和 position")

    validated = {**DEFAULTS[kind], **template}
    text = validated["text"]
    if not isinstance(text, str) or not text.strip():
        raise ValueError("模板正文不能为空")
    if len(text) > 3000:
        raise ValueError("模板正文最多 3000 个字符")
    if not isinstance(validated["images"], bool):
        raise ValueError("图片开关必须为布尔值")
    if validated["position"] not in ("before", "after"):
        raise ValueError("图片位置必须为 before 或 after")

    try:
        fields = list(Formatter().parse(text))
    except ValueError as exc:
        raise ValueError("模板花括号格式错误，字面花括号请使用 {{ 或 }}") from exc
    for _, name, spec, conversion in fields:
        if name is not None and (name not in VARIABLES[kind] or spec or conversion):
            raise ValueError(f"无效模板变量，可用变量：{', '.join(VARIABLES[kind])}")
    return validated


def render(kind: str, template: Mapping | None, event: Mapping) -> dict:
    settings = validate_template(kind, {} if template is None else template)
    values = {}
    for name in VARIABLES[kind]:
        value = event.get(name)
        cleaned = value.strip() if isinstance(value, str) else ""
        values[name] = cleaned or _FIELD_DEFAULTS.get(name, "")
    text = settings["text"].format_map(values).strip()
    if not text:
        text = DEFAULTS[kind]["text"].format_map(values).strip()

    images = event.get("images", []) if settings["images"] else []
    if not isinstance(images, (list, tuple)):
        images = []
    return {
        "text": text,
        "images": [item for item in images if isinstance(item, str) and item],
        "position": settings["position"],
    }


def _sample_image(color: str) -> str:
    encoded = BytesIO()
    with PillowImage.new("RGB", (96, 54), color) as image:
        image.save(encoded, format="PNG")
    return _DATA_PNG + base64.b64encode(encoded.getvalue()).decode("ascii")


def sample(kind: str) -> dict:
    if not isinstance(kind, str) or kind not in DEFAULTS:
        raise ValueError("未知的通知类型")
    if kind == "dynamic":
        return {
            "name": "示例 UP 主",
            "action": "发布了新动态",
            "title": "动态示例",
            "text": "这是一条用于预览模板的图文动态。",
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


async def _image_bytes(
    session: aiohttp.ClientSession, source: str, size_limit: int
) -> bytes:
    is_inline = source.startswith(_DATA_PNG)
    if is_inline:
        payload = source.removeprefix(_DATA_PNG)
        if len(payload) > ((size_limit + 2) // 3) * 4:
            raise ValueError("图片过大")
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
                raise ValueError("图片过大")
            data = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                data.extend(chunk)
                if len(data) > size_limit:
                    raise ValueError("图片过大")
            content = bytes(data)

    if len(content) > size_limit:
        raise ValueError("图片过大")
    await asyncio.to_thread(_validate_image, content, ("PNG",) if is_inline else _IMAGE_FORMATS)
    return content


def _validate_image(content: bytes, formats: tuple[str, ...]) -> None:
    with PillowImage.open(BytesIO(content), formats=formats) as image:
        if image.width * image.height > _MAX_IMAGE_PIXELS:
            raise ValueError("图片尺寸过大")
        image.load()


async def _prepare_images(session: aiohttp.ClientSession, sources: list[str]) -> list[bytes]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _IMAGE_DEADLINE
    prepared = []
    remaining_bytes = _MAX_TOTAL_BYTES
    for source in sources[:_MAX_IMAGES]:
        time_left = deadline - loop.time()
        if time_left <= 0 or remaining_bytes <= 0:
            break
        try:
            image = await asyncio.wait_for(
                _image_bytes(session, source, min(remaining_bytes, _MAX_IMAGE_BYTES)),
                timeout=min(time_left, _IMAGE_TIMEOUT),
            )
        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            OSError,
            SyntaxError,
            ValueError,
            PillowImage.DecompressionBombError,
        ):
            continue
        prepared.append(image)
        remaining_bytes -= len(image)
    return prepared


async def send(
    context: Context, session: aiohttp.ClientSession | None, target: str, rendered: Mapping
) -> dict:
    """Send to a validated AstrBot group route using a cookieless download session."""
    from astrbot.api.event import MessageChain
    from astrbot.api.message_components import Image, Plain

    sources = rendered["images"]
    prepared = []
    if sources:
        if session is None:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as image_session:
                prepared = await _prepare_images(image_session, sources)
        else:
            prepared = await _prepare_images(session, sources)

    images = [Image.fromBytes(data) for data in prepared]
    text = [Plain(rendered["text"])] if rendered["text"].strip() else []
    chain = images + text if rendered["position"] == "before" else text + images
    if not chain:
        return {"status": "failed", "images": 0}
    try:
        sent = await asyncio.wait_for(context.send_message(target, MessageChain(chain)), _SEND_TIMEOUT)
    except Exception as exc:
        _LOGGER.warning("发送 B 站通知失败（%s）", type(exc).__name__)
        return {"status": "failed", "images": 0}
    if not sent:
        return {"status": "failed", "images": 0}
    return {"status": "sent" if len(images) == len(sources) else "partial", "images": len(images)}
