"""日志脱敏工具：避免把带账号密码的 URL 原样写进日志。"""

import re

# scheme://user:password@host  ->  scheme://***@host
_CREDENTIALS_PATTERN = re.compile(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.\-]*://)[^/@\s]+@")


def mask_url_credentials(url: object) -> str:
    """隐藏 URL 中的 user:password@ 部分，仅保留协议和主机。

    例: https://user:pass@host:8080 -> https://***@host:8080
    """
    if url is None:
        return "None"
    return _CREDENTIALS_PATTERN.sub(r"\g<scheme>***@", str(url))
