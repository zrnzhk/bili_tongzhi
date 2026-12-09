"""Read a UP 主 UID from a plain identifier or Bilibili space address."""

import re
from urllib.parse import urlsplit


_SPACE_HOST = "space.bilibili.com"
_UID_LABEL = re.compile(r"uid\s*:", re.IGNORECASE)
_FULLWIDTH_UID_CHARS = str.maketrans("０１２３４５６７８９ＵＩＤｕｉｄ：", "0123456789UIDuid:")
_MAX_UID_DIGITS = 64
_INPUT_ERROR = "请输入数字 UID 或有效的 B 站空间链接。"


def normalize_uid(value: object) -> str:
    """Return the complete decimal identifier without leading zeros."""
    if not isinstance(value, str) or len(value) > 4096:
        raise ValueError(_INPUT_ERROR)

    text = value.translate(_FULLWIDTH_UID_CHARS).strip()
    label = _UID_LABEL.match(text)
    if label:
        text = text[label.end():].strip()

    if not (text.isascii() and text.isdecimal()):
        if any(char.isspace() or ord(char) < 32 for char in text):
            raise ValueError(_INPUT_ERROR)
        if text.lower().startswith(f"{_SPACE_HOST}/"):
            text = "https://" + text
        try:
            url = urlsplit(text)
        except ValueError as error:
            raise ValueError(_INPUT_ERROR) from error
        if url.scheme not in ("http", "https") or url.netloc.lower() != _SPACE_HOST:
            raise ValueError(_INPUT_ERROR)
        text = url.path.removeprefix("/").split("/", 1)[0]

    uid = text.lstrip("0")
    if not uid or not uid.isascii() or not uid.isdecimal():
        raise ValueError(_INPUT_ERROR)
    if len(uid) > _MAX_UID_DIGITS:
        raise ValueError(f"UP 主 UID 最多支持 {_MAX_UID_DIGITS} 位数字。")
    return uid
