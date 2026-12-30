"""Read Bilibili live status and the public space feed."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import aiohttp


_API = "https://api.bilibili.com"
_LIVE_API = "https://api.live.bilibili.com/room/v1/Room/get_status_info_by_uids"
_NAV_API = f"{_API}/x/web-interface/nav"
_AVATAR_HOSTS = {"static.hdslb.com", *(
    f"i{i}.{domain}" for domain in ("hdslb.com", "biliimg.com") for i in range(3)
)}
_WEB_HEADERS = {
    "Accept": "application/json",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}
_TIMEOUT = aiohttp.ClientTimeout(total=15)
_LIVE_BATCH_SIZE = 50
_WBI_KEY_TTL = 6 * 60 * 60
# The WBI protocol takes the first 32 positions of its published permutation.
_WBI_POSITIONS = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
)
_WBI_EXCLUDED = str.maketrans("", "", "!'()*")
_LIVE_DYNAMIC_TYPES = frozenset({"DYNAMIC_TYPE_LIVE", "DYNAMIC_TYPE_LIVE_RCMD"})
_LIVE_MAJOR_TYPES = frozenset({"MAJOR_TYPE_LIVE", "MAJOR_TYPE_LIVE_RCMD"})
_BV_PATTERN = re.compile(r"(?<![0-9A-Za-z])(BV[0-9A-Za-z]{10})(?![0-9A-Za-z])")
_VIDEO_URL_PATTERN = re.compile(
    r"(?:https?:)?//(?:www\.|m\.)?bilibili\.com/video/(BV[0-9A-Za-z]{10}|av[0-9]+)",
    re.IGNORECASE,
)


class FeedError(Exception):
    def __init__(self, message: str, *, status: int = 0, code: int = 0):
        super().__init__(message)
        self.status = status
        self.code = code
        self.rate_limited = status in (412, 429) or code in (-352, -412, -509, 429)


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _string(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _numeric_id(value) -> str:
    if type(value) is int:
        value = str(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return value.lstrip("0")
    return ""


def _image_url(value) -> str:
    value = _string(value)
    if value.startswith("//"):
        value = "https:" + value
    if value.startswith(("https://", "http://")):
        return value
    return ""


def _image_list(values: list) -> list[str]:
    return list(dict.fromkeys(url for value in values if (url := _image_url(value))))


def _avatar_url(value) -> str:
    candidate = _image_url(value)
    if not candidate or any(character.isspace() or not character.isprintable() for character in candidate):
        return ""
    try:
        address = urlsplit(candidate)
        if (address.hostname not in _AVATAR_HOSTS or address.username is not None
                or address.port not in (None, 443) or not address.path):
            return ""
    except ValueError:
        return ""
    return urlunsplit(("https", address.hostname, address.path, "", ""))


def _account_details(data: dict, name_key: str = "name") -> dict[str, str]:
    return {
        "uid": _numeric_id(data.get("mid")),
        "name": _string(data.get(name_key)),
        "avatar": _avatar_url(data.get("face")),
    }


def _sign_wbi(params: dict[str, str], key: str, timestamp: int) -> dict[str, str]:
    with_timestamp = {**params, "wts": str(timestamp)}
    query = {
        field: with_timestamp[field].translate(_WBI_EXCLUDED)
        for field in sorted(with_timestamp)
    }
    # MD5 here is the API protocol's request signature format.
    signature_input = urlencode(query, quote_via=quote) + key
    query["w_rid"] = hashlib.md5(signature_input.encode(), usedforsecurity=False).hexdigest()
    return query


def _wbi_key(data: dict) -> str:
    images = _object(data.get("wbi_img"))
    parts = []
    for field in ("img_url", "sub_url"):
        path = _string(images.get(field)).split("?", 1)[0]
        part = path.rsplit("/", 1)[-1].split(".", 1)[0]
        if len(part) != 32:
            raise FeedError("B 站 WBI 签名密钥缺失或无效")
        parts.append(part)
    combined = "".join(parts)
    return "".join(combined[index] for index in _WBI_POSITIONS)


def _find_bvid(value: str) -> str:
    match = _BV_PATTERN.search(value)
    return match.group(1) if match else ""


def _video_url(bvid: str = "", jump_url: str = "") -> str:
    cleaned_bvid = _find_bvid(bvid)
    if cleaned_bvid:
        return f"https://www.bilibili.com/video/{cleaned_bvid}"
    match = _VIDEO_URL_PATTERN.search(jump_url)
    if match:
        video_id = match.group(1)
        if video_id.lower().startswith("av"):
            video_id = "av" + video_id[2:]
        return f"https://www.bilibili.com/video/{video_id}"
    return ""


def _extract_video(dynamic: dict, card: dict, text: str) -> tuple[str, str, list[str]]:
    url = _video_url(_string(card.get("bvid")), _string(card.get("jump_url")))
    if url:
        return url, _find_bvid(url), _image_list([card.get("cover")])

    additional = _object(dynamic.get("additional"))
    if _string(additional.get("type")) == "ADDITIONAL_TYPE_UGC":
        ugc = _object(additional.get("ugc"))
        jump_url = _string(ugc.get("jump_url"))
        bvid = _find_bvid(_string(ugc.get("bvid")) or _string(ugc.get("id_str")) or jump_url)
        url = _video_url(bvid, jump_url)
        if url:
            return url, bvid, _image_list([ugc.get("cover")])

    for container in (_object(dynamic.get("desc")), _object(card.get("summary"))):
        nodes = container.get("rich_text_nodes")
        if not isinstance(nodes, list):
            continue
        for entry in nodes:
            node = _object(entry)
            node_type = _string(node.get("type"))
            if node_type == "RICH_TEXT_NODE_TYPE_BV":
                url = _video_url(
                    _string(node.get("rid")) or _string(node.get("text")),
                    _string(node.get("jump_url")),
                )
            else:
                url = _video_url(
                    "", _string(node.get("jump_url")) or _string(node.get("text"))
                )
            if url:
                return url, _find_bvid(url), []

    url = _video_url("", text) or _video_url(text)
    if url:
        return url, _find_bvid(url), []
    return "", "", []


def _dynamic_content(item: dict) -> tuple[dict, str, str, list[str], str, str, bool]:
    modules = _object(item.get("modules"))
    author = _object(modules.get("module_author"))
    dynamic = _object(modules.get("module_dynamic"))
    major = _object(dynamic.get("major"))
    major_type = _string(major.get("type")).removeprefix("MAJOR_TYPE_").lower()
    card = _object(major.get(major_type))
    title = _string(card.get("title"))
    card_desc = _string(card.get("desc"))
    if card_desc == "-":
        card_desc = ""
    text = (
        _string(_object(dynamic.get("desc")).get("text"))
        or _string(_object(card.get("summary")).get("text"))
        or card_desc
    )
    if title and text == title:
        text = ""
    images = [card.get("cover")]
    for field, key in (("pics", "url"), ("items", "src")):
        entries = card.get(field)
        if isinstance(entries, list):
            images.extend(_object(entry).get(key) for entry in entries)
    covers = card.get("covers")
    if isinstance(covers, list):
        images.extend(covers)
    video_url, video_bvid, video_covers = _extract_video(dynamic, card, text)
    if video_covers:
        images.extend(video_covers)
    return author, title, text, _image_list(images), video_url, video_bvid, bool(video_covers)


def _is_live_dynamic(item: dict) -> bool:
    if _string(item.get("type")) in _LIVE_DYNAMIC_TYPES:
        return True
    modules = _object(item.get("modules"))
    dynamic = _object(modules.get("module_dynamic"))
    major = _object(dynamic.get("major"))
    if _string(major.get("type")) in _LIVE_MAJOR_TYPES:
        return True
    author = _object(modules.get("module_author"))
    return _string(author.get("pub_action")) == "直播了"


def _parse_dynamic_with_video(item: dict, dynamic_id: str, uid: str) -> tuple[dict, str]:
    author, title, text, images, video_url, video_bvid, has_video_cover = _dynamic_content(item)
    published_at = _numeric_id(author.get("pub_ts"))
    forwarded = item.get("type") == "DYNAMIC_TYPE_FORWARD"
    original = _object(item.get("orig"))
    if forwarded and original:
        (
            source_author, source_title, source_text, source_images,
            orig_video_url, orig_bvid, orig_has_video_cover,
        ) = _dynamic_content(original)
        source = "\n".join(value for value in (source_title, source_text) if value)
        if source:
            name = _string(source_author.get("name"))
            quote = f"原动态｜{name}：{source}" if name else f"原动态｜{source}"
            text = f"{text}\n\n{quote}" if text else quote
        images = _image_list(images + source_images)
        if not video_url and orig_video_url:
            video_url = orig_video_url
            video_bvid = orig_bvid
            has_video_cover = orig_has_video_cover
    post = {
        "id": dynamic_id,
        "name": _string(author.get("name")) or uid,
        "avatar": _avatar_url(author.get("face")),
        "published_at": int(published_at) if 0 < len(published_at) <= 12 else None,
        "title": title,
        "text": text,
        "action": _string(author.get("pub_action")) or (
            "转发了动态" if forwarded else "发布了动态"
        ),
        "url": video_url or f"https://t.bilibili.com/{dynamic_id}",
        "images": images,
    }
    return post, (video_bvid if video_bvid and not has_video_cover else "")


def _parse_dynamic(item: dict, dynamic_id: str, uid: str) -> dict:
    return _parse_dynamic_with_video(item, dynamic_id, uid)[0]


class BiliClient:
    def __init__(self, session: aiohttp.ClientSession, cookie: str = ""):
        self._session = session
        self._cookie = (cookie or "").strip()
        self._guest_cookie = ""
        self._key = ""
        self._key_expires = 0.0
        self._bootstrap_lock = asyncio.Lock()

    async def _request(
        self,
        method: str,
        url: str,
        operation: str,
        *,
        referer: str,
        cookie: str = "",
        params: dict | None = None,
        body: dict | None = None,
        accepted_codes: tuple[int, ...] = (0,),
    ) -> dict:
        headers = {**_WEB_HEADERS, "Referer": referer}
        if cookie:
            headers["Cookie"] = cookie
        try:
            async with self._session.request(
                method, url, headers=headers, params=params, json=body,
                timeout=_TIMEOUT, allow_redirects=False, raise_for_status=False,
            ) as response:
                if response.status != 200:
                    raise FeedError(
                        f"{operation}失败（HTTP {response.status}）", status=response.status,
                    )
                payload = await response.json(content_type=None)
        except ValueError:
            raise FeedError(f"{operation}返回无效响应") from None
        except (aiohttp.ClientError, TimeoutError) as error:
            raise FeedError(f"{operation}请求失败（{type(error).__name__}）") from None

        payload = _object(payload)
        code = payload.get("code")
        if type(code) is not int:
            raise FeedError(f"{operation}响应缺少 B 站状态码")
        if code not in accepted_codes:
            raise FeedError(f"{operation}失败（B 站状态码 {code}）", code=code)
        data = payload.get("data")
        # A successful live lookup can return [] when none of the UIDs have rooms.
        if url == _LIVE_API and data == []:
            return {}
        if not isinstance(data, dict):
            raise FeedError(f"{operation}响应缺少有效数据")
        return data

    async def _dynamic_auth(self) -> tuple[str, str]:
        async with self._bootstrap_lock:
            cookie = self._cookie
            names = {part.partition("=")[0].strip() for part in cookie.split(";")}
            if not names.intersection({"SESSDATA", "buvid3"}):
                if not self._guest_cookie:
                    data = await self._request(
                        "GET", f"{_API}/x/frontend/finger/spi", "获取 B 站游客标识",
                        referer="https://www.bilibili.com/",
                    )
                    device_id = _string(data.get("b_3"))
                    if not device_id or any(char in device_id for char in "\r\n;"):
                        raise FeedError("B 站游客标识缺失或无效")
                    self._guest_cookie = f"buvid3={device_id}"
                cookie = "; ".join(part for part in (cookie, self._guest_cookie) if part)

            if time.monotonic() >= self._key_expires:
                data = await self._request(
                    "GET", _NAV_API, "获取 B 站 WBI 签名密钥",
                    referer="https://www.bilibili.com/", cookie=cookie,
                    accepted_codes=(0, -101),
                )
                self._key = _wbi_key(data)
                self._key_expires = time.monotonic() + _WBI_KEY_TTL
            return cookie, self._key

    async def check_login(self) -> dict[str, str]:
        """Return public account details after verifying the configured login cookie."""
        parts = (part.partition("=") for part in self._cookie.split(";"))
        if not any(name.strip() == "SESSDATA" and value.strip() for name, _, value in parts):
            raise FeedError("Cookie 缺少 SESSDATA，请粘贴登录 B 站后的 Cookie。")
        try:
            data = await self._request(
                "GET", _NAV_API, "验证 B 站登录",
                referer="https://www.bilibili.com/", cookie=self._cookie,
            )
        except FeedError as error:
            if error.code == -101:
                raise FeedError("B 站 Cookie 无效或已过期，请重新获取。", code=error.code) from None
            raise
        if data.get("isLogin") is not True:
            raise FeedError("B 站 Cookie 无效或已过期，请重新获取。")
        profile = _account_details(data, "uname")
        if not profile["uid"]:
            raise FeedError("B 站登录响应缺少有效的账号 UID。")
        return profile

    async def profile(self, uid: str) -> dict[str, str]:
        """Read public profile information without losing precision in long user IDs."""
        uid = _numeric_id(uid)
        if not uid:
            raise FeedError("查询 UP 主资料需要有效的数字 UID。")
        referer = f"https://space.bilibili.com/{uid}/"
        try:
            data = await self._request(
                "GET", f"{_API}/x/web-interface/card", "查询 B 站公开用户名片",
                referer=referer, params={"mid": uid},
            )
        except FeedError as error:
            if error.rate_limited or (error.code not in (-101, -403) and error.status not in (404, 410)):
                raise
        else:
            card = _account_details(_object(data.get("card")))
            if card["uid"] == uid and (card["name"] or card["avatar"]):
                return card

        cookie, key = await self._dynamic_auth()
        params = _sign_wbi({"mid": uid}, key, int(time.time()))
        try:
            data = await self._request(
                "GET", f"{_API}/x/space/wbi/acc/info", "查询 B 站空间资料",
                referer=referer, cookie=cookie, params=params,
            )
        except FeedError as error:
            if error.code == -403 and self._key == key:
                self._key_expires = 0
            raise
        profile = _account_details(data)
        if profile["uid"] != uid or not (profile["name"] or profile["avatar"]):
            raise FeedError("B 站空间资料缺失或与所选 UID 不符。")
        return profile

    async def live_states(self, uids: list[str]) -> dict[str, dict]:
        requested = list(dict.fromkeys(_numeric_id(uid) for uid in uids))
        if "" in requested:
            raise FeedError("查询 B 站直播需要有效的数字 UID")
        states = {}
        for start in range(0, len(requested), _LIVE_BATCH_SIZE):
            batch = requested[start:start + _LIVE_BATCH_SIZE]
            data = await self._request(
                "POST", _LIVE_API, "查询 B 站直播状态",
                referer="https://live.bilibili.com/",
                body={"uids": [int(uid) for uid in batch]},
            )
            for uid in batch:
                if uid not in data:
                    continue
                room = _object(data[uid])
                status = room.get("live_status")
                if type(status) is not int or status not in (0, 1, 2):
                    raise FeedError(f"B 站直播 UID {uid} 返回无效状态")
                room_id = _numeric_id(room.get("room_id"))
                covers = _image_list([room.get("cover_from_user"), room.get("keyframe")])
                states[uid] = {
                    "active": status == 1,
                    "name": _string(room.get("uname")) or uid,
                    "avatar": _avatar_url(room.get("face")),
                    "title": _string(room.get("title")),
                    "url": f"https://live.bilibili.com/{room_id}" if room_id else "",
                    "images": covers,
                }
        return states

    async def video_cover(self, bvid: str) -> str:
        if not _BV_PATTERN.fullmatch(bvid):
            return ""
        data = await self._request(
            "GET", f"{_API}/x/web-interface/view", f"查询视频封面 {bvid}",
            referer=f"https://www.bilibili.com/video/{bvid}/",
            params={"bvid": bvid},
        )
        return _image_url(data.get("pic"))

    async def dynamics(self, uid: str) -> list[dict]:
        uid = _numeric_id(uid)
        if not uid:
            raise FeedError("查询 B 站动态需要有效的数字 UID")
        cookie, key = await self._dynamic_auth()
        params = _sign_wbi(
            {"host_mid": uid, "platform": "web", "features": "itemOpusStyle"},
            key, int(time.time()),
        )
        try:
            data = await self._request(
                "GET", f"{_API}/x/polymer/web-dynamic/v1/feed/space", f"查询 B 站动态 UID {uid}",
                referer=f"https://space.bilibili.com/{uid}/dynamic", cookie=cookie, params=params,
            )
        except FeedError as error:
            if error.code == -403 and self._key == key:
                self._key_expires = 0
            raise

        items = data.get("items")
        if not isinstance(items, list):
            raise FeedError(f"B 站动态 UID {uid} 响应缺少有效动态列表")
        posts = []
        cover_cache: dict[str, str] = {}
        cover_rate_limited = False
        for value in items:
            item = _object(value)
            if item.get("type") == "DYNAMIC_TYPE_NONE" or _is_live_dynamic(item):
                continue
            dynamic_id = _numeric_id(item.get("id_str"))
            if not dynamic_id:
                raise FeedError(f"B 站动态 UID {uid} 响应缺少有效动态 ID")
            post, bvid_to_fetch = _parse_dynamic_with_video(item, dynamic_id, uid)
            if bvid_to_fetch and not cover_rate_limited:
                if bvid_to_fetch not in cover_cache:
                    try:
                        cover_cache[bvid_to_fetch] = await self.video_cover(bvid_to_fetch)
                    except FeedError as error:
                        cover_cache[bvid_to_fetch] = ""
                        if error.rate_limited:
                            cover_rate_limited = True
                cover = cover_cache[bvid_to_fetch]
                if cover:
                    post["images"] = _image_list([*post["images"], cover])
            posts.append(post)
        return posts
